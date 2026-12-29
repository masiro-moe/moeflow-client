"""线上服务器配置：`config.toml` + 环境变量（P1 起启用）。

依据 `13-desktop/客户端技术路线.md` §2.2 / `13-desktop/离线工作区与上传同步.md` §7.1：

* `/api/*` 与 `/storage/*` 由**本地 FastAPI 反代**到线上服务器 —— WebView 只面对
  一个 origin（本地回环），因此零 CORS。
* 线上地址**可配**，且**默认为空**：没有配置 = P0 的纯离线行为（`/api` 501
  `PROXY_OFFLINE`），不会因为"忘了配"而偷偷连某个写死的域名。
* JWT **存在本地进程里**（`config.toml` / 环境变量），**不进 WebView**：
  反代与上传编排都由本地进程发请求；前端拿不到也不需要这个令牌。

配置优先级（高 → 低）：`create_app(...)` 显式参数 > 环境变量 > `config.toml` > 默认值。

`<data_dir>/config.toml` 示例（全部可选）：:

    [server]
    url = "http://127.0.0.1:5000"   # 线上服务器 origin；空/缺省 = 不启用反代
    token = "eyJ..."                # JWT（Bearer）；也可以只给环境变量
    api_prefix = ""                 # /api/<rest> → {url}{api_prefix}/<rest>
    timeout_s = 60                  # 单次请求超时（秒）

`api_prefix` 说明：本仓库自带的 Flask 直接暴露 `/v1/...`（无 nginx），所以默认
`""`（去掉 `/api` 前缀）；若前方是 nginx（对外暴露 `/api/v1/...`），设为 `"/api"`。
`/storage/*` 始终原样转发到 `{url}/storage/*`（Flask `static_url_path` / nginx 都是这个）。
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

__all__ = [
    "CONFIG_FILE_NAME",
    "ENV_API_PREFIX",
    "ENV_SERVER_TIMEOUT",
    "ENV_SERVER_TOKEN",
    "ENV_SERVER_URL",
    "ServerConfig",
    "load_config_file",
    "resolve_server_config",
]

CONFIG_FILE_NAME = "config.toml"

ENV_SERVER_URL = "MOEFLOW_SERVER_URL"
ENV_SERVER_TOKEN = "MOEFLOW_SERVER_TOKEN"
ENV_API_PREFIX = "MOEFLOW_SERVER_API_PREFIX"
ENV_SERVER_TIMEOUT = "MOEFLOW_SERVER_TIMEOUT_S"

DEFAULT_TIMEOUT_S = 60.0
MAX_TIMEOUT_S = 600.0


class ConfigError(ValueError):
    """配置非法（启动时立刻报错，而不是第一次反代才 500）。"""


@dataclass(frozen=True)
class ServerConfig:
    """线上服务器（`/api`、`/storage` 的上游）。`url` 为空 = 不启用反代。"""

    url: str | None = None
    token: str | None = None
    api_prefix: str = ""
    timeout_s: float = DEFAULT_TIMEOUT_S

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def with_overrides(self, **kwargs: object) -> "ServerConfig":
        changes = {k: v for k, v in kwargs.items() if v is not None}
        return replace(self, **changes) if changes else self

    def safe_summary(self) -> dict[str, object]:
        """可安全暴露给前端/健康检查的摘要（**绝不包含 token**）。"""
        return {
            "configured": self.configured,
            "url": self.url,
            "api_prefix": self.api_prefix,
            "timeout_s": self.timeout_s,
            "token_configured": bool(self.token),
        }


_URL_RE = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*)://(?P<authority>[^/?#]+)(?P<path>/[^?#]*)?$")


def _normalize_url(raw: str | None) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    match = _URL_RE.match(text)
    if not match:
        raise ConfigError(f"server.url 必须是 http(s) 绝对地址（不能带查询串/片段），收到 {raw!r}")
    if match.group("scheme").lower() not in {"http", "https"}:
        raise ConfigError(f"server.url 只支持 http/https，收到 {raw!r}")
    if not match.group("authority").strip():
        raise ConfigError(f"server.url 缺少主机名: {raw!r}")
    # 路径只允许"纯前缀"：允许 http://127.0.0.1:8765（无路径）或 http://127.0.0.1:8765/base
    return text.rstrip("/")


def _normalize_prefix(raw: str | None) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    if not text.startswith("/"):
        text = "/" + text
    if text.endswith("/"):
        text = text[:-1]
    if "//" in text:
        raise ConfigError(f"server.api_prefix 非法: {raw!r}")
    return text


def _normalize_timeout(raw: object) -> float:
    if raw is None or raw == "":
        return DEFAULT_TIMEOUT_S
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"server.timeout_s 必须是数字，收到 {raw!r}") from exc
    if value <= 0 or value > MAX_TIMEOUT_S:
        raise ConfigError(f"server.timeout_s 必须在 (0, {MAX_TIMEOUT_S}] 秒内，收到 {raw!r}")
    return value


def load_config_file(data_dir: str | Path) -> dict[str, object]:
    """读 `<data_dir>/config.toml` 的 `[server]` 段；文件不存在返回空 dict。

    只读这一小段：配置文件不是"第二个数据库"，未知键直接忽略（向前兼容）。
    """
    path = Path(data_dir) / CONFIG_FILE_NAME
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as fh:
            document = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"配置文件无法读取/解析: {path} ({exc})") from exc
    section = document.get("server") or {}
    if not isinstance(section, dict):
        raise ConfigError(f"{path} 的 [server] 必须是表（table）")
    return dict(section)


def resolve_server_config(
    data_dir: str | Path,
    *,
    url: str | None = None,
    token: str | None = None,
    api_prefix: str | None = None,
    timeout_s: float | str | None = None,
) -> ServerConfig:
    """合并 显式参数 > 环境变量 > config.toml（空字符串视为"未设置"）。"""
    section = load_config_file(data_dir)

    def pick(explicit: object, env_name: str, file_key: str) -> object:
        if explicit is not None and str(explicit).strip() != "":
            return explicit
        env_value = os.environ.get(env_name)
        if env_value is not None and env_value.strip() != "":
            return env_value
        return section.get(file_key)

    resolved = ServerConfig(
        url=_normalize_url(pick(url, ENV_SERVER_URL, "url")),  # type: ignore[arg-type]
        token=str(pick(token, ENV_SERVER_TOKEN, "token") or "").strip() or None,
        api_prefix=_normalize_prefix(pick(api_prefix, ENV_API_PREFIX, "api_prefix")),  # type: ignore[arg-type]
        timeout_s=_normalize_timeout(pick(timeout_s, ENV_SERVER_TIMEOUT, "timeout_s")),
    )
    if resolved.token and not resolved.configured:
        raise ConfigError("配置了 server.token 但没有 server.url —— 令牌不会发往任何地方，请补上地址")
    return resolved