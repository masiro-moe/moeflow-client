"""task-122 · provider 目录扩到 17 家 + 官方线路 endpoints + MiMo 视觉修复（declared）+ 数据迁移。

覆盖：
1. 17 家（原 10 + siliconflow/openrouter/minimax/xai/baidu/iflytek/doubao 7 家）字段/默认值；
2. `ProviderSpec.endpoints` → `to_dict()` / `GET /llm/providers` 的 `[{id,label,base_url,verified}]`
   （qwen 国内/国际、zhipu BigModel/Z.ai、moonshot 国内/国际、minimax 国内/国际；mimo 仍走 billing_options）；
3. MiMo 视觉：mimo-v2.6-* 对话模型 → (True,"declared")；asr/tts/voice 等 → (False,"declared")；其余 unknown；
   新 7 家的名称规则（vl/vision/omni → True；embedding/rerank/tts 等 → False；不认识 → unknown）；
4. `openai_root` 新增 `/v2`（千帆）、`/api/v3`（火山方舟）不再补 `/v1`；旧 base 行为不变；
5. 数据迁移：`input_source=unknown` 的 `mimo-v2.6-flash` → `input:["text","image"], input_source:"declared"`；
   手标/manual 行、规则仍 unknown 的行、其它 provider 不动；幂等；api 层 `/llm/models` 与 `/automation/options` 的 vision 同步。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import create_app
from moeflow_client.llm.profiles import ModelEntry, ProfileStore, resolve_model_entry
from moeflow_client.llm.providers import (
    PROVIDER_LIST,
    default_base_url_for,
    get_provider,
    list_providers,
    mimo_base_url,
    openai_chat_url,
    openai_models_url,
    openai_root,
    reasoning_efforts_for_model,
    resolve_vision,
)
from moeflow_client.llm.secrets import create_secret_store

NEW_PROVIDER_EXPECT = {
    "siliconflow": {
        "display_name": "硅基流动",
        "short_name": "硅基流动",
        "default_base_url": "https://api.siliconflow.cn/v1",
        "docs": "docs.siliconflow.cn",
        "supports_model_fetch": True,
    },
    "openrouter": {
        "display_name": "OpenRouter",
        "short_name": "OpenRouter",
        "default_base_url": "https://openrouter.ai/api/v1",
        "docs": "openrouter.ai/docs",
        "supports_model_fetch": True,
    },
    "minimax": {
        "display_name": "MiniMax",
        "short_name": "MiniMax",
        "default_base_url": "https://api.minimaxi.com/v1",
        "docs": "platform.minimaxi.com/document",
        "supports_model_fetch": False,
    },
    "xai": {
        "display_name": "xAI",
        "short_name": "Grok",
        "default_base_url": "https://api.x.ai/v1",
        "docs": "docs.x.ai",
        "supports_model_fetch": True,
    },
    "baidu": {
        "display_name": "百度文心",
        "short_name": "文心",
        "default_base_url": "https://qianfan.baidubce.com/v2",
        "docs": "cloud.baidu.com/doc/qianfan-api",
        "supports_model_fetch": False,
    },
    "iflytek": {
        "display_name": "讯飞星火",
        "short_name": "星火",
        "default_base_url": "https://spark-api-open.xf-yun.com/v1",
        "docs": "www.xfyun.cn/doc/spark/",
        "supports_model_fetch": False,
    },
    "doubao": {
        "display_name": "豆包",
        "short_name": "豆包",
        "default_base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "docs": "www.volcengine.com/docs/82379",
        "supports_model_fetch": False,
    },
}


# ---------------------------------------------------------------------------
# 1. 目录 / 字段
# ---------------------------------------------------------------------------
def test_provider_catalog_has_seventeen_and_new_provider_fields():
    items = list_providers()
    assert len(items) == 17 and len(PROVIDER_LIST) == 17
    ids = [item["id"] for item in items]
    assert len(set(ids)) == 17
    assert ids[10:] == list(NEW_PROVIDER_EXPECT)  # 追加在原有 10 家之后
    by_id = {item["id"]: item for item in items}

    for pid, expect in NEW_PROVIDER_EXPECT.items():
        item = by_id[pid]
        assert item["display_name"] == expect["display_name"], pid
        assert item["short_name"] == expect["short_name"], pid
        assert item["default_base_url"] == expect["default_base_url"], pid
        assert item["docs"] == expect["docs"], pid
        assert item["supports_model_fetch"] is expect["supports_model_fetch"], pid
        assert item["api"] == "openai", pid
        assert item["auth"] == "bearer", pid
        assert item["model_list"] == "openai-models", pid
        assert item["supports_vision_probe"] is False, pid
        assert item["vision_policy"] == "rules", pid
        assert item["temperature_supported"] is True and item["top_p_supported"] is True, pid
        assert item["max_tokens_field"] == "max_tokens", pid
        # 思考字段未映射 → 只提供 off；默认必须落在词表里
        assert item["reasoning_options"] == ["off"] and item["reasoning_default"] == "off", pid
        keys = {p["key"] for p in item["params"]}
        assert {"temperature", "top_p", "max_tokens", "concurrency", "timeout_s"} <= keys, pid
        assert "thinking" not in keys, pid
        assert "手改 base URL" in item["notes"], pid
        assert "endpoints" in item, pid

    # 原有 10 家没被改坏：默认地址与关键字段仍在
    assert by_id["ollama"]["default_base_url"] == "http://127.0.0.1:11434"
    assert by_id["anthropic"]["api"] == "anthropic"
    assert by_id["openai"]["default_base_url"] == "https://api.openai.com/v1"
    assert by_id["deepseek"]["default_base_url"] == "https://api.deepseek.com"
    assert by_id["qwen"]["default_base_url"] == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert by_id["zhipu"]["default_base_url"] == "https://open.bigmodel.cn/api/paas/v4"
    assert by_id["moonshot"]["default_base_url"] == "https://api.moonshot.cn/v1"
    assert by_id["mimo"]["default_base_url"] == "https://api.xiaomimimo.com/v1"


# ---------------------------------------------------------------------------
# 2. endpoints
# ---------------------------------------------------------------------------
EXPECTED_ENDPOINTS = {
    "qwen": [
        ("cn", "https://dashscope.aliyuncs.com/compatible-mode/v1", True),
        ("intl", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", True),
    ],
    "zhipu": [
        ("cn", "https://open.bigmodel.cn/api/paas/v4", True),
        ("intl", "https://api.z.ai/api/paas/v4", True),
    ],
    "moonshot": [
        ("cn", "https://api.moonshot.cn/v1", True),
        ("intl", "https://api.moonshot.ai/v1", True),
    ],
    "minimax": [
        ("cn", "https://api.minimaxi.com/v1", True),
        ("intl", "https://api.minimax.io/v1", False),
    ],
}


def test_endpoints_shape_and_values():
    for item in list_providers():
        endpoints = item["endpoints"]
        assert isinstance(endpoints, list), item["id"]
        for ep in endpoints:
            assert set(ep) == {"id", "label", "base_url", "verified"}, (item["id"], ep)
            assert isinstance(ep["id"], str) and ep["id"]
            assert isinstance(ep["label"], str) and ep["label"]
            assert isinstance(ep["base_url"], str) and ep["base_url"].startswith("https://")
            assert isinstance(ep["verified"], bool)

    by_id = {item["id"]: item for item in list_providers()}
    for pid, expected in EXPECTED_ENDPOINTS.items():
        eps = by_id[pid]["endpoints"]
        assert [(e["id"], e["base_url"], e["verified"]) for e in eps] == expected, pid
        assert len({e["id"] for e in eps}) == len(eps), pid
        assert by_id[pid]["default_base_url"] in {e["base_url"] for e in eps}, pid
    # 其它厂商（含 mimo——它走 billing_options；以及新 7 家里单线路的）默认 []
    for pid in ("ollama", "openai-compatible", "openai", "anthropic", "google", "deepseek", "mimo"):
        assert by_id[pid]["endpoints"] == [], pid
    for pid in NEW_PROVIDER_EXPECT:
        if pid not in EXPECTED_ENDPOINTS:
            assert by_id[pid]["endpoints"] == [], pid
    # MiMo 既有 billing_options 保留、与 endpoints 并存不冲突
    mimo = by_id["mimo"]
    assert [b["id"] for b in mimo["billing_options"]] == ["api", "token-plan"]
    assert mimax_region(mimo) == "https://token-plan-cn.xiaomimimo.com/v1"


def mimax_region(mimo: dict) -> str:
    token_plan = next(item for item in mimo["billing_options"] if item["id"] == "token-plan")
    return next(r for r in token_plan["regions"] if r["id"] == "cn")["base_url"]


def test_default_base_url_helpers_unchanged():
    assert default_base_url_for("qwen") == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert default_base_url_for("zhipu") == "https://open.bigmodel.cn/api/paas/v4"
    assert default_base_url_for("moonshot") == "https://api.moonshot.cn/v1"
    assert default_base_url_for("minimax") == "https://api.minimaxi.com/v1"
    assert default_base_url_for("siliconflow") == "https://api.siliconflow.cn/v1"
    assert default_base_url_for("baidu") == "https://qianfan.baidubce.com/v2"
    assert default_base_url_for("doubao") == "https://ark.cn-beijing.volces.com/api/v3"
    assert mimo_base_url("api", "cn") == "https://api.xiaomimimo.com/v1"
    assert mimo_base_url("token-plan", "cn") == "https://token-plan-cn.xiaomimimo.com/v1"
    assert default_base_url_for("mimo", billing="token-plan", region="sg") == "https://token-plan-sg.xiaomimimo.com/v1"
    assert get_provider("custom").id == "openai-compatible"


# ---------------------------------------------------------------------------
# 3. URL 拼装（/v2、/api/v3 不自带 /v1 时不再补 /v1）
# ---------------------------------------------------------------------------
def test_openai_url_assembly_for_new_and_intl_providers():
    assert openai_root("https://qianfan.baidubce.com/v2") == "https://qianfan.baidubce.com/v2"
    assert openai_chat_url("https://qianfan.baidubce.com/v2") == "https://qianfan.baidubce.com/v2/chat/completions"
    assert openai_models_url("https://qianfan.baidubce.com/v2") == "https://qianfan.baidubce.com/v2/models"
    assert openai_chat_url("https://ark.cn-beijing.volces.com/api/v3") == "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
    assert openai_chat_url("https://ark.cn-beijing.volces.com/api/v3/") == "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
    assert openai_chat_url("https://api.siliconflow.cn/v1") == "https://api.siliconflow.cn/v1/chat/completions"
    assert openai_chat_url("https://openrouter.ai/api/v1") == "https://openrouter.ai/api/v1/chat/completions"
    assert openai_chat_url("https://api.minimaxi.com/v1") == "https://api.minimaxi.com/v1/chat/completions"
    assert openai_chat_url("https://api.x.ai/v1") == "https://api.x.ai/v1/chat/completions"
    assert openai_chat_url("https://spark-api-open.xf-yun.com/v1") == "https://spark-api-open.xf-yun.com/v1/chat/completions"
    # 国际线路（endpoints 自动填进 base_url 后同样能拼）
    assert openai_chat_url("https://dashscope-intl.aliyuncs.com/compatible-mode/v1") == (
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/chat/completions"
    )
    assert openai_chat_url("https://api.z.ai/api/paas/v4") == "https://api.z.ai/api/paas/v4/chat/completions"
    assert openai_chat_url("https://api.moonshot.ai/v1") == "https://api.moonshot.ai/v1/chat/completions"
    # 旧行为不变：只填主机 → 补 /v1
    assert openai_root("https://api.deepseek.com") == "https://api.deepseek.com/v1"
    assert openai_chat_url("https://gateway.example.com") == "https://gateway.example.com/v1/chat/completions"
    assert openai_chat_url("http://127.0.0.1:8000/v1") == "http://127.0.0.1:8000/v1/chat/completions"


# ---------------------------------------------------------------------------
# 4. 视觉规则
# ---------------------------------------------------------------------------
def test_mimo_vision_declared_rules():
    assert resolve_vision("mimo", "mimo-v2.6-flash") == (True, "declared")
    assert resolve_vision("mimo", "mimo-v2.6-pro") == (True, "declared")
    assert resolve_vision("mimo", "mimo-v2.6-flash-0901") == (True, "declared")
    for name in (
        "mimo-v2.6-asr",
        "mimo-v2.6-tts",
        "mimo-voiceclone",
        "mimo-voicedesign",
        "mimo-v2.6-audio",
        "mimo-v2.6-asr-flash",
    ):
        assert resolve_vision("mimo", name) == (False, "declared"), name
    # 其它 mimo 型号仍 unknown（不瞎猜；可手标）
    assert resolve_vision("mimo", "mimo-v2.5-flash") == (None, "unknown")
    assert resolve_vision("mimo", "mimo-7b") == (None, "unknown")
    assert resolve_vision("mimo", "") == (None, "unknown")


def test_unknown_input_source_upgrades_to_declared_when_rules_now_say_so():
    """旧数据/旧表单写回 unknown 时，解析层按已声明规则升级（manual 仍优先）。"""
    e = resolve_model_entry("mimo", ModelEntry(id="mimo-v2.6-flash", input=["text"], input_source="unknown"))
    assert e.input == ["text", "image"] and e.input_source == "declared"
    e2 = resolve_model_entry("mimo", ModelEntry(id="mimo-v2.6-pro", input=["text"], input_source="manual"))
    assert e2.input == ["text"] and e2.input_source == "manual", "手标（manual）不能被规则覆盖"
    e3 = resolve_model_entry("mimo", ModelEntry(id="mimo-v2.6-asr", input=["text"], input_source="unknown"))
    assert e3.input == ["text"] and e3.input_source == "declared"
    e4 = resolve_model_entry("mimo", ModelEntry(id="mimo-v2.5-flash", input=["text"], input_source="unknown"))
    assert e4.input == ["text"] and e4.input_source == "unknown"
    e5 = resolve_model_entry(
        "siliconflow", ModelEntry(id="Qwen/Qwen3-VL-Plus", input=["text"], input_source="unknown")
    )
    assert e5.input == ["text", "image"] and e5.input_source == "declared"
    e6 = resolve_model_entry(
        "openai-compatible", ModelEntry(id="mystery-model", input=["text"], input_source="unknown")
    )
    assert e6.input == ["text"] and e6.input_source == "unknown"


def test_new_provider_vision_name_rules():
    assert resolve_vision("siliconflow", "Qwen/Qwen3-VL-Plus") == (True, "declared")
    assert resolve_vision("siliconflow", "deepseek-ai/deepseek-vl2") == (True, "declared")
    assert resolve_vision("siliconflow", "text-embedding-3-small") == (False, "declared")
    assert resolve_vision("siliconflow", "BAAI/bge-reranker-v2-m3") == (False, "declared")
    assert resolve_vision("siliconflow", "deepseek-ai/DeepSeek-V3") == (None, "unknown")

    assert resolve_vision("openrouter", "qwen/qwen-2.5-vl-72b-instruct") == (True, "declared")
    assert resolve_vision("openrouter", "openai/gpt-4o") == (None, "unknown")
    assert resolve_vision("openrouter", "openai/text-embedding-3-large") == (False, "declared")

    assert resolve_vision("minimax", "minimax-vl-01") == (True, "declared")
    assert resolve_vision("minimax", "MiniMax-Text-01") == (None, "unknown")
    assert resolve_vision("xai", "grok-2-vision-1212") == (True, "declared")
    assert resolve_vision("xai", "grok-4") == (None, "unknown")
    assert resolve_vision("baidu", "ernie-4.5-vl-28b-a3b") == (True, "declared")
    assert resolve_vision("baidu", "ernie-4.5-turbo-128k") == (None, "unknown")
    assert resolve_vision("iflytek", "spark-vision") == (True, "declared")
    assert resolve_vision("iflytek", "generalv3.5") == (None, "unknown")
    assert resolve_vision("doubao", "doubao-1.5-vision-pro-32k") == (True, "declared")
    assert resolve_vision("doubao", "doubao-embedding-large") == (False, "declared")
    assert resolve_vision("doubao", "doubao-seed-1.6") == (None, "unknown")

    # 新 7 家的推理词表只有 off（未映射思考字段）
    for pid in NEW_PROVIDER_EXPECT:
        efforts, default = reasoning_efforts_for_model(pid, "whatever")
        assert efforts == ["off"] and default == "off", pid


# ---------------------------------------------------------------------------
# 5. 数据迁移：unknown → declared（只动 input / input_source）
# ---------------------------------------------------------------------------
def _write_profiles(tmp: Path) -> dict:
    doc = {
        "version": 2,
        "profiles": [
            {
                "id": "lp_mimo",
                "alias": "MiMo Flash（本地测试）",
                "provider": "mimo",
                "base_url": "https://api.xiaomimimo.com/v1",
                "billing": "api",
                "region": "cn",
                "models": [
                    {"id": "mimo-v2.6-flash", "input": ["text"], "input_source": "unknown", "checked": True},
                    {"id": "mimo-v2.5-flash", "input": ["text"], "input_source": "unknown", "checked": False},
                    {"id": "mimo-v2.6-pro", "input": ["text"], "input_source": "manual", "checked": True},
                    {"id": "mimo-v2.6-asr", "input": ["text"], "input_source": "unknown", "checked": True},
                ],
                "params": {"temperature": 0.2, "max_tokens": 4096},
                "created_at": 1000,
                "updated_at": 2000,
            },
            {
                "id": "lp_ollama",
                "alias": "本地 Ollama",
                "provider": "ollama",
                "base_url": "http://127.0.0.1:11434",
                "models": [{"id": "mystery-model", "input": ["text"], "input_source": "unknown", "checked": True}],
                "created_at": 1000,
                "updated_at": 2000,
            },
        ],
    }
    (tmp / "llm_profiles.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return doc


def test_migration_upgrades_unknown_declared_vision_only(tmp_path: Path):
    data_dir = tmp_path / "ws"
    data_dir.mkdir()
    _write_profiles(data_dir)
    store = ProfileStore(data_dir, create_secret_store(data_dir))
    store.ensure_loaded()

    saved = json.loads((data_dir / "llm_profiles.json").read_text(encoding="utf-8"))
    by_pid = {p["id"]: p for p in saved["profiles"]}
    mimo = by_pid["lp_mimo"]
    models = {m["id"]: m for m in mimo["models"]}
    assert models["mimo-v2.6-flash"]["input"] == ["text", "image"]
    assert models["mimo-v2.6-flash"]["input_source"] == "declared"
    assert models["mimo-v2.6-asr"]["input"] == ["text"]
    assert models["mimo-v2.6-asr"]["input_source"] == "declared"
    assert models["mimo-v2.5-flash"]["input"] == ["text"] and models["mimo-v2.5-flash"]["input_source"] == "unknown"
    # 手标（manual）不动 —— 尊重用户
    assert models["mimo-v2.6-pro"]["input"] == ["text"] and models["mimo-v2.6-pro"]["input_source"] == "manual"
    # 其它 provider 的 unknown 不动
    assert by_pid["lp_ollama"]["models"][0]["input_source"] == "unknown"
    # 温和：alias/base_url/billing/params/created_at/updated_at/checked 全不变；不新增 key 字段
    assert mimo["alias"] == "MiMo Flash（本地测试）"
    assert mimo["base_url"] == "https://api.xiaomimimo.com/v1"
    assert mimo["params"] == {"temperature": 0.2, "max_tokens": 4096}
    assert mimo["created_at"] == 1000 and mimo["updated_at"] == 2000
    assert models["mimo-v2.6-flash"]["checked"] is True
    assert "api_key" not in json.dumps(saved)

    # 解析出的能力：flash / asr 已 declared；flash vision=True
    resolved = {m.id: m for m in store.get("lp_mimo").resolved_models()}
    assert resolved["mimo-v2.6-flash"].input == ["text", "image"]
    assert resolved["mimo-v2.6-flash"].input_source == "declared"
    assert resolved["mimo-v2.6-asr"].input == ["text"]
    checked = {m["model"]: m for m in store.checked_models()}
    assert checked["mimo-v2.6-flash"]["input"] == ["text", "image"]
    assert checked["mimo-v2.6-flash"]["vision"] is True
    assert checked["mimo-v2.6-flash"]["vision_source"] == "declared"

    # 幂等：再加载一次不报错、文件内容不变
    before = (data_dir / "llm_profiles.json").read_text(encoding="utf-8")
    store2 = ProfileStore(data_dir, create_secret_store(data_dir))
    store2.ensure_loaded()
    assert (data_dir / "llm_profiles.json").read_text(encoding="utf-8") == before
    assert {m.id: m for m in store2.get("lp_mimo").resolved_models()}["mimo-v2.6-flash"].input == ["text", "image"]


# ---------------------------------------------------------------------------
# 6. API：/llm/providers、/llm/models、/automation/options 的视觉同步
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


@pytest.fixture
def app(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "ws")
    yield app
    app.state.automation.shutdown(wait=False)
    app.state.detect_tasks.shutdown(wait=False)
    try:
        asyncio.run(app.state.proxy_client.aclose())
    except Exception:  # noqa: BLE001
        pass
    app.state.db.close()


def test_providers_api_endpoints_and_mimo_billing(app):
    api = Asgi(app)
    body = api.get("/local/v1/llm/providers").json()
    assert body["total"] == 17
    assert "api_key" not in json.dumps(body)
    by_id = {item["id"]: item for item in body["items"]}
    assert [e["base_url"] for e in by_id["qwen"]["endpoints"]] == [
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
    ]
    assert {e["id"] for e in by_id["zhipu"]["endpoints"]} == {"cn", "intl"}
    assert by_id["mimo"]["endpoints"] == [] and by_id["mimo"]["billing_options"]
    assert by_id["doubao"]["default_base_url"] == "https://ark.cn-beijing.volces.com/api/v3"
    assert by_id["siliconflow"]["endpoints"] == []


def test_new_provider_profile_defaults_and_validation(app):
    api = Asgi(app)
    # 新厂商：省略 base_url → 自动填官方默认
    res = api.post(
        "/local/v1/llm/profiles",
        json={
            "alias": "硅基流动测试",
            "provider": "siliconflow",
            "models": [
                {"id": "Qwen/Qwen3-VL-Plus", "checked": True},
                {"id": "deepseek-ai/DeepSeek-V3", "checked": True},
            ],
        },
    )
    assert res.status_code == 201, res.text
    prof = res.json()
    assert prof["base_url"] == "https://api.siliconflow.cn/v1"
    models = {m["id"]: m for m in prof["models"]}
    assert models["Qwen/Qwen3-VL-Plus"]["input"] == ["text", "image"]
    assert models["Qwen/Qwen3-VL-Plus"]["input_source"] == "declared"
    assert models["Qwen/Qwen3-VL-Plus"]["vision"] is True
    assert models["deepseek-ai/DeepSeek-V3"]["vision"] is None  # 不认识 → 待检测/可手标
    # 新厂商不支持 billing/region（沿用既有校验）
    bad = api.post("/local/v1/llm/profiles", json={"alias": "x", "provider": "minimax", "billing": "api"})
    assert bad.status_code in {400, 422}, bad.text
    # minimax 默认国内；端点为 cn + 未验证的 intl
    mm = api.post("/local/v1/llm/profiles", json={"alias": "MiniMax 测试", "provider": "minimax"})
    assert mm.status_code == 201 and mm.json()["base_url"] == "https://api.minimaxi.com/v1"


def test_mimo_flash_vision_true_in_models_and_automation_options(app):
    api = Asgi(app)
    res = api.post(
        "/local/v1/llm/profiles",
        json={
            "alias": "MiMo 视觉测试",
            "provider": "mimo",
            "models": [
                {"id": "mimo-v2.6-flash", "checked": True},
                {"id": "mimo-v2.6-asr", "checked": True},
            ],
        },
    )
    assert res.status_code == 201, res.text
    prof = res.json()
    assert prof["base_url"] == "https://api.xiaomimimo.com/v1"
    models = {m["id"]: m for m in prof["models"]}
    assert models["mimo-v2.6-flash"]["input"] == ["text", "image"]
    assert models["mimo-v2.6-flash"]["input_source"] == "declared"
    assert models["mimo-v2.6-flash"]["vision"] is True
    assert models["mimo-v2.6-asr"]["vision"] is False
    assert models["mimo-v2.6-asr"]["input"] == ["text"]

    # 模拟前端用旧表单保存（input_source=unknown, input=["text"]）→ 解析/落库按 declared 为准，
    # 不会把已声明的视觉能力又降回 unknown（task-122 加固；手标 manual 仍优先）。
    upd = api.put(
        f"/local/v1/llm/profiles/{prof['id']}",
        json={"models": [{"id": "mimo-v2.6-flash", "input": ["text"], "input_source": "unknown", "checked": True}]},
    )
    assert upd.status_code == 200, upd.text
    m_upd = upd.json()["models"][0]
    assert m_upd["input"] == ["text", "image"] and m_upd["input_source"] == "declared" and m_upd["vision"] is True
    # 手动标 text-only 仍被尊重
    upd2 = api.put(
        f"/local/v1/llm/profiles/{prof['id']}",
        json={"models": [{"id": "mimo-v2.6-flash", "input": ["text"], "input_source": "manual", "checked": True}]},
    )
    assert upd2.status_code == 200
    m_manual = upd2.json()["models"][0]
    assert m_manual["input"] == ["text"] and m_manual["input_source"] == "manual" and m_manual["vision"] is False
    # 改回默认（auto）→ 规则 declared → vision=true，供后续断言
    upd3 = api.put(
        f"/local/v1/llm/profiles/{prof['id']}",
        json={"models": [{"id": "mimo-v2.6-flash", "checked": True}, {"id": "mimo-v2.6-asr", "checked": True}]},
    )
    assert upd3.status_code == 200

    # /llm/models：已勾选模型 → vision=true（前端视觉徽标/自动化可选）
    listed = api.get("/local/v1/llm/models").json()["items"]
    flash = next(m for m in listed if m["profile_id"] == prof["id"] and m["model"] == "mimo-v2.6-flash")
    assert flash["vision"] is True and "image" in flash["input"]
    asr = next(m for m in listed if m["profile_id"] == prof["id"] and m["model"] == "mimo-v2.6-asr")
    assert asr["vision"] is False

    # /automation/options：models[].vision 同步
    project = api.post(
        "/local/v1/workspace/projects",
        json={"name": "视觉同步测试", "source_language": "ja", "target_languages": ["zh-CN"]},
    )
    assert project.status_code == 201, project.text
    pid = project.json()["pid"]
    opts = api.get("/local/v1/automation/options", params={"project_id": pid}).json()
    opt_flash = next(m for m in opts["models"] if m["model"] == "mimo-v2.6-flash")
    assert opt_flash["vision"] is True and "image" in opt_flash["input"]
    assert next(m for m in opts["models"] if m["model"] == "mimo-v2.6-asr")["vision"] is False
