"""流程预设 v3 + 能力 tag 组合 + 7 套默认提示词（task-140/311；含 task-124/133 语义）。

**核心变化（task-140）**：流程不再固定为 `stages{mark,extract,translate}`，而是有序 `steps[]`；每个 step 是一组「能力 tag」：

* tag：`mark`（打标/出框）、`ocr`（识别原文）、`translate`（翻译）；合法组合 7 种：
  `mark` / `ocr` / `translate` / `mark+ocr` / `mark+translate` / `ocr+translate` / `mark+ocr+translate`
  （签名 = 固定顺序 mark → ocr → translate，小写 `+` 连接）；同一流程里 **tag 不能跨步骤重复**
  （重复 → 422 `AUTOMATION_DUPLICATE_TAG`）。
* 组合步骤 = **一次 LLM 调用**出多产物（mark+ocr=框+原文；mark+translate=框+译文；ocr+translate=原文+译文；
  mark+ocr+translate=框+原文+译文），避免打标/翻译重复请求。
* **本地 OCR（task-217）**：`ocr` / `mark+ocr` 组合的 `local` tool = 客户端 PP-OCRv6 medium 识别
  （mark+ocr = 本地框选 → 本地识别，两步都在本地完成；不调用 LLM）。
  `DEFAULT_TOOL_BY_COMBO` 不变（仍是 `llm`），LLM 路径/默认行为保持原样。

本文件：
* tag/组合规则：`TAG_ORDER` / `ALL_TAG_COMBOS` / `COMBO_TOOL_RULES` / `TAG_COMBOS` / `tag_combos()` / `canonical_tags()` …
* 7 套默认提示词：`DEFAULT_PROMPTS`（原 4：mark/extract/translate_text/translate_vision；新 3：mark_translate/
  extract_translate/mark_ocr_translate）+ `build_system_prompt` + `prompt_kind_for(tags, tool)`。
* 流程预设存储 `data_dir/flow_presets.json`（**version 3**；v1/v2 自动迁移；读取旧数据不坏）。
  v3 新增：`tags` / `ui` / `steps[].prompt_profile_id` / `steps[].prompt_overrides{base,task}` /
  `steps[].checks{source,boxes,order}`（auto|on|off|embedded）/ `options.auto_skip_redundant`；
  fresh seed 14 条（全 LLM 一步到位、全量 LLM 两段式、本地框选→OCR→多模态…、工具型）。
  旧 7 套 `DEFAULT_PROMPTS` 原样保留（`default_prompts` API / 旧自定义整段提示词语义）；
  默认组合式提示词在 `automation/llm_prompts.py`（BASE+SCHEMA+任务块+契约）。
* task-43：**默认流程 = `fp_local_ocr_vision`**（本地框选 + 本地 OCR → 多模态修正+翻译）。
  存量 v3 通过 `migrations` 标记做**一次性**默认迁移：仅当默认仍是旧内置默认
  `fp_01MAGCYF0NW4QM87F3YMTYHVYJ` 或缺失/无效时改为 `fp_local_ocr_vision`（保留用户自定义默认）；
  内置预设旧显示名/描述仅当用户未改过时才更新。标记写入 `flow_presets.json` 的 `migrations`，
  之后用户再把旧预设设为默认也不会被再次覆盖。
* task-64：**默认流程 = 5 步一键汉化**：本地框选打标 → 本地识别 → LLM 纠正原文+翻译
  （默认不纠正框、不重排：translate checks = source on / boxes off / order off）→ 识别字体 → 导出。
  字体/导出是前端本地收尾步骤（不调用 `/automation/runs`，因此**不加入** `TAG_ORDER`/`steps`），
  由预设元数据 `ui.local_tail_steps = ["font", "export"]` 声明；前端应用预设时据此把字体/导出一并选中。
  `fp_local_ocr_vision` 的 id 保持不变；仅当旧内置默认**未被用户改动**时原地升级名称/描述/steps 的
  checks/ui，保留 config_id 链接与时间戳。第二次一次性迁移标记
  `default_flow_local_5step_v2` 写入 `migrations`；自定义默认、用户改过的内置预设、旧预设均保留。
* `stages` 旧入参/派生的兼容转换：`convert_stages_to_steps()` / `derive_stages_view()`。
* 步骤配置 store 在 `step_configs.py`（同样 version 2，按 tag 组合 + `defaults[signature]`）。
"""

from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..ids import new_ulid
from .llm_prompts import (
    materialize_profile,
    normalize_checks_spec,
)
from .term_flow import GlossaryOptionsError, normalize_glossary_options

FLOW_PRESETS_VERSION = 3
FLOW_PRESETS_FILE = "flow_presets.json"
PRESET_ID_PREFIX = "fp"
MAX_PRESET_NAME = 80
MAX_PRESET_DESCRIPTION = 500
MAX_PROMPT_LENGTH = 20000
MAX_PRESETS = 100
MAX_STEPS = 20

STAGE_ORDER = ("mark", "extract", "translate")

# ---------------------------------------------------------------------------
# 能力 tag / 组合
# ---------------------------------------------------------------------------
TAG_ORDER = ("mark", "ocr", "translate")
TAG_LABELS = {"mark": "打标", "ocr": "OCR", "translate": "翻译"}
ALL_TAG_COMBOS: tuple[str, ...] = (
    "mark",
    "ocr",
    "translate",
    "mark+ocr",
    "mark+translate",
    "ocr+translate",
    "mark+ocr+translate",
)

#: 组合 → 允许的 tool 集合（除 translate 外，含 translate 的组合都走视觉 LLM 一次调用）
#: task-217：`ocr` / `mark+ocr` 增加 `local`（客户端 PP-OCRv6 medium 识别，不调用 LLM）。
COMBO_TOOL_RULES: dict[str, tuple[str, ...]] = {
    "mark": ("local", "llm"),
    "ocr": ("llm", "local"),
    "translate": ("text_llm", "vision_llm"),
    "mark+ocr": ("llm", "local"),
    "mark+translate": ("llm",),
    "ocr+translate": ("llm",),
    "mark+ocr+translate": ("llm",),
}
DEFAULT_TOOL_BY_COMBO: dict[str, str] = {
    "mark": "local",
    "ocr": "llm",
    "translate": "text_llm",
    "mark+ocr": "llm",
    "mark+translate": "llm",
    "ocr+translate": "llm",
    "mark+ocr+translate": "llm",
}

_TOOL_LABELS: dict[str, tuple[str, bool]] = {
    # tool id → (label, needs_vision)
    "local": ("本地（客户端）", False),
    "llm": ("AI 视觉（一次调用）", True),
    "text_llm": ("文字翻译（文本 LLM）", False),
    "vision_llm": ("多模态翻译（视觉 LLM）", True),
}

_COMBO_META: dict[str, dict[str, Any]] = {
    "mark": {
        "label": "打标",
        "description": "只出文本框（不识别原文）；可用本地框选（RT-DETRv2），或 AI 仅出框",
        "tool_labels": {"local": "本地框选（RT-DETRv2）", "llm": "AI 仅出框（不识别原文）"},
    },
    "ocr": {
        "label": "OCR · 提取原文",
        "description": "对已有文本框识别原文（需要已有框；可先有打标步骤，或页面已打标）；可用本地 OCR（PP-OCRv6 medium）或 AI 视觉",
        "tool_labels": {
            "llm": "AI 视觉提取原文",
            "local": "本地识别（PP-OCRv6 medium）",
        },
    },
    "translate": {
        "label": "翻译",
        "description": "文字翻译（文本 LLM 用原文）或多模态翻译（视觉 LLM 看图+框，可不看原文）",
        "tool_labels": {"text_llm": "文字翻译（文本 LLM）", "vision_llm": "多模态翻译（视觉 LLM）"},
    },
    "mark+ocr": {
        "label": "打标 + OCR",
        "description": "出框 + 原文：AI 一次调用，或本地框选（RT-DETRv2）+ 本地识别（PP-OCRv6 medium）",
        "tool_labels": {
            "llm": "AI 小视觉模型·打标+OCR",
            "local": "本地框选+本地识别",
        },
    },
    "mark+translate": {
        "label": "打标 + 翻译",
        "description": "AI 一次调用：出框 + 译文（不输出原文）",
        "tool_labels": {"llm": "AI 打标+翻译"},
    },
    "ocr+translate": {
        "label": "OCR + 翻译",
        "description": "对已有框，AI 一次调用：原文 + 译文",
        "tool_labels": {"llm": "AI 提取+翻译"},
    },
    "mark+ocr+translate": {
        "label": "一步到位：打标 + OCR + 翻译",
        "description": "AI 一次调用：出框 + 原文 + 译文",
        "tool_labels": {"llm": "AI 一步到位（打标+OCR+翻译）"},
    },
}


def canonical_tags(raw: Any) -> list[str]:
    """校验并规范化 tags（小写、去空白、去重拒绝、按 mark→ocr→translate 排序）。非法 → ValueError。"""
    if isinstance(raw, str):
        raw_list = [part for part in raw.replace(",", "+").split("+")]
    elif isinstance(raw, (list, tuple)):
        raw_list = list(raw)
    else:
        raise ValueError("tags 必须是数组")
    out: list[str] = []
    for item in raw_list:
        if not isinstance(item, str):
            raise ValueError(f"tags 里只能是字符串，收到 {item!r}")
        tag = item.strip().lower()
        if tag not in TAG_ORDER:
            raise ValueError(f"未知 tag {item!r}（可选：{' / '.join(TAG_ORDER)}）")
        if tag in out:
            raise ValueError(f"tags 内不能重复：{tag}")
        out.append(tag)
    if not out:
        raise ValueError("tags 不能为空")
    return sorted(out, key=TAG_ORDER.index)


def combo_signature(tags: Any) -> str:
    return "+".join(canonical_tags(tags))


def combo_tool_rule(signature: str) -> tuple[str, ...]:
    return COMBO_TOOL_RULES.get(signature, ())


def resolve_step_tool(tags: Any, tool: Any = None) -> str:
    """按组合规范化/校验 tool：缺省→combo 默认；translate-only 旧 `llm`→text_llm；非法 → ValueError。"""
    canonical = canonical_tags(tags)
    sig = "+".join(canonical)
    raw = "" if tool is None else str(tool).strip().lower()
    chosen = raw or DEFAULT_TOOL_BY_COMBO[sig]
    if sig == "translate" and chosen == "llm":
        chosen = "text_llm"
    allowed = COMBO_TOOL_RULES[sig]
    if chosen not in allowed:
        raise ValueError(
            f"tags {sig} 不支持 tool {chosen!r}（可选：{' / '.join(allowed)}）"
        )
    return chosen


def tag_combos(local_availability: dict[str, bool] | None = None) -> list[dict[str, Any]]:
    """`GET /step-configs` / `GET /automation/options` 的 `tag_combos`（7 项，按 ALL_TAG_COMBOS 顺序）。

    `local_availability`（task-217，可选）：`{组合签名: bool}`；给出时给 `local` 的 tool_option
    补 `available`（如 `{"mark": detector_ok, "ocr": ocr_ok, "mark+ocr": detector_ok and ocr_ok}`）。
    不传时保持旧结构（仅 id/label/needs_vision），三参调用方不受影响。
    """
    out: list[dict[str, Any]] = []
    for sig in ALL_TAG_COMBOS:
        meta = _COMBO_META[sig]
        tags = sig.split("+")
        tool_options = []
        for tid in COMBO_TOOL_RULES[sig]:
            label = meta["tool_labels"].get(tid) or _TOOL_LABELS[tid][0]
            option: dict[str, Any] = {
                "id": tid,
                "label": label,
                "needs_vision": _TOOL_LABELS[tid][1],
            }
            if tid == "local" and local_availability is not None:
                option["available"] = bool(local_availability.get(sig, False))
            tool_options.append(option)
        out.append(
            {
                "id": sig,
                "label": meta["label"],
                "tags": tags,
                "description": meta["description"],
                "default_tool": DEFAULT_TOOL_BY_COMBO[sig],
                "tool_options": tool_options,
            }
        )
    return out


# ---------------------------------------------------------------------------
# 7 套内置默认提示词（完整 system 指令主体；`default_prompts` 原样下发）
# ---------------------------------------------------------------------------
DEFAULT_PROMPTS: dict[str, str] = {
    "mark": """你是漫画/图片排版分析助手。你会看到一页漫画图片（可能含文字气泡、旁白、拟声词）。
请找出页面中所有应当翻译的文字区域，并按从上到下、从左到右排序（同一行从左到右）。
只输出一个 JSON 对象，不要 markdown 代码块，不要任何解释。格式：
{"boxes":[{"bbox":[x0,y0,x1,y1],"text":"原文文字","position":"IN"}]}
- bbox：归一化坐标 0~1（x0,y0=左上；x1,y1=右下），相对整张图片的宽高。
- text：该框内的可见原文（保持原语言；确实看不清时给空字符串）。
- position：文字在气泡/框内为 "IN"；位于框外（拟声词、页边旁白等）为 "OUT"；不确定给 "IN"。
- 同一段连续文字合并为 1 个框；不要输出页码、水印、纯装饰。若无文字，返回 {"boxes":[]}。""",
    "extract": """你是 OCR 文字识别助手。你会看到一页漫画图片，以及若干已经标好的文本框（编号 i 和归一化 bbox）。
请逐个框识别框内的原文文字。
只输出一个 JSON 对象，不要 markdown 代码块，不要解释。格式：
{"texts":[{"i":0,"text":"..."}]}
- i 必须与给定编号一致（每个编号都要给出）；text 保持原语言文字；实在看不清给空字符串；不要翻译。""",
    "translate_text": """你是专业漫画翻译。请把给定的原文列表翻译成目标语言。要求：语气自然、简洁，符合漫画对白；保留标点与换行；译文输出时请根据语义与语气适当换行（长句可分行，避免整段过长不换行）；人名/术语前后一致；不要输出原文或解释。
只输出一个 JSON 对象，不要 markdown 代码块，不要任何解释。格式：
{"translations":[{"i":0,"text":"译文"}]}
- i 必须与给定编号一致，并覆盖每一个编号。""",
    "translate_vision": """你是专业漫画翻译（图片翻译）：直接看漫画图片和已经标好的文本框，把每个框里的原文翻译成目标语言（不需要先提取/输出原文）。
只输出一个 JSON 对象，不要 markdown 代码块，不要任何解释。格式：
{"translations":[{"i":0,"text":"译文"}]}
- i 必须与给定编号一致，并覆盖每一个编号；text 是目标语言译文。
- 语气自然、简洁，符合漫画对白；人名/术语前后一致；译文输出时请根据语义与语气适当换行（长句可分行，避免整段过长不换行）；不要输出原文或解释。""",
    "mark_translate": """你是专业漫画排版分析与翻译助手。你会看到一页漫画图片（可能含文字气泡、旁白、拟声词）。
请找出页面中所有应当翻译的文字区域，并直接给出每个框内文字的目标语言译文（不需要输出原文）。
只输出一个 JSON 对象，不要 markdown 代码块，不要任何解释。格式：
{"boxes":[{"bbox":[x0,y0,x1,y1],"translation":"译文","position":"IN"}]}
- bbox：归一化坐标 0~1（x0,y0=左上；x1,y1=右下），相对整张图片的宽高。
- translation：该框内文字的目标语言译文（语气自然、简洁，符合漫画对白；人名/术语前后一致）；译文输出时请根据语义与语气适当换行（长句可分行，避免整段过长不换行）。
- position：文字在气泡/框内为 "IN"；位于框外（拟声词、页边旁白等）为 "OUT"；不确定给 "IN"。
- 同一段连续文字合并为 1 个框；不要输出页码、水印、纯装饰。若无文字，返回 {"boxes":[]}。""",
    "extract_translate": """你是漫画 OCR 与翻译助手。你会看到一页漫画图片，以及若干已经标好的文本框（编号 i 和归一化 bbox）。
请逐个框识别框内原文，并直接给出目标语言译文（一次完成；原文与译文都要给）。
只输出一个 JSON 对象，不要 markdown 代码块，不要解释。格式：
{"items":[{"i":0,"text":"原文","translation":"译文"}]}
- i 必须与给定编号一致（每个编号都要给出）；text 保持原语言文字；translation 为目标语言译文；实在看不清时 text 给空字符串。
- 语气自然、简洁，符合漫画对白；保留标点；译文输出时请根据语义与语气适当换行（长句可分行，避免整段过长不换行）；人名/术语前后一致。""",
    "mark_ocr_translate": """你是专业漫画排版分析、OCR 与翻译助手。你会看到一页漫画图片（可能含文字气泡、旁白、拟声词）。
请找出页面中所有应当翻译的文字区域，识别框内原文，并直接给出目标语言译文（一次完成，框/原文/译文都要给）。
只输出一个 JSON 对象，不要 markdown 代码块，不要任何解释。格式：
{"boxes":[{"bbox":[x0,y0,x1,y1],"text":"原文文字","translation":"译文","position":"IN"}]}
- bbox：归一化坐标 0~1（x0,y0=左上；x1,y1=右下），相对整张图片的宽高。
- text：该框内的可见原文（保持原语言；看不清时给空字符串）；translation：该框的目标语言译文，译文输出时请根据语义与语气适当换行（长句可分行，避免整段过长不换行）。
- position：文字在气泡/框内为 "IN"；位于框外（拟声词、页边旁白等）为 "OUT"；不确定给 "IN"。
- 同一段连续文字合并为 1 个框；不要输出页码、水印、纯装饰。若无文字，返回 {"boxes":[]}。""",
}
PROMPT_KINDS: tuple[str, ...] = tuple(DEFAULT_PROMPTS.keys())

#: 自定义 prompt「是否已自带 JSON 格式要求」的判定关键词：每个 kind 需同时出现（小写子串）
_FORMAT_TOKENS: dict[str, tuple[str, ...]] = {
    "mark": ("json", "boxes", "bbox"),
    "extract": ("json", "texts"),
    "translate_text": ("json", "translations"),
    "translate_vision": ("json", "translations"),
    "mark_translate": ("json", "boxes", "translation"),
    "extract_translate": ("json", "items", "translation"),
    "mark_ocr_translate": ("json", "boxes", "translation"),
}

#: prompt 没写全格式时追加的固定要求
FORMAT_BLOCKS: dict[str, str] = {
    "mark": (
        "输出要求：只输出一个 JSON 对象（不要 markdown 代码块或解释）："
        '{"boxes":[{"bbox":[x0,y0,x1,y1],"text":"原文文字","position":"IN"}]}；'
        "bbox 为归一化坐标 0~1（左上/右下）；position 为 \"IN\" 或 \"OUT\"；若无文字返回 {\"boxes\":[]}。"
    ),
    "extract": (
        "输出要求：只输出一个 JSON 对象（不要 markdown 代码块或解释）："
        '{"texts":[{"i":0,"text":"原文文字"}]}；i 与给定框编号一致；text 保持原语言（不要翻译），看不清给空字符串。'
    ),
    "translate_text": (
        "输出要求：只输出一个 JSON 对象（不要 markdown 代码块或解释）："
        '{"translations":[{"i":0,"text":"译文"}]}；i 与给定编号一致，覆盖每个编号；text 为目标语言译文。'
    ),
    "translate_vision": (
        "输出要求：只输出一个 JSON 对象（不要 markdown 代码块或解释）："
        '{"translations":[{"i":0,"text":"译文"}]}；i 与给定框编号一致，覆盖每个框；text 为目标语言译文。'
    ),
    "mark_translate": (
        "输出要求：只输出一个 JSON 对象（不要 markdown 代码块或解释）："
        '{"boxes":[{"bbox":[x0,y0,x1,y1],"translation":"译文","position":"IN"}]}；'
        "bbox 为归一化坐标 0~1；translation 为目标语言译文；position 为 \"IN\" 或 \"OUT\"；若无文字返回 {\"boxes\":[]}。"
    ),
    "extract_translate": (
        "输出要求：只输出一个 JSON 对象（不要 markdown 代码块或解释）："
        '{"items":[{"i":0,"text":"原文","translation":"译文"}]}；i 与给定框编号一致，覆盖每个框；text 保留原文，translation 为目标语言译文。'
    ),
    "mark_ocr_translate": (
        "输出要求：只输出一个 JSON 对象（不要 markdown 代码块或解释）："
        '{"boxes":[{"bbox":[x0,y0,x1,y1],"text":"原文","translation":"译文","position":"IN"}]}；'
        "bbox 为归一化坐标 0~1；text 为原文，translation 为目标语言译文；position 为 \"IN\" 或 \"OUT\"；若无文字返回 {\"boxes\":[]}。"
    ),
}


def build_system_prompt(kind: str, custom: str | None) -> str:
    """某阶段实际 system 指令：custom 为空→默认；非空→指令主体 +（缺格式关键词时）固定格式块。"""
    base = DEFAULT_PROMPTS.get(kind)
    if base is None:
        raise KeyError(f"未知提示词类型: {kind!r}")
    text = (custom or "").strip()
    if not text:
        return base
    low = text.lower()
    if all(token in low for token in _FORMAT_TOKENS[kind]):
        return text
    return text + "\n\n" + FORMAT_BLOCKS[kind]


def prompt_kind_for(tags: Any, tool: str) -> str:
    """(tags, tool) → 提示词 kind（见 task-140 映射）。"""
    tagset = set(canonical_tags(tags))
    if "translate" in tagset:
        if "mark" in tagset and "ocr" in tagset:
            return "mark_ocr_translate"
        if "mark" in tagset:
            return "mark_translate"
        if "ocr" in tagset:
            return "extract_translate"
        return "translate_text" if tool == "text_llm" else "translate_vision"
    if "mark" in tagset:
        return "mark"
    if "ocr" in tagset:
        return "extract"
    raise ValueError(f"无法为 tags={sorted(tagset)} 选择提示词")


# ---------------------------------------------------------------------------
# 输入模型（Pydantic；语义校验在 store → 422）
# ---------------------------------------------------------------------------
class PresetModelRefIn(BaseModel):
    profile_id: str = Field(default="", max_length=64)
    model: str = Field(default="", max_length=300)
    reasoning: str | None = Field(default=None, max_length=20)


class PresetStageIn(BaseModel):
    """v1 旧 stages 入参（兼容用；会被转成 steps）。"""

    tool: str = Field(default="off", max_length=40)
    config_id: str | None = Field(default=None, max_length=64)
    model: PresetModelRefIn | None = None
    prompt: str | None = Field(default=None, max_length=MAX_PROMPT_LENGTH)
    target_language: str | None = Field(default=None, max_length=64)


class PresetStagesIn(BaseModel):
    mark: PresetStageIn = Field(default_factory=PresetStageIn)
    extract: PresetStageIn = Field(default_factory=PresetStageIn)
    translate: PresetStageIn = Field(default_factory=PresetStageIn)


class PresetStepIn(BaseModel):
    """v3 steps 入参：v2 字段 + `prompt_profile_id? / prompt_overrides? / checks?`。"""

    config_id: str | None = Field(default=None, max_length=64)
    tags: list[str] | None = None
    tool: str | None = Field(default=None, max_length=40)
    model: PresetModelRefIn | None = None
    prompt: str | None = Field(default=None, max_length=MAX_PROMPT_LENGTH)
    target_language: str | None = Field(default=None, max_length=64)
    #: task-311：提示词库 profile 引用（None/"" → 默认 pp_default）
    prompt_profile_id: str | None = Field(default=None, max_length=64)
    #: task-311：预设步骤级分层覆盖 `{base, task}`；"" = 用 profile/内置
    prompt_overrides: dict[str, Any] | None = None
    #: task-311：翻译步检查默认 `{source,boxes,order}`：auto | on | off | embedded
    checks: Any = None


class PresetOptionsIn(BaseModel):
    # round31：未知 options 键原样透传（`model_dump()` 会带上 extra；store 再原样落盘）。
    # 后端以后新增 options 字段时，旧前端保存预设不会把它们删掉。
    model_config = ConfigDict(extra="allow")

    overwrite: str = Field(default="fill", max_length=20)
    concurrency: Any = 1
    #: task-311：全量 LLM 时是否按 provenance 自动跳过 source/boxes（默认 True）
    auto_skip_redundant: Any = True
    #: task-48：术语库选项（可选；缺省/None=不写该键=off，避免旧客户端/旧预设额外消耗）
    glossary: Any = None


class PresetCreateIn(BaseModel):
    name: str = Field(default="", max_length=MAX_PRESET_NAME)
    description: str | None = Field(default=None, max_length=MAX_PRESET_DESCRIPTION)
    steps: list[PresetStepIn] | None = None
    stages: PresetStagesIn | None = None
    options: PresetOptionsIn | None = None
    tags: list[str] | None = None
    ui: dict[str, Any] | None = None


class PresetUpdateIn(BaseModel):
    """PUT：只更新出现的字段；`steps`/`stages` 出现即整体替换 steps（steps 优先）。"""

    name: str | None = Field(default=None, max_length=MAX_PRESET_NAME)
    description: str | None = Field(default=None, max_length=MAX_PRESET_DESCRIPTION)
    steps: list[PresetStepIn] | None = None
    stages: PresetStagesIn | None = None
    options: PresetOptionsIn | None = None
    tags: list[str] | None = None
    ui: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------
class PresetValidationError(ValueError):
    """预设校验失败（API 层 → 422 PRESET_INVALID）。"""

    code = "PRESET_INVALID"


class PresetDuplicateTagError(PresetValidationError):
    """跨步骤 tag 重复（422 AUTOMATION_DUPLICATE_TAG）。"""

    code = "AUTOMATION_DUPLICATE_TAG"

    def __init__(self, message: str, *, tag: str = "", step_indices: list[int] | None = None):
        super().__init__(message)
        self.tag = tag
        self.step_indices = step_indices or []


class PresetNotFoundError(LookupError):
    """预设不存在（API 层 → 404 PRESET_NOT_FOUND）。"""


# ---------------------------------------------------------------------------
# 规范化工具
# ---------------------------------------------------------------------------
def _clean_model(raw: Any, label: str = "step") -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise PresetValidationError(f"{label} 的 model 必须是对象或 null")
    profile_id = str(raw.get("profile_id") or "").strip()
    model = str(raw.get("model") or "").strip()
    if not profile_id or not model:
        raise PresetValidationError(f"{label} 的 model 需要 profile_id 与 model（或给 null）")
    out: dict[str, Any] = {"profile_id": profile_id, "model": model}
    reasoning = raw.get("reasoning")
    if reasoning is not None:
        text = str(reasoning).strip()
        if text:
            out["reasoning"] = text
    return out


def _clean_prompt(raw: Any, label: str = "step") -> str:
    text = "" if raw is None else str(raw)
    if len(text) > MAX_PROMPT_LENGTH:
        raise PresetValidationError(f"{label} 的 prompt 过长（>{MAX_PROMPT_LENGTH} 字符）")
    return text


def _clean_prompt_profile_id(raw: Any, label: str = "step") -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if len(text) > 64:
        raise PresetValidationError(f"{label} 的 prompt_profile_id 过长（>64 字符）")
    return text


def _clean_prompt_overrides(raw: Any, label: str = "step") -> dict[str, str]:
    """步骤/预设级分层提示词覆盖：只允许 `base` / `task`，"" = 用 profile/内置默认。"""
    out = {"base": "", "task": ""}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        raise PresetValidationError(f"{label} 的 prompt_overrides 必须是对象 {{base, task}}")
    for key in ("base", "task"):
        value = raw.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise PresetValidationError(f"{label}.prompt_overrides.{key} 必须是字符串")
        if len(value) > MAX_PROMPT_LENGTH:
            raise PresetValidationError(
                f"{label}.prompt_overrides.{key} 过长（>{MAX_PROMPT_LENGTH} 字符）"
            )
        out[key] = value
    return out


def _clean_checks(raw: Any, tags: list[str], label: str = "step") -> dict[str, str] | None:
    """步骤检查默认（仅 translate 步有效）：`{source,boxes,order}` → auto|on|off|embedded。

    * 非 translate 步：恒 None（传了忽略）；
    * 内嵌组合步（含 translate 且有 mark/ocr 同 tag）：缺省 = 三键 embedded；
    * 单独 translate 步：缺省 None（运行时按 options / 旧字段解析）。
    """
    if "translate" not in tags:
        return None
    if raw is None:
        if len(tags) > 1:
            return {key: "embedded" for key in ("source", "boxes", "order")}
        return None
    try:
        return normalize_checks_spec(raw)
    except ValueError as exc:
        raise PresetValidationError(f"{label} 的 checks 不合法：{exc}") from None


def _clean_tags_field(raw: Any) -> list[str]:
    """预设标签（推荐/llm_full/tool…）：小写、去重、≤20 个。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise PresetValidationError("tags 必须是字符串数组")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise PresetValidationError("tags 里只能是字符串")
        tag = item.strip().lower()
        if not tag:
            continue
        if len(tag) > 32:
            raise PresetValidationError(f"tags 项过长（>32 字符）：{tag[:40]!r}")
        if tag not in out:
            out.append(tag)
    if len(out) > 20:
        raise PresetValidationError("tags 最多 20 个")
    return out


def _clean_ui(raw: Any) -> dict[str, Any]:
    """预设展示 UI 提示（llm_full / auto_complete / tools 等）；仅存 JSON 小对象。"""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PresetValidationError("ui 必须是对象")
    try:
        text = json.dumps(raw, ensure_ascii=False)
    except (TypeError, ValueError):
        raise PresetValidationError("ui 必须是可 JSON 序列化的对象") from None
    if len(text) > 4000:
        raise PresetValidationError("ui 过大（>4000 字符）")
    return json.loads(text)


def _clean_target(raw: Any, tags: list[str], label: str = "step") -> str | None:
    if "translate" not in tags:
        return None  # 不含 translate 的组合恒为 null（传了忽略）
    if raw is None:
        return None
    text = str(raw).strip() or None
    if text is not None and len(text) > 64:
        raise PresetValidationError(f"{label} 的 target_language 过长（>64 字符）")
    return text


def _clean_name(raw: Any, *, required: bool) -> str:
    text = "" if raw is None else str(raw).strip()
    if not text:
        if required:
            raise PresetValidationError("预设名称不能为空")
        return ""
    if len(text) > MAX_PRESET_NAME:
        raise PresetValidationError(f"预设名称过长（>{MAX_PRESET_NAME} 字符）")
    return text


def _clean_description(raw: Any) -> str:
    text = "" if raw is None else str(raw)
    if len(text) > MAX_PRESET_DESCRIPTION:
        raise PresetValidationError(f"预设说明过长（>{MAX_PRESET_DESCRIPTION} 字符）")
    return text


def normalize_options(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {"overwrite": "fill", "concurrency": 1, "auto_skip_redundant": True}
    if not isinstance(raw, dict):
        raise PresetValidationError("options 必须是对象")
    overwrite = str(raw.get("overwrite") or "fill").strip().lower()
    if overwrite not in ("fill", "overwrite"):
        raise PresetValidationError(f"options.overwrite 只支持 fill / overwrite，收到 {overwrite!r}")
    concurrency_raw = raw.get("concurrency", 1)
    if isinstance(concurrency_raw, bool):
        raise PresetValidationError("options.concurrency 必须是 1~8 的整数")
    try:
        concurrency = int(concurrency_raw)
    except (TypeError, ValueError):
        raise PresetValidationError("options.concurrency 必须是 1~8 的整数") from None
    if not (1 <= concurrency <= 8):
        raise PresetValidationError(f"options.concurrency 必须在 1~8 之间，收到 {concurrency}")
    skip_raw = raw.get("auto_skip_redundant", True)
    if isinstance(skip_raw, bool):
        auto_skip = skip_raw
    elif isinstance(skip_raw, str) and skip_raw.strip().lower() in {"true", "false", "1", "0"}:
        auto_skip = skip_raw.strip().lower() in {"true", "1"}
    else:
        raise PresetValidationError("options.auto_skip_redundant 必须是布尔值")
    out: dict[str, Any] = {"overwrite": overwrite, "concurrency": concurrency, "auto_skip_redundant": auto_skip}
    # round31：未知 options 键原样保留（前向兼容；FE 同样透传并转回 snake_case）。
    # 已知键仍由下面的规范化结果覆盖，避免别名/旧值干扰。
    for key, value in raw.items():
        if key not in {"overwrite", "concurrency", "auto_skip_redundant", "glossary"}:
            out[key] = copy.deepcopy(value)
    # task-48：glossary 仅在显式给出时规范化保存/回显（内置 14 条预设缺省无该键 = off）
    if raw.get("glossary") is not None:
        try:
            out["glossary"] = normalize_glossary_options(raw.get("glossary"))
        except GlossaryOptionsError as exc:
            raise PresetValidationError(f"options.glossary 不合法：{exc}") from None
    return out


def _step_dict(
    *,
    config_id: str | None,
    tags: list[str],
    tool: str,
    model: dict[str, Any] | None,
    prompt: str,
    target_language: str | None,
    prompt_profile_id: str | None = None,
    prompt_overrides: dict[str, str] | None = None,
    checks: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "config_id": config_id,
        "tags": tags,
        "tool": tool,
        "model": model,
        "prompt": prompt,
        "target_language": target_language if "translate" in tags else None,
        "prompt_profile_id": prompt_profile_id,
        "prompt_overrides": prompt_overrides or {"base": "", "task": ""},
        "checks": checks,
    }


def _step_from_config(
    cfg: dict[str, Any], config_id: str, fallback: dict[str, Any] | None = None
) -> dict[str, Any]:
    """步骤配置快照；v3 新字段（prompt_profile_id / prompt_overrides / checks）config 未给时回退 inline。"""
    tags = canonical_tags(cfg.get("tags"))
    tool = str(cfg.get("tool") or "")
    if tool not in COMBO_TOOL_RULES["+".join(tags)]:
        raise PresetValidationError(f"步骤配置 {config_id} 的 tool 与 tags 不合法：{tool!r}")
    fallback = fallback or {}
    cfg_profile = _clean_prompt_profile_id(cfg.get("prompt_profile_id"), "步骤配置")
    cfg_overrides = _clean_prompt_overrides(cfg.get("prompt_overrides"), "步骤配置")
    cfg_checks = _clean_checks(cfg.get("checks"), tags, "步骤配置")
    fb_profile = _clean_prompt_profile_id(fallback.get("prompt_profile_id"), "step")
    fb_overrides = _clean_prompt_overrides(fallback.get("prompt_overrides"), "step")
    fb_checks = _clean_checks(fallback.get("checks"), tags, "step")
    return _step_dict(
        config_id=config_id,
        tags=tags,
        tool=tool,
        model=_clean_model(cfg.get("model"), "步骤配置"),
        prompt=_clean_prompt(cfg.get("prompt"), "步骤配置"),
        target_language=_clean_target(cfg.get("target_language"), tags),
        prompt_profile_id=cfg_profile or fb_profile,
        prompt_overrides={
            "base": cfg_overrides["base"] or fb_overrides["base"],
            "task": cfg_overrides["task"] or fb_overrides["task"],
        },
        checks=cfg_checks if cfg_checks is not None else fb_checks,
    )


def normalize_steps(raw_steps: Any, config_lookup: Any = None) -> list[dict[str, Any]]:
    """校验并规范化 steps 数组（保存/读取共用）。

    * 每项：`config_id` 命中（get_raw 返回 dict）→ 用 config 的 tags/tool/model/prompt(/target) **快照**（inline 被覆盖）；
    * config_id 不存在（或未给）→ 用 inline：必须有合法 `tags`；`tool` 缺省 → combo 默认；model 可 null；prompt ""=默认；
    * 跨步骤 tag 重复 → `PresetDuplicateTagError`（422 AUTOMATION_DUPLICATE_TAG）。
    """
    if raw_steps is None:
        raw_steps = []
    if not isinstance(raw_steps, list):
        raise PresetValidationError("steps 必须是数组")
    if len(raw_steps) > MAX_STEPS:
        raise PresetValidationError(f"steps 最多 {MAX_STEPS} 步")
    out: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for index, raw in enumerate(raw_steps):
        if not isinstance(raw, dict):
            raise PresetValidationError(f"steps[{index}] 必须是对象")
        label = f"steps[{index}]"
        config_id = raw.get("config_id")
        if config_id is not None:
            config_id = str(config_id).strip() or None
        if config_id is not None and len(config_id) > 64:
            raise PresetValidationError(f"{label}.config_id 过长（>64 字符）")
        cfg: dict[str, Any] | None = None
        if config_id and callable(config_lookup):
            found = config_lookup(config_id)
            if isinstance(found, dict):
                cfg = found
        if cfg is not None:
            step = _step_from_config(cfg, config_id, fallback=raw)
        else:
            raw_tags = raw.get("tags")
            if raw_tags is None:
                raise PresetValidationError(
                    f"{label} 需要 config_id（命中步骤配置）或提供 tags + tool"
                )
            try:
                tags = canonical_tags(raw_tags)
            except ValueError as exc:
                raise PresetValidationError(f"{label}.tags 不合法：{exc}") from None
            try:
                tool = resolve_step_tool(tags, raw.get("tool"))
            except ValueError as exc:
                raise PresetValidationError(f"{label}：{exc}") from None
            step = _step_dict(
                config_id=config_id,
                tags=tags,
                tool=tool,
                model=_clean_model(raw.get("model"), label),
                prompt=_clean_prompt(raw.get("prompt"), label),
                target_language=_clean_target(raw.get("target_language"), tags, label),
                prompt_profile_id=_clean_prompt_profile_id(
                    raw.get("prompt_profile_id"), label
                ),
                prompt_overrides=_clean_prompt_overrides(
                    raw.get("prompt_overrides"), label
                ),
                checks=_clean_checks(raw.get("checks"), tags, label),
            )
        for tag in step["tags"]:
            if tag in seen:
                prev = seen[tag]
                raise PresetDuplicateTagError(
                    f"tag 重复：{tag}（第 {index + 1} 步与第 {prev + 1} 步）",
                    tag=tag,
                    step_indices=[prev, index],
                )
            seen[tag] = index
        out.append(step)
    return out


# ---------------------------------------------------------------------------
# v1 stages → v2 steps 兼容转换
# ---------------------------------------------------------------------------
_v1_tool_to_tags: dict[tuple[str, str], list[str] | None] = {
    ("mark", "llm"): ["mark", "ocr"],
    ("mark", "local"): ["mark"],
    ("mark", "off"): None,
    ("extract", "llm"): ["ocr"],
    ("extract", "local"): ["ocr"],  # task-217：旧 stages.extract=local → [ocr] + tool=local
    ("extract", "off"): None,
    ("translate", "text_llm"): ["translate"],
    ("translate", "vision_llm"): ["translate"],
    ("translate", "llm"): ["translate"],  # 旧别名 → text_llm
    ("translate", "off"): None,
}

#: 旧 stages 入参各阶段的合法 tool（预设/旧 body 兼容；非法 → PRESET_INVALID / AUTOMATION_TOOL_INVALID）
_LEGACY_STAGE_TOOL_RULES: dict[str, tuple[str, ...]] = {
    "mark": ("off", "local", "llm"),
    "extract": ("off", "local", "llm"),
    "translate": ("off", "text_llm", "vision_llm", "llm"),
}


def _inline_step_from_v1(tags: list[str], tool: str, raw: dict[str, Any]) -> dict[str, Any]:
    canonical = canonical_tags(tags)
    return _step_dict(
        config_id=None,
        tags=canonical,
        tool=tool,
        model=_clean_model(raw.get("model"), "stage"),
        prompt=_clean_prompt(raw.get("prompt"), "stage"),
        target_language=_clean_target(raw.get("target_language"), tags, "stage"),
        prompt_profile_id=_clean_prompt_profile_id(raw.get("prompt_profile_id"), "stage"),
        prompt_overrides=_clean_prompt_overrides(raw.get("prompt_overrides"), "stage"),
        checks=_clean_checks(raw.get("checks"), canonical, "stage"),
    )


def convert_stages_to_steps(stages: Any, config_lookup: Any = None) -> list[dict[str, Any]]:
    """把旧 `stages{mark,extract,translate}` 转成 v2 `steps`（尽量保行为；task-140 兼容 & 迁移）。

    * mark llm → `[mark, ocr]`（旧 mark 提示词本就出框+原文）；mark local → `[mark]`；
    * extract llm → `[ocr]`（tool=llm）；extract local → `[ocr]`（tool=local，本地 OCR）；若 mark llm 已含 ocr → **忽略 extract**（不重复 tag / 不重复调用）；
    * translate text_llm / llm → `[translate]` text_llm；vision_llm → `[translate]` vision_llm；
    * tool=off → 不产生步骤；config_id 命中（已迁移的 v2 配置）→ 以 config 的 tags/tool/... 为准。
    """
    if stages is None:
        return []
    if hasattr(stages, "model_dump"):
        stages = stages.model_dump()
    if not isinstance(stages, dict):
        return []

    def _raw(name: str) -> dict[str, Any]:
        value = stages.get(name) or {}
        if hasattr(value, "model_dump"):
            value = value.model_dump()
        return value if isinstance(value, dict) else {}

    for _name in ("mark", "extract", "translate"):
        _tool = str(_raw(_name).get("tool") or "off").strip().lower()
        _allowed = _LEGACY_STAGE_TOOL_RULES[_name]
        if _tool not in _allowed:
            raise PresetValidationError(
                f"阶段 {_name} 不支持工具 {_tool!r}（可选：{' / '.join(_allowed)}）"
            )

    steps: list[dict[str, Any]] = []
    covered: set[str] = set()

    def _resolve(name: str, tool: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        raw = _raw(name)
        cid = raw.get("config_id")
        cid = str(cid).strip() if cid is not None else None
        if cid and callable(config_lookup):
            cfg = config_lookup(cid)
            if isinstance(cfg, dict):
                step = _step_from_config(cfg, cid, fallback=raw)
                # task-133 语义：translate.target_language 仅 config 非 null 时覆盖；config target=null 时
                # 保留旧 stage 的 inline target（旧 seed① 的 zh-CN 不丢）
                if "translate" in step["tags"] and step["target_language"] is None:
                    step["target_language"] = _clean_target(
                        raw.get("target_language"), step["tags"], "stage"
                    )
                return step, raw
        return None, raw

    # mark
    mark_raw = _raw("mark")
    mark_tool = str(mark_raw.get("tool") or "off").strip().lower()
    if mark_tool in ("local", "llm"):
        step, raw = _resolve("mark", mark_tool)
        if step is None:
            if mark_tool == "local":
                step = _inline_step_from_v1(["mark"], "local", raw)
            else:
                step = _inline_step_from_v1(["mark", "ocr"], "llm", raw)
        steps.append(step)
        covered.update(step["tags"])

    # extract（仅当 ocr 还没被覆盖；llm=视觉 LLM 提取，local=本地 OCR 提取）
    extract_raw = _raw("extract")
    extract_tool = str(extract_raw.get("tool") or "off").strip().lower()
    if extract_tool in ("llm", "local") and "ocr" not in covered:
        step, raw = _resolve("extract", extract_tool)
        if step is None:
            step = _inline_step_from_v1(["ocr"], extract_tool, raw)
        if "ocr" not in step["tags"]:
            # 配置 tags 不含 ocr 也不合法（v2 config 校验保证含）；保险跳过
            pass
        else:
            steps.append(step)
            covered.update(step["tags"])

    # translate
    tr_raw = _raw("translate")
    tr_tool = str(tr_raw.get("tool") or "off").strip().lower()
    if tr_tool in ("text_llm", "vision_llm", "llm"):
        step, raw = _resolve("translate", tr_tool)
        if step is None:
            step = _inline_step_from_v1(
                ["translate"],
                "vision_llm" if tr_tool == "vision_llm" else "text_llm",
                raw,
            )
        if "translate" not in covered:
            steps.append(step)
            covered.update(step["tags"])

    # 防御：若配置来源导致意想不到的重复，保留先出现者（真正重复在保存/运行时另有校验）
    deduped: list[dict[str, Any]] = []
    used: set[str] = set()
    for step in steps:
        if used & set(step["tags"]):
            continue
        deduped.append(step)
        used.update(step["tags"])
    return deduped


def derive_stages_view(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """steps → 旧 `stages{mark,extract,translate}` 派生视图（旧 AutomationBar 兼容 / 仅展示）。

    合成步骤（mark+ocr 等）会映射到对应多个 stage（共用同一 config_id）；**不保证旧 bar 能正确跑组合步骤**。
    """
    stages: dict[str, Any] = {
        "mark": {"tool": "off", "model": None, "prompt": "", "config_id": None},
        "extract": {"tool": "off", "model": None, "prompt": "", "config_id": None},
        "translate": {
            "tool": "off",
            "model": None,
            "prompt": "",
            "target_language": None,
            "config_id": None,
        },
    }
    for step in steps or []:
        if not isinstance(step, dict):
            continue
        tags = set(step.get("tags") or [])
        model = step.get("model")
        prompt = step.get("prompt") or ""
        cid = step.get("config_id")
        tool = step.get("tool")
        if "mark" in tags:
            stages["mark"] = {
                "tool": tool if tool in ("local", "llm") else "llm",
                "model": model,
                "prompt": prompt,
                "config_id": cid,
            }
        if "ocr" in tags:
            stages["extract"] = {
                "tool": tool if tool in ("local", "llm") else "llm",
                "model": model,
                "prompt": prompt,
                "config_id": cid,
            }
        if "translate" in tags:
            stages["translate"] = {
                "tool": tool if tool in ("text_llm", "vision_llm", "llm") else "text_llm",
                "model": model,
                "prompt": prompt,
                "target_language": step.get("target_language"),
                "config_id": cid,
            }
    return stages


def resolve_preset(preset: dict[str, Any], configs_by_id: Any) -> dict[str, Any]:
    """GET/POST/PUT `/presets` 输出：按 step.config_id 解析步骤配置现值（缺失 → 保留 snapshot），并附 stages 派生视图。"""
    out = json.loads(json.dumps(preset, ensure_ascii=False))
    resolved_steps: list[dict[str, Any]] = []
    for raw in out.get("steps") or []:
        if not isinstance(raw, dict):
            continue
        cid = raw.get("config_id")
        raw_tags = canonical_tags(raw.get("tags") or [])
        step = _step_dict(
            config_id=cid,
            tags=raw_tags,
            tool=str(raw.get("tool") or ""),
            model=(raw.get("model") if isinstance(raw.get("model"), dict) else None),
            prompt=str(raw.get("prompt") or ""),
            target_language=raw.get("target_language"),
            prompt_profile_id=_clean_prompt_profile_id(raw.get("prompt_profile_id")),
            prompt_overrides=_clean_prompt_overrides(raw.get("prompt_overrides")),
            checks=_clean_checks(raw.get("checks"), raw_tags),
        )
        cfg = configs_by_id.get(cid) if cid and hasattr(configs_by_id, "get") else None
        if isinstance(cfg, dict):
            tags = canonical_tags(cfg.get("tags"))
            tool = str(cfg.get("tool") or "")
            if combo_signature(tags) == combo_signature(step["tags"]) and tool in COMBO_TOOL_RULES["+".join(tags)]:
                pass
            # config 现值覆盖 tags/tool/model/prompt；translate.target_language 仅 config 非 null 时覆盖
            step["tags"] = tags
            step["tool"] = tool
            step["model"] = json.loads(json.dumps(cfg.get("model"), ensure_ascii=False))
            step["prompt"] = "" if cfg.get("prompt") is None else str(cfg.get("prompt"))
            cfg_profile = _clean_prompt_profile_id(cfg.get("prompt_profile_id"), "步骤配置")
            cfg_overrides = _clean_prompt_overrides(cfg.get("prompt_overrides"), "步骤配置")
            cfg_checks = _clean_checks(cfg.get("checks"), tags, "步骤配置")
            step["prompt_profile_id"] = cfg_profile or step["prompt_profile_id"]
            step["prompt_overrides"] = {
                "base": cfg_overrides["base"] or step["prompt_overrides"]["base"],
                "task": cfg_overrides["task"] or step["prompt_overrides"]["task"],
            }
            if cfg_checks is not None:
                step["checks"] = cfg_checks
            if "translate" in tags:
                if cfg.get("target_language") is not None:
                    step["target_language"] = cfg["target_language"]
                step["target_language"] = step.get("target_language") if "translate" in tags else None
            else:
                step["target_language"] = None
        resolved_steps.append(step)
    out["steps"] = resolved_steps
    out["stages"] = derive_stages_view(resolved_steps)
    return out


# ---------------------------------------------------------------------------
# seed 模板（fresh：4 条预设；v2 步骤配置 seed 在 step_configs.py）
# ---------------------------------------------------------------------------
def _seed_templates() -> list[dict[str, Any]]:
    """fresh seed（v3）：10 条完整流程 + 4 条工具型；默认 = `fp_local_ocr_vision`。

    返回模板带固定 id（旧 v2 seed 迁移保留原 id、仅改名为新名并补默认字段）。
    """

    def _step(
        tags: list[str],
        tool: str,
        *,
        checks: dict[str, str] | None = None,
        profile: str | None | bool = "auto",
    ) -> dict[str, Any]:
        return {
            "tags": list(tags),
            "tool": tool,
            "model": None,
            "prompt": "",
            "target_language": None,
            "prompt_profile_id": ("pp_default" if profile == "auto" else profile)
            if tool != "local"
            else None,
            "prompt_overrides": {"base": "", "task": ""},
            "checks": checks,
        }

    checks_embedded = {"source": "embedded", "boxes": "embedded", "order": "embedded"}
    checks_on = {"source": "on", "boxes": "on", "order": "on"}
    checks_auto = {"source": "auto", "boxes": "auto", "order": "on"}
    checks_no_source = {"source": "off", "boxes": "on", "order": "on"}
    checks_order_only = {"source": "off", "boxes": "off", "order": "on"}
    checks_off = {"source": "off", "boxes": "off", "order": "off"}
    #: task-64 默认：LLM 核对/纠正原文并输出翻译；默认不纠正框、不重排（只检查原文）
    checks_source_only = {"source": "on", "boxes": "off", "order": "off"}
    opts = {"overwrite": "fill", "concurrency": 1, "auto_skip_redundant": True}

    return [
        {
            "id": "fp_all_llm",
            "name": "全 LLM 一步到位",
            "description": "1 次多模态调用/页：出框 + 原文 + 框内/外 + 横竖排 + 按图上下文翻译 + 阅读顺序（检查内嵌，无需 corrections）。",
            "tags": ["recommended", "llm_full"],
            "ui": {"llm_full": True, "auto_complete": True},
            "steps": [
                _step(["mark", "ocr", "translate"], "llm", checks=checks_embedded),
            ],
            "options": opts,
        },
        {
            "id": "fp_all_llm_two_stage",
            "name": "全量 LLM 两段式：LLM 框选+OCR → LLM 翻译",
            "description": "第一段 LLM 出框+原文；第二段多模态按图翻译。全量 LLM：本轮上游已产出的页自动跳过核对原文/修正框选，重排与翻译照常（已有旧框的页仍检查）。",
            "tags": ["recommended", "llm_full"],
            "ui": {"llm_full": True},
            "steps": [
                _step(["mark", "ocr"], "llm"),
                _step(["translate"], "vision_llm", checks=checks_auto),
            ],
            "options": opts,
        },
        {
            "id": "fp_all_llm_text",
            "name": "LLM 框选+OCR → 文字翻译",
            "description": "LLM 一次调用出框+原文，再用文本 LLM 按原文批量翻译（无图，不做框选/原文检查与重排）。",
            "tags": ["llm"],
            "ui": {},
            "steps": [
                _step(["mark", "ocr"], "llm"),
                _step(["translate"], "text_llm", checks=checks_off),
            ],
            "options": opts,
        },
        {
            "id": "fp_llm_mark_local_ocr_vision",
            "name": "LLM 仅框选 → 本地 OCR → 多模态翻译+检查/重排",
            "description": "LLM 只出框（不识别原文）；本地 OCR 回填原文；多模态按图翻译并检查/修正。框选来自 LLM（本轮重跑页会跳过框选修正），原文来自本地 OCR（仍核对原文）。",
            "tags": [],
            "ui": {},
            "steps": [
                _step(["mark"], "llm"),
                _step(["ocr"], "local"),
                _step(["translate"], "vision_llm", checks=checks_on),
            ],
            "options": opts,
        },
        {
            "id": "fp_local_ocr_vision",
            "name": "本地框选 → 本地识别 → LLM 纠正原文+翻译 → 识别字体 → 导出",
            "description": "默认一键流程：①本地框选打标 ②本地识别（OCR）③LLM 按图核对并纠正原文、输出翻译（默认不纠正框、不重排框顺序）④本地批量识别字体 ⑤导出（默认 ZIP 下载）。字体/导出为本地收尾步骤；可在自动化条手动取消任意步骤或调整选项。",
            "tags": ["recommended"],
            "ui": {"default_hint": True, "local_tail_steps": ["font", "export"]},
            "steps": [
                _step(["mark"], "local"),
                _step(["ocr"], "local"),
                _step(["translate"], "vision_llm", checks=checks_source_only),
            ],
            "options": opts,
        },
        {
            "id": "fp_local_llm_ocr_vision",
            "name": "本地框选 → LLM 识别文本 → 多模态翻译+检查/重排",
            "description": "本地框选；LLM 识别原文；多模态按图翻译并按勾选检查/重排。",
            "tags": [],
            "ui": {},
            "steps": [
                _step(["mark"], "local"),
                _step(["ocr"], "llm"),
                _step(["translate"], "vision_llm", checks=checks_on),
            ],
            "options": opts,
        },
        {
            "id": "fp_local_ocr_text",
            "name": "本地框选 → 本地 OCR → 文字翻译",
            "description": "传统流程：本地框选 + 本地 OCR 出原文，文本 LLM 按原文批量翻译（无图；不做检查/重排）。",
            "tags": [],
            "ui": {},
            "steps": [
                _step(["mark"], "local"),
                _step(["ocr"], "local"),
                _step(["translate"], "text_llm", checks=checks_off),
            ],
            "options": opts,
        },
        {
            "id": "fp_local_vision_no_ocr",
            "name": "本地框选 → 多模态翻译（不 OCR）",
            "description": "本地框选出框，多模态视觉 LLM 直接看图片+框列表翻译（不提取原文）；可修正框选（框内外/横竖排/拆分合并）与重排，不改已有原文。",
            "tags": [],
            "ui": {},
            "steps": [
                _step(["mark"], "local"),
                _step(["translate"], "vision_llm", checks=checks_no_source),
            ],
            "options": opts,
        },
        {
            "id": "fp_llm_mark_translate",
            "name": "LLM 框选+翻译（不输出原文）",
            "description": "LLM 一次调用出框 + 译文（不输出原文）；适合只需要译文的场景。",
            "tags": ["llm"],
            "ui": {"llm_full": True},
            "steps": [
                _step(["mark", "translate"], "llm", checks=checks_embedded),
            ],
            "options": opts,
        },
        {
            "id": "fp_translate_only",
            "name": "仅翻译（保框）",
            "description": "保留已有框与原文，只做多模态翻译；可勾选重排框顺序（fill 下全部已有译文时仍会调用模型只重排）。",
            "tags": ["tool"],
            "ui": {},
            "steps": [
                _step(["translate"], "vision_llm", checks=checks_order_only),
            ],
            "options": opts,
        },
        {
            "id": "fp_tool_mark_local",
            "name": "工具型：仅框选（本地）",
            "description": "只做本地框选，不识别原文、不翻译、不调用 LLM。",
            "tags": ["tool"],
            "ui": {"tools": True},
            "steps": [_step(["mark"], "local")],
            "options": opts,
        },
        {
            "id": "fp_tool_mark_llm",
            "name": "工具型：仅框选（LLM 仅出框）",
            "description": "只让视觉 LLM 出框，不写入原文、不翻译。",
            "tags": ["tool", "llm"],
            "ui": {"tools": True},
            "steps": [_step(["mark"], "llm")],
            "options": opts,
        },
        {
            "id": "fp_tool_ocr_local",
            "name": "工具型：仅 OCR（本地）",
            "description": "对已有框只做本地 OCR，不翻译、不重排。",
            "tags": ["tool"],
            "ui": {"tools": True},
            "steps": [_step(["ocr"], "local")],
            "options": opts,
        },
        {
            "id": "fp_tool_ocr_llm",
            "name": "工具型：仅 OCR（LLM）",
            "description": "对已有框只让视觉 LLM 识别原文，不翻译、不重排。",
            "tags": ["tool", "llm"],
            "ui": {"tools": True},
            "steps": [_step(["ocr"], "llm")],
            "options": opts,
        },
    ]


#: v1 seed 预设名 → v2 对应 seed 名（迁移时改名，id 不变）
_V1_SEED_RENAMES: dict[str, str] = {
    "全流程（视觉 LLM 打标 + 提取 → 文字翻译）": "全流程：AI 打标+OCR → 文字翻译",
    "本地打标 + 图片翻译（跳过提取文本）": "本地框选 → 多模态翻译（不看原文）",
}

#: v2 seed 预设名 → v3 对应 seed 名（v2→v3 迁移：改名、保留 id 与时间戳）
_V2_SEED_RENAMES: dict[str, str] = {
    "全流程：AI 打标+OCR → 多模态翻译": "全量 LLM 两段式：LLM 框选+OCR → LLM 翻译",
    "全流程：AI 打标+OCR → 文字翻译": "LLM 框选+OCR → 文字翻译",
    "一步到位：AI 打标+OCR+翻译（一次调用）": "全 LLM 一步到位",
    "本地框选 → 多模态翻译（不看原文）": "本地框选 → 多模态翻译（不 OCR）",
}

#: fresh seed 的默认预设 id
DEFAULT_SEED_PRESET_ID = "fp_local_ocr_vision"

#: task-43：旧内置默认预设 id（v1/v2 时代「LLM 框选+OCR → 文字翻译」；存量 v3 默认迁移前仍指向它）
LEGACY_SEED_PRESET_ID = "fp_01MAGCYF0NW4QM87F3YMTYHVYJ"

#: task-43：一次性默认流程迁移标记。写入 `flow_presets.json` 的 `migrations`；
#: 一旦存在，后续加载不再覆盖用户默认（包括用户又把 `LEGACY_SEED_PRESET_ID` 设为默认）。
DEFAULT_FLOW_MIGRATION = "default_flow_local_ocr_vision_v1"

#: task-64：默认流程升级为 5 步（本地框选 → 本地识别 → LLM 纠正原文+翻译 → 识别字体 → 导出；默认不纠正框）。
#: 第二个一次性迁移标记；与 `DEFAULT_FLOW_MIGRATION` 相互独立（老安装只带 v1 标记，仍会执行本次升级）。
DEFAULT_FLOW_5STEP_MIGRATION = "default_flow_local_5step_v2"

#: task-64：默认预设声明的本地收尾步骤（前端工具栏的「识别字体」「导出」；不属于 /automation/runs 可执行 steps）。
DEFAULT_FLOW_TAIL_STEPS: tuple[str, ...] = ("font", "export")

#: task-64：升级前的内置默认显示名/描述（历史两版；仅当 preset 仍是这些系统值时才视为「未改动」）。
_LOCAL_OCR_VISION_OLD_NAMES: tuple[str, ...] = (
    "本地框选 → 本地 OCR → 多模态翻译+检查/重排",
    "本地框选 → 本地 OCR → 多模态修正+翻译",
)
_LOCAL_OCR_VISION_OLD_DESCRIPTIONS: tuple[str, ...] = (
    "稳：本地框选与 OCR 出框/原文；多模态按图上下文翻译，同时可核对原文、"
    "修正框选（拆/并/补/删/框内外/横竖排）、重排框顺序。",
    "默认：本地框选 + 本地 OCR 出框/原文；多模态按图核对并修正原文、检查框选（拆/并/补/删/框内外/横竖排）、重排框顺序并翻译。可按需增减步骤或调整细节。",
)

#: task-43：内置 seed 显示名迁移（仅当用户没改过 name/description 才更新；id/时间戳/步骤/选项保持不动）。
_V3_BUILTIN_RENAMES: dict[str, dict[str, str]] = {
    DEFAULT_SEED_PRESET_ID: {
        "old_name": "本地框选 → 本地 OCR → 多模态翻译+检查/重排",
        "old_description": "稳：本地框选与 OCR 出框/原文；多模态按图上下文翻译，同时可核对原文、修正框选（拆/并/补/删/框内外/横竖排）、重排框顺序。",
    }
}


def _clean_migrations(raw: Any) -> set[str]:
    """`migrations` 字段宽松解析：接受字符串数组（或 {name: truthy} 对象）；非法值忽略。"""
    if isinstance(raw, list):
        return {str(item).strip() for item in raw if isinstance(item, str) and item.strip()}
    if isinstance(raw, dict):
        return {str(key) for key, value in raw.items() if value}
    return set()


def _new_preset_id() -> str:
    return f"{PRESET_ID_PREFIX}_{new_ulid()}"


def _norm_preset_steps(raw_steps: Any) -> list[dict[str, Any]]:
    """读取已落盘 v3 steps 的宽松校验（不允许跨步骤重复 tag；config_id 只保存不快照）。"""
    return normalize_steps(raw_steps, config_lookup=None)


def _upgrade_step_to_v3(step: dict[str, Any]) -> dict[str, Any]:
    """v2 step → v3 step 默认字段（checks 由 translate 步 tool 推断；非 translate 步 checks=None）。"""
    out = dict(step)
    tags = list(out.get("tags") or [])
    tool = str(out.get("tool") or "")
    out.setdefault("prompt_profile_id", None)
    out.setdefault("prompt_overrides", {"base": "", "task": ""})
    out.setdefault("checks", None)
    if "translate" in tags:
        if out.get("checks") is None:
            if len(tags) > 1:
                out["checks"] = {key: "embedded" for key in ("source", "boxes", "order")}
            elif tool == "vision_llm":
                # 旧 v2 多模态翻译预设：v3 默认全量 LLM 自动跳过 + 重排开（与 V3 默认一致）
                out["checks"] = {"source": "auto", "boxes": "auto", "order": "on"}
            elif tool == "text_llm":
                out["checks"] = {"source": "off", "boxes": "off", "order": "off"}
    else:
        out["checks"] = None
    if out.get("prompt_profile_id") is None and tool != "local":
        out["prompt_profile_id"] = "pp_default"
    return out


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------
class FlowPresetStore:
    """`flow_presets.json`（v3）线程安全存储：懒加载；v1/v2 → v3 自动迁移；坏文件回退 seed；原子写。"""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / FLOW_PRESETS_FILE
        self._lock = threading.RLock()
        self._loaded = False
        self._presets: list[dict[str, Any]] = []
        self._default_id: str | None = None
        #: task-43：已执行的一次性迁移标记（落盘 `flow_presets.json` 的 `migrations`）
        self._migrations: set[str] = set()
        self.recovered_from_corrupt: str | None = None
        self.recovered_backup_path: Path | None = None
        #: 最近一次迁移/seed 的说明（测试/报告用）
        self.last_migration: str | None = None

    # -- 加载 / 保存 --------------------------------------------------------
    def ensure_loaded(self, config_lookup: Any = None) -> bool:
        """加载；返回本次是否需要 API 层补 seed 预设的 config_id（seed / v1→v3 / v2→v3 / 坏文件回退）。

        task-43：v3 存量的**默认流程一次性迁移**只改默认 id / 内置 seed 显示名，不涉及 seed config_id 补链，
        因此不把返回值置 True（避免 API 层顺带调用 `link_seed_config_ids`）；迁移结果由
        `last_migration` 与落盘的 `migrations` 标记体现。
        """
        with self._lock:
            if self._loaded:
                return False
            changed = False
            if self.path.is_file():
                try:
                    document = json.loads(self.path.read_text(encoding="utf-8"))
                    if self._looks_v1(document):
                        self._migrations = set()
                        presets, default_id = self._migrate_v1(document, config_lookup)
                        raw_default = (
                            document.get("default_id") if isinstance(document, dict) else None
                        )
                        presets, default_id, _ = self._apply_default_flow_migration(
                            presets,
                            default_id,
                            raw_default,
                        )
                        self._migrations.add(DEFAULT_FLOW_MIGRATION)
                        presets, default_id, _ = self._apply_default_5step_migration(
                            presets, default_id, raw_default
                        )
                        self._migrations.add(DEFAULT_FLOW_5STEP_MIGRATION)
                        self._presets = presets
                        self._default_id = default_id
                        self.last_migration = "v1->v3"
                        self._save()
                        changed = True
                    else:
                        version = int(document.get("version") or 2) if isinstance(document, dict) else 2
                        raw_default = (
                            document.get("default_id") if isinstance(document, dict) else None
                        )
                        self._migrations = (
                            _clean_migrations(document.get("migrations"))
                            if isinstance(document, dict)
                            else set()
                        )
                        presets, default_id = self._parse_presets(document)
                        if version < FLOW_PRESETS_VERSION:
                            self._migrations = set()
                            presets, default_id = self._upgrade_to_v3(presets, default_id)
                            presets, default_id, _ = self._apply_default_flow_migration(
                                presets, default_id, raw_default
                            )
                            self._migrations.add(DEFAULT_FLOW_MIGRATION)
                            presets, default_id, _ = self._apply_default_5step_migration(
                                presets, default_id, raw_default
                            )
                            self._migrations.add(DEFAULT_FLOW_5STEP_MIGRATION)
                            self._presets = presets
                            self._default_id = default_id
                            self.last_migration = "v2->v3"
                            changed = True
                            self._save()
                        else:
                            need_old = DEFAULT_FLOW_MIGRATION not in self._migrations
                            need_new = DEFAULT_FLOW_5STEP_MIGRATION not in self._migrations
                            if need_old or need_new:
                                note: str | None = None
                                if need_old:
                                    # task-43：旧内置默认 → fp_local_ocr_vision；内置显示名更新
                                    before_default = default_id
                                    presets, default_id, preset_changed = (
                                        self._apply_default_flow_migration(
                                            presets, default_id, raw_default
                                        )
                                    )
                                    self._migrations.add(DEFAULT_FLOW_MIGRATION)
                                    if default_id != before_default:
                                        note = "default->local_ocr_vision"
                                    elif preset_changed:
                                        note = "seed->local_ocr_vision"
                                if need_new:
                                    # task-64：未改动的旧 3 步默认 → 5 步一键汉化（默认不纠正框）
                                    before_default = default_id
                                    presets, default_id, preset_changed = (
                                        self._apply_default_5step_migration(
                                            presets, default_id, raw_default
                                        )
                                    )
                                    self._migrations.add(DEFAULT_FLOW_5STEP_MIGRATION)
                                    if default_id != before_default:
                                        note = "default->local_5step"
                                    elif preset_changed:
                                        note = (
                                            "default->local_5step"
                                            if default_id == DEFAULT_SEED_PRESET_ID
                                            else "seed->local_5step"
                                        )
                                self._presets = presets
                                self._default_id = default_id
                                self.last_migration = note
                                self._save()
                            else:
                                self._presets = presets
                                self._default_id = default_id
                except Exception as exc:  # noqa: BLE001 - 坏文件回退 seed，不崩
                    self._recover_corrupt(f"{type(exc).__name__}: {exc}")
                    changed = True
            else:
                self._seed_fresh()
                self._save()
                changed = True
            self._loaded = True
            return changed

    @staticmethod
    def _looks_v1(document: Any) -> bool:
        if not isinstance(document, dict):
            return False
        if int(document.get("version") or 1) <= 1:
            return True
        presets = document.get("presets")
        if isinstance(presets, list):
            for item in presets:
                if isinstance(item, dict) and "stages" in item and "steps" not in item:
                    return True
        return False

    def _parse_presets(self, document: Any) -> tuple[list[dict[str, Any]], str | None]:
        """v2/v3 落盘文件的宽松解析（v2 缺的 v3 字段由 `_upgrade_to_v3` 补）。"""
        if not isinstance(document, dict):
            raise ValueError("顶层不是 JSON 对象")
        raw_presets = document.get("presets")
        if not isinstance(raw_presets, list):
            raise ValueError("presets 字段不是数组")
        if len(raw_presets) > MAX_PRESETS:
            raise ValueError(f"预设数量过多（>{MAX_PRESETS}）")
        now = now_ms()
        presets: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, item in enumerate(raw_presets):
            if not isinstance(item, dict):
                raise ValueError(f"presets[{index}] 不是对象")
            pid = str(item.get("id") or "").strip()
            if not pid or not pid.startswith(PRESET_ID_PREFIX + "_") or pid in seen:
                raise ValueError(f"presets[{index}].id 非法/重复: {pid!r}")
            seen.add(pid)
            name = _clean_name(item.get("name"), required=True)
            description = _clean_description(item.get("description"))
            steps = _norm_preset_steps(item.get("steps"))
            options = normalize_options(item.get("options"))
            created_at = item.get("created_at")
            updated_at = item.get("updated_at")
            if not isinstance(created_at, int) or isinstance(created_at, bool):
                created_at = now
            if not isinstance(updated_at, int) or isinstance(updated_at, bool):
                updated_at = created_at
            presets.append(
                {
                    "id": pid,
                    "name": name,
                    "description": description,
                    "steps": steps,
                    "options": options,
                    "tags": _clean_tags_field(item.get("tags")),
                    "ui": _clean_ui(item.get("ui")),
                    "created_at": created_at,
                    "updated_at": updated_at,
                }
            )
        default_id = document.get("default_id")
        if not isinstance(default_id, str) or default_id not in seen:
            default_id = presets[0]["id"] if presets else None
        return presets, default_id

    def _apply_default_flow_migration(
        self,
        presets: list[dict[str, Any]],
        default_id: str | None,
        raw_default: Any,
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        """task-43：默认流程迁移（**只在没有 `DEFAULT_FLOW_MIGRATION` 标记时调用一次**）。

        * 内置 `fp_local_ocr_vision` 的旧显示名/描述 → 新显示（仅当用户没改过 name/description；
          保留 id / 时间戳 / steps / options / tags / ui）；
        * 当前默认仍是旧内置默认 `fp_01MAG...`，或落盘默认缺失/无效 → 改为 `fp_local_ocr_vision`
          （仅当该预设仍存在）；
        * 用户显式设置的其他默认（自定义预设 / 新建预设）保持不变。

        返回 `(presets, default_id, changed)`；`changed` 表示内容有改动（默认或显示）。
        """
        changed = False
        templates_by_id = {str(t["id"]): t for t in _seed_templates()}
        for preset in presets:
            meta = _V3_BUILTIN_RENAMES.get(str(preset.get("id")))
            if meta is None or str(preset.get("name") or "") != meta["old_name"]:
                continue
            tpl = templates_by_id.get(str(preset.get("id")))
            if tpl is None:
                continue
            preset["name"] = tpl["name"]
            if str(preset.get("description") or "") in ("", meta["old_description"]):
                preset["description"] = tpl["description"]
            changed = True
        ids = {str(p.get("id")) for p in presets}
        raw = raw_default.strip() if isinstance(raw_default, str) else ""
        legacy_or_invalid = raw == "" or raw == LEGACY_SEED_PRESET_ID or raw not in ids
        if (
            legacy_or_invalid
            and DEFAULT_SEED_PRESET_ID in ids
            and default_id != DEFAULT_SEED_PRESET_ID
        ):
            return presets, DEFAULT_SEED_PRESET_ID, True
        return presets, default_id, changed

    @staticmethod
    def _is_untouched_local_ocr_vision(
        preset: dict[str, Any], template: dict[str, Any]
    ) -> bool:
        """task-64：`fp_local_ocr_vision` 是否仍是「未改动的旧内置 3 步默认」。

        仅当名称/描述仍为系统值、步骤仍是旧 3 步（mark local → ocr local → translate vision_llm，
        checks 全 on）、options/tags/ui 都是旧默认时才返回 True。任何用户改动（改名/改步骤/改检查/
        改选项/改提示词/加 glossary/自定义 ui）→ False，迁移不得覆盖。
        """
        name = str(preset.get("name") or "")
        if name not in (*_LOCAL_OCR_VISION_OLD_NAMES, str(template["name"])):
            return False
        description = str(preset.get("description") or "")
        if description not in (*_LOCAL_OCR_VISION_OLD_DESCRIPTIONS, str(template["description"]), ""):
            return False
        steps = preset.get("steps")
        expected = ((("mark",), "local"), (("ocr",), "local"), (("translate",), "vision_llm"))
        if not isinstance(steps, list) or len(steps) != len(expected):
            return False
        for step, (want_tags, want_tool) in zip(steps, expected):
            if not isinstance(step, dict):
                return False
            try:
                tags = canonical_tags(step.get("tags") or [])
            except ValueError:
                return False
            if tags != list(want_tags) or str(step.get("tool") or "") != want_tool:
                return False
            if step.get("model") is not None or step.get("target_language") is not None:
                return False
            if str(step.get("prompt") or "").strip():
                return False
            overrides = step.get("prompt_overrides")
            if isinstance(overrides, dict) and (
                str(overrides.get("base") or "") or str(overrides.get("task") or "")
            ):
                return False
            profile = step.get("prompt_profile_id")
            if want_tool == "local":
                if profile not in (None, ""):
                    return False
            elif profile != "pp_default":
                return False
        if steps[2].get("checks") != {"source": "on", "boxes": "on", "order": "on"}:
            return False
        if normalize_options(preset.get("options")) != {
            "overwrite": "fill",
            "concurrency": 1,
            "auto_skip_redundant": True,
        }:
            return False
        if _clean_tags_field(preset.get("tags")) != ["recommended"]:
            return False
        ui = preset.get("ui") if isinstance(preset.get("ui"), dict) else {}
        if set(ui) - {"default_hint"}:
            return False
        return ui.get("default_hint") in (None, True)

    def _apply_default_5step_migration(
        self,
        presets: list[dict[str, Any]],
        default_id: str | None,
        raw_default: Any,
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        """task-64：旧内置默认 → 5 步一键汉化（**只在没有 `DEFAULT_FLOW_5STEP_MIGRATION` 时调用一次**）。

        * 仅当 `fp_local_ocr_vision` 仍未被用户改动时原地升级：名称/描述/steps（translate checks →
          source on / boxes off / order off）/ options/tags/ui（`local_tail_steps=[font, export]`）；
          保留 id、created_at/updated_at 与各步 config_id 链接（按 tags+tool 对齐）。
        * 用户改过的内置预设 / 自定义预设 / 旧预设内容不碰。
        * 默认缺失/无效 → 切到 `fp_local_ocr_vision`（存在时）；自定义默认 / 用户事后把旧预设设回默认 → 保留。
        """
        template = next(t for t in _seed_templates() if t["id"] == DEFAULT_SEED_PRESET_ID)
        target = next(
            (p for p in presets if str(p.get("id")) == DEFAULT_SEED_PRESET_ID), None
        )
        changed = False
        if target is not None and self._is_untouched_local_ocr_vision(target, template):
            old_steps = [s for s in (target.get("steps") or []) if isinstance(s, dict)]
            old_config_ids: dict[tuple[tuple[str, ...], str], Any] = {}
            for old_step in old_steps:
                key = (tuple(old_step.get("tags") or ()), str(old_step.get("tool") or ""))
                old_config_ids.setdefault(key, old_step.get("config_id"))
            new_steps = _norm_preset_steps(template["steps"])
            for step in new_steps:
                key = (tuple(step["tags"]), step["tool"])
                config_id = old_config_ids.get(key)
                if config_id:
                    step["config_id"] = config_id
            target["name"] = template["name"]
            target["description"] = template["description"]
            target["steps"] = new_steps
            target["options"] = normalize_options(template.get("options"))
            target["tags"] = _clean_tags_field(template.get("tags"))
            target["ui"] = _clean_ui(template.get("ui"))
            changed = True
        ids = {str(p.get("id")) for p in presets}
        raw = raw_default.strip() if isinstance(raw_default, str) else ""
        invalid = raw == "" or raw not in ids
        if (
            invalid
            and DEFAULT_SEED_PRESET_ID in ids
            and default_id != DEFAULT_SEED_PRESET_ID
        ):
            return presets, DEFAULT_SEED_PRESET_ID, True
        return presets, default_id, changed

    def _seed_fresh(self) -> None:
        ts = now_ms()
        self._presets = []
        self._migrations = {DEFAULT_FLOW_MIGRATION, DEFAULT_FLOW_5STEP_MIGRATION}
        for template in _seed_templates():
            steps = _norm_preset_steps(template["steps"])
            self._presets.append(
                {
                    "id": template["id"],
                    "name": template["name"],
                    "description": template["description"],
                    "steps": steps,
                    "options": normalize_options(template.get("options")),
                    "tags": _clean_tags_field(template.get("tags")),
                    "ui": _clean_ui(template.get("ui")),
                    "created_at": ts,
                    "updated_at": ts,
                }
            )
        ids = {p["id"] for p in self._presets}
        if DEFAULT_SEED_PRESET_ID in ids:
            self._default_id = DEFAULT_SEED_PRESET_ID
        else:
            self._default_id = self._presets[0]["id"] if self._presets else None

    def _upgrade_to_v3(
        self, presets: list[dict[str, Any]], default_id: str | None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """v2 预设置信升级：旧 seed 改名（保留 id/时间戳）、补 checks/profile 默认、追加缺失的 v3 seed。"""
        now = now_ms()
        templates = {str(t["name"]): t for t in _seed_templates()}
        for preset in presets:
            old_name = str(preset.get("name") or "")
            name = _V2_SEED_RENAMES.get(old_name, old_name)
            preset["name"] = name
            preset["steps"] = [_upgrade_step_to_v3(step) for step in (preset.get("steps") or [])]
            preset["options"] = normalize_options(preset.get("options"))
            preset["tags"] = _clean_tags_field(preset.get("tags"))
            preset["ui"] = _clean_ui(preset.get("ui"))
            tpl = templates.get(name)
            if tpl is not None:
                preset["description"] = preset.get("description") or tpl.get("description") or ""
                if not preset["tags"]:
                    preset["tags"] = _clean_tags_field(tpl.get("tags"))
                if not preset["ui"]:
                    preset["ui"] = _clean_ui(tpl.get("ui"))
        existing_names = {str(p.get("name")) for p in presets}
        used_ids = {str(p.get("id")) for p in presets}
        for tpl in _seed_templates():
            if tpl["name"] in existing_names:
                continue
            pid = tpl["id"] if tpl["id"] not in used_ids else _new_preset_id()
            used_ids.add(pid)
            presets.append(
                {
                    "id": pid,
                    "name": tpl["name"],
                    "description": tpl["description"],
                    "steps": _norm_preset_steps(tpl["steps"]),
                    "options": normalize_options(tpl.get("options")),
                    "tags": _clean_tags_field(tpl.get("tags")),
                    "ui": _clean_ui(tpl.get("ui")),
                    "created_at": now,
                    "updated_at": now,
                }
            )
        if not isinstance(default_id, str) or default_id not in used_ids:
            if DEFAULT_SEED_PRESET_ID in used_ids:
                default_id = DEFAULT_SEED_PRESET_ID
            else:
                default_id = presets[0]["id"] if presets else None
        return presets, default_id

    def _migrate_v1(self, document: Any, config_lookup: Any) -> tuple[list[dict[str, Any]], str | None]:
        """v1 `stages` → v3 `steps`（保留 id/时间戳/自定义；seed 链式改名；补新 seed；暂存旧 default id）。

        默认的最终裁决由调用方 `_apply_default_flow_migration` 完成（task-43：旧内置默认 → 新默认，
        用户自定义默认保留）；之后写入一次性迁移标记。
        """
        if not isinstance(document, dict):
            raise ValueError("顶层不是 JSON 对象")
        raw_presets = document.get("presets")
        if not isinstance(raw_presets, list):
            raise ValueError("presets 字段不是数组")
        now = now_ms()
        presets: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, item in enumerate(raw_presets):
            if not isinstance(item, dict):
                raise ValueError(f"presets[{index}] 不是对象")
            pid = str(item.get("id") or "").strip()
            if not pid or not pid.startswith(PRESET_ID_PREFIX + "_") or pid in seen:
                raise ValueError(f"presets[{index}].id 非法/重复: {pid!r}")
            seen.add(pid)
            old_name = _clean_name(item.get("name"), required=True)
            name = _V1_SEED_RENAMES.get(old_name, old_name)
            description = _clean_description(item.get("description"))
            raw_steps = item.get("steps")
            if isinstance(raw_steps, list) and raw_steps:
                steps = normalize_steps(raw_steps, config_lookup)
            else:
                steps = convert_stages_to_steps(item.get("stages") or {}, config_lookup)
            created_at = item.get("created_at")
            updated_at = item.get("updated_at")
            if not isinstance(created_at, int) or isinstance(created_at, bool):
                created_at = now
            if not isinstance(updated_at, int) or isinstance(updated_at, bool):
                updated_at = created_at
            presets.append(
                {
                    "id": pid,
                    "name": name,
                    "description": description,
                    "steps": steps,
                    "options": normalize_options(item.get("options")),
                    "created_at": created_at,
                    "updated_at": updated_at,
                }
            )
        # default：保留旧 default id（存在则沿用），否则走 v3 默认
        old_default = document.get("default_id")
        ids = seen | {p["id"] for p in presets}
        default_id = old_default if isinstance(old_default, str) and old_default in ids else None
        return self._upgrade_to_v3(presets, default_id)

    def _recover_corrupt(self, reason: str) -> None:
        self.recovered_from_corrupt = str(reason)[:300]
        try:
            backup = self.path.with_name(self.path.name + ".corrupt")
            backup.write_bytes(self.path.read_bytes())
            self.recovered_backup_path = backup
        except OSError:  # pragma: no cover
            self.recovered_backup_path = None
        self._seed_fresh()
        try:
            self._save()
        except OSError:  # pragma: no cover
            pass

    def _save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": FLOW_PRESETS_VERSION,
            "default_id": self._default_id,
            "presets": self._presets,
            "migrations": sorted(self._migrations),
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    # -- 视图 ---------------------------------------------------------------
    def _public(self, preset: dict[str, Any]) -> dict[str, Any]:
        out = json.loads(json.dumps(preset, ensure_ascii=False))
        out["is_default"] = preset["id"] == self._default_id
        out["version"] = FLOW_PRESETS_VERSION
        return out

    def default_prompts(self) -> dict[str, str]:
        return {key: DEFAULT_PROMPTS[key] for key in PROMPT_KINDS}

    def default_id(self) -> str | None:
        with self._lock:
            self.ensure_loaded()
            return self._default_id

    def list_presets(self) -> list[dict[str, Any]]:
        with self._lock:
            self.ensure_loaded()
            return [self._public(p) for p in self._presets]

    def _require(self, preset_id: str) -> int:
        for index, preset in enumerate(self._presets):
            if preset["id"] == preset_id:
                return index
        raise PresetNotFoundError(f"流程预设不存在: {preset_id}")

    def get_preset(self, preset_id: str) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            return self._public(self._presets[self._require(preset_id)])

    def link_seed_config_ids(self, configs: list[dict[str, Any]]) -> bool:
        """一次性迁移：给内置 seed 预设的 steps 补 `config_id`（按 `(tags, tool)` 匹配 seed 配置）。

        * 只在 fresh seed / v1→v2 迁移 / 坏文件回退后由 API 层调用；
        * 已有且有效 config_id 不动；用户改过 tool 的 step 不链；**不改 created_at/updated_at**；幂等。
        """
        with self._lock:
            self.ensure_loaded()
            valid_ids = {str(c.get("id")) for c in configs if isinstance(c, dict) and c.get("id")}
            cfg_by_id = {str(c["id"]): c for c in configs if isinstance(c, dict) and c.get("id")}
            by_key: dict[tuple[tuple[str, ...], str], str] = {}
            for cfg in configs:
                if not isinstance(cfg, dict) or not cfg.get("id"):
                    continue
                try:
                    tags = tuple(canonical_tags(cfg.get("tags")))
                except ValueError:
                    continue
                by_key.setdefault((tags, str(cfg.get("tool") or "")), str(cfg["id"]))
            templates = {str(t["name"]): t for t in _seed_templates()}
            changed = False
            for preset in self._presets:
                tpl = templates.get(str(preset.get("name")))
                if tpl is None:
                    continue
                for index, step in enumerate(preset.get("steps") or []):
                    existing = step.get("config_id")
                    if existing and existing in valid_ids:
                        continue
                    tpl_step = tpl["steps"][index] if index < len(tpl.get("steps") or []) else None
                    if tpl_step is not None and tuple(step.get("tags") or ()) != tuple(tpl_step["tags"]):
                        continue  # 用户改过该 step 的 tags → 不自动链
                    cid = by_key.get((tuple(step.get("tags") or ()), str(step.get("tool") or "")))
                    if not cid:
                        continue
                    cfg = cfg_by_id[cid]
                    step["config_id"] = cid
                    step["tool"] = str(cfg.get("tool") or step.get("tool"))
                    step["model"] = json.loads(json.dumps(cfg.get("model"), ensure_ascii=False))
                    step["prompt"] = "" if cfg.get("prompt") is None else str(cfg.get("prompt"))
                    step["target_language"] = (
                        cfg.get("target_language") if "translate" in step["tags"] else None
                    )
                    changed = True
            if changed:
                self._save()
            return changed

    # -- CRUD ---------------------------------------------------------------
    def _input_steps(self, data: dict[str, Any], config_lookup: Any) -> list[dict[str, Any]]:
        """从 POST/PUT body 取 steps（steps 优先；无 steps 时用旧 stages 转换）。"""
        steps_raw = data.get("steps")
        if steps_raw is not None:
            return normalize_steps(steps_raw, config_lookup)
        stages_raw = data.get("stages")
        if stages_raw is not None:
            steps = convert_stages_to_steps(stages_raw, config_lookup)
            # 再走一遍 normalize 做 tag 去重/字段校验（config_id 已解析的保留快照）
            return normalize_steps(steps, config_lookup=None)
        return []

    def create_preset(self, data: dict[str, Any], config_lookup: Any = None) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded(config_lookup)
            if len(self._presets) >= MAX_PRESETS:
                raise PresetValidationError(f"预设数量已达上限（{MAX_PRESETS}）")
            name = _clean_name(data.get("name"), required=True)
            description = _clean_description(data.get("description"))
            steps = self._input_steps(data, config_lookup)
            options = normalize_options(data.get("options"))
            tags = _clean_tags_field(data.get("tags"))
            ui = _clean_ui(data.get("ui"))
            ts = now_ms()
            preset = {
                "id": _new_preset_id(),
                "name": name,
                "description": description,
                "steps": steps,
                "options": options,
                "tags": tags,
                "ui": ui,
                "created_at": ts,
                "updated_at": ts,
            }
            self._presets.append(preset)
            if self._default_id is None:
                self._default_id = preset["id"]
            self._save()
            return self._public(preset)

    def update_preset(
        self, preset_id: str, changes: dict[str, Any], config_lookup: Any = None
    ) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded(config_lookup)
            index = self._require(preset_id)
            current = self._presets[index]
            candidate = json.loads(json.dumps(current, ensure_ascii=False))
            if "name" in changes:
                candidate["name"] = _clean_name(changes["name"], required=True)
            if "description" in changes:
                candidate["description"] = _clean_description(changes["description"])
            if "options" in changes:
                candidate["options"] = normalize_options(changes["options"])
            if "tags" in changes and changes["tags"] is not None:
                candidate["tags"] = _clean_tags_field(changes["tags"])
            if "ui" in changes and changes["ui"] is not None:
                candidate["ui"] = _clean_ui(changes["ui"])
            if changes.get("steps") is not None:
                candidate["steps"] = normalize_steps(changes["steps"], config_lookup)
            elif changes.get("stages") is not None:
                candidate["steps"] = self._input_steps({"stages": changes["stages"]}, config_lookup)
            candidate["id"] = current["id"]
            candidate["created_at"] = current["created_at"]
            candidate["updated_at"] = now_ms()
            self._presets[index] = candidate
            self._save()
            return self._public(candidate)

    def delete_preset(self, preset_id: str) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            index = self._require(preset_id)
            self._presets.pop(index)
            if self._default_id == preset_id:
                self._default_id = self._presets[0]["id"] if self._presets else None
            self._save()
            return {"deleted": True, "default_id": self._default_id}

    def set_default(self, preset_id: str) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            self._require(preset_id)
            self._default_id = preset_id
            self._save()
            return {"default_id": preset_id}


def now_ms() -> int:
    import time

    return int(time.time() * 1000)
