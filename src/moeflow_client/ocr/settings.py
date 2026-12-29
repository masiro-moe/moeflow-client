"""OCR 设置（task-216 / task-228）：识别设备（CPU / GPU DirectML）、CPU 总线程预算与并行 worker 数。

存储：`data_dir/ocr_settings.json`（原子写 `.tmp` + `os.replace`；线程锁；
坏文件备份 `.corrupt` 后回退默认）。

```jsonc
{"version": 1, "device": "cpu" | "dml" | "auto", "cpu_threads": null | int,
 "parallel_workers": null | int, "filter_ruby": true | false,
 "npu_enabled": true | false}
```

* 默认 `device="cpu"`；`cpu_threads=null` 表示自动（= `os.cpu_count()`）。**`cpu_threads` 是
  「总线程预算」**（旧版只有 1 个 session 时就是该 session 的 `intra_op_num_threads`，语义兼容）：
  多 worker 并行时 `threads_per_worker = max(1, 预算 // workers)`。
* `parallel_workers`（task-228）：CPU 按框并行的 worker 上限。`null` = auto（实测推荐：
  **混合 CPU 取 P 核数**、每 P 核 1 worker × 1 线程并 pin 到该 P 核；i7-13700T → 8×1 = 2.8–3.1s/63 框；
  非混合取物理核数；无拓扑 → `min(预算, 16)`；见 `auto_parallel_workers` / `resolve_worker_plan`）。
  `1` = 串行（旧行为）；DML 生效时强制 1（单 session 不并发 Run；并发 2 个 DML session 实测会
  DXGI device removed）。每 worker 独立 det/rec session（内存换速度：本机 8 worker ≈ 1.9GB，
  16 worker ≈ 3.7GB，24 worker ≈ 5.4GB）。
* `dml`：Windows GPU DirectML（`DmlExecutionProvider`，需 `onnxruntime-directml`）；
  当前环境的 ONNX Runtime 没有该 provider 时 PUT 报 422 `OCR_DEVICE_UNAVAILABLE`。
* `auto`：有 DirectML 走 dml，否则 cpu。
* `filter_ruby`（task-225，默认 `true`）：过滤小号 kana-only 注音（ruby/furigana）行，
  不把注音混进正文；被过滤行保留在结果的 `ruby_dropped` 里。`false` = 关闭过滤（保留旧行为）。
* `npu_enabled`（task-73，默认 `true`；旧配置缺省 → `true`）：hybrid 模式下是否启用 NPU 池/权重。
  `false` 时 NPU 运行环境仍可检测/安装，但 `_build_pools` / 池计划不启用 NPU（`enabled=false`、`weight=0`）。
* 本模块**没有 sleep / 冷却**：设置只用在下一次会话创建时（换设备/线程数会丢弃旧会话）。
* 用户已明确要求两种模式：**CPU 自动全核** / **GPU DirectML**；默认 cpu。
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
from pathlib import Path
from typing import Any

OCR_SETTINGS_FILE = "ocr_settings.json"
OCR_SETTINGS_VERSION = 1

#: UI 顺序（task-240）：混合（默认）→ 单 GPU DML → 单 CPU 兜底；旧 "auto" 仍接受（映射 hybrid）
#: task-290（275HX NPU 经验）：追加 "npu"（单 NPU：PP-OCRv6 det+rec 走 OpenVINO/QNN NPU EP，device_type=NPU）。
#: "npu" 不在 UI_DEVICE_IDS（hybrid 的 NPU 池单独控制），只有显式 device="npu" 才用。
DEVICE_IDS = ("hybrid", "dml", "cpu", "auto", "npu")
UI_DEVICE_IDS = ("hybrid", "dml", "cpu")
NPU_PROVIDERS = ("OpenVINOExecutionProvider", "QNNExecutionProvider")
#: task-290：NPU EP provider options（OpenVINO：显式 device_type=NPU，不写会落 CPU/GPU；precision 可选 FP16/ACCURACY；QNN：backend_path=qnn）
def npu_provider_options(ep: str) -> dict[str, Any]:
    if ep == "OpenVINOExecutionProvider":
        opts: dict[str, Any] = {"device_type": "NPU"}
        prec = (os.environ.get("MOEFLOW_NPU_PRECISION") or "").strip().upper()
        if prec in {"FP16", "ACCURACY"}:
            opts["precision"] = prec
        return opts
    return {"backend_path": "qnn"}


def npu_provider_for(providers: list[str] | None = None) -> str | None:
    """可用 NPU EP 名（OpenVINO 优先，其次 QNN；MOEFLOW_NPU_EP 可强制）；没有则 None。"""
    have = set(providers if providers is not None else available_providers())
    order = list(NPU_PROVIDERS)
    forced = (os.environ.get("MOEFLOW_NPU_EP") or "").strip().lower()
    if forced == "qnn":
        order = ["QNNExecutionProvider", "OpenVINOExecutionProvider"]
    elif forced in {"openvino", "ov"}:
        order = ["OpenVINOExecutionProvider", "QNNExecutionProvider"]
    for p in order:
        if p in have:
            return p
    return None
#: task-240：hybrid_ratio（GPU:CPU 按块数）= ratio:1；GPU 份额 = ratio/(1+ratio)
HYBRID_RATIO_MIN = 1.0
HYBRID_RATIO_MAX = 20.0
HYBRID_RATIO_STEP = 0.5
HYBRID_RATIO_DEFAULT = 3.5
HYBRID_RATIO_RANGE: dict[str, float] = {
    "min": HYBRID_RATIO_MIN,
    "max": HYBRID_RATIO_MAX,
    "step": HYBRID_RATIO_STEP,
    "default": HYBRID_RATIO_DEFAULT,
}
#: 默认值（task-240）：ocr 默认 hybrid（GPU 批处理 + CPU worker 并发）
#: task-280：CPU 核心参与策略取代旧的「CPU 线程数」语义（cpu_threads / parallel_workers 仅兼容保留）：
#:   cpu_reserved_p_cores = 保留多少 P 个物理核不参与（0..P 核数；null → 0 = 大核全上）
#:   allow_e_cores = 是否加入 E 核池（默认 false；E 核慢时可能拖慢整体）
#: NPU 池加入 hybrid 时的等效核数（275HX 实测 272.8ms/框 ≈ 2.03× 13600K P 单核）——先定义，供 DEFAULT_SETTINGS 用
NPU_WEIGHT_EQUIV = 2.0
DEFAULT_SETTINGS: dict[str, Any] = {
    "device": "hybrid",
    "hybrid_ratio": HYBRID_RATIO_DEFAULT,
    "cpu_threads": None,
    "parallel_workers": None,
    "cpu_reserved_p_cores": 0,
    "allow_e_cores": False,
    "filter_ruby": True,
    # task-280（21:1x 用户决定）：权重来源与 NPU 等效权重。
    # ratio_source: 'default'（参考默认 3.5）| 'user'（用户手动保存）| 'tested'（测试最佳比例结果）
    "ratio_source": "default",
    # npu_weight：NPU 相对 GPU 的等效权重（275HX 实测 ≈2 个大核 → 默认 2.0；用户/测试可覆盖）
    "npu_weight": NPU_WEIGHT_EQUIV,
    # task-73（用户 2026-12-28）：hybrid 是否启用 NPU 池/权重的真实开关（默认 true 保持旧行为；
    # 旧配置缺省 → true）。false 只停用 NPU 池/权重，不删除运行环境与探测/安装能力。
    "npu_enabled": True,
}
RATIO_SOURCES = ("default", "user", "tested")
NPU_WEIGHT_MIN = 0.5
NPU_WEIGHT_MAX = 8.0

#: task-280：NPU 池（275HX 实测 ≈2 个大核；可加入 hybrid）。环境未装 → available=false + next_steps。
NPU_AVAILABLE = False  # 兼容常量：真实可用性由 ocr.npu.probe() 动态探测
NPU_REASON = "产品暂未接入 NPU EP"
NPU_BATCH = 16
#: pool id 顺序：GPU → P 核 → E 核 → NPU
POOL_IDS = ("gpu", "p_cores", "e_cores", "npu")
#: DML 每次批量领取的最大块数（task-240/280：GPU 批 ≤16 块）
GPU_BATCH_MAX = 16

#: CPU 并行 worker 的 auto 上限（无拓扑时的兜底；混合 CPU auto 取 P 核数 ≤ 此值）。
#: 每 worker 1 线程时 16 个 session ≈ 3.7GB RSS（i7-13700T 实测）；auto 实际 8×1 ≈ 1.9GB。
MAX_AUTO_PARALLEL_WORKERS = 16

DML_PROVIDER = "DmlExecutionProvider"
CPU_PROVIDER = "CPUExecutionProvider"

_DEVICE_META: dict[str, dict[str, str]] = {
    "hybrid": {
        "label": "混合（GPU + CPU，推荐）",
        "description": "GPU 批处理 + CPU worker 并发抢块（比例 hybrid_ratio，默认 3.5:1）；DML 不可用自动回退 CPU",
    },
    "cpu": {
        "label": "CPU（自动全核）",
        "description": "CPU 推理，自动使用本机全部逻辑核心（os.cpu_count()，不封顶）",
    },
    "dml": {
        "label": "Windows GPU（DirectML）",
        "description": "Windows 显卡 → DmlExecutionProvider（需 onnxruntime-directml；不依赖 CUDA）",
    },
    "auto": {
        "label": "自动选择（兼容旧设置）",
        "description": "旧值 auto 等同 hybrid（有 DirectML 用 GPU+CPU 混合，否则 CPU）",
    },
    "npu": {
        "label": "NPU（Intel AI Boost / OpenVINO，单 NPU）",
        "description": "PP-OCRv6 det+rec 均走 NPU EP（OpenVINO device_type=NPU；QNN backend_path=qnn）；"
                       "需 onnxruntime-openvino 1.24.1 + openvino 2025.4.1 运行库 + Intel NPU 驱动；失败不回退 CPU 冒充 NPU",
    },
}

_DML_UNAVAILABLE_REASON = (
    "未检测到 DmlExecutionProvider（需安装 onnxruntime-directml；DirectML 支持 Windows 上的 DirectX 显卡）"
)
NPU_UNAVAILABLE_REASON = (
    "未检测到 OpenVINOExecutionProvider / QNNExecutionProvider（NPU 需要 onnxruntime-openvino 1.24.1 + openvino 2025.4.1 "
    "运行库 + Intel NPU 驱动；产品 venv 默认只有 DirectML 版 ORT）"
)


def cpu_count() -> int:
    """本机可用逻辑 CPU 数（至少 1）。"""
    return int(os.cpu_count() or 1)


def available_providers() -> list[str]:
    """当前 onnxruntime 可用的 ExecutionProvider 列表（无 onnxruntime → []）。"""
    try:
        import onnxruntime as ort  # noqa: PLC0415 - 可选依赖，缺失也能启动

        return [str(p) for p in ort.get_available_providers()]
    except Exception:  # noqa: BLE001 - 打包缺 onnxruntime 也能启动
        return []


def dml_available(providers: list[str] | None = None) -> bool:
    plist = providers if providers is not None else available_providers()
    return DML_PROVIDER in set(plist)


def effective_device_for(device: str, providers: list[str] | None = None) -> str:
    """请求设备 → 预期实际生效设备（cpu / dml / hybrid；hybrid 不可用 → cpu）。

    task-240：hybrid 生效值就是 "hybrid"（内部 DML 线程 + CPU worker 并发）；旧 auto → hybrid。
    """
    have = providers if providers is not None else available_providers()
    if device in {"hybrid", "auto"}:
        return "hybrid" if DML_PROVIDER in set(have) else "cpu"
    if device == "dml" and DML_PROVIDER in set(have):
        return "dml"
    if device == "npu":
        if any(p in set(have) for p in NPU_PROVIDERS):
            return "npu"
        # task-290（275HX 经验）：venv 的 ORT 是 DirectML 版（无 NPU EP），但独立 NPU 目录里装了
        # onnxruntime-openvino（+ openvino 运行库且能看到 NPU 设备）→ 仍可预期 npu：会话创建时 activate_npu_ort() 会切过去。
        try:
            from . import npu as _npu_mod  # noqa: PLC0415（同包 ocr/npu.py）

            if not providers and _npu_mod.find_npu_ort_dir() is not None:
                if _npu_mod.probe(cpumodel="", include_pnp=False).get("available"):
                    return "npu"
        except Exception:  # noqa: BLE001
            pass
    return "cpu"


def effective_device_from_session_providers(providers: list[str] | None) -> str:
    """由 `session.get_providers()` 反推实际生效设备（DML → dml，OpenVINO/QNN → npu，否则 cpu）。"""
    have = set(providers or [])
    if DML_PROVIDER in have:
        return "dml"
    if any(p in have for p in NPU_PROVIDERS):
        return "npu"
    return "cpu"


def provider_chain_for(device: str, providers: list[str] | None = None) -> list[Any]:
    """按请求设备生成 ORT providers 链（DML/NPU 后面始终保留 CPU 兜底；不支持算子回退到 CPU EP）。

    task-290：device == "npu" 时返回带 provider options 的元组 `[(EP, {"device_type": "NPU"}), CPUExecutionProvider]`
    （QNN → backend_path=qnn）—— ORT OpenVINO EP 不显式写 device_type=NPU 会落到 OpenVINO 的 CPU/GPU 设备。
    """
    plist = providers if providers is not None else available_providers()
    have = set(plist)
    if DML_PROVIDER in have and device in {"dml", "auto", "hybrid"}:
        return [DML_PROVIDER, CPU_PROVIDER]
    if device == "npu":
        ep = npu_provider_for(plist)
        if ep:
            return [(ep, npu_provider_options(ep)), CPU_PROVIDER]
    return [CPU_PROVIDER]


def resolve_threads(cpu_threads: int | None, cores: int | None = None) -> int:
    """`cpu_threads=null` → 自动全核 `os.cpu_count()`；显式值夹到 1..cpu_count。"""
    total = int(cores if cores is not None else cpu_count())
    total = max(1, total)
    if cpu_threads is None:
        return total
    try:
        value = int(cpu_threads)
    except (TypeError, ValueError):
        return total
    return max(1, min(value, total))


# ---------------------------------------------------------------------------
# CPU 拓扑（task-228；Windows GetLogicalProcessorInformationEx）
# ---------------------------------------------------------------------------
_TOPOLOGY_CACHE: dict[str, Any] | None | bool = None  # None=未探测；False=不可用
_CPU_MODEL_CACHE: dict[str, Any] = {}


def cpu_model() -> str | None:
    """CPU 型号字符串（Windows 注册表 ProcessorNameString；非 Windows/失败 → None；进程内缓存）。"""
    if "value" in _CPU_MODEL_CACHE:
        return _CPU_MODEL_CACHE["value"]
    name: str | None = None
    try:
        import platform  # noqa: PLC0415
        import sys  # noqa: PLC0415

        if sys.platform == "win32":
            import winreg  # noqa: PLC0415

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            ) as key:
                value, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            name = str(value).strip() or None
        else:
            raw = (platform.processor() or "").strip()
            name = raw or None
    except Exception:  # noqa: BLE001 - 探测失败不影响功能
        name = None
    _CPU_MODEL_CACHE["value"] = name
    return name


def _is_core_ultra(model: str | None) -> bool:
    """启发式：CPU 型号是否 Intel Core Ultra（Ultra 5/7/9 + 3 位数字）。"""
    if not model:
        return False
    return re.search(r"ULTRA\s*[579]\s*\d{3}", model.upper()) is not None


def e_core_hint(model: str | None, topology: dict[str, Any] | None) -> dict[str, Any]:
    """task-280 用户决策：按 CPU 型号给前端 E 核提示枚举。

    * `ultra_may_be_faster`：Intel Core Ultra（实测 275HX 的 E 16×1 80ms 快于 P 8×1 109.7ms）
    * `e_cores_slow`：13/14 代 Intel 大小核（13600K E≈0.10×P、13700T E≈0.17×P → 开 E 可能变慢）
    * `no_e_cores`：无 E 核（AMD 全大核 / 无混合拓扑 / 无拓扑）
    * `unknown`：有 E 核但型号未知（保守中性）
    """
    e_cores = int((topology or {}).get("e_cores") or 0)
    if e_cores <= 0:
        return {"value": "no_e_cores", "e_cores_faster": None}
    if _is_core_ultra(model):
        return {"value": "ultra_may_be_faster", "e_cores_faster": True}
    if model and ("INTEL" in model.upper()):
        return {"value": "e_cores_slow", "e_cores_faster": False}
    return {"value": "unknown", "e_cores_faster": None}


def _probe_windows_topology() -> dict[str, Any] | None:
    """Windows：按物理核探测 P/E 核分组（EfficiencyClass>0 → P 核）。其它平台/失败 → None。"""
    import ctypes  # noqa: PLC0415
    import sys  # noqa: PLC0415

    if sys.platform != "win32":
        return None
    try:

        class _GroupAffinity(ctypes.Structure):
            _fields_ = [
                ("Mask", ctypes.c_uint64),
                ("Group", ctypes.c_uint16),
                ("Reserved", ctypes.c_uint16 * 3),
            ]

        class _ProcessorRelationship(ctypes.Structure):
            _fields_ = [
                ("Flags", ctypes.c_ubyte),
                ("EfficiencyClass", ctypes.c_ubyte),
                ("Reserved", ctypes.c_ubyte * 20),
                ("GroupCount", ctypes.c_uint16),
                ("GroupMask", _GroupAffinity * 1),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetLogicalProcessorInformationEx.argtypes = [
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        kernel32.GetLogicalProcessorInformationEx.restype = ctypes.c_int
        length = ctypes.c_uint32(0)
        kernel32.GetLogicalProcessorInformationEx(0, None, ctypes.byref(length))
        if length.value == 0:
            return None
        buf = ctypes.create_string_buffer(length.value)
        if not kernel32.GetLogicalProcessorInformationEx(0, buf, ctypes.byref(length)):
            return None
        raw = buf.raw[: length.value]
    except Exception:  # noqa: BLE001 - 拓扑探测失败 → 退回保守计划
        return None

    cores: list[dict[str, Any]] = []
    offset = 0
    while offset + 8 <= len(raw):
        relationship = int.from_bytes(raw[offset : offset + 4], "little")
        size = int.from_bytes(raw[offset + 4 : offset + 8], "little")
        if size <= 0:
            break
        if relationship == 0:  # RelationProcessorCore
            efficiency = raw[offset + 9]
            group_count = int.from_bytes(raw[offset + 30 : offset + 32], "little")
            logical: list[int] = []
            for g in range(group_count):
                base = offset + 32 + 16 * g
                mask = int.from_bytes(raw[base : base + 8], "little")
                group = int.from_bytes(raw[base + 8 : base + 10], "little")
                for bit in range(64):
                    if mask & (1 << bit):
                        logical.append(group * 64 + bit)
            if logical:
                cores.append({"efficiency_class": efficiency, "logical_cpus": sorted(logical)})
        offset += size
    if not cores:
        return None
    p_cores = [c for c in cores if c["efficiency_class"] > 0]
    e_cores = [c for c in cores if c["efficiency_class"] == 0]
    hybrid = bool(p_cores and e_cores)
    if not hybrid:  # 非混合（全同 class，如 AMD）→ 全部按 P 核处理
        p_cores, e_cores = cores, []
    p_physical = [c["logical_cpus"][0] for c in p_cores]  # 每物理核取 1 个逻辑 CPU（避开 HT 兄弟）
    e_physical = [c["logical_cpus"][0] for c in e_cores]
    return {
        "physical_cores": len(cores),
        "logical_cores": sum(len(c["logical_cpus"]) for c in cores),
        "p_cores": len(p_cores),
        "e_cores": len(e_cores),
        "hybrid": hybrid,
        "smt": any(len(c["logical_cpus"]) > 1 for c in cores),
        "p_physical_cpus": p_physical,
        "e_physical_cpus": e_physical,
        "physical_cpus": p_physical + e_physical,
    }


def cpu_topology() -> dict[str, Any] | None:
    """缓存的 CPU 拓扑（Windows 成功 → dict；其它平台/失败 → None）。"""
    global _TOPOLOGY_CACHE
    if _TOPOLOGY_CACHE is False:
        return None
    if isinstance(_TOPOLOGY_CACHE, dict):
        return _TOPOLOGY_CACHE
    topo = _probe_windows_topology()
    _TOPOLOGY_CACHE = topo if topo is not None else False
    return topo


def normalize_reserved_p_cores(value: Any, p_cores: int, e_cores: int = 0) -> int:
    """task-280：宽松规范化 `cpu_reserved_p_cores` → 0..p_cores（null/非法 → 0）。"""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            return 0
        value = int(value)
    try:
        v = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(v, max(0, int(p_cores) + int(e_cores))))


def normalize_allow_e_cores(value: Any) -> bool:
    """task-280：严格布尔（只有 true 才是 true；落盘/缓存解析时宽松）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(value, int):
        return value == 1
    return False


def auto_parallel_workers(
    cpu_threads: int | None = None,
    cores: int | None = None,
    topology: dict[str, Any] | None = None,
    *,
    cpu_reserved_p_cores: int | None = None,
    allow_e_cores: bool = False,
) -> int:
    """`parallel_workers=null` 的 auto worker 数（task-228 实测推荐；task-280 P/E 池）。

    * 旧调用（两个核策略字段都不传）：有拓扑 → 混合取 P 核数、非混合取物理核数（≤16）；
      无拓扑 → `min(预算, 16)`。受总线程预算与 `MAX_AUTO_PARALLEL_WORKERS` 约束。
    * task-280：**显式给出** `cpu_reserved_p_cores`（或 `allow_e_cores=True`）且检测到拓扑时：
      P 池 = P 核数 − 保留（至少 1）+ （开 E 时）E 物理核数 × 1，不封顶于 16；无拓扑时退回旧行为。
    """
    total = max(1, int(cores if cores is not None else cpu_count()))
    budget = resolve_threads(cpu_threads, total)
    topo = topology if topology is not None else cpu_topology()
    has_topo = bool(topo and topo.get("p_physical_cpus"))
    # task-280：核策略字段（cpu_reserved_p_cores / allow_e_cores）只有**显式**给出时才生效；
    # 旧调用（不传）保持 task-228 语义（混合 CPU = P 核数；非混合 = 物理核数；无拓扑 = min(预算,16)）。
    if has_topo:
        p_n = len(topo.get("p_physical_cpus") or [])
        e_n = len(topo.get("e_physical_cpus") or [])
        if cpu_reserved_p_cores is not None or allow_e_cores:
            # 2026-12-26：保留范围 0..N(P+E)：先占 P 核，超出 P 的部分占 E 核；reserved==N → CPU 不参与（0）
            reserve = normalize_reserved_p_cores(cpu_reserved_p_cores, p_n, e_n)
            p_workers = max(0, p_n - min(reserve, p_n))
            e_reserved = max(0, reserve - p_n)
            e_workers = max(0, e_n - e_reserved) if allow_e_cores else 0
            if p_workers + e_workers <= 0:
                return 0
            return max(1, min(budget, p_workers + e_workers))
        preferred = topo["p_physical_cpus"] if topo.get("hybrid") else topo["physical_cpus"]
        return max(1, min(budget, len(preferred), MAX_AUTO_PARALLEL_WORKERS))
    return max(1, min(budget, MAX_AUTO_PARALLEL_WORKERS))


def _pool_entry(
    pool_id: str,
    *,
    workers: int,
    threads_per_worker: int,
    pin_cpus: list[int] | None,
    enabled: bool,
    available: bool = True,
    reason: str = "",
    weight: float | None = None,
    note: str = "",
    max_batch: int | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": pool_id,
        "workers": int(max(0, workers)),
        "threads_per_worker": int(max(1, threads_per_worker)),
        "pin_cpus": list(pin_cpus) if pin_cpus else [],
        "enabled": bool(enabled),
        "available": bool(available),
        "reason": reason,
    }
    if weight is not None:
        item["weight"] = weight
    if note:
        item["note"] = note
    if max_batch is not None:
        item["max_batch"] = int(max_batch)
    return item


def cpu_pool_specs(
    *,
    cpu_threads: int | None,
    parallel_workers: int | None,
    cores: int | None = None,
    topology: dict[str, Any] | None = None,
    cpu_reserved_p_cores: int | None = None,
    allow_e_cores: bool = False,
    n_blocks: int | None = None,
) -> dict[str, Any]:
    """task-280：CPU 侧 P 核池 / E 核池规格（纯函数；不依赖 engine）。

    返回 `{pools: [p_cores, e_cores], workers, threads_per_worker, pin_cpus, p_workers, e_workers,
    max_workers, auto, budget, requested_workers, reserved_p_cores}`。
    * 有拓扑：P 池 pin = P 物理核列表的前 (P 核数 − 保留) 个（保留下来的 P 核不参与）；
      E 池 pin = E 物理核列表（仅 allow_e_cores=true 时建池），workers = E 物理核数，×1 线程。
    * 无拓扑：单池（pin=空）→ `min(预算, 16)`（reserved/allow 不生效）。
    * 显式 `parallel_workers=N`（旧客户端）：不建 E 池，按预算/N 线程旧语义（不 pin）。
    * `n_blocks`：每池 worker 数按比例截到总块数（至少 1），并保证合计 ≤ n_blocks。
    """
    total = max(1, int(cores if cores is not None else cpu_count()))
    budget = resolve_threads(cpu_threads, total)
    topo = topology if topology is not None else cpu_topology()
    has_topo = bool(topo and topo.get("p_physical_cpus"))
    p_phys = [int(c) for c in (topo.get("p_physical_cpus") or [])] if has_topo else []
    e_phys = [int(c) for c in (topo.get("e_physical_cpus") or [])] if has_topo else []
    reserved = normalize_reserved_p_cores(cpu_reserved_p_cores, len(p_phys), len(e_phys)) if has_topo else 0
    legacy_workers = parallel_workers is not None
    pools: list[dict[str, Any]] = []
    if legacy_workers:
        try:
            requested = int(parallel_workers)
        except (TypeError, ValueError):
            requested = auto_parallel_workers(cpu_threads, total, topo)
            legacy_workers = False
        if legacy_workers:
            requested = max(1, min(requested, total))
            max_workers = max(1, min(requested, budget))
            tpw = max(1, budget // max_workers)
            # 旧客户端显式 workers：保持旧语义（预算/workers 线程、不 pin）
            pools.append(
                _pool_entry("p_cores", workers=max_workers, threads_per_worker=tpw, pin_cpus=None, enabled=True)
            )
            auto = False
    if not legacy_workers:
        auto = True
        requested = auto_parallel_workers(cpu_threads, total, topo)
        if has_topo:
            n_p = len(p_phys)
            n_e = len(e_phys)
            # 2026-12-26（用户）：保留数范围 0..N（N=P+E 全部核心）：先保留 P 核；超过 P 的部分保留 E 核。
            #   reserved=P → P 池 0 worker（CPU 只用 E 核，需 allow_e_cores）；reserved=N → 全部保留 → CPU 跳过（两池都 0）。
            p_active = max(0, n_p - min(reserved, n_p))
            e_reserved = max(0, reserved - n_p)
            p_workers = min(budget, p_active) if p_active > 0 else 0
            p_pin = p_phys[:p_workers]
            p_note = f"保留 {min(reserved, n_p)} 个 P 核" if reserved else ""
            pools.append(
                _pool_entry(
                    "p_cores", workers=p_workers, threads_per_worker=1, pin_cpus=p_pin,
                    enabled=p_workers > 0,
                    reason=("" if p_workers > 0 else ("全部核心已保留 → 跳过 CPU" if reserved >= n_p + n_e else "P 核全部保留（未保留 P 核）")),
                    note=p_note,
                )
            )
            remaining_budget = max(0, budget - p_workers)
            if allow_e_cores and e_phys:
                # 2026-12-26：保留数先占 P 核、超出部分占 E 核 → 可用 = (N − reserved) − 已用 P（= p_workers）
                e_active = max(0, n_e - e_reserved) if reserved > n_p else n_e
                e_active = max(0, min(n_e, e_active))
                e_workers = min(e_active, remaining_budget)
                e_reason = "" if e_workers > 0 else ("全部核心已保留 → 跳过 CPU" if reserved >= n_p + n_e else "线程预算不足")
                pools.append(
                    _pool_entry(
                        "e_cores", workers=max(0, e_workers), threads_per_worker=1,
                        pin_cpus=e_phys[:max(0, e_workers)], enabled=e_workers > 0,
                        available=True, reason=e_reason,
                    )
                )
            elif e_phys:
                pools.append(
                    _pool_entry(
                        "e_cores", workers=0, threads_per_worker=1, pin_cpus=[], enabled=False,
                        reason="未开启 E 核（allow_e_cores=false）",
                    )
                )
            max_workers = max(0, sum(int(p["workers"]) for p in pools))
        else:
            max_workers = max(1, min(budget, MAX_AUTO_PARALLEL_WORKERS))
            pools.append(
                _pool_entry("p_cores", workers=max_workers, threads_per_worker=1, pin_cpus=None, enabled=True)
            )
    # n_blocks 截断：按比例缩各池 worker 数（至少 1），保证总 workers ≤ n_blocks
    if n_blocks is not None and int(n_blocks) > 0 and max_workers > int(n_blocks):
        limit = max(1, int(n_blocks))
        enabled_specs = [p for p in pools if p["enabled"] and p["workers"] > 0] or pools[:1]
        weights = [int(p["workers"]) for p in enabled_specs]
        wsum = sum(weights) or 1
        scaled = [max(1, int(math.floor(limit * w / wsum))) for w in weights]
        while sum(scaled) > limit:
            idx = max(range(len(scaled)), key=lambda k: scaled[k])
            scaled[idx] -= 1
        it = iter(scaled)
        for p in pools:
            if p in enabled_specs:
                k = next(it)
                p["workers"] = k
                if p.get("pin_cpus"):
                    p["pin_cpus"] = list(p["pin_cpus"])[:k]
    total_enabled = sum(int(p["workers"]) for p in pools if p["enabled"])
    workers = total_enabled if total_enabled > 0 else 0
    pin_cpus: list[int] = []
    for p in pools:
        if p["enabled"]:
            pin_cpus.extend(p.get("pin_cpus") or [])
    if pin_cpus and len(pin_cpus) != workers:
        pin_cpus = pin_cpus[:workers]
    p_pool = next((p for p in pools if p["id"] == "p_cores"), pools[0])
    e_pool = next((p for p in pools if p["id"] == "e_cores"), None)
    return {
        "pools": pools,
        "workers": workers,
        "threads_per_worker": int(max(1, int(p_pool["threads_per_worker"]))),
        "pin_cpus": pin_cpus if (pin_cpus and len(pin_cpus) == workers) else None,
        "p_workers": int(p_pool["workers"]) if p_pool["enabled"] else 0,
        "e_workers": int(e_pool["workers"]) if e_pool and e_pool["enabled"] else 0,
        "max_workers": max_workers,
        "auto": auto,
        "budget": budget,
        "requested_workers": requested,
        "reserved_p_cores": reserved,
    }


def resolve_worker_plan(
    *,
    cpu_threads: int | None,
    parallel_workers: int | None,
    n_blocks: int | None = None,
    cores: int | None = None,
    effective_device: str = "cpu",
    topology: dict[str, Any] | None = None,
    cpu_reserved_p_cores: int | None = None,
    allow_e_cores: bool = False,
) -> dict[str, Any]:
    """按设置 + 本次块数算「每页 worker 计划」（纯函数；engine.describe 与测试共用）。

    * `cpu_threads` = 总线程预算（null → 逻辑核数）。
    * `parallel_workers` = 旧客户端兼容字段；`null` → **auto（实测推荐）**：
      task-280：**P 核池** workers = P 物理核数 − `cpu_reserved_p_cores`（至少 1），每 worker
      1 线程并 `pin_cpus` 到各自的 P 物理核（保留的 P 核不参与）；`allow_e_cores=True` 时
      再加入 **E 核池**（E 物理核数 × 1 线程，pin 到 E 物理核）。无拓扑 → `min(预算, 16)`。
    * 显式 `parallel_workers=N`（旧客户端）→ `threads_per_worker = max(1, 预算 // min(N, 预算))`
      （如 cpu_threads=16 + parallel_workers=4 → 4×4）；`1` = 串行（旧行为）；不建 E 池。
    * `n_blocks`：本次实际 worker 数按比例截到 n_blocks；`None` = 不按块数截断（describe 用）。
    * `effective_device="dml"` → 永远 1 worker / 全部预算给该 session（DML 单 session 不并发 Run）。
    * 单块（n_blocks<=1）→ `mode="single"`：调用方走原串行路径（1 session × 全部预算）。
    """
    total = max(1, int(cores if cores is not None else cpu_count()))
    budget = resolve_threads(cpu_threads, total)
    topo = topology if topology is not None else cpu_topology()
    if effective_device == "dml":
        return {
            "mode": "dml_serial",
            "workers": 1,
            "threads_per_worker": budget,
            "effective_threads": budget,
            "budget": budget,
            "requested_workers": 1,
            "auto": False,
            "max_workers": 1,
            "pin_cpus": None,
            "pools": [_pool_entry("gpu", workers=1, threads_per_worker=budget, pin_cpus=None, enabled=True)],
            "reserved_p_cores": 0,
        }
    if n_blocks is not None and int(n_blocks) <= 1:
        return {
            "mode": "single",
            "workers": 1,
            "threads_per_worker": budget,
            "effective_threads": budget,
            "budget": budget,
            "requested_workers": 1,
            "auto": parallel_workers is None,
            "max_workers": 1,
            "pin_cpus": None,
            "pools": [_pool_entry("p_cores", workers=1, threads_per_worker=budget, pin_cpus=None, enabled=True)],
            "reserved_p_cores": 0,
        }
    spec = cpu_pool_specs(
        cpu_threads=cpu_threads,
        parallel_workers=parallel_workers,
        cores=total,
        topology=topo,
        cpu_reserved_p_cores=cpu_reserved_p_cores,
        allow_e_cores=bool(allow_e_cores),
        n_blocks=n_blocks,
    )
    workers = int(spec["workers"])
    threads_per_worker = int(spec["threads_per_worker"])
    return {
        "mode": "cpu_workers",
        "workers": workers,
        "threads_per_worker": threads_per_worker,
        "effective_threads": workers * threads_per_worker,
        "budget": budget,
        "requested_workers": int(spec["requested_workers"]),
        "auto": bool(spec["auto"]),
        "max_workers": int(spec["max_workers"]),
        "pin_cpus": spec["pin_cpus"],
        "pools": spec["pools"],
        "reserved_p_cores": int(spec["reserved_p_cores"]),
    }


def _npu_plan(
    *,
    planned_device: str,
    cpu_threads: int | None,
    parallel_workers: int | None,
    cpu_reserved_p_cores: int | None,
    allow_e_cores: bool,
    cores: int,
    topology: dict[str, Any] | None,
    providers: list[str],
) -> dict[str, Any] | None:
    """动态 NPU 探测（ocr.npu.probe）；失败/未装 → None（不拖垮 describe）。"""
    try:
        from . import npu as npu_mod  # noqa: PLC0415

        return npu_mod.probe(cpumodel=cpu_model() or "")
    except Exception:  # noqa: BLE001
        return None


def topological_pool_plan(
    *,
    planned_device: str,
    cpu_threads: int | None,
    parallel_workers: int | None,
    cpu_reserved_p_cores: int | None,
    allow_e_cores: bool,
    cores: int | None = None,
    topology: dict[str, Any] | None = None,
    providers: list[str] | None = None,
    npu_info: dict[str, Any] | None = None,
    ratio: float | None = None,
    npu_weight: float | None = None,
    npu_enabled: bool = True,
) -> dict[str, Any]:
    """task-280：describe()/health 的 `pools` + `npu_available` + `cpu_topology` 汇总。

    按「计划设备」给出各池（不加载会话，不触发推理）：
    * hybrid（DML 可用）：GPU 池 1 worker（1 DML session，批 ≤16，权重 r/(1+r)）+ CPU P/E 池
      （CPU 总权重 1/(1+r)，P:E 按 worker 数分；目标块数见 `targets`）；
    * dml：仅 GPU 池；cpu：仅 CPU P/E 池；hybrid 但 DML 不可用 → 等同 cpu（回退）。
    * `pools` 里始终带 `gpu` / `p_cores` / `e_cores` / `npu` 四项（未启用的 enabled=false + reason）。
    """
    total = max(1, int(cores if cores is not None else cpu_count()))
    prov = list(providers) if providers is not None else available_providers()
    have_dml = dml_available(prov)
    topo = topology if topology is not None else cpu_topology()
    eff = effective_device_for(planned_device if planned_device in {"hybrid", "dml", "cpu", "auto"} else "cpu", prov)
    hybrid_active = bool(eff == "hybrid")
    gpu_only = bool(eff == "dml")
    spec = cpu_pool_specs(
        cpu_threads=cpu_threads,
        parallel_workers=parallel_workers,
        cores=total,
        topology=topo,
        cpu_reserved_p_cores=cpu_reserved_p_cores,
        allow_e_cores=bool(allow_e_cores),
        n_blocks=None,
    )
    by_id = {p["id"]: dict(p) for p in spec["pools"]}
    ratio = _coerce_hybrid_ratio(ratio if ratio is not None else HYBRID_RATIO_DEFAULT)
    n_info = npu_info if isinstance(npu_info, dict) else _npu_plan(
        planned_device=planned_device, cpu_threads=cpu_threads, parallel_workers=parallel_workers,
        cpu_reserved_p_cores=cpu_reserved_p_cores, allow_e_cores=allow_e_cores, cores=total,
        topology=topo, providers=prov,
    )
    npu_avail = bool(n_info.get("available")) if isinstance(n_info, dict) and "available" in n_info else False
    # task-290（275HX 修复经验）：hybrid 的 NPU 池只在「EP 可用 且 能确认 NPU 设备」时启用
    # （npu_usable=True；旧版/模拟探针无此字段时沿用 available）。EP 可用但 OpenVINO 看不到 NPU（无驱动/非 Ultra）
    # → 不把 NPU 计入权重，避免把块分给会回退 CPU 的 NPU 池。
    if isinstance(n_info, dict) and "npu_usable" in n_info:
        npu_avail = bool(n_info.get("available") and n_info.get("npu_usable"))
    # task-73：NPU 池/权重仅在「可用 + hybrid 生效 + 用户开启（npu_enabled）」时启用。
    # 关闭只停用池/权重（available 仍如实报告），安装/探测能力不受影响。
    npu_switch = npu_enabled if isinstance(npu_enabled, bool) else True
    npu_active = bool(npu_avail and hybrid_active and npu_switch)
    # 2026-12-26：保留数达到全部核心 → CPU 不参与（p_cores/e_cores 都 0 worker）。hybrid 实际退化为 GPU-only（+NPU 若可用）。
    _cpu_pool_workers = sum(int(x.get("workers") or 0) for x in (by_id.get("p_cores") or {}, by_id.get("e_cores") or {}) if x.get("enabled"))
    cpu_skipped = bool(hybrid_active and _cpu_pool_workers <= 0)
    # 权重公式（任务量等效）：
    #   二池（NPU 不可用/未启用）：GPU 份额 = r/(1+r)；CPU 份额 = 1/(1+r)（P/E 再按 worker 数分）
    #   三池（hybrid 且 NPU 可用）：w_gpu = r，w_cpu = 1，w_npu = npu_weight（默认 2.0，等效 ≈2 个大核）
    #     → 总权重 = r + 1 + npu_weight → gpu = r/总，cpu = 1/总，npu = npu_weight/总
    npu_w = float(NPU_WEIGHT_EQUIV if npu_weight is None else max(NPU_WEIGHT_MIN, min(NPU_WEIGHT_MAX, float(npu_weight))))
    if cpu_skipped:
        # CPU 跳过：权重只在 GPU（与可用 NPU）之间按 r : npu_weight 分；无 NPU 时 GPU=1
        cpu_share = 0.0
        if npu_active:
            _den = ratio + npu_w
            gpu_share = ratio / _den
            npu_share = npu_w / _den
        else:
            gpu_share = 1.0
            npu_share = 0.0
    elif npu_active:
        _den = ratio + 1.0 + npu_w
        gpu_share = ratio / _den
        cpu_share = 1.0 / _den
        npu_share = npu_w / _den
    else:
        gpu_share = ratio / (1.0 + ratio) if hybrid_active else 0.0
        cpu_share = (1.0 / (1.0 + ratio)) if hybrid_active else 1.0
        npu_share = 0.0
    pools: list[dict[str, Any]] = []
    # --- GPU ---
    if gpu_only or hybrid_active:
        gpu = _pool_entry(
            "gpu", workers=1, threads_per_worker=1, pin_cpus=None, enabled=True,
            weight=1.0 if gpu_only else round(gpu_share, 4),
            note="1 DML session（批 ≤%d，按批串行）" % GPU_BATCH_MAX,
        )
        gpu["max_batch"] = GPU_BATCH_MAX
        gpu["session"] = "dml"
        pools.append(gpu)
    else:
        rsn = _DML_UNAVAILABLE_REASON if planned_device in {"hybrid", "auto"} else "当前设备为 CPU（未启用 GPU 池）"
        pools.append(_pool_entry("gpu", workers=0, threads_per_worker=1, pin_cpus=None, enabled=False, available=have_dml, reason=rsn))
    # --- CPU P / E ---
    p_pool = by_id.get("p_cores") or _pool_entry("p_cores", workers=0, threads_per_worker=1, pin_cpus=None, enabled=False)
    e_pool = by_id.get("e_cores") or _pool_entry("e_cores", workers=0, threads_per_worker=1, pin_cpus=None, enabled=False, reason="无 E 核（或未检测到混合拓扑）")
    if gpu_only:
        p_pool = {**p_pool, "workers": 0, "pin_cpus": [], "enabled": False, "reason": "当前设备为纯 GPU（dml）"}
        e_pool = {**e_pool, "workers": 0, "pin_cpus": [], "enabled": False, "reason": "当前设备为纯 GPU（dml）"}
    cpu_enabled_total = int(p_pool["workers"] if p_pool.get("enabled") else 0) + int(e_pool["workers"] if e_pool.get("enabled") else 0)
    for item in (p_pool, e_pool):
        if item.get("enabled"):
            w_w = float(item["workers"]) / float(cpu_enabled_total or 1)
            item["weight"] = round((1.0 if not hybrid_active else cpu_share) * w_w, 4)
            item.setdefault("note", "每物理核 1 worker × 1 线程，pin 专属物理核"
                            + ("（不启用超线程）" if topo and topo.get("smt") else ""))
    pools.extend([p_pool, e_pool])
    # --- NPU（task-280 用户 21:1x：可加入 hybrid，等效 ≈2 个大核；需运行环境已安装）---
    if npu_active:
        npu_pool = _pool_entry(
            "npu", workers=1, threads_per_worker=1, pin_cpus=None, enabled=True,
            weight=round(npu_share, 4), max_batch=NPU_BATCH,
            note="OpenVINO/QNN NPU EP（1 session，批 ≤%d；等效 ≈%g 个大核）" % (NPU_BATCH, NPU_WEIGHT_EQUIV),
        )
        npu_pool["ep"] = n_info.get("ep")
        npu_pool["npu_equivalent_cores"] = NPU_WEIGHT_EQUIV
        npu_pool["weight_equiv"] = NPU_WEIGHT_EQUIV
    else:
        # task-290：不可用原因优先用真实探测原因（n_info.reason / 硬件/驱动说明）；没有时退回旧常量
        _npu_reason = ""
        if isinstance(n_info, dict):
            _npu_reason = str(n_info.get("reason") or "")
            if not _npu_reason and n_info.get("available") and not npu_avail:
                _npu_reason = "；".join(str(s) for s in (n_info.get("next_steps") or [])[:1]) or "OpenVINO 运行时未列出 NPU 设备（需 Intel NPU 驱动/硬件）"
                _npu_reason = "NPU EP 可用但 NPU 设备未就绪：" + _npu_reason
        if npu_avail and not npu_switch:
            _npu_reason = "NPU 已关闭（在「NPU 运行环境」点「开启 NPU」后加入 hybrid）"
        elif npu_avail and not hybrid_active:
            _npu_reason = "NPU 已可用（仅 hybrid 模式加入）"
        npu_pool = _pool_entry(
            "npu", workers=0, threads_per_worker=1, pin_cpus=None, enabled=False,
            available=npu_avail,
            weight=round(npu_share, 4) if npu_avail else 0.0,
            max_batch=NPU_BATCH,
            reason=(_npu_reason or NPU_REASON),
        )
        npu_pool["npu_equivalent_cores"] = NPU_WEIGHT_EQUIV
        npu_pool["weight_equiv"] = NPU_WEIGHT_EQUIV
    pools.append(npu_pool)
    summary = (
        {
            k: topo.get(k)
            for k in ("hybrid", "physical_cores", "logical_cores", "p_cores", "e_cores", "smt")
        }
        if topo
        else None
    )
    if summary is not None:
        summary = dict(summary)
        summary["cpu_model"] = cpu_model()
    if summary is not None:
        summary = dict(summary)
        summary["cpu_model"] = cpu_model()
    npu_public = {
        "available": npu_avail,
        "npu_usable": bool(n_info.get("npu_usable")) if isinstance(n_info, dict) and "npu_usable" in n_info else npu_avail,
        # task-73：enabled = 用户开关；active = 本次实际是否启用（可用 + hybrid + 开关开）
        "enabled": bool(npu_switch),
        "active": bool(npu_active),
        "ep": (n_info.get("ep") if isinstance(n_info, dict) else None),
        "reason": (str(n_info.get("reason") or "") if isinstance(n_info, dict) else NPU_REASON) if npu_avail else str(npu_pool.get("reason") or NPU_REASON),
        "next_steps": list(n_info.get("next_steps") or []) if isinstance(n_info, dict) else [],
        "installed": bool(n_info.get("installed")) if isinstance(n_info, dict) else False,
        "hardware": (n_info.get("hardware") if isinstance(n_info, dict) else None),
        "packages": (n_info.get("packages") if isinstance(n_info, dict) else None),
        "ort": (n_info.get("ort") if isinstance(n_info, dict) else None),
        "npu_site_dir": (n_info.get("npu_site_dir") if isinstance(n_info, dict) else None),
        "npu_site_active": (n_info.get("npu_site_active") if isinstance(n_info, dict) else None),
        "npu_equivalent_cores": NPU_WEIGHT_EQUIV,
    }
    return {
        "pools": pools,
        "cpu_skipped": bool(cpu_skipped and hybrid_active),
        "npu_available": npu_avail,
        "npu_enabled": bool(npu_switch),
        "npu_active": bool(npu_active),
        "npu": npu_public,
        "cpu_topology": summary,
        "_spec": spec,
        "_planned_device": planned_device,
        "_effective_device": eff,
    }


def device_options(providers: list[str] | None = None) -> list[dict[str, Any]]:
    """`GET /ocr/settings.device_options`：动态由可用 providers 推导（含 available/reason）。"""
    plist = list(providers) if providers is not None else available_providers()
    have_dml = DML_PROVIDER in set(plist)
    options: list[dict[str, Any]] = []
    for dev in UI_DEVICE_IDS:
        meta = _DEVICE_META[dev]
        if dev == "dml":
            available = have_dml
            reason = "" if have_dml else _DML_UNAVAILABLE_REASON
            description = meta["description"]
        elif dev == "hybrid":
            # hybrid 始终可选：DML 可用 → GPU 批量 + CPU worker；不可用 → 自动回退 CPU worker
            available = True
            reason = "" if have_dml else _DML_UNAVAILABLE_REASON
            description = meta["description"]
            if not have_dml:
                description = f"{meta['description']}（当前无 DML → 自动回退 CPU）"
        else:
            available = True
            reason = ""
            description = meta["description"]
        options.append(
            {
                "id": dev,
                "label": meta["label"],
                "description": description,
                "available": bool(available),
                "reason": reason,
            }
        )
    return options


class OcrSettingsError(ValueError):
    """422：`OCR_SETTINGS_INVALID`（格式/范围错）或 `OCR_DEVICE_UNAVAILABLE`（设备不可用）。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _coerce_hybrid_ratio(value: Any) -> float:
    """宽松：合法 ratio（2–10，0.5 步长，有限数）→ float；否则默认 3.5。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return HYBRID_RATIO_DEFAULT
    v = float(value)
    if not math.isfinite(v) or not (HYBRID_RATIO_MIN <= v <= HYBRID_RATIO_MAX):
        return HYBRID_RATIO_DEFAULT
    if abs(v * 2.0 - round(v * 2.0)) > 1e-9:
        return HYBRID_RATIO_DEFAULT
    return round(v, 1)


def _clamp_settings(raw: Any) -> dict[str, Any]:
    """宽松解析落盘值（字段非法 → 回退默认/夹回范围；不抛异常）。"""
    out = dict(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return out
    cores = cpu_count()
    device = raw.get("device")
    if isinstance(device, str):
        dev = device.strip().lower()
        if dev == "auto":
            dev = "hybrid"  # 旧 auto 兼容映射
        if dev in DEVICE_IDS:
            out["device"] = dev
    out["hybrid_ratio"] = _coerce_hybrid_ratio(raw.get("hybrid_ratio", HYBRID_RATIO_DEFAULT))
    threads = raw.get("cpu_threads")
    if threads is None:
        out["cpu_threads"] = None
    elif isinstance(threads, int) and not isinstance(threads, bool) and 1 <= threads <= cores:
        out["cpu_threads"] = threads
    filter_ruby = raw.get("filter_ruby")
    if isinstance(filter_ruby, bool):
        out["filter_ruby"] = filter_ruby
    workers = raw.get("parallel_workers")
    if workers is None:
        out["parallel_workers"] = None
    elif isinstance(workers, int) and not isinstance(workers, bool) and 1 <= workers <= cores:
        out["parallel_workers"] = workers
    # task-280：P 核保留数（null/非法/越界 → 夹回 0..P 核数）+ E 核开关（严格布尔，非法 → false）
    topo = cpu_topology()
    p_n = len(topo.get("p_physical_cpus") or []) if topo else 0
    e_n = len(topo.get("e_physical_cpus") or []) if topo else 0
    reserved = raw.get("cpu_reserved_p_cores")
    if reserved is None or isinstance(reserved, bool) or not isinstance(reserved, int):
        out["cpu_reserved_p_cores"] = 0
    else:
        out["cpu_reserved_p_cores"] = normalize_reserved_p_cores(reserved, p_n, e_n)
    allow_e = raw.get("allow_e_cores")
    out["allow_e_cores"] = bool(allow_e) if isinstance(allow_e, bool) else False
    # task-280：ratio_source / npu_weight（宽松解析；非法 → default / 2.0）
    src = raw.get("ratio_source")
    out["ratio_source"] = src if src in RATIO_SOURCES else "default"
    nw = raw.get("npu_weight")
    if isinstance(nw, (int, float)) and not isinstance(nw, bool) and math.isfinite(float(nw)):
        out["npu_weight"] = round(max(NPU_WEIGHT_MIN, min(NPU_WEIGHT_MAX, float(nw))), 2)
    else:
        out["npu_weight"] = NPU_WEIGHT_EQUIV
    # task-73：npu_enabled（旧配置缺省 / 非布尔 → true，保持旧行为）
    npu_on = raw.get("npu_enabled")
    out["npu_enabled"] = npu_on if isinstance(npu_on, bool) else True
    return out


def _p_core_count(topology: dict[str, Any] | None) -> int:
    if not topology:
        return 0
    try:
        return len(topology.get("p_physical_cpus") or [])
    except Exception:  # noqa: BLE001
        return 0


def _e_core_count(topology: dict[str, Any] | None) -> int:
    if not topology:
        return 0
    try:
        return len(topology.get("e_physical_cpus") or [])
    except Exception:  # noqa: BLE001
        return 0


def validate_update(
    payload: Any,
    current: dict[str, Any],
    *,
    providers: list[str] | None = None,
    cpu_count: int | None = None,
    p_cores: int | None = None,
    topology: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """校验 PUT 的部分字段并返回合并后的完整设置（不写盘）。错误 → OcrSettingsError。"""
    if not isinstance(payload, dict):
        raise OcrSettingsError("OCR_SETTINGS_INVALID", "设置必须是 JSON 对象")
    plist = list(providers) if providers is not None else available_providers()
    cores = int(cpu_count) if cpu_count is not None else int(os.cpu_count() or 1)
    cores = max(1, cores)
    _topo_v = topology if topology is not None else cpu_topology()
    p_total = int(p_cores) if p_cores is not None else _p_core_count(_topo_v)
    e_total = _e_core_count(_topo_v)
    n_total = (p_total + e_total) if (p_total or e_total) else max(1, int(cores))
    if p_cores is not None:
        # 调用方显式给 p_cores（单测）且无 topology：N=P（无 E 核）
        n_total = int(p_cores)
    cur_dev = current.get("device")
    if cur_dev == "auto":
        cur_dev = "hybrid"
    cur_reserved = current.get("cpu_reserved_p_cores")
    cur_reserved_norm = (
        normalize_reserved_p_cores(cur_reserved, p_total, e_total)
        if isinstance(cur_reserved, int) and not isinstance(cur_reserved, bool)
        else 0
    )
    new = {
        "device": cur_dev if cur_dev in DEVICE_IDS else "hybrid",
        "hybrid_ratio": _coerce_hybrid_ratio(current.get("hybrid_ratio", HYBRID_RATIO_DEFAULT)),
        "cpu_threads": current.get("cpu_threads"),
        "filter_ruby": current.get("filter_ruby")
        if isinstance(current.get("filter_ruby"), bool)
        else True,
        "parallel_workers": current.get("parallel_workers")
        if isinstance(current.get("parallel_workers"), int)
        and not isinstance(current.get("parallel_workers"), bool)
        and 1 <= int(current.get("parallel_workers")) <= cores
        else None,
        "cpu_reserved_p_cores": cur_reserved_norm,
        "allow_e_cores": bool(current.get("allow_e_cores")) if isinstance(current.get("allow_e_cores"), bool) else False,
        "ratio_source": current.get("ratio_source") if current.get("ratio_source") in RATIO_SOURCES else "default",
        "npu_weight": (
            round(max(NPU_WEIGHT_MIN, min(NPU_WEIGHT_MAX, float(current.get("npu_weight")))), 2)
            if isinstance(current.get("npu_weight"), (int, float)) and not isinstance(current.get("npu_weight"), bool)
            and math.isfinite(float(current.get("npu_weight")))
            else NPU_WEIGHT_EQUIV
        ),
        # task-73：NPU 开关（旧配置/非法 → true，保持旧行为）
        "npu_enabled": current.get("npu_enabled") if isinstance(current.get("npu_enabled"), bool) else True,
    }
    if "device" in payload:
        dev = payload["device"]
        if not isinstance(dev, str) or dev.strip().lower() not in DEVICE_IDS:
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"device 必须是 {' / '.join(DEVICE_IDS)} 之一，收到 {dev!r}",
            )
        dev = dev.strip().lower()
        if dev == "auto":
            dev = "hybrid"  # task-240：旧 auto 兼容映射为 hybrid
        if dev == "dml" and not dml_available(plist):
            raise OcrSettingsError("OCR_DEVICE_UNAVAILABLE", f"设备 dml 当前不可用：{_DML_UNAVAILABLE_REASON}")
        new["device"] = dev
    if "hybrid_ratio" in payload:
        ratio = payload["hybrid_ratio"]
        if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"hybrid_ratio 必须是 {HYBRID_RATIO_MIN:g}~{HYBRID_RATIO_MAX:g} 的数字（步长 {HYBRID_RATIO_STEP:g}），收到 {ratio!r}",
            )
        value = float(ratio)
        if (
            not math.isfinite(value)
            or not (HYBRID_RATIO_MIN <= value <= HYBRID_RATIO_MAX)
            or abs(value * 2.0 - round(value * 2.0)) > 1e-9
        ):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"hybrid_ratio 必须在 {HYBRID_RATIO_MIN:g}~{HYBRID_RATIO_MAX:g} 之间且为 {HYBRID_RATIO_STEP:g} 的倍数，收到 {ratio!r}",
            )
        new["hybrid_ratio"] = round(value, 1)
    if "cpu_threads" in payload:
        threads = payload["cpu_threads"]
        if threads is None:
            new["cpu_threads"] = None
        elif isinstance(threads, bool) or not isinstance(threads, int):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"cpu_threads 必须是 null 或 1~{cores} 的整数，收到 {threads!r}",
            )
        elif not (1 <= threads <= cores):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"cpu_threads 必须在 1~{cores} 之间，收到 {threads}",
            )
        else:
            new["cpu_threads"] = threads
    if "filter_ruby" in payload:
        value = payload["filter_ruby"]
        if not isinstance(value, bool):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"filter_ruby 必须是 true/false，收到 {value!r}",
            )
        new["filter_ruby"] = value
    if "parallel_workers" in payload:
        workers = payload["parallel_workers"]
        if workers is None:
            new["parallel_workers"] = None
        elif isinstance(workers, bool) or not isinstance(workers, int):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"parallel_workers 必须是 null 或 1~{cores} 的整数，收到 {workers!r}",
            )
        elif not (1 <= workers <= cores):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"parallel_workers 必须在 1~{cores} 之间，收到 {workers}",
            )
        else:
            new["parallel_workers"] = workers
    if "cpu_reserved_p_cores" in payload:
        reserved = payload["cpu_reserved_p_cores"]
        if reserved is None:
            new["cpu_reserved_p_cores"] = 0
        elif isinstance(reserved, bool) or not isinstance(reserved, int):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"cpu_reserved_p_cores 必须是 null 或 0~{n_total} 的整数（保留的核心数：先 P 核后 E 核），收到 {reserved!r}",
            )
        elif not (0 <= reserved <= n_total):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"cpu_reserved_p_cores 必须在 0~{n_total} 之间（全部核心数 {n_total} = P {p_total} + E {e_total}），收到 {reserved}",
            )
        else:
            new["cpu_reserved_p_cores"] = int(reserved)
    if "allow_e_cores" in payload:
        value = payload["allow_e_cores"]
        if not isinstance(value, bool):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"allow_e_cores 必须是 true/false，收到 {value!r}",
            )
        new["allow_e_cores"] = value
    if new["device"] == "cpu" and new["cpu_reserved_p_cores"] >= n_total:
        raise OcrSettingsError(
            "OCR_SETTINGS_INVALID",
            f"CPU 模式至少需要保留 1 个可用核心：保留数 {new['cpu_reserved_p_cores']} / 全部核心 {n_total}（可改「混合」或「单 GPU」以跳过 CPU）",
        )
    if "npu_weight" in payload:
        nw = payload["npu_weight"]
        if isinstance(nw, bool) or not isinstance(nw, (int, float)) or not math.isfinite(float(nw)):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"npu_weight 必须是 {NPU_WEIGHT_MIN}~{NPU_WEIGHT_MAX} 的数（NPU 等效权重），收到 {nw!r}",
            )
        if not (NPU_WEIGHT_MIN <= float(nw) <= NPU_WEIGHT_MAX):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"npu_weight 必须在 {NPU_WEIGHT_MIN}~{NPU_WEIGHT_MAX} 之间，收到 {nw}",
            )
        new["npu_weight"] = round(float(nw), 2)
    if "npu_enabled" in payload:
        npu_on = payload["npu_enabled"]
        if not isinstance(npu_on, bool):
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"npu_enabled 必须是 true/false，收到 {npu_on!r}",
            )
        new["npu_enabled"] = npu_on
    # ratio_source：用户显式设置 hybrid_ratio → 'user'；显式传 ratio_source（如 'tested' 结果应用）→ 采用
    if "ratio_source" in payload:
        src = payload["ratio_source"]
        if src not in RATIO_SOURCES:
            raise OcrSettingsError(
                "OCR_SETTINGS_INVALID",
                f"ratio_source 必须是 {' / '.join(RATIO_SOURCES)} 之一，收到 {src!r}",
            )
        new["ratio_source"] = src
    elif "hybrid_ratio" in payload and payload.get("hybrid_ratio") != current.get("hybrid_ratio"):
        new["ratio_source"] = "user"
    return new


class OcrSettingsStore:
    """`ocr_settings.json` 线程安全存储（懒加载；缺失 → 默认；坏文件 → 备份 `.corrupt` 回退默认）。"""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / OCR_SETTINGS_FILE
        self._lock = threading.RLock()
        self._loaded = False
        self._settings: dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.recovered_from_corrupt: str | None = None
        self.recovered_backup_path: Path | None = None

    def ensure_loaded(self) -> None:
        with self._lock:
            if self._loaded:
                return
            if self.path.is_file():
                try:
                    document = json.loads(self.path.read_text(encoding="utf-8"))
                    if not isinstance(document, dict):
                        raise ValueError("顶层不是 JSON 对象")
                    self._settings = _clamp_settings(document)
                except Exception as exc:  # noqa: BLE001 - 坏文件回退默认，不崩
                    self._recover_corrupt(f"{type(exc).__name__}: {exc}")
            else:
                self._settings = dict(DEFAULT_SETTINGS)
            self._loaded = True

    def _recover_corrupt(self, reason: str) -> None:
        self.recovered_from_corrupt = str(reason)[:300]
        try:
            backup = self.path.with_name(self.path.name + ".corrupt")
            backup.write_bytes(self.path.read_bytes())
            self.recovered_backup_path = backup
        except OSError:  # pragma: no cover
            self.recovered_backup_path = None
        self._settings = dict(DEFAULT_SETTINGS)
        try:
            self._save()
        except OSError:  # pragma: no cover
            pass

    def _save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {"version": OCR_SETTINGS_VERSION, **self._settings}
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            return dict(self._settings)

    def set(self, settings: dict[str, Any]) -> dict[str, Any]:
        """写入已校验的完整设置（device / hybrid_ratio / cpu_threads / parallel_workers /
        cpu_reserved_p_cores / allow_e_cores / npu_enabled / filter_ruby）。"""
        with self._lock:
            self.ensure_loaded()
            dev = settings.get("device", "hybrid")
            if dev == "auto":
                dev = "hybrid"
            self._settings = {
                "device": dev if dev in DEVICE_IDS else "hybrid",
                "hybrid_ratio": _coerce_hybrid_ratio(settings.get("hybrid_ratio", HYBRID_RATIO_DEFAULT)),
                "cpu_threads": settings.get("cpu_threads"),
                "parallel_workers": settings.get("parallel_workers"),
                "cpu_reserved_p_cores": normalize_reserved_p_cores(
                    settings.get("cpu_reserved_p_cores", 0),
                    _p_core_count(cpu_topology()),
                ),
                "allow_e_cores": bool(settings.get("allow_e_cores", False))
                if isinstance(settings.get("allow_e_cores"), (bool, int))
                else False,
                "ratio_source": settings.get("ratio_source")
                if settings.get("ratio_source") in RATIO_SOURCES
                else "default",
                "npu_weight": (
                    round(max(NPU_WEIGHT_MIN, min(NPU_WEIGHT_MAX, float(settings.get("npu_weight")))), 2)
                    if isinstance(settings.get("npu_weight"), (int, float))
                    and not isinstance(settings.get("npu_weight"), bool)
                    and math.isfinite(float(settings.get("npu_weight")))
                    else NPU_WEIGHT_EQUIV
                ),
                # task-73：NPU 开关；未给/非法 → true（旧行为）
                "npu_enabled": settings.get("npu_enabled") if isinstance(settings.get("npu_enabled"), bool) else True,
                "filter_ruby": bool(settings.get("filter_ruby", True)),
            }
            self._save()
            return dict(self._settings)
