"""P1 前端接入测试：`frontend-v2/build` 装到 `static/web` 后由 `/ui` 托管。

验收点（`13-desktop/客户端技术路线.md` §2.2.1）：

1. `/ui` → `/ui/` 重定向；`/ui/` 返回 build 的 index.html；
2. index.html 里被引用的 9 个资源（js/css/icon/manifest）全部 200 且 MIME 正确；
3. 路径重写正确：**没有**任何根绝对 `/assets/…`、`/static/…`（否则 WebView 会去站点根 404）；
4. SPA 深链接回落到 index.html（刷新不 404）；
5. 路径穿越（`..%2f..%2f`）不会读到 static/web 之外的文件；
6. `/ui/` 与 `/local/v1`、`/api` 同源（同一台本地 FastAPI）—— 零 CORS 的前提；
7. 健康检查如实报告是否装了 frontend-v2。

未安装 build 时跳过（`scripts/install_frontend_v2.py` 负责装）。
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import WEB_INDEX, create_app

API = "/local/v1"
_REF_RE = re.compile(r'(?:src|href)="(/ui/(?:assets|static)/[^"]+)"')


class Asgi:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        async def _run():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(_run())

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)


@pytest.fixture
def app(tmp_path: Path):
    if not WEB_INDEX.is_file():
        pytest.skip("frontend-v2 build 未安装（跑 scripts/install_frontend_v2.py）")
    app = create_app(data_dir=tmp_path / "MoeFlow")
    yield app
    asyncio.run(app.state.proxy_client.aclose())
    app.state.db.close()


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


def test_ui_redirects_and_serves_index(api: Asgi):
    res = api.get("/ui", follow_redirects=False)
    assert res.status_code == 307
    assert res.headers["location"] == "/ui/"

    page = api.get("/ui/")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    html = page.text
    assert "<title>MoeFlow</title>" in html
    assert '<div id="root">' in html
    # 同源：页面是本地 FastAPI 发的，不是 file://、也没有外部域名
    assert 'src="/ui/assets/' in html
    assert 'href="/ui/static/' in html


def test_ui_html_documents_disable_referrer(api: Asgi):
    """客户端 WebView 文档禁止发 Referer（否则线上 Cloudflare 热链保护 403）。

    只影响本地托管的 HTML 文档；线上网页版（mf.masiro.me）的响应头由 nginx 决定，
    不经过本应用，因此网页版零变化。`/storage` 反代另有 Referer/Origin 剥离兜底。
    """
    for path in ("/ui/", "/ui/index.html", "/ui/projects/abc", "/"):
        res = api.get(path)
        assert res.status_code == 200, path
        assert res.headers["content-type"].startswith("text/html"), path
        assert res.headers.get("referrer-policy") == "no-referrer", path
        assert res.headers.get("cache-control") == "no-store", path

    # 非 HTML 静态资源不需要（也不应被误加上）文档级 Referrer-Policy
    html = api.get("/ui/").text
    asset = _REF_RE.search(html).group(1)
    asset_res = api.get(asset)
    assert asset_res.status_code == 200
    assert "referrer-policy" not in {k.lower() for k in asset_res.headers}


def test_all_referenced_build_assets_are_served(api: Asgi):
    html = api.get("/ui/").text
    refs = sorted(set(_REF_RE.findall(html)))
    assert len(refs) >= 6, f"index.html 引用资源过少: {refs}"
    for ref in refs:
        res = api.get(ref)
        assert res.status_code == 200, f"{ref} → HTTP {res.status_code}"
        assert res.content, f"{ref} 是空文件"
        if ref.endswith(".js"):
            assert "javascript" in res.headers["content-type"]
        elif ref.endswith(".css"):
            assert "css" in res.headers["content-type"]
    # 不能残留根绝对路径（重写漏一个就白屏）
    assert not re.search(r'(?:src|href)="/(?:assets|static)/', html), "index.html 还有根绝对路径"


def test_spa_deep_link_falls_back_to_index(api: Asgi):
    for path in ("/ui/projects/abc", "/ui/settings/profile"):
        res = api.get(path)
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("text/html")
        assert "<title>MoeFlow</title>" in res.text


def test_ui_cannot_escape_static_web_dir(api: Asgi):
    # ../ 穿越：route 的 path convertor 会解出 `../../app.db`；必须拿不到库文件
    # （带扩展名的路径一律 404 —— 既挡住穿越，也不把 HTML 当 JS/DB 返回）
    res = api.get("/ui/..%2f..%2f..%2fapp.db")
    assert res.status_code == 404
    assert res.json()["code"] == "WEB_ASSET_NOT_FOUND"
    assert b"SQLite" not in res.content


def test_missing_asset_is_404_not_html(api: Asgi):
    """少一个 chunk 必须 404：不能静默回 index.html（否则浏览器会把 HTML 当 JS 执行）。"""
    res = api.get("/ui/assets/does-not-exist-abc123.js")
    assert res.status_code == 404
    assert res.json()["code"] == "WEB_ASSET_NOT_FOUND"


def test_health_reports_frontend_install(api: Asgi):
    body = api.get(f"{API}/health").json()
    assert body["frontend"]["p0_index"] is True
    assert body["frontend"]["frontend_v2_installed"] is True
    assert body["frontend"]["frontend_v2_path"] == "/ui"


def test_ui_and_local_api_are_same_origin(api: Asgi):
    """零 CORS 的判据：页面与接口由**同一个 app** 提供，无需任何 CORS 头。"""
    page = api.get("/ui/")
    assert "access-control-allow-origin" not in {k.lower() for k in page.headers}
    health = api.get(f"{API}/health")
    assert "access-control-allow-origin" not in {k.lower() for k in health.headers}
