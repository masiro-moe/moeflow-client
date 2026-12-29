"""模型商配置（profile）：多配置 / 别名 / 获取模型并勾选 / 模型级能力 / 迁移。

用户 2026-12-22 拍板（`15-client/本地自动化-重新规划.md` §12 + `调研-补充.md` §1/§2.4/§7）：

* LLM 设置 = **模型商管理**：可建/删多个配置（同厂商可多套），每个有**别名**；
* 默认仅预置一条「本机 Ollama」（`http://127.0.0.1:11434`）；不预置任何局域网 / 测试 IP 配置
  （Round17 用户要求：本机测试用的局域网 IP 不得随默认配置打包；需要局域网 Ollama 时由用户自行新增）；
* **模型 = 获取模型列表 + 勾选**（可多选；拉不到允许手填）；**新获取的模型默认不勾选**，
  也**不自动设默认模型**（`is_default` 默认 false；"当前模型"由前端 localStorage 记）；
* **模型级能力**（不是 provider 级）：
  - `input = ["text","image"]`（文本/图片 复选，至少一种）→ 视觉徽标 / 看图可用；
    `input_source`: `probed`（Ollama `/api/show` capabilities）/ `declared`（厂商名单）/ `manual`（手标）/ `unknown`（待检测）；
  - `reasoning_efforts` + `reasoning_default`：该模型支持的推理档位与默认档位；
* **MiMo**：`billing: api | token-plan` + 区域（CN 已验证；SG/EU 未验证）→ 自动填对应 base URL；
* **Key 只写不读**：存独立 `secrets.json`（DPAPI 加密，`llm/secrets.py`），本文件**永不存 key**；
* **老 `config.toml [llm]` 单配置保留兼容**，首次访问 profiles 时迁移为第 1 个 profile。

存储：`<data_dir>/llm_profiles.json`（独立于 `config.toml` 正文；不随配置导出/上传）。
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from ..db import now_ms
from ..ids import new_ulid
from .config import (
    LlmConfig,
    LlmConfigError,
    llm_section_present,
    load_llm_config,
    normalize_api_key,
    normalize_base_url,
    read_llm_section,
    save_llm_config,
)
from .providers import (
    DEFAULT_PROVIDER,
    PARAM_KEYS,
    PARAM_LIMITS,
    ProviderSpec,
    default_base_url_for,
    get_provider,
    reasoning_efforts_for_model,
    resolve_vision,
)
from .secrets import (
    LEGACY_SECRET_REF,
    SecretStore,
    mask_secret,
    profile_secret_ref,
)

__all__ = [
    "DEFAULT_LOCAL_ALIAS",
    "INPUT_MODALITIES",
    "LOCAL_OLLAMA_BASE_URL",
    "ModelEntry",
    "Profile",
    "ProfileCreateRequest",
    "ProfileDraftRequest",
    "ProfileNotFoundError",
    "ProfileStore",
    "ProfileUpdateRequest",
    "ProfileValidationError",
    "parse_profile_id",
    "resolve_model_entry",
]

PROFILES_FILE_NAME = "llm_profiles.json"
PROFILE_ID_PREFIX = "lp_"
_LOCAL_BASE = "http://127.0.0.1:11434"
#: 默认本机 Ollama（Round17：默认配置只保留本机，测试机 IP 不再预置）
LOCAL_OLLAMA_BASE_URL = _LOCAL_BASE
DEFAULT_LOCAL_ALIAS = "本机 Ollama"

INPUT_MODALITIES = ("text", "image")
_REASONING_VALUES = ("off", "on", "minimal", "low", "medium", "high", "xhigh", "max")

_PROFILE_ID_RE = re.compile(r"^lp_[0-9A-HJKMNP-TV-Z]{26}$")
_MAX_MODELS = 500
_MAX_ALIAS = 80
_MAX_EXTRA_BODY_BYTES = 16_384
_RESERVED_HEADERS = frozenset(
    {"authorization", "x-api-key", "x-goog-api-key", "anthropic-version", "content-type", "host", "content-length"}
)
_NULLABLE_PARAMS = frozenset({"temperature", "top_p", "max_tokens", "context_window"})


class ProfileValidationError(ValueError):
    """profile 字段非法（API 层转 422 `LLM_PROFILE_INVALID`）。"""


class ProfileNotFoundError(LookupError):
    """profile 不存在（API 层转 404 `LLM_PROFILE_NOT_FOUND`）。"""


def parse_profile_id(value: str) -> str:
    """校验 profile id 形态（`lp_<ULID>`），非法抛 ValueError。"""
    text = str(value or "").strip()
    if not _PROFILE_ID_RE.fullmatch(text):
        raise ProfileValidationError(f"profile id 必须是 lp_<ULID>，收到 {value!r}")
    return text


def _new_profile_id() -> str:
    return PROFILE_ID_PREFIX + new_ulid()


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class ModelEntry(BaseModel):
    """一个模型行：勾选 + 模型级能力（输入类型 / 推理档位）+ 元数据。

    `input` 缺省（None）时按 `input_source`/厂商规则自动判定；`input_source`:
    `probed`（Ollama capabilities）/ `declared`（厂商名单）/ `manual`（手标）/ `unknown`（待检测）/ `auto`。
    """

    id: str = Field(min_length=1, max_length=300)
    name: str | None = Field(default=None, max_length=200)
    input: list[str] | None = None
    input_source: Literal["auto", "probed", "declared", "manual", "unknown"] = "auto"
    reasoning_efforts: list[str] | None = None
    reasoning_default: str | None = None
    context_window: int | None = Field(default=None, ge=0, le=100_000_000)
    max_tokens: int | None = Field(default=None, ge=0, le=10_000_000)
    checked: bool = True

    @field_validator("id")
    @classmethod
    def _strip_id(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("模型 id 不能为空")
        return text


class ProfileDraftRequest(BaseModel):
    """未保存草稿的探测请求（`/llm/profiles/fetch-models`、`/llm/profiles/test`）。

    可带 `profile_id`：缺省字段回落到已保存 profile + 已保存 Key（编辑弹窗用）。
    """

    profile_id: str | None = None
    provider: str | None = None
    base_url: str | None = Field(default=None, max_length=2048)
    api_key: str | None = Field(default=None, max_length=4096, repr=False)
    billing: str | None = Field(default=None, max_length=32)
    region: str | None = Field(default=None, max_length=16)
    model: str | None = Field(default=None, max_length=300)
    reasoning: str | None = Field(default=None, max_length=20)
    params: dict[str, Any] | None = None
    extra_body: dict[str, Any] | None = None
    extra_headers: dict[str, str] | None = None


class ProfileCreateRequest(BaseModel):
    alias: str = Field(default="", max_length=_MAX_ALIAS)
    provider: str = DEFAULT_PROVIDER
    base_url: str | None = Field(default=None, max_length=2048)
    billing: str | None = Field(default=None, max_length=32)
    region: str | None = Field(default=None, max_length=16)
    models: list[ModelEntry] | None = None
    params: dict[str, Any] | None = None
    extra_body: dict[str, Any] | None = None
    extra_headers: dict[str, str] | None = None
    is_default: bool = False
    enabled: bool = True
    #: 只写不读：保存后 GET 只返回 has_api_key + 末 4 位（DPAPI 加密落盘）
    api_key: str | None = Field(default=None, max_length=4096, repr=False)


class ProfileUpdateRequest(BaseModel):
    """`PUT /llm/profiles/{id}`：省略字段 = 保持不变；`api_key` 留空 = 保留原 Key。"""

    alias: str | None = Field(default=None, max_length=_MAX_ALIAS)
    provider: str | None = None
    base_url: str | None = Field(default=None, max_length=2048)
    billing: str | None = Field(default=None, max_length=32)
    region: str | None = Field(default=None, max_length=16)
    models: list[ModelEntry] | None = None
    params: dict[str, Any] | None = None
    extra_body: dict[str, Any] | None = None
    extra_headers: dict[str, str] | None = None
    is_default: bool | None = None
    enabled: bool | None = None
    api_key: str | None = Field(default=None, max_length=4096, repr=False)
    clear_api_key: bool = False


# ---------------------------------------------------------------------------
# 模型级能力解析
# ---------------------------------------------------------------------------
def _derive_input(provider: str, model_id: str, source: str, raw_input: list[str] | None) -> tuple[list[str], str]:
    """计算模型行的 `input` 与归一化 source（至少含一种输入类型）。"""
    cleaned = [item for item in (raw_input or []) if item in INPUT_MODALITIES]
    if source == "manual":
        if not cleaned:
            raise ProfileValidationError(f"模型 {model_id} 的输入类型至少保留一种（文本 / 图片）")
    if source in {"manual", "probed", "declared"}:
        if not cleaned:
            # 未显式给 input：probed/declared 按规则推导；manual 至少文本
            if source == "manual":
                cleaned = ["text"]
            else:
                vision, _ = resolve_vision(provider, model_id)
                cleaned = ["text"] + (["image"] if vision is True else [])
        # 去重保序；probed/declared 的输入类型由能力决定（至少文本或图片）
        unique: list[str] = []
        for item in cleaned:
            if item not in unique:
                unique.append(item)
        return unique, source
    if source == "unknown":
        # task-122：`unknown` 只是"厂商规则尚未判定"；若规则现在已 declared（MiMo v2.6 对话模型 /
        # 新 7 家 vl 命名等），解析时以 declared 为准 —— 旧表单/旧数据把 unknown 写回来也不会把
        # 已声明的视觉能力降回"未知"（manual/probed 仍然优先，不走这里）。
        vision, resolved = resolve_vision(provider, model_id)
        if resolved == "declared" and vision is not None:
            return (["text", "image"] if vision else ["text"]), "declared"
        return ["text"], "unknown"
    # auto：按厂商规则判定（Ollama → unknown 待检测）
    vision, resolved = resolve_vision(provider, model_id)
    if resolved == "declared" and vision is not None:
        return (["text", "image"] if vision else ["text"]), "declared"
    return ["text"], "unknown"


def _derive_reasoning(
    provider: str, model_id: str, efforts: list[str] | None, default: str | None
) -> tuple[list[str], str]:
    spec = get_provider(provider)
    allowed = set(spec.reasoning_options)
    auto_efforts, auto_default = reasoning_efforts_for_model(provider, model_id)
    if efforts is None or len(efforts) == 0:
        return auto_efforts, auto_default
    cleaned: list[str] = []
    for item in efforts:
        if item not in _REASONING_VALUES:
            raise ProfileValidationError(f"未知推理档位: {item!r}")
        if item not in allowed:
            raise ProfileValidationError(
                f"{spec.short_name} 的推理档位只支持 {sorted(allowed)}，收到 {item!r}"
            )
        if item not in cleaned:
            cleaned.append(item)
    if not cleaned:
        return auto_efforts, auto_default
    chosen = default if default in cleaned else ("off" if "off" in cleaned else cleaned[0])
    return cleaned, chosen


def resolve_model_entry(provider: str, entry: ModelEntry) -> ModelEntry:
    """把一条模型记录解析成"确定的能力"（input + 推理档位）。"""
    input_source = entry.input_source
    if input_source == "auto" and entry.input is not None:
        # 显式给了 input 但忘了标来源：按手标处理（显式优先）
        input_source = "manual"
    input_list, normalized_source = _derive_input(provider, entry.id, input_source, entry.input)
    efforts, default = _derive_reasoning(provider, entry.id, entry.reasoning_efforts, entry.reasoning_default)
    return entry.model_copy(
        update={
            "input": input_list,
            "input_source": normalized_source,
            "reasoning_efforts": efforts,
            "reasoning_default": default,
            "checked": bool(entry.checked),
        }
    )


def model_vision(entry: ModelEntry) -> bool | None:
    """视觉能力（由 input 派生）：`unknown` → None（待检测）；否则 = 是否含 image。"""
    if entry.input_source == "unknown":
        return None
    return "image" in (entry.input or [])


def model_public(entry: ModelEntry) -> dict[str, Any]:
    """模型行的对外视图（API 用；`vision` 兼容旧字段，语义 = 看图可用）。"""
    return {
        "id": entry.id,
        "name": entry.name,
        "input": list(entry.input or ["text"]),
        "input_source": entry.input_source,
        "vision": model_vision(entry),
        "vision_source": entry.input_source,
        "reasoning_efforts": list(entry.reasoning_efforts or []),
        "reasoning_default": entry.reasoning_default,
        "context_window": entry.context_window,
        "max_tokens": entry.max_tokens,
        "checked": entry.checked,
    }


# ---------------------------------------------------------------------------
# 归一化 / 校验
# ---------------------------------------------------------------------------
def _strip_alias(raw: str | None, spec: ProviderSpec) -> str:
    text = (raw or "").strip()
    if not text:
        text = spec.display_name
    if len(text) > _MAX_ALIAS:
        raise ProfileValidationError(f"别名过长（>{_MAX_ALIAS} 字符）")
    if any(ch in text for ch in "\r\n\t"):
        raise ProfileValidationError("别名不能包含控制字符")
    return text


def _normalize_billing(
    spec: ProviderSpec, raw_billing: str | None, raw_region: str | None
) -> tuple[str | None, str | None]:
    """MiMo 计费/区域（其它厂商不接受 billing/region）。"""
    billing = (raw_billing or "").strip().lower() or None
    region = (raw_region or "").strip().lower() or None
    if not spec.billing_options:
        if billing or region:
            raise ProfileValidationError(f"{spec.short_name} 不支持计费/区域选择")
        return None, None
    if billing is None:
        if region is not None:
            raise ProfileValidationError("选择区域前请先选择计费方式（按量 API / Token Plan）")
        return None, None
    option = next((item for item in spec.billing_options if item.get("id") == billing), None)
    if option is None:
        raise ProfileValidationError(
            f"{spec.short_name} 的计费方式只支持 {[item['id'] for item in spec.billing_options]}，收到 {billing!r}"
        )
    regions = [item["id"] for item in option.get("regions", [])]
    if region is None:
        region = regions[0] if regions else None
    elif region not in regions:
        raise ProfileValidationError(f"计费方式 {billing} 的区域只支持 {regions}，收到 {region!r}")
    return billing, region


def _normalize_base_url(
    raw: str | None, spec: ProviderSpec, *, billing: str | None = None, region: str | None = None
) -> str:
    text = (raw or "").strip()
    if not text:
        text = default_base_url_for(spec.id, billing=billing, region=region)
    if not text:
        raise ProfileValidationError(f"{spec.display_name} 需要填写 base_url（例：`<你的网关>/v1`，如 http://主机:端口/v1）")
    try:
        return normalize_base_url(text)
    except LlmConfigError as exc:
        raise ProfileValidationError(str(exc)) from exc


def _normalize_models(raw: list[ModelEntry] | None, spec: ProviderSpec) -> list[ModelEntry]:
    """去重 + 模型级能力解析。**不自动勾选**：`checked` 完全按调用方传入。"""
    if raw is None:
        return []
    if len(raw) > _MAX_MODELS:
        raise ProfileValidationError(f"模型数量过多（>{_MAX_MODELS}）")
    seen: set[str] = set()
    out: list[ModelEntry] = []
    for item in raw:
        key = item.id.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(resolve_model_entry(spec.id, item))
    return out


def _normalize_params(raw: dict[str, Any] | None, spec: ProviderSpec) -> dict[str, Any]:
    """统一参数：以厂商模板为底，校验值域；未知键报错（逃生舱走 extra_body）。

    推理档位**不在 params 里**（模型级：`models[].reasoning_efforts`）。
    """
    merged: dict[str, Any] = dict(spec.param_template())
    if raw:
        unknown = sorted(set(raw) - set(PARAM_KEYS))
        if unknown:
            raise ProfileValidationError(
                f"未知参数: {unknown}；推理档位请配在模型行（models[].reasoning_efforts），"
                "厂商特有项请放 extra_body / extra_headers"
            )
        for key, value in raw.items():
            # 该厂商 2026 API 不支持 / 未确认的采样参数：静默丢弃（不报错，方便跨厂商切换时沿用旧 params）
            if key == "temperature" and not spec.temperature_supported:
                continue
            if key == "top_p" and not spec.top_p_supported:
                continue
            if key == "stream":
                if value is None:
                    continue
                if not isinstance(value, bool):
                    raise ProfileValidationError("stream 必须是布尔值")
                merged[key] = value
                continue
            if value is None:
                if key in _NULLABLE_PARAMS:
                    merged[key] = None
                    continue
                continue  # 非可空参数给 None → 用模板默认
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ProfileValidationError(f"参数 {key} 必须是数字，收到 {value!r}")
            low, high = PARAM_LIMITS.get(key, (float("-inf"), float("inf")))
            if not (low <= float(value) <= high):
                raise ProfileValidationError(f"参数 {key} 必须在 {low:g}~{high:g} 之间，收到 {value!r}")
            if key in {"concurrency", "timeout_s", "retries", "max_tokens", "context_window"}:
                merged[key] = int(value)
            else:
                merged[key] = float(value)
    return merged


def _normalize_extra_body(raw: dict[str, Any] | None, base: dict[str, Any] | None = None) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base or {})
    if raw is not None:
        if not isinstance(raw, dict):
            raise ProfileValidationError("extra_body 必须是 JSON 对象")
        merged = dict(raw)
    try:
        dumped = json.dumps(merged, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ProfileValidationError(f"extra_body 无法序列化: {exc}") from exc
    if len(dumped.encode("utf-8")) > _MAX_EXTRA_BODY_BYTES:
        raise ProfileValidationError(f"extra_body 过大（>{_MAX_EXTRA_BODY_BYTES} 字节）")
    return merged


def _normalize_extra_headers(raw: dict[str, str] | None, base: dict[str, str] | None = None) -> dict[str, str]:
    merged: dict[str, str] = dict(base or {})
    if raw is not None:
        merged = {}
        for key, value in raw.items():
            name = str(key).strip()
            if not name or not re.fullmatch(r"[A-Za-z0-9\-_]+", name):
                raise ProfileValidationError(f"extra_headers 键非法: {key!r}")
            if name.lower() in _RESERVED_HEADERS:
                raise ProfileValidationError(
                    f"extra_headers 不能覆盖 {name}（鉴权 / 版本 / 内容类型头由厂商模板管理；Key 请填 API Key 字段）"
                )
            text = str(value)
            if len(text) > 4096 or "\n" in text or "\r" in text:
                raise ProfileValidationError(f"extra_headers[{name}] 值非法")
            merged[name] = text
    return merged


# ---------------------------------------------------------------------------
# Profile 实体
# ---------------------------------------------------------------------------
class Profile(BaseModel):
    id: str
    alias: str
    provider: str
    base_url: str
    billing: str | None = None
    region: str | None = None
    models: list[ModelEntry] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)
    extra_body: dict[str, Any] = Field(default_factory=dict)
    extra_headers: dict[str, str] = Field(default_factory=dict)
    is_default: bool = False
    enabled: bool = True
    created_at: int
    updated_at: int

    def resolved_models(self) -> list[ModelEntry]:
        return [resolve_model_entry(self.provider, entry) for entry in self.models]

    def checked_models(self) -> list[ModelEntry]:
        return [entry for entry in self.resolved_models() if entry.checked]

    def spec(self) -> ProviderSpec:
        return get_provider(self.provider)

    def to_storage(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "alias": self.alias,
            "provider": self.provider,
            "base_url": self.base_url,
            "billing": self.billing,
            "region": self.region,
            "models": [entry.model_dump() for entry in self.models],
            "params": self.params,
            "extra_body": self.extra_body,
            "extra_headers": self.extra_headers,
            "is_default": self.is_default,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def find_model(self, model_id: str | None) -> ModelEntry | None:
        wanted = (model_id or "").strip().lower()
        if not wanted:
            return None
        for entry in self.resolved_models():
            if entry.id.lower() == wanted:
                return entry
        return None

    def api_key_info(self, secrets: SecretStore) -> dict[str, object]:
        """Key 的安全描述（不返回明文）：configured=能解密；last4 来自单独存的掩码。"""
        info = secrets.describe(profile_secret_ref(self.id))
        return {
            "has_api_key": bool(info.get("configured")),
            "api_key_stored": bool(info.get("stored")),
            "api_key_preview": mask_secret(None, info.get("last4") if isinstance(info.get("last4"), str) else None),
            "api_key_needs_reentry": bool(info.get("stored") and not info.get("configured")),
            "api_key_error": info.get("error"),
        }

    def safe_dict(self, secrets: SecretStore) -> dict[str, Any]:
        """给 API 的安全视图：**绝不包含明文 key**（只有 has_api_key/末 4 位/是否需重填）。"""
        spec = self.spec()
        resolved = self.resolved_models()
        models = [model_public(entry) for entry in resolved]
        checked = [model_public(entry) for entry in resolved if entry.checked]
        return {
            "id": self.id,
            "alias": self.alias,
            "provider": self.provider,
            "provider_name": spec.display_name,
            "short_name": spec.short_name,
            "base_url": self.base_url,
            "billing": self.billing,
            "region": self.region,
            "api": spec.api,
            "vision_policy": spec.vision_policy,
            "supports_model_fetch": spec.supports_model_fetch,
            "reasoning_options": list(spec.reasoning_options),
            "reasoning_default": spec.reasoning_default,
            "models": models,
            "checked_models": checked,
            "model_count": len(models),
            "checked_count": len(checked),
            "vision_checked_count": sum(1 for entry in resolved if entry.checked and model_vision(entry) is True),
            "params": dict(self.params),
            "extra_body": dict(self.extra_body),
            "extra_headers": dict(self.extra_headers),
            "is_default": self.is_default,
            "enabled": self.enabled,
            **self.api_key_info(secrets),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


# ---------------------------------------------------------------------------
# Store：加载 / 保存 / 迁移 / CRUD
# ---------------------------------------------------------------------------
class ProfileStore:
    """profile 的本地存储（`llm_profiles.json`）+ 迁移 + 校验。

    `secrets` 只用于 Key 的写入/读取（`profile:<id>` 条目，DPAPI 加密）；本文件不存 Key。
    """

    def __init__(
        self,
        data_dir: str | Path,
        secrets: SecretStore,
        *,
        filename: str = PROFILES_FILE_NAME,
    ):
        self.data_dir = Path(data_dir)
        self.secrets = secrets
        self.path = self.data_dir / filename
        self._lock = threading.RLock()
        self._loaded = False
        self._profiles: list[Profile] = []
        self._migrated_from: str | None = None
        self._migrated_at: int | None = None

    # -- 持久化 ------------------------------------------------------------
    def ensure_loaded(self) -> None:
        with self._lock:
            if self._loaded:
                return
            if self.path.is_file():
                self._load_file()
                if self._migrate_declared_vision():
                    self._save_file()
            else:
                self._migrate_initial()
                self._migrate_declared_vision()
                self._save_file()
            self._loaded = True

    def _load_file(self) -> None:
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ProfileValidationError(f"模型商配置文件无法读取/解析: {self.path.name}") from exc
        if not isinstance(document, dict) or not isinstance(document.get("profiles"), list):
            raise ProfileValidationError(f"模型商配置文件格式非法: {self.path.name}")
        profiles: list[Profile] = []
        for item in document["profiles"]:
            try:
                profiles.append(Profile.model_validate(item))
            except Exception as exc:  # noqa: BLE001 - 单条坏数据不能拖垮整个列表
                raise ProfileValidationError(f"模型商配置条目非法: {exc}") from exc
        self._profiles = profiles
        self._migrated_from = document.get("migrated_from")
        self._migrated_at = document.get("migrated_at")

    def _migrate_declared_vision(self) -> bool:
        """task-122：把「厂商已声明视觉规则、但本地仍标 unknown」的模型行补上 input / input_source。

        只改模型行的 `input` 与 `input_source`（不动 alias / base_url / 参数 / Key / updated_at）。
        典型：旧 MiMo 数据 `mimo-v2.6-flash` = input ['text'], input_source 'unknown'
        → ['text', 'image'], 'declared'（用户明确 MiMo v2.6 对话模型是多模态）。
        `manual` / `probed` / `declared` 的行一律不动（尊重手标）；规则仍 unknown 的也不动。
        返回是否有改动（有则落盘，避免每次加载重复迁移）。
        """
        changed = False
        for profile in self._profiles:
            for entry in profile.models:
                if entry.input_source != "unknown":
                    continue
                vision, source = resolve_vision(profile.provider, entry.id)
                if source == "declared" and vision is not None:
                    entry.input = ["text", "image"] if vision else ["text"]
                    entry.input_source = "declared"
                    changed = True
        return changed

    def _save_file(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 2,
            "migrated_from": self._migrated_from,
            "migrated_at": self._migrated_at,
            "profiles": [profile.to_storage() for profile in self._profiles],
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    # -- 迁移 --------------------------------------------------------------
    def _new_standard_profile(self, *, base_url: str, alias: str, provider: str = "ollama") -> Profile:
        spec = get_provider(provider)
        ts = now_ms()
        params = dict(spec.param_template())
        if provider == "ollama":
            params["concurrency"] = 1
        return Profile(
            id=_new_profile_id(),
            alias=alias,
            provider=provider,
            base_url=base_url,
            models=[],
            params=params,
            created_at=ts,
            updated_at=ts,
        )

    def _migrate_initial(self) -> None:
        """首次加载：`[llm]` → 第 1 个 profile；另加一条本机标准 Ollama。

        迁移规则（用户 2026-12-22 拍板 + 调研 §4.5 / 补充 §7）：
        * `config.toml` 有 `[llm]` 段 → 迁移为**第 1 个** profile（模型保留为已勾选——
          它本来就是用户配置的；`is_default` 不自动设）；
        * 无论是否有老配置，都补上「本机 Ollama (127.0.0.1)」（已存在同 base 的就不重复加），
          新加的**不勾选任何模型**（不自动设默认模型）；**不预置任何局域网 / 测试 IP**
          （Round17 用户要求：本机测试 IP 不得随默认配置打包）；
        * 老配置若把 key 内联在 `[llm]` 里 → 搬进 `secrets.json`（DPAPI 加密；
          `profile:<id>` + legacy），并从 `config.toml` 正文移除（Key 不进 config.toml）。
        """
        self._profiles = []
        self._migrated_from = None
        self._migrated_at = None
        has_legacy = llm_section_present(self.data_dir)
        legacy: LlmConfig | None = None
        if has_legacy:
            try:
                legacy = load_llm_config(self.data_dir, secrets=self.secrets)
            except LlmConfigError:
                legacy = None
            if legacy is not None:
                migrated = self._migrate_legacy_profile(legacy)
                self._profiles.append(migrated)
                self._migrated_from = "config.toml [llm]"
                self._migrated_at = now_ms()
        bases = {profile.base_url for profile in self._profiles}
        if _LOCAL_BASE not in bases:
            self._profiles.append(
                self._new_standard_profile(base_url=_LOCAL_BASE, alias=DEFAULT_LOCAL_ALIAS)
            )

    def _migrate_legacy_profile(self, legacy: LlmConfig) -> Profile:
        provider = "ollama" if legacy.provider == "ollama" else "openai-compatible"
        spec = get_provider(provider)
        if provider == "ollama" and legacy.base_url == _LOCAL_BASE:
            alias = DEFAULT_LOCAL_ALIAS
        elif provider == "ollama":
            alias = f"Ollama（{legacy.base_url}）"[:80]
        else:
            alias = "从 config.toml 迁移的配置"
        # 老配置里显式写过的模型：保留为已勾选（它本来就是用户配置的）；
        # 老 `think` 映射到该模型的默认推理档位（off/on，若模型支持）。
        efforts, default = reasoning_efforts_for_model(provider, legacy.model)
        if legacy.think and "on" in efforts:
            default = "on"
        models = _normalize_models(
            [
                ModelEntry(
                    id=legacy.model,
                    input_source="auto",
                    reasoning_efforts=efforts,
                    reasoning_default=default,
                    checked=True,
                )
            ],
            spec,
        )
        params = dict(spec.param_template())
        params.update({"temperature": legacy.temperature, "timeout_s": legacy.timeout_s})
        if provider == "ollama":
            params["concurrency"] = 1
        ts = now_ms()
        profile = Profile(
            id=_new_profile_id(),
            alias=alias,
            provider=provider,
            base_url=legacy.base_url,
            models=models,
            params=params,
            created_at=ts,
            updated_at=ts,
        )
        # Key 搬运：内联 / legacy secret → profile secret（DPAPI 加密）；并从 config.toml 正文移除
        section = read_llm_section(self.data_dir)
        inline_key = section.get("api_key")
        legacy_read = self.secrets.read(LEGACY_SECRET_REF)
        key = legacy_read.value or (str(inline_key) if inline_key else None)
        if key:
            try:
                self.secrets.set(profile_secret_ref(profile.id), key)
            except Exception:  # noqa: BLE001 - secrets 写失败不应拖垮迁移；旧路径仍可用
                pass
            if inline_key:
                # 保持老 `/llm/*` 兼容：legacy secret 也留一份，然后从 config.toml 正文删除
                try:
                    self.secrets.set(LEGACY_SECRET_REF, key)
                except Exception:  # noqa: BLE001
                    pass
        if inline_key:
            try:
                save_llm_config(self.data_dir, replace(legacy, api_key=None))
            except OSError:  # pragma: no cover - 磁盘异常
                pass
        return profile

    # -- 读取 --------------------------------------------------------------
    def list_profiles(self) -> list[Profile]:
        self.ensure_loaded()
        with self._lock:
            return [profile.model_copy(deep=True) for profile in self._profiles]

    def get(self, profile_id: str) -> Profile | None:
        self.ensure_loaded()
        with self._lock:
            for profile in self._profiles:
                if profile.id == profile_id:
                    return profile.model_copy(deep=True)
            return None

    def require(self, profile_id: str) -> Profile:
        pid = parse_profile_id(profile_id)
        profile = self.get(pid)
        if profile is None:
            raise ProfileNotFoundError(f"模型商配置不存在: {profile_id}")
        return profile

    def checked_models(self) -> list[dict[str, Any]]:
        """跨 profile 的已勾选模型（快捷切换用；按 profile 顺序 + 模型顺序）。"""
        self.ensure_loaded()
        items: list[dict[str, Any]] = []
        with self._lock:
            for profile in self._profiles:
                if not profile.enabled:
                    continue
                for entry in profile.resolved_models():
                    if not entry.checked:
                        continue
                    items.append(
                        {
                            "profile_id": profile.id,
                            "profile_alias": profile.alias,
                            "provider": profile.provider,
                            "provider_name": profile.spec().short_name,
                            "base_url": profile.base_url,
                            "model": entry.id,
                            "name": entry.name,
                            "input": list(entry.input or ["text"]),
                            "vision": model_vision(entry),
                            "vision_source": entry.input_source,
                            "reasoning_efforts": list(entry.reasoning_efforts or []),
                            "reasoning_default": entry.reasoning_default,
                            "context_window": entry.context_window,
                            "max_tokens": entry.max_tokens,
                        }
                    )
        return items

    def summary(self) -> dict[str, Any]:
        self.ensure_loaded()
        with self._lock:
            profiles = list(self._profiles)
            checked = sum(len(profile.checked_models()) for profile in profiles)
            vision = sum(
                1 for profile in profiles for entry in profile.checked_models() if model_vision(entry) is True
            )
        return {
            "total": len(profiles),
            "enabled": sum(1 for profile in profiles if profile.enabled),
            "checked_models": checked,
            "vision_models": vision,
            "store": "llm_profiles.json",
            "migrated_from": self._migrated_from,
            "key_store": getattr(self.secrets, "backend", "unknown"),
            "key_encrypted": bool(getattr(self.secrets, "encrypted", False)),
        }

    # -- 写入 --------------------------------------------------------------
    def _apply_key(self, profile_id: str, *, api_key: str | None, clear: bool) -> None:
        ref = profile_secret_ref(profile_id)
        if clear:
            self.secrets.delete(ref)
            return
        if api_key is None or not str(api_key).strip():
            return
        try:
            key = normalize_api_key(api_key)
        except LlmConfigError as exc:
            raise ProfileValidationError(str(exc)) from exc
        if key:
            self.secrets.set(ref, key)

    def _clear_default_flag(self, except_id: str | None) -> None:
        for index, profile in enumerate(self._profiles):
            if profile.is_default and profile.id != except_id:
                self._profiles[index] = profile.model_copy(update={"is_default": False})

    def create(self, payload: ProfileCreateRequest) -> Profile:
        self.ensure_loaded()
        try:
            spec = get_provider(payload.provider)
        except KeyError as exc:
            raise ProfileValidationError(str(exc)) from exc
        billing, region = _normalize_billing(spec, payload.billing, payload.region)
        ts = now_ms()
        profile = Profile(
            id=_new_profile_id(),
            alias=_strip_alias(payload.alias, spec),
            provider=spec.id,
            base_url=_normalize_base_url(payload.base_url, spec, billing=billing, region=region),
            billing=billing,
            region=region,
            models=_normalize_models(payload.models, spec),
            params=_normalize_params(payload.params, spec),
            extra_body=_normalize_extra_body(payload.extra_body),
            extra_headers=_normalize_extra_headers(payload.extra_headers),
            is_default=bool(payload.is_default),
            enabled=bool(payload.enabled),
            created_at=ts,
            updated_at=ts,
        )
        with self._lock:
            if profile.is_default:
                self._clear_default_flag(None)
            self._profiles.append(profile)
            self._apply_key(profile.id, api_key=payload.api_key, clear=False)
            self._save_file()
            return profile.model_copy(deep=True)

    def update(self, profile_id: str, payload: ProfileUpdateRequest) -> Profile:
        pid = parse_profile_id(profile_id)
        current = self.require(pid)
        old_spec = get_provider(current.provider)
        provider = payload.provider if payload.provider is not None else current.provider
        try:
            spec = get_provider(provider)
        except KeyError as exc:
            raise ProfileValidationError(str(exc)) from exc
        provider_changed = spec.id != current.provider

        # 计费/区域：显式传优先；换厂商时重置；Mimo 保留。base_url 视为"用户手改过"则不改写。
        raw_billing = payload.billing if payload.billing is not None else (current.billing if not provider_changed else None)
        raw_region = payload.region if payload.region is not None else (current.region if not provider_changed else None)
        billing, region = _normalize_billing(spec, raw_billing, raw_region)
        explicit_base = payload.base_url is not None and str(payload.base_url).strip() != ""
        if explicit_base:
            base_url = _normalize_base_url(payload.base_url, spec, billing=billing, region=region)
        elif provider_changed and current.base_url in {"", old_spec.default_base_url}:
            base_url = _normalize_base_url(None, spec, billing=billing, region=region)
        elif not provider_changed and (billing, region) != (current.billing, current.region):
            # MiMo 计费/区域变了且用户没手改 base → 跟着换默认端点
            if current.base_url == default_base_url_for(current.provider, billing=current.billing, region=current.region) or current.base_url in {old_spec.default_base_url, ""}:
                base_url = _normalize_base_url(None, spec, billing=billing, region=region)
            else:
                base_url = current.base_url
        else:
            base_url = current.base_url

        alias = _strip_alias(payload.alias, spec) if payload.alias is not None else current.alias
        models = (
            _normalize_models(payload.models, spec)
            if payload.models is not None
            else [resolve_model_entry(spec.id, entry) for entry in current.models]
        )
        if payload.params is not None:
            params = _normalize_params(payload.params, spec)
        elif provider_changed:
            params = _normalize_params(
                {key: value for key, value in current.params.items() if key in set(PARAM_KEYS)}, spec
            )
        else:
            params = dict(current.params)
        extra_body = (
            _normalize_extra_body(payload.extra_body)
            if payload.extra_body is not None
            else dict(current.extra_body)
        )
        extra_headers = (
            _normalize_extra_headers(payload.extra_headers)
            if payload.extra_headers is not None
            else dict(current.extra_headers)
        )
        is_default = current.is_default if payload.is_default is None else bool(payload.is_default)
        enabled = current.enabled if payload.enabled is None else bool(payload.enabled)
        updated = current.model_copy(
            update={
                "alias": alias,
                "provider": spec.id,
                "base_url": base_url,
                "billing": billing,
                "region": region,
                "models": models,
                "params": params,
                "extra_body": extra_body,
                "extra_headers": extra_headers,
                "is_default": is_default,
                "enabled": enabled,
                "updated_at": now_ms(),
            }
        )
        with self._lock:
            if is_default:
                self._clear_default_flag(pid)
            self._profiles = [updated if profile.id == pid else profile for profile in self._profiles]
            self._apply_key(pid, api_key=payload.api_key, clear=payload.clear_api_key)
            self._save_file()
        return updated.model_copy(deep=True)

    def delete(self, profile_id: str) -> Profile:
        pid = parse_profile_id(profile_id)
        with self._lock:
            target = self.get(pid)
            if target is None:
                raise ProfileNotFoundError(f"模型商配置不存在: {profile_id}")
            self._profiles = [profile for profile in self._profiles if profile.id != pid]
            self.secrets.delete(profile_secret_ref(pid))
            self._save_file()
            return target

    # -- 草稿解析（fetch-models / test 共用）-------------------------------
    def resolve_draft(self, draft: ProfileDraftRequest) -> dict[str, Any]:
        """把"编辑中的草稿"解析成可用连接：缺省字段回落到已保存 profile。"""
        profile: Profile | None = None
        if draft.profile_id:
            profile = self.require(draft.profile_id)
        provider_raw = draft.provider or (profile.provider if profile else DEFAULT_PROVIDER)
        try:
            spec = get_provider(provider_raw)
        except KeyError as exc:
            raise ProfileValidationError(str(exc)) from exc
        billing_raw = draft.billing if draft.billing is not None else (profile.billing if profile else None)
        region_raw = draft.region if draft.region is not None else (profile.region if profile else None)
        billing, region = _normalize_billing(spec, billing_raw, region_raw)
        explicit_base = draft.base_url if (draft.base_url is not None and str(draft.base_url).strip()) else None
        if explicit_base is None and profile is not None and provider_raw.strip().lower() == profile.provider:
            explicit_base = profile.base_url
        base_url = _normalize_base_url(explicit_base, spec, billing=billing, region=region)

        # Key：显式传入 > 已保存 profile 的（解密）→ 返回明文只给 service 本次请求用
        api_key: str | None = None
        api_key_error: str | None = None
        if draft.api_key is not None and str(draft.api_key).strip():
            api_key = normalize_api_key(draft.api_key)
        elif profile is not None:
            result = self.secrets.read(profile_secret_ref(profile.id))
            api_key = result.value
            api_key_error = result.error if result.present and result.value is None else None
        # 参数：模板 → profile 旧参数（同厂商时）→ 草稿覆盖；推理档位：草稿 > 模型行 > provider 默认
        params = dict(spec.param_template())
        if profile is not None and profile.provider == spec.id and profile.params:
            params.update({k: v for k, v in profile.params.items() if k in set(PARAM_KEYS)})
        if draft.params is not None:
            params = _normalize_params({**params, **draft.params}, spec)
        else:
            params = _normalize_params(params, spec)
        extra_body = _normalize_extra_body(
            draft.extra_body if draft.extra_body is not None else (profile.extra_body if profile else None)
        )
        extra_headers = _normalize_extra_headers(
            draft.extra_headers
            if draft.extra_headers is not None
            else (profile.extra_headers if profile else None)
        )
        model = (draft.model or "").strip() or None
        model_entry: ModelEntry | None = None
        if profile is not None:
            if model:
                model_entry = profile.find_model(model)
            if model is None:
                checked = profile.checked_models()
                if checked:
                    model_entry = checked[0]
                    model = checked[0].id
        reasoning = (draft.reasoning or "").strip() or None
        if reasoning is None:
            if model_entry is not None and model_entry.reasoning_default:
                reasoning = model_entry.reasoning_default
            else:
                auto_efforts, auto_default = reasoning_efforts_for_model(spec.id, model or "")
                reasoning = auto_default if auto_efforts else "off"
        if reasoning not in spec.reasoning_options:
            raise ProfileValidationError(
                f"{spec.short_name} 的推理档位只支持 {list(spec.reasoning_options)}，收到 {reasoning!r}"
            )
        return {
            "spec": spec,
            "provider": spec.id,
            "base_url": base_url,
            "billing": billing,
            "region": region,
            "api_key": api_key,
            "api_key_error": api_key_error,
            "model": model,
            "model_entry": model_entry,
            "reasoning": reasoning,
            "params": params,
            "extra_body": extra_body,
            "extra_headers": extra_headers,
            "profile": profile,
        }
