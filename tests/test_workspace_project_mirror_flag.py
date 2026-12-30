"""「上传与同步」本地只读镜像缓存清理：项目列表需暴露 uploaded_local 供前端区分。

前端只对“在线项目本地只读镜像”（mode=mirrored + sid + uploaded_local=0 + 无上传会话）
显示“清理本地缓存”；本地上传项目 uploaded_local=1 不能被当作缓存清理。
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from moeflow_client.app import create_app
from moeflow_client.upload.project_map import ensure_uploaded_local_column

API = "/local/v1"


class Api:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        async def run() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await client.request(method, API + path, **kwargs)

        return asyncio.run(run())

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)


@pytest.fixture
def app(tmp_path):
    application = create_app(data_dir=tmp_path / "MoeFlow")
    yield application
    application.state.db.close()


@pytest.fixture
def api(app) -> Api:
    return Api(app)


def test_workspace_projects_exposes_uploaded_local_for_cache_cleanup(api: Api, app) -> None:
    res = api.post(
        "/workspace/projects",
        json={"name": "镜像缓存标记测试", "source_language": "ja", "target_languages": ["zh-CN"]},
    )
    assert res.status_code == 201, res.text
    created = res.json()
    assert created["uploaded_local"] == 0
    pid = created["pid"]

    ensure_uploaded_local_column(app.state.db)
    with app.state.db.transaction() as conn:
        conn.execute(
            "UPDATE project SET mode = 'mirrored', sid = ?, uploaded_local = 0 WHERE pid = ?",
            ("online-project-1", pid),
        )

    listed = next(
        item for item in api.get("/workspace/projects").json()["items"] if item["pid"] == pid
    )
    assert listed["mode"] == "mirrored"
    assert listed["sid"] == "online-project-1"
    assert listed["uploaded_local"] == 0

    with app.state.db.transaction() as conn:
        conn.execute("UPDATE project SET uploaded_local = 1 WHERE pid = ?", (pid,))
    listed = next(
        item for item in api.get("/workspace/projects").json()["items"] if item["pid"] == pid
    )
    assert listed["uploaded_local"] == 1
