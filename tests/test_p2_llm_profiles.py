"""P0 模型商管理测试（`/local/v1/llm/providers|profiles|models|usage`，全程 mock，零外网）。

验收口径（task-96 + `15-client/本地自动化-调研-补充.md`）：
1. **厂商目录**：10 家（ollama 默认本机 / openai-compatible / openai / anthropic 原生 / google /
   deepseek / zhipu / moonshot / qwen / mimo）；默认 base URL、参数模板（无 provider 级 thinking）、
   模型级推理档位词表；MiMo 两套计费 + 区域；
2. **迁移**：`config.toml [llm]` → 第 1 个 profile（老模型保留为已勾选；`is_default` 不自动设）；
   另加「本机 Ollama」一条默认项（Round17：不预置任何局域网 / 测试 IP）；新配置**不自动勾选任何模型**；
   老 key 内联在 `[llm]` → 搬进 DPAPI secrets 并从 config.toml 正文移除；老 `/llm/config` 仍可用；
3. **CRUD / 别名 / 同厂商多配置 / 校验**；
4. **Key 只写不读**：GET 无明文（`has_api_key` + `…末4位`）；只能覆盖；不写进 config.toml /
   llm_profiles.json；DPAPI 落盘（`api_key_enc = "dpapi:<base64>"`，`last4` 单独存）；
   篡改 → 视为未配置 + 提示重填（不自动清）；DPAPI 失败不降级明文；
5. **获取模型并勾选**：Ollama `/api/tags` + `/api/show` capabilities（input/vision/推理档位/ctx）；
   OpenAI 系 `/v1/models`（按名单）；Anthropic 原生 `/v1/models`（x-api-key + anthropic-version）；
   失败 200+ok:false；候选默认 `checked=false`；已配置模型不会被丢（前端语义，后端只存）；
6. **模型级能力**：input=文本/图片（至少一种）；reasoning_efforts/default 模型级；手标覆盖；
7. **测试连接 / 对话**：ollama think 显式；OpenAI `max_completion_tokens`/`reasoning_effort`；
   Anthropic 原生 `/v1/messages` 无 temperature/top_p、max_tokens 必填、thinking adaptive/disabled；
   400 兼容重试；短请求 max_tokens=64；
8. **用量埋点**：每次调用一条 `llm_usage_event`；`reasoning ⊆ out` 不重复加；Anthropic 总量
   = input + cache_creation + cache_read + out；OpenAI uncached = prompt − cached；
   `GET /llm/usage` 最小接口；失败也记（precision=unknown）；
9. **配置与 Key 绝不上传服务器**（反代 mock 收到 0 请求）。

运行：.venv\\Scripts\\python.exe -m pytest tests/test_p2_llm_profiles.py -v
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import create_app
from moeflow_client.ids import new_ulid
from moeflow_client.llm.profiles import (
    DEFAULT_LOCAL_ALIAS,
    LOCAL_OLLAMA_BASE_URL,
)
from moeflow_client.llm.providers import PROVIDER_LIST, get_provider, mimo_base_url
from moeflow_client.llm.secrets import DpapiSecretStore, FileSecretStore, SecretError

SERVER = "http://127.0.0.1:5000"
OLLAMA = "http://ollama.test:11434"
ANTHROPIC = "http://anthropic.mock"
OPENAI = "http://openai.mock/v1"
COMPAT = "http://gw.mock/v1"
MIMO_API = "https://api.xiaomimimo.com/v1"


# ---------------------------------------------------------------------------
# 零网络守卫（只放行回环）
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    attempts: list[str] = []
    real_connect = socket.socket.connect
    real_create_connection = socket.create_connection

    def _is_local(address) -> bool:
        host = str(address[0]) if isinstance(address, tuple) else str(address)
        return host in {"", "localhost", "::1"} or host.startswith("127.")

    def guarded_connect(self, address, *args, **kwargs):
        if _is_local(address):
            return real_connect(self, address, *args, **kwargs)
        attempts.append(repr(address))
        raise AssertionError(f"P0 模型商测试禁止外网: connect({address!r})")

    def guarded_create_connection(address, *args, **kwargs):
        if _is_local(address):
            return real_create_connection(address, *args, **kwargs)
        attempts.append(repr(address))
        raise AssertionError(f"P0 模型商测试禁止外网: create_connection({address!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    yield attempts
    assert attempts == [], f"发生了外部网络访问: {attempts}"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in (
        "MOEFLOW_LLM_PROVIDER",
        "MOEFLOW_LLM_BASE_URL",
        "MOEFLOW_LLM_MODEL",
        "MOEFLOW_LLM_TEMPERATURE",
        "MOEFLOW_LLM_THINK",
        "MOEFLOW_LLM_TIMEOUT_S",
        "MOEFLOW_LLM_API_KEY",
        "MOEFLOW_SECRET_STORE",
    ):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
class Asgi:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
            return await client.request(method, path, **kwargs)

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs) -> httpx.Response:
        return self.request("DELETE", path, **kwargs)


class Upstream:
    """可编排的假上游：按 host + path 路由；记录所有请求。"""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []
        self.handler = default_handler
        self.error: Exception | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(request.read())
        if self.error is not None:
            raise self.error
        return self.handler(request)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    @property
    def last(self) -> httpx.Request:
        return self.requests[-1]

    @property
    def last_json(self) -> dict:
        return json.loads(self.bodies[-1] or b"{}")

    def by_host(self, host_part: str) -> list[httpx.Request]:
        return [r for r in self.requests if host_part in r.url.host]

    def last_for(self, path_part: str) -> httpx.Request | None:
        for request in reversed(self.requests):
            if path_part in request.url.path:
                return request
        return None


def default_handler(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    path = request.url.path
    if host == "ollama.test":
        if path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "gemma4:E4B-Q6", "size": 5_800_000_000, "details": {"family": "gemma4"}},
                        {"name": "text-only:1b", "size": 1_000_000, "details": {"family": "llama"}},
                        {"name": "flaky:7b", "size": 7_000_000_000},
                    ]
                },
            )
        if path == "/api/show":
            body = json.loads(request.read() or b"{}")
            model = body.get("model")
            if model == "flaky:7b":
                return httpx.Response(500, text="show failed")
            caps = (
                ["tools", "completion", "vision", "thinking"]
                if model == "gemma4:E4B-Q6"
                else ["completion"]
            )
            return httpx.Response(
                200,
                json={"capabilities": caps, "model_info": {"gemma4.context_length": 131072}},
            )
        if path == "/api/generate":
            body = json.loads(request.read() or b"{}")
            return httpx.Response(
                200,
                json={
                    "model": body.get("model"),
                    "response": "本地回复",
                    "thinking": "",
                    "done": True,
                    "prompt_eval_count": 17,
                    "eval_count": 13,
                },
            )
        if path == "/api/chat":
            return httpx.Response(
                200,
                json={
                    "model": "gemma4:E4B-Q6",
                    "message": {"role": "assistant", "content": "聊天回复"},
                    "done": True,
                    "prompt_eval_count": 5,
                    "eval_count": 3,
                },
            )
    if host == "anthropic.mock":
        if path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "claude-sonnet-5-6", "display_name": "Sonnet 5.6", "max_input_tokens": 200000, "max_tokens": 64000},
                        {"id": "mystery-model", "display_name": "Mystery"},
                    ]
                },
            )
        if path == "/v1/messages":
            body = json.loads(request.read() or b"{}")
            return httpx.Response(
                200,
                json={
                    "model": body.get("model"),
                    "content": [{"type": "text", "text": "Claude 回复"}],
                    "stop_reason": "end_turn",
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "cache_read_input_tokens": 2,
                        "cache_creation_input_tokens": 1,
                    },
                },
            )
    if path.endswith("/models"):
        if host == "openai.mock":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "gpt-5.6"},
                        {"id": "gpt-oss-120b"},
                        {"id": "text-embedding-3-large"},
                        {"id": "mystery-gpt"},
                    ]
                },
            )
        if host == "gw.mock":
            return httpx.Response(
                200,
                json={"data": [{"id": "gw-model-a"}, {"id": "gw-model-b"}]},
            )
        return httpx.Response(404, json={"error": "no models"})
    if path.endswith("/chat/completions"):
        body = json.loads(request.read() or b"{}")
        return httpx.Response(
            200,
            json={
                "model": body.get("model"),
                "choices": [{"message": {"role": "assistant", "content": "兼容端点回复"}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 8,
                    "total_tokens": 18,
                    "prompt_tokens_details": {"cached_tokens": 3},
                    "completion_tokens_details": {"reasoning_tokens": 2},
                },
            },
        )
    return httpx.Response(404, json={"error": "not found"})


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


@pytest.fixture
def server_upstream() -> Upstream:
    return Upstream()


@pytest.fixture
def make_app(tmp_path: Path, upstream: Upstream, server_upstream: Upstream):
    apps: list = []

    def _make(*, data_dir: Path | None = None, **kwargs):
        app = create_app(
            data_dir=data_dir or tmp_path / "ws",
            server_url=SERVER,
            proxy_transport=server_upstream.transport,
            llm_transport=upstream.transport,
            **kwargs,
        )
        apps.append(app)
        return app

    yield _make
    for app in apps:
        app.state.detect_tasks.shutdown(wait=False)
        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()


@pytest.fixture
def app(make_app):
    return make_app()


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


def write_config(data_dir: Path, text: str) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "config.toml").write_text(text, encoding="utf-8")


def create_profile(api: Asgi, **payload) -> dict:
    res = api.post("/local/v1/llm/profiles", json=payload)
    assert res.status_code == 201, res.text
    return res.json()


def list_profiles(api: Asgi) -> list[dict]:
    res = api.get("/local/v1/llm/profiles")
    assert res.status_code == 200, res.text
    return res.json()["items"]


def skip_tokens(api: Asgi) -> None:
    """删掉旧测试里可能残留的临时文件？不需要。"""


# ---------------------------------------------------------------------------
# 1. 厂商目录
# ---------------------------------------------------------------------------
def test_providers_catalog_has_seventeen_and_defaults():
    from moeflow_client.llm.providers import list_providers

    items = list_providers()
    ids = [item["id"] for item in items]
    assert ids == [
        "ollama",
        "openai-compatible",
        "openai",
        "anthropic",
        "google",
        "deepseek",
        "zhipu",
        "moonshot",
        "qwen",
        "mimo",
        "siliconflow",
        "openrouter",
        "minimax",
        "xai",
        "baidu",
        "iflytek",
        "doubao",
    ]
    by_id = {item["id"]: item for item in items}
    assert by_id["ollama"]["default_base_url"] == "http://127.0.0.1:11434"
    assert by_id["anthropic"]["default_base_url"] == "https://api.anthropic.com"
    assert by_id["anthropic"]["api"] == "anthropic"  # 原生
    assert by_id["openai"]["default_base_url"] == "https://api.openai.com/v1"
    assert by_id["openai-compatible"]["default_base_url"] == ""
    # **推理档位不是 provider 级参数**：所有厂商的 params 里都没有 thinking
    for item in items:
        keys = {param["key"] for param in item["params"]}
        assert "thinking" not in keys, item["id"]
        assert {"temperature", "top_p", "max_tokens"} <= keys or item["id"] in {"anthropic", "moonshot"}
        assert item["reasoning_options"], item["id"]
        assert item["reasoning_default"] in item["reasoning_options"]
    # 温度 / top_p 支持矩阵（调研 §2.2）
    for pid in ("anthropic", "moonshot"):
        keys = {param["key"] for param in by_id[pid]["params"]}
        assert "temperature" not in keys and "top_p" not in keys
    assert by_id["openai"]["max_tokens_field"] == "max_completion_tokens"
    assert by_id["moonshot"]["max_tokens_field"] == "max_completion_tokens"
    assert by_id["anthropic"]["max_tokens_field"] == "max_tokens"
    assert by_id["ollama"]["max_tokens_field"] == "options.num_predict"
    # 推理档位词表
    assert by_id["ollama"]["reasoning_options"] == ["off", "on"]
    assert by_id["openai"]["reasoning_options"] == ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
    assert by_id["anthropic"]["reasoning_options"] == ["off", "low", "medium", "high", "xhigh", "max"]
    assert by_id["google"]["reasoning_options"] == ["minimal", "low", "medium", "high", "xhigh"]
    assert "off" not in by_id["moonshot"]["reasoning_options"]
    # MiMo：两套计费 + 区域
    mimo = by_id["mimo"]
    billing_ids = [item["id"] for item in mimo["billing_options"]]
    assert billing_ids == ["api", "token-plan"]
    token_plan = next(item for item in mimo["billing_options"] if item["id"] == "token-plan")
    regions = {item["id"]: item for item in token_plan["regions"]}
    assert regions["cn"]["base_url"] == "https://token-plan-cn.xiaomimimo.com/v1"
    assert regions["cn"]["verified"] is True
    assert regions["sg"]["verified"] is False and regions["eu"]["verified"] is False
    assert mimo_base_url("api", "cn") == "https://api.xiaomimimo.com/v1"
    assert mimo_base_url("token-plan", "cn") == "https://token-plan-cn.xiaomimimo.com/v1"


def test_providers_endpoint(api: Asgi):
    body = api.get("/local/v1/llm/providers").json()
    assert body["total"] == 17
    assert body["default_provider"] == "ollama"
    assert body["uploaded_to_server"] is False
    mimo = next(item for item in body["items"] if item["id"] == "mimo")
    assert mimo["billing_options"]
    # 目录里没有任何明文 key 字段
    assert "api_key" not in json.dumps(body)


def test_provider_param_defaults_are_null_with_model_default_help():
    """Round18：temperature / max_tokens 的模板默认值必须是 null（不填 = 模型默认，请求不发送）。"""
    from moeflow_client.llm.providers import list_providers

    for item in list_providers():
        by_key = {param["key"]: param for param in item["params"]}
        for key in ("temperature", "max_tokens"):
            if key not in by_key:
                continue
            param = by_key[key]
            assert param["default"] is None, f"{item['id']}.{key} 默认值应为 null"
            assert "不填" in param["help"] and "模型默认" in param["help"], (item["id"], key)
            assert "旧配置" in param["help"] and "清空" in param["help"], (item["id"], key)
        if "top_p" in by_key:
            assert by_key["top_p"]["default"] is None
            assert "不填" in by_key["top_p"]["help"] and "模型默认" in by_key["top_p"]["help"]


def test_vision_rules_cover_research_table():
    from moeflow_client.llm.providers import resolve_vision

    assert resolve_vision("openai", "gpt-5.6") == (True, "declared")
    assert resolve_vision("openai", "gpt-oss-120b") == (False, "declared")
    assert resolve_vision("openai", "text-embedding-3-large") == (False, "declared")
    assert resolve_vision("openai", "mystery-gpt") == (None, "unknown")
    assert resolve_vision("anthropic", "claude-sonnet-5-6")[0] is True
    assert resolve_vision("anthropic", "mystery-model") == (None, "unknown")
    assert resolve_vision("deepseek", "deepseek-flash")[0] is True
    assert resolve_vision("deepseek", "deepseek-v4-pro")[0] is False
    assert resolve_vision("zhipu", "glm-5.4")[0] is True
    assert resolve_vision("zhipu", "glm-5.3-flash")[0] is True
    assert resolve_vision("zhipu", "glm-5.3")[0] is False
    assert resolve_vision("qwen", "qwen3-vl-plus")[0] is True
    assert resolve_vision("qwen", "qwen4-max")[0] is False
    assert resolve_vision("google", "gemini-4-carbon")[0] is True
    assert resolve_vision("moonshot", "kimi-k3.1-pro")[0] is True
    assert resolve_vision("moonshot", "kimi-k2.6")[0] is False
    assert resolve_vision("ollama", "gemma4:E4B-Q6") == (None, "unknown")
    assert resolve_vision("openai-compatible", "gpt-5") == (None, "unknown")
    assert resolve_vision("mimo", "mimo-v2.6-pro") == (True, "declared")
    assert resolve_vision("mimo", "mimo-v2.6-flash") == (True, "declared")


# ---------------------------------------------------------------------------
# 2. 迁移：老 [llm] → 第 1 个 profile + 示例配置
# ---------------------------------------------------------------------------
def test_fresh_install_creates_only_local_profile_without_auto_check(api: Asgi):
    body = api.get("/local/v1/llm/profiles").json()
    items = body["items"]
    # Round17：默认只预置本机 127.0.0.1，不预置 150 / 190 等本机测试 IP
    assert [item["alias"] for item in items] == [DEFAULT_LOCAL_ALIAS]
    assert [item["base_url"] for item in items] == [LOCAL_OLLAMA_BASE_URL]
    assert body["total"] == 1
    assert "192.168." not in json.dumps(body, ensure_ascii=False)
    for item in items:
        assert item["provider"] == "ollama"
        assert item["models"] == []
        assert item["checked_count"] == 0
        assert item["is_default"] is False  # 不自动设默认
        assert item["has_api_key"] is False
        assert item["api_key_preview"] is None
    assert body["summary"]["checked_models"] == 0
    assert body["summary"]["migrated_from"] is None
    assert body["key_encrypted"] is (os.name == "nt")
    # 不自动勾选 / 不自动设默认 → 快捷切换列表为空
    assert api.get("/local/v1/llm/models").json()["total"] == 0


def test_existing_user_lan_profile_is_kept_when_reloading(api: Asgi, app, make_app):
    """Round17：移除默认测试 IP 注入，但**不能**删除用户自己已有的局域网配置。"""
    created = create_profile(
        api,
        alias="我的局域网 Ollama",
        provider="ollama",
        base_url="http://192.168.254.254:11434",
    )
    data_dir = app.state.settings.data_dir
    api2 = Asgi(make_app(data_dir=data_dir))
    items = list_profiles(api2)
    # 旧文件里已有的用户配置原样保留；初始化不会额外补 LAN / 测试 IP 配置
    kept = [item for item in items if item["id"] == created["id"]]
    assert kept and kept[0]["base_url"] == "http://192.168.254.254:11434"
    assert [item["alias"] for item in items] == [DEFAULT_LOCAL_ALIAS, "我的局域网 Ollama"]
    assert all(
        not item["base_url"].startswith("http://192.168.")
        for item in items
        if item["alias"] != "我的局域网 Ollama"
    )


def test_migration_from_legacy_llm_section(make_app, tmp_path: Path, upstream: Upstream):
    data_dir = tmp_path / "legacy"
    write_config(
        data_dir,
        f"""# 用户手写注释
[server]
url = "{SERVER}"

[llm]
provider = "ollama"
base_url = "http://192.168.254.254:11434"
model = "gemma4:E4B-Q6"
temperature = 0.35
think = true
timeout_s = 77
api_key = "sk-legacy-inline-9999"
""",
    )
    app = make_app(data_dir=data_dir)
    api = Asgi(app)
    body = api.get("/local/v1/llm/profiles").json()
    items = body["items"]
    # 第 1 个 = 从 [llm] 迁移（用户显式写过的旧地址按原 URL 保留，不再作为默认预置）
    assert [item["alias"] for item in items] == [
        "Ollama（http://192.168.254.254:11434）",
        DEFAULT_LOCAL_ALIAS,
    ]
    migrated = items[0]
    assert migrated["base_url"] == "http://192.168.254.254:11434"
    assert migrated["models"][0]["id"] == "gemma4:E4B-Q6"
    assert migrated["models"][0]["checked"] is True  # 老配置的模型保留为已勾选
    assert migrated["models"][0]["reasoning_efforts"] == ["off", "on"]
    assert migrated["models"][0]["reasoning_default"] == "on"  # 老 think=true → on
    assert migrated["params"]["temperature"] == 0.35
    assert migrated["params"]["timeout_s"] == 77
    assert migrated["is_default"] is False
    # key 已搬进 DPAPI secrets；GET 只给掩码
    assert migrated["has_api_key"] is True
    assert migrated["api_key_preview"] == "…9999"
    assert "sk-legacy-inline-9999" not in json.dumps(body, ensure_ascii=False)
    # config.toml 正文不再有明文 key；其它段/注释保留
    config_text = (data_dir / "config.toml").read_text(encoding="utf-8")
    assert "sk-legacy-inline-9999" not in config_text
    assert "api_key" not in config_text
    assert "用户手写注释" in config_text and "[server]" in config_text
    # secrets.json 也不含明文；密文为 dpapi:（Windows）或显式 file 兜底的 plain:
    secrets_text = (data_dir / "secrets.json").read_text(encoding="utf-8")
    assert "sk-legacy-inline-9999" not in secrets_text
    if os.name == "nt":
        assert "dpapi:" in secrets_text
    # 老 `/llm/config` 仍可用（legacy secret 也保留了一份）
    legacy_body = api.get("/local/v1/llm/config").json()
    assert legacy_body["api_key_configured"] is True
    assert legacy_body["api_key_preview"] == "…9999"
    assert legacy_body["model"] == "gemma4:E4B-Q6"
    assert body["summary"]["migrated_from"] == "config.toml [llm]"


def test_migration_legacy_custom_openai_compatible(make_app, tmp_path: Path):
    data_dir = tmp_path / "legacy-openai"
    write_config(
        data_dir,
        f"""[llm]
provider = "openai"
base_url = "{COMPAT}"
model = "gw-model-a"
temperature = 0.1
think = false
timeout_s = 60
""",
    )
    api = Asgi(make_app(data_dir=data_dir))
    items = list_profiles(api)
    migrated = items[0]
    assert migrated["provider"] == "openai-compatible"
    assert migrated["base_url"] == COMPAT
    assert migrated["models"][0]["id"] == "gw-model-a"
    assert migrated["models"][0]["checked"] is True
    assert migrated["models"][0]["input"] == ["text"] and migrated["models"][0]["input_source"] == "unknown"
    # 另外只补上本机 Ollama 一条默认项
    assert [item["alias"] for item in items] == ["从 config.toml 迁移的配置", DEFAULT_LOCAL_ALIAS]


def test_migration_legacy_local_does_not_duplicate_local(make_app, tmp_path: Path):
    data_dir = tmp_path / "legacy-local"
    write_config(
        data_dir,
        f"""[llm]
provider = "ollama"
base_url = "{LOCAL_OLLAMA_BASE_URL}"
model = "Gemma4:E2B-Q6"
temperature = 0.2
think = false
timeout_s = 120
""",
    )
    api = Asgi(make_app(data_dir=data_dir))
    items = list_profiles(api)
    assert [item["alias"] for item in items] == [DEFAULT_LOCAL_ALIAS]
    assert items[0]["models"][0]["reasoning_default"] == "off"
    assert items[0]["models"][0]["checked"] is True


def test_legacy_config_put_key_never_written_to_config_toml(app, api: Asgi):
    res = api.put("/local/v1/llm/config", json={"api_key": "sk-legacy-put-4321"})
    assert res.status_code == 200
    config_text = (app.state.settings.data_dir / "config.toml").read_text(encoding="utf-8")
    assert "sk-legacy-put-4321" not in config_text
    assert "api_key" not in config_text
    secrets_text = (app.state.settings.data_dir / "secrets.json").read_text(encoding="utf-8")
    assert "sk-legacy-put-4321" not in secrets_text
    # 老 GET 仍显示 configured + 掩码
    body = api.get("/local/v1/llm/config").json()
    assert body["api_key_configured"] is True and body["api_key_preview"] == "…4321"


# ---------------------------------------------------------------------------
# 3. CRUD / 校验 / 模型级能力
# ---------------------------------------------------------------------------
def test_profile_crud_and_alias(api: Asgi):
    created = create_profile(
        api,
        alias="我的网关",
        provider="openai-compatible",
        base_url=COMPAT,
        models=[
            {"id": "gw-model-a", "checked": True, "input": ["text", "image"], "input_source": "manual"},
            {"id": "gw-model-b", "checked": False},
        ],
        params={"temperature": 0.4, "max_tokens": 2048, "concurrency": 3, "timeout_s": 90},
    )
    pid = created["id"]
    assert created["alias"] == "我的网关"
    assert created["provider"] == "openai-compatible"
    assert created["checked_count"] == 1
    assert created["model_count"] == 2
    assert created["vision_checked_count"] == 1
    assert created["models"][0]["vision"] is True and created["models"][0]["input_source"] == "manual"
    assert created["models"][1]["checked"] is False
    assert created["models"][1]["input"] == ["text"] and created["models"][1]["vision"] is None
    assert created["params"]["temperature"] == 0.4
    assert created["params"]["max_tokens"] == 2048
    assert created["params"]["concurrency"] == 3

    # 同厂商可建多套（不同别名）
    second = create_profile(api, alias="同一网关-二号", provider="openai-compatible", base_url=COMPAT)
    assert second["id"] != pid
    assert len(list_profiles(api)) == 3  # 1 默认本机 + 2 新建

    # 部分更新：不传的字段保持；models 整体替换
    res = api.put(
        f"/local/v1/llm/profiles/{pid}",
        json={"alias": "改名了", "models": [{"id": "gw-model-b", "checked": True}]},
    )
    assert res.status_code == 200, res.text
    updated = res.json()
    assert updated["alias"] == "改名了"
    assert updated["base_url"] == COMPAT
    assert updated["params"]["temperature"] == 0.4
    assert [m["id"] for m in updated["models"]] == ["gw-model-b"]
    assert updated["checked_count"] == 1

    # 删除
    res = api.delete(f"/local/v1/llm/profiles/{pid}")
    assert res.status_code == 200 and res.json()["deleted"] is True
    assert all(item["id"] != pid for item in list_profiles(api))
    assert api.delete(f"/local/v1/llm/profiles/{pid}").status_code == 404
    assert api.put(f"/local/v1/llm/profiles/{pid}", json={"alias": "x"}).status_code == 404
    assert api.get("/local/v1/llm/profiles/bad-id").status_code in {200, 404, 405}  # GET 列表无此路由


def test_new_profile_defaults_temperature_and_max_tokens_to_null(api: Asgi):
    """Round18：新建 profile 不预填 temperature/max_tokens（null）；已有显式值不被自动清除。"""
    created = create_profile(
        api,
        alias="默认参数",
        provider="deepseek",
        base_url="http://deepseek.mock/v1",
        api_key="sk-deepseek-0000",
        models=[
            {"id": "deepseek-v4-pro", "checked": True, "input": ["text"], "input_source": "declared",
             "reasoning_efforts": ["off", "low", "high", "max"], "reasoning_default": "off"},
        ],
    )
    assert created["params"]["temperature"] is None
    assert created["params"]["max_tokens"] is None
    # 其它可空项也保持 null；非可空项仍用目录默认
    assert created["params"]["top_p"] is None and created["params"]["context_window"] is None
    assert created["params"]["timeout_s"] == 120 and created["params"]["retries"] == 2

    # "重置参数"/清空后保存（PUT params 传 null）→ 仍是 null，不会被回填成旧默认 0.2/4096
    res = api.put(
        f"/local/v1/llm/profiles/{created['id']}",
        json={"params": {"temperature": None, "max_tokens": None}},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["params"]["temperature"] is None and body["params"]["max_tokens"] is None

    # 已有 profile 显式保存过的数值（如测试机上的 temperature=0.6 / max_tokens=4096）不会自动清除
    explicit = create_profile(
        api,
        alias="旧显式值",
        provider="openai",
        base_url=OPENAI,
        api_key="sk-openai-0000",
        models=[{"id": "gpt-5.6", "checked": True, "input": ["text"], "input_source": "declared"}],
        params={"temperature": 0.6, "max_tokens": 4096},
    )
    assert explicit["params"]["temperature"] == 0.6 and explicit["params"]["max_tokens"] == 4096
    # 只改别名（不传 params）→ 显式值保留
    res = api.put(f"/local/v1/llm/profiles/{explicit['id']}", json={"alias": "改名但保留参数"})
    assert res.status_code == 200, res.text
    assert res.json()["params"]["temperature"] == 0.6 and res.json()["params"]["max_tokens"] == 4096
    # 重新读盘/列表也不清
    listed = {item["id"]: item for item in list_profiles(api)}
    assert listed[explicit["id"]]["params"]["temperature"] == 0.6
    assert listed[explicit["id"]]["params"]["max_tokens"] == 4096
    # 用户主动清空并保存 → 才变成 null（之后请求不再发送）
    res = api.put(
        f"/local/v1/llm/profiles/{explicit['id']}",
        json={"params": {"temperature": None, "max_tokens": None}},
    )
    assert res.status_code == 200, res.text
    assert res.json()["params"]["temperature"] is None and res.json()["params"]["max_tokens"] is None


def test_profile_validation_errors(api: Asgi):
    cases = [
        ({"provider": "nope"}, "unknown provider"),
        ({"provider": "ollama", "base_url": "ftp://x"}, "bad scheme"),
        ({"provider": "openai-compatible"}, "missing base url"),
        ({"provider": "ollama", "params": {"temperature": 9}}, "temperature range"),
        ({"provider": "ollama", "params": {"thinking": "off"}}, "thinking is model-level"),
        ({"provider": "openai", "models": [{"id": "gpt-5", "reasoning_efforts": ["on"]}]}, "bad reasoning tier"),
        ({"provider": "openai", "models": [{"id": "x", "input": [], "input_source": "manual"}]}, "empty input"),
        ({"provider": "openai", "models": [{"id": "x", "input": ["video"], "input_source": "manual"}]}, "bad modality"),
        ({"provider": "openai", "billing": "api"}, "billing only for mimo"),
        ({"provider": "mimo", "billing": "token-plan", "region": "jp"}, "bad region"),
        ({"provider": "mimo", "region": "cn"}, "region needs billing"),
        ({"provider": "openai", "extra_headers": {"Authorization": "Bearer x"}}, "reserved header"),
        ({"provider": "openai", "params": {"max_tokens": 0}}, "max_tokens range"),
    ]
    for payload, label in cases:
        res = api.post("/local/v1/llm/profiles", json=payload)
        assert res.status_code == 422, f"{label}: {res.status_code} {res.text}"
        assert res.json()["code"] == "LLM_PROFILE_INVALID", f"{label}: {res.text}"
    # 非法输入不落盘
    assert len(list_profiles(api)) == 1


def test_model_level_input_and_reasoning_defaults(api: Asgi):
    # 云厂商自动判定（按模型名）；默认输入/档位由厂商词表来
    created = create_profile(
        api,
        alias="OpenAI 测试",
        provider="openai",
        base_url=OPENAI,
        models=[
            {"id": "gpt-5.6", "checked": True},
            {"id": "gpt-oss-120b", "checked": True},
            {"id": "mystery-gpt", "checked": True},
        ],
    )
    models = {item["id"]: item for item in created["models"]}
    assert models["gpt-5.6"]["input"] == ["text", "image"]
    assert models["gpt-5.6"]["input_source"] == "declared" and models["gpt-5.6"]["vision"] is True
    assert models["gpt-oss-120b"]["input"] == ["text"] and models["gpt-oss-120b"]["vision"] is False
    assert models["mystery-gpt"]["vision"] is None and models["mystery-gpt"]["input_source"] == "unknown"
    for item in models.values():
        assert item["reasoning_efforts"] == ["off", "minimal", "low", "medium", "high", "xhigh", "max"]
        assert item["reasoning_default"] == "off"


def test_model_manual_vision_override_and_reasoning_subset(api: Asgi):
    created = create_profile(
        api,
        alias="手标测试",
        provider="openai-compatible",
        base_url=COMPAT,
        models=[
            {
                "id": "gw-vision",
                "checked": True,
                "input": ["text", "image"],
                "input_source": "manual",
                "reasoning_efforts": ["off", "low", "high"],
                "reasoning_default": "high",
            },
            {"id": "gw-text", "checked": True, "input": ["text"], "input_source": "manual"},
        ],
    )
    first, second = created["models"]
    assert first["vision"] is True and first["input_source"] == "manual"
    assert first["reasoning_efforts"] == ["off", "low", "high"]
    assert first["reasoning_default"] == "high"
    assert second["vision"] is False and second["reasoning_efforts"] == ["off", "low", "medium", "high"]
    # 默认档位不在 efforts 里 → 回落到 off
    res = api.put(
        f"/local/v1/llm/profiles/{created['id']}",
        json={"models": [{"id": "gw-vision", "checked": True, "input": ["text", "image"], "input_source": "manual",
                          "reasoning_efforts": ["low", "high"], "reasoning_default": "medium"}]},
    )
    assert res.status_code == 200
    assert res.json()["models"][0]["reasoning_default"] == "low"


def test_mimo_billing_region_autofills_base_url(api: Asgi):
    token_plan = create_profile(api, alias="MiMo Token Plan", provider="mimo", billing="token-plan", region="cn")
    assert token_plan["base_url"] == "https://token-plan-cn.xiaomimimo.com/v1"
    assert token_plan["billing"] == "token-plan" and token_plan["region"] == "cn"
    by_api = create_profile(api, alias="MiMo 按量", provider="mimo", billing="api")
    assert by_api["base_url"] == MIMO_API and by_api["region"] == "cn"
    sg = create_profile(api, alias="MiMo SG", provider="mimo", billing="token-plan", region="sg")
    assert sg["base_url"] == "https://token-plan-sg.xiaomimimo.com/v1"
    # 更新计费方式 → 未手改过 base_url 时跟着换默认端点
    res = api.put(f"/local/v1/llm/profiles/{token_plan['id']}", json={"billing": "api", "region": "cn"})
    assert res.status_code == 200
    assert res.json()["base_url"] == MIMO_API
    # 用户手改过 base_url → 不动
    res = api.put(f"/local/v1/llm/profiles/{by_api['id']}", json={"base_url": "http://custom-mimo.mock/v1"})
    res = api.put(f"/local/v1/llm/profiles/{by_api['id']}", json={"billing": "token-plan", "region": "cn"})
    assert res.json()["base_url"] == "http://custom-mimo.mock/v1"


def test_is_default_is_never_auto_and_can_be_set_explicitly(api: Asgi):
    items = list_profiles(api)
    assert all(item["is_default"] is False for item in items)
    extra = create_profile(api, alias="第二配置", provider="openai-compatible", base_url=COMPAT)
    first, second = items[0]["id"], extra["id"]
    res = api.put(f"/local/v1/llm/profiles/{first}", json={"is_default": True})
    assert res.json()["is_default"] is True
    res = api.put(f"/local/v1/llm/profiles/{second}", json={"is_default": True})
    assert res.json()["is_default"] is True
    flags = {item["id"]: item["is_default"] for item in list_profiles(api)}
    assert flags[first] is False and flags[second] is True
    # 删除默认 → 不会自动把别人变成默认
    api.delete(f"/local/v1/llm/profiles/{second}")
    assert all(item["is_default"] is False for item in list_profiles(api))


# ---------------------------------------------------------------------------
# 4. Key：只写不读 / DPAPI / 覆盖 / 篡改
# ---------------------------------------------------------------------------
def test_key_is_write_only_and_encrypted(api: Asgi, app, upstream: Upstream):
    created = create_profile(
        api,
        alias="带 Key 的配置",
        provider="openai-compatible",
        base_url=COMPAT,
        api_key="sk-secret-abcdef-7788",
        models=[{"id": "gw-model-a", "checked": True, "input": ["text"], "input_source": "manual"}],
    )
    pid = created["id"]
    assert created["has_api_key"] is True
    assert created["api_key_stored"] is True
    assert created["api_key_needs_reentry"] is False
    assert created["api_key_preview"] == "…7788"
    assert "sk-secret-abcdef-7788" not in json.dumps(created, ensure_ascii=False)

    listed = api.get("/local/v1/llm/profiles")
    assert "sk-secret-abcdef-7788" not in listed.text
    item = next(p for p in listed.json()["items"] if p["id"] == pid)
    assert item["has_api_key"] is True and item["api_key_preview"] == "…7788"

    # 落盘：profiles 文件没有 key；secrets 文件没有明文；config.toml 没被碰
    data_dir = app.state.settings.data_dir
    profiles_text = (data_dir / "llm_profiles.json").read_text(encoding="utf-8")
    secrets_text = (data_dir / "secrets.json").read_text(encoding="utf-8")
    assert "sk-secret-abcdef-7788" not in profiles_text
    assert "sk-secret-abcdef-7788" not in secrets_text
    assert "api_key" not in profiles_text
    if os.name == "nt":
        assert "dpapi:" in secrets_text
        assert app.state.secrets.encrypted is True
        assert app.state.secrets.backend == "dpapi"
    else:
        assert app.state.secrets.backend == "file"

    # 覆盖：PUT 新 key → 旧 key 失效（实际请求带新 key）
    res = api.put(f"/local/v1/llm/profiles/{pid}", json={"api_key": "sk-new-key-5566"})
    assert res.status_code == 200
    assert res.json()["api_key_preview"] == "…5566"
    assert "sk-new-key-5566" not in res.text
    test_res = api.post(f"/local/v1/llm/profiles/{pid}/test", json={})
    assert test_res.status_code == 200 and test_res.json()["ok"] is True, test_res.text
    auth = upstream.last.headers.get("authorization")
    assert auth == "Bearer sk-new-key-5566"
    assert "sk-secret-abcdef-7788" not in json.dumps(test_res.json())

    # 不传 key = 保留原 key
    res = api.put(f"/local/v1/llm/profiles/{pid}", json={"alias": "只改别名"})
    assert res.json()["has_api_key"] is True and res.json()["api_key_preview"] == "…5566"
    # 空串 key = 保留
    res = api.put(f"/local/v1/llm/profiles/{pid}", json={"api_key": ""})
    assert res.json()["has_api_key"] is True
    # clear_api_key = 删除
    res = api.put(f"/local/v1/llm/profiles/{pid}", json={"clear_api_key": True})
    assert res.json()["has_api_key"] is False and res.json()["api_key_stored"] is False
    assert res.json()["api_key_preview"] is None
    fresh = api.get("/local/v1/llm/models")
    assert fresh.status_code == 200


def test_key_decrypt_failure_is_treated_as_unconfigured_not_deleted(api: Asgi, app, upstream: Upstream):
    created = create_profile(
        api,
        alias="会被篡改",
        provider="openai-compatible",
        base_url=COMPAT,
        api_key="sk-tamper-0000",
        models=[{"id": "gw-model-a", "checked": True, "input": ["text"], "input_source": "manual"}],
    )
    pid = created["id"]
    data_dir = app.state.settings.data_dir
    path = data_dir / "secrets.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    ref = f"profile:{pid}"
    document["entries"][ref]["api_key_enc"] = "dpapi:AAAA"  # 篡改（两种后端都解不开）
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    # GET：configured=false（如实），但 stored 仍 true + 提示重填；**不自动清**
    listed = api.get("/local/v1/llm/profiles").json()["items"]
    item = next(p for p in listed if p["id"] == pid)
    assert item["has_api_key"] is False
    assert item["api_key_stored"] is True
    assert item["api_key_needs_reentry"] is True
    assert item["api_key_error"] == "decrypt_failed"
    assert item["api_key_preview"] == "…0000"  # 掩码来自单独存的 last4，无需解密
    still = json.loads(path.read_text(encoding="utf-8"))
    assert ref in still["entries"], "解密失败不能自动清除"

    # 拉模型 / 测试连接：明确要求重填，且不发请求
    before = len(upstream.requests)
    fetch = api.post(f"/local/v1/llm/profiles/{pid}/fetch-models", json={}).json()
    assert fetch["ok"] is False and fetch["code"] == "LLM_API_KEY_UNDECRYPTABLE"
    test = api.post(f"/local/v1/llm/profiles/{pid}/test", json={}).json()
    assert test["ok"] is False and test["code"] == "LLM_API_KEY_UNDECRYPTABLE"
    assert len(upstream.requests) == before, "解不开的 key 不应发出去"
    # 覆盖写入新 key → 恢复可用
    res = api.put(f"/local/v1/llm/profiles/{pid}", json={"api_key": "sk-recovered-1111"})
    assert res.json()["has_api_key"] is True and res.json()["api_key_needs_reentry"] is False
    ok = api.post(f"/local/v1/llm/profiles/{pid}/test", json={}).json()
    assert ok["ok"] is True


def test_dpapi_roundtrip_and_tamper(tmp_path: Path):
    if os.name != "nt":
        pytest.skip("DPAPI 仅 Windows")
    store = DpapiSecretStore(tmp_path)
    assert store.backend == "dpapi" and store.encrypted is True
    store.set("profile:lp_x", "sk-dpapi-roundtrip-2468")
    raw = (tmp_path / "secrets.json").read_text(encoding="utf-8")
    assert "sk-dpapi-roundtrip-2468" not in raw
    document = json.loads(raw)
    entry = document["entries"]["profile:lp_x"]
    assert entry["api_key_enc"].startswith("dpapi:")
    assert entry["last4"] == "2468"
    # 密文含 DPAPI 头部（base64 解码后以 01 00 00 00 开头）
    assert base64.b64decode(entry["api_key_enc"][len("dpapi:") :])[:4] == b"\x01\x00\x00\x00"
    assert store.read("profile:lp_x").value == "sk-dpapi-roundtrip-2468"
    # preview 走 last4，不依赖解密
    assert store.preview("profile:lp_x") == "…2468"
    # 篡改 → decrypt_failed（present 保留）
    entry["api_key_enc"] = "dpapi:" + base64.b64encode(b"\x01\x00\x00\x00garbage").decode()
    (tmp_path / "secrets.json").write_text(json.dumps(document), encoding="utf-8")
    result = store.read("profile:lp_x")
    assert result.value is None and result.present is True and result.error == "decrypt_failed"
    assert store.describe("profile:lp_x")["configured"] is False
    assert store.describe("profile:lp_x")["stored"] is True
    # 旧版明文 entries → 自动迁移成 DPAPI 密文
    legacy_file = tmp_path / "legacy_secrets.json"
    legacy_file.write_text(json.dumps({"version": 1, "entries": {"legacy": "sk-legacy-plain-1357"}}), encoding="utf-8")
    migrating = DpapiSecretStore(tmp_path, filename="legacy_secrets.json")
    assert migrating.read("legacy").value == "sk-legacy-plain-1357"
    migrated_text = legacy_file.read_text(encoding="utf-8")
    assert "sk-legacy-plain-1357" not in migrated_text
    assert "dpapi:" in migrated_text
    # 删除
    assert migrating.delete("legacy") is True
    assert migrating.read("legacy").value is None
    assert migrating.delete("legacy") is False


def test_file_secret_store_fallback_is_explicitly_unencrypted(tmp_path: Path):
    store = FileSecretStore(tmp_path)
    assert store.backend == "file" and store.encrypted is False
    store.set("legacy", "sk-file-fallback-1234")
    assert store.read("legacy").value == "sk-file-fallback-1234"
    assert store.preview("legacy") == "…1234"
    # 明确标成 plain: → 不是"假装加密"
    document = json.loads((tmp_path / "secrets.json").read_text(encoding="utf-8"))
    assert document["encrypted"] is False
    assert document["entries"]["legacy"]["api_key_enc"].startswith("plain:")


# ---------------------------------------------------------------------------
# 5. 获取模型并勾选（fetch-models）与模型级能力
# ---------------------------------------------------------------------------
def test_fetch_models_ollama_probes_capabilities(api: Asgi, upstream: Upstream):
    res = api.post("/local/v1/llm/profiles/fetch-models", json={"provider": "ollama", "base_url": OLLAMA})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and body["endpoint"] == "/api/tags"
    assert body["total"] == 3
    models = {item["id"]: item for item in body["models"]}
    vision_model = models["gemma4:E4B-Q6"]
    assert vision_model["input"] == ["text", "image"]
    assert vision_model["input_source"] == "probed"
    assert vision_model["vision"] is True
    assert vision_model["reasoning_efforts"] == ["off", "on"]
    assert vision_model["context_window"] == 131072
    assert vision_model["checked"] is False  # 新获取的模型默认不勾选
    text_model = models["text-only:1b"]
    assert text_model["input"] == ["text"] and text_model["input_source"] == "probed"
    assert text_model["vision"] is False
    assert text_model["reasoning_efforts"] == ["off"]  # capabilities 无 thinking → 没有 on
    flaky = models["flaky:7b"]
    assert flaky["input_source"] == "unknown" and flaky["vision"] is None
    assert flaky["reasoning_efforts"] == ["off", "on"]  # show 失败 → 未探测，给完整词表由用户定
    # /api/show 每个模型各一次
    show_calls = [r for r in upstream.requests if r.url.path == "/api/show"]
    assert {json.loads(r.content)["model"] for r in show_calls} == {"gemma4:E4B-Q6", "text-only:1b", "flaky:7b"}
    # 回复里不含 checked=true（前端弹窗按"已配置默认勾选"逻辑合并）
    assert all(item["checked"] is False for item in body["models"])


def test_fetch_models_openai_rules_and_anthropic_native(api: Asgi, upstream: Upstream):
    # OpenAI 兼容网关：能力未知 → 待检测，模型默认不勾
    compat = api.post(
        "/local/v1/llm/profiles/fetch-models", json={"provider": "openai-compatible", "base_url": COMPAT}
    ).json()
    assert compat["ok"] is True and compat["total"] == 2
    assert all(item["input"] == ["text"] and item["input_source"] == "unknown" for item in compat["models"])
    assert all(item["vision"] is None for item in compat["models"])
    assert all(item["reasoning_efforts"] == ["off", "low", "medium", "high"] for item in compat["models"])

    # OpenAI：按名单
    openai = api.post(
        "/local/v1/llm/profiles/fetch-models",
        json={"provider": "openai", "base_url": OPENAI, "api_key": "sk-openai-test"},
    ).json()
    assert openai["ok"] is True
    oa = {item["id"]: item for item in openai["models"]}
    assert oa["gpt-5.6"]["input"] == ["text", "image"] and oa["gpt-5.6"]["vision"] is True
    assert oa["gpt-oss-120b"]["vision"] is False and oa["gpt-oss-120b"]["input"] == ["text"]
    assert oa["text-embedding-3-large"]["vision"] is False
    assert oa["mystery-gpt"]["vision"] is None and oa["mystery-gpt"]["input_source"] == "unknown"
    assert oa["gpt-5.6"]["reasoning_efforts"][-1] == "max"
    # 请求带 Bearer
    models_req = upstream.last_for("/models")
    assert models_req is not None and models_req.headers["authorization"] == "Bearer sk-openai-test"

    # Anthropic 原生：x-api-key + anthropic-version；不传 key 不发请求
    no_key = api.post(
        "/local/v1/llm/profiles/fetch-models", json={"provider": "anthropic", "base_url": ANTHROPIC}
    ).json()
    assert no_key["ok"] is False and no_key["code"] == "LLM_API_KEY_MISSING"
    anth = api.post(
        "/local/v1/llm/profiles/fetch-models",
        json={"provider": "anthropic", "base_url": ANTHROPIC, "api_key": "sk-ant-test"},
    ).json()
    assert anth["ok"] is True and anth["endpoint"] == "/v1/models"
    am = {item["id"]: item for item in anth["models"]}
    assert am["claude-sonnet-5-6"]["input"] == ["text", "image"] and am["claude-sonnet-5-6"]["vision"] is True
    assert am["claude-sonnet-5-6"]["context_window"] == 200000
    assert am["claude-sonnet-5-6"]["max_tokens"] == 64000
    assert am["mystery-model"]["vision"] is None
    assert am["claude-sonnet-5-6"]["reasoning_efforts"] == ["off", "low", "medium", "high", "xhigh", "max"]
    req = upstream.last_for("/v1/models")
    assert req is not None and req.url.host == "anthropic.mock"
    assert req.headers["x-api-key"] == "sk-ant-test"
    assert req.headers["anthropic-version"] == "2026-10-21"
    assert "authorization" not in req.headers


def test_fetch_models_failure_returns_ok_false_not_500(api: Asgi, upstream: Upstream):
    upstream.handler = lambda request: httpx.Response(503, text="gateway down")
    body = api.post(
        "/local/v1/llm/profiles/fetch-models", json={"provider": "openai-compatible", "base_url": COMPAT}
    ).json()
    assert body["ok"] is False
    assert body["code"] == "LLM_UPSTREAM_ERROR"
    assert body["upstream_status"] == 503
    assert body["models"] == [] and body["total"] == 0
    assert "gateway down" in body["detail"]

    upstream.error = httpx.ConnectError("refused")
    body = api.post(
        "/local/v1/llm/profiles/fetch-models", json={"provider": "ollama", "base_url": OLLAMA}
    ).json()
    assert body["ok"] is False and body["code"] == "LLM_UNREACHABLE"


def test_fetch_models_saved_profile_uses_saved_key_and_overrides(api: Asgi, upstream: Upstream):
    created = create_profile(
        api,
        alias="带 Key",
        provider="openai-compatible",
        base_url=COMPAT,
        api_key="sk-saved-1111",
    )
    pid = created["id"]
    body = api.post(f"/local/v1/llm/profiles/{pid}/fetch-models", json={}).json()
    assert body["ok"] is True
    assert upstream.last_for("/models").headers["authorization"] == "Bearer sk-saved-1111"
    # 覆盖 key（草稿里刚输入、尚未保存）
    body = api.post(f"/local/v1/llm/profiles/{pid}/fetch-models", json={"api_key": "sk-draft-2222"}).json()
    assert body["ok"] is True
    assert upstream.last_for("/models").headers["authorization"] == "Bearer sk-draft-2222"
    # 覆盖 base_url（表单里刚改的端点）
    body = api.post(
        f"/local/v1/llm/profiles/{pid}/fetch-models",
        json={"base_url": "http://other-gw.mock/v1", "api_key": "sk-draft-2222"},
    ).json()
    assert body["ok"] is False  # other-gw.mock 无 /models → 404 → 502
    assert upstream.last_for("/models").url.host == "other-gw.mock"
    # 别名 probe-models（调研-补充的命名）
    body = api.post(f"/local/v1/llm/profiles/{pid}/probe-models", json={}).json()
    assert body["ok"] is True
    body = api.post(
        "/local/v1/llm/profiles/probe-models", json={"provider": "openai-compatible", "base_url": COMPAT}
    ).json()
    assert body["ok"] is True


def test_models_endpoint_lists_only_checked_models(api: Asgi):
    a = create_profile(
        api,
        alias="配置 A",
        provider="openai-compatible",
        base_url=COMPAT,
        models=[
            {"id": "gw-model-a", "checked": True, "input": ["text", "image"], "input_source": "manual",
             "reasoning_efforts": ["off", "low"], "reasoning_default": "low"},
            {"id": "gw-model-b", "checked": False},
        ],
    )
    b = create_profile(
        api,
        alias="配置 B",
        provider="ollama",
        base_url=OLLAMA,
        models=[{"id": "gemma4:E4B-Q6", "checked": True, "input": ["text"], "input_source": "manual"}],
    )
    disabled = create_profile(api, alias="停用配置", provider="ollama", base_url=OLLAMA,
                              models=[{"id": "x", "checked": True, "input": ["text"], "input_source": "manual"}],
                              enabled=False)
    body = api.get("/local/v1/llm/models").json()
    assert body["total"] == 2
    by_model = {item["model"]: item for item in body["items"]}
    assert by_model["gw-model-a"]["profile_id"] == a["id"]
    assert by_model["gw-model-a"]["vision"] is True
    assert by_model["gw-model-a"]["reasoning_efforts"] == ["off", "low"]
    assert by_model["gw-model-a"]["reasoning_default"] == "low"
    assert by_model["gemma4:E4B-Q6"]["profile_alias"] == "配置 B"
    assert by_model["gemma4:E4B-Q6"]["vision"] is False
    assert disabled["id"] not in {item["profile_id"] for item in body["items"]}
    assert "gw-model-b" not in by_model


# ---------------------------------------------------------------------------
# 6. 测试连接 / 对话：各协议 payload 与思考档位
# ---------------------------------------------------------------------------
def test_new_deepseek_profile_chat_omits_temperature_and_max_tokens_until_explicitly_set(
    api: Asgi, upstream: Upstream
):
    """Round18：新建 profile 后 chat 首请求不发送 temperature/max_tokens；显式填写才发送。"""
    created = create_profile(
        api,
        alias="DeepSeek 默认参数",
        provider="deepseek",
        base_url="http://deepseek.mock/v1",
        api_key="sk-deepseek-0000",
        models=[
            {"id": "deepseek-v4-pro", "checked": True, "input": ["text"], "input_source": "declared",
             "reasoning_efforts": ["off", "low", "high", "max"], "reasoning_default": "off"},
        ],
    )
    pid = created["id"]
    res = api.post(
        "/local/v1/llm/chat",
        json={"profile_id": pid, "model": "deepseek-v4-pro", "reasoning": "off", "prompt": "你好"},
    )
    assert res.status_code == 200, res.text
    payload = upstream.last_json
    assert payload["stream"] is False
    assert "temperature" not in payload and "max_tokens" not in payload and "top_p" not in payload
    assert payload["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in payload

    # 思考开启：thinking.enabled + reasoning_effort，但仍不发送温度/输出预算
    res = api.post(
        "/local/v1/llm/chat",
        json={"profile_id": pid, "model": "deepseek-v4-pro", "reasoning": "high", "prompt": "你好"},
    )
    assert res.status_code == 200, res.text
    payload = upstream.last_json
    assert payload["thinking"] == {"type": "enabled"} and payload["reasoning_effort"] == "high"
    assert "temperature" not in payload and "max_tokens" not in payload

    # 用户显式填写 temperature / max_tokens → 按值发送
    res = api.put(
        f"/local/v1/llm/profiles/{pid}",
        json={"params": {"temperature": 0.6, "max_tokens": 2048}},
    )
    assert res.status_code == 200, res.text
    res = api.post(
        "/local/v1/llm/chat",
        json={"profile_id": pid, "model": "deepseek-v4-pro", "reasoning": "off", "prompt": "你好"},
    )
    assert res.status_code == 200, res.text
    payload = upstream.last_json
    assert payload["temperature"] == 0.6 and payload["max_tokens"] == 2048

    # 清空并保存 → 再次不发送（不会被默认回填）
    res = api.put(
        f"/local/v1/llm/profiles/{pid}",
        json={"params": {"temperature": None, "max_tokens": None}},
    )
    assert res.status_code == 200, res.text
    res = api.post(
        "/local/v1/llm/chat",
        json={"profile_id": pid, "model": "deepseek-v4-pro", "reasoning": "off", "prompt": "你好"},
    )
    assert res.status_code == 200, res.text
    payload = upstream.last_json
    assert "temperature" not in payload and "max_tokens" not in payload


def test_new_ollama_profile_chat_omits_options_until_explicitly_set(api: Asgi, upstream: Upstream):
    """Round18：新建 Ollama profile 的 options 不含 temperature/num_predict（含 reasoning=on）。"""
    created = create_profile(
        api,
        alias="Ollama 默认参数",
        provider="ollama",
        base_url=OLLAMA,
        models=[
            {"id": "gemma4:E4B-Q6", "checked": True, "input": ["text", "image"], "input_source": "probed",
             "reasoning_efforts": ["off", "on"], "reasoning_default": "off"},
        ],
    )
    assert created["params"]["temperature"] is None and created["params"]["max_tokens"] is None
    pid = created["id"]
    res = api.post(
        "/local/v1/llm/chat",
        json={"profile_id": pid, "model": "gemma4:E4B-Q6", "reasoning": "off", "prompt": "你好"},
    )
    assert res.status_code == 200, res.text
    payload = upstream.last_json
    assert payload["think"] is False
    options = payload["options"]
    assert "temperature" not in options and "top_p" not in options and "num_predict" not in options

    # reasoning=on：think 显式 True；仍不发 num_predict（首试不抬到 8192）
    res = api.post(
        "/local/v1/llm/chat",
        json={"profile_id": pid, "model": "gemma4:E4B-Q6", "reasoning": "on", "prompt": "你好"},
    )
    assert res.status_code == 200, res.text
    payload = upstream.last_json
    assert payload["think"] is True
    assert "num_predict" not in payload["options"] and "temperature" not in payload["options"]

    # 显式填写 → options.temperature / options.num_predict 按值发送（max_tokens→num_predict）
    res = api.put(
        f"/local/v1/llm/profiles/{pid}",
        json={"params": {"temperature": 0.5, "max_tokens": 1024}},
    )
    assert res.status_code == 200, res.text
    res = api.post(
        "/local/v1/llm/chat",
        json={"profile_id": pid, "model": "gemma4:E4B-Q6", "reasoning": "off", "prompt": "你好"},
    )
    assert res.status_code == 200, res.text
    payload = upstream.last_json
    assert payload["options"]["temperature"] == 0.5
    assert payload["options"]["num_predict"] == 1024


def test_ollama_test_and_chat_respect_model_level_reasoning(api: Asgi, upstream: Upstream):
    created = create_profile(
        api,
        alias="本机测试",
        provider="ollama",
        base_url=OLLAMA,
        models=[
            {"id": "gemma4:E4B-Q6", "checked": True, "input": ["text", "image"], "input_source": "probed",
             "reasoning_efforts": ["off", "on"], "reasoning_default": "off"},
        ],
        params={"temperature": 0.3, "max_tokens": 512},
    )
    pid = created["id"]
    # 默认档位 off → 显式 think:false；测试用短输出 64
    res = api.post(f"/local/v1/llm/profiles/{pid}/test", json={}).json()
    assert res["ok"] is True, res
    assert res["provider"] == "ollama" and res["endpoint"] == "/api/generate"
    assert res["think_sent"] is False and res["reasoning"] == "off"
    assert res["model"] == "gemma4:E4B-Q6"
    assert res["latency_ms"] is not None
    assert res["usage"] == {
        "uncached_in": 17, "cache_read": 0, "cache_write": 0, "out": 13,
        "reasoning": 0, "total": 30, "precision": "exact", "source": "ollama_native",
    }
    payload = upstream.last_json
    assert payload["think"] is False  # 永远显式
    assert payload["options"]["num_predict"] == 64
    assert payload["options"]["temperature"] == 0.3

    # 显式档位 on → think:true
    res = api.post(f"/local/v1/llm/profiles/{pid}/test", json={"reasoning": "on"}).json()
    assert res["ok"] is True and res["think_sent"] is True and res["reasoning"] == "on"
    assert upstream.last_json["think"] is True

    # 对话（快捷切换：profile_id + model + reasoning）
    res = api.post(
        "/local/v1/llm/chat",
        json={"profile_id": pid, "model": "gemma4:E4B-Q6", "reasoning": "off", "prompt": "你好", "num_predict": 30},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and body["profile_id"] == pid
    assert body["model"] == "gemma4:E4B-Q6"
    assert body["reasoning"] == "off"
    assert body["content"] == "本地回复"
    payload = upstream.last_json
    assert payload["think"] is False
    assert payload["options"]["num_predict"] == 30  # 请求级 num_predict 覆盖
    assert body["usage"]["precision"] == "exact"

    # 非法档位 → 422
    res = api.post("/local/v1/llm/chat", json={"profile_id": pid, "prompt": "x", "reasoning": "high"})
    assert res.status_code == 422
    assert res.json()["code"] == "LLM_REASONING_INVALID"


def test_openai_test_payload_and_usage_buckets(api: Asgi, upstream: Upstream):
    created = create_profile(
        api,
        alias="OpenAI 测试",
        provider="openai",
        base_url=OPENAI,
        api_key="sk-openai-0000",
        models=[
            {"id": "gpt-5.6", "checked": True, "input": ["text", "image"], "input_source": "declared",
             "reasoning_efforts": ["off", "low", "high"], "reasoning_default": "high"},
        ],
        params={"temperature": 0.4, "max_tokens": 2048},
    )
    pid = created["id"]
    res = api.post(f"/local/v1/llm/profiles/{pid}/test", json={}).json()
    assert res["ok"] is True, res
    assert res["endpoint"] == "/chat/completions"
    assert res["reasoning"] == "high"  # 模型行默认档位
    payload = upstream.last_json
    assert payload["model"] == "gpt-5.6"
    assert payload["max_completion_tokens"] == 64  # 测试短请求（不是默认 2048）
    assert payload["reasoning_effort"] == "high"
    # reasoning≠off 时不发 temperature（防 400）
    assert "temperature" not in payload and "top_p" not in payload
    assert upstream.last.headers["authorization"] == "Bearer sk-openai-0000"
    # usage 分桶：uncached = prompt 10 − cached 3 = 7；reasoning=2 ⊆ out=8；total 18（不重复加 reasoning）
    usage = res["usage"]
    assert usage["uncached_in"] == 7
    assert usage["cache_read"] == 3
    assert usage["out"] == 8
    assert usage["reasoning"] == 2
    assert usage["total"] == 18
    assert usage["precision"] == "exact"

    # 档位 off → reasoning_effort:none，且发送 temperature
    res = api.post(f"/local/v1/llm/profiles/{pid}/test", json={"reasoning": "off"}).json()
    assert res["ok"] is True
    payload = upstream.last_json
    assert payload["reasoning_effort"] == "none"
    assert payload["temperature"] == 0.4


def test_anthropic_native_payload_and_usage(api: Asgi, upstream: Upstream):
    created = create_profile(
        api,
        alias="Claude 测试",
        provider="anthropic",
        base_url=ANTHROPIC,
        api_key="sk-ant-1234",
        models=[
            {"id": "claude-sonnet-5-6", "checked": True, "input": ["text", "image"], "input_source": "declared",
             "reasoning_efforts": ["off", "low", "high"], "reasoning_default": "off"},
        ],
        params={"temperature": 0.5, "max_tokens": 4096},
    )
    pid = created["id"]
    res = api.post(f"/local/v1/llm/profiles/{pid}/test", json={}).json()
    assert res["ok"] is True, res
    assert res["endpoint"] == "/v1/messages"
    assert res["content"] == "Claude 回复"
    req = upstream.last_for("/v1/messages")
    assert req is not None and req.url.host == "anthropic.mock"
    assert req.headers["x-api-key"] == "sk-ant-1234"
    assert req.headers["anthropic-version"] == "2026-10-21"
    assert "authorization" not in req.headers
    payload = upstream.last_json
    assert payload["model"] == "claude-sonnet-5-6"
    assert payload["max_tokens"] == 64  # 测试短请求
    assert payload["thinking"] == {"type": "disabled"}
    assert "temperature" not in payload and "top_p" not in payload  # Anthropic 2026 无这两项
    assert "output_config" not in payload
    assert payload["messages"][0]["role"] == "user"
    assert payload["messages"][0]["content"][0]["type"] == "text"
    # Anthropic usage：总量 = input + cache_creation + cache_read + out
    usage = res["usage"]
    assert usage["uncached_in"] == 10
    assert usage["cache_read"] == 2
    assert usage["cache_write"] == 1
    assert usage["out"] == 5
    assert usage["total"] == 18
    assert usage["reasoning"] == 0
    assert usage["precision"] == "exact"

    # 档位 high → adaptive + output_config.effort；system 消息提升为顶层 system
    res = api.post(
        "/local/v1/llm/chat",
        json={
            "profile_id": pid,
            "model": "claude-sonnet-5-6",
            "reasoning": "high",
            "messages": [
                {"role": "system", "content": "你是翻译"},
                {"role": "user", "content": "こんにちは"},
            ],
        },
    )
    assert res.status_code == 200, res.text
    payload = upstream.last_json
    assert payload["thinking"] == {"type": "adaptive"}
    assert payload["output_config"] == {"effort": "high"}
    assert payload["system"] == "你是翻译"
    assert [m["role"] for m in payload["messages"]] == ["user"]


def test_anthropic_400_fallback_removes_thinking(api: Asgi, upstream: Upstream):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "anthropic.mock" and request.url.path == "/v1/messages":
            calls["n"] += 1
            body = json.loads(request.read() or b"{}")
            if "thinking" in body:
                return httpx.Response(400, json={"error": {"message": "thinking disabled not supported"}})
            return httpx.Response(
                200,
                json={
                    "model": body.get("model"),
                    "content": [{"type": "text", "text": "降级成功"}],
                    "usage": {"input_tokens": 3, "output_tokens": 2},
                },
            )
        return default_handler(request)

    upstream.handler = handler
    created = create_profile(
        api,
        alias="Claude 降级",
        provider="anthropic",
        base_url=ANTHROPIC,
        api_key="sk-ant-1234",
        models=[{"id": "claude-sonnet-5-6", "checked": True, "input": ["text", "image"],
                 "input_source": "declared", "reasoning_default": "off"}],
    )
    res = api.post(f"/local/v1/llm/profiles/{created['id']}/test", json={}).json()
    assert res["ok"] is True, res
    assert res["content"] == "降级成功"
    assert res["fallback_retry"] == "removed_thinking"
    assert calls["n"] == 2
    assert "thinking" not in upstream.last_json


def test_openai_400_fallback_removes_sampling(api: Asgi, upstream: Upstream):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "openai.mock" and request.url.path.endswith("/chat/completions"):
            calls["n"] += 1
            body = json.loads(request.read() or b"{}")
            if "temperature" in body:
                return httpx.Response(400, json={"error": {"message": "temperature not supported"}})
            return httpx.Response(
                200,
                json={
                    "model": body.get("model"),
                    "choices": [{"message": {"content": "采样降级成功"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
                },
            )
        return default_handler(request)

    upstream.handler = handler
    created = create_profile(
        api,
        alias="OpenAI 降级",
        provider="openai",
        base_url=OPENAI,
        api_key="sk-openai-0000",
        models=[{"id": "gpt-5.6", "checked": True, "input": ["text", "image"], "input_source": "declared"}],
        params={"temperature": 0.6},
    )
    res = api.post(f"/local/v1/llm/profiles/{created['id']}/test", json={"reasoning": "off"}).json()
    assert res["ok"] is True, res
    assert res["fallback_retry"] == "removed_sampling"
    assert calls["n"] == 2
    assert "temperature" not in upstream.last_json


def test_test_failure_returns_ok_false_with_code(api: Asgi, upstream: Upstream):
    created = create_profile(
        api,
        alias="会失败",
        provider="openai-compatible",
        base_url=COMPAT,
        models=[{"id": "gw-model-a", "checked": True, "input": ["text"], "input_source": "manual"}],
    )
    upstream.error = httpx.ConnectError("refused")
    res = api.post(f"/local/v1/llm/profiles/{created['id']}/test", json={})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is False and body["code"] == "LLM_UNREACHABLE"
    assert body["latency_ms"] is not None
    # 没有勾选模型 → 明确提示（不发请求）
    empty = create_profile(api, alias="空配置", provider="openai-compatible", base_url=COMPAT)
    before = len(upstream.requests)
    body = api.post(f"/local/v1/llm/profiles/{empty['id']}/test", json={}).json()
    assert body["ok"] is False and body["code"] == "LLM_NO_MODEL"
    assert len(upstream.requests) == before
    # 缺 Key → 明确提示（不发请求）
    cloud = create_profile(
        api, alias="缺 Key", provider="openai", base_url=OPENAI,
        models=[{"id": "gpt-5.6", "checked": True, "input": ["text"], "input_source": "manual"}],
    )
    body = api.post(f"/local/v1/llm/profiles/{cloud['id']}/test", json={}).json()
    assert body["ok"] is False and body["code"] == "LLM_API_KEY_MISSING"
    assert len(upstream.requests) == before


def test_chat_profile_model_defaults_to_first_checked_and_errors(api: Asgi, upstream: Upstream):
    created = create_profile(
        api,
        alias="聊天",
        provider="openai-compatible",
        base_url=COMPAT,
        api_key="sk-chat-0000",
        models=[{"id": "gw-model-b", "checked": True, "input": ["text"], "input_source": "manual"}],
    )
    pid = created["id"]
    res = api.post("/local/v1/llm/chat", json={"profile_id": pid, "prompt": "hi"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["model"] == "gw-model-b"  # 未指定 model → 第一个已勾选
    assert body["content"] == "兼容端点回复"
    assert body["usage"]["uncached_in"] == 7 and body["usage"]["cache_read"] == 3
    assert body["usage"]["total"] == 18 and body["usage"]["reasoning"] == 2
    # 未勾选任何模型 → 422 LLM_NO_MODEL
    empty = create_profile(api, alias="空聊天", provider="openai-compatible", base_url=COMPAT)
    res = api.post("/local/v1/llm/chat", json={"profile_id": empty["id"], "prompt": "hi"})
    assert res.status_code == 422 and res.json()["code"] == "LLM_NO_MODEL"
    # 不存在的 profile → 404；非法 id → 400
    missing_id = "lp_" + new_ulid()
    res = api.post("/local/v1/llm/chat", json={"profile_id": missing_id, "prompt": "hi"})
    assert res.status_code == 404 and res.json()["code"] == "LLM_PROFILE_NOT_FOUND"
    res = api.post("/local/v1/llm/chat", json={"profile_id": "not-an-id", "prompt": "hi"})
    assert res.status_code == 400 and res.json()["code"] == "LLM_PROFILE_ID_INVALID"
    # 停用配置 → 409
    disabled = create_profile(
        api, alias="停用", provider="openai-compatible", base_url=COMPAT, enabled=False,
        models=[{"id": "gw-model-a", "checked": True, "input": ["text"], "input_source": "manual"}],
    )
    res = api.post("/local/v1/llm/chat", json={"profile_id": disabled["id"], "prompt": "hi"})
    assert res.status_code == 409 and res.json()["code"] == "LLM_PROFILE_DISABLED"


# ---------------------------------------------------------------------------
# 7. 用量埋点 + /llm/usage（最小接口；成本估算在 task-100）
# ---------------------------------------------------------------------------
def test_usage_events_recorded_for_test_chat_and_failures(api: Asgi, upstream: Upstream):
    created = create_profile(
        api,
        alias="用量",
        provider="openai-compatible",
        base_url=COMPAT,
        api_key="sk-usage-0000",
        models=[{"id": "gw-model-a", "checked": True, "input": ["text"], "input_source": "manual"}],
    )
    pid = created["id"]
    api.post(f"/local/v1/llm/profiles/{pid}/test", json={})
    api.post("/local/v1/llm/chat", json={"profile_id": pid, "prompt": "hi"})
    # 失败调用（不可达）→ 也记一条 ok=0 / precision=unknown
    upstream.error = httpx.ConnectError("refused")
    api.post(f"/local/v1/llm/chat", json={"profile_id": pid, "prompt": "hi"})
    upstream.error = None
    # 老单配置路径 → profile_id='legacy'（先把老 [llm] 指到 mock 网关，避免碰真 Ollama）
    legacy_cfg = api.put(
        "/local/v1/llm/config",
        json={"provider": "openai", "base_url": COMPAT, "model": "gw-model-a", "api_key": "sk-legacy-0000"},
    )
    assert legacy_cfg.status_code == 200, legacy_cfg.text
    api.post("/local/v1/llm/chat", json={"prompt": "legacy hi"})

    body = api.get("/local/v1/llm/usage").json()
    assert body["total"] == 4
    events = list(reversed(body["items"]))  # 按时间正序看
    assert [e["kind"] for e in events] == ["test", "other", "other", "other"]
    ok_events = [e for e in events if e["ok"] == 1]
    failed = [e for e in events if e["ok"] == 0]
    assert len(ok_events) == 3 and len(failed) == 1
    assert failed[0]["error_code"] == "LLM_UNREACHABLE"
    assert failed[0]["precision"] == "unknown"
    assert failed[0]["tok_total"] == 0
    # OpenAI usage: prompt 10 cached 3 out 8 reasoning 2 → total 18（reasoning 不重复加）
    first = ok_events[0]
    assert first["profile_id"] == pid
    assert first["tok_uncached_in"] == 7
    assert first["tok_cache_read"] == 3
    assert first["tok_out"] == 8
    assert first["tok_reasoning"] == 2
    assert first["tok_total"] == 18
    assert first["precision"] == "exact"
    assert first["reasoning_effort"] == "off"
    assert first["latency_ms"] is not None
    legacy_event = events[-1]
    assert legacy_event["profile_id"] == "legacy"
    # summary 聚合
    summary = body["summary"]
    assert summary["events"] == 4 and summary["ok_events"] == 3 and summary["failed_events"] == 1
    assert summary["tok_out"] == 8 * 3 and summary["tok_total"] == 18 * 3 + 0
    assert summary["tok_reasoning"] == 6
    assert "reasoning ⊆ output" in body["token_rule"]
    assert body["pricing"]["enabled"] is False
    # 按 profile 过滤
    only = api.get("/local/v1/llm/usage", params={"profile_id": pid}).json()
    assert only["total"] == 3 and all(e["profile_id"] == pid for e in only["items"])
    legacy_only = api.get("/local/v1/llm/usage", params={"profile_id": "legacy"}).json()
    assert legacy_only["total"] == 1 and legacy_only["items"][0]["profile_id"] == "legacy"


def test_usage_event_table_created_additively(app):
    tables = {row["name"] for row in app.state.db.query_all("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "llm_usage_event" in tables
    assert app.state.db.schema_version == 3  # add-only：不改 user_version


# ---------------------------------------------------------------------------
# 8. 配置与 Key 绝不上传服务器
# ---------------------------------------------------------------------------
def test_profiles_keys_and_probes_never_touch_server(api: Asgi, server_upstream: Upstream, upstream: Upstream):
    created = create_profile(
        api,
        alias="不上传",
        provider="openai-compatible",
        base_url=COMPAT,
        api_key="sk-never-upload-0000",
        models=[{"id": "gw-model-a", "checked": True, "input": ["text"], "input_source": "manual"}],
    )
    pid = created["id"]
    api.get("/local/v1/llm/profiles")
    api.get("/local/v1/llm/models")
    api.put(f"/local/v1/llm/profiles/{pid}", json={"api_key": "sk-never-upload-1111"})
    api.post(f"/local/v1/llm/profiles/{pid}/fetch-models", json={})
    api.post(f"/local/v1/llm/profiles/{pid}/test", json={})
    api.post("/local/v1/llm/chat", json={"profile_id": pid, "prompt": "hi"})
    api.get("/local/v1/llm/usage")
    api.get("/local/v1/health")
    assert server_upstream.requests == [], "模型商配置 / Key / 探测请求绝不能打到线上服务器（/api 反代）"
    assert upstream.requests, "应直达用户配置的 LLM 端点"
    # 响应里（包括 health）没有任何明文 key
    dumped = json.dumps(
        [
            api.get("/local/v1/llm/profiles").json(),
            api.get("/local/v1/llm/models").json(),
            api.get("/local/v1/llm/usage").json(),
            api.get("/local/v1/health").json(),
        ],
        ensure_ascii=False,
    )
    assert "sk-never-upload" not in dumped
    health = api.get("/local/v1/health").json()
    assert health["local"]["llm"]["key_store"] == ("dpapi" if os.name == "nt" else "file")
    assert health["local"]["llm"]["profiles"]["total"] >= 1
    assert health["local"]["llm"]["profiles"]["checked_models"] == 1


def test_unknown_profile_id_and_corrupt_files(make_app, api: Asgi, tmp_path: Path):
    # 不存在的 profile（合法 id 形态）→ 404
    missing = "lp_" + new_ulid()
    assert api.put(f"/local/v1/llm/profiles/{missing}", json={"alias": "x"}).status_code == 404
    assert api.delete(f"/local/v1/llm/profiles/{missing}").status_code == 404
    assert api.post(f"/local/v1/llm/profiles/{missing}/fetch-models", json={}).status_code == 404
    # 非法 id 形态 → 400
    assert api.put("/local/v1/llm/profiles/abc", json={"alias": "x"}).status_code == 400
    assert api.delete("/local/v1/llm/profiles/abc").status_code == 400
    # profiles 文件损坏 → 409 明确报错（不是 500）；用全新 data_dir（首次加载即损坏）
    data_dir = tmp_path / "corrupt"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "llm_profiles.json").write_text("{not json", encoding="utf-8")
    broken = Asgi(make_app(data_dir=data_dir))
    res = broken.get("/local/v1/llm/profiles")
    assert res.status_code == 409
    assert res.json()["code"] == "LLM_PROFILES_CORRUPT"
    # 非法条目（非 list）同样 409
    (data_dir / "llm_profiles.json").write_text(json.dumps({"profiles": "oops"}), encoding="utf-8")
    broken2 = Asgi(make_app(data_dir=data_dir))
    assert broken2.get("/local/v1/llm/profiles").status_code == 409
    # 修复后可读
    (data_dir / "llm_profiles.json").write_text(json.dumps({"profiles": []}), encoding="utf-8")
    fixed = Asgi(make_app(data_dir=data_dir))
    assert fixed.get("/local/v1/llm/profiles").status_code == 200
    assert fixed.get("/local/v1/llm/profiles").json()["items"] == []


# ---------------------------------------------------------------------------
# 9. task-55（P0 LLM 翻译修复）：MiMo 思考关闭 / JSON 输出约束 / 上游错误摘要
# ---------------------------------------------------------------------------
def _mimo_profile(api: Asgi) -> dict:
    return create_profile(
        api,
        alias="MiMo Flash 测试",
        provider="mimo",
        billing="api",
        region="cn",
        base_url=MIMO_API,
        api_key="sk-mimo-test-0000",
        models=[
            {
                "id": "mimo-v2.6-flash",
                "checked": True,
                "input": ["text", "image"],
                "input_source": "declared",
                "reasoning_efforts": ["off", "on"],
                "reasoning_default": "off",
            }
        ],
        params={"temperature": 0.5, "max_tokens": 4096, "timeout_s": 120},
    )


def test_mimo_off_sends_thinking_disabled_and_json_response_format(api: Asgi, upstream: Upstream):
    """MiMo 默认开思考：off 必须显式 thinking:{type:disabled}（实测不发会产 reasoning）。

    同时验证 format=json → response_format:{type:json_object}（MiMo 2026-12-28 探针支持）。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.read() or b"{}")
            return httpx.Response(
                200,
                json={
                    "model": body.get("model"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": '{"translations":[{"i":0,"text":"你好"}]}',
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 20,
                        "completion_tokens": 12,
                        "total_tokens": 32,
                        "prompt_tokens_details": {"cached_tokens": 0},
                        "completion_tokens_details": {"reasoning_tokens": 0},
                    },
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    upstream.handler = handler
    pid = _mimo_profile(api)["id"]
    res = api.post(
        "/local/v1/llm/chat",
        json={
            "profile_id": pid,
            "model": "mimo-v2.6-flash",
            "reasoning": "off",
            "format": "json",
            "messages": [
                {"role": "system", "content": "只输出 JSON"},
                {"role": "user", "content": "翻译"},
            ],
            "num_predict": 512,
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and body["reasoning"] == "off"
    assert body["content"] == '{"translations":[{"i":0,"text":"你好"}]}'
    payload = upstream.last_json
    assert payload["model"] == "mimo-v2.6-flash"
    assert payload["thinking"] == {"type": "disabled"}
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["max_tokens"] == 512
    assert payload["stream"] is False
    assert "enable_thinking" not in payload
    assert body["usage"]["reasoning"] == 0

    # on → enabled；不带 format 时不附加 response_format
    res = api.post(
        "/local/v1/llm/chat",
        json={
            "profile_id": pid,
            "model": "mimo-v2.6-flash",
            "reasoning": "on",
            "prompt": "只输出 JSON",
        },
    )
    assert res.status_code == 200, res.text
    payload = upstream.last_json
    assert payload["thinking"] == {"type": "enabled"}
    assert "response_format" not in payload


def test_reasoning_only_response_keeps_raw_thinking_and_note(api: Asgi, upstream: Upstream):
    """正文空、内容全在 reasoning_content → 响应保留原始 thinking + note（不丢排查线索）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "model": "mimo-v2.6-flash",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "reasoning_content": '{"translations":[{"i":0,"text":"你好"}]}',
                            },
                            "finish_reason": "length",
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3072, "total_tokens": 3082,
                              "completion_tokens_details": {"reasoning_tokens": 3072}},
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    upstream.handler = handler
    pid = _mimo_profile(api)["id"]
    res = api.post(
        "/local/v1/llm/chat",
        json={"profile_id": pid, "model": "mimo-v2.6-flash", "reasoning": "off", "prompt": "x"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["content"] == ""
    assert body["thinking"] == '{"translations":[{"i":0,"text":"你好"}]}'
    assert "reasoning/thinking" in body["note"]
    assert "finish_reason=length" in body["note"]
    assert "max_tokens" in body["note"]


def test_upstream_500_message_includes_summary_model_and_hint(api: Asgi, upstream: Upstream):
    """Ollama 500：错误里带模型名 + 上游 body 摘要 + 可执行提示（不只是泛化 HTTP 500）。"""
    upstream.handler = lambda request: httpx.Response(
        500,
        json={
            "error": {
                "message": (
                    "llama-server process has terminated: exit status 1: "
                    "error loading model: unknown model architecture: 'mllama'"
                ),
                "type": "api_error",
            }
        },
    )
    created = create_profile(
        api,
        alias="局域网 Ollama",
        provider="ollama",
        base_url=OLLAMA,
        models=[
            {
                "id": "llama3.2-vision:11b",
                "checked": True,
                "input": ["text", "image"],
                "input_source": "manual",
                "reasoning_default": "off",
            }
        ],
    )
    pid = created["id"]
    res = api.post(
        "/local/v1/llm/chat",
        json={"profile_id": pid, "model": "llama3.2-vision:11b", "prompt": "hi"},
    )
    assert res.status_code == 502
    body = res.json()
    assert body["code"] == "LLM_UPSTREAM_ERROR"
    assert body["upstream_status"] == 500
    message = body["message"]
    assert "HTTP 500" in message
    assert "llama3.2-vision:11b" in message
    assert "unknown model architecture" in message
    assert "无法被当前服务加载" in message
    assert "mllama" in body["detail"]


def test_upstream_error_summary_redacts_secret_like_text():
    from moeflow_client.llm.service import _redact_secret_text, _upstream_error_summary

    response = httpx.Response(
        500,
        text="auth failed: Bearer abcdef.ghijkl sk-abcdef1234567890 tp-1234567890abcdef",
    )
    summary = _upstream_error_summary(response)
    assert "abcdef.ghijkl" not in summary
    assert "sk-abcdef1234567890" not in summary
    assert "tp-1234567890abcdef" not in summary
    assert "Bearer ***" in summary
    assert _redact_secret_text("plain text") == "plain text"
