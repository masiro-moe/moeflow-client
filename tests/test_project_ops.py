"""task-247：本地项目维护 —— 清空标注 / 清空译文（含校对）/ 清空字体配置 / 清空原文 / 删除项目。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import create_app
from moeflow_client.ids import (
    PREFIX_FILE,
    PREFIX_PROJECT,
    PREFIX_SOURCE,
    PREFIX_TRANSLATION,
    PREFIX_TYPESET_FONT,
    new_id,
)

API = "/local/v1"


class Asgi:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
            return await client.request(method, API + path, **kwargs)

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def delete(self, path: str, **kwargs) -> httpx.Response:
        return self.request("DELETE", path, **kwargs)


def close_app(app) -> None:
    try:
        app.state.detect_tasks.shutdown(wait=False)
    except Exception:  # noqa: BLE001, S110 - cleanup best effort
        pass
    try:
        app.state.automation.shutdown(wait=False)
    except Exception:  # noqa: BLE001, S110 - cleanup best effort
        pass
    try:
        asyncio.run(app.state.proxy_client.aclose())
    except Exception:  # noqa: BLE001, S110 - cleanup best effort
        pass
    app.state.db.close()


@pytest.fixture
def app(tmp_path: Path):
    a = create_app(data_dir=tmp_path / "ws")
    yield a
    close_app(a)


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


def _mk_project(db, name: str = "项目") -> str:
    pid = new_id(PREFIX_PROJECT)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, name, source_language, target_languages_json, mode, "
            "created_at, updated_at, dirty) VALUES (?, ?, 'ja', '[\"zh-CN\"]', 'local_only', 1, 1, 1)",
            (pid, name),
        )
    return pid


def _seed(db, pid: str, *, files: int = 2, per_file: int = 2) -> dict:
    """给项目造 files × sources（含 content）+ 每框一条译文（zh-CN）/一条字体配置。"""
    fids, slids, tlids, tfs = [], [], [], []
    with db.transaction() as conn:
        for fi in range(files):
            fid = new_id(PREFIX_FILE)
            conn.execute(
                "INSERT INTO file(fid, pid, name, type, sort_name, page_rank, created_at, updated_at, dirty) "
                "VALUES (?, ?, ?, 2, ?, ?, 1, 1, 1)",
                (fid, pid, f"p{fi}.jpg", f"p{fi}.jpg", fi),
            )
            fids.append(fid)
            for si in range(per_file):
                slid = new_id(PREFIX_SOURCE)
                conn.execute(
                    "INSERT INTO source(slid, fid, rank, content, x, y, vertices_json, position_type, "
                    "machine, blank, box_source, confidence, updated_at, dirty) "
                    "VALUES (?, ?, ?, ?, 0.1, 0.1, '[]', 1, 0, 0, 'manual', 0, 1, 1)",
                    (slid, fid, si, f"原文{fi}-{si}"),
                )
                slids.append(slid)
                tlid = new_id(PREFIX_TRANSLATION)
                checked = 1 if len(tlids) == 0 else 0  # 第一条：已选定/已校对
                conn.execute(
                    "INSERT INTO translation(tlid, slid, target_language, content, proofread_content, "
                    "selected, updated_at, dirty) VALUES (?, ?, 'zh-CN', ?, ?, ?, 1, 1)",
                    (tlid, slid, f"译文{fi}-{si}", "校对内容" if checked else "", checked),
                )
                tlids.append(tlid)
                tfid = new_id(PREFIX_TYPESET_FONT)
                conn.execute(
                    "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, "
                    "updated_at, dirty) VALUES (?, ?, ?, 'zh-CN', ?, 1, 1)",
                    (tfid, pid, slid, f"原文{fi}-{si}"),
                )
                tfs.append(tfid)
    return {"fids": fids, "slids": slids, "tlids": tlids, "tfs": tfs}


def _count(db, sql: str, params: tuple = ()) -> int:
    row = db.query_one(sql, params)
    return int(row["n"]) if row is not None else 0


def test_clear_preview_counts(app, api: Asgi):
    pid = _mk_project(app.state.db)
    seed = _seed(app.state.db, pid)
    r = api.get(f"/projects/{pid}/clear-preview")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["pid"] == pid
    c = body["counts"]
    assert c["files"] == 2
    assert c["annotations"] == len(seed["slids"]) == 4
    assert c["source_with_content"] == 4
    assert c["translations"] == 4
    assert c["translations_checked"] == 1  # 第一条 selected=1 + proofread 内容
    assert c["typeset_fonts"] == 4
    assert api.get("/projects/p_" + "0" * 26 + "/clear-preview").status_code == 404


def test_clear_annotations_deletes_sources_and_cascades(app, api: Asgi):
    pid = _mk_project(app.state.db)
    seed = _seed(app.state.db, pid)
    r = api.post(f"/projects/{pid}/clear", json={"scope": "annotations"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["scope"] == "annotations"
    assert body["cleared"] == {"annotations": 4}
    db = app.state.db
    # source / translation / typeset_font 全部级联清掉；file 仍在
    assert _count(db, "SELECT COUNT(*) AS n FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (pid,)) == 0
    assert _count(db, "SELECT COUNT(*) AS n FROM translation t JOIN source s ON s.slid = t.slid "
                      "JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (pid,)) == 0
    assert _count(db, "SELECT COUNT(*) AS n FROM typeset_font WHERE pid = ?", (pid,)) == 0
    assert _count(db, "SELECT COUNT(*) AS n FROM file WHERE pid = ?", (pid,)) == 2
    assert body["counts"]["annotations"] == 0
    assert body["counts"]["translations"] == 0
    assert body["counts"]["typeset_fonts"] == 0
    # 再清一次：0 条也不报错
    r2 = api.post(f"/projects/{pid}/clear", json={"scope": "annotations"}).json()
    assert r2["cleared"] == {"annotations": 0}
    assert seed["slids"]  # 使用 seed 变量（无副作用）


def test_clear_translations_keeps_boxes_and_fonts(app, api: Asgi):
    pid = _mk_project(app.state.db)
    _seed(app.state.db, pid)
    r = api.post(f"/projects/{pid}/clear", json={"scope": "translations"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cleared"] == {"translations": 4}
    c = body["counts"]
    assert c["translations"] == 0 and c["translations_checked"] == 0
    assert c["annotations"] == 4 and c["source_with_content"] == 4  # 原文/框保留
    assert c["typeset_fonts"] == 4  # 字体配置保留
    db = app.state.db
    assert _count(db, "SELECT COUNT(*) AS n FROM translation") == 0
    assert _count(db, "SELECT COUNT(*) AS n FROM source") == 4


def test_clear_fonts_only(app, api: Asgi):
    pid = _mk_project(app.state.db)
    _seed(app.state.db, pid)
    r = api.post(f"/projects/{pid}/clear", json={"scope": "fonts"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cleared"] == {"typeset_fonts": 4}
    assert body["counts"]["typeset_fonts"] == 0
    assert body["counts"]["annotations"] == 4
    assert body["counts"]["translations"] == 4
    assert _count(app.state.db, "SELECT COUNT(*) AS n FROM typeset_font") == 0


def test_clear_source_keeps_boxes_translations_fonts(app, api: Asgi):
    pid = _mk_project(app.state.db)
    _seed(app.state.db, pid)
    r = api.post(f"/projects/{pid}/clear", json={"scope": "source"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cleared"] == {"source_cleared": 4}
    c = body["counts"]
    assert c["source_with_content"] == 0
    assert c["annotations"] == 4  # 框还在
    assert c["translations"] == 4 and c["typeset_fonts"] == 4
    rows = app.state.db.query_all(
        "SELECT s.content FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (pid,)
    )
    assert all((row["content"] or "") == "" for row in rows)


def test_clear_validation_and_unknown_project(app, api: Asgi):
    pid = _mk_project(app.state.db)
    _seed(app.state.db, pid)
    for bad in ({}, {"scope": "bogus"}, {"scope": ""}, {"scope": None}):
        r = api.post(f"/projects/{pid}/clear", json=bad)
        assert r.status_code == 422, (bad, r.text)
        assert r.json()["code"] == "PROJECT_CLEAR_INVALID"
    # 非对象 body → FastAPI 422（校验错误，无业务 code）
    assert api.post(f"/projects/{pid}/clear", json=[]).status_code == 422
    # 不存在的项目 → 404
    r = api.post("/projects/p_" + "0" * 26 + "/clear", json={"scope": "annotations"})
    assert r.status_code == 404


def test_delete_project_removes_all_rows_and_keeps_other_projects(app, api: Asgi):
    pid = _mk_project(app.state.db, "要删的项目")
    other = _mk_project(app.state.db, "保留的项目")
    _seed(app.state.db, pid)
    _seed(app.state.db, other, files=1, per_file=1)
    r = api.delete(f"/projects/{pid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["pid"] == pid and body["deleted"] is True
    db = app.state.db
    assert _count(db, "SELECT COUNT(*) AS n FROM project WHERE pid = ?", (pid,)) == 0
    assert _count(db, "SELECT COUNT(*) AS n FROM file WHERE pid = ?", (pid,)) == 0
    assert _count(db, "SELECT COUNT(*) AS n FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (pid,)) == 0
    assert _count(db, "SELECT COUNT(*) AS n FROM typeset_font WHERE pid = ?", (pid,)) == 0
    assert _count(db, "SELECT COUNT(*) AS n FROM translation") == 1  # 只剩 other 的 1 条
    # other 不受影响
    assert _count(db, "SELECT COUNT(*) AS n FROM project WHERE pid = ?", (other,)) == 1
    assert _count(db, "SELECT COUNT(*) AS n FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (other,)) == 1
    # 再删 → 404
    assert api.delete(f"/projects/{pid}").status_code == 404
    # 删除后项目列表里没有它了（v1compat /user/projects）
    listed = api.get("/user/projects").json()
    assert all(item["id"] != pid for item in listed)
