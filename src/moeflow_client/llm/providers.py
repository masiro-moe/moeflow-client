"""模型商目录（静态常量）：默认 base URL、鉴权方式、参数模板、视觉判定策略。

依据：`moeflow-refactor/15-client/本地自动化-调研.md` §2.1 / §2.2 / §2.3 / §4.1–4.3
（2026-12-22 官方文档快照；价格/模型/参数会变，所以**目录只做默认值**，模型列表一律
动态拉取、拉不到允许手填、参数可改、视觉可手标）。

17 家厂商（task-122 起；用户 2026-12-23 追加 7 家）：

    ollama（默认，本机 127.0.0.1:11434） / openai-compatible / openai / anthropic
    google / deepseek / zhipu / moonshot / qwen / mimo
    siliconflow / openrouter / minimax / xai / baidu / iflytek / doubao

调用形态只有三种：
* `ollama`    —— 原生 `/api/tags`、`/api/show`、`/api/generate`、`/api/chat`；
* `openai`    —— OpenAI 兼容 `/chat/completions`、`/models`（16 家：openai-compatible /
                 openai / google / deepseek / zhipu / moonshot / qwen / mimo +
                 siliconflow / openrouter / minimax / xai / baidu / iflytek / doubao；Ollama 另有兼容层但走原生）；
* `anthropic` —— **原生** `/v1/messages`（`x-api-key` + `anthropic-version`；用户拍板走原生，不走兼容层）。

`thinking` 统一用一套词表（off / on / minimal / low / medium / high / xhigh / max），
各厂商只允许自己的子集；具体映射在 `service.py` 的 payload builder 里查表。
"""

from __future__ import annotations

import codecs
import json
import re
from dataclasses import dataclass, field
from typing import Any, NamedTuple

__all__ = [
    "DEFAULT_PROVIDER",
    "PROVIDERS",
    "PROVIDER_LIST",
    "STREAM_OPENAI_SSE_PROVIDERS",
    "STREAM_USAGE_OPTION_PROVIDERS",
    "THINKING_LABELS",
    "THINKING_VALUES",
    "OpenAIStreamAccumulator",
    "ProviderSpec",
    "SseDecoder",
    "SseEvent",
    "SsePayloadError",
    "anthropic_messages_url",
    "anthropic_models_url",
    "anthropic_root",
    "default_base_url_for",
    "get_provider",
    "list_providers",
    "mimo_base_url",
    "ollama_url",
    "openai_chat_url",
    "openai_models_url",
    "openai_root",
    "reasoning_efforts_for_model",
    "resolve_vision",
    "stream_uses_include_usage",
    "supports_json_mode",
    "supports_openai_sse",
]

DEFAULT_PROVIDER = "ollama"

THINKING_VALUES = ("off", "on", "minimal", "low", "medium", "high", "xhigh", "max")
THINKING_LABELS: dict[str, str] = {
    "off": "关闭",
    "on": "开启",
    "minimal": "minimal（最低）",
    "low": "low（低）",
    "medium": "medium（中）",
    "high": "high（高）",
    "xhigh": "xhigh（很高）",
    "max": "max（最高）",
}

#: 可在 `params` 里出现的统一参数键（推理档位是**模型级**，不在这里；厂商特有项走 extra_body）
PARAM_KEYS = (
    "temperature",
    "top_p",
    "max_tokens",
    "context_window",
    "concurrency",
    "timeout_s",
    "retries",
    "stream",
)

#: 参数校验范围（与调研 §4.1 / §4.5 一致）
PARAM_LIMITS: dict[str, tuple[float, float]] = {
    "temperature": (0.0, 2.0),
    "top_p": (0.0, 1.0),
    "max_tokens": (1, 2_000_000),
    "context_window": (256, 10_000_000),
    "concurrency": (1, 32),
    "timeout_s": (5, 600),
    "retries": (0, 10),
}


def _thinking_options(values: tuple[str, ...]) -> list[dict[str, str]]:
    return [{"value": value, "label": THINKING_LABELS.get(value, value)} for value in values]


def _param(
    key: str,
    label: str,
    *,
    type_: str = "number",
    default: Any = None,
    group: str = "basic",
    minimum: float | None = None,
    maximum: float | None = None,
    step: float | None = None,
    options: list[dict[str, str]] | None = None,
    help: str = "",
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "key": key,
        "label": label,
        "type": type_,
        "default": default,
        "group": group,
        "help": help,
    }
    if minimum is not None:
        item["min"] = minimum
    if maximum is not None:
        item["max"] = maximum
    if step is not None:
        item["step"] = step
    if options:
        item["options"] = options
    return item


def _common_advanced(*, concurrency: int = 2, timeout_s: int = 120, top_p: bool = True) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if top_p:
        items.append(
            _param(
                "top_p",
                "top_p",
                default=None,
                group="advanced",
                minimum=0.0,
                maximum=1.0,
                step=0.05,
                help=(
                    "不填 = 模型默认（请求不发送）。旧配置里保存过的数值会继续生效，"
                    "清空并保存即可跟随模型默认。与 temperature 二选一或同用，按需调整。"
                ),
            )
        )
    items.extend(
        [
        _param(
            "context_window",
            "上下文窗口（tokens）",
            default=None,
            group="advanced",
            minimum=256,
            maximum=10_000_000,
            step=1024,
            help="模型能力，用于估算/分块；Ollama 会作为 options.num_ctx 传入，其它厂商仅本地记录。",
        ),
        _param(
            "concurrency",
            "并发数",
            default=concurrency,
            group="advanced",
            minimum=1,
            maximum=32,
            step=1,
            help="客户端侧并发上限（自动化流水线用；不是厂商限流）。本地 Ollama 建议 1。",
        ),
        _param(
            "timeout_s",
            "超时（秒）",
            default=timeout_s,
            group="advanced",
            minimum=5,
            maximum=600,
            step=5,
            help="单次请求超时；本地模型冷加载可能 30s 级，建议 ≥120。",
        ),
        _param(
            "retries",
            "重试次数",
            default=2,
            group="advanced",
            minimum=0,
            maximum=10,
            step=1,
            help="临时错误（429/5xx/超时）重试次数；P0 只保存，P2 流水线使用。",
        ),
        _param(
            "stream",
            "流式输出（保留字段）",
            type_="bool",
            default=False,
            group="advanced",
            help=(
                "仅保存：是否流式由调用方显式决定（chat_stream / chat(stream=True) / request.stream）；"
                "旧 chat() 默认仍非流式，本项不会自动切换。"
            ),
        ),
    ]
    )
    return items


def _temp_param(help: str = "") -> dict[str, Any]:
    """温度参数：**默认留空（null）** = 请求不发送，使用模型自带默认（Round18）。

    已保存的旧显式值不会被自动清除（数据安全）；清空输入并保存才恢复为 null。
    """
    return _param(
        "temperature",
        "温度 temperature",
        default=None,
        group="basic",
        minimum=0.0,
        maximum=2.0,
        step=0.1,
        help=(
            "不填 = 模型默认（请求不发送 temperature）。"
            "旧配置里保存过的数值会继续生效，清空并保存即可跟随模型默认。"
            + (help or "需要低随机性时可显式填写（如 0.2）。")
        ),
    )


def _max_tokens_param(
    field: str, *, help: str = "", default: int | None = None, prefix: bool = True
) -> dict[str, Any]:
    """最大输出 tokens：**默认留空（null）** = 请求不发送，使用模型自带默认（Round18）。

    已保存的旧显式值不会被自动清除（数据安全）；清空输入并保存才恢复为 null。
    """
    return _param(
        "max_tokens",
        f"最大输出 tokens（映射 {field}）",
        default=default,
        group="basic",
        minimum=1,
        maximum=2_000_000,
        step=1,
        help=(
            (
                f"不填 = 模型默认（请求不发送 {field}）。"
                "旧配置里保存过的数值会继续生效，清空并保存即可跟随模型默认。"
                + (help or f"需要限制输出时再显式填写；保存为统一字段 max_tokens，调用时映射到 {field}。")
            )
            if prefix
            else help
        ),
    )


def _thinking_param(
    values: tuple[str, ...], default: str, *, help: str = "", label: str = "思考 / 推理强度"
) -> dict[str, Any]:
    return _param(
        "thinking",
        label,
        type_="select",
        default=default,
        group="basic",
        options=_thinking_options(values),
        help=help,
    )


@dataclass(frozen=True)
class ProviderSpec:
    """一家厂商的静态描述（默认值 + 参数模板 + 视觉策略 + 推理档位词表 + 计费变体）。

    ⚠️ 依据《调研-补充》§2.4 / §7：**推理档位是模型级能力**（`models[].reasoning_efforts`
    / `reasoning_default`），不是 provider 级参数；本目录只提供该厂商**允许的档位词表**
    与默认值，模型级档位由 `reasoning_efforts_for_model()` 在拉模型/加模型时落到模型行。
    """

    id: str
    display_name: str
    short_name: str
    default_base_url: str
    auth: str  # none | bearer | optional-bearer | x-api-key
    api: str  # ollama | openai | anthropic
    model_list: str  # ollama-tags | openai-models | anthropic-models
    supports_model_fetch: bool
    supports_vision_probe: bool
    vision_policy: str  # ollama-capabilities | rules | unknown
    temperature_supported: bool
    top_p_supported: bool
    max_tokens_field: str
    params: tuple[dict[str, Any], ...]
    reasoning_options: tuple[str, ...]
    reasoning_default: str
    notes: str
    docs: str = ""
    extra_headers: tuple[tuple[str, str], ...] = ()
    #: 计费/区域变体（目前只有 MiMo：`billing: api | token-plan` × 区域）
    billing_options: tuple[dict[str, Any], ...] = ()
    #: 官方线路列表（task-122：给前端「线路按钮 → 自动换 base_url」用；空 = 单线路）
    #: 每项 `{id, label, base_url, verified}`；`verified` = 该地址已核对/实测（未核对标 false）
    endpoints: tuple[dict[str, Any], ...] = ()

    def param_template(self) -> dict[str, Any]:
        return {item["key"]: item["default"] for item in self.params}

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "display_name": self.display_name,
            "short_name": self.short_name,
            "default_base_url": self.default_base_url,
            "auth": self.auth,
            "api": self.api,
            "model_list": self.model_list,
            "supports_model_fetch": self.supports_model_fetch,
            "supports_vision_probe": self.supports_vision_probe,
            "vision_policy": self.vision_policy,
            "temperature_supported": self.temperature_supported,
            "top_p_supported": self.top_p_supported,
            "max_tokens_field": self.max_tokens_field,
            "params": [dict(item) for item in self.params],
            "reasoning_options": list(self.reasoning_options),
            "reasoning_default": self.reasoning_default,
            "billing_options": [dict(item) for item in self.billing_options],
            "endpoints": [dict(item) for item in self.endpoints],
            "notes": self.notes,
            "docs": self.docs,
        }


# ---------------------------------------------------------------------------
# 参数模板（**推理档位不在这里**：它是模型级能力，见 reasoning_options / 模型行）
# ---------------------------------------------------------------------------
_OLLAMA_PARAMS = (
    _temp_param(),
    _max_tokens_param("options.num_predict"),
    *_common_advanced(concurrency=1, timeout_s=120),
)

#: ollama 思考（think）：模型级档位默认 ["off","on"]（模型 capabilities 不含 thinking 时只有 ["off"]）
_OLLAMA_REASONING = ("off", "on")

_OPENAI_COMPAT_PARAMS = (
    _temp_param(),
    _max_tokens_param("max_tokens"),
    *_common_advanced(concurrency=2, timeout_s=120),
)

_OPENAI_PARAMS = (
    _temp_param("推理模型（reasoning_effort ≠ none）可能拒绝自定义 temperature/top_p。"),
    _max_tokens_param(
        "max_completion_tokens",
        help="OpenAI 新接口用 max_completion_tokens（max_tokens 已弃用）。",
    ),
    *_common_advanced(concurrency=2, timeout_s=120),
)

_ANTHROPIC_PARAMS = (
    # Anthropic 2026 API 已无 temperature / top_p → 不显示、不发送
    _max_tokens_param(
        "max_tokens",
        prefix=False,
        help=(
            "不填 = 模型默认；但 Anthropic 原生 Messages API 必填 max_tokens，留空时请求层仍会兜底"
            "发送 4096（仅此一家协议例外，不会省略该字段）；填写后按你的值发送。"
            "旧配置里保存过的数值会继续生效，清空并保存即按兜底值（4096）。"
        ),
    ),
    *_common_advanced(concurrency=2, timeout_s=120, top_p=False),
)

_GOOGLE_PARAMS = (
    _temp_param(),
    _max_tokens_param("max_tokens"),
    *_common_advanced(concurrency=2, timeout_s=120),
)

_DEEPSEEK_PARAMS = (
    _temp_param("思考模式下 temperature 无效（调研 §2.2.6）。"),
    _max_tokens_param("max_tokens"),
    *_common_advanced(concurrency=2, timeout_s=120),
)

_ZHIPU_PARAMS = (
    _temp_param(),
    _max_tokens_param("max_tokens"),
    *_common_advanced(concurrency=2, timeout_s=120),
)

_MOONSHOT_PARAMS = (
    # 调研：2026 文档未列出 temperature / top_p（未确认是否接受）→ 不显示、不发送
    _max_tokens_param(
        "max_completion_tokens",
        help="Kimi 新接口用 max_completion_tokens（K3 默认 131072）。",
    ),
    *_common_advanced(concurrency=2, timeout_s=120, top_p=False),
)

_QWEN_PARAMS = (
    _temp_param(),
    _max_tokens_param("max_tokens"),
    *_common_advanced(concurrency=2, timeout_s=120),
)

_MIMO_PARAMS = (
    _temp_param(),
    _max_tokens_param("max_tokens"),
    *_common_advanced(concurrency=2, timeout_s=120),
)

#: MiMo 计费/区域变体（《调研-补充》§7 #2 / 用户第 7 问）：两套计费 + 区域
#: * 按量付费：`api.xiaomimimo.com/v1`（`sk-` key）
#: * Token Plan：`token-plan-cn.xiaomimimo.com/v1`（`tp-` key）；SG/EU 域名未解析（标注 verified=false）
_MIMO_BILLING_OPTIONS: tuple[dict[str, Any], ...] = (
    {
        "id": "api",
        "label": "按量付费 API（sk- Key）",
        "regions": [{"id": "cn", "label": "默认（api.xiaomimimo.com）", "base_url": "https://api.xiaomimimo.com/v1", "verified": True}],
        "key_prefix": "sk-",
        "note": "按 token 计费；模型 ID / usage / 价格官方文档未在本地核实。",
    },
    {
        "id": "token-plan",
        "label": "Token Plan（tp- Key）",
        "regions": [
            {"id": "cn", "label": "中国（CN）", "base_url": "https://token-plan-cn.xiaomimimo.com/v1", "verified": True},
            {"id": "sg", "label": "新加坡（SG）· 未验证", "base_url": "https://token-plan-sg.xiaomimimo.com/v1", "verified": False},
            {"id": "eu", "label": "欧洲（EU）· 未验证", "base_url": "https://token-plan-eu.xiaomimimo.com/v1", "verified": False},
        ],
        "key_prefix": "tp-",
        "note": "Token Plan 专属端点与 tp- Key；CN 已实测存在（401 = 未授权），SG/EU 域名本机未解析（未验证）。",
    },
)

# ---------------------------------------------------------------------------
# 官方线路（task-122）：同一厂商的多条官方入口（国内外 / 不同站）
# 前端拿到后做「线路按钮 → 自动换 base_url」；也可在配置里手改 base URL。
# `verified`: True = 官方文档/任务资料给出的地址；False = 未联网核实（以控制台为准）
# ---------------------------------------------------------------------------
_QWEN_ENDPOINTS: tuple[dict[str, Any], ...] = (
    {
        "id": "cn",
        "label": "国内 · 阿里云百炼",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "verified": True,
    },
    {
        "id": "intl",
        "label": "国际 · 阿里云百炼（新加坡）",
        "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "verified": True,
    },
)
_ZHIPU_ENDPOINTS: tuple[dict[str, Any], ...] = (
    {
        "id": "cn",
        "label": "国内 · 智谱开放平台（BigModel）",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "verified": True,
    },
    {
        "id": "intl",
        "label": "国际 · Z.ai",
        "base_url": "https://api.z.ai/api/paas/v4",
        "verified": True,
    },
)
_MOONSHOT_ENDPOINTS: tuple[dict[str, Any], ...] = (
    {
        "id": "cn",
        "label": "国内 · Moonshot 开放平台",
        "base_url": "https://api.moonshot.cn/v1",
        "verified": True,
    },
    {
        "id": "intl",
        "label": "国际 · Moonshot 开放平台",
        "base_url": "https://api.moonshot.ai/v1",
        "verified": True,
    },
)
_MINIMAX_ENDPOINTS: tuple[dict[str, Any], ...] = (
    {
        "id": "cn",
        "label": "国内 · MiniMax 开放平台",
        "base_url": "https://api.minimaxi.com/v1",
        "verified": True,
    },
    {
        "id": "intl",
        "label": "国际 · MiniMax（未验证）",
        "base_url": "https://api.minimax.io/v1",
        "verified": False,
    },
)


# ---------------------------------------------------------------------------
# 厂商目录（顺序 = 前端下拉顺序；ollama 默认排第一）
# ---------------------------------------------------------------------------
PROVIDER_LIST: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        id="ollama",
        display_name="本地 Ollama",
        short_name="Ollama",
        default_base_url="http://127.0.0.1:11434",
        auth="none",
        api="ollama",
        model_list="ollama-tags",
        supports_model_fetch=True,
        supports_vision_probe=True,
        vision_policy="ollama-capabilities",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="options.num_predict",
        params=_OLLAMA_PARAMS,
        reasoning_options=_OLLAMA_REASONING,
        reasoning_default="off",
        notes=(
            "默认本机 http://127.0.0.1:11434；需要局域网 / 其它地址时可在配置里自行修改或新增。"
            "视觉能力用 POST /api/show 的 capabilities 实测（含 vision 即视觉）；本机目前 2 个模型均无 vision。"
            "无需 API Key；思考（think）必须显式发（默认 false）；推理档位按模型 capabilities 的 thinking 判定。"
        ),
        docs="docs.ollama.com/api",
    ),
    ProviderSpec(
        id="openai-compatible",
        display_name="OpenAI 兼容",
        short_name="OpenAI 兼容",
        default_base_url="",
        auth="optional-bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=True,
        supports_vision_probe=False,
        vision_policy="unknown",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_OPENAI_COMPAT_PARAMS,
        reasoning_options=("off", "low", "medium", "high"),
        reasoning_default="off",
        notes=(
            "任意 OpenAI 兼容端点（one-api / new-api / vLLM / LM Studio / llama.cpp / OpenRouter / 企业网关）。"
            "只依赖 {base}/chat/completions 与 {base}/models；Key 可空。能力未知 → 视觉默认「待检测」，请手标。"
            "**自定义 base URL 时 Key 会发往该地址，请确认可信**。"
        ),
        docs="",
    ),
    ProviderSpec(
        id="openai",
        display_name="OpenAI",
        short_name="OpenAI",
        default_base_url="https://api.openai.com/v1",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=True,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_completion_tokens",
        params=_OPENAI_PARAMS,
        reasoning_options=("off", "minimal", "low", "medium", "high", "xhigh", "max"),
        reasoning_default="off",
        notes=(
            "官方称最新模型均支持 text+image 输入；gpt-oss-* 视为纯文本。"
            "推理模型可能拒绝自定义 temperature/top_p（本客户端在 reasoning≠off 时不发送）。"
            "思考：off → reasoning_effort:none；其余档位直接透传 reasoning_effort。"
        ),
        docs="platform.openai.com/docs/api-reference/chat",
    ),
    ProviderSpec(
        id="anthropic",
        display_name="Anthropic",
        short_name="Claude",
        default_base_url="https://api.anthropic.com",
        auth="x-api-key",
        api="anthropic",
        model_list="anthropic-models",
        supports_model_fetch=True,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=False,
        top_p_supported=False,
        max_tokens_field="max_tokens",
        params=_ANTHROPIC_PARAMS,
        reasoning_options=("off", "low", "medium", "high", "xhigh", "max"),
        reasoning_default="off",
        notes=(
            "走原生 /v1/messages：x-api-key + anthropic-version: 2026-10-21；"
            "无 temperature / top_p；max_tokens 必填；思考用 thinking:{type:adaptive|disabled} + output_config.effort。"
            "当前 Claude 模型均支持 text+image；推理档位为模型级（off/low/medium/high/xhigh/max）。"
        ),
        docs="docs.anthropic.com/en/api/messages",
        extra_headers=(("anthropic-version", "2026-10-21"),),
    ),
    ProviderSpec(
        id="google",
        display_name="Google Gemini",
        short_name="Gemini",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=True,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_GOOGLE_PARAMS,
        reasoning_options=("minimal", "low", "medium", "high", "xhigh"),
        reasoning_default="low",
        notes=(
            "按调研建议走 OpenAI 兼容层（Bearer）；Gemini 4 / 3.x 均多模态。"
            "思考：reasoning_effort → thinking_level；Gemini 3/4 不可关闭（**不提供 off**）；"
            "minimal 仅部分模型支持（Helium），默认 low 最稳。"
        ),
        docs="ai.google.dev/gemini-api/docs/openai",
    ),
    ProviderSpec(
        id="deepseek",
        display_name="DeepSeek",
        short_name="DeepSeek",
        default_base_url="https://api.deepseek.com",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=True,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_DEEPSEEK_PARAMS,
        reasoning_options=("off", "low", "high", "max"),
        reasoning_default="off",
        notes=(
            "官方模型表：deepseek-flash 支持视觉；deepseek-v4-pro 纯文本。"
            "默认思考；thinking:{type} 优先于 reasoning_effort；思考模式下 temperature 无效。"
        ),
        docs="api-docs.deepseek.com",
    ),
    ProviderSpec(
        id="zhipu",
        display_name="智谱",
        short_name="GLM",
        default_base_url="https://open.bigmodel.cn/api/paas/v4",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=True,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_ZHIPU_PARAMS,
        reasoning_options=("off", "low", "high", "max"),
        reasoning_default="off",
        notes=(
            "国内端点 open.bigmodel.cn；国际端点 api.z.ai/api/paas/v4。"
            "视觉：GLM-5.4 / GLM-5.3-Flash / GLM-5.3-FlashX / GLM-5V-Turbo / GLM-4.6V* / GLM-4v-flash；"
            "GLM-5.4/5.3/5.3-Flash 强制思考不可关（off 可能被忽略或 400，建议选 low+）。"
            "线路按钮：国内 BigModel / 国际 Z.ai；也可在配置里手改 base URL。"
        ),
        docs="docs.bigmodel.cn",
        endpoints=_ZHIPU_ENDPOINTS,
    ),
    ProviderSpec(
        id="moonshot",
        display_name="月之暗面",
        short_name="Kimi",
        default_base_url="https://api.moonshot.cn/v1",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=True,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=False,
        top_p_supported=False,
        max_tokens_field="max_completion_tokens",
        params=_MOONSHOT_PARAMS,
        reasoning_options=("low", "high", "max"),
        reasoning_default="low",
        notes=(
            "K3 系列始终思考（reasoning_effort low/high/max，无 off/thinking 参数）；K2 系列 2026-12 底下线。"
            "文档未列出 temperature / top_p（未确认）→ 本页不显示、不发送。K3.1 Pro 文档称多模态理解（部分未确认）。"
            "线路按钮：国内 api.moonshot.cn / 国际 api.moonshot.ai；也可在配置里手改 base URL。"
        ),
        docs="platform.moonshot.cn/docs",
        endpoints=_MOONSHOT_ENDPOINTS,
    ),
    ProviderSpec(
        id="qwen",
        display_name="通义千问",
        short_name="Qwen",
        default_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=True,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_QWEN_PARAMS,
        reasoning_options=("off", "on"),
        reasoning_default="off",
        notes=(
            "base URL 与 API Key 的计费方案/地域必须配套（否则 401）；生产建议业务空间专属域名。"
            "视觉：qwen3-vl-* / qwen-vl-ocr / *-omni-*；思考走 extra_body.enable_thinking（原始 body 顶层 enable_thinking）；"
            "部分模型仅思考不可关。"
            "线路按钮：国内百炼 dashscope.aliyuncs.com / 国际 dashscope-intl.aliyuncs.com；也可在配置里手改 base URL。"
        ),
        docs="help.aliyun.com/zh/model-studio",
        endpoints=_QWEN_ENDPOINTS,
    ),
    ProviderSpec(
        id="mimo",
        display_name="小米 MiMo",
        short_name="MiMo",
        default_base_url="https://api.xiaomimimo.com/v1",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=True,
        supports_vision_probe=False,
        vision_policy="unknown",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_MIMO_PARAMS,
        reasoning_options=("off", "on"),
        reasoning_default="off",
        notes=(
            "官方 API 平台已确认存在（OpenAI 兼容 + Anthropic 兼容，Bearer）。**两套计费**（用户拍板）："
            "按量付费 api.xiaomimimo.com/v1（sk- Key）或 Token Plan token-plan-cn.xiaomimimo.com/v1（tp- Key；"
            "SG/EU 域名未验证）。**MiMo v2.6 对话模型（mimo-v2.6-flash / -pro 等）是多模态**（用户明确）→ "
            "视觉按 declared 判定为支持 text+image；asr/tts/voiceclone/voicedesign 等非对话模型为纯文本；其它 mimo 型号 unknown（可手标）。"
            "思考：**默认开启**，off 必须显式发 thinking:{type:disabled}（2026-12-28 探针：不发该字段时 reasoning_tokens>0，"
            "disabled 时为 0；enable_thinking:false 无效）；on → thinking:{type:enabled}。"
            "JSON：response_format:{type:json_object} 实测可用（与 thinking disabled 同发 HTTP 200 裸 JSON）。"
            "模型与参数以 /v1/models 或控制台为准；线路用「计费方式 + 区域」切换（billing_options），也可在配置里手改 base URL。"
        ),
        docs="platform.xiaomimimo.com",
        billing_options=_MIMO_BILLING_OPTIONS,
    ),
    # ---- task-122（2026-12-23）：新增 7 家（官方常见 OpenAI 兼容地址；均可在配置里手改 base URL） ----
    ProviderSpec(
        id="siliconflow",
        display_name="硅基流动",
        short_name="硅基流动",
        default_base_url="https://api.siliconflow.cn/v1",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=True,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_OPENAI_COMPAT_PARAMS,
        reasoning_options=("off",),
        reasoning_default="off",
        notes=(
            "官方 OpenAI 兼容入口 https://api.siliconflow.cn/v1（支持 /v1/models 拉模型列表）。"
            "聚合多厂商模型（Qwen / DeepSeek / GLM / 视觉 VL 等）→ 视觉按模型名规则：含 vl/vision/omni 视为支持；"
            "embedding/rerank/tts/asr 等非对话为纯文本；其余 unknown 可手标。"
            "本客户端暂未映射该家思考字段（reasoning_options 仅 off）。可在配置里手改 base URL。"
        ),
        docs="docs.siliconflow.cn",
    ),
    ProviderSpec(
        id="openrouter",
        display_name="OpenRouter",
        short_name="OpenRouter",
        default_base_url="https://openrouter.ai/api/v1",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=True,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_OPENAI_COMPAT_PARAMS,
        reasoning_options=("off",),
        reasoning_default="off",
        notes=(
            "官方 OpenAI 兼容入口 https://openrouter.ai/api/v1（/api/v1/models 可拉模型列表，模型 id 形如 vendor/model）。"
            "聚合多厂商 → 视觉按模型名规则：含 vl/vision/omni 视为支持；其余 unknown 可手标（模型行里可手标 input=image）。"
            "本客户端暂未映射该家思考字段（reasoning_options 仅 off）。可在配置里手改 base URL。"
        ),
        docs="openrouter.ai/docs",
    ),
    ProviderSpec(
        id="minimax",
        display_name="MiniMax",
        short_name="MiniMax",
        default_base_url="https://api.minimaxi.com/v1",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=False,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_OPENAI_COMPAT_PARAMS,
        reasoning_options=("off",),
        reasoning_default="off",
        notes=(
            "官方 OpenAI 兼容入口：国内 https://api.minimaxi.com/v1；国际 https://api.minimax.io/v1（未联机核实，verified=false）。"
            "模型列表接口未确认 → supports_model_fetch=false，请手填模型 id（如 minimax-vl-01 / MiniMax-M2 等，以控制台为准）。"
            "视觉按名称规则：含 vl/vision → 支持；其余 unknown 可手标。"
            "本客户端暂未映射该家思考字段（reasoning_options 仅 off）。可在配置里手改 base URL。"
        ),
        docs="platform.minimaxi.com/document",
        endpoints=_MINIMAX_ENDPOINTS,
    ),
    ProviderSpec(
        id="xai",
        display_name="xAI",
        short_name="Grok",
        default_base_url="https://api.x.ai/v1",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=True,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_OPENAI_COMPAT_PARAMS,
        reasoning_options=("off",),
        reasoning_default="off",
        notes=(
            "官方 OpenAI 兼容入口 https://api.x.ai/v1（支持 /v1/models 拉模型列表）。"
            "视觉按模型名规则：含 vision/vl（如 grok-2-vision）→ 支持；grok-4 等未带关键词的 → unknown（可手标）。"
            "本客户端暂未映射该家思考字段（reasoning_options 仅 off）。可在配置里手改 base URL。"
        ),
        docs="docs.x.ai",
    ),
    ProviderSpec(
        id="baidu",
        display_name="百度文心",
        short_name="文心",
        default_base_url="https://qianfan.baidubce.com/v2",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=False,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_OPENAI_COMPAT_PARAMS,
        reasoning_options=("off",),
        reasoning_default="off",
        notes=(
            "官方千帆 V2 OpenAI 兼容入口 https://qianfan.baidubce.com/v2（/chat/completions；v2 自带版本，不再补 /v1）。"
            "模型列表接口未确认 → supports_model_fetch=false，请手填模型 id（如 ernie-4.5-* / ernie-4.5-vl-*）。"
            "视觉按名称规则：含 vl/vision → 支持；其余 unknown 可手标。"
            "本客户端暂未映射该家思考字段（reasoning_options 仅 off）。可在配置里手改 base URL。"
        ),
        docs="cloud.baidu.com/doc/qianfan-api",
    ),
    ProviderSpec(
        id="iflytek",
        display_name="讯飞星火",
        short_name="星火",
        default_base_url="https://spark-api-open.xf-yun.com/v1",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=False,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_OPENAI_COMPAT_PARAMS,
        reasoning_options=("off",),
        reasoning_default="off",
        notes=(
            "官方星火 HTTP OpenAI 兼容入口 https://spark-api-open.xf-yun.com/v1（Bearer 用 APIPassword/APIKey；"
            "注意不同于 WebSocket 的 spark-api.xf-yun.com）。"
            "模型列表接口未确认 → supports_model_fetch=false，请手填模型 id（如 4.0Ultra / generalv3.5 / lite / pro-128k 等）。"
            "视觉按名称规则：含 vision/vl → 支持；其余 unknown 可手标。"
            "本客户端暂未映射该家思考字段（reasoning_options 仅 off）。可在配置里手改 base URL。"
        ),
        docs="www.xfyun.cn/doc/spark/",
    ),
    ProviderSpec(
        id="doubao",
        display_name="豆包",
        short_name="豆包",
        default_base_url="https://ark.cn-beijing.volces.com/api/v3",
        auth="bearer",
        api="openai",
        model_list="openai-models",
        supports_model_fetch=False,
        supports_vision_probe=False,
        vision_policy="rules",
        temperature_supported=True,
        top_p_supported=True,
        max_tokens_field="max_tokens",
        params=_OPENAI_COMPAT_PARAMS,
        reasoning_options=("off",),
        reasoning_default="off",
        notes=(
            "官方火山方舟 OpenAI 兼容入口 https://ark.cn-beijing.volces.com/api/v3（/chat/completions；/api/v3 自带版本，不再补 /v1）。"
            "方舟模型 id 通常是推理接入点 ep-… 或 doubao-seed-…（以控制台为准）；模型列表接口未确认 → "
            "supports_model_fetch=false，请手填。视觉按名称规则：含 vision/vl → 支持（如 doubao-1.5-vision-pro / doubao-seed-1.6-vision）；"
            "其余 unknown 可手标。本客户端暂未映射该家思考字段（reasoning_options 仅 off）。可在配置里手改 base URL。"
        ),
        docs="www.volcengine.com/docs/82379",
    ),
)

PROVIDERS: dict[str, ProviderSpec] = {spec.id: spec for spec in PROVIDER_LIST}

#: 自动化翻译/打标等「必须返回 JSON 正文」的调用可以安全约束 JSON 输出的 provider。
#: * ollama：原生 `format: "json"`（自动化一直使用）；
#: * mimo：2026-12-28 探针实测 `response_format: {"type": "json_object"}` 被接受且返回裸 JSON；
#: * openai：官方文档支持 `response_format`（json_object）；
#: * deepseek：调研文档列出 `response_format`（2026-12 官方参数表）；
#: * moonshot：调研文档列出 `response_format`（text/json_object/json_schema），Kimi 系列支持。
#: 未列出的 provider 保持旧行为（不自动附加 response_format）：
#: anthropic 原生协议无此字段；zhipu 仅 GLM-5.3 系列及以上支持、qwen 仅部分模型支持（模型级差异）；
#: openai-compatible / 聚合网关 / 其余厂商是否支持未知 —— 宁可不发，也不能让请求 400。
JSON_MODE_PROVIDERS: frozenset[str] = frozenset({"ollama", "mimo", "openai", "deepseek", "moonshot"})


def supports_json_mode(provider_id: str | None) -> bool:
    """该 provider 的对话调用是否可以自动附加 JSON 输出约束（`format='json'`）。"""
    return str(provider_id or "").strip().lower() in JSON_MODE_PROVIDERS


# ---------------------------------------------------------------------------
# 真流式（SSE）：能力声明 + 增量解析（OpenAI 兼容 `chat.completions` 风格）
# ---------------------------------------------------------------------------
#: 支持 OpenAI 兼容 SSE 真流式的 provider：所有 `api == "openai"` 的厂商共用同一协议
#: （MiMo 2026-12-28 实测：`delta.reasoning_content` / `delta.content` / 末块 usage / `[DONE]`）。
#: Ollama 原生（NDJSON）与 Anthropic 原生（`message_start`/`content_block_delta` 事件流）
#: 本轮**不实现** → `chat_stream` 自动回退非流式（不报错）。
STREAM_OPENAI_SSE_PROVIDERS: frozenset[str] = frozenset(
    spec.id for spec in PROVIDER_LIST if spec.api == "openai"
)

#: 流式请求附加 `stream_options={"include_usage": true}` 的厂商：MiMo 实测支持（P1-6 探针）、
#: OpenAI 官方要求、DeepSeek 文档支持。其它 OpenAI 兼容网关不强行发（避免 400）；
#: `chat_stream` 在带该字段被 400 拒绝时会自动去掉重试，再不行回退非流式。
STREAM_USAGE_OPTION_PROVIDERS: frozenset[str] = frozenset({"mimo", "openai", "deepseek"})


def supports_openai_sse(provider_id: str | None) -> bool:
    """该 provider 是否可用 OpenAI 兼容 SSE 真流式（`chat_stream` 的能力判定）。"""
    key = str(provider_id or "").strip().lower()
    if key == "custom":  # 与 get_provider 的旧称归一一致
        key = "openai-compatible"
    spec = PROVIDERS.get(key)
    return bool(spec is not None and spec.api == "openai")


def stream_uses_include_usage(provider_id: str | None) -> bool:
    """流式请求是否附加 `stream_options.include_usage`（拿末块 usage）。"""
    return str(provider_id or "").strip().lower() in STREAM_USAGE_OPTION_PROVIDERS


class SseEvent(NamedTuple):
    """一个完整的 SSE 事件（空行分隔；多行 `data:` 已按规范用 `\\n` 连接）。"""

    event: str | None
    data: str
    id: str | None = None
    retry: int | None = None


_SSE_MAX_LINE_CHARS = 4_000_000


class SseDecoder:
    """增量 Server-Sent Events 解码器（纯函数式：只吃 bytes/str，不碰 HTTP）。

    * 任意切分：半包、半个 UTF-8 字符（`codecs` 增量解码）、跨 chunk 的 `\\r\\n`；
    * 空行切事件；`:` 开头是注释/心跳（忽略）；多行 `data:` 用 `\\n` 连接；
    * 行结束符兼容 `\\r\\n` / `\\n` / `\\r`；
    * `finish()` 在 EOF 时刷出最后一行与最后一个未以空行结束的事件（容错：有的网关省略末尾空行）。
    """

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buffer = ""
        self._event: str | None = None
        self._data: list[str] = []
        self._id: str | None = None
        self._retry: int | None = None

    def feed(self, chunk: bytes | str) -> list[SseEvent]:
        text = chunk if isinstance(chunk, str) else self._decoder.decode(chunk)
        if text:
            self._buffer += text
        events: list[SseEvent] = []
        while True:
            line_end = self._find_line_end()
            if line_end is None:
                break
            line, consume = line_end
            self._buffer = self._buffer[consume:]
            event = self._handle_line(line)
            if event is not None:
                events.append(event)
        if len(self._buffer) > _SSE_MAX_LINE_CHARS:
            raise ValueError(f"SSE 单行过大（>{_SSE_MAX_LINE_CHARS} 字符）")
        return events

    def finish(self) -> list[SseEvent]:
        """EOF：把解码器残留 + 未换行的最后一行 + 未以空行结束的事件都刷出来。"""
        events: list[SseEvent] = []
        tail = self._decoder.decode(b"", final=True)
        if tail:
            self._buffer += tail
        if self._buffer:
            raw = self._buffer
            self._buffer = ""
            raw = raw.removesuffix("\r")
            event = self._handle_line(raw)
            if event is not None:
                events.append(event)
        event = self._dispatch()
        if event is not None:
            events.append(event)
        return events

    def _find_line_end(self) -> tuple[str, int] | None:
        buf = self._buffer
        for index, char in enumerate(buf):
            if char == "\n":
                return buf[:index], index + 1
            if char == "\r":
                if index + 1 >= len(buf):
                    return None  # 可能是跨 chunk 的 \r\n：等下一块
                if buf[index + 1] == "\n":
                    return buf[:index], index + 2
                return buf[:index], index + 1
        return None

    def _handle_line(self, line: str) -> SseEvent | None:
        if line == "":
            return self._dispatch()
        if line.startswith(":"):
            return None
        field_name, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field_name == "data":
            self._data.append(value)
        elif field_name == "event":
            self._event = value
        elif field_name == "id":
            self._id = value
        elif field_name == "retry":
            try:
                self._retry = int(value)
            except ValueError:
                pass
        # 其它字段（含未知字段）按规范忽略
        return None

    def _dispatch(self) -> SseEvent | None:
        event_name, data_lines = self._event, self._data
        event_id, retry = self._id, self._retry
        self._event, self._data, self._id, self._retry = None, [], None, None
        if not data_lines:
            return None
        return SseEvent(event=event_name, data="\n".join(data_lines), id=event_id, retry=retry)


class SsePayloadError(ValueError):
    """SSE `data:` 行是上游错误事件 / 不是合法 JSON（由 service 转成 `ApiError`）。"""

    def __init__(
        self, message: str, *, summary: str = "", event: str | None = None, payload: object = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.summary = summary or ""
        self.event = event
        self.payload = payload


_REASONING_DELTA_KEYS = ("reasoning_content", "reasoning", "thinking")


def _delta_text(value: object) -> str:
    """把 delta 的 content / reasoning 归一成文本（兼容 content parts 数组）。"""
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
                if kind in {None, "text", "output_text", "reasoning_text"}:
                    parts.append(str(item.get("text") or ""))
        return "".join(parts)
    if isinstance(value, dict):
        return str(value.get("text") or value.get("content") or "")
    return str(value)


def _stream_error_summary(payload: object, fallback: str = "") -> str:
    """从 SSE 错误载荷里压一行可读摘要（不脱敏；service 层再做脱敏）。"""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            text = str(error.get("message") or error.get("type") or error.get("code") or "")
            if text.strip():
                return " ".join(text.split())[:240]
        elif isinstance(error, str) and error.strip():
            return " ".join(error.split())[:240]
        for key in ("message", "detail", "msg"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return " ".join(value.split())[:240]
    return " ".join(str(fallback or "").split())[:240]


def _usage_has_tokens(usage: object) -> bool:
    if not isinstance(usage, dict):
        return False
    for key in (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
        "prompt_cache_hit_tokens",
        "prompt_cache_miss_tokens",
    ):
        if usage.get(key) is not None:
            return True
    return False


@dataclass
class OpenAIStreamAccumulator:
    """OpenAI 兼容 `chat.completions` SSE 累积器：**content 与 reasoning 严格分通道**。

    * 思考字段按 `reasoning_content` > `reasoning` > `thinking` 取值（与 `normalize_profile_response` 同口径）；
    * `delta.content` 支持 str / content parts 数组；也兼容个别网关在 `choices[0].message` 里回整包；
    * `finish_reason` 取最后一个非空值；`usage` 取最后一个带 token 字段的块（MiMo/OpenAI 都在末块）；
    * `[DONE]` 只置 `saw_done`，不发 delta。
    """

    content_parts: list[str] = field(default_factory=list)
    thinking_parts: list[str] = field(default_factory=list)
    model: str | None = None
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None
    saw_done: bool = False
    parsed_events: int = 0

    @property
    def content(self) -> str:
        return "".join(self.content_parts)

    @property
    def thinking(self) -> str:
        return "".join(self.thinking_parts)

    @property
    def content_len(self) -> int:
        return sum(len(part) for part in self.content_parts)

    @property
    def thinking_len(self) -> int:
        return sum(len(part) for part in self.thinking_parts)

    def consume(
        self, data: str, *, event: str | None = None
    ) -> tuple[list[tuple[str, str]], bool]:
        """消费一条 SSE `data`；返回 `([("reasoning"|"content", text)], done)`。

        上游在流内报错 / data 不是合法 JSON 对象 → 抛 `SsePayloadError`（不静默吞）。
        """
        text = (data or "").strip()
        if not text:
            return [], False
        if text == "[DONE]":
            self.saw_done = True
            return [], True
        payload: object = None
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if event == "error" or (isinstance(payload, dict) and payload.get("error")):
            raise SsePayloadError(
                "上游在流内返回错误",
                summary=_stream_error_summary(payload, fallback=text),
                event=event,
                payload=payload,
            )
        if payload is None:
            raise SsePayloadError("SSE data 不是合法 JSON", summary=text[:240], event=event)
        if not isinstance(payload, dict):
            raise SsePayloadError("SSE data 不是 JSON 对象", summary=text[:240], event=event)
        # 有些网关把错误包成 {"type":"error","message":...} 或 {"object":"error",...}
        if str(payload.get("type") or "").lower() == "error" or str(payload.get("object") or "").lower() == "error":
            raise SsePayloadError(
                "上游在流内返回错误",
                summary=_stream_error_summary(payload, fallback=text),
                event=event,
                payload=payload,
            )
        self.parsed_events += 1
        model = payload.get("model")
        if isinstance(model, str) and model.strip():
            self.model = model.strip()
        usage = payload.get("usage")
        if _usage_has_tokens(usage):
            self.usage = dict(usage)  # type: ignore[arg-type]
        deltas: list[tuple[str, str]] = []
        choices = payload.get("choices")
        first: dict[str, Any] | None = None
        if isinstance(choices, list) and choices:
            for item in choices:
                if isinstance(item, dict) and item.get("index", 0) in (0, None):
                    first = item
                    break
            if first is None:
                first = choices[0] if isinstance(choices[0], dict) else None
        if first is not None:
            finish = first.get("finish_reason")
            if isinstance(finish, str) and finish.strip():
                self.finish_reason = finish.strip()
            delta = first.get("delta")
            delta = delta if isinstance(delta, dict) else {}
            message = first.get("message")
            message = message if isinstance(message, dict) else {}
            reasoning_text = ""
            content_text = ""
            for source in (delta, message):
                if not reasoning_text:
                    for key in _REASONING_DELTA_KEYS:
                        value = _delta_text(source.get(key))
                        if value:
                            reasoning_text = value
                            break
                if not content_text:
                    value = _delta_text(source.get("content"))
                    if value:
                        content_text = value
            if not content_text:
                content_text = _delta_text(first.get("text"))
            if reasoning_text:
                self.thinking_parts.append(reasoning_text)
                deltas.append(("reasoning", reasoning_text))
            if content_text:
                self.content_parts.append(content_text)
                deltas.append(("content", content_text))
        return deltas, self.saw_done


def get_provider(provider_id: str) -> ProviderSpec:
    """按 id 取厂商；未知 id 抛 KeyError（API 层转 422）。"""
    key = str(provider_id or "").strip().lower()
    if key == "custom":  # 调研里的旧称 → 统一成 openai-compatible
        key = "openai-compatible"
    if key not in PROVIDERS:
        raise KeyError(f"未知厂商: {provider_id!r}（可选: {', '.join(PROVIDERS)}）")
    return PROVIDERS[key]


def list_providers() -> list[dict[str, Any]]:
    return [spec.to_dict() for spec in PROVIDER_LIST]


# ---------------------------------------------------------------------------
# URL 拼装（base_url 是"前缀"，用户可能填到根、/v1、/api/paas/v4 等）
# ---------------------------------------------------------------------------
#: 已经带版本/兼容层前缀的 base 后缀（不再追加 `/v1`）
_OPENAI_READY_SUFFIXES = (
    "/v1beta/openai",
    "/compatible-mode/v1",
    "/api/paas/v4",
    "/paas/v4",
    "/api/v3",
    "/v1beta",
    "/openai",
    "/v1",
    "/v4",
    "/v3",
    "/v2",
)


def openai_root(base_url: str) -> str:
    """OpenAI 兼容端点根：只填主机时补 `/v1`；已带版本后缀（/v1、/v4、/compatible-mode/v1…）则原样。"""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("base_url 为空")
    if base.endswith(_OPENAI_READY_SUFFIXES):
        return base
    return base + "/v1"


def openai_chat_url(base_url: str) -> str:
    return openai_root(base_url) + "/chat/completions"


def openai_models_url(base_url: str) -> str:
    return openai_root(base_url) + "/models"


def anthropic_root(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("base_url 为空")
    return base if base.endswith("/v1") else base + "/v1"


def anthropic_messages_url(base_url: str) -> str:
    return anthropic_root(base_url) + "/messages"


def anthropic_models_url(base_url: str) -> str:
    return anthropic_root(base_url) + "/models"


def ollama_url(base_url: str, path: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("base_url 为空")
    if not path.startswith("/"):
        path = "/" + path
    return base + path


# ---------------------------------------------------------------------------
# 视觉多模态判定（按"模型"而不是按厂商；调研 §2.3 / §4.3）
# ---------------------------------------------------------------------------
def _looks_like(model: str, *needles: str) -> bool:
    m = model.lower()
    return any(needle in m for needle in needles)


#: task-122 新增 7 家：聚合/多模型厂商 → 视觉按「模型名规则」判；不认识 → unknown（可手标）
_NAME_RULE_PROVIDERS = frozenset(
    {"siliconflow", "openrouter", "minimax", "xai", "baidu", "iflytek", "doubao"}
)
#: 名字里带独立词 vl / vl2 / vision / omni / multimodal / vlm → 视为多模态
_VISION_NAME_RE = re.compile(r"(^|[-_/.: ])(vl\d*|vision|omni|multimodal|vlm)([-_/. :]|$)")
#: 明显非对话（向量/重排/语音/审核/生成）→ 纯文本
_NON_CHAT_NAME_HINTS = (
    "embedding",
    "embed",
    "rerank",
    "tts",
    "asr",
    "audio",
    "speech",
    "voice",
    "whisper",
    "transcribe",
    "realtime",
    "moderation",
    "dall-e",
    "imagen",
    "veo",
    "sora",
    "diffusion",
    "video-gen",
)


def _vision_by_name(lower: str) -> tuple[bool | None, str]:
    """按模型名判视觉（task-122 新增 7 家共用；不认识的返回 unknown，可手标）。"""
    if any(hint in lower for hint in _NON_CHAT_NAME_HINTS):
        return False, "declared"
    if _VISION_NAME_RE.search(lower):
        return True, "declared"
    return None, "unknown"


def reasoning_efforts_for_model(
    provider: str,
    model_id: str = "",
    capabilities: list[str] | tuple[str, ...] | None = None,
) -> tuple[list[str], str]:
    """模型级推理档位：返回 `(efforts, default)`。

    依据《调研-补充》§2.4 / §7：**推理档位是模型级能力**（不是 provider 级参数）。
    * `ollama`：看 `/api/show` 的 capabilities——**已探测**时含 `thinking` → `["off","on"]`，否则 `["off"]`；
      未探测（手动添加 / 老配置迁移 / show 失败）→ 给完整词表 `["off","on"]`（用户可自行选择，请求时再校验）；
    * 其它厂商：先用该厂商允许的档位词表（后续如拿到模型元数据可再细分）；
    * `default` 必须落在 `efforts` 里（off 存在则 off，否则取第一位）。
    """
    spec = get_provider(provider)
    if spec.id == "ollama":
        if capabilities is None:
            return ["off", "on"], "off"
        caps = {str(cap).lower() for cap in capabilities}
        if "thinking" in caps:
            return ["off", "on"], "off"
        return ["off"], "off"
    efforts = list(spec.reasoning_options)
    default = spec.reasoning_default if spec.reasoning_default in efforts else (efforts[0] if efforts else "off")
    return efforts, default


def mimo_base_url(billing: str | None, region: str | None = None) -> str:
    """MiMo 的 base URL（`billing: api | token-plan` × 区域；SG/EU 未验证）。"""
    spec = get_provider("mimo")
    wanted_billing = (billing or "api").strip().lower()
    wanted_region = (region or "cn").strip().lower()
    for option in spec.billing_options:
        if option.get("id") != wanted_billing:
            continue
        for item in option.get("regions", []):
            if item.get("id") == wanted_region:
                return str(item["base_url"])
        return str(option["regions"][0]["base_url"])
    return spec.default_base_url


def default_base_url_for(provider: str, *, billing: str | None = None, region: str | None = None) -> str:
    """选厂商（+ MiMo 计费/区域）时自动填的默认 base URL。"""
    spec = get_provider(provider)
    if spec.id == "mimo" and (billing or region):
        return mimo_base_url(billing, region)
    return spec.default_base_url


def resolve_vision(provider: str, model_id: str) -> tuple[bool | None, str]:
    """按厂商 + 模型名判定视觉能力：返回 `(True|False|None, source)`。

    source: `declared`（调研名单/命名规则）或 `unknown`（待检测，可手标）。
    Ollama 的权威信号是 `/api/show` capabilities（在 fetch 时探测），这里不猜。
    """
    model = (model_id or "").strip()
    lower = model.lower()
    if not model:
        return None, "unknown"
    if provider == "ollama":
        return None, "unknown"  # 只能靠 /api/show
    if provider == "openai-compatible":
        return None, "unknown"  # 调研：不要按名字猜，用户手标
    if provider == "mimo":
        # task-122（用户明确）：MiMo v2.6 对话模型（mimo-v2.6-flash / -pro 等）是多模态；
        # asr/tts/voiceclone/voicedesign 等非对话模型为纯文本；其它 mimo 型号仍 unknown（可手标）。
        if _looks_like(
            lower,
            "asr",
            "tts",
            "voiceclone",
            "voice-clone",
            "voicedesign",
            "voice-design",
            "voice",
            "audio",
            "speech",
            "embedding",
            "transcribe",
            "realtime",
        ):
            return False, "declared"
        if lower.startswith(("mimo-v2.6", "mimo-v2-6")):
            return True, "declared"
        return _vision_by_name(lower)
    if provider == "openai":
        if _looks_like(
            lower,
            "embedding",
            "tts",
            "whisper",
            "dall-e",
            "moderation",
            "transcribe",
            "audio",
            "realtime",
            "sora",
            "image",
        ):
            return False, "declared"
        if "gpt-oss" in lower:
            return False, "declared"
        if lower.startswith(("gpt-4o", "gpt-4.1", "gpt-5", "gpt-6", "chat-latest", "o1", "o3", "o4")):
            return True, "declared"
        return None, "unknown"
    if provider == "anthropic":
        if lower.startswith("claude"):
            return True, "declared"
        return None, "unknown"
    if provider == "google":
        if _looks_like(lower, "embedding", "aqa", "imagen", "veo", "tts", "audio", "live"):
            return False, "declared"
        if lower.startswith("gemini"):
            return True, "declared"
        return None, "unknown"
    if provider == "deepseek":
        if lower.startswith("deepseek-flash") or lower.startswith("deepseek-v4.1-flash"):
            return True, "declared"
        if lower.startswith(("deepseek-v4-pro", "deepseek-reasoner", "deepseek-chat")):
            return False, "declared"
        return None, "unknown"
    if provider == "zhipu":
        if "glm-ocr" in lower:
            return True, "declared"
        if re.search(r"glm-(5v|5\.4|5\.3-flash|4\.6v|4\.1v|4v)", lower):
            return True, "declared"
        if re.match(r"^(glm-5\b|glm-5\.|glm-4\.7|glm-4\.6|glm-4\.5|glm-4-flash|glm-4\b|autoglm)", lower):
            return False, "declared"
        return None, "unknown"
    if provider == "moonshot":
        if lower.startswith("kimi-k3.1-pro"):
            return True, "declared"
        if lower.startswith("kimi-k2"):
            return False, "declared"
        return None, "unknown"
    if provider == "qwen":
        if "vl" in lower or "omni" in lower:
            return True, "declared"
        if lower.startswith(("qwen", "qwen-mt", "qwen-long")):
            return False, "declared"
        return None, "unknown"
    if provider in _NAME_RULE_PROVIDERS:
        # task-122 新增 7 家：聚合/多模型厂商，按模型名规则；不认识 → unknown（可手标）
        return _vision_by_name(lower)
    return None, "unknown"
