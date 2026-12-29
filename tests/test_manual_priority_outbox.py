# -*- coding: utf-8 -*-
"""2026-12-27 23:24 用户确认「用户自己改过的直接按照修改后的存」：
手工编辑（/api 直写线上）成功后，同一行的自动化待推 online_outbox 旧值必须作废（discarded），
避免慢队列后到覆盖用户修改。"""
from __future__ import annotations

import json
from pathlib import Path

from moeflow_client.db import Database
from moeflow_client.upload import online_workspace as ow


def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "app.db")
    with db.transaction() as conn:
        conn.executescript(ow.CREATE_TABLE_SQL)
    return db


def _add(db: Database, kind: str, ref: str, *, project="onpid", target="", payload=None) -> int:
    ts = 1
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO online_outbox(project_id, target_language, kind, ref, payload_json, source, state, attempts, next_retry_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'automation', 'pending', 0, 0, ?, ?)",
            (project, target, kind, ref, json.dumps(payload or {}, ensure_ascii=False), ts, ts),
        )
        return int(cur.lastrowid)


def _state(db: Database, row_id: int) -> str:
    return str(db.query_one("SELECT state FROM online_outbox WHERE id = ?", (row_id,))["state"])


def test_manual_translation_save_discards_pending_automation_translation(tmp_path: Path):
    db = _db(tmp_path)
    auto_tr = _add(db, "translation", "onsrc1", target="ontarget1", payload={"content": "自动旧译文", "target_id": "ontarget1"})
    other_lang = _add(db, "translation", "onsrc1", target="ontarget2", payload={"content": "自动旧译文2", "target_id": "ontarget2"})
    other_src = _add(db, "translation", "onsrc2", target="ontarget1", payload={"content": "别源", "target_id": "ontarget1"})
    n = ow.invalidate_pending_for_manual(db, "POST", "/v1/sources/onsrc1/translations", {"content": "用户新译文", "target_id": "ontarget1"})
    assert n == 1
    assert _state(db, auto_tr) == "discarded"
    assert _state(db, other_lang) == "pending"   # 另一目标语言不受影响
    assert _state(db, other_src) == "pending"    # 其它源不受影响


def test_manual_source_edit_discards_pending_source_and_delete(tmp_path: Path):
    db = _db(tmp_path)
    src_old = _add(db, "source", "onsrc1", payload={"content": "自动旧原文"})
    src_del = _add(db, "source_delete", "onsrc1", payload={})
    other = _add(db, "source", "onsrc2", payload={"content": "别源"})
    n = ow.invalidate_pending_for_manual(db, "PUT", "/v1/sources/onsrc1", {"content": "用户手改原文"})
    assert n == 2
    assert _state(db, src_old) == "discarded" and _state(db, src_del) == "discarded"
    assert _state(db, other) == "pending"


def test_manual_proofread_and_selection_and_typeset_discard(tmp_path: Path):
    db = _db(tmp_path)
    pr = _add(db, "proofread", "ontr1", payload={"proofread_content": "自动校对"})
    sel = _add(db, "selection", "onfile1", payload={"items": []})
    tf = _add(db, "typeset", "ontarget1", payload={"target_id": "ontarget1", "items": [{"source_id": "onsrc1"}]})
    tf2 = _add(db, "typeset", "ontarget2", payload={"target_id": "ontarget2", "items": [{"source_id": "onsrc1"}]})
    assert ow.invalidate_pending_for_manual(db, "PUT", "/v1/translations/ontr1", {"proofread_content": "用户手校"}) == 1
    assert _state(db, pr) == "discarded"
    assert ow.invalidate_pending_for_manual(db, "PATCH", "/v1/files/onfile1/sources", {"items": []}) == 1
    assert _state(db, sel) == "discarded"
    assert ow.invalidate_pending_for_manual(db, "PUT", "/v1/projects/onpid/typeset-fonts", {"target_id": "ontarget1", "items": []}) == 1
    assert _state(db, tf) == "discarded" and _state(db, tf2) == "pending"


def test_manual_delete_source_removes_typeset_item_and_discards_source_rows(tmp_path: Path):
    db = _db(tmp_path)
    src = _add(db, "source", "onsrc1")
    tr = _add(db, "translation", "onsrc1", target="ontarget1")
    tf = _add(db, "typeset", "ontarget1", payload={"target_id": "ontarget1", "items": [{"source_id": "onsrc1"}, {"source_id": "onsrc2"}]})
    n = ow.invalidate_pending_for_manual(db, "DELETE", "/v1/sources/onsrc1", None)
    assert n >= 2
    assert _state(db, src) == "discarded" and _state(db, tr) == "discarded"
    assert _state(db, tf) == "pending"
    payload = json.loads(db.query_one("SELECT payload_json FROM online_outbox WHERE id = ?", (tf,))["payload_json"])
    assert [it["source_id"] for it in payload["items"]] == ["onsrc2"]


def test_unknown_path_is_noop_and_missing_table_safe(tmp_path: Path):
    db = Database(tmp_path / "empty.db")
    assert ow.invalidate_pending_for_manual(db, "PUT", "/v1/projects/onpid", {"name": "x"}) == 0
    assert ow.invalidate_pending_for_manual(db, "POST", "/v1/sources/a/translations", {"target_id": "t"}) == 0
