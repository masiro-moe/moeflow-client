"""客户端「服务器账号会话」：登录 / 校验 / 退出（task-188）。

用户原话：「评估客户端 登录、上传及同步项目的方案。并制作初版。」

设计要点（详见 `moeflow-refactor/15-client/客户端登录上传同步-方案.md`）：

* **登录复用网页同一套认证**：`POST /v1/captchas` → `POST /v1/user/token`
  （email + password + captcha_info + captcha）→ `GET /v1/user/info`。
  客户端不另设账号体系、不自己校验密码。
* **令牌不进 WebView / 不进日志**：token 只存在本地进程 + 本机加密存储
  （复用 `llm/secrets.py` 的 `SecretStore`：Windows = DPAPI 密文，存
  `secrets.json` 的 `server.token` 条目；非 Windows 显式 file 后端 + 0600）。
  前端拿到的永远只有 `token_masked`（末 4 位）。
* **服务器地址**：用户可在登录表单填写，成功后写入 `<data_dir>/config.toml`
  的 `[server].url`（保留其它段落）；由启动参数 / 环境变量指定的地址**锁定**
  不可在 UI 改（`url_locked=true`），避免"改了却不生效"。
* **离线仍可用**：所有函数都不依赖网络来回答 `session()`（只读本地状态）；
  只有 `login / refresh / captcha / destinations` 才打上游。没登录时本地
  工作区、框选、翻译、导出照常。
* **过期 / 失效**：`refresh()` 遇上游 401/403 → 清掉令牌、`expired=true`、
  `last_error=SESSION_EXPIRED`；网络不可达**不**清令牌（离线不误杀），只记
  `last_error=SERVER_UNREACHABLE`。
* **兼容旧配置**：`config.toml` / `MOEFLOW_SERVER_TOKEN` 里的 `[server].token`
  仍可作为「legacy 令牌」使用；`logout` 后写 `logged_out=true`，不再回退到它。
  新登录一律写加密存储（`token_source="session"`）。

本模块不碰上游 HTTP 细节（由 `upload.server.ServerClient` 负责），也不改
`config.py` 的解析优先级。
"""

from __future__ import annotations

import json
import os
import re
import threading
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import httpx

from .config import (
    ENV_SERVER_URL,
    ConfigError,
    ServerConfig,
    _normalize_url,
    load_config_file,
)
from .db import now_ms
from .errors import ApiError
from .upload.server import ServerClient, ServerError

__all__ = [
    "SECRET_REF",
    "SESSION_FILE_NAME",
    "ServerSessionManager",
    "write_server_url",
]

#: `secrets.json` 里令牌条目的 ref（与 LLM 的 `profile:*` / `legacy` 不冲突）
SECRET_REF = "server.token"
SESSION_FILE_NAME = "server_session.json"
SESSION_VERSION = 1

_URL_LINE_RE = re.compile(r"(?m)^[ \t]*url[ \t]*=.*$")
_SERVER_TABLE_RE = re.compile(r"(?m)^[ \t]*\[server\][ \t]*(?:#.*)?$")
_ANY_TABLE_RE = re.compile(r"(?m)^[ \t]*\[[^\]]+\][ \t]*(?:#.*)?$")

_SOURCE_LABEL = ""


def _mask_token(token: str | None) -> str | None:
    """只给末 4 位（与 `llm/secrets.py::mask_secret` 同口径）。"""
    if not token:
        return None
    return "…" + token[-4:]


def _human_error(body: Any, fallback: str) -> str:
    """把上游错误信封归一化成一句可显示的中文。

    服务端 `ValidateError` 的 `message` 是字段 → 文案列表的 dict
    （实测：`{"password": ["密码错误"]}`），不是字符串；这里拼接出来。
    """
    if isinstance(body, dict):
        message = body.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        if isinstance(message, dict):
            parts: list[str] = []
            for value in message.values():
                if isinstance(value, list):
                    parts.extend(str(item) for item in value if str(item).strip())
                elif value is not None:
                    parts.append(str(value))
            if parts:
                return "；".join(parts)
        if isinstance(message, list):
            parts = [str(item) for item in message if str(item).strip()]
            if parts:
                return "；".join(parts)
        error = body.get("error")
        if isinstance(error, str) and error.strip():
            return error.strip()
    if isinstance(body, str) and body.strip():
        return body.strip()[:300]
    return fallback


def write_server_url(data_dir: str | Path, url: str) -> Path:
    """把 `url` 写进 `<data_dir>/config.toml` 的 `[server]` 段（保留其它段落）。

    只做**最小文本编辑**（定位 `[server]` 表 → 改/插 `url = "..."`），不整文件
    重排，避免把用户手写的 `[llm]` / `[limits]` / 注释弄丢。写完先用
    `tomllib` 校验，再原子替换。
    """
    path = Path(data_dir) / "config.toml"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError as exc:  # pragma: no cover - 磁盘异常
        raise ConfigError(f"无法读取配置文件 {path.name}: {exc}") from exc

    line = "url = " + json.dumps(url, ensure_ascii=False)
    table = _SERVER_TABLE_RE.search(text)
    if table is not None:
        start = table.end()
        following = _ANY_TABLE_RE.search(text, start)
        end = following.start() if following is not None else len(text)
        body = text[start:end]
        existing = _URL_LINE_RE.search(body)
        if existing is not None:
            body = body[: existing.start()] + line + body[existing.end() :]
        else:
            body = "\n" + line + body
        text = text[:start] + body + text[end:]
    else:
        if text and not text.endswith("\n"):
            text += "\n"
        text += ("\n" if text else "") + "[server]\n" + line + "\n"

    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:  # pragma: no cover - 正常不会发生
        raise ConfigError(f"写入 server.url 后配置无法解析: {exc}") from exc

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        raise ConfigError(f"无法写入配置文件 {path.name}: {exc}") from exc
    return path


def _user_view(info: dict[str, Any]) -> dict[str, Any]:
    """只留可安全缓存的非敏感字段（不存密码/令牌）。"""
    view: dict[str, Any] = {}
    for key in ("id", "name", "email", "signature", "locale"):
        value = info.get(key)
        if value is not None:
            view[key] = value
    avatar = info.get("avatar")
    if isinstance(avatar, (str, dict)) or avatar is None:
        view["avatar"] = avatar
    if not view.get("id") and not view.get("name"):  # pragma: no cover - 上游异常形状
        raise ApiError(502, "UPSTREAM_SHAPE", "服务器 /v1/user/info 返回缺少用户 id/name")
    view.setdefault("id", view.get("name"))
    view.setdefault("name", view.get("id"))
    return view


class ServerSessionManager:
    """本地服务器会话：URL + 加密令牌 + 用户缓存 + 登录/校验/退出。"""

    def __init__(
        self,
        *,
        data_dir: str | Path,
        server: ServerConfig,
        secrets: Any,
        transport: httpx.BaseTransport | None = None,
        now_fn: Callable[[], int] = now_ms,
    ):
        self.data_dir = Path(data_dir)
        self._base = server
        self._secrets = secrets
        self._transport = transport
        self._now = now_fn
        self._lock = threading.RLock()
        self._file = self.data_dir / SESSION_FILE_NAME
        self._state = self._load_state()
        self._url: str | None = server.url
        self._source = self._detect_url_source()
        #: 由启动参数 / 环境变量指定的地址：用户不能在登录表单改（见 §方案 2.2）
        self._locked = bool(server.url) and self._source in {"env", "explicit"}
        #: app.py 用它把最新 ServerConfig 同步给反代 / 上传管理器
        self.on_change: Callable[[ServerConfig], None] | None = None

    # ------------------------------------------------------------------
    # 本地状态
    # ------------------------------------------------------------------
    def _load_state(self) -> dict[str, Any]:
        default: dict[str, Any] = {
            "version": SESSION_VERSION,
            "user": None,
            "checked_at": None,
            "expired": False,
            "logged_out": False,
            "last_error": None,
            "updated_at": None,
        }
        try:
            raw = self._file.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (FileNotFoundError, PermissionError, ValueError):
            return default
        if not isinstance(data, dict) or data.get("version") != SESSION_VERSION:
            return default
        user = data.get("user")
        default.update(
            {
                "user": user if isinstance(user, dict) else None,
                "checked_at": data.get("checked_at") if isinstance(data.get("checked_at"), int) else None,
                "expired": bool(data.get("expired")),
                "logged_out": bool(data.get("logged_out")),
                "last_error": data.get("last_error") if isinstance(data.get("last_error"), dict) else None,
                "updated_at": data.get("updated_at"),
            }
        )
        return default

    def _save_state(self) -> None:
        self._state["version"] = SESSION_VERSION
        self._state["updated_at"] = self._now()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_name(self._file.name + ".tmp")
        tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._file)

    def _detect_url_source(self) -> str:
        if not self._base.url:
            return "none"
        env_raw = (os.environ.get(ENV_SERVER_URL) or "").strip()
        if env_raw:
            try:
                if _normalize_url(env_raw) == self._base.url:
                    return "env"
            except ConfigError:  # pragma: no cover - 解析阶段已校验
                pass
        try:
            file_url = _normalize_url(load_config_file(self.data_dir).get("url"))  # type: ignore[arg-type]
        except ConfigError:  # pragma: no cover
            file_url = None
        if file_url and file_url == self._base.url:
            return "config"
        return "explicit"

    def _url_source(self) -> str:
        if not self._url:
            return "none"
        if self._locked:
            return self._source
        return "config"

    def _secret_token(self) -> tuple[str | None, str | None]:
        """返回 `(token, error)`；任何异常都不外泄内容。"""
        try:
            result = self._secrets.read(SECRET_REF)
        except Exception:  # noqa: BLE001 - 密钥存储异常按"不可用"处理
            return None, "unavailable"
        if result.value:
            return str(result.value), None
        if result.present and result.error:
            return None, str(result.error)
        return None, None

    def _effective_token(self) -> tuple[str | None, str, str | None]:
        """`(token, source, error)`；优先级：加密会话令牌 > legacy 配置令牌。"""
        token, error = self._secret_token()
        if token:
            return token, "session", None
        if self._state.get("logged_out"):
            return None, "none", error
        legacy = self._base.token
        if legacy:
            return str(legacy), "legacy", error
        return None, "none", error

    def config(self) -> ServerConfig:
        """当前生效的 ServerConfig（给反代 / 上传管理器 / ServerClient 用）。"""
        token, _, _ = self._effective_token()
        return replace(self._base, url=self._url, token=token)

    def _notify(self) -> None:
        callback = self.on_change
        if callback is not None:
            try:
                callback(self.config())
            except Exception:  # pragma: no cover - 回调失败不能影响登录结果
                pass

    # ------------------------------------------------------------------
    # 对外状态
    # ------------------------------------------------------------------
    def session(self) -> dict[str, Any]:
        """登录态摘要（**绝不包含 token 明文**）。只读本地，不打网络。"""
        token, source, secret_error = self._effective_token()
        authenticated = bool(self._url and token)
        user = self._state.get("user") if token else None
        expired = bool(self._state.get("expired"))
        return {
            "configured": bool(self._url),
            "url": self._url,
            "url_locked": self._locked,
            "url_source": self._url_source(),
            "api_prefix": self._base.api_prefix,
            "authenticated": authenticated,
            "upload_ready": authenticated and not expired,
            "token_source": source if token else "none",
            "token_masked": _mask_token(token),
            "user": user if isinstance(user, dict) else None,
            "user_loaded": bool(user) if token else False,
            "expired": expired,
            "checked_at": self._state.get("checked_at"),
            "last_error": self._state.get("last_error"),
            "secret_store": {
                "backend": getattr(self._secrets, "backend", "unknown"),
                "encrypted": bool(getattr(self._secrets, "encrypted", False)),
            },
            "token_store_error": secret_error,
            "server_timeout_s": self._base.timeout_s,
        }

    # ------------------------------------------------------------------
    # 上游调用
    # ------------------------------------------------------------------
    def _client(self, cfg: ServerConfig) -> ServerClient:
        return ServerClient(cfg, transport=self._transport)

    def _upstream_error(self, exc: ServerError, *, action: str) -> ApiError:
        message = _human_error(exc.body, str(exc))
        if exc.status_code == 0:
            # 验证码是登录页第一个网络请求：给用户明确、可操作的提示，不把
            # httpx 的超时/连接异常和上游路径原样抛到界面（用户截图里的
            # “HTTP 0 POST /v1/captchas: 上游超时: timed out”看不出该做什么）。
            if action == "captcha":
                if exc.code == "TIMEOUT":
                    return ApiError(
                        504,
                        "CAPTCHA_TIMEOUT",
                        "验证码超时，请检查服务器地址与网络后重试。",
                        online=False,
                        upstream_status=0,
                    )
                return ApiError(
                    502,
                    "CAPTCHA_UNREACHABLE",
                    "无法获取验证码，请检查服务器地址与网络后重试。",
                    online=False,
                    upstream_status=0,
                )
            return ApiError(
                502,
                "SERVER_UNREACHABLE",
                f"无法连接服务器（{message or '网络错误'}）。请检查服务器地址与网络后重试。",
                online=False,
                upstream_status=0,
            )
        if exc.status_code == 401:
            return ApiError(401, "LOGIN_REQUIRED", message or "登录已失效，请重新登录", upstream_status=401)
        if exc.status_code == 403:
            return ApiError(403, "SERVER_FORBIDDEN", message or "服务器拒绝访问（无权限）", upstream_status=403)
        if exc.status_code == 429:
            return ApiError(429, "SERVER_RATE_LIMITED", message or "请求过于频繁，请稍后再试", upstream_status=429)
        if exc.status_code >= 500:
            return ApiError(
                502,
                "SERVER_ERROR",
                message or "服务器暂时不可用，请稍后重试",
                upstream_status=exc.status_code,
            )
        code = "LOGIN_FAILED" if action == "login" else "SERVER_REJECTED"
        return ApiError(
            400 if action == "login" else 422,
            code,
            message or "服务器拒绝了请求",
            upstream_status=exc.status_code,
            upstream_code=exc.code,
        )

    def _resolve_login_url(self, url: str | None) -> str:
        raw = (url or "").strip()
        if raw:
            try:
                normalized = _normalize_url(raw)
            except ConfigError as exc:
                raise ApiError(422, "SERVER_URL_INVALID", f"服务器地址不合法：{exc}") from exc
            if normalized:
                if self._locked and normalized != self._url:
                    raise ApiError(
                        409,
                        "SERVER_URL_LOCKED",
                        "服务器地址由启动参数 / 环境变量指定，不能在界面修改（请改 config.toml 或 MOEFLOW_SERVER_URL）",
                        url=self._url,
                    )
                return normalized
        if not self._url:
            raise ApiError(422, "SERVER_URL_REQUIRED", "请先填写服务器地址（如 http://127.0.0.1:5000）")
        return self._url

    def fetch_captcha(self, url: str | None = None) -> dict[str, Any]:
        """代理 `POST /v1/captchas`；不持久化 URL、不改登录态。"""
        target = self._resolve_login_url(url)
        cfg = replace(self._base, url=target, token=None)
        with self._client(cfg) as client:
            try:
                data = client.get_captcha()
            except ServerError as exc:
                raise self._upstream_error(exc, action="captcha") from exc
        info = data.get("info") if isinstance(data, dict) else None
        image = data.get("image") if isinstance(data, dict) else None
        if not isinstance(info, str) or not info or not isinstance(image, str) or not image:
            raise ApiError(502, "CAPTCHA_BAD_RESPONSE", "服务器验证码响应缺少 info/image")
        return {"info": info, "image": image, "url": target}

    def login(
        self,
        *,
        url: str | None = None,
        email: str,
        password: str,
        captcha_info: str,
        captcha: str,
    ) -> dict[str, Any]:
        """账号密码 + 图形验证码登录；成功后加密保存令牌并缓存用户信息。"""
        email_text = (email or "").strip()
        if not email_text or not password:
            raise ApiError(422, "LOGIN_FIELDS_REQUIRED", "请填写邮箱与密码")
        if not (captcha_info or "").strip() or not (captcha or "").strip():
            raise ApiError(422, "CAPTCHA_REQUIRED", "请填写图形验证码")
        target = self._resolve_login_url(url)
        with self._lock:
            cfg = replace(self._base, url=target, token=None)
            try:
                with self._client(cfg) as client:
                    payload = client.login(
                        email=email_text,
                        password=password,
                        captcha_info=captcha_info.strip(),
                        captcha=captcha.strip(),
                    )
                token = payload.get("token") if isinstance(payload, dict) else None
                if not isinstance(token, str) or not token.strip():
                    raise ServerError(200, "UNEXPECTED_SHAPE", "登录响应缺少 token")
                token = token.strip()
                with self._client(replace(cfg, token=token)) as client:
                    info = client.user_info()
                user = _user_view(info if isinstance(info, dict) else {})
            except ServerError as exc:
                raise self._upstream_error(exc, action="login") from exc

            if not self._locked:
                try:
                    write_server_url(self.data_dir, target)
                except ConfigError as exc:
                    raise ApiError(500, "CONFIG_WRITE_FAILED", f"无法保存服务器地址：{exc}") from exc
            try:
                self._secrets.set(SECRET_REF, token)
            except Exception as exc:  # noqa: BLE001 - 不降级明文
                raise ApiError(
                    500,
                    "TOKEN_STORE_FAILED",
                    "无法安全保存登录令牌（本机密钥存储不可用），本次登录未生效",
                ) from exc

            ts = self._now()
            self._url = target
            self._state.update(
                {
                    "user": user,
                    "checked_at": ts,
                    "expired": False,
                    "logged_out": False,
                    "last_error": None,
                }
            )
            self._save_state()
            self._notify()
            return self.session()

    def refresh(self) -> dict[str, Any]:
        """用 `GET /v1/user/info` 校验当前令牌；401/403 → 判定失效并清除令牌。"""
        with self._lock:
            cfg = self.config()
            if not cfg.url or not cfg.token:
                return self.session()
            try:
                with self._client(cfg) as client:
                    info = client.user_info()
            except ServerError as exc:
                if exc.status_code in (401, 403):
                    self._clear_session(
                        expired=True,
                        error={
                            "code": "SESSION_EXPIRED",
                            "message": "登录已失效，请重新登录",
                            "status": exc.status_code,
                        },
                    )
                    self._notify()
                    return self.session()
                if exc.status_code == 0:
                    self._state["last_error"] = {
                        "code": "SERVER_UNREACHABLE",
                        "message": "无法连接服务器；登录态保留，请检查服务器地址与网络后重试",
                        "status": 0,
                        "offline": True,
                    }
                else:
                    self._state["last_error"] = {
                        "code": "SERVER_CHECK_FAILED",
                        "message": _human_error(exc.body, "校验登录态失败，请稍后重试"),
                        "status": exc.status_code,
                    }
                self._save_state()
                return self.session()
            ts = self._now()
            self._state.update(
                {
                    "user": _user_view(info if isinstance(info, dict) else {}),
                    "checked_at": ts,
                    "expired": False,
                    "logged_out": False,
                    "last_error": None,
                }
            )
            self._save_state()
            return self.session()

    def logout(self) -> dict[str, Any]:
        """退出登录：删加密令牌 + 清用户缓存；**保留服务器地址**，本地数据不动。"""
        with self._lock:
            try:
                self._secrets.delete(SECRET_REF)
            except Exception:  # noqa: BLE001 - 删除失败也不能把 UI 卡在已登录
                pass
            self._state.update(
                {
                    "user": None,
                    "checked_at": None,
                    "expired": False,
                    "logged_out": True,
                    "last_error": None,
                }
            )
            self._save_state()
            self._notify()
            return self.session()

    def _clear_session(self, *, expired: bool, error: dict[str, Any] | None) -> None:
        try:
            self._secrets.delete(SECRET_REF)
        except Exception:  # noqa: BLE001
            pass
        self._state.update(
            {
                "user": None,
                "checked_at": self._now(),
                "expired": expired,
                "logged_out": True,
                "last_error": error,
            }
        )
        self._save_state()

    # ------------------------------------------------------------------
    # 目的地（登录后：团队 + 项目集）
    # ------------------------------------------------------------------
    def _require_login(self) -> ServerConfig:
        cfg = self.config()
        if not cfg.url:
            raise ApiError(501, "PROXY_OFFLINE", "尚未配置线上服务器地址", online=False)
        if not cfg.token:
            raise ApiError(401, "LOGIN_REQUIRED", "尚未登录服务器账号，请先登录", online=True)
        return cfg

    def destinations(self) -> dict[str, Any]:
        """`GET /local/v1/server/destinations`：团队 + 各团队项目集（上传目标选择用）。"""
        cfg = self._require_login()
        with self._lock:
            with self._client(cfg) as client:
                try:
                    teams = client.list_teams()
                    out: list[dict[str, Any]] = []
                    for team in teams:
                        team_id = str(team.get("id") or "")
                        if not team_id:
                            continue
                        project_sets: list[dict[str, Any]] = []
                        try:
                            raw_sets = client.list_project_sets(team_id)
                        except ServerError:
                            raw_sets = []
                        for pset in raw_sets:
                            psid = str(pset.get("id") or "")
                            if not psid:
                                continue
                            project_sets.append(
                                {
                                    "id": psid,
                                    "name": str(pset.get("name") or psid),
                                    "default": bool(pset.get("default")),
                                    "intro": str(pset.get("intro") or ""),
                                }
                            )
                        out.append(
                            {
                                "id": team_id,
                                "name": str(team.get("name") or team_id),
                                "intro": str(team.get("intro") or ""),
                                "default": bool(team.get("default")),
                                "project_sets": project_sets,
                            }
                        )
                except ServerError as exc:
                    raise self._upstream_error(exc, action="destinations") from exc
        return {"teams": out, "total": len(out)}
