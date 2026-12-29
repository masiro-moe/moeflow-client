# -*- coding: utf-8 -*-
"""行 → API DTO（与线上 v1 + 设计增量字段同构；前端 ``toTermCamelCase`` 转 camel）。

字段名与线上 ``to_api()`` 保持一致；仅额外带少量同步/本地标识：
- term_set：``origin`` (local|online_mirror)、``online_id``、``online_team_id``、
  ``online_project_id``、``dirty``
- term_scheme：``source`` (local|online_mirror)、``online_id``、``dirty``
- proposal：按约定 DTO（``accepted_term_set`` / ``accepted_entry`` 对应 DB
  ``accepted_tsid`` / ``accepted_teid``）
"""
from __future__ import annotations

from typing import Any

from .db import iso_from_ms, loads_dict, loads_list, row_dict

__all__ = [
    "term_set_to_api",
    "entry_to_api",
    "scheme_entry_to_api",
    "scheme_to_api",
    "proposal_to_api",
    "proposal_brief",
    "clean_variants_for_api",
]


def term_set_to_api(row: Any, project_name: str | None = None) -> dict[str, Any]:
    r = row_dict(row)
    assert r is not None
    return {
        "id": r["tsid"],
        "team": r["team_id"],
        "project": {"id": r["pid"], "name": project_name or ""},
        "name": r["name"],
        "description": r["description"] or "",
        "source_language": r["source_language"],
        "target_language": r["target_language"],
        "sync_to_project_set": bool(r["sync_to_project_set"]),
        "inherit_to_all_projects": bool(r["inherit_to_all_projects"]),
        "entry_count": int(r["entry_count"] or 0),
        "origin": r.get("origin") or "local",
        "online_id": r.get("online_tsid"),
        "online_team_id": r.get("online_team_id"),
        "online_project_id": r.get("online_project_id"),
        "dirty": bool(r.get("dirty")),
        "created_by": r.get("created_by") or "local",
        "updated_by": r.get("updated_by") or "local",
        "create_time": iso_from_ms(r.get("created_at")),
        "edit_time": iso_from_ms(r.get("updated_at")),
    }


def entry_to_api(row: Any) -> dict[str, Any]:
    r = row_dict(row)
    assert r is not None
    return {
        "id": r["teid"],
        "term_set": r["tsid"],
        "source": r["source"],
        "source_key": r["source_key"],
        "target": r["target"],
        "note": r["note"] or "",
        "category": r.get("category") or "concept",
        "aliases": loads_list(r.get("aliases_json")),
        "gender": r.get("gender"),
        "formality": r.get("formality"),
        "relations": loads_list(r.get("relations_json")),
        "evidence": loads_list(r.get("evidence_json")),
        "enabled": bool(r["enabled"]),
        "locked": bool(r.get("locked")),
        "origin": r.get("origin") or "manual",
        "sort": int(r.get("sort") or 0),
        "create_time": iso_from_ms(r.get("created_at")),
        "edit_time": iso_from_ms(r.get("updated_at")),
    }


def scheme_entry_to_api(row: Any) -> dict[str, Any]:
    r = row_dict(row)
    assert r is not None
    return {
        "id": r["sceid"],
        "source": r["source"],
        "target": r["target"],
        "note": r["note"] or "",
        "category": r.get("category") or "concept",
        "aliases": loads_list(r.get("aliases_json")),
        "gender": r.get("gender"),
        "formality": r.get("formality"),
        "relations": loads_list(r.get("relations_json")),
        "evidence": loads_list(r.get("evidence_json")),
        "enabled": bool(r["enabled"]),
        "locked": bool(r.get("locked")),
        "origin": r.get("origin") or "manual",
        "sort": int(r.get("sort") or 0),
        "origins": loads_list(r.get("origins_json")),
        "create_time": iso_from_ms(r.get("created_at")),
        "edit_time": iso_from_ms(r.get("updated_at")),
    }


def scheme_to_api(row: Any, entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    r = row_dict(row)
    assert r is not None
    data: dict[str, Any] = {
        "id": r["scid"],
        "project_set": r["project_set_sid"],
        "name": r["name"],
        "description": r["description"] or "",
        "source_language": r["source_language"],
        "target_language": r["target_language"],
        "inherit_to_all_projects": bool(r["inherit_to_all_projects"]),
        "entry_count": int(r["entry_count"] or 0),
        "origin": loads_dict(r.get("origin_json")),
        "version": int(r.get("version") or 1),
        "source": r.get("origin") or "local",
        "online_id": r.get("online_scid"),
        "online_team_id": r.get("online_team_id"),
        "online_project_set_id": r.get("online_project_set_id"),
        "dirty": bool(r.get("dirty")),
        "created_by": r.get("created_by") or "local",
        "updated_by": r.get("updated_by") or "local",
        "create_time": iso_from_ms(r.get("created_at")),
        "edit_time": iso_from_ms(r.get("updated_at")),
    }
    if entries is not None:
        data["entries"] = entries
    return data


def clean_variants_for_api(raw: Any) -> list[dict[str, Any]]:
    items = raw if isinstance(raw, list) else []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        target = item.get("target")
        if not isinstance(target, str) or not target:
            continue
        out.append(
            {
                "target": target,
                "count": int(item.get("count") or 1),
                "confidence": item.get("confidence"),
                "run_ids": [str(x) for x in (item.get("run_ids") or []) if x],
                "see_pages": [str(x) for x in (item.get("see_pages") or []) if x is not None],
                "first_page": item.get("first_page"),
                "last_page": item.get("last_page"),
            }
        )
    return out


def proposal_to_api(row: Any, *, include_evidence: bool = True) -> dict[str, Any]:
    r = row_dict(row)
    assert r is not None
    evidence = loads_list(r.get("evidence_json"))
    return {
        "id": r["tpid"],
        "project": r["pid"],
        "source_language": r["source_language"],
        "target_language": r["target_language"],
        "source": r["source"],
        "source_key": r["source_key"],
        "dedupe_key": r["dedupe_key"],
        "category": r.get("category") or "concept",
        "aliases": loads_list(r.get("aliases_json")),
        "target": r.get("target") or "",
        "variants": clean_variants_for_api(loads_list(r.get("variants_json"))),
        "confidence": r.get("confidence"),
        "relations": loads_list(r.get("relations_json")),
        "evidence": evidence if include_evidence else [],
        "note": r.get("note") or "",
        "reject_reason": r.get("reject_reason") or "",
        "occurrence_count": int(r.get("occurrence_count") or 1),
        "page_count": int(r.get("page_count") or 0),
        "status": r.get("status") or "pending",
        "accepted_term_set": r.get("accepted_tsid"),
        "accepted_entry": r.get("accepted_teid"),
        "origin": r.get("origin") or "llm",
        "run_ids": loads_list(r.get("run_ids_json")),
        "first_seen_at": iso_from_ms(r.get("first_seen_at")),
        "last_seen_at": iso_from_ms(r.get("last_seen_at")),
        "create_time": iso_from_ms(r.get("created_at")),
        "edit_time": iso_from_ms(r.get("updated_at")),
    }


def proposal_brief(row: Any) -> dict[str, Any]:
    r = row_dict(row)
    assert r is not None
    return {
        "id": r["tpid"],
        "source": r["source"],
        "target": r.get("target") or "",
        "status": r.get("status") or "pending",
        "category": r.get("category") or "concept",
        "occurrence_count": int(r.get("occurrence_count") or 1),
        "confidence": r.get("confidence"),
    }
