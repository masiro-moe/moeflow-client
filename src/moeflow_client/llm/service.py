"""本地 LLM 服务的调用层：Ollama + OpenAI 兼容 + Anthropic 原生。

定位（`13-desktop/客户端技术路线.md` §2.3）：LLM 是**客户端本地能力**，本地进程
直接连局域网 ollama / 云端模型商 —— 不经过 `/api` 反代，也就不会把服务地址 /
模型 / key 发给服务器（用户要求"LLM 这部分只保留在客户端里"）。

两条调用路径：

1. **老单配置（`config.toml [llm]`）**：`/llm/health|chat|test|config` 的兼容路径
   （P2 起保留，老测试/老调用不受影响）—— `build_ollama_payload` / `build_openai_payload`；
2. **模型商配置（profiles，P0 起权威）**：`/llm/profiles/*`、`/llm/models`；
   `chat` / `test` 传 `profile_id`（+ `model`）时走 profile：
   * ollama → 原生 `/api/generate` / `/api/chat`（**永远显式 think**）；
   * anthropic → **原生** `/v1/messages`（`x-api-key` + `anthropic-version`；无 temperature/top_p）；
   * 其余 8 家 → OpenAI 兼容 `/chat/completions`（按调研 §4.2 映射 max_tokens / 思考字段）。

⚠️ **`think` 的坑**（`<internal-tools>/test_ollama2.py` 实测）：ollama 的思考模型
（gemma4 等）默认会把内容全放进 `thinking` 字段，`response` 永远为空。因此
**发往 ollama 的请求体里永远显式带 `think`**：缺省 `false`，只有调用方明确
`think: true` 才开启。这是本模块的第一硬规则（`build_ollama_payload` / profile builder）。

超时：模型冷加载实测可达 30s 级，默认 120s，可在配置里改（上限 600s）。
健康探测单独用短超时（10s），避免"页面卡住"。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field, field_validator, model_validator

from ..db import now_ms
from ..errors import ApiError
from .config import (
    MAX_TIMEOUT_S,
    PROBE_TIMEOUT_S,
    LlmConfig,
    LlmConfigError,
    load_llm_config,
    normalize_api_key,
    normalize_base_url,
    normalize_model,
    normalize_provider,
    normalize_temperature,
    normalize_timeout,
    save_llm_config,
)
from .profiles import (
    Profile,
    ProfileDraftRequest,
    ProfileNotFoundError,
    ProfileStore,
    ProfileValidationError,
    parse_profile_id,
)
from .providers import (
    DEFAULT_PROVIDER,
    OpenAIStreamAccumulator,
    ProviderSpec,
    SseDecoder,
    SseEvent,
    SsePayloadError,
    _stream_error_summary,
    anthropic_messages_url,
    anthropic_models_url,
    get_provider,
    ollama_url,
    openai_chat_url,
    openai_models_url,
    reasoning_efforts_for_model,
    resolve_vision,
    stream_uses_include_usage,
    supports_openai_sse,
)
from .secrets import (
    LEGACY_SECRET_REF,
    SecretStore,
    create_secret_store,
    profile_secret_ref,
)

__all__ = [
    "STREAM_FALLBACK_STATUSES",
    "TEST_NUM_PREDICT",
    "TEST_PROMPT",
    "ChatMessage",
    "DeltaCallback",
    "LlmChatRequest",
    "LlmConfigUpdate",
    "LlmHealthRequest",
    "LlmService",
    "LlmStreamAborted",
    "build_anthropic_payload",
    "build_ollama_payload",
    "build_openai_payload",
    "build_profile_payload",
    "normalize_llm_response",
    "normalize_openai_stream_response",
    "normalize_profile_response",
]

#: "测试连接"用的一发短请求（实测 E4B 约 0.2s 返回）
TEST_PROMPT = "用一句中文回答：你是谁？"
TEST_NUM_PREDICT = 64


# ---------------------------------------------------------------------------
# 请求 / 响应模型
# ---------------------------------------------------------------------------
class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"] = "user"
    content: str = Field(default="", max_length=100_000)


class LlmChatRequest(BaseModel):
    """`POST /local/v1/llm/chat` 的请求体。

    三种写法都行（互斥）：
    * `prompt` → ollama `/api/generate`、OpenAI 兼容转成一条 user 消息；
    * `messages` → ollama `/api/chat` / OpenAI `/v1/chat/completions`；
    * `provider` / `base_url` / `model` / `api_key` 是**未保存的覆盖值**
      （"测试连接"要测用户正在编辑、还没保存的配置）。
    """

    prompt: str | None = Field(default=None, max_length=100_000, description="单轮提示词")
    messages: list[ChatMessage] | None = Field(default=None, max_length=64, description="多轮消息")
    model: str | None = Field(default=None, max_length=200)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    #: 输出上限：task-55 起不再卡 8192 —— 需透传 profile 的 max_tokens（如 MiMo 思考用 64096）；
    #: 上限与 profile.max_tokens 校验（10_000_000）对齐。
    num_predict: int | None = Field(default=None, ge=1, le=10_000_000)
    format: Literal["json", "text"] | None = None
    #: 默认 False；只有显式传 true 才会让思考模型进入 thinking 模式
    think: bool = False
    timeout_s: float | None = Field(default=None, gt=0, le=MAX_TIMEOUT_S)

    # 覆盖值（不落盘，仅本次调用）
    provider: Literal["ollama", "openai"] | None = None
    base_url: str | None = Field(default=None, max_length=2048)
    api_key: str | None = Field(default=None, max_length=4096, repr=False)
    #: P0 模型商管理：传 `profile_id` 走 profile（`model` 可覆盖该 profile 的已勾选模型）
    profile_id: str | None = Field(default=None, max_length=64)
    #: 模型级推理档位（profile 路径用；缺省 = 该模型行的 `reasoning_default`）
    reasoning: str | None = Field(default=None, max_length=20)
    #: 视觉输入（task-118）：`data:image/jpeg;base64,...` 或裸 base64；附在最后一条 user 消息。
    #: 为空时请求体与旧版完全一致（纯文本调用零变化）。
    images: list[str] | None = Field(
        default=None, max_length=16, description="图片 data URL / base64（视觉模型用）"
    )
    #: 用量埋点归属（自动化 run 用）；老 `/llm/chat` 调用不传 → kind='other' / run_id=None / page_id=None
    usage_kind: Literal["detect", "recognize", "translate", "other"] | None = None
    run_id: str | None = Field(default=None, max_length=64)
    page_id: str | None = Field(default=None, max_length=64)
    #: task-62：true → `chat()` 走真流式（OpenAI 兼容 SSE）；默认 false = 旧非流式整包。
    #: 注意：profile.params.stream 不驱动这里（不会让旧调用意外变流式，也不会阻止显式流式）。
    stream: bool = False

    @field_validator("images")
    @classmethod
    def _validate_images(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        for item in value:
            text = (item or "").strip()
            if not text:
                raise ValueError("images 不能包含空字符串")
            if len(text) > 12_000_000:
                raise ValueError("单张图片 base64 过大（>12MB 文本）")
            cleaned.append(text)
        return cleaned or None

    @model_validator(mode="after")
    def _require_one_input(self) -> "LlmChatRequest":
        has_prompt = bool((self.prompt or "").strip())
        has_messages = bool(self.messages)
        if has_prompt and has_messages:
            raise ValueError("prompt 与 messages 只能二选一")
        if not has_prompt and not has_messages:
            raise ValueError("必须提供 prompt 或 messages")
        return self


class LlmHealthRequest(BaseModel):
    """`POST /local/v1/llm/health`：用未保存的配置探测（GET 用已保存配置）。"""

    provider: Literal["ollama", "openai"] | None = None
    base_url: str | None = Field(default=None, max_length=2048)
    model: str | None = Field(default=None, max_length=200)
    api_key: str | None = Field(default=None, max_length=4096, repr=False)


class LlmConfigUpdate(BaseModel):
    """`PUT /local/v1/llm/config`：省略的字段保留当前值。"""

    provider: Literal["ollama", "openai"] | None = None
    base_url: str | None = Field(default=None, max_length=2048)
    model: str | None = Field(default=None, max_length=200)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    think: bool | None = None
    timeout_s: float | None = Field(default=None, gt=0, le=MAX_TIMEOUT_S)
    api_key: str | None = Field(default=None, max_length=4096, repr=False)
    #: 显式清空本地保存的 key（与"省略 api_key"区分开）
    clear_api_key: bool = False


# ---------------------------------------------------------------------------
# 纯函数：请求体 / 响应体（便于单测直接断言）
# ---------------------------------------------------------------------------
def _messages_dict(req: LlmChatRequest) -> list[dict[str, str]]:
    return [{"role": m.role, "content": m.content} for m in (req.messages or [])]


def _split_image(src: str) -> tuple[str, str]:
    """图片字符串 → `(media_type, bare_base64)`；支持 data URL 与裸 base64。"""
    text = (src or "").strip()
    if text.startswith("data:"):
        head, sep, data = text.partition(",")
        if sep and ";base64" in head:
            mime = head[5:].split(";")[0] or "image/jpeg"
            return mime, data
    return "image/jpeg", text


def _attach_ollama_images(
    messages: list[dict[str, object]], images: list[str]
) -> list[dict[str, object]]:
    """Ollama chat：把裸 base64 数组挂到最后一条 user 消息的 `images` 上。"""
    out = [dict(m) for m in messages]
    for index in range(len(out) - 1, -1, -1):
        if out[index].get("role") == "user":
            out[index]["images"] = list(images)
            return out
    out.append({"role": "user", "content": "", "images": list(images)})
    return out


def _openai_messages_with_images(
    messages: list[dict[str, object]], images: list[str]
) -> list[dict[str, object]]:
    """OpenAI 兼容：最后一条 user 的 content 改成 `[text, image_url, ...]` content parts。"""
    if not images:
        return messages
    out = [dict(m) for m in messages]
    target = next((i for i in range(len(out) - 1, -1, -1) if out[i].get("role") == "user"), None)
    parts: list[dict[str, object]] = [
        {"type": "text", "text": str(out[target].get("content") or "") if target is not None else ""}
    ]
    for raw in images:
        mime, data = _split_image(raw)
        url = raw if raw.startswith("data:") else f"data:{mime};base64,{data}"
        parts.append({"type": "image_url", "image_url": {"url": url}})
    if target is None:
        out.append({"role": "user", "content": parts})
    else:
        out[target]["content"] = parts
    return out


def _anthropic_image_blocks(images: list[str]) -> list[dict[str, object]]:
    blocks: list[dict[str, object]] = []
    for raw in images:
        mime, data = _split_image(raw)
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}})
    return blocks


def build_ollama_payload(
    req: LlmChatRequest, *, model: str, temperature: float
) -> tuple[dict[str, object], str]:
    """构造 ollama 请求体，返回 `(payload, endpoint)`。

    **`payload["think"]` 永远显式存在**（缺省 False）—— 思考模型不显式关闭时
    `response` 会是空串，内容全进 `thinking`，这是本项目实测踩过的坑。
    """
    payload: dict[str, object] = {
        "model": model,
        "stream": False,
        # ★ 第一硬规则：永远显式发 think（缺省 false）
        "think": bool(req.think),
    }
    options: dict[str, object] = {"temperature": float(temperature)}
    if req.num_predict is not None:
        options["num_predict"] = int(req.num_predict)
    payload["options"] = options
    if req.messages:
        payload["messages"] = _messages_dict(req)
        endpoint = "/api/chat"
    else:
        payload["prompt"] = req.prompt or ""
        endpoint = "/api/generate"
    if req.images:
        bare = [_split_image(item)[1] for item in req.images]
        if req.messages:
            payload["messages"] = _attach_ollama_images(payload["messages"], bare)  # type: ignore[arg-type]
        else:
            payload["images"] = bare
    if req.format == "json":
        payload["format"] = "json"
    return payload, endpoint


def build_openai_payload(
    req: LlmChatRequest, *, model: str, temperature: float, stream: bool = False
) -> tuple[dict[str, object], str]:
    """构造 OpenAI 兼容请求体（`/v1/chat/completions`）。

    OpenAI 兼容端点没有 `think` 参数，硬塞会被严格实现拒绝 —— 这里不发；
    `think` 只对 ollama 生效（见 `build_ollama_payload`）。
    """
    messages = _messages_dict(req) or [{"role": "user", "content": req.prompt or ""}]
    messages = _openai_messages_with_images(messages, req.images or [])
    payload: dict[str, object] = {
        "model": model,
        "messages": messages,
        "temperature": float(temperature),
        "stream": bool(stream),
    }
    if req.num_predict is not None:
        payload["max_tokens"] = int(req.num_predict)
    if req.format == "json":
        payload["response_format"] = {"type": "json_object"}
    return payload, "/v1/chat/completions"


def _as_text(value: object) -> str:
    """把 content/thinking 归一成文本：兼容 OpenAI 兼容层返回的 content parts 数组。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                kind = item.get("type")
                if kind in {None, "text", "output_text"}:
                    parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return str(value)


def normalize_llm_response(provider: str, endpoint: str, data: dict[str, object]) -> dict[str, object]:
    """把 ollama / OpenAI 的响应统一成 `{content, thinking, model, ...}`。"""
    if provider == "ollama":
        if endpoint.endswith("/api/chat"):
            message = data.get("message") or {}
            if not isinstance(message, dict):
                message = {}
            content = _as_text(message.get("content"))
            thinking = _as_text(message.get("thinking"))
        else:
            content = _as_text(data.get("response"))
            thinking = _as_text(data.get("thinking"))
        result: dict[str, object] = {
            "content": content,
            "thinking": thinking,
            "model": data.get("model"),
            "done": data.get("done"),
            "done_reason": data.get("done_reason"),
            "eval_count": data.get("eval_count"),
            "prompt_eval_count": data.get("prompt_eval_count"),
        }
        if not content and thinking:
            result["note"] = (
                "返回的 response 为空、内容全在 thinking 里：think=false 可能未生效"
                "（本客户端默认强制 think=false；若模型不支持该参数请换模型）"
            )
            if str(data.get("done_reason") or "").strip().lower() == "length":
                result["note"] = str(result["note"]) + "；done_reason=length：输出达到 num_predict 上限被截断"
        return result

    choices = data.get("choices") or []
    content = ""
    if isinstance(choices, list) and choices:
        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message") or {}
        if isinstance(message, dict):
            content = _as_text(message.get("content"))
        if not content:
            content = _as_text(first.get("text"))
    return {
        "content": content,
        "thinking": "",
        "model": data.get("model"),
        "finish_reason": (choices[0].get("finish_reason") if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None),
        "usage": data.get("usage") or {},
    }


# ---------------------------------------------------------------------------
# 模型商管理（profiles）的 payload builder / 响应归一化（纯函数，便于单测）
# ---------------------------------------------------------------------------
def _request_messages(req: LlmChatRequest) -> list[dict[str, str]]:
    """把请求统一成 OpenAI 风格的 `[{role, content}]`（prompt → 一条 user）。"""
    if req.messages:
        return [{"role": m.role, "content": m.content} for m in req.messages]
    return [{"role": "user", "content": req.prompt or ""}]


def build_profile_ollama_payload(
    *,
    model: str,
    request: LlmChatRequest,
    params: dict[str, Any],
    reasoning: str = "off",
    extra_body: dict[str, Any] | None = None,
    max_tokens_override: int | None = None,
) -> tuple[dict[str, object], str]:
    """profile → ollama 原生请求体（**永远显式 `think`**）。

    参数映射（调研 §4.2）：temperature / top_p / max_tokens→num_predict /
    context_window→num_ctx；**推理档位 `reasoning`（模型级）**：off→false、on→true、
    其它档位字符串原样（模型自定义）；`think` 键永远显式存在（实测坑）。
    temperature / max_tokens 为 None（profile 未填，Round18 新默认）时不写入 options，
    即使用模型自带默认；显式填写时才发送。
    """
    payload: dict[str, object] = {"model": model, "stream": False}
    if reasoning == "off":
        payload["think"] = False
    elif reasoning == "on":
        payload["think"] = True
    else:
        payload["think"] = reasoning
    options: dict[str, object] = {}
    if params.get("temperature") is not None:
        options["temperature"] = float(params["temperature"])
    if params.get("top_p") is not None:
        options["top_p"] = float(params["top_p"])
    max_tokens = max_tokens_override if max_tokens_override is not None else params.get("max_tokens")
    if max_tokens is not None:
        options["num_predict"] = int(max_tokens)
    if params.get("context_window") is not None:
        options["num_ctx"] = int(params["context_window"])
    payload["options"] = options
    if request.messages:
        payload["messages"] = _request_messages(request)
        endpoint = "/api/chat"
    else:
        payload["prompt"] = request.prompt or ""
        endpoint = "/api/generate"
    if request.images:
        bare = [_split_image(item)[1] for item in request.images]
        if request.messages:
            payload["messages"] = _attach_ollama_images(payload["messages"], bare)  # type: ignore[arg-type]
        else:
            payload["images"] = bare
    if request.format == "json":
        payload["format"] = "json"
    if extra_body:
        payload.update(extra_body)  # 逃生舱永远最后 merge
    return payload, endpoint


def build_profile_openai_payload(
    *,
    spec: ProviderSpec,
    model: str,
    request: LlmChatRequest,
    params: dict[str, Any],
    reasoning: str = "off",
    extra_body: dict[str, Any] | None = None,
    max_tokens_override: int | None = None,
    stream: bool = False,
) -> tuple[dict[str, object], str]:
    """profile → OpenAI 兼容请求体（8 家共用；按调研 §4.2 逐家映射推理档位）。

    `stream` 只由显式流式调用传 True（`chat_stream` / `chat(..., stream=True)`）；
    缺省 False = 旧非流式整包（**不读** profile.params.stream，旧行为完全不变）。
    """
    payload: dict[str, object] = {
        "model": model,
        "messages": _openai_messages_with_images(_request_messages(request), request.images or []),
        "stream": bool(stream),
    }
    # 温度 / 最大输出：None（未填，Round18 新默认）→ 不发送，使用模型自带默认；显式值才发送。
    temperature = params.get("temperature")
    top_p = params.get("top_p")
    max_tokens = max_tokens_override if max_tokens_override is not None else params.get("max_tokens")

    # 温度 / top_p：Anthropic、Kimi 不发送；OpenAI reasoning≠off 不发（调研要求，防 400）
    openai_reasoning = spec.id == "openai" and reasoning != "off"
    if spec.temperature_supported and temperature is not None and not openai_reasoning:
        payload["temperature"] = float(temperature)
    if spec.top_p_supported and top_p is not None and not openai_reasoning:
        payload["top_p"] = float(top_p)

    # 最大输出：按厂商字段（max_tokens / max_completion_tokens）
    if max_tokens is not None:
        payload[spec.max_tokens_field] = int(max_tokens)

    # 推理档位（模型级）→ 各家字段
    if spec.id == "openai":
        payload["reasoning_effort"] = "none" if reasoning == "off" else reasoning
    elif spec.id == "openai-compatible":
        if reasoning != "off":
            payload["reasoning_effort"] = reasoning
    elif spec.id == "google":
        payload["reasoning_effort"] = reasoning  # 3/4 不可关（off 不在选项里）
    elif spec.id == "deepseek":
        payload["thinking"] = {"type": "disabled" if reasoning == "off" else "enabled"}
        if reasoning != "off":
            payload["reasoning_effort"] = reasoning
    elif spec.id == "zhipu":
        payload["thinking"] = {"type": "disabled" if reasoning == "off" else "enabled"}
        if reasoning != "off":
            payload["reasoning_effort"] = reasoning
    elif spec.id == "moonshot":
        if str(model).lower().startswith("kimi-k2"):
            payload["thinking"] = {"type": "enabled"}  # K2 系列用 thinking.type（无 off 选项）
        else:
            payload["reasoning_effort"] = reasoning  # K3 始终思考，用 reasoning_effort
    elif spec.id == "qwen":
        payload["enable_thinking"] = reasoning == "on"  # 兼容层走 extra_body → 原始 body 顶层
    elif spec.id == "mimo":
        # MiMo **默认开启思考**（2026-12-28 探针：off 不发字段时仍产 reasoning_tokens；长任务会把
        # max_tokens 全花在思考上、正文为空）。off 必须显式 disabled；on → enabled。
        # `enable_thinking:false` 实测无效；`reasoning_effort:"none"` 也能关，但官方字段是 thinking.type。
        payload["thinking"] = {"type": "disabled" if reasoning == "off" else "enabled"}

    if request.format == "json":
        payload["response_format"] = {"type": "json_object"}
    if extra_body:
        payload.update(extra_body)
    return payload, "/chat/completions"


def build_anthropic_payload(
    *,
    model: str,
    request: LlmChatRequest,
    params: dict[str, Any],
    reasoning: str = "off",
    extra_body: dict[str, Any] | None = None,
    max_tokens_override: int | None = None,
) -> tuple[dict[str, object], str]:
    """profile → Anthropic **原生** `/v1/messages`（用户拍板走原生，不走兼容层）。

    * 无 temperature / top_p（2026 API 已移除，不发送）；
    * `max_tokens` 必填：profile/请求留空（None）时协议仍要求带值，这里兜底 4096
      （全项目唯一会为"未填 max_tokens"发送显式值的例外；其余厂商留空即不发送）；
    * 推理档位（模型级）：off → `{type:"disabled"}`；否则 `{type:"adaptive"}` + `output_config.effort`。
    """
    messages = _request_messages(request)
    system_parts = [m["content"] for m in messages if m["role"] == "system"]
    conversation: list[dict[str, object]] = []
    for message in messages:
        if message["role"] == "system":
            continue
        conversation.append(
            {"role": message["role"], "content": [{"type": "text", "text": message["content"]}]}
        )
    if not conversation:
        conversation.append({"role": "user", "content": [{"type": "text", "text": request.prompt or "hi"}]})
    if conversation[0]["role"] != "user":
        conversation.insert(0, {"role": "user", "content": [{"type": "text", "text": "请继续"}]})
    if request.images:
        blocks = _anthropic_image_blocks(request.images)
        target = next(
            (i for i in range(len(conversation) - 1, -1, -1) if conversation[i]["role"] == "user"), None
        )
        if target is None:  # pragma: no cover - 上面已保证 conversation[0] 是 user
            conversation.append({"role": "user", "content": blocks})
        else:
            conversation[target]["content"] = [*conversation[target]["content"], *blocks]  # type: ignore[list-item]
    max_tokens = max_tokens_override if max_tokens_override is not None else params.get("max_tokens")
    payload: dict[str, object] = {
        "model": model,
        "max_tokens": int(max_tokens) if max_tokens is not None else 4096,
        "messages": conversation,
        "stream": False,
    }
    if system_parts:
        payload["system"] = "\n".join(system_parts)
    if reasoning == "off":
        payload["thinking"] = {"type": "disabled"}
    else:
        payload["thinking"] = {"type": "adaptive"}
        payload["output_config"] = {"effort": reasoning}
    if extra_body:
        payload.update(extra_body)
    return payload, "/v1/messages"


def build_profile_payload(
    spec: ProviderSpec,
    *,
    model: str,
    request: LlmChatRequest,
    params: dict[str, Any],
    reasoning: str = "off",
    extra_body: dict[str, Any] | None = None,
    max_tokens_override: int | None = None,
    stream: bool = False,
) -> tuple[dict[str, object], str]:
    """按厂商 api 形态分发：ollama 原生 / anthropic 原生 / OpenAI 兼容。

    `stream=True` 目前只对 OpenAI 兼容（`api == "openai"`）生效；Ollama/Anthropic 原生流未实现，
    调用方（`chat_stream`）会先按 `supports_openai_sse` 判定并回退非流式。
    """
    if spec.api == "ollama":
        return build_profile_ollama_payload(
            model=model,
            request=request,
            params=params,
            reasoning=reasoning,
            extra_body=extra_body,
            max_tokens_override=max_tokens_override,
        )
    if spec.api == "anthropic":
        return build_anthropic_payload(
            model=model,
            request=request,
            params=params,
            reasoning=reasoning,
            extra_body=extra_body,
            max_tokens_override=max_tokens_override,
        )
    return build_profile_openai_payload(
        spec=spec,
        model=model,
        request=request,
        params=params,
        reasoning=reasoning,
        extra_body=extra_body,
        max_tokens_override=max_tokens_override,
        stream=stream,
    )


def build_provider_headers(
    spec: ProviderSpec,
    api_key: str | None,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """厂商鉴权头：Bearer（OpenAI 系）/ x-api-key + anthropic-version（原生）/ 无（ollama）。"""
    headers: dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
    if spec.auth == "x-api-key":
        if api_key:
            headers["x-api-key"] = api_key
        for name, value in spec.extra_headers:
            headers[name] = value
    elif spec.auth in {"bearer", "optional-bearer"}:
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
    for name, value in (extra_headers or {}).items():
        headers[name] = value
    return headers


def _int_or_none(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


_SECRET_TEXT_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._\-]+|(?:sk|tp)-[A-Za-z0-9_\-]{8,})", re.IGNORECASE
)


def _redact_secret_text(text: str) -> str:
    """错误摘要/详情里不保留 API Key / Bearer token 字样。"""

    def _repl(match: re.Match[str]) -> str:
        return "Bearer ***" if match.group(0).lower().startswith("bearer") else "***"

    return _SECRET_TEXT_RE.sub(_repl, str(text or ""))


def _upstream_error_summary(response: httpx.Response, *, limit: int = 240) -> str:
    """把上游错误响应压成一行可读摘要（优先 JSON 的 error.message；脱敏 + 截断）。"""
    summary = ""
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            summary = str(error.get("message") or error.get("type") or error.get("code") or "")
        elif isinstance(error, str):
            summary = error
        if not summary:
            for key in ("message", "detail", "msg"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    summary = value
                    break
    if not summary:
        summary = response.text or ""
    summary = " ".join(_redact_secret_text(summary).split())
    if len(summary) > limit:
        summary = summary[: limit - 1] + "…"
    return summary


def _upstream_error_hint(*, status_code: int, summary: str, provider: str, model: str | None) -> str:
    """对常见上游错误补一句可执行的提示（只在能确定时补，不臆测其它情况）。"""
    lowered = (summary or "").lower()
    if "unknown model architecture" in lowered:
        target = f"模型 {model} " if model else "该模型"
        return f"{target}无法被当前服务加载（模型架构不受支持）；请升级/更换推理服务端，或改用其它模型"
    if "error loading model" in lowered:
        target = f"模型 {model} " if model else "该模型"
        return f"{target}加载失败（可能是模型架构不受支持或内存不足）；请查看推理服务端日志或更换模型"
    if provider == "ollama" and status_code == 404 and model:
        return f"Ollama 中没有模型 {model}（可 GET /api/tags 查看已下载的模型名）"
    if status_code in {401, 403}:
        return "鉴权失败：请检查 API Key 与端点是否匹配"
    return ""


def normalize_profile_usage(spec: ProviderSpec, data: dict[str, Any]) -> dict[str, object]:
    """把三家 usage 归一化成统一分桶（《调研-补充》§4.2 口径；P0 只记录，不算成本）。

    统一字段：`uncached_in / cache_read / cache_write / out / reasoning / total` + `precision`。

    硬规则（照 DSH token-meter）：
    * **`reasoning ⊆ out`**：`out` 已含 reasoning，**绝不重复加**（reasoning 仅展示/校验）；
    * **Anthropic** 的 `input_tokens` 不含 cache 两项 → 总量 = input + cache_creation + cache_read + out；
    * **OpenAI 系** 的 `prompt_tokens` 已含 cached → `uncached_in = prompt_tokens − cached_tokens`；
    * **Ollama 原生**：`prompt_eval_count / eval_count`（成本 0，另记耗时）；无缓存概念；
    * 拿不到分桶 → `precision="unknown"`（不估算）；只有 total+out → `uncached_in=total−out`、`partial`。
    """
    empty: dict[str, object] = {
        "uncached_in": 0,
        "cache_read": 0,
        "cache_write": 0,
        "out": 0,
        "reasoning": 0,
        "total": 0,
        "precision": "unknown",
        "source": spec.api,
    }
    if spec.api == "ollama":
        prompt_tokens = _int_or_none(data.get("prompt_eval_count"))
        completion_tokens = _int_or_none(data.get("eval_count"))
        if prompt_tokens is None and completion_tokens is None:
            return {**empty, "source": "ollama_native"}
        uncached = prompt_tokens or 0
        out = completion_tokens or 0
        return {
            "uncached_in": uncached,
            "cache_read": 0,
            "cache_write": 0,
            "out": out,
            "reasoning": 0,  # Ollama 不细分；含在 eval_count 内
            "total": uncached + out,
            "precision": "exact",
            "source": "ollama_native",
        }
    if spec.api == "anthropic":
        raw = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        input_tokens = _int_or_none(raw.get("input_tokens"))
        output_tokens = _int_or_none(raw.get("output_tokens"))
        if input_tokens is None and output_tokens is None:
            return {**empty, "source": "anthropic_native"}
        cache_read = _int_or_none(raw.get("cache_read_input_tokens")) or 0
        cache_write = _int_or_none(raw.get("cache_creation_input_tokens")) or 0
        uncached = input_tokens or 0
        out = output_tokens or 0
        return {
            "uncached_in": uncached,
            "cache_read": cache_read,
            "cache_write": cache_write,
            "out": out,
            "reasoning": 0,  # Anthropic 无输出级细分（thinking 含在 output_tokens 内）
            "total": uncached + cache_read + cache_write + out,
            "precision": "exact" if output_tokens is not None else "partial",
            "source": "anthropic_native",
        }
    raw = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    prompt_tokens = _int_or_none(raw.get("prompt_tokens"))
    completion_tokens = _int_or_none(raw.get("completion_tokens"))
    total_tokens = _int_or_none(raw.get("total_tokens"))
    details = raw.get("prompt_tokens_details") if isinstance(raw.get("prompt_tokens_details"), dict) else {}
    completion_details = (
        raw.get("completion_tokens_details")
        if isinstance(raw.get("completion_tokens_details"), dict)
        else {}
    )
    cached = _int_or_none(details.get("cached_tokens"))
    # DeepSeek 额外字段：prompt_cache_hit_tokens / prompt_cache_miss_tokens
    hit = _int_or_none(raw.get("prompt_cache_hit_tokens"))
    miss = _int_or_none(raw.get("prompt_cache_miss_tokens"))
    if cached is None and hit is not None:
        cached = hit
    reasoning = _int_or_none(completion_details.get("reasoning_tokens"))
    precision = "unknown"
    uncached_in = 0
    cache_read = 0
    out = completion_tokens or 0
    if prompt_tokens is not None:
        cache_read = cached or 0
        uncached_in = max(0, prompt_tokens - cache_read)
        if miss is not None and cached is None:
            uncached_in = miss
            cache_read = hit or 0
        precision = "exact" if completion_tokens is not None else "partial"
    elif miss is not None:
        uncached_in = miss
        cache_read = hit or 0
        precision = "exact" if completion_tokens is not None else "partial"
    elif total_tokens is not None and completion_tokens is not None:
        uncached_in = max(0, total_tokens - out)
        precision = "partial"
    total = total_tokens if total_tokens is not None else uncached_in + cache_read + out
    return {
        "uncached_in": uncached_in,
        "cache_read": cache_read,
        "cache_write": 0,
        "out": out,
        "reasoning": reasoning or 0,
        "total": total,
        "precision": precision,
        "source": "openai_compatible",
    }


def normalize_profile_response(
    spec: ProviderSpec, endpoint: str, data: dict[str, object]
) -> dict[str, object]:
    """统一 profile 调用的响应：`{content, thinking, model, usage, ...}`。"""
    if spec.api == "ollama":
        base = normalize_llm_response("ollama", endpoint, data)
        base["usage"] = normalize_profile_usage(spec, data)  # type: ignore[arg-type]
        return base
    if spec.api == "anthropic":
        blocks = data.get("content") if isinstance(data.get("content"), list) else []
        texts: list[str] = []
        thoughts: list[str] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                texts.append(_as_text(block.get("text")))
            elif block.get("type") == "thinking":
                thoughts.append(_as_text(block.get("thinking")))
        content = "".join(texts)
        thinking = "".join(thoughts)
        result: dict[str, object] = {
            "content": content,
            "thinking": thinking,
            "model": data.get("model"),
            "stop_reason": data.get("stop_reason"),
            "usage": normalize_profile_usage(spec, data),
        }
        if not content and thinking:
            result["note"] = "返回的正文为空、内容全在 thinking 里（思考强度可能过高，或该模型未关闭思考）"
        return result
    # OpenAI 兼容系
    choices = data.get("choices") if isinstance(data.get("choices"), list) else []
    content = ""
    thinking = ""
    finish_reason = None
    if choices and isinstance(choices[0], dict):
        first = choices[0]
        message = first.get("message") if isinstance(first.get("message"), dict) else {}
        content = _as_text(message.get("content"))  # type: ignore[union-attr]
        thinking = _as_text(
            message.get("reasoning_content")  # type: ignore[union-attr]
            or message.get("reasoning")  # type: ignore[union-attr]
            or message.get("thinking")  # type: ignore[union-attr]
            or ""
        )
        if not content:
            content = _as_text(first.get("text"))
        finish_reason = first.get("finish_reason")
    result = {
        "content": content,
        "thinking": thinking,
        "model": data.get("model"),
        "finish_reason": finish_reason,
        "usage": normalize_profile_usage(spec, data),
    }
    if not content and thinking:
        result["note"] = "返回的正文为空、内容全在 reasoning/thinking 里（思考强度可能过高，或该模型未关闭思考）"
        if str(finish_reason or "").strip().lower() in {"length", "max_tokens"}:
            result["note"] = str(result["note"]) + "；finish_reason=length：输出达到 max_tokens 上限被截断（思考可能占满配额）"
    return result


# ---------------------------------------------------------------------------
# 真流式（task-62）：OpenAI 兼容 SSE 的返回归一化 / 回调 / 内部状态
# ---------------------------------------------------------------------------
#: `on_delta(kind, text)`：kind ∈ content / reasoning / finish / usage / fallback / error。
#: 同步或 async 均可；普通异常被吞掉（进度写入失败不影响请求），`LlmStreamAborted` 用于快速取消。
DeltaCallback = Callable[[str, str], Any]

#: 尚未收到任何 delta 时，流式请求被这些 HTTP 状态拒绝 → 安全回退非流式（只记最终一次 usage）。
#: 401/403（鉴权）、429（限流）、5xx 不回退：避免重复请求/重复计费或掩盖真实错误。
STREAM_FALLBACK_STATUSES: frozenset[int] = frozenset({400, 404, 405, 415, 422, 501})


class LlmStreamAborted(Exception):
    """调用方主动中止流式请求（`should_cancel` 返回 True，或在 `on_delta` 里 raise 本异常）。

    与普通回调异常不同：`chat_stream` 会立刻关闭流并把本异常向上抛（`asyncio.CancelledError`
    也原样传播）；同时写一条 `llm_usage_event(ok=0, error_code='LLM_CANCELLED')`。
    `api/automation.py` 侧应捕获它并转成 run 的取消哨兵（`_StageCancelled`）。
    """


@dataclass
class _StreamStats:
    """一次流式调用的进度/耗时统计（供返回字段与回调）。"""

    stream_events: int = 0
    delta_events: int = 0
    first_content_ms: float | None = None
    first_reasoning_ms: float | None = None
    saw_delta: bool = False


class _StreamHttpRejected(Exception):
    """流式请求在**收到任何 delta 之前**被 HTTP 拒绝（由 `_run_stream_attempts` 决定重试/回退/报错）。"""

    def __init__(self, *, status_code: int, summary: str, hint: str, message: str, detail: str):
        super().__init__(message)
        self.status_code = status_code
        self.summary = summary
        self.hint = hint
        self.message = message
        self.detail = detail


@dataclass
class _StreamAttemptOutcome:
    """流式尝试的最终结果：真 SSE / 上游忽略 stream 回 JSON / 流式被拒需回退非流式。"""

    mode: str  # "sse" | "json" | "rejected"
    stats: _StreamStats
    state: OpenAIStreamAccumulator | None = None
    data: dict[str, object] | None = None
    fallback_reason: str | None = None
    fallback_detail: str | None = None
    fallback_retry: str | None = None


@dataclass
class _ProfileCall:
    """一次 profile 调用的解析结果（`_prepare_profile_call` 产出；非流式与流式共用）。"""

    profile: Profile
    spec: ProviderSpec
    model: str
    reasoning: str
    api_key: str | None
    params: dict[str, Any]
    timeout_s: float


def normalize_openai_stream_response(
    spec: ProviderSpec, state: OpenAIStreamAccumulator
) -> dict[str, object]:
    """SSE 累积器 → 与 `normalize_profile_response` 同形的结果 dict（content/thinking 分通道）。"""
    finish_reason = state.finish_reason
    content = state.content
    thinking = state.thinking
    result: dict[str, object] = {
        "content": content,
        "thinking": thinking,
        "model": state.model,
        "finish_reason": finish_reason,
        "usage": normalize_profile_usage(spec, {"usage": state.usage or {}}),
    }
    if not content and thinking:
        result["note"] = "返回的正文为空、内容全在 reasoning/thinking 里（思考强度可能过高，或该模型未关闭思考）"
        if str(finish_reason or "").strip().lower() in {"length", "max_tokens"}:
            result["note"] = (
                str(result["note"]) + "；finish_reason=length：输出达到 max_tokens 上限被截断（思考可能占满配额）"
            )
    return result


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------
def _headers(api_key: str | None) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if api_key:
        # key 只发给用户配置的 LLM 端点，永不发往线上服务器
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _openai_root(base_url: str) -> str:
    """OpenAI 兼容端点前缀：用户可能填主机根地址，也可能已经带上 `/v1`。"""
    base = base_url.rstrip("/")
    return base if base.endswith("/v1") else base + "/v1"


class LlmService:
    """一次调用一套配置；`transport` 可注入（测试 = 纯内存 mock，零网络）。"""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        config: LlmConfig | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        secrets: SecretStore | None = None,
        profiles: ProfileStore | None = None,
        db: Any | None = None,
    ):
        self.data_dir = Path(data_dir)
        self.transport = transport
        self._lock = threading.RLock()
        # 密钥 / profiles / 兼容单配置：三者互相独立，但共用同一个 data_dir
        self.secrets: SecretStore = secrets or create_secret_store(self.data_dir)
        self.profiles: ProfileStore = profiles or ProfileStore(self.data_dir, self.secrets)
        self._config = config or load_llm_config(self.data_dir, secrets=self.secrets)
        #: 本地 SQLite（P0 用量埋点 `llm_usage_event`；可空 = 不记）
        self.db = db

    # -- 用量埋点（P0 最小版；成本核算在 task-100，按事件锁价）---------------
    def _record_usage(
        self,
        *,
        profile_id: str,
        provider: str,
        model: str,
        usage: dict[str, Any] | None,
        latency_ms: float | None,
        ok: bool,
        error_code: str | None = None,
        kind: str = "other",
        reasoning: str | None = None,
        run_id: str | None = None,
        page_id: str | None = None,
        image_count: int | None = None,
    ) -> None:
        """写一条 `llm_usage_event`（best-effort：埋点失败绝不影响调用结果）。

        口径（《调研-补充》§4.2）：`tok_out` 已含 `tok_reasoning`（**不重复加**）；
        拿不到 usage → `precision='unknown'` 且全 0（**不估算成本**）；失败/重试各记一条。
        `image_count`（task-70）：本次调用实际传入的图片数；0=纯文本；None=未记录（旧调用方）。
        """
        if self.db is None:
            return
        try:
            from datetime import datetime  # noqa: PLC0415

            buckets = usage or {}
            ts = now_ms()
            day = datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d")
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO llm_usage_event(ts, day, run_id, page_id, profile_id, provider, model, kind, ok, "
                    "error_code, tok_uncached_in, tok_cache_read, tok_cache_write, tok_out, tok_reasoning, "
                    "tok_total, precision, latency_ms, reasoning_effort, image_count, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        ts,
                        day,
                        run_id,
                        page_id,
                        profile_id or "legacy",
                        provider or "",
                        model or "",
                        kind,
                        1 if ok else 0,
                        error_code,
                        int(buckets.get("uncached_in") or 0),
                        int(buckets.get("cache_read") or 0),
                        int(buckets.get("cache_write") or 0),
                        int(buckets.get("out") or 0),
                        int(buckets.get("reasoning") or 0),
                        int(buckets.get("total") or 0),
                        str(buckets.get("precision") or "unknown"),
                        int(round(latency_ms)) if latency_ms is not None else None,
                        reasoning,
                        max(0, int(image_count)) if image_count is not None else None,
                        ts,
                    ),
                )
        except Exception:  # noqa: BLE001 - 埋点 best-effort
            pass

    # -- 配置 --------------------------------------------------------------
    @property
    def config(self) -> LlmConfig:
        with self._lock:
            return self._config

    def update_config(self, config: LlmConfig) -> LlmConfig:
        """保存到 `config.toml`（本地）并立刻生效；**不会发往服务器**。

        ⚠️ Key 不写进 `config.toml`：有 key → 写 `secrets.json` 的 `legacy` 条目；
        清空 → 删该条目。config.toml 只保留非敏感字段。
        """
        if config.api_key:
            self.secrets.set(LEGACY_SECRET_REF, config.api_key)
        else:
            self.secrets.delete(LEGACY_SECRET_REF)
        save_llm_config(self.data_dir, config)
        with self._lock:
            self._config = config
        return config

    def merge_update(self, payload: LlmConfigUpdate) -> LlmConfig:
        """把 PUT 的增量合并进当前配置并校验（非法 → 422）。"""
        current = self.config
        changes: dict[str, object] = {}
        if payload.provider is not None:
            changes["provider"] = normalize_provider(payload.provider)
        if payload.base_url is not None:
            changes["base_url"] = normalize_base_url(payload.base_url)
        if payload.model is not None:
            changes["model"] = normalize_model(payload.model)
        if payload.temperature is not None:
            changes["temperature"] = normalize_temperature(payload.temperature)
        if payload.think is not None:
            changes["think"] = bool(payload.think)
        if payload.timeout_s is not None:
            changes["timeout_s"] = normalize_timeout(payload.timeout_s)
        if payload.clear_api_key:
            changes["api_key"] = None
        elif payload.api_key is not None:
            changes["api_key"] = normalize_api_key(payload.api_key)
        # 这里用 dataclasses.replace（而不是 with_overrides）：清空 key 需要 None 真的写进去
        return replace(current, **changes) if changes else current

    def _effective(
        self,
        *,
        provider: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        temperature: float | None = None,
        api_key: str | None = None,
    ) -> LlmConfig:
        """合并"未保存的覆盖值"；非法配置 → 422 `LLM_CONFIG_INVALID`。"""
        current = self.config
        changes: dict[str, object] = {}
        try:
            if provider:
                changes["provider"] = normalize_provider(provider)
            if base_url:
                changes["base_url"] = normalize_base_url(base_url)
            if model:
                changes["model"] = normalize_model(model)
            if temperature is not None:
                changes["temperature"] = normalize_temperature(temperature)
            if api_key:
                changes["api_key"] = normalize_api_key(api_key)
        except LlmConfigError as exc:
            raise ApiError(422, "LLM_CONFIG_INVALID", str(exc)) from exc
        return current.with_overrides(**changes)

    # -- HTTP 底层 ---------------------------------------------------------
    def _client(self, timeout_s: float) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self.transport,
            timeout=httpx.Timeout(timeout_s),
            follow_redirects=False,
            # 与反代一致：只打配置里的那一个 LLM 端点，不跟随系统代理环境变量
            trust_env=False,
        )

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        cfg: LlmConfig,
        timeout_s: float,
        json_body: dict[str, object] | None = None,
    ) -> dict[str, object]:
        try:
            async with self._client(timeout_s) as client:
                response = await client.request(
                    method,
                    url,
                    headers=_headers(cfg.api_key),
                    json=json_body,
                )
        except httpx.TimeoutException as exc:
            raise ApiError(
                504,
                "LLM_TIMEOUT",
                f"LLM 请求超时（{timeout_s:.0f}s）：{type(exc).__name__}",
                base_url=cfg.base_url,
            ) from exc
        except httpx.TransportError as exc:
            raise ApiError(
                502,
                "LLM_UNREACHABLE",
                f"LLM 服务不可达：{type(exc).__name__}: {str(exc)[:200]}",
                base_url=cfg.base_url,
            ) from exc

        if response.status_code >= 400:
            summary = _upstream_error_summary(response)
            hint = _upstream_error_hint(
                status_code=response.status_code,
                summary=summary,
                provider=cfg.provider,
                model=cfg.model,
            )
            message = f"LLM 服务返回 HTTP {response.status_code}"
            if cfg.model:
                message += f"（模型 {str(cfg.model)[:80]}）"
            if summary:
                message += f"：{summary}"
            if hint:
                message += f"（{hint}）"
            raise ApiError(
                502,
                "LLM_UPSTREAM_ERROR",
                message,
                base_url=cfg.base_url,
                upstream_status=response.status_code,
                detail=_redact_secret_text(response.text[:500]),
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise ApiError(
                502,
                "LLM_BAD_RESPONSE",
                "LLM 返回的不是 JSON",
                base_url=cfg.base_url,
                detail=response.text[:300],
            ) from exc
        if not isinstance(data, dict):
            raise ApiError(502, "LLM_BAD_RESPONSE", "LLM 返回的 JSON 不是对象", base_url=cfg.base_url)
        return data

    # -- 健康探测 ----------------------------------------------------------
    async def _probe_models(self, cfg: LlmConfig) -> tuple[list[str], str]:
        """探测服务并取模型列表；失败抛 ApiError（由 health 转成 status）。"""
        timeout_s = min(PROBE_TIMEOUT_S, cfg.timeout_s)
        if cfg.provider == "ollama":
            data = await self._request_json("GET", f"{cfg.base_url}/api/tags", cfg=cfg, timeout_s=timeout_s)
            models: list[str] = []
            for item in data.get("models") or []:
                if not isinstance(item, dict):
                    continue
                name = item.get("name") or item.get("model")
                if name:
                    models.append(str(name))
            return models, "/api/tags"
        data = await self._request_json(
            "GET", _openai_root(cfg.base_url) + "/models", cfg=cfg, timeout_s=timeout_s
        )
        models = []
        for item in data.get("data") or []:
            if isinstance(item, dict) and item.get("id"):
                models.append(str(item["id"]))
        return models, "/v1/models"

    @staticmethod
    def _model_available(model: str, models: list[str]) -> bool | None:
        if not models:
            return None
        wanted = model.strip().lower()
        wanted_base = wanted.split(":", 1)[0]
        for name in models:
            current = name.strip().lower()
            if current == wanted or current.split(":", 1)[0] == wanted_base:
                return True
        return False

    async def health(self, overrides: LlmHealthRequest | None = None) -> dict[str, object]:
        """探测 LLM 服务：**永远返回 200 + 明确 status**，不抛 500。"""
        overrides = overrides or LlmHealthRequest()
        cfg = self._effective(
            provider=overrides.provider,
            base_url=overrides.base_url,
            model=overrides.model,
            api_key=overrides.api_key,
        )
        started = time.perf_counter()
        base: dict[str, object] = {
            "ok": False,
            "provider": cfg.provider,
            "base_url": cfg.base_url,
            "model": cfg.model,
            "configured_model": cfg.model,
            "models": [],
            "model_available": None,
            "status": "unreachable",
            "latency_ms": None,
            "message": "",
            "endpoint": None,
        }
        try:
            models, endpoint = await self._probe_models(cfg)
        except ApiError as exc:
            latency = round((time.perf_counter() - started) * 1000, 1)
            status = {
                "LLM_TIMEOUT": "timeout",
                "LLM_UNREACHABLE": "unreachable",
                "LLM_CONFIG_INVALID": "unreachable",
            }.get(exc.code, "error")
            result = dict(base)
            result.update(
                {
                    "status": status,
                    "message": exc.message,
                    "code": exc.code,
                    "latency_ms": latency,
                    "base_url": cfg.base_url,
                    "detail": (exc.extra or {}).get("detail"),
                    "upstream_status": (exc.extra or {}).get("upstream_status"),
                }
            )
            return result

        latency = round((time.perf_counter() - started) * 1000, 1)
        available = self._model_available(cfg.model, models)
        ok = available is not False
        result = dict(base)
        result.update(
            {
                "ok": ok,
                "models": models,
                "model_available": available,
                "status": "ready" if ok else "model_missing",
                "latency_ms": latency,
                "endpoint": endpoint,
                "message": "连接成功"
                if ok
                else f"服务可达，但模型列表里没有 {cfg.model}（可在下拉里换一个）",
                "code": None,
            }
        )
        return result

    # -- 模型商管理（profiles）：拉模型 / 测试连接 / 对话 ---------------------
    def _resolve_draft_or_raise(self, draft: ProfileDraftRequest) -> dict[str, Any]:
        try:
            return self.profiles.resolve_draft(draft)
        except ProfileValidationError as exc:
            raise ApiError(422, "LLM_PROFILE_INVALID", str(exc)) from exc
        except ProfileNotFoundError as exc:
            raise ApiError(404, "LLM_PROFILE_NOT_FOUND", str(exc)) from exc

    @staticmethod
    def _missing_key_response(spec: ProviderSpec, base_url: str, model: str | None, *, action: str) -> dict[str, object]:
        return {
            "ok": False,
            "status": "failed",
            "code": "LLM_API_KEY_MISSING",
            "http_status": 0,
            "message": f"{spec.display_name} 需要 API Key：请先在配置里填写（只保存在本机 secrets.json，不上传服务器）",
            "detail": None,
            "latency_ms": 0.0,
            "content": "",
            "thinking": "",
            "model": model,
            "provider": spec.id,
            "provider_name": spec.display_name,
            "base_url": base_url,
            "endpoint": None,
            "think_sent": None,
            "models": [],
            "total": 0,
            "action": action,
        }

    async def _profile_request(
        self,
        *,
        spec: ProviderSpec,
        base_url: str,
        api_key: str | None,
        model: str,
        request: LlmChatRequest,
        params: dict[str, Any],
        reasoning: str = "off",
        extra_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout_s: float = 120.0,
        max_tokens_override: int | None = None,
    ) -> tuple[dict[str, object], str, dict[str, object], float, str | None]:
        """发一次 profile 请求（含 400 兼容重试）；返回 `(data, endpoint, payload, latency_ms, fallback)`。"""
        payload, endpoint = build_profile_payload(
            spec,
            model=model,
            request=request,
            params=params,
            reasoning=reasoning,
            extra_body=extra_body,
            max_tokens_override=max_tokens_override,
        )
        if spec.api == "ollama":
            url = ollama_url(base_url, endpoint)
        elif spec.api == "anthropic":
            url = anthropic_messages_url(base_url)
        else:
            url = openai_chat_url(base_url)
        headers = build_provider_headers(spec, api_key, extra_headers)

        fallback: str | None = None
        started = time.perf_counter()
        current_payload = payload
        allowed_retry = True
        while True:
            try:
                async with self._client(timeout_s) as client:
                    response = await client.request("POST", url, headers=headers, json=current_payload)
            except httpx.TimeoutException as exc:
                raise ApiError(
                    504,
                    "LLM_TIMEOUT",
                    f"LLM 请求超时（{timeout_s:.0f}s）：{type(exc).__name__}",
                    base_url=base_url,
                ) from exc
            except httpx.TransportError as exc:
                raise ApiError(
                    502,
                    "LLM_UNREACHABLE",
                    f"LLM 服务不可达：{type(exc).__name__}: {str(exc)[:200]}",
                    base_url=base_url,
                ) from exc
            if response.status_code < 400:
                break
            # 400 兼容重试（按调研建议）：
            # * OpenAI 推理模型可能拒绝自定义 temperature/top_p → 去掉采样参数重试
            # * Anthropic 部分模型不接受 thinking.disabled → 去掉 thinking/output_config 重试
            retry_payload: dict[str, object] | None = None
            retry_reason: str | None = None
            if allowed_retry and response.status_code == 400:
                if spec.api == "openai" and (
                    "temperature" in current_payload or "top_p" in current_payload
                ):
                    retry_payload = {
                        key: value
                        for key, value in current_payload.items()
                        if key not in {"temperature", "top_p"}
                    }
                    retry_reason = "removed_sampling"
                elif spec.api == "anthropic" and "thinking" in current_payload:
                    retry_payload = {
                        key: value
                        for key, value in current_payload.items()
                        if key not in {"thinking", "output_config"}
                    }
                    retry_reason = "removed_thinking"
            if retry_payload is None:
                summary = _upstream_error_summary(response)
                hint = _upstream_error_hint(
                    status_code=response.status_code, summary=summary, provider=spec.id, model=model
                )
                message = f"LLM 服务返回 HTTP {response.status_code}"
                if model:
                    message += f"（模型 {str(model)[:80]}）"
                if summary:
                    message += f"：{summary}"
                if hint:
                    message += f"（{hint}）"
                raise ApiError(
                    502,
                    "LLM_UPSTREAM_ERROR",
                    message,
                    base_url=base_url,
                    upstream_status=response.status_code,
                    detail=_redact_secret_text(response.text[:500]),
                )
            allowed_retry = False
            current_payload = retry_payload
            fallback = retry_reason
            started = time.perf_counter()
        latency = round((time.perf_counter() - started) * 1000, 1)
        try:
            data = response.json()
        except ValueError as exc:
            raise ApiError(
                502,
                "LLM_BAD_RESPONSE",
                "LLM 返回的不是 JSON",
                base_url=base_url,
                detail=response.text[:300],
            ) from exc
        if not isinstance(data, dict):
            raise ApiError(502, "LLM_BAD_RESPONSE", "LLM 返回的 JSON 不是对象", base_url=base_url)
        return data, endpoint, current_payload, latency, fallback

    async def fetch_models(self, draft: ProfileDraftRequest) -> dict[str, object]:
        """拉模型列表（含视觉判定）：Ollama `/api/tags` + `/api/show` capabilities；其余 `/models`。

        **失败也返回 200 + `ok:false`**（前端据此提示"可手填降级"），不抛 500。
        """
        resolved = self._resolve_draft_or_raise(draft)
        spec: ProviderSpec = resolved["spec"]
        provider = spec.id
        base_url = resolved["base_url"]
        api_key = resolved["api_key"]
        started = time.perf_counter()
        base: dict[str, object] = {
            "ok": False,
            "provider": provider,
            "provider_name": spec.display_name,
            "base_url": base_url,
            "endpoint": None,
            "latency_ms": None,
            "models": [],
            "total": 0,
            "code": None,
            "message": "",
            "detail": None,
            "upstream_status": None,
        }
        api_key_error = resolved.get("api_key_error")
        if api_key_error:
            base.update(
                {
                    "ok": False,
                    "status": "failed",
                    "code": "LLM_API_KEY_UNDECRYPTABLE",
                    "message": (
                        "已保存的 API Key 无法解密（可能换了 Windows 用户/机器，或密钥文件被改动）："
                        "请重新填写；不会自动清除原 Key"
                    ),
                    "latency_ms": 0.0,
                }
            )
            return base
        if spec.auth in {"bearer", "x-api-key"} and not api_key:
            base.update(self._missing_key_response(spec, base_url, None, action="fetch_models"))
            base["latency_ms"] = 0.0
            return base
        headers = build_provider_headers(spec, api_key, resolved["extra_headers"])
        try:
            if spec.model_list == "ollama-tags":
                data = await self._fetch_json("GET", ollama_url(base_url, "/api/tags"), headers, min(PROBE_TIMEOUT_S, 15))
                raw_models = data.get("models") if isinstance(data.get("models"), list) else []
                entries: list[dict[str, object]] = []
                names: list[str] = []
                for item in raw_models:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or item.get("model") or "").strip()
                    if not name:
                        continue
                    names.append(name)
                    details = item.get("details") if isinstance(item.get("details"), dict) else {}
                    efforts, effort_default = reasoning_efforts_for_model("ollama", name)
                    entries.append(
                        {
                            "id": name,
                            "name": None,
                            "input": ["text"],
                            "input_source": "unknown",
                            "vision": None,
                            "reasoning_efforts": efforts,
                            "reasoning_default": effort_default,
                            "capabilities": [],
                            "size_bytes": _int_or_none(item.get("size")),
                            "family": details.get("family"),
                            "parameter_size": details.get("parameter_size"),
                            "quantization_level": details.get("quantization_level"),
                            "modified_at": item.get("modified_at"),
                            "context_window": None,
                            "max_tokens": None,
                        }
                    )
                # /api/show → capabilities（vision 的权威信号）+ 上下文长度；并发 8
                semaphore = asyncio.Semaphore(8)

                async def _show(name: str) -> tuple[str, list[str] | None, int | None]:
                    async with semaphore:
                        try:
                            shown = await self._fetch_json(
                                "POST",
                                ollama_url(base_url, "/api/show"),
                                headers,
                                min(PROBE_TIMEOUT_S, 15),
                                json_body={"model": name},
                            )
                        except ApiError:
                            return name, None, None
                        caps = shown.get("capabilities")
                        caps_list = [str(cap) for cap in caps] if isinstance(caps, list) else []
                        model_info = shown.get("model_info") if isinstance(shown.get("model_info"), dict) else {}
                        context_window: int | None = None
                        for info_key, info_value in model_info.items():
                            if "context_length" in str(info_key).lower():
                                parsed = _int_or_none(info_value)
                                if parsed is not None and (context_window is None or parsed > context_window):
                                    context_window = parsed
                        return name, caps_list, context_window

                probed = {
                    name: (caps, ctx)
                    for name, caps, ctx in await asyncio.gather(*[_show(name) for name in names])
                }
                for entry in entries:
                    caps, ctx = probed.get(str(entry["id"]), (None, None))
                    if caps is None:  # 单模型 show 失败 → 待检测，不拖垮整表
                        entry["input"] = ["text"]
                        entry["input_source"] = "unknown"
                        entry["vision"] = None
                        entry["capabilities"] = []
                        # 未探测到 thinking → 仍给完整词表让用户自行决定（请求时会校验）
                        entry["reasoning_efforts"] = ["off", "on"]
                        entry["reasoning_default"] = "off"
                        continue
                    vision = "vision" in caps
                    entry["capabilities"] = caps
                    entry["input"] = ["text", "image"] if vision else ["text"]
                    entry["input_source"] = "probed"
                    entry["vision"] = vision
                    efforts, effort_default = reasoning_efforts_for_model("ollama", str(entry["id"]), caps)
                    entry["reasoning_efforts"] = efforts
                    entry["reasoning_default"] = effort_default
                    entry["context_window"] = ctx
                models = entries
                endpoint = "/api/tags"
            elif spec.model_list == "anthropic-models":
                data = await self._fetch_json("GET", anthropic_models_url(base_url), headers, min(PROBE_TIMEOUT_S, 15))
                raw_models = data.get("data") if isinstance(data.get("data"), list) else []
                models = []
                for item in raw_models:
                    if not isinstance(item, dict) or not item.get("id"):
                        continue
                    model_id = str(item["id"])
                    vision, source = resolve_vision("anthropic", model_id)
                    efforts, effort_default = reasoning_efforts_for_model("anthropic", model_id)
                    models.append(
                        {
                            "id": model_id,
                            "name": item.get("display_name"),
                            "input": ["text", "image"] if vision is True else ["text"],
                            "input_source": source if source == "declared" else "unknown",
                            "vision": vision if source == "declared" else None,
                            "reasoning_efforts": efforts,
                            "reasoning_default": effort_default,
                            "context_window": _int_or_none(item.get("max_input_tokens")),
                            "max_tokens": _int_or_none(item.get("max_tokens")),
                            "max_input_tokens": item.get("max_input_tokens"),
                        }
                    )
                endpoint = "/v1/models"
            else:
                data = await self._fetch_json("GET", openai_models_url(base_url), headers, min(PROBE_TIMEOUT_S, 15))
                raw_models = data.get("data") if isinstance(data.get("data"), list) else []
                models = []
                for item in raw_models:
                    if not isinstance(item, dict) or not item.get("id"):
                        continue
                    model_id = str(item["id"])
                    vision, source = resolve_vision(provider, model_id)
                    efforts, effort_default = reasoning_efforts_for_model(provider, model_id)
                    models.append(
                        {
                            "id": model_id,
                            "name": None,
                            "input": ["text", "image"] if vision is True else ["text"],
                            "input_source": source if source == "declared" else "unknown",
                            "vision": vision if source == "declared" else None,
                            "reasoning_efforts": efforts,
                            "reasoning_default": effort_default,
                            "owned_by": item.get("owned_by"),
                            "context_window": None,
                            "max_tokens": None,
                        }
                    )
                endpoint = "/models"
        except ApiError as exc:
            base.update(
                {
                    "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                    "code": exc.code,
                    "message": exc.message,
                    "detail": (exc.extra or {}).get("detail"),
                    "upstream_status": (exc.extra or {}).get("upstream_status"),
                }
            )
            return base
        models.sort(key=lambda item: str(item.get("id", "")).lower())
        for entry in models:  # 新获取的候选**默认不勾选**（用户拍板；由用户在弹窗里勾）
            entry.setdefault("checked", False)
        base.update(
            {
                "ok": True,
                "endpoint": endpoint,
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "models": models,
                "total": len(models),
                "message": f"获取到 {len(models)} 个模型（默认不勾选，请自行勾选）",
                "code": None,
            }
        )
        return base

    async def _fetch_json(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        timeout_s: float,
        json_body: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """profile 探测用的轻量 JSON 请求（失败抛 ApiError，由调用方归类）。"""
        if not headers.get("Authorization") and not headers.get("x-api-key"):
            # ollama / 无鉴权：保持最小头
            headers = {key: value for key, value in headers.items() if key != "Authorization"}
        try:
            async with self._client(timeout_s) as client:
                response = await client.request(method, url, headers=headers, json=json_body)
        except httpx.TimeoutException as exc:
            raise ApiError(
                504, "LLM_TIMEOUT", f"LLM 探测超时（{timeout_s:.0f}s）：{type(exc).__name__}", base_url=url
            ) from exc
        except httpx.TransportError as exc:
            raise ApiError(
                502,
                "LLM_UNREACHABLE",
                f"LLM 服务不可达：{type(exc).__name__}: {str(exc)[:200]}",
                base_url=url,
            ) from exc
        if response.status_code >= 400:
            summary = _upstream_error_summary(response)
            message = f"LLM 服务返回 HTTP {response.status_code}"
            if summary:
                message += f"：{summary}"
            raise ApiError(
                502,
                "LLM_UPSTREAM_ERROR",
                message,
                upstream_status=response.status_code,
                detail=_redact_secret_text(response.text[:500]),
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise ApiError(502, "LLM_BAD_RESPONSE", "LLM 返回的不是 JSON", detail=response.text[:300]) from exc
        if not isinstance(data, dict):
            raise ApiError(502, "LLM_BAD_RESPONSE", "LLM 返回的 JSON 不是对象")
        return data

    async def test_profile(self, draft: ProfileDraftRequest) -> dict[str, object]:
        """测试一个（已保存或草稿）模型商配置：真发一条短请求，返回延迟 + 返回内容。

        失败也返回 200 + `ok:false`（与老 `/llm/test` 同语义）。
        """
        resolved = self._resolve_draft_or_raise(draft)
        spec: ProviderSpec = resolved["spec"]
        base_url = resolved["base_url"]
        api_key = resolved["api_key"]
        api_key_error = resolved.get("api_key_error")
        model = resolved["model"]
        reasoning = str(resolved["reasoning"])
        profile: Profile | None = resolved["profile"]
        params = dict(resolved["params"])
        started = time.perf_counter()
        meta = {
            "profile_id": profile.id if profile else None,
            "profile_alias": profile.alias if profile else None,
            "provider": spec.id,
            "provider_name": spec.display_name,
            "base_url": base_url,
            "model": model,
            "reasoning": reasoning,
        }
        if not model:
            return {
                **meta,
                "ok": False,
                "status": "failed",
                "code": "LLM_NO_MODEL",
                "http_status": 0,
                "message": "请先获取并勾选一个模型（或手填一个模型），再测试连接",
                "detail": None,
                "latency_ms": 0.0,
                "content": "",
                "thinking": "",
                "endpoint": None,
                "think_sent": None,
                "usage": {},
                "note": None,
                "fallback_retry": None,
            }
        if api_key_error:
            return {
                **meta,
                "ok": False,
                "status": "failed",
                "code": "LLM_API_KEY_UNDECRYPTABLE",
                "http_status": 0,
                "message": "已保存的 API Key 无法解密（可能换了 Windows 用户/机器，或密钥文件被改动）：请重新填写；不会自动清除原 Key",
                "detail": None,
                "latency_ms": 0.0,
                "content": "",
                "thinking": "",
                "endpoint": None,
                "think_sent": None,
                "usage": {},
                "note": None,
                "fallback_retry": None,
            }
        if spec.auth in {"bearer", "x-api-key"} and not api_key:
            return {
                **meta,
                "ok": False,
                "status": "failed",
                "code": "LLM_API_KEY_MISSING",
                "http_status": 0,
                "message": f"{spec.display_name} 需要 API Key：请先填写（只保存在本机 secrets.json，不上传服务器）",
                "detail": None,
                "latency_ms": 0.0,
                "content": "",
                "thinking": "",
                "endpoint": None,
                "think_sent": None,
                "usage": {},
                "note": None,
                "fallback_retry": None,
            }
        timeout_s = min(float(params.get("timeout_s") or 120), MAX_TIMEOUT_S)
        request = LlmChatRequest(prompt=TEST_PROMPT)
        try:
            data, endpoint, payload, latency, fallback = await self._profile_request(
                spec=spec,
                base_url=base_url,
                api_key=api_key,
                model=model,
                request=request,
                params=params,
                reasoning=reasoning,
                extra_body=resolved["extra_body"],
                extra_headers=resolved["extra_headers"],
                timeout_s=timeout_s,
                max_tokens_override=TEST_NUM_PREDICT,
            )
        except ApiError as exc:
            latency_ms = round((time.perf_counter() - started) * 1000, 1)
            if exc.code != "LLM_API_KEY_MISSING":
                self._record_usage(
                    profile_id=profile.id if profile else "draft",
                    provider=spec.id,
                    model=model or "",
                    usage=None,
                    latency_ms=latency_ms,
                    ok=False,
                    error_code=exc.code,
                    kind="test",
                    reasoning=reasoning,
                    image_count=0,
                )
            return {
                **meta,
                "ok": False,
                "status": "failed",
                "code": exc.code,
                "http_status": exc.status_code,
                "message": exc.message,
                "detail": (exc.extra or {}).get("detail"),
                "latency_ms": latency_ms,
                "content": "",
                "thinking": "",
                "endpoint": None,
                "think_sent": None,
                "usage": {},
                "note": None,
                "fallback_retry": None,
            }
        result = normalize_profile_response(spec, endpoint, data)
        payload_len = len(json.dumps(payload, ensure_ascii=False)) if payload else 0
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        self._record_usage(
            profile_id=profile.id if profile else "draft",
            provider=spec.id,
            model=str(result.get("model") or model),
            usage=result.get("usage") if isinstance(result.get("usage"), dict) else None,
            latency_ms=latency_ms,
            ok=True,
            kind="test",
            reasoning=reasoning,
            image_count=0,
        )
        return {
            **meta,
            "ok": True,
            "status": "ready",
            "code": None,
            "http_status": 200,
            "message": "连接成功",
            "detail": None,
            "latency_ms": latency_ms,
            "content": result.get("content", ""),
            "thinking": result.get("thinking", ""),
            "model": result.get("model") or model,
            "endpoint": endpoint,
            "think_sent": payload.get("think"),
            "usage": result.get("usage", {}),
            "note": result.get("note"),
            "fallback_retry": fallback,
            "payload_bytes": payload_len,
        }

    async def fetch_models_for(self, draft: ProfileDraftRequest) -> dict[str, object]:
        """`fetch_models` 的别名（API 层用；保证语义清晰）。"""
        return await self.fetch_models(draft)

    def _prepare_profile_call(self, request: LlmChatRequest) -> _ProfileCall:
        """解析一次 profile 调用所需的全部上下文（profile / spec / model / reasoning / key / params / timeout）。"""
        assert request.profile_id is not None
        try:
            pid = parse_profile_id(request.profile_id)
        except ProfileValidationError as exc:
            raise ApiError(400, "LLM_PROFILE_ID_INVALID", str(exc)) from exc
        profile = self.profiles.get(pid)
        if profile is None:
            raise ApiError(404, "LLM_PROFILE_NOT_FOUND", f"模型商配置不存在: {request.profile_id}")
        if not profile.enabled:
            raise ApiError(409, "LLM_PROFILE_DISABLED", f"模型商配置已停用: {profile.alias}")
        spec = get_provider(profile.provider)
        checked = profile.checked_models()
        model = (request.model or "").strip() or (checked[0].id if checked else None)
        if not model:
            raise ApiError(
                422,
                "LLM_NO_MODEL",
                f"配置「{profile.alias}」还没有勾选模型：请先获取并勾选模型，或在请求里指定 model",
            )
        model_entry = profile.find_model(model)
        # 推理档位（模型级）：请求显式 > 模型行默认 > 厂商默认；校验在该厂商允许词表内
        reasoning = (request.reasoning or "").strip() or None
        if reasoning is None:
            if model_entry is not None and model_entry.reasoning_default:
                reasoning = model_entry.reasoning_default
            else:
                _, auto_default = reasoning_efforts_for_model(spec.id, model)
                reasoning = auto_default
        if reasoning not in spec.reasoning_options:
            raise ApiError(
                422,
                "LLM_REASONING_INVALID",
                f"{spec.short_name} 的推理档位只支持 {list(spec.reasoning_options)}，收到 {reasoning!r}",
            )
        key_read = self.secrets.read(profile_secret_ref(profile.id))
        api_key = key_read.value
        if key_read.present and key_read.error:
            raise ApiError(
                422,
                "LLM_API_KEY_UNDECRYPTABLE",
                "已保存的 API Key 无法解密（可能换了 Windows 用户/机器，或密钥文件被改动）：请重新填写；不会自动清除原 Key",
            )
        if spec.auth in {"bearer", "x-api-key"} and not api_key:
            raise ApiError(
                422,
                "LLM_API_KEY_MISSING",
                f"{spec.display_name} 需要 API Key：请在配置里填写（只存本机 secrets.json）",
            )
        params = dict(profile.params)
        if request.temperature is not None:
            params["temperature"] = request.temperature
        if request.num_predict is not None:
            params["max_tokens"] = request.num_predict
        timeout_s = min(float(request.timeout_s or params.get("timeout_s") or 120), MAX_TIMEOUT_S)
        return _ProfileCall(
            profile=profile,
            spec=spec,
            model=model,
            reasoning=reasoning,
            api_key=api_key,
            params=params,
            timeout_s=timeout_s,
        )

    async def _chat_profile(self, request: LlmChatRequest) -> dict[str, object]:
        """按 `profile_id`（+ 可选 `model` / `reasoning`）发起对话：快捷切换真正生效的后端路径。"""
        call = self._prepare_profile_call(request)
        profile, spec, model, reasoning = call.profile, call.spec, call.model, call.reasoning
        api_key, params, timeout_s = call.api_key, call.params, call.timeout_s
        started = time.perf_counter()
        try:
            data, endpoint, payload, latency, fallback = await self._profile_request(
                spec=spec,
                base_url=profile.base_url,
                api_key=api_key,
                model=model,
                request=request,
                params=params,
                reasoning=reasoning,
                extra_body=profile.extra_body,
                extra_headers=profile.extra_headers,
                timeout_s=timeout_s,
            )
        except ApiError as exc:
            self._record_usage(
                profile_id=profile.id,
                provider=spec.id,
                model=model,
                usage=None,
                latency_ms=(time.perf_counter() - started) * 1000,
                ok=False,
                error_code=exc.code,
                kind=request.usage_kind or "other",
                reasoning=reasoning,
                run_id=request.run_id,
                page_id=request.page_id,
                image_count=len(request.images or []),
            )
            raise
        result = normalize_profile_response(spec, endpoint, data)
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        self._record_usage(
            profile_id=profile.id,
            provider=spec.id,
            model=str(result.get("model") or model),
            usage=result.get("usage") if isinstance(result.get("usage"), dict) else None,
            latency_ms=latency_ms,
            ok=True,
            kind=request.usage_kind or "other",
            reasoning=reasoning,
            run_id=request.run_id,
            page_id=request.page_id,
            image_count=len(request.images or []),
        )
        result.update(
            self._profile_common_fields(
                profile=profile,
                spec=spec,
                model=model,
                resolved_model=result.get("model"),
                params=params,
                reasoning=reasoning,
                endpoint=endpoint,
                latency_ms=latency_ms,
                payload=payload,
                fallback_retry=fallback,
            )
        )
        return result

    @staticmethod
    def _profile_common_fields(
        *,
        profile: Profile,
        spec: ProviderSpec,
        model: str,
        resolved_model: object,
        params: dict[str, Any],
        reasoning: str,
        endpoint: str,
        latency_ms: float,
        payload: dict[str, object],
        fallback_retry: str | None,
    ) -> dict[str, object]:
        """profile 调用（非流式 / 流式）共用的结果元信息（字段口径与旧 `_chat_profile` 完全一致）。"""
        return {
            "ok": True,
            "provider": spec.id,
            "provider_name": spec.display_name,
            "base_url": profile.base_url,
            "endpoint": endpoint,
            "model": resolved_model or model,
            "latency_ms": latency_ms,
            "think": payload.get("think"),
            "think_sent": payload.get("think"),
            "temperature": params.get("temperature"),
            "reasoning": reasoning,
            "reasoning_effort": reasoning,
            "profile_id": profile.id,
            "profile_alias": profile.alias,
            "fallback_retry": fallback_retry,
        }

    # -- 真流式（task-62）：OpenAI 兼容 SSE --------------------------------
    async def _emit_delta(
        self,
        on_delta: DeltaCallback | None,
        kind: str,
        text: str,
        stats: _StreamStats | None = None,
        *,
        propagate_abort: bool = True,
    ) -> None:
        """发一次进度回调。

        普通异常吞掉（回调/进度写入失败不能破坏 LLM 请求）；`LlmStreamAborted` 例外——它是
        调用方约定的快速取消哨兵，会立刻向上传播并关闭流。支持同步或 async 回调。
        """
        if stats is not None:
            stats.delta_events += 1
        if on_delta is None:
            return
        try:
            outcome = on_delta(kind, text)
            if inspect.isawaitable(outcome):
                await outcome
        except LlmStreamAborted:
            if propagate_abort:
                raise
        except Exception:  # noqa: BLE001, S110 - 进度回调 best-effort，绝不破坏请求
            pass

    @staticmethod
    def _cancel_requested(should_cancel: Callable[[], bool] | None) -> bool:
        """取消探测 best-effort：探测回调自身异常按「未取消」处理。"""
        if should_cancel is None:
            return False
        try:
            return bool(should_cancel())
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _stream_payload_error(
        exc: SsePayloadError, *, provider: str, model: str, base_url: str
    ) -> ApiError:
        summary = _redact_secret_text(exc.summary or "")
        message = f"LLM 流式响应错误：{exc.message}"
        if model:
            message += f"（模型 {str(model)[:80]}）"
        if summary:
            message += f"：{summary[:240]}"
        return ApiError(
            502,
            "LLM_STREAM_ERROR",
            message,
            base_url=base_url,
            detail=summary[:500],
            stream_event=exc.event,
            provider=provider,
        )

    async def _openai_stream_once(
        self,
        *,
        url: str,
        headers: dict[str, str],
        payload: dict[str, object],
        provider: str,
        model: str,
        base_url: str,
        timeout_s: float,
        started: float,
        on_delta: DeltaCallback | None,
        should_cancel: Callable[[], bool] | None,
        first_token_timeout_s: float | None,
        first_content_timeout_s: float | None,
        max_duration_s: float | None,
    ) -> tuple[OpenAIStreamAccumulator | dict[str, object], _StreamStats]:
        """发一次流式 HTTP 请求并消费响应。

        * 正常 SSE → 返回 `(OpenAIStreamAccumulator, stats)`（delta 已通过 `on_delta` 回调）；
        * 上游忽略 `stream=true`、返回完整 JSON → 返回 `(data, stats)`（由调用方按非流式归一化）；
        * HTTP 4xx/5xx 在收到任何 delta 之前 → 抛 `_StreamHttpRejected`（调用方决定重试/回退/报错）；
        * 流内错误 / 数据损坏 / 断流 / 超时 → `ApiError`；取消 → `LlmStreamAborted` / `CancelledError`。

        `timeout_s` = 连接/写入/两次读之间的空闲超时（**不是**总时长上限）；总时长上限用
        `max_duration_s`，首增量/首正文超时用 `first_token_timeout_s` / `first_content_timeout_s`。
        """
        state = OpenAIStreamAccumulator()
        stats = _StreamStats()
        first_token_deadline = started + first_token_timeout_s if first_token_timeout_s is not None else None
        first_content_deadline = (
            started + first_content_timeout_s if first_content_timeout_s is not None else None
        )
        total_deadline = started + max_duration_s if max_duration_s is not None else None
        last_activity = time.perf_counter()
        entered = False

        def timeout_error(kind: str) -> ApiError:
            detail = f"已收正文 {state.content_len} 字符 / 思考 {state.thinking_len} 字符"
            if kind == "first_token":
                message = (
                    f"LLM 流式响应首个增量超时（{first_token_timeout_s:g}s 内未收到 content/reasoning）"
                )
            elif kind == "first_content":
                message = f"LLM 流式响应首个正文超时（{first_content_timeout_s:g}s 内未收到 content）；{detail}"
            elif kind == "total":
                message = f"LLM 流式响应总时长超过上限（{max_duration_s:g}s）；{detail}"
            else:
                message = f"LLM 流式响应空闲超时（{timeout_s:g}s 无新数据）；{detail}"
            return ApiError(
                504,
                "LLM_TIMEOUT",
                message,
                base_url=base_url,
                timeout_kind=kind,
                content_chars=state.content_len,
                thinking_chars=state.thinking_len,
            )

        async def handle_event(event: SseEvent) -> None:
            data = (event.data or "").strip()
            if not data:
                return
            if data == "[DONE]":
                state.saw_done = True
                return
            stats.stream_events += 1
            try:
                deltas, done = state.consume(data, event=event.event)
            except SsePayloadError as exc:
                raise self._stream_payload_error(
                    exc, provider=provider, model=model, base_url=base_url
                ) from None
            for kind, text in deltas:
                now = time.perf_counter()
                if kind == "content":
                    if stats.first_content_ms is None:
                        stats.first_content_ms = round((now - started) * 1000, 1)
                elif kind == "reasoning" and stats.first_reasoning_ms is None:
                    stats.first_reasoning_ms = round((now - started) * 1000, 1)
                stats.saw_delta = True
                await self._emit_delta(on_delta, kind, text, stats)
                if self._cancel_requested(should_cancel):
                    raise LlmStreamAborted("cancelled")
            if done:
                state.saw_done = True

        async with self._client(timeout_s) as client:
            try:
                async with client.stream("POST", url, headers=headers, json=payload) as response:
                    entered = True
                    if response.status_code >= 400:
                        await response.aread()
                        summary = _upstream_error_summary(response)
                        hint = _upstream_error_hint(
                            status_code=response.status_code, summary=summary, provider=provider, model=model
                        )
                        message = f"LLM 服务返回 HTTP {response.status_code}"
                        if model:
                            message += f"（模型 {str(model)[:80]}）"
                        if summary:
                            message += f"：{summary}"
                        if hint:
                            message += f"（{hint}）"
                        raise _StreamHttpRejected(
                            status_code=response.status_code,
                            summary=summary,
                            hint=hint,
                            message=message,
                            detail=_redact_secret_text(response.text[:500]),
                        )
                    content_type = (response.headers.get("content-type") or "").lower()
                    if "text/event-stream" not in content_type:
                        # 容错：有的网关忽略 stream=true 直接回完整 JSON（或 content-type 标错）。
                        body = await response.aread()
                        parsed: object = None
                        try:
                            parsed = json.loads(body.decode("utf-8", errors="replace"))
                        except ValueError:
                            parsed = None
                        if isinstance(parsed, dict):
                            if parsed.get("error"):
                                summary = _redact_secret_text(_stream_error_summary(parsed))
                                raise ApiError(
                                    502,
                                    "LLM_UPSTREAM_ERROR",
                                    f"LLM 返回 HTTP 200 但 body 是错误：{summary[:240]}",
                                    base_url=base_url,
                                    detail=summary[:500],
                                )
                            return parsed, stats
                        decoder = SseDecoder()
                        try:
                            events = decoder.feed(body)
                            events.extend(decoder.finish())
                        except ValueError as exc:
                            raise ApiError(
                                502, "LLM_STREAM_ERROR", f"LLM 流式响应解析失败：{exc}", base_url=base_url
                            ) from exc
                        for event in events:
                            await handle_event(event)
                            if state.saw_done:
                                break
                        if stats.stream_events == 0 and not state.saw_done and state.finish_reason is None:
                            snippet = _redact_secret_text(body.decode("utf-8", errors="replace")[:240])
                            raise ApiError(
                                502,
                                "LLM_BAD_RESPONSE",
                                f"LLM 流式响应既不是 SSE（text/event-stream）也不是 JSON：{snippet or '空响应'}",
                                base_url=base_url,
                                detail=snippet,
                            )
                        return state, stats
                    decoder = SseDecoder()
                    iterator = response.aiter_bytes()
                    while True:
                        now = time.perf_counter()
                        deadlines: list[tuple[str, float]] = [("idle", last_activity + timeout_s)]
                        if first_token_deadline is not None and not stats.saw_delta:
                            deadlines.append(("first_token", first_token_deadline))
                        if first_content_deadline is not None and stats.first_content_ms is None:
                            deadlines.append(("first_content", first_content_deadline))
                        if total_deadline is not None:
                            deadlines.append(("total", total_deadline))
                        wait_kind, deadline = min(deadlines, key=lambda item: item[1])
                        wait = deadline - now
                        if wait <= 0:
                            raise timeout_error(wait_kind)
                        try:
                            chunk = await asyncio.wait_for(anext(iterator), timeout=wait)
                        except StopAsyncIteration:
                            break
                        except TimeoutError:
                            raise timeout_error(wait_kind) from None
                        except httpx.TimeoutException as exc:
                            raise ApiError(
                                504,
                                "LLM_TIMEOUT",
                                f"LLM 流式响应超时（{timeout_s:g}s 无新数据）：{type(exc).__name__}",
                                base_url=base_url,
                                timeout_kind="idle",
                                content_chars=state.content_len,
                                thinking_chars=state.thinking_len,
                            ) from exc
                        if not chunk:
                            continue
                        last_activity = time.perf_counter()
                        if self._cancel_requested(should_cancel):
                            raise LlmStreamAborted("cancelled")
                        try:
                            fed = decoder.feed(chunk)
                        except ValueError as exc:
                            raise ApiError(
                                502, "LLM_STREAM_ERROR", f"LLM 流式响应解析失败：{exc}", base_url=base_url
                            ) from exc
                        for event in fed:
                            await handle_event(event)
                            if state.saw_done:
                                break
                        if state.saw_done:
                            break
                    if not state.saw_done:
                        try:
                            tail_events = decoder.finish()
                        except ValueError as exc:
                            raise ApiError(
                                502, "LLM_STREAM_ERROR", f"LLM 流式响应解析失败：{exc}", base_url=base_url
                            ) from exc
                        for event in tail_events:
                            await handle_event(event)
                            if state.saw_done:
                                break
                    return state, stats
            except _StreamHttpRejected:
                raise
            except (ApiError, LlmStreamAborted, asyncio.CancelledError):
                raise
            except httpx.TimeoutException as exc:
                raise ApiError(
                    504,
                    "LLM_TIMEOUT",
                    f"LLM 流式请求超时（{timeout_s:g}s）：{type(exc).__name__}",
                    base_url=base_url,
                    timeout_kind="idle",
                ) from exc
            except httpx.HTTPError as exc:
                if not entered:
                    raise ApiError(
                        502,
                        "LLM_UNREACHABLE",
                        f"LLM 服务不可达：{type(exc).__name__}: {str(exc)[:200]}",
                        base_url=base_url,
                    ) from exc
                raise ApiError(
                    502,
                    "LLM_STREAM_ERROR",
                    f"LLM 流式响应中断：{type(exc).__name__}: {str(exc)[:200]}",
                    base_url=base_url,
                    content_chars=state.content_len,
                    thinking_chars=state.thinking_len,
                ) from exc

    async def _run_stream_attempts(
        self,
        *,
        url: str,
        headers: dict[str, str],
        payloads: list[dict[str, object]],
        provider: str,
        model: str,
        base_url: str,
        timeout_s: float,
        started: float,
        on_delta: DeltaCallback | None,
        should_cancel: Callable[[], bool] | None,
        first_token_timeout_s: float | None,
        first_content_timeout_s: float | None,
        max_duration_s: float | None,
    ) -> _StreamAttemptOutcome:
        """按 `payloads` 顺序尝试流式（第一个含 stream_options，第二个去掉）；决定重试/回退/报错。

        * 400 且还有备用 payload（去 stream_options）→ 重试一次流式（`fallback_retry='removed_stream_options'`）；
        * 仍是 400 或其它可回退状态（`STREAM_FALLBACK_STATUSES`）→ 返回 `mode='rejected'`（调用方回退非流式）；
        * 其它 4xx/5xx → `LLM_UPSTREAM_ERROR`（不重试，不重复计费）。
        """
        fallback_retry: str | None = None
        for index, payload in enumerate(payloads):
            try:
                outcome, stats = await self._openai_stream_once(
                    url=url,
                    headers=headers,
                    payload=payload,
                    provider=provider,
                    model=model,
                    base_url=base_url,
                    timeout_s=timeout_s,
                    started=started,
                    on_delta=on_delta,
                    should_cancel=should_cancel,
                    first_token_timeout_s=first_token_timeout_s,
                    first_content_timeout_s=first_content_timeout_s,
                    max_duration_s=max_duration_s,
                )
            except _StreamHttpRejected as rejected:
                if rejected.status_code == 400 and index + 1 < len(payloads):
                    fallback_retry = "removed_stream_options"
                    continue
                if rejected.status_code in STREAM_FALLBACK_STATUSES:
                    return _StreamAttemptOutcome(
                        mode="rejected",
                        stats=_StreamStats(),
                        fallback_reason=f"stream_http_{rejected.status_code}",
                        fallback_detail=rejected.summary or rejected.message,
                        fallback_retry=fallback_retry,
                    )
                raise ApiError(
                    502,
                    "LLM_UPSTREAM_ERROR",
                    rejected.message,
                    base_url=base_url,
                    upstream_status=rejected.status_code,
                    detail=rejected.detail,
                ) from None
            if isinstance(outcome, OpenAIStreamAccumulator):
                return _StreamAttemptOutcome(
                    mode="sse", stats=stats, state=outcome, fallback_retry=fallback_retry
                )
            return _StreamAttemptOutcome(
                mode="json",
                stats=stats,
                data=outcome,
                fallback_reason="upstream_ignored_stream",
                fallback_detail="上游忽略 stream=true，返回完整 JSON",
                fallback_retry=fallback_retry,
            )
        return _StreamAttemptOutcome(
            mode="rejected",
            stats=_StreamStats(),
            fallback_reason="stream_http_400",
            fallback_retry=fallback_retry,
        )

    @staticmethod
    def _decorate_stream_fallback(
        result: dict[str, object],
        *,
        reason: str,
        detail: str | None = None,
        stats: _StreamStats | None = None,
        fallback_retry: str | None = None,
    ) -> dict[str, object]:
        """给「非流式结果」补齐与流式同形的附加字段（不改原有字段语义；只增字段）。"""
        stats = stats or _StreamStats()
        buckets: dict[str, object] = {}
        if isinstance(result.get("usage_buckets"), dict):
            buckets = dict(result["usage_buckets"])  # type: ignore[arg-type]
        elif isinstance(result.get("usage"), dict) and "precision" in result["usage"]:
            buckets = dict(result["usage"])  # type: ignore[arg-type]
        result["usage_buckets"] = buckets
        if result.get("finish_reason") is None:
            result["finish_reason"] = result.get("stop_reason") or result.get("done_reason")
        if fallback_retry and not result.get("fallback_retry"):
            result["fallback_retry"] = fallback_retry
        result.update(
            {
                "streamed": False,
                "stream_fallback": reason,
                "stream_fallback_detail": detail,
                "thinking_len": len(str(result.get("thinking") or "")),
                "content_len": len(str(result.get("content") or "")),
                "stream_events": stats.stream_events,
                "delta_events": stats.delta_events,
                "first_content_ms": stats.first_content_ms,
                "first_reasoning_ms": stats.first_reasoning_ms,
            }
        )
        return result

    async def _emit_stream_terminal(
        self,
        on_delta: DeltaCallback | None,
        buckets: object,
        finish_reason: object,
        stats: _StreamStats,
    ) -> None:
        """成功收尾：`finish`（finish_reason，可能 ""）→ `usage`（归一化桶 JSON）。"""
        await self._emit_delta(
            on_delta, "finish", "" if finish_reason is None else str(finish_reason), stats
        )
        usage = buckets if isinstance(buckets, dict) else {}
        await self._emit_delta(
            on_delta, "usage", json.dumps(usage, ensure_ascii=False, separators=(",", ":")), stats
        )

    async def _fallback_result(
        self,
        request: LlmChatRequest,
        *,
        via_profile: bool,
        reason: str,
        detail: str | None = None,
        on_delta: DeltaCallback | None = None,
        stats: _StreamStats | None = None,
        fallback_retry: str | None = None,
    ) -> dict[str, object]:
        """回退非流式：发 `fallback` → 走原 `chat` 路径（唯一一次 usage 由它记录）→ 补流式同形字段。"""
        stats = stats or _StreamStats()
        await self._emit_delta(on_delta, "fallback", reason, stats)
        try:
            result = await (self._chat_profile(request) if via_profile else self._chat_nonstream(request))
        except ApiError as exc:
            await self._emit_delta(on_delta, "error", exc.message, stats, propagate_abort=False)
            raise
        decorated = self._decorate_stream_fallback(
            result, reason=reason, detail=detail, stats=stats, fallback_retry=fallback_retry
        )
        await self._emit_stream_terminal(
            on_delta, decorated.get("usage_buckets"), decorated.get("finish_reason"), stats
        )
        decorated["delta_events"] = stats.delta_events
        decorated["stream_events"] = stats.stream_events
        return decorated

    async def _chat_profile_stream(
        self,
        request: LlmChatRequest,
        *,
        on_delta: DeltaCallback | None = None,
        should_cancel: Callable[[], bool] | None = None,
        first_token_timeout_s: float | None = None,
        first_content_timeout_s: float | None = None,
        max_duration_s: float | None = None,
    ) -> dict[str, object]:
        """profile 路径的真流式（OpenAI 兼容 SSE）；不支持 / 被拒时自动回退非流式。"""
        call = self._prepare_profile_call(request)
        profile, spec, model = call.profile, call.spec, call.model
        reasoning, params, timeout_s = call.reasoning, call.params, call.timeout_s
        if not supports_openai_sse(spec.id):
            return await self._fallback_result(
                request, via_profile=True, reason="provider_not_sse", on_delta=on_delta
            )
        started = time.perf_counter()
        payload, endpoint = build_profile_openai_payload(
            spec=spec,
            model=model,
            request=request,
            params=params,
            reasoning=reasoning,
            extra_body=profile.extra_body,
            stream=True,
        )
        # extra_body 可能带 stream:false / stream_options：显式流式调用以 stream=true 为准。
        payload["stream"] = True
        if stream_uses_include_usage(spec.id) and "stream_options" not in payload:
            payload["stream_options"] = {"include_usage": True}
        payloads: list[dict[str, object]] = [payload]
        if "stream_options" in payload:
            payloads.append({key: value for key, value in payload.items() if key != "stream_options"})
        url = openai_chat_url(profile.base_url)
        headers = build_provider_headers(spec, call.api_key, profile.extra_headers)
        headers["Accept"] = "text/event-stream"

        result: dict[str, object] | None = None
        stats = _StreamStats()
        streamed = False
        stream_fallback: str | None = None
        stream_fallback_detail: str | None = None
        fallback_retry: str | None = None
        try:
            outcome = await self._run_stream_attempts(
                url=url,
                headers=headers,
                payloads=payloads,
                provider=spec.id,
                model=model,
                base_url=profile.base_url,
                timeout_s=timeout_s,
                started=started,
                on_delta=on_delta,
                should_cancel=should_cancel,
                first_token_timeout_s=first_token_timeout_s,
                first_content_timeout_s=first_content_timeout_s,
                max_duration_s=max_duration_s,
            )
            stats = outcome.stats
            fallback_retry = outcome.fallback_retry
            if outcome.mode == "sse":
                state = outcome.state
                assert isinstance(state, OpenAIStreamAccumulator)
                if state.finish_reason is None and not state.saw_done:
                    raise ApiError(
                        502,
                        "LLM_STREAM_INCOMPLETE",
                        "LLM 流式响应在完成前结束（未收到 finish_reason 或 [DONE]）；"
                        f"已收正文 {state.content_len} 字符 / 思考 {state.thinking_len} 字符",
                        base_url=profile.base_url,
                        content_chars=state.content_len,
                        thinking_chars=state.thinking_len,
                    )
                result = normalize_openai_stream_response(spec, state)
                streamed = True
                await self._emit_stream_terminal(
                    on_delta, result.get("usage"), result.get("finish_reason"), stats
                )
            elif outcome.mode == "json":
                data = outcome.data or {}
                result = normalize_profile_response(spec, endpoint, data)
                streamed = False
                stream_fallback = outcome.fallback_reason or "upstream_ignored_stream"
                stream_fallback_detail = outcome.fallback_detail
                await self._emit_delta(on_delta, "fallback", stream_fallback, stats)
                await self._emit_stream_terminal(
                    on_delta, result.get("usage"), result.get("finish_reason"), stats
                )
            else:
                stream_fallback = outcome.fallback_reason or "stream_http_400"
                stream_fallback_detail = outcome.fallback_detail
        except (asyncio.CancelledError, LlmStreamAborted):
            self._record_usage(
                profile_id=profile.id,
                provider=spec.id,
                model=model,
                usage=None,
                latency_ms=(time.perf_counter() - started) * 1000,
                ok=False,
                error_code="LLM_CANCELLED",
                kind=request.usage_kind or "other",
                reasoning=reasoning,
                run_id=request.run_id,
                page_id=request.page_id,
                image_count=len(request.images or []),
            )
            raise
        except ApiError as exc:
            await self._emit_delta(on_delta, "error", exc.message, stats, propagate_abort=False)
            self._record_usage(
                profile_id=profile.id,
                provider=spec.id,
                model=model,
                usage=None,
                latency_ms=(time.perf_counter() - started) * 1000,
                ok=False,
                error_code=exc.code,
                kind=request.usage_kind or "other",
                reasoning=reasoning,
                run_id=request.run_id,
                page_id=request.page_id,
                image_count=len(request.images or []),
            )
            raise
        if result is None:
            # 流式在收到任何 delta 前被拒 → 非流式回退（usage 由 _chat_profile 记唯一一次）。
            return await self._fallback_result(
                request,
                via_profile=True,
                reason=stream_fallback or "stream_http_400",
                detail=stream_fallback_detail,
                on_delta=on_delta,
                stats=stats,
                fallback_retry=fallback_retry,
            )
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        self._record_usage(
            profile_id=profile.id,
            provider=spec.id,
            model=str(result.get("model") or model),
            usage=result.get("usage") if isinstance(result.get("usage"), dict) else None,
            latency_ms=latency_ms,
            ok=True,
            kind=request.usage_kind or "other",
            reasoning=reasoning,
            run_id=request.run_id,
            page_id=request.page_id,
            image_count=len(request.images or []),
        )
        result.update(
            self._profile_common_fields(
                profile=profile,
                spec=spec,
                model=model,
                resolved_model=result.get("model"),
                params=params,
                reasoning=reasoning,
                endpoint=endpoint,
                latency_ms=latency_ms,
                payload=payload,
                fallback_retry=fallback_retry,
            )
        )
        result.update(
            {
                "streamed": streamed,
                "stream_fallback": stream_fallback,
                "stream_fallback_detail": stream_fallback_detail,
                "usage_buckets": result.get("usage") if isinstance(result.get("usage"), dict) else {},
                "thinking_len": len(str(result.get("thinking") or "")),
                "content_len": len(str(result.get("content") or "")),
                "stream_events": stats.stream_events,
                "delta_events": stats.delta_events,
                "first_content_ms": stats.first_content_ms,
                "first_reasoning_ms": stats.first_reasoning_ms,
            }
        )
        return result

    async def _chat_legacy_stream(
        self,
        request: LlmChatRequest,
        cfg: LlmConfig,
        *,
        on_delta: DeltaCallback | None = None,
        should_cancel: Callable[[], bool] | None = None,
        first_token_timeout_s: float | None = None,
        first_content_timeout_s: float | None = None,
        max_duration_s: float | None = None,
    ) -> dict[str, object]:
        """老 `[llm]` 单配置路径的真流式（仅 `provider=openai`；ollama 回退非流式）。"""
        if cfg.provider != "openai":
            return await self._fallback_result(
                request, via_profile=False, reason="provider_not_sse", on_delta=on_delta
            )
        started = time.perf_counter()
        payload, endpoint = build_openai_payload(
            request, model=cfg.model, temperature=cfg.temperature, stream=True
        )
        payload["stream"] = True
        if "stream_options" not in payload:
            payload["stream_options"] = {"include_usage": True}
        payloads: list[dict[str, object]] = [payload]
        if "stream_options" in payload:
            payloads.append({key: value for key, value in payload.items() if key != "stream_options"})
        url = _openai_root(cfg.base_url) + "/chat/completions"
        headers = _headers(cfg.api_key)
        headers["Accept"] = "text/event-stream"
        legacy_spec = get_provider("openai-compatible")
        timeout_s = min(float(request.timeout_s or cfg.timeout_s), MAX_TIMEOUT_S)
        result: dict[str, object] | None = None
        stats = _StreamStats()
        streamed = False
        stream_fallback: str | None = None
        stream_fallback_detail: str | None = None
        fallback_retry: str | None = None
        try:
            outcome = await self._run_stream_attempts(
                url=url,
                headers=headers,
                payloads=payloads,
                provider=cfg.provider,
                model=str(cfg.model or ""),
                base_url=cfg.base_url,
                timeout_s=timeout_s,
                started=started,
                on_delta=on_delta,
                should_cancel=should_cancel,
                first_token_timeout_s=first_token_timeout_s,
                first_content_timeout_s=first_content_timeout_s,
                max_duration_s=max_duration_s,
            )
            stats = outcome.stats
            fallback_retry = outcome.fallback_retry
            if outcome.mode == "sse":
                state = outcome.state
                assert isinstance(state, OpenAIStreamAccumulator)
                if state.finish_reason is None and not state.saw_done:
                    raise ApiError(
                        502,
                        "LLM_STREAM_INCOMPLETE",
                        "LLM 流式响应在完成前结束（未收到 finish_reason 或 [DONE]）；"
                        f"已收正文 {state.content_len} 字符 / 思考 {state.thinking_len} 字符",
                        base_url=cfg.base_url,
                        content_chars=state.content_len,
                        thinking_chars=state.thinking_len,
                    )
                content = state.content
                thinking = state.thinking
                buckets = normalize_profile_usage(legacy_spec, {"usage": state.usage or {}})
                result = {
                    "content": content,
                    "thinking": thinking,
                    "model": state.model,
                    "finish_reason": state.finish_reason,
                    "usage": state.usage or {},
                    "usage_buckets": buckets,
                }
                if not content and thinking:
                    note = "返回的正文为空、内容全在 reasoning/thinking 里（思考强度可能过高，或该模型未关闭思考）"
                    if str(state.finish_reason or "").strip().lower() in {"length", "max_tokens"}:
                        note += "；finish_reason=length：输出达到 max_tokens 上限被截断（思考可能占满配额）"
                    result["note"] = note
                streamed = True
                await self._emit_stream_terminal(on_delta, buckets, state.finish_reason, stats)
            elif outcome.mode == "json":
                data = outcome.data or {}
                result = normalize_llm_response("openai", endpoint, data)
                result["usage_buckets"] = normalize_profile_usage(legacy_spec, data)
                streamed = False
                stream_fallback = outcome.fallback_reason or "upstream_ignored_stream"
                stream_fallback_detail = outcome.fallback_detail
                await self._emit_delta(on_delta, "fallback", stream_fallback, stats)
                await self._emit_stream_terminal(
                    on_delta, result.get("usage_buckets"), result.get("finish_reason"), stats
                )
            else:
                stream_fallback = outcome.fallback_reason or "stream_http_400"
                stream_fallback_detail = outcome.fallback_detail
        except (asyncio.CancelledError, LlmStreamAborted):
            self._record_usage(
                profile_id="legacy",
                provider=cfg.provider,
                model=str(cfg.model or ""),
                usage=None,
                latency_ms=(time.perf_counter() - started) * 1000,
                ok=False,
                error_code="LLM_CANCELLED",
                kind=request.usage_kind or "other",
                reasoning="on" if request.think else "off",
                run_id=request.run_id,
                page_id=request.page_id,
                image_count=len(request.images or []),
            )
            raise
        except ApiError as exc:
            await self._emit_delta(on_delta, "error", exc.message, stats, propagate_abort=False)
            self._record_usage(
                profile_id="legacy",
                provider=cfg.provider,
                model=str(cfg.model or ""),
                usage=None,
                latency_ms=(time.perf_counter() - started) * 1000,
                ok=False,
                error_code=exc.code,
                kind=request.usage_kind or "other",
                reasoning="on" if request.think else "off",
                run_id=request.run_id,
                page_id=request.page_id,
                image_count=len(request.images or []),
            )
            raise
        if result is None:
            return await self._fallback_result(
                request,
                via_profile=False,
                reason=stream_fallback or "stream_http_400",
                detail=stream_fallback_detail,
                on_delta=on_delta,
                stats=stats,
                fallback_retry=fallback_retry,
            )
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        buckets = result.get("usage_buckets") if isinstance(result.get("usage_buckets"), dict) else None
        self._record_usage(
            profile_id="legacy",
            provider=cfg.provider,
            model=str(result.get("model") or cfg.model),
            usage=buckets,
            latency_ms=latency_ms,
            ok=True,
            kind=request.usage_kind or "other",
            reasoning="on" if request.think else "off",
            run_id=request.run_id,
            page_id=request.page_id,
            image_count=len(request.images or []),
        )
        result.update(
            {
                "ok": True,
                "provider": cfg.provider,
                "base_url": cfg.base_url,
                "endpoint": endpoint,
                "model": result.get("model") or cfg.model,
                "latency_ms": latency_ms,
                "think": bool(request.think),
                "think_sent": None,
                "temperature": cfg.temperature,
                "streamed": streamed,
                "stream_fallback": stream_fallback,
                "stream_fallback_detail": stream_fallback_detail,
                "usage_buckets": buckets or {},
                "thinking_len": len(str(result.get("thinking") or "")),
                "content_len": len(str(result.get("content") or "")),
                "stream_events": stats.stream_events,
                "delta_events": stats.delta_events,
                "first_content_ms": stats.first_content_ms,
                "first_reasoning_ms": stats.first_reasoning_ms,
                "fallback_retry": fallback_retry,
            }
        )
        return result

    async def chat_stream(
        self,
        request: LlmChatRequest,
        *,
        on_delta: DeltaCallback | None = None,
        should_cancel: Callable[[], bool] | None = None,
        stream: bool = True,
        first_token_timeout_s: float | None = None,
        first_content_timeout_s: float | None = None,
        max_duration_s: float | None = None,
    ) -> dict[str, object]:
        """真流式对话（OpenAI 兼容 SSE）：逐 delta 回调 + 结束时返回与 `chat()` 同形的完整结果。

        参数
        ----
        request : 与 `chat()` 相同的 `LlmChatRequest`（不需要新增字段；`profile_id` 路径走模型商配置）。
        on_delta : `on_delta(kind, text)`，同步/async 均可，在调用方事件循环线程里按序回调；普通异常吞掉，
                   `LlmStreamAborted` 传播（快速取消）。kind 见 `DeltaCallback` 注释。
        should_cancel : 发送前 + 每个 chunk / delta 后探测；返回 True → 关流并抛 `LlmStreamAborted`
                        （发送前就为 True → 不发请求、不记 usage）。
        stream : False → 直接走非流式（`stream_fallback='caller_disabled'`），便于调用方用开关切换。
        first_token_timeout_s / first_content_timeout_s / max_duration_s : 可选硬超时（见 `_openai_stream_once`）。

        返回：`chat()` 全部字段 + `streamed` / `stream_fallback` / `stream_fallback_detail` /
        `usage_buckets` / `thinking_len` / `content_len` / `stream_events` / `delta_events` /
        `first_content_ms` / `first_reasoning_ms`。

        失败：`ApiError`（`LLM_UPSTREAM_ERROR` / `LLM_TIMEOUT` / `LLM_UNREACHABLE` /
        `LLM_STREAM_ERROR` / `LLM_STREAM_INCOMPLETE` / `LLM_BAD_RESPONSE`）；取消：
        `LlmStreamAborted` 或 `asyncio.CancelledError` 原样传播。
        """
        for name, value in (
            ("first_token_timeout_s", first_token_timeout_s),
            ("first_content_timeout_s", first_content_timeout_s),
            ("max_duration_s", max_duration_s),
        ):
            if value is not None and value <= 0:
                raise ApiError(422, "LLM_STREAM_OPTION_INVALID", f"{name} 必须 > 0（秒）")
        # 发送前就已取消：不发请求、不记 usage（没有可计费的上游调用）。
        if self._cancel_requested(should_cancel):
            raise LlmStreamAborted("cancelled before request")
        if not stream:
            return await self._fallback_result(
                request, via_profile=bool(request.profile_id), reason="caller_disabled", on_delta=on_delta
            )
        if request.profile_id:
            return await self._chat_profile_stream(
                request,
                on_delta=on_delta,
                should_cancel=should_cancel,
                first_token_timeout_s=first_token_timeout_s,
                first_content_timeout_s=first_content_timeout_s,
                max_duration_s=max_duration_s,
            )
        cfg = self._effective(
            provider=request.provider,
            base_url=request.base_url,
            model=request.model,
            temperature=request.temperature,
            api_key=request.api_key,
        )
        if cfg.provider == "openai":
            return await self._chat_legacy_stream(
                request,
                cfg,
                on_delta=on_delta,
                should_cancel=should_cancel,
                first_token_timeout_s=first_token_timeout_s,
                first_content_timeout_s=first_content_timeout_s,
                max_duration_s=max_duration_s,
            )
        return await self._fallback_result(
            request, via_profile=False, reason="provider_not_sse", on_delta=on_delta
        )

    # -- 对话转发 ----------------------------------------------------------
    async def chat(
        self,
        request: LlmChatRequest,
        *,
        stream: bool = False,
        on_delta: DeltaCallback | None = None,
        should_cancel: Callable[[], bool] | None = None,
        first_token_timeout_s: float | None = None,
        first_content_timeout_s: float | None = None,
        max_duration_s: float | None = None,
    ) -> dict[str, object]:
        """转发一次对话请求：带 `profile_id` 走模型商配置；否则走老 `[llm]` 兼容路径。

        默认**非流式整包**（旧行为逐字段不变）。`stream=True` 或 `request.stream=True` 时走真流式
        （等价于 `chat_stream`）；`profile.params.stream` 不参与这个决定。
        """
        if stream or request.stream:
            return await self.chat_stream(
                request,
                on_delta=on_delta,
                should_cancel=should_cancel,
                stream=True,
                first_token_timeout_s=first_token_timeout_s,
                first_content_timeout_s=first_content_timeout_s,
                max_duration_s=max_duration_s,
            )
        return await self._chat_nonstream(request)

    async def _chat_nonstream(self, request: LlmChatRequest) -> dict[str, object]:
        """旧 `chat()` 的非流式实现（字段/行为/用量记录与 task-55 后完全一致）。"""
        if request.profile_id:
            return await self._chat_profile(request)
        cfg = self._effective(
            provider=request.provider,
            base_url=request.base_url,
            model=request.model,
            temperature=request.temperature,
            api_key=request.api_key,
        )
        if cfg.provider == "ollama":
            payload, endpoint = build_ollama_payload(
                request, model=cfg.model, temperature=cfg.temperature
            )
            url = cfg.base_url + endpoint
        else:
            payload, endpoint = build_openai_payload(
                request, model=cfg.model, temperature=cfg.temperature
            )
            # endpoint 是逻辑名（/v1/chat/completions）；base 可能已经带 /v1
            url = _openai_root(cfg.base_url) + "/chat/completions"
        timeout_s = min(float(request.timeout_s or cfg.timeout_s), MAX_TIMEOUT_S)
        started = time.perf_counter()
        try:
            data = await self._request_json(
                "POST", url, cfg=cfg, timeout_s=timeout_s, json_body=payload
            )
        except ApiError as exc:
            # task-70：老单配置非流式失败也记一条（与 profile / 流式路径一致；失败也记一条）。
            self._record_usage(
                profile_id="legacy",
                provider=cfg.provider,
                model=str(cfg.model or ""),
                usage=None,
                latency_ms=(time.perf_counter() - started) * 1000,
                ok=False,
                error_code=exc.code,
                kind=request.usage_kind or "other",
                reasoning="on" if request.think else "off",
                run_id=request.run_id,
                page_id=request.page_id,
                image_count=len(request.images or []),
            )
            raise
        latency = round((time.perf_counter() - started) * 1000, 1)
        result = normalize_llm_response(cfg.provider, endpoint, data)
        # 用量埋点（P0 最小版；老单配置记 profile_id='legacy'，口径同 profiles）
        legacy_spec = get_provider("ollama" if cfg.provider == "ollama" else "openai-compatible")
        usage_buckets = normalize_profile_usage(legacy_spec, data)
        self._record_usage(
            profile_id="legacy",
            provider=cfg.provider,
            model=str(result.get("model") or cfg.model),
            usage=usage_buckets,
            latency_ms=latency,
            ok=True,
            kind=request.usage_kind or "other",
            reasoning="on" if request.think else "off",
            run_id=request.run_id,
            page_id=request.page_id,
            image_count=len(request.images or []),
        )
        result.update(
            {
                "ok": True,
                "provider": cfg.provider,
                "base_url": cfg.base_url,
                "endpoint": endpoint,
                "model": result.get("model") or cfg.model,
                "latency_ms": latency,
                "think": bool(request.think),
                #: 真正发出去的 think 值（ollama 永远有；OpenAI 兼容端点没有这个参数）
                "think_sent": payload.get("think"),
                "temperature": cfg.temperature,
                "usage_buckets": usage_buckets,
            }
        )
        return result

    # -- 测试连接 ----------------------------------------------------------
    async def test_connection(self, request: LlmChatRequest | None = None) -> dict[str, object]:
        """真发一条短请求，返回延迟与内容（失败也返回 200 + `ok:false`）。"""
        base = request or LlmChatRequest(prompt=TEST_PROMPT)
        changes: dict[str, object] = {}
        if not (base.prompt or "").strip() and not base.messages:
            changes["prompt"] = TEST_PROMPT
        if base.num_predict is None:
            changes["num_predict"] = TEST_NUM_PREDICT
        if changes:
            base = base.model_copy(update=changes)

        cfg = self._effective(
            provider=base.provider,
            base_url=base.base_url,
            model=base.model,
            temperature=base.temperature,
            api_key=base.api_key,
        )
        # 带 profile_id 时，用 profile 的元信息（失败分支也不报错成老配置）
        meta_model, meta_provider, meta_base = cfg.model, cfg.provider, cfg.base_url
        if base.profile_id:
            profile = self.profiles.get(base.profile_id) if base.profile_id.startswith("lp_") else None
            if profile is not None:
                checked = profile.checked_models()
                meta_model = (base.model or "").strip() or (checked[0].id if checked else profile.alias)
                meta_provider = profile.provider
                meta_base = profile.base_url
        started = time.perf_counter()
        try:
            result = await self.chat(base)
        except ApiError as exc:
            latency = round((time.perf_counter() - started) * 1000, 1)
            return {
                "ok": False,
                "status": "failed",
                "code": exc.code,
                "http_status": exc.status_code,
                "message": exc.message,
                "detail": (exc.extra or {}).get("detail"),
                "latency_ms": latency,
                "content": "",
                "thinking": "",
                "model": meta_model,
                "provider": meta_provider,
                "base_url": meta_base,
                "endpoint": None,
                "think_sent": None,
                "usage": {},
                "note": None,
                "profile_id": base.profile_id,
            }
        latency = round((time.perf_counter() - started) * 1000, 1)
        return {
            "ok": True,
            "status": "ready",
            "code": None,
            "http_status": 200,
            "message": "连接成功",
            "detail": None,
            "latency_ms": latency,
            "content": result.get("content", ""),
            "thinking": result.get("thinking", ""),
            "model": result.get("model") or meta_model,
            "provider": result.get("provider") or meta_provider,
            "base_url": result.get("base_url") or meta_base,
            "endpoint": result.get("endpoint"),
            "think_sent": result.get("think_sent"),
            "usage": result.get("usage", {}),
            "note": result.get("note"),
            "profile_id": result.get("profile_id") or base.profile_id,
            "profile_alias": result.get("profile_alias"),
        }
