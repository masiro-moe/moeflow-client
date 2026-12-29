"""Round24：客户端本地数据目录可修改（后端指针 / 校验 / 启动迁移 / API / 启动器）。

覆盖：
* client_root 解析：环境变量优先、便携包 ``runtime/python`` 布局、源码 ``parents[2]`` 布局、无法定位 → None；
* ``data_location.txt`` / ``data_migration.txt`` 读写（含中文路径、空行/相对路径/引号容错）；
* PUT 校验：空/相对/文件 → ``DATA_DIR_INVALID``、祖先/后代 → ``DATA_DIR_NESTED``、
  非空无 app.db → ``DATA_DIR_NOT_EMPTY``、不可写 → ``DATA_DIR_NOT_WRITABLE``、不可编辑 → ``DATA_DIR_NOT_EDITABLE``；
* PUT 三种模式：same / migrate（目标不存在或空目录）/ use_existing（目标已有 app.db）；
* 启动迁移：成功整目录复制（含 webview/端口文件）且旧目录保留、清标记、目标已有 app.db 清标记、
  目标非空回退旧目录、复制/落位失败清理临时目录并保留标记、显式 --data-dir 不同不迁移不动标记、
  缺省沿用指针、旧目录缺失、手工指针嵌套等；
* API：GET/PUT/POST open 全链路（ASGI 内存请求，不弹真实资源管理器）；
* 启动器文本（包根指针读取、MOEFLOW_PACKAGE_ROOT、默认值顺序、``%*`` 覆盖）、使用说明、run.ps1；
* ``__main__.main``：迁移发生在 ``resolve_settings`` / ``create_app`` 之前；显式不同目录不迁移；缺省读指针。

隔离：所有写文件测试都把 ``MOEFLOW_PACKAGE_ROOT`` 指向 tmp_path；autouse fixture 在每条用例前后
对比真实源码根的指针文件，确保测试绝不污染真实包根。
"""

from __future__ import annotations

import importlib.util
import os
import types
from pathlib import Path

import pytest
from test_v1compat import Api

from moeflow_client import __main__ as main_mod
from moeflow_client import client_data_dir as cdd
from moeflow_client.api import client_data as client_data_api
from moeflow_client.app import create_app, default_data_dir

TESTS_DIR = Path(__file__).resolve().parent
CLIENT_ROOT = TESTS_DIR.parent  # 真实源码根（测试不得写它）
WORKSPACE_ROOT = CLIENT_ROOT.parent
PACKAGE_SCRIPT = CLIENT_ROOT / "scripts" / "package_client.py"

GET_KEYS = {
    "current",
    "configured",
    "default",
    "pending_restart",
    "editable",
    "package_root",
    "location_file",
    "migration_pending",
    "migration_source",
}
PUT_KEYS = GET_KEYS | {"mode", "message", "target_exists", "migration_source"}


# ---------------------------------------------------------------------------
# 隔离守卫 / 公共 fixtures
# ---------------------------------------------------------------------------
def _marker_snapshot(root: Path) -> dict[str, bytes | None]:
    snapshot: dict[str, bytes | None] = {}
    for name in (cdd.LOCATION_FILENAME, cdd.MIGRATION_FILENAME):
        path = root / name
        try:
            snapshot[name] = path.read_bytes() if path.is_file() else None
        except OSError:
            snapshot[name] = b"<unreadable>"
    return snapshot


@pytest.fixture(autouse=True)
def _never_touch_real_package_root(monkeypatch):
    """清空外部可能残留的 MoeFlow 环境变量，并保证真实源码根指针文件原样不动。"""
    before = _marker_snapshot(CLIENT_ROOT)
    monkeypatch.delenv(cdd.ENV_PACKAGE_ROOT, raising=False)
    monkeypatch.delenv(cdd.ENV_DATA_DIR, raising=False)
    yield
    assert _marker_snapshot(CLIENT_ROOT) == before, (
        "测试污染了真实源码根的数据目录指针文件（data_location.txt / data_migration.txt）"
    )


@pytest.fixture
def pkg_root(tmp_path: Path, monkeypatch) -> Path:
    """模拟便携包根（``<root>/app/moeflow_client``），并让 client_root() 指向它。"""
    root = tmp_path / "package"
    (root / "app" / "moeflow_client").mkdir(parents=True)
    monkeypatch.setenv(cdd.ENV_PACKAGE_ROOT, str(root))
    return root


@pytest.fixture
def current_dir(tmp_path: Path) -> Path:
    """当前活动数据目录（含一个 app.db，供“与 current 相同 / 嵌套”类测试使用）。"""
    path = tmp_path / "current"
    path.mkdir()
    (path / "app.db").write_bytes(b"current-db")
    (path / "config.toml").write_text("[server]\nurl = \"\"\n", encoding="utf-8")
    return path


def _seed_workspace(directory: Path, tag: str = "old") -> Path:
    """造一个“真实感”的数据目录：DB/配置/密钥/WebView/端口/导出/空缓存目录。"""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "app.db").write_bytes(f"{tag}-db".encode())
    (directory / "config.toml").write_text(f'[server]\nurl = ""\n# {tag}\n', encoding="utf-8")
    (directory / "secrets.json").write_text('{"k": 1}', encoding="utf-8")
    (directory / "client_port.txt").write_text("54794\n", encoding="utf-8")
    (directory / "webview").mkdir(exist_ok=True)
    (directory / "webview" / "Local State").write_text(f"{tag}-webview", encoding="utf-8")
    (directory / "exports").mkdir(exist_ok=True)
    (directory / "exports" / "作品 一.txt").write_text(f"{tag}-导出", encoding="utf-8")
    (directory / "empty_cache").mkdir(exist_ok=True)
    return directory


def _tree(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)).replace("\\", "/"): path.read_bytes()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def _migration_temps(target: Path) -> list[Path]:
    return [
        entry
        for entry in target.parent.iterdir()
        if entry.name.startswith(f".{target.name}.migrating-")
    ] if target.parent.is_dir() else []


# ===========================================================================
# 1. client_root 解析
# ===========================================================================
def test_resolve_client_root_env_priority(tmp_path: Path):
    env_root = tmp_path / "env-root"
    env_root.mkdir()
    assert cdd.resolve_client_root(env={cdd.ENV_PACKAGE_ROOT: str(env_root)}) == env_root.resolve()

    # 环境变量优先于便携包/源码布局探测
    packaged = tmp_path / "pkg"
    (packaged / "app" / "moeflow_client").mkdir(parents=True)
    exe = packaged / "runtime" / "python" / "python.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    assert (
        cdd.resolve_client_root(
            executable=exe,
            module_file=packaged / "app" / "moeflow_client" / "client_data_dir.py",
            env={cdd.ENV_PACKAGE_ROOT: str(env_root)},
        )
        == env_root.resolve()
    )


def test_resolve_client_root_source_layout_default():
    # 测试从源码树运行：本模块 parents[2] 即仓库根，且存在 run.ps1
    assert (CLIENT_ROOT / "run.ps1").is_file()
    assert cdd.resolve_client_root(env={}) == CLIENT_ROOT


def test_resolve_client_root_module_layout(tmp_path: Path):
    root = tmp_path / "src-checkout"
    module = root / "src" / "moeflow_client" / "client_data_dir.py"
    module.parent.mkdir(parents=True)
    module.write_text("", encoding="utf-8")
    # 只有 src/moeflow_client（无 run.ps1）也算源码根
    assert cdd.resolve_client_root(executable=tmp_path / "python.exe", module_file=module, env={}) == root.resolve()

    # run.ps1 也可作为源码根标记
    (root / "run.ps1").write_text("# run\n", encoding="utf-8")
    assert cdd.resolve_client_root(executable=tmp_path / "python.exe", module_file=module, env={}) == root.resolve()


def test_resolve_client_root_packaged_layout(tmp_path: Path):
    root = tmp_path / "MoeFlow-Portable"
    (root / "app" / "moeflow_client").mkdir(parents=True)
    exe = root / "runtime" / "python" / "python.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    module = root / "app" / "moeflow_client" / "client_data_dir.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("", encoding="utf-8")
    assert cdd.resolve_client_root(executable=exe, module_file=module, env={}) == root.resolve()

    # 解释器不在 <root>/runtime/python 下 → 不认作便携包根
    other_exe = root / "python.exe"
    other_exe.write_bytes(b"")
    assert cdd.resolve_client_root(executable=other_exe, module_file=module, env={}) is None

    # 缺 <root>/app/moeflow_client → 不认
    plain = tmp_path / "plain-pkg"
    plain_exe = plain / "runtime" / "python" / "python.exe"
    plain_exe.parent.mkdir(parents=True)
    plain_exe.write_bytes(b"")
    assert cdd.resolve_client_root(executable=plain_exe, module_file=module, env={}) is None


def test_resolve_client_root_returns_none_when_unrecognized(tmp_path: Path):
    module = tmp_path / "loose" / "moeflow_client" / "client_data_dir.py"
    module.parent.mkdir(parents=True)
    module.write_text("", encoding="utf-8")
    assert cdd.resolve_client_root(executable=tmp_path / "python.exe", module_file=module, env={}) is None


def test_default_data_dir_for(pkg_root: Path, tmp_path: Path):
    assert cdd.default_data_dir_for(pkg_root) == pkg_root / "data"
    source = tmp_path / "source"
    source.mkdir()
    (source / "run.ps1").write_text("# run\n", encoding="utf-8")
    assert cdd.default_data_dir_for(source) == source / ".demo"
    assert cdd.default_data_dir_for(None) == default_data_dir()


# ===========================================================================
# 2. 指针 / 迁移标记文件
# ===========================================================================
def test_pointer_files_roundtrip_and_clear(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "数据目录 中文 空格"
    target.mkdir()
    old = tmp_path / "旧数据"
    old.mkdir()

    path = cdd.write_location(root, target)
    assert path == root / cdd.LOCATION_FILENAME
    assert path.read_text(encoding="utf-8") == f"{target}\n"
    assert cdd.read_location(root) == target.resolve()
    assert cdd.read_pointer_file(path) == str(target)

    marker = cdd.write_migration(root, old)
    assert marker == root / cdd.MIGRATION_FILENAME
    assert cdd.read_migration_source(root) == old.resolve()

    assert cdd.clear_migration(root) is True
    assert not marker.exists()
    assert cdd.read_migration_source(root) is None
    assert cdd.clear_migration(root) is True  # 幂等

    # 覆盖写指针（旧目标被替换）
    other = tmp_path / "other"
    cdd.write_location(root, other)
    assert cdd.read_location(root) == other.resolve()


def test_pointer_file_tolerates_blank_relative_quoted_and_bom(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir()
    loc = root / cdd.LOCATION_FILENAME
    loc.write_text("\n  \n", encoding="utf-8")
    assert cdd.read_location(root) is None

    loc.write_text("relative\\dir\n", encoding="utf-8")
    assert cdd.read_location(root) is None

    target = tmp_path / "quoted dir"
    loc.write_text(f'"{target}"\n', encoding="utf-8")
    assert cdd.read_location(root) == target.resolve()

    loc.write_bytes(b"\xef\xbb\xbf\n" + str(target).encode("utf-8") + b"\n")  # 带 BOM 的首行空行
    assert cdd.read_location(root) == target.resolve()

    assert cdd.read_location(None) is None
    assert cdd.read_migration_source(None) is None


# ===========================================================================
# 3. GET 状态（data_directory_state）
# ===========================================================================
def test_state_without_pointer(pkg_root: Path, current_dir: Path):
    state = cdd.data_directory_state(current_dir)
    assert state == {
        "current": str(current_dir.resolve()),
        "configured": str(current_dir.resolve()),
        "default": str((pkg_root / "data").resolve()),
        "pending_restart": False,
        "editable": True,
        "package_root": str(pkg_root.resolve()),
        "location_file": str((pkg_root / cdd.LOCATION_FILENAME).resolve()),
        "migration_pending": False,
        "migration_source": None,
    }


def test_state_pointer_and_marker(pkg_root: Path, current_dir: Path, tmp_path: Path):
    target = tmp_path / "new-place"
    target.mkdir()
    cdd.write_location(pkg_root, target)

    state = cdd.data_directory_state(current_dir)
    assert state["configured"] == str(target.resolve())
    assert state["pending_restart"] is True
    assert state["migration_pending"] is False
    assert state["migration_source"] is None

    cdd.write_migration(pkg_root, current_dir)
    state = cdd.data_directory_state(current_dir)
    assert state["migration_pending"] is True
    assert state["migration_source"] == str(current_dir.resolve())


def test_state_marker_without_pending_is_ignored(pkg_root: Path, current_dir: Path):
    # 指针 = 当前目录（无需重启）时，残留迁移标记不算待迁移
    cdd.write_location(pkg_root, current_dir)
    cdd.write_migration(pkg_root, current_dir)
    state = cdd.data_directory_state(current_dir)
    assert state["pending_restart"] is False
    assert state["migration_pending"] is False
    assert state["migration_source"] is None


def test_state_not_editable(current_dir: Path):
    state = cdd.data_directory_state(current_dir, root=None)
    assert state["editable"] is False
    assert state["package_root"] is None
    assert state["location_file"] is None
    assert state["configured"] == str(current_dir.resolve())
    assert state["pending_restart"] is False
    assert state["migration_pending"] is False
    assert state["migration_source"] is None
    assert state["default"] == str(default_data_dir())


# ===========================================================================
# 4. PUT 校验 + 落盘（apply_data_directory_change）
# ===========================================================================
@pytest.mark.parametrize("raw", ["", "   ", None, "relative\\dir", "~\\data"])
def test_apply_rejects_empty_relative_targets(pkg_root: Path, current_dir: Path, raw):
    with pytest.raises(cdd.DataDirectoryError) as excinfo:
        cdd.apply_data_directory_change(current_dir, raw, root=pkg_root)
    assert excinfo.value.code == "DATA_DIR_INVALID"
    assert not (pkg_root / cdd.LOCATION_FILENAME).exists()
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()


def test_apply_rejects_target_that_is_a_file(pkg_root: Path, current_dir: Path, tmp_path: Path):
    target = tmp_path / "a-file"
    target.write_text("x", encoding="utf-8")
    with pytest.raises(cdd.DataDirectoryError) as excinfo:
        cdd.apply_data_directory_change(current_dir, str(target), root=pkg_root)
    assert excinfo.value.code == "DATA_DIR_INVALID"
    assert not (pkg_root / cdd.LOCATION_FILENAME).exists()


def test_apply_requires_editable_root(current_dir: Path, tmp_path: Path):
    with pytest.raises(cdd.DataDirectoryError) as excinfo:
        cdd.apply_data_directory_change(current_dir, str(tmp_path / "target"), root=None)
    assert excinfo.value.code == "DATA_DIR_NOT_EDITABLE"


def test_apply_rejects_nested_targets(pkg_root: Path, current_dir: Path, tmp_path: Path):
    child = current_dir / "child"
    child.mkdir()
    (child / "app.db").write_bytes(b"child-db")  # 即使子目录已有工作区也先报嵌套

    for target in (child, current_dir.parent, tmp_path):
        with pytest.raises(cdd.DataDirectoryError) as excinfo:
            cdd.apply_data_directory_change(current_dir, str(target), root=pkg_root)
        assert excinfo.value.code == "DATA_DIR_NESTED", target
    assert not (pkg_root / cdd.LOCATION_FILENAME).exists()
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()


def test_apply_rejects_nonempty_target_without_app_db(pkg_root: Path, current_dir: Path, tmp_path: Path):
    target = tmp_path / "nonempty"
    target.mkdir()
    (target / "我的笔记.txt").write_text("keep me", encoding="utf-8")

    with pytest.raises(cdd.DataDirectoryError) as excinfo:
        cdd.apply_data_directory_change(current_dir, str(target), root=pkg_root)
    assert excinfo.value.code == "DATA_DIR_NOT_EMPTY"
    assert (target / "我的笔记.txt").read_text(encoding="utf-8") == "keep me"
    assert not (pkg_root / cdd.LOCATION_FILENAME).exists()
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()


def test_apply_same_path_writes_pointer_and_clears_marker(pkg_root: Path, current_dir: Path, tmp_path: Path):
    other = tmp_path / "other"
    other.mkdir()
    cdd.write_location(pkg_root, other)
    cdd.write_migration(pkg_root, other)

    result = cdd.apply_data_directory_change(current_dir, str(current_dir), root=pkg_root)
    assert set(result) == PUT_KEYS
    assert result["mode"] == "same"
    assert result["target_exists"] is True
    assert result["current"] == str(current_dir.resolve())
    assert result["configured"] == str(current_dir.resolve())
    assert result["pending_restart"] is False
    assert result["migration_pending"] is False
    assert result["migration_source"] is None
    assert "无需" in result["message"]
    assert (pkg_root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(current_dir.resolve())
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()


def test_apply_migrate_to_missing_target(pkg_root: Path, current_dir: Path, tmp_path: Path):
    target = tmp_path / "new-parent" / "data"
    result = cdd.apply_data_directory_change(current_dir, str(target), root=pkg_root)

    assert set(result) == PUT_KEYS
    assert result["mode"] == "migrate"
    assert result["target_exists"] is False
    assert target.is_dir() and not any(target.iterdir())  # 只建空目录，运行中不搬数据
    assert result["current"] == str(current_dir.resolve())
    assert result["configured"] == str(target.resolve())
    assert result["pending_restart"] is True
    assert result["migration_pending"] is True
    assert result["migration_source"] == str(current_dir.resolve())
    assert "原数据保留" in result["message"] and "重启" in result["message"]
    assert (pkg_root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(target.resolve())
    assert (pkg_root / cdd.MIGRATION_FILENAME).read_text(encoding="utf-8").strip() == str(current_dir.resolve())
    # 当前目录内容未被移动/删除
    assert (current_dir / "app.db").read_bytes() == b"current-db"
    # 写入探测文件已清理
    assert not list(target.glob(".moeflow-write-test-*"))


def test_apply_migrate_to_existing_empty_target(pkg_root: Path, current_dir: Path, tmp_path: Path):
    target = tmp_path / "empty-target"
    target.mkdir()
    result = cdd.apply_data_directory_change(current_dir, str(target), root=pkg_root)
    assert result["mode"] == "migrate"
    assert result["target_exists"] is True
    assert result["migration_pending"] is True
    assert target.is_dir() and not any(target.iterdir())


def test_apply_use_existing_target(pkg_root: Path, current_dir: Path, tmp_path: Path):
    target = tmp_path / "existing"
    target.mkdir()
    (target / "app.db").write_bytes(b"existing-db")
    (target / "config.toml").write_text("# target\n", encoding="utf-8")

    # 之前可能有一次待迁移设置：use_existing 应把迁移标记清掉
    old_target = tmp_path / "old-target"
    old_target.mkdir()
    cdd.write_location(pkg_root, old_target)
    cdd.write_migration(pkg_root, current_dir)

    result = cdd.apply_data_directory_change(current_dir, str(target), root=pkg_root)
    assert set(result) == PUT_KEYS
    assert result["mode"] == "use_existing"
    assert result["target_exists"] is True
    assert result["configured"] == str(target.resolve())
    assert result["pending_restart"] is True
    assert result["migration_pending"] is False
    assert result["migration_source"] is None
    assert "不会迁移当前数据" in result["message"] or "不迁移" in result["message"]
    assert "app.db" in result["message"]
    assert (pkg_root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(target.resolve())
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()
    assert (target / "app.db").read_bytes() == b"existing-db"
    assert (target / "app.db").read_bytes() != (current_dir / "app.db").read_bytes()


def test_apply_second_change_overwrites_marker_and_same_cancels(pkg_root: Path, current_dir: Path, tmp_path: Path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()

    r1 = cdd.apply_data_directory_change(current_dir, str(first), root=pkg_root)
    assert r1["mode"] == "migrate" and r1["configured"] == str(first.resolve())
    r2 = cdd.apply_data_directory_change(current_dir, str(second), root=pkg_root)
    assert r2["mode"] == "migrate" and r2["configured"] == str(second.resolve())
    assert r2["migration_source"] == str(current_dir.resolve())
    assert (pkg_root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(second.resolve())
    assert (pkg_root / cdd.MIGRATION_FILENAME).read_text(encoding="utf-8").strip() == str(current_dir.resolve())
    # 运行中没有任何目录被搬空/复制
    assert not any(first.iterdir()) and not any(second.iterdir())

    # 改回当前目录 = 取消待生效设置
    r3 = cdd.apply_data_directory_change(current_dir, str(current_dir), root=pkg_root)
    assert r3["mode"] == "same"
    assert r3["pending_restart"] is False
    assert not r3["migration_pending"]
    assert (pkg_root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(current_dir.resolve())
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()


def test_apply_non_writable_target_leaves_no_pointer(pkg_root: Path, current_dir: Path, tmp_path: Path):
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file", encoding="utf-8")
    target = blocker / "sub"  # 父路径是文件 → mkdir 失败
    with pytest.raises(cdd.DataDirectoryError) as excinfo:
        cdd.apply_data_directory_change(current_dir, str(target), root=pkg_root)
    assert excinfo.value.code == "DATA_DIR_NOT_WRITABLE"
    assert not (pkg_root / cdd.LOCATION_FILENAME).exists()
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()


def test_apply_pointer_write_failure_rolls_back_marker(pkg_root: Path, current_dir: Path, tmp_path: Path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir()

    def failing_write_location(root, destination):
        raise OSError("disk full")

    monkeypatch.setattr(cdd, "write_location", failing_write_location)
    with pytest.raises(cdd.DataDirectoryError) as excinfo:
        cdd.apply_data_directory_change(current_dir, str(target), root=pkg_root)
    assert excinfo.value.code == "DATA_DIR_WRITE_FAILED"
    assert not (pkg_root / cdd.LOCATION_FILENAME).exists()
    # 指针写失败时回滚刚写的迁移标记，避免“指针指向空目标却没有迁移标记”
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows 路径大小写不敏感")
def test_apply_same_path_is_case_insensitive_on_windows(pkg_root: Path, current_dir: Path):
    result = cdd.apply_data_directory_change(current_dir, str(current_dir).upper(), root=pkg_root)
    assert result["mode"] == "same"
    assert result["pending_restart"] is False
    assert (pkg_root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(current_dir.resolve())


# ===========================================================================
# 5. 启动迁移（apply_pending_migration）
# ===========================================================================
def test_migration_success_copies_whole_directory_and_keeps_source(pkg_root: Path, tmp_path: Path):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = tmp_path / "new-parent" / "data"
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)
    messages: list[str] = []

    result = cdd.apply_pending_migration(str(target), root=pkg_root, emit=messages.append)

    assert result.mode == "migrated"
    assert result.data_dir == target.resolve()
    assert result.source == source.resolve()
    assert result.target == target.resolve()
    assert "已把旧数据目录完整复制" in result.message
    assert messages == [result.message]
    # 整目录复制（含 DB / 配置 / WebView / 端口文件 / 导出 / 空目录）
    assert _tree(target) == _tree(source)
    assert (target / "app.db").read_bytes() == b"old-db"
    assert (target / "webview" / "Local State").read_text(encoding="utf-8") == "old-webview"
    assert (target / "client_port.txt").read_text(encoding="utf-8").strip() == "54794"
    assert (target / "empty_cache").is_dir()
    # 原目录保留、指针保留、迁移标记清除、临时目录清理
    assert _tree(source) == _tree(_seed_workspace(tmp_path / "expected-old", "old"))
    assert (pkg_root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(target.resolve())
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()
    assert _migration_temps(target) == []


def test_migration_into_existing_empty_target(pkg_root: Path, tmp_path: Path):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = tmp_path / "empty-target"
    target.mkdir()
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)
    messages: list[str] = []

    result = cdd.apply_pending_migration(str(target), root=pkg_root, emit=messages.append)
    assert result.mode == "migrated"
    assert result.data_dir == target.resolve()
    assert _tree(target) == _tree(source)
    assert _tree(source) == _tree(_seed_workspace(tmp_path / "expected-old", "old"))
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()
    assert _migration_temps(target) == []


def test_migration_target_has_app_db_clears_marker_and_keeps_target_data(pkg_root: Path, tmp_path: Path):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = _seed_workspace(tmp_path / "target-data", "target")
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)
    messages: list[str] = []

    result = cdd.apply_pending_migration(str(target), root=pkg_root, emit=messages.append)

    assert result.mode == "already"
    assert result.data_dir == target.resolve()
    assert "已有工作区数据" in result.message
    assert messages == [result.message]
    # 目标已有数据不被旧目录覆盖；旧目录原样保留
    assert (target / "app.db").read_bytes() == b"target-db"
    assert (target / "config.toml").read_text(encoding="utf-8").startswith("[server]")
    assert (source / "app.db").read_bytes() == b"old-db"
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()
    assert (pkg_root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(target.resolve())
    assert _migration_temps(target) == []


def test_migration_target_nonempty_without_app_db_falls_back(pkg_root: Path, tmp_path: Path):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = tmp_path / "busy-target"
    target.mkdir()
    (target / "别动我.txt").write_text("mine", encoding="utf-8")
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)
    messages: list[str] = []

    result = cdd.apply_pending_migration(str(target), root=pkg_root, emit=messages.append)

    assert result.mode == "fallback"
    assert result.data_dir == source.resolve()  # 本次回退旧目录，不启动在空/冲突目标上
    assert "迁移失败" in result.message and "回退" in result.message
    assert messages == [result.message]
    assert (target / "别动我.txt").read_text(encoding="utf-8") == "mine"
    assert not (target / "app.db").exists()
    assert (pkg_root / cdd.MIGRATION_FILENAME).exists()  # 保留标记，下次可重试
    assert (source / "app.db").read_bytes() == b"old-db"
    assert _migration_temps(target) == []


def test_migration_copy_failure_cleans_temp_and_falls_back(pkg_root: Path, tmp_path: Path, monkeypatch):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = tmp_path / "new-data"
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)
    messages: list[str] = []

    def failing_copytree(src, dst, *args, **kwargs):
        Path(dst).mkdir(parents=True, exist_ok=True)
        (Path(dst) / "half.txt").write_text("partial", encoding="utf-8")
        raise OSError("simulated copy failure")

    monkeypatch.setattr(cdd.shutil, "copytree", failing_copytree)

    result = cdd.apply_pending_migration(str(target), root=pkg_root, emit=messages.append)

    assert result.mode == "fallback"
    assert result.data_dir == source.resolve()
    assert "simulated copy failure" in result.message
    assert not target.exists()  # 目标未落位
    assert _migration_temps(target) == []  # 半成品临时目录已清理
    assert (pkg_root / cdd.MIGRATION_FILENAME).exists()  # 保留标记
    assert (source / "app.db").read_bytes() == b"old-db"


def test_migration_replace_failure_cleans_temp_and_falls_back(pkg_root: Path, tmp_path: Path, monkeypatch):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = tmp_path / "new-data"
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)
    messages: list[str] = []

    def failing_replace(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(cdd.os, "replace", failing_replace)

    result = cdd.apply_pending_migration(str(target), root=pkg_root, emit=messages.append)

    assert result.mode == "fallback"
    assert result.data_dir == source.resolve()
    assert "simulated replace failure" in result.message
    assert not target.exists()
    assert _migration_temps(target) == []
    assert (pkg_root / cdd.MIGRATION_FILENAME).exists()
    assert _tree(source) == _tree(_seed_workspace(tmp_path / "expected-old", "old"))


def test_migration_explicit_other_data_dir_skips(pkg_root: Path, tmp_path: Path):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = tmp_path / "new-data"
    other = tmp_path / "explicit-other"
    other.mkdir()
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)
    messages: list[str] = []

    result = cdd.apply_pending_migration(str(other), root=pkg_root, emit=messages.append)

    assert result.mode == "none"
    assert result.data_dir == other.resolve()
    assert "不执行迁移" in result.message
    assert not target.exists()
    assert (pkg_root / cdd.MIGRATION_FILENAME).exists()  # 不动标记
    assert (pkg_root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(target.resolve())
    assert _tree(source) == _tree(_seed_workspace(tmp_path / "expected-old", "old"))


def test_migration_default_uses_pointer(pkg_root: Path, tmp_path: Path):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = tmp_path / "new-data"
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)

    result = cdd.apply_pending_migration(None, root=pkg_root, emit=lambda _message: None)

    assert result.mode == "migrated"
    assert result.data_dir == target.resolve()
    assert (target / "app.db").read_bytes() == b"old-db"
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()


def test_migration_pointer_without_marker_just_uses_pointer(pkg_root: Path, tmp_path: Path):
    target = tmp_path / "configured"
    target.mkdir()
    cdd.write_location(pkg_root, target)

    result = cdd.apply_pending_migration(None, root=pkg_root, emit=lambda _message: None)
    assert result.mode == "use_pointer"
    assert result.data_dir == target.resolve()
    assert target.is_dir() and not any(target.iterdir())


def test_migration_without_pointer_returns_requested(pkg_root: Path, tmp_path: Path):
    assert cdd.apply_pending_migration(None, root=pkg_root, emit=None).data_dir is None
    assert cdd.apply_pending_migration(None, root=pkg_root, emit=None).mode == "none"
    requested = tmp_path / "explicit"
    result = cdd.apply_pending_migration(str(requested), root=pkg_root, emit=None)
    assert result.mode == "none"
    assert result.data_dir == requested.resolve()


def test_migration_env_data_dir_is_treated_as_explicit(pkg_root: Path, tmp_path: Path, monkeypatch):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = tmp_path / "new-data"
    other = tmp_path / "env-other"
    other.mkdir()
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)
    monkeypatch.setenv(cdd.ENV_DATA_DIR, str(other))

    result = cdd.apply_pending_migration(None, root=pkg_root, emit=None)
    assert result.mode == "none"
    assert result.data_dir == other.resolve()
    assert not target.exists()
    assert (pkg_root / cdd.MIGRATION_FILENAME).exists()


def test_migration_source_missing_uses_target_and_keeps_marker(pkg_root: Path, tmp_path: Path):
    target = tmp_path / "new-data"
    target.mkdir()
    missing = tmp_path / "vanished-old"
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, missing)
    messages: list[str] = []

    result = cdd.apply_pending_migration(str(target), root=pkg_root, emit=messages.append)

    assert result.mode == "source_missing"
    assert result.data_dir == target.resolve()
    assert "不存在" in result.message
    assert not any(target.iterdir())
    assert (pkg_root / cdd.MIGRATION_FILENAME).exists()  # 保留标记供排查
    assert messages == [result.message]


def test_migration_source_missing_but_target_has_app_db_clears_marker(pkg_root: Path, tmp_path: Path):
    target = _seed_workspace(tmp_path / "target-data", "target")
    missing = tmp_path / "vanished-old"
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, missing)

    result = cdd.apply_pending_migration(str(target), root=pkg_root, emit=None)
    assert result.mode == "already"
    assert result.data_dir == target.resolve()
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()
    assert (target / "app.db").read_bytes() == b"target-db"


def test_migration_manual_nested_pointer_falls_back(pkg_root: Path, tmp_path: Path):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = source / "inner"  # 手工把指针改成旧目录的子目录（API 会拒绝，启动侧也要兜底）
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)
    messages: list[str] = []

    result = cdd.apply_pending_migration(str(target), root=pkg_root, emit=messages.append)

    assert result.mode == "fallback"
    assert result.data_dir == source.resolve()
    assert "嵌套" in result.message
    assert not target.exists()
    assert (pkg_root / cdd.MIGRATION_FILENAME).exists()
    assert _tree(source) == _tree(_seed_workspace(tmp_path / "expected-old", "old"))


def test_migration_target_is_file_falls_back(pkg_root: Path, tmp_path: Path):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = tmp_path / "target-file"
    target.write_text("not a dir", encoding="utf-8")
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)

    result = cdd.apply_pending_migration(str(target), root=pkg_root, emit=None)
    assert result.mode == "fallback"
    assert result.data_dir == source.resolve()
    assert target.read_text(encoding="utf-8") == "not a dir"
    assert (pkg_root / cdd.MIGRATION_FILENAME).exists()


# ===========================================================================
# 6. API（GET / PUT / POST open）
# ===========================================================================
@pytest.fixture
def api_app(tmp_path: Path, monkeypatch):
    root = tmp_path / "package"
    (root / "app" / "moeflow_client").mkdir(parents=True)
    monkeypatch.setenv(cdd.ENV_PACKAGE_ROOT, str(root))
    current = tmp_path / "current"
    app = create_app(data_dir=current)
    try:
        yield types.SimpleNamespace(
            app=app,
            api=Api(app),
            root=root,
            current=current,
            tmp=tmp_path,
        )
    finally:
        app.state.db.close()


def test_api_get_fields(api_app):
    res = api_app.api.get("/client/data-directory")
    assert res.status_code == 200, res.text
    body = res.json()
    assert set(body) == GET_KEYS
    assert body["current"] == str(api_app.current.resolve())
    assert body["configured"] == str(api_app.current.resolve())
    assert body["default"] == str((api_app.root / "data").resolve())
    assert body["pending_restart"] is False
    assert body["editable"] is True
    assert body["package_root"] == str(api_app.root.resolve())
    assert body["location_file"] == str((api_app.root / cdd.LOCATION_FILENAME).resolve())
    assert body["migration_pending"] is False
    assert body["migration_source"] is None


def test_api_get_not_editable_when_root_missing(api_app, monkeypatch):
    monkeypatch.setattr(cdd, "client_root", lambda: None)
    res = api_app.api.get("/client/data-directory")
    assert res.status_code == 200
    body = res.json()
    assert body["editable"] is False
    assert body["package_root"] is None
    assert body["location_file"] is None
    assert body["configured"] == str(api_app.current.resolve())
    assert body["default"] == str(default_data_dir())


def test_api_put_migrate_same_use_existing_flow(api_app):
    api = api_app.api
    tmp = api_app.tmp
    target = tmp / "future" / "data"

    res = api.put("/client/data-directory", json={"path": str(target)})
    assert res.status_code == 200, res.text
    body = res.json()
    assert set(body) == PUT_KEYS
    assert body["mode"] == "migrate"
    assert body["target_exists"] is False
    assert body["current"] == str(api_app.current.resolve())
    assert body["configured"] == str(target.resolve())
    assert body["pending_restart"] is True
    assert body["migration_pending"] is True
    assert body["migration_source"] == str(api_app.current.resolve())
    assert "原数据保留" in body["message"] and "重启" in body["message"]
    assert target.is_dir() and not any(target.iterdir())  # 运行中不搬数据
    assert (api_app.root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(target.resolve())
    assert (api_app.root / cdd.MIGRATION_FILENAME).read_text(encoding="utf-8").strip() == str(api_app.current.resolve())

    # GET 反映待重启 / 待迁移
    got = api.get("/client/data-directory").json()
    assert got["pending_restart"] is True and got["migration_pending"] is True
    assert got["configured"] == str(target.resolve())
    assert got["migration_source"] == str(api_app.current.resolve())

    # 改到已有工作区的目录 → use_existing，清迁移标记
    existing = tmp / "existing-work"
    existing.mkdir()
    (existing / "app.db").write_bytes(b"existing-db")
    res = api.put("/client/data-directory", json={"path": str(existing)})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["mode"] == "use_existing"
    assert body["target_exists"] is True
    assert body["configured"] == str(existing.resolve())
    assert body["pending_restart"] is True
    assert body["migration_pending"] is False
    assert body["migration_source"] is None
    assert "app.db" in body["message"]
    assert (api_app.root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(existing.resolve())
    assert not (api_app.root / cdd.MIGRATION_FILENAME).exists()

    # 改回当前目录 → same，清指针目标/标记
    res = api.put("/client/data-directory", json={"path": str(api_app.current)})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["mode"] == "same"
    assert body["pending_restart"] is False
    assert body["migration_pending"] is False
    assert body["message"]
    assert (api_app.root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(api_app.current.resolve())
    assert not (api_app.root / cdd.MIGRATION_FILENAME).exists()


def test_api_put_migrate_existing_empty_target(api_app):
    target = api_app.tmp / "empty-target"
    target.mkdir()
    res = api_app.api.put("/client/data-directory", json={"path": str(target)})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["mode"] == "migrate"
    assert body["target_exists"] is True
    assert target.is_dir() and not any(target.iterdir())


def test_api_put_rejects_not_empty_without_app_db(api_app):
    target = api_app.tmp / "nonempty"
    target.mkdir()
    (target / "notes.txt").write_text("keep", encoding="utf-8")
    res = api_app.api.put("/client/data-directory", json={"path": str(target)})
    assert res.status_code == 422
    assert res.json()["code"] == "DATA_DIR_NOT_EMPTY"
    assert res.json()["message"]
    assert not (api_app.root / cdd.LOCATION_FILENAME).exists()
    assert not (api_app.root / cdd.MIGRATION_FILENAME).exists()
    assert (target / "notes.txt").read_text(encoding="utf-8") == "keep"


def test_api_put_rejects_nested(api_app):
    child = api_app.current / "child"
    child.mkdir()
    for target in (child, api_app.tmp):
        res = api_app.api.put("/client/data-directory", json={"path": str(target)})
        assert res.status_code == 422, res.text
        assert res.json()["code"] == "DATA_DIR_NESTED"
    assert not (api_app.root / cdd.LOCATION_FILENAME).exists()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"path": ""},
        {"path": "   "},
        {"path": "relative/path"},
        {"path": None},
    ],
)
def test_api_put_rejects_invalid_payloads(api_app, payload):
    res = api_app.api.put("/client/data-directory", json=payload)
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "DATA_DIR_INVALID"
    assert not (api_app.root / cdd.LOCATION_FILENAME).exists()


def test_api_put_rejects_target_file(api_app):
    target = api_app.tmp / "file-target"
    target.write_text("x", encoding="utf-8")
    res = api_app.api.put("/client/data-directory", json={"path": str(target)})
    assert res.status_code == 422
    assert res.json()["code"] == "DATA_DIR_INVALID"


def test_api_put_without_body_is_invalid(api_app):
    res = api_app.api.put("/client/data-directory")
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "DATA_DIR_INVALID"
    assert not (api_app.root / cdd.LOCATION_FILENAME).exists()


def test_api_put_not_editable(api_app, monkeypatch):
    monkeypatch.setattr(cdd, "client_root", lambda: None)
    res = api_app.api.put("/client/data-directory", json={"path": str(api_app.tmp / "target")})
    assert res.status_code == 422
    assert res.json()["code"] == "DATA_DIR_NOT_EDITABLE"
    assert not (api_app.root / cdd.LOCATION_FILENAME).exists()


def test_api_put_non_writable_target_is_422(api_app):
    blocker = api_app.tmp / "blocker-file"
    blocker.write_text("x", encoding="utf-8")
    res = api_app.api.put("/client/data-directory", json={"path": str(blocker / "sub")})
    assert res.status_code == 422
    assert res.json()["code"] == "DATA_DIR_NOT_WRITABLE"


def test_api_put_write_failure_is_500(api_app, monkeypatch):
    target = api_app.tmp / "target"
    target.mkdir()

    def failing_write_location(root, destination):
        raise OSError("disk full")

    monkeypatch.setattr(cdd, "write_location", failing_write_location)
    res = api_app.api.put("/client/data-directory", json={"path": str(target)})
    assert res.status_code == 500
    assert res.json()["code"] == "DATA_DIR_WRITE_FAILED"
    assert not (api_app.root / cdd.LOCATION_FILENAME).exists()
    assert not (api_app.root / cdd.MIGRATION_FILENAME).exists()


def test_api_open_current_default(api_app, monkeypatch):
    calls: list[Path] = []

    def fake_open(directory: Path):
        calls.append(Path(directory))
        return True, ""

    monkeypatch.setattr(client_data_api, "_open_folder", fake_open)
    for kwargs in ({}, {"json": {"which": "current"}}):
        res = api_app.api.post("/client/data-directory/open", **kwargs)
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["opened"] is True
        assert body["message"] == ""
        assert Path(body["dir"]) == api_app.current.resolve()
    assert calls == [api_app.current.resolve(), api_app.current.resolve()]


def test_api_open_configured_target(api_app, monkeypatch):
    calls: list[Path] = []

    def fake_open(directory: Path):
        calls.append(Path(directory))
        return True, ""

    monkeypatch.setattr(client_data_api, "_open_folder", fake_open)
    target = api_app.tmp / "future-target"
    assert api_app.api.put("/client/data-directory", json={"path": str(target)}).status_code == 200

    res = api_app.api.post("/client/data-directory/open", json={"which": "configured"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["opened"] is True
    assert Path(body["dir"]) == target.resolve()
    assert calls == [target.resolve()]


def test_api_open_configured_missing_reports_not_raises(api_app, monkeypatch):
    calls: list[Path] = []
    monkeypatch.setattr(client_data_api, "_open_folder", lambda directory: (calls.append(Path(directory)) or True, ""))
    missing = api_app.tmp / "not-created-yet"
    cdd.write_location(api_app.root, missing)

    res = api_app.api.post("/client/data-directory/open", json={"which": "configured"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["opened"] is False
    assert Path(body["dir"]) == missing.resolve()
    assert "不存在" in body["message"]
    assert calls == []  # 不去打开不存在的目录


def test_api_open_failure_is_reported(api_app, monkeypatch):
    monkeypatch.setattr(client_data_api, "_open_folder", lambda directory: (False, "OSError: no shell"))
    res = api_app.api.post("/client/data-directory/open", json={"which": "current"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["opened"] is False
    assert "no shell" in body["message"]
    assert Path(body["dir"]) == api_app.current.resolve()


@pytest.mark.parametrize("which", ["other", "configured/../current", 1, 0, False])
def test_api_open_invalid_which(api_app, which):
    res = api_app.api.post("/client/data-directory/open", json={"which": which})
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "DATA_DIR_INVALID"


def test_put_migrate_then_restart_get_reflects_new_current(api_app, tmp_path: Path):
    """PUT migrate → 启动迁移 → 新 app（新 current）GET：pending 清零、迁移标记清除。"""
    api = api_app.api
    target = tmp_path / "after-restart"
    assert api.put("/client/data-directory", json={"path": str(target)}).status_code == 200

    api_app.app.state.db.close()  # 模拟关闭旧客户端（释放 SQLite）
    result = cdd.apply_pending_migration(str(target), root=api_app.root, emit=None)
    assert result.mode == "migrated"
    assert (target / "app.db").is_file()

    new_app = create_app(data_dir=target)
    try:
        body = Api(new_app).get("/client/data-directory").json()
        assert body["current"] == str(target.resolve())
        assert body["configured"] == str(target.resolve())
        assert body["pending_restart"] is False
        assert body["migration_pending"] is False
        assert body["migration_source"] is None
    finally:
        new_app.state.db.close()


# ===========================================================================
# 7. 启动器 / 使用说明 / run.ps1
# ===========================================================================
@pytest.fixture(scope="module")
def package_script():
    if not PACKAGE_SCRIPT.is_file():
        pytest.skip(f"打包脚本不存在: {PACKAGE_SCRIPT}")
    spec = importlib.util.spec_from_file_location("round24_package_client", PACKAGE_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generated_launchers_read_pointer_and_set_package_root(package_script):
    pointer_line = (
        'if exist "%MOEFLOW_ROOT%\\data_location.txt" '
        'for /f "usebackq delims=" %%D in ("%MOEFLOW_ROOT%\\data_location.txt") '
        'do set "MOEFLOW_DATA_DIR=%%D"'
    )
    for browser_only in (False, True):
        text = package_script.build_launcher(browser_only=browser_only, with_models=False, with_psd=False)
        assert 'set "MOEFLOW_PACKAGE_ROOT=%MOEFLOW_ROOT%"' in text
        assert pointer_line in text
        default_idx = text.index('set "MOEFLOW_DATA_DIR=%MOEFLOW_ROOT%\\data"')
        package_root_idx = text.index('set "MOEFLOW_PACKAGE_ROOT=%MOEFLOW_ROOT%"')
        pointer_idx = text.index(pointer_line)
        mkdir_idx = text.index('if not exist "%MOEFLOW_DATA_DIR%" mkdir "%MOEFLOW_DATA_DIR%"')
        run_idx = text.index('"%MOEFLOW_PYTHON%" -m moeflow_client --data-dir "%MOEFLOW_DATA_DIR%"')
        # 默认 data → 读取 data_location.txt 覆盖 → mkdir → 启动
        assert package_root_idx < pointer_idx
        assert default_idx < pointer_idx < mkdir_idx < run_idx

        run_line = next(line for line in text.splitlines() if "moeflow_client --data-dir" in line)
        # 追加的 %*（可含 --data-dir）在固定 --data-dir 之后 → argparse 后者优先生效
        assert run_line.endswith("%*")
        assert ("--serve-only" in run_line) is browser_only
        assert "MOEFLOW_PACKAGE_ROOT" in text


def test_both_launchers_are_generated_by_package_script():
    if not PACKAGE_SCRIPT.is_file():
        pytest.skip("内部便携打包脚本不在公开仓库中")
    source = PACKAGE_SCRIPT.read_text(encoding="utf-8")
    assert '"启动 MoeFlow 测试版.cmd": build_launcher(browser_only=False' in source
    assert '"启动 MoeFlow 测试版-浏览器模式.cmd": build_launcher(browser_only=True' in source


def test_readme_documents_round24_data_directory(package_script):
    info = {
        "app_version": "9.9.9-test",
        "built_at_local": "2026-12-29T00:00:00+08:00",
        "package_name": "MoeFlow-test",
        "included": {"models": False, "psd_studio": False},
        "versions": {"python": "3.11.15", "node": None, "psd_studio": None},
        "frontend": {"source_build_mtime_utc": None, "index_sha256": "0" * 64},
    }
    text = package_script.build_readme_md(info)
    assert "Round24 本地数据目录可修改" in text
    assert "data_location.txt" in text
    assert "data_migration.txt" in text
    assert "重启客户端生效" in text
    assert "原数据保留" in text
    assert "不迁移" in text
    assert "--data-dir" in text
    # 指针文件与临时 --data-dir 覆盖都有说明
    assert "仍覆盖指针" in text
    # 旧文案「想换位置」已更新为设置页说明
    assert "想换位置：在命令行把" not in text


def test_run_ps1_reads_pointer_when_no_datadir_and_sets_package_root():
    text = (CLIENT_ROOT / "run.ps1").read_text(encoding="utf-8")
    assert "$env:MOEFLOW_PACKAGE_ROOT = $root" in text
    assert "data_location.txt" in text
    assert "Get-Content -LiteralPath $locationFile -Encoding UTF8 | Where-Object { $_.Trim() } | Select-Object -First 1" in text
    guard_idx = text.index("if (-not $DataDir) {")
    read_idx = text.index("Get-Content -LiteralPath $locationFile")
    demo_idx = text.index('$DataDir = Join-Path $root ".demo"')
    run_args_idx = text.index('$runArgs = @("-m", "moeflow_client", "--data-dir", $DataDir)')
    # 未显式 -DataDir → 读指针 → 没有才用 .demo → 传给 python
    assert guard_idx < read_idx < demo_idx < run_args_idx
    assert text.count('$DataDir = Join-Path $root ".demo"') == 1


# ===========================================================================
# 8. __main__.main 启动顺序（迁移先于 resolve_settings / create_app）
# ===========================================================================
def _capture_main(monkeypatch, settings_data_dir: Path):
    """把 main 的副作用替换为捕获：resolve_settings / create_app / banner / run_http。"""
    captured: dict[str, object] = {}
    settings = types.SimpleNamespace(
        data_dir=Path(settings_data_dir),
        db_path=Path(settings_data_dir) / "app.db",
        server=types.SimpleNamespace(configured=False, url=None, api_prefix="", timeout_s=60.0),
    )

    def fake_resolve_settings(data_dir=None, *args, **kwargs):
        captured["resolve_arg"] = data_dir
        captured["app_db_at_resolve"] = bool(data_dir) and (Path(data_dir) / "app.db").is_file()
        return settings

    def fake_create_app(**kwargs):
        captured["create_app_kwargs"] = kwargs
        return object()

    monkeypatch.setattr(main_mod, "resolve_settings", fake_resolve_settings)
    monkeypatch.setattr(main_mod, "create_app", fake_create_app)
    monkeypatch.setattr(main_mod, "_print_banner", lambda *a, **k: None)
    monkeypatch.setattr(main_mod, "run_http", lambda app, host, port: captured.setdefault("run_http", (host, port)))
    return captured


def test_main_applies_pending_migration_before_resolve_settings(pkg_root: Path, tmp_path: Path, monkeypatch):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = tmp_path / "new-parent" / "data"
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)
    captured = _capture_main(monkeypatch, target)

    rc = main_mod.main(["--data-dir", str(target), "--serve-only", "--port", "51234"])

    assert rc == 0
    assert Path(captured["resolve_arg"]) == target.resolve()
    # resolve_settings 被调用时 app.db 已在目标目录（迁移先于打开 DB / WebView）
    assert captured["app_db_at_resolve"] is True
    assert captured["create_app_kwargs"]["data_dir"] == target.resolve()
    assert (target / "app.db").read_bytes() == b"old-db"
    assert (target / "webview" / "Local State").is_file()
    assert (source / "app.db").read_bytes() == b"old-db"  # 旧目录保留
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()
    assert (pkg_root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(target.resolve())


def test_main_explicit_other_data_dir_skips_pending_migration(pkg_root: Path, tmp_path: Path, monkeypatch):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = tmp_path / "new-data"
    other = tmp_path / "other"
    other.mkdir()
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)
    captured = _capture_main(monkeypatch, other)

    rc = main_mod.main(
        ["--data-dir", str(other), "--serve-only", "--port", "51234", "--log-level", "WARNING"]
    )

    assert rc == 0
    assert Path(captured["resolve_arg"]) == other.resolve()
    assert not target.exists()
    assert (pkg_root / cdd.MIGRATION_FILENAME).exists()  # 不动标记
    assert (pkg_root / cdd.LOCATION_FILENAME).read_text(encoding="utf-8").strip() == str(target.resolve())
    assert (source / "app.db").read_bytes() == b"old-db"


def test_main_without_data_dir_uses_pointer_and_migrates(pkg_root: Path, tmp_path: Path, monkeypatch):
    source = _seed_workspace(tmp_path / "old-data", "old")
    target = tmp_path / "configured-target"
    cdd.write_location(pkg_root, target)
    cdd.write_migration(pkg_root, source)
    captured = _capture_main(monkeypatch, target)

    rc = main_mod.main(["--serve-only", "--port", "51234"])

    assert rc == 0
    assert Path(captured["resolve_arg"]) == target.resolve()
    assert captured["app_db_at_resolve"] is True
    assert (target / "app.db").read_bytes() == b"old-db"
    assert not (pkg_root / cdd.MIGRATION_FILENAME).exists()
