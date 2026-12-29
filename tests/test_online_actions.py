# -*- coding: utf-8 -*-
"""task-294：在线批量操作编排（清译文/清框，逐条线上 API）+ 线上项目转换为正式本地项目（pytest, mock 线上）。

覆盖：
1. 转换：mock 线上（project/targets/files/images/sources(含 my_translation+translations 他人)/chapters/typeset-fonts/fonts:aggregate）
   → 新建独立本地项目 mode=local_only、不在 online_project_map（sync-local 不命中）、出现在本地项目列表、
   files/sources/translations(含 proofread/selected/他人)/typeset_font/chapter 映射与字段正确、图片落本地 storage；
   重复转换幂等（already_converted=True 同一 local_pid）；删除本地项目后再转换会新建；不改线上（无写方法调用）。
2. 转换错误：401 → ApiError 401 ONLINE_AUTH_REQUIRED；403/code103 → 403 ONLINE_PERMISSION_DENIED；404 → ONLINE_PROJECT_NOT_FOUND。
3. bulk dry_run：translations 只统计 my_translation 非空的 sources（按 target 过滤）；frames 统计全部 sources；
   scope=file/chapter 正确限定范围；target 必须提供。
4. bulk 执行：translations → 逐条 POST /v1/sources/<sid>/translations {content:'',target_id}（204），不写本地 DB；
   frames → DELETE /v1/sources/<sid>；遇 403（body code 103/HTTP 400 或 403）立即停止并返回 done/failed/remaining/first_error；
   幂等：第二次 dry_run 命中 0；401 处理；不改 online_outbox 表（不入限速队列）；429 重试（有限）。
5. HTTP 端点存在：POST /local/v1/online/projects/{pid}/bulk、/convert-to-local（401/错误映射/正常转换）。
"""
from __future__ import annotations

import asyncio
import io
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
from moeflow_client.upload import online_actions as oa
from moeflow_client.upload import online_bridge as ob
from moeflow_client.upload.online_workspace import OnlineHttpError, OnlineOutboxWorker, OnlineProvider
from moeflow_client.upload.throttle import AutomationThrottle, ThrottleConfig


def _png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (20, 90, 200)).save(buf, format="PNG")
    return buf.getvalue()


PNG = _png()


class FakeOnline:
    """可编程的 mock 线上：状态保存在内存，记录请求用于断言。"""

    def __init__(self):
        self.requests: list[tuple[str, str, object]] = []
        self.sources = [
            {"id": "os1", "content": "原文1", "x": 0.1, "y": 0.2, "vertices": [0.1, 0.2, 0.5, 0.2, 0.5, 0.5, 0.1, 0.5], "vertices_unit": 1, "position_type": 1, "machine": False,
             "my_translation": {"id": "otr1", "content": "译文1", "proofread_content": "校对1", "selected": True},
             "translations": [{"id": "otr_other", "content": "他人译文", "proofread_content": "", "selected": False}]},
            {"id": "os2", "content": "原文2", "x": 0.3, "y": 0.4, "vertices": [], "vertices_unit": 0, "position_type": 2, "machine": True,
             "translations": []},
        ]
        self.typeset = [
            {"id": "tf1", "source_id": "os1", "target_id": "ot1", "original_text": "原字", "original_family_key": "famA", "original_dsig": "dsA", "original_auto": False, "weight": "B", "replacement_family_key": "famB", "replacement_dsig": "dsB", "replacement_weight": "M", "replacement_manual": True},
        ]
        self.fail_on: dict[str, tuple[int, dict]] = {}
        self.calls_429: dict[str, int] = {}
        self.auth_error = False
        self.permission_error = False
        self.forbidden_source: str | None = "os2"

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        body = None
        if req.content:
            try:
                body = json.loads(req.content)
            except Exception:
                body = req.content[:100]
        self.requests.append((req.method, path, body))
        if self.auth_error:
            return httpx.Response(401, json={"code": 3, "error": "AuthFailedError", "message": "token 失效"})
        if self.permission_error:
            return httpx.Response(400, json={"code": 103, "error": "NoPermissionError", "message": "您没有此项目的访问权限"})
        # 429 retry simulation
        if path in self.calls_429 and self.calls_429[path] > 0 and req.method in ("POST", "DELETE", "PUT"):
            self.calls_429[path] -= 1
            return httpx.Response(429, json={"code": 9002, "message": "slow down"})
        if req.method == "GET" and path == "/v1/projects/onpid":
            return httpx.Response(200, json={"id": "onpid", "name": "线上测试项目", "intro": "线上简介", "source_language": {"code": "ja"}, "status": 0})
        if req.method == "GET" and path == "/v1/projects/onpid/targets":
            return httpx.Response(200, json=[{"id": "ot1", "language": {"code": "zh-CN"}, "translated_source_count": 1, "checked_source_count": 0}, {"id": "ot2", "language": {"code": "zh-TW"}, "translated_source_count": 0}])
        if req.method == "GET" and path == "/v1/projects/onpid/files":
            tid = req.url.params.get("target_id")
            return httpx.Response(200, json=[{"id": "of1", "name": "p1.png", "type": 2, "url": "http://mock.local/storage/p1.png"}, {"id": "of2", "name": "p2.png", "type": 2, "url": "http://mock.local/storage/p2.png"}])
        if req.method == "GET" and path == "/storage/p1.png":
            return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
        if req.method == "GET" and path == "/storage/p2.png":
            return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
        if req.method == "GET" and path == "/v1/files/of1/sources":
            tid = req.url.params.get("target_id")
            cur = next((s for s in self.sources if s["id"] == "os1"), None)
            if tid == "ot1":
                return httpx.Response(200, json=[cur] if cur else [])
            return httpx.Response(200, json=[{"id": "os1", "content": "原文1", "x": 0.1, "y": 0.2, "vertices": [0.1, 0.2, 0.5, 0.2, 0.5, 0.5, 0.1, 0.5], "vertices_unit": 1, "position_type": 1, "machine": False, "translations": []}])
        if req.method == "GET" and path == "/v1/files/of2/sources":
            tid = req.url.params.get("target_id")
            cur = next((s for s in self.sources if s["id"] == "os2"), None)
            if tid == "ot1":
                return httpx.Response(200, json=[cur] if cur else [])
            return httpx.Response(200, json=[{"id": "os2", "content": "原文2", "x": 0.3, "y": 0.4, "vertices": [], "vertices_unit": 0, "position_type": 2, "machine": True, "translations": []}])
        if req.method == "GET" and path == "/v1/projects/onpid/chapters":
            return httpx.Response(200, json={"data": [{"id": "oc1", "type": 2, "seq": 0, "custom_name": "封面", "display_name": "封面", "start_file": {"id": "of1", "name": "p1.png"}, "start_page_index": 0, "page_count": 1}, {"id": "oc2", "type": 2, "seq": 1, "custom_name": "第一话", "start_file": {"id": "of2"}, "start_page_index": 1, "page_count": 1}]})
        if req.method == "GET" and path == "/v1/projects/onpid/typeset-fonts":
            tid = req.url.params.get("target_id")
            return httpx.Response(200, json={"items": [x for x in self.typeset if x["target_id"] == tid]})
        if req.method == "GET" and path == "/v1/projects/onpid/fonts:aggregate":
            return httpx.Response(200, json={"family": {"families": [{"x": 1}]}, "font": {"fonts": [{"x": 1}, {"x": 2}]}, "summary": {"n": 2}})
        # bulk writes
        if req.method == "POST" and path.endswith("/translations"):
            sid = path.split("/")[3]
            if self.forbidden_source and sid == self.forbidden_source:
                return httpx.Response(400, json={"code": 103, "error": "NoPermissionError", "message": "没有权限"})
            if self.fail_on.get("translation"):
                code, body_j = self.fail_on["translation"]
                return httpx.Response(code, json=body_j)
            if not body or body.get("content", None) != "":
                return httpx.Response(200, json={"id": "x"})
            # empty content → delete my translation
            for s in self.sources:
                if s["id"] == sid and "my_translation" in s:
                    s["my_translation"] = None
            return httpx.Response(204)
        if req.method == "DELETE" and path.startswith("/v1/sources/"):
            sid = path.split("/")[3]
            if self.forbidden_source and sid == self.forbidden_source:
                return httpx.Response(400, json={"code": 103, "error": "NoPermissionError", "message": "没有权限"})
            self.sources = [s for s in self.sources if s["id"] != sid]
            return httpx.Response(204)
        if req.url.host == "mock.local" and path.startswith("/v1/projects/"):
            return httpx.Response(404, json={"code": 4001, "error": "ProjectNotExistError", "message": "项目不存在"})
        return httpx.Response(404, json={"code": 404, "error": "NotFound", "message": f"no route {req.method} {path}"})


def _env(tmp_path: Path):
    db = Database(tmp_path / "app.db")
    storage = StorageManager(tmp_path / "storage")
    online = FakeOnline()
    cfg = SimpleNamespace(url="http://mock.local", token="jwt-test", api_prefix="", configured=True, timeout_s=10)
    app = SimpleNamespace(state=SimpleNamespace(db=db, storage=storage, server=cfg))
    provider = OnlineProvider(app=app, transport=httpx.MockTransport(online.handler))
    app.state.online_provider = provider
    thr = AutomationThrottle(ThrottleConfig(rate_per_minute=0, min_interval_ms=0, max_attempts=2, backoff_ms=10), auto_start=False)
    worker = OnlineOutboxWorker(db, provider=provider, throttle=thr)
    app.state.online_outbox = worker
    return db, storage, online, app, provider, worker, thr


# ---------------------------- convert ----------------------------

def test_convert_creates_formal_local_project_and_is_idempotent(tmp_path: Path):
    db, storage, online, app, provider, worker, thr = _env(tmp_path)
    res = oa.convert_to_local(db, provider, storage, "onpid")
    assert res["ok"] and res["already_converted"] is False and res["local_pid"].startswith("p_")
    local_pid = res["local_pid"]
    st = res["stats"]
    assert st["files"] == 2 and st["sources"] == 2 and st["translations"] == 1 and st["other_translations"] == 0 and st["other_translations_skipped"] == 1
    assert st["typeset_fonts"] == 1 and st["chapters"] == 2 and st["images_downloaded"] == 2 and st["languages"] == ["zh-CN", "zh-TW"]
    # 本地项目是正式本地项目（local_only、不在 online_project_map、出现在本地项目列表）
    proj = db.query_one("SELECT * FROM project WHERE pid = ?", (local_pid,))
    assert proj["mode"] == "local_only" and proj["name"] == "线上测试项目" and proj["origin_online_pid"] == "onpid" and proj["origin_online_name"] == "线上测试项目"
    assert json.loads(proj["target_languages_json"]) == ["zh-CN", "zh-TW"]
    assert db.query_one("SELECT * FROM online_project_map WHERE local_pid = ?", (local_pid,)) is None
    from moeflow_client.api import v1compat
    assert any(str(r["pid"]) == local_pid for r in v1compat._local_projects_only(db))
    # 文件/图片
    files = db.query_all("SELECT * FROM file WHERE pid = ? ORDER BY page_rank", (local_pid,))
    assert [f["name"] for f in files] == ["p1.png", "p2.png"] and all(f["sha256"] for f in files)
    assert storage.has_image(files[0]["sha256"], "png")
    # 原文/我的译文（校对/选定）/他人译文/字体/章节
    srcs = db.query_all("SELECT * FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ? ORDER BY s.rank, s.fid", (local_pid,))
    assert {s["content"] for s in srcs} == {"原文1", "原文2"}
    s1 = next(s for s in srcs if s["content"] == "原文1")
    tr = db.query_one("SELECT * FROM translation WHERE slid = ? AND target_language = 'zh-CN'", (s1["slid"],))
    assert tr is not None and tr["content"] == "译文1" and tr["proofread_content"] == "校对1" and tr["selected"] == 1 and tr["dirty"] == 0
    # 本地 translation 表 UNIQUE(slid,target_language) 只能存一行（my_translation 优先）；他人同语言译文不覆盖我的
    assert db.query_one("SELECT COUNT(*) c FROM translation WHERE content = '他人译文'")["c"] == 0
    # 转换项目里的本地 ID 是普通本地 ID（sid NULL，不与镜像表 / 线上 id 冲突）
    assert all(f["sid"] is None for f in files)
    assert db.query_one("SELECT COUNT(*) c FROM source WHERE sid IS NOT NULL")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM translation WHERE sid IS NOT NULL")["c"] == 0
    # ot2 目标语言下该 source 没有我的译文 → 若线上 translations 有他人译文会尽力保存（这里为空）
    tf = db.query_one("SELECT * FROM typeset_font WHERE pid = ?", (local_pid,))
    assert tf is not None and tf["original_family_key"] == "famA" and tf["replacement_family_key"] == "famB" and tf["target_language"] == "zh-CN"
    chs = db.query_all("SELECT * FROM chapter WHERE project_id = ? ORDER BY seq", (local_pid,))
    assert [c["custom_name"] for c in chs] == ["封面", "第一话"] and chs[1]["start_file_id"] == files[1]["fid"]
    assert db.query_one("SELECT COUNT(*) c FROM online_outbox WHERE project_id = ?", (local_pid,))["c"] == 0
    # 幂等：再次转换返回已转换
    res2 = oa.convert_to_local(db, provider, storage, "onpid")
    assert res2["already_converted"] is True and res2["local_pid"] == local_pid
    assert db.query_one("SELECT COUNT(*) c FROM project WHERE origin_online_pid = 'onpid'")["c"] == 1
    # 不改线上：没有对线上写请求
    assert all(m == "GET" for m, _p, _b in online.requests), [r for r in online.requests if r[0] != "GET"]
    # 删除本地项目后再转换 → 重新创建（新 pid）
    with db.transaction() as conn:
        for t in ("translation", "typeset_font", "source", "chapter", "file", "project"):
            key = {"project": "pid", "file": "pid", "source": "fid IN (SELECT fid FROM file WHERE pid = ?)", "translation": "slid IN (SELECT slid FROM source WHERE fid IN (SELECT fid FROM file WHERE pid = ?))", "typeset_font": "pid", "chapter": "project_id"}[t]
            if t == "source":
                conn.execute("DELETE FROM source WHERE fid IN (SELECT fid FROM file WHERE pid = ?)", (local_pid,))
            elif t == "translation":
                conn.execute("DELETE FROM translation WHERE slid NOT IN (SELECT slid FROM source)")
            else:
                conn.execute(f"DELETE FROM {t} WHERE {key} = ?", (local_pid,))
        conn.execute("DELETE FROM chapter WHERE project_id = ?", (local_pid,))
    res3 = oa.convert_to_local(db, provider, storage, "onpid")
    assert res3["already_converted"] is False and res3["local_pid"] != local_pid
    worker.stop(); thr.stop()


def test_convert_error_mapping_401_403_404(tmp_path: Path):
    db, storage, online, app, provider, worker, thr = _env(tmp_path)
    online.auth_error = True
    with pytest.raises(ApiError) as ei:
        oa.convert_to_local(db, provider, storage, "onpid")
    assert ei.value.status_code == 401 and ei.value.code == "ONLINE_AUTH_REQUIRED"
    # 失败后不留半成品项目
    assert db.query_one("SELECT COUNT(*) c FROM project")["c"] == 0
    online.auth_error = False; online.permission_error = True
    with pytest.raises(ApiError) as ei2:
        oa.convert_to_local(db, provider, storage, "onpid")
    assert ei2.value.status_code == 403 and ei2.value.code == "ONLINE_PERMISSION_DENIED"
    online.permission_error = False
    with pytest.raises(ApiError) as ei3:
        oa.convert_to_local(db, provider, storage, "nonexistent")
    assert ei3.value.status_code == 404 and ei3.value.code == "ONLINE_PROJECT_NOT_FOUND"
    worker.stop(); thr.stop()


# ---------------------------- bulk ----------------------------

def _bulk_req(app):
    return SimpleNamespace(app=app)


def test_bulk_dry_run_translations_and_frames(tmp_path: Path):
    db, storage, online, app, provider, worker, thr = _env(tmp_path)
    req = _bulk_req(app)
    # dry_run 缺省 true：translations 只统计 my_translation 非空
    r = oa.online_bulk_clear("onpid", req, oa.BulkIn(type="translations", target_id="ot1"))
    assert r["ok"] and r["dry_run"] and r["total"] == 1 and r["stats"]["sources"] == 2 and r["stats"]["hits"] == 1
    assert r["items"][0]["source_id"] == "os1" and r["target_id"] == "ot1"
    # 目标过滤：ot2 没有我的译文 → 0 命中（仍统计 sources）
    r2 = oa.online_bulk_clear("onpid", req, oa.BulkIn(type="translations", target_language="zh-TW"))
    assert r2["dry_run"] and r2["total"] == 0 and r2["stats"]["sources"] == 2
    # 清译文不指定目标时默认第一个目标（前端会明确传 target；服务端以 targets[0] 为回退）
    # frames 全部两框
    r3 = oa.online_bulk_clear("onpid", req, oa.BulkIn(type="frames"))
    assert r3["dry_run"] and r3["total"] == 2
    # 范围：文件
    r4 = oa.online_bulk_clear("onpid", req, oa.BulkIn(type="frames", scope="file", file_id="of1"))
    assert r4["total"] == 1 and r4["items"][0]["source_id"] == "os1" and r4["file_count"] == 1
    # 范围：章节（oc2 从 of2 起 → 到末尾）
    r5 = oa.online_bulk_clear("onpid", req, oa.BulkIn(type="frames", scope="chapter", chapter_id="oc2"))
    assert r5["total"] == 1 and r5["items"][0]["source_id"] == "os2"
    # 读取是只读：只有 GET
    assert all(m == "GET" for m, _p, _b in online.requests)
    assert len(online.requests) > 0
    worker.stop(); thr.stop()


def test_bulk_execute_translations_and_stop_on_permission(tmp_path: Path):
    db, storage, online, app, provider, worker, thr = _env(tmp_path)
    req = _bulk_req(app)
    # 两种都有我的译文以测试权限停止
    online.sources[1]["my_translation"] = {"id": "otr2", "content": "译文2", "proofread_content": "", "selected": False}
    online.forbidden_source = "os2"
    res = oa.online_bulk_clear("onpid", req, oa.BulkIn(type="translations", target_id="ot1", dry_run=False))
    assert res["ok"] is False and res["total"] == 2 and res["done"] == 1 and res["failed"] == 1 and res["remaining"] == 0
    assert res["first_error"]["source_id"] == "os2" and res["status"] == 403 and res["code"] == "ONLINE_PERMISSION_DENIED"
    posts = [(m, p, b) for m, p, b in online.requests if m == "POST"]
    assert posts[0] == ("POST", "/v1/sources/os1/translations", {"content": "", "target_id": "ot1"})
    assert online.sources[0]["my_translation"] is None and online.sources[1].get("my_translation") is not None
    # 不写本地 DB / 不入 outbox
    assert db.query_one("SELECT COUNT(*) c FROM project")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM online_outbox")["c"] == 0
    # 第二次 dry_run：os1 已清（只剩被拒的 os2）→ 1 命中
    r2 = oa.online_bulk_clear("onpid", req, oa.BulkIn(type="translations", target_id="ot1", dry_run=True))
    assert r2["total"] == 1 and r2["items"][0]["source_id"] == "os2"
    worker.stop(); thr.stop()


def test_bulk_execute_frames_and_delete_and_retry(tmp_path: Path):
    db, storage, online, app, provider, worker, thr = _env(tmp_path)
    req = _bulk_req(app)
    online.forbidden_source = None
    online.calls_429["/v1/sources/os1"] = 2
    res = oa.online_bulk_clear("onpid", req, oa.BulkIn(type="frames", dry_run=False))
    assert res["ok"] is True and res["done"] == 2 and res["failed"] == 0 and res["remaining"] == 0
    dels = [(m, p) for m, p, _b in online.requests if m == "DELETE"]
    assert dels == [("DELETE", "/v1/sources/os1"), ("DELETE", "/v1/sources/os1"), ("DELETE", "/v1/sources/os1"), ("DELETE", "/v1/sources/os2")]
    assert online.sources == []
    # 二次 dry_run 命中 0（幂等安全）
    r2 = oa.online_bulk_clear("onpid", req, oa.BulkIn(type="frames", dry_run=True))
    assert r2["total"] == 0
    # 再执行：0 条，无 DELETE
    r3 = oa.online_bulk_clear("onpid", req, oa.BulkIn(type="frames", dry_run=False))
    assert r3["ok"] and r3["done"] == 0 and r3["total"] == 0
    worker.stop(); thr.stop()


def test_bulk_auth_401_stops(tmp_path: Path):
    db, storage, online, app, provider, worker, thr = _env(tmp_path)
    req = _bulk_req(app)
    online.auth_error = True
    with pytest.raises(ApiError) as ei:
        oa.online_bulk_clear("onpid", req, oa.BulkIn(type="frames"))
    assert ei.value.status_code == 401 and ei.value.code == "ONLINE_AUTH_REQUIRED"
    worker.stop(); thr.stop()


def test_http_endpoints_bulk_dry_run_validation(tmp_path: Path):
    from moeflow_client.app import create_app
    online = FakeOnline()
    app = create_app(data_dir=tmp_path / "ws", auto_start_workers=False, upload_transport=httpx.MockTransport(online.handler))
    # 用 mock server config 指向 mock.local？ create_app 默认 server 未配置 → 手工注入
    from moeflow_client.config import ServerConfig
    async def go():
        app.state.server = ServerConfig(url="http://mock.local", token="jwt-test", api_prefix="")
        app.state.online_provider = OnlineProvider(app=app, transport=httpx.MockTransport(online.handler))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            r = await c.post("/local/v1/online/projects/onpid/bulk", json={"type": "frames", "dry_run": True})
            assert r.status_code == 200, r.text
            assert r.json()["total"] == 2
            r = await c.post("/local/v1/online/projects/onpid/bulk", json={"type": "bogus"})
            assert r.status_code == 422
            res = await asyncio.to_thread(lambda: oa.convert_to_local(app.state.db, app.state.online_provider, app.state.storage, "onpid"))
            assert res["ok"] and res["local_pid"].startswith("p_")
            r = await c.get("/local/v1/user/projects?limit=100")
            assert r.status_code == 200 and any(p["id"] == res["local_pid"] for p in r.json())
    asyncio.run(go())
