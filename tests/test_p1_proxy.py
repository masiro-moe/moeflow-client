"""P1 反代测试：`/api/*`、`/storage/*` → 线上服务器（**mock 上游，全程离线**）。

验收口径（`13-desktop/客户端技术路线.md` §2.2 / §2.2.6）：

1. 未配置服务器 → `/api`、`/storage` 都是 501 `PROXY_OFFLINE`（P0 行为保留）；
2. 配置了 → 方法 / 路径 / 查询串 / 请求体原样转发；
3. `Authorization` / `X-MoeFlow-Import` / `Cookie` **穿透**；本地令牌头**不外泄**；
4. 配置里的 JWT 只在客户端没带 `Authorization` 时注入（凭据不进 WebView）；
5. `/storage/*` 二进制**逐字节原样**返回，`Content-Type` 保持；
6. 上游 4xx/5xx、不可达、超时 → 状态码/错误码可判定，不是裸 500；
7. 配置来源：`config.toml` < 环境变量 < 显式参数（且非法地址启动即报错）。

运行：.venv\\Scripts\\python.exe -m pytest tests/test_p1_proxy.py -v
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import create_app
from moeflow_client.config import ConfigError, ServerConfig, resolve_server_config

UPSTREAM = "http://127.0.0.1:5000"


# ---------------------------------------------------------------------------
# 零网络守卫：本文件不允许出现任何真实 socket 连接（mock 上游 = 纯内存）
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """只放行回环（asyncio 在 Windows 上建事件循环会连本地 socketpair）。"""
    attempts: list[str] = []
    real_connect = socket.socket.connect
    real_create_connection = socket.create_connection

    def _is_local(address) -> bool:
        host = str(address[0]) if isinstance(address, tuple) else str(address)
        return host in {"", "localhost", "::1"} or host.startswith("127.")

    def guarded_connect(self, address, *args, **kwargs):
        if _is_local(address):
            return real_connect(self, address, *args, **kwargs)
        attempts.append(repr(address))
        raise AssertionError(f"P1 反代测试禁止外部网络: connect({address!r})")

    def guarded_create_connection(address, *args, **kwargs):
        if _is_local(address):
            return real_create_connection(address, *args, **kwargs)
        attempts.append(repr(address))
        raise AssertionError(f"P1 反代测试禁止外部网络: create_connection({address!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    yield attempts
    assert attempts == [], f"发生了外部网络访问: {attempts}"


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
class Asgi:
    """ASGI 直连客户端（不启端口）。"""

    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
            return await client.request(method, path, **kwargs)

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)


class Upstream:
    """可编排的假上游：记录每个请求，按 handler 返回响应。"""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []
        self.handler = lambda request: httpx.Response(200, json={"ok": True})
        self.error: Exception | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(request.read())
        if self.error is not None:
            raise self.error
        return self.handler(request)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    @property
    def last(self) -> httpx.Request:
        return self.requests[-1]


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


@pytest.fixture
def configured(tmp_path: Path, upstream: Upstream):
    app = create_app(
        data_dir=tmp_path / "MoeFlow",
        server_url=UPSTREAM,
        server_token="jwt-secret-token",
        proxy_transport=upstream.transport,
    )
    yield app
    asyncio.run(app.state.proxy_client.aclose())
    app.state.db.close()


@pytest.fixture
def api(configured) -> Asgi:
    return Asgi(configured)


# ---------------------------------------------------------------------------
# 1. 未配置 = 501（P0 行为）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/projects"),
        ("POST", "/api/v1/import/sessions"),
        ("DELETE", "/api/v1/projects/x"),
        ("GET", "/storage/ab/abc.png"),
    ],
)
def test_unconfigured_returns_501_proxy_offline(tmp_path: Path, upstream: Upstream, method: str, path: str):
    app = create_app(data_dir=tmp_path / "ws", proxy_transport=upstream.transport)
    client = Asgi(app)
    try:
        res = client.request(method, path)
        assert res.status_code == 501
        body = res.json()
        assert body["code"] == "PROXY_OFFLINE"
        assert body["online"] is False
        assert body["method"] == method
        assert "data" not in body
        assert upstream.requests == [], "未配置服务器时绝不能发出任何上游请求"
    finally:
        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()


# ---------------------------------------------------------------------------
# 2. 转发正确性：方法 / 路径 / 查询串 / 体 / 头
# ---------------------------------------------------------------------------
def test_api_proxy_forwards_path_query_and_body(api: Asgi, upstream: Upstream):
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["body"] = request.read()
        seen["content_type"] = request.headers.get("content-type")
        return httpx.Response(201, json={"session_id": "s1", "created": True})

    upstream.handler = handler
    res = api.post("/api/v1/import/sessions?dry=1&x=a%20b", json={"upid": "up_01"})
    assert res.status_code == 201
    assert res.json() == {"session_id": "s1", "created": True}
    assert seen["method"] == "POST"
    assert seen["url"] == f"{UPSTREAM}/v1/import/sessions?dry=1&x=a%20b"
    assert json.loads(seen["body"]) == {"upid": "up_01"}
    assert str(seen["content_type"]).startswith("application/json")


def test_api_proxy_honours_configured_api_prefix(tmp_path: Path, upstream: Upstream):
    app = create_app(
        data_dir=tmp_path / "ws",
        server_url=UPSTREAM,
        server_api_prefix="/api",
        proxy_transport=upstream.transport,
    )
    try:
        res = Asgi(app).get("/api/v1/projects")
        assert res.status_code == 200
        assert str(upstream.last.url) == f"{UPSTREAM}/api/v1/projects"
    finally:
        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()


def test_api_proxy_preserves_auth_import_and_cookie_headers(api: Asgi, upstream: Upstream):
    api.get(
        "/api/v1/projects",
        headers={
            "Authorization": "Bearer from-webview",
            "X-MoeFlow-Import": "66f0abc",
            "Cookie": "session=abc; theme=dark",
            "X-MoeFlow-Local": "local-only-secret",
        },
    )
    req = upstream.last
    assert req.headers["authorization"] == "Bearer from-webview", "WebView 的 Authorization 必须穿透"
    assert req.headers["x-moeflow-import"] == "66f0abc", "导入会话头必须穿透"
    assert req.headers["cookie"] == "session=abc; theme=dark"
    assert "x-moeflow-local" not in req.headers, "本地令牌只对本地进程有意义，绝不外泄"
    assert "host" not in {k.lower() for k in req.headers} or req.headers["host"] == "127.0.0.1:5000"


def test_api_proxy_injects_configured_token_only_when_missing(api: Asgi, upstream: Upstream):
    api.get("/api/v1/projects")
    assert upstream.last.headers["authorization"] == "Bearer jwt-secret-token"

    api.get("/api/v1/projects", headers={"Authorization": "Bearer caller-token"})
    assert upstream.last.headers["authorization"] == "Bearer caller-token", "客户端自带的令牌优先，不被覆盖"


def test_api_proxy_returns_upstream_error_verbatim(api: Asgi, upstream: Upstream):
    upstream.handler = lambda request: httpx.Response(
        409,
        json={"code": 10305, "message": "该页在导入后被改动过"},
        headers={"X-Upstream": "flask"},
    )
    res = api.get("/api/v1/import/sessions/s1")
    assert res.status_code == 409
    assert res.json()["code"] == 10305
    assert res.headers["x-upstream"] == "flask"


# ---------------------------------------------------------------------------
# 3. /storage 二进制原样
# ---------------------------------------------------------------------------
def test_storage_proxy_returns_binary_bytes_verbatim(api: Asgi, upstream: Upstream):
    blob = bytes(range(256)) * 17 + b"\x89PNG\r\n\x1a\n"  # 非 UTF-8 的任意字节
    expected_sha = hashlib.sha256(blob).hexdigest()
    upstream.handler = lambda request: httpx.Response(
        200,
        content=blob,
        headers={
            "Content-Type": "image/png",
            "Content-Disposition": 'inline; filename="p001.png"',
            "ETag": '"abc"',
            "Cache-Control": "private, max-age=3600",
            "Content-Encoding": "identity",
        },
    )
    res = api.get("/storage/ab/abcdef.png")
    assert res.status_code == 200
    assert res.content == blob, "二进制必须逐字节原样返回"
    assert hashlib.sha256(res.content).hexdigest() == expected_sha
    assert res.headers["content-type"] == "image/png"
    assert res.headers["content-disposition"] == 'inline; filename="p001.png"'
    assert res.headers["etag"] == '"abc"'
    assert res.headers["cache-control"] == "private, max-age=3600"
    assert int(res.headers["content-length"]) == len(blob)
    assert str(upstream.last.url) == f"{UPSTREAM}/storage/ab/abcdef.png"


def test_storage_proxy_keeps_percent_encoded_path(api: Asgi, upstream: Upstream):
    api.get("/storage/a%20b/c%2Fd.png")
    assert str(upstream.last.url) == f"{UPSTREAM}/storage/a%20b/c%2Fd.png"


def test_storage_proxy_strips_local_referer_and_origin_but_keeps_auth(api: Asgi, upstream: Upstream):
    """Cloudflare 热链保护：WebView 的本地 Referer/Origin 不能带到上游 /storage。

    线上 `GET /storage/...` 带 `Referer: http://127.0.0.1:<port>/ui/` → 403（HTML）；
    不带 Referer → 200 图片。本地反代必须只对 `/storage/*` 剥掉这两个头，同时保留
    Authorization / 导入会话头 / Cookie，凭据注入规则不变。
    """
    upstream.handler = lambda request: httpx.Response(
        200,
        content=b"\x89PNG\r\n\x1a\nfake",
        headers={"Content-Type": "image/png"},
    )
    res = api.get(
        "/storage/files/p001.png?download=1",
        headers={
            "Referer": "http://127.0.0.1:54802/ui/",
            "Origin": "http://127.0.0.1:54802",
            "Authorization": "Bearer from-webview",
            "X-MoeFlow-Import": "66f0abc",
            "Cookie": "session=abc; theme=dark",
            "X-MoeFlow-Local": "local-only-secret",
        },
    )
    assert res.status_code == 200
    req = upstream.last
    assert "referer" not in req.headers, "本机 Referer 绝不能发到线上（会触发 403）"
    assert "origin" not in req.headers, "本机 Origin 同样不转发"
    assert req.headers["authorization"] == "Bearer from-webview", "WebView 的 Authorization 必须穿透"
    assert req.headers["x-moeflow-import"] == "66f0abc", "导入会话头必须穿透"
    assert req.headers["cookie"] == "session=abc; theme=dark"
    assert "x-moeflow-local" not in req.headers, "本地令牌绝不外泄"
    assert str(req.url) == f"{UPSTREAM}/storage/files/p001.png?download=1", "路径/查询串原样转发"


def test_storage_proxy_strips_embedding_headers_with_injected_token(api: Asgi, upstream: Upstream):
    """没带 Authorization 时仍由本地进程补 token；剥 Referer/Origin 不影响凭据注入。"""
    api.get(
        "/storage/files/p001.png",
        headers={"Referer": "http://127.0.0.1:54802/ui/", "Origin": "http://127.0.0.1:54802"},
    )
    req = upstream.last
    assert req.headers["authorization"] == "Bearer jwt-secret-token"
    assert "referer" not in req.headers
    assert "origin" not in req.headers


def test_api_proxy_keeps_referer_and_origin(api: Asgi, upstream: Upstream):
    """只有 `/storage/*` 剥 Referer/Origin；`/api/*` 保持原语义（避免影响写操作/CSRF/审计）。"""
    api.get(
        "/api/v1/projects",
        headers={"Referer": "http://127.0.0.1:54802/ui/", "Origin": "http://127.0.0.1:54802"},
    )
    req = upstream.last
    assert req.headers["referer"] == "http://127.0.0.1:54802/ui/"
    assert req.headers["origin"] == "http://127.0.0.1:54802"


# ---------------------------------------------------------------------------
# 4. 上游故障 → 502 / 504（不是裸 500）
# ---------------------------------------------------------------------------
def test_proxy_unreachable_returns_502(api: Asgi, upstream: Upstream):
    upstream.error = httpx.ConnectError("connection refused")
    res = api.get("/api/v1/projects")
    assert res.status_code == 502
    body = res.json()
    assert body["code"] == "PROXY_UNREACHABLE"
    assert body["online"] is True
    assert "ConnectError" in body["message"]


def test_proxy_timeout_returns_504(api: Asgi, upstream: Upstream):
    upstream.error = httpx.ReadTimeout("timed out")
    res = api.get("/api/v1/projects")
    assert res.status_code == 504
    assert res.json()["code"] == "PROXY_TIMEOUT"


# ---------------------------------------------------------------------------
# 5. 配置解析：config.toml < 环境变量 < 显式参数
# ---------------------------------------------------------------------------
def test_config_from_toml_and_env_precedence(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "ws"
    data_dir.mkdir()
    (data_dir / "config.toml").write_text(
        '[server]\nurl = "http://127.0.0.1:5001"\ntoken = "file-token"\napi_prefix = "api/"\ntimeout_s = 12\n',
        encoding="utf-8",
    )
    cfg = resolve_server_config(data_dir)
    assert isinstance(cfg, ServerConfig)
    assert cfg.configured is True
    assert cfg.url == "http://127.0.0.1:5001"
    assert cfg.token == "file-token"
    assert cfg.api_prefix == "/api"  # 归一化：补前导 / 去尾斜杠
    assert cfg.timeout_s == 12.0
    assert "file-token" not in json.dumps(cfg.safe_summary()), "摘要里绝不能出现令牌"

    monkeypatch.setenv("MOEFLOW_SERVER_URL", "http://127.0.0.1:5002")
    monkeypatch.setenv("MOEFLOW_SERVER_TOKEN", "env-token")
    cfg = resolve_server_config(data_dir)
    assert cfg.url == "http://127.0.0.1:5002", "环境变量覆盖 config.toml"
    assert cfg.token == "env-token"

    cfg = resolve_server_config(data_dir, url="http://127.0.0.1:5003", token="explicit")
    assert cfg.url == "http://127.0.0.1:5003", "显式参数优先级最高"
    assert cfg.token == "explicit"


def test_config_empty_means_offline(tmp_path: Path, monkeypatch):
    for name in ("MOEFLOW_SERVER_URL", "MOEFLOW_SERVER_TOKEN", "MOEFLOW_SERVER_API_PREFIX"):
        monkeypatch.delenv(name, raising=False)
    cfg = resolve_server_config(tmp_path / "empty")
    assert cfg.configured is False
    assert cfg.url is None


@pytest.mark.parametrize("bad", ["ftp://127.0.0.1:1", "127.0.0.1:5000", "http://127.0.0.1:5000?x=1"])
def test_config_rejects_bad_url(tmp_path: Path, bad: str):
    with pytest.raises(ConfigError):
        resolve_server_config(tmp_path, url=bad)


def test_config_token_without_url_is_rejected(tmp_path: Path):
    with pytest.raises(ConfigError, match="token"):
        resolve_server_config(tmp_path, token="only-token")


def test_health_reports_configured_server(tmp_path: Path, upstream: Upstream):
    app = create_app(data_dir=tmp_path / "ws", server_url=UPSTREAM, proxy_transport=upstream.transport)
    try:
        body = Asgi(app).get("/local/v1/health").json()
        assert body["offline"] is False
        assert body["server"]["configured"] is True
        assert body["server"]["url"] == UPSTREAM
        assert body["server"]["token_configured"] is False
    finally:
        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()
