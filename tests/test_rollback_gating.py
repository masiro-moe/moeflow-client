"""R32 回滚准入集成测试（本地 FastAPI + 假服务端，全离线）。

覆盖规则矩阵：
- 刚上传成功（无本地改动 / 无线上改动）→ 按钮可用、回滚成功；
- 超过 10 分钟新鲜窗口 → 不可用 + 409 `ROLLBACK_WINDOW_EXPIRED`；
- 上传后本地编辑 / 待同步 / 上传后新建 outbox → 不可用 + 409 `ROLLBACK_LOCAL_CHANGED`；
- 线上协作 / 服务端准入拒绝、dry-run blockers、already → 隐藏按钮；
- 服务端 409/403/400 → 本地同状态 + 业务码 + blockers/hint（P2 错误透传，不再 500）；
- 重启回填把 project.updated_at 推晚不会误伤刚上传的回滚；
- draft/failed/rolled_back 不可回滚（仅 succeeded）。
"""

from __future__ import annotations

import asyncio
import io
import json
import time
from pathlib import Path

import httpx
import pytest
from fake_server import STATE_OPEN, STATE_SEALED, FakeMoeFlowServer
from PIL import Image

from moeflow_client.app import create_app

API = "/local/v1"
TERMINAL = {"succeeded", "failed", "rolled_back"}


class RollbackFake(FakeMoeFlowServer):
    """回滚测试用的假服务端包装（不改 `tests/fake_server.py`：该文件由上传速度代理独占）。

    在基类基础上注入：会话 `rollback.allowed/reasons/expires_in`、dry-run 409 blockers、
    dry-run 200 already —— 形状照抄生产 `_rollback_state` / `ImportRollbackBlockedError`。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.rollback_denied: list[str] = []
        self.rollback_blockers: list[dict] = []
        self.rollback_already = False
        self.rollback_window_hours = 24
        self.rollback_expires_in = 24 * 3600

    def _session_view(self, session):
        view = super()._session_view(session)
        reasons = list(self.rollback_denied)
        if session["state"] not in (STATE_OPEN, STATE_SEALED):
            reasons.append(f"STATE_{session['state']}")
        allowed = not reasons
        view["rollback"] = {
            "allowed": allowed,
            "reasons": reasons,
            "window_hours": self.rollback_window_hours,
            "expires_in": self.rollback_expires_in if allowed else 0,
        }
        return view

    def _rollback(self, request, project_id):
        body = json.loads(request.content or b"{}")
        is_probe = bool(body.get("dry_run", True))
        if is_probe and self.rollback_blockers:
            return httpx.Response(
                409,
                json={
                    "error": "ImportRollbackBlockedError",
                    "code": 10305,
                    "message": "该项目不能撤销导入",
                    "blockers": list(self.rollback_blockers),
                    "hint": "如需移除，请先把项目完结（导出 + 完结流程），或联系站点管理员",
                },
            )
        if is_probe and self.rollback_already:
            return httpx.Response(
                200,
                json={
                    "dry_run": True,
                    "already": True,
                    "blockers": [],
                    "would_delete": {},
                    "project_id": project_id,
                },
            )
        return super()._rollback(request, project_id)


class Asgi:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)

        async def _run():
            async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(_run())

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", path, **kwargs)


@pytest.fixture
def fake() -> RollbackFake:
    return RollbackFake(token="test-token")


@pytest.fixture
def app(tmp_path: Path, fake: FakeMoeFlowServer):
    application = create_app(
        data_dir=tmp_path / "MoeFlow",
        server_url="http://127.0.0.1:5000",
        server_token="test-token",
        proxy_transport=fake.transport,
        upload_transport=fake.transport,
    )
    yield application
    asyncio.run(application.state.proxy_client.aclose())
    application.state.db.close()


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


def make_png(seed: int = 0, size: int = 24) -> bytes:
    buf = io.BytesIO()
    pixels = bytes(
        ((seed * 37 + x * 11 + y * 7) % 256) for y in range(size) for x in range(size) for _ in range(3)
    )
    Image.frombytes("RGB", (size, size), pixels).save(buf, format="PNG")
    return buf.getvalue()


def make_project(api: Asgi, *, name: str = "R32 回滚准入") -> str:
    res = api.post(
        f"{API}/workspace/projects",
        json={"name": name, "source_language": "ja", "target_languages": ["zh-CN"]},
    )
    assert res.status_code == 201, res.text
    return res.json()["pid"]


def import_pages(api: Asgi, pid: str, names: list[str]) -> list[dict]:
    files = [("files", (name, make_png(index + 1), "image/png")) for index, name in enumerate(names)]
    res = api.post(f"{API}/workspace/projects/{pid}/files", files=files)
    assert res.status_code == 200, res.text
    return res.json()["added"]


BOX_1 = {
    "vertices": [0.10, 0.10, 0.50, 0.10, 0.50, 0.30, 0.10, 0.30],
    "content": "俺は奴ら",
}
BOX_2 = {
    "vertices": [0.20, 0.60, 0.80, 0.60, 0.80, 0.90, 0.20, 0.90],
    "content": "邪魔だ",
}


def save_boxes(api: Asgi, fid: str, boxes: list[dict]) -> list[dict]:
    res = api.put(f"{API}/workspace/files/{fid}/boxes", json={"boxes": boxes})
    assert res.status_code == 200, res.text
    return res.json()["boxes"]


def new_session(api: Asgi, pid: str) -> dict:
    res = api.post(f"{API}/upload/sessions", json={"project_id": pid, "dest": {}})
    assert res.status_code == 201, res.text
    return res.json()["journal"]


def start(api: Asgi, upid: str) -> None:
    res = api.post(f"{API}/upload/sessions/{upid}:start")
    assert res.status_code == 200, res.text


def wait_terminal(api: Asgi, upid: str, timeout_s: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        body = api.get(f"{API}/upload/sessions/{upid}").json()
        if body["journal"]["state"] in TERMINAL and not body["running"]:
            return body["journal"]
        time.sleep(0.02)
    raise AssertionError("upload timeout")


def upload_ok(api: Asgi, pid: str) -> tuple[str, dict]:
    journal = new_session(api, pid)
    upid = journal["upid"]
    start(api, upid)
    final = wait_terminal(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")
    return upid, final


def availability(api: Asgi, upid: str) -> dict:
    res = api.get(f"{API}/upload/sessions/{upid}/rollback-availability")
    assert res.status_code == 200, res.text
    return res.json()


def rollback(api: Asgi, upid: str, *, dry_run: bool) -> httpx.Response:
    return api.post(f"{API}/upload/sessions/{upid}:rollback", json={"dry_run": dry_run})


# ---------------------------------------------------------------------------
# 1) 刚上传成功、无操作 → 可用 + 正常回滚；之后不可再回滚
# ---------------------------------------------------------------------------
def test_fresh_upload_rollback_available_and_succeeds(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    import_pages(api, pid, ["p001.png", "p002.png"])
    upid, final = upload_ok(api, pid)
    server_pid = final["server"]["project_id"]

    body = availability(api, upid)
    assert body["available"] is True, body
    assert body["reasons"] == []
    assert body["blockers"] == []
    assert 0 < body["expires_in"] <= 600
    assert body["deadline"] is not None
    assert body["completed_at"] is not None
    assert body["window_minutes"] == 10.0
    assert body["server"]["allowed"] is True
    assert body["server"]["project_id"] == server_pid
    # 完成锚点已惰性持久化（后续 dry-run 刷新 journal 也不会漂移）
    journal = app.state.upload_manager.store.find_by_upid(upid)
    assert journal["completed_at"] == body["completed_at"]

    plan = rollback(api, upid, dry_run=True)
    assert plan.status_code == 200, plan.text
    assert plan.json()["plan"]["blockers"] == []
    done = rollback(api, upid, dry_run=False)
    assert done.status_code == 200, done.text
    assert done.json()["already"] is False
    assert server_pid not in fake.projects

    local = app.state.db.query_one("SELECT mode, sid FROM project WHERE pid = ?", (pid,))
    assert local["mode"] == "local_only" and local["sid"] is None

    after = availability(api, upid)
    assert after["available"] is False
    assert "ROLLBACK_NOT_SUCCEEDED" in after["reasons"]
    again = rollback(api, upid, dry_run=True)
    assert again.status_code == 409
    assert again.json()["code"] == "ROLLBACK_ALREADY_DONE"


# ---------------------------------------------------------------------------
# 2) 10 分钟新鲜窗口（可配置）到期 → 按钮不可用 + 409 业务码
# ---------------------------------------------------------------------------
def test_window_expiry_hides_and_rollback_returns_409(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    import_pages(api, pid, ["p001.png"])
    upid, _final = upload_ok(api, pid)
    manager = app.state.upload_manager
    now = manager._now()
    journal = manager.store.find_by_upid(upid)
    journal["completed_at"] = now - 11 * 60 * 1000  # 上传完成于 11 分钟前
    manager.store.save(journal, now_ms=now)

    body = availability(api, upid)
    assert body["available"] is False
    assert "ROLLBACK_WINDOW_EXPIRED" in body["reasons"], body
    assert body["expires_in"] == 0 and body["deadline"] is None
    res = rollback(api, upid, dry_run=True)
    assert res.status_code == 409, res.text
    err = res.json()
    assert err["code"] == "ROLLBACK_WINDOW_EXPIRED"
    assert err["window_minutes"] == 10
    assert fake.projects, "过期后服务端项目必须仍在（不能误删）"
    local = app.state.db.query_one("SELECT mode FROM project WHERE pid = ?", (pid,))
    assert local["mode"] == "mirrored"
    # 执行（dry_run=false）同样被本地闸拒绝，不会打服务端
    before = len(fake.requests)
    res2 = rollback(api, upid, dry_run=False)
    assert res2.status_code == 409 and res2.json()["code"] == "ROLLBACK_WINDOW_EXPIRED"
    assert len(fake.requests) == before, "本地窗口过期时不应再访问服务端"


def test_window_length_is_configurable(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    import_pages(api, pid, ["p001.png"])
    upid, _final = upload_ok(api, pid)
    manager = app.state.upload_manager
    now = manager._now()
    journal = manager.store.find_by_upid(upid)
    journal["completed_at"] = now - 2 * 60 * 1000
    manager.store.save(journal, now_ms=now)

    manager.rollback_fresh_window_ms = 60_000
    assert availability(api, upid)["available"] is False
    manager.rollback_fresh_window_ms = 10 * 60 * 1000
    assert availability(api, upid)["available"] is True


# ---------------------------------------------------------------------------
# 3) 上传后本地编辑 / 待同步 → 隐藏 + 409；同步完成后仍隐藏
# ---------------------------------------------------------------------------
def test_local_edit_after_upload_hides_rollback(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    page = import_pages(api, pid, ["p001.png"])[0]
    boxes = save_boxes(api, page["fid"], [BOX_1, BOX_2])
    upid, final = upload_ok(api, pid)
    server_pid = final["server"]["project_id"]
    assert availability(api, upid)["available"] is True

    # 上传后改原文（人工端点 → dirty + manual outbox）
    res = api.put(f"{API}/sources/{boxes[0]['slid']}", json={"content": "上传后改的"})
    assert res.status_code == 200, res.text
    db = app.state.db
    rows = db.query_all("SELECT state FROM manual_sync_outbox WHERE pid = ?", (pid,))
    assert any(r["state"] == "pending" for r in rows), rows

    body = availability(api, upid)
    assert body["available"] is False, body
    assert set(body["reasons"]) & {
        "LOCAL_MODIFIED",
        "LOCAL_SYNC_PENDING",
        "LOCAL_CHANGED_AFTER_UPLOAD",
    }
    # 即使 outbox 已经被同步成 done（本地上传后发生过编辑），仍然不可回滚
    with db.transaction() as conn:
        conn.execute(
            "UPDATE manual_sync_outbox SET state = 'done', sent_at = ? WHERE pid = ?",
            (app.state.upload_manager._now(), pid),
        )
    body2 = availability(api, upid)
    assert body2["available"] is False
    assert "LOCAL_MODIFIED" in body2["reasons"], body2
    assert body2["local"]["outbox_after_upload"] >= 1

    for dry in (True, False):
        res = rollback(api, upid, dry_run=dry)
        assert res.status_code == 409, res.text
        assert res.json()["code"] == "ROLLBACK_LOCAL_CHANGED"
    assert server_pid in fake.projects, "本地有改动时不能删服务端项目"
    local = db.query_one("SELECT mode, sid FROM project WHERE pid = ?", (pid,))
    assert local["mode"] == "mirrored" and local["sid"] == server_pid


# ---------------------------------------------------------------------------
# 4) 线上协作 / 服务端准入拒绝 / dry-run blockers → 隐藏；错误透传 409
# ---------------------------------------------------------------------------
def test_server_rollback_blockers_hide_button_and_pass_through(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    import_pages(api, pid, ["p001.png"])
    upid, final = upload_ok(api, pid)
    server_pid = final["server"]["project_id"]

    # 4a) 会话准入拒绝（服务端 24h 窗口 / 非 operator / 状态变化等）
    fake.rollback_denied = ["WINDOW_EXPIRED"]
    body = availability(api, upid)
    assert body["available"] is False
    assert "SERVER_ROLLBACK_NOT_ALLOWED" in body["reasons"]
    assert body["server"]["reasons"] == ["WINDOW_EXPIRED"]
    assert body["server"]["allowed"] is False
    fake.rollback_denied = []

    # 4b) dry-run 409 + blockers（例如项目已有成功导出 / 正在导出 / 内容变化）
    fake.rollback_blockers = [{"code": "EXPORT_IN_FLIGHT", "detail": "有导出任务进行中"}]
    body = availability(api, upid)
    assert body["available"] is False
    assert "SERVER_ROLLBACK_BLOCKED" in body["reasons"], body
    assert body["blockers"] == fake.rollback_blockers
    assert body["server_error"]["status"] == 409
    assert body["server_error"]["code"] == 10305

    # 4c) 本地回滚接口：服务端 409 → 本地 409 + 业务码 + blockers + hint（不是 500）
    res = rollback(api, upid, dry_run=True)
    assert res.status_code == 409, res.text
    err = res.json()
    assert err["code"] == 10305
    assert err["message"] == "该项目不能撤销导入"
    assert err["blockers"] == fake.rollback_blockers
    assert err["hint"]
    assert err["upstream_status"] == 409
    res2 = rollback(api, upid, dry_run=False)
    assert res2.status_code == 409 and res2.json()["code"] == 10305
    # 未被误判成功：服务端项目、本地绑定、journal 状态都还在
    assert server_pid in fake.projects
    local = app.state.db.query_one("SELECT mode, sid FROM project WHERE pid = ?", (pid,))
    assert local["mode"] == "mirrored" and local["sid"] == server_pid
    journal = api.get(f"{API}/upload/sessions/{upid}").json()["journal"]
    assert journal["state"] == "succeeded"


@pytest.mark.parametrize(
    "status,code,message",
    [
        (403, 10403, "没有权限撤销这次导入"),
        (400, 10307, "导入会话与项目不匹配"),
        (409, 10302, "导入会话状态不允许此操作"),
        (404, 10301, "导入会话不存在"),
    ],
)
def test_rollback_passes_through_server_4xx(
    api: Asgi, app, fake: FakeMoeFlowServer, status: int, code: int, message: str
):
    pid = make_project(api)
    import_pages(api, pid, ["p001.png"])
    upid, _final = upload_ok(api, pid)
    fake.fail_next(
        method="POST",
        path_contains="import:rollback",
        times=1,
        status=status,
        body={"code": code, "message": message, "hint": "服务端提示"},
    )
    res = rollback(api, upid, dry_run=True)
    assert res.status_code == status, res.text
    body = res.json()
    assert body["code"] == code
    assert body["message"] == message
    assert body["upstream_status"] == status
    assert body["hint"] == "服务端提示"
    assert body["blockers"] == []


def test_rollback_maps_server_500_to_clean_502(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    import_pages(api, pid, ["p001.png"])
    upid, _final = upload_ok(api, pid)
    fake.fail_next(
        method="POST",
        path_contains="import:rollback",
        times=1,
        status=500,
        body={"code": 50000, "message": "服务端临时故障"},
    )
    res = rollback(api, upid, dry_run=True)
    assert res.status_code == 502, res.text
    body = res.json()
    assert body["code"] == "ROLLBACK_SERVER_ERROR"
    assert body["upstream_status"] == 500
    assert body["message"] == "服务端临时故障"


def test_dry_run_already_hides_button(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    import_pages(api, pid, ["p001.png"])
    upid, _final = upload_ok(api, pid)
    fake.rollback_already = True
    body = availability(api, upid)
    assert body["available"] is False
    assert "SERVER_ALREADY_ROLLED_BACK" in body["reasons"], body
    assert body["server"]["allowed"] is True


# ---------------------------------------------------------------------------
# 5) failed / draft 不可回滚；重启回填不误伤刚上传
# ---------------------------------------------------------------------------
def test_failed_upload_cannot_rollback(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    import_pages(api, pid, ["p001.png", "p002.png"])
    journal = new_session(api, pid)
    upid = journal["upid"]
    fake.fail_upload_of("p002.png", times=99)
    start(api, upid)
    failed = wait_terminal(api, upid)
    assert failed["state"] == "failed"
    assert failed["server"]["project_id"] in fake.projects

    body = availability(api, upid)
    assert body["available"] is False
    assert "ROLLBACK_NOT_SUCCEEDED" in body["reasons"], body
    res = rollback(api, upid, dry_run=True)
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "ROLLBACK_NOT_SUCCEEDED"
    assert failed["server"]["project_id"] in fake.projects


def test_startup_backfill_does_not_hide_fresh_rollback(api: Asgi, app, fake: FakeMoeFlowServer):
    """task-300 启动回填会把已上传项目的 project.updated_at 刷成启动时刻；不能误判为本地改过。"""
    from moeflow_client.upload.project_map import backfill_uploaded_projects

    pid = make_project(api)
    import_pages(api, pid, ["p001.png"])
    upid, _final = upload_ok(api, pid)
    time.sleep(0.01)
    before = app.state.db.query_one("SELECT updated_at FROM project WHERE pid = ?", (pid,))
    stats = backfill_uploaded_projects(app.state.db, app.state.settings.data_dir)
    assert stats["errors"] == 0, stats
    after = app.state.db.query_one("SELECT updated_at FROM project WHERE pid = ?", (pid,))
    assert after["updated_at"] >= before["updated_at"]
    body = availability(api, upid)
    assert body["available"] is True, body
    assert body["local"]["project_dirty"] is False
