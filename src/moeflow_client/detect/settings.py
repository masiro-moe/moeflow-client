"""框选设置（task-135）：设备 / CPU 线程数 / 并发路数。

存储：`data_dir/detect_settings.json`（原子写 `.tmp`+`os.replace`；线程锁；坏文件备份 `.corrupt` 后回退默认）。

```jsonc
{"version": 3, "device": "auto"|"cpu"|"dml", "cpu_threads": null|int, "concurrency": 1..4,
 "score_threshold": 0.05..0.95}
```
* 默认（task-240）：`device="auto"`（**框选默认 GPU：dml→cpu 第一个可用；不可用自动回退 CPU**），
  `cpu_threads=null`（= 自动：**`os.cpu_count()` 全部逻辑核**，不再 cpu_count−1）, `concurrency=1`,
  `score_threshold=0.5`（task-229：对齐 Neko 客户端默认；旧 0.3 是 bench「尽量不漏」口径）。
* `score_threshold`：低置信度框丢弃阈值，**0.05–0.95**，默认 **0.5**；旧 settings 没有该字段 → 0.5；
  env `MOEFLOW_DETECT_THRESHOLD`（合法 0.05–0.95）优先覆盖（engine 读取）；PUT 部分字段，非法 → 422
  `DETECT_SETTINGS_INVALID`。
* **round9（2026-12-28）：框选设置移除 NPU 选项**（用户要求删除 task-290 错误恢复的 NPU 选项）：
  - `DEVICE_IDS = auto/cpu/dml` → `device_options()` 不再返回 npu；PUT `device="npu"` → 422
    `DETECT_SETTINGS_INVALID`；
  - `auto` 只按 `dml→cpu` 选择，**绝不选 NPU**；
  - 旧保存 `device="npu"`（task-290 时代的 v3 文件；以及 cuda/未知设备）读入时安全回落 `auto`
    并写回清理，不报错、不崩、不以 NPU 生效；
  - NPU 的 EP / provider-options / 链 helper 保留为**休眠内部能力**（仅供显式内部直调与历史测试），
    正常设置路径（设备选项 / auto / 旧设置 / PUT）不可达；OCR 的 NPU 是独立设置，不受影响。
* **迁移到 v3（task-240）**：v2 的默认 `device="cpu"` 是旧默认（v1→v2 时曾把旧 auto 归为 cpu）→
  读到 `version < 3` 且 `device == "cpu"` 的文件按 `auto` 处理并写回 version 3；其它设备偏好
  （dml/auto）原样保留。v3 里再明确选 `cpu` 即保持 `cpu`。
  （v1 的 `auto` → v2 `cpu` → v3 `auto`；v1 `cpu` → v3 `auto`；v1/v2 的 dml 保留。）
* **task-246：删除 CUDA 选项**（`DEVICE_IDS` 不再含 `cuda`）；旧设置里的 `device="cuda"` 读入时回落 `auto`。
* `device` 可用性由 `onnxruntime.get_available_providers()` 动态推导（不假设固定 EP）：
  - `auto`（可用，**默认**）：自动选 dml→cpu 中第一个可用（**不会选 NPU**）；
  - `cpu`（可用）：`CPUExecutionProvider`；
  - `dml`：需 `DmlExecutionProvider`；
  - 休眠内部：`npu` 需 `QNNExecutionProvider` 或 `OpenVINOExecutionProvider`（正常设置路径不可达）。
  - **不做 Vulkan**：ONNX Runtime 无官方 Vulkan EP；Windows 显卡（NVIDIA/AMD/Intel）走 DirectML。
  - 不可用设备 `available=false` + `reason` 说明需装什么；PUT 选不可用设备 → 422 `DETECT_DEVICE_UNAVAILABLE`。
* `cpu_threads`：null 或 1..cpu_count；null = 自动 = **`os.cpu_count()` 全部逻辑核**；
  `concurrency`：1..4（= **同时检测的页数**，任务内并行）。
  ONNX 单路已可吃满所设线程；多路时建议调低线程数（如 24 线程 → 6 线程 × 4 路）。
  （task-233 复核：CPU 会话关闭 intra-op 自旋后，兜底默认线程数仍取全逻辑核；24 线程实测最优/持平，
  未改成 16。`describe()/health` 的 `cpu_allow_spinning=false` 标明该会话已关自旋。）
* 加载坏 JSON/结构 → 备份 `.corrupt` 后回退默认并重写；字段值非法（如旧机器留下的 cuda / npu / 未知设备）→ 不崩：
  `device` 回落默认 `auto`（`effective_device` 按可用 EP / 回退 cpu）；cpu_threads/concurrency 越界则夹回默认。
"""

from __future__ import annotations

import json
import math
import os
import threading
from pathlib import Path
from typing import Any

DETECT_SETTINGS_FILE = "detect_settings.json"
DETECT_SETTINGS_VERSION = 3
#: 框选设置可选设备（round9：移除 NPU；task-246：移除 CUDA）——设备选项 / PUT / auto 只认这三个
DEVICE_IDS = ("auto", "cpu", "dml")
#: 已从框选设置退役的设备（round9: npu；task-246: cuda）：旧设置/旧响应出现时归一化为 auto（不报错、不生效）
RETIRED_DEVICE_IDS = ("npu", "cuda")
#: 默认设备（task-240）：auto = dml→cpu 第一个可用（GPU 优先，不可用自动回退 CPU；round9 不再含 NPU）
DEFAULT_DEVICE = "auto"
#: auto 的候选顺序（round9：只选 DirectML；不可用 → CPU；**不再选 NPU**）
AUTO_DEVICE_ORDER = ("dml",)
#: 框选分数阈值（task-229）：默认 0.5（对齐 Neko 客户端默认；旧 0.3 是 bench「尽量不漏」口径）；0.05–0.95 可配
DEFAULT_SCORE_THRESHOLD = 0.5
MIN_SCORE_THRESHOLD = 0.05
MAX_SCORE_THRESHOLD = 0.95
DEFAULT_SETTINGS: dict[str, Any] = {
    "device": DEFAULT_DEVICE,
    "cpu_threads": None,
    "concurrency": 1,
    "score_threshold": DEFAULT_SCORE_THRESHOLD,
}
MAX_CONCURRENCY = 4

#: device → 需要的 ONNX Runtime ExecutionProvider（npu 为任一；npu 项是休眠内部能力，正常设置路径不可达）
_DEVICE_EP: dict[str, tuple[str, ...]] = {
    "cpu": ("CPUExecutionProvider",),
    "dml": ("DmlExecutionProvider",),
    "npu": ("QNNExecutionProvider", "OpenVINOExecutionProvider"),
}

_DEVICE_META: dict[str, dict[str, str]] = {
    "auto": {
        "label": "自动选择（默认，GPU 优先）",
        "description": "默认设备：自动选 DirectML → CPU 中第一个可用；GPU 不可用时自动回退 CPU",
    },
    "cpu": {
        "label": "CPU（CPU 兜底）",
        "description": "使用 CPU 推理（onnxruntime CPUExecutionProvider）；线程自动 = 本机全部逻辑核",
    },
    "dml": {
        "label": "Windows GPU（DirectML）",
        "description": "Windows 核显/独显 → DmlExecutionProvider（需 onnxruntime-directml）",
    },
    # 休眠内部能力：round9 起不在 DEVICE_IDS，device_options() 不会返回 NPU
    "npu": {
        "label": "NPU（QNN / OpenVINO）",
        "description": "高通 QNN / Intel OpenVINO NPU → QNNExecutionProvider 或 OpenVINOExecutionProvider",
    },
}

_DEVICE_UNAVAILABLE_REASON: dict[str, str] = {
    "dml": "未检测到 DmlExecutionProvider（需安装 onnxruntime-directml；DirectML 支持 Windows 上的 DirectX 显卡）",
    "npu": "未检测到 QNNExecutionProvider / OpenVINOExecutionProvider（需 onnxruntime-qnn 或 onnxruntime-openvino 及对应 NPU 驱动）",
}


def available_providers() -> list[str]:
    """当前 onnxruntime 可用的 ExecutionProvider 列表（无 onnxruntime → []）。"""
    try:
        import onnxruntime as ort  # 可选依赖

        return [str(p) for p in ort.get_available_providers()]
    except Exception:  # noqa: BLE001 - 打包缺 onnxruntime 也能启动
        return []


def effective_device_for(device: str, providers: list[str] | None = None) -> str:
    """请求设备 → 实际生效设备（auto 只走 dml→cpu；不可用 → cpu）。

    round9：auto **不再考虑 NPU**；显式 ``device="npu"`` 仅保留给休眠内部直调，正常设置路径不会传入。
    """
    have = set(providers if providers is not None else available_providers())
    if device == "auto":
        for dev in AUTO_DEVICE_ORDER:
            if any(ep in have for ep in _DEVICE_EP[dev]):
                return dev
        return "cpu"
    if device in _DEVICE_EP and any(ep in have for ep in _DEVICE_EP[device]):
        return device
    return "cpu"


def effective_device_from_session_providers(providers: list[str] | None) -> str:
    """由实际 session.get_providers() 反推生效设备（DML→dml / QNN·OpenVINO→npu / 否则 cpu）。"""
    have = set(providers or [])
    if "DmlExecutionProvider" in have:
        return "dml"
    if have & {"QNNExecutionProvider", "OpenVINOExecutionProvider"}:
        return "npu"
    return "cpu"


def _npu_provider_options(ep: str) -> dict[str, Any]:
    """task-290（275HX NPU 经验）：NPU EP provider options。

    * OpenVINO：显式 device_type=NPU（不写会落到 OpenVINO 的 CPU/GPU；文档 device_type ∈ CPU|NPU|GPU|…；
      precision 可选 FP16/ACCURACY，默认不传由 OpenVINO 决定；``enable_opencl_throttling`` 是旧 GPU 节流，NPU 不用）。
    * QNN：backend_path=qnn（Snapdragon X 的 HTP/NPU 后端）。
    """
    if ep == "OpenVINOExecutionProvider":
        opts: dict[str, Any] = {"device_type": "NPU"}
        prec = (os.environ.get("MOEFLOW_NPU_PRECISION") or "").strip().upper()
        if prec in {"FP16", "ACCURACY"}:
            opts["precision"] = prec
        return opts
    return {"backend_path": "qnn"}


def _npu_chain(have: set[str]) -> list[Any]:
    """NPU providers 链：可选 EP（MOEFLOW_NPU_EP=openvino|qnn）→ 带 NPU 选项的元组 + CPU 兜底；无 EP → 仅 CPU。"""
    forced = (os.environ.get("MOEFLOW_NPU_EP") or "").strip().lower()
    order = ["OpenVINOExecutionProvider", "QNNExecutionProvider"]
    if forced == "qnn":
        order = ["QNNExecutionProvider", "OpenVINOExecutionProvider"]
    elif forced in {"openvino", "ov"}:
        order = ["OpenVINOExecutionProvider", "QNNExecutionProvider"]
    eps = [ep for ep in order if ep in have]
    if not eps:
        return ["CPUExecutionProvider"]
    ep = eps[0]
    return [(ep, _npu_provider_options(ep)), "CPUExecutionProvider"]


def provider_chain_for(device: str, providers: list[str] | None = None) -> list[Any]:
    """按（请求）设备生成 ORT providers 链；不可用/auto 时按可用性回退，始终以 CPU 兜底。

    task-290（kit NPU vendored 补丁合入）：device == "npu" 时返回带 provider options 的元组
    ``[(EP, {"device_type": "NPU"}), "CPUExecutionProvider"]``（QNN → backend_path=qnn）。
    round9：auto 链只按 ``AUTO_DEVICE_ORDER``（dml→cpu）生成，**不会走到 NPU**；显式 npu 分支仅休眠保留。
    """
    have = set(providers if providers is not None else available_providers())

    def _chain(dev: str) -> list[Any]:
        eps = [ep for ep in _DEVICE_EP.get(dev, ()) if ep in have]
        if dev == "npu" and device == "npu":
            return _npu_chain(have)
        if eps:
            return eps + ["CPUExecutionProvider"]
        return ["CPUExecutionProvider"]

    # task-290（275HX 经验）：只有显式 device == "npu" 才带 provider options（device_type=NPU / backend_path=qnn）。
    # round9：auto 只按 AUTO_DEVICE_ORDER 选 DirectML → CPU，绝不进入 NPU 链。

    if device == "cpu":
        return ["CPUExecutionProvider"]
    if device == "auto":
        for dev in AUTO_DEVICE_ORDER:
            if any(ep in have for ep in _DEVICE_EP[dev]):
                return _chain(dev)
        return ["CPUExecutionProvider"]
    if device in _DEVICE_EP and effective_device_for(device, providers if providers is not None else list(have)) == device:
        return _chain(device)
    return ["CPUExecutionProvider"]


def device_options(providers: list[str] | None = None) -> list[dict[str, Any]]:
    """`GET /detect/settings.device_options`：动态由可用 providers 推（含 available/reason）。"""
    plist = list(providers) if providers is not None else available_providers()
    have = set(plist)
    auto_target = effective_device_for("auto", plist)
    options: list[dict[str, Any]] = []
    for dev in DEVICE_IDS:
        meta = _DEVICE_META[dev]
        if dev == "auto":
            available = True
            reason = ""
            description = f"{meta['description']}（当前：{auto_target}）"
        elif dev == "cpu":
            available = True
            reason = ""
            description = meta["description"]
        else:
            available = any(ep in have for ep in _DEVICE_EP[dev])
            reason = "" if available else _DEVICE_UNAVAILABLE_REASON[dev]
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


def default_effective_device(providers: list[str] | None = None) -> str:
    """默认设备（task-240 起 = `DEFAULT_DEVICE` = auto）实际生效值。"""
    return effective_device_for(DEFAULT_DEVICE, providers)


class DetectSettingsError(ValueError):
    """422：`DETECT_DEVICE_UNAVAILABLE`（设备不可用）或 `DETECT_SETTINGS_INVALID`（格式/范围错）。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _clamp_settings(raw: Any) -> dict[str, Any]:
    """宽松解析落盘值（字段非法 → 回退默认/夹回范围；不抛异常）。"""
    out = dict(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return out
    cpu_count = int(os.cpu_count() or 1)
    device = raw.get("device")
    if isinstance(device, str) and device.strip().lower() in DEVICE_IDS:
        out["device"] = device.strip().lower()
    threads = raw.get("cpu_threads")
    if threads is None:
        out["cpu_threads"] = None
    elif isinstance(threads, int) and not isinstance(threads, bool) and 1 <= threads <= cpu_count:
        out["cpu_threads"] = threads
    conc = raw.get("concurrency")
    if isinstance(conc, int) and not isinstance(conc, bool) and 1 <= conc <= MAX_CONCURRENCY:
        out["concurrency"] = conc
    threshold = raw.get("score_threshold")
    if isinstance(threshold, (int, float)) and not isinstance(threshold, bool):
        number = float(threshold)
        if math.isfinite(number) and MIN_SCORE_THRESHOLD <= number <= MAX_SCORE_THRESHOLD:
            out["score_threshold"] = round(number, 4)
    return out


def _settings_version(document: Any) -> int:
    """文档 version（缺失/非法按最老的 1 处理）。"""
    if not isinstance(document, dict):
        return 1
    try:
        return int(document.get("version") or 1)
    except (TypeError, ValueError):
        return 1


def migrate_settings_document(raw: Any) -> tuple[dict[str, Any], bool]:
    """读取落盘文档 → `(settings, 是否需要写回)`。

    v<3 → v3（task-240）：v2 的默认 `device="cpu"` 是旧默认 → 按 `auto` 处理；其它显式设备偏好
    （dml/auto）保持；旧 `cuda`（task-246 已移除该选项）读入后回落默认 `auto`。
    round9：旧 `npu`（task-290 曾恢复、现已移除）也回落 `auto`；v3 文件里残留的 npu/cuda/未知设备
    同样归一化为 `auto` 并写回清理（不会以 NPU 生效）。
    任何 v<3 文档读到时都升到 v3 写回（之后用户在 v3 明确选 cpu 即保持 cpu）。
    """
    settings = _clamp_settings(raw)
    if not isinstance(raw, dict):
        return settings, False
    legacy = _settings_version(raw) < DETECT_SETTINGS_VERSION
    if legacy:
        if settings["device"] == "cpu":
            settings["device"] = "auto"
        return settings, True
    raw_device = raw.get("device")
    normalized_raw_device = raw_device.strip().lower() if isinstance(raw_device, str) else raw_device
    retired_device = normalized_raw_device not in (None, "") and normalized_raw_device not in DEVICE_IDS
    if retired_device:
        # round9：v3 文件里遗留的 npu（task-290）/ cuda / 未知设备 → auto，并写回清理。
        settings["device"] = "auto"
        return settings, True
    return settings, False


def validate_update(
    payload: Any,
    current: dict[str, Any],
    *,
    providers: list[str] | None = None,
    cpu_count: int | None = None,
) -> dict[str, Any]:
    """校验 PUT 的部分字段并返回合并后的完整设置（不写盘）。错误 → DetectSettingsError。"""
    if not isinstance(payload, dict):
        raise DetectSettingsError("DETECT_SETTINGS_INVALID", "设置必须是 JSON 对象")
    plist = list(providers) if providers is not None else available_providers()
    cores = int(cpu_count) if cpu_count is not None else int(os.cpu_count() or 1)
    new = dict(current)
    if "device" in payload:
        dev = payload["device"]
        if not isinstance(dev, str) or dev.strip().lower() not in DEVICE_IDS:
            raise DetectSettingsError(
                "DETECT_SETTINGS_INVALID",
                f"device 必须是 {' / '.join(DEVICE_IDS)} 之一，收到 {dev!r}",
            )
        dev = dev.strip().lower()
        opt = next(o for o in device_options(plist) if o["id"] == dev)
        if not opt["available"]:
            raise DetectSettingsError(
                "DETECT_DEVICE_UNAVAILABLE",
                f"设备 {dev} 当前不可用：{opt['reason']}",
            )
        new["device"] = dev
    if "cpu_threads" in payload:
        threads = payload["cpu_threads"]
        if threads is None:
            new["cpu_threads"] = None
        elif isinstance(threads, bool) or not isinstance(threads, int):
            raise DetectSettingsError(
                "DETECT_SETTINGS_INVALID",
                f"cpu_threads 必须是 null 或 1~{cores} 的整数，收到 {threads!r}",
            )
        elif not (1 <= threads <= cores):
            raise DetectSettingsError(
                "DETECT_SETTINGS_INVALID",
                f"cpu_threads 必须在 1~{cores} 之间，收到 {threads}",
            )
        else:
            new["cpu_threads"] = threads
    if "concurrency" in payload:
        conc = payload["concurrency"]
        if isinstance(conc, bool) or not isinstance(conc, int) or not (1 <= conc <= MAX_CONCURRENCY):
            raise DetectSettingsError(
                "DETECT_SETTINGS_INVALID",
                f"concurrency 必须是 1~{MAX_CONCURRENCY} 的整数，收到 {conc!r}",
            )
        new["concurrency"] = conc
    if "score_threshold" in payload:
        threshold = payload["score_threshold"]
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise DetectSettingsError(
                "DETECT_SETTINGS_INVALID",
                f"score_threshold 必须是 {MIN_SCORE_THRESHOLD}~{MAX_SCORE_THRESHOLD} 的数字，收到 {threshold!r}",
            )
        value = float(threshold)
        if not math.isfinite(value) or not (MIN_SCORE_THRESHOLD <= value <= MAX_SCORE_THRESHOLD):
            raise DetectSettingsError(
                "DETECT_SETTINGS_INVALID",
                f"score_threshold 必须在 {MIN_SCORE_THRESHOLD}~{MAX_SCORE_THRESHOLD} 之间，收到 {threshold!r}",
            )
        new["score_threshold"] = round(value, 4)
    return new


class DetectSettingsStore:
    """`detect_settings.json` 线程安全存储（懒加载；缺失 → 默认；坏文件 → 备份 `.corrupt` 回退默认）。"""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / DETECT_SETTINGS_FILE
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
                        raise TypeError("顶层不是 JSON 对象")
                except Exception as exc:  # noqa: BLE001 - 坏文件回退默认，不崩
                    self._recover_corrupt(f"{type(exc).__name__}: {exc}")
                else:
                    settings, upgraded = migrate_settings_document(document)
                    self._settings = settings
                    if upgraded:  # v1 → v2：写回新 version（best-effort；写失败不影响本次读取）
                        try:
                            self._save()
                        except OSError:  # pragma: no cover
                            pass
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
        payload = {"version": DETECT_SETTINGS_VERSION, **self._settings}
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            return dict(self._settings)

    def set(self, settings: dict[str, Any]) -> dict[str, Any]:
        """写入已校验的完整设置（device/cpu_threads/concurrency）。"""
        with self._lock:
            self.ensure_loaded()
            raw_device = settings.get("device", DEFAULT_DEVICE)
            device = raw_device.strip().lower() if isinstance(raw_device, str) else DEFAULT_DEVICE
            if device not in DEVICE_IDS:  # round9：store 兜底，npu/cuda/未知设备不落盘
                device = DEFAULT_DEVICE
            self._settings = {
                "device": device,
                "cpu_threads": settings.get("cpu_threads"),
                "concurrency": int(settings.get("concurrency", 1)),
                "score_threshold": float(settings.get("score_threshold", DEFAULT_SCORE_THRESHOLD)),
            }
            self._save()
            return dict(self._settings)
