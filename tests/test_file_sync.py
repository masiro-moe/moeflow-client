"""task-69：绑定项目「删旧页 + 新增/替换页」的图片级增量同步。

覆盖用户真实场景：
* `.demo` p_01MAER…（mirrored/uploaded_local=1）：原 3 页已上传；本地删旧 3 页 + 新增 5 张大图
  （平均 1747KB/页 > 1536KB/页）。既有差异在 worker 启动时被 reconcile 自动发现；
  预检按「服务端现有 − 本地已删旧页 + 新增页」算 → 0+5 页 → AVG_SIZE 超限 → 只标
  needs_attention（短文案「超过上传限制：文件平均大小超限（…）」），**不删远端旧 3 页、不传新页**；
  界面（/sync/status、binding）不再显示已同步。
* 压缩/替换为小图后再次入队 → 预检通过 → 先删远端旧 3 页再传新 5 页 → 回填 sid → 回到已同步。
* 服务端 10203 拒绝（本地预检放行后策略变化/竞态）→ 从不带导入会话头的普通上传响应捕获 →
  needs_attention 短文案；不部分上传；重试成功后恢复。
* 预检纯函数：删除旧页后的基数、保留旧页时仍可新增、压缩后恢复。
"""

from __future__ import annotations

import asyncio
import io
import random
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client.app import create_app
from moeflow_client.importing import STATUS_ADDED, import_image
from moeflow_client.upload.file_sync import build_file_sync_plan, limit_rejection_from_server
from moeflow_client.upload.orchestrator import LocalFile, evaluate_precheck
from moeflow_client.upload.server import ServerError

from fake_server import FakeMoeFlowServer
from test_local_ebook_import import small_book  # noqa: F401 - pytest fixture（6 页合成 EPUB）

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

    def delete(self, path: str, **kwargs) -> httpx.Response:
        return self.request("DELETE", path, **kwargs)


def make_png(seed: int = 0, size: int = 24) -> bytes:
    """随机像素 PNG（体积可预期；用于构造大图/小图）。"""
    rng = random.Random(seed)
    buf = io.BytesIO()
    Image.frombytes("RGB", (size, size), rng.randbytes(size * size * 3)).save(buf, format="PNG")
    return buf.getvalue()


def kb_of(data: bytes) -> int:
    return (len(data) + 1023) // 1024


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
    mgr = application.state.manual_sync
    mgr.debounce_ms = 20
    mgr.poll_interval_s = 0.02
    mgr.reconcile_interval_s = 0  # 测试显式控制对账，避免后台定时入队干扰断言
    mgr.start()
    yield application
    mgr.stop(timeout=1.0)
    asyncio.run(application.state.proxy_client.aclose())
    application.state.db.close()


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def new_project(api: Asgi, *, name: str = "图片同步测试") -> str:
    res = api.post(
        f"{API}/workspace/projects",
        json={"name": name, "source_language": "ja", "target_languages": ["zh-CN"]},
    )
    assert res.status_code == 201, res.text
    return res.json()["pid"]


def import_many(api: Asgi, pid: str, blobs: list[tuple[str, bytes]]) -> list[dict]:
    files = [("files", (name, data, "image/png")) for name, data in blobs]
    res = api.post(f"{API}/workspace/projects/{pid}/files", files=files)
    assert res.status_code == 200, res.text
    return res.json()["added"]


def upload_via_filepond(api: Asgi, pid: str, name: str, data: bytes) -> dict:
    """同构上传端点（主 UI FilePond 用；multipart 字段 file）→ 返回 File API 形状。"""
    res = api.post(f"{API}/projects/{pid}/files", files={"file": (name, data, "image/png")})
    assert res.status_code == 200, res.text
    return res.json()


def list_local_files(api: Asgi, pid: str) -> list[dict]:
    res = api.get(f"{API}/projects/{pid}/files", params={"limit": 1000})
    assert res.status_code == 200, res.text
    return res.json()


def delete_local_page(api: Asgi, fid: str) -> None:
    res = api.delete(f"{API}/files/{fid}")
    assert res.status_code == 200, res.text


def upload_project(api: Asgi, pid: str) -> dict:
    res = api.post(f"{API}/upload/sessions", json={"project_id": pid, "dest": {}})
    assert res.status_code == 201, res.text
    upid = res.json()["journal"]["upid"]
    assert api.post(f"{API}/upload/sessions/{upid}:start").status_code == 200
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        body = api.get(f"{API}/upload/sessions/{upid}").json()
        if body["journal"]["state"] in TERMINAL and not body["running"]:
            assert body["journal"]["state"] == "succeeded", body["journal"].get("last_error")
            return body["journal"]
        time.sleep(0.02)
    raise AssertionError("upload timeout")


def sync_status(api: Asgi, pid: str) -> dict:
    res = api.get(f"{API}/upload/projects/{pid}/binding")
    assert res.status_code == 200, res.text
    return res.json()["sync"]


def wait_sync(api: Asgi, pid: str, predicate, *, timeout_s: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last = None
    while time.monotonic() < deadline:
        last = sync_status(api, pid)
        if predicate(last):
            return last
        time.sleep(0.03)
    raise AssertionError(f"sync status timeout, last={last}")


def local_sids(app, pid: str) -> dict[str, str | None]:
    rows = app.state.db.query_all("SELECT fid, sid FROM file WHERE pid = ? AND type = 2", (pid,))
    return {str(r["fid"]): (str(r["sid"]) if r["sid"] else None) for r in rows}


def clear_file_outbox(app, pid: str) -> None:
    with app.state.db.transaction() as conn:
        conn.execute("DELETE FROM manual_sync_outbox WHERE pid = ? AND kind = 'files'", (pid,))


def direct_import_page(app, pid: str, name: str, data: bytes) -> str:
    """绕过 HTTP 入口闸门直接写本地（模拟修复前已存在的历史差异 / 与入口阻止做对照）。"""
    outcome = import_image(app.state.db, app.state.storage, pid, name, data)
    assert outcome.status == STATUS_ADDED, (outcome.reason, outcome.detail)
    return str(outcome.fid)


# ---------------------------------------------------------------------------
# 1. 纯预检：用户场景算数（删旧 3 页后基数 = 0 + 5 页 → 1747KB/页 超限）
# ---------------------------------------------------------------------------
def _local(seed: int, kb: int) -> LocalFile:
    return LocalFile(
        fid=f"f_{seed}",
        name=f"{seed:03d}.jpg",
        sha256=f"sha-{seed}",
        ext="jpg",
        content_type="image/jpeg",
        bytes=kb * 1024,
        order=seed,
    )


def test_plan_user_scenario_uses_post_delete_base_and_blocks_avg():
    """服务端现有 3 页 22KB；本地已删 3 页 + 新 5 张 1747KB/页 → base 0，5 页平均 1747 > 1536。"""
    sizes_kb = [2137, 1597, 1619, 1628, 1755]
    local = [_local(i, kb) for i, kb in enumerate(sizes_kb)]
    journal = {
        "files": {
            "f_old_1": {"state": "done", "server_fid": "srv-1", "bytes": 7040, "name": "P01.png"},
            "f_old_2": {"state": "done", "server_fid": "srv-2", "bytes": 7146, "name": "P02.png"},
            "f_old_3": {"state": "done", "server_fid": "srv-3", "bytes": 7183, "name": "P03.png"},
        },
        "file_order": ["f_old_1", "f_old_2", "f_old_3"],
    }
    policy = {
        "project_image_count": 3,
        "project_image_size_kb": 22,
        "project_image_bytes": 21369,
        "max_pages_per_project": 250,
        "max_project_size_kb": 256000,
        "max_avg_file_size_kb": 1536,
        "upload_original": False,
    }
    plan = build_file_sync_plan(
        pid="p_demo", local_files=local, sid_by_fid={}, journal=journal, project_policy=policy
    )
    assert [d["server_fid"] for d in plan["deleted"]] == ["srv-1", "srv-2", "srv-3"]
    assert [a.fid for a in plan["adding"]] == [f"f_{i}" for i in range(5)]
    assert plan["ok"] is False
    blocker = plan["precheck"]["blockers"][0]
    assert blocker["code"] == "AVG_SIZE"
    # 正确基数：0 页 + 5 页；不是错误的 (3+5) 页
    assert plan["base"]["count"] == 0
    assert plan["base"]["deleted_count"] == 3
    assert blocker["expected_count"] == 5
    expected_kb = sum(sizes_kb)
    assert blocker["expected_kb"] == expected_kb
    assert blocker["avg_kb"] == expected_kb // 5 == 1747
    assert blocker["avg_kb"] > 1536
    assert blocker["short"].startswith("超过上传限制：文件平均大小超限（")
    # 详细算数仍在 message（tooltip/日志），界面用 short
    assert "上传后平均每页" in blocker["message"] and "请压缩图片后重新上传" in blocker["message"]


def test_plan_without_deleting_old_pages_allows_same_new_files():
    """若旧 3 页保留（不删），8 页平均 1094KB/页 < 1536 → 放行，说明基数随删除变化。"""
    sizes_kb = [2137, 1597, 1619, 1628, 1755]
    local = [_local(i, kb) for i, kb in enumerate(sizes_kb)]
    policy = {
        "project_image_count": 3,
        "project_image_size_kb": 22,
        "project_image_bytes": 21369,
        "max_pages_per_project": 250,
        "max_project_size_kb": 256000,
        "max_avg_file_size_kb": 1536,
        "upload_original": False,
    }
    plan = build_file_sync_plan(
        pid="p_demo", local_files=local, sid_by_fid={}, journal={"files": {}}, project_policy=policy
    )
    assert plan["deleted"] == []
    assert plan["ok"] is True
    assert plan["precheck"]["pages_expected"] == 8
    assert plan["precheck"]["avg_kb"] == (22 + sum(sizes_kb)) // 8 == 1094


def test_plan_after_compression_recovers():
    local = [_local(i, 300) for i in range(5)]
    journal = {
        "files": {
            "f_old_1": {"state": "done", "server_fid": "srv-1", "bytes": 7040},
            "f_old_2": {"state": "done", "server_fid": "srv-2", "bytes": 7146},
            "f_old_3": {"state": "done", "server_fid": "srv-3", "bytes": 7183},
        }
    }
    policy = {
        "project_image_count": 3,
        "project_image_size_kb": 22,
        "project_image_bytes": 21369,
        "max_pages_per_project": 250,
        "max_project_size_kb": 256000,
        "max_avg_file_size_kb": 1536,
        "upload_original": False,
    }
    plan = build_file_sync_plan(
        pid="p_demo", local_files=local, sid_by_fid={}, journal=journal, project_policy=policy
    )
    assert plan["ok"] is True
    assert plan["precheck"]["avg_kb"] == 300
    assert len(plan["deleted"]) == 3


def test_original_upload_exemption_skips_size_but_not_pages():
    local = [_local(i, 4000) for i in range(3)]
    policy = {
        "project_image_count": 0,
        "project_image_size_kb": 0,
        "project_image_bytes": 0,
        "max_pages_per_project": 2,
        "max_project_size_kb": 256000,
        "max_avg_file_size_kb": 1536,
        "upload_original": True,
    }
    plan = build_file_sync_plan(
        pid="p_1", local_files=local, sid_by_fid={}, journal={}, project_policy=policy
    )
    assert [b["code"] for b in plan["precheck"]["blockers"]] == ["PAGE_LIMIT"]


# ---------------------------------------------------------------------------
# 2. 既有差异（.demo 现状）：启动对账自动发现 → 超限只标 needs_attention，旧页保留
# ---------------------------------------------------------------------------
def test_existing_divergence_reconcile_blocks_avg_and_keeps_remote_old_pages(api: Asgi, app, fake):
    fake.storage_prefs.update({"max_avg_file_size_kb": 190, "max_project_size_kb": 204800})
    pid = new_project(api)
    # 原 3 页（小图）→ 整包上传成功（绑定）
    import_many(api, pid, [(f"P0{i}.png", make_png(i, 24)) for i in range(1, 4)])
    journal = upload_project(api, pid)
    sid = journal["server"]["project_id"]
    old_remote = sorted(f["id"] for f in fake.project_files(sid))
    assert len(old_remote) == 3
    old_local = [f["id"] for f in list_local_files(api, pid)]
    assert len(old_local) == 3
    mgr = app.state.manual_sync

    # 模拟用户操作（与 .demo 相同）：删旧 3 页 + 导入 5 张大图；同时模拟“历史状态无 outbox 行”
    mgr.stop(timeout=1.0)
    for fid in old_local:
        delete_local_page(api, fid)
    big = [make_png(100 + i, 260) for i in range(5)]
    assert sum(kb_of(b) for b in big) // 5 > 190
    for i, data in enumerate(big, start=1):
        direct_import_page(app, pid, f"ev000-{i:03d}.png", data)
    clear_file_outbox(app, pid)  # 关键：像 .demo 那样没有任何 files outbox 行
    assert sync_status(api, pid)["state"] == "idle"  # 修复前：假“已同步”
    attempts_before = list(fake.upload_attempts)

    # 启动 → reconcile 自动发现既有差异并处理
    mgr.start()
    status = wait_sync(api, pid, lambda s: s["needs_attention"] >= 1)
    err = status["last_error"]
    assert err["code"] == "AVG_SIZE"
    assert err["message"].startswith("超过上传限制：文件平均大小超限（")
    assert err["message"].count("\n") == 0
    # 远端旧 3 页原样保留；没有新上传、没有任何删除
    assert sorted(f["id"] for f in fake.project_files(sid)) == old_remote
    assert fake.deleted_files == []
    assert fake.upload_attempts == attempts_before
    # 本地 5 张新图仍未上传（sid=NULL），不会被假装成功
    sids = local_sids(app, pid)
    assert len(sids) == 5 and all(v is None for v in sids.values())
    # 聚合状态：同步异常（不是已同步）
    agg = api.get(f"{API}/sync/status", params={"project_id": pid}).json()
    assert agg["state"] == "error"
    assert agg["manual"]["needs_attention"] == 1
    assert agg["manual"]["last_error"]["message"].startswith("超过上传限制：文件平均大小超限")
    # 手动改动（其它 kind）仍可正常入队，不被文件超限挡住
    binding = api.get(f"{API}/upload/projects/{pid}/binding").json()
    assert binding["bound"] is True


# ---------------------------------------------------------------------------
# 3. 压缩/替换后恢复：删除大图 + 导入小图 → 自动重试 → 删旧 3 页 + 传新 5 页 → 已同步
# ---------------------------------------------------------------------------
def test_recover_after_compressing_new_files(api: Asgi, app, fake):
    fake.storage_prefs.update({"max_avg_file_size_kb": 190, "max_project_size_kb": 204800})
    pid = new_project(api, name="恢复测试")
    import_many(api, pid, [(f"P0{i}.png", make_png(i, 24)) for i in range(1, 4)])
    journal = upload_project(api, pid)
    sid = journal["server"]["project_id"]
    old_remote = sorted(f["id"] for f in fake.project_files(sid))
    old_local = [f["id"] for f in list_local_files(api, pid)]
    mgr = app.state.manual_sync

    mgr.stop(timeout=1.0)
    for fid in old_local:
        delete_local_page(api, fid)
    big = [make_png(200 + i, 260) for i in range(5)]
    for i, data in enumerate(big, start=1):
        direct_import_page(app, pid, f"big-{i}.png", data)
    clear_file_outbox(app, pid)
    mgr.start()
    wait_sync(api, pid, lambda s: s["needs_attention"] >= 1)

    # 用户删掉大图，换成小图（总量/平均都回到上限内）
    mgr.stop(timeout=1.0)
    for f in list_local_files(api, pid):
        delete_local_page(api, f["id"])
    small = [make_png(300 + i, 120) for i in range(5)]
    for i, data in enumerate(small, start=1):
        upload_via_filepond(api, pid, f"small-{i}.png", data)
    # 删除/新增事件已把 needs_attention 行重置为 pending（reactivate_attention）
    mgr.start()
    status = wait_sync(api, pid, lambda s: s["state"] == "idle")
    assert status["needs_attention"] == 0 and status["pending"] == 0

    # 远端：旧 3 页已删，新 5 页已传
    remote = fake.project_files(sid)
    assert len(remote) == 5
    assert sorted(f["name"] for f in remote) == [f"small-{i}.png" for i in range(1, 6)]
    assert all(f["id"] not in old_remote for f in remote)
    assert sorted(fake.deleted_files) == old_remote
    # 本地 5 张新图都回填了 sid → 真正“已同步”
    sids = local_sids(app, pid)
    assert len(sids) == 5 and all(sids.values())
    assert set(sids.values()) == {f["id"] for f in remote}
    agg = api.get(f"{API}/sync/status", params={"project_id": pid}).json()
    assert agg["state"] == "synced"
    # journal 同步更新：旧 3 页条目移除、新 5 页 done
    jpath = Path(app.state.settings.data_dir) / "projects" / pid / "upload_journal.json"
    import json

    saved = json.loads(jpath.read_text(encoding="utf-8"))
    local_ids = {f["id"] for f in list_local_files(api, pid)}
    assert set(saved["files"].keys()) == local_ids
    assert all(item["state"] == "done" and item["server_fid"] for item in saved["files"].values())


# ---------------------------------------------------------------------------
# 3b. 既有差异的页数(10110)/总大小(10202)超限：同样由 reconcile 自动发现并进入可见状态
# ---------------------------------------------------------------------------
def _seed_divergence(api: Asgi, app, fake, pid: str, *, blob_factory, count: int = 5) -> tuple[str, list[str]]:
    upload_project(api, pid)
    # journal 的 server id（绑定后在 project.sid）
    local = [f["id"] for f in list_local_files(api, pid)]
    sid = str(app.state.db.query_one("SELECT sid FROM project WHERE pid = ?", (pid,))["sid"])
    old_remote = sorted(f["id"] for f in fake.project_files(sid))
    mgr = app.state.manual_sync
    mgr.stop(timeout=1.0)
    for fid in local:
        delete_local_page(api, fid)
    for i in range(count):
        direct_import_page(app, pid, f"ev-{i + 1:03d}.png", blob_factory(i))
    clear_file_outbox(app, pid)
    mgr.start()
    return sid, old_remote


def test_existing_divergence_page_limit_reconcile_blocks(api: Asgi, app, fake):
    fake.storage_prefs.update({"max_pages_per_project": 4, "max_project_size_kb": 204800, "max_avg_file_size_kb": 1536})
    pid = new_project(api, name="页数超限")
    import_many(api, pid, [(f"P0{i}.png", make_png(i, 24)) for i in range(1, 4)])
    sid, old_remote = _seed_divergence(api, app, fake, pid, blob_factory=lambda i: make_png(500 + i, 40))
    status = wait_sync(api, pid, lambda s: s["needs_attention"] >= 1)
    err = status["last_error"]
    assert err["code"] == "PAGE_LIMIT"
    assert err["status"] == 403
    assert err["message"] == "超过上传限制：页数超限（上传后共 5 页，上限 4 页）"
    assert sorted(f["id"] for f in fake.project_files(sid)) == old_remote
    assert fake.deleted_files == []
    # 只有初始整包上传的 3 张；超限同步没有发出任何新上传
    assert fake.upload_attempts == ["P01.png", "P02.png", "P03.png"]
    agg = api.get(f"{API}/sync/status", params={"project_id": pid}).json()
    assert agg["state"] == "error"


def test_existing_divergence_total_size_reconcile_blocks(api: Asgi, app, fake):
    fake.storage_prefs.update({"max_pages_per_project": 250, "max_project_size_kb": 400, "max_avg_file_size_kb": 1536})
    pid = new_project(api, name="总大小超限")
    import_many(api, pid, [(f"P0{i}.png", make_png(i, 24)) for i in range(1, 4)])
    sid, old_remote = _seed_divergence(api, app, fake, pid, blob_factory=lambda i: make_png(600 + i, 180))
    status = wait_sync(api, pid, lambda s: s["needs_attention"] >= 1)
    err = status["last_error"]
    assert err["code"] == "TOTAL_SIZE"
    assert err["status"] == 403
    assert err["message"].startswith("超过上传限制：总大小超限（")
    assert sorted(f["id"] for f in fake.project_files(sid)) == old_remote
    assert fake.deleted_files == []
    assert fake.upload_attempts == ["P01.png", "P02.png", "P03.png"]
    agg = api.get(f"{API}/sync/status", params={"project_id": pid}).json()
    assert agg["state"] == "error"


# ---------------------------------------------------------------------------
# 4. 服务端 10203 拒绝：捕获 → needs_attention 短文案 → 重试成功
# ---------------------------------------------------------------------------
def test_server_10203_is_captured_and_retry_recovers(api: Asgi, app, fake):
    fake.storage_prefs.update({"max_avg_file_size_kb": 1000, "max_project_size_kb": 204800})
    pid = new_project(api, name="服务端拒绝测试")
    import_many(api, pid, [(f"P0{i}.png", make_png(i, 24)) for i in range(1, 3)])
    journal = upload_project(api, pid)
    sid = journal["server"]["project_id"]
    old_remote = sorted(f["id"] for f in fake.project_files(sid))
    mgr = app.state.manual_sync

    # 不删旧页，只新增 2 张（本地预检：4 页平均 ~200KB < 1000 → 放行）
    mgr.stop(timeout=1.0)
    medium = [make_png(400 + i, 360) for i in range(2)]
    for i, data in enumerate(medium, start=1):
        upload_via_filepond(api, pid, f"m-{i}.png", data)
    # 模拟客户端预检放行后服务端才拒绝：403 / 10203（真实 upload_guard 响应体）
    total_kb = sum(kb_of(b) for b in medium) + 2
    fake.fail_next(
        method="POST",
        path_contains="/files",
        times=1,
        status=403,
        body={
            "error": "AvgSizeExceeded",
            "code": 10203,
            "message": "文件平均大小超过限制，请压缩后重新上传",
            "limit": 1000,
            "limit_text": "1000 KB / 页",
            "current": 2,
            "adding": sum(kb_of(b) for b in medium),
            "expected": total_kb,
            "file_count": 4,
            "total_kb": total_kb,
            "avg": 900,
            "avg_text": "900 KB",
        },
    )
    mgr.start()
    status = wait_sync(api, pid, lambda s: s["needs_attention"] >= 1)
    err = status["last_error"]
    assert err["code"] == "AVG_SIZE"
    assert err["status"] == 403
    assert err["message"].startswith("超过上传限制：文件平均大小超限（")
    # 没有部分上传：旧 2 页还在，新页一张都没落库；本地 sid 仍为 NULL
    assert sorted(f["id"] for f in fake.project_files(sid)) == old_remote
    sids = local_sids(app, pid)
    assert len(sids) == 4
    assert sum(1 for v in sids.values() if v is None) == 2
    # 用户点「重试」→ 这次服务端放行 → 新增 2 页上传成功
    res = api.post(f"{API}/upload/projects/{pid}/manual-sync:retry")
    assert res.status_code == 200, res.text
    status = wait_sync(api, pid, lambda s: s["state"] == "idle")
    assert status["needs_attention"] == 0
    assert len(fake.project_files(sid)) == 4
    assert all(local_sids(app, pid).values())


def test_server_limit_error_mapping_messages():
    def _err(code: int, body: dict) -> ServerError:
        return ServerError(403, code, body.get("message", ""), body={"code": code, **body})

    avg = limit_rejection_from_server(
        _err(10203, {"limit": 1536, "limit_text": "1.5 MB / 页", "file_count": 5, "total_kb": 8736, "avg": 1747})
    )
    assert avg and avg["code"] == "AVG_SIZE"
    assert avg["short"] == "超过上传限制：文件平均大小超限（上传后平均 1.71 MB/页，上限 1.5 MB/页）"

    total = limit_rejection_from_server(_err(10202, {"limit": 256000, "limit_text": "250 MB", "expected": 262144}))
    assert total and total["code"] == "TOTAL_SIZE"
    assert total["short"].startswith("超过上传限制：总大小超限（上传后 256 MB")

    pages = limit_rejection_from_server(_err(10110, {"limit": 250, "current": 249, "adding": 2, "expected": 251}))
    assert pages and pages["code"] == "PAGE_LIMIT"
    assert pages["short"] == "超过上传限制：页数超限（上传后共 251 页，上限 250 页）"

    assert limit_rejection_from_server(_err(111, {"message": "参数错误"})) is None


# ---------------------------------------------------------------------------
# 5. 未绑定项目只本地，不入队；其它 kind 同步不受影响
# ---------------------------------------------------------------------------
def test_local_only_import_is_not_enqueued(api: Asgi, app):
    pid = new_project(api, name="仅本地")
    upload_via_filepond(api, pid, "a.png", make_png(9, 24))
    rows = app.state.db.query_all(
        "SELECT kind, state FROM manual_sync_outbox WHERE pid = ? AND kind = 'files'", (pid,)
    )
    assert rows == []
    assert sync_status(api, pid)["state"] == "idle"


def test_adding_pages_without_deleting_old_syncs_successfully(api: Asgi, app, fake):
    fake.storage_prefs.update({"max_avg_file_size_kb": 1536, "max_project_size_kb": 204800})
    pid = new_project(api, name="纯新增")
    import_many(api, pid, [(f"P0{i}.png", make_png(i, 24)) for i in range(1, 3)])
    journal = upload_project(api, pid)
    sid = journal["server"]["project_id"]
    mgr = app.state.manual_sync
    mgr.stop(timeout=1.0)
    upload_via_filepond(api, pid, "new.png", make_png(77, 120))
    mgr.start()
    wait_sync(api, pid, lambda s: s["state"] == "idle")
    remote = fake.project_files(sid)
    assert len(remote) == 3
    assert any(f["name"] == "new.png" for f in remote)
    assert all(local_sids(app, pid).values())


# ---------------------------------------------------------------------------
# 6. 用户纠正（2026-12-28 20:0x）：绑定项目本地新增/导入**入口**按网页版限制硬阻止
#    （不写本地新图、不入 outbox、不请求远端写接口）；未绑定项目仍走本地限额。
# ---------------------------------------------------------------------------
def _bound_project(api: Asgi, fake: FakeMoeFlowServer, name: str) -> tuple[str, str, list[str]]:
    pid = new_project(api, name=name)
    import_many(api, pid, [(f"P0{i}.png", make_png(i, 24)) for i in range(1, 4)])
    journal = upload_project(api, pid)
    sid = journal["server"]["project_id"]
    assert len(fake.project_files(sid)) == 3
    return pid, sid, sorted(f["id"] for f in fake.project_files(sid))


def test_bound_import_entry_blocks_avg_batch_and_single(api: Asgi, app, fake):
    # 旧 3 页保留：单张 199KB → 4 页平均 51KB；整批 5 张 → 8 页平均 124KB。上限 40KB → 单张/整批都超。
    fake.storage_prefs.update({"max_avg_file_size_kb": 40, "max_project_size_kb": 204800})
    pid, sid, remote = _bound_project(api, fake, "入口平均超限")
    attempts = list(fake.upload_attempts)
    big = [make_png(700 + i, 260) for i in range(5)]
    assert kb_of(big[0]) > 40

    # 整批（workspace 导入）→ 422 / 10203，全部拒绝，本地无新增
    files = [("files", (f"big-{i}.png", data, "image/png")) for i, data in enumerate(big, start=1)]
    res = api.post(f"{API}/workspace/projects/{pid}/files", files=files)
    assert res.status_code == 422, res.text
    body = res.json()
    assert int(body["code"]) == 10203
    assert body["message"].startswith("超过上传限制：文件平均大小超限（")
    assert len(body["message"]) < 80
    assert "上传后平均每页" in body["detail"]
    assert len(list_local_files(api, pid)) == 3
    assert len(fake.project_files(sid)) == 3 and fake.upload_attempts == attempts
    assert app.state.db.query_all(
        "SELECT id FROM manual_sync_outbox WHERE pid = ? AND kind = 'files'", (pid,)
    ) == []

    # 单张（FilePond /v1 路径）→ 同样在写入前拒绝
    res2 = api.post(f"{API}/projects/{pid}/files", files={"file": ("one-big.png", big[0], "image/png")})
    assert res2.status_code == 422, res2.text
    assert int(res2.json()["code"]) == 10203
    assert res2.json()["message"].startswith("超过上传限制：文件平均大小超限（")
    assert len(list_local_files(api, pid)) == 3
    assert fake.upload_attempts == attempts

    # /upload-policy 对绑定项目返回网页版生效策略（不再是 source=LOCAL / 无平均限制）
    pol = api.get(f"{API}/projects/{pid}/upload-policy").json()
    assert pol["source"] != "LOCAL"
    assert pol["max_avg_file_size_kb"] == 40
    assert pol["max_pages_per_project"] == 250
    assert pol["project_image_count"] == 3


def test_bound_import_entry_blocks_page_limit_batch(api: Asgi, app, fake):
    fake.storage_prefs.update({"max_pages_per_project": 4, "max_project_size_kb": 204800, "max_avg_file_size_kb": 1536})
    pid, sid, remote = _bound_project(api, fake, "入口页数超限")
    attempts = list(fake.upload_attempts)
    two_small = [make_png(710 + i, 40) for i in range(2)]
    res = api.post(
        f"{API}/workspace/projects/{pid}/files",
        files=[("files", (f"add-{i}.png", data, "image/png")) for i, data in enumerate(two_small, start=1)],
    )
    assert res.status_code == 422, res.text
    body = res.json()
    assert int(body["code"]) == 10110
    assert body["message"] == "超过上传限制：页数超限（上传后共 5 页，上限 4 页）"
    assert body["limit"] == 4 and body["expected"] == 5
    assert len(list_local_files(api, pid)) == 3
    assert len(fake.project_files(sid)) == 3 and fake.upload_attempts == attempts
    assert app.state.db.query_all(
        "SELECT id FROM manual_sync_outbox WHERE pid = ? AND kind = 'files'", (pid,)
    ) == []


def test_bound_import_entry_blocks_total_size_batch(api: Asgi, app, fake):
    fake.storage_prefs.update({"max_pages_per_project": 250, "max_project_size_kb": 400, "max_avg_file_size_kb": 1536})
    pid, sid, remote = _bound_project(api, fake, "入口总大小超限")
    attempts = list(fake.upload_attempts)
    medium = [make_png(720 + i, 180) for i in range(5)]
    assert sum(kb_of(b) for b in medium) > 400
    res = api.post(
        f"{API}/projects/{pid}/files",
        files={"file": ("one-medium.png", medium[0], "image/png")},
    )
    # 单张就超总上限（95KB + 现有 3 页 ~6KB > 400KB? 95+6=101 < 400 → 单张不超，需整批）
    assert res.status_code == 200, res.text
    # 现在本地/线上同步该页；整批再传 5 张中图 → 总大小超限（页面数 4+5=9 不超）
    time.sleep(0.2)
    res2 = api.post(
        f"{API}/workspace/projects/{pid}/files",
        files=[("files", (f"m-{i}.png", data, "image/png")) for i, data in enumerate(medium, start=1)],
    )
    assert res2.status_code == 422, res2.text
    body = res2.json()
    assert int(body["code"]) == 10202
    assert body["message"].startswith("超过上传限制：总大小超限（")
    assert len(list_local_files(api, pid)) == 4


def test_bound_import_base_includes_existing_unsynced_and_deleted_pages(api: Asgi, app, fake):
    fake.storage_prefs.update({"max_avg_file_size_kb": 190, "max_project_size_kb": 204800})
    pid, sid, remote = _bound_project(api, fake, "入口基数")
    mgr = app.state.manual_sync
    mgr.stop(timeout=1.0)
    # 历史差异：删旧 3 页 + 直接写入 5 张未同步大图（模拟修复前）
    for f in list_local_files(api, pid):
        delete_local_page(api, f["id"])
    big = [make_png(730 + i, 260) for i in range(5)]
    for i, data in enumerate(big, start=1):
        direct_import_page(app, pid, f"legacy-{i}.png", data)
    clear_file_outbox(app, pid)
    # 生效用量：服务端 3 − 已删 3 + 未同步 5 = 5 页
    pol = api.get(f"{API}/projects/{pid}/upload-policy").json()
    assert pol["source"] != "LOCAL" and pol["max_avg_file_size_kb"] == 190
    assert pol["project_image_count"] == 5
    assert pol["pending_file_count"] == 5 and pol["deleted_file_count"] == 3
    # 再新增 1 张大图：基数 5 已超限 + 本次 1 → 6 页平均仍 >190 → 入口阻止（本地仍 5 张、无 outbox）
    res = api.post(
        f"{API}/projects/{pid}/files",
        files={"file": ("extra-big.png", make_png(740, 260), "image/png")},
    )
    assert res.status_code == 422, res.text
    assert int(res.json()["code"]) == 10203
    assert len(list_local_files(api, pid)) == 5
    assert app.state.db.query_all(
        "SELECT id FROM manual_sync_outbox WHERE pid = ? AND kind = 'files'", (pid,)
    ) == []


def test_local_only_project_keeps_local_policy_and_import_behavior(api: Asgi, app, fake):
    fake.storage_prefs.update({"max_pages_per_project": 1, "max_project_size_kb": 1, "max_avg_file_size_kb": 1})
    pid = new_project(api, name="仅本地不受线上限制")
    res = api.post(
        f"{API}/projects/{pid}/files",
        files={"file": ("a.png", make_png(750, 160), "image/png")},
    )
    assert res.status_code == 200, res.text
    assert len(list_local_files(api, pid)) == 1
    pol = api.get(f"{API}/projects/{pid}/upload-policy").json()
    assert pol["source"] == "LOCAL"
    assert pol["max_avg_file_size_kb"] == pol["max_project_size_kb"]
    assert pol["max_avg_file_size_kb"] > 1  # 本地限额（2048MB），不是线上 prefs
    assert app.state.db.query_all(
        "SELECT id FROM manual_sync_outbox WHERE pid = ? AND kind = 'files'", (pid,)
    ) == []


def test_bound_ebook_import_blocked_before_commit(api: Asgi, app, fake, small_book):
    fake.storage_prefs.update({"max_pages_per_project": 3, "max_project_size_kb": 204800, "max_avg_file_size_kb": 1536})
    pid = new_project(api, name="ebook 绑定入口")
    upload_project(api, pid)  # 空项目先绑定（0 页）
    res = api.post(
        f"{API}/projects/{pid}/ebooks/inspect",
        files={"file": ("book.epub", small_book["data"], "application/epub+zip")},
    )
    assert res.status_code == 200, res.text
    token = res.json()["token"]
    # 6 页 > 上限 3 → commit 前 422/10110；本地无新增文件、无 files outbox、token 保留
    res2 = api.post(
        f"{API}/projects/{pid}/ebooks/{token}:import",
        json={"chapterIndexes": [0, 1, 2]},
    )
    assert res2.status_code == 422, res2.text
    body = res2.json()
    assert int(body["code"]) == 10110
    assert body["message"].startswith("超过上传限制：页数超限（")
    assert len(list_local_files(api, pid)) == 0
    assert app.state.db.query_all(
        "SELECT id FROM manual_sync_outbox WHERE pid = ? AND kind = 'files'", (pid,)
    ) == []
    # 放宽上限后同一 token 重试 → 导入成功（6 页写入本地并入队同步）
    fake.storage_prefs["max_pages_per_project"] = 250
    res3 = api.post(
        f"{API}/projects/{pid}/ebooks/{token}:import",
        json={"chapterIndexes": [0, 1, 2]},
    )
    assert res3.status_code == 200, res3.text
    assert len(list_local_files(api, pid)) == 6
