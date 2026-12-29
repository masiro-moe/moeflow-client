"""P2 · 本地 LLM 通道测试（`/local/v1/llm/*`，全程 mock ollama，零网络）。

验收口径：
1. **`think:false` 真的发出去了** —— 发往 ollama 的请求体永远显式带 `think`，
   缺省 `false`（否则思考模型只吐 `thinking`、`response` 永远为空，实测踩过）；
2. 服务不可达 / 超时 / 上游 5xx → **明确的 status 或错误码**，不是裸 500；
3. 健康探测返回模型列表；模型不在列表里 = `model_missing`（仍 200）；
4. OpenAI 兼容端点（`/v1/chat/completions`、`/v1/models`）预留可用，且**不发 think**；
5. `GET/PUT config` 只读写本地 `config.toml`（保留 `[server]` 段与注释），
   **key 只给脱敏预览**；
6. **LLM 配置绝不上传服务器**：配置读写 / 对话全程，反代 mock 上游收到 0 个请求；
7. "测试连接"真发一条短请求并返回延迟与内容。

运行：.venv\\Scripts\\python.exe -m pytest tests/test_p2_llm.py -v
"""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import create_app
from moeflow_client.llm.config import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    DEFAULT_TIMEOUT_S,
    load_llm_config,
    replace_toml_section,
)
from moeflow_client.llm.service import build_ollama_payload, LlmChatRequest

LLM_BASE = "http://llm.test:11434"
SERVER = "http://127.0.0.1:5000"


# ---------------------------------------------------------------------------
# 零网络守卫（只放行回环：asyncio 在 Windows 上会建本地 socketpair）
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
        raise AssertionError(f"P2 LLM 测试禁止外部网络: connect({address!r})")

    def guarded_create_connection(address, *args, **kwargs):
        if _is_local(address):
            return real_create_connection(address, *args, **kwargs)
        attempts.append(repr(address))
        raise AssertionError(f"P2 LLM 测试禁止外部网络: create_connection({address!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    yield attempts
    assert attempts == [], f"发生了外部网络访问: {attempts}"


@pytest.fixture(autouse=True)
def clean_llm_env(monkeypatch):
    """环境变量会覆盖 config.toml，测试里一律清掉（避免开发机环境污染断言）。"""
    for name in (
        "MOEFLOW_LLM_PROVIDER",
        "MOEFLOW_LLM_BASE_URL",
        "MOEFLOW_LLM_MODEL",
        "MOEFLOW_LLM_TEMPERATURE",
        "MOEFLOW_LLM_THINK",
        "MOEFLOW_LLM_TIMEOUT_S",
        "MOEFLOW_LLM_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
class Asgi:
    """ASGI 直连客户端（不启端口）。"""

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


class Upstream:
    """可编排的假 LLM / 假服务器：记录请求、按 handler 返回。"""

    def __init__(self, handler=None):
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []
        self.error: Exception | None = None
        self.handler = handler or ollama_handler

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


def ollama_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/api/tags":
        return httpx.Response(
            200, json={"models": [{"name": "gemma4:E4B-Q6"}, {"name": "gemma4:E2B-Q6"}]}
        )
    if path == "/api/generate":
        body = json.loads(request.read() or b"{}")
        return httpx.Response(
            200,
            json={
                "model": body.get("model", "gemma4:E4B-Q6"),
                "response": "我是运行在局域网的本地模型。",
                "thinking": "",
                "done": True,
                "done_reason": "stop",
                "eval_count": 12,
            },
        )
    if path == "/api/chat":
        return httpx.Response(
            200,
            json={
                "model": "gemma4:E4B-Q6",
                "message": {"role": "assistant", "content": "聊天回复"},
                "done": True,
            },
        )
    if path == "/v1/models":
        return httpx.Response(200, json={"data": [{"id": "gpt-compatible"}]})
    if path == "/v1/chat/completions":
        return httpx.Response(
            200,
            json={
                "model": "gpt-compatible",
                "choices": [
                    {"message": {"role": "assistant", "content": "兼容端点回复"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 7},
            },
        )
    return httpx.Response(404, json={"error": "not found"})


def write_config(data_dir: Path, text: str) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


DEFAULT_LLM_TOML = f"""# 用户手写注释：PUT 配置时不能丢
[server]
url = "{SERVER}"

[llm]
provider = "ollama"
base_url = "{LLM_BASE}"
model = "gemma4:E4B-Q6"
temperature = 0.2
think = false
timeout_s = 30
"""


@pytest.fixture
def llm_upstream() -> Upstream:
    return Upstream()


@pytest.fixture
def server_upstream() -> Upstream:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"server": "should-not-be-called"})

    return Upstream(handler)


@pytest.fixture
def app(tmp_path: Path, llm_upstream: Upstream, server_upstream: Upstream):
    data_dir = tmp_path / "MoeFlow"
    write_config(data_dir, DEFAULT_LLM_TOML)
    app = create_app(
        data_dir=data_dir,
        server_url=SERVER,
        server_token="jwt-secret",
        proxy_transport=server_upstream.transport,
        llm_transport=llm_upstream.transport,
    )
    yield app
    app.state.detect_tasks.shutdown(wait=False)
    asyncio.run(app.state.proxy_client.aclose())
    app.state.db.close()


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


# ---------------------------------------------------------------------------
# 1. 核心：think 必须真的发出去，且默认 false
# ---------------------------------------------------------------------------
def test_chat_sends_think_false_by_default(api: Asgi, llm_upstream: Upstream):
    res = api.post("/local/v1/llm/chat", json={"prompt": "你好"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True
    assert body["endpoint"] == "/api/generate"
    assert body["content"] == "我是运行在局域网的本地模型。"
    assert body["think"] is False
    assert body["think_sent"] is False

    assert llm_upstream.last.url.path == "/api/generate"
    payload = llm_upstream.last_json
    assert "think" in payload, "ollama 请求体必须显式带 think（否则思考模型 response 永远为空）"
    assert payload["think"] is False
    assert payload["stream"] is False
    assert payload["model"] == "gemma4:E4B-Q6"
    assert payload["options"]["temperature"] == 0.2
    assert payload["prompt"] == "你好"


def test_chat_sends_think_true_when_explicitly_enabled(api: Asgi, llm_upstream: Upstream):
    res = api.post("/local/v1/llm/chat", json={"prompt": "你好", "think": True})
    assert res.status_code == 200
    payload = llm_upstream.last_json
    assert payload["think"] is True
    assert res.json()["think_sent"] is True


def test_chat_with_messages_uses_ollama_chat_endpoint(api: Asgi, llm_upstream: Upstream):
    res = api.post(
        "/local/v1/llm/chat",
        json={"messages": [{"role": "system", "content": "你是翻译"}, {"role": "user", "content": "こんにちは"}]},
    )
    assert res.status_code == 200
    assert res.json()["endpoint"] == "/api/chat"
    assert res.json()["content"] == "聊天回复"
    payload = llm_upstream.last_json
    assert payload["messages"][1]["content"] == "こんにちは"
    assert payload["think"] is False


def test_payload_builder_always_has_think():
    """纯函数层再钉一次：任何输入都必须产出 `think` 键。"""
    payload, endpoint = build_ollama_payload(
        LlmChatRequest(prompt="x"), model="m", temperature=0.1
    )
    assert endpoint == "/api/generate"
    assert payload["think"] is False
    payload, _ = build_ollama_payload(
        LlmChatRequest(prompt="x", think=True), model="m", temperature=0.1
    )
    assert payload["think"] is True


def test_chat_reports_empty_response_but_thinking_filled(api: Asgi, llm_upstream: Upstream):
    """think=false 没生效时：content 空、thinking 有值 → 附带可诊断的 note。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/generate":
            return httpx.Response(
                200, json={"model": "m", "response": "", "thinking": "先想一想……", "done": True}
            )
        return ollama_handler(request)

    llm_upstream.handler = handler
    res = api.post("/local/v1/llm/chat", json={"prompt": "你好"})
    assert res.status_code == 200
    body = res.json()
    assert body["content"] == ""
    assert body["thinking"] == "先想一想……"
    assert "think" in body["note"]


def test_chat_rejects_prompt_and_messages_together(api: Asgi):
    res = api.post("/local/v1/llm/chat", json={"prompt": "a", "messages": [{"content": "b"}]})
    assert res.status_code == 422


# ---------------------------------------------------------------------------
# 2. 健康探测：可达 / 不可达 / 超时 / 模型缺失
# ---------------------------------------------------------------------------
def test_health_reachable_lists_models(api: Asgi, llm_upstream: Upstream):
    res = api.get("/local/v1/llm/health")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["status"] == "ready"
    assert body["provider"] == "ollama"
    assert body["base_url"] == LLM_BASE
    assert body["models"] == ["gemma4:E4B-Q6", "gemma4:E2B-Q6"]
    assert body["model_available"] is True
    assert body["latency_ms"] is not None
    assert llm_upstream.last.url.path == "/api/tags"


def test_health_unreachable_returns_explicit_status(api: Asgi, llm_upstream: Upstream):
    llm_upstream.error = httpx.ConnectError("connection refused")
    res = api.get("/local/v1/llm/health")
    assert res.status_code == 200, "服务不可达必须是 200 + status，而不是 500"
    body = res.json()
    assert body["ok"] is False
    assert body["status"] == "unreachable"
    assert body["code"] == "LLM_UNREACHABLE"
    assert body["message"]


def test_health_timeout_returns_timeout_status(api: Asgi, llm_upstream: Upstream):
    llm_upstream.error = httpx.ReadTimeout("timed out")
    body = api.get("/local/v1/llm/health").json()
    assert body["status"] == "timeout"
    assert body["ok"] is False


def test_health_model_missing_is_not_ok_but_200(api: Asgi, llm_upstream: Upstream):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": [{"name": "other:1b"}]})

    llm_upstream.handler = handler
    res = api.get("/local/v1/llm/health")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is False
    assert body["status"] == "model_missing"
    assert body["model_available"] is False
    assert "gemma4:E4B-Q6" in body["message"]


def test_health_bad_response_is_200_with_error_status(api: Asgi, llm_upstream: Upstream):
    llm_upstream.handler = lambda request: httpx.Response(200, text="<html>not json</html>")
    res = api.get("/local/v1/llm/health")
    assert res.status_code == 200
    assert res.json()["status"] == "error"


# ---------------------------------------------------------------------------
# 3. 转发失败：504 / 502（不是裸 500）
# ---------------------------------------------------------------------------
def test_chat_unreachable_returns_502(api: Asgi, llm_upstream: Upstream):
    llm_upstream.error = httpx.ConnectError("refused")
    res = api.post("/local/v1/llm/chat", json={"prompt": "x"})
    assert res.status_code == 502
    assert res.json()["code"] == "LLM_UNREACHABLE"


def test_chat_timeout_returns_504(api: Asgi, llm_upstream: Upstream):
    llm_upstream.error = httpx.ReadTimeout("timed out")
    res = api.post("/local/v1/llm/chat", json={"prompt": "x"})
    assert res.status_code == 504
    assert res.json()["code"] == "LLM_TIMEOUT"


def test_chat_upstream_500_is_wrapped(api: Asgi, llm_upstream: Upstream):
    llm_upstream.handler = lambda request: httpx.Response(500, text="model crashed")
    res = api.post("/local/v1/llm/chat", json={"prompt": "x"})
    assert res.status_code == 502
    body = res.json()
    assert body["code"] == "LLM_UPSTREAM_ERROR"
    assert body["upstream_status"] == 500
    assert "model crashed" in body["detail"]


# ---------------------------------------------------------------------------
# 4. OpenAI 兼容端点（预留）
# ---------------------------------------------------------------------------
def test_openai_compatible_chat_and_health(api: Asgi, llm_upstream: Upstream):
    res = api.put(
        "/local/v1/llm/config",
        json={
            "provider": "openai",
            "base_url": "http://openai.test:8080/v1",
            "model": "gpt-compatible",
            "api_key": "sk-test-1234",
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["api_key_configured"] is True
    assert res.json()["api_key_preview"] == "…1234"
    assert "sk-test-1234" not in res.text

    health = api.get("/local/v1/llm/health").json()
    assert health["ok"] is True
    assert health["provider"] == "openai"
    assert health["models"] == ["gpt-compatible"]
    assert llm_upstream.last.url.path == "/v1/models"
    assert llm_upstream.last.headers["authorization"] == "Bearer sk-test-1234"

    res = api.post("/local/v1/llm/chat", json={"prompt": "hi"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["endpoint"] == "/v1/chat/completions"
    assert body["content"] == "兼容端点回复"
    assert body["usage"]["completion_tokens"] == 7
    payload = llm_upstream.last_json
    assert payload["messages"] == [{"role": "user", "content": "hi"}]
    assert payload["stream"] is False
    assert "think" not in payload, "OpenAI 兼容端点没有 think 参数，不能硬塞"
    assert llm_upstream.last.headers["authorization"] == "Bearer sk-test-1234"


# ---------------------------------------------------------------------------
# 5. 配置：本地读写 / 脱敏 / 校验 / 不丢别的段
# ---------------------------------------------------------------------------
def test_config_get_returns_defaults(tmp_path: Path, llm_upstream: Upstream):
    app = create_app(data_dir=tmp_path / "empty", llm_transport=llm_upstream.transport)
    try:
        body = Asgi(app).get("/local/v1/llm/config").json()
        assert body["base_url"] == DEFAULT_BASE_URL
        assert body["model"] == DEFAULT_MODEL
        assert body["think"] is False
        assert body["timeout_s"] == DEFAULT_TIMEOUT_S
        assert body["api_key_configured"] is False
        assert body["uploaded_to_server"] is False
    finally:
        app.state.detect_tasks.shutdown(wait=False)
        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()


def test_config_put_preserves_server_section_and_comments(app, api: Asgi):
    res = api.put(
        "/local/v1/llm/config",
        json={"model": "gemma4:E2B-Q6", "temperature": 0.7, "think": True, "timeout_s": 45},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["model"] == "gemma4:E2B-Q6"
    assert body["temperature"] == 0.7
    assert body["think"] is True
    assert body["timeout_s"] == 45

    text = (Path(app.state.settings.data_dir) / "config.toml").read_text(encoding="utf-8")
    assert "[server]" in text and f'url = "{SERVER}"' in text, "PUT 不能丢掉 [server] 段"
    assert "用户手写注释" in text, "PUT 不能丢掉注释"
    assert 'model = "gemma4:E2B-Q6"' in text
    assert "think = true" in text
    # 重新读文件确认真的落盘（不是只改内存）
    reloaded = load_llm_config(app.state.settings.data_dir)
    assert reloaded.model == "gemma4:E2B-Q6"
    assert reloaded.think is True
    assert reloaded.timeout_s == 45


def test_config_put_partial_update_keeps_other_fields(api: Asgi):
    api.put("/local/v1/llm/config", json={"temperature": 1.1})
    body = api.get("/local/v1/llm/config").json()
    assert body["temperature"] == 1.1
    assert body["base_url"] == LLM_BASE
    assert body["model"] == "gemma4:E4B-Q6"


@pytest.mark.parametrize(
    "bad",
    [
        {"base_url": "ftp://llm.test"},
        {"base_url": "not-a-url"},
        {"temperature": 3},
        {"timeout_s": 0},
        {"provider": "anthropic"},
    ],
)
def test_config_put_rejects_invalid_values(api: Asgi, bad: dict):
    res = api.put("/local/v1/llm/config", json=bad)
    assert res.status_code == 422
    # 非法配置绝不能落盘
    body = api.get("/local/v1/llm/config").json()
    assert body["base_url"] == LLM_BASE
    assert body["provider"] == "ollama"


def test_config_clear_api_key(api: Asgi):
    api.put("/local/v1/llm/config", json={"api_key": "sk-abcdef"})
    assert api.get("/local/v1/llm/config").json()["api_key_configured"] is True
    api.put("/local/v1/llm/config", json={"clear_api_key": True})
    body = api.get("/local/v1/llm/config").json()
    assert body["api_key_configured"] is False
    assert body["api_key_preview"] is None


def test_replace_toml_section_is_surgical():
    original = '# top\n[server]\nurl = "http://x"\n\n[llm]\nmodel = "old"\n\n[other]\nkeep = 1\n'
    updated = replace_toml_section(original, "llm", '[llm]\nmodel = "new"\n')
    assert updated.startswith('# top\n[server]\nurl = "http://x"\n')
    assert 'model = "new"' in updated
    assert "[other]" in updated and "keep = 1" in updated
    assert 'model = "old"' not in updated


# ---------------------------------------------------------------------------
# 6. LLM 配置绝不上传服务器
# ---------------------------------------------------------------------------
def test_llm_config_and_chat_never_touch_server(api: Asgi, server_upstream: Upstream, llm_upstream: Upstream):
    api.get("/local/v1/llm/config")
    api.put("/local/v1/llm/config", json={"model": "gemma4:E2B-Q6", "api_key": "sk-local-only"})
    api.get("/local/v1/llm/health")
    api.post("/local/v1/llm/chat", json={"prompt": "hi"})
    api.post("/local/v1/llm/test", json={})
    assert server_upstream.requests == [], "LLM 相关请求绝不能打到线上服务器（/api 反代）"
    assert llm_upstream.requests, "LLM 请求应直达用户配置的 LLM 端点"

    # 本地健康检查里也只出现脱敏信息
    health = api.get("/local/v1/health").json()
    dumped = json.dumps(health, ensure_ascii=False)
    assert "sk-local-only" not in dumped
    assert health["local"]["llm"]["model"] == "gemma4:E2B-Q6"
    assert health["local"]["detect"]["model_present"] is True


# ---------------------------------------------------------------------------
# 7. 测试连接
# ---------------------------------------------------------------------------
def test_connection_reports_latency_and_content(api: Asgi, llm_upstream: Upstream):
    res = api.post("/local/v1/llm/test", json={})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["latency_ms"] is not None and body["latency_ms"] >= 0
    assert body["content"] == "我是运行在局域网的本地模型。"
    assert body["think_sent"] is False
    payload = llm_upstream.last_json
    assert payload["think"] is False
    assert payload["options"]["num_predict"] == 64
    assert payload["prompt"]  # 内置短提示词


def test_connection_failure_returns_ok_false_not_500(api: Asgi, llm_upstream: Upstream):
    llm_upstream.error = httpx.ConnectError("refused")
    res = api.post("/local/v1/llm/test", json={})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is False
    assert body["code"] == "LLM_UNREACHABLE"
    assert body["message"]
    assert body["latency_ms"] is not None


def test_connection_uses_unsaved_overrides(api: Asgi, llm_upstream: Upstream):
    res = api.post(
        "/local/v1/llm/test",
        json={"base_url": "http://other-llm.test:11434", "model": "gemma4:E2B-Q6"},
    )
    assert res.status_code == 200
    assert llm_upstream.last.url.host == "other-llm.test"
    assert llm_upstream.last_json["model"] == "gemma4:E2B-Q6"
    # 未保存的覆盖值不能顺手写进配置
    assert api.get("/local/v1/llm/config").json()["base_url"] == LLM_BASE


def test_health_post_with_overrides_does_not_persist(api: Asgi, llm_upstream: Upstream):
    body = api.post(
        "/local/v1/llm/health", json={"base_url": "http://other-llm.test:11434"}
    ).json()
    assert body["ok"] is True
    assert llm_upstream.last.url.host == "other-llm.test"
    assert api.get("/local/v1/llm/config").json()["base_url"] == LLM_BASE


# ---------------------------------------------------------------------------
# 8. 前端"只在客户端显示"的判据：运行时配置里有 client 段
# ---------------------------------------------------------------------------
def test_runtime_config_marks_desktop_client(api: Asgi):
    body = api.get("/moeflow-runtime-config.json").json()
    assert body["baseURL"] == "/api/"
    assert body["client"]["localV1"] == "/local/v1"
    assert body["client"]["version"]


# ---------------------------------------------------------------------------
# 9. 真实 ollama 冒烟（默认跳过；`MOEFLOW_LIVE_LLM=1` 时跑）
# ---------------------------------------------------------------------------
@pytest.mark.skipif(
    not __import__("os").environ.get("MOEFLOW_LIVE_LLM"), reason="需要真局域网 ollama（设 MOEFLOW_LIVE_LLM=1）"
)
def test_live_ollama_health_and_short_chat(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "live")
    try:
        client = Asgi(app)
        health = client.get("/local/v1/llm/health").json()
        assert health["ok"] is True, health
        assert health["models"], "真 ollama 应返回模型列表"
        result = client.post("/local/v1/llm/test", json={}).json()
        assert result["ok"] is True, result
        assert result["content"], result
        assert result["think_sent"] is False
    finally:
        app.state.detect_tasks.shutdown(wait=False)
        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()