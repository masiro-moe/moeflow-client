"""task-67：仅整理术语库（不翻译）——专用提示词 + 逐页整理计划 + 单页执行 helper。

用户原话（2026-12-28 19:4x）：「客户端 自动化界面 自动翻译中增加一个选项。仅整理术语库
该功能下 必须用户确认审核。不执行翻译 只根据译文（无视觉模型）和上下文图片（多模态）、
原文整理术语库。」

职责边界（本模块只做「整理」；翻译/步骤编排/译文写入在 api 层被跳过）：
* **多模态（vision）**：输入 = 上下文图片（当前页 + 前后页，由 API 的 `_vision_page_context` 提供）
  + 当前页原文；已审核术语/候选术语（`RunGlossary.render()`）注入 system；当前页已有译文只作为
  「既有译名参考」出现在 user 消息里（若存在），**不要求也不接受模型输出译文**。
* **文字（text，无视觉模型）**：输入 = 当前页原文 + 既有译文对；**不传图片、不调用视觉模型**；
  没有既有译文的页跳过（由 `plan_organize_page` 判定，API 记 warning）。
* 模型输出只认 ``{"terms":[...]}``；`translations` / `corrections` / `order` 一律忽略、不写库。
* 候选入库统一走 `RunGlossary.finish_organize_page`（复用 `parse_extracted_terms` /
  `_process_extracted` / `ingest_llm_terms`，只产生 pending 候选，强制人工审核）。

本模块不 import `api.automation`（避免循环依赖）；提示词函数纯字符串，可单测。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

#: 仅整理术语库模式（与 term_flow.GLOSSARY_ORGANIZE_MODE 相同；这里独立定义避免循环依赖）
ORGANIZE_ONLY_MODE = "organize_only"
#: 整理输入方式：多模态（图片+原文）/ 文字（原文+既有译文，无视觉）
ORGANIZE_KIND_VISION = "vision"
ORGANIZE_KIND_TEXT = "text"
ORGANIZE_KINDS: tuple[str, ...] = (ORGANIZE_KIND_VISION, ORGANIZE_KIND_TEXT)

#: 前端/报告统一展示名（用户要求：进度/结果/报告显示「仅整理术语库（不翻译）」）
ORGANIZE_DISPLAY_LABEL = "仅整理术语库（不翻译）"

#: 每页最多送入提示词的原文行数（防 prompt 膨胀；超出截断并记录）
ORGANIZE_MAX_ROWS = 120
#: 每行原文/译文截断长度
ORGANIZE_MAX_ROW_CHARS = 300
#: 当前页已有译文参考段最多列出条数
ORGANIZE_MAX_REFERENCE_ROWS = 60
#: LLM 调用在 usage 中的 kind（不伪装成翻译：usage 显示为「调用」；translate 形状仅用于 step_stats）
ORGANIZE_LLM_KIND = "other"


def organize_kind_for_tool(tool: Any) -> str:
    """由 translate 步的 tool 判定整理输入方式。

    * ``text_llm`` → 文字模式（无视觉；用既有译文 + 原文）；
    * ``vision_llm`` / ``llm``（含 mark/ocr 组合步的视觉模型）→ 多模态模式（上下文图片 + 原文）；
    * 其它/空 → 多模态（旧别名 ``llm`` 在 translate-only 会先被规范为 text_llm；这里兜底为 vision）。
    """
    value = str(tool or "").strip().lower()
    if value == "text_llm":
        return ORGANIZE_KIND_TEXT
    return ORGANIZE_KIND_VISION


# ---------------------------------------------------------------------------
# 提示词
# ---------------------------------------------------------------------------
_ORGANIZE_GUIDE = """只摘：角色名/人名、称呼（一个角色对另一个角色的叫法）、地名、技能/招式名、组织/势力名、头衔、道具/载具/生物、设定类专有名词。
不要摘：普通名词/动词/形容词/整句台词/拟声词/语气词/泛称代词（お前、あいつ、彼 等）/页码水印；不确定的不要输出。已在本轮术语表中出现的（含别名）不要再输出。
每条格式：
{"source":"原文（保留原书写）","aliases":["常见变体或误识别写法，可为空数组"],"category":"character|address|place|skill|organization|title|item|creature|concept","target":"目标语言译名","confidence":0.0,"role":null,"evidence":[{"i":0,"quote":"原文片段（≤40字）"}]}
- category 只能是：character（角色/人名）、address（称呼）、place（地名）、skill（技能/招式）、organization（组织/势力）、title（头衔）、item（道具/载具）、creature（生物）、concept（设定/其他专名）。
- category=address 时 role 必填：{"speaker":"发出称呼的角色原文名（可 null）","addressee":"被称呼的角色原文名（可 null）","kind":"kinship|respect|intimate|insult|title|neutral|other","formality":"formal|casual|rough"}；例：お兄ちゃん → {"speaker":"マリーン","addressee":"タカシ","kind":"kinship","formality":"casual"}
- category=character 时 role 为 null；可附 "gender":"female|male|other"（可选）。
- 每页最多 12 条；同一 source 只出现一次；没有值得整理的术语就输出 {"terms":[]}。"""

ORGANIZE_SYSTEM_VISION = (
    """【任务：术语库 · 仅整理术语库（不翻译）】
本次只整理术语库：从当前页的原文与图片中摘出值得统一的专有名词，放到 JSON 顶层 "terms" 数组。
不要翻译整页，不要输出 translations / corrections / order，不要改写原文或译文；本页译文不会被写入或覆盖。
"""
    + _ORGANIZE_GUIDE
    + """
- target 为目标语言（{{target_language}}，{{target_language_code}}）的建议译名：
  * 本轮术语表已有该原文（含别名）的已审核译名时，必须沿用；[候选] 条目优先沿用；若语境明显不合适，可给出更合适的译名并在 note 说明。
  * 新术语给出你认为最自然、可跨页统一的译名；不得为了凑术语而编造。
- 只输出当前页（★）出现的术语；上下文页只读，仅用于理解人物、称谓、术语与剧情；不得把上下文页内容当作当前页结果。
- 若下方提供了「当前页已有译文参考」，仅用于确认既有译名与理解语境；不要复述或改写整句译文，也不要输出翻译结果。
- 只输出一个 JSON 对象：{"terms":[...]}，不要 Markdown 代码块或解释。

{{glossary}}
"""
)

ORGANIZE_SYSTEM_TEXT = (
    """【任务：术语库 · 仅整理术语库（不翻译 · 文字模式）】
本次只整理术语库：只依据当前页的「原文 + 既有译文」摘出值得统一的专有名词，放到 JSON 顶层 "terms" 数组。
不要翻译任何原文或整句，不要输出 translations / corrections / order，不要新增/改写/覆盖原文或译文；本页不会产生任何译文写入。
"""
    + _ORGANIZE_GUIDE
    + """
- target 必须直接来自当前页既有译文中实际使用的译名，并与该原文对应；不得自行另造译名，也不得输出没有既有译文的原文。
- 只使用下方给出的「原文 → 既有译文」条目；不要使用图片、不要猜测图片内容。
- 每页最多 12 条；同一 source 只出现一次；没有值得整理的术语就输出 {"terms":[]}。
- 只输出一个 JSON 对象：{"terms":[...]}，不要 Markdown 代码块或解释。

{{glossary}}
"""
)

ORGANIZE_SYSTEM_TEMPLATES: dict[str, str] = {
    ORGANIZE_KIND_VISION: ORGANIZE_SYSTEM_VISION,
    ORGANIZE_KIND_TEXT: ORGANIZE_SYSTEM_TEXT,
}

#: 空术语表时的提示（与 term_flow.NO_GLOSSARY_TEXT 保持一致口径；独立定义避免循环 import）
NO_GLOSSARY_TEXT = "（暂无术语表；保持新专名前后一致）"


def _render_system(
    kind: str,
    *,
    target_language_name: str,
    target_language_code: str,
    glossary_text: str,
    glossary_count: int = 0,
) -> str:
    template = ORGANIZE_SYSTEM_TEMPLATES[kind]
    # 先替换占位符，再拼入术语表正文（避免术语文本里的花括号被二次替换）
    text = (
        template.replace("{{target_language}}", target_language_name or target_language_code or "目标语言")
        .replace("{{target_language_code}}", target_language_code or "")
        .replace("{{glossary_count}}", str(max(0, int(glossary_count or 0))))
    )
    block = (glossary_text or "").strip() or NO_GLOSSARY_TEXT
    return text.replace("{{glossary}}", block)


def build_organize_system(
    kind: str,
    *,
    target_language: str,
    target_language_name: str = "",
    glossary_text: str = "",
    glossary_count: int = 0,
) -> str:
    """生成仅整理术语库的 system prompt（视/文两种模板；术语表直接内联，不再走 translate composer）。"""
    if kind not in ORGANIZE_KINDS:
        raise ValueError(f"未知的整理输入方式：{kind!r}（可选：{' / '.join(ORGANIZE_KINDS)}）")
    return _render_system(
        kind,
        target_language_name=target_language_name,
        target_language_code=target_language,
        glossary_text=glossary_text,
        glossary_count=glossary_count,
    )


# ---------------------------------------------------------------------------
# 逐页计划（决定是否跳过/哪些行送入模型）
# ---------------------------------------------------------------------------
def _one_line(value: Any, limit: int = ORGANIZE_MAX_ROW_CHARS) -> str:
    text = str(value if value is not None else "")
    text = text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = " ".join(text.split())
    if limit > 0 and len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _row_i(row: dict[str, Any], fallback: int) -> int:
    raw = row.get("i", row.get("index", fallback))
    if isinstance(raw, bool):
        return fallback
    try:
        return int(raw)
    except (TypeError, ValueError):
        return fallback


@dataclass
class OrganizePagePlan:
    """一页的整理计划：选中哪些 (原文, 既有译文) 行；或跳过原因。"""

    kind: str
    rows: list[dict[str, Any]] = field(default_factory=list)
    skipped_reason: str | None = None
    skipped_message: str = ""
    omitted_untranslated: int = 0
    omitted_rows: int = 0


def plan_organize_page(kind: str, rows: Any) -> OrganizePagePlan:
    """把 DB 页行（``[{i, source, translation}]``）规整为整理计划。

    * 无任何非空原文 → skip ``no_source``（仅整理不执行打标/OCR）；
    * 文字模式：只纳入「原文 + 既有译文」都非空的行；一行都没有 → skip ``no_translation``；
    * 多模态：纳入所有非空原文行；已有译文行只作参考（不要求译文）；
    * 每页最多 ``ORGANIZE_MAX_ROWS`` 行（超出截断并计 ``omitted_rows``）。
    """
    if kind not in ORGANIZE_KINDS:
        raise ValueError(f"未知的整理输入方式：{kind!r}（可选：{' / '.join(ORGANIZE_KINDS)}）")
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(rows or []):
        if not isinstance(raw, dict):
            continue
        source = _one_line(raw.get("source"))
        if not source:
            continue
        translation_raw = raw.get("translation")
        if translation_raw is None:
            translation_raw = raw.get("target")
        translation = _one_line(translation_raw)
        normalized.append(
            {
                # 缺 i/非法 i 时用「规整后序号」兜底（与 prompt 中列出的序号一致）
                "i": _row_i(raw, len(normalized)),
                "source": source,
                "translation": translation,
            }
        )
    if not normalized:
        return OrganizePagePlan(
            kind=kind,
            skipped_reason="no_source",
            skipped_message="该页没有原文（仅整理术语库不执行打标/OCR），已跳过",
        )
    if kind == ORGANIZE_KIND_TEXT:
        usable = [row for row in normalized if row["translation"]]
        omitted_untranslated = len(normalized) - len(usable)
        if not usable:
            return OrganizePagePlan(
                kind=kind,
                skipped_reason="no_translation",
                skipped_message="该页没有既有译文（文字模式仅依据原文+既有译文整理），已跳过",
                omitted_untranslated=omitted_untranslated,
            )
    else:
        usable = list(normalized)
        omitted_untranslated = 0
    omitted_rows = max(0, len(usable) - ORGANIZE_MAX_ROWS)
    return OrganizePagePlan(
        kind=kind,
        rows=usable[:ORGANIZE_MAX_ROWS],
        omitted_untranslated=omitted_untranslated,
        omitted_rows=omitted_rows,
    )


# ---------------------------------------------------------------------------
# user 消息
# ---------------------------------------------------------------------------
def _source_lines(rows: list[dict[str, Any]]) -> list[str]:
    return [f'{row["i"]}: {row["source"]}' for row in rows]


def _translation_reference_lines(rows: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for row in rows[:ORGANIZE_MAX_REFERENCE_ROWS]:
        if not row.get("translation"):
            continue
        lines.append(f'- i={row["i"]}: 原文「{row["source"]}」→ 既有译文「{row["translation"]}」')
    return lines


def build_organize_user(
    kind: str,
    *,
    target_language: str,
    target_language_name: str = "",
    rows: list[dict[str, Any]],
    omitted_untranslated: int = 0,
    vision_context: str = "",
    vision_tail: str = "",
    page_context: dict[str, Any] | None = None,
) -> str:
    """生成仅整理术语库的 user 消息。

    * 多模态：页面上下文 + 图片顺序/前页参考（``vision_context``）+ 当前页原文 + 可选既有译文参考；
    * 文字：只给当前页「原文 → 既有译文」对，**不包含**任何图片上下文；
    * 两种模式都要求模型只输出 ``{"terms":[...]}``。
    """
    if kind not in ORGANIZE_KINDS:
        raise ValueError(f"未知的整理输入方式：{kind!r}（可选：{' / '.join(ORGANIZE_KINDS)}）")
    name = target_language_name or target_language or "目标语言"
    header = f"目标语言：{name}（{target_language}）\n"
    if kind == ORGANIZE_KIND_TEXT:
        lines = ["【当前页原文与既有译文（逐条对应；只据此整理术语，不翻译）】"]
        lines.extend(_translation_reference_lines(rows))
        if omitted_untranslated > 0:
            lines.append(f"（另有 {omitted_untranslated} 条原文尚无既有译文，未纳入本次整理）")
        if len(rows) > ORGANIZE_MAX_REFERENCE_ROWS:
            lines.append(
                f"（本页共纳入 {len(rows)} 条，上面只列前 {ORGANIZE_MAX_REFERENCE_ROWS} 条；其余未列出）"
            )
        return (
            header
            + "\n".join(lines)
            + '\n请依据以上对应关系摘出术语并只输出 JSON：{"terms":[...]}；'
            "target 必须与既有译文中实际使用的译名一致；不要输出 translations / corrections / order；"
            "没有值得整理的术语就输出 {\"terms\":[]}。"
        )

    parts: list[str] = [header.rstrip("\n")]
    if page_context:
        parts.append(
            "【页面上下文】"
            + json.dumps(page_context, ensure_ascii=False, separators=(",", ":"))
        )
    if vision_context.strip():
        parts.append(vision_context.rstrip())
    parts.append(
        "当前页原文（编号 i: 原文；只用于定位术语，不是待翻译列表；上下文页不在此列）：\n"
        + "\n".join(_source_lines(rows))
    )
    reference = _translation_reference_lines(rows)
    if reference:
        parts.append(
            "【当前页已有译文参考（只读；可能不完整；仅用于确认既有译名与理解语境，不要输出或改写译文）】\n"
            + "\n".join(reference)
            + (f"\n（本页共纳入 {len(rows)} 条原文，参考只列到前 {ORGANIZE_MAX_REFERENCE_ROWS} 条）"
               if len(rows) > ORGANIZE_MAX_REFERENCE_ROWS
               else "")
        )
    if omitted_untranslated > 0:
        parts.append(f"（另有 {omitted_untranslated} 条原文尚无既有译文）")
    if len(rows) > ORGANIZE_MAX_ROWS:
        parts.append(f"（本页共 {len(rows)} 条原文，只列出前 {ORGANIZE_MAX_ROWS} 条）")
    parts.append(
        '请只输出 JSON：{"terms":[...]}（terms 只针对当前页；不要输出 translations / corrections / order；'
        "没有值得整理的术语就输出 {\"terms\":[]}）。"
    )
    if vision_tail.strip():
        parts.append(vision_tail.rstrip())
    return "\n".join(parts)


def raw_terms_from_response(parsed: Any) -> Any:
    """只取模型响应的 ``terms`` 字段；translations/corrections/order 等一律丢弃。"""
    if not isinstance(parsed, dict):
        return None
    return parsed.get("terms")


# ---------------------------------------------------------------------------
# 单页执行（API 回调注入 LLM 调用；便于 mock 测试）
# ---------------------------------------------------------------------------
@dataclass
class OrganizePageResult:
    """单页整理结果（统计给 API/测试用；不落库）。"""

    kind: str
    status: str  # "ok" | "skipped"
    reason: str = ""
    message: str = ""
    rows_used: int = 0
    omitted_untranslated: int = 0
    omitted_rows: int = 0
    terms_reported: int = 0
    new_candidates: int = 0
    ingest_created: int = 0
    ingest_updated: int = 0
    invalid_terms: int = 0


def run_organize_page(
    *,
    kind: str,
    fid: str,
    page: int,
    rows: Any,
    glossary: Any,
    target_language: str,
    target_language_name: str = "",
    llm_json: Callable[..., dict[str, Any]],
    vision_context: dict[str, Any] | None = None,
    page_context: dict[str, Any] | None = None,
) -> OrganizePageResult:
    """整理一页：计划 → 专用 prompt → LLM（仅 JSON）→ 候选入库（pending）。

    * ``glossary`` 为 ``term_flow.RunGlossary``（需 ``mode=organize_only``）；调用其
      ``render()/count()/note_organize_skip()/finish_organize_page()``；
    * ``llm_json``：由 API 注入的 LLM JSON 调用（签名兼容 ``llm_json(system=..., user=..., images=...)``）；
    * 文字模式传入 ``vision_context`` 视为编程错误（严格无视觉）→ ``ValueError``；
    * 多模态模式缺少图片上下文 → ``ValueError``（不静默降级成文字/无图）；
    * LLM 异常向上抛（由 API 按页失败处理），候选/译文均不被当前页写入；不写任何译文。
    """
    if kind not in ORGANIZE_KINDS:
        raise ValueError(f"未知的整理输入方式：{kind!r}（可选：{' / '.join(ORGANIZE_KINDS)}）")
    if kind == ORGANIZE_KIND_TEXT and vision_context:
        raise ValueError("文字模式（无视觉模型）禁止传入图片上下文/视觉输入")
    plan = plan_organize_page(kind, rows)
    if plan.skipped_reason:
        try:
            glossary.note_organize_skip(reason=plan.skipped_reason)
        except Exception:  # noqa: BLE001 - 统计失败不影响跳过语义
            pass
        return OrganizePageResult(
            kind=kind,
            status="skipped",
            reason=plan.skipped_reason or "",
            message=plan.skipped_message,
            omitted_untranslated=plan.omitted_untranslated,
            omitted_rows=plan.omitted_rows,
        )

    system = build_organize_system(
        kind,
        target_language=target_language,
        target_language_name=target_language_name,
        glossary_text=glossary.render(),
        glossary_count=glossary.count(),
    )
    vision_prompt = ""
    vision_tail = ""
    images: list[str] | None = None
    if kind == ORGANIZE_KIND_VISION:
        ctx = vision_context if isinstance(vision_context, dict) else {}
        images = [str(item) for item in (ctx.get("images") or []) if str(item or "").strip()]
        if not images:
            raise ValueError("多模态整理缺少图片上下文（images 为空）")
        vision_prompt = str(ctx.get("prompt") or "")
        vision_tail = str(ctx.get("tail") or "")
    user = build_organize_user(
        kind,
        target_language=target_language,
        target_language_name=target_language_name,
        rows=plan.rows,
        omitted_untranslated=plan.omitted_untranslated,
        vision_context=vision_prompt,
        vision_tail=vision_tail,
        page_context=page_context,
    )

    parsed = llm_json(system=system, user=user, images=images)
    raw_terms = raw_terms_from_response(parsed)
    before = dict(glossary.counters)
    glossary.finish_organize_page(fid=fid, page=page, raw_terms=raw_terms)
    after = glossary.counters
    delta = {
        key: int(after.get(key, 0) or 0) - int(before.get(key, 0) or 0)
        for key in ("new_candidates", "ingest_created", "ingest_updated", "invalid_terms")
    }
    return OrganizePageResult(
        kind=kind,
        status="ok",
        rows_used=len(plan.rows),
        omitted_untranslated=plan.omitted_untranslated,
        omitted_rows=plan.omitted_rows,
        terms_reported=len(raw_terms) if isinstance(raw_terms, list) else 0,
        new_candidates=delta["new_candidates"],
        ingest_created=delta["ingest_created"],
        ingest_updated=delta["ingest_updated"],
        invalid_terms=delta["invalid_terms"],
    )


__all__ = [
    "NO_GLOSSARY_TEXT",
    "ORGANIZE_DISPLAY_LABEL",
    "ORGANIZE_KINDS",
    "ORGANIZE_KIND_TEXT",
    "ORGANIZE_KIND_VISION",
    "ORGANIZE_LLM_KIND",
    "ORGANIZE_MAX_REFERENCE_ROWS",
    "ORGANIZE_MAX_ROWS",
    "ORGANIZE_ONLY_MODE",
    "ORGANIZE_SYSTEM_TEMPLATES",
    "OrganizePagePlan",
    "OrganizePageResult",
    "build_organize_system",
    "build_organize_user",
    "organize_kind_for_tool",
    "plan_organize_page",
    "raw_terms_from_response",
    "run_organize_page",
]
