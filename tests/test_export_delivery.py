"""task-260：工具条「导出」投递端 —— 存到客户端工作区文件夹 / 打开文件夹 测试。

覆盖：
* `save-to-workspace`：把已生成导出复制到 `<工作区>/exports/<项目名>/<中文文件名>`；
  文件内容一致、在原 `exports/<oid>/` 仍保留、重复保存覆盖同名、PSD 友好文件名、
  非法/跨项目 output、源文件缺失、项目名安全化（不逃出 exports 根）；
* `open-folder`：打开 `<工作区>/exports/<项目名>/`（monkeypatch `_open_folder`，不弹真实窗口）；
  失败如实返回 opened=false + message；非本项目 output → 404。
* `open-file`（R26）：用系统默认程序打开导出的主文件（monkeypatch `_open_file`，不弹真实窗口）；
  优先工作区投递副本、缺失回退原导出文件；路径限定在 exports 根内；缺失/打开失败 → 200 opened=false；
  非本项目 output → 404；无 output_id 时取最近一次导出。
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_v1compat import (  # noqa: E402
    Api,
    api,
    app,
    make_png,
    new_project,
    upload_file,
)

from moeflow_client.api import export_delivery as ed  # noqa: E402


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _make_zip_output(api: Api, app, *, name: str = "自动工具条测试项目"):
    pid = new_project(api, name=name)["id"]
    upload_file(api, pid, "P01.png", make_png(60, 80))
    res = api.post(f"/projects/{pid}/outputs", json={"type": 0})
    assert res.status_code == 200, res.text
    outputs = res.json()
    assert len(outputs) == 1, outputs
    out = outputs[0]
    assert out["status"] == 4 and out["link"] and out["file_name"].endswith(".zip")
    return pid, out


def _save(api: Api, pid: str, oid: str):
    return api.post(
        "/automation/exports/save-to-workspace",
        json={"project_id": pid, "output_id": oid},
    )


def _make_fake_psd_output(api: Api, app, *, name: str = "PSD 文件夹测试"):
    """不改真实 PSD 生成：先建普通导出，再把文件替换为 PSD ZIP、记录改成 type=3。"""
    pid, out = _make_zip_output(api, app, name=name)
    row = app.state.db.query_one("SELECT * FROM output WHERE oid = ?", (out["id"],))
    src = app.state.storage.root / "exports" / out["id"] / str(row["stored_name"])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("PSD/0001.psd", b"8BPS-fake")
        zf.writestr("PSD/0002.psd", b"8BPS-fake-2")
        zf.writestr("manifest.json", '{"pages":2}')
        zf.writestr("说明.txt", "PSD 说明")
    src.write_bytes(buf.getvalue())
    file_name = f"{name} - 简体中文 - PSD.zip"
    with app.state.db.transaction() as conn:
        conn.execute(
            "UPDATE output SET type = 3, file_name = ? WHERE oid = ?",
            (file_name, out["id"]),
        )
    return pid, out["id"], file_name


# ---------------------------------------------------------------------------
# 1. 纯函数：安全化 / 目录
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "fallback", "expected"),
    [
        ("我的漫画", "x", "我的漫画"),
        ("  a  b  ", "x", "a b"),
        ('a/b\\c:d*e?f"g<h>i|j', "x", "a_b_c_d_e_f_g_h_i_j"),
        ("...", "x", "x"),
        ("", "x", "x"),
        (None, "x", "x"),
    ],
)
def test_safe_component(raw, fallback, expected):
    assert ed._safe_component(raw, fallback) == expected


def test_project_dir_stays_inside_exports(tmp_path):
    storage = SimpleNamespace(root=tmp_path)
    for name in ("../../evil", "..\\..\\evil", "/etc/passwd", "C:\\Windows", "..", ""):
        directory = ed._project_dir(storage, name)
        root = (tmp_path / "exports").resolve()
        assert directory == root or root in directory.parents, (name, directory)
        assert directory.name not in {"", ".", ".."}


# ---------------------------------------------------------------------------
# 2. save-to-workspace
# ---------------------------------------------------------------------------
def test_save_to_workspace_copies_friendly_file(app, api):
    pid, out = _make_zip_output(api, app, name="我的漫画")
    oid = out["id"]
    res = _save(api, pid, oid)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["saved"] is True
    assert body["project_id"] == pid
    assert body["output_id"] == oid
    assert body["file_name"] == out["file_name"]  # 中文下载名原样（安全字符）
    assert body["file_name"].endswith(".zip")

    root = (app.state.storage.root / "exports").resolve()
    dest = Path(body["path"])
    assert dest.is_file()
    assert dest.resolve().parent == Path(body["dir"]).resolve()
    assert dest.resolve().parent == root / "我的漫画"
    assert root in dest.resolve().parents
    assert body["relative_path"] == f"exports/我的漫画/{out['file_name']}"
    assert body["size_kb"] >= 1

    # 内容 = 原导出文件（exports/<oid>/<stored>）字节；原导出仍在
    row = app.state.db.query_one("SELECT * FROM output WHERE oid = ?", (oid,))
    src = root / oid / str(row["stored_name"])
    assert src.is_file() and src.read_bytes() == dest.read_bytes()
    assert app.state.db.query_one("SELECT oid FROM output WHERE oid = ?", (oid,)) is not None


def test_save_to_workspace_overwrites_same_name(app, api):
    pid, out = _make_zip_output(api, app, name="覆盖测试")
    first = _save(api, pid, out["id"])
    assert first.status_code == 200
    first_body = first.json()
    # 改动目标文件，确认第二次保存会覆盖回导出内容
    dest = Path(first_body["path"])
    dest.write_bytes(b"stale")
    second = _save(api, pid, out["id"])
    assert second.status_code == 200
    second_body = second.json()
    assert second_body["path"] == first_body["path"]
    assert Path(second_body["path"]).read_bytes() != b"stale"
    files = [p for p in Path(second_body["dir"]).iterdir() if p.is_file()]
    assert len(files) == 1 and files[0].name == second_body["file_name"]
    assert not list(Path(second_body["dir"]).glob("*.tmp"))


def test_save_to_workspace_uses_psd_friendly_name(app, api):
    """PSD 输出（file_name = `<项目> - <语言> - PSD.zip`）保存时保留其友好文件名。"""
    pid, out = _make_zip_output(api, app, name="PSD 测试")
    row = app.state.db.query_one("SELECT * FROM output WHERE oid = ?", (out["id"],))
    psd_name = "PSD 测试 - 简体中文 - PSD.zip"
    with app.state.db.transaction() as conn:
        conn.execute("UPDATE output SET file_name = ? WHERE oid = ?", (psd_name, out["id"]))
    body = _save(api, pid, out["id"]).json()
    assert body["file_name"] == psd_name
    assert Path(body["path"]).name == psd_name
    assert Path(body["path"]).is_file()


def test_save_to_workspace_copies_primary_and_font_variant(app, api):
    """Round24：文本类导出有带字体版 txt 时，一次保存应同时投递主文件 + 带字体版。"""
    pid, out = _make_zip_output(api, app, name="字体版测试")
    row = app.state.db.query_one("SELECT * FROM output WHERE oid = ?", (out["id"],))
    src_dir = app.state.storage.root / "exports" / out["id"]
    primary = src_dir / str(row["stored_name"])
    font_name = "字体版测试 - 简体中文 - 译文.txt"
    font_stored = f"{out['id']}.fonts.txt"
    (src_dir / font_stored).write_bytes(b"fonts-variant-content")
    with app.state.db.transaction() as conn:
        conn.execute(
            "UPDATE output SET font_file_name = ?, font_stored_name = ?, font_size_kb = 1 WHERE oid = ?",
            (font_name, font_stored, out["id"]),
        )
    res = _save(api, pid, out["id"])
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["saved"] is True
    assert body["file_name"] == out["file_name"]
    assert body["font_file_name"] == font_name
    assert Path(body["font_path"]).is_file()
    assert Path(body["path"]).read_bytes() == primary.read_bytes()
    assert Path(body["font_path"]).read_bytes() == b"fonts-variant-content"
    assert [f["kind"] for f in body["files"]] == ["primary", "fonts"]
    assert Path(body["font_path"]).parent == Path(body["dir"])
    # 目录里恰好两份投递文件（不含隐藏临时文件）
    visible = sorted(p.name for p in Path(body["dir"]).iterdir() if p.is_file() and not p.name.startswith("."))
    assert visible == sorted([body["file_name"], font_name])


def test_save_blob_to_workspace_for_browser_generated_export(api, app):
    """Round24：浏览器内生成的 ID 文本（base64 JSON）保存到工作区 exports/<项目名>/。"""
    import base64

    pid = new_project(api, name="ID 浏览器导出")["id"]
    raw = "框1\t测试译文\n".encode("utf-8")
    res = api.post(
        "/automation/exports/save-blob-to-workspace",
        json={
            "project_id": pid,
            "file_name": "ID 浏览器导出 - 简体中文 - ID.txt",
            "content_base64": base64.b64encode(raw).decode("ascii"),
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["saved"] is True and body["output_id"] == ""
    dest = Path(body["path"])
    assert dest.is_file() and dest.read_bytes() == raw
    assert dest.parent == (app.state.storage.root / "exports" / "ID 浏览器导出").resolve()
    assert body["files"][0]["kind"] == "primary"
    # 非法 base64 / 空内容 → 422
    r = api.post(
        "/automation/exports/save-blob-to-workspace",
        json={"project_id": pid, "file_name": "x.txt", "content_base64": "!!!not-base64!!!"},
    )
    assert r.status_code == 422 and r.json()["code"] == "EXPORT_BLOB_INVALID"
    r = api.post(
        "/automation/exports/save-blob-to-workspace",
        json={"project_id": pid, "file_name": "x.txt", "content_base64": ""},
    )
    assert r.status_code == 422 and r.json()["code"] == "EXPORT_BLOB_EMPTY"


def test_save_to_workspace_errors(app, api):
    pid, out = _make_zip_output(api, app, name="错误测试")
    # 不存在的 output → 404
    res = _save(api, pid, "o_" + "0" * 26)
    assert res.status_code == 404 and res.json()["code"] == "OUTPUT_NOT_FOUND"
    # 跨项目 output → 404
    other_pid, other_out = _make_zip_output(api, app, name="另一个项目")
    res = _save(api, pid, other_out["id"])
    assert res.status_code == 404
    # 项目不存在 → 404
    res = _save(api, "p_" + "0" * 26, out["id"])
    assert res.status_code == 404

    # 源导出文件被删 → 404 EXPORT_FILE_NOT_FOUND
    row = app.state.db.query_one("SELECT * FROM output WHERE oid = ?", (out["id"],))
    src = app.state.storage.root / "exports" / out["id"] / str(row["stored_name"])
    src.unlink()
    res = _save(api, pid, out["id"])
    assert res.status_code == 404 and res.json()["code"] == "EXPORT_FILE_NOT_FOUND"


# ---------------------------------------------------------------------------
# 3. open-folder
# ---------------------------------------------------------------------------
def test_open_folder_uses_project_export_dir(app, api, monkeypatch):
    pid, out = _make_zip_output(api, app, name="打开文件夹测试")
    calls: list[Path] = []

    def fake_open(directory: Path):
        calls.append(Path(directory))
        return True, ""

    monkeypatch.setattr(ed, "_open_folder", fake_open)
    res = api.post("/automation/exports/open-folder", json={"project_id": pid})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["opened"] is True and body["message"] == ""
    root = (app.state.storage.root / "exports").resolve()
    assert Path(body["dir"]) == root / "打开文件夹测试"
    assert Path(body["dir"]).is_dir()
    assert calls == [root / "打开文件夹测试"]

    # 带 output_id：校验归属后仍打开同一个项目目录
    res2 = api.post(
        "/automation/exports/open-folder", json={"project_id": pid, "output_id": out["id"]}
    )
    assert res2.status_code == 200 and res2.json()["opened"] is True

    # 别的项目的 output_id → 404
    other_pid, other_out = _make_zip_output(api, app, name="另一个")
    res3 = api.post(
        "/automation/exports/open-folder", json={"project_id": pid, "output_id": other_out["id"]}
    )
    assert res3.status_code == 404


def test_open_folder_failure_is_reported_not_raised(api, monkeypatch):
    pid = new_project(api, name="打开失败测试")["id"]
    monkeypatch.setattr(ed, "_open_folder", lambda directory: (False, "OSError: no shell"))
    res = api.post("/automation/exports/open-folder", json={"project_id": pid})
    assert res.status_code == 200
    body = res.json()
    assert body["opened"] is False
    assert "no shell" in body["message"]
    assert Path(body["dir"]).is_dir()


# ---------------------------------------------------------------------------
# 4. open-file（R26：自动打开导出的 PSD 包）
# ---------------------------------------------------------------------------
def _record_open(monkeypatch):
    """把 `_open_file` 换成记录器（不真弹系统窗口）。"""
    calls: list[Path] = []

    def fake_open(path: Path):
        calls.append(Path(path).resolve())
        return True, ""

    monkeypatch.setattr(ed, "_open_file", fake_open)
    return calls


def test_open_file_opens_workspace_primary_copy(app, api, monkeypatch):
    """已投递到工作区：打开工作区副本（不是 exports/<oid>/ 原文件），返回 opened/path。"""
    pid, out = _make_zip_output(api, app, name="自动打开测试")
    saved = _save(api, pid, out["id"]).json()
    calls = _record_open(monkeypatch)

    res = api.post(
        "/automation/exports/open-file",
        json={"project_id": pid, "output_id": out["id"]},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["opened"] is True and body["message"] == ""
    assert body["output_id"] == out["id"]
    assert body["project_id"] == pid
    assert body["file_name"] == out["file_name"]
    root = (app.state.storage.root / "exports").resolve()
    opened_path = Path(body["path"]).resolve()
    assert opened_path == Path(saved["path"]).resolve()
    assert opened_path.parent == Path(saved["dir"]).resolve()
    assert root in opened_path.parents
    assert opened_path.is_file()
    assert calls == [opened_path]


def test_open_file_without_output_id_uses_latest_and_falls_back_to_original(app, api, monkeypatch):
    """未传 output_id → 取该项目最近一次导出；未投递到工作区 → 回退 exports/<oid>/ 原文件。"""
    pid, out = _make_zip_output(api, app, name="无投递副本")
    calls = _record_open(monkeypatch)

    res = api.post("/automation/exports/open-file", json={"project_id": pid})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["opened"] is True
    assert body["output_id"] == out["id"]
    row = app.state.db.query_one("SELECT * FROM output WHERE oid = ?", (out["id"],))
    root = (app.state.storage.root / "exports").resolve()
    expected = (root / out["id"] / str(row["stored_name"])).resolve()
    assert Path(body["path"]).resolve() == expected
    assert root in expected.parents
    assert calls == [expected]


def test_open_file_latest_output_wins_without_output_id(app, api, monkeypatch):
    """无 output_id：最近一次导出（后创建的）优先。"""
    pid = new_project(api, name="最近导出")["id"]
    upload_file(api, pid, "P01.png", make_png(60, 80))
    first = api.post(f"/projects/{pid}/outputs", json={"type": 0}).json()[0]
    second = api.post(f"/projects/{pid}/outputs", json={"type": 1}).json()[0]
    assert first["id"] != second["id"]
    # 显式把第一份的 created_at 调到更早，避免同毫秒导致 ORDER BY 顺序不确定
    with app.state.db.transaction() as conn:
        conn.execute("UPDATE output SET created_at = 0 WHERE oid = ?", (first["id"],))
    calls = _record_open(monkeypatch)
    res = api.post("/automation/exports/open-file", json={"project_id": pid})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["opened"] is True
    assert body["output_id"] == second["id"]
    assert body["output_id"] != first["id"]
    assert calls[0].is_file()


def test_open_file_failure_is_reported_not_raised(app, api, monkeypatch):
    """系统默认程序打开失败 → 200 opened=false + message（不 500），path 仍返回。"""
    pid, out = _make_zip_output(api, app, name="打开文件失败")
    monkeypatch.setattr(ed, "_open_file", lambda path: (False, "OSError: no default app"))
    res = api.post(
        "/automation/exports/open-file",
        json={"project_id": pid, "output_id": out["id"]},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["opened"] is False
    assert "no default app" in body["message"]
    assert Path(body["path"]).is_file()


def test_open_file_missing_file_returns_opened_false(app, api, monkeypatch):
    """导出文件已被清理 → 200 opened=false（不 500），不调用系统打开。"""
    pid, out = _make_zip_output(api, app, name="文件缺失")
    row = app.state.db.query_one("SELECT * FROM output WHERE oid = ?", (out["id"],))
    src = app.state.storage.root / "exports" / out["id"] / str(row["stored_name"])
    src.unlink()
    calls = _record_open(monkeypatch)
    res = api.post(
        "/automation/exports/open-file",
        json={"project_id": pid, "output_id": out["id"]},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["opened"] is False
    assert body["path"] == ""
    assert "不存在" in body["message"]
    assert calls == []


def test_open_file_never_escapes_exports_root(app, api, monkeypatch):
    """即使 file_name 被改成 `../../outside.txt`，也只会打开 exports 根内的文件。"""
    pid, out = _make_zip_output(api, app, name="路径校验")
    root = (app.state.storage.root / "exports").resolve()
    outside = (app.state.storage.root / "outside.txt").resolve()
    outside.write_bytes(b"outside")
    with app.state.db.transaction() as conn:
        conn.execute(
            "UPDATE output SET file_name = ? WHERE oid = ?",
            ("../../outside.txt", out["id"]),
        )
    calls = _record_open(monkeypatch)
    res = api.post(
        "/automation/exports/open-file",
        json={"project_id": pid, "output_id": out["id"]},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["opened"] is True
    opened_path = Path(body["path"]).resolve()
    assert opened_path != outside
    assert root in opened_path.parents
    assert opened_path.is_file()
    assert outside not in calls
    assert all(root in path.parents for path in calls)


def test_open_file_errors_and_empty_project(app, api, monkeypatch):
    """跨项目 / 不存在的 output → 404；该项目从未导出 → 200 opened=false（不 500）。"""
    pid, out = _make_zip_output(api, app, name="打开文件错误")
    other_pid, other_out = _make_zip_output(api, app, name="另一个项目")
    calls = _record_open(monkeypatch)

    res = api.post(
        "/automation/exports/open-file",
        json={"project_id": pid, "output_id": other_out["id"]},
    )
    assert res.status_code == 404
    res = api.post(
        "/automation/exports/open-file",
        json={"project_id": pid, "output_id": "o_" + "0" * 26},
    )
    assert res.status_code == 404 and res.json()["code"] == "OUTPUT_NOT_FOUND"
    res = api.post(
        "/automation/exports/open-file",
        json={"project_id": "p_" + "0" * 26, "output_id": out["id"]},
    )
    assert res.status_code == 404

    empty_pid = new_project(api, name="无导出项目")["id"]
    res = api.post("/automation/exports/open-file", json={"project_id": empty_pid})
    assert res.status_code == 200
    body = res.json()
    assert body["opened"] is False and body["path"] == ""
    assert "还没有导出文件" in body["message"]
    assert calls == []


# ---------------------------------------------------------------------------
# 9. R37（2026-12-30）：导出列表如实返回磁盘状态，供「最近导出」区分历史记录
# ---------------------------------------------------------------------------
def test_output_list_reports_disk_state_for_recent_history(app, api):
    """`GET /projects/{pid}/outputs` 返回 file_exists / workspace_saved（只读探测）。

    用户反馈：进入导出时显示一份「实际不在工作区」的导出，点开后却生成文件。
    后端如实告知工作区副本是否存在，前端才能把历史记录收进可展开列表，并只在
    用户显式「保存到工作区」时复制文件；列表查询本身绝不补文件。
    """
    pid, out = _make_zip_output(api, app, name="磁盘状态测试")
    oid = out["id"]
    # POST 返回本次新导出：原文件存在，但尚未保存到工作区
    assert out["file_exists"] is True
    assert out["workspace_saved"] is False

    def listed() -> dict:
        rows = api.get(f"/projects/{pid}/outputs").json()
        assert len(rows) == 1, rows
        return rows[0]

    # 刚导出（历史模拟）：只有内部原文件，工作区没有副本
    state = listed()
    assert state["file_exists"] is True
    assert state["workspace_saved"] is False
    workspace_dir = app.state.storage.root / "exports" / "磁盘状态测试"
    assert not workspace_dir.exists(), "列表查询不得创建/补出工作区文件"

    # 显式保存到工作区后：两份都存在
    saved = _save(api, pid, oid)
    assert saved.status_code == 200, saved.text
    saved_path = Path(saved.json()["path"])
    assert saved_path.is_file()
    state = listed()
    assert state["file_exists"] is True
    assert state["workspace_saved"] is True

    # 用户删掉工作区副本（或从未自动保存）：原文件仍在，工作区副本不存在
    saved_path.unlink()
    state = listed()
    assert state["file_exists"] is True
    assert state["workspace_saved"] is False

    # 再保存一次，然后删掉内部原文件：工作区副本仍在 → 仍可只读打开
    assert _save(api, pid, oid).status_code == 200
    row = app.state.db.query_one("SELECT * FROM output WHERE oid = ?", (oid,))
    original = app.state.storage.root / "exports" / oid / str(row["stored_name"])
    assert original.is_file()
    original.unlink()
    state = listed()
    assert state["file_exists"] is False
    assert state["workspace_saved"] is True

    # 连工作区副本也删掉：两份都没有 → 原始文件缺失（前端不提供打开/保存）
    saved_path.unlink()
    state = listed()
    assert state["file_exists"] is False
    assert state["workspace_saved"] is False
    # 只读列表查询不能在缺失时偷偷补文件
    assert not saved_path.exists()
    assert not original.exists()


# ---------------------------------------------------------------------------
# 4. save-psd-folder：自动导出的 PSD 文件夹模式
# ---------------------------------------------------------------------------
def test_save_psd_folder_extracts_and_replaces(app, api):
    pid, oid, file_name = _make_fake_psd_output(api, app, name="PSD 文件夹")
    res = api.post(
        "/automation/exports/save-psd-folder",
        json={"project_id": pid, "output_id": oid},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["saved"] is True and body["mode"] == "folder"
    assert body["file_name"] == file_name[:-4]  # 去掉 .zip
    folder = Path(body["folder_path"])
    root = (app.state.storage.root / "exports").resolve()
    assert folder.is_dir() and root in folder.resolve().parents
    assert folder.name == file_name[:-4]
    assert body["dir"] == str(root / "PSD 文件夹")
    assert body["relative_path"] == f"exports/PSD 文件夹/{folder.name}"
    assert (folder / "PSD" / "0001.psd").read_bytes() == b"8BPS-fake"
    assert (folder / "PSD" / "0002.psd").read_bytes() == b"8BPS-fake-2"
    assert (folder / "manifest.json").read_text(encoding="utf-8") == '{"pages":2}'
    assert (folder / "说明.txt").read_text(encoding="utf-8") == "PSD 说明"
    assert body["file_count"] == 4
    kinds = {Path(item["relative_path"]).name: item["kind"] for item in body["files"]}
    assert kinds == {
        "0001.psd": "psd",
        "0002.psd": "psd",
        "manifest.json": "manifest",
        "说明.txt": "readme",
    }
    # 原导出 ZIP 保留（最近导出记录仍可用）
    row = app.state.db.query_one("SELECT * FROM output WHERE oid = ?", (oid,))
    src = root / oid / str(row["stored_name"])
    assert src.is_file() and src.suffix == ".zip"
    # 再导一次：旧文件被替换，不残留
    (folder / "PSD" / "stale.psd").write_bytes(b"stale")
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("PSD/0001.psd", b"new")
    res2 = api.post(
        "/automation/exports/save-psd-folder",
        json={"project_id": pid, "output_id": oid},
    )
    assert res2.status_code == 200, res2.text
    assert (folder / "PSD" / "0001.psd").read_bytes() == b"new"
    assert not (folder / "PSD" / "stale.psd").exists()
    assert not list(folder.parent.glob("*.tmp"))


def test_save_psd_folder_rejects_non_psd_output(app, api):
    pid, out = _make_zip_output(api, app, name="非 PSD")
    res = api.post(
        "/automation/exports/save-psd-folder",
        json={"project_id": pid, "output_id": out["id"]},
    )
    assert res.status_code == 422 and res.json()["code"] == "OUTPUT_NOT_PSD"


def test_save_psd_folder_rejects_path_traversal(app, api):
    pid, oid, _ = _make_fake_psd_output(api, app, name="恶意 ZIP")
    row = app.state.db.query_one("SELECT * FROM output WHERE oid = ?", (oid,))
    src = app.state.storage.root / "exports" / oid / str(row["stored_name"])
    with zipfile.ZipFile(src, "w") as zf:
        zf.writestr("../evil.txt", b"evil")
    res = api.post(
        "/automation/exports/save-psd-folder",
        json={"project_id": pid, "output_id": oid},
    )
    assert res.status_code == 422 and res.json()["code"] == "PSD_ARCHIVE_INVALID"
    assert not (app.state.storage.root / "exports" / "evil.txt").exists()
