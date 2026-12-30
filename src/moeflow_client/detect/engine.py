"""本地框选（RT-DETRv2 · `ogkalu/comic-text-and-bubble-detector`）：Neko 客户端同款文本块检测。

与旧 `comic_det_int8.onnx`（letterbox + 概率 mask 连通域）是**两条完全不同的链路**，这里照
`C:\\msr\\nekoneko-v8-30p-bench\\run_bench.py::run_detector_page` 的实测口径移植：

1. **预处理**：整页 RGB **直接 resize 到 640×640**（`cv2.INTER_LINEAR`，没有 letterbox、没有 pad），
   `float32 * rescale`（`rescale = 1/255 = 0.00392156862745098`），NCHW `[1,3,640,640]`；
2. **输入**：`images` `[1,3,640,640]` float32 + `orig_target_sizes` `[[w,h]]` int64（w/h = 原图像素）；
3. **输出**：`labels` / `boxes` / `scores`，各 300 个 query。`boxes` 已是**原图像素 xyxy**
   （模型内部按 `orig_target_sizes` 映射回原图），不需要自己反算缩放/偏移；
4. **后处理**：`score >= 0.5` 保留（默认阈值；可配 0.05–0.95：`detect_settings.score_threshold` /
   env `MOEFLOW_DETECT_THRESHOLD`；Neko 客户端默认 ~0.5）；`0=bubble` 丢弃（气泡外框不送 OCR）、
   `1=text_bubble` → `position_type=1`（框内）、`2=text_free` → `position_type=2`（框外）。

**跳过逻辑**：只跳过过小页（任一边 < 300px，`too_small`）。**不再按彩页饱和度跳过**
（RT-DETRv2 能检彩页；旧 comic_det 的 `color_page` 跳过已取消）。

线程/设备：默认 `device="cpu"`（Neko 客户端路线），CPU 线程数默认 = `os.cpu_count()`
**全部逻辑核**（不再 cpu_count−1）；正常设置路径设备为 `auto/cpu/dml`（round9：框选移除 NPU；
task-246 移除 cuda），`auto` 只走 DirectML → CPU；不可用/初始化失败回退 CPU 并如实标注
`effective_device` / `device_fallback_reason`。显式 `"npu"` 仅保留为**休眠内部能力**（设置页 / PUT /
旧设置 / auto 都不会传入），`_norm_device` 与 NPU 严格模式代码保留但正常路径不可达。会话只建一次、线程安全复用
（`InferenceSession.run` 线程安全；同一 detector 的所有页线程共享一个已加载 session）。

**CPU 会话关闭线程池自旋**（task-233）：`session.intra_op.allow_spinning=0`。默认 `allow_spinning=1`
时 detect 线程池在两次 Run 之间自旋，会抢随后 CPU OCR 的 P 核（8 页实测 S0 逐页 14.0→10.1s，detect 自身
也从 ~470ms/页 → ~313ms/页）；仅 CPU EP 会话设置（DML 等不动）。默认 24 线程（`cpu_count()`）
在 spin=0 后仍是最优/持平（16/8/4 线程 pipeline 10.1–10.3s vs 24 线程 10.27s），**默认线程数不改**。

模型结果**默认不落库**：本模块只产出框（像素 + 归一化 8 浮点 + position_type/label），
写库由 `POST /local/v1/detect/apply` 或自动化流水线显式触发。
"""

from __future__ import annotations

import io
import math
import os
import threading
import time
from collections.abc import Iterable, Sequence
from pathlib import Path

import numpy as np
from PIL import Image

from .settings import DEFAULT_DEVICE as SETTINGS_DEFAULT_DEVICE
from .settings import (
    DEFAULT_SCORE_THRESHOLD,
    MAX_SCORE_THRESHOLD,
    MIN_SCORE_THRESHOLD,
    available_providers,
    effective_device_for,
    effective_device_from_session_providers,
    provider_chain_for,
)

__all__ = [
    "COLOR_SAT_THRESHOLD",
    "CONNECT_SCALE",
    "DEFAULT_DEVICE",
    "DEFAULT_MODEL_PATH",
    "DEFAULT_SCORE_THRESHOLD",
    "ENV_MODEL",
    "ENV_THRESHOLD",
    "LABEL_BUBBLE",
    "LABEL_NAMES",
    "LABEL_TEXT_BUBBLE",
    "LABEL_TEXT_FREE",
    "MAX_SCORE_THRESHOLD",
    "MIN_AREA",
    "MIN_BOX_PX",
    "MIN_PAGE_SIDE",
    "MIN_SCORE_THRESHOLD",
    "MODEL_ID",
    "MODEL_KIND",
    "MODEL_NAME",
    "MODEL_SHORT_NAME",
    "PAD",
    "POSITION_TYPE_BY_LABEL",
    "RESCALE",
    "SCORE_THRESHOLD",
    "SIZE",
    "STRIDE",
    "THRESHOLD",
    "ComicDetector",
    "boxes_to_vertices",
    "count_labels",
    "default_model_path",
    "env_score_threshold",
    "postprocess_detections",
    "preprocess_image",
    "should_skip",
]

# ---------------------------------------------------------------------------
# 模型 / 输入参数（与 bench `config/benchmark.json` 的 detector 段一致）
# ---------------------------------------------------------------------------
#: 仓库内置模型：`<repo>/models/rtdetr/detector.onnx`（moeflow-client/models/rtdetr/detector.onnx）
DEFAULT_MODEL_PATH = Path(__file__).resolve().parents[3] / "models" / "rtdetr" / "detector.onnx"
ENV_MODEL = "MOEFLOW_DETECT_MODEL"

MODEL_ID = "ogkalu/comic-text-and-bubble-detector"
MODEL_NAME = f"{MODEL_ID} (RT-DETRv2 r50vd)"
MODEL_SHORT_NAME = "RT-DETRv2 r50vd"
MODEL_KIND = "rtdetr"

#: 输入分辨率（正方形；直接 resize，不保持长宽比）
SIZE = 640
#: `1/255`：uint8 → [0,1] float32
RESCALE = 0.00392156862745098
#: 低置信度框丢弃阈值默认值：**0.5**（task-229：对齐 Neko 客户端默认；embed0004 上 >=0.5 恰好 12 框 = Neko 截图）。
#: 旧值 0.3 来自 `nekoneko-v8-30p-bench/config/benchmark.json` 的「尽量不漏」基准配置，不是 Neko App 的口径。
SCORE_THRESHOLD = DEFAULT_SCORE_THRESHOLD
#: 兼容旧名（旧代码/测试 import `THRESHOLD`）——与 `SCORE_THRESHOLD` 同值
THRESHOLD = SCORE_THRESHOLD
#: 环境变量覆盖（合法 0.05–0.95 时优先于 settings；非法/未设 → 用 settings/默认）
ENV_THRESHOLD = "MOEFLOW_DETECT_THRESHOLD"
#: 任一边小于它的页直接跳过（旧逻辑保留，唯一保留的跳过原因）
MIN_PAGE_SIDE = 300
#: 裁回页面后宽/高至少 1px 才保留（旧的 12px 最小框过滤取消，与 bench 的框数对齐）
MIN_BOX_PX = 1.0
#: 引擎直接构造的兜底设备（task-240：产品默认走 settings.DEFAULT_DEVICE = auto，由 app 启动时 apply）
DEFAULT_DEVICE = "cpu"

LABEL_BUBBLE = 0
LABEL_TEXT_BUBBLE = 1
LABEL_TEXT_FREE = 2
LABEL_NAMES: dict[int, str] = {
    LABEL_BUBBLE: "bubble",
    LABEL_TEXT_BUBBLE: "text_bubble",
    LABEL_TEXT_FREE: "text_free",
}
#: 类别 → position_type（1=框内，2=框外）；bubble 不在此表 → 丢弃
POSITION_TYPE_BY_LABEL: dict[int, int] = {LABEL_TEXT_BUBBLE: 1, LABEL_TEXT_FREE: 2}

# ---------------------------------------------------------------------------
# 旧 comic_det_int8 常量：**已停用**，仅保留导出名（避免旧 import 断裂；值已置 0）。
# RT-DETRv2 不用 letterbox（无 stride 对齐 / 无 PAD 填充）、不做 mask 连通域、
# 不做彩页饱和度跳过；不要在新代码里引用这些值做计算。
# ---------------------------------------------------------------------------
STRIDE = 0
PAD = 0
CONNECT_SCALE = 0
MIN_AREA = 0
COLOR_SAT_THRESHOLD = 0.0


def default_model_path() -> Path:
    """默认模型路径（导入期不求值，便于测试/环境变量覆盖）。

    优先级：环境变量 `MOEFLOW_DETECT_MODEL`（显式指定）→ 仓库内置
    `<repo>/models/rtdetr/detector.onnx`。旧 `comic_det_int8.onnx` 不再作为 fallback
    （新引擎跑不了旧模型的输入/输出）。模型不存在时 `available=false`，`describe()`
    里 `model_path` 会如实给出预期路径。
    """
    raw = os.environ.get(ENV_MODEL, "").strip()
    return Path(raw) if raw else DEFAULT_MODEL_PATH


def _valid_score_threshold(value: object) -> float | None:
    """合法阈值（有限数，0.05–0.95）→ float；否则 None（bool 不算数字）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or not (MIN_SCORE_THRESHOLD <= number <= MAX_SCORE_THRESHOLD):
        return None
    return number


def env_score_threshold() -> float | None:
    """`MOEFLOW_DETECT_THRESHOLD` 的合法覆盖值（未设/非法 → None；每次调用实时读 env）。"""
    raw = os.environ.get(ENV_THRESHOLD, "").strip()
    return _valid_score_threshold(raw) if raw else None


def preprocess_image(
    rgb: np.ndarray, *, size: int = SIZE, rescale: float = RESCALE
) -> np.ndarray:
    """整页 RGB（uint8 `HxWx3`）→ RT-DETRv2 输入 `float32 [1,3,size,size]`。

    * resize 到 `size×size`（**直接拉伸，不保持长宽比、不 pad**）——与 bench 一致；
    * 颜色顺序 **RGB**（旧 comic_det 的 RGB→BGR 不再需要）；
    * `/255`（`rescale=1/255`）、NCHW、batch=1、float32 contiguous；
    * resize 优先用 `cv2.INTER_LINEAR`（bench 同款）；缺 cv2 时退回 PIL BILINEAR（结果几乎一致）。
    """
    arr = np.asarray(rgb)
    if arr.ndim == 2:
        arr = np.repeat(arr[:, :, None], 3, axis=2)
    if arr.ndim != 3 or arr.shape[2] < 3:
        raise ValueError(f"preprocess_image 需要 HxWx3 的 RGB 图像，收到 shape={arr.shape}")
    arr = np.ascontiguousarray(arr[:, :, :3])
    if arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    side = int(size)
    resized: np.ndarray | None = None
    try:
        import cv2  # 可选依赖（venv 已装；缺失走 PIL fallback）

        resized = cv2.resize(arr, (side, side), interpolation=cv2.INTER_LINEAR)
    except Exception:  # noqa: BLE001 - 没装 cv2 / 导入异常 → PIL
        resized = None
    if resized is None:
        resized = np.asarray(Image.fromarray(arr).resize((side, side), Image.BILINEAR))
    scaled = resized.astype(np.float32) * np.float32(rescale)
    return np.ascontiguousarray(scaled.transpose(2, 0, 1)[None, ...])


def boxes_to_vertices(box: Iterable[float], width: int, height: int) -> list[float]:
    """像素框 `(x0,y0,x1,y1)` → 归一化 8 浮点 `[l,t, r,t, r,b, l,b]`（裁到 0~1）。"""
    x0, y0, x1, y1 = (float(v) for v in box)
    if width <= 0 or height <= 0:
        return []
    left = min(1.0, max(0.0, x0 / width))
    top = min(1.0, max(0.0, y0 / height))
    right = min(1.0, max(0.0, x1 / width))
    bottom = min(1.0, max(0.0, y1 / height))
    if right - left <= 0 or bottom - top <= 0:
        return []
    return [left, top, right, top, right, bottom, left, bottom]


def should_skip(image: Image.Image) -> str:
    """跳过明显不适合检测的页：返回原因（空串 = 不跳过）。

    只保留**过小页**（任一边 < 300px → `too_small`）。旧 comic_det 的彩页/封面
    饱和度跳过（`color_page`）已取消：RT-DETRv2 能检彩页，不再按颜色过滤。
    """
    width, height = image.size
    if width < MIN_PAGE_SIDE or height < MIN_PAGE_SIDE:
        return "too_small"
    return ""


def count_labels(
    labels: np.ndarray | Sequence[int] | None,
    scores: np.ndarray | Sequence[float] | None,
    *,
    threshold: float = SCORE_THRESHOLD,
) -> dict[str, int]:
    """阈值以上的各类别数量（含会被丢弃的 `bubble`；用于诊断/实测）。

    返回 `{"bubble": n, "text_bubble": n, "text_free": n, "other": n}`；未知 label 归到 `other`。
    """
    counts = {"bubble": 0, "text_bubble": 0, "text_free": 0, "other": 0}
    if labels is None or scores is None:
        return counts
    lab = np.asarray(labels).reshape(-1)
    sc = np.asarray(scores, dtype=np.float64).reshape(-1)
    n = min(lab.size, sc.size)
    for i in range(n):
        score = float(sc[i])
        if not math.isfinite(score) or score < threshold:
            continue
        try:
            label_id = int(lab[i])
        except (TypeError, ValueError):
            counts["other"] += 1
            continue
        name = LABEL_NAMES.get(label_id)
        counts[name if name in counts else "other"] += 1
    return counts


def postprocess_detections(
    labels: np.ndarray | Sequence[int] | None,
    boxes: np.ndarray | Sequence[Sequence[float]] | None,
    scores: np.ndarray | Sequence[float] | None,
    *,
    width: int,
    height: int,
    threshold: float = SCORE_THRESHOLD,
) -> list[dict[str, object]]:
    """RT-DETR 输出 → 文本块 boxes（按 confidence 降序）。

    * `score < threshold` 丢弃；
    * `label=0 (bubble)` 丢弃（不进 `boxes`，不送 OCR）；`1=text_bubble` → `position_type=1`；
      `2=text_free` → `position_type=2`；未知类别丢弃；
    * `boxes` 视为原图像素 `xyxy`（模型已按 `orig_target_sizes` 映射），先裁到页面内、再四舍五入 2 位；
    * 返回每项：`pixel`（`[x0,y0,x1,y1]`，像素）、`vertices`（8 浮点归一化）、
      `confidence`（4 位小数）、`position_type`（1/2）、`label`（`text_bubble`/`text_free`）、`label_id`。
    """
    out: list[dict[str, object]] = []
    if labels is None or boxes is None or scores is None:
        return out
    lab = np.asarray(labels).reshape(-1)
    sc = np.asarray(scores, dtype=np.float64).reshape(-1)
    bx = np.asarray(boxes, dtype=np.float64).reshape(-1, 4)
    n = min(lab.size, sc.size, bx.shape[0])
    page_w, page_h = float(width), float(height)
    if page_w <= 0 or page_h <= 0:
        return out
    for i in range(n):
        score = float(sc[i])
        if not math.isfinite(score) or score < threshold:
            continue
        try:
            label_id = int(lab[i])
        except (TypeError, ValueError):
            continue
        position_type = POSITION_TYPE_BY_LABEL.get(label_id)
        if position_type is None:  # bubble / 未知类别：丢弃
            continue
        x1, x2 = sorted(
            (min(page_w, max(0.0, float(bx[i][0]))), min(page_w, max(0.0, float(bx[i][2]))))
        )
        y1, y2 = sorted(
            (min(page_h, max(0.0, float(bx[i][1]))), min(page_h, max(0.0, float(bx[i][3]))))
        )
        x1, y1, x2, y2 = (round(v, 2) for v in (x1, y1, x2, y2))
        if x2 - x1 < MIN_BOX_PX or y2 - y1 < MIN_BOX_PX:
            continue
        vertices = boxes_to_vertices((x1, y1, x2, y2), width, height)
        if not vertices:
            continue
        out.append(
            {
                "pixel": [x1, y1, x2, y2],
                "vertices": vertices,
                "confidence": round(score, 4),
                "position_type": position_type,
                "label": LABEL_NAMES[label_id],
                "label_id": label_id,
            }
        )
    out.sort(
        key=lambda b: (
            -float(b["confidence"]),
            int(b["label_id"]),
            float(b["pixel"][1]),
            float(b["pixel"][0]),
        )
    )
    return out


class ComicDetector:
    """懒惰加载的 onnxruntime 会话；可直接在同进程多线程里用（`InferenceSession.run` 线程安全）。

    `available` 只在真正跑检测时才要求依赖/模型齐全，**导入本模块不需要
    onnxruntime**（客户端打包缺 onnxruntime 也能启动，接口如实返回不可用）。

    * `device`：默认 `cpu`（Neko 客户端路线）；正常设置路径为 `auto|cpu|dml`（round9 框选移除 NPU；
      task-246 移除 cuda）；`auto` 只按 DirectML → CPU 选择，不会走到 NPU；显式 `"npu"` 仅休眠内部保留；
      不可用/初始化失败 → CPU 兜底并如实标 `effective_device` / `device_fallback_reason`；
    * `threads`：CPU 线程数；`None` → 自动 = `os.cpu_count()`（**全部逻辑核**，旧版 cpu_count−1 已改）；
      task-233 复核：CPU 会话关闭 intra-op 自旋后，24 线程仍最优/持平，未改默认；
    * CPU EP 会话固定 `intra_op.allow_spinning=0`（task-233，`describe()["cpu_allow_spinning"]=False`）；
    * 会话缓存：一个 detector 只建一次 session，`apply_settings` 改了 device/threads 才丢弃重建；
      同一 detector 的并发页共享该 session，不会每页重载；
    * `score_threshold`（`configured_score_threshold`）：低置信度框丢弃阈值，默认 0.5，可配 0.05–0.95；
      env `MOEFLOW_DETECT_THRESHOLD`（合法时）优先于配置；阈值变化不影响 session（只影响后处理）。
    """

    def __init__(
        self,
        model_path: str | Path | None = None,
        *,
        threads: int | None = None,
        device: str = DEFAULT_DEVICE,
        score_threshold: float | None = None,
    ):
        self.model_path = Path(model_path) if model_path else default_model_path()
        cpu = os.cpu_count() or 4
        self.threads = threads if threads is not None else max(1, cpu)
        self.device = self._norm_device(device)
        configured = _valid_score_threshold(score_threshold) if score_threshold is not None else None
        #: 来自 settings / 构造参数的阈值；env `MOEFLOW_DETECT_THRESHOLD` 合法时覆盖它（见 score_threshold 属性）
        self.configured_score_threshold = configured if configured is not None else DEFAULT_SCORE_THRESHOLD
        self._session = None
        self._lock = threading.Lock()
        self._load_ms: float | None = None
        self._inference_count = 0
        #: 实际生效设备（未加载会话时 = 按 available providers 推的预期值）
        self._effective_device: str | None = None
        self._session_providers: list[str] = []
        self._device_fallback_reason: str | None = None

    @staticmethod
    def _norm_device(device: object) -> str:
        # round9：显式 "npu" 仅为休眠内部能力保留；settings 的 DEVICE_IDS / auto / 旧设置都不会传入 npu。
        text = str(device or DEFAULT_DEVICE).strip().lower()
        return text if text in {"auto", "cpu", "dml", "npu"} else DEFAULT_DEVICE

    @property
    def score_threshold(self) -> float:
        """生效阈值：env `MOEFLOW_DETECT_THRESHOLD`（0.05–0.95 合法时）优先，否则用配置/默认 0.5。"""
        env = env_score_threshold()
        return env if env is not None else self.configured_score_threshold

    @property
    def threshold_source(self) -> str:
        """当前阈值来源：`env`（环境变量覆盖）或 `settings`（配置/默认）。"""
        return "env" if env_score_threshold() is not None else "settings"

    def apply_settings(
        self,
        *,
        device: object = DEFAULT_DEVICE,
        threads: int | None = None,
        score_threshold: float | None = None,
    ) -> None:
        """更新 device / CPU 线程数 / 阈值。

        device/threads 变了 → 丢弃旧 session，下次检测按新设置重建（线程安全）；
        `score_threshold`（0.05–0.95；非法忽略）只影响后处理阈值，**不重建 session**；
        传 `None` 表示保持当前配置。
        """
        new_device = self._norm_device(device)
        cpu = os.cpu_count() or 4
        try:
            new_threads = int(threads) if threads is not None else max(1, cpu)
        except (TypeError, ValueError):
            new_threads = max(1, cpu)
        new_threads = max(new_threads, 1)
        candidate_threshold = (
            _valid_score_threshold(score_threshold) if score_threshold is not None else None
        )
        with self._lock:
            changed = new_device != self.device or new_threads != self.threads
            self.device = new_device
            self.threads = new_threads
            if candidate_threshold is not None:
                self.configured_score_threshold = candidate_threshold
            if changed:
                self._session = None
                self._effective_device = None
                self._session_providers = []
                self._device_fallback_reason = None
                self._load_ms = None  # 下次重建时重新计

    def _expected_effective_device(self) -> str:
        if self._effective_device is not None:
            return self._effective_device
        return effective_device_for(self.device, available_providers())

    # -- 能力描述 ----------------------------------------------------------
    def describe(self) -> dict[str, object]:
        model_present = self.model_path.is_file()
        providers = available_providers()
        try:
            import onnxruntime  # 可选依赖，缺失也能启动

            ort_version: str | None = onnxruntime.__version__
        except Exception:  # noqa: BLE001  # pragma: no cover - 打包没带 onnxruntime 才会走到
            ort_version = None
        return {
            "available": bool(model_present and ort_version),
            "model": MODEL_NAME,
            "model_name": MODEL_SHORT_NAME,
            "model_id": MODEL_ID,
            "model_kind": MODEL_KIND,
            "model_present": model_present,
            "model_path": str(self.model_path),
            "onnxruntime": ort_version,
            "cpu_count": os.cpu_count(),
            "threads": self.threads,
            "cpu_allow_spinning": False,
            "device": self.device,
            "default_device": SETTINGS_DEFAULT_DEVICE,
            "effective_device": self._effective_device or effective_device_for(self.device, providers),
            "providers": providers,
            "session_providers": list(self._session_providers),
            "device_fallback_reason": self._device_fallback_reason,
            "size": SIZE,
            "input_size": [SIZE, SIZE],
            "threshold": self.score_threshold,
            "score_threshold": self.score_threshold,
            "default_score_threshold": DEFAULT_SCORE_THRESHOLD,
            "configured_score_threshold": self.configured_score_threshold,
            "env_score_threshold": env_score_threshold(),
            "threshold_source": self.threshold_source,
            "rescale": RESCALE,
            "stride": STRIDE,
            "labels": {name: label_id for label_id, name in LABEL_NAMES.items()},
            "position_types": {
                LABEL_NAMES[label_id]: position_type
                for label_id, position_type in POSITION_TYPE_BY_LABEL.items()
            },
            "loaded": self._session is not None,
            "load_ms": self._load_ms,
            "inference_count": self._inference_count,
        }

    # -- 会话 --------------------------------------------------------------
    def _ensure_session(self):
        if self._session is not None:
            return self._session
        with self._lock:
            if self._session is not None:  # pragma: no cover - 双检
                return self._session
            if not self.model_path.is_file():
                raise FileNotFoundError(f"框选模型不存在: {self.model_path}")
            import onnxruntime as ort

            available = [str(p) for p in ort.get_available_providers()]
            if self.device == "auto":
                candidates = [effective_device_for("auto", available)]
                if candidates[0] != "cpu":
                    candidates.append("cpu")
            elif effective_device_for(self.device, available) == self.device:
                candidates = [self.device, "cpu"]
            else:
                candidates = ["cpu"]
            # 保序去重
            ordered: list[str] = []
            for dev in candidates:
                if dev not in ordered:
                    ordered.append(dev)
            last_exc: Exception | None = None
            for dev in ordered:
                chain = provider_chain_for(dev, available)
                options = ort.SessionOptions()
                options.intra_op_num_threads = max(1, int(self.threads))
                options.inter_op_num_threads = 1
                # bench 同款：顺序执行模式（DML 也要求；CPU 下性能与默认并行模式相当/更稳）
                execution_mode = getattr(ort, "ExecutionMode", None)
                if execution_mode is not None and hasattr(execution_mode, "ORT_SEQUENTIAL"):
                    options.execution_mode = execution_mode.ORT_SEQUENTIAL
                options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                try:  # 日志级别 3=ERROR，避免 ORT 刷屏（fake/mock 可能没有该属性，忽略）
                    options.log_severity_level = 3
                except Exception:  # noqa: BLE001, S110 - 仅日志配置
                    pass
                if chain and chain[0] == "DmlExecutionProvider":
                    try:  # DirectML 要求关闭 memory pattern
                        options.enable_mem_pattern = False
                    except Exception:  # noqa: BLE001, S110 - 仅优化开关
                        pass
                elif chain and chain[0] == "CPUExecutionProvider":
                    try:
                        # task-233：CPU detect 线程池在两次 Run 之间自旋，会抢后续 CPU OCR 的 P 核。
                        # 8 页 お兄ちゃん:8 实测：S0 逐页 14.0→10.1s（-28%），detect 自身也 3.27→2.26s。
                        # 仅 CPU EP 会话设置；DML 等不动（DML 已在上面分支）。
                        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
                    except Exception:  # noqa: BLE001, S110 - 仅优化开关
                        pass
                started = time.perf_counter()
                # task-290（275HX NPU 经验）：device == "npu" 严格模式（MOEFLOW_NPU_STRICT 默认开）——
                # 请求 NPU 但会话实际没落在 NPU EP 上（回退 CPU 或 OpenVINO 内落 CPU/GPU）→ 不返回 CPU 会话冒充 NPU。
                npu_strict = self.device == "npu" and (os.environ.get("MOEFLOW_NPU_STRICT") or "1").strip().lower() not in {"0", "false", "no", "off"}
                try:
                    session = ort.InferenceSession(
                        str(self.model_path), options, providers=chain
                    )
                except Exception as exc:  # noqa: BLE001 - 设备初始化失败 → 尝试下一个候选（CPU 兜底）
                    last_exc = exc
                    continue
                # 防呆：新引擎只认 RT-DETRv2 的 inputs（旧 comic_det 模型会缺 orig_target_sizes）
                try:
                    input_names = [str(item.name) for item in session.get_inputs()]
                except Exception:  # noqa: BLE001 - 测试 mock / 极端运行时
                    input_names = []
                missing = {"images", "orig_target_sizes"} - set(input_names)
                if input_names and missing:
                    raise RuntimeError(
                        "框选模型不是 RT-DETRv2（缺少输入 "
                        f"{sorted(missing)}；实际 inputs={input_names}）。"
                        f"请检查模型路径 / MOEFLOW_DETECT_MODEL: {self.model_path}"
                    )
                actual = (
                    [str(p) for p in session.get_providers()]
                    if hasattr(session, "get_providers")
                    else list(chain)
                )
                effective = effective_device_from_session_providers(actual or chain)
                self._session = session
                self._session_providers = actual or list(chain)
                self._effective_device = effective
                if self.device != "auto" and effective != self.device:
                    self._device_fallback_reason = (
                        f"请求设备 {self.device} 不可用或初始化失败，已回退 {effective}"
                    )
                elif self.device == "auto":
                    self._device_fallback_reason = None
                self._load_ms = round((time.perf_counter() - started) * 1000, 1)
                if npu_strict and effective != "npu":
                    # task-290：显式请求 NPU 但会话没落在 NPU EP 上 → 抛错（默认 strict；MOEFLOW_NPU_STRICT=0 恢复回退）
                    self._session = None
                    self._effective_device = "cpu"  # 如实 cpu（不谎报 npu）
                    self._session_providers = []
                    self._device_fallback_reason = (
                        f"请求 NPU 但 session 实际 providers={actual}（effective={effective}），未在 NPU 上执行（严格模式不回退 CPU）"
                    )[:500]
                    raise RuntimeError(self._device_fallback_reason)
                return self._session
            if last_exc is not None:
                raise last_exc
            raise RuntimeError("无法创建 onnxruntime 会话（providers 均不可用）")  # pragma: no cover

    # -- 检测 --------------------------------------------------------------
    def detect_bytes(self, data: bytes) -> dict[str, object]:
        """检测一页（图片字节）→ `{width, height, skipped, boxes, elapsed_ms, ...}`。

        `boxes[i] = {pixel: [x0,y0,x1,y1], vertices: 8 浮点, confidence, position_type, label, label_id}`；
        `position_type`：1=框内（text_bubble）、2=框外（text_free）；`bubble` 类不返回。
        `skipped` 非空时 `boxes` 为空（目前只有 `too_small`）。**不写库**。
        阈值取 `self.score_threshold`（默认 0.5；settings `score_threshold` / env `MOEFLOW_DETECT_THRESHOLD`）。
        """
        started = time.perf_counter()
        with Image.open(io.BytesIO(data)) as raw:
            image = raw.convert("RGB") if raw.mode != "RGB" else raw.copy()
        width, height = image.size
        threshold = self.score_threshold
        base: dict[str, object] = {
            "width": width,
            "height": height,
            "model": MODEL_NAME,
            "model_kind": MODEL_KIND,
            "threshold": threshold,
        }
        skip_reason = should_skip(image)
        if skip_reason:
            return {
                **base,
                "skipped": skip_reason,
                "boxes": [],
                "label_counts": count_labels(None, None),
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                "effective_device": self._expected_effective_device(),
            }

        session = self._ensure_session()
        tensor = preprocess_image(np.asarray(image))
        outputs = session.run(
            None,
            {
                "images": tensor,
                "orig_target_sizes": np.asarray([[width, height]], dtype=np.int64),
            },
        )
        if len(outputs) < 3:  # pragma: no cover - 模型结构变化才会发生
            raise RuntimeError(f"模型输出数量异常: {len(outputs)}（期望 3: labels/boxes/scores）")
        labels, boxes_raw, scores = outputs[0], outputs[1], outputs[2]
        detections = postprocess_detections(
            labels, boxes_raw, scores, width=width, height=height, threshold=threshold
        )
        counts = count_labels(labels, scores, threshold=threshold)
        self._inference_count += 1
        return {
            **base,
            "skipped": "",
            "boxes": detections,
            "label_counts": counts,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            "effective_device": self._effective_device or self._expected_effective_device(),
        }

    def detect_path(self, path: str | Path) -> dict[str, object]:
        return self.detect_bytes(Path(path).read_bytes())
