"""task-62：LLM 真流式（OpenAI 兼容 SSE）+ 思考通道后端测试（全 mock，零外网）。

覆盖：
* `SseDecoder`：半包 / 半个 UTF-8 / 跨 chunk `\\r\\n` / 多行 `data:` / 注释心跳 / `[DONE]` / EOF 容错；
* `OpenAIStreamAccumulator`：reasoning 与 content 严格分通道、reasoning_content/reasoning/thinking 优先级、
  content parts 数组、message 回退、finish_reason、末块 usage、错误载荷 / 非法 JSON；
* `normalize_openai_stream_response`：usage 分桶（cache read / reasoning ⊆ out / DeepSeek cache hit）、
  reasoning-only note、正文不混入思考；
* payload：`stream` 仅显式请求时为 True；profile.params.stream 不驱动（旧测试口径保持）；
  thinking / response_format / max_tokens / extra_body 保留；MiMo 附 stream_options.include_usage；
* `chat_stream` 真实消费 mock SSE：纯正文、reasoning+content、末块 usage、无 [DONE] 但 finish_reason、
  断流、HTTP 错误、流内 error、JSON 损坏、空闲/首正文/总时长超时、should_cancel、
  on_delta 抛 `LlmStreamAborted`、回调普通异常被吞、CancelledError、回调异步；
* 回退：非 SSE provider（ollama/anthropic）自动非流式；stream 被 400 拒绝 → 去 stream_options 重试 →
  仍 400 回退非流式；200 但返回 JSON（忽略 stream）；5xx/401 不回退不重试；每次调用最多一条 usage 事件；
* `chat()` 默认非流式不受 profile.params.stream=true 影响；`request.stream=True` / `chat(..., stream=True)` 走流式；
* 老 `[llm]` 单配置（provider=openai）流式路径。
"""

from __future__ import annotations

import asyncio
import inspect
import json

import httpx
import pytest

from moeflow_client.errors import ApiError
from moeflow_client.llm.config import LlmConfig
from moeflow_client.llm.profiles import ModelEntry, ProfileCreateRequest
from moeflow_client.llm.providers import (
    OpenAIStreamAccumulator,
    SseDecoder,
    SsePayloadError,
    get_provider,
    stream_uses_include_usage,
    supports_openai_sse,
)
from moeflow_client.llm.secrets import FileSecretStore
from moeflow_client.llm.service import (
    ChatMessage,
    LlmChatRequest,
    LlmService,
    LlmStreamAborted,
    build_openai_payload,
    build_profile_openai_payload,
    build_profile_payload,
    normalize_openai_stream_response,
)

MODEL = "mimo-v2.6-flash"
MIMO_URL = "https://api.xiaomimimo.com/v1"

USAGE_FULL = {
    "prompt_tokens": 100,
    "completion_tokens": 50,
    "total_tokens": 150,
    "prompt_tokens_details": {"cached_tokens": 40},
    "completion_tokens_details": {"reasoning_tokens": 30},
}


# ---------------------------------------------------------------------------
# mock 上游 / 工具
# ---------------------------------------------------------------------------
class ScriptedStream(httpx.AsyncByteStream):
    """按脚本吐出 chunk：可延迟、可在中途抛异常、可在结尾挂住（测超时/取消）。"""

    def __init__(self, chunks, *, delay: float = 0.0, hold_after: bool = False):
        self.chunks = list(chunks)
        self.delay = delay
        self.hold_after = hold_after
        self.closed = False
        self.consumed = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            if isinstance(chunk, BaseException):
                raise chunk
            self.consumed += 1
            yield chunk if isinstance(chunk, bytes) else chunk.encode("utf-8")
        if self.hold_after:
            await asyncio.sleep(3600)

    async def aclose(self) -> None:
        self.closed = True


class MockUpstream(httpx.AsyncBaseTransport):
    """可编排的假上游：记录请求/请求体；handler 返回 httpx.Response（同步或 async）。"""

    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []
        self.streams: list[ScriptedStream] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(request.read())
        result = self.handler(request)
        if inspect.isawaitable(result):
            result = await result
        assert isinstance(result, httpx.Response)
        if isinstance(result.stream, ScriptedStream):
            self.streams.append(result.stream)
        result.request = request
        return result

    @property
    def last_json(self) -> dict:
        return json.loads(self.bodies[-1] or b"{}")


class FakeDB:
    """只记录 `llm_usage_event` INSERT 的最小平替（不建 SQLite，纯内存）。"""

    USAGE_COLUMNS: tuple[str, ...] = (
        "ts",
        "day",
        "run_id",
        "page_id",
        "profile_id",
        "provider",
        "model",
        "kind",
        "ok",
        "error_code",
        "tok_uncached_in",
        "tok_cache_read",
        "tok_cache_write",
        "tok_out",
        "tok_reasoning",
        "tok_total",
        "precision",
        "latency_ms",
        "reasoning_effort",
        "image_count",
        "created_at",
    )

    def __init__(self) -> None:
        self.rows: list[tuple[str, tuple]] = []

    def transaction(self):
        outer = self

        class _Tx:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params):
                outer.rows.append((sql, tuple(params)))

        return _Tx()

    def usage_rows(self) -> list[dict]:
        out = []
        for sql, params in self.rows:
            if "llm_usage_event" in sql:
                out.append(dict(zip(self.USAGE_COLUMNS, params, strict=False)))
        return out


def sse(obj, *, event: str | None = None) -> bytes:
    data = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    prefix = f"event: {event}\n" if event else ""
    return (prefix + f"data: {data}\n\n").encode("utf-8")


def content_chunk(text, *, model: str = MODEL) -> bytes:
    return sse(
        {"model": model, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
    )


def reasoning_chunk(text, *, key: str = "reasoning_content", model: str = MODEL) -> bytes:
    return sse(
        {"model": model, "choices": [{"index": 0, "delta": {key: text}, "finish_reason": None}]}
    )


def finish_chunk(reason: str = "stop", *, usage: dict | None = None, model: str = MODEL) -> bytes:
    payload: dict = {
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return sse(payload)


def usage_chunk(usage: dict, *, model: str = MODEL) -> bytes:
    return sse({"model": model, "choices": [], "usage": usage})


DONE = b"data: [DONE]\n\n"


def sse_response(chunks, *, delay: float = 0.0, hold_after: bool = False) -> httpx.Response:
    return httpx.Response(
        200,
        stream=ScriptedStream(chunks, delay=delay, hold_after=hold_after),
        headers={"content-type": "text/event-stream; charset=utf-8"},
    )


def build_service(
    tmp_path,
    handler,
    *,
    provider: str = "mimo",
    base_url: str = MIMO_URL,
    params: dict | None = None,
    extra_body: dict | None = None,
    extra_headers: dict | None = None,
    models: list[ModelEntry] | None = None,
    api_key: str | None = "sk-test-0000",
):
    transport = MockUpstream(handler)
    db = FakeDB()
    svc = LlmService(tmp_path, transport=transport, secrets=FileSecretStore(tmp_path), db=db)
    if models is None:
        if provider == "mimo":
            models = [
                ModelEntry(
                    id=MODEL,
                    checked=True,
                    input=["text"],
                    input_source="declared",
                    reasoning_efforts=["off", "on"],
                    reasoning_default="off",
                )
            ]
        elif provider == "ollama":
            models = [
                ModelEntry(
                    id="gemma4:E4B-Q6",
                    checked=True,
                    input=["text"],
                    input_source="manual",
                    reasoning_efforts=["off", "on"],
                    reasoning_default="off",
                )
            ]
        elif provider == "anthropic":
            models = [
                ModelEntry(
                    id="claude-sonnet-5-6",
                    checked=True,
                    input=["text"],
                    input_source="manual",
                    reasoning_efforts=["off", "high"],
                    reasoning_default="off",
                )
            ]
        else:
            models = [
                ModelEntry(
                    id="gw-model",
                    checked=True,
                    input=["text"],
                    input_source="manual",
                    reasoning_efforts=["off", "high"],
                    reasoning_default="off",
                )
            ]
    profile = svc.profiles.create(
        ProfileCreateRequest(
            alias="stream-test",
            provider=provider,
            base_url=base_url,
            api_key=api_key,
            models=models,
            params=params if params is not None else {"temperature": 0.5, "max_tokens": 4096, "timeout_s": 30},
            extra_body=extra_body,
            extra_headers=extra_headers,
        )
    )
    return svc, profile, transport, db


def make_request(profile_id: str, **overrides) -> LlmChatRequest:
    base = {
        "profile_id": profile_id,
        "model": MODEL,
        "reasoning": "on",
        "format": "json",
        "num_predict": 512,
        "timeout_s": 30,
        "usage_kind": "translate",
        "run_id": "ar_stream_test",
        "page_id": "fid_page_1",
        "messages": [
            ChatMessage(role="system", content="只输出 JSON"),
            ChatMessage(role="user", content="翻译"),
        ],
    }
    base.update(overrides)
    return LlmChatRequest(**base)


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 1. SSE 解码器（纯函数）
# ---------------------------------------------------------------------------
def test_sse_decoder_handles_split_chunks_multiline_data_and_comments():
    raw = (
        b": keepalive\n\n"
        b"event: message\ndata: {\"a\":\n"
        b"data: 1}\n\n"
        b"data: hello\r\n\r\n"
        b"data: [DONE]\n\n"
    )
    decoder = SseDecoder()
    events = []
    for index in range(0, len(raw), 3):  # 3 字节切片：跨行、跨事件
        events.extend(decoder.feed(raw[index : index + 3]))
    events.extend(decoder.finish())
    assert [(item.event, item.data) for item in events] == [
        ("message", '{"a":\n1}'),
        (None, "hello"),
        (None, "[DONE]"),
    ]


def test_sse_decoder_splits_utf8_and_crlf_across_chunks_and_flushes_eof():
    raw = "data: 你好\r\n\r\n".encode()
    decoder = SseDecoder()
    events = []
    for byte in raw:  # 每个 UTF-8 字节单独喂（最坏切分）
        events.extend(decoder.feed(bytes([byte])))
    assert [item.data for item in events] == ["你好"]
    # 半个 \r\n + EOF 时未以空行结尾的事件：等下一块 / finish 刷出
    decoder = SseDecoder()
    assert decoder.feed("data: tail\r") == []
    assert [item.data for item in decoder.feed("\n\r\n")] == ["tail"]
    decoder = SseDecoder()
    assert decoder.feed("data: no-blank-line") == []
    assert [item.data for item in decoder.finish()] == ["no-blank-line"]


def test_sse_decoder_ignores_unknown_fields_and_empty_events():
    decoder = SseDecoder()
    events = decoder.feed("id: 7\nretry: 1000\nfoo: bar\n\n")
    assert events == []
    events = decoder.feed("data:\n\n")  # data 为空行 → 事件 data=""
    assert [item.data for item in events] == [""]
    events = decoder.feed(": comment only\n\n")
    assert events == []


# ---------------------------------------------------------------------------
# 2. SSE 累积器 / 归一化（纯函数）
# ---------------------------------------------------------------------------
def test_accumulator_separates_reasoning_and_content_channels():
    state = OpenAIStreamAccumulator()
    deltas, done = state.consume(
        json.dumps({"model": "m1", "choices": [{"index": 0, "delta": {"reasoning_content": "先想"}}]})
    )
    assert deltas == [("reasoning", "先想")] and done is False
    deltas, _ = state.consume(
        json.dumps({"choices": [{"index": 0, "delta": {"content": '{"ok":'}}]}))
    assert deltas == [("content", '{"ok":')]
    # 同一块里既有 reasoning 又有 content：reasoning 在前，但仍分通道
    deltas, _ = state.consume(
        json.dumps(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"reasoning_content": "再想", "content": "true}"},
                        "finish_reason": "stop",
                    }
                ]
            }
        )
    )
    assert deltas == [("reasoning", "再想"), ("content", "true}")]
    assert state.content == '{"ok":true}'
    assert state.thinking == "先想再想"
    assert state.content_parts == ['{"ok":', "true}"]
    assert state.finish_reason == "stop"
    assert state.model == "m1"
    # reasoning 字段优先级：reasoning_content > reasoning > thinking
    state.consume(
        json.dumps(
            {"choices": [{"index": 0, "delta": {"reasoning": "R", "thinking": "T"}}]}
        )
    )
    assert state.thinking.endswith("R")
    state.consume(json.dumps({"choices": [{"index": 0, "delta": {"thinking": "T"}}]}))
    assert state.thinking.endswith("RT")


def test_accumulator_accepts_content_parts_and_message_fallback():
    state = OpenAIStreamAccumulator()
    deltas, _ = state.consume(
        json.dumps(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": [{"type": "text", "text": "A"}, {"type": "text", "text": "B"}]},
                    }
                ]
            }
        )
    )
    assert deltas == [("content", "AB")]
    deltas, _ = state.consume(
        json.dumps(
            {
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "C", "reasoning_content": "想"},
                    }
                ]
            }
        )
    )
    assert deltas == [("reasoning", "想"), ("content", "C")]
    # role-only chunk 不产生 delta
    assert state.consume(json.dumps({"choices": [{"index": 0, "delta": {"role": "assistant"}}]}))[0] == []
    assert state.content == "ABC"


def test_accumulator_usage_and_done():
    state = OpenAIStreamAccumulator()
    state.consume(json.dumps({"choices": [{"index": 0, "delta": {"content": "x"}}]}))
    assert state.usage is None
    state.consume(json.dumps({"choices": [], "usage": USAGE_FULL}))
    assert state.usage == USAGE_FULL
    # 后续没有 usage 的块不会把已有 usage 冲掉
    state.consume(json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}))
    assert state.usage == USAGE_FULL and state.finish_reason == "length"
    deltas, done = state.consume("[DONE]")
    assert deltas == [] and done is True and state.saw_done is True


def test_accumulator_raises_on_error_payloads_and_bad_json():
    state = OpenAIStreamAccumulator()
    with pytest.raises(SsePayloadError) as info:
        state.consume(json.dumps({"error": {"message": "rate limited", "type": "rate_limit"}}))
    assert "rate limited" in info.value.summary
    with pytest.raises(SsePayloadError) as info2:
        state.consume("upstream exploded", event="error")
    assert "upstream exploded" in info2.value.summary
    with pytest.raises(SsePayloadError) as info:
        state.consume("{not json")
    assert "不是合法 JSON" in info.value.message
    assert state.content == "" and state.thinking == ""  # 错误不污染正文/思考


def test_normalize_openai_stream_response_usage_and_clean_content():
    spec = get_provider("mimo")
    state = OpenAIStreamAccumulator()
    state.consume(
        json.dumps(
            {
                "model": MODEL,
                "choices": [{"index": 0, "delta": {"reasoning_content": "草稿：{\"bad\":1}"}}],
            }
        )
    )
    state.consume(
        json.dumps(
            {
                "model": MODEL,
                "choices": [{"index": 0, "delta": {"content": '{"translations":[]}'}}],
            }
        )
    )
    state.consume(
        json.dumps(
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": USAGE_FULL,
            }
        )
    )
    result = normalize_openai_stream_response(spec, state)
    assert result["content"] == '{"translations":[]}'
    assert result["thinking"] == '草稿：{"bad":1}'
    assert "草稿" not in result["content"]
    assert result["finish_reason"] == "stop"
    assert result["model"] == MODEL
    assert "note" not in result
    usage = result["usage"]
    assert usage["uncached_in"] == 60  # prompt 100 - cached 40
    assert usage["cache_read"] == 40
    assert usage["cache_write"] == 0
    assert usage["out"] == 50
    assert usage["reasoning"] == 30  # reasoning ⊆ out，不重复加
    assert usage["total"] == 150
    assert usage["precision"] == "exact"
    assert usage["source"] == "openai_compatible"


def test_normalize_openai_stream_response_reasoning_only_note_and_deepseek_cache_fields():
    spec = get_provider("mimo")
    state = OpenAIStreamAccumulator()
    state.consume(
        json.dumps(
            {
                "choices": [{"index": 0, "delta": {"reasoning_content": "{\"stub\":true}"}}],
            }
        )
    )
    state.consume(json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}))
    result = normalize_openai_stream_response(spec, state)
    assert result["content"] == "" and result["thinking"] == '{"stub":true}'
    assert "reasoning/thinking" in result["note"]
    assert "finish_reason=length" in result["note"]
    # 没有 usage → 全 0 + unknown（不估算）
    assert result["usage"]["total"] == 0 and result["usage"]["precision"] == "unknown"

    deepseek = get_provider("deepseek")
    state2 = OpenAIStreamAccumulator()
    state2.consume(
        json.dumps(
            {
                "choices": [],
                "usage": {
                    "prompt_cache_hit_tokens": 20,
                    "prompt_cache_miss_tokens": 5,
                    "completion_tokens": 7,
                    "completion_tokens_details": {"reasoning_tokens": 3},
                },
            }
        )
    )
    usage = normalize_openai_stream_response(deepseek, state2)["usage"]
    assert usage["cache_read"] == 20 and usage["uncached_in"] == 5 and usage["out"] == 7
    assert usage["reasoning"] == 3 and usage["precision"] == "exact"


# ---------------------------------------------------------------------------
# 3. payload / 能力声明
# ---------------------------------------------------------------------------
def test_supports_openai_sse_and_include_usage_matrix():
    for provider in (
        "mimo",
        "openai",
        "deepseek",
        "moonshot",
        "zhipu",
        "qwen",
        "google",
        "openai-compatible",
        "siliconflow",
        "openrouter",
        "custom",
    ):
        assert supports_openai_sse(provider) is True, provider
    for provider in ("ollama", "anthropic", "", None, "does-not-exist"):
        assert supports_openai_sse(provider) is False, provider
    for provider in ("mimo", "openai", "deepseek"):
        assert stream_uses_include_usage(provider) is True, provider
    for provider in ("moonshot", "qwen", "openai-compatible", "ollama", None):
        assert stream_uses_include_usage(provider) is False, provider


def test_payload_stream_flag_only_when_explicitly_requested():
    request = LlmChatRequest(
        messages=[ChatMessage(role="system", content="只输出 JSON"), ChatMessage(role="user", content="翻译")],
        format="json",
    )
    spec = get_provider("mimo")
    params = {"temperature": 0.3, "max_tokens": 64096, "stream": True}
    # 缺省 / profile.params.stream=true → 仍然非流式（旧行为保持）
    default_payload, endpoint = build_profile_openai_payload(
        spec=spec, model=MODEL, request=request, params=params, reasoning="on"
    )
    assert endpoint == "/chat/completions"
    assert default_payload["stream"] is False
    assert default_payload["thinking"] == {"type": "enabled"}
    assert default_payload["response_format"] == {"type": "json_object"}
    assert default_payload["max_tokens"] == 64096
    assert "stream_options" not in default_payload
    # 显式 stream=True → 真流式，其它参数原样保留
    stream_payload, _ = build_profile_openai_payload(
        spec=spec,
        model=MODEL,
        request=request,
        params={"temperature": 0.3, "max_tokens": 64096},
        reasoning="on",
        extra_body={"foo": "bar"},
        stream=True,
    )
    assert stream_payload["stream"] is True
    assert stream_payload["thinking"] == {"type": "enabled"}
    assert stream_payload["response_format"] == {"type": "json_object"}
    assert stream_payload["max_tokens"] == 64096
    assert stream_payload["temperature"] == 0.3
    assert stream_payload["foo"] == "bar"
    # build_profile_payload 分发：OpenAI 兼容生效；ollama 原生仍非流式（未实现原生流）
    via_factory, _ = build_profile_payload(
        spec, model=MODEL, request=request, params=params, reasoning="on", stream=True
    )
    assert via_factory["stream"] is True
    ollama_payload, _ = build_profile_payload(
        get_provider("ollama"),
        model="gemma4:E4B-Q6",
        request=LlmChatRequest(prompt="hi"),
        params={"timeout_s": 30},
        reasoning="off",
        stream=True,
    )
    assert ollama_payload["stream"] is False
    # 老构建函数：默认 False；显式 True
    legacy, _ = build_openai_payload(LlmChatRequest(prompt="hi"), model="m", temperature=0.2)
    assert legacy["stream"] is False
    legacy_stream, _ = build_openai_payload(
        LlmChatRequest(prompt="hi"), model="m", temperature=0.2, stream=True
    )
    assert legacy_stream["stream"] is True
    # 请求模型新增字段默认 False（旧调用零变化）
    assert LlmChatRequest(prompt="hi").stream is False
    assert LlmChatRequest(prompt="hi", stream=True).stream is True


# ---------------------------------------------------------------------------
# 4. chat_stream：mock SSE 端到端
# ---------------------------------------------------------------------------
def test_chat_stream_reasoning_then_content_separated(tmp_path):
    usage = dict(USAGE_FULL)
    raw = b"".join(
        [
            reasoning_chunk("先看原文。"),
            content_chunk('{"translations":[{"i":0,'),
            reasoning_chunk("再检查。"),
            content_chunk('"text":"你好"}]}'),
            finish_chunk("stop"),
            usage_chunk(usage),
            DONE,
        ]
    )
    chunks = [raw[i : i + 7] for i in range(0, len(raw), 7)]  # 7 字节切片：跨 chunk 缓冲
    svc, profile, transport, db = build_service(tmp_path, lambda request: sse_response(chunks))
    request = make_request(profile.id)
    events: list[tuple[str, str]] = []

    result = run(svc.chat_stream(request, on_delta=lambda kind, text: events.append((kind, text))))

    payload = transport.last_json
    assert payload["stream"] is True
    assert payload["stream_options"] == {"include_usage": True}
    assert payload["thinking"] == {"type": "enabled"}
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["max_tokens"] == 512
    assert payload["temperature"] == 0.5
    assert len(payload["messages"]) == 2 and payload["messages"][0]["role"] == "system"
    assert transport.requests[0].headers.get("accept") == "text/event-stream"

    assert result["ok"] is True
    assert result["content"] == '{"translations":[{"i":0,"text":"你好"}]}'
    assert result["thinking"] == "先看原文。再检查。"
    assert "先看原文" not in result["content"] and "再检查" not in result["content"]
    assert json.loads(result["content"]) == {"translations": [{"i": 0, "text": "你好"}]}
    assert result["finish_reason"] == "stop"
    assert result["model"] == MODEL
    assert result["streamed"] is True
    assert result["stream_fallback"] is None
    assert result["thinking_len"] == len("先看原文。再检查。")
    assert result["content_len"] == len(result["content"])
    assert result["reasoning"] == "on" and result["reasoning_effort"] == "on"
    assert result["profile_id"] == profile.id
    assert result["provider"] == "mimo"
    assert result["endpoint"] == "/chat/completions"
    assert isinstance(result["latency_ms"], float) and result["latency_ms"] >= 0
    assert result["stream_events"] == 6  # 4 个 delta + finish + usage（[DONE] 不计）
    assert result["delta_events"] == 6  # 4 个 reasoning/content 增量 + finish + usage
    assert result["first_reasoning_ms"] is not None and result["first_content_ms"] is not None
    usage_out = result["usage"]
    assert usage_out == result["usage_buckets"]
    assert usage_out["uncached_in"] == 60 and usage_out["cache_read"] == 40
    assert usage_out["out"] == 50 and usage_out["reasoning"] == 30 and usage_out["total"] == 150
    assert usage_out["precision"] == "exact"
    assert "note" not in result

    kinds = [kind for kind, _ in events]
    # 思考与正文增量严格分开（顺序：reasoning, content, reasoning, content, finish, usage）
    assert kinds == ["reasoning", "content", "reasoning", "content", "finish", "usage"]
    assert "".join(text for kind, text in events if kind == "reasoning") == result["thinking"]
    assert "".join(text for kind, text in events if kind == "content") == result["content"]
    assert events[-2] == ("finish", "stop")
    usage_event = json.loads(events[-1][1])
    assert usage_event["total"] == 150 and usage_event["precision"] == "exact"

    rows = db.usage_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["run_id"] == "ar_stream_test" and row["page_id"] == "fid_page_1"
    assert row["profile_id"] == profile.id and row["provider"] == "mimo" and row["model"] == MODEL
    assert row["kind"] == "translate" and row["ok"] == 1 and row["error_code"] is None
    assert row["tok_uncached_in"] == 60 and row["tok_cache_read"] == 40
    assert row["tok_out"] == 50 and row["tok_reasoning"] == 30 and row["tok_total"] == 150
    assert row["precision"] == "exact" and row["reasoning_effort"] == "on"


def test_chat_stream_pure_content_without_reasoning(tmp_path):
    raw = b"".join(
        [
            content_chunk('{"ok":'),
            content_chunk("true}"),
            finish_chunk("stop", usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}),
            DONE,
        ]
    )
    svc, profile, transport, db = build_service(tmp_path, lambda request: sse_response([raw]), provider="openai-compatible", base_url="http://gw.mock/v1")
    request = make_request(profile.id, model="gw-model", reasoning="off")
    events: list[tuple[str, str]] = []
    result = run(svc.chat_stream(request, on_delta=lambda kind, text: events.append((kind, text))))
    payload = transport.last_json
    assert payload["stream"] is True
    assert "stream_options" not in payload  # 未知 OpenAI 兼容网关不强行附 include_usage
    assert payload["stream"] is True
    assert result["content"] == '{"ok":true}'
    assert result["thinking"] == "" and result["thinking_len"] == 0
    assert result["streamed"] is True
    assert result["finish_reason"] == "stop"
    assert result["usage"]["uncached_in"] == 10 and result["usage"]["out"] == 5
    assert [kind for kind, _ in events] == ["content", "content", "finish", "usage"]
    assert len(db.usage_rows()) == 1 and db.usage_rows()[0]["ok"] == 1


# ---------------------------------------------------------------------------
# 4b. DeepSeek profile + stream + reasoning（Round18：profile 新默认不发送 temp/max_tokens）
# ---------------------------------------------------------------------------
def test_chat_stream_deepseek_profile_reasoning_on_sends_thinking_and_separates_channels(tmp_path):
    raw = b"".join(
        [
            reasoning_chunk("先想一下。", model="deepseek-v4-pro"),
            content_chunk("2", model="deepseek-v4-pro"),
            finish_chunk("stop", model="deepseek-v4-pro"),
            usage_chunk(USAGE_FULL, model="deepseek-v4-pro"),
            DONE,
        ]
    )
    # profile 不传 params + 请求不传 num_predict → temperature / max_tokens 都不应发送（模型默认）
    svc, profile, transport, db = build_service(
        tmp_path,
        lambda request: sse_response([raw]),
        provider="deepseek",
        base_url="https://api.deepseek.com",
        params={},
    )
    request = make_request(
        profile.id,
        model="deepseek-v4-pro",
        reasoning="high",
        num_predict=None,
        format=None,
    )
    events: list[tuple[str, str]] = []
    result = run(svc.chat_stream(request, on_delta=lambda kind, text: events.append((kind, text))))

    payload = transport.last_json
    assert payload["model"] == "deepseek-v4-pro"
    assert payload["stream"] is True
    assert payload["stream_options"] == {"include_usage": True}
    # 思考：DeepSeek reasoning≠off → thinking.enabled + reasoning_effort
    assert payload["thinking"] == {"type": "enabled"}
    assert payload["reasoning_effort"] == "high"
    # Round18 新默认：profile 未显式设置、请求未覆盖 → 不发送 temperature / max_tokens / top_p
    assert "temperature" not in payload
    assert "max_tokens" not in payload
    assert "top_p" not in payload
    # 流式：SSE reasoning 与 content 严格分通道 + on_delta 回调 + 完整返回
    assert result["streamed"] is True and result["stream_fallback"] is None
    assert result["thinking"] == "先想一下。"
    assert result["content"] == "2"
    assert result["finish_reason"] == "stop"
    assert result["reasoning"] == "high" and result["profile_id"] == profile.id
    assert result["provider"] == "deepseek"
    assert [kind for kind, _ in events] == ["reasoning", "content", "finish", "usage"]
    assert "".join(text for kind, text in events if kind == "reasoning") == "先想一下。"
    assert "".join(text for kind, text in events if kind == "content") == "2"
    assert result["usage"]["out"] == 50 and result["usage"]["reasoning"] == 30
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["provider"] == "deepseek"
    assert rows[0]["reasoning_effort"] == "high" and rows[0]["ok"] == 1
    assert rows[0]["run_id"] == "ar_stream_test" and rows[0]["page_id"] == "fid_page_1"


def test_chat_stream_deepseek_profile_reasoning_off_sends_thinking_disabled(tmp_path):
    raw = b"".join(
        [
            content_chunk('{"ok":true}', model="deepseek-v4-pro"),
            finish_chunk("stop", model="deepseek-v4-pro"),
            DONE,
        ]
    )
    svc, profile, transport, db = build_service(
        tmp_path,
        lambda request: sse_response([raw]),
        provider="deepseek",
        base_url="https://api.deepseek.com",
        params={},
    )
    request = make_request(
        profile.id,
        model="deepseek-v4-pro",
        reasoning="off",
        num_predict=None,
        format=None,
    )
    events: list[tuple[str, str]] = []
    result = run(svc.chat_stream(request, on_delta=lambda kind, text: events.append((kind, text))))

    payload = transport.last_json
    assert payload["stream"] is True
    assert payload["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in payload
    assert "temperature" not in payload and "max_tokens" not in payload
    assert result["streamed"] is True
    assert result["thinking"] == "" and result["content"] == '{"ok":true}'
    assert [kind for kind, _ in events] == ["content", "finish", "usage"]
    assert len(db.usage_rows()) == 1 and db.usage_rows()[0]["ok"] == 1


def test_chat_stream_finish_reason_without_done_is_complete(tmp_path):
    raw = b"".join([content_chunk('{"a":1}'), finish_chunk("stop")])  # EOF：既无 [DONE]，但有 finish_reason
    svc, profile, _transport, db = build_service(tmp_path, lambda request: sse_response([raw]))
    result = run(svc.chat_stream(make_request(profile.id), on_delta=None))
    assert result["content"] == '{"a":1}' and result["finish_reason"] == "stop"
    assert result["streamed"] is True
    assert result["usage"]["precision"] == "unknown"  # 没 usage → 不估算
    assert len(db.usage_rows()) == 1 and db.usage_rows()[0]["ok"] == 1


def test_chat_stream_multiline_data_and_crlf_and_keepalive(tmp_path):
    raw = (
        b": ping\r\n\r\n"
        b'event: message\r\ndata: {"model":"mimo-v2.6-flash",\r\n'
        b'data: "choices":[{"index":0,"delta":{"content":"A"}}]}\r\n\r\n'
        b'data: {"choices":[{"index":0,"delta":{"content":"B"},"finish_reason":"stop"}]}\r\n\r\n'
        b"data: [DONE]\r\n\r\n"
    )
    chunks = [raw[i : i + 5] for i in range(0, len(raw), 5)]
    svc, profile, _transport, _db = build_service(tmp_path, lambda request: sse_response(chunks))
    result = run(svc.chat_stream(make_request(profile.id)))
    assert result["content"] == "AB"
    assert result["streamed"] is True and result["finish_reason"] == "stop"


def test_chat_stream_incomplete_stream_raises_and_records_failure(tmp_path):
    raw = b"".join([reasoning_chunk("想"), content_chunk('{"partial":')])  # 断流：无 finish_reason、无 [DONE]
    svc, profile, transport, db = build_service(tmp_path, lambda request: sse_response([raw]))
    events: list[tuple[str, str]] = []
    with pytest.raises(ApiError) as info:
        run(svc.chat_stream(make_request(profile.id), on_delta=lambda kind, text: events.append((kind, text))))
    error = info.value
    assert error.code == "LLM_STREAM_INCOMPLETE"
    assert error.status_code == 502
    assert "完成前结束" in error.message
    assert error.extra.get("content_chars") == len('{"partial":')
    assert error.extra.get("thinking_chars") == 1
    # 不自动重发（费用）：只请求了一次
    assert len(transport.requests) == 1
    assert [kind for kind, _ in events] == ["reasoning", "content", "error"]
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 0 and rows[0]["error_code"] == "LLM_STREAM_INCOMPLETE"


def test_chat_stream_http_500_reports_summary_redacts_secret_no_fallback(tmp_path):
    def handler(request):
        return httpx.Response(
            500,
            json={"error": {"message": "upstream boom sk-supersecret123456 Bearer abc.def", "type": "api_error"}},
        )

    svc, profile, transport, db = build_service(tmp_path, handler)
    events: list[tuple[str, str]] = []
    with pytest.raises(ApiError) as info:
        run(svc.chat_stream(make_request(profile.id), on_delta=lambda kind, text: events.append((kind, text))))
    error = info.value
    assert error.code == "LLM_UPSTREAM_ERROR" and error.status_code == 502
    assert "HTTP 500" in error.message and MODEL in error.message and "upstream boom" in error.message
    assert "sk-supersecret123456" not in error.message and "abc.def" not in error.message
    assert error.extra.get("upstream_status") == 500
    assert len(transport.requests) == 1  # 5xx 不重试（避免重复计费）
    assert [kind for kind, _ in events] == ["error"]
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 0 and rows[0]["error_code"] == "LLM_UPSTREAM_ERROR"


def test_chat_stream_in_stream_error_event(tmp_path):
    raw = b"".join(
        [
            content_chunk("partial"),
            sse({"error": {"message": "rate limit exceeded", "type": "rate_limit"}}),
            DONE,
        ]
    )
    svc, profile, transport, db = build_service(tmp_path, lambda request: sse_response([raw]))
    events: list[tuple[str, str]] = []
    with pytest.raises(ApiError) as info:
        run(svc.chat_stream(make_request(profile.id), on_delta=lambda kind, text: events.append((kind, text))))
    error = info.value
    assert error.code == "LLM_STREAM_ERROR" and error.status_code == 502
    assert "rate limit exceeded" in error.message and "流式" in error.message
    assert len(transport.requests) == 1  # 已收到 delta 后不重试/不回退（避免重复计费）
    assert [kind for kind, _ in events] == ["content", "error"]
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 0 and rows[0]["error_code"] == "LLM_STREAM_ERROR"


def test_chat_stream_event_error_and_malformed_json(tmp_path):
    # event: error（data 不是 JSON）也要识别为流内错误
    svc, profile, _transport, _db = build_service(
        tmp_path, lambda request: sse_response([b"event: error\ndata: upstream exploded\n\n"])
    )
    with pytest.raises(ApiError) as info:
        run(svc.chat_stream(make_request(profile.id)))
    assert info.value.code == "LLM_STREAM_ERROR" and "upstream exploded" in info.value.message
    # 非法 JSON 的 data 行：明确报错，不静默跳过
    svc2, profile2, _transport2, _db2 = build_service(
        tmp_path / "b", lambda request: sse_response([content_chunk("x"), b"data: {not json}\n\n"])
    )
    with pytest.raises(ApiError) as info2:
        run(svc2.chat_stream(make_request(profile2.id)))
    assert info2.value.code == "LLM_STREAM_ERROR" and "不是合法 JSON" in info2.value.message


def test_chat_stream_decoder_oversized_line_maps_to_stream_error(tmp_path, monkeypatch):
    from moeflow_client.llm import service as service_module

    def boom(self, chunk):
        raise ValueError("SSE 单行过大（>4000000 字符）")

    monkeypatch.setattr(service_module.SseDecoder, "feed", boom)
    svc, profile, _transport, db = build_service(
        tmp_path, lambda request: sse_response([content_chunk("x"), finish_chunk("stop"), DONE])
    )
    with pytest.raises(ApiError) as info:
        run(svc.chat_stream(make_request(profile.id)))
    assert info.value.code == "LLM_STREAM_ERROR" and "解析失败" in info.value.message
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 0 and rows[0]["error_code"] == "LLM_STREAM_ERROR"


def test_chat_stream_idle_timeout(tmp_path):
    svc, profile, transport, db = build_service(
        tmp_path, lambda request: sse_response([reasoning_chunk("想"), content_chunk("半")], hold_after=True)
    )
    events: list[tuple[str, str]] = []
    with pytest.raises(ApiError) as info:
        run(
            svc.chat_stream(
                make_request(profile.id, timeout_s=0.25),
                on_delta=lambda kind, text: events.append((kind, text)),
            )
        )
    error = info.value
    assert error.code == "LLM_TIMEOUT" and error.status_code == 504
    assert error.extra.get("timeout_kind") == "idle"
    assert "空闲超时" in error.message and "已收正文 1 字符" in error.message
    assert [kind for kind, _ in events] == ["reasoning", "content", "error"]
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 0 and rows[0]["error_code"] == "LLM_TIMEOUT"
    assert len(transport.requests) == 1


def test_chat_stream_first_content_timeout(tmp_path):
    svc, profile, _transport, db = build_service(
        tmp_path,
        lambda request: sse_response([reasoning_chunk("想很久"), reasoning_chunk("还在想")], hold_after=True),
    )
    with pytest.raises(ApiError) as info:
        run(
            svc.chat_stream(
                make_request(profile.id, timeout_s=5),
                first_content_timeout_s=0.3,
            )
        )
    error = info.value
    assert error.code == "LLM_TIMEOUT"
    assert error.extra.get("timeout_kind") == "first_content"
    assert "首个正文超时" in error.message and "思考 6 字符" in error.message
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["error_code"] == "LLM_TIMEOUT"


def test_chat_stream_max_duration_timeout(tmp_path):
    svc, profile, _transport, _db = build_service(
        tmp_path,
        lambda request: sse_response(
            [reasoning_chunk("a"), reasoning_chunk("b"), reasoning_chunk("c"), reasoning_chunk("d")],
            delay=0.08,
            hold_after=True,
        ),
    )
    with pytest.raises(ApiError) as info:
        run(svc.chat_stream(make_request(profile.id, timeout_s=5), max_duration_s=0.15))
    error = info.value
    assert error.code == "LLM_TIMEOUT" and error.extra.get("timeout_kind") == "total"
    assert "总时长" in error.message


def test_chat_stream_transport_errors_before_and_during_stream(tmp_path):
    # 连接前失败 → LLM_UNREACHABLE
    def connect_error(request):
        raise httpx.ConnectError("connection refused")

    svc, profile, _transport, db = build_service(tmp_path / "a", connect_error)
    with pytest.raises(ApiError) as info:
        run(svc.chat_stream(make_request(profile.id)))
    assert info.value.code == "LLM_UNREACHABLE" and info.value.status_code == 502
    assert len(db.usage_rows()) == 1 and db.usage_rows()[0]["error_code"] == "LLM_UNREACHABLE"

    # 读流中途 TransportError → LLM_STREAM_ERROR（带已收字符数）
    svc2, profile2, _transport2, db2 = build_service(
        tmp_path / "b",
        lambda request: sse_response(
            [content_chunk("abc"), httpx.ReadError("connection reset by peer")]
        ),
    )
    with pytest.raises(ApiError) as info2:
        run(svc2.chat_stream(make_request(profile2.id)))
    assert info2.value.code == "LLM_STREAM_ERROR" and info2.value.status_code == 502
    assert "流式响应中断" in info2.value.message
    assert info2.value.extra.get("content_chars") == 3
    rows = db2.usage_rows()
    assert len(rows) == 1 and rows[0]["error_code"] == "LLM_STREAM_ERROR"


def test_chat_stream_should_cancel_closes_stream_and_records_cancelled(tmp_path):
    svc, profile, transport, db = build_service(
        tmp_path,
        lambda request: sse_response(
            [content_chunk("a"), content_chunk("b"), content_chunk("c"), finish_chunk("stop"), DONE],
            delay=0.02,
        ),
    )
    state = {"cancel": False}
    seen: list[str] = []

    def on_delta(kind, text):
        if kind == "content":
            seen.append(text)
            state["cancel"] = True  # 收到第一个正文 delta 后要求取消

    with pytest.raises(LlmStreamAborted):
        run(svc.chat_stream(make_request(profile.id), on_delta=on_delta, should_cancel=lambda: state["cancel"]))
    assert seen == ["a"]  # 立刻停：后续 b/c/finish 不再回调
    assert len(transport.requests) == 1
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 0 and rows[0]["error_code"] == "LLM_CANCELLED"


def test_chat_stream_on_delta_raising_abort_sentinel_cancels(tmp_path):
    svc, profile, _transport, db = build_service(
        tmp_path,
        lambda request: sse_response([content_chunk("a"), content_chunk("b"), finish_chunk("stop"), DONE]),
    )

    def on_delta(kind, text):
        if kind == "content":
            raise LlmStreamAborted("user cancelled")

    with pytest.raises(LlmStreamAborted):
        run(svc.chat_stream(make_request(profile.id), on_delta=on_delta))
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["error_code"] == "LLM_CANCELLED"


def test_chat_stream_pre_cancelled_sends_nothing_and_records_nothing(tmp_path):
    svc, profile, transport, db = build_service(
        tmp_path, lambda request: sse_response([content_chunk("x"), finish_chunk("stop"), DONE])
    )
    with pytest.raises(LlmStreamAborted):
        run(svc.chat_stream(make_request(profile.id), should_cancel=lambda: True))
    assert transport.requests == []
    assert db.usage_rows() == []


def test_chat_stream_callback_exception_is_swallowed_and_async_callback_supported(tmp_path):
    raw = b"".join([content_chunk('{"ok":'), content_chunk("true}"), finish_chunk("stop"), DONE])
    svc, profile, _transport, db = build_service(tmp_path, lambda request: sse_response([raw]))
    seen: list[tuple[str, str]] = []

    def sync_bad_callback(kind, text):
        seen.append((kind, text))
        if kind == "content":
            raise RuntimeError("progress writer exploded")

    result = run(svc.chat_stream(make_request(profile.id), on_delta=sync_bad_callback))
    assert result["content"] == '{"ok":true}' and result["streamed"] is True
    assert [kind for kind, _ in seen] == ["content", "content", "finish", "usage"]
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 1  # 回调异常不影响请求/用量

    # async 回调
    svc2, profile2, _transport2, _db2 = build_service(tmp_path / "async", lambda request: sse_response([raw]))
    async_seen: list[tuple[str, str]] = []

    async def async_callback(kind, text):
        await asyncio.sleep(0)
        async_seen.append((kind, text))

    result2 = run(svc2.chat_stream(make_request(profile2.id), on_delta=async_callback))
    assert result2["content"] == '{"ok":true}'
    assert "".join(text for kind, text in async_seen if kind == "content") == '{"ok":true}'


def test_chat_stream_task_cancelled_records_cancelled(tmp_path):
    svc, profile, _transport, db = build_service(
        tmp_path,
        lambda request: sse_response([content_chunk("a"), content_chunk("b"), content_chunk("c")], delay=0.05, hold_after=True),
    )

    async def main():
        got_first = asyncio.Event()

        def on_delta(kind, text):
            if kind == "content":
                got_first.set()

        task = asyncio.create_task(svc.chat_stream(make_request(profile.id), on_delta=on_delta))
        await asyncio.wait_for(got_first.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(main())
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 0 and rows[0]["error_code"] == "LLM_CANCELLED"


# ---------------------------------------------------------------------------
# 5. 回退 / 兼容
# ---------------------------------------------------------------------------
def test_chat_stream_removes_stream_options_on_400_and_retries(tmp_path):
    seen_stream_options: list[bool] = []

    def handler(request):
        body = json.loads(request.read() or b"{}")
        seen_stream_options.append("stream_options" in body)
        if "stream_options" in body:
            return httpx.Response(400, json={"error": {"message": "unknown field: stream_options"}})
        return sse_response(
            [content_chunk('{"ok":true}'), finish_chunk("stop", usage=USAGE_FULL), DONE]
        )

    svc, profile, transport, db = build_service(tmp_path, handler)
    result = run(svc.chat_stream(make_request(profile.id)))
    assert seen_stream_options == [True, False]
    assert len(transport.requests) == 2
    assert transport.last_json["stream"] is True
    assert "stream_options" not in transport.last_json
    assert transport.last_json["thinking"] == {"type": "enabled"}
    assert transport.last_json["response_format"] == {"type": "json_object"}
    assert result["streamed"] is True
    assert result["content"] == '{"ok":true}'
    assert result["fallback_retry"] == "removed_stream_options"
    assert result["usage"]["total"] == 150
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 1  # 只记最终成功一次


def test_chat_stream_400_falls_back_to_nonstream_once(tmp_path):
    bodies: list[dict] = []

    def handler(request):
        body = json.loads(request.read() or b"{}")
        bodies.append(body)
        if body.get("stream"):
            return httpx.Response(400, json={"error": {"message": "stream is not supported"}})
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": '{"ok":true}'}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            },
        )

    svc, profile, transport, db = build_service(tmp_path, handler)
    events: list[tuple[str, str]] = []
    result = run(svc.chat_stream(make_request(profile.id), on_delta=lambda kind, text: events.append((kind, text))))
    # 第一次：带 stream_options 的流式；去 options 后仍 400（handler 看 stream 为真）；再回退非流式
    assert [bool(body.get("stream")) for body in bodies] == [True, True, False]
    assert "stream_options" in bodies[0] and "stream_options" not in bodies[1]
    assert len(transport.requests) == 3
    assert result["ok"] is True
    assert result["streamed"] is False
    assert result["stream_fallback"] == "stream_http_400"
    assert result["content"] == '{"ok":true}'
    assert result["thinking"] == "" and result["usage"]["total"] == 18
    assert result["usage_buckets"] == result["usage"]
    assert result["fallback_retry"] == "removed_stream_options"
    assert [kind for kind, _ in events] == ["fallback", "finish", "usage"]
    assert events[0][1] == "stream_http_400"
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 1  # 只记最终成功一次
    assert rows[0]["tok_total"] == 18


def test_chat_stream_upstream_ignores_stream_returns_json(tmp_path):
    def handler(request):
        body = json.loads(request.read() or b"{}")
        assert body["stream"] is True
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": '{"ok":true}', "reasoning_content": "想"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": USAGE_FULL,
            },
        )

    svc, profile, transport, db = build_service(tmp_path, handler)
    events: list[tuple[str, str]] = []
    result = run(svc.chat_stream(make_request(profile.id), on_delta=lambda kind, text: events.append((kind, text))))
    assert len(transport.requests) == 1
    assert result["streamed"] is False
    assert result["stream_fallback"] == "upstream_ignored_stream"
    assert result["content"] == '{"ok":true}' and result["thinking"] == "想"
    assert result["usage"]["total"] == 150 and result["usage"]["reasoning"] == 30
    assert [kind for kind, _ in events] == ["fallback", "finish", "usage"]
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 1 and rows[0]["tok_total"] == 150


def test_chat_stream_non_sse_provider_falls_back_nonstream(tmp_path):
    def handler(request):
        assert request.url.path == "/api/generate"
        body = json.loads(request.read() or b"{}")
        assert body.get("stream") is False  # ollama 原生流未实现：不谎称流式
        return httpx.Response(
            200,
            json={
                "model": "gemma4:E4B-Q6",
                "response": "本地回复",
                "thinking": "",
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 17,
                "eval_count": 13,
            },
        )

    svc, profile, transport, db = build_service(
        tmp_path,
        handler,
        provider="ollama",
        base_url="http://ollama.test:11434",
        params={"temperature": 0.5, "max_tokens": 512, "timeout_s": 30},
        api_key=None,
    )
    events: list[tuple[str, str]] = []
    request = LlmChatRequest(
        profile_id=profile.id,
        model="gemma4:E4B-Q6",
        prompt="hi",
        reasoning="off",
        timeout_s=30,
        usage_kind="translate",
        run_id="ar_stream_test",
        page_id="fid_page_1",
    )
    result = run(svc.chat_stream(request, on_delta=lambda kind, text: events.append((kind, text))))
    assert len(transport.requests) == 1
    assert result["ok"] is True and result["content"] == "本地回复"
    assert result["streamed"] is False
    assert result["stream_fallback"] == "provider_not_sse"
    assert result["thinking_len"] == 0 and result["content_len"] == len("本地回复")
    assert result["finish_reason"] == "stop"  # done_reason 归一
    assert result["usage_buckets"]["uncached_in"] == 17 and result["usage_buckets"]["out"] == 13
    assert [kind for kind, _ in events] == ["fallback", "finish", "usage"]
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 1


def test_chat_stream_anthropic_provider_falls_back_nonstream(tmp_path):
    def handler(request):
        assert request.url.path == "/v1/messages"
        body = json.loads(request.read() or b"{}")
        assert body.get("stream") is False
        return httpx.Response(
            200,
            json={
                "model": "claude-sonnet-5-6",
                "content": [{"type": "thinking", "thinking": "想"}, {"type": "text", "text": "Claude 回复"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cache_read_input_tokens": 2,
                    "cache_creation_input_tokens": 1,
                },
            },
        )

    svc, profile, _transport, db = build_service(
        tmp_path,
        handler,
        provider="anthropic",
        base_url="http://anthropic.mock",
        params={"max_tokens": 512, "timeout_s": 30},
    )
    request = LlmChatRequest(
        profile_id=profile.id,
        model="claude-sonnet-5-6",
        prompt="hi",
        reasoning="off",
        timeout_s=30,
        usage_kind="translate",
        run_id="ar_stream_test",
        page_id="fid_page_1",
    )
    result = run(svc.chat_stream(request))
    assert result["ok"] is True and result["content"] == "Claude 回复"
    assert result["thinking"] == "想"
    assert result["streamed"] is False and result["stream_fallback"] == "provider_not_sse"
    assert result["finish_reason"] == "end_turn"
    assert result["usage"]["uncached_in"] == 10 and result["usage"]["cache_read"] == 2
    assert result["usage"]["cache_write"] == 1 and result["usage"]["out"] == 5
    assert len(db.usage_rows()) == 1 and db.usage_rows()[0]["ok"] == 1


def test_chat_stream_401_does_not_fall_back(tmp_path):
    def handler(request):
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    svc, profile, transport, db = build_service(tmp_path, handler)
    with pytest.raises(ApiError) as info:
        run(svc.chat_stream(make_request(profile.id)))
    assert info.value.code == "LLM_UPSTREAM_ERROR" and info.value.extra.get("upstream_status") == 401
    assert "鉴权失败" in info.value.message
    assert len(transport.requests) == 1  # 401 不回退/不重试
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 0


def test_chat_stream_stream_false_and_extra_body_stream_override(tmp_path):
    # profile.extra_body 带 stream:false / stream_options — 显式 chat_stream 仍必须发 stream:true
    bodies: list[dict] = []

    def handler(request):
        body = json.loads(request.read() or b"{}")
        bodies.append(body)
        if body.get("stream"):
            return sse_response([content_chunk("ok"), finish_chunk("stop", usage=USAGE_FULL), DONE])
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"index": 0, "message": {"content": "nonstream"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    svc, profile, _transport, db = build_service(
        tmp_path, handler, extra_body={"stream": False, "stream_options": {"include_usage": False}}
    )
    result = run(svc.chat_stream(make_request(profile.id)))
    assert bodies[0]["stream"] is True  # 显式流式压过 extra_body 的 stream:false
    assert result["streamed"] is True and result["content"] == "ok"
    assert len(db.usage_rows()) == 1

    # stream=False：直接非流式（caller_disabled），不再发 SSE 请求
    svc2, profile2, _transport2, db2 = build_service(tmp_path / "b", handler, extra_body={"stream": False})
    events: list[tuple[str, str]] = []
    result2 = run(
        svc2.chat_stream(
            make_request(profile2.id, timeout_s=30),
            stream=False,
            on_delta=lambda kind, text: events.append((kind, text)),
        )
    )
    assert bodies[-1]["stream"] is False
    assert result2["streamed"] is False and result2["stream_fallback"] == "caller_disabled"
    assert result2["content"] == "nonstream"
    assert [kind for kind, _ in events] == ["fallback", "finish", "usage"]
    assert len(db2.usage_rows()) == 1 and db2.usage_rows()[0]["ok"] == 1


def test_chat_default_nonstream_unaffected_by_profile_stream_true(tmp_path):
    def handler(request):
        body = json.loads(request.read() or b"{}")
        assert body["stream"] is False  # profile.params.stream=true 不驱动旧 chat()
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [{"index": 0, "message": {"content": "旧路径"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            },
        )

    svc, profile, _transport, db = build_service(
        tmp_path, handler, params={"temperature": 0.5, "max_tokens": 4096, "timeout_s": 30, "stream": True}
    )
    result = run(svc.chat(make_request(profile.id)))
    assert result["ok"] is True and result["content"] == "旧路径"
    assert "streamed" not in result  # 旧 chat() 返回字段不增不减（仅 usage 埋点照旧）
    assert len(db.usage_rows()) == 1 and db.usage_rows()[0]["ok"] == 1


def test_chat_request_stream_flag_and_chat_stream_kwarg_go_streaming(tmp_path):
    def handler(request):
        body = json.loads(request.read() or b"{}")
        assert body["stream"] is True
        return sse_response([reasoning_chunk("想"), content_chunk('{"ok":true}'), finish_chunk("stop", usage=USAGE_FULL), DONE])

    # (a) LlmChatRequest(stream=True) → chat() 走流式
    svc, profile, _transport, db = build_service(tmp_path / "a", handler)
    events: list[tuple[str, str]] = []
    result = run(
        svc.chat(make_request(profile.id, stream=True), on_delta=lambda kind, text: events.append((kind, text)))
    )
    assert result["streamed"] is True and result["content"] == '{"ok":true}'
    assert result["thinking"] == "想"
    assert len(db.usage_rows()) == 1 and db.usage_rows()[0]["ok"] == 1
    assert events[-1][0] == "usage"
    # (b) chat(..., stream=True) 等价
    svc2, profile2, _transport2, db2 = build_service(tmp_path / "b", handler)
    result2 = run(svc2.chat(make_request(profile2.id), stream=True))
    assert result2["streamed"] is True and result2["content"] == '{"ok":true}'
    assert len(db2.usage_rows()) == 1


def test_legacy_openai_config_streams(tmp_path):
    def handler(request):
        body = json.loads(request.read() or b"{}")
        assert body["stream"] is True
        assert body["stream_options"] == {"include_usage": True}
        return sse_response([content_chunk("legacy-ok"), finish_chunk("stop", usage=USAGE_FULL), DONE])

    transport = MockUpstream(handler)
    db = FakeDB()
    cfg = LlmConfig(
        provider="openai",
        base_url="http://legacy.mock/v1",
        model="gpt-x",
        temperature=0.2,
        think=False,
        timeout_s=30,
        api_key="sk-legacy-0000",
    )
    svc = LlmService(tmp_path, transport=transport, config=cfg, secrets=FileSecretStore(tmp_path), db=db)
    events: list[tuple[str, str]] = []
    request = LlmChatRequest(
        prompt="hi",
        usage_kind="translate",
        run_id="ar_legacy",
        page_id="fid_legacy",
        timeout_s=30,
        format="json",
    )
    result = run(svc.chat_stream(request, on_delta=lambda kind, text: events.append((kind, text))))
    assert result["ok"] is True and result["content"] == "legacy-ok"
    assert result["streamed"] is True and result["stream_fallback"] is None
    assert result["provider"] == "openai" and result["endpoint"] == "/v1/chat/completions"
    assert result["usage"]["total_tokens"] == 150  # legacy 口径：usage=原始上游 usage
    assert result["usage_buckets"]["total"] == 150 and result["usage_buckets"]["reasoning"] == 30
    assert result["stream_events"] == 2 and result["delta_events"] == 3
    assert [kind for kind, _ in events] == ["content", "finish", "usage"]
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["profile_id"] == "legacy" and rows[0]["ok"] == 1
    assert rows[0]["run_id"] == "ar_legacy" and rows[0]["page_id"] == "fid_legacy"
    assert rows[0]["reasoning_effort"] == "off"


def test_legacy_ollama_config_stream_falls_back(tmp_path):
    def handler(request):
        body = json.loads(request.read() or b"{}")
        assert body["stream"] is False
        return httpx.Response(
            200,
            json={
                "model": "gemma4:E4B-Q6",
                "response": "legacy ollama",
                "thinking": "",
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 4,
                "eval_count": 3,
            },
        )

    transport = MockUpstream(handler)
    db = FakeDB()
    cfg = LlmConfig(
        provider="ollama",
        base_url="http://ollama.test:11434",
        model="gemma4:E4B-Q6",
        temperature=0.2,
        think=False,
        timeout_s=30,
    )
    svc = LlmService(tmp_path, transport=transport, config=cfg, secrets=FileSecretStore(tmp_path), db=db)
    result = run(svc.chat_stream(LlmChatRequest(prompt="hi", timeout_s=30, usage_kind="other")))
    assert result["ok"] is True and result["content"] == "legacy ollama"
    assert result["streamed"] is False and result["stream_fallback"] == "provider_not_sse"
    assert result["usage_buckets"]["uncached_in"] == 4 and result["usage_buckets"]["out"] == 3
    assert len(db.usage_rows()) == 1 and db.usage_rows()[0]["profile_id"] == "legacy"


# ---------------------------------------------------------------------------
# task-70：消耗记录 image_count —— 流式 / 回退 / 失败 / 取消都写本次传入图片数
# ---------------------------------------------------------------------------
IMAGES_2 = ["data:image/png;base64,AAAA", "data:image/png;base64,BBBB"]


def test_stream_records_image_count_multimodal_and_text(tmp_path):
    raw = b"".join([content_chunk('{"ok":true}'), finish_chunk("stop", usage=USAGE_FULL), DONE])
    svc, profile, transport, db = build_service(tmp_path, lambda request: sse_response([raw]))

    result = run(svc.chat_stream(make_request(profile.id, images=IMAGES_2)))
    assert result["ok"] is True
    parts = transport.last_json["messages"][-1]["content"]
    assert isinstance(parts, list)
    assert sum(1 for part in parts if part.get("type") == "image_url") == 2
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 1 and rows[0]["image_count"] == 2

    # 纯文本调用写 0（不是 NULL：新事件表示"确实传了 0 张图"）
    run(svc.chat_stream(make_request(profile.id)))
    rows = db.usage_rows()
    assert len(rows) == 2 and rows[1]["image_count"] == 0


def test_stream_400_fallback_records_image_count_once(tmp_path):
    bodies: list[dict] = []

    def handler(request):
        body = json.loads(request.read() or b"{}")
        bodies.append(body)
        if body.get("stream"):
            return httpx.Response(400, json={"error": {"message": "stream is not supported"}})
        return httpx.Response(
            200,
            json={
                "model": MODEL,
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": '{"ok":true}'}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            },
        )

    svc, profile, _transport, db = build_service(tmp_path, handler)
    result = run(svc.chat_stream(make_request(profile.id, images=IMAGES_2)))
    assert [bool(body.get("stream")) for body in bodies] == [True, True, False]
    assert result["ok"] is True and result["streamed"] is False
    assert result["stream_fallback"] == "stream_http_400"
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 1  # 回退只记最终成功一次
    assert rows[0]["image_count"] == 2


def test_stream_failure_records_image_count(tmp_path):
    svc, profile, _transport, db = build_service(
        tmp_path,
        lambda request: httpx.Response(500, json={"error": {"message": "upstream boom"}}),
    )
    with pytest.raises(ApiError):
        run(svc.chat_stream(make_request(profile.id, images=IMAGES_2)))
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 0
    assert rows[0]["error_code"] == "LLM_UPSTREAM_ERROR"
    assert rows[0]["image_count"] == 2


def test_stream_cancelled_records_image_count(tmp_path):
    svc, profile, _transport, db = build_service(
        tmp_path,
        lambda request: sse_response(
            [content_chunk("a"), content_chunk("b"), finish_chunk("stop"), DONE], delay=0.02
        ),
    )
    state = {"cancel": False}

    def on_delta(kind, text):
        if kind == "content":
            state["cancel"] = True

    with pytest.raises(LlmStreamAborted):
        run(
            svc.chat_stream(
                make_request(profile.id, images=IMAGES_2),
                on_delta=on_delta,
                should_cancel=lambda: state["cancel"],
            )
        )
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["ok"] == 0 and rows[0]["error_code"] == "LLM_CANCELLED"
    assert rows[0]["image_count"] == 2


def test_legacy_stream_records_image_count(tmp_path):
    def handler(request):
        body = json.loads(request.read() or b"{}")
        assert body["stream"] is True
        parts = body["messages"][-1]["content"]
        assert isinstance(parts, list)
        assert sum(1 for part in parts if part.get("type") == "image_url") == 1
        return sse_response([content_chunk("legacy-img"), finish_chunk("stop", usage=USAGE_FULL), DONE])

    transport = MockUpstream(handler)
    db = FakeDB()
    cfg = LlmConfig(
        provider="openai",
        base_url="http://legacy.mock/v1",
        model="gpt-x",
        temperature=0.2,
        think=False,
        timeout_s=30,
        api_key="sk-legacy-0000",
    )
    svc = LlmService(tmp_path, transport=transport, config=cfg, secrets=FileSecretStore(tmp_path), db=db)
    result = run(
        svc.chat_stream(
            LlmChatRequest(prompt="hi", images=["data:image/jpeg;base64,CCCC"], timeout_s=30)
        )
    )
    assert result["ok"] is True
    rows = db.usage_rows()
    assert len(rows) == 1 and rows[0]["profile_id"] == "legacy" and rows[0]["ok"] == 1
    assert rows[0]["image_count"] == 1
