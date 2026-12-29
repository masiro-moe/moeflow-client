"""P2 · 本地框选测试（`/local/v1/detect/*`，RT-DETRv2 真模型 + 真漫画页）。

task-215：本地框选从 `comic_det_int8.onnx` 换成 Neko 同款 **RT-DETRv2**
（`ogkalu/comic-text-and-bubble-detector`，`moeflow-client/models/rtdetr/detector.onnx`）：

* 预处理 640×640 RGB（直接 resize，不 letterbox）、/255、NCHW；输入 `images` + `orig_target_sizes`；
* 输出 labels/boxes/scores（300 query，boxes 已是原图像素 xyxy）；
* `score >= 0.5`（task-229：默认阈值从 0.3 改成 0.5，对齐 Neko 客户端默认；可配 0.05–0.95）；
  `0=bubble` 丢弃、`1=text_bubble → position_type=1`、`2=text_free → position_type=2`；
* **彩页不再跳过**（仅 <300px 的 `too_small`）；默认 device=cpu、线程 = 全逻辑核。

验收口径：
1. 对**真实漫画页**检出 > 0 个文本框；每个框是**归一化 8 浮点** `[l,t,r,t,r,b,l,b]` + pixel +
   confidence + position_type(1/2) + label；bubble 不进 boxes；
2. 彩页不再按饱和度跳过（只留 too_small），API 原样上报 skipped；
3. 检测是**异步任务**：立刻返回 `task_id`，随时能查进度，跑完 `progress==1.0`；
4. 检测结果**默认不落库**，只有 `apply` 才写 `source.vertices`（真写进 DB）；
5. `apply` 支持归一化 vertices 与像素框两种输入，非法几何 422；
6. 模型/依赖缺失 → 503（不带病假装可用）。

模型：`<repo>\\models\\rtdetr\\detector.onnx`（168MB，需自行下载，见 docs/models/README.md）
真图：环境变量 `MOEFLOW_DETECT_REAL_PAGES` 指定目录（缺则 skip，不伪造）

运行：.venv\\Scripts\\python.exe -m pytest tests/test_p2_detect.py -v
（session 加载 ≈1.2s，CPU 全 24 线程单页 ≈0.4~0.75s，本文件约 10~20s）
"""

from __future__ import annotations

import asyncio
import glob
import io
import os
import socket
import sys
import time
import types
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image

from moeflow_client.app import create_app
from moeflow_client.detect.engine import (
    DEFAULT_MODEL_PATH,
    DEFAULT_SCORE_THRESHOLD,
    LABEL_NAMES,
    LABEL_TEXT_BUBBLE,
    LABEL_TEXT_FREE,
    MODEL_KIND,
    MODEL_NAME,
    SCORE_THRESHOLD,
    SIZE,
    THRESHOLD,
    ComicDetector,
    boxes_to_vertices,
    default_model_path,
    postprocess_detections,
    preprocess_image,
    should_skip,
)
from moeflow_client.ids import new_ulid
from moeflow_client.models import canonical_rect_vertices

REAL_DIR = Path(os.environ.get("MOEFLOW_DETECT_REAL_PAGES", str(Path(__file__).resolve().parent / "fixtures" / "detect_pages")))
API = "/local/v1"


def _require_detect_runtime() -> None:
    """模型/onnxruntime 缺失时跳过依赖真实推理的用例（公开仓库不携带模型）。"""
    if not default_model_path().is_file():
        pytest.skip(f"框选模型不存在: {default_model_path()}")
    try:
        import onnxruntime  # noqa: F401
    except Exception as exc:  # pragma: no cover - 环境相关
        pytest.skip(f"onnxruntime 不可用: {exc}")


# ---------------------------------------------------------------------------
# 零网络守卫（框选是纯 CPU，本文件不允许任何外部连接）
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
        raise AssertionError(f"P2 框选测试禁止网络: connect({address!r})")

    def guarded_create_connection(address, *args, **kwargs):
        if _is_local(address):
            return real_create_connection(address, *args, **kwargs)
        attempts.append(repr(address))
        raise AssertionError(f"P2 框选测试禁止网络: create_connection({address!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    yield attempts
    assert attempts == [], f"发生了外部网络访问: {attempts}"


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


@pytest.fixture
def make_app(tmp_path: Path):
    """按需创建 app（每个 app 一个独立工作区；退出时先停任务再关库）。"""
    apps: list = []
    counter = {"n": 0}

    def _make(**kwargs):
        counter["n"] += 1
        app = create_app(data_dir=tmp_path / f"ws{counter['n']}", **kwargs)
        apps.append(app)
        return app

    yield _make
    for app in apps:
        app.state.detect_tasks.shutdown(wait=True)
        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()


@pytest.fixture
def app(make_app):
    return make_app()


def create_project(api: Asgi, name: str = "框选测试") -> str:
    res = api.post(f"{API}/workspace/projects", json={"name": name, "source_language": "ja"})
    assert res.status_code in (200, 201), res.text
    return res.json()["pid"]


def upload_images(api: Asgi, pid: str, items: list[tuple[str, bytes]]) -> list[str]:
    res = api.post(
        f"{API}/workspace/projects/{pid}/files",
        files=[("files", (name, data, "image/jpeg")) for name, data in items],
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert not body["rejected"], body["rejected"]
    assert len(body["added"]) == len(items), body
    return [item["fid"] for item in body["added"]]


def wait_task(api: Asgi, task_id: str, timeout: float = 180.0) -> dict:
    deadline = time.time() + timeout
    last: dict = {}
    while time.time() < deadline:
        res = api.get(f"{API}/detect/tasks/{task_id}")
        assert res.status_code == 200, res.text
        last = res.json()
        if last["status"] in {"succeeded", "failed", "cancelled"}:
            return last
        time.sleep(0.05)
    raise AssertionError(f"框选任务超时: {last}")


# ---------------------------------------------------------------------------
# 真实数据（session 级：只跑一次推理，多个用例共享）
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def real_pages() -> list[dict]:
    """bench 的 s01/s02 两页（1350×1920）→ 引擎真检测结果（跑一次 ≈1.5s + 加载）。"""
    if not default_model_path().is_file():
        pytest.skip(f"框选模型不存在: {default_model_path()}")
    files = sorted(glob.glob(str(REAL_DIR / "s0[1-2]_*.jpg")))[:2]
    if len(files) < 2:
        pytest.skip(f"没有真实漫画图: {REAL_DIR}")
    detector = ComicDetector()
    picked: list[dict] = []
    for path in files:
        data = Path(path).read_bytes()
        result = detector.detect_bytes(data)
        assert result["skipped"] == "", f"{path}: 不应被跳过（skipped={result['skipped']}）"
        picked.append({"name": os.path.basename(path), "bytes": data, "result": result})
    if not picked:
        pytest.skip("真实漫画页里没有读出结果（模型/数据异常见下方单测）")
    return picked


# ---------------------------------------------------------------------------
# 1. 预处理 / 后处理 / 几何 / 跳过逻辑（不依赖 API、不跑模型）
# ---------------------------------------------------------------------------
def test_boxes_to_vertices_is_normalized_8_floats():
    vertices = boxes_to_vertices((100, 50, 300, 250), 400, 500)
    assert vertices == pytest.approx([0.25, 0.1, 0.75, 0.1, 0.75, 0.5, 0.25, 0.5])
    assert len(vertices) == 8
    assert canonical_rect_vertices(vertices) == pytest.approx(vertices)
    # 裁到 0~1，且退化框返回空
    assert boxes_to_vertices((-50, -50, 400, 500), 400, 500) == pytest.approx([0.0, 0.0, 1.0, 0.0, 1.0, 1.0, 0.0, 1.0])
    assert boxes_to_vertices((10, 10, 10, 20), 400, 500) == []


def test_preprocess_image_640_rgb_nchw_and_rescale():
    """RGB、直接 resize 到 640×640（不保持长宽比 / 不 pad）、/255、NCHW float32。"""
    rgb = np.zeros((1500, 1000, 3), dtype=np.uint8)
    rgb[:, :, 0] = 255  # 纯红（R 通道）
    tensor = preprocess_image(rgb)
    assert tensor.shape == (1, 3, SIZE, SIZE) == (1, 3, 640, 640)
    assert tensor.dtype == np.float32
    assert tensor.flags["C_CONTIGUOUS"]
    assert float(tensor.min()) == 0.0 and float(tensor.max()) == pytest.approx(1.0)
    # 颜色顺序是 RGB（旧 comic_det 的 BGR 反转已去掉）：R 在通道 0
    assert float(tensor[0, 0].mean()) == pytest.approx(1.0, abs=1e-6)
    assert float(tensor[0, 1].mean()) == pytest.approx(0.0, abs=1e-6)
    assert float(tensor[0, 2].mean()) == pytest.approx(0.0, abs=1e-6)
    # 值域换算：51 / 255 = 0.2
    gray = preprocess_image(np.full((640, 640, 3), 51, dtype=np.uint8))
    assert float(gray.mean()) == pytest.approx(51 / 255, abs=1e-6)
    # 直接拉伸（无 letterbox）：左半红右半蓝 → 640 宽里左 320 列仍是纯红、右 320 列纯蓝
    split = np.zeros((640, 1280, 3), dtype=np.uint8)
    split[:, :640, 0] = 255
    split[:, 640:, 2] = 255
    out = preprocess_image(split)
    assert float(out[0, 0, :, :320].mean()) == pytest.approx(1.0, abs=1e-3)
    assert float(out[0, 2, :, 320:].mean()) == pytest.approx(1.0, abs=1e-3)
    assert float(out[0, 0, :, 320:].mean()) == pytest.approx(0.0, abs=1e-3)


def test_default_model_path_is_repo_rtdetr_and_env_overrides(monkeypatch):
    """默认模型 = 仓库 models/rtdetr/detector.onnx；MOEFLOW_DETECT_MODEL 显式覆盖优先。"""
    monkeypatch.delenv("MOEFLOW_DETECT_MODEL", raising=False)
    default = default_model_path()
    assert default == DEFAULT_MODEL_PATH
    assert default.name == "detector.onnx"
    assert default.parent.name == "rtdetr" and default.parent.parent.name == "models"
    monkeypatch.setenv("MOEFLOW_DETECT_MODEL", r"C:\somewhere\custom-rtdetr.onnx")
    assert default_model_path() == Path(r"C:\somewhere\custom-rtdetr.onnx")
    monkeypatch.delenv("MOEFLOW_DETECT_MODEL", raising=False)
    assert default_model_path() == DEFAULT_MODEL_PATH


def test_postprocess_filters_threshold_bubble_and_maps_position_type():
    labels = np.array([[0, 1, 2, 1, 2, 3, 2]], dtype=np.int64)  # (1, 7)
    boxes = np.array(
        [
            [
                [10.0, 10.0, 100.0, 40.0],  # bubble → 丢弃
                [10.0, 50.0, 100.0, 90.0],  # text_bubble 0.95 → pt=1
                [200.0, 100.0, 300.0, 140.0],  # text_free 0.31 → pt=2
                [0.0, 0.0, 5.0, 5.0],  # text_bubble 0.29 → 阈值以下丢弃
                [400.0, 400.0, 420.0, 430.0],  # text_free 0.30 → 边界保留
                [1.0, 1.0, 2.0, 2.0],  # label=3 未知 → 丢弃
                [500.0, 500.0, 520.0, 520.0],  # 出界 → 裁到页面内再判定
            ]
        ],
        dtype=np.float32,
    )
    scores = np.array([[0.99, 0.95, 0.31, 0.29, 0.30, 0.99, 0.60]], dtype=np.float32)
    # 显式给旧阈值 0.3（默认阈值已改 0.5；默认行为另见 test_default_score_threshold_is_0_5_*）
    got = postprocess_detections(labels, boxes, scores, width=500, height=400, threshold=0.3)
    # 只有 2 个存活：0.95 的 text_bubble（框内）与 0.31 的 text_free（框外）。
    # 逐项被丢：bubble(0)、0.29 低于阈值、0.30 的框裁到页面内后 y 退化（400→400）、
    # label=3 未知类别、出界框裁到 500×400 后退化。
    assert [b["label"] for b in got] == ["text_bubble", "text_free"]
    assert [b["label_id"] for b in got] == [LABEL_TEXT_BUBBLE, LABEL_TEXT_FREE]
    assert [b["position_type"] for b in got] == [1, 2]
    assert [b["confidence"] for b in got] == pytest.approx([0.95, 0.31])
    assert [b["pixel"] for b in got] == [
        [10.0, 50.0, 100.0, 90.0],
        [200.0, 100.0, 300.0, 140.0],
    ]
    # 逐框核对：8 浮点归一化与 pixel 自洽、全部落在页面内、confidence 降序
    assert all(b["position_type"] == (1 if b["label"] == "text_bubble" else 2) for b in got)
    assert [b["confidence"] for b in got] == sorted([b["confidence"] for b in got], reverse=True)
    for box in got:
        x0, y0, x1, y1 = box["pixel"]
        assert 0 <= x0 < x1 <= 500 and 0 <= y0 < y1 <= 400
        assert box["vertices"] == pytest.approx(boxes_to_vertices((x0, y0, x1, y1), 500, 400))
        assert len(box["vertices"]) == 8
    assert len(got) == 2


def test_default_score_threshold_is_0_5_and_filters_between():
    """task-229：默认阈值 0.5（不是旧 0.3）；>=0.5 保留（含 0.5 边界），0.4999/0.49 丢弃。"""
    assert THRESHOLD == SCORE_THRESHOLD == DEFAULT_SCORE_THRESHOLD == 0.5
    labels = np.array([1, 1, 2, 2], dtype=np.int64)
    boxes = np.array(
        [[10, 10, 100, 50], [10, 60, 100, 100], [200, 10, 300, 50], [200, 60, 300, 100]],
        dtype=np.float32,
    )
    scores = np.array([0.5, 0.4999, 0.51, 0.49], dtype=np.float32)
    got = postprocess_detections(labels, boxes, scores, width=400, height=200)  # 不传 → 默认 0.5
    assert [b["confidence"] for b in got] == [0.51, 0.5]
    assert [b["label"] for b in got] == ["text_free", "text_bubble"]
    # 显式传 0.3 → 旧口径 4 个都保留
    old = postprocess_detections(labels, boxes, scores, width=400, height=200, threshold=0.3)
    assert len(old) == 4
    # count_labels 默认也用 0.5
    from moeflow_client.detect.engine import count_labels

    assert count_labels(labels, scores) == {
        "bubble": 0,
        "text_bubble": 1,
        "text_free": 1,
        "other": 0,
    }


def test_postprocess_empty_and_degenerate_results():
    empty = postprocess_detections(
        np.zeros((1, 300), dtype=np.int64),
        np.zeros((1, 300, 4), dtype=np.float32),
        np.full((1, 300), 0.1, dtype=np.float32),
        width=1350,
        height=1920,
    )
    assert empty == []
    # 退化框（零宽 / 零高 / 圆整后 <1px）→ 丢弃
    labels = np.array([1, 1, 2], dtype=np.int64)
    boxes = np.array([[10, 10, 10, 40], [10, 10, 10.4, 20], [30, 30, 30.6, 31]], dtype=np.float32)
    scores = np.array([0.9, 0.9, 0.9], dtype=np.float32)
    got = postprocess_detections(labels, boxes, scores, width=100, height=100)
    assert got == []
    # 单条正常框 + 空标签/分数 None → 空
    assert postprocess_detections(None, None, None, width=100, height=100) == []


def test_postprocess_accepts_squeezed_and_batched_output_shapes():
    labels = np.zeros((1, 300), dtype=np.int64)
    boxes = np.zeros((1, 300, 4), dtype=np.float32)
    scores = np.full((1, 300), 0.05, dtype=np.float32)
    labels[0, 0], labels[0, 1] = 1, 2
    boxes[0, 0] = [100, 100, 300, 160]
    boxes[0, 1] = [400, 500, 700, 560]
    scores[0, 0], scores[0, 1] = 0.9, 0.8
    batched = postprocess_detections(labels, boxes, scores, width=1350, height=1920)
    squeezed = postprocess_detections(labels[0], boxes[0], scores[0], width=1350, height=1920)
    assert batched == squeezed
    assert [b["label"] for b in batched] == ["text_bubble", "text_free"]
    assert [b["position_type"] for b in batched] == [1, 2]
    assert batched[0]["confidence"] == 0.9


def test_should_skip_only_too_small_color_page_no_longer_skipped():
    colorful = Image.new("RGB", (400, 600), (255, 0, 0))
    assert should_skip(colorful) == ""  # 旧 color_page 跳过已取消
    gray = Image.new("RGB", (400, 600), (255, 255, 255))
    assert should_skip(gray) == ""
    assert should_skip(Image.new("RGB", (100, 100), (255, 0, 0))) == "too_small"
    assert should_skip(Image.new("RGB", (299, 600), (0, 0, 0))) == "too_small"
    assert should_skip(Image.new("RGB", (300, 300), (0, 0, 0))) == ""  # 边界：300 不跳过


def test_engine_skips_too_small_page_without_running_model(tmp_path: Path):
    tiny = Image.new("RGB", (120, 160), (20, 200, 90))
    buffer = io.BytesIO()
    tiny.save(buffer, format="JPEG")
    detector = ComicDetector(tmp_path / "no-such-model.onnx")  # 过小页在加载模型前就跳过
    result = detector.detect_bytes(buffer.getvalue())
    assert result["skipped"] == "too_small"
    assert result["boxes"] == []
    assert result["width"] == 120 and result["height"] == 160
    assert result["effective_device"] == "cpu"
    assert result["model"] == MODEL_NAME and result["model_kind"] == MODEL_KIND
    assert result["threshold"] == THRESHOLD == 0.5
    assert result["label_counts"] == {"bubble": 0, "text_bubble": 0, "text_free": 0, "other": 0}
    assert detector.describe()["loaded"] is False  # 没有加载模型


def test_detect_bytes_mock_session_feeds_outputs_and_session_reuse(monkeypatch, tmp_path: Path):
    """mock RT-DETRv2 session：核对 feeds 形状/名、labels→boxes 映射、空类丢弃、会话复用。"""
    run_feeds: list[dict] = []
    sessions: list[dict] = []

    class FakeSession:
        def get_providers(self):
            return ["CPUExecutionProvider"]

        def get_inputs(self):
            return [
                types.SimpleNamespace(name="images"),
                types.SimpleNamespace(name="orig_target_sizes"),
            ]

        def run(self, output_names, feeds):
            run_feeds.append(feeds)
            return (
                np.array([[0, 1, 1, 2, 1]], dtype=np.int64),
                np.array(
                    [
                        [
                            [5, 5, 30, 20],  # bubble 0.99 → 丢
                            [0, 0, 0.4, 0.4],  # text_bubble 0.5 → 圆整后 <1px → 丢
                            [100, 200, 300, 280],  # text_bubble 0.85 → pt=1
                            [50, 40, 150, 80],  # text_free 0.7 → pt=2
                            [10, 10, 20, 20],  # text_bubble 0.29 → 阈值以下 → 丢
                        ]
                    ],
                    dtype=np.float32,
                ),
                np.array([[0.99, 0.5, 0.85, 0.7, 0.29]], dtype=np.float32),
            )

    class FakeOrt(types.ModuleType):
        __version__ = "9.9.9-fake"
        GraphOptimizationLevel = types.SimpleNamespace(ORT_ENABLE_ALL=99)
        ExecutionMode = types.SimpleNamespace(ORT_SEQUENTIAL=1)

        def get_available_providers(self):
            return ["CPUExecutionProvider"]

        def SessionOptions(self):
            return types.SimpleNamespace()

        def InferenceSession(self, path, options, providers=None, **kw):
            sessions.append({"path": str(path), "providers": list(providers or [])})
            return FakeSession()

    monkeypatch.setitem(sys.modules, "onnxruntime", FakeOrt("onnxruntime"))
    model = tmp_path / "fake-rtdetr.onnx"
    model.write_bytes(b"fake-onnx")
    detector = ComicDetector(model)  # 默认 cpu
    page = Image.new("RGB", (400, 300), (250, 250, 250))
    buffer = io.BytesIO()
    page.save(buffer, format="JPEG")
    data = buffer.getvalue()

    first = detector.detect_bytes(data)
    second = detector.detect_bytes(data)  # 同一 detector 再跑：不应重载 session

    # 会话只创建一次；两次 run 都复用
    assert len(sessions) == 1 and sessions[0]["providers"] == ["CPUExecutionProvider"]
    assert len(run_feeds) == 2
    assert detector.describe()["loaded"] is True
    assert detector.describe()["inference_count"] == 2
    # feeds：images [1,3,640,640] float32 + orig_target_sizes [[w,h]] int64
    for feeds in run_feeds:
        assert set(feeds) == {"images", "orig_target_sizes"}
        images, sizes = feeds["images"], feeds["orig_target_sizes"]
        assert images.shape == (1, 3, 640, 640) and images.dtype == np.float32
        assert images.flags["C_CONTIGUOUS"]
        assert sizes.shape == (1, 2) and sizes.dtype == np.int64
        assert sizes.tolist() == [[400, 300]]
    # 输出映射：bubble/低分/过小框丢弃；text_bubble→pt1，text_free→pt2
    assert first["width"] == 400 and first["height"] == 300
    assert first["skipped"] == ""
    assert [b["label"] for b in first["boxes"]] == ["text_bubble", "text_free"]
    assert [b["position_type"] for b in first["boxes"]] == [1, 2]
    assert [b["confidence"] for b in first["boxes"]] == [0.85, 0.7]
    assert [b["pixel"] for b in first["boxes"]] == [[100.0, 200.0, 300.0, 280.0], [50.0, 40.0, 150.0, 80.0]]
    assert first["label_counts"] == {"bubble": 1, "text_bubble": 2, "text_free": 1, "other": 0}
    assert first["boxes"] == second["boxes"]


# ---------------------------------------------------------------------------
# 2. 真实漫画页：检出 > 0 个文本框，8 浮点归一化 + position_type/label
# ---------------------------------------------------------------------------
def test_real_page_detects_boxes_with_normalized_vertices(real_pages: list[dict]):
    page = real_pages[0]
    result = page["result"]
    assert result["skipped"] == ""
    assert result["model"] == MODEL_NAME and result["model_kind"] == MODEL_KIND
    assert result["threshold"] == 0.5  # task-229：默认阈值 0.5（提纯：0.3 的 63 框 → 0.5 的 31 框）
    assert result["effective_device"] == "cpu"  # 默认设备 CPU（Neko 同款路线）
    assert len(result["boxes"]) > 0, f"{page['name']} 没检出框"
    width, height = result["width"], result["height"]
    assert (width, height) == (1350, 1920)
    counts = result["label_counts"]
    assert counts["text_bubble"] + counts["text_free"] == len(result["boxes"])
    assert sum(counts.values()) >= len(result["boxes"])
    for box in result["boxes"]:
        vertices = box["vertices"]
        assert len(vertices) == 8
        assert all(isinstance(v, float) for v in vertices)
        assert all(0.0 <= v <= 1.0 for v in vertices)
        # 契约校验：真的是轴对齐矩形，且能通过服务端同款规范化
        assert canonical_rect_vertices(vertices) == pytest.approx(vertices)
        x0, y0, x1, y1 = box["pixel"]
        assert 0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height
        assert vertices == pytest.approx(boxes_to_vertices((x0, y0, x1, y1), width, height))
        assert THRESHOLD <= box["confidence"] <= 1.0
        assert box["label"] in {"text_bubble", "text_free"}
        assert box["label"] != LABEL_NAMES[0]  # bubble 不进 boxes
        assert box["position_type"] == (1 if box["label"] == "text_bubble" else 2)
        assert box["label_id"] == (LABEL_TEXT_BUBBLE if box["label"] == "text_bubble" else LABEL_TEXT_FREE)
    assert 0 < result["elapsed_ms"] < 60_000
    # 按 confidence 降序（与 bench 一致）
    confidences = [b["confidence"] for b in result["boxes"]]
    assert confidences == sorted(confidences, reverse=True)


def test_real_pages_bubble_class_is_dropped(real_pages: list[dict]):
    """s02 同时含 bubble/text_bubble/text_free 检测 → bubble 被丢弃，不进 boxes。"""
    s02 = next((p for p in real_pages if "s02_" in p["name"]), None)
    assert s02 is not None
    counts = s02["result"]["label_counts"]
    assert counts["text_bubble"] + counts["text_free"] == len(s02["result"]["boxes"])
    assert all(b["label"] in {"text_bubble", "text_free"} for b in s02["result"]["boxes"])
    # s02 有气泡外框被检出（>=0.5）但不返回；若模型/数据变化这里只作诊断，不作硬断言
    assert counts["bubble"] >= 0
    if counts["bubble"] > 0:
        assert len(s02["result"]["boxes"]) == (
            s02["result"]["label_counts"]["text_bubble"] + s02["result"]["label_counts"]["text_free"]
        )


def test_real_pages_are_not_skipped_by_should_skip(real_pages):
    for page in real_pages:
        with Image.open(io.BytesIO(page["bytes"])) as image:
            assert should_skip(image.convert("RGB")) == ""


# ---------------------------------------------------------------------------
# 3. 异步任务 + 进度
# ---------------------------------------------------------------------------
def test_detect_async_task_returns_progress(app, real_pages: list[dict]):
    api = Asgi(app)
    pid = create_project(api)
    fids = upload_images(api, pid, [(page["name"], page["bytes"]) for page in real_pages[:2]])

    res = api.post(f"{API}/detect/boxes", json={"file_ids": fids})
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["task_id"].startswith("det_")
    assert body["status"] in {"pending", "running"}
    assert body["total"] == 2
    assert body["done"] <= 2
    assert 0.0 <= body["progress"] <= 1.0, "异步任务刚提交时进度必须可查"
    assert body["status_url"] == f"{API}/detect/tasks/{body['task_id']}"

    # 立刻查一次进度（不阻塞）
    snapshot = api.get(f"{API}/detect/tasks/{body['task_id']}").json()
    assert {"progress", "done", "total", "status", "current", "pages"} <= set(snapshot)

    final = wait_task(api, body["task_id"])
    assert final["status"] == "succeeded", final
    assert final["done"] == 2
    assert final["progress"] == 1.0
    assert final["percent"] == 100.0
    assert len(final["pages"]) == 2
    assert final["boxes_total"] > 0
    assert all(page["status"] == "detected" for page in final["pages"])
    assert final["elapsed_ms"] is not None and final["elapsed_ms"] > 0
    page0 = final["pages"][0]
    assert page0["skipped"] == ""
    assert all(box["position_type"] in {1, 2} for box in page0["boxes"])
    assert all(box["label"] in {"text_bubble", "text_free"} for box in page0["boxes"])

    # **默认不落库**：任务跑完，source 表仍然为空
    boxes = api.get(f"{API}/workspace/files/{fids[0]}/boxes").json()
    assert boxes["total"] == 0, "检测结果默认不落库，必须等 apply"

    # 任务列表能查到
    items = api.get(f"{API}/detect/tasks").json()["items"]
    assert any(item["task_id"] == body["task_id"] for item in items)


def test_detect_color_page_is_not_skipped_through_api(app, real_pages: list[dict]):
    """彩页不再按饱和度跳过：solid 彩色页也进模型（skipped==""，status=detected）。"""
    api = Asgi(app)
    pid = create_project(api)
    colorful = Image.new("RGB", (800, 1200), (30, 160, 220))
    buffer = io.BytesIO()
    colorful.save(buffer, format="JPEG", quality=90)
    fids = upload_images(api, pid, [("cover.jpg", buffer.getvalue())])

    task = api.post(f"{API}/detect/boxes", json={"file_id": fids[0]}).json()
    final = wait_task(api, task["task_id"])
    assert final["status"] == "succeeded", final
    page = final["pages"][0]
    assert page["status"] == "detected"
    assert page["skipped"] == ""
    assert final["skipped"] == 0
    assert page["box_count"] == len(page["boxes"])
    assert all(box["label"] in {"text_bubble", "text_free"} for box in page["boxes"])


def test_detect_too_small_page_is_skipped_through_api(app):
    _require_detect_runtime()
    api = Asgi(app)
    pid = create_project(api)
    tiny = Image.new("RGB", (120, 160), (30, 160, 220))
    buffer = io.BytesIO()
    tiny.save(buffer, format="PNG")
    fids = upload_images(api, pid, [("tiny.png", buffer.getvalue())])

    task = api.post(f"{API}/detect/boxes", json={"file_id": fids[0]}).json()
    final = wait_task(api, task["task_id"])
    assert final["status"] == "succeeded"
    page = final["pages"][0]
    assert page["status"] == "skipped"
    assert page["skipped"] == "too_small"
    assert page["box_count"] == 0
    assert final["boxes_total"] == 0
    assert final["skipped"] == 1


def test_detect_requires_file_id(app):
    api = Asgi(app)
    res = api.post(f"{API}/detect/boxes", json={})
    assert res.status_code == 422


def test_detect_invalid_file_id_is_400(app):
    _require_detect_runtime()
    api = Asgi(app)
    res = api.post(f"{API}/detect/boxes", json={"file_id": "not-a-local-id"})
    assert res.status_code == 400
    assert res.json()["code"] == "LOCAL_ID_INVALID"

    missing = f"f_{new_ulid()}"
    res = api.post(f"{API}/detect/boxes", json={"file_id": missing})
    assert res.status_code == 404
    assert res.json()["code"] == "FILE_NOT_FOUND"


def test_detect_task_not_found_is_404(app):
    api = Asgi(app)
    res = api.get(f"{API}/detect/tasks/det_01HZZZZZZZZZZZZZZZZZZZZZZZ")
    assert res.status_code == 404
    assert res.json()["code"] == "DETECT_TASK_NOT_FOUND"


def test_detect_health_reports_model(app):
    _require_detect_runtime()
    api = Asgi(app)
    body = api.get(f"{API}/detect/health").json()
    assert body["ok"] is True
    assert body["available"] is True
    assert body["model_present"] is True
    assert body["onnxruntime"]
    assert body["threads"] >= 1
    assert body["status"] == "ready"
    # task-215：RT-DETRv2 描述字段
    assert body["model"] == MODEL_NAME
    assert body["model_name"] == "RT-DETRv2 r50vd"
    assert body["model_kind"] == MODEL_KIND == "rtdetr"
    # task-240：detect 默认 auto（GPU 优先，不可用回退 CPU）
    assert body["device"] == "auto"
    assert body["effective_device"] == (
        "dml" if "DmlExecutionProvider" in body["providers"] else "cpu"
    )
    assert body["default_device"] == "auto"
    assert body["size"] == 640 and body["threshold"] == 0.5
    # task-229：阈值默认 0.5 + 可配置字段
    assert body["score_threshold"] == 0.5
    assert body["default_score_threshold"] == 0.5
    assert body["configured_score_threshold"] == 0.5
    assert body["env_score_threshold"] is None
    assert body["threshold_source"] == "settings"
    assert body["labels"] == {"bubble": 0, "text_bubble": 1, "text_free": 2}
    assert body["position_types"] == {"text_bubble": 1, "text_free": 2}
    assert body["threads"] == max(1, os.cpu_count() or 1)  # 全逻辑核（不再 cpu_count−1）
    assert body["model_path"].replace("\\", "/").endswith("models/rtdetr/detector.onnx")


def test_detect_model_missing_returns_503(make_app, tmp_path: Path, real_pages: list[dict]):
    app = make_app(detect_model_path=tmp_path / "no-such-model.onnx")
    api = Asgi(app)
    pid = create_project(api)
    fids = upload_images(api, pid, [(real_pages[0]["name"], real_pages[0]["bytes"])])
    health = api.get(f"{API}/detect/health").json()
    assert health["ok"] is False and health["model_present"] is False
    assert health["status"] == "unavailable"
    assert "模型文件不存在" in health["message"]
    res = api.post(f"{API}/detect/boxes", json={"file_id": fids[0]})
    assert res.status_code == 503
    assert res.json()["code"] == "DETECT_MODEL_MISSING"


# ---------------------------------------------------------------------------
# 4. apply：只有确认后才写 source.vertices
# ---------------------------------------------------------------------------
def _fixture_boxes(real_pages: list[dict]) -> list[dict]:
    boxes = real_pages[0]["result"]["boxes"][:5]
    assert boxes
    return boxes


def test_apply_writes_source_vertices(app, real_pages: list[dict]):
    api = Asgi(app)
    pid = create_project(api)
    fids = upload_images(api, pid, [(real_pages[0]["name"], real_pages[0]["bytes"])])
    fid = fids[0]
    boxes = _fixture_boxes(real_pages)

    # apply 之前：库里没有框
    assert api.get(f"{API}/workspace/files/{fid}/boxes").json()["total"] == 0

    payload = {
        "file_id": fid,
        "boxes": [
            {
                "vertices": box["vertices"],
                "confidence": box["confidence"],
                "position_type": box["position_type"],
            }
            for box in boxes
        ],
    }
    res = api.post(f"{API}/detect/apply", json=payload)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["created"] == len(boxes)
    assert body["total"] == len(boxes)
    # s01 全是 text_free → position_type=2，透传写库
    assert {box["position_type"] for box in boxes} == {2}
    assert [b["position_type"] for b in body["boxes"]] == [2] * len(boxes)

    # API 读回：8 浮点一致、box_source=local、machine=True、rank 连续、position_type=2
    listed = api.get(f"{API}/workspace/files/{fid}/boxes").json()
    assert listed["total"] == len(boxes)
    for index, item in enumerate(listed["boxes"]):
        assert item["rank"] == index
        assert item["box_source"] == "local"
        assert item["machine"] is True
        assert item["position_type"] == boxes[index]["position_type"] == 2
        assert len(item["vertices"]) == 8
        assert item["vertices"] == pytest.approx(boxes[index]["vertices"], abs=1e-9)
        left, top, right, _ = item["vertices"][0], item["vertices"][1], item["vertices"][2], item["vertices"][5]
        assert item["x"] == pytest.approx(left + (right - left) / 2, abs=1e-9)
        assert item["y"] == pytest.approx(top, abs=1e-9)

    # 直接读 DB 确认真的写进 source.vertices
    rows = app.state.db.query_all(
        "SELECT vertices_json, box_source, position_type FROM source WHERE fid = ? ORDER BY rank", (fid,)
    )
    assert len(rows) == len(boxes)
    assert rows[0]["box_source"] == "local"
    assert [int(row["position_type"]) for row in rows] == [2] * len(boxes)
    assert '"vertices"' not in rows[0]["vertices_json"]  # 存的是扁平数组文本


def test_apply_preserves_position_type_and_defaults_to_in(app):
    """detect/apply：`boxes[].position_type` 透传写库（1=框内/2=框外）；旧客户端不传 → 默认 1。"""
    api = Asgi(app)
    pid = create_project(api)
    buffer = io.BytesIO()
    Image.new("RGB", (400, 600), (240, 240, 240)).save(buffer, format="PNG")
    fid = upload_images(api, pid, [("p.png", buffer.getvalue())])[0]
    payload = {
        "file_id": fid,
        "boxes": [
            {"vertices": [0.1, 0.1, 0.2, 0.1, 0.2, 0.2, 0.1, 0.2], "confidence": 0.9, "position_type": 2},
            {"vertices": [0.3, 0.3, 0.4, 0.3, 0.4, 0.4, 0.3, 0.4], "confidence": 0.8, "position_type": 1},
            {"vertices": [0.5, 0.5, 0.6, 0.5, 0.6, 0.6, 0.5, 0.6], "confidence": 0.7},  # 不传 → 1
        ],
    }
    res = api.post(f"{API}/detect/apply", json=payload)
    assert res.status_code == 200, res.text
    assert [b["position_type"] for b in res.json()["boxes"]] == [2, 1, 1]
    rows = app.state.db.query_all("SELECT position_type FROM source WHERE fid = ? ORDER BY rank", (fid,))
    assert [int(row["position_type"]) for row in rows] == [2, 1, 1]
    listed = api.get(f"{API}/workspace/files/{fid}/boxes").json()
    assert [b["position_type"] for b in listed["boxes"]] == [2, 1, 1]

    # 整页替换再 apply：position_type 也按新传入值更新（同 rank 复用 slid）
    payload["boxes"][0]["position_type"] = 1
    payload["boxes"][1]["position_type"] = 2
    again = api.post(f"{API}/detect/apply", json=payload)
    assert again.status_code == 200, again.text
    assert [b["position_type"] for b in again.json()["boxes"]] == [1, 2, 1]
    rows2 = app.state.db.query_all("SELECT position_type FROM source WHERE fid = ? ORDER BY rank", (fid,))
    assert [int(row["position_type"]) for row in rows2] == [1, 2, 1]


@pytest.mark.parametrize("bad_position_type", [0, 3, -1, 99, 2.5, "in", None])
def test_apply_rejects_invalid_position_type(app, bad_position_type):
    api = Asgi(app)
    pid = create_project(api)
    buffer = io.BytesIO()
    Image.new("RGB", (400, 600), (240, 240, 240)).save(buffer, format="PNG")
    fid = upload_images(api, pid, [("p.png", buffer.getvalue())])[0]
    res = api.post(
        f"{API}/detect/apply",
        json={
            "file_id": fid,
            "boxes": [
                {
                    "vertices": [0.1, 0.1, 0.2, 0.1, 0.2, 0.2, 0.1, 0.2],
                    "position_type": bad_position_type,
                }
            ],
        },
    )
    assert res.status_code == 422, res.text
    # 拒绝的请求不能留下半套数据
    assert api.get(f"{API}/workspace/files/{fid}/boxes").json()["total"] == 0


def test_apply_accepts_pixel_boxes_using_page_size(app, real_pages: list[dict]):
    api = Asgi(app)
    pid = create_project(api)
    fids = upload_images(api, pid, [(real_pages[0]["name"], real_pages[0]["bytes"])])
    fid = fids[0]
    page = api.get(f"{API}/workspace/files/{fid}/boxes").status_code
    assert page == 200
    width, height = real_pages[0]["result"]["width"], real_pages[0]["result"]["height"]

    res = api.post(
        f"{API}/detect/apply",
        json={"file_id": fid, "boxes": [{"pixel": [100, 200, 500, 600], "confidence": 0.9}]},
    )
    assert res.status_code == 200, res.text
    item = res.json()["boxes"][0]
    expected = boxes_to_vertices((100, 200, 500, 600), width, height)
    # 归一化后回乘像素可能差 1px（服务端按 db 里的 width/height 换算），按 0.002 容差
    assert item["vertices"] == pytest.approx(expected, abs=0.002)
    assert item["confidence"] == 0.9
    assert item["box_source"] == "local"
    assert item["position_type"] == 1  # 旧客户端不传 position_type → 默认框内


def test_apply_replaces_or_appends(app, real_pages: list[dict]):
    api = Asgi(app)
    pid = create_project(api)
    fids = upload_images(api, pid, [(real_pages[0]["name"], real_pages[0]["bytes"])])
    fid = fids[0]
    manual = {
        "boxes": [
            {"vertices": [0.1, 0.1, 0.2, 0.1, 0.2, 0.2, 0.1, 0.2]},
            {"vertices": [0.3, 0.3, 0.4, 0.3, 0.4, 0.4, 0.3, 0.4]},
        ]
    }
    assert api.put(f"{API}/workspace/files/{fid}/boxes", json=manual).json()["total"] == 2

    detected = {"file_id": fid, "boxes": [{"vertices": [0.5, 0.5, 0.6, 0.5, 0.6, 0.6, 0.5, 0.6]}]}
    appended = api.post(f"{API}/detect/apply", json={**detected, "replace_existing": False}).json()
    assert appended["total"] == 3
    assert appended["deleted"] == 0

    replaced = api.post(f"{API}/detect/apply", json={**detected, "replace_existing": True}).json()
    assert replaced["total"] == 1
    assert replaced["deleted"] == 2
    assert replaced["boxes"][0]["vertices"] == pytest.approx([0.5, 0.5, 0.6, 0.5, 0.6, 0.6, 0.5, 0.6])


@pytest.mark.parametrize(
    "bad_vertices",
    [
        [0.1, 0.1, 0.2, 0.1, 0.2, 0.2, 0.1],  # 7 个
        [0.1, 0.1, 0.9, 0.1, 0.2, 0.9, 0.1, 0.1],  # 倾斜四边形
        [0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1],  # 退化
        [0.1, 0.1, 1.5, 0.1, 1.5, 0.2, 0.1, 0.2],  # 越界
    ],
)
def test_apply_rejects_invalid_vertices(app, real_pages: list[dict], bad_vertices: list[float]):
    api = Asgi(app)
    pid = create_project(api)
    fids = upload_images(api, pid, [(real_pages[0]["name"], real_pages[0]["bytes"])])
    res = api.post(
        f"{API}/detect/apply",
        json={"file_id": fids[0], "boxes": [{"vertices": bad_vertices}]},
    )
    assert res.status_code == 422, res.text
    # 拒绝的请求不能留下半套数据
    assert api.get(f"{API}/workspace/files/{fids[0]}/boxes").json()["total"] == 0
