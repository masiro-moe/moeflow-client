"""术语库 LLM 流程（task-48）：选项规范化、run 级术语表、渲染、抽取校验、候选落库与自动审核。

设计依据：`_ebook_import_shots/REPORT-term-library-design.md` §5 / §7.4；用户 12:17 补充：
* ``review_mode="auto"``：LLM 摘录 → 校验/合并 → ``ingest_llm_terms`` → 自动 ``auto_accept_pending``
  （已审核 / locked / 人工条目冲突不覆盖，只记冲突）→ 本 run 后续页与后续 run 直接使用；
* ``review_mode="manual"``：摘录只进候选箱；本 run 只使用已审核术语（+ 可选的历史待审候选），
  审核采纳后由 `term_correction` 的 plan/apply 修正既有译文。

task-67（用户 2026-12-28 19:4x）：新增 ``mode="organize_only"``「仅整理术语库（不翻译）」：
* 不执行翻译、不写译文；只把摘录结果写入**待审核候选**（必须人工确认）；
* 强制 ``review_mode="manual"``：显式 ``auto`` 在 normalize 层直接报错，`GlossaryPlan` / `RunGlossary`
  再各兜一层（绕过 API 直接构造也不会自动采纳）；
* 由 `automation/term_organize.py` 提供专用提示词与逐页整理计划，本模块只负责候选入库
  （``RunGlossary.finish_organize_page``，复用 ``parse_extracted_terms`` + ``_process_extracted``）。

本模块只做「调用术语库 service + run 内状态 + 提示词文本」，**不建自己的术语表**：
service 由 `moeflow_client.terms.service` 提供（term-core），签名见 `TermServiceAdapter`。
Service 未就绪/异常时降级为空术语表，绝不阻断翻译。
"""

from __future__ import annotations

import importlib
import math
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
SERVICE_MODULE_NAME = "moeflow_client.terms.service"

GLOSSARY_MODES: tuple[str, ...] = ("off", "apply", "extract_apply", "organize_only")
#: task-67：仅整理术语库（不翻译、只写待审核候选）。必须人工确认审核。
GLOSSARY_ORGANIZE_MODE = "organize_only"
GLOSSARY_REVIEW_MODES: tuple[str, ...] = ("auto", "manual")
GLOSSARY_DEFAULT_MODE = "off"
GLOSSARY_DEFAULT_REVIEW_MODE = "manual"
GLOSSARY_DEFAULT_INCLUDE_PENDING = True
GLOSSARY_DEFAULT_MAX_ENTRIES = 80
GLOSSARY_MAX_ENTRIES = 200
#: 历史待审候选注入上限（设计 §5.3：limit=20）
GLOSSARY_PENDING_LIMIT = 20
#: 本 run 新词渲染上限（auto 模式；同 run 后续页统一用词）
GLOSSARY_RUN_NEW_RENDER_LIMIT = 30
#: 术语表渲染字面上限（防 prompt 膨胀；超出按排序截断并计 truncated_entries）
GLOSSARY_MAX_CHARS = 6000
#: 每页最多采信的 terms 条数（提示词要求 ≤12；校验层最多 20，超出截断）
GLOSSARY_MAX_TERMS_PER_PAGE = 20
#: 每页 evidence 上限
GLOSSARY_MAX_EVIDENCE = 3
#: 空术语表时 `{{glossary}}` 的默认文本
NO_GLOSSARY_TEXT = "（暂无术语表；保持新专名前后一致）"

CATEGORY_ORDER: tuple[str, ...] = (
    "character",
    "address",
    "place",
    "organization",
    "skill",
    "title",
    "item",
    "creature",
    "concept",
)
CATEGORY_PRIORITY: dict[str, int] = {name: index for index, name in enumerate(CATEGORY_ORDER)}
CATEGORY_LABELS: dict[str, str] = {
    "character": "角色",
    "address": "称呼",
    "place": "地名",
    "organization": "组织",
    "skill": "技能",
    "title": "头衔",
    "item": "道具",
    "creature": "生物",
    "concept": "概念",
}
#: LLM 偶尔给出中文/英文近义类别 → 归一到枚举
CATEGORY_SYNONYMS: dict[str, str] = {
    "角色": "character",
    "人物": "character",
    "人名": "character",
    "名字": "character",
    "person": "character",
    "name": "character",
    "character_name": "character",
    "称呼": "address",
    "称谓": "address",
    "call": "address",
    "appellation": "address",
    "地名": "place",
    "地点": "place",
    "场所": "place",
    "location": "place",
    "技能": "skill",
    "招式": "skill",
    "能力": "skill",
    "technique": "skill",
    "move": "skill",
    "组织": "organization",
    "势力": "organization",
    "团体": "organization",
    "org": "organization",
    "group": "organization",
    "faction": "organization",
    "头衔": "title",
    "称号": "title",
    "职位": "title",
    "rank": "title",
    "道具": "item",
    "物品": "item",
    "载具": "item",
    "item_name": "item",
    "object": "item",
    "生物": "creature",
    "种族": "creature",
    "怪物": "creature",
    "creature_name": "creature",
    "概念": "concept",
    "设定": "concept",
    "其他": "concept",
    "other": "concept",
    "term": "concept",
}

ROLE_KINDS: tuple[str, ...] = ("kinship", "respect", "intimate", "insult", "title", "neutral", "other")
ROLE_FORMALITIES: tuple[str, ...] = ("formal", "casual", "rough")
RELATION_KIND_LABELS: dict[str, str] = {
    "kinship": "亲属",
    "respect": "敬称",
    "intimate": "亲密",
    "insult": "贬称",
    "title": "头衔",
    "neutral": "中性",
    "other": "其他",
}
FORMALITY_LABELS: dict[str, str] = {"formal": "正式", "casual": "随意", "rough": "粗鲁"}
GENDER_LABELS: dict[str, str] = {
    "female": "女",
    "male": "男",
    "other": "其他",
    "unknown": "未知",
    "f": "女",
    "m": "男",
    "女": "女",
    "男": "男",
}


class GlossaryOptionsError(ValueError):
    """术语库选项非法（API 层 → 422；code 见 `.code`）。"""

    def __init__(self, message: str, code: str = "AUTOMATION_GLOSSARY_OPTIONS_INVALID"):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 文本归一化
# ---------------------------------------------------------------------------
def normalize_match(text: Any) -> str:
    """匹配/去重键：NFKC + 空白折叠 + lower（假名不折叠）。"""
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = re.sub(r"\s+", " ", value).strip()
    return value.casefold()


def compact_match(text: Any) -> str:
    """包含判断用：NFKC + 去掉所有空白 + lower（全半角/换行/大小写容错）。"""
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = re.sub(r"\s+", "", value)
    return value.casefold()


def _one_line(text: Any, limit: int = 120) -> str:
    """提示词/响应里的一行文本：去换行/控制符、折叠空白、截断。"""
    value = str(text if text is not None else "")
    value = value.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    value = "".join(ch for ch in value if ch >= " " or ch == " ")
    value = re.sub(r"\s+", " ", value).strip()
    if limit > 0 and len(value) > limit:
        value = value[:limit].rstrip() + "…"
    return value


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
        return int(num) if num.is_integer() else None
    text = str(value).strip()
    return int(text) if re.fullmatch(r"-?\d+", text) else None


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


# ---------------------------------------------------------------------------
# 选项（options.glossary）
# ---------------------------------------------------------------------------
def normalize_glossary_options(raw: Any) -> dict[str, Any]:
    """`options.glossary` → 规范化 dict；非法 → GlossaryOptionsError。

    字段：`mode`（off|apply|extract_apply|organize_only；`prepass` P0 未实现 → 422）、
    `review_mode`（auto|manual，缺省 manual）、`include_pending_candidates`（默认 True）、
    `max_entries`（0..200，默认 80）。未知字段忽略。

    task-67：`mode="organize_only"` 时必须人工确认审核 → 显式 `review_mode="auto"` 直接
    `GlossaryOptionsError`（code=`AUTOMATION_GLOSSARY_ORGANIZE_REVIEW_REQUIRED`），缺省/`manual`
    一律归一为 `manual`。
    """
    if raw is None:
        return {
            "mode": GLOSSARY_DEFAULT_MODE,
            "review_mode": GLOSSARY_DEFAULT_REVIEW_MODE,
            "include_pending_candidates": GLOSSARY_DEFAULT_INCLUDE_PENDING,
            "max_entries": GLOSSARY_DEFAULT_MAX_ENTRIES,
        }
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump()
    if not isinstance(raw, dict):
        raise GlossaryOptionsError("options.glossary 必须是对象 {mode, review_mode, include_pending_candidates, max_entries}")

    mode = str(raw.get("mode") if raw.get("mode") is not None else GLOSSARY_DEFAULT_MODE).strip().lower()
    if mode == "prepass":
        raise GlossaryOptionsError(
            "options.glossary.mode='prepass'（翻译前预抽取）P0 尚未实现；请改用 extract_apply / apply / off",
            "AUTOMATION_GLOSSARY_MODE_INVALID",
        )
    if mode not in GLOSSARY_MODES:
        raise GlossaryOptionsError(
            f"options.glossary.mode 不合法：{raw.get('mode')!r}（可选：{' / '.join(GLOSSARY_MODES)}）",
            "AUTOMATION_GLOSSARY_MODE_INVALID",
        )

    review_raw = raw.get("review_mode")
    review_mode = str(review_raw if review_raw is not None else GLOSSARY_DEFAULT_REVIEW_MODE).strip().lower()
    if mode == GLOSSARY_ORGANIZE_MODE and review_mode == "auto":
        raise GlossaryOptionsError(
            "仅整理术语库（不翻译）必须人工确认审核：review_mode 固定为 manual，不支持 auto；"
            "整理结果只进入候选审核箱，待你确认后才会进入术语库",
            "AUTOMATION_GLOSSARY_ORGANIZE_REVIEW_REQUIRED",
        )
    if review_mode not in GLOSSARY_REVIEW_MODES:
        raise GlossaryOptionsError(
            f"options.glossary.review_mode 不合法：{review_raw!r}（可选：{' / '.join(GLOSSARY_REVIEW_MODES)}）"
        )
    if mode == GLOSSARY_ORGANIZE_MODE:
        review_mode = "manual"  # 双保险：organize_only 永远走人工审核

    pending_raw = raw.get("include_pending_candidates", GLOSSARY_DEFAULT_INCLUDE_PENDING)
    if isinstance(pending_raw, bool):
        include_pending = pending_raw
    elif isinstance(pending_raw, (int, float)) and pending_raw in (0, 1):
        include_pending = bool(pending_raw)
    elif isinstance(pending_raw, str) and pending_raw.strip().lower() in {"true", "false", "1", "0"}:
        include_pending = pending_raw.strip().lower() in {"true", "1"}
    else:
        raise GlossaryOptionsError("options.glossary.include_pending_candidates 必须是布尔值")

    max_raw = raw.get("max_entries", GLOSSARY_DEFAULT_MAX_ENTRIES)
    if max_raw is None:
        max_raw = GLOSSARY_DEFAULT_MAX_ENTRIES
    if isinstance(max_raw, bool):
        raise GlossaryOptionsError("options.glossary.max_entries 必须是 0~200 的整数")
    max_entries = _as_int(max_raw)
    if max_entries is None or not (0 <= max_entries <= GLOSSARY_MAX_ENTRIES):
        raise GlossaryOptionsError(
            f"options.glossary.max_entries 必须是 0~{GLOSSARY_MAX_ENTRIES} 的整数，收到 {max_raw!r}"
        )

    return {
        "mode": mode,
        "review_mode": review_mode,
        "include_pending_candidates": include_pending,
        "max_entries": max_entries,
    }


@dataclass
class GlossaryPlan:
    """run 解析后的术语库计划（effective）。"""

    mode: str = "off"
    review_mode: str = "manual"
    include_pending_candidates: bool = True
    max_entries: int = 80
    #: 客户端 / 预设是否显式给出了 glossary（决定 run 请求 echo 是否包含 glossary）
    requested: bool = False
    requested_mode: str | None = None
    #: 降级原因：text_llm（extract_apply→apply）/ no_translate_step（无翻译步→off）
    downgraded: str | None = None

    def __post_init__(self) -> None:
        # task-67：仅整理术语库必须人工确认审核（即使绕过 normalize 直接构造 plan 也强制 manual）
        if self.mode == GLOSSARY_ORGANIZE_MODE:
            self.review_mode = "manual"

    @property
    def apply_on(self) -> bool:
        return self.mode in ("apply", "extract_apply")

    @property
    def extract_on(self) -> bool:
        return self.mode == "extract_apply"

    @property
    def organize_on(self) -> bool:
        """task-67：仅整理术语库（不翻译）。apply_on / extract_on 保持 False（不注入翻译、不走译文校验）。"""
        return self.mode == GLOSSARY_ORGANIZE_MODE

    def echo(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "mode": self.mode,
            "review_mode": self.review_mode,
            "include_pending_candidates": self.include_pending_candidates,
            "max_entries": self.max_entries,
        }
        if self.organize_on:
            out["organize_only"] = True
        if self.requested_mode is not None and self.requested_mode != self.mode:
            out["requested_mode"] = self.requested_mode
        if self.downgraded:
            out["downgraded"] = self.downgraded
        return out


def resolve_glossary_plan(
    raw: Any,
    *,
    requested: bool,
    translate_on: bool,
    translate_tool: str | None,
) -> GlossaryPlan:
    """把请求/预设里的 glossary 解析为 effective GlossaryPlan（含 text_llm 降级）。

    * 缺省/None → off（旧客户端/旧预设零影响）；
    * `text_llm`：`extract_apply` → `apply`（文字翻译不摘录；P0）；
    * 没有翻译步：任何非 off → off（`downgraded="no_translate_step"`）。
    * `organize_only`：自身即替代翻译的「仅整理」模式，**不因 text_llm/无翻译步而降级**
      （API 层会要求保留 translate 步以确定目标语言/模型/多模态或文字方式；见 `_validate_run`）。
    """
    normalized = normalize_glossary_options(raw)
    plan = GlossaryPlan(**normalized)
    plan.requested = bool(requested)
    plan.requested_mode = normalized["mode"] if requested else None
    if plan.organize_on:
        # 仅整理不支持「无翻译步」降级/文字降级：它不翻译，只借 translate 步确定目标语言与输入方式
        plan.review_mode = "manual"
        return plan
    if not translate_on:
        if plan.mode != "off":
            plan.mode = "off"
            plan.downgraded = "no_translate_step"
        return plan
    if translate_tool == "text_llm" and plan.mode == "extract_apply":
        plan.mode = "apply"
        plan.downgraded = "text_llm"
    return plan


def glossary_off_snapshot(plan: GlossaryPlan) -> dict[str, Any]:
    """mode=off / 未启用时的 run 术语库统计块（供前端统一读取）。"""
    base: dict[str, Any] = {
        "enabled": False,
        "available": None,
        "mode": plan.mode,
        "review_mode": plan.review_mode,
        "organize_only": bool(plan.organize_on),
        "include_pending_candidates": plan.include_pending_candidates,
        "max_entries": plan.max_entries,
    }
    if plan.requested:
        base["requested_mode"] = plan.requested_mode
    if plan.downgraded:
        base["downgraded"] = plan.downgraded
    return base


# ---------------------------------------------------------------------------
# 类别 / 别名 / 关系 / 证据 / terms[] 校验
# ---------------------------------------------------------------------------
def normalize_category(raw: Any) -> tuple[str, bool]:
    """类别归一：返回 `(枚举值, 是否被修正)`；未知/空 → concept。"""
    text = str(raw or "").strip().lower()
    if text in CATEGORY_PRIORITY:
        return text, False
    mapped = CATEGORY_SYNONYMS.get(text)
    if mapped:
        return mapped, True
    return "concept", bool(text)


def _clean_aliases(raw: Any, source: str, *, limit: int = 8) -> list[str]:
    out: list[str] = []
    if not isinstance(raw, (list, tuple)):
        return out
    source_norm = normalize_match(source)
    for item in raw:
        if not isinstance(item, str):
            continue
        alias = _one_line(item, 120)
        if not alias or normalize_match(alias) == source_norm:
            continue
        if alias in out:
            continue
        out.append(alias)
        if len(out) >= limit:
            break
    return out


def _clean_relation(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    speaker = _one_line(raw.get("speaker"), 120) or None
    addressee = _one_line(raw.get("addressee"), 120) or None
    kind_raw = str(raw.get("kind") or "").strip().lower()
    formality_raw = str(raw.get("formality") or "").strip().lower()
    if not speaker and not addressee and not kind_raw and not formality_raw:
        return None
    kind = kind_raw if kind_raw in ROLE_KINDS else "other"
    formality = formality_raw if formality_raw in ROLE_FORMALITIES else "casual"
    rel: dict[str, Any] = {
        "speaker": speaker,
        "addressee": addressee,
        "kind": kind,
        "formality": formality,
    }
    target = _one_line(raw.get("target"), 120)
    if target:
        rel["target"] = target
    return rel


def _clean_relations(
    raw_role: Any, raw_relations: Any, category: str
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """关系归一：仅 category=address 采信；`role` 单条 + `relations` 列表合并去重（≤4）。"""
    if category != "address":
        return [], None
    candidates: list[Any] = []
    if isinstance(raw_role, dict):
        candidates.append(raw_role)
    if isinstance(raw_relations, list):
        candidates.extend(item for item in raw_relations if isinstance(item, dict))
    out: list[dict[str, Any]] = []
    for raw in candidates:
        rel = _clean_relation(raw)
        if rel is None:
            continue
        if rel in out:
            continue
        out.append(rel)
        if len(out) >= 4:
            break
    return out, (out[0] if out else None)


def _clean_evidence(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw, (list, tuple)):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        ev: dict[str, Any] = {}
        index = _as_int(item.get("i"))
        if index is not None:
            ev["i"] = index
        quote = _one_line(item.get("quote"), 40)
        if quote:
            ev["quote"] = quote
        for key in ("fid", "file_id", "slid"):
            if isinstance(item.get(key), str) and item[key].strip():
                ev[key] = _one_line(item[key], 80)
        page = _as_int(item.get("page"))
        if page is not None:
            ev["page"] = page
        if not ev:
            continue
        out.append(ev)
        if len(out) >= GLOSSARY_MAX_EVIDENCE:
            break
    return out


def merge_evidence(*lists: Iterable[dict[str, Any]], limit: int = GLOSSARY_MAX_EVIDENCE) -> list[dict[str, Any]]:
    """合并证据：按 (i, quote, page) 去重，保留顺序，最多 limit 条。"""
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for items in lists:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            key = (item.get("i"), item.get("quote"), item.get("page"), item.get("fid"))
            if key in seen:
                continue
            seen.add(key)
            out.append(dict(item))
            if len(out) >= limit:
                return out
    return out


@dataclass
class ParsedTerms:
    items: list[dict[str, Any]] = field(default_factory=list)
    invalid: int = 0
    truncated: int = 0
    fixed: int = 0
    duplicates: int = 0
    variant_notes: list[dict[str, Any]] = field(default_factory=list)


def _confidence(value: Any, *, default: float = 0.5) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    if num > 1.0 and num <= 100.0 and float(num).is_integer():  # 容错：模型给百分数（如 90）
        num = num / 100.0
    return max(0.0, min(1.0, num))


def _add_variant(item: dict[str, Any], target: str, confidence: float) -> None:
    """记录同页/同 run 的异译名（variants[{target,count,confidence}]，不含主 target）。"""
    variants = item.setdefault("variants", [])
    for entry in variants:
        if normalize_match(entry.get("target")) == normalize_match(target):
            entry["count"] = int(entry.get("count") or 1) + 1
            entry["confidence"] = max(float(entry.get("confidence") or 0.0), confidence)
            return
    variants.append({"target": target, "count": 1, "confidence": confidence})


def parse_extracted_terms(raw_terms: Any, *, max_terms: int = GLOSSARY_MAX_TERMS_PER_PAGE) -> ParsedTerms:
    """校验/规范化 LLM 输出的 `terms[]`（单页）。

    * 非 list（None 除外）→ invalid+1；单项非法（source/target 空或超长）→ 丢弃并 invalid+1；
    * category 枚举外 → concept（fixed+1）；aliases 去重去 source ≤8；address 才采信 role/relations；
    * confidence 0~1（缺省 0.5）；evidence ≤3（i + quote ≤40）；
    * 同页重复 source → 合并证据/别名、计 duplicates；target 不同 → 记 variant（保留首个 target）；
    * 超过 max_terms 条 → truncated。
    """
    result = ParsedTerms()
    if raw_terms is None:
        return result
    if not isinstance(raw_terms, list):
        result.invalid += 1
        return result
    seen: dict[str, dict[str, Any]] = {}
    for raw in raw_terms:
        if len(result.items) >= max_terms:
            result.truncated += 1
            continue
        if not isinstance(raw, dict):
            result.invalid += 1
            continue
        raw_source = raw.get("source")
        raw_target = raw.get("target")
        if not isinstance(raw_source, str) or not isinstance(raw_target, str):
            result.invalid += 1
            continue
        source = _one_line(raw_source, 0).strip()
        target = _one_line(raw_target, 0).strip()
        if not source or not target or len(source) > 120 or len(target) > 120:
            result.invalid += 1
            continue
        category, fixed_cat = normalize_category(raw.get("category"))
        if fixed_cat:
            result.fixed += 1
        aliases = _clean_aliases(raw.get("aliases"), source)
        confidence = _confidence(raw.get("confidence"))
        relations, role = _clean_relations(raw.get("role"), raw.get("relations"), category)
        evidence = _clean_evidence(raw.get("evidence"))
        gender_raw = str(raw.get("gender") or "").strip().lower()
        gender = gender_raw if gender_raw in GENDER_LABELS else ""
        note = _one_line(raw.get("note"), 200)
        key = normalize_match(source)
        existing = seen.get(key)
        if existing is not None:
            existing["evidence"] = merge_evidence(existing.get("evidence") or [], evidence)
            merged_aliases = list(existing.get("aliases") or [])
            for alias in aliases:
                if alias not in merged_aliases and normalize_match(alias) != key:
                    merged_aliases.append(alias)
            existing["aliases"] = merged_aliases[:8]
            if gender and not existing.get("gender"):
                existing["gender"] = gender
            if note and not existing.get("note"):
                existing["note"] = note
            result.duplicates += 1
            if normalize_match(existing["target"]) != normalize_match(target):
                result.variant_notes.append(
                    {"source": existing["source"], "target": existing["target"], "variant": target, "confidence": confidence}
                )
                _add_variant(existing, target, confidence)
            continue
        item: dict[str, Any] = {
            "source": source,
            "target": target,
            "aliases": aliases,
            "category": category,
            "relations": relations,
            "role": role,
            "confidence": confidence,
            "evidence": evidence,
        }
        if gender:
            item["gender"] = gender
        if note:
            item["note"] = note
        seen[key] = item
        result.items.append(item)
    return result


# ---------------------------------------------------------------------------
# 术语库 service 适配（term-core `moeflow_client.terms.service`）
# ---------------------------------------------------------------------------
_SERVICE_OVERRIDE: Any = None


def set_term_service(module: Any) -> None:
    """测试/嵌入注入 service 模块（None 恢复为真实导入）。"""
    global _SERVICE_OVERRIDE
    _SERVICE_OVERRIDE = module


def _load_service_module() -> Any:
    if _SERVICE_OVERRIDE is not None:
        return _SERVICE_OVERRIDE
    try:
        module = importlib.import_module(SERVICE_MODULE_NAME)
    except Exception:  # noqa: BLE001 - service 未就绪/导入失败 → 降级
        return None
    if not hasattr(module, "resolve_effective_glossary") or not hasattr(module, "ingest_llm_terms"):
        return None
    return module


def _proposal_items(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        for key in ("items", "proposals", "entries", "results"):
            value = raw.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


class TermServiceAdapter:
    """`moeflow_client.terms.service` 的薄适配层；未就绪 → available=False（全部空操作）。"""

    def __init__(self, module: Any | None = None):
        self.module = module if module is not None else _load_service_module()

    @property
    def available(self) -> bool:
        return self.module is not None

    def _fn(self, name: str) -> Any:
        return getattr(self.module, name, None) if self.module is not None else None

    # -- 读取 ---------------------------------------------------------------
    def resolve(self, db: Any, pid: str, target_language: str) -> dict[str, Any]:
        fn = self._fn("resolve_effective_glossary")
        if fn is None:
            raise RuntimeError("术语库 service 不可用（resolve_effective_glossary）")
        raw = fn(db, pid, target_language)
        if isinstance(raw, list):
            return {"entries": raw, "revision": None, "entry_count": len(raw)}
        return raw if isinstance(raw, dict) else {"entries": [], "revision": None, "entry_count": 0}

    def pending(self, db: Any, pid: str, target_language: str, *, limit: int = GLOSSARY_PENDING_LIMIT) -> list[dict[str, Any]]:
        fn = self._fn("list_pending_proposals")
        if fn is None:
            return []
        return _proposal_items(fn(db, pid, target_language, limit=limit))

    def proposal_counts(self, db: Any, pid: str, target_language: str) -> dict[str, int]:
        """`{pending, accepted, rejected, merged, total}`；`list_term_proposals` 不可用时回退 pending 列表。"""
        fn = self._fn("list_term_proposals")
        if fn is not None:
            try:
                raw = fn(db, pid, target_language, status=None, limit=1, include_evidence=False)
                if isinstance(raw, dict) and isinstance(raw.get("counts"), dict):
                    counts = raw["counts"]
                    return {key: int(counts.get(key, 0) or 0) for key in ("pending", "accepted", "rejected", "merged", "total")}
            except Exception:  # noqa: BLE001 - 兼容旧实现，回退 pending 列表
                fn = None
        try:
            pending = self.pending(db, pid, target_language, limit=GLOSSARY_MAX_ENTRIES)
        except Exception:  # noqa: BLE001
            pending = []
        return {"pending": len(pending), "accepted": 0, "rejected": 0, "merged": 0, "total": len(pending)}

    def known_proposals(
        self, db: Any, pid: str, target_language: str, *, max_items: int = 2500
    ) -> tuple[list[dict[str, Any]], str | None]:
        """纠错旧译数据源：所有状态的候选（含 variants）+ accepted_entry；返回 `(items, warning)`。"""
        fn = self._fn("list_term_proposals")
        if fn is not None:
            items: list[dict[str, Any]] = []
            offset = 0
            page_size = 500
            try:
                while offset < max_items:
                    raw = fn(
                        db,
                        pid,
                        target_language,
                        status=None,
                        limit=page_size,
                        offset=offset,
                        include_evidence=False,
                    )
                    if isinstance(raw, dict):
                        batch = _proposal_items(raw.get("items"))
                        counts = raw.get("counts") if isinstance(raw.get("counts"), dict) else {}
                        total = int(counts.get("total") or 0)
                    else:
                        batch = _proposal_items(raw)
                        total = 0
                    items.extend(batch)
                    if len(batch) < page_size:
                        break
                    offset += page_size
                    if total and offset >= total:
                        break
                return items, None
            except Exception as exc:  # noqa: BLE001 - 回退 pending
                warning = f"读取已采纳候选失败（{type(exc).__name__}），旧译识别仅使用待审候选 variants"
            else:  # pragma: no cover
                warning = None
        else:
            warning = "术语库未提供 list_term_proposals：旧译识别仅使用待审候选 variants"
        try:
            pending = self.pending(db, pid, target_language, limit=GLOSSARY_MAX_ENTRIES)
        except Exception:  # noqa: BLE001
            pending = []
        return pending, warning

    # -- 写入 ---------------------------------------------------------------
    def ingest(
        self,
        db: Any,
        pid: str,
        target_language: str,
        run_id: str,
        items: list[dict[str, Any]],
        *,
        fid: str | None = None,
        page: int | None = None,
    ) -> dict[str, Any]:
        fn = self._fn("ingest_llm_terms")
        if fn is None:
            raise RuntimeError("术语库 service 不可用（ingest_llm_terms）")
        raw = fn(db, pid, target_language, run_id, items, fid=fid, page=page)
        return raw if isinstance(raw, dict) else {"created": 0, "updated": 0, "proposals": []}

    def auto_accept_pending(
        self,
        db: Any,
        pid: str,
        target_language: str,
        *,
        run_id: str,
        conflict_policy: str = "replace",
        protect_human: bool = True,
    ) -> dict[str, Any]:
        fn = self._fn("auto_accept_pending")
        if fn is not None:
            raw = fn(
                db,
                pid,
                target_language,
                run_id=run_id,
                conflict_policy=conflict_policy,
                protect_human=protect_human,
            )
            return raw if isinstance(raw, dict) else {"accepted": 0, "skipped": 0, "failed": 0, "results": []}
        # 回退：accept_proposals(run_id=...)
        return self.accept(
            db,
            pid,
            target_language,
            ids=None,
            run_id=run_id,
            conflict_policy=conflict_policy,
            protect_human=protect_human,
        )

    def accept(
        self,
        db: Any,
        pid: str,
        target_language: str,
        *,
        ids: list[str] | None = None,
        run_id: str | None = None,
        conflict_policy: str = "replace",
        protect_human: bool = True,
    ) -> dict[str, Any]:
        fn = self._fn("accept_proposals")
        if fn is None:
            raise RuntimeError("术语库 service 不可用（accept_proposals）")
        kwargs: dict[str, Any] = {
            "target_language": target_language,
            "conflict_policy": conflict_policy,
            "protect_human": protect_human,
        }
        if ids is not None:
            kwargs["proposal_ids"] = list(ids)
        if run_id is not None:
            kwargs["run_id"] = run_id
        raw = fn(db, pid, **kwargs)
        return raw if isinstance(raw, dict) else {"accepted": 0, "skipped": 0, "failed": 0, "results": []}


# ---------------------------------------------------------------------------
# 条目归一 / 渲染
# ---------------------------------------------------------------------------
def _entry_keys(source: str, aliases: Iterable[str]) -> tuple[set[str], set[str]]:
    """返回 `(identity_keys, compact_keys)`：source+aliases 的归一键与包含匹配键。"""
    identity: set[str] = set()
    compact: set[str] = set()
    for value in [source, *list(aliases or [])]:
        norm = normalize_match(value)
        comp = compact_match(value)
        if norm:
            identity.add(norm)
        if comp:
            compact.add(comp)
    return identity, compact


def _relations_from_record(raw_relations: Any, raw_role: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    candidates: list[Any] = []
    if isinstance(raw_relations, list):
        candidates.extend(item for item in raw_relations if isinstance(item, dict))
    if isinstance(raw_role, dict):
        candidates.append(raw_role)
    for raw in candidates:
        speaker = _one_line(raw.get("speaker"), 120) or None
        addressee = _one_line(raw.get("addressee"), 120) or None
        kind_raw = str(raw.get("kind") or "").strip().lower()
        formality_raw = str(raw.get("formality") or "").strip().lower()
        if not speaker and not addressee and not kind_raw and not formality_raw:
            continue
        rel: dict[str, Any] = {
            "speaker": speaker,
            "addressee": addressee,
            "kind": kind_raw if kind_raw in ROLE_KINDS else ("other" if kind_raw else ""),
            "formality": formality_raw if formality_raw in ROLE_FORMALITIES else ("casual" if formality_raw else ""),
        }
        target = _one_line(raw.get("target"), 120)
        if target:
            rel["target"] = target
        note = _one_line(raw.get("note"), 80)
        if note:
            rel["note"] = note
        if rel not in out:
            out.append(rel)
        if len(out) >= 4:
            break
    return out


def entry_from_record(rec: Any, *, kind: str = "approved") -> dict[str, Any] | None:
    """resolver 条目 / pending 候选 / LLM 摘录 → 内部统一条目。"""
    if not isinstance(rec, dict):
        return None
    source = _one_line(rec.get("source"), 120)
    target = _one_line(rec.get("target"), 120)
    if not source or not target:
        return None
    aliases = _clean_aliases(rec.get("aliases"), source)
    category, _fixed = normalize_category(rec.get("category"))
    relations = _relations_from_record(rec.get("relations"), rec.get("role"))
    if kind == "pending":
        # 只有 address 采信关系；其它类别（历史数据）保留但不渲染
        relations = [rel for rel in relations if category == "address"] or relations
    identity, compact = _entry_keys(source, aliases)
    variants: list[dict[str, Any]] = []
    raw_variants = rec.get("variants")
    if isinstance(raw_variants, list):
        for item in raw_variants:
            if isinstance(item, dict) and str(item.get("target") or "").strip():
                variants.append(
                    {
                        "target": _one_line(item.get("target"), 120),
                        "count": int(item.get("count") or 1),
                        "confidence": _confidence(item.get("confidence")),
                    }
                )
    evidence = rec.get("evidence") if isinstance(rec.get("evidence"), list) else []
    entry: dict[str, Any] = {
        "source": source,
        "target": target,
        "aliases": aliases,
        "category": category,
        "relations": relations,
        "locked": _truthy(rec.get("locked")),
        "origin": rec.get("origin") or ("llm" if kind == "run_new" else None),
        "note": _one_line(rec.get("note"), 200),
        "gender": str(rec.get("gender") or "").strip().lower(),
        "priority": rec.get("priority"),
        "evidence": [dict(item) for item in evidence if isinstance(item, dict)],
        "variants": variants,
        "source_key": str(rec.get("source_key") or normalize_match(source)),
        "id": str(rec.get("id") or ""),
        "_identity": identity,
        "_compact": compact,
        "_pending": kind == "pending",
        "_run_new": kind == "run_new",
        "_accepted": False,
        "_confirmed": False,
        "_proposal_id": str(rec.get("id") or ""),
    }
    return entry


def _entry_sort_key(item: tuple[dict[str, Any], str]) -> tuple[Any, ...]:
    entry, kind = item
    priority = entry.get("priority")
    try:
        priority_num = int(priority) if priority is not None else 999
    except (TypeError, ValueError):
        priority_num = 999
    kind_rank = 1 if kind == "pending" else 0
    category = entry.get("category") or "concept"
    return (
        0 if entry.get("locked") else 1,
        CATEGORY_PRIORITY.get(category, 99),
        kind_rank,
        priority_num,
        normalize_match(entry.get("source")),
    )


def _format_relation(rel: dict[str, Any]) -> str:
    speaker = _one_line(rel.get("speaker"), 60)
    addressee = _one_line(rel.get("addressee"), 60)
    location = ""
    if speaker and addressee:
        location = f"{speaker}→{addressee}"
    elif speaker:
        location = f"{speaker}→?"
    elif addressee:
        location = f"?→{addressee}"
    kind = str(rel.get("kind") or "").strip().lower()
    formality = str(rel.get("formality") or "").strip().lower()
    kind_label = RELATION_KIND_LABELS.get(kind, "")
    formality_label = FORMALITY_LABELS.get(formality, "")
    manner = "·".join(part for part in (kind_label, formality_label) if part)
    parts = [part for part in (location, manner) if part]
    if not parts and rel.get("note"):
        parts.append(_one_line(rel.get("note"), 40))
    return "，".join(parts)


def _render_entry_line(entry: dict[str, Any], kind: str, *, relation_limit: int = 2) -> str:
    tags: list[str] = []
    if entry.get("locked"):
        tags.append("[锁定]")
    if kind == "pending":
        tags.append("[候选]")
    elif kind == "run_new":
        tags.append("[本次新词]")
    category = entry.get("category") or "concept"
    tags.append(f"[{CATEGORY_LABELS.get(category, '概念')}]")
    line = f"{''.join(tags)} {_one_line(entry.get('source'), 80)} → {_one_line(entry.get('target'), 80)}"
    details: list[str] = []
    aliases = [alias for alias in (entry.get("aliases") or []) if alias][:4]
    if aliases:
        details.append("别名：" + "、".join(_one_line(alias, 40) for alias in aliases))
    relations = entry.get("relations") or []
    if category == "address" and relations:
        rendered: list[str] = []
        for rel in relations:
            if not isinstance(rel, dict):
                continue
            text = _format_relation(rel)
            if text and text not in rendered:
                rendered.append(text)
            if len(rendered) >= relation_limit:
                break
        details.extend(rendered)
    gender = str(entry.get("gender") or "").strip().lower()
    if gender:
        details.append("性别：" + GENDER_LABELS.get(gender, _one_line(gender, 8)))
    note = _one_line(entry.get("note"), 60)
    if note:
        details.append("备注：" + note)
    if details:
        line += "（" + "；".join(details) + "）"
    return line


# ---------------------------------------------------------------------------
# Run 级术语表
# ---------------------------------------------------------------------------
def _empty_counters() -> dict[str, int]:
    return {
        "pages": 0,
        "extract_pages": 0,
        "extract_failed_pages": 0,
        # task-67：仅整理术语库（不翻译）专用计数
        "organize_pages": 0,
        "organize_skipped": 0,
        "organize_skipped_no_translation": 0,
        "organize_skipped_no_source": 0,
        "invalid_terms": 0,
        "fixed_terms": 0,
        "duplicate_terms": 0,
        "truncated_terms": 0,
        "variant_terms": 0,
        "conflict_terms": 0,
        "approved_reused": 0,
        "matched_boxes": 0,
        "missed_boxes": 0,
        "run_entries": 0,
        "new_candidates": 0,
        "ingest_created": 0,
        "ingest_updated": 0,
        "auto_accepted": 0,
        "auto_skipped": 0,
        "auto_failed": 0,
        "pending_auto_accepted": 0,
        "pending_confirmed": 0,
        "service_errors": 0,
    }


class RunGlossary:
    """一次 run 的术语表：已审核（resolver）+ 历史待审候选 + 本 run 新词。

    * 初始化时 load 生效术语（按目标语言；项目 + 项目集由 resolver 负责）；按源文匹配裁剪 + 预算；
    * 每页翻译后调 `finish_page`：校验使用情况 → 处理 `terms[]` → `ingest_llm_terms` → auto 采纳；
    * 不直接写 SQL：所有落库经 `TermServiceAdapter`。
    """

    def __init__(
        self,
        *,
        db: Any,
        project_id: str,
        target_language: str,
        run_id: str,
        plan: GlossaryPlan,
        page_texts: Iterable[str] | None = None,
        adapter: TermServiceAdapter | None = None,
    ):
        self.db = db
        self.project_id = project_id
        self.target_language = target_language
        self.run_id = run_id
        self.plan = plan
        self.mode = plan.mode
        # task-67：organize_only 永远人工审核（即使 plan 被手工构造/篡改）
        self.review_mode = "manual" if plan.organize_on else plan.review_mode
        self.max_entries = plan.max_entries
        self.include_pending_candidates = plan.include_pending_candidates
        self.adapter = adapter if adapter is not None else TermServiceAdapter()
        self.available = bool(self.adapter.available)
        self.revision: str | None = None
        self.warnings: list[str] = []
        self.conflicts: list[dict[str, Any]] = []
        self.missed: list[dict[str, Any]] = []
        self._auto_attempted_ids: set[str] = set()
        #: 全部已审核（用于冲突判断/待审去重），以及按预算筛选后要注入的已审核
        self.approved_all: list[dict[str, Any]] = []
        self.approved: list[dict[str, Any]] = []
        self.pending: list[dict[str, Any]] = []
        self.run_new: dict[str, dict[str, Any]] = {}
        self.pending_seeded = 0
        self._approved_all_map: dict[str, dict[str, Any]] = {}
        self._pending_map: dict[str, dict[str, Any]] = {}
        self._run_map: dict[str, dict[str, Any]] = {}
        self._page_texts_available = False
        self._page_text_compact = ""
        #: 已审核条目因 max_entries 预算被裁掉的数量（计入 truncated_entries）
        self._approved_truncated_by_count = 0
        self.counters: dict[str, int] = _empty_counters()
        if self.plan.apply_on or self.plan.extract_on or self.plan.organize_on:
            texts = [str(text or "") for text in (page_texts or [])]
            texts = [text for text in texts if text.strip()]
            if texts:
                self._page_texts_available = True
                self._page_text_compact = "\n".join(compact_match(text) for text in texts)
            self._load()

    @classmethod
    def from_records(
        cls,
        *,
        plan: GlossaryPlan,
        approved: Iterable[dict[str, Any]] = (),
        pending: Iterable[dict[str, Any]] = (),
        revision: str | None = None,
    ) -> "RunGlossary":
        """只读预览/测试：用给定条目构造 RunGlossary（不连 service、不写库）。"""
        obj = cls.__new__(cls)
        obj.db = None
        obj.project_id = ""
        obj.target_language = ""
        obj.run_id = "preview"
        obj.plan = plan
        obj.mode = plan.mode
        obj.review_mode = "manual" if plan.organize_on else plan.review_mode
        obj.max_entries = plan.max_entries
        obj.include_pending_candidates = plan.include_pending_candidates
        obj.adapter = TermServiceAdapter.__new__(TermServiceAdapter)
        obj.adapter.module = None
        obj.available = True
        obj.revision = revision
        obj.warnings = []
        obj.conflicts = []
        obj.missed = []
        obj._auto_attempted_ids = set()
        obj.approved_all = []
        obj.approved = []
        obj.pending = []
        obj.run_new = {}
        obj.pending_seeded = 0
        obj._approved_all_map = {}
        obj._pending_map = {}
        obj._run_map = {}
        obj._page_texts_available = False
        obj._page_text_compact = ""
        obj._approved_truncated_by_count = 0
        obj.counters = _empty_counters()
        for rec in approved or []:
            entry = entry_from_record(rec, kind="approved")
            if entry is not None:
                obj.approved_all.append(entry)
        approved_entries = list(obj.approved_all)
        if obj.max_entries <= 0:
            approved_entries = []
        obj.approved = approved_entries[: obj.max_entries]
        obj._approved_truncated_by_count = max(0, len(obj.approved_all) - len(obj.approved))
        for rec in pending or []:
            entry = entry_from_record(rec, kind="pending")
            if entry is None:
                continue
            if not entry.get("id"):
                entry["id"] = f"sample_{len(obj.pending) + 1}"
                entry["_proposal_id"] = entry["id"]
            if any(key in {k for item in obj.approved for k in item["_identity"]} for key in entry["_identity"]):
                continue
            obj.pending.append(entry)
        obj.pending_seeded = len(obj.pending)
        obj._approved_all_map = obj._build_index(obj.approved_all)
        obj._pending_map = obj._build_index(obj.pending)
        return obj

    # -- 加载 ---------------------------------------------------------------
    def _load(self) -> None:
        if not self.available:
            self.warnings.append(
                "术语库服务不可用：本次按空术语表继续"
                + ("（仅整理术语库：无法写入候选）" if self.plan.organize_on else "（翻译不受影响）")
            )
            self.counters["service_errors"] += 1
            return
        try:
            raw = self.adapter.resolve(self.db, self.project_id, self.target_language)
        except Exception as exc:  # noqa: BLE001 - 读取失败不阻断翻译/整理
            self.warnings.append(f"读取生效术语失败（{type(exc).__name__}）：{str(exc)[:160]}；本次按空术语表继续")
            self.counters["service_errors"] += 1
            raw = {}
        entries_raw = raw.get("entries") if isinstance(raw, dict) else raw
        self.revision = raw.get("revision") if isinstance(raw, dict) else None
        entries_all: list[dict[str, Any]] = []
        for rec in entries_raw or []:
            entry = entry_from_record(rec, kind="approved")
            if entry is not None:
                entries_all.append(entry)
        self.approved_all = entries_all
        self._approved_all_map = self._build_index(entries_all)
        # 预算/匹配筛选
        if self._page_texts_available:
            matched = [entry for entry in entries_all if entry.get("locked") or self._entry_matches_text(entry)]
        else:
            matched = list(entries_all)
        matched.sort(key=lambda entry: _entry_sort_key((entry, "approved")))
        self._approved_truncated_by_count = 0
        if self.max_entries <= 0:
            self._approved_truncated_by_count = len(matched)
            matched = []
        else:
            self._approved_truncated_by_count = max(0, len(matched) - self.max_entries)
            matched = matched[: self.max_entries]
        self.approved = matched
        if self.approved:
            self._approved_all_map.update(self._build_index(self.approved, overwrite=False))
        # 历史待审候选
        if self.include_pending_candidates:
            try:
                raw_pending = self.adapter.pending(
                    self.db, self.project_id, self.target_language, limit=GLOSSARY_PENDING_LIMIT
                )
            except Exception as exc:  # noqa: BLE001
                raw_pending = []
                self.warnings.append(f"读取待审候选失败（{type(exc).__name__}）：{str(exc)[:120]}")
                self.counters["service_errors"] += 1
            pending_entries: list[dict[str, Any]] = []
            seen: set[str] = set()
            for rec in raw_pending:
                entry = entry_from_record(rec, kind="pending")
                if entry is None:
                    continue
                if not entry.get("id"):
                    continue
                # 已审核（含别名）命中 → 不重复注入候选
                if any(key in self._approved_all_map for key in entry["_identity"]):
                    continue
                key = normalize_match(entry["source"])
                if key in seen:
                    continue
                seen.add(key)
                pending_entries.append(entry)
            if self._page_texts_available:
                pending_entries = [entry for entry in pending_entries if self._entry_matches_text(entry)]
            pending_entries.sort(key=lambda entry: _entry_sort_key((entry, "pending")))
            self.pending = pending_entries[:GLOSSARY_PENDING_LIMIT]
            for entry in self.pending:
                for key in entry["_identity"]:
                    self._pending_map.setdefault(key, entry)
        self.pending_seeded = len(self.pending)

    @staticmethod
    def _build_index(entries: Iterable[dict[str, Any]], *, overwrite: bool = True) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        items = [entry for entry in entries if isinstance(entry, dict)]
        # source 键优先（别名若与别的条目 source 冲突，不覆盖 source）
        for entry in items:
            source_key = normalize_match(entry.get("source"))
            if source_key and (overwrite or source_key not in out):
                out[source_key] = entry
        for entry in items:
            source_key = normalize_match(entry.get("source"))
            for key in entry.get("_identity") or set():
                if key == source_key:
                    continue
                if overwrite or key not in out:
                    out.setdefault(key, entry)
        return out

    def _entry_matches_text(self, entry: dict[str, Any]) -> bool:
        if not self._page_text_compact:
            return False
        return any(key and key in self._page_text_compact for key in (entry.get("_compact") or set()))

    # -- 渲染 ---------------------------------------------------------------
    def _effective_items(self) -> list[tuple[dict[str, Any], str]]:
        """当前生效（按提示词注入顺序）的条目：approved + run_new(auto) + pending/promoted。"""
        items: list[tuple[dict[str, Any], str]] = [(entry, "approved") for entry in self.approved]
        if self.mode == "extract_apply" and self.review_mode == "auto":
            for entry in self.run_new.values():
                items.append((entry, "run_new"))
        for entry in self.pending:
            if entry.get("_pending", True):
                items.append((entry, "pending"))
            else:
                items.append((entry, "approved"))
        items.sort(key=_entry_sort_key)
        return items

    def select_effective(self) -> list[tuple[dict[str, Any], str]]:
        """按条数/字符预算裁剪后的生效条目（渲染与校验共用同一份）。"""
        items = self._effective_items()
        selected: list[tuple[dict[str, Any], str]] = []
        total_chars = 0
        approved_used = pending_used = run_new_used = 0
        for entry, kind in items:
            if kind == "approved" and self.approved and entry not in self.approved:
                # promoted pending 不受 max_entries 限制（它是待审候选转正）
                pass
            line = _render_entry_line(entry, kind)
            if selected and total_chars + len(line) + 1 > GLOSSARY_MAX_CHARS:
                break
            if len(selected) >= GLOSSARY_PENDING_LIMIT + GLOSSARY_RUN_NEW_RENDER_LIMIT + GLOSSARY_MAX_ENTRIES + 20:
                break
            if kind == "pending":
                if pending_used >= GLOSSARY_PENDING_LIMIT:
                    continue
                pending_used += 1
            elif kind == "run_new":
                if run_new_used >= GLOSSARY_RUN_NEW_RENDER_LIMIT:
                    continue
                run_new_used += 1
            else:
                approved_used += 1
            selected.append((entry, kind))
            total_chars += len(line) + 1
        return selected

    def count(self) -> int:
        if not (self.plan.apply_on or self.plan.organize_on):
            return 0
        return len(self.select_effective())

    def render(self) -> str:
        if not (self.plan.apply_on or self.plan.organize_on):
            return NO_GLOSSARY_TEXT
        selected = self.select_effective()
        if not selected:
            return NO_GLOSSARY_TEXT
        approved_n = sum(1 for _entry, kind in selected if kind == "approved")
        pending_n = sum(1 for _entry, kind in selected if kind == "pending")
        run_new_n = sum(1 for _entry, kind in selected if kind == "run_new")
        header = (
            f"【本轮术语表】共 {len(selected)} 条（已审核 {approved_n} · 候选 {pending_n}"
            + (f" · 本次新词 {run_new_n}" if run_new_n else "")
            + "）— 命中原文/别名时统一使用；[候选] 优先沿用"
        )
        lines = [header]
        for entry, kind in selected:
            lines.append(_render_entry_line(entry, kind))
        return "\n".join(lines)

    # -- 每页：校验 + 抽取入库 -------------------------------------------------
    def _lookup_approved(self, key: str) -> dict[str, Any] | None:
        return self._approved_all_map.get(key)

    def _lookup_pending(self, key: str) -> dict[str, Any] | None:
        return self._pending_map.get(key)

    def _lookup_run(self, key: str) -> dict[str, Any] | None:
        return self._run_map.get(key)

    def _observe(self, rows: list[dict[str, Any]], selected: list[tuple[dict[str, Any], str]], *, fid: str, page: int) -> None:
        """校验生效术语使用情况；记录 matched/missed；标记待审候选“本页实际沿用”。"""
        for row in rows:
            source_c = compact_match(row.get("source") or "")
            trans_c = compact_match(row.get("translation") or "")
            if not source_c:
                continue
            for entry, kind in selected:
                keys = entry.get("_compact") or set()
                if not keys or not any(key and key in source_c for key in keys):
                    continue
                target_c = compact_match(entry.get("target") or "")
                used = bool(target_c and trans_c and target_c in trans_c)
                if used:
                    self.counters["matched_boxes"] += 1
                    if kind == "pending" and entry.get("id") and not entry.get("_confirmed"):
                        entry["_confirmed"] = True
                        self.counters["pending_confirmed"] += 1
                else:
                    self.counters["missed_boxes"] += 1
                    if len(self.missed) < 50:
                        self.missed.append(
                            {
                                "fid": fid,
                                "page": page,
                                "i": row.get("i"),
                                "source": entry.get("source"),
                                "target": entry.get("target"),
                                "term_source": entry.get("source"),
                                "missing_kind": "term_not_used",
                                "kind": kind,
                            }
                        )

    def _ingest_item(self, item: dict[str, Any], *, fid: str, page: int) -> dict[str, Any]:
        """规范化摘录项 → service ingest item（evidence 带 fid/page/run_id）。"""
        evidence = []
        for ev in item.get("evidence") or []:
            if not isinstance(ev, dict):
                continue
            rich = dict(ev)
            rich.setdefault("fid", fid)
            rich.setdefault("page", page)
            rich.setdefault("run_id", self.run_id)
            evidence.append(rich)
        out: dict[str, Any] = {
            "source": item.get("source"),
            "target": item.get("target"),
            "aliases": list(item.get("aliases") or []),
            "category": item.get("category") or "concept",
            "relations": list(item.get("relations") or []),
            "confidence": item.get("confidence", 0.5),
            "evidence": evidence,
            "fid": fid,
            "page": page,
        }
        if item.get("variants"):
            out["variants"] = [dict(entry) for entry in item["variants"]]
        if item.get("gender"):
            out["gender"] = item["gender"]
        if item.get("note"):
            out["note"] = item["note"]
        return out

    def _record_conflict(self, conflict: dict[str, Any]) -> None:
        key = (
            conflict.get("source"),
            conflict.get("approved_target"),
            conflict.get("llm_target"),
            conflict.get("fid"),
            conflict.get("page"),
            conflict.get("where"),
        )
        for existing in self.conflicts:
            existing_key = (
                existing.get("source"),
                existing.get("approved_target"),
                existing.get("llm_target"),
                existing.get("fid"),
                existing.get("page"),
                existing.get("where"),
            )
            if existing_key == key:
                return
        self.conflicts.append(conflict)
        self.counters["conflict_terms"] += 1

    def _auto_accept(self, result: dict[str, Any], *, source_kind: str) -> set[str]:
        """解析 accept 结果；返回被真正接受的 proposal id 集合（结果缺 ids 时为空集）。"""
        accepted_ids: set[str] = set()
        result_rows = result.get("results") or result.get("items") or []
        if isinstance(result_rows, list):
            for row in result_rows:
                if not isinstance(row, dict):
                    continue
                rid = str(row.get("id") or "")
                if rid:
                    self._auto_attempted_ids.add(rid)
                # term-core：顶层 accepted 不含 keep_both（keep_both 写冲突保留集，不算本 target 采纳）
                if row.get("ok") and not row.get("skipped") and not row.get("kept_both") and rid:
                    accepted_ids.add(rid)
        self.counters["auto_accepted"] += int(result.get("accepted") or 0)
        self.counters["auto_skipped"] += int(result.get("skipped") or 0)
        self.counters["auto_failed"] += int(result.get("failed") or 0)
        for conflict in result.get("conflicts") or []:
            if not isinstance(conflict, dict):
                continue
            existing = conflict.get("existing") if isinstance(conflict.get("existing"), dict) else {}
            proposal = conflict.get("proposal") if isinstance(conflict.get("proposal"), dict) else {}
            self._record_conflict(
                {
                    "source": existing.get("source") or proposal.get("source") or conflict.get("source"),
                    "approved_target": existing.get("target") or conflict.get("approved_target"),
                    "llm_target": proposal.get("target") or conflict.get("llm_target"),
                    "fid": None,
                    "page": None,
                    "reason": conflict.get("reason") or conflict.get("code") or conflict.get("message"),
                    "where": f"auto_accept:{source_kind}",
                }
            )
        return accepted_ids

    def _auto_accept_after_ingest(self, proposals: list[dict[str, Any]]) -> None:
        """auto：本 run 新候选 + 本页/历史已沿用候选自动审核采纳（protect_human）。"""
        if self.plan.organize_on:
            # task-67：仅整理术语库必须人工审核；此处再兜一层（绝不允许自动采纳）
            return
        try:
            result = self.adapter.auto_accept_pending(
                self.db,
                self.project_id,
                self.target_language,
                run_id=self.run_id,
                # 已审核（含 unlocked 的 llm 条目）优先：冲突只记录、不静默覆盖
                conflict_policy="skip",
                protect_human=True,
            )
        except Exception as exc:  # noqa: BLE001
            self.counters["auto_failed"] += 1
            self.warnings.append(f"自动审核采纳失败（{type(exc).__name__}）：{str(exc)[:160]}；新词保留为候选")
            return
        accepted_ids = self._auto_accept(result, source_kind="run")
        result_rows = result.get("results") or result.get("items") or []
        # 新词：把 proposal id 与接受状态关联（便于前端/统计）
        by_source = {
            normalize_match(str(item.get("source") or "")): item
            for item in proposals
            if isinstance(item, dict)
        }
        for key, entry in self.run_new.items():
            proposal = by_source.get(key)
            if proposal is not None and proposal.get("id"):
                entry["_proposal_id"] = str(proposal.get("id"))
            pid = entry.get("_proposal_id")
            if accepted_ids and pid:
                entry["_accepted"] = pid in accepted_ids
            elif not result_rows:
                # 结果未给逐条 ids：仅在 accepted>0 且无 skipped/failed 时认定全部接受
                entry["_accepted"] = (
                    int(result.get("accepted") or 0) > 0
                    and int(result.get("skipped") or 0) == 0
                    and int(result.get("failed") or 0) == 0
                )
        # 本 run 中被重新摘录/沿用的历史待审候选：随 run_id 一起被 auto_accept_pending 采纳
        for entry in self.pending:
            pid = entry.get("id")
            if not entry.get("_pending", True) or not pid:
                continue
            if pid in accepted_ids or (
                not result_rows
                and entry.get("_confirmed")
                and int(result.get("accepted") or 0) > 0
                and int(result.get("skipped") or 0) == 0
            ):
                entry["_pending"] = False
                entry["_accepted"] = True
                self._approved_all_map.update(self._build_index([entry], overwrite=False))
                self.counters["pending_auto_accepted"] += 1
        # 本页验证到被沿用的历史待审候选（未在本 run 重新摘录）→ 单独按 ids 采纳
        self._accept_confirmed_pending()

    def _accept_confirmed_pending(self) -> None:
        if self.plan.organize_on:
            # task-67：仅整理术语库不自动确认/采纳任何候选
            return
        ids = [
            str(entry.get("id"))
            for entry in self.pending
            if entry.get("_pending", True) and entry.get("_confirmed") and entry.get("id")
            and str(entry.get("id")) not in self._auto_attempted_ids
        ]
        if not ids:
            return
        try:
            result = self.adapter.accept(
                self.db,
                self.project_id,
                self.target_language,
                ids=ids,
                conflict_policy="skip",
                protect_human=True,
            )
        except Exception as exc:  # noqa: BLE001
            self.counters["auto_failed"] += 1
            self.warnings.append(f"自动采纳已沿用候选失败（{type(exc).__name__}）：{str(exc)[:160]}")
            return
        accepted_ids = self._auto_accept(result, source_kind="seeded_pending")
        result_rows = result.get("results") or result.get("items") or []
        if not accepted_ids and not result_rows:
            accepted_ok = int(result.get("accepted") or 0) > 0 and int(result.get("failed") or 0) == 0
            accepted_ids = set(ids) if accepted_ok else set()
        for entry in self.pending:
            pid = str(entry.get("id") or "")
            if not entry.get("_pending", True) or pid not in accepted_ids:
                continue
            entry["_pending"] = False
            entry["_accepted"] = True
            self._approved_all_map.update(self._build_index([entry], overwrite=False))
            self.counters["pending_auto_accepted"] += 1

    def _process_extracted(self, parsed: ParsedTerms, *, fid: str, page: int) -> None:
        items_to_ingest: list[dict[str, Any]] = []
        new_keys: set[str] = set()
        for item in parsed.items:
            key = normalize_match(item.get("source") or "")
            approved = self._lookup_approved(key)
            if approved is not None:
                if normalize_match(approved.get("target")) == normalize_match(item.get("target")):
                    self.counters["approved_reused"] += 1
                else:
                    self._record_conflict(
                        {
                            "source": approved.get("source") or item.get("source"),
                            "approved_target": approved.get("target"),
                            "llm_target": item.get("target"),
                            "fid": fid,
                            "page": page,
                            "where": "extract_conflict",
                        }
                    )
                continue
            run_hit = self._lookup_run(key)
            pending_hit = self._lookup_pending(key)
            if run_hit is not None:
                # 同 run 已见：保留首个 target；异 target → variant
                run_hit["evidence"] = merge_evidence(run_hit.get("evidence") or [], item.get("evidence") or [])
                for alias in item.get("aliases") or []:
                    if alias not in run_hit["aliases"]:
                        run_hit["aliases"].append(alias)
                run_hit["aliases"] = run_hit["aliases"][:8]
                if normalize_match(run_hit.get("target")) != normalize_match(item.get("target")):
                    self.counters["variant_terms"] += 1
                    _add_variant(run_hit, item.get("target"), item.get("confidence", 0.5))
                    item = {**item, "target": run_hit["target"], "variants": [dict(v) for v in run_hit.get("variants") or []]}
                ingest_item = self._ingest_item(item, fid=fid, page=page)
                ingest_item["target"] = run_hit["target"]
                ingest_item["variants"] = [dict(v) for v in run_hit.get("variants") or []]
                items_to_ingest.append(ingest_item)
                continue
            if pending_hit is not None:
                # 历史候选：本 run 沿用候选原 target（稳定）；异 target → variant 记录
                target = pending_hit.get("target") or item.get("target")
                variants: list[dict[str, Any]] = []
                if normalize_match(target) != normalize_match(item.get("target")):
                    self.counters["variant_terms"] += 1
                    variants.append(
                        {"target": item.get("target"), "count": 1, "confidence": item.get("confidence", 0.5)}
                    )
                ingest_item = self._ingest_item(item, fid=fid, page=page)
                ingest_item["target"] = target
                if variants:
                    ingest_item["variants"] = variants
                items_to_ingest.append(ingest_item)
                continue
            # 新词：进入 run glossary（auto 渲染/适用；manual 仅记录不注入）
            entry = entry_from_record(item, kind="run_new")
            if entry is None:  # pragma: no cover - parse 已校验
                continue
            entry["_run_new"] = True
            entry["_identity"], entry["_compact"] = _entry_keys(entry["source"], entry["aliases"])
            self.run_new[key] = entry
            for alias_key in entry["_identity"]:
                self._run_map.setdefault(alias_key, entry)
            new_keys.add(key)
            items_to_ingest.append(self._ingest_item(item, fid=fid, page=page))
        self.counters["run_entries"] += len(new_keys)
        self.counters["new_candidates"] += len(new_keys)
        if not items_to_ingest:
            return
        if not self.available:
            self.counters["service_errors"] += 1
            self.counters["extract_failed_pages"] += 1
            if self.plan.organize_on:
                self.warnings.append("术语库服务不可用：本页整理出的新词未写入候选")
            else:
                self.warnings.append("术语库服务不可用：本页新摘录未写入候选（翻译已正常完成）")
            return
        try:
            result = self.adapter.ingest(
                self.db,
                self.project_id,
                self.target_language,
                self.run_id,
                items_to_ingest,
                fid=fid,
                page=page,
            )
        except Exception as exc:  # noqa: BLE001
            self.counters["service_errors"] += 1
            self.counters["extract_failed_pages"] += 1
            tail = "本页新词未入库" if self.plan.organize_on else "本页翻译不受影响"
            self.warnings.append(
                f"写入术语候选失败（{type(exc).__name__}）：{str(exc)[:160]}；{tail}"
            )
            return
        self.counters["ingest_created"] += int(result.get("created") or 0)
        self.counters["ingest_updated"] += int(result.get("updated") or 0)
        for invalid in result.get("invalid") or []:
            if isinstance(invalid, dict):
                self.counters["invalid_terms"] += 1
        for conflict in result.get("approved_conflicts") or []:
            if isinstance(conflict, dict):
                self._record_conflict(
                    {
                        "source": conflict.get("source"),
                        "approved_target": conflict.get("approved_target"),
                        "llm_target": conflict.get("llm_target"),
                        "fid": fid,
                        "page": page,
                        "where": "ingest_conflict",
                    }
                )
        proposals = [item for item in (result.get("proposals") or []) if isinstance(item, dict)]
        by_source = {normalize_match(str(item.get("source") or "")): item for item in proposals}
        for key, entry in self.run_new.items():
            proposal = by_source.get(key)
            if proposal is not None and proposal.get("id"):
                entry["_proposal_id"] = str(proposal.get("id"))
        if self.review_mode == "auto" and not self.plan.organize_on:
            self._auto_accept_after_ingest(proposals)

    def finish_organize_page(self, *, fid: str, page: int, raw_terms: Any = None) -> None:
        """task-67：仅整理术语库 —— 本页 ``terms[]`` 入库为待审核候选。

        * **不遍历译文**（不调 ``_observe`` / ``select_effective`` 的使用校验），不写译文；
        * **绝不自动采纳**（不调 ``_accept_confirmed_pending`` / ``_auto_accept_after_ingest``）；
          即使 ``review_mode`` 被外部改成 auto 也只会落 pending 候选；
        * 复用 ``parse_extracted_terms`` 校验 + ``_process_extracted`` 去重/冲突/入库；
        * 内部异常只记 warnings/计数，不向上抛（与 ``finish_page`` 一致）。
        """
        if not self.plan.organize_on:
            raise ValueError("finish_organize_page 仅用于 mode=organize_only")
        self.counters["pages"] += 1
        self.counters["organize_pages"] += 1
        parsed = parse_extracted_terms(raw_terms)
        self.counters["extract_pages"] += 1
        self.counters["invalid_terms"] += parsed.invalid
        self.counters["fixed_terms"] += parsed.fixed
        self.counters["duplicate_terms"] += parsed.duplicates
        self.counters["truncated_terms"] += parsed.truncated
        self.counters["variant_terms"] += len(parsed.variant_notes)
        try:
            self._process_extracted(parsed, fid=fid, page=page)
        except Exception as exc:  # noqa: BLE001 - 整理失败不影响已入库候选/其它页
            self.counters["extract_failed_pages"] += 1
            self.counters["service_errors"] += 1
            self.warnings.append(
                f"术语整理处理失败（{type(exc).__name__}）：{str(exc)[:160]}；本页新词未入库"
            )

    def note_organize_skip(self, *, reason: str) -> None:
        """task-67：仅整理术语库本页跳过（未调用 LLM）计数；reason=no_translation|no_source。"""
        self.counters["organize_skipped"] += 1
        if reason == "no_translation":
            self.counters["organize_skipped_no_translation"] += 1
        elif reason == "no_source":
            self.counters["organize_skipped_no_source"] += 1

    def finish_page(
        self,
        *,
        fid: str,
        page: int,
        rows: list[dict[str, Any]],
        raw_terms: Any = None,
        verify_only: bool = False,
    ) -> None:
        """每页翻译 + 落库之后调用：校验使用情况 → 处理 terms[] → 入候选 → auto 审核。

        * `mode="apply"`：不解析 terms（即使模型返回也忽略），只校验 + auto 确认已沿用候选；
        * `mode="extract_apply"`：连同 `terms[]` 一起处理；
        * `verify_only=True`：本页没有调用 LLM（fill 跳过/0 次调用）→ 只做使用校验 + auto 确认候选，
          不计 `extract_pages`、不解析 terms（不为摘录额外调用）；
        * 任何内部异常都写 warnings / 计数，不向上抛（翻译已落库，不受影响）。
        """
        if not self.plan.apply_on:
            return
        self.counters["pages"] += 1
        selected = self.select_effective() if self.plan.apply_on else []
        try:
            self._observe(rows, selected, fid=fid, page=page)
        except Exception as exc:  # noqa: BLE001
            self.warnings.append(f"术语使用校验失败（{type(exc).__name__}）：{str(exc)[:120]}")
            self.counters["service_errors"] += 1
        if verify_only or not self.plan.extract_on:
            if self.review_mode == "auto":
                self._accept_confirmed_pending()
            return
        parsed = parse_extracted_terms(raw_terms)
        self.counters["extract_pages"] += 1
        self.counters["invalid_terms"] += parsed.invalid
        self.counters["fixed_terms"] += parsed.fixed
        self.counters["duplicate_terms"] += parsed.duplicates
        self.counters["truncated_terms"] += parsed.truncated
        self.counters["variant_terms"] += len(parsed.variant_notes)
        try:
            self._process_extracted(parsed, fid=fid, page=page)
        except Exception as exc:  # noqa: BLE001 - 抽取/入库异常不得影响已完成的翻译
            self.counters["extract_failed_pages"] += 1
            self.counters["service_errors"] += 1
            self.warnings.append(
                f"术语摘录处理失败（{type(exc).__name__}）：{str(exc)[:160]}；本页翻译不受影响"
            )
        if self.review_mode == "auto":
            try:
                self._accept_confirmed_pending()
            except Exception as exc:  # noqa: BLE001
                self.counters["auto_failed"] += 1
                self.warnings.append(f"自动采纳已沿用候选失败（{type(exc).__name__}）：{str(exc)[:160]}")

    # -- 快照 ---------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        selected = self.select_effective() if (self.plan.apply_on or self.plan.organize_on) else []
        approved_injected = sum(1 for _entry, kind in selected if kind == "approved")
        pending_injected = sum(1 for _entry, kind in selected if kind == "pending")
        run_new_injected = sum(1 for _entry, kind in selected if kind == "run_new")
        all_items = self._effective_items() if (self.plan.apply_on or self.plan.organize_on) else []
        promoted = sum(1 for entry in self.pending if not entry.get("_pending", True))
        out: dict[str, Any] = {
            "enabled": bool(self.plan.apply_on or self.plan.extract_on or self.plan.organize_on),
            "available": self.available,
            "mode": self.plan.mode,
            # 仅整理术语库的对外快照恒为 manual（即使运行期被篡改也不谎报 auto）
            "review_mode": "manual" if self.plan.organize_on else self.review_mode,
            # task-67：仅整理术语库（不翻译）标记 + 计数
            "organize_only": bool(self.plan.organize_on),
            "organize_pages": int(self.counters.get("organize_pages", 0)),
            "organize_skipped": int(self.counters.get("organize_skipped", 0)),
            "organize_skipped_no_translation": int(
                self.counters.get("organize_skipped_no_translation", 0)
            ),
            "organize_skipped_no_source": int(self.counters.get("organize_skipped_no_source", 0)),
            "include_pending_candidates": self.include_pending_candidates,
            "max_entries": self.max_entries,
            "revision": self.revision,
            "approved_entries": len(self.approved_all) + promoted,
            "approved_injected": approved_injected,
            "pending_seeded": self.pending_seeded,
            "pending_injected": pending_injected,
            "run_entries": int(self.counters.get("run_entries", 0)),
            "run_new_injected": run_new_injected,
            "new_candidates": int(self.counters.get("new_candidates", 0)),
            "truncated_entries": max(0, len(all_items) - len(selected))
            + int(self._approved_truncated_by_count or 0),
            "invalid_terms": int(self.counters.get("invalid_terms", 0)),
            "fixed_terms": int(self.counters.get("fixed_terms", 0)),
            "duplicate_terms": int(self.counters.get("duplicate_terms", 0)),
            "variant_terms": int(self.counters.get("variant_terms", 0)),
            "conflict_terms": int(self.counters.get("conflict_terms", 0)),
            "approved_reused": int(self.counters.get("approved_reused", 0)),
            "matched_boxes": int(self.counters.get("matched_boxes", 0)),
            "missed_boxes": int(self.counters.get("missed_boxes", 0)),
            "auto_accepted": int(self.counters.get("auto_accepted", 0)),
            "auto_skipped": int(self.counters.get("auto_skipped", 0)),
            "auto_failed": int(self.counters.get("auto_failed", 0)),
            "pending_confirmed": int(self.counters.get("pending_confirmed", 0)),
            "pending_auto_accepted": int(self.counters.get("pending_auto_accepted", 0)),
            "ingest_created": int(self.counters.get("ingest_created", 0)),
            "ingest_updated": int(self.counters.get("ingest_updated", 0)),
            "extract_pages": int(self.counters.get("extract_pages", 0)),
            "extract_failed_pages": int(self.counters.get("extract_failed_pages", 0)),
            "pages": int(self.counters.get("pages", 0)),
            "service_errors": int(self.counters.get("service_errors", 0)),
            "missed": [dict(item) for item in self.missed],
            "conflicts": [dict(item) for item in self.conflicts],
            "warnings": list(dict.fromkeys(self.warnings)),
        }
        if self.plan.requested:
            out["requested_mode"] = self.plan.requested_mode
        if self.plan.downgraded:
            out["downgraded"] = self.plan.downgraded
            if self.plan.downgraded == "text_llm":
                out["downgrade_note"] = "文字翻译不使用图片：术语库仅应用已审核术语，不摘录新词（extract_apply → apply）"
        return out


# ---------------------------------------------------------------------------
# 供 API 层复用的读取 helper
# ---------------------------------------------------------------------------
def gather_page_texts(db: Any, fids: Iterable[str]) -> list[str]:
    """取所选页面的原文（用于 run 开始时的术语匹配裁剪；无原文 → 返回 []，不筛选）。"""
    fid_list = [str(fid) for fid in fids if str(fid or "").strip()]
    if not fid_list:
        return []
    placeholders = ", ".join("?" for _ in fid_list)
    try:
        rows = db.query_all(
            f"SELECT content FROM source WHERE fid IN ({placeholders}) AND TRIM(COALESCE(content, '')) <> ''",  # noqa: S608 - 占位符
            tuple(fid_list),
        )
    except Exception:  # noqa: BLE001 - 源文读取失败 → 不筛选
        return []
    return [str(row["content"] or "") for row in rows if str(row["content"] or "").strip()]


def glossary_summary(
    db: Any,
    pid: str,
    *,
    target_languages: list[str],
    target_language: str | None = None,
    adapter: TermServiceAdapter | None = None,
) -> dict[str, Any]:
    """`GET /automation/options` 的 glossary 摘要（生效/待审计数；失败降级不报错）。"""
    adapter = adapter if adapter is not None else TermServiceAdapter()
    langs = list(target_languages or [])
    selected = target_language if target_language in langs else (langs[0] if langs else None)
    base: dict[str, Any] = {
        "available": bool(adapter.available),
        "approved_count": 0,
        "pending_count": 0,
        "target_language": selected,
        "project_target_languages": langs,
        "target_languages": [],
        "by_language": {},
        "defaults": {
            "mode": GLOSSARY_DEFAULT_MODE,
            "review_mode": GLOSSARY_DEFAULT_REVIEW_MODE,
            "include_pending_candidates": GLOSSARY_DEFAULT_INCLUDE_PENDING,
            "max_entries": GLOSSARY_DEFAULT_MAX_ENTRIES,
        },
        # 前端推荐默认（多模态：摘录+统一用词；文字翻译：仅应用）；后端缺省仍是 off 以兼容旧客户端
        "recommended": {
            "multimodal": {
                "mode": "extract_apply",
                "review_mode": "manual",
                "include_pending_candidates": True,
                "max_entries": GLOSSARY_DEFAULT_MAX_ENTRIES,
            },
            "text": {
                "mode": "apply",
                "review_mode": "manual",
                "include_pending_candidates": True,
                "max_entries": GLOSSARY_DEFAULT_MAX_ENTRIES,
            },
            # task-67：仅整理术语库（不翻译、强制人工审核）；多模态/文字都可用
            "organize_only": {
                "mode": GLOSSARY_ORGANIZE_MODE,
                "review_mode": "manual",
                "include_pending_candidates": True,
                "max_entries": GLOSSARY_DEFAULT_MAX_ENTRIES,
            },
        },
        "modes": list(GLOSSARY_MODES),
        "review_modes": list(GLOSSARY_REVIEW_MODES),
        # task-67：哪些模式强制人工审核（前端据此禁用/隐藏自动审核）
        "manual_review_required_modes": [GLOSSARY_ORGANIZE_MODE],
        "max_entries_max": GLOSSARY_MAX_ENTRIES,
        "pending_limit": GLOSSARY_PENDING_LIMIT,
        "revision": None,
    }
    if not adapter.available:
        base["note"] = "术语库服务未就绪：glossary 选项仍可发送，但生效/待审数量为 0（不支持摘录落库）"
        return base
    by_language: dict[str, dict[str, int]] = {}
    active: list[str] = []
    for code in langs:
        approved = 0
        pending = 0
        revision: str | None = None
        try:
            raw = adapter.resolve(db, pid, code)
            entries = raw.get("entries") if isinstance(raw, dict) else raw
            approved = len(entries or [])
            revision = raw.get("revision") if isinstance(raw, dict) else None
        except Exception:  # noqa: BLE001
            approved = 0
        try:
            counts = adapter.proposal_counts(db, pid, code)
            pending = int(counts.get("pending", 0) or 0)
        except Exception:  # noqa: BLE001
            pending = 0
        by_language[code] = {"approved_count": approved, "pending_count": pending}
        if approved or pending:
            active.append(code)
        if code == selected:
            base["approved_count"] = approved
            base["pending_count"] = pending
            base["revision"] = revision
    base["by_language"] = by_language
    base["target_languages"] = active
    return base


__all__ = [
    "CATEGORY_LABELS",
    "CATEGORY_ORDER",
    "GLOSSARY_DEFAULT_MAX_ENTRIES",
    "GLOSSARY_MAX_ENTRIES",
    "GLOSSARY_MAX_TERMS_PER_PAGE",
    "GLOSSARY_MODES",
    "GLOSSARY_REVIEW_MODES",
    "GlossaryOptionsError",
    "GlossaryPlan",
    "NO_GLOSSARY_TEXT",
    "ParsedTerms",
    "RunGlossary",
    "TermServiceAdapter",
    "compact_match",
    "entry_from_record",
    "gather_page_texts",
    "glossary_off_snapshot",
    "glossary_summary",
    "normalize_category",
    "normalize_glossary_options",
    "normalize_match",
    "parse_extracted_terms",
    "resolve_glossary_plan",
    "set_term_service",
]
