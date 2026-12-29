# -*- coding: utf-8 -*-
"""术语库 SQLite 数据层：add-only 懒建表（**不 bump** ``user_version``）。

DDL 依据设计 ``REPORT-term-library-design.md`` §3.3，并在其上补了同步所需的列：
- ``term_set.online_tsid / online_project_id / online_team_id / online_edit_time``
- ``term_scheme.origin``（``local|online_mirror``）、``online_scid / online_edit_time``
- ``term_proposal.online_tpid / online_edit_time / updated_by``
- ``term_outbox.conflict_json``（冲突快照，供 ``conflicts/<id>:resolve`` 使用）
- ``local_project_set_online_map.online_project_set_name``

约定：
- 表名/列名 snake_case；时间列用 epoch **毫秒**（与客户端其它表一致），对外 DTO 转 ISO；
- ``term_entry`` / ``term_scheme_entry`` 硬删（A8/A9/C6 语义 = 全量替换，无 tombstone 必要）；
- ``term_set`` / ``term_scheme`` 软删（``deleted_at``），保留 ``online_*`` 映射用于推远端删除；
- 删除 ``term_set`` 级联删条目/引用；删除 ``term_scheme`` 级联删方案条目。
"""
from __future__ import annotations

import datetime as _dt
import json
import sqlite3
import time
from typing import Any

from ..ids import new_ulid
from .normalize import DEFAULT_PROJECT_SET_ID, DEFAULT_TEAM_ID

__all__ = [
    "DDL",
    "TERM_TABLES",
    "DEFAULT_TEAM_ID",
    "DEFAULT_PROJECT_SET_ID",
    "ensure_tables",
    "now_ms",
    "iso_from_ms",
    "iso_now",
    "new_tsid",
    "new_teid",
    "new_tpid",
    "new_scid",
    "new_sceid",
    "new_tselid",
    "dumps",
    "loads",
    "loads_list",
    "row_dict",
]

TERM_TABLES = (
    "term_set",
    "term_entry",
    "term_proposal",
    "term_scheme",
    "term_scheme_entry",
    "term_selection",
    "term_selection_sync",
    "local_project_set_online_map",
    "term_outbox",
    "term_sync_state",
)

DDL = """
-- 1) 项目术语集（同构线上 ProjectTermSet；tsid 本地主键，online_tsid 为线上映射）
CREATE TABLE IF NOT EXISTS term_set (
  tsid TEXT PRIMARY KEY,
  team_id TEXT NOT NULL DEFAULT 'local-team',
  pid TEXT NOT NULL,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  source_language TEXT NOT NULL,
  target_language TEXT NOT NULL,
  sync_to_project_set INTEGER NOT NULL DEFAULT 1,
  inherit_to_all_projects INTEGER NOT NULL DEFAULT 0,
  entry_count INTEGER NOT NULL DEFAULT 0,
  origin TEXT NOT NULL DEFAULT 'local',
  online_tsid TEXT,
  online_project_id TEXT,
  online_team_id TEXT,
  online_edit_time TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_by TEXT NOT NULL DEFAULT 'local',
  updated_by TEXT NOT NULL DEFAULT 'local',
  dirty INTEGER NOT NULL DEFAULT 0,
  last_synced_at INTEGER,
  deleted_at INTEGER,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_term_set_name
  ON term_set(pid, target_language, name) WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_term_set_online
  ON term_set(online_tsid) WHERE online_tsid IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_term_set_pid ON term_set(pid, target_language);
CREATE INDEX IF NOT EXISTS ix_term_set_dirty ON term_set(dirty);

-- 2) 项目术语条目（同构 + 新字段；硬删）
CREATE TABLE IF NOT EXISTS term_entry (
  teid TEXT PRIMARY KEY,
  tsid TEXT NOT NULL,
  pid TEXT NOT NULL,
  source TEXT NOT NULL,
  source_key TEXT NOT NULL,
  target TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT 'concept',
  aliases_json TEXT NOT NULL DEFAULT '[]',
  gender TEXT,
  formality TEXT,
  relations_json TEXT NOT NULL DEFAULT '[]',
  evidence_json TEXT NOT NULL DEFAULT '[]',
  enabled INTEGER NOT NULL DEFAULT 1,
  locked INTEGER NOT NULL DEFAULT 0,
  origin TEXT NOT NULL DEFAULT 'manual',
  sort INTEGER NOT NULL DEFAULT 0,
  version INTEGER NOT NULL DEFAULT 1,
  created_by TEXT NOT NULL DEFAULT 'local',
  updated_by TEXT NOT NULL DEFAULT 'local',
  online_entry_id TEXT,
  dirty INTEGER NOT NULL DEFAULT 0,
  deleted_at INTEGER,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(tsid, source_key)
);
CREATE INDEX IF NOT EXISTS ix_term_entry_pid ON term_entry(pid, source_key);
CREATE INDEX IF NOT EXISTS ix_term_entry_tsid ON term_entry(tsid, sort);

-- 3) 候选箱（LLM/手工/导入；按 pid × target × dedupe_key 聚合）
CREATE TABLE IF NOT EXISTS term_proposal (
  tpid TEXT PRIMARY KEY,
  pid TEXT NOT NULL,
  source_language TEXT NOT NULL,
  target_language TEXT NOT NULL,
  source TEXT NOT NULL,
  source_key TEXT NOT NULL,
  dedupe_key TEXT NOT NULL,
  category TEXT NOT NULL DEFAULT 'concept',
  aliases_json TEXT NOT NULL DEFAULT '[]',
  target TEXT NOT NULL DEFAULT '',
  variants_json TEXT NOT NULL DEFAULT '[]',
  confidence REAL,
  relations_json TEXT NOT NULL DEFAULT '[]',
  evidence_json TEXT NOT NULL DEFAULT '[]',
  note TEXT NOT NULL DEFAULT '',
  reject_reason TEXT NOT NULL DEFAULT '',
  occurrence_count INTEGER NOT NULL DEFAULT 1,
  page_count INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending',
  accepted_tsid TEXT,
  accepted_teid TEXT,
  origin TEXT NOT NULL DEFAULT 'llm',
  run_ids_json TEXT NOT NULL DEFAULT '[]',
  created_by TEXT NOT NULL DEFAULT 'local',
  updated_by TEXT NOT NULL DEFAULT 'local',
  online_tpid TEXT,
  online_edit_time TEXT,
  dirty INTEGER NOT NULL DEFAULT 0,
  deleted_at INTEGER,
  first_seen_at INTEGER NOT NULL,
  last_seen_at INTEGER NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(pid, target_language, dedupe_key)
);
CREATE INDEX IF NOT EXISTS ix_term_proposal_status
  ON term_proposal(pid, target_language, status);
CREATE INDEX IF NOT EXISTS ix_term_proposal_dirty ON term_proposal(dirty);

-- 4) 项目集术语方案 + 条目（同构线上 C3–C7）
CREATE TABLE IF NOT EXISTS term_scheme (
  scid TEXT PRIMARY KEY,
  team_id TEXT NOT NULL DEFAULT 'local-team',
  project_set_sid TEXT NOT NULL,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  source_language TEXT NOT NULL,
  target_language TEXT NOT NULL,
  inherit_to_all_projects INTEGER NOT NULL DEFAULT 0,
  entry_count INTEGER NOT NULL DEFAULT 0,
  origin_json TEXT NOT NULL DEFAULT '{}',
  version INTEGER NOT NULL DEFAULT 1,
  created_by TEXT NOT NULL DEFAULT 'local',
  updated_by TEXT NOT NULL DEFAULT 'local',
  origin TEXT NOT NULL DEFAULT 'local',
  online_scid TEXT,
  online_edit_time TEXT,
  online_team_id TEXT,
  online_project_set_id TEXT,
  dirty INTEGER NOT NULL DEFAULT 0,
  last_synced_at INTEGER,
  deleted_at INTEGER,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_term_scheme_name
  ON term_scheme(project_set_sid, target_language, name) WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_term_scheme_online
  ON term_scheme(online_scid) WHERE online_scid IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_term_scheme_ps ON term_scheme(project_set_sid, target_language);

CREATE TABLE IF NOT EXISTS term_scheme_entry (
  sceid TEXT PRIMARY KEY,
  scid TEXT NOT NULL,
  source TEXT NOT NULL,
  source_key TEXT NOT NULL,
  target TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL DEFAULT 'concept',
  aliases_json TEXT NOT NULL DEFAULT '[]',
  gender TEXT,
  formality TEXT,
  relations_json TEXT NOT NULL DEFAULT '[]',
  evidence_json TEXT NOT NULL DEFAULT '[]',
  origins_json TEXT NOT NULL DEFAULT '[]',
  enabled INTEGER NOT NULL DEFAULT 1,
  locked INTEGER NOT NULL DEFAULT 0,
  origin TEXT NOT NULL DEFAULT 'manual',
  sort INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  UNIQUE(scid, source_key)
);
CREATE INDEX IF NOT EXISTS ix_term_scheme_entry_scid ON term_scheme_entry(scid, sort);

-- 5) 项目显式引用（合并线上两张 selection 表为一张，kind 区分）
CREATE TABLE IF NOT EXISTS term_selection (
  tselid TEXT PRIMARY KEY,
  pid TEXT NOT NULL,
  target_language TEXT NOT NULL,
  kind TEXT NOT NULL,
  ref_id TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  UNIQUE(pid, target_language, kind, ref_id)
);

-- 5b) 显式引用同步状态（task-66）：本地选择 ↔ 线上 B2/B3 快照；避免无基线覆盖网页端引用
CREATE TABLE IF NOT EXISTS term_selection_sync (
  pid TEXT NOT NULL,
  target_language TEXT NOT NULL,
  remote_json TEXT NOT NULL DEFAULT '{}',
  dirty INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (pid, target_language)
);

-- 6) 本地项目集 ↔ 线上项目集映射（自动回填 / 手工选择）
CREATE TABLE IF NOT EXISTS local_project_set_online_map (
  local_project_set_sid TEXT PRIMARY KEY,
  online_team_id TEXT NOT NULL,
  online_project_set_id TEXT NOT NULL,
  online_project_set_name TEXT,
  source TEXT NOT NULL DEFAULT 'journal',
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);

-- 7) 术语同步队列（低量、可合并、与 manual_sync/online_outbox 解耦）
CREATE TABLE IF NOT EXISTS term_outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  op TEXT NOT NULL,
  entity TEXT NOT NULL,
  entity_id TEXT NOT NULL,
  pid TEXT,
  local_project_set_sid TEXT,
  target_language TEXT,
  payload_json TEXT NOT NULL DEFAULT '{}',
  base_rev TEXT,
  state TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_retry_at INTEGER,
  last_error TEXT,
  conflict_json TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  sent_at INTEGER
);
CREATE INDEX IF NOT EXISTS ix_term_outbox_state ON term_outbox(state, next_retry_at);
CREATE INDEX IF NOT EXISTS ix_term_outbox_entity ON term_outbox(entity, entity_id, state);

-- 8) 同步游标 / 错误（scope：项目 或 项目集）
CREATE TABLE IF NOT EXISTS term_sync_state (
  scope_key TEXT PRIMARY KEY,
  cursor TEXT,
  last_sync_at INTEGER,
  last_error TEXT,
  stats_json TEXT NOT NULL DEFAULT '{}'
);
"""


def now_ms() -> int:
    """当前 epoch 毫秒（与客户端其它表一致）。"""
    return int(time.time() * 1000)


def iso_from_ms(ms: Any) -> str | None:
    """epoch 毫秒 → UTC ISO 字符串（None/非法 → None）。"""
    try:
        value = int(ms)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return _dt.datetime.fromtimestamp(value / 1000.0, tz=_dt.timezone.utc).isoformat()


def iso_now() -> str:
    return _dt.datetime.now(tz=_dt.timezone.utc).isoformat()


def ensure_tables(db: Any) -> None:
    """幂等懒建 9 张术语表（``CREATE TABLE IF NOT EXISTS``；不 bump user_version）。"""
    if getattr(db, "_terms_ready", False):
        return
    with db.transaction() as conn:
        conn.executescript(DDL)
        # add-only 列迁移（早期开发库/上一版临时库可能没有 reject_reason；正式 `.demo` 未建过术语表）
        try:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(term_proposal)").fetchall()}
            if "reject_reason" not in cols:
                conn.execute("ALTER TABLE term_proposal ADD COLUMN reject_reason TEXT NOT NULL DEFAULT ''")
        except Exception:  # noqa: BLE001
            pass
    try:
        setattr(db, "_terms_ready", True)
    except Exception:  # noqa: BLE001 - 只读/特殊 db 包装对象：不缓存也能工作
        pass


def _new(prefix: str) -> str:
    return f"{prefix}_{new_ulid()}"


def new_tsid() -> str:
    return _new("ts")


def new_teid() -> str:
    return _new("te")


def new_tpid() -> str:
    return _new("tp")


def new_scid() -> str:
    return _new("sc")


def new_sceid() -> str:
    return _new("sce")


def new_tselid() -> str:
    return _new("tsel")


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def loads(raw: Any, default: Any = None) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def loads_list(raw: Any) -> list:
    value = loads(raw, [])
    return value if isinstance(value, list) else []


def loads_dict(raw: Any) -> dict:
    value = loads(raw, {})
    return value if isinstance(value, dict) else {}


def row_dict(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    if isinstance(row, dict):
        return dict(row)
    return {key: row[key] for key in row.keys()}
