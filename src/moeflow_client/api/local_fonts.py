"""客户端本地字库管理（task-164）：`/local/v1` 团队字体库 + 字体替换方案 + 字体目录设置。

对齐 `frontend-v2/src/apis/font.ts` 现有调用（axios 在客户端模式拼 `/local` → `/local/v1/teams/local-team/...`），
返回形状照 web `/v1`（snake_case，前端 `toLowerCamelCase` 后直接消费）；契约见
`C:\\msr\\moeflow-refactor\\15-client\\客户端字库管理-契约.md`。

* 本地固定 team = `local-team`、project set = `local-project-set`（`views.LOCAL_TEAM_ID` / `LOCAL_PROJECT_SET_ID`）。
* 项目集作用域 = **回落本地 team 数据**（同一份字体/方案；项目集字体支持勾选覆盖，默认全选）。
* 统一策略求值（`font_strategy_local.evaluate_strategy`）：**`strategy.out_fonts` 不参与自动替换**。
 * 字体目录设置（task-192：3 个地址框）：`GET/PUT /local/v1/client/font-directory` —— **全部地址**（默认 = 系统字体目录 `%WINDIR%\\Fonts` **+ 当前用户字体目录** `%LOCALAPPDATA%\\Microsoft\\Windows\\Fonts`，B-64 修复；用户目录存在才参与）+ **原文字体文件夹** + **替换字体文件夹**（后两者留空 = 跟随全部地址）；存 `workspace_meta.font_directory_v2`（兼容旧 `font_directory`）。扫描/服务按 `kind=1|2` 分别取原/替换目录，缺省合并两边。
* 不接收字体文件/二进制；字体解析在前端完成后只提交名字/分类等元数据。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from fastapi.responses import FileResponse

from ..db import Database, now_ms
from ..errors import ApiError
from ..font_strategy_local import (
    DEFAULT_WEIGHT_KEY,
    STRATEGY_BUCKETS,
    WEIGHT_ORDER,
    StrategyError,
    build_strategy_summary,
    empty_strategy,
    evaluate_strategy,
    expand_weight_aggregate,
    extract_ps_names,
    family_key_from_records,
    make_ps_keys,
    norm_family,
    normalize_strategy_doc,
    normalize_strategy_for_read,
    normalize_weights,
    strategy_counts,
    weight_index,
    weight_letter,
)
from ..ids import PREFIX_FONT_IDENTITY, PREFIX_FONT_SCHEME, new_id, new_ulid
from . import v1views as views
from .deps import get_db

router = APIRouter(tags=["local-fonts"])

LOCAL_TEAM_ID = views.LOCAL_TEAM_ID          # "local-team"
LOCAL_PROJECT_SET_ID = views.LOCAL_PROJECT_SET_ID  # "local-project-set"
LOCAL_USER_ID = "local-user"

KIND_ORIGINAL = 1
KIND_REPLACEMENT = 2
KIND_LABELS = {1: "original", 2: "replacement"}
KIND_LABELS_ZH = {1: "原文字体", 2: "备选替换字体"}
TARGET_LANGUAGE_LABELS = {
    "zh-CN": "简中",
    "zh-TW": "繁中",
    "zh": "简繁",
    # task-262：替换字体目录可按语言预设（英文 / 韩语 / 日语）分开
    "en": "英文",
    "ko": "韩语",
    "ja": "日语",
}
_TARGET_LANGUAGE_ALIASES = {
    "zh-cn": "zh-CN", "zh_cn": "zh-CN", "cn": "zh-CN", "zh-hans": "zh-CN", "简中": "zh-CN", "简体": "zh-CN",
    "zh-tw": "zh-TW", "zh_tw": "zh-TW", "tw": "zh-TW", "zh-hant": "zh-TW", "繁中": "zh-TW", "繁体": "zh-TW",
    "zh": "zh", "both": "zh", "简繁": "zh", "通用": "zh",
    "en": "en", "en-us": "en", "en_us": "en", "english": "en", "英文": "en", "英语": "en",
    "ko": "ko", "ko-kr": "ko", "ko_kr": "ko", "korean": "ko", "한국어": "ko", "韩语": "ko", "韩文": "ko",
    "ja": "ja", "ja-jp": "ja", "ja_jp": "ja", "japanese": "ja", "日本語": "ja", "日语": "ja", "日文": "ja",
}
_MATCH_KIND_LABELS = {1: "dsig", 2: "taxonomy_weight", 3: "kana_class", 4: "family"}
_DEFAULT_STRATEGIES = {"map_by_weight", "flatten", "kana_only"}
_FONT_SELECTION_META_KEY = "font_selection"
#: 旧 key（task-164：单目录，旧值视为「全部地址」）；读时回退，写入新 key 后清掉
_FONT_DIRECTORY_META_KEY = "font_directory"
#: task-192：3 个地址框 —— JSON `{all, original, replacement}`（只存非空自定义绝对路径）
_FONT_DIRECTORIES_META_KEY = "font_directory_v2"
_FONT_DIRECTORY_SCOPES = ("all", "original", "replacement")
_FONT_DIR_MESSAGE = ""


# ===========================================================================
# 通用小工具
# ===========================================================================
def _pick(obj: dict, *names: str, default: Any = None) -> Any:
    for name in names:
        if name in obj and obj[name] is not None:
            return obj[name]
    return default


def _bool_value(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _json_list(value: str | None) -> list:
    if not value:
        return []
    try:
        data = json.loads(value)
    except Exception:  # noqa: BLE001
        return []
    return data if isinstance(data, list) else []


def _json_dict(value: str | None) -> dict:
    if not value:
        return {}
    try:
        data = json.loads(value)
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _int_field(
    value: Any,
    name: str,
    allowed: range | set[int] | tuple[int, ...],
    default: int,
    *,
    error_code: str = "FONT_INVALID",
) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ApiError(422, error_code, f"{name} 必须是整数", field=name)
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ApiError(422, error_code, f"{name} 必须是整数：{value!r}", field=name) from None
    if number not in allowed:
        raise ApiError(422, error_code, f"{name} 超出允许范围：{value!r}", field=name)
    return number


def _require_team(team_id: str) -> None:
    if team_id != LOCAL_TEAM_ID:
        raise ApiError(404, "TEAM_NOT_FOUND", f"本地工作区只有 local-team：{team_id}", team_id=team_id)


def _require_project_set(project_set_id: str) -> None:
    if project_set_id != LOCAL_PROJECT_SET_ID:
        raise ApiError(
            404,
            "PROJECT_SET_NOT_FOUND",
            f"本地只有一个项目集 local-project-set：{project_set_id}",
            project_set_id=project_set_id,
        )


def _pagination(page: int, limit: int) -> tuple[int, int]:
    page = max(1, int(page or 1))
    limit = max(1, min(200, int(limit or 20)))
    return (page - 1) * limit, limit


# ===========================================================================
# 字体条目：校验 / 归一化 / DB 行 ↔ API
# ===========================================================================
def _parse_kind(value: Any, *, default: int | None = None) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        if default is not None:
            return default
        raise ApiError(422, "FONT_INVALID", "kind 不能为空（1 原文字体 / 2 备选替换字体）", field="kind")
    if isinstance(value, bool):
        raise ApiError(422, "FONT_INVALID", f"kind 不合法：{value!r}（1 原文字体 / 2 备选替换字体）", field="kind")
    text = str(value).strip()
    if text in ("1", "2"):
        return int(text)
    if text.lower() in ("original", "replacement"):
        return KIND_ORIGINAL if text.lower() == "original" else KIND_REPLACEMENT
    raise ApiError(422, "FONT_INVALID", f"kind 不合法：{value!r}（1 原文字体 / 2 备选替换字体）", field="kind")


def _parse_target_language(value: Any, *, required: bool = False) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        if required:
            raise ApiError(
                422,
                "FONT_INVALID",
                "备选替换字体必须选择目标语言（简中 / 繁中 / 简繁 / 英文 / 韩语 / 日语）",
                field="target_language",
            )
        return ""
    code = _TARGET_LANGUAGE_ALIASES.get(text) or _TARGET_LANGUAGE_ALIASES.get(text.lower())
    if code is None:
        raise ApiError(
            422,
            "FONT_INVALID",
            f"target_language 不合法：{value!r}（zh-CN 简中 / zh-TW 繁中 / zh 简繁 / en 英文 / ko 韩语 / ja 日语）",
            field="target_language",
        )
    return code


def _clip_text(value: Any, length: int) -> str:
    if value is None:
        return ""
    return str(value).strip()[:length]


def _dedupe_clip(values: Any, *, max_items: int, length: int = 255) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    out: list[str] = []
    for raw in values:
        text = _clip_text(raw, length)
        if text and text not in out:
            out.append(text)
        if len(out) >= max_items:
            break
    return out


def _build_identity_fields(
    payload: dict,
    defaults: dict | None = None,
    *,
    analysis: dict[str, Any] | None = None,
) -> dict:
    """`POST /teams/{tid}/fonts` 一条 → 入库字段（照 web `font_library.build_identity_fields` 简化）。

    task-283：``taxonomy`` / ``script_scope`` 调用方都没给时，按 ``analysis``（cmap 字形覆盖）自动判定；
    给了任一字段就完全尊重调用方（含显式 0）。``analysis`` 为 None → 保持旧行为（默认 0）。
    """
    defaults = defaults or {}
    payload = payload if isinstance(payload, dict) else {}
    kind_raw = _pick(payload, "kind")
    if kind_raw is None:
        kind_raw = defaults.get("kind")
    kind = _parse_kind(kind_raw, default=KIND_ORIGINAL)
    tl_raw = _pick(payload, "target_language", "targetLanguage")
    if tl_raw is None:
        tl_raw = defaults.get("target_language")
    target_language = _parse_target_language(tl_raw, required=(kind == KIND_REPLACEMENT))
    if kind == KIND_ORIGINAL:
        target_language = ""
    family = _clip_text(_pick(payload, "family"), 255)
    if not family:
        raise ApiError(422, "FONT_INVALID", "family 不能为空", field="family")

    name_records = _pick(payload, "name_records", "nameRecords") or []
    if not isinstance(name_records, list):
        raise ApiError(422, "FONT_INVALID", "name_records 必须是数组", field="name_records")
    family_key_value = family_key_from_records(name_records, family)
    if not family_key_value:
        raise ApiError(422, "FONT_INVALID", "无法从名字得到归一化字体键（请填写家族名）", field="family")
    ps_names = extract_ps_names(name_records, _pick(payload, "ps_names", "psNames") or [])
    ps_keys = make_ps_keys(name_records, ps_names)
    aliases = _dedupe_clip(_pick(payload, "aliases") or [], max_items=16, length=255)
    weights = normalize_weights(_pick(payload, "weights") or [])
    first_weight = weights[0] if weights else DEFAULT_WEIGHT_KEY
    last_weight = weights[-1] if weights else DEFAULT_WEIGHT_KEY

    auto_taxonomy, auto_scope = 0, 0
    if analysis is not None:
        from ..fonts import script_classify

        resolved = script_classify.resolve_import_classification(payload, analysis=analysis)
        if resolved.get("taxonomy") is not None:
            auto_taxonomy = int(resolved["taxonomy"])
        if resolved.get("script_scope") is not None:
            auto_scope = int(resolved["script_scope"])
    taxonomy = _int_field(_pick(payload, "taxonomy"), "taxonomy", range(0, 8), auto_taxonomy)
    kana_class = _int_field(_pick(payload, "kana_class", "kanaClass"), "kana_class", range(0, 8), 0)
    script_scope = _int_field(_pick(payload, "script_scope", "scriptScope"), "script_scope", range(0, 4), auto_scope)
    source = _int_field(_pick(payload, "source"), "source", range(1, 5), 2)
    status = _int_field(_pick(payload, "status"), "status", range(0, 3), 1)

    return {
        "kind": kind,
        "target_language": target_language,
        "dsig": _clip_text(_pick(payload, "dsig"), 80),
        "fsig": _clip_text(_pick(payload, "fsig"), 80),
        "ffp": _clip_text(_pick(payload, "ffp"), 80),
        "gguard": _clip_text(_pick(payload, "gguard"), 80),
        "family": family,
        "family_ja": _clip_text(_pick(payload, "family_ja", "familyJa"), 255),
        "family_zh": _clip_text(_pick(payload, "family_zh", "familyZh"), 255),
        "family_key": family_key_value,
        "aliases": aliases,
        "ps_names": ps_names,
        "ps_keys": ps_keys,
        "vendor_key": _clip_text(_pick(payload, "vendor_key", "vendorKey"), 32),
        "product": _clip_text(_pick(payload, "product"), 64),
        "taxonomy": taxonomy,
        "kana_class": kana_class,
        "script_scope": script_scope,
        "weights": weights,
        "weight_key": first_weight,
        "weight_min": (weight_index(first_weight) + 1) if weights else 0,
        "weight_max": (weight_index(last_weight) + 1) if weights else 0,
        "italic": _bool_value(_pick(payload, "italic")),
        "style": _clip_text(_pick(payload, "style"), 64),
        "versions": _dedupe_clip(_pick(payload, "versions") or [], max_items=4, length=64),
        "license_note": _clip_text(_pick(payload, "license_note", "licenseNote"), 255),
        "source": source,
        "source_note": _clip_text(_pick(payload, "source_note", "sourceNote"), 255),
        "status": status,
    }


def _font_api(row: sqlite3.Row | dict) -> dict[str, Any]:
    row = dict(row)
    kind = int(row["kind"] or KIND_ORIGINAL)
    return {
        "id": row["fiid"],
        "scope": "team",
        "team": row["team_id"],
        "project_set": None,
        "kind": kind,
        "kind_name": KIND_LABELS.get(kind, "unknown"),
        "target_language": row["target_language"] or "",
        "target_language_label": TARGET_LANGUAGE_LABELS.get(row["target_language"] or "", ""),
        "dsig": row["dsig"] or "",
        "fsig": row["fsig"] or "",
        "ffp": row["ffp"] or "",
        "gguard": row["gguard"] or "",
        "family": row["family"] or "",
        "family_ja": row["family_ja"] or "",
        "family_zh": row["family_zh"] or "",
        "family_key": row["family_key"] or "",
        "aliases": _json_list(row["aliases_json"]),
        "ps_names": _json_list(row["ps_names_json"]),
        "ps_keys": _json_list(row["ps_keys_json"]),
        "vendor_key": row["vendor_key"] or "",
        "product": row["product"] or "",
        "taxonomy": int(row["taxonomy"] or 0),
        "kana_class": int(row["kana_class"] or 0),
        "script_scope": int(row["script_scope"] or 0),
        "weights": _json_list(row["weights_json"]),
        "weight_key": row["weight_key"] or DEFAULT_WEIGHT_KEY,
        "weight_min": int(row["weight_min"] or 0),
        "weight_max": int(row["weight_max"] or 0),
        "italic": bool(row["italic"]),
        "style": row["style"] or "",
        "versions": _json_list(row["versions_json"]),
        "license_note": row["license_note"] or "",
        "source": int(row["source"] or 2),
        "source_note": row["source_note"] or "",
        "status": int(row["status"] if row["status"] is not None else 1),
        "create_time": views.iso_time(row["created_at"]),
        "edit_time": views.iso_time(row["updated_at"]),
    }


def _font_by_id(db: Database, fiid: str) -> sqlite3.Row:
    row = db.query_one("SELECT * FROM font_identity WHERE fiid = ? AND team_id = ?", (fiid, LOCAL_TEAM_ID))
    if row is None:
        raise ApiError(404, "FONT_NOT_FOUND", f"字体条目不存在：{fiid}", id=fiid)
    return row


def _all_font_rows(db: Database) -> list[sqlite3.Row]:
    return db.query_all(
        "SELECT * FROM font_identity WHERE team_id = ? ORDER BY created_at DESC, fiid DESC",
        (LOCAL_TEAM_ID,),
    )


def _fonts_by_id(db: Database) -> dict[str, dict]:
    return {row["fiid"]: _font_api(row) for row in _all_font_rows(db)}


def _font_values(fields: dict) -> tuple:
    return (
        fields["kind"],
        fields["target_language"],
        fields["dsig"],
        fields["fsig"],
        fields["ffp"],
        fields["gguard"],
        fields["family"],
        fields["family_ja"],
        fields["family_zh"],
        fields["family_key"],
        json.dumps(fields["aliases"], ensure_ascii=False),
        json.dumps(fields["ps_names"], ensure_ascii=False),
        json.dumps(fields["ps_keys"], ensure_ascii=False),
        fields["vendor_key"],
        fields["product"],
        fields["taxonomy"],
        fields["kana_class"],
        fields["script_scope"],
        json.dumps(fields["weights"], ensure_ascii=False),
        fields["weight_key"],
        fields["weight_min"],
        fields["weight_max"],
        1 if fields["italic"] else 0,
        fields["style"],
        json.dumps(fields["versions"], ensure_ascii=False),
        fields["license_note"],
        fields["source"],
        fields["source_note"],
        fields["status"],
    )


_IDENTITY_INSERT_COLUMNS = (
    "kind, target_language, dsig, fsig, ffp, gguard, family, family_ja, family_zh, family_key, "
    "aliases_json, ps_names_json, ps_keys_json, vendor_key, product, taxonomy, kana_class, script_scope, "
    "weights_json, weight_key, weight_min, weight_max, italic, style, versions_json, license_note, "
    "source, source_note, status"
)
_IDENTITY_UPSERT_FIELDS = (
    "kind", "target_language", "family", "family_ja", "family_zh", "aliases_json", "ps_names_json",
    "ps_keys_json", "vendor_key", "product", "taxonomy", "kana_class", "script_scope", "weights_json",
    "weight_key", "weight_min", "weight_max", "italic", "style", "versions_json", "license_note",
    "source_note", "status",
)


def _upsert_font(db: Database, fields: dict) -> tuple[dict, bool]:
    """按唯一键 `(team, kind, family_key, weight_key, italic)` 幂等 upsert；返回 (font_api, created)。"""
    ts = now_ms()
    where = "team_id = ? AND kind = ? AND family_key = ? AND weight_key = ? AND italic = ?"
    where_vals = (
        LOCAL_TEAM_ID,
        fields["kind"],
        fields["family_key"],
        fields["weight_key"],
        1 if fields["italic"] else 0,
    )
    existing = db.query_one(f"SELECT * FROM font_identity WHERE {where}", where_vals)
    if existing is None:
        fiid = new_id(PREFIX_FONT_IDENTITY)
        values = (fiid, LOCAL_TEAM_ID) + _font_values(fields) + (ts, ts)
        sql = (
            f"INSERT INTO font_identity(fiid, team_id, {_IDENTITY_INSERT_COLUMNS}, created_at, updated_at) "
            f"VALUES ({', '.join(['?'] * (2 + 29 + 2))})"
        )
        try:
            with db.transaction() as conn:
                conn.execute(sql, values)
        except sqlite3.IntegrityError:
            existing = db.query_one(f"SELECT * FROM font_identity WHERE {where}", where_vals)
            if existing is None:
                raise
        else:
            return _font_api(db.query_one("SELECT * FROM font_identity WHERE fiid = ?", (fiid,))), True

    updates = []
    update_vals: list[Any] = []
    for name in _IDENTITY_UPSERT_FIELDS:
        db_field = name
        if name in ("aliases_json", "ps_names_json", "ps_keys_json", "weights_json", "versions_json"):
            continue
        updates.append(f"{db_field} = ?")
        update_vals.append(fields[name])
    updates.extend(
        [
            "aliases_json = ?",
            "ps_names_json = ?",
            "ps_keys_json = ?",
            "weights_json = ?",
        ]
    )
    update_vals.extend(
        [
            json.dumps(fields["aliases"], ensure_ascii=False),
            json.dumps(fields["ps_names"], ensure_ascii=False),
            json.dumps(fields["ps_keys"], ensure_ascii=False),
            json.dumps(fields["weights"], ensure_ascii=False),
        ]
    )
    for note_field in ("dsig", "fsig", "ffp", "gguard"):
        if fields.get(note_field):
            updates.append(f"{note_field} = ?")
            update_vals.append(fields[note_field])
    updates.append("updated_at = ?")
    update_vals.append(ts)
    with db.transaction() as conn:
        conn.execute(
            f"UPDATE font_identity SET {', '.join(updates)} WHERE fiid = ?",
            (*update_vals, existing["fiid"]),
        )
    return _font_api(db.query_one("SELECT * FROM font_identity WHERE fiid = ?", (existing["fiid"],))), False


def _record_error(error: Exception) -> str:
    if isinstance(error, ApiError):
        return str(error.message)
    return str(error)


# ===========================================================================
# 字体列表（过滤 / 分组 / 分页 / 勾选装饰）
# ===========================================================================
def _filter_font_rows(
    rows: list[sqlite3.Row],
    *,
    q: str | None = None,
    dsig: str | None = None,
    taxonomy: int | None = None,
    kind: int | None = None,
    target_language: str | None = None,
    scope: str | None = None,
    include_retired: bool = False,
) -> list[sqlite3.Row]:
    if (scope or "").strip().lower() == "site":
        return []
    out: list[sqlite3.Row] = []
    word = (q or "").strip().lower()
    dsig_text = (dsig or "").strip()
    for row in rows:
        if not include_retired and int(row["status"] or 0) != 1:
            continue
        if kind is not None and int(row["kind"]) != kind:
            continue
        if target_language and (row["target_language"] or "") != target_language:
            continue
        if taxonomy is not None and int(row["taxonomy"] or 0) != taxonomy:
            continue
        if dsig_text and (row["dsig"] or "") != dsig_text:
            continue
        if word:
            haystack = [
                row["family"] or "", row["family_ja"] or "", row["family_zh"] or "",
                row["family_key"] or "", row["dsig"] or "",
                *_json_list(row["aliases_json"]), *_json_list(row["ps_names_json"]),
            ]
            if not any(word in str(v).lower() for v in haystack):
                continue
        out.append(row)
    return out


def _weight_rank(weight_key: str) -> int:
    try:
        return WEIGHT_ORDER.index(str(weight_key))
    except ValueError:
        return len(WEIGHT_ORDER)


def _group_font_rows(rows: list[sqlite3.Row]) -> list[dict]:
    """按 `(family_key, italic, kind)` 聚合（head = 最低字重记录），返回带 `_key` 内部字段的组。"""
    buckets: dict[tuple, list[sqlite3.Row]] = {}
    for row in rows:
        key = (row["family_key"] or "", bool(row["italic"]), int(row["kind"] or KIND_ORIGINAL))
        buckets.setdefault(key, []).append(row)
    keys = sorted(buckets, key=lambda k: (-max(int(r["created_at"]) for r in buckets[k]), k[0], k[2]))

    out: list[dict] = []
    for key in keys:
        ordered = sorted(buckets[key], key=lambda r: (_weight_rank(r["weight_key"] or ""), r["fiid"]))
        head = _font_api(ordered[0])
        weights: set[str] = set()
        for row in ordered:
            weights.update(normalize_weights(_json_list(row["weights_json"])))
            if row["weight_key"] in WEIGHT_ORDER:
                weights.add(row["weight_key"])
        records = [_font_api(row) for row in ordered]
        head.update(
            {
                "is_group": True,
                "family_key": head["family_key"],
                "italic": bool(head["italic"]),
                "kind": int(head["kind"]),
                "weights": [w for w in WEIGHT_ORDER if w in weights],
                "weight_keys": [row["weight_key"] for row in ordered],
                "font_count": len(ordered),
                "ids": [row["fiid"] for row in ordered],
                "records": records,
                "scope": "team",
                "deletable_count": len(ordered),
            }
        )
        out.append({"data": head, "key": key, "count": len(ordered)})
    return out


# ---------------------------------------------------------------------------
# task-259：假名 family → 配套汉字 family（font_kana_pair）
# ---------------------------------------------------------------------------
def _is_kana_family(item: dict) -> bool:
    """假名 family：taxonomy=5（假名专用）或 script_scope=1（kana_only）。"""
    return int(item.get("taxonomy") or 0) == 5 or int(item.get("script_scope") or 0) == 1


def _kana_pair_rows(db: Database) -> dict[str, sqlite3.Row]:
    rows = db.query_all("SELECT * FROM font_kana_pair WHERE team_id = ?", (LOCAL_TEAM_ID,))
    return {str(row["kana_family_key"] or ""): row for row in rows}


def _font_family_weights(db: Database) -> dict[str, list[str]]:
    """kind=1 活跃 family 的字重集合（family_key → [L..H]）—— 含整 family 各字重（不是单行 weights）。"""
    out: dict[str, set[str]] = {}
    rows = db.query_all(
        "SELECT family_key, weights_json, weight_key FROM font_identity "
        "WHERE team_id = ? AND kind = 1 AND status = 1",
        (LOCAL_TEAM_ID,),
    )
    for row in rows:
        key = str(row["family_key"] or "")
        if not key:
            continue
        bucket = out.setdefault(key, set())
        bucket.update(normalize_weights(_json_list(row["weights_json"])))
        if row["weight_key"] in WEIGHT_ORDER:
            bucket.add(str(row["weight_key"]))
    return {key: [w for w in WEIGHT_ORDER if w in bucket] for key, bucket in out.items()}


def _kana_pair_alignment(
    kana_weights: list[str],
    kanji_weights: list[str],
    weight_map: dict | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """同档自动对齐（默认）→ (aligned_weights, kana_only_weights, kanji_only_weights)。

    - 默认：假名 W ↔ 汉字 W（L/R/M/B/H 同档）；
    - `weight_map`（可选 `{"M":"B"}`）逐档覆盖；
    - 对齐不上的档 → 跳过并提示（**不报错**，同多字重聚合口径）。
    """
    mapping = {
        str(k): str(v)
        for k, v in (weight_map or {}).items()
        if str(k) in WEIGHT_ORDER and str(v) in WEIGHT_ORDER
    }
    aligned: list[str] = []
    targets_used: set[str] = set()
    for weight in WEIGHT_ORDER:
        if weight not in kana_weights:
            continue
        target = mapping.get(weight, weight)
        if target in kanji_weights:
            aligned.append(weight)
            targets_used.add(target)
    kana_only = [w for w in WEIGHT_ORDER if w in kana_weights and w not in aligned]
    kanji_only = [w for w in WEIGHT_ORDER if w in kanji_weights and w not in targets_used]
    return aligned, kana_only, kanji_only


def _font_family_meta(db: Database) -> dict[str, dict]:
    rows = db.query_all(
        "SELECT family_key, family, family_ja FROM font_identity "
        "WHERE team_id = ? AND kind = 1 AND status = 1",
        (LOCAL_TEAM_ID,),
    )
    out: dict[str, dict] = {}
    for row in rows:
        key = str(row["family_key"] or "")
        if key and key not in out:
            out[key] = {"family": row["family"] or "", "family_ja": row["family_ja"] or ""}
    return out


def _build_kana_pair_payload(
    kana_family_key: str,
    pair_row: sqlite3.Row | None,
    family_weights: dict[str, list[str]],
    family_meta: dict[str, dict],
) -> dict | None:
    """`font_kana_pair` 行 + family 字重 → API 的 `kana_pair` 对象（未配 → None）。"""
    if pair_row is None:
        return None
    kanji_key = str(pair_row["kanji_family_key"] or "")
    if not kanji_key:
        return None
    kana_weights = list(family_weights.get(kana_family_key, []))
    weight_map = _json_dict(pair_row["weight_map_json"] or "{}")
    kanji_weights = list(family_weights.get(kanji_key, []))
    meta = family_meta.get(kanji_key)
    if not kanji_weights or meta is None:
        return {
            "status": "missing",
            "kanji_family_key": kanji_key,
            "kanji_family": (meta or {}).get("family", "") or "",
            "kanji_family_ja": (meta or {}).get("family_ja", "") or "",
            "kana_weights": kana_weights,
            "kanji_weights": [],
            "aligned_weights": [],
            "kana_only_weights": kana_weights,
            "kanji_only_weights": [],
            "weight_map": weight_map,
            "note": str(pair_row["note"] or ""),
        }
    aligned, kana_only, kanji_only = _kana_pair_alignment(kana_weights, kanji_weights, weight_map)
    return {
        "status": "paired",
        "kanji_family_key": kanji_key,
        "kanji_family": meta["family"],
        "kanji_family_ja": meta["family_ja"],
        "kana_weights": kana_weights,
        "kanji_weights": kanji_weights,
        "aligned_weights": aligned,
        "kana_only_weights": kana_only,
        "kanji_only_weights": kanji_only,
        "weight_map": weight_map,
        "note": str(pair_row["note"] or ""),
    }


def _decorate_kana_pairs(db: Database, items: list[dict]) -> None:
    """给 kind=1 的假名 family（group 行 / flat 行 / 单条）加 `kana_pair`；未配 → None。

    非假名 / kind≠1 的行不动（前端按 `taxonomy===5 || script_scope===1` 判断）。
    """
    kana_items = [it for it in items if int(it.get("kind") or KIND_ORIGINAL) == KIND_ORIGINAL and _is_kana_family(it)]
    if not kana_items:
        return
    pairs = _kana_pair_rows(db)
    weights = _font_family_weights(db)
    meta = _font_family_meta(db)
    for item in kana_items:
        key = str(item.get("family_key") or "")
        item["kana_pair"] = _build_kana_pair_payload(key, pairs.get(key), weights, meta)


def _apply_import_kana_pair(db: Database, raw_item: Any, fields: dict) -> None:
    """task-259：导入项可选 `kana_pair`；**不要求、不报错**、**不动既有配对**（显式 PUT 才改）。

    - 未给 / 空 → 什么也不做（未配 → 之后列表显示「缺少汉字字体」）；
    - 给了但汉字 family 不存在 → 照存（悬空 `status=missing` → 仍显示缺少汉字字体）；
    - 非假名 family / 非 kind=1 → 忽略。
    """
    if not isinstance(raw_item, dict):
        return
    pair = raw_item.get("kana_pair")
    if not isinstance(pair, dict) or fields.get("kind") != KIND_ORIGINAL:
        return
    if not _is_kana_family({"taxonomy": fields.get("taxonomy", 0), "script_scope": fields.get("script_scope", 0)}):
        return
    kanji_key = str(pair.get("kanji_family_key") or "").strip()[:255]
    if not kanji_key or kanji_key == fields.get("family_key"):
        return
    raw_map = pair.get("weight_map") if isinstance(pair.get("weight_map"), dict) else {}
    weight_map = {
        str(k).strip().upper(): str(v).strip().upper()
        for k, v in raw_map.items()
        if str(k).strip().upper() in WEIGHT_ORDER and str(v).strip().upper() in WEIGHT_ORDER
    }
    note = _clip_text(pair.get("note"), 255)
    ts = now_ms()
    with db.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO font_kana_pair(team_id, kana_family_key, kanji_family_key, weight_map_json, "
            "note, source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                LOCAL_TEAM_ID,
                str(fields.get("family_key") or ""),
                kanji_key,
                json.dumps(weight_map, ensure_ascii=False),
                note,
                2,
                ts,
                ts,
            ),
        )


def _selection_state(db: Database) -> dict[str, list[str] | None]:
    """项目集字体勾选：`{"1": None|[...], "2": None|[...]}`；None = 全选（默认）。"""
    raw = db.get_meta(_FONT_SELECTION_META_KEY)
    data = _json_dict(raw)
    out: dict[str, list[str] | None] = {"1": None, "2": None}
    for k in ("1", "2"):
        val = data.get(k)
        if isinstance(val, list):
            out[k] = [str(x) for x in val]
    return out


def _save_selection(db: Database, state: dict[str, list[str] | None]) -> None:
    db.set_meta(_FONT_SELECTION_META_KEY, json.dumps(state, ensure_ascii=False))


def _all_ids_for_kind(db: Database, kind: int) -> list[str]:
    rows = db.query_all(
        "SELECT fiid FROM font_identity WHERE team_id = ? AND kind = ? AND status = 1",
        (LOCAL_TEAM_ID, kind),
    )
    return [row["fiid"] for row in rows]


def _selected_ids(db: Database, kind: int, state: dict[str, list[str] | None] | None = None) -> set[str] | None:
    """返回 None = 全选；否则为已选集合。"""
    st = state if state is not None else _selection_state(db)
    saved = st.get(str(kind))
    if saved is None:
        return None
    valid = set(_all_ids_for_kind(db, kind))
    return {x for x in saved if x in valid}


def _decorate_groups_with_selection(groups: list[dict], db: Database, state: dict[str, list[str] | None]) -> None:
    for item in groups:
        kind = int(item["key"][2])
        sel = _selected_ids(db, kind, state)
        count = 0
        for rec in item["data"]["records"]:
            is_sel = True if sel is None else rec["id"] in sel
            rec["selected"] = is_sel
            if is_sel:
                count += 1
        total = int(item["data"]["font_count"])
        item["data"]["selected"] = bool(total > 0 and count == total)
        item["data"]["selected_count"] = count
        item["data"]["partially_selected"] = bool(0 < count < total)


def _decorate_rows_with_selection(rows: list[dict], db: Database, state: dict[str, list[str] | None]) -> None:
    for row in rows:
        kind = int(row["kind"])
        sel = _selected_ids(db, kind, state)
        row["selected"] = True if sel is None else row["id"] in sel


def _list_fonts_impl(
    db: Database,
    response: Response,
    *,
    q: str | None,
    word: str | None,
    dsig: str | None,
    taxonomy: int | None,
    kind: str | None,
    target_language: str | None,
    group: str | None,
    scope: str | None,
    include_retired: bool,
    page: int,
    limit: int,
    with_selection: bool,
) -> list[dict]:
    kind_value = _parse_kind(kind) if kind not in (None, "") else None
    lang_value = _parse_target_language(target_language) if target_language not in (None, "") else None
    rows = _all_font_rows(db)
    word_value = (q or word or "").strip()
    # 先应用除 q 之外的条件；group=family 时 q 只决定"命中哪些家族"，命中的家族要返回全部字重
    base_rows = _filter_font_rows(
        rows,
        q=None,
        dsig=dsig,
        taxonomy=taxonomy,
        kind=kind_value,
        target_language=lang_value,
        scope=scope,
        include_retired=include_retired,
    )
    matched_rows = (
        _filter_font_rows(
            rows,
            q=word_value,
            dsig=dsig,
            taxonomy=taxonomy,
            kind=kind_value,
            target_language=lang_value,
            scope=scope,
            include_retired=include_retired,
        )
        if word_value
        else base_rows
    )
    skip, take = _pagination(page, limit)
    state = _selection_state(db) if with_selection else {"1": None, "2": None}
    if (group or "").strip().lower() in ("family", "1", "true", "weight"):
        group_rows = base_rows
        if word_value:
            matched_keys = {
                (r["family_key"] or "", bool(r["italic"]), int(r["kind"] or KIND_ORIGINAL))
                for r in matched_rows
            }
            group_rows = [
                r
                for r in base_rows
                if (r["family_key"] or "", bool(r["italic"]), int(r["kind"] or KIND_ORIGINAL)) in matched_keys
            ]
        groups = _group_font_rows(group_rows)
        total = len(groups)
        page_items = groups[skip : skip + take]
        _decorate_kana_pairs(db, [item["data"] for item in page_items])
        if with_selection:
            _decorate_groups_with_selection(page_items, db, state)
        response.headers["X-Pagination-Count"] = str(total)
        return [item["data"] for item in page_items]
    total = len(matched_rows)
    page_rows = matched_rows[skip : skip + take]
    items = [_font_api(row) for row in page_rows]
    _decorate_kana_pairs(db, items)
    if with_selection:
        _decorate_rows_with_selection(items, db, state)
    response.headers["X-Pagination-Count"] = str(total)
    return items


# ===========================================================================
# 字体录入 / 批量 / 加字重 / 修改 / 删除
# ===========================================================================
def _explicit_classification(payload: dict) -> bool:
    """调用方是否显式给了分类字段（taxonomy 或 script_scope，任一非 None，含 0）。"""
    return (
        payload.get("taxonomy") is not None
        or payload.get("script_scope") is not None
        or payload.get("scriptScope") is not None
    )


def _auto_classify_fields(
    fields: dict[str, Any],
    *,
    db: Database | None = None,
    candidates: list[tuple[str, dict[str, Any]]] | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, int]:
    """task-283：按 cmap 覆盖给导入记录自动判分类；返回要写入的字段（无结论返回空 dict）。"""
    from ..fonts import script_classify

    analysis = _import_script_analysis(fields, db=db, candidates=candidates, payload=payload)
    resolved = script_classify.resolve_import_classification({}, analysis=analysis)
    out: dict[str, int] = {}
    if resolved.get("taxonomy") is not None:
        out["taxonomy"] = int(resolved["taxonomy"])
    if resolved.get("script_scope") is not None:
        out["script_scope"] = int(resolved["script_scope"])
    return out


def _create_fonts_impl(
    db: Database,
    payload: dict,
    *,
    project_set: bool = False,
) -> dict:
    payload = payload if isinstance(payload, dict) else {}
    if not payload:
        raise ApiError(422, "FONT_INVALID", "请求体不能为空")

    # (c) 加字重
    if "clone_from" in payload:
        source = _font_by_id(db, str(payload.get("clone_from") or ""))
        src = _font_api(source)
        if payload.get("taxonomy") is not None or payload.get("script_scope") is not None or payload.get("scriptScope") is not None:
            # task-283：加字重时允许显式覆盖家族分类（如 GUI 先改分类再加字重）
            override = _build_identity_fields({
                "family": src["family"], "kind": src["kind"],
                **{k: payload[k] for k in ("taxonomy", "script_scope", "scriptScope", "kana_class") if k in payload},
            })
            src.update({k: override[k] for k in ("taxonomy", "script_scope", "kana_class")})
        weights = normalize_weights(payload.get("weights") or [])
        if len(weights) != 1:
            raise ApiError(422, "FONT_INVALID", "新增字重一次只能加一个档位（L/R/M/B/H）", field="weights")
        new_weight = weights[0]
        new_idx = weight_index(new_weight) + 1
        fields = {
            "kind": int(source["kind"] or KIND_ORIGINAL),
            "target_language": source["target_language"] or "",
            "dsig": source["dsig"] or "",
            "fsig": source["fsig"] or "",
            "ffp": source["ffp"] or "",
            "gguard": source["gguard"] or "",
            "family": src["family"],
            "family_ja": src["family_ja"],
            "family_zh": src["family_zh"],
            "family_key": src["family_key"],
            "aliases": list(src["aliases"]),
            "ps_names": list(src["ps_names"]),
            "ps_keys": list(src["ps_keys"]),
            "vendor_key": src["vendor_key"],
            "product": src["product"],
            "taxonomy": src["taxonomy"],
            "kana_class": src["kana_class"],
            "script_scope": src["script_scope"],
            "weights": [new_weight],
            "weight_key": new_weight,
            "weight_min": new_idx,
            "weight_max": new_idx,
            "italic": bool(src["italic"]),
            "style": src["style"],
            "versions": list(src["versions"]),
            "license_note": src["license_note"],
            "source": src["source"] if src["source"] in (1, 2, 3, 4) else 2,
            "source_note": src["source_note"],
            "status": 1,
        }
        font, created = _upsert_font(db, fields)
        return {
            "message": "已添加字重" if created else "该字重已存在（已更新信息）",
            "created": bool(created),
            "font": font,
        }

    defaults = {
        "kind": payload.get("kind"),
        "target_language": _pick(payload, "target_language", "targetLanguage"),
    }

    if "fonts" in payload:
        raw_items = payload.get("fonts") or []
        if not isinstance(raw_items, list):
            raise ApiError(422, "FONT_INVALID", "fonts 必须是数组", field="fonts")
        if len(raw_items) > 500:
            raise ApiError(422, "FONT_INVALID", "一次最多批量导入 500 个字体", field="fonts")
        if raw_items and not isinstance(raw_items[0], dict):
            raise ApiError(422, "FONT_INVALID", "fonts 每一项必须是对象", field="fonts")
        created = 0
        updated = 0
        failed: list[dict] = []
        fonts: list[dict] = []
        analysis_candidates: list[tuple[str, dict[str, Any]]] | None = None
        for index, item in enumerate(raw_items):
            try:
                fields = _build_identity_fields(item, defaults)
                # task-283：调用方未给 taxonomy/script_scope 时按字体文件 cmap 自动分类（懒扫描一次）
                if isinstance(item, dict) and not _explicit_classification(item):
                    if analysis_candidates is None:
                        analysis_candidates = _font_analysis_candidates(db)
                    resolved = _auto_classify_fields(
                        fields, db=db, candidates=analysis_candidates,
                        payload=item if isinstance(item, dict) else None,
                    )
                    if resolved:
                        fields["taxonomy"] = resolved.get("taxonomy", fields["taxonomy"])
                        fields["script_scope"] = resolved.get("script_scope", fields["script_scope"])
                font, is_created = _upsert_font(db, fields)
                _apply_import_kana_pair(db, item, fields)
            except Exception as error:  # noqa: BLE001 - 批量单条失败不拖垮整批
                failed.append(
                    {
                        "index": index,
                        "family": str((item or {}).get("family") or "") if isinstance(item, dict) else "",
                        "error": _record_error(error),
                    }
                )
                continue
            fonts.append(font)
            if is_created:
                created += 1
            else:
                updated += 1
        result: dict[str, Any] = {
            "message": "批量导入完成",
            "created": created,
            "updated": updated,
            "failed": failed,
            "fonts": fonts,
        }
        if project_set and fonts:
            _auto_select_fonts(db, fonts)
            result["selected"] = len(fonts)
            result["selected_ids"] = [f["id"] for f in fonts]
        return result

    # (a) 单条
    fields = _build_identity_fields(payload, defaults)
    if not _explicit_classification(payload):
        resolved = _auto_classify_fields(fields, db=db, payload=payload)
        if resolved:
            fields["taxonomy"] = resolved.get("taxonomy", fields["taxonomy"])
            fields["script_scope"] = resolved.get("script_scope", fields["script_scope"])
    font, created = _upsert_font(db, fields)
    _apply_import_kana_pair(db, payload, fields)
    result = {
        "message": "录入成功" if created else "字体已录入（已更新信息）",
        "created": bool(created),
        "font": font,
    }
    if project_set:
        _auto_select_fonts(db, [font])
        result["selected"] = 1
        result["selected_ids"] = [font["id"]]
    return result


def _auto_select_fonts(db: Database, fonts: list[dict]) -> None:
    state = _selection_state(db)
    changed = False
    for font in fonts:
        kind = int(font["kind"])
        saved = state.get(str(kind))
        if saved is None:
            # 全选状态：新字体自动被包含，无需写集合
            continue
        if font["id"] not in saved:
            saved.append(font["id"])
            changed = True
    if changed:
        _save_selection(db, state)


def _update_font_impl(db: Database, fiid: str, payload: dict) -> dict:
    row = _font_by_id(db, fiid)
    current = _font_api(row)
    payload = payload if isinstance(payload, dict) else {}
    if not payload:
        raise ApiError(422, "FONT_INVALID", "请求体不能为空")
    updates: dict[str, Any] = {}

    if "family" in payload:
        family = _clip_text(payload.get("family"), 255)
        if not family:
            raise ApiError(422, "FONT_INVALID", "family 不能为空", field="family")
        updates["family"] = family
    for field_name, length in (("family_ja", 255), ("family_zh", 255), ("style", 64),
                               ("license_note", 255), ("source_note", 255), ("vendor_key", 32), ("product", 64)):
        if field_name in payload:
            updates[field_name] = _clip_text(payload.get(field_name), length)
    if "aliases" in payload:
        updates["aliases"] = _dedupe_clip(payload.get("aliases") or [], max_items=16, length=255)
    if "versions" in payload:
        updates["versions"] = _dedupe_clip(payload.get("versions") or [], max_items=4, length=64)

    records_in = _pick(payload, "name_records", "nameRecords")
    ps_names_in = _pick(payload, "ps_names", "psNames")
    if "ps_names" in payload or records_in is not None:
        names = extract_ps_names(records_in or [], ps_names_in or [])
        updates["ps_names"] = names
        updates["ps_keys"] = make_ps_keys(records_in or [], names)
    if "family" in payload or records_in is not None:
        family_now = updates.get("family") or current["family"]
        updates["family_key"] = family_key_from_records(records_in or [], family_now)

    if "taxonomy" in payload:
        updates["taxonomy"] = _int_field(payload.get("taxonomy"), "taxonomy", range(0, 8), current["taxonomy"])
    if "kana_class" in payload:
        updates["kana_class"] = _int_field(payload.get("kana_class"), "kana_class", range(0, 8), current["kana_class"])
    if "script_scope" in payload or "scriptScope" in payload:
        updates["script_scope"] = _int_field(
            _pick(payload, "script_scope", "scriptScope"), "script_scope", range(0, 4), current["script_scope"]
        )
    # task-283：只传 taxonomy=5 / 0（手动开/关「假名专用」）时，script_scope 同步成 kana_only(1) / 未知(0)，
    # 避免两个判定源（taxonomy==5 || script_scope==1）互相矛盾——例如取消 taxonomy=5 但旧 script_scope=1
    # 仍然让 `_is_kana_family` / `library_kana` / `isKanaFont` 判成假名专用。
    if (
        updates.get("taxonomy") is not None
        and "script_scope" not in updates
        and "kana_class" not in updates
        and "scriptScope" not in payload
    ):
        new_taxonomy = int(updates["taxonomy"])
        current_scope = int(current["script_scope"] or 0)
        if new_taxonomy == 5 and current_scope != 1:
            updates["script_scope"] = 1
        elif new_taxonomy != 5 and current_scope == 1:
            updates["script_scope"] = 0
    if "status" in payload:
        updates["status"] = _int_field(payload.get("status"), "status", range(0, 3), current["status"])
    if "weights" in payload:
        weights = normalize_weights(payload.get("weights") or [])
        updates["weights"] = weights
        updates["weight_key"] = weights[0] if weights else DEFAULT_WEIGHT_KEY
        updates["weight_min"] = (weight_index(weights[0]) + 1) if weights else 0
        updates["weight_max"] = (weight_index(weights[-1]) + 1) if weights else 0
    if "target_language" in payload or "targetLanguage" in payload:
        raw_lang = _pick(payload, "target_language", "targetLanguage")
        if int(row["kind"]) == KIND_ORIGINAL:
            updates["target_language"] = ""
        else:
            updates["target_language"] = _parse_target_language(raw_lang, required=True)
    if "italic" in payload:
        updates["italic"] = _bool_value(payload.get("italic"))
    if not updates:
        raise ApiError(422, "FONT_INVALID", "没有可更新的字段")

    # 唯一键冲突预检（改名/改字重/改斜体/改语言后同键已存在）
    prospective = {
        "kind": current["kind"],
        "family_key": updates.get("family_key", current["family_key"]),
        "weight_key": updates.get("weight_key", current["weight_key"]),
        "italic": updates.get("italic", current["italic"]),
    }
    clash = db.query_one(
        "SELECT fiid FROM font_identity WHERE team_id = ? AND kind = ? AND family_key = ? AND weight_key = ? "
        "AND italic = ? AND fiid != ?",
        (LOCAL_TEAM_ID, prospective["kind"], prospective["family_key"], prospective["weight_key"],
         1 if prospective["italic"] else 0, fiid),
    )
    if clash is not None:
        raise ApiError(
            422,
            "FONT_DUPLICATE",
            "同名同字重同斜体的字体已存在（唯一性按归一化名字）",
            existing_id=clash["fiid"],
        )

    set_parts: list[str] = []
    vals: list[Any] = []
    for key, value in updates.items():
        if key in ("aliases", "ps_names", "ps_keys", "weights", "versions"):
            set_parts.append(f"{key}_json = ?")
            vals.append(json.dumps(value, ensure_ascii=False))
        elif key == "italic":
            set_parts.append("italic = ?")
            vals.append(1 if value else 0)
        else:
            set_parts.append(f"{key} = ?")
            vals.append(value)
    set_parts.append("updated_at = ?")
    vals.append(now_ms())
    with db.transaction() as conn:
        conn.execute(f"UPDATE font_identity SET {', '.join(set_parts)} WHERE fiid = ?", (*vals, fiid))
    return {"message": "修改成功", "font": _font_api(_font_by_id(db, fiid))}


def _delete_font_impl(db: Database, fiid: str) -> dict:
    _font_by_id(db, fiid)
    with db.transaction() as conn:
        conn.execute("DELETE FROM font_identity WHERE fiid = ?", (fiid,))
    return {"message": "删除成功"}


# ===========================================================================
# 字体目录设置
# ===========================================================================
def _data_dir(request: Request) -> Path:
    return Path(str(request.app.state.settings.data_dir))


def _system_font_dir() -> str:
    """默认「全部字体文件夹」= **系统字体目录**（task-192）。

    - Windows：`%WINDIR%\\Fonts`（通常 `C:\\Windows\\Fonts`；WINDIR/SystemRoot 都可）
    - macOS：`/System/Library/Fonts`
    - 其它（Linux 等）：`/usr/share/fonts`
    只返回路径，不探测、不创建。
    """
    if os.name == "nt":
        windir = (
            os.environ.get("WINDIR")
            or os.environ.get("SystemRoot")
            or r"C:\Windows"
        )
        return os.path.abspath(os.path.join(windir, "Fonts"))
    if sys.platform == "darwin":
        return "/System/Library/Fonts"
    return "/usr/share/fonts"


def _user_font_dir() -> str:
    """当前用户字体目录（B-64 修复）。

    Windows 10+「按用户安装」的字体放在 `%LOCALAPPDATA%\\Microsoft\\Windows\\Fonts`
    （不在 `C:\\Windows\\Fonts`）；macOS 为 `~/Library/Fonts`；其它平台无用户字体目录。
    只返回路径，不探测、不创建；不支持的平台 → `""`。
    """
    if os.name == "nt":
        local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
        if not local_app_data:
            local_app_data = os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return os.path.abspath(
            os.path.join(local_app_data, "Microsoft", "Windows", "Fonts")
        )
    if sys.platform == "darwin":
        return os.path.abspath(os.path.join(os.path.expanduser("~"), "Library", "Fonts"))
    return ""


def _default_font_roots(system_dir: str | None = None) -> list[str]:
    """默认「全部字体文件夹」的 root 列表（B-64 修复）：系统字体目录 + 存在的当前用户字体目录。

    - 系统目录始终在（即使暂不存在 → 调用方 `exists:false`，保持旧行为）；
    - 用户目录**仅在存在时**参与（不存在 → 只有系统目录）；
    - 两者归一后相同（极端环境）→ 去重，只保留一份。
    """
    base = system_dir or _system_font_dir()
    system = _abs_or(base, base)
    roots = [system]
    user = _user_font_dir()
    if user and os.path.isdir(user):
        key = os.path.normcase(os.path.abspath(user))
        if key not in {os.path.normcase(os.path.abspath(root)) for root in roots}:
            roots.append(user)
    return roots


def _abs_or(path: str, fallback: str) -> str:
    try:
        return os.path.abspath(path)
    except Exception:  # noqa: BLE001
        return fallback


_FONT_DIRECTORY_LANGUAGES = ("en", "ko", "ja", "zh-CN", "zh-TW", "zh")
_FONT_DIRECTORY_LANGUAGE_LABELS = {
    "en": "英文",
    "ko": "韩语",
    "ja": "日语",
    "zh-CN": "简体",
    "zh-TW": "繁体",
    "zh": "简繁",
}
_FONT_DIRECTORY_MAX_REPLACEMENT_PATHS = 30
_FONT_DIRECTORY_LANGUAGE_ALIASES = {
    "英文": "en",
    "英语": "en",
    "韩语": "ko",
    "韩文": "ko",
    "한국어": "ko",
    "日语": "ja",
    "日文": "ja",
    "日本語": "ja",
    "简体": "zh-CN",
    "繁体": "zh-TW",
    "简繁": "zh",
    "en-us": "en",
    "en-gb": "en",
    "en_us": "en",
    "ko-kr": "ko",
    "ko_kr": "ko",
    "ja-jp": "ja",
    "ja_jp": "ja",
    "zh-cn": "zh-CN",
    "zh_cn": "zh-CN",
    "zh-hans": "zh-CN",
    "zh-tw": "zh-TW",
    "zh_tw": "zh-TW",
    "zh-hant": "zh-TW",
}


def _normalize_directory_language(value: Any) -> str:
    """多路径语言预设归一：en / ko / ja / zh-CN / zh-TW / zh；不合法 → ''。"""
    text = str(value or "").strip()
    if not text:
        return ""
    low = text.lower()
    text = _FONT_DIRECTORY_LANGUAGE_ALIASES.get(low, text)
    for code in _FONT_DIRECTORY_LANGUAGES:
        if text.lower() == code.lower():
            return code
    return ""


def _default_include_subfolders() -> dict[str, bool]:
    return {"all": True, "original": True, "replacement": True}


def _load_font_directory_config(db: Database) -> dict[str, Any]:
    """读字体目录配置（task-192 三地址 + task-262 多替换路径/语言/是否含子文件夹）。

    新 key `font_directory_v2`（JSON）：
      `{all, original, replacement, replacement_paths:[{language,path,include_subfolders}],
        include_subfolders:{all,original,replacement}}`
    - **兼容旧 key `font_directory`**：旧值视为 `all` 已设置（旧数据不丢）；
    - 旧配置没有 `replacement_paths` / `include_subfolders` → 空列表 / 全 True（默认勾上）。
    """
    cfg: dict[str, Any] = {
        "all": "",
        "original": "",
        "replacement": "",
        "replacement_paths": [],
        "include_subfolders": _default_include_subfolders(),
    }
    raw = _json_dict(db.get_meta(_FONT_DIRECTORIES_META_KEY))
    for scope in _FONT_DIRECTORY_SCOPES:
        value = raw.get(scope)
        if isinstance(value, str) and value.strip():
            cfg[scope] = value.strip()
    inc_raw = raw.get("include_subfolders")
    if isinstance(inc_raw, dict):
        for scope in ("all", "original", "replacement"):
            if scope in inc_raw:
                cfg["include_subfolders"][scope] = _bool_value(inc_raw.get(scope), True)
    paths_raw = raw.get("replacement_paths")
    if isinstance(paths_raw, list):
        for item in paths_raw:
            if not isinstance(item, dict):
                continue
            lang = _normalize_directory_language(item.get("language"))
            path = str(item.get("path") or "").strip()
            if lang and path:
                cfg["replacement_paths"].append(
                    {
                        "language": lang,
                        "path": path,
                        "include_subfolders": _bool_value(item.get("include_subfolders"), True),
                    }
                )
    if not cfg["all"]:
        legacy = (db.get_meta(_FONT_DIRECTORY_META_KEY) or "").strip()
        if legacy:
            cfg["all"] = legacy
    return cfg


def _save_font_directory_config(db: Database, cfg: dict[str, Any]) -> None:
    """保存配置（只写非空自定义值；include_subfolders 总是写便于回显）。清旧 key。"""
    stored: dict[str, Any] = {}
    for scope in ("all", "original"):
        value = str(cfg.get(scope) or "").strip()
        if value:
            stored[scope] = value
    paths = list(cfg.get("replacement_paths") or [])
    if paths:
        stored["replacement_paths"] = [
            {
                "language": item.get("language") or "zh-CN",
                "path": str(item.get("path") or "").strip(),
                "include_subfolders": bool(item.get("include_subfolders", True)),
            }
            for item in paths
            if str(item.get("path") or "").strip()
        ]
        # 旧代码/旧前端只认单个 replacement：存第一条，尽量兼容
        if stored["replacement_paths"]:
            stored["replacement"] = stored["replacement_paths"][0]["path"]
    elif str(cfg.get("replacement") or "").strip():
        stored["replacement"] = str(cfg["replacement"]).strip()
    stored["include_subfolders"] = {
        scope: bool((cfg.get("include_subfolders") or {}).get(scope, True))
        for scope in ("all", "original", "replacement")
    }
    db.set_meta(_FONT_DIRECTORIES_META_KEY, json.dumps(stored, ensure_ascii=False))
    # 旧 key 已在上面的读取里迁移成 all（如有）；写新 key 后清掉旧 key，避免两套并存歧义。
    db.delete_meta(_FONT_DIRECTORY_META_KEY)


def _font_directory_paths(db: Database, request: Request) -> dict[str, Any]:
    """解析生效目录（绝对路径；默认层可含多个 root；task-262 多替换路径 + include_subfolders）。

    - `all` = 自定义「全部地址」；未设置 → `_default_font_roots()`（系统 + 当前用户字体目录）；
    - `original` 未设置 → 跟随 all；
    - `replacement_paths` 非空 → 生效替换 root = 各条 `{language, path, include_subfolders}`（按序）；
      为空 → 旧语义：自定义 `replacement` 单路径 / 跟随 all；
    - `include_subfolders` = 每 scope（all / original / replacement）是否递归子文件夹（默认 True）；
      多条替换路径各自带 `include_subfolders`（默认 True）。
    """
    cfg = _load_font_directory_config(db)
    system_dir = _system_font_dir()
    user_dir = _user_font_dir()
    default_roots = _default_font_roots(system_dir)
    inc = {scope: bool(cfg["include_subfolders"].get(scope, True)) for scope in ("all", "original", "replacement")}
    if cfg["all"]:
        all_roots = [_abs_or(cfg["all"], system_dir)]
    else:
        all_roots = list(default_roots)
    primary_all = all_roots[0] if all_roots else system_dir
    original_roots = (
        [_abs_or(cfg["original"], primary_all)] if cfg["original"] else list(all_roots)
    )
    replacement_entries: list[dict[str, Any]] = []
    for item in cfg.get("replacement_paths") or []:
        lang = _normalize_directory_language(item.get("language"))
        if not lang:
            continue
        replacement_entries.append(
            {
                "language": lang,
                "path": _abs_or(item["path"], primary_all),
                "include_subfolders": bool(item.get("include_subfolders", True)),
            }
        )
    if replacement_entries:
        replacement_roots = [entry["path"] for entry in replacement_entries]
    elif cfg["replacement"]:
        replacement_roots = [_abs_or(cfg["replacement"], primary_all)]
    else:
        replacement_roots = list(all_roots)
    # 生效的「包含子文件夹」：跟随全部地址的 scope 继承 all 的开关；自定义/多条路径用各自的开关
    inc_eff = {
        "all": inc["all"],
        "original": inc["original"] if cfg["original"] else inc["all"],
        "replacement": (
            inc["replacement"]
            if (replacement_entries or cfg["replacement"])
            else inc["all"]
        ),
    }
    return {
        "all": primary_all,
        "original": original_roots[0],
        "replacement": replacement_roots[0],
        "all_roots": all_roots,
        "original_roots": original_roots,
        "replacement_roots": replacement_roots,
        "replacement_entries": replacement_entries,
        "include_subfolders": inc_eff,
        "default_roots": default_roots,
        "system": system_dir,
        "user": user_dir,
        "configured": cfg,
    }


def _probe_writable(path: str) -> bool:
    """实时探测目录是否可写（写一个临时探测文件再删；不存在/只读 → False）。"""
    if not os.path.isdir(path):
        return False
    probe = os.path.join(path, f".moeflow-write-test-{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        return True
    except OSError:
        try:
            if os.path.exists(probe):
                os.remove(probe)
        except OSError:
            pass
        return False


def _directory_scope_state(
    effective: str,
    *,
    default_path: str,
    configured_path: str,
    source: str,
    following_all: bool,
    message: str = "",
    paths: list[str] | None = None,
    default_paths: list[str] | None = None,
    include_subfolders: bool = True,
    language: str = "",
) -> dict[str, Any]:
    """单个地址框的状态（存在/可写实时探测）。

    `path` / `absolute_path` = 当前生效的**第一个**目录（旧字段兼容）。
    B-64 修复：默认「全部地址」= 系统 + 当前用户字体目录（多个 root）→
    `paths` 列全部生效目录；`default_paths` 列该层的默认 root 列表；
    `exists` / `writable` = 任一生效 root 存在 / 可写；`existing_paths` 列存在的 root。
    task-262：`include_subfolders`（是否递归子文件夹；默认 True）；多条替换路径另带 `language`。
    """
    effective_paths = list(paths or [effective])
    if effective and effective not in effective_paths:
        effective_paths.insert(0, effective)
    existing = [p for p in effective_paths if os.path.isdir(p)]
    exists = bool(existing)
    state = {
        "path": effective,
        "absolute_path": effective,
        "paths": effective_paths,
        "default_path": default_path,
        "default_paths": list(default_paths or [default_path]),
        "configured_path": configured_path,
        "is_default": not bool(configured_path),
        "following_all": bool(following_all),
        # source: all → system_default|custom；original/replacement → follow_all|custom
        "source": source,
        "exists": bool(exists),
        "existing_paths": existing,
        "writable": any(_probe_writable(path) for path in existing) if exists else False,
        "message": message,
        "include_subfolders": bool(include_subfolders),
    }
    if language:
        state["language"] = language
        state["language_label"] = _FONT_DIRECTORY_LANGUAGE_LABELS.get(language, language)
    return state


def _font_directory_state(
    db: Database, request: Request, *, message: str = ""
) -> dict[str, Any]:
    """`GET/PUT /client/font-directory` 的完整响应（3 个地址框 + 旧字段兼容 + task-262 扩展）。

    旧字段（`path` / `absolute_path` / `default_path` / `configured_path` / `is_default` /
    `exists` / `writable` / `message`）**= `all` 那一份**（向后兼容旧前端/旧 e2e）。
    """
    paths = _font_directory_paths(db, request)
    cfg = paths["configured"]
    inc = paths["include_subfolders"]
    system_dir = paths["system"]
    all_roots = paths["all_roots"]
    default_roots = paths["default_roots"]
    entries = list(paths.get("replacement_entries") or [])

    all_state = _directory_scope_state(
        paths["all"],
        default_path=system_dir,
        default_paths=default_roots,
        configured_path=cfg["all"],
        source="custom" if cfg["all"] else "system_default",
        following_all=False,
        message=message,
        paths=all_roots,
        include_subfolders=inc["all"],
    )
    original_state = _directory_scope_state(
        paths["original"],
        default_path=paths["all"],
        default_paths=all_roots,
        configured_path=cfg["original"],
        source="custom" if cfg["original"] else "follow_all",
        following_all=not bool(cfg["original"]),
        message=message,
        paths=paths["original_roots"],
        include_subfolders=inc["original"],
    )
    replacement_configured = bool(entries) or bool(cfg["replacement"])
    replacement_state = _directory_scope_state(
        paths["replacement"],
        default_path=paths["all"],
        default_paths=all_roots,
        configured_path=cfg["replacement"] if replacement_configured else "",
        source="custom" if replacement_configured else "follow_all",
        following_all=not replacement_configured,
        message=message,
        paths=paths["replacement_roots"],
        include_subfolders=inc["replacement"],
    )

    # task-262：多条替换字体路径（每条带语言预设 + 是否含子文件夹；存在/可写实时探测）
    replacement_paths_out: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        st = _directory_scope_state(
            entry["path"],
            default_path=paths["all"],
            default_paths=all_roots,
            configured_path=entry["path"],
            source="custom",
            following_all=False,
            message=message,
            paths=[entry["path"]],
            include_subfolders=bool(entry.get("include_subfolders", True)),
            language=entry.get("language") or "",
        )
        st["index"] = index
        replacement_paths_out.append(st)

    state: dict[str, Any] = {
        "version": 2,
        "system_font_dir": system_dir,
        # B-64 修复：当前用户字体目录（存在才参与默认「全部地址」）+ 默认 root 列表
        "user_font_dir": paths["user"],
        "default_font_dirs": default_roots,
        # task-262：每 scope 是否递归子文件夹（默认 True）+ 多条替换字体路径（语言预设）
        "include_subfolders": inc,
        "replacement_paths": replacement_paths_out,
        "replacement_path_languages": [
            {"value": code, "label": _FONT_DIRECTORY_LANGUAGE_LABELS[code]}
            for code in _FONT_DIRECTORY_LANGUAGES
        ],
        "all": all_state,
        "original": original_state,
        "replacement": replacement_state,
    }
    # 兼容旧字段：顶层 == all（「全部地址」）
    for key in (
        "path",
        "absolute_path",
        "default_path",
        "configured_path",
        "is_default",
        "exists",
        "writable",
        "message",
    ):
        state[key] = all_state[key]
    return state


def _expand_font_directory_text(text: str, data_dir: Path) -> str:
    """用户输入 → 绝对路径（`~` / 环境变量展开；相对路径按 data-dir 解析）。

    只做语法层校验（NUL / 过长 / 无法展开）；不创建、不探测可写。
    """
    if "\x00" in text or len(text) > 1000:
        raise ApiError(
            422, "FONT_DIRECTORY_INVALID", "字体目录路径不合法（空字符或过长）", path=text
        )
    try:
        expanded = os.path.expandvars(os.path.expanduser(text))
    except Exception:  # noqa: BLE001
        expanded = text
    if not os.path.isabs(expanded):
        expanded = os.path.join(str(data_dir), expanded)
    try:
        return os.path.abspath(expanded)
    except Exception:  # noqa: BLE001
        raise ApiError(
            422, "FONT_DIRECTORY_INVALID", f"字体目录路径不合法：{text}", path=text
        ) from None


def _resolve_custom_font_directory(absolute: str) -> str:
    """校验自定义目录（不存在 → 自动 makedirs；可写探测）——同 task-164 旧逻辑。"""
    if os.path.exists(absolute) and not os.path.isdir(absolute):
        raise ApiError(
            422, "FONT_DIRECTORY_INVALID", f"字体目录路径不是目录：{absolute}", path=absolute
        )
    if not os.path.isdir(absolute):
        try:
            os.makedirs(absolute, exist_ok=True)
        except OSError as error:
            raise ApiError(
                422,
                "FONT_DIRECTORY_INVALID",
                f"无法创建字体目录：{absolute}（{error}）",
                path=absolute,
            ) from None
    if not os.path.isdir(absolute):
        raise ApiError(
            422, "FONT_DIRECTORY_INVALID", f"字体目录不可用：{absolute}", path=absolute
        )
    if not _probe_writable(absolute):
        raise ApiError(
            422,
            "FONT_DIRECTORY_NOT_WRITABLE",
            f"字体目录不可写：{absolute}",
            path=absolute,
        )
    return absolute


# ===========================================================================
# 方案：DB 行 ↔ API / stats
# ===========================================================================
def _rules_from_payload(raw: Any, sid: str, ts: int) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ApiError(422, "FONT_SCHEME_INVALID", "rules 必须是数组", field="rules")
    if len(raw) > 500:
        raise ApiError(422, "FONT_SCHEME_INVALID", "单个方案最多 500 条规则", field="rules")
    out: list[dict] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ApiError(422, "FONT_SCHEME_INVALID", f"rules[{index}] 必须是对象", field="rules")
        match_kind = _int_field(item.get("match_kind"), "match_kind", range(1, 5), 1, error_code="FONT_SCHEME_INVALID")
        targets = item.get("targets") if isinstance(item.get("targets"), list) else []
        src = item.get("src") if isinstance(item.get("src"), dict) else {}
        weight_map = item.get("weight_map") if isinstance(item.get("weight_map"), dict) else {}
        out.append(
            {
                "id": _clip_text(item.get("id") or f"fr_{new_ulid()}", 64),
                "match_kind": match_kind,
                "match_kind_name": _MATCH_KIND_LABELS.get(match_kind, "unknown"),
                "match_key": _clip_text(item.get("match_key") or f"rule-{index + 1}", 255),
                "src": dict(src),
                "targets": [dict(t) if isinstance(t, dict) else t for t in targets],
                "default_rank": _int_field(item.get("default_rank"), "default_rank", range(0, 10_000), 1, error_code="FONT_SCHEME_INVALID"),
                "mode": item.get("mode") if item.get("mode") in (None, "map_by_weight", "flatten", "kana_only") else "map_by_weight",
                "weight_map": dict(weight_map),
                "note": _clip_text(item.get("note"), 1024),
                "enabled": _bool_value(item.get("enabled"), True),
                "create_time": views.iso_time(ts),
            }
        )
    return out


def _compute_stats(strategy: dict, rules: list[dict]) -> dict:
    by_match_kind: dict[str, int] = {}
    target_count = 0
    for rule in rules:
        label = str(rule.get("match_kind_name") or "unknown")
        by_match_kind[label] = by_match_kind.get(label, 0) + 1
        targets = rule.get("targets") or []
        if isinstance(targets, list):
            target_count += len(targets)
    sc = strategy_counts(strategy)
    return {
        "rule_count": len(rules),
        "by_match_kind": by_match_kind,
        "target_count": target_count,
        "strategy_group_count": sc["group_count"],
        "strategy_unify_group_count": sc["unify_group_count"],
        "strategy_kana_group_count": sc["kana_group_count"],
        "strategy_source_count": sc["source_count"],
        "strategy_enabled_buckets": sc["enabled_buckets"],
        "weight_pair_count": sc["pair_count"],
        "strategy_out_font_count": sc["out_font_count"],
    }


def _scheme_scope_id(row: sqlite3.Row | dict | None) -> str:
    """方案作用域：'' = 团队级；非空 = 项目集专属（task-262）。"""
    if row is None:
        return ""
    try:
        return str(row["project_set_id"] or "")
    except (KeyError, IndexError):
        return ""


def _scheme_source_row(db: Database, row: sqlite3.Row | dict) -> sqlite3.Row | None:
    """「直接应用团队方案」的生效来源团队方案；没有/失效/不是 applied → None。

    与 web 同语义：origin.mode == "applied"（或老 team_scheme_id）时，项目集方案自己
    没有策略/规则 → 求值/展示回落到来源**团队级**方案（团队改方案，项目集跟着变）。
    """
    if _scheme_scope_id(row) == "":
        return None
    origin = _json_dict(row["origin_json"]) if "origin_json" in row.keys() else {}
    mode = str(origin.get("mode") or "").strip()
    src_id = origin.get("team_scheme_id") or origin.get("source_scheme_id")
    if not src_id or (mode and mode != "applied"):
        return None
    src = db.query_one(
        "SELECT * FROM font_scheme WHERE fschid = ? AND team_id = ? AND project_set_id = ''",
        (str(src_id), LOCAL_TEAM_ID),
    )
    if src is None or str(src["fschid"]) == str(row["fschid"]):
        return None
    return src


def _scheme_effective(db: Database | None, row: sqlite3.Row | dict) -> tuple[dict, list[dict], str, sqlite3.Row | None]:
    """(生效 strategy, 生效 rules, rule_source, 来源方案 row)；自己优先，applied 回落团队方案。"""
    own_strategy = normalize_strategy_for_read(_json_dict(row["strategy_json"]))
    own_rules = _json_list(row["rules_json"])
    src = _scheme_source_row(db, row) if db is not None else None
    if src is not None and not own_strategy and not own_rules:
        return (
            normalize_strategy_for_read(_json_dict(src["strategy_json"])),
            _json_list(src["rules_json"]),
            "team",
            src,
        )
    return own_strategy, own_rules, "self", None


def _scheme_api(
    row: sqlite3.Row | dict,
    fonts_by_id: dict[str, dict],
    *,
    include_rules: bool = False,
    db: Database | None = None,
) -> dict:
    row = dict(row)
    psid = _scheme_scope_id(row)
    strategy, rules, rule_source, src = _scheme_effective(db, row)
    origin = _json_dict(row["origin_json"])
    data: dict[str, Any] = {
        "id": row["fschid"],
        "team": row["team_id"] or LOCAL_TEAM_ID,
        # task-262：作用域（None = 团队级；非空 = 项目集专属）
        "project_set": psid or None,
        "scope_kind": "project_set" if psid else "team",
        "name": row["name"] or "",
        "slug": row["slug"] or "",
        "description": row["description"] or "",
        "target_language": row["target_language"] or "",
        "status": int(row["status"] if row["status"] is not None else 1),
        "is_default": bool(row["is_default"]),
        "strategy": strategy,
        "default_strategy": row["default_strategy"] or "map_by_weight",
        "scope": _json_dict(row["scope_json"]),
        "origin": origin,
        "stats": (
            _compute_stats(strategy, rules)
            if rule_source == "team"
            else _json_dict(row["stats_json"])
        ),
        "version": int(row["version"] or 1),
        "created_by": LOCAL_USER_ID,
        "updated_by": LOCAL_USER_ID,
        "create_time": views.iso_time(row["created_at"]),
        "edit_time": views.iso_time(row["updated_at"]),
        "rule_source": rule_source,
        "source_scheme": (
            {
                "id": src["fschid"],
                "name": src["name"] or "",
                "target_language": src["target_language"] or "",
                "project_set": None,
            }
            if src is not None and rule_source == "team"
            else None
        ),
    }
    if strategy:
        summary = build_strategy_summary(strategy, fonts_by_id)
        data["strategy_summary"] = summary
        data["strategy_warnings"] = list(summary.get("missing_warnings") or [])
    else:
        data["strategy"] = {}
        data["strategy_summary"] = None
        data["strategy_warnings"] = []
    if include_rules:
        data["rules"] = rules
    return data


def _scheme_by_id(db: Database, fschid: str, project_set_id: str = "") -> sqlite3.Row:
    """按作用域取方案（默认团队级 ''）；跨作用域 → 404（task-262）。"""
    row = db.query_one(
        "SELECT * FROM font_scheme WHERE fschid = ? AND team_id = ? AND project_set_id = ?",
        (fschid, LOCAL_TEAM_ID, project_set_id or ""),
    )
    if row is None:
        raise ApiError(404, "FONT_SCHEME_NOT_FOUND", f"字体方案不存在：{fschid}", id=fschid)
    return row


def _normalize_strategy_or_422(raw: Any) -> dict:
    try:
        return normalize_strategy_doc(raw)
    except StrategyError as error:
        raise ApiError(422, "FONT_SCHEME_INVALID", str(error), field="strategy") from None


def _scheme_default_api(
    db: Database,
    fonts_by_id: dict[str, dict] | None = None,
    *,
    project_set_id: str = "",
) -> dict:
    """生效默认方案：项目集有自己默认 → PROJECT_SET；否则回落团队默认 → TEAM；否则 NONE。"""
    fonts = fonts_by_id if fonts_by_id is not None else _fonts_by_id(db)
    if project_set_id:
        row = db.query_one(
            "SELECT * FROM font_scheme WHERE team_id = ? AND project_set_id = ? AND is_default = 1 LIMIT 1",
            (LOCAL_TEAM_ID, project_set_id),
        )
        if row is not None:
            return {"scheme": _scheme_api(row, fonts, include_rules=False, db=db), "source": "PROJECT_SET"}
    row = db.query_one(
        "SELECT * FROM font_scheme WHERE team_id = ? AND project_set_id = '' AND is_default = 1 LIMIT 1",
        (LOCAL_TEAM_ID,),
    )
    if row is None:
        return {"scheme": None, "source": "NONE"}
    return {"scheme": _scheme_api(row, fonts, include_rules=False, db=db), "source": "TEAM"}


def _list_schemes_impl(
    db: Database,
    response: Response,
    *,
    q: str | None,
    status: int | None,
    target_language: str | None,
    page: int,
    limit: int,
    project_set_id: str = "",
) -> list[dict]:
    fonts = _fonts_by_id(db)
    rows = db.query_all(
        "SELECT * FROM font_scheme WHERE team_id = ? AND project_set_id = ? "
        "ORDER BY is_default DESC, updated_at DESC, fschid DESC",
        (LOCAL_TEAM_ID, project_set_id or ""),
    )
    lang = _parse_target_language(target_language) if target_language not in (None, "") else None
    word = (q or "").strip().lower()
    filtered: list[sqlite3.Row] = []
    for row in rows:
        if status is not None and int(row["status"] if row["status"] is not None else 1) != int(status):
            continue
        if lang is not None and (row["target_language"] or "") != lang:
            continue
        if word and word not in (row["name"] or "").lower():
            continue
        filtered.append(row)
    skip, take = _pagination(page, limit)
    response.headers["X-Pagination-Count"] = str(len(filtered))
    return [
        _scheme_api(row, fonts, include_rules=False, db=db)
        for row in filtered[skip : skip + take]
    ]


def _create_scheme_impl(db: Database, payload: dict, project_set_id: str = "") -> dict:
    """新建方案（task-262：project_set_id 非空 = 项目集专属；空 = 团队级）。

    - ``apply_team_scheme``：项目集「直接应用团队方案」→ 不复制策略/规则，记 origin.mode=applied，
      求值/展示时回落到团队级来源方案（团队改方案，项目集跟着变）。
    - ``copy_from``：复制同作用域方案；项目集里也允许复制团队级方案（导入后修改）。
    """
    payload = payload if isinstance(payload, dict) else {}
    if not payload:
        raise ApiError(422, "FONT_SCHEME_INVALID", "请求体不能为空")
    psid = project_set_id or ""
    name = _clip_text(payload.get("name"), 64)
    if not name:
        raise ApiError(422, "FONT_SCHEME_INVALID", "方案名不能为空", field="name")
    fonts = _fonts_by_id(db)
    ts = now_ms()
    strategy_doc: dict = {}
    raw_strategy = payload.get("strategy")
    if raw_strategy is not None:
        strategy_doc = _normalize_strategy_or_422(raw_strategy)
    rules_raw = payload.get("rules")
    rules: list[dict] = []
    target_language = _parse_target_language(
        _pick(payload, "target_language", "targetLanguage"),
        required=False,
    )
    origin = payload.get("origin") if isinstance(payload.get("origin"), dict) else {}
    origin = dict(origin)
    apply_team_scheme = payload.get("apply_team_scheme") or payload.get("applyTeamScheme")
    copy_from = payload.get("copy_from") or payload.get("copyFrom")
    applied_source_id = ""
    if raw_strategy is None and rules_raw is None and apply_team_scheme:
        # 「直接应用团队方案」：仅引用团队级方案（不复制）；项目集作用域才有意义
        src = db.query_one(
            "SELECT * FROM font_scheme WHERE fschid = ? AND team_id = ? AND project_set_id = ''",
            (str(apply_team_scheme), LOCAL_TEAM_ID),
        )
        if src is None:
            raise ApiError(404, "FONT_SCHEME_NOT_FOUND", f"团队方案不存在：{apply_team_scheme}", id=str(apply_team_scheme))
        applied_source_id = str(src["fschid"])
        origin.update(
            {
                "kind": "applied",
                "mode": "applied",
                "team_scheme_id": applied_source_id,
                "team_scheme_name": src["name"] or "",
                "imported_from": applied_source_id,
            }
        )
        if not target_language:
            target_language = src["target_language"] or ""
    elif raw_strategy is None and rules_raw is None and copy_from:
        # 「导入后修改」：复制（同作用域优先，项目集可复制团队级方案）
        source = None
        if psid:
            source = db.query_one(
                "SELECT * FROM font_scheme WHERE fschid = ? AND team_id = ? AND project_set_id = ?",
                (str(copy_from), LOCAL_TEAM_ID, psid),
            )
        if source is None:
            source = db.query_one(
                "SELECT * FROM font_scheme WHERE fschid = ? AND team_id = ? AND project_set_id = ''",
                (str(copy_from), LOCAL_TEAM_ID),
            )
        if source is None:
            raise ApiError(404, "FONT_SCHEME_NOT_FOUND", f"来源方案不存在：{copy_from}", id=str(copy_from))
        src_strategy, src_rules, _src_kind, _src_row = _scheme_effective(db, source)
        if src_strategy:
            strategy_doc = src_strategy
        elif src_rules:
            rules = src_rules
        if not target_language:
            target_language = source["target_language"] or ""
        origin.setdefault("kind", "duplicated")
        origin.setdefault("mode", "copied")
        origin.setdefault("imported_from", source["fschid"])
        origin.setdefault("team_scheme_id", source["fschid"])
    if rules_raw is not None and not rules:
        rules = _rules_from_payload(rules_raw, "", ts)

    default_strategy = str(payload.get("default_strategy") or "map_by_weight")
    if default_strategy not in _DEFAULT_STRATEGIES:
        raise ApiError(422, "FONT_SCHEME_INVALID", f"default_strategy 不合法：{default_strategy!r}")
    status = _int_field(payload.get("status"), "status", range(0, 3), 1, error_code="FONT_SCHEME_INVALID")
    is_default = _bool_value(payload.get("is_default"))
    slug = _clip_text(payload.get("slug"), 64)
    if slug:
        clash = db.query_one(
            "SELECT fschid FROM font_scheme WHERE team_id = ? AND project_set_id = ? AND slug = ?",
            (LOCAL_TEAM_ID, psid, slug),
        )
        if clash is not None:
            raise ApiError(422, "FONT_SCHEME_INVALID", "slug 已被使用", field="slug")
    scope = payload.get("scope") if isinstance(payload.get("scope"), dict) else {}
    stats = _compute_stats(strategy_doc, rules)
    if applied_source_id:
        # 直接应用：stats 按来源团队方案算（对应 web 的 refresh_stats 按生效规则统计）
        src = _scheme_by_id(db, applied_source_id, "")
        src_strategy, src_rules, _, _ = _scheme_effective(db, src)
        stats = _compute_stats(src_strategy, src_rules)
    fschid = new_id(PREFIX_FONT_SCHEME)
    with db.transaction() as conn:
        if is_default:
            conn.execute(
                "UPDATE font_scheme SET is_default = 0 WHERE team_id = ? AND project_set_id = ?",
                (LOCAL_TEAM_ID, psid),
            )
        conn.execute(
            "INSERT INTO font_scheme(fschid, team_id, project_set_id, name, slug, description, target_language, "
            "status, is_default, default_strategy, strategy_json, rules_json, scope_json, origin_json, stats_json, "
            "version, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (
                fschid, LOCAL_TEAM_ID, psid, name, slug, _clip_text(payload.get("description"), 1024),
                target_language, status, 1 if is_default else 0, default_strategy,
                json.dumps(strategy_doc or {}, ensure_ascii=False),
                json.dumps(rules, ensure_ascii=False),
                json.dumps(scope, ensure_ascii=False),
                json.dumps(origin, ensure_ascii=False),
                json.dumps(stats, ensure_ascii=False), ts, ts,
            ),
        )
    scheme = _scheme_api(_scheme_by_id(db, fschid, psid), fonts, include_rules=True, db=db)
    return {
        "message": "创建成功",
        "scheme": scheme,
        "strategy_warnings": list(scheme.get("strategy_warnings") or []),
    }

def _update_scheme_impl(db: Database, fschid: str, payload: dict, project_set_id: str = "") -> dict:
    psid = project_set_id or ""
    row = _scheme_by_id(db, fschid, psid)
    payload = payload if isinstance(payload, dict) else {}
    if not payload:
        raise ApiError(422, "FONT_SCHEME_INVALID", "请求体不能为空")
    fonts = _fonts_by_id(db)
    updates: dict[str, Any] = {}
    changed = False

    if "name" in payload:
        name = _clip_text(payload.get("name"), 64)
        if not name:
            raise ApiError(422, "FONT_SCHEME_INVALID", "方案名不能为空", field="name")
        updates["name"] = name
        changed = True
    if "slug" in payload:
        slug = _clip_text(payload.get("slug"), 64)
        if slug:
            clash = db.query_one(
                "SELECT fschid FROM font_scheme WHERE team_id = ? AND project_set_id = ? AND slug = ? AND fschid != ?",
                (LOCAL_TEAM_ID, psid, slug, fschid),
            )
            if clash is not None:
                raise ApiError(422, "FONT_SCHEME_INVALID", "slug 已被使用", field="slug")
        updates["slug"] = slug
        changed = True
    if "description" in payload:
        updates["description"] = _clip_text(payload.get("description"), 1024)
        changed = True
    if "target_language" in payload or "targetLanguage" in payload:
        updates["target_language"] = _parse_target_language(
            _pick(payload, "target_language", "targetLanguage"), required=False
        )
        changed = True
    if "status" in payload:
        updates["status"] = _int_field(payload.get("status"), "status", range(0, 3), 1, error_code="FONT_SCHEME_INVALID")
        changed = True
    if "scope" in payload:
        updates["scope_json"] = json.dumps(payload.get("scope") if isinstance(payload.get("scope"), dict) else {}, ensure_ascii=False)
        changed = True
    if "origin" in payload:
        updates["origin_json"] = json.dumps(payload.get("origin") if isinstance(payload.get("origin"), dict) else {}, ensure_ascii=False)
        changed = True
    if "default_strategy" in payload:
        ds = str(payload.get("default_strategy") or "map_by_weight")
        if ds not in _DEFAULT_STRATEGIES:
            raise ApiError(422, "FONT_SCHEME_INVALID", f"default_strategy 不合法：{ds!r}")
        updates["default_strategy"] = ds
        changed = True
    if payload.get("strategy") is not None:
        strategy_doc = _normalize_strategy_or_422(payload.get("strategy"))
        updates["strategy_json"] = json.dumps(strategy_doc, ensure_ascii=False)
        changed = True
    if "rules" in payload:
        rules = _rules_from_payload(payload.get("rules"), fschid, now_ms())
        updates["rules_json"] = json.dumps(rules, ensure_ascii=False)
        changed = True
    if not changed and payload.get("is_default") is None:
        raise ApiError(422, "FONT_SCHEME_INVALID", "没有可更新的字段")

    # 生效 stats：applied 且自己没策略 → 按来源团队方案算（团队改方案后 stats 仍正确）
    candidate = dict(row)
    candidate.update(updates)
    eff_strategy, eff_rules, _rule_source, _src = _scheme_effective(db, candidate)
    updates["stats_json"] = json.dumps(_compute_stats(eff_strategy, eff_rules), ensure_ascii=False)
    updates["version"] = int(row["version"] or 1) + 1
    updates["updated_at"] = now_ms()
    is_default_requested: bool | None = None
    if payload.get("is_default") is not None:
        is_default_requested = _bool_value(payload.get("is_default"))

    set_parts = [f"{k} = ?" for k in updates]
    vals = list(updates.values())
    with db.transaction() as conn:
        if is_default_requested is True:
            conn.execute(
                "UPDATE font_scheme SET is_default = 0 WHERE team_id = ? AND project_set_id = ? AND fschid != ?",
                (LOCAL_TEAM_ID, psid, fschid),
            )
            set_parts.append("is_default = ?")
            vals.append(1)
        elif is_default_requested is False:
            set_parts.append("is_default = ?")
            vals.append(0)
        conn.execute(
            f"UPDATE font_scheme SET {', '.join(set_parts)} WHERE fschid = ?", (*vals, fschid)
        )
    scheme = _scheme_api(_scheme_by_id(db, fschid, psid), fonts, include_rules=True, db=db)
    return {
        "message": "修改成功",
        "scheme": scheme,
        "strategy_warnings": list(scheme.get("strategy_warnings") or []),
    }


def _set_default_impl(db: Database, fschid: str, project_set_id: str = "") -> dict:
    """设为**该作用域**（团队 / 该项目集）唯一默认；不清另一层的默认（回落关系）。"""
    psid = project_set_id or ""
    _scheme_by_id(db, fschid, psid)
    ts = now_ms()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE font_scheme SET is_default = 0 WHERE team_id = ? AND project_set_id = ? AND fschid != ? AND is_default = 1",
            (LOCAL_TEAM_ID, psid, fschid),
        )
        conn.execute(
            "UPDATE font_scheme SET is_default = 1, updated_at = ? WHERE fschid = ?",
            (ts, fschid),
        )
    scheme = _scheme_api(_scheme_by_id(db, fschid, psid), _fonts_by_id(db), include_rules=False, db=db)
    return {"message": "已设为默认方案", "scheme": scheme}


def _duplicate_scheme_impl(db: Database, fschid: str, payload: dict, project_set_id: str = "") -> dict:
    psid = project_set_id or ""
    source = _scheme_by_id(db, fschid, psid)
    payload = payload if isinstance(payload, dict) else {}
    name = _clip_text(payload.get("name") or f"{source['name']}（副本）", 64)
    if not name:
        raise ApiError(422, "FONT_SCHEME_INVALID", "方案名不能为空", field="name")
    ts = now_ms()
    new_id_ = new_id(PREFIX_FONT_SCHEME)
    origin = {
        "kind": "duplicated",
        "mode": "copied",
        "imported_from": source["fschid"],
    }
    src_strategy, src_rules, _src_kind, _src_row = _scheme_effective(db, source)
    stats = _compute_stats(src_strategy, src_rules)
    is_default = _bool_value(payload.get("is_default"))
    with db.transaction() as conn:
        if is_default:
            conn.execute(
                "UPDATE font_scheme SET is_default = 0 WHERE team_id = ? AND project_set_id = ?",
                (LOCAL_TEAM_ID, psid),
            )
        conn.execute(
            "INSERT INTO font_scheme(fschid, team_id, project_set_id, name, slug, description, target_language, "
            "status, is_default, default_strategy, strategy_json, rules_json, scope_json, origin_json, stats_json, "
            "version, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (
                new_id_, LOCAL_TEAM_ID, psid, name, _clip_text(payload.get("slug"), 64),
                _clip_text(payload.get("description"), 1024),
                source["target_language"] or "", 1 if is_default else 0,
                source["default_strategy"] or "map_by_weight",
                json.dumps(src_strategy or {}, ensure_ascii=False),
                json.dumps(src_rules, ensure_ascii=False),
                source["scope_json"] or "{}",
                json.dumps(origin, ensure_ascii=False),
                json.dumps(stats, ensure_ascii=False),
                ts, ts,
            ),
        )
    scheme = _scheme_api(_scheme_by_id(db, new_id_, psid), _fonts_by_id(db), include_rules=True, db=db)
    return {"message": "复制成功", "scheme": scheme}


def _delete_scheme_impl(db: Database, fschid: str, project_set_id: str = "") -> dict:
    psid = project_set_id or ""
    row = _scheme_by_id(db, fschid, psid)
    count = int(
        db.query_one(
            "SELECT COUNT(*) AS c FROM font_scheme WHERE team_id = ? AND project_set_id = ?",
            (LOCAL_TEAM_ID, psid),
        )["c"]
    )
    if bool(row["is_default"]) and count > 1:
        raise ApiError(
            422,
            "FONT_SCHEME_DEFAULT_DELETE",
            "默认方案不能直接删除，请先把其它方案设为默认",
            id=fschid,
        )
    with db.transaction() as conn:
        conn.execute("DELETE FROM font_scheme WHERE fschid = ?", (fschid,))
    return {"message": "删除成功"}


def _resolve_scheme_impl(
    db: Database,
    fschid: str,
    *,
    dsig: str | None,
    family_key: str | None,
    family: str | None,
    font_id: str | None,
    italic: str | None,
    weight: str | None,
    taxonomy: str | None,
    kana_class: str | None,
    project_set_id: str = "",
) -> dict:
    psid = project_set_id or ""
    row = _scheme_by_id(db, fschid, psid)
    fonts = _fonts_by_id(db)
    family_key_value = family_key
    if not family_key_value and family:
        family_key_value = norm_family(family) or None
    italic_value: bool | None = None
    if italic is not None and italic != "":
        italic_value = str(italic).strip().lower() in ("1", "true", "yes", "on")
    taxonomy_value = None
    if taxonomy not in (None, ""):
        try:
            taxonomy_value = int(taxonomy)
        except (TypeError, ValueError):
            raise ApiError(422, "FONT_INVALID", f"taxonomy 必须是整数：{taxonomy!r}", field="taxonomy") from None
    kana_value = None
    if kana_class not in (None, ""):
        try:
            kana_value = int(kana_class)
        except (TypeError, ValueError):
            raise ApiError(422, "FONT_INVALID", f"kana_class 必须是整数：{kana_class!r}", field="kana_class") from None

    strategy, _rules, _rule_source, _src = _scheme_effective(db, row)
    if strategy:
        resolved = evaluate_strategy(
            strategy,
            fonts,
            font_id=font_id or None,
            family_key=family_key_value,
            italic=italic_value,
            weight=weight or None,
            taxonomy=taxonomy_value,
            kana_class=kana_value,
        )
        target = resolved.get("target")
        resolved["targets"] = [target] if target else []
        resolved["dsig"] = (target or {}).get("dsig") or ""
        resolved["missing_target_count"] = 0
    else:
        resolved = {
            "hit": False,
            "fallback": True,
            "matched_by": "none",
            "match_source": "",
            "target": None,
            "targets": [],
            "dsig": "",
            "missing_target_count": 0,
        }
    return {"scheme": _scheme_api(row, fonts, include_rules=True, db=db), "resolved": resolved}


# ===========================================================================
# 团队字体路由
# ===========================================================================
@router.get("/teams/{team_id}/fonts")
def list_team_fonts(
    team_id: str,
    response: Response,
    q: str | None = Query(default=None),
    word: str | None = Query(default=None),
    dsig: str | None = Query(default=None),
    taxonomy: int | None = Query(default=None),
    kind: str | None = Query(default=None),
    target_language: str | None = Query(default=None),
    group: str | None = Query(default=None),
    scope: str | None = Query(default=None),
    include_retired: bool = Query(default=False),
    page: int = Query(default=1),
    limit: int = Query(default=20),
    db: Database = Depends(get_db),
) -> list[dict]:
    _require_team(team_id)
    return _list_fonts_impl(
        db, response, q=q, word=word, dsig=dsig, taxonomy=taxonomy, kind=kind,
        target_language=target_language, group=group, scope=scope,
        include_retired=include_retired, page=page, limit=limit, with_selection=False,
    )


@router.get("/teams/{team_id}/fonts:recorded")
def team_fonts_recorded(
    team_id: str,
    dsigs: str | None = Query(default=None),
    db: Database = Depends(get_db),
) -> dict:
    return _recorded_impl(db, team_id, dsigs)


def _recorded_impl(db: Database, team_id: str, dsigs: str | None) -> dict:
    _require_team(team_id)
    items: list[str] = []
    for part in (dsigs or "").split(","):
        text = part.strip()
        if text and text not in items:
            items.append(text)
    if not items:
        raise ApiError(422, "FONT_DSIGS_REQUIRED", "dsigs 不能为空", field="dsigs")
    if len(items) > 200:
        raise ApiError(422, "FONT_INVALID", "一次最多查询 200 个字体签名", field="dsigs")
    rows = db.query_all(
        "SELECT dsig FROM font_identity WHERE team_id = ? AND status = 1 AND dsig != ''", (LOCAL_TEAM_ID,)
    )
    present = {row["dsig"] for row in rows if row["dsig"]}
    recorded = [item for item in items if item in present]
    missing = [item for item in items if item not in present]
    return {"recorded": recorded, "missing": missing}


@router.post("/teams/{team_id}/fonts")
def create_team_fonts(
    team_id: str,
    payload: dict[str, Any] = Body(default={}),
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    return _create_fonts_impl(db, payload, project_set=False)


@router.get("/teams/{team_id}/fonts/{fiid}")
def get_team_font(team_id: str, fiid: str, db: Database = Depends(get_db)) -> dict:
    _require_team(team_id)
    font = _font_api(_font_by_id(db, fiid))
    _decorate_kana_pairs(db, [font])
    return {"font": font}


@router.put("/teams/{team_id}/fonts/{fiid}")
def update_team_font(
    team_id: str,
    fiid: str,
    payload: dict[str, Any] = Body(default={}),
    db: Database = Depends(get_db),
    request: Request = None,  # type: ignore[assignment]  # FastAPI 注入
) -> dict:
    _require_team(team_id)
    result = _update_font_impl(db, fiid, payload)
    # task-291：人工改字体元信息 → 若该字体已镜像到服务端则入队即时上推（失败不影响本地结果）
    try:
        from .manual_sync_hooks import font_touched  # noqa: PLC0415

        font = result.get("font") if isinstance(result, dict) else None
        if isinstance(font, dict):
            # 只推「人工改动的字段」白名单（+ 服务端需要的同值元信息）；**不推 script_scope**：
            # 服务端 taxonomy=5 会自动联动 script_scope=1；若我们带上本地旧的 0 会把它覆盖回 0。
            names = {"family", "family_ja", "family_zh", "aliases", "ps_names", "taxonomy", "kana_class", "status",
                     "target_language", "style", "license_note", "source_note", "weights", "italic", "versions"}
            changed = names & set(payload.keys())
            body = {k: font.get(k) for k in changed | {"family"} if font.get(k) is not None}
            font_touched(db, fiid, body, request=request)
    except Exception:  # noqa: BLE001
        pass
    return result


@router.delete("/teams/{team_id}/fonts/{fiid}")
def delete_team_font(team_id: str, fiid: str, db: Database = Depends(get_db)) -> dict:
    _require_team(team_id)
    return _delete_font_impl(db, fiid)


def _set_kana_pair_impl(db: Database, fiid: str, payload: dict) -> dict:
    """task-259：给假名 family 设置/清除「配套汉字字体」（family 级；任意一条字重记录的 fiid 均可）。"""
    row = _font_by_id(db, fiid)
    font = _font_api(row)
    if int(font["kind"]) != KIND_ORIGINAL or not _is_kana_family(font):
        raise ApiError(
            422,
            "FONT_KANA_PAIR_INVALID",
            "只有「假名专用（taxonomy=5）/ script_scope=1」的原文字体才能设置配套汉字字体。",
        )
    kana_key = str(font["family_key"] or "")

    kanji_key = str(payload.get("kanji_family_key") or "").strip()[:255]
    if not kanji_key:
        with db.transaction() as conn:
            conn.execute(
                "DELETE FROM font_kana_pair WHERE team_id = ? AND kana_family_key = ?",
                (LOCAL_TEAM_ID, kana_key),
            )
        return {"message": "已清除配套汉字字体", "kana_pair": None}
    if kanji_key == kana_key:
        raise ApiError(422, "FONT_KANA_PAIR_INVALID", "配套汉字字体不能选假名自己。", field="kanji_family_key")
    kanji_rows = db.query_all(
        "SELECT * FROM font_identity WHERE team_id = ? AND kind = 1 AND family_key = ? AND status = 1",
        (LOCAL_TEAM_ID, kanji_key),
    )
    if not kanji_rows:
        raise ApiError(
            422,
            "FONT_KANA_PAIR_INVALID",
            f"配套汉字字体不存在：{kanji_key}（需先在原文字体库录入该 full_cjk family）。",
            field="kanji_family_key",
        )
    if _is_kana_family(_font_api(kanji_rows[0])):
        raise ApiError(
            422,
            "FONT_KANA_PAIR_INVALID",
            "配套汉字字体不能是假名专用字体（需选 full_cjk 的正文字体 family）。",
            field="kanji_family_key",
        )
    raw_map = payload.get("weight_map") or {}
    if not isinstance(raw_map, dict):
        raise ApiError(422, "FONT_KANA_PAIR_INVALID", "weight_map 必须是对象（如 {\"M\":\"B\"}）。", field="weight_map")
    weight_map: dict[str, str] = {}
    for k, v in raw_map.items():
        ks, vs = str(k).strip().upper(), str(v).strip().upper()
        if ks not in WEIGHT_ORDER or vs not in WEIGHT_ORDER:
            raise ApiError(422, "FONT_KANA_PAIR_INVALID", "weight_map 只能写 L/R/M/B/H。", field="weight_map")
        weight_map[ks] = vs
    note = _clip_text(payload.get("note"), 255)
    ts = now_ms()
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT 1 FROM font_kana_pair WHERE team_id = ? AND kana_family_key = ?",
            (LOCAL_TEAM_ID, kana_key),
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO font_kana_pair(team_id, kana_family_key, kanji_family_key, weight_map_json, note, "
                "source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (LOCAL_TEAM_ID, kana_key, kanji_key, json.dumps(weight_map, ensure_ascii=False), note, 2, ts, ts),
            )
        else:
            conn.execute(
                "UPDATE font_kana_pair SET kanji_family_key = ?, weight_map_json = ?, note = ?, updated_at = ? "
                "WHERE team_id = ? AND kana_family_key = ?",
                (kanji_key, json.dumps(weight_map, ensure_ascii=False), note, ts, LOCAL_TEAM_ID, kana_key),
            )
    pair_row = db.query_one(
        "SELECT * FROM font_kana_pair WHERE team_id = ? AND kana_family_key = ?",
        (LOCAL_TEAM_ID, kana_key),
    )
    return {
        "message": "已保存配套汉字字体",
        "kana_pair": _build_kana_pair_payload(kana_key, pair_row, _font_family_weights(db), _font_family_meta(db)),
    }


@router.put("/teams/{team_id}/fonts/{fiid}/kana-pair")
def set_team_font_kana_pair(
    team_id: str,
    fiid: str,
    payload: dict[str, Any] = Body(default={}),
    db: Database = Depends(get_db),
) -> dict:
    """设置/清除假名 family 的配套汉字字体（`kanji_family_key:""` = 清除 → 缺少汉字字体）。"""
    _require_team(team_id)
    return _set_kana_pair_impl(db, fiid, payload if isinstance(payload, dict) else {})


# ===========================================================================
# 团队方案路由（注意：`:set-default` / `:duplicate` 必须先于 `/{fschid}` 注册）
# ===========================================================================
@router.get("/teams/{team_id}/font-schemes:default")
def team_default_font_scheme(team_id: str, db: Database = Depends(get_db)) -> dict:
    _require_team(team_id)
    return _scheme_default_api(db)


@router.get("/teams/{team_id}/font-schemes")
def list_team_font_schemes(
    team_id: str,
    response: Response,
    q: str | None = Query(default=None),
    status: int | None = Query(default=None),
    target_language: str | None = Query(default=None),
    page: int = Query(default=1),
    limit: int = Query(default=20),
    db: Database = Depends(get_db),
) -> list[dict]:
    _require_team(team_id)
    return _list_schemes_impl(db, response, q=q, status=status, target_language=target_language, page=page, limit=limit)


@router.post("/teams/{team_id}/font-schemes")
def create_team_font_scheme(
    team_id: str,
    payload: dict[str, Any] = Body(default={}),
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    return _create_scheme_impl(db, payload)


@router.post("/teams/{team_id}/font-schemes/{fschid}:set-default")
def set_default_team_font_scheme(team_id: str, fschid: str, db: Database = Depends(get_db)) -> dict:
    _require_team(team_id)
    return _set_default_impl(db, fschid)


@router.post("/teams/{team_id}/font-schemes/{fschid}:duplicate")
def duplicate_team_font_scheme(
    team_id: str,
    fschid: str,
    payload: dict[str, Any] = Body(default={}),
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    return _duplicate_scheme_impl(db, fschid, payload)


@router.get("/teams/{team_id}/font-schemes/{fschid}/resolve")
def resolve_team_font_scheme(
    team_id: str,
    fschid: str,
    dsig: str | None = Query(default=None),
    family_key: str | None = Query(default=None),
    familyKey: str | None = Query(default=None),
    family: str | None = Query(default=None),
    font_id: str | None = Query(default=None),
    fontId: str | None = Query(default=None),
    italic: str | None = Query(default=None),
    weight: str | None = Query(default=None),
    taxonomy: str | None = Query(default=None),
    kana_class: str | None = Query(default=None),
    kanaClass: str | None = Query(default=None),
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    return _resolve_scheme_impl(
        db, fschid,
        dsig=dsig,
        family_key=family_key or familyKey,
        family=family,
        font_id=font_id or fontId,
        italic=italic,
        weight=weight,
        taxonomy=taxonomy,
        kana_class=kana_class or kanaClass,
    )


@router.get("/teams/{team_id}/font-schemes/{fschid}")
def get_team_font_scheme(team_id: str, fschid: str, db: Database = Depends(get_db)) -> dict:
    _require_team(team_id)
    row = _scheme_by_id(db, fschid)
    return {"scheme": _scheme_api(row, _fonts_by_id(db), include_rules=True, db=db)}


@router.put("/teams/{team_id}/font-schemes/{fschid}")
def update_team_font_scheme(
    team_id: str,
    fschid: str,
    payload: dict[str, Any] = Body(default={}),
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    return _update_scheme_impl(db, fschid, payload)


@router.delete("/teams/{team_id}/font-schemes/{fschid}")
def delete_team_font_scheme(team_id: str, fschid: str, db: Database = Depends(get_db)) -> dict:
    _require_team(team_id)
    return _delete_scheme_impl(db, fschid)


# ===========================================================================
# 项目集作用域：字体（团队库 + 勾选；本地回落 team 数据）
# ===========================================================================
def _selection_replace_impl(db: Database, payload: dict) -> dict:
    payload = payload if isinstance(payload, dict) else {}
    kind = _parse_kind(payload.get("kind"), default=KIND_ORIGINAL)
    font_ids_raw = payload.get("font_ids") or []
    if not isinstance(font_ids_raw, list):
        raise ApiError(422, "FONT_INVALID", "font_ids 必须是数组", field="font_ids")
    if len(font_ids_raw) > 500:
        raise ApiError(422, "FONT_INVALID", "一次最多勾选 500 个字体", field="font_ids")
    valid: list[str] = []
    missing: list[str] = []
    for raw in font_ids_raw:
        fid = str(raw).strip()
        if not fid or fid in valid:
            continue
        row = db.query_one("SELECT fiid, kind FROM font_identity WHERE fiid = ? AND team_id = ?", (fid, LOCAL_TEAM_ID))
        if row is None or int(row["kind"]) != kind:
            missing.append(fid)
            continue
        valid.append(fid)
    state = _selection_state(db)
    previous = _selected_ids(db, kind, state)
    prev_set = set(previous) if previous is not None else set(_all_ids_for_kind(db, kind))
    new_set = set(valid)
    state[str(kind)] = valid
    _save_selection(db, state)
    return {
        "message": "已保存勾选",
        "kind": kind,
        "kind_name": KIND_LABELS.get(kind, "unknown"),
        "selected": len(valid),
        "added": len(new_set - prev_set),
        "removed": len(prev_set - new_set),
        "missing": missing,
        "font_ids": valid,
    }


def _selection_toggle_impl(db: Database, fiid: str, payload: dict) -> dict:
    row = _font_by_id(db, fiid)
    kind = int(row["kind"])
    state = _selection_state(db)
    previous = _selected_ids(db, kind, state)
    current = set(previous) if previous is not None else set(_all_ids_for_kind(db, kind))
    wanted = _bool_value(payload.get("selected"), True) if isinstance(payload, dict) else True
    if wanted:
        current.add(fiid)
    else:
        current.discard(fiid)
    state[str(kind)] = sorted(current)
    _save_selection(db, state)
    font = _font_api(row)
    font["selected"] = wanted
    return {
        "message": "已保存勾选" if wanted else "已取消勾选",
        "selected": wanted,
        "font": font,
    }


def _selection_deselect_impl(db: Database, fiid: str) -> dict:
    row = _font_by_id(db, fiid)
    kind = int(row["kind"])
    state = _selection_state(db)
    previous = _selected_ids(db, kind, state)
    current = set(previous) if previous is not None else set(_all_ids_for_kind(db, kind))
    current.discard(fiid)
    state[str(kind)] = sorted(current)
    _save_selection(db, state)
    return {"message": "已取消勾选", "selected": False}


@router.get("/teams/{team_id}/project-sets/{project_set_id}/fonts")
def list_project_set_fonts(
    team_id: str,
    project_set_id: str,
    response: Response,
    q: str | None = Query(default=None),
    word: str | None = Query(default=None),
    dsig: str | None = Query(default=None),
    taxonomy: int | None = Query(default=None),
    kind: str | None = Query(default=None),
    target_language: str | None = Query(default=None),
    group: str | None = Query(default=None),
    scope: str | None = Query(default=None),
    include_retired: bool = Query(default=False),
    page: int = Query(default=1),
    limit: int = Query(default=20),
    db: Database = Depends(get_db),
) -> list[dict]:
    _require_team(team_id)
    _require_project_set(project_set_id)
    return _list_fonts_impl(
        db, response, q=q, word=word, dsig=dsig, taxonomy=taxonomy, kind=kind,
        target_language=target_language, group=group, scope=scope,
        include_retired=include_retired, page=page, limit=limit, with_selection=True,
    )


@router.get("/teams/{team_id}/project-sets/{project_set_id}/fonts:recorded")
def project_set_fonts_recorded(
    team_id: str,
    project_set_id: str,
    dsigs: str | None = Query(default=None),
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    _require_project_set(project_set_id)
    return _recorded_impl(db, team_id, dsigs)


@router.post("/teams/{team_id}/project-sets/{project_set_id}/fonts")
def create_project_set_fonts(
    team_id: str,
    project_set_id: str,
    payload: dict[str, Any] = Body(default={}),
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    _require_project_set(project_set_id)
    payload = payload if isinstance(payload, dict) else {}
    if "font_ids" in payload and "fonts" not in payload and "clone_from" not in payload:
        return _selection_replace_impl(db, payload)
    return _create_fonts_impl(db, payload, project_set=True)


@router.put("/teams/{team_id}/project-sets/{project_set_id}/fonts/{fiid}")
def toggle_project_set_font(
    team_id: str,
    project_set_id: str,
    fiid: str,
    payload: dict[str, Any] = Body(default={}),
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    _require_project_set(project_set_id)
    return _selection_toggle_impl(db, fiid, payload)


@router.delete("/teams/{team_id}/project-sets/{project_set_id}/fonts/{fiid}")
def deselect_project_set_font(
    team_id: str,
    project_set_id: str,
    fiid: str,
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    _require_project_set(project_set_id)
    return _selection_deselect_impl(db, fiid)


# ===========================================================================
# 项目集作用域：方案（同团队级同一份数据；回落）
# ===========================================================================
@router.get("/teams/{team_id}/project-sets/{project_set_id}/font-schemes:default")
def project_set_default_font_scheme(
    team_id: str,
    project_set_id: str,
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    _require_project_set(project_set_id)
    return _scheme_default_api(db, project_set_id=project_set_id)


@router.get("/teams/{team_id}/project-sets/{project_set_id}/font-schemes")
def list_project_set_font_schemes(
    team_id: str,
    project_set_id: str,
    response: Response,
    q: str | None = Query(default=None),
    status: int | None = Query(default=None),
    target_language: str | None = Query(default=None),
    page: int = Query(default=1),
    limit: int = Query(default=20),
    db: Database = Depends(get_db),
) -> list[dict]:
    _require_team(team_id)
    _require_project_set(project_set_id)
    return _list_schemes_impl(db, response, q=q, status=status, target_language=target_language, page=page, limit=limit, project_set_id=project_set_id)


@router.post("/teams/{team_id}/project-sets/{project_set_id}/font-schemes")
def create_project_set_font_scheme(
    team_id: str,
    project_set_id: str,
    payload: dict[str, Any] = Body(default={}),
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    _require_project_set(project_set_id)
    return _create_scheme_impl(db, payload, project_set_id=project_set_id)


@router.post("/teams/{team_id}/project-sets/{project_set_id}/font-schemes/{fschid}:set-default")
def set_default_project_set_font_scheme(
    team_id: str,
    project_set_id: str,
    fschid: str,
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    _require_project_set(project_set_id)
    return _set_default_impl(db, fschid, project_set_id=project_set_id)


@router.post("/teams/{team_id}/project-sets/{project_set_id}/font-schemes/{fschid}:duplicate")
def duplicate_project_set_font_scheme(
    team_id: str,
    project_set_id: str,
    fschid: str,
    payload: dict[str, Any] = Body(default={}),
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    _require_project_set(project_set_id)
    return _duplicate_scheme_impl(db, fschid, payload, project_set_id=project_set_id)


@router.get("/teams/{team_id}/project-sets/{project_set_id}/font-schemes/{fschid}/resolve")
def resolve_project_set_font_scheme(
    team_id: str,
    project_set_id: str,
    fschid: str,
    dsig: str | None = Query(default=None),
    family_key: str | None = Query(default=None),
    familyKey: str | None = Query(default=None),
    family: str | None = Query(default=None),
    font_id: str | None = Query(default=None),
    fontId: str | None = Query(default=None),
    italic: str | None = Query(default=None),
    weight: str | None = Query(default=None),
    taxonomy: str | None = Query(default=None),
    kana_class: str | None = Query(default=None),
    kanaClass: str | None = Query(default=None),
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    _require_project_set(project_set_id)
    return _resolve_scheme_impl(
        db, fschid,
        dsig=dsig,
        family_key=family_key or familyKey,
        family=family,
        font_id=font_id or fontId,
        italic=italic,
        weight=weight,
        taxonomy=taxonomy,
        kana_class=kana_class or kanaClass,
        project_set_id=project_set_id,
    )


@router.get("/teams/{team_id}/project-sets/{project_set_id}/font-schemes/{fschid}")
def get_project_set_font_scheme(
    team_id: str,
    project_set_id: str,
    fschid: str,
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    _require_project_set(project_set_id)
    row = _scheme_by_id(db, fschid, project_set_id)
    return {"scheme": _scheme_api(row, _fonts_by_id(db), include_rules=True, db=db)}


@router.put("/teams/{team_id}/project-sets/{project_set_id}/font-schemes/{fschid}")
def update_project_set_font_scheme(
    team_id: str,
    project_set_id: str,
    fschid: str,
    payload: dict[str, Any] = Body(default={}),
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    _require_project_set(project_set_id)
    return _update_scheme_impl(db, fschid, payload, project_set_id=project_set_id)


@router.delete("/teams/{team_id}/project-sets/{project_set_id}/font-schemes/{fschid}")
def delete_project_set_font_scheme(
    team_id: str,
    project_set_id: str,
    fschid: str,
    db: Database = Depends(get_db),
) -> dict:
    _require_team(team_id)
    _require_project_set(project_set_id)
    return _delete_scheme_impl(db, fschid, project_set_id=project_set_id)


# ===========================================================================
# 字体目录设置（本地新增；存 workspace_meta.font_directory）
# ===========================================================================
@router.get("/client/font-directory")
def get_font_directory(request: Request, db: Database = Depends(get_db)) -> dict:
    return _font_directory_state(db, request)


@router.put("/client/font-directory")
def put_font_directory(
    request: Request,
    payload: dict[str, Any] = Body(default={}),
    db: Database = Depends(get_db),
) -> dict:
    """保存字体目录设置（task-192 三地址 + task-262 多替换路径 / 语言预设 / include_subfolders）。

    - **只改传入的字段**（没传的保留）；
    - 旧字段：`all_path?` / `original_path?` / `replacement_path?`；空串/null = 恢复默认；`{path}` ≡ `all_path`；
    - 新字段：`replacement_paths: [{language:"en"|"ko"|"ja"|"zh-CN"|"zh-TW"|"zh", path, include_subfolders?}]`
      （传了整体替换；与旧 `replacement_path` 互斥、优先）；空列表 = 回到跟随全部地址；
    - `include_subfolders: {all?, original?, replacement?}`（bool，默认 true；也接受顶层 `<scope>_include_subfolders` / 单个 bool 全设）；
      每条 replacement_paths 自带 `include_subfolders`（默认 true，旧配置缺省 = true 递归）。
    - 非空路径：展开 `~`/环境变量（相对 data-dir）→ 不存在自动 `makedirs` → 可写探测（默认系统/用户字体目录只读允许）；
    - 错误带 `field` / `scope`（供前端标出出错地址框）。
    """
    data_dir = _data_dir(request)
    payload = payload if isinstance(payload, dict) else {}
    if "all_path" not in payload and "path" in payload:
        payload = {**payload, "all_path": payload.get("path")}
    has_replacement_paths = "replacement_paths" in payload or "replacementPaths" in payload
    inc_payload = payload.get("include_subfolders")
    has_inc = isinstance(inc_payload, (dict, bool)) or any(
        key in payload
        for key in ("all_include_subfolders", "original_include_subfolders", "replacement_include_subfolders")
    )
    field_scopes: list[tuple[str, str]] = [("all_path", "all"), ("original_path", "original")]
    if not has_replacement_paths:
        field_scopes.append(("replacement_path", "replacement"))
    present = [(field, scope) for field, scope in field_scopes if field in payload]
    if not present and not has_replacement_paths and not has_inc:
        # 只改传入的字段：一个都没传 → 不改任何设置，返回当前状态（200）
        return _font_directory_state(db, request)

    cfg = _load_font_directory_config(db)
    paths = _font_directory_paths(db, request)
    system_dir = paths["system"]
    all_effective = paths["all"]
    system_norm = os.path.normcase(os.path.abspath(system_dir))
    readonly_allowed_norms = {
        os.path.normcase(os.path.abspath(root))
        for root in [system_dir, *paths["default_roots"]]
        if root
    }

    for field, scope in present:
        try:
            raw = payload.get(field)
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                # 该层恢复默认：all → 系统字体目录；original/replacement → 跟随全部地址
                cfg[scope] = ""
                if scope == "all":
                    all_effective = system_dir
                continue
            if not isinstance(raw, str):
                raise ApiError(422, "FONT_DIRECTORY_INVALID", f"{field} 必须是字符串", path=raw)
            text = raw.strip()
            absolute = _expand_font_directory_text(text, data_dir)
            is_system_dir = os.path.normcase(os.path.abspath(absolute)) == system_norm
            is_readonly_allowed = os.path.normcase(os.path.abspath(absolute)) in readonly_allowed_norms
            if scope == "all":
                if is_system_dir:
                    cfg["all"] = ""
                    all_effective = system_dir
                    continue
                absolute = _resolve_custom_font_directory(absolute)
                cfg["all"] = absolute
                all_effective = absolute
                continue
            if os.path.normcase(os.path.abspath(absolute)) == os.path.normcase(os.path.abspath(all_effective)):
                cfg[scope] = ""
                continue
            if not is_readonly_allowed:
                absolute = _resolve_custom_font_directory(absolute)
            cfg[scope] = absolute
        except ApiError as error:
            error.extra.setdefault("field", field)
            error.extra.setdefault("scope", scope)
            raise

    # task-262：多条替换字体路径（语言预设 + 是否包含子文件夹）——整体替换
    if has_replacement_paths:
        raw_list = payload.get("replacement_paths") if "replacement_paths" in payload else payload.get("replacementPaths")
        if raw_list is None:
            raw_list = []
        if not isinstance(raw_list, list):
            raise ApiError(422, "FONT_DIRECTORY_INVALID", "replacement_paths 必须是数组", field="replacement_paths", scope="replacement")
        if len(raw_list) > _FONT_DIRECTORY_MAX_REPLACEMENT_PATHS:
            raise ApiError(
                422,
                "FONT_DIRECTORY_INVALID",
                f"替换字体路径最多 {_FONT_DIRECTORY_MAX_REPLACEMENT_PATHS} 条",
                field="replacement_paths",
                scope="replacement",
            )
        entries_out: list[dict[str, Any]] = []
        for index, item in enumerate(raw_list):
            if not isinstance(item, dict):
                raise ApiError(422, "FONT_DIRECTORY_INVALID", f"replacement_paths[{index}] 必须是对象", field="replacement_paths", scope="replacement")
            language = _normalize_directory_language(item.get("language"))
            if not language:
                raise ApiError(
                    422,
                    "FONT_DIRECTORY_INVALID",
                    f"replacement_paths[{index}].language 不合法（en/ko/ja/zh-CN/zh-TW/zh）",
                    field="replacement_paths",
                    scope="replacement",
                )
            raw_path = item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise ApiError(
                    422,
                    "FONT_DIRECTORY_INVALID",
                    f"replacement_paths[{index}].path 不能为空",
                    field="replacement_paths",
                    scope="replacement",
                )
            try:
                absolute = _expand_font_directory_text(raw_path.strip(), data_dir)
                is_readonly_allowed = os.path.normcase(os.path.abspath(absolute)) in readonly_allowed_norms
                if not is_readonly_allowed:
                    absolute = _resolve_custom_font_directory(absolute)
            except ApiError as error:
                error.extra.setdefault("field", "replacement_paths")
                error.extra.setdefault("scope", "replacement")
                error.extra.setdefault("index", index)
                raise
            include_flag = _bool_value(item.get("include_subfolders", item.get("includeSubfolders")), True)
            entries_out.append({"language": language, "path": absolute, "include_subfolders": include_flag})
        cfg["replacement_paths"] = entries_out
        cfg["replacement"] = ""

    # task-262：include_subfolders（默认 true；只改传入的 scope）
    if has_inc:
        if isinstance(inc_payload, bool):
            for scope in ("all", "original", "replacement"):
                cfg["include_subfolders"][scope] = inc_payload
        elif isinstance(inc_payload, dict):
            for scope in ("all", "original", "replacement"):
                if scope in inc_payload and inc_payload[scope] is not None:
                    cfg["include_subfolders"][scope] = _bool_value(inc_payload[scope], True)
        for scope in ("all", "original", "replacement"):
            key = f"{scope}_include_subfolders"
            if key in payload:
                cfg["include_subfolders"][scope] = _bool_value(payload[key], True)

    # 旧单路径 `replacement_path` 写入 → 清掉多条替换路径（回到旧单路径语义）
    if not has_replacement_paths and "replacement_path" in payload:
        cfg["replacement_paths"] = []

    # 全部地址变化后：原/替换（旧单路径/跟随模式）若恰好等于新的「全部地址」→ 归为跟随全部
    if not cfg["replacement_paths"]:
        for scope in ("original", "replacement"):
            if cfg[scope] and os.path.normcase(os.path.abspath(cfg[scope])) == os.path.normcase(
                os.path.abspath(all_effective)
            ):
                cfg[scope] = ""

    _save_font_directory_config(db, cfg)
    if not cfg["all"]:
        try:
            os.makedirs(system_dir, exist_ok=True)
        except OSError:
            pass
    any_custom = bool(
        cfg["all"] or cfg["original"] or cfg["replacement"] or cfg["replacement_paths"]
    )
    message = "字体目录已保存" if any_custom else "已恢复默认字体目录"
    return _font_directory_state(db, request, message=message)


# ===========================================================================
# B-64 客户端字体目录字体文件 API（task-176：嵌字译文清单「按所选字体显示」）
# ===========================================================================
# 用户 21:0x 确认 B-64：嵌字模式「译文清单」里用该框所选字体（原文字体 / 备选替换字体）
# 渲染；前端需要 FontFace 加载**本地字体目录里的字体文件** → 后端提供：
#   * GET /local/v1/client/font-directory/fonts           列目录内字体（fontTools 读 name 表，进程内缓存）
#   * GET /local/v1/client/font-directory/fonts/file?file= 安全返回字体字节（只限目录内字体）
# 仅客户端（网页版 /v1 无此接口）；不改字体目录设置接口本身。
FONT_FILE_MEDIA_TYPES: dict[str, str] = {
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".ttc": "font/collection",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}
#: 大目录护栏：单次扫描最多解析多少个候选字体文件 / 最多耗时多少秒（超出 → truncated）
FONT_SCAN_MAX_FILES = 2000
FONT_SCAN_TIME_BUDGET_S = 20.0

#: 进程内字体元数据缓存：key = normcase(绝对路径)；value = {size, mtime_ns, font|None, error|None}
#: 按 (size, mtime_ns) 失效；`?refresh=1` 强制全部重新解析。
_FONT_META_CACHE: dict[str, dict[str, Any]] = {}
#: task-283：导入分析结果缓存 —— 按 (size, mtime_ns) 的文件内容键存「cmap 分析」（字体文件很大且 180+，
#: 导入时只按 PS 名/家族名命中到的 **对应文件** 读 cmap；不在缓存里就现读并缓存，文件变了自动重算）
_FONT_SCRIPT_CACHE: dict[str, dict[str, Any]] = {}


def _font_analysis_candidates(db: Database | None = None) -> list[tuple[str, dict[str, Any]]]:
    """当前生效字体目录（原文 + 替换；DB 可用时读用户的目录设置，否则默认目录）的扫描条目。"""
    roots: list[str] = []
    if db is not None:
        try:
            paths = _font_directory_paths(db, None)  # type: ignore[arg-type]
            for key in ("original_roots", "replacement_roots"):
                for root in paths.get(key) or []:
                    if root and root not in roots:
                        roots.append(str(root))
        except Exception:  # noqa: BLE001 - 无配置/无请求 → 退回默认目录
            roots = []
    if not roots:
        roots = list(_default_font_roots())
    out: list[tuple[str, dict[str, Any]]] = []
    for root in roots:
        part = _scan_font_directory(root, refresh=False)
        for entry in part.get("fonts") or []:
            rel = str(entry.get("file") or "")
            if rel:
                out.append((os.path.join(root, rel.replace("/", os.sep)), entry))
    return out


def _norm_name_key(value: Any) -> str:
    return re.sub(r"[^0-9a-z]+", "", str(value or "").casefold())


def _file_script_analysis(path: str) -> dict[str, Any]:
    """读字体文件的 cmap（按 size/mtime_ns 缓存）→ 分类分析。"""
    empty = {"kind": "unknown", "source": "none", "kana_glyphs": 0, "kanji_glyphs": 0}
    try:
        stat = os.stat(path)
    except OSError:
        return dict(empty)
    cached = _FONT_SCRIPT_CACHE.get(path)
    if cached is not None and cached.get("size") == stat.st_size and cached.get("mtime_ns") == stat.st_mtime_ns:
        return dict(cached["script"])
    from ..fonts import script_classify

    script = script_classify.analyze_font_file(path)
    result = {
        "kind": script.get("kind", "unknown"),
        "source": script.get("source", "none"),
        "kana_glyphs": int(script.get("kana_glyphs") or 0),
        "kanji_glyphs": int(script.get("kanji_glyphs") or 0),
    }
    _FONT_SCRIPT_CACHE[path] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "script": result}
    return dict(result)


def _find_analysis_entry(
    candidates: list[tuple[str, dict[str, Any]]], *, ps_names: list[str], families: list[str]
) -> tuple[str, dict[str, Any]] | None:
    """按 PS 名优先 → 家族名（忽略大小写/空格/标点）找对应字体文件条目。"""
    ps_wanted = {_norm_name_key(x) for x in ps_names if _norm_name_key(x)}
    fam_wanted = {_norm_name_key(x) for x in families if _norm_name_key(x)}
    if ps_wanted:
        for path, entry in candidates:
            if ps_wanted & {_norm_name_key(x) for x in entry.get("ps_names") or []}:
                return path, entry
    if fam_wanted:
        for path, entry in candidates:
            names = list(entry.get("family_names") or []) + list(entry.get("full_names") or [])
            if fam_wanted & {_norm_name_key(x) for x in names}:
                return path, entry
    return None


def _import_script_analysis(
    fields: dict[str, Any],
    *,
    db: Database | None = None,
    candidates: list[tuple[str, dict[str, Any]]] | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """task-283：导入一条字体时，尝试用字体文件 cmap 分析（找不到文件 → unknown，仅保留名字线索）。

    task-284：与网页端同口径 —— 优先用调用方 payload 里的脚本码点计数
    （``script_glyphs: {kana, kanji}`` / ``script_analysis`` / camelCase 别名，浏览器读 cmap 得），
    有计数就按阈值重算 kind；没给/不合法再退回本机字体目录扫描（客户端独有）。
    """
    from ..fonts import script_classify

    names = [fields.get("family"), fields.get("family_ja"), fields.get("family_zh")]
    hint = script_classify.name_kana_hint(*names, fields.get("ps_names"), fields.get("aliases"))
    payload_analysis = script_classify.analyze_script_payload(
        payload or {}, family_names=names, name_records=fields.get("name_records") or ()
    )
    if payload_analysis.get("kind") in ("kana_only", "body"):
        return payload_analysis
    entries = candidates if candidates is not None else _font_analysis_candidates(db)
    found = _find_analysis_entry(entries, ps_names=list(fields.get("ps_names") or []), families=[str(x) for x in names if x])
    if found is None:
        return {"kind": "unknown", "source": "none", "kana_glyphs": 0, "kanji_glyphs": 0, "name_hint": hint}
    path, entry = found
    entry_script = entry.get("script") or {}
    script: dict[str, Any] = dict(entry_script) if entry_script.get("kind") in ("kana_only", "body") else {}
    if not script:
        script = _file_script_analysis(path)
    return {
        "kind": script.get("kind", "unknown"),
        "source": script.get("source", "none"),
        "kana_glyphs": int(script.get("kana_glyphs") or 0),
        "kanji_glyphs": int(script.get("kanji_glyphs") or 0),
        "name_hint": hint,
    }


def _font_directory_roots(
    paths: dict[str, Any], kind: int | None
) -> list[tuple[int, str]]:
    """扫描 / 文件查找用 `(kind, 生效目录)` 列表（task-192 + B-64 默认多 root）。

    - `kind=1` → 原文字体文件夹的**全部**生效 root（按顺序）；`kind=2` → 替换字体文件夹的全部 root；
    - `kind=None` → 原文 root 列表 + 替换 root 列表；两边 root 列表相同（都跟随全部 / 同路径）→ 只列一份。

    文件查找顺序 = 返回顺序：同相对路径同名时，先命中的 root 生效（与 `/fonts` 列表的按序去重一致）。
    """
    original = list(paths.get("original_roots") or [paths["original"]])
    replacement = list(paths.get("replacement_roots") or [paths["replacement"]])
    if kind == KIND_ORIGINAL:
        return [(KIND_ORIGINAL, root) for root in original]
    if kind == KIND_REPLACEMENT:
        return [(KIND_REPLACEMENT, root) for root in replacement]
    if _same_root_list(original, replacement):
        return [(KIND_ORIGINAL, root) for root in original]
    return [(KIND_ORIGINAL, root) for root in original] + [
        (KIND_REPLACEMENT, root) for root in replacement
    ]


def _same_root_list(left: list[str], right: list[str]) -> bool:
    """两个 root 列表是否按序等价（Windows 路径大小写不敏感）。"""
    if len(left) != len(right):
        return False
    return all(
        os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
        for a, b in zip(left, right)
    )


def _root_state(
    kind: int,
    root: str,
    part: dict[str, Any],
    *,
    language: str = "",
    include_subfolders: bool = True,
) -> dict[str, Any]:
    """`roots[]` 里单个 root 的摘要（目录、存在、该 root 的字体数、语言、是否含子文件夹）。"""
    data = {
        "kind": kind,
        "directory": root,
        "exists": bool(part.get("exists")),
        "count": int(part.get("count") or 0),
        "include_subfolders": bool(include_subfolders),
    }
    if language:
        data["language"] = language
        data["language_label"] = _FONT_DIRECTORY_LANGUAGE_LABELS.get(language, language)
    return data


def _is_within_dir(directory_real: str, target: str) -> bool:
    """`target`（realpath 后）是否位于 `directory_real` 内（Windows 大小写不敏感）。"""
    try:
        base = os.path.normcase(os.path.realpath(directory_real))
        path = os.path.normcase(os.path.realpath(target))
        return os.path.commonpath([base, path]) == base
    except (ValueError, OSError):
        return False


def _font_name_values(font: Any, name_ids: tuple[int, ...]) -> list[str]:
    """读 name 表里指定 nameID 的全部名字（多平台/多语言，去重保序）。"""
    out: list[str] = []
    try:
        name_table = font["name"]
    except Exception:  # noqa: BLE001 - 无 name 表
        return out
    records = getattr(name_table, "names", None) or []
    for nid in name_ids:
        for record in records:
            if getattr(record, "nameID", None) != nid:
                continue
            text = ""
            try:
                text = str(record.toUnicode() or "")
            except Exception:  # noqa: BLE001 - 编码坏了跳过这一条
                try:
                    text = str(getattr(record, "string", b"").decode("utf-8", "ignore"))
                except Exception:  # noqa: BLE001
                    text = ""
            text = text.replace("\x00", "").strip()
            if text and text not in out:
                out.append(text)
    return out


def _cmap_script(font: Any) -> dict[str, Any]:
    """task-283：从 TTFont 的 Unicode cmap 统计假名 / 汉字覆盖 → 分类分析（不抛异常）。"""
    from ..fonts import script_classify

    try:
        cmap_table = font["cmap"]
        tables = list(getattr(cmap_table, "tables", None) or ())
    except Exception:  # noqa: BLE001 - 没有 cmap 表（坏字体）
        return {"kind": "unknown", "source": "none", "kana_glyphs": 0, "kanji_glyphs": 0}
    codes: set[int] = set()
    for table in tables:
        try:
            is_unicode = bool(table.isUnicode())
        except Exception:  # noqa: BLE001
            is_unicode = False
        if not is_unicode:
            continue
        cmap = getattr(table, "cmap", None) or {}
        codes.update(int(code) for code in cmap.keys() if isinstance(code, int))
    if not codes:
        return {"kind": "unknown", "source": "none", "kana_glyphs": 0, "kanji_glyphs": 0}
    return script_classify.classify_cmap_codepoints(codes)


def _font_meta(font: Any) -> dict[str, Any]:
    """从 TTFont 提取前端匹配需要的元信息：family(1/16/21) / full(4) / PS(6) / weight / italic。

    task-283：外加 ``script``（cmap 覆盖统计 → 假名专用/正文 建议）。
    """
    weight: int | None = None
    try:
        raw_weight = getattr(font["OS/2"], "usWeightClass", None)
        if raw_weight is not None:
            number = int(raw_weight)
            if 1 <= number <= 1000:
                weight = number
    except Exception:  # noqa: BLE001
        weight = None
    italic = False
    try:
        if int(getattr(font["head"], "macStyle", 0) or 0) & 0x02:
            italic = True
    except Exception:  # noqa: BLE001
        pass
    try:
        if int(getattr(font["OS/2"], "fsSelection", 0) or 0) & 0x01:
            italic = True
    except Exception:  # noqa: BLE001
        pass
    try:
        if abs(float(getattr(font["post"], "italicAngle", 0) or 0)) > 0.0001:
            italic = True
    except Exception:  # noqa: BLE001
        pass
    return {
        "family_names": _font_name_values(font, (1, 16, 21)),
        "full_names": _font_name_values(font, (4,)),
        "ps_names": _font_name_values(font, (6,)),
        "weight": weight,
        "italic": bool(italic),
        "script": _cmap_script(font),
    }


def _merge_cmap_scripts(scripts: list[dict[str, Any]]) -> dict[str, Any]:
    """TTC 多面合并：假名/汉字计数相加后再判定（任一面有成体系汉字 → body）。"""
    from ..fonts import script_classify

    kana = sum(int(s.get("kana_glyphs") or 0) for s in scripts if s.get("kind") in ("kana_only", "body"))
    kanji = sum(int(s.get("kanji_glyphs") or 0) for s in scripts if s.get("kind") in ("kana_only", "body"))
    if not scripts:
        return {"kind": "unknown", "source": "none", "kana_glyphs": 0, "kanji_glyphs": 0}
    # 计数是「每面的不同码点数」之和；按同一阈值再判一次
    if kanji == 0 and kana >= script_classify.KANA_MIN_GLYPHS:
        return {"kind": "kana_only", "source": "cmap", "kana_glyphs": kana, "kanji_glyphs": kanji}
    if kanji >= script_classify.BODY_MIN_KANJI:
        return {"kind": "body", "source": "cmap", "kana_glyphs": kana, "kanji_glyphs": kanji}
    return {"kind": "unknown", "source": "none", "kana_glyphs": kana, "kanji_glyphs": kanji}


def _parse_font_file(path: str, ext: str) -> dict[str, Any]:
    """用 fontTools 解析一个字体文件（`ext` 小写含点）。ttc → 所有子字体的 names 取并集。"""
    from fontTools.ttLib import TTCollection, TTFont  # 延迟 import：fontTools 仅扫描时用到

    if ext == ".ttc":
        collection = TTCollection(path, lazy=True)
        try:
            fonts = list(collection.fonts or [])
            if not fonts:
                raise ValueError("TTC 内没有任何字体")
            merged: dict[str, Any] = {
                "family_names": [],
                "full_names": [],
                "ps_names": [],
                "weight": None,
                "italic": False,
                "script": {"kind": "unknown", "source": "none", "kana_glyphs": 0, "kanji_glyphs": 0},
            }
            scripts: list[dict[str, Any]] = []
            for font in fonts:
                meta = _font_meta(font)
                scripts.append(dict(meta.get("script") or {}))
                for key in ("family_names", "full_names", "ps_names"):
                    for name in meta[key]:
                        if name not in merged[key]:
                            merged[key].append(name)
                if merged["weight"] is None and meta["weight"] is not None:
                    merged["weight"] = meta["weight"]
                merged["italic"] = bool(merged["italic"] or meta["italic"])
            merged["script"] = _merge_cmap_scripts(scripts)
            return merged
        finally:
            try:
                collection.close()
            except Exception:  # noqa: BLE001
                pass

    font = TTFont(path, lazy=True)
    try:
        return _font_meta(font)
    finally:
        try:
            font.close()
        except Exception:  # noqa: BLE001
            pass


def _scan_font_directory(directory: str, *, refresh: bool = False, include_subfolders: bool = True) -> dict[str, Any]:
    """递归扫描字体目录（ttf/otf/ttc/woff/woff2；大小写不敏感）→ 字体元信息列表。

    * `file` = 相对目录的 posix 路径（`子目录/x.otf`）；按 `file` 忽略大小写升序；
    * 坏文件/越界符号链接 → `skipped[]`（不 500）；
    * 护栏：`FONT_SCAN_MAX_FILES` 个候选、`FONT_SCAN_TIME_BUDGET_S` 秒 → `truncated=true`；
    * 进程内缓存按 (size, mtime_ns)，`refresh=true` 强制重解析；
    * 目录不存在 → 200 + `exists:false, count:0, fonts:[]`（不报错）。
    """
    started = time.monotonic()
    result: dict[str, Any] = {
        "directory": directory,
        "exists": False,
        "count": 0,
        "fonts": [],
        "skipped": [],
        "truncated": False,
        "truncated_reason": None,
        "total_candidates": 0,
        "scanned": 0,
        "max_files": int(FONT_SCAN_MAX_FILES),
        "cached": False,
        "parsed": 0,
        "elapsed_ms": 0,
    }
    if not os.path.isdir(directory):
        result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return result
    result["exists"] = True
    result["include_subfolders"] = bool(include_subfolders)
    directory_real = os.path.realpath(directory)

    candidates: list[tuple[str, str, str]] = []
    try:
        if include_subfolders:
            for root, dirs, files in os.walk(directory, topdown=True, followlinks=False):
                dirs.sort()
                files.sort()
                for filename in files:
                    ext = os.path.splitext(filename)[1].lower()
                    if ext not in FONT_FILE_MEDIA_TYPES:
                        continue
                    full = os.path.join(root, filename)
                    rel = os.path.relpath(full, directory).replace(os.sep, "/")
                    candidates.append((rel, full, ext))
        else:
            # task-262：不勾「包含子文件夹」→ 只扫该目录第一层（不递归）
            for filename in sorted(os.listdir(directory)):
                full = os.path.join(directory, filename)
                if not os.path.isfile(full):
                    continue
                ext = os.path.splitext(filename)[1].lower()
                if ext not in FONT_FILE_MEDIA_TYPES:
                    continue
                candidates.append((filename, full, ext))
    except OSError as error:
        result["skipped"].append({"file": "", "reason": f"目录读取失败：{error}"})
        result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        return result
    candidates.sort(key=lambda item: item[0].casefold())
    result["total_candidates"] = len(candidates)

    selected = candidates[: int(FONT_SCAN_MAX_FILES)]
    if len(candidates) > len(selected):
        result["truncated"] = True
        result["truncated_reason"] = "max_files"

    fonts: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    parsed = 0
    processed = 0
    for rel, full, ext in selected:
        if time.monotonic() - started > float(FONT_SCAN_TIME_BUDGET_S):
            result["truncated"] = True
            result["truncated_reason"] = result["truncated_reason"] or "time_budget"
            break
        processed += 1
        try:
            if not _is_within_dir(directory_real, full):
                skipped.append({"file": rel, "reason": "符号链接指向字体目录之外，已跳过"})
                continue
            stat = os.stat(full)
        except OSError as error:
            skipped.append({"file": rel, "reason": f"无法读取文件信息：{error}"})
            continue
        cache_key = os.path.normcase(os.path.abspath(full))
        cached = _FONT_META_CACHE.get(cache_key)
        if (
            not refresh
            and cached is not None
            and cached.get("size") == stat.st_size
            and cached.get("mtime_ns") == stat.st_mtime_ns
        ):
            if cached.get("font") is not None:
                entry = dict(cached["font"])
                entry["file"] = rel
                entry["size"] = stat.st_size
                entry["mtime"] = int(stat.st_mtime)
                fonts.append(entry)
            elif cached.get("error"):
                skipped.append({"file": rel, "reason": str(cached["error"])})
            continue
        parsed += 1
        try:
            meta = _parse_font_file(full, ext)
            entry = {
                "file": rel,
                "size": int(stat.st_size),
                "mtime": int(stat.st_mtime),
                "family_names": list(meta.get("family_names") or []),
                "full_names": list(meta.get("full_names") or []),
                "ps_names": list(meta.get("ps_names") or []),
                "weight": meta.get("weight"),
                "italic": bool(meta.get("italic")),
                # task-283：cmap 覆盖统计（假名/汉字数 + 判定建议；仅数字，不含字体字节）
                "script": dict(meta.get("script") or {"kind": "unknown", "source": "none", "kana_glyphs": 0, "kanji_glyphs": 0}),
            }
            _FONT_META_CACHE[cache_key] = {
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "font": entry,
                "error": None,
            }
            fonts.append(entry)
        except Exception as error:  # noqa: BLE001 - 坏字体不拖垮整个扫描
            reason = f"{type(error).__name__}: {error}"[:300]
            _FONT_META_CACHE[cache_key] = {
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "font": None,
                "error": reason,
            }
            skipped.append({"file": rel, "reason": reason})

    result["fonts"] = fonts
    result["skipped"] = skipped
    result["count"] = len(fonts)
    result["scanned"] = processed
    result["parsed"] = parsed
    result["cached"] = bool((not refresh) and parsed == 0 and processed > 0)
    result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return result


def _scan_font_directories(
    db: Database,
    request: Request,
    *,
    kind: int | None,
    refresh: bool,
) -> dict[str, Any]:
    """按 kind 扫描字体目录（task-192 三地址 + task-262 多替换路径/语言/是否含子文件夹）。

    - 原文 root：`include_subfolders.original`（默认 True；False → 只扫第一层）；
    - 替换 root：多条 `replacement_paths` 各自 `{language, path, include_subfolders}`；
      旧语义（无多条）→ 单 `replacement` / 跟随 all，用 `include_subfolders.replacement`；
    - 多条替换路径 → 同相对文件名按 (root) 分别保留（不同语言不互相覆盖），条目带
      `language` / `target_language` / `language_label`；`roots[]` 也带 `language` / `include_subfolders`；
    - 扫描缓存按 `(root, include_subfolders)` 分开（避免递归/非递归结果串）；字体元数据缓存按文件不变。
    """
    started = time.monotonic()
    paths = _font_directory_paths(db, request)
    inc = paths.get("include_subfolders") or {"all": True, "original": True, "replacement": True}
    original_roots = list(paths["original_roots"])
    replacement_entries = list(paths.get("replacement_entries") or [])
    replacement_roots = list(paths["replacement_roots"])

    scanned: dict[tuple[str, bool], dict[str, Any]] = {}

    def part_for(root: str, include_subfolders: bool) -> dict[str, Any]:
        key = (root, bool(include_subfolders))
        if key not in scanned:
            scanned[key] = _scan_font_directory(
                root, refresh=refresh, include_subfolders=bool(include_subfolders)
            )
        return scanned[key]

    def finish(
        *,
        result_kind: int | None,
        pairs: list[tuple[int, str, bool, str]],
        shared: bool,
        root_kinds: tuple[int, ...] | None,
    ) -> dict[str, Any]:
        """合并若干 `(kind, root, include_subfolders, language)` 的扫描结果。

        `shared=True`：这些 root 同时服务 kind=1 与 kind=2（原/替换 root 集相同）→
        文件只收一份、条目不加 `kind`；`root_kinds` 指定 `roots[]` 要列哪些 kind。
        """
        parts = [
            (pair_kind, root, include_flag, lang, part_for(root, include_flag))
            for pair_kind, root, include_flag, lang in pairs
        ]
        unique_roots = list(dict.fromkeys(pair[1] for pair in pairs))
        multi_lang = any(bool(pair[3]) for pair in pairs)
        entries: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        seen: set[tuple[int, str, str]] = set()
        for pair_kind, root, include_flag, lang, part in parts:
            for entry in part.get("fonts") or []:
                rel = str(entry.get("file") or "").replace("\\", "/")
                # 多语言替换路径：同相对文件名允许来自不同 root（不互相覆盖）；其它情况保持旧去重
                key = (0 if shared else pair_kind, rel.casefold(), root if multi_lang else "")
                if key in seen:
                    continue
                seen.add(key)
                item = dict(entry)
                if len(unique_roots) > 1:
                    item["root"] = root
                    if not shared:
                        item["kind"] = pair_kind
                elif not shared and multi_lang:
                    item["kind"] = pair_kind
                if lang and result_kind != KIND_ORIGINAL:
                    item["language"] = lang
                    item["target_language"] = lang
                    item["language_label"] = _FONT_DIRECTORY_LANGUAGE_LABELS.get(lang, lang)
                entries.append(item)
            for item in part.get("skipped") or []:
                skip = dict(item)
                if len(unique_roots) > 1:
                    skip["root"] = root
                    if not shared:
                        skip["kind"] = pair_kind
                if lang and result_kind != KIND_ORIGINAL:
                    skip["language"] = lang
                skipped.append(skip)

        entries.sort(
            key=lambda item: (
                str(item.get("file") or "").casefold(),
                int(item.get("kind") or 0),
                str(item.get("root") or ""),
                str(item.get("language") or ""),
            )
        )
        root_lang_inc: dict[str, tuple[bool, str]] = {}
        for pk, root, include_flag, lang in pairs:
            prev = root_lang_inc.get(root)
            if prev is None:
                root_lang_inc[root] = (include_flag, lang)
            else:
                root_lang_inc[root] = (prev[0], prev[1] or lang)
        if root_kinds:
            roots = []
            for kind_value in root_kinds:
                for root in unique_roots:
                    include_flag, lang = root_lang_inc[root]
                    roots.append(
                        _root_state(
                            kind_value,
                            root,
                            part_for(root, include_flag),
                            language=lang,
                            include_subfolders=include_flag,
                        )
                    )
        else:
            seen_rm: set[tuple[int, str, bool, str]] = set()
            root_meta: list[tuple[int, str, bool, str]] = []
            for pair_kind, root, include_flag, lang in pairs:
                rm = (pair_kind, root, include_flag, lang)
                if rm in seen_rm:
                    continue
                seen_rm.add(rm)
                root_meta.append(rm)
            roots = [
                _root_state(
                    pk,
                    root,
                    part_for(root, include_flag),
                    language=lang,
                    include_subfolders=include_flag,
                )
                for pk, root, include_flag, lang in root_meta
            ]

        total_candidates = sum(int(part.get("total_candidates") or 0) for _k, _r, _i, _l, part in parts)
        scanned_count = sum(int(part.get("scanned") or 0) for _k, _r, _i, _l, part in parts)
        parsed = sum(int(part.get("parsed") or 0) for part in scanned.values())
        truncated = any(bool(part.get("truncated")) for _k, _r, _i, _l, part in parts)
        truncated_reason = next(
            (part.get("truncated_reason") for _k, _r, _i, _l, part in parts if part.get("truncated")),
            None,
        )
        return {
            "kind": result_kind,
            "directory": unique_roots[0] if len(unique_roots) == 1 else "",
            "directories": unique_roots,
            "paths": unique_roots,
            "roots": roots,
            "exists": any(bool(part.get("exists")) for _k, _r, _i, _l, part in parts),
            "count": len(entries),
            "fonts": entries,
            "skipped": skipped,
            "truncated": truncated,
            "truncated_reason": truncated_reason,
            "total_candidates": total_candidates,
            "scanned": scanned_count,
            "max_files": int(FONT_SCAN_MAX_FILES),
            "cached": bool((not refresh) and parsed == 0 and scanned_count > 0),
            "parsed": parsed,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }

    original_pairs = [
        (KIND_ORIGINAL, root, bool(inc.get("original", True)), "") for root in original_roots
    ]
    if kind == KIND_ORIGINAL:
        return finish(result_kind=kind, pairs=original_pairs, shared=True, root_kinds=(kind,))

    if replacement_entries:
        replacement_pairs = [
            (
                KIND_REPLACEMENT,
                entry["path"],
                bool(entry.get("include_subfolders", True)),
                str(entry.get("language") or ""),
            )
            for entry in replacement_entries
        ]
    else:
        replacement_pairs = [
            (KIND_REPLACEMENT, root, bool(inc.get("replacement", True)), "")
            for root in replacement_roots
        ]
    if kind == KIND_REPLACEMENT:
        return finish(result_kind=kind, pairs=replacement_pairs, shared=True, root_kinds=(kind,))

    if not replacement_entries and _same_root_list(original_roots, replacement_roots):
        return finish(
            result_kind=None,
            pairs=original_pairs,
            shared=True,
            root_kinds=(KIND_ORIGINAL, KIND_REPLACEMENT),
        )
    return finish(
        result_kind=None,
        pairs=original_pairs + replacement_pairs,
        shared=False,
        root_kinds=None,
    )


@router.get("/client/font-directory/fonts")
def list_font_directory_fonts(
    request: Request,
    kind: str | None = Query(
        default=None,
        description="1 原文字体文件夹 / 2 替换字体文件夹；缺省=合并两边（同 root 集只扫一份）",
    ),
    language: str | None = Query(
        default=None,
        description="task-262：按替换路径语言预设过滤（en/ko/ja/zh-CN/zh-TW/zh）；原文条目无语言",
    ),
    refresh: bool = Query(default=False, description="true/1 = 忽略缓存强制重新解析所有字体"),
    db: Database = Depends(get_db),
) -> dict:
    """B-64 / task-192 / task-262：扫描字体目录 → 字体元信息列表。`kind` 缺省 = 合并原/替换两边。

    B-64 修复：默认「全部地址」（以及跟随它的原文/替换目录）= 系统字体目录 + 当前用户字体目录
    （`%LOCALAPPDATA%\\Microsoft\\Windows\\Fonts`；存在才参与）→ 默认同时列出两处字体。
    task-262：每条替换路径带语言预设 → 条目带 `language` / `target_language`；可用 `language` 过滤；
    各 scope / 替换路径的 `include_subfolders` 决定是否递归子文件夹（默认 True）。
    """
    kind_value: int | None = None
    if kind not in (None, ""):
        kind_value = _parse_kind(kind)
    result = _scan_font_directories(db, request, kind=kind_value, refresh=refresh)
    if language not in (None, ""):
        wanted = _normalize_directory_language(language)
        if not wanted:
            raise ApiError(
                422,
                "FONT_DIRECTORY_INVALID",
                f"language 不合法：{language!r}（en/ko/ja/zh-CN/zh-TW/zh）",
                field="language",
            )
        result["fonts"] = [
            item
            for item in result.get("fonts") or []
            if str(item.get("target_language") or item.get("language") or "") == wanted
        ]
        result["count"] = len(result["fonts"])
        result["language"] = wanted
    return result


@router.get("/client/font-directory/fonts/file")
def get_font_directory_file(
    request: Request,
    file: str | None = Query(default=None, description="相对字体目录的 posix 路径（来自 /fonts 的 file 字段）"),
    kind: str | None = Query(
        default=None,
        description="1 原文字体文件夹 / 2 替换字体文件夹；缺省=先找原文目录、再找替换目录（各自按 root 顺序）",
    ),
    db: Database = Depends(get_db),
):
    """B-64 / task-192：安全返回字体目录内某个字体文件的字节（仅字体扩展名；防路径穿越/越界）。

    目录选择：`kind=1` → 原文字体文件夹；`kind=2` → 替换字体文件夹；缺省 → 依次尝试原文、替换
    （两边重名时优先原文；需要精确指定时带 `kind`）。每个 kind 的生效目录可含多个 root
    （默认 = 系统字体目录 + 当前用户字体目录）→ 按 root 顺序查找，同相对路径先命中者生效。
    错误：400 `FONT_FILE_INVALID`（缺参数/非法/非字体）；403 `FONT_FILE_FORBIDDEN`（`..`、绝对路径、
    越界、符号链接逃逸）；404 `FONT_FILE_NOT_FOUND` / `FONT_DIRECTORY_NOT_FOUND`。
    """
    paths = _font_directory_paths(db, request)
    kind_value: int | None = None
    if kind not in (None, ""):
        kind_value = _parse_kind(kind)
    inc = paths.get("include_subfolders") or {"all": True, "original": True, "replacement": True}
    repl_entry_inc = {
        entry["path"]: bool(entry.get("include_subfolders", True))
        for entry in paths.get("replacement_entries") or []
    }
    candidates: list[tuple[str, bool]] = []
    for cand_kind, cand_root in _font_directory_roots(paths, kind_value):
        if cand_kind == KIND_REPLACEMENT:
            include_sub = repl_entry_inc.get(cand_root, bool(inc.get("replacement", True)))
        else:
            include_sub = bool(inc.get("original", True))
        candidates.append((cand_root, include_sub))

    raw = "" if file is None else str(file)
    if not raw.strip():
        raise ApiError(400, "FONT_FILE_INVALID", "缺少 file 参数（字体相对路径）", field="file")
    if "\x00" in raw or len(raw) > 1000:
        raise ApiError(400, "FONT_FILE_INVALID", "file 路径不合法（空字符或过长）", field="file")
    raw = raw.strip()
    if raw.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", raw) or ":" in raw:
        raise ApiError(403, "FONT_FILE_FORBIDDEN", "只允许字体目录内的相对路径（绝对路径/盘符/冒号拒绝）", field="file")
    normalized = raw.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part not in ("", ".")]
    if not parts:
        raise ApiError(400, "FONT_FILE_INVALID", "file 路径为空", field="file")
    if any(part == ".." for part in parts) or os.path.isabs(normalized):
        raise ApiError(403, "FONT_FILE_FORBIDDEN", "路径不允许包含 ..（只允许字体目录内文件）", field="file")

    existing_dirs: list[str] = []
    for directory, include_sub in candidates:
        if not os.path.isdir(directory):
            continue
        existing_dirs.append(directory)
        if not include_sub and len(parts) > 1:
            # task-262：该目录未勾「包含子文件夹」→ 子目录里的文件不可见/不可取
            continue
        directory_real = os.path.realpath(directory)
        target = os.path.abspath(os.path.join(directory, *parts))
        if not _is_within_dir(directory_real, target):
            raise ApiError(403, "FONT_FILE_FORBIDDEN", "只允许访问字体目录内的文件", field="file")
        ext = os.path.splitext(target)[1].lower()
        media_type = FONT_FILE_MEDIA_TYPES.get(ext)
        if media_type is None:
            raise ApiError(400, "FONT_FILE_INVALID", "只允许字体文件（ttf/otf/ttc/woff/woff2）", field="file")
        if not os.path.isfile(target):
            continue
        return FileResponse(
            target,
            media_type=media_type,
            headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"},
        )

    if not existing_dirs:
        directory = candidates[0][0] if candidates else paths["all"]
        raise ApiError(404, "FONT_DIRECTORY_NOT_FOUND", f"字体目录不存在：{directory}", directory=directory)
    raise ApiError(404, "FONT_FILE_NOT_FOUND", f"字体文件不存在：{normalized}", file=normalized)
