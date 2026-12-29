"""Round24：客户端本地数据目录可修改 —— 包根指针、路径校验与启动迁移。

用户需求：设置 → 数据与关于 的「本地数据所在文件夹」可以改到程序目录之外，
不必把所有数据都放在客户端包旁边。

设计（task-88 契约）：

* **指针文件**（放在「包根 / 源码根」= ``client_root``，不在数据目录里）：
  - ``data_location.txt``：一行绝对路径 = 用户选择的数据目录（下次启动生效）；
  - ``data_migration.txt``：一行绝对路径 = 待迁移的旧数据目录；仅当新目标是
    空目录（或尚不存在）时写入，迁移成功后删除。
* 运行中的客户端**不搬数据**：PUT 只登记意图；下次启动时 ``__main__.py`` 在
  ``resolve_settings`` / ``create_app``（打开 SQLite、WebView2、端口文件）之前调用
  :func:`apply_pending_migration`，把旧数据目录**整目录复制**到新路径。
  - 目标为空 / 不存在：先复制到同级临时目录 ``.<name>.migrating-<pid>``，成功后
    原子落位；旧目录保留；失败清理临时目录、保留迁移标记、本次回退用旧目录。
  - 目标已有 ``app.db``：认作已有工作区，直接使用，不再迁移当前数据。
  - 目标非空且没有 ``app.db``：拒绝（避免覆盖用户文件）。
* 显式 ``--data-dir``（或环境变量 ``MOEFLOW_CLIENT_DATA_DIR``）与指针目标不同时，
  不迁移、不动迁移标记 —— 用户显式选择优先。

本模块只依赖标准库；API（``api/client_data.py``）、启动入口（``__main__.py``）与
启动器（``run.ps1`` / 打包脚本生成的 ``.cmd``）共用同一套规则。
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "APP_DB_FILENAME",
    "ENV_DATA_DIR",
    "ENV_PACKAGE_ROOT",
    "LOCATION_FILENAME",
    "MIGRATION_FILENAME",
    "DataDirectoryChange",
    "DataDirectoryError",
    "MigrationResult",
    "apply_data_directory_change",
    "apply_pending_migration",
    "clear_migration",
    "client_root",
    "data_directory_state",
    "default_data_dir_for",
    "is_within",
    "normalize_path",
    "read_location",
    "read_migration_source",
    "read_pointer_file",
    "resolve_client_root",
    "same_path",
    "validate_data_directory_change",
    "write_location",
    "write_migration",
    "write_pointer_file",
]

#: 启动器必须设置这个环境变量指向「包根」，本项目优先据此定位指针文件。
ENV_PACKAGE_ROOT = "MOEFLOW_PACKAGE_ROOT"
#: 与 ``app.resolve_settings`` 共用的数据目录环境变量（显式指定时优先于指针）。
ENV_DATA_DIR = "MOEFLOW_CLIENT_DATA_DIR"

LOCATION_FILENAME = "data_location.txt"
MIGRATION_FILENAME = "data_migration.txt"
APP_DB_FILENAME = "app.db"

#: 打包布局的运行时目录相对路径（解释器需位于 ``<root>/runtime/python`` 下）。
_PACKAGED_RUNTIME_PARTS = ("runtime", "python")

#: 区分「没传 root（自动解析）」与「显式传 root=None（不可编辑）」。
_UNSET: Any = object()


class DataDirectoryError(ValueError):
    """数据目录校验/写入失败；``code`` 直接作为 API 错误码返回。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class DataDirectoryChange:
    """PUT 的校验结果（还没落盘）。"""

    target: Path
    mode: str  # same | migrate | use_existing
    target_exists: bool


@dataclass(frozen=True)
class MigrationResult:
    """启动迁移的结果。

    ``data_dir`` 是本次启动应当使用的数据目录（``None`` = 调用方沿用原参数/默认值）；
    ``mode`` 取值：``none``（无需处理）/ ``use_pointer``（使用指针、无待迁移）/
    ``already``（目标已有 app.db，清除标记）/ ``migrated``（复制成功）/
    ``fallback``（迁移失败，回退旧目录）/ ``source_missing``（旧目录不存在，跳过并保留标记）。
    """

    data_dir: Path | None
    mode: str
    message: str = ""
    source: Path | None = None
    target: Path | None = None


# ---------------------------------------------------------------------------
# 路径基础
# ---------------------------------------------------------------------------
def _strip_text(value: object) -> str:
    """去首尾空白与成对引号（指针文件/命令行偶尔会带引号）。"""
    text = "" if value is None else str(value).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
    return text


def _compare_key(path: str | os.PathLike[str]) -> str:
    """用于比较的规范形式：解析后的绝对路径 + 平台大小写规则。"""
    try:
        resolved = Path(path).resolve()
    except (OSError, ValueError):
        resolved = Path(path)
    return os.path.normcase(os.path.normpath(str(resolved)))


def same_path(a: str | os.PathLike[str], b: str | os.PathLike[str]) -> bool:
    """两个路径是否指向同一位置（Windows 下大小写不敏感）。"""
    return _compare_key(a) == _compare_key(b)


def is_within(child: str | os.PathLike[str], parent: str | os.PathLike[str]) -> bool:
    """``child`` 是否就是 ``parent`` 或位于其下（按平台大小写规则比较）。"""
    child_key = _compare_key(child)
    parent_key = _compare_key(parent)
    if child_key == parent_key:
        return True
    prefix = parent_key if parent_key.endswith(os.sep) else parent_key + os.sep
    return child_key.startswith(prefix)


def normalize_path(value: object) -> Path:
    """把用户输入的路径规范成绝对路径；空/相对/非法 → ``DATA_DIR_INVALID``。"""
    text = _strip_text(value)
    if not text:
        raise DataDirectoryError("DATA_DIR_INVALID", "数据目录不能为空，请填写绝对路径")
    try:
        path = Path(text)
    except (OSError, ValueError) as exc:
        raise DataDirectoryError("DATA_DIR_INVALID", f"数据目录路径非法：{text!r}（{exc}）") from exc
    if not path.is_absolute():
        raise DataDirectoryError("DATA_DIR_INVALID", f"数据目录必须是绝对路径，收到 {text!r}")
    try:
        return path.resolve()
    except (OSError, ValueError) as exc:
        raise DataDirectoryError("DATA_DIR_INVALID", f"数据目录路径非法：{text!r}（{exc}）") from exc


def _try_normalize(value: object) -> Path | None:
    try:
        return normalize_path(value)
    except DataDirectoryError:
        return None


def _looks_like_package_root(root: Path) -> bool:
    return (root / "app" / "moeflow_client").is_dir()


def _looks_like_source_root(root: Path) -> bool:
    return (root / "run.ps1").is_file() or (root / "src" / "moeflow_client").is_dir()


def resolve_client_root(
    *,
    executable: str | os.PathLike[str] | None = None,
    module_file: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """定位「包根 / 源码根」（指针与迁移标记所在目录）；无法定位 → ``None``。

    优先级（task-88 契约 A）：
    1. 环境变量 ``MOEFLOW_PACKAGE_ROOT``（启动器会设为包根）；
    2. ``sys.executable`` 位于 ``<root>/runtime/python`` 下且 ``<root>/app/moeflow_client``
       存在 → 打包布局的 ``<root>``；
    3. 本模块路径 ``parents[2]`` 且存在 ``run.ps1`` 或 ``src/moeflow_client`` → 源码根；
    4. 否则 ``None``（数据目录不可编辑，只读展示）。
    """
    environment = os.environ if env is None else env
    raw_root = _strip_text(environment.get(ENV_PACKAGE_ROOT))
    if raw_root:
        candidate = Path(raw_root)
        try:
            return candidate.resolve()
        except (OSError, ValueError):
            return candidate

    exe = Path(executable) if executable is not None else Path(sys.executable)
    runtime_root = Path(*_PACKAGED_RUNTIME_PARTS)
    for root in exe.parents:
        if _looks_like_package_root(root) and is_within(exe, root / runtime_root):
            return root

    base = Path(module_file) if module_file is not None else Path(__file__)
    try:
        module_root = base.resolve().parents[2]
    except (IndexError, OSError, ValueError):
        return None
    if _looks_like_source_root(module_root):
        return module_root
    return None


def client_root() -> Path | None:
    """当前进程的包根 / 源码根（见 :func:`resolve_client_root`）。"""
    return resolve_client_root()


def default_data_dir_for(root: Path | None) -> Path:
    """``default`` 字段：打包布局 = ``<root>/data``；源码布局 = ``<root>/.demo``。

    无法定位包根时退回 ``app.default_data_dir()``（``%LOCALAPPDATA%\\MoeFlow`` 等）。
    """
    if root is not None:
        if _looks_like_package_root(root):
            return root / "data"
        return root / ".demo"
    # 延迟导入，避免 app <-> 本模块循环依赖
    from .app import default_data_dir

    return default_data_dir()


# ---------------------------------------------------------------------------
# 指针 / 迁移标记文件
# ---------------------------------------------------------------------------
def read_pointer_file(path: str | os.PathLike[str]) -> str | None:
    """读单行文本文件，返回第一条非空行（去空白/引号）；文件不存在或为空 → ``None``。"""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    for line in text.splitlines():
        value = _strip_text(line)
        if value:
            return value
    return None


def write_pointer_file(path: str | os.PathLike[str], value: str) -> Path:
    """原子写单行文本文件（UTF-8、``\\n`` 结尾）；失败抛 ``OSError``。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    try:
        temp.write_text(f"{value}\n", encoding="utf-8", newline="\n")
        os.replace(temp, target)
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def read_location(root: Path | None) -> Path | None:
    """读 ``data_location.txt``；缺失/为空/相对路径/非法 → ``None``。"""
    if root is None:
        return None
    return _try_normalize(read_pointer_file(Path(root) / LOCATION_FILENAME))


def read_migration_source(root: Path | None) -> Path | None:
    """读 ``data_migration.txt``；缺失/为空/相对路径/非法 → ``None``。"""
    if root is None:
        return None
    return _try_normalize(read_pointer_file(Path(root) / MIGRATION_FILENAME))


def write_location(root: Path, target: Path) -> Path:
    """写 ``data_location.txt`` = 目标数据目录。"""
    return write_pointer_file(Path(root) / LOCATION_FILENAME, str(target))


def write_migration(root: Path, source: Path) -> Path:
    """写 ``data_migration.txt`` = 待迁移的旧数据目录。"""
    return write_pointer_file(Path(root) / MIGRATION_FILENAME, str(source))


def clear_migration(root: Path) -> bool:
    """删除迁移标记；删除成功或本就不存在 → ``True``，删除失败 → ``False``。"""
    path = Path(root) / MIGRATION_FILENAME
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
    return not path.exists()


# ---------------------------------------------------------------------------
# GET 状态
# ---------------------------------------------------------------------------
def data_directory_state(current_data_dir: str | os.PathLike[str], *, root: Any = _UNSET) -> dict[str, Any]:
    """``GET /local/v1/client/data-directory`` 的响应体。

    ``root`` 不传时自动调用 :func:`client_root`；显式传 ``None`` 表示不可编辑。
    """
    root_path: Path | None = client_root() if root is _UNSET else root
    current = normalize_path(current_data_dir)
    configured = read_location(root_path)
    if configured is None:
        configured = current
    source = read_migration_source(root_path)
    pending = not same_path(configured, current)
    migration_pending = bool(source is not None and pending)
    default = default_data_dir_for(root_path)
    return {
        "current": str(current),
        "configured": str(configured),
        "default": str(default),
        "pending_restart": pending,
        "editable": root_path is not None,
        "package_root": str(root_path) if root_path is not None else None,
        "location_file": str(root_path / LOCATION_FILENAME) if root_path is not None else None,
        "migration_pending": migration_pending,
        "migration_source": str(source) if migration_pending else None,
    }


# ---------------------------------------------------------------------------
# PUT 校验 / 落盘（只登记意图，不搬数据）
# ---------------------------------------------------------------------------
def validate_data_directory_change(
    current_data_dir: str | os.PathLike[str],
    raw_target: object,
    *,
    root: Any = _UNSET,
) -> DataDirectoryChange:
    """校验 PUT 目标，返回 ``same`` / ``migrate`` / ``use_existing`` 计划（不写文件）。"""
    root_path: Path | None = client_root() if root is _UNSET else root
    if root_path is None:
        raise DataDirectoryError(
            "DATA_DIR_NOT_EDITABLE",
            "当前启动方式无法定位客户端包根（缺少 MOEFLOW_PACKAGE_ROOT / 便携包布局），不能修改数据目录",
        )
    current = normalize_path(current_data_dir)
    target = normalize_path(raw_target)

    if target.exists() and not target.is_dir():
        raise DataDirectoryError("DATA_DIR_INVALID", f"目标路径不是文件夹：{target}")

    if same_path(target, current):
        return DataDirectoryChange(target=target, mode="same", target_exists=target.is_dir())

    if is_within(target, current) or is_within(current, target):
        raise DataDirectoryError(
            "DATA_DIR_NESTED",
            f"新数据目录不能是当前数据目录的父目录或子目录（避免递归复制）：当前 {current}，目标 {target}",
        )

    exists = target.is_dir()
    if exists:
        if (target / APP_DB_FILENAME).is_file():
            return DataDirectoryChange(target=target, mode="use_existing", target_exists=True)
        try:
            has_entries = next(target.iterdir(), None) is not None
        except OSError as exc:
            raise DataDirectoryError("DATA_DIR_INVALID", f"无法读取目标目录：{target}（{exc}）") from exc
        if has_entries:
            raise DataDirectoryError(
                "DATA_DIR_NOT_EMPTY",
                f"目标文件夹非空且没有 app.db：{target}；为避免覆盖已有文件，请选择空目录或已有工作区。",
            )
    return DataDirectoryChange(target=target, mode="migrate", target_exists=exists)


def _ensure_target_writable(target: Path) -> None:
    """迁移目标：确保目录存在且可写（真实写一个探测文件再删除）。"""
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DataDirectoryError(
            "DATA_DIR_NOT_WRITABLE",
            f"无法创建目标数据目录：{target}（{type(exc).__name__}: {exc}）",
        ) from exc
    if not target.is_dir():
        raise DataDirectoryError("DATA_DIR_INVALID", f"目标路径不是文件夹：{target}")
    probe = target / f".moeflow-write-test-{os.getpid()}"
    try:
        probe.write_bytes(b"ok")
    except OSError as exc:
        raise DataDirectoryError(
            "DATA_DIR_NOT_WRITABLE",
            f"目标文件夹不可写：{target}（{type(exc).__name__}: {exc}）",
        ) from exc
    try:
        probe.unlink()
    except OSError as exc:
        raise DataDirectoryError(
            "DATA_DIR_NOT_WRITABLE",
            f"目标文件夹不可写（无法清理写入探测文件）：{target}（{type(exc).__name__}: {exc}）",
        ) from exc


def _change_message(change: DataDirectoryChange, current: Path) -> str:
    if change.mode == "migrate":
        return (
            f"已保存新的数据目录：{change.target}。请关闭并重新启动客户端（重启后生效）；"
            f"下次启动会自动把当前数据目录（{current}）完整复制到新路径，原数据保留。"
        )
    if change.mode == "use_existing":
        return (
            f"已保存数据目录：{change.target}。目标文件夹已有工作区数据（app.db）；"
            f"下次启动将直接使用目标已有数据，不会迁移当前数据（{current}）。请重新启动客户端生效。"
        )
    return f"所选目录就是当前正在使用的数据目录，无需更改：{current}"


def apply_data_directory_change(
    current_data_dir: str | os.PathLike[str],
    raw_target: object,
    *,
    root: Any = _UNSET,
) -> dict[str, Any]:
    """执行 PUT：校验 + 写指针/迁移标记（或清标记），返回 GET 字段 + mode/message/...。

    * ``migrate``：``data_migration.txt`` 先写、``data_location.txt`` 后写；指针写失败会
      回滚刚写的迁移标记，避免出现「指针指向空目标但没有迁移标记」的危险状态。
    * ``use_existing`` / ``same``：写指针并清除迁移标记。
    """
    root_path: Path | None = client_root() if root is _UNSET else root
    current = normalize_path(current_data_dir)
    change = validate_data_directory_change(current, raw_target, root=root_path)
    if root_path is None:  # pragma: no cover - validate 已抛错，仅给类型检查器收窄
        raise DataDirectoryError("DATA_DIR_NOT_EDITABLE", "当前启动方式不能修改数据目录")

    if change.mode == "migrate":
        _ensure_target_writable(change.target)
        try:
            write_migration(root_path, current)
            try:
                write_location(root_path, change.target)
            except BaseException:
                clear_migration(root_path)
                raise
        except OSError as exc:
            raise DataDirectoryError(
                "DATA_DIR_WRITE_FAILED",
                f"保存数据目录设置失败（无法写入包根 {root_path}）：{type(exc).__name__}: {exc}",
            ) from exc
    elif change.mode == "use_existing":
        try:
            write_location(root_path, change.target)
        except OSError as exc:
            raise DataDirectoryError(
                "DATA_DIR_WRITE_FAILED",
                f"保存数据目录设置失败（无法写入包根 {root_path}）：{type(exc).__name__}: {exc}",
            ) from exc
        clear_migration(root_path)
    else:  # same：把指针显式写回当前目录（覆盖之前可能存在的待生效目标）
        try:
            write_location(root_path, current)
        except OSError as exc:
            raise DataDirectoryError(
                "DATA_DIR_WRITE_FAILED",
                f"保存数据目录设置失败（无法写入包根 {root_path}）：{type(exc).__name__}: {exc}",
            ) from exc
        clear_migration(root_path)

    state = data_directory_state(current, root=root_path)
    return {
        **state,
        "mode": change.mode,
        "message": _change_message(change, current),
        "target_exists": change.target_exists,
        "migration_source": state["migration_source"],
    }


# ---------------------------------------------------------------------------
# 启动迁移
# ---------------------------------------------------------------------------
def _say(emit: Callable[[str], None] | None, message: str) -> None:
    if emit is not None and message:
        emit(message)


def _auto_requested() -> str:
    """启动时缺省的数据目录来源：显式 ``--data-dir`` 之外，环境变量也视为显式指定。"""
    return _strip_text(os.environ.get(ENV_DATA_DIR))


def apply_pending_migration(
    requested_data_dir: str | os.PathLike[str] | None = None,
    *,
    root: Any = _UNSET,
    emit: Callable[[str], None] | None = print,
) -> MigrationResult:
    """在打开数据库 / WebView 之前应用待迁移（``__main__.main`` 调用）。

    ``requested_data_dir`` 是命令行 ``--data-dir``；缺省时先看环境变量
    ``MOEFLOW_CLIENT_DATA_DIR``，再缺省则沿用 ``data_location.txt`` 指针。
    返回 :class:`MigrationResult`，其中 ``data_dir`` 为本次启动应使用的目录。

    规则速查：
    * 无指针：不处理，``data_dir`` = 显式请求（或 ``None`` 让调用方用默认值）。
    * 显式请求 != 指针目标：不迁移、不动迁移标记。
    * 请求 == 指针目标（含缺省沿用指针）：
      - 目标已有 ``app.db`` → 清标记，直接使用目标；
      - 无迁移标记 → 直接使用目标；
      - 旧目录不存在 → 保留标记、警告、使用目标；
      - 旧目录存在、目标为空/不存在 → 整目录复制 → 原子落位 → 清标记，旧目录保留；
      - 任何失败（含目标非空、复制/落位异常）→ 清理临时目录、保留标记、回退旧目录。
    """
    root_path: Path | None = client_root() if root is _UNSET else root
    raw_requested = _strip_text(requested_data_dir)
    explicit = bool(raw_requested)
    if not explicit:
        env_dir = _auto_requested()
        if env_dir:
            raw_requested = env_dir
            explicit = True

    if root_path is None:
        return MigrationResult(_try_normalize(raw_requested) if explicit else None, "none")

    configured = read_location(root_path)
    if configured is None:
        return MigrationResult(_try_normalize(raw_requested) if explicit else None, "none")

    if not explicit:
        requested = configured
    else:
        requested = _try_normalize(raw_requested)
        if requested is None:
            # 相对/非法 --data-dir：不迁移，让 resolve_settings 按原逻辑处理
            return MigrationResult(None, "none", target=configured)
    if not same_path(requested, configured):
        message = (
            f"[数据目录] 本次显式指定的目录（{requested}）与已保存的数据目录设置（{configured}）不同，"
            f"不执行迁移，迁移标记保留。"
        )
        _say(emit, message)
        return MigrationResult(requested, "none", message, target=configured)

    target = configured
    source = read_migration_source(root_path)

    if (target / APP_DB_FILENAME).is_file():
        if source is not None:
            clear_migration(root_path)
            message = f"[数据目录] 目标目录已有工作区数据（app.db），直接使用并清除迁移标记：{target}"
        else:
            message = ""
        _say(emit, message)
        return MigrationResult(target, "already" if source is not None else "use_pointer", message,
                               source=source, target=target)

    if source is None:
        return MigrationResult(target, "use_pointer", target=target)

    if not source.is_dir():
        message = (
            f"[数据目录] 待迁移的旧数据目录不存在：{source}；跳过迁移并保留迁移标记，"
            f"本次使用：{target}"
        )
        _say(emit, message)
        return MigrationResult(target, "source_missing", message, source=source, target=target)

    temp: Path | None = None
    try:
        if is_within(source, target) or is_within(target, source):
            raise ValueError("旧数据目录与目标目录互相嵌套，拒绝迁移")
        if target.exists() and not target.is_dir():
            raise ValueError(f"目标路径不是文件夹：{target}")
        if target.is_dir():
            try:
                target_has_entries = next(target.iterdir(), None) is not None
            except OSError as exc:
                raise ValueError(f"无法读取目标目录：{target}（{exc}）") from exc
            if target_has_entries:
                raise ValueError(f"目标目录非空且没有 app.db，拒绝覆盖：{target}")

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValueError(f"无法创建目标目录的父目录：{target.parent}（{exc}）") from exc
        temp = target.parent / f".{target.name}.migrating-{os.getpid()}"
        if temp.exists():
            shutil.rmtree(temp)
        shutil.copytree(source, temp)
        if target.exists():
            target.rmdir()  # 再次确认/移除空目标目录，随后原子落位
        os.replace(temp, target)
    except Exception as exc:  # noqa: BLE001 - 任何复制/落位失败都回退旧目录，不阻断启动
        if temp is not None:
            shutil.rmtree(temp, ignore_errors=True)
        message = (
            f"[数据目录] 迁移失败：{type(exc).__name__}: {exc}；已清理临时目录并保留迁移标记，"
            f"本次回退使用旧数据目录：{source}"
        )
        _say(emit, message)
        return MigrationResult(source, "fallback", message, source=source, target=target)

    cleared = clear_migration(root_path)
    message = f"[数据目录] 已把旧数据目录完整复制到新路径：{source} -> {target}（原目录保留）"
    if not cleared:
        message += "；迁移标记删除失败，下次启动会自动清理"
    _say(emit, message)
    return MigrationResult(target, "migrated", message, source=source, target=target)
