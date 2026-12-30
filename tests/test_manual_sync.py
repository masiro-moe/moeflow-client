"""task-291：项目绑定 + 手动修改后即时上推（只针对人工手动改动）。

用 `FakeMoeFlowServer` + `httpx.MockTransport` 全离线：先经真实上传编排把项目变成
`mirrored`（绑定 server project），再分别以「人工端点」/「自动化来源」调用本地编辑 API，
断言服务端收到的增量推送（`fake.manual_requests` / `fake.sources` / `fake.translations` …）。
"""

from __future__ import annotations

import asyncio
import io
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client.app import create_app
from moeflow_client.config import ServerConfig
from moeflow_client.upload.manual_sync import ManualSyncManager, manual_source

from fake_server import FakeMoeFlowServer

API = "/local/v1"
TERMINAL = {"succeeded", "failed", "rolled_back"}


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

    def patch(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs) -> httpx.Response:
        return self.request("DELETE", path, **kwargs)


def make_png(seed: int = 0, size: int = 24) -> bytes:
    buf = io.BytesIO()
    pixels = bytes(((seed * 37 + x * 11 + y * 7) % 256) for y in range(size) for x in range(size) for _ in range(3))
    Image.frombytes("RGB", (size, size), pixels).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def fake() -> FakeMoeFlowServer:
    return FakeMoeFlowServer(token="test-token")


@pytest.fixture
def app(tmp_path: Path, fake: FakeMoeFlowServer):
    application = create_app(
        data_dir=tmp_path / "MoeFlow",
        server_url="http://127.0.0.1:5000",
        server_token="test-token",
        proxy_transport=fake.transport,
        upload_transport=fake.transport,
    )
    # 测试里 worker 用很短的去抖 + 轮询，便于等待
    application.state.manual_sync.debounce_ms = 20
    application.state.manual_sync.poll_interval_s = 0.02
    application.state.manual_sync.start()
    yield application
    application.state.manual_sync.stop(timeout=1.0)
    asyncio.run(application.state.proxy_client.aclose())
    application.state.db.close()


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def new_project(api: Asgi, *, name: str = "手动同步测试", targets: list[str] | None = None) -> str:
    res = api.post(
        f"{API}/workspace/projects",
        json={"name": name, "source_language": "ja", "target_languages": targets if targets is not None else ["zh-CN"]},
    )
    assert res.status_code == 201, res.text
    return res.json()["pid"]


def import_pages(api: Asgi, pid: str, names: list[str]) -> list[dict]:
    files = [("files", (name, make_png(i + 1), "image/png")) for i, name in enumerate(names)]
    res = api.post(f"{API}/workspace/projects/{pid}/files", files=files)
    assert res.status_code == 200, res.text
    return res.json()["added"]


def save_boxes(api: Asgi, fid: str, boxes: list[dict]) -> list[dict]:
    res = api.put(f"{API}/workspace/files/{fid}/boxes", json={"boxes": boxes})
    assert res.status_code == 200, res.text
    return res.json()["boxes"]


BOX_1 = {"vertices": [0.10, 0.10, 0.50, 0.10, 0.50, 0.30, 0.10, 0.30], "content": "俺は奴ら"}
BOX_2 = {"vertices": [0.20, 0.60, 0.80, 0.60, 0.80, 0.90, 0.20, 0.90], "content": "邪魔だ"}


def wait_upload(api: Asgi, upid: str, timeout_s: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        body = api.get(f"{API}/upload/sessions/{upid}").json()
        if body["journal"]["state"] in TERMINAL and not body["running"]:
            return body["journal"]
        time.sleep(0.02)
    raise AssertionError("upload timeout")


def upload_project(api: Asgi, pid: str) -> dict:
    res = api.post(f"{API}/upload/sessions", json={"project_id": pid, "dest": {}})
    assert res.status_code == 201, res.text
    upid = res.json()["journal"]["upid"]
    assert api.post(f"{API}/upload/sessions/{upid}:start").status_code == 200
    final = wait_upload(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")
    return final


def wait_idle(api: Asgi, pid: str, timeout_s: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        last = api.get(f"{API}/upload/projects/{pid}/binding").json()
        if last["sync"]["state"] == "idle" and not last["sync"]["pending"] and not last["sync"]["inflight"]:
            return last
        time.sleep(0.03)
    raise AssertionError(f"manual sync not idle: {last}")


def mirrored_project(api: Asgi, *, with_translations: bool = False) -> dict[str, str]:
    pid = new_project(api)
    page = import_pages(api, pid, ["p001.png"])[0]
    boxes = save_boxes(api, page["fid"], [BOX_1, BOX_2])
    final = upload_project(api, pid)
    return {
        "pid": pid,
        "fid": page["fid"],
        "slid1": boxes[0]["slid"],
        "slid2": boxes[1]["slid"],
        "server_pid": final["server"]["project_id"],
        "server_sid1": final["journal_files"][page["fid"]] if "journal_files" in final else "",
    }


def manual_since(fake: FakeMoeFlowServer, n: int) -> list[dict]:
    return fake.manual_requests[n:]


def server_source_by_content(fake: FakeMoeFlowServer, server_pid: str, content: str) -> dict:
    for s in fake.sources.values():
        f = fake.files.get(s["file_id"])
        if f and f.get("project_id") == server_pid and s.get("content") == content:
            return s
    raise AssertionError(f"no server source with content {content!r}")


# ---------------------------------------------------------------------------
# 1. 绑定状态 + 人工修改原文 content → 推 PUT /v1/sources/<server sid>
# ---------------------------------------------------------------------------
def test_binding_exposed_and_manual_edit_source_pushed(api: Asgi, app, fake: FakeMoeFlowServer):
    ctx = mirrored_project(api)
    pid, server_pid = ctx["pid"], ctx["server_pid"]

    binding = api.get(f"{API}/upload/projects/{pid}/binding").json()
    assert binding["bound"] is True
    assert binding["mode"] == "mirrored"
    assert binding["server_project_id"] == server_pid
    assert binding["team_id"] == "team-1"
    assert binding["project_set_id"] == "pset-1"
    assert binding["session_id"].startswith("sess-")
    assert {"language": "zh-CN"}.items() <= next(t for t in binding["targets"] if t["language"] == "zh-CN").items()
    assert binding["sync"]["state"] == "idle"
    bindings = api.get(f"{API}/upload/bindings").json()
    assert any(b["pid"] == pid and b["bound"] for b in bindings["items"])

    before = len(fake.manual_requests)
    res = api.put(f"{API}/sources/{ctx['slid1']}", json={"content": "俺は奴ら…（修订）"})
    assert res.status_code == 200, res.text
    assert res.json()["content"] == "俺は奴ら…（修订）"
    # 本地响应立刻返回（不等网络）；随后 worker 推送
    bind = wait_idle(api, pid)
    assert bind["sync"]["state"] == "idle"
    assert bind["sync"]["last_success_at"]
    pushed = manual_since(fake, before)
    assert len(pushed) == 1, pushed
    assert pushed[0]["method"] == "PUT"
    assert pushed[0]["path"].startswith("/v1/sources/") and not pushed[0]["path"].endswith("/rank")
    body = pushed[0]["body"]
    assert body["content"] == "俺は奴ら…（修订）"
    # 服务端真的变了
    server_src = server_source_by_content(fake, server_pid, "俺は奴ら…（修订）")
    assert server_src["id"] == pushed[0]["path"].rsplit("/", 1)[-1]
    # 原服务端 source id 来自本地 source.sid 回填
    local = app.state.db.query_one("SELECT sid FROM source WHERE slid = ?", (ctx["slid1"],))
    assert local["sid"] == server_src["id"]
    # 没有走 X-MoeFlow-Import（sealed 之后也可写）
    assert pushed[0].get("injected_status") is None and pushed[0]["method"] == "PUT"


def test_edit_source_geometry_and_vertices_pushed(api: Asgi, app, fake: FakeMoeFlowServer):
    ctx = mirrored_project(api)
    before = len(fake.manual_requests)
    new_vertices = [0.05, 0.05, 0.45, 0.05, 0.45, 0.25, 0.05, 0.25]
    res = api.put(
        f"{API}/sources/{ctx['slid1']}",
        json={"content": "改", "x": 0.25, "y": 0.05, "position_type": 2, "vertices": new_vertices},
    )
    assert res.status_code == 200, res.text
    wait_idle(api, ctx["pid"])
    pushed = manual_since(fake, before)
    assert len(pushed) == 1
    body = pushed[0]["body"]
    assert body == {"content": "改", "x": 0.25, "y": 0.05, "position_type": 2, "vertices": new_vertices}


# ---------------------------------------------------------------------------
# 2. 不绑定 / local_only 不推
# ---------------------------------------------------------------------------
def test_local_only_project_edit_is_not_pushed(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = new_project(api, name="仅本地")
    page = import_pages(api, pid, ["p001.png"])[0]
    box = save_boxes(api, page["fid"], [BOX_1])[0]
    res = api.put(f"{API}/sources/{box['slid']}", json={"content": "仅本地改"})
    assert res.status_code == 200
    binding = api.get(f"{API}/upload/projects/{pid}/binding").json()
    assert binding["bound"] is False and binding["mode"] == "local_only"
    assert binding["sync"]["state"] == "idle" and binding["sync"]["pending"] == 0
    time.sleep(0.15)
    assert fake.manual_requests == []
    rows = app.state.db.query_all("SELECT * FROM manual_sync_outbox")
    assert rows == [], "local_only 项目不应产生 manual outbox 行"


def test_unauthenticated_or_unconfigured_never_enqueues(tmp_path: Path, fake: FakeMoeFlowServer):
    """服务器未配置/未登录：不产生 outbox（不报错、不影响本地编辑）。"""
    application = create_app(data_dir=tmp_path / "ws", proxy_transport=fake.transport, upload_transport=fake.transport)
    client = Asgi(application)
    try:
        pid = new_project(client)
        page = import_pages(client, pid, ["p001.png"])[0]
        box = save_boxes(client, page["fid"], [BOX_1])[0]
        assert client.put(f"{API}/sources/{box['slid']}", json={"content": "离线改"}).status_code == 200
        assert application.state.db.query_all("SELECT * FROM manual_sync_outbox") == []
    finally:
        asyncio.run(application.state.proxy_client.aclose())
        application.state.db.close()


# ---------------------------------------------------------------------------
# 3. 译文：新建/修改/删除 → POST /v1/sources/<sid>/translations
# ---------------------------------------------------------------------------
def test_manual_translation_create_edit_and_delete_push(api: Asgi, app, fake: FakeMoeFlowServer):
    ctx = mirrored_project(api)
    pid, server_pid = ctx["pid"], ctx["server_pid"]
    server_src = server_source_by_content(fake, server_pid, BOX_1["content"])
    before = len(fake.manual_requests)

    # 新建译文（v1compat POST /sources/{slid}/translations，payload.target_id 可以是语言 code）
    res = api.post(f"{API}/sources/{ctx['slid1']}/translations", json={"target_id": "zh-CN", "content": "喂，你们…"})
    assert res.status_code == 200 and res.text
    tlid = res.json()["id"]
    wait_idle(api, pid)
    pushed = manual_since(fake, before)
    assert len(pushed) == 1 and pushed[0]["method"] == "POST"
    assert pushed[0]["path"] == f"/v1/sources/{server_src['id']}/translations"
    assert pushed[0]["body"] == {"content": "喂，你们…", "target_id": "target-1"}
    key = f"{server_src['id']}::target-1"
    assert fake.translations[key]["content"] == "喂，你们…"
    assert fake.translations[key]["id"] == "trans-0001" or fake.translations[key]["id"].startswith("trans-")
    # 本地 translation.sid 回填为服务端译文 id（后续校对可走 PUT）
    local = app.state.db.query_one("SELECT sid FROM translation WHERE tlid = ?", (tlid,))
    assert local["sid"] == fake.translations[key]["id"]

    # 修改译文（再次 POST 同一 source/target → 幂等 upsert）
    before2 = len(fake.manual_requests)
    res = api.post(f"{API}/sources/{ctx['slid1']}/translations", json={"target_id": "zh-CN", "content": "喂，你们！"})
    assert res.status_code == 200
    wait_idle(api, pid)
    pushed2 = manual_since(fake, before2)
    assert len(pushed2) == 1 and pushed2[0]["body"]["content"] == "喂，你们！"
    assert fake.translations[key]["content"] == "喂，你们！"

    # 删除译文（content='' → 本地删行；outbox 用空内容 POST → 服务端删除我的译文）
    before3 = len(fake.manual_requests)
    res = api.post(f"{API}/sources/{ctx['slid1']}/translations", json={"target_id": "zh-CN", "content": ""})
    assert res.status_code == 204
    wait_idle(api, pid)
    pushed3 = manual_since(fake, before3)
    assert any(p["method"] == "POST" and p["body"].get("content") == "" for p in pushed3), pushed3
    assert key not in fake.translations


def test_manual_translation_edit_and_proofread_put(api: Asgi, app, fake: FakeMoeFlowServer):
    ctx = mirrored_project(api)
    pid, server_pid = ctx["pid"], ctx["server_pid"]
    res = api.post(f"{API}/sources/{ctx['slid1']}/translations", json={"target_id": "zh-CN", "content": "初稿"})
    tlid = res.json()["id"]
    wait_idle(api, pid)
    server_src = server_source_by_content(fake, server_pid, BOX_1["content"])
    server_tlid = fake.translations[f"{server_src['id']}::target-1"]["id"]
    assert app.state.db.query_one("SELECT sid FROM translation WHERE tlid=?", (tlid,))["sid"] == server_tlid

    # 人工改译文 + 校对内容（PUT /translations/{tlid}）
    before = len(fake.manual_requests)
    res = api.put(f"{API}/translations/{tlid}", json={"content": "定稿", "proofread_content": "校对稿", "selected": True})
    assert res.status_code == 200, res.text
    wait_idle(api, pid)
    pushed = manual_since(fake, before)
    # 先 POST 新内容（我的译文 upsert）→ 再 PUT 校对/选定
    kinds = [(p["method"], p["path"]) for p in pushed]
    assert ("POST", f"/v1/sources/{server_src['id']}/translations") in kinds
    put_calls = [p for p in pushed if p["method"] == "PUT" and p["path"] == f"/v1/translations/{server_tlid}"]
    assert put_calls and put_calls[-1]["body"]["proofread_content"] == "校对稿"
    assert put_calls[-1]["body"]["selected"] is True
    assert fake.translations[f"{server_src['id']}::target-1"]["content"] == "定稿"
    assert fake.translations[f"{server_src['id']}::target-1"]["proofread_content"] == "校对稿"
    assert fake.translations[f"{server_src['id']}::target-1"]["selected"] is True


def test_manual_delete_translation_endpoint(api: Asgi, app, fake: FakeMoeFlowServer):
    ctx = mirrored_project(api)
    pid, server_pid = ctx["pid"], ctx["server_pid"]
    res = api.post(f"{API}/sources/{ctx['slid1']}/translations", json={"target_id": "zh-CN", "content": "要删的"})
    tlid = res.json()["id"]
    wait_idle(api, pid)
    before = len(fake.manual_requests)
    res = api.delete(f"{API}/translations/{tlid}")
    assert res.status_code == 200, res.text
    wait_idle(api, pid)
    pushed = manual_since(fake, before)
    assert any(p["method"] == "POST" and p["body"].get("content") == "" for p in pushed), pushed
    assert fake.translations == {}


# ---------------------------------------------------------------------------
# 4. 自动化来源 / 批量不触发（只在人工来源入队）
# ---------------------------------------------------------------------------
def test_automation_source_and_header_are_not_queued(api: Asgi, app, fake: FakeMoeFlowServer):
    ctx = mirrored_project(api)
    pid = ctx["pid"]
    # 方式 A：请求头标 automation
    res = api.put(f"{API}/sources/{ctx['slid1']}", json={"content": "自动改"}, headers={"X-MoeFlow-Manual": "automation"})
    assert res.status_code == 200 and res.json()["content"] == "自动改"
    # 方式 B：query manual=0
    res = api.put(f"{API}/sources/{ctx['slid2']}", json={"content": "批量改"}, params={"manual": "0"})
    assert res.status_code == 200 and res.json()["content"] == "批量改"
    # 方式 C：query manual=0/false + header 0/false（自动化批量的 HTTP 来源约定）
    res = api.put(f"{API}/sources/{ctx['slid1']}", json={"content": "后台线程改"}, headers={"X-MoeFlow-Manual": "0"})
    assert res.status_code == 200
    res = api.put(f"{API}/sources/{ctx['slid1']}", json={"content": "后台线程改2"}, params={"manual": "false"})
    assert res.status_code == 200
    time.sleep(0.2)
    assert app.state.db.query_all("SELECT * FROM manual_sync_outbox") == []
    assert fake.manual_requests == []
    # 本地改都生效了
    assert app.state.db.query_one("SELECT content FROM source WHERE slid=?", (ctx["slid1"],))["content"] == "后台线程改2"


def test_bulk_boxes_put_and_local_sync_not_triggered(api: Asgi, app, fake: FakeMoeFlowServer):
    """P0 workspace 整页框保存（PUT /workspace/files/{fid}/boxes，自动化/批量用）不触发 manual 推送；
    随后人工的 PUT /sources/{slid}（v1compat）才入队。"""
    ctx = mirrored_project(api)
    pid = ctx["pid"]
    res = api.put(
        f"{API}/workspace/files/{ctx['fid']}/boxes",
        json={"boxes": [{**BOX_1, "content": "批量OCR结果"}, {**BOX_2, "content": "批量OCR结果2"}]},
    )
    assert res.status_code == 200, res.text
    time.sleep(0.2)
    assert app.state.db.query_all("SELECT * FROM manual_sync_outbox") == []
    assert fake.manual_requests == []

    before = len(fake.manual_requests)
    res = api.put(f"{API}/sources/{ctx['slid1']}", json={"content": "人工纠正へり"})
    assert res.status_code == 200
    wait_idle(api, pid)
    pushed = manual_since(fake, before)
    assert len(pushed) == 1 and pushed[0]["body"]["content"] == "人工纠正へり"


# ---------------------------------------------------------------------------
# 5. 去抖合并 / 失败重试 / 4xx 需确认 / 幂等
# ---------------------------------------------------------------------------
def test_debounce_coalesces_rapid_edits_same_resource(api: Asgi, app, fake: FakeMoeFlowServer):
    ctx = mirrored_project(api)
    pid = ctx["pid"]
    app.state.manual_sync.debounce_ms = 150
    before = len(fake.manual_requests)
    for i in range(5):
        res = api.put(f"{API}/sources/{ctx['slid1']}", json={"content": f"v{i}"})
        assert res.status_code == 200
    wait_idle(api, pid, timeout_s=15)
    pushed = manual_since(fake, before)
    assert len(pushed) == 1, f"同一资源的连续编辑应合并为 1 次：{[p['body'] for p in pushed]}"
    assert pushed[0]["body"]["content"] == "v4"


def test_retry_after_transient_failure_and_recover(api: Asgi, app, fake: FakeMoeFlowServer):
    ctx = mirrored_project(api)
    pid, server_pid = ctx["pid"], ctx["server_pid"]
    before = len(fake.manual_requests)
    # 前两次 500（短暂可重试），第三次成功
    server_src = server_source_by_content(fake, server_pid, BOX_1["content"])
    fake.fail_next(method="PUT", path_contains=server_src["id"], times=2, status=500)
    res = api.put(f"{API}/sources/{ctx['slid1']}", json={"content": "会重试的内容"})
    assert res.status_code == 200

    # 等到出现失败记录（pending + attempts >= 1 + last_error）
    deadline = time.monotonic() + 5
    st = None
    while time.monotonic() < deadline:
        st = api.get(f"{API}/upload/projects/{pid}/binding").json()["sync"]
        if st["pending"] and st["retries"] >= 1 and st["last_error"]:
            break
        time.sleep(0.03)
    assert st["pending"] == 1 and st["retries"] >= 1 and st["last_error"]["status"] == 500, st
    # 清退避立即重试 → 第二次仍 500 → 再清退避 → 第三次成功
    for _ in range(4):
        api.post(f"{API}/upload/projects/{pid}/manual-sync:retry")
        time.sleep(0.12)
        bind = api.get(f"{API}/upload/projects/{pid}/binding").json()
        if bind["sync"]["state"] == "idle":
            break
    bind = wait_idle(api, pid, timeout_s=8)
    assert bind["sync"]["state"] == "idle"
    # 服务端最终内容正确（幂等重放无重复）
    assert server_source_by_content(fake, server_pid, "会重试的内容")["id"] == server_src["id"]
    # 两次 500（各记一次失败 + attempts 递增）+ 一次成功：共 3 次 PUT，全部是同一内容（幂等重放）
    attempts = [p for p in manual_since(fake, before) if p["method"] == "PUT"]
    assert len(attempts) == 3, attempts
    assert [p.get("injected_status") for p in attempts] == [500, 500, None]
    # 第一次失败记录是被注入的 PUT；重试成功是正常路径 logged body。失败注入条目不带断言 content（它根本没到 handler）
    assert any((p.get("body") or {}).get("content") == "会重试的内容" for p in attempts)
    # 成功后记录在历史（include_done）：done；重试时 attempts 清零，故只断言 done 且已发送
    items = api.get(f"{API}/upload/projects/{pid}/manual-sync/items", params={"include_done": "true"}).json()["items"]
    done = [i for i in items if i["state"] == "done" and i["kind"] == "source"]
    assert done and done[0]["sent_at"], done
    assert len(done) == 1


def test_non_retryable_4xx_goes_to_needs_attention_then_manual_retry(api: Asgi, app, fake: FakeMoeFlowServer):
    ctx = mirrored_project(api)
    pid, server_pid = ctx["pid"], ctx["server_pid"]
    server_src = server_source_by_content(fake, server_pid, BOX_1["content"])
    fake.fail_next(method="PUT", path_contains=server_src["id"], times=1, status=403, body={"code": 10301, "message": "无权限"})
    res = api.put(f"{API}/sources/{ctx['slid1']}", json={"content": "权限失败"})
    assert res.status_code == 200
    deadline = time.monotonic() + 5
    st = {}
    while time.monotonic() < deadline:
        st = api.get(f"{API}/upload/projects/{pid}/binding").json()["sync"]
        if st["state"] == "needs_attention":
            break
        time.sleep(0.03)
    assert st["state"] == "needs_attention" and st["needs_attention"] == 1, st
    assert st["last_error"]["status"] == 403
    # 不会自动无限重试：等一会仍停在 needs_attention
    time.sleep(0.3)
    assert api.get(f"{API}/upload/projects/{pid}/binding").json()["sync"]["state"] == "needs_attention"
    # 人工点“重试”：这次服务端成功
    r = api.post(f"{API}/upload/projects/{pid}/manual-sync:retry")
    assert r.status_code == 200
    bind = wait_idle(api, pid, timeout_s=8)
    assert bind["sync"]["state"] == "idle"
    assert server_source_by_content(fake, server_pid, "权限失败")["id"] == server_src["id"]


# ---------------------------------------------------------------------------
# 6. 回滚 / 重新上传清理 outbox；本地新数据补齐
# ---------------------------------------------------------------------------
def test_needs_attention_row_does_not_block_later_pending_rows(api: Asgi, app, fake: FakeMoeFlowServer):
    """真机模拟发现的缺陷：needs_attention 行排在队头会挡住后面的 pending 行（worker 死锁）。
    修复后：4xx 那条留在 needs_attention，后续手动修改照常推送。"""
    ctx = mirrored_project(api)
    pid, server_pid = ctx["pid"], ctx["server_pid"]
    src1 = server_source_by_content(fake, server_pid, BOX_1["content"])
    src2 = server_source_by_content(fake, server_pid, BOX_2["content"])
    # 第 1 条：403（不可自动重试）→ needs_attention
    fake.fail_next(method="PUT", path_contains=src1["id"], times=1, status=403, body={"code": 10301, "message": "无权限"})
    res = api.put(f"{API}/sources/{ctx['slid1']}", json={"content": "被拒的改动"})
    assert res.status_code == 200
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        st = api.get(f"{API}/upload/projects/{pid}/binding").json()["sync"]
        if st["needs_attention"] == 1:
            break
        time.sleep(0.03)
    assert st["needs_attention"] == 1
    # 第 2 条：另一条 source 的人工修改 → 必须照常送达（不被队头 needs_attention 挡住）
    res = api.put(f"{API}/sources/{ctx['slid2']}", json={"content": "后续仍要同步"})
    assert res.status_code == 200
    deadline = time.monotonic() + 6
    delivered = False
    while time.monotonic() < deadline:
        if any(s.get("content") == "后续仍要同步" for s in fake.sources.values()):
            delivered = True
            break
        time.sleep(0.05)
    assert delivered, "后续 pending 行被 needs_attention 队头挡住了"
    # 那条被拒的仍是 needs_attention（不自动重试）；点重试后成功
    assert api.get(f"{API}/upload/projects/{pid}/binding").json()["sync"]["needs_attention"] == 1
    api.post(f"{API}/upload/projects/{pid}/manual-sync:retry")
    bind = wait_idle(api, pid, timeout_s=8)
    assert bind["sync"]["state"] == "idle"
    assert server_source_by_content(fake, server_pid, "被拒的改动")["id"] == src1["id"]


def test_rollback_rejected_while_local_changes_pending(api: Asgi, app, fake: FakeMoeFlowServer):
    """R32：上传后本地有改动/待同步 → 回滚隐藏且接口 409；outbox 不被丢弃。"""
    ctx = mirrored_project(api)
    pid = ctx["pid"]
    app.state.manual_sync.debounce_ms = 5000  # 故意让 worker 来不及发
    app.state.manual_sync.stop(timeout=1.0)
    # 直接入队（worker 已停，行保持 pending）
    res = api.put(f"{API}/sources/{ctx['slid1']}", json={"content": "回滚前的修改"})
    assert res.status_code == 200
    rows = app.state.db.query_all("SELECT * FROM manual_sync_outbox WHERE pid = ?", (pid,))
    assert len(rows) == 1 and rows[0]["state"] == "pending"

    # 上传后本地已修改 → 不再提供回滚（按钮隐藏 + 接口 409）
    upid = api.get(f"{API}/upload/projects/{pid}/upload").json()["journal"]["upid"]
    availability = api.get(f"{API}/upload/sessions/{upid}/rollback-availability").json()
    assert availability["available"] is False
    assert "LOCAL_SYNC_PENDING" in availability["reasons"], availability
    done = api.post(f"{API}/upload/sessions/{upid}:rollback", json={"dry_run": False})
    assert done.status_code == 409, done.text
    err = done.json()
    assert err["code"] == "ROLLBACK_LOCAL_CHANGED"
    assert "LOCAL_SYNC_PENDING" in err["reasons"], err
    # outbox 未被丢弃、绑定仍在、服务端项目仍在、没有误发人工改动请求
    rows = app.state.db.query_all("SELECT * FROM manual_sync_outbox WHERE pid = ?", (pid,))
    assert len(rows) == 1 and rows[0]["state"] == "pending", rows
    binding = api.get(f"{API}/upload/projects/{pid}/binding").json()
    assert binding["bound"] is True and binding["mode"] == "mirrored"
    assert binding["sync"]["pending"] == 1 and binding["sync"]["state"] == "syncing"
    assert ctx["server_pid"] in fake.projects
    assert fake.manual_requests == []


def test_reupload_after_clean_rollback_supersedes_pending_and_rebinds(
    api: Asgi, app, fake: FakeMoeFlowServer
):
    """无本地改动时可回滚；回滚后遗留的 pending 手动行由下一次整包重传 supersede（旧路径/竞态）。"""
    ctx = mirrored_project(api)
    pid = ctx["pid"]
    app.state.manual_sync.stop(timeout=1.0)  # 不让 worker 发

    # 无本地改动 → 回滚正常；绑定解绑
    upid = api.get(f"{API}/upload/projects/{pid}/upload").json()["journal"]["upid"]
    assert api.post(f"{API}/upload/sessions/{upid}:rollback", json={"dry_run": False}).status_code == 200
    # 模拟回滚后/重传前遗留的 pending 手动行（旧版本或竞态）
    now = app.state.upload_manager._now()
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO manual_sync_outbox(pid, kind, ref, payload_json, state, attempts, "
            "push_attempts, next_retry_at, created_at, updated_at) "
            "VALUES (?, 'source', ?, '{}', 'pending', 0, 0, 0, ?, ?)",
            (pid, ctx["slid1"], now, now),
        )

    # 回滚后重新整包上传：绑定重建 + 旧 pending 手动行被 superseded
    final2 = upload_project(api, pid)
    assert final2["server"]["project_id"] != ctx["server_pid"]
    states = {r["state"] for r in app.state.db.query_all("SELECT state FROM manual_sync_outbox WHERE pid = ?", (pid,))}
    assert states <= {"discarded", "done"}, states
    binding = api.get(f"{API}/upload/projects/{pid}/binding").json()
    assert binding["bound"] is True and binding["server_project_id"] == final2["server"]["project_id"]
    # 整包带上去了本地内容
    server_source_by_content(fake, final2["server"]["project_id"], BOX_1["content"])


# ---------------------------------------------------------------------------
# 7. 其它人工编辑：项目改名 / 新增目标语言 / 校对通过 / typeset / 字体
# ---------------------------------------------------------------------------
def test_project_rename_and_create_target_push(api: Asgi, app, fake: FakeMoeFlowServer):
    ctx = mirrored_project(api)
    pid, server_pid = ctx["pid"], ctx["server_pid"]
    before = len(fake.manual_requests)
    res = api.put(f"{API}/projects/{pid}", json={"name": "改名后的项目", "intro": "简介"})
    assert res.status_code == 200, res.text
    wait_idle(api, pid)
    pushed = manual_since(fake, before)
    assert len(pushed) == 1 and pushed[0]["method"] == "PUT" and pushed[0]["path"] == f"/v1/projects/{server_pid}"
    assert pushed[0]["body"] == {"name": "改名后的项目", "intro": "简介"}
    assert fake.projects[server_pid]["name"] == "改名后的项目"

    before2 = len(fake.manual_requests)
    res = api.post(f"{API}/projects/{pid}/targets", json={"language": "en"})
    assert res.status_code == 200, res.text
    wait_idle(api, pid)
    pushed2 = manual_since(fake, before2)
    assert len(pushed2) == 1 and pushed2[0]["method"] == "POST" and pushed2[0]["path"] == f"/v1/projects/{server_pid}/targets"
    assert pushed2[0]["body"] == {"language": "en"}
    assert any(t["language"]["code"] == "en" for t in fake.projects[server_pid]["targets"])


def test_approve_translations_pushes_proofread(api: Asgi, app, fake: FakeMoeFlowServer):
    ctx = mirrored_project(api)
    pid, server_pid = ctx["pid"], ctx["server_pid"]
    res = api.post(f"{API}/sources/{ctx['slid1']}/translations", json={"target_id": "zh-CN", "content": "待确认译文"})
    assert res.status_code == 200
    wait_idle(api, pid)
    server_src = server_source_by_content(fake, server_pid, BOX_1["content"])
    server_key = f"{server_src['id']}::target-1"
    assert fake.translations[server_key]["content"] == "待确认译文"

    # 人工「通过」→ 本地 proofread=content、selected=1 → 推送 PUT /v1/translations/<id>
    before = len(fake.manual_requests)
    res = api.post(f"{API}/files/{ctx['fid']}/translations:approve", json={"target_id": "zh-CN", "source_ids": [ctx["slid1"]]})
    assert res.status_code == 200 and res.json()["approved"] == 1, res.text
    wait_idle(api, pid)
    pushed = manual_since(fake, before)
    puts = [p for p in pushed if p["method"] == "PUT" and p["path"].startswith("/v1/translations/")]
    assert puts and puts[-1]["body"].get("proofread_content") == "待确认译文" and puts[-1]["body"].get("selected") is True, pushed
    assert fake.translations[server_key]["proofread_content"] == "待确认译文"
    assert fake.translations[server_key]["selected"] is True


def test_manual_typeset_font_choice_push(api: Asgi, app, fake: FakeMoeFlowServer):
    from font_fake_server import FontFakeMixin

    ff = fake.enable_fonts(FontFakeMixin())
    fake.typeset = ff.typeset
    ctx = mirrored_project(api)
    pid, server_pid = ctx["pid"], ctx["server_pid"]
    # 本地 PUT typeset-fonts（人工嵌字选择：原文/替换字体、字重、manual…）
    res = api.put(
        f"{API}/projects/{pid}/typeset-fonts",
        json={
            "target_id": "zh-CN",
            "items": [
                {
                    "source_id": ctx["slid1"],
                    "original_text": BOX_1["content"],
                    "original_family_key": "1|g-otfantiquestd|n",
                    "original_auto": True,
                    "weight": "M",
                    "replacement_family_key": "2|masirotake|n",
                    "replacement_weight": "B",
                    "replacement_manual": True,
                },
                {"source_id": ctx["slid2"], "original_text": BOX_2["content"], "original_family_key": "1|g-otfjoshingopron|n", "weight": "M"},
            ],
        },
    )
    assert res.status_code == 200, res.text
    wait_idle(api, pid)
    server_src1 = server_source_by_content(fake, server_pid, BOX_1["content"])
    rows = [r for r in fake.typeset.values() if r["target_id"] == "target-1"]
    assert len(rows) == 2, fake.typeset
    r1 = next(r for r in rows if r["source_id"] == server_src1["id"])
    assert r1["original_family_key"] == "1|g-otfantiquestd|n"
    assert r1["replacement_family_key"] == "2|masirotake|n"
    assert r1["replacement_weight"] == "B" and r1["replacement_manual"] is True and r1["original_auto"] is True
    # 清除（全默认空 choice）→ 服务端行被删
    res = api.put(f"{API}/projects/{pid}/typeset-fonts", json={"target_id": "zh-CN", "items": [{"source_id": ctx["slid1"]}]})
    assert res.status_code == 200
    wait_idle(api, pid)
    assert not any(r["source_id"] == server_src1["id"] for r in fake.typeset.values())


def test_manual_font_meta_edit_pushed_only_when_mapped(api: Asgi, app, fake: FakeMoeFlowServer):
    """字体库手动改 taxonomy（假名专用 5）→ 若字体已随上传映射到服务端，则推 PUT /v1/teams/<tid>/fonts/<id>。"""
    from font_fake_server import FontFakeMixin

    ff = fake.enable_fonts(FontFakeMixin())
    ctx = mirrored_project(api)
    # 不整包上传字体 → 未映射 → 手动改字体不入队
    ts = 1_700_000_000_000
    fiid = "fi_01MANUALFONTKANA0000000001"
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO font_identity(fiid, team_id, kind, target_language, family, family_key, taxonomy, kana_class, "
            "script_scope, weights_json, weight_key, source, status, created_at, updated_at) "
            "VALUES (?, 'local-team', 1, '', 'A-OTF Antique Std', 'a-otfantiquestd', 0, 0, 0, '[\"M\"]', 'M', 2, 1, ?, ?)",
            (fiid, ts, ts),
        )
    res = api.put(f"{API}/teams/local-team/fonts/{fiid}", json={"taxonomy": 5})
    assert res.status_code == 200, res.text
    assert res.json()["font"]["script_scope"] == 1
    time.sleep(0.2)
    assert ff.fonts == {} and fake.manual_requests == []

    # 模拟整包上传过并映射到 server font id（journal.fonts.fonts[fiid].server_id）
    journal_path = Path(app.state.settings.data_dir) / "projects" / ctx["pid"] / "upload_journal.json"
    import json as _json

    journal = _json.loads(journal_path.read_text(encoding="utf-8"))
    fake_font = {"id": "font-server-1", "team": "team-1", "kind": 1, "family": "A-OTF Antique Std", "family_key": "a-otfantiquestd", "taxonomy": 0, "script_scope": 0}
    ff.fonts["font-server-1"] = dict(fake_font)
    journal.setdefault("fonts", {}).setdefault("fonts", {})[fiid] = {"state": "done", "server_id": "font-server-1"}
    journal_path.write_text(_json.dumps(journal, ensure_ascii=False), encoding="utf-8")

    res = api.put(f"{API}/teams/local-team/fonts/{fiid}", json={"taxonomy": 5, "kana_class": 2})
    assert res.status_code == 200
    # 等待 worker 推送（font outbox 的 pid 是 journal 的 pid → 用 binding 等待 idle）
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        sent = [c for c in ff.calls if c[0] == "PUT" and c[1] == "/v1/teams/team-1/fonts/font-server-1"]
        if sent and ff.fonts["font-server-1"].get("taxonomy") == 5:
            break
        time.sleep(0.03)
    sent = [c for c in ff.calls if c[0] == "PUT" and c[1] == "/v1/teams/team-1/fonts/font-server-1"]
    assert sent, ff.calls
    assert ff.fonts["font-server-1"]["taxonomy"] == 5
    assert ff.fonts["font-server-1"]["kana_class"] == 2
    # 只推人工改动的字段：taxonomy=5 → 服务端联动 script_scope=1（不被本地旧 0 覆盖）
    assert ff.fonts["font-server-1"]["script_scope"] == 1


def test_manual_sync_reports_error_and_no_outbox_when_unbound(api: Asgi, app, fake: FakeMoeFlowServer):
    """已绑定项目在服务端不可达时：本地编辑照常成功，outbox 记录可重试错误。"""
    ctx = mirrored_project(api)
    pid, server_pid = ctx["pid"], ctx["server_pid"]
    server_src = server_source_by_content(fake, server_pid, BOX_1["content"])
    fake.fail_next(method="PUT", path_contains=server_src["id"], times=1, status=503, body={"code": 0, "message": "暂时不可用"})
    res = api.put(f"{API}/sources/{ctx['slid1']}", json={"content": "网络波动"})
    assert res.status_code == 200
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        items = api.get(f"{API}/upload/projects/{pid}/manual-sync/items").json()["items"]
        if items and items[0]["last_error"]:
            break
        time.sleep(0.03)
    items = api.get(f"{API}/upload/projects/{pid}/manual-sync/items").json()["items"]
    assert items and items[0]["kind"] == "source" and items[0]["attempts"] >= 1
    assert items[0]["last_error"]["status"] == 503
    # 清退避重试后成功
    api.post(f"{API}/upload/projects/{pid}/manual-sync:retry")
    wait_idle(api, pid)
    assert server_source_by_content(fake, server_pid, "网络波动")


def test_binding_endpoint_404_for_unknown_project(api: Asgi):
    assert api.get(f"{API}/upload/projects/p_nope/binding").status_code == 404


def test_manual_sync_pure_manager_dequeue_on_automation_source(tmp_path: Path, fake: FakeMoeFlowServer):
    """直接测 Manager.enqueue 的来源过滤（不经过 HTTP）。"""
    from moeflow_client.db import Database

    db = Database(tmp_path / "t.db")
    ts = 1_700_000_000_000
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid,name,source_language,target_languages_json,mode,sid,created_at,updated_at) "
            "VALUES ('p1','x','ja','[]','mirrored','srv1',?,?)",
            (ts, ts),
        )
    mgr = ManualSyncManager(db=db, data_dir=tmp_path, server=ServerConfig(url="http://127.0.0.1:5000", token="test-token"), transport=fake.transport)
    assert mgr.enqueue("p1", "source", "s_1", {"content": "a"}, source="automation") is None
    assert mgr.enqueue("p1", "source", "s_1", {"content": "a"}, source="bulk") is None
    assert mgr.enqueue("p1", "source", "s_1", {"content": "a"}, source="ocr") is None
    assert mgr.enqueue("p1", "source", "s_1", {"content": "a"}, source=None) is not None
    # 去抖合并：同 (pid,kind,ref) 再次入队 → 同一行，payload 覆盖
    outbox_id = mgr.enqueue("p1", "source", "s_1", {"content": "b"})
    rows = db.query_all("SELECT * FROM manual_sync_outbox")
    assert len(rows) == 1 and rows[0]["id"] == outbox_id
    assert '"content": "b"' in rows[0]["payload_json"]
    # 绑定解除后：enqueue 直接忽略
    with db.transaction() as conn:
        conn.execute("UPDATE project SET mode='local_only', sid=NULL WHERE pid='p1'")
    assert mgr.enqueue("p1", "source", "s_1", {"content": "c"}) is None
    rows = db.query_all("SELECT * FROM manual_sync_outbox")
    assert len(rows) == 1
