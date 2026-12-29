"""本地 LLM 兼容配置：`<data_dir>/config.toml` 的 `[llm]` 段（老单配置）。

⚠️ **LLM 配置只存在客户端本地，绝不上传服务器**（用户明确要求）：

* 地址 / 模型 / 温度 / `think` / 超时 全部落在本地 `config.toml`；
* **API Key 不写进 `config.toml` 正文**：存独立 `secrets.json`（`llm/secrets.py`，
  只写不读、可替换 DPAPI 后端）；`save_llm_config` 永远不往 TOML 里写 `api_key`，
  `load_llm_config` 在 `[llm]` 没有 `api_key` 时回落到 secrets 的 `legacy` 条目；
* 本地进程**直接**连 LLM 服务（局域网 ollama 或 OpenAI 兼容端点），
  **不经过 `/api` 反代**，也就不会出现在任何发往服务器的请求里；
* `GET /local/v1/llm/config` 只返回**脱敏**结果：key 只给"是否配置 + 末 4 位"。

P0（模型商管理）起，权威配置迁到 `llm_profiles.json`（多配置 / 别名 / 勾选模型 /
视觉标记）；本模块的 `[llm]` 段**原样保留做兼容**（老 `/llm/health|chat|test|config`
与老测试继续可用），并在首次访问 profiles 时被**迁移为第 1 个 profile**
（见 `llm/profiles.py` 的 `ProfileStore._migrate_from_legacy`）。

`[llm]` 段示例：:

    [llm]
    provider = "ollama"                    # ollama | openai（OpenAI 兼容）
base_url = "http://127.0.0.1:11434"    # 默认本机；局域网 / 其它地址由用户在 profiles 中自行添加
    model = "Gemma4:E2B-Q6"
    temperature = 0.2
    think = false                          # 默认 false：思考模型否则只吐 thinking
    timeout_s = 120                        # 冷加载可能要 30s，别设太短
    # api_key 不写在这里：存 secrets.json（只写不读）

配置优先级（高 → 低）：环境变量 > `config.toml` > 默认值（> secrets 的 legacy key）。
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

from .secrets import LEGACY_SECRET_REF, SecretStore, create_secret_store

__all__ = [
    "CONFIG_FILE_NAME",
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "DEFAULT_PROVIDER",
    "DEFAULT_TEMPERATURE",
    "DEFAULT_THINK",
    "DEFAULT_TIMEOUT_S",
    "ENV_LLM_API_KEY",
    "ENV_LLM_BASE_URL",
    "ENV_LLM_MODEL",
    "ENV_LLM_PROVIDER",
    "ENV_LLM_TEMPERATURE",
    "ENV_LLM_THINK",
    "ENV_LLM_TIMEOUT_S",
    "LLM_PROVIDERS",
    "LlmConfig",
    "LlmConfigError",
    "load_llm_config",
    "normalize_base_url",
    "normalize_model",
    "normalize_provider",
    "normalize_temperature",
    "normalize_think",
    "normalize_timeout",
    "read_llm_section",
    "replace_toml_section",
    "save_llm_config",
]

CONFIG_FILE_NAME = "config.toml"
LLM_SECTION = "llm"

#: 默认本机 Ollama（Round17：默认配置只保留本机，不再预置测试机 IP）
DEFAULT_BASE_URL = "http://127.0.0.1:11434"
#: 本机实测存在的模型（调研 §1.4：本机只有 Gemma4:E2B-Q6 / QW38A3B:latest）
#: ⚠️ 这只是**兼容老单配置 `/llm/config`** 的缺省值；P0 模型商管理的 profile 默认
#: **不自动勾选任何模型**（用户拍板：模型 = 获取模型并勾选，不自动设默认）。
DEFAULT_MODEL = "Gemma4:E2B-Q6"
DEFAULT_PROVIDER = "ollama"
DEFAULT_TEMPERATURE = 0.2
DEFAULT_THINK = False
#: 模型冷加载实测可能 30s 级；超时给足，宁可慢也不要"看起来连上了却超时失败"
DEFAULT_TIMEOUT_S = 120.0
MAX_TIMEOUT_S = 600.0
PROBE_TIMEOUT_S = 10.0
MAX_TEMPERATURE = 2.0
MAX_MODEL_LEN = 200

LLM_PROVIDERS = ("ollama", "openai")

ENV_LLM_PROVIDER = "MOEFLOW_LLM_PROVIDER"
ENV_LLM_BASE_URL = "MOEFLOW_LLM_BASE_URL"
ENV_LLM_MODEL = "MOEFLOW_LLM_MODEL"
ENV_LLM_TEMPERATURE = "MOEFLOW_LLM_TEMPERATURE"
ENV_LLM_THINK = "MOEFLOW_LLM_THINK"
ENV_LLM_TIMEOUT_S = "MOEFLOW_LLM_TIMEOUT_S"
ENV_LLM_API_KEY = "MOEFLOW_LLM_API_KEY"

_URL_RE = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*)://(?P<authority>[^/?#]+)(?P<path>/[^?#]*)?$")


class LlmConfigError(ValueError):
    """LLM 配置非法（PUT 时 422，不落盘）。"""


def normalize_provider(raw: object) -> str:
    text = str(raw or "").strip().lower()
    if text not in LLM_PROVIDERS:
        raise LlmConfigError(f"llm.provider 只支持 {list(LLM_PROVIDERS)}，收到 {raw!r}")
    return text


def normalize_base_url(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        raise LlmConfigError("llm.base_url 不能为空（例：http://127.0.0.1:11434）")
    match = _URL_RE.match(text)
    if not match:
        raise LlmConfigError(f"llm.base_url 必须是 http(s) 绝对地址（不能带查询串/片段），收到 {raw!r}")
    if match.group("scheme").lower() not in {"http", "https"}:
        raise LlmConfigError(f"llm.base_url 只支持 http/https，收到 {raw!r}")
    if not match.group("authority").strip():
        raise LlmConfigError(f"llm.base_url 缺少主机名: {raw!r}")
    return text.rstrip("/")


def normalize_model(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        raise LlmConfigError("llm.model 不能为空")
    if len(text) > MAX_MODEL_LEN:
        raise LlmConfigError(f"llm.model 过长（>{MAX_MODEL_LEN} 字符）")
    if any(ch in text for ch in "\r\n\t"):
        raise LlmConfigError("llm.model 不能包含控制字符")
    return text


def normalize_temperature(raw: object) -> float:
    if raw is None or raw == "":
        return DEFAULT_TEMPERATURE
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise LlmConfigError(f"llm.temperature 必须是数字，收到 {raw!r}") from exc
    if not 0.0 <= value <= MAX_TEMPERATURE:
        raise LlmConfigError(f"llm.temperature 必须在 0~{MAX_TEMPERATURE} 之间，收到 {raw!r}")
    return value


def normalize_think(raw: object) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None or raw == "":
        return DEFAULT_THINK
    text = str(raw).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise LlmConfigError(f"llm.think 必须是布尔值，收到 {raw!r}")


def normalize_timeout(raw: object) -> float:
    if raw is None or raw == "":
        return DEFAULT_TIMEOUT_S
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise LlmConfigError(f"llm.timeout_s 必须是数字，收到 {raw!r}") from exc
    if not 1.0 <= value <= MAX_TIMEOUT_S:
        raise LlmConfigError(f"llm.timeout_s 必须在 (1, {MAX_TIMEOUT_S}] 秒内，收到 {raw!r}")
    return value


def normalize_api_key(raw: object) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if len(text) > 4096 or "\n" in text or "\r" in text:
        raise LlmConfigError("llm.api_key 非法（过长或含换行）")
    return text


@dataclass(frozen=True)
class LlmConfig:
    """一份 LLM 配置（不可变；PUT 时整体替换）。"""

    provider: str = DEFAULT_PROVIDER
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    temperature: float = DEFAULT_TEMPERATURE
    think: bool = DEFAULT_THINK
    timeout_s: float = DEFAULT_TIMEOUT_S
    api_key: str | None = None

    def with_overrides(self, **kwargs: object) -> "LlmConfig":
        changes = {k: v for k, v in kwargs.items() if v is not None}
        return replace(self, **changes) if changes else self

    def safe_dict(self) -> dict[str, object]:
        """可安全暴露给前端的摘要：**绝不包含明文 api_key**。"""
        key = self.api_key or ""
        return {
            "provider": self.provider,
            "base_url": self.base_url,
            "model": self.model,
            "temperature": self.temperature,
            "think": self.think,
            "timeout_s": self.timeout_s,
            "api_key_configured": bool(key),
            "api_key_preview": ("…" + key[-4:]) if len(key) >= 4 else ("…" if key else None),
        }


def _read_section(data_dir: str | Path) -> dict[str, object]:
    path = Path(data_dir) / CONFIG_FILE_NAME
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as fh:
            document = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise LlmConfigError(f"配置文件无法读取/解析: {path} ({exc})") from exc
    section = document.get(LLM_SECTION) or {}
    if not isinstance(section, dict):
        raise LlmConfigError(f"{path} 的 [{LLM_SECTION}] 必须是表（table）")
    return dict(section)


def read_llm_section(data_dir: str | Path) -> dict[str, object]:
    """读 `[llm]` 段原始内容（空 dict = 文件里没有或为空）。"""
    return _read_section(data_dir)


def llm_section_present(data_dir: str | Path) -> bool:
    """`config.toml` 里是否**显式写着** `[llm]` 段（迁移判定用）。"""
    path = Path(data_dir) / CONFIG_FILE_NAME
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:  # pragma: no cover - 读不到就当没有
        return False
    return re.search(rf"(?m)^\[{re.escape(LLM_SECTION)}\]\s*$", text) is not None


def _pick(explicit: object, env_name: str, section: dict[str, object], key: str) -> object:
    """配置取值：显式参数 > 环境变量 > config.toml > 默认值（空串视为未设置）。"""
    if explicit is not None and str(explicit).strip() != "":
        return explicit
    env_value = os.environ.get(env_name)
    if env_value is not None and env_value.strip() != "":
        return env_value
    return section.get(key)


def load_llm_config(data_dir: str | Path, *, secrets: SecretStore | None = None) -> LlmConfig:
    """读兼容单配置（不存在就返回默认值；不创建文件）。

    `api_key` 按 **环境变量 > `[llm]` 内联（旧格式）> `secrets.json` 的 legacy 条目**
    取；老文件里的内联 key 仍可读（迁移时会被搬进 secrets 并从 config.toml 移除）。
    """
    section = _read_section(data_dir)
    api_key_raw: object = _pick(None, ENV_LLM_API_KEY, section, "api_key")
    if (api_key_raw is None or str(api_key_raw).strip() == "") and secrets is not None:
        api_key_raw = secrets.get(LEGACY_SECRET_REF)
    return LlmConfig(
        provider=normalize_provider(_pick(None, ENV_LLM_PROVIDER, section, "provider") or DEFAULT_PROVIDER),
        base_url=normalize_base_url(_pick(None, ENV_LLM_BASE_URL, section, "base_url") or DEFAULT_BASE_URL),
        model=normalize_model(_pick(None, ENV_LLM_MODEL, section, "model") or DEFAULT_MODEL),
        temperature=normalize_temperature(_pick(None, ENV_LLM_TEMPERATURE, section, "temperature")),
        think=normalize_think(_pick(None, ENV_LLM_THINK, section, "think")),
        timeout_s=normalize_timeout(_pick(None, ENV_LLM_TIMEOUT_S, section, "timeout_s")),
        api_key=normalize_api_key(api_key_raw),
    )


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(float(value)) if isinstance(value, float) else str(value)
    # TOML basic string 与 JSON string 的转义规则在这里够用（都有 \" \\ \n \t \uXXXX）
    return json.dumps(str(value), ensure_ascii=False)


def render_llm_section(config: LlmConfig) -> str:
    """把配置渲染成 `[llm]` 段文本（含表头）。

    ⚠️ **不写 `api_key`**：Key 只进 `secrets.json`（用户要求：不要写进 config.toml 正文）。
    旧文件里已有的内联 `api_key` 会在首次读取/迁移时被搬进 secrets 并从本段移除。
    """
    lines = [
        f"[{LLM_SECTION}]",
        f"provider = {_toml_value(config.provider)}",
        f"base_url = {_toml_value(config.base_url)}",
        f"model = {_toml_value(config.model)}",
        f"temperature = {_toml_value(config.temperature)}",
        f"think = {_toml_value(config.think)}",
        f"timeout_s = {_toml_value(config.timeout_s)}",
    ]
    return "\n".join(lines) + "\n"


def _section_bounds(text: str, section: str) -> tuple[int, int] | None:
    """定位 `[section]` 段的字符区间 [start, end)（含表头行，不含下一节表头）。"""
    header = re.compile(rf"(?m)^\[{re.escape(section)}\]\s*$")
    match = header.search(text)
    if not match:
        return None
    start = match.start()
    next_header = re.compile(r"(?m)^\[").search(text, match.end())
    end = next_header.start() if next_header else len(text)
    return start, end


def replace_toml_section(text: str, section: str, rendered: str) -> str:
    """替换/追加 `[section]` 段，**其它段与注释原样保留**（只做这一段的文本替换）。"""
    bounds = _section_bounds(text, section)
    if bounds is None:
        if text and not text.endswith("\n"):
            text += "\n"
        sep = "\n" if text.strip() else ""
        return text + sep + rendered
    start, end = bounds
    trailing = text[end:]
    if trailing and not trailing.startswith("\n"):
        trailing = "\n" + trailing
    return text[:start] + rendered + trailing


def save_llm_config(data_dir: str | Path, config: LlmConfig) -> Path:
    """把 `[llm]` 段写进 `<data_dir>/config.toml`（原子写，保留 `[server]` 段与注释）。

    **不写 `api_key`**（Key 由 `LlmService` 写入 `secrets.json`）；也不会删除 secrets。
    """
    path = Path(data_dir) / CONFIG_FILE_NAME
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    new_text = replace_toml_section(old, LLM_SECTION, render_llm_section(config))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(new_text, encoding="utf-8")
    os.replace(tmp, path)
    return path
