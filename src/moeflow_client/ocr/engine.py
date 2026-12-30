"""本地文字识别引擎：**PP-OCRv6 medium**（det + rec），task-216。

流程（面向「文本块裁图」）：

    整页 image_bytes + 文本块 vertices（8 个归一化浮点，或像素 bbox）
      → 从原图裁块（少量 padding，块外不参与）
      → 块内 PP-OCRv6 det 找行框（DB 后处理）
      → 行框透视裁正（竖排高瘦裁图 rot90）
      → rec → 贪心 CTC → 行文字
      → 块内按阅读顺序合并成一条原文（横排自上而下；竖排按列从右到左、列内自上而下）

设计要点（与 task-216 对齐）：
* **两种模式**：`cpu`（默认；`intra_op_num_threads=os.cpu_count()` 自动全核、`inter_op=1`、
  sequential）与 `dml`（DirectML；`ORT_SEQUENTIAL`、`enable_mem_pattern=False`、
  单 session 不并发 Run）。`auto` = 有 DML 用 DML，否则 CPU。
* **无 sleep / 无冷却**：页间、块间都不等待；也不做预热推理。
* **会话缓存**：det/rec 两个 `InferenceSession` 只建一次，进程内单例；设置变化才丢弃重建。
* **惰性**：导入本模块/创建 app 不加载模型、不 import onnxruntime/cv2/pyclipper；
  缺模型/缺依赖时 `describe()["available"]=False`，`recognize_*` 抛 `OcrUnavailableError`。
* **线程安全**：加载用 `_load_lock`；`det + rec` 整段用 `_run_lock` 串行（单 session 不并发 Run）。
* **按框并行（task-228）**：CPU 下 `recognize_blocks` / `recognize_page(blocks=...)` 用 worker 池
  （每 worker 一个独立 det/rec session）动态取块并行；结果按 block 顺序返回，单框失败记 `error`
  继续。`parallel_workers=null` 的 auto：**P 核数 worker × 1 线程，并 pin 到每个 P 核 1 个逻辑 CPU**
  （i7-13700T → 8×1，2.8–3.1s/63 框；16×1 3.79s / 24×1 3.16s / E 核 8×1 16.93s）；
  显式 `parallel_workers=N` → `threads_per_worker = max(1, 预算 // min(N, 预算))`。
  `parallel_workers=1` / 单块 / DML 生效 → 原串行路径（主 session × 全预算）。
  DML 单 session 不并发 Run（且并发 2 个 DML session 在本机 GTX1070 上实测 DXGI device removed）。
* **线程预算（task-228）**：settings 的 `cpu_threads` 现在是「总线程预算」；单 session 时仍是它的
  `intra_op_num_threads`（旧语义兼容）。
* **回退**：请求 dml 但 provider 不可用或初始化失败 → 回退 CPU 并在
  `describe()["device_fallback_reason"]` 记录；`effective_device` 如实反映 cpu。
* **韩语识别（task-235）**：`language="ko"`（`ko` / `ko-KR` / `ko_KR` 等归一）→ **rec** 用
  `v5/korean-mobile-rec`（PP-OCRv5 Korean mobile rec，11,945 字字典含韩文）；det 仍用 medium det。
  其它语言（ja/zh-CN/zh-TW/en/空/未知）→ 原 PP-OCRv6 medium rec。rec session / 字表 / worker 池
  按「rec 变体」隔离缓存（`default` / `korean`）；韩语模型缺失 → 明确 `OcrUnavailableError`，
  **不**静默回退 medium（medium 字典无韩文）。`describe()["rec_models"]` 报两套模型状态。
* 算法对照 `C:\\msr\\nekoneko-v8-30p-bench\\run_bench.py` L481–693（见 `postprocess.py`）。

模型来源：`PaddlePaddle/PP-OCRv6_medium_det_onnx` / `PaddlePaddle/PP-OCRv6_medium_rec_onnx`
（Apache-2.0；见 `models/models.json` 与 `models/licenses/Apache-2.0.txt`）；
韩语 rec：`PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx`（Apache-2.0；见
`models/licenses/korean-ppocrv5-rec-MODEL_CARD.md`）。
模型目录：`MOEFLOW_OCR_MODEL_DIR` → 默认 `<repo>/models/ppocr/medium`（含 `det/inference.onnx`、
`rec/inference.onnx`、`rec/inference.yml`、`v5/korean-mobile-rec/{inference.onnx,inference.yml}`）。
"""

from __future__ import annotations

import importlib
import io
import math
import os
import statistics
import sys
import threading
import time
from pathlib import Path
from typing import Any, Sequence

import numpy as np
from PIL import Image

from . import postprocess as pp
from .settings import (
    CPU_PROVIDER,
    DML_PROVIDER,
    GPU_BATCH_MAX,
    NPU_BATCH,
    NPU_PROVIDERS,
    NPU_WEIGHT_EQUIV,
    NPU_WEIGHT_MAX,
    NPU_WEIGHT_MIN,
    RATIO_SOURCES,
    auto_parallel_workers,
    available_providers,
    cpu_model,
    cpu_pool_specs,
    cpu_topology,
    e_core_hint,
    effective_device_for,
    normalize_allow_e_cores,
    normalize_reserved_p_cores,
    resolve_threads,
    resolve_worker_plan,
    topological_pool_plan,
)
from .settings import _is_core_ultra as _is_core_ultra_cpu
from .settings import cpu_count as _cpu_count

__all__ = [
    "DEFAULT_PADDING_RATIO",
    "DET_BOX_THRESH",
    "DET_MAX_CANDIDATES",
    "DET_MEAN",
    "DET_RESIZE_MULTIPLE",
    "DET_STD",
    "DET_THRESH",
    "DET_UNCLIP_RATIO",
    "ENV_MODEL_DIR",
    "IMAGE_SHAPE",
    "LANGUAGE_TO_REC",
    "MODEL_NAME",
    "MODEL_TIER",
    "LocalOcrEngine",
    "OcrError",
    "OcrInputError",
    "OcrUnavailableError",
    "REC_DEFAULT",
    "REC_KOREAN",
    "REC_VARIANTS",
    "SUPPORTED_LANGUAGES",
    "decode_image_bgr",
    "default_model_dir",
    "get_engine",
    "normalize_language",
    "rec_variant_for_language",
    "reset_engine",
    "resolve_worker_plan",
    "resolve_block_bbox",
]

# ---------------------------------------------------------------------------
# 模型与配置（`config/benchmark.json` ocr 段）
# ---------------------------------------------------------------------------
ENV_MODEL_DIR = "MOEFLOW_OCR_MODEL_DIR"
MODEL_NAME = "PP-OCRv6 medium"
MODEL_TIER = "medium"

#: rec 输入 `image_shape`：`[3, 48, 320]`（高 48；基准宽 320，按行宽动态加宽）
IMAGE_SHAPE = (3, 48, 320)
REC_IMG_H = 48
REC_BASE_W = 320

DET_RESIZE_MULTIPLE = 32
DET_MEAN = (0.485, 0.456, 0.406)
DET_STD = (0.229, 0.224, 0.225)
DET_COLOR_ORDER = "BGR"
DET_THRESH = 0.2
DET_BOX_THRESH = 0.45
DET_UNCLIP_RATIO = 1.4
DET_MAX_CANDIDATES = 3000

#: 块裁图在块 bbox 外扩的 padding 比例（相对块长边；至少 2 px；0 = 不外扩）
DEFAULT_PADDING_RATIO = 0.01
#: 裁剪后（/ 原始块）任一边小于该像素数 → 视为退化块
MIN_BLOCK_SIDE = 2.0

_REC_BATCH_SIZE = 1

#: 按框并行（task-228）：CPU worker 数上限（auto 见 settings.auto_parallel_workers）。
#: * 每 worker 独立 det/rec session（单 session 不并发 Run → 用 session 数换并行度）
#: * 实测 i7-13700T（8P+8E/24T，安静窗口）：1×24 74.6s；16×1 3.79s；24×1 3.16s；8×1 3.40s；
#:   P 物理核 8×1 3.12s；E 核 8×1 16.93s → auto = P 核数 × 1 线程（pin 每 P 核 1 逻辑，≈2.8–3.1s）。
#:   16×1 RSS ≈ 3.7GB（+主 session 0.36GB），24×1 ≈ 5.6GB，8×1 ≈ 1.9GB。
#: * DML 生效时强制 1 worker（单 session 不并发 Run；并发 2 个 DML session 实测会 DXGI device removed）。
_MAX_AUTO_WORKERS = 16


def _run_one_block(
    engine: "LocalOcrEngine",
    entry: tuple[int, np.ndarray, tuple[int, int], float],
    results: list[dict[str, Any] | None],
    started: float,
    call_kwargs: dict[str, Any],
    default_variant: str = "default",
) -> None:
    """task-280：CPU 池 worker 处理单块（模块级函数：不依赖闭包变量，异常只影响该块）。"""
    try:
        result = engine._recognize_bgr(
            entry[1],
            origin=entry[2],
            started=started,
            extra_timings={"decode_crop_ms": entry[3]},
            **call_kwargs,
        )
    except Exception as exc:  # noqa: BLE001 - 单框失败不影响其它框
        results[entry[0]] = engine._block_error_result(
            entry[0], f"{type(exc).__name__}: {exc}", rec_variant=default_variant
        )
        return
    result["block_index"] = entry[0]
    results[entry[0]] = result


def _norm_reserved_p_cores(value: Any) -> int:
    """task-280：保留 P 核数（None/非法 → 0；上限按本机 P 核数夹回）。"""
    if value is None or isinstance(value, bool):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    topo = cpu_topology()
    p_n = len(topo.get("p_physical_cpus") or []) if topo else 0
    e_n = len(topo.get("e_physical_cpus") or []) if topo else 0
    return normalize_reserved_p_cores(parsed, p_n, e_n)

# ---------------------------------------------------------------------------
# 原文语言 → rec 模型（task-235）
# ---------------------------------------------------------------------------
REC_DEFAULT = "default"
REC_KOREAN = "korean"
REC_VARIANTS = (REC_DEFAULT, REC_KOREAN)
#: 可选原文语言（项目 `source_language` 的规范码）：`ko` → korean rec；其余 → default medium rec。
SUPPORTED_LANGUAGES = ("ja", "zh-CN", "zh-TW", "en", "ko")
LANGUAGE_TO_REC: dict[str, str] = {
    "ja": REC_DEFAULT,
    "zh-CN": REC_DEFAULT,
    "zh-TW": REC_DEFAULT,
    "en": REC_DEFAULT,
    "ko": REC_KOREAN,
}
REC_MODEL_SPECS: dict[str, dict[str, Any]] = {
    REC_DEFAULT: {
        "language": "ja/zh-CN/zh-TW/en",
        "languages": ("ja", "zh-CN", "zh-TW", "en"),
        "model_name": "PP-OCRv6 medium rec",
        "directory": ("rec",),
    },
    REC_KOREAN: {
        "language": "ko",
        "languages": ("ko",),
        "model_name": "PP-OCRv5 Korean mobile rec",
        "directory": ("v5", "korean-mobile-rec"),
    },
}


def normalize_language(language: Any) -> str | None:
    """原文语言码归一（task-235）：大小写/下划线不敏感；`ko` / `ko-KR` / `ko_KR` / `korean` → `"ko"`。

    None / 空串 → None；其它返回小写连字符形式（如 `ja`、`zh-cn`、`en`）。
    调用方按 `rec_variant_for_language()` 决定 rec 模型：只有 `ko` 走 Korean rec。
    """
    if language is None:
        return None
    text = str(language).strip().lower().replace("_", "-")
    if not text:
        return None
    if text in {"ko", "kor", "korean"} or text.startswith("ko-"):
        return "ko"
    return text


def rec_variant_for_language(language: Any = None) -> str:
    """`language` → rec 变体 id：`"korean"`（ko*）或 `"default"`（其余，含 None/空/未知）。"""
    return REC_KOREAN if normalize_language(language) == "ko" else REC_DEFAULT


def _norm_rec_variant(variant: Any) -> str:
    text = str(variant or REC_DEFAULT).strip().lower()
    return text if text in REC_VARIANTS else REC_DEFAULT


def default_model_dir() -> Path:
    """模型目录：`MOEFLOW_OCR_MODEL_DIR` → `<repo>/models/ppocr/medium`（导入期不求值）。"""
    raw = os.environ.get(ENV_MODEL_DIR, "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parents[3] / "models" / "ppocr" / "medium"


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------
class OcrError(RuntimeError):
    """OCR 通用错误（推理失败 / 会话创建失败等）。"""


class OcrUnavailableError(OcrError):
    """模型文件或运行依赖缺失（`describe()["available"] == False`）。"""

    def __init__(self, message: str, *, reason: str = ""):
        super().__init__(message)
        self.reason = reason or message


class OcrInputError(OcrError, ValueError):
    """输入非法：vertices/bbox 退化、图片无法解码、裁剪过小等。"""


# ---------------------------------------------------------------------------
# 依赖检查（不 import 重模块也可调用；只查是否可 import）
# ---------------------------------------------------------------------------
_DEP_MODULES = ("numpy", "cv2", "yaml", "pyclipper", "onnxruntime", "PIL")


def _missing_dependencies() -> list[str]:
    missing: list[str] = []
    for name in _DEP_MODULES:
        try:
            importlib.import_module(name)
        except Exception:  # noqa: BLE001 - 缺依赖是预期状态（available=false）
            missing.append(name)
    return missing


def _onnxruntime_version() -> str | None:
    try:
        import onnxruntime as ort  # noqa: PLC0415

        return str(getattr(ort, "__version__", "")) or None
    except Exception:  # noqa: BLE001
        return None


def _norm_threads(threads: Any) -> int | None:
    """None = 自动全核；显式值夹到 1..cpu_count；非法 → None。"""
    if threads is None or isinstance(threads, bool):
        return None
    try:
        value = int(threads)
    except (TypeError, ValueError):
        return None
    cores = _cpu_count()
    return max(1, min(value, cores))


def _norm_parallel_workers(value: Any) -> int | None:
    """None = auto（settings.auto_parallel_workers）；显式值夹到 1..cpu_count；非法 → None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return max(1, min(parsed, _cpu_count()))


def _norm_hybrid_ratio(value: Any) -> float:
    """task-244：hybrid_ratio 夹到 1.0..20.0，四舍五入到 0.5 步长；非法 → 3.5。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 3.5
    number = float(value)
    if not math.isfinite(number):
        return 3.5
    number = max(1.0, min(20.0, number))
    return round(number * 2.0) / 2.0


# ---------------------------------------------------------------------------
# task-238：DML 批量化（同宽 rec batch + 同尺寸 det batch；仅 DML 路径，默认开）
#   * rec：`w = max(320, ceil(48*ratio))`；**只把 w 完全相同的行**放同一 batch（不能 padding 混批：
#     rec 模型对右侧 padding 敏感，实测 `目次`→`日次`）；每个样本用自己的有效 T 帧解码；
#   * det：按 engine resize 后的 `(rh, rw)`（32 倍数）同尺寸分组 batch；
#   * B≤32 + 输入/输出张量字节上限；超限降 B/单条；`MOEFLOW_OCR_DML_BATCH=0` 可整开关关闭。
# ---------------------------------------------------------------------------
DML_BATCH_MAX = 32
DML_BATCH_MAX_INPUT_BYTES = 64 * 1024 * 1024
DML_BATCH_MAX_OUTPUT_BYTES = 128 * 1024 * 1024
ENV_DML_BATCH = "MOEFLOW_OCR_DML_BATCH"
_DML_REC_TLS = threading.local()
#: task-280：apply_settings 哨兵 —— 不传 = 保持原值（主 session / 独立 worker 调 apply_settings 不带核策略）
_KEEP: Any = object()


def _dml_batch_enabled(explicit: Any = None) -> bool:
    """DML 批量化开关：显式值优先；否则 `MOEFLOW_OCR_DML_BATCH`（默认 1=开）。"""
    if explicit is not None:
        return bool(explicit)
    raw = os.environ.get(ENV_DML_BATCH, "1").strip().lower()
    return raw not in {"0", "false", "off", "no"}


def _dml_rec_T(width: int) -> int:
    """rec 输出时间步数 T 与输入宽 w 的关系（PP-OCRv6 medium rec：T=(w+3)//8）。

    实测：320→40、321→40、333→42、340→42、384→48、512→64、729→91、735→92、819→102。
    """
    return max(1, (int(width) + 3) // 8)


def _dml_batch_max(width: int, num_classes: int) -> int:
    """同宽 rec 一批最多多少条：B≤32，且输入/输出张量字节数不超上限（超限降 B；至少 1 条）。"""
    w = max(1, int(width))
    t = _dml_rec_T(w)
    per_in = 3 * REC_IMG_H * w * 4
    per_out = t * max(1, int(num_classes)) * 4
    lim = DML_BATCH_MAX
    lim = min(lim, max(1, DML_BATCH_MAX_INPUT_BYTES // per_in))
    lim = min(lim, max(1, DML_BATCH_MAX_OUTPUT_BYTES // per_out))
    return max(1, int(lim))


def _dml_rec_chunks(widths: Sequence[int], num_classes: int) -> list[list[int]]:
    """按 rec 输入宽度**精确**分组（不同宽绝不混批），每组按 `_dml_batch_max` 切块；返回原行下标。"""
    groups: dict[int, list[int]] = {}
    for i, w in enumerate(widths):
        groups.setdefault(int(w), []).append(i)
    chunks: list[list[int]] = []
    for w, idxs in groups.items():
        lim = _dml_batch_max(w, num_classes)
        for s in range(0, len(idxs), lim):
            chunks.append(idxs[s:s + lim])
    return chunks


def _dml_det_groups(sizes: Sequence[tuple[int, int]]) -> list[list[int]]:
    """det 同尺寸（32 倍数 `(rh, rw)`）分组；保持首次出现顺序；返回原块下标列表。"""
    groups: dict[tuple[int, int], list[int]] = {}
    for i, size in enumerate(sizes):
        groups.setdefault((int(size[0]), int(size[1])), []).append(i)
    return list(groups.values())


def _dml_decode_rec_batch(
    rec_out: np.ndarray, lengths: Sequence[int], characters: Sequence[str]
) -> list[tuple[str, float]]:
    """同宽 rec batch 输出 `[B, T_max, C]` → 每个样本按自己的有效帧数 T 解码（不用 T_max 共享长度）。"""
    tmax = int(rec_out.shape[1]) if rec_out.ndim == 3 else 0
    out: list[tuple[str, float]] = []
    for k, length in enumerate(lengths):
        frames = max(0, min(int(length), tmax))
        text, confidence = pp.ctc_decode(rec_out[k, :frames], characters)
        out.append((text, float(confidence)))
    return out


def _pin_current_thread(cpu: int) -> bool:
    """Windows：把**当前线程**固定到一个逻辑 CPU（task-228 auto=P 核 pin；失败只影响性能）。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenThread.restype = wintypes.HANDLE
        kernel32.SetThreadAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
        kernel32.SetThreadAffinityMask.restype = ctypes.c_size_t
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenThread(0x0060, False, int(threading.get_native_id()))
        if not handle:
            return False
        try:
            ok = kernel32.SetThreadAffinityMask(handle, ctypes.c_size_t(1 << int(cpu)))
        finally:
            kernel32.CloseHandle(handle)
        return bool(ok)
    except Exception:  # noqa: BLE001 - 亲和性设置失败只影响性能，不影响正确性
        return False


# ---------------------------------------------------------------------------
# 图片解码 / 块裁图
# ---------------------------------------------------------------------------
def decode_image_bgr(image_bytes: bytes) -> np.ndarray:
    """整页图片 bytes → BGR uint8 `(H, W, 3)`（PIL 解码，RGB→BGR）。"""
    if not isinstance(image_bytes, (bytes, bytearray, memoryview)):
        raise OcrInputError(f"image_bytes 必须是 bytes，收到 {type(image_bytes).__name__}")
    data = bytes(image_bytes)
    if not data:
        raise OcrInputError("image_bytes 为空")
    try:
        with Image.open(io.BytesIO(data)) as raw:
            rgb = raw.convert("RGB")
            arr = np.asarray(rgb)
    except Exception as exc:  # noqa: BLE001 - 非法图片字节 → 输入错误
        raise OcrInputError(f"无法解码图片: {type(exc).__name__}: {exc}") from exc
    if arr.ndim != 3 or arr.shape[2] != 3:
        raise OcrInputError(f"图片解码结果不是 3 通道: shape={arr.shape}")
    return np.ascontiguousarray(arr[:, :, ::-1])


def _as_float_array(value: Any, name: str) -> np.ndarray:
    try:
        arr = np.asarray(value, dtype=np.float64)
    except Exception as exc:  # noqa: BLE001
        raise OcrInputError(f"{name} 必须是数字数组: {exc}") from exc
    if arr.size == 0:
        raise OcrInputError(f"{name} 为空")
    if not np.all(np.isfinite(arr)):
        raise OcrInputError(f"{name} 含 NaN/Inf")
    return arr


def resolve_block_bbox(
    width: int,
    height: int,
    vertices: Any = None,
    *,
    bbox_px: Any = None,
    padding: float = DEFAULT_PADDING_RATIO,
) -> list[int]:
    """把文本块坐标解析成整页像素 bbox `[x0,y0,x1,y1]`（含 padding、已 clamp 到页面内）。

    坐标制式：
    * `vertices` 为 **8 个浮点**（归一化 0..1，`[x1,y1,x2,y2,x3,y3,x4,y4]`，任意四角顺序）
      或 **4 对 `[[x,y], ...]`**（归一化）→ 取 poly bbox；
    * `vertices` 为 **4 个数字** → **整页像素 bbox `[x0,y0,x1,y1]`**；
    * `bbox_px=[x0,y0,x1,y1]` → 整页像素 bbox（与 vertices 二选一；同时给时 bbox_px 优先）。

    `padding` 是相对块长边的比例（默认 0.01，至少 2px）；外扩后再 clamp 到页面。
    退化 / 越界归一化 / 过小 → `OcrInputError`。
    """
    width = int(width)
    height = int(height)
    if width < 2 or height < 2:
        raise OcrInputError(f"页面尺寸过小: {width}x{height}")

    def _finish(x0: float, y0: float, x1: float, y1: float) -> list[int]:
        x0, x1 = (x0, x1) if x0 <= x1 else (x1, x0)
        y0, y1 = (y0, y1) if y0 <= y1 else (y1, y0)
        x0 = max(0.0, min(float(width), x0))
        x1 = max(0.0, min(float(width), x1))
        y0 = max(0.0, min(float(height), y0))
        y1 = max(0.0, min(float(height), y1))
        if x1 - x0 < MIN_BLOCK_SIDE or y1 - y0 < MIN_BLOCK_SIDE:
            raise OcrInputError(
                f"文本块过小或退化: bbox=[{x0:.1f},{y0:.1f},{x1:.1f},{y1:.1f}]（至少 {MIN_BLOCK_SIDE:g}px）"
            )
        if padding and float(padding) > 0:
            pad = max(2.0, float(padding) * max(x1 - x0, y1 - y0))
            x0 -= pad
            y0 -= pad
            x1 += pad
            y1 += pad
        ix0 = max(0, int(math.floor(x0)))
        iy0 = max(0, int(math.floor(y0)))
        ix1 = min(width, int(math.ceil(x1)))
        iy1 = min(height, int(math.ceil(y1)))
        if ix1 - ix0 < int(math.ceil(MIN_BLOCK_SIDE)) or iy1 - iy0 < int(math.ceil(MIN_BLOCK_SIDE)):
            raise OcrInputError(
                f"文本块过小: bbox=[{ix0},{iy0},{ix1},{iy1}]（至少 {MIN_BLOCK_SIDE:g}px）"
            )
        return [ix0, iy0, ix1, iy1]

    if bbox_px is not None:
        arr = _as_float_array(bbox_px, "bbox_px")
        if arr.size != 4:
            raise OcrInputError(f"bbox_px 必须是 4 个数字 [x0,y0,x1,y1]，收到 {arr.size} 个")
        flat = arr.reshape(-1)
        return _finish(float(flat[0]), float(flat[1]), float(flat[2]), float(flat[3]))

    if vertices is None:
        raise OcrInputError(
            "必须提供 vertices（8 个归一化浮点 / 4 对归一化坐标）或 bbox_px=[x0,y0,x1,y1]"
        )
    arr = _as_float_array(vertices, "vertices")
    if arr.ndim == 2 and arr.shape[1] == 2:
        if arr.shape[0] != 4:
            raise OcrInputError(f"vertices 点对必须是 4 个 [x,y]，收到 {arr.shape[0]} 个")
        flat = arr.reshape(-1)
        is_normalized = True
    elif arr.ndim == 1 and arr.size == 8:
        flat = arr
        is_normalized = True
    elif arr.ndim == 1 and arr.size == 4:
        flat = arr
        is_normalized = False
    elif arr.ndim == 2 and arr.size == 8:
        flat = arr.reshape(-1)
        is_normalized = True
    else:
        raise OcrInputError(
            f"vertices 形状非法: shape={arr.shape}（支持 8 个归一化浮点、4 对 [x,y] 或 4 个像素数字）"
        )

    if is_normalized:
        if float(flat.min()) < -0.01 or float(flat.max()) > 1.01:
            raise OcrInputError(
                "8 个 float / 4 对坐标的 vertices 必须是 0..1 归一化坐标；"
                "像素框请传 4 个数字 [x0,y0,x1,y1] 或 bbox_px="
            )
        xs = np.clip(flat[0::2], 0.0, 1.0) * width
        ys = np.clip(flat[1::2], 0.0, 1.0) * height
        return _finish(float(xs.min()), float(ys.min()), float(xs.max()), float(ys.max()))

    # 4 个数字 = 整页像素 bbox
    if float(flat.min()) >= 0.0 and float(flat.max()) <= 1.0:
        raise OcrInputError(
            "4 个数字按整页像素 bbox 解释，但全部在 0~1（看起来是归一化坐标）；"
            "归一化请传 8 个 float 或 4 对 [x,y]"
        )
    return _finish(float(flat[0]), float(flat[1]), float(flat[2]), float(flat[3]))


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------
class LocalOcrEngine:
    """PP-OCRv6 medium det+rec 本地引擎（惰性加载、会话缓存、线程安全、无 sleep）。"""

    def __init__(
        self,
        model_dir: str | Path | None = None,
        *,
        device: str = "cpu",
        threads: int | None = None,
        filter_ruby: bool = True,
        parallel_workers: int | None = None,
        dml_batch: bool | None = None,
        hybrid_ratio: float = 3.5,
        cpu_reserved_p_cores: int | None = None,
        allow_e_cores: bool = False,
        npu_weight: float | None = None,
        ratio_source: str = "default",
        npu_enabled: bool = True,
    ):
        self.model_dir = Path(model_dir).expanduser() if model_dir else default_model_dir()
        self._state_lock = threading.RLock()
        self._load_lock = threading.Lock()
        self._run_lock = threading.Lock()
        #: 按框并行（task-228）：worker 池（每 worker 一个独立 session 的 LocalOcrEngine）
        self._pool_lock = threading.Lock()
        self._pool: list[LocalOcrEngine] = []
        self._pool_threads: int | None = None
        self._device = self._norm_device(device)
        self._cpu_threads = _norm_threads(threads)
        #: 并发 worker 上限（None = auto；1 = 串行旧行为）
        self._parallel_workers = _norm_parallel_workers(parallel_workers)
        #: task-280：CPU 核心参与策略（保留 P 核数 / 是否加入 E 核池）
        self._cpu_reserved_p_cores = _norm_reserved_p_cores(cpu_reserved_p_cores)
        self._allow_e_cores = bool(allow_e_cores) if isinstance(allow_e_cores, bool) else normalize_allow_e_cores(allow_e_cores)
        #: task-280（21:1x）：NPU 等效权重（默认 2.0 = ≈2 个大核；用户/测试结果可覆盖）+ 权重来源
        self._npu_weight = (
            float(max(NPU_WEIGHT_MIN, min(NPU_WEIGHT_MAX, float(npu_weight))))
            if isinstance(npu_weight, (int, float)) and not isinstance(npu_weight, bool)
            else NPU_WEIGHT_EQUIV
        )
        self._ratio_source = ratio_source if ratio_source in RATIO_SOURCES else "default"
        #: task-73：hybrid NPU 池/权重开关（默认 true = 旧行为；关闭只停用池/权重，不影响安装/探测）
        self._npu_enabled = npu_enabled if isinstance(npu_enabled, bool) else True
        #: DML 批量化（task-238）：仅对 dml 生效的串行路径；None → env（默认开）
        self._dml_batch = _dml_batch_enabled(dml_batch)
        #: hybrid（task-240）：GPU:CPU 按块数 = ratio:1（1..20，默认 3.5；GPU 份额 ratio/(1+ratio)）
        self._hybrid_ratio = _norm_hybrid_ratio(hybrid_ratio)
        #: task-280：最近一次调度的池统计（池→领取/处理块数；仅观测用）
        self._last_schedule: dict[str, Any] | None = None
        #: 注音行过滤（task-225）：默认开；settings 可关
        self._filter_ruby = bool(filter_ruby)
        self._det_session: Any = None
        #: rec 变体 → session / 输入名 / 字表 / 加载耗时（task-235：default 与 korean 分别缓存）
        self._rec_sessions: dict[str, Any] = {}
        self._rec_inputs: dict[str, str] = {}
        self._characters_by_variant: dict[str, list[str]] = {}
        self._rec_load_ms_by_variant: dict[str, float] = {}
        self._last_rec_variant: str | None = None
        self._det_input = "x"
        self._effective_device: str | None = None
        self._session_providers: list[str] = []
        self._device_fallback_reason: str | None = None
        self._load_ms: float | None = None
        self._det_load_ms: float | None = None
        self._rec_load_ms: float | None = None
        self._inference_count = 0
        self._last_elapsed_ms: float | None = None
        self._last_error: str | None = None

    # -- 设置 --------------------------------------------------------------
    @staticmethod
    def _norm_device(device: object) -> str:
        text = str(device or "cpu").strip().lower()
        if text == "auto":
            text = "hybrid"  # task-240：旧 auto 兼容映射为 hybrid
        # task-290（275HX NPU 经验）：显式 "npu" → 单 NPU（OpenVINO/QNN EP，device_type=NPU）；非法值仍回落 cpu
        return text if text in {"cpu", "dml", "hybrid", "npu"} else "cpu"

    @property
    def threads(self) -> int:
        """生效的 CPU 线程数（`cpu_threads=null` → os.cpu_count() 全核）。"""
        return resolve_threads(self._cpu_threads, _cpu_count())

    def apply_settings(
        self,
        *,
        device: object = "cpu",
        threads: int | None = None,
        filter_ruby: bool = True,
        parallel_workers: int | None = None,
        hybrid_ratio: float | None = None,
        cpu_reserved_p_cores: int | None | object = _KEEP,
        allow_e_cores: bool | object = _KEEP,
        npu_weight: float | None | object = _KEEP,
        ratio_source: str | object = _KEEP,
        npu_enabled: bool | object = _KEEP,
    ) -> None:
        """更新 device / CPU 线程预算 / 并行 workers / 注音过滤 / 核策略（线程安全）。

        设置不变时**不会**清会话；**不 sleep**。DML 的会话创建在下次调用时发生。
        与 `_ensure_sessions` 同序取 `_load_lock` → `_state_lock`：若正赶上首次加载，
        会等加载完成后再丢弃旧会话，避免旧设备的会话在设置变更后被缓存。
        `filter_ruby`（task-225，默认开）只是后处理开关，变化**不会**清会话。
        `parallel_workers`（task-228）或 `threads`（每 worker 线程数随预算变）变化 → 丢弃 worker 池
        （下次按框并行时重建；主 session 也随 threads/device 变化丢弃）。
        `cpu_reserved_p_cores` / `allow_e_cores`（task-280）：不传 = 保持原值（兼容旧调用）；
        变化 → 丢弃 worker 池（主 session 不动）。
        `npu_enabled`（task-73）：不传 = 保持原值；只影响 hybrid 池计划/权重，不清会话。
        """
        keep_reserved = cpu_reserved_p_cores is _KEEP
        keep_allow_e = allow_e_cores is _KEEP
        keep_npu_w = npu_weight is _KEEP
        keep_ratio_src = ratio_source is _KEEP
        keep_npu_switch = npu_enabled is _KEEP
        new_device = self._norm_device(device)
        new_threads = _norm_threads(threads)
        new_filter = bool(filter_ruby)
        new_workers = _norm_parallel_workers(parallel_workers)
        new_ratio = self._hybrid_ratio if hybrid_ratio is None else _norm_hybrid_ratio(hybrid_ratio)
        new_reserved = (
            self._cpu_reserved_p_cores if keep_reserved else _norm_reserved_p_cores(cpu_reserved_p_cores)
        )
        new_allow_e = (
            self._allow_e_cores
            if keep_allow_e
            else (bool(allow_e_cores) if isinstance(allow_e_cores, bool) else normalize_allow_e_cores(allow_e_cores))
        )
        new_npu_w = (
            self._npu_weight
            if keep_npu_w
            else (
                float(max(NPU_WEIGHT_MIN, min(NPU_WEIGHT_MAX, float(npu_weight))))
                if isinstance(npu_weight, (int, float)) and not isinstance(npu_weight, bool)
                else self._npu_weight
            )
        )
        new_ratio_src = (
            self._ratio_source
            if keep_ratio_src
            else (ratio_source if ratio_source in RATIO_SOURCES else self._ratio_source)
        )
        new_npu_switch = (
            self._npu_enabled if keep_npu_switch else (npu_enabled if isinstance(npu_enabled, bool) else self._npu_enabled)
        )
        with self._load_lock:
            with self._state_lock:
                filter_changed = new_filter != self._filter_ruby
                session_changed = (
                    new_device != self._device or new_threads != self._cpu_threads
                )
                pool_changed = (
                    new_workers != self._parallel_workers
                    or new_reserved != self._cpu_reserved_p_cores
                    or new_allow_e != self._allow_e_cores
                )
                ratio_changed = new_ratio != self._hybrid_ratio
                weights_changed = (
                    new_npu_w != self._npu_weight
                    or new_ratio_src != self._ratio_source
                    or new_npu_switch != self._npu_enabled
                )
                if not (session_changed or filter_changed or pool_changed or ratio_changed or weights_changed):
                    return
                self._filter_ruby = new_filter
                self._parallel_workers = new_workers
                self._hybrid_ratio = new_ratio
                self._cpu_reserved_p_cores = new_reserved
                self._allow_e_cores = new_allow_e
                self._npu_weight = new_npu_w
                self._ratio_source = new_ratio_src
                self._npu_enabled = new_npu_switch
                if session_changed:
                    self._device = new_device
                    self._cpu_threads = new_threads
                    self._drop_sessions_locked()
                if session_changed or pool_changed:
                    self._drop_pool_locked()
                elif filter_changed:
                    self._set_pool_filter_locked(new_filter)

    def _drop_pool_locked(self) -> None:
        """丢弃 worker 池（调用方已持 `_state_lock`；等正在进行的 recognize_blocks 结束）。"""
        with self._pool_lock:
            workers = self._pool
            self._pool = []
            self._pool_threads = None
        for worker in workers:
            try:
                worker.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响主引擎
                pass

    def _set_pool_filter_locked(self, filter_ruby: bool) -> None:
        """filter_ruby 变化时同步已加载的 worker（不清 session；task-225 约定）。"""
        with self._pool_lock:
            for worker in self._pool:
                with worker._state_lock:
                    worker._filter_ruby = bool(filter_ruby)

    def _drop_sessions_locked(self) -> None:
        self._det_session = None
        self._rec_sessions = {}
        self._rec_inputs = {}
        self._characters_by_variant = {}
        self._rec_load_ms_by_variant = {}
        self._last_rec_variant = None
        self._det_input = "x"
        self._effective_device = None
        self._session_providers = []
        self._device_fallback_reason = None
        self._load_ms = None
        self._det_load_ms = None
        self._rec_load_ms = None
        self._last_error = None

    def close(self) -> None:
        """丢弃会话（释放内存；下次调用再惰性加载）。"""
        with self._state_lock:
            self._drop_sessions_locked()
            self._drop_pool_locked()

    # -- 能力描述 ----------------------------------------------------------
    def model_paths(self) -> dict[str, Path]:
        """det + default rec 的路径（保持旧契约；korean 见 `rec_model_paths`）。"""
        rec = self.rec_model_paths(REC_DEFAULT)
        return {"det": self.model_dir / "det" / "inference.onnx", **rec}

    def rec_model_paths(self, variant: str = REC_DEFAULT) -> dict[str, Path]:
        """rec 变体路径：default → `rec/`；korean → `v5/korean-mobile-rec/`。"""
        spec = REC_MODEL_SPECS[_norm_rec_variant(variant)]
        folder = self.model_dir.joinpath(*spec["directory"])
        return {"rec": folder / "inference.onnx", "rec_config": folder / "inference.yml"}

    def missing_rec_model_files(self, variant: str = REC_DEFAULT) -> list[str]:
        return [
            name
            for name, path in self.rec_model_paths(variant).items()
            if not path.is_file()
        ]

    def missing_model_files(self) -> list[str]:
        """整体可用性只看 det + default rec（Korean 缺失不影响默认模型可用）。"""
        return [name for name, path in self.model_paths().items() if not path.is_file()]

    def describe(self) -> dict[str, Any]:
        """健康检查/UI 用能力描述（如实报告；不加载会话、不触发推理）。"""
        paths = self.model_paths()
        missing_models = [name for name, path in paths.items() if not path.is_file()]
        missing_deps = _missing_dependencies()
        ort_version = _onnxruntime_version()
        providers = available_providers()
        # task-290：请求 device=="npu" 时，若独立 NPU 运行库目录里装了 onnxruntime-openvino（+ openvino 运行库
        # 且 OpenVINO 运行时列出 NPU 设备），providers 报「NPU 运行库里的 providers」（否则 describe 一直按
        # venv DirectML 版的 providers 判 npu 不可用 → effective 预期值错）。不修改全局 sys.modules（describe 不切换 ORT）。
        try:
            if self._device == "npu" and not any(p in providers for p in NPU_PROVIDERS):
                from . import npu as npu_mod  # noqa: PLC0415

                info = npu_mod.probe(cpumodel=cpu_model() or "", include_pnp=False)
                if info.get("available") and info.get("npu_usable") and isinstance(info.get("ort"), dict):
                    providers = list(info["ort"].get("providers") or providers)
                    ort_version = str(info["ort"].get("version") or ort_version)
        except Exception:  # noqa: BLE001
            pass
        cores = _cpu_count()
        with self._state_lock:
            device = self._device
            requested_threads = self._cpu_threads
            loaded_variants = [
                variant
                for variant in REC_VARIANTS
                if self._rec_sessions.get(variant) is not None
            ]
            loaded = self._det_session is not None and bool(loaded_variants)
            if device == "hybrid":
                if self._effective_device is not None:
                    effective = "hybrid" if self._effective_device == "dml" else "cpu"
                else:
                    effective = effective_device_for("hybrid", providers)
            else:
                effective = self._effective_device or effective_device_for(device, providers)
            session_providers = list(self._session_providers)
            fallback_reason = self._device_fallback_reason
            load_ms = self._load_ms
            det_load_ms = self._det_load_ms
            rec_load_ms = self._rec_load_ms
            inference_count = self._inference_count
            last_elapsed_ms = self._last_elapsed_ms
            last_error = self._last_error
            filter_ruby = bool(self._filter_ruby)
            dml_batch = bool(self._dml_batch)
            hybrid_ratio = float(self._hybrid_ratio)
            ratio_v = hybrid_ratio
            parallel_workers = self._parallel_workers
            reserved_p = int(self._cpu_reserved_p_cores)
            allow_e = bool(self._allow_e_cores)
            npu_switch = bool(self._npu_enabled)
            pool_loaded = len(self._pool)
            pool_threads = self._pool_threads
            last_schedule = dict(self._last_schedule) if self._last_schedule else None
            last_rec_variant = self._last_rec_variant
            rec_chars = {
                variant: len(chars)
                for variant, chars in self._characters_by_variant.items()
            }
            rec_loads = dict(self._rec_load_ms_by_variant)
        budget_threads = resolve_threads(requested_threads, cores)
        topo = cpu_topology()
        full_plan = resolve_worker_plan(
            cpu_threads=requested_threads,
            parallel_workers=parallel_workers,
            n_blocks=None,
            cores=cores,
            effective_device=("cpu" if effective == "hybrid" else effective),
            topology=topo,
            cpu_reserved_p_cores=reserved_p,
            allow_e_cores=allow_e,
        )
        hybrid_active = bool(device == "hybrid" and effective == "hybrid")
        parallel_mode = "hybrid" if hybrid_active else full_plan["mode"]
        auto_workers = auto_parallel_workers(
            requested_threads, cores, topo, cpu_reserved_p_cores=reserved_p, allow_e_cores=allow_e
        )
        pool_plan = topological_pool_plan(
            planned_device=device,
            cpu_threads=requested_threads,
            parallel_workers=parallel_workers,
            cpu_reserved_p_cores=reserved_p,
            allow_e_cores=allow_e,
            cores=cores,
            topology=topo,
            providers=providers,
            ratio=ratio_v,
            npu_weight=self._npu_weight,
            npu_enabled=npu_switch,
        )
        topo_summary = (
            {
                k: topo.get(k)
                for k in (
                    "hybrid",
                    "physical_cores",
                    "logical_cores",
                    "p_cores",
                    "e_cores",
                    "smt",
                )
            }
            if topo
            else None
        )
        model_present = not missing_models
        deps_ok = not missing_deps
        available = bool(model_present and deps_ok)
        if available:
            reason = ""
        elif not model_present:
            reason = "模型文件缺失: " + ", ".join(str(paths[name]) for name in missing_models)
        else:
            reason = "缺少 OCR 依赖: " + ", ".join(missing_deps)
        rec_models: dict[str, Any] = {}
        for variant in REC_VARIANTS:
            spec = REC_MODEL_SPECS[variant]
            vpaths = self.rec_model_paths(variant)
            v_present = all(path.is_file() for path in vpaths.values())
            rec_models[variant] = {
                "id": variant,
                "language": spec["language"],
                "languages": list(spec["languages"]),
                "model_name": spec["model_name"],
                "rec_model": str(vpaths["rec"]),
                "rec_config": str(vpaths["rec_config"]),
                "available": bool(v_present and deps_ok),
                "model_present": v_present,
                "loaded": variant in loaded_variants,
                "characters": rec_chars.get(variant),
                "load_ms": rec_loads.get(variant),
            }
        korean_available = bool(rec_models[REC_KOREAN]["available"])
        return {
            "available": available,
            "model_present": model_present,
            "model_dir": str(self.model_dir),
            "model_name": MODEL_NAME,
            "tier": MODEL_TIER,
            "model_files": {name: str(path) for name, path in paths.items()},
            "missing_model_files": missing_models,
            "det_model": str(paths["det"]),
            "rec_model": str(paths["rec"]),
            "rec_config": str(paths["rec_config"]),
            # ---- task-235：按原文语言选择 rec 模型（default / korean）----
            "rec_models": rec_models,
            "korean_available": korean_available,
            "rec_variants": list(REC_VARIANTS),
            "supported_languages": list(SUPPORTED_LANGUAGES),
            "language_to_rec": dict(LANGUAGE_TO_REC),
            "default_rec_variant": REC_DEFAULT,
            "last_rec_variant": last_rec_variant,
            "onnxruntime": ort_version,
            "dependencies_present": deps_ok,
            "missing_dependencies": missing_deps,
            "providers": providers,
            "session_providers": session_providers,
            "device": device,
            "effective_device": effective,
            "hybrid_active": hybrid_active,
            "hybrid_mode": hybrid_active,
            "hybrid_crosspage": True,  # task-242：recognize_blocks_pages 跨页混合可用（automation phased 用）
            "hybrid_ratio": hybrid_ratio,
            "hybrid_ratio_range": {
                "min": 1.0, "max": 20.0, "step": 0.5, "default": 3.5,
            },
            "device_fallback_reason": fallback_reason,
            "cpu_count": cores,
            "threads": resolve_threads(requested_threads, cores),
            "requested_threads": requested_threads,
            # ---- task-228：CPU 按框并行（worker 池）----
            "parallel_workers": parallel_workers,  # 请求值：null=auto，1=串行
            "auto_workers": auto_workers,  # auto 时的 worker 数（混合 CPU = P 核数；无拓扑 = min(预算,16)）
            "workers": full_plan["workers"],  # 生效 worker 数（满页；DML/单块 → 1）
            "threads_per_worker": full_plan["threads_per_worker"],
            "effective_threads": full_plan["effective_threads"],
            "parallel_mode": parallel_mode,  # cpu_workers / single / dml_serial / hybrid
            "pin_cpus": full_plan.get("pin_cpus"),  # auto：worker 线程固定的逻辑 CPU（每 P 核 1 个）
            # ---- task-280：P 核保留 / E 核开关 / 多池计划（GPU→P→E→NPU 预留）----
            "cpu_reserved_p_cores": reserved_p,
            "allow_e_cores": allow_e,
            "pools": pool_plan["pools"],
            "npu_available": pool_plan["npu_available"],
            "npu_enabled": bool(npu_switch),
            "npu_active": bool(pool_plan.get("npu_active")),
            "npu": pool_plan["npu"],
            "last_schedule": last_schedule,
            "dml_batch": dml_batch,  # task-238：DML 同宽 rec batch + 同尺寸 det batch（默认 true）
            "cpu_topology": pool_plan["cpu_topology"],
            # ---- task-280（21:1x 用户决定）：CPU 型号 + Core Ultra 判定 + E 核提示枚举 ----
            "cpu_model": cpu_model(),
            "cpu_is_core_ultra": _is_core_ultra_cpu(cpu_model()),
            "e_core_hint": e_core_hint(cpu_model(), topo),
            "npu": pool_plan.get("npu"),
            "npu_weight": float(self._npu_weight),
            "ratio_source": str(self._ratio_source),
            "pool_weights": {
                str(p.get("id")): p.get("weight")
                for p in (pool_plan.get("pools") or [])
                if p.get("enabled") and p.get("weight") is not None
            },
            "worker_pool_loaded": pool_loaded,
            "worker_pool_threads_per_worker": pool_threads,
            "loaded": loaded,
            "load_ms": load_ms,
            "det_load_ms": det_load_ms,
            "rec_load_ms": rec_load_ms,
            "inference_count": inference_count,
            "last_elapsed_ms": last_elapsed_ms,
            "last_error": last_error,
            "reason": reason,
            # 明确「无等待」：不做 sleep / 冷却 / 预热
            "wait_policy": "none",
            "sleep_between_calls_ms": 0,
            "warmup": False,
            # 模型/算法配置（与 config/benchmark.json ocr 段一致）
            "image_shape": list(IMAGE_SHAPE),
            "det_resize_multiple": DET_RESIZE_MULTIPLE,
            "det_mean": list(DET_MEAN),
            "det_std": list(DET_STD),
            "det_color_order": DET_COLOR_ORDER,
            "det_thresh": DET_THRESH,
            "det_box_thresh": DET_BOX_THRESH,
            "det_unclip_ratio": DET_UNCLIP_RATIO,
            "det_max_candidates": DET_MAX_CANDIDATES,
            "rec_batch_size": _REC_BATCH_SIZE,
            "padding_ratio": DEFAULT_PADDING_RATIO,
            "filter_ruby": filter_ruby,
            "budget_threads": budget_threads,
        }

    # -- 会话（惰性 + 缓存） ------------------------------------------------
    def _session_snapshot_locked(
        self, variant: str = REC_DEFAULT
    ) -> tuple[Any, Any, list[str] | None, str, str, str]:
        variant = _norm_rec_variant(variant)
        return (
            self._det_session,
            self._rec_sessions.get(variant),
            self._characters_by_variant.get(variant),
            self._det_input,
            self._rec_inputs.get(variant, "x"),
            self._effective_device or "cpu",
        )

    def _ensure_sessions_for(
        self, variant: str = REC_DEFAULT
    ) -> tuple[Any, Any, list[str] | None, str, str, str]:
        """兼容层：default 变体走无参 `_ensure_sessions()`（保持既有测试 monkeypatch 兼容）。"""
        variant = _norm_rec_variant(variant)
        if variant == REC_DEFAULT:
            return self._ensure_sessions()
        return self._ensure_sessions(variant)

    def _ensure_sessions(
        self, variant: str = REC_DEFAULT
    ) -> tuple[Any, Any, list[str] | None, str, str, str]:
        """返回一致的会话快照 `(det, rec, characters, det_input, rec_input, effective)`。

        `variant`（task-235）：`"default"`（PP-OCRv6 medium rec）/ `"korean"`（PP-OCRv5 Korean
        mobile rec）。det 共用；rec 变体分别缓存。快照在 `_state_lock` 内读取；即使随后
        `apply_settings` 丢弃会话，本次调用仍可用这份本地快照完成（下一次调用再按新设置重建）。
        """
        variant = _norm_rec_variant(variant)
        with self._state_lock:
            if self._det_session is not None and self._rec_sessions.get(variant) is not None:
                return self._session_snapshot_locked(variant)
        with self._load_lock:
            with self._state_lock:
                if self._det_session is not None and self._rec_sessions.get(variant) is not None:
                    return self._session_snapshot_locked(variant)
            self._load_sessions_locked(variant)
            with self._state_lock:
                return self._session_snapshot_locked(variant)

    def _load_characters(self, variant: str = REC_DEFAULT) -> list[str]:
        paths = self.rec_model_paths(variant)
        try:
            import yaml  # noqa: PLC0415 - 可选依赖
        except Exception as exc:  # noqa: BLE001
            raise OcrUnavailableError(f"缺少 PyYAML（读取 rec 字典需要）: {exc}", reason="PyYAML 缺失") from exc
        try:
            document = yaml.safe_load(paths["rec_config"].read_text(encoding="utf-8"))
            raw_chars = document["PostProcess"]["character_dict"]
        except Exception as exc:  # noqa: BLE001
            raise OcrError(
                f"无法解析 rec 配置 {paths['rec_config']}: {type(exc).__name__}: {exc}"
            ) from exc
        if not isinstance(raw_chars, (list, tuple)) or not raw_chars:
            raise OcrError(f"rec 配置 character_dict 非法: {type(raw_chars).__name__}")
        return ["blank"] + [str(ch) for ch in raw_chars] + [" "]

    @staticmethod
    def _create_session(ort: Any, path: Path, device: str, threads: int) -> Any:
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, int(threads))
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        options.log_severity_level = 3
        if device == "dml":
            # ORT DirectML 要求：顺序执行 + 关闭 memory pattern（另关 mem reuse 以兼容旧文档）
            options.enable_mem_pattern = False
            try:
                options.enable_mem_reuse = False
            except Exception:  # pragma: no cover - 版本差异
                pass
            dml_options: dict[str, Any] = {"device_id": 0}
            if getattr(_DML_REC_TLS, "disable_metacommands", False):
                # task-238：DML 会话关 metacommands（实测 det 2.56→1.55s、rec ~−10%；boxes 坐标 107/107 一致、文本一致）
                dml_options["disable_metacommands"] = True
            providers: list[Any] = [(DML_PROVIDER, dml_options), CPU_PROVIDER]
        elif device == "npu":
            # task-290（275HX NPU 经验）：OpenVINO/QNN NPU EP —— 显式 npu_provider_options(ep)
            # （OpenVINO: device_type="NPU"，不写会落到 OpenVINO 的 CPU/GPU；QNN: backend_path="qnn"）。
            # 构建失败 → 直接抛错，由 _load_sessions_locked 捕获：严格模式（MOEFLOW_NPU_STRICT 默认开）不回退 CPU 冒充 NPU。
            from .settings import npu_provider_for, npu_provider_options  # noqa: PLC0415

            available = [str(p) for p in ort.get_available_providers()]
            npu_ep = npu_provider_for(available) or "OpenVINOExecutionProvider"
            providers = [(npu_ep, npu_provider_options(npu_ep)), CPU_PROVIDER]
        else:
            providers = [CPU_PROVIDER]
        return ort.InferenceSession(str(path), sess_options=options, providers=providers)

    def _create_batched_session(
        self, ort: Any, path: Path, device: str, threads: int, *, batch_opts: bool = True
    ) -> Any:
        """建 session：DML + `self._dml_batch` 时带 `disable_metacommands=True`（det / rec 都带；实测数值等价）。"""
        prev = getattr(_DML_REC_TLS, "disable_metacommands", False)
        _DML_REC_TLS.disable_metacommands = bool(self._dml_batch and batch_opts)
        try:
            return self._create_session(ort, path, device, threads)
        finally:
            _DML_REC_TLS.disable_metacommands = prev

    def _load_sessions_locked(self, variant: str = REC_DEFAULT) -> None:
        """加载/补载会话（调用方持 `_load_lock`）。

        * det 共用：首次加载 det+所选 rec；之后为另一语言补 rec 时**复用 det session**，只建 rec。
        * 每个 rec 变体各自缓存（`_rec_sessions[variant]` / 字表 / 输入名 / 加载 ms）。
        * 请求 dml 但失败 → 回退 cpu 并记录 `device_fallback_reason`（与 task-216 同语义；
          后补 rec 时若 DML rec 失败 → 该 rec 退 CPU，`effective_device` 变 cpu）。
        * 韩语模型缺失/损坏 → `OcrUnavailableError` / `OcrError`（不静默用 medium 字典）。
        """
        variant = _norm_rec_variant(variant)
        det_path = self.model_paths()["det"]
        rec_paths = self.rec_model_paths(variant)
        missing: list[str] = []
        if not det_path.is_file():
            missing.append(str(det_path))
        for key in ("rec", "rec_config"):
            if not rec_paths[key].is_file():
                missing.append(str(rec_paths[key]))
        missing_deps = _missing_dependencies()
        if missing or missing_deps:
            if missing:
                if variant == REC_DEFAULT:
                    reason = "模型文件缺失: " + ", ".join(missing)
                elif det_path.is_file():
                    reason = "韩语 OCR 模型文件缺失（Korean rec）: " + ", ".join(missing)
                else:
                    reason = "OCR 模型文件缺失（det / Korean rec）: " + ", ".join(missing)
            else:
                reason = "缺少 OCR 依赖: " + ", ".join(missing_deps)
            self._last_error = reason
            raise OcrUnavailableError(reason, reason=reason)

        try:
            import cv2  # noqa: PLC0415 - 可选依赖
            # task-290（275HX NPU 修复经验）：ORT 运行库按设备切换 —— device=="npu" 时把独立 NPU 目录
            # （onnxruntime-openvino + openvino 2025.4.1）放到 sys.path[0] 并重载 onnxruntime，让本会话真正拿到
            # OpenVINOExecutionProvider（不回退到 venv 里的 DirectML 版）；其它设备则确保用回 venv 的 DirectML 版。
            try:
                from . import npu as npu_mod  # noqa: PLC0415

                if self._device == "npu":
                    npu_mod.activate_npu_ort()
                else:
                    npu_mod.restore_dml_ort_if_needed()
            except Exception:  # noqa: BLE001 - 切换失败不致命（后面按 providers 判定）
                pass
            import onnxruntime as ort  # noqa: PLC0415 - 可选依赖
        except Exception as exc:  # noqa: BLE001
            reason = f"OCR 依赖导入失败: {type(exc).__name__}: {exc}"
            self._last_error = reason
            raise OcrUnavailableError(reason, reason=reason) from exc

        # 与 bench 一致：OpenCV 不自己开线程池（推理线程由 ORT 管）
        try:
            cv2.setNumThreads(1)
        except Exception:  # pragma: no cover
            pass

        characters = self._load_characters(variant)
        with self._state_lock:
            requested_device = self._device
            requested_threads = self._cpu_threads
            det_loaded = self._det_session is not None
            det_session_existing = self._det_session
            det_providers_existing = list(self._session_providers)
            effective_existing = self._effective_device
        threads = resolve_threads(requested_threads, _cpu_count())
        providers_available = [str(p) for p in ort.get_available_providers()]
        has_dml = DML_PROVIDER in set(providers_available)
        has_npu = any(p in set(providers_available) for p in NPU_PROVIDERS)
        # task-290（275HX NPU 经验）：device == "npu" 严格模式（MOEFLOW_NPU_STRICT 默认开）——
        # NPU 会话失败/未落在 NPU EP → 不回退 CPU 冒充 NPU，抛错让上层如实报告（并把原因记在 device_fallback_reason）。
        npu_strict = requested_device == "npu" and (os.environ.get("MOEFLOW_NPU_STRICT") or "1").strip().lower() not in {"0", "false", "no", "off"}

        def _eff_from(actual_det_l: list[str], actual_rec_l: list[str]) -> str:
            """det/rec 两套 session 都在同一类 EP 上才算该设备；否则如实 cpu。"""
            if DML_PROVIDER in actual_det_l and DML_PROVIDER in actual_rec_l:
                return "dml"
            if any(p in actual_det_l for p in NPU_PROVIDERS) and any(p in actual_rec_l for p in NPU_PROVIDERS):
                return "npu"
            return "cpu"

        if det_loaded and det_session_existing is not None:
            # det 已缓存：只为新 rec 变体建 session；沿用当前生效设备
            candidates = (
                ["dml", "cpu"] if (effective_existing == "dml" and has_dml) else
                (["npu", "cpu"] if (effective_existing == "npu" and has_npu) else ["cpu"])
            )
            if npu_strict and effective_existing == "npu":
                candidates = ["npu"]
        elif requested_device == "cpu":
            candidates = ["cpu"]
        elif requested_device == "dml":
            candidates = ["dml", "cpu"] if has_dml else ["cpu"]
        elif requested_device == "npu":
            candidates = (["npu"] if npu_strict else ["npu", "cpu"]) if has_npu else ["cpu"]
        else:  # auto
            candidates = ["dml", "cpu"] if has_dml else ["cpu"]

        dml_attempt_error: str | None = None
        npu_attempt_error: str | None = None
        last_exc: Exception | None = None
        load_started = time.perf_counter()
        for candidate in candidates:
            det_session = rec_session = None
            det_started = rec_started = 0.0
            try:
                if det_loaded and det_session_existing is not None:
                    det_session = det_session_existing
                    rec_started = time.perf_counter()
                    rec_session = self._create_batched_session(
                        ort, rec_paths["rec"], candidate, threads,
                        batch_opts=(variant == REC_DEFAULT),
                    )
                    actual_det = det_providers_existing
                    actual_rec = [str(p) for p in rec_session.get_providers()]
                    effective = _eff_from(actual_det, actual_rec)
                    if candidate == "dml" and effective != "dml":
                        raise OcrError(
                            f"请求 DirectML 但 session 实际 providers={actual_det}/{actual_rec}，已回退 CPU"
                        )
                    if candidate == "npu" and effective != "npu":
                        raise OcrError(
                            f"请求 NPU 但 session 实际 providers={actual_det}/{actual_rec}（det/rec 未同时在 NPU EP 上），已回退 CPU"
                        )
                    out_classes = rec_session.get_outputs()[0].shape[-1]
                    if isinstance(out_classes, int) and out_classes != len(characters):
                        raise OcrError(
                            f"字典/模型不匹配（{variant}）: characters={len(characters)} != rec out_classes={out_classes}"
                        )
                    rec_input = rec_session.get_inputs()[0].name
                    rec_load_ms = round((time.perf_counter() - rec_started) * 1000, 1)
                    with self._state_lock:
                        self._rec_sessions[variant] = rec_session
                        self._rec_inputs[variant] = str(rec_input)
                        self._characters_by_variant[variant] = characters
                        self._rec_load_ms_by_variant[variant] = rec_load_ms
                        self._rec_load_ms = rec_load_ms
                        self._effective_device = effective
                        self._load_ms = round(
                            (time.perf_counter() - load_started) * 1000, 1
                        )
                        if candidate == "dml" and effective == "dml":
                            # 使用 DML 成功；只有原先就是 dml 才清旧 fallback 说明
                            if requested_device == "dml":
                                self._device_fallback_reason = None
                        elif candidate == "npu" and effective == "npu":
                            if requested_device == "npu":
                                self._device_fallback_reason = None
                        elif candidate == "cpu" and effective_existing == "dml":
                            self._device_fallback_reason = (
                                f"请求 dml 的 {variant} rec 未生效，已回退 cpu（providers={actual_rec}）"
                            )
                        elif candidate == "cpu" and effective_existing == "npu":
                            self._device_fallback_reason = (
                                f"请求 npu 的 {variant} rec 未生效，已回退 cpu（providers={actual_rec}）"
                            )
                        if npu_attempt_error and requested_device == "npu" and candidate == "cpu":
                            # task-290：严格模式关闭时 NPU 初始化失败回退 CPU 后仍把原因记下来
                            self._device_fallback_reason = (self._device_fallback_reason or f"请求 npu 失败回退 cpu: {npu_attempt_error}")[:500]
                        self._last_error = None
                    return

                # 首次加载：det + 所选 rec 一起建（同 candidate，失败才换下一个候选）
                det_started = time.perf_counter()
                det_session = self._create_batched_session(ort, det_path, candidate, threads)
                rec_started = time.perf_counter()
                rec_session = self._create_batched_session(
                    ort, rec_paths["rec"], candidate, threads,
                    batch_opts=(variant == REC_DEFAULT),
                )
                actual_det = [str(p) for p in det_session.get_providers()]
                actual_rec = [str(p) for p in rec_session.get_providers()]
                effective = _eff_from(actual_det, actual_rec)
                out_classes = rec_session.get_outputs()[0].shape[-1]
                if isinstance(out_classes, int) and out_classes != len(characters):
                    raise OcrError(
                        f"字典/模型不匹配（{variant}）: characters={len(characters)} != rec out_classes={out_classes}"
                    )
                if candidate == "dml" and effective != "dml":
                    raise OcrError(
                        f"请求 DirectML 但 session 实际 providers={actual_det}/{actual_rec}，已回退 CPU"
                    )
                if candidate == "npu" and effective != "npu":
                    raise OcrError(
                        f"请求 NPU 但 session 实际 providers={actual_det}/{actual_rec}（det/rec 未同时在 NPU EP 上），已回退 CPU"
                    )
                det_input = det_session.get_inputs()[0].name
                rec_input = rec_session.get_inputs()[0].name
                rec_load_ms = round((time.perf_counter() - rec_started) * 1000, 1)
                with self._state_lock:
                    self._det_session = det_session
                    self._det_input = str(det_input)
                    self._rec_sessions[variant] = rec_session
                    self._rec_inputs[variant] = str(rec_input)
                    self._characters_by_variant[variant] = characters
                    self._rec_load_ms_by_variant[variant] = rec_load_ms
                    self._rec_load_ms = rec_load_ms
                    self._effective_device = effective
                    self._session_providers = actual_det
                    if candidate == "dml" and effective == "dml":
                        self._device_fallback_reason = None
                    elif candidate == "npu" and effective == "npu":
                        if requested_device == "npu":
                            self._device_fallback_reason = None
                    elif requested_device == "dml":
                        self._device_fallback_reason = (
                            f"请求 dml 未生效，已回退 cpu（providers={actual_det}）"
                        )
                    elif requested_device == "npu":
                        self._device_fallback_reason = (
                            f"请求 npu 未生效，已回退 cpu（providers={actual_det}/{actual_rec}）"
                        )
                    elif requested_device in {"auto", "hybrid"} and dml_attempt_error:
                        self._device_fallback_reason = (
                            f"{requested_device}: DirectML 初始化失败，已回退 cpu（{dml_attempt_error}）"
                        )
                    else:
                        self._device_fallback_reason = None
                    self._load_ms = round((time.perf_counter() - load_started) * 1000, 1)
                    self._det_load_ms = round((rec_started - det_started) * 1000, 1)
                    self._last_error = None
                return
            except Exception as exc:  # noqa: BLE001 - 设备初始化失败 → 尝试下一个候选（CPU 兜底）
                last_exc = exc
                if candidate == "dml":
                    dml_attempt_error = f"{type(exc).__name__}: {exc}"[:300]
                elif candidate == "npu":
                    npu_attempt_error = f"{type(exc).__name__}: {exc}"[:300]
                # 释放本次候选创建的 session 引用，继续尝试下一个候选
                det_session = None
                rec_session = None
                continue

        npu_note = f"；npu_attempt_error={npu_attempt_error}" if npu_attempt_error else ""
        error_msg = (
            f"无法创建 OCR 会话（variant={variant}, device={requested_device}, "
            f"providers={providers_available}{npu_note}）: "
            f"{type(last_exc).__name__ if last_exc else 'unknown'}: {last_exc}"
        )
        with self._state_lock:
            self._last_error = error_msg[:1000]
            if not det_loaded:
                self._effective_device = None
                self._session_providers = []
                if requested_device == "npu":
                    # task-290：严格模式 NPU 初始化失败/未生效 → 如实标 cpu（不谎报 npu；不给 CPU 数据冒充）
                    self._effective_device = "cpu"
                if requested_device == "dml":
                    self._device_fallback_reason = (
                        f"请求 dml 失败且 CPU 回退也失败: {error_msg}"
                    )[:500]
                elif requested_device == "npu":
                    self._device_fallback_reason = (
                        f"请求 npu 失败{'（严格模式，不回退 CPU）' if npu_strict else '且 CPU 回退也失败'}: {error_msg}"
                    )[:500]
                elif requested_device in {"auto", "hybrid"} and dml_attempt_error:
                    self._device_fallback_reason = (
                        f"{requested_device}: DirectML 初始化失败，CPU 回退也失败（{dml_attempt_error}）"
                    )[:500]
            elif effective_existing == "dml":
                self._device_fallback_reason = (
                    f"请求 dml 的 {variant} rec 失败且 CPU 回退也失败: {error_msg}"
                )[:500]
            elif effective_existing == "npu":
                self._device_fallback_reason = (
                    f"请求 npu 的 {variant} rec 失败{'' if npu_strict else '且 CPU 回退也失败'}: {error_msg}"
                )[:500]
        if isinstance(last_exc, OcrError) and not (last_exc.args and "NPU" in str(last_exc)):
            raise last_exc
        raise OcrError(error_msg) from last_exc

    # -- 识别 --------------------------------------------------------------
    def recognize_block(
        self,
        image_bytes: bytes,
        vertices: Sequence[float] | Sequence[Sequence[float]] | None = None,
        *,
        bbox_px: Sequence[float] | None = None,
        padding: float = DEFAULT_PADDING_RATIO,
        language: str | None = None,
    ) -> dict[str, Any]:
        """识别一个文本块（整页图 + 块坐标）。

        `vertices`：8 个归一化浮点（推荐，任意四角顺序）或 4 对 `[x,y]`（归一化）；
        4 个数字按**整页像素** bbox `[x0,y0,x1,y1]`；也可显式 `bbox_px=`。
        `language`（task-235）：原文语言码；`ko` / `ko-KR` / `ko_KR` → Korean rec，
        其余（None/ja/zh-CN/zh-TW/en/未知）→ 默认 PP-OCRv6 medium rec。
        返回 `{text, confidence, lines, elapsed_ms, vertical, line_count, detected_lines,
        effective_device, rec_variant, ruby_dropped, block_bbox, block_size, timings_ms}`。
        """
        started = time.perf_counter()
        image = decode_image_bgr(image_bytes)
        height, width = image.shape[:2]
        bbox = resolve_block_bbox(width, height, vertices, bbox_px=bbox_px, padding=padding)
        x0, y0, x1, y1 = bbox
        crop = np.ascontiguousarray(image[y0:y1, x0:x1])
        crop_ms = round((time.perf_counter() - started) * 1000, 3)
        return self._recognize_single_crop(
            crop,
            origin=(x0, y0),
            started=started,
            extra_timings={"decode_crop_ms": crop_ms},
            **(
                {"language": language}
                if rec_variant_for_language(language) != REC_DEFAULT
                else {}
            ),
        )

    def recognize_page(
        self,
        image_bytes: bytes,
        blocks: Sequence[dict[str, Any] | Sequence[float]] | None = None,
        *,
        padding: float = DEFAULT_PADDING_RATIO,
        language: str | None = None,
    ) -> list[dict[str, Any]]:
        """逐块识别整页（解码一次）。`blocks=None` → 整页当 1 块。

        每个 block 形如 `{"vertices": [...]}` / `{"bbox_px": [...]}` / `{"pixel": [...]}`
        （也可直接给 vertices 序列）；结果按输入顺序，多一个 `block_index`。

        给 `blocks` 时走 `recognize_blocks`（task-228：CPU 按框并行走 worker 池 / DML 串行）；
        `blocks=None`（整页当 1 块）保持原串行路径（全部预算线程，单块不退化）。

        `language`（task-235）：原文语言；`ko*` → Korean rec，其余 → 默认 medium rec。
        """
        if blocks is not None:
            return self.recognize_blocks(
                image_bytes, blocks, padding=padding, language=language
            )
        image = decode_image_bgr(image_bytes)
        height, width = image.shape[:2]
        blocks = [{"bbox_px": [0, 0, width, height]}]
        results: list[dict[str, Any]] = []
        for index, block in enumerate(blocks):
            started = time.perf_counter()
            if isinstance(block, dict):
                vertices = block.get("vertices")
                bbox_px = block.get("bbox_px", block.get("pixel"))
                pad = float(block.get("padding", padding))
            else:
                vertices = block
                bbox_px = None
                pad = float(padding)
            bbox = resolve_block_bbox(width, height, vertices, bbox_px=bbox_px, padding=pad)
            x0, y0, x1, y1 = bbox
            crop = np.ascontiguousarray(image[y0:y1, x0:x1])
            crop_ms = round((time.perf_counter() - started) * 1000, 3)
            result = self._recognize_single_crop(
                crop,
                origin=(x0, y0),
                started=started,
                extra_timings={"decode_crop_ms": crop_ms},
                **(
                    {"language": language}
                    if rec_variant_for_language(language) != REC_DEFAULT
                    else {}
                ),
            )
            result["block_index"] = index
            results.append(result)
        return results

    # -- 按框并行（task-228） ------------------------------------------------
    def _block_error_result(
        self,
        index: int,
        message: str,
        *,
        effective_device: str = "cpu",
        rec_variant: str = REC_DEFAULT,
    ) -> dict[str, Any]:
        """单框失败的结果占位（保持与成功结果同形的关键字段；`error` 非空）。"""
        return {
            "block_index": index,
            "error": message,
            "text": "",
            "confidence": 0.0,
            "lines": [],
            "elapsed_ms": 0.0,
            "vertical": False,
            "line_count": 0,
            "detected_lines": 0,
            "ruby_dropped": [],
            "ruby_dropped_count": 0,
            "ruby_filter_enabled": bool(self._filter_ruby),
            "effective_device": effective_device,
            "rec_variant": _norm_rec_variant(rec_variant),
            "timings_ms": {},
        }

    def _spawn_worker(self, threads_per_worker: int) -> "LocalOcrEngine":
        """新建独立 session 的 CPU worker（不递归建池：parallel_workers=1）。"""
        return LocalOcrEngine(
            self.model_dir,
            device="cpu",
            threads=threads_per_worker,
            filter_ruby=self._filter_ruby,
            parallel_workers=1,
        )

    def _ensure_worker_pool_locked(
        self,
        count: int,
        threads_per_worker: int,
        variant: str = REC_DEFAULT,
    ) -> list["LocalOcrEngine"]:
        """（持 `_pool_lock`）保证池里至少 count 个 worker，且都已按 `variant` 建好 session。

        task-235：池按 rec 变体复用；先按 `variant` 预载（det + 该 rec）。同一 worker 后续可
        按另一语言再补载 rec（det 共用）。韩语模型缺失 → 抛 OcrUnavailableError。
        """
        variant = _norm_rec_variant(variant)

        def _preload(worker: "LocalOcrEngine") -> None:
            if variant == REC_DEFAULT:
                worker._ensure_sessions()
            else:
                worker._ensure_sessions(variant)

        if self._pool_threads is not None and self._pool_threads != threads_per_worker:
            old = self._pool
            self._pool = []
            self._pool_threads = None
            for worker in old:
                try:
                    worker.close()
                except Exception:  # noqa: BLE001
                    pass
        self._pool_threads = threads_per_worker
        while len(self._pool) < count:
            worker = self._spawn_worker(threads_per_worker)
            # 先加载再入池：失败（缺模型/依赖）时直接抛 OcrUnavailableError，不留下半成品
            _preload(worker)
            self._pool.append(worker)
        workers = self._pool[:count]
        for worker in workers:
            _preload(worker)
        return workers

    @staticmethod
    def _dispatch_pool(
        workers: list["LocalOcrEngine"],
        items: list[tuple[int, np.ndarray, tuple[int, int], float]],
        results: list[dict[str, Any] | None],
        pin_cpus: list[int] | None = None,
        language: str | None = None,
    ) -> None:
        """动态队列：每个线程独占一个 worker engine（单 session 不并发 Run）；结果按 block 回填。"""
        total = len(items)
        n_workers = max(1, min(len(workers), total))
        next_index = 0
        lock = threading.Lock()
        barrier = threading.Barrier(n_workers + 1)
        rec_variant = rec_variant_for_language(language)
        call_kwargs = {"language": language} if rec_variant != REC_DEFAULT else {}

        def run_slot(slot: int) -> None:
            nonlocal next_index
            if pin_cpus is not None and slot < len(pin_cpus):
                _pin_current_thread(int(pin_cpus[slot]))
            barrier.wait()
            engine = workers[slot]
            while True:
                with lock:
                    i = next_index
                    next_index += 1
                if i >= total:
                    break
                index, crop, origin, crop_ms = items[i]
                started = time.perf_counter()
                try:
                    result = engine._recognize_bgr(
                        crop,
                        origin=origin,
                        started=started,
                        extra_timings={"decode_crop_ms": crop_ms},
                        **call_kwargs,
                    )
                except Exception as exc:  # noqa: BLE001 - 单框失败不影响其它框
                    results[index] = engine._block_error_result(
                        index,
                        f"{type(exc).__name__}: {exc}",
                        rec_variant=rec_variant,
                    )
                    continue
                result["block_index"] = index
                results[index] = result

        threads = [
            threading.Thread(target=run_slot, args=(slot,), daemon=True, name=f"ocr-worker-{slot}")
            for slot in range(n_workers)
        ]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()

    def _recognize_items_serial(
        self,
        items: list[tuple[int, np.ndarray, tuple[int, int], float]],
        results: list[dict[str, Any] | None],
        language: str | None = None,
    ) -> None:
        """串行路径（单块 / 并行关闭 / DML）：沿用主 session 与 `_run_lock`（全预算线程）。"""
        rec_variant = rec_variant_for_language(language)
        call_kwargs = {"language": language} if rec_variant != REC_DEFAULT else {}
        for index, crop, origin, crop_ms in items:
            started = time.perf_counter()
            try:
                result = self._recognize_bgr(
                    crop,
                    origin=origin,
                    started=started,
                    extra_timings={"decode_crop_ms": crop_ms},
                    **call_kwargs,
                )
            except Exception as exc:  # noqa: BLE001 - 单框失败不影响其它框
                results[index] = self._block_error_result(
                    index,
                    f"{type(exc).__name__}: {exc}",
                    rec_variant=rec_variant,
                )
                continue
            result["block_index"] = index
            results[index] = result

    # -- DML 批量化（task-238） ------------------------------------------------
    def _recognize_items_batched_dml(
        self,
        items: list[tuple[int, np.ndarray, tuple[int, int], float]],
        results: list[dict[str, Any] | None],
        language: str | None = None,
    ) -> None:
        """DML 两阶段批处理（仅 DML 串行路径；调用方保证 effective='dml'，失败抛异常由调用方回退旧路径）。

        1) 逐块 det 预处理；按 `(rh, rw)`（32 倍数）同尺寸分组 → 同尺寸一次 `det_session.run`；
        2) 每块 det 后处理 → 行 crop / `w=max(320, ceil(48*ratio))` / `T=(w+3)//8`；
        3) **按 w 精确同宽分组**（绝不 padding 混批）→ 每组 B≤32（+字节上限）→ 一次 `rec_session.run`
           → 每个样本用自己的有效 `T` 帧 `pp.ctc_decode`；
        4) 同 `_recognize_bgr` 的 nonempty→filter_ruby→merge_lines 合并；字段/顺序不变；
           逐块 `timings_ms` = 该块分摊的 det/rec 实际耗时 + 自身测得的 pre/post；`total_ms == elapsed_ms`。
        """
        import cv2  # 可选依赖（available=false 时前面已抛错）

        rec_variant = rec_variant_for_language(language)
        if rec_variant != REC_DEFAULT:
            raise OcrError("DML 批处理仅用于默认 rec 变体（韩语等走旧逐块路径）")
        det_session, rec_session, characters, det_input, rec_input, effective = (
            self._ensure_sessions_for(rec_variant)
        )
        if (
            characters is None
            or det_session is None
            or rec_session is None
            or effective != "dml"
        ):
            raise OcrError(f"DML 批处理需要已生效的 dml 会话（当前 effective={effective}）")

        with self._run_lock:
            blocks: list[dict[str, Any]] = [{} for _ in range(len(items))]
            det_xs: list[Any] = [None] * len(items)
            det_sizes: list[tuple[int, int]] = []
            for bi, (index, crop, origin, crop_ms) in enumerate(items):
                height, width = crop.shape[:2]
                multiple = DET_RESIZE_MULTIPLE
                resized_w = int(math.ceil(width / multiple) * multiple)
                resized_h = int(math.ceil(height / multiple) * multiple)
                t0 = time.perf_counter()
                resized = cv2.resize(
                    crop, (resized_w, resized_h), interpolation=cv2.INTER_LINEAR
                ).astype(np.float32)
                resized *= 1.0 / 255.0
                resized -= np.asarray(DET_MEAN, dtype=np.float32)
                resized /= np.asarray(DET_STD, dtype=np.float32)
                det_x = np.ascontiguousarray(resized.transpose(2, 0, 1)[None, ...])
                det_pre_ms = (time.perf_counter() - t0) * 1000.0
                det_xs[bi] = det_x
                det_sizes.append((resized_h, resized_w))
                blocks[bi] = {
                    "index": index, "crop": crop, "origin": origin, "crop_ms": crop_ms,
                    "width": int(width), "height": int(height),
                    "det_pre_ms": det_pre_ms, "det_infer_ms": 0.0, "det_post_ms": 0.0,
                    "boxes": [], "scores": [],
                }

            # ---- 阶段 1：det（同 (rh,rw) 尺寸组 batch） ----
            for group in _dml_det_groups(det_sizes):
                if len(group) == 1:
                    bi = group[0]
                    t = time.perf_counter()
                    det_out = det_session.run(None, {det_input: det_xs[bi]})[0]
                    share_ms = (time.perf_counter() - t) * 1000.0
                    preds = [det_out[0, 0, :, :]]
                else:
                    batch = np.stack([det_xs[bi][0] for bi in group]).astype(np.float32, copy=False)
                    t = time.perf_counter()
                    det_out = det_session.run(None, {det_input: batch})[0]
                    share_ms = (time.perf_counter() - t) * 1000.0 / len(group)
                    preds = [det_out[k, 0, :, :] for k in range(len(group))]
                for k, bi in enumerate(group):
                    blk = blocks[bi]
                    t2 = time.perf_counter()
                    pred = preds[k]
                    bitmap = pred > float(DET_THRESH)
                    boxes, det_scores = pp.boxes_from_bitmap(
                        pred,
                        bitmap,
                        blk["width"],
                        blk["height"],
                        box_thresh=DET_BOX_THRESH,
                        unclip_ratio=DET_UNCLIP_RATIO,
                        max_candidates=DET_MAX_CANDIDATES,
                    )
                    blk["det_post_ms"] = (time.perf_counter() - t2) * 1000.0
                    blk["det_infer_ms"] = share_ms
                    blk["boxes"] = list(boxes)
                    blk["scores"] = list(det_scores)
            del det_xs

            # ---- 阶段 2：每行 crop → rec 输入宽度 w / 有效 T ----
            all_lines: list[dict[str, Any]] = []
            for bi, blk in enumerate(blocks):
                ox, oy = int(blk["origin"][0]), int(blk["origin"][1])
                for ord_i, (box, det_score) in enumerate(zip(blk["boxes"], blk["scores"])):
                    t = time.perf_counter()
                    crop_line = pp.get_rotate_crop_image(blk["crop"], box)
                    ratio = crop_line.shape[1] / float(crop_line.shape[0])
                    img_w = max(REC_BASE_W, math.ceil(REC_IMG_H * ratio))
                    page_box = [
                        [int(point[0]) + ox, int(point[1]) + oy] for point in box.tolist()
                    ]
                    all_lines.append(
                        {
                            "block": bi,
                            "ord": ord_i,
                            "crop": crop_line,
                            "w": int(img_w),
                            "T": _dml_rec_T(img_w),
                            "det_score": round(float(det_score), 6),
                            "page_box": page_box,
                            "rec_pre_ms": (time.perf_counter() - t) * 1000.0,
                            "rec_infer_ms": 0.0,
                            "rec_decode_ms": 0.0,
                            "text": "",
                            "confidence": 0.0,
                        }
                    )
            widths = [ln["w"] for ln in all_lines]
            chunks = _dml_rec_chunks(widths, len(characters))

            # ---- 阶段 3：rec（同宽 batch；每样本按自己的 T 解码） ----
            for chunk in chunks:
                xs = []
                for pos in chunk:
                    ln = all_lines[pos]
                    t = time.perf_counter()
                    xs.append(pp.resize_norm_rec(ln["crop"], REC_IMG_H, ln["w"]))
                    ln["rec_pre_ms"] += (time.perf_counter() - t) * 1000.0
                if len(chunk) == 1:
                    rec_x = xs[0][None, ...]
                else:
                    rec_x = np.stack(xs).astype(np.float32, copy=False)
                t = time.perf_counter()
                rec_out = rec_session.run(None, {rec_input: rec_x})[0]
                share_ms = (time.perf_counter() - t) * 1000.0 / len(chunk)
                t2 = time.perf_counter()
                decoded = _dml_decode_rec_batch(
                    rec_out, [all_lines[pos]["T"] for pos in chunk], characters
                )
                decode_ms = (time.perf_counter() - t2) * 1000.0 / len(chunk)
                for k, pos in enumerate(chunk):
                    ln = all_lines[pos]
                    text, confidence = decoded[k]
                    ln["text"] = text
                    ln["confidence"] = round(float(confidence), 6)
                    ln["rec_infer_ms"] = share_ms
                    ln["rec_decode_ms"] = decode_ms

            # ---- 阶段 4：逐块合并（与 `_recognize_bgr` 相同：nonempty → filter_ruby → merge_lines） ----
            with self._state_lock:
                filter_ruby = bool(self._filter_ruby)
            for bi, blk in enumerate(blocks):
                raw_lines: list[dict[str, Any]] = []
                for ln in all_lines:
                    if ln["block"] != bi:
                        continue
                    page_box = ln["page_box"]
                    raw_lines.append(
                        {
                            "text": ln["text"],
                            "confidence": round(float(ln["confidence"]), 6),
                            "det_score": ln["det_score"],
                            "box": page_box,
                            "bbox": [
                                min(p[0] for p in page_box),
                                min(p[1] for p in page_box),
                                max(p[0] for p in page_box),
                                max(p[1] for p in page_box),
                            ],
                        }
                    )
                t4 = time.perf_counter()
                nonempty = [line for line in raw_lines if str(line["text"]).strip()]
                ruby_dropped: list[dict[str, Any]] = []
                if filter_ruby:
                    nonempty, ruby_dropped = pp.filter_ruby_lines(nonempty)
                t4b = time.perf_counter()
                text, ordered, vertical = pp.merge_lines(nonempty)
                t5 = time.perf_counter()
                confidence = (
                    round(float(statistics.fmean(line["confidence"] for line in ordered)), 6)
                    if ordered
                    else 0.0
                )
                rec_pre_ms = sum(ln["rec_pre_ms"] for ln in all_lines if ln["block"] == bi)
                rec_infer_ms = sum(ln["rec_infer_ms"] for ln in all_lines if ln["block"] == bi)
                rec_decode_ms = sum(ln["rec_decode_ms"] for ln in all_lines if ln["block"] == bi)
                timings: dict[str, float] = {
                    "decode_crop_ms": round(float(blk["crop_ms"]), 3),
                    "det_preprocess_ms": round(blk["det_pre_ms"], 3),
                    "det_infer_ms": round(blk["det_infer_ms"], 3),
                    "det_postprocess_ms": round(blk["det_post_ms"], 3),
                    "rec_preprocess_ms": round(rec_pre_ms, 3),
                    "rec_infer_ms": round(rec_infer_ms, 3),
                    "rec_decode_ms": round(rec_decode_ms, 3),
                    "ruby_filter_ms": round((t4b - t4) * 1000.0, 3),
                    "merge_ms": round((t5 - t4b) * 1000.0, 3),
                }
                elapsed_ms = round(
                    sum(v for k, v in timings.items() if k != "decode_crop_ms"), 1
                )
                if elapsed_ms <= 0:
                    elapsed_ms = 0.1
                timings["total_ms"] = elapsed_ms
                result = {
                    "text": text,
                    "confidence": confidence,
                    "lines": ordered,
                    "elapsed_ms": elapsed_ms,
                    "vertical": bool(vertical),
                    "line_count": len(ordered),
                    "detected_lines": len(raw_lines),
                    "ruby_dropped": ruby_dropped,
                    "ruby_dropped_count": len(ruby_dropped),
                    "ruby_filter_enabled": bool(filter_ruby),
                    "effective_device": effective,
                    "rec_variant": rec_variant,
                    "block_bbox": [
                        int(blk["origin"][0]),
                        int(blk["origin"][1]),
                        int(blk["origin"][0]) + int(blk["width"]),
                        int(blk["origin"][1]) + int(blk["height"]),
                    ],
                    "block_size": [int(blk["width"]), int(blk["height"])],
                    "timings_ms": timings,
                }
                result["block_index"] = int(blk["index"])
                results[int(blk["index"])] = result
                with self._state_lock:
                    self._inference_count += 1
                    self._last_elapsed_ms = elapsed_ms
                    self._last_rec_variant = rec_variant

    # -- task-280：多池共享队列调度（GPU / P 核 / E 核；NPU 预留）---------------------------------
    def build_pool_plan(
        self,
        *,
        ratio: float | None = None,
        mode: str = "hybrid",
        n_blocks: int | None = None,
    ) -> dict[str, Any]:
        """task-280：本次调度的池计划（不加载会话；ratio-test / 观测用）。

        返回 `pools`（每池 `id/workers/threads_per_worker/pin_cpus/enabled/weight/target`）、
        `gpu_target`、`cpu_target`、`reserved_p_cores`、`allow_e_cores`。
        `mode="cpu"`：无 GPU 池（GPU workers=0 / enabled=false）；`mode="hybrid"`：GPU 权重 r/(1+r)。
        `n_blocks` 给出时额外计算 `target`（目标块数；运行时池间可互抢）。
        """
        with self._state_lock:
            requested_threads = self._cpu_threads
            requested_workers = self._parallel_workers
            reserved_v = self._cpu_reserved_p_cores
            allow_v = self._allow_e_cores
            npu_w_v = float(self._npu_weight)
            npu_switch = bool(self._npu_enabled)
            use_ratio = _norm_hybrid_ratio(self._hybrid_ratio if ratio is None else ratio)
        topo = cpu_topology()
        cores = _cpu_count()
        providers = available_providers()
        spec = cpu_pool_specs(
            cpu_threads=requested_threads,
            parallel_workers=requested_workers,
            cores=cores,
            topology=topo,
            cpu_reserved_p_cores=reserved_v,
            allow_e_cores=allow_v,
            n_blocks=None,
        )
        eff_dev = effective_device_for("hybrid" if mode == "hybrid" else mode, providers)
        hybrid_ok = bool(mode == "hybrid" and eff_dev == "hybrid")
        # NPU 池：仅 hybrid 且 NPU EP 可用时启用（权重 = npu_weight；默认 2.0 ≈ 2 个大核）
        npu_info = None
        try:
            from . import npu as npu_mod  # noqa: PLC0415

            npu_info = npu_mod.probe(cpumodel=cpu_model() or "", include_pnp=False)
        except Exception:  # noqa: BLE001
            npu_info = None
        npu_avail = bool(isinstance(npu_info, dict) and npu_info.get("available"))
        # task-290（275HX 经验）：hybrid 的 NPU 池只在「EP 可用 且 能确认 NPU 设备就绪」（npu_usable）时启用；
        # 只有 EP 没驱动/没硬件 → 不把 NPU 计入权重（否则块会被分给会回退 CPU 的池）。旧/模拟探针无该字段→按 available。
        if isinstance(npu_info, dict) and "npu_usable" in npu_info:
            npu_avail = bool(npu_info.get("available") and npu_info.get("npu_usable"))
        # task-73：用户关闭 NPU（npu_enabled=false）→ 不启用 NPU 池/权重（available 仍如实报告）
        npu_active = bool(hybrid_ok and npu_avail and npu_switch)
        _plan_cpu_w = sum(int(x.get("workers") or 0) for x in (spec.get("pools") or []) if x.get("id") in {"p_cores", "e_cores"} and x.get("enabled"))
        cpu_skipped_h = bool(hybrid_ok and _plan_cpu_w <= 0)
        if cpu_skipped_h:
            cpu_share = 0.0
            if npu_active:
                _den = use_ratio + npu_w_v
                gpu_share = use_ratio / _den
                npu_share = npu_w_v / _den
            else:
                gpu_share = 1.0
                npu_share = 0.0
        elif npu_active:
            _den = use_ratio + 1.0 + npu_w_v
            gpu_share = use_ratio / _den
            cpu_share = 1.0 / _den
            npu_share = npu_w_v / _den
        else:
            gpu_share = use_ratio / (1.0 + use_ratio)
            cpu_share = 1.0 / (1.0 + use_ratio)
            npu_share = 0.0
        p = next((dict(x) for x in spec["pools"] if x["id"] == "p_cores"), None) or {
            "id": "p_cores", "workers": 0, "threads_per_worker": 1, "pin_cpus": [], "enabled": False,
        }
        e = next((dict(x) for x in spec["pools"] if x["id"] == "e_cores"), None) or {
            "id": "e_cores", "workers": 0, "threads_per_worker": 1, "pin_cpus": [], "enabled": False,
            "reason": "无 E 核（或未启用 allow_e_cores）",
        }
        gpu_enabled = bool((mode == "dml" and eff_dev == "dml") or hybrid_ok)
        if mode == "dml" and not gpu_enabled:
            p.update({"workers": 0, "enabled": False, "pin_cpus": []})
            e.update({"workers": 0, "enabled": False, "pin_cpus": []})
        cpu_active_total = int(p["workers"] if p.get("enabled") else 0) + int(e["workers"] if e.get("enabled") else 0)
        cpu_weight_total = 0.0 if mode == "dml" else (1.0 if not hybrid_ok else cpu_share)
        pools: list[dict[str, Any]] = []
        if gpu_enabled:
            pools.append({
                "id": "gpu", "workers": 1, "threads_per_worker": 1, "pin_cpus": [],
                "enabled": True, "available": True, "reason": "", "session": "dml",
                "max_batch": GPU_BATCH_MAX, "weight": round(1.0 if mode == "dml" else gpu_share, 4),
                "note": "1 DML session（批 ≤%d，按批串行）" % GPU_BATCH_MAX,
            })
        else:
            pools.append({
                "id": "gpu", "workers": 0, "threads_per_worker": 1, "pin_cpus": [], "enabled": False,
                "available": (DML_PROVIDER in set(providers)), "weight": 0.0,
                "reason": (
                    "DML 不可用（回退 CPU）" if mode == "hybrid"
                    else ("当前为 CPU-only 测量" if mode == "cpu" else "当前设备为 CPU（未启用 GPU 池）")
                ),
            })
        for item in (p, e):
            if item.get("enabled") and int(item.get("workers") or 0) > 0:
                item["weight"] = round((int(item["workers"]) / float(cpu_active_total or 1)) * cpu_weight_total, 4)
            else:
                item["weight"] = 0.0
            item.setdefault("available", True)
            item.setdefault("reason", "")
            pools.append(item)
        if npu_active:
            pools.append({
                "id": "npu", "workers": 1, "threads_per_worker": 1, "pin_cpus": [], "enabled": True,
                "available": True, "reason": "", "weight": round(npu_share, 4),
                "max_batch": NPU_BATCH, "ep": (npu_info or {}).get("ep"),
                "npu_equivalent_cores": NPU_WEIGHT_EQUIV, "weight_equiv": npu_w_v,
                "note": "NPU EP（1 session，批 ≤%d；等效权重 %.1f）" % (NPU_BATCH, npu_w_v),
            })
        else:
            pools.append({
                "id": "npu", "workers": 0, "threads_per_worker": 1, "pin_cpus": [], "enabled": False,
                "available": npu_avail, "weight": 0.0, "max_batch": NPU_BATCH,
                "reason": (
                    "NPU 已关闭（用户设置 npu_enabled=false；可点「开启 NPU」恢复）"
                    if (npu_avail and not npu_switch)
                    else (
                        "NPU 已可用（仅 hybrid 模式加入）"
                        if (npu_avail and not hybrid_ok)
                        else (
                            (npu_info or {}).get("reason")
                            if isinstance(npu_info, dict) and npu_info.get("reason")
                            else ("NPU 运行环境未安装（onnxruntime-openvino）")
                        )
                    )
                ),
                "npu_equivalent_cores": NPU_WEIGHT_EQUIV, "weight_equiv": npu_w_v,
            })
        gpu_target = 0
        cpu_target = 0
        npu_target = 0
        if n_blocks is not None and int(n_blocks) > 0:
            n = int(n_blocks)
            if npu_active and mode == "hybrid":
                npu_target = int(round(n * npu_share))
            remaining_after_npu = n - npu_target
            if gpu_enabled:
                if mode == "dml":
                    gpu_target = n
                elif cpu_skipped_h:
                    # CPU 跳过 → GPU 拿全部剩余块（GPU-only）
                    gpu_target = remaining_after_npu if npu_active else n
                elif npu_active:
                    gpu_target = max(1, min(remaining_after_npu - 1, int(round(n * gpu_share)))) if n >= 3 else n
                else:
                    gpu_target = max(1, min(n - 1, round(n * gpu_share))) if n >= 2 else n
            if mode == "dml":
                cpu_target = 0
            elif cpu_skipped_h:
                cpu_target = 0
            else:
                cpu_target = n - gpu_target - npu_target
            active_cpu = [x for x in pools if x["id"] in {"p_cores", "e_cores"} and x.get("enabled")]
            wsum = sum(int(x["workers"]) for x in active_cpu) or 1
            assigned = 0
            for i, x in enumerate(active_cpu):
                if i == len(active_cpu) - 1:
                    x["target"] = cpu_target - assigned
                elif x["id"] == "p_cores":
                    t = cpu_target - int(round(cpu_target * int(active_cpu[1]["workers"]) / float(wsum))) if len(active_cpu) > 1 else cpu_target
                    x["target"] = t
                    assigned += t
                else:
                    t = int(round(cpu_target * int(x["workers"]) / float(wsum)))
                    x["target"] = t
                    assigned += t
            for x in pools:
                if x["id"] == "gpu":
                    x["target"] = gpu_target
                elif x["id"] == "npu":
                    x["target"] = npu_target
        return {
            "mode": mode,
            "ratio": use_ratio,
            "gpu_share": round(gpu_share, 4),
            "cpu_share": round(cpu_share, 4),
            "hybrid_active": hybrid_ok,
            "effective_device": "cpu" if mode == "cpu" else eff_dev,
            "n_blocks": None if n_blocks is None else int(n_blocks),
            "reserved_p_cores": int(spec.get("reserved_p_cores") or 0),
            "allow_e_cores": bool(allow_v),
            "gpu_target": gpu_target if n_blocks is not None else None,
            "cpu_target": cpu_target if n_blocks is not None else None,
            "npu_target": npu_target if n_blocks is not None else None,
            "pools": pools,
            "npu_available": npu_avail,
            # task-73：npu_enabled = 本次实际启用（可用 + hybrid + 开关）；npu_switch = 用户开关原值
            "npu_enabled": npu_active,
            "npu_switch": npu_switch,
            "npu_active": npu_active,
            "npu_weight": npu_w_v,
            "cpu_skipped": bool(cpu_skipped_h),
            "npu_reason": (
                ""
                if (npu_avail and npu_active)
                else (
                    "NPU 已关闭（用户设置 npu_enabled=false；可点「开启 NPU」恢复）"
                    if (npu_avail and not npu_switch)
                    else (
                        "NPU 已可用（仅 hybrid 模式加入）"
                        if (npu_avail and not hybrid_ok)
                        else ((npu_info or {}).get("reason") if isinstance(npu_info, dict) else "NPU 运行环境未安装")
                    )
                )
            ),
            "_spec": spec,
        }

    def _build_cpu_pool_workers(
        self,
        pools: list[dict[str, Any]],
        *,
        workload: int | None = None,
        variant: str = REC_DEFAULT,
    ) -> list[tuple[str, LocalOcrEngine, int | None]]:
        """按 CPU 池计划建/取 worker：返回 `[(pool_id, worker_engine, pin_cpu), ...]`。

        P 池与 E 池分别按各自 pin 列表取 worker（物理核编号 → worker）；worker 由
        `_ensure_worker_pool_locked` 统一缓存（按总 worker 数取前 N 个 = P 池 + E 池）。
        `workload`（块数）用于按比例截断各池 worker 数（至少 1，总数 ≤ workload）。
        """
        pools = [p for p in pools if p.get("enabled") and int(p.get("workers") or 0) > 0]
        if not pools:
            return []
        tpw = int(pools[0].get("threads_per_worker") or 1)
        counts = [int(p["workers"]) for p in pools]
        if workload is not None and workload > 0 and sum(counts) > int(workload):
            limit = max(1, int(workload))
            wsum = sum(counts) or 1
            scaled = [max(1, int(math.floor(limit * c / wsum))) for c in counts]
            while sum(scaled) > limit:
                idx = max(range(len(scaled)), key=lambda k: scaled[k])
                scaled[idx] -= 1
            counts = scaled
        total = sum(counts)
        with self._pool_lock:
            workers = self._ensure_worker_pool_locked(total, tpw, variant)
        out: list[tuple[str, LocalOcrEngine, int | None]] = []
        offset = 0
        for pool, c in zip(pools, counts):
            pins = list(pool.get("pin_cpus") or [])
            for k in range(c):
                pin = int(pins[k]) if k < len(pins) else None
                out.append((str(pool["id"]), workers[offset + k], pin))
            offset += c
        return out

    def _dispatch_cpu_pools(
        self,
        pools: list[dict[str, Any]],
        items: list[tuple[int, np.ndarray, tuple[int, int], float]],
        results: list[dict[str, Any] | None],
        *,
        language: str | None = None,
    ) -> dict[str, Any]:
        """task-280：纯 CPU 多池共享队列：P 核池（+ E 核池若 allow_e_cores）各 worker 原子领 1 块。

        * 所有 CPU worker 共用一个全局 `next_index`（原子领块）；结果按块回填 → 同序。
        * 每个 worker 线程 `pin` 到自己所属池的物理核（P 池 = 保留后剩余 P 核；E 池 = E 核）。
        * 无 E 核 / 未开 E 核 → 只有 P 池。单块 / 单 worker 仍在这里（worker 独立 session）。
        * 异常隔离：单块失败写 `_block_error_result`；线程异常 → 剩余块主引擎串行补齐（不丢块）。
        """
        total = len(items)
        variant = rec_variant_for_language(language)
        entries = self._build_cpu_pool_workers(pools, workload=total, variant=variant)
        call_kwargs = {"language": language} if variant != REC_DEFAULT else {}
        lock = threading.Lock()
        next_index = 0
        counts: dict[str, int] = {}
        errors: list[str] = []

        def slot_worker(pid: str, engine: LocalOcrEngine, pin: int | None) -> None:
            nonlocal next_index
            if pin is not None:
                _pin_current_thread(int(pin))
            while True:
                with lock:
                    pos = next_index
                    next_index += 1
                if pos >= total:
                    break
                # 注意：闭包内统一用「模块级 helper」_run_one_block 处理单块（不在闭包里做多层解包/赋值），
                # 避免闭包同名变量产生 UnboundLocalError 被 except 吞掉而丢块。
                blk = items[pos]
                started = time.perf_counter()
                try:
                    _run_one_block(engine, blk, results, started, call_kwargs, variant)
                except Exception as exc:  # noqa: BLE001 - 单框失败不影响其它框
                    results[blk[0]] = engine._block_error_result(
                        blk[0], f"{type(exc).__name__}: {exc}", rec_variant=variant
                    )
                with lock:
                    counts[pid] = counts.get(pid, 0) + 1
                # 每次处理完一块让出 CPU（共享队列公平：避免拿到 GIL 的 worker 一人领完）
                if total > 1:
                    time.sleep(0)

        threads: list[threading.Thread] = []
        for k, (pid, worker, pin) in enumerate(entries):
            def run_slot(pid=pid, worker=worker, pin=pin) -> None:
                try:
                    slot_worker(pid, worker, pin)
                except Exception as exc:  # noqa: BLE001 - 线程级异常只记录
                    with lock:
                        errors.append(f"{pid}: {type(exc).__name__}: {exc}")

            threads.append(threading.Thread(target=run_slot, daemon=True, name=f"ocr-pool-{pid}-{k}"))
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        leftover = [it for it in items if results[it[0]] is None]
        if leftover:
            self._recognize_items_serial(leftover, results, language=language)
            counts["fallback_serial"] = counts.get("fallback_serial", 0) + len(leftover)
        stats = {
            "mode": "cpu_pools",
            "pools": [{"id": pid, "pin_cpu": pin} for pid, _w, pin in entries],
            "counts": dict(counts),
            "threads_expected": len(entries),
            "threads_pinned": len([1 for _pid, _w, pin in entries if pin is not None]),
            "errors": errors,
        }
        with self._state_lock:
            self._last_schedule = stats
        return stats

    def _recognize_items_hybrid(
        self,
        items: list[tuple[int, np.ndarray, tuple[int, int], float]],
        results: list[dict[str, Any] | None],
        *,
        ratio: float,
        workers: int,
        threads_per_worker: int,
        pin_cpus: list[int] | None = None,
        cpu_pools: list[dict[str, Any]] | None = None,
        cpu_skipped: bool = False,
    ) -> None:
        """task-280 多池共享队列调度：GPU 池（1 DML session，批 ≤16）+ CPU 池（P 核池 + 可选 E 核池）
        从**同一个全局队列**原子领块；`hybrid_ratio` = GPU:CPU 权重（目标块数），池间可余量互抢。

        * n = len(items)；GPU target = round(n * r/(1+r))，n≥2 clamp [1, n-1]；CPU target = n − GPU target。
        * `cpu_pools`：CPU 侧池规格（P/E 池）；None → 由 pin_cpus/workers 构造单一 P 池（兼容旧调用）。
        * **一个全局 FIFO `deque` 任务队列**（队首 = 前 n 个 index，任何池都可从队首取块；不切片段）：
          - CPU worker：原子领 1 块（失败重放块 priority → 队首）；持续到队列空；
          - GPU worker：每轮领 1 批（min(16, GPU 目标余量)）→ 按批串行跑 `_recognize_items_batched_dml`；
            目标余量拿完即停（不抢 CPU 目标）；CPU 池先去拿了 GPU 份额 → CPU 拿到的块数可 > cpu_target
            （GPU 的目标余量因此腾出来给 GPU，若此时队列已空则 GPU 提前停 → **池间余量互抢**）。
            批间 `time.sleep(0.001)` 让出调度，使 CPU worker 有机会先抢到份额（不依赖此 sleep 的正确性）。
        * GPU 批失败 → 清该批结果，块放回共享队列左端（标记 `retry`，CPU 池可抢；否则 GPU 重试 1 次，
          仍失败 → 末尾 `_recognize_items_serial` 兜底）。CPU 单块失败 → `_block_error_result`（不重试）。
        * 结束校验：队列残余 / 任何 None 结果 → `_recognize_items_serial` 补齐（**所有块都处理**）；
          结果按原 index 回填（同序）。
        * 仍**单个 DML session**（`_recognize_items_batched_dml` 内部 `_run_lock` 串行）。
        """
        import collections

        total = len(items)
        if total <= 0:
            return
        ratio_v = float(ratio)
        if cpu_skipped:
            gpu_target = total
            cpu_target = 0
        else:
            gpu_target = max(1, min(total - 1, round(total * ratio_v / (1.0 + ratio_v)))) if total >= 2 else 0
            cpu_target = total - gpu_target
        # ---- CPU 池规格 + 初始目标 ----
        if cpu_pools is None:
            pin_list = [int(c) for c in (pin_cpus or [])][: max(1, int(workers))]
            spec_pools: list[dict[str, Any]] = [{
                "id": "p_cores", "workers": max(1, int(workers)), "threads_per_worker": max(1, int(threads_per_worker)),
                "pin_cpus": pin_list, "enabled": True, "target": cpu_target,
            }]
        elif cpu_skipped:
            # 2026-12-26：全部核心保留 → 跳过 CPU：不建 CPU worker，纯 GPU 批（下面的 entries=[] 分支）
            spec_pools = []
        else:
            spec_pools = [dict(p) for p in cpu_pools if p.get("enabled") and int(p.get("workers") or 0) > 0]
            if not spec_pools:
                spec_pools = [{
                    "id": "p_cores", "workers": max(1, int(workers)), "threads_per_worker": max(1, int(threads_per_worker)),
                    "pin_cpus": [], "enabled": True, "target": cpu_target,
                }]
        # 每池实际 worker 数：按 cpu_target 截断（至少 1，总数 ≤ cpu_target）
        counts_w = [int(p["workers"]) for p in spec_pools]
        if cpu_target > 0 and sum(counts_w) > cpu_target:
            wsum = sum(counts_w) or 1
            scaled = [max(1, int(math.floor(cpu_target * c / wsum))) for c in counts_w]
            while sum(scaled) > cpu_target:
                idx = max(range(len(scaled)), key=lambda k: scaled[k])
                scaled[idx] -= 1
            counts_w = scaled
        entries_slim: list[tuple[str, int, int | None]] = []
        for pool, c in zip(spec_pools, counts_w):
            pins = list(pool.get("pin_cpus") or [])
            for k in range(c):
                entries_slim.append((str(pool["id"]), k, int(pins[k]) if k < len(pins) else None))
        # CPU worker 池（P + E）先就绪：可能抛 OcrUnavailableError（缺模型/依赖 → 调用方回退 CPU 逐页路径）
        if entries_slim:
            with self._pool_lock:
                worker_objs = self._ensure_worker_pool_locked(
                    len(entries_slim), max(1, int(threads_per_worker)), REC_DEFAULT
                )
            entries = [(pid, worker_objs[k], pin) for k, (pid, _kk, pin) in enumerate(entries_slim)]
        else:
            entries = []
        # ---- 共享队列：deque[(owner_pool, item)] + 目标 ----
        # 队列初始排布：GPU 目标份额的前 gpu_target 个块放队首（GPU 可立即领到 ≤16/批），其余在 16 之后。
        # 注意：队列本身共享（谁都可领队首块）；这只是一个**防饿死的初始提示**——GPU 一帧也没跑时，
        # 队首第一批（≤16）就是它的；CPU 抢得快 → GPU 目标余量通过没收在途块补齐。
        targets: dict[str, int] = {"gpu": gpu_target}
        if entries:
            pool_order = list(dict.fromkeys(pid for pid, _w, _pin in entries))
            for pid in pool_order:
                targets[pid] = int(round(cpu_target * sum(1 for e in entries if e[0] == pid) / float(len(entries))))
            if "p_cores" in pool_order and "e_cores" in pool_order:
                targets["p_cores"] = max(0, cpu_target - targets.get("e_cores", 0))
        else:
            pool_order = []
        claimed: dict[str, int] = {}
        # 全局 FIFO 队列：所有块都在同一个 deque 里，没有「归属」；池只由各自的领取规则决定拿多少。
        # 队列顺序 = 原 index 顺序（前 gpu_target 个块在最前 → GPU 首轮就能领到自己的批次）。
        tasks: collections.deque = collections.deque(("any", it) for it in items)
        if not entries:
            # 无 CPU worker（极端：workers≤0 或 CPU 池不可用）→ 纯 GPU 串行批（按批 ≤16；失败 serial 兜底）
            batches = [items[s : s + gpu_batch_size] for s in range(0, total, gpu_batch_size)]
            failed_b: list[tuple] = []
            for batch in batches:
                try:
                    self._recognize_items_batched_dml(batch, results, language=None)
                except Exception as exc:  # noqa: BLE001
                    for index, _c, _o, _m in batch:
                        results[index] = None
                    failed_b.extend(batch)
                    self._last_error = (
                        f"hybrid GPU 批失败，回退逐块串行: {type(exc).__name__}: {exc}"
                    )[:1000]
            if failed_b:
                failed_b.sort(key=lambda entry: entry[0])
                self._recognize_items_serial(failed_b, results, language=None)
            return
        tasks_lock = threading.Lock()  # 保护 tasks / claimed / inflight / retry 标记 / gpu_rounds
        # 读锁/写锁不需要：take_cpu/take_gpu/steal 均为短临界区（O(1)~O(16)），不存在长持锁。
        gpu_retry: dict[int, int] = {}
        gpu_failed: list[tuple] = []
        gpu_rounds: list[list[int]] = []
        gpu_batch_sizes: list[int] = []
        gpu_steals: list[int] = []
        counts: dict[str, int] = {}
        errors: list[str] = []
        gpu_batch_size = GPU_BATCH_MAX
        #: 主线程/GPU 线程：CPU 结果写入的「发版闸门」——GPU 没收在途块后（inflight=="gpu"）禁止 CPU 写回，
        #: 并且 CPU 写回必须在 tasks_lock 内检查（避免与 GPU 提交/没收竞态）。
        # inflight: index → 领取者池 id；GPU 没收后改为 "gpu"；GPU 提交/失败后删除、CPU 完成后删除。
        inflight: dict[int, str] = {}
        #: 在途任务：index → 领取者池 id（GPU 可从被抢占的 CPU 在途块里「没收」回自己的目标份额）
        inflight: dict[int, str] = {}

        def take_cpu(pool_id: str):
            """原子领 1 块：失败重放块优先（owner == "retry"）；然后任意剩余（队首优先）。
            领取即登记 inflight（GPU 可没收其目标份额；被没收的任务 CPU 完成后丢弃）。"""
            with tasks_lock:
                idx, picked = None, None
                for k, (owner, it) in enumerate(tasks):
                    if owner == "retry":
                        del tasks[k]
                        idx, picked = it[0], it
                        break
                if idx is None and tasks:
                    _owner, it = tasks.popleft()
                    idx, picked = it[0], it
                if idx is None or picked is None:
                    return None
                inflight[idx] = pool_id
                return picked

        def take_gpu(max_n: int) -> list[tuple]:
            """GPU 一次最多拿 min(16, GPU 目标余量)：从共享队列头部拿（任何池都可领队首块）。
            队列空但 GPU 目标余量还在（CPU 抢得比它还快）→ 从 CPU 在途块里「没收」其目标份额
            （CPU 完成后丢弃过期结果；被没收的块由 GPU 处理，不丢不重）。"""
            with tasks_lock:
                if max_n <= 0:
                    return []
                out: list[tuple] = []
                while tasks and len(out) < max_n:
                    _owner, it = tasks.popleft()
                    out.append(it)
                if len(out) < max_n:
                    victims = [i for i, p in reversed(list(inflight.items())) if p != "gpu"]
                    for i in victims:
                        if len(out) >= max_n:
                            break
                        out.append(items_by_index[i])
                        inflight[i] = "gpu"
                        gpu_steals.append(i)
                if os.environ.get("MOEFLOW_OCR_SCHED_DEBUG"):
                    sys.stderr.write(
                        f"[gpu] take max={max_n} got={len(out)} victims_left={sum(1 for p in inflight.values() if p != 'gpu')} "
                        f"q={len(tasks)}\n"
                    )
                if out:
                    claimed["gpu"] = claimed.get("gpu", 0) + len(out)
                return out

        # index → item 映射（没收在途任务时按 index 取回原 item）
        items_by_index = {it[0]: it for it in items}

        # 用独立的 Event 做起跑闸门（不是 Barrier）：线程级异常不会 BrokenBarrier 拖垮其它池
        start_gate = threading.Event()

        def gpu_worker() -> None:
            start_gate.wait()
            if os.environ.get("MOEFLOW_OCR_SCHED_DEBUG"):
                sys.stderr.write("[gpu] thread started\n")
            while True:
                # GPU 每轮领 1 批（≤16 且 ≤目标余量）。队列空但目标份额没拿够 → 没收 CPU 在途块补足。
                with tasks_lock:
                    room = gpu_target - claimed.get("gpu", 0)
                    qn = len(tasks)
                    cl = dict(claimed)
                if os.environ.get("MOEFLOW_OCR_SCHED_DEBUG"):
                    sys.stderr.write(f"[gpu] room={room} qlen={qn} claimed={cl}\n")
                batch = take_gpu(min(gpu_batch_size, room))
                if not batch:
                    break
                with tasks_lock:
                    gpu_rounds.append([it[0] for it in batch])
                    gpu_batch_sizes.append(len(batch))
                try:
                    # helper 自己拿 `_run_lock`（同一时刻仅此 DML session 在 Run）。GPU 线程是唯一写这批
                    # 块的地方（在 tasks_lock 内提交），失败时这些块还没有结果（None）。
                    self._recognize_items_batched_dml(batch, results, language=None)
                    with tasks_lock:
                        for entry in batch:
                            if inflight.get(entry[0]) == "gpu":
                                del inflight[entry[0]]
                except Exception as exc:  # noqa: BLE001 - 该批失败 → 块放回共享队列（CPU 可抢 / GPU 重试 1 次）
                    requeue: list[tuple] = []
                    giveup: list[tuple] = []
                    with tasks_lock:
                        for entry in batch:
                            idx = entry[0]
                            if inflight.get(idx) == "gpu":
                                results[idx] = None
                                inflight.pop(idx, None)
                            if gpu_retry.get(idx, 0) < 1:
                                gpu_retry[idx] = gpu_retry.get(idx, 0) + 1
                                requeue.append(("retry", entry))
                            else:
                                giveup.append(entry)
                        for entry in requeue:
                            tasks.appendleft(entry)
                        gpu_failed.extend(giveup)
                        # 失败批不计入 GPU 目标（残块放回队列 → CPU 池可抢 / GPU 重试 1 次 / serial 兜底）
                        claimed["gpu"] = max(0, claimed.get("gpu", 0) - len(batch))
                        self._last_error = (
                            f"hybrid GPU 批失败，回退逐块串行: {type(exc).__name__}: {exc}"
                        )[:1000]

        def cpu_worker(pid: str, engine: LocalOcrEngine, pin: int | None) -> None:
            if pin is not None:
                _pin_current_thread(int(pin))
            start_gate.wait()
            while True:
                item = take_cpu(pid)
                if item is None:
                    break
                idx = item[0]
                started = time.perf_counter()
                try:
                    result = engine._recognize_bgr(
                        item[1],
                        origin=item[2],
                        started=started,
                        extra_timings={"decode_crop_ms": item[3]},
                    )
                except Exception as exc:  # noqa: BLE001 - 单块失败不影响其它框
                    result = engine._block_error_result(
                        idx, f"{type(exc).__name__}: {exc}", rec_variant=REC_DEFAULT
                    )
                result["block_index"] = idx
                with tasks_lock:
                    if inflight.get(idx) == pid:
                        # 未被 GPU 没收 → 回填（归属池 = 初始领取池）；被没收（inflight=="gpu"）→ 丢弃过期 CPU 结果
                        results[idx] = result
                        del inflight[idx]
                        counts[pid] = counts.get(pid, 0) + 1
                    elif os.environ.get("MOEFLOW_OCR_SCHED_DEBUG"):
                        sys.stderr.write(f"[cpu-pool] {pid} skip write idx={idx} inflight={inflight.get(idx)}\n")
                if total > 1:
                    time.sleep(0)  # 让出 CPU（共享队列公平）

        threads: list[threading.Thread] = []
        for k, (pid, worker, pin) in enumerate(entries):
            def run_cpu(pid=pid, worker=worker, pin=pin) -> None:
                try:
                    cpu_worker(pid, worker, pin)
                except Exception as exc:  # noqa: BLE001
                    with tasks_lock:
                        errors.append(f"{pid}: {type(exc).__name__}: {exc}")

            threads.append(threading.Thread(target=run_cpu, daemon=True, name=f"ocr-hybrid-{pid}-{k}"))
        threads.insert(0, threading.Thread(target=gpu_worker, daemon=True, name="ocr-hybrid-gpu"))
        for t in threads:
            t.start()
        # 让所有线程先就位（CPU pin 完成后再同时起跑）；不设限时：卡住的线程由各自异常隔离
        time.sleep(0.002)
        start_gate.set()
        for t in threads:
            t.join()
        # 兜底：队列残余 / GPU 二次失败 / 任何结果为 None（线程异常等）→ 主引擎串行补齐（不丢块、不崩）
        leftover: list[tuple] = []
        with tasks_lock:
            while tasks:
                _owner, it = tasks.popleft()
                leftover.append(it)
        leftover.extend(gpu_failed)
        seen = {it[0] for it in leftover}
        for it in items:
            if it[0] not in seen and results[it[0]] is None:
                leftover.append(it)
        if leftover:
            leftover.sort(key=lambda entry: entry[0])
            self._recognize_items_serial(leftover, results, language=None)
            with tasks_lock:
                claimed["fallback_serial"] = claimed.get("fallback_serial", 0) + len(leftover)
        # 各池完成计数：CPU 侧在 cpu_worker 里按 inflight 校验后记 counts[pid]；GPU 侧 = 成功完成批的块数；
        # claimed 保留「已领取/已提交」的账面数（GPU 含失败批退回），counts 是真实完成数（供测试/观测）。
        total_counts = dict(counts)
        gpu_done = int(claimed.get("gpu", 0))
        if gpu_done:
            total_counts["gpu"] = gpu_done
        if claimed.get("fallback_serial"):
            total_counts["fallback_serial"] = int(claimed.get("fallback_serial", 0))
        stats = {
            "mode": "hybrid_pools",
            "ratio": ratio_v,
            "targets": {k: v for k, v in targets.items()},
            "claimed": dict(claimed),
            "counts": total_counts,
            "gpu_batches": [len(b) for b in gpu_rounds],
            "gpu_batch_sizes": list(gpu_batch_sizes),
            "gpu_steals": list(gpu_steals),
            "cpu_pools": [
                {"id": p["id"], "workers": int(p["workers"]), "pin_cpus": list(p.get("pin_cpus") or [])}
                for p in spec_pools
            ],
            "threads_expected": len(entries) + 1,
            "errors": errors,
        }
        with self._state_lock:
            self._last_schedule = stats

    def _recognize_single_crop(
        self,
        crop: np.ndarray,
        *,
        origin: tuple[int, int] = (0, 0),
        started: float | None = None,
        extra_timings: dict[str, float] | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        """单块入口（`recognize_block` / `recognize_page(blocks=None)`）：DML + dml_batch 时
        块内多行 rec 也走同宽 batch（det 单块同原逻辑）；失败/非 DML 回退旧 `_recognize_bgr`。"""
        rec_variant = rec_variant_for_language(language)
        if self._dml_batch and rec_variant == REC_DEFAULT:
            try:
                snapshot = self._ensure_sessions_for(rec_variant)
                if snapshot[5] == "dml":
                    crop_ms = float((extra_timings or {}).get("decode_crop_ms", 0.0) or 0.0)
                    results: list[dict[str, Any] | None] = [None]
                    self._recognize_items_batched_dml(
                        [(0, crop, origin, crop_ms)], results, language
                    )
                    res = results[0]
                    if isinstance(res, dict) and "error" not in res:
                        res.pop("block_index", None)
                        return res
            except Exception as exc:  # noqa: BLE001 - 回退旧逐块路径
                self._last_error = (
                    f"DML 批处理单块失败，回退逐块路径: {type(exc).__name__}: {exc}"
                )[:1000]
        call_kwargs = {"language": language} if rec_variant != REC_DEFAULT else {}
        return self._recognize_bgr(
            crop,
            origin=origin,
            started=started,
            extra_timings=extra_timings,
            **call_kwargs,
        )

    def _require_rec_variant_available(self, variant: str) -> None:
        """非默认 rec（korean）的可用性前置检查：缺失 → 明确错误，不静默回退 medium 字典。"""
        variant = _norm_rec_variant(variant)
        if variant == REC_DEFAULT:
            return
        det_path = self.model_paths()["det"]
        missing = (
            [str(det_path)] if not det_path.is_file() else []
        ) + self.missing_rec_model_files(variant)
        if missing:
            reason = "OCR 模型文件缺失（Korean rec）: " + ", ".join(missing)
            raise OcrUnavailableError(reason, reason=reason)
        missing_deps = _missing_dependencies()
        if missing_deps:
            reason = "缺少 OCR 依赖: " + ", ".join(missing_deps)
            raise OcrUnavailableError(reason, reason=reason)

    # -- task-242：跨页 hybrid（全局块队列 + 全局 GPU 预算）--------------------------
    def recognize_blocks_pages(
        self,
        pages: Sequence[tuple[bytes, Sequence[dict[str, Any] | Sequence[float]]]],
        *,
        padding: float = DEFAULT_PADDING_RATIO,
        language: str | None = None,
        ratio: float | None = None,
        mode: str | None = None,
    ) -> list[list[dict[str, Any]]]:
        """task-242/244 跨页识别（hybrid 全局队列；可 ratio 覆盖；可仅 CPU / 仅 DML 测量）。

        `pages`: `[(image_bytes, blocks), ...]`；返回与 pages 同序的 `list[list[result]]`，
        每页结果同 `recognize_blocks` 同序同字段（`block_index` 为页内 0..n-1）。

        `mode`:
          * None / "hybrid"（默认）：device=="hybrid" + DML 生效 + dml_batch 开 + default rec →
            跨页 hybrid（gpu_target=round(total*r/(1+r))；GPU 批≤16；CPU auto worker 池抢剩余）；
            其它情况回退逐页 `recognize_blocks`（语义同旧）。
          * "cpu"：仅 CPU worker 池（auto 8×1 pin；跨页全局队列）逐块 **`_recognize_bgr`**；不碰 DML。
          * "dml"：仅 DML（现有 DML session，全 GPU `_recognize_items_batched_dml`；不建新 session）。
        `ratio`: 覆盖本次 hybrid 预算（1–20，0.5 步长，clamp；**不修改** `self._hybrid_ratio`）；
                 None → 用当前 `self._hybrid_ratio`。mode="cpu"/"dml" 时忽略。
        """
        page_list = list(pages)
        if not page_list:
            return []
        variant = rec_variant_for_language(language)
        if variant != REC_DEFAULT:
            self._require_rec_variant_available(variant)
        mode_norm = str(mode or "hybrid").strip().lower()
        if mode_norm in {"", "auto"}:
            mode_norm = "hybrid"
        if mode_norm not in {"hybrid", "cpu", "dml"}:
            raise ValueError(f"mode 必须是 hybrid / cpu / dml（收到 {mode!r}）")
        with self._state_lock:
            device_setting = self._device
        cross = False
        if mode_norm in {"cpu", "dml"}:
            cross = True  # 测量模式：不看 device（同一引擎现有池/会话）
        elif device_setting == "hybrid" and self._dml_batch and variant == REC_DEFAULT:
            try:
                snap = self._ensure_sessions_for(variant)
                cross = (snap[5] or "cpu") == "dml"
            except Exception:  # noqa: BLE001 - 交给逐页路径按原语义抛出/记错
                cross = False
        if not cross:
            return [
                self.recognize_blocks(pb, blocks, padding=padding, language=language)
                for pb, blocks in page_list
            ]

        batch_started = time.perf_counter()
        all_results: list[dict[str, Any] | None] = []
        items: list[tuple[int, np.ndarray, tuple[int, int], float]] = []
        page_slices: list[tuple[int, int]] = []
        for pb, blocks in page_list:
            if isinstance(blocks, (str, bytes, bytearray)) or not isinstance(blocks, Sequence):
                raise OcrInputError("blocks 必须是序列（dict / vertices / bbox）")
            block_list = list(blocks)
            image = decode_image_bgr(pb)
            height, width = image.shape[:2]
            first = len(all_results)
            for block in block_list:
                gidx = len(all_results)
                all_results.append(None)
                started = time.perf_counter()
                try:
                    if isinstance(block, dict):
                        vertices = block.get("vertices")
                        bbox_px = block.get("bbox_px", block.get("pixel"))
                        pad = float(block.get("padding", padding))
                    else:
                        vertices = block
                        bbox_px = None
                        pad = float(padding)
                    bbox = resolve_block_bbox(width, height, vertices, bbox_px=bbox_px, padding=pad)
                except Exception as exc:  # noqa: BLE001 - 单框坐标非法不拖垮整页
                    all_results[gidx] = self._block_error_result(
                        gidx, f"{type(exc).__name__}: {exc}", rec_variant=variant
                    )
                    continue
                x0, y0, x1, y1 = bbox
                crop = np.ascontiguousarray(image[y0:y1, x0:x1])
                crop_ms = round((time.perf_counter() - started) * 1000, 3)
                items.append((gidx, crop, (x0, y0), crop_ms))
            page_slices.append((first, len(all_results)))
        total = len(all_results)
        if not items:
            return [
                [r for r in all_results[first:last] if r is not None]
                for first, last in page_slices
            ]

        cross_done = False
        if mode_norm == "cpu":
            # task-280：仅 CPU → P 核池（+ E 核池若 allow_e_cores）共享全局队列（不碰 DML）
            lang_arg = language if variant != REC_DEFAULT else None
            cpu_mode_plan = self.build_pool_plan(mode="cpu", n_blocks=total)
            cpu_pools = [p for p in cpu_mode_plan["pools"] if p["id"] in {"p_cores", "e_cores"}]
            try:
                self._dispatch_cpu_pools(cpu_pools, items, all_results, language=lang_arg)
                cross_done = True
            except Exception as exc:  # noqa: BLE001 - 纯 CPU 多池失败 → 逐页旧路径
                self._last_error = (
                    f"跨页 CPU 多池失败，回退逐页路径: {type(exc).__name__}: {exc}"
                )[:1000]
                cross_done = False
        elif mode_norm == "dml":
            # 仅 DML：复用现有 DML session（单一 session，不新建）
            snapshot = self._ensure_sessions_for(variant)
            if (snapshot[5] or "cpu") != "dml":
                raise OcrError("DML 不可用：无法进行 DML-only 测量")
            if self._dml_batch and variant == REC_DEFAULT:
                self._recognize_items_batched_dml(items, all_results, language=None)
            else:
                self._recognize_items_serial(
                    items, all_results, language=language if variant != REC_DEFAULT else None
                )
            cross_done = True
        else:
            use_ratio = _norm_hybrid_ratio(self._hybrid_ratio if ratio is None else ratio)
            plan_h = self.build_pool_plan(ratio=use_ratio, mode="hybrid", n_blocks=total)
            cpu_pools = [p for p in plan_h["pools"] if p["id"] in {"p_cores", "e_cores"}]
            cpu_workers = sum(int(p["workers"]) for p in cpu_pools if p.get("enabled"))
            threads_per_worker = int(next((p["threads_per_worker"] for p in cpu_pools if p.get("enabled")), 1) or 1)
            cpu_skipped_cross = bool(total >= 2 and cpu_workers <= 0 and plan_h.get("cpu_skipped"))
            if total >= 2 and (cpu_workers >= 1 or cpu_skipped_cross):
                try:
                    _hkw: dict[str, Any] = dict(
                        ratio=use_ratio,
                        workers=cpu_workers,
                        threads_per_worker=max(1, threads_per_worker),
                    )
                    if cpu_skipped_cross:
                        _hkw["cpu_skipped"] = True
                    try:
                        import inspect as _inspect  # noqa: PLC0415

                        _sig = _inspect.signature(self._recognize_items_hybrid)
                        if "cpu_pools" in _sig.parameters or any(
                            p.kind is _inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values()
                        ):
                            _hkw["cpu_pools"] = cpu_pools
                        else:
                            _hkw["pin_cpus"] = next(
                                (p.get("pin_cpus") for p in cpu_pools if p.get("enabled")), None
                            )
                    except (TypeError, ValueError):  # pragma: no cover
                        pass
                    self._recognize_items_hybrid(items, all_results, **_hkw)
                    cross_done = True
                except Exception as exc:  # noqa: BLE001 - 跨页调度失败 → 逐页旧路径（语义同旧）
                    self._last_error = (
                        f"跨页 hybrid 失败，回退逐页路径: {type(exc).__name__}: {exc}"
                    )[:1000]
        if not cross_done:
            return [
                self.recognize_blocks(pb, blocks, padding=padding, language=language)
                for pb, blocks in page_list
            ]

        out: list[list[dict[str, Any]]] = []
        for page_no, (first, last) in enumerate(page_slices):
            page_results: list[dict[str, Any]] = []
            page_pb, page_blocks = page_list[page_no]
            for local_index in range(last - first):
                result = all_results[first + local_index]
                if not isinstance(result, dict) or result.get("block_index") != first + local_index:
                    # 兜底：结果缺失（不应发生）→ 该块重跑一次单块识别，避免错位/丢块
                    try:
                        fixed = self.recognize_blocks(
                            page_pb, [page_blocks[local_index]], padding=padding, language=language
                        )
                        if fixed and isinstance(fixed[0], dict):
                            result = fixed[0]
                    except Exception:  # noqa: BLE001
                        result = None
                if not isinstance(result, dict):
                    result = self._block_error_result(
                        local_index, "跨页识别无结果", rec_variant=variant
                    )
                else:
                    result["block_index"] = local_index  # 页内索引（内部用全局索引）
                page_results.append(result)
            out.append(page_results)
        ok = sum(1 for page in out for r in page if "error" not in r)
        wall_ms = round((time.perf_counter() - batch_started) * 1000, 1)
        with self._state_lock:
            self._inference_count += ok
            self._last_elapsed_ms = wall_ms
            self._last_rec_variant = variant
        return out

    def recognize_blocks(
        self,
        image_bytes: bytes,
        blocks: Sequence[dict[str, Any] | Sequence[float]],
        *,
        padding: float = DEFAULT_PADDING_RATIO,
        language: str | None = None,
    ) -> list[dict[str, Any]]:
        """按框并行识别整页（task-228）：decode 一次 → 每框 crop → CPU worker 池并行（顺序保持）。

        block 形态同 `recognize_page`：`{"vertices": [...]}` / `{"bbox_px": [...]}` /
        `{"pixel": [...]}` / `{"padding": ...}`，或直接给 vertices 序列。
        返回与输入**同序**的列表（每项含 `block_index`）。单框坐标非法或推理失败**不抛异常**：
        该项返回 `{"block_index": i, "error": "..."}`，其余继续；图片无法解码 / 模型不可用等
        整体性错误仍抛 `OcrInputError` / `OcrUnavailableError`。

        并行计划（`settings.resolve_worker_plan`）：
        * CPU：workers = min(parallel_workers 上限, 块数, 线程预算)；每 worker 独立 det/rec
          session；auto = P 核数 × 1 线程（pin 每 P 核 1 逻辑）；显式 N → `threads_per_worker =
          max(1, 预算 // min(N, 预算))`。
        * `parallel_workers=1`、`len(blocks)<=1` 或 DML 生效 → 原串行路径（主 session 全预算线程，
          单块不退化；DML 单 session 不并发 Run）。
        """
        if isinstance(blocks, (str, bytes, bytearray)) or not isinstance(blocks, Sequence):
            raise OcrInputError("blocks 必须是序列（dict / vertices / bbox）")
        block_list = list(blocks)
        if not block_list:
            return []
        variant = rec_variant_for_language(language)
        if variant != REC_DEFAULT:
            self._require_rec_variant_available(variant)
        image = decode_image_bgr(image_bytes)
        height, width = image.shape[:2]
        results: list[dict[str, Any] | None] = [None] * len(block_list)
        items: list[tuple[int, np.ndarray, tuple[int, int], float]] = []
        for index, block in enumerate(block_list):
            started = time.perf_counter()
            try:
                if isinstance(block, dict):
                    vertices = block.get("vertices")
                    bbox_px = block.get("bbox_px", block.get("pixel"))
                    pad = float(block.get("padding", padding))
                else:
                    vertices = block
                    bbox_px = None
                    pad = float(padding)
                bbox = resolve_block_bbox(width, height, vertices, bbox_px=bbox_px, padding=pad)
            except Exception as exc:  # noqa: BLE001 - 单框坐标非法不拖垮整页
                results[index] = self._block_error_result(
                    index, f"{type(exc).__name__}: {exc}", rec_variant=variant
                )
                continue
            x0, y0, x1, y1 = bbox
            crop = np.ascontiguousarray(image[y0:y1, x0:x1])
            crop_ms = round((time.perf_counter() - started) * 1000, 3)
            items.append((index, crop, (x0, y0), crop_ms))
        if not items:
            return [r for r in results if r is not None]

        with self._state_lock:
            device_setting = self._device
            requested_threads = self._cpu_threads
            requested_workers = self._parallel_workers
            reserved_v = self._cpu_reserved_p_cores
            allow_v = self._allow_e_cores
        if device_setting == "cpu":
            effective = "cpu"
        else:
            # dml / auto：实际加载确认（可能初始化失败 → 回退 cpu；复用同一快照语义）
            snapshot = self._ensure_sessions_for(variant)
            effective = snapshot[5] or "cpu"
        plan = resolve_worker_plan(
            cpu_threads=requested_threads,
            parallel_workers=requested_workers,
            n_blocks=len(block_list),
            cores=_cpu_count(),
            effective_device=("cpu" if device_setting == "hybrid" else effective),
            topology=cpu_topology(),
            cpu_reserved_p_cores=reserved_v,
            allow_e_cores=allow_v,
        )
        workers = int(plan["workers"])
        threads_per_worker = int(plan["threads_per_worker"])
        batch_started = time.perf_counter()
        # task-280：hybrid = 多池共享队列（GPU 批 + P 核池 + 可选 E 核池）并发
        # 2026-12-26：全部核心保留（workers=0）→ CPU 跳过，不再要求 cpu_workers 模式（GPU-only）
        cpu_skipped_hybrid = bool(
            device_setting == "hybrid" and effective == "dml" and workers <= 0 and variant == REC_DEFAULT
        )
        hybrid_active = bool(
            device_setting == "hybrid"
            and effective == "dml"
            and self._dml_batch
            and variant == REC_DEFAULT
            and len(items) >= 2
            and ((plan["mode"] == "cpu_workers" and workers >= 1) or cpu_skipped_hybrid)
        )
        hybrid_done = False
        if hybrid_active:
            try:
                _hybrid_kwargs: dict[str, Any] = dict(
                    ratio=self._hybrid_ratio,
                    workers=workers,
                    threads_per_worker=threads_per_worker,
                    pin_cpus=plan.get("pin_cpus"),
                )
                # task-280：多池规格（P 核池 + 可选 E 核池）；若调用方/monkeypatch 的
                # `_recognize_items_hybrid` 只接受旧签名（无 cpu_pools）→ 退回旧参数（兼容测试/旧补丁）
                try:
                    import inspect as _inspect  # noqa: PLC0415

                    _sig = _inspect.signature(self._recognize_items_hybrid)
                    if "cpu_pools" in _sig.parameters or any(
                        p.kind is _inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values()
                    ):
                        hybrid_plan = self.build_pool_plan(ratio=self._hybrid_ratio, mode="hybrid", n_blocks=None)
                        _hybrid_kwargs["cpu_pools"] = [
                            p for p in hybrid_plan["pools"] if p["id"] in {"p_cores", "e_cores"}
                        ]
                        if cpu_skipped_hybrid and "cpu_skipped" in _sig.parameters:
                            _hybrid_kwargs["cpu_skipped"] = True
                except (TypeError, ValueError):  # pragma: no cover - 内建/不可内省
                    pass
                self._recognize_items_hybrid(items, results, **_hybrid_kwargs)
                hybrid_done = True
            except Exception as exc:  # noqa: BLE001 - hybrid 初始化/调度失败 → 回退既有路径
                self._last_error = (
                    f"hybrid 调度失败，回退既有路径: {type(exc).__name__}: {exc}"
                )[:1000]
                for idx, _crop, _origin, _crop_ms in items:
                    results[idx] = None
        if not hybrid_done and plan["mode"] == "cpu_workers":
            # task-280：CPU-only / 回退 → P 核池（+ E 池若 allow_e_cores）共享队列
            try:
                self._dispatch_cpu_pools(
                    plan.get("pools") or [],
                    items,
                    results,
                    language=language if variant != REC_DEFAULT else None,
                )
            except Exception as exc:  # noqa: BLE001 - 多池失败 → 主引擎串行兜底（不丢块）
                self._last_error = (
                    f"CPU 多池调度失败，回退串行: {type(exc).__name__}: {exc}"
                )[:1000]
                self._recognize_items_serial(
                    items, results, language=language if variant != REC_DEFAULT else None
                )
        elif not hybrid_done:
            # 先确保该 rec 变体可用/已加载：失败在批次层抛出（不变成逐框 error）
            snapshot = self._ensure_sessions_for(variant)
            effective_now = snapshot[5] or "cpu"
            used_batch = False
            if self._dml_batch and effective_now == "dml" and variant == REC_DEFAULT:
                try:
                    self._recognize_items_batched_dml(
                        items, results, language=language if variant != REC_DEFAULT else None
                    )
                    used_batch = True
                except Exception as exc:  # noqa: BLE001 - 批处理失败 → 回退旧逐块串行
                    self._last_error = (
                        f"DML 批处理失败，回退逐块路径: {type(exc).__name__}: {exc}"
                    )[:1000]
                    for idx, _crop, _origin, _crop_ms in items:
                        results[idx] = None
            if not used_batch:
                self._recognize_items_serial(
                    items, results, language=language if variant != REC_DEFAULT else None
                )
        if any(r is None for r in results):
            # 兜底：多池调度异常导致个别块无结果 → 主引擎串行补齐（不丢块）
            missing = [it for it in items if results[it[0]] is None]
            if missing:
                try:
                    self._recognize_items_serial(
                        missing, results, language=language if variant != REC_DEFAULT else None
                    )
                except Exception:  # noqa: BLE001
                    pass
        wall_ms = round((time.perf_counter() - batch_started) * 1000, 1)
        ok = sum(1 for r in results if isinstance(r, dict) and "error" not in r)
        with self._state_lock:
            self._inference_count += ok
            self._last_elapsed_ms = wall_ms
            self._last_rec_variant = variant
        return [r for r in results if r is not None]

    def _recognize_bgr(
        self,
        img: np.ndarray,
        *,
        origin: tuple[int, int] = (0, 0),
        started: float | None = None,
        extra_timings: dict[str, float] | None = None,
        language: str | None = None,
    ) -> dict[str, Any]:
        """块 BGR 图 → 行检测 → 裁正 → rec → CTC → 合并（无 sleep）。"""
        import cv2  # noqa: PLC0415 - 可选依赖（available=false 时前面已抛错）

        entry = time.perf_counter() if started is None else started
        rec_variant = rec_variant_for_language(language)
        timings: dict[str, float] = dict(extra_timings or {})
        origin_x, origin_y = int(origin[0]), int(origin[1])
        height, width = img.shape[:2]

        # ---- det 预处理（照 bench：按 32 向上取整、BGR /255、mean/std、CHW） ----
        t0 = time.perf_counter()
        multiple = DET_RESIZE_MULTIPLE
        resized_w = int(math.ceil(width / multiple) * multiple)
        resized_h = int(math.ceil(height / multiple) * multiple)
        resized = cv2.resize(img, (resized_w, resized_h), interpolation=cv2.INTER_LINEAR).astype(
            np.float32
        )
        resized *= 1.0 / 255.0
        resized -= np.asarray(DET_MEAN, dtype=np.float32)
        resized /= np.asarray(DET_STD, dtype=np.float32)
        det_x = np.ascontiguousarray(resized.transpose(2, 0, 1)[None, ...])
        t1 = time.perf_counter()
        timings["det_preprocess_ms"] = round((t1 - t0) * 1000, 3)

        # ---- 单 session 不并发 Run：det + 全部 rec 在同一把锁内顺序执行 ----
        effective = "cpu"
        with self._run_lock:
            det_session, rec_session, characters, det_input, rec_input, effective = (
                self._ensure_sessions_for(rec_variant)
            )
            if characters is None:  # pragma: no cover - _ensure_sessions 保证
                raise OcrError(f"rec 字典未加载（variant={rec_variant}）")

            try:
                det_out = det_session.run(None, {det_input: det_x})[0]
            except Exception as exc:  # noqa: BLE001
                self._last_error = f"det 推理失败: {type(exc).__name__}: {exc}"[:1000]
                raise OcrError(f"OCR det 推理失败: {type(exc).__name__}: {exc}") from exc
            t2 = time.perf_counter()
            timings["det_infer_ms"] = round((t2 - t1) * 1000, 3)

            pred = det_out[0, 0, :, :]
            bitmap = pred > float(DET_THRESH)
            boxes, det_scores = pp.boxes_from_bitmap(
                pred,
                bitmap,
                width,
                height,
                box_thresh=DET_BOX_THRESH,
                unclip_ratio=DET_UNCLIP_RATIO,
                max_candidates=DET_MAX_CANDIDATES,
            )
            t3 = time.perf_counter()
            timings["det_postprocess_ms"] = round((t3 - t2) * 1000, 3)

            raw_lines: list[dict[str, Any]] = []
            rec_pre_ms = rec_infer_ms = rec_decode_ms = 0.0
            for box, det_score in zip(boxes, det_scores):
                a = time.perf_counter()
                crop = pp.get_rotate_crop_image(img, box)
                ratio = crop.shape[1] / float(crop.shape[0])
                img_w = max(REC_BASE_W, int(math.ceil(REC_IMG_H * ratio)))
                rec_x = np.ascontiguousarray(
                    pp.resize_norm_rec(crop, REC_IMG_H, img_w)[None, ...]
                )
                b = time.perf_counter()
                try:
                    rec_out = rec_session.run(None, {rec_input: rec_x})[0]
                except Exception as exc:  # noqa: BLE001
                    self._last_error = f"rec 推理失败: {type(exc).__name__}: {exc}"[:1000]
                    raise OcrError(f"OCR rec 推理失败: {type(exc).__name__}: {exc}") from exc
                c = time.perf_counter()
                text, confidence = pp.ctc_decode(rec_out, characters)
                d = time.perf_counter()
                rec_pre_ms += b - a
                rec_infer_ms += c - b
                rec_decode_ms += d - c
                page_box = [
                    [int(point[0]) + origin_x, int(point[1]) + origin_y] for point in box.tolist()
                ]
                raw_lines.append(
                    {
                        "text": text,
                        "confidence": round(float(confidence), 6),
                        "det_score": round(float(det_score), 6),
                        "box": page_box,
                        "bbox": [
                            min(p[0] for p in page_box),
                            min(p[1] for p in page_box),
                            max(p[0] for p in page_box),
                            max(p[1] for p in page_box),
                        ],
                    }
                )
            timings["rec_preprocess_ms"] = round(rec_pre_ms * 1000, 3)
            timings["rec_infer_ms"] = round(rec_infer_ms * 1000, 3)
            timings["rec_decode_ms"] = round(rec_decode_ms * 1000, 3)

        # ---- 块内合并（过滤空文本行；空行仍计入 detected_lines） ----
        t4 = time.perf_counter()
        nonempty = [line for line in raw_lines if str(line["text"]).strip()]
        with self._state_lock:
            filter_ruby = bool(self._filter_ruby)
        ruby_dropped: list[dict[str, Any]] = []
        if filter_ruby:
            # task-225：先滤掉小号 kana-only 注音行（邻近主行保护），再合并正文
            nonempty, ruby_dropped = pp.filter_ruby_lines(nonempty)
        t4b = time.perf_counter()
        text, ordered, vertical = pp.merge_lines(nonempty)
        t5 = time.perf_counter()
        timings["ruby_filter_ms"] = round((t4b - t4) * 1000, 3)
        timings["merge_ms"] = round((t5 - t4b) * 1000, 3)
        elapsed_ms = round((t5 - entry) * 1000, 1)
        timings["total_ms"] = elapsed_ms
        confidence = (
            round(float(statistics.fmean(line["confidence"] for line in ordered)), 6)
            if ordered
            else 0.0
        )
        with self._state_lock:
            self._inference_count += 1
            self._last_elapsed_ms = elapsed_ms
            self._last_rec_variant = rec_variant
        return {
            "text": text,
            "confidence": confidence,
            "lines": ordered,
            "elapsed_ms": elapsed_ms,
            "vertical": bool(vertical),
            "line_count": len(ordered),
            "detected_lines": len(raw_lines),
            "ruby_dropped": ruby_dropped,
            "ruby_dropped_count": len(ruby_dropped),
            "ruby_filter_enabled": bool(filter_ruby),
            "effective_device": effective,
            "rec_variant": rec_variant,
            "block_bbox": [origin_x, origin_y, origin_x + width, origin_y + height],
            "block_size": [int(width), int(height)],
            "timings_ms": timings,
        }


# ---------------------------------------------------------------------------
# 进程单例
# ---------------------------------------------------------------------------
_ENGINE: LocalOcrEngine | None = None
_ENGINE_LOCK = threading.Lock()


def get_engine() -> LocalOcrEngine:
    """进程内 OCR 引擎单例（app 启动时已按 ocr_settings.json 应用 device/threads）。"""
    global _ENGINE
    if _ENGINE is None:
        with _ENGINE_LOCK:
            if _ENGINE is None:
                _ENGINE = LocalOcrEngine()
    return _ENGINE


def reset_engine() -> None:
    """丢弃单例（测试 / 切换模型目录用）；下次 `get_engine()` 重新创建并惰性加载。"""
    global _ENGINE
    with _ENGINE_LOCK:
        engine = _ENGINE
        _ENGINE = None
    if engine is not None:
        engine.close()
