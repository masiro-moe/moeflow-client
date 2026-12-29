# -*- coding: utf-8 -*-
"""task-313：导出浏览后端（涂白预计算缓存 API + 导出复用）测试。

- 快速契约：autoWhiten=false → none/enabled:false/key:null（不调 Node、不建缓存）；参数/不存在校验。
- 真实 Node（本机有 psd-studio + node 才跑）：合成气泡 PNG → POST page 预计算 → status/overlay/DELETE/
  stale/force；manifest boxes 字段；导出 PSD 命中缓存（manifest whitenCache/whitenCacheHit/whitenMs），
  缓存命中 vs 删除缓存后重算的 PSD 逐字节一致。
- 缓存 key/manifest/原子写/损坏由 psd-studio tests/whiten-cache.test.mjs 覆盖；这里验证 HTTP/FS 集成。
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import zipfile
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageDraw

from moeflow_client import psd_export
from moeflow_client.api import export_browser
from moeflow_client.app import create_app

V1 = "/local/v1"
MISSING_PID = "p_01MAW86M6X7YARNJF3X0JDWN3R"
MISSING_FID = "f_01MAW86M6X7YARNJF3X0JDWN3R"
#: R25：Round25 涂白 POC 合成网点/半透明素材目录（不存在时相关测试 skip）
TONE_SYNTH = Path(os.environ.get("MOEFLOW_WHITEN_TONE_SYNTH_DIR", str(Path(__file__).resolve().parent / "fixtures" / "whiten_edge_eval" / "synthetic")))
#: POC 探针使用的框 ROI（气泡内部；720×520 合成页）
TONE_ROI = [112 / 720, 160 / 520, 608 / 720, 160 / 520, 608 / 720, 360 / 520, 112 / 720, 360 / 520]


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


def make_bubble_png(width: int = 900, height: int = 700) -> bytes:
    """白底 + 黑椭圆气泡描边 + 气泡内旧字墨迹（900×700，气泡占 ~13% 页）。"""
    img = Image.new("RGB", (width, height), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    cx, cy, rx, ry, thick = width // 2, height // 2, 210, 140, 6
    dr.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], outline=(0, 0, 0), width=thick)
    for gx, gy, gw, gh in [(410, 310, 26, 34), (410, 350, 26, 10), (410, 366, 26, 10), (450, 310, 26, 34), (450, 350, 26, 10), (450, 366, 26, 10)]:
        dr.rectangle([gx, gy, gx + gw - 1, gy + gh - 1], fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


BUBBLE_BOX = [0.28, 0.28, 0.72, 0.28, 0.72, 0.72, 0.28, 0.72]
#: R25 追加：框外 label（白页空白区；autoOutside 会尝试但它未命中）
OUTSIDE_BOX = [0.02, 0.02, 0.10, 0.02, 0.10, 0.10, 0.02, 0.10]


def make_dark_panel_png() -> bytes:
    """task-51 P7 合成：900×520 白页 + 纯黑面板(4,4,4) + 6 个白色 H 形字（D1 目标）。"""
    width, height = 900, 520
    img = Image.new("RGB", (width, height), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    dr.rectangle([40, 100, 419, 419], fill=(4, 4, 4))
    for cx in (90, 145, 200, 255, 310, 365):
        for box in (
            (cx - 22, 236, cx - 12, 283),
            (cx + 12, 236, cx + 22, 283),
            (cx - 22, 255, cx + 22, 264),
        ):
            dr.rectangle(box, fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


DARK_BOX = [60 / 900, 120 / 520, 400 / 900, 120 / 520, 400 / 900, 400 / 520, 60 / 900, 400 / 520]


def make_dark_project(api: Api, *, position_type: int = 1) -> dict:
    res = api.post("/user/projects", json={"name": "导出浏览实验涂白测试", "intro": "", "source_language": "ja", "target_languages": ["zh-CN"]})
    assert res.status_code == 201, res.text
    pid = res.json()["id"]
    res = api.post(f"/projects/{pid}/files", files={"file": ("dark.png", make_dark_panel_png(), "image/png")})
    assert res.status_code == 200, res.text
    fid = res.json()["id"]
    res = api.put(f"/workspace/files/{fid}/boxes", json={"boxes": [{"rank": 0, "vertices": DARK_BOX, "content": "黒底白字", "position_type": position_type}]})
    assert res.status_code == 200, res.text
    slid = api.get(f"/workspace/files/{fid}/boxes").json()["boxes"][0]["slid"]
    res = api.post(f"/sources/{slid}/translations", json={"content": "黑底白字译文", "target_id": "zh-CN"})
    assert res.status_code == 200, res.text
    return {"pid": pid, "fid": fid, "slid": slid}


def make_gray_panel_png() -> bytes:
    """R25 平涂灰合成：900×520 白页 + 中深灰面板(70,70,70) + 6 个白色 H 形字（solid-bg-fill 目标）。"""
    width, height = 900, 520
    img = Image.new("RGB", (width, height), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    dr.rectangle([40, 100, 419, 419], fill=(70, 70, 70))
    for cx in (90, 145, 200, 255, 310, 365):
        for box in (
            (cx - 22, 236, cx - 12, 283),
            (cx + 12, 236, cx + 22, 283),
            (cx - 22, 255, cx + 22, 264),
        ):
            dr.rectangle(box, fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_gray_project(api: Api) -> dict:
    res = api.post("/user/projects", json={"name": "导出浏览灰底自动上色测试", "intro": "", "source_language": "ja", "target_languages": ["zh-CN"]})
    assert res.status_code == 201, res.text
    pid = res.json()["id"]
    res = api.post(f"/projects/{pid}/files", files={"file": ("gray.png", make_gray_panel_png(), "image/png")})
    assert res.status_code == 200, res.text
    fid = res.json()["id"]
    res = api.put(f"/workspace/files/{fid}/boxes", json={"boxes": [{"rank": 0, "vertices": DARK_BOX, "content": "灰底白字", "position_type": 1}]})
    assert res.status_code == 200, res.text
    slid = api.get(f"/workspace/files/{fid}/boxes").json()["boxes"][0]["slid"]
    res = api.post(f"/sources/{slid}/translations", json={"content": "灰底白字译文", "target_id": "zh-CN"})
    assert res.status_code == 200, res.text
    return {"pid": pid, "fid": fid, "slid": slid}


def make_project(api: Api, *, image: bytes | None = None, boxes: bool = True, outside_box: bool = False) -> dict:
    res = api.post("/user/projects", json={"name": "导出浏览测试", "intro": "", "source_language": "ja", "target_languages": ["zh-CN"]})
    assert res.status_code == 201, res.text
    pid = res.json()["id"]
    res = api.post(f"/projects/{pid}/files", files={"file": ("bubble.png", image or make_bubble_png(), "image/png")})
    assert res.status_code == 200, res.text
    fid = res.json()["id"]
    if boxes:
        box_items = [{"rank": 0, "vertices": BUBBLE_BOX, "content": "テスト", "position_type": 1}]
        if outside_box:
            box_items.append({"rank": 1, "vertices": OUTSIDE_BOX, "content": "框外注記", "position_type": 2})
        res = api.put(f"/workspace/files/{fid}/boxes", json={"boxes": box_items})
        assert res.status_code == 200, res.text
    # 译文（导出 PSD 需要）——通过 v1 接口加 translation；source 来自 boxes 响应
    boxes_resp = api.get(f"/workspace/files/{fid}/boxes").json()
    slid = boxes_resp["boxes"][0]["slid"]
    # v1 路由：POST /sources/{slid}/translations（与 test_psd_export 同款）
    res = api.post(f"/sources/{slid}/translations", json={"content": "测试译文", "target_id": "zh-CN"})
    assert res.status_code == 200, res.text
    if outside_box:
        outside_slid = next(b["slid"] for b in boxes_resp["boxes"] if b["position_type"] == 2)
        res = api.post(f"/sources/{outside_slid}/translations", json={"content": "框外注记译文", "target_id": "zh-CN"})
        assert res.status_code == 200, res.text
    return {"pid": pid, "fid": fid, "slid": slid}


def make_tone_project(api: Api, name: str = "synth_tone_blacktext") -> dict:
    """R25：用 POC 合成网点/半透明页建项目（框 = 探针 ROI；黑字）。"""
    res = api.post("/user/projects", json={"name": "导出浏览网点自动修复测试", "intro": "", "source_language": "ja", "target_languages": ["zh-CN"]})
    assert res.status_code == 201, res.text
    pid = res.json()["id"]
    image = (TONE_SYNTH / f"{name}.png").read_bytes()
    res = api.post(f"/projects/{pid}/files", files={"file": (f"{name}.png", image, "image/png")})
    assert res.status_code == 200, res.text
    fid = res.json()["id"]
    res = api.put(f"/workspace/files/{fid}/boxes", json={"boxes": [{"rank": 0, "vertices": TONE_ROI, "content": "網点の吹き出しテスト文字", "position_type": 1}]})
    assert res.status_code == 200, res.text
    slid = api.get(f"/workspace/files/{fid}/boxes").json()["boxes"][0]["slid"]
    res = api.post(f"/sources/{slid}/translations", json={"content": "网点测试译文", "target_id": "zh-CN"})
    assert res.status_code == 200, res.text
    return {"pid": pid, "fid": fid, "slid": slid}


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


def test_whiten_off_and_validation(api: Api, app):
    fx = make_project(api)
    pid, fid = fx["pid"], fx["fid"]
    cache_root = app.state.storage.root / "cache" / "export_browser" / "whiten"
    # autoWhiten=false（默认）：status/page 都返回 none/enabled=false/key=null，不建缓存
    r = api.post("/export-browser/whiten/status", json={"project_id": pid, "file_id": fid, "export_options": {"autoWhiten": False}})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "none" and d["enabled"] is False and d["key"] is None and d["cache_hit"] is False
    assert d["overlay_url"] is None and d["manifest"] is None and d["layers_count"] == 0
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": {"autoWhiten": False}})
    assert r.status_code == 200 and r.json()["status"] == "none" and r.json()["enabled"] is False
    assert not cache_root.exists()
    # GET 无 export_options、无缓存 → none，不报错
    r = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid})
    assert r.status_code == 200 and r.json()["status"] == "none"
    # pid/fid 别名
    r = api.post("/export-browser/whiten/status", json={"pid": pid, "fid": fid, "export_options": {"autoWhiten": False}})
    assert r.status_code == 200 and r.json()["status"] == "none"
    # 不存在 / 不属于项目
    r = api.post("/export-browser/whiten/status", json={"project_id": MISSING_PID, "file_id": fid, "export_options": export_options()})
    assert r.status_code == 404
    r = api.post("/export-browser/whiten/status", json={"project_id": pid, "file_id": MISSING_FID, "export_options": export_options()})
    assert r.status_code == 404
    r = api.get("/export-browser/whiten/overlay", params={"project_id": pid, "file_id": fid, "key": "a" * 64})
    assert r.status_code == 404
    r = api.get("/export-browser/whiten/overlay", params={"project_id": pid, "file_id": fid, "key": "not-a-key"})
    assert r.status_code == 422
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": {"whitenAlgorithm": "box"}})
    assert r.status_code == 422
    r = api.post("/export-browser/whiten/status", json={"project_id": pid, "export_options": export_options()})
    assert r.status_code == 422
    # DELETE 无缓存 → 0；all=1 也不报错
    r = api.delete("/export-browser/whiten", params={"project_id": pid, "file_id": fid})
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["cleared_entries"] == 0
    r = api.delete("/export-browser/whiten", params={"all": 1})
    assert r.status_code == 200 and r.json()["ok"] is True
    # 空文件（不属于项目）：传别的项目 file 应 404
    r = api.delete("/export-browser/whiten", params={"project_id": MISSING_PID, "file_id": fid})
    assert r.status_code == 404


def test_r19_whiten_args_maps_solid_bg_and_experimental():
    """R19：_whiten_args 把 whitenSolidBg 写入 whiten.solidBg（默认 true），experimental 语义保留。"""
    opts, wargs = export_browser._whiten_args(None)
    assert opts["whitenSolidBg"] is True and opts["whitenExperimental"] is False
    assert wargs["autoWhiten"] is False
    assert wargs["whiten"]["solidBg"] is True
    assert wargs["whiten"]["experimental"] is False
    # 旧 payload（无 whitenSolidBg，无 whitenExperimental）→ 新默认：纯色底开、实验关
    opts, wargs = export_browser._whiten_args({"autoWhiten": True})
    assert opts["whitenSolidBg"] is True
    assert wargs["whiten"]["solidBg"] is True
    assert wargs["whiten"]["experimental"] is False
    # 旧 whitenExperimental=true 继续开启新语义（网点/透明气泡）
    opts, wargs = export_browser._whiten_args({"autoWhiten": True, "whitenExperimental": True})
    assert opts["whitenExperimental"] is True and opts["whitenSolidBg"] is True
    assert wargs["whiten"]["experimental"] is True and wargs["whiten"]["solidBg"] is True
    # 显式关闭纯色底；snake_case 别名同样识别
    opts, wargs = export_browser._whiten_args({"auto_whiten": True, "whiten_solid_bg": False})
    assert opts["whitenSolidBg"] is False
    assert wargs["whiten"]["solidBg"] is False


def test_r25_whiten_args_maps_texture_auto():
    """R25：_whiten_args 把 whitenTextureAuto 写入 whiten.textureAuto（默认 true；与 experimental 独立）。"""
    opts, wargs = export_browser._whiten_args(None)
    assert opts["whitenTextureAuto"] is True
    assert wargs["whiten"]["textureAuto"] is True
    assert wargs["whiten"]["experimental"] is False
    # 旧 payload（无 whitenTextureAuto）→ 新默认 true，experimental 仍关
    opts, wargs = export_browser._whiten_args({"autoWhiten": True})
    assert opts["whitenTextureAuto"] is True
    assert wargs["whiten"]["textureAuto"] is True
    assert wargs["whiten"]["experimental"] is False
    # 显式关闭 / snake_case / 别名 textureAuto
    opts, wargs = export_browser._whiten_args({"autoWhiten": True, "whitenTextureAuto": False})
    assert opts["whitenTextureAuto"] is False
    assert wargs["whiten"]["textureAuto"] is False
    opts, wargs = export_browser._whiten_args({"auto_whiten": True, "whiten_texture_auto": "off"})
    assert wargs["whiten"]["textureAuto"] is False
    opts, wargs = export_browser._whiten_args({"autoWhiten": True, "textureAuto": "false"})
    assert wargs["whiten"]["textureAuto"] is False
    # 旧 whitenExperimental=true 仍只开 pattern-bubble，不改变 textureAuto
    opts, wargs = export_browser._whiten_args({"autoWhiten": True, "whitenExperimental": True})
    assert wargs["whiten"]["experimental"] is True
    assert wargs["whiten"]["textureAuto"] is True
    # R25 追加：autoOutside（None=auto / 显式 false / 别名 autoOutside）
    opts, wargs = export_browser._whiten_args(None)
    assert wargs["whiten"]["autoOutside"] is None
    opts, wargs = export_browser._whiten_args({"autoWhiten": True})
    assert wargs["whiten"]["autoOutside"] is None
    opts, wargs = export_browser._whiten_args({"autoWhiten": True, "whitenAutoOutside": False})
    assert opts["whitenAutoOutside"] is False
    assert wargs["whiten"]["autoOutside"] is False
    opts, wargs = export_browser._whiten_args({"autoWhiten": True, "autoOutside": "on"})
    assert wargs["whiten"]["autoOutside"] is True


def test_r25_whiten_summary_backward_compat():
    """R25：响应顶层 whiten 透传 manifest.whiten；旧 Safe manifest 缺 textureAuto 时补默认 true（不改 manifest）。"""
    assert export_browser._whiten_summary(None) is None
    assert export_browser._whiten_summary({"whiten": None}) is None
    # 旧 Safe manifest（R25 前）→ 顶层摘要补 textureAuto=true，manifest 本身不被改写
    old_manifest = {"whiten": {"algorithm": "bubble", "fill": "bubble", "solidBg": True, "experimental": False}}
    summary = export_browser._whiten_summary(old_manifest)
    assert summary["textureAuto"] is True
    assert summary["solidBg"] is True and summary["experimental"] is False
    assert "textureAuto" not in old_manifest["whiten"]
    # 新 Safe manifest → 原样透传
    new_manifest = {"whiten": {"algorithm": "bubble", "solidBg": True, "experimental": False, "textureAuto": False}}
    assert export_browser._whiten_summary(new_manifest)["textureAuto"] is False
    # hybrid manifest（无 solidBg/experimental）→ 不注入 textureAuto
    hybrid_manifest = {"previewAlgorithm": "hybrid", "whiten": {"previewAlgorithm": "hybrid", "algorithm": "hybrid", "range": ["框内"]}}
    hybrid_summary = export_browser._whiten_summary(hybrid_manifest)
    assert hybrid_summary == hybrid_manifest["whiten"]
    assert "textureAuto" not in hybrid_summary


def test_r19_solid_bg_toggle_key_default_and_old_payload(api: Api, app):
    """R19：纯色底涂白默认开（D1 暗底白字不依赖 experimental）；切换开关进 key（stale→重算，不命中旧缓存）；
    显式 solidBg=false 回到旧行为；旧 payload 导出 manifest 记录默认生效值。"""
    require_node(app)
    fx = make_dark_project(api)
    pid, fid = fx["pid"], fx["fid"]
    opts_default = export_options()  # 旧 payload：无 whitenSolidBg / whitenExperimental
    # 1) 默认（solidBg=true）→ 暗底 D1 出白字层
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": opts_default})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "ready" and d["cache_hit"] is False and d["layers_count"] == 1, d
    assert d["manifest"]["whiten"]["solidBg"] is True
    assert d["manifest"]["whiten"]["experimental"] is False
    assert d["whiten"]["solidBg"] is True and d["whiten"]["experimental"] is False
    box = d["boxes"][0]
    assert box["experiment"] == "dark-bright-erase"
    assert box["textColor"] == "#FFFFFF"
    assert box["algorithm"] == "text"
    key_on = d["key"]
    # 2) 关闭 solidBg → 当前 key 不同 → stale（不命中默认 true 缓存）
    r = api.post("/export-browser/whiten/status", json={"project_id": pid, "file_id": fid, "export_options": export_options(whitenSolidBg=False)})
    sd = r.json()
    assert sd["status"] == "stale" and sd["cache_hit"] is False
    assert sd["key"] != key_on and sd["latest_key"] == key_on
    # 重算 → 新 key / 新 entry；无 D1 层（回到旧行为）
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": export_options(whitenSolidBg=False)})
    assert r.status_code == 200, r.text
    d_off = r.json()
    assert d_off["cache_hit"] is False and d_off["key"] != key_on
    assert d_off["manifest"]["whiten"]["solidBg"] is False
    assert d_off["layers_count"] == 0, "solidBg=false 且 experimental=false 时不应生成 D1 层"
    # 3) 显式打开 / 旧 payload 再次请求 → 命中默认 true 缓存（没有命中 false entry）
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": export_options(whitenSolidBg=True)})
    d_on = r.json()
    assert d_on["status"] == "ready" and d_on["cache_hit"] is True and d_on["key"] == key_on
    # 4) PSD 导出（旧 payload，未传 solidBg）：manifest 回写默认 whitenSolidBg=true；overlay 带 D1 白字
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": opts_default})
    assert r.status_code == 200, r.text
    out = r.json()[0]
    z = zipfile.ZipFile(io.BytesIO(api.get(out["link"].replace(V1, "", 1)).content))
    m = json.loads(z.read("manifest.json"))
    assert m["options"]["whitenSolidBg"] is True
    assert m["options"]["whitenExperimental"] is False
    page = m["pages"][0]
    assert page["whitenCacheHit"] is True and page["whitenCacheKey"] == key_on
    ov = page["overlay"]
    assert ov["solidBg"] is True and ov["experimental"] is False
    assert ov["layers"][0]["textColor"] == "#FFFFFF"


def test_r25_texture_auto_default_toggle_old_payload_and_cache(api: Api, app):
    """R25：whitenTextureAuto 默认 true；显式 false 进 key（stale→重算）；旧 payload 兼容；textColor 不被裁剪。"""
    require_node(app)
    fx = make_dark_project(api)
    pid, fid = fx["pid"], fx["fid"]
    opts_old = export_options()  # 旧 payload：无 whitenTextureAuto
    # 1) 默认 true：manifest/响应记录 textureAuto；D1 白字 + textColor 保留
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": opts_old})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "ready" and d["cache_hit"] is False and d["layers_count"] == 1, d
    assert d["manifest"]["whiten"]["textureAuto"] is True
    assert d["manifest"]["whiten"]["experimental"] is False
    assert d["whiten"]["textureAuto"] is True and d["whiten"]["experimental"] is False
    assert d["boxes"][0]["textColor"] == "#FFFFFF"
    assert d["boxes"][0]["experiment"] == "dark-bright-erase"
    assert d["manifest"]["layers"][0]["textColor"] == "#FFFFFF"
    # GET status 无 export_options（最新缓存回退）→ 顶层 whiten 也返回 textureAuto
    r = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid})
    gd = r.json()
    assert r.status_code == 200 and gd["status"] == "ready" and gd["settings_known"] is False
    assert gd["whiten"]["textureAuto"] is True and gd["manifest"]["whiten"]["textureAuto"] is True
    key_on = d["key"]
    # 2) 显式 false → 当前 key 不同 → stale（不命中默认 true 缓存）
    r = api.post(
        "/export-browser/whiten/status",
        json={"project_id": pid, "file_id": fid, "export_options": export_options(whitenTextureAuto=False)},
    )
    sd = r.json()
    assert r.status_code == 200 and sd["status"] == "stale" and sd["cache_hit"] is False
    assert sd["key"] != key_on and sd["latest_key"] == key_on
    assert sd["whiten"]["textureAuto"] is True, "stale 回显的是旧缓存（默认 true）的 manifest.whiten"
    # 3) 用 false 重算 → 新 key/新 entry；manifest/响应均 false；D1 仍由 solidBg 生成（textureAuto 不关 D1）
    r = api.post(
        "/export-browser/whiten/page",
        json={"project_id": pid, "file_id": fid, "export_options": export_options(whitenTextureAuto=False)},
    )
    assert r.status_code == 200, r.text
    d_off = r.json()
    assert d_off["status"] == "ready" and d_off["cache_hit"] is False and d_off["key"] != key_on
    assert d_off["manifest"]["whiten"]["textureAuto"] is False
    assert d_off["whiten"]["textureAuto"] is False
    assert d_off["layers_count"] == 1
    assert d_off["boxes"][0]["textColor"] == "#FFFFFF"
    # 4) 切回默认 true → 再次命中先前 true 缓存（不会命中 false entry）
    r = api.post(
        "/export-browser/whiten/page",
        json={"project_id": pid, "file_id": fid, "export_options": export_options(whitenTextureAuto=True)},
    )
    d_on = r.json()
    assert r.status_code == 200 and d_on["status"] == "ready" and d_on["cache_hit"] is True
    assert d_on["key"] == key_on
    # 5) PSD 导出（旧 payload）：manifest 回写默认 whitenTextureAuto=true；overlay 带 textureAuto；命中缓存；
    #    layers 的 textColor/experiment 原样保留（不被裁剪）
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": opts_old})
    assert r.status_code == 200, r.text
    out = r.json()[0]
    z = zipfile.ZipFile(io.BytesIO(api.get(out["link"].replace(V1, "", 1)).content))
    m = json.loads(z.read("manifest.json"))
    assert m["options"]["whitenTextureAuto"] is True
    assert m["options"]["whitenExperimental"] is False
    page = m["pages"][0]
    assert page["whitenCacheHit"] is True and page["whitenCacheKey"] == key_on
    ov = page["overlay"]
    assert ov["textureAuto"] is True and ov["experimental"] is False and ov["solidBg"] is True
    assert ov["layers"][0]["textColor"] == "#FFFFFF"
    assert ov["layers"][0]["experiment"] == "dark-bright-erase"
    assert ov["layers"][0]["algorithm"] == "text"


@pytest.mark.parametrize("tone_name", ["synth_tone_blacktext", "synth_translucent_blacktext"])
def test_r25_texture_auto_s1_tone_default_and_off(api: Api, app, tone_name: str):
    """R25：网点/半透明框默认自动 S1（ink-only-patch 保底纹）；显式 false 回到旧 Safe 行为；
    预计算 key 与 PSD 导出缓存 key 一致；S1 层元数据（patch/texturePreserved/experiment）与 textColor 透传。"""
    require_node(app)
    if not (TONE_SYNTH / f"{tone_name}.png").is_file():
        pytest.skip(f"POC 合成素材不存在：{TONE_SYNTH / (tone_name + '.png')}")
    fx = make_tone_project(api, tone_name)
    pid, fid = fx["pid"], fx["fid"]
    # 1) 旧 payload（无 whitenTextureAuto）→ 默认 true → 自动 S1 patch 层（保留底纹）
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": export_options()})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "ready" and d["layers_count"] == 1, d
    assert d["manifest"]["whiten"]["textureAuto"] is True
    assert d["manifest"]["whiten"]["experimental"] is False
    assert d["whiten"]["textureAuto"] is True
    layer = d["manifest"]["layers"][0]
    assert layer["algorithm"] == "text"
    assert layer["fillMode"] == "patch", layer
    assert layer["texturePreserved"] is True
    assert layer["experiment"] == "ink-only-patch"
    assert layer["fill"] and layer["fill"].startswith("#")
    key_on = d["key"]
    # 2) 显式 false → 新 key；不产生 S1 patch 层（旧 Safe 回退/无层；绝不会是 texturePreserved patch）
    r = api.post(
        "/export-browser/whiten/page",
        json={"project_id": pid, "file_id": fid, "export_options": export_options(whitenTextureAuto=False)},
    )
    assert r.status_code == 200, r.text
    d_off = r.json()
    assert d_off["status"] == "ready" and d_off["cache_hit"] is False
    assert d_off["manifest"]["whiten"]["textureAuto"] is False
    assert d_off["key"] != key_on
    for l in d_off["manifest"]["layers"]:
        assert l.get("fillMode") != "patch", f"关闭 textureAuto 后不应再有 S1 patch 层：{l}"
        assert not l.get("texturePreserved"), f"关闭 textureAuto 后不应标记 texturePreserved：{l}"
    # 3) PSD 导出（默认设置）命中同一预计算缓存；overlay 带 textureAuto 与 S1 层元数据
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": export_options()})
    assert r.status_code == 200, r.text
    out = r.json()[0]
    z = zipfile.ZipFile(io.BytesIO(api.get(out["link"].replace(V1, "", 1)).content))
    m = json.loads(z.read("manifest.json"))
    assert m["options"]["whitenTextureAuto"] is True
    page = m["pages"][0]
    assert page["whitenCacheHit"] is True and page["whitenCacheKey"] == key_on
    ov = page["overlay"]
    assert ov["textureAuto"] is True and ov["experimental"] is False
    assert ov["layers"][0]["fillMode"] == "patch"
    assert ov["layers"][0]["texturePreserved"] is True
    assert ov["layers"][0]["experiment"] == "ink-only-patch"


def test_r25_gray_flat_auto_fill_and_text_color_through_api(api: Api, app):
    """R25：平涂灰（bg=70 白字）自动上色 + 自动文字色（#FFFFFF）贯穿预览/缓存/导出 manifest。"""
    require_node(app)
    fx = make_gray_project(api)
    pid, fid = fx["pid"], fx["fid"]
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": export_options()})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "ready" and d["layers_count"] == 1, d
    assert d["manifest"]["whiten"]["textureAuto"] is True
    layer = d["manifest"]["layers"][0]
    assert layer["algorithm"] == "text"
    assert layer["fillMode"] == "solid"
    assert layer["experiment"] == "solid-bg-fill"
    assert layer["experimentalKind"] == "flat-bg-auto-text"
    assert layer["textColor"] == "#FFFFFF"
    assert layer["texturePreserved"] is False
    box = d["boxes"][0]
    assert box["textColor"] == "#FFFFFF"
    assert box["fillMode"] == "solid"
    assert box["fill"] == "#464646"
    # PSD 导出（默认设置）命中同一缓存；overlay 层保留 textColor / solid-bg-fill 元数据
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": export_options()})
    assert r.status_code == 200, r.text
    out = r.json()[0]
    z = zipfile.ZipFile(io.BytesIO(api.get(out["link"].replace(V1, "", 1)).content))
    m = json.loads(z.read("manifest.json"))
    page = m["pages"][0]
    assert page["whitenCacheHit"] is True and page["whitenCacheKey"] == d["key"]
    ov = page["overlay"]
    assert ov["textureAuto"] is True and ov["experimental"] is False and ov["solidBg"] is True
    assert ov["layers"][0]["textColor"] == "#FFFFFF"
    assert ov["layers"][0]["experiment"] == "solid-bg-fill"
    assert ov["layers"][0]["fillMode"] == "solid"


def test_r25_auto_outside_outside_d1_default_and_off(api: Api, app):
    """R25 追加：框外自动注记（默认 auto = solidBg||textureAuto）→ 框外 D1 自动处理；
    显式 whitenAutoOutside=false 复旧（框外不成为 target）；key/manifest/overlay 记录 autoOutside。"""
    require_node(app)
    fx = make_dark_project(api, position_type=2)
    pid, fid = fx["pid"], fx["fid"]
    # 1) 旧 payload（无 whitenAutoOutside）：默认 auto → 解析 true → 框外 D1 命中
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": export_options()})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "ready" and d["layers_count"] == 1, d
    assert d["manifest"]["whiten"]["autoOutside"] is True
    assert d["manifest"]["whiten"]["autoOutsideMode"] == "auto"
    assert d["manifest"]["whiten"]["textureAuto"] is True
    assert d["whiten"]["autoOutside"] is True and d["whiten"]["autoOutsideMode"] == "auto"
    box = d["boxes"][0]
    assert box["position_type"] == 2 and box["group"] == "框外"
    assert box["algorithm"] == "text" and box["experiment"] == "dark-bright-erase"
    assert box["textColor"] == "#FFFFFF"
    assert box["outsideAuto"] is True
    assert d["manifest"]["partial"] is False
    assert d["manifest"]["targets"] == 1
    assert len(d["manifest"]["boxes"]) == 1
    assert d["manifest"]["outsideAutoSkipped"] == 0
    assert d["manifest"]["skipped"] == []
    key_on = d["key"]
    # 2) 显式 false → 不同 key；框外不成为 target → 0 layers / 0 boxes
    r = api.post(
        "/export-browser/whiten/page",
        json={"project_id": pid, "file_id": fid, "export_options": export_options(whitenAutoOutside=False)},
    )
    assert r.status_code == 200, r.text
    d_off = r.json()
    assert d_off["status"] == "ready" and d_off["cache_hit"] is False and d_off["key"] != key_on
    assert d_off["manifest"]["whiten"]["autoOutside"] is False
    assert d_off["manifest"]["whiten"]["autoOutsideMode"] == "off"
    assert d_off["whiten"]["autoOutside"] is False and d_off["whiten"]["autoOutsideMode"] == "off"
    assert d_off["layers_count"] == 0 and d_off["manifest"]["boxes"] == [] and d_off["manifest"]["targets"] == 0
    assert d_off["manifest"]["partial"] is False
    assert d_off["manifest"]["outsideAutoSkipped"] == 0
    # 3) 切回默认 → 命中默认 auto 缓存（不命中 off entry）
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": export_options()})
    d_on = r.json()
    assert r.status_code == 200 and d_on["cache_hit"] is True and d_on["key"] == key_on
    # 4) PSD 导出（旧 payload）：manifest options 默认 auto=null；overlay.autoOutside=true/mode auto；
    #    命中同一缓存；框外 D1 层 textColor/experiment 保留
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": export_options()})
    assert r.status_code == 200, r.text
    out = r.json()[0]
    z = zipfile.ZipFile(io.BytesIO(api.get(out["link"].replace(V1, "", 1)).content))
    m = json.loads(z.read("manifest.json"))
    assert m["options"]["whitenAutoOutside"] is None
    page = m["pages"][0]
    assert page["whitenCacheHit"] is True and page["whitenCacheKey"] == key_on
    ov = page["overlay"]
    assert ov["autoOutside"] is True and ov["autoOutsideMode"] == "auto"
    assert ov["targets"] == 1 and ov["skipped"] == []
    assert ov["outsideAutoSkipped"] == 0
    assert ov["layers"][0]["textColor"] == "#FFFFFF"
    assert ov["layers"][0]["experiment"] == "dark-bright-erase"
    assert ov["layers"][0]["outsideAuto"] is True


def test_r25_auto_outside_unmatched_outside_not_polluting_manifest(api: Api, app):
    """R25 追加（lead 裁决）：框内命中 + 框外 auto 未命中 → 框外不进 boxes/skipped/targets，partial 仍 false；
    显式 autoOutside=false 复旧；PSD 导出 fresh 与 cache-hit 的 overlay 统计一致（都不带框外 skip）。"""
    require_node(app)
    fx = make_project(api, outside_box=True)
    pid, fid = fx["pid"], fx["fid"]
    # 1) 默认 payload（autoOutside auto）：框内气泡接受；框外注记未命中 → 不写 boxes/skipped，partial=false
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": export_options()})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "ready" and d["layers_count"] == 1, d
    assert d["manifest"]["partial"] is False, d["manifest"]
    assert d["manifest"]["targets"] == 1
    assert len(d["manifest"]["boxes"]) == 1 and len(d["boxes"]) == 1
    assert d["boxes"][0]["position_type"] == 1
    assert d["manifest"]["skipped"] == [] and d["skipped"] == []
    assert d["manifest"]["outsideAutoSkipped"] == 1
    assert d["manifest"]["whiten"]["autoOutside"] is True
    key = d["key"]
    # 2) 显式 whitenAutoOutside=false → 复旧：框外完全不参与；partial=false；outsideAutoSkipped=0；key 不同
    r = api.post(
        "/export-browser/whiten/page",
        json={"project_id": pid, "file_id": fid, "export_options": export_options(whitenAutoOutside=False)},
    )
    assert r.status_code == 200, r.text
    d_off = r.json()
    assert d_off["key"] != key and d_off["manifest"]["partial"] is False
    assert d_off["manifest"]["targets"] == 1 and len(d_off["boxes"]) == 1
    assert d_off["manifest"]["skipped"] == [] and d_off["skipped"] == []
    assert d_off["manifest"]["outsideAutoSkipped"] == 0
    assert d_off["manifest"]["whiten"]["autoOutside"] is False
    # 3) PSD 导出（默认 payload）命中预计算缓存；overlay.skipped=[] / targets=1
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": export_options()})
    assert r.status_code == 200, r.text
    out = r.json()[0]
    z = zipfile.ZipFile(io.BytesIO(api.get(out["link"].replace(V1, "", 1)).content))
    m = json.loads(z.read("manifest.json"))
    page = m["pages"][0]
    assert page["whitenCacheHit"] is True and page["whitenCacheKey"] == key
    ov = page["overlay"]
    assert ov["targets"] == 1 and ov["skipped"] == []
    assert ov["outsideAutoSkipped"] == 1
    assert ov["layers"][0]["algorithm"] == "bubble"
    # 4) 删除缓存后导出（fresh 现算）→ overlay 统计与 cache-hit 一致（builder 现算也已剔除框外未命中）
    r = api.delete("/export-browser/whiten", params={"project_id": pid, "file_id": fid})
    assert r.status_code == 200 and r.json()["cleared_entries"] >= 1
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": export_options()})
    assert r.status_code == 200, r.text
    out2 = r.json()[0]
    z2 = zipfile.ZipFile(io.BytesIO(api.get(out2["link"].replace(V1, "", 1)).content))
    m2 = json.loads(z2.read("manifest.json"))
    page2 = m2["pages"][0]
    assert page2["whitenCacheHit"] is False
    assert page2["overlay"]["targets"] == 1 and page2["overlay"]["skipped"] == []
    assert page2["overlay"]["outsideAutoSkipped"] == 1
    assert page2["overlay"]["layers"] == ov["layers"]


def test_real_precompute_status_overlay_delete(api: Api, app):
    require_node(app)
    fx = make_project(api)
    pid, fid = fx["pid"], fx["fid"]
    opts = export_options()
    # 1) 预计算（miss）：返回 ready + manifest/overlay_url/boxes 字段
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": opts})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True and d["status"] == "ready" and d["enabled"] is True
    assert d["cache_hit"] is False and d["cacheHit"] is False
    assert d["key"] and len(d["key"]) == 64
    assert d["layers_count"] == 1 and d["manifest"]["key"] == d["key"]
    assert d["overlay_url"].startswith("/local/v1/export-browser/whiten/overlay?")
    assert "--" not in d["key"] and "whiten" in d["overlay_url"]
    box = d["boxes"][0]
    for k in ("slid", "rank", "algorithm", "coverage", "maskPx", "bbox", "warnings"):
        assert k in box, k
    assert box["slid"] == fx["slid"] and box["rank"] == 0 and box["position_type"] == 1
    assert box["algorithm"] == "bubble" and box["fallback"] is None
    assert box["coverage"] >= 0.95 and box["maskPx"] > 1000
    assert d["manifest"]["layers"][0]["path"].startswith("layers/")
    assert d["manifest"]["overlay"]["path"] == "overlay.png"
    assert d["manifest"]["partial"] is False
    # R19：manifest/响应记录 solidBg（默认常开）与 experimental（默认关）
    assert d["manifest"]["whiten"]["solidBg"] is True
    assert d["manifest"]["whiten"]["experimental"] is False
    assert d["whiten"]["solidBg"] is True and d["whiten"]["experimental"] is False
    cache_dir = app.state.storage.root / "cache" / "export_browser" / "whiten" / d["key"]
    assert (cache_dir / "manifest.json").is_file() and (cache_dir / "overlay.png").is_file()
    assert (cache_dir / d["manifest"]["layers"][0]["path"]).is_file()
    # 2) overlay → PNG bytes（与磁盘 overlay 相同）
    r = api.get(d["overlay_url"].replace(V1, "", 1))
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/png")
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert r.content == (cache_dir / "overlay.png").read_bytes()
    # 3) 再次 page → 命中（cacheHit true），不再计算
    r2 = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": opts})
    d2 = r2.json()
    assert r2.status_code == 200 and d2["status"] == "ready" and d2["cache_hit"] is True and d2["cacheHit"] is True
    assert d2["key"] == d["key"] and d2["manifest"]["key"] == d["key"]
    # 4) status（带 options）→ ready + cache_hit true；GET 无 options → ready（最新缓存回退）
    r = api.post("/export-browser/whiten/status", json={"project_id": pid, "file_id": fid, "export_options": opts})
    sd = r.json()
    assert r.status_code == 200 and sd["status"] == "ready" and sd["cache_hit"] is True and sd["settings_known"] is True
    r = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid})
    gd = r.json()
    assert r.status_code == 200 and gd["status"] == "ready" and gd["overlay_url"] == d["overlay_url"] and gd["settings_known"] is False
    # 5) 设置变化（容差 16→24）→ stale（当前 key 无缓存，manifest/overlay 指向旧 entry + latest_key）
    r = api.post("/export-browser/whiten/status", json={"project_id": pid, "file_id": fid, "export_options": export_options(overlayTolerance=24)})
    st = r.json()
    assert r.status_code == 200 and st["status"] == "stale" and st["cache_hit"] is False
    assert st["key"] != d["key"] and st["latest_key"] == d["key"]
    assert st["manifest"]["key"] == d["key"] and st["overlay_url"] == d["overlay_url"]
    # page 用新设置（force 或 miss）→ 新 key 新 entry
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": export_options(overlayTolerance=24)})
    nd = r.json()
    assert r.status_code == 200 and nd["status"] == "ready" and nd["cache_hit"] is False and nd["key"] != d["key"]
    # 6) force 重算同一 key → cache_hit false（重新写）；之后又 hit
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": opts, "force": True})
    fd = r.json()
    assert r.status_code == 200 and fd["status"] == "ready" and fd["cache_hit"] is False and fd["key"] == d["key"]
    # 7) 清除本页（会清掉该页所有 key：旧 key + 新容差 key）
    r = api.delete("/export-browser/whiten", params={"project_id": pid, "file_id": fid})
    cd = r.json()
    assert r.status_code == 200 and cd["ok"] is True and cd["cleared_entries"] >= 2
    assert not (cache_dir / "manifest.json").exists()
    r = api.get("/export-browser/whiten/overlay", params={"project_id": pid, "file_id": fid, "key": d["key"]})
    assert r.status_code == 404
    r = api.post("/export-browser/whiten/status", json={"project_id": pid, "file_id": fid, "export_options": opts})
    assert r.json()["status"] == "none"
    # 8) POST /whiten/clear 别名（all=1）
    api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": opts})
    r = api.post("/export-browser/whiten/clear", params={"all": 1})
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["cleared_entries"] >= 1


def test_real_export_reuses_whiten_cache(api: Api, app):
    """先预计算 → 导出 PSD 命中缓存（whitenCache.hits=1 / whitenCacheHit true）；删除缓存再导出为 miss，
    两次 PSD 产物逐字节一致；manifest/输出统计带 whitenCacheHit/_whitenMs。"""
    require_node(app)
    fx = make_project(api)
    pid, fid = fx["pid"], fx["fid"]
    opts = export_options()
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": opts})
    assert r.status_code == 200, r.text
    pre = r.json()
    assert pre["cache_hit"] is False and pre["status"] == "ready"
    # 导出 PSD（命中缓存）
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": opts})
    assert r.status_code == 200, r.text
    out = r.json()[0]
    z1 = zipfile.ZipFile(io.BytesIO(api.get(out["link"].replace(V1, "", 1)).content))
    m1 = json.loads(z1.read("manifest.json"))
    psd1 = z1.read("PSD/bubble.psd")
    assert m1["whitenCache"]["hits"] == 1 and m1["whitenCache"]["misses"] == 0
    p1 = m1["pages"][0]
    assert p1["whitenCacheHit"] is True and p1["whitenCacheKey"] == pre["key"]
    assert isinstance(p1["whitenMs"], (int, float)) and p1["whitenMs"] >= 0
    assert p1["overlay"]["whitenCacheHit"] is True
    assert "whitenCacheHit" in p1["overlay"]
    # 删除缓存后再次导出（miss，现算并写回）
    r = api.delete("/export-browser/whiten", params={"project_id": pid, "file_id": fid})
    assert r.status_code == 200 and r.json()["cleared_entries"] >= 1
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": opts})
    assert r.status_code == 200, r.text
    out2 = r.json()[0]
    z2 = zipfile.ZipFile(io.BytesIO(api.get(out2["link"].replace(V1, "", 1)).content))
    m2 = json.loads(z2.read("manifest.json"))
    psd2 = z2.read("PSD/bubble.psd")
    assert m2["whitenCache"]["hits"] == 0 and m2["whitenCache"]["misses"] == 1
    p2 = m2["pages"][0]
    assert p2["whitenCacheHit"] is False and isinstance(p2["whitenMs"], (int, float))
    assert psd1 == psd2, "命中缓存 vs 现算的 PSD 必须逐字节一致"
    # 导出后缓存写回 → 再次导出命中
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": opts})
    m3 = json.loads(zipfile.ZipFile(io.BytesIO(api.get(r.json()[0]["link"].replace(V1, "", 1)).content)).read("manifest.json"))
    assert m3["whitenCache"]["hits"] == 1 and m3["whitenCache"]["misses"] == 0
    assert m3["pages"][0]["whitenCacheHit"] is True


def test_real_experimental_dark_white_text_and_key(api: Api, app):
    """task-51：实验模式 P7 黑底白字 → 预计算/导出 manifest 带 textColor=#FFFFFF、experiment=dark-bright-erase；
    实验开关进 key（非实验设置看到 stale 且 key 不同）；导出命中实验缓存。"""
    require_node(app)
    fx = make_dark_project(api)
    pid, fid = fx["pid"], fx["fid"]
    opts = export_options(whitenExperimental=True)
    r = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": opts})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "ready" and d["cache_hit"] is False and d["layers_count"] == 1, d
    assert d["manifest"]["whiten"]["experimental"] is True
    key = d["key"]
    box = d["boxes"][0]
    assert box["algorithm"] == "text"
    assert box["experiment"] == "dark-bright-erase"
    assert box["textColor"] == "#FFFFFF"
    assert box["fill"] == "#040404"
    assert box["fillMode"] == "solid"
    assert box["reason"] == "experimental-dark-bright-erase"
    layer = d["manifest"]["layers"][0]
    assert layer["textColor"] == "#FFFFFF" and layer["experiment"] == "dark-bright-erase"
    # 同一页、关闭实验 → 当前 key 不同 → stale（latest 指向实验缓存）
    r = api.post("/export-browser/whiten/status", json={"project_id": pid, "file_id": fid, "export_options": export_options(whitenExperimental=False)})
    sd = r.json()
    assert r.status_code == 200 and sd["status"] == "stale" and sd["key"] != key and sd["latest_key"] == key, sd
    # 导出 PSD：命中实验缓存，manifest 逐框白字/实验算法
    r = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": opts})
    assert r.status_code == 200, r.text
    out = r.json()[0]
    z = zipfile.ZipFile(io.BytesIO(api.get(out["link"].replace(V1, "", 1)).content))
    m = json.loads(z.read("manifest.json"))
    assert m["options"]["whitenExperimental"] is True
    assert m["whitenCache"]["hits"] == 1 and m["whitenCache"]["misses"] == 0
    page = m["pages"][0]
    assert page["whitenCacheHit"] is True and page["whitenCacheKey"] == key
    ov = page["overlay"]
    # R25：core bump WHITEN_VERSION（如 whiten-v2-safe.5）；版本号由核心决定，这里只校验 Safe 版本族
    assert ov["version"].startswith("whiten-v2-safe."), ov["version"]
    assert ov["experimental"] is True
    assert ov["layers"][0]["textColor"] == "#FFFFFF"
    assert ov["layers"][0]["experiment"] == "dark-bright-erase"
    assert ov["layers"][0]["algorithm"] == "text"
    # 关闭实验导出（同一项目）→ 非实验 key。R19 起 solidBg 默认常开：D1 暗底白字仍会生成，
    # 但 experimental 标记为 false（S1/网点实验关闭）；key 与实验版不同。
    r2 = api.post(f"/projects/{pid}/outputs", json={"type": 3, "scope": "FULL", "export_options": export_options(whitenExperimental=False)})
    assert r2.status_code == 200, r2.text
    z2 = zipfile.ZipFile(io.BytesIO(api.get(r2.json()[0]["link"].replace(V1, "", 1)).content))
    m2 = json.loads(z2.read("manifest.json"))
    assert m2["pages"][0]["whitenCacheKey"] != key
    assert m2["options"]["whitenExperimental"] is False
    assert m2["options"]["whitenSolidBg"] is True
    ov2 = m2["pages"][0]["overlay"]
    assert ov2["experimental"] is False and ov2["solidBg"] is True
    assert ov2["layers"][0]["textColor"] == "#FFFFFF"
    assert ov2["layers"][0]["experiment"] == "dark-bright-erase"
    # 显式 solidBg=false + experimental=false → 旧行为：不生成涂白层
    r3 = api.post(
        f"/projects/{pid}/outputs",
        json={"type": 3, "scope": "FULL", "export_options": export_options(whitenExperimental=False, whitenSolidBg=False)},
    )
    assert r3.status_code == 200, r3.text
    z3 = zipfile.ZipFile(io.BytesIO(api.get(r3.json()[0]["link"].replace(V1, "", 1)).content))
    m3 = json.loads(z3.read("manifest.json"))
    assert m3["options"]["whitenSolidBg"] is False
    assert m3["pages"][0]["overlay"]["layers"] == []
