"""客户端「本地项目集」接口测试（task-166）。

用户 19:14：「然后给侧边栏加回项目集层级。相关设置先参考网页版 我来进行增减。」

覆盖 `api/v1compat.py` 的本地项目集端点 + `v1views.local_project_set(db)` 的 workspace_meta 覆盖：

* `GET    /v1/teams/local-team/project-sets`                     —— 1 条「本地」（X-Pagination-Count、word、分页、未知 team 404）
* `GET    /v1/teams/local-team/project-sets/local-project-set`  —— 详情 / 未知 psid 404
* `GET    /v1/teams/local-team/project-sets/local-project-set/projects` —— 本地项目列表（分页头、word、status=1 空、project_set 关联）
* `PUT    /v1/teams/local-team/project-sets/local-project-set`  —— 基础设置 name/intro（workspace_meta 持久化、部分更新、空名/无字段 422）
* `GET/PUT /v1/teams/local-team/project-sets/local-project-set/settings` —— 默认目标语言
  （形状同 web `lang_defaults`；默认继承客户端默认 `["zh-CN", "zh-TW"]`（含繁中）、`source="CLIENT"`；
  PUT 去重保序、未知语言 422、[] 清除回落客户端默认）
* 设置跨重启保留（关库重开仍生效）；`GET /projects/<pid>` 的 `project_set` 反映新名称/默认语言。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import create_app

V1 = "/local/v1"
TEAM = "local-team"
PS = "local-project-set"


class Api:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, **kwargs)

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", V1 + path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", V1 + path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", V1 + path, **kwargs)


@pytest.fixture
def app(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "ws")
    yield app
    app.state.db.close()


@pytest.fixture
def api(app) -> Api:
    return Api(app)


def new_project(api: Api, name: str = "项目集测试项目") -> dict:
    res = api.post(
        "/user/projects",
        json={
            "name": name,
            "source_language": "ja",
            "target_languages": ["zh-CN"],
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


# ---------------------------------------------------------------------------
# 列表 / 详情
# ---------------------------------------------------------------------------


def test_list_local_project_sets(api: Api):
    res = api.get(f"/teams/{TEAM}/project-sets")
    assert res.status_code == 200, res.text
    assert res.headers["x-pagination-count"] == "1"
    items = res.json()
    assert len(items) == 1
    ps = items[0]
    assert ps["id"] == PS
    assert ps["name"] == "本地"
    assert ps["default"] is True
    assert ps["default_target_languages"] == []
    assert "create_time" in ps and "edit_time" in ps

    # word 过滤 / 无命中
    assert len(api.get(f"/teams/{TEAM}/project-sets", params={"word": "本地"}).json()) == 1
    none = api.get(f"/teams/{TEAM}/project-sets", params={"word": "不存在"})
    assert none.json() == [] and none.headers["x-pagination-count"] == "0"

    # 分页：第 2 页（limit 1）为空，但 total 仍 = 1
    page2 = api.get(f"/teams/{TEAM}/project-sets", params={"page": 2, "limit": 1})
    assert page2.json() == [] and page2.headers["x-pagination-count"] == "1"

    # 未知团队 → 404 ApiError 信封
    bad = api.get("/teams/other-team/project-sets")
    assert bad.status_code == 404
    assert bad.json()["code"] == "TEAM_NOT_FOUND"


def test_get_local_project_set_detail(api: Api):
    res = api.get(f"/teams/{TEAM}/project-sets/{PS}")
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["id"] == PS and data["name"] == "本地" and data["default"] is True

    assert api.get(f"/teams/{TEAM}/project-sets/not-exist").status_code == 404
    assert api.get(f"/teams/other-team/project-sets/{PS}").status_code == 404


# ---------------------------------------------------------------------------
# 项目集下的本地项目
# ---------------------------------------------------------------------------


def test_project_set_projects_lists_local_projects(api: Api):
    p1 = new_project(api, "本地 A")
    p2 = new_project(api, "本地 B")

    res = api.get(f"/teams/{TEAM}/project-sets/{PS}/projects")
    assert res.status_code == 200, res.text
    assert res.headers["x-pagination-count"] == "2"
    items = res.json()
    assert {p["id"] for p in items} == {p1["id"], p2["id"]}
    # 与线上同构：project_set 指向本地项目集；team 为本地工作区
    assert all(p["project_set"]["id"] == PS for p in items)
    assert all(p["project_set"]["name"] == "本地" for p in items)
    assert all(p["team"]["id"] == TEAM for p in items)

    # 分页（按 updated_at 倒序：后建的在前）
    page = api.get(f"/teams/{TEAM}/project-sets/{PS}/projects", params={"page": 1, "limit": 1})
    assert len(page.json()) == 1 and page.headers["x-pagination-count"] == "2"
    assert page.json()[0]["id"] == p2["id"]

    # word 过滤
    w = api.get(f"/teams/{TEAM}/project-sets/{PS}/projects", params={"word": "本地 A"})
    assert [p["id"] for p in w.json()] == [p1["id"]]
    assert w.headers["x-pagination-count"] == "1"

    # status=1（已完结）：本地没有完结流程 → 如实返回空
    done = api.get(f"/teams/{TEAM}/project-sets/{PS}/projects", params={"status": 1})
    assert done.json() == [] and done.headers["x-pagination-count"] == "0"

    # 未知项目集 / 团队 → 404
    assert api.get(f"/teams/{TEAM}/project-sets/nope/projects").status_code == 404
    assert api.get(f"/teams/other-team/project-sets/{PS}/projects").status_code == 404


# ---------------------------------------------------------------------------
# 基础设置（name / intro → workspace_meta）
# ---------------------------------------------------------------------------


def test_update_project_set_profile_and_reflection(api: Api):
    res = api.put(
        f"/teams/{TEAM}/project-sets/{PS}",
        json={"name": "本地翻译组", "intro": "我的本地项目集"},
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["name"] == "本地翻译组"
    assert data["intro"] == "我的本地项目集"
    assert data["message"] == "修改成功"

    # 列表 / 详情都反映新值
    assert api.get(f"/teams/{TEAM}/project-sets").json()[0]["name"] == "本地翻译组"
    assert api.get(f"/teams/{TEAM}/project-sets/{PS}").json()["intro"] == "我的本地项目集"

    # project_api 的 project_set 也反映新名称（project_api 传 db 给 local_project_set）
    proj = new_project(api, "名字要跟项目集")
    detail = api.get(f"/projects/{proj['id']}").json()
    assert detail["project_set"]["name"] == "本地翻译组"
    assert detail["project_set"]["intro"] == "我的本地项目集"

    # 只改简介 → 名称保留
    res2 = api.put(f"/teams/{TEAM}/project-sets/{PS}", json={"intro": "新简介"})
    assert res2.status_code == 200
    assert res2.json()["name"] == "本地翻译组"
    assert res2.json()["intro"] == "新简介"

    # 只改名称 → 简介保留
    res3 = api.put(f"/teams/{TEAM}/project-sets/{PS}", json={"name": "本地 2"})
    assert res3.json()["name"] == "本地 2"
    assert res3.json()["intro"] == "新简介"

    # 空名 → 422 NAME_EMPTY；没有字段 → 422 NO_VALID_FIELDS
    empty = api.put(f"/teams/{TEAM}/project-sets/{PS}", json={"name": "   "})
    assert empty.status_code == 422 and empty.json()["code"] == "NAME_EMPTY"
    none = api.put(f"/teams/{TEAM}/project-sets/{PS}", json={})
    assert none.status_code == 422 and none.json()["code"] == "NO_VALID_FIELDS"

    # 未知项目集 / 团队 → 404
    assert api.put(f"/teams/{TEAM}/project-sets/nope", json={"name": "x"}).status_code == 404
    assert api.put(f"/teams/other-team/project-sets/{PS}", json={"name": "x"}).status_code == 404


# ---------------------------------------------------------------------------
# 默认目标语言（形状同 web lang_defaults）
# ---------------------------------------------------------------------------


def test_project_set_default_languages(api: Api):
    # 默认：本层未设置 → 继承客户端默认 ["zh-CN", "zh-TW"]（round9：含繁中；客户端无站点默认）
    res = api.get(f"/teams/{TEAM}/project-sets/{PS}/settings")
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["team"] == {"id": TEAM, "name": "本地工作区"}
    assert d["project_set"] == {"id": PS, "name": "本地", "default": True}
    assert d["default_target_languages"] == ["zh-CN", "zh-TW"]
    assert d["source"] == "CLIENT"
    assert d["customized"] is False
    assert d["project_set_languages"] == []
    assert d["team_languages"] == []
    # 新增 client_languages；site_languages 保持返回同值兼容旧前端
    assert d["client_languages"] == ["zh-CN", "zh-TW"]
    assert d["site_languages"] == ["zh-CN", "zh-TW"]

    # 设置：去重 + 保序
    put = api.put(
        f"/teams/{TEAM}/project-sets/{PS}/settings",
        json={"default_target_languages": ["zh-TW", "en", "zh-TW"]},
    )
    assert put.status_code == 200, put.text
    saved = put.json()
    assert saved["default_target_languages"] == ["zh-TW", "en"]
    assert saved["project_set_languages"] == ["zh-TW", "en"]
    assert saved["source"] == "PROJECT_SET"
    assert saved["customized"] is True
    assert saved["message"] == "修改成功"

    # 设置反映到 项目集详情 / project.project_set
    assert api.get(f"/teams/{TEAM}/project-sets/{PS}").json()["default_target_languages"] == ["zh-TW", "en"]
    proj = new_project(api, "默认语言")
    assert api.get(f"/projects/{proj['id']}").json()["project_set"]["default_target_languages"] == ["zh-TW", "en"]

    # 未知语言 → 422 LANGUAGE_INVALID，且不写入
    bad = api.put(f"/teams/{TEAM}/project-sets/{PS}/settings", json={"default_target_languages": ["xx-YY"]})
    assert bad.status_code == 422 and bad.json()["code"] == "LANGUAGE_INVALID"
    assert api.get(f"/teams/{TEAM}/project-sets/{PS}/settings").json()["default_target_languages"] == ["zh-TW", "en"]

    # 清除本层设置（[]）→ 回落客户端默认
    cleared = api.put(f"/teams/{TEAM}/project-sets/{PS}/settings", json={"default_target_languages": []})
    assert cleared.status_code == 200
    cd = cleared.json()
    assert cd["default_target_languages"] == ["zh-CN", "zh-TW"]
    assert cd["source"] == "CLIENT"
    assert cd["customized"] is False
    assert cd["project_set_languages"] == []

    # 未知项目集 → 404
    assert api.get(f"/teams/{TEAM}/project-sets/nope/settings").status_code == 404
    assert api.put(f"/teams/{TEAM}/project-sets/nope/settings", json={"default_target_languages": []}).status_code == 404


# ---------------------------------------------------------------------------
# 持久化：设置跨重启保留
# ---------------------------------------------------------------------------


def test_project_set_settings_persist_across_reopen(tmp_path: Path):
    ws = tmp_path / "persist-ws"
    app1 = create_app(data_dir=ws)
    api1 = Api(app1)
    try:
        assert api1.put(
            f"/teams/{TEAM}/project-sets/{PS}",
            json={"name": "持久项目集", "intro": "重启后还在"},
        ).status_code == 200
        assert api1.put(
            f"/teams/{TEAM}/project-sets/{PS}/settings",
            json={"default_target_languages": ["zh-TW"]},
        ).status_code == 200
    finally:
        app1.state.db.close()

    app2 = create_app(data_dir=ws)
    api2 = Api(app2)
    try:
        detail = api2.get(f"/teams/{TEAM}/project-sets/{PS}").json()
        assert detail["name"] == "持久项目集"
        assert detail["intro"] == "重启后还在"
        assert detail["default_target_languages"] == ["zh-TW"]
        settings = api2.get(f"/teams/{TEAM}/project-sets/{PS}/settings").json()
        assert settings["default_target_languages"] == ["zh-TW"]
        assert settings["source"] == "PROJECT_SET"
        # 新建项目后 project_set 也是覆盖后的值
        proj = new_project(api2, "重启后新项目")
        assert api2.get(f"/projects/{proj['id']}").json()["project_set"]["name"] == "持久项目集"
    finally:
        app2.state.db.close()
