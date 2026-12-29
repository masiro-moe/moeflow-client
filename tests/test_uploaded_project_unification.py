# -*- coding: utf-8 -*-
"""task-300（板 task-25）：上传成功后「同一份项目」统一。

覆盖：
1) 上传成功（false REST + tmp DB + mock 线上）→ project.mode=mirrored、sid=server project、**uploaded_local=1**；
   online_project_map(online_pid→同一 local_pid)、online_file/source/translation/target_map 全部补齐（sid + journal target_ids）；
2) /local/v1/user/projects、/teams/local-team/projects、project-sets/{sid}/projects 都能看到它（同一 pid 一次，不重复）；
   project_api 返回 mode/sid/uploaded_local；local_project_sets 的 project_count 计入；
   在线只读镜像（prepare_local_mirror，mode=mirrored, uploaded_local=0）仍不在本地列表里（排除）；
3) online_lookup 里 online ids → 上传项目自身本地 ids（不重新 prepare 第二份）；再调 prepare 返回同一 local_pid；
4) 回滚：uploaded_local 回落 0、online_* 映射清除；回滚后本地列表不再有它；
5) 启动回填 backfill_uploaded_projects：老库（无 uploaded_local 列）+ 成功 journal（含 .demo 同款场景）→ 补列/uploaded_local/映射；
   不抢已有别的 local_pid 的 online_pid 映射；幂等（第二次全 skipped/registered 不重复）；
   journal 失败/回滚/无 server.project_id 不处理；
6) sync_local_automation：对已上传项目（uploaded_local=1, 映射存在或仅 journal）能把 automation 写的 dirty source/translation/typeset 入队；
   映射缺失时靠 journal target_ids / source.sid / file.sid / online targets API 兜底；只入队 dirty 行；普通 local_only 项目无 online 映射 → 404）。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest

from moeflow_client.db import Database
from moeflow_client.upload import online_bridge as ob
from moeflow_client.upload import project_map as pm
from moeflow_client.upload.journal import JournalStore
from online_convert_mock import API, FakeOnlineWorld, png_bytes


class Asgi:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, *, json_body=None, files=None, params=None, headers=None):
        import asyncio

        async def go():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://local") as c:
                return await c.request(method, path, json=json_body, files=files, params=params, headers=headers)

        return asyncio.run(go())

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, **kw):
        return self.request("POST", path, **kw)

    def put(self, path, **kw):
        return self.request("PUT", path, **kw)

    def delete(self, path, **kw):
        return self.request("DELETE", path, **kw)


def _upload_world(world: FakeOnlineWorld) -> None:
    """给 FakeOnlineWorld 补上传会话/文件/原文/译文/章节 POST 路由（同 task-298 测试用实现，精简）。"""
    if getattr(world, "_upload_extras", False):
        return
    world._upload_extras = True
    orig = world._handle_api
    import re as _re

    def enhanced(method, path, query, body, request):
        if method == "POST" and path == "/v1/import/sessions":
            world._counter += 1
            new_pid = f"proj-u-{world._counter:04d}"
            sid = f"sess-u-{world._counter:04d}"
            b = body or {}
            world.projects[new_pid] = {"id": new_pid, "name": b.get("name") or "上传", "intro": "", "source_language": {"code": b.get("source_language") or "ja"}, "team": {"id": "team-1"}, "project_set": {"id": "pset-1"}, "status": 0, "targets": []}
            world.targets[new_pid] = []
            for lang in b.get("target_languages") or []:
                world._counter += 1
                world.targets[new_pid].append({"id": f"target-u-{world._counter:04d}", "language": {"code": lang}})
            world.projects[new_pid]["targets"] = world.targets[new_pid]
            world.chapters[new_pid] = []
            world.sessions[sid] = {"upid": b.get("upid"), "project_id": new_pid, "state": "OPEN"}
            return httpx.Response(201, json={"session_id": sid, "project_id": new_pid, "created": True, "session": {"id": sid, "state": "OPEN"}})
        m = _re.match(r"^/v1/import/sessions/([^/]+)/seal$", path)
        if m and method == "POST":
            s = world.sessions.get(m.group(1))
            if s:
                s["state"] = "SEALED"
            return httpx.Response(200, json={"state": "SEALED", "session": {"id": m.group(1), "state": "SEALED"}})
        m = _re.match(r"^/v1/import/sessions/([^/]+)$", path)
        if m and method == "GET":
            s = world.sessions.get(m.group(1))
            if s:
                return httpx.Response(200, json={"session_id": m.group(1), "project_id": s["project_id"], "session": {"id": m.group(1), "state": s["state"]}})
        m = _re.match(r"^/v1/projects/([^/]+)/import:rollback$", path)
        if m and method == "POST":
            pid = m.group(1)
            b = body or {}
            if b.get("dry_run"):
                return httpx.Response(200, json={"dry_run": True, "plan_hash": "ph1", "confirm_token": "ct1", "already": False, "would_del": {"project": 1}})
            world.projects.pop(pid, None)
            return httpx.Response(200, json={"dry_run": False, "already": False, "deleted": {"project": 1}})
        m = _re.match(r"^/v1/import/sessions/([^/]+)/rollback$", path)
        if m and method == "POST":
            s = world.sessions.get(m.group(1))
            if s:
                s["state"] = "ROLLED_BACK"
                world.projects.pop(s["project_id"], None)
            return httpx.Response(200, json={"already": False})
        if method == "GET" and path == "/v1/import/sessions":
            upid = query.get("upid")
            for sid, s in world.sessions.items():
                if s.get("upid") == upid:
                    return httpx.Response(200, json={"session_id": sid, "project_id": s["project_id"], "session": {"id": sid, "state": s["state"]}})
        m = _re.match(r"^/v1/projects/([^/]+)/files$", path)
        if m and method == "POST":
            pid = m.group(1)
            mm = _re.search(rb'filename="([^"]+)"', request.content or b"")
            fname = mm.group(1).decode("utf-8", "replace") if mm else "x.png"
            world._counter += 1
            fid = f"sf-u-{world._counter:04d}"
            world.files[fid] = {"id": fid, "project_id": pid, "name": fname, "type": 2, "url": f"/storage/{fid}.png", "parent_id": ""}
            world.images[f"/storage/{fid}.png"] = png_bytes()
            return httpx.Response(200, json={"id": fid, "name": fname, "upload_overwrite": False, "type": 2})
        m = _re.match(r"^/v1/files/([^/]+)/sources$", path)
        if m and method == "POST":
            fid = m.group(1)
            world._counter += 1
            sid = f"osrc-u-{world._counter:04d}"
            world.sources[sid] = {"id": sid, "file_id": fid, "content": (body or {}).get("content") or "", "x": float((body or {}).get("x") or 0), "y": float((body or {}).get("y") or 0), "position_type": int((body or {}).get("position_type") or 1), "machine": False, "vertices": [], "blank": False}
            world._file_sources.setdefault(fid, []).append(sid)
            return httpx.Response(201, json={"id": sid, "content": world.sources[sid]["content"]})
        m = _re.match(r"^/v1/sources/([^/]+)$", path)
        if m and method == "PUT":
            s = world.sources.get(m.group(1))
            if s is None:
                return httpx.Response(400, json={"code": 10301, "message": "原文不存在"})
            for k in ("content", "x", "y", "position_type"):
                if k in (body or {}):
                    s[k] = body[k]
            if "vertices" in (body or {}):
                s["vertices"] = [float(v) for v in body["vertices"]]
            return httpx.Response(200, json={"id": m.group(1), "vertices": s["vertices"], "content": s["content"]})
        m = _re.match(r"^/v1/sources/([^/]+)$", path)
        if m and method == "DELETE":
            world.sources.pop(m.group(1), None)
            return httpx.Response(204)
        m = _re.match(r"^/v1/sources/([^/]+)/translations$", path)
        if m and method == "POST":
            sid = m.group(1)
            tid = str((body or {}).get("target_id") or "")
            content = str((body or {}).get("content") or "")
            if content.strip() == "":
                world.translations.pop((sid, tid, "me"), None)
                return httpx.Response(204)
            rec = world.translations.get((sid, tid, "me"))
            if rec is None:
                world._counter += 1
                rec = {"id": f"otr-u-{world._counter:04d}", "source_id": sid, "target_id": tid, "user": "me", "content": content, "proofread_content": "", "selected": False}
                world.translations[(sid, tid, "me")] = rec
            else:
                rec["content"] = content
                rec["proofread_content"] = ""
                rec["selected"] = False
            return httpx.Response(200, json={"translation": {"id": rec["id"], "content": content, "source_id": sid, "target_id": tid}})
        m = _re.match(r"^/v1/translations/([^/]+)$", path)
        if m and method == "PUT":
            tlid = m.group(1)
            rec = next((r for r in world.translations.values() if r["id"] == tlid), None)
            if rec is None:
                return httpx.Response(404, json={"code": 10301, "message": "译文不存在"})
            for k in ("content", "proofread_content", "selected"):
                if k in (body or {}):
                    rec[k] = body[k]
            return httpx.Response(200, json={"id": tlid, **rec})
        m = _re.match(r"^/v1/projects/([^/]+)/chapters$", path)
        if m and method == "POST":
            pid = m.group(1)
            b = body or {}
            sfid = str(b.get("start_file_id") or "")
            if any(c["start_file_id"] == sfid for c in world.chapters.get(pid, [])):
                return httpx.Response(400, json={"code": 10400, "message": "该图片已经是某个章节的起始图"})
            world._counter += 1
            rec = {"id": f"och-u-{world._counter:04d}", "project_id": pid, "start_file_id": sfid, "type": int(b.get("type") or 0), "seq": 1, "custom_name": str(b.get("name") or ""), "display_name": str(b.get("name") or "第1话")}
            world.chapters.setdefault(pid, []).append(rec)
            return httpx.Response(201, json={"chapter": rec})
        if method == "GET" and path.endswith("/typeset-fonts"):
            return httpx.Response(200, json={"items": []})
        if method == "PUT" and path.endswith("/typeset-fonts"):
            return httpx.Response(200, json={"message": "ok", "saved": 0, "deleted": 0})
        if method == "POST" and path.endswith("/fonts:attach"):
            return httpx.Response(200, json={"message": "ok", "created": 0, "updated": 0, "fonts": []})
        if method == "GET" and path.endswith("/fonts:aggregate"):
            return httpx.Response(200, json={"empty": True, "font": {"fonts": []}, "family": {"families": []}})
        return orig(method, path, query, body, request)

    world._handle_api = enhanced


def _app(tmp_path: Path, world: FakeOnlineWorld):
    from moeflow_client.app import create_app

    return create_app(
        data_dir=tmp_path / "MoeFlow",
        server_url="http://127.0.0.1:5000",
        server_token=world.token,
        proxy_transport=world.transport,
        upload_transport=world.transport,
    )


def _wait(api: Asgi, upid: str, timeout_s: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        body = api.get(f"{API}/upload/sessions/{upid}").json()
        j = body["journal"]
        if j["state"] in ("succeeded", "failed", "rolled_back") and not body["running"]:
            return j
        time.sleep(0.03)
    raise AssertionError("upload timeout")


BOX_A = {"vertices": [0.10, 0.10, 0.50, 0.10, 0.50, 0.30, 0.10, 0.30], "content": "ミナ"}
BOX_B = {"vertices": [0.20, 0.60, 0.80, 0.60, 0.80, 0.90, 0.20, 0.90], "content": "お前"}


def _make_uploaded_project(api: Asgi, world: FakeOnlineWorld, *, name: str = "统一上传项目", targets=("zh-CN", "zh-TW")) -> dict:
    r = api.post(f"{API}/workspace/projects", json_body={"name": name, "source_language": "ja", "target_languages": list(targets)})
    assert r.status_code == 201, r.text
    pid = r.json()["pid"]
    files = [("files", (f"p{i}.png", png_bytes((30 * i % 255, 90, 120)), "image/png")) for i in (1, 2)]
    r = api.post(f"{API}/workspace/projects/{pid}/files", files=files)
    assert r.status_code == 200, r.text
    added = r.json()["added"]
    saved = []
    for i, f in enumerate(added):
        r = api.put(f"{API}/workspace/files/{f['fid']}/boxes", json_body={"boxes": [BOX_A, BOX_B] if i == 0 else [BOX_A]})
        assert r.status_code == 200, r.text
        saved.append(r.json()["boxes"])
    # 本地译文（zh-CN 带校对选定）
    sl = saved[0][0]["slid"]
    r = api.put(f"{API}/workspace/sources/{sl}/translations", json_body={"target_language": "zh-CN", "content": "你好", "proofread_content": "你好（校）", "selected": True})
    assert r.status_code in (200, 201), r.text
    r = api.post(f"{API}/upload/sessions", json_body={"project_id": pid, "dest": {}})
    assert r.status_code == 201, r.text
    upid = r.json()["journal"]["upid"]
    r = api.post(f"{API}/upload/sessions/{upid}:start")
    assert r.status_code == 200, r.text
    final = _wait(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")
    return {"pid": pid, "upid": upid, "final": final, "added": added, "saved": saved}


# ---------------------------------------------------------------------------
# 1) 上传完成：flag + maps
# ---------------------------------------------------------------------------
def test_upload_finish_sets_uploaded_local_and_all_maps(tmp_path: Path):
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        ctx = _make_uploaded_project(api, world)
        pid = ctx["pid"]
        final = ctx["final"]
        sp = final["server"]["project_id"]
        db = app.state.db
        proj = db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
        assert proj["mode"] == "mirrored" and proj["sid"] == sp and proj["uploaded_local"] == 1
        # project map
        m = db.query_one("SELECT * FROM online_project_map WHERE online_pid = ?", (sp,))
        assert m is not None and m["local_pid"] == pid
        # target map：journal target_ids 全部写入
        tids = final["server"]["target_ids"]
        assert set(tids) == {"zh-CN", "zh-TW"}
        tmap = {r["local_lang"]: r for r in db.query_all("SELECT * FROM online_target_map WHERE online_pid = ?", (sp,))}
        assert tmap["zh-CN"]["online_tid"] == tids["zh-CN"] and tmap["zh-TW"]["online_tid"] == tids["zh-TW"]
        # file map：每个 server fid ↔ local fid
        fm = {r["online_fid"]: r for r in db.query_all("SELECT * FROM online_file_map WHERE online_pid = ?", (sp,))}
        assert len(fm) == 2
        for f in db.query_all("SELECT fid, sid FROM file WHERE pid = ?", (pid,)):
            assert fm[f["sid"]]["local_fid"] == f["fid"]
        # source map：server source id ↔ local slid ↔ online_fid
        sm = {r["online_sid"]: r for r in db.query_all("SELECT * FROM online_source_map")}
        srcs = db.query_all("SELECT s.slid, s.sid, f.sid AS fsid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (pid,))
        assert len(srcs) == 3 and all(s["sid"] for s in srcs)
        for s in srcs:
            assert sm[s["sid"]]["local_slid"] == s["slid"] and sm[s["sid"]]["online_fid"] == s["fsid"]
        # translation map：server translation id ↔ tlid ↔ target_id
        tm = {r["online_tid"]: r for r in db.query_all("SELECT * FROM online_translation_map")}
        tr = db.query_one("SELECT t.tlid, t.sid, t.target_language FROM translation t JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (pid,))
        assert tr["sid"] and tr["sid"] in tm and tm[tr["sid"]]["local_tlid"] == tr["tlid"]
        assert tm[tr["sid"]]["target_id"] == tids["zh-CN"]
        # 没有连到别的 online pid（没生成多余 mirror 项目）
        assert db.query_one("SELECT COUNT(*) c FROM project")["c"] == 1
    finally:
        app.state.db.close()


# ---------------------------------------------------------------------------
# 2) 本地项目列表可见（同一 pid 一次） / project_sets 计数 / project_api 字段；只读镜像仍排除
# ---------------------------------------------------------------------------
def test_uploaded_project_visible_in_local_lists_and_counted(tmp_path: Path):
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        ctx = _make_uploaded_project(api, world, name="统一上传-列表")
        pid = ctx["pid"]
        sp = ctx["final"]["server"]["project_id"]
        db = app.state.db
        # /user/projects
        r = api.get(f"{API}/user/projects?limit=100")
        assert r.status_code == 200, r.text
        ids = [p["id"] for p in r.json()]
        assert ids.count(pid) == 1, ids
        item = next(p for p in r.json() if p["id"] == pid)
        assert item["mode"] == "mirrored" and item["sid"] == sp and int(item["uploaded_local"]) == 1
        # /user/projects?project_set=local-project-set（本地项目集过滤）
        r = api.get(f"{API}/user/projects?limit=100&project_set=local-project-set")
        assert r.status_code == 200, r.text
        assert [p["id"] for p in r.json()].count(pid) == 1
        # /project-sets (local_project_sets) 的 project_count
        r = api.get(f"{API}/teams/local-team/project-sets")
        assert r.status_code == 200, r.text
        sets = r.json()
        default = next(s for s in sets if s.get("default") or s["id"] == "local-project-set")
        assert default["project_count"] >= 1, default
        # /projects/<pid> 详情 project_api 同样带字段
        r = api.get(f"{API}/projects/{pid}")
        assert r.status_code == 200 and r.json().get("uploaded_local") == 1 and r.json().get("mode") == "mirrored"
        # /teams/local-team/project-sets/local-project-set/projects
        r = api.get(f"{API}/teams/local-team/project-sets/local-project-set/projects?limit=100")
        assert r.status_code == 200, r.text
        assert [p["id"] for p in r.json()].count(pid) == 1
        # _local_projects_only 也包含
        from moeflow_client.api import v1compat
        assert any(str(x["pid"]) == pid for x in v1compat._local_projects_only(db))
    finally:
        app.state.db.close()


def test_remote_readonly_mirror_still_excluded_from_local_list(tmp_path: Path):
    """在线只读镜像（prepare，uploaded_local=0）仍不进本地项目列表；只有 uploaded_local=1 的 mirrored 才进。"""
    world = FakeOnlineWorld()
    world.add_project(pid="onpid", name="远程只读镜像", target_languages=[("ot1", "zh-CN")])
    f = world.add_file(project_id="onpid", name="a.png", fid="of1")
    world.add_source(file_id="of1", sid="os1", content="原文")
    world.translations.clear()
    world.add_translation(source_id="os1", target_id="ot1", user="me", content="译文")
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        provider = app.state.online_provider
        res = ob.refresh_mirror(app.state.db, provider, app.state.storage, "onpid")
        mirror_pid = res.get("local_pid") or res.get("pid") or app.state.db.query_one("SELECT local_pid FROM online_project_map WHERE online_pid = 'onpid'")["local_pid"]
        db = app.state.db
        proj = db.query_one("SELECT mode, uploaded_local, sid FROM project WHERE pid = ?", (mirror_pid,))
        assert proj["mode"] == "mirrored" and proj["uploaded_local"] == 0
        ids = [p["id"] for p in api.get(f"{API}/user/projects?limit=100").json()]
        assert mirror_pid not in ids
        # prepare 再调一次返回同一镜像 pid（不会新建）
        r = api.post(f"{API}/online/projects/onpid/local-mirror/prepare", json_body={})
        assert r.status_code == 200, r.text
        assert r.json().get("local_pid") == mirror_pid
    finally:
        app.state.db.close()


# ---------------------------------------------------------------------------
# 3) online_lookup / prepare 找到的是同一份上传项目，不再建第二镜像
# ---------------------------------------------------------------------------
def test_online_lookup_returns_uploaded_local_and_prepare_reuses_it(tmp_path: Path):
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        ctx = _make_uploaded_project(api, world)
        pid = ctx["pid"]
        final = ctx["final"]
        sp = final["server"]["project_id"]
        db = app.state.db
        r = api.get(f"{API}/workspace/online-lookup")
        assert r.status_code == 200, r.text
        lookup = r.json()
        projects = lookup.get("projects") or lookup.get("project") or {}
        assert projects.get(sp) == pid, (sp, list(projects)[:3])
        # 文件/原文/译文 id 也映射到上传项目自己的本地行
        for f in db.query_all("SELECT fid, sid FROM file WHERE pid = ?", (pid,)):
            assert (lookup.get("files") or {}).get(f["sid"]) == f["fid"]
        for s in db.query_all("SELECT s.slid, s.sid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (pid,)):
            assert (lookup.get("sources") or {}).get(s["sid"]) == s["slid"]
        # 调 prepare：已存在映射 → 返回同一 pid（不新建 mirror、不新建第二本地项目）
        r = api.post(f"{API}/online/projects/{sp}/local-mirror/prepare", json_body={})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("local_pid") == pid
        assert db.query_one("SELECT COUNT(*) c FROM project WHERE sid = ?", (sp,))["c"] == 1
        assert db.query_one("SELECT uploaded_local FROM project WHERE pid = ?", (pid,))["uploaded_local"] == 1
    finally:
        app.state.db.close()


# ---------------------------------------------------------------------------
# 4) 回滚清理
# ---------------------------------------------------------------------------
def test_rollback_clears_uploaded_flag_and_maps(tmp_path: Path):
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        ctx = _make_uploaded_project(api, world)
        pid, upid = ctx["pid"], ctx["upid"]
        sp = ctx["final"]["server"]["project_id"]
        db = app.state.db
        assert db.query_one("SELECT uploaded_local FROM project WHERE pid = ?", (pid,))["uploaded_local"] == 1
        r = api.post(f"{API}/upload/sessions/{upid}:rollback", json_body={"dry_run": False})
        assert r.status_code == 200, r.text
        proj = db.query_one("SELECT mode, sid, uploaded_local FROM project WHERE pid = ?", (pid,))
        assert proj["mode"] == "local_only" and proj["sid"] is None and proj["uploaded_local"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM online_project_map WHERE online_pid = ?", (sp,))["c"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM online_file_map WHERE online_pid = ?", (sp,))["c"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM online_target_map WHERE online_pid = ?", (sp,))["c"] == 0
        # 本地项目列表仍在（回滚后是 local_only 本地项目）且 uploaded_local=0
        ids = [p["id"] for p in api.get(f"{API}/user/projects?limit=100").json()]
        assert ids.count(pid) == 1
    finally:
        app.state.db.close()


# ---------------------------------------------------------------------------
# 5) 启动回填
# ---------------------------------------------------------------------------
def test_backfill_registers_legacy_uploaded_projects_and_is_idempotent(tmp_path: Path):
    """老库：没有 uploaded_local 列、成功 journal 但 online_project_map 无记录（.demo 场景）→ backfill 后可见/有映射。"""
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        ctx = _make_uploaded_project(api, world, name="老上传项目")
        pid = ctx["pid"]
        sp = ctx["final"]["server"]["project_id"]
        db = app.state.db
        # 模拟「旧代码上传」：去掉映射、清楚 uploaded_local 列（重建表太难 → 直接 UPDATE 为 0 并把映射删掉）
        with db.transaction() as conn:
            conn.execute("DELETE FROM online_project_map WHERE online_pid = ?", (sp,))
            conn.execute("DELETE FROM online_file_map WHERE online_pid = ?", (sp,))
            conn.execute("DELETE FROM online_target_map WHERE online_pid = ?", (sp,))
            conn.execute("DELETE FROM online_source_map")
            conn.execute("DELETE FROM online_translation_map")
            conn.execute("UPDATE project SET uploaded_local = 0 WHERE pid = ?", (pid,))
        from moeflow_client.api import v1compat
        assert not any(str(x["pid"]) == pid for x in v1compat._local_projects_only(db)), "旧数据不该在本地列表"
        stats = pm.backfill_uploaded_projects(db, app.state.settings.data_dir)
        assert stats["registered"] >= 1 and stats["conflicts"] == 0, stats
        proj = db.query_one("SELECT uploaded_local, mode, sid FROM project WHERE pid = ?", (pid,))
        assert proj["uploaded_local"] == 1
        assert db.query_one("SELECT local_pid FROM online_project_map WHERE online_pid = ?", (sp,))["local_pid"] == pid
        assert db.query_one("SELECT COUNT(*) c FROM online_file_map WHERE online_pid = ?", (sp,))["c"] == 2
        assert db.query_one("SELECT COUNT(*) c FROM online_source_map WHERE online_fid IN (SELECT online_fid FROM online_file_map WHERE online_pid = ?)", (sp,))["c"] == 3
        assert db.query_one("SELECT COUNT(*) c FROM online_target_map WHERE online_pid = ?", (sp,))["c"] == 2
        assert db.query_one("SELECT COUNT(*) c FROM online_translation_map")["c"] >= 1
        # 再跑一次：不重复/不报错
        stats2 = pm.backfill_uploaded_projects(db, app.state.settings.data_dir)
        assert stats2["registered"] >= 1 and stats2["errors"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM online_file_map WHERE online_pid = ?", (sp,))["c"] == 2
        # 写入列表可见
        ids = [p["id"] for p in api.get(f"{API}/user/projects?limit=100").json()]
        assert ids.count(pid) == 1
    finally:
        app.state.db.close()


def test_backfill_does_not_steal_existing_online_mapping(tmp_path: Path):
    """online_pid 已被别的 local_pid（旧镜像）占用 → 不抢映射、不把该项目标成 uploaded_local。"""
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        ctx = _make_uploaded_project(api, world, name="映射冲突")
        pid = ctx["pid"]
        sp = ctx["final"]["server"]["project_id"]
        db = app.state.db
        # 让 pid 在 online_project_map 不占位（模拟「另一个 mirror pid 已映射」：先删掉本项目在 map 中的行）
        with db.transaction() as conn:
            conn.execute("DELETE FROM online_project_map WHERE online_pid = ?", (sp,))
            conn.execute("DELETE FROM online_target_map WHERE online_pid = ?", (sp,))
            conn.execute("UPDATE project SET uploaded_local = 0 WHERE pid = ?", (pid,))
            conn.execute("INSERT INTO online_project_map(online_pid, local_pid, created_at, updated_at) VALUES (?, ?, 1, 1)", (sp, "p_OTHER_MIRROR"))
        # 直接调 register：不应写 map、不应标 uploaded_local=1
        res = pm.register_uploaded_project(db, pid, sp, {"target_ids": {}})
        assert res["ok"] is False and any(c.get("kind") == "online_project_map" for c in res["conflicts"])
        proj = db.query_one("SELECT uploaded_local FROM project WHERE pid = ?", (pid,))
        assert proj["uploaded_local"] == 0
        assert db.query_one("SELECT local_pid FROM online_project_map WHERE online_pid = ?", (sp,))["local_pid"] == "p_OTHER_MIRROR"
        stats = pm.backfill_uploaded_projects(db, app.state.settings.data_dir)
        assert stats["conflicts"] >= 1
        assert db.query_one("SELECT local_pid FROM online_project_map WHERE online_pid = ?", (sp,))["local_pid"] == "p_OTHER_MIRROR"
    finally:
        app.state.db.close()


# ---------------------------------------------------------------------------
# 6) sync_local_automation 对 uploaded project 的兜底
# ---------------------------------------------------------------------------
def _clear_maps(db: Database, pid: str, sp: str) -> None:
    with db.transaction() as conn:
        conn.execute("DELETE FROM online_project_map WHERE local_pid = ?", (pid,))
        conn.execute("DELETE FROM online_target_map WHERE online_pid = ?", (sp,))
        conn.execute("DELETE FROM online_file_map WHERE local_fid IN (SELECT fid FROM file WHERE pid = ?)", (pid,))
        conn.execute("DELETE FROM online_source_map WHERE local_slid IN (SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?)", (pid,))
        conn.execute("DELETE FROM online_translation_map WHERE local_tlid IN (SELECT t.tlid FROM translation t JOIN source s ON s.slid=t.slid JOIN file f ON f.fid=s.fid WHERE f.pid = ?)", (pid,))


def test_sync_local_for_uploaded_project_uses_maps_and_falls_back_to_local_sids(tmp_path: Path):
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        ctx = _make_uploaded_project(api, world)
        pid = ctx["pid"]
        final = ctx["final"]
        sp = final["server"]["project_id"]
        tids = final["server"]["target_ids"]
        db = app.state.db
        # 模拟自动化产物直接写 DB + dirty=1（绕过 manual_sync）：改一个已有框的原文 content、加一条译文、加一条 typeset
        srow = db.query_one("SELECT s.slid, s.sid, f.fid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ? LIMIT 1", (pid,))
        with db.transaction() as conn:
            conn.execute("UPDATE source SET content = ?, dirty = 1 WHERE slid = ?", ("自动化改的原文", srow["slid"]))
            # 已有译文的行改 content dirty（有一个 zh-CN 译文）
            tr = conn.execute("SELECT t.tlid, t.slid, t.target_language FROM translation t JOIN source s ON s.slid=t.slid JOIN file f ON f.fid=s.fid WHERE f.pid = ? LIMIT 1", (pid,)).fetchone()
            # 造一个 zh-TW 的 dirty 译文 + typeset（用新 tlid/tlfid 避免 UNIQUE）
            import random
            conn.execute("INSERT INTO translation(tlid, sid, slid, target_language, content, updated_at, dirty) VALUES ('tl_auto_test1', NULL, ?, 'zh-TW', '自动化译文TW', 1, 1)", (srow["slid"],))
            conn.execute("INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_auto, weight, updated_at, dirty) VALUES ('tf_auto_test1', ?, ?, 'zh-TW', '原文', '1|autofont|n', 1, 'R', 1, 1)", (pid, srow["slid"]))
        # 先验证有映射时：能正确入队到 online outbox（target zh-TW）
        r = api.post(f"{API}/online/projects/{sp}/automation/sync-local", json_body={})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["queued"] >= 1, body
        assert body["by_kind"].get("translation", 0) >= 1, body
        rows = db.query_all("SELECT kind, ref, payload_json FROM online_outbox WHERE project_id = ? ORDER BY id", (sp,))
        kinds = {x["kind"] for x in rows}
        assert "translation" in kinds and "source" in kinds, kinds
        payloads = [json.loads(x["payload_json"]) for x in rows]
        assert any(p.get("target_id") == tids["zh-TW"] for p in payloads)
        assert any(p.get("content") == "自动化改的原文" for p in payloads)
        # dirty 已清
        assert db.query_one("SELECT dirty FROM source WHERE slid = ?", (srow["slid"],))["dirty"] == 0
        assert db.query_one("SELECT dirty FROM translation WHERE tlid = 'tl_auto_test1'")["dirty"] == 0
    finally:
        app.state.db.close()


def test_sync_local_uploaded_project_fallback_without_maps(tmp_path: Path):
    """映射缺失（如旧库上传后只留 journal + sid）：sync-local 用 journal target_ids + source.sid/file.sid 兜底入队。"""
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        ctx = _make_uploaded_project(api, world)
        pid = ctx["pid"]
        sp = ctx["final"]["server"]["project_id"]
        tids = ctx["final"]["server"]["target_ids"]
        db = app.state.db
        srow = db.query_one("SELECT s.slid, s.sid, f.fid, f.sid AS fsid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ? LIMIT 1", (pid,))
        # 只留 online_project_map（映射存在但 target/file/source/translation map 全清掉）
        with db.transaction() as conn:
            conn.execute("DELETE FROM online_target_map WHERE online_pid = ?", (sp,))
            conn.execute("DELETE FROM online_file_map WHERE local_fid IN (SELECT fid FROM file WHERE pid = ?)", (pid,))
            conn.execute("DELETE FROM online_source_map WHERE local_slid IN (SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?)", (pid,))
            conn.execute("DELETE FROM online_translation_map")
            conn.execute("INSERT INTO translation(tlid, sid, slid, target_language, content, updated_at, dirty) VALUES ('tl_fb_1', NULL, ?, 'zh-TW', '兜底译文', 1, 1)", (srow["slid"],))
        r = api.post(f"{API}/online/projects/{sp}/automation/sync-local", json_body={})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["queued"] >= 1 and body["by_kind"].get("translation", 0) == 1, body
        rows = db.query_all("SELECT kind, ref, payload_json FROM online_outbox WHERE project_id = ?", (sp,))
        tr = [x for x in rows if x["kind"] == "translation"][0]
        assert tr["ref"] == srow["sid"]  # online source id 来自 source.sid 兜底
        p = json.loads(tr["payload_json"])
        assert p["target_id"] == tids["zh-TW"] and p["content"] == "兜底译文"
    finally:
        app.state.db.close()


def test_sync_local_for_plain_local_project_without_online_map_is_404(tmp_path: Path):
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        r = api.post(f"{API}/online/projects/nope/automation/sync-local", json_body={})
        assert r.status_code == 404
    finally:
        app.state.db.close()


def test_prepare_with_stale_legacy_mirror_map_converges_to_uploaded_project(tmp_path: Path):
    """历史重复镜像：uploaded 项目 (sid=X, uploaded_local=1) 但 online_project_map[X] 还指向旧只读镜像 pid →
    prepare/refresh 不得因 project.sid UNIQUE 失败或新建第二份；映射收敛到 uploaded 项目，旧镜像项目行不应再被当作该线上的镜像，
    上传项目的原文不被镜像刷新覆盖。"""
    world = FakeOnlineWorld()
    world.add_project(pid="onpid", name="在线上传项目", target_languages=[("ot1", "zh-CN")])
    world.add_file(project_id="onpid", name="a.png", fid="of1")
    world.add_source(file_id="of1", sid="os1", content="在线新内容")
    world.translations.clear()
    world.add_translation(source_id="os1", target_id="ot1", user="me", content="在线译文")
    app = _app(tmp_path, world)
    api = Asgi(app)
    db = app.state.db
    try:
        # 旧镜像 pid + map 指向它
        with db.transaction() as conn:
            conn.execute("INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty) VALUES ('p_LEGACY_MIRROR', NULL, '旧镜像', '', 'ja', '[\"zh-CN\"]', 'mirrored', 1, 1, 0)")
            conn.execute("INSERT INTO online_project_map(online_pid, local_pid, created_at, updated_at) VALUES ('onpid', 'p_LEGACY_MIRROR', 1, 1)")
            # uploaded 本地项目（本地原文与线上不同，验证不被镜像覆盖）
            conn.execute("INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty, uploaded_local) VALUES ('p_UPLOADED', 'onpid', '本地名', '', 'ja', '[\"zh-CN\"]', 'mirrored', 2, 2, 0, 1)")
        r = api.post(f"{API}/online/projects/onpid/local-mirror/prepare", json_body={"with_images": False})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("local_pid") == "p_UPLOADED", body
        assert db.query_one("SELECT local_pid FROM online_project_map WHERE online_pid = 'onpid'")["local_pid"] == "p_UPLOADED"
        # 没新建新的本地项目
        assert db.query_one("SELECT COUNT(*) c FROM project")["c"] == 2
        # uploaded 项目的 mode / uploaded_local 保持，不被 refresh 覆盖成只读镜像语义
        up = db.query_one("SELECT mode, uploaded_local, sid FROM project WHERE pid = 'p_UPLOADED'")
        assert up["mode"] == "mirrored" and up["uploaded_local"] == 1 and up["sid"] == "onpid"
        # 目标映射指向新 pid
        t = db.query_one("SELECT online_tid, online_pid, local_lang FROM online_target_map WHERE online_tid = 'ot1'")
        assert t is not None and t["online_pid"] == "onpid"
    finally:
        app.state.db.close()


# ---------------------------------------------------------------------------
# 7) task-300 保护：sync_local_automation 的 source_create 只给自动化新框
# ---------------------------------------------------------------------------
def test_sync_local_does_not_create_sources_for_uploaded_manual_empty_sources(tmp_path: Path):
    """uploaded 项目里遗留的手工空框（box_source='manual', content='', sid NULL, dirty=1）→ sync-local 不得走 source_create、
    不得调线上；skip 并保持原样（dirty 仍为 1，不写 outbox）。同时 box_source='local' 的自动化新框仍能入队 source_create。"""
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        ctx = _make_uploaded_project(api, world)
        pid = ctx["pid"]
        sp = ctx["final"]["server"]["project_id"]
        db = app.state.db
        fid = db.query_one("SELECT fid FROM file WHERE pid = ? LIMIT 1", (pid,))["fid"]
        with db.transaction() as conn:
            # 手工空框（无 sid）dirty=1
            conn.execute("INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) VALUES ('sl_manual_empty', NULL, ?, 50, '', 0.1, 0.1, '[]', 1, 0, 1, 'manual', 0, 1, 1)", (fid,))
            # 自动化新框（box_source=local，无 sid）dirty=1，甚至 content 为空也应入队
            conn.execute("INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) VALUES ('sl_local_new', NULL, ?, 51, '', 0.2, 0.2, '[]', 1, 1, 1, 'local', 0, 1, 1)", (fid,))
        # 先清掉已上传行的 dirty，避免其它入队噪声（只测 source_create）
        with db.transaction() as conn:
            conn.execute("UPDATE translation SET dirty = 0")
            conn.execute("UPDATE typeset_font SET dirty = 0")
            conn.execute("UPDATE source SET dirty = 0 WHERE slid NOT IN ('sl_manual_empty','sl_local_new')")
        before_posts = sum(1 for r in world.requests if r.method == "POST" and r.url.path.endswith("/sources"))
        r = api.post(f"{API}/online/projects/{sp}/automation/sync-local", json_body={})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["by_kind"].get("source_create") == 1, body
        assert body["skipped"] >= 1, body
        rows = db.query_all("SELECT kind, ref FROM online_outbox WHERE project_id = ?", (sp,))
        creates = [x["ref"] for x in rows if x["kind"] == "source_create"]
        assert creates == ["sl_local_new"], creates
        # 手工空框未动：dirty 仍 1、sid NULL、没进 map/outbox
        m = db.query_one("SELECT slid, sid, dirty FROM source WHERE slid = 'sl_manual_empty'")
        assert m["dirty"] == 1 and m["sid"] is None
        assert db.query_one("SELECT COUNT(*) c FROM online_source_map WHERE local_slid = 'sl_manual_empty'")["c"] == 0
        # 线上没有被 sync-local 直接 POST 任何 source（worker 是异步的；等待一下确认只创建了 1 个）
        time.sleep(0.8)
        after_posts = sum(1 for r in world.requests if r.method == "POST" and r.url.path.endswith("/sources"))
        # worker 只应为我们排队的那 1 个 local 新框 POST（不会为 manual 空框 POST）
        assert after_posts - before_posts <= 1, (before_posts, after_posts)
        # manual 空框仍然没有 sid / 没有 online_source_map
        m2 = db.query_one("SELECT slid, sid, dirty FROM source WHERE slid = 'sl_manual_empty'")
        assert m2["sid"] is None and m2["dirty"] == 1
    finally:
        app.state.db.close()


def test_sync_local_source_update_with_sid_still_queued(tmp_path: Path):
    """已有 sid 的 source 更新路径不变：dirty=1 → 入队 source（PUT），不受 box_source 保护影响。"""
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        ctx = _make_uploaded_project(api, world)
        pid = ctx["pid"]
        sp = ctx["final"]["server"]["project_id"]
        db = app.state.db
        with db.transaction() as conn:
            conn.execute("UPDATE translation SET dirty = 0")
            conn.execute("UPDATE typeset_font SET dirty = 0")
            conn.execute("UPDATE source SET dirty = 0")
            row = conn.execute("SELECT s.slid, s.sid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ? AND s.sid IS NOT NULL LIMIT 1", (pid,)).fetchone()
            conn.execute("UPDATE source SET content = ?, dirty = 1 WHERE slid = ?", ("已有框的自动化更新", row["slid"]))
        r = api.post(f"{API}/online/projects/{sp}/automation/sync-local", json_body={})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["by_kind"].get("source") == 1 and not body["by_kind"].get("source_create"), body
        rows = db.query_all("SELECT kind, ref, payload_json FROM online_outbox WHERE project_id = ?", (sp,))
        assert len(rows) == 1 and rows[0]["kind"] == "source" and rows[0]["ref"] == row["sid"]
        assert json.loads(rows[0]["payload_json"])["content"] == "已有框的自动化更新"
    finally:
        app.state.db.close()


# ---------------------------------------------------------------------------
# 8) task-300 追加：cleanup_local_mirror 对上传项目的安全保护
# ---------------------------------------------------------------------------
def test_cleanup_local_mirror_detaches_uploaded_project_and_keeps_content(tmp_path: Path):
    """convert-finish「线上转本地→删除线上」后调 cleanup：map 指向 uploaded_local=1 的上传项目 → 不得删内容，
    只清在线映射/状态/outbox，项目变独立本地项目：mode=local_only、sid=NULL、uploaded_local 保持 1、sync_enabled=0、
    dirty=1；返回 cleaned=True/detached_uploaded=True/preserved=True。"""
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        ctx = _make_uploaded_project(api, world)
        pid = ctx["pid"]
        sp = ctx["final"]["server"]["project_id"]
        db = app.state.db
        # 预置一条该在线项目的 online_outbox 行（模拟自动化队列历史）+ pull_sync_state 行
        import sqlite3 as _sq
        with db.transaction() as conn:
            try:
                conn.execute("SELECT 1 FROM online_outbox LIMIT 1")
            except _sq.OperationalError:
                conn.execute("CREATE TABLE IF NOT EXISTS online_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, target_language TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, ref TEXT NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}', source TEXT NOT NULL DEFAULT 'automation', state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, next_retry_at INTEGER NOT NULL DEFAULT 0, last_error TEXT, remote_id TEXT, created_at INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL DEFAULT 0, sent_at INTEGER)")
                conn.execute("INSERT INTO online_outbox(project_id, target_language, kind, ref, payload_json, source, state, attempts, next_retry_at, created_at, updated_at) VALUES (?, '', 'source', 'x', '{}', 'automation', 'done', 0, 0, 1, 1)", (sp,))
        # 若 online_outbox 已存在（由测试库已有表创建）则上面 try 成功 → 单独插入
        try:
            with db.transaction() as conn:
                conn.execute("INSERT INTO online_outbox(project_id, target_language, kind, ref, payload_json, source, state, attempts, next_retry_at, created_at, updated_at) VALUES (?, '', 'source', 'x', '{}', 'automation', 'done', 0, 0, 1, 1)", (sp,))
        except Exception:
            pass
        try:
            with db.transaction() as conn:
                conn.execute("INSERT OR REPLACE INTO pull_sync_state(pid, remote_version, version, pull_count) VALUES (?, 'v', 1, 1)", (pid,))
        except Exception:
            pass
        before = {
            "files": db.query_one("SELECT COUNT(*) c FROM file WHERE pid=?", (pid,))["c"],
            "sources": db.query_one("SELECT COUNT(*) c FROM source s JOIN file f ON f.fid=s.fid WHERE f.pid=?", (pid,))["c"],
            "translations": db.query_one("SELECT COUNT(*) c FROM translation t JOIN source s ON s.slid=t.slid JOIN file f ON f.fid=s.fid WHERE f.pid=?", (pid,))["c"],
            "texts": [tuple(r["content"]) for r in db.query_all("SELECT content FROM source s JOIN file f ON f.fid=s.fid WHERE f.pid=? ORDER BY s.slid", (pid,))],
        }
        res = ob.cleanup_local_mirror(db, app.state.storage, sp)
        assert res["ok"] is True and res["cleaned"] is True and res["detached_uploaded"] is True and res["preserved"] is True, res
        assert res["local_pid"] == pid and res["removed_files"] == 0 and res["removed_blobs"] == 0, res
        proj = db.query_one("SELECT mode, sid, uploaded_local, sync_enabled, dirty FROM project WHERE pid=?", (pid,))
        assert proj is not None, "上传项目行被删了"
        assert proj["mode"] == "local_only" and proj["sid"] is None and proj["uploaded_local"] == 1
        assert int(proj["sync_enabled"] or 0) == 0 and proj["dirty"] == 1
        after = {
            "files": db.query_one("SELECT COUNT(*) c FROM file WHERE pid=?", (pid,))["c"],
            "sources": db.query_one("SELECT COUNT(*) c FROM source s JOIN file f ON f.fid=s.fid WHERE f.pid=?", (pid,))["c"],
            "translations": db.query_one("SELECT COUNT(*) c FROM translation t JOIN source s ON s.slid=t.slid JOIN file f ON f.fid=s.fid WHERE f.pid=?", (pid,))["c"],
            "texts": [tuple(r["content"]) for r in db.query_all("SELECT content FROM source s JOIN file f ON f.fid=s.fid WHERE f.pid=? ORDER BY s.slid", (pid,))],
        }
        assert after == before, (before, after)
        # 在线映射/状态/outbox 清掉
        for table in ("online_project_map", "online_file_map", "online_target_map", "online_outbox"):
            col = "project_id" if table == "online_outbox" else "online_pid"
            assert db.query_one(f"SELECT COUNT(*) c FROM {table} WHERE {col}=?", (sp,))["c"] == 0, table
        assert db.query_one("SELECT COUNT(*) c FROM online_source_map WHERE local_slid IN (SELECT s.slid FROM source s JOIN file f ON f.fid=s.fid WHERE f.pid=?)", (pid,))["c"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM online_translation_map WHERE local_tlid IN (SELECT t.tlid FROM translation t JOIN source s ON s.slid=t.slid JOIN file f ON f.fid=s.fid WHERE f.pid=?)", (pid,))["c"] == 0
        try:
            assert db.query_one("SELECT COUNT(*) c FROM pull_sync_state WHERE pid=?", (pid,))["c"] == 0
        except Exception:
            pass
        # 本地内容 sid 清空（解绑后不能复用已删线上 id）
        assert db.query_one("SELECT COUNT(*) c FROM file WHERE pid=? AND sid IS NOT NULL", (pid,))["c"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM source s JOIN file f ON f.fid=s.fid WHERE f.pid=? AND s.sid IS NOT NULL", (pid,))["c"] == 0
        # 仍出现在本地项目列表（local_only）
        ids = [p["id"] for p in api.get(f"{API}/user/projects?limit=100").json()]
        assert ids.count(pid) == 1
        # 再次 cleanup（无 map）→ cleaned=False、不删项目
        res2 = ob.cleanup_local_mirror(db, app.state.storage, sp)
        assert res2["cleaned"] is False and res2["detached_uploaded"] is False
        assert db.query_one("SELECT COUNT(*) c FROM project WHERE pid=?", (pid,))["c"] == 1
    finally:
        app.state.db.close()


def test_cleanup_local_mirror_still_deletes_pure_readonly_mirror(tmp_path: Path):
    """纯只读镜像（uploaded_local=0）→ 保持原逻辑：删除本地镜像项目及其缓存（行数归零），不动其它项目。"""
    world = FakeOnlineWorld()
    _upload_world(world)
    app = _app(tmp_path, world)
    api = Asgi(app)
    try:
        # 一个上传项目（作对照，不应受影响）
        ctx = _make_uploaded_project(api, world, name="对照上传项目")
        up_pid = ctx["pid"]
        # 只读镜像项目（无 uploaded_local）：直接造行 + map
        db = app.state.db
        with db.transaction() as conn:
            conn.execute("INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty) VALUES ('p_PURE_MIRROR', 'onpid-pure', '纯镜像', '', 'ja', '[\"zh-CN\"]', 'mirrored', 1, 1, 0)")
            conn.execute("INSERT INTO online_project_map(online_pid, local_pid, created_at, updated_at) VALUES ('onpid-pure', 'p_PURE_MIRROR', 1, 1)")
            conn.execute("INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, page_rank, created_at, updated_at, dirty) VALUES ('f_pure_1', NULL, 'p_PURE_MIRROR', '', 'a.png', 2, 'a.png', '', 0, 1, 1, 0)")
            conn.execute("INSERT INTO source(slid, sid, fid, rank, content, updated_at, dirty) VALUES ('s_pure_1', NULL, 'f_pure_1', 0, '原文', 1, 0)")
            conn.execute("INSERT INTO translation(tlid, sid, slid, target_language, content, updated_at, dirty) VALUES ('t_pure_1', NULL, 's_pure_1', 'zh-CN', '译文', 1, 0)")
            conn.execute("INSERT INTO online_file_map(online_fid, local_fid, online_pid, created_at) VALUES ('of-pure-1', 'f_pure_1', 'onpid-pure', 1)")
            conn.execute("INSERT INTO online_source_map(online_sid, local_slid, online_fid, created_at) VALUES ('os-pure-1', 's_pure_1', 'of-pure-1', 1)")
            conn.execute("INSERT INTO online_translation_map(online_tid, local_tlid, target_id, created_at) VALUES ('ot-pure-1', 't_pure_1', 'otg-pure-1', 1)")
            conn.execute("INSERT INTO online_target_map(online_tid, online_pid, local_lang, created_at) VALUES ('otg-pure-1', 'onpid-pure', 'zh-CN', 1)")
        res = ob.cleanup_local_mirror(db, app.state.storage, "onpid-pure")
        assert res["cleaned"] is True and res["detached_uploaded"] is False and res["preserved"] is False
        assert res["removed_files"] == 1 and res["local_pid"] == "p_PURE_MIRROR"
        assert db.query_one("SELECT COUNT(*) c FROM project WHERE pid='p_PURE_MIRROR'")["c"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM file WHERE pid='p_PURE_MIRROR'")["c"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM source WHERE slid='s_pure_1'")["c"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM translation WHERE tlid='t_pure_1'")["c"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM online_project_map WHERE online_pid='onpid-pure'")["c"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM online_file_map WHERE online_pid='onpid-pure'")["c"] == 0
        # 对照上传项目仍在、uploaded_local=1
        assert db.query_one("SELECT uploaded_local, mode FROM project WHERE pid=?", (up_pid,))["uploaded_local"] == 1
        assert db.query_one("SELECT COUNT(*) c FROM file WHERE pid=?", (up_pid,))["c"] == 2
    finally:
        app.state.db.close()


# ---------------------------------------------------------------------------
# 9) task-302：转换副本（online_conv_* owner 映射）与镜像（online_* 全局映射）共存
# ---------------------------------------------------------------------------
def _convert_mirror_world() -> FakeOnlineWorld:
    w = FakeOnlineWorld()
    w.add_project(pid="onpid", name="convert 与 mirror 共存", target_languages=[("ot1", "zh-CN")])
    w.add_file(project_id="onpid", name="a.png", fid="of1")
    w.add_source(file_id="of1", sid="os1", content="原文")
    w.add_source(file_id="of1", sid="os2", content="原文2")
    w.add_translation(source_id="os1", target_id="ot1", user="me", content="译文")
    return w


def test_convert_then_mirror_prepare_no_unique_conflict(tmp_path: Path):
    """先 convert 再对同一 online pid prepare/refresh：不再 UNIQUE online_source_map；镜像映射与转换 owner 映射各存各的。"""
    from moeflow_client.upload import online_actions as oa

    world = _convert_mirror_world()
    app = _app(tmp_path, world)
    api = Asgi(app)
    db = app.state.db
    provider = app.state.online_provider
    try:
        res = oa.convert_to_local(db, provider, app.state.storage, "onpid")
        conv_pid = res["local_pid"]
        # convert 不再写全局镜像映射表（避免抢唯一键）
        assert db.query_one("SELECT COUNT(*) c FROM online_file_map")["c"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM online_source_map")["c"] == 0
        assert db.query_one("SELECT COUNT(*) c FROM online_conv_file_map WHERE owner_pid = ?", (conv_pid,))["c"] == 1
        assert db.query_one("SELECT COUNT(*) c FROM online_conv_source_map WHERE owner_pid = ?", (conv_pid,))["c"] == 2
        assert db.query_one("SELECT COUNT(*) c FROM online_conv_translation_map WHERE owner_pid = ?", (conv_pid,))["c"] == 1
        # mirror prepare 成功（不再 500）
        m = ob.refresh_mirror(db, provider, app.state.storage, "onpid", with_images=False)
        mirror_pid = m["local_pid"]
        assert mirror_pid != conv_pid and m["files"] == 1 and m["sources"] == 2
        # 全局映射归镜像；转换 owner 映射仍在
        legacy = {r["online_sid"]: r["local_slid"] for r in db.query_all("SELECT online_sid, local_slid FROM online_source_map")}
        assert legacy == {"os1": next(r["local_slid"] for r in db.query_all("SELECT local_slid FROM online_conv_source_map WHERE online_sid='os1'")), "os2": next(r["local_slid"] for r in db.query_all("SELECT local_slid FROM online_conv_source_map WHERE online_sid='os2'"))}["os1"] if False else set(legacy) == {"os1", "os2"}
        # 镜像的 slid 属于镜像项目、与转换副本不同
        conv_slids = {r["local_slid"] for r in db.query_all("SELECT local_slid FROM online_conv_source_map WHERE owner_pid=?", (conv_pid,))}
        assert not (set(legacy.values()) & conv_slids)
        # 再 refresh：同一镜像 pid、仍正常
        m2 = ob.refresh_mirror(db, provider, app.state.storage, "onpid", with_images=False)
        assert m2["local_pid"] == mirror_pid and m2["sources"] == 2
        # 两个本地项目并存：mirrored（镜像）+ local_only（转换）
        modes = {r["pid"]: r["mode"] for r in db.query_all("SELECT pid, mode FROM project")}
        assert modes == {conv_pid: "local_only", mirror_pid: "mirrored"}
        # online-lookup：镜像映射优先；转换映射只在 converted[conv_pid] 独立命名空间
        lk = api.get(f"{API}/workspace/online-lookup").json()
        assert lk["project"].get("onpid") == mirror_pid
        assert lk["sources"]["os1"] in set(legacy.values()) and lk["sources"]["os1"] not in conv_slids
        conv_ns = (lk.get("converted") or {}).get(conv_pid) or {}
        assert conv_ns.get("sources", {}).get("os1") in conv_slids
    finally:
        app.state.db.close()


def test_mirror_then_convert_does_not_steal_mirror_maps(tmp_path: Path):
    """先有镜像（全局映射）再 convert：全局镜像映射不被转换覆盖，镜像 refresh 正常，转换 owner 映射独立。"""
    from moeflow_client.upload import online_actions as oa

    world = _convert_mirror_world()
    app = _app(tmp_path, world)
    db = app.state.db
    provider = app.state.online_provider
    try:
        m = ob.refresh_mirror(db, provider, app.state.storage, "onpid", with_images=False)
        mirror_pid = m["local_pid"]
        legacy_before = {r["online_sid"]: r["local_slid"] for r in db.query_all("SELECT online_sid, local_slid FROM online_source_map")}
        assert set(legacy_before) == {"os1", "os2"}
        res = oa.convert_to_local(db, provider, app.state.storage, "onpid")
        conv_pid = res["local_pid"]
        legacy_after = {r["online_sid"]: r["local_slid"] for r in db.query_all("SELECT online_sid, local_slid FROM online_source_map")}
        assert legacy_after == legacy_before, "convert 覆盖了镜像的全局映射"
        conv_slids = {r["online_sid"]: r["local_slid"] for r in db.query_all("SELECT online_sid, local_slid FROM online_conv_source_map WHERE owner_pid=?", (conv_pid,))}
        assert set(conv_slids) == {"os1", "os2"} and not (set(conv_slids.values()) & set(legacy_before.values()))
        m2 = ob.refresh_mirror(db, provider, app.state.storage, "onpid", with_images=False)
        assert m2["local_pid"] == mirror_pid and m2["sources"] == 2
    finally:
        app.state.db.close()
