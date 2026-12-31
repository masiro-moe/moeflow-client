# -*- coding: utf-8 -*-
"""task-293：在线项目本地只读镜像 + 本地自动化脏行 → 在线限速 outbox 桥接（upload/online_bridge.py）。

覆盖：
1. refresh_mirror（mock 线上）：项目/文件/原文/我的译文/目标语言映射落本地 SQLite（镜像项目 mode=mirrored）；
   重复 prepare 幂等（不重复建行）；镜像项目不出现在 `/local/v1/user/projects` 本地项目列表；
2. sync-local：本地镜像中 translation/source/typeset_font 的 dirty=1 行 → 入 online_outbox（source=automation）并清 dirty；
   未映射/空 content 的行跳过（skipped）并保留 dirty；重复调用幂等（不再入队）；
3. worker（mock 线上）把 outbox 推到线上后 done：translation → POST /v1/sources/<online_sid>/translations（target=online target id）、
   typeset → PUT /v1/projects/<online_pid>/typeset-fonts、source → PUT /v1/sources/<online_sid>；
4. 手工在线编辑（直接 /api PUT/POST）不写本地镜像，不产生 outbox 项（sync-local 前后 queued 不变）；
5. HTTP 端点存在：POST /local/v1/online/projects/{pid}/local-mirror/prepare、GET /local/v1/workspace/online-lookup
   （未准备镜像时 sync-local 404 ONLINE_MIRROR_NOT_FOUND）。

运行：cd moeflow-client; $env:PYTHONPATH='src'; .venv\Scripts\python.exe -m pytest tests/test_online_local_bridge.py -q
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from moeflow_client.db import Database
from moeflow_client.errors import ApiError
from moeflow_client.storage import StorageManager
from moeflow_client.upload import online_bridge as ob
from moeflow_client.upload.online_workspace import OnlineOutboxWorker, OnlineProvider
from moeflow_client.upload.throttle import AutomationThrottle, ThrottleConfig

def _make_png() -> bytes:
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 100, 50)).save(buf, format="PNG")
    return buf.getvalue()


PNG = _make_png()


class UpStream:
    def __init__(self):
        self.requests: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        path = req.url.path
        if path == "/v1/projects/onpid":
            return httpx.Response(200, json={"id": "onpid", "name": "在线测试项目", "intro": "intro", "source_language": {"code": "ja"}, "target_languages": ["zh-CN"], "status": 0})
        if path == "/v1/projects/onpid/targets":
            return httpx.Response(200, json=[{"id": "ontarget1", "language": {"code": "zh-CN"}}])
        if path == "/v1/projects/onpid/files":
            return httpx.Response(200, json=[{"id": "onfile1", "name": "p1.png", "url": "http://mock.local/storage/files/p1.png", "type": 2}])
        if path == "/storage/files/p1.png":
            return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
        if path == "/v1/files/onfile1/sources":
            return httpx.Response(200, json=[
                {"id": "onsrc1", "content": "本文", "x": 0.1, "y": 0.2, "position_type": 1, "vertices": [0.1, 0.2, 0.5, 0.2, 0.5, 0.5, 0.1, 0.5], "vertices_unit": 1, "my_translation": {"id": "ontr1", "content": "译文1", "proofread_content": "", "selected": False}},
                {"id": "onsrc2", "content": "二文", "x": 0.3, "y": 0.4, "position_type": 1, "vertices": [], "vertices_unit": 1},
            ])
        if req.method == "POST" and path.endswith("/translations"):
            return httpx.Response(200, json={"id": "ontr_new", "content": "x"})
        if req.method == "PUT" and path.endswith("/typeset-fonts"):
            return httpx.Response(200, json={"ok": True})
        if req.method == "PUT" and path.startswith("/v1/sources/"):
            return httpx.Response(200, json={"id": path.split("/")[-1]})
        return httpx.Response(404, json={"error": "nope", "path": path})


def _environment(tmp_path: Path):
    db = Database(tmp_path / "app.db")
    storage = StorageManager(tmp_path / "storage")
    up = UpStream()
    cfg = SimpleNamespace(url="http://mock.local", token="jwt-test", api_prefix="", configured=True, timeout_s=10)
    app = SimpleNamespace(state=SimpleNamespace(db=db, storage=storage, server=cfg))
    provider = OnlineProvider(app=app, transport=httpx.MockTransport(up))
    app.state.online_provider = provider
    thr = AutomationThrottle(ThrottleConfig(rate_per_minute=0, min_interval_ms=0, max_attempts=2, backoff_ms=10), auto_start=False)
    worker = OnlineOutboxWorker(db, provider=provider, throttle=thr)
    app.state.online_outbox = worker
    return db, storage, up, app, provider, worker, thr


def test_refresh_mirror_and_hidden_from_local_list(tmp_path: Path):
    db, storage, up, app, provider, worker, thr = _environment(tmp_path)
    counts = ob.refresh_mirror(db, provider, storage, "onpid")
    assert counts["files"] == 1 and counts["sources"] == 2 and counts["translations"] == 1
    local_pid = counts["local_pid"]
    assert local_pid.startswith("p_")
    proj = db.query_one("SELECT * FROM project WHERE pid = ?", (local_pid,))
    assert proj is not None and proj["mode"] == "mirrored" and proj["name"] == "在线测试项目"
    assert json.loads(proj["target_languages_json"]) == ["zh-CN"]
    # 原文/框/译文
    rows = db.query_all("SELECT s.*, (SELECT online_sid FROM online_source_map m WHERE m.local_slid = s.slid) om FROM source s WHERE s.fid = (SELECT fid FROM file WHERE pid = ?)", (local_pid,))
    assert len(rows) == 2 and {r["om"] for r in rows} == {"onsrc1", "onsrc2"} and all(r["sid"] is None for r in rows)
    tr = db.query_one("SELECT * FROM translation WHERE tlid IN (SELECT local_tlid FROM online_translation_map WHERE online_tid = 'ontr1')")
    assert tr is not None and tr["content"] == "译文1" and tr["dirty"] == 0 and tr["target_language"] == "zh-CN"
    look = ob.online_lookup(SimpleNamespace(app=app))
    assert look["project"]["onpid"] == local_pid and "onfile1" in look["files"] and "onsrc1" in look["sources"]
    assert "ontrank" not in look["targets"] and "ontarget1" in look["targets"] and look["targets"]["ontarget1"].startswith("t_")
    # 幂等：再 prepare 不重复建
    counts2 = ob.refresh_mirror(db, provider, storage, "onpid")
    assert counts2["local_pid"] == local_pid
    assert db.query_one("SELECT COUNT(*) c FROM project")["c"] == 1
    assert db.query_one("SELECT COUNT(*) c FROM source")["c"] == 2
    # 本地项目列表排除镜像（v1compat helper）
    from moeflow_client.api import v1compat
    assert all(r["pid"] != local_pid for r in v1compat._local_projects_only(db))


def test_sync_local_queues_dirty_rows_and_clears_dirty(tmp_path: Path):
    db, storage, up, app, provider, worker, thr = _environment(tmp_path)
    counts = ob.refresh_mirror(db, provider, storage, "onpid")
    local_pid = counts["local_pid"]
    ts = int(time.time() * 1000)
    with db.transaction() as conn:
        conn.execute("UPDATE translation SET content = '自动译文新', dirty = 1, updated_at = ?", (ts,))
        conn.execute("UPDATE source SET content = '自动OCR原文', dirty = 1, updated_at = ? WHERE slid = (SELECT local_slid FROM online_source_map WHERE online_sid = 'onsrc2')", (ts,))
        conn.execute(
            "INSERT INTO typeset_font(tlfid,pid,slid,target_language,original_text,original_family_key,original_auto,weight,"
            "replacement_family_key,replacement_manual,updated_at,dirty) VALUES ('tf_x', ?, (SELECT local_slid FROM online_source_map WHERE online_sid='onsrc1'), 'zh-CN', '原字', 'font1', 1, 'R', 'font2', 1, ?, 1)",
            (local_pid, ts),
        )
    req = SimpleNamespace(app=app)
    res = ob.sync_local_automation("onpid", req, ob.SyncLocalIn())
    assert res["by_kind"] == {"translation": 1, "typeset": 1, "source": 1}, res
    assert res["queued"] == 3 and res["skipped"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM translation WHERE dirty = 1")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM source WHERE dirty = 1")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM typeset_font WHERE dirty = 1")["c"] == 0
    # 重复 sync 幂等：不再入队
    res2 = ob.sync_local_automation("onpid", req, ob.SyncLocalIn())
    assert res2["queued"] == 0 and res2["scanned"] == 0
    # worker 推送：启动 pump（auto_start=False 时 outbox 会自动 pump）并等 idle
    worker.start()
    try:
        deadline = time.time() + 8
        while time.time() < deadline and worker.status("onpid")["state"] != "idle":
            time.sleep(0.03)
        st = worker.status("onpid")
        assert st["counts"]["done"] == 3 and st["counts"]["queued"] == 0, st
    finally:
        worker.stop(); thr.stop()
    writes = [(r.method, r.url.path, json.loads(r.content)) for r in up.requests if r.method in ("POST", "PUT")]
    tr_write = next(w for w in writes if w[0] == "POST" and w[1].endswith("/translations"))
    assert tr_write[1] == "/v1/sources/onsrc1/translations" and tr_write[2]["content"] == "自动译文新" and tr_write[2]["target_id"] == "ontarget1"
    src_write = next(w for w in writes if w[0] == "PUT" and w[1].startswith("/v1/sources/"))
    assert src_write[1] == "/v1/sources/onsrc2" and src_write[2] == {"content": "自动OCR原文"}
    tf_write = next(w for w in writes if w[0] == "PUT" and w[1].endswith("/typeset-fonts"))
    assert tf_write[1] == "/v1/projects/onpid/typeset-fonts" and tf_write[2]["target_id"] == "ontarget1" and tf_write[2]["items"][0]["source_id"] == "onsrc1"


def test_manual_online_edit_not_swept_into_outbox(tmp_path: Path):
    db, storage, up, app, provider, worker, thr = _environment(tmp_path)
    ob.refresh_mirror(db, provider, storage, "onpid")
    req = SimpleNamespace(app=app)
    # 手工在线编辑（前端直接 /api PUT）：不写本地镜像 → 本地 dirty 仍 0 → sync-local 无项
    before = db.query_all("SELECT updated_at, dirty FROM translation")
    res = ob.sync_local_automation("onpid", req, ob.SyncLocalIn())
    assert res["queued"] == 0 and worker.status("onpid")["counts"]["queued"] == 0
    assert db.query_all("SELECT updated_at, dirty FROM translation") == before
    # 未准备镜像 → 404 ONLINE_MIRROR_NOT_FOUND
    from moeflow_client.errors import ApiError
    with pytest.raises(ApiError) as ei:
        ob.sync_local_automation("not-prepared-pid", req, ob.SyncLocalIn())
    assert ei.value.code == "ONLINE_MIRROR_NOT_FOUND"


def test_http_endpoints_prepare_and_lookup(tmp_path: Path):
    db, storage, up, app, provider, worker, thr = _environment(tmp_path)
    import asyncio
    from moeflow_client.app import create_app
    # 走真实 ASGI app（不自动起 worker）验证路由注册与 lookup 端点
    app2 = create_app(data_dir=tmp_path / "ws", auto_start_workers=False, upload_transport=httpx.MockTransport(up))
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://local") as c:
            r = await c.get("/local/v1/workspace/online-lookup")
            assert r.status_code == 200, r.text
            assert set(["project", "files", "sources", "translations", "targets"]).issubset(r.json().keys())
            r = await c.post("/local/v1/online/projects/nope/automation/sync-local", json={})
            assert r.status_code == 404 and r.json()["code"] == "ONLINE_MIRROR_NOT_FOUND"
    asyncio.run(go())


def test_online_source_direction_only_updates_local_mirror(tmp_path: Path):
    """2026-12-31：在线项目「切换为横排/竖排」写本机镜像，不标 dirty、不触达线上、不进 outbox。

    线上后端没有 text_direction；旧前端直发 PUT /api/v1/sources/{id} 会被剥离成空更新 → 422。
    """
    db, storage, up, app, provider, worker, thr = _environment(tmp_path)
    counts = ob.refresh_mirror(db, provider, storage, "onpid")
    local_pid = counts["local_pid"]
    req = SimpleNamespace(app=app)
    before_reqs = len(up.requests)

    res = ob.set_online_source_direction(
        "onpid",
        ob.OnlineSourceDirectionIn(online_source_id="onsrc1", text_direction="horizontal"),
        req,
    )
    assert res["ok"] is True
    assert res["online_project_id"] == "onpid" and res["online_source_id"] == "onsrc1"
    assert res["local_source_id"].startswith("s_") and res["text_direction"] == "horizontal"
    row = db.query_one(
        "SELECT s.text_direction, s.dirty FROM source s JOIN online_source_map m ON m.local_slid = s.slid WHERE m.online_sid = 'onsrc1'"
    )
    assert row["text_direction"] == "horizontal" and int(row["dirty"] or 0) == 0
    assert len(up.requests) == before_reqs, "在线方向只写本机镜像，不应触达线上"
    assert db.query_one("SELECT COUNT(*) c FROM online_outbox")["c"] == 0
    look = ob.online_lookup(req)
    assert look["sourceDirections"] == {"onsrc1": "horizontal"}

    # 传本地镜像 pid 也接受；auto / null 清回自动；同样不标 dirty
    cleared = ob.set_online_source_direction(
        local_pid,
        ob.OnlineSourceDirectionIn(online_source_id="onsrc1", text_direction="auto"),
        req,
    )
    assert cleared["text_direction"] is None
    assert db.query_one("SELECT text_direction, dirty FROM source WHERE slid = ?", (res["local_source_id"],))["text_direction"] is None
    assert ob.online_lookup(req)["sourceDirections"] == {}
    assert db.query_one("SELECT COUNT(*) c FROM online_outbox")["c"] == 0

    with pytest.raises(ApiError) as ei:
        ob.set_online_source_direction(
            "onpid",
            ob.OnlineSourceDirectionIn(online_source_id="onsrc1", text_direction="diagonal"),
            req,
        )
    assert ei.value.code == "TEXT_DIRECTION_INVALID"
    with pytest.raises(ApiError) as ei2:
        ob.set_online_source_direction(
            "onpid",
            ob.OnlineSourceDirectionIn(online_source_id="missing", text_direction="horizontal"),
            req,
        )
    assert ei2.value.code == "ONLINE_MIRROR_SOURCE_NOT_FOUND"


def test_http_source_direction_endpoint(tmp_path: Path):
    """HTTP 路由：PUT /local/v1/online/projects/{pid}/source-direction + lookup.sourceDirections。"""
    db, storage, up, app, provider, worker, thr = _environment(tmp_path)
    import asyncio
    from moeflow_client.app import create_app

    app2 = create_app(
        data_dir=tmp_path / "ws-direction",
        auto_start_workers=False,
        server_url="http://mock.local",
        server_token="jwt-test",
        upload_transport=httpx.MockTransport(up),
    )

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app2), base_url="http://local") as c:
            r = await c.post("/local/v1/online/projects/onpid/local-mirror/prepare", json={"with_images": False})
            assert r.status_code == 200, r.text
            r = await c.put(
                "/local/v1/online/projects/onpid/source-direction",
                json={"online_source_id": "onsrc1", "text_direction": "vertical"},
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["text_direction"] == "vertical" and body["local_source_id"].startswith("s_")
            r = await c.get("/local/v1/workspace/online-lookup")
            assert r.status_code == 200 and r.json()["sourceDirections"] == {"onsrc1": "vertical"}
            r = await c.put(
                "/local/v1/online/projects/onpid/source-direction",
                json={"online_source_id": "onsrc1", "text_direction": "auto"},
            )
            assert r.status_code == 200 and r.json()["text_direction"] is None
            r = await c.get("/local/v1/workspace/online-lookup")
            assert r.json()["sourceDirections"] == {}
            r = await c.put(
                "/local/v1/online/projects/onpid/source-direction",
                json={"online_source_id": "onsrc1", "text_direction": "diagonal"},
            )
            assert r.status_code == 422 and r.json()["code"] == "TEXT_DIRECTION_INVALID"
            r = await c.put(
                "/local/v1/online/projects/not-prepared/source-direction",
                json={"online_source_id": "onsrc1", "text_direction": "horizontal"},
            )
            assert r.status_code == 404 and r.json()["code"] == "ONLINE_MIRROR_NOT_FOUND"

    asyncio.run(go())


def test_refresh_mirror_handles_legacy_source_sid_and_new_remote_file(tmp_path: Path):
    """回归：镜像里已有 source.sid 旧式映射（pull_sync 写入）时，再次 prepare 不应因
    source(fid, rank) 唯一约束 500，并且要能补齐新远端文件与 online_source_map。"""
    db, storage, up, app, provider, worker, thr = _environment(tmp_path)
    first = ob.refresh_mirror(db, provider, storage, "onpid")
    local_pid = first["local_pid"]
    assert first["files"] == 1 and first["sources"] == 2

    # 模拟历史/pull_sync 留下的旧式映射：source.sid 直接写 online sid，online_source_map 为空。
    with db.transaction() as conn:
        conn.execute("DELETE FROM online_source_map")
        conn.execute("UPDATE source SET sid = CASE rank WHEN 0 THEN 'onsrc1' ELSE 'onsrc2' END")
    assert db.query_one("SELECT COUNT(*) c FROM online_source_map")["c"] == 0

    class TwoFileUpStream:
        def __call__(self, req: httpx.Request) -> httpx.Response:
            path = req.url.path
            if path == "/v1/projects/onpid/files":
                return httpx.Response(200, json=[
                    {"id": "onfile1", "name": "p1.png", "url": "http://mock.local/storage/files/p1.png", "type": 2},
                    {"id": "onfile2", "name": "p2.png", "url": "http://mock.local/storage/files/p2.png", "type": 2},
                ])
            if path == "/storage/files/p2.png":
                return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
            if path == "/v1/files/onfile2/sources":
                return httpx.Response(200, json=[
                    {"id": "onsrc3", "content": "新文件原文", "x": 0.2, "y": 0.3, "position_type": 1, "vertices": [], "vertices_unit": 1},
                ])
            return up(req)

    provider2 = OnlineProvider(app=app, transport=httpx.MockTransport(TwoFileUpStream()))
    second = ob.refresh_mirror(db, provider2, storage, "onpid")
    assert second["local_pid"] == local_pid
    assert second["files"] == 2 and second["sources"] == 3, second
    assert db.query_one("SELECT COUNT(*) c FROM file WHERE pid = ?", (local_pid,))["c"] == 2
    assert db.query_one("SELECT COUNT(*) c FROM source")["c"] == 3
    # 旧式 source.sid 行被识别并补齐映射（不重复插入 source）
    maps = {str(r["online_sid"]) for r in db.query_all("SELECT online_sid FROM online_source_map")}
    assert {"onsrc1", "onsrc2", "onsrc3"} <= maps, maps
    look = ob.online_lookup(SimpleNamespace(app=app))
    assert "onfile2" in look["files"]
    assert {"onsrc1", "onsrc2", "onsrc3"} <= set(look["sources"])

    # 再 prepare 一次仍幂等（不触发唯一约束，不重复建行）
    third = ob.refresh_mirror(db, provider2, storage, "onpid")
    assert third["files"] == 2 and third["sources"] == 3
    assert db.query_one("SELECT COUNT(*) c FROM source")["c"] == 3
    assert db.query_one("SELECT COUNT(*) c FROM file WHERE pid = ?", (local_pid,))["c"] == 2
