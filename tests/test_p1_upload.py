"""P1 上传编排测试：**完整链路 / 断点续传 / 幂等 / 失败回滚 / 进度**。

全部离线：`tests/fake_server.py` 在内存里按后端真实语义实现导入接口，
通过 `httpx.MockTransport` 注入（不启端口、不连真服务器、不碰 MongoDB）。

四条必测（task-50）：

1. 完整链路：建会话 → 上传文件 → 章节 → 框（vertices 8 浮点）→ 原文 → 译文
   → seal → 本地 `mode=mirrored`；
2. **断点续传**：第 2 页 500 → 重试，第 1 页不重传、服务端不重复；
3. **幂等**：同一 upid 重放不建第二个项目（甚至本地日志全丢也一样）；
4. **成功回滚**（R32）：仅上传成功后短窗口内可回滚；预演 → 执行 → 服务端项目被删、本地解绑。
   失败 / 草稿 / 已回滚状态不再允许回滚（见 `test_rollback_gating.py`）。

运行：.venv\\Scripts\\python.exe -m pytest tests/test_p1_upload.py -v
"""

from __future__ import annotations

import io
import socket
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client.app import create_app

from fake_server import FakeMoeFlowServer

API = "/local/v1"
TERMINAL = {"succeeded", "failed", "rolled_back"}


# ---------------------------------------------------------------------------
# 零网络守卫（只放行回环：asyncio 在 Windows 上建事件循环需要 socketpair）
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    attempts: list[str] = []
    real_connect = socket.socket.connect
    real_create_connection = socket.create_connection

    def _is_local(address) -> bool:
        host = str(address[0]) if isinstance(address, tuple) else str(address)
        return host in {"", "localhost", "::1"} or host.startswith("127.")

    def guarded_connect(self, address, *args, **kwargs):
        if _is_local(address):
            return real_connect(self, address, *args, **kwargs)
        attempts.append(repr(address))
        raise AssertionError(f"P1 上传测试禁止外部网络: connect({address!r})")

    def guarded_create_connection(address, *args, **kwargs):
        if _is_local(address):
            return real_create_connection(address, *args, **kwargs)
        attempts.append(repr(address))
        raise AssertionError(f"P1 上传测试禁止外部网络: create_connection({address!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    yield attempts
    assert attempts == [], f"发生了外部网络访问: {attempts}"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
class Asgi:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        base = "http://local"

        async def _run():
            async with httpx.AsyncClient(transport=transport, base_url=base) as client:
                return await client.request(method, path, **kwargs)

        import asyncio  # noqa: PLC0415

        return asyncio.run(_run())

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", path, **kwargs)


@pytest.fixture
def fake() -> FakeMoeFlowServer:
    return FakeMoeFlowServer(token="test-token")


@pytest.fixture
def app(tmp_path: Path, fake: FakeMoeFlowServer):
    app = create_app(
        data_dir=tmp_path / "MoeFlow",
        server_url="http://127.0.0.1:5000",
        server_token="test-token",
        proxy_transport=fake.transport,
        upload_transport=fake.transport,
    )
    yield app
    import asyncio  # noqa: PLC0415

    asyncio.run(app.state.proxy_client.aclose())
    app.state.db.close()


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


def make_png(seed: int = 0, size: int = 24) -> bytes:
    buf = io.BytesIO()
    pixels = bytes(((seed * 37 + x * 11 + y * 7) % 256) for y in range(size) for x in range(size) for _ in range(3))
    Image.frombytes("RGB", (size, size), pixels).save(buf, format="PNG")
    return buf.getvalue()


def make_project(api: Asgi, *, name: str = "第01话 试炼", targets: list[str] | None = None) -> dict:
    res = api.post(
        f"{API}/workspace/projects",
        json={"name": name, "source_language": "ja", "target_languages": targets if targets is not None else ["zh-CN"]},
    )
    assert res.status_code == 201, res.text
    return res.json()


def import_pages(api: Asgi, pid: str, names: list[str]) -> list[dict]:
    files = [("files", (name, make_png(index + 1), "image/png")) for index, name in enumerate(names)]
    res = api.post(f"{API}/workspace/projects/{pid}/files", files=files)
    assert res.status_code == 200, res.text
    return res.json()["added"]


def save_boxes(api: Asgi, fid: str, boxes: list[dict]) -> dict:
    res = api.put(f"{API}/workspace/files/{fid}/boxes", json={"boxes": boxes})
    assert res.status_code == 200, res.text
    return res.json()


def put_translations(api: Asgi, slid: str, language: str, content: str) -> httpx.Response:
    return api.put(
        f"{API}/workspace/sources/{slid}/translations",
        json={"target_language": language, "content": content},
    )


def wait_terminal(api: Asgi, upid: str, *, timeout_s: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        res = api.get(f"{API}/upload/sessions/{upid}")
        assert res.status_code == 200, res.text
        body = res.json()
        if body["journal"]["state"] in TERMINAL and not body["running"]:
            return body["journal"]
        time.sleep(0.02)
    raise AssertionError(f"上传会话 {upid} 在 {timeout_s}s 内没有到终态")


def start(api: Asgi, upid: str) -> dict:
    res = api.post(f"{API}/upload/sessions/{upid}:start")
    assert res.status_code == 200, res.text
    return res.json()


def new_session(api: Asgi, pid: str, dest: dict | None = None) -> dict:
    res = api.post(f"{API}/upload/sessions", json={"project_id": pid, "dest": dest or {}})
    assert res.status_code == 201, res.text
    return res.json()["journal"]


BOX_1 = {"vertices": [0.10, 0.10, 0.50, 0.10, 0.50, 0.30, 0.10, 0.30], "content": "俺は奴らの…"}
BOX_2 = {"vertices": [0.20, 0.60, 0.80, 0.60, 0.80, 0.90, 0.20, 0.90], "content": "邪魔だ"}


# ---------------------------------------------------------------------------
# 1. 完整链路
# ---------------------------------------------------------------------------
def test_full_upload_chain_marks_mirrored(api: Asgi, app, fake: FakeMoeFlowServer, tmp_path: Path):
    project = make_project(api)
    pid = project["pid"]
    pages = import_pages(api, pid, ["p001.png", "p002.png"])
    first_boxes = save_boxes(api, pages[0]["fid"], [BOX_1, BOX_2])["boxes"]
    save_boxes(api, pages[1]["fid"], [BOX_1])
    for box in first_boxes:
        res = put_translations(api, box["slid"], "zh-CN", f"译文-{box['rank']}")
        assert res.status_code == 200, res.text

    journal = new_session(api, pid)
    upid = journal["upid"]
    assert upid.startswith("up_") and journal["state"] == "draft"
    assert journal["progress"]["files_total"] == 2

    start(api, upid)
    final = wait_terminal(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")
    assert final["progress"]["percent"] == 100.0
    assert final["server"]["sealed"] is True
    assert final["stage"] == "finish"

    # -- 服务端（假服务器）侧的事实 ------------------------------------
    assert len(fake.sessions) == 1 and len(fake.projects) == 1
    server_pid = final["server"]["project_id"]
    server_files = fake.project_files(server_pid)
    assert [f["name"] for f in server_files] == ["p001.png", "p002.png"]
    assert len(fake.projects[server_pid]["chapters"]) == 1, "应建 1 个默认章节（首页锚点）"
    assert fake.projects[server_pid]["chapters"][0]["start_file_id"] == server_files[0]["id"]
    assert fake.sessions[final["server"]["session_id"]]["state"] == "SEALED"

    # 框：8 浮点 vertices 必须逐页落到服务端（POST 建 + PUT 补 vertices）
    sources_page1 = fake.file_sources(server_files[0]["id"])
    assert len(sources_page1) == 2
    assert sources_page1[0]["vertices"] == BOX_1["vertices"], sources_page1[0]
    assert sources_page1[1]["vertices"] == BOX_2["vertices"]
    assert sources_page1[0]["content"] == BOX_1["content"]
    assert fake.file_sources(server_files[1]["id"])[0]["vertices"] == BOX_1["vertices"]

    # 译文：按 (原文, target) upsert
    assert len(fake.translations) == 2
    assert {t["content"] for t in fake.translations.values()} == {"译文-0", "译文-1"}

    # -- 本地侧的事实 ---------------------------------------------------
    local = app.state.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
    assert local["mode"] == "mirrored"
    assert local["sid"] == server_pid
    assert local["dirty"] == 0
    file_rows = app.state.db.query_all("SELECT * FROM file WHERE pid = ? ORDER BY page_rank", (pid,))
    assert [row["sid"] for row in file_rows] == [f["id"] for f in server_files]
    assert all(int(row["dirty"]) == 0 for row in file_rows)
    source_rows = app.state.db.query_all(
        "SELECT s.* FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (pid,)
    )
    assert all(row["sid"] for row in source_rows), "每条原文都要回填服务端 sid"
    translation_rows = app.state.db.query_all("SELECT * FROM translation")
    assert translation_rows and all(row["sid"] for row in translation_rows)
    assert all(int(row["dirty"]) == 0 for row in translation_rows)


def test_upload_refuses_when_server_not_configured(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "ws")
    client = Asgi(app)
    try:
        pid = client.post(
            f"{API}/workspace/projects", json={"name": "离线项目", "source_language": "ja"}
        ).json()["pid"]
        res = client.post(f"{API}/upload/sessions", json={"project_id": pid, "dest": {}})
        assert res.status_code == 501
        assert res.json()["code"] == "PROXY_OFFLINE"
        assert res.json()["online"] is False
    finally:
        import asyncio  # noqa: PLC0415

        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()


# ---------------------------------------------------------------------------
# 2. 断点续传：中途失败 → 重试 → 已完成的不重传
# ---------------------------------------------------------------------------
def test_resume_after_midway_failure_does_not_reupload_done_pages(
    api: Asgi, app, fake: FakeMoeFlowServer
):
    pid = make_project(api)["pid"]
    pages = import_pages(api, pid, ["p001.png", "p002.png", "p003.png"])
    for page in pages:
        save_boxes(api, page["fid"], [BOX_1])

    journal = new_session(api, pid)
    upid = journal["upid"]

    # 第 2 页上传时炸一次（模拟弱网/服务端 500）
    fake.fail_upload_of("p002.png", times=1)
    start(api, upid)
    failed = wait_terminal(api, upid)
    assert failed["state"] == "failed"
    assert failed["stage"] == "files"
    assert failed["last_error"]["status"] == 500
    # 3 页按最多 3 路并发上传：p002 失败后不再派发新页，但在飞的 p001/p003 会跑完
    # 并如实落盘（第 1 页已完成，进度必须已落盘）；至少完成 1 页，不可能全丢。
    assert failed["progress"]["files_done"] >= 1, "已完成页面必须在失败前落盘"
    first_attempts = list(fake.upload_attempts)
    assert first_attempts.count("p001.png") == 1
    assert first_attempts.count("p002.png") == 1
    assert first_attempts.count("p003.png") in (0, 1)
    server_pid = failed["server"]["project_id"]
    failed_names = {f["name"] for f in fake.project_files(server_pid)}
    assert "p001.png" in failed_names and "p002.png" not in failed_names

    # 重试（同一 upid、同一会话）→ 从第 2 页继续
    start(api, upid)
    final = wait_terminal(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")

    attempts = fake.upload_attempts
    assert attempts.count("p001.png") == 1, f"已完成页绝不能重传: {attempts}"
    assert attempts.count("p002.png") == 2, f"失败页应重试一次: {attempts}"
    assert attempts.count("p003.png") == 1, f"已完成的 p003 / 未开始的 p003 都只应传一次: {attempts}"
    assert [f["name"] for f in fake.project_files(server_pid)] == ["p001.png", "p002.png", "p003.png"]
    assert len(fake.sessions) == 1, "续传必须复用同一个导入会话"
    assert final["attempts"] == 2

    # 每页的框都补上了（续传后 3 页齐全，无重复）
    for server_file in fake.project_files(server_pid):
        sources = fake.file_sources(server_file["id"])
        assert len(sources) == 1, server_file["name"]
        assert sources[0]["vertices"] == BOX_1["vertices"]


def test_resume_rebuilds_half_written_sources_without_duplicates(
    api: Asgi, app, fake: FakeMoeFlowServer
):
    """失败在"框写到一半"时：重试必须先清掉半成品再重建（不能叠加）。"""
    pid = make_project(api)["pid"]
    pages = import_pages(api, pid, ["p001.png"])
    save_boxes(api, pages[0]["fid"], [BOX_1, BOX_2])

    journal = new_session(api, pid)
    upid = journal["upid"]
    # 第 1 个原文建好后，第 2 个原文请求失败 → journal 记 running，服务端已有 1 条
    fake.fail_next(method="POST", path_contains="/sources", times=1, status=500)
    start(api, upid)
    failed = wait_terminal(api, upid)
    assert failed["state"] == "failed" and failed["stage"] == "sources"
    server_pid = failed["server"]["project_id"]
    server_file_id = fake.project_files(server_pid)[0]["id"]
    assert len(fake.file_sources(server_file_id)) in (0, 1)

    start(api, upid)
    final = wait_terminal(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")
    sources = fake.file_sources(server_file_id)
    assert len(sources) == 2, f"重试后不能有半成品残留: {[(s['content'], s['vertices']) for s in sources]}"
    assert [s["vertices"] for s in sources] == [BOX_1["vertices"], BOX_2["vertices"]]


# ---------------------------------------------------------------------------
# 3. 幂等：同 upid 不建第二个项目（即使本地日志丢了）
# ---------------------------------------------------------------------------
def test_same_upid_never_creates_second_project(api: Asgi, app, fake: FakeMoeFlowServer, tmp_path: Path):
    pid = make_project(api)["pid"]
    pages = import_pages(api, pid, ["p001.png", "p002.png"])
    save_boxes(api, pages[0]["fid"], [BOX_1])

    journal = new_session(api, pid)
    upid = journal["upid"]
    start(api, upid)
    final = wait_terminal(api, upid)
    assert final["state"] == "succeeded"
    server_pid = final["server"]["project_id"]
    assert len(fake.projects) == 1 and len(fake.sessions) == 1

    # 模拟"本地日志整个丢了 + 本地不知道已上传"（最坏情况）
    data_dir = Path(app.state.settings.data_dir)
    journal_path = data_dir / "projects" / pid / "upload_journal.json"
    assert journal_path.is_file()
    journal_path.unlink()
    with app.state.db.transaction() as conn:
        conn.execute("UPDATE project SET mode='local_only', sid=NULL WHERE pid=?", (pid,))
        conn.execute("UPDATE file SET sid=NULL WHERE pid=?", (pid,))
        conn.execute(
            "UPDATE source SET sid=NULL WHERE fid IN (SELECT fid FROM file WHERE pid=?)", (pid,)
        )

    # 同项目再建会话：upid 从 workspace_meta 复用（这就是幂等的锚）
    again = new_session(api, pid)
    assert again["upid"] == upid, "upid 必须复用（跨日志丢失）"
    start(api, later_upid := again["upid"])
    final2 = wait_terminal(api, later_upid)
    assert final2["state"] == "succeeded", final2.get("last_error")

    assert len(fake.projects) == 1, "同 upid 绝不能建出第二个项目"
    assert len(fake.sessions) == 1
    assert final2["server"]["project_id"] == server_pid
    assert final2["server"]["created"] is False, "服务端应回报 created=false（复用既有会话）"
    assert [f["name"] for f in fake.project_files(server_pid)] == ["p001.png", "p002.png"]
    assert len(fake.file_sources(fake.project_files(server_pid)[0]["id"])) == 1, "重放不能叠加原文"

    local = app.state.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
    assert local["mode"] == "mirrored" and local["sid"] == server_pid


def test_duplicate_upload_session_post_returns_same_session(api: Asgi, fake: FakeMoeFlowServer):
    pid = make_project(api)["pid"]
    import_pages(api, pid, ["p001.png"])
    first = new_session(api, pid)
    second = api.post(f"{API}/upload/sessions", json={"project_id": pid, "dest": {}})
    assert second.status_code == 201
    assert second.json()["journal"]["upid"] == first["upid"]
    assert second.json()["journal"]["state"] == "draft"
    assert fake.requests == [], "建会话阶段不应该打服务器"


# ---------------------------------------------------------------------------
# 4. 成功后回滚（R32）：预演 → 执行 → 服务端项目被删 + 本地解绑
# ---------------------------------------------------------------------------
def test_rollback_after_success_deletes_server_project(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)["pid"]
    pages = import_pages(api, pid, ["p001.png", "p002.png", "p003.png"])
    save_boxes(api, pages[0]["fid"], [BOX_1])

    journal = new_session(api, pid)
    upid = journal["upid"]
    start(api, upid)
    succeeded = wait_terminal(api, upid)
    assert succeeded["state"] == "succeeded", succeeded.get("last_error")
    server_pid = succeeded["server"]["project_id"]
    assert server_pid in fake.projects
    assert [f["name"] for f in fake.project_files(server_pid)] == ["p001.png", "p002.png", "p003.png"]

    # -- 预演：只出计划，不动数据 --------------------------------------
    plan_res = api.post(f"{API}/upload/sessions/{upid}:rollback", json={"dry_run": True})
    assert plan_res.status_code == 200, plan_res.text
    plan_body = plan_res.json()
    assert plan_body["dry_run"] is True
    plan = plan_body["plan"]
    assert plan["plan_hash"].startswith("sha256:")
    assert plan["confirm_token"]
    assert plan["blockers"] == []
    assert plan["would_delete"]["project"] == 1
    assert plan["would_delete"]["files"] == 3
    assert server_pid in fake.projects, "预演绝不能删东西"

    # -- 执行：服务端项目真的没了 --------------------------------------
    done = api.post(f"{API}/upload/sessions/{upid}:rollback", json={"dry_run": False})
    assert done.status_code == 200, done.text
    assert done.json()["already"] is False
    assert server_pid in fake.deleted_projects
    assert server_pid not in fake.projects
    assert fake.project_files(server_pid) == []
    assert fake.sessions[succeeded["server"]["session_id"]]["state"] == "ROLLED_BACK"

    # -- 本地解绑 -------------------------------------------------------
    local = app.state.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
    assert local["mode"] == "local_only", "回滚后本地必须回到 local_only"
    assert local["sid"] is None
    file_row = app.state.db.query_one("SELECT * FROM file WHERE pid = ?", (pid,))
    assert file_row["sid"] is None

    journal_after = api.get(f"{API}/upload/sessions/{upid}").json()["journal"]
    assert journal_after["state"] == "rolled_back"
    assert journal_after["rollback"]["result"]["dry_run"] is False

    # -- R32：rolled_back 不再允许回滚（按钮隐藏 + 接口 409）；upid 一次性 ----------
    again = api.post(f"{API}/upload/sessions/{upid}:rollback", json={"dry_run": True})
    assert again.status_code == 409
    assert again.json()["code"] == "ROLLBACK_ALREADY_DONE"
    start_res = api.post(f"{API}/upload/sessions/{upid}:start")
    assert start_res.status_code == 409
    assert start_res.json()["code"] == "UPLOAD_ROLLED_BACK"

    fresh = new_session(api, pid)
    assert fresh["upid"] != upid, "回滚后重传必须换新 upid（服务端 upid 一次性）"


# ---------------------------------------------------------------------------
# 5. 进度上报
# ---------------------------------------------------------------------------
def test_progress_is_pollable_while_running(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)["pid"]
    pages = import_pages(api, pid, ["p001.png", "p002.png"])
    save_boxes(api, pages[0]["fid"], [BOX_1, BOX_2])

    journal = new_session(api, pid)
    upid = journal["upid"]
    fake.fail_upload_of("p002.png", times=1)
    start(api, upid)
    failed = wait_terminal(api, upid)

    progress = failed["progress"]
    assert progress["files_total"] == 2 and progress["files_done"] == 1
    assert progress["bytes_total"] > 0 and progress["bytes_done"] > 0
    assert 0 < progress["percent"] < 100
    assert failed["last_error"]["method"] == "POST"
    assert "files" in failed["last_error"]["path"]


# ---------------------------------------------------------------------------
# 6. 反代与上传共用同一份服务器配置（WebView 走 /api 也能打同一台服务器）
# ---------------------------------------------------------------------------
def test_proxy_and_upload_share_server_config(api: Asgi, fake: FakeMoeFlowServer):
    res = api.post(
        "/api/v1/import/sessions",
        json={"upid": "up_via_proxy", "team_id": "team-1", "name": "反代建会话"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["created"] is True
    assert body["project_id"] in fake.projects
    assert fake.requests[-1].url.path == "/v1/import/sessions", "反代必须去掉 /api 前缀"


# ---------------------------------------------------------------------------
# 7. 本地译文 API（上传的数据源）
# ---------------------------------------------------------------------------
def test_translation_local_api_upsert_and_requires_target_language(api: Asgi, app):
    project = make_project(api, targets=["zh-CN"])
    pid = project["pid"]
    page = import_pages(api, pid, ["p001.png"])[0]
    slid = save_boxes(api, page["fid"], [BOX_1])["boxes"][0]["slid"]

    res = put_translations(api, slid, "zh-CN", "第一版")
    assert res.status_code == 200 and res.json()["content"] == "第一版"
    res = put_translations(api, slid, "zh-CN", "第二版")
    assert res.status_code == 200
    body = api.get(f"{API}/workspace/sources/{slid}/translations").json()
    assert body["total"] == 1 and body["items"][0]["content"] == "第二版"

    # 目标语言未配置 → 422（不能凭空塞一个服务端不存在的 target）
    assert put_translations(api, slid, "en", "hello").status_code == 422

    # 空内容 = 删除
    res = put_translations(api, slid, "zh-CN", "")
    assert res.status_code == 200 and res.json()["deleted"] is True
    assert api.get(f"{API}/workspace/sources/{slid}/translations").json()["total"] == 0


def test_upload_session_not_found(api: Asgi):
    res = api.get(f"{API}/upload/sessions/up_doesnotexist")
    assert res.status_code == 404
    assert res.json()["code"] == "UPLOAD_SESSION_NOT_FOUND"


def test_rollback_before_session_bound_is_rejected(api: Asgi, fake: FakeMoeFlowServer):
    """还没在服务端建出项目（draft）时回滚 → 409，不能假装删了个东西。"""
    pid = make_project(api)["pid"]
    import_pages(api, pid, ["p001.png"])
    journal = new_session(api, pid)
    assert journal["state"] == "draft" and journal["server"]["project_id"] is None
    res = api.post(f"{API}/upload/sessions/{journal['upid']}:rollback", json={"dry_run": True})
    assert res.status_code == 409
    assert res.json()["code"] == "UPLOAD_NOT_BOUND"
    assert fake.requests == [], "没有绑定时不应打服务器"


def test_upload_rejects_already_mirrored_project(api: Asgi, fake: FakeMoeFlowServer):
    pid = make_project(api)["pid"]
    import_pages(api, pid, ["p001.png"])
    journal = new_session(api, pid)
    start(api, journal["upid"])
    final = wait_terminal(api, journal["upid"])
    assert final["state"] == "succeeded"

    res = api.post(f"{API}/upload/sessions", json={"project_id": pid, "dest": {}})
    assert res.status_code == 409
    assert res.json()["code"] == "PROJECT_ALREADY_MIRRORED"
