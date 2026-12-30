# -*- coding: utf-8 -*-
"""task-53：导出浏览「混合（实验）」涂白后端测试。

- 契约：只有 export_options.previewAlgorithm='hybrid'（或 preview_algorithm=hybrid）才走 hybrid；
  缺省/ safe 保持原 Safe 行为；autoWhiten=false 仍 none；未知 previewAlgorithm → 422。
- 隔离：hybrid 用独立缓存根 `cache/export_browser/whiten-hybrid/<key>` 与独立版本/key；
  Safe 预计算/PSD 导出不读 hybrid 缓存；PSD 导出即使 export_options 带 previewAlgorithm='hybrid' 也忽略。
- 真实页（POC 样本存在才跑）：0010 与 task-50 POC 逐像素一致；0015 与 R19 hybrid-v2 重新生成的
  golden（`*_hybrid_r19.png` + `r19_golden.json`；B+ 防误涂 / A+ 抗描边生长 / 去重 13→12 层）一致。
"""
from __future__ import annotations

import asyncio
import io
import json
import socket
import zipfile
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageChops, ImageDraw

from moeflow_client import psd_export
from moeflow_client.api import export_browser
from moeflow_client.app import create_app

V1 = "/local/v1"
RD = Path(r"C:\msr\_ui_simplify\whiten_hybrid_rd")


class Api:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, **kwargs)

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", V1 + path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", V1 + path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", V1 + path, **kwargs)

    def delete(self, path: str, **kwargs) -> httpx.Response:
        return self.request("DELETE", V1 + path, **kwargs)


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    real_connect = socket.socket.connect
    real_create = socket.create_connection

    def guarded_connect(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else str(address)
        if host in {"127.0.0.1", "::1", "localhost", ""} or str(host).startswith("127."):
            return real_connect(self, address, *args, **kwargs)
        raise AssertionError(f"测试禁止外部网络: connect({address!r})")

    def guarded_create(address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else str(address)
        if host in {"127.0.0.1", "::1", "localhost", ""} or str(host).startswith("127."):
            return real_create(address, *args, **kwargs)
        raise AssertionError(f"测试禁止外部网络: create_connection({address!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create)


@pytest.fixture
def app(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "ws")
    yield app
    app.state.db.close()


@pytest.fixture
def api(app) -> Api:
    return Api(app)


def make_hybrid_bubble_png(width: int = 900, height: int = 700) -> bytes:
    """白底 + 小椭圆气泡（面积约 7.5% 页，B 正常域接受）+ 气泡内字形。"""
    img = Image.new("RGB", (width, height), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    cx, cy, rx, ry, thick = 450, 350, 150, 100, 6
    dr.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], outline=(0, 0, 0), width=thick)
    for gx, gy, gw, gh in [(410, 310, 26, 34), (410, 350, 26, 10), (410, 366, 26, 10), (450, 310, 26, 34), (450, 350, 26, 10), (450, 366, 26, 10)]:
        dr.rectangle([gx, gy, gx + gw - 1, gy + gh - 1], fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


HYBRID_BOX = [0.42, 0.40, 0.58, 0.40, 0.58, 0.62, 0.42, 0.62]


def export_options(**kw):
    opts = {
        "autoWhiten": True, "autoWhitenGroups": "框内", "whitenAlgorithm": "bubble", "whitenFill": "bubble",
        "whitenLayerMode": "singleGroup", "overlayTolerance": 16, "whitenContract": 2, "whitenSeedPad": 4,
        "ppi": 0, "rasterText": True,
    }
    opts.update(kw)
    return opts


def require_node(app) -> None:
    try:
        psd_export.resolve_psd_env(data_dir=app.state.storage.root)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"本机无 Node/psd-studio，跳过真实预计算/导出集成：{exc}")


def make_project(api: Api, *, image: bytes | None = None, boxes: list[dict] | None = None) -> dict:
    res = api.post("/user/projects", json={"name": "导出浏览混合涂白测试", "intro": "", "source_language": "ja", "target_languages": ["zh-CN"]})
    assert res.status_code == 201, res.text
    pid = res.json()["id"]
    img_bytes = image or make_hybrid_bubble_png()
    is_jpg = img_bytes[:2] == b"\xff\xd8"
    res = api.post(
        f"/projects/{pid}/files",
        files={"file": ("hybrid.jpg" if is_jpg else "hybrid.png", img_bytes, "image/jpeg" if is_jpg else "image/png")},
    )
    assert res.status_code == 200, res.text
    fid = res.json()["id"]
    blist = boxes if boxes is not None else [{"rank": 0, "vertices": HYBRID_BOX, "content": "テスト", "position_type": 1}]
    res = api.put(f"/workspace/files/{fid}/boxes", json={"boxes": blist})
    assert res.status_code == 200, res.text
    boxes_resp = api.get(f"/workspace/files/{fid}/boxes").json()["boxes"]
    for box in boxes_resp:
        res = api.post(f"/sources/{box['slid']}/translations", json={"content": "测试译文", "target_id": "zh-CN"})
        assert res.status_code == 200, res.text
    return {"pid": pid, "fid": fid, "boxes": boxes_resp}


def hybrid_root(app) -> Path:
    return app.state.storage.root / "cache" / "export_browser" / "whiten-hybrid"


def safe_root(app) -> Path:
    return app.state.storage.root / "cache" / "export_browser" / "whiten"


def test_hybrid_off_validation_and_defaults(api: Api, app):
    fx = make_project(api)
    pid, fid = fx["pid"], fx["fid"]
    # 显式 autoWhiten=false（即使 previewAlgorithm=hybrid）→ none，不建缓存
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": {"autoWhiten": False, "previewAlgorithm": "hybrid"}})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "none" and d["enabled"] is False and d["key"] is None and d["cache_hit"] is False
    assert d["preview_algorithm"] == "hybrid"
    assert not hybrid_root(app).exists() and not safe_root(app).exists()
    # autoWhiten=false 的 status
    r = api.post("/export-browser/whiten/status", json={"project_id": pid, "file_id": fid, "export_options": {"autoWhiten": False, "previewAlgorithm": "hybrid"}})
    assert r.status_code == 200 and r.json()["status"] == "none" and r.json()["preview_algorithm"] == "hybrid"
    # 未知 previewAlgorithm → 422（只影响 export-browser；不影响 PSD normalize）
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": {"autoWhiten": True, "previewAlgorithm": "magic"}})
    assert r.status_code == 422 and "previewAlgorithm" in r.text
    # GET status 无 options + preview_algorithm=hybrid → none（不误读 Safe 缓存）
    r = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid, "preview_algorithm": "hybrid"})
    assert r.status_code == 200
    gd = r.json()
    assert gd["status"] == "none" and gd["preview_algorithm"] == "hybrid" and gd["settings_known"] is False
    # 默认（无 preview）仍 safe；不存在 → none
    r = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid})
    assert r.status_code == 200 and r.json()["status"] == "none" and r.json()["preview_algorithm"] == "safe"


def test_round23_hybrid_export_setting_selects_hybrid_preview_and_safe_fallback(api: Api, app):
    """Round23：导出设置 whitenAlgorithm=hybrid 时，导出浏览预览自动走 hybrid；
    若显式要求 safe，则仅预览回退 bubble（不把非法 hybrid 交给 Safe 引擎）。"""
    assert export_browser._preview_algorithm({"whitenAlgorithm": "hybrid"}, None) == "hybrid"
    assert export_browser._preview_algorithm({"whiten_algorithm": "hybrid"}, "") == "hybrid"
    assert export_browser._preview_algorithm({"whitenAlgorithm": "bubble"}, None) == "safe"
    # 显式 preview safe 仍优先；但预览用 export options 需把 hybrid 算法降为 bubble
    assert export_browser._preview_algorithm({"whitenAlgorithm": "hybrid"}, "safe") == "safe"
    safe_opts = export_browser._effective_export_options(
        {"autoWhiten": True, "whitenAlgorithm": "hybrid"}, "safe"
    )
    assert safe_opts is not None and safe_opts["whitenAlgorithm"] == "bubble"
    hyg_opts = export_browser._effective_export_options(
        {"whitenAlgorithm": "hybrid"}, "hybrid"
    )
    assert hyg_opts is not None and hyg_opts["autoWhiten"] is True
    # HTTP 层：autoWhiten=false 时不会调用 Node，可直接验证 inferred preview_algorithm
    fx = make_project(api)
    r = api.post(
        "/export-browser/whiten/page",
        json={
            "project_id": fx["pid"],
            "file_id": fx["fid"],
            "export_options": {"autoWhiten": False, "whitenAlgorithm": "hybrid"},
        },
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["preview_algorithm"] == "hybrid" and d["status"] == "none" and d["enabled"] is False


def test_hybrid_page_status_overlay_layers_delete(api: Api, app):
    require_node(app)
    fx = make_project(api)
    pid, fid = fx["pid"], fx["fid"]
    opts = export_options(previewAlgorithm="hybrid")
    # 1) 预计算（hybrid 专属缓存根）
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": opts})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True and d["status"] == "ready" and d["enabled"] is True and d["cache_hit"] is False
    assert d["preview_algorithm"] == "hybrid" and d["previewAlgorithm"] == "hybrid"
    key = d["key"]
    assert key and len(key) == 64
    assert d["layers_count"] == 1 and d["manifest"]["key"] == key
    assert d["manifest"]["previewAlgorithm"] == "hybrid"
    assert d["manifest"]["algorithmVersion"] == "whiten-hybrid-v3"
    assert d["manifest"]["cacheVersion"] == "whiten-hybrid-cache-v1"
    assert d["manifest"]["whiten"]["previewAlgorithm"] == "hybrid"
    assert d["overlay_url"].startswith("/local/v1/export-browser/whiten/overlay?")
    box = d["boxes"][0]
    for k in ("slid", "rank", "algorithm", "fallback", "coverage", "maskPx", "bbox", "warnings", "reason", "experimentKind", "hybridKind", "previewAlgorithm", "fill", "layer", "inkPx", "inkRemovedPx", "residualInkPx"):
        assert k in box, k
    assert box["algorithm"] == "hybrid-b" and box["hybridKind"] == "b" and box["experimentKind"] == "hybrid-b"
    assert box["coverage"] >= 0.9 and box["maskPx"] > 500
    assert box["slid"] == fx["boxes"][0]["slid"] and box["rank"] == 0
    assert box["layer"] == d["manifest"]["layers"][0]["path"]
    assert d["manifest"]["layers"][0]["algorithm"] == "hybrid-b"
    assert d["manifest"]["partial"] is False
    cdir = hybrid_root(app) / key
    assert (cdir / "manifest.json").is_file() and (cdir / "overlay.png").is_file()
    assert (cdir / d["manifest"]["layers"][0]["path"]).is_file()
    assert not (safe_root(app) / key).exists(), "hybrid key 不应写入 Safe 缓存根"
    # R27：hybrid status/page 的 layer_urls / boxes 字段足够构建方法层；layer 端点可按 key（±preview_algorithm）取层
    layer_path = d["manifest"]["layers"][0]["path"]
    assert set(d["layer_urls"]) == {layer_path}
    layer_url = d["layer_urls"][layer_path]
    assert f"key={key}" in layer_url and "preview_algorithm=hybrid" in layer_url
    assert box["layer"] == layer_path and box["bbox"] and box["hybridKind"] == "b"
    assert box["layer_category"] == "bubble"
    r = api.get(layer_url.replace(V1, "", 1))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("image/png")
    assert r.content == (cdir / layer_path).read_bytes()
    assert r.headers.get("x-whiten-layer-source") == "hybrid"
    assert r.headers.get("x-whiten-cache-key") == key
    # 不带 preview_algorithm=hybrid 的兜底 URL 同样按 hybrid key 命中
    r = api.get("/export-browser/whiten/layer", params={"project_id": pid, "file_id": fid, "key": key, "path": layer_path})
    assert r.status_code == 200 and r.content == (cdir / layer_path).read_bytes()
    assert r.headers.get("x-whiten-layer-source") == "hybrid"
    # 2) overlay → PNG；alpha>0 像素 = layer mask
    r = api.get(d["overlay_url"].replace(V1, "", 1))
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/png")
    assert r.headers.get("x-whiten-preview-algorithm") == "hybrid"
    assert r.content == (cdir / "overlay.png").read_bytes()
    ov = Image.open(io.BytesIO(r.content)).convert("RGBA")
    alpha = ov.getchannel("A")
    assert alpha.getbbox() is not None and alpha.getextrema() == (0, 255)
    # 3) 命中 / status / GET 无 options（hybrid hint）
    r2 = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": opts})
    d2 = r2.json()
    assert r2.status_code == 200 and d2["status"] == "ready" and d2["cache_hit"] is True and d2["key"] == key
    r = api.post("/export-browser/whiten/status", json={"project_id": pid, "file_id": fid, "export_options": opts})
    sd = r.json()
    assert r.status_code == 200 and sd["status"] == "ready" and sd["cache_hit"] is True and sd["settings_known"] is True
    assert sd["preview_algorithm"] == "hybrid" and sd["key"] == key
    r = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid, "preview_algorithm": "hybrid"})
    gd = r.json()
    assert r.status_code == 200 and gd["status"] == "ready" and gd["key"] == key and gd["settings_known"] is False
    # 默认 Safe 模式看不到 hybrid 缓存
    r = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid})
    assert r.status_code == 200 and r.json()["status"] == "none" and r.json()["preview_algorithm"] == "safe"
    # 4) 设置变化（effPpi 进 hybrid key）→ stale
    r = api.post("/export-browser/whiten/status", json={"project_id": pid, "file_id": fid, "export_options": export_options(previewAlgorithm="hybrid", ppi=144)})
    st = r.json()
    assert r.status_code == 200 and st["status"] == "stale" and st["cache_hit"] is False
    assert st["key"] != key and st["latest_key"] == key and st["manifest"]["key"] == key
    # 5) hybrid 缺省 autoWhiten → 视为 true（只给 previewAlgorithm 也能预计算）
    fx2 = make_project(api)
    r = api.post("/export-browser/whiten/page", json={"project_id": fx2["pid"], "file_id": fx2["fid"], "export_options": {"previewAlgorithm": "hybrid"}})
    assert r.status_code == 200, r.text
    hd = r.json()
    assert hd["status"] == "ready" and hd["cache_hit"] is False and hd["preview_algorithm"] == "hybrid"
    assert hd["layers_count"] == 1 and hd["boxes"][0]["algorithm"] == "hybrid-b"
    # 5b) 顶层 preview_algorithm=hybrid（不带 export_options）同样按 hybrid 预览，autoWhiten 缺省 true
    fx3 = make_project(api)
    r = api.post("/export-browser/whiten/page", json={"project_id": fx3["pid"], "file_id": fx3["fid"], "preview_algorithm": "hybrid"})
    assert r.status_code == 200, r.text
    td = r.json()
    assert td["status"] == "ready" and td["preview_algorithm"] == "hybrid" and td["layers_count"] == 1
    assert td["boxes"][0]["algorithm"] == "hybrid-b"
    # 6) 清除该页：默认同时清 Safe+hybrid；再查 404 / none
    r = api.delete("/export-browser/whiten", params={"project_id": pid, "file_id": fid})
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["cleared_entries"] >= 1
    assert not (cdir / "manifest.json").exists()
    r = api.get("/export-browser/whiten/overlay", params={"project_id": pid, "file_id": fid, "key": key})
    assert r.status_code == 404
    r = api.post("/export-browser/whiten/status", json={"project_id": pid, "file_id": fid, "export_options": opts})
    assert r.status_code == 200 and r.json()["status"] == "none"
    # 7) POST /whiten/clear（按 preview_algorithm=hybrid 只清 hybrid）
    api.post("/export-browser/whiten/page", json={"project_id": fx2["pid"], "file_id": fx2["fid"], "export_options": {"previewAlgorithm": "hybrid"}})
    r = api.post("/export-browser/whiten/clear", params={"preview_algorithm": "hybrid"}, json={"project_id": fx2["pid"], "file_id": fx2["fid"]})
    assert r.status_code == 200 and r.json()["cleared_entries"] >= 1
    assert not hybrid_root(app).joinpath(hd["key"]).exists() or not (hybrid_root(app) / hd["key"] / "manifest.json").exists()


def test_hybrid_and_safe_cache_isolated_psd_export_unchanged(api: Api, app):
    require_node(app)
    fx = make_project(api)
    pid, fid = fx["pid"], fx["fid"]
    # hybrid 预计算
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": export_options(previewAlgorithm="hybrid")})
    assert r.status_code == 200, r.text
    hd = r.json()
    hkey = hd["key"]
    # Safe（无 previewAlgorithm）预计算 → 不同 key、不同缓存根
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": export_options()})
    assert r.status_code == 200, r.text
    sd = r.json()
    skey = sd["key"]
    assert sd["preview_algorithm"] == "safe"
    assert skey != hkey
    assert (safe_root(app) / skey / "manifest.json").is_file()
    assert (hybrid_root(app) / hkey / "manifest.json").is_file()
    assert sd["manifest"]["algorithmVersion"] != hd["manifest"]["algorithmVersion"]
    assert sd["boxes"][0]["algorithm"] in ("bubble", "text")
    assert hd["boxes"][0]["algorithm"].startswith("hybrid-")
    # 默认 status（无 options）读 Safe 根
    r = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid})
    gd = r.json()
    assert gd["status"] == "ready" and gd["key"] == skey and gd["preview_algorithm"] == "safe"
    # hybrid status 读 hybrid 根
    r = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid, "preview_algorithm": "hybrid"})
    assert r.json()["status"] == "ready" and r.json()["key"] == hkey
    # PSD 导出：即使 export_options 里带 previewAlgorithm='hybrid'，也走 Safe（忽略该字段），命中 Safe 缓存
    opts_hybrid = export_options(previewAlgorithm="hybrid")
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": opts_hybrid})
    assert r.status_code == 200, r.text
    out = r.json()[0]
    z = zipfile.ZipFile(io.BytesIO(api.get(out["link"].replace(V1, "", 1)).content))
    m = json.loads(z.read("manifest.json"))
    assert "previewAlgorithm" not in m.get("options", {})
    assert m["whitenCache"]["hits"] == 1 and m["whitenCache"]["misses"] == 0
    page = m["pages"][0]
    assert page["whitenCacheHit"] is True and page["whitenCacheKey"] == skey
    # R25：Safe 版本由核心 bump（如 whiten-v2-safe.5）；只校验 Safe 版本族，不写死补丁号
    assert page["overlay"]["version"].startswith("whiten-v2-safe."), page["overlay"]["version"]
    algos = [l.get("algorithm") for l in page["overlay"]["layers"]]
    assert algos and all(a in ("bubble", "text") for a in algos)
    # Safe 缓存仍在；hybrid 缓存没被 PSD 导出改写
    assert (safe_root(app) / skey / "manifest.json").is_file()
    assert (hybrid_root(app) / hkey / "manifest.json").is_file()


def test_r27_mixed_compose_with_real_safe_and_hybrid_caches(api: Api, app):
    """R27：真实 psd-studio 生成的 Safe + hybrid 缓存可按逐层 key 混合 compose（含 hybrid 层 URL）。"""
    require_node(app)
    fx = make_project(api)
    pid, fid = fx["pid"], fx["fid"]
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": export_options(previewAlgorithm="hybrid")})
    assert r.status_code == 200, r.text
    hd = r.json()
    hkey = hd["key"]
    assert hd["status"] == "ready" and hd["preview_algorithm"] == "hybrid"
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": export_options()})
    assert r.status_code == 200, r.text
    sd = r.json()
    skey = sd["key"]
    assert sd["status"] == "ready" and sd["preview_algorithm"] == "safe"
    assert skey != hkey
    hbox = next(b for b in hd["boxes"] if b.get("layer"))
    sbox = next(b for b in sd["boxes"] if b.get("layer"))
    # hybrid 层 URL（带/不带 preview_algorithm）都能取到对应 PNG
    hlayer_url = hd["layer_urls"][hbox["layer"]]
    r = api.get(hlayer_url.replace(V1, "", 1))
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/png")
    assert r.headers.get("x-whiten-layer-source") == "hybrid"
    r = api.get("/export-browser/whiten/layer", params={"project_id": pid, "file_id": fid, "key": hkey, "path": hbox["layer"]})
    assert r.status_code == 200 and r.headers.get("x-whiten-layer-source") == "hybrid"

    # 同请求混合 Safe + hybrid（两层都来自真实缓存，路径可同为 layers/01.png）
    layers = [
        {"id": f"safe:{sbox['label_key']}", "source": "safe", "path": sbox["layer"], "key": skey},
        {"id": f"hybrid:{hbox['label_key']}", "source": "hybrid", "path": hbox["layer"], "key": hkey},
    ]
    r = api.post("/export-browser/whiten/compose", json={"project_id": pid, "file_id": fid, "key": skey, "layers": layers})
    assert r.status_code == 200, r.text
    img = Image.open(io.BytesIO(r.content))
    assert img.mode == "RGBA" and img.size == (900, 700)
    assert img.getchannel("A").getbbox() is not None
    assert r.headers["x-whiten-compose-layers"] == "2"
    # 反过来（顶层 key = hybrid key）同样可解析 Safe 逐层 key + hybrid 逐层 key
    r = api.post("/export-browser/whiten/compose", json={"project_id": pid, "file_id": fid, "key": hkey, "layers": list(reversed(layers))})
    assert r.status_code == 200, r.text
    assert Image.open(io.BytesIO(r.content)).size == (900, 700)


def test_r25_hybrid_preview_ignores_texture_auto(api: Api, app):
    """R25：hybrid 预览忽略 Safe-only 的 whitenTextureAuto（不进 key、不在响应 whiten 中注入）。"""
    require_node(app)
    fx = make_project(api)
    pid, fid = fx["pid"], fx["fid"]
    r1 = api.post(
        "/export-browser/whiten/page",
        json={"project_id": pid, "file_id": fid, "export_options": export_options(previewAlgorithm="hybrid")},
    )
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    r2 = api.post(
        "/export-browser/whiten/page",
        json={
            "project_id": pid,
            "file_id": fid,
            "export_options": export_options(previewAlgorithm="hybrid", whitenTextureAuto=False),
        },
    )
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["key"] == d1["key"], "hybrid cache key 不应包含 Safe-only 的 whitenTextureAuto"
    assert d2["cache_hit"] is True
    assert d2["preview_algorithm"] == "hybrid"
    # hybrid manifest.whiten 仅 {previewAlgorithm, algorithm, range}；不注入 textureAuto/solidBg
    for d in (d1, d2):
        assert "textureAuto" not in d["whiten"] and "solidBg" not in d["whiten"]
        assert "textureAuto" not in d["manifest"]["whiten"] and "solidBg" not in d["manifest"]["whiten"]


def test_round38_psd_export_with_hybrid_whiten_algorithm_builds_per_box_layers(api: Api, app):
    """Round23/Round38：导出设置 whitenAlgorithm=hybrid → PSD 实际导出为逐框独立涂白层
    （每个接受框一层：整泡 hybrid-b 或仅文字 hybrid-a/n，不跨框合并、不生成空占位层），且不破坏 Safe 缓存路径。"""
    require_node(app)
    fx = make_project(api)
    pid = fx["pid"]
    opts = export_options(whitenAlgorithm="hybrid")
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": opts})
    assert r.status_code == 200, r.text
    out = r.json()[0]
    assert out["status"] == 4, out
    z = zipfile.ZipFile(io.BytesIO(api.get(out["link"].replace(V1, "", 1)).content))
    m = json.loads(z.read("manifest.json"))
    assert m["options"].get("whitenAlgorithm") == "hybrid"
    page = m["pages"][0]
    ov = page["overlay"]
    assert ov["algorithm"] == "hybrid" and ov["engine"] == "hybrid"
    assert ov["previewAlgorithm"] == "hybrid" and ov["version"] == "whiten-hybrid-v3"
    # 样本只有 1 个框（B+ 接受整泡）→ 只写 1 个整泡层；旧行为会额外写一个空的仅文字占位层
    assert ov["whitenLayerCount"] == 1
    assert ov["layerMode"] == "singleGroup"
    assert ov["layerStructure"] == "singleGroupByBox"
    expected_names = ["涂白·整泡（hybrid-b）"]
    assert ov["layerNames"] == expected_names
    assert [layer["name"] for layer in ov["layers"]] == expected_names
    assert [layer["kind"] for layer in ov["layers"]] == ["b"]
    assert ov["acceptedBoxes"] >= 1
    # 逐框层诊断：每层来自单个框（sourceLayers=1）、非空、带稳定 id/boxId
    assert ov["layers"][0]["empty"] is False and ov["layers"][0]["maskPx"] > 0
    assert ov["layers"][0]["sourceLayers"] == 1
    assert ov["layers"][0]["id"].startswith("hybrid:")
    assert ov["layers"][0]["boxId"] == "#01"
    assert ov["layerBoxGroups"] == [
        {
            "id": "#01",
            "index": ov["layers"][0]["index"],
            "group": ov["layers"][0]["group"],
            "layerCount": 1,
            "layerNames": expected_names,
            "layerIds": [ov["layers"][0]["id"]],
        }
    ]
    assert "涂白·仅文字（hybrid-a/n）" not in ov["layerNames"]
    assert any(b["algorithm"] == "hybrid-b" for b in ov["boxes"])
    # 输出 PSD 真实存在（8BPS）
    psd_names = sorted(n for n in z.namelist() if n.startswith("PSD/") and n.endswith(".psd"))
    assert len(psd_names) == 1, z.namelist()
    assert z.read(psd_names[0])[:4] == b"8BPS"
    # hybrid 不读写 Safe 缓存
    assert page.get("whitenCacheHit") is None


#: R19：hybrid 升级到 whiten-hybrid-v2（B+ 防误涂守卫 / A+ 抗描边生长收紧 / 重复层去重）。
#: 0010 仍与 task-50 POC 逐像素一致（旧 golden 保留）；0015 的旧 POC 是 R19 前快照：
#: B 层 mask 不变，差异只在 A+（#0/#6/#7 残灰更少）与 #11/#12 重复去重（13→12 层）→
#: 使用 make_r19_golden.py 重新生成的 v2 golden 与 r19_golden.json 作逐像素/接受数回归。
R19_HYBRID_V2_GOLDEN = {"oniichan_0015"}


@pytest.mark.parametrize("key", ["oniichan_0010", "oniichan_0015"])
def test_real_page_hybrid_api_matches_poc(api: Api, app, key: str):
    """真实页（task-50 POC 样本）经 API 预计算：
    - 0010：overlay mask / 合成页与 task-50 POC 逐像素一致；
    - 0015：与 R19 hybrid-v2 重新生成的 golden（*_hybrid_r19.png + r19_golden.json）逐像素一致。
    """
    require_node(app)
    manifest_path = RD / "manifest.json"
    if not manifest_path.is_file():
        pytest.skip(f"缺少 POC 样本清单：{manifest_path}")
    man = json.loads(manifest_path.read_text(encoding="utf-8"))
    page = (man.get("pages") or {}).get(key)
    if not page or not Path(page["image"]).is_file():
        pytest.skip(f"缺少 POC 真实页：{key}")
    srcs = page["sources"]
    boxes = []
    for s in srcs:
        b = {"rank": int(s["rank"]), "vertices": s["vertices"], "content": str(s.get("content") or ""), "position_type": int(s.get("position_type") or 1)}
        boxes.append(b)
    img_bytes = Path(page["image"]).read_bytes()
    fx = make_project(api, image=img_bytes, boxes=boxes)
    pid, fid = fx["pid"], fx["fid"]
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": {"previewAlgorithm": "hybrid", "autoWhiten": True}})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "ready" and d["preview_algorithm"] == "hybrid"
    ov_bytes = api.get(d["overlay_url"].replace(V1, "", 1)).content
    ov = Image.open(io.BytesIO(ov_bytes)).convert("RGBA")
    golden_suffix = "_hybrid_r19" if key in R19_HYBRID_V2_GOLDEN else "_hybrid"
    poc_mask = Image.open(RD / "out" / "masks" / f"{key}{golden_suffix}.png").convert("L")
    assert ov.size == poc_mask.size
    # 1) mask 一致：overlay alpha>0 ⇔ POC mask>127
    a = ov.getchannel("A").point(lambda v: 255 if v > 0 else 0)
    p = poc_mask.point(lambda v: 255 if v > 127 else 0)
    assert ImageChops.difference(a, p).getbbox() is None, f"{key}: overlay mask 与 POC 不一致"
    # 2) 合成页一致：原图 + overlay 合成 == POC hybrid page
    orig = Image.open(RD / "out" / "pages" / f"{key}_orig.png").convert("RGBA")
    comp = Image.alpha_composite(orig, ov).convert("RGB")
    poc_page = Image.open(RD / "out" / "pages" / f"{key}{golden_suffix}.png").convert("RGB")
    assert ImageChops.difference(comp, poc_page).getbbox() is None, f"{key}: overlay+原图 与 POC 合成页不一致"
    # 3) manifest/layers/boxes 结构
    man_api = d["manifest"]
    assert man_api["previewAlgorithm"] == "hybrid" and len(man_api["layers"]) == d["layers_count"]
    assert len(man_api["boxes"]) == len(srcs)
    accepted = [b for b in man_api["boxes"] if b["algorithm"] != "skip"]
    assert len(accepted) == d["layers_count"]
    assert all(b["algorithm"] in ("hybrid-b", "hybrid-a", "hybrid-n") for b in accepted)
    # R27 §1.1：hybrid-b → bubble；hybrid-a/hybrid-n → text（仅 hybrid 响应覆盖，Safe 映射不变）
    for b in accepted:
        expected_category = "text" if b["algorithm"] in ("hybrid-a", "hybrid-n") else "bubble"
        assert b["layer_category"] == expected_category, (b["algorithm"], b["layer_category"])
    assert all(b["layer"] and b["bbox"] for b in accepted)
    # 接受数一致：0010 用 task-50 POC analysis；0015 用 R19 v2 golden（去重后 12，旧 POC 13）
    if key in R19_HYBRID_V2_GOLDEN:
        golden_path = RD / "r19_golden.json"
        if not golden_path.is_file():
            pytest.skip(f"缺少 R19 v2 golden：{golden_path}（先跑 make_r19_golden.py）")
        golden = json.loads(golden_path.read_text(encoding="utf-8"))["pages"][key]
        assert man_api["algorithmVersion"] == golden["algorithmVersion"] == "whiten-hybrid-v3"
        # 逐算法计数也按 v2 golden 校验（9×hybrid-b、3×hybrid-a、1×skip/dedupe）
        counts: dict[str, int] = {}
        for b in man_api["boxes"]:
            counts[b["algorithm"]] = counts.get(b["algorithm"], 0) + 1
        assert counts == golden["algoCounts"], f"{key}: 算法计数 API={counts} golden={golden['algoCounts']}"
        expected_accepted = golden["accepted"]
    else:
        analysis = json.loads((RD / "analysis.json").read_text(encoding="utf-8"))
        row = next(p for p in analysis["pages"] if p["key"] == key)
        expected_accepted = row["hybrid"]["accepted"]
    assert len(accepted) == expected_accepted, f"{key}: 接受数期望={expected_accepted} API={len(accepted)}"
    assert d["cache_hit"] is False
    r2 = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": {"previewAlgorithm": "hybrid", "autoWhiten": True}})
    assert r2.json()["cache_hit"] is True and r2.json()["key"] == d["key"]
