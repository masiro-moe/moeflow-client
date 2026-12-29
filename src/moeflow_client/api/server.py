"""服务器账号会话 API（`/local/v1/server/...`，task-188）。

| Method | Path | 用途 |
|---|---|---|
| GET  | `/server/session` | 登录态摘要（服务器地址 / 是否已登录 / 用户 / 最后错误；**永不返回 token**）|
| POST | `/server/session:refresh` | 用 `GET /v1/user/info` 校验当前令牌；401/403 → 标记失效并清令牌 |
| POST | `/server/captcha` | 代理 `POST /v1/captchas`（`{url?}`，返回 `{info,image,url}`）|
| POST | `/server/login` | 代理 `POST /v1/user/token` + `GET /v1/user/info`；令牌加密落盘 |
| POST | `/server/logout` | 退出：删令牌 + 清用户缓存；保留服务器地址与本地数据 |
| GET  | `/server/destinations` | 登录后的可选上传目标：团队 → 项目集 |

安全边界（见 `15-client/客户端登录上传同步-方案.md` §2 / §4）：
token 由本地进程持有并加密存储（DPAPI），**不经过 WebView、不进日志、
不出现在任何响应**；`session` 里只有 `token_masked`（末 4 位）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from ..errors import ApiError
from ..server_session import ServerSessionManager

__all__ = ["router"]

router = APIRouter(prefix="/server", tags=["server"])


class CaptchaRequest(BaseModel):
    url: str | None = Field(default=None, description="服务器地址（留空用当前配置）；不持久化")


class LoginRequest(BaseModel):
    url: str | None = Field(default=None, description="服务器地址（登录成功后写入 config.toml）")
    email: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=512)
    captcha_info: str = Field(min_length=1, max_length=256)
    captcha: str = Field(min_length=1, max_length=32)


def get_server_session(request: Request) -> ServerSessionManager:
    manager: ServerSessionManager | None = getattr(request.app.state, "server_session", None)
    if manager is None:  # pragma: no cover - create_app 必然注入
        raise ApiError(500, "SERVER_SESSION_MISSING", "服务器会话管理器未初始化")
    return manager


@router.get("/session")
def get_session(manager: ServerSessionManager = Depends(get_server_session)) -> dict[str, Any]:
    """本地登录态摘要（只读本地，不联网；`token` 永不出现在这里）。"""
    return manager.session()


@router.post("/session:refresh")
def refresh_session(manager: ServerSessionManager = Depends(get_server_session)) -> dict[str, Any]:
    """联网校验登录态：成功刷新用户信息；令牌失效 → 清令牌 + `expired=true`。"""
    return manager.refresh()


@router.post("/captcha")
def get_captcha(
    payload: CaptchaRequest | None = None,
    manager: ServerSessionManager = Depends(get_server_session),
) -> dict[str, Any]:
    body = payload or CaptchaRequest()
    return manager.fetch_captcha(body.url)


@router.post("/login")
def login(
    payload: LoginRequest, manager: ServerSessionManager = Depends(get_server_session)
) -> dict[str, Any]:
    """账号密码 + 图形验证码登录（复用网页 `/v1/captchas` + `/v1/user/token`）。"""
    return manager.login(
        url=payload.url,
        email=payload.email,
        password=payload.password,
        captcha_info=payload.captcha_info,
        captcha=payload.captcha,
    )


@router.post("/logout")
def logout(manager: ServerSessionManager = Depends(get_server_session)) -> dict[str, Any]:
    """退出登录（本地删令牌；JWT 无状态，不调上游）。"""
    return manager.logout()


@router.get("/destinations")
def destinations(manager: ServerSessionManager = Depends(get_server_session)) -> dict[str, Any]:
    """上传目标：当前账号的团队 + 各团队项目集（需已登录）。"""
    return manager.destinations()
