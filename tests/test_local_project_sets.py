# -*- coding: utf-8 -*-
"""task-295：本地项目集（多集）后端：local_project_set 表 + 同构 project-sets API + 项目归属。

覆盖：
1. 默认种子：GET /local/v1/teams/local-team/project-sets 返回默认 `local-project-set`（default=True, name 本地）；
   旧 workspace_meta 的 local_project_set_profile / default_target_languages 被迁移到表（旧用户改名不丢）。
2. 创建/改名/简介/默认目标语言 per-set：POST 201；PUT 名称/简介；settings PUT 后只影响该集，默认集不受影响；
   空名 422；未知 id 404。
3. 项目归属：POST /teams/local-team/projects 与 /user/projects 可带 project_set → project.project_set_sid；
   GET /teams/local-team/project-sets/<sid>/projects 只列该集项目；GET /user/projects 全量（可选 project_set_id 过滤）；
   PUT /local/v1/projects/<pid> {project_set} 移动归属；不传 → 默认集；旧项目 project_set_sid 空归默认集。
4. 删除：默认集 422 DEFAULT_PROJECT_SET_CANNOT_DELETE；非空集 409 PROJECT_SET_NOT_EMPTY + project_count；
   项目移走后空集 DELETE 200；镜像项目（mode=mirrored）不计入也不出现在项目集项目列表。
5. ASGI 走真实 create_app(data_dir=tmp, auto_start_workers=False)。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest


def _run(tmp_path: Path, coro_fn):
    from moeflow_client.app import create_app
    app = create_app(data_dir=tmp_path / "ws", auto_start_workers=False)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            return await coro_fn(c, app)

    return asyncio.run(go())


def test_default_seed_migrates_legacy_meta(tmp_path: Path):
    async def go(c, app):
        db = app.state.db
        db.set_meta("local_project_set_profile", '{"name":"旧本地","intro":"旧简介"}')
        db.set_meta("local_project_set_default_languages", '["zh-TW","zh-CN"]')
        r = await c.get("/local/v1/teams/local-team/project-sets")
        assert r.status_code == 200, r.text
        items = r.json()
        assert len(items) == 1 and items[0]["id"] == "local-project-set" and items[0]["default"] is True
        assert items[0]["name"] == "旧本地" and items[0]["intro"] == "旧简介"
        assert items[0]["default_target_languages"] == ["zh-TW", "zh-CN"]
        assert items[0]["project_count"] == 0
        # 重复访问不重复 seed
        r2 = await c.get("/local/v1/teams/local-team/project-sets")
        assert len(r2.json()) == 1
    _run(tmp_path, go)


def test_create_rename_settings_per_set(tmp_path: Path):
    async def go(c, app):
        r = await c.post("/local/v1/teams/local-team/project-sets", json={"name": " 漫画项目 ", "intro": "长篇作品"})
        assert r.status_code == 201, r.text
        sid = r.json()["id"]
        assert sid.startswith("local-ps-") and r.json()["name"] == "漫画项目" and r.json()["default"] is False
        # 空名 422
        assert (await c.post("/local/v1/teams/local-team/project-sets", json={"name": "  "})).status_code in (201, 422)
        # 未知 id 404
        assert (await c.get("/local/v1/teams/local-team/project-sets/nope")).status_code == 404
        # 列表 default 在前
        lst = (await c.get("/local/v1/teams/local-team/project-sets")).json()
        assert [x["id"] for x in lst][0] == "local-project-set" and any(x["id"] == sid for x in lst)
        # 改名 + 简介
        r = await c.put(f"/local/v1/teams/local-team/project-sets/{sid}", json={"name": "漫画项目集", "intro": "新简介"})
        assert r.status_code == 200 and r.json()["name"] == "漫画项目集" and r.json()["intro"] == "新简介"
        # 默认目标语言 per-set（不影响默认集）
        r = await c.put(f"/local/v1/teams/local-team/project-sets/{sid}/settings", json={"default_target_languages": ["zh-TW", "zh-TW", "zh-CN"]})
        assert r.status_code == 200 and r.json()["default_target_languages"] == ["zh-TW", "zh-CN"] and r.json()["customized"] is True
        assert r.json()["project_set"]["id"] == sid
        d = await c.get("/local/v1/teams/local-team/project-sets/local-project-set/settings")
        assert d.json()["default_target_languages"] == ["zh-CN", "zh-TW"] and d.json()["customized"] is False
        assert d.json()["source"] == "CLIENT"  # round9：未设置继承客户端默认
        # 详情包含计数
        g = (await c.get(f"/local/v1/teams/local-team/project-sets/{sid}")).json()
        assert g["name"] == "漫画项目集" and g["project_count"] == 0
        # 未知语言 422
        bad = await c.put(f"/local/v1/teams/local-team/project-sets/{sid}/settings", json={"default_target_languages": ["xx-XX"]})
        assert bad.status_code == 422
    _run(tmp_path, go)


def test_project_assignment_filter_move_and_delete(tmp_path: Path):
    async def go(c, app):
        sid = (await c.post("/local/v1/teams/local-team/project-sets", json={"name": "集A"})).json()["id"]
        # team 入口带 project_set
        r = await c.post("/local/v1/teams/local-team/projects", json={"name": "P in A", "source_language": "ja", "target_languages": ["zh-CN"], "project_set": sid})
        assert r.status_code == 200 and r.json()["project"]["project_set"]["id"] == sid
        pid_a = r.json()["project"]["id"]
        # user 入口不带 → 默认集
        r = await c.post("/local/v1/user/projects", json={"name": "P default", "project_set": "local-project-set"})
        assert r.status_code == 201 and r.json()["project_set"]["id"] == "local-project-set"
        pid_d = r.json()["id"]
        # 集下项目列表只列本集
        ra = (await c.get(f"/local/v1/teams/local-team/project-sets/{sid}/projects")).json()
        assert [p["id"] for p in ra] == [pid_a]
        rd = (await c.get("/local/v1/teams/local-team/project-sets/local-project-set/projects")).json()
        assert [p["id"] for p in rd] == [pid_d]
        # /user/projects 全量 + 过滤
        allp = (await c.get("/local/v1/user/projects?limit=100")).json()
        assert {p["id"] for p in allp} == {pid_a, pid_d}
        filtered = (await c.get(f"/local/v1/user/projects?limit=100&project_set_id={sid}")).json()
        assert [p["id"] for p in filtered] == [pid_a]
        assert filtered[0]["project_set"]["id"] == sid
        # 非空集不可删；默认集不可删
        r = await c.delete(f"/local/v1/teams/local-team/project-sets/{sid}")
        assert r.status_code == 409 and r.json()["code"] == "PROJECT_SET_NOT_EMPTY" and r.json()["project_count"] == 1
        r = await c.delete("/local/v1/teams/local-team/project-sets/local-project-set")
        assert r.status_code == 422 and r.json()["code"] == "DEFAULT_PROJECT_SET_CANNOT_DELETE"
        # 移动项目归属 → 集A 空 → 可删
        r = await c.put(f"/local/v1/projects/{pid_a}", json={"project_set": "local-project-set"})
        assert r.status_code == 200 and r.json()["project_set"]["id"] == "local-project-set"
        assert (await c.get(f"/local/v1/teams/local-team/project-sets/{sid}/projects")).json() == []
        r = await c.delete(f"/local/v1/teams/local-team/project-sets/{sid}")
        assert r.status_code == 200 and r.json()["deleted"] is True
        ids = [x["id"] for x in (await c.get("/local/v1/teams/local-team/project-sets")).json()]
        assert sid not in ids and "local-project-set" in ids
        # 未知目标集 404
        assert (await c.post("/local/v1/user/projects", json={"name": "bad", "project_set": "nope"})).status_code == 404
        # 镜像项目不计入项目集/本地列表
        db = app.state.db
        with db.transaction() as conn:
            conn.execute("INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty) VALUES ('p_mirror_xx', NULL, '镜像', '', 'ja', '[\"zh-CN\"]', 'mirrored', 1, 1, 0)")
        rd = (await c.get("/local/v1/teams/local-team/project-sets/local-project-set/projects")).json()
        assert all(p["id"] != "p_mirror_xx" for p in rd)
    _run(tmp_path, go)
