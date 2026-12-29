"""task-124 · 流程预设 + `/automation/runs` v2（每阶段模型 / 提示词 / 图片翻译 / 无标注校验 / options 扩展）。

全程 mock LLM（httpx.MockTransport）+ 假 detector；零网络。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import socket
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client.app import create_app
from moeflow_client.llm.providers import get_provider
from moeflow_client.llm.service import LlmChatRequest

API = "/local/v1"
LLM_BASE = "http://llm.test:11434"
BOX_A = [0.1, 0.1, 0.5, 0.1, 0.5, 0.3, 0.1, 0.3]
BOX_B = [0.55, 0.6, 0.9, 0.6, 0.9, 0.85, 0.55, 0.85]


# ---------------------------------------------------------------------------
# 基础工具（与 test_automation.py 同风格的自包含副本）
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
        raise AssertionError(f"禁止外部网络: connect({address!r})")

    def guarded_create_connection(address, *args, **kwargs):
        if _is_local(address):
            return real_create_connection(address, *args, **kwargs)
        attempts.append(repr(address))
        raise AssertionError(f"禁止外部网络: create_connection({address!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    yield attempts
    assert attempts == [], f"发生了外部网络访问: {attempts}"


class Api:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
            return await client.request(method, API + path, **kwargs)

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


def make_png(width: int = 48, height: int = 36, color=(180, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _classify(body: dict) -> str:
    """按 user 文本判阶段（对自定义 system prompt 也稳）。"""
    messages = body.get("messages") or []
    user = next((str(m.get("content") or "") for m in messages if m.get("role") == "user"), "")
    if "待翻译原文列表" in user:
        return "translate_text"
    if "请直接根据图片中各框内的原文给出译文" in user:
        return "translate_vision"
    if "请逐个识别框内的原文文字" in user:
        return "extract"
    if "请分析这一页图片" in user:
        return "mark"
    return "unknown"


class FakeLLM:
    """按 user 文本判阶段：mark / extract / translate_text / translate_vision。"""

    def __init__(self):
        self.requests: list[dict] = []
        self.behaviors: list[str] = []

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        messages = body.get("messages") or []
        system = next((str(m.get("content") or "") for m in messages if m.get("role") == "system"), "")
        user = next((str(m.get("content") or "") for m in messages if m.get("role") == "user"), "")
        images = [img for m in messages for img in (m.get("images") or [])]
        kind = _classify(body)
        self.requests.append(
            {
                "kind": kind,
                "body": body,
                "system": system,
                "user": user,
                "images": images,
                "model": body.get("model"),
                "url": str(request.url),
            }
        )
        behavior = self.behaviors.pop(0) if self.behaviors else None
        if behavior == "garbage":
            return self._respond(body, "不是 JSON")
        if behavior == "http500":
            return httpx.Response(500, json={"error": "mock boom"})
        if behavior == "mark_empty":
            payload = {
                "boxes": [
                    {"bbox": [0.1, 0.1, 0.5, 0.25], "text": "", "position": "IN"},
                    {"bbox": [0.55, 0.6, 0.9, 0.85], "text": "", "position": "IN"},
                ]
            }
            return self._respond(body, json.dumps(payload, ensure_ascii=False))
        if kind == "mark":
            payload = {
                "boxes": [
                    {"bbox": [0.1, 0.1, 0.5, 0.25], "text": "こんにちは", "position": "IN"},
                    {"bbox": [0.55, 0.6, 0.9, 0.85], "text": "さようなら", "position": "OUT"},
                ]
            }
        elif kind == "extract":
            ids = [int(m.group(1)) for m in re.finditer(r"^(\d+): bbox=", user, re.M)]
            payload = {"texts": [{"i": i, "text": f"识别{i}"} for i in ids]}
        elif kind == "translate_text":
            pairs = [(int(m.group(1)), m.group(2)) for m in re.finditer(r"^(\d+): (.+)$", user, re.M)]
            payload = {"translations": [{"i": i, "text": f"译文-{text}"} for i, text in pairs]}
        elif kind == "translate_vision":
            call_no = sum(1 for r in self.requests if r["kind"] == "translate_vision")
            ids = [int(m.group(1)) for m in re.finditer(r"^(\d+): bbox=", user, re.M)]
            payload = {"translations": [{"i": i, "text": f"图译{i}-{call_no}"} for i in ids]}
        else:
            raise AssertionError(f"mock 不认识这个请求: user={user[:80]!r}")
        return self._respond(body, json.dumps(payload, ensure_ascii=False))

    @staticmethod
    def _respond(body: dict, content: str) -> httpx.Response:
        n_images = sum(len(m.get("images") or []) for m in body.get("messages") or [])
        data = {
            "model": body.get("model", "mock"),
            "message": {"role": "assistant", "content": content},
            "done": True,
            "prompt_eval_count": 120 + 30 * n_images,
            "eval_count": 15 + len(content) // 10,
        }
        return httpx.Response(200, json=data)


DEFAULT_BOXES = [
    {
        "pixel": [2, 2, 20, 14],
        "vertices": [0.0417, 0.0556, 0.4167, 0.0556, 0.4167, 0.3889, 0.0417, 0.3889],
        "confidence": 0.9,
    },
    {
        "pixel": [24, 20, 44, 34],
        "vertices": [0.5, 0.5556, 0.9167, 0.5556, 0.9167, 0.9444, 0.5, 0.9444],
        "confidence": 0.8,
    },
]


class FakeDetector:
    def __init__(self):
        self.calls = 0

    def describe(self):
        return {"available": True}

    def detect_bytes(self, data: bytes):
        self.calls += 1
        return {"width": 48, "height": 36, "skipped": "", "boxes": [dict(b) for b in DEFAULT_BOXES], "elapsed_ms": 1.0}


@pytest.fixture
def make_app(tmp_path: Path):
    apps: list = []
    counter = {"n": 0}

    def _make(data_dir=None, llm=None):
        counter["n"] += 1
        app = create_app(
            data_dir=data_dir or (tmp_path / f"ws{counter['n']}"),
            llm_transport=llm.transport if llm is not None else None,
        )
        apps.append(app)
        return app

    yield _make
    for app in apps:
        app.state.automation.shutdown(wait=False)
        app.state.detect_tasks.shutdown(wait=False)
        try:
            asyncio.run(app.state.proxy_client.aclose())
        except Exception:  # noqa: BLE001
            pass
        app.state.db.close()


@pytest.fixture
def llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def app(make_app, llm):
    return make_app(llm=llm)


@pytest.fixture
def api(app) -> Api:
    return Api(app)


def use_fake_detector(app) -> FakeDetector:
    fake = FakeDetector()
    app.state.detector = fake
    app.state.automation.detector = fake
    return fake


def new_project(api: Api, name: str = "自动化v2", targets=None, source="ja") -> dict:
    res = api.post(
        "/user/projects",
        json={"name": name, "source_language": source, "target_languages": targets or ["zh-CN"]},
    )
    assert res.status_code == 201, res.text
    return res.json()


def upload_file(api: Api, pid: str, name: str = "p01.png", data: bytes | None = None) -> dict:
    res = api.post(f"/projects/{pid}/files", files={"file": (name, data or make_png(), "image/png")})
    assert res.status_code == 200, res.text
    return res.json()


def create_source(api: Api, fid: str, content: str = "", vertices=None, position_type: int = 1) -> dict:
    body = {"x": 0.2, "y": 0.2, "content": content, "position_type": position_type}
    if vertices is not None:
        body["vertices"] = vertices
    res = api.post(f"/files/{fid}/sources", json=body)
    assert res.status_code == 201, res.text
    return res.json()


def add_translation(api: Api, slid: str, content: str, target: str = "zh-CN") -> httpx.Response:
    return api.post(f"/sources/{slid}/translations", json={"content": content, "target_id": target})


def setup_profile(api: Api) -> str:
    res = api.post(
        "/llm/profiles",
        json={
            "alias": "v2 测试 Ollama",
            "provider": "ollama",
            "base_url": LLM_BASE,
            "models": [
                {
                    "id": "vision-m",
                    "input": ["text", "image"],
                    "input_source": "manual",
                    "reasoning_efforts": ["off"],
                    "reasoning_default": "off",
                    "checked": True,
                },
                {
                    "id": "text-m",
                    "input": ["text"],
                    "input_source": "manual",
                    "reasoning_efforts": ["off"],
                    "reasoning_default": "off",
                    "checked": True,
                },
            ],
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def mref(profile_id: str, model: str = "vision-m", reasoning: str | None = "off") -> dict:
    ref: dict = {"profile_id": profile_id, "model": model}
    if reasoning is not None:
        ref["reasoning"] = reasoning
    return ref


def stage(tool: str = "off", model: dict | None = None, prompt: str | None = None, target_language: str | None = None) -> dict:
    out: dict = {"tool": tool}
    if model is not None:
        out["model"] = model
    if prompt is not None:
        out["prompt"] = prompt
    if target_language is not None:
        out["target_language"] = target_language
    return out


def stages2(mark: dict | None = None, extract: dict | None = None, translate: dict | None = None) -> dict:
    return {
        "mark": mark if mark is not None else {"tool": "off"},
        "extract": extract if extract is not None else {"tool": "off"},
        "translate": translate if translate is not None else {"tool": "off"},
    }


def post_run(api: Api, payload: dict, expected: int = 202):
    res = api.post("/automation/runs", json=payload)
    assert res.status_code == expected, f"{res.status_code} {res.text}"
    return res.json()


def wait_run(api: Api, run_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    body: dict = {}
    while time.time() < deadline:
        res = api.get(f"/automation/runs/{run_id}")
        assert res.status_code == 200, res.text
        body = res.json()
        if body["status"] not in {"queued", "running"}:
            return body
        time.sleep(0.03)
    raise AssertionError(f"run 未在 {timeout}s 内结束: {body.get('status')}")


def sources_of(app, fid: str) -> list[dict]:
    return [dict(r) for r in app.state.db.query_all("SELECT * FROM source WHERE fid = ? ORDER BY rank", (fid,))]


def translations_of(app, fid: str) -> list[dict]:
    return [
        dict(r)
        for r in app.state.db.query_all(
            "SELECT t.* FROM translation t JOIN source s ON s.slid = t.slid WHERE s.fid = ? ORDER BY s.rank",
            (fid,),
        )
    ]


def usage_events(app, run_id: str) -> list[dict]:
    return [
        dict(r)
        for r in app.state.db.query_all("SELECT * FROM llm_usage_event WHERE run_id = ? ORDER BY id", (run_id,))
    ]


def default_prompts(api: Api) -> dict:
    res = api.get("/automation/presets")
    assert res.status_code == 200, res.text
    return res.json()["default_prompts"]


# ===========================================================================
# A. 流程预设 API
# ===========================================================================
def test_presets_seed_and_default_prompts(api: Api, app):
    res = api.get("/automation/presets")
    assert res.status_code == 200, res.text
    body = res.json()
    assert set(body) >= {
        "items",
        "total",
        "default_id",
        "default_prompts",
        "prompt_profiles",
        "default_prompt_profile_id",
        "prompt_library",
    }, "task-311：旧字段保留 + 提示词库字段追加"
    items = body["items"]
    assert body["total"] == len(items) == 14, "task-311：v3 seed = 10 条流程 + 4 条工具型"
    ids = [p["id"] for p in items]
    assert all(pid.startswith("fp_") for pid in ids)
    assert body["default_id"] == "fp_local_ocr_vision" and body["default_id"] in ids
    assert sum(1 for p in items if p.get("is_default")) == 1
    assert next(p for p in items if p["is_default"])["id"] == body["default_id"]
    assert body["default_prompt_profile_id"] == "pp_default"

    EMB = {"source": "embedded", "boxes": "embedded", "order": "embedded"}
    ON = {"source": "on", "boxes": "on", "order": "on"}
    AUTO = {"source": "auto", "boxes": "auto", "order": "on"}
    OFF = {"source": "off", "boxes": "off", "order": "off"}
    SO = {"source": "on", "boxes": "off", "order": "off"}
    NO_SRC = {"source": "off", "boxes": "on", "order": "on"}
    ORDER_ONLY = {"source": "off", "boxes": "off", "order": "on"}
    expected = [
        ("fp_all_llm", "全 LLM 一步到位", [("mark+ocr+translate", "llm", EMB)], ["recommended", "llm_full"], {"llm_full": True, "auto_complete": True}),
        ("fp_all_llm_two_stage", "全量 LLM 两段式：LLM 框选+OCR → LLM 翻译", [("mark+ocr", "llm", None), ("translate", "vision_llm", AUTO)], ["recommended", "llm_full"], {"llm_full": True}),
        ("fp_all_llm_text", "LLM 框选+OCR → 文字翻译", [("mark+ocr", "llm", None), ("translate", "text_llm", OFF)], ["llm"], {}),
        ("fp_llm_mark_local_ocr_vision", "LLM 仅框选 → 本地 OCR → 多模态翻译+检查/重排", [("mark", "llm", None), ("ocr", "local", None), ("translate", "vision_llm", ON)], [], {}),
        ("fp_local_ocr_vision", "本地框选 → 本地识别 → LLM 纠正原文+翻译 → 识别字体 → 导出", [("mark", "local", None), ("ocr", "local", None), ("translate", "vision_llm", SO)], ["recommended"], {"default_hint": True, "local_tail_steps": ["font", "export"]}),
        ("fp_local_llm_ocr_vision", "本地框选 → LLM 识别文本 → 多模态翻译+检查/重排", [("mark", "local", None), ("ocr", "llm", None), ("translate", "vision_llm", ON)], [], {}),
        ("fp_local_ocr_text", "本地框选 → 本地 OCR → 文字翻译", [("mark", "local", None), ("ocr", "local", None), ("translate", "text_llm", OFF)], [], {}),
        ("fp_local_vision_no_ocr", "本地框选 → 多模态翻译（不 OCR）", [("mark", "local", None), ("translate", "vision_llm", NO_SRC)], [], {}),
        ("fp_llm_mark_translate", "LLM 框选+翻译（不输出原文）", [("mark+translate", "llm", EMB)], ["llm"], {"llm_full": True}),
        ("fp_translate_only", "仅翻译（保框）", [("translate", "vision_llm", ORDER_ONLY)], ["tool"], {}),
        ("fp_tool_mark_local", "工具型：仅框选（本地）", [("mark", "local", None)], ["tool"], {"tools": True}),
        ("fp_tool_mark_llm", "工具型：仅框选（LLM 仅出框）", [("mark", "llm", None)], ["tool", "llm"], {"tools": True}),
        ("fp_tool_ocr_local", "工具型：仅 OCR（本地）", [("ocr", "local", None)], ["tool"], {"tools": True}),
        ("fp_tool_ocr_llm", "工具型：仅 OCR（LLM）", [("ocr", "llm", None)], ["tool", "llm"], {"tools": True}),
    ]

    sc = api.get("/automation/step-configs").json()
    cfg_by_id = {c["id"]: c for c in sc["items"]}
    cfg_by_key = {("+".join(c["tags"]), c["tool"]): c["id"] for c in sc["items"]}

    for item, (pid, name, want, tags, ui) in zip(items, expected):
        assert item["id"] == pid and item["name"] == name, (item["id"], item["name"])
        assert item["version"] == 3
        assert item["tags"] == tags and item["ui"] == ui
        assert set(item) >= {"id", "name", "description", "steps", "stages", "options", "created_at", "updated_at", "version", "tags", "ui"}
        assert isinstance(item["steps"], list) and len(item["steps"]) == len(want)
        for step, (sig, tool, checks) in zip(item["steps"], want):
            assert set(step) == {
                "config_id", "tags", "tool", "model", "prompt", "target_language",
                "prompt_profile_id", "prompt_overrides", "checks",
            }
            assert "+".join(step["tags"]) == sig and step["tool"] == tool
            assert step["prompt"] == "" and step["model"] is None and step["target_language"] is None
            assert step["checks"] == checks, (item["id"], sig, step["checks"])
            assert step["prompt_overrides"] == {"base": "", "task": ""}
            assert step["prompt_profile_id"] == (None if tool == "local" else "pp_default")
            want_cfg = cfg_by_key.get((sig, tool))
            if want_cfg is not None:
                assert step["config_id"] == want_cfg, f"seed 预设 steps 应链接到 seed 步骤配置（{sig}/{tool}）"
                cfg = cfg_by_id[step["config_id"]]
                assert "+".join(cfg["tags"]) == sig and cfg["tool"] == tool
            else:
                assert step["config_id"] is None, f"{sig}/{tool} 无对应 seed 步骤配置"
        # derived stages view（旧 AutomationBar 兼容 / 仅展示）
        assert set(item["stages"]) == {"mark", "extract", "translate"}
        assert set(item["stages"]["mark"]) == {"tool", "model", "prompt", "config_id"}
        assert set(item["stages"]["extract"]) == {"tool", "model", "prompt", "config_id"}
        assert set(item["stages"]["translate"]) == {"tool", "model", "prompt", "target_language", "config_id"}
        assert set(item["options"]) == {"overwrite", "concurrency", "auto_skip_redundant"}
        assert item["options"]["auto_skip_redundant"] is True

    prompts = body["default_prompts"]
    assert set(prompts) == {
        "mark",
        "extract",
        "translate_text",
        "translate_vision",
        "mark_translate",
        "extract_translate",
        "mark_ocr_translate",
    }, "task-140：default_prompts 7 个 key（旧字段兼容保留）"
    assert all(isinstance(v, str) and len(v) > 40 for v in prompts.values())
    assert all("json" in v.lower() for v in prompts.values())
    assert "boxes" in prompts["mark"] and "bbox" in prompts["mark"]
    assert '"texts"' in prompts["extract"]
    assert '"translations"' in prompts["translate_text"]
    assert '"translations"' in prompts["translate_vision"] and "图片翻译" in prompts["translate_vision"]
    assert '"boxes"' in prompts["mark_translate"] and "translation" in prompts["mark_translate"]
    assert '"items"' in prompts["extract_translate"] and "translation" in prompts["extract_translate"]
    assert '"boxes"' in prompts["mark_ocr_translate"] and "text" in prompts["mark_ocr_translate"]
    assert "translation" in prompts["mark_ocr_translate"]
    # step-configs GET 也返回同 7 key + tag_combos
    assert set(sc["default_prompts"]) == set(prompts)
    assert [c["id"] for c in sc["tag_combos"]] == [
        "mark",
        "ocr",
        "translate",
        "mark+ocr",
        "mark+translate",
        "ocr+translate",
        "mark+ocr+translate",
    ]

    # 提示词库（P1）：profiles + 变量 + 内置库
    profiles = body["prompt_profiles"]
    assert [p["id"] for p in profiles] == ["pp_default"]
    default_profile = profiles[0]
    assert default_profile["is_default"] is True
    assert set(default_profile) >= {"id", "name", "base", "schema", "tasks", "contracts", "is_default", "updated_at"}
    assert "专业的漫画本地化从业者" in default_profile["base"]
    assert "position" in default_profile["schema"] and "direction" in default_profile["schema"]
    lib = body["prompt_library"]
    assert lib["default_profile_id"] == "pp_default"
    assert set(lib["tasks"]) == set(default_profile["tasks"])
    assert "translate_vision" in lib["tasks"] and "task_check_source" in lib["tasks"]
    assert "task_check_boxes" in lib["tasks"] and "task_reorder" in lib["tasks"]
    assert "vision_check_order" in lib["contracts"]
    var_names = {v["name"] for v in lib["variables"]}
    assert {"target_language", "target_language_code", "source_language", "page", "page_count", "reading_direction", "labels", "schema", "output_contract"} <= var_names

    # 落盘：data_dir/flow_presets.json（version 3；预设只存 steps，不存 stages）
    path = app.state.settings.data_dir / "flow_presets.json"
    assert path.is_file()
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["version"] == 3 and doc["default_id"] == body["default_id"]
    assert [p["id"] for p in doc["presets"]] == ids
    assert all("steps" in p and "stages" not in p for p in doc["presets"])
    assert not (app.state.settings.data_dir / "flow_presets.json.tmp").exists()


def test_presets_create_update_delete_and_default(api: Api):
    seed = api.get("/automation/presets").json()
    seed_default = seed["default_id"]

    # POST steps（主写法）：无 config_id → inline；合法 tags/tool/prompt/target
    res = api.post(
        "/automation/presets",
        json={
            "name": "  我的预设  ",
            "description": "说明",
            "steps": [
                {"tags": ["mark"], "tool": "local"},
                {
                    "tags": ["translate"],
                    "tool": "vision_llm",
                    "prompt": "直接看图翻译成中文",
                    "target_language": "zh-CN",
                },
            ],
            "options": {"overwrite": "overwrite", "concurrency": 2},
        },
    )
    assert res.status_code == 201, res.text
    p = res.json()
    assert p["id"].startswith("fp_") and p["id"] not in {x["id"] for x in seed["items"]}
    assert p["name"] == "我的预设" and p["description"] == "说明"
    assert p["is_default"] is False
    assert [s["tags"] for s in p["steps"]] == [["mark"], ["translate"]]
    assert p["steps"][0] == {
        "config_id": None,
        "tags": ["mark"],
        "tool": "local",
        "model": None,
        "prompt": "",
        "target_language": None,
        "prompt_profile_id": None,
        "prompt_overrides": {"base": "", "task": ""},
        "checks": None,
    }
    assert p["steps"][1]["tool"] == "vision_llm"
    assert p["steps"][1]["prompt"] == "直接看图翻译成中文"
    assert p["steps"][1]["target_language"] == "zh-CN"
    assert p["stages"]["mark"] == {"tool": "local", "model": None, "prompt": "", "config_id": None}
    assert p["stages"]["extract"] == {"tool": "off", "model": None, "prompt": "", "config_id": None}
    assert p["stages"]["translate"]["tool"] == "vision_llm"
    assert p["stages"]["translate"]["prompt"] == "直接看图翻译成中文"
    assert p["stages"]["translate"]["target_language"] == "zh-CN"
    assert p["options"] == {"overwrite": "overwrite", "concurrency": 2, "auto_skip_redundant": True}
    assert isinstance(p["created_at"], int) and isinstance(p["updated_at"], int)
    assert api.get("/automation/presets").json()["default_id"] == seed_default, "新建不应抢默认"

    # 最小 body：steps 缺省 → []（全 off 派生）；options 缺省 → fill/1；不抢默认
    r2 = api.post("/automation/presets", json={"name": "草稿"})
    assert r2.status_code == 201, r2.text
    p2 = r2.json()
    assert p2["description"] == "" and p2["steps"] == []
    assert p2["stages"] == {
        "mark": {"tool": "off", "model": None, "prompt": "", "config_id": None},
        "extract": {"tool": "off", "model": None, "prompt": "", "config_id": None},
        "translate": {"tool": "off", "model": None, "prompt": "", "target_language": None, "config_id": None},
    }
    assert p2["options"] == {"overwrite": "fill", "concurrency": 1, "auto_skip_redundant": True}

    # 旧 stages 入参兼容：写 stages → 自动转 steps（mark llm→[mark,ocr]，extract llm 合并忽略）
    r_old = api.post(
        "/automation/presets",
        json={
            "name": "旧 stages 写法",
            "stages": {
                "mark": {"tool": "llm", "model": {"profile_id": "lp_x", "model": "v-m"}},
                "extract": {"tool": "llm", "model": {"profile_id": "lp_x", "model": "v-m"}},
                "translate": {"tool": "text_llm", "target_language": "zh-CN"},
            },
        },
    )
    assert r_old.status_code == 201, r_old.text
    old_steps = r_old.json()["steps"]
    assert [("+".join(s["tags"]), s["tool"]) for s in old_steps] == [("mark+ocr", "llm"), ("translate", "text_llm")]
    assert old_steps[0]["model"] == {"profile_id": "lp_x", "model": "v-m"}
    assert old_steps[1]["target_language"] == "zh-CN"

    # 部分更新：只改名 → 其它不变、created_at 不变、updated_at 前进
    old_created = p["created_at"]
    up = api.put(f"/automation/presets/{p['id']}", json={"name": "改名了"})
    assert up.status_code == 200, up.text
    upb = up.json()
    assert upb["name"] == "改名了" and upb["created_at"] == old_created
    assert upb["steps"] == p["steps"] and upb["options"] == p["options"]
    assert upb["description"] == "说明"
    assert upb["updated_at"] >= p["updated_at"]

    # 只改 description
    up2 = api.put(f"/automation/presets/{p['id']}", json={"description": "新说明"}).json()
    assert up2["description"] == "新说明" and up2["name"] == "改名了" and up2["steps"] == p["steps"]

    # steps 出现即整体替换；options 未给保留
    up3 = api.put(
        f"/automation/presets/{p['id']}",
        json={"steps": [{"tags": ["mark", "ocr"], "tool": "llm"}, {"tags": ["translate"], "tool": "text_llm"}]},
    ).json()
    assert [s["tags"] for s in up3["steps"]] == [["mark", "ocr"], ["translate"]]
    assert up3["stages"]["mark"]["tool"] == "llm" and up3["stages"]["extract"]["tool"] == "llm"
    assert up3["options"] == {"overwrite": "overwrite", "concurrency": 2, "auto_skip_redundant": True}

    # 旧 stages 出现也会整体替换 steps
    up4 = api.put(
        f"/automation/presets/{p['id']}",
        json={"stages": {"mark": {"tool": "llm", "model": {"profile_id": "lp_x", "model": "v-m", "reasoning": "off"}}}},
    ).json()
    assert [s["tags"] for s in up4["steps"]] == [["mark", "ocr"]]
    assert up4["steps"][0]["model"] == {"profile_id": "lp_x", "model": "v-m", "reasoning": "off"}
    assert up4["stages"]["extract"]["tool"] == "llm" and up4["stages"]["translate"]["tool"] == "off"
    assert up4["options"] == {"overwrite": "overwrite", "concurrency": 2, "auto_skip_redundant": True}

    # 设为默认 → 唯一默认
    dres = api.post(f"/automation/presets/{p['id']}/default")
    assert dres.status_code == 200 and dres.json() == {"default_id": p["id"]}
    listed = api.get("/automation/presets").json()
    assert listed["default_id"] == p["id"]
    assert [x["id"] for x in listed["items"] if x["is_default"]] == [p["id"]]
    assert next(x for x in listed["items"] if x["id"] == seed_default)["is_default"] is False

    # 删非默认 → default 不变
    d1 = api.delete(f"/automation/presets/{p2['id']}")
    assert d1.status_code == 200 and d1.json() == {"deleted": True, "default_id": p["id"]}
    assert p2["id"] not in {x["id"] for x in api.get("/automation/presets").json()["items"]}

    # 删默认 → default 改剩余第一条
    remaining_before = [x["id"] for x in api.get("/automation/presets").json()["items"]]
    d2 = api.delete(f"/automation/presets/{p['id']}")
    assert d2.status_code == 200 and d2.json()["deleted"] is True
    remaining_after = api.get("/automation/presets").json()
    assert d2.json()["default_id"] == remaining_after["default_id"]
    assert remaining_after["default_id"] in remaining_before and remaining_after["default_id"] != p["id"]
    assert remaining_after["total"] == len(remaining_before) - 1

    # 404 / 422
    assert api.put("/automation/presets/fp_nope", json={"name": "x"}).status_code == 404
    assert api.put("/automation/presets/fp_nope", json={"name": "x"}).json()["code"] == "PRESET_NOT_FOUND"
    assert api.delete("/automation/presets/fp_nope").status_code == 404
    assert api.post("/automation/presets/fp_nope/default").status_code == 404
    assert api.put(f"/automation/presets/{remaining_after['default_id']}", json={"name": "   "}).status_code == 422


def test_presets_validation(api: Api):
    def bad(payload: dict, expected: int = 422):
        res = api.post("/automation/presets", json=payload)
        assert res.status_code == expected, f"{res.status_code} {res.text}"
        return res.json()

    assert bad({})["code"] == "PRESET_INVALID"
    assert bad({"name": "   "})["code"] == "PRESET_INVALID"
    for stages in (
        {"mark": {"tool": "vision_llm"}},
        {"extract": {"tool": "ocr"}},  # task-217：旧别名 ocr 已弃用（本地 OCR 用 local）
        {"translate": {"tool": "bogus"}},
        {"mark": {"tool": "bogus"}},
    ):
        assert bad({"name": "x", "stages": stages})["code"] == "PRESET_INVALID", stages
    assert bad({"name": "x", "options": {"overwrite": "bogus"}})["code"] == "PRESET_INVALID"
    assert bad({"name": "x", "options": {"concurrency": 0}})["code"] == "PRESET_INVALID"
    assert bad({"name": "x", "options": {"concurrency": 9}})["code"] == "PRESET_INVALID"
    assert bad({"name": "x", "stages": {"mark": {"tool": "llm", "model": {"profile_id": "", "model": "m"}}}})["code"] == "PRESET_INVALID"

    # task-140 steps 校验
    assert bad({"name": "x", "steps": [{"tool": "llm"}]})["code"] == "PRESET_INVALID", "缺 config_id 且缺 tags"
    assert bad({"name": "x", "steps": [{"tags": ["bogus"], "tool": "llm"}]})["code"] == "PRESET_INVALID"
    assert bad({"name": "x", "steps": [{"tags": [], "tool": "llm"}]})["code"] == "PRESET_INVALID"
    assert bad({"name": "x", "steps": [{"tags": ["mark", "mark"], "tool": "llm"}]})["code"] == "PRESET_INVALID"
    assert bad({"name": "x", "steps": [{"tags": ["mark"], "tool": "text_llm"}]})["code"] == "PRESET_INVALID", "tool 不匹配"
    assert bad({"name": "x", "steps": [{"tags": ["ocr"], "tool": "vision_llm"}]})["code"] == "PRESET_INVALID"
    # 跨步骤 tag 重复 → 422 AUTOMATION_DUPLICATE_TAG（带 tag / step_indices）
    dup = bad({
        "name": "x",
        "steps": [
            {"tags": ["mark"], "tool": "llm"},
            {"tags": ["mark", "ocr"], "tool": "llm"},
        ],
    })
    assert dup["code"] == "AUTOMATION_DUPLICATE_TAG" and dup["tag"] == "mark" and dup["step_indices"] == [0, 1]
    dup2 = bad({
        "name": "x",
        "steps": [
            {"tags": ["translate"], "tool": "text_llm"},
            {"tags": ["mark", "translate"], "tool": "llm"},
            {"tags": ["ocr"], "tool": "llm"},
        ],
    })
    assert dup2["code"] == "AUTOMATION_DUPLICATE_TAG" and dup2["tag"] == "translate" and dup2["step_indices"] == [0, 1]

    # 宽松：llm + model=null 的草稿可存；translate 旧别名 llm → text_llm
    ok = api.post("/automation/presets", json={"name": "草稿 llm", "stages": {"mark": {"tool": "llm"}, "translate": {"tool": "llm"}}})
    assert ok.status_code == 201, ok.text
    okb = ok.json()
    assert okb["steps"][0]["tool"] == "llm" and okb["steps"][0]["model"] is None
    assert okb["steps"][1]["tags"] == ["translate"] and okb["steps"][1]["tool"] == "text_llm"
    # prompt null → ""；prompt 非空保留
    ok2 = api.post(
        "/automation/presets",
        json={"name": "prompt 测试", "steps": [{"tags": ["mark"], "tool": "llm", "prompt": None}, {"tags": ["ocr"], "tool": "llm", "prompt": "识别"}]},
    )
    assert ok2.status_code == 201, ok2.text
    assert ok2.json()["steps"][0]["prompt"] == ""
    assert ok2.json()["steps"][1]["prompt"] == "识别"
    # 布尔 concurrency 不接受
    assert bad({"name": "x", "options": {"concurrency": True}})["code"] == "PRESET_INVALID"


def test_presets_delete_all_then_create_sets_default(api: Api):
    for item in api.get("/automation/presets").json()["items"]:
        assert api.delete(f"/automation/presets/{item['id']}").status_code == 200
    body = api.get("/automation/presets").json()
    assert body["items"] == [] and body["total"] == 0 and body["default_id"] is None
    assert set(body["default_prompts"]) == {
        "mark",
        "extract",
        "translate_text",
        "translate_vision",
        "mark_translate",
        "extract_translate",
        "mark_ocr_translate",
    }
    created = api.post("/automation/presets", json={"name": "唯一预设", "steps": [{"tags": ["mark", "ocr"], "tool": "llm"}]})
    assert created.status_code == 201
    c = created.json()
    assert c["is_default"] is True
    after = api.get("/automation/presets").json()
    assert after["default_id"] == c["id"] and after["total"] == 1
    assert [s["tags"] for s in after["items"][0]["steps"]] == [["mark", "ocr"]]


def test_presets_persist_across_restart(tmp_path: Path):
    ws = tmp_path / "persist-ws"
    app1 = create_app(data_dir=ws)
    api1 = Api(app1)
    try:
        seed = api1.get("/automation/presets").json()
        sc = api1.get("/automation/step-configs").json()
        mark_ocr_default = sc["defaults"]["mark+ocr"]
        created = api1.post(
            "/automation/presets",
            json={
                "name": "持久预设",
                "description": "d",
                "steps": [
                    {"config_id": mark_ocr_default},
                    {"tags": ["translate"], "tool": "vision_llm", "target_language": "zh-CN"},
                ],
            },
        ).json()
        api1.post(f"/automation/presets/{created['id']}/default")
        saved = api1.get("/automation/presets").json()
    finally:
        app1.state.automation.shutdown(wait=False)
        app1.state.detect_tasks.shutdown(wait=False)
        asyncio.run(app1.state.proxy_client.aclose())
        app1.state.db.close()

    assert (ws / "flow_presets.json").is_file()
    assert not (ws / "flow_presets.json.tmp").exists()

    app2 = create_app(data_dir=ws)
    api2 = Api(app2)
    try:
        again = api2.get("/automation/presets").json()
        assert again["default_id"] == created["id"]
        assert [x["id"] for x in again["items"]] == [x["id"] for x in saved["items"]]
        assert [x["name"] for x in again["items"]] == [x["name"] for x in saved["items"]]
        assert again["total"] == seed["total"] + 1
        got = next(x for x in again["items"] if x["id"] == created["id"])
        assert got["is_default"] is True
        assert got["steps"][0]["config_id"] == mark_ocr_default
        assert got["steps"][0]["tags"] == ["mark", "ocr"]
        assert got["steps"][1]["tool"] == "vision_llm" and got["steps"][1]["target_language"] == "zh-CN"
        assert set(again["default_prompts"]) == {
            "mark",
            "extract",
            "translate_text",
            "translate_vision",
            "mark_translate",
            "extract_translate",
            "mark_ocr_translate",
        }
    finally:
        app2.state.automation.shutdown(wait=False)
        app2.state.detect_tasks.shutdown(wait=False)
        asyncio.run(app2.state.proxy_client.aclose())
        app2.state.db.close()


def test_presets_corrupt_file_falls_back_and_recovers(tmp_path: Path):
    ws = tmp_path / "corrupt-ws"
    ws.mkdir()
    bad_text = "{ this is not json !!!"
    (ws / "flow_presets.json").write_text(bad_text, encoding="utf-8")
    app = create_app(data_dir=ws)
    api = Api(app)
    try:
        res = api.get("/automation/presets")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["total"] == 14 and body["default_id"] in {x["id"] for x in body["items"]}
        assert len(body["default_prompts"]) == 7
        backup = ws / "flow_presets.json.corrupt"
        assert backup.is_file() and backup.read_text(encoding="utf-8") == bad_text
        recovered = json.loads((ws / "flow_presets.json").read_text(encoding="utf-8"))
        assert recovered["version"] == 3 and recovered["default_id"] == body["default_id"]
        # 回退后可正常增改，并持久化
        created = api.post("/automation/presets", json={"name": "坏文件后新建", "steps": [{"tags": ["mark"], "tool": "local"}]})
        assert created.status_code == 201, created.text
    finally:
        app.state.automation.shutdown(wait=False)
        app.state.detect_tasks.shutdown(wait=False)
        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()

    app2 = create_app(data_dir=ws)
    api2 = Api(app2)
    try:
        again = api2.get("/automation/presets").json()
        assert any(x["name"] == "坏文件后新建" for x in again["items"])
    finally:
        app2.state.automation.shutdown(wait=False)
        app2.state.detect_tasks.shutdown(wait=False)
        asyncio.run(app2.state.proxy_client.aclose())
        app2.state.db.close()

    # 结构性非法（条目缺 id）也回退默认
    ws2 = tmp_path / "corrupt2-ws"
    ws2.mkdir()
    (ws2 / "flow_presets.json").write_text(json.dumps({"version": 2, "presets": [{"id": "bad"}]}), encoding="utf-8")
    app3 = create_app(data_dir=ws2)
    try:
        b3 = Api(app3).get("/automation/presets").json()
        assert b3["total"] == 14 and b3["default_id"] in {x["id"] for x in b3["items"]}
        assert (ws2 / "flow_presets.json.corrupt").is_file()
    finally:
        app3.state.automation.shutdown(wait=False)
        app3.state.detect_tasks.shutdown(wait=False)
        asyncio.run(app3.state.proxy_client.aclose())
        app3.state.db.close()



# ===========================================================================
# B. options 扩展 + 标注检测
# ===========================================================================
def test_no_sources_blocks_translate_without_mark(api: Api, app, llm: FakeLLM):
    project = new_project(api, name="无标注")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    f2 = upload_file(api, pid, "p02.png")
    profile_id = setup_profile(api)
    vision, text = mref(profile_id, "vision-m"), mref(profile_id, "text-m")
    base = {"project_id": pid, "target_language": "zh-CN"}

    def err(payload: dict) -> dict:
        res = api.post("/automation/runs", json=payload)
        assert res.status_code == 422, f"{res.status_code} {res.text}"
        return res.json()

    # 无 source 且 mark 未启用 → 各种 translate 方式都 422 AUTOMATION_NO_SOURCES
    for translate in (
        stage("text_llm", model=text),
        stage("vision_llm", model=vision),
        stage("llm", model=text),  # 旧别名
    ):
        body = err({**base, "stages": stages2(translate=translate)})
        assert body["code"] == "AUTOMATION_NO_SOURCES", body
        assert "标注" in body["message"] and "打标" in body["message"]
    # extract + translate 也不能绕过（extract 不产生框）
    body = err({**base, "stages": stages2(extract=stage("llm", model=vision), translate=stage("text_llm", model=text))})
    assert body["code"] == "AUTOMATION_NO_SOURCES"
    # 范围按 file_ids：只有选中范围无 source 才 422
    f2_src = create_source(api, f2["id"], content="原文二")
    assert err({**base, "file_ids": [f1["id"]], "stages": stages2(translate=stage("text_llm", model=text))})["code"] == "AUTOMATION_NO_SOURCES"
    # 选中有标注的 f2 → 允许
    run = wait_run(api, post_run(api, {**base, "file_ids": [f2["id"]], "stages": stages2(translate=stage("text_llm", model=text))})["id"])
    assert run["status"] == "done" and run["errors"] == [] and run["progress"]["translations_added"] == 1
    # 也允许 selected 全部：f1 无框、f2 有框 → 范围有 source 即可；f1 无文可译 → 跳过
    run2 = wait_run(api, post_run(api, {**base, "stages": stages2(translate=stage("text_llm", model=text))})["id"])
    assert run2["status"] == "done" and run2["progress"]["files_done"] == 2 and run2["progress"]["files_failed"] == 0
    # 勾选打标（mark=llm）→ 允许（无 source 也能先打标）
    run3 = wait_run(api, post_run(api, {**base, "stages": stages2(mark=stage("llm", model=vision), translate=stage("text_llm", model=text))})["id"])
    assert run3["status"] == "done" and run3["errors"] == []
    assert run3["progress"]["sources_added"] == 2, "f1 无框 → mark 后 2 框；f2 已有框(fill) → mark 跳过"
    # 只有 extract 没有 translate（也无标注）→ 不触发 NO_SOURCES（extract 只记非致命 error）
    f3 = upload_file(api, pid, "p03.png")  # 全新无框页（前面的 run 已给 f1 打过标）
    run4 = wait_run(api, post_run(api, {**base, "file_ids": [f3["id"]], "stages": stages2(extract=stage("llm", model=vision))})["id"])
    assert run4["status"] == "done" and run4["progress"]["files_failed"] == 0
    assert any(e["stage"] == "ocr" and "无框" in e["message"] for e in run4["errors"]), "task-140：extract → tag 签名 ocr"
    # 不存在的 project → 404；未知 tool 仍是 TOOL_INVALID
    assert api.post("/automation/runs", json={**base, "project_id": "p_nope", "stages": stages2(mark={"tool": "local"})}).status_code in {400, 404}
    empty_proj = new_project(api, name="再一个无标注")
    upload_file(api, empty_proj["id"], "q.png")
    assert err({"project_id": empty_proj["id"], "stages": stages2(translate=stage("text_llm", model=text)), "target_language": "zh-CN"})["code"] == "AUTOMATION_NO_SOURCES"


def test_options_annotations_counts(api: Api):
    project = new_project(api, name="标注统计")
    pid = project["id"]
    p0 = api.get("/automation/options", params={"project_id": pid}).json()
    assert p0["files"]["sources_total"] == 0
    assert p0["annotations"] == {"sources_total": 0, "files_with_sources": 0, "files_without_sources": 0}
    f1 = upload_file(api, pid, "a.png")
    f2 = upload_file(api, pid, "b.png")
    f3 = upload_file(api, pid, "c.png")
    create_source(api, f1["id"], content="一")
    create_source(api, f1["id"], content="二")
    create_source(api, f3["id"], content="")
    body = api.get("/automation/options", params={"project_id": pid}).json()
    assert body["files"]["sources_total"] == 3
    assert body["files"]["with_sources"] == 2 and body["files"]["total"] == 3
    assert body["annotations"] == {"sources_total": 3, "files_with_sources": 2, "files_without_sources": 1}
    # translate tools：text_llm / vision_llm + 旧 llm 兼容条目（legacy）
    translate = next(s for s in body["stages"] if s["id"] == "translate")
    assert [t["id"] for t in translate["tools"]] == ["off", "text_llm", "vision_llm", "llm"]
    assert translate["default_tool"] == "text_llm"
    assert next(t for t in translate["tools"] if t["id"] == "vision_llm")["needs_vision"] is True
    assert next(t for t in translate["tools"] if t["id"] == "llm").get("legacy") is True
    # 旧静态 presets 仍保留（旧前端 chips 兼容）
    assert [p["id"] for p in body["presets"]] == ["full", "full_local", "mark", "extract", "translate"]


# ===========================================================================
# C. 每阶段模型 / 统一模型回退 / 旧 body 兼容
# ===========================================================================
def test_per_stage_models_priority_and_unified_fallback(api: Api, app, llm: FakeLLM):
    project = new_project(api, name="每阶段模型")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    s1 = create_source(api, f1["id"], content="原文一")
    s2 = create_source(api, f1["id"], content="原文二")
    profile_id = setup_profile(api)
    vision, text = mref(profile_id, "vision-m"), mref(profile_id, "text-m")
    target = "zh-CN"

    # A) 阶段自带 model 优先于顶层 model（顶层给了 vision-m，translate 用 text-m）
    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages2(translate=stage("text_llm", model=text)),
                "model": vision,
                "target_language": target,
            },
        )["id"],
    )
    assert run["status"] == "done" and run["errors"] == []
    assert llm.requests and llm.requests[0]["model"] == "text-m"
    assert llm.requests[0]["kind"] == "translate_text" and llm.requests[0]["images"] == []
    req = run["request"]
    assert req["model"] == vision, "顶层 model 回显为解析后的顶层值"
    assert req["stages"]["translate"]["model"] == text
    assert req["stages"]["translate"]["tool"] == "text_llm"
    assert req["stages"]["translate"]["prompt"] == ""
    assert req["stages"]["translate"]["target_language"] == "zh-CN"
    assert req["stages"]["mark"] == {"tool": "off", "model": None, "prompt": ""}
    ev = usage_events(app, run["id"])
    assert [e["model"] for e in ev] == ["text-m"] and ev[0]["kind"] == "translate"
    assert run["progress"]["translations_added"] == 2
    assert [t["content"] for t in translations_of(app, f1["id"])] == ["译文-原文一", "译文-原文二"]

    # B) 阶段没给 model → 回退顶层（统一）model（此处 top=vision-m；text 阶段也能用 vision 模型）
    llm.requests.clear()
    run2 = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages2(translate=stage("text_llm")),
                "model": vision,
                "target_language": target,
                "options": {"overwrite": "overwrite"},
            },
        )["id"],
    )
    assert run2["status"] == "done" and run2["errors"] == []
    assert llm.requests[0]["model"] == "vision-m"
    assert run2["request"]["model"] == vision
    assert run2["request"]["stages"]["translate"]["model"] == vision
    # mock 返回同文 → 覆盖模式下相同文本不算 updated（不写库）
    assert run2["progress"]["translations_added"] == 0
    assert run2["progress"]["translations_updated"] == 0
    assert [t["content"] for t in translations_of(app, f1["id"])] == ["译文-原文一", "译文-原文二"]


def test_mixed_stage_models_mark_local_or_llm_then_translate(api: Api, app, llm: FakeLLM):
    project = new_project(api, name="混合阶段模型")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    f2 = upload_file(api, pid, "p02.png")
    profile_id = setup_profile(api)
    vision, text = mref(profile_id, "vision-m"), mref(profile_id, "text-m")
    target = "zh-CN"

    # A) task-140 steps： [mark]+llm(vision) → [ocr]+llm(vision) → [translate]+text_llm(text)；顶层 model=null，各步指定模型
    #    让 mark 返回空 text（草稿框）→ ocr 有目标（否则 mark 措辞不写 text；fill 下 ocr 会跳过）
    llm.behaviors = ["mark_empty"]
    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "file_ids": [f1["id"]],
                "steps": [
                    {"tags": ["mark"], "tool": "llm", "model": vision},
                    {"tags": ["ocr"], "tool": "llm", "model": vision},
                    {"tags": ["translate"], "tool": "text_llm", "model": text},
                ],
                "target_language": target,
            },
        )["id"],
    )
    assert run["status"] == "done" and run["errors"] == []
    assert [r["kind"] for r in llm.requests] == ["mark", "extract", "translate_text"]
    assert [r["model"] for r in llm.requests] == ["vision-m", "vision-m", "text-m"]
    req = run["request"]
    assert req["model"] is None
    assert req["stages"]["mark"]["model"] == vision
    assert req["stages"]["extract"]["model"] == vision
    assert req["stages"]["translate"]["model"] == text
    assert req["stages"]["translate"]["target_language"] == "zh-CN"
    assert run["progress"] == {
        "files_total": 1,
        "files_done": 1,
        "files_failed": 0,
        "sources_added": 2,
        "sources_updated": 2,
        "contents_written": 2,
        "translations_added": 2,
        "translations_updated": 0,
    }
    ev = usage_events(app, run["id"])
    assert [(e["kind"], e["model"]) for e in ev] == [
        ("detect", "vision-m"),
        ("recognize", "vision-m"),
        ("translate", "text-m"),
    ]
    assert [r["content"] for r in sources_of(app, f1["id"])] == ["识别0", "识别1"]
    assert [t["content"] for t in translations_of(app, f1["id"])] == ["译文-识别0", "译文-识别1"]

    # B) 本地打标（已有框 → fill 跳过 detector）+ 文本翻译（阶段模型 text-m；顶层 model=null）
    fake = use_fake_detector(app)
    create_source(api, f2["id"], content="本地原文一")
    llm.requests.clear()
    run2 = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "file_ids": [f2["id"]],
                "stages": stages2(mark=stage("local"), translate=stage("text_llm", model=text)),
                "target_language": target,
            },
        )["id"],
    )
    assert run2["status"] == "done" and run2["errors"] == []
    assert fake.calls == 0, "fill 下已有框 → mark=local 跳过"
    assert [r["kind"] for r in llm.requests] == ["translate_text"]
    assert llm.requests[0]["model"] == "text-m"
    assert run2["progress"]["sources_added"] == 0 and run2["progress"]["translations_added"] == 1
    assert [t["content"] for t in translations_of(app, f2["id"])] == ["译文-本地原文一"]
    assert run2["request"]["stages"]["mark"] == {"tool": "local", "model": None, "prompt": ""}
    assert run2["request"]["stages"]["translate"]["model"] == text
    assert run2["stats"]["llm_calls"] == 1


def test_old_body_alias_llm_equals_text_llm(api: Api, app, llm: FakeLLM):
    project = new_project(api, name="旧body")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    create_source(api, f1["id"], content="旧原文")
    profile_id = setup_profile(api)
    vision = mref(profile_id, "vision-m")

    # 旧 body：stages 只有 tool + 顶层 model + target_language（无 prompt/model/target_language 子字段）
    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": {"mark": {"tool": "off"}, "extract": {"tool": "off"}, "translate": {"tool": "llm"}},
                "model": vision,
                "target_language": "zh-CN",
            },
        )["id"],
    )
    assert run["status"] == "done" and run["errors"] == []
    # 旧别名 llm = 文字翻译（text path）：无图片、用 source.content
    assert [r["kind"] for r in llm.requests] == ["translate_text"]
    assert llm.requests[0]["images"] == []
    assert "旧原文" in llm.requests[0]["user"]
    # echo：tool 原样 "llm"；model/prompt 新字段补齐；target_language
    assert run["request"]["stages"]["translate"] == {
        "tool": "llm",
        "model": vision,
        "prompt": "",
        "target_language": "zh-CN",
    }
    assert run["request"]["stages"]["mark"] == {"tool": "off", "model": None, "prompt": ""}
    assert run["request"]["model"] == vision
    assert run["progress"]["translations_added"] == 1
    assert [t["content"] for t in translations_of(app, f1["id"])] == ["译文-旧原文"]

    # 旧 body：mark=llm + extract=llm + translate=llm，顶层 model（老 task-118 写法）→ 仍就工作
    f2 = upload_file(api, pid, "p02.png")
    llm.requests.clear()
    run2 = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "file_ids": [f2["id"]],
                "stages": {"mark": {"tool": "llm"}, "extract": {"tool": "llm"}, "translate": {"tool": "llm"}},
                "model": vision,
                "target_language": "zh-CN",
            },
        )["id"],
    )
    assert run2["status"] == "done" and run2["errors"] == []
    # mark=llm 返回的框带原文 → fill 下 extract 无需识别（跳过）→ 直接文字翻译
    assert [r["kind"] for r in llm.requests] == ["mark", "translate_text"]
    assert all(r["model"] == "vision-m" for r in llm.requests)
    assert run2["request"]["stages"]["translate"]["tool"] == "llm"
    assert run2["request"]["stages"]["translate"]["model"] == vision
    assert run2["progress"]["sources_added"] == 2 and run2["progress"]["contents_written"] == 2, (
        "task-140：旧 stages mark=llm → [mark+ocr] 一次调用写入框+原文（原 mark 文本），contents_written 计入"
    )
    assert [t["content"] for t in translations_of(app, f2["id"])] == ["译文-こんにちは", "译文-さようなら"]


# ===========================================================================
# D. 图片翻译 vision_llm
# ===========================================================================
def test_vision_llm_translates_from_image_without_extract(api: Api, app, llm: FakeLLM):
    project = new_project(api, name="图片翻译")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    s1 = create_source(api, f1["id"], content="", vertices=BOX_A)
    s2 = create_source(api, f1["id"], content="", vertices=BOX_B)
    profile_id = setup_profile(api)
    vision = mref(profile_id, "vision-m")
    payload = {
        "project_id": pid,
        "stages": stages2(translate=stage("vision_llm", model=vision, target_language="zh-CN")),
        "target_language": "zh-CN",
    }

    # 1) 无 extract：只有 1 次 vision translate 请求；不写 source.content
    run = wait_run(api, post_run(api, payload)["id"])
    assert run["status"] == "done" and run["errors"] == []
    assert [r["kind"] for r in llm.requests] == ["translate_vision"]
    req0 = llm.requests[0]
    assert req0["images"], "图片翻译必须带图片"
    raw = base64.b64decode(req0["images"][0])
    assert raw[:2] == b"\xff\xd8"
    assert "目标语言：中文（简体）（zh-CN）" in req0["user"]
    assert "0: bbox=[0.1000,0.1000,0.5000,0.3000]" in req0["user"]
    assert "1: bbox=[0.5500,0.6000,0.9000,0.8500]" in req0["user"]
    assert "待翻译原文列表" not in req0["user"], "图片翻译不发原文 items；也不依赖 content"
    assert req0["body"]["format"] == "json" and req0["body"]["think"] is False
    # Round18：profile 未显式设置 max_tokens（默认 null）→ 首试不发送 num_predict，用模型自带默认
    assert "num_predict" not in req0["body"]["options"]
    assert "temperature" not in req0["body"]["options"]
    assert run["request"]["stages"]["translate"]["tool"] == "vision_llm"
    assert run["progress"] == {
        "files_total": 1,
        "files_done": 1,
        "files_failed": 0,
        "sources_added": 0,
        "sources_updated": 0,
        "contents_written": 0,
        "translations_added": 2,
        "translations_updated": 0,
    }
    # 框未改、content 仍空（图片翻译不写 content）
    rows = sources_of(app, f1["id"])
    assert [r["content"] for r in rows] == ["", ""]
    assert [json.loads(r["vertices_json"]) for r in rows] == [BOX_A, BOX_B]
    trs = translations_of(app, f1["id"])
    assert [t["content"] for t in trs] == ["图译0-1", "图译1-1"]
    assert [t["slid"] for t in trs] == [s1["id"], s2["id"]]
    assert all(t["target_language"] == "zh-CN" for t in trs)
    ev = usage_events(app, run["id"])
    assert [(e["kind"], e["ok"], e["page_id"]) for e in ev] == [("translate", 1, f1["id"])]
    assert run["stats"]["llm_calls"] == 1

    # 2) fill 重跑：已有译文 → 0 次 LLM 调用
    run2 = wait_run(api, post_run(api, payload)["id"])
    assert run2["status"] == "done" and run2["errors"] == []
    assert run2["stats"]["llm_calls"] == 0 and len(llm.requests) == 1
    assert [t["content"] for t in translations_of(app, f1["id"])] == ["图译0-1", "图译1-1"]

    # 3) 删掉一条译文 → fill 只翻缺的那个框（只送 1 个 bbox）
    deleted = api.post(f"/sources/{s1['id']}/translations", json={"content": "", "target_id": "zh-CN"})
    assert deleted.status_code == 204, deleted.text
    run3 = wait_run(api, post_run(api, payload)["id"])
    assert run3["status"] == "done" and run3["errors"] == []
    assert len(llm.requests) == 2
    req3 = llm.requests[1]
    assert req3["kind"] == "translate_vision"
    assert req3["user"].count("bbox=") == 1 and "0: bbox=" in req3["user"]
    assert run3["progress"]["translations_added"] == 1 and run3["progress"]["translations_updated"] == 0
    trs = {t["slid"]: t for t in translations_of(app, f1["id"])}
    assert trs[s1["id"]]["content"] == "图译0-2"
    assert trs[s2["id"]]["content"] == "图译1-1", "已有译文不动"

    # 4) overwrite：全部框重译（译文变化 → translations_updated=2；不新增行）
    run4 = wait_run(api, post_run(api, {**payload, "options": {"overwrite": "overwrite"}})["id"])
    assert run4["status"] == "done" and run4["errors"] == []
    req4 = llm.requests[2]
    assert req4["user"].count("bbox=") == 2
    assert run4["progress"]["translations_added"] == 0 and run4["progress"]["translations_updated"] == 2
    assert [t["content"] for t in translations_of(app, f1["id"])] == ["图译0-3", "图译1-3"]
    assert len(translations_of(app, f1["id"])) == 2


def test_vision_llm_needs_vision_model_and_target(api: Api, app):
    project = new_project(api, name="图片翻译校验")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    create_source(api, f1["id"], content="")
    profile_id = setup_profile(api)
    vision, text = mref(profile_id, "vision-m"), mref(profile_id, "text-m")
    base = {"project_id": pid, "stages": stages2(translate=stage("vision_llm", model=text)), "target_language": "zh-CN"}
    res = api.post("/automation/runs", json=base)
    assert res.status_code == 422 and res.json()["code"] == "AUTOMATION_MODEL_NOT_VISION"
    assert res.json().get("stage") == "translate"
    # 缺 target_language
    res2 = api.post("/automation/runs", json={"project_id": pid, "stages": stages2(translate=stage("vision_llm", model=vision))})
    assert res2.status_code == 422 and res2.json()["code"] == "AUTOMATION_TARGET_LANGUAGE_REQUIRED"
    # 不存在的 stage model → 报 MODEL_NOT_FOUND；缺 model → MODEL_REQUIRED（带 stage 信息）
    res3 = api.post("/automation/runs", json={"project_id": pid, "stages": stages2(translate=stage("vision_llm", model={"profile_id": "lp_nope", "model": "x"})), "target_language": "zh-CN"})
    assert res3.status_code == 422 and res3.json()["code"] == "AUTOMATION_MODEL_NOT_FOUND"
    res4 = api.post("/automation/runs", json={"project_id": pid, "stages": stages2(translate=stage("vision_llm")), "target_language": "zh-CN"})
    assert res4.status_code == 422 and res4.json()["code"] == "AUTOMATION_MODEL_REQUIRED"
    assert res4.json().get("stage") == "translate"
    # 目标语言也可放在 stages.translate.target_language（预设带出；顶层没给时兜底）→ 能过校验并运行
    r = api.post(
        "/automation/runs",
        json={"project_id": pid, "stages": stages2(translate=stage("vision_llm", model=vision, target_language="zh-CN"))},
    )
    assert r.status_code == 202, r.text
    assert r.json()["request"]["target_language"] == "zh-CN"
    assert r.json()["request"]["stages"]["translate"]["target_language"] == "zh-CN"
    wait_run(api, r.json()["id"])
    # mark=llm 阶段没给 model、顶层也没有 → MODEL_REQUIRED（stage=mark）
    res5 = api.post("/automation/runs", json={"project_id": pid, "stages": stages2(mark=stage("llm"))})
    # 旧 stages mark=llm → 步骤签名 mark+ocr（task-140）
    assert res5.status_code == 422 and res5.json()["code"] == "AUTOMATION_MODEL_REQUIRED" and res5.json().get("stage") == "mark+ocr"
    # extract stage model 不 vision → NOT_VISION（stage=ocr）
    res6 = api.post("/automation/runs", json={"project_id": pid, "stages": stages2(extract=stage("llm", model=text))})
    assert res6.status_code == 422 and res6.json()["code"] == "AUTOMATION_MODEL_NOT_VISION" and res6.json().get("stage") == "ocr"


def test_vision_llm_mixed_pages_no_boxes_and_after_local_mark(api: Api, app, llm: FakeLLM):
    project = new_project(api, name="图片翻译混合")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    f2 = upload_file(api, pid, "p02.png")
    create_source(api, f1["id"], content="", vertices=BOX_A)  # f1 有 1 框；f2 无框
    profile_id = setup_profile(api)
    vision = mref(profile_id, "vision-m")
    target = "zh-CN"

    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages2(translate=stage("vision_llm", model=vision)),
                "target_language": target,
            },
        )["id"],
    )
    assert run["status"] == "done", "范围里 f1 有框 → 允许（不会 NO_SOURCES）"
    assert run["progress"]["files_done"] == 2 and run["progress"]["files_failed"] == 0
    assert run["progress"]["translations_added"] == 1
    assert len(llm.requests) == 1 and llm.requests[0]["user"].count("bbox=") == 1
    assert len(run["errors"]) == 1
    err = run["errors"][0]
    assert err["file_id"] == f2["id"] and err["stage"] == "translate" and "无框" in err["message"]
    assert translations_of(app, f2["id"]) == []

    # mark=local + translate=vision_llm（跳过 extract）：本地出框 → 直接看图翻译
    fake = use_fake_detector(app)
    llm.requests.clear()
    run2 = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "file_ids": [f2["id"]],
                "stages": stages2(mark=stage("local"), translate=stage("vision_llm", model=vision)),
                "target_language": target,
            },
        )["id"],
    )
    assert run2["status"] == "done" and run2["errors"] == []
    assert fake.calls == 1
    assert [r["kind"] for r in llm.requests] == ["translate_vision"]
    assert llm.requests[0]["user"].count("bbox=") == 2
    assert run2["progress"]["sources_added"] == 2
    assert run2["progress"]["translations_added"] == 2
    assert run2["progress"]["contents_written"] == 0, "图片翻译不写原文"
    assert [t["content"] for t in translations_of(app, f2["id"])] == ["图译0-1", "图译1-1"]


# ===========================================================================
# E. 提示词：默认 / 自定义替换 + 自动追加格式要求
# ===========================================================================
def test_prompts_default_exact_and_custom_append(api: Api, app, llm: FakeLLM):
    project = new_project(api, name="提示词")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    profile_id = setup_profile(api)
    vision = mref(profile_id, "vision-m")
    defaults = default_prompts(api)

    # 1) mark 默认：走统一组合式（BASE + SCHEMA + 任务块 + 契约）；旧 default_prompts 仍保留作兼容
    run = wait_run(api, post_run(api, {"project_id": pid, "stages": stages2(mark=stage("llm", model=vision))})["id"])
    assert run["status"] == "done" and run["errors"] == []
    sys_mark = llm.requests[0]["system"]
    assert "专业的漫画本地化从业者" in sys_mark and "【任务：创建文字框" in sys_mark
    assert "[x0,y0,x1,y1]" in sys_mark and "direction" in sys_mark and "rtl" in sys_mark
    assert "{{" not in sys_mark
    assert defaults["mark"] != sys_mark and "排版分析" in defaults["mark"], "旧 7 套默认仍原样可读"
    assert run["request"]["stages"]["mark"]["prompt"] == ""

    # 2) mark 自定义（没有 JSON/boxes/bbox 关键词）→ system = 自定义 + 追加格式块
    custom = "请找出这一页所有对话框，按阅读顺序从上到下排列。"
    llm.requests.clear()
    run2 = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages2(mark=stage("llm", model=vision, prompt=custom)),
                "options": {"overwrite": "overwrite"},
            },
        )["id"],
    )
    assert run2["status"] == "done" and run2["errors"] == []
    sysmsg = llm.requests[0]["system"]
    assert sysmsg.startswith(custom) and "boxes" in sysmsg and "bbox" in sysmsg and "JSON" in sysmsg
    assert sysmsg != custom and len(sysmsg) > len(custom)
    assert run2["request"]["stages"]["mark"]["prompt"] == custom

    # 3) mark 自定义且已自带 json+boxes+bbox → 原样（不追加）
    self_contained = '请只输出 JSON：{"boxes":[{"bbox":[0,0,1,1],"text":"","position":"IN"}]}'
    llm.requests.clear()
    run3 = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages2(mark=stage("llm", model=vision, prompt=self_contained)),
                "options": {"overwrite": "overwrite"},
            },
        )["id"],
    )
    assert run3["status"] == "done" and llm.requests[0]["system"] == self_contained
    # 数据（图片）仍由后端追加：请求带图，user 消息是固定数据提示
    assert llm.requests[0]["images"] and llm.requests[0]["user"] == "请分析这一页图片，输出 JSON。"

    # 4) extract 默认 vs 自定义（空原文框：用本地打标产生）
    fake = use_fake_detector(app)
    f2 = upload_file(api, pid, "p02.png")
    llm.requests.clear()
    run4 = wait_run(
        api,
        post_run(api, {"project_id": pid, "file_ids": [f2["id"]], "stages": stages2(mark=stage("local"), extract=stage("llm", model=vision))})["id"],
    )
    assert run4["status"] == "done" and run4["errors"] == []
    assert llm.requests[0]["kind"] == "extract"
    sys_extract = llm.requests[0]["system"]
    assert "OCR 原文回填" in sys_extract and "专业的漫画本地化从业者" in sys_extract
    assert defaults["extract"] != sys_extract
    assert "0: bbox=" in llm.requests[0]["user"]
    assert [r["content"] for r in sources_of(app, f2["id"])] == ["识别0", "识别1"]

    # extract 自定义（没写 json/texts）→ 追加
    f3 = upload_file(api, pid, "p03.png")
    create_source(api, f3["id"], content="", vertices=BOX_A)
    llm.requests.clear()
    run5 = wait_run(
        api,
        post_run(api, {"project_id": pid, "file_ids": [f3["id"]], "stages": stages2(extract=stage("llm", model=vision, prompt="只识别每个框里的文字。"))})["id"],
    )
    assert run5["status"] == "done" and run5["errors"] == []
    sys5 = llm.requests[0]["system"]
    assert sys5.startswith("只识别每个框里的文字。") and "texts" in sys5 and "JSON" in sys5
    assert [r["content"] for r in sources_of(app, f3["id"])] == ["识别0"]


def test_prompts_translate_text_and_vision_custom(api: Api, app, llm: FakeLLM):
    project = new_project(api, name="翻译提示词")
    pid = project["id"]
    profile_id = setup_profile(api)
    vision, text = mref(profile_id, "vision-m"), mref(profile_id, "text-m")
    defaults = default_prompts(api)

    # 文字翻译：默认 system = 组合式（BASE + 文字翻译任务 + 契约；无 SCHEMA）；自定义仍走旧整段语义
    f1 = upload_file(api, pid, "p01.png")
    create_source(api, f1["id"], content="原文甲")
    llm.requests.clear()
    run = wait_run(
        api,
        post_run(api, {"project_id": pid, "file_ids": [f1["id"]], "stages": stages2(translate=stage("text_llm", model=text)), "target_language": "zh-CN"})["id"],
    )
    assert run["status"] == "done"
    assert llm.requests[0]["kind"] == "translate_text"
    sys_text = llm.requests[0]["system"]
    assert "【任务：漫画翻译（文字翻译" in sys_text
    assert "目标语言：中文（简体）（zh-CN）" in sys_text
    assert "【输入数据结构】" not in sys_text, "文字翻译无图：不注入 SCHEMA"
    assert defaults["translate_text"] != sys_text
    assert "目标语言：中文（简体）（zh-CN）" in llm.requests[0]["user"] and "原文甲" in llm.requests[0]["user"]

    llm.requests.clear()
    custom = "把下面的漫画台词翻成简体中文，语气口语化。"
    run2 = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "file_ids": [f1["id"]],
                "stages": stages2(translate=stage("text_llm", model=text, prompt=custom)),
                "target_language": "zh-CN",
                "options": {"overwrite": "overwrite"},
            },
        )["id"],
    )
    assert run2["status"] == "done" and run2["errors"] == []
    sys2 = llm.requests[0]["system"]
    assert sys2.startswith(custom) and "translations" in sys2 and "JSON" in sys2
    assert "目标语言：中文（简体）（zh-CN）" in llm.requests[0]["user"]

    # 图片翻译：默认 system = 组合式（BASE + SCHEMA + 翻译任务 + 契约）；自定义仍走旧整段语义
    f2 = upload_file(api, pid, "p02.png")
    create_source(api, f2["id"], content="", vertices=BOX_A)
    llm.requests.clear()
    run3 = wait_run(
        api,
        post_run(api, {"project_id": pid, "file_ids": [f2["id"]], "stages": stages2(translate=stage("vision_llm", model=vision)), "target_language": "zh-CN"})["id"],
    )
    assert run3["status"] == "done" and run3["errors"] == []
    assert llm.requests[0]["kind"] == "translate_vision"
    sys_vision = llm.requests[0]["system"]
    assert "【任务：漫画翻译（多模态" in sys_vision and "【输入数据结构】" in sys_vision
    assert "附加检查模式" not in sys_vision and "corrections" not in sys_vision
    assert defaults["translate_vision"] != sys_vision
    assert llm.requests[0]["images"]
    assert "目标语言：中文（简体）（zh-CN）" in llm.requests[0]["user"] and "0: bbox=" in llm.requests[0]["user"]

    llm.requests.clear()
    custom_v = "直接看漫画图，把框里的日文翻成中文。"
    run4 = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "file_ids": [f2["id"]],
                "stages": stages2(translate=stage("vision_llm", model=vision, prompt=custom_v)),
                "target_language": "zh-CN",
                "options": {"overwrite": "overwrite"},
            },
        )["id"],
    )
    assert run4["status"] == "done" and run4["errors"] == []
    sys4 = llm.requests[0]["system"]
    assert sys4.startswith(custom_v) and "translations" in sys4 and "JSON" in sys4
    assert llm.requests[0]["images"] and "0: bbox=" in llm.requests[0]["user"]
