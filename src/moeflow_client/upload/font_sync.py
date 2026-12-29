"""字体同步的纯函数（task-286）：本地字体数据 → 服务端字体 API 的请求体 / 映射 / 键解析。

编排在 `orchestrator._stage_fonts`；这里只做**确定性的形状变换**，便于单测：

* 键解析：`typeset_font` 存的复合选择键 ``${kind}|${familyKey}|${n|i}``（见
  `exporting.parse_family_key`，真库 36 行全是这种）→ ``(kind, family_key, italic)``；
* 身份映射：同一 ``(kind, family_key, italic, weight_key)`` 的本地行 → 服务端 id；
* 字体库 payload：只带**身份元信息**（名字/别名/分类/字重/目标语言），
  **绝不带**本机路径（`workspace_meta.font_directory_v2`）或任何字体文件/二进制；
* 方案 payload：把方案里引用的 `font_id`（本地 ``fi_…``）按映射改写成服务端 id。
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping

__all__ = [
    "LOCAL_TEAM_ID",
    "WEIGHT_ORDER",
    "parse_family_selector",
    "parse_json_list",
    "parse_json_dict",
    "font_lookup_key",
    "identity_lookup_key",
    "resolve_identity_id",
    "resolve_selector_id",
    "font_identity_payload",
    "kana_pair_targets",
    "scheme_font_roles",
    "scheme_font_ids",
    "rewrite_strategy_font_ids",
    "rewrite_rules_font_ids",
    "rewrite_origin_font_ids",
    "family_key_to_identity",
    "local_identity_fields",
    "remote_font_index",
    "remote_scheme_to_local",
    "remote_font_list_items",
    "aggregate_font_records",
]

LOCAL_TEAM_ID = "local-team"

#: 字重阶梯（L 轻 → H 重）；与后端 `font_library.WEIGHT_ORDER` 同口径
WEIGHT_ORDER = ("L", "R", "M", "B", "H")


# ---------------------------------------------------------------------------
# JSON 列 / 键解析
# ---------------------------------------------------------------------------
def parse_json_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item) for item in raw if item is not None]
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def parse_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def parse_family_selector(key: Any, default_kind: int = 1) -> tuple[int, str, bool | None]:
    """`typeset_font` 的 family 选择键 → ``(kind, family_key, italic_hint)``。

    真库格式 = ``${kind}|${familyKey}|${i|n}``（前端 `fontMatch.fontFamilyKey()`）；
    也兼容旧/测试的裸 ``family_key``（不含 ``|``，italic_hint=None）。
    """
    raw = str(key or "").strip()
    parts = raw.split("|")
    if len(parts) == 3 and parts[0] in ("1", "2") and parts[2] in ("i", "n"):
        return int(parts[0]), parts[1].strip(), parts[2] == "i"
    return int(default_kind), raw, None


# ---------------------------------------------------------------------------
# 身份 / 选择键 → 服务端字体 id
# ---------------------------------------------------------------------------
def font_lookup_key(
    kind: int, family_key: str, weight: str | None = None, italic: bool | None = None
) -> tuple[int, str, str, bool]:
    """身份唯一键（与后端 `FontIdentity` 唯一索引同口径）：kind / family_key / weight_key / italic。"""
    weight_letter = str(weight or "").strip().upper() or "R"
    if weight_letter not in WEIGHT_ORDER:
        weight_letter = "R"
    normalized = _norm_family(str(family_key or "").strip())
    if italic is None:
        italic = normalized.endswith("-italic")
    return int(kind), normalized, weight_letter, bool(italic)


def identity_lookup_key(row: Mapping[str, Any]) -> tuple[int, str, str, bool]:
    """本地 `font_identity` 行 → 身份唯一键。"""
    return font_lookup_key(
        int(row["kind"] or 1),
        str(row["family_key"] or ""),
        str(row["weight_key"] or "R"),
        bool(row["italic"]),
    )


def _norm_family(family_key: str) -> str:
    """宽松归一化（与后端 `norm_family` 同口径的 A0–A7 子集）；空串原样。"""
    if not family_key:
        return ""
    text = family_key.strip()
    if not text:
        return ""
    try:
        from ..fonts import name as font_name  # noqa: PLC0415 - 仅此处需要

        normalized = font_name.norm_family(text)
        if normalized:
            return normalized
    except Exception:  # noqa: BLE001 - 归一化失败时退回简单规则
        pass
    return text.casefold()


def resolve_identity_id(
    mapping: Mapping[tuple[int, str, str, bool], str],
    row: Mapping[str, Any],
) -> str | None:
    """本地 `font_identity` 行 → 服务端字体 id（按身份唯一键）。

    先按精确 ``family_key`` 查，再按归一化键兜底；再不行按 ``(kind, family_key)``
    的唯一映射（同家族只有一条）兜底。
    """
    direct = mapping.get(identity_lookup_key(row))
    if direct:
        return direct
    kind = int(row["kind"] or 1)
    fk = str(row["family_key"] or "")
    normalized = _norm_family(fk)
    weight = str(row["weight_key"] or "R").strip().upper() or "R"
    italic = bool(row["italic"])
    for key_weight in (weight, "R"):
        for key_italic in (italic, False):
            hit = mapping.get((kind, normalized, key_weight, key_italic))
            if hit:
                return hit
    # 最后兜底：同 (kind, family_key) 唯一映射（例如服务端按 family 名重算了键）
    hits = {
        value
        for (k, f, w, i), value in mapping.items()
        if k == kind and (f == fk or f == normalized)
    }
    if len(hits) == 1:
        return next(iter(hits))
    return None


def resolve_selector_id(
    mapping: Mapping[tuple[int, str, str, bool], str],
    selector: str | None,
    *,
    weight: str | None = None,
    default_kind: int = 1,
) -> str | None:
    """`typeset_font` 存的 family 选择键（如 ``2|masirotake|n``）→ 服务端字体 id。"""
    raw = str(selector or "").strip()
    if not raw:
        return None
    kind, family_key, italic_hint = parse_family_selector(raw, default_kind=default_kind)
    if not family_key:
        return None
    weight_letter = str(weight or "").strip().upper() or "R"
    if weight_letter not in WEIGHT_ORDER:
        weight_letter = "R"
    normalized = _norm_family(family_key)
    italic_candidates: list[bool] = []
    if italic_hint is not None:
        italic_candidates.append(bool(italic_hint))
    italic_candidates.append(False)
    for key_italic in dict.fromkeys(italic_candidates):
        for key_weight in (weight_letter, "R"):
            hit = mapping.get((kind, normalized, key_weight, key_italic))
            if hit:
                return hit
    hits = {
        value
        for (k, f, w, i), value in mapping.items()
        if k == kind and (f == normalized or f == family_key)
    }
    if len(hits) == 1:
        return next(iter(hits))
    return None


# ---------------------------------------------------------------------------
# payload：字体库（身份元信息，无路径/无文件）
# ---------------------------------------------------------------------------
def _clip(value: Any, length: int) -> str:
    return str(value or "").strip()[:length]


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def font_identity_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    """本地 `font_identity` 行 → `POST /v1/teams/<tid>/fonts` 的单条 payload。

    * **显式带齐** ``taxonomy`` / ``kana_class`` / ``script_scope``（假名专用 5/1 原样）——
      服务端只在「没给」时才按名字自动分类，显式值永远尊重；
    * `weights` 用该行自己的字重（单档也能通过服务端 `normalize_weights`）；
    * `dsig` / `fsig` / `ffp` / `gguard` 有才传（格式不合法的服务端会 400，由编排器兜底）；
    * **不带** `font_directory_v2` / 路径 / 文件 / base64（服务端 `assert_no_font_binary` 会拒绝）。
    """
    kind = int(row["kind"] or 1)
    weights = parse_json_list(row["weights_json"]) or [str(row["weight_key"] or "R")]
    family = _clip(row["family"], 255)
    aliases = [a for a in (_clip(x, 255) for x in parse_json_list(row["aliases_json"])) if a][:16]
    family_key = str(row["family_key"] or "").strip()
    payload: dict[str, Any] = {
        "kind": kind,
        "target_language": str(row["target_language"] or "") if kind == 2 else "",
        "family": family,
        "family_ja": _clip(row["family_ja"], 255),
        "family_zh": _clip(row["family_zh"], 255),
        "aliases": aliases,
        "ps_names": [p for p in (_clip(x, 255) for x in parse_json_list(row["ps_names_json"])) if p][:8],
        "taxonomy": _int(row["taxonomy"]),
        "kana_class": _int(row["kana_class"]),
        "script_scope": _int(row["script_scope"]),
        "weights": weights,
        "italic": bool(row["italic"]),
        "style": _clip(row["style"], 64),
        "versions": [v for v in (_clip(x, 64) for x in parse_json_list(row["versions_json"])) if v][:4],
        "license_note": _clip(row["license_note"], 255),
        "source_note": _clip(row["source_note"], 255),
        "source": _int(row["source"], 2) or 2,
        "status": _int(row["status"], 1),
    }
    for field, limit in (("dsig", 80), ("fsig", 80), ("ffp", 80), ("gguard", 80)):
        value = _clip(row[field], limit)
        if value:
            payload[field] = value
    for field, limit in (("vendor_key", 32), ("product", 64)):
        value = _clip(row[field], limit)
        if value:
            payload[field] = value
    # 服务端 `build_identity_fields` 会按「固定 langID 优先级」（nameID 16 → 1，Win en-US →
    # Win ja-JP → Mac → filename）**重算** family_key（忽略客户端传的 family_key）：
    #   * 本地 family_key 是 ASCII 键（``g-otfantiquestd``）→ 用一条同值的 ASCII nameID16
    #     （Win en-US）钉住键，服务端落库的 family_key 与本地一致（kana pair / 方案引用才接得上）；
    #   * 本地 family_key 是 CJK 键 / 其余 → 不钉，让服务端按名字重算；返回 id 仍按
    #     (kind, family_key, weight) 身份键映射回来（kana pair 用服务端返回的 family_key）。
    if kind == 1 and family_key and family_key.isascii():
        payload["name_records"] = [
            {"name_id": 16, "platform_id": 3, "language_id": 0x0409, "value": family_key}
        ]
    # 防御：payload 里绝不能出现被禁字段（服务端会 11004 拒绝）
    for forbidden in ("file", "files", "blob", "base64", "path", "local_path", "data", "content", "url"):
        payload.pop(forbidden, None)
    return payload


# ---------------------------------------------------------------------------
# kana pair / 方案
# ---------------------------------------------------------------------------
def kana_pair_targets(pair: Mapping[str, Any]) -> dict[str, Any]:
    """本地 `font_kana_pair` 行 → `PUT .../kana-pair` 的 body（kanji_family_key 空 = 清除）。"""
    body: dict[str, Any] = {"kanji_family_key": str(pair["kanji_family_key"] or "").strip()[:255]}
    weight_map = parse_json_dict(pair["weight_map_json"])
    if weight_map:
        body["weight_map"] = weight_map
    note = _clip(pair["note"], 255)
    if note:
        body["note"] = note
    return body


_STRATEGY_REF_KEYS = ("font_id", "from_font", "to_font", "source_font", "target_font")


def _rewrite_refs(raw: Any, id_map: Mapping[str, str]) -> Any:
    """递归改写 strategy / rules 里的 `font_id` 类引用（本地 fi_ → 服务端 id）。"""
    if isinstance(raw, dict):
        out: dict[str, Any] = {}
        for key, value in raw.items():
            if key in _STRATEGY_REF_KEYS and isinstance(value, str):
                out[key] = id_map.get(value, value)
            else:
                out[key] = _rewrite_refs(value, id_map)
        return out
    if isinstance(raw, list):
        return [_rewrite_refs(item, id_map) for item in raw]
    return raw


def scheme_font_roles(scheme: Mapping[str, Any]) -> dict[str, set[str]]:
    """方案（含 rules / strategy）里按角色收集本地字体 id。

    * ``sources``：`font_id` 出现在 sources / from_font / src.font_id / src.id（原字体侧）
    * ``targets``：target.font_id / targets[].font_id / to_font / out_fonts[].font_id
    * ``all``：以上全部 + `match_key` 若像本地 font id（``fi_…``）
    """
    roles: dict[str, set[str]] = {"sources": set(), "targets": set(), "all": set()}

    def _add(role: str, value: Any) -> None:
        text = str(value or "").strip()
        if not text:
            return
        if role in roles:
            roles[role].add(text)
        roles["all"].add(text)

    strategy = scheme.get("strategy") if isinstance(scheme.get("strategy"), dict) else {}
    unify = strategy.get("unify") if isinstance(strategy.get("unify"), dict) else {}
    for bucket in unify.values():
        if not isinstance(bucket, dict):
            continue
        for group in bucket.get("groups") or []:
            if not isinstance(group, dict):
                continue
            _add("targets", (group.get("target") or {}).get("font_id"))
            for src in group.get("sources") or []:
                if isinstance(src, dict):
                    _add("sources", src.get("font_id"))
    for group in strategy.get("kana_groups") or []:
        if not isinstance(group, dict):
            continue
        _add("targets", (group.get("target") or {}).get("font_id"))
        for src in group.get("sources") or []:
            if isinstance(src, dict):
                _add("sources", src.get("font_id"))
    for pair in (strategy.get("weight_aggregate") or {}).get("pairs") or []:
        if isinstance(pair, dict):
            _add("sources", pair.get("from_font"))
            _add("targets", pair.get("to_font"))
    for ref in (strategy.get("out_fonts") or {}).get("fonts") or []:
        if isinstance(ref, dict):
            _add("targets", ref.get("font_id"))
    for rule in scheme.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        match_key = str(rule.get("match_key") or "").strip()
        if match_key.startswith("fi_"):
            _add("sources", match_key)
        src = rule.get("src") if isinstance(rule.get("src"), dict) else {}
        for key in ("font_id", "id"):
            if isinstance(src.get(key), str) and src[key].startswith("fi_"):
                _add("sources", src[key])
        for target in rule.get("targets") or []:
            if isinstance(target, dict) and isinstance(target.get("font_id"), str):
                _add("targets", target["font_id"])
    return roles


def scheme_font_ids(scheme: Mapping[str, Any]) -> set[str]:
    """方案（strategy / rules）里引用的全部字体 id（strategy 的 font_id 类键 +
    rules 的 src/targets/match_key/src.id）。

    返回的是**原样引用**（本地库里有的就是 ``fi_…``；也可能是历史上已改写/服务端 id）。
    调用方按「本地字体库 id 集合」求交集即可筛出真正需要进库的本地字体。
    """
    found: set[str] = set()

    def _walk(value: Any, key: str | None = None) -> None:
        if isinstance(value, dict):
            for child_key, child in value.items():
                _walk(child, str(child_key))
        elif isinstance(value, list):
            for item in value:
                _walk(item, key)
        elif isinstance(value, str) and key in _STRATEGY_REF_KEYS + ("match_key", "id"):
            text = value.strip()
            if text:
                found.add(text)

    for role_ids in scheme_font_roles(scheme).values():
        found.update(str(i) for i in role_ids if str(i))
    _walk(scheme.get("strategy"))
    _walk(scheme.get("rules"))
    return found


def rewrite_strategy_font_ids(strategy: Any, id_map: Mapping[str, str]) -> Any:
    return _rewrite_refs(strategy, id_map)


def rewrite_rules_font_ids(rules: Any, id_map: Mapping[str, str]) -> Any:
    out = _rewrite_refs(rules, id_map)
    if isinstance(out, list):
        for rule in out:
            if not isinstance(rule, dict):
                continue
            if isinstance(rule.get("match_key"), str):
                rule["match_key"] = id_map.get(rule["match_key"], rule["match_key"])
            src = rule.get("src")
            if isinstance(src, dict):
                for key in ("id", "font_id"):
                    if isinstance(src.get(key), str):
                        src[key] = id_map.get(src[key], src[key])
    return out


def rewrite_origin_font_ids(origin: Any, id_map: Mapping[str, str]) -> Any:
    return _rewrite_refs(origin, id_map)


def family_key_to_identity(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[int, str], list[Mapping[str, Any]]]:
    """`(kind, family_key) → [identity rows]`（用于 kana pair 的目标字体查询）。"""
    index: dict[tuple[int, str], list[Mapping[str, Any]]] = {}
    for row in rows:
        index.setdefault((int(row["kind"] or 1), str(row["family_key"] or "")), []).append(row)
    return index


# ===========================================================================
# task-298：服务端 → 本地（「线上项目转换成本地项目」用）
# ===========================================================================
#: 服务端 `FontIdentity.to_api()` 字段 → 本地 `font_identity` 列（JSON 列单独处理，其余同名直写）
_IDENTITY_DIRECT_FIELDS = (
    "kind", "target_language", "dsig", "fsig", "ffp", "gguard", "family", "family_ja", "family_zh",
    "family_key", "vendor_key", "product", "taxonomy", "kana_class", "script_scope", "weight_key",
    "weight_min", "weight_max", "style", "license_note", "source", "source_note", "status",
)
_IDENTITY_JSON_FIELDS = {
    "aliases": "aliases_json",
    "ps_names": "ps_names_json",
    "ps_keys": "ps_keys_json",
    "weights": "weights_json",
    "versions": "versions_json",
}


def local_identity_fields(remote: Mapping[str, Any], *, default_team: str = LOCAL_TEAM_ID) -> dict[str, Any]:
    """服务端字体身份（`/v1/teams/<tid>/fonts`、项目集 fonts、`/v1/projects/<pid>/fonts` 的条目）
    → 本地 `font_identity` 插入字段（dict，JSON 列已序列化）。服务端返回什么元信息就原样保留
    （taxonomy / kana_class / script_scope / dsig / weights …），不依赖本机字体文件。

    * kind：1 原文字体 / 2 备选替换；kind=2 必须有 target_language（服务端保证）。
    * family_key 为空时退回家族名（服务端老数据可能没有）→ 本地补一个可用的键。
    * 「源」的团队 id 不进本地表（本地固定 ``local-team``）。
    """
    kind = int(remote.get("kind") or 1)
    family = str(remote.get("family") or remote.get("family_ja") or remote.get("family_zh") or "").strip() or "未命名字体"
    family_key = str(remote.get("family_key") or "").strip() or _fallback_family_key(family)
    weight_key = str(remote.get("weight_key") or "R").strip().upper()
    if weight_key not in WEIGHT_ORDER:
        weight_key = "R"
    fields: dict[str, Any] = {
        "team_id": default_team,
        "kind": kind if kind in (1, 2) else 1,
        "target_language": str(remote.get("target_language") or "").strip() if kind == 2 else "",
        "family": family,
        "family_ja": str(remote.get("family_ja") or ""),
        "family_zh": str(remote.get("family_zh") or ""),
        "family_key": family_key,
        "dsig": str(remote.get("dsig") or ""),
        "fsig": str(remote.get("fsig") or ""),
        "ffp": str(remote.get("ffp") or ""),
        "gguard": str(remote.get("gguard") or ""),
        "vendor_key": str(remote.get("vendor_key") or ""),
        "product": str(remote.get("product") or ""),
        "taxonomy": _int(remote.get("taxonomy"), 0),
        "kana_class": _int(remote.get("kana_class"), 0),
        "script_scope": _int(remote.get("script_scope"), 0),
        "weight_key": weight_key,
        "weight_min": _int(remote.get("weight_min"), 0),
        "weight_max": _int(remote.get("weight_max"), 0),
        "italic": 1 if remote.get("italic") else 0,
        "style": str(remote.get("style") or ""),
        "license_note": str(remote.get("license_note") or ""),
        "source": _int(remote.get("source"), 2) or 2,
        "source_note": str(remote.get("source_note") or ""),
        "status": _int(remote.get("status"), 1) if remote.get("status") is not None else 1,
        "aliases_json": json.dumps(parse_json_list(remote.get("aliases")), ensure_ascii=False),
        "ps_names_json": json.dumps(parse_json_list(remote.get("ps_names")), ensure_ascii=False),
        "ps_keys_json": json.dumps(parse_json_list(remote.get("ps_keys")), ensure_ascii=False),
        "weights_json": json.dumps(parse_json_list(remote.get("weights")) or [weight_key], ensure_ascii=False),
        "versions_json": json.dumps(parse_json_list(remote.get("versions")), ensure_ascii=False),
        "remote_id": str(remote.get("id") or ""),
        "remote_team": str(remote.get("team") or ""),
    }
    return fields


def _fallback_family_key(family: str) -> str:
    return _norm_family(family) or family.casefold() or "unnamed"


def remote_font_index(rows: Iterable[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    """服务端字体 id → [远端字体记录]（同一 id 可能出现在多个列表：项目集勾选/团队库/project fonts）。"""
    index: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        fid = str(row.get("id") or "")
        if fid:
            index.setdefault(fid, []).append(row)
    return index


def _resolve_remote_font_ref(
    ref_id: str,
    by_id: Mapping[str, list[Mapping[str, Any]]],
    known_identities: list[Mapping[str, Any]] | None = None,
) -> Mapping[str, Any] | None:
    """服务端 font id（方案 strategy/rules 的 `font_id` 等）→ 最佳远端字体记录。

    同一 id 在不同列表的字段略有差异（有的带 kind/family_key/weight_key，有的只有 family），
    合并取「信息最全」的一条（优先带 kind + family_key 的）。
    """
    candidates = by_id.get(ref_id) or []
    if not candidates:
        return None

    def _score(rec: Mapping[str, Any]) -> int:
        return sum(
            1
            for key in ("kind", "family_key", "weight_key", "family", "taxonomy", "kana_class", "script_scope", "dsig", "family_ja")
            if rec.get(key) not in (None, "")
        )

    best = max(candidates, key=_score)
    merged: dict[str, Any] = {}
    for rec in sorted(candidates, key=_score):  # 信息少的先铺底 → 最全的覆盖
        for key, value in rec.items():
            if value not in (None, "", [], {}):
                merged[key] = value
    merged.setdefault("id", ref_id)
    # 保留远端来源信息（team / project_set / scope）：转换时靠它把远端字体映射回本地已有 identity
    for src_key in ("team", "project_set", "scope"):
        if best.get(src_key) not in (None, ""):
            merged.setdefault(src_key, best.get(src_key))
    merged.setdefault("family", best.get("family_ja") or best.get("family_zh") or best.get("family_key") or ref_id)
    merged.setdefault("family_key", str(best.get("family_key") or "").strip() or _fallback_family_key(str(merged.get("family") or ref_id)))
    merged.setdefault("kind", 1)
    merged.setdefault("weight_key", "R")
    return merged


def remote_scheme_to_local(
    scheme: Mapping[str, Any],
    by_remote_id: Mapping[str, list[Mapping[str, Any]]],
    *,
    known_identities: list[Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """服务端方案（`GET .../font-schemes/<id>` 的 `scheme`）→ ``(本地 font_scheme 字段, 额外要入库的远端字体)``。

    * strategy / rules / origin 里的服务端 ``font_id`` 全部替换成「本地占位 id」：优先复用同名同类型
      本地 identity 的 ``fiid``；否则给该远端字体生成一个确定性的本地 id ``fi_import_<hash>``，并把它
      （以及 weight/kind 所需的字重记录）放到第二个返回值，由调用方真正写进 `font_identity`。
    * ``weight`` 字段保留原值（空串 = 未指定）。
    * origin：保留来源描述（scope/kind/team_scheme_id 等），本地用自己的 fschid。
    """
    import hashlib  # noqa: PLC0415

    known = list(known_identities or [])
    by_id = {str(r.get("fiid")): r for r in known}
    # 本地已有 identity：按 (kind, family_key(lower), weight_key, italic) 建索引
    by_lookup: dict[tuple[int, str, str, bool], Mapping[str, Any]] = {}
    for row in known:
        try:
            by_lookup[identity_lookup_key(row)] = row
        except Exception:  # noqa: BLE001
            continue

    extra: dict[str, dict[str, Any]] = {}
    remote_to_local: dict[str, str] = {}

    def _local_id_for(remote_id: str) -> str:
        if remote_id in remote_to_local:
            return remote_to_local[remote_id]
        rec = _resolve_remote_font_ref(remote_id, by_remote_id, known)
        if rec is None:
            return remote_id  # 未知引用：原样保留（与上传 skip 语义对应）
        fields = local_identity_fields(rec)
        try:
            key = font_lookup_key(fields["kind"], fields["family_key"], fields["weight_key"], bool(fields["italic"]))
        except Exception:  # noqa: BLE001
            key = None
        hit = by_lookup.get(key) if key is not None else None
        if hit is not None:
            local_id = str(hit["fiid"])
        else:
            digest = hashlib.sha1("|".join(str(part) for part in (key or (fields["kind"], fields["family_key"], fields["weight_key"], fields["italic"]))).encode("utf-8")).hexdigest()[:20].upper()
            local_id = f"fi_{digest}"
            if local_id not in extra:
                extra[local_id] = fields
            remote_to_local[remote_id] = local_id
        remote_to_local[remote_id] = local_id
        return local_id

    # 递归找远端 font id：只替换「能在远端字体表里解析」的 font_id 类字段（未知字符串保留原样）
    def _rewrite(value: Any, key: str | None = None) -> Any:
        if isinstance(value, dict):
            return {k: _rewrite(v, str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [_rewrite(v, key) for v in value]
        if isinstance(value, str) and key in ("font_id", "from_font", "to_font", "source_font", "target_font"):
            text = value.strip()
            if text and text in by_remote_id:
                return _local_id_for(text)
        return value

    strategy = _rewrite(parse_json_dict(scheme.get("strategy")))
    raw_rules = scheme.get("rules")
    if isinstance(raw_rules, str):
        try:
            raw_rules = json.loads(raw_rules)
        except (TypeError, ValueError):
            raw_rules = []
    rules = _rewrite(raw_rules if isinstance(raw_rules, list) else [])
    origin = parse_json_dict(scheme.get("origin"))
    if origin:
        origin = _rewrite(origin)
    origin = dict(origin) if isinstance(origin, dict) else {}
    # 幂等标记：重复转换同一线上项目时按此找到已导入的本地方案（而非重复新建）
    if scheme.get("id"):
        origin.setdefault("source_remote_scheme_id", str(scheme.get("id")))
    scope = parse_json_dict(scheme.get("scope"))
    psid = scheme.get("project_set")
    if isinstance(psid, dict):
        psid = psid.get("id")
    fields: dict[str, Any] = {
        "team_id": LOCAL_TEAM_ID,
        "project_set_id": str(psid or ""),
        "name": str(scheme.get("name") or "未命名方案")[:255],
        "slug": str(scheme.get("slug") or "")[:64],
        "description": str(scheme.get("description") or "")[:1024],
        "target_language": str(scheme.get("target_language") or ""),
        "status": _int(scheme.get("status"), 1) if scheme.get("status") is not None else 1,
        "is_default": 1 if scheme.get("is_default") else 0,
        "default_strategy": str(scheme.get("default_strategy") or "map_by_weight"),
        "strategy_json": json.dumps(strategy if isinstance(strategy, dict) else {}, ensure_ascii=False),
        "rules_json": json.dumps(rules, ensure_ascii=False),
        "scope_json": json.dumps(scope, ensure_ascii=False),
        "origin_json": json.dumps(origin, ensure_ascii=False),
        "stats_json": json.dumps(parse_json_dict(scheme.get("stats")), ensure_ascii=False),
        "version": _int(scheme.get("version"), 1) or 1,
        "remote_id": str(scheme.get("id") or ""),
    }
    # 记录：原始里出现的每个远端字体引用都已解析 → 说明「有引用但远端解析失败」的 id 留给上传时 skip
    return fields, list(extra.values())


# ---------------------------------------------------------------------------
# 服务端字体列表分页（`GET .../fonts` / `.../fonts:aggregate` 两种形状）
# ---------------------------------------------------------------------------
def remote_font_list_items(payload: Any) -> tuple[list[dict[str, Any]], bool]:
    """从服务端列表响应中取出字体条目，返回 ``(items, has_more_hint)``。

    兼容：裸数组（老/项目集入口）、``{"data": [...]}``/``{"items": [...]}``/``{"fonts": [...]}``
    （项目 fonts 列表、聚合视图 ``{"font": {"fonts": [...]}}`` 等）。聚合视图条目常只有
    dsig/family/weights 而无 id → 调用方按 dsig/family 建 identity。
    """
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)], False
    if isinstance(payload, dict):
        for key in ("data", "items", "fonts", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)], bool(payload.get("has_more") or payload.get("has_next"))
        font_block = payload.get("font")
        if isinstance(font_block, dict) and isinstance(font_block.get("fonts"), list):
            return [x for x in font_block["fonts"] if isinstance(x, dict)], False
        # 分页对象: {"data": {"items": [...]}} 之类
        data = payload.get("data")
        if isinstance(data, dict):
            for key in ("items", "fonts", "list"):
                value = data.get(key)
                if isinstance(value, list):
                    return [x for x in value if isinstance(x, dict)], bool(data.get("has_more") or payload.get("has_more"))
    return [], False


def aggregate_font_records(payload: Any) -> list[dict[str, Any]]:
    """从 `fonts:aggregate` 的 ``font.fonts`` 条目补齐成可入库的 identity 记录。

    聚合条目形如 ``{dsig, family, family_ja?, weights:["R","B"], recorded, ...}``（无 id/kind/weight_key）。
    一条聚合记录可能代表多个字重 → 展开成 ``len(weights)`` 条（每条 weight_key 不同）。
    """
    records: list[dict[str, Any]] = []
    if not isinstance(payload, dict):
        return records
    font_block = payload.get("font")
    fonts = font_block.get("fonts") if isinstance(font_block, dict) else None
    if not isinstance(fonts, list):
        return records
    for item in fonts:
        if not isinstance(item, dict):
            continue
        if item.get("id") and item.get("kind"):
            records.append(dict(item))
            continue
        family = str(item.get("family") or item.get("family_ja") or item.get("family_zh") or "").strip()
        if not family:
            continue
        weights = parse_json_list(item.get("weights")) or [str(item.get("weight_key") or "R")]
        base = dict(item)
        base.setdefault("kind", int(item.get("kind") or 1))
        base.pop("weights", None)
        for weight in weights:
            rec = dict(base)
            rec["weight_key"] = str(weight or "R").strip().upper() or "R"
            records.append(rec)
    return records
