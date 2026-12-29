# -*- coding: utf-8 -*-
"""task-295：本地项目集（多集）存储 —— add-only 表 `local_project_set`。

背景：此前客户端只有 1 个固定项目集 `local-project-set`「本地」（名称/简介/默认目标语言存在
workspace_meta 的 `local_project_set_profile` / `local_project_set_default_languages`），所有本地项目
默认归属它（project.project_set_sid 未使用）。用户要求本地项目也能像网页端一样拥有「项目集创建 + 项目集管理」
（多个项目集、改名/简介/默认目标语言、删除、项目归属）。本模块提供存储与视图辅助；HTTP 路由仍在
`api/v1compat.py`（与既有本地 project-sets 端点同路径，保持响应形状同构）。

表（CREATE TABLE IF NOT EXISTS，不 bump user_version）：
  local_project_set(
    id TEXT PRIMARY KEY,             -- 'local-project-set'（默认，兼容旧 id）或 'local-ps-<ULID>'
    name TEXT NOT NULL,
    intro TEXT NOT NULL DEFAULT '',
    is_default INTEGER NOT NULL DEFAULT 0,
    default_target_languages_json TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0,
    sort INTEGER NOT NULL DEFAULT 0
  )
- 首次访问时 seed 默认行 `local-project-set`：名称/简介/默认目标语言从旧 workspace_meta 的 profile /
  default_languages 迁移（旧用户已有改名/设置不丢）；表已存在而默认行缺失时会补回（is_default=1）。
- 旧项目 project.project_set_sid 为空或指向不存在的项目集 → 视为归属默认 `local-project-set`。
- 删除非默认项目集：仅当该项目集下没有本地项目时允许；默认项目集不可删；删除默认被拒绝（422）。
"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from ..ids import new_id

#: 与 v1views.LOCAL_PROJECT_SET_ID 相同（避免循环 import；此处独立常量）
DEFAULT_PROJECT_SET_ID = "local-project-set"
DEFAULT_PROJECT_SET_NAME = "本地"
_OLD_PROFILE_KEY = "local_project_set_profile"
_OLD_LANGS_KEY = "local_project_set_default_languages"

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS local_project_set (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    intro TEXT NOT NULL DEFAULT '',
    is_default INTEGER NOT NULL DEFAULT 0,
    default_target_languages_json TEXT NOT NULL DEFAULT '[]',
    created_at INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0,
    sort INTEGER NOT NULL DEFAULT 0
);
"""


def _now_ms() -> int:
    return int(time.time() * 1000)


def _old_meta(db: Any, key: str, default: Any) -> Any:
    try:
        raw = db.get_meta(key) if hasattr(db, "get_meta") else None
    except Exception:  # noqa: BLE001
        return default
    if not raw:
        return default
    try:
        val = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return val if isinstance(val, type(default)) else default


def ensure_table(db: Any) -> None:
    """建表 + seed 默认项目集（幂等）。"""
    with db.transaction() as conn:
        conn.executescript(CREATE_TABLE_SQL)
        row = conn.execute("SELECT id FROM local_project_set WHERE id = ?", (DEFAULT_PROJECT_SET_ID,)).fetchone()
        if row is None:
            profile = _old_meta(db, _OLD_PROFILE_KEY, {})
            name = DEFAULT_PROJECT_SET_NAME
            intro = ""
            if isinstance(profile, dict):
                if isinstance(profile.get("name"), str) and profile["name"].strip():
                    name = profile["name"].strip()
                if isinstance(profile.get("intro"), str):
                    intro = profile["intro"]
            langs = _old_meta(db, _OLD_LANGS_KEY, [])
            langs_json = json.dumps([str(x) for x in langs if isinstance(x, str) and x.strip()], ensure_ascii=False) if isinstance(langs, list) else "[]"
            ts = _now_ms()
            conn.execute(
                "INSERT INTO local_project_set(id, name, intro, is_default, default_target_languages_json, created_at, updated_at, sort) "
                "VALUES (?, ?, ?, 1, ?, ?, ?, 0)",
                (DEFAULT_PROJECT_SET_ID, name, intro, langs_json, ts, ts),
            )
        elif not conn.execute("SELECT 1 FROM local_project_set WHERE is_default = 1").fetchone():
            conn.execute("UPDATE local_project_set SET is_default = 1 WHERE id = ?", (DEFAULT_PROJECT_SET_ID,))


def _row_to_api(row: sqlite3.Row | Any, db: Any = None) -> dict[str, Any]:
    """`ProjectSet.to_api()` 最小子集（与 web 同形 + 本地项目数）。"""
    from . import v1views as views
    try:
        langs = json.loads(row["default_target_languages_json"] or "[]")
    except Exception:  # noqa: BLE001
        langs = []
    if not isinstance(langs, list):
        langs = []
    api = {
        "id": str(row["id"]),
        "name": str(row["name"] or DEFAULT_PROJECT_SET_NAME),
        "intro": str(row["intro"] or ""),
        "default": bool(row["is_default"]),
        "default_target_languages": [str(x) for x in langs if isinstance(x, str) and x.strip()],
        "create_time": views.iso_time(int(row["created_at"] or 0)),
        "edit_time": views.iso_time(int(row["updated_at"] or 0)),
    }
    if db is not None:
        # task-300：本地创建并上传成功的项目（uploaded_local=1 的 mirrored）仍计入本地项目集；只排除在线只读镜像
        try:
            from ..upload.project_map import ensure_uploaded_local_column  # noqa: PLC0415

            ensure_uploaded_local_column(db)
        except Exception:  # noqa: BLE001
            pass
        try:
            api["project_count"] = int(
                db.query_one(
                    "SELECT COUNT(*) AS n FROM project WHERE (mode != 'mirrored' OR (mode = 'mirrored' AND COALESCE(uploaded_local, 0) = 1)) AND COALESCE(NULLIF(project_set_sid, ''), ?) = ?",
                    (DEFAULT_PROJECT_SET_ID, api["id"]),
                )["n"]
            )
        except Exception:  # noqa: BLE001
            try:
                api["project_count"] = int(
                    db.query_one(
                        "SELECT COUNT(*) AS n FROM project WHERE mode != 'mirrored' AND COALESCE(NULLIF(project_set_sid, ''), ?) = ?",
                        (DEFAULT_PROJECT_SET_ID, api["id"]),
                    )["n"]
                )
            except Exception:  # noqa: BLE001
                api["project_count"] = 0
    return api


def list_sets(db: Any) -> list[dict[str, Any]]:
    ensure_table(db)
    rows = db.query_all("SELECT * FROM local_project_set ORDER BY is_default DESC, sort ASC, created_at ASC")
    return [_row_to_api(r, db) for r in rows]


def get_set(db: Any, set_id: str) -> dict[str, Any] | None:
    ensure_table(db)
    row = db.query_one("SELECT * FROM local_project_set WHERE id = ?", (set_id,))
    return _row_to_api(row, db) if row is not None else None


def get_set_raw(db: Any, set_id: str) -> Any:
    ensure_table(db)
    return db.query_one("SELECT * FROM local_project_set WHERE id = ?", (set_id,))


def create_set(db: Any, name: str, intro: str = "", default_target_languages: list[str] | None = None) -> dict[str, Any]:
    ensure_table(db)
    nm = (name or "").strip()
    if not nm:
        raise ValueError("项目集名称不能为空")
    ts = _now_ms()
    sid = "local-ps-" + new_id("fs")[3:]  # local-ps-<ULID>（借用已注册前缀 fs 通过本地 ID 校验）
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO local_project_set(id, name, intro, is_default, default_target_languages_json, created_at, updated_at, sort) "
            "VALUES (?, ?, ?, 0, ?, ?, ?, COALESCE((SELECT MAX(sort) + 1 FROM local_project_set), 1))",
            (sid, nm, intro or "", json.dumps(default_target_languages or [], ensure_ascii=False), ts, ts),
        )
    return get_set(db, sid) or {}


def update_set(db: Any, set_id: str, name: str | None = None, intro: str | None = None) -> dict[str, Any] | None:
    ensure_table(db)
    row = get_set_raw(db, set_id)
    if row is None:
        return None
    fields: list[str] = []
    params: list[Any] = []
    if name is not None:
        nm = name.strip()
        if not nm:
            raise ValueError("项目集名称不能为空")
        fields.append("name = ?"); params.append(nm)
    if intro is not None:
        fields.append("intro = ?"); params.append(intro)
    if fields:
        fields.append("updated_at = ?"); params.append(_now_ms()); params.append(set_id)
        with db.transaction() as conn:
            conn.execute(f"UPDATE local_project_set SET {', '.join(fields)} WHERE id = ?", tuple(params))
    return get_set(db, set_id)


def set_default_languages(db: Any, set_id: str, codes: list[str]) -> dict[str, Any] | None:
    ensure_table(db)
    row = get_set_raw(db, set_id)
    if row is None:
        return None
    with db.transaction() as conn:
        conn.execute(
            "UPDATE local_project_set SET default_target_languages_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps([str(c) for c in codes if c], ensure_ascii=False), _now_ms(), set_id),
        )
    return get_set(db, set_id)


def count_projects_in_set(db: Any, set_id: str) -> int:
    """该本地项目集下正式本地项目数（含 uploaded_local=1 的已上传镜像；只排除在线只读镜像；project_set_sid 空视为默认集）。"""
    try:
        from ..upload.project_map import ensure_uploaded_local_column  # noqa: PLC0415

        ensure_uploaded_local_column(db)
    except Exception:  # noqa: BLE001
        pass
    try:
        row = db.query_one(
            "SELECT COUNT(*) AS n FROM project WHERE (mode != 'mirrored' OR (mode = 'mirrored' AND COALESCE(uploaded_local, 0) = 1)) AND COALESCE(NULLIF(project_set_sid, ''), ?) = ?",
            (DEFAULT_PROJECT_SET_ID, set_id),
        )
    except Exception:  # noqa: BLE001 - 极旧库没有 uploaded_local 列
        row = db.query_one(
            "SELECT COUNT(*) AS n FROM project WHERE mode != 'mirrored' AND COALESCE(NULLIF(project_set_sid, ''), ?) = ?",
            (DEFAULT_PROJECT_SET_ID, set_id),
        )
    return int(row["n"]) if row is not None else 0


def delete_set(db: Any, set_id: str) -> tuple[bool, str, int]:
    """返回 (deleted, code/message_key, project_count)。默认集不可删；有项目的集不可删（非空提示）。"""
    ensure_table(db)
    row = get_set_raw(db, set_id)
    if row is None:
        return False, "NOT_FOUND", 0
    if row["is_default"] or set_id == DEFAULT_PROJECT_SET_ID:
        return False, "DEFAULT", len(list_sets(db)) and count_projects_in_set(db, set_id)
    cnt = count_projects_in_set(db, set_id)
    if cnt > 0:
        return False, f"NONEMPTY:{cnt}", cnt
    with db.transaction() as conn:
        conn.execute("DELETE FROM local_project_set WHERE id = ?", (set_id,))
    return True, "OK", 0


def effective_set_id_for_project(project_row: Any, db: Any) -> str:
    """项目归属项目集：project_set_sid 非空且在表中存在 → 它；否则默认集。"""
    raw = ""
    try:
        raw = str(project_row["project_set_sid"] or "") if project_row["project_set_sid"] is not None else ""
    except Exception:  # noqa: BLE001 - 旧行/无列
        raw = ""
    if raw:
        try:
            ensure_table(db)
            ex = db.query_one("SELECT id FROM local_project_set WHERE id = ?", (raw,))
            if ex is not None:
                return raw
        except Exception:  # noqa: BLE001
            pass
    return DEFAULT_PROJECT_SET_ID
