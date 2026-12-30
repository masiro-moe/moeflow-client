"""task-188：客户端上传预检 —— 用**服务端生效策略**，与网页 upload_guard 同口径。

覆盖：
1. `/upload/precheck` 返回服务端生效策略（不是客户端写死的 250/200MB/1.5MB）；
2. 页数超限 → 在建壳 / 传输之前硬阻断（服务端无项目壳、无上传请求），数字完整；
   调高上限后重试同一会话可直接成功；
3. 总大小 / 平均大小 / 原图豁免：豁免只跳体积两项，**页数照查**；顺序/取整同后端；
4. 续传时用 `upload-policy` 的当前已上传页数/体积（不重复计数），done 的页不再加；
5.「旧项目不追溯」：已上传完的项目即使上限后来调低，也不因已有数据被预检挡死。
"""

from __future__ import annotations

import asyncio
import io
import json
import random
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
        raise AssertionError(f"预检测试禁止外部网络: connect({address!r})")

    def guarded_create_connection(address, *args, **kwargs):
        if _is_local(address):
            return real_create_connection(self, address, *args, **kwargs)
        attempts.append(repr(address))
        raise AssertionError(f"预检测试禁止外部网络: create_connection({address!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    yield attempts
    assert attempts == [], f"发生了外部网络访问: {attempts}"


class Asgi:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        base = "http://local"

        async def _run():
            async with httpx.AsyncClient(transport=transport, base_url=base) as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(_run())

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)


def close_app(app) -> None:
    asyncio.run(app.state.proxy_client.aclose())
    app.state.db.close()


@pytest.fixture
def fake() -> FakeMoeFlowServer:
    server = FakeMoeFlowServer(token="test-token")
    return server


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
    close_app(app)


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


def make_png(seed: int = 0, size: int = 32) -> bytes:
    """不可压缩的随机像素 PNG（体积可预期，方便算 KB 上限）。"""
    rng = random.Random(seed)
    pixels = rng.randbytes(size * size * 3)
    buf = io.BytesIO()
    Image.frombytes("RGB", (size, size), pixels).save(buf, format="PNG")
    return buf.getvalue()


def kb_of(data: bytes) -> int:
    return (len(data) + 1023) // 1024


def make_project(api: Asgi, *, name: str = "预检项目") -> dict:
    res = api.post(
        f"{API}/workspace/projects",
        json={"name": name, "source_language": "ja", "target_languages": ["zh-CN"]},
    )
    assert res.status_code == 201, res.text
    return res.json()


def import_pages(api: Asgi, pid: str, blobs: list[bytes]) -> list[dict]:
    files = [("files", (f"p{index + 1:03d}.png", data, "image/png")) for index, data in enumerate(blobs)]
    res = api.post(f"{API}/workspace/projects/{pid}/files", files=files)
    assert res.status_code == 200, res.text
    return res.json()["added"]


def precheck(api: Asgi, pid: str, dest: dict | None = None) -> dict:
    res = api.post(f"{API}/upload/precheck", json={"project_id": pid, "dest": dest or {}})
    assert res.status_code == 200, res.text
    return res.json()


def new_session(api: Asgi, pid: str, dest: dict | None = None) -> dict:
    res = api.post(f"{API}/upload/sessions", json={"project_id": pid, "dest": dest or {}})
    assert res.status_code == 201, res.text
    return res.json()["journal"]


def start(api: Asgi, upid: str) -> dict:
    res = api.post(f"{API}/upload/sessions/{upid}:start")
    assert res.status_code == 200, res.text
    return res.json()


def wait_terminal(api: Asgi, upid: str, *, timeout_s: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        body = api.get(f"{API}/upload/sessions/{upid}").json()
        if body["journal"]["state"] in TERMINAL and not body["running"]:
            return body["journal"]
        time.sleep(0.02)
    raise AssertionError(f"上传会话 {upid} 在 {timeout_s}s 内没有到终态")


# ---------------------------------------------------------------------------
# 1. 生效策略来自服务端（不是写死的默认值）
# ---------------------------------------------------------------------------
def test_precheck_reads_server_effective_policy(api: Asgi, fake: FakeMoeFlowServer):
    fake.storage_prefs.update(
        {
            "max_pages_per_project": 3,
            "max_project_size_kb": 4096,
            "max_avg_file_size_kb": 777,
            "max_pages_source": "team",
        }
    )
    pid = make_project(api)["pid"]
    blobs = [make_png(1), make_png(2)]
    import_pages(api, pid, blobs)

    body = precheck(api, pid)
    assert body["ok"] is True and body["blocked"] is False and body["advisory"] is False
    assert body["pages"] == 2 and body["pages_current"] == 0 and body["pages_expected"] == 2
    assert body["limits"]["max_pages"] == 3
    assert body["limits"]["max_total_kb"] == 4096
    assert body["limits"]["max_avg_kb"] == 777
    assert body["limits"]["upload_original"] is False
    assert body["policy"]["source"] == "TEAM_OVERRIDE"
    assert body["policy"]["max_pages_per_project"] == 3
    assert body["adding_kb"] == sum(kb_of(b) for b in blobs)
    assert body["total_kb"] == body["adding_kb"]
    assert body["bytes_total"] == sum(len(b) for b in blobs)
    assert body["blockers"] == []
    # 预检是只读的：不建服务端项目、不写 journal、不建会话
    assert fake.projects == {} and fake.sessions == {}
    assert api.get(f"{API}/upload/sessions").json()["total"] == 0
    assert not (Path(api.app.state.settings.data_dir) / "projects" / pid / "upload_journal.json").exists()


# ---------------------------------------------------------------------------
# 2. 页数超限：建壳前硬阻断；调高上限后同一会话可继续
# ---------------------------------------------------------------------------
def test_page_limit_blocks_before_shell_then_retry_succeeds(api: Asgi, app, fake: FakeMoeFlowServer):
    fake.storage_prefs["max_pages_per_project"] = 1
    pid = make_project(api)["pid"]
    import_pages(api, pid, [make_png(1), make_png(2)])

    body = precheck(api, pid)
    assert body["ok"] is False and body["blocked"] is True
    [blocker] = body["blockers"]
    assert blocker["code"] == "PAGE_LIMIT"
    assert blocker["limit"] == 1 and blocker["current"] == 0 and blocker["adding"] == 2
    assert blocker["expected"] == 2 and blocker["exceeded"] == 1
    assert "2 页" in blocker["message"] and "1 页" in blocker["message"]
    assert any(item["code"] == "REDUCE_PAGES" for item in body["options"])
    assert body["limits"]["max_pages"] == 1
    assert fake.projects == {}, "预检不得建服务端项目壳"

    journal = new_session(api, pid)
    upid = journal["upid"]
    start(api, upid)
    failed = wait_terminal(api, upid)
    assert failed["state"] == "failed"
    assert failed["stage"] == "precheck"
    assert failed["last_error"]["code"] == "UPLOAD_LIMIT_BLOCKED"
    assert failed["last_error"]["blockers"][0]["code"] == "PAGE_LIMIT"
    assert failed["server"]["project_id"] is None
    assert fake.projects == {} and fake.sessions == {}, "超限时绝不能建壳"
    assert fake.upload_attempts == [], "超限时不能开始传任何一页"
    assert failed["precheck"]["blocked"] is True

    # 用户按提示删到 1 页以内（这里等价于调高上限）→ 重试同一会话成功
    fake.storage_prefs["max_pages_per_project"] = 2
    retry = precheck(api, pid, dest=journal["dest"])
    assert retry["ok"] is True, retry["blockers"]
    start(api, upid)
    final = wait_terminal(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")
    assert sorted(f["name"] for f in fake.project_files(final["server"]["project_id"])) == [
        "p001.png",
        "p002.png",
    ]
    assert final["attempts"] == 2


# ---------------------------------------------------------------------------
# 3. 总大小 / 平均大小 / 原图豁免（只跳体积两项，页数照查）
# ---------------------------------------------------------------------------
def test_size_limits_and_original_exemption_keep_page_check(api: Asgi, fake: FakeMoeFlowServer):
    pid = make_project(api)["pid"]
    blobs = [make_png(11), make_png(12)]
    import_pages(api, pid, blobs)
    adding_kb = sum(kb_of(b) for b in blobs)
    assert adding_kb >= 4, "测试图需要足够大"

    # 总大小超限（平均没超）
    fake.storage_prefs.update(
        {"max_pages_per_project": 10, "max_project_size_kb": adding_kb - 1, "max_avg_file_size_kb": 10_000}
    )
    body = precheck(api, pid)
    assert body["ok"] is False
    assert [b["code"] for b in body["blockers"]] == ["TOTAL_SIZE"]
    total = body["blockers"][0]
    assert total["limit_kb"] == adding_kb - 1
    assert total["expected_kb"] == adding_kb and total["current_kb"] == 0
    assert total["exceeded_kb"] == 1
    options = {item["code"] for item in body["options"]}
    assert {"COMPRESS_AND_REIMPORT", "REQUEST_ORIGINAL"} <= options
    assert "请压缩图片后重新上传" in total["message"]

    # 平均大小超限（平均 = 总 KB // 页数，同后端向下取整）
    fake.storage_prefs.update(
        {"max_project_size_kb": 1_000_000, "max_avg_file_size_kb": 1}
    )
    body = precheck(api, pid)
    assert [b["code"] for b in body["blockers"]] == ["AVG_SIZE"]
    avg = body["blockers"][0]
    assert avg["limit_kb"] == 1
    assert avg["expected_count"] == 2
    assert avg["avg_kb"] == adding_kb // 2
    assert avg["expected_kb"] == adding_kb
    assert avg["avg_text"].endswith("MB")

    # 原图生效：体积两项豁免（有警告），页数不超 → 放行
    fake.storage_prefs.update(
        {
            "can_upload_original": True,
            "upload_original": True,
            "effective_upload_original": True,
            "max_pages_per_project": 10,
            "max_project_size_kb": 1,
            "max_avg_file_size_kb": 1,
        }
    )
    body = precheck(api, pid)
    assert body["ok"] is True, body["blockers"]
    assert body["limits"]["upload_original"] is True
    assert any(w["code"] == "ORIGINAL_EXEMPT" for w in body["warnings"])
    assert [b["code"] for b in body["blockers"]] == []

    # 但页数照查：原图生效 + 页数超限 → 仍被 PAGE_LIMIT 挡（且不出现体积 blocker）
    fake.storage_prefs["max_pages_per_project"] = 1
    body = precheck(api, pid)
    assert [b["code"] for b in body["blockers"]] == ["PAGE_LIMIT"]
    assert body["ok"] is False
    # 真实上传同样被挡（不是只 UI 侧提示）
    journal = new_session(api, pid)
    start(api, journal["upid"])
    failed = wait_terminal(api, journal["upid"])
    assert failed["state"] == "failed" and failed["stage"] == "precheck"
    assert failed["last_error"]["code"] == "UPLOAD_LIMIT_BLOCKED"
    assert failed["last_error"]["blockers"][0]["code"] == "PAGE_LIMIT"
    assert fake.projects == {}


# ---------------------------------------------------------------------------
# 4. 续传：用 upload-policy 的当前已上传页数/体积；done 的不重复计入 adding
# ---------------------------------------------------------------------------
def test_resume_precheck_uses_upload_policy_current_usage(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)["pid"]
    blobs = [make_png(21), make_png(22), make_png(23)]
    import_pages(api, pid, blobs)
    journal = new_session(api, pid)
    upid = journal["upid"]
    fake.fail_upload_of("p002.png", times=1)
    start(api, upid)
    failed = wait_terminal(api, upid)
    assert failed["state"] == "failed" and failed["stage"] == "files"
    server_pid = failed["server"]["project_id"]
    # 逐页并发上传：p002 失败时，在飞的 p001/p003 可能已完成；按服务端实际已有页数算。
    uploaded = {f["name"] for f in fake.project_files(server_pid)}
    assert "p001.png" in uploaded and "p002.png" not in uploaded
    assert 1 <= len(uploaded) < 3
    blob_by_name = {"p001.png": blobs[0], "p002.png": blobs[1], "p003.png": blobs[2]}
    current_pages = len(uploaded)
    adding_pages = 3 - current_pages

    # 续传预检：current=服务端已有，adding=未 done 的页（p002 必定在内）
    body = precheck(api, pid, dest=failed["dest"])
    assert body["pages_current"] == current_pages and body["pages"] == adding_pages
    assert body["pages_expected"] == 3
    assert body["pages_done"] == current_pages
    assert body["current_kb"] == sum(kb_of(blob_by_name[name]) for name in uploaded)
    assert body["adding_kb"] == sum(
        kb_of(blob_by_name[name]) for name in blob_by_name if name not in uploaded
    )
    assert body["total_kb"] == sum(kb_of(b) for b in blobs)
    assert body["ok"] is True
    assert body["policy"]["source"] == "SITE_DEFAULT"
    assert body["server_project_id"] == server_pid

    # 上限调低到 2：current 1 + adding 2 = 3 > 2 → 阻断（续传也不能绕过）
    fake.storage_prefs["max_pages_per_project"] = 2
    blocked = precheck(api, pid, dest=failed["dest"])
    assert blocked["ok"] is False
    [page_blocker] = blocked["blockers"]
    assert page_blocker["code"] == "PAGE_LIMIT"
    assert (
        page_blocker["current"],
        page_blocker["adding"],
        page_blocker["expected"],
        page_blocker["limit"],
    ) == (current_pages, adding_pages, 3, 2)

    # 真重试：也被预检挡（不产生新的上传请求、不建第二个项目）
    attempts_before = list(fake.upload_attempts)
    start(api, upid)
    blocked_journal = wait_terminal(api, upid)
    assert blocked_journal["state"] == "failed" and blocked_journal["stage"] == "precheck"
    assert fake.upload_attempts == attempts_before
    assert len(fake.projects) == 1

    # 调回 3 → 续传成功，且 p001 不重传
    fake.storage_prefs["max_pages_per_project"] = 3
    start(api, upid)
    final = wait_terminal(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")
    assert fake.upload_attempts.count("p001.png") == 1, "已完成页不能重传"
    assert fake.upload_attempts.count("p002.png") == 2
    assert fake.upload_attempts.count("p003.png") == 1
    assert len(fake.projects) == 1
    assert sorted(f["name"] for f in fake.project_files(server_pid)) == [
        "p001.png",
        "p002.png",
        "p003.png",
    ]


# ---------------------------------------------------------------------------
# 5. 旧项目不追溯：已上传完 → 上限调低也不因已有数据被预检挡死
# ---------------------------------------------------------------------------
def test_no_retroactive_block_when_nothing_left_to_add(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)["pid"]
    import_pages(api, pid, [make_png(31), make_png(32)])
    journal = new_session(api, pid)
    start(api, journal["upid"])
    final = wait_terminal(api, journal["upid"])
    assert final["state"] == "succeeded"

    fake.storage_prefs.update({"max_pages_per_project": 1, "max_project_size_kb": 1, "max_avg_file_size_kb": 1})
    body = precheck(api, pid)
    assert body["ok"] is True, "本次没有新增页面，不应按新上限追溯阻断"
    assert body["pages"] == 0 and body["pages_expected"] == 2
    assert any(w["code"] == "ALREADY_OVER_LIMIT" for w in body["warnings"])
    assert body["blockers"] == []


# ---------------------------------------------------------------------------
# 6. 策略来源回退：老服务端缺字段时用默认值并如实标注
# ---------------------------------------------------------------------------
def test_missing_policy_fields_fall_back_with_flag(api: Asgi, fake: FakeMoeFlowServer):
    for key in ("max_pages_per_project", "max_project_size_kb", "max_avg_file_size_kb"):
        fake.storage_prefs.pop(key, None)
    pid = make_project(api)["pid"]
    import_pages(api, pid, [make_png(41)])
    body = precheck(api, pid)
    assert body["ok"] is True
    assert body["policy"]["fallback_defaults"] is True
    assert body["limits"]["max_pages"] == 250
    assert body["limits"]["max_total_kb"] == 204800
    assert body["limits"]["max_avg_kb"] == 1536
    assert body["policy"]["source"] == "FALLBACK"


# ---------------------------------------------------------------------------
# 7. 回滚后重新上传：预检必须按「全部页」重新算（不能沿用旧 journal 的 done）
# ---------------------------------------------------------------------------
def test_precheck_after_rollback_counts_all_pages_again(api: Asgi, fake: FakeMoeFlowServer):
    pid = make_project(api)["pid"]
    import_pages(api, pid, [make_png(51), make_png(52)])
    journal = new_session(api, pid)
    upid = journal["upid"]
    start(api, upid)
    assert wait_terminal(api, upid)["state"] == "succeeded"
    assert len(fake.projects) == 1

    plan = api.post(f"{API}/upload/sessions/{upid}:rollback", json={"dry_run": True})
    assert plan.status_code == 200, plan.text
    done = api.post(f"{API}/upload/sessions/{upid}:rollback", json={"dry_run": False})
    assert done.status_code == 200, done.text
    assert fake.projects == {}

    # 回滚后：旧 journal 的 files 都是 done，但服务端项目已删 → 预检要按 2 页重新算
    body = precheck(api, pid)
    assert body["ok"] is True, body["blockers"]
    assert body["pages"] == 2, body
    assert body["pages_current"] == 0 and body["pages_expected"] == 2
    assert body["pages_done"] == 0
    assert body["server_project_id"] is None

    fresh = new_session(api, pid)
    assert fresh["upid"] != upid, "回滚后必须换新 upid"
    start(api, fresh["upid"])
    final = wait_terminal(api, fresh["upid"])
    assert final["state"] == "succeeded", final.get("last_error")
    assert len(fake.projects) == 1
