# -*- coding: utf-8 -*-
"""task-104：/api 手工直写线上的 self-write 记录 + 下行 pull 回声抑制。

覆盖：
1. online_manual_write（online_pid PK, last_write_at ms, method/path）建表/记录/同项目只留一行；
2. 路径解析：/v1/projects/<pid>... 直接取 pid；/v1/files/<fid>...、/v1/sources/<sid>...、
   /v1/translations/<tid>... 经 online_*_map 镜像映射；映射表缺失时用本地 .sid 兜底；
3. 只有 POST/PUT/PATCH/DELETE 且路径可解析/写库成功才记录；缺表/异常安全（返回 None 不抛）；
4. proxy.forward_request 只在「写方法 + 上游 <400 + /api/」成功时记录，且传的是已去掉
   /api 与 api_prefix 的 rest_path（响应形状不变）；
5. pull_sync._last_self_write_at 计入 online_manual_write；probe 发现变化时：
   grace 内暂缓全量 → grace 过后但最小全量间隔未到仍合并 → 两者都满足后全量吸收。
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx
import pytest

# 复用下行同步 probe 测试的远端 mock / FakeClock / 管理器工具
from test_pull_sync_probe import FakeClock, _manager, _prepare

from moeflow_client.app import create_app
from moeflow_client.db import Database
from moeflow_client.upload import online_bridge as ob
from moeflow_client.upload import online_workspace as ow


# ---------------------------------------------------------------------------
#  helpers
# ---------------------------------------------------------------------------
def _seed_mirror_rows(db: Database) -> None:
    """一个已 prepare 的在线镜像：online pid=onpid ↔ 本地 p_local；文件/原文/译文都有映射。"""
    ob.ensure_tables(db)
    ts = 1700000000000
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty) "
            "VALUES ('p_local', 'onpid', '镜像项目', '', 'ja', '[\"zh-CN\"]', 'mirrored', ?, ?, 0)",
            (ts, ts),
        )
        conn.execute(
            "INSERT INTO online_project_map(online_pid, local_pid, created_at, updated_at) VALUES ('onpid', 'p_local', ?, ?)",
            (ts, ts),
        )
        conn.execute(
            "INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, page_rank, created_at, updated_at, dirty) "
            "VALUES ('f_local', NULL, 'p_local', '', 'p1.png', 2, 'p1.png', '', 0, ?, ?, 0)",
            (ts, ts),
        )
        conn.execute(
            "INSERT INTO online_file_map(online_fid, local_fid, online_pid, created_at) VALUES ('onfile', 'f_local', 'onpid', ?)",
            (ts,),
        )
        conn.execute(
            "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) "
            "VALUES ('s_local', NULL, 'f_local', 0, '本文', 0.1, 0.2, '[]', 1, 0, 0, 'manual', 0, ?, 0)",
            (ts,),
        )
        conn.execute(
            "INSERT INTO online_source_map(online_sid, local_slid, online_fid, created_at) VALUES ('onsrc', 's_local', 'onfile', ?)",
            (ts,),
        )
        conn.execute(
            "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) "
            "VALUES ('t_local', NULL, 's_local', 'zh-CN', '译文', '', 0, ?, 0)",
            (ts,),
        )
        conn.execute(
            "INSERT INTO online_translation_map(online_tid, local_tlid, target_id, created_at) VALUES ('ontr', 't_local', 'ontarget', ?)",
            (ts,),
        )
        conn.execute(
            "INSERT INTO online_target_map(online_tid, online_pid, local_lang, created_at) VALUES ('ontarget', 'onpid', 'zh-CN', ?)",
            (ts,),
        )


def _mirror_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "app.db")
    _seed_mirror_rows(db)
    return db


# ---------------------------------------------------------------------------
# 1) 路径解析：项目 / 文件 / 原文 / 译文
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("POST", "/v1/projects/onpid", "onpid"),
        ("PUT", "/v1/projects/onpid/typeset-fonts", "onpid"),
        ("PATCH", "/v1/files/onfile/sources", "onpid"),
        ("PUT", "/v1/files/onfile", "onpid"),
        ("PUT", "/v1/sources/onsrc", "onpid"),
        ("POST", "/v1/sources/onsrc/translations", "onpid"),
        ("DELETE", "/v1/sources/onsrc?force=1", "onpid"),
        ("PUT", "/v1/translations/ontr", "onpid"),
        ("PATCH", "/v1/translations/ontr?x=1", "onpid"),
    ],
)
def test_record_resolves_online_pid_for_project_file_source_translation(
    tmp_path: Path, method: str, path: str, expected: str
):
    db = _mirror_db(tmp_path)
    try:
        assert ow.record_online_manual_write(db, method, path) == expected
        rows = db.query_all("SELECT * FROM online_manual_write WHERE online_pid = ?", (expected,))
        assert len(rows) == 1
        row = rows[0]
        assert row["method"] == method
        assert row["path"] == path.split("?", 1)[0]
        assert int(row["last_write_at"]) > 0
    finally:
        db.close()


def test_record_upserts_latest_per_project_and_ignores_non_writes(tmp_path: Path):
    db = _mirror_db(tmp_path)
    try:
        assert ow.record_online_manual_write(db, "PUT", "/v1/sources/onsrc") == "onpid"
        first = db.query_one("SELECT * FROM online_manual_write WHERE online_pid = 'onpid'")
        assert first is not None and first["method"] == "PUT" and first["path"] == "/v1/sources/onsrc"

        # 同一线上项目的后续成功写：只保留一行，method/path 更新为最新；时间不倒退（MAX）
        assert ow.record_online_manual_write(db, "POST", "/v1/projects/onpid/typeset-fonts") == "onpid"
        row = db.query_one("SELECT * FROM online_manual_write WHERE online_pid = 'onpid'")
        assert db.query_one("SELECT COUNT(*) AS c FROM online_manual_write")["c"] == 1
        assert row["method"] == "POST" and row["path"] == "/v1/projects/onpid/typeset-fonts"
        assert int(row["last_write_at"]) >= int(first["last_write_at"])

        # 非写方法不记录、不覆盖已有行
        for method in ("GET", "HEAD", "OPTIONS"):
            assert ow.record_online_manual_write(db, method, "/v1/projects/onpid") is None
        row2 = db.query_one("SELECT * FROM online_manual_write WHERE online_pid = 'onpid'")
        assert row2["method"] == "POST" and row2["path"] == "/v1/projects/onpid/typeset-fonts"

        # 非 /api rest_path、项目集合路径（无 pid）、无法解析的 id → 不记录
        assert ow.record_online_manual_write(db, "POST", "/storage/foo.png") is None
        assert ow.record_online_manual_write(db, "POST", "/v1/projects") is None
        assert ow.record_online_manual_write(db, "POST", "/v1/files/unknown/sources") is None
        assert ow.record_online_manual_write(db, "PUT", "/v1/sources/unknown") is None
        assert ow.record_online_manual_write(db, "PUT", "/v1/translations/unknown") is None
        assert db.query_one("SELECT COUNT(*) AS c FROM online_manual_write")["c"] == 1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 2) 映射表缺失：本地 file/source/translation .sid 兜底；项目 sid 兜底
# ---------------------------------------------------------------------------
def test_record_falls_back_to_local_sid_when_mirror_maps_missing(tmp_path: Path):
    db = Database(tmp_path / "app.db")
    ts = 1700000000000
    try:
        # 旧库/上传项目：没有任何 online_* 映射表；本地行带服务端 id（.sid），project.sid = 线上项目 id
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty) "
                "VALUES ('p_up', 'online_up', '上传项目', '', 'ja', '[\"zh-CN\"]', 'mirrored', ?, ?, 0)",
                (ts, ts),
            )
            conn.execute(
                "INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, page_rank, created_at, updated_at, dirty) "
                "VALUES ('f_up', 'ofile_up', 'p_up', '', 'p1.png', 2, 'p1.png', '', 0, ?, ?, 0)",
                (ts, ts),
            )
            conn.execute(
                "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) "
                "VALUES ('s_up', 'osrc_up', 'f_up', 0, '本文', 0.1, 0.2, '[]', 1, 0, 0, 'manual', 0, ?, 0)",
                (ts,),
            )
            conn.execute(
                "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) "
                "VALUES ('t_up', 'otr_up', 's_up', 'zh-CN', '译文', '', 0, ?, 0)",
                (ts,),
            )
        # 记录前 online_manual_write 不存在（旧库）→ 首次调用自动补表
        assert db.query_one("SELECT 1 AS x FROM sqlite_master WHERE type='table' AND name='online_manual_write'") is None

        for path in ("/v1/files/ofile_up", "/v1/sources/osrc_up", "/v1/translations/otr_up"):
            assert ow.record_online_manual_write(db, "PUT", path) == "online_up"

        rows = db.query_all("SELECT * FROM online_manual_write")
        assert len(rows) == 1
        assert rows[0]["online_pid"] == "online_up"
        assert rows[0]["path"] == "/v1/translations/otr_up"  # 最后一条
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3) 缺表 / 异常安全：绝不抛出，未解析到不误记
# ---------------------------------------------------------------------------
def test_record_missing_tables_is_safe(tmp_path: Path):
    db = Database(tmp_path / "app.db")
    try:
        # 空库：无任何 online_* 映射表 → 文件/原文/译文 id 无从解析；返回 None、不抛异常
        assert ow.record_online_manual_write(db, "PUT", "/v1/files/nope/sources") is None
        assert ow.record_online_manual_write(db, "PUT", "/v1/sources/nope") is None
        assert ow.record_online_manual_write(db, "PUT", "/v1/translations/nope") is None

        # add-only 表已确保存在（旧库首次手工写入自动补表），且没有误记行
        assert db.query_one("SELECT 1 AS x FROM sqlite_master WHERE type='table' AND name='online_manual_write'") is not None
        assert db.query_one("SELECT COUNT(*) AS c FROM online_manual_write")["c"] == 0

        # 项目路径直接取 pid：即使没有任何映射表/本地行也能记录
        assert ow.record_online_manual_write(db, "POST", "/v1/projects/proj_direct/files") == "proj_direct"
        row = db.query_one("SELECT * FROM online_manual_write WHERE online_pid = 'proj_direct'")
        assert row is not None and row["method"] == "POST" and row["path"] == "/v1/projects/proj_direct/files"

        # ensure_manual_write_table 幂等
        assert ow.ensure_manual_write_table(db) is True
        assert db.query_one("SELECT COUNT(*) AS c FROM online_manual_write")["c"] == 1
    finally:
        db.close()


def test_record_swallows_storage_errors():
    class BrokenDB:
        def transaction(self):
            raise RuntimeError("database unavailable")

    # 任何异常都吞掉，手工保存响应不受影响
    assert ow.record_online_manual_write(BrokenDB(), "PUT", "/v1/projects/p1") is None
    assert ow.ensure_manual_write_table(BrokenDB()) is False


# ---------------------------------------------------------------------------
# 4) proxy：成功直写记录 self-write（rest_path 已去 /api + api_prefix）；失败/非写不记录
# ---------------------------------------------------------------------------
class _Upstream:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.handler = lambda request: httpx.Response(200, json={"ok": True})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


class _Asgi:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        async def run() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(run())


def test_proxy_successful_write_records_manual_write_with_normalized_path(tmp_path: Path):
    upstream = _Upstream()
    app = create_app(
        data_dir=tmp_path / "MoeFlow",
        server_url="http://127.0.0.1:5000",
        server_token="test-token",
        server_api_prefix="/backend",
        proxy_transport=httpx.MockTransport(upstream),
    )
    try:
        db = app.state.db
        _seed_mirror_rows(db)
        api = _Asgi(app)

        # 成功写：/api/v1/sources/onsrc → 上游 /backend/v1/sources/onsrc（api_prefix 由 proxy 补齐）；
        # 记录用的 rest_path 已去掉 /api（及可能出现的 api_prefix）→ /v1/sources/onsrc，经映射解析到 onpid。
        res = api.request("PUT", "/api/v1/sources/onsrc", json={"content": "手动改原文"})
        assert res.status_code == 200 and res.json() == {"ok": True}
        assert upstream.requests[-1].url.path == "/backend/v1/sources/onsrc"
        row = db.query_one("SELECT * FROM online_manual_write WHERE online_pid = 'onpid'")
        assert row is not None and row["method"] == "PUT" and row["path"] == "/v1/sources/onsrc"
        assert int(row["last_write_at"]) > 0

        # 上游 5xx：不记录
        upstream.handler = lambda request: httpx.Response(500, json={"error": "upstream"})
        res_fail = api.request("PUT", "/api/v1/translations/ontr", json={"content": "失败"})
        assert res_fail.status_code == 500 and res_fail.json() == {"error": "upstream"}
        row2 = db.query_one("SELECT * FROM online_manual_write WHERE online_pid = 'onpid'")
        assert row2["method"] == "PUT" and row2["path"] == "/v1/sources/onsrc"

        # GET 成功：不记录
        upstream.handler = lambda request: httpx.Response(200, json={"ok": True})
        res_get = api.request("GET", "/api/v1/translations/ontr")
        assert res_get.status_code == 200 and res_get.json() == {"ok": True}
        row3 = db.query_one("SELECT * FROM online_manual_write WHERE online_pid = 'onpid'")
        assert row3["method"] == "PUT" and row3["path"] == "/v1/sources/onsrc"

        # 成功译文写：同一 online_pid 行更新为最新 path
        res_tr = api.request("PUT", "/api/v1/translations/ontr", json={"content": "手动改译文"})
        assert res_tr.status_code == 200 and res_tr.json() == {"ok": True}
        row4 = db.query_one("SELECT * FROM online_manual_write WHERE online_pid = 'onpid'")
        assert row4["method"] == "PUT" and row4["path"] == "/v1/translations/ontr"

        # 成功项目写：直接取 pid，新增独立行
        res_proj = api.request("POST", "/api/v1/projects/otherpid/files", json={})
        assert res_proj.status_code == 200 and res_proj.json() == {"ok": True}
        row_other = db.query_one("SELECT * FROM online_manual_write WHERE online_pid = 'otherpid'")
        assert row_other is not None and row_other["method"] == "POST"
        assert row_other["path"] == "/v1/projects/otherpid/files"
        assert db.query_one("SELECT COUNT(*) AS c FROM online_manual_write")["c"] == 2

        # 成功文件写：经 online_file_map 解析回 onpid
        res_file = api.request("PATCH", "/api/v1/files/onfile/sources", json=[])
        assert res_file.status_code == 200
        row5 = db.query_one("SELECT * FROM online_manual_write WHERE online_pid = 'onpid'")
        assert row5["method"] == "PATCH" and row5["path"] == "/v1/files/onfile/sources"
    finally:
        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()


# ---------------------------------------------------------------------------
# 5) pull_sync：online_manual_write 计入自身写入；grace 内暂缓全量，grace + 最小间隔后全量
# ---------------------------------------------------------------------------
def test_pull_defers_full_within_manual_write_grace_then_pulls_after(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock(time.time())  # 与 record_online_manual_write 的墙钟时间对齐
    mgr = _manager(db, tmp_path, remote, clock=clock, self_write_grace_ms=8000)
    try:
        r0 = mgr.pull(pid)
        assert r0["ok"] and r0["full_pull"] is True and r0["changed"] is True
        assert mgr.pull(pid)["probe_skipped"] is True
        old_fp = mgr.status(pid)["probe_fingerprint"]
        old_success = mgr.status(pid)["last_success_at"]

        # 记录前：旧库没有 online_manual_write 表 → _last_self_write_at 安全返回 0
        assert "online_manual_write" not in {
            str(r["name"]) for r in db.query_all("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert mgr._last_self_write_at(pid, "srvp") == 0

        # 用户在线工作区手工改原文（/api 直写成功，由 proxy 记录）→ 线上 project.edit_time 推进
        assert ow.record_online_manual_write(db, "PUT", "/v1/sources/os1") == "srvp"
        write_at = int(
            db.query_one("SELECT last_write_at FROM online_manual_write WHERE online_pid = 'srvp'")["last_write_at"]
        )
        assert mgr._last_self_write_at(pid, "srvp") >= write_at
        remote.sources["os1"]["content"] = "自己手工直写后的线上原文"
        remote.edit_time = "2026-12-28T00:10:00"

        # ~1s 后：探测到 edit_time 变化，但在 grace 内 → 暂缓全量，不推进指纹/成功时间
        clock.advance(1000)
        remote.calls.clear()
        r1 = mgr.pull(pid)
        assert r1["ok"] and r1["self_write_deferred"] is True and r1["pending_change"] is True
        assert r1["probe_changed"] is True and r1["probe_skipped"] is True and r1["full_pull"] is False
        assert r1["requests"] == 1 and remote.calls == [("GET", "/v1/projects/srvp")]
        assert remote.snapshot_calls() == []
        assert mgr.status(pid)["full_pull_count"] == 1
        assert mgr.status(pid)["probe_fingerprint"] == old_fp
        assert mgr.status(pid)["last_success_at"] == old_success
        assert db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] != "自己手工直写后的线上原文"

        # ~7s 后：仍在 8s grace 内 → 再次暂缓
        clock.advance(6000)
        r2 = mgr.pull(pid)
        assert r2["self_write_deferred"] is True and r2["full_pull"] is False
        assert mgr.status(pid)["full_pull_count"] == 1

        # ~9s 后：grace 已过，但距上次全量不足最小全量间隔（60s）→ 合并等待，不立刻全量
        clock.advance(2000)
        r3 = mgr.pull(pid)
        assert r3["ok"] and r3.get("self_write_deferred") is not True
        assert r3["coalesced"] is True and r3["reason"] == "min_full_interval"
        assert r3["full_pull"] is False and r3["pending_change"] is True
        assert mgr.status(pid)["full_pull_count"] == 1
        assert mgr.status(pid)["probe_fingerprint"] == old_fp

        # ~61s 后：grace 与最小全量间隔都满足 → 全量吸收期间（其他人/端）的修改
        clock.advance(52000)
        remote.calls.clear()
        r4 = mgr.pull(pid)
        assert r4["ok"] and r4["full_pull"] is True and r4["changed"] is True
        assert r4["self_write_deferred"] is False and r4["probe_changed"] is True
        assert len(remote.snapshot_calls()) == 4
        assert db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] == "自己手工直写后的线上原文"
        st = mgr.status(pid)
        assert st["full_pull_count"] == 2 and st["pending_change"] is False
        assert st["probe_fingerprint"] != old_fp
    finally:
        db.close()


def test_last_self_write_at_missing_manual_write_table_is_safe(tmp_path: Path):
    """老库没有 online_manual_write 表：_last_self_write_at 忽略该源，不抛异常。"""
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock(time.time())
    mgr = _manager(db, tmp_path, remote, clock=clock, self_write_grace_ms=8000)
    try:
        assert mgr._last_self_write_at(pid, "srvp") == 0
        # 旧 outbox 源仍照常生效（表存在且无行时也是 0；写入 pending 后可读到）
        ts = mgr.now()
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO online_outbox(project_id, kind, ref, state, created_at, updated_at) VALUES ('srvp', 'typeset', 'x', 'pending', ?, ?)",
                (ts, ts),
            )
        assert mgr._last_self_write_at(pid, "srvp") == ts
    finally:
        db.close()
