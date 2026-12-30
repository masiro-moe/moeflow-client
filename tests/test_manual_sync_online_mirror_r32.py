"""R32 回归：在线项目的本地只读镜像绝不能被 manual_sync 自动对账上传。

事故：打开线上项目（``POST /local/v1/online/projects/<pid>/local-mirror/prepare``）
后，镜像项目 ``project.mode='mirrored'`` 且 ``project.sid`` 被补成线上项目 id；
镜像文件按设计 ``file.sid IS NULL``。``manual_sync.reconcile_files()`` 因此把只读
镜像当成「本地新增了未上传的页」，自动 POST 回线上，导致服务端原图被新 save_name
替换（生产测试项目 6368ad4d... 曾被这样写入 3 张图片）。

修复：``ManualSyncManager`` 识别只读镜像（mode=mirrored + online_project_map +
uploaded_local!=1 + 无上传 journal），入队/对账/实际推送三层都跳过。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import create_app
from moeflow_client.ids import PREFIX_FILE, PREFIX_PROJECT, new_id
from moeflow_client.upload.online_bridge import ensure_tables
from moeflow_client.upload.project_map import ensure_uploaded_local_column

TS = 1700000000000
ONLINE_PID = "6368ad4d103d3c9f95e0ec30"


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, str(request.url)))
        return httpx.Response(500, json={"message": "unexpected network call in mirror test"})


@pytest.fixture
def rec() -> Recorder:
    return Recorder()


@pytest.fixture
def app(tmp_path: Path, rec: Recorder):
    application = create_app(
        data_dir=tmp_path / "ws",
        server_url="http://mock",
        server_token="test-token",
        upload_transport=httpx.MockTransport(rec.handler),
    )
    application.state.manual_sync.reconcile_interval_s = 0
    yield application
    application.state.db.close()


def _seed_mirror(
    app,
    tmp_path: Path,
    *,
    uploaded_local: int = 0,
    with_journal: bool = False,
) -> tuple[str, str]:
    """构造「在线项目本地镜像」：project mirroed + online_project_map + sid=NULL 的镜像文件。"""
    db = app.state.db
    ensure_tables(db)
    ensure_uploaded_local_column(db)
    pid = new_id(PREFIX_PROJECT)
    fid = new_id(PREFIX_FILE)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, "
            "created_at, updated_at, dirty, uploaded_local) VALUES (?, ?, ?, ?, ?, ?, 'mirrored', ?, ?, 0, ?)",
            (pid, ONLINE_PID, "线上项目", "", "ja", '["zh-CN"]', TS, TS, uploaded_local),
        )
        conn.execute(
            "INSERT INTO online_project_map(online_pid, local_pid, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (ONLINE_PID, pid, TS, TS),
        )
        # 镜像文件：file.sid 必须为 NULL（task-294），只靠 online_file_map 映射。
        conn.execute(
            "INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, page_rank, "
            "sha256, file_size_kb, width, height, content_type, created_at, updated_at, dirty) "
            "VALUES (?, NULL, ?, '', ?, 2, ?, '', 0, NULL, 0, NULL, NULL, NULL, ?, ?, 0)",
            (fid, pid, "p001.png", "p001.png", TS, TS),
        )
        conn.execute(
            "INSERT INTO online_file_map(online_fid, local_fid, online_pid, created_at) VALUES (?, ?, ?, ?)",
            ("ofid-001", fid, ONLINE_PID, TS),
        )
    if with_journal:
        jdir = tmp_path / "ws" / "projects" / pid
        jdir.mkdir(parents=True, exist_ok=True)
        (jdir / "upload_journal.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "upid": "up_test",
                    "pid": pid,
                    "state": "succeeded",
                    "server": {"project_id": ONLINE_PID},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    return pid, fid


def _files_outbox(app, pid: str) -> list:
    return app.state.db.query_all(
        "SELECT id, state, kind, ref FROM manual_sync_outbox WHERE pid = ? AND kind = 'files'", (pid,)
    )


def test_readonly_online_mirror_is_never_reconciled_or_enqueued(app, tmp_path: Path, rec: Recorder):
    pid, _ = _seed_mirror(app, tmp_path)
    mgr = app.state.manual_sync

    assert mgr._is_readonly_online_mirror(pid) is True
    # 1) 启动/周期对账：不产生 files outbox，不发任何网络请求。
    assert mgr.reconcile_files() == 0
    assert _files_outbox(app, pid) == []
    # 2) 手动文件变更入队：直接拒绝。
    assert mgr.enqueue_files(pid) is None
    assert mgr.enqueue(pid, "project", pid, {"name": "改名"}) is None
    assert _files_outbox(app, pid) == []
    # 3) 升级前残留的 pending outbox 行：worker 真正推送前也必须丢弃，绝不 POST 覆盖线上。
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO manual_sync_outbox(pid, kind, ref, payload_json, state, attempts, next_retry_at, "
            "created_at, updated_at) VALUES (?, 'files', ?, '{}', 'pending', 0, 0, ?, ?)",
            (pid, pid, TS, TS),
        )
        row_id = conn.execute("SELECT MAX(id) AS id FROM manual_sync_outbox").fetchone()["id"]
    row = dict(app.state.db.query_one("SELECT * FROM manual_sync_outbox WHERE id = ?", (row_id,)))
    assert mgr._push(row) == "discarded"
    assert rec.calls == []
    # 不触碰线上，也不会被标成已同步的 done 假象（状态由 worker 外层标 discarded）。
    assert _files_outbox(app, pid)[0]["state"] == "pending"


def test_uploaded_local_project_still_reconciles(app, tmp_path: Path):
    """对照：本地上传项目（uploaded_local=1）的本地新增页仍会被对账入队。"""
    pid, _ = _seed_mirror(app, tmp_path, uploaded_local=1)
    mgr = app.state.manual_sync
    assert mgr._is_readonly_online_mirror(pid) is False
    assert mgr.reconcile_files() == 1
    rows = _files_outbox(app, pid)
    assert len(rows) == 1 and rows[0]["state"] == "pending"


def test_legacy_uploaded_project_with_success_journal_not_treated_as_mirror(app, tmp_path: Path):
    """旧库上传项目（uploaded_local 尚未回填，但存在成功 journal）不能被误判为只读镜像。"""
    pid, _ = _seed_mirror(app, tmp_path, uploaded_local=0, with_journal=True)
    mgr = app.state.manual_sync
    assert mgr._is_readonly_online_mirror(pid) is False
    assert mgr.reconcile_files() == 1
    assert len(_files_outbox(app, pid)) == 1
