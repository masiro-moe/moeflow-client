"""task-59：逐页视觉翻译 agent 单测（零外部网络）。

覆盖：
* `_llm_json` 思考耗尽自动回退：on 截断/空/非 JSON → off 重试成功 + warning + sticky；截断不恢复 reasoning；
* on 首试超时（LLM_TIMEOUT）/流错误 → off 回退；off 截断 → 预算升级；
* 流式 `chat_stream` 集成：`on_delta` 进度写入 `state.llm_stream`、`first_content_timeout_s=45`、
  `should_cancel` 传入、`LlmStreamAborted` → `_StageCancelled`；
* 多图上下文：项目页序、当前页 + 前后各 2 页（最多 5 图）、当前 1024 / 上下文 640、前 2 页已提交文本、
  单页 1 图、首 2 页无历史、run 只选 1 页仍取项目相邻页；
* 配置提示词仍走 `_compose_system`（prompt_overrides 生效，上下文只在 user）；
* 译文覆盖校验：空译文剔除、不覆盖已有译文、缺失一次补齐、仍缺 warning。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from moeflow_client.api.automation import (
    _RunContext,
    _StageCancelled,
    _StageError,
    _render_vision_image_tail,
    _render_vision_context_prompt,
)
from moeflow_client.app import create_app
from moeflow_client.errors import ApiError
from moeflow_client.llm.service import LlmStreamAborted

API = "/local/v1"
LLM_BASE = "http://llm.test:11434"


# ---------------------------------------------------------------------------
# 1. `_llm_json` 纯单测 FakeLLM
# ---------------------------------------------------------------------------
class FakeLlm:
    def __init__(self, results: list, *, params: dict | None = None):
        self.results = list(results)
        self.requests: list = []
        self.chat_stream = None  # 走非流式旧 chat() 路径
        self.profiles = SimpleNamespace(
            get=lambda profile_id: SimpleNamespace(
                params=dict(params if params is not None else {"max_tokens": 4096, "timeout_s": 120})
            )
        )

    async def chat(self, request):
        self.requests.append(request)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return dict(result)


def _new_ctx(results: list, *, params: dict | None = None) -> _RunContext:
    ctx = _RunContext.__new__(_RunContext)
    ctx.state = SimpleNamespace(
        id="ar_task59_unit",
        cancelled=False,
        status="running",
        lock=threading.RLock(),
        warnings=[],
        llm_stream=None,
        reasoning_fallback=None,
        llm_trace=[],
        current={
            "file_id": "f1",
            "file_name": "p1.png",
            "page": 1,
            "stage": "translate",
        },
    )
    ctx.llm = FakeLlm(results, params=params)
    ctx._page_no = 1
    ctx._page = {"fid": "f1", "name": "p1.png"}
    ctx._reasoning_fallback = None
    ctx._llm_live = None
    ctx._llm_live_buffers = {"content": "", "reasoning": ""}
    return ctx


_MODEL_ON = {
    "provider": "mimo",
    "profile_id": "lp_test",
    "model": "mimo-v2.6-flash",
    "reasoning": "on",
    "reasoning_efforts": ["off", "on"],
}
_MODEL_OFF = {**_MODEL_ON, "reasoning": "off"}


def _call(ctx: _RunContext, *, model: dict | None = None, num_predict: int = 3072) -> dict:
    return ctx._llm_json(
        model=model or _MODEL_ON,
        kind="translate",
        fid="f1",
        system="system prompt",
        user="user prompt",
        num_predict=num_predict,
    )


def _ok(text: str = "译文", **extra) -> dict:
    return {"content": json.dumps({"translations": [{"i": 0, "text": text}]}, ensure_ascii=False), **extra}


def test_on_success_no_fallback_and_timeout_aligned_to_profile():
    ctx = _new_ctx([_ok("好")])
    parsed = _call(ctx)
    assert parsed["translations"][0]["text"] == "好"
    request = ctx.llm.requests[0]
    assert request.reasoning == "on"
    assert request.num_predict == 8192  # profile 4096 → on 至少 8192
    assert request.timeout_s == 120.0  # 与 profile timeout_s 对齐（不再硬编码 240）
    assert ctx.state.warnings == []
    assert ctx.state.reasoning_fallback is None
    assert ctx.state.llm_stream["state"] == "done"
    assert ctx.state.llm_stream["reasoning"] == "on"
    assert ctx.state.llm_stream["content_chars"] > 0
    assert ctx.state.llm_trace[0]["outcome"] == "ok" and ctx.state.llm_trace[0]["attempt"] == 1


def test_on_length_truncation_retries_off_and_records_warning():
    ctx = _new_ctx(
        [
            {"content": "", "thinking": "想" * 600, "finish_reason": "length"},
            _ok("恢复译文", finish_reason="stop"),
        ]
    )
    parsed = _call(ctx)
    assert parsed["translations"][0]["text"] == "恢复译文"
    requests = ctx.llm.requests
    assert [(r.reasoning, r.num_predict) for r in requests] == [("on", 8192), ("off", 4096)]
    assert len(ctx.state.warnings) == 1
    warning = ctx.state.warnings[0]
    assert warning["code"] == "LLM_REASONING_FALLBACK"
    assert warning["fallback_ok"] is True and warning["trigger"] == "length"
    assert warning["from_reasoning"] == "on" and warning["to_reasoning"] == "off"
    assert warning["fallback_budget"] == 4096
    fallback = ctx.state.reasoning_fallback
    assert fallback["active"] is True and fallback["trigger"] == "length"
    assert fallback["fallback_ok"] is True and fallback["fallback_calls"] == 1
    assert fallback["calls_forced_off"] == 0 and fallback["page"] == 1
    assert [t["outcome"] for t in ctx.state.llm_trace] == ["truncated", "ok"]
    assert ctx.state.llm_trace[1]["fallback"] is True
    assert ctx.state.llm_trace[1]["reasoning"] == "off"
    assert ctx.state.llm_stream["state"] == "done"
    assert ctx.state.llm_stream["reasoning"] == "off"
    assert ctx.state.llm_stream["fallback"] is True
    assert ctx.state.llm_stream["attempt"] == 2


def test_sticky_next_calls_go_off_directly_without_extra_warning():
    ctx = _new_ctx(
        [
            {"content": "", "thinking": "想" * 50, "finish_reason": "length"},
            _ok("页1", finish_reason="stop"),
            _ok("页2", finish_reason="stop"),
        ]
    )
    _call(ctx)
    assert len(ctx.state.warnings) == 1
    ctx._page_no = 2
    parsed2 = _call(ctx)
    assert parsed2["translations"][0]["text"] == "页2"
    third = ctx.llm.requests[2]
    assert third.reasoning == "off" and third.num_predict == 4096
    assert len(ctx.llm.requests) == 3  # 第二次调用只发了 1 次请求（直接 off）
    assert len(ctx.state.warnings) == 1  # sticky 不重复写 warning
    assert ctx.state.reasoning_fallback["calls_forced_off"] == 1
    trace = ctx.state.llm_trace[-1]
    assert trace["requested_reasoning"] == "on" and trace["reasoning"] == "off"
    assert trace["fallback"] is False and trace["outcome"] == "ok"
    assert ctx.state.llm_stream["reasoning"] == "off"


def test_on_invalid_content_with_reasoning_json_retries_off_first_not_recover():
    ctx = _new_ctx(
        [
            {
                "content": "抱歉，我先说明一下思路。",
                "thinking": '最终 JSON: {"translations":[{"i":0,"text":"来自 reasoning 的草稿"}]}',
                "finish_reason": "stop",
            },
            _ok("来自 off 正文", finish_reason="stop"),
        ]
    )
    parsed = _call(ctx)
    assert parsed["translations"][0]["text"] == "来自 off 正文"
    assert [r.reasoning for r in ctx.llm.requests] == ["on", "off"]
    codes = [w["code"] for w in ctx.state.warnings]
    assert codes == ["LLM_REASONING_FALLBACK"]
    assert "LLM_JSON_RECOVERED_FROM_REASONING" not in codes
    assert ctx.state.reasoning_fallback["trigger"] == "invalid_json"
    assert ctx.state.reasoning_fallback["fallback_ok"] is True


def test_on_truncated_reasoning_json_is_not_recovered_when_off_also_fails():
    trunc = {"content": "", "thinking": '{"translations":[{"i":0,"text":"草稿"}]}', "finish_reason": "length"}
    ctx = _new_ctx([trunc, trunc, trunc])
    with pytest.raises(_StageError) as excinfo:
        _call(ctx)
    message = str(excinfo.value)
    assert "已自动关闭思考" in message and "finish_reason=length" in message
    assert [r.reasoning for r in ctx.llm.requests] == ["on", "off", "off"]
    assert [r.num_predict for r in ctx.llm.requests] == [8192, 4096, 8192]  # off 截断 → 一次预算升级
    codes = [w["code"] for w in ctx.state.warnings]
    assert codes == ["LLM_REASONING_FALLBACK_FAILED"]
    assert "LLM_JSON_RECOVERED_FROM_REASONING" not in codes
    assert ctx.state.reasoning_fallback["fallback_ok"] is False


def test_on_truncated_but_content_json_complete_off_fails_keeps_content_with_warning():
    good = {"content": '{"translations":[{"i":0,"text":"正文完整"}]}', "finish_reason": "length"}
    ctx = _new_ctx([good, ApiError(504, "LLM_TIMEOUT", "重试超时")])
    parsed = _call(ctx)
    assert parsed["translations"][0]["text"] == "正文完整"
    codes = [w["code"] for w in ctx.state.warnings]
    assert codes == ["LLM_REASONING_FALLBACK_FAILED", "LLM_OUTPUT_TRUNCATED_ACCEPTED"]
    assert ctx.state.reasoning_fallback["fallback_ok"] is False


def test_off_truncated_with_reasoning_json_is_not_recovered():
    trunc = {"content": "", "thinking": '{"translations":[{"i":0,"text":"草稿"}]}', "finish_reason": "length"}
    ctx = _new_ctx([trunc, trunc])
    with pytest.raises(_StageError) as excinfo:
        _call(ctx, model=_MODEL_OFF)
    assert "LLM 输出为空" in str(excinfo.value)
    assert [r.reasoning for r in ctx.llm.requests] == ["off", "off"]
    assert [r.num_predict for r in ctx.llm.requests] == [4096, 8192]
    assert ctx.state.warnings == []  # 截断时不恢复 reasoning，也不写 warning


def test_off_truncation_retries_with_higher_budget_and_records_warning():
    ctx = _new_ctx(
        [
            {"content": "", "finish_reason": "length"},
            _ok("预算升级后成功", finish_reason="stop"),
        ],
        params={"max_tokens": 1024, "timeout_s": 120},
    )
    parsed = _call(ctx, model=_MODEL_OFF)
    assert parsed["translations"][0]["text"] == "预算升级后成功"
    assert [(r.reasoning, r.num_predict) for r in ctx.llm.requests] == [("off", 1024), ("off", 4096)]
    assert [w["code"] for w in ctx.state.warnings] == ["LLM_OUTPUT_BUDGET_RETRY"]
    assert ctx.state.warnings[0]["from_budget"] == 1024 and ctx.state.warnings[0]["to_budget"] == 4096


def test_off_truncation_without_profile_max_tokens_uses_model_default_then_explicit_upgrade():
    """Round18：profile 未设 max_tokens → 首试不发送预算；被模型默认上限截断后走显式预算升级。"""
    ctx = _new_ctx(
        [
            {"content": "", "finish_reason": "length"},
            _ok("默认上限截断后成功", finish_reason="stop"),
        ],
        params={},
    )
    parsed = _call(ctx, model=_MODEL_OFF, num_predict=2048)
    assert parsed["translations"][0]["text"] == "默认上限截断后成功"
    # 首试 None（请求不发送 num_predict）→ 截断后以步骤预算 2048 为基数升级到 4096
    assert [r.reasoning for r in ctx.llm.requests] == ["off", "off"]
    assert [r.num_predict for r in ctx.llm.requests] == [None, 4096]
    assert [w["code"] for w in ctx.state.warnings] == ["LLM_OUTPUT_BUDGET_RETRY"]
    warning = ctx.state.warnings[0]
    assert warning["from_budget"] is None and warning["to_budget"] == 4096
    assert "模型默认" in warning["message"]
    # trace：首试 budget=0 表示未显式发送；重试 budget=4096
    assert [t["budget"] for t in ctx.state.llm_trace] == [0, 4096]


def test_on_truncation_without_profile_max_tokens_falls_back_with_explicit_retry_budgets():
    """Round18：profile 未设 max_tokens 且 reasoning=on → 首试不抬 8192；回退/升级仍带明确预算。"""
    trunc = {"content": "", "thinking": "想" * 50, "finish_reason": "length"}
    ctx = _new_ctx([trunc, trunc, _ok("升级后成功", finish_reason="stop")], params={})
    parsed = _call(ctx, num_predict=3072)
    assert parsed["translations"][0]["text"] == "升级后成功"
    assert [r.reasoning for r in ctx.llm.requests] == ["on", "off", "off"]
    # 首试 on 不发送预算；off 回退至少 4096（步骤预算 3072 与 4096 取大）；截断升级到 8192
    assert [r.num_predict for r in ctx.llm.requests] == [None, 4096, 8192]
    assert ctx.state.reasoning_fallback["fallback_budget"] == 4096
    assert [w["code"] for w in ctx.state.warnings] == ["LLM_REASONING_FALLBACK"]


def test_on_first_attempt_timeout_triggers_off_fallback():
    ctx = _new_ctx(
        [
            ApiError(504, "LLM_TIMEOUT", "LLM 流式响应首个正文超时（45s 内未收到 content）"),
            _ok("超时后 off 成功", finish_reason="stop"),
        ]
    )
    parsed = _call(ctx)
    assert parsed["translations"][0]["text"] == "超时后 off 成功"
    assert [(r.reasoning, r.num_predict) for r in ctx.llm.requests] == [("on", 8192), ("off", 4096)]
    assert ctx.state.reasoning_fallback["trigger"] == "timeout"
    assert ctx.state.reasoning_fallback["fallback_ok"] is True
    codes = [w["code"] for w in ctx.state.warnings]
    assert codes == ["LLM_REASONING_FALLBACK"]
    assert ctx.state.llm_trace[0]["outcome"] == "error"
    assert ctx.state.llm_trace[1]["outcome"] == "ok"


def test_on_http_500_is_not_retried():
    ctx = _new_ctx([ApiError(502, "LLM_UPSTREAM_ERROR", "HTTP 500")])
    with pytest.raises(_StageError) as excinfo:
        _call(ctx)
    assert "LLM_UPSTREAM_ERROR" in str(excinfo.value)
    assert len(ctx.llm.requests) == 1
    assert ctx.state.reasoning_fallback is None


def test_slow_on_success_makes_following_calls_off():
    ctx = _new_ctx([_ok("慢但成功", finish_reason="stop"), _ok("下一页", finish_reason="stop")])
    # 阈值临时调小以验证 slow → sticky（真实阈值 90s；不实际等待）。
    from moeflow_client.api import automation as automation_mod

    old_threshold = automation_mod.REASONING_SLOW_FALLBACK_S
    automation_mod.REASONING_SLOW_FALLBACK_S = 0.0
    try:
        _call(ctx)
        assert ctx.state.reasoning_fallback["trigger"] == "slow"
        assert ctx.state.reasoning_fallback["fallback_ok"] is True
        assert [w["code"] for w in ctx.state.warnings] == ["LLM_REASONING_SLOW"]
        _call(ctx)
        assert [r.reasoning for r in ctx.llm.requests] == ["on", "off"]
        assert ctx.state.reasoning_fallback["calls_forced_off"] == 1
    finally:
        automation_mod.REASONING_SLOW_FALLBACK_S = old_threshold


# ---------------------------------------------------------------------------
# 2. 流式 chat_stream 集成单测
# ---------------------------------------------------------------------------
class FakeStreamLlm:
    def __init__(self, state: SimpleNamespace):
        self.state = state
        self.calls: list[dict] = []
        self.profiles = SimpleNamespace(
            get=lambda profile_id: SimpleNamespace(params={"max_tokens": 4096, "timeout_s": 120})
        )

    async def chat_stream(
        self,
        request,
        *,
        on_delta=None,
        should_cancel=None,
        first_content_timeout_s=None,
    ):
        self.calls.append(
            {
                "reasoning": request.reasoning,
                "num_predict": request.num_predict,
                "first_content_timeout_s": first_content_timeout_s,
                "should_cancel": should_cancel,
                "images": len(request.images or []),
            }
        )
        if request.reasoning == "on":
            on_delta("reasoning", "思考" * 10)  # 回调可以是同步函数（llm-stream 兼容 sync/async）
            assert self.state.llm_stream["state"] == "streaming"
            assert self.state.llm_stream["thinking_chars"] == 20
            assert self.state.llm_stream["content_chars"] == 0
            assert self.state.current["llm_stream"]["state"] == "streaming"
            return {
                "content": "",
                "thinking": "思考" * 10,
                "finish_reason": "length",
                "streamed": True,
                "stream_fallback": None,
            }
        on_delta("content", '{"translations":[{"i":0,"text":"流式正文"}]}')
        on_delta("finish", "stop")
        return {
            "content": '{"translations":[{"i":0,"text":"流式正文"}]}',
            "thinking": "",
            "finish_reason": "stop",
            "streamed": True,
            "stream_fallback": None,
        }


def test_stream_on_delta_progress_and_first_content_timeout():
    ctx = _new_ctx([])
    ctx.llm = FakeStreamLlm(ctx.state)
    parsed = _call(ctx)
    assert parsed["translations"][0]["text"] == "流式正文"
    calls = ctx.llm.calls
    assert calls[0]["first_content_timeout_s"] == 45.0  # on 首试 45s 早停
    assert calls[1]["first_content_timeout_s"] is None  # off 重试不设
    assert calls[0]["should_cancel"] is not None and calls[0]["should_cancel"]() is False
    assert [c["reasoning"] for c in calls] == ["on", "off"]
    assert ctx.state.warnings[0]["code"] == "LLM_REASONING_FALLBACK"
    live = ctx.state.llm_stream
    assert live["state"] == "done" and live["reasoning"] == "off" and live["fallback"] is True
    assert live["streamed"] is True
    assert live["content_chars"] == len('{"translations":[{"i":0,"text":"流式正文"}]}')
    assert live["content_preview"].startswith('{"translations"')
    assert ctx.state.llm_trace[0]["streamed"] is True
    assert ctx.state.llm_trace[1]["streamed"] is True


class AbortStreamLlm:
    def __init__(self):
        self.profiles = SimpleNamespace(
            get=lambda profile_id: SimpleNamespace(params={"max_tokens": 4096, "timeout_s": 120})
        )

    async def chat_stream(self, request, *, on_delta=None, should_cancel=None, first_content_timeout_s=None):
        raise LlmStreamAborted("user cancelled")


def test_stream_abort_maps_to_stage_cancelled():
    ctx = _new_ctx([])
    ctx.llm = AbortStreamLlm()
    with pytest.raises(_StageCancelled):
        _call(ctx)
    assert ctx.state.warnings == []
    assert ctx.state.reasoning_fallback is None
    assert ctx.state.llm_trace == []
    assert ctx.state.llm_stream["state"] == "error"


# ---------------------------------------------------------------------------
# 3. 覆盖/空译文校验辅助
# ---------------------------------------------------------------------------
def test_nonempty_translations_drops_empty_and_invalid():
    ctx = _new_ctx([])
    parsed = {
        "translations": [
            {"i": 0, "text": " A "},
            {"i": 1, "text": "   "},
            {"i": 2},
            {"i": 9, "text": "越界"},
            "bad",
            {"i": 1, "text": "B"},
        ]
    }
    trans_map, dropped = ctx._vision_nonempty_translations(parsed, 3)
    assert trans_map == {0: "A", 1: "B"}
    assert dropped == 4
    with pytest.raises(_StageError):
        ctx._vision_nonempty_translations({"translations": "nope"}, 3)


def test_missing_indices_respects_work_corrections_and_edits():
    ctx = _new_ctx([])
    rows = [
        {"slid": "s0", "content": "A"},
        {"slid": "s1", "content": "B"},
        {"slid": "s2", "content": "C"},
    ]
    trans_map = {0: "A"}
    missing = ctx._vision_missing_indices(
        rows=rows,
        target_slids={"s0", "s1", "s2"},
        trans_map=trans_map,
        raw_corr=[
            {"op": "split", "i": 1, "boxes": []},
            {"op": "edit_source", "i": 2, "text": "只改原文"},
        ],
        corrections_enabled=True,
    )
    assert missing == [2]  # split 覆盖 1；edit 无译文不算覆盖；0 有译文
    missing2 = ctx._vision_missing_indices(
        rows=rows,
        target_slids={"s0", "s1", "s2"},
        trans_map=trans_map,
        raw_corr=[{"op": "edit_source", "i": 2, "text": "新", "translation": "新译"}],
        corrections_enabled=True,
    )
    assert missing2 == [1]
    # 不启用 corrections 校验时（legacy），全部缺失都算
    assert ctx._vision_missing_indices(rows=rows, target_slids={"s0"}, trans_map={}, corrections_enabled=False) == [0]
    # 空原文框不该被计为缺失（无文字 → 无需译文）；被 edit 清空/补文字的按 edit 后原文判断
    rows_empty = [
        {"slid": "e0", "content": ""},
        {"slid": "e1", "content": "x"},
    ]
    assert ctx._vision_missing_indices(
        rows=rows_empty, target_slids={"e0", "e1"}, trans_map={}, corrections_enabled=False
    ) == [1]
    assert ctx._vision_missing_indices(
        rows=rows_empty,
        target_slids={"e0", "e1"},
        trans_map={},
        raw_corr=[{"op": "edit_source", "i": 0, "text": "补出的文字"}],
        corrections_enabled=True,
    ) == [0, 1]
    assert ctx._vision_missing_indices(
        rows=rows_empty,
        target_slids={"e0", "e1"},
        trans_map={},
        raw_corr=[{"op": "edit_source", "i": 1, "text": ""}],
        corrections_enabled=True,
    ) == []


def test_empty_correction_translations_detected():
    ctx = _new_ctx([])
    logs = ctx._vision_empty_correction_translations(
        [
            {"op": "split", "i": 0, "boxes": [{"text": "a", "translation": "A"}, {"text": "b", "translation": ""}]},
            {"op": "merge", "indices": [1, 2], "text": "c", "translation": ""},
            {"op": "add", "text": "", "translation": ""},
        ]
    )
    assert logs == ["split[0][1]", "merge[1]"]


# ---------------------------------------------------------------------------
# 4. 多图上下文 E2E（ASGI + mock Ollama transport；零外部网络）
# ---------------------------------------------------------------------------
class Api:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs):
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
            return await client.request(method, API + path, **kwargs)

    def request(self, method: str, path: str, **kwargs):
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs):
        return self.request("POST", path, **kwargs)


def make_png(width: int = 900, height: int = 1300, color=(200, 80, 80)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _image_side(data_url: str) -> int:
    # Ollama profile 路径发裸 base64；OpenAI 兼容路径是 data URL。两者都接受。
    raw = base64.b64decode(data_url.split(",", 1)[1] if "," in data_url else data_url)
    with Image.open(io.BytesIO(raw)) as image:
        return max(image.size)


class ContextLlm:
    """按 user 文本判阶段：返回 translations（结构化时带 order/corrections）。"""

    def __init__(self):
        self.requests: list[dict] = []
        self.models: list[dict] = []

    @property
    def transport(self):
        return httpx.MockTransport(self.handler)

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        messages = body.get("messages") or []
        system = next((str(m.get("content") or "") for m in messages if m.get("role") == "system"), "")
        user = next((str(m.get("content") or "") for m in messages if m.get("role") == "user"), "")
        images = [img for m in messages for img in (m.get("images") or [])]
        options = body.get("options") or {}
        think = body.get("think")  # Ollama profile：think 在顶层（off→False / on→True）
        self.requests.append(
            {
                "system": system,
                "user": user,
                "images": images,
                "options": options,
                "think": think,
                "model": body.get("model"),
            }
        )
        ids = [int(m.group(1)) for m in re.finditer(r"^(\d+): bbox=", user, re.M)]
        structured = "附加检查模式" in system or "整理框的顺序" in system
        payload = {"translations": [{"i": i, "text": f"译{i}"} for i in ids]}
        if structured:
            payload["corrections"] = []
            payload["order"] = list(range(len(ids)))
        data = {
            "model": body.get("model", "mock"),
            "message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 120 + 30 * len(images),
            "eval_count": 15 + len(ids),
        }
        return httpx.Response(200, json=data)


def _new_project(api: Api, name: str, targets=None) -> dict:
    res = api.post(
        "/user/projects",
        json={"name": name, "source_language": "ja", "target_languages": targets or ["zh-CN"]},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _upload(api: Api, pid: str, name: str, data: bytes) -> dict:
    res = api.post(f"/projects/{pid}/files", files={"file": (name, data, "image/png")})
    assert res.status_code == 200, res.text
    return res.json()


def _create_source(api: Api, fid: str, content: str = "", **extra) -> dict:
    res = api.post(
        f"/files/{fid}/sources",
        json={"x": 0.2, "y": 0.2, "content": content, "position_type": 1, **extra},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _add_translation(api: Api, slid: str, content: str, target: str = "zh-CN") -> dict:
    res = api.post(f"/sources/{slid}/translations", json={"content": content, "target_id": target})
    assert res.status_code == 200, res.text
    return res.json()


def _profile(api: Api, *, default_reasoning: str = "off") -> str:
    res = api.post(
        "/llm/profiles",
        json={
            "alias": "task59 测试 Ollama",
            "provider": "ollama",
            "base_url": LLM_BASE,
            "models": [
                {
                    "id": "vision-m",
                    "input": ["text", "image"],
                    "input_source": "manual",
                    "reasoning_efforts": ["off", "on"],
                    "reasoning_default": default_reasoning,
                    "checked": True,
                }
            ],
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _post_run(api: Api, payload: dict) -> dict:
    res = api.post("/automation/runs", json=payload)
    assert res.status_code == 202, res.text
    return res.json()


def _wait_run(api: Api, run_id: str, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    body: dict = {}
    while time.time() < deadline:
        res = api.get(f"/automation/runs/{run_id}")
        assert res.status_code == 200, res.text
        body = res.json()
        if body["status"] in {"done", "failed", "cancelled"}:
            return body
        time.sleep(0.02)
    raise AssertionError(f"run 未在 {timeout}s 内完成: {body}")


def _translations(app, fid: str) -> list[dict]:
    return [
        dict(r)
        for r in app.state.db.query_all(
            "SELECT t.* FROM translation t JOIN source s ON s.slid = t.slid "
            "WHERE s.fid = ? ORDER BY s.rank",
            (fid,),
        )
    ]


@pytest.fixture
def make_app(tmp_path: Path):
    apps: list = []

    def _make(llm):
        app = create_app(data_dir=tmp_path / f"ws{len(apps)}", llm_transport=llm.transport)
        apps.append(app)
        return app

    yield _make
    for app in apps:
        app.state.automation.shutdown(wait=False)
        app.state.detect_tasks.shutdown(wait=False)
        try:
            asyncio.run(app.state.proxy_client.aclose())
        except Exception:  # noqa: BLE001
            pass
        app.state.db.close()


def _project_5_pages(api: Api):
    project = _new_project(api, "多图上下文")
    pid = project["id"]
    fids = []
    colors = [(220, 60, 60), (60, 200, 60), (60, 60, 220), (220, 200, 60), (60, 200, 220)]
    for i, color in enumerate(colors, start=1):
        fid = _upload(api, pid, f"p{i:02d}.png", make_png(color=color))["id"]
        fids.append(fid)
    sids = []
    for index, fid in enumerate(fids, start=1):
        sid = _create_source(api, fid, content=f"原文{index}")["id"]
        sids.append(sid)
        if index != 3:  # 只留第 3 页未翻译 → 仅该页调用 LLM
            _add_translation(api, sid, f"旧译{index}")
    return pid, fids, sids


def test_vision_context_uses_project_order_five_images_and_previous_text(make_app):
    llm = ContextLlm()
    app = make_app(llm)
    api = Api(app)
    profile_id = _profile(api)
    pid, fids, sids = _project_5_pages(api)

    # 只选第 3 页；仍按项目页序带 1..5 共 5 张图（当前页 k=3），前 2 页文本来自 DB。
    body = _post_run(
        api,
        {
            "project_id": pid,
            "file_ids": [fids[2]],
            "steps": [
                {
                    "tags": ["translate"],
                    "tool": "vision_llm",
                    "model": {"profile_id": profile_id, "model": "vision-m", "reasoning": "off"},
                    "prompt_overrides": {"task": "CUSTOM-PAGE-TASK {{target_language}}"},
                    "checks": {"source": "on", "boxes": "on", "order": "on"},
                }
            ],
            "target_language": "zh-CN",
        },
    )
    run = _wait_run(api, body["id"])
    assert run["status"] == "done", run
    assert run["errors"] == [], run["errors"]
    assert len(llm.requests) == 1
    req = llm.requests[0]
    # 配置提示词仍生效（prompt_overrides.task + base）；上下文只在 user
    assert "CUSTOM-PAGE-TASK 中文（简体）" in req["system"]
    assert "附加检查模式" in req["system"] and "整理框的顺序" in req["system"]
    assert "【图片顺序与上下文】" not in req["system"]
    # 5 张图：项目页 1..5；当前页是 k=3
    assert len(req["images"]) == 5
    sides = [_image_side(url) for url in req["images"]]
    assert sides[2] == 1024  # 当前页保持 1024
    assert all(side <= 640 for side in sides[:2] + sides[3:])  # 上下文页 640
    user = req["user"]
    assert "本次随请求发送 5 张图片" in user
    for page_no in range(1, 6):
        assert f"项目第 {page_no} 页《p{page_no:02d}.png》" in user
    assert "★当前页" in user and "k=3" in user
    assert "本次运行选中 1 页，当前是其中第 1 页" in user
    # 前 2 页已提交 DB 文本（proofread 优先；这里 content 即已提交）
    assert "前页已提交内容参考" in user
    assert "原文1" in user and "旧译1" in user
    assert "原文2" in user and "旧译2" in user
    assert "原文4" not in user and "旧译4" not in user  # 只看前页，不取后页译文
    assert "【随附图片顺序提醒】" in user
    assert user.rstrip().endswith("只输出当前页结果。") or "只输出当前页结果" in user.rsplit("【随附图片顺序提醒】", 1)[1]
    # checks 全开 + 结构化输出：order 应用、译文写库（仅第 3 页）
    assert run["check_stats"]["enabled"] == 1 and run["check_stats"]["order_applied"] == 1
    trace = run["llm_trace"]
    assert len(trace) == 1
    assert trace[0]["image_count"] == 5
    assert trace[0]["image_pages"] == [1, 2, 3, 4, 5]
    assert trace[0]["current_image_k"] == 3
    assert trace[0]["previous_text_pages"] == [1, 2]
    assert trace[0]["outcome"] == "ok" and trace[0]["reasoning"] == "off"
    # 第 3 页译文写入；第 1/2 页未调用、旧译文保留
    assert _translations(app, fids[2]), "第 3 页译文已写库"
    assert {t["content"] for t in _translations(app, fids[2])} == {"译0"}
    assert run["progress"]["translations_updated"] + run["progress"]["translations_added"] >= 1


def test_vision_context_single_page_has_one_image_and_no_history(make_app):
    llm = ContextLlm()
    app = make_app(llm)
    api = Api(app)
    profile_id = _profile(api)
    project = _new_project(api, "单页上下文")
    pid = project["id"]
    fid = _upload(api, pid, "only.png", make_png(color=(10, 120, 200)))["id"]
    _create_source(api, fid, content="単ページ")

    body = _post_run(
        api,
        {
            "project_id": pid,
            "stages": {"translate": {"tool": "vision_llm"}},
            "model": {"profile_id": profile_id, "model": "vision-m", "reasoning": "off"},
            "target_language": "zh-CN",
        },
    )
    run = _wait_run(api, body["id"])
    assert run["status"] == "done" and run["errors"] == [], run
    req = llm.requests[-1]
    assert len(req["images"]) == 1
    assert _image_side(req["images"][0]) == 1024
    user = req["user"]
    assert "本次只随请求发送当前页 1 张图片" in user
    assert "本次没有上下文页图片" in user
    assert "前页已提交内容参考" not in user
    assert "【随附图片顺序提醒】本次仅有 1 张图" in user
    assert "上下文页只读" not in user  # 单页不应诱导上下文措辞（tail 除外，单页 tail 无该词）
    trace = run["llm_trace"]
    assert trace[0]["image_count"] == 1 and trace[0]["image_pages"] == [1]
    assert trace[0]["previous_text_pages"] == []
    assert trace[0]["current_image_k"] == 1


def test_vision_context_first_page_uses_lookahead_and_no_previous_text(make_app):
    llm = ContextLlm()
    app = make_app(llm)
    api = Api(app)
    profile_id = _profile(api)
    project = _new_project(api, "首 2 页无历史")
    pid = project["id"]
    fids = []
    for i in range(1, 4):
        fid = _upload(api, pid, f"p{i:02d}.png", make_png(color=(20 * i, 100, 150)))["id"]
        fids.append(fid)
        sid = _create_source(api, fid, content=f"原文{i}")["id"]
        if i != 1:
            _add_translation(api, sid, f"旧译{i}")
    body = _post_run(
        api,
        {
            "project_id": pid,
            "file_ids": [fids[0]],
            "stages": {"translate": {"tool": "vision_llm"}},
            "model": {"profile_id": profile_id, "model": "vision-m", "reasoning": "off"},
            "target_language": "zh-CN",
        },
    )
    run = _wait_run(api, body["id"])
    assert run["status"] == "done" and run["errors"] == [], run
    req = llm.requests[-1]
    assert len(req["images"]) == 3  # 项目页 1,2,3
    user = req["user"]
    assert "k=1" in user and "★当前页" in user
    assert "项目第 1 页《p01.png》" in user and "项目第 3 页《p03.png》" in user
    assert "前页已提交内容参考" not in user  # 第一页无前页
    assert "上下文页只读" in user
    trace = run["llm_trace"]
    assert trace[0]["image_pages"] == [1, 2, 3] and trace[0]["current_image_k"] == 1
    assert trace[0]["previous_text_pages"] == []


# ---------------------------------------------------------------------------
# 5. 思考回退 + sticky + 覆盖校验 E2E（mock Ollama；on 截断 → off 重试）
# ---------------------------------------------------------------------------
class FallbackLlm:
    def __init__(self):
        self.requests: list[dict] = []
        self.partial_mode = False

    @property
    def transport(self):
        return httpx.MockTransport(self.handler)

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        messages = body.get("messages") or []
        user = next((str(m.get("content") or "") for m in messages if m.get("role") == "user"), "")
        images = [img for m in messages for img in (m.get("images") or [])]
        options = body.get("options") or {}
        think = body.get("think")  # Ollama profile：think 在顶层
        ids = [int(m.group(1)) for m in re.finditer(r"^(\d+): bbox=", user, re.M)]
        repair = "补齐缺失译文" in user
        self.requests.append(
            {
                "think": think,
                "user": user,
                "images": images,
                "num_predict": options.get("num_predict"),
                "repair": repair,
                "ids": ids,
            }
        )
        if self.partial_mode:
            if not repair:
                payload = {"translations": [{"i": 0, "text": "新A"}, {"i": 1, "text": ""}]}
            else:
                payload = {"translations": [{"i": 1, "text": "补齐B"}]}
            data = {
                "model": body.get("model", "mock"),
                "message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 100,
                "eval_count": 20,
            }
            return httpx.Response(200, json=data)
        if think:
            # 模拟思考耗尽：正文空、finish_reason=length
            data = {
                "model": body.get("model", "mock"),
                "message": {"role": "assistant", "content": "", "thinking": "长思考" * 50},
                "done": True,
                "done_reason": "length",
                "prompt_eval_count": 100 + 30 * len(images),
                "eval_count": 8192,
            }
            return httpx.Response(200, json=data)
        payload = {"translations": [{"i": i, "text": f"快速译{i}"} for i in ids]}
        data = {
            "model": body.get("model", "mock"),
            "message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 100 + 30 * len(images),
            "eval_count": 20,
        }
        return httpx.Response(200, json=data)


def test_reasoning_on_length_falls_back_off_then_sticky_next_page(make_app):
    llm = FallbackLlm()
    app = make_app(llm)
    api = Api(app)
    profile_id = _profile(api, default_reasoning="on")
    project = _new_project(api, "思考回退 sticky")
    pid = project["id"]
    fids = []
    for i in (1, 2):
        fid = _upload(api, pid, f"p{i:02d}.png", make_png(color=(180, 40 * i, 100)))["id"]
        fids.append(fid)
        _create_source(api, fid, content=f"原文A{i}")
        _create_source(api, fid, content=f"原文B{i}")
    body = _post_run(
        api,
        {
            "project_id": pid,
            "stages": {"translate": {"tool": "vision_llm"}},
            "model": {"profile_id": profile_id, "model": "vision-m", "reasoning": "on"},
            "target_language": "zh-CN",
        },
    )
    run = _wait_run(api, body["id"])
    assert run["status"] == "done", run
    assert run["errors"] == [], run["errors"]
    assert run["progress"]["files_failed"] == 0
    # 第 1 页 on 截断 → off 重试；第 2 页 sticky 直接 off（不再发 on）
    assert [(r["think"], r["repair"]) for r in llm.requests] == [(True, False), (False, False), (False, False)]
    # Round18：profile 未显式设置 max_tokens → on 首试与 sticky 的 off 首试都不发送 num_predict
    # （模型默认）；只有内部 off 回退带明确的 4096 预算
    assert llm.requests[0]["num_predict"] is None
    assert llm.requests[1]["num_predict"] == 4096  # off 回退预算 ≥4096
    assert llm.requests[2]["num_predict"] is None
    codes = [w["code"] for w in run["warnings"]]
    assert codes == ["LLM_REASONING_FALLBACK"], run["warnings"]
    warning = run["warnings"][0]
    assert warning["fallback_ok"] is True and warning["trigger"] == "length"
    rf = run["reasoning_fallback"]
    assert rf["active"] is True and rf["trigger"] == "length"
    assert rf["from_reasoning"] == "on" and rf["to_reasoning"] == "off"
    assert rf["fallback_ok"] is True and rf["calls_forced_off"] == 1
    assert rf["page"] == 1 and rf["fallback_budget"] == 4096
    # 两页都写入了快速译文（第 1 页 off 重试、第 2 页 sticky off）
    trace = run["llm_trace"]
    assert len(trace) == 3
    assert (trace[0]["page"], trace[0]["requested_reasoning"], trace[0]["reasoning"], trace[0]["outcome"]) == (
        1,
        "on",
        "on",
        "truncated",
    )
    assert (trace[1]["page"], trace[1]["reasoning"], trace[1]["fallback"], trace[1]["outcome"]) == (
        1,
        "off",
        True,
        "ok",
    )
    assert (trace[2]["page"], trace[2]["requested_reasoning"], trace[2]["reasoning"], trace[2]["fallback"], trace[2]["outcome"]) == (
        2,
        "on",
        "off",
        False,
        "ok",
    )
    # 多图上下文：2 页项目 → 每页 2 张图（当前 + 相邻）；第 2 页带第 1 页已提交文本参考
    assert all(len(r["images"]) == 2 for r in llm.requests)
    assert trace[0]["image_pages"] == [1, 2] and trace[0]["current_image_k"] == 1
    assert trace[2]["image_pages"] == [1, 2] and trace[2]["current_image_k"] == 2
    assert trace[2]["previous_text_pages"] == [1]
    assert "前页已提交内容参考" in llm.requests[2]["user"]
    assert "快速译0" in llm.requests[2]["user"] or "快速译1" in llm.requests[2]["user"]
    live = run["llm_stream"]
    assert live["state"] == "done" and live["reasoning"] == "off" and live["page"] == 2
    # 最终译文来自快速模式
    assert {t["content"] for t in _translations(app, fids[0])} == {"快速译0", "快速译1"}
    assert {t["content"] for t in _translations(app, fids[1])} == {"快速译0", "快速译1"}


def test_partial_translation_is_repaired_and_empty_never_overwrites(make_app):
    llm = FallbackLlm()
    llm.partial_mode = True
    app = make_app(llm)
    api = Api(app)
    profile_id = _profile(api, default_reasoning="off")
    project = _new_project(api, "补齐+空译文")
    pid = project["id"]
    fid = _upload(api, pid, "p01.png", make_png())["id"]
    s0 = _create_source(api, fid, content="原文A")
    s1 = _create_source(api, fid, content="原文B")
    _add_translation(api, s0["id"], "旧A")
    _add_translation(api, s1["id"], "旧B")
    body = _post_run(
        api,
        {
            "project_id": pid,
            "stages": {"translate": {"tool": "vision_llm"}},
            "model": {"profile_id": profile_id, "model": "vision-m", "reasoning": "off"},
            "target_language": "zh-CN",
            "options": {"overwrite": "overwrite"},
        },
    )
    run = _wait_run(api, body["id"])
    assert run["status"] == "done" and run["errors"] == [], run
    # 第 1 次：i0 新A、i1 空 → 空不写；缺失 i1 → 第 2 次「补齐」off 调用
    assert [(r["repair"], r["think"]) for r in llm.requests] == [(False, False), (True, False)]
    assert "补齐缺失译文" in llm.requests[1]["user"]
    trs = {t["slid"]: t["content"] for t in _translations(app, fid)}
    assert trs[s0["id"]] == "新A"
    assert trs[s1["id"]] == "补齐B"  # 空译文没有把旧B/新译文覆盖为空，且补齐成功
    assert not any(w["code"] == "LLM_TRANSLATION_INCOMPLETE" for w in run["warnings"]), run["warnings"]
    trace = run["llm_trace"]
    assert len(trace) == 2
    assert trace[1]["page"] == 1 and trace[1]["kind"] == "translate" and trace[1]["outcome"] == "ok"
    assert trace[1]["image_count"] == 1


def test_render_context_prompt_checsk_wording():
    entries = [
        {"k": 1, "page": 2, "file_name": "p02.png", "current": False},
        {"k": 2, "page": 3, "file_name": "p03.png", "current": True, "run_page": 1},
    ]
    off_text = _render_vision_context_prompt(
        entries,
        current_k=2,
        page=3,
        page_count=10,
        previous_text="",
        checks={"source": False, "boxes": False, "order": False},
        run_page=1,
        run_page_count=1,
    )
    assert "只对当前页执行翻译" in off_text
    assert "原文核对" not in off_text and "框选拆分" not in off_text and "阅读顺序" not in off_text
    assert "上下文页只读" in off_text
    assert "本次运行选中 1 页，当前是其中第 1 页" in off_text
    on_text = _render_vision_context_prompt(
        entries,
        current_k=2,
        page=3,
        page_count=10,
        previous_text="",
        checks={"source": True, "boxes": True, "order": True},
    )
    assert "原文核对/纠正" in on_text and "框选拆分/合并/位置/方向纠正" in on_text
    assert "阅读顺序整理" in on_text
    tail = _render_vision_image_tail(entries, current_k=2)
    assert "k=2:项目第3页(★当前页，只处理本页)" in tail and "k=1:项目第2页(上下文只读)" in tail
    single = _render_vision_image_tail([{"k": 1, "page": 1}], current_k=1)
    assert "本次仅有 1 张图" in single
