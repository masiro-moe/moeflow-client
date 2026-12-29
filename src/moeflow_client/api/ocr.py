"""本地文字识别（PP-OCRv6 medium，task-216）：health / settings。

    GET  /local/v1/ocr/health     引擎可用性 / 设备 / 线程 / 加载状态（不触发加载）
    GET  /local/v1/ocr/settings   当前 OCR 设置 + 可选项 + 生效状态
    PUT  /local/v1/ocr/settings   部分字段 {device?, hybrid_ratio?, cpu_threads?, parallel_workers?, filter_ruby?, npu_enabled?} → 校验/持久化/即时应用

* 路由挂在客户端本地 FastAPI 的 `/local/v1` 下（无需反代）。
* 设置文件 `data_dir/ocr_settings.json`：`{"version":1,"device":"hybrid"|"dml"|"cpu"|"auto",
  "hybrid_ratio":3.5,"cpu_threads":null|int,"parallel_workers":null|int,"filter_ruby":true|false,
  "npu_enabled":true|false}`。
  task-240：默认 device=hybrid（GPU 批处理 + CPU worker 并发）；旧 auto 兼容映射为 hybrid。
  `hybrid_ratio` ∈ 2.0..10.0、步长 0.5、默认 3.5（GPU 任务量:CPU 任务量，按块数；GPU 份额=ratio/(1+ratio)）。
* 校验：`device` ∈ hybrid/dml/cpu/auto（dml 需 `DmlExecutionProvider`，否则 422 `OCR_DEVICE_UNAVAILABLE`）；
  `cpu_threads` ∈ null 或 1..cpu_count；`parallel_workers` ∈ null(自动) 或 1..cpu_count；
  `filter_ruby` ∈ true/false（非法 422 `OCR_SETTINGS_INVALID`）。
  task-228：`cpu_threads` = 总线程预算；`parallel_workers` = CPU 按框并行 worker 上限
  （null=auto：P 核数 × 1 线程（pin 每 P 核 1 逻辑）；1=串行；DML 强制 1）。
  `filter_ruby`（task-225）默认开：过滤小号 kana-only 注音行，被滤行留在结果 `ruby_dropped`。
  task-73：`npu_enabled`（bool，默认 true，旧配置缺省 true）——hybrid 是否启用 NPU 池/权重；false 只停用
  NPU 池（enabled=false、weight=0），运行环境检测/安装能力保留。
* PUT 后即时 `apply_settings` 到进程单例（device/threads 变化 → 丢旧 session，下次识别惰性重建）。
* **无 sleep / 冷却**；本模块不跑推理。
"""

from __future__ import annotations

import os
import threading
from typing import Any

from fastapi import APIRouter, Request

from ..errors import ApiError
from ..ocr import engine as ocr_engine
from ..ocr import ratio_test as ocr_ratio_test
from ..ocr import settings as ocr_settings

router = APIRouter(prefix="/ocr", tags=["ocr"])

#: task-244：同一时刻只允许一个 ratio-test（会占用本地 OCR/GPU；避免与另一测试并发）
_RATIO_TEST_LOCK = threading.Lock()
#: task-280：同一时刻只允许一个 NPU 运行环境安装
_NPU_SETUP_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 依赖
# ---------------------------------------------------------------------------
def _ocr_engine(request: Request) -> ocr_engine.LocalOcrEngine:
    engine = getattr(request.app.state, "ocr_engine", None)
    if engine is None:  # pragma: no cover - 正常由 app.py 初始化
        engine = ocr_engine.get_engine()
    return engine


def _ocr_settings_store(request: Request) -> ocr_settings.OcrSettingsStore:
    store = getattr(request.app.state, "ocr_settings", None)
    if store is None:  # pragma: no cover - 正常由 app.py 初始化
        raise ApiError(500, "OCR_SETTINGS_UNAVAILABLE", "OCR 设置存储未初始化")
    return store


# ---------------------------------------------------------------------------
# 健康检查
# ---------------------------------------------------------------------------
@router.get("/health", summary="OCR 引擎可用性（PP-OCRv6 medium / CPU 全核 / DirectML）")
def ocr_health(request: Request) -> dict[str, Any]:
    engine = _ocr_engine(request)
    info = engine.describe()
    info["ok"] = bool(info["available"])
    info["status"] = "ready" if info["available"] else "unavailable"
    if not info["model_present"]:
        info["message"] = f"OCR 模型文件不存在：{info['model_dir']}"
    elif not info.get("dependencies_present", False):
        info["message"] = "缺少 OCR 依赖: " + ", ".join(info.get("missing_dependencies") or [])
    else:
        info["message"] = (
            f"可用（{info.get('effective_device', 'cpu')}，{info.get('threads')} 线程预算，"
            f"{info.get('workers', 1)} worker × {info.get('threads_per_worker', info.get('threads'))} 线程）"
        )
    store = getattr(request.app.state, "ocr_settings", None)
    if store is not None:
        info["settings"] = store.get()
    # task-280（21:1x）：health 顶层也带 cpu_model / cpu_is_core_ultra / e_core_hint（settings 同源）
    info.setdefault("cpu_model", ocr_settings.cpu_model())
    info.setdefault("cpu_is_core_ultra", ocr_settings._is_core_ultra(info.get("cpu_model")))
    info.setdefault("e_core_hint", ocr_settings.e_core_hint(info.get("cpu_model"), info.get("cpu_topology")))
    return info


# ---------------------------------------------------------------------------
# 设置
# ---------------------------------------------------------------------------
def _ocr_settings_bundle(
    engine: ocr_engine.LocalOcrEngine,
    store: ocr_settings.OcrSettingsStore,
) -> dict[str, Any]:
    store.ensure_loaded()
    current = store.get()
    info = engine.describe()
    providers = (
        list(info["providers"])
        if isinstance(info.get("providers"), list)
        else ocr_settings.available_providers()
    )
    cpu = int(os.cpu_count() or 1)
    threads = info.get("threads", ocr_settings.resolve_threads(current["cpu_threads"], cpu))
    pools = info.get("pools") or []
    return {
        "settings": {
            "device": current["device"],
            "hybrid_ratio": current.get("hybrid_ratio", ocr_settings.HYBRID_RATIO_DEFAULT),
            "cpu_threads": current["cpu_threads"],
            "parallel_workers": current.get("parallel_workers"),
            # task-280：新 UI 的核策略字段（旧 cpu_threads/parallel_workers 保留兼容）
            "cpu_reserved_p_cores": int(current.get("cpu_reserved_p_cores", 0) or 0),
            "allow_e_cores": bool(current.get("allow_e_cores", False)),
            "ratio_source": str(current.get("ratio_source", "default")),
            "npu_weight": float(current.get("npu_weight", ocr_settings.NPU_WEIGHT_EQUIV)),
            # task-73：NPU 开关（用户设置；默认 true）
            "npu_enabled": bool(current.get("npu_enabled", True)),
            "filter_ruby": bool(current.get("filter_ruby", True)),
        },
        "defaults": dict(ocr_settings.DEFAULT_SETTINGS),
        "hybrid_ratio": current.get("hybrid_ratio", ocr_settings.HYBRID_RATIO_DEFAULT),
        "hybrid_ratio_range": dict(ocr_settings.HYBRID_RATIO_RANGE),
        "hybrid_active": bool(info.get("hybrid_active")),
        "hybrid_crosspage": bool(info.get("hybrid_crosspage")),  # task-242：跨页混合 API 可用
        "cpu_count": cpu,
        "cpu_topology": info.get("cpu_topology"),
        # task-280（21:1x 用户决定）：CPU 型号 / 是否 Core Ultra / E 核提示枚举
        "cpu_model": info.get("cpu_model") or ocr_settings.cpu_model(),
        "cpu_is_core_ultra": bool(info.get("cpu_is_core_ultra", False)),
        "e_core_hint": info.get("e_core_hint") or ocr_settings.e_core_hint(
            info.get("cpu_model") or ocr_settings.cpu_model(), info.get("cpu_topology")
        ),
        "threads": threads,
        "requested_threads": info.get("requested_threads", current["cpu_threads"]),
        "parallel_workers": current.get("parallel_workers"),
        "workers": info.get("workers", 1),
        "threads_per_worker": info.get("threads_per_worker", threads),
        "effective_threads": info.get("effective_threads", threads),
        "parallel_mode": info.get("parallel_mode", "single"),
        "worker_pool_loaded": info.get("worker_pool_loaded", 0),
        "providers": providers,
        "device_options": ocr_settings.device_options(providers),
        "pools": pools,
        "npu_available": bool(info.get("npu_available", False)),
        "npu": info.get("npu") or {"available": False, "ep": None, "reason": ocr_settings.NPU_REASON, "next_steps": []},
        # task-73：NPU 开关（顶层显式暴露，供前端按钮/health 读取；health 由 describe 顶层同名字段给出）
        "npu_enabled": bool(current.get("npu_enabled", True)),
        "npu_active": bool(info.get("npu_active", False)),
        # task-280（21:1x）：权重来源（user/tested/default）与 NPU 等效权重（默认 2.0）
        "ratio_source": str(current.get("ratio_source", "default")),
        "npu_weight": float(current.get("npu_weight", ocr_settings.NPU_WEIGHT_EQUIV)),
        "pool_weights": info.get("pool_weights") or {
            str(p.get("id")): p.get("weight") for p in pools if p.get("enabled") and p.get("weight") is not None
        },
        "effective_device": info.get("effective_device")
        or ocr_settings.effective_device_for(str(current["device"]), providers),
        "available": bool(info.get("available")),
        # task-235：按原文语言自动选 rec 模型（ko → korean；其余 → default）
        "korean_available": bool(info.get("korean_available")),
        "model": {
            "name": ocr_engine.MODEL_NAME,
            "tier": ocr_engine.MODEL_TIER,
            "available": bool(info.get("available")),
            "model_present": bool(info.get("model_present")),
            "model_dir": info.get("model_dir"),
            "loaded": bool(info.get("loaded")),
            "korean_available": bool(info.get("korean_available")),
            "rec_models": info.get("rec_models") or {},
        },
        "applied": {
            "device": info.get("device"),
            "effective_device": info.get("effective_device"),
            "hybrid_ratio": info.get("hybrid_ratio", current.get("hybrid_ratio")),
            "hybrid_active": bool(info.get("hybrid_active")),
            "hybrid_crosspage": bool(info.get("hybrid_crosspage")),
            "threads": info.get("threads"),
            "parallel_workers": info.get("parallel_workers"),
            "workers": info.get("workers"),
            "threads_per_worker": info.get("threads_per_worker"),
            "cpu_reserved_p_cores": int(current.get("cpu_reserved_p_cores", 0) or 0),
            "allow_e_cores": bool(current.get("allow_e_cores", False)),
            "ratio_source": str(info.get("ratio_source", current.get("ratio_source", "default"))),
            "npu_weight": float(info.get("npu_weight", current.get("npu_weight", ocr_settings.NPU_WEIGHT_EQUIV))),
            "npu_enabled": bool(info.get("npu_enabled", current.get("npu_enabled", True))),
            "pools": pools,
            "loaded": bool(info.get("loaded")),
            "worker_pool_loaded": info.get("worker_pool_loaded", 0),
            "session_providers": list(info.get("session_providers") or []),
            "fallback_reason": info.get("device_fallback_reason"),
            "filter_ruby": bool(info.get("filter_ruby", True)),
        },
    }


@router.get("/settings", summary="OCR 设置（设备 CPU / DirectML、CPU 线程预算、并行 workers）")
def get_ocr_settings(request: Request) -> dict[str, Any]:
    return _ocr_settings_bundle(_ocr_engine(request), _ocr_settings_store(request))


@router.put(
    "/settings",
    summary="修改 OCR 设置（部分字段：device / cpu_threads / parallel_workers / filter_ruby）→ 校验、持久化并即时应用",
)
def put_ocr_settings(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    store = _ocr_settings_store(request)
    engine = _ocr_engine(request)
    store.ensure_loaded()
    try:
        merged = ocr_settings.validate_update(
            payload,
            store.get(),
            providers=ocr_settings.available_providers(),
            cpu_count=int(os.cpu_count() or 1),
        )
    except ocr_settings.OcrSettingsError as exc:
        raise ApiError(422, exc.code, exc.message) from exc
    store.set(merged)
    engine.apply_settings(
        device=merged["device"],
        hybrid_ratio=merged.get("hybrid_ratio", ocr_settings.HYBRID_RATIO_DEFAULT),
        threads=merged["cpu_threads"],
        filter_ruby=bool(merged.get("filter_ruby", True)),
        parallel_workers=merged.get("parallel_workers"),
        cpu_reserved_p_cores=merged.get("cpu_reserved_p_cores", 0),
        allow_e_cores=bool(merged.get("allow_e_cores", False)),
        npu_weight=float(merged.get("npu_weight", ocr_settings.NPU_WEIGHT_EQUIV)),
        ratio_source=str(merged.get("ratio_source", "default")),
        # task-73：NPU 开关 → 即时应用到引擎（下一次池计划/调度生效；不清会话）
        npu_enabled=bool(merged.get("npu_enabled", True)),
    )
    return _ocr_settings_bundle(engine, store)


@router.post("/npu/setup", summary="安装 OCR NPU 运行环境（onnxruntime-openvino → 独立 site-packages-npu）")
def post_ocr_npu_setup(request: Request) -> dict[str, Any]:
    """task-280（21:1x 用户决定）：检测 NPU 运行环境；未安装 → pip install onnxruntime-openvino 到独立目录
    （不覆盖客户端 venv 的 onnxruntime-directml）→ 重载 ORT → 返回最新 npu 探测结果。

    响应：`{ok, installed_now, message, rc, reloaded, target, log, npu:{available, ep, reason, next_steps,
    installed, hardware, packages, ort, npu_site_dir, npu_site_active, npu_equivalent_cores}, ...}`。
    同一时刻只允许一个安装（并发 → 409 `OCR_NPU_SETUP_BUSY`）。
    """
    if not _NPU_SETUP_LOCK.acquire(blocking=False):
        raise ApiError(409, "OCR_NPU_SETUP_BUSY", "正在安装 NPU 运行环境，请稍候再试")
    try:
        try:
            from ..ocr import npu as ocr_npu

            result = ocr_npu.install()
        except Exception as exc:  # noqa: BLE001
            raise ApiError(500, "OCR_NPU_SETUP_FAILED", f"NPU 运行环境安装失败：{type(exc).__name__}: {exc}") from exc
        info = _ocr_engine(request).describe()
        result["npu"] = {
            **({k: v for k, v in result.items() if k not in {"ok", "installed_now", "message", "rc", "reloaded", "target", "log", "npu"}}),
        }
        result["npu_pool"] = next((p for p in (info.get("pools") or []) if p.get("id") == "npu"), None)
        return result
    finally:
        _NPU_SETUP_LOCK.release()


@router.post(
    "/ratio-test",
    summary="一键测试本机 OCR 混合比例（CPU/DML 平均速度 + 7 个比例 → best / best_range）",
)
def post_ocr_ratio_test(
    request: Request, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    """从本地项目取 3 页有框页（~24–30 框），用**同一个已加载引擎**测：
    cpu 平均 / dml 平均 / 7 个比例 [1,1.5,2,3,5,10,20] → best、best_range（≤best+5% 连续区间）、
    recommended、message。不修改用户保存的 hybrid_ratio（ratio 为调用参数覆盖）；单 DML session。
    有自动化 run 正在跑 / 另一个 ratio-test 正在跑 → 409 `OCR_RATIO_TEST_BUSY`。
    """
    body = payload if isinstance(payload, dict) else {}
    project_id = body.get("project_id")
    if project_id is not None and (not isinstance(project_id, str) or not project_id.strip()):
        raise ApiError(422, "OCR_RATIO_TEST_INVALID", "project_id 必须是非空字符串")
    pages = body.get("pages", ocr_ratio_test.RATIO_TEST_DEFAULT_PAGES)
    if (
        isinstance(pages, bool)
        or not isinstance(pages, int)
        or not (1 <= pages <= ocr_ratio_test.RATIO_TEST_MAX_PAGES)
    ):
        raise ApiError(
            422,
            "OCR_RATIO_TEST_INVALID",
            f"pages 必须是 1~{ocr_ratio_test.RATIO_TEST_MAX_PAGES} 的整数，收到 {pages!r}",
        )
    db = getattr(request.app.state, "db", None)
    storage = getattr(request.app.state, "storage", None)
    if db is None or storage is None:
        raise ApiError(500, "OCR_RATIO_TEST_UNAVAILABLE", "本地数据库/存储未初始化，无法测试")
    engine = _ocr_engine(request)
    if not _RATIO_TEST_LOCK.acquire(blocking=False):
        raise ApiError(409, "OCR_RATIO_TEST_BUSY", "正在执行比例测试，请稍后再试")
    try:
        automation = getattr(request.app.state, "automation", None)
        if automation is not None:
            try:
                runs = automation.list(limit=50)
            except Exception:  # noqa: BLE001
                runs = []
            if any(getattr(run, "status", None) in {"queued", "running"} for run in runs):
                raise ApiError(
                    409,
                    "OCR_RATIO_TEST_BUSY",
                    "有自动化任务正在运行（会占用本地 OCR），请等它结束后再测",
                )
        try:
            selection = ocr_ratio_test.collect_ratio_test_pages(
                db,
                storage,
                project_id=str(project_id).strip() if isinstance(project_id, str) else None,
                pages=pages,
            )
        except ocr_ratio_test.RatioTestError as exc:
            raise ApiError(exc.status, exc.code, exc.message) from exc
        desc = engine.describe()
        if not desc.get("available"):
            raise ApiError(
                409,
                "OCR_RATIO_TEST_OCR_UNAVAILABLE",
                "本地 OCR 不可用："
                + str(desc.get("reason") or desc.get("message") or "模型/依赖缺失"),
            )
        if not desc.get("hybrid_active") or desc.get("effective_device") != "hybrid":
            raise ApiError(
                409,
                "OCR_RATIO_TEST_GPU_UNAVAILABLE",
                "当前没有可用的 DirectML GPU（OCR 未处于 hybrid 生效状态），无法测 DML/混合比例；"
                "请确认 GPU 与 onnxruntime-directml 可用。",
            )
        if not hasattr(engine, "recognize_blocks_pages"):
            raise ApiError(
                409, "OCR_RATIO_TEST_UNAVAILABLE", "当前 OCR 引擎不支持跨页比例测试（请升级引擎）"
            )
        try:
            return ocr_ratio_test.run_ratio_test(engine, selection)
        except ocr_ratio_test.RatioTestError as exc:
            raise ApiError(exc.status, exc.code, exc.message) from exc
        except Exception as exc:
            raise ApiError(
                409, "OCR_RATIO_TEST_FAILED", f"比例测试失败：{type(exc).__name__}: {exc}"
            ) from exc
    finally:
        _RATIO_TEST_LOCK.release()
