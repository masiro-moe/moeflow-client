"""术语库 → 既有译文的纠正 / 替换（task-48 §4）。

方案（评估见 `_ebook_import_shots/REPORT-term-llm-integration.md`）：
* **plan（只读）**：扫描项目目标语言既有译文（按页内框顺序），对每个已审核术语（source + aliases）：
  - 原文命中且译文已包含 target → 计 `terms_used`，不产生条目；
  - 原文命中但译文未包含 target：
      * 译文含「已知旧译」（来自候选 variants / accepted 候选 variants / 条目 variants 等）→ `kind="replace"`，
        给出确定性替换建议 `suggested`（`replacements[{from,to,count}]`）；
      * 否则 → `kind="flag"`（需用户判断或后续 LLM 重译；P0 不调用 LLM）。
* **apply**：只应用 `kind="replace"` 的替换（默认 `only_safe=true` 仅 `safe=true`；`only_safe=false` 才允许
  短变体等不安全替换）。默认跳过 `proofread_content` 非空的行（`force=true` / `include_proofread=true` 才写
  `proofread_content`）；写 `content` 时不改 `proofread_content`。单事务 + dirty/touch + 人工同步钩子。
* 幂等：第二次 apply 时已有 target → 不再产生条目，`applied=0`。
* 不调用 LLM。
"""

from __future__ import annotations

import re
from typing import Any

from ..db import now_ms
from ..models import FILE_TYPE_IMAGE
from .term_flow import (
    CATEGORY_PRIORITY,
    TermServiceAdapter,
    compact_match,
    entry_from_record,
    normalize_match,
)

#: 单个变体替换安全性的最小长度（NFKC 去空白后 ≥2 个字符）；更短的只给 replace(unsafe) 不默认应用
MIN_SAFE_VARIANT_LEN = 2
#: apply 响应 notes
_APPLY_NOTES = [
    "apply 只应用 kind=replace 的确定性替换（默认 only_safe=true → 仅 safe=true）；flag 不会被修改。",
    "proofread_content 非空的行默认跳过（保护校对内容）；force=true 或 include_proofread=true 才允许写入 proofread_content。",
    "写 content 时不修改 proofread_content；写库走单事务 + dirty/touch + manual_sync_hooks.translation_touched（与手动改译文同路径，已绑定线上项目会入队同步）。",
    "不调用 LLM；需要按术语重译 flagged 框请用户确认后另行处理（P1 可选）。",
]
_PLAN_NOTES = [
    "plan 只读：不写库、不调用 LLM。",
    "replace＝译文含已知旧译/候选 variants，可用确定性替换；flag＝无已知旧译，需用户判断或后续 LLM 重译。",
    "默认 apply 仅应用 kind=replace 且 safe=true；proofread_content 非空的行默认跳过（force/include_proofread 才写）。",
]


def _translation_touched(
    db: Any,
    tlid: str,
    *,
    request: Any = None,
    kind: str = "translation",
) -> Any:
    """手动改译文同款同步钩子（已绑定线上项目入队；失败不影响本地写入）。"""
    try:
        from ..api import manual_sync_hooks  # 延迟导入，避免与 api.automation 循环

        return manual_sync_hooks.translation_touched(db, tlid, request=request, kind=kind)
    except Exception:  # noqa: BLE001
        return None


def _project_files(db: Any, pid: str, file_ids: list[str] | None) -> list[dict[str, str]]:
    if file_ids is not None:
        wanted = list(dict.fromkeys(str(fid) for fid in file_ids if str(fid or "").strip()))
        if not wanted:
            return []
        placeholders = ", ".join("?" for _ in wanted)
        rows = db.query_all(
            f"SELECT fid, name FROM file WHERE pid = ? AND type = ? AND fid IN ({placeholders}) "  # noqa: S608 - 占位符
            "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
            (pid, FILE_TYPE_IMAGE, *wanted),
        )
    else:
        rows = db.query_all(
            "SELECT fid, name FROM file WHERE pid = ? AND type = ? "
            "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
            (pid, FILE_TYPE_IMAGE),
        )
    return [{"fid": str(row["fid"]), "name": str(row["name"] or "")} for row in rows]


def _load_rows(
    db: Any,
    files: list[dict[str, str]],
    target_language: str,
    slids: list[str] | None,
) -> list[dict[str, Any]]:
    """按项目页序 + 框 rank 加载有译文的行；`i` = 该页框下标（0 起，按 rank）。"""
    if not files:
        return []
    order = {item["fid"]: index for index, item in enumerate(files)}
    placeholders = ", ".join("?" for _ in files)
    rows = db.query_all(
        f"SELECT s.slid, s.rank, s.fid, s.content AS source_text, t.tlid, t.content AS t_content, "  # noqa: S608 - 占位符
        "t.proofread_content AS t_proofread "
        "FROM source s LEFT JOIN translation t ON t.slid = s.slid AND t.target_language = ? "
        f"WHERE s.fid IN ({placeholders}) ORDER BY s.rank",
        (target_language, *[item["fid"] for item in files]),
    )
    allow = {str(slid) for slid in slids} if slids is not None else None
    ordered = sorted(rows, key=lambda row: (order.get(str(row["fid"]), 0), int(row["rank"] or 0)))
    per_file_index: dict[str, int] = {}
    out: list[dict[str, Any]] = []
    for row in ordered:
        fid = str(row["fid"])
        index = per_file_index.get(fid, 0)
        per_file_index[fid] = index + 1
        slid = str(row["slid"])
        if allow is not None and slid not in allow:
            continue
        if row["tlid"] is None:
            continue
        content = str(row["t_content"] or "")
        proofread = str(row["t_proofread"] or "")
        if proofread.strip():
            field = "proofread"
            current = proofread
        elif content.strip():
            field = "content"
            current = content
        else:
            continue
        out.append(
            {
                "slid": slid,
                "tlid": str(row["tlid"]),
                "fid": fid,
                "page": order.get(fid, 0) + 1,
                "file_name": files[order.get(fid, 0)]["name"] if fid in order else "",
                "i": index,
                "source_text": str(row["source_text"] or ""),
                "field": field,
                "current": current,
                "content": content,
                "proofread": proofread,
            }
        )
    return out


def _approved_entries(
    db: Any,
    pid: str,
    target_language: str,
    adapter: TermServiceAdapter,
    warnings: list[str],
) -> tuple[list[dict[str, Any]], str | None]:
    if not adapter.available:
        warnings.append("术语库服务不可用：无法读取生效术语，纠错计划为空")
        return [], None
    try:
        raw = adapter.resolve(db, pid, target_language)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"读取生效术语失败（{type(exc).__name__}）：{str(exc)[:160]}")
        return [], None
    entries: list[dict[str, Any]] = []
    for rec in raw.get("entries") or []:
        entry = entry_from_record(rec, kind="approved")
        if entry is not None:
            entries.append(entry)
    entries.sort(
        key=lambda entry: (
            0 if entry.get("locked") else 1,
            CATEGORY_PRIORITY.get(entry.get("category") or "concept", 99),
            normalize_match(entry.get("source")),
        )
    )
    return entries, raw.get("revision") if isinstance(raw, dict) else None


def _variant_targets(proposal: Any) -> list[str]:
    """候选 → 可能的旧译名（proposal.target + variants[].target + accepted_entry.target）。"""
    targets: list[str] = []
    if not isinstance(proposal, dict):
        return targets
    if str(proposal.get("target") or "").strip():
        targets.append(str(proposal.get("target")))
    for variant in proposal.get("variants") or []:
        if isinstance(variant, dict) and str(variant.get("target") or "").strip():
            targets.append(str(variant.get("target")))
    accepted = proposal.get("accepted_entry")
    if isinstance(accepted, dict) and str(accepted.get("target") or "").strip():
        targets.append(str(accepted.get("target")))
    return targets


def _known_variants(
    entries: list[dict[str, Any]], proposals: list[dict[str, Any]]
) -> dict[int, list[str]]:
    """为每个已审核条目收集「已知旧译」：候选 variants（含 accepted）+ 条目 variants；排除当前 target。"""
    key_to_ids: dict[str, set[int]] = {}
    for entry in entries:
        for key in entry.get("_identity") or set():
            key_to_ids.setdefault(key, set()).add(id(entry))
    collected: dict[int, set[str]] = {id(entry): set() for entry in entries}
    for proposal in proposals:
        if not isinstance(proposal, dict):
            continue
        keys: set[str] = set()
        for value in [proposal.get("source"), *(proposal.get("aliases") or [])]:
            key = normalize_match(value)
            if key:
                keys.add(key)
        targets = _variant_targets(proposal)
        if not keys or not targets:
            continue
        for key in keys:
            for entry_id in key_to_ids.get(key, set()):
                collected[entry_id].update(targets)
    for entry in entries:
        for variant in entry.get("variants") or []:
            if isinstance(variant, dict) and str(variant.get("target") or "").strip():
                collected[id(entry)].add(str(variant.get("target")))
    out: dict[int, list[str]] = {}
    for entry in entries:
        target_norm = normalize_match(entry.get("target"))
        values = {
            value.strip()
            for value in collected.get(id(entry), set())
            if value.strip() and normalize_match(value) != target_norm
        }
        out[id(entry)] = sorted(values, key=lambda value: (-len(value), value))
    return out


def _replace_all(text: str, old: str, new: str) -> tuple[str, int]:
    """确定性替换一个旧译名；拉丁串大小写不敏感兜底；返回 `(new_text, count)`。"""
    if not old or old == new:
        return text, 0
    if old in text:
        return text.replace(old, new), text.count(old)
    if old.isascii():
        pattern = re.compile(re.escape(old), re.IGNORECASE)
        count = len(pattern.findall(text))
        if count:
            return pattern.sub(lambda _match: new, text), count
    return text, 0


def _apply_group(base: str, replacements: list[dict[str, Any]]) -> str:
    """把一组 replace 建议**单遍**应用到 base（长变体优先；替换文本不会被再次扫描，避免级联误替换）。"""
    text = str(base or "")
    items: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for rep in sorted(
        replacements,
        key=lambda rep: (-len(str(rep.get("from") or "")), str(rep.get("from") or "")),
    ):
        old = str(rep.get("from") or "")
        new = str(rep.get("to") or "")
        key = (old, new)
        if not old or old == new or key in seen:
            continue
        seen.add(key)
        items.append((old, new))
    if not items:
        return text
    # 单遍替换：长变体优先；拉丁串大小写不敏感
    alternatives = [f"(?i:{re.escape(old)})" if old.isascii() else re.escape(old) for old, _new in items]
    pattern = re.compile("|".join(alternatives))

    def _sub(match: re.Match[str]) -> str:
        matched = match.group(0)
        for old, new in items:
            if matched == old or (old.isascii() and matched.casefold() == old.casefold()):
                return new
        return matched

    return pattern.sub(_sub, text)


def plan_term_corrections(
    db: Any,
    *,
    project_id: str,
    target_language: str,
    file_ids: list[str] | None = None,
    slids: list[str] | None = None,
    only_safe: bool = True,
    force: bool = False,
    include_proofread: bool = False,
    adapter: TermServiceAdapter | None = None,
) -> dict[str, Any]:
    """只读纠错计划（不写库、不调用 LLM）。见模块 docstring。"""
    adapter = adapter if adapter is not None else TermServiceAdapter()
    allow_proofread = bool(force or include_proofread)
    warnings: list[str] = []
    files = _project_files(db, project_id, file_ids)
    rows = _load_rows(db, files, target_language, slids)
    entries, revision = _approved_entries(db, project_id, target_language, adapter, warnings)
    proposals: list[dict[str, Any]] = []
    if adapter.available and entries:
        proposals, variant_warning = adapter.known_proposals(db, project_id, target_language)
        if variant_warning:
            warnings.append(variant_warning)
    variant_map = _known_variants(entries, proposals)
    counts: dict[str, int] = {
        "translations_scanned": len(rows),
        "terms_checked": len(entries),
        "source_matched": 0,
        "terms_used": 0,
        "replace": 0,
        "flag": 0,
        "safe_replace": 0,
        "unsafe_replace": 0,
        "proofread_protected": 0,
        "items": 0,
    }
    items: list[dict[str, Any]] = []
    for row in rows:
        source_c = compact_match(row["source_text"])
        if not source_c:
            continue
        current = row["current"]
        current_c = compact_match(current)
        for entry in entries:
            keys = entry.get("_compact") or set()
            if not keys or not any(key and key in source_c for key in keys):
                continue
            target = str(entry.get("target") or "")
            target_c = compact_match(target)
            if target_c and target_c in current_c:
                counts["terms_used"] += 1
                continue
            counts["source_matched"] += 1
            variants = variant_map.get(id(entry), [])
            replacements: list[dict[str, Any]] = []
            for variant in variants:
                if compact_match(variant) == target_c:
                    continue
                _new_text, replaced = _replace_all(current, variant, target)
                if replaced <= 0:
                    continue
                replacements.append({"from": variant, "to": target, "count": replaced})
            text = _apply_group(current, replacements) if replacements else current
            if replacements and text != current and target_c and target_c in compact_match(text):
                safe = all(len(compact_match(rep["from"])) >= MIN_SAFE_VARIANT_LEN for rep in replacements)
                kind = "replace"
                suggested: str | None = text
                reason = "known_variant_replaced" if safe else "variant_too_short"
                counts["replace"] += 1
                counts["safe_replace" if safe else "unsafe_replace"] += 1
            else:
                kind = "flag"
                suggested = None
                safe = False
                reason = "no_known_old_translation"
                replacements = []
                counts["flag"] += 1
            if kind == "replace":
                if row["field"] == "proofread" and not allow_proofread:
                    apply_blocked: str | None = "proofread_protected"
                    counts["proofread_protected"] += 1
                elif not safe and only_safe:
                    apply_blocked = "unsafe_variant"
                else:
                    apply_blocked = None
            else:
                apply_blocked = "flag_requires_judgement"
            items.append(
                {
                    "slid": row["slid"],
                    "tlid": row["tlid"],
                    "fid": row["fid"],
                    "file_name": row["file_name"],
                    "page": row["page"],
                    "i": row["i"],
                    "field": row["field"],
                    "source_text": row["source_text"],
                    "current": current,
                    "suggested": suggested,
                    "kind": kind,
                    "safe": bool(safe),
                    "reason": reason,
                    "apply_blocked": apply_blocked,
                    "replacements": replacements,
                    "term": {
                        "source": entry.get("source"),
                        "target": target,
                        "aliases": list(entry.get("aliases") or []),
                        "category": entry.get("category"),
                        "relations": list(entry.get("relations") or []),
                        "locked": bool(entry.get("locked")),
                        "origin": entry.get("origin"),
                    },
                }
            )
    counts["items"] = len(items)
    return {
        "project_id": project_id,
        "target_language": target_language,
        "revision": revision,
        "available": bool(adapter.available),
        "items": items,
        "counts": counts,
        "warnings": list(dict.fromkeys(warnings)),
        "notes": list(_PLAN_NOTES),
    }


def apply_term_corrections(
    db: Any,
    *,
    project_id: str,
    target_language: str,
    file_ids: list[str] | None = None,
    slids: list[str] | None = None,
    only_safe: bool = True,
    force: bool = False,
    include_proofread: bool = False,
    dry_run: bool = False,
    request: Any = None,
    adapter: TermServiceAdapter | None = None,
) -> dict[str, Any]:
    """应用安全替换：仅 `kind=="replace"`；默认 `only_safe=true` + 跳过 proofread 行。"""
    adapter = adapter if adapter is not None else TermServiceAdapter()
    allow_proofread = bool(force or include_proofread)
    plan = plan_term_corrections(
        db,
        project_id=project_id,
        target_language=target_language,
        file_ids=file_ids,
        slids=slids,
        only_safe=only_safe,
        force=force,
        include_proofread=include_proofread,
        adapter=adapter,
    )
    plan_items: list[dict[str, Any]] = plan["items"]
    plan_counts = plan["counts"]
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for item in plan_items:
        if item["kind"] != "replace" or not item.get("suggested"):
            continue
        if not item.get("safe") and only_safe:
            continue
        if item["field"] == "proofread" and not allow_proofread:
            continue
        key = (item["slid"], item["tlid"], item["field"])
        groups.setdefault(key, []).append(item)

    would_apply: list[dict[str, Any]] = []
    for key, group in groups.items():
        first = group[0]
        new_text = _apply_group(first["current"], [rep for item in group for rep in item["replacements"]])
        if new_text == first["current"]:
            continue
        would_apply.append(
            {
                "slid": first["slid"],
                "tlid": first["tlid"],
                "fid": first["fid"],
                "file_name": first["file_name"],
                "page": first["page"],
                "i": first["i"],
                "field": first["field"],
                "before": first["current"],
                "after": new_text,
                "terms": [dict(item["term"]) for item in group],
                "replacements": [rep for item in group for rep in item["replacements"]],
            }
        )

    written: list[dict[str, Any]] = []
    skipped_stale = 0
    if not dry_run and would_apply:
        ts = now_ms()
        with db.transaction() as conn:
            for row in would_apply:
                db_row = conn.execute(
                    "SELECT content, proofread_content, slid FROM translation WHERE tlid = ? AND target_language = ?",
                    (row["tlid"], target_language),
                ).fetchone()
                if db_row is None:
                    skipped_stale += 1
                    continue
                field = row["field"]
                base = str(db_row["content"] if field == "content" else db_row["proofread_content"] or "")
                if base != row["before"]:
                    skipped_stale += 1
                    continue
                new_text = _apply_group(base, row["replacements"])
                if new_text == base:
                    skipped_stale += 1
                    continue
                if field == "content":
                    conn.execute(
                        "UPDATE translation SET content = ?, updated_at = ?, dirty = 1 WHERE tlid = ?",
                        (new_text, ts, row["tlid"]),
                    )
                else:
                    conn.execute(
                        "UPDATE translation SET proofread_content = ?, updated_at = ?, dirty = 1 WHERE tlid = ?",
                        (new_text, ts, row["tlid"]),
                    )
                conn.execute("UPDATE file SET updated_at = ?, dirty = 1 WHERE fid = ?", (ts, row["fid"]))
                conn.execute("UPDATE project SET updated_at = ?, dirty = 1 WHERE pid = ?", (ts, project_id))
                written.append({**row, "after": new_text})
        # 提交成功后的同步钩子（与手动改译文一致；失败不影响本地）
        for row in written:
            _translation_touched(
                db,
                row["tlid"],
                request=request,
                kind="translation" if row["field"] == "content" else "proofread",
            )

    applied = 0 if dry_run else len(written)
    applied_item_count = sum(
        len(groups[(row["slid"], row["tlid"], row["field"])]) for row in written
    )
    skipped = max(0, len(plan_items) - applied_item_count)
    output_items = written if not dry_run else would_apply
    counts = {
        **plan_counts,
        "applied": applied,
        "would_apply": len(would_apply),
        "skipped": skipped,
    }
    return {
        "project_id": project_id,
        "target_language": target_language,
        "revision": plan.get("revision"),
        "available": plan.get("available"),
        "dry_run": bool(dry_run),
        "applied": applied,
        "updated": applied,
        "would_apply": len(would_apply),
        "skipped": skipped,
        "skipped_proofread": int(plan_counts.get("proofread_protected", 0) or 0),
        "skipped_unsafe": sum(
            1 for item in plan_items if item.get("apply_blocked") == "unsafe_variant"
        ),
        "skipped_flag": int(plan_counts.get("flag", 0) or 0),
        "skipped_stale": skipped_stale,
        "items": output_items,
        "counts": counts,
        "warnings": list(plan.get("warnings") or []),
        "notes": list(_APPLY_NOTES),
    }


__all__ = ["apply_term_corrections", "plan_term_corrections"]
