"""客户端字库管理的纯逻辑（task-164）：字重/名字归一化 + 统一策略 normalize / summary / 求值。

移植自 web `backend-v1/app/services/font_library.py`、`font_name.py`、`font_strategy.py` 的
**统一策略**部分（2026-12-22 重写版），按本地数据结构（dict）实现；不依赖 fastapi / DB。

关键契约：
* `strategy` = `{unify:{gothic,mincho,maru:{enabled,groups[]}}, kana_groups[], weight_aggregate:{enabled,pairs[]},
  out_fonts:{enabled,fonts[]}}`；
* 求值顺序：① 多字重聚合 → ② 多字体统一替换（旧名「假名组」；数据键 kana_groups 不变）→ ③ 类别统一（gothic/mincho/maru）→ 未命中；
* **`out_fonts` 完全不参与自动替换求值**（task-161/162 契约）：`evaluate_strategy` 不读它；
  只有 out_fonts 时恒 `hit=False`。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable

#: 字重档位（轻 → 重）
WEIGHT_ORDER: tuple[str, ...] = ("L", "R", "M", "B", "H")
DEFAULT_WEIGHT_KEY = "R"

_WEIGHT_ALIASES = {
    # 特殊后缀（Morisawa 等日文字体的 -KL / DB 变体）
    "L-KL": "L", "R-KL": "R", "M-KL": "M", "B-KL": "B", "H-KL": "H",
    "DB": "H", "DB-KL": "H", "EB": "H",
    "L": "L", "LIGHT": "L", "EL": "L", "EXTRALIGHT": "L", "UL": "L", "ULTRALIGHT": "L", "THIN": "L",
    "R": "R", "REGULAR": "R", "NORMAL": "R", "BOOK": "R",
    "M": "M", "MEDIUM": "M", "DMB": "M", "DEMIBOLD": "M", "SEMIBOLD": "M",
    "B": "B", "BOLD": "B", "BD": "B",
    "H": "H", "HEAVY": "H", "BLACK": "H", "EXTRABOLD": "H", "EB": "H", "ULTRA": "H",
}
#: OS/2 usWeightClass 阈值 → L/R/M/B/H（近似 web 的 `_WEIGHT_CLASS_THRESHOLDS`）
_WEIGHT_CLASS_THRESHOLDS = ((250, "L"), (450, "R"), (600, "M"), (800, "B"))

STRATEGY_BUCKETS: tuple[str, ...] = ("gothic", "mincho", "maru")
STRATEGY_BUCKET_LABELS = {"gothic": "黑体", "mincho": "明朝", "maru": "圆体"}

MAX_STRATEGY_GROUPS = 200
MAX_KANA_GROUPS = 50
MAX_WEIGHT_PAIRS = 50
MAX_OUT_FONTS = 50

#: 字重映射（旧式 rules 的 weight_map；保留原样，不在统一策略求值里使用）
_DASHES = str.maketrans({"\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2015": "-", "\u2212": "-"})
_SPACES = (" ", "\u00a0", "\u3000", "\t", "\n", "\r")
_FW2HW = str.maketrans({chr(0xFF01 + i): chr(0x21 + i) for i in range(94)})
_SEP = re.compile(r"[-_/·・]+")


class StrategyError(ValueError):
    """strategy 结构不合法（API 层转 422 `FONT_SCHEME_INVALID`）。"""


# ---------------------------------------------------------------------------
# 字重
# ---------------------------------------------------------------------------
def weight_letter(value: Any) -> str | None:
    """把各种字重写法归一成 L/R/M/B/H；无法识别 → None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        if value <= 0:
            return None
        for threshold, letter in _WEIGHT_CLASS_THRESHOLDS:
            if value <= threshold:
                return letter
        return "H"
    text = str(value).strip().upper()
    if not text:
        return None
    if text.isdigit():
        return weight_letter(int(text))
    return _WEIGHT_ALIASES.get(text)


def weight_index(letter: Any) -> int:
    normalized = weight_letter(letter)
    if normalized is None:
        return -1
    return WEIGHT_ORDER.index(normalized)


def normalize_weights(values: Any) -> list[str]:
    """字重列表：去重、按 L→R→M→B→H 排序、丢弃无法识别的值。"""
    if values is None:
        return []
    if isinstance(values, (str, bytes)):
        values = [values]
    letters = {weight_letter(value) for value in values}
    letters.discard(None)
    return [letter for letter in WEIGHT_ORDER if letter in letters]


def weight_key(weights: Iterable[str]) -> str:
    normalized = normalize_weights(list(weights))
    return normalized[0] if normalized else DEFAULT_WEIGHT_KEY


def clip(value: Any, length: int) -> str:
    if value is None:
        return ""
    return str(value).strip()[:length]


# ---------------------------------------------------------------------------
# 字体名字归一化（family_key / ps_names / ps_keys）——简化移植 web font_name
# ---------------------------------------------------------------------------
def norm_family(text: Any) -> str:
    """`family_key` 归一化：全角→半角、NFKC、casefold、去空白、统一分隔符（简化版 A0–A7）。"""
    if not text:
        return ""
    s = str(text).strip()
    if not s:
        return ""
    s = s.translate(_FW2HW)
    s = unicodedata.normalize("NFKC", s)
    s = s.casefold().translate(_DASHES)
    for space in _SPACES:
        s = s.replace(space, "")
    s = s.replace("_", "-")
    s = _SEP.sub("-", s)
    return s[:255]


def _record_get(record: Any, *names: str) -> Any:
    if not isinstance(record, dict):
        return None
    for name in names:
        if name in record and record[name] not in (None, ""):
            return record[name]
    return None


def _name_records(records: Any) -> list[dict]:
    out: list[dict] = []
    if not isinstance(records, list):
        return out
    for raw in records:
        if not isinstance(raw, dict):
            continue
        nid = _record_get(raw, "name_id", "nameId")
        plat = _record_get(raw, "platform_id", "platformId")
        lang = _record_get(raw, "language_id", "languageId")
        value = _record_get(raw, "value")
        if value is None:
            continue
        try:
            out.append(
                {
                    "name_id": int(nid) if nid is not None else -1,
                    "platform_id": int(plat) if plat is not None else -1,
                    "language_id": int(lang) if lang is not None else -1,
                    "value": str(value),
                }
            )
        except (TypeError, ValueError):
            continue
    return out


def family_key_from_records(records: Any, family: str) -> str:
    """固定 langID 优先级取 family：nameID 16 → nameID 1；Win/0x0409 → Win/0x0411 → Win 最小 lang → Mac/0 → Mac 任意；回退 family。"""
    recs = _name_records(records)

    def pick(nid: int) -> str:
        candidates = [r for r in recs if r["name_id"] == nid and r["value"].strip()]
        if not candidates:
            return ""
        groups = [
            [r for r in candidates if r["platform_id"] == 3 and r["language_id"] == 0x0409],
            [r for r in candidates if r["platform_id"] == 3 and r["language_id"] == 0x0411],
            sorted([r for r in candidates if r["platform_id"] == 3], key=lambda r: r["language_id"]),
            [r for r in candidates if r["platform_id"] == 1 and r["language_id"] == 0],
            [r for r in candidates if r["platform_id"] == 1],
            candidates,
        ]
        for group in groups:
            for rec in group:
                key = norm_family(rec["value"])
                if key:
                    return key
        return ""

    for nid in (16, 1):
        key = pick(nid)
        if key:
            return key
    return norm_family(family)


def extract_ps_names(records: Any, payload_ps_names: Any = None) -> list[str]:
    names: list[str] = []
    for raw in payload_ps_names or []:
        text = clip(raw, 255)
        if text and text not in names:
            names.append(text)
    for rec in _name_records(records):
        if rec["name_id"] != 6:
            continue
        text = clip(rec["value"], 255)
        if text and text not in names:
            names.append(text)
    return names[:32]


def make_ps_keys(records: Any, ps_names: list[str]) -> list[str]:
    keys: list[str] = []
    for name in ps_names:
        key = "n1:" + norm_family(name) if norm_family(name) else ""
        if key and key not in keys:
            keys.append(key)
    for rec in _name_records(records):
        if rec["name_id"] != 6:
            continue
        key = "n1:" + norm_family(rec["value"]) if norm_family(rec["value"]) else ""
        if key and key not in keys:
            keys.append(key)
    return keys[:32]


# ---------------------------------------------------------------------------
# 统一策略：结构归一化
# ---------------------------------------------------------------------------
def empty_strategy() -> dict:
    """空策略（5 个勾选项都不勾；out_fonts 也空）。"""
    return {
        "unify": {bucket: {"enabled": False, "groups": []} for bucket in STRATEGY_BUCKETS},
        "kana_groups": [],
        "weight_aggregate": {"enabled": False, "pairs": []},
        "out_fonts": {"enabled": False, "fonts": []},
    }


def _font_ref(raw: Any) -> dict:
    if isinstance(raw, str):
        raw = {"font_id": raw}
    if not isinstance(raw, dict):
        raise StrategyError("字体引用必须是对象或 font_id 字符串")
    font_id = clip(raw.get("font_id") or raw.get("id") or "", 64)
    if not font_id:
        raise StrategyError("字体引用缺少 font_id")
    return {"font_id": font_id, "weight": weight_letter(raw.get("weight")) or ""}


def _strategy_groups(raw_groups: Any, *, bucket: str | None = None) -> list[dict]:
    if raw_groups is None:
        return []
    if not isinstance(raw_groups, list):
        raise StrategyError("策略的桶列表必须是数组")
    groups: list[dict] = []
    for raw in raw_groups:
        if not isinstance(raw, dict):
            raise StrategyError("桶必须是对象")
        sources = [_font_ref(source) for source in (raw.get("sources") or [])]
        if not sources:
            label = STRATEGY_BUCKET_LABELS.get(bucket or "", "桶")
            raise StrategyError(f"{label}：每个桶至少要选一个原文字体")
        target = _font_ref(raw.get("target"))
        if not target.get("weight"):
            raise StrategyError("每个桶的替换字体必须选一个字重")
        groups.append({"target": target, "sources": sources, "note": clip(raw.get("note"), 255)})
    return groups


def _normalize_out_fonts(raw: Any) -> dict:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise StrategyError("strategy.out_fonts 必须是对象")
    fonts_raw = raw.get("fonts")
    if fonts_raw is None:
        fonts_raw = []
    if not isinstance(fonts_raw, list):
        raise StrategyError("strategy.out_fonts.fonts 必须是数组")
    if len(fonts_raw) > MAX_OUT_FONTS:
        raise StrategyError(f"手写/框外字体最多 {MAX_OUT_FONTS} 个")
    fonts: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for raw_font in fonts_raw:
        if not isinstance(raw_font, dict):
            raise StrategyError("手写/框外字体：每一项必须是对象")
        ref = _font_ref(raw_font)
        if not ref.get("weight"):
            raise StrategyError("手写/框外字体：每个字体必须选一个字重")
        key = (ref["font_id"], ref["weight"])
        if key in seen:
            continue
        seen.add(key)
        fonts.append({"font_id": ref["font_id"], "weight": ref["weight"]})
    return {"enabled": bool(raw.get("enabled")), "fonts": fonts}


def normalize_strategy_doc(raw: Any) -> dict:
    """把请求体里的 `strategy` 归一化成规范结构（只做结构校验，不查库）。"""
    if raw is None:
        return empty_strategy()
    if not isinstance(raw, dict):
        raise StrategyError("strategy 必须是对象")

    unify_raw = raw.get("unify")
    if unify_raw is None:
        unify_raw = {}
    if not isinstance(unify_raw, dict):
        raise StrategyError("strategy.unify 必须是对象")
    unify: dict[str, dict] = {}
    for bucket in STRATEGY_BUCKETS:
        config = unify_raw.get(bucket) or {}
        if not isinstance(config, dict):
            raise StrategyError(f"strategy.unify.{bucket} 必须是对象")
        groups = _strategy_groups(config.get("groups") or [], bucket=bucket)
        if len(groups) > MAX_STRATEGY_GROUPS:
            raise StrategyError(f"{STRATEGY_BUCKET_LABELS[bucket]}：桶太多（最多 {MAX_STRATEGY_GROUPS} 个）")
        unify[bucket] = {"enabled": bool(config.get("enabled")), "groups": groups}

    kana_raw = raw.get("kana_groups") or []
    if not isinstance(kana_raw, list):
        raise StrategyError("strategy.kana_groups 必须是数组")
    if len(kana_raw) > MAX_KANA_GROUPS:
        raise StrategyError(f"多字体统一替换最多 {MAX_KANA_GROUPS} 组")
    kana_groups: list[dict] = []
    for index, raw_group in enumerate(kana_raw):
        if not isinstance(raw_group, dict):
            raise StrategyError("多字体统一替换组必须是对象")
        group = _strategy_groups([raw_group])[0]
        group["name"] = clip(raw_group.get("name") or f"统一替换组 {index + 1}", 64)
        kana_groups.append(group)

    aggregate_raw = raw.get("weight_aggregate") or {}
    if not isinstance(aggregate_raw, dict):
        raise StrategyError("strategy.weight_aggregate 必须是对象")
    pairs_raw = aggregate_raw.get("pairs") or []
    if not isinstance(pairs_raw, list):
        raise StrategyError("多字重聚合的 pairs 必须是数组")
    if len(pairs_raw) > MAX_WEIGHT_PAIRS:
        raise StrategyError(f"多字重聚合最多 {MAX_WEIGHT_PAIRS} 对")
    pairs: list[dict] = []
    for raw_pair in pairs_raw:
        if not isinstance(raw_pair, dict):
            raise StrategyError("多字重聚合的一对必须是对象")
        from_font = clip(raw_pair.get("from_font") or "", 64)
        to_font = clip(raw_pair.get("to_font") or "", 64)
        if not from_font or not to_font:
            raise StrategyError("多字重聚合需要 from_font 与 to_font")
        pairs.append(
            {
                "from_font": from_font,
                "to_font": to_font,
                "expand": bool(raw_pair.get("expand", True)),
                "disabled": normalize_weights(raw_pair.get("disabled") or []),
            }
        )

    return {
        "unify": unify,
        "kana_groups": kana_groups,
        "weight_aggregate": {"enabled": bool(aggregate_raw.get("enabled")), "pairs": pairs},
        "out_fonts": _normalize_out_fonts(raw.get("out_fonts")),
    }


def normalize_strategy_for_read(raw: Any) -> dict:
    """读路径补默认（空 → `{}`；非空 → 规范结构；坏数据原样返回不炸读接口）。"""
    if not raw:
        return {}
    try:
        return normalize_strategy_doc(raw)
    except Exception:  # noqa: BLE001
        return dict(raw) if isinstance(raw, dict) else {}


# ---------------------------------------------------------------------------
# 读策略引用的字体（由 API 传入 fonts_by_id = {id: APIFontIdentity-dict}）
# ---------------------------------------------------------------------------
def _font_weights(font: dict) -> set[str]:
    weights = set(normalize_weights(font.get("weights") or []))
    if font.get("weight_key"):
        weights.add(str(font["weight_key"]))
    return weights


def _family_weights(font: dict, fonts_by_id: dict[str, dict]) -> set[str]:
    weights = _font_weights(font)
    family_key = font.get("family_key") or ""
    if family_key:
        for other in fonts_by_id.values():
            if (other.get("family_key") or "") == family_key and bool(other.get("italic")) == bool(font.get("italic")):
                weights.update(_font_weights(other))
    return weights


def _record_for_weight(font: dict, weight: str, fonts_by_id: dict[str, dict]) -> dict:
    if weight in _font_weights(font):
        return font
    family_key = font.get("family_key") or ""
    if family_key:
        for other in fonts_by_id.values():
            if (
                (other.get("family_key") or "") == family_key
                and bool(other.get("italic")) == bool(font.get("italic"))
                and weight in _font_weights(other)
            ):
                return other
    return font


def expand_weight_aggregate(strategy: Any, fonts_by_id: dict[str, dict]) -> dict:
    """多字重聚合 → 按字重档展开明细 + 缺档提示（同 web）。"""
    strategy = strategy or {}
    aggregate = strategy.get("weight_aggregate") or {}
    result: dict = {"enabled": bool(aggregate.get("enabled")), "pairs": []}
    if not result["enabled"]:
        return result
    for pair in aggregate.get("pairs") or []:
        from_font = fonts_by_id.get(str(pair.get("from_font") or ""))
        to_font = fonts_by_id.get(str(pair.get("to_font") or ""))
        if from_font is None or to_font is None:
            continue
        from_weights = _family_weights(from_font, fonts_by_id)
        to_weights = _family_weights(to_font, fonts_by_id)
        disabled = set(pair.get("disabled") or [])
        rows: list[dict] = []
        missing: list[dict] = []
        for weight in WEIGHT_ORDER:
            has_from = weight in from_weights
            has_to = weight in to_weights
            if not has_from and not has_to:
                continue
            if has_from and has_to:
                rows.append(
                    {
                        "weight": weight,
                        "from_font": str(from_font["id"]),
                        "to_font": str(_record_for_weight(to_font, weight, fonts_by_id)["id"]),
                        "enabled": weight not in disabled,
                        "auto": True,
                    }
                )
                continue
            missing.append(
                {
                    "weight": weight,
                    "missing_side": "to" if has_from else "from",
                    "missing_font": str((to_font if has_from else from_font)["id"]),
                    "missing_name": (to_font if has_from else from_font).get("family")
                    or (to_font if has_from else from_font).get("family_key")
                    or "",
                }
            )
        warnings: list[str] = []
        if missing:
            shown = "、".join(f"{item['missing_name']} 缺 {item['weight']}" for item in missing)
            warnings.append(f"{shown} —— 这 {len(missing)} 档已跳过")
        result["pairs"].append(
            {
                "from_font": str(from_font["id"]),
                "to_font": str(to_font["id"]),
                "from_name": from_font.get("family") or from_font.get("family_key") or "",
                "to_name": to_font.get("family") or to_font.get("family_key") or "",
                "from_weights": [w for w in WEIGHT_ORDER if w in from_weights],
                "to_weights": [w for w in WEIGHT_ORDER if w in to_weights],
                "rows": rows,
                "missing": missing,
                "warnings": warnings,
            }
        )
    return result


def build_strategy_summary(strategy: Any, fonts_by_id: dict[str, dict]) -> dict:
    """策略摘要（桶/组数 + 多字重展开 + out_fonts 计数 + missing_warnings）。"""
    strategy = strategy or empty_strategy()
    out_config = strategy.get("out_fonts") or {}
    out_refs = out_config.get("fonts") or []
    counts = {
        "enabled_buckets": [
            bucket for bucket in STRATEGY_BUCKETS if (strategy.get("unify") or {}).get(bucket, {}).get("enabled")
        ],
        "unify_groups": 0,
        "kana_groups": len(strategy.get("kana_groups") or []),
        "weight_pairs": len((strategy.get("weight_aggregate") or {}).get("pairs") or []),
        "out_fonts": len(out_refs),
    }
    for bucket in STRATEGY_BUCKETS:
        counts["unify_groups"] += len((strategy.get("unify") or {}).get(bucket, {}).get("groups") or [])
    expanded = expand_weight_aggregate(strategy, fonts_by_id)
    warnings: list[str] = []
    for pair in expanded["pairs"]:
        warnings.extend(pair["warnings"])
    for index, ref in enumerate(out_refs):
        font = fonts_by_id.get(str(ref.get("font_id") or ""))
        if font is None:
            warnings.append(f"手写/框外字体 第 {index + 1} 个：字体已不在团队字体库（可能已被删除），请重新选择")
            continue
        available = set(normalize_weights(font.get("weights") or []))
        weight = ref.get("weight") or ""
        if available and weight and weight not in available:
            warnings.append(
                f"手写/框外字体：「{font.get('family') or font.get('family_key')}」没有 {weight} 字重"
                f"（可用：{'、'.join(normalize_weights(font.get('weights') or []))}）"
            )
    return {
        "counts": counts,
        "weight_aggregate": expanded,
        "out_fonts": {"enabled": bool(out_config.get("enabled")), "count": len(out_refs)},
        "missing_warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 统一策略求值（**不读取 out_fonts**）
# ---------------------------------------------------------------------------
def _target_api(fonts_by_id: dict[str, dict], font_id: str | None, weight: str | None) -> dict | None:
    font = fonts_by_id.get(str(font_id or ""))
    if font is None:
        return None
    return {
        "font_id": str(font["id"]),
        "weight": weight or "",
        "family": font.get("family") or "",
        "family_key": font.get("family_key") or "",
        "italic": bool(font.get("italic")),
        "target_language": font.get("target_language") or "",
        "weights": normalize_weights(font.get("weights") or []),
        "dsig": font.get("dsig") or "",
    }


def _resolve_subject_font(
    fonts_by_id: dict[str, dict],
    *,
    font_id: str | None = None,
    family_key: str | None = None,
    italic: bool | None = None,
    weight: Any = None,
) -> dict | None:
    if font_id:
        font = fonts_by_id.get(str(font_id))
        if font is not None:
            return font
    if not family_key:
        return None
    wanted = str(family_key).strip()
    wanted_keys = [wanted]
    normalized = norm_family(wanted)
    if normalized and normalized not in wanted_keys:
        wanted_keys.append(normalized)
    candidates: list[dict] = []
    for key in wanted_keys:
        candidates = [
            font
            for font in fonts_by_id.values()
            if (font.get("family_key") or "") == key
            and (italic is None or bool(font.get("italic")) == bool(italic))
        ]
        if candidates:
            break
    if not candidates:
        return None
    weight_key_ = weight_letter(weight)
    if weight_key_:
        for font in candidates:
            if weight_key_ in normalize_weights(font.get("weights") or []) or font.get("weight_key") == weight_key_:
                return font
    return candidates[0]


def evaluate_strategy(
    strategy: Any,
    fonts_by_id: dict[str, dict],
    *,
    font_id: str | None = None,
    family_key: str | None = None,
    italic: bool | None = None,
    weight: Any = None,
    taxonomy: int | None = None,
    kana_class: int | None = None,
) -> dict:
    """按统一策略求值（① 多字重聚合 → ② 多字体统一替换 → ③ 类别统一 → 未命中）。**不读 out_fonts**。"""
    weight_key_ = weight_letter(weight)
    subject = _resolve_subject_font(
        fonts_by_id, font_id=font_id, family_key=family_key, italic=italic, weight=weight
    )
    subject_family = subject.get("family_key") if subject is not None else (str(family_key) if family_key else "")
    subject_italic = (
        bool(subject.get("italic")) if subject is not None else (bool(italic) if italic is not None else None)
    )
    subject_id = str(subject["id"]) if subject is not None else (str(font_id) if font_id else None)
    empty = {
        "hit": False,
        "fallback": True,
        "matched_by": "none",
        "match_source": "",
        "target": None,
        "source_font_id": subject_id,
        "source_family_key": subject_family or "",
        "source_weight": weight_key_ or "",
        "strategy": {"taxonomy": taxonomy, "kana_class": kana_class},
    }
    if not strategy or subject is None:
        return empty

    def same_family(other: dict | None) -> bool:
        if other is None or not subject_family:
            return False
        if (other.get("family_key") or "") != subject_family:
            return False
        if subject_italic is not None and bool(other.get("italic")) != subject_italic:
            return False
        return True

    def same_font(other: dict | None) -> bool:
        if other is None:
            return False
        return str(other.get("id")) == str(subject.get("id")) or same_family(other)

    def source_matches(source: dict) -> bool:
        source_font = fonts_by_id.get(str(source.get("font_id") or ""))
        if source_font is None or not same_font(source_font):
            return False
        if source.get("weight") and source["weight"] != weight_key_:
            return False
        return True

    def hit(matched_by: str, match_source: str, target: dict | None) -> dict:
        return {
            "hit": True,
            "fallback": False,
            "matched_by": matched_by,
            "match_source": match_source,
            "target": target,
            "source_font_id": subject_id,
            "source_family_key": subject_family or "",
            "source_weight": weight_key_ or "",
            "strategy": {"taxonomy": taxonomy, "kana_class": kana_class},
        }

    # ① 多字重聚合
    expanded = expand_weight_aggregate(strategy, fonts_by_id)
    if expanded["enabled"] and weight_key_:
        for pair in expanded["pairs"]:
            from_font = fonts_by_id.get(pair["from_font"])
            if not same_font(from_font):
                continue
            for row in pair["rows"]:
                if row["weight"] != weight_key_ or not row["enabled"]:
                    continue
                target = _target_api(fonts_by_id, row["to_font"], row["weight"])
                if target is None:
                    continue
                return hit(
                    "weight_aggregate",
                    f"多字重聚合 · {pair['from_name']} → {pair['to_name']}（{row['weight']}）",
                    target,
                )

    # ② 多字体统一替换（旧名「假名字体聚合」；数据键 kana_groups 不变）
    for index, group in enumerate(strategy.get("kana_groups") or []):
        for source in group.get("sources") or []:
            if not source_matches(source):
                continue
            target_ref = group.get("target") or {}
            target = _target_api(fonts_by_id, target_ref.get("font_id"), target_ref.get("weight"))
            if target is None:
                continue
            return hit("kana_group", f"多字体统一替换 · {group.get('name') or f'第 {index + 1} 组'}", target)

    # ③ 类别统一
    for bucket in STRATEGY_BUCKETS:
        config = (strategy.get("unify") or {}).get(bucket) or {}
        if not config.get("enabled"):
            continue
        for index, group in enumerate(config.get("groups") or []):
            for source in group.get("sources") or []:
                if not source_matches(source):
                    continue
                target_ref = group.get("target") or {}
                target = _target_api(fonts_by_id, target_ref.get("font_id"), target_ref.get("weight"))
                if target is None:
                    continue
                return hit(
                    "unify_" + bucket,
                    f"{STRATEGY_BUCKET_LABELS[bucket]} · 第 {index + 1} 桶",
                    target,
                )

    return empty


def strategy_counts(strategy: Any) -> dict:
    """策略统计（给 scheme.stats 用；同 web `TeamFontScheme._strategy_counts`）。"""
    strategy = strategy or {}
    unify = strategy.get("unify") or {}
    unify_group_count = 0
    source_count = 0
    enabled_buckets: list[str] = []
    for bucket in STRATEGY_BUCKETS:
        config = unify.get(bucket) or {}
        if not config.get("enabled"):
            continue
        enabled_buckets.append(bucket)
        groups = config.get("groups") or []
        unify_group_count += len(groups)
        source_count += sum(len(group.get("sources") or []) for group in groups)
    kana_groups = strategy.get("kana_groups") or []
    source_count += sum(len(group.get("sources") or []) for group in kana_groups)
    aggregate = strategy.get("weight_aggregate") or {}
    pairs = aggregate.get("pairs") or [] if aggregate.get("enabled") else []
    out_fonts = strategy.get("out_fonts") or {}
    return {
        "group_count": unify_group_count + len(kana_groups),
        "unify_group_count": unify_group_count,
        "kana_group_count": len(kana_groups),
        "source_count": source_count,
        "enabled_buckets": enabled_buckets,
        "pair_count": len(pairs),
        "out_font_count": len(out_fonts.get("fonts") or []) if out_fonts.get("enabled") else 0,
    }
