# -*- coding: utf-8 -*-
"""2026-12-27 23:0x 用户确认的在线自动化直推规则：
- 时间先后覆盖（pull_sync 已测）
- 默认跳过有框页面（fill）；勾选覆盖后清空重跑（overwrite → 线上删旧框 + 新建框 + 新译文）
- 放宽限速（throttle 默认 600/min、100ms）。
本文件验证 online_outbox 的 source_create / source_delete 新 kind + sync_local_automation 新框入队。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from moeflow_client.upload import online_bridge as ob
from moeflow_client.upload import online_workspace as ow


def _setup(tmp_path: Path):
    """复用 test_online_local_bridge 的 _environment（含 FakeUpstream & worker）。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "bridge_test_mod", str(Path(__file__).with_name("test_online_local_bridge.py"))
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod._environment(tmp_path)


def test_sync_local_enqueues_new_source_with_translations(tmp_path: Path):
    db, storage, up, app, provider, worker, thr = _setup(tmp_path)
    counts = ob.refresh_mirror(db, provider, storage, "onpid")
    local_pid = counts["local_pid"]
    # 确保 online_file_map 有 local_fid → online_fid
    fmap = db.query_all("SELECT local_fid, online_fid FROM online_file_map WHERE online_pid = 'onpid'")
    assert fmap, "online_file_map 应已填充"
    local_fid = str(fmap[0]["local_fid"])
    # 插入一个新的本地框（模拟本地自动化新打框：无 sid、非 dirty 原文 + 新译文）
    slid = "s_new_box_1"
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) "
            "VALUES (?, NULL, ?, 99, '新原文A', 0.1, 0.2, '[0.1,0.2,0.5,0.2,0.5,0.4,0.1,0.4]', 2, 1, 0, 'local', 0, ?, 1)",
            (slid, local_fid, int(time.time() * 1000)),
        )
        conn.execute(
            "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) "
            "VALUES ('tl_new_box_1', NULL, ?, 'zh-CN', '新译文A', '', 0, ?, 1)",
            (slid, int(time.time() * 1000)),
        )
    from types import SimpleNamespace
    req = SimpleNamespace(app=app)
    res = ob.sync_local_automation("onpid", req, ob.SyncLocalIn())
    assert res["by_kind"].get("source_create", 0) == 1, res
    st = worker.status("onpid")
    sc = [it for it in st["items"] if it["kind"] == "source_create"]
    assert len(sc) == 1, st["items"]
    item = sc[0]
    assert item["ref"] == slid
    payload = item["payload"]
    assert payload["online_fid"] and payload["content"] == "新原文A"
    assert len(payload["translations"]) == 1 and payload["translations"][0]["content"] == "新译文A"
    # source_create 入队后 source 仍 dirty=1（由 worker 完成后清）
    assert db.query_one("SELECT dirty FROM source WHERE slid = ?", (slid,))["dirty"] == 1


class RecordingProvider:
    def __init__(self):
        self.calls = []
        self.deleted = []

    def request_json(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "POST" and path.endswith("/sources"):
            return {"id": "onsrc_new"}
        if method == "POST" and path.endswith("/translations"):
            return {"id": "ontr_new"}
        if method == "DELETE" and path.startswith("/v1/sources/"):
            if path.endswith("/onsrc_missing"):
                raise ow.OnlineHttpError("HTTP_404", "not found", 404)
            return {"ok": True}
        return {"ok": True}


def test_source_create_worker_creates_source_and_translation_and_maps(tmp_path: Path):
    db, storage, up, app, provider, worker, thr = _setup(tmp_path)
    counts = ob.refresh_mirror(db, provider, storage, "onpid")
    fmap = db.query_all("SELECT local_fid, online_fid FROM online_file_map WHERE online_pid = 'onpid'")
    local_fid = str(fmap[0]["local_fid"])
    online_fid = str(fmap[0]["online_fid"])
    rec = RecordingProvider()
    worker.provider = rec  # type: ignore[assignment]
    row = {
        "id": 1, "project_id": "onpid", "target_language": "", "kind": "source_create", "ref": "s_new_row",
        "payload_json": json.dumps({
            "local_fid": local_fid, "online_fid": online_fid, "content": "新原文B", "x": 0.1, "y": 0.2, "position_type": 2,
            "vertices": [0.1, 0.2, 0.5, 0.2, 0.5, 0.4, 0.1, 0.4],
            "translations": [{"lang": "zh-CN", "target_id": "ontarget1", "content": "新译文B", "tlid": "tl_new_row", "proofread_content": "", "selected": 0}],
        }, ensure_ascii=False),
        "source": "automation", "attempts": 0,
    }
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) "
            "VALUES ('s_new_row', NULL, ?, 50, '新原文B', 0.1, 0.2, '[]', 2, 1, 0, 'local', 0, ?, 1)",
            (local_fid, int(time.time() * 1000)),
        )
        conn.execute(
            "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) "
            "VALUES ('tl_new_row', NULL, 's_new_row', 'zh-CN', '新译文B', '', 0, ?, 1)",
            (int(time.time() * 1000),),
        )
    val = worker._push(row)
    assert val["remote_id"] == "onsrc_new"
    calls = rec.calls
    assert any(m == "POST" and p.endswith(f"/files/{online_fid}/sources") and b.get("content") == "新原文B" for m, p, b in calls), calls
    assert any(m == "PUT" and p == "/v1/sources/onsrc_new" and b and b.get("vertices") for m, p, b in calls), calls
    assert any(m == "POST" and p.endswith("/v1/sources/onsrc_new/translations") and b.get("content") == "新译文B" for m, p, b in calls), calls
    assert db.query_one("SELECT online_sid FROM online_source_map WHERE local_slid = 's_new_row'")["online_sid"] == "onsrc_new"
    assert db.query_one("SELECT dirty FROM source WHERE slid = 's_new_row'")["dirty"] == 0
    tr = db.query_one("SELECT dirty, sid FROM translation WHERE tlid = 'tl_new_row'")
    assert tr["dirty"] == 0 and tr["sid"] == "ontr_new"
    # 译文映射
    assert db.query_one("SELECT online_tid FROM online_translation_map WHERE local_tlid = 'tl_new_row'")["online_tid"] == "ontr_new"


def test_source_delete_worker_calls_delete_and_is_idempotent_on_404(tmp_path: Path):
    db, storage, up, app, provider, worker, thr = _setup(tmp_path)
    ob.refresh_mirror(db, provider, storage, "onpid")
    rec = RecordingProvider()
    worker.provider = rec  # type: ignore[assignment]
    row = {"id": 1, "project_id": "onpid", "target_language": "", "kind": "source_delete", "ref": "onsrc1", "payload_json": "{}", "source": "automation", "attempts": 0}
    worker._push(row)
    assert ("DELETE", "/v1/sources/onsrc1", None) in rec.calls
    # 404 → 幂等成功
    row2 = dict(row, ref="onsrc_missing")
    val = worker._push(row2)
    assert val["remote_id"] is None

def test_source_create_carries_typeset_and_retry_is_idempotent(tmp_path: Path):
    db, storage, up, app, provider, worker, thr = _setup(tmp_path)
    counts = ob.refresh_mirror(db, provider, storage, "onpid")
    fmap = db.query_all("SELECT local_fid, online_fid FROM online_file_map WHERE online_pid = 'onpid'")
    local_fid = str(fmap[0]["local_fid"])
    online_fid = str(fmap[0]["online_fid"])
    slid = "s_new_tf"
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) "
            "VALUES (?, NULL, ?, 77, '新原文C', 0.1, 0.2, '[0.1,0.2,0.5,0.2,0.5,0.4,0.1,0.4]', 2, 1, 0, 'local', 0, ?, 1)",
            (slid, local_fid, int(time.time() * 1000)),
        )
        conn.execute(
            "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) "
            "VALUES ('tl_new_tf', NULL, ?, 'zh-CN', '新译文C', '', 0, ?, 1)",
            (slid, int(time.time() * 1000)),
        )
        conn.execute(
            "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_auto, weight, replacement_family_key, replacement_manual, updated_at, dirty) "
            "VALUES ('tf_new_tf', ?, ?, 'zh-CN', '新原字', '1|foo|n', 1, 'R', '2|bar|n', 0, ?, 1)",
            (str(counts["local_pid"]), slid, int(time.time() * 1000)),
        )
    from types import SimpleNamespace
    res = ob.sync_local_automation("onpid", SimpleNamespace(app=app), ob.SyncLocalIn())
    assert res["by_kind"].get("source_create", 0) == 1, res
    sc = [it for it in worker.status("onpid")["items"] if it["kind"] == "source_create"][0]
    payload = sc["payload"]
    assert len(payload.get("typeset") or []) == 1 and payload["typeset"][0]["target_id"] == "ontarget1"
    # worker 推送：source + translation + typeset；之后 dirty 清 0；重试不会重复 POST source
    rec = RecordingProvider()
    worker.provider = rec  # type: ignore[assignment]
    row = {
        "id": 1, "project_id": "onpid", "target_language": "", "kind": "source_create", "ref": slid,
        "payload_json": json.dumps(payload, ensure_ascii=False), "source": "automation", "attempts": 0,
    }
    val = worker._push(row)
    assert val["remote_id"] == "onsrc_new"
    assert any(m == "PUT" and p == "/v1/projects/onpid/typeset-fonts" and b.get("target_id") == "ontarget1" and b["items"][0]["source_id"] == "onsrc_new" for m, p, b in rec.calls), rec.calls
    assert db.query_one("SELECT dirty FROM typeset_font WHERE tlfid = 'tf_new_tf'")["dirty"] == 0
    # 重试：已存在映射 → 不再 POST 建框（只复用 online sid）
    n_post_before = sum(1 for m, p, _ in rec.calls if m == "POST" and p.endswith("/sources"))
    worker._push(row)
    n_post_after = sum(1 for m, p, _ in rec.calls if m == "POST" and p.endswith("/sources"))
    assert n_post_after == n_post_before
