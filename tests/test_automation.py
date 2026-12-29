"""task-118 · 客户端自动化流水线（`/local/v1/automation/*`）测试 —— 全程 mock LLM（零网络）。

覆盖：
1. `GET /automation/options`：stages/tools/presets/models/defaults/target_languages/files 统计；
2. `POST /automation/runs` 校验（阶段/工具/模型/视觉/目标语言/file_ids/concurrency）→ 202 + 后台执行；
3. mark=local（假 ComicDetector 出框 → source box_source=local / machine=1 / 8 浮点归一化 / rank 按 y,x）；
   mark=llm（视觉 LLM → 出框 + content；position IN/OUT → position_type 1/2）；
   extract=llm（一页一次 + 框列表 → 回填 content）；translate=llm（一页一次批量 → upsert translation）；
4. fill / overwrite 语义（已有框跳过 mark、只剩空原文才提取、只缺译文才翻；overwrite 替换框/译文）；
5. 单页失败继续下一页并记 errors；失败调用也进 usage（ok=0）；
6. cancel：queued 立即 cancelled；running 等 in-flight 调用返回后停（不再写库）；
7. stats 来自本次 run 的 `llm_usage_event`（run_id/page_id/kind=detect|recognize|translate）+ elapsed/tokens_per_s；
8. `LlmChatRequest.images`：Ollama / OpenAI 兼容 / Anthropic / 老 payload 的图片 payload 形状 + 纯文本零变化。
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
from moeflow_client.ids import new_ulid
from moeflow_client.llm.providers import get_provider
from moeflow_client.llm.service import (
    ChatMessage,
    LlmChatRequest,
    build_ollama_payload,
    build_openai_payload,
    build_profile_payload,
)

API = "/local/v1"
LLM_BASE = "http://llm.test:11434"
DATA_URL_PNG = "data:image/png;base64,AAAA"
B64_PNG = "AAAA"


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
        raise AssertionError(f"自动化测试禁止外部网络: connect({address!r})")

    def guarded_create_connection(address, *args, **kwargs):
        if _is_local(address):
            return real_create_connection(address, *args, **kwargs)
        attempts.append(repr(address))
        raise AssertionError(f"自动化测试禁止外部网络: create_connection({address!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    yield attempts
    assert attempts == [], f"发生了外部网络访问: {attempts}"


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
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


def make_png(width: int = 48, height: int = 36, color=(180, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


class FakeLLM:
    """Ollama `/api/chat` mock：按 system prompt 判断阶段并返回 JSON。"""

    def __init__(self):
        self.requests: list[dict] = []
        self.behaviors: list[str] = []
        self.overrides: dict[str, str] = {}

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    @staticmethod
    def _kind(system: str) -> str:
        if "排版分析" in system:
            return "mark"
        if "OCR" in system:
            return "extract"
        if "漫画翻译" in system:
            return "translate"
        return "unknown"

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        messages = body.get("messages") or []
        system = next((str(m.get("content") or "") for m in messages if m.get("role") == "system"), "")
        user = next((str(m.get("content") or "") for m in messages if m.get("role") == "user"), "")
        kind = self._kind(system)
        images = [img for m in messages for img in (m.get("images") or [])]
        self.requests.append(
            {"kind": kind, "body": body, "system": system, "user": user, "images": images, "url": str(request.url)}
        )
        behavior = self.behaviors.pop(0) if self.behaviors else None
        if behavior is None:
            behavior = self.overrides.get(kind)
        if behavior and behavior.startswith("json:"):
            # task-270：测试可指定自定义 JSON 响应（如带 corrections 的检查结果）
            return self._respond(body, behavior.split(":", 1)[1])
        if behavior and behavior.startswith("reasoning_json:"):
            # task-55：模拟「正文为空、最终 JSON 全在 thinking 通道」（Ollama /api/chat 的 message.thinking）
            return self._respond_reasoning(body, behavior.split(":", 1)[1])
        if behavior == "garbage":
            return self._respond(body, "这不是 JSON，只是一段普通文本。")
        if behavior == "http500":
            return httpx.Response(500, json={"error": "mock boom"})
        if behavior and behavior.startswith("sleep:"):
            time.sleep(float(behavior.split(":", 1)[1]))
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
        elif kind == "translate":
            pairs = [(int(m.group(1)), m.group(2)) for m in re.finditer(r"^(\d+): (.+)$", user, re.M)]
            payload = {"translations": [{"i": i, "text": f"译文-{text}"} for i, text in pairs]}
        else:
            raise AssertionError(f"mock 不认识这个 prompt: {system[:80]}")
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

    @staticmethod
    def _respond_reasoning(body: dict, thinking: str) -> httpx.Response:
        n_images = sum(len(m.get("images") or []) for m in body.get("messages") or [])
        data = {
            "model": body.get("model", "mock"),
            "message": {"role": "assistant", "content": "", "thinking": thinking},
            "done": True,
            "prompt_eval_count": 120 + 30 * n_images,
            "eval_count": 15 + len(thinking) // 10,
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
    def __init__(self, boxes=None, skipped: str = "", available: bool = True):
        self.boxes = DEFAULT_BOXES if boxes is None else boxes
        self.skipped = skipped
        self.available = available
        self.calls = 0

    def describe(self):
        return {"available": self.available}

    def detect_bytes(self, data: bytes):
        self.calls += 1
        return {
            "width": 48,
            "height": 36,
            "skipped": self.skipped,
            "boxes": [] if self.skipped else [dict(b) for b in self.boxes],
            "elapsed_ms": 1.0,
        }


@pytest.fixture
def make_app(tmp_path: Path):
    apps: list = []
    counter = {"n": 0}

    def _make(llm: FakeLLM | None = None, **kwargs):
        counter["n"] += 1
        app = create_app(
            data_dir=tmp_path / f"ws{counter['n']}",
            llm_transport=llm.transport if llm is not None else None,
            **kwargs,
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
    return make_app(llm)


@pytest.fixture
def api(app) -> Api:
    return Api(app)


def use_fake_detector(app, fake: FakeDetector) -> FakeDetector:
    app.state.detector = fake
    app.state.automation.detector = fake
    return fake


def new_project(api: Api, name: str = "自动化测试", targets=None, source="ja") -> dict:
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


def create_source(api: Api, fid: str, content: str = "", **extra) -> dict:
    res = api.post(
        f"/files/{fid}/sources",
        json={"x": 0.2, "y": 0.2, "content": content, "position_type": 1, **extra},
    )
    assert res.status_code == 201, res.text
    return res.json()


def add_translation(api: Api, slid: str, content: str, target: str = "zh-CN") -> dict:
    res = api.post(f"/sources/{slid}/translations", json={"content": content, "target_id": target})
    assert res.status_code == 200, res.text
    return res.json()


def mark_sources_llm(app, *slids: str) -> None:
    """task-311：把测试源标记为「非人工」框（box_source=llm / machine=1）。

    API `POST /files/{fid}/sources` 创建的框是 manual/machine=0（人工保护对象）；task-311 起
    locked 框的字段/结构修正会被跳过（skipped_protected）。旧 translate_check 测试测的是
    「LLM 框上的修正回填」，用它把夹具改成 LLM 源；人工保护另有专门用例。
    """
    with app.state.db.transaction() as conn:
        for slid in slids:
            conn.execute(
                "UPDATE source SET box_source = 'llm', machine = 1 WHERE slid = ?", (slid,)
            )


def setup_profile(api: Api) -> str:
    res = api.post(
        "/llm/profiles",
        json={
            "alias": "自动化测试 Ollama",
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


def model_ref(profile_id: str, model: str = "vision-m", reasoning: str | None = "off") -> dict:
    ref: dict = {"profile_id": profile_id, "model": model}
    if reasoning is not None:
        ref["reasoning"] = reasoning
    return ref


def stages(mark: str = "off", extract: str = "off", translate: str = "off") -> dict:
    return {"mark": {"tool": mark}, "extract": {"tool": extract}, "translate": {"tool": translate}}


def post_run(api: Api, payload: dict) -> dict:
    res = api.post("/automation/runs", json=payload)
    assert res.status_code == 202, res.text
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
    raise AssertionError(f"run {run_id} 未在 {timeout}s 内结束：{body.get('status')}")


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
        for r in app.state.db.query_all(
            "SELECT * FROM llm_usage_event WHERE run_id = ? ORDER BY id", (run_id,)
        )
    ]


# ---------------------------------------------------------------------------
# 1. options
# ---------------------------------------------------------------------------
def test_options_shape_and_file_stats(api: Api, app):
    project = new_project(api, name="选项测试")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    f2 = upload_file(api, pid, "p02.png")
    upload_file(api, pid, "p03.png")
    # f1：有框 + 有原文 + 有译文；f2：有框但空原文
    s1 = create_source(api, f1["id"], content="原文一")
    create_source(api, f2["id"], content="")
    add_translation(api, s1["id"], "译文一")
    profile_id = setup_profile(api)

    res = api.get("/automation/options", params={"project_id": pid})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["project_id"] == pid
    assert body["target_languages"] == ["zh-CN"]
    assert body["default_target_language"] == "zh-CN"
    assert body["files"] == {
        "total": 3,
        "with_sources": 2,
        "with_content": 1,
        "with_translations": 1,
        "sources_total": 2,
    }
    assert body["annotations"] == {
        "sources_total": 2,
        "files_with_sources": 2,
        "files_without_sources": 1,
    }
    assert [s["id"] for s in body["stages"]] == ["mark", "extract", "translate"]
    assert [s["label"] for s in body["stages"]] == ["打标", "提取文本", "翻译"]
    mark, extract, translate = body["stages"]
    assert [t["id"] for t in mark["tools"]] == ["off", "local", "llm"]
    # task-217：extract 新增 local（本地 OCR）；旧 ocr 工具名保留为 legacy（不可用，validate 拒绝）
    assert [t["id"] for t in extract["tools"]] == ["off", "local", "llm", "ocr"]
    assert [t["id"] for t in translate["tools"]] == ["off", "text_llm", "vision_llm", "llm"]
    assert mark["default_tool"] == extract["default_tool"] == "llm"
    assert translate["default_tool"] == "text_llm"
    assert [t for t in extract["tools"] if t["id"] == "ocr"][0]["available"] is False
    assert [t for t in extract["tools"] if t["id"] == "ocr"][0]["legacy"] is True
    extract_local = next(t for t in extract["tools"] if t["id"] == "local")
    assert isinstance(extract_local["available"], bool) and extract_local["needs_vision"] is False
    assert next(t for t in mark["tools"] if t["id"] == "llm")["needs_vision"] is True
    assert next(t for t in translate["tools"] if t["id"] == "text_llm")["needs_vision"] is False
    assert next(t for t in translate["tools"] if t["id"] == "vision_llm")["needs_vision"] is True
    # 旧 llm 条目保留但带 legacy 标记（旧前端兼容；新前端只用 text_llm/vision_llm）
    assert next(t for t in translate["tools"] if t["id"] == "llm")["legacy"] is True
    assert [p["id"] for p in body["presets"]] == ["full", "full_local", "mark", "extract", "translate"]
    full = next(p for p in body["presets"] if p["id"] == "full")
    assert full["stages"] == {"mark": "llm", "extract": "llm", "translate": "llm"}
    local = next(p for p in body["presets"] if p["id"] == "full_local")
    assert local["stages"] == {"mark": "local", "extract": "llm", "translate": "llm"}
    assert body["defaults"] == {"model": None, "target_language": "zh-CN", "concurrency": 1}

    models = body["models"]
    assert len(models) == 2, models
    vision = next(m for m in models if m["model"] == "vision-m")
    text = next(m for m in models if m["model"] == "text-m")
    assert vision["profile_id"] == profile_id and vision["profile_alias"] == "自动化测试 Ollama"
    assert vision["provider"] == "ollama" and vision["vision"] is True
    assert vision["reasoning_efforts"] == ["off"] and vision["reasoning_default"] == "off"
    assert text["vision"] is False
    assert "base_url" not in vision, "options 不透出 base_url（不必要）"


def test_options_unknown_project_and_empty_models(api: Api):
    assert api.get("/automation/options", params={"project_id": f"p_{new_ulid()}"}).status_code == 404
    assert api.get("/automation/options").status_code == 422
    project = new_project(api, name="无模型")
    body = api.get("/automation/options", params={"project_id": project["id"]}).json()
    assert body["models"] == []
    assert body["files"]["total"] == 0


# ---------------------------------------------------------------------------
# 2. POST /runs 校验
# ---------------------------------------------------------------------------
def test_run_validation_errors(api: Api):
    project = new_project(api, name="校验")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    other = new_project(api, name="别的项目")
    other_file = upload_file(api, other["id"], "x.png")
    profile_id = setup_profile(api)
    vision = model_ref(profile_id, "vision-m")
    text_model = model_ref(profile_id, "text-m")
    base = {"project_id": pid, "file_ids": [f1["id"]]}

    def code(payload: dict, expected_status: int = 422) -> str:
        res = api.post("/automation/runs", json=payload)
        assert res.status_code == expected_status, f"{res.status_code} {res.text}"
        return res.json()["code"]

    assert code({**base, "stages": stages()}) == "AUTOMATION_NO_STAGES"
    assert code({**base}) == "AUTOMATION_NO_STAGES"
    assert code({**base, "stages": stages(mark="bogus")}) == "AUTOMATION_TOOL_INVALID"
    assert code({**base, "stages": stages(extract="ocr")}) == "AUTOMATION_TOOL_UNAVAILABLE"
    assert code({**base, "stages": stages(translate="local")}) == "AUTOMATION_TOOL_INVALID"
    assert code({**base, "stages": stages(mark="llm")}) == "AUTOMATION_MODEL_REQUIRED"
    assert code({**base, "stages": stages(mark="llm"), "model": {"profile_id": "lp_nope", "model": "vision-m"}}) == "AUTOMATION_MODEL_NOT_FOUND"
    assert code({**base, "stages": stages(mark="llm"), "model": model_ref(profile_id, "not-checked")}) == "AUTOMATION_MODEL_NOT_CHECKED"
    assert code({**base, "stages": stages(mark="llm"), "model": text_model}) == "AUTOMATION_MODEL_NOT_VISION"
    assert code({**base, "stages": stages(extract="llm"), "model": text_model}) == "AUTOMATION_MODEL_NOT_VISION"
    assert code({**base, "stages": stages(translate="llm"), "model": vision}) == "AUTOMATION_TARGET_LANGUAGE_REQUIRED"
    assert (
        code({**base, "stages": stages(translate="llm"), "model": vision, "target_language": "en"})
        == "AUTOMATION_TARGET_LANGUAGE_INVALID"
    )
    assert code({**base, "file_ids": []}) == "AUTOMATION_NO_FILES"
    assert code({**base, "file_ids": [other_file["id"]], "stages": stages(mark="local")}) == "AUTOMATION_FILE_NOT_IN_PROJECT"
    assert api.post("/automation/runs", json={**base, "file_ids": ["f_nope"], "stages": stages(mark="local")}).status_code in {400, 404}
    assert code({**base, "stages": stages(mark="local"), "options": {"concurrency": 0}}) == "AUTOMATION_CONCURRENCY_INVALID"
    assert code({**base, "stages": stages(mark="local"), "options": {"concurrency": 99}}) == "AUTOMATION_CONCURRENCY_INVALID"
    # 非法 overwrite / 类型错 → FastAPI 常规 422
    assert api.post("/automation/runs", json={**base, "stages": stages(mark="local"), "options": {"overwrite": "bogus"}}).status_code == 422
    assert api.post("/automation/runs", json={**base, "stages": stages(mark="local"), "options": {"concurrency": "x"}}).status_code == 422

    # 合法：mark=local 不传 model
    fake = FakeDetector()
    app = api.app
    use_fake_detector(app, fake)
    res = api.post("/automation/runs", json={**base, "stages": stages(mark="local")})
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["status"] in {"queued", "running", "done"}
    assert body["request"]["stages"] == {
        "mark": {"tool": "local", "model": None, "prompt": ""},
        "extract": {"tool": "off", "model": None, "prompt": ""},
        "translate": {"tool": "off", "model": None, "prompt": "", "target_language": None},
    }
    assert body["request"]["model"] is None
    assert body["request"]["file_ids"] == [f1["id"]]
    assert body["request"]["options"] == {"overwrite": "fill", "concurrency": 1}
    done = wait_run(api, body["id"])
    assert done["status"] == "done"
    assert fake.calls == 1


# ---------------------------------------------------------------------------
# 3. mark=local
# ---------------------------------------------------------------------------
def test_mark_local_writes_sources(api: Api, app):
    fake = use_fake_detector(app, FakeDetector())
    project = new_project(api, name="本地打标")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    f2 = upload_file(api, pid, "p02.png")
    before = app.state.db.query_one("SELECT updated_at FROM file WHERE fid = ?", (f1["id"],))

    body = post_run(api, {"project_id": pid, "file_ids": [f1["id"]], "stages": stages(mark="local")})
    run = wait_run(api, body["id"])
    assert run["status"] == "done"
    assert run["current"] is None and run["errors"] == []
    assert run["progress"] == {
        "files_total": 1,
        "files_done": 1,
        "files_failed": 0,
        "sources_added": 2,
        "sources_updated": 0,
        "contents_written": 0,
        "translations_added": 0,
        "translations_updated": 0,
    }
    assert run["stats"]["llm_calls"] == 0 and run["stats"]["tokens_total"] == 0
    assert run["stats"]["failed_calls"] == 0 and run["stats"]["elapsed_ms"] >= 0
    assert fake.calls == 1
    assert sources_of(app, f2["id"]) == [], "没选的页不动"
    rows = sources_of(app, f1["id"])
    assert len(rows) == 2
    first, second = rows
    assert first["box_source"] == "local" and first["machine"] == 1 and first["position_type"] == 1
    assert first["dirty"] == 1 and first["content"] == "" and first["sid"] is None
    assert first["slid"].startswith("s_")
    verts = json.loads(first["vertices_json"])
    assert verts == [0.0417, 0.0556, 0.4167, 0.0556, 0.4167, 0.3889, 0.0417, 0.3889]
    assert first["x"] == pytest.approx((0.0417 + 0.4167) / 2, abs=1e-6)
    assert first["y"] == pytest.approx(0.0556, abs=1e-6)
    assert first["confidence"] == pytest.approx(0.9)
    assert second["confidence"] == pytest.approx(0.8)
    after = app.state.db.query_one("SELECT updated_at, dirty FROM file WHERE fid = ?", (f1["id"],))
    assert after["dirty"] == 1 and after["updated_at"] >= before["updated_at"]
    project_row = app.state.db.query_one("SELECT dirty FROM project WHERE pid = ?", (pid,))
    assert project_row["dirty"] == 1
    # 排名按 y,x（第二个框在下方）
    assert json.loads(second["vertices_json"])[1] > json.loads(first["vertices_json"])[1]


def test_mark_local_skipped_color_page_is_error_and_continues(api: Api, app):
    fake = use_fake_detector(app, FakeDetector(skipped="color_page"))
    project = new_project(api, name="本地打标跳过")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    body = post_run(api, {"project_id": pid, "stages": stages(mark="local")})
    run = wait_run(api, body["id"])
    assert run["status"] == "done"
    assert run["progress"]["files_done"] == 1 and run["progress"]["files_failed"] == 1
    assert run["progress"]["sources_added"] == 0
    assert len(run["errors"]) == 1
    err = run["errors"][0]
    assert err["file_id"] == f1["id"] and err["stage"] == "mark"
    assert "本地框选跳过" in err["message"] and "color_page" in err["message"]
    assert sources_of(app, f1["id"]) == []
    assert fake.calls == 1


def test_mark_local_fill_skips_existing_and_overwrite_replaces_with_translations(api: Api, app):
    fake = use_fake_detector(app, FakeDetector())
    project = new_project(api, name="fill/overwrite 本地")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    run1 = wait_run(api, post_run(api, {"project_id": pid, "stages": stages(mark="local")})["id"])
    assert run1["status"] == "done" and fake.calls == 1
    old = sources_of(app, f1["id"])
    old_slids = [r["slid"] for r in old]
    add_translation(api, old_slids[0], "旧译文")

    # fill：已有框 → 跳过 mark，不调用 detector
    run2 = wait_run(api, post_run(api, {"project_id": pid, "stages": stages(mark="local")})["id"])
    assert run2["status"] == "done" and fake.calls == 1, "fill 已有框应跳过 mark"
    assert run2["progress"]["sources_added"] == 0
    assert [r["slid"] for r in sources_of(app, f1["id"])] == old_slids
    assert [t["content"] for t in translations_of(app, f1["id"])] == ["旧译文"]

    # overwrite：替换框（旧 sources + 旧 translations 清掉）
    run3 = wait_run(
        api,
        post_run(
            api,
            {"project_id": pid, "stages": stages(mark="local"), "options": {"overwrite": "overwrite"}},
        )["id"],
    )
    assert run3["status"] == "done" and fake.calls == 2
    assert run3["progress"]["sources_added"] == 2
    new_rows = sources_of(app, f1["id"])
    assert len(new_rows) == 2
    assert {r["slid"] for r in new_rows}.isdisjoint(old_slids), "overwrite 应删除旧框并新建"
    assert translations_of(app, f1["id"]) == [], "旧框的译文应随旧 source 一并清掉"


# ---------------------------------------------------------------------------
# 4. 全流程（LLM 视觉打标 + LLM 提取 + LLM 翻译）
# ---------------------------------------------------------------------------
def test_full_llm_pipeline_mark_extract_translate(api: Api, app, llm: FakeLLM):
    fake = use_fake_detector(app, FakeDetector())
    profile_id = setup_profile(api)
    project = new_project(api, name="全流程")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")

    body = post_run(
        api,
        {
            "project_id": pid,
            "stages": stages("local", "llm", "llm"),
            "model": model_ref(profile_id, "vision-m"),
            "target_language": "zh-CN",
        },
    )
    assert body["status"] == "queued" or body["status"] == "running"
    assert body["request"] == {
        "file_ids": [f1["id"]],
        # task-140：旧 stages body 自动转 steps；request 同时回显 steps（主）与 stages（旧视图）
        "steps": [
            {"config_id": None, "tags": ["mark"], "tool": "local", "model": None, "prompt": "", "target_language": None},
            {
                "config_id": None,
                "tags": ["ocr"],
                "tool": "llm",
                "model": {"profile_id": profile_id, "model": "vision-m", "reasoning": "off"},
                "prompt": "",
                "target_language": None,
            },
            {
                "config_id": None,
                "tags": ["translate"],
                "tool": "text_llm",
                "model": {"profile_id": profile_id, "model": "vision-m", "reasoning": "off"},
                "prompt": "",
                "target_language": "zh-CN",
            },
        ],
        "stages": {
            "mark": {"tool": "local", "model": None, "prompt": ""},
            "extract": {
                "tool": "llm",
                "model": {"profile_id": profile_id, "model": "vision-m", "reasoning": "off"},
                "prompt": "",
            },
            "translate": {
                "tool": "llm",
                "model": {"profile_id": profile_id, "model": "vision-m", "reasoning": "off"},
                "prompt": "",
                "target_language": "zh-CN",
            },
        },
        "model": {"profile_id": profile_id, "model": "vision-m", "reasoning": "off"},
        "target_language": "zh-CN",
        "options": {"overwrite": "fill", "concurrency": 1},
    }
    assert body["status_url"] == f"/local/v1/automation/runs/{body['id']}"
    run = wait_run(api, body["id"])
    assert run["status"] == "done", run
    assert run["errors"] == [] and run["current"] is None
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

    rows = sources_of(app, f1["id"])
    assert [r["content"] for r in rows] == ["识别0", "识别1"]
    assert [r["position_type"] for r in rows] == [1, 1], "本地框选默认 position=IN"
    assert all(r["box_source"] == "local" and r["machine"] == 1 for r in rows)
    assert [r["confidence"] for r in rows] == [pytest.approx(0.9), pytest.approx(0.8)]
    assert json.loads(rows[0]["vertices_json"]) == pytest.approx(
        [0.0417, 0.0556, 0.4167, 0.0556, 0.4167, 0.3889, 0.0417, 0.3889]
    )
    assert json.loads(rows[1]["vertices_json"]) == pytest.approx(
        [0.5, 0.5556, 0.9167, 0.5556, 0.9167, 0.9444, 0.5, 0.9444]
    )
    trs = translations_of(app, f1["id"])
    assert [t["content"] for t in trs] == ["译文-识别0", "译文-识别1"]
    assert all(t["target_language"] == "zh-CN" and t["dirty"] == 1 for t in trs)
    assert all(t["proofread_content"] == "" and t["selected"] == 0 for t in trs)
    assert all(t["tlid"].startswith("t_") for t in trs)

    # 请求形状：3 次 Ollama /api/chat；mark/extract 带图片（JPEG base64）；translate 不带图片；都带 think/format
    assert fake.calls == 1
    assert [r["kind"] for r in llm.requests] == ["extract", "translate"]
    for req in llm.requests:
        assert req["url"] == LLM_BASE + "/api/chat"
        assert req["body"]["think"] is False and req["body"]["format"] == "json"
        assert req["body"]["stream"] is False
    assert llm.requests[0]["images"] and llm.requests[1]["images"] == []
    raw = base64.b64decode(llm.requests[0]["images"][0])
    assert raw[:2] == b"\xff\xd8", "送视觉模型的应是 JPEG"
    assert "0: bbox=" in llm.requests[0]["user"] and "1: bbox=" in llm.requests[0]["user"]
    assert "目标语言：中文（简体）（zh-CN）" in llm.requests[1]["user"]
    assert "译文" not in llm.requests[1]["user"][:40]  # prompt 里是原文列表
    # Round18：profile 未显式设置 max_tokens（默认 null）→ 首试不发送 num_predict，用模型自带默认
    # （步骤预算 3072/2048 只用于内部回退/重试兜底，不再进入首次请求）
    assert "num_predict" not in llm.requests[0]["body"]["options"]
    assert "num_predict" not in llm.requests[1]["body"]["options"]
    assert "temperature" not in llm.requests[0]["body"]["options"]
    assert "temperature" not in llm.requests[1]["body"]["options"]

    # stats 来自本次 run 的 llm_usage_event
    events = usage_events(app, run["id"])
    assert [(e["kind"], e["ok"], e["page_id"]) for e in events] == [
        ("recognize", 1, f1["id"]),
        ("translate", 1, f1["id"]),
    ]
    assert all(e["profile_id"] == profile_id and e["model"] == "vision-m" for e in events)
    stats = run["stats"]
    assert stats["llm_calls"] == 2 and stats["failed_calls"] == 0
    assert stats["tok_uncached_in"] == sum(e["tok_uncached_in"] for e in events) == 120 + 30 + 120
    assert stats["tok_out"] == sum(e["tok_out"] for e in events) > 0
    assert stats["tokens_total"] == stats["tok_uncached_in"] + stats["tok_out"]
    assert stats["tok_cache_read"] == 0 and stats["tok_reasoning"] == 0
    if stats["elapsed_ms"] > 0:
        assert stats["tokens_per_s"] == round(stats["tokens_total"] * 1000.0 / stats["elapsed_ms"], 1)


def test_mark_llm_writes_boxes_and_content_then_fill_skips(api: Api, app, llm: FakeLLM):
    """旧 stages mark=llm → task-140 steps [mark,ocr]（出框+原文一次写）；随后 fill 全流程：mark+ocr 跳过，只翻译。"""
    profile_id = setup_profile(api)
    project = new_project(api, name="LLM 打标")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    payload = {"project_id": pid, "stages": stages(mark="llm"), "model": model_ref(profile_id)}
    run = wait_run(api, post_run(api, payload)["id"])
    assert run["status"] == "done" and run["errors"] == []
    assert [r["kind"] for r in llm.requests] == ["mark"]
    assert run["progress"]["sources_added"] == 2 and run["progress"]["contents_written"] == 2, (
        "task-140：mark+ocr 一次调用写入的原文也计入 contents_written"
    )
    rows = sources_of(app, f1["id"])
    assert [r["content"] for r in rows] == ["こんにちは", "さようなら"]
    assert [r["position_type"] for r in rows] == [1, 2]
    assert all(r["box_source"] == "llm" and r["machine"] == 1 for r in rows)
    assert all(r["confidence"] == pytest.approx(1.0) for r in rows)
    assert json.loads(rows[0]["vertices_json"]) == pytest.approx([0.1, 0.1, 0.5, 0.1, 0.5, 0.25, 0.1, 0.25])
    assert json.loads(rows[1]["vertices_json"]) == pytest.approx([0.55, 0.6, 0.9, 0.6, 0.9, 0.85, 0.55, 0.85])
    events = usage_events(app, run["id"])
    assert [(e["kind"], e["ok"]) for e in events] == [("detect", 1)]
    assert run["stats"]["tok_uncached_in"] == 150  # 120 + 30（带 1 张图）
    assert run["stats"]["llm_calls"] == 1
    assert llm.requests[0]["images"], "mark=llm 必须带图片"

    # 再跑「全流程」fill：已有框 → 不 mark；原文已非空 → 不 extract；只 translate 一次
    run2 = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages("llm", "llm", "llm"),
                "model": model_ref(profile_id),
                "target_language": "zh-CN",
            },
        )["id"],
    )
    assert run2["status"] == "done" and run2["errors"] == []
    assert [r["kind"] for r in llm.requests] == ["mark", "translate"], "fill 应跳过 mark 与 extract"
    assert run2["progress"]["sources_added"] == 0 and run2["progress"]["contents_written"] == 0
    assert run2["progress"]["translations_added"] == 2
    assert [t["content"] for t in translations_of(app, f1["id"])] == ["译文-こんにちは", "译文-さようなら"]
    assert [e["kind"] for e in usage_events(app, run2["id"])] == ["translate"]
    assert run2["stats"]["llm_calls"] == 1 and run2["stats"]["tok_uncached_in"] == 120


def test_fill_skips_existing_and_overwrite_replaces_llm(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    project = new_project(api, name="fill/overwrite LLM")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    s0 = create_source(api, f1["id"], content="旧原文")
    add_translation(api, s0["id"], "旧译文")
    payload = {
        "project_id": pid,
        "stages": stages("llm", "llm", "llm"),
        "model": model_ref(profile_id),
        "target_language": "zh-CN",
    }

    # fill：已有框 → mark 跳过；原文已满 → extract 跳过；译文已有 → translate 跳过 → 0 次 LLM 调用
    run = wait_run(api, post_run(api, payload)["id"])
    assert run["status"] == "done"
    assert llm.requests == [], "fill 全已有内容不应调用 LLM"
    assert run["stats"]["llm_calls"] == 0 and usage_events(app, run["id"]) == []
    assert run["progress"]["sources_added"] == 0 and run["progress"]["contents_written"] == 0
    assert [r["content"] for r in sources_of(app, f1["id"])] == ["旧原文"]
    assert [t["content"] for t in translations_of(app, f1["id"])] == ["旧译文"]

    # overwrite：mark 替换框（旧 sources + 旧 translations 清掉）→ extract → translate
    run2 = wait_run(api, post_run(api, {**payload, "options": {"overwrite": "overwrite"}})["id"])
    assert run2["status"] == "done"
    # task-140：旧 stages("llm","llm","llm") → steps=[mark+ocr, translate text_llm]（mark llm 已含 ocr → extract 合并忽略）
    assert [r["kind"] for r in llm.requests] == ["mark", "translate"]
    assert run2["progress"]["sources_added"] == 2
    assert run2["progress"]["contents_written"] == 2, "mark+ocr 一次调用写入的原文也计入 contents_written"
    assert run2["progress"]["translations_added"] == 2
    assert run2["progress"]["translations_updated"] == 0
    assert [r["content"] for r in sources_of(app, f1["id"])] == ["こんにちは", "さようなら"]
    assert [t["content"] for t in translations_of(app, f1["id"])] == ["译文-こんにちは", "译文-さようなら"]
    assert run2["stats"]["llm_calls"] == 2


def test_partial_fill_only_touches_missing_parts(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    project = new_project(api, name="部分 fill")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    s0 = create_source(api, f1["id"], content="已有原文")
    add_translation(api, s0["id"], "已有译文")
    s1 = create_source(api, f1["id"], content="")
    payload = {
        "project_id": pid,
        # task-140：用 mark=local + extract=llm（= 分步 [mark local] + [ocr]）保留「fill 只补空」语义；
        # 全 llm 会合成 [mark+ocr]（fill 下已有框 → 整步跳过，不再单独补 ocr）
        "stages": stages("local", "llm", "llm"),
        "model": model_ref(profile_id),
        "target_language": "zh-CN",
    }
    run = wait_run(api, post_run(api, payload)["id"])
    assert run["status"] == "done" and run["errors"] == []
    assert [r["kind"] for r in llm.requests] == ["extract", "translate"], "mark 应跳过（已有框）"
    # extract 只送空原文的那个框（编号 0），且只有一个框
    assert llm.requests[0]["user"].count("bbox=") == 1
    assert "0: bbox=" in llm.requests[0]["user"]
    # translate 只翻缺译文的第二框（提取后的新原文）
    assert "0: 识别0" in llm.requests[1]["user"]
    assert "已有原文" not in llm.requests[1]["user"]
    rows = sources_of(app, f1["id"])
    assert [r["content"] for r in rows] == ["已有原文", "识别0"]
    trs = translations_of(app, f1["id"])
    assert [t["content"] for t in trs] == ["已有译文", "译文-识别0"]
    assert run["progress"]["sources_added"] == 0
    assert run["progress"]["sources_updated"] == 1 and run["progress"]["contents_written"] == 1
    assert run["progress"]["translations_added"] == 1 and run["progress"]["translations_updated"] == 0
    assert run["stats"]["llm_calls"] == 2
    assert [e["kind"] for e in usage_events(app, run["id"])] == ["recognize", "translate"]


# ---------------------------------------------------------------------------
# 5. translate-only：fill / overwrite / proofread 保留 / target id
# ---------------------------------------------------------------------------
def test_translate_only_fill_overwrite_and_proofread(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    project = new_project(api, name="仅翻译")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    s0 = create_source(api, f1["id"], content="原文A")
    s1 = create_source(api, f1["id"], content="原文B")
    tr0 = add_translation(api, s0["id"], "旧译")
    proof = api.put(f"/translations/{tr0['id']}", json={"proofread_content": "校对稿"})
    assert proof.status_code == 200, proof.text
    target_id = api.get(f"/projects/{pid}/targets").json()[0]["id"]
    assert target_id.startswith("t_")
    payload = {
        "project_id": pid,
        "stages": stages(translate="llm"),
        "model": model_ref(profile_id, "text-m"),
        "target_language": target_id,
    }

    # fill：s0 已有译文跳过；s1 无译文 → 1 次翻译调用
    run = wait_run(api, post_run(api, payload)["id"])
    assert run["status"] == "done" and run["errors"] == []
    assert run["request"]["target_language"] == "zh-CN", "target id 应归一化成语言 code"
    assert [r["kind"] for r in llm.requests] == ["translate"]
    assert llm.requests[0]["images"] == []
    assert "原文B" in llm.requests[0]["user"] and "原文A" not in llm.requests[0]["user"]
    assert "0: 原文B" in llm.requests[0]["user"]
    assert run["progress"]["translations_added"] == 1 and run["progress"]["translations_updated"] == 0
    trs = {t["slid"]: t for t in translations_of(app, f1["id"])}
    assert trs[s0["id"]]["content"] == "旧译" and trs[s0["id"]]["proofread_content"] == "校对稿"
    assert trs[s1["id"]]["content"] == "译文-原文B"

    # overwrite：两条都重写 content；proofread 保留；原文更长的 s0 也重翻
    run2 = wait_run(api, post_run(api, {**payload, "options": {"overwrite": "overwrite"}})["id"])
    assert run2["status"] == "done" and run2["errors"] == []
    assert [r["kind"] for r in llm.requests] == ["translate", "translate"]
    assert "0: 原文A" in llm.requests[1]["user"] and "1: 原文B" in llm.requests[1]["user"]
    assert run2["progress"]["translations_added"] == 0 and run2["progress"]["translations_updated"] == 1
    # s1 的译文与上次相同 → 没变不写、不计数；s0 的 content 变了 → updated=1
    trs = {t["slid"]: t for t in translations_of(app, f1["id"])}
    assert trs[s0["id"]]["content"] == "译文-原文A"
    assert trs[s0["id"]]["proofread_content"] == "校对稿", "overwrite 只覆盖 content，保留校对稿"
    assert trs[s1["id"]]["content"] == "译文-原文B"
    assert run2["stats"]["llm_calls"] == 1
    kinds = [e["kind"] for e in usage_events(app, run2["id"])]
    assert kinds == ["translate"]


def test_reasoning_only_json_recovers_translation_and_records_warning(api: Api, app, llm: FakeLLM):
    """task-55：正文为空、译文 JSON 全在 reasoning/thinking → 安全恢复、写译文、记 run warning。"""
    profile_id = setup_profile(api)
    project = new_project(api, name="reasoning 恢复翻译")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    create_source(api, f1["id"], content="原文A")
    create_source(api, f1["id"], content="原文B")
    recovered = {"translations": [{"i": 0, "text": "译文-原文A"}, {"i": 1, "text": "译文-原文B"}]}
    llm.overrides = {"translate": "reasoning_json:" + json.dumps(recovered, ensure_ascii=False)}
    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages(translate="llm"),
                "model": model_ref(profile_id, "text-m"),
                "target_language": "zh-CN",
            },
        )["id"],
    )
    assert run["status"] == "done" and run["errors"] == [], run
    assert run["progress"]["files_failed"] == 0
    assert run["progress"]["translations_added"] == 2
    trs = translations_of(app, f1["id"])
    assert sorted(t["content"] for t in trs) == ["译文-原文A", "译文-原文B"]
    # 非致命：warning 保留 raw 预览与来源，供排查（不是 errors）
    warnings = run["warnings"]
    assert len(warnings) == 1
    warning = warnings[0]
    assert warning["code"] == "LLM_JSON_RECOVERED_FROM_REASONING"
    assert warning["file_id"] == f1["id"] and warning["stage"] == "translate"
    assert warning["recovered_from"] == "reasoning"
    assert "译文-原文A" in warning["reasoning_preview"]
    assert "正文为空" in warning["message"]
    # 请求仍带 Ollama 的 JSON 约束（format=json）
    assert llm.requests[0]["body"]["format"] == "json"


# ---------------------------------------------------------------------------
# 6. 失败继续下一页 / 失败调用进 usage
# ---------------------------------------------------------------------------
def test_parse_failure_records_error_and_continues_next_page(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    project = new_project(api, name="解析失败继续")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    f2 = upload_file(api, pid, "p02.png")
    llm.behaviors = ["garbage"]
    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages(mark="llm"),
                "model": model_ref(profile_id),
            },
        )["id"],
    )
    assert run["status"] == "done", "单页失败不拖垮整批（任务本身 done）"
    assert run["progress"]["files_total"] == 2 and run["progress"]["files_done"] == 2
    assert run["progress"]["files_failed"] == 1 and run["progress"]["sources_added"] == 2
    assert len(run["errors"]) == 1
    err = run["errors"][0]
    assert err["file_id"] == f1["id"] and err["stage"] == "mark+ocr", "task-140：旧 mark=llm 步骤签名为 mark+ocr"
    assert "无法解析为 JSON" in err["message"]
    assert sources_of(app, f1["id"]) == []
    assert len(sources_of(app, f2["id"])) == 2
    assert run["stats"]["llm_calls"] == 2 and run["stats"]["failed_calls"] == 0
    assert [e["ok"] for e in usage_events(app, run["id"])] == [1, 1]
    assert [e["page_id"] for e in usage_events(app, run["id"])] == [f1["id"], f2["id"]]


def test_http_500_counts_failed_call_and_continues(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    project = new_project(api, name="HTTP 500")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    f2 = upload_file(api, pid, "p02.png")
    llm.behaviors = ["http500"]
    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages(mark="llm"),
                "model": model_ref(profile_id),
            },
        )["id"],
    )
    assert run["status"] == "done"
    assert run["progress"]["files_done"] == 2 and run["progress"]["files_failed"] == 1
    assert run["errors"][0]["file_id"] == f1["id"]
    assert "LLM_UPSTREAM_ERROR" in run["errors"][0]["message"] and "HTTP 500" in run["errors"][0]["message"]
    events = usage_events(app, run["id"])
    assert [(e["kind"], e["ok"], e["page_id"]) for e in events] == [
        ("detect", 0, f1["id"]),
        ("detect", 1, f2["id"]),
    ]
    assert events[0]["error_code"] == "LLM_UPSTREAM_ERROR"
    stats = run["stats"]
    assert stats["llm_calls"] == 2 and stats["failed_calls"] == 1
    assert stats["tokens_total"] == sum(e["tok_total"] for e in events)  # 失败调用 0 token
    assert len(sources_of(app, f2["id"])) == 2


def test_extract_failure_marks_page_failed_and_keeps_mark_sources(api: Api, app, llm: FakeLLM):
    fake = use_fake_detector(app, FakeDetector())
    profile_id = setup_profile(api)
    project = new_project(api, name="extract 失败")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    llm.overrides = {"extract": "garbage"}  # mark=local 出空原文框 → extract 返回非 JSON
    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages(mark="local", extract="llm"),
                "model": model_ref(profile_id),
            },
        )["id"],
    )
    assert run["status"] == "done"
    assert run["progress"]["files_failed"] == 1
    assert run["progress"]["sources_added"] == 2 and run["progress"]["contents_written"] == 0
    assert run["progress"]["sources_updated"] == 0
    assert len(run["errors"]) == 1 and run["errors"][0]["stage"] == "ocr", "task-140：extract → tag 签名 ocr"
    assert "无法解析为 JSON" in run["errors"][0]["message"]
    rows = sources_of(app, f1["id"])
    assert len(rows) == 2 and all(r["content"] == "" and r["box_source"] == "local" for r in rows)
    assert fake.calls == 1
    assert [r["kind"] for r in llm.requests] == ["extract"]


# ---------------------------------------------------------------------------
# 7. 取消
# ---------------------------------------------------------------------------
def test_cancel_queued_run_is_immediate(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    project = new_project(api, name="取消 queued")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    llm.behaviors = ["sleep:0.8"]
    payload = {
        "project_id": pid,
        "stages": stages(mark="llm"),
        "model": model_ref(profile_id),
    }
    first = post_run(api, payload)
    time.sleep(0.15)  # 让第一个 run 进入 running（占住唯一工作线程）
    second = post_run(api, payload)
    assert second["status"] == "queued"
    cancelled = api.post(f"/automation/runs/{second['id']}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["finished_at"] is not None
    done = wait_run(api, first["id"])
    assert done["status"] == "done" and len(sources_of(app, f1["id"])) == 2
    # 排队的 run 被取消后：不会再被 worker 执行
    after = wait_run(api, second["id"])
    assert after["status"] == "cancelled"
    assert usage_events(app, second["id"]) == []
    assert len(llm.requests) == 1, "被取消的排队 run 不应发 LLM 请求"


def test_cancel_running_stops_after_inflight_call(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    project = new_project(api, name="取消 running")
    pid = project["id"]
    f1 = upload_file(api, pid, "p01.png")
    llm.behaviors = ["sleep:0.6"]
    payload = {
        "project_id": pid,
        "stages": stages(mark="llm"),
        "model": model_ref(profile_id),
    }
    body = post_run(api, payload)
    # 等它进入 running
    deadline = time.time() + 3
    while time.time() < deadline:
        cur = api.get(f"/automation/runs/{body['id']}").json()
        if cur["status"] == "running":
            break
        time.sleep(0.02)
    else:
        raise AssertionError("run 未进入 running")
    cancel_res = api.post(f"/automation/runs/{body['id']}/cancel")
    assert cancel_res.status_code == 200
    assert cancel_res.json()["status"] == "running", "取消要等 in-flight LLM 请求返回"
    run = wait_run(api, body["id"])
    assert run["status"] == "cancelled", run
    assert run["current"] is None
    assert run["errors"] == [], "取消不应记成错误"
    assert run["progress"]["files_done"] == 0 and run["progress"]["files_failed"] == 0
    assert sources_of(app, f1["id"]) == [], "取消后 in-flight 的结果不再写库"
    events = usage_events(app, run["id"])
    assert len(events) == 1 and events[0]["ok"] == 1, "in-flight 调用照常记 usage"
    assert run["stats"]["llm_calls"] == 1
    # 已结束的 run 再取消：200 且状态不变
    again = api.post(f"/automation/runs/{body['id']}/cancel")
    assert again.status_code == 200 and again.json()["status"] == "cancelled"
    assert api.post("/automation/runs/ar_nope/cancel").status_code == 404


# ---------------------------------------------------------------------------
# 8. 列表 / 查询
# ---------------------------------------------------------------------------
def test_runs_list_filter_limit_and_404(api: Api, app):
    profile_id = setup_profile(api)
    p1 = new_project(api, name="列表 A")
    p2 = new_project(api, name="列表 B")
    for index, project in enumerate((p1, p1, p2)):
        f = upload_file(api, project["id"], f"p{index}.png")
        run = wait_run(
            api,
            post_run(
                api,
                {
                    "project_id": project["id"],
                    "stages": stages(mark="local"),
                },
            )["id"],
        )
        assert run["status"] == "done"
    listing = api.get("/automation/runs", params={"project_id": p1["id"]})
    assert listing.status_code == 200
    body = listing.json()
    assert body["total"] == 2 and len(body["items"]) == 2
    assert all(item["project_id"] == p1["id"] for item in body["items"])
    assert [item["created_at"] for item in body["items"]] == sorted(
        [item["created_at"] for item in body["items"]], reverse=True
    )
    limited = api.get("/automation/runs", params={"project_id": p1["id"], "limit": 1}).json()
    assert limited["total"] == 1 and limited["items"][0]["id"] == body["items"][0]["id"]
    all_runs = api.get("/automation/runs").json()
    assert all_runs["total"] == 3
    assert api.get("/automation/runs/ar_nope").status_code == 404
    assert api.get("/automation/runs", params={"limit": 0}).status_code == 422
    # 选项接口对现有项目可用（未创建任何项目外的 profile 时，也至少不应 500）
    opts = api.get("/automation/options", params={"project_id": p1["id"]})
    assert opts.status_code == 200 and len(opts.json()["models"]) == 2


# ---------------------------------------------------------------------------
# 9. 视觉输入 payload builder（Ollama / OpenAI 兼容 / Anthropic / 老路径）
# ---------------------------------------------------------------------------
def _chat_request(**extra) -> LlmChatRequest:
    messages = [
        ChatMessage(role="system", content="sys"),
        ChatMessage(role="user", content="看图"),
    ]
    return LlmChatRequest(messages=messages, **extra)


def test_llm_chat_request_defaults_unchanged():
    req = LlmChatRequest(prompt="你好")
    assert req.images is None and req.usage_kind is None and req.run_id is None and req.page_id is None
    req2 = _chat_request()
    assert req2.images is None
    with pytest.raises(ValueError):
        LlmChatRequest(messages=[ChatMessage(role="user", content="x")], images=[""])


def test_vision_payload_ollama_and_openai_and_anthropic():
    req = _chat_request(images=[DATA_URL_PNG])
    # --- Ollama 原生：最后一条 user 消息挂 images（裸 base64，不带 data: 前缀）；system 不挂
    payload, endpoint = build_profile_payload(
        get_provider("ollama"), model="vision-m", request=req, params={}
    )
    assert endpoint == "/api/chat"
    msgs = payload["messages"]
    assert "images" not in msgs[0]
    assert msgs[1]["images"] == [B64_PNG]
    assert msgs[1]["content"] == "看图"
    assert payload["think"] is False
    # 无 images → 消息里没有 images 键（旧行为完全一致）
    plain = _chat_request()
    payload_plain, _ = build_profile_payload(
        get_provider("ollama"), model="vision-m", request=plain, params={}
    )
    assert all("images" not in m for m in payload_plain["messages"])
    # --- OpenAI 兼容：最后一条 user 的 content 变 content parts（text + image_url）
    payload_o, endpoint_o = build_profile_payload(
        get_provider("openai-compatible"), model="vision-m", request=req, params={}
    )
    assert endpoint_o == "/chat/completions"
    parts = payload_o["messages"][1]["content"]
    assert parts[0] == {"type": "text", "text": "看图"}
    assert parts[1] == {"type": "image_url", "image_url": {"url": DATA_URL_PNG}}
    payload_plain_o, _ = build_profile_payload(
        get_provider("openai-compatible"), model="vision-m", request=plain, params={}
    )
    assert payload_plain_o["messages"][1]["content"] == "看图", "纯文本请求 content 仍是字符串"
    # --- Anthropic：text block + image block（source.type=base64）
    payload_a, endpoint_a = build_profile_payload(
        get_provider("anthropic"), model="claude-test", request=req, params={}
    )
    assert endpoint_a == "/v1/messages"
    blocks = payload_a["messages"][0]["content"]
    assert blocks[0] == {"type": "text", "text": "看图"}
    assert blocks[1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": B64_PNG},
    }
    assert payload_a["system"] == "sys"


def test_vision_payload_legacy_and_bare_base64():
    req = _chat_request(images=[B64_PNG])  # 裸 base64
    payload, endpoint = build_ollama_payload(req, model="m", temperature=0.2)
    assert endpoint == "/api/chat"
    assert payload["messages"][1]["images"] == [B64_PNG]
    # prompt 模式（无 messages）：images 放顶层 payload["images"]
    prompt_req = LlmChatRequest(prompt="看图", images=[DATA_URL_PNG])
    p2, ep2 = build_ollama_payload(prompt_req, model="m", temperature=0.2)
    assert ep2 == "/api/generate" and p2["images"] == [B64_PNG]
    # 老 OpenAI 兼容 payload：content parts；裸 base64 自动补 data URL 前缀（默认 jpeg）
    payload_o, _ = build_openai_payload(req, model="m", temperature=0.2)
    parts = payload_o["messages"][1]["content"]
    assert parts[1] == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}
    # 纯文本老路径零变化
    plain_o, _ = build_openai_payload(LlmChatRequest(prompt="hi"), model="m", temperature=0.2)
    assert plain_o["messages"] == [{"role": "user", "content": "hi"}]
    assert "images" not in plain_o


# ---------------------------------------------------------------------------
# task-266：每步统计 step_stats（页数 / 框数 / 耗时）—— 自动条结束报告用
# ---------------------------------------------------------------------------
def test_step_stats_mark_local_pages_boxes_elapsed(api: Api, app):
    fake = use_fake_detector(app, FakeDetector())
    project = new_project(api, name="step_stats 框选")
    pid = project["id"]
    upload_file(api, pid, "p01.png")
    upload_file(api, pid, "p02.png")
    run = wait_run(api, post_run(api, {"project_id": pid, "stages": stages(mark="local")})["id"])
    assert run["status"] == "done"
    stats = run["step_stats"]
    assert len(stats) == 1
    s = stats[0]
    assert s["index"] == 0 and s["signature"] == "mark"
    assert s["tags"] == ["mark"] and s["tool"] == "local"
    assert s["pages"] == 2 and s["pages_failed"] == 0
    assert s["boxes"] == run["progress"]["sources_added"] == 4
    assert isinstance(s["elapsed_ms"], int) and s["elapsed_ms"] >= 0
    assert isinstance(s["started_at"], int) and isinstance(s["finished_at"], int)
    assert s["started_at"] <= s["finished_at"]


def test_step_stats_multi_step_llm_pipeline(api: Api, app, llm: FakeLLM):
    use_fake_detector(app, FakeDetector())
    profile_id = setup_profile(api)
    project = new_project(api, name="step_stats 全流程")
    pid = project["id"]
    upload_file(api, pid, "p01.png")
    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages("local", "llm", "llm"),
                "model": model_ref(profile_id, "vision-m"),
                "target_language": "zh-CN",
            },
        )["id"],
    )
    assert run["status"] == "done"
    stats = run["step_stats"]
    assert [s["signature"] for s in stats] == ["mark", "ocr", "translate"]
    assert [s["tags"] for s in stats] == [["mark"], ["ocr"], ["translate"]]
    assert [s["tool"] for s in stats] == ["local", "llm", "text_llm"]
    assert [s["pages"] for s in stats] == [1, 1, 1]
    assert [s["pages_failed"] for s in stats] == [0, 0, 0]
    assert [s["boxes"] for s in stats] == [2, 2, 2]
    assert [s["boxes"] for s in stats] == [
        run["progress"]["sources_added"],
        run["progress"]["contents_written"],
        run["progress"]["translations_added"] + run["progress"]["translations_updated"],
    ]
    assert all(s["elapsed_ms"] >= 0 for s in stats)
    assert all(s["started_at"] is not None and s["finished_at"] is not None for s in stats)
    assert stats[0]["started_at"] <= stats[1]["started_at"] <= stats[2]["started_at"]


def test_step_stats_fill_skip_reports_zero_boxes(api: Api, app):
    use_fake_detector(app, FakeDetector())
    project = new_project(api, name="step_stats 跳过")
    pid = project["id"]
    upload_file(api, pid, "p01.png")
    run1 = wait_run(api, post_run(api, {"project_id": pid, "stages": stages(mark="local")})["id"])
    assert run1["step_stats"][0]["boxes"] == 2
    # fill：已有框 → 整步跳过 → 页数仍 1（处理过该页），框数 0（实际没新建）
    run2 = wait_run(api, post_run(api, {"project_id": pid, "stages": stages(mark="local")})["id"])
    s2 = run2["step_stats"][0]
    assert s2["pages"] == 1 and s2["boxes"] == 0 and s2["pages_failed"] == 0


def test_step_stats_failure_marks_pages_failed(api: Api, app):
    use_fake_detector(app, FakeDetector(skipped="color_page"))
    project = new_project(api, name="step_stats 失败")
    pid = project["id"]
    upload_file(api, pid, "p01.png")
    run = wait_run(api, post_run(api, {"project_id": pid, "stages": stages(mark="local")})["id"])
    s = run["step_stats"][0]
    assert s["pages"] == 1 and s["pages_failed"] == 1 and s["boxes"] == 0
    assert run["progress"]["files_failed"] == 1


# ---------------------------------------------------------------------------
# task-270：多模态翻译「同时检查框选/识别问题」（translate_check）
# ---------------------------------------------------------------------------
def _vision_check_project(api: Api):
    profile_id = setup_profile(api)
    project = new_project(api, name="多模态检查")
    pid = project["id"]
    fid = upload_file(api, pid, "p01.png")["id"]
    return profile_id, pid, fid


def test_translate_vision_check_edit_content_and_translation(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_check_project(api)
    s0 = create_source(api, fid, content="フロント")  # 缺译文 → fill 的待译框
    s1 = create_source(api, fid, content="おはよう")
    s2 = create_source(api, fid, content="さようなら")
    add_translation(api, s1["id"], "早上好")
    add_translation(api, s2["id"], "再见")
    mark_sources_llm(app, s0["id"], s1["id"], s2["id"])  # task-311：非人工框才可被检查修正
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"前线"},{"i":1,"text":"早上好"},{"i":2,"text":"再见"}],'
        '"corrections":[{"op":"edit_content","i":0,"text":"プロント"}]}'
    ]
    body = post_run(
        api,
        {
            "project_id": pid,
            "stages": stages(translate="vision_llm"),
            "model": model_ref(profile_id, "vision-m"),
            "target_language": "zh-CN",
            "options": {"translate_check": True},
        },
    )
    assert body["request"]["options"]["translate_check"] is True
    assert body["request"]["options"]["overwrite"] == "fill"
    run = wait_run(api, body["id"])
    assert run["status"] == "done", run
    # 检查模式：图片 + 全部框 + 当前原文/已有译文 都发给模型（旧行为只发 bbox）
    req = llm.requests[-1]
    assert 'text="フロント"' in req["user"] and 'translation="早上好"' in req["user"]
    assert "附加检查模式" in req["system"] and "corrections" in req["system"]
    assert req["images"], "检查模式仍必须带页面图片"
    # edit_content 就地改原文（slid 保留）；fill 只给缺译文的 s0 写译文，不覆盖已有译文
    rows = sources_of(app, fid)
    assert [(r["slid"], r["content"]) for r in rows] == [
        (s0["id"], "プロント"),
        (s1["id"], "おはよう"),
        (s2["id"], "さようなら"),
    ]
    trs = {t["slid"]: t["content"] for t in translations_of(app, fid)}
    assert trs[s0["id"]] == "前线"
    assert trs[s1["id"]] == "早上好" and trs[s2["id"]] == "再见"
    cs = run["check_stats"]
    assert cs["enabled"] == 1 and cs["applied"] == 1 and cs["edit"] == 1
    assert cs["split"] == 0 and cs["merge"] == 0 and cs["delete"] == 0 and cs["add"] == 0
    # 检查模式送全部 3 框（不是只送 1 个待译框）
    assert run["step_stats"][0]["boxes"] == 3


def test_translate_vision_check_split_and_merge(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_check_project(api)
    s0 = create_source(api, fid, content="旁白 拟声词")
    s1 = create_source(
        api, fid, content="AAAAAAAA",
        vertices=[0.1, 0.1, 0.3, 0.1, 0.3, 0.3, 0.1, 0.3],
    )
    s2 = create_source(
        api, fid, content="BBBBBBBB",
        vertices=[0.5, 0.5, 0.9, 0.5, 0.9, 0.8, 0.5, 0.8],
    )
    add_translation(api, s1["id"], "旧译A")
    add_translation(api, s2["id"], "旧译B")
    mark_sources_llm(app, s0["id"], s1["id"], s2["id"])  # task-311：非人工框才可被结构修正
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"旁白译"},{"i":1,"text":"A译"},{"i":2,"text":"B译"}],'
        '"corrections":['
        '{"op":"split","i":0,"boxes":['
        '{"bbox":[0.1,0.1,0.5,0.2],"text":"旁白","translation":"旁白译"},'
        '{"bbox":[0.1,0.3,0.5,0.4],"text":"拟声词","translation":"拟声译"}]},'
        '{"op":"merge","indices":[1,2],"text":"AB","translation":"AB译"}'
        "]}"
    ]
    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages(translate="vision_llm"),
                "model": model_ref(profile_id, "vision-m"),
                "target_language": "zh-CN",
                "options": {"translate_check": True},
            },
        )["id"],
    )
    assert run["status"] == "done", run
    rows = sources_of(app, fid)
    assert [r["content"] for r in rows] == ["旁白", "拟声词", "AB"]
    assert [r["rank"] for r in rows] == [0, 1, 2]
    # 整页重建 → 新 slid；译文按拆/并自带 + 原框保留
    assert {r["slid"] for r in rows}.isdisjoint({s0["id"], s1["id"], s2["id"]})
    trs = {r["content"]: r for r in rows}
    by_slid = {t["slid"]: t["content"] for t in translations_of(app, fid)}
    assert by_slid[trs["旁白"]["slid"]] == "旁白译"
    assert by_slid[trs["拟声词"]["slid"]] == "拟声译"
    assert by_slid[trs["AB"]["slid"]] == "AB译"
    cs = run["check_stats"]
    assert cs["applied"] == 2 and cs["split"] == 1 and cs["merge"] == 1
    assert cs["edit"] == 0 and cs["invalid"] == 0
    # merge 未给 bbox → 自动取并集（s1/s2 默认框的并集）
    merged_v = json.loads(trs["AB"]["vertices_json"])
    assert merged_v == pytest.approx([0.1, 0.1, 0.9, 0.1, 0.9, 0.8, 0.1, 0.8])
    assert run["step_stats"][0]["boxes"] == 3


def test_translate_vision_check_invalid_corrections_are_ignored(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_check_project(api)
    s0 = create_source(api, fid, content="原文")
    mark_sources_llm(app, s0["id"])  # task-311：非人工页才按 invalid 计数（人工页结构 op → skipped_protected）
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译文"}],"corrections":['
        '{"op":"edit_content","i":99,"text":"越界"},'
        '{"op":"split","i":0,"boxes":[{"bbox":[2,2,3,3],"text":"坏框"}]},'
        '{"op":"nope","i":0}]}'
    ]
    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages(translate="vision_llm"),
                "model": model_ref(profile_id, "vision-m"),
                "target_language": "zh-CN",
                "options": {"translate_check": True},
            },
        )["id"],
    )
    assert run["status"] == "done", run
    assert run["errors"] == []
    assert [r["content"] for r in sources_of(app, fid)] == ["原文"]
    assert [t["content"] for t in translations_of(app, fid)] == ["译文"]
    cs = run["check_stats"]
    assert cs["applied"] == 0 and cs["invalid"] == 3
    assert run["progress"]["files_failed"] == 0


def test_translate_vision_without_check_keeps_old_behavior(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_check_project(api)
    s0 = create_source(api, fid, content="原文A")
    create_source(api, fid, content="原文B")
    # 即使模型给了 corrections，未开 translate_check 也不应用（=旧行为）
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A"},{"i":1,"text":"译B"}],'
        '"corrections":[{"op":"edit_content","i":0,"text":"改掉"}]}'
    ]
    body = post_run(
        api,
        {
            "project_id": pid,
            "stages": stages(translate="vision_llm"),
            "model": model_ref(profile_id, "vision-m"),
            "target_language": "zh-CN",
        },
    )
    assert "translate_check" not in body["request"]["options"]
    run = wait_run(api, body["id"])
    assert run["status"] == "done", run
    req = llm.requests[-1]
    assert "附加检查模式" not in req["system"]
    # task-65：all-off 仍不要求 corrections/order，但每框带 text 锚点（不再只有 bbox）。
    assert 'text="原文A"' in req["user"] and 'text="原文B"' in req["user"]
    assert "translation=" not in req["user"] and "position=" not in req["user"]
    assert [r["content"] for r in sources_of(app, fid)] == ["原文A", "原文B"]
    assert [t["content"] for t in translations_of(app, fid)] == ["译A", "译B"]
    assert run["check_stats"]["enabled"] == 0 and run["check_stats"]["applied"] == 0
    # 旧行为：只把待译框（work=2）发给模型；step_stats.boxes=2
    assert run["step_stats"][0]["boxes"] == 2


# ---------------------------------------------------------------------------
# task-271：多模态翻译「整理框的顺序」（reorder_boxes → order → 重排 source.rank）
# ---------------------------------------------------------------------------
def test_translate_vision_reorder_only_ranks_and_slids(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_check_project(api)
    s0 = create_source(api, fid, content="A")
    s1 = create_source(api, fid, content="B")
    s2 = create_source(api, fid, content="C")
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A"},{"i":1,"text":"译B"},{"i":2,"text":"译C"}],'
        '"order":[2,0,1]}'
    ]
    body = post_run(
        api,
        {
            "project_id": pid,
            "stages": stages(translate="vision_llm"),
            "model": model_ref(profile_id, "vision-m"),
            "target_language": "zh-CN",
            # 只开「整理框的顺序」，不开检查（结构化模式但无 corrections）
            "options": {"reorder_boxes": True},
        },
    )
    assert body["request"]["options"].get("reorder_boxes") is True
    assert "translate_check" not in body["request"]["options"]
    run = wait_run(api, body["id"])
    assert run["status"] == "done", run
    req = llm.requests[-1]
    assert "整理框的顺序" in req["system"] and "附加检查模式" not in req["system"]
    assert "按阅读顺序" in req["user"] and "order" in req["user"]
    assert "corrections" not in req["user"]
    # 重排 source.rank；slid 与译文关联不变
    rows = sources_of(app, fid)
    assert [r["slid"] for r in rows] == [s2["id"], s0["id"], s1["id"]]
    assert [r["rank"] for r in rows] == [0, 1, 2]
    assert [r["content"] for r in rows] == ["C", "A", "B"]
    trs = {t["slid"]: t["content"] for t in translations_of(app, fid)}
    assert trs == {s0["id"]: "译A", s1["id"]: "译B", s2["id"]: "译C"}
    cs = run["check_stats"]
    assert cs["order_applied"] == 3 and cs["order_skipped"] == 0 and cs["order_invalid"] == 0
    assert cs["enabled"] == 0 and cs["applied"] == 0
    assert run["step_stats"][0]["boxes"] == 3


def test_translate_vision_reorder_fill_keeps_existing_translation(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_check_project(api)
    s0 = create_source(api, fid, content="A")
    add_translation(api, s0["id"], "旧译A")
    s1 = create_source(api, fid, content="B")
    s2 = create_source(api, fid, content="C")
    # fill：work = s1,s2；但检查/排序模式发整页 3 框 → order 覆盖整页（含已译的 s0）
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A"},{"i":1,"text":"译B"},{"i":2,"text":"译C"}],'
        '"order":[2,1,0]}'
    ]
    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages(translate="vision_llm"),
                "model": model_ref(profile_id, "vision-m"),
                "target_language": "zh-CN",
                "options": {"reorder_boxes": True},
            },
        )["id"],
    )
    assert run["status"] == "done", run
    assert [r["slid"] for r in sources_of(app, fid)] == [s2["id"], s1["id"], s0["id"]]
    trs = {t["slid"]: t["content"] for t in translations_of(app, fid)}
    assert trs[s0["id"]] == "旧译A"  # fill：已有译文不被覆盖
    assert trs[s1["id"]] == "译B" and trs[s2["id"]] == "译C"
    assert run["check_stats"]["order_applied"] == 3


def test_translate_vision_reorder_invalid_or_missing_is_skipped(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_check_project(api)
    s0 = create_source(api, fid, content="A")
    s1 = create_source(api, fid, content="B")
    s2 = create_source(api, fid, content="C")
    base = {
        "project_id": pid,
        "stages": stages(translate="vision_llm"),
        "model": model_ref(profile_id, "vision-m"),
        "target_language": "zh-CN",
        "options": {"reorder_boxes": True},
    }
    # 第 1 次：重复下标（[0,0,1]）→ 非法 → 不改顺序，记 skipped/invalid
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A"},{"i":1,"text":"译B"},{"i":2,"text":"译C"}],'
        '"order":[0,0,1]}'
    ]
    run1 = wait_run(api, post_run(api, base)["id"])
    assert run1["status"] == "done", run1
    assert [r["slid"] for r in sources_of(app, fid)] == [s0["id"], s1["id"], s2["id"]]
    cs1 = run1["check_stats"]
    assert cs1["order_applied"] == 0 and cs1["order_skipped"] == 1 and cs1["order_invalid"] == 1
    assert {t["slid"]: t["content"] for t in translations_of(app, fid)}[s0["id"]] == "译A"
    # 第 2 次（overwrite）：模型完全没给 order → 也是 skipped/invalid；顺序不变
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A2"},{"i":1,"text":"译B2"},{"i":2,"text":"译C2"}]}'
    ]
    body2 = post_run(api, {**base, "options": {"reorder_boxes": True, "overwrite": "overwrite"}})
    run2 = wait_run(api, body2["id"])
    assert run2["status"] == "done", run2
    assert [r["slid"] for r in sources_of(app, fid)] == [s0["id"], s1["id"], s2["id"]]
    cs2 = run2["check_stats"]
    assert cs2["order_applied"] == 0 and cs2["order_skipped"] == 1 and cs2["order_invalid"] == 1
    # 第 3 次：越界下标 → 非法
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A3"},{"i":1,"text":"译B3"},{"i":2,"text":"译C3"}],'
        '"order":[0,1,9]}'
    ]
    run3 = wait_run(api, post_run(api, {**base, "options": {"reorder_boxes": True, "overwrite": "overwrite"}})["id"])
    assert run3["status"] == "done", run3
    assert [r["slid"] for r in sources_of(app, fid)] == [s0["id"], s1["id"], s2["id"]]
    assert run3["check_stats"]["order_invalid"] == 1 and run3["check_stats"]["order_applied"] == 0
    # 把「order 开关关掉」→ 不发送、不重排（旧行为）
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A4"},{"i":1,"text":"译B4"},{"i":2,"text":"译C4"}],'
        '"order":[2,0,1]}'
    ]
    body4 = post_run(
        api,
        {
            "project_id": pid,
            "stages": stages(translate="vision_llm"),
            "model": model_ref(profile_id, "vision-m"),
            "target_language": "zh-CN",
            "options": {"overwrite": "overwrite"},
        },
    )
    assert "reorder_boxes" not in body4["request"]["options"]
    run4 = wait_run(api, body4["id"])
    assert run4["status"] == "done", run4
    assert [r["slid"] for r in sources_of(app, fid)] == [s0["id"], s1["id"], s2["id"]]
    assert run4["check_stats"]["order_applied"] == 0


def test_translate_vision_reorder_uses_post_correction_index_space(api: Api, app, llm: FakeLLM):
    """check + reorder 同开：order 的下标相对「应用 corrections 之后的最终框集合」。"""
    profile_id, pid, fid = _vision_check_project(api)
    s0 = create_source(api, fid, content="A")
    s1 = create_source(api, fid, content="B")
    s2 = create_source(api, fid, content="C")
    mark_sources_llm(app, s0["id"], s1["id"], s2["id"])  # task-311：非人工框才可被结构修正
    # corrections：edit i0 → A2；split i1 → B1,B2；add → D。
    # 最终框集合（未按 order 排）= [A2, B1, B2, C, D]（5 框）。
    # order [3,0,1,2,4] → 最终 rank 顺序 = C, A2, B1, B2, D
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A2"},{"i":1,"text":"译B"},{"i":2,"text":"译C"}],'
        '"corrections":['
        '{"op":"edit_content","i":0,"text":"A2"},'
        '{"op":"split","i":1,"boxes":['
        '{"bbox":[0.0,0.0,0.4,0.2],"text":"B1","translation":"译B1"},'
        '{"bbox":[0.0,0.5,0.4,0.7],"text":"B2","translation":"译B2"}]},'
        '{"op":"add","bbox":[0.6,0.6,0.9,0.8],"text":"D","translation":"译D"}],'
        '"order":[3,0,1,2,4]}'
    ]
    body = post_run(
        api,
        {
            "project_id": pid,
            "stages": stages(translate="vision_llm"),
            "model": model_ref(profile_id, "vision-m"),
            "target_language": "zh-CN",
            "options": {"translate_check": True, "reorder_boxes": True},
        },
    )
    assert body["request"]["options"].get("translate_check") is True
    assert body["request"]["options"].get("reorder_boxes") is True
    run = wait_run(api, body["id"])
    assert run["status"] == "done", run
    rows = sources_of(app, fid)
    assert [r["content"] for r in rows] == ["C", "A2", "B1", "B2", "D"]
    assert [r["rank"] for r in rows] == [0, 1, 2, 3, 4]
    assert {r["slid"] for r in rows}.isdisjoint({s0["id"], s1["id"], s2["id"]})
    by_slid = {t["slid"]: t["content"] for t in translations_of(app, fid)}
    assert {r["content"]: by_slid.get(r["slid"]) for r in rows} == {
        "C": "译C",
        "A2": "译A2",
        "B1": "译B1",
        "B2": "译B2",
        "D": "译D",
    }
    cs = run["check_stats"]
    assert cs["applied"] == 3 and cs["edit"] == 1 and cs["split"] == 1 and cs["add"] == 1
    assert cs["order_applied"] == 5 and cs["order_skipped"] == 0 and cs["order_invalid"] == 0
    assert cs["enabled"] == 1


# ---------------------------------------------------------------------------
# task-77：run 结束落盘任务级汇总（llm_run_summary）→ 「消耗记录」按任务聚合
# ---------------------------------------------------------------------------
def test_run_summary_persisted_on_local_mark_run_and_served_by_usage_runs(api: Api, app):
    """纯本地（无 LLM 调用）的 run 也要有一条任务汇总：页数 / 框数 / 耗时 / 状态。"""
    use_fake_detector(app, FakeDetector())
    project = new_project(api, name="run summary 本地框选")
    pid = project["id"]
    upload_file(api, pid, "p01.png")
    upload_file(api, pid, "p02.png")
    run = wait_run(api, post_run(api, {"project_id": pid, "stages": stages(mark="local")})["id"])
    assert run["status"] == "done", run

    row = app.state.db.query_one(
        "SELECT * FROM llm_run_summary WHERE run_id = ?", (run["id"],)
    )
    assert row is not None, "run 结束必须落一条 llm_run_summary"
    assert row["status"] == "done" and row["project_id"] == pid
    assert row["pages_total"] == 2 and row["pages_done"] == 2 and row["pages_failed"] == 0
    # 总框数 = 各步 step_stats.boxes 最大值（本地框选 4 框）
    assert row["boxes"] == run["step_stats"][0]["boxes"] == 4
    assert isinstance(row["elapsed_ms"], int) and row["elapsed_ms"] >= 0
    assert row["started_at"] is not None and row["finished_at"] is not None
    assert row["started_at"] <= row["finished_at"]

    body = api.get("/llm/usage/runs").json()
    assert "items" not in body  # 不逐请求
    group = next(g for g in body["groups"] if g.get("run_id") == run["id"])
    assert group["group_type"] == "run"
    assert group["calls"] == 0 and group["tok_total"] == 0  # 没有 LLM 调用也展示任务行
    assert group["pages"] == 2 and group["pages_source"] == "run"
    assert group["pages_total"] == 2 and group["pages_done"] == 2 and group["pages_failed"] == 0
    assert group["boxes"] == 4 and group["boxes_source"] == "run"
    assert group["elapsed_source"] == "run" and group["elapsed_ms"] == row["elapsed_ms"]
    assert group["run_status"] == "done" and group["project_id"] == pid


def test_run_summary_persisted_on_llm_pipeline_and_usage_runs_aggregates_events(
    api: Api, app, llm: FakeLLM
):
    """LLM 流水线：task stats 多步 boxes=[2,2,2] → 汇总取最大值 2（不重复累加）；
    事件按 run_id 聚合出 tokens/调用/图片数；耗时优先用任务实际耗时（run elapsed）。"""
    use_fake_detector(app, FakeDetector())
    profile_id = setup_profile(api)
    project = new_project(api, name="run summary 全流程")
    pid = project["id"]
    upload_file(api, pid, "p01.png")
    run = wait_run(
        api,
        post_run(
            api,
            {
                "project_id": pid,
                "stages": stages("local", "llm", "llm"),
                "model": model_ref(profile_id, "vision-m"),
                "target_language": "zh-CN",
            },
        )["id"],
    )
    assert run["status"] == "done", run
    assert [s["boxes"] for s in run["step_stats"]] == [2, 2, 2]

    row = app.state.db.query_one(
        "SELECT * FROM llm_run_summary WHERE run_id = ?", (run["id"],)
    )
    assert row is not None
    assert row["status"] == "done" and row["project_id"] == pid
    assert row["pages_total"] == 1 and row["pages_done"] == 1 and row["pages_failed"] == 0
    assert row["boxes"] == 2  # 各步最大值；不是 2+2+2
    assert row["elapsed_ms"] >= 0

    body = api.get("/llm/usage/runs").json()
    group = next(g for g in body["groups"] if g.get("run_id") == run["id"])
    events = usage_events(app, run["id"])
    assert len(events) >= 1
    assert group["calls"] == len(events) == run["stats"]["llm_calls"]
    assert group["ok_calls"] + group["failed_calls"] == len(events)
    assert group["ok_calls"] == run["stats"]["llm_calls"] - run["stats"]["failed_calls"]
    assert group["tok_uncached_in"] == sum(e["tok_uncached_in"] for e in events)
    assert group["tok_out"] == sum(e["tok_out"] for e in events)
    assert group["tok_reasoning"] == sum(e["tok_reasoning"] for e in events)
    assert group["tok_total"] == sum(e["tok_total"] for e in events)
    assert group["llm_latency_ms"] == sum(int(e["latency_ms"] or 0) for e in events)
    # 新事件都采集了 image_count（文本=0、带图=N）→ 合计有值（不是 —），等于事件之和
    assert group["images_recorded"] == len(events) and group["images_missing"] == 0
    assert group["images_total"] == sum(int(e["image_count"] or 0) for e in events)
    assert group["image_count"] == group["images_total"]
    assert group["pages"] == 1 and group["pages_source"] == "run"
    assert group["boxes"] == 2 and group["boxes_source"] == "run"
    assert group["elapsed_source"] == "run" and group["elapsed_ms"] == row["elapsed_ms"]
    assert group["run_status"] == "done"
