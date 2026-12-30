# -*- coding: utf-8 -*-
"""字体「假名专用」自动分类（task-283）。

## 为什么需要

旧流程（``fonts/recognition.py::library_items_from_catalog`` 等）在上报字体库时
由目录/文件来源**预填**了 ``taxonomy`` / ``script_scope``；而用户在网页/客户端
「重新导入字体」走的普通导入接口只收前端（``sfnt.ts``）解析出的 **name/字重/斜体元数据**
——此前不读字体文件的 ``cmap`` 表，payload 里也没有分类 → 入库全是
``taxonomy=0 / script_scope=0``。而假名专用判定（后端 ``_is_kana_family`` /
``font_recognition`` 的 ``library_kana``、前端 ``isKanaFont``）只看
``taxonomy==5 or script_scope==1`` → 新导入的假名专用字体（如 A-OTF アンチック Std）
不再被当作假名专用。

## 判定口径（只做「**建议**」，不替用户强改已分类的记录）

1. **优先按字形覆盖（cmap）**：读字体的 cmap，统计
   - 假名数 = U+3041–3096（平假名）+ U+30A1–30F6（片假名）+ U+30FC（ー）；不含浊点/半浊点 U+3097–309A、
     重复标记 ゝゞ/ヽヾ（U+309D–309E / U+30FD–30FE）、中点 U+30FB、ヷヸヹヺ U+30F7–30FA、半角片假名；
   - 汉字数 = CJK 统一表意 U+4E00–9FFF、扩展 A U+3400–4DBF、扩展 B–F、兼容表意 U+F900–FAFF / 2F800–2FA1F，
     **以及**「々〆〇⺀–⿟」（U+3005/3006/3007/303B/2E80–2EFF）。

   **关键事实（2026-12-26 实测本机 ``C:\\msr\\epub素材\\font`` 206 个 A P-OTF / A-OTF / G-OTF 字体）**：
   此系列的假名专用字体（G-OTF アンチック/ネオツデイ/K新ゴ 等）在 cmap 里**仍然挂了全套汉字**
   （cmap 8207 = 假名 175 + 汉字 6966 + 符号），与正文黑体相同 → **单看「有没有汉字」无法区分**
   （kana 占比最高只有 4.1%，正文最低 1.3%，阈值分不开）。所以 cmap 口径给两级判定：

   - ``kana_only``：**没有汉字**（``kanji == 0``）且假名 ≥ ``KANA_MIN_GLYPHS``（默认 40）——
     纯假名/符号字体，**可以自动判为假名专用**（强证据）；
   - ``body``：汉字 ≥ ``BODY_MIN_KANJI``（默认 500）——**含成体系汉字**，是正文（或带汉字的完整设计字体），
     即使家族名带 かな/kana 也**不**自动判假名专用（只可能给出「名字线索」提示，见下）；
   - ``unknown``：其余（数据太少/读不到）。

2. **名字线索（仅提示，不自动改）**：家族名含 ``アンチック`` / ``Antique``（含连写 ``Antiquestd``）、
   ``かな``/``カナ``/``kana``、``ネオツデイ``/``Neotoday`` 等专有名词 → 返回
   ``name_kana_hint`` 供 UI「建议设为假名专用」；**不直接替用户写入**（可能误判：例如
   ``A P-OTF 小琴京かな StdN`` 实测 cmap 是整套 7065 汉字，属带假名设计展示字体，
   并非只有假名的专用配套字体）。

3. 自动写入规则（后端 ``local_fonts._create_fonts_impl`` 用）：
   - 调用方**显式**给了 ``taxonomy`` **或** ``script_scope``（哪怕 0）→ 完全尊重，**不覆盖/不补写**
     （所以「取消假名专用」写回 0 不会被重新自动判回 5；旧客户端不带这两个字段也能走自动）；
   - 调用方**两个字段都没给** 且 分析结论 ``kana_only`` → 写入 ``taxonomy=5``、``script_scope=1``；
   - 分析结论 ``body`` 且两个都没给 → 写入 ``taxonomy=0``（未知）、``script_scope=2``（full_cjk）；
   - ``unknown`` → 保持 0/0。
   （重导同名字体时前端会带上当前已有分类，等同「不动用户已确认的类别」。）

4. 前端（``sfnt.ts::parseFontBuffer``）用**同一套口径**读 cmap，产出
   ``scriptAnalysis``：
   - ``{kind: 'kana_only'|'body'|'unknown', source: 'cmap'|'name'|'none',
      kanaGlyphs, kanjiGlyphs, nameHint}``；
   - ``FontRecordModal`` / ``FontBatchImportModal`` 预填分类（假名专用=5 / 未知=0）；
   - ``FontEditModal`` 提供手动「设为/取消假名专用」按钮（PUT taxonomy=5/0），可修正任何误判。

本模块**纯函数 + 只读字体文件**，不依赖 FastAPI / DB，可单测。解析失败（不是字体文件、
没有 cmap、TTC 坏面）一律返回 ``unknown``，不抛异常（读字体文件由调用方决定是否传路径）。

## 前端真源镜像

前端 ``frontend-v2/src/components/team-font/sfnt.ts`` 有同样的码点区间与阈值
（``KANA_MIN_GLYPHS=40`` / ``BODY_MIN_KANJI=500`` / ``classifyScriptCodepoints`` /
``fontNameHasKanaHint``）；单测里用同一批真实森澤字体核对两边计数一致（``scriptClassify.test.ts``）。
改阈值/区间必须两边一起改。
"""

from __future__ import annotations

import os
import re
import unicodedata
from typing import Any, Iterable, Mapping

__all__ = [
    "KANA_MIN_GLYPHS",
    "BODY_MIN_KANJI",
    "SCRIPT_SCOPE_UNKNOWN",
    "SCRIPT_SCOPE_KANA_ONLY",
    "SCRIPT_SCOPE_FULL_CJK",
    "TAXONOMY_UNKNOWN",
    "TAXONOMY_KANA_ONLY",
    "EMPTY_ANALYSIS",
    "classify_cmap_codepoints",
    "name_kana_hint",
    "analyze_font_file",
    "classify_from_meta",
    "analyze_script_payload",
    "resolve_update_script_scope",
    "resolve_import_classification",
]

#: 假名专用 taxonomy（frontend constants.ts `FONT_TAXONOMY_KANA_ONLY`）
TAXONOMY_UNKNOWN = 0
TAXONOMY_KANA_ONLY = 5
#: script_scope：0 未知 / 1 kana_only / 2 full_cjk（与 recognition.library_items_from_catalog 一致）
SCRIPT_SCOPE_UNKNOWN = 0
SCRIPT_SCOPE_KANA_ONLY = 1
SCRIPT_SCOPE_FULL_CJK = 2
#: 单次导入上报的码点数上限（码点空间远小于此；防脏数据）
MAX_SCRIPT_COUNT = 1_000_000

#: 纯假名字体至少要有这么多假名（不含浊点/半角）
KANA_MIN_GLYPHS = 40
#: 含这么多汉字就按「正文（假名+汉字都扫）」处理
BODY_MIN_KANJI = 500

#: 名字线索（专有名词 / 品类词；只做提示，不自动写入）
_NAME_KANA_PATTERNS = (
    r"アンチック",  # antique（片假名）
    r"antique",  # Antique / AntiqueStd（归一化后无空格）
    r"ネオツデイ",  # 森澤假名专用 NEOTODAY
    r"neotoday",
    r"かな",  # かな専用 / 〇〇かな（例 小琴京かな）
    r"カナ",  # カナ専用
    r"(?<![a-z])kana(?![a-z])",  # kana / kana_only / KanaPro（避免 kanagawa 之类）
)
_NAME_KANA_RE = re.compile("|".join(_NAME_KANA_PATTERNS), re.IGNORECASE)


# ---------------------------------------------------------------------------
# 码点统计
# ---------------------------------------------------------------------------
def _is_kana(cp: int) -> bool:
    """平假名 U+3041–3096 / 片假名 U+30A1–30F6 / 长音符 ー U+30FC（不含浊点/半浊点、重复标记、中点、ヷヸヹヺ）。"""
    return 0x3041 <= cp <= 0x3096 or 0x30A1 <= cp <= 0x30F6 or cp == 0x30FC


def _is_kanji(cp: int) -> bool:
    """CJK 表意文字（统一/扩展/兼容）+ 々〆〇 + 部首补充。"""
    return (
        0x4E00 <= cp <= 0x9FFF
        or 0x3400 <= cp <= 0x4DBF
        or 0x20000 <= cp <= 0x2A6DF
        or 0x2A700 <= cp <= 0x2EBEF
        or 0x30000 <= cp <= 0x323AF
        or 0xF900 <= cp <= 0xFAFF
        or 0x2F800 <= cp <= 0x2FA1F
        or cp in (0x3005, 0x3006, 0x3007, 0x303B)
        or 0x2E80 <= cp <= 0x2EFF
    )


def classify_cmap_codepoints(codepoints: Iterable[int]) -> dict[str, Any]:
    """只看码点集合的判定（前端 TS 同口径）。

    返回 ``{"kind": "kana_only"|"body"|"unknown", "source": "cmap" if kind!="unknown" else "none",
    "kana_glyphs": int, "kanji_glyphs": int}``。
    """
    kana = 0
    kanji = 0
    seen: set[int] = set()
    for cp in codepoints:
        if not isinstance(cp, int) or cp in seen:
            continue
        seen.add(cp)
        if _is_kana(cp):
            kana += 1
        elif _is_kanji(cp):
            kanji += 1
    if kanji == 0 and kana >= KANA_MIN_GLYPHS:
        kind, source = "kana_only", "cmap"
    elif kanji >= BODY_MIN_KANJI:
        kind, source = "body", "cmap"
    else:
        kind, source = "unknown", "none"
    return {"kind": kind, "source": source, "kana_glyphs": kana, "kanji_glyphs": kanji}


def name_kana_hint(*names: Any) -> bool:
    """字体名里是否有「假名专用」线索（アンチック/Antique/かな/カナ/kana/ネオツデイ…）。

    只作提示，绝不单独作为自动分类依据（例：小琴京かな cmap 有整套汉字）。
    """
    parts: list[str] = []
    for raw in names:
        if raw is None:
            continue
        if isinstance(raw, (list, tuple, set)):
            parts.extend(str(item) for item in raw if item is not None)
        else:
            parts.append(str(raw))
    text = unicodedata.normalize("NFKC", " ".join(parts)).strip()
    if not text:
        return False
    return bool(_NAME_KANA_RE.search(text))


# ---------------------------------------------------------------------------
# 文件分析（fontTools，延迟 import）
# ---------------------------------------------------------------------------
def _empty_analysis() -> dict[str, Any]:
    return {
        "kind": "unknown",
        "source": "none",
        "kana_glyphs": 0,
        "kanji_glyphs": 0,
        "has_counts": False,
        "name_hint": False,
        "taxonomy": TAXONOMY_UNKNOWN,
        "script_scope": SCRIPT_SCOPE_UNKNOWN,
        "kana_only": False,
    }


#: 公共只读空结果（调用方不要原地改它；需要改就 ``dict(EMPTY_ANALYSIS)``）
EMPTY_ANALYSIS: dict[str, Any] = _empty_analysis()


def _font_cmap_codepoints(font: Any) -> set[int]:
    """取一个 TTFont 面可用的全部 Unicode 码点（各 Unicode cmap 子表并集）。"""
    codes: set[int] = set()
    try:
        cmap_table = font["cmap"]
    except Exception:  # noqa: BLE001 - 没有 cmap 表
        return codes
    for table in getattr(cmap_table, "tables", None) or ():
        # 只要 Unicode 编码子表（platform 0；或 platform 3 的 unicode 子表经 isUnicode 判断）
        try:
            is_unicode = bool(table.isUnicode())
        except Exception:  # noqa: BLE001
            is_unicode = False
        if not is_unicode:
            continue
        cmap = getattr(table, "cmap", None) or {}
        codes.update(int(code) for code in cmap.keys() if isinstance(code, int))
    return codes


def analyze_font_file(path: str, *, font_number: int | None = None,
                      family_names: Iterable[Any] = ()) -> dict[str, Any]:
    """读字体文件（只读）→ 分类分析结果。

    ``font_number=None``：非 TTC 取面 0；TTC/OTC 合并所有面的 cmap（只要任意一面有汉字就算 body）。
    读不到 / 损坏 / 无 cmap → ``kind='unknown'``（不抛异常）。
    """
    result = _empty_analysis()
    try:
        from fontTools.ttLib import TTCollection, TTFont  # 延迟 import
    except Exception:  # noqa: BLE001 - 依赖缺失：无法定位，返回 unknown
        return result
    try:
        if not path or not os.path.isfile(path):
            return result
        codes: set[int] = set()
        if path.lower().endswith(".ttc"):
            collection = TTCollection(path, lazy=True)
            try:
                faces = list(collection.fonts or [])
                if font_number is not None:
                    faces = faces[font_number : font_number + 1]
                for face in faces:
                    codes.update(_font_cmap_codepoints(face))
            finally:
                try:
                    collection.close()
                except Exception:  # noqa: BLE001
                    pass
        else:
            font = TTFont(path, lazy=True, fontNumber=font_number or 0)
            try:
                codes.update(_font_cmap_codepoints(font))
            finally:
                try:
                    font.close()
                except Exception:  # noqa: BLE001
                    pass
        if not codes:
            return result
        classified = classify_cmap_codepoints(codes)
        result.update(classified)
        result["has_counts"] = True
    except Exception:  # noqa: BLE001 - 坏字体不拖垮导入/扫描
        return result
    return _finalize(result, name_hint=name_kana_hint(*family_names))


def _finalize(result: dict[str, Any], *, name_hint: Any = False) -> dict[str, Any]:
    """按**码点计数**重算 kind（不信任外部传入的 kind / source）。"""
    result["name_hint"] = bool(name_hint)
    if not result.get("has_counts"):
        result.update(kind="unknown", source="none", kana_glyphs=0, kanji_glyphs=0)
    else:
        kana = int(result.get("kana_glyphs") or 0)
        kanji = int(result.get("kanji_glyphs") or 0)
        result["kana_glyphs"], result["kanji_glyphs"] = kana, kanji
        # 与 classify_cmap_codepoints 完全相同的两支（顺序也相同）
        if kanji == 0 and kana >= KANA_MIN_GLYPHS:
            result.update(kind="kana_only", source="cmap")
        elif kanji >= BODY_MIN_KANJI:
            result.update(kind="body", source="cmap")
        else:
            result.update(kind="unknown", source="none")
    kind = result.get("kind")
    if kind == "kana_only":
        result["taxonomy"] = TAXONOMY_KANA_ONLY
        result["script_scope"] = SCRIPT_SCOPE_KANA_ONLY
        result["kana_only"] = True
    elif kind == "body":
        result["taxonomy"] = TAXONOMY_UNKNOWN
        result["script_scope"] = SCRIPT_SCOPE_FULL_CJK
        result["kana_only"] = False
    else:
        result["taxonomy"] = TAXONOMY_UNKNOWN
        result["script_scope"] = SCRIPT_SCOPE_UNKNOWN
        result["kana_only"] = False
    return result


# ---------------------------------------------------------------------------
# 导入时的解析（后端 _create_fonts_impl / _build_identity_fields 调用）
# ---------------------------------------------------------------------------
def classify_from_meta(
    meta: Mapping[str, Any] | None,
    *,
    family_names: Iterable[Any] = (),
    name_records: Iterable[Any] = (),
) -> dict[str, Any]:
    """字体库记录 + 已扫描/已上传文件元数据 → 分类分析结果。

    - ``script``：cmap 分析（``kind/source/kana_glyphs/kanji_glyphs``）；
    - 名字线索取 family / family_ja / family_zh / ps_names（+ 可选 name_records）。
    """
    result = _empty_analysis()
    meta = meta or {}
    script = meta.get("script")
    if isinstance(script, Mapping):
        counts = _script_counts(script)
        if counts is not None:
            result["has_counts"] = True
            result["kana_glyphs"], result["kanji_glyphs"] = counts
    names: list[Any] = list(family_names)
    extra_values: list[str] = []
    for rec in name_records or ():
        if isinstance(rec, Mapping):
            try:
                if int(rec.get("name_id", rec.get("nameId", -1))) in (1, 4, 6, 16):
                    extra_values.append(str(rec.get("value") or ""))
            except (TypeError, ValueError):
                continue
        elif isinstance(rec, (tuple, list)) and len(rec) in (4, 5):
            # (nid, plat, lang, value) / (nid, plat, enc, lang, value)
            if int(rec[0]) in (1, 4, 6, 16):
                extra_values.append(str(rec[-1] or ""))
    return _finalize(result, name_hint=name_kana_hint(*names, *extra_values))


# ---------------------------------------------------------------------------
# task-284：脚本码点计数的 payload 入口（网页端 backend-v1 同口径镜像）
# ---------------------------------------------------------------------------
def _non_negative_int(value: Any) -> int | None:
    """非负整数（拒绝 bool / 负数 / 小数 / 非数字字符串）；不合法 → None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        return None
    if number < 0 or number > MAX_SCRIPT_COUNT:
        return None
    return number


def _script_counts(source: Any) -> tuple[int, int] | None:
    """从脚本统计对象里读 ``(kana, kanji)``；两个数都必须合法，否则视为不可用。"""
    if not isinstance(source, Mapping):
        return None
    kana_raw = source.get("kana")
    if kana_raw is None:
        kana_raw = source.get("kana_glyphs")
    if kana_raw is None:
        kana_raw = source.get("kanaGlyphs")
    kanji_raw = source.get("kanji")
    if kanji_raw is None:
        kanji_raw = source.get("kanji_glyphs")
    if kanji_raw is None:
        kanji_raw = source.get("kanjiGlyphs")
    kana = _non_negative_int(kana_raw)
    kanji = _non_negative_int(kanji_raw)
    if kana is None or kanji is None:
        return None
    return kana, kanji


def analyze_script_payload(
    payload: Mapping[str, Any] | None,
    *,
    family_names: Iterable[Any] = (),
    name_records: Iterable[Any] = (),
) -> dict[str, Any]:
    """导入 payload 里的脚本统计 → 分析结果（与网页端 backend-v1 同口径）。

    - 读 ``script_glyphs`` / ``scriptGlyphs`` / ``script_analysis`` / ``scriptAnalysis``
      （键 ``kana``/``kanji`` 或 ``kana_glyphs``/``kanji_glyphs``）；
    - 两个计数都必须是合法非负整数 → 按阈值重算 kind（kana_only / body / unknown）；
      ``kind`` 字段即便被传了也不直接采信；
    - 没给/不合法 → ``unknown``（调用方保持不写，不抛错）。
    """
    payload = payload if isinstance(payload, Mapping) else {}
    result = _empty_analysis()
    for key in ("script_glyphs", "scriptGlyphs", "script_analysis", "scriptAnalysis"):
        counts = _script_counts(payload.get(key))
        if counts is not None:
            result["has_counts"] = True
            result["kana_glyphs"], result["kanji_glyphs"] = counts
            break
    names: list[Any] = list(family_names)
    extra_values: list[str] = []
    for rec in name_records or ():
        if isinstance(rec, Mapping):
            try:
                if int(rec.get("name_id", rec.get("nameId", -1))) in (1, 4, 6, 16):
                    extra_values.append(str(rec.get("value") or ""))
            except (TypeError, ValueError):
                continue
        elif isinstance(rec, (tuple, list)) and len(rec) in (4, 5):
            if int(rec[0]) in (1, 4, 6, 16):
                extra_values.append(str(rec[-1] or ""))
    return _finalize(result, name_hint=name_kana_hint(*names, *extra_values))


def resolve_update_script_scope(
    payload: Mapping[str, Any] | None,
    *,
    current_script_scope: Any,
    new_taxonomy: Any,
) -> int | None:
    """手动改分类（PUT taxonomy）时是否联动 ``script_scope``（见 ``_update_font_impl``）。

    - 只传了 ``taxonomy``（没显式传 ``script_scope``/``scriptScope``，也没传 ``kana_class``）；
    - ``taxonomy == 5`` → ``1``；``taxonomy != 5`` 且原 ``script_scope == 1`` → ``0``；
    - 其它 → ``None``（不动）。
    """
    payload = payload if isinstance(payload, Mapping) else {}
    if payload.get("script_scope") is not None or payload.get("scriptScope") is not None:
        return None
    if payload.get("kana_class") is not None:
        return None
    if new_taxonomy is None or current_script_scope is None:
        return None
    try:
        taxonomy_number = int(new_taxonomy)
        scope_number = int(current_script_scope)
    except (TypeError, ValueError):
        return None
    if taxonomy_number == TAXONOMY_KANA_ONLY and scope_number != SCRIPT_SCOPE_KANA_ONLY:
        return SCRIPT_SCOPE_KANA_ONLY
    if taxonomy_number != TAXONOMY_KANA_ONLY and scope_number == SCRIPT_SCOPE_KANA_ONLY:
        return SCRIPT_SCOPE_UNKNOWN
    return None


def resolve_import_classification(
    payload: Mapping[str, Any],
    *,
    analysis: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """决定导入记录的两个分类字段（``taxonomy`` / ``script_scope``）。

    返回 ``{"taxonomy": int|None, "script_scope": int|None, "auto": bool,
    "kind": str, "source": str, "name_hint": bool}``。

    * 调用方显式给了 ``taxonomy`` 或 ``script_scope``（任一，哪怕 0）→ 两个都不动（返回 None）；
    * 两个都没给 → 按分析结论自动写：kana_only → (5, 1)；body → (0, 2)；unknown → 不写。
    """
    payload = payload or {}
    has_taxonomy = payload.get("taxonomy") is not None
    has_scope = payload.get("script_scope") is not None or payload.get("scriptScope") is not None
    info = dict(analysis) if isinstance(analysis, Mapping) else _empty_analysis()
    if has_taxonomy or has_scope:
        return {"taxonomy": None, "script_scope": None, "auto": False, "kind": "manual",
                "source": "payload", "name_hint": bool(info.get("name_hint"))}
    kind = info.get("kind")
    if kind == "kana_only":
        return {"taxonomy": TAXONOMY_KANA_ONLY, "script_scope": SCRIPT_SCOPE_KANA_ONLY,
                "auto": True, "kind": kind, "source": str(info.get("source") or "cmap"),
                "name_hint": bool(info.get("name_hint"))}
    if kind == "body":
        return {"taxonomy": TAXONOMY_UNKNOWN, "script_scope": SCRIPT_SCOPE_FULL_CJK,
                "auto": True, "kind": kind, "source": str(info.get("source") or "cmap"),
                "name_hint": bool(info.get("name_hint"))}
    return {"taxonomy": None, "script_scope": None, "auto": False, "kind": "unknown",
            "source": str(info.get("source") or "none"),
            "name_hint": bool(info.get("name_hint"))}
