"""`/api/*` 与 `/storage/*` —— 本地进程**反代线上服务器**（P1）。

双通道设计（`13-desktop/客户端技术路线.md` §2.2）：

    WebView ← 本地 FastAPI（唯一 origin）
      /local/v1/* → 本地算力 / 离线工作区（P0 已实现，同源，零 CORS）
      /api/*      → 反代线上 {server}{api_prefix}/...
      /storage/*  → 反代线上 {server}/storage/...（图片等二进制，原样返回）

三条硬规则：

1. **没配置服务器 = 501 `PROXY_OFFLINE`**（P0 行为原样保留）。绝不写死线上域名、
   也不静默回落 —— "离线"永远是可断言的状态。
2. **凭据不进 WebView**：若 `config.toml` / 环境变量里有 JWT，本地进程替请求补
   `Authorization: Bearer ...`；WebView 自己带来的 `Authorization` / `Cookie` /
   `X-MoeFlow-Import` 一律**原样保留**（导入会话头必须穿透）。
3. **二进制原样**：响应体字节与 `Content-Type` / `Content-Disposition` / `ETag`
   等上游头逐个回传；只剥掉逐跳头（`transfer-encoding` 等），并统一用 identity
   编码取上游响应，避免"透传了 content-encoding 却已被解压"的坏数据。

反代**不是**开放代理：只允许打到配置里的那一个上游；路径不重写、不拼接用户可控
的主机名。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

__all__ = ["router", "build_upstream_url", "forward_request"]

logger = logging.getLogger("moeflow_client.proxy")

router = APIRouter(tags=["proxy"])

_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]

# 逐跳（hop-by-hop）头：RFC 7230 §6.1 —— 不转发，由当前这一跳自己处理
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

# 请求里额外剥掉/改写的头
_REQUEST_STRIP = _HOP_BY_HOP | {
    "host",  # 用上游自己的 host
    "content-length",  # 交给 httpx 按实体重算
    "accept-encoding",  # 统一 identity，见模块注释第 3 条
    "x-moeflow-local",  # 本地令牌只对本地进程有意义，绝不发到线上
}

# 仅 `/storage/*` 额外剥掉的请求头。
# WebView（origin = `http://127.0.0.1:<port>`）直连线上图片时，本地 Referer 会触发
# 生产 Cloudflare 热链保护 → 403（HTML）；经本地反代取 `/storage/...` 时也必须去掉，
# 否则上游仍看到 localhost Referer。顺带去掉 Origin（图片请求本来就不需要）。
# `/api/*` **不剥**：保留其原有 Origin/Referer 语义（CSRF/审计等），避免影响写操作。
_STORAGE_REQUEST_STRIP = frozenset({"referer", "origin"})

# 响应里额外剥掉的头：`content-length` 由 Response 按实际字节重算，
# `content-encoding` 与 identity 请求配套（若上游硬压缩，httpx 已解压，头必须摘掉）
_RESPONSE_STRIP = _HOP_BY_HOP | {"content-length", "content-encoding"}

# 反向代理场景下需要告诉上游真实来源（nginx 用同名头）
_FORWARDED_PREFIX_HEADERS = ("x-forwarded-for", "x-forwarded-proto", "x-forwarded-host")


def _offline_response(request: Request, path: str) -> JSONResponse:
    """未配置服务器：保持 P0 的 501 语义（机器可读、不伪造数据）。"""
    return JSONResponse(
        status_code=501,
        content={
            "code": "PROXY_OFFLINE",
            "message": "尚未配置线上服务器：/api 与 /storage 反代未启用（P0 纯离线行为保留）",
            "detail": "在 config.toml 的 [server].url 或环境变量 MOEFLOW_SERVER_URL 里配置线上地址后启用",
            "online": False,
            "method": request.method,
            "path": path,
        },
    )


def _decode_raw_path(request: Request) -> str:
    """取**原始（未解码）**路径：百分号编码、连续的 `/` 都原样保留。"""
    raw = request.scope.get("raw_path")
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("latin-1")
    return request.url.path


def build_upstream_url(server_url: str, api_prefix: str, raw_path: str, raw_query: str) -> str:
    """把本地路径映射到上游 URL。

    * `/api/<rest>`  → `{server}{api_prefix}/<rest>`
    * `/storage/<x>` → `{server}/storage/<x>`
    """
    if raw_path == "/api" or raw_path.startswith("/api/"):
        rest = raw_path[len("/api") :]
        if not rest:
            rest = "/"
        if api_prefix:
            rest = api_prefix + rest
        target = server_url + rest
    elif raw_path == "/storage" or raw_path.startswith("/storage/"):
        target = server_url + raw_path
    else:  # pragma: no cover - 路由只挂在两个前缀上
        raise ValueError(f"不是反代路径: {raw_path!r}")
    if raw_query:
        target += "?" + raw_query
    return target


def _request_headers(
    request: Request,
    token: str | None,
    *,
    strip_embedding_headers: bool = False,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name, value in request.headers.items():
        lowered = name.lower()
        if lowered in _REQUEST_STRIP:
            continue
        if strip_embedding_headers and lowered in _STORAGE_REQUEST_STRIP:
            continue
        headers[name] = value
    headers["accept-encoding"] = "identity"
    # 凭据不进 WebView：WebView 没带 Authorization 时才由本地进程补
    if token and "authorization" not in {k.lower() for k in headers}:
        headers["authorization"] = f"Bearer {token}"
    client_host = request.client.host if request.client else None
    if client_host:
        prior = request.headers.get("x-forwarded-for")
        headers["x-forwarded-for"] = f"{prior}, {client_host}" if prior else client_host
    headers.setdefault("x-forwarded-proto", "http")
    return headers


def _response_headers(upstream: httpx.Response) -> Iterable[tuple[str, str]]:
    for name, value in upstream.headers.multi_items():
        if name.lower() in _RESPONSE_STRIP:
            continue
        yield name, value


def _error_response(request: Request, path: str, exc: Exception) -> JSONResponse:
    """上游不可达 / 超时 → 502/504（而不是裸 500 堆栈）。"""
    if isinstance(exc, httpx.TimeoutException):
        return JSONResponse(
            status_code=504,
            content={
                "code": "PROXY_TIMEOUT",
                "message": f"反代上游超时: {type(exc).__name__}",
                "online": True,
                "method": request.method,
                "path": path,
            },
        )
    return JSONResponse(
        status_code=502,
        content={
            "code": "PROXY_UNREACHABLE",
            "message": f"反代上游不可达: {type(exc).__name__}",
            "detail": str(exc)[:300],
            "online": True,
            "method": request.method,
            "path": path,
        },
    )


async def forward_request(request: Request, *, local_path: str) -> Response:
    """把当前请求转发到已配置的上游，并原样返回上游响应。"""
    app = request.app
    server = getattr(app.state, "server", None)
    if server is None or not server.configured:
        return _offline_response(request, local_path)

    client: httpx.AsyncClient = getattr(app.state, "proxy_client", None)
    if client is None:  # pragma: no cover - 由 app 工厂保证存在
        raise RuntimeError("proxy_client 未初始化（应由 create_app 注入）")

    raw_path = _decode_raw_path(request)
    raw_query = request.scope.get("query_string", b"").decode("latin-1")
    url = build_upstream_url(server.url or "", server.api_prefix, raw_path, raw_query)
    is_storage = raw_path == "/storage" or raw_path.startswith("/storage/")
    body = await request.body()

    try:
        upstream = await client.request(
            request.method,
            url,
            headers=_request_headers(
                request,
                server.token,
                strip_embedding_headers=is_storage,
            ),
            content=body if body else None,
        )
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        logger.warning("反代失败 %s %s -> %s: %s", request.method, raw_path, url, exc)
        return _error_response(request, local_path, exc)

    headers: dict[str, str] = {}
    set_cookies: list[str] = []
    for name, value in _response_headers(upstream):
        if name.lower() == "set-cookie":
            set_cookies.append(value)
        else:
            headers[name] = value

    response = Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=headers,
    )
    for cookie in set_cookies:
        response.raw_headers.append((b"set-cookie", cookie.encode("latin-1")))
    # 2026-12-27 23:24：用户手工编辑（/api 直写线上）成功后 → 作废同一行的自动化待推 outbox 旧值，
    # 确保「用户自己改过的直接按照修改后的存」不被后到的自动化慢队列覆盖。失败/非写方法不处理；异常不影响响应。
    # task-104：同一次成功直写同时记录 online_manual_write（self-write 时间），供 pull_sync 的
    # self-write grace 识别「这是我自己刚写的」→ 不把自己的 edit_time 变化当远端变化立刻拉全量。
    try:
        if request.method.upper() in ("POST", "PUT", "PATCH", "DELETE") and upstream.status_code < 400 and raw_path.startswith("/api/"):
            from ..upload.online_workspace import (  # noqa: PLC0415
                invalidate_pending_for_manual,
                record_online_manual_write,
            )

            db = getattr(app.state, "db", None)
            if db is not None:
                rest_path = raw_path[4:]
                prefix = str(getattr(server, "api_prefix", "") or "")
                if prefix and rest_path.startswith(prefix):
                    rest_path = rest_path[len(prefix):]
                # 自身写入记录：独立 try/except，记录失败绝不影响手工保存响应，也不阻断下面的 outbox 作废。
                try:
                    record_online_manual_write(db, request.method, rest_path)
                except Exception:  # noqa: BLE001
                    logger.debug("record_online_manual_write failed", exc_info=True)
                try:
                    parsed_body = json.loads(body.decode("utf-8")) if body else None
                except Exception:  # noqa: BLE001
                    parsed_body = None
                n = invalidate_pending_for_manual(db, request.method, rest_path, parsed_body)
                if n:
                    logger.info("手工编辑优先：作废 %d 条自动化待推 outbox 旧值 (%s %s)", n, request.method, rest_path)
    except Exception:  # noqa: BLE001 - 手工保存响应不受影响
        pass
    return response


@router.api_route("/api/{rest:path}", methods=_METHODS, include_in_schema=False)
async def proxy_api(rest: str, request: Request) -> Response:
    return await forward_request(request, local_path="/api/" + rest)


@router.api_route("/storage/{rest:path}", methods=_METHODS, include_in_schema=False)
async def proxy_storage(rest: str, request: Request) -> Response:
    return await forward_request(request, local_path="/storage/" + rest)


@router.api_route("/api", methods=_METHODS, include_in_schema=False)
async def proxy_api_root(request: Request) -> Response:  # pragma: no cover - 极少直接打 /api
    return await forward_request(request, local_path="/api")


@router.api_route("/storage", methods=_METHODS, include_in_schema=False)
async def proxy_storage_root(request: Request) -> Response:  # pragma: no cover
    return await forward_request(request, local_path="/storage")
