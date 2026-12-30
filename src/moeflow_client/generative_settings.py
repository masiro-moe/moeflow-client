"""R31/R32：生成式修图（LaMa-Manga）算力设置 —— 设备 / CPU 线程数。

用户反馈：「没有生成式修图模型使用算力的选项 应该在 设置页面 框选和ocr下方 本地限制
上方增加相关设置页面」。本模块是该设置页的后端：持久化、校验、可用设备/生效设备推导。

存储：`data_dir/generative_settings.json`（原子写 `.tmp` + `os.replace`；线程锁；坏文件
备份 `.corrupt` 后回退默认）。

```jsonc
{"version": 1, "device": "auto" | "cpu" | "dml", "cpu_threads": null | int}
```

* 默认 `device="auto"`、`cpu_threads=null`（自动）。
* **DirectML 结论（R32，2026-12-30，Windows / GTX 1070 / onnxruntime-directml 1.24.4 /
  Python 3.11）**：R31 的 `UnicodeDecodeError` 是假象。真实错误是 DML 在执行 FFC 反变换的
  `MatMul` 时抛 `E_INVALIDARG`（0x80070057，中文“参数错误。”，GBK 字节 `\\xb2\\xce...`）；
  Python 绑定按 UTF-8 解码 C++ 错误消息失败，才变成 `UnicodeDecodeError`。
  根因：LaMa-Manga 的 FFT 实现把复数乘法展开为 `MatMul`，其中 144 个节点的 B 操作数是
  **5 维**（如 `[B, 192, H, W, 1]`）；ONNX `MatMul` 允许任意秩，DirectML EP 只支持 ≤4 维。
  与 fp16/图优化无关（失败节点输入均为 float32；fp32 的 5 维 MatMul 最小复现同样失败）。
  - 修复：附带 `lama-manga_fp16_dml.onnx` —— 只做图变换（把 5 维 B 的前导 batch 维合并成
    1 维做 3 维 MatMul，再还原输出形状），权重不改、数值不变（CPU 上与原模型逐位一致）。
    DML 可加载并运行；本机 512×512 单窗口约 0.42s（CPU 约 1.5s）。
  - `DML_LAMA_COMPATIBLE = True`（指运行时 + 兼容模型）；但 `dml` 可用还要求兼容模型文件
    存在（否则 `source="model_missing"`，`auto` 仍走 CPU）。显式保存 `dml` 但不可用/失败时
    回退 CPU；`MOEFLOW_LAMA_ALLOW_DML=1` 保留为兼容性试验解锁（失败仍自动回退）。
* `cpu_threads=null` = 自动：不设置 ORT `intra_op_num_threads`（由 ONNX Runtime 按物理核选择；
  本机 24 逻辑核实测 512×512 单窗口 ≈1.78s，优于强制 24 线程 ≈2.56s / 8 线程 ≈1.96s）；
  显式 `1..cpu_count` → `intra_op_num_threads`（同时用于 CPU 与 DML 回退 CPU 的会话）。
* `auto`：DML provider + 兼容模型可用时优先 DirectML、CPU 兜底；否则用 CPU。
* 生成任务仍由 `whiten_generative._GENERATION_LOCK` 全局串行（固定 1 路）；本设置不含并发数。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

GENERATIVE_SETTINGS_FILE = "generative_settings.json"
GENERATIVE_SETTINGS_VERSION = 1

#: 可选设备（顺序即 UI 顺序）。`auto` 默认；`dml` 仅在 DirectML 实测兼容/被显式允许时可用。
DEVICE_IDS = ("auto", "cpu", "dml")
DEFAULT_DEVICE = "auto"
DEFAULT_SETTINGS: dict[str, Any] = {"device": DEFAULT_DEVICE, "cpu_threads": None}

DML_PROVIDER = "DmlExecutionProvider"
CPU_PROVIDER = "CPUExecutionProvider"

#: 兼容模型文件名：LaMa-Manga fp16 的 DirectML 安全图变换版（见 whiten_generative / NOTICE）。
DML_COMPAT_MODEL_FILENAME = "lama-manga_fp16_dml.onnx"

#: R32 实测结论（详见模块 docstring）：DirectML + 兼容模型可运行 LaMa-Manga（5 维 MatMul 已展开）。
#: 若未来 ORT/驱动变化导致不可用，可改回 False；`MOEFLOW_LAMA_ALLOW_DML=1` 可临时解锁（失败回退 CPU）。
DML_LAMA_COMPATIBLE = True
#: 允许解锁 DML 的环境变量（truthy：1/true/yes/on）
ENV_ALLOW_DML = "MOEFLOW_LAMA_ALLOW_DML"

DML_UNAVAILABLE_REASON = (
    "未检测到 DmlExecutionProvider（需安装 onnxruntime-directml；当前 ONNX Runtime 仅支持 CPU）"
)
DML_INCOMPATIBLE_REASON = (
    "当前 ONNX Runtime 的 DirectML 与 LaMa-Manga 不兼容：实测无法加载/运行该模型，"
    "已自动使用 CPU（具体原因见 DirectML 实测说明）"
)
DML_EVIDENCE = (
    "R32 实测（onnxruntime-directml 1.24.4 / GTX 1070）：R31 的 UnicodeDecodeError 是 GBK "
    "错误消息被按 UTF-8 解码所致；真实错误为 FFC 反变换 5 维 MatMul 触发 DirectML "
    "E_INVALIDARG（0x80070057）。改用图变换兼容模型 lama-manga_fp16_dml.onnx 后 DML 可加载并"
    "推理：512×512 单窗口约 0.42s（CPU 约 1.5s），与原 CPU 输出最大绝对误差约 7e-6。"
)
#: 兼容旧名（R31 的常量/测试可能引用）；内容即 R32 实测证据。
DML_INCOMPATIBLE_EVIDENCE = DML_EVIDENCE
DML_MODEL_MISSING_REASON = (
    f"未找到 DirectML 兼容模型 {DML_COMPAT_MODEL_FILENAME}（需与原始 fp16 模型放在同一目录）；"
    "auto 将使用 CPU"
)


def cpu_count() -> int:
    """本机逻辑 CPU 数（至少 1）。"""
    return max(1, int(os.cpu_count() or 1))


def available_providers() -> list[str]:
    """当前 onnxruntime 可用的 ExecutionProvider 列表（无 onnxruntime → []）。"""
    try:
        import onnxruntime as ort  # 可选依赖，缺失也能启动

        return [str(p) for p in ort.get_available_providers()]
    except Exception:  # noqa: BLE001 - 打包缺 onnxruntime 也能启动
        return []


def env_allows_dml() -> bool:
    """`MOEFLOW_LAMA_ALLOW_DML=1`：兼容性试验解锁 DirectML（失败会自动回退 CPU）。"""
    return (os.environ.get(ENV_ALLOW_DML) or "").strip().lower() in {"1", "true", "yes", "on"}


def dml_status(
    providers: list[str] | None = None,
    *,
    runtime_failure: str | None = None,
    compatible: bool | None = None,
    env_allow: bool | None = None,
    model_available: bool = True,
    model_file: str | None = None,
) -> dict[str, Any]:
    """DirectML 可用性/兼容性摘要（供 API/UI 明确展示；纯函数，不加载模型）。

    `available` = provider 存在 且（实测兼容 或 env 解锁）且 兼容模型文件存在 且 本次进程内
    没有 DML 运行失败。`compatible` 只反映模型/运行时实测兼容性；env 解锁不会把它改成 True。
    兼容模型缺失时 `available=False`、`source="model_missing"`，`auto` 会安全使用 CPU。
    """
    plist = list(providers) if providers is not None else available_providers()
    provider_available = DML_PROVIDER in set(plist)
    compat = DML_LAMA_COMPATIBLE if compatible is None else bool(compatible)
    allow = env_allows_dml() if env_allow is None else bool(env_allow)
    model_ok = bool(model_available)
    model_name = model_file or DML_COMPAT_MODEL_FILENAME
    available = bool(provider_available and (compat or allow) and model_ok and not runtime_failure)
    if runtime_failure:
        reason = f"DirectML 运行失败，已回退 CPU：{runtime_failure}"
        source = "runtime_fallback"
    elif not provider_available:
        reason = DML_UNAVAILABLE_REASON
        source = "unavailable"
    elif not model_ok:
        reason = (
            f"未找到 DirectML 兼容模型 {model_name}（需与原始 fp16 模型放在同一目录）；"
            "auto 将使用 CPU"
        )
        source = "model_missing"
    elif not (compat or allow):
        reason = DML_INCOMPATIBLE_REASON
        source = "incompatible"
    elif allow and not compat:
        reason = ""
        source = "env"
    else:
        reason = ""
        source = "measured"
    return {
        "provider": DML_PROVIDER,
        "provider_available": bool(provider_available),
        "compatible": bool(compat),
        "model_available": model_ok,
        "model_file": model_name,
        # 实测值：本模块发布时确实做过 DirectML/LaMa 兼容性实测（见模块 docstring）
        "tested": True,
        "available": available,
        "reason": reason,
        "evidence": DML_EVIDENCE,
        "source": source,
    }


def resolve_threads(cpu_threads: int | None, cores: int | None = None) -> int | None:
    """`cpu_threads=null` → 自动（None：不设 ORT intra_op 线程数）；显式值夹到 1..cpu_count。"""
    if cpu_threads is None:
        return None
    total = max(1, int(cores if cores is not None else cpu_count()))
    try:
        value = int(cpu_threads)
    except (TypeError, ValueError):
        return None
    return max(1, min(value, total))


def effective_device_for(
    device: str,
    providers: list[str] | None = None,
    *,
    dml: dict[str, Any] | None = None,
) -> str:
    """请求设备 → 预期实际生效设备（auto：DML 可用则 dml，否则 cpu；不可用回退 cpu）。"""
    plist = list(providers) if providers is not None else available_providers()
    info = dml if isinstance(dml, dict) else dml_status(plist)
    dev = (device or "").strip().lower() if isinstance(device, str) else DEFAULT_DEVICE
    if dev == "cpu":
        return "cpu"
    if dev == "dml":
        return "dml" if info.get("available") else "cpu"
    return "dml" if info.get("available") else "cpu"


def provider_chain_for(
    device: str,
    providers: list[str] | None = None,
    *,
    dml: dict[str, Any] | None = None,
) -> list[str]:
    """按请求设备生成 ORT providers 链；DML 链后始终保留 CPU 兜底。"""
    plist = list(providers) if providers is not None else available_providers()
    info = dml if isinstance(dml, dict) else dml_status(plist)
    if effective_device_for(device, plist, dml=info) == "dml":
        return [DML_PROVIDER, CPU_PROVIDER]
    return [CPU_PROVIDER]


def _auto_device_usable(dml: dict[str, Any]) -> bool:
    return bool(dml.get("available"))


def resolve_plan(
    settings: dict[str, Any] | None,
    providers: list[str] | None = None,
    *,
    dml: dict[str, Any] | None = None,
    cpu_count_value: int | None = None,
) -> dict[str, Any]:
    """设置 + 运行时 → 完整算力计划（纯函数；供 API / session 构建 / 测试共用）。"""
    plist = list(providers) if providers is not None else available_providers()
    cores = max(1, int(cpu_count_value if cpu_count_value is not None else cpu_count()))
    info = dml if isinstance(dml, dict) else dml_status(plist)
    current = _clamp_settings(settings)
    device = current["device"]
    threads = resolve_threads(current["cpu_threads"], cores)
    fallback_reason: str | None = None
    if device == "cpu":
        effective = "cpu"
        chain = [CPU_PROVIDER]
        reason = "使用 CPU 推理" + ("（线程自动，由 ONNX Runtime 选择）" if threads is None else f"（{threads} 线程）")
    elif device == "dml":
        if info.get("available"):
            effective = "dml"
            chain = [DML_PROVIDER, CPU_PROVIDER]
            reason = "使用 DirectML GPU（失败自动回退 CPU）"
        else:
            effective = "cpu"
            chain = [CPU_PROVIDER]
            fallback_reason = str(info.get("reason") or DML_INCOMPATIBLE_REASON)
            reason = f"保存的设备为 DirectML，但当前不可用，已回退 CPU：{fallback_reason}"
    else:  # auto（默认）
        if _auto_device_usable(info):
            effective = "dml"
            chain = [DML_PROVIDER, CPU_PROVIDER]
            reason = "自动选择：优先 DirectML，失败自动回退 CPU"
        else:
            effective = "cpu"
            chain = [CPU_PROVIDER]
            detail = str(info.get("reason") or "")
            reason = "自动选择 CPU" + (f"：{detail}" if detail else "")
    settings_key = f"dev={device}|eff={effective}|threads={threads if threads is not None else 'auto'}|chain={','.join(chain)}"
    return {
        "settings": current,
        "defaults": dict(DEFAULT_SETTINGS),
        "cpu_count": cores,
        "providers_available": plist,
        "providers": chain,
        "requested_device": device,
        "effective_device": effective,
        "threads": threads,
        "fallback_reason": fallback_reason,
        "effective_reason": reason,
        "settings_key": settings_key,
        "dml": info,
    }


def device_options(
    providers: list[str] | None = None,
    *,
    dml: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """`GET /.../generative/settings.device_options`：auto / cpu / dml（含 available/reason）。"""
    plist = list(providers) if providers is not None else available_providers()
    info = dml if isinstance(dml, dict) else dml_status(plist)
    dml_ok = bool(info.get("available"))
    dml_reason = str(info.get("reason") or "")
    options: list[dict[str, Any]] = [
        {
            "id": "auto",
            "label": "自动选择（默认，GPU 优先）" if dml_ok else "自动选择（默认，CPU）",
            "description": (
                "自动选择可用算力：优先 DirectML GPU，失败时回退 CPU。"
                if dml_ok
                else "自动选择可用算力：当前 DirectML 不可用/与 LaMa-Manga 不兼容，自动使用 CPU（安全回退）。"
            ),
            "available": True,
            "reason": "",
        },
        {
            "id": "cpu",
            "label": "CPU",
            "description": "使用 CPU 推理（onnxruntime CPUExecutionProvider）；线程数见下方，默认自动。",
            "available": True,
            "reason": "",
        },
        {
            "id": "dml",
            "label": "Windows GPU（DirectML）",
            "description": "Windows 显卡 → DmlExecutionProvider（需 onnxruntime-directml）；需模型算子受支持。",
            "available": dml_ok,
            "reason": "" if dml_ok else dml_reason,
        },
    ]
    return options


class GenerativeSettingsError(ValueError):
    """422：`GENERATIVE_SETTINGS_INVALID`（格式/范围错）或 `GENERATIVE_DEVICE_UNAVAILABLE`（设备不可用）。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _clamp_settings(raw: Any) -> dict[str, Any]:
    """宽松解析落盘值（字段非法 → 回退默认/夹回范围；不抛异常）。

    注意：`device="dml"` 是合法保存值；即使当前 DirectML 不可用也保留（生效设备回退 CPU，
    并在 API 中给出 fallback_reason），方便 UI 展示「保存的 DML 未生效」而不是悄悄改掉用户偏好。
    """
    out = dict(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return out
    cores = cpu_count()
    device = raw.get("device")
    if isinstance(device, str) and device.strip().lower() in DEVICE_IDS:
        out["device"] = device.strip().lower()
    threads = raw.get("cpu_threads")
    if threads is None:
        out["cpu_threads"] = None
    elif isinstance(threads, int) and not isinstance(threads, bool) and 1 <= threads <= cores:
        out["cpu_threads"] = threads
    return out


def validate_update(
    payload: Any,
    current: dict[str, Any],
    *,
    providers: list[str] | None = None,
    cpu_count_value: int | None = None,
    dml_model_available: bool = True,
) -> dict[str, Any]:
    """校验 PUT 的部分字段并返回合并后的完整设置（不写盘）。错误 → GenerativeSettingsError。"""
    if not isinstance(payload, dict):
        raise GenerativeSettingsError("GENERATIVE_SETTINGS_INVALID", "设置必须是 JSON 对象")
    plist = list(providers) if providers is not None else available_providers()
    cores = max(1, int(cpu_count_value if cpu_count_value is not None else cpu_count()))
    new = _clamp_settings(current)
    if "device" in payload:
        dev = payload["device"]
        if not isinstance(dev, str) or dev.strip().lower() not in DEVICE_IDS:
            raise GenerativeSettingsError(
                "GENERATIVE_SETTINGS_INVALID",
                f"device 必须是 {' / '.join(DEVICE_IDS)} 之一，收到 {dev!r}",
            )
        dev = dev.strip().lower()
        dml_info = dml_status(plist, model_available=dml_model_available)
        opt = next(o for o in device_options(plist, dml=dml_info) if o["id"] == dev)
        if not opt["available"]:
            raise GenerativeSettingsError(
                "GENERATIVE_DEVICE_UNAVAILABLE",
                f"设备 {dev} 当前不可用：{opt['reason']}",
            )
        new["device"] = dev
    if "cpu_threads" in payload:
        threads = payload["cpu_threads"]
        if threads is None:
            new["cpu_threads"] = None
        elif isinstance(threads, bool) or not isinstance(threads, int):
            raise GenerativeSettingsError(
                "GENERATIVE_SETTINGS_INVALID",
                f"cpu_threads 必须是 null 或 1~{cores} 的整数，收到 {threads!r}",
            )
        elif not (1 <= threads <= cores):
            raise GenerativeSettingsError(
                "GENERATIVE_SETTINGS_INVALID",
                f"cpu_threads 必须在 1~{cores} 之间，收到 {threads}",
            )
        else:
            new["cpu_threads"] = threads
    return new


class GenerativeSettingsStore:
    """`generative_settings.json` 线程安全存储（懒加载；缺失 → 默认；坏文件 → 备份 `.corrupt` 回退默认）。"""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / GENERATIVE_SETTINGS_FILE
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
                    self._settings = _clamp_settings(document)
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
        payload = {"version": GENERATIVE_SETTINGS_VERSION, **self._settings}
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            return dict(self._settings)

    def set(self, settings: dict[str, Any]) -> dict[str, Any]:
        """写入已校验的完整设置（device / cpu_threads）；非法值由 `_clamp_settings` 兜底。"""
        with self._lock:
            self.ensure_loaded()
            self._settings = _clamp_settings(settings)
            self._save()
            return dict(self._settings)


def load_settings(data_dir: str | Path | None) -> dict[str, Any]:
    """读取数据目录的生成式算力设置（无 data_dir/文件 → 默认；坏文件自动恢复）。"""
    if not data_dir:
        return dict(DEFAULT_SETTINGS)
    try:
        return GenerativeSettingsStore(data_dir).get()
    except Exception:  # noqa: BLE001 - 极端 IO 失败也不阻断生成（回默认 CPU/auto）
        return dict(DEFAULT_SETTINGS)


__all__ = [
    "CPU_PROVIDER",
    "DEFAULT_DEVICE",
    "DEFAULT_SETTINGS",
    "DEVICE_IDS",
    "DML_INCOMPATIBLE_EVIDENCE",
    "DML_INCOMPATIBLE_REASON",
    "DML_LAMA_COMPATIBLE",
    "DML_COMPAT_MODEL_FILENAME",
    "DML_EVIDENCE",
    "DML_MODEL_MISSING_REASON",
    "DML_PROVIDER",
    "DML_UNAVAILABLE_REASON",
    "ENV_ALLOW_DML",
    "GENERATIVE_SETTINGS_FILE",
    "GENERATIVE_SETTINGS_VERSION",
    "GenerativeSettingsError",
    "GenerativeSettingsStore",
    "available_providers",
    "cpu_count",
    "device_options",
    "dml_status",
    "effective_device_for",
    "env_allows_dml",
    "load_settings",
    "provider_chain_for",
    "resolve_plan",
    "resolve_threads",
    "validate_update",
]
