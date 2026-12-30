"""项目 → PSD 分层文件（客户端本地导出，task-231）。

把现有 **ALL 导出 ZIP**（`images/` + `translations/<code>.txt` + `translations/<code>.fonts.txt`
+ `project.json`）交给本机 psd-studio 的 Node CLI：

    node cli.mjs <all.zip> --out <tmp>/psd --lang <code> --json

每张图片页生成一个 `.psd`（原图 = 背景层，每个 LabelPlus 文本框 = 可编辑文字层），
再打成用户下载的 ZIP：

    <项目> - <语言名> - PSD.zip
    ├─ PSD/P01.psd …        每页一个（页序 = ALL 导出里的页序）
    ├─ manifest.json        语言 / 页尺寸 / 文字层数 / 字体 / 警告 / 耗时
    └─ 说明.txt

设计要点
--------
* **本地执行**：只调用本机 Node.js + psd-studio 的 CLI 子进程（临时目录 → 超时 → 清理），
  不联网、不上传；客户端同步导出（POST 返回即完成），所以比 0/1/2 慢，但无需 celery。
* **多目标语言**：每个目标语言一份独立 Output（`target_language=code`）→ 各自一个 ZIP、
  各自可下载 / 覆盖；`--lang <code>` 选中 `translations/<code>.fonts.txt`（psd-studio 自动
  合并同语言标准版 + 带字体版；按框替换字体 = psd-studio 默认 `fontMode=replace`）。
* **路径可配置**（优先级：环境变量 > `<data_dir>/config.toml` 的 `[psd]` 段 > 自动探测）::

      # 环境变量
      MOEFLOW_PSD_NODE=C:\\...\\node.exe
      MOEFLOW_PSD_STUDIO_DIR=C:\\msr\\psd-studio
      MOEFLOW_PSD_TIMEOUT_S=600

      # <data_dir>/config.toml
      [psd]
      node = "C:/.../node.exe"
      studio_dir = "C:/msr/psd-studio"
      timeout_s = 600

  自动探测：客户端目录 / 数据目录 / 可执行文件旁的 `psd-studio/`、`vendor/psd-studio/`、
  `resources/psd-studio/`、客户端同级的 `../psd-studio`；Node 先找 psd-studio / 客户端旁
  自带的 `node.exe`，再找 PATH 上的 `node.exe`，最后 `shutil.which("node")`（本机 PATH 里
  是 `node.cmd` shim；Python 直接起它也可以，但显式配置仍推荐裸 `node.exe`）。
* **友好失败**：找不到 Node / psd-studio / 缺 node_modules、CLI 失败、超时、PSD 头不对
  → `PsdExportError` 子类（`code` + 中文 `message`）；`api/exports.py` 映射成 **422**
  （而不是裸 500）——ExportModal 对 5xx 的 axios default 是 no-op，4xx 才会直接把
  `message` 弹给用户。
* 默认选项完全对齐 psd-studio CLI 默认（不额外传 `--font-mode` 等）：
  `fontMode=replace`、`useFontInfo=true`、自动字号（`fontSize=0`）、`rasterText=true`、
  `textLeading=120`、`textColor=#000000`、不自动涂白（`dialogOverlayLabelGroups=""`）。
  只导出目标语言的译文 PSD（不导出原文-only PSD）。
* **task-274「导出设置」**：`build_psd_export(options=...)` 接收前端 `export_options`
  （camelCase 或 snake_case），`build_psd_cli_args()` 转成 psd-studio CLI 参数
  （`--font/--font-size/--leading/--direction/--color/--antialias/--ppi/--replace/
  --font-mode/--overlay-groups/--overlay-tolerance/--no-layer-group/--index`），
  `manifest.options` 回写实际生效值（含 `optionsFromRequest`）。不传 `options` →
  与 task-231 行为逐项一致。
* **R26（task-98）导出浏览图层管理**：`whitenExportAll`（默认 true；全部层含隐藏层并保留 hidden）/
  `whitenGenerativeAuto`（默认 false）；**R38** 新增 `whitenOverlayExportMode` 三态
  （`all`=全部叠加层但忽略导出浏览隐藏状态、全部按可见写入；`allWithVisibility`=全部写入且隐藏层设为不可见，默认；
  `visibleOnly`=只导出当前可见层），旧 `whitenExportAll` 保留兼容（true→allWithVisibility，false→visibleOnly）；
  存在 `<data_dir>/cache/export_browser/whiten-state/<pid>/<fid>.json`
  的页 → 读 state 信封 + `whiten-generative/<pid>/<fid>/manifest.json`，生成 `--whiten-state-map` 计划交给
  psd-studio，按 state.orderByTarget（顶部=最上层）/ 可见性 / 生成式层导出「涂白」组；无 state 的页不变。
* **R27（task-101）方法层**：有 state 的页还会读取该页最新 **hybrid** 缓存
  （`<data_dir>/cache/export_browser/whiten-hybrid/<key>/manifest.json`，按原图 sha256 匹配，取最新 createdAt），
  在计划中加入 `hybridLayers`（`hybrid:<label_key>`、类别/几何/算法等），由 psd-studio 与 Safe/生成式层一起
  按 state 排序/可见性导出；hybrid 缓存缺失只 warning，不失败、不回退到旧 hybrid 2 层。
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import exporting

logger = logging.getLogger("moeflow_client.psd")

__all__ = [
    "ENV_NODE",
    "ENV_STUDIO_DIR",
    "ENV_TIMEOUT_S",
    "DEFAULT_TIMEOUT_S",
    "CLI_FILE",
    "PsdExportError",
    "PsdToolUnavailable",
    "PsdGenerationError",
    "PsdTimeoutError",
    "PsdEnv",
    "resolve_psd_env",
    "build_psd_export",
]

#: 环境变量名（也写进 README / 报告）
ENV_NODE = "MOEFLOW_PSD_NODE"
ENV_STUDIO_DIR = "MOEFLOW_PSD_STUDIO_DIR"
ENV_TIMEOUT_S = "MOEFLOW_PSD_TIMEOUT_S"

#: 单语言生成超时（秒）：默认 10 分钟；可用 env / config.toml [psd].timeout_s 调
DEFAULT_TIMEOUT_S = 600.0
MIN_TIMEOUT_S = 0.1
MAX_TIMEOUT_S = 7200.0

CLI_FILE = "cli.mjs"
#: psd-studio 运行必需的一个依赖（用来识别「目录在但没 npm install」）
_REQUIRED_DEP = ("node_modules", "ag-psd")

#: 客户端安装目录（本文件位于 `<root>/src/moeflow_client/psd_export.py`）
_CLIENT_ROOT = Path(__file__).resolve().parents[2]

#: Windows 下不弹控制台窗口（pywebview 桌面客户端里起 node 子进程时必需）
_CREATE_NO_WINDOW = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0


# ---------------------------------------------------------------------------
# 错误类型
# ---------------------------------------------------------------------------
class PsdExportError(RuntimeError):
    """PSD 导出的可判定错误（→ `api/exports.py` 映射成 422 + `{code, message}`）。"""

    code = "PSD_EXPORT_FAILED"

    def __init__(self, message: str, *, code: str | None = None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code


class PsdToolUnavailable(PsdExportError):
    """本机找不到 Node / psd-studio（或依赖未装）——引导性文案，不崩。"""

    code = "PSD_TOOL_UNAVAILABLE"


class PsdGenerationError(PsdExportError):
    """CLI 跑起来了但没生成有效 PSD（退出码非 0 / 输出无法解析 / PSD 头无效）。"""

    code = "PSD_GENERATION_FAILED"


class PsdTimeoutError(PsdGenerationError):
    """单个语言的 psd-studio 生成超时（子进程已终止）。"""

    code = "PSD_TIMEOUT"


# ---------------------------------------------------------------------------
# 路径探测（env > config.toml [psd] > 自动）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PsdEnv:
    """一次 PSD 导出要用的本机工具路径与超时。"""

    node: Path
    studio_dir: Path
    cli: Path
    timeout_s: float = DEFAULT_TIMEOUT_S


def _read_psd_section(data_dir: str | Path | None) -> dict[str, Any]:
    """读 `<data_dir>/config.toml` 的 `[psd]` 段（没有/坏文件 → 空 dict，不拦启动）。"""
    if data_dir is None:
        return {}
    path = Path(data_dir) / "config.toml"
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as fh:
            document = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    section = document.get("psd")
    return dict(section) if isinstance(section, dict) else {}


def _dedupe_paths(paths: Sequence[Path]) -> list[Path]:
    """按 normcase 去重（保持顺序；不碰文件系统）。"""
    seen: set[str] = set()
    out: list[Path] = []
    for path in paths:
        try:
            key = os.path.normcase(str(path.resolve()))
        except OSError:  # pragma: no cover - 异常路径
            key = os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


def _studio_problem(path: Path) -> str | None:
    """返回 psd-studio 目录不可用的原因（None = 可用）。"""
    if not path.is_dir():
        return f"目录不存在：{path}"
    if not (path / CLI_FILE).is_file():
        return f"缺少 {CLI_FILE}：{path}"
    dep = path.joinpath(*_REQUIRED_DEP)
    if not dep.is_dir():
        return f"缺少 node_modules 依赖（{dep}）；请先在该目录执行 npm install"
    return None


def _client_bases(data_dir: str | Path | None) -> list[Path]:
    bases: list[Path] = [_CLIENT_ROOT, Path(sys.executable).resolve().parent]
    if data_dir is not None:
        bases.append(Path(data_dir))
    if getattr(sys, "frozen", False):  # pragma: no cover - 打包形态（仅评估，未实际打包）
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            bases.append(Path(meipass))
    return _dedupe_paths(bases)


def _studio_candidates(data_dir: str | Path | None) -> list[Path]:
    """自动探测 psd-studio 的候选目录（按优先级）。"""
    candidates: list[Path] = []
    for base in _client_bases(data_dir):
        candidates.extend(
            [
                base / "psd-studio",
                base / "psd_studio",
                base / "vendor" / "psd-studio",
                base / "resources" / "psd-studio",
                base / "tools" / "psd-studio",
            ]
        )
    # 开发/本机布局：客户端与 psd-studio 是兄弟目录（C:\msr\moeflow-client + C:\msr\psd-studio）
    candidates.append(_CLIENT_ROOT.parent / "psd-studio")
    return _dedupe_paths(candidates)


def _discover_studio(data_dir: str | Path | None) -> Path:
    problems: list[str] = []
    for candidate in _studio_candidates(data_dir):
        problem = _studio_problem(candidate)
        if problem is None:
            return candidate
        # 目录在但缺 cli.mjs / node_modules → 记下原因（比笼统「没找到」更有用）
        if candidate.is_dir():
            problems.append(problem)
    detail = f"（发现但不可用：{'；'.join(problems[:3])}）" if problems else ""
    raise PsdToolUnavailable(
        "未找到可用的 psd-studio（需要 cli.mjs 与已安装的 node_modules）。"
        "请设置环境变量 MOEFLOW_PSD_STUDIO_DIR，或在 <工作区>/config.toml 写 "
        "[psd].studio_dir 指向 psd-studio 目录" + detail
    )


def _node_candidates(studio_dir: Path, data_dir: str | Path | None) -> list[Path]:
    exe = "node.exe" if os.name == "nt" else "node"
    bases: list[Path] = [
        studio_dir / "node",
        studio_dir / "runtime",
        studio_dir,
        _CLIENT_ROOT / "node",
        _CLIENT_ROOT / "vendor" / "node",
        _CLIENT_ROOT / "resources" / "node",
        _CLIENT_ROOT / "resources" / "nodejs",
        _CLIENT_ROOT / "tools" / "node",
        Path(sys.executable).resolve().parent,
        Path(sys.executable).resolve().parent / "node",
    ]
    if data_dir is not None:
        bases.extend([Path(data_dir) / "node", Path(data_dir) / "tools" / "node"])
    candidates = [base / exe for base in bases]
    # PATH 上的真正 node.exe（先于 .cmd/.ps1 shim）
    for entry in (os.environ.get("PATH") or "").split(os.pathsep):
        text = entry.strip().strip('"')
        if text:
            candidates.append(Path(text) / exe)
    return _dedupe_paths(candidates)


_NODE_SHIM_SUFFIXES = {".cmd", ".bat", ".ps1"}


def _resolve_node_shim(path: Path) -> Path:
    """`.cmd/.bat/.ps1` Node shim → 尽量解出真正的 `node.exe`（task-274 实测修复）。

    为什么必须解：Windows 上 `shutil.which("node")` 常拿到 nvm-windows / 启动器生成的
    `.cmd` shim；`.cmd` 会经 `cmd.exe` **再次解析参数** → `--replace 'A->B|C->D'` 里的
    `>` / `|` 被当成重定向 / 管道（实测：带 `--replace` 时 CLI 退出码 1 且 stdout/stderr 为空，
    导出报 `PSD_GENERATION_FAILED`）。真正的 `node.exe` 由 CreateProcess 直接启动，参数不经
    shell 解析。解不出时返回原 shim（旧的默认导出仍可用；带特殊字符的选项会由 CLI 报错）。
    """
    try:
        if path.suffix.lower() not in _NODE_SHIM_SUFFIXES or not path.is_file():
            return path
        text = path.read_text(encoding="utf-8", errors="replace")[:16384]
    except OSError:
        return path
    pattern = re.compile(
        r'"([^"\r\n]+?node\.exe)"'
        r"|'([^'\r\n]+?node\.exe)'"
        r"|(\b[A-Za-z]:\\[^\s\"'\r\n]+?node\.exe)",
        re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        raw = match.group(1) or match.group(2) or match.group(3)
        if not raw:
            continue
        try:
            candidate = Path(raw)
            if candidate.is_file():
                return candidate
        except OSError:  # pragma: no cover - 异常路径
            continue
    return path


def _discover_node(studio_dir: Path, data_dir: str | Path | None) -> Path:
    for candidate in _node_candidates(studio_dir, data_dir):
        if candidate.is_file():
            return candidate
    # 兜底：PATH 上只有 shim（如 node.cmd）时也能用；优先解出 shim 背后的真正 node.exe
    # （.cmd 经 cmd.exe 会吞 `>`/`|` 等字符 → --replace 参数会坏，见 _resolve_node_shim）。
    which = shutil.which("node")
    if which:
        return _resolve_node_shim(Path(which))
    raise PsdToolUnavailable(
        "未找到 Node.js（psd-studio 需要 Node.js 18 或更高版本）。"
        "请安装 Node.js，或设置环境变量 MOEFLOW_PSD_NODE / <工作区>/config.toml 的 "
        "[psd].node 指向 node.exe"
    )


def _resolve_explicit_path(raw: str, *, label: str, setting: str) -> Path:
    """显式配置的路径：展开环境变量 / 用户目录；相对路径按客户端安装目录解析。"""
    text = os.path.expandvars(os.path.expanduser(str(raw).strip()))
    path = Path(text)
    if not path.is_absolute():
        path = _CLIENT_ROOT / path
    if path.exists():
        return path
    found = shutil.which(text)
    if found:
        return Path(found)
    raise PsdToolUnavailable(
        f"配置的 {label} 不存在：{raw}（来自 {setting}）。"
        "请改成有效路径后重试。"
    )


def _resolve_timeout(data_dir: str | Path | None) -> float:
    section = _read_psd_section(data_dir)
    raw: Any = os.environ.get(ENV_TIMEOUT_S)
    if raw is None or str(raw).strip() == "":
        raw = section.get("timeout_s")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_TIMEOUT_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_TIMEOUT_S
    return max(MIN_TIMEOUT_S, min(MAX_TIMEOUT_S, value))


def resolve_psd_env(data_dir: str | Path | None = None) -> PsdEnv:
    """解析并校验 Node / psd-studio / 超时（env > config.toml [psd] > 自动探测）。

    校验失败 → `PsdToolUnavailable`（带可操作的中文提示）；不启动任何子进程。
    """
    section = _read_psd_section(data_dir)

    studio_raw = (os.environ.get(ENV_STUDIO_DIR) or "").strip() or str(
        section.get("studio_dir") or ""
    ).strip()
    if studio_raw:
        studio = _resolve_explicit_path(
            studio_raw, label="psd-studio 目录", setting="MOEFLOW_PSD_STUDIO_DIR / [psd].studio_dir"
        )
        problem = _studio_problem(studio)
        if problem is not None:
            raise PsdToolUnavailable(
                f"配置的 psd-studio 目录不可用：{problem}"
                "（来自 MOEFLOW_PSD_STUDIO_DIR / config.toml [psd].studio_dir）"
            )
    else:
        studio = _discover_studio(data_dir)

    node_raw = (os.environ.get(ENV_NODE) or "").strip() or str(section.get("node") or "").strip()
    if node_raw:
        node = _resolve_explicit_path(
            node_raw, label="Node.js", setting="MOEFLOW_PSD_NODE / [psd].node"
        )
        # 显式配了 .cmd/.ps1 shim 也尽量解出真正 node.exe（cmd 会吞 `--replace` 的 `>`/`|`）
        node = _resolve_node_shim(node)
    else:
        node = _discover_node(studio, data_dir)

    return PsdEnv(
        node=node,
        studio_dir=studio,
        cli=studio / CLI_FILE,
        timeout_s=_resolve_timeout(data_dir),
    )


# ---------------------------------------------------------------------------
# 运行 psd-studio CLI
# ---------------------------------------------------------------------------
def _node_command(env: PsdEnv) -> list[str]:
    """Node 可执行文件 → argv 前缀（Windows 的 `.cmd` shim 由 CreateProcess 直接起）。"""
    return [str(env.node)]


def _clip(text: str, limit: int = 1200) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "…"


def _parse_cli_json(stdout: str) -> dict[str, Any] | None:
    """psd-studio `--json` 的 stdout → dict（容忍前后杂讯；解析失败返回 None）。"""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(text[start : end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


@dataclass(frozen=True)
class _CliResult:
    """psd-studio CLI 的退出码 + 捕获的 stdout / stderr（UTF-8）。"""

    returncode: int
    stdout: str
    stderr: str


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """超时后杀整棵进程树：PTY shim（cmd.exe → node.exe）在 Windows 上要 /T 才不会留下孤儿。"""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=15,
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception:  # noqa: BLE001 - 杀不掉就退化为 proc.kill()（尽力而为）
            pass
    try:
        proc.kill()
    except OSError:  # pragma: no cover - 进程可能已退出
        pass


# ---------------------------------------------------------------------------
# task-274：导出设置（export_options）→ psd-studio CLI 参数 / manifest 生效值
# ---------------------------------------------------------------------------
#: 导出设置字段（= psd-studio option 名）默认值（与 psd-studio DEFAULT_OPTIONS 对齐；
#: 不传 export_options 的旧请求 / 旧客户端行为 = 这些默认值，逐项同 task-231）。
_EXPORT_OPTION_DEFAULTS: dict[str, Any] = {
    "font": "",
    "fontSize": 0,
    "textLeading": 120,
    # task-287：字距 tracking（PS 单位 1/1000 em；0 / +25 / -25）；0 = 默认（不传 --tracking）
    "letterSpacing": 0,
    "textDirection": "keep",
    "textColor": "#000000",
    "antiAlias": 5,
    "ppi": 0,
    "textReplace": "",
    "fontMode": "replace",
    "dialogOverlayLabelGroups": "",
    "dialogOverlayTolerance": 16,
    # task-306：客户端 PSD 安全涂白（SafeBubble/SafeText；旧 dialogOverlayLabelGroups 迁移到此）
    "autoWhiten": False,
    "autoWhitenGroups": "",
    "whitenAlgorithm": "bubble",
    "whitenFill": "bubble",
    # R19：纯色底涂白（非白纯色底/黑底/暗底等擦字回填底色；Safe 引擎 D1）；调用方默认常开
    "whitenSolidBg": True,
    # R25：网点/半透明框自动修复（实验性；Safe 引擎 S1 ink-only-patch 只擦字保留底纹）；调用方默认常开。
    # 与 whitenExperimental（pattern-bubble 整泡白填，默认关）独立；旧 payload 缺字段按 true。
    "whitenTextureAuto": True,
    # R25 追加（lead 决策）：框外自动注记 autoOutside —— None=auto（由 solidBg||textureAuto 解析）；
    # True=强制开；False=强制关（框外 label 完全复旧、不成为 target）。仅对框外目标尝试 D1/平涂/S1。
    "whitenAutoOutside": None,
    # task-51 → R19 → R25：实验模式语义 = pattern-bubble 整泡白填（闭合网点/透明气泡净色填充）；
    # 默认关；仅 autoWhiten 时生效；旧 whitenExperimental=true 保持开启新语义（仍可触发 S1 兼容）。
    # （D1 纯色底黑底白字已迁到 whitenSolidBg，默认常开；网点/半透明框 S1 自动修复已迁到 whitenTextureAuto。）
    "whitenExperimental": False,
    "whitenLayerMode": "singleGroup",
    "whitenContract": 2,
    "whitenSeedPad": 4,
    # R26（task-98）：导出全部涂白（默认开；含隐藏层并保留 hidden 状态）/ 只导出当前可见层。
    # 与 autoWhiten 独立：本页有导出浏览 whiten state 时，即使 autoWhiten=false 也复用已生成的 Safe 缓存层。
    "whitenExportAll": True,
    # R38：导出叠加层三态（all / allWithVisibility / visibleOnly；默认 allWithVisibility）。
    # 旧 whitenExportAll=true→allWithVisibility、false→visibleOnly；缺新字段时按此推导。
    "whitenOverlayExportMode": "allWithVisibility",
    # R26：自动处理生成式内容（默认关；实验性）。只影响前端是否自动触发生成式；PSD 导出只读取已生成层。
    "whitenGenerativeAuto": False,
    "noLayerGroup": False,
    "outputLabelIndex": False,
    "rasterText": True,
}

_VALID_DIRECTIONS = ("keep", "horizontal", "vertical")
_VALID_FONT_MODES = ("replace", "original", "global")
#: Round23/Round38：hybrid = 混合模式（PSD 导出为逐框独立涂白层：整泡 / 仅文字；复用 hybrid 引擎）
_VALID_WHITEN_ALGOS = ("bubble", "text", "hybrid")
_VALID_WHITEN_FILLS = ("bubble", "white")
_VALID_WHITEN_LAYER_MODES = ("singleGroup", "perBox")
#: R38：导出叠加层三态（all=忽略导出浏览显隐；allWithVisibility=跟随导出浏览显隐；visibleOnly=只导出可见层）
_VALID_WHITEN_OVERLAY_EXPORT_MODES = ("all", "allWithVisibility", "visibleOnly")
#: task-287：允许的字距值（PS tracking 1/1000 em）
_VALID_TRACKING = (0, 25, -25)


def _option_key(key: Any) -> str:
    """camelCase / snake_case 都接受：去 `_`/`-` 后小写比较。"""
    return str(key).replace("_", "").replace("-", "").lower()


_OPTION_CANONICAL = {_option_key(k): k for k in _EXPORT_OPTION_DEFAULTS}
# 兼容别名（旧/新命名互认；均归一到 canonical 字段）
_OPTION_ALIASES = {
    "whitenrange": "autoWhitenGroups",
    "whitengroups": "autoWhitenGroups",
    "autowhitengroups": "autoWhitenGroups",
    "whitenalgo": "whitenAlgorithm",
    "whitenmode": "whitenLayerMode",
    "whitenlayermode": "whitenLayerMode",
    "whitentolerance": "dialogOverlayTolerance",
    "overlaytolerance": "dialogOverlayTolerance",
    "whitenfill": "whitenFill",
    "whitencontract": "whitenContract",
    "whitenseedpad": "whitenSeedPad",
    "whitenseedpadpx": "whitenSeedPad",
    "experimentalwhiten": "whitenExperimental",
    "whitexperimental": "whitenExperimental",
    "solidbg": "whitenSolidBg",
    # R25：textureAuto / whiten_texture_auto（后者经 _option_key 直接命中 canonical）
    "textureauto": "whitenTextureAuto",
    # R25 追加：autoOutside / whiten_auto_outside（后者经 _option_key 直接命中 canonical）
    "autooutside": "whitenAutoOutside",
    # R38：overlayExportMode 别名（whitenOverlayExportMode / whiten_overlay_export_mode 直接命中 canonical）
    "overlayexportmode": "whitenOverlayExportMode",
}


def _options_number(value: Any, name: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or value is None or value == "":
        raise PsdExportError(
            f"导出设置 {name} 需要数字，收到 {value!r}", code="PSD_OPTIONS_INVALID"
        )
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise PsdExportError(
            f"导出设置 {name} 需要数字，收到 {value!r}", code="PSD_OPTIONS_INVALID"
        ) from exc
    if not math.isfinite(number) or number < lo or number > hi:
        raise PsdExportError(
            f"导出设置 {name} 超出范围 {lo:g}..{hi:g}：{value!r}", code="PSD_OPTIONS_INVALID"
        )
    return number


def _options_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off", ""):
        return False
    raise PsdExportError(
        f"导出设置 {name} 需要布尔值，收到 {value!r}", code="PSD_OPTIONS_INVALID"
    )


def _options_auto_bool(value: Any, name: str) -> bool | None:
    """三态开关：None/'auto'/'' → None（自动）；true/false（含 1/0、字符串）→ bool；其它 → 422。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("", "auto", "default", "null", "none"):
        return None
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    raise PsdExportError(
        f"导出设置 {name} 需要布尔值或 auto，收到 {value!r}", code="PSD_OPTIONS_INVALID"
    )


def _options_hex_color(value: Any) -> str:
    match = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(value or "").strip())
    if not match:
        raise PsdExportError(
            f"导出设置 textColor 无效：{value!r}（应为 #RRGGBB）",
            code="PSD_OPTIONS_INVALID",
        )
    return "#" + match.group(1).lower()


def normalize_psd_export_options(options: Mapping[str, Any] | None) -> dict[str, Any]:
    """把前端 `export_options` 归一成 psd-studio 选项名 + 校验。

    接受 camelCase（`textLeading`）与 snake_case（`text_leading`，前端 `toUnderScoreCase` 后
    实际发来的形态）；未提供的字段 → psd-studio 默认值。非法值抛
    `PsdExportError(code="PSD_OPTIONS_INVALID")` → API 422（可读中文，不 500）。
    """
    out = dict(_EXPORT_OPTION_DEFAULTS)
    if options is None:
        return out
    if not isinstance(options, Mapping):
        raise PsdExportError(
            "导出设置 export_options 必须是对象", code="PSD_OPTIONS_INVALID"
        )
    src: dict[str, Any] = {}
    for key, value in options.items():
        key_norm = _option_key(key)
        canonical = _OPTION_CANONICAL.get(key_norm) or _OPTION_ALIASES.get(key_norm)
        if canonical is not None:
            src[canonical] = value

    if "font" in src:
        out["font"] = str(src["font"] or "").strip()
    if "fontSize" in src:
        out["fontSize"] = _options_number(src["fontSize"], "fontSize", 0, 2000)
    if "textLeading" in src:
        out["textLeading"] = _options_number(src["textLeading"], "textLeading", 0, 2000)
    if "letterSpacing" in src:
        raw_tracking = src["letterSpacing"]
        if isinstance(raw_tracking, bool) or raw_tracking is None or raw_tracking == "":
            raise PsdExportError(
                f"导出设置 letterSpacing 需要数字，收到 {raw_tracking!r}",
                code="PSD_OPTIONS_INVALID",
            )
        try:
            tracking = float(raw_tracking)
        except (TypeError, ValueError) as exc:
            raise PsdExportError(
                f"导出设置 letterSpacing 需要数字，收到 {raw_tracking!r}",
                code="PSD_OPTIONS_INVALID",
            ) from exc
        if not math.isfinite(tracking) or tracking != int(tracking) or int(tracking) not in _VALID_TRACKING:
            raise PsdExportError(
                f"导出设置 letterSpacing 无效：{raw_tracking!r}（可选 0 | 25 | -25）",
                code="PSD_OPTIONS_INVALID",
            )
        out["letterSpacing"] = int(tracking)
    if "textDirection" in src:
        direction = str(src["textDirection"] or "").strip().lower()
        if direction not in _VALID_DIRECTIONS:
            raise PsdExportError(
                f"导出设置 textDirection 无效：{src['textDirection']!r}"
                f"（可选 {'|'.join(_VALID_DIRECTIONS)}）",
                code="PSD_OPTIONS_INVALID",
            )
        out["textDirection"] = direction
    if "textColor" in src:
        out["textColor"] = _options_hex_color(src["textColor"])
    if "antiAlias" in src:
        aa = _options_number(src["antiAlias"], "antiAlias", 0, 5)
        if aa != int(aa):
            raise PsdExportError(
                f"导出设置 antiAlias 需要 0..5 的整数，收到 {src['antiAlias']!r}",
                code="PSD_OPTIONS_INVALID",
            )
        out["antiAlias"] = int(aa)
    if "ppi" in src:
        out["ppi"] = _options_number(src["ppi"], "ppi", 0, 2400)
    if "textReplace" in src:
        out["textReplace"] = str(src["textReplace"] or "")
    if "fontMode" in src:
        mode = str(src["fontMode"] or "").strip().lower()
        if mode not in _VALID_FONT_MODES:
            raise PsdExportError(
                f"导出设置 fontMode 无效：{src['fontMode']!r}"
                f"（可选 {'|'.join(_VALID_FONT_MODES)}）",
                code="PSD_OPTIONS_INVALID",
            )
        out["fontMode"] = mode
    if "dialogOverlayLabelGroups" in src:
        out["dialogOverlayLabelGroups"] = str(
            src["dialogOverlayLabelGroups"] or ""
        ).strip()
    if "autoWhitenGroups" in src:
        out["autoWhitenGroups"] = str(src["autoWhitenGroups"] or "").strip()
    if "dialogOverlayTolerance" in src:
        out["dialogOverlayTolerance"] = int(
            _options_number(src["dialogOverlayTolerance"], "whitenTolerance", 0, 255)
        )
    # ---- task-306：安全涂白（autoWhiten）----
    # 迁移：显式 autoWhiten 优先；旧请求没有 autoWhiten 时，autoWhitenGroups / dialogOverlayLabelGroups
    # 非空 → autoWhiten=true（保留旧分组串），旧行为切到新安全算法（--overlay-groups 仍兼容）。
    explicit_auto = "autoWhiten" in src
    if explicit_auto:
        out["autoWhiten"] = _options_bool(src["autoWhiten"], "autoWhiten")
    else:
        out["autoWhiten"] = bool(out["autoWhitenGroups"] or out["dialogOverlayLabelGroups"])
    groups_eff = out["autoWhitenGroups"] or out["dialogOverlayLabelGroups"] or ""
    if out["autoWhiten"]:
        if not groups_eff:
            groups_eff = "框内"
        out["autoWhitenGroups"] = groups_eff
        out["dialogOverlayLabelGroups"] = groups_eff  # 旧字段镜像（manifest/兼容）
    if "whitenAlgorithm" in src:
        algo = str(src["whitenAlgorithm"] or "").strip().lower()
        if algo not in _VALID_WHITEN_ALGOS:
            raise PsdExportError(
                f"导出设置 whitenAlgorithm 无效：{src['whitenAlgorithm']!r}"
                f"（可选 {'|'.join(_VALID_WHITEN_ALGOS)}）",
                code="PSD_OPTIONS_INVALID",
            )
        out["whitenAlgorithm"] = algo
    if "whitenFill" in src:
        fill = str(src["whitenFill"] or "").strip().lower()
        if fill not in _VALID_WHITEN_FILLS:
            raise PsdExportError(
                f"导出设置 whitenFill 无效：{src['whitenFill']!r}"
                f"（可选 {'|'.join(_VALID_WHITEN_FILLS)}）",
                code="PSD_OPTIONS_INVALID",
            )
        out["whitenFill"] = fill
    if "whitenLayerMode" in src:
        raw_mode = str(src["whitenLayerMode"] or "").strip()
        mode_key = raw_mode.lower().replace("-", "").replace("_", "").replace(" ", "")
        mode_map = {
            "singlegroup": "singleGroup", "single": "singleGroup", "group": "singleGroup", "all": "singleGroup",
            "perbox": "perBox", "box": "perBox", "each": "perBox",
        }
        if mode_key not in mode_map:
            raise PsdExportError(
                f"导出设置 whitenLayerMode 无效：{raw_mode!r}"
                f"（可选 {'|'.join(_VALID_WHITEN_LAYER_MODES)}）",
                code="PSD_OPTIONS_INVALID",
            )
        out["whitenLayerMode"] = mode_map[mode_key]
    if "whitenContract" in src:
        out["whitenContract"] = _options_number(src["whitenContract"], "whitenContract", 0, 50)
    if "whitenSeedPad" in src:
        seed_pad = _options_number(src["whitenSeedPad"], "whitenSeedPad", 0, 64)
        if seed_pad != int(seed_pad):
            raise PsdExportError(
                f"导出设置 whitenSeedPad 需要 0..64 的整数，收到 {src['whitenSeedPad']!r}",
                code="PSD_OPTIONS_INVALID",
            )
        out["whitenSeedPad"] = int(seed_pad)
    if "whitenExperimental" in src:
        out["whitenExperimental"] = _options_bool(src["whitenExperimental"], "whitenExperimental")
    if "whitenSolidBg" in src:
        out["whitenSolidBg"] = _options_bool(src["whitenSolidBg"], "whitenSolidBg")
    if "whitenTextureAuto" in src:
        out["whitenTextureAuto"] = _options_bool(src["whitenTextureAuto"], "whitenTextureAuto")
    if "whitenAutoOutside" in src:
        out["whitenAutoOutside"] = _options_auto_bool(src["whitenAutoOutside"], "whitenAutoOutside")
    # R26（task-98）：导出浏览图层管理相关导出设置（与 autoWhiten 独立）
    # R38：三态 whitenOverlayExportMode 优先；缺省时由旧 whitenExportAll 推导（true→allWithVisibility，false→visibleOnly）。
    # 归一后 whitenExportAll 与三态同步（true = 包含隐藏层；false = 只导出可见层），供旧字段消费者/manifest 使用。
    legacy_export_all: bool | None = None
    if "whitenExportAll" in src:
        legacy_export_all = _options_bool(src["whitenExportAll"], "whitenExportAll")
        out["whitenExportAll"] = legacy_export_all
    if "whitenOverlayExportMode" in src:
        raw_overlay_mode = str(src["whitenOverlayExportMode"] or "").strip()
        overlay_mode_key = (
            raw_overlay_mode.lower().replace("-", "").replace("_", "").replace(" ", "")
        )
        overlay_mode_map = {
            "all": "all",
            "allwithvisibility": "allWithVisibility",
            "withvisibility": "allWithVisibility",
            "allvisible": "allWithVisibility",
            "visibleonly": "visibleOnly",
            "visible": "visibleOnly",
            "onlyvisible": "visibleOnly",
        }
        if overlay_mode_key not in overlay_mode_map:
            raise PsdExportError(
                f"导出设置 whitenOverlayExportMode 无效：{raw_overlay_mode!r}"
                f"（可选 {'|'.join(_VALID_WHITEN_OVERLAY_EXPORT_MODES)}）",
                code="PSD_OPTIONS_INVALID",
            )
        overlay_mode = overlay_mode_map[overlay_mode_key]
        out["whitenOverlayExportMode"] = overlay_mode
        out["whitenExportAll"] = overlay_mode != "visibleOnly"
    elif legacy_export_all is not None:
        out["whitenOverlayExportMode"] = (
            "allWithVisibility" if legacy_export_all else "visibleOnly"
        )
    if "whitenGenerativeAuto" in src:
        out["whitenGenerativeAuto"] = _options_bool(
            src["whitenGenerativeAuto"], "whitenGenerativeAuto"
        )
    if "noLayerGroup" in src:
        out["noLayerGroup"] = _options_bool(src["noLayerGroup"], "noLayerGroup")
    if "outputLabelIndex" in src:
        out["outputLabelIndex"] = _options_bool(src["outputLabelIndex"], "outputLabelIndex")
    if "rasterText" in src:
        out["rasterText"] = _options_bool(src["rasterText"], "rasterText")
    return out


def _num_text(value: float) -> str:
    number = float(value)
    if number == int(number):
        return str(int(number))
    return repr(number)


def build_psd_cli_args(options: Mapping[str, Any] | None) -> list[str]:
    """归一化后的 `export_options` → psd-studio CLI 追加参数。

    **只传非默认值**（与不传 export_options 的旧行为逐项等价）；选项名对齐
    `psd-studio/cli.mjs` 的 flags：
    font→`--font`、fontSize→`--font-size`、textLeading→`--leading`、
    letterSpacing（task-287）→`--tracking`、textDirection→`--direction`、
    textColor→`--color`、antiAlias→`--antialias`、ppi→`--ppi`、textReplace→`--replace`、
    fontMode→`--font-mode`、
    （task-306）autoWhiten→`--auto-whiten`、autoWhitenGroups→`--whiten-range`、
    whitenAlgorithm→`--whiten-algo`（bubble|text|hybrid）、whitenFill→`--whiten-fill`、
    whitenLayerMode→`--whiten-mode`、whitenContract→`--whiten-contract`、
    whitenSeedPad→`--whiten-seed-pad`、dialogOverlayTolerance→`--overlay-tolerance`、
    whitenSolidBg=false→`--no-whiten-solid-bg`（默认 true 与 psd-studio 默认一致，不传参）、
    whitenExperimental→`--whiten-experimental`、
    whitenTextureAuto=false（R25；默认 true 与 psd-studio 默认一致，不传参）→`--no-whiten-texture-auto`、
    whitenAutoOutside（R25 追加；默认 None=auto 不传参）：True→`--whiten-auto-outside`、False→`--no-whiten-auto-outside`、
    whitenExportAll=false（R26；默认 true 不传参）→`--no-whiten-export-all`（本页有 whiten state 时生效；无 state 页行为不变）、
    whitenOverlayExportMode（R38；默认 allWithVisibility 不传参）：all→`--whiten-overlay-export-mode all`、
    visibleOnly→`--whiten-overlay-export-mode visibleOnly`（同时保留旧 `--no-whiten-export-all` 镜像；allWithVisibility 不传）、
    whitenGenerativeAuto（R26；只记录在 manifest，不传给 psd-studio——生成式由导出浏览/前端触发）、
    noLayerGroup→`--no-layer-group`、
    outputLabelIndex→`--index`。
    `textDirection=keep`（task-287 起 = 跟随项目：psd-studio 逐框按 bbox 像素宽高判定）是默认值
    → 不传 `--direction`（psd-studio 默认同样 keep）。

    ⚠️ `rasterText=false` 没有对应 CLI 开关（psd-studio CLI 不支持关闭文字光栅）→ 客户端 PSD
    始终写预渲染 bitmap；该字段只被记录/校验，并在 manifest 里如实写生效值（true）。

    Round23/Round38：`whitenAlgorithm=hybrid` 由 psd-studio 走混合引擎，每个接受框输出独立涂白层
    （整泡 hybrid-b / 仅文字 hybrid-a/n，不跨框合并），处理框内+框外全部目标；`whitenLayerMode` 对 hybrid
    同样生效（singleGroup=涂白组内按框子组；perBox=框内/框外下每框子组 涂白+文字；多语言/noLayerGroup/
    whiten state 时回退/固定并 warning）。Safe-only 的 whitenFill / whitenExperimental / whitenSolidBg /
    whitenTextureAuto / whitenAutoOutside 等仍按既有规则传参，但 hybrid 引擎不读取它们。
    """
    opts = normalize_psd_export_options(options)
    args: list[str] = []
    if opts["font"]:
        args += ["--font", opts["font"]]
    if opts["fontSize"] > 0:
        args += ["--font-size", _num_text(opts["fontSize"])]
    if opts["textLeading"] != _EXPORT_OPTION_DEFAULTS["textLeading"]:
        args += ["--leading", _num_text(opts["textLeading"])]
    if opts["letterSpacing"] != _EXPORT_OPTION_DEFAULTS["letterSpacing"]:
        # task-287：字距 → psd-studio `--tracking <n>`（PS tracking 1/1000 em）
        args += ["--tracking", _num_text(opts["letterSpacing"])]
    if opts["textDirection"] != _EXPORT_OPTION_DEFAULTS["textDirection"]:
        args += ["--direction", opts["textDirection"]]
    if opts["textColor"].lower() != _EXPORT_OPTION_DEFAULTS["textColor"]:
        args += ["--color", opts["textColor"]]
    if opts["antiAlias"] != _EXPORT_OPTION_DEFAULTS["antiAlias"]:
        args += ["--antialias", str(opts["antiAlias"])]
    if opts["ppi"] > 0:
        args += ["--ppi", _num_text(opts["ppi"])]
    if opts["textReplace"]:
        args += ["--replace", opts["textReplace"]]
    if opts["fontMode"] != _EXPORT_OPTION_DEFAULTS["fontMode"]:
        args += ["--font-mode", opts["fontMode"]]
    # task-306：安全涂白。旧请求（dialogOverlayLabelGroups 非空且无 autoWhiten）已在 normalize
    # 迁移为 autoWhiten=true + autoWhitenGroups；这里统一走新 CLI（--overlay-groups 仍被 CLI 兼容）。
    if opts["autoWhiten"]:
        args += ["--auto-whiten"]
        whiten_groups = opts["autoWhitenGroups"] or opts["dialogOverlayLabelGroups"]
        if whiten_groups and whiten_groups != "框内":
            args += ["--whiten-range", whiten_groups]
        if opts["whitenAlgorithm"] != _EXPORT_OPTION_DEFAULTS["whitenAlgorithm"]:
            args += ["--whiten-algo", opts["whitenAlgorithm"]]
        if opts["whitenFill"] != _EXPORT_OPTION_DEFAULTS["whitenFill"]:
            args += ["--whiten-fill", opts["whitenFill"]]
        if opts["whitenLayerMode"] != _EXPORT_OPTION_DEFAULTS["whitenLayerMode"]:
            args += ["--whiten-mode", opts["whitenLayerMode"]]
        if opts["whitenContract"] != _EXPORT_OPTION_DEFAULTS["whitenContract"]:
            args += ["--whiten-contract", _num_text(opts["whitenContract"])]
        if opts["whitenSeedPad"] != _EXPORT_OPTION_DEFAULTS["whitenSeedPad"]:
            args += ["--whiten-seed-pad", str(int(opts["whitenSeedPad"]))]
        # R19：纯色底涂白默认 true（= psd-studio 默认）；仅显式关闭时传 --no-whiten-solid-bg。
        if not opts["whitenSolidBg"]:
            args += ["--no-whiten-solid-bg"]
        # R25：网点/半透明框自动修复默认 true（= psd-studio 默认）；仅显式关闭时传 --no-whiten-texture-auto。
        if not opts["whitenTextureAuto"]:
            args += ["--no-whiten-texture-auto"]
        if opts["whitenExperimental"]:
            args += ["--whiten-experimental"]
        # R25 追加：框外自动注记（默认 None=auto 不传参；显式 true/false 才传开关）
        if opts["whitenAutoOutside"] is True:
            args += ["--whiten-auto-outside"]
        elif opts["whitenAutoOutside"] is False:
            args += ["--no-whiten-auto-outside"]
    # R26/R38：导出叠加层三态（默认 allWithVisibility = psd-studio 默认，不传参）。
    # all → --whiten-overlay-export-mode all（全部叠加层但忽略隐藏状态，全部按可见写入）；
    # visibleOnly → --whiten-overlay-export-mode visibleOnly（并保留旧 --no-whiten-export-all 镜像）。
    # 本页存在 whiten state 时 psd-studio 按 state 决定顺序/可见性（含 hidden 层）；无 state 页面行为不变。
    overlay_export_mode = opts.get("whitenOverlayExportMode", "allWithVisibility")
    if overlay_export_mode in ("all", "visibleOnly"):
        args += ["--whiten-overlay-export-mode", overlay_export_mode]
    if not opts["whitenExportAll"]:
        args += ["--no-whiten-export-all"]
    if opts["dialogOverlayTolerance"] != _EXPORT_OPTION_DEFAULTS["dialogOverlayTolerance"]:
        args += ["--overlay-tolerance", str(int(opts["dialogOverlayTolerance"]))]
    if opts["noLayerGroup"]:
        args += ["--no-layer-group"]
    if opts["outputLabelIndex"]:
        args += ["--index"]
    return args


def _run_cli(
    env: PsdEnv,
    input_zip: Path,
    out_dir: Path,
    language: str,
    timeout_s: float,
    extra_args: Sequence[str] | None = None,
    lang_flag: str = "--lang",
) -> _CliResult:
    """起 `node cli.mjs <zip> --out <dir> --lang <code> [设置参数…] --json`（捕获输出 / 超时杀进程树）。

    task-287：多语言时 `lang_flag="--languages"`、`extra_args` 以 `--languages a,b` 开头
    （多语言走 `--languages`，不再传 `--lang`）。
    """
    command = [
        *_node_command(env),
        str(env.cli),
        str(input_zip),
        "--out",
        str(out_dir),
        *(extra_args or []),
        "--json",
    ]
    if lang_flag != "--languages" and language:
        # 旧顺序：... --out <dir> --lang <code> [设置参数…] --json（测试断言此顺序）
        out_pos = command.index("--out")
        command[out_pos + 2 : out_pos + 2] = [lang_flag, language]
    kwargs: dict[str, Any] = {
        "cwd": str(env.studio_dir),
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if _CREATE_NO_WINDOW:
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    try:
        proc = subprocess.Popen(command, **kwargs)
    except OSError as exc:
        raise PsdToolUnavailable(
            f"无法启动 Node.js（{env.node}）：{exc}。"
            "请检查 MOEFLOW_PSD_NODE / config.toml [psd].node 是否指向可用的 node.exe"
        ) from exc
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        _kill_process_tree(proc)
        try:
            proc.communicate(timeout=10)
        except Exception:  # noqa: BLE001 - 已杀进程；残留输出不再重要
            pass
        raise PsdTimeoutError(
            f"PSD 生成超时（语言 {language}，超过 {timeout_s:g} 秒）。"
            "可在 <工作区>/config.toml 的 [psd].timeout_s 或环境变量 MOEFLOW_PSD_TIMEOUT_S "
            "调大超时后重试（页面多时生成较慢）；其它导出不受影响。"
        ) from exc
    return _CliResult(
        returncode=proc.returncode if proc.returncode is not None else -1,
        stdout=stdout or "",
        stderr=stderr or "",
    )


def _failure_detail(payload: dict[str, Any] | None, proc: _CliResult) -> str:
    """CLI 失败原因：payload.error → warnings → stderr/stdout 尾巴。"""
    if payload:
        error = str(payload.get("error") or "").strip()
        if error:
            return error
        warnings = payload.get("warnings") or []
        if warnings:
            return "; ".join(str(w) for w in warnings[:3])
    return _clip(proc.stderr or proc.stdout or "")


# ---------------------------------------------------------------------------
# 打包 ZIP（PSD/ + manifest.json + 说明.txt；与 psd-studio 网页版下载结构一致）
# ---------------------------------------------------------------------------
def _help_text(
    *,
    project_name: str,
    language: str,
    language_name: str,
    pages: int,
    generated_at: str,
) -> str:
    return "\r\n".join(
        [
            "MoeFlow · PSD 分层文件",
            "",
            f"项目：{project_name}",
            f"语言：{language_name}（{language}）",
            f"页数：{pages} 个 PSD",
            f"生成时间（UTC）：{generated_at}",
            "",
            "PSD/ 目录：每个图片页一个 .psd（原图作为背景图层，每个 LabelPlus 文本框对应一个可编辑文字图层）。",
            "manifest.json：页尺寸、文字图层数、所用字体、警告与耗时。",
            "",
            "提示：",
            "· 文字图层保留字体名；若本机未安装对应字体，Photoshop 会用替代字体显示，安装字体后重新打开即可。",
            "· 如页面缺图或文本框被跳过，请查看 manifest.json 的 warnings / skipped。",
            "· 本文件由客户端在本机调用 psd-studio 生成，未上传任何文件。",
            "",
        ]
    )


def _zip_entries(entries: Sequence[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buf.getvalue()


def _normalise_page_meta(item: Mapping[str, Any]) -> dict[str, Any]:
    overlay = item.get("overlay") or None
    overlay_info = overlay if isinstance(overlay, Mapping) else {}
    return {
        "width": item.get("width"),
        "height": item.get("height"),
        "textLayers": int(item.get("textLayers") or 0),
        "skippedLabels": int(item.get("skippedLabels") or 0),
        "fontsUsed": item.get("fontsUsed") or {},
        # task-306：涂白层/图层数/每框诊断（来自 psd-studio overlay 信息；旧输出无 → None）
        "layerCount": item.get("layerCount"),
        "overlay": overlay,
        # task-313：涂白预计算缓存命中/耗时（export-browser 预计算后导出复用）
        "whitenCacheHit": overlay_info.get("whitenCacheHit"),
        "whitenMs": overlay_info.get("whitenMs"),
        "whitenCacheKey": overlay_info.get("whitenCacheKey"),
        # R26（task-98）：导出浏览图层管理 state → PSD「涂白」组诊断（顺序/隐藏/生成式层数；无 state 时 None）
        "whitenState": overlay_info.get("whitenState"),
    }


# ---------------------------------------------------------------------------
# R26（task-98）：导出浏览图层管理 state / 生成式层 → psd-studio 导出计划
# ---------------------------------------------------------------------------
#: 导出浏览后端（export_browser.py）落盘契约（R26-C）：
#:   state        `<data_dir>/cache/export_browser/whiten-state/<project_id>/<file_id>.json`
#:                （信封：{schema, version, project_id, file_id, file_name, image_sha256, state:{...}}）
#:   generative   `<data_dir>/cache/export_browser/whiten-generative/<project_id>/<file_id>/manifest.json`
#:                + `layers/*.png`（path 相对页面目录；image.sha256 必须等于当前页原图 sha 才生效）
#: 这里只读；写入由后端负责。读取后整理成 psd-studio `--whiten-state-map` 计划：
#:   {version, projectId, pages: {<pageName>: {fileId, baseDir, state,
#:     generativeLayers:[{id, target_label_key, path(abs), ...}],
#:     hybridLayers:[{id, target_label_key, path(abs), ...}], hybridKey}}}
#: psd-studio 按 state.orderByTarget / 页面目标顺序 / 有效可见性导出「涂白」组
#: （Safe 层 + hybrid 方法层 + 生成式层）。R27：hybridLayers 来自 `whiten-hybrid/<key>/manifest.json`
#: （按原图 sha256 取最新 createdAt；缺缓存只 warning）。
_WHITEN_STATE_SCHEMA = "moeflow.whiten-state.v1"
_WHITEN_GENERATIVE_SCHEMA = "moeflow.whiten-generative.v1"
_WHITEN_STATE_MAX_BYTES = 4 * 1024 * 1024
_WHITEN_GENERATIVE_MANIFEST_MAX_BYTES = 16 * 1024 * 1024
_WHITEN_HYBRID_MANIFEST_MAX_BYTES = 16 * 1024 * 1024
#: R27：hybrid 方法层 → PSD 层名后缀（契约 §4.2）/ 类别（契约 §1.1）。
_HYBRID_LAYER_LABELS: dict[str, str] = {
    "b": "混合模式（整泡）",
    "a": "混合模式（仅文字）",
    "n": "混合模式（仅文字·非气泡）",
}


def _resolve_export_browser_dirs(
    whiten_cache_dir: str | Path | None,
    whiten_state_dir: str | Path | None = None,
    whiten_generative_dir: str | Path | None = None,
) -> tuple[Path | None, Path | None, Path | None]:
    """导出浏览缓存目录 → (whiten-state, whiten-generative, whiten-hybrid)。

    默认布局：`<data_dir>/cache/export_browser/{whiten, whiten-state, whiten-generative, whiten-hybrid}` 为兄弟目录；
    `whiten_cache_dir` 默认 = `<data_dir>/cache/export_browser/whiten`（api/exports.py 传入）。
    """
    root: Path | None = None
    if whiten_cache_dir:
        cache_path = Path(whiten_cache_dir)
        root = cache_path.parent if cache_path.name == "whiten" else cache_path
    state_dir = (
        Path(whiten_state_dir)
        if whiten_state_dir
        else (root / "whiten-state" if root is not None else None)
    )
    gen_dir = (
        Path(whiten_generative_dir)
        if whiten_generative_dir
        else (root / "whiten-generative" if root is not None else None)
    )
    hybrid_dir = root / "whiten-hybrid" if root is not None else None
    return state_dir, gen_dir, hybrid_dir


def _read_json_object(path: Path, max_bytes: int) -> dict[str, Any] | None:
    """读 JSON 对象（限制大小；损坏/非对象 → None）。"""
    try:
        if not path.is_file():
            return None
        if path.stat().st_size > max_bytes:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _zip_image_sha256_map(all_zip: bytes) -> dict[str, str]:
    """ALL 导出 zip 的 `images/<pageName>` → sha256（与 psd-studio 计算的原图 sha 同源）。"""
    out: dict[str, str] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(all_zip)) as archive:
            for name in archive.namelist():
                if not name.startswith("images/") or name.endswith("/"):
                    continue
                page_name = name[len("images/") :]
                if not page_name or page_name in out:
                    continue
                try:
                    out[page_name] = hashlib.sha256(archive.read(name)).hexdigest()
                except (OSError, zipfile.BadZipFile, KeyError):
                    continue
    except (OSError, zipfile.BadZipFile):
        return {}
    return out


def _resolve_page_layer_file(page_dir: Path, rel: str) -> Path | None:
    """页内层 PNG 路径（生成式 / hybrid；必须位于该页缓存目录内；缺失/越界 → None）。"""
    text = str(rel or "").strip().replace("\\", "/")
    if not text:
        return None
    try:
        base = page_dir.resolve()
        candidate = (base / text).resolve()
        candidate.relative_to(base)
    except (OSError, ValueError):
        return None
    return candidate if candidate.is_file() else None


def _state_page_name(
    envelope: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    page_shas: Mapping[str, str],
    gen_dir: Path | None,
    project_id: str,
    file_id: str,
) -> str:
    """把 state 文件映射到 ALL 导出里的页名（file_name → 生成式 manifest file_name → image_sha256 匹配）。"""
    for raw in (envelope.get("file_name"), state.get("file_name"), state.get("image_name")):
        name = str(raw or "").strip()
        if name and name in page_shas:
            return name
    if gen_dir is not None:
        manifest = _read_json_object(
            gen_dir / project_id / file_id / "manifest.json",
            _WHITEN_GENERATIVE_MANIFEST_MAX_BYTES,
        )
        if manifest:
            name = str(manifest.get("file_name") or "").strip()
            if name and name in page_shas:
                return name
    sha = str(envelope.get("image_sha256") or state.get("image_sha256") or "").strip().lower()
    if sha:
        matches = [name for name, value in page_shas.items() if value == sha]
        if len(matches) == 1:
            return matches[0]
    return ""


def _collect_generative_layers(
    *,
    project_id: str,
    file_id: str,
    page_name: str,
    page_sha: str,
    gen_dir: Path | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """读该页生成式层 manifest → 计划条目（缺文件/过期 manifest 只警告；不重跑生成式算法）。"""
    layers: list[dict[str, Any]] = []
    warnings: list[str] = []
    if gen_dir is None:
        return layers, warnings
    page_dir = gen_dir / project_id / file_id
    manifest = _read_json_object(
        page_dir / "manifest.json", _WHITEN_GENERATIVE_MANIFEST_MAX_BYTES
    )
    if manifest is None:
        return layers, warnings
    schema = str(manifest.get("schema") or "").strip()
    if schema and schema != _WHITEN_GENERATIVE_SCHEMA:
        warnings.append(f"生成式层：{page_name} 的 manifest schema 不认识（{schema}），已忽略")
        return layers, warnings
    for field, expected in (("project_id", project_id), ("file_id", file_id)):
        got = str(manifest.get(field) or "").strip()
        if got and got != expected:
            warnings.append(f"生成式层：{page_name} 的 manifest {field}={got} 与当前页不一致，已忽略")
            return layers, warnings
    image = manifest.get("image") if isinstance(manifest.get("image"), Mapping) else {}
    manifest_sha = str(
        image.get("sha256") or manifest.get("image_sha256") or ""
    ).strip().lower()
    # R26-C：image.sha256 必须等于当前页原图 sha 才生效；不等 → stale，忽略整份 manifest。
    if not manifest_sha or not page_sha or manifest_sha != page_sha:
        warnings.append(
            f"生成式层：{page_name} 的 manifest 原图 sha256 与当前页不一致（stale），已忽略"
        )
        return layers, warnings
    raw_layers = manifest.get("layers")
    if not isinstance(raw_layers, list):
        return layers, warnings
    seen: set[str] = set()
    for rec in raw_layers:
        if not isinstance(rec, Mapping):
            continue
        gid = str(rec.get("id") or "").strip()
        if not gid:
            warnings.append(f"生成式层：{page_name} 有一条记录缺少 id，已跳过")
            continue
        if gid in seen:
            continue
        rel_path = str(rec.get("path") or "").strip()
        resolved = _resolve_page_layer_file(page_dir, rel_path)
        if resolved is None:
            warnings.append(
                f"生成式层：{page_name} 的 {gid} 文件缺失或路径非法（{rel_path or '空'}），已跳过"
            )
            continue
        target = str(
            rec.get("target_label_key") or rec.get("label_key") or ""
        ).strip()
        if not target and gid.startswith("gen:"):
            target = gid[4:].split(":", 1)[0]
        item: dict[str, Any] = {
            "id": gid,
            "target_label_key": target,
            "path": str(resolved),
        }
        for key in ("left", "top", "width", "height", "index", "name", "model"):
            value = rec.get(key)
            if key in ("left", "top", "width", "height", "index"):
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                ):
                    item[key] = value
            elif isinstance(value, str) and value.strip():
                item[key] = value.strip()
        # 兜底：只有 bbox 时推导 left/top/width/height（C 契约里 left/top 已给；兼容旧/手写 manifest）
        bbox = rec.get("bbox")
        numbers: list[float] = []
        if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
            numbers = [
                float(v)
                for v in bbox[:4]
                if isinstance(v, (int, float))
                and not isinstance(v, bool)
                and math.isfinite(float(v))
            ]
        elif isinstance(bbox, Mapping):
            for keys in (("left", "top", "right", "bottom"), ("x0", "y0", "x1", "y1"), ("l", "t", "r", "b")):
                values = [bbox.get(k) for k in keys]
                if all(
                    isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
                    for v in values
                ):
                    numbers = [float(v) for v in values]
                    break
        if len(numbers) == 4:
            x0, y0, x1, y1 = numbers
            item.setdefault("left", x0)
            item.setdefault("top", y0)
            if x1 > x0:
                item.setdefault("width", x1 - x0)
            if y1 > y0:
                item.setdefault("height", y1 - y0)
        seen.add(gid)
        layers.append(item)
    return layers, warnings


def _finite_number(value: Any) -> int | float | None:
    """有限数值（排除 bool / NaN / inf）；否则 None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(float(value)) else None


def _bbox_numbers(value: Any) -> list[int | float] | None:
    """bbox（[x0,y0,x1,y1] / {left,top,right,bottom} / {x0,y0,x1,y1}）→ 4 个数值。"""
    if isinstance(value, (list, tuple)) and len(value) >= 4:
        nums = [_finite_number(v) for v in value[:4]]
        if all(v is not None for v in nums):
            return [v for v in nums if v is not None]
    if isinstance(value, Mapping):
        for keys in (
            ("left", "top", "right", "bottom"),
            ("x0", "y0", "x1", "y1"),
            ("l", "t", "r", "b"),
        ):
            nums = [_finite_number(value.get(k)) for k in keys]
            if all(v is not None for v in nums):
                return [v for v in nums if v is not None]
    return None


def _hybrid_layer_kind(algorithm: Any, hybrid_kind: Any) -> str:
    """hybrid 算法/kind → 'a'|'b'|'n'（未知 → ''）。"""
    for raw in (algorithm, hybrid_kind):
        text = str(raw or "").strip().lower()
        if text in ("a", "b", "n"):
            return text
        if text.startswith("hybrid-"):
            suffix = text[len("hybrid-") :].strip()
            if suffix in ("a", "b", "n"):
                return suffix
    return ""


def _hybrid_layer_category(kind: str, rec: Mapping[str, Any]) -> str:
    """R27 契约 §1.1：hybrid-b → bubble；hybrid-a/hybrid-n → text。"""
    if kind == "b":
        return "bubble"
    if kind in ("a", "n"):
        return "text"
    category = str(rec.get("category") or "").strip().lower()
    if category in ("bubble", "text", "solid", "dot", "generative"):
        return category
    algorithm = str(rec.get("algorithm") or rec.get("method") or "").strip().lower()
    if algorithm.startswith("hybrid"):
        # 未知 hybrid 变体按仅文字类处理（与前端 whitenHybridLayerCategoryOf 一致），不误判成气泡。
        return "text"
    return "bubble"


def _hybrid_layer_index(
    rec: Mapping[str, Any], box: Mapping[str, Any], label_key: str, fallback: int
) -> int:
    """层序号（PS 层名 #NN）：manifest index → label_key 前缀 `N|分组` → 顺序号。"""
    for source in (rec, box):
        for key in ("index", "i"):
            num = _finite_number(source.get(key))
            if num is not None:
                return int(num)
    match = re.match(r"^(\d+)\|", label_key)
    if match:
        return int(match.group(1))
    return fallback


def _hybrid_layer_geometry(
    rec: Mapping[str, Any], box: Mapping[str, Any]
) -> dict[str, Any]:
    """hybrid 层几何：left/top/right/bottom/width/height + bbox（缺字段时由 bbox/width 推导）。"""

    def pick(key: str) -> int | float | None:
        value = _finite_number(rec.get(key))
        if value is None:
            value = _finite_number(box.get(key))
        return value

    left, top, right, bottom = pick("left"), pick("top"), pick("right"), pick("bottom")
    width, height = pick("width"), pick("height")
    bbox = _bbox_numbers(rec.get("bbox")) or _bbox_numbers(box.get("bbox"))
    if bbox:
        if left is None:
            left = bbox[0]
        if top is None:
            top = bbox[1]
        if right is None:
            right = bbox[2]
        if bottom is None:
            bottom = bbox[3]
    if width is None and left is not None and right is not None:
        width = right - left
    if height is None and top is not None and bottom is not None:
        height = bottom - top
    if right is None and left is not None and width is not None:
        right = left + width
    if bottom is None and top is not None and height is not None:
        bottom = top + height
    if left is None:
        left = 0
    if top is None:
        top = 0
    out: dict[str, Any] = {"left": left, "top": top}
    for key, value in (
        ("right", right),
        ("bottom", bottom),
        ("width", width),
        ("height", height),
    ):
        if value is not None:
            out[key] = value
    if right is not None and bottom is not None:
        out["bbox"] = {"x0": left, "y0": top, "x1": right, "y1": bottom}
    return out


def _parse_iso_timestamp(value: Any) -> float:
    """ISO 时间 → epoch 秒（解析失败 → 0.0）；用于选最新 hybrid 缓存。"""
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        # Python 3.11+ 的 fromisoformat 直接支持末尾 Z。
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def _iter_hybrid_manifests(hybrid_dir: Path):
    """枚举 `<hybrid_dir>/<key>/manifest.json`（跳过隐藏/越界目录与损坏 JSON）。"""
    try:
        root = hybrid_dir.resolve()
        entries = sorted(hybrid_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        try:
            entry.resolve().relative_to(root)
        except (OSError, ValueError):
            continue
        manifest = _read_json_object(
            entry / "manifest.json", _WHITEN_HYBRID_MANIFEST_MAX_BYTES
        )
        if manifest is None:
            continue
        yield entry, manifest


def _collect_hybrid_layers(
    *,
    project_id: str,
    file_id: str,
    page_name: str,
    page_sha: str,
    hybrid_dir: Path | None,
) -> tuple[list[dict[str, Any]], list[str], str]:
    """读取该页最新 hybrid 缓存（按原图 sha256 匹配）→ 计划 hybridLayers。

    - 优先同页匹配（projectId/fileId 与本页一致）的缓存；同页有多个时取 createdAt 最新
      （缺失 createdAt 时按 manifest mtime）；同页无匹配才回退到原图 sha 相同的其它页/无 ID 缓存，
      并在 warning 中说明（重复原图页不能误选另一页的方法层）；
    - 层 id = `hybrid:<label_key>`，层名 = `#NN 混合模式（整泡/仅文字/仅文字·非气泡）`；
    - 缺缓存 / stale / 层文件缺失只 warning，不失败。
    """
    layers: list[dict[str, Any]] = []
    warnings: list[str] = []
    if hybrid_dir is None or not hybrid_dir.is_dir():
        warnings.append(
            f"hybrid 层：{page_name} 没有匹配的 hybrid 缓存（whiten-hybrid/<key>/manifest.json），已跳过 hybrid 层"
        )
        return layers, warnings, ""
    candidates: list[dict[str, Any]] = []
    saw_manifest = False
    saw_hybrid_manifest = False
    for entry, manifest in _iter_hybrid_manifests(hybrid_dir):
        saw_manifest = True
        preview = manifest.get("previewAlgorithm")
        if not preview and isinstance(manifest.get("whiten"), Mapping):
            preview = manifest["whiten"].get("previewAlgorithm")
        preview_text = str(preview or "").strip().lower()
        cache_version = str(manifest.get("cacheVersion") or "").strip().lower()
        if (preview_text and preview_text != "hybrid") or (
            cache_version and not cache_version.startswith("whiten-hybrid")
        ):
            warnings.append(
                f"hybrid 层：{page_name} 的缓存 {entry.name} 不是 hybrid manifest"
                f"（previewAlgorithm={preview_text or '空'} / cacheVersion={cache_version or '空'}），已忽略"
            )
            continue
        saw_hybrid_manifest = True
        image = manifest.get("image") if isinstance(manifest.get("image"), Mapping) else {}
        manifest_sha = str(
            image.get("sha256") or manifest.get("image_sha256") or ""
        ).strip().lower()
        if not manifest_sha or not page_sha or manifest_sha != page_sha:
            continue
        manifest_project = str(
            manifest.get("projectId") or manifest.get("project_id") or ""
        ).strip()
        manifest_file = str(manifest.get("fileId") or manifest.get("file_id") or "").strip()
        ids_present = bool(manifest_project or manifest_file)
        ids_match = bool(
            ids_present
            and (not manifest_project or manifest_project == project_id)
            and (not manifest_file or manifest_file == file_id)
        )
        try:
            mtime = float((entry / "manifest.json").stat().st_mtime)
        except OSError:
            mtime = 0.0
        candidates.append(
            {
                "entry": entry,
                "manifest": manifest,
                "key": str(manifest.get("key") or entry.name).strip() or entry.name,
                "created": _parse_iso_timestamp(
                    manifest.get("createdAt") or manifest.get("created_at")
                ),
                "mtime": mtime,
                "idsMatch": ids_match,
            }
        )
    if not candidates:
        if not saw_manifest:
            warnings.append(
                f"hybrid 层：{page_name} 没有匹配的 hybrid 缓存（whiten-hybrid/<key>/manifest.json），已跳过 hybrid 层"
            )
        elif not saw_hybrid_manifest:
            warnings.append(
                f"hybrid 层：{page_name} 的 hybrid 缓存均不可用（非 hybrid manifest），已跳过 hybrid 层"
            )
        else:
            warnings.append(
                f"hybrid 层：{page_name} 的 hybrid 缓存原图 sha256 与当前页不一致（stale），已跳过 hybrid 层"
            )
        return layers, warnings, ""
    # Round38 修复：同页匹配（idsMatch）必须优先于时间；重复原图 sha 时旧排序
    # (created, mtime, idsMatch, key) 会让较早那页选中另一页的 hybrid 缓存。
    candidates.sort(
        key=lambda c: (c["idsMatch"], c["created"], c["mtime"], c["key"]), reverse=True
    )
    chosen = candidates[0]
    if not chosen["idsMatch"]:
        warnings.append(
            f"hybrid 层：{page_name} 没有同页匹配（project/file id）的 hybrid 缓存，"
            f"已回退选择原图 sha 相同的最新缓存 {chosen['key']}（可能来自其他页；建议重新预计算本页）"
        )
    entry_dir: Path = chosen["entry"]
    manifest: dict[str, Any] = chosen["manifest"]
    hybrid_key: str = chosen["key"]
    raw_layers = manifest.get("layers")
    if not isinstance(raw_layers, list):
        warnings.append(
            f"hybrid 层：{page_name} 的最新 hybrid 缓存 {hybrid_key} 缺少 layers 列表，已跳过 hybrid 层"
        )
        return layers, warnings, hybrid_key
    boxes = manifest.get("boxes") if isinstance(manifest.get("boxes"), list) else []
    box_by_layer: dict[str, Mapping[str, Any]] = {}
    box_by_label: dict[str, Mapping[str, Any]] = {}
    for box in boxes:
        if not isinstance(box, Mapping):
            continue
        box_layer = str(box.get("layer") or box.get("path") or "").strip().replace("\\", "/")
        if box_layer:
            box_by_layer[box_layer] = box
        box_label = str(box.get("label_key") or box.get("labelKey") or "").strip()
        if box_label:
            box_by_label[box_label] = box
    seen: set[str] = set()
    for seq, rec in enumerate(raw_layers, 1):
        if not isinstance(rec, Mapping):
            continue
        rel_path = str(rec.get("path") or rec.get("layer") or "").strip()
        box = box_by_layer.get(rel_path.replace("\\", "/")) or {}
        label_key = str(
            rec.get("label_key")
            or rec.get("labelKey")
            or rec.get("target_label_key")
            or rec.get("targetLabelKey")
            or ""
        ).strip()
        if not label_key:
            label_key = str(box.get("label_key") or box.get("labelKey") or "").strip()
        if not label_key:
            warnings.append(
                f"hybrid 层：{page_name} 第 {seq} 条记录缺少 label_key，已跳过"
            )
            continue
        if not box:
            box = box_by_label.get(label_key, {})
        if not rel_path:
            rel_path = str(box.get("layer") or box.get("path") or "").strip()
        resolved = _resolve_page_layer_file(entry_dir, rel_path)
        if resolved is None:
            warnings.append(
                f"hybrid 层：{page_name} 的 hybrid:{label_key} 文件缺失或路径非法（{rel_path or '空'}），已跳过"
            )
            continue
        lid = f"hybrid:{label_key}"
        if lid in seen:
            continue
        algorithm = str(
            rec.get("algorithm") or rec.get("method") or box.get("algorithm") or ""
        ).strip()
        hybrid_kind = _hybrid_layer_kind(
            algorithm,
            rec.get("hybridKind")
            or rec.get("hybrid_kind")
            or box.get("hybridKind")
            or box.get("hybrid_kind"),
        )
        fallback_raw = rec.get("fallback") if "fallback" in rec else box.get("fallback")
        fallback = (
            str(fallback_raw).strip()
            if isinstance(fallback_raw, str) and fallback_raw.strip()
            else None
        )
        index = _hybrid_layer_index(rec, box, label_key, len(layers) + 1)
        label_text = _HYBRID_LAYER_LABELS.get(hybrid_kind, "混合模式")
        name = f"#{index:02d} {label_text}"
        geometry = _hybrid_layer_geometry(rec, box)
        item: dict[str, Any] = {
            "id": lid,
            "target_label_key": label_key,
            "label_key": label_key,
            "path": str(resolved),
            "source": "hybrid",
            "engine": "hybrid",
            "method": algorithm or "hybrid",
            "algorithm": algorithm,
            "hybridKind": hybrid_kind or None,
            "category": _hybrid_layer_category(hybrid_kind, rec),
            "fallback": fallback,
            "label": label_text,
            "name": name,
            "index": index,
            "previewAlgorithm": "hybrid",
            **geometry,
        }
        group = str(rec.get("group") or box.get("group") or "").strip()
        if group:
            item["group"] = group
        for key in ("fill", "fillMode", "reason"):
            value = rec.get(key)
            if isinstance(value, str) and value.strip():
                item[key] = value.strip()
        for key in ("maskPx", "coverage"):
            value = _finite_number(rec.get(key))
            if value is not None:
                item[key] = value
        seen.add(lid)
        layers.append(item)
    if not layers:
        warnings.append(
            f"hybrid 层：{page_name} 的最新 hybrid 缓存 {hybrid_key} 没有可用的 layer 记录，已跳过 hybrid 层"
        )
    return layers, warnings, hybrid_key


def _collect_whiten_plan_pages(
    *,
    project_id: str,
    state_dir: Path | None,
    gen_dir: Path | None,
    hybrid_dir: Path | None = None,
    page_shas: Mapping[str, str],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """扫描 `<whiten-state>/<project_id>/*.json` → `--whiten-state-map` 的 pages（按页名）。

    R27：每页再读最新 hybrid 缓存 → `hybridLayers`（缺缓存只 warning）。
    """
    pages: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    if not project_id or state_dir is None:
        return pages, warnings
    project_state_dir = state_dir / project_id
    if not project_state_dir.is_dir():
        return pages, warnings
    for path in sorted(project_state_dir.glob("*.json")):
        file_id = path.stem
        envelope = _read_json_object(path, _WHITEN_STATE_MAX_BYTES)
        if envelope is None:
            warnings.append(f"whiten state：{path.name} 无法解析，已忽略")
            continue
        state = envelope.get("state")
        if not isinstance(state, Mapping):
            # 兼容裸 state（无信封；与 whiten_layers.read_whiten_state 同规则）
            if any(k in envelope for k in ("layers", "orderByTarget", "categories", "master")):
                state = envelope
            else:
                warnings.append(f"whiten state：{path.name} 缺少 state 信封字段，已忽略")
                continue
        page_name = _state_page_name(
            envelope,
            state,
            page_shas=page_shas,
            gen_dir=gen_dir,
            project_id=project_id,
            file_id=file_id,
        )
        if not page_name:
            # 不属于本次导出（如按章节导出）或无法映射 → 跳过；不是错误。
            continue
        if page_name in pages:
            warnings.append(
                f"whiten state：{page_name} 有多个 state 文件，已采用 {pages[page_name]['fileId']}（忽略 {file_id}）"
            )
            continue
        page_sha = str(page_shas.get(page_name) or "")
        env_sha = str(envelope.get("image_sha256") or "").strip().lower()
        # R26-C：state image_sha256 与当前页原图不一致 → 忽略 state（按默认顺序/全部可见导出）。
        if env_sha and page_sha and env_sha != page_sha:
            warnings.append(
                f"whiten state：{page_name} 的 state 原图 sha256 与当前页不一致（stale），已忽略（按默认导出）"
            )
            continue
        gen_layers, gen_warnings = _collect_generative_layers(
            project_id=project_id,
            file_id=file_id,
            page_name=page_name,
            page_sha=page_sha,
            gen_dir=gen_dir,
        )
        warnings.extend(gen_warnings)
        hybrid_layers, hybrid_warnings, hybrid_key = _collect_hybrid_layers(
            project_id=project_id,
            file_id=file_id,
            page_name=page_name,
            page_sha=page_sha,
            hybrid_dir=hybrid_dir,
        )
        warnings.extend(hybrid_warnings)
        pages[page_name] = {
            "fileId": file_id,
            "fileName": page_name,
            "baseDir": str(gen_dir / project_id / file_id) if gen_dir is not None else "",
            "state": dict(state),
            "generativeLayers": gen_layers,
            "hybridLayers": hybrid_layers,
            "hybridKey": hybrid_key,
        }
    return pages, warnings


def build_psd_export(
    *,
    all_zip: bytes,
    language: str | Sequence[str],
    language_name: str | None = None,
    project: Mapping[str, Any] | None = None,
    output_id: str = "",
    env: PsdEnv,
    options: Mapping[str, Any] | None = None,
    whiten_cache_dir: str | Path | None = None,
    whiten_state_dir: str | Path | None = None,
    whiten_generative_dir: str | Path | None = None,
    chapter_name: str | None = None,
    languages: Sequence[str] | None = None,
    language_names: Mapping[str, str] | None = None,
) -> exporting.ExportResult:
    """调 psd-studio CLI 把 ALL 导出 ZIP 变成「每页 PSD 的 ZIP」。

    参数：
    * `all_zip`：`exporting.build_export(OUTPUT_TYPE_ALL, ...)` 的字节（已含 images/ +
      translations/<code>.txt + <code>.fonts.txt + project.json）
    * `language`：单个目标语言 code（旧调用方式；= CLI `--lang`，每页 PSD 旧结构）
      或（task-287）语言 code 列表（≥2 时多语言：一份 PSD 每语言一个顶层大组）
    * `languages`（task-287）：语言 code 列表（优先于 `language` 列表；缺省 = [language]）
    * `language_names`（可选）：`code → 显示名`（manifest / 文件名用）
    * `project`：`{pid, name, ...}`（写 manifest / 下载文件名）
    * `env`：`resolve_psd_env()` 的结果（Node + psd-studio + 超时）
    * `options`（task-274）：前端「导出设置」`export_options`（camelCase/snake_case 均可）。
      不传 / None → psd-studio CLI 默认值（与 task-231 完全一致）；提供时转成 CLI 参数
      （`build_psd_cli_args`）并把**实际生效值**写进 manifest.options。
    * `chapter_name`（task-287）：按章节导出时的章节显示名 → 下载文件名带章节名
       （`<项目> - <章节> - PSD.zip`）；None = 整本（旧命名不变）。
    * `whiten_cache_dir`（task-313）：Safe 涂白预计算缓存根（`<data_dir>/cache/export_browser/whiten`）。
    * `whiten_state_dir` / `whiten_generative_dir`（R26 / task-98）：导出浏览图层管理 state 与生成式层
       目录；缺省 = `whiten_cache_dir` 的兄弟目录 `whiten-state` / `whiten-generative`。存在 state 的页
        按 state 导出「涂白」组（Safe 已生成层 + 生成式层；顺序/可见性/全量导出），无 state 的页行为不变。
        R27（task-101）：hybrid 方法层固定从 `whiten_cache_dir` 的兄弟目录 `whiten-hybrid` 读取
       （按原图 sha256 取最新缓存；缺缓存只 warning）。

    task-287：目标语言多选 → **一份** PSD ZIP（每页一个 PSD，每语言一个顶层大组）；
    单语言 → 旧结构（每页 PSD：bg → 框内 → 框外）；下载名始终 `<项目> - PSD.zip`
    （按章节：`<项目> - <章节> - PSD.zip`）。

    失败：`PsdTimeoutError` / `PsdGenerationError` / `PsdToolUnavailable`（都是
    `PsdExportError`；API 层映射为 422 + 中文 message）；非法 export_options →
    `PsdExportError(code="PSD_OPTIONS_INVALID")`（422）。
    """
    project = project or {}
    project_name = str(project.get("name") or "")
    # ---- 语言列表归一：languages 参数 > language 列表 > [language] ----
    raw_langs: list[str] = []
    if languages is not None:
        raw_langs = [str(c).strip() for c in languages if str(c or "").strip()]
    elif isinstance(language, (list, tuple)):
        raw_langs = [str(c).strip() for c in language if str(c or "").strip()]
    elif language:
        raw_langs = [str(language).strip()]
    # 去重保序
    lang_codes: list[str] = []
    for c in raw_langs:
        if c and c not in lang_codes:
            lang_codes.append(c)
    names = dict(language_names or {})
    multi = len(lang_codes) >= 2
    lang_label = language_name or (
        "、".join(names.get(c, c) for c in lang_codes) if lang_codes else ""
    )
    if multi and lang_label in (language_names or {}).values():
        # 多语言时调用方可能只传了首语言显示名 → 统一用「、」连接的全部语言名
        lang_label = "、".join(names.get(c, c) for c in lang_codes)
    started = time.perf_counter()
    # 先校验/归一（非法设置在起 CLI 前就 422，不白白跑一遍）
    effective_options = normalize_psd_export_options(options)
    extra_args = build_psd_cli_args(options)
    # R26（task-98）：读导出浏览 whiten state / 生成式层 → `--whiten-state-map` 计划。
    # R27（task-101）：同时读该页最新 hybrid 缓存 → 计划 hybridLayers（缺缓存只 warning）。
    # 只读；无 state 目录 / 无 state 文件 → 不传参，导出行为与旧版逐项一致。
    state_dir, gen_dir, hybrid_dir = _resolve_export_browser_dirs(
        whiten_cache_dir, whiten_state_dir, whiten_generative_dir
    )
    whiten_plan_pages: dict[str, dict[str, Any]] = {}
    whiten_plan_warnings: list[str] = []
    if state_dir is not None and state_dir.is_dir():
        page_shas = _zip_image_sha256_map(all_zip)
        if page_shas:
            whiten_plan_pages, whiten_plan_warnings = _collect_whiten_plan_pages(
                project_id=str(project.get("pid") or ""),
                state_dir=state_dir,
                gen_dir=gen_dir,
                hybrid_dir=hybrid_dir,
                page_shas=page_shas,
            )
    # 有 state 的页即使 autoWhiten=false 也把缓存目录给 psd-studio（复用已生成的 Safe 缓存层；不现算）。
    if whiten_cache_dir and (effective_options.get("autoWhiten") or whiten_plan_pages):
        extra_args = [*extra_args, "--whiten-cache-dir", str(whiten_cache_dir)]
    if multi:
        extra_args = ["--languages", ",".join(lang_codes), *extra_args]

    with tempfile.TemporaryDirectory(prefix="moeflow-psd-") as tmp:
        tmp_dir = Path(tmp)
        input_zip = tmp_dir / "project.zip"
        input_zip.write_bytes(all_zip)
        out_dir = tmp_dir / "psd"
        out_dir.mkdir(parents=True, exist_ok=True)
        if whiten_plan_pages:
            plan_path = tmp_dir / "whiten-state-plan.json"
            plan_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "projectId": str(project.get("pid") or ""),
                        "pages": whiten_plan_pages,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            extra_args = [*extra_args, "--whiten-state-map", str(plan_path)]

        cli_lang_arg = (
            "--languages" if multi else "--lang"
        )
        proc = _run_cli(
            env,
            input_zip,
            out_dir,
            lang_codes[0] if lang_codes else "",
            env.timeout_s,
            extra_args=extra_args,
            lang_flag=cli_lang_arg,
        )
        payload = _parse_cli_json(proc.stdout or "")

        if payload is None:
            detail = _failure_detail(None, proc)
            raise PsdGenerationError(
                f"psd-studio 执行失败（语言 {language}，退出码 {proc.returncode}）："
                f"{detail or '没有输出可解析的结果'}（psd-studio 需要 Node.js 18+；"
                "可先运行 `node cli.mjs --version` 检查）"
            )
        first_lang = lang_codes[0] if lang_codes else str(language)
        cli_language = str(payload.get("language") or first_lang)
        # 先校验语言（含旧版 CLI 失败时没回 language / LANG_NOT_FOUND 的情况），再判失败
        if proc.returncode != 0 or not payload.get("ok"):
            detail = _failure_detail(payload, proc)
            # 「旧 psd-studio 选错语言」的可判定信号：
            #   * CLI 明确回 code=LANG_NOT_FOUND（新 CLI 的 --lang 找不到）→ 也是选错语言提示
            #   * 旧版 CLI 失败时只回 {ok:false, error}（无 code / 无 language）且 error 提到语言
            err_text = str(detail or "")
            lang_like_error = "LANG_NOT_FOUND" in err_text or "找不到语言" in err_text or "language" in err_text.lower() or "lang" in err_text.lower()
            no_code = not payload.get("code") or payload.get("code") in ("PSD_GENERATION_FAILED", None)
            lang_mismatch_failure = (
                not multi
                and (
                    payload.get("code") == "LANG_NOT_FOUND"
                    or (proc.returncode != 0 and no_code and lang_like_error)
                )
            )
            if lang_mismatch_failure:
                # 旧 psd-studio 的 CLI：--lang 传不到 generatePages → 选了 project.json 的语言（LANG_NOT_FOUND）
                raise PsdGenerationError(
                    "psd-studio 选用了错误的语言："
                    f"请求 {first_lang}（实际 {cli_language}）。"
                    "请确认 psd-studio 的 CLI 支持 --lang（需含 cli.mjs buildOptions: o.lang = flags.lang "
                    "的修复；旧版生成模式会忽略 --lang）；其它导出不受影响。"
                )
            raise PsdGenerationError(
                f"psd-studio 未生成 PSD（语言 {first_lang}，退出码 {proc.returncode}）："
                f"{detail or '未知原因'}"
            )
        if multi:
            # 多语言：校验 CLI 回写的实际合并语言列表（防旧 psd-studio 忽略 --languages 静默只导一个语言）
            actual_langs = [str(c) for c in (payload.get("languages") or [])]
            if actual_langs != lang_codes:
                raise PsdGenerationError(
                    f"psd-studio 多语言导出未按请求合并语言：请求 {lang_codes}，实际 {actual_langs or '(单语言/旧版)'}。"
                    "请确认 psd-studio 支持 --languages（多个语言合并到一份 PSD、每语言一个顶层大组）。"
                )
        elif cli_language != first_lang:
            # 防静默错语言：psd-studio 1.0.0 的 CLI 曾漏把 --lang 传进 generatePages（生成模式
            # 会回退到 project.json 的第一个语言）。宁可失败也不要把「简中译文」写进「繁中」PSD。
            raise PsdGenerationError(
                f"psd-studio 选用了错误的语言：请求 {first_lang}，实际 {cli_language}。"
                "请确认 psd-studio 的 CLI 支持 --lang（需含 cli.mjs buildOptions: o.lang = flags.lang "
                "的修复；旧版生成模式会忽略 --lang）；其它导出不受影响。"
            )
        raw_outputs = payload.get("outputs") or payload.get("pages") or []
        raw_outputs = [item for item in raw_outputs if isinstance(item, Mapping)]
        by_name: dict[str, Mapping[str, Any]] = {}
        ordered_names: list[str] = []
        for item in raw_outputs:
            name = str(item.get("file") or "").strip()
            if not name:
                continue
            # 只接收 out_dir 下的普通文件名（不接受子目录 / 路径穿越）
            if Path(name).name != name or not name.lower().endswith(".psd"):
                continue
            if name not in by_name:
                ordered_names.append(name)
            by_name[name] = item

        # 兜底：CLI 的 outputs 丢了但文件确实在 → 按文件名排序
        if not ordered_names:
            ordered_names = sorted(p.name for p in out_dir.glob("*.psd"))
        if not ordered_names:
            warnings = payload.get("warnings") or []
            detail = "; ".join(str(w) for w in warnings[:2]) or "没有生成任何 PSD（可能缺少图片或译文为空）"
            raise PsdGenerationError(f"psd-studio 没有生成任何 PSD（语言 {lang_label or language}）：{detail}")

        psd_blobs: list[tuple[str, Mapping[str, Any], bytes]] = []
        for name in ordered_names:
            path = out_dir / name
            if not path.is_file():
                raise PsdGenerationError(
                    f"psd-studio 报告生成了 {name}，但输出目录里找不到该文件（语言 {lang_label or language}）"
                )
            data = path.read_bytes()
            if len(data) == 0:
                raise PsdGenerationError(f"psd-studio 生成的 PSD 是空文件：{name}（语言 {lang_label or language}）")
            if not data.startswith(b"8BPS"):
                raise PsdGenerationError(
                    f"psd-studio 生成的 PSD 文件头无效（应为 8BPS）：{name}（语言 {lang_label or language}）"
                )
            psd_blobs.append((name, by_name.get(name) or {}, data))

        stats = payload.get("stats") or {}
        expected_pages = int(stats.get("pages") or len(psd_blobs))
        if expected_pages != len(psd_blobs):
            raise PsdGenerationError(
                f"psd-studio 页数不一致（语言 {lang_label or language}）：统计 {expected_pages} 页，"
                f"实际 {len(psd_blobs)} 个 PSD（可能生成中断）"
            )

        elapsed_ms = int(round((time.perf_counter() - started) * 1000))
        generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        # task-313：涂白缓存命中/耗时汇总（预计算缓存被导出复用）
        pages_meta: list[dict[str, Any]] = []
        for name, meta, data in psd_blobs:
            pages_meta.append(
                {
                    "file": f"PSD/{name}",
                    "source": (meta.get("name") or None),
                    "psdSize": len(data),
                    **_normalise_page_meta(meta),
                }
            )
        whiten_hits = sum(1 for p in pages_meta if p.get("whitenCacheHit") is True)
        whiten_misses = sum(1 for p in pages_meta if p.get("whitenCacheHit") is False)
        whiten_ms_total = sum(int(p.get("whitenMs") or 0) for p in pages_meta)
        # R26（task-98）：导出浏览图层管理 state 生效统计（顺序/隐藏/生成式层；无 state 时全 0）
        whiten_state_pages = [
            {"file": p.get("source") or p.get("file"), "state": p.get("whitenState")}
            for p in pages_meta
            if isinstance(p.get("whitenState"), Mapping)
        ]
        # 计划里可用的生成式层总数（实际写入 PSD 的层数见每页 whitenState.generativeLayers）
        whiten_gen_layers_total = sum(
            len(entry.get("generativeLayers") or [])
            for entry in whiten_plan_pages.values()
        )
        # R27：计划里可用的 hybrid 方法层总数（实际写入 PSD 的层数见每页 whitenState.hybridLayers）
        whiten_hybrid_layers_total = sum(
            len(entry.get("hybridLayers") or [])
            for entry in whiten_plan_pages.values()
        )
        whiten_hybrid_pages = sum(
            1 for entry in whiten_plan_pages.values() if entry.get("hybridLayers")
        )
        manifest = {
            "generator": "MoeFlow 客户端 · psd-studio CLI",
            "generatedAt": generated_at,
            "project": {"id": project.get("pid") or "", "name": project_name},
            "outputId": output_id,
            "source": f"{project_name or 'project'}.zip",
            # task-287：多语言时 language = 首个语言（向后兼容），languages = 全部选中语言（顺序 = 项目目标语言顺序）
            "language": cli_language,
            "languageName": lang_label,
            "languages": list(lang_codes),
            "languageGroups": (
                [{"code": c, "name": names.get(c, c)} for c in lang_codes] if multi else []
            ),
            **(
                {"chapter": {"name": chapter_name}} if chapter_name else {}
            ),
            "options": {
                "lang": first_lang,
                **({"languages": list(lang_codes)} if multi else {}),
                **effective_options,
                # task-274：客户端 psd-studio CLI 始终为文字层写预渲染 bitmap（无关闭开关）→
                # 无论请求怎么填，manifest 回写**实际生效值** true。
                "rasterText": True,
                "optionsFromRequest": options is not None,
                "note": (
                    "导出设置（export_options）→ psd-studio CLI 参数；未提供的字段 = psd-studio 默认值"
                    "（fontMode=replace、fontSize=0 自动、textLeading=120、letterSpacing=0、"
                    "textDirection=keep 跟随项目、textColor=#000000、不自动涂白、"
                    "autoWhiten 时纯色底涂白 whitenSolidBg=true、网点/半透明框自动修复 whitenTextureAuto=true 默认开启，"
                    "pattern-bubble 整泡白填实验 whitenExperimental 默认关；"
                    "框外自动注记 whitenAutoOutside 默认 auto=由 solidBg||textureAuto 解析；"
                    "R38 whitenOverlayExportMode 默认 allWithVisibility（全部叠加层且隐藏层保留 hidden 状态；"
                    "all=全部叠加层但忽略导出浏览隐藏状态、全部按可见写入；visibleOnly=只导出当前可见层），"
                    "旧 whitenExportAll 兼容（true→allWithVisibility、false→visibleOnly）；"
                    "whitenGenerativeAuto 默认 false（仅记录，生成式由导出浏览触发）；"
                    "存在导出浏览 whiten state 的页按 state.orderByTarget/可见性导出「涂白」组"
                    "（Safe 层 + 最新 hybrid 缓存方法层 + 生成式层），无 state 页行为不变）。"
                    "客户端 psd-studio 始终写文字层预渲染 bitmap（rasterText=false 仅网页版 PSD 生效）。"
                ),
            },
            "durationMs": elapsed_ms,
            "stats": stats,
            # task-313：whitenCacheHit / whitenCacheMiss / whitenMs 汇总（无缓存信息时均为 0）
            "whitenCache": {
                "hits": whiten_hits,
                "misses": whiten_misses,
                "totalMs": whiten_ms_total,
            },
            # R26（task-98）：whiten state（导出浏览图层管理）→ PSD 图层顺序/可见性/全量导出
            "whitenState": {
                "enabled": bool(whiten_plan_pages),
                "exportAll": bool(effective_options.get("whitenExportAll", True)),
                # R38：导出叠加层三态（all / allWithVisibility / visibleOnly；默认 allWithVisibility）
                "exportMode": effective_options.get(
                    "whitenOverlayExportMode", "allWithVisibility"
                ),
                "pages": len(whiten_plan_pages),
                "generativeLayers": whiten_gen_layers_total,
                # R27（task-101）：hybrid 方法层（按原图 sha256 读最新 whiten-hybrid 缓存）
                "hybridLayers": whiten_hybrid_layers_total,
                "hybridPages": whiten_hybrid_pages,
                "pageStates": whiten_state_pages,
            },
            "pages": pages_meta,
            "warnings": [*(payload.get("warnings") or []), *whiten_plan_warnings],
            "skipped": payload.get("skipped") or [],
        }

        entries: list[tuple[str, bytes]] = [
            (f"PSD/{name}", data) for name, _meta, data in psd_blobs
        ]
        entries.append(
            ("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))
        )
        entries.append(
            (
                "说明.txt",
                _help_text(
                    project_name=project_name or "（未命名）",
                    language=cli_language,
                    language_name=lang_label,
                    pages=len(psd_blobs),
                    generated_at=generated_at,
                ).encode("utf-8"),
            )
        )
        data = _zip_entries(entries)

    # task-287：多语言合并 → 下载名 `<项目> - PSD.zip`；按章节 → `<项目> - <章节> - PSD.zip`；
    # 单语言整本沿用旧命名 `<项目> - <语言名> - PSD.zip`（向后兼容）。
    if multi or chapter_name:
        file_name = exporting.output_download_name(
            project_name,
            exporting.OUTPUT_TYPE_PSD,
            chapter_name=chapter_name,
        )
    else:
        file_name = exporting.output_download_name(
            project_name,
            exporting.OUTPUT_TYPE_PSD,
            language_name=lang_label,
        )
    logger.info(
        "psd export ok: project=%s lang=%s pages=%d duration=%.2fs zip=%.1fKB",
        project.get("pid") or "",
        cli_language,
        len(psd_blobs),
        elapsed_ms / 1000.0,
        len(data) / 1024.0,
    )
    return exporting.ExportResult(
        data=data,
        file_name=file_name,
        suffix=".zip",
        errors=[str(w) for w in (payload.get("warnings") or [])],
    )
