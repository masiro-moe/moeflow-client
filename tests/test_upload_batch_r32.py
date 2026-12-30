"""R32 上传提速：批量原文/译文、按需清理、有限并发、旧服务端回退。

守护点：
1. 首次上传走 `sources:batch` / `translations:batch`，每条 ≤500、带导入头，
   不再逐框 POST+PUT、不再每页 list+delete；
2. `proofread_content` / `selected` 只在本机有值时随批量请求提交（缺省不改）；
3. 返回 id 按同序/按 source_id 回填本地 `source.sid` / `translation.sid`；
4. 批量原文「已提交但响应丢失」→ 重试先用骨架（含空内容）清空该页再重建，不重复；
5. 批量译文已提交但响应丢失 → 幂等 upsert 重试，不重复；
6. 旧服务端 404/405 → 回退逐条，且 PUT 译文带 `X-MoeFlow-Import`（guard_hash 修复）；
7. 逐页图片有界并发（≤3），且全部完成后页序/数据正确。
"""

from __future__ import annotations

import asyncio
import io
import json
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client.app import create_app
from moeflow_client.upload import server as server_mod
from moeflow_client.upload.orchestrator import FILE_UPLOAD_CONCURRENCY, BATCH_SOURCE_LIMIT

from fake_server import FakeMoeFlowServer

API = "/local/v1"
TERMINAL = {"succeeded", "failed", "rolled_back"}


class Asgi:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        async def _run():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(_run())

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", path, **kwargs)


def make_png(seed: int = 0, size: int = 24) -> bytes:
    buf = io.BytesIO()
    pixels = bytes(((seed * 37 + x * 11 + y * 7) % 256) for y in range(size) for x in range(size) for _ in range(3))
    Image.frombytes("RGB", (size, size), pixels).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def fake() -> FakeMoeFlowServer:
    return FakeMoeFlowServer(token="test-token")


def _app(tmp_path: Path, fake: FakeMoeFlowServer, transport: httpx.BaseTransport | None = None):
    return create_app(
        data_dir=tmp_path / "MoeFlow",
        server_url="http://127.0.0.1:5000",
        server_token="test-token",
        proxy_transport=fake.transport,
        upload_transport=transport or fake.transport,
    )


@pytest.fixture
def app(tmp_path: Path, fake: FakeMoeFlowServer):
    application = _app(tmp_path, fake)
    yield application
    asyncio.run(application.state.proxy_client.aclose())
    application.state.db.close()


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


def make_project(api: Asgi, *, targets: list[str] | None = None) -> str:
    res = api.post(
        f"{API}/workspace/projects",
        json={"name": "R32 批量上传", "source_language": "ja", "target_languages": targets or ["zh-CN"]},
    )
    assert res.status_code == 201, res.text
    return res.json()["pid"]


def import_pages(api: Asgi, pid: str, names: list[str]) -> list[dict]:
    files = [("files", (name, make_png(index + 1), "image/png")) for index, name in enumerate(names)]
    res = api.post(f"{API}/workspace/projects/{pid}/files", files=files)
    assert res.status_code == 200, res.text
    return res.json()["added"]


def save_boxes(api: Asgi, fid: str, boxes: list[dict]) -> list[dict]:
    res = api.put(f"{API}/workspace/files/{fid}/boxes", json={"boxes": boxes})
    assert res.status_code == 200, res.text
    return res.json()["boxes"]


def put_translation(api: Asgi, slid: str, *, content: str, proofread: str | None = None, selected: bool | None = None) -> dict:
    body: dict = {"target_language": "zh-CN", "content": content}
    if proofread is not None:
        body["proofread_content"] = proofread
    if selected is not None:
        body["selected"] = selected
    res = api.put(f"{API}/workspace/sources/{slid}/translations", json=body)
    assert res.status_code == 200, res.text
    return res.json()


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
        res = api.get(f"{API}/upload/sessions/{upid}")
        assert res.status_code == 200, res.text
        body = res.json()
        if body["journal"]["state"] in TERMINAL and not body["running"]:
            return body["journal"]
        time.sleep(0.02)
    raise AssertionError(f"上传会话 {upid} 在 {timeout_s}s 内没有到终态")


def upload(api: Asgi, pid: str) -> dict:
    journal = new_session(api, pid)
    start(api, journal["upid"])
    return wait_terminal(api, journal["upid"])


def requests_matching(fake: FakeMoeFlowServer, *, method: str | None = None, contains: str = "") -> list[httpx.Request]:
    return [
        r
        for r in fake.requests
        if (method is None or r.method == method) and contains in r.url.path
    ]


BOX_A = {"vertices": [0.10, 0.10, 0.50, 0.10, 0.50, 0.30, 0.10, 0.30], "content": "原文A"}
BOX_B = {"vertices": [0.20, 0.60, 0.80, 0.60, 0.80, 0.90, 0.20, 0.90], "content": "原文B"}
BOX_EMPTY = {"vertices": [0.05, 0.05, 0.35, 0.05, 0.35, 0.20, 0.05, 0.20], "content": ""}


# ---------------------------------------------------------------------------
# 1. 首次上传：批量请求形状 / 无清理 / 校对选定 / id 回填
# ---------------------------------------------------------------------------
def test_first_upload_uses_batches_and_skips_remote_cleanup(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    pages = import_pages(api, pid, ["p001.png", "p002.png"])
    boxes1 = save_boxes(api, pages[0]["fid"], [BOX_A, BOX_B])
    boxes2 = save_boxes(api, pages[1]["fid"], [BOX_A])
    put_translation(
        api, boxes1[0]["slid"], content="译文A", proofread="译文A（校）", selected=True
    )
    put_translation(api, boxes1[1]["slid"], content="译文B")
    put_translation(api, boxes2[0]["slid"], content="译文C", proofread="译文C（校）")

    final = upload(api, pid)
    assert final["state"] == "succeeded", final.get("last_error")
    session_id = final["server"]["session_id"]
    server_pid = final["server"]["project_id"]
    server_files = fake.project_files(server_pid)
    assert [f["name"] for f in server_files] == ["p001.png", "p002.png"]

    # -- 原文：一页一个 batch，不再逐条 POST + PUT，也不清空 -----------------
    source_batches = requests_matching(fake, method="POST", contains="/sources:batch")
    assert len(source_batches) == 2
    assert all(r.headers.get("X-MoeFlow-Import") == session_id for r in source_batches)
    by_path = {r.url.path: json.loads(r.content)["sources"] for r in source_batches}
    page1_payload = by_path[f"/v1/files/{server_files[0]['id']}/sources:batch"]
    assert [item["rank"] for item in page1_payload] == [0, 1]
    assert [item["content"] for item in page1_payload] == ["原文A", "原文B"]
    assert page1_payload[0]["vertices"] == BOX_A["vertices"]
    assert page1_payload[1]["vertices"] == BOX_B["vertices"]
    assert all("vertices" in item and "position_type" in item for item in page1_payload)

    legacy_source_posts = [
        r for r in fake.requests if r.method == "POST" and r.url.path.endswith("/sources")
    ]
    assert legacy_source_posts == []
    assert requests_matching(fake, method="PUT", contains="/v1/sources/") == []
    assert requests_matching(fake, method="DELETE", contains="/v1/sources/") == []
    # 首次上传不做每页 GET sources 清理
    source_lists = [
        r
        for r in fake.requests
        if r.method == "GET" and r.url.path.startswith("/v1/files/") and r.url.path.endswith("/sources")
    ]
    assert source_lists == []

    # -- 译文：一页一个 batch，proofread/selected 只在有值时带 -----------------
    translation_batches = requests_matching(fake, method="POST", contains="/translations:batch")
    assert len(translation_batches) == 2
    assert all(r.headers.get("X-MoeFlow-Import") == session_id for r in translation_batches)
    tr_payloads = {r.url.path: json.loads(r.content) for r in translation_batches}
    page1_translations = tr_payloads[f"/v1/files/{server_files[0]['id']}/translations:batch"]
    assert page1_translations["target_id"] == "target-1"
    entries = page1_translations["translations"]
    assert [e["source_id"] for e in entries] == [s["id"] for s in fake.file_sources(server_files[0]["id"])]
    assert entries[0]["content"] == "译文A"
    assert entries[0]["proofread_content"] == "译文A（校）"
    assert entries[0]["selected"] is True
    assert entries[1] == {"source_id": entries[1]["source_id"], "content": "译文B"}
    page2_entry = tr_payloads[f"/v1/files/{server_files[1]['id']}/translations:batch"]["translations"][0]
    assert page2_entry["proofread_content"] == "译文C（校）"
    assert "selected" not in page2_entry
    assert [
        r for r in fake.requests if r.method == "POST" and r.url.path.endswith("/translations")
    ] == []
    assert requests_matching(fake, method="PUT", contains="/v1/translations/") == []

    # -- 假服务端落库与本地回填 ---------------------------------------------
    tr_page1 = {t["source_id"]: t for t in fake.translations.values()}
    assert tr_page1[entries[0]["source_id"]]["proofread_content"] == "译文A（校）"
    assert tr_page1[entries[0]["source_id"]]["selected"] is True
    assert tr_page1[entries[1]["source_id"]].get("proofread_content", "") == ""
    assert not tr_page1[entries[1]["source_id"]].get("selected")

    db = app.state.db
    src_rows = db.query_all("SELECT slid, sid FROM source WHERE fid IN (?, ?)", (pages[0]["fid"], pages[1]["fid"]))
    assert all(row["sid"] for row in src_rows) and len(src_rows) == 3
    tr_rows = db.query_all("SELECT slid, sid FROM translation")
    assert len(tr_rows) == 3 and all(row["sid"] for row in tr_rows)
    assert {row["sid"] for row in tr_rows} == {t["id"] for t in fake.translations.values()}
    assert final["sources"][pages[0]["fid"]]["state"] == "done"
    assert final["translations"][pages[0]["fid"]]["zh-CN"]["state"] == "done"
    assert final["translations"][pages[0]["fid"]]["zh-CN"].get("proofread_updated") == 1


# ---------------------------------------------------------------------------
# 2. 超过 500 条：分批 + 顺序回填
# ---------------------------------------------------------------------------
def test_batch_chunks_at_500_and_backfills_ids_in_order(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    page = import_pages(api, pid, ["big.png"])[0]
    total = BATCH_SOURCE_LIMIT + 1  # 501
    boxes = [
        {
            "vertices": [0.05, 0.05, 0.45, 0.05, 0.45, 0.12, 0.05, 0.12],
            "content": f"原文{i:04d}",
        }
        for i in range(total)
    ]
    saved = save_boxes(api, page["fid"], boxes)
    assert len(saved) == total
    ts = int(time.time() * 1000)
    with app.state.db.transaction() as conn:
        conn.executemany(
            "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) "
            "VALUES (?, NULL, ?, 'zh-CN', ?, ?, ?, ?, 1)",
            [
                (
                    f"t_batch_{i:04d}",
                    saved[i]["slid"],
                    f"译文{i:04d}",
                    f"校{i:04d}" if i % 7 == 0 else "",
                    1 if i % 11 == 0 else 0,
                    ts + i,
                )
                for i in range(total)
            ],
        )

    final = upload(api, pid)
    assert final["state"] == "succeeded", final.get("last_error")
    server_file = fake.project_files(final["server"]["project_id"])[0]

    source_batches = requests_matching(fake, method="POST", contains="/sources:batch")
    assert [len(json.loads(r.content)["sources"]) for r in source_batches] == [500, 1]
    translation_batches = requests_matching(fake, method="POST", contains="/translations:batch")
    assert [len(json.loads(r.content)["translations"]) for r in translation_batches] == [500, 1]
    assert len(fake.file_sources(server_file["id"])) == total
    assert len(fake.translations) == total

    # 同序回填：本地 rank 0..500 的 sid 与假服务端 rank 顺序一致
    db = app.state.db
    local_sources = db.query_all(
        "SELECT slid, sid FROM source WHERE fid = ? ORDER BY rank", (page["fid"],)
    )
    remote_sources = sorted(fake.file_sources(server_file["id"]), key=lambda s: s["rank"])
    assert [row["sid"] for row in local_sources] == [s["id"] for s in remote_sources]
    assert [s["content"] for s in remote_sources] == [f"原文{i:04d}" for i in range(total)]
    assert final["sources"][page["fid"]]["count"] == total

    local_translations = db.query_all(
        "SELECT slid, sid, content, proofread_content, selected FROM translation ORDER BY slid"
    )
    assert len(local_translations) == total and all(row["sid"] for row in local_translations)
    remote_by_source = {t["source_id"]: t for t in fake.translations.values()}
    for row in local_translations:
        assert row["sid"] in {t["id"] for t in remote_by_source.values()}
    selected_remote = sum(1 for t in remote_by_source.values() if t.get("selected"))
    proofread_remote = sum(1 for t in remote_by_source.values() if (t.get("proofread_content") or ""))
    assert selected_remote == sum(1 for i in range(total) if i % 11 == 0)
    assert proofread_remote == sum(1 for i in range(total) if i % 7 == 0)
    assert final["translations"][page["fid"]]["zh-CN"]["count"] == total


# ---------------------------------------------------------------------------
# 3. 批量原文响应丢失（服务端已提交）→ 重试先清空（含空内容）再重建
# ---------------------------------------------------------------------------
def test_sources_retry_after_lost_response_cleans_page_including_empty(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    page = import_pages(api, pid, ["p001.png"])[0]
    save_boxes(api, page["fid"], [BOX_A, BOX_EMPTY, BOX_B])

    journal = new_session(api, pid)
    upid = journal["upid"]
    # 服务端照常写入（3 条原文），但响应被换成 500 → 客户端只知道"可能成了"
    fake.fail_next(method="POST", path_contains="/sources:batch", times=1, status=500, after_commit=True)
    start(api, upid)
    failed = wait_terminal(api, upid)
    assert failed["state"] == "failed" and failed["stage"] == "sources"
    assert failed["sources"][page["fid"]]["state"] == "running"
    server_pid = failed["server"]["project_id"]
    server_file_id = fake.project_files(server_pid)[0]["id"]
    assert len(fake.file_sources(server_file_id)) == 3, "假服务端应已提交整批（含空内容）"

    before = len(fake.requests)
    start(api, upid)
    final = wait_terminal(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")
    retry_requests = fake.requests[before:]

    # 重试先拿骨架（不带 target_id、包含空内容）再逐个 DELETE，最后才重建
    skeleton = [
        r
        for r in retry_requests
        if r.method == "GET" and r.url.path == f"/v1/files/{server_file_id}/sources"
    ]
    assert len(skeleton) == 1
    assert skeleton[0].url.params.get("include_empty_content") == "true"
    assert "target_id" not in skeleton[0].url.params
    deletes = [r for r in retry_requests if r.method == "DELETE" and r.url.path.startswith("/v1/sources/")]
    assert len(deletes) == 3, "空内容原文也必须被清掉（否则会残留重复）"
    assert all(r.headers.get("X-MoeFlow-Import") == final["server"]["session_id"] for r in deletes)
    batch = [r for r in retry_requests if r.method == "POST" and r.url.path.endswith("/sources:batch")]
    assert len(batch) == 1

    # 重试后该页恰好 3 条（无重复/无半成品残留），vertices 与内容正确
    sources = fake.file_sources(server_file_id)
    assert len(sources) == 3, [(s["rank"], s["content"]) for s in sources]
    by_content = {s["content"]: s for s in sources}
    assert by_content["原文A"]["vertices"] == BOX_A["vertices"]
    assert by_content["原文B"]["vertices"] == BOX_B["vertices"]
    assert by_content[""]["vertices"] == BOX_EMPTY["vertices"]
    assert sorted(s["rank"] for s in sources) == [0, 1, 2]
    local_sids = {
        row["slid"]: row["sid"]
        for row in app.state.db.query_all("SELECT slid, sid FROM source WHERE fid = ?", (page["fid"],))
    }
    assert set(local_sids.values()) == {s["id"] for s in sources}


# ---------------------------------------------------------------------------
# 4. 批量译文响应丢失（服务端已 upsert）→ 幂等重试，不重复
# ---------------------------------------------------------------------------
def test_translations_retry_after_lost_response_is_idempotent(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    page = import_pages(api, pid, ["p001.png"])[0]
    boxes = save_boxes(api, page["fid"], [BOX_A, BOX_B])
    put_translation(api, boxes[0]["slid"], content="译文A", proofread="译文A（校）", selected=True)
    put_translation(api, boxes[1]["slid"], content="译文B")

    journal = new_session(api, pid)
    upid = journal["upid"]
    fake.fail_next(
        method="POST", path_contains="/translations:batch", times=1, status=500, after_commit=True
    )
    start(api, upid)
    failed = wait_terminal(api, upid)
    assert failed["state"] == "failed" and failed["stage"] == "translations"
    assert failed["translations"][page["fid"]]["zh-CN"]["state"] == "running"
    assert len(fake.translations) == 2, "假服务端应已写入（响应丢了）"
    server_file_id = fake.project_files(failed["server"]["project_id"])[0]["id"]

    before = len(fake.requests)
    start(api, upid)
    final = wait_terminal(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")
    retry_requests = fake.requests[before:]
    batches = [r for r in retry_requests if r.method == "POST" and r.url.path.endswith("/translations:batch")]
    assert len(batches) == 1, "译文 batch 幂等，直接重放即可"
    assert [r for r in retry_requests if r.method == "DELETE"] == []
    assert len(fake.translations) == 2, "重试不能产生重复译文"
    targets = {s["id"]: s["content"] for s in fake.file_sources(server_file_id)}
    translationized = {targets[t["source_id"]]: t for t in fake.translations.values()}
    assert translationized["原文A"]["content"] == "译文A"
    assert translationized["原文A"]["proofread_content"] == "译文A（校）"
    assert translationized["原文A"]["selected"] is True
    assert translationized["原文B"]["content"] == "译文B"
    assert not translationized["原文B"].get("selected")

    tr_rows = app.state.db.query_all("SELECT slid, sid, content FROM translation")
    assert len(tr_rows) == 2 and all(row["sid"] for row in tr_rows)
    assert {row["sid"] for row in tr_rows} == {t["id"] for t in fake.translations.values()}
    assert final["translations"][page["fid"]]["zh-CN"].get("proofread_updated") == 1


# ---------------------------------------------------------------------------
# 5. 旧服务端：无批量接口 → 逐条回退；PUT 译文也带导入头
# ---------------------------------------------------------------------------
class NoBatchTransport(httpx.BaseTransport):
    def __init__(self, fake: FakeMoeFlowServer):
        self.fake = fake
        self.batch_requests: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.read()  # 手动转发到 FakeMoeFlowServer.handle 前先读出请求体
        if ":batch" in request.url.path:
            self.batch_requests.append(request)
            return httpx.Response(404, json={"code": 40400, "message": "old server has no batch route"})
        return self.fake.handle(request)


def test_old_server_falls_back_to_single_endpoints_with_import_header(tmp_path: Path, fake: FakeMoeFlowServer):
    transport = NoBatchTransport(fake)
    app = _app(tmp_path, fake, transport=transport)
    api = Asgi(app)
    try:
        pid = make_project(api)
        page = import_pages(api, pid, ["p001.png"])[0]
        boxes = save_boxes(api, page["fid"], [BOX_A, BOX_B])
        put_translation(api, boxes[0]["slid"], content="译文A", proofread="译文A（校）", selected=True)
        put_translation(api, boxes[1]["slid"], content="译文B")

        final = upload(api, pid)
        assert final["state"] == "succeeded", final.get("last_error")
        session_id = final["server"]["session_id"]
        assert [f["name"] for f in fake.project_files(final["server"]["project_id"])] == ["p001.png"]

        batch_attempts = transport.batch_requests
        # 批量失败后不再对同一阶段重复试探：原文 1 次、译文 1 次
        assert len(batch_attempts) == 2
        assert all(r.headers.get("X-MoeFlow-Import") == session_id for r in batch_attempts)
        # 原文回退：逐条 POST + PUT vertices
        source_posts = [r for r in fake.requests if r.method == "POST" and r.url.path.endswith("/sources")]
        assert len(source_posts) == 2
        source_puts = [r for r in fake.requests if r.method == "PUT" and r.url.path.startswith("/v1/sources/")]
        assert len(source_puts) == 2
        assert all(r.headers.get("X-MoeFlow-Import") == session_id for r in source_posts + source_puts)
        # 译文回退：逐条 POST + 有校对/选定时 PUT（PUT 必须带导入头 → 服务端重算 guard_hash）
        trans_posts = [r for r in fake.requests if r.method == "POST" and r.url.path.endswith("/translations")]
        assert len(trans_posts) == 2
        trans_puts = [r for r in fake.requests if r.method == "PUT" and r.url.path.startswith("/v1/translations/")]
        assert len(trans_puts) == 1
        assert trans_puts[0].headers.get("X-MoeFlow-Import") == session_id
        put_body = json.loads(trans_puts[0].content)
        assert put_body == {"proofread_content": "译文A（校）", "selected": True}
        assert all(r.headers.get("X-MoeFlow-Import") == session_id for r in trans_posts)

        tr_by_content = {t["content"]: t for t in fake.translations.values()}
        assert tr_by_content["译文A"]["proofread_content"] == "译文A（校）"
        assert tr_by_content["译文A"]["selected"] is True
        assert tr_by_content["译文B"].get("proofread_content", "") == ""
        rows = app.state.db.query_all("SELECT sid FROM source")
        assert all(row["sid"] for row in rows)
        tr_rows = app.state.db.query_all("SELECT sid FROM translation")
        assert all(row["sid"] for row in tr_rows)
    finally:
        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()


# ---------------------------------------------------------------------------
# 6. 逐页图片：有限并发（≤3）且上传完整
# ---------------------------------------------------------------------------
def test_file_uploads_are_bounded_concurrent(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    pages = import_pages(api, pid, [f"p{i:03d}.png" for i in range(1, 7)])
    for page in pages:
        save_boxes(api, page["fid"], [BOX_A])
    fake.upload_delay_s = 0.06

    final = upload(api, pid)
    assert final["state"] == "succeeded", final.get("last_error")
    assert final["progress"]["files_done"] == 6
    # 连接并发确实发生，但不超过上限
    assert 2 <= fake.max_concurrent_uploads <= FILE_UPLOAD_CONCURRENCY
    assert [f["name"] for f in fake.project_files(final["server"]["project_id"])] == [
        f"p{i:03d}.png" for i in range(1, 7)
    ]
    # 每页恰好上传一次，且本地 sid 全部回填
    assert sorted(fake.upload_attempts) == sorted(f"p{i:03d}.png" for i in range(1, 7))
    file_rows = app.state.db.query_all("SELECT sid FROM file WHERE pid = ?", (pid,))
    assert len(file_rows) == 6 and all(row["sid"] for row in file_rows)
    assert all(item["state"] == "done" for item in final["files"].values())


# ---------------------------------------------------------------------------
# 7. 代理：默认直连不读系统代理；显式 env 才启用（带 NO_PROXY 绕过）
# ---------------------------------------------------------------------------
def test_server_proxy_is_opt_in_and_respects_no_proxy(monkeypatch):
    for name in (
        "MOEFLOW_SERVER_PROXY",
        "MOEFLOW_SERVER_USE_ENV_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "NO_PROXY",
        "no_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    assert server_mod._resolve_server_proxy("https://mfapi.masiro.me") is None

    # 显式代理优先，不受开关影响
    monkeypatch.setenv("MOEFLOW_SERVER_PROXY", "http://127.0.0.1:7890")
    assert server_mod._resolve_server_proxy("https://mfapi.masiro.me") == "http://127.0.0.1:7890"
    # 本地回环 / 非 http(s) 代理不启用
    assert server_mod._resolve_server_proxy("http://localhost:5000") is None
    monkeypatch.setenv("MOEFLOW_SERVER_PROXY", "socks5://127.0.0.1:7890")
    assert server_mod._resolve_server_proxy("https://mfapi.masiro.me") is None
    monkeypatch.delenv("MOEFLOW_SERVER_PROXY")

    # 跟随系统代理必须显式开启（默认不读 HTTPS_PROXY）
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
    assert server_mod._resolve_server_proxy("https://mfapi.masiro.me") is None
    monkeypatch.setenv("MOEFLOW_SERVER_USE_ENV_PROXY", "1")
    assert server_mod._resolve_server_proxy("https://mfapi.masiro.me") == "http://127.0.0.1:7890"
    assert server_mod._resolve_server_proxy("http://localhost:5000") is None
    # NO_PROXY 支持精确主机 / 后缀（.example.com 与 example.com 同义）/ 通配
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,::1,[::1],.masiro.me")
    assert server_mod._resolve_server_proxy("https://mfapi.masiro.me") is None
    monkeypatch.setenv("NO_PROXY", "*.masiro.me")
    assert server_mod._resolve_server_proxy("https://mfapi.masiro.me") is None
    monkeypatch.setenv("NO_PROXY", "*")
    assert server_mod._resolve_server_proxy("https://mfapi.masiro.me") is None
    monkeypatch.delenv("NO_PROXY")
    # http 目标不会拿 HTTPS_PROXY 兜底；配了 HTTP_PROXY 才走代理
    assert server_mod._resolve_server_proxy("http://api.example.test") is None
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    assert server_mod._resolve_server_proxy("http://api.example.test") == "http://127.0.0.1:7890"

    # 注入 transport（测试/离线）时绝不启用代理：请求仍打到 mock
    class _T(httpx.BaseTransport):
        def handle_request(self, request):
            return httpx.Response(200, json={"ok": True})

    from moeflow_client.config import ServerConfig

    client = server_mod.ServerClient(
        ServerConfig(url="https://mfapi.masiro.me", token="t"),
        transport=_T(),
    )
    try:
        assert client._request("GET", "/v1/user/info") == {"ok": True}
    finally:
        client.close()
