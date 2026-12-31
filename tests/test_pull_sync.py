# -*- coding: utf-8 -*-
"""task-296：下行实时同步（线上修改覆盖本地 mirrored 绑定项目，LWW 后写覆盖，防回声/cursor）。

用 mock 线上 Fetch（PullSyncManager(fetch=...)）+ 临时 SQLite + upload journal：
- 构造一个 mirrored + sid 绑定项目（本地 file/source/translation sid = 线上 id；typeset_font 行）；
- pull 首次：线上修改 source 内容/坐标、translation content/proofread/selected、typeset、project name/intro
  → 本地被覆盖（dirty=0，不写 outbox、不触发 manual_sync）；
- 防回声：再 pull 相同线上快照 → changed False、applied 0（cursor 命中）；本地不产生 manual outbox 新行；
- LWW 冲突：本地把 translation/source/typeset 置 dirty=1（模拟本地未推/刚编辑）→ 线上不同 → pull 覆盖本地，
  dirty→0，conflicts 计数 +1；再 pull 无变化 → 不增加；
- cursor：只改一个字段 → 只应用该差异；applied_total/lww_conflicts 累加、version 递增；
- 未绑定：local_only 项目/无 sid 镜像 → bound False、pull 不 fetch、状态 unbound；
- 401/403：ServerError → state=error、last_error 中文提示、不抛异常；
- daemon：start() + poll_due 轮询（用短 interval）；mark_active 加速；stop；
- API：GET /local/v1/sync/status、POST /local/v1/sync/pull、POST /local/v1/sync/active（ASGI create_app）。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from moeflow_client.db import Database
from moeflow_client.ids import PREFIX_FILE, PREFIX_PROJECT, PREFIX_SOURCE, PREFIX_TRANSLATION, new_id
from moeflow_client.upload.journal import JournalStore
from moeflow_client.upload.server import ServerError
from moeflow_client.upload.pull_sync import PullSyncManager


class FakeRemote:
    """模拟线上（项目 sid='srvp'）。"""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.name = "线上项目"
        self.intro = "线上简介"
        self.sources = {
            "os1": {"id": "os1", "content": "线上原文1", "x": 0.1, "y": 0.2, "vertices": [0.1, 0.2, 0.5, 0.2, 0.5, 0.5, 0.1, 0.5], "position_type": 1, "machine": False,
                    "trans": {"zh-CN": {"id": "otr1", "content": "线上译文1", "proofread_content": "", "selected": False}}},
            "os2": {"id": "os2", "content": "线上原文2", "x": 0.3, "y": 0.4, "vertices": [], "position_type": 2, "machine": True,
                    "trans": {"zh-CN": {"id": "otr2", "content": "线上译文2", "proofread_content": "线上校对2", "selected": True}}},
        }
        self.typeset = [{"id": "tf_remote1", "source_id": "os1", "target_id": "ot1", "original_text": "线上原字", "original_family_key": "famA", "original_dsig": "dsA", "original_auto": True, "weight": "M", "replacement_family_key": "famB", "replacement_dsig": "dsB", "replacement_weight": "R", "replacement_manual": True}]
        self.auth_error: int | None = None
        # task-76：线上项目状态（0 进行中 / 1 已完结）与「files 返回 400 项目已完结」故障模拟
        self.status = 0
        self.files_finished_error = False

    def fetch(self, method: str, path: str, params=None, json_body=None):
        self.calls.append((method, path))
        if self.auth_error:
            raise ServerError(self.auth_error, 103 if self.auth_error == 403 else 3, "token/权限错误", method=method, path=path)
        if path == "/v1/projects/srvp/targets":
            return [{"id": "ot1", "language": {"code": "zh-CN"}}]
        if path == "/v1/projects/srvp":
            return {"id": "srvp", "name": self.name, "intro": self.intro, "source_language": {"code": "ja"}, "status": self.status}
        if path == "/v1/projects/srvp/chapters":
            return {"data": []}
        if path == "/v1/projects/srvp/files":
            if self.files_finished_error:
                raise ServerError(400, 400, "项目已完结", method=method, path=path, body={"code": 400, "message": "项目已完结"})
            return [{"id": "of1", "name": "p1.jpg", "type": 2, "page_rank": 0}]
        if path == "/v1/files/of1/sources":
            tid = (params or {}).get("target_id")
            out = []
            for s in self.sources.values():
                tr = s["trans"].get("zh-CN") if tid == "ot1" else None
                out.append({"id": s["id"], "content": s["content"], "x": s["x"], "y": s["y"], "vertices": s["vertices"], "position_type": s["position_type"], "machine": s["machine"], "my_translation": dict(tr) if tr else None})
            return out
        if path == "/v1/projects/srvp/typeset-fonts":
            return {"items": [dict(x) for x in self.typeset if x["target_id"] == (params or {}).get("target_id")]}
        raise AssertionError(f"unexpected {method} {path}")


def _setup(tmp_path: Path):
    db = Database(tmp_path / "app.db")
    ts = 1700000000000
    pid = new_id(PREFIX_PROJECT)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty) VALUES (?, 'srvp', ?, ?, 'ja', '[\"zh-CN\"]', 'mirrored', ?, ?, 0)",
            (pid, "本地旧名", "本地旧简介", ts, ts),
        )
        lfid = new_id(PREFIX_FILE)
        conn.execute("INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, page_rank, created_at, updated_at, dirty) VALUES (?, 'of1', ?, '', ?, 2, ?, '', 0, ?, ?, 0)", (lfid, pid, "p1-local-old.jpg", "p1-local-old.jpg", ts, ts))
        for rank, (sid, content) in enumerate((("os1", "本地原文1旧"), ("os2", "本地原文2旧"))):
            slid = new_id(PREFIX_SOURCE)
            conn.execute("INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) VALUES (?, ?, ?, ?, ?, 0, 0, '[]', 1, 0, 0, 'local', 0, ?, 0)", (slid, sid, lfid, rank, content, ts))
        slid1 = conn.execute("SELECT slid FROM source WHERE sid = 'os1'").fetchone()[0]
        slid2 = conn.execute("SELECT slid FROM source WHERE sid = 'os2'").fetchone()[0]
        conn.execute("INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) VALUES (?, 'otr1', ?, 'zh-CN', '本地译文1旧', '', 0, ?, 0)", (new_id(PREFIX_TRANSLATION), slid1, ts))
        conn.execute("INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) VALUES (?, 'otr2', ?, 'zh-CN', '本地译文2旧', '', 0, ?, 0)", (new_id(PREFIX_TRANSLATION), slid2, ts))
        conn.execute("INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_dsig, original_auto, weight, replacement_family_key, replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) VALUES ('tf_local1', ?, ?, 'zh-CN', '本地原字', 'famOld', NULL, 0, 'B', 'famOldB', NULL, 'B', 0, ?, 0)", (pid, slid1, ts))
    # 空 outbox 表（验证 pull 不往任何 outbox 写）
    from moeflow_client.upload.manual_sync import TABLE_DDL as MS_DDL
    with db.transaction() as conn:
        conn.executescript(MS_DDL)
        conn.execute("CREATE TABLE IF NOT EXISTS online_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, pid TEXT, kind TEXT, ref TEXT, state TEXT)")
    # upload journal 绑定（target_ids）
    js = JournalStore(str(tmp_path))
    j = {"version": 1, "upid": "up_x", "pid": pid, "state": "succeeded", "stage": "sealed", "dest": {"team_id": "t1", "project_set_id": "ps1", "name": "线上项目", "source_language": "ja", "target_languages": ["zh-CN"]}, "server": {"project_id": "srvp", "sealed": True, "target_ids": {"zh-CN": "ot1"}}}
    js.save(j, now_ms=1700000000000)
    remote = FakeRemote()
    # 本文件聚焦 LWW/cursor/完结态等全量语义：关闭「自动全量最小间隔」以便连续 pull 立即全量；
    # 降频节奏（TTL/最小间隔/镜像策略）在 test_pull_sync_probe.py 与 test_sync_p0_r37.py 覆盖。
    mgr = PullSyncManager(db=db, data_dir=str(tmp_path), server=__import__("moeflow_client.config", fromlist=["ServerConfig"]).ServerConfig(url="http://mock", token="t", api_prefix=""), fetch=remote.fetch, min_full_interval_ms=0)
    return db, pid, remote, mgr


def test_pull_applies_remote_changes_and_prevents_echo(tmp_path: Path):
    db, pid, remote, mgr = _setup(tmp_path)
    st0 = mgr.status(pid)
    assert st0["bound"] is True and st0["state"] == "idle" and st0["pull_count"] == 0
    r = mgr.pull(pid)
    assert r["ok"] is True and r["changed"] is True and r["applied"] > 0
    # 线上覆盖本地（project/file/source/translation/proofread/selected/typeset）
    assert db.query_one("SELECT name, intro FROM project WHERE pid = ?", (pid,))["name"] == "线上项目"
    assert db.query_one("SELECT intro FROM project WHERE pid = ?", (pid,))["intro"] == "线上简介"
    assert db.query_one("SELECT name FROM file WHERE pid = ?", (pid,))["name"] == "p1.jpg"
    s1 = db.query_one("SELECT * FROM source WHERE sid = 'os1'")
    assert s1["content"] == "线上原文1" and s1["dirty"] == 0 and s1["x"] == 0.1 and json.loads(s1["vertices_json"]) == [0.1, 0.2, 0.5, 0.2, 0.5, 0.5, 0.1, 0.5]
    t1 = db.query_one("SELECT * FROM translation WHERE sid = 'otr1'")
    assert t1["content"] == "线上译文1" and t1["selected"] == 0 and t1["dirty"] == 0
    t2 = db.query_one("SELECT * FROM translation WHERE sid = 'otr2'")
    assert t2["content"] == "线上译文2" and t2["proofread_content"] == "线上校对2" and t2["selected"] == 1 and t2["dirty"] == 0
    tf = db.query_one("SELECT * FROM typeset_font WHERE tlfid = 'tf_local1'")
    assert tf["original_text"] == "线上原字" and tf["original_family_key"] == "famA" and tf["replacement_family_key"] == "famB" and tf["weight"] == "M" and tf["dirty"] == 0
    # 防回声：不产生 manual_sync_outbox / online_outbox 行；不置 dirty
    assert db.query_one("SELECT COUNT(*) c FROM manual_sync_outbox")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM online_outbox")["c"] == 0
    st1 = mgr.status(pid)
    assert st1["state"] == "synced" and st1["pull_count"] == 1 and st1["applied_total"] == r["applied"] and st1["version"] == 1 and st1["lww_conflicts"] == 0
    # 相同快照再拉：cursor 命中 → 不应用、不写 DB
    ver = st1["version"]
    r2 = mgr.pull(pid)
    assert r2["ok"] and r2["changed"] is False and r2["applied"] == 0
    st2 = mgr.status(pid)
    assert st2["version"] == ver and st2["pull_count"] == 2 and st2["applied_total"] == st1["applied_total"] and st2["last_success_at"] >= st1["last_success_at"]


def test_time_order_conflict_local_newer_kept_and_counts(tmp_path: Path):
    """2026-12-27 22:54 用户确认「按照时间先后覆盖」：本地 dirty（未推）的改进不被线上旧快照覆盖；线上 edit_time 更晚才用线上覆盖。"""
    db, pid, remote, mgr = _setup(tmp_path)
    mgr.pull(pid)
    # 本地模拟未推/刚编辑（updated_at=当前毫秒）
    with db.transaction() as conn:
        conn.execute("UPDATE translation SET content = '本地编辑译文1', dirty = 1, updated_at = ? WHERE sid = 'otr1'", (mgr.now(),))
        conn.execute("UPDATE source SET content = '本地编辑原文2', dirty = 1 WHERE sid = 'os2'")
        conn.execute("UPDATE typeset_font SET original_text = '本地编辑原字', dirty = 1, updated_at = ? WHERE tlfid = 'tf_local1'", (mgr.now(),))
    # 线上另一处改写（source/typeset 无更晚时间戳 → 本地待推的更新视为后写，保留本地）；translation 给一个旧的 edit_time
    remote.sources["os1"]["trans"]["zh-CN"]["content"] = "线上旧写译文1"
    remote.sources["os1"]["trans"]["zh-CN"]["edit_time"] = "2020-01-01T00:00:00"
    remote.sources["os2"]["content"] = "线上旧写原文2"
    remote.source_ok = True
    remote.typeset[0]["original_text"] = "线上旧写原字"
    r = mgr.pull(pid)
    assert r["ok"]
    # 本地 dirty 的三类都保留（protected 3；不算冲突覆盖）
    assert db.query_one("SELECT content, dirty FROM translation WHERE sid = 'otr1'")["content"] == "本地编辑译文1"
    assert db.query_one("SELECT dirty FROM translation WHERE sid = 'otr1'")["dirty"] == 1
    assert db.query_one("SELECT content, dirty FROM source WHERE sid = 'os2'")["content"] == "本地编辑原文2"
    assert db.query_one("SELECT dirty FROM source WHERE sid = 'os2'")["dirty"] == 1
    assert db.query_one("SELECT original_text, dirty FROM typeset_font WHERE tlfid = 'tf_local1'")["original_text"] == "本地编辑原字"
    assert db.query_one("SELECT dirty FROM typeset_font WHERE tlfid = 'tf_local1'")["dirty"] == 1
    assert mgr.status(pid)["lww_conflicts"] == 0
    assert r.get("protected", 0) == 3
    # 再给线上一个确实更晚的 edit_time（未来）→ 翻译被线上覆盖并计 conflict 1；source/typeset 仍保护
    remote.sources["os1"]["trans"]["zh-CN"]["edit_time"] = "2099-01-01T00:00:00"
    r2 = mgr.pull(pid)
    assert r2["changed"]
    assert db.query_one("SELECT content, dirty FROM translation WHERE sid = 'otr1'")["content"] == "线上旧写译文1"
    assert db.query_one("SELECT dirty FROM translation WHERE sid = 'otr1'")["dirty"] == 0
    assert db.query_one("SELECT content, dirty FROM source WHERE sid = 'os2'")["content"] == "本地编辑原文2"
    assert db.query_one("SELECT dirty FROM source WHERE sid = 'os2'")["dirty"] == 1
    assert mgr.status(pid)["lww_conflicts"] == 1
    # 不再往任何 outbox 写（防回声）
    assert db.query_one("SELECT COUNT(*) c FROM manual_sync_outbox")["c"] == 0


def test_unbound_project_not_pulled(tmp_path: Path):
    db, pid, remote, mgr = _setup(tmp_path)
    # local_only 项目不拉
    with db.transaction() as conn:
        conn.execute("UPDATE project SET mode = 'local_only' WHERE pid = ?", (pid,))
    r = mgr.pull(pid)
    assert r["ok"] is False and r["bound"] is False and r["state"] == "unbound"
    assert mgr.status(pid)["state"] == "unbound" and remote.calls == []
    # 无 sid 的 mirrored（在线镜像）不拉
    with db.transaction() as conn:
        conn.execute("UPDATE project SET mode = 'mirrored', sid = NULL WHERE pid = ?", (pid,))
    assert mgr.status(pid)["bound"] is False
    r2 = mgr.pull(pid)
    assert r2["bound"] is False and remote.calls == []
    # bound_projects 为空（sid NULL 不列）
    assert mgr.bound_projects() == []


def test_auth_and_permission_errors_recorded(tmp_path: Path):
    db, pid, remote, mgr = _setup(tmp_path)
    remote.auth_error = 401
    r = mgr.pull(pid)
    assert r["ok"] is False and "401" in r["error"] and "登录已过期" in r["error"]
    st = mgr.status(pid)
    assert st["state"] == "error" and "401" in st["last_error"]
    remote.auth_error = 403
    r2 = mgr.pull(pid)
    assert r2["ok"] is False and "无权限" in r2["error"]
    # 恢复后成功 → error 清除
    remote.auth_error = None
    r3 = mgr.pull(pid)
    assert r3["ok"] and r3["changed"] and mgr.status(pid)["state"] == "synced" and mgr.status(pid)["last_error"] is None


def test_new_remote_source_inserted_and_typeset_deleted(tmp_path: Path):
    db, pid, remote, mgr = _setup(tmp_path)
    mgr.pull(pid)
    # 线上新增 source os3；删除 typeset 行
    remote.sources["os3"] = {"id": "os3", "content": "线上新增原文3", "x": 0.5, "y": 0.6, "vertices": [0.5, 0.6, 0.9, 0.6, 0.9, 0.9, 0.5, 0.9], "position_type": 1, "machine": False, "trans": {"zh-CN": {"id": "otr3", "content": "新增译文3", "proofread_content": "", "selected": False}}}
    remote.typeset = []
    r = mgr.pull(pid)
    assert r["ok"] and r["changed"]
    s3 = db.query_one("SELECT * FROM source WHERE sid = 'os3'")
    assert s3 is not None and s3["content"] == "线上新增原文3" and s3["dirty"] == 0
    t3 = db.query_one("SELECT * FROM translation WHERE sid = 'otr3'")
    assert t3 is not None and t3["content"] == "新增译文3" and t3["slid"] == s3["slid"]
    assert db.query_one("SELECT COUNT(*) c FROM typeset_font WHERE pid = ?", (pid,))["c"] == 0
    # 本地 dirty 的 typeset 不因线上删除而被删
    with db.transaction() as conn:
        slid = db.query_one("SELECT slid FROM source WHERE sid = 'os1'")["slid"]
        conn.execute("INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_dsig, original_auto, weight, replacement_family_key, replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) VALUES ('tf_dirty', ?, ?, 'zh-CN', 'dirty原字', 'f', NULL, 0, 'R', 'g', NULL, 'R', 1, 1, 1)", (pid, slid))
    r2 = mgr.pull(pid)
    assert db.query_one("SELECT COUNT(*) c FROM typeset_font WHERE tlfid = 'tf_dirty'")["c"] == 1
    assert r2["ok"]


def test_daemon_polls_and_active_accelerates(tmp_path: Path):
    import time as _t
    db, pid, remote, mgr = _setup(tmp_path)
    mgr.interval_ms = 50
    mgr.active_interval_ms = 20
    mgr.start()
    try:
        deadline = _t.time() + 3
        while _t.time() < deadline and mgr.status(pid)["pull_count"] == 0:
            _t.sleep(0.02)
        assert mgr.status(pid)["pull_count"] >= 1 and mgr.status(pid)["state"] == "synced"
        assert remote.calls, "daemon fetched remote"
        # 远端改一次 → daemon 自动应用（无需手动 pull）
        remote.sources["os1"]["content"] = "daemon 轮询后的线上原文1"
        deadline = _t.time() + 3
        while _t.time() < deadline and db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] != "daemon 轮询后的线上原文1":
            _t.sleep(0.03)
        assert db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] == "daemon 轮询后的线上原文1"
        mgr.mark_active(pid, True)
        assert mgr.status(pid)["active"] is True and mgr.status(pid)["interval_ms"] == 20
        mgr.mark_active(pid, False)
        assert mgr.status(pid)["active"] is False and mgr.status(pid)["interval_ms"] == 50
    finally:
        mgr.stop()
    assert mgr.running() is False


def test_http_endpoints_status_pull_active(tmp_path: Path):
    from moeflow_client.app import create_app
    import httpx

    app = create_app(data_dir=tmp_path / "ws2", auto_start_workers=False)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            r = await c.get("/local/v1/sync/status")
            assert r.status_code == 200, r.text
            assert r.json()["ok"] is True and r.json()["projects"] == []
            r = await c.post("/local/v1/sync/pull", json={})
            assert r.status_code == 200 and r.json()["count"] == 0
            r = await c.post("/local/v1/sync/active", json={"project_id": "p_x", "active": True})
            assert r.status_code == 200 and r.json()["active"] is True
            r = await c.post("/local/v1/sync/stop")
            assert r.status_code == 200 and r.json()["running"] is False
            # 未绑定项目 status
            r = await c.get("/local/v1/sync/status?project_id=p_nope")
            assert r.status_code == 200 and r.json()["state"] == "unbound" and r.json()["bound"] is False
    asyncio.run(go())


# ---------------------------------------------------------------------------
# task-76：线上项目已完结（status=1 / 400 项目已完结）→ 信息态「在线项目已完结。」，
# 不再报同步失败、不再拉 files/sources、不再上行；持久化且可恢复。
# ---------------------------------------------------------------------------
def test_finished_project_is_info_state_and_stops_invalid_pulls(tmp_path: Path):
    db, pid, remote, mgr = _setup(tmp_path)
    remote.status = 1
    r = mgr.pull(pid)
    assert r["ok"] is True and r["finished"] is True and r["state"] == "finished"
    assert r["message"] == "在线项目已完结。"
    assert not r.get("error")
    # 只 GET 了 project（未请求 files/sources/targets/chapters）
    assert [c[1] for c in remote.calls] == ["/v1/projects/srvp"]
    st = mgr.status(pid)
    assert st["finished"] is True and st["online_status"] == 1
    assert st["state"] == "finished" and st["last_error"] is None
    assert st["finished_message"] == "在线项目已完结。"
    # 持久化：普通轮询不再触网；force 手动拉取只复查 project.status
    remote.calls.clear()
    r2 = mgr.pull(pid)
    assert r2["ok"] and r2["finished"] and remote.calls == []
    r3 = mgr.pull(pid, force=True)
    assert r3["ok"] and r3["finished"] and [c[1] for c in remote.calls] == ["/v1/projects/srvp"]
    db.close()


def test_finished_400_error_is_converted_and_persisted(tmp_path: Path):
    """project.status 尚未为 1 时，files 返回 400「项目已完结」→ 同样只标完结、不报同步失败。"""
    db, pid, remote, mgr = _setup(tmp_path)
    remote.status = 0
    remote.files_finished_error = True
    r = mgr.pull(pid)
    assert r["ok"] is True and r["finished"] is True and r["state"] == "finished"
    assert not r.get("error")
    st = mgr.status(pid)
    assert st["finished"] is True and st["state"] == "finished" and st["last_error"] is None
    files_calls = [c for c in remote.calls if c[1] == "/v1/projects/srvp/files"]
    assert len(files_calls) == 1  # 只在识别前打过一次
    # 已完结后不再请求 files；force 复查 project 仍为 0 时才会清除标记并正常同步
    remote.calls.clear()
    r2 = mgr.pull(pid, force=True)
    # force 复查：project 仍为 0 → 清标记并尝试正常拉取一次；若 files 仍 400 会再次转完结
    assert r2["finished"] is True
    assert len([c for c in remote.calls if c[1].endswith("/files")]) <= 1
    remote.files_finished_error = False
    remote.status = 0  # 模拟线上恢复进行中
    remote.calls.clear()
    r3 = mgr.pull(pid, force=True)
    assert r3["ok"] is True and not r3.get("finished")
    assert any(c[1].endswith("/files") for c in remote.calls)
    st3 = mgr.status(pid)
    assert st3["finished"] is False and st3["online_status"] == 0 and st3["state"] == "synced"
    db.close()


def test_legacy_400_error_migrates_to_finished_on_startup(tmp_path: Path):
    """升级前 DB 里已有 last_error「线上同步失败（400）…项目已完结」→ 启动即信息态、旧错误清掉。"""
    from moeflow_client.upload.pull_sync import PullSyncManager
    from moeflow_client.config import ServerConfig

    db, pid, remote, mgr = _setup(tmp_path)
    mgr.state(pid)  # 确保 pull_sync_state 有行
    with db.transaction() as conn:
        conn.execute(
            "UPDATE pull_sync_state SET last_error = ?, finished = 0, online_status = 0 WHERE pid = ?",
            ("线上同步失败（400）：HTTP 400 GET /v1/projects/srvp/files: 项目已完结", pid),
        )
    mgr2 = PullSyncManager(db=db, data_dir=str(tmp_path), server=ServerConfig(url="http://mock", token="t", api_prefix=""), fetch=remote.fetch)
    st = mgr2.status(pid)
    assert st["finished"] is True and st["online_status"] == 1 and st["state"] == "finished"
    assert st["last_error"] is None
    row = db.query_one("SELECT finished, last_error FROM pull_sync_state WHERE pid = ?", (pid,))
    assert int(row["finished"]) == 1 and row["last_error"] is None
    db.close()


def test_finished_project_blocks_manual_uplink_and_binding_shows_finished(tmp_path: Path):
    from moeflow_client.upload.manual_sync import ManualSyncManager
    from moeflow_client.config import ServerConfig

    db, pid, remote, mgr = _setup(tmp_path)
    remote.status = 1
    assert mgr.pull(pid)["finished"]
    # 伪造一条已存在的待推行（模拟完结前排队）→ _push 直接 discarded，不请求线上
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO manual_sync_outbox(pid, kind, ref, payload_json, state, attempts, next_retry_at, created_at, updated_at) "
            "VALUES (?, 'project', ?, '{}', 'pending', 0, 0, 1, 1)",
            (pid, pid),
        )
    # 完结时已把旧的 pending 行丢弃；再伪造一条验证 _push 防线
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO manual_sync_outbox(pid, kind, ref, payload_json, state, attempts, next_retry_at, created_at, updated_at) "
            "VALUES (?, 'project', ?, '{}', 'pending', 0, 0, 1, 1)",
            (pid, pid),
        )
        row_id = conn.execute("SELECT MAX(id) AS id FROM manual_sync_outbox").fetchone()["id"]
    ms = ManualSyncManager(db=db, data_dir=str(tmp_path), server=ServerConfig(url="http://mock", token="t", api_prefix=""))
    b = ms.binding(pid)
    assert b["finished"] is True and b["online_status"] == 1
    assert b["sync"]["state"] == "finished" and b["sync"]["needs_attention"] == 0 and b["sync"]["last_error"] is None
    assert b["finished_message"] == "在线项目已完结。"
    # 完结项目不再入队手动/图片/字体上行
    assert ms.enqueue(pid, "project", pid, {"name": "x"}) is None
    assert ms.enqueue_files(pid) is None
    row = {"id": row_id, "pid": pid, "kind": "project", "ref": pid, "payload_json": "{}"}
    assert ms._push(row) == "discarded"
    db.close()


def test_api_exposes_finished_state_for_bindings_and_sync_status(tmp_path: Path):
    from moeflow_client.app import create_app
    from moeflow_client.upload.pull_sync import TABLE_DDL
    import httpx

    app = create_app(data_dir=tmp_path / "ws_finished", auto_start_workers=False)
    pid = "p_01FINISHEDTEST0000000000000"
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty) "
            "VALUES (?, 'srv_finished', '已完结项目', '', 'ja', '[\"zh-CN\"]', 'mirrored', 1, 1, 0)",
            (pid,),
        )
        conn.executescript(TABLE_DDL)
        conn.execute(
            "INSERT INTO pull_sync_state(pid, finished, online_status, finished_at, last_error) VALUES (?, 1, 1, 123, NULL)",
            (pid,),
        )

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            r = await c.get("/local/v1/sync/status", params={"project_id": pid})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["state"] == "finished" and body["finished"] is True and body["online_status"] == 1
            assert body["finished_message"] == "在线项目已完结。"
            assert body["down"]["finished"] is True and body["down"]["last_error"] is None
            r = await c.get(f"/local/v1/upload/projects/{pid}/binding")
            assert r.status_code == 200, r.text
            b = r.json()
            assert b["bound"] is True and b["finished"] is True and b["online_status"] == 1
            assert b["sync"]["state"] == "finished"
            r = await c.get("/local/v1/upload/bindings")
            assert r.status_code == 200, r.text
            item = next(i for i in r.json()["items"] if i["pid"] == pid)
            assert item["finished"] is True
            # 项目列表/项目页可读的已完结字段（不靠字符串猜测）
            assert item["finished_message"] == "在线项目已完结。"

    asyncio.run(go())
    app.state.db.close()


# ---------------------------------------------------------------------------
# 2026-12-31：自动化产物队列（online_outbox）失败 ≠ 线上同步异常
# ---------------------------------------------------------------------------
def test_status_automation_outbox_failures_do_not_mark_sync_error(tmp_path: Path):
    """复现用户截图：下行 pull 已 synced（v15/全量15次）、仅 5 条自动化产物写回失败时，
    顶层状态必须是 synced（不是 error）；失败/已推数量仍原样暴露给 UI 作独立告警。
    自动队列仍有待推/进行中（queued/inflight）时仍应为 syncing。真正的 down/manual 错误另行覆盖。"""
    from moeflow_client.app import create_app
    from moeflow_client.upload.pull_sync import TABLE_DDL
    import time as _time
    import httpx

    app = create_app(data_dir=tmp_path / "ws_outbox_warn", auto_start_workers=False)
    pid = "p_01OUTBOXWARN000000000000000"
    now = int(_time.time() * 1000)
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty) "
            "VALUES (?, 'srv_outbox', '自动化告警测试项目', '', 'ja', '[\"zh-CN\"]', 'mirrored', 1, 1, 0)",
            (pid,),
        )
        conn.executescript(TABLE_DDL)
        conn.execute(
            "INSERT INTO pull_sync_state(pid, version, pull_count, full_pull_count, probe_count, applied_total, finished, online_status, last_success_at, last_error) "
            "VALUES (?, 15, 1912, 15, 1912, 24, 0, 0, ?, NULL)",
            (pid, now),
        )

    class _StubOutbox:
        def __init__(self, counts: dict):
            self.counts = counts
            self.state = "failed" if (counts.get("failed") or counts.get("needs_attention")) else (
                "pending" if counts.get("queued") else "idle"
            )

        def status(self, project_id: str):
            assert project_id == "srv_outbox"
            return {"state": self.state, "running": True, "counts": dict(self.counts)}

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            # 1) 仅自动化失败：同步状态必须是 synced，并保留失败/已推计数
            app.state.online_outbox = _StubOutbox({"queued": 0, "inflight": 0, "failed": 5, "needs_attention": 0, "done": 100, "discarded": 0})
            r = await c.get("/local/v1/sync/status", params={"project_id": pid})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["state"] == "synced", body
            assert body["down"]["state"] == "synced" and body["down"]["version"] == 15
            assert body["down"]["full_pull_count"] == 15 and body["down"]["probe_count"] == 1912
            assert body["online_outbox"]["failed"] == 5 and body["online_outbox"]["done"] == 100
            assert body["pending_up"] == 0

            # 2) 自动化待推/进行中仍计入 pending_up → syncing
            app.state.online_outbox = _StubOutbox({"queued": 2, "inflight": 1, "failed": 5, "needs_attention": 1, "done": 100, "discarded": 0})
            r2 = await c.get("/local/v1/sync/status", params={"project_id": pid})
            body2 = r2.json()
            assert body2["state"] == "syncing", body2
            assert body2["pending_up"] == 3
            assert body2["online_outbox"]["failed"] == 5 and body2["online_outbox"]["needs_attention"] == 1

    asyncio.run(go())
    app.state.db.close()
