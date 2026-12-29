"""task-55（P0 LLM 翻译修复）单测：MiMo 思考关闭、JSON 输出约束、reasoning-only JSON 恢复、上游错误摘要。

全部纯 mock / 零网络：
* payload：`build_profile_openai_payload`（mimo）与 `supports_json_mode` 白名单；
* 自动化 `_RunContext._llm_json`：正文优先、reasoning 恢复 + warning、完全无效仍报错；
* 解析辅助：围栏 / think 标签 / 前后说明 / 多个对象时取首个完整 JSON 对象。
"""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from moeflow_client.api.automation import (
    _RunContext,
    _StageError,
    _extract_json_from_reasoning,
    _extract_json_object,
)
from moeflow_client.llm.providers import get_provider, supports_json_mode
from moeflow_client.llm.service import (
    ChatMessage,
    LlmChatRequest,
    build_profile_openai_payload,
    build_profile_payload,
)


# ---------------------------------------------------------------------------
# 1. MiMo 请求字段（不真调 API）
# ---------------------------------------------------------------------------
def _mimo_payload(*, reasoning: str = "off", **req_kwargs):
    request = LlmChatRequest(
        messages=[
            ChatMessage(role="system", content="只输出 JSON"),
            ChatMessage(role="user", content="翻译"),
        ],
        **req_kwargs,
    )
    return build_profile_openai_payload(
        spec=get_provider("mimo"),
        model="mimo-v2.6-flash",
        request=request,
        params={"temperature": 0.5, "max_tokens": 4096},
        reasoning=reasoning,
    )


def test_mimo_off_sends_thinking_disabled():
    payload, endpoint = _mimo_payload(format="json")
    assert endpoint == "/chat/completions"
    assert payload["model"] == "mimo-v2.6-flash"
    assert payload["stream"] is False
    assert payload["thinking"] == {"type": "disabled"}
    # 实测无效的字段不应发送
    assert "enable_thinking" not in payload
    assert "reasoning_effort" not in payload


def test_mimo_on_sends_thinking_enabled():
    payload, _ = _mimo_payload(reasoning="on", format="json")
    assert payload["thinking"] == {"type": "enabled"}
    assert payload["response_format"] == {"type": "json_object"}


def test_mimo_json_mode_only_when_format_json():
    payload, _ = _mimo_payload()  # format 未传
    assert "response_format" not in payload
    assert payload["thinking"] == {"type": "disabled"}
    payload_json, _ = _mimo_payload(format="json")
    assert payload_json["response_format"] == {"type": "json_object"}


def test_supports_json_mode_allowlist_is_conservative():
    for pid in ("ollama", "mimo", "openai", "deepseek", "moonshot"):
        assert supports_json_mode(pid) is True, pid
        # 大小写/空白容忍
        assert supports_json_mode(f" {pid.upper()} ") is True
    # 模型级差异 / 原生无此字段 / 自定义未知网关 → 不自动附加 response_format
    for pid in ("anthropic", "zhipu", "qwen", "google", "openai-compatible", "siliconflow", "custom", ""):
        assert supports_json_mode(pid) is False, pid
    assert supports_json_mode(None) is False


def test_profile_payload_factory_for_mimo():
    payload, endpoint = build_profile_payload(
        get_provider("mimo"),
        model="mimo-v2.6-flash",
        request=LlmChatRequest(messages=[ChatMessage(role="user", content="hi")], format="json"),
        params={"max_tokens": 512},
        reasoning="off",
    )
    assert endpoint == "/chat/completions"
    assert payload["thinking"] == {"type": "disabled"}
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["max_tokens"] == 512


def test_profile_stream_true_is_not_sent_as_streaming_request():
    """profile.params.stream=true 目前只保存、不生效：请求仍是非流式完整 JSON（不破坏请求）。"""
    payload, endpoint = build_profile_openai_payload(
        spec=get_provider("mimo"),
        model="mimo-v2.6-flash",
        request=LlmChatRequest(prompt="x", format="json"),
        params={"max_tokens": 64096, "stream": True},
        reasoning="on",
    )
    assert endpoint == "/chat/completions"
    assert payload["stream"] is False, "P0 未实现 SSE：不能谎称流式，也不能把 stream:true 发出去拿到 SSE 文本"
    assert payload["max_tokens"] == 64096
    assert payload["thinking"] == {"type": "enabled"}
    assert payload["response_format"] == {"type": "json_object"}


# ---------------------------------------------------------------------------
# 2. JSON 提取辅助
# ---------------------------------------------------------------------------
def test_extract_json_object_handles_fences_prose_and_think_tags():
    fenced = '```json\n{"translations":[{"i":0,"text":"你好"}]}\n```'
    assert _extract_json_object(fenced) == {"translations": [{"i": 0, "text": "你好"}]}
    prose = '说明在前 {不是 JSON} 然后真正的结果：{"boxes": [{"bbox": [0, 0, 1, 1]}]} 结束'
    assert _extract_json_object(prose) == {"boxes": [{"bbox": [0, 0, 1, 1]}]}
    with_think = '<think>先想一想 {"草稿": true} 再输出</think>\n{"translations": []}'
    assert _extract_json_object(with_think) == {"translations": []}
    # 多个完整对象：取第一个
    multi = '示例 {"a": 1} 然后 {"b": 2}'
    assert _extract_json_object(multi) == {"a": 1}
    # 嵌套花括号 / 字符串里的花括号
    nested = 'noise {"text": "a } b { c", "inner": {"x": 1}} tail'
    assert _extract_json_object(nested) == {"text": "a } b { c", "inner": {"x": 1}}


def test_extract_json_object_still_rejects_invalid():
    for bad in ("", "   ", "完全不是 JSON", "{broken", "[1, 2, 3]"):
        with pytest.raises(ValueError):
            _extract_json_object(bad)


def test_extract_json_from_reasoning_keeps_think_tags_and_takes_first_complete():
    raw = '<think>I should output {"step": 1} then final</think>\n```json\n{"translations":[{"i":0,"text":"x"}]}\n```'
    assert _extract_json_from_reasoning(raw) == {"step": 1}
    assert _extract_json_from_reasoning('{"ok": true}') == {"ok": True}
    with pytest.raises(ValueError):
        _extract_json_from_reasoning("只有思考文字，没有任何 JSON")
    with pytest.raises(ValueError):
        _extract_json_from_reasoning('{"broken": ')


# ---------------------------------------------------------------------------
# 3. `_RunContext._llm_json`：正文优先 / reasoning 恢复 / 无效仍报错
# ---------------------------------------------------------------------------
class _FakeLlm:
    def __init__(self, result: dict, *, profile_params: dict | None = None):
        self.result = result
        self.requests: list[LlmChatRequest] = []
        if profile_params is not None:
            self.profiles = SimpleNamespace(
                get=lambda profile_id: SimpleNamespace(params=dict(profile_params))
            )

    async def chat(self, request: LlmChatRequest) -> dict:
        self.requests.append(request)
        return dict(self.result)


def _ctx(result: dict, *, profile_params: dict | None = None) -> _RunContext:
    ctx = _RunContext.__new__(_RunContext)
    ctx.state = SimpleNamespace(
        id="ar_test",
        cancelled=False,
        status="running",
        lock=threading.RLock(),
        warnings=[],
    )
    ctx.llm = _FakeLlm(result, profile_params=profile_params)
    return ctx


_MODEL = {"provider": "mimo", "profile_id": "lp_test", "model": "mimo-v2.6-flash", "reasoning": "off"}


def _call(ctx: _RunContext, *, model: dict | None = None, num_predict: int = 2048) -> dict:
    return ctx._llm_json(
        model=model or _MODEL,
        kind="translate",
        fid="f_page1",
        system="system prompt",
        user="user prompt",
        num_predict=num_predict,
    )


def test_llm_json_requests_json_mode_for_mimo_and_parses_content():
    result = {"content": '{"translations":[{"i":0,"text":"你好"}]}', "thinking": ""}
    ctx = _ctx(result)
    parsed = _call(ctx)
    assert parsed == {"translations": [{"i": 0, "text": "你好"}]}
    assert ctx.state.warnings == []
    request = ctx.llm.requests[0]
    assert request.format == "json"  # MiMo → response_format:{type:json_object}
    assert request.reasoning == "off"
    # Round18：profile 未显式设置 max_tokens → 首试不发送输出预算（模型自带默认）
    assert request.num_predict is None
    assert request.usage_kind == "translate"
    assert request.run_id == "ar_test"
    assert request.page_id == "f_page1"


def test_llm_json_does_not_force_format_for_unsupported_provider():
    ctx = _ctx({"content": '{"ok":true}', "thinking": ""})
    _call(ctx, model={**_MODEL, "provider": "zhipu"})
    assert ctx.llm.requests[0].format is None
    ctx2 = _ctx({"content": '{"ok":true}', "thinking": ""})
    _call(ctx2, model={**_MODEL, "provider": "anthropic"})
    assert ctx2.llm.requests[0].format is None


def test_llm_json_recovers_reasoning_only_with_warning():
    result = {
        "content": "",
        "thinking": 'Let me translate. Final JSON:\n```json\n{"translations":[{"i":0,"text":"你好"}]}\n```',
        "note": "返回的正文为空、内容全在 reasoning/thinking 里（思考强度可能过高，或该模型未关闭思考）",
        "finish_reason": "stop",
    }
    ctx = _ctx(result)
    parsed = _call(ctx)
    assert parsed == {"translations": [{"i": 0, "text": "你好"}]}
    assert len(ctx.state.warnings) == 1
    warning = ctx.state.warnings[0]
    assert warning["code"] == "LLM_JSON_RECOVERED_FROM_REASONING"
    assert warning["recovered_from"] == "reasoning"
    assert warning["file_id"] == "f_page1" and warning["stage"] == "translate"
    assert "Let me translate" in warning["reasoning_preview"]
    assert "正文为空" in warning["message"]


def test_llm_json_prefers_content_json_over_reasoning():
    result = {
        "content": '```json\n{"translations":[{"i":0,"text":"来自正文"}]}\n```',
        "thinking": '```json\n{"translations":[{"i":0,"text":"来自 reasoning"}]}\n```',
    }
    ctx = _ctx(result)
    parsed = _call(ctx)
    assert parsed["translations"][0]["text"] == "来自正文"
    assert ctx.state.warnings == []


def test_llm_json_content_non_json_but_reasoning_has_json_recovers():
    result = {
        "content": "抱歉，我先说明一下思路：不能直接给答案。",
        "thinking": 'I will output: {"translations":[{"i":0,"text":"恢复的译文"}]} done.',
    }
    ctx = _ctx(result)
    parsed = _call(ctx)
    assert parsed == {"translations": [{"i": 0, "text": "恢复的译文"}]}
    assert len(ctx.state.warnings) == 1
    assert "不是合法 JSON" in ctx.state.warnings[0]["message"]
    assert ctx.state.warnings[0]["content_preview"].startswith("抱歉")


def test_llm_json_fails_clearly_when_neither_content_nor_reasoning_has_json():
    ctx = _ctx({"content": "不是 JSON 的正文", "thinking": "也不是 JSON 的思考"})
    with pytest.raises(_StageError) as excinfo:
        _call(ctx)
    message = str(excinfo.value)
    assert "LLM 输出无法解析为 JSON" in message
    assert "reasoning/thinking 有" in message
    assert ctx.state.warnings == []

    ctx2 = _ctx({"content": "", "thinking": "只有思考文字"})
    with pytest.raises(_StageError) as excinfo2:
        _call(ctx2)
    assert "LLM 输出为空" in str(excinfo2.value)
    assert "reasoning/thinking 有" in str(excinfo2.value)
    assert ctx2.state.warnings == []


def test_llm_json_empty_output_mentions_length_truncation():
    ctx = _ctx({"content": "", "thinking": "想了很久但没写正文", "finish_reason": "length"})
    with pytest.raises(_StageError) as excinfo:
        _call(ctx)
    message = str(excinfo.value)
    assert "LLM 输出为空" in message
    assert "finish_reason=length" in message
    assert "max_tokens" in message


def test_llm_json_empty_output_without_thinking_is_plain():
    ctx = _ctx({"content": "", "thinking": ""})
    with pytest.raises(_StageError) as excinfo:
        _call(ctx)
    assert "LLM 输出为空" in str(excinfo.value)
    assert "返回内容为空" in str(excinfo.value)
    assert ctx.state.warnings == []


def test_llm_json_done_reason_length_also_hint_for_ollama():
    ctx = _ctx(
        {
            "content": "",
            "thinking": "只有思考",
            "done_reason": "length",
            "note": "返回的 response 为空、内容全在 thinking 里：think=false 可能未生效",
        }
    )
    with pytest.raises(_StageError) as excinfo:
        _call(ctx, model={**_MODEL, "provider": "ollama", "model": "gemma4:E4B-Q6"})
    message = str(excinfo.value)
    assert "LLM 输出为空" in message
    assert "finish_reason=length" in message
    assert ctx.llm.requests[0].format == "json"


# ---------------------------------------------------------------------------
# 3b. 输出预算：尊重 profile.params.max_tokens（task-55 第二轮）
# ---------------------------------------------------------------------------
def test_llm_json_respects_profile_max_tokens_when_reasoning_on():
    """用户当前配置 reasoning=on / max_tokens=64096 → 不再被 3072/2048 压回去。"""
    ctx = _ctx({"content": '{"translations":[]}', "thinking": ""}, profile_params={"max_tokens": 64096})
    parsed = _call(ctx, model={**_MODEL, "reasoning": "on"})
    assert parsed == {"translations": []}
    request = ctx.llm.requests[0]
    assert request.reasoning == "on"
    assert request.format == "json"  # MiMo on 路径同样带 response_format
    assert request.num_predict == 64096


def test_llm_json_reasoning_on_floor_8192_only_when_profile_explicit():
    # profile 只有 4096（默认值）但开了思考 → 抬到 8192，给思考留空间
    ctx = _ctx({"content": "{}", "thinking": ""}, profile_params={"max_tokens": 4096})
    _call(ctx, model={**_MODEL, "reasoning": "on"})
    assert ctx.llm.requests[0].num_predict == 8192
    # Round18：profile max_tokens=None（未设）且 reasoning on → 首试不发送（也不抬到 8192）
    ctx2 = _ctx({"content": "{}", "thinking": ""}, profile_params={"max_tokens": None})
    _call(ctx2, model={**_MODEL, "reasoning": "on"}, num_predict=3072)
    assert ctx2.llm.requests[0].num_predict is None
    # 连 profiles 都读不到（测试替身 / 配置异常）→ 同样首试不发送
    ctx_missing = _ctx({"content": "{}", "thinking": ""}, profile_params={})
    _call(ctx_missing, model={**_MODEL, "reasoning": "on"}, num_predict=3072)
    assert ctx_missing.llm.requests[0].num_predict is None
    # profile max_tokens 很大时（64096）不会被 8192 截低
    ctx3 = _ctx({"content": "{}", "thinking": ""}, profile_params={"max_tokens": 64096})
    _call(ctx3, model={**_MODEL, "reasoning": "on"}, num_predict=3072)
    assert ctx3.llm.requests[0].num_predict == 64096


def test_llm_json_reasoning_off_respects_explicit_profile_max_tokens_only():
    # off：profile 设 64096 → 用 64096
    ctx = _ctx({"content": "{}", "thinking": ""}, profile_params={"max_tokens": 64096})
    _call(ctx, model={**_MODEL, "reasoning": "off"}, num_predict=3072)
    assert ctx.llm.requests[0].num_predict == 64096
    # off：用户显式设得比步骤预算小（1024 < 3072）→ 按用户值（尊重 profile；截断会报 finish_reason=length）
    ctx2 = _ctx({"content": "{}", "thinking": ""}, profile_params={"max_tokens": 1024})
    _call(ctx2, model={**_MODEL, "reasoning": "off"}, num_predict=3072)
    assert ctx2.llm.requests[0].num_predict == 1024
    # Round18：profile 没设 max_tokens → 首试不发送预算（不再回退步骤预算 2048 / 3072）
    ctx3 = _ctx({"content": "{}", "thinking": ""})
    _call(ctx3, model={**_MODEL, "reasoning": "off"}, num_predict=2048)
    assert ctx3.llm.requests[0].num_predict is None
    ctx4 = _ctx({"content": "{}", "thinking": ""}, profile_params={"max_tokens": None})
    _call(ctx4, model={**_MODEL, "reasoning": "off"}, num_predict=3072)
    assert ctx4.llm.requests[0].num_predict is None


# ---------------------------------------------------------------------------
# 4. 不变式：asyncio.run 可用（与真实 _llm_json 调用方式一致）
# ---------------------------------------------------------------------------
def test_fake_llm_chat_is_awaitable():
    async def _check() -> dict:
        llm = _FakeLlm({"content": "{}"})
        return await llm.chat(LlmChatRequest(prompt="x"))

    assert asyncio.run(_check()) == {"content": "{}"}
    assert json.loads('{"ok": true}') == {"ok": True}
