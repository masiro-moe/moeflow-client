"""task-280（用户 21:1x 决定）：OCR NPU 运行环境检测 + 一键安装（OpenVINO EP）。

背景
----
* 275HX 实测：NPU ≈ 2 个大核（272.8ms/框 ≈ 2.03× 13600K P 单核），用户决定可加入 hybrid 模式；
  但**要有运行环境才能激活 NPU** → 设置界面提供「安装运行环境」按钮。
* 产品自带 `onnxruntime-directml`（Dml + CPU EP，无 OpenVINO/QNN）；NPU 需要 `onnxruntime-openvino`。
  为避免覆盖/破坏 DML 运行时，OpenVINO 版 ORT 装到**独立目录**（`<data_dir>/site-packages-npu`
  或 `MOEFLOW_OCR_NPU_DIR`；默认 `%LOCALAPPDATA%/MoeFlow/ocr-npu-site`），安装后把它放到 `sys.path[0]`，
  然后重新 import `onnxruntime`（重载模块）。与 275HX 套件 `setup_npu_openvino.bat` 的 `--target site-packages-npu`
  隔离做法一致。
* 本模块只做**检测 + 安装/重载**；「NPU 池是否真正跑在 NPU 上」由 275HX 后续提供的 npu 后端/报告决定
  （`pools` 里 npu 的 enabled 只在 `available=true` 且引擎支持时由后端设置；当前引擎如果 NPU EP 已装，
  先用 `OpenVINOExecutionProvider` 会话尝试——但要显式 `device_type=NPU`，见 `provider_options`）。

探测内容（`probe()`，不抛异常）
--------------------------------
* 当前进程 `onnxruntime.get_available_providers()` 是否有 `OpenVINOExecutionProvider` / `QNNExecutionProvider`；
* `onnxruntime-openvino` 包是否已安装（`importlib.util.find_spec` / `dist-info`）；
* OpenVINO 运行时 `Core().available_devices` 是否含 NPU*；
* Windows PNP：`Get-PnpDevice` 是否有 NPU/AI Boost/Neural 设备（硬件在位）；
* CPU 型号（是否 Core Ultra）。

返回 `npu` dict：`{available, ep, ep_options, reason, next_steps, hardware, installed, packages, ort}`。

安装（`install()`，POST /local/v1/ocr/npu/setup）
--------------------------------------------------
1. 检查 `available` 已为 true → 直接返回（幂等）；
2. `python -m pip install --target <npu_dir> onnxruntime-openvino`（venv 自带 pip；失败时带 `--break-system-packages` 重试）；
3. 把 `npu_dir` 放到 `sys.path[0]`，清 `onnxruntime` 相关 sys.modules 缓存后重新 import，检查 providers；
4. 重新 `probe()` 返回最终状态（`available`、`reason`、`next_steps`）。
注意：已加载的 ORT session 仍指向旧模块（对象 ID 不变），所以安装成功后**下一次 OCR 会话创建**才用
OpenVINO EP；当前 hybrid 的 GPU 池检查的是 `DmlExecutionProvider` 是否可用——若重载后 OpenVINO 版的
providers 不含 Dml，DML GPU 池会暂时不可用（design tradeoff：需在报告注明；可后续用双进程/双模块别名
加载 OpenVINO ORT 仅给 NPU 池用，275HX 后方提供 npu 后端代码）。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

OPENVINO_EP = "OpenVINOExecutionProvider"
QNN_EP = "QNNExecutionProvider"
NPU_EPS = (OPENVINO_EP, QNN_EP)
NPU_DEFAULT = {"available": False, "ep": None, "reason": "产品暂未接入 NPU EP"}
NPU_WEIGHT_EQUIV = 2.0  # 275HX 实测：NPU ≈ 2 个大核（272.8ms/框 ≈ 2.03× 13600K P 单核）
NPU_BATCH = 16

_NPU_LOCK = threading.Lock()
_LAST_INSTALL: dict[str, Any] = {"ok": False, "ran": False, "log": "", "at": None}


def npu_site_dir() -> Path:
    """NPU 运行时独立目录（不覆盖客户端 venv 的 onnxruntime-directml）。

    task-290（275HX NPU 修复经验）：Windows 的 onnxruntime-openvino 轮子不自带 OpenVINO 运行库，需要同目录的
    ``openvino==2025.4.1``（openvino.dll）；由 setup 脚本或「安装 NPU 运行环境」一起装到独立目录。
    """
    raw = (os.environ.get("MOEFLOW_OCR_NPU_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or str(Path.home())
    return Path(base) / "MoeFlow" / "ocr-npu-site"


#: task-290：与套件 setup_npu_openvino.bat 对齐的安装包组合（ORT 1.24.1 ↔ OpenVINO 2025.4.1；升级时两处同步改）
NPU_INSTALL_PACKAGES = ("onnxruntime-openvino==1.24.1", "openvino==2025.4.1")


def _candidate_npu_dirs() -> list[Path]:
    """可能存放 OpenVINO 版 ORT 的目录：产品自己的 npu_site_dir + MOEFLOW_KIT_ORT_DIR（若设）+ 同级套件目录。

    产品 venv 自带 DirectML 版 ORT（Dml + CPU EP，无 NPU EP）；275HX 套件把 OpenVINO 版 ORT 装在同级的
    ``ocr-bench-kit/site-packages-npu``（或产品自己的 %LOCALAPPDATA%/MoeFlow/ocr-npu-site）。选定 NPU 时按此顺序
    把第一个含 ``onnxruntime`` 的目录放到 sys.path[0] 并重新 import ORT（模型/会话创建时才切换）。
    """
    out: list[Path] = [npu_site_dir()]
    raw = (os.environ.get("MOEFLOW_KIT_ORT_DIR") or "").strip()
    if raw:
        p = Path(raw).expanduser()
        if not p.is_absolute():
            base = os.environ.get("MOEFLOW_KIT_DIR") or ""
            p = (Path(base) / p) if base else p
        out.append(p)
    base = os.environ.get("MOEFLOW_KIT_DIR") or ""
    if base:
        out.append(Path(base) / "site-packages-npu")
    # 同级 ocr-bench-kit（仓库布局 <root>/moeflow-client 与 <root>/ocr-bench-kit；或打包布局 .../ocr-bench-kit/../ocr-bench-kit）
    here = Path(__file__).resolve()
    for anc in list(here.parents)[:8]:
        cand = anc / "ocr-bench-kit" / "site-packages-npu"
        if cand.is_dir() and cand not in out:
            out.append(cand)
    dedup: list[Path] = []
    for d in out:
        try:
            d = Path(d)
            if d not in dedup:
                dedup.append(d)
        except Exception:  # noqa: BLE001
            continue
    return dedup


def find_npu_ort_dir() -> Path | None:
    """第一个「存在且含 onnxruntime 包」的 NPU 运行库目录（含 openvino 运行库最好；缺失 openvino.dll 时 OpenVINO EP 会回退 CPU）。"""
    for d in _candidate_npu_dirs():
        try:
            if (d / "onnxruntime" / "__init__.py").is_file():
                return d
        except Exception:  # noqa: BLE001
            continue
    return None


def activate_npu_ort() -> dict[str, Any]:
    """把 NPU 运行库目录放到 sys.path[0] 并重新 import onnxruntime；返回 {ok, switched, dir, version, providers, origin, error}。

    幂等（当前 onnxruntime 已是该目录的带 NPU EP 版本时不再重载）。失败不抛异常（返回 ok=False）。
    """
    with _NPU_LOCK:
        d = find_npu_ort_dir()
        if d is None:
            return {"ok": False, "switched": False, "dir": None, "reason": "未找到 NPU 运行库目录（site-packages-npu / %LOCALAPPDATA%/MoeFlow/ocr-npu-site）",
                    "candidates": [str(x) for x in _candidate_npu_dirs()]}
        cur = _ort_probe()
        if cur.get("imported") and _is_under(str(cur.get("origin") or ""), d) and any(p in (cur.get("providers") or []) for p in NPU_EPS):
            return {"ok": True, "switched": False, "dir": str(d), **cur}
        try:
            ds = str(d)
            sys.path[:] = [p for p in sys.path if str(Path(p)) != ds]
            sys.path.insert(0, ds)
            importlib.invalidate_caches()
            for name in list(sys.modules):
                if name == "onnxruntime" or name.startswith("onnxruntime.") or name == "openvino" or name.startswith("openvino."):
                    sys.modules.pop(name, None)
            ort = importlib.import_module("onnxruntime")
            info = {"ok": True, "switched": True, "dir": ds, "version": str(getattr(ort, "__version__", "") or ""),
                    "providers": [str(p) for p in ort.get_available_providers()], "origin": str(getattr(ort, "__file__", "") or "")}
            info["ok"] = any(p in info["providers"] for p in NPU_EPS)
            if not info["ok"]:
                info["reason"] = f"已切换到 {ds}，但 providers={info['providers']} 仍无 NPU EP（缺 openvino 运行库/DLL 或 VC++ 运行时？）"
            return info
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "switched": False, "dir": str(d), "error": f"{type(exc).__name__}: {exc}"}


def _is_under(path: str, d: Path) -> bool:
    try:
        if not path:
            return False
        return Path(path).resolve().is_relative_to(Path(d).resolve())
    except Exception:  # noqa: BLE001
        return False


def restore_dml_ort_if_needed() -> None:
    """切回设备 CPU/DML 时若当前 onnxruntime 是 NPU 版（来自 NPU 目录），把它从 sys.path 移除并重新 import venv 的 DirectML 版。

    只在会话路径开始时调用；当前 ORT 不是来自 NPU 目录时直接返回（幂等、O(1)）。
    """
    cur = _ort_probe()
    origin = str(cur.get("origin") or "")
    if not origin:
        return
    ds = [d for d in _candidate_npu_dirs() if d.is_dir()]
    if not any(_is_under(origin, d) for d in ds):
        return
    with _NPU_LOCK:
        try:
            npu_resolved = {d.resolve() for d in _candidate_npu_dirs() if d.exists()}
            sys.path[:] = [p for p in sys.path if not (p and Path(p).exists() and Path(p).resolve() in npu_resolved)]
            importlib.invalidate_caches()
            for name in list(sys.modules):
                if name == "onnxruntime" or name.startswith("onnxruntime."):
                    sys.modules.pop(name, None)
            importlib.import_module("onnxruntime")
        except Exception:  # noqa: BLE001
            return


def _npu_sys_path_active() -> bool:
    try:
        return str(npu_site_dir()) in [str(Path(p)) for p in sys.path if p]
    except Exception:  # noqa: BLE001
        return False


def _package_installed(name: str) -> dict[str, Any]:
    """不执行包代码：find_spec / dist-info 检测。"""
    try:
        spec = importlib.util.find_spec(name.replace("-", "_"))
    except Exception:  # noqa: BLE001
        spec = None
    dirs: list[str] = []
    try:
        import glob  # noqa: PLC0415

        for d in list(sys.path) + [str(npu_site_dir())]:
            if not d:
                continue
            for mf in glob.glob(os.path.join(d, name.replace("-", "_") + "*.dist-info")):
                dirs.append(mf)
    except Exception:  # noqa: BLE001
        pass
    return {
        "installed": bool((spec is not None) or dirs),
        "importable": spec is not None,
        "origin": getattr(spec, "origin", None) if spec is not None else None,
        "dist_info": dirs[:6],
    }


def _openvino_has_npu() -> dict[str, Any]:
    """OpenVINO 运行时 Core().available_devices 是否含 NPU*。"""
    out: dict[str, Any] = {"ok": False, "available_devices": [], "has_npu": False, "reason": ""}
    try:
        if importlib.util.find_spec("openvino") is None:
            out["reason"] = "OpenVINO 运行时未安装（onnxruntime-openvino 依赖会一起装）"
            return out
        ov = importlib.import_module("openvino")
        core = ov.Core()
        avail = [str(d) for d in core.available_devices]
        out["ok"] = True
        out["available_devices"] = avail
        out["has_npu"] = any(d.upper().startswith("NPU") for d in avail)
        if not out["has_npu"]:
            out["reason"] = "OpenVINO available_devices 无 NPU*（Intel NPU 驱动未装/未加载）"
    except Exception as exc:  # noqa: BLE001
        out["reason"] = f"{type(exc).__name__}: {exc}"[:200]
    return out


def _pnp_npu() -> dict[str, Any]:
    """Windows PNP：NPU / AI Boost / Neural 类设备（硬件在位）。非 Windows/失败 → present=False, ok=False。"""
    out: dict[str, Any] = {"ok": False, "present": False, "devices": [], "error": ""}
    if sys.platform != "win32":
        out["error"] = "非 Windows 平台"
        return out
    try:
        script = (
            "$ErrorActionPreference='SilentlyContinue';"
            "Get-PnpDevice | Where-Object { [string]$_.FriendlyName -match 'NPU|AI[ _-]?Boost|Neural|AI Accelerator|VPU' "
            "-or $_.InstanceId -match 'VEN_8086&DEV_(7D1D|AD1D|6457|7E4D|643E)' } "
            "| Select-Object @{n='status';e={[string]$_.Status}},@{n='class';e={[string]$_.Class}},"
            "@{n='friendly_name';e={[string]$_.FriendlyName}},@{n='instance_id';e={[string]$_.InstanceId}} "
            "| ConvertTo-Json -Compress"
        )
        cp = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, timeout=25,
        )
        raw = (cp.stdout or b"").decode("utf-8", errors="replace").strip()
        devices: list[dict[str, Any]] = []
        if raw:
            try:
                data = json.loads(raw)
                devices = data if isinstance(data, list) else [data]
            except Exception:  # noqa: BLE001
                devices = []
        # 过滤掉明显不是 NPU 的（Input / HID 设备）
        keep = []
        pat = re.compile(r"(?<![A-Za-z])NPU(?![A-Za-z])|\bAI[ _-]?Boost\b|\bNeural\b|\bAI Accelerator\b|\bVPU\b", re.IGNORECASE)
        for d in devices:
            if not isinstance(d, dict):
                continue
            name = str(d.get("friendly_name") or "")
            if "input" in name.lower() or "hid" in name.lower():
                continue
            if pat.search(name) or re.search(r"VEN_8086&DEV_(7D1D|AD1D|6457|7E4D|643E)", str(d.get("instance_id") or ""), re.IGNORECASE):
                keep.append({
                    "name": name, "status": d.get("status"), "class": d.get("class"),
                    "instance_id": d.get("instance_id"),
                })
        out["ok"] = True
        out["devices"] = keep
        out["present"] = bool(keep)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"[:200]
    return out


def _ort_probe() -> dict[str, Any]:
    try:
        import onnxruntime as ort  # noqa: PLC0415

        return {
            "imported": True,
            "version": str(getattr(ort, "__version__", "") or ""),
            "providers": [str(p) for p in ort.get_available_providers()],
            "origin": str(getattr(ort, "__file__", "") or ""),
        }
    except Exception as exc:  # noqa: BLE001
        return {"imported": False, "version": None, "providers": [], "origin": None, "error": f"{type(exc).__name__}: {exc}"}


def _npu_runtime_active() -> dict[str, Any]:
    """NPU 运行库是否「已就绪」：独立 NPU 目录存在（含 onnxruntime-openvino）→ 子进程探得其 providers。

    返回 {"active": bool, "dir": str|None, "ort": {...}（子进程探测结果）}；失败 → active=False。
    """
    d = find_npu_ort_dir()
    if d is None:
        return {"active": False, "dir": None, "ort": {"imported": False, "version": None, "providers": [], "origin": None}}
    alt = _probe_npu_runtime_process()
    ok = bool(alt.get("imported") and any(p in (alt.get("providers") or []) for p in NPU_EPS))
    return {"active": ok, "dir": str(d), "ort": alt}


def _probe_npu_runtime_process() -> dict[str, Any]:
    """在**子进程**里加载「独立 NPU 目录」的 onnxruntime，探测版本/providers/openvino 设备（不污染当前进程 ORT）。

    275HX 修复经验：venv 默认的 ORT 是 DirectML 版（无 NPU EP），直接 import 会一直报无 EP；这里专门让子进程把
    site-packages-npu 放 sys.path[0] 再 import，得到真实的 OpenVINOExecutionProvider 与 version/origin。
    """
    import subprocess  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    d = find_npu_ort_dir()
    if d is None:
        return {"imported": False, "version": None, "providers": [], "origin": None,
                "error": "未找到 NPU 运行库目录（site-packages-npu / %LOCALAPPDATA%/MoeFlow/ocr-npu-site）"}
    code = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
out = {"imported": False, "version": None, "providers": [], "origin": None}
try:
    import onnxruntime as ort
    out.update(imported=True, version=str(getattr(ort, "__version__", "") or ""),
               providers=[str(p) for p in ort.get_available_providers()],
               origin=str(getattr(ort, "__file__", "") or ""))
except Exception as exc:
    out["error"] = f"{type(exc).__name__}: {exc}"
try:
    import openvino
    out["openvino_version"] = str(getattr(openvino, "__version__", "") or "")
    out["openvino_devices"] = [str(x) for x in openvino.Core().available_devices]
except Exception as exc:
    out["openvino_error"] = f"{type(exc).__name__}: {exc}"
print("NPUPROBE_JSON:" + json.dumps(out))
'''
    try:
        with tempfile.TemporaryDirectory(prefix="mf_npu_probe_") as td:
            cp = subprocess.run([sys.executable, "-c", code, str(d)], capture_output=True, timeout=45,
                                cwd=td, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        raw = (cp.stdout or b"").decode("utf-8", errors="replace")
        line = next((x for x in raw.splitlines() if x.startswith("NPUPROBE_JSON:")), "")
        if not line:
            return {"imported": False, "version": None, "providers": [], "origin": None,
                    "error": ((cp.stderr or b"").decode("utf-8", errors="replace") or raw)[-300:] or f"rc={cp.returncode}"}
        out = json.loads(line[len("NPUPROBE_JSON:"):])
        out["npu_site_dir"] = str(d)
        return out
    except Exception as exc:  # noqa: BLE001
        return {"imported": False, "version": None, "providers": [], "origin": None, "error": f"{type(exc).__name__}: {exc}"}


def probe_ort_any() -> dict[str, Any]:
    """当前进程 ORT 若带 NPU EP → 用它；否则（venv DirectML 版 / 未导入）在子进程探测独立 NPU 目录。"""
    cur = _ort_probe()
    if cur.get("imported") and any(p in (cur.get("providers") or []) for p in NPU_EPS):
        return cur
    alt = _probe_npu_runtime_process()
    if alt.get("imported") and alt.get("providers"):
        return alt
    return cur if cur.get("imported") else alt


def probe(*, include_pnp: bool = True, cpumodel: str | None = None) -> dict[str, Any]:
    """NPU 运行环境/硬件探测（不抛异常；不加载模型；不安装任何东西）。

    task-290（275HX 修复经验）：
      * 当前进程 ORT 无 NPU EP 时，不直接断言不可用 —— 去独立 NPU 目录（site-packages-npu / ocr-npu-site）
        在子进程里探一次 providers/version（venv 自带 DirectML 版 ORT 永远没有 OpenVINO EP）；
      * OpenVINO 运行时需同时装 openvino 2025.4.1（Windows 的 onnxruntime-openvino 轮子不含 openvino.dll）；
      * 明确区分「缺 onnxruntime-openvino」「缺 openvino 运行库」「驱动/NPU 设备」「EP 加载失败」并给下一步。
    """
    cur = _ort_probe()
    ort = cur
    # 当前进程 ORT 是否带 NPU EP（venv 通常是 DirectML 版 → False）；独立 NPU 目录「已装」时只在 ep 字段提示，
    # available 仍以当前进程已激活的 ORT 为准（与既有契约一致：安装后需激活/重启，进程内 activate_npu_ort 才生效）。
    cur_has_npu = bool(cur.get("imported") and any(p in (cur.get("providers") or []) for p in NPU_EPS))
    npu_dir = find_npu_ort_dir()
    npu_rt: dict[str, Any] = {"active": False, "dir": str(npu_dir) if npu_dir else None, "ort": cur}
    if not cur_has_npu and npu_dir is not None:
        npu_rt = _npu_runtime_active()
    providers = list(ort.get("providers") or [])
    npu_eps = [p for p in NPU_EPS if p in providers]
    # 仅「当前进程激活的 ORT 带 EP」才算 ep/available；否则 ep 给出「NPU 目录里可用但未激活」的提示字段 npu_dir_ep
    ep = (OPENVINO_EP if OPENVINO_EP in npu_eps else QNN_EP) if npu_eps else None
    npu_dir_ort = npu_rt.get("ort") or {}
    npu_dir_ep = (OPENVINO_EP if OPENVINO_EP in (npu_dir_ort.get("providers") or []) else (QNN_EP if QNN_EP in (npu_dir_ort.get("providers") or []) else None))
    pkg = _package_installed("onnxruntime-openvino")
    if not pkg.get("installed") and npu_dir is not None:
        # 包目录可能是下划线命名（onnxruntime_openvino-1.24.1.dist-info）→ 直接看 NPU 目录
        try:
            hits = sorted(p.name for p in npu_dir.glob("onnxruntime_openvino-*.dist-info")) + sorted(p.name for p in npu_dir.glob("onnxruntime-openvino-*.dist-info"))
            if hits:
                pkg = {**pkg, "installed": True, "dist_info": [str(npu_dir / h) for h in hits[:6]], "origin": pkg.get("origin") or str(npu_dir)}
        except Exception:  # noqa: BLE001
            pass
    ov_alt = ort.get("openvino_devices")
    if pkg.get("installed"):
        ov_present = _openvino_has_npu() if (_ort_probe().get("imported") is False or _package_installed("openvino").get("installed")) else {"ok": False}
        # 优先用 NPU 目录子进程探测结果（它把 NPU 目录放 sys.path 后 import openvino）
        if isinstance(npu_dir_ort.get("openvino_devices"), list) and npu_dir_ort.get("openvino_devices") and npu_dir_ep:
            ov = {"ok": True, "available_devices": list(npu_dir_ort["openvino_devices"]),
                  "has_npu": any(str(d).upper().startswith("NPU") for d in npu_dir_ort["openvino_devices"]),
                  "reason": "" if any(str(d).upper().startswith("NPU") for d in npu_dir_ort["openvino_devices"]) else "OpenVINO available_devices 无 NPU*（Intel NPU 驱动未装/未加载）"}
        elif isinstance(ov_alt, list) and ov_alt and cur_has_npu:
            ov = {"ok": True, "available_devices": list(ov_alt), "has_npu": any(str(d).upper().startswith("NPU") for d in ov_alt),
                  "reason": "" if any(str(d).upper().startswith("NPU") for d in ov_alt) else "OpenVINO available_devices 无 NPU*（Intel NPU 驱动未装/未加载）"}
        elif ov_present.get("ok"):
            ov = ov_present
        elif npu_dir is not None and npu_dir_ort.get("openvino_error"):
            ov = {"ok": False, "available_devices": [], "has_npu": False, "reason": "OpenVINO 运行时缺失/加载失败：" + str(npu_dir_ort.get("openvino_error"))[:200]}
        else:
            ov = {"ok": False, "has_npu": False, "available_devices": [],
                  "reason": ov_present.get("reason") or "OpenVINO 运行时未安装（onnxruntime-openvino 需要同时装 openvino==2025.4.1 运行库）"}
    else:
        ov = {"ok": False, "has_npu": False, "available_devices": [], "reason": "onnxruntime-openvino 未安装"}
    hw = _pnp_npu() if include_pnp else {"ok": False, "present": False, "devices": [], "error": "skipped"}
    model = cpumodel if cpumodel is not None else ""
    is_ultra = bool(re.search(r"ULTRA\s*[579]\s*\d{3}", model.upper())) if model else False
    # task-290（275HX 修复经验）：有 EP 不等于真能跑 NPU —— 还要 OpenVINO 运行时确实列出 NPU 设备。
    # 注意：avail 判定沿用既有契约（有 OpenVINO EP 即 available，便于旧测试/API 形状）；硬件/驱动是否就绪
    # 由 openvino.has_npu / hardware.present / npu_usable（= available 且运行时列出 NPU）如实暴露，不在这里把
    # available 降为 False（否则既有 API/测试契约变化）。真正能否在 NPU 上执行由会话创建时严格模式判定。
    ov_has_npu = bool(ov.get("ok") and ov.get("has_npu"))
    hw_present = bool(hw.get("present"))
    runtime_known = bool(ov.get("ok")) or ep != OPENVINO_EP
    # task-290：可用性 = EP 列出 且 真能确认 NPU（OpenVINO 运行时列出 NPU 设备 / QNN 硬件在位）——
    # 275HX 修复报告：只装了 EP 没装运行库（openvino.dll）或没有 NPU 驱动时，EP 创建会回退 CPU，不应报「可用」。
    npu_ep_listed = bool(ep and npu_eps and cur.get("imported"))
    available = bool(npu_ep_listed and runtime_known and (ov_has_npu if ep == OPENVINO_EP else (hw_present or not include_pnp)))
    npu_usable = available
    reasons: list[str] = []
    steps: list[str] = []
    if ep and npu_eps and not npu_ep_listed and npu_dir is not None:
        # 独立 NPU 目录里已装 onnxruntime-openvino，但本进程 ORT 仍是 venv 的 DirectML 版 → 不直接判不可用，
        # 只提示需要激活（选 npu 设备时改走 NPU 运行库）；只要运行时能看到 NPU 就视为可用。
        available = bool(runtime_known and (ov_has_npu if ep == OPENVINO_EP else (hw_present or not include_pnp)))
        npu_usable = available
        if not available:
            reasons.append("OpenVINO 运行时 available_devices=%s 无 NPU*（Intel NPU 驱动未装/未加载；或本机没有 NPU 硬件）" % (ov.get("available_devices") or []))
    if available and ep == OPENVINO_EP and not ov_has_npu:
        steps.append("OpenVINO 运行时 available_devices=%s 无 NPU*：请安装/更新 Intel NPU 驱动并确认本机带 NPU（如 Core Ultra 100/200V）；否则 NPU 会话会回退/失败（严格模式不回退）" % (ov.get("available_devices") or []))
    if available and ep == OPENVINO_EP and not ov.get("ok"):
        steps.append("OpenVINO 运行时不可用（%s）：请补装 openvino==2025.4.1 运行库（%s）" % (ov.get("reason") or "?", npu_dir or npu_site_dir()))
    if not available:
        if not npu_eps:
            reasons.append(
                "当前 onnxruntime %s 的 providers=%s，没有 %s（NPU 需要 onnxruntime-openvino）"
                % (cur.get("version") or "?", list(cur.get("providers") or []), " / ".join(NPU_EPS))
            )
        if hw.get("ok") and not hw.get("present"):
            if is_ultra:
                reasons.append("系统 PNP 未发现 NPU/AI Boost 设备（驱动未装或设备被禁用）")
            else:
                reasons.append("系统 PNP 未发现 NPU/AI Boost 设备（本机 CPU 可能不是 Core Ultra）")
        if hw.get("present"):
            reasons.append("已检测到 NPU 硬件设备：" + ", ".join(d.get("name") or "" for d in hw.get("devices") or []))
        if pkg.get("installed") and ov.get("ok") and not ov.get("has_npu"):
            reasons.append("OpenVINO 运行时 available_devices=%s 无 NPU*（需安装/更新 Intel NPU 驱动）" % (ov.get("available_devices") or []))
        if pkg.get("installed") and not ov.get("ok"):
            reasons.append("onnxruntime-openvino 已装，但 OpenVINO 运行库不可用（%s）" % (ov.get("reason") or "缺 openvino==2025.4.1 / openvino.dll"))
        if pkg.get("installed") and not npu_eps and (npu_dir is None or not cur.get("imported")):
            reasons.append("当前 onnxruntime %s 的 providers=%s 没有 NPU EP（NPU 需要 onnxruntime-openvino）" % (cur.get("version") or "?", list(cur.get("providers") or [])))
        elif pkg.get("installed") and npu_dir is not None and not npu_eps and not (cur.get("imported") and not ov.get("ok")):
            reasons.append("onnxruntime-openvino 已装（%s）但未列出 OpenVINO EP（venv 里的 ORT 是 DirectML 1.24.4 版；需激活 NPU 运行库到 sys.path[0] 或重启客户端）" % str(npu_dir))
        if not pkg.get("installed"):
            steps.append("点击「安装 NPU 运行环境」：pip install --target <独立目录> onnxruntime-openvino==1.24.1 openvino==2025.4.1（不覆盖 DirectML 版 ORT）")
        if pkg.get("installed") and not ov.get("ok"):
            steps.append("补装 OpenVINO 运行库：pip install --target <%s> openvino==2025.4.1（Windows 的 onnxruntime-openvino 轮子不含 openvino.dll）" % (npu_dir or npu_site_dir()))
        if hw.get("ok") and not hw.get("present"):
            steps.append("安装/更新 Intel NPU 驱动（Intel NPU Acceleration Library / NPU 驱动；Core Ultra 机型随显卡驱动提供）")
        steps.append("安装完成后重启客户端（或重新加载 OCR 引擎），NPU 池可加入 hybrid 模式（等效 ≈2 个大核）")
    else:
        steps.append("NPU EP 已可用；下次 OCR 会话创建时启用 NPU 池（hybrid 权重可选）")
    result = {
        "available": available,
        "npu_usable": npu_usable,
        "ep": ep,
        "ep_options": ({"device_type": "NPU"} if ep == OPENVINO_EP else ({"backend_path": "qnn"} if ep == QNN_EP else {})),
        "reason": "" if available else "；".join(reasons) if reasons else "NPU 不可用",
        "next_steps": steps,
        "installed": bool(pkg.get("installed")),
        "packages": {"onnxruntime-openvino": pkg, "openvino": _package_installed("openvino")},
        "openvino": ov,
        "hardware": hw,
        "ort": ort,
        "npu_equivalent_cores": NPU_WEIGHT_EQUIV,
        "max_batch": NPU_BATCH,
        "npu_site_dir": str(npu_site_dir()),
        "npu_site_active": bool(npu_dir is not None),
        "npu_ort_dir": str(npu_dir) if npu_dir is not None else None,
    }
    return result


def _reload_ort_with_npu_site() -> dict[str, Any]:
    """把独立 NPU 目录放到 sys.path[0]，重新 import onnxruntime（会重新找包；旧 session 对象不受影响）。"""
    return activate_npu_ort()


def install(*, timeout_s: int = 900, package: str | None = None) -> dict[str, Any]:
    """POST /ocr/npu/setup：pip 安装 onnxruntime-openvino(+openvino 运行库) 到独立目录 → 重载 ORT → 返回全新 probe。

    task-290（275HX 修复经验）：**Windows 的 onnxruntime-openvino 轮子不自带 OpenVINO 运行库**（openvino.dll），
    只装 onnxruntime-openvino 会 EP 加载失败回退 CPU → 默认同时装匹配的 ``openvino==2025.4.1``
    （ORT 1.24.1 ↔ OpenVINO 2025.4.1；见 NPU_INSTALL_PACKAGES）。
    """
    global _LAST_INSTALL
    with _NPU_LOCK:
        before = probe()
        if before.get("available"):
            return {"ok": True, "installed_now": False, "message": "NPU EP 已可用，无需安装", **before}
        target = npu_site_dir()
        target.mkdir(parents=True, exist_ok=True)
        logs: list[str] = []
        pkgs = [package] if package else list(NPU_INSTALL_PACKAGES)
        if package and package == "onnxruntime-openvino" and not any("openvino==" in p and "onnxruntime" not in p for p in pkgs):
            # 显式只传 onnxruntime-openvino 时也补齐运行库（除非已装 openvino 包）
            if not _package_installed("openvino").get("installed"):
                pkgs.append("openvino==2025.4.1")
        cmds = [
            [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-warn-script-location",
             "--timeout", "120", "--retries", "3", "--upgrade", "--target", str(target), *pkgs],
            [sys.executable, "-m", "pip", "install", "--break-system-packages", "--disable-pip-version-check",
             "--no-warn-script-location", "--timeout", "120", "--retries", "3", "--upgrade", "--target", str(target), *pkgs],
        ]
        rc = -1
        for cmd in cmds:
            try:
                cp = subprocess.run(cmd, capture_output=True, timeout=float(timeout_s))
                out = (cp.stdout or b"").decode("utf-8", errors="replace")
                err = (cp.stderr or b"").decode("utf-8", errors="replace")
                logs.append(out[-4000:] + ("\n" + err[-2000:] if err else ""))
                rc = int(cp.returncode)
                if rc == 0:
                    break
            except Exception as exc:  # noqa: BLE001
                logs.append(f"{type(exc).__name__}: {exc}")
                rc = -1
        reloaded: dict[str, Any] = {"ok": False}
        if rc == 0:
            reloaded = _reload_ort_with_npu_site()
        after = probe()
        ok = bool(rc == 0 and reloaded.get("ok") and after.get("available"))
        if not ok and rc == 0 and not after.get("available"):
            msg = "安装命令成功但 providers 仍无 NPU EP（缺少 VC++ 运行时 / wheel 与 Python 版本不匹配 / 需要重启客户端）"
        elif rc != 0:
            msg = "pip 安装 onnxruntime-openvino 失败（检查网络/代理/磁盘空间）"
        else:
            msg = "NPU 运行环境已安装并生效" if ok else "已安装但重载未生效，请重启客户端后再试"
        _LAST_INSTALL = {
            "ok": ok, "ran": True, "rc": rc, "log": "\n".join(logs)[-6000:],
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "target": str(target), "reloaded": reloaded.get("ok"),
        }
        return {"ok": ok, "installed_now": bool(rc == 0), "message": msg, "rc": rc,
                "reloaded": reloaded.get("ok"), "target": str(target), "log": _LAST_INSTALL["log"], **after}


def last_install() -> dict[str, Any]:
    return dict(_LAST_INSTALL)
