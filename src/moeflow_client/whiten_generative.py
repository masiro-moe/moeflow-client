"""R26：生成式涂白层（LaMa-Manga fp16 ONNX；R31 起可按设置选择算力，R32 起可用 DirectML GPU）。

流程（契约 §2.2.5；参考 `_round26_work/lama_0005_inpaint.py`）：

1. 目标 = 当前页文本框（`label_key` = `<index>|<group>`，如 `1|框内`）；
2. 掩膜：框内暗字形连通域（`gray < 100`）→ 白描边 halo 过滤（25×25 膨胀环上
   `gray > 245` 比例 ≥ 0.25）→ 填孔 → 椭圆膨胀 11px；
   无字形/被 halo 全部拒绝时回退（暗字形全部 / 框矩形），并标记低置信；
3. 低置信（极小框、贴边、掩膜回退/覆盖过大、halo 不确定、客户端标记）→
   不自动生成；需 `confirm=true`，否则返回 `needs_confirm`；
4. 目标掩膜按 **512×512 窗口** 分组（同一窗口内多目标合并成一张 union 掩膜，
   每个窗口只跑一次推理），使用 LaMa-Manga fp16 ONNX（input `[1,4,512,512]`，
   masked RGB + mask；output `[1,3,512,512]` 0-1）；CPU 用原始模型，DirectML 用图变换
   兼容模型 `lama-manga_fp16_dml.onnx`（权重/数值相同；见下）；
5. 每个目标把掩膜像素的修复结果写成一张透明 RGBA PNG（裁到掩膜 bbox），
   保存到 `<data_dir>/cache/export_browser/whiten-generative/<pid>/<fid>/layers/`，
   清单 `manifest.json` 原子更新；同目标同模型重复生成覆盖（同 id/同文件）。

模型解析：`MOEFLOW_LAMA_MODEL`（显式文件路径）优先；否则
`<client root>/models/lama-manga/lama-manga_fp16.onnx`（打包后即
`MoeFlow-*/models/lama-manga/lama-manga_fp16.onnx`），再回退
`<data_dir>/models/lama-manga/lama-manga_fp16.onnx`。DirectML 变体同理，文件名是
`lama-manga_fp16_dml.onnx`（`MOEFLOW_LAMA_MODEL` 显式指定时 CPU/DML 共用该文件）。

R31/R32：算力设置（`data_dir/generative_settings.json`，见 `generative_settings.py`）管理
设备（auto / cpu / dml）与 CPU 线程数；`auto` 默认，DML provider + 兼容模型都在时优先
DirectML，否则 CPU。R32 定位到 DirectML 的真实错误：FFC 反变换的 5 维 MatMul 触发
`E_INVALIDARG`（R31 看到的 `UnicodeDecodeError` 只是 GBK 错误消息解码失败）。图变换兼容
模型把 144 个 MatMul 的 batch 维展平后再还原（权重与 CPU 数值不变），使 DML 可用。
显式 DML 或缓存会话在初始化/推理失败时自动回退 CPU（改用原始 CPU 模型），不阻断生成。
会话缓存按（实际模型、设备链、线程数）区分，设置变更后下一次生成重建会话；生成任务仍由
`_GENERATION_LOCK` 全局串行（固定 1 路）。
"""
from __future__ import annotations

import hashlib
import io
import os
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import generative_settings as gs
from .whiten_layers import (
    GENERATIVE_SCHEMA,
    GENERATIVE_VERSION,
    atomic_write_json,
    generative_manifest_path,
    generative_page_dir,
    is_layer_rel_path,
    read_generative_manifest,
    resolve_layer_file,
    utc_now_iso,
)

__all__ = [
    "MODEL_ID",
    "MODEL_FILENAME",
    "MODEL_DML_FILENAME",
    "ENV_MODEL",
    "WINDOW_SIZE",
    "DEFAULT_DILATE",
    "MASK_ALGORITHM",
    "GenerativeError",
    "model_candidates",
    "dml_model_candidates",
    "resolve_model_path",
    "dml_model_available",
    "model_info",
    "image_size",
    "page_targets",
    "suggest_candidates",
    "resolve_targets",
    "generate_targets",
    "build_mask",
    "runtime_plan",
    "compute_summary",
    "session_state",
    "clear_session_cache",
]

MODEL_ID = "lama-manga-fp16"
MODEL_FILENAME = "lama-manga_fp16.onnx"
MODEL_DML_FILENAME = gs.DML_COMPAT_MODEL_FILENAME
ENV_MODEL = "MOEFLOW_LAMA_MODEL"
#: 相对客户端根目录（repo: moeflow-client/；打包: MoeFlow-*/），见 `_client_root`。
MODEL_RELATIVE_PARTS = ("models", "lama-manga", MODEL_FILENAME)
MODEL_DML_RELATIVE_PARTS = ("models", "lama-manga", MODEL_DML_FILENAME)
#: R32：兼容模型的图变换标识（写进 model_info / 报告，便于追溯）。
DML_MODEL_TRANSFORM = "r32-ffc-rank5-matmul-flatten-v1"

WINDOW_SIZE = 512
DEFAULT_DILATE = 11
DEFAULT_HALO_THRESHOLD = 0.25
DEFAULT_DARK_THRESHOLD = 100
HALO_LIGHT_THRESHOLD = 245
ROI_PAD = 8
MIN_COMPONENT_AREA = 2
HALO_KERNEL_SIZE = 25
MASK_ALGORITHM = "lama-glyph-halo-v2"
# R28：生成掩膜支撑域（同框 Safe/hybrid 确定性层 / 气泡亮区）判定参数。
# 例：气泡遮挡文字框四角常含速度线/网点；把角部当字形送进 LaMa 会重绘画面。
SUPPORT_MIN_OVERLAP = 0.5       # 暗字形连通域至少 50% 落在支撑域内才保留
SUPPORT_TEXT_PAD = 8            # 文字支撑层外扩（容忍 AA / 字形边缘）
SUPPORT_BUBBLE_BRIGHT = 200     # 气泡亮区阈值（白气泡；深底/网点会检测失败→退回旧行为）
SUPPORT_BUBBLE_PAD = 20         # 气泡亮区检测窗口外扩
SUPPORT_BUBBLE_MIN_AREA = 500   # 气泡亮区最小面积
MAX_TARGETS = 96
MAX_WINDOWS = 64
TINY_BOX_SIDE = 20
TINY_BOX_AREA = 600
EDGE_MARGIN = 4
MASK_COVERAGE_MAX = 0.85
MASK_MAX_PIXELS = 160_000
MASK_MIN_PIXELS = 24

_GENERATION_LOCK = threading.Lock()
_SESSION_LOCK = threading.Lock()
_SESSION_CACHE: dict[str, Any] = {}
_SESSION_STATE: dict[str, Any] | None = None
_DML_RUNTIME_FAILURE: str | None = None
_MODEL_SHA_CACHE: dict[tuple[str, int, int], str] = {}


class GenerativeError(Exception):
    """生成式层错误（API 层转成 `ApiError`；code 机器可读）。"""

    def __init__(self, code: str, message: str, *, status: int = 422, **extra: Any):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra


# ---------------------------------------------------------------------------
# 模型解析
# ---------------------------------------------------------------------------


def _client_root() -> Path:
    """`<client root>`：源码态 `<moeflow-client>`；打包态 `MoeFlow-*/`。

    `src/moeflow_client/whiten_generative.py` → parents[2] = `moeflow-client`；
    打包后 `app/moeflow_client/whiten_generative.py` → parents[2] = `MoeFlow-*`。
    """
    return Path(__file__).resolve().parents[2]


def model_candidates(
    data_dir: str | Path | None = None,
    *,
    variant: str = "cpu",
) -> list[Path]:
    """候选模型路径（按优先级）：env 显式设置时只用 env；否则客户端内置 → data_dir 回退。

    `variant="cpu"`（默认）→ 原始 fp16 模型；`variant="dml"` → R32 DirectML 兼容图变换版
    `lama-manga_fp16_dml.onnx`（与原始模型同目录）。两种变体都优先使用 `MOEFLOW_LAMA_MODEL`。
    """
    env = os.environ.get(ENV_MODEL, "").strip()
    if env:
        return [Path(env)]
    parts = MODEL_DML_RELATIVE_PARTS if variant == "dml" else MODEL_RELATIVE_PARTS
    out: list[Path] = [_client_root().joinpath(*parts)]
    if data_dir:
        out.append(Path(data_dir).joinpath(*parts))
    return out


def dml_model_candidates(data_dir: str | Path | None = None) -> list[Path]:
    """DirectML 兼容模型候选路径（`MOEFLOW_LAMA_MODEL` 优先，其次客户端内置 → data_dir）。"""
    return model_candidates(data_dir, variant="dml")


def dml_model_available(data_dir: str | Path | None = None) -> bool:
    """DirectML 兼容模型是否存在（不加载模型/不建会话）。"""
    return any(path.is_file() for path in dml_model_candidates(data_dir))


def resolve_model_path(
    data_dir: str | Path | None = None,
    *,
    variant: str = "cpu",
) -> Path:
    """解析实际模型文件；`variant="dml"` 只接受 DirectML 兼容模型（不回退原始模型）。"""
    candidates = model_candidates(data_dir, variant=variant)
    for path in candidates:
        if path.is_file():
            return path
    filename = MODEL_DML_FILENAME if variant == "dml" else MODEL_FILENAME
    raise GenerativeError(
        "LAMA_MODEL_MISSING",
        "生成式模型未找到：请设置环境变量 MOEFLOW_LAMA_MODEL，或把 "
        f"{filename} 放到客户端 models/lama-manga/ 目录（已查找："
        + "、".join(str(p) for p in candidates)
        + "）",
        status=422,
        expected_paths=[str(p) for p in candidates],
        env=ENV_MODEL,
    )


def _onnxruntime_info() -> tuple[bool, str | None]:
    """(onnxruntime 是否可导入, 版本)。不创建会话。"""
    try:
        import onnxruntime as ort

        version = getattr(ort, "__version__", None)
        return True, str(version) if version else None
    except Exception:  # noqa: BLE001
        return False, None


def _onnxruntime_available() -> bool:
    return _onnxruntime_info()[0]


def model_info(data_dir: str | Path | None = None) -> dict[str, Any]:
    """模型/运行时可用性摘要（status/page 响应 `generative_model`）。"""
    candidates = model_candidates(data_dir)
    resolved = next((p for p in candidates if p.is_file()), None)
    dml_candidates = dml_model_candidates(data_dir)
    dml_resolved = next((p for p in dml_candidates if p.is_file()), None)
    runtime, runtime_version = _onnxruntime_info()
    info: dict[str, Any] = {
        "id": MODEL_ID,
        "file": MODEL_FILENAME,
        "dml_file": MODEL_DML_FILENAME,
        "available": resolved is not None,
        "dml_available": dml_resolved is not None,
        "runtime": "onnxruntime" if runtime else None,
        "runtime_available": runtime,
        "runtime_version": runtime_version,
        "providers": gs.available_providers() if runtime else [],
        "ready": bool(resolved is not None and runtime),
        "env": ENV_MODEL,
        "expected_paths": [str(p) for p in candidates],
        "dml_expected_paths": [str(p) for p in dml_candidates],
        "dml": {
            "file": MODEL_DML_FILENAME,
            "available": dml_resolved is not None,
            "ready": bool(dml_resolved is not None and runtime),
            "compatible": bool(gs.DML_LAMA_COMPATIBLE),
            "transform": DML_MODEL_TRANSFORM,
            "source": "graph-transform-derivative",
            "reason": "" if dml_resolved is not None else gs.DML_MODEL_MISSING_REASON,
            "expected_paths": [str(p) for p in dml_candidates],
        },
    }
    if resolved is not None:
        try:
            info["path"] = str(resolved)
            info["size"] = resolved.stat().st_size
        except OSError:  # pragma: no cover - stat race
            info["available"] = False
            info["ready"] = False
    if dml_resolved is not None:
        try:
            info["dml"].update(
                {
                    "path": str(dml_resolved),
                    "size": dml_resolved.stat().st_size,
                    "sha256": _sha256_file(dml_resolved),
                }
            )
        except OSError:  # pragma: no cover - stat race
            info["dml_available"] = False
            info["dml"]["available"] = False
            info["dml"]["ready"] = False
    return info


def _sha256_file(path: Path) -> str:
    try:
        st = path.stat()
        key = (str(path.resolve()), int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        key = (str(path), 0, 0)
    cached = _MODEL_SHA_CACHE.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    value = digest.hexdigest()
    _MODEL_SHA_CACHE[key] = value
    return value


def _mark_dml_runtime_failure(reason: str) -> str:
    """记录本进程内 DirectML 运行失败；之后的计划/会话直接走 CPU（不再反复尝试 DML）。"""
    global _DML_RUNTIME_FAILURE
    _DML_RUNTIME_FAILURE = str(reason)[:400]
    return _DML_RUNTIME_FAILURE


def _plan_for(
    data_dir: str | Path | None = None,
    settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """当前设置 + 运行时 → 预期算力计划（不加载模型）。`settings` 缺省读 data_dir 设置文件。"""
    base: dict[str, Any] = dict(settings) if settings is not None else gs.load_settings(data_dir)
    providers = gs.available_providers()
    # R32：DML 可用还要求兼容模型存在（provider 存在但兼容模型缺失 → 自动 CPU，不触发失败）。
    dml = gs.dml_status(
        providers,
        runtime_failure=_DML_RUNTIME_FAILURE,
        model_available=dml_model_available(data_dir),
    )
    return gs.resolve_plan(base, providers, dml=dml)


def runtime_plan(
    data_dir: str | Path | None = None,
    settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """R31：当前设置 → 算力计划（settings/providers/effective_device/fallback_reason/...）。"""
    return _plan_for(data_dir, settings)


def session_state() -> dict[str, Any] | None:
    """最近一次已加载会话的算力元数据（未加载/已清理 → None；不含 session 对象）。"""
    with _SESSION_LOCK:
        state = dict(_SESSION_STATE) if _SESSION_STATE else None
    return state


def clear_session_cache() -> None:
    """丢弃缓存的 ONNX 会话（设置保存后调用）；下一次生成按新设置重建会话。"""
    global _SESSION_STATE
    with _SESSION_LOCK:
        _SESSION_CACHE.clear()
        _SESSION_STATE = None


def compute_summary(
    data_dir: str | Path | None = None,
    settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """生效算力摘要：已加载会话（且与当前设置匹配）优先，否则返回按当前设置推导的计划。"""
    plan = _plan_for(data_dir, settings)
    state = session_state()
    loaded = bool(state and state.get("settings_key") == plan.get("settings_key"))
    if loaded and state is not None:
        fallback = state.get("fallback_reason") or plan.get("fallback_reason")
        effective = state.get("effective_device") or plan.get("effective_device")
        return {
            "loaded": True,
            "requested_device": state.get("requested_device") or plan["requested_device"],
            "effective_device": effective,
            "threads": state.get("threads"),
            "providers": list(state.get("session_providers") or []),
            "planned_providers": list(plan.get("providers") or []),
            "fallback_reason": fallback,
            "effective_reason": fallback if fallback else plan.get("effective_reason"),
            "loaded_at": state.get("loaded_at"),
            "model_path": state.get("model_path"),
        }
    return {
        "loaded": False,
        "requested_device": plan["requested_device"],
        "effective_device": plan["effective_device"],
        "threads": plan["threads"],
        "providers": list(plan.get("providers") or []),
        "planned_providers": list(plan.get("providers") or []),
        "fallback_reason": plan.get("fallback_reason"),
        "effective_reason": plan.get("effective_reason"),
        "loaded_at": None,
        "model_path": None,
    }


def _session_providers(session: Any, default: Sequence[str] | None = None) -> list[str]:
    """实际 session providers（假 ORT/异常时回退 default）。"""
    try:
        getter = getattr(session, "get_providers", None)
        if callable(getter):
            return [str(p) for p in (getter() or [])]
    except Exception:  # noqa: BLE001
        pass
    return [str(p) for p in (default or [])]


def _get_session(
    model_path: Path,
    *,
    data_dir: str | Path | None = None,
    settings: Mapping[str, Any] | None = None,
    force_cpu: bool = False,
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    """按生成式算力设置构建/复用 LaMa ONNX 会话（DML 失败自动回退 CPU）。

    返回 `{"session": InferenceSession, "meta": {...}}`。缓存按（实际模型、请求设备、生效设备、
    providers 链、线程数）区分，只保留最近一个会话；`settings` 缺省读 `data_dir` 的设置文件。
    DML 链使用兼容模型 `lama-manga_fp16_dml.onnx`（`MOEFLOW_LAMA_MODEL` 显式覆盖时除外）；
    DML 初始化失败（抛异常或 ORT 静默回退 CPU）时使用 CPU 会话（原始模型）+ fallback_reason；
    若 DML 初始化成功但推理期失败，调用方应捕获后以 `force_cpu=True` 重建并重试。
    """
    try:
        import onnxruntime as ort
    except Exception as exc:  # noqa: BLE001
        raise GenerativeError(
            "LAMA_RUNTIME_MISSING",
            f"未安装 onnxruntime（CPU 推理依赖）：{exc}",
            status=422,
        ) from exc
    plan = _plan_for(data_dir, settings)
    requested_device = plan["requested_device"]
    chain = [gs.CPU_PROVIDER] if force_cpu else list(plan.get("providers") or [gs.CPU_PROVIDER])
    threads = plan.get("threads")
    dml_chain = gs.DML_PROVIDER in chain
    session_model_path = model_path
    model_variant = "cpu"
    dml_model_path: str | None = None
    if dml_chain:
        # R32：DML 必须使用图变换兼容模型；找不到时沿用调用方传入的模型（仅兼容旧调用/试验，
        # 真实运行失败会走 CPU 回退）。
        try:
            session_model_path = resolve_model_path(data_dir, variant="dml")
            model_variant = "dml"
        except GenerativeError:
            session_model_path = model_path
            model_variant = "provided"
        dml_model_path = str(session_model_path.resolve())
    session_model_key = str(session_model_path.resolve())
    cache_key = (
        f"{session_model_key}|req={requested_device}|eff={plan.get('effective_device')}|"
        f"chain={','.join(chain)}|threads={'auto' if threads is None else int(threads)}"
    )
    with _SESSION_LOCK:
        cached = _SESSION_CACHE.get(cache_key)
        if cached is not None:
            return cached
        options = ort.SessionOptions()
        try:
            options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        except Exception:  # pragma: no cover - 假 ORT/极老版本无枚举时保持默认
            pass
        if threads is not None:
            try:
                options.intra_op_num_threads = int(threads)
            except Exception:  # pragma: no cover
                pass
        meta: dict[str, Any] = {
            "requested_device": requested_device,
            "effective_device": "cpu",
            "threads": threads,
            "requested_providers": list(chain),
            "session_providers": [],
            "fallback_reason": fallback_reason if fallback_reason is not None else plan.get("fallback_reason"),
            "loaded_at": utc_now_iso(),
            "model_path": session_model_key,
            "model_variant": model_variant,
            "dml_model_path": dml_model_path,
            "settings_key": plan["settings_key"],
        }
        session = None
        if dml_chain:
            dml_fallback: str | None = None
            try:
                session = ort.InferenceSession(session_model_key, sess_options=options, providers=chain)
                actual = _session_providers(session, [gs.CPU_PROVIDER])
                if gs.DML_PROVIDER in actual:
                    meta["effective_device"] = "dml"
                    meta["session_providers"] = actual
                    meta["fallback_reason"] = None
                else:
                    # 真实 ORT 在 DML 初始化失败时会内部回退 CPU 并返回 CPU-only session
                    dml_fallback = "DirectML 初始化失败：ONNX Runtime 已回退到 CPU"
                    meta["effective_device"] = "cpu"
                    meta["session_providers"] = actual or [gs.CPU_PROVIDER]
            except Exception as exc:  # noqa: BLE001
                dml_fallback = f"DirectML 初始化失败，已回退 CPU：{type(exc).__name__}: {str(exc)[:300]}"
                session = None
            if dml_fallback is not None:
                _mark_dml_runtime_failure(dml_fallback)
                meta["fallback_reason"] = meta["fallback_reason"] or dml_fallback
                meta["effective_device"] = "cpu"
        if session is None:
            # CPU 会话优先使用原始模型（model_path）；若它不存在则沿用当前模型（兼容仅带兼容模型
            # 的环境）。R32 CPU 路径保持原始 fp16 模型，行为与 R31 一致。
            cpu_model_path = model_path
            if not Path(cpu_model_path).is_file() and session_model_path.is_file():
                cpu_model_path = session_model_path
            cpu_model_key = str(cpu_model_path.resolve())
            try:
                session = ort.InferenceSession(cpu_model_key, sess_options=options, providers=[gs.CPU_PROVIDER])
            except Exception as exc:  # noqa: BLE001
                raise GenerativeError("LAMA_MODEL_LOAD_FAILED", f"加载 LaMa 模型失败：{exc}") from exc
            meta["effective_device"] = "cpu"
            meta["session_providers"] = _session_providers(session, [gs.CPU_PROVIDER])
            meta["model_path"] = cpu_model_key
            meta["model_variant"] = "cpu"
        if meta["effective_device"] == "cpu" and dml_chain and meta["fallback_reason"] is None:
            meta["fallback_reason"] = "DirectML 不可用，已回退 CPU"
        if _DML_RUNTIME_FAILURE:
            # DML 运行期/初始化失败后计划变为 CPU；让 settings_key 与后续 compute_summary 对齐。
            fresh = _plan_for(data_dir, settings)
            meta["settings_key"] = fresh["settings_key"]
            meta["requested_device"] = fresh["requested_device"]
        entry = {"session": session, "meta": meta}
        _SESSION_CACHE.clear()
        _SESSION_CACHE[cache_key] = entry
        global _SESSION_STATE
        _SESSION_STATE = dict(meta)
        return entry


# ---------------------------------------------------------------------------
# 小型工具
# ---------------------------------------------------------------------------


def image_size(path: str | Path) -> tuple[int, int]:
    from PIL import Image

    with Image.open(path) as im:
        return int(im.width), int(im.height)


def _load_rgb(path: str | Path):
    import numpy as np
    from PIL import Image

    with Image.open(path) as im:
        arr = np.asarray(im.convert("RGB"), dtype=np.uint8)
    return np.ascontiguousarray(arr)


def _encode_png_rgba(rgba) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.fromarray(rgba, "RGBA").save(buf, format="PNG", optimize=False)
    return buf.getvalue()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}-{os.urandom(4).hex()}")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _box_to_px(box: Any, width: int, height: int) -> list[int] | None:
    """box → 页面像素 bbox `[x0,y0,x1,y1]`（半开区间）。

    支持 4 元组/8 浮点多边形（归一化，或旧像素单位），也支持 `{x0,y0,x1,y1}` /
    `{left,top,right,bottom}`。非法 → None。
    """
    if box is None or width <= 0 or height <= 0:
        return None
    values: list[float]
    try:
        if isinstance(box, Mapping):
            if all(k in box for k in ("x0", "y0", "x1", "y1")):
                values = [float(box["x0"]), float(box["y0"]), float(box["x1"]), float(box["y1"])]
            elif all(k in box for k in ("left", "top", "right", "bottom")):
                values = [float(box["left"]), float(box["top"]), float(box["right"]), float(box["bottom"])]
            else:
                return None
        elif isinstance(box, (list, tuple)):
            values = [float(v) for v in box]
        else:
            return None
    except (TypeError, ValueError):
        return None
    if len(values) == 8:
        xs = values[0::2]
        ys = values[1::2]
        left, top, right, bottom = min(xs), min(ys), max(xs), max(ys)
    elif len(values) >= 4:
        left, top, right, bottom = values[0], values[1], values[2], values[3]
        if right < left:
            left, right = right, left
        if bottom < top:
            top, bottom = bottom, top
    else:
        return None
    if all(abs(v) <= 1.5 for v in (left, top, right, bottom)):
        left *= width
        right *= width
        top *= height
        bottom *= height
    x0 = max(0, min(width, int(round(left))))
    y0 = max(0, min(height, int(round(top))))
    x1 = max(0, min(width, int(round(right))))
    y1 = max(0, min(height, int(round(bottom))))
    if x1 <= x0 or y1 <= y0:
        return None
    return [x0, y0, x1, y1]


# ---------------------------------------------------------------------------
# 目标解析 / 候选
# ---------------------------------------------------------------------------


def page_targets(labels: Sequence[Mapping[str, Any]] | None, width: int, height: int) -> list[dict[str, Any]]:
    """`_page()` 的 labels → 当前页目标列表（label_key/index/group/bbox/text）。"""
    out: list[dict[str, Any]] = []
    for pos, label in enumerate(labels or [], start=1):
        if not isinstance(label, Mapping):
            continue
        raw_index = label.get("i", label.get("pos", pos))
        try:
            index = int(raw_index)
        except (TypeError, ValueError):
            index = pos
        group = str(label.get("group") or "框内")
        font = label.get("font") if isinstance(label.get("font"), Mapping) else {}
        bbox = _box_to_px(font.get("box") if isinstance(font, Mapping) else None, width, height)
        position_type = 2 if group == "框外" else 1
        if isinstance(font, Mapping) and font.get("position_type") is not None:
            try:
                position_type = int(font["position_type"])
            except (TypeError, ValueError):
                pass
        out.append(
            {
                "label_key": f"{index}|{group}",
                "index": index,
                "group": group,
                "position_type": position_type,
                "bbox": bbox,
                "text": str(label.get("contents") or ""),
            }
        )
    return out


def suggest_candidates(
    targets: Sequence[Mapping[str, Any]],
    safe_manifest: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """自动建议候选：当前页没有确定性 Safe 层的框（Safe skipped）。"""
    safe_keys: set[str] = set()
    if isinstance(safe_manifest, Mapping):
        for box in safe_manifest.get("boxes") or []:
            if isinstance(box, Mapping) and box.get("layer"):
                safe_keys.add(str(box.get("label_key") or ""))
    out: list[dict[str, Any]] = []
    for target in targets:
        if str(target.get("label_key") or "") in safe_keys:
            continue
        item = dict(target)
        item["suggested"] = True
        item["has_safe_layer"] = False
        out.append(item)
    return out


def resolve_targets(
    all_targets: Sequence[Mapping[str, Any]],
    raw_targets: Sequence[Any] | None,
    *,
    width: int | None = None,
    height: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """请求 targets → (已匹配目标, 无效/重复项)。

    匹配规则：`label_key` 优先；否则按 `index`（同 index 多框时优先「框内」）。
    请求里的 `needs_confirm`/`confirmed` 作为提示保留（`needs_confirm_hint`/`confirmed_hint`）。
    """
    by_key = {str(t["label_key"]): t for t in all_targets}
    by_index: dict[int, list[dict[str, Any]]] = {}
    for target in all_targets:
        by_index.setdefault(int(target["index"]), []).append(target)
    resolved: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_targets or []:
        if isinstance(raw, Mapping):
            item_raw = raw
        elif hasattr(raw, "model_dump"):
            item_raw = raw.model_dump()
        else:
            invalid.append({"label_key": None, "index": None, "reason": "target_invalid"})
            continue
        raw_key = str(item_raw.get("label_key") or item_raw.get("labelKey") or "").strip()
        raw_index = item_raw.get("index")
        target = by_key.get(raw_key) if raw_key else None
        # 显式给了 label_key 就以它为准（不存在 → target_not_found，不回退 index，避免旧页误配）；
        # 只有没给 label_key（或为空）时才按 index 匹配。
        if target is None and not raw_key and raw_index is not None:
            try:
                idx = int(raw_index)
            except (TypeError, ValueError):
                idx = None
            if idx is not None:
                candidates = by_index.get(idx) or []
                if len(candidates) == 1:
                    target = candidates[0]
                elif candidates:
                    target = next((c for c in candidates if c.get("group") == "框内"), candidates[0])
        if target is None:
            invalid.append({"label_key": raw_key or None, "index": raw_index, "reason": "target_not_found"})
            continue
        key = str(target["label_key"])
        if key in seen:
            invalid.append({"label_key": key, "index": target["index"], "reason": "duplicate_target"})
            continue
        seen.add(key)
        item = dict(target)
        if not item.get("bbox") and width and height:
            item["bbox"] = _box_to_px(item_raw.get("box"), int(width), int(height))
        hint = item_raw.get("needs_confirm")
        if hint is None:
            hint = item_raw.get("needsConfirm")
        item["needs_confirm_hint"] = bool(hint) if hint is not None else False
        confirmed_hint = item_raw.get("confirmed")
        if confirmed_hint is None:
            confirmed_hint = item_raw.get("confirm")
        item["confirmed_hint"] = bool(confirmed_hint) if confirmed_hint is not None else False
        resolved.append(item)
    return resolved, invalid


# ---------------------------------------------------------------------------
# 掩膜
# ---------------------------------------------------------------------------


def _empty_mask_stats(bbox: list[int] | None) -> dict[str, Any]:
    return {
        "bbox": list(bbox) if bbox else None,
        "mask_bbox": None,
        "mask_px": 0,
        "coverage": 0.0,
        "comps_total": 0,
        "comps_kept": 0,
        "comps_dropped": 0,
        "ink_px": 0,
        "raw_px": 0,
        "solid_px": 0,
        "fallback": None,
        "halo_threshold": DEFAULT_HALO_THRESHOLD,
        "dark_threshold": DEFAULT_DARK_THRESHOLD,
        "dilate": DEFAULT_DILATE,
    }


def build_mask(
    gray,
    bbox: Sequence[int],
    *,
    dilate: int = DEFAULT_DILATE,
    halo_threshold: float = DEFAULT_HALO_THRESHOLD,
    dark_threshold: int = DEFAULT_DARK_THRESHOLD,
    roi_pad: int = ROI_PAD,
    min_area: int = MIN_COMPONENT_AREA,
    support=None,
    support_pad: int = 0,
    support_min_overlap: float = SUPPORT_MIN_OVERLAP,
    support_corner_margin: float = 0.0,
):
    """构建单目标掩膜（bool HxW）与统计。

    暗字形 + 白描边 halo 过滤（`lama_0005_inpaint.py` 思路）+ 填孔 + 膨胀。
    低置信回退：halo 全部拒绝 → 用全部暗字形；无暗字形 → 用框矩形（均会标记低置信）。
    """
    import cv2
    import numpy as np

    H, W = gray.shape
    x0, y0, x1, y1 = [int(v) for v in bbox]
    x0 = max(0, min(W, x0))
    x1 = max(0, min(W, x1))
    y0 = max(0, min(H, y0))
    y1 = max(0, min(H, y1))
    stats = _empty_mask_stats([x0, y0, x1, y1])
    stats["dilate"] = int(dilate)
    stats["halo_threshold"] = float(halo_threshold)
    stats["dark_threshold"] = int(dark_threshold)
    mask = np.zeros((H, W), dtype=bool)
    if x1 <= x0 or y1 <= y0:
        stats["fallback"] = "empty_box"
        return mask, stats

    pad = int(roi_pad) + HALO_KERNEL_SIZE // 2 + 1
    wx0 = max(0, x0 - pad)
    wy0 = max(0, y0 - pad)
    wx1 = min(W, x1 + pad)
    wy1 = min(H, y1 + pad)
    gray_w = gray[wy0:wy1, wx0:wx1]
    support_w = None
    if support is not None:
        try:
            sup = np.asarray(support)
            if sup.shape == (H, W):
                sup_w = (sup[wy0:wy1, wx0:wx1] > 0).astype(np.uint8)
                sp = max(0, int(support_pad))
                if sp > 0 and bool(sup_w.any()):
                    sup_w = cv2.dilate(
                        sup_w,
                        cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * sp + 1, 2 * sp + 1)),
                    )
                support_w = sup_w > 0
        except Exception:  # noqa: BLE001
            support_w = None

    # seed 只取 bbox（外扩 roi_pad）内的暗像素
    seed = np.zeros(gray_w.shape, dtype=bool)
    sx0 = max(0, x0 - int(roi_pad))
    sy0 = max(0, y0 - int(roi_pad))
    sx1 = min(W, x1 + int(roi_pad))
    sy1 = min(H, y1 + int(roi_pad))
    seed[sy0 - wy0 : sy1 - wy0, sx0 - wx0 : sx1 - wx0] = True
    dark_w = (gray_w < int(dark_threshold)) & seed

    n, labels, cc_stats, _ = cv2.connectedComponentsWithStats(dark_w.astype(np.uint8), 8)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (HALO_KERNEL_SIZE, HALO_KERNEL_SIZE))
    raw = np.zeros(gray_w.shape, dtype=bool)
    valid_ids: list[int] = []
    halo_ids: list[int] = []
    kept = 0
    dropped = 0
    support_dropped = 0
    ink_px = 0
    halo_kept: list[float] = []
    for j in range(1, n):
        area = int(cc_stats[j, cv2.CC_STAT_AREA])
        if area < int(min_area):
            continue
        valid_ids.append(j)
        ink_px += area
        comp = labels == j
        dilated = cv2.dilate(comp.astype(np.uint8), kernel)
        ring = (dilated > 0) & (~comp)
        halo = float((gray_w[ring] > HALO_LIGHT_THRESHOLD).mean()) if ring.any() else 0.0
        if halo >= float(halo_threshold):
            halo_ids.append(j)
            halo_kept.append(round(halo, 3))
        else:
            dropped += 1
    # R28：支撑域过滤在“膨胀”之前做，避免角部速度线与文字笔画在膨胀后粘连成同一块。
    kept_ids = halo_ids
    if support_w is not None and halo_ids:
        overlap_ids = []
        for j in halo_ids:
            comp = labels == j
            comp_area = int(comp.sum())
            overlap = float((comp & support_w).sum()) / max(1, comp_area)
            if overlap < float(support_min_overlap):
                continue
            # 支撑域开启时，连通域质心还必须落在 OCR 框内：框外缘/角部的速度线碎片
            # 即使亮区支撑误包含其像素，也会被剔除（真实字形质心在框内）。
            ys, xs = np.where(comp)
            if len(xs) == 0:
                continue
            cx = (float(xs.mean()) + wx0 - x0) / max(1, x1 - x0)
            cy = (float(ys.mean()) + wy0 - y0) / max(1, y1 - y0)
            if cx < 0.0 or cx > 1.0 or cy < 0.0 or cy > 1.0:
                continue
            # 气泡亮区支撑时：贴四角的细碎速度线（质心在角部外缘）也剔除；
            # 文字列即使靠近单侧边缘，其质心也不会同时落在两个方向的外缘。
            cm = max(0.0, float(support_corner_margin))
            if cm > 0.0 and (cx < cm or cx > 1.0 - cm) and (cy < cm or cy > 1.0 - cm):
                continue
            overlap_ids.append(j)
        # 支撑域若保留过少候选（<20%），视为不可靠，忽略支撑、保持旧行为
        if overlap_ids and len(overlap_ids) >= max(1, int(len(halo_ids) * 0.2)):
            kept_ids = overlap_ids
            support_dropped = len(halo_ids) - len(overlap_ids)
    kept = len(kept_ids)
    for j in kept_ids:
        raw |= labels == j
    comps_total = len(valid_ids)
    fallback: str | None = None
    if kept == 0:
        if comps_total > 0:
            fallback = "halo_rejected"
            for j in valid_ids:
                raw |= labels == j
        else:
            fallback = "bbox"
    stats.update(
        {
            "comps_total": comps_total,
            "comps_kept": kept,
            "comps_dropped": dropped,
            "comps_support_dropped": support_dropped,
            "support_used": bool(support_w is not None and support_dropped > 0),
            "ink_px": int(ink_px),
            "fallback": fallback,
            "halo_kept": halo_kept[:8],
        }
    )

    if fallback == "bbox":
        # 回退：框内全填（低置信，但确认后仍能生成可见修复）
        mask[y0:y1, x0:x1] = True
        stats["raw_px"] = 0
        stats["solid_px"] = (x1 - x0) * (y1 - y0)
    else:
        raw_px = int(raw.sum())
        if raw_px > 0:
            contours, _ = cv2.findContours(raw.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            solid_u8 = np.zeros(gray_w.shape, dtype=np.uint8)
            cv2.drawContours(solid_u8, contours, -1, 1, -1)
            solid = solid_u8 > 0
        else:
            solid = raw
        solid_px = int(solid.sum())
        if int(dilate) > 0 and solid_px > 0:
            ek = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * int(dilate) + 1, 2 * int(dilate) + 1))
            mask_w = cv2.dilate(solid.astype(np.uint8), ek) > 0
        else:
            mask_w = solid
        mask[wy0:wy1, wx0:wx1] = mask_w
        stats["raw_px"] = raw_px
        stats["solid_px"] = solid_px

    ys, xs = np.where(mask)
    mask_px = int(len(xs))
    if mask_px:
        mb = [int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1]
    else:
        mb = None
    bbox_area = max(1, (x1 - x0) * (y1 - y0))
    stats["mask_bbox"] = mb
    stats["mask_px"] = mask_px
    stats["coverage"] = round(mask_px / bbox_area, 4)
    return mask, stats


def build_support_masks(
    support_layers: Sequence[Mapping[str, Any]] | None,
    width: int,
    height: int,
):
    """R28：收集同框 Safe/hybrid 确定性层的 alpha（页面坐标系 bool/uint8），按 label_key 合并。

    support_layers 项：{label_key, path, bbox:[x0,y0,x1,y1]}；层文件缺失/损坏跳过（不阻断生成）。
    """
    import numpy as np
    from PIL import Image

    out: dict[str, Any] = {}
    for item in support_layers or []:
        try:
            key = str(item.get("label_key") or "").strip()
            raw_path = str(item.get("path") or "")
            bbox = item.get("bbox")
            if not key or not raw_path or not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                continue
            x0, y0, x1, y1 = [int(v) for v in bbox]
            x0 = max(0, min(int(width), x0))
            x1 = max(0, min(int(width), x1))
            y0 = max(0, min(int(height), y0))
            y1 = max(0, min(int(height), y1))
            if x1 <= x0 or y1 <= y0 or not Path(raw_path).is_file():
                continue
            with Image.open(raw_path) as im:
                alpha = np.asarray(im.convert("RGBA"))[:, :, 3]
            acc = out.get(key)
            if acc is None:
                acc = np.zeros((int(height), int(width)), dtype=np.uint8)
                out[key] = acc
            h = min(int(alpha.shape[0]), y1 - y0)
            w = min(int(alpha.shape[1]), x1 - x0)
            if h <= 0 or w <= 0:
                continue
            region = acc[y0 : y0 + h, x0 : x0 + w]
            np.maximum(region, alpha[:h, :w], out=region)
        except Exception:  # noqa: BLE001
            continue
    return out


def build_bubble_support(gray, bbox: Sequence[int]):
    """R28：从图像中检测包围文字的气泡亮区（白色内部闭域），作为生成掩膜支撑域。

    仅用于没有文字类确定性层、但有气泡类 Safe/hybrid 层的框（如 #06）。返回全页 bool/uint8
    mask；无法可靠检测（无足够亮区/暗底/网点）时返回 None（保持旧行为）。
    """
    import cv2
    import numpy as np

    H, W = gray.shape[:2]
    x0, y0, x1, y1 = [int(v) for v in bbox]
    x0 = max(0, min(W, x0))
    x1 = max(0, min(W, x1))
    y0 = max(0, min(H, y0))
    y1 = max(0, min(H, y1))
    if x1 <= x0 or y1 <= y0:
        return None
    pad = int(SUPPORT_BUBBLE_PAD)
    wx0, wy0 = max(0, x0 - pad), max(0, y0 - pad)
    wx1, wy1 = min(W, x1 + pad), min(H, y1 + pad)
    crop = gray[wy0:wy1, wx0:wx1]
    bright = (crop >= int(SUPPORT_BUBBLE_BRIGHT)).astype(np.uint8)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(bright, 4)
    cx0, cy0 = x0 - wx0, y0 - wy0
    cx1, cy1 = x1 - wx0, y1 - wy0
    # 文字框中心 60% 区域：气泡亮区通常覆盖它；边框/速度线亮隙覆盖较少。
    mx0, mx1 = int(cx0 + 0.2 * (cx1 - cx0)), int(cx0 + 0.8 * (cx1 - cx0))
    my0, my1 = int(cy0 + 0.2 * (cy1 - cy0)), int(cy0 + 0.8 * (cy1 - cy0))
    best = None
    for j in range(1, n):
        area = int(stats[j, cv2.CC_STAT_AREA])
        if area < int(SUPPORT_BUBBLE_MIN_AREA):
            continue
        comp = labels == j
        frac = float(comp[my0:my1, mx0:mx1].mean()) if mx1 > mx0 and my1 > my0 else 0.0
        score = frac * area
        if best is None or score > best[0]:
            best = (score, j, frac)
    if best is None or best[2] < 0.2:
        return None
    comp = (labels == best[1]).astype(np.uint8)
    contours, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    filled = np.zeros_like(comp)
    cv2.drawContours(filled, contours, -1, 1, -1)
    support = np.zeros((H, W), dtype=np.uint8)
    support[wy0:wy1, wx0:wx1] = filled
    return support


def assess_confidence(
    bbox: Sequence[int],
    stats: Mapping[str, Any],
    *,
    page_width: int,
    page_height: int,
    extra_reasons: Sequence[str] | None = None,
) -> list[str]:
    """低置信原因（空 = 高置信，可直接生成）。"""
    reasons: list[str] = []
    x0, y0, x1, y1 = [int(v) for v in bbox]
    bw = x1 - x0
    bh = y1 - y0
    if bw < TINY_BOX_SIDE or bh < TINY_BOX_SIDE or bw * bh < TINY_BOX_AREA:
        reasons.append("tiny_box")
    if x0 <= EDGE_MARGIN or y0 <= EDGE_MARGIN or x1 >= page_width - EDGE_MARGIN or y1 >= page_height - EDGE_MARGIN:
        reasons.append("edge_touching")
    mb = stats.get("mask_bbox")
    if isinstance(mb, (list, tuple)) and len(mb) == 4:
        mx0, my0, mx1, my1 = [int(v) for v in mb]
        if mx0 <= 0 or my0 <= 0 or mx1 >= page_width or my1 >= page_height:
            reasons.append("mask_touches_edge")
    fallback = stats.get("fallback")
    if fallback == "bbox":
        reasons.append("mask_from_bbox")
    elif fallback == "halo_rejected":
        reasons.append("halo_filter_rejected")
    elif fallback:
        reasons.append("mask_fallback")
    kept = int(stats.get("comps_kept") or 0)
    dropped = int(stats.get("comps_dropped") or 0)
    if kept > 0 and dropped > kept:
        reasons.append("halo_uncertain")
    if int(stats.get("mask_px") or 0) < MASK_MIN_PIXELS:
        reasons.append("mask_too_small")
    if float(stats.get("coverage") or 0.0) > MASK_COVERAGE_MAX:
        reasons.append("mask_coverage_large")
    if int(stats.get("mask_px") or 0) > MASK_MAX_PIXELS:
        reasons.append("mask_too_large")
    for reason in extra_reasons or []:
        if reason and reason not in reasons:
            reasons.append(str(reason))
    return reasons


# ---------------------------------------------------------------------------
# LaMa 窗口推理
# ---------------------------------------------------------------------------


def _window_origins(length: int, size: int = WINDOW_SIZE) -> list[int]:
    if length <= size:
        return [0]
    origins = list(range(0, length - size + 1, size))
    if origins[-1] != length - size:
        origins.append(length - size)
    return origins


def _crop_window(rgb, x: int, y: int, size: int = WINDOW_SIZE):
    import numpy as np

    H, W = rgb.shape[:2]
    y2 = min(H, y + size)
    x2 = min(W, x + size)
    crop = rgb[y:y2, x:x2]
    pad_h = size - crop.shape[0]
    pad_w = size - crop.shape[1]
    if pad_h or pad_w:
        crop = np.pad(crop, ((0, pad_h), (0, pad_w), (0, 0)), mode="edge")
    return np.ascontiguousarray(crop)


def _run_window(session, crop_rgb, union_mask):
    import numpy as np

    img = crop_rgb.astype(np.float32) / 255.0
    m = union_mask.astype(np.float32)
    masked = img * (1.0 - m[..., None])
    inp = np.concatenate([masked, m[..., None]], axis=2)
    inp = np.ascontiguousarray(np.transpose(inp, (2, 0, 1))[None, ...].astype(np.float32))
    input_name = session.get_inputs()[0].name
    try:
        out = session.run(None, {input_name: inp})[0]
    except Exception as exc:  # noqa: BLE001
        raise GenerativeError("LAMA_INFERENCE_FAILED", f"LaMa 推理失败：{exc}") from exc
    arr = np.asarray(out)
    if arr.ndim == 4:
        arr = arr[0]
    if arr.ndim == 3 and arr.shape[0] in (1, 3) and arr.shape[0] != arr.shape[-1]:
        arr = np.transpose(arr, (1, 2, 0))
    if arr.ndim == 3 and arr.shape[-1] == 1:
        arr = np.repeat(arr, 3, axis=2)
    arr = arr.astype(np.float32)
    if arr.size and float(arr.max()) <= 1.5:
        arr = arr * 255.0
    return np.clip(arr, 0, 255).astype(np.uint8)


# ---------------------------------------------------------------------------
# 生成 + 持久化
# ---------------------------------------------------------------------------


def _new_manifest(
    project_id: str,
    file_id: str,
    file_name: str,
    image_sha256: str,
    width: int,
    height: int,
) -> dict[str, Any]:
    return {
        "schema": GENERATIVE_SCHEMA,
        "version": GENERATIVE_VERSION,
        "project_id": str(project_id),
        "file_id": str(file_id),
        "file_name": str(file_name or ""),
        "image": {"sha256": str(image_sha256), "width": int(width), "height": int(height)},
        "model": {"id": MODEL_ID, "file": MODEL_FILENAME},
        "params": {},
        "updated_at": "",
        "layers": [],
    }


def _layer_file_name(layer_id: str) -> str:
    return f"layers/gen_{hashlib.sha1(layer_id.encode('utf-8')).hexdigest()[:12]}.png"


def _mask_digest(mask, bbox: Sequence[int], dilate: int, width: int, height: int) -> str:
    import numpy as np

    digest = hashlib.sha256()
    digest.update(
        f"{MASK_ALGORITHM}|dilate={int(dilate)}|{width}x{height}|bbox={list(map(int, bbox))}".encode("utf-8")
    )
    digest.update(np.packbits(mask.astype(np.uint8)).tobytes())
    return digest.hexdigest()


def generate_targets(
    *,
    storage_root: str | Path,
    project_id: str,
    file_id: str,
    file_name: str,
    image_path: str | Path,
    image_sha256: str,
    targets: Sequence[Mapping[str, Any]],
    confirm: bool = False,
    auto: bool = False,
    force: bool = False,
    dilate: int | None = None,
    data_dir: str | Path | None = None,
    support_layers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """为已解析目标生成/复用生成式层，返回 `needs_confirm`/`skipped`/`generative_layers` 等。"""
    with _GENERATION_LOCK:
        return _generate_targets(
            storage_root=storage_root,
            project_id=project_id,
            file_id=file_id,
            file_name=file_name,
            image_path=image_path,
            image_sha256=image_sha256,
            targets=targets,
            confirm=confirm,
            auto=auto,
            force=force,
            dilate=dilate,
            data_dir=data_dir,
            support_layers=support_layers,
        )


def _generate_targets(
    *,
    storage_root: str | Path,
    project_id: str,
    file_id: str,
    file_name: str,
    image_path: str | Path,
    image_sha256: str,
    targets: Sequence[Mapping[str, Any]],
    confirm: bool,
    auto: bool,
    force: bool,
    dilate: int | None,
    data_dir: str | Path | None,
    support_layers: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    import cv2
    import numpy as np

    started = time.time()
    if len(targets or []) > MAX_TARGETS:
        raise GenerativeError(
            "GENERATIVE_TOO_MANY_TARGETS",
            f"单次最多生成 {MAX_TARGETS} 个目标（收到 {len(targets)} 个），请分批",
            status=422,
        )
    dilate_px = DEFAULT_DILATE if dilate is None else max(0, min(64, int(dilate)))
    try:
        page_dir = generative_page_dir(storage_root, project_id, file_id)
    except ValueError as exc:
        raise GenerativeError("GENERATIVE_PAGE_INVALID", str(exc), status=422) from exc

    previous = read_generative_manifest(storage_root, project_id, file_id)
    current = previous if previous and (previous.get("image") or {}).get("sha256") == image_sha256 else None
    existing_layers: dict[str, dict[str, Any]] = {}
    if current is not None:
        for layer in current.get("layers") or []:
            if isinstance(layer, Mapping) and layer.get("id"):
                existing_layers[str(layer["id"])] = dict(layer)

    try:
        rgb = _load_rgb(image_path)
    except Exception as exc:  # noqa: BLE001
        raise GenerativeError("GENERATIVE_IMAGE_FAILED", f"读取页面原图失败：{exc}", status=422) from exc
    H, W = int(rgb.shape[0]), int(rgb.shape[1])
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    # R28：文字类确定性层 → 直接作为支撑域；仅有气泡类（无文字类）→ 用图像亮区检测气泡内部。
    # 旧调用方不传 support_layers 时两者皆空，行为不变。
    text_support_layers = [
        layer
        for layer in (support_layers or [])
        if isinstance(layer, Mapping) and str(layer.get("kind") or "text") == "text"
    ]
    bubble_support_keys = {
        str(layer.get("label_key") or "")
        for layer in (support_layers or [])
        if isinstance(layer, Mapping) and str(layer.get("kind") or "") == "bubble"
    }
    support_masks = build_support_masks(text_support_layers, W, H)

    needs_confirm: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    generated_ids: list[str] = []
    cached_ids: list[str] = []
    queued: list[dict[str, Any]] = []

    for target in targets or []:
        label_key = str(target.get("label_key") or "")
        index = target.get("index")
        group = target.get("group") or "框内"
        bbox = target.get("bbox")
        if not bbox or len(bbox) != 4:
            skipped.append({"label_key": label_key, "index": index, "group": group, "reason": "no_geometry"})
            continue
        # R28：同框确定性掩膜/气泡亮区作为支撑域；在“膨胀”前剔除角部速度线等非文字暗块，
        # 避免 LaMa 把画面线稿当字形重绘（如 #06/#07 的四角）。无支撑时保持旧行为。
        support = support_masks.get(label_key)
        support_pad = SUPPORT_TEXT_PAD
        support_corner_margin = 0.0
        if support is None and label_key in bubble_support_keys:
            support = build_bubble_support(gray, bbox)
            support_pad = 2
            support_corner_margin = 0.12
        mask, stats = build_mask(
            gray,
            bbox,
            dilate=dilate_px,
            support=support,
            support_pad=support_pad if support is not None else 0,
            support_corner_margin=support_corner_margin,
        )
        if stats.get("fallback") == "empty_box":
            skipped.append({"label_key": label_key, "index": index, "group": group, "reason": "no_geometry"})
            continue
        hint = bool(target.get("needs_confirm_hint"))
        extra = ["client_flagged"] if hint else []
        reasons = assess_confidence(bbox, stats, page_width=W, page_height=H, extra_reasons=extra)
        low_confidence = bool(reasons)
        layer_id = f"gen:{label_key}:{MODEL_ID}"
        mask_sha = _mask_digest(mask, bbox, dilate_px, W, H)
        existing = existing_layers.get(layer_id)
        existing_ok = bool(
            existing
            and existing.get("mask_sha256") == mask_sha
            and existing.get("mask_algorithm") == MASK_ALGORITHM
            and int(existing.get("dilate", -1)) == int(dilate_px)
            and is_layer_rel_path(existing.get("path"))
            and resolve_layer_file(page_dir, existing.get("path")) is not None
        )
        if existing_ok and not force:
            cached_ids.append(layer_id)
            continue
        per_target_confirmed = bool(confirm or target.get("confirmed_hint"))
        if low_confidence and (auto or not per_target_confirmed):
            entry = {
                "label_key": label_key,
                "index": index,
                "group": group,
                "bbox": [int(v) for v in bbox],
                "reasons": reasons,
                "reason": reasons[0] if reasons else "low_confidence",
                "needsMaskConfirm": True,
                "needs_confirm": True,
                "mask_px": int(stats.get("mask_px") or 0),
                "mask_coverage": float(stats.get("coverage") or 0.0),
                "mask_bbox": stats.get("mask_bbox"),
                "client_flagged": hint,
            }
            needs_confirm.append(entry)
            skipped.append({"label_key": label_key, "index": index, "group": group, "reason": "needs_confirm"})
            continue
        queued.append(
            {
                "id": layer_id,
                "label_key": label_key,
                "index": index,
                "group": group,
                "bbox": [int(v) for v in bbox],
                "mask": mask,
                "stats": stats,
                "mask_sha256": mask_sha,
                "reasons": reasons,
                "low_confidence": low_confidence,
                "confirmed": bool(low_confidence),
                "client_flagged": hint,
            }
        )

    model_path: Path | None = None
    window_outputs: dict[tuple[int, int], Any] = {}
    target_windows: dict[str, list[tuple[int, int]]] = {}
    inference_ms = 0
    if queued:
        model_path = resolve_model_path(data_dir)
        # R31：按生成式算力设置（data_dir/generative_settings.json）构建会话；
        # R32：auto 在 DML+兼容模型可用时优先 DirectML；不可用/失败时 _get_session 回退 CPU。
        bundle = _get_session(model_path, data_dir=data_dir)
        session = bundle["session"]
        padded_h = max(H, WINDOW_SIZE)
        padded_w = max(W, WINDOW_SIZE)
        xs = _window_origins(padded_w)
        ys = _window_origins(padded_h)
        needed: set[tuple[int, int]] = set()
        for item in queued:
            mask = item["mask"]
            mb = item["stats"].get("mask_bbox") or [0, 0, W, H]
            windows: list[tuple[int, int]] = []
            for x in xs:
                if x + WINDOW_SIZE <= mb[0] or x >= mb[2]:
                    continue
                for y in ys:
                    if y + WINDOW_SIZE <= mb[1] or y >= mb[3]:
                        continue
                    if mask[y : y + WINDOW_SIZE, x : x + WINDOW_SIZE].any():
                        windows.append((x, y))
                        needed.add((x, y))
            if not windows:
                windows = [(min(xs, key=lambda v: abs(v - mb[0])), min(ys, key=lambda v: abs(v - mb[1])))]
                needed.add(windows[0])
            target_windows[item["id"]] = windows
        if len(needed) > MAX_WINDOWS:
            raise GenerativeError(
                "GENERATIVE_TOO_MANY_WINDOWS",
                f"本次需要 {len(needed)} 个 512×512 推理窗口（上限 {MAX_WINDOWS}），请减少目标数量后分批",
                status=422,
            )
        inf_started = time.time()
        for x, y in sorted(needed, key=lambda p: (p[1], p[0])):
            union = np.zeros((WINDOW_SIZE, WINDOW_SIZE), dtype=bool)
            members = []
            for item in queued:
                if (x, y) not in target_windows.get(item["id"], []):
                    continue
                mask_crop = item["mask"][y : min(y + WINDOW_SIZE, H), x : min(x + WINDOW_SIZE, W)]
                if mask_crop.size and mask_crop.any():
                    union[: mask_crop.shape[0], : mask_crop.shape[1]] |= mask_crop
                    members.append(item["id"])
            if not members:
                continue
            crop = _crop_window(rgb, x, y, WINDOW_SIZE)
            try:
                out = _run_window(session, crop, union)
            except GenerativeError as exc:
                # R31：DML 会话初始化成功但推理期失败（算子不支持等）→ 记录回退 CPU 并重试当前窗口；
                # 只回退一次；CPU 仍失败则按原错误抛出（不吞错、不产出坏层）。
                if bundle["meta"].get("effective_device") == "dml" and exc.code == "LAMA_INFERENCE_FAILED":
                    reason = _mark_dml_runtime_failure(
                        f"DirectML 推理失败，已回退 CPU：{str(exc.message)[:300]}"
                    )
                    bundle = _get_session(
                        model_path,
                        data_dir=data_dir,
                        force_cpu=True,
                        fallback_reason=reason,
                    )
                    session = bundle["session"]
                    out = _run_window(session, crop, union)
                else:
                    raise
            window_outputs[(x, y)] = out
            # 该窗口内没有任何需生成目标的掩膜时也无需推理
        inference_ms = int((time.time() - inf_started) * 1000)

    # R32：记录实际用于推理的模型（DML 时是 lama-manga_fp16_dml.onnx；回退 CPU 时是原始模型）。
    used_model_path: Path | None = model_path
    used_model_variant = "cpu"
    if queued:
        actual_model = str(bundle["meta"].get("model_path") or "")
        if actual_model:
            used_model_path = Path(actual_model)
        used_model_variant = str(bundle["meta"].get("model_variant") or "cpu")

    # 组装每个排队目标的透明层 + 落盘
    final_layers: dict[str, dict[str, Any]] = dict(existing_layers)
    layer_dir = page_dir / "layers"
    if queued:
        layer_dir.mkdir(parents=True, exist_ok=True)
    for item in queued:
        mask = item["mask"]
        mb = item["stats"].get("mask_bbox")
        if not mb:
            skipped.append(
                {"label_key": item["label_key"], "index": item["index"], "group": item["group"], "reason": "empty_mask"}
            )
            continue
        mx0, my0, mx1, my1 = [int(v) for v in mb]
        cw, ch = mx1 - mx0, my1 - my0
        crop_rgb = np.zeros((ch, cw, 3), dtype=np.uint8)
        target_mask = mask[my0:my1, mx0:mx1]
        for x, y in target_windows.get(item["id"], []):
            out = window_outputs.get((x, y))
            if out is None:
                continue
            ix0 = max(mx0, x)
            iy0 = max(my0, y)
            ix1 = min(mx1, x + WINDOW_SIZE)
            iy1 = min(my1, y + WINDOW_SIZE)
            if ix1 <= ix0 or iy1 <= iy0:
                continue
            sub_mask = mask[iy0:iy1, ix0:ix1]
            sub_out = out[iy0 - y : iy1 - y, ix0 - x : ix1 - x]
            region = crop_rgb[iy0 - my0 : iy1 - my0, ix0 - mx0 : ix1 - mx0]
            region[sub_mask] = sub_out[sub_mask]
        alpha = (target_mask.astype(np.uint8)) * 255
        rgba = np.dstack([crop_rgb, alpha])
        png_bytes = _encode_png_rgba(rgba)
        existing = existing_layers.get(item["id"])
        rel_path = (
            str(existing.get("path"))
            if existing and is_layer_rel_path(existing.get("path"))
            else _layer_file_name(item["id"])
        )
        if not is_layer_rel_path(rel_path):
            rel_path = _layer_file_name(item["id"])
        try:
            _atomic_write_bytes(page_dir / rel_path, png_bytes)
        except OSError as exc:
            raise GenerativeError("GENERATIVE_WRITE_FAILED", f"写入生成式层失败：{exc}", status=500) from exc
        now = utc_now_iso()
        record: dict[str, Any] = {
            "id": item["id"],
            "target_label_key": item["label_key"],
            "label_key": item["label_key"],
            "index": item["index"],
            "group": item["group"],
            "category": "generative",
            "source": "generative",
            "model": MODEL_ID,
            "path": rel_path,
            "left": mx0,
            "top": my0,
            "width": cw,
            "height": ch,
            "bbox": item["bbox"],
            "mask_bbox": [mx0, my0, mx1, my1],
            "sha256": hashlib.sha256(png_bytes).hexdigest(),
            "bytes": len(png_bytes),
            "mask_sha256": item["mask_sha256"],
            "mask_px": int(item["stats"].get("mask_px") or 0),
            "mask_coverage": float(item["stats"].get("coverage") or 0.0),
            "mask_algorithm": MASK_ALGORITHM,
            "dilate": int(dilate_px),
            "window_count": len(target_windows.get(item["id"], [])),
            "low_confidence": bool(item["low_confidence"]),
            "reasons": list(item["reasons"]),
            "confirmed": bool(item["confirmed"]),
            "client_flagged": bool(item["client_flagged"]),
            "created_at": now,
            "updated_at": now,
        }
        final_layers[item["id"]] = record
        generated_ids.append(item["id"])

    model_public: dict[str, Any] = {
        "id": MODEL_ID,
        "file": used_model_path.name if used_model_path is not None else MODEL_FILENAME,
        "variant": used_model_variant,
    }
    if used_model_path is not None:
        try:
            model_public.update(
                {"size": used_model_path.stat().st_size, "sha256": _sha256_file(used_model_path)}
            )
        except OSError:  # pragma: no cover
            pass

    layers_list = list(final_layers.values())
    changed = bool(queued) or (current is None and bool(final_layers))
    if changed:
        manifest = _new_manifest(project_id, file_id, file_name, image_sha256, W, H)
        manifest["model"] = model_public
        manifest["params"] = {
            "window": WINDOW_SIZE,
            "dilate": int(dilate_px),
            "halo_threshold": DEFAULT_HALO_THRESHOLD,
            "dark_threshold": DEFAULT_DARK_THRESHOLD,
            "roi_pad": ROI_PAD,
            "min_component_area": MIN_COMPONENT_AREA,
            "mask_algorithm": MASK_ALGORITHM,
        }
        manifest["updated_at"] = utc_now_iso()
        manifest["layers"] = layers_list
        atomic_write_json(generative_manifest_path(storage_root, project_id, file_id), manifest, indent=2)
        # 清理孤儿 PNG（重生成/原图变化后的旧层）
        used = {str(layer.get("path")) for layer in layers_list}
        try:
            for child in layer_dir.iterdir():
                if child.is_file() and child.suffix.lower() == ".png" and f"layers/{child.name}" not in used:
                    try:
                        child.unlink()
                    except OSError:
                        pass
        except OSError:
            pass
    return {
        "generated": generated_ids,
        "cached": cached_ids,
        "needs_confirm": needs_confirm,
        "skipped": skipped,
        "generative_layers": layers_list,
        "model": model_public,
        "windows": len(window_outputs),
        "inference_ms": inference_ms,
        "elapsed_ms": int((time.time() - started) * 1000),
        # R31：本次/当前生效算力（设备、线程、providers、回退原因）；旧字段全部保留。
        "compute": compute_summary(data_dir),
    }
