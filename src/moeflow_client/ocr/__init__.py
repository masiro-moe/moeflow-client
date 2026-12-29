"""本地文字识别（task-216）：PP-OCRv6 medium（det + rec）→ 文本块原文。

对外入口::

    from moeflow_client.ocr import get_engine, LocalOcrEngine, OcrError, OcrUnavailableError

    engine = get_engine()            # 进程单例（app 启动时已按 ocr_settings.json 应用设置）
    info = engine.describe()         # 能力/设备/加载状态（如实；不触发加载）
    result = engine.recognize_block(image_bytes, vertices)   # 8 个归一化浮点或像素 bbox
    # → {text, confidence, lines, elapsed_ms, vertical, line_count, ...}
    results = engine.recognize_blocks(image_bytes, blocks)   # task-228：按框并行（CPU worker 池，同序）
    result_ko = engine.recognize_block(image_bytes, vertices, language="ko")  # task-235：Korean rec

设置（`data_dir/ocr_settings.json`）：`{"version":1,"device":"cpu"|"dml"|"auto","cpu_threads":null|int,
`parallel_workers`:null|int,"filter_ruby":true|false}`；默认 `cpu` + `cpu_threads=null`（= 总线程预算
`os.cpu_count()`）+ `parallel_workers=null`（auto：P 核数 × 1 线程，pin 每 P 核 1 逻辑 CPU）。
`dml` 走 DirectML（单 session 串行；不要并发 2 个 DML session）。
**无 sleep / 冷却**；会话缓存；模型/依赖缺失不影响启动，`available=false` 如实上报。
"""

from __future__ import annotations

from .engine import (
    DEFAULT_PADDING_RATIO,
    DET_BOX_THRESH,
    DET_MAX_CANDIDATES,
    DET_MEAN,
    DET_RESIZE_MULTIPLE,
    DET_STD,
    DET_THRESH,
    DET_UNCLIP_RATIO,
    ENV_MODEL_DIR,
    IMAGE_SHAPE,
    LANGUAGE_TO_REC,
    MODEL_NAME,
    MODEL_TIER,
    REC_DEFAULT,
    REC_KOREAN,
    REC_VARIANTS,
    SUPPORTED_LANGUAGES,
    LocalOcrEngine,
    OcrError,
    OcrInputError,
    OcrUnavailableError,
    decode_image_bgr,
    default_model_dir,
    get_engine,
    normalize_language,
    rec_variant_for_language,
    reset_engine,
    resolve_block_bbox,
)
from .postprocess import filter_ruby_lines
from .settings import (
    DEFAULT_SETTINGS,
    DEVICE_IDS,
    MAX_AUTO_PARALLEL_WORKERS,
    OCR_SETTINGS_FILE,
    OcrSettingsError,
    OcrSettingsStore,
    auto_parallel_workers,
    cpu_pool_specs,
    normalize_reserved_p_cores,
    topological_pool_plan,
    available_providers,
    cpu_topology,
    device_options,
    effective_device_for,
    resolve_threads,
    resolve_worker_plan,
    validate_update,
)

__all__ = [
    "DEFAULT_PADDING_RATIO",
    "DEFAULT_SETTINGS",
    "DET_BOX_THRESH",
    "DET_MAX_CANDIDATES",
    "DET_MEAN",
    "DET_RESIZE_MULTIPLE",
    "DET_STD",
    "DET_THRESH",
    "DET_UNCLIP_RATIO",
    "DEVICE_IDS",
    "ENV_MODEL_DIR",
    "IMAGE_SHAPE",
    "LANGUAGE_TO_REC",
    "MAX_AUTO_PARALLEL_WORKERS",
    "MODEL_NAME",
    "MODEL_TIER",
    "OCR_SETTINGS_FILE",
    "REC_DEFAULT",
    "REC_KOREAN",
    "REC_VARIANTS",
    "SUPPORTED_LANGUAGES",
    "LocalOcrEngine",
    "OcrError",
    "OcrInputError",
    "OcrSettingsError",
    "OcrSettingsStore",
    "OcrUnavailableError",
    "available_providers",
    "auto_parallel_workers",
    "cpu_topology",
    "cpu_pool_specs",
    "decode_image_bgr",
    "default_model_dir",
    "device_options",
    "effective_device_for",
    "filter_ruby_lines",
    "get_engine",
    "normalize_language",
    "normalize_reserved_p_cores",
    "rec_variant_for_language",
    "reset_engine",
    "resolve_block_bbox",
    "resolve_threads",
    "resolve_worker_plan",
    "topological_pool_plan",
    "validate_update",
]
