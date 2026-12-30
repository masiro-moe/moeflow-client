"""task-217 · 本地 OCR 接入自动化流水线（`/local/v1/automation/*`）测试。

全程 mock：FakeLLM（httpx.MockTransport）/ FakeDetector / FakeOcrEngine（注入
`moeflow_client.api.automation._get_ocr_engine`）——零网络、不加载真模型。

覆盖：
1. options：`extract.tools` 含 `local` + `available`；`local_tools` 总览；`tag_combos` 的 local.available；
   旧 `ocr` 工具名保留为 legacy（available=false）；`default_tool` 仍为 `llm`；
2. validate：`ocr=local` / `mark+ocr=local` / 旧 `stages.extract=local` 允许（无需 model，不要求 LLM 勾选）；
   OCR 引擎不可用 → 503 `AUTOMATION_TOOL_UNAVAILABLE`；`mark+ocr` local 需 detector + OCR 两者；
   旧 `stages.extract=ocr` 仍 422；
3. local mark：`_normalize_local_boxes` / `_step_mark_local` 保留 RT-DETRv2 的 `position_type` 1（text_bubble）
   / 2（text_free），缺失 → 1；
4. local ocr：fill 只补空 / overwrite 全量；counts；单框失败/空文本 → 记 error 继续；无框非致命；
5. mark+ocr local：本地 detect → 写框 → 本地 OCR 写 content；position_type；fill 已有框整步跳过；
   overwrite 重建并清旧译文；单框 OCR 失败框仍保留；detector skip → 页失败；
6. step-configs / presets：`ocr` / `mark+ocr` 的 `tool=local` 可保存；默认 tool 仍是 llm；
7. LLM 回归：`ocr` / `mark+ocr` 的 `tool=llm` 仍走 FakeLLM、不碰 OCR 引擎；即使 OCR 引擎不可用也照常成功。
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import socket
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client.api import automation as automation_api
from moeflow_client.app import create_app

API = "/local/v1"
LLM_BASE = "http://llm.test:11434"

BOX_A = [0.0417, 0.0556, 0.4167, 0.0556, 0.4167, 0.3889, 0.0417, 0.3889]
BOX_B = [0.5, 0.5556, 0.9167, 0.5556, 0.9167, 0.9444, 0.5, 0.9444]
BOX_C = [0.1, 0.65, 0.4, 0.65, 0.4, 0.9, 0.1, 0.9]

DEFAULT_LOCAL_BOXES = [
    {
        "pixel": [2, 2, 20, 14],
        "vertices": BOX_A,
        "confidence": 0.9,
        "position_type": 1,
        "label": "text_bubble",
    },
    {
        "pixel": [24, 20, 44, 34],
        "vertices": BOX_B,
        "confidence": 0.8,
        "position_type": 2,
        "label": "text_free",
    },
]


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
        self.requests.append({"kind": kind, "body": body, "system": system, "user": user, "images": images})
        if kind == "mark":
            payload = {
                "boxes": [
                    {"bbox": [0.1, 0.1, 0.5, 0.25], "text": "こんにちは", "position": "IN"},
                    {"bbox": [0.55, 0.6, 0.9, 0.85], "text": "さようなら", "position": "OUT"},
                ]
            }
        elif kind == "extract":
            ids = [int(m.group(1)) for m in re.finditer(r"^(\d+): bbox=", user, re.MULTILINE)]
            payload = {"texts": [{"i": i, "text": f"LLM识别{i}"} for i in ids]}
        elif kind == "translate":
            pairs = [
                (int(m.group(1)), m.group(2))
                for m in re.finditer(r"^(\d+): (.+)$", user, re.MULTILINE)
            ]
            payload = {"translations": [{"i": i, "text": f"译文-{text}"} for i, text in pairs]}
        else:
            raise AssertionError(f"mock 不认识这个 prompt: {system[:80]}")
        data = {
            "model": body.get("model", "mock"),
            "message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)},
            "done": True,
            "prompt_eval_count": 120,
            "eval_count": 20,
        }
        return httpx.Response(200, json=data)


class FakeDetector:
    """假本地框选：boxes 可带 `position_type`（RT-DETRv2：text_bubble=1 / text_free=2）。"""

    def __init__(self, boxes=None, skipped: str = "", available: bool = True):
        self.boxes = DEFAULT_LOCAL_BOXES if boxes is None else boxes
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


class FakeOcrEngine:
    """假本地 OCR 引擎（`moeflow_client.ocr.get_engine()` 契约同形）。"""

    def __init__(
        self,
        *,
        available: bool = True,
        texts: list[str] | None = None,
        fail_indices=(),
        empty_indices=(),
        describe_extra: dict | None = None,
    ):
        self.available = available
        self.texts = list(texts) if texts is not None else None
        self.fail_indices = set(fail_indices)
        self.empty_indices = set(empty_indices)
        self.calls: list[dict] = []
        self.batch_calls = 0
        self.describe_extra = describe_extra or {}

    def describe(self):
        return {
            "available": self.available,
            "model_present": self.available,
            "model_name": "PP-OCRv6 medium",
            "device": "cpu",
            "effective_device": "cpu",
            "threads": 8,
            **self.describe_extra,
        }

    def recognize_block(self, image_bytes, vertices=None, **kwargs):
        index = len(self.calls)
        self.calls.append(
            {
                "image": bytes(image_bytes),
                "vertices": list(vertices) if vertices is not None else None,
                "kwargs": kwargs,
            }
        )
        if not self.available:
            raise RuntimeError("ocr unavailable")
        if index in self.fail_indices:
            raise RuntimeError("mock ocr boom")
        if index in self.empty_indices:
            return {"text": "", "confidence": 0.0, "lines": [], "elapsed_ms": 1.0}
        if self.texts is not None and index < len(self.texts):
            text = self.texts[index]
        else:
            text = f"本地识别{index}"
        return {
            "text": text,
            "confidence": 0.9,
            "lines": [{"text": text, "confidence": 0.9, "box": [], "det_score": 0.9}],
            "elapsed_ms": 1.0,
            "vertical": False,
            "line_count": 1,
        }

    def recognize_blocks(self, image_bytes, blocks, **kwargs):
        """task-228 批量形态：按块顺序走 recognize_block（保持 calls / fail / empty 语义）。"""
        self.batch_calls += 1
        results = []
        for index, block in enumerate(blocks):
            vertices = block.get("vertices") if isinstance(block, dict) else block
            try:
                result = self.recognize_block(image_bytes, vertices, **kwargs)
            except Exception as exc:  # noqa: BLE001 - 单框失败 → error 项
                results.append(
                    {
                        "block_index": index,
                        "error": f"{type(exc).__name__}: {exc}",
                        "text": "",
                    }
                )
                continue
            item = dict(result)
            item["block_index"] = index
            results.append(item)
        return results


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
        except Exception:  # noqa: BLE001, S110 - 清理时忽略关闭错误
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


def use_fake_ocr(monkeypatch, engine: FakeOcrEngine | None = None) -> FakeOcrEngine:
    engine = engine if engine is not None else FakeOcrEngine()
    monkeypatch.setattr(automation_api, "_get_ocr_engine", lambda: engine)
    return engine


def new_project(api: Api, name: str = "本地OCR测试", targets=None, source="ja") -> dict:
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
    body: dict = {"x": 0.2, "y": 0.2, "content": content, "position_type": position_type}
    if vertices is not None:
        body["vertices"] = vertices
    res = api.post(f"/files/{fid}/sources", json=body)
    assert res.status_code == 201, res.text
    return res.json()


def add_translation(api: Api, slid: str, content: str, target: str = "zh-CN") -> dict:
    res = api.post(f"/sources/{slid}/translations", json={"content": content, "target_id": target})
    assert res.status_code == 200, res.text
    return res.json()


def setup_profile(api: Api) -> str:
    res = api.post(
        "/llm/profiles",
        json={
            "alias": "本地OCR测试 Ollama",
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


def run_now(api: Api, payload: dict) -> dict:
    body = post_run(api, payload)
    return wait_run(api, body["id"])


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


def _local_step(tags: list[str], tool: str = "local", **extra) -> dict:
    payload = {"tags": list(tags), "tool": tool}
    payload.update(extra)
    return payload


# ===========================================================================
# 1. options：本地 OCR 可用性 / 工具列表 / tag_combos / local_tools
# ===========================================================================
def test_options_extract_local_tools_and_local_ocr_availability(api: Api, app, monkeypatch):
    pid = new_project(api, name="local options")["id"]
    use_fake_ocr(monkeypatch, FakeOcrEngine(available=True))
    use_fake_detector(app, FakeDetector(available=True))

    body = api.get("/automation/options", params={"project_id": pid}).json()
    mark, extract, translate = body["stages"]
    assert [t["id"] for t in extract["tools"]] == ["off", "local", "llm", "ocr"]
    local = next(t for t in extract["tools"] if t["id"] == "local")
    assert local["available"] is True and local["needs_vision"] is False
    assert "PP-OCRv6" in local["label"]
    assert extract["default_tool"] == "llm", "默认仍走 LLM，不改变已有行为"
    legacy = next(t for t in extract["tools"] if t["id"] == "ocr")
    assert legacy["available"] is False and legacy["legacy"] is True
    assert next(t for t in mark["tools"] if t["id"] == "local")["available"] is True
    assert next(t for t in translate["tools"] if t["id"] == "llm")["legacy"] is True

    combos = {c["id"]: c for c in body["tag_combos"]}
    assert [o["id"] for o in combos["ocr"]["tool_options"]] == ["llm", "local"]
    assert [o["id"] for o in combos["mark+ocr"]["tool_options"]] == ["llm", "local"]
    assert combos["ocr"]["default_tool"] == "llm" and combos["mark+ocr"]["default_tool"] == "llm"
    ocr_local = next(o for o in combos["ocr"]["tool_options"] if o["id"] == "local")
    assert ocr_local["available"] is True and "PP-OCRv6" in ocr_local["label"]
    assert next(o for o in combos["mark+ocr"]["tool_options"] if o["id"] == "local")["available"] is True
    assert next(o for o in combos["mark"]["tool_options"] if o["id"] == "local")["available"] is True
    # 纯 LLM 组合没有 local，也没有 available 字段（结构不变）
    for sig in ("translate", "mark+translate", "ocr+translate", "mark+ocr+translate"):
        for opt in combos[sig]["tool_options"]:
            assert set(opt) == {"id", "label", "needs_vision"}, (sig, opt)

    lt = body["local_tools"]
    assert lt["ocr"]["available"] is True
    assert lt["ocr"]["model"] == "PP-OCRv6 medium"
    assert lt["ocr"]["effective_device"] == "cpu" and lt["ocr"]["threads"] == 8
    assert lt["ocr"]["reason"] is None and lt["ocr"]["model_present"] is True
    assert lt["detect"]["available"] is True and lt["mark_ocr"]["available"] is True

    # /step-configs 的 tag_combos 与 options 保持一致（都带 local.available）
    sc = api.get("/automation/step-configs").json()
    assert sc["tag_combos"] == body["tag_combos"]

    # 引擎 + detector 都不可用 → 对应 local 全部 false，并给出可读原因
    use_fake_ocr(monkeypatch, FakeOcrEngine(available=False, describe_extra={"model_present": False}))
    use_fake_detector(app, FakeDetector(available=False))
    body2 = api.get("/automation/options", params={"project_id": pid}).json()
    extract2 = next(s for s in body2["stages"] if s["id"] == "extract")
    local2 = next(t for t in extract2["tools"] if t["id"] == "local")
    assert local2["available"] is False
    combos2 = {c["id"]: c for c in body2["tag_combos"]}
    for sig in ("mark", "ocr", "mark+ocr"):
        assert next(o for o in combos2[sig]["tool_options"] if o["id"] == "local")["available"] is False
    lt2 = body2["local_tools"]
    assert lt2["ocr"]["available"] is False and lt2["detect"]["available"] is False
    assert lt2["mark_ocr"]["available"] is False
    assert "模型" in lt2["ocr"]["reason"] and lt2["ocr"]["model_present"] is False


def test_options_ocr_describe_once_and_short_cache(api: Api, app, monkeypatch):
    """options 一次请求只 describe OCR 一次；缓存期内重复进入复用（避免每次 10-18s）。"""
    pid = new_project(api, name="local options cache")["id"]

    class CountingOcrEngine(FakeOcrEngine):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.describe_calls = 0

        def describe(self):
            self.describe_calls += 1
            return super().describe()

    engine = CountingOcrEngine(available=True)
    use_fake_ocr(monkeypatch, engine)
    use_fake_detector(app, FakeDetector(available=True))
    body = api.get("/automation/options", params={"project_id": pid})
    assert body.status_code == 200, body.text
    assert body.json()["local_tools"]["ocr"]["available"] is True
    assert engine.describe_calls == 1, "一个 options 请求不应重复探测 OCR"
    body2 = api.get("/automation/options", params={"project_id": pid})
    assert body2.status_code == 200
    assert engine.describe_calls == 1, "缓存期内应复用"

    # 换一个引擎实例（例如模型目录/状态变化）→ 必须重新探测，不能沿用旧缓存。
    engine2 = CountingOcrEngine(available=False, describe_extra={"model_present": False})
    use_fake_ocr(monkeypatch, engine2)
    body3 = api.get("/automation/options", params={"project_id": pid}).json()
    assert body3["local_tools"]["ocr"]["available"] is False
    assert engine2.describe_calls == 1


# ===========================================================================
# 2. validate：本地 OCR 引擎可用性 / 旧 stages / LLM 默认路径不变
# ===========================================================================
def test_validate_local_ocr_requires_engine_and_accepts_local(api: Api, app, monkeypatch):
    pid = new_project(api, name="本地OCR校验")["id"]
    f1 = upload_file(api, pid, "p01.png")
    base = {"project_id": pid, "file_ids": [f1["id"]]}

    # 引擎不可用 → 503 AUTOMATION_TOOL_UNAVAILABLE（与 mark local 同 code）
    use_fake_ocr(monkeypatch, FakeOcrEngine(available=False))
    use_fake_detector(app, FakeDetector(available=True))
    res = api.post("/automation/runs", json={**base, "steps": [_local_step(["ocr"])]})
    assert res.status_code == 503, res.text
    err = res.json()
    assert err["code"] == "AUTOMATION_TOOL_UNAVAILABLE" and err["tool"] == "local"
    assert err["stage"] == "ocr" and err["tags"] == ["ocr"] and err["step"] == 0
    assert "本地 OCR 不可用" in err["message"]

    res = api.post("/automation/runs", json={**base, "steps": [_local_step(["mark", "ocr"])]})
    assert res.status_code == 503, res.text
    assert res.json()["code"] == "AUTOMATION_TOOL_UNAVAILABLE" and res.json()["stage"] == "mark+ocr"

    # 旧 stages.extract=local → 同样要求引擎
    res = api.post(
        "/automation/runs",
        json={**base, "stages": {"extract": {"tool": "local"}, "mark": {"tool": "off"}, "translate": {"tool": "off"}}},
    )
    assert res.status_code == 503, res.text
    assert res.json()["stage"] == "ocr" and res.json()["tool"] == "local"

    # OCR 可用但 detector 不可用 → mark+ocr local 仍 503（本地框选不可用）
    use_fake_ocr(monkeypatch, FakeOcrEngine(available=True))
    use_fake_detector(app, FakeDetector(available=False))
    res = api.post("/automation/runs", json={**base, "steps": [_local_step(["mark", "ocr"])]})
    assert res.status_code == 503, res.text
    err = res.json()
    assert err["code"] == "AUTOMATION_TOOL_UNAVAILABLE" and err["stage"] == "mark+ocr"
    assert "本地框选不可用" in err["message"]
    # 仅 ocr local 不依赖 detector → 202
    res = api.post("/automation/runs", json={**base, "steps": [_local_step(["ocr"])]})
    assert res.status_code == 202, res.text
    assert wait_run(api, res.json()["id"])["status"] == "done"

    # 两者可用 → ocr local / mark+ocr local / 旧 stages.extract=local 均 202 且不需要 model
    use_fake_detector(app, FakeDetector(available=True))
    for payload in (
        {**base, "steps": [_local_step(["ocr"])]},
        {**base, "steps": [_local_step(["mark", "ocr"])]},
        {**base, "steps": [_local_step(["ocr"], config_id=None)]},
        {**base, "stages": {"extract": {"tool": "local"}, "mark": {"tool": "off"}, "translate": {"tool": "off"}}},
    ):
        res = api.post("/automation/runs", json=payload)
        assert res.status_code == 202, f"{res.status_code} {res.text}"
        body = res.json()
        step0 = body["request"]["steps"][0]
        assert step0["tool"] == "local" and step0["model"] is None
        assert "+".join(step0["tags"]) in {"ocr", "mark+ocr"}
        assert wait_run(api, body["id"])["status"] == "done"

    # 旧 stages.extract=ocr（已弃用别名）→ 422 AUTOMATION_TOOL_UNAVAILABLE（提示改 local）
    res = api.post(
        "/automation/runs",
        json={**base, "stages": {"extract": {"tool": "ocr"}, "mark": {"tool": "off"}, "translate": {"tool": "off"}}},
    )
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "AUTOMATION_TOOL_UNAVAILABLE"
    assert "local" in res.json()["message"]

    # LLM 默认路径不变：ocr 不传 tool → 默认 llm → 缺 model 仍 AUTOMATION_MODEL_REQUIRED
    res = api.post("/automation/runs", json={**base, "steps": [{"tags": ["ocr"]}]})
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "AUTOMATION_MODEL_REQUIRED" and res.json()["stage"] == "ocr"
    res = api.post("/automation/runs", json={**base, "steps": [{"tags": ["mark", "ocr"]}]})
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "AUTOMATION_MODEL_REQUIRED" and res.json()["stage"] == "mark+ocr"


def test_resolve_step_tool_and_tag_combos_unit():
    """presets 单元：规则 / 默认 / 标签 / 无参 tag_combos 结构不变。"""
    from moeflow_client.automation.presets import (
        COMBO_TOOL_RULES,
        DEFAULT_TOOL_BY_COMBO,
        resolve_step_tool,
        tag_combos,
    )

    assert COMBO_TOOL_RULES["ocr"] == ("llm", "local")
    assert COMBO_TOOL_RULES["mark+ocr"] == ("llm", "local")
    assert COMBO_TOOL_RULES["ocr+translate"] == ("llm",)
    assert COMBO_TOOL_RULES["mark+ocr+translate"] == ("llm",)
    assert DEFAULT_TOOL_BY_COMBO["ocr"] == "llm" and DEFAULT_TOOL_BY_COMBO["mark+ocr"] == "llm"
    assert resolve_step_tool(["ocr"], None) == "llm"
    assert resolve_step_tool(["ocr"], "local") == "local"
    assert resolve_step_tool(["mark", "ocr"], "local") == "local"
    assert resolve_step_tool(["mark", "ocr"], None) == "llm"
    with pytest.raises(ValueError):
        resolve_step_tool(["ocr+translate"], "local")
    with pytest.raises(ValueError):
        resolve_step_tool(["mark", "ocr", "translate"], "local")

    # 不传 local_availability → 旧结构（无 available），不破坏既有调用方
    for combo in tag_combos():
        for opt in combo["tool_options"]:
            assert set(opt) == {"id", "label", "needs_vision"}
    combos = {c["id"]: c for c in tag_combos({"mark": False, "ocr": True, "mark+ocr": False})}
    assert next(o for o in combos["ocr"]["tool_options"] if o["id"] == "local")["available"] is True
    assert next(o for o in combos["mark"]["tool_options"] if o["id"] == "local")["available"] is False
    assert next(o for o in combos["mark+ocr"]["tool_options"] if o["id"] == "local")["available"] is False
    assert "PP-OCRv6" in next(o for o in combos["ocr"]["tool_options"] if o["id"] == "local")["label"]


# ===========================================================================
# 3. position_type（RT-DETRv2 text_bubble=1 / text_free=2）
# ===========================================================================
def test_normalize_local_boxes_position_type_unit():
    def box(x0: float, **extra) -> dict:
        return {
            "vertices": [x0, 0.2, x0 + 0.08, 0.2, x0 + 0.08, 0.4, x0, 0.4],
            "confidence": 0.75,
            **extra,
        }

    result = automation_api._normalize_local_boxes(
        {
            "boxes": [
                box(0.01, position_type=2),
                box(0.11),  # 缺字段 → 1（框内）
                box(0.21, position_type="text_free"),
                box(0.31, position_type=1),
                {"vertices": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], "position_type": 2},  # 退化框 → 丢弃
                "not-a-dict",
            ]
        }
    )
    assert [b["position_type"] for b in result] == [2, 1, 2, 1]
    assert all(b["content"] == "" for b in result)
    assert all(b["confidence"] == 0.75 for b in result)


def test_local_mark_writes_position_type_1_and_2(api: Api, app, monkeypatch):
    boxes = [
        {"vertices": BOX_A, "confidence": 0.91, "position_type": 1, "label": "text_bubble"},
        {"vertices": BOX_B, "confidence": 0.82, "position_type": 2, "label": "text_free"},
        {"vertices": BOX_C, "confidence": 0.7},  # 旧引擎无 position_type → 1
    ]
    fake_det = use_fake_detector(app, FakeDetector(boxes=boxes, available=True))
    fake_ocr = use_fake_ocr(monkeypatch, FakeOcrEngine(available=False))  # 只打标，不需要 OCR
    pid = new_project(api, name="position_type 打标")["id"]
    f1 = upload_file(api, pid, "p01.png")

    run = run_now(api, {"project_id": pid, "steps": [_local_step(["mark"])]})
    assert run["status"] == "done" and run["errors"] == []
    assert run["progress"]["sources_added"] == 3
    assert fake_det.calls == 1 and fake_ocr.calls == []
    rows = sources_of(app, f1["id"])
    assert [r["position_type"] for r in rows] == [1, 2, 1]
    assert all(r["box_source"] == "local" and r["machine"] == 1 for r in rows)
    assert [r["confidence"] for r in rows] == [0.91, 0.82, 0.7]
    assert [r["content"] for r in rows] == ["", "", ""]


# ===========================================================================
# 4. local ocr（已有框 → 本地识别 → 写 content）
# ===========================================================================
def test_local_ocr_fill_and_overwrite_semantics(api: Api, app, llm: FakeLLM, monkeypatch):
    engine = use_fake_ocr(
        monkeypatch, FakeOcrEngine(texts=["  识别一  ", "识别二", "识别三", "识别四"])
    )
    use_fake_detector(app, FakeDetector(available=False))  # ocr 步骤不应碰 detector
    pid = new_project(api, name="本地 OCR fill/overwrite")["id"]
    f1 = upload_file(api, pid, "p01.png")
    s1 = create_source(api, f1["id"], content="已有原文", vertices=BOX_A)
    s2 = create_source(api, f1["id"], content="", vertices=BOX_B)

    # fill：只对空 content 的框调 OCR
    run1 = run_now(api, {"project_id": pid, "steps": [_local_step(["ocr"])]})
    assert run1["status"] == "done" and run1["errors"] == []
    assert engine.batch_calls == 1, "task-228：一次把该页有效框交给 recognize_blocks 批量识别"
    assert [c["vertices"] for c in engine.calls] == [BOX_B]
    rows = sources_of(app, f1["id"])
    assert [r["content"] for r in rows] == ["已有原文", "识别一"], "空文本 strip 后写入；已有原文不动"
    assert run1["progress"]["sources_updated"] == 1 and run1["progress"]["contents_written"] == 1
    assert run1["progress"]["sources_added"] == 0
    assert llm.requests == [], "本地 OCR 不调用 LLM"
    assert s1["id"] and s2["id"]

    # fill 再跑：没有空原文 → 0 次 OCR
    run2 = run_now(api, {"project_id": pid, "steps": [_local_step(["ocr"])]})
    assert run2["status"] == "done" and len(engine.calls) == 1
    assert run2["progress"]["sources_updated"] == 0 and run2["progress"]["contents_written"] == 0

    # overwrite：全部框重识别并覆盖
    run3 = run_now(
        api,
        {"project_id": pid, "steps": [_local_step(["ocr"])], "options": {"overwrite": "overwrite"}},
    )
    assert run3["status"] == "done" and run3["errors"] == []
    assert [c["vertices"] for c in engine.calls] == [BOX_B, BOX_A, BOX_B]
    rows = sources_of(app, f1["id"])
    assert [r["content"] for r in rows] == ["识别二", "识别三"]
    assert run3["progress"]["sources_updated"] == 2 and run3["progress"]["contents_written"] == 2
    assert llm.requests == []


def test_local_ocr_single_box_failure_and_empty_text_continue(api: Api, app, monkeypatch):
    engine = use_fake_ocr(monkeypatch, FakeOcrEngine(fail_indices={0}, empty_indices={1}))
    pid = new_project(api, name="本地 OCR 单框失败")["id"]
    f1 = upload_file(api, pid, "p01.png")
    create_source(api, f1["id"], content="", vertices=BOX_A)
    create_source(api, f1["id"], content="", vertices=BOX_B)
    create_source(api, f1["id"], content="", vertices=BOX_C)

    run = run_now(api, {"project_id": pid, "steps": [_local_step(["ocr"])]})
    assert run["status"] == "done"
    assert run["progress"]["files_done"] == 1 and run["progress"]["files_failed"] == 0
    assert run["progress"]["contents_written"] == 1 and run["progress"]["sources_updated"] == 1
    assert len(engine.calls) == 3, "单框失败不中断，后面的框继续"
    rows = sources_of(app, f1["id"])
    assert [r["content"] for r in rows] == ["", "", "本地识别2"]
    assert len(run["errors"]) == 2
    assert all(e["stage"] == "ocr" and e["file_id"] == f1["id"] for e in run["errors"])
    assert "识别失败" in run["errors"][0]["message"] and "mock ocr boom" in run["errors"][0]["message"]
    assert "未识别到文字" in run["errors"][1]["message"]

    # overwrite 下空文本同样跳过（不把旧原文清空），并记 error
    engine2 = use_fake_ocr(monkeypatch, FakeOcrEngine(empty_indices={0, 1}))
    run2 = run_now(
        api,
        {"project_id": pid, "steps": [_local_step(["ocr"])], "options": {"overwrite": "overwrite"}},
    )
    assert run2["status"] == "done"
    assert [r["content"] for r in sources_of(app, f1["id"])] == ["", "", "本地识别2"], "空结果不清空旧原文"
    assert run2["progress"]["contents_written"] == 0
    assert len(run2["errors"]) == 2 and len(engine2.calls) == 3
    assert all("未识别到文字" in e["message"] for e in run2["errors"])


def test_local_ocr_no_sources_is_nonfatal_error(api: Api, app, monkeypatch):
    engine = use_fake_ocr(monkeypatch, FakeOcrEngine())
    pid = new_project(api, name="本地 OCR 无框")["id"]
    upload_file(api, pid, "p01.png")

    run = run_now(api, {"project_id": pid, "steps": [_local_step(["ocr"])]})
    assert run["status"] == "done"
    assert run["progress"]["files_done"] == 1 and run["progress"]["files_failed"] == 0
    assert run["progress"]["contents_written"] == 0
    assert len(run["errors"]) == 1 and run["errors"][0]["stage"] == "ocr"
    assert "无框" in run["errors"][0]["message"]
    assert engine.calls == []


# ===========================================================================
# 5. mark+ocr local：本地 detect → 写框 → 本地 OCR 写 content
# ===========================================================================
def test_mark_ocr_local_full_flow_fill_overwrite(api: Api, app, monkeypatch):
    fake_det = use_fake_detector(app, FakeDetector(available=True))
    engine = use_fake_ocr(monkeypatch, FakeOcrEngine(texts=["气泡原文", "框外拟声词", "二轮A", "二轮B"]))
    pid = new_project(api, name="本地 打标+OCR")["id"]
    f1 = upload_file(api, pid, "p01.png")

    body = post_run(api, {"project_id": pid, "steps": [_local_step(["mark", "ocr"])]})
    step_echo = body["request"]["steps"][0]
    assert step_echo["tags"] == ["mark", "ocr"] and step_echo["tool"] == "local"
    assert step_echo["model"] is None
    assert body["request"]["stages"]["mark"]["tool"] == "local"
    assert body["request"]["stages"]["extract"]["tool"] == "local"
    run = wait_run(api, body["id"])
    assert run["status"] == "done" and run["errors"] == []
    assert fake_det.calls == 1 and len(engine.calls) == 2
    assert engine.calls[0]["vertices"] == BOX_A and engine.calls[1]["vertices"] == BOX_B
    rows = sources_of(app, f1["id"])
    assert [r["content"] for r in rows] == ["气泡原文", "框外拟声词"]
    assert [r["position_type"] for r in rows] == [1, 2], "本地框选 position_type 保留到 source"
    assert all(r["box_source"] == "local" and r["machine"] == 1 for r in rows)
    assert [r["confidence"] for r in rows] == [0.9, 0.8]
    assert run["progress"]["sources_added"] == 2
    assert run["progress"]["sources_updated"] == 2 and run["progress"]["contents_written"] == 2
    old_slids = [r["slid"] for r in rows]

    # fill：已有框 → 整步跳过（不 detect、不 OCR、不覆盖）
    run2 = run_now(api, {"project_id": pid, "steps": [_local_step(["mark", "ocr"])]})
    assert run2["status"] == "done" and run2["progress"]["sources_added"] == 0
    assert fake_det.calls == 1 and len(engine.calls) == 2
    assert [r["slid"] for r in sources_of(app, f1["id"])] == old_slids
    assert [r["content"] for r in sources_of(app, f1["id"])] == ["气泡原文", "框外拟声词"]

    # overwrite：替换旧框（旧译文清掉），再对新框 OCR
    add_translation(api, old_slids[0], "旧译文")
    run3 = run_now(
        api,
        {"project_id": pid, "steps": [_local_step(["mark", "ocr"])], "options": {"overwrite": "overwrite"}},
    )
    assert run3["status"] == "done" and run3["errors"] == []
    assert fake_det.calls == 2 and len(engine.calls) == 4
    rows3 = sources_of(app, f1["id"])
    assert len(rows3) == 2 and {r["slid"] for r in rows3}.isdisjoint(old_slids)
    assert [r["content"] for r in rows3] == ["二轮A", "二轮B"]
    assert [r["position_type"] for r in rows3] == [1, 2]
    assert translations_of(app, f1["id"]) == [], "overwrite 删旧框时旧译文一并清掉"
    assert run3["progress"]["sources_added"] == 2
    assert run3["progress"]["contents_written"] == 2


def test_mark_ocr_local_fill_skips_whole_step_even_with_empty_content(api: Api, app, monkeypatch):
    """fill 且已有框（即使 content 为空）→ 整步跳过（与 `_step_mark_local` 一致）。"""
    fake_det = use_fake_detector(app, FakeDetector(available=True))
    engine = use_fake_ocr(monkeypatch, FakeOcrEngine())
    pid = new_project(api, name="本地 打标+OCR fill 跳过")["id"]
    f1 = upload_file(api, pid, "p01.png")
    create_source(api, f1["id"], content="", vertices=BOX_A)

    run = run_now(api, {"project_id": pid, "steps": [_local_step(["mark", "ocr"])]})
    assert run["status"] == "done" and run["errors"] == []
    assert fake_det.calls == 0 and engine.calls == []
    rows = sources_of(app, f1["id"])
    assert len(rows) == 1 and rows[0]["content"] == "", "fill 已有框：不重检、不 OCR 旧框"
    assert run["progress"]["sources_added"] == 0 and run["progress"]["contents_written"] == 0


def test_mark_ocr_local_single_ocr_failure_keeps_boxes(api: Api, app, monkeypatch):
    use_fake_detector(app, FakeDetector(available=True))
    engine = use_fake_ocr(monkeypatch, FakeOcrEngine(fail_indices={0}))
    pid = new_project(api, name="本地 打标+OCR 单框失败")["id"]
    f1 = upload_file(api, pid, "p01.png")

    run = run_now(api, {"project_id": pid, "steps": [_local_step(["mark", "ocr"])]})
    assert run["status"] == "done"
    assert run["progress"]["files_done"] == 1 and run["progress"]["files_failed"] == 0
    assert len(engine.calls) == 2
    rows = sources_of(app, f1["id"])
    assert len(rows) == 2, "OCR 失败不丢框"
    assert [r["content"] for r in rows] == ["", "本地识别1"]
    assert [r["position_type"] for r in rows] == [1, 2]
    assert run["progress"]["sources_added"] == 2 and run["progress"]["contents_written"] == 1
    assert len(run["errors"]) == 1 and run["errors"][0]["stage"] == "mark+ocr"
    assert "识别失败" in run["errors"][0]["message"]


def test_mark_ocr_local_detector_skip_fails_page(api: Api, app, monkeypatch):
    fake_det = use_fake_detector(app, FakeDetector(skipped="too_small", available=True))
    engine = use_fake_ocr(monkeypatch, FakeOcrEngine())
    pid = new_project(api, name="本地 打标+OCR 跳过")["id"]
    f1 = upload_file(api, pid, "p01.png")

    run = run_now(api, {"project_id": pid, "steps": [_local_step(["mark", "ocr"])]})
    assert run["status"] == "done"
    assert run["progress"]["files_failed"] == 1 and run["progress"]["files_done"] == 1
    assert fake_det.calls == 1 and engine.calls == []
    assert sources_of(app, f1["id"]) == []
    assert len(run["errors"]) == 1 and run["errors"][0]["stage"] == "mark+ocr"
    assert "本地框选跳过" in run["errors"][0]["message"] and "too_small" in run["errors"][0]["message"]


# ===========================================================================
# 6. 旧 stages 兼容 + step-configs / presets 保存
# ===========================================================================
def test_legacy_stages_mark_local_then_extract_local(api: Api, app, monkeypatch):
    fake_det = use_fake_detector(app, FakeDetector(available=True))
    engine = use_fake_ocr(monkeypatch, FakeOcrEngine(texts=["旧接口-1", "旧接口-2"]))
    pid = new_project(api, name="旧 stages 本地OCR")["id"]
    f1 = upload_file(api, pid, "p01.png")

    body = post_run(
        api,
        {
            "project_id": pid,
            "stages": {
                "mark": {"tool": "local"},
                "extract": {"tool": "local"},
                "translate": {"tool": "off"},
            },
        },
    )
    steps = body["request"]["steps"]
    assert [("+".join(s["tags"]), s["tool"]) for s in steps] == [("mark", "local"), ("ocr", "local")]
    assert body["request"]["stages"]["extract"]["tool"] == "local"
    run = wait_run(api, body["id"])
    assert run["status"] == "done" and run["errors"] == []
    assert fake_det.calls == 1 and len(engine.calls) == 2
    rows = sources_of(app, f1["id"])
    assert [r["content"] for r in rows] == ["旧接口-1", "旧接口-2"]
    assert [r["position_type"] for r in rows] == [1, 2]
    assert run["progress"]["sources_added"] == 2 and run["progress"]["contents_written"] == 2


def test_step_configs_and_presets_allow_local_ocr_tool(api: Api):
    pid = new_project(api, name="local 配置保存")["id"]
    sc_before = api.get("/automation/step-configs").json()

    # 步骤配置：ocr / mark+ocr + local 可保存（宽松保存，不需要 model）
    for tags, expect_sig in ((["ocr"], "ocr"), (["mark", "ocr"], "mark+ocr")):
        res = api.post(
            "/automation/step-configs",
            json={"name": f"本地识别-{expect_sig}", "tags": tags, "tool": "local"},
        )
        assert res.status_code == 201, res.text
        c = res.json()
        assert c["tags"] == expect_sig.split("+") and c["tool"] == "local" and c["model"] is None
        assert c["is_default"] is False, "不抢已有默认（默认仍是 LLM 配置）"
    assert sc_before["defaults"]["ocr"] is not None
    assert next(x for x in sc_before["items"] if x["id"] == sc_before["defaults"]["ocr"])["tool"] == "llm"
    assert next(x for x in sc_before["items"] if x["id"] == sc_before["defaults"]["mark+ocr"])["tool"] == "llm"

    # 流程预设：steps tool=local 可保存；stages 派生视图 extract=local；默认仍 llm 的组合
    res = api.post(
        "/automation/presets",
        json={
            "name": "本地 OCR 流程",
            "steps": [
                {"tags": ["mark", "ocr"], "tool": "local"},
                {"tags": ["translate"], "tool": "text_llm"},
            ],
        },
    )
    assert res.status_code == 201, res.text
    p = res.json()
    assert [(s["tags"], s["tool"]) for s in p["steps"]] == [
        (["mark", "ocr"], "local"),
        (["translate"], "text_llm"),
    ]
    assert p["stages"]["mark"]["tool"] == "local" and p["stages"]["extract"]["tool"] == "local"
    assert p["steps"][0]["model"] is None

    # 旧 stages 入参：extract=local 可保存为 [ocr] + local
    res2 = api.post(
        "/automation/presets",
        json={"name": "旧 stages 本地 OCR", "stages": {"extract": {"tool": "local"}}},
    )
    assert res2.status_code == 201, res2.text
    assert [(s["tags"], s["tool"]) for s in res2.json()["steps"]] == [(["ocr"], "local")]
    assert res2.json()["stages"]["extract"]["tool"] == "local"

    # 旧 stages extract=ocr 仍 PRESET_INVALID（已弃用，提示改用 local）
    res3 = api.post(
        "/automation/presets",
        json={"name": "旧 ocr 别名", "stages": {"extract": {"tool": "ocr"}}},
    )
    assert res3.status_code == 422, res3.text
    assert res3.json()["code"] == "PRESET_INVALID"

    # 引用该 local 配置的预设提交运行：命中 config → tool=local、无需 model
    cfg = next(c for c in api.get("/automation/step-configs").json()["items"] if c["name"] == "本地识别-ocr")
    res4 = api.post("/automation/presets", json={"name": "引用本地配置", "steps": [{"config_id": cfg["id"]}]})
    assert res4.status_code == 201, res4.text
    assert [(s["tags"], s["tool"]) for s in res4.json()["steps"]] == [(["ocr"], "local")]
    assert pid


# ===========================================================================
# 7. LLM 路径回归：ocr / mark+ocr tool=llm 完全照旧（不碰 OCR 引擎；引擎不可用也成功）
# ===========================================================================
def test_llm_paths_unaffected_even_when_local_ocr_unavailable(api: Api, app, llm: FakeLLM, monkeypatch):
    engine = use_fake_ocr(monkeypatch, FakeOcrEngine(available=False))
    use_fake_detector(app, FakeDetector(available=False))
    profile_id = setup_profile(api)
    vision = model_ref(profile_id, "vision-m")
    pid = new_project(api, name="LLM 回归")["id"]
    f1 = upload_file(api, pid, "p01.png")
    create_source(api, f1["id"], content="", vertices=BOX_A)

    # ocr + llm：仍走视觉 LLM 提取（不依赖本地 OCR），本地引擎 unavailable 不影响
    run1 = run_now(
        api,
        {
            "project_id": pid,
            "file_ids": [f1["id"]],
            "steps": [_local_step(["ocr"], tool="llm", model=vision)],
        },
    )
    assert run1["status"] == "done" and run1["errors"] == []
    assert [r["kind"] for r in llm.requests] == ["extract"]
    assert engine.calls == []
    assert [r["content"] for r in sources_of(app, f1["id"])] == ["LLM识别0"]
    assert run1["progress"]["contents_written"] == 1

    # mark+ocr + llm：仍是一次视觉调用出框+原文（position_type 1/2 来自 LLM position IN/OUT）
    run2 = run_now(
        api,
        {
            "project_id": pid,
            "file_ids": [f1["id"]],
            "steps": [_local_step(["mark", "ocr"], tool="llm", model=vision)],
            "options": {"overwrite": "overwrite"},
        },
    )
    assert run2["status"] == "done" and run2["errors"] == []
    assert [r["kind"] for r in llm.requests] == ["extract", "mark"]
    assert engine.calls == [], "LLM 分支绝不应调用本地 OCR 引擎"
    rows = sources_of(app, f1["id"])
    assert [r["content"] for r in rows] == ["こんにちは", "さようなら"]
    assert [r["position_type"] for r in rows] == [1, 2]
    assert all(r["box_source"] == "llm" for r in rows)
    assert run2["progress"]["sources_added"] == 2 and run2["progress"]["contents_written"] == 2

    # options 的 LLM 工具始终 available；默认工具仍是 llm
    body = api.get("/automation/options", params={"project_id": pid}).json()
    mark, extract, _translate = body["stages"]
    assert next(t for t in mark["tools"] if t["id"] == "llm")["available"] is True
    assert next(t for t in extract["tools"] if t["id"] == "llm")["available"] is True
    assert mark["default_tool"] == "llm" and extract["default_tool"] == "llm"
    assert body["local_tools"]["ocr"]["available"] is False
    assert [m["model"] for m in body["models"]] == ["vision-m", "text-m"]


def test_llm_ocr_requires_vision_model_when_local_unavailable(api: Api, app, llm: FakeLLM, monkeypatch):
    """本地 OCR 不可用时，LLM 的 extract 仍按原规则要求视觉模型（未受影响）。"""
    use_fake_ocr(monkeypatch, FakeOcrEngine(available=False))
    profile_id = setup_profile(api)
    text_model = model_ref(profile_id, "text-m")
    pid = new_project(api, name="LLM 回归校验")["id"]
    f1 = upload_file(api, pid, "p01.png")

    res = api.post(
        "/automation/runs",
        json={
            "project_id": pid,
            "file_ids": [f1["id"]],
            "steps": [{"tags": ["ocr"], "tool": "llm", "model": text_model}],
        },
    )
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "AUTOMATION_MODEL_NOT_VISION" and res.json()["stage"] == "ocr"


# ===========================================================================
# 6. task-233/240：options.schedule（paged / phased / auto；pipeline 已移除）跨页排程
# ===========================================================================
class _ThreadedFakeDetector(FakeDetector):
    """FakeDetector + describe() 带 threads/effective_device（用于 auto 排程选择）。"""

    def __init__(self, *, threads: int = 24, effective_device: str = "cpu", **kwargs):
        super().__init__(**kwargs)
        self.threads = threads
        self.effective_device = effective_device

    def describe(self):
        info = super().describe()
        info.update(
            {
                "threads": self.threads,
                "effective_device": self.effective_device,
                "device": self.effective_device,
            }
        )
        return info


def test_schedule_option_validation_and_echo(api: Api, app, monkeypatch):
    use_fake_detector(app, FakeDetector(available=True))
    use_fake_ocr(monkeypatch, FakeOcrEngine())
    pid = new_project(api, name="排程选项")["id"]
    upload_file(api, pid, "p01.png")
    base = {"project_id": pid, "steps": [_local_step(["mark", "ocr"])]}

    res = api.post("/automation/runs", json={**base, "options": {"schedule": "fast"}})
    assert res.status_code == 422, res.text
    err = res.json()
    assert err["code"] == "AUTOMATION_SCHEDULE_INVALID" and "schedule" in err["message"]

    # task-240：pipeline（前后脚）已移除 → 422
    bad = api.post("/automation/runs", json={**base, "options": {"schedule": "pipeline"}})
    assert bad.status_code == 422, bad.text
    assert bad.json()["code"] == "AUTOMATION_SCHEDULE_INVALID"

    # 默认 auto 不在 request echo 多塞字段（保持旧契约）
    run = run_now(api, base)
    assert run["request"]["options"] == {"overwrite": "fill", "concurrency": 1}

    # 显式 schedule 回显 + 正常执行
    body = post_run(
        api, {**base, "options": {"schedule": "phased", "overwrite": "overwrite"}}
    )
    assert body["request"]["options"] == {
        "overwrite": "overwrite",
        "concurrency": 1,
        "schedule": "phased",
    }
    run2 = wait_run(api, body["id"])
    assert run2["status"] == "done" and run2["errors"] == []


def test_phased_schedule_mark_ocr_equivalent(api: Api, app, monkeypatch):
    fake_det = use_fake_detector(app, FakeDetector(available=True))
    engine = use_fake_ocr(monkeypatch, FakeOcrEngine(texts=["A1", "A2", "B1", "B2"]))
    pid = new_project(api, name="phased 等价")["id"]
    f1 = upload_file(api, pid, "p01.png")
    f2 = upload_file(api, pid, "p02.png")

    run = run_now(
        api,
        {
            "project_id": pid,
            "steps": [_local_step(["mark", "ocr"])],
            "options": {"schedule": "phased"},
        },
    )
    assert run["status"] == "done" and run["errors"] == []
    assert run["progress"]["files_done"] == 2 and run["progress"]["files_failed"] == 0
    assert run["progress"]["sources_added"] == 4
    assert run["progress"]["contents_written"] == 4
    assert fake_det.calls == 2 and engine.batch_calls == 2
    assert [c["vertices"] for c in engine.calls] == [BOX_A, BOX_B, BOX_A, BOX_B]
    assert [r["content"] for r in sources_of(app, f1["id"])] == ["A1", "A2"]
    assert [r["content"] for r in sources_of(app, f2["id"])] == ["B1", "B2"]


def test_auto_schedule_uses_paged_not_pipeline(api: Api, app, monkeypatch):
    """task-240：auto → paged（不再走 pipeline）；显式 phased 仍可用。"""
    use_fake_ocr(monkeypatch, FakeOcrEngine())
    calls = {"pipeline": 0, "phased": 0}
    orig_pipeline = automation_api._RunContext._run_mark_ocr_pipeline
    orig_phased = automation_api._RunContext._run_mark_ocr_phased

    def wrapped_pipeline(self, step, active):
        calls["pipeline"] += 1
        return orig_pipeline(self, step, active)

    def wrapped_phased(self, step, active):
        calls["phased"] += 1
        return orig_phased(self, step, active)

    monkeypatch.setattr(automation_api._RunContext, "_run_mark_ocr_pipeline", wrapped_pipeline)
    monkeypatch.setattr(automation_api._RunContext, "_run_mark_ocr_phased", wrapped_phased)
    pid = new_project(api, name="auto 排程")["id"]
    upload_file(api, pid, "p01.png")
    base = {
        "project_id": pid,
        "steps": [_local_step(["mark", "ocr"])],
        "options": {"overwrite": "overwrite"},
    }

    for det_kwargs in (
        {"threads": 8, "effective_device": "cpu"},
        {"threads": 24, "effective_device": "cpu"},
        {"threads": 24, "effective_device": "dml"},
    ):
        det = _ThreadedFakeDetector(**det_kwargs)
        use_fake_detector(app, det)
        run = run_now(api, base)
        assert run["status"] == "done" and run["errors"] == []
        assert det.calls == 1
        assert calls == {"pipeline": 0, "phased": 0}, "auto 不再走前后脚 pipeline"

    # task-242：OCR=hybrid → auto 走 phased（跨页混合）；旧 pipeline 仍不调用
    use_fake_ocr(
        monkeypatch,
        FakeOcrEngine(describe_extra={"device": "hybrid", "effective_device": "hybrid"}),
    )
    det_h = _ThreadedFakeDetector(threads=24, effective_device="dml")
    use_fake_detector(app, det_h)
    run = run_now(api, base)
    assert run["status"] == "done" and run["errors"] == []
    assert det_h.calls == 1
    assert calls == {"pipeline": 0, "phased": 1}, "hybrid OCR → auto 选 phased（不是 pipeline）"

    # 显式 phased 仍可走
    run = run_now(api, {**base, "options": {"overwrite": "overwrite", "schedule": "phased"}})
    assert run["status"] == "done" and run["errors"] == []
    assert calls == {"pipeline": 0, "phased": 2}


def test_phased_uses_crosspage_engine_api(api: Api, app, monkeypatch):
    """task-242：phased 阶段 2 一次调用 recognize_blocks_pages（跨页），不再逐页 recognize_blocks。"""
    use_fake_detector(app, FakeDetector(available=True))
    engine = use_fake_ocr(
        monkeypatch, FakeOcrEngine(texts=["A1", "A2", "B1", "B2"])
    )
    calls = {"cross": 0, "sizes": None}

    def fake_pages(pages, **kwargs):
        calls["cross"] += 1
        calls["sizes"] = [len(blocks) for _data, blocks in pages]
        return [
            [{"block_index": 0, "text": "A1"}, {"block_index": 1, "text": "A2"}],
            [{"block_index": 0, "text": "B1"}, {"block_index": 1, "text": "B2"}],
        ]

    engine.recognize_blocks_pages = fake_pages  # FakeOcrEngine 无该 API → 旧逐页路径；这里挂上跨页
    pid = new_project(api, name="phased 跨页")["id"]
    f1 = upload_file(api, pid, "p01.png")
    f2 = upload_file(api, pid, "p02.png")

    run = run_now(
        api,
        {
            "project_id": pid,
            "steps": [_local_step(["mark", "ocr"])],
            "options": {"schedule": "phased"},
        },
    )
    assert run["status"] == "done" and run["errors"] == []
    assert calls == {"cross": 1, "sizes": [2, 2]}
    assert engine.batch_calls == 0, "跨页路径不应逐页 recognize_blocks"
    assert [r["content"] for r in sources_of(app, f1["id"])] == ["A1", "A2"]
    assert [r["content"] for r in sources_of(app, f2["id"])] == ["B1", "B2"]
    assert run["progress"]["sources_added"] == 4
    assert run["progress"]["contents_written"] == 4
    assert run["progress"]["files_done"] == 2 and run["progress"]["files_failed"] == 0


def test_phased_crosspage_error_semantics(api: Api, app, monkeypatch):
    """跨页结果里的单框 error/空文本照旧记 error 并继续其它框/页（失败页不跨页丢）。"""
    use_fake_detector(app, FakeDetector(available=True))
    engine = use_fake_ocr(monkeypatch, FakeOcrEngine())
    engine.recognize_blocks_pages = lambda pages, **kw: [
        [{"block_index": 0, "error": "boom"}, {"block_index": 1, "text": "OK-1"}],
        [{"block_index": 0, "text": "  "}, {"block_index": 1, "text": "OK-2"}],
    ]
    pid = new_project(api, name="phased 跨页错误")["id"]
    f1 = upload_file(api, pid, "p01.png")
    f2 = upload_file(api, pid, "p02.png")
    run = run_now(
        api,
        {
            "project_id": pid,
            "steps": [_local_step(["mark", "ocr"])],
            "options": {"schedule": "phased"},
        },
    )
    assert run["status"] == "done"
    assert run["progress"]["files_failed"] == 0
    assert run["progress"]["files_done"] == 2
    assert len(run["errors"]) == 2
    assert any("识别失败" in e["message"] and "boom" in e["message"] for e in run["errors"])
    assert any("未识别到文字" in e["message"] for e in run["errors"])
    assert [r["content"] for r in sources_of(app, f1["id"])] == ["", "OK-1"]
    assert [r["content"] for r in sources_of(app, f2["id"])] == ["", "OK-2"]


# ===========================================================================
# task-235：按项目原文语言把 language 传给 recognize_blocks（所有 OCR 路径）
# ===========================================================================
def test_source_language_passed_to_ocr_direct_and_mark_plus_ocr(api: Api, app, monkeypatch):
    use_fake_detector(app, FakeDetector(available=True))
    engine = use_fake_ocr(
        monkeypatch, FakeOcrEngine(texts=["안녕하세요", "테스트", "마크 한글", "두번째"])
    )
    pid = new_project(api, name="韩语 OCR 语言传递", source="ko")["id"]
    f1 = upload_file(api, pid, "p01.png")
    create_source(api, f1["id"], content="", vertices=BOX_A)
    run1 = run_now(api, {"project_id": pid, "steps": [_local_step(["ocr"])]})
    assert run1["status"] == "done" and run1["errors"] == []
    assert [c["kwargs"].get("language") for c in engine.calls] == ["ko"]
    assert [r["content"] for r in sources_of(app, f1["id"])] == ["안녕하세요"]

    # mark+ocr（本地框选 → 写框 → 同一 _local_ocr 批量识别）也带 language
    f2 = upload_file(api, pid, "p02.png")
    run2 = run_now(api, {"project_id": pid, "steps": [_local_step(["mark", "ocr"])]})
    assert run2["status"] == "done" and run2["errors"] == []
    assert [c["kwargs"].get("language") for c in engine.calls] == ["ko", "ko", "ko"]
    assert [r["content"] for r in sources_of(app, f2["id"])] == ["테스트", "마크 한글"]
    assert len(engine.calls) == 3

    # 日语项目（默认 medium rec）：language 原样传 "ja"，由引擎归一到 default rec
    pid_ja = new_project(api, name="日语 OCR 语言传递", source="ja")["id"]
    f3 = upload_file(api, pid_ja, "p03.png")
    create_source(api, f3["id"], content="", vertices=BOX_A)
    run3 = run_now(api, {"project_id": pid_ja, "steps": [_local_step(["ocr"])]})
    assert run3["status"] == "done" and run3["errors"] == []
    assert engine.calls[-1]["kwargs"].get("language") == "ja"
    assert [r["content"] for r in sources_of(app, f3["id"])] == ["두번째"]


@pytest.mark.parametrize("schedule", ["paged", "phased"])
def test_source_language_ko_passed_for_all_mark_ocr_schedules(
    api: Api, app, monkeypatch, schedule: str
):
    use_fake_detector(app, FakeDetector(available=True))
    engine = use_fake_ocr(
        monkeypatch, FakeOcrEngine(texts=["한글A", "한글B", "한글C", "한글D"])
    )
    pid = new_project(api, name=f"韩语 {schedule}", source="ko")["id"]
    f1 = upload_file(api, pid, "p01.png")
    f2 = upload_file(api, pid, "p02.png")
    run = run_now(
        api,
        {
            "project_id": pid,
            "steps": [_local_step(["mark", "ocr"])],
            "options": {"schedule": schedule},
        },
    )
    assert run["status"] == "done" and run["errors"] == []
    assert len(engine.calls) == 4
    assert all(c["kwargs"].get("language") == "ko" for c in engine.calls)
    assert [r["content"] for r in sources_of(app, f1["id"])] == ["한글A", "한글B"]
    assert [r["content"] for r in sources_of(app, f2["id"])] == ["한글C", "한글D"]
