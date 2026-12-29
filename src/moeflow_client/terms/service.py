# -*- coding: utf-8 -*-
"""本地术语库业务服务（不依赖 FastAPI；term-llm 的 automation runner 直接 import）。

覆盖：
- A1–A9 项目术语集 / 条目 CRUD（含新字段 category/aliases/gender/formality/relations/
  evidence/locked/origin；A9 旧客户端「整请求无新字段 → 保留同 source_key 既有新字段」）；
- B1–B3 候选来源 / 显式引用；
- B4 生效术语 resolver（5 层优先级，与线上 v1 语义一致；``revision = tg2:...``）；
- C1–C7 项目集已同步术语集 / 继承 / 合并方案（快照）；
- D1–D8 候选箱（LLM 摘录聚合、人工修改、采纳/忽略/批量、auto 审核）。

约定：所有函数首参 ``db``（``moeflow_client.db.Database``）；业务错误抛
``terms.errors.TermError``（数值 code 对齐线上）；返回值均为可 JSON 序列化的 dict/list。
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from typing import Any, Iterable

from ..db import now_ms as _now_ms_global
from . import records as rec
from .db import (
    dumps,
    ensure_tables,
    iso_from_ms,
    iso_now,
    loads_dict,
    loads_list,
    new_scid,
    new_sceid,
    new_teid,
    new_tpid,
    new_tselid,
    new_tsid,
)
from .errors import (
    CODE_INHERIT_NOT_ALLOWED,
    CODE_LANGUAGE_PAIR_INVALID,
    CODE_ONLINE_MIRROR_READONLY,
    CODE_PROJECT_NOT_EXIST,
    CODE_PROJECT_SET_NOT_EXIST,
    CODE_PROPOSAL_ACCEPT_CONFLICT,
    CODE_PROPOSAL_NOT_EXIST,
    CODE_PROPOSAL_STATE_INVALID,
    CODE_REQUEST_EMPTY,
    CODE_REQUEST_INVALID,
    CODE_SCHEME_CONFLICT,
    CODE_SCHEME_NAME_CONFLICT,
    CODE_SCHEME_NOT_EXIST,
    CODE_SCHEME_NOT_MERGEABLE,
    CODE_SELECTION_INVALID,
    CODE_TARGET_NOT_EXIST,
    CODE_TERM_DUPLICATE,
    CODE_TERM_ENTRY_NOT_EXIST,
    CODE_TERM_SET_NAME_CONFLICT,
    CODE_TERM_SET_NOT_EXIST,
    TermError,
)
from .normalize import (
    CATEGORIES,
    DEFAULT_PROJECT_SET_ID,
    DEFAULT_TEAM_ID,
    FORMALITIES,
    GENDERS,
    MAX_ALIAS_LENGTH,
    MAX_ALIASES,
    MAX_EVIDENCE,
    MAX_LLM_EVIDENCE_QUOTE,
    MAX_LLM_TERM_SOURCE,
    MAX_LLM_TERM_TARGET,
    MAX_PROPOSALS_PER_BATCH,
    MAX_PROPOSALS_PER_INGEST,
    MAX_RELATIONS,
    MAX_SCHEME_ENTRIES,
    MAX_TERM_ENTRIES_PER_SET,
    MAX_TERM_NOTE_LENGTH,
    MAX_TERM_SELECTIONS_PER_TARGET,
    MAX_TERM_SETS_PER_MERGE,
    MAX_TERM_SOURCE_LENGTH,
    MAX_TERM_TARGET_LENGTH,
    MAX_VARIANTS,
    ORIGINS,
    PRIORITY_INHERITED_TERM_SCHEME,
    PRIORITY_INHERITED_TERM_SET,
    PRIORITY_OWN_TERM_SET,
    PRIORITY_SELECTED_TERM_SCHEME,
    PRIORITY_SELECTED_TERM_SET,
    PROPOSAL_STATUSES,
    RELATION_KINDS,
    dedupe_key_of,
    normalize_match,
    normalize_source,
    source_key_of,
)

logger = logging.getLogger("moeflow_client.terms.service")

__all__ = [
    # 常量（供 term-llm / API 复用）
    "DEFAULT_TEAM_ID",
    "DEFAULT_PROJECT_SET_ID",
    "CATEGORIES",
    "GENDERS",
    "FORMALITIES",
    "RELATION_KINDS",
    "ORIGINS",
    "PROPOSAL_STATUSES",
    "TermError",
    # 上下文 / 工具
    "project_target_languages",
    "resolve_query_target",
    "effective_project_set_id",
    "normalize_source",
    "normalize_match",
    "dedupe_key_of",
    # A: 术语集 / 条目
    "list_term_sets",
    "get_term_set",
    "create_term_set",
    "update_term_set",
    "delete_term_set",
    "list_entries",
    "get_entry",
    "create_entry",
    "update_entry",
    "delete_entry",
    "replace_entries",
    # B: 候选来源 / 引用 / glossary
    "get_term_selections",
    "build_term_candidates",
    "replace_term_selections",
    "resolve_effective_glossary",
    # C: 项目集
    "list_synced_term_sets",
    "set_term_set_inherit",
    "list_schemes",
    "get_scheme",
    "create_scheme",
    "update_scheme",
    "delete_scheme",
    # D: 候选
    "list_term_proposals",
    "list_pending_proposals",
    "get_proposal",
    "ingest_llm_terms",
    "update_proposal",
    "accept_proposal",
    "accept_proposals",
    "auto_accept_pending",
    "reject_proposal",
    "reject_proposals",
    "reopen_proposal",
]

MAX_TERM_SET_NAME_LENGTH = 64
MAX_SCHEME_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024
DEFAULT_LANDING_SET_PREFIX = "LLM 摘录"
CONFLICT_SET_SUFFIX = "冲突保留"

_NEW_FIELD_KEYS = ("category", "aliases", "gender", "formality", "relations", "evidence", "locked", "origin")
_ENTRY_UPDATE_KEYS = ("source", "target", "note", "enabled", "sort") + _NEW_FIELD_KEYS

#: 方便测试/调用方 monkeypatch 的时钟（默认 db.now_ms）
def _now() -> int:
    return int(_now_ms_global())


# =====================================================================
# 基础工具：项目 / 目标语言 / 项目集 / 术语集 / 方案 定位
# =====================================================================


def _invalid(message: str, **extra: Any) -> TermError:
    detail = {k: v for k, v in extra.items() if v is not None}
    return TermError(422, CODE_REQUEST_INVALID, message, detail=detail or None)


def _project_row(db: Any, pid: str) -> Any:
    row = db.query_one("SELECT * FROM project WHERE pid = ?", (str(pid),))
    if row is None:
        raise TermError(404, CODE_PROJECT_NOT_EXIST, f"项目不存在: {pid}")
    return row


def _project_name(db: Any, pid: str) -> str:
    row = db.query_one("SELECT name FROM project WHERE pid = ?", (str(pid),))
    return str(row["name"]) if row is not None else ""


def project_target_languages(db: Any, pid: str) -> list[str]:
    """项目目标语言列表（``project.target_languages_json``）。"""
    row = _project_row(db, pid)
    raw = loads_list(row["target_languages_json"])
    return [str(x) for x in raw if isinstance(x, str) and x.strip()]


def _targets_of(project_row: Any) -> list[str]:
    raw = loads_list(project_row["target_languages_json"])
    return [str(x) for x in raw if isinstance(x, str) and x.strip()]


def resolve_query_target(db: Any, pid: str, target: Any, *, required: bool = False) -> str | None:
    """解析 ``?target=``：缺省取第一个目标语言；传了但不在项目目标语言 → 4024。"""
    project = _project_row(db, pid)
    targets = _targets_of(project)
    if target is None or (isinstance(target, str) and not target.strip()):
        if required:
            raise TermError(422, CODE_REQUEST_EMPTY, "缺少 target 参数")
        return targets[0] if targets else None
    value = str(target).strip()
    if value not in targets:
        raise TermError(422, CODE_TARGET_NOT_EXIST, f"目标语言不在项目目标语言中: {value}")
    return value


def _project_set_row(db: Any, psid: str) -> Any | None:
    try:
        return db.query_one("SELECT * FROM local_project_set WHERE id = ?", (str(psid),))
    except sqlite3.OperationalError:
        return None


def effective_project_set_id(db: Any, pid: str) -> str:
    """项目的有效本地项目集 id：``project.project_set_sid``（存在）否则默认集。"""
    row = db.query_one("SELECT project_set_sid FROM project WHERE pid = ?", (str(pid),))
    psid = str(row["project_set_sid"] or "").strip() if row is not None else ""
    if not psid:
        return DEFAULT_PROJECT_SET_ID
    if psid == DEFAULT_PROJECT_SET_ID:
        return psid
    try:
        ps = _project_set_row(db, psid)
    except Exception:  # noqa: BLE001
        return psid
    if ps is not None:
        return psid
    # 表不存在（极端单测夹具）→ 保留原值；表存在但行缺失 → 回落默认集
    try:
        db.query_one("SELECT 1 FROM local_project_set LIMIT 1")
    except sqlite3.OperationalError:
        return psid
    return DEFAULT_PROJECT_SET_ID


def _assert_project_set_exists(db: Any, psid: str) -> Any | None:
    """校验本地项目集存在（默认集始终合法）；返回项目集行或 None。"""
    if not psid:
        raise TermError(404, CODE_PROJECT_SET_NOT_EXIST, "项目集不存在")
    if psid == DEFAULT_PROJECT_SET_ID:
        return _project_set_row(db, psid)
    row = _project_set_row(db, psid)
    if row is None:
        raise TermError(404, CODE_PROJECT_SET_NOT_EXIST, f"项目集不存在: {psid}")
    return row


def _effective_psid_map(db: Any) -> dict[str, str]:
    """所有项目的有效项目集映射（供 resolver / 已同步集 / 继承判断）。"""
    local_set_ids: set[str] = set()
    try:
        for row in db.query_all("SELECT id FROM local_project_set"):
            local_set_ids.add(str(row["id"]))
    except sqlite3.OperationalError:
        local_set_ids = set()
    out: dict[str, str] = {}
    for row in db.query_all("SELECT pid, project_set_sid FROM project"):
        psid = str(row["project_set_sid"] or "").strip()
        if not psid:
            out[str(row["pid"])] = DEFAULT_PROJECT_SET_ID
        elif psid == DEFAULT_PROJECT_SET_ID or psid in local_set_ids or not local_set_ids:
            out[str(row["pid"])] = psid
        else:
            out[str(row["pid"])] = DEFAULT_PROJECT_SET_ID
    return out


def _term_set_row(db: Any, tsid: str, *, include_deleted: bool = False) -> Any:
    row = db.query_one("SELECT * FROM term_set WHERE tsid = ?", (str(tsid),))
    if row is None or (not include_deleted and row["deleted_at"] is not None):
        raise TermError(404, CODE_TERM_SET_NOT_EXIST, f"项目术语集不存在: {tsid}")
    return row


def _term_set_row_in_project(db: Any, pid: str, tsid: str, *, include_deleted: bool = False) -> Any:
    row = _term_set_row(db, tsid, include_deleted=include_deleted)
    if str(row["pid"]) != str(pid):
        raise TermError(404, CODE_TERM_SET_NOT_EXIST, f"项目术语集不存在: {tsid}")
    return row


def _require_local_term_set(row: Any) -> None:
    if (row["origin"] or "local") != "local":
        raise TermError(
            403,
            CODE_ONLINE_MIRROR_READONLY,
            "线上镜像术语集只读；请在网页端或线上项目修改",
        )


def _scheme_row(db: Any, scid: str, *, include_deleted: bool = False) -> Any:
    row = db.query_one("SELECT * FROM term_scheme WHERE scid = ?", (str(scid),))
    if row is None or (not include_deleted and row["deleted_at"] is not None):
        raise TermError(404, CODE_SCHEME_NOT_EXIST, f"术语方案不存在: {scid}")
    return row


def _scheme_row_in_project_set(db: Any, psid: str, scid: str, *, include_deleted: bool = False) -> Any:
    row = _scheme_row(db, scid, include_deleted=include_deleted)
    if str(row["project_set_sid"]) != str(psid):
        raise TermError(404, CODE_SCHEME_NOT_EXIST, f"术语方案不存在: {scid}")
    return row


def _require_local_scheme(row: Any) -> None:
    if (row["origin"] or "local") != "local":
        raise TermError(
            403,
            CODE_ONLINE_MIRROR_READONLY,
            "线上镜像术语方案只读；请在网页端或线上项目集修改",
        )


def _enqueue_set(db: Any, tsid: str) -> None:
    try:
        from . import sync as term_sync  # noqa: PLC0415

        term_sync.enqueue_term_set(db, tsid)
    except Exception:  # noqa: BLE001 - 同步入队失败不阻断本地写
        logger.debug("enqueue term_set failed tsid=%s", tsid, exc_info=True)


def _enqueue_scheme(db: Any, scid: str) -> None:
    try:
        from . import sync as term_sync  # noqa: PLC0415

        term_sync.enqueue_term_scheme(db, scid)
    except Exception:  # noqa: BLE001
        logger.debug("enqueue term_scheme failed scid=%s", scid, exc_info=True)


def _enqueue_proposals(db: Any, pid: str, target_language: str | None) -> None:
    try:
        from . import sync as term_sync  # noqa: PLC0415

        term_sync.enqueue_proposals(db, pid, target_language)
    except Exception:  # noqa: BLE001
        logger.debug("enqueue proposals failed pid=%s", pid, exc_info=True)


def _enqueue_selection(db: Any, pid: str, target_language: str) -> None:
    """task-66：显式引用写入后标记 dirty 并入队（仅已绑定线上项目）。"""
    try:
        from . import sync as term_sync  # noqa: PLC0415

        term_sync.enqueue_selection(db, pid, target_language)
    except Exception:  # noqa: BLE001 - 同步入队失败不阻断本地写
        logger.debug("enqueue selection failed pid=%s target=%s", pid, target_language, exc_info=True)


def _bump_set(conn: sqlite3.Connection, tsid: str, now: int, *, dirty: bool = True) -> None:
    """写路径统一维护术语集：entry_count / edit_time / version / dirty。"""
    conn.execute(
        "UPDATE term_set SET entry_count = (SELECT COUNT(*) FROM term_entry WHERE tsid = ? AND deleted_at IS NULL), "
        "updated_at = ?, version = version + 1, dirty = CASE WHEN ? = 1 THEN 1 ELSE dirty END WHERE tsid = ?",
        (tsid, now, 1 if dirty else 0, tsid),
    )


def _bump_scheme(conn: sqlite3.Connection, scid: str, now: int, *, dirty: bool = True) -> None:
    conn.execute(
        "UPDATE term_scheme SET entry_count = (SELECT COUNT(*) FROM term_scheme_entry WHERE scid = ?), "
        "updated_at = ?, version = version + 1, dirty = CASE WHEN ? = 1 THEN 1 ELSE dirty END WHERE scid = ?",
        (scid, now, 1 if dirty else 0, scid),
    )


# =====================================================================
# 字段归一 / 校验
# =====================================================================


def _clean_text(value: Any, *, field: str, max_length: int, required: bool = False, allow_none: bool = False) -> str:
    if value is None:
        if required:
            raise _invalid(f"{field} 不能为空", field=field)
        return "" if allow_none else ""
    if not isinstance(value, str):
        raise _invalid(f"{field} 必须是字符串", field=field)
    text = value.strip()
    if required and not text:
        raise _invalid(f"{field} 不能为空", field=field)
    if len(text) > max_length:
        raise _invalid(f"{field} 最多 {max_length} 个字符", field=field)
    return text


def _clean_bool(value: Any, *, field: str, default: bool | None = None) -> bool | None:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise _invalid(f"{field} 必须是布尔值", field=field)
    return value


def _clean_int(value: Any, *, field: str, default: int | None = None) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(f"{field} 必须是整数", field=field)
    return int(value)


def _coerce_category(value: Any, *, strict: bool = True) -> str:
    if value is None or value == "":
        return "concept"
    if not isinstance(value, str):
        if strict:
            raise _invalid("category 必须是字符串", field="category")
        return "concept"
    value = value.strip()
    if value in CATEGORIES:
        return value
    if strict:
        raise _invalid(f"category 不合法: {value}", field="category")
    return "concept"


def _coerce_gender(value: Any, *, strict: bool = True) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.strip() in GENDERS:
        return value.strip()
    if strict:
        raise _invalid(f"gender 不合法: {value}", field="gender")
    return None


def _coerce_formality(value: Any, *, strict: bool = True) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.strip() in FORMALITIES:
        return value.strip()
    if strict:
        raise _invalid(f"formality 不合法: {value}", field="formality")
    return None


def _coerce_origin(value: Any, *, strict: bool = True, default: str = "manual") -> str:
    if value is None or value == "":
        return default
    if isinstance(value, str) and value.strip() in ORIGINS:
        return value.strip()
    if strict:
        raise _invalid(f"origin 不合法: {value}", field="origin")
    return default


def _clean_aliases(raw: Any, *, source: str = "", strict: bool = True) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        if strict:
            raise _invalid("aliases 必须是数组", field="aliases")
        return []
    source_key = source_key_of(source)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            if strict:
                raise _invalid("aliases 每项必须是字符串", field="aliases")
            continue
        text = item.strip()
        if not text:
            continue
        if len(text) > MAX_ALIAS_LENGTH:
            if strict:
                raise _invalid(f"别名最多 {MAX_ALIAS_LENGTH} 个字符", field="aliases")
            text = text[:MAX_ALIAS_LENGTH]
        key = source_key_of(text)
        if key == source_key or key in seen:
            continue
        seen.add(key)
        out.append(text)
    if len(out) > MAX_ALIASES:
        if strict:
            raise _invalid(f"别名最多 {MAX_ALIASES} 个", field="aliases")
        out = out[:MAX_ALIASES]
    return out


def _clean_relations(raw: Any, *, strict: bool = True) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        if strict:
            raise _invalid("relations 必须是数组", field="relations")
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            if strict:
                raise _invalid("relations 每项必须是对象", field="relations")
            continue
        rel: dict[str, Any] = {}
        for key in ("speaker", "addressee", "target", "note"):
            value = item.get(key)
            if value is None:
                rel[key] = None
            elif isinstance(value, str):
                rel[key] = value.strip() or None
            else:
                if strict:
                    raise _invalid(f"relations.{key} 必须是字符串", field="relations")
                rel[key] = None
        kind = item.get("kind")
        if kind is None or kind == "":
            rel["kind"] = None
        elif isinstance(kind, str) and kind.strip() in RELATION_KINDS:
            rel["kind"] = kind.strip()
        else:
            if strict:
                raise _invalid(f"relations.kind 不合法: {kind}", field="relations")
            rel["kind"] = None
        formality = item.get("formality")
        if formality is None or formality == "":
            rel["formality"] = None
        elif isinstance(formality, str) and formality.strip() in FORMALITIES:
            rel["formality"] = formality.strip()
        else:
            if strict:
                raise _invalid(f"relations.formality 不合法: {formality}", field="relations")
            rel["formality"] = None
        if not any(rel.get(k) for k in ("speaker", "addressee", "kind", "formality", "target", "note")):
            continue
        key = dumps(rel)
        if key in seen:
            continue
        seen.add(key)
        out.append(rel)
    if len(out) > MAX_RELATIONS:
        if strict:
            raise _invalid(f"relations 最多 {MAX_RELATIONS} 条", field="relations")
        out = out[:MAX_RELATIONS]
    return out


def _clean_evidence(raw: Any, *, strict: bool = True, cap: int = MAX_EVIDENCE) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        if strict:
            raise _invalid("evidence 必须是数组", field="evidence")
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple] = set()
    for item in raw:
        if not isinstance(item, dict):
            if strict:
                raise _invalid("evidence 每项必须是对象", field="evidence")
            continue
        cleaned: dict[str, Any] = {}
        for key in ("fid", "file_id", "slid", "run_id", "source"):
            value = item.get(key)
            if value is None or value == "":
                continue
            if not isinstance(value, (str, int)):
                if strict:
                    raise _invalid(f"evidence.{key} 必须是字符串", field="evidence")
                continue
            cleaned[key] = str(value).strip()
        for key in ("page", "i"):
            value = item.get(key)
            if value is None or value == "":
                continue
            if isinstance(value, bool):
                if strict:
                    raise _invalid(f"evidence.{key} 必须是整数", field="evidence")
                continue
            try:
                cleaned[key] = int(value)
            except (TypeError, ValueError):
                if strict:
                    raise _invalid(f"evidence.{key} 必须是整数", field="evidence")
        quote = item.get("quote")
        if quote is not None:
            if not isinstance(quote, str):
                if strict:
                    raise _invalid("evidence.quote 必须是字符串", field="evidence")
            else:
                cleaned["quote"] = quote.strip()[:MAX_LLM_EVIDENCE_QUOTE]
        if not cleaned:
            continue
        if cleaned.get("fid") or cleaned.get("i") is not None or cleaned.get("run_id"):
            key = ("a", cleaned.get("fid"), cleaned.get("i"), cleaned.get("run_id"))
        else:
            key = ("b", cleaned.get("page"), cleaned.get("quote"), cleaned.get("source"), cleaned.get("run_id"))
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
    if len(out) > cap:
        if strict:
            raise _invalid(f"evidence 最多 {cap} 条", field="evidence")
        out = out[:cap]
    return out


def _merge_evidence(existing: list[dict], incoming: list[dict], *, cap: int = MAX_EVIDENCE) -> list[dict]:
    """合并证据：按 (fid,i,run_id) 或 (page,quote,source,run_id) 去重；保留最新 cap 条。"""
    merged: list[dict] = []
    seen: set[tuple] = set()
    for item in list(existing or []) + list(incoming or []):
        if not isinstance(item, dict):
            continue
        if item.get("fid") or item.get("i") is not None or item.get("run_id"):
            key = ("a", item.get("fid"), item.get("i"), item.get("run_id"))
        else:
            key = ("b", item.get("page"), item.get("quote"), item.get("source"), item.get("run_id"))
        if key in seen:
            continue
        seen.add(key)
        merged.append(dict(item))
    if len(merged) > cap:
        merged = merged[-cap:]
    return merged


def _merge_aliases(existing: list[str], incoming: list[str], *, source: str, source_key: str = "") -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    key_src = source_key_of(source)
    for item in list(existing or []) + list(incoming or []):
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text or len(text) > MAX_ALIAS_LENGTH:
            continue
        key = source_key_of(text)
        if key == key_src or key == source_key or key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= MAX_ALIASES:
            break
    return out


def _merge_relations(existing: list[dict], incoming: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for item in list(existing or []) + list(incoming or []):
        if not isinstance(item, dict):
            continue
        rel = {k: item.get(k) for k in ("speaker", "addressee", "kind", "formality", "target", "note")}
        if not any(rel.values()):
            continue
        key = dumps(rel)
        if key in seen:
            continue
        seen.add(key)
        out.append(rel)
        if len(out) >= MAX_RELATIONS:
            break
    return out


def _normalize_new_fields(raw: dict, *, source: str, strict: bool = True) -> dict[str, Any]:
    """从请求体提取「新字段」（仅出现过的 key），已归一化。"""
    fields: dict[str, Any] = {}
    if "category" in raw and raw["category"] is not None:
        fields["category"] = _coerce_category(raw["category"], strict=strict)
    if "aliases" in raw and raw["aliases"] is not None:
        fields["aliases"] = _clean_aliases(raw["aliases"], source=source, strict=strict)
    if "gender" in raw:
        fields["gender"] = _coerce_gender(raw["gender"], strict=strict)
    if "formality" in raw:
        fields["formality"] = _coerce_formality(raw["formality"], strict=strict)
    if "relations" in raw and raw["relations"] is not None:
        fields["relations"] = _clean_relations(raw["relations"], strict=strict)
    if "evidence" in raw and raw["evidence"] is not None:
        fields["evidence"] = _clean_evidence(raw["evidence"], strict=strict)
    if "locked" in raw and raw["locked"] is not None:
        value = _clean_bool(raw["locked"], field="locked")
        fields["locked"] = bool(value)
    if "origin" in raw and raw["origin"] is not None:
        fields["origin"] = _coerce_origin(raw["origin"], strict=strict)
    return fields


def _entry_defaults_new() -> dict[str, Any]:
    return {
        "category": "concept",
        "aliases": [],
        "gender": None,
        "formality": None,
        "relations": [],
        "evidence": [],
        "locked": False,
        "origin": "manual",
    }


def _validate_batch_entry(raw: Any, *, index: int, strict: bool = True) -> dict[str, Any]:
    """A9 / C6 批量项校验：返回完整条目字段（含默认值）。"""
    row = index + 1
    if not isinstance(raw, dict):
        raise _invalid(f"第 {row} 行格式错误", index=index)
    source = raw.get("source")
    target = raw.get("target")
    if not isinstance(source, str) or not source.strip():
        raise _invalid(f"第 {row} 行原文不能为空", index=index)
    if not isinstance(target, str) or not target.strip():
        raise _invalid(f"第 {row} 行译文不能为空", index=index)
    source = source.strip()
    target = target.strip()
    if len(source) > MAX_TERM_SOURCE_LENGTH:
        raise _invalid(f"第 {row} 行原文最多 {MAX_TERM_SOURCE_LENGTH} 个字符", index=index)
    if len(target) > MAX_TERM_TARGET_LENGTH:
        raise _invalid(f"第 {row} 行译文最多 {MAX_TERM_TARGET_LENGTH} 个字符", index=index)
    note = raw.get("note")
    if note is None:
        note = ""
    if not isinstance(note, str):
        raise _invalid(f"第 {row} 行备注格式错误", index=index)
    note = note.strip()
    if len(note) > MAX_TERM_NOTE_LENGTH:
        raise _invalid(f"第 {row} 行备注最多 {MAX_TERM_NOTE_LENGTH} 个字符", index=index)
    enabled = raw.get("enabled")
    if enabled is None:
        enabled = True
    if not isinstance(enabled, bool):
        raise _invalid(f"第 {row} 行启用标记必须是布尔值", index=index)
    new_fields = _entry_defaults_new()
    try:
        new_fields.update(_normalize_new_fields(raw, source=source, strict=strict))
    except TermError as exc:
        raise _invalid(f"第 {row} 行字段不合法: {exc.message}", index=index) from exc
    return {
        "source": source,
        "source_key": source_key_of(source),
        "target": target,
        "note": note,
        "enabled": bool(enabled),
        **new_fields,
    }


def _validate_batch_items(raw_items: Any, *, max_count: int, what: str = "条目") -> list[dict[str, Any]]:
    if not isinstance(raw_items, list):
        raise _invalid(f"{what} 必须是数组")
    if len(raw_items) > max_count:
        raise _invalid(f"最多 {max_count} 条{what}")
    items: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for index, raw in enumerate(raw_items):
        item = _validate_batch_entry(raw, index=index, strict=True)
        key = item["source_key"]
        if key in seen:
            raise TermError(
                409,
                CODE_TERM_DUPLICATE,
                f"第 {index + 1} 行与第 {seen[key] + 1} 行原文重复",
                detail={"index": index, "first_index": seen[key], "source": item["source"]},
            )
        seen[key] = index
        items.append(item)
    return items


# =====================================================================
# A1–A4 项目术语集
# =====================================================================


def list_term_sets(db: Any, pid: str, target_language: str | None = None) -> list[dict[str, Any]]:
    ensure_tables(db)
    project = _project_row(db, pid)
    name = str(project["name"] or "")
    sql = "SELECT * FROM term_set WHERE pid = ? AND deleted_at IS NULL"
    params: list[Any] = [str(pid)]
    if target_language:
        sql += " AND target_language = ?"
        params.append(str(target_language))
    sql += " ORDER BY target_language, name"
    return [rec.term_set_to_api(row, name) for row in db.query_all(sql, params)]


def get_term_set(db: Any, tsid: str, *, pid: str | None = None) -> dict[str, Any]:
    ensure_tables(db)
    row = _term_set_row(db, tsid)
    if pid is not None and str(row["pid"]) != str(pid):
        raise TermError(404, CODE_TERM_SET_NOT_EXIST, f"项目术语集不存在: {tsid}")
    return rec.term_set_to_api(row, _project_name(db, str(row["pid"])))


def create_term_set(db: Any, pid: str, data: dict[str, Any]) -> dict[str, Any]:
    ensure_tables(db)
    project = _project_row(db, pid)
    if not isinstance(data, dict):
        raise _invalid("请求体必须是对象")
    for key in ("source_language", "inherit_to_all_projects"):
        if key in data:
            raise _invalid(f"{key} 不能在此接口指定", field=key)
    name = _clean_text(data.get("name"), field="name", max_length=MAX_TERM_SET_NAME_LENGTH, required=True)
    target = data.get("target_language")
    if not isinstance(target, str) or not target.strip():
        raise _invalid("target_language 必填", field="target_language")
    target = target.strip()
    targets = _targets_of(project)
    if target not in targets:
        raise TermError(422, CODE_TARGET_NOT_EXIST, f"目标语言不在项目目标语言中: {target}")
    description = _clean_text(data.get("description") or "", field="description", max_length=MAX_DESCRIPTION_LENGTH)
    sync_flag = _clean_bool(data.get("sync_to_project_set"), field="sync_to_project_set", default=True)
    now = _now()
    with db.transaction() as conn:
        dup = conn.execute(
            "SELECT tsid FROM term_set WHERE pid = ? AND target_language = ? AND name = ? AND deleted_at IS NULL",
            (str(pid), target, name),
        ).fetchone()
        if dup is not None:
            raise TermError(409, CODE_TERM_SET_NAME_CONFLICT, f"同一项目同一目标语言下已存在术语集: {name}")
        tsid = new_tsid()
        conn.execute(
            "INSERT INTO term_set(tsid, team_id, pid, name, description, source_language, target_language, "
            "sync_to_project_set, inherit_to_all_projects, entry_count, origin, version, created_by, updated_by, "
            "dirty, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 'local', 1, 'local', 'local', 1, ?, ?)",
            (
                tsid,
                DEFAULT_TEAM_ID,
                str(pid),
                name,
                description,
                str(project["source_language"] or ""),
                target,
                1 if sync_flag else 0,
                now,
                now,
            ),
        )
    row = _term_set_row(db, tsid)
    _enqueue_set(db, tsid)
    return {"message": "创建成功", "term_set": rec.term_set_to_api(row, str(project["name"] or ""))}


def update_term_set(db: Any, tsid: str, data: dict[str, Any], *, pid: str | None = None) -> dict[str, Any]:
    ensure_tables(db)
    row = _term_set_row(db, tsid)
    if pid is not None and str(row["pid"]) != str(pid):
        raise TermError(404, CODE_TERM_SET_NOT_EXIST, f"项目术语集不存在: {tsid}")
    _require_local_term_set(row)
    if not isinstance(data, dict):
        raise _invalid("请求体必须是对象")
    for key in ("source_language", "target_language", "inherit_to_all_projects"):
        if key in data:
            raise _invalid(
                f"{key} 不可修改" + ("（继承勾选走项目集 inherit 接口）" if key == "inherit_to_all_projects" else ""),
                field=key,
            )
    updates: list[str] = []
    params: list[Any] = []
    if "name" in data and data["name"] is not None:
        name = _clean_text(data["name"], field="name", max_length=MAX_TERM_SET_NAME_LENGTH, required=True)
        dup = db.query_one(
            "SELECT tsid FROM term_set WHERE pid = ? AND target_language = ? AND name = ? AND tsid != ? AND deleted_at IS NULL",
            (str(row["pid"]), str(row["target_language"]), name, tsid),
        )
        if dup is not None:
            raise TermError(409, CODE_TERM_SET_NAME_CONFLICT, f"同一项目同一目标语言下已存在术语集: {name}")
        updates.append("name = ?")
        params.append(name)
    if "description" in data and data["description"] is not None:
        updates.append("description = ?")
        params.append(_clean_text(data["description"], field="description", max_length=MAX_DESCRIPTION_LENGTH))
    if "sync_to_project_set" in data and data["sync_to_project_set"] is not None:
        sync_flag = _clean_bool(data["sync_to_project_set"], field="sync_to_project_set")
        updates.append("sync_to_project_set = ?")
        params.append(1 if sync_flag else 0)
        if not sync_flag:
            updates.append("inherit_to_all_projects = 0")
    if not updates:
        return {"message": "没有可修改的字段", "term_set": rec.term_set_to_api(row, _project_name(db, str(row["pid"])))}
    now = _now()
    updates.extend(["updated_at = ?", "version = version + 1", "dirty = 1", "updated_by = 'local'"])
    params.extend([now, tsid])
    with db.transaction() as conn:
        conn.execute(f"UPDATE term_set SET {', '.join(updates)} WHERE tsid = ?", params)  # noqa: S608 - 列名内部常量
    row = _term_set_row(db, tsid)
    _enqueue_set(db, tsid)
    return {"message": "修改成功", "term_set": rec.term_set_to_api(row, _project_name(db, str(row["pid"])))}


def delete_term_set(db: Any, tsid: str, *, pid: str | None = None) -> dict[str, Any]:
    ensure_tables(db)
    row = _term_set_row(db, tsid)
    if pid is not None and str(row["pid"]) != str(pid):
        raise TermError(404, CODE_TERM_SET_NOT_EXIST, f"项目术语集不存在: {tsid}")
    _require_local_term_set(row)
    now = _now()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE term_set SET deleted_at = ?, updated_at = ?, version = version + 1, dirty = 1 WHERE tsid = ?",
            (now, now, tsid),
        )
        conn.execute("DELETE FROM term_entry WHERE tsid = ?", (tsid,))
        conn.execute("DELETE FROM term_selection WHERE kind = 'term_set' AND ref_id = ?", (tsid,))
    _enqueue_set(db, tsid)
    return {"message": "删除成功"}


# =====================================================================
# A5–A9 条目
# =====================================================================


def _entry_row(db: Any, teid: str, *, tsid: str | None = None) -> Any:
    row = db.query_one("SELECT * FROM term_entry WHERE teid = ?", (str(teid),))
    if row is None or row["deleted_at"] is not None:
        raise TermError(404, CODE_TERM_ENTRY_NOT_EXIST, f"术语条目不存在: {teid}")
    if tsid is not None and str(row["tsid"]) != str(tsid):
        raise TermError(404, CODE_TERM_ENTRY_NOT_EXIST, f"术语条目不存在: {teid}")
    return row


def get_entry(db: Any, teid: str, *, tsid: str | None = None) -> dict[str, Any]:
    ensure_tables(db)
    return rec.entry_to_api(_entry_row(db, teid, tsid=tsid))


def list_entries(
    db: Any,
    tsid: str,
    *,
    q: str | None = None,
    enabled: bool | None = None,
    pid: str | None = None,
) -> list[dict[str, Any]]:
    ensure_tables(db)
    row = _term_set_row(db, tsid)
    if pid is not None and str(row["pid"]) != str(pid):
        raise TermError(404, CODE_TERM_SET_NOT_EXIST, f"项目术语集不存在: {tsid}")
    sql = "SELECT * FROM term_entry WHERE tsid = ? AND deleted_at IS NULL"
    params: list[Any] = [str(tsid)]
    if enabled is not None:
        sql += " AND enabled = ?"
        params.append(1 if enabled else 0)
    sql += " ORDER BY sort, created_at, teid"
    rows = db.query_all(sql, params)
    if q:
        needle = str(q).strip().lower()
        if needle:
            filtered = []
            for r in rows:
                hay = [str(r["source"] or ""), str(r["target"] or ""), str(r["note"] or "")]
                hay.extend(str(x) for x in loads_list(r["aliases_json"]))
                if any(needle in h.lower() for h in hay):
                    filtered.append(r)
            rows = filtered
    return [rec.entry_to_api(r) for r in rows]


def create_entry(db: Any, tsid: str, data: dict[str, Any], *, pid: str | None = None) -> dict[str, Any]:
    ensure_tables(db)
    set_row = _term_set_row(db, tsid)
    if pid is not None and str(set_row["pid"]) != str(pid):
        raise TermError(404, CODE_TERM_SET_NOT_EXIST, f"项目术语集不存在: {tsid}")
    _require_local_term_set(set_row)
    if not isinstance(data, dict):
        raise _invalid("请求体必须是对象")
    source = _clean_text(data.get("source"), field="source", max_length=MAX_TERM_SOURCE_LENGTH, required=True)
    target = _clean_text(data.get("target"), field="target", max_length=MAX_TERM_TARGET_LENGTH, required=True)
    note = _clean_text(data.get("note") or "", field="note", max_length=MAX_TERM_NOTE_LENGTH)
    enabled = _clean_bool(data.get("enabled"), field="enabled", default=True)
    sort = _clean_int(data.get("sort"), field="sort")
    new_fields = _entry_defaults_new()
    new_fields.update(_normalize_new_fields(data, source=source, strict=True))
    source_key = source_key_of(source)
    now = _now()
    with db.transaction() as conn:
        count_row = conn.execute(
            "SELECT COUNT(*) AS n FROM term_entry WHERE tsid = ? AND deleted_at IS NULL", (str(tsid),)
        ).fetchone()
        if int(count_row["n"]) >= MAX_TERM_ENTRIES_PER_SET:
            raise _invalid(f"单个术语集最多 {MAX_TERM_ENTRIES_PER_SET} 条")
        dup = conn.execute(
            "SELECT teid FROM term_entry WHERE tsid = ? AND source_key = ?", (str(tsid), source_key)
        ).fetchone()
        if dup is not None:
            raise TermError(
                409,
                CODE_TERM_DUPLICATE,
                f"该术语集中已存在相同原文: {source}",
                detail={"source": source, "source_key": source_key},
            )
        if sort is None:
            last = conn.execute("SELECT MAX(sort) AS m FROM term_entry WHERE tsid = ?", (str(tsid),)).fetchone()
            sort = int(last["m"]) + 1 if last is not None and last["m"] is not None else 0
        teid = new_teid()
        conn.execute(
            "INSERT INTO term_entry(teid, tsid, pid, source, source_key, target, note, category, aliases_json, "
            "gender, formality, relations_json, evidence_json, enabled, locked, origin, sort, version, "
            "created_by, updated_by, dirty, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'local', 'local', 1, ?, ?)",
            (
                teid,
                str(tsid),
                str(set_row["pid"]),
                source,
                source_key,
                target,
                note,
                new_fields["category"],
                dumps(new_fields["aliases"]),
                new_fields["gender"],
                new_fields["formality"],
                dumps(new_fields["relations"]),
                dumps(new_fields["evidence"]),
                1 if enabled else 0,
                1 if new_fields["locked"] else 0,
                new_fields["origin"],
                int(sort),
                now,
                now,
            ),
        )
        _bump_set(conn, str(tsid), now)
    row = _entry_row(db, teid)
    _enqueue_set(db, tsid)
    return {"message": "创建成功", "term": rec.entry_to_api(row)}


def update_entry(db: Any, teid: str, data: dict[str, Any], *, tsid: str | None = None) -> dict[str, Any]:
    ensure_tables(db)
    entry = _entry_row(db, teid, tsid=tsid)
    set_row = _term_set_row(db, str(entry["tsid"]))
    _require_local_term_set(set_row)
    if not isinstance(data, dict):
        raise _invalid("请求体必须是对象")
    if not any(key in data for key in _ENTRY_UPDATE_KEYS):
        return {"message": "没有可修改的字段", "term": rec.entry_to_api(entry)}
    new_source = str(entry["source"])
    new_source_key = str(entry["source_key"])
    if "source" in data and data["source"] is not None:
        new_source = _clean_text(data["source"], field="source", max_length=MAX_TERM_SOURCE_LENGTH, required=True)
        new_source_key = source_key_of(new_source)
    new_target = str(entry["target"])
    if "target" in data and data["target"] is not None:
        new_target = _clean_text(data["target"], field="target", max_length=MAX_TERM_TARGET_LENGTH, required=True)
    new_note = str(entry["note"] or "")
    if "note" in data and data["note"] is not None:
        new_note = _clean_text(data["note"], field="note", max_length=MAX_TERM_NOTE_LENGTH)
    new_enabled = bool(entry["enabled"])
    if "enabled" in data and data["enabled"] is not None:
        new_enabled = bool(_clean_bool(data["enabled"], field="enabled"))
    new_sort = int(entry["sort"] or 0)
    if "sort" in data and data["sort"] is not None:
        new_sort = int(_clean_int(data["sort"], field="sort") or 0)
    new_fields = _normalize_new_fields(data, source=new_source, strict=True)
    category = new_fields.get("category", entry["category"] or "concept")
    aliases = new_fields["aliases"] if "aliases" in new_fields else loads_list(entry["aliases_json"])
    # source 改了：把旧 source 残留的别名按新 source 重新清理；若新 source 与别名冲突则移除
    if "source" in data and data["source"] is not None and "aliases" not in new_fields:
        aliases = _clean_aliases(aliases, source=new_source, strict=False)
    gender = new_fields["gender"] if "gender" in new_fields else entry["gender"]
    formality = new_fields["formality"] if "formality" in new_fields else entry["formality"]
    relations = new_fields["relations"] if "relations" in new_fields else loads_list(entry["relations_json"])
    evidence = new_fields["evidence"] if "evidence" in new_fields else loads_list(entry["evidence_json"])
    locked = new_fields["locked"] if "locked" in new_fields else bool(entry["locked"])
    origin = new_fields["origin"] if "origin" in new_fields else (entry["origin"] or "manual")
    now = _now()
    with db.transaction() as conn:
        if new_source_key != entry["source_key"]:
            dup = conn.execute(
                "SELECT teid FROM term_entry WHERE tsid = ? AND source_key = ? AND teid != ?",
                (str(entry["tsid"]), new_source_key, str(teid)),
            ).fetchone()
            if dup is not None:
                raise TermError(
                    409,
                    CODE_TERM_DUPLICATE,
                    f"该术语集中已存在相同原文: {new_source}",
                    detail={"source": new_source, "source_key": new_source_key},
                )
        conn.execute(
            "UPDATE term_entry SET source = ?, source_key = ?, target = ?, note = ?, category = ?, aliases_json = ?, "
            "gender = ?, formality = ?, relations_json = ?, evidence_json = ?, enabled = ?, locked = ?, origin = ?, "
            "sort = ?, version = version + 1, updated_by = 'local', dirty = 1, updated_at = ? WHERE teid = ?",
            (
                new_source,
                new_source_key,
                new_target,
                new_note,
                category,
                dumps(aliases),
                gender,
                formality,
                dumps(relations),
                dumps(evidence),
                1 if new_enabled else 0,
                1 if locked else 0,
                origin,
                new_sort,
                now,
                str(teid),
            ),
        )
        _bump_set(conn, str(entry["tsid"]), now)
    row = _entry_row(db, teid)
    _enqueue_set(db, str(entry["tsid"]))
    return {"message": "修改成功", "term": rec.entry_to_api(row)}


def delete_entry(db: Any, teid: str, *, tsid: str | None = None) -> dict[str, Any]:
    ensure_tables(db)
    entry = _entry_row(db, teid, tsid=tsid)
    set_row = _term_set_row(db, str(entry["tsid"]))
    _require_local_term_set(set_row)
    now = _now()
    with db.transaction() as conn:
        conn.execute("DELETE FROM term_entry WHERE teid = ?", (str(teid),))
        _bump_set(conn, str(entry["tsid"]), now)
    _enqueue_set(db, str(entry["tsid"]))
    return {"message": "删除成功"}


def replace_entries(db: Any, tsid: str, raw_terms: Any, *, pid: str | None = None) -> dict[str, Any]:
    """A9：**全量替换**。旧客户端兼容：整请求条目均不含新字段 → 按 source_key 保留既有新字段。"""
    ensure_tables(db)
    set_row = _term_set_row(db, tsid)
    if pid is not None and str(set_row["pid"]) != str(pid):
        raise TermError(404, CODE_TERM_SET_NOT_EXIST, f"项目术语集不存在: {tsid}")
    _require_local_term_set(set_row)
    items = _validate_batch_items(raw_terms, max_count=MAX_TERM_ENTRIES_PER_SET, what="条目")
    old_client = True
    for raw in raw_terms:
        if isinstance(raw, dict) and any(key in raw for key in _NEW_FIELD_KEYS):
            old_client = False
            break
    existing_by_key: dict[str, Any] = {}
    if old_client:
        for row in db.query_all("SELECT * FROM term_entry WHERE tsid = ?", (str(tsid),)):
            existing_by_key[str(row["source_key"])] = row
    now = _now()
    with db.transaction() as conn:
        conn.execute("DELETE FROM term_entry WHERE tsid = ?", (str(tsid),))
        created: list[str] = []
        for index, item in enumerate(items):
            if old_client and item["source_key"] in existing_by_key:
                old = existing_by_key[item["source_key"]]
                item["category"] = old["category"] or "concept"
                item["aliases"] = _clean_aliases(loads_list(old["aliases_json"]), source=item["source"], strict=False)
                item["gender"] = old["gender"]
                item["formality"] = old["formality"]
                item["relations"] = loads_list(old["relations_json"])
                item["evidence"] = loads_list(old["evidence_json"])
                item["locked"] = bool(old["locked"])
                item["origin"] = old["origin"] or "manual"
            teid = new_teid()
            conn.execute(
                "INSERT INTO term_entry(teid, tsid, pid, source, source_key, target, note, category, aliases_json, "
                "gender, formality, relations_json, evidence_json, enabled, locked, origin, sort, version, "
                "created_by, updated_by, dirty, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'local', 'local', 1, ?, ?)",
                (
                    teid,
                    str(tsid),
                    str(set_row["pid"]),
                    item["source"],
                    item["source_key"],
                    item["target"],
                    item["note"],
                    item["category"],
                    dumps(item["aliases"]),
                    item["gender"],
                    item["formality"],
                    dumps(item["relations"]),
                    dumps(item["evidence"]),
                    1 if item["enabled"] else 0,
                    1 if item["locked"] else 0,
                    item["origin"],
                    index,
                    now,
                    now,
                ),
            )
            created.append(teid)
        _bump_set(conn, str(tsid), now)
    rows = [rec.entry_to_api(_entry_row(db, teid)) for teid in created]
    _enqueue_set(db, tsid)
    return {"message": "保存成功", "items": rows, "entry_count": len(rows)}


# =====================================================================
# B1–B3 候选来源 / 显式引用
# =====================================================================


def _scheme_source_term_sets(scheme_row: Any) -> list[dict[str, Any]]:
    origin = loads_dict(scheme_row["origin_json"])
    snapshot = origin.get("term_set_snapshot") or []
    out: list[dict[str, Any]] = []
    for item in snapshot:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "id": item.get("id"),
                "name": item.get("name"),
                "project_id": item.get("project_id"),
                "project_name": item.get("project_name"),
            }
        )
    return out


def _scheme_candidate(row: Any) -> dict[str, Any]:
    return {
        "id": row["scid"],
        "name": row["name"],
        "description": row["description"] or "",
        "source_language": row["source_language"],
        "target_language": row["target_language"],
        "entry_count": int(row["entry_count"] or 0),
        "inherit_to_all_projects": bool(row["inherit_to_all_projects"]),
        "source_term_sets": _scheme_source_term_sets(row),
        "source": row["origin"] or "local",
            "online_id": row["online_scid"],
        "edit_time": iso_from_ms(row["updated_at"]),
    }


def _valid_selection_ids(db: Any, project: Any, target: str) -> tuple[list[str], list[str]]:
    pid = str(project["pid"])
    source_language = str(project["source_language"] or "")
    psid = effective_project_set_id(db, pid)
    set_ids: list[str] = []
    scheme_ids: list[str] = []
    for sel in db.query_all(
        "SELECT * FROM term_selection WHERE pid = ? AND target_language = ?", (pid, target)
    ):
        kind = str(sel["kind"])
        ref = str(sel["ref_id"])
        if kind == "term_set":
            ts = db.query_one("SELECT * FROM term_set WHERE tsid = ?", (ref,))
            if ts is None or ts["deleted_at"] is not None:
                continue
            if (ts["team_id"] or DEFAULT_TEAM_ID) != DEFAULT_TEAM_ID:
                continue
            if str(ts["pid"]) == pid:
                continue
            if ts["target_language"] != target or ts["source_language"] != source_language:
                continue
            set_ids.append(ref)
        elif kind == "term_scheme":
            sc = db.query_one("SELECT * FROM term_scheme WHERE scid = ?", (ref,))
            if sc is None or sc["deleted_at"] is not None:
                continue
            if (sc["team_id"] or DEFAULT_TEAM_ID) != DEFAULT_TEAM_ID:
                continue
            if str(sc["project_set_sid"]) != psid:
                continue
            if sc["target_language"] != target or sc["source_language"] != source_language:
                continue
            scheme_ids.append(ref)
    return sorted(set(set_ids)), sorted(set(scheme_ids))


def get_term_selections(db: Any, pid: str, target: Any = None) -> dict[str, Any]:
    ensure_tables(db)
    project = _project_row(db, pid)
    resolved = resolve_query_target(db, pid, target, required=False)
    if not resolved:
        return {"target": None, "term_set_ids": [], "term_scheme_ids": []}
    set_ids, scheme_ids = _valid_selection_ids(db, project, resolved)
    return {"target": resolved, "term_set_ids": set_ids, "term_scheme_ids": scheme_ids}


def build_term_candidates(db: Any, pid: str, target: Any = None) -> dict[str, Any]:
    """B1：候选四列表（互不重叠）+ selection + project/target 上下文。"""
    ensure_tables(db)
    project = _project_row(db, pid)
    targets = _targets_of(project)
    resolved = resolve_query_target(db, pid, target, required=False)
    psid = effective_project_set_id(db, pid)
    source_language = str(project["source_language"] or "")
    set_ids, scheme_ids = _valid_selection_ids(db, project, resolved) if resolved else ([], [])
    payload: dict[str, Any] = {
        "project": {
            "id": str(project["pid"]),
            "name": str(project["name"] or ""),
            "source_language": source_language,
            "target_languages": targets,
        },
        "target": resolved,
        "selection": {"term_set_ids": set_ids, "term_scheme_ids": scheme_ids},
        "inherited_schemes": [],
        "inherited_term_sets": [],
        "selectable_schemes": [],
        "selectable_term_sets": [],
    }
    if not resolved:
        return payload
    schemes = db.query_all(
        "SELECT * FROM term_scheme WHERE team_id = ? AND project_set_sid = ? AND source_language = ? "
        "AND target_language = ? AND deleted_at IS NULL",
        (DEFAULT_TEAM_ID, psid, source_language, resolved),
    )
    inherited = [s for s in schemes if s["inherit_to_all_projects"]]
    selectable = [s for s in schemes if not s["inherit_to_all_projects"]]
    inherited.sort(key=lambda s: int(s["updated_at"] or 0), reverse=True)
    selectable.sort(key=lambda s: int(s["updated_at"] or 0), reverse=True)
    payload["inherited_schemes"] = [_scheme_candidate(s) for s in inherited]
    payload["selectable_schemes"] = [_scheme_candidate(s) for s in selectable]

    psid_map = _effective_psid_map(db)
    projects = {str(r["pid"]): r for r in db.query_all("SELECT pid, name, project_set_sid FROM project")}
    all_sets = db.query_all(
        "SELECT * FROM term_set WHERE team_id = ? AND source_language = ? AND target_language = ? AND deleted_at IS NULL",
        (DEFAULT_TEAM_ID, source_language, resolved),
    )
    inherited_sets = [
        s
        for s in all_sets
        if s["sync_to_project_set"]
        and s["inherit_to_all_projects"]
        and psid_map.get(str(s["pid"])) == psid
    ]
    inherited_ids = {str(s["tsid"]) for s in inherited_sets}

    def _set_sort_key(s: Any) -> tuple[str, str]:
        owner = projects.get(str(s["pid"]))
        return (str(owner["name"] or "") if owner is not None else "", str(s["name"] or ""))

    inherited_sets.sort(key=_set_sort_key)
    selectable_sets = [s for s in all_sets if str(s["pid"]) != str(pid) and str(s["tsid"]) not in inherited_ids]
    selectable_sets.sort(key=_set_sort_key)
    payload["inherited_term_sets"] = [
        rec.term_set_to_api(s, str(projects[str(s["pid"])]["name"] or "") if str(s["pid"]) in projects else "")
        for s in inherited_sets
    ]
    payload["selectable_term_sets"] = [
        rec.term_set_to_api(s, str(projects[str(s["pid"])]["name"] or "") if str(s["pid"]) in projects else "")
        for s in selectable_sets
    ]
    return payload


def replace_term_selections(
    db: Any, pid: str, target: Any, term_set_ids: Any, term_scheme_ids: Any
) -> dict[str, Any]:
    """B3：按 target 整体替换显式引用（先全量校验，再删旧插新）；已绑定线上时入队上行（task-66）。"""
    ensure_tables(db)
    project = _project_row(db, pid)
    resolved = resolve_query_target(db, pid, target, required=True)
    assert resolved is not None
    if not isinstance(term_set_ids, list) or not isinstance(term_scheme_ids, list):
        raise _invalid("term_set_ids / term_scheme_ids 必须是数组")
    set_ids = [str(x) for x in term_set_ids if str(x)]
    scheme_ids = [str(x) for x in term_scheme_ids if str(x)]
    # 去重保序
    set_ids = list(dict.fromkeys(set_ids))
    scheme_ids = list(dict.fromkeys(scheme_ids))
    psid = effective_project_set_id(db, pid)
    source_language = str(project["source_language"] or "")
    errors: list[tuple[str, str]] = []
    if len(set_ids) > MAX_TERM_SELECTIONS_PER_TARGET:
        errors.append(("", f"术语集最多选择 {MAX_TERM_SELECTIONS_PER_TARGET} 个"))
    if len(scheme_ids) > MAX_TERM_SELECTIONS_PER_TARGET:
        errors.append(("", f"术语方案最多选择 {MAX_TERM_SELECTIONS_PER_TARGET} 个"))
    valid_sets: list[str] = []
    for tsid in set_ids:
        ts = db.query_one("SELECT * FROM term_set WHERE tsid = ?", (tsid,))
        if ts is None or ts["deleted_at"] is not None:
            errors.append((tsid, "术语集不存在或不属于本团队"))
            continue
        if (ts["team_id"] or DEFAULT_TEAM_ID) != DEFAULT_TEAM_ID:
            errors.append((tsid, "术语集不存在或不属于本团队"))
            continue
        if str(ts["pid"]) == str(pid):
            errors.append((tsid, "不能引用自己的术语集"))
            continue
        if ts["target_language"] != resolved:
            errors.append((tsid, f"目标语言不匹配（需要 {resolved}）"))
            continue
        if ts["source_language"] != source_language:
            errors.append((tsid, f"源语言不匹配（需要 {source_language}）"))
            continue
        valid_sets.append(tsid)
    valid_schemes: list[str] = []
    for scid in scheme_ids:
        sc = db.query_one("SELECT * FROM term_scheme WHERE scid = ?", (scid,))
        if sc is None or sc["deleted_at"] is not None:
            errors.append((scid, "术语方案不存在或不属于本团队"))
            continue
        if (sc["team_id"] or DEFAULT_TEAM_ID) != DEFAULT_TEAM_ID:
            errors.append((scid, "术语方案不存在或不属于本团队"))
            continue
        if str(sc["project_set_sid"]) != psid:
            errors.append((scid, "仅可选择当前项目集的术语方案"))
            continue
        if sc["target_language"] != resolved:
            errors.append((scid, f"目标语言不匹配（需要 {resolved}）"))
            continue
        if sc["source_language"] != source_language:
            errors.append((scid, f"源语言不匹配（需要 {source_language}）"))
            continue
        valid_schemes.append(scid)
    if errors:
        parts = [f"{ident}（{reason}）" if ident else reason for ident, reason in errors]
        raise TermError(422, CODE_SELECTION_INVALID, "；".join(parts))
    now = _now()
    with db.transaction() as conn:
        conn.execute("DELETE FROM term_selection WHERE pid = ? AND target_language = ?", (str(pid), resolved))
        for tsid in valid_sets:
            conn.execute(
                "INSERT INTO term_selection(tselid, pid, target_language, kind, ref_id, created_at) VALUES (?, ?, ?, 'term_set', ?, ?)",
                (new_tselid(), str(pid), resolved, tsid, now),
            )
        for scid in valid_schemes:
            conn.execute(
                "INSERT INTO term_selection(tselid, pid, target_language, kind, ref_id, created_at) VALUES (?, ?, ?, 'term_scheme', ?, ?)",
                (new_tselid(), str(pid), resolved, scid, now),
            )
    # task-66：显式引用也走双端同步（dirty 标记 + term_outbox；未绑定线上时仅本地）
    _enqueue_selection(db, str(pid), str(resolved))
    result = build_term_candidates(db, pid, resolved)
    result["message"] = "保存成功"
    return result


# =====================================================================
# B4 生效术语 resolver（5 层优先级；与线上 v1 语义一致；tg2 revision）
# =====================================================================


def _ordered_entries_for_source(db: Any, kind: str, obj: Any) -> list[Any]:
    if kind in ("own_term_set", "selected_term_set", "inherited_term_set"):
        return db.query_all(
            "SELECT * FROM term_entry WHERE tsid = ? AND enabled = 1 AND deleted_at IS NULL "
            "ORDER BY sort, created_at, teid",
            (str(obj["tsid"]),),
        )
    return db.query_all(
        "SELECT * FROM term_scheme_entry WHERE scid = ? AND enabled = 1 ORDER BY sort, created_at, sceid",
        (str(obj["scid"]),),
    )


def _collect_resolver_sources(db: Any, project: Any, target: str) -> list[tuple[int, str, Any]]:
    pid = str(project["pid"])
    psid = effective_project_set_id(db, pid)
    source_language = str(project["source_language"] or "")
    psid_map = _effective_psid_map(db)
    found: list[tuple[int, str, Any]] = []

    # 10 自建：本项目术语集（与 sync / inherit 无关；含本项目名下的线上镜像）
    for ts in db.query_all(
        "SELECT * FROM term_set WHERE team_id = ? AND pid = ? AND source_language = ? "
        "AND target_language = ? AND deleted_at IS NULL",
        (DEFAULT_TEAM_ID, pid, source_language, target),
    ):
        found.append((PRIORITY_OWN_TERM_SET, "own_term_set", ts))

    # 20 / 30 显式引用
    for sel in db.query_all(
        "SELECT * FROM term_selection WHERE pid = ? AND target_language = ? ORDER BY created_at, tselid",
        (pid, target),
    ):
        ref = str(sel["ref_id"])
        if sel["kind"] == "term_scheme":
            sc = db.query_one("SELECT * FROM term_scheme WHERE scid = ?", (ref,))
            if sc is None or sc["deleted_at"] is not None:
                continue
            if (sc["team_id"] or DEFAULT_TEAM_ID) != DEFAULT_TEAM_ID:
                continue
            if str(sc["project_set_sid"]) != psid:
                continue
            if sc["source_language"] != source_language or sc["target_language"] != target:
                continue
            found.append((PRIORITY_SELECTED_TERM_SCHEME, "selected_term_scheme", sc))
        elif sel["kind"] == "term_set":
            ts = db.query_one("SELECT * FROM term_set WHERE tsid = ?", (ref,))
            if ts is None or ts["deleted_at"] is not None:
                continue
            if (ts["team_id"] or DEFAULT_TEAM_ID) != DEFAULT_TEAM_ID:
                continue
            if str(ts["pid"]) == pid:
                continue
            if ts["source_language"] != source_language or ts["target_language"] != target:
                continue
            found.append((PRIORITY_SELECTED_TERM_SET, "selected_term_set", ts))

    # 40 项目集继承的方案
    for sc in db.query_all(
        "SELECT * FROM term_scheme WHERE team_id = ? AND project_set_sid = ? AND inherit_to_all_projects = 1 "
        "AND source_language = ? AND target_language = ? AND deleted_at IS NULL",
        (DEFAULT_TEAM_ID, psid, source_language, target),
    ):
        found.append((PRIORITY_INHERITED_TERM_SCHEME, "inherited_term_scheme", sc))

    # 50 项目集继承的术语集（owner 项目在当前项目集、sync=1、inherit=1）
    for ts in db.query_all(
        "SELECT * FROM term_set WHERE team_id = ? AND sync_to_project_set = 1 AND inherit_to_all_projects = 1 "
        "AND source_language = ? AND target_language = ? AND deleted_at IS NULL",
        (DEFAULT_TEAM_ID, source_language, target),
    ):
        if psid_map.get(str(ts["pid"])) == psid:
            found.append((PRIORITY_INHERITED_TERM_SET, "inherited_term_set", ts))
    return found


def resolve_effective_glossary(db: Any, pid: str, target_language: str) -> dict[str, Any]:
    """B4：生效术语表（纯读、确定性、无缓存；5 层优先级 + 同层新者胜 + conflicts）。

    ``revision = "tg2:" + sha256(canonical winners)[:16]``；canonical 含旧字段 +
    ``category / aliases / gender / formality / relations / locked``。
    """
    ensure_tables(db)
    project = _project_row(db, pid)
    if target_language is None or (isinstance(target_language, str) and not target_language.strip()):
        raise TermError(422, CODE_REQUEST_EMPTY, "缺少 target 参数")
    target = str(target_language).strip()
    targets = _targets_of(project)
    if target not in targets:
        raise TermError(422, CODE_TARGET_NOT_EXIST, f"目标语言不在项目目标语言中: {target}")
    source_language = str(project["source_language"] or "")
    psid = effective_project_set_id(db, pid)
    ps_row = _project_set_row(db, psid)

    raw = _collect_resolver_sources(db, project, target)
    seen_identities: set[tuple[str, str]] = set()
    sources: list[dict[str, Any]] = []
    for tier, kind, obj in raw:
        prefix = "term_scheme" if kind in ("selected_term_scheme", "inherited_term_scheme") else "term_set"
        obj_id = str(obj["scid"] if prefix == "term_scheme" else obj["tsid"])
        identity = (prefix, obj_id)
        if identity in seen_identities:
            continue
        seen_identities.add(identity)
        entries = _ordered_entries_for_source(db, kind, obj)
        if not entries:
            continue
        sources.append(
            {
                "identity": identity,
                "source_kind": kind,
                "source_id": obj_id,
                "source_name": str(obj["name"] or ""),
                "tier": tier,
                "edit_time": int(obj["updated_at"] or 0),
                "entry_count": int(obj["entry_count"] or 0),
                "entries": entries,
                "is_scheme": prefix == "term_scheme",
            }
        )

    groups: dict[str, list[dict[str, Any]]] = {}
    for source in sources:
        for entry in source["entries"]:
            candidate = {
                "key": str(entry["source_key"]),
                "source": str(entry["source"]),
                "target": str(entry["target"]),
                "note": entry["note"] or "",
                "category": entry["category"] or "concept",
                "aliases": loads_list(entry["aliases_json"]),
                "gender": entry["gender"],
                "formality": entry["formality"],
                "relations": loads_list(entry["relations_json"]),
                "evidence": loads_list(entry["evidence_json"]),
                "locked": bool(entry["locked"]),
                "origin": entry["origin"] or "manual",
                "tier": source["tier"],
                "source_kind": source["source_kind"],
                "source_id": source["source_id"],
                "source_name": source["source_name"],
                "identity": source["identity"],
                "recency": source["edit_time"],
            }
            groups.setdefault(candidate["key"], []).append(candidate)

    entries_out: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    effective_counts: dict[tuple[str, str], int] = {}
    for key in sorted(groups.keys()):
        group = groups[key]
        # (1) tier 升序 (2) recency 降序 (3) source_id 字符串降序（多趟稳定排序，与线上一致）
        group.sort(key=lambda item: item["source_id"], reverse=True)
        group.sort(key=lambda item: item["recency"], reverse=True)
        group.sort(key=lambda item: item["tier"])
        winner = group[0]
        effective_counts[winner["identity"]] = effective_counts.get(winner["identity"], 0) + 1
        losers = [item for item in group[1:] if item["target"] != winner["target"]]
        losers.sort(key=lambda item: (item["tier"], item["source_id"]))
        entries_out.append(
            {
                "source": winner["source"],
                "source_key": winner["key"],
                "target": winner["target"],
                "note": winner["note"],
                "category": winner["category"],
                "aliases": winner["aliases"],
                "gender": winner["gender"],
                "formality": winner["formality"],
                "relations": winner["relations"],
                "evidence": winner["evidence"],
                "locked": winner["locked"],
                "origin": winner["origin"],
                "source_kind": winner["source_kind"],
                "source_id": winner["source_id"],
                "source_name": winner["source_name"],
                "priority": winner["tier"],
            }
        )
        if losers:
            conflicts.append(
                {
                    "source": winner["source"],
                    "source_key": winner["key"],
                    "winner": {
                        "target": winner["target"],
                        "source_kind": winner["source_kind"],
                        "source_id": winner["source_id"],
                        "source_name": winner["source_name"],
                    },
                    "losers": [
                        {
                            "target": loser["target"],
                            "source_kind": loser["source_kind"],
                            "source_id": loser["source_id"],
                            "source_name": loser["source_name"],
                        }
                        for loser in losers
                    ],
                }
            )

    sources_out: list[dict[str, Any]] = []
    for source in sources:
        sources_out.append(
            {
                "source_kind": source["source_kind"],
                "source_id": source["source_id"],
                "source_name": source["source_name"],
                "priority": source["tier"],
                "entry_count": source["entry_count"],
                "effective_entry_count": effective_counts.get(source["identity"], 0),
            }
        )
    sources_out.sort(key=lambda item: (item["priority"], item["source_name"] or "", item["source_id"]))

    canonical: list[list[Any]] = []
    for entry in entries_out:
        relations = sorted(
            dumps({k: v for k, v in rel.items() if v not in (None, "")})
            for rel in (entry["relations"] or [])
            if isinstance(rel, dict)
        )
        canonical.append(
            [
                entry["source_key"],
                entry["source"],
                entry["target"],
                entry["note"],
                entry["category"],
                sorted(entry["aliases"] or []),
                entry["gender"] or "",
                entry["formality"] or "",
                relations,
                bool(entry["locked"]),
            ]
        )
    canonical.sort(key=lambda item: item[0])
    digest = hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    revision = "tg2:" + digest[:16]

    return {
        "project": {
            "id": str(project["pid"]),
            "name": str(project["name"] or ""),
            "project_set": (
                {"id": str(ps_row["id"]), "name": str(ps_row["name"] or "")} if ps_row is not None else None
            ),
            "source_language": source_language,
        },
        "target": target,
        "revision": revision,
        "revision_format": "tg2",
        "entry_count": len(entries_out),
        "entries": entries_out,
        "sources": sources_out,
        "conflicts": conflicts,
        "generated_at": iso_now(),
    }


# =====================================================================
# C1–C2 项目集：已同步术语集 / 继承勾选
# =====================================================================


def list_synced_term_sets(db: Any, project_set_sid: str, target_language: str | None = None) -> list[dict[str, Any]]:
    ensure_tables(db)
    _assert_project_set_exists(db, project_set_sid)
    psid_map = _effective_psid_map(db)
    projects = {str(r["pid"]): str(r["name"] or "") for r in db.query_all("SELECT pid, name FROM project")}
    rows = db.query_all("SELECT * FROM term_set WHERE team_id = ? AND deleted_at IS NULL", (DEFAULT_TEAM_ID,))
    items = [
        r
        for r in rows
        if r["sync_to_project_set"] and psid_map.get(str(r["pid"])) == project_set_sid
        and (not target_language or r["target_language"] == target_language)
    ]
    items.sort(key=lambda r: (str(r["target_language"] or ""), projects.get(str(r["pid"]), ""), str(r["name"] or "")))
    return [rec.term_set_to_api(r, projects.get(str(r["pid"]), "")) for r in items]


def set_term_set_inherit(
    db: Any,
    tsid: str,
    inherit_to_all_projects: Any,
    *,
    team_id: str | None = None,
    project_set_sid: str | None = None,
) -> dict[str, Any]:
    """C2：项目集侧设置术语集继承勾选（要求已同步到该项目集）。"""
    ensure_tables(db)
    if team_id is not None and str(team_id) != DEFAULT_TEAM_ID:
        raise TermError(404, CODE_TERM_SET_NOT_EXIST, f"项目术语集不存在: {tsid}")
    if not isinstance(inherit_to_all_projects, bool):
        raise _invalid("inherit_to_all_projects 必须是布尔值", field="inherit_to_all_projects")
    row = _term_set_row(db, tsid)
    if project_set_sid is not None:
        _assert_project_set_exists(db, project_set_sid)
        owner_psid = effective_project_set_id(db, str(row["pid"]))
        if owner_psid != project_set_sid or not row["sync_to_project_set"]:
            raise TermError(409, CODE_INHERIT_NOT_ALLOWED, "该术语集未同步到当前项目集，不能设置继承")
    if inherit_to_all_projects and not row["sync_to_project_set"]:
        raise TermError(409, CODE_INHERIT_NOT_ALLOWED, "术语集未开启「同步到项目集」，不能设置继承")
    now = _now()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE term_set SET inherit_to_all_projects = ?, updated_at = ?, version = version + 1, dirty = 1 WHERE tsid = ?",
            (1 if inherit_to_all_projects else 0, now, tsid),
        )
    row = _term_set_row(db, tsid)
    _enqueue_set(db, tsid)
    return {"message": "修改成功", "term_set": rec.term_set_to_api(row, _project_name(db, str(row["pid"])))}


# =====================================================================
# C3–C7 项目集：术语方案（合并快照）
# =====================================================================


def _scheme_entries(db: Any, scid: str) -> list[dict[str, Any]]:
    rows = db.query_all(
        "SELECT * FROM term_scheme_entry WHERE scid = ? ORDER BY sort, created_at, sceid", (str(scid),)
    )
    return [rec.scheme_entry_to_api(r) for r in rows]


def _snapshot_of(db: Any, ts: Any) -> dict[str, Any]:
    return {
        "id": str(ts["tsid"]),
        "name": str(ts["name"]),
        "project_id": str(ts["pid"]),
        "project_name": _project_name(db, str(ts["pid"])),
        "entry_count": int(ts["entry_count"] or 0),
    }


def list_schemes(db: Any, project_set_sid: str, target_language: str | None = None) -> list[dict[str, Any]]:
    ensure_tables(db)
    _assert_project_set_exists(db, project_set_sid)
    sql = "SELECT * FROM term_scheme WHERE project_set_sid = ? AND deleted_at IS NULL"
    params: list[Any] = [str(project_set_sid)]
    if target_language:
        sql += " AND target_language = ?"
        params.append(str(target_language))
    rows = db.query_all(sql, params)
    rows = sorted(rows, key=lambda r: int(r["updated_at"] or 0), reverse=True)
    rows = sorted(rows, key=lambda r: str(r["target_language"] or ""))
    return [rec.scheme_to_api(r) for r in rows]


def get_scheme(db: Any, scid: str, *, project_set_sid: str | None = None) -> dict[str, Any]:
    ensure_tables(db)
    row = _scheme_row(db, scid)
    if project_set_sid is not None and str(row["project_set_sid"]) != str(project_set_sid):
        raise TermError(404, CODE_SCHEME_NOT_EXIST, f"术语方案不存在: {scid}")
    return {"scheme": rec.scheme_to_api(row, _scheme_entries(db, scid))}


def _validate_scheme_names(db: Any, project_set_sid: str, target_language: str, name: str, *, exclude_scid: str | None = None) -> None:
    sql = (
        "SELECT scid FROM term_scheme WHERE project_set_sid = ? AND target_language = ? AND name = ? "
        "AND deleted_at IS NULL"
    )
    params: list[Any] = [str(project_set_sid), str(target_language), name]
    if exclude_scid is not None:
        sql += " AND scid != ?"
        params.append(str(exclude_scid))
    if db.query_one(sql, params) is not None:
        raise TermError(409, CODE_SCHEME_NAME_CONFLICT, f"同一项目集同一目标语言下已存在术语方案: {name}")


def create_scheme(db: Any, project_set_sid: str, data: dict[str, Any]) -> dict[str, Any]:
    """C4：合并创建术语方案（快照）。只扫描各集 enabled=1 条目；新字段一并复制进方案。"""
    ensure_tables(db)
    _assert_project_set_exists(db, project_set_sid)
    if not isinstance(data, dict):
        raise _invalid("请求体必须是对象")
    for key in ("source_language", "target_language"):
        if key in data:
            raise _invalid(f"{key} 不可指定（由合并来源决定）", field=key)
    name = _clean_text(data.get("name"), field="name", max_length=MAX_SCHEME_NAME_LENGTH, required=True)
    description = _clean_text(data.get("description") or "", field="description", max_length=MAX_DESCRIPTION_LENGTH)
    inherit = bool(_clean_bool(data.get("inherit_to_all_projects"), field="inherit_to_all_projects", default=False))
    policy = data.get("conflict_policy") or "error"
    if policy not in ("error", "first_wins", "last_wins"):
        raise _invalid("conflict_policy 不合法", field="conflict_policy")
    raw_ids = data.get("term_set_ids")
    if not isinstance(raw_ids, list):
        raise _invalid("term_set_ids 必须是数组", field="term_set_ids")
    ids = list(dict.fromkeys([str(x) for x in raw_ids if isinstance(x, (str, int)) and str(x).strip()]))
    if not ids:
        raise _invalid("term_set_ids 不能为空", field="term_set_ids")
    if len(ids) > MAX_TERM_SETS_PER_MERGE:
        raise _invalid(f"一次最多合并 {MAX_TERM_SETS_PER_MERGE} 个术语集", field="term_set_ids")

    found: dict[str, Any] = {}
    reasons: list[dict[str, Any]] = []
    for tsid in ids:
        ts = db.query_one("SELECT * FROM term_set WHERE tsid = ?", (tsid,))
        if ts is None or ts["deleted_at"] is not None or (ts["team_id"] or DEFAULT_TEAM_ID) != DEFAULT_TEAM_ID:
            reasons.append({"term_set_id": tsid, "reason": "not_found"})
            continue
        if effective_project_set_id(db, str(ts["pid"])) != project_set_sid:
            reasons.append({"term_set_id": tsid, "reason": "not_in_project_set"})
            continue
        if not ts["sync_to_project_set"]:
            reasons.append({"term_set_id": tsid, "reason": "not_synced"})
            continue
        found[tsid] = ts
    ordered = [found[i] for i in ids if i in found]
    if ordered:
        ref_pair = (ordered[0]["source_language"], ordered[0]["target_language"])
        for ts in ordered[1:]:
            if (ts["source_language"], ts["target_language"]) != ref_pair:
                reasons.append({"term_set_id": str(ts["tsid"]), "reason": "language_mismatch"})
    if reasons:
        position = {tid: i for i, tid in enumerate(ids)}
        reasons.sort(key=lambda item: position.get(str(item["term_set_id"]), 1 << 30))
        raise TermError(
            409,
            CODE_SCHEME_NOT_MERGEABLE,
            "所选术语集不能合并",
            detail={"term_set_ids": ids, "reasons": reasons},
        )

    target_language = str(ordered[0]["target_language"])
    source_language = str(ordered[0]["source_language"])
    _validate_scheme_names(db, project_set_sid, target_language, name)

    # ---- 合并（输入集顺序 = first_wins/last_wins 的优先顺序） ----
    working: dict[str, dict[str, Any]] = {}
    error_conflicts: dict[str, dict[str, Any]] = {}
    origin_conflicts: list[dict[str, Any]] = []
    for ts in ordered:
        pname = _project_name(db, str(ts["pid"]))
        rows = db.query_all(
            "SELECT * FROM term_entry WHERE tsid = ? AND deleted_at IS NULL ORDER BY sort, created_at, teid",
            (str(ts["tsid"]),),
        )
        for e in rows:
            if not e["enabled"]:
                continue
            key = str(e["source_key"])
            origin = {
                "term_set_id": str(ts["tsid"]),
                "term_set_name": str(ts["name"]),
                "project_id": str(ts["pid"]),
                "project_name": pname,
                "term_entry_id": str(e["teid"]),
            }
            if key not in working:
                working[key] = {
                    "source": str(e["source"]),
                    "source_key": key,
                    "target": str(e["target"]),
                    "note": str(e["note"] or ""),
                    "category": e["category"] or "concept",
                    "aliases": loads_list(e["aliases_json"]),
                    "gender": e["gender"],
                    "formality": e["formality"],
                    "relations": loads_list(e["relations_json"]),
                    "evidence": loads_list(e["evidence_json"]),
                    "locked": bool(e["locked"]),
                    "origin": e["origin"] or "manual",
                    "origins": [origin],
                }
                continue
            current = working[key]
            if current["target"] == e["target"]:
                current["origins"].append(origin)
                if not current["note"] and e["note"]:
                    current["note"] = str(e["note"])
                current["aliases"] = _merge_aliases(
                    current["aliases"], loads_list(e["aliases_json"]), source=current["source"], source_key=key
                )
                current["relations"] = _merge_relations(current["relations"], loads_list(e["relations_json"]))
                current["evidence"] = _merge_evidence(current["evidence"], loads_list(e["evidence_json"]))
                current["locked"] = current["locked"] or bool(e["locked"])
                continue
            if policy == "error":
                conflict = error_conflicts.get(key)
                if conflict is None:
                    first = current["origins"][0]
                    conflict = {
                        "source": current["source"],
                        "source_key": key,
                        "candidates": [
                            {
                                "term_set_id": first["term_set_id"],
                                "term_set_name": first["term_set_name"],
                                "project_id": first["project_id"],
                                "project_name": first["project_name"],
                                "term_entry_id": first["term_entry_id"],
                                "target": current["target"],
                            }
                        ],
                    }
                    error_conflicts[key] = conflict
                if e["target"] not in [c["target"] for c in conflict["candidates"]]:
                    conflict["candidates"].append(
                        {
                            "term_set_id": str(ts["tsid"]),
                            "term_set_name": str(ts["name"]),
                            "project_id": str(ts["pid"]),
                            "project_name": pname,
                            "term_entry_id": str(e["teid"]),
                            "target": str(e["target"]),
                        }
                    )
                continue
            if policy == "last_wins":
                origin_conflicts.append(
                    {
                        "source": str(e["source"]),
                        "source_key": key,
                        "winner_target": str(e["target"]),
                        "loser_target": current["target"],
                        "winner_term_set_id": str(ts["tsid"]),
                        "loser_term_set_id": current["origins"][0]["term_set_id"],
                    }
                )
                working[key] = {
                    "source": str(e["source"]),
                    "source_key": key,
                    "target": str(e["target"]),
                    "note": str(e["note"] or ""),
                    "category": e["category"] or "concept",
                    "aliases": loads_list(e["aliases_json"]),
                    "gender": e["gender"],
                    "formality": e["formality"],
                    "relations": loads_list(e["relations_json"]),
                    "evidence": loads_list(e["evidence_json"]),
                    "locked": bool(e["locked"]),
                    "origin": e["origin"] or "manual",
                    "origins": [origin],
                }
            else:  # first_wins
                origin_conflicts.append(
                    {
                        "source": current["source"],
                        "source_key": key,
                        "winner_target": current["target"],
                        "loser_target": str(e["target"]),
                        "winner_term_set_id": current["origins"][0]["term_set_id"],
                        "loser_term_set_id": str(ts["tsid"]),
                    }
                )
    if error_conflicts:
        raise TermError(
            409,
            CODE_SCHEME_CONFLICT,
            "合并存在译名冲突",
            conflicts=list(error_conflicts.values()),
        )

    origin_ledger = {
        "kind": "merge",
        "term_set_ids": [str(ts["tsid"]) for ts in ordered],
        "term_set_snapshot": [_snapshot_of(db, ts) for ts in ordered],
        "conflict_policy": policy,
        "conflicts": origin_conflicts,
    }
    now = _now()
    scid = new_scid()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO term_scheme(scid, team_id, project_set_sid, name, description, source_language, "
            "target_language, inherit_to_all_projects, entry_count, origin_json, version, created_by, updated_by, "
            "origin, dirty, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'local', 'local', 'local', 1, ?, ?)",
            (
                scid,
                DEFAULT_TEAM_ID,
                str(project_set_sid),
                name,
                description,
                source_language,
                target_language,
                1 if inherit else 0,
                len(working),
                dumps(origin_ledger),
                now,
                now,
            ),
        )
        for index, (key, item) in enumerate(working.items()):
            conn.execute(
                "INSERT INTO term_scheme_entry(sceid, scid, source, source_key, target, note, category, "
                "aliases_json, gender, formality, relations_json, evidence_json, origins_json, enabled, locked, "
                "origin, sort, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
                (
                    new_sceid(),
                    scid,
                    item["source"],
                    key,
                    item["target"],
                    item["note"],
                    item["category"],
                    dumps(item["aliases"]),
                    item["gender"],
                    item["formality"],
                    dumps(item["relations"]),
                    dumps(item["evidence"]),
                    dumps(item["origins"]),
                    1 if item["locked"] else 0,
                    item["origin"],
                    index,
                    now,
                    now,
                ),
            )
    row = _scheme_row(db, scid)
    _enqueue_scheme(db, scid)
    return {"message": "创建成功", "scheme": rec.scheme_to_api(row, _scheme_entries(db, scid))}


def update_scheme(db: Any, scid: str, data: dict[str, Any], *, project_set_sid: str | None = None) -> dict[str, Any]:
    """C6：改名称/说明/继承，或 entries 全量替换（origins 按 source_key 保留旧值）。"""
    ensure_tables(db)
    row = _scheme_row(db, scid)
    if project_set_sid is not None and str(row["project_set_sid"]) != str(project_set_sid):
        raise TermError(404, CODE_SCHEME_NOT_EXIST, f"术语方案不存在: {scid}")
    _require_local_scheme(row)
    if not isinstance(data, dict):
        raise _invalid("请求体必须是对象")
    for key in ("source_language", "target_language"):
        if key in data:
            raise _invalid(f"{key} 不可修改", field=key)
    now = _now()
    updates: list[str] = []
    params: list[Any] = []
    if "name" in data and data["name"] is not None:
        name = _clean_text(data["name"], field="name", max_length=MAX_SCHEME_NAME_LENGTH, required=True)
        _validate_scheme_names(
            db, str(row["project_set_sid"]), str(row["target_language"]), name, exclude_scid=scid
        )
        updates.append("name = ?")
        params.append(name)
    if "description" in data and data["description"] is not None:
        updates.append("description = ?")
        params.append(_clean_text(data["description"], field="description", max_length=MAX_DESCRIPTION_LENGTH))
    if "inherit_to_all_projects" in data and data["inherit_to_all_projects"] is not None:
        updates.append("inherit_to_all_projects = ?")
        params.append(1 if _clean_bool(data["inherit_to_all_projects"], field="inherit_to_all_projects") else 0)
    has_entries = "entries" in data and data["entries"] is not None
    items: list[dict[str, Any]] = []
    if has_entries:
        if not isinstance(data["entries"], list):
            raise _invalid("entries 必须是数组", field="entries")
        items = _validate_batch_items(data["entries"], max_count=MAX_SCHEME_ENTRIES, what="方案条目")
        old_client = True
        for raw in data["entries"]:
            if isinstance(raw, dict) and any(key in raw for key in _NEW_FIELD_KEYS):
                old_client = False
                break
        existing_rows = {
            str(r["source_key"]): r
            for r in db.query_all("SELECT * FROM term_scheme_entry WHERE scid = ?", (str(scid),))
        }
        for item in items:
            old = existing_rows.get(item["source_key"])
            if old is not None:
                item["origins"] = loads_list(old["origins_json"])
                if old_client:
                    item["category"] = old["category"] or "concept"
                    item["aliases"] = _clean_aliases(
                        loads_list(old["aliases_json"]), source=item["source"], strict=False
                    )
                    item["gender"] = old["gender"]
                    item["formality"] = old["formality"]
                    item["relations"] = loads_list(old["relations_json"])
                    item["evidence"] = loads_list(old["evidence_json"])
                    item["locked"] = bool(old["locked"])
                    item["origin"] = old["origin"] or "manual"
            else:
                item["origins"] = []
    if not updates and not has_entries:
        return {"message": "没有可修改的字段", "scheme": rec.scheme_to_api(row, _scheme_entries(db, scid))}
    with db.transaction() as conn:
        if has_entries:
            conn.execute("DELETE FROM term_scheme_entry WHERE scid = ?", (str(scid),))
            for index, item in enumerate(items):
                conn.execute(
                    "INSERT INTO term_scheme_entry(sceid, scid, source, source_key, target, note, category, "
                    "aliases_json, gender, formality, relations_json, evidence_json, origins_json, enabled, locked, "
                    "origin, sort, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        new_sceid(),
                        str(scid),
                        item["source"],
                        item["source_key"],
                        item["target"],
                        item["note"],
                        item["category"],
                        dumps(item["aliases"]),
                        item["gender"],
                        item["formality"],
                        dumps(item["relations"]),
                        dumps(item["evidence"]),
                        dumps(item["origins"]),
                        1 if item["enabled"] else 0,
                        1 if item["locked"] else 0,
                        item["origin"],
                        index,
                        now,
                        now,
                    ),
                )
            updates.append("entry_count = ?")
            params.append(len(items))
        updates.extend(["version = version + 1", "updated_at = ?", "dirty = 1", "updated_by = 'local'"])
        params.extend([now, str(scid)])
        conn.execute(f"UPDATE term_scheme SET {', '.join(updates)} WHERE scid = ?", params)  # noqa: S608
    row = _scheme_row(db, scid)
    _enqueue_scheme(db, scid)
    return {"message": "修改成功", "scheme": rec.scheme_to_api(row, _scheme_entries(db, scid))}


def delete_scheme(db: Any, scid: str, *, project_set_sid: str | None = None) -> dict[str, Any]:
    ensure_tables(db)
    row = _scheme_row(db, scid)
    if project_set_sid is not None and str(row["project_set_sid"]) != str(project_set_sid):
        raise TermError(404, CODE_SCHEME_NOT_EXIST, f"术语方案不存在: {scid}")
    _require_local_scheme(row)
    now = _now()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE term_scheme SET deleted_at = ?, updated_at = ?, version = version + 1, dirty = 1 WHERE scid = ?",
            (now, now, str(scid)),
        )
        conn.execute("DELETE FROM term_scheme_entry WHERE scid = ?", (str(scid),))
        conn.execute("DELETE FROM term_selection WHERE kind = 'term_scheme' AND ref_id = ?", (str(scid),))
    _enqueue_scheme(db, scid)
    return {"message": "删除成功"}


# =====================================================================
# D1–D8 候选箱：列表 / 详情 / 修改 / ingest / 采纳 / 忽略
# =====================================================================


def _proposal_row(db: Any, pid: str, tpid: str) -> Any:
    row = db.query_one("SELECT * FROM term_proposal WHERE tpid = ?", (str(tpid),))
    if row is None or row["deleted_at"] is not None or str(row["pid"]) != str(pid):
        raise TermError(404, CODE_PROPOSAL_NOT_EXIST, f"候选不存在: {tpid}")
    return row


def _proposal_counts(db: Any, pid: str, target: str) -> dict[str, int]:
    counts = {status: 0 for status in ("pending", "accepted", "rejected", "merged")}
    for row in db.query_all(
        "SELECT status, COUNT(*) AS n FROM term_proposal WHERE pid = ? AND target_language = ? AND deleted_at IS NULL GROUP BY status",
        (str(pid), str(target)),
    ):
        status = str(row["status"] or "pending")
        counts[status] = counts.get(status, 0) + int(row["n"])
    counts["total"] = counts["pending"] + counts["accepted"] + counts["rejected"] + counts["merged"]
    return counts


def list_term_proposals(
    db: Any,
    pid: str,
    target_language: str | None = None,
    status: str | None = None,
    *,
    category: str | None = None,
    q: str | None = None,
    limit: int | None = 50,
    offset: int = 0,
    include_evidence: bool = True,
) -> dict[str, Any]:
    """D1：候选列表（``status=None/"all"`` 返回全状态；``counts`` 恒为全状态计数）。"""
    ensure_tables(db)
    _project_row(db, pid)
    target = resolve_query_target(db, pid, target_language, required=False)
    if target is None:
        return {
            "target_language": None,
            "items": [],
            "counts": {"pending": 0, "accepted": 0, "rejected": 0, "merged": 0, "total": 0},
            "limit": limit,
            "offset": offset,
            "filtered_total": 0,
        }
    counts = _proposal_counts(db, str(pid), target)
    sql = "SELECT * FROM term_proposal WHERE pid = ? AND target_language = ? AND deleted_at IS NULL"
    params: list[Any] = [str(pid), target]
    if status not in (None, "", "all"):
        if status not in PROPOSAL_STATUSES:
            raise _invalid(f"status 不合法: {status}", field="status")
        sql += " AND status = ?"
        params.append(str(status))
    if category:
        sql += " AND category = ?"
        params.append(str(category))
    sql += (
        " ORDER BY CASE status WHEN 'pending' THEN 0 WHEN 'accepted' THEN 1 WHEN 'rejected' THEN 2 ELSE 3 END, "
        "last_seen_at DESC, occurrence_count DESC, created_at DESC, tpid"
    )
    rows = db.query_all(sql, params)
    if q:
        needle = str(q).strip().lower()
        if needle:
            filtered_rows = []
            for r in rows:
                hay = [str(r["source"] or ""), str(r["target"] or ""), str(r["note"] or "")]
                hay.extend(str(x) for x in loads_list(r["aliases_json"]))
                if any(needle in h.lower() for h in hay):
                    filtered_rows.append(r)
            rows = filtered_rows
    filtered_total = len(rows)
    if offset and offset > 0:
        rows = rows[int(offset) :]
    if limit is not None:
        rows = rows[: max(0, int(limit))]
    return {
        "target_language": target,
        "items": [rec.proposal_to_api(r, include_evidence=include_evidence) for r in rows],
        "counts": counts,
        "limit": limit,
        "offset": offset,
        "filtered_total": filtered_total,
    }


def list_pending_proposals(
    db: Any, pid: str, target_language: str | None = None, *, limit: int = 20
) -> list[dict[str, Any]]:
    """待审核候选（list；按 occurrence_count desc / last_seen_at desc）；含 variants/evidence。"""
    result = list_term_proposals(db, pid, target_language, "pending", limit=limit, include_evidence=True)
    return list(result["items"])


def get_proposal(db: Any, pid: str, tpid: str) -> dict[str, Any]:
    ensure_tables(db)
    _project_row(db, pid)
    return {"proposal": rec.proposal_to_api(_proposal_row(db, pid, tpid))}


def update_proposal(db: Any, pid: str, tpid: str, data: dict[str, Any]) -> dict[str, Any]:
    """D4：人工修改候选（仅 pending；不改变 status）。"""
    ensure_tables(db)
    _project_row(db, pid)
    row = _proposal_row(db, pid, tpid)
    if row["status"] != "pending":
        raise TermError(
            409, CODE_PROPOSAL_STATE_INVALID, f"候选状态为 {row['status']}，仅待审核候选可修改"
        )
    if not isinstance(data, dict):
        raise _invalid("请求体必须是对象")
    updates: list[str] = []
    params: list[Any] = []
    source = str(row["source"])
    if "target" in data and data["target"] is not None:
        updates.append("target = ?")
        params.append(_clean_text(data["target"], field="target", max_length=MAX_TERM_TARGET_LENGTH, required=True))
    if "category" in data and data["category"] is not None:
        updates.append("category = ?")
        params.append(_coerce_category(data["category"], strict=True))
    if "aliases" in data and data["aliases"] is not None:
        updates.append("aliases_json = ?")
        params.append(dumps(_clean_aliases(data["aliases"], source=source, strict=True)))
    if "relations" in data and data["relations"] is not None:
        updates.append("relations_json = ?")
        params.append(dumps(_clean_relations(data["relations"], strict=True)))
    if "note" in data and data["note"] is not None:
        updates.append("note = ?")
        params.append(_clean_text(data["note"], field="note", max_length=MAX_TERM_NOTE_LENGTH))
    if "confidence" in data and data["confidence"] is not None:
        updates.append("confidence = ?")
        params.append(_coerce_confidence(data["confidence"], strict=True))
    if not updates:
        return {"message": "没有可修改的字段", "proposal": rec.proposal_to_api(row)}
    now = _now()
    updates.extend(["updated_at = ?", "updated_by = 'local'", "dirty = 1"])
    params.extend([now, str(tpid)])
    with db.transaction() as conn:
        conn.execute(f"UPDATE term_proposal SET {', '.join(updates)} WHERE tpid = ?", params)  # noqa: S608
    row = _proposal_row(db, pid, tpid)
    _enqueue_proposals(db, str(pid), str(row["target_language"]))
    return {"message": "修改成功", "proposal": rec.proposal_to_api(row)}


def _coerce_confidence(value: Any, *, strict: bool = True, default: float = 0.5) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        if strict:
            raise _invalid("confidence 必须是 0–1 的数字", field="confidence")
        return default
    number = float(value)
    if strict and (number < 0.0 or number > 1.0):
        raise _invalid("confidence 必须在 0–1 之间", field="confidence")
    return max(0.0, min(1.0, number))


def _extract_pages(evidence: list[dict], variants: list[dict]) -> set[str]:
    """统计出现页/框：优先证据里的 (fid|page)；证据无页信息时退回 variants 的页提示。"""
    pages: set[str] = set()
    for e in evidence or []:
        if not isinstance(e, dict):
            continue
        if e.get("fid") not in (None, ""):
            pages.add("fid:" + str(e["fid"]))
        elif e.get("page") not in (None, ""):
            pages.add("page:" + str(e["page"]))
    if pages:
        return pages
    for v in variants or []:
        if not isinstance(v, dict):
            continue
        for key in ("first_page", "last_page"):
            if v.get(key) not in (None, ""):
                pages.add("page:" + str(v[key]))
        for item in v.get("see_pages") or []:
            if item not in (None, ""):
                pages.add("see:" + str(item))
    return pages


def _normalize_variant(raw: Any, *, run_id: str, default_confidence: float | None = None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    vt = raw.get("target")
    if not isinstance(vt, str) or not vt.strip():
        return None
    vt = vt.strip()[:MAX_LLM_TERM_TARGET]
    try:
        count = int(raw.get("count") or 1)
    except (TypeError, ValueError):
        count = 1
    count = max(1, min(count, 1000))
    confidence = raw.get("confidence")
    try:
        confidence = max(0.0, min(1.0, float(confidence))) if confidence is not None and not isinstance(confidence, bool) else default_confidence
    except (TypeError, ValueError):
        confidence = default_confidence
    run_ids = [str(x) for x in (raw.get("run_ids") or []) if x not in (None, "")]
    if run_id and run_id not in run_ids:
        run_ids.append(run_id)
    see_pages = [str(x) for x in (raw.get("see_pages") or []) if x not in (None, "")]
    first_page = raw.get("first_page")
    last_page = raw.get("last_page")
    return {
        "target": vt,
        "count": count,
        "confidence": confidence,
        "run_ids": run_ids,
        "see_pages": see_pages,
        "first_page": first_page,
        "last_page": last_page,
    }


def _prepare_llm_item(
    raw: Any,
    *,
    index: int,
    run_id: str,
    fid: Any,
    page: Any,
    origin: str,
    source_language: str,
    strict: bool,
) -> dict[str, Any]:
    """校验/归一化单条 LLM 摘录（strict → 抛 111+index；lenient → 尽量修正）。"""
    row_no = index + 1
    if not isinstance(raw, dict):
        raise _invalid(f"第 {row_no} 条候选格式错误", index=index)
    source_raw = raw.get("source")
    target_raw = raw.get("target")
    if not isinstance(source_raw, str) or not source_raw.strip():
        raise _invalid(f"第 {row_no} 条候选原文不能为空", index=index, field="source")
    if not isinstance(target_raw, str) or not target_raw.strip():
        raise _invalid(f"第 {row_no} 条候选译文不能为空", index=index, field="target")
    source = source_raw.strip()
    target = target_raw.strip()
    if len(source) > MAX_LLM_TERM_SOURCE:
        raise _invalid(f"第 {row_no} 条候选原文最多 {MAX_LLM_TERM_SOURCE} 个字符", index=index, field="source")
    if len(target) > MAX_LLM_TERM_TARGET:
        raise _invalid(f"第 {row_no} 条候选译文最多 {MAX_LLM_TERM_TARGET} 个字符", index=index, field="target")
    try:
        category = _coerce_category(raw.get("category"), strict=strict)
    except TermError as exc:
        raise _invalid(f"第 {row_no} 条候选: {exc.message}", index=index, field="category") from exc
    try:
        confidence = _coerce_confidence(raw.get("confidence"), strict=strict)
    except TermError as exc:
        raise _invalid(f"第 {row_no} 条候选: {exc.message}", index=index, field="confidence") from exc
    try:
        aliases = _clean_aliases(raw.get("aliases"), source=source, strict=strict)
    except TermError as exc:
        raise _invalid(f"第 {row_no} 条候选: {exc.message}", index=index, field="aliases") from exc
    try:
        relations = _clean_relations(raw.get("relations"), strict=strict)
    except TermError as exc:
        raise _invalid(f"第 {row_no} 条候选: {exc.message}", index=index, field="relations") from exc
    role = raw.get("role")
    if role is not None:
        if not isinstance(role, dict):
            if strict:
                raise _invalid(f"第 {row_no} 条候选 role 必须是对象", index=index, field="role")
        else:
            try:
                role_relation = _clean_relations([role], strict=strict)
            except TermError as exc:
                raise _invalid(f"第 {row_no} 条候选: {exc.message}", index=index, field="role") from exc
            relations = _merge_relations(relations, role_relation)
    try:
        evidence = _clean_evidence(raw.get("evidence") or [], strict=strict)
    except TermError as exc:
        raise _invalid(f"第 {row_no} 条候选: {exc.message}", index=index, field="evidence") from exc
    raw_fid = raw.get("fid")
    raw_page = raw.get("page")
    eff_fid = raw_fid if raw_fid not in (None, "") else fid
    eff_page = raw_page if raw_page not in (None, "") else page
    fixed_evidence: list[dict[str, Any]] = []
    for e in evidence:
        item_e = dict(e)
        item_e.setdefault("run_id", run_id)
        if not item_e.get("run_id"):
            item_e["run_id"] = run_id
        if eff_fid not in (None, "") and not item_e.get("fid"):
            item_e["fid"] = str(eff_fid)
        if eff_page not in (None, "") and item_e.get("page") is None:
            try:
                item_e["page"] = int(eff_page)
            except (TypeError, ValueError):
                pass
        fixed_evidence.append(item_e)
    if not fixed_evidence and (eff_fid not in (None, "") or eff_page not in (None, "")):
        fallback: dict[str, Any] = {"run_id": run_id}
        if eff_fid not in (None, ""):
            fallback["fid"] = str(eff_fid)
        if eff_page not in (None, ""):
            try:
                fallback["page"] = int(eff_page)
            except (TypeError, ValueError):
                pass
        fixed_evidence = [fallback]
    fixed_evidence = _merge_evidence([], fixed_evidence)
    note = raw.get("note")
    note = note.strip()[:MAX_TERM_NOTE_LENGTH] if isinstance(note, str) else ""
    pages = _extract_pages(fixed_evidence, [])
    page_hint = fixed_evidence[0].get("page") if fixed_evidence else None
    raw_variants = raw.get("variants")
    variants_in: list[dict[str, Any]] = []
    if isinstance(raw_variants, list):
        for v in raw_variants[:MAX_VARIANTS]:
            normalized = _normalize_variant(
                v, run_id=run_id, default_confidence=confidence
            )
            if normalized is not None:
                variants_in.append(normalized)
                pages |= _extract_pages([], [normalized])
    if not any(v["target"] == target for v in variants_in):
        variants_in.insert(
            0,
            {
                "target": target,
                "count": 1,
                "confidence": confidence,
                "run_ids": [run_id],
                "see_pages": [],
                "first_page": page_hint,
                "last_page": page_hint,
            },
        )
    else:
        for v in variants_in:
            if v["target"] == target:
                if confidence is not None and (v["confidence"] is None or confidence > v["confidence"]):
                    v["confidence"] = confidence
                break
    extra_run_ids = [str(x) for x in (raw.get("run_ids") or []) if x not in (None, "")]
    if run_id not in extra_run_ids:
        extra_run_ids.append(run_id)
    occurrence_inc = sum(int(v["count"]) for v in variants_in)
    return {
        "source": source,
        "source_key": source_key_of(source),
        "dedupe_key": dedupe_key_of(source),
        "target": target,
        "category": category,
        "aliases": aliases,
        "relations": relations,
        "evidence": fixed_evidence,
        "note": note,
        "confidence": confidence,
        "variants": variants_in,
        "run_id": run_id,
        "run_ids": extra_run_ids,
        "occurrence_inc": occurrence_inc,
        "pages": pages,
        "origin": origin,
        "source_language": source_language,
    }


def _variant_page(v: dict[str, Any]) -> tuple[Any, Any]:
    return v.get("first_page"), v.get("last_page")


def _merge_variant_pages(existing: dict[str, Any], inc: dict[str, Any]) -> None:
    first_old, last_old = _variant_page(existing)
    first_new, last_new = _variant_page(inc)
    firsts = [x for x in (first_old, first_new) if isinstance(x, (int, float))]
    lasts = [x for x in (last_old, last_new) if isinstance(x, (int, float))]
    if firsts:
        existing["first_page"] = min(firsts)
    elif first_new is not None and first_old is None:
        existing["first_page"] = first_new
    if lasts:
        existing["last_page"] = max(lasts)
    elif last_new is not None and last_old is None:
        existing["last_page"] = last_new


def _sort_variants(variants: list[dict[str, Any]], *, prefer_target: str | None = None) -> list[dict[str, Any]]:
    def key(v: dict[str, Any]) -> tuple:
        conf = v.get("confidence")
        conf_value = float(conf) if isinstance(conf, (int, float)) and not isinstance(conf, bool) else -1.0
        prefer = 0 if prefer_target is not None and v.get("target") == prefer_target else 1
        return (-int(v.get("count") or 0), -conf_value, prefer)

    return sorted(variants, key=key)


def _merge_proposal_columns(existing: Any, item: dict[str, Any], now: int) -> dict[str, Any]:
    """把一条归一化 LLM 项聚合进既有候选（返回要 UPDATE 的列 dict）。"""
    existing_variants: list[dict[str, Any]] = []
    for v in loads_list(existing["variants_json"]):
        normalized = _normalize_variant(v, run_id=item["run_id"])
        if normalized is not None:
            # 保留既有 variant 的原始计数/置信度（normalize 默认 count=1 可能低估）
            try:
                normalized["count"] = max(1, int(v.get("count") or 1))
            except (TypeError, ValueError):
                normalized["count"] = 1
            if v.get("confidence") is not None:
                try:
                    normalized["confidence"] = float(v["confidence"])
                except (TypeError, ValueError):
                    pass
            existing_variants.append(normalized)
    by_target: dict[str, dict[str, Any]] = {v["target"]: v for v in existing_variants}
    for inc in item["variants"]:
        current = by_target.get(inc["target"])
        if current is None:
            clone = dict(inc)
            clone["run_ids"] = list(inc.get("run_ids") or [])
            clone["see_pages"] = list(inc.get("see_pages") or [])
            existing_variants.append(clone)
            by_target[inc["target"]] = clone
            continue
        current["count"] = int(current.get("count") or 1) + int(inc.get("count") or 1)
        if inc.get("confidence") is not None:
            old_conf = current.get("confidence")
            if old_conf is None or float(inc["confidence"]) > float(old_conf):
                current["confidence"] = inc["confidence"]
        current["run_ids"] = list(dict.fromkeys([*(current.get("run_ids") or []), *(inc.get("run_ids") or [])]))
        current["see_pages"] = list(
            dict.fromkeys([*(current.get("see_pages") or []), *(inc.get("see_pages") or [])])
        )
        _merge_variant_pages(current, inc)
    existing_target = str(existing["target"] or "")
    variants = _sort_variants(existing_variants, prefer_target=existing_target)
    variants = variants[:MAX_VARIANTS]
    status = str(existing["status"] or "pending")
    if status == "pending":
        best_target = variants[0]["target"] if variants else existing_target
    else:
        best_target = existing_target or (variants[0]["target"] if variants else "")
    existing_cat = str(existing["category"] or "concept")
    if existing_cat == "concept" and item["category"] != "concept":
        category = item["category"]
    else:
        category = existing_cat
    aliases = _merge_aliases(
        loads_list(existing["aliases_json"]),
        item["aliases"],
        source=str(existing["source"]),
        source_key=str(existing["source_key"]),
    )
    relations = _merge_relations(loads_list(existing["relations_json"]), item["relations"])
    evidence = _merge_evidence(loads_list(existing["evidence_json"]), item["evidence"])
    run_ids = list(dict.fromkeys([*loads_list(existing["run_ids_json"]), *item["run_ids"]]))
    pages = _extract_pages(evidence, variants)
    page_count = max(int(existing["page_count"] or 0), len(pages))
    old_conf = existing["confidence"]
    new_conf: float | None
    if old_conf is None:
        new_conf = item["confidence"]
    else:
        new_conf = max(float(old_conf), float(item["confidence"]))
    origin = str(existing["origin"] or "llm")
    if origin not in ("manual", "import"):
        origin = item["origin"]
    note = str(existing["note"] or "") or item["note"]
    return {
        "category": category,
        "aliases_json": dumps(aliases),
        "target": best_target,
        "variants_json": dumps(variants),
        "confidence": new_conf,
        "relations_json": dumps(relations),
        "evidence_json": dumps(evidence),
        "note": note,
        "occurrence_count": int(existing["occurrence_count"] or 1) + int(item["occurrence_inc"]),
        "page_count": page_count,
        "origin": origin,
        "run_ids_json": dumps(run_ids),
        "last_seen_at": now,
        "updated_at": now,
        "dirty": 1,
    }


def _insert_proposal_row(conn: sqlite3.Connection, pid: str, target: str, item: dict[str, Any], now: int) -> str:
    tpid = new_tpid()
    variants = _sort_variants(item["variants"])[:MAX_VARIANTS]
    best_target = variants[0]["target"] if variants else item["target"]
    pages = set(item["pages"]) | _extract_pages(item["evidence"], variants)
    conn.execute(
        "INSERT INTO term_proposal(tpid, pid, source_language, target_language, source, source_key, dedupe_key, "
        "category, aliases_json, target, variants_json, confidence, relations_json, evidence_json, note, "
        "occurrence_count, page_count, status, origin, run_ids_json, created_by, updated_by, dirty, "
        "first_seen_at, last_seen_at, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, 'local', 'llm', 1, ?, ?, ?, ?)",
        (
            tpid,
            str(pid),
            item["source_language"],
            str(target),
            item["source"],
            item["source_key"],
            item["dedupe_key"],
            item["category"],
            dumps(item["aliases"]),
            best_target,
            dumps(variants),
            item["confidence"],
            dumps(item["relations"]),
            dumps(item["evidence"]),
            item["note"],
            int(item["occurrence_inc"]),
            len(pages),
            item["origin"],
            dumps(item["run_ids"]),
            now,
            now,
            now,
            now,
        ),
    )
    return tpid


def _approved_index(db: Any, pid: str, target: str) -> tuple[dict[str, dict], dict[str, dict]]:
    by_source_key: dict[str, dict] = {}
    by_dedupe: dict[str, dict] = {}
    try:
        glossary = resolve_effective_glossary(db, pid, target)
    except TermError:
        return by_source_key, by_dedupe
    for entry in glossary.get("entries", []):
        by_source_key[str(entry["source_key"])] = entry
        by_dedupe[dedupe_key_of(str(entry["source"]))] = entry
    return by_source_key, by_dedupe


def ingest_llm_terms(
    db: Any,
    pid: str,
    target_language: str,
    run_id: str,
    items: list[dict[str, Any]],
    *,
    fid: Any = None,
    page: Any = None,
    origin: str = "llm",
    strict: bool = False,
    source_language: str | None = None,
) -> dict[str, Any]:
    """把 LLM ``terms[]`` 聚合成候选（dedupe / evidence / variants），**不改已审核库**。

    - ``strict=True``（D2 HTTP 用）：任何非法项 → ``TermError(422, 111, detail={index,...})``，不写库；
    - ``strict=False``（默认，LLM runner 用）：非法项记入 ``invalid[]`` 并跳过；
    - 已存在候选：累加 variants/evidence/occurrence/run_ids，已 accepted/rejected 的只更新统计；
    - 聚合唯一键 ``(pid, target_language, dedupe_key)``；
    - 返回 ``{created, updated, total, invalid, proposals:[brief], approved_hits, approved_conflicts}``。
    """
    ensure_tables(db)
    project = _project_row(db, pid)
    target = resolve_query_target(db, pid, target_language, required=True)
    assert target is not None
    if not isinstance(items, list):
        raise TermError(422, CODE_REQUEST_INVALID, "items 必须是数组")
    origin_value = origin if origin in ORIGINS else "llm"
    src_lang = (
        _clean_text(source_language, field="source_language", max_length=16)
        if source_language
        else str(project["source_language"] or "")
    )
    now = _now()
    run_id_text = str(run_id).strip() if run_id is not None and str(run_id).strip() else f"run-{now}"
    raw_items: list[Any] = list(items)
    invalid: list[dict[str, Any]] = []
    if len(raw_items) > MAX_PROPOSALS_PER_INGEST:
        if strict:
            raise _invalid(f"一次最多 {MAX_PROPOSALS_PER_INGEST} 条候选", index=MAX_PROPOSALS_PER_INGEST)
        invalid.append({"index": MAX_PROPOSALS_PER_INGEST, "message": f"超过 {MAX_PROPOSALS_PER_INGEST} 条，已截断"})
        raw_items = raw_items[:MAX_PROPOSALS_PER_INGEST]
    prepared: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_items):
        try:
            prepared.append(
                _prepare_llm_item(
                    raw,
                    index=index,
                    run_id=run_id_text,
                    fid=fid,
                    page=page,
                    origin=origin_value,
                    source_language=src_lang,
                    strict=strict,
                )
            )
        except TermError as exc:
            if strict:
                raise
            invalid.append({"index": index, "message": exc.message})
    approved_by_key, approved_by_dedupe = _approved_index(db, str(pid), target)
    created = 0
    updated = 0
    touched: list[str] = []
    with db.transaction() as conn:
        for item in prepared:
            existing = conn.execute(
                "SELECT * FROM term_proposal WHERE pid = ? AND target_language = ? AND dedupe_key = ?",
                (str(pid), target, item["dedupe_key"]),
            ).fetchone()
            if existing is None:
                tpid = _insert_proposal_row(conn, str(pid), target, item, now)
                created += 1
            else:
                tpid = str(existing["tpid"])
                columns = _merge_proposal_columns(existing, item, now)
                assignments = ", ".join(f"{key} = ?" for key in columns)
                conn.execute(
                    f"UPDATE term_proposal SET {assignments} WHERE tpid = ?",  # noqa: S608 - 列名内部常量
                    [*columns.values(), tpid],
                )
                updated += 1
            touched.append(tpid)
    proposals: list[dict[str, Any]] = []
    approved_hits: list[dict[str, Any]] = []
    approved_conflicts: list[dict[str, Any]] = []
    for tpid in list(dict.fromkeys(touched)):
        row = db.query_one("SELECT * FROM term_proposal WHERE tpid = ?", (tpid,))
        if row is None:
            continue
        proposals.append(rec.proposal_brief(row))
        approved = approved_by_key.get(str(row["source_key"])) or approved_by_dedupe.get(
            dedupe_key_of(str(row["source"]))
        )
        if approved is not None:
            if str(approved["target"]) == str(row["target"]):
                approved_hits.append(
                    {"source": row["source"], "target": row["target"], "proposal_id": tpid}
                )
            else:
                approved_conflicts.append(
                    {
                        "source": row["source"],
                        "approved_target": approved["target"],
                        "llm_target": row["target"],
                        "proposal_id": tpid,
                    }
                )
    if touched:
        _enqueue_proposals(db, str(pid), target)
    return {
        "created": created,
        "updated": updated,
        "total": created + updated,
        "invalid": invalid,
        "proposals": proposals,
        "approved_hits": approved_hits,
        "approved_conflicts": approved_conflicts,
    }


def _clean_applied_aliases(raw: Any, source: str) -> list[str]:
    return _clean_aliases(raw, source=source, strict=True)


def _create_set_row(
    conn: sqlite3.Connection,
    pid: str,
    target_language: str,
    source_language: str,
    name: str,
    now: int,
    *,
    sync_to_project_set: bool = True,
) -> str:
    tsid = new_tsid()
    conn.execute(
        "INSERT INTO term_set(tsid, team_id, pid, name, description, source_language, target_language, "
        "sync_to_project_set, inherit_to_all_projects, entry_count, origin, version, created_by, updated_by, "
        "dirty, created_at, updated_at) VALUES (?, ?, ?, ?, '', ?, ?, ?, 0, 0, 'local', 1, 'local', 'local', 1, ?, ?)",
        (
            tsid,
            DEFAULT_TEAM_ID,
            str(pid),
            name,
            str(source_language),
            str(target_language),
            1 if sync_to_project_set else 0,
            now,
            now,
        ),
    )
    return tsid


def _unique_set_name(conn: sqlite3.Connection, pid: str, target_language: str, base: str) -> str:
    name = base
    suffix = 2
    while (
        conn.execute(
            "SELECT 1 FROM term_set WHERE pid = ? AND target_language = ? AND name = ? AND deleted_at IS NULL",
            (str(pid), str(target_language), name),
        ).fetchone()
        is not None
    ):
        name = f"{base} ({suffix})"
        suffix += 1
    return name


def _ensure_landing_set(conn: sqlite3.Connection, pid: str, prop: Any, now: int) -> tuple[Any, bool]:
    row = conn.execute(
        "SELECT * FROM term_set WHERE pid = ? AND target_language = ? AND origin = 'local' AND deleted_at IS NULL "
        "AND name NOT LIKE ? ORDER BY updated_at DESC, created_at DESC LIMIT 1",
        (str(pid), str(prop["target_language"]), f"% · {CONFLICT_SET_SUFFIX}"),
    ).fetchone()
    if row is not None:
        return row, False
    base = f"{DEFAULT_LANDING_SET_PREFIX} · {prop['target_language']}"
    name = _unique_set_name(conn, str(pid), str(prop["target_language"]), base)
    tsid = _create_set_row(
        conn, str(pid), str(prop["target_language"]), str(prop["source_language"]), name, now
    )
    row = conn.execute("SELECT * FROM term_set WHERE tsid = ?", (tsid,)).fetchone()
    return row, True


def _ensure_conflict_set(conn: sqlite3.Connection, pid: str, prop: Any, now: int) -> tuple[Any, bool]:
    """冲突保留集：`LLM 摘录 · <target> · 冲突保留`；`sync_to_project_set=0`（不进共享池/合并候选）。"""
    base = f"{DEFAULT_LANDING_SET_PREFIX} · {prop['target_language']} · {CONFLICT_SET_SUFFIX}"
    row = conn.execute(
        "SELECT * FROM term_set WHERE pid = ? AND target_language = ? AND name = ? AND deleted_at IS NULL",
        (str(pid), str(prop["target_language"]), base),
    ).fetchone()
    if row is not None:
        if str(row["origin"] or "local") != "local":
            raise TermError(
                409, CODE_PROPOSAL_ACCEPT_CONFLICT, "冲突保留集被线上镜像占用，无法写入", reason="conflict_set_readonly"
            )
        if row["sync_to_project_set"] or row["inherit_to_all_projects"]:
            # 保证冲突保留集不进入项目集共享池（若为旧版本/人工同名集则收敛）
            conn.execute(
                "UPDATE term_set SET sync_to_project_set = 0, inherit_to_all_projects = 0, updated_at = ?, "
                "version = version + 1, dirty = 1 WHERE tsid = ?",
                (now, str(row["tsid"])),
            )
            row = conn.execute("SELECT * FROM term_set WHERE tsid = ?", (str(row["tsid"]),)).fetchone()
        return row, False
    name = _unique_set_name(conn, str(pid), str(prop["target_language"]), base)
    tsid = _create_set_row(
        conn,
        str(pid),
        str(prop["target_language"]),
        str(prop["source_language"]),
        name,
        now,
        sync_to_project_set=False,
    )
    row = conn.execute("SELECT * FROM term_set WHERE tsid = ?", (tsid,)).fetchone()
    return row, True


def _insert_entry_from_proposal(
    conn: sqlite3.Connection,
    tsid: str,
    pid: str,
    prop: Any,
    *,
    target: str,
    category_arg: str | None,
    aliases: list[str],
    relations: list[dict],
    locked_arg: bool | None,
    gender_arg: str | None = None,
    formality_arg: str | None = None,
    note_arg: str | None = None,
    now: int,
) -> str:
    teid = new_teid()
    last = conn.execute("SELECT MAX(sort) AS m FROM term_entry WHERE tsid = ?", (str(tsid),)).fetchone()
    sort = int(last["m"]) + 1 if last is not None and last["m"] is not None else 0
    source = str(prop["source"])
    category = category_arg if category_arg is not None else _coerce_category(prop["category"], strict=False)
    origin = prop["origin"] if prop["origin"] in ORIGINS else "llm"
    note = note_arg if note_arg is not None else str(prop["note"] or "")
    conn.execute(
        "INSERT INTO term_entry(teid, tsid, pid, source, source_key, target, note, category, aliases_json, "
        "gender, formality, relations_json, evidence_json, enabled, locked, origin, sort, version, "
        "created_by, updated_by, dirty, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 1, 'local', 'local', 1, ?, ?)",
        (
            teid,
            str(tsid),
            str(pid),
            source,
            str(prop["source_key"]),
            target,
            note,
            category,
            dumps(aliases),
            gender_arg,
            formality_arg,
            dumps(relations),
            dumps(loads_list(prop["evidence_json"])),
            1 if locked_arg else 0,
            origin,
            sort,
            now,
            now,
        ),
    )
    return teid


def _merge_into_entry(
    conn: sqlite3.Connection,
    existing: Any,
    *,
    prop_source: str,
    prop_target: str,
    prop_category: str,
    category_arg: str | None,
    aliases: list[str],
    relations: list[dict],
    evidence: list[dict],
    prop_note: str,
    locked_arg: bool | None,
    gender_arg: str | None = None,
    formality_arg: str | None = None,
    note_arg: str | None = None,
    now: int,
) -> None:
    ex_source = str(existing["source"])
    ex_key = str(existing["source_key"])
    new_aliases = _merge_aliases(
        loads_list(existing["aliases_json"]), [prop_source, *aliases], source=ex_source, source_key=ex_key
    )
    new_relations = _merge_relations(loads_list(existing["relations_json"]), relations)
    new_evidence = _merge_evidence(loads_list(existing["evidence_json"]), evidence)
    ex_cat = str(existing["category"] or "concept")
    if category_arg is not None:
        new_category = category_arg
    elif ex_cat == "concept" and prop_category != "concept":
        new_category = prop_category
    else:
        new_category = ex_cat
    new_note = note_arg if note_arg is not None else (str(existing["note"] or "") or prop_note)
    new_gender = gender_arg if gender_arg is not None else existing["gender"]
    new_formality = formality_arg if formality_arg is not None else existing["formality"]
    new_locked = bool(locked_arg) if locked_arg is not None else bool(existing["locked"])
    conn.execute(
        "UPDATE term_entry SET target = ?, category = ?, aliases_json = ?, gender = ?, formality = ?, "
        "relations_json = ?, evidence_json = ?, note = ?, locked = ?, version = version + 1, "
        "updated_by = 'local', dirty = 1, updated_at = ? WHERE teid = ?",
        (
            prop_target,
            new_category,
            dumps(new_aliases),
            new_gender,
            new_formality,
            dumps(new_relations),
            dumps(new_evidence),
            new_note,
            1 if new_locked else 0,
            now,
            str(existing["teid"]),
        ),
    )


def _accept_conflict_error(
    existing_dto: dict[str, Any],
    prop: Any,
    *,
    message: str,
    hint: str,
    reason: str,
) -> TermError:
    return TermError(
        409,
        CODE_PROPOSAL_ACCEPT_CONFLICT,
        message,
        detail={"existing": existing_dto, "proposal": rec.proposal_to_api(prop)},
        hint=hint,
        reason=reason,
    )


def accept_proposal(
    db: Any,
    pid: str,
    proposal_id: str,
    *,
    term_set_id: str | None = None,
    target: str | None = None,
    category: str | None = None,
    aliases: list[str] | None = None,
    relations: list[dict] | None = None,
    locked: bool | None = None,
    gender: str | None = None,
    formality: str | None = None,
    note: str | None = None,
    conflict_policy: str = "error",
    force: bool = False,
    protect_human: bool = False,
    target_language: str | None = None,
) -> dict[str, Any]:
    """D5：采纳单条候选（原子）。

    - 同 source 同 target → 合并 aliases/relations/evidence（不冲突）；
    - 异 target：``error``→409/7016；``skip``→200 skipped（候选保持 pending）；
      ``replace``→覆盖（现有条目 locked 时仅显式 ``locked:false`` 或 ``force=True`` 可覆盖）；
      ``keep_both``→现条目不动，新译名进 ``LLM 摘录 · <target> · 冲突保留`` 集；
    - ``protect_human=True``：现有条目 origin∈manual/import 且异 target → 不覆盖（409/7016，
      reason=human_conflict；批量/自动审核归类为 skipped）；
    - 缺省落点：该项目该 target 最近 edit_time 的自建集；无则自动建 ``LLM 摘录 · <target>``。
    """
    ensure_tables(db)
    _project_row(db, pid)
    prop = _proposal_row(db, pid, proposal_id)
    if conflict_policy not in ("error", "replace", "skip", "keep_both"):
        raise _invalid("conflict_policy 不合法", field="conflict_policy")
    if prop["status"] == "accepted":
        entry = None
        if prop["accepted_teid"]:
            cand = db.query_one("SELECT * FROM term_entry WHERE teid = ?", (str(prop["accepted_teid"]),))
            if cand is not None and cand["deleted_at"] is None:
                entry = cand
        if entry is not None:
            return {
                "message": "候选已采纳",
                "term": rec.entry_to_api(entry),
                "proposal": rec.proposal_to_api(prop),
                "term_set_id": str(entry["tsid"]),
                "created": False,
                "merged": False,
                "skipped": False,
                "kept_both": False,
                "already_accepted": True,
            }
    if prop["status"] not in ("pending", "accepted"):
        raise TermError(
            409,
            CODE_PROPOSAL_STATE_INVALID,
            f"候选状态为 {prop['status']}，不能采纳（可先恢复为待审核）",
        )
    if target_language is not None and str(target_language) != str(prop["target_language"]):
        raise TermError(422, CODE_LANGUAGE_PAIR_INVALID, "target_language 与候选不一致")
    if target is not None:
        final_target = _clean_text(target, field="target", max_length=MAX_TERM_TARGET_LENGTH, required=True)
    else:
        final_target = str(prop["target"] or "").strip()
    if not final_target:
        raise _invalid("候选缺少译文 target，不能采纳", field="target")
    prop_source = str(prop["source"])
    prop_category = _coerce_category(prop["category"], strict=False)
    category_arg = _coerce_category(category, strict=True) if category is not None else None
    final_aliases = (
        _clean_aliases(aliases, source=prop_source, strict=True)
        if aliases is not None
        else loads_list(prop["aliases_json"])
    )
    final_relations = (
        _clean_relations(relations, strict=True)
        if relations is not None
        else loads_list(prop["relations_json"])
    )
    locked_arg = _clean_bool(locked, field="locked") if locked is not None else None
    gender_arg = _coerce_gender(gender, strict=True) if gender is not None else None
    formality_arg = _coerce_formality(formality, strict=True) if formality is not None else None
    note_arg = (
        _clean_text(note, field="note", max_length=MAX_TERM_NOTE_LENGTH) if note is not None else None
    )
    prop_evidence = loads_list(prop["evidence_json"])
    prop_note = str(prop["note"] or "")
    now = _now()
    accepted_tsid = ""
    teid = ""
    created = False
    merged = False
    kept_both = False
    existing_dto: dict[str, Any] | None = None
    conflict_set_id: str | None = None
    with db.transaction() as conn:
        if term_set_id is not None:
            target_set = conn.execute("SELECT * FROM term_set WHERE tsid = ?", (str(term_set_id),)).fetchone()
            if (
                target_set is None
                or target_set["deleted_at"] is not None
                or str(target_set["pid"]) != str(pid)
            ):
                raise TermError(404, CODE_TERM_SET_NOT_EXIST, f"项目术语集不存在: {term_set_id}")
            if str(target_set["origin"] or "local") != "local":
                raise TermError(403, CODE_ONLINE_MIRROR_READONLY, "线上镜像术语集只读")
            if str(target_set["target_language"]) != str(prop["target_language"]):
                raise TermError(422, CODE_LANGUAGE_PAIR_INVALID, "术语集目标语言与候选不一致")
        else:
            target_set, _ = _ensure_landing_set(conn, str(pid), prop, now)
        tsid = str(target_set["tsid"])
        entries = conn.execute(
            "SELECT * FROM term_entry WHERE tsid = ? AND deleted_at IS NULL", (tsid,)
        ).fetchall()
        existing = None
        for e in entries:
            if str(e["source_key"]) == str(prop["source_key"]):
                existing = e
                break
        if existing is None:
            dk = str(prop["dedupe_key"] or dedupe_key_of(prop_source))
            for e in entries:
                if dedupe_key_of(str(e["source"])) == dk:
                    existing = e
                    break

        if existing is not None and str(existing["target"]) != final_target:
            existing_dto = rec.entry_to_api(existing)
            locked_now = bool(existing["locked"])
            human_now = str(existing["origin"] or "manual") in ("manual", "import")
            if conflict_policy == "skip":
                return {
                    "message": "已跳过（目标冲突，未写入）",
                    "term": existing_dto,
                    "proposal": rec.proposal_to_api(prop),
                    "term_set_id": tsid,
                    "created": False,
                    "merged": False,
                    "skipped": True,
                    "reason": "skip",
                    "kept_both": False,
                    "existing_term": existing_dto,
                }
            if conflict_policy == "error":
                raise _accept_conflict_error(
                    existing_dto,
                    prop,
                    message="候选与现有术语译名冲突",
                    hint="请选择 conflict_policy: replace / skip / keep_both，或先修改现有条目",
                    reason="conflict",
                )
            if conflict_policy == "replace":
                if not force and locked_now and locked_arg is not False:
                    raise _accept_conflict_error(
                        existing_dto,
                        prop,
                        message="现有术语条目已锁定，不能自动覆盖",
                        hint="如确需覆盖请显式传 locked:false（或 force:true）",
                        reason="locked",
                    )
                if not force and protect_human and human_now:
                    raise _accept_conflict_error(
                        existing_dto,
                        prop,
                        message="现有术语条目为人工维护，自动审核不覆盖",
                        hint="请人工确认后覆盖（手工采纳可传 conflict_policy=replace）",
                        reason="human_conflict",
                    )
                _merge_into_entry(
                    conn,
                    existing,
                    prop_source=prop_source,
                    prop_target=final_target,
                    prop_category=prop_category,
                    category_arg=category_arg,
                    aliases=final_aliases,
                    relations=final_relations,
                    evidence=prop_evidence,
                    prop_note=prop_note,
                    locked_arg=locked_arg,
                    gender_arg=gender_arg,
                    formality_arg=formality_arg,
                    note_arg=note_arg,
                    now=now,
                )
                teid = str(existing["teid"])
                merged = True
                accepted_tsid = tsid
                _bump_set(conn, tsid, now)
            else:  # keep_both
                kept_both = True
                cset, _ = _ensure_conflict_set(conn, str(pid), prop, now)
                ctsid = str(cset["tsid"])
                conflict_set_id = ctsid
                centries = conn.execute(
                    "SELECT * FROM term_entry WHERE tsid = ? AND deleted_at IS NULL", (ctsid,)
                ).fetchall()
                cexist = None
                for e in centries:
                    if str(e["source_key"]) == str(prop["source_key"]):
                        cexist = e
                        break
                if cexist is not None and str(cexist["target"]) != final_target:
                    raise _accept_conflict_error(
                        rec.entry_to_api(cexist),
                        prop,
                        message="冲突保留集中已存在同名但不同译名的条目",
                        hint="请先处理冲突保留集中的旧条目，或改用其他冲突策略",
                        reason="conflict_set_conflict",
                    )
                if cexist is not None:
                    _merge_into_entry(
                        conn,
                        cexist,
                        prop_source=prop_source,
                        prop_target=final_target,
                        prop_category=prop_category,
                        category_arg=category_arg,
                        aliases=final_aliases,
                        relations=final_relations,
                        evidence=prop_evidence,
                        prop_note=prop_note,
                        locked_arg=locked_arg,
                        gender_arg=gender_arg,
                        formality_arg=formality_arg,
                        note_arg=note_arg,
                        now=now,
                    )
                    teid = str(cexist["teid"])
                    merged = True
                else:
                    teid = _insert_entry_from_proposal(
                        conn,
                        ctsid,
                        str(pid),
                        prop,
                        target=final_target,
                        category_arg=category_arg,
                        aliases=final_aliases,
                        relations=final_relations,
                        locked_arg=locked_arg,
                        gender_arg=gender_arg,
                        formality_arg=formality_arg,
                        note_arg=note_arg,
                        now=now,
                    )
                    created = True
                accepted_tsid = ctsid
                _bump_set(conn, ctsid, now)
        else:
            if existing is None:
                teid = _insert_entry_from_proposal(
                    conn,
                    tsid,
                    str(pid),
                    prop,
                    target=final_target,
                    category_arg=category_arg,
                    aliases=final_aliases,
                    relations=final_relations,
                    locked_arg=locked_arg,
                    gender_arg=gender_arg,
                    formality_arg=formality_arg,
                    note_arg=note_arg,
                    now=now,
                )
                created = True
            else:
                _merge_into_entry(
                    conn,
                    existing,
                    prop_source=prop_source,
                    prop_target=final_target,
                    prop_category=prop_category,
                    category_arg=category_arg,
                    aliases=final_aliases,
                    relations=final_relations,
                    evidence=prop_evidence,
                    prop_note=prop_note,
                    locked_arg=locked_arg,
                    gender_arg=gender_arg,
                    formality_arg=formality_arg,
                    note_arg=note_arg,
                    now=now,
                )
                teid = str(existing["teid"])
                merged = True
            accepted_tsid = tsid
            _bump_set(conn, tsid, now)
        conn.execute(
            "UPDATE term_proposal SET status = 'accepted', accepted_tsid = ?, accepted_teid = ?, "
            "updated_at = ?, updated_by = 'local', dirty = 1 WHERE tpid = ?",
            (accepted_tsid, teid, now, str(prop["tpid"])),
        )
    final_entry = _entry_row(db, teid)
    final_prop = _proposal_row(db, pid, proposal_id)
    _enqueue_set(db, accepted_tsid)
    if conflict_set_id and conflict_set_id != accepted_tsid:
        _enqueue_set(db, conflict_set_id)
    _enqueue_proposals(db, str(pid), str(prop["target_language"]))
    result: dict[str, Any] = {
        "message": "采纳成功",
        "term": rec.entry_to_api(final_entry),
        "proposal": rec.proposal_to_api(final_prop),
        "term_set_id": accepted_tsid,
        "created": created,
        "merged": merged,
        "skipped": False,
        "kept_both": kept_both,
    }
    if existing_dto is not None:
        result["existing_term"] = existing_dto
    return result


def accept_proposals(
    db: Any,
    pid: str,
    proposal_ids: Iterable[str] | None = None,
    *,
    target_language: str | None = None,
    run_id: str | None = None,
    term_set_id: str | None = None,
    conflict_policy: str = "error",
    locked: bool | None = None,
    force: bool = False,
    protect_human: bool = False,
    per_item: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """D7：批量采纳（逐条结果，互不影响）。``proposal_ids=None`` 时按 ``run_id`` 选该 run 的 pending 候选。"""
    ensure_tables(db)
    _project_row(db, pid)
    if conflict_policy not in ("error", "replace", "skip", "keep_both"):
        raise _invalid("conflict_policy 不合法", field="conflict_policy")
    ids: list[str]
    if proposal_ids is None:
        if not run_id:
            raise _invalid("proposal_ids 或 run_id 至少提供一个")
        target = resolve_query_target(db, pid, target_language, required=True)
        rows = db.query_all(
            "SELECT tpid, run_ids_json FROM term_proposal WHERE pid = ? AND target_language = ? "
            "AND status = 'pending' AND deleted_at IS NULL ORDER BY last_seen_at DESC, occurrence_count DESC, tpid",
            (str(pid), str(target)),
        )
        ids = [
            str(r["tpid"])
            for r in rows
            if str(run_id) in [str(x) for x in loads_list(r["run_ids_json"])]
        ]
    else:
        if isinstance(proposal_ids, str):
            proposal_ids = [proposal_ids]
        ids = [str(x) for x in proposal_ids if str(x).strip()]
    if len(ids) > MAX_PROPOSALS_PER_BATCH:
        raise _invalid(f"一次最多处理 {MAX_PROPOSALS_PER_BATCH} 条候选")
    accepted = 0
    skipped = 0
    failed = 0
    accepted_ids: list[str] = []
    skipped_ids: list[str] = []
    failed_ids: list[str] = []
    conflicts: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    for tpid in ids:
        overrides = per_item.get(tpid) if per_item else None
        call_kwargs: dict[str, Any] = {
            "term_set_id": term_set_id,
            "conflict_policy": conflict_policy,
            "locked": locked,
            "force": force,
            "protect_human": protect_human,
            "target_language": target_language,
        }
        if overrides:
            for key in (
                "term_set_id",
                "target",
                "category",
                "aliases",
                "relations",
                "locked",
                "gender",
                "formality",
                "note",
                "conflict_policy",
                "force",
                "protect_human",
            ):
                if key in overrides:
                    call_kwargs[key] = overrides[key]
        try:
            res = accept_proposal(db, pid, tpid, **call_kwargs)
        except TermError as exc:
            error = {"code": exc.code, "message": exc.message}
            detail = exc.extra.get("detail")
            detail = detail if isinstance(detail, dict) else {}
            if exc.code == CODE_PROPOSAL_ACCEPT_CONFLICT:
                reason = str(exc.extra.get("reason") or "conflict")
                skipped += 1
                skipped_ids.append(tpid)
                conflicts.append(
                    {
                        "id": tpid,
                        "code": exc.code,
                        "message": exc.message,
                        "reason": reason,
                        "existing": detail.get("existing"),
                        "proposal": detail.get("proposal"),
                        "hint": exc.extra.get("hint"),
                    }
                )
                results.append(
                    {
                        "id": tpid,
                        "ok": False,
                        "created": False,
                        "merged": False,
                        "skipped": True,
                        "kept_both": False,
                        "reason": reason,
                        "error": error,
                    }
                )
            else:
                failed += 1
                failed_ids.append(tpid)
                results.append(
                    {
                        "id": tpid,
                        "ok": False,
                        "created": False,
                        "merged": False,
                        "skipped": False,
                        "kept_both": False,
                        "error": error,
                    }
                )
            continue
        if res.get("kept_both"):
            # keep_both：新译名写进冲突保留集（确实写入了条目），但按契约计入 skipped（accepted 不含 keep_both）
            skipped += 1
            skipped_ids.append(tpid)
            results.append(
                {
                    "id": tpid,
                    "ok": True,
                    "created": bool(res.get("created")),
                    "merged": bool(res.get("merged")),
                    "skipped": False,
                    "kept_both": True,
                    "term": res.get("term"),
                    "term_set_id": res.get("term_set_id"),
                }
            )
        elif res.get("skipped"):
            skipped += 1
            skipped_ids.append(tpid)
            results.append(
                {
                    "id": tpid,
                    "ok": True,
                    "created": False,
                    "merged": False,
                    "skipped": True,
                    "kept_both": False,
                    "reason": str(res.get("reason") or "conflict"),
                    "term": res.get("term"),
                    "term_set_id": res.get("term_set_id"),
                }
            )
        else:
            accepted += 1
            accepted_ids.append(tpid)
            results.append(
                {
                    "id": tpid,
                    "ok": True,
                    "created": bool(res.get("created")),
                    "merged": bool(res.get("merged")),
                    "skipped": False,
                    "kept_both": bool(res.get("kept_both")),
                    "term": res.get("term"),
                    "term_set_id": res.get("term_set_id"),
                }
            )
    return {
        "message": "处理完成",
        "accepted": accepted,
        "skipped": skipped,
        "failed": failed,
        "accepted_ids": accepted_ids,
        "skipped_ids": skipped_ids,
        "failed_ids": failed_ids,
        "conflicts": conflicts,
        "results": results,
        "items": results,
    }


def auto_accept_pending(
    db: Any,
    pid: str,
    target_language: str,
    *,
    run_id: str | None = None,
    conflict_policy: str = "replace",
    protect_human: bool = True,
    term_set_id: str | None = None,
    min_confidence: float | None = None,
    categories: Iterable[str] | None = None,
    limit: int | None = 200,
) -> dict[str, Any]:
    """自动审核：把 pending 候选批量采纳（默认 replace + 保护 locked/人工条目）。

    - 同 target → 合并；异 target：现有条目 locked 或 origin∈manual/import → 跳过（候选留 pending）；
    - 其余按 ``conflict_policy``（replace 覆盖 unlocked llm 条目；skip 仅合并不覆盖）；
    - 返回同 ``accept_proposals``，另带 ``selected``。
    """
    ensure_tables(db)
    _project_row(db, pid)
    target = resolve_query_target(db, pid, target_language, required=True)
    assert target is not None
    rows = db.query_all(
        "SELECT * FROM term_proposal WHERE pid = ? AND target_language = ? AND status = 'pending' "
        "AND deleted_at IS NULL ORDER BY last_seen_at DESC, occurrence_count DESC, tpid",
        (str(pid), target),
    )
    cat_filter = {str(c) for c in categories} if categories else None
    ids: list[str] = []
    for r in rows:
        if run_id is not None and str(run_id) not in [str(x) for x in loads_list(r["run_ids_json"])]:
            continue
        if min_confidence is not None:
            conf = r["confidence"]
            if conf is None or float(conf) < float(min_confidence):
                continue
        if cat_filter is not None and str(r["category"] or "concept") not in cat_filter:
            continue
        ids.append(str(r["tpid"]))
        if limit is not None and len(ids) >= int(limit):
            break
    result = accept_proposals(
        db,
        pid,
        ids,
        target_language=target,
        term_set_id=term_set_id,
        conflict_policy=conflict_policy,
        protect_human=protect_human,
    )
    result["selected"] = len(ids)
    return result


def reject_proposal(db: Any, pid: str, proposal_id: str, *, reason: str = "") -> dict[str, Any]:
    """D6：忽略候选（已拒绝幂等；已采纳 → 409/7015 不可忽略）。"""
    ensure_tables(db)
    _project_row(db, pid)
    row = _proposal_row(db, pid, proposal_id)
    if row["status"] == "accepted":
        raise TermError(409, CODE_PROPOSAL_STATE_INVALID, "已采纳的候选不能忽略")
    if row["status"] == "rejected":
        return {"message": "候选已忽略", "proposal": rec.proposal_to_api(row)}
    reason_text = str(reason or "").strip()
    reason_text = reason_text[:512]
    now = _now()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE term_proposal SET status = 'rejected', reject_reason = ?, updated_at = ?, updated_by = 'local', dirty = 1 WHERE tpid = ?",
            (reason_text, now, str(proposal_id)),
        )
    row = _proposal_row(db, pid, proposal_id)
    _enqueue_proposals(db, str(pid), str(row["target_language"]))
    return {"message": "已忽略", "proposal": rec.proposal_to_api(row)}


def reject_proposals(
    db: Any, pid: str, proposal_ids: Iterable[str], *, reason: str = ""
) -> dict[str, Any]:
    """D8：批量忽略（逐条结果）。"""
    ensure_tables(db)
    _project_row(db, pid)
    if isinstance(proposal_ids, str):
        proposal_ids = [proposal_ids]
    ids = [str(x) for x in (proposal_ids or []) if str(x).strip()]
    if len(ids) > MAX_PROPOSALS_PER_BATCH:
        raise _invalid(f"一次最多处理 {MAX_PROPOSALS_PER_BATCH} 条候选")
    rejected = 0
    failed = 0
    results: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    for tpid in ids:
        try:
            res = reject_proposal(db, pid, tpid, reason=reason)
        except TermError as exc:
            failed += 1
            results.append(
                {"id": tpid, "ok": False, "error": {"code": exc.code, "message": exc.message}}
            )
            continue
        rejected += 1
        proposals.append(res["proposal"])
        results.append({"id": tpid, "ok": True})
    return {
        "message": "处理完成",
        "rejected": rejected,
        "failed": failed,
        "results": results,
        "proposals": proposals,
    }


def reopen_proposal(db: Any, pid: str, proposal_id: str) -> dict[str, Any]:
    """把 rejected 候选恢复为 pending（P1 可恢复；已采纳 → 409/7015）。"""
    ensure_tables(db)
    _project_row(db, pid)
    row = _proposal_row(db, pid, proposal_id)
    if row["status"] == "accepted":
        raise TermError(409, CODE_PROPOSAL_STATE_INVALID, "已采纳的候选不能恢复为待审核")
    if row["status"] == "pending":
        return {"message": "候选已是待审核", "proposal": rec.proposal_to_api(row)}
    now = _now()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE term_proposal SET status = 'pending', accepted_tsid = NULL, accepted_teid = NULL, "
            "reject_reason = '', updated_at = ?, updated_by = 'local', dirty = 1 WHERE tpid = ?",
            (now, str(proposal_id)),
        )
    row = _proposal_row(db, pid, proposal_id)
    _enqueue_proposals(db, str(pid), str(row["target_language"]))
    return {"message": "已恢复为待审核", "proposal": rec.proposal_to_api(row)}
