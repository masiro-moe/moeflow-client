"""round31：翻译默认提示词的“适当换行”契约（前端兜底副本见 promptLineBreakContract.test.ts）。

用户确认：翻译默认提示词增加“输出时适当进行换行”的要求
（例如“译文输出时请根据语义与语气适当换行，长句可分行，避免整段过长不换行”）。
本测试锁定：统一任务块 / 旧 7 套 DEFAULT_PROMPTS / compose_prompt 输出都带该要求，
非翻译任务块不被污染，JSON 输出契约保持原样。
"""

from __future__ import annotations

import pytest

from moeflow_client.automation.llm_prompts import (
    OUTPUT_CONTRACTS,
    TASK_BLOCKS,
    compose_prompt,
)
from moeflow_client.automation.presets import DEFAULT_PROMPTS

TRANSLATE_TASK_KEYS = (
    "translate_text",
    "translate_vision",
    "mark_translate",
    "extract_translate",
    "mark_ocr_translate",
)
NON_TRANSLATE_TASK_KEYS = (
    "mark",
    "check_mark",
    "ocr",
    "task_check_source",
    "task_check_boxes",
    "task_reorder",
    "task_glossary",
    "task_glossary_extract",
)
REQUIREMENT = "译文输出时请根据语义与语气适当换行"
AVOID_LONG_PARAGRAPH = "避免整段过长不换行"


@pytest.mark.parametrize("key", TRANSLATE_TASK_KEYS)
def test_translate_task_blocks_require_appropriate_line_breaks(key: str):
    text = TASK_BLOCKS[key]
    assert REQUIREMENT in text, f"{key} 任务块缺少换行要求"
    assert AVOID_LONG_PARAGRAPH in text, f"{key} 任务块缺少“避免整段过长不换行”说明"


@pytest.mark.parametrize("key", NON_TRANSLATE_TASK_KEYS)
def test_non_translate_task_blocks_not_polluted(key: str):
    assert REQUIREMENT not in TASK_BLOCKS[key]


@pytest.mark.parametrize("key", TRANSLATE_TASK_KEYS)
def test_legacy_default_prompts_require_appropriate_line_breaks(key: str):
    text = DEFAULT_PROMPTS[key]
    assert REQUIREMENT in text, f"DEFAULT_PROMPTS[{key}] 缺少换行要求"
    assert AVOID_LONG_PARAGRAPH in text


@pytest.mark.parametrize("key", TRANSLATE_TASK_KEYS)
def test_compose_prompt_keeps_line_break_requirement_and_json_contract(key: str):
    result = compose_prompt(kind=key)
    system = result["system_prompt"]
    assert REQUIREMENT in system
    assert AVOID_LONG_PARAGRAPH in system
    # JSON 输出契约保持原样：仍要求只输出 JSON 对象，且契约文本未被改动/丢弃
    contract_key = result["contract_key"]
    assert contract_key in OUTPUT_CONTRACTS
    assert OUTPUT_CONTRACTS[contract_key] in system
    assert "只输出一个 JSON 对象" in system
