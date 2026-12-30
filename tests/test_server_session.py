"""task-188：客户端登录 / 会话 / 退出 与「令牌不进前端/日志」测试（离线 MockTransport）。

覆盖：
1. 登录链路：captcha → token → user/info；session 响应**永不含 token 明文**；
   token 落盘为密文（DPAPI，Windows env）；登录后反代与上传管理器同步拿到新配置；
2. 错误提示：验证码错 / 密码错 → 400 + 中文 message（从 ValidateError 的 dict 里取）；
3. 会话校验：refresh 成功；远端 401 → 清令牌 + expired + SESSION_EXPIRED；
   网络不可达 → **保留**登录态，只记 SERVER_UNREACHABLE；
4. 退出登录：清令牌、本地仍可离线建项目；上传接口 → 401 LOGIN_REQUIRED；
5. 服务器地址：用户填的 URL 持久化到 config.toml（保留 [llm]/[limits]），
   新进程从 config + 加密令牌恢复登录态；环境变量指定的地址锁定不可改；
6. destinations：团队 + 项目集（登录后可读）。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import create_app

from fake_server import FakeMoeFlowServer

API = "/local/v1"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """与 test_p1_upload 同款零网络守卫（只放行回环）。"""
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
        raise AssertionError(f"登录测试禁止外部网络: connect({address!r})")

    def guarded_create_connection(address, *args, **kwargs):
        if _is_local(address):
            return real_create_connection(address, *args, **kwargs)
        attempts.append(repr(address))
        raise AssertionError(f"登录测试禁止外部网络: create_connection({address!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    yield attempts
    assert attempts == [], f"发生了外部网络访问: {attempts}"


class Asgi:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        base = "http://local"

        async def _run():
            async with httpx.AsyncClient(transport=transport, base_url=base) as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(_run())

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)


def close_app(app) -> None:
    asyncio.run(app.state.proxy_client.aclose())
    app.state.db.close()


@pytest.fixture
def fake() -> FakeMoeFlowServer:
    return FakeMoeFlowServer(token="test-token")


@pytest.fixture
def app(tmp_path: Path, fake: FakeMoeFlowServer):
    app = create_app(
        data_dir=tmp_path / "MoeFlow",
        server_url="http://127.0.0.1:5000",
        upload_transport=fake.transport,
    )
    yield app
    close_app(app)


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


def do_login(api: Asgi, fake: FakeMoeFlowServer, *, captcha: str | None = None, url: str = "http://127.0.0.1:5000"):
    return api.post(
        f"{API}/server/login",
        json={
            "url": url,
            "email": fake.login_email,
            "password": fake.login_password,
            "captcha_info": fake.captcha_info,
            "captcha": fake.captcha_code if captcha is None else captcha,
        },
    )


# ---------------------------------------------------------------------------
# 1. 登录全链路 + token 不泄漏
# ---------------------------------------------------------------------------
def test_login_flow_never_exposes_token(api: Asgi, app, fake: FakeMoeFlowServer, tmp_path: Path):
    before = api.get(f"{API}/server/session").json()
    assert before["configured"] is True
    assert before["authenticated"] is False
    assert before["token_source"] == "none"
    assert before["url_locked"] is True, "显式 server_url（启动参数）应锁定不可改"
    assert "token" not in before

    cap_res = api.post(f"{API}/server/captcha", json={"url": "http://127.0.0.1:5000"})
    assert cap_res.status_code == 200, cap_res.text
    cap = cap_res.json()
    assert cap["info"] == fake.captcha_info
    assert cap["image"].startswith("data:image/")

    # 验证码错 → 中文提示（ValidateError 的 message 是 dict，要拼成一句）
    bad_captcha = do_login(api, fake, captcha="0000")
    assert bad_captcha.status_code == 400, bad_captcha.text
    assert bad_captcha.json()["code"] == "LOGIN_FAILED"
    assert "验证码错误" in bad_captcha.json()["message"]

    # 密码错
    wrong_pw = api.post(
        f"{API}/server/login",
        json={
            "url": "http://127.0.0.1:5000",
            "email": fake.login_email,
            "password": "wrong-password",
            "captcha_info": fake.captcha_info,
            "captcha": fake.captcha_code,
        },
    )
    assert wrong_pw.status_code == 400
    assert "密码错误" in wrong_pw.json()["message"]

    # 成功登录
    ok = do_login(api, fake)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["authenticated"] is True
    assert body["upload_ready"] is True
    assert body["user"]["name"] == "演示用户"
    assert body["user"]["id"] == "user-1"
    assert body["token_source"] == "session"
    assert body["token_masked"] == "…oken"
    assert "test-token" not in ok.text, "响应/日志里绝不能出现 token 明文"
    assert "token" not in body or body.get("token") is None

    # 反代 + 上传管理器立即拿到新配置（无需重启）
    assert app.state.server.token == "test-token"
    assert app.state.upload_manager.server.token == "test-token"
    # 自己的 session 接口也绝不返回明文
    sess_text = api.get(f"{API}/server/session").text
    assert "test-token" not in sess_text

    # 令牌落盘：DPAPI 密文；明文不得出现在 secrets.json
    secrets_file = tmp_path / "MoeFlow" / "secrets.json"
    raw = secrets_file.read_text(encoding="utf-8")
    if app.state.secrets.encrypted:
        assert "test-token" not in raw
        assert "dpapi:" in raw
    # 会话缓存（用户信息）不存 token
    state_text = (tmp_path / "MoeFlow" / "server_session.json").read_text(encoding="utf-8")
    assert "test-token" not in state_text
    assert "演示用户" in state_text

    # 上游请求确实带了 Bearer（只校验 user/info 那次）
    info_reqs = [r for r in fake.requests if r.url.path == "/v1/user/info"]
    assert info_reqs and info_reqs[-1].headers.get("authorization") == "Bearer test-token"
    # captcha / login 两个公开端点不带 token
    captcha_reqs = [r for r in fake.requests if r.url.path == "/v1/captchas"]
    assert captcha_reqs and "authorization" not in captcha_reqs[-1].headers
    login_reqs = [r for r in fake.requests if r.url.path == "/v1/user/token"]
    assert login_reqs and "authorization" not in login_reqs[-1].headers

    # destinations：团队 + 项目集
    dest = api.get(f"{API}/server/destinations")
    assert dest.status_code == 200, dest.text
    teams = dest.json()["teams"]
    assert teams and teams[0]["id"] == "team-1"
    assert teams[0]["project_sets"][0]["id"] == "pset-1"


# ---------------------------------------------------------------------------
# 1b. 验证码网络错误：给用户明确提示，不暴露上游技术细节
# ---------------------------------------------------------------------------
def test_captcha_timeout_has_clear_message(api: Asgi, app):
    def _raise_timeout(request: httpx.Request):
        raise httpx.ReadTimeout("timed out", request=request)

    app.state.server_session._transport = httpx.MockTransport(_raise_timeout)
    res = api.post(f"{API}/server/captcha", json={"url": "http://127.0.0.1:5000"})

    assert res.status_code == 504, res.text
    body = res.json()
    assert body["code"] == "CAPTCHA_TIMEOUT"
    assert body["message"] == "验证码超时，请检查服务器地址与网络后重试。"
    for technical in ("HTTP 0", "/v1/captchas", "上游超时", "timed out"):
        assert technical not in body["message"]


def test_captcha_unreachable_has_clear_message(api: Asgi, app):
    def _raise_connect_error(request: httpx.Request):
        raise httpx.ConnectError("connection refused", request=request)

    app.state.server_session._transport = httpx.MockTransport(_raise_connect_error)
    res = api.post(f"{API}/server/captcha", json={"url": "http://127.0.0.1:5000"})

    assert res.status_code == 502, res.text
    body = res.json()
    assert body["code"] == "CAPTCHA_UNREACHABLE"
    assert body["message"] == "无法获取验证码，请检查服务器地址与网络后重试。"
    for technical in ("HTTP 0", "/v1/captchas", "上游不可达", "connection refused"):
        assert technical not in body["message"]


# ---------------------------------------------------------------------------
# 2. refresh：有效 / 401 失效 / 网络不可达
# ---------------------------------------------------------------------------
def test_refresh_valid_then_expired(api: Asgi, app, fake: FakeMoeFlowServer):
    assert do_login(api, fake).status_code == 200
    rst = api.post(f"{API}/server/session:refresh")
    assert rst.status_code == 200, rst.text
    assert rst.json()["authenticated"] is True
    assert rst.json()["checked_at"] is not None

    # 把本地令牌改成过期值：上游 /v1/user/info → 401
    app.state.secrets.set("server.token", "expired-token")
    assert app.state.server_session.config().token == "expired-token"
    exp = api.post(f"{API}/server/session:refresh")
    assert exp.status_code == 200, exp.text
    body = exp.json()
    assert body["authenticated"] is False
    assert body["expired"] is True
    assert body["user"] is None
    assert body["last_error"]["code"] == "SESSION_EXPIRED"
    assert "登录已失效" in body["last_error"]["message"]
    assert body["token_source"] == "none"
    assert app.state.upload_manager.server.token is None
    # 令牌已清（不是只标记）
    assert app.state.secrets.get("server.token") is None

    # 重新登录即可恢复
    assert do_login(api, fake).status_code == 200
    assert api.get(f"{API}/server/session").json()["authenticated"] is True


def test_refresh_network_error_keeps_session(api: Asgi, app, fake: FakeMoeFlowServer):
    assert do_login(api, fake).status_code == 200

    def _explode(request: httpx.Request):
        raise httpx.ConnectError("network down", request=request)

    app.state.server_session._transport = httpx.MockTransport(_explode)
    out = api.post(f"{API}/server/session:refresh")
    assert out.status_code == 200, out.text
    body = out.json()
    assert body["authenticated"] is True, "网络错误不能误杀登录态（离线仍可用）"
    assert body["expired"] is False
    assert body["last_error"]["code"] == "SERVER_UNREACHABLE"
    assert app.state.server_session.config().token == "test-token"

    # 恢复网络 → 校验成功、错误清空
    app.state.server_session._transport = fake.transport
    again = api.post(f"{API}/server/session:refresh").json()
    assert again["authenticated"] is True
    assert again["last_error"] is None


# ---------------------------------------------------------------------------
# 3. 退出登录：清令牌、保留地址、本地离线可用、上传需要重新登录
# ---------------------------------------------------------------------------
def test_logout_clears_token_but_keeps_url_and_offline_works(api: Asgi, app, fake: FakeMoeFlowServer, tmp_path: Path):
    assert do_login(api, fake).status_code == 200
    out = api.post(f"{API}/server/logout")
    assert out.status_code == 200, out.text
    body = out.json()
    assert body["authenticated"] is False
    assert body["url"] == "http://127.0.0.1:5000", "退出登录保留服务器地址"
    assert body["user"] is None
    assert body["token_masked"] is None
    assert app.state.secrets.get("server.token") is None
    assert app.state.upload_manager.server.token is None

    # 本地离线功能不受影响
    created = api.post(
        f"{API}/workspace/projects",
        json={"name": "离线项目", "source_language": "ja", "target_languages": ["zh-CN"]},
    )
    assert created.status_code == 201, created.text
    pid = created.json()["pid"]

    # 未登录：预检 / 建会话都明确 401 LOGIN_REQUIRED（不是 500，也不是 PROXY_OFFLINE）
    pre = api.post(f"{API}/upload/precheck", json={"project_id": pid, "dest": {}})
    assert pre.status_code == 401
    assert pre.json()["code"] == "LOGIN_REQUIRED"
    sess = api.post(f"{API}/upload/sessions", json={"project_id": pid, "dest": {}})
    assert sess.status_code == 401
    assert sess.json()["code"] == "LOGIN_REQUIRED"

    # 重新登录后恢复可上传
    assert do_login(api, fake).status_code == 200
    pre2 = api.post(f"{API}/upload/precheck", json={"project_id": pid, "dest": {}})
    assert pre2.status_code == 200, pre2.text
    assert pre2.json()["ok"] is True


# ---------------------------------------------------------------------------
# 4. 服务器地址持久化 + 进程重启后从 config + 加密令牌恢复登录态
# ---------------------------------------------------------------------------
def test_url_persisted_to_config_and_session_survives_restart(tmp_path: Path, fake: FakeMoeFlowServer):
    data_dir = tmp_path / "ws"
    data_dir.mkdir()
    # 已有 [llm] / [limits] 段必须原样保留
    (data_dir / "config.toml").write_text(
        '[llm]\nprovider = "ollama"\n\n[limits]\nmax_pages_per_project = 1000\n',
        encoding="utf-8",
    )
    app1 = create_app(data_dir=data_dir, upload_transport=fake.transport)
    try:
        api1 = Asgi(app1)
        s0 = api1.get(f"{API}/server/session").json()
        assert s0["configured"] is False and s0["url_locked"] is False and s0["url_source"] == "none"
        cap = api1.post(f"{API}/server/captcha", json={"url": "http://127.0.0.1:5000/"})
        assert cap.status_code == 200, cap.text
        assert cap.json()["url"] == "http://127.0.0.1:5000"  # 规整掉尾斜杠
        ok = do_login(api1, fake, url="http://127.0.0.1:5000/")
        assert ok.status_code == 200, ok.text
        assert ok.json()["url"] == "http://127.0.0.1:5000"
        assert ok.json()["url_source"] == "config"
        assert ok.json()["url_locked"] is False

        text = (data_dir / "config.toml").read_text(encoding="utf-8")
        assert 'url = "http://127.0.0.1:5000"' in text
        assert '[llm]' in text and 'provider = "ollama"' in text
        assert 'max_pages_per_project = 1000' in text
        # 令牌不在 config.toml 正文里
        assert "test-token" not in text

        # 再登录一次换 URL → 只改 [server].url，不重复插入段
        ok2 = do_login(api1, fake, url="http://127.0.0.1:5001")
        assert ok2.status_code == 200, ok2.text
        text2 = (data_dir / "config.toml").read_text(encoding="utf-8")
        assert text2.count("[server]") == 1
        assert text2.count("url = ") == 1
        assert 'url = "http://127.0.0.1:5001"' in text2
        # 改回 5000，方便重启断言
        assert do_login(api1, fake, url="http://127.0.0.1:5000").status_code == 200
    finally:
        close_app(app1)

    # 新实例：URL 从 config.toml 读出；token 从 DPAPI 密文恢复；用户信息保留
    app2 = create_app(data_dir=data_dir, upload_transport=fake.transport)
    try:
        api2 = Asgi(app2)
        s = api2.get(f"{API}/server/session").json()
        assert s["configured"] is True and s["url"] == "http://127.0.0.1:5000"
        assert s["authenticated"] is True and s["token_source"] == "session"
        assert s["user"]["name"] == "演示用户"
        assert s["upload_ready"] is True
        assert app2.state.upload_manager.server.token == "test-token"
    finally:
        close_app(app2)


def test_env_url_is_locked_and_cannot_be_changed(tmp_path: Path, fake: FakeMoeFlowServer, monkeypatch):
    monkeypatch.setenv("MOEFLOW_SERVER_URL", "http://127.0.0.1:5000")
    app = create_app(data_dir=tmp_path / "ws", upload_transport=fake.transport)
    try:
        api = Asgi(app)
        s = api.get(f"{API}/server/session").json()
        assert s["url_locked"] is True and s["url_source"] == "env"
        blocked = do_login(api, fake, url="http://127.0.0.1:5999")
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "SERVER_URL_LOCKED"
        assert do_login(api, fake).status_code == 200
        assert (tmp_path / "ws" / "config.toml").exists() is False, "锁定地址不应回写 config.toml"
    finally:
        close_app(app)
