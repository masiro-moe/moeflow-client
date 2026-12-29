# -*- coding: utf-8 -*-
"""R26：导出浏览图层管理后端测试（不依赖 psd-studio/Node）。

覆盖（全部使用独立 tmp 数据目录，不写 .demo）：
- whiten state GET/PUT/DELETE：项目+页级落盘信封、幂等读回、非法/超大校验；
- status/page 扩展：layer_urls / generative_layers / generative_candidates / 模型可用性、
  manifest boxes 的 layer_category + suggested_generative；
- 图层文件服务：Safe 层（key+path，manifest 白名单）、生成式层（gen_id/path）、
  路径穿越/未授权路径/错 key/stale 校验；
- compose：bottom→top 顺序、透明底、页面尺寸、空列表、无效层；
- generative：低置信 needs_confirm/needsMaskConfirm、confirm 确认、auto 候选、
  client flagged、未知目标、模型缺失、缓存命中、force 重新生成、结果持久化、
  生成层 URL/PNG/透明通道、status 读回、compose 合成；
- 掩膜/置信度/目标解析/模型路径 helper 单测；
- 用真实 LaMa-Manga fp16 模型跑 1 个 512 窗口（模型/onnxruntime 缺失时 skip）。
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import socket
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
from PIL import Image, ImageDraw

from moeflow_client import whiten_generative, whiten_layers
from moeflow_client.app import create_app

V1 = "/local/v1"
MISSING_PID = "p_01MAW86M6X7YARNJF3X0JDWN3R"
MISSING_FID = "f_01MAW86M6X7YARNJF3X0JDWN3R"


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


# ---------------------------------------------------------------------------
# 素材/工具
# ---------------------------------------------------------------------------


def png_rgb(size: tuple[int, int], color=(255, 255, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def png_rgba(size: tuple[int, int], color=(255, 0, 0, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


def make_text_png(width: int = 500, height: int = 500) -> bytes:
    """白页 + 三处黑色字形块（供 generative 高/低置信目标）。"""
    img = Image.new("RGB", (width, height), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    # 高置信目标（1|框内）：字形集中在 (120,150)-(260,280) 内
    dr.rectangle([150, 180, 179, 219], fill=(0, 0, 0))
    dr.rectangle([190, 180, 209, 219], fill=(0, 0, 0))
    dr.rectangle([150, 230, 209, 239], fill=(0, 0, 0))
    # 极小目标（2|框内）
    dr.rectangle([302, 102, 311, 107], fill=(0, 0, 0))
    # 贴边目标（3|框内）
    dr.rectangle([4, 315, 23, 344], fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def norm_box(x0: float, y0: float, x1: float, y1: float, width: int = 600, height: int = 500) -> list[float]:
    return [x0 / width, y0 / height, x1 / width, y0 / height, x1 / width, y1 / height, x0 / width, y1 / height]


def make_page(api: Api, app, image: bytes, boxes: list[tuple[list[float], str]], *, name: str = "page.png") -> dict:
    res = api.post(
        "/user/projects",
        json={"name": "R26 图层测试", "intro": "", "source_language": "ja", "target_languages": ["zh-CN"]},
    )
    assert res.status_code == 201, res.text
    pid = res.json()["id"]
    res = api.post(f"/projects/{pid}/files", files={"file": (name, image, "image/png")})
    assert res.status_code == 200, res.text
    fid = res.json()["id"]
    if boxes:
        res = api.put(
            f"/workspace/files/{fid}/boxes",
            json={
                "boxes": [
                    {"rank": i, "vertices": vertices, "content": content, "position_type": 1}
                    for i, (vertices, content) in enumerate(boxes)
                ]
            },
        )
        assert res.status_code == 200, res.text
    row = app.state.db.query_one("SELECT sha256 FROM file WHERE fid = ?", (fid,))
    return {"pid": pid, "fid": fid, "sha": str(row["sha256"])}


def write_safe_cache(
    app,
    fx: dict,
    *,
    layers: list[dict],
    boxes: list[dict],
    key: str = "a" * 64,
    width: int = 600,
    height: int = 500,
    image_sha: str | None = None,
) -> Path:
    root = app.state.storage.root / "cache" / "export_browser" / "whiten" / key
    (root / "layers").mkdir(parents=True, exist_ok=True)
    clean_layers: list[dict] = []
    for layer in layers:
        item = dict(layer)
        data = item.pop("_png")
        (root / item["path"]).write_bytes(data)
        clean_layers.append(item)
    manifest = {
        "cacheVersion": 1,
        "algorithmVersion": "test",
        "key": key,
        "signature": {"whiten": {}},
        "projectId": fx["pid"],
        "fileId": fx["fid"],
        "image": {"sha256": image_sha or fx["sha"], "width": width, "height": height},
        "whiten": {"algorithm": "bubble", "fill": "bubble", "solidBg": True, "experimental": False, "textureAuto": True},
        "boxes": boxes,
        "skipped": [],
        "layers": clean_layers,
        "overlay": {"path": "overlay.png"},
        "createdAt": "2026-12-29T00:00:00.000Z",
    }
    (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return root


def write_gen_manifest(app, fx: dict, layers: list[dict], *, width: int = 200, height: int = 200) -> Path:
    page_dir = app.state.storage.root / "cache" / "export_browser" / "whiten-generative" / fx["pid"] / fx["fid"]
    (page_dir / "layers").mkdir(parents=True, exist_ok=True)
    clean: list[dict] = []
    for layer in layers:
        item = dict(layer)
        data = item.pop("_png")
        (page_dir / item["path"]).write_bytes(data)
        clean.append(item)
    manifest = {
        "schema": whiten_layers.GENERATIVE_SCHEMA,
        "version": 1,
        "project_id": fx["pid"],
        "file_id": fx["fid"],
        "file_name": "page.png",
        "image": {"sha256": fx["sha"], "width": width, "height": height},
        "model": {"id": "lama-manga-fp16", "file": "lama-manga_fp16.onnx"},
        "params": {},
        "updated_at": "2026-12-29T00:00:00.000Z",
        "layers": clean,
    }
    (page_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return page_dir


def gen_layer(path: str, *, left: int, top: int, size: tuple[int, int], color=(0, 255, 0, 255), label_key="3|框内", index=3) -> dict:
    data = png_rgba(size, color)
    return {
        "id": f"gen:{label_key}:lama-manga-fp16",
        "target_label_key": label_key,
        "label_key": label_key,
        "index": index,
        "group": "框内",
        "category": "generative",
        "source": "generative",
        "model": "lama-manga-fp16",
        "path": path,
        "left": left,
        "top": top,
        "width": size[0],
        "height": size[1],
        "bbox": [left, top, left + size[0], top + size[1]],
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "mask_px": size[0] * size[1],
        "mask_coverage": 1.0,
        "created_at": "2026-12-29T00:00:00.000Z",
        "_png": data,
    }


def write_hybrid_cache(
    app,
    fx: dict,
    *,
    layers: list[dict],
    boxes: list[dict],
    key: str = "b" * 64,
    width: int = 600,
    height: int = 500,
    image_sha: str | None = None,
) -> Path:
    """构造 R27/旧 hybrid 缓存（`whiten-hybrid/<key>`，与真实 psd-studio 产物同构）。"""
    root = app.state.storage.root / "cache" / "export_browser" / "whiten-hybrid" / key
    (root / "layers").mkdir(parents=True, exist_ok=True)
    clean_layers: list[dict] = []
    for layer in layers:
        item = dict(layer)
        data = item.pop("_png")
        (root / item["path"]).write_bytes(data)
        clean_layers.append(item)
    manifest = {
        "cacheVersion": "whiten-hybrid-cache-v1",
        "algorithmVersion": "whiten-hybrid-v3",
        "previewAlgorithm": "hybrid",
        "key": key,
        "signature": {"whiten": {"previewAlgorithm": "hybrid"}},
        "projectId": fx["pid"],
        "fileId": fx["fid"],
        "image": {"sha256": image_sha or fx["sha"], "width": width, "height": height},
        "whiten": {"previewAlgorithm": "hybrid", "algorithm": "hybrid", "range": ["框内", "框外"]},
        "boxes": boxes,
        "skipped": [],
        "layers": clean_layers,
        "overlay": {"path": "overlay.png"},
        "createdAt": "2026-12-29T00:00:00.000Z",
    }
    (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return root


def hybrid_layer(
    path: str,
    *,
    left: int,
    top: int,
    size: tuple[int, int],
    color=(0, 200, 0, 255),
    label_key: str = "1|框内",
    index: int = 1,
    algorithm: str = "hybrid-b",
    hybrid_kind: str = "b",
    fallback: str | None = None,
) -> dict:
    data = png_rgba(size, color)
    return {
        "index": index,
        "group": "框内",
        "label_key": label_key,
        "algorithm": algorithm,
        "fallback": fallback,
        "experimentKind": algorithm,
        "hybridKind": hybrid_kind,
        "previewAlgorithm": "hybrid",
        "path": path,
        "left": left,
        "top": top,
        "right": left + size[0],
        "bottom": top + size[1],
        "width": size[0],
        "height": size[1],
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "_png": data,
    }


def hybrid_box(
    label_key: str,
    *,
    index: int = 1,
    algorithm: str = "hybrid-b",
    hybrid_kind: str = "b",
    layer: str = "layers/01.png",
    bbox: tuple[int, int, int, int] = (50, 50, 80, 80),
    fallback: str | None = None,
) -> dict:
    x0, y0, x1, y1 = bbox
    return {
        "index": index,
        "group": "框内",
        "label_key": label_key,
        "algorithm": algorithm,
        "fallback": fallback,
        "experimentKind": algorithm,
        "hybridKind": hybrid_kind,
        "previewAlgorithm": "hybrid",
        "coverage": 0.9,
        "maskPx": 100,
        "bbox": {"x0": x0, "y0": y0, "x1": x1, "y1": y1},
        "warnings": [],
        "reason": "ok",
        "fill": "#ffffff",
        "layer": layer,
    }


# ---------------------------------------------------------------------------
# state 存储
# ---------------------------------------------------------------------------


def test_state_crud_roundtrip_and_path(api: Api, app):
    fx = make_page(api, app, png_rgb((200, 160)), [])
    pid, fid = fx["pid"], fx["fid"]
    params = {"project_id": pid, "file_id": fid}

    # 无状态 → 200 exists:false state:null
    res = api.get("/export-browser/whiten/state", params=params)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and body["exists"] is False and body["state"] is None
    assert body["project_id"] == pid and body["file_id"] == fid

    state = {
        "version": 1,
        "categories": {"bubble": True, "text": False, "solid": True, "dot": True, "generative": True},
        "master": True,
        "layers": {
            "safe:1|框内": {"visible": True, "order": 0},
            "gen:1|框内:lama-manga-fp16": {"visible": False, "order": 1},
        },
        "orderByTarget": {"1|框内": ["gen:1|框内:lama-manga-fp16", "safe:1|框内"]},
        "selectedTargets": ["1|框内"],
    }
    res = api.put("/export-browser/whiten/state", json={**params, "state": state})
    assert res.status_code == 200, res.text
    saved = res.json()
    assert saved["ok"] is True and saved["exists"] is True and saved["state"] == state
    assert saved["file_name"] == "page.png" and saved["image_sha256"] == fx["sha"]
    assert saved["updated_at"]
    assert saved["path"] == str(
        app.state.storage.root / "cache" / "export_browser" / "whiten-state" / pid / f"{fid}.json"
    )

    # 落盘：信封 + state 原样；file_name/image_sha256 供导出侧映射
    path = Path(saved["path"])
    assert path.is_file()
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["schema"] == whiten_layers.STATE_SCHEMA and on_disk["version"] == 1
    assert on_disk["project_id"] == pid and on_disk["file_id"] == fid
    assert on_disk["file_name"] == "page.png" and on_disk["image_sha256"] == fx["sha"]
    assert on_disk["state"] == state
    # 导出侧 helper 可读
    assert whiten_layers.read_whiten_state(app.state.storage.root, pid, fid)["state"] == state

    # 幂等读回
    res2 = api.get("/export-browser/whiten/state", params=params)
    assert res2.status_code == 200 and res2.json()["state"] == state
    assert res2.json()["state_stale"] is False
    # 再 PUT 相同内容
    res3 = api.put("/export-browser/whiten/state", json={**params, "state": state})
    assert res3.status_code == 200 and res3.json()["state"] == state

    # 整体替换（不是合并）
    state2 = {"version": 1, "master": False, "layers": {}, "orderByTarget": {}}
    res4 = api.put("/export-browser/whiten/state", json={**params, "state": state2})
    assert res4.status_code == 200 and res4.json()["state"] == state2
    assert api.get("/export-browser/whiten/state", params=params).json()["state"] == state2

    # 删除
    res = api.delete("/export-browser/whiten/state", params=params)
    assert res.status_code == 200 and res.json()["deleted"] is True
    assert api.get("/export-browser/whiten/state", params=params).json()["state"] is None
    assert not path.exists()


def test_state_validation(api: Api, app):
    fx = make_page(api, app, png_rgb((120, 100)), [])
    params = {"project_id": fx["pid"], "file_id": fx["fid"]}
    # state 必须 object
    res = api.put("/export-browser/whiten/state", json={**params, "state": ["bad"]})
    assert res.status_code == 422 and res.json()["code"] == "WHITEN_STATE_INVALID"
    res = api.put("/export-browser/whiten/state", json=params)
    assert res.status_code == 422 and res.json()["code"] == "WHITEN_STATE_INVALID"
    # 超大
    res = api.put("/export-browser/whiten/state", json={**params, "state": {"blob": "x" * (2 * 1024 * 1024 + 16)}})
    assert res.status_code == 413 and res.json()["code"] == "WHITEN_STATE_TOO_LARGE"
    # ids / 归属
    res = api.get("/export-browser/whiten/state", params={"project_id": fx["pid"]})
    assert res.status_code == 422
    res = api.get("/export-browser/whiten/state", params={"project_id": MISSING_PID, "file_id": fx["fid"]})
    assert res.status_code == 404
    res = api.put("/export-browser/whiten/state", json={"project_id": fx["pid"], "file_id": MISSING_FID, "state": {}})
    assert res.status_code == 404
    # 没有合法状态文件残留
    assert not (app.state.storage.root / "cache" / "export_browser" / "whiten-state").exists()


# ---------------------------------------------------------------------------
# status/page 扩展 + 图层服务
# ---------------------------------------------------------------------------


def _safe_layers_for_category_test() -> list[dict]:
    spec = [
        ("layers/01.png", "1|框内", 1, "bubble", {}, 4, 4),
        ("layers/02.png", "2|框内", 2, "text", {"experiment": "dark-bright-erase"}, 4, 4),
        ("layers/03.png", "3|框内", 3, "text", {"experiment": "ink-only-patch", "experimentalKind": "screentone"}, 4, 4),
        ("layers/04.png", "4|框内", 4, "bubble", {"experiment": "pattern-bubble-fill"}, 4, 4),
        ("layers/05.png", "6|框内", 6, "bubble", {"experimentalKind": "translucent"}, 4, 4),
        ("layers/06.png", "7|框内", 7, "text", {}, 4, 4),
    ]
    out: list[dict] = []
    for path, key, index, algorithm, extra, left, top in spec:
        layer = {
            "path": path,
            "label_key": key,
            "index": index,
            "group": "框内",
            "algorithm": algorithm,
            "left": left,
            "top": top,
            "width": 4,
            "height": 4,
            "sha256": "",
            "bytes": 0,
            "_png": png_rgb((4, 4), (200, 0, 0)),
            **extra,
        }
        out.append(layer)
    return out


def _safe_boxes_for_category_test() -> list[dict]:
    return [
        {"index": 1, "label_key": "1|框内", "algorithm": "bubble", "layer": "layers/01.png", "coverage": 0.1},
        {
            "index": 2, "label_key": "2|框内", "algorithm": "text", "layer": "layers/02.png",
            "experiment": "dark-bright-erase", "textColor": "#FFFFFF",
        },
        {
            "index": 3, "label_key": "3|框内", "algorithm": "text", "layer": "layers/03.png",
            "experiment": "ink-only-patch", "experimentalKind": "screentone",
        },
        {
            "index": 4, "label_key": "4|框内", "algorithm": "bubble", "layer": "layers/04.png",
            "experiment": "pattern-bubble-fill",
        },
        {"index": 5, "label_key": "5|框内", "algorithm": "skip", "layer": None, "reason": "skip"},
        {"index": 6, "label_key": "6|框内", "algorithm": "bubble", "layer": "layers/05.png", "experimentalKind": "translucent"},
        {"index": 7, "label_key": "7|框内", "algorithm": "text", "layer": "layers/06.png", "fallback": "text"},
    ]


def _category_page_boxes() -> list[tuple[list[float], str]]:
    # 7 个框（label_key = 1..7|框内）；只有 5|框内 无 Safe 层 → 建议项
    return [
        (norm_box(20 + 50 * i, 20, 60 + 50 * i, 60), f"框{i + 1}") for i in range(7)
    ]


def test_status_layer_urls_categories_and_candidates(api: Api, app):
    fx = make_page(api, app, png_rgb((600, 500)), _category_page_boxes(), name="cat.png")
    pid, fid = fx["pid"], fx["fid"]
    write_safe_cache(app, fx, layers=_safe_layers_for_category_test(), boxes=_safe_boxes_for_category_test())

    res = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid})
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["status"] == "ready" and d["key"] == "a" * 64
    # 旧字段保留
    for field in ("manifest", "overlay_url", "layers_count", "boxes", "skipped", "warnings", "whiten"):
        assert field in d
    assert d["layers_count"] == 6

    # layer_urls：按 manifest.layers[].path，值为完整可 fetch URL
    layer_urls = d["layer_urls"]
    assert set(layer_urls) == {f"layers/0{i}.png" for i in range(1, 7)}
    for path, url in layer_urls.items():
        assert url.startswith(f"{V1}/export-browser/whiten/layer?")
        assert "key=" + "a" * 64 in url and "path=" in url

    # boxes 与 manifest.boxes 均补 layer_category / suggested_generative
    cats = {b["label_key"]: b["layer_category"] for b in d["boxes"]}
    assert cats == {
        "1|框内": "bubble",
        "2|框内": "solid",
        "3|框内": "dot",
        "4|框内": "bubble",
        "5|框内": None,
        "6|框内": "dot",
        "7|框内": "text",
    }
    assert {b["label_key"]: b["suggested_generative"] for b in d["boxes"]} == {
        "1|框内": False, "2|框内": False, "3|框内": False, "4|框内": False,
        "5|框内": True, "6|框内": False, "7|框内": False,
    }
    assert d["manifest"]["boxes"][0]["layer_category"] == "bubble"
    assert d["manifest"]["boxes"][4]["suggested_generative"] is True
    # 旧字段值不变
    assert d["manifest"]["boxes"][1]["experiment"] == "dark-bright-erase"
    assert d["manifest"]["boxes"][0]["layer"] == "layers/01.png"

    # 建议项：只有 5|框内（无 Safe 层）
    candidates = d["generative_candidates"]
    assert [c["label_key"] for c in candidates] == ["5|框内"]
    assert candidates[0]["suggested"] is True and candidates[0]["has_safe_layer"] is False
    assert candidates[0]["bbox"] == [220, 20, 260, 60]
    assert d["generative_layers"] == []
    assert d["generative_model"]["id"] == "lama-manga-fp16" and "ready" in d["generative_model"]

    # 通过 layer_urls 直接取 Safe 层
    res = api.get(layer_urls["layers/01.png"].replace(V1, ""))
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("image/png")
    assert res.headers["x-whiten-layer-path"] == "layers/01.png"
    assert res.headers["x-whiten-cache-key"] == "a" * 64
    assert res.content.startswith(b"\x89PNG")

    # 也支持 key 省略（取该页最新缓存）
    res = api.get(
        "/export-browser/whiten/layer",
        params={"project_id": pid, "file_id": fid, "path": "layers/02.png"},
    )
    assert res.status_code == 200 and res.content.startswith(b"\x89PNG")


def test_layer_service_security_and_stale(api: Api, app):
    fx = make_page(api, app, png_rgb((600, 500)), _category_page_boxes(), name="sec.png")
    pid, fid = fx["pid"], fx["fid"]
    root = write_safe_cache(app, fx, layers=_safe_layers_for_category_test(), boxes=_safe_boxes_for_category_test())
    base = {"project_id": pid, "file_id": fid, "key": "a" * 64}

    # 非法/未授权路径
    for bad in ("../manifest.json", "overlay.png", "layers/../manifest.json", "layers/99.png", "/etc/passwd"):
        res = api.get("/export-browser/whiten/layer", params={**base, "path": bad})
        assert res.status_code in (404, 422), (bad, res.status_code, res.text)
        assert res.headers["content-type"].startswith("application/json")
    res = api.get("/export-browser/whiten/layer", params={**base, "path": "layers/../manifest.json"})
    assert res.status_code == 422 and res.json()["code"] == "WHITEN_LAYER_PATH_INVALID"
    res = api.get("/export-browser/whiten/layer", params={**base, "path": "overlay.png"})
    assert res.status_code == 422
    res = api.get("/export-browser/whiten/layer", params={**base, "path": "layers/99.png"})
    assert res.status_code == 404 and res.json()["code"] == "WHITEN_LAYER_NOT_FOUND"
    res = api.get("/export-browser/whiten/layer", params=base)
    assert res.status_code == 422

    # key 校验
    res = api.get("/export-browser/whiten/layer", params={**base, "key": "not-a-key", "path": "layers/01.png"})
    assert res.status_code == 422 and res.json()["code"] == "WHITEN_KEY_INVALID"
    res = api.get("/export-browser/whiten/layer", params={**base, "key": "b" * 64, "path": "layers/01.png"})
    assert res.status_code == 404
    # 项目/文件不存在
    res = api.get("/export-browser/whiten/layer", params={"project_id": MISSING_PID, "file_id": fid, "path": "layers/01.png"})
    assert res.status_code == 404
    res = api.get("/export-browser/whiten/layer", params={"project_id": pid, "file_id": MISSING_FID, "path": "layers/01.png"})
    assert res.status_code == 404

    # 生成式层：无清单 → 404；清单存在后 gen_id / path / 错 gen_id
    res = api.get("/export-browser/whiten/layer", params={"project_id": pid, "file_id": fid, "gen_id": "gen:1|框内:lama-manga-fp16"})
    assert res.status_code == 404 and res.json()["code"] == "WHITEN_GENERATIVE_NOT_FOUND"
    write_gen_manifest(app, fx, [gen_layer("layers/gen_0123456789ab.png", left=10, top=10, size=(8, 8))], width=600, height=500)
    res = api.get(
        "/export-browser/whiten/layer",
        params={"project_id": pid, "file_id": fid, "source": "generative", "gen_id": "gen:3|框内:lama-manga-fp16"},
    )
    assert res.status_code == 200 and res.content.startswith(b"\x89PNG")
    assert res.headers["x-whiten-layer-source"] == "generative"
    # header 需 ASCII → id 按 URL 编码返回
    assert unquote(res.headers["x-whiten-generative-id"]) == "gen:3|框内:lama-manga-fp16"
    res = api.get(
        "/export-browser/whiten/layer",
        params={"project_id": pid, "file_id": fid, "path": "layers/gen_0123456789ab.png"},
    )
    assert res.status_code == 200
    res = api.get(
        "/export-browser/whiten/layer",
        params={"project_id": pid, "file_id": fid, "gen_id": "gen:9|框内:lama-manga-fp16"},
    )
    assert res.status_code == 404 and res.json()["code"] == "WHITEN_LAYER_NOT_FOUND"
    res = api.get(
        "/export-browser/whiten/layer",
        params={"project_id": pid, "file_id": fid, "gen_id": "gen:3|框内:lama-manga-fp16", "path": "layers/01.png"},
    )
    assert res.status_code == 422 and res.json()["code"] == "WHITEN_LAYER_PATH_MISMATCH"
    res = api.get(
        "/export-browser/whiten/layer",
        params={"project_id": pid, "file_id": fid, "source": "generative", "path": "layers/nope.png"},
    )
    assert res.status_code == 404

    # Safe stale：原图 sha 对不上 → 409
    manifest_path = root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["image"]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    res = api.get("/export-browser/whiten/layer", params={**base, "path": "layers/01.png"})
    assert res.status_code == 409 and res.json()["code"] == "WHITEN_CACHE_STALE"

    # 生成式 stale → 409
    gen_manifest_path = app.state.storage.root / "cache" / "export_browser" / "whiten-generative" / pid / fid / "manifest.json"
    gen_manifest = json.loads(gen_manifest_path.read_text(encoding="utf-8"))
    gen_manifest["image"]["sha256"] = "0" * 64
    gen_manifest_path.write_text(json.dumps(gen_manifest, ensure_ascii=False), encoding="utf-8")
    res = api.get(
        "/export-browser/whiten/layer",
        params={"project_id": pid, "file_id": fid, "gen_id": "gen:3|框内:lama-manga-fp16"},
    )
    assert res.status_code == 409 and res.json()["code"] == "WHITEN_GENERATIVE_STALE"
    # stale 生成式层不进 status
    d = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid}).json()
    assert d["generative_layers"] == []


def test_status_no_safe_cache_still_returns_new_fields(api: Api, app):
    fx = make_page(api, app, png_rgb((300, 200)), [(norm_box(20, 20, 100, 80, 300, 200), "文字")])
    res = api.get("/export-browser/whiten/status", params={"project_id": fx["pid"], "file_id": fx["fid"]})
    assert res.status_code == 200
    d = res.json()
    assert d["status"] == "none" and d["manifest"] is None
    assert d["layer_urls"] == {} and d["generative_layers"] == []
    assert [c["label_key"] for c in d["generative_candidates"]] == ["1|框内"]
    assert d["generative_model"]["id"] == "lama-manga-fp16"
    # autoWhiten=false 的早退分支也带新字段（旧字段不变）
    res = api.post(
        "/export-browser/whiten/status",
        json={"project_id": fx["pid"], "file_id": fx["fid"], "export_options": {"autoWhiten": False}},
    )
    assert res.status_code == 200 and res.json()["status"] == "none"
    assert "layer_urls" in res.json() and "generative_layers" in res.json()


# ---------------------------------------------------------------------------
# compose
# ---------------------------------------------------------------------------


def _compose_fixture(api: Api, app):
    fx = make_page(api, app, png_rgb((200, 200)), [], name="compose.png")
    write_safe_cache(
        app,
        fx,
        key="c" * 64,
        width=200,
        height=200,
        boxes=[
            {"index": 1, "label_key": "1|框内", "algorithm": "bubble", "layer": "layers/01.png"},
            {"index": 2, "label_key": "2|框内", "algorithm": "bubble", "layer": "layers/02.png"},
        ],
        layers=[
            {"path": "layers/01.png", "label_key": "1|框内", "index": 1, "left": 10, "top": 10, "width": 40, "height": 40,
             "_png": png_rgba((40, 40), (255, 0, 0, 255))},
            {"path": "layers/02.png", "label_key": "2|框内", "index": 2, "left": 20, "top": 20, "width": 40, "height": 40,
             "_png": png_rgba((40, 40), (0, 0, 255, 255))},
        ],
    )
    write_gen_manifest(
        app,
        fx,
        [gen_layer("layers/gen_0123456789ab.png", left=50, top=50, size=(30, 30))],
        width=200,
        height=200,
    )
    return fx


def test_compose_order_and_transparency(api: Api, app):
    fx = _compose_fixture(api, app)
    pid, fid = fx["pid"], fx["fid"]
    safe_a = {"id": "safe:1|框内", "source": "safe", "path": "layers/01.png"}
    safe_b = {"id": "safe:2|框内", "source": "safe", "path": "layers/02.png"}
    gen = {"id": "gen:3|框内:lama-manga-fp16", "source": "generative", "gen_id": "gen:3|框内:lama-manga-fp16", "path": "layers/gen_0123456789ab.png"}

    # bottom→top: [A, B, gen]
    res = api.post(
        "/export-browser/whiten/compose",
        json={"project_id": pid, "file_id": fid, "key": "c" * 64, "layers": [safe_a, safe_b, gen]},
    )
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("image/png")
    img = Image.open(io.BytesIO(res.content))
    assert img.mode == "RGBA" and img.size == (200, 200)
    px = img.load()
    assert px[15, 15] == (255, 0, 0, 255)   # 只有 A
    assert px[25, 25] == (0, 0, 255, 255)   # A 上叠 B → B
    assert px[35, 35] == (0, 0, 255, 255)
    assert px[55, 55] == (0, 255, 0, 255)   # 生成式层
    assert px[5, 5][3] == 0 and px[100, 100][3] == 0   # 背景透明

    # 反过来 [B, A, gen] → 重叠处 A 在上
    res = api.post(
        "/export-browser/whiten/compose",
        json={"project_id": pid, "file_id": fid, "key": "c" * 64, "layers": [safe_b, safe_a, gen]},
    )
    assert res.status_code == 200
    px = Image.open(io.BytesIO(res.content)).load()
    assert px[25, 25] == (255, 0, 0, 255)
    assert px[55, 55] == (0, 255, 0, 255)

    # 只传 id/gen_id 也能解析（path 可省）；空列表 → 全透明页面尺寸
    res = api.post(
        "/export-browser/whiten/compose",
        json={"project_id": pid, "file_id": fid, "layers": [{"id": "safe:1|框内"}, {"gen_id": "gen:3|框内:lama-manga-fp16"}]},
    )
    assert res.status_code == 200
    px = Image.open(io.BytesIO(res.content)).load()
    assert px[15, 15] == (255, 0, 0, 255) and px[55, 25][3] == 0 and px[55, 55] == (0, 255, 0, 255)
    res = api.post("/export-browser/whiten/compose", json={"project_id": pid, "file_id": fid, "layers": []})
    assert res.status_code == 200
    empty = Image.open(io.BytesIO(res.content))
    assert empty.size == (200, 200) and empty.mode == "RGBA"
    assert empty.getextrema()[3] == (0, 0)


def test_compose_validation(api: Api, app):
    fx = _compose_fixture(api, app)
    pid, fid = fx["pid"], fx["fid"]
    base = {"project_id": pid, "file_id": fid, "key": "c" * 64}

    # 未授权/非法 Safe 路径
    for layer in (
        {"source": "safe", "path": "overlay.png"},
        {"source": "safe", "path": "../manifest.json"},
        {"source": "safe", "path": "layers/99.png"},
        {"source": "safe", "id": "safe:9|框内"},
        {"source": "generative", "gen_id": "gen:9|框内:lama-manga-fp16"},
        {"source": "generative", "path": "layers/nope.png"},
        {"source": "other", "path": "layers/01.png"},
    ):
        res = api.post("/export-browser/whiten/compose", json={**base, "layers": [layer]})
        assert res.status_code in (404, 422), (layer, res.status_code, res.text)
    # key 非法 / 未知 / stale
    res = api.post("/export-browser/whiten/compose", json={**base, "key": "x", "layers": []})
    assert res.status_code == 422 and res.json()["code"] == "WHITEN_KEY_INVALID"
    res = api.post("/export-browser/whiten/compose", json={**base, "key": "d" * 64, "layers": []})
    assert res.status_code == 404
    manifest_path = app.state.storage.root / "cache" / "export_browser" / "whiten" / ("c" * 64) / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["image"]["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    res = api.post("/export-browser/whiten/compose", json={**base, "layers": [{"id": "safe:1|框内"}]})
    assert res.status_code == 409 and res.json()["code"] == "WHITEN_CACHE_STALE"
    # 没 Safe 缓存时仅用生成式层也可合成（key 省略）
    res = api.post(
        "/export-browser/whiten/compose",
        json={"project_id": pid, "file_id": fid, "layers": [{"gen_id": "gen:3|框内:lama-manga-fp16"}]},
    )
    assert res.status_code == 200
    img = Image.open(io.BytesIO(res.content))
    assert img.size == (200, 200) and img.load()[55, 55] == (0, 255, 0, 255)


# ---------------------------------------------------------------------------
# R27：混合 compose（Safe + 旧 hybrid + 生成式）/ 逐层 key / hybrid 层服务
# ---------------------------------------------------------------------------

SAFE_A = "c" * 64
SAFE_B = "e" * 64
HYB_A = "b" * 64
HYB_B = "f" * 64
HYB_C = "a" * 64


def _mixed_compose_fixture(api: Api, app):
    """同页 2 份 Safe 缓存 + 2 份 hybrid 缓存 + 生成式层；各层像素/位置不同以便断言来源。"""
    fx = make_page(api, app, png_rgb((200, 200)), [], name="mixed.png")
    write_safe_cache(
        app, fx, key=SAFE_A, width=200, height=200,
        boxes=[
            {"index": 1, "label_key": "1|框内", "algorithm": "bubble", "layer": "layers/01.png"},
            {"index": 2, "label_key": "2|框内", "algorithm": "bubble", "layer": "layers/02.png"},
        ],
        layers=[
            {"path": "layers/01.png", "label_key": "1|框内", "index": 1, "left": 10, "top": 10, "width": 40, "height": 40,
             "_png": png_rgba((40, 40), (255, 0, 0, 255))},   # 红（10..50）
            {"path": "layers/02.png", "label_key": "2|框内", "index": 2, "left": 20, "top": 20, "width": 40, "height": 40,
             "_png": png_rgba((40, 40), (0, 0, 255, 255))},   # 蓝（20..60）
        ],
    )
    write_safe_cache(
        app, fx, key=SAFE_B, width=200, height=200,
        boxes=[{"index": 1, "label_key": "1|框内", "algorithm": "bubble", "layer": "layers/01.png"}],
        layers=[
            {"path": "layers/01.png", "label_key": "1|框内", "index": 1, "left": 100, "top": 100, "width": 30, "height": 30,
             "_png": png_rgba((30, 30), (255, 255, 0, 255))},  # 黄（100..130）
        ],
    )
    write_hybrid_cache(
        app, fx, key=HYB_A, width=200, height=200,
        boxes=[
            hybrid_box("1|框内", index=1, algorithm="hybrid-b", hybrid_kind="b", layer="layers/01.png", bbox=(50, 50, 80, 80)),
            hybrid_box("2|框内", index=2, algorithm="hybrid-a", hybrid_kind="a", layer="layers/02.png",
                       bbox=(60, 60, 80, 80), fallback="inktrace"),
        ],
        layers=[
            hybrid_layer("layers/01.png", left=50, top=50, size=(30, 30), color=(0, 200, 0, 255)),  # 绿（50..80）
            hybrid_layer("layers/02.png", left=60, top=60, size=(20, 20), color=(200, 0, 200, 255),
                         label_key="2|框内", index=2, algorithm="hybrid-a", hybrid_kind="a", fallback="inktrace"),  # 洋红（60..80）
        ],
    )
    write_hybrid_cache(
        app, fx, key=HYB_B, width=200, height=200,
        boxes=[hybrid_box("1|框内", index=1, algorithm="hybrid-b", hybrid_kind="b", layer="layers/01.png", bbox=(120, 120, 150, 150))],
        layers=[
            hybrid_layer("layers/01.png", left=120, top=120, size=(30, 30), color=(255, 128, 0, 255)),  # 橙（120..150）
        ],
    )
    write_gen_manifest(
        app, fx,
        [gen_layer("layers/gen_0123456789ab.png", left=70, top=70, size=(20, 20), color=(0, 200, 200, 255))],  # 青（70..90）
        width=200, height=200,
    )
    return fx


def test_compose_mixed_safe_hybrid_generative(api: Api, app):
    """R27：同一 compose 请求混用 Safe + 旧 hybrid + 生成式；逐层 key 区分缓存根（层路径可重名）。"""
    fx = _mixed_compose_fixture(api, app)
    pid, fid = fx["pid"], fx["fid"]
    safe_a = {"id": "safe:1|框内", "source": "safe", "path": "layers/01.png", "key": SAFE_A}
    safe_b = {"id": "safe:1|框内", "source": "safe", "path": "layers/01.png", "key": SAFE_B}
    hyb_b = {"id": "hybrid:1|框内", "source": "hybrid", "path": "layers/01.png", "key": HYB_A}
    hyb_a = {"id": "hybrid:2|框内", "source": "hybrid", "path": "layers/02.png", "key": HYB_A}
    gen = {"id": "gen:3|框内:lama-manga-fp16", "source": "generative",
           "gen_id": "gen:3|框内:lama-manga-fp16", "path": "layers/gen_0123456789ab.png"}

    # 顶层 key = Safe key；Safe/Hybrid 的 layers/01.png 同路径 → 必须按逐层 key 取对缓存
    res = api.post("/export-browser/whiten/compose", json={
        "project_id": pid, "file_id": fid, "key": SAFE_A,
        "layers": [safe_a, hyb_b, gen, hyb_a, safe_b],
    })
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("image/png")
    assert res.headers["x-whiten-compose-layers"] == "5"
    img = Image.open(io.BytesIO(res.content)).convert("RGBA")
    assert img.mode == "RGBA" and img.size == (200, 200)
    px = img.load()
    assert px[15, 15] == (255, 0, 0, 255)      # Safe S1 #1（红）
    assert px[55, 55] == (0, 200, 0, 255)      # Hybrid H1 #1（绿）
    assert px[65, 65] == (200, 0, 200, 255)    # Hybrid H1 #2（洋红）
    assert px[75, 75] == (200, 0, 200, 255)    # 生成式(青)在下、Hybrid #2 在上
    assert px[85, 85] == (0, 200, 200, 255)    # 生成式单独可见
    assert px[105, 105] == (255, 255, 0, 255)  # Safe S2（黄）：逐层 key 覆盖顶层 Safe key
    assert px[25, 25] == (255, 0, 0, 255)      # 未包含 Safe S1 #2 → 不是蓝
    assert px[150, 150][3] == 0                # 背景透明

    # 调换 hybrid #2 与生成式顺序 → 生成式在上（bottom→top 语义不变）
    res = api.post("/export-browser/whiten/compose", json={
        "project_id": pid, "file_id": fid, "key": SAFE_A,
        "layers": [safe_a, hyb_b, hyb_a, gen, safe_b],
    })
    assert res.status_code == 200, res.text
    px = Image.open(io.BytesIO(res.content)).load()
    assert px[75, 75] == (0, 200, 200, 255)
    assert px[65, 65] == (200, 0, 200, 255)

    # 省略顶层 key：逐层 key 仍可解析 Safe+Hybrid+Gen
    res = api.post("/export-browser/whiten/compose", json={
        "project_id": pid, "file_id": fid,
        "layers": [safe_a, hyb_b, gen],
    })
    assert res.status_code == 200, res.text
    px = Image.open(io.BytesIO(res.content)).load()
    assert px[15, 15] == (255, 0, 0, 255)
    assert px[55, 55] == (0, 200, 0, 255)
    assert px[75, 75] == (0, 200, 200, 255)

    # 逐层 key 覆盖顶层 hybrid key（顶层 HYB_A=绿；逐层 HYB_B=橙）
    res = api.post("/export-browser/whiten/compose", json={
        "project_id": pid, "file_id": fid, "key": HYB_A,
        "layers": [{"id": "hybrid:1|框内", "source": "hybrid", "key": HYB_B}],
    })
    assert res.status_code == 200, res.text
    px = Image.open(io.BytesIO(res.content)).load()
    assert px[125, 125] == (255, 128, 0, 255)
    assert px[55, 55][3] == 0

    # 省 source：id 前缀 / 逐层 key（含 cache_key 别名）自动判别为 hybrid
    for layer in (
        {"id": "hybrid:1|框内", "key": HYB_A},
        {"path": "layers/01.png", "key": HYB_A},
        {"id": "hybrid:1|框内", "cache_key": HYB_A},
    ):
        res = api.post("/export-browser/whiten/compose", json={"project_id": pid, "file_id": fid, "layers": [layer]})
        assert res.status_code == 200, (layer, res.text)
        assert Image.open(io.BytesIO(res.content)).load()[55, 55] == (0, 200, 0, 255)


def test_hybrid_only_compose_status_and_layer_service(api: Api, app):
    """R27：无 Safe 缓存也可只合成 hybrid；hybrid status 的 layer_urls/boxes 字段与层端点可用。"""
    fx = make_page(api, app, png_rgb((200, 200)), [], name="hybrid-only.png")
    pid, fid = fx["pid"], fx["fid"]
    hroot = write_hybrid_cache(
        app, fx, key=HYB_A, width=200, height=200,
        boxes=[
            hybrid_box("1|框内", index=1, algorithm="hybrid-b", hybrid_kind="b", layer="layers/01.png", bbox=(50, 50, 80, 80)),
            hybrid_box("2|框内", index=2, algorithm="hybrid-a", hybrid_kind="a", layer="layers/02.png",
                       bbox=(60, 60, 80, 80), fallback="inktrace"),
        ],
        layers=[
            hybrid_layer("layers/01.png", left=50, top=50, size=(30, 30), color=(0, 200, 0, 255)),
            hybrid_layer("layers/02.png", left=60, top=60, size=(20, 20), color=(200, 0, 200, 255),
                         label_key="2|框内", index=2, algorithm="hybrid-a", hybrid_kind="a", fallback="inktrace"),
        ],
    )
    assert not (app.state.storage.root / "cache" / "export_browser" / "whiten").exists()

    # 1) 仅 hybrid 层合成（无 Safe 缓存、无顶层 key）
    res = api.post("/export-browser/whiten/compose", json={
        "project_id": pid, "file_id": fid,
        "layers": [
            {"id": "hybrid:1|框内", "source": "hybrid", "path": "layers/01.png", "key": HYB_A},
            {"id": "hybrid:2|框内", "source": "hybrid", "key": HYB_A},
        ],
    })
    assert res.status_code == 200, res.text
    px = Image.open(io.BytesIO(res.content)).load()
    assert px[55, 55] == (0, 200, 0, 255) and px[65, 65] == (200, 0, 200, 255)
    assert px[105, 105][3] == 0

    # 2) hybrid status：layer_urls / boxes 足够前端构建层
    res = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid, "preview_algorithm": "hybrid"})
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["status"] == "ready" and d["key"] == HYB_A and d["preview_algorithm"] == "hybrid"
    assert set(d["layer_urls"]) == {"layers/01.png", "layers/02.png"}
    for path, url in d["layer_urls"].items():
        assert url.startswith(f"{V1}/export-browser/whiten/layer?")
        decoded = unquote(url)
        assert "key=" + HYB_A in decoded and f"path={path}" in decoded
        assert "preview_algorithm=hybrid" in decoded
    boxes = d["boxes"]
    assert boxes[0]["algorithm"] == "hybrid-b" and boxes[0]["hybridKind"] == "b"
    assert boxes[0]["layer"] == "layers/01.png"
    assert boxes[0]["bbox"] == {"x0": 50, "y0": 50, "x1": 80, "y1": 80}
    assert boxes[0]["layer_category"] == "bubble"
    assert boxes[1]["algorithm"] == "hybrid-a" and boxes[1]["hybridKind"] == "a"
    assert boxes[1]["layer_category"] == "text"
    assert d["manifest"]["boxes"][1]["layer_category"] == "text"
    # 默认 Safe 查询看不到 hybrid 缓存
    assert api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid}).json()["status"] == "none"

    # 3) layer_urls 直接取层（带 preview_algorithm=hybrid）；响应头标明 hybrid 来源
    for path, url in d["layer_urls"].items():
        r = api.get(url.replace(V1, "", 1))
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("image/png")
        assert r.content == (hroot / path).read_bytes()
        assert r.headers["x-whiten-layer-source"] == "hybrid"
        assert r.headers["x-whiten-cache-key"] == HYB_A
    # 不带 preview_algorithm=hybrid 兜底也按 key 命中 hybrid
    r = api.get("/export-browser/whiten/layer", params={"project_id": pid, "file_id": fid, "key": HYB_A, "path": "layers/01.png"})
    assert r.status_code == 200 and r.content == (hroot / "layers/01.png").read_bytes()
    assert r.headers["x-whiten-layer-source"] == "hybrid"
    # preview_algorithm=safe 仍可按 key 命中 hybrid（key 是实际依据）
    r = api.get("/export-browser/whiten/layer", params={"project_id": pid, "file_id": fid, "key": HYB_A, "path": "layers/02.png", "preview_algorithm": "safe"})
    assert r.status_code == 200 and r.headers["x-whiten-layer-source"] == "hybrid"


def test_compose_mixed_validation_and_layer_security(api: Api, app):
    """R27：逐层 key/source 校验、缺缓存、stale、路径越界、manifest 白名单、层数上限。"""
    fx = _mixed_compose_fixture(api, app)
    pid, fid = fx["pid"], fx["fid"]
    base = {"project_id": pid, "file_id": fid}

    # 逐层 key 非法 / 未知 / 缺缓存
    res = api.post("/export-browser/whiten/compose", json={**base, "layers": [{"source": "safe", "id": "safe:1|框内", "key": "x"}]})
    assert res.status_code == 422 and res.json()["code"] == "WHITEN_KEY_INVALID"
    res = api.post("/export-browser/whiten/compose", json={**base, "layers": [{"source": "hybrid", "id": "hybrid:1|框内", "key": "x"}]})
    assert res.status_code == 422 and res.json()["code"] == "WHITEN_KEY_INVALID"
    res = api.post("/export-browser/whiten/compose", json={**base, "layers": [{"source": "safe", "id": "safe:1|框内", "key": "d" * 64}]})
    assert res.status_code == 404 and res.json()["code"] == "WHITEN_CACHE_NOT_FOUND"
    res = api.post("/export-browser/whiten/compose", json={**base, "layers": [{"source": "hybrid", "id": "hybrid:1|框内", "key": "d" * 64}]})
    assert res.status_code == 404 and res.json()["code"] == "WHITEN_CACHE_NOT_FOUND"
    # 顶层 key 兼容：非法仍 422；未知仍 404
    res = api.post("/export-browser/whiten/compose", json={**base, "key": "x", "layers": []})
    assert res.status_code == 422 and res.json()["code"] == "WHITEN_KEY_INVALID"
    res = api.post("/export-browser/whiten/compose", json={**base, "key": "d" * 64, "layers": []})
    assert res.status_code == 404

    # hybrid 路径越界 / 非 layers 路径 → 422（不会读到 manifest/overlay）
    for path in ("../manifest.json", "overlay.png", "layers/../../manifest.json", "layers\\01.png", "/etc/passwd"):
        res = api.post("/export-browser/whiten/compose", json={**base, "layers": [{"source": "hybrid", "key": HYB_A, "path": path}]})
        assert res.status_code == 422, (path, res.status_code, res.text)
        assert res.json()["code"] == "WHITEN_LAYER_PATH_INVALID"
    # 格式合法但不在 manifest 白名单 / 解析不到层
    res = api.post("/export-browser/whiten/compose", json={**base, "layers": [{"source": "hybrid", "key": HYB_A, "path": "layers/99.png"}]})
    assert res.status_code == 404 and res.json()["code"] == "WHITEN_LAYER_NOT_FOUND"
    res = api.post("/export-browser/whiten/compose", json={**base, "layers": [{"source": "hybrid", "key": HYB_A, "id": "hybrid:9|框内"}]})
    assert res.status_code == 404 and res.json()["code"] == "WHITEN_LAYER_NOT_FOUND"
    res = api.post("/export-browser/whiten/compose", json={**base, "layers": [{"source": "hybrid", "key": HYB_A}]})
    assert res.status_code == 404 and res.json()["code"] == "WHITEN_LAYER_NOT_FOUND"
    # 只有 Safe 缓存、没有 hybrid 缓存 → 404（不拿 Safe 充数）
    fx_safe_only = make_page(api, app, png_rgb((120, 120)), [], name="safe-only.png")
    write_safe_cache(
        app, fx_safe_only, key=SAFE_A, width=120, height=120,
        boxes=[{"index": 1, "label_key": "1|框内", "algorithm": "bubble", "layer": "layers/01.png"}],
        layers=[{"path": "layers/01.png", "label_key": "1|框内", "index": 1, "left": 10, "top": 10, "width": 20, "height": 20,
                 "_png": png_rgba((20, 20), (255, 0, 0, 255))}],
    )
    res = api.post("/export-browser/whiten/compose", json={
        "project_id": fx_safe_only["pid"], "file_id": fx_safe_only["fid"],
        "layers": [{"source": "hybrid", "id": "hybrid:1|框内"}],
    })
    assert res.status_code == 404 and res.json()["code"] == "WHITEN_CACHE_NOT_FOUND"
    # 层数上限保持 256
    too_many = [{"source": "safe", "id": "safe:1|框内", "key": SAFE_A}] * 257
    res = api.post("/export-browser/whiten/compose", json={**base, "layers": too_many})
    assert res.status_code == 422 and res.json()["code"] == "WHITEN_COMPOSE_TOO_MANY_LAYERS"

    # manifest layers 里被篡改的越界路径 → 422（白名单也必须是合法 layers/*.png）
    write_hybrid_cache(
        app, fx, key=HYB_C, width=200, height=200,
        boxes=[hybrid_box("1|框内", index=1, layer="layers/01.png")],
        layers=[hybrid_layer("layers/01.png", left=10, top=10, size=(20, 20))],
    )
    cpath = app.state.storage.root / "cache" / "export_browser" / "whiten-hybrid" / HYB_C / "manifest.json"
    cman = json.loads(cpath.read_text(encoding="utf-8"))
    cman["layers"][0]["path"] = "../manifest.json"
    cpath.write_text(json.dumps(cman, ensure_ascii=False), encoding="utf-8")
    res = api.post("/export-browser/whiten/compose", json={
        **base, "layers": [{"source": "hybrid", "key": HYB_C, "id": "hybrid:1|框内"}],
    })
    assert res.status_code == 422 and res.json()["code"] == "WHITEN_LAYER_PATH_INVALID"

    # 逐层 stale：hybrid / Safe 任一 key 对应的原图 sha 不符 → 409
    hb = app.state.storage.root / "cache" / "export_browser" / "whiten-hybrid" / HYB_B / "manifest.json"
    hman = json.loads(hb.read_text(encoding="utf-8"))
    hman["image"]["sha256"] = "0" * 64
    hb.write_text(json.dumps(hman, ensure_ascii=False), encoding="utf-8")
    res = api.post("/export-browser/whiten/compose", json={
        **base, "layers": [{"source": "hybrid", "key": HYB_B, "id": "hybrid:1|框内"}],
    })
    assert res.status_code == 409 and res.json()["code"] == "WHITEN_CACHE_STALE"
    # hybrid layer 端点 stale 同样 409
    r = api.get("/export-browser/whiten/layer", params={"project_id": pid, "file_id": fid, "key": HYB_B, "path": "layers/01.png"})
    assert r.status_code == 409 and r.json()["code"] == "WHITEN_CACHE_STALE"
    sp = app.state.storage.root / "cache" / "export_browser" / "whiten" / SAFE_B / "manifest.json"
    sman = json.loads(sp.read_text(encoding="utf-8"))
    sman["image"]["sha256"] = "0" * 64
    sp.write_text(json.dumps(sman, ensure_ascii=False), encoding="utf-8")
    res = api.post("/export-browser/whiten/compose", json={
        **base, "layers": [{"source": "safe", "key": SAFE_B, "id": "safe:1|框内"}],
    })
    assert res.status_code == 409 and res.json()["code"] == "WHITEN_CACHE_STALE"

    # hybrid layer 端点：key/path 校验（key 非法/未知、路径越界、白名单外）
    for params, code in (
        ({"key": "x", "path": "layers/01.png"}, 422),
        ({"key": "d" * 64, "path": "layers/01.png"}, 404),
        ({"key": HYB_A, "path": "../manifest.json"}, 422),
        ({"key": HYB_A, "path": "overlay.png"}, 422),
        ({"key": HYB_A, "path": "layers/99.png"}, 404),
        ({"key": HYB_A}, 422),
    ):
        r = api.get("/export-browser/whiten/layer", params={"project_id": pid, "file_id": fid, **params})
        assert r.status_code == code, (params, r.status_code, r.text)


# ---------------------------------------------------------------------------
# generative 接口
# ---------------------------------------------------------------------------


def _gen_page(api: Api, app) -> dict:
    boxes = [
        (norm_box(120, 150, 260, 280, 500, 500), "高置信目标"),
        (norm_box(300, 100, 316, 112, 500, 500), "极小目标"),
        (norm_box(0, 300, 40, 360, 500, 500), "贴边目标"),
    ]
    return make_page(api, app, make_text_png(), boxes, name="gen.png")


def _require_lama(monkeypatch) -> None:
    monkeypatch.delenv(whiten_generative.ENV_MODEL, raising=False)
    info = whiten_generative.model_info()
    if not info["ready"]:
        pytest.skip(f"LaMa-Manga fp16 模型/onnxruntime 不可用：{info}")


def test_generative_low_confidence_needs_confirm_without_model(api: Api, app, monkeypatch, tmp_path):
    fx = _gen_page(api, app)
    pid, fid = fx["pid"], fx["fid"]
    # 指向不存在的模型：低置信仅返回确认、不触发推理/模型加载
    monkeypatch.setenv(whiten_generative.ENV_MODEL, str(tmp_path / "no-such-lama.onnx"))
    res = api.post(
        "/export-browser/whiten/generative",
        json={"project_id": pid, "file_id": fid, "targets": [{"label_key": "2|框内", "index": 2}]},
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["ok"] is True and d["generated"] == [] and d["cached"] == []
    assert d["generative_layers"] == []
    assert [n["label_key"] for n in d["needs_confirm"]] == ["2|框内"]
    assert d["needsMaskConfirm"] == d["needs_confirm"]
    assert d["confirm_required"] is True
    assert "tiny_box" in d["needs_confirm"][0]["reasons"]
    assert d["needs_confirm"][0]["needsMaskConfirm"] is True
    assert [s["label_key"] for s in d["skipped"]] == ["2|框内"]
    assert d["skipped"][0]["reason"] == "needs_confirm"
    assert d["generative_model"]["available"] is False
    # 未确认时不落盘
    gen_dir = app.state.storage.root / "cache" / "export_browser" / "whiten-generative" / pid / fid
    assert not gen_dir.exists()

    # 高置信目标需要模型 → 422 LAMA_MODEL_MISSING（带 expected_paths）
    res = api.post(
        "/export-browser/whiten/generative",
        json={"project_id": pid, "file_id": fid, "targets": [{"label_key": "1|框内", "index": 1}]},
    )
    assert res.status_code == 422
    err = res.json()
    assert err["code"] == "LAMA_MODEL_MISSING" and err["expected_paths"] and err["env"] == "MOEFLOW_LAMA_MODEL"

    # 客户端标记 needs_confirm 的高置信目标：未确认只返回确认项（含 client_flagged）
    res = api.post(
        "/export-browser/whiten/generative",
        json={"project_id": pid, "file_id": fid, "targets": [{"label_key": "1|框内", "index": 1, "needs_confirm": True}]},
    )
    assert res.status_code == 200, res.text
    item = res.json()["needs_confirm"][0]
    assert item["label_key"] == "1|框内" and "client_flagged" in item["reasons"]
    assert res.json()["generated"] == []


def test_generative_unknown_targets_and_validation(api: Api, app, monkeypatch, tmp_path):
    fx = _gen_page(api, app)
    pid, fid = fx["pid"], fx["fid"]
    monkeypatch.setenv(whiten_generative.ENV_MODEL, str(tmp_path / "no-such-lama.onnx"))
    # targets 空且非 auto → 422
    res = api.post("/export-browser/whiten/generative", json={"project_id": pid, "file_id": fid, "targets": []})
    assert res.status_code == 422 and res.json()["code"] == "GENERATIVE_TARGETS_REQUIRED"
    # 不存在目标 → skipped target_not_found；不触发推理
    res = api.post(
        "/export-browser/whiten/generative",
        json={"project_id": pid, "file_id": fid, "targets": [{"label_key": "99|框内", "index": 99}]},
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["skipped"] == [{"label_key": "99|框内", "index": 99, "reason": "target_not_found"}]
    assert d["generated"] == [] and d["needs_confirm"] == []
    # 重复目标 → duplicate_target（只保留一个）
    res = api.post(
        "/export-browser/whiten/generative",
        json={
            "project_id": pid,
            "file_id": fid,
            "targets": [{"label_key": "2|框内"}, {"label_key": "2|框内"}],
        },
    )
    assert res.status_code == 200
    reasons = sorted(s["reason"] for s in res.json()["skipped"])
    assert reasons == ["duplicate_target", "needs_confirm"]
    # 不存在项目/文件
    res = api.post(
        "/export-browser/whiten/generative",
        json={"project_id": MISSING_PID, "file_id": fid, "targets": [{"label_key": "1|框内"}]},
    )
    assert res.status_code == 404


def test_generative_auto_candidates_with_safe_layers(api: Api, app, monkeypatch, tmp_path):
    fx = make_page(
        api,
        app,
        make_text_png(),
        [
            (norm_box(120, 150, 260, 280), "已有 Safe 层"),
            (norm_box(300, 100, 316, 112), "建议生成式（极小）"),
        ],
        name="auto.png",
    )
    pid, fid = fx["pid"], fx["fid"]
    # Safe 缓存：只有 1|框内 有确定性层 → 候选 = 2|框内
    write_safe_cache(
        app,
        fx,
        boxes=[{"index": 1, "label_key": "1|框内", "algorithm": "bubble", "layer": "layers/01.png"}],
        layers=[{"path": "layers/01.png", "label_key": "1|框内", "index": 1, "left": 120, "top": 150, "width": 10, "height": 10,
                 "_png": png_rgb((10, 10))}],
    )
    d = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid}).json()
    assert [c["label_key"] for c in d["generative_candidates"]] == ["2|框内"]
    assert d["generative_candidates"][0]["suggested"] is True
    assert d["layer_urls"].keys() == {"layers/01.png"}

    # auto=true 且 targets 省略 → 自动取候选；极小目标低置信 → 不自动生成、仍需确认
    monkeypatch.setenv(whiten_generative.ENV_MODEL, str(tmp_path / "no-such-lama.onnx"))
    res = api.post(
        "/export-browser/whiten/generative",
        json={"project_id": pid, "file_id": fid, "auto": True},
    )
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["auto"] is True
    assert out["generated"] == [] and out["cached"] == []
    assert [n["label_key"] for n in out["needs_confirm"]] == ["2|框内"]
    assert [c["label_key"] for c in out["candidates"]] == ["2|框内"]


def test_generative_real_lama_flow(api: Api, app, monkeypatch):
    _require_lama(monkeypatch)
    fx = _gen_page(api, app)
    pid, fid = fx["pid"], fx["fid"]
    gen_dir = app.state.storage.root / "cache" / "export_browser" / "whiten-generative" / pid / fid
    manifest_path = gen_dir / "manifest.json"

    # 1) 不带 confirm：高置信生成，低置信（极小/贴边）进 needs_confirm
    res = api.post(
        "/export-browser/whiten/generative",
        json={
            "project_id": pid,
            "file_id": fid,
            "targets": [
                {"label_key": "1|框内", "index": 1},
                {"label_key": "2|框内", "index": 2},
                {"label_key": "3|框内", "index": 3},
            ],
        },
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["generated"] == ["gen:1|框内:lama-manga-fp16"]
    assert d["cached"] == []
    assert sorted(n["label_key"] for n in d["needs_confirm"]) == ["2|框内", "3|框内"]
    assert d["needsMaskConfirm"] == d["needs_confirm"]
    tiny = next(n for n in d["needs_confirm"] if n["label_key"] == "2|框内")
    edge = next(n for n in d["needs_confirm"] if n["label_key"] == "3|框内")
    assert "tiny_box" in tiny["reasons"]
    assert {"edge_touching", "mask_touches_edge"} & set(edge["reasons"])
    assert d["windows"] == 1 and d["inference_ms"] >= 0
    # 高置信层已在 generative_layers 中（含 url）
    assert [g["id"] for g in d["generative_layers"]] == ["gen:1|框内:lama-manga-fp16"]
    layer = d["generative_layers"][0]
    assert layer["target_label_key"] == "1|框内" and layer["category"] == "generative"
    assert layer["model"] == "lama-manga-fp16" and layer["url"].startswith(f"{V1}/export-browser/whiten/layer?")
    assert layer["path"].startswith("layers/gen_") and layer["low_confidence"] is False
    png_path = gen_dir / layer["path"]
    assert png_path.is_file()
    assert hashlib.sha256(png_path.read_bytes()).hexdigest() == layer["sha256"]

    # 落盘 manifest（导出侧读取）
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema"] == whiten_layers.GENERATIVE_SCHEMA
    assert manifest["project_id"] == pid and manifest["file_id"] == fid and manifest["file_name"] == "gen.png"
    assert manifest["image"]["sha256"] == fx["sha"]
    assert manifest["model"]["id"] == "lama-manga-fp16" and manifest["model"]["sha256"]
    assert [l["id"] for l in manifest["layers"]] == ["gen:1|框内:lama-manga-fp16"]
    assert whiten_layers.read_generative_manifest(app.state.storage.root, pid, fid, expected_image_sha=fx["sha"])["layers"]

    # 层 PNG：RGBA 透明底，alpha 像素 = mask_px
    img = Image.open(io.BytesIO(png_path.read_bytes()))
    assert img.mode == "RGBA" and img.size == (layer["width"], layer["height"])
    assert int((img.getchannel("A").point(lambda v: 1 if v > 0 else 0)).histogram()[1]) == layer["mask_px"]
    assert layer["mask_px"] > 0
    # 层 URL 可取
    res = api.get(layer["url"].replace(V1, ""))
    assert res.status_code == 200 and res.content == png_path.read_bytes()

    # 2) auto=true：高置信已在缓存 → cached；低置信仍不自动跑（即使有 confirm 也不跑）
    res = api.post(
        "/export-browser/whiten/generative",
        json={"project_id": pid, "file_id": fid, "auto": True, "confirm": True},
    )
    assert res.status_code == 200, res.text
    d2 = res.json()
    assert d2["generated"] == [] and d2["cached"] == ["gen:1|框内:lama-manga-fp16"]
    assert sorted(n["label_key"] for n in d2["needs_confirm"]) == ["2|框内", "3|框内"]
    assert d2["windows"] == 0 and d2["cached"]
    assert [c["label_key"] for c in d2["candidates"]] == ["1|框内", "2|框内", "3|框内"]

    # 3) confirm=true + 低置信目标 → 生成；needs_confirm 清空
    res = api.post(
        "/export-browser/whiten/generative",
        json={
            "project_id": pid,
            "file_id": fid,
            "confirm": True,
            "targets": [{"label_key": "2|框内", "index": 2}, {"label_key": "3|框内", "index": 3}],
        },
    )
    assert res.status_code == 200, res.text
    d3 = res.json()
    assert sorted(d3["generated"]) == ["gen:2|框内:lama-manga-fp16", "gen:3|框内:lama-manga-fp16"]
    assert d3["needs_confirm"] == [] and d3["confirm_required"] is False
    assert len(d3["generative_layers"]) == 3
    by_id = {g["id"]: g for g in d3["generative_layers"]}
    assert by_id["gen:2|框内:lama-manga-fp16"]["low_confidence"] is True
    assert "tiny_box" in by_id["gen:2|框内:lama-manga-fp16"]["reasons"]
    assert by_id["gen:2|框内:lama-manga-fp16"]["confirmed"] is True

    # 4) 再带全部目标 + confirm → 全部缓存命中（幂等，不重跑）
    res = api.post(
        "/export-browser/whiten/generative",
        json={
            "project_id": pid,
            "file_id": fid,
            "confirm": True,
            "targets": [{"label_key": f"{i}|框内"} for i in (1, 2, 3)],
        },
    )
    d4 = res.json()
    assert d4["generated"] == [] and len(d4["cached"]) == 3 and d4["windows"] == 0

    # 5) status 读回 3 层（含 url）
    status = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid}).json()
    assert status["status"] == "none" and status["layer_urls"] == {}
    assert sorted(g["id"] for g in status["generative_layers"]) == [
        "gen:1|框内:lama-manga-fp16", "gen:2|框内:lama-manga-fp16", "gen:3|框内:lama-manga-fp16",
    ]
    for g in status["generative_layers"]:
        assert api.get(g["url"].replace(V1, "")).status_code == 200
    assert [c["label_key"] for c in status["generative_candidates"]] == ["1|框内", "2|框内", "3|框内"]

    # 6) compose 生成式层（无 Safe 缓存，key 省略）：透明底 + 掩膜像素被填充
    comp = api.post(
        "/export-browser/whiten/compose",
        json={
            "project_id": pid,
            "file_id": fid,
            "layers": [{"id": g["id"], "source": "generative", "path": g["path"]} for g in status["generative_layers"]],
        },
    )
    assert comp.status_code == 200, comp.text
    canvas = Image.open(io.BytesIO(comp.content))
    assert canvas.size == (500, 500) and canvas.mode == "RGBA"
    alpha = canvas.getchannel("A")
    assert alpha.getextrema()[0] == 0 and alpha.getextrema()[1] > 0
    # 高置信层的框内中心附近应被填充（alpha > 0）
    assert alpha.getpixel((160, 200)) > 0

    # 7) force 重新生成高置信目标 → 重跑 1 窗口
    res = api.post(
        "/export-browser/whiten/generative",
        json={"project_id": pid, "file_id": fid, "force": True, "targets": [{"label_key": "1|框内", "index": 1}]},
    )
    assert res.status_code == 200, res.text
    d7 = res.json()
    assert d7["generated"] == ["gen:1|框内:lama-manga-fp16"] and d7["windows"] == 1
    assert len(d7["generative_layers"]) == 3

    # 8) 生成式缓存清除（不动 state / 不改 safe）；再 status → 空
    state = {"version": 1, "master": True, "layers": {}, "orderByTarget": {}, "selectedTargets": []}
    assert api.put("/export-browser/whiten/state", json={"project_id": pid, "file_id": fid, "state": state}).status_code == 200
    res = api.delete("/export-browser/whiten/generative", params={"project_id": pid, "file_id": fid})
    assert res.status_code == 200 and res.json()["removed"] is True
    assert not gen_dir.exists()
    assert api.get("/export-browser/whiten/state", params={"project_id": pid, "file_id": fid}).json()["state"] == state
    status = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid}).json()
    assert status["generative_layers"] == []
    # 层 URL 此时 404
    res = api.get(layer["url"].replace(V1, ""))
    assert res.status_code == 404


def test_real_safe_cache_layer_urls_and_stale_status(api: Api, app):
    """真实 psd-studio Safe 缓存：layer_urls 指向真实 layers/NN.png；stale 状态仍用旧 manifest.key。"""
    from moeflow_client import psd_export

    try:
        psd_export.resolve_psd_env(data_dir=app.state.storage.root)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"本机无 Node/psd-studio，跳过真实 Safe 缓存集成：{exc}")

    img = Image.new("RGB", (900, 700), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    dr.ellipse([240, 210, 660, 490], outline=(0, 0, 0), width=6)
    for gx, gy, gw, gh in [(410, 335, 26, 34), (410, 375, 26, 10), (450, 335, 26, 34), (450, 375, 26, 10)]:
        dr.rectangle([gx, gy, gx + gw - 1, gy + gh - 1], fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    vertices = [0.28, 0.28, 0.72, 0.28, 0.72, 0.72, 0.28, 0.72]
    fx = make_page(api, app, buf.getvalue(), [(vertices, "テスト")], name="bubble.png")
    pid, fid = fx["pid"], fx["fid"]
    boxes = api.get(f"/workspace/files/{fid}/boxes").json()["boxes"]
    res = api.post(f"/sources/{boxes[0]['slid']}/translations", json={"content": "测试译文", "target_id": "zh-CN"})
    assert res.status_code == 200, res.text
    opts = {
        "autoWhiten": True, "autoWhitenGroups": "框内", "whitenAlgorithm": "bubble", "whitenFill": "bubble",
        "whitenLayerMode": "singleGroup", "overlayTolerance": 16, "whitenContract": 2, "whitenSeedPad": 4,
        "ppi": 0, "rasterText": True,
    }
    res = api.post("/export-browser/whiten/page", json={"project_id": pid, "file_id": fid, "export_options": opts})
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["status"] == "ready" and d["layers_count"] == 1, d
    layer = d["manifest"]["layers"][0]
    layer_urls = d["layer_urls"]
    assert set(layer_urls) == {layer["path"]}
    assert "key=" + d["key"] in layer_urls[layer["path"]]
    # boxes 补类别/建议（真实 manifest）
    assert d["boxes"][0]["layer_category"] == "bubble" and d["boxes"][0]["suggested_generative"] is False
    assert d["generative_candidates"] == []
    # 真实 layers/NN.png
    cache_dir = app.state.storage.root / "cache" / "export_browser" / "whiten" / d["key"]
    res = api.get(layer_urls[layer["path"]].replace(V1, "", 1))
    assert res.status_code == 200, res.text
    assert res.content == (cache_dir / layer["path"]).read_bytes()
    assert Image.open(io.BytesIO(res.content)).size == (layer["width"], layer["height"])

    # 设置变化 → stale：out["key"] 是新 key，manifest 是旧 key；layer_urls 必须用旧 key（能取到）
    res = api.post(
        "/export-browser/whiten/status",
        json={"project_id": pid, "file_id": fid, "export_options": {**opts, "overlayTolerance": 24}},
    )
    assert res.status_code == 200, res.text
    st = res.json()
    assert st["status"] == "stale" and st["key"] != d["key"] and st["manifest"]["key"] == d["key"]
    assert set(st["layer_urls"]) == {layer["path"]}
    assert "key=" + d["key"] in st["layer_urls"][layer["path"]]
    assert "key=" + st["key"] not in st["layer_urls"][layer["path"]]
    res = api.get(st["layer_urls"][layer["path"]].replace(V1, "", 1))
    assert res.status_code == 200 and res.content == (cache_dir / layer["path"]).read_bytes()

    # GET 无 options（最新缓存回退）也带 layer_urls
    gd = api.get("/export-browser/whiten/status", params={"project_id": pid, "file_id": fid}).json()
    assert gd["status"] == "ready" and set(gd["layer_urls"]) == {layer["path"]}
    assert api.get(gd["layer_urls"][layer["path"]].replace(V1, "", 1)).status_code == 200


# ---------------------------------------------------------------------------
# helper 单测
# ---------------------------------------------------------------------------


def test_layer_category_mapping_and_annotate():
    assert whiten_layers.layer_category({"layer": None, "algorithm": "skip"}) is None
    assert whiten_layers.layer_category({"layer": "layers/01.png", "algorithm": "skip"}) is None
    assert whiten_layers.layer_category({"layer": "layers/01.png", "algorithm": "bubble"}) == "bubble"
    assert whiten_layers.layer_category({"layer": "layers/01.png", "algorithm": "text"}) == "text"
    assert whiten_layers.layer_category({"layer": "layers/01.png", "algorithm": "text", "fallback": "text"}) == "text"
    assert whiten_layers.layer_category({"layer": "layers/01.png", "algorithm": "text", "experiment": "ink-only-patch"}) == "dot"
    assert whiten_layers.layer_category({"layer": "layers/01.png", "algorithm": "text", "experimentalKind": "translucent"}) == "dot"
    assert whiten_layers.layer_category({"layer": "layers/01.png", "algorithm": "text", "experiment": "dark-bright-erase"}) == "solid"
    assert whiten_layers.layer_category({"layer": "layers/01.png", "algorithm": "text", "experiment": "solid-bg-fill"}) == "solid"
    assert whiten_layers.layer_category({"layer": "layers/01.png", "algorithm": "text", "experimentalKind": "flat-bg-auto-text"}) == "solid"
    assert whiten_layers.layer_category({"layer": "layers/01.png", "algorithm": "bubble", "experiment": "pattern-bubble-fill"}) == "bubble"
    # 旧 hybrid 层不丢
    assert whiten_layers.layer_category({"layer": "layers/01.png", "algorithm": "hybrid-b"}) == "bubble"
    # dot / solid 优先级高于 text
    assert whiten_layers.layer_category(
        {"layer": "layers/01.png", "algorithm": "text", "experiment": "dark-bright-erase", "experimentalKind": "screentone"}
    ) == "dot"

    manifest = {"boxes": [
        {"label_key": "1|框内", "algorithm": "bubble", "layer": "layers/01.png"},
        {"label_key": "2|框内", "algorithm": "skip", "layer": None},
    ], "layers": [{"path": "layers/01.png"}], "key": "k"}
    annotated = whiten_layers.annotate_boxes(manifest)
    assert annotated["key"] == "k" and len(annotated["layers"]) == 1
    assert annotated["boxes"][0]["layer_category"] == "bubble" and annotated["boxes"][0]["suggested_generative"] is False
    assert annotated["boxes"][1]["layer_category"] is None and annotated["boxes"][1]["suggested_generative"] is True
    # 不改输入
    assert "layer_category" not in manifest["boxes"][0]


def test_mask_glyph_halo_and_fallbacks():
    import numpy as np

    H, W = 400, 500
    gray = np.full((H, W), 255, np.uint8)
    gray[100:130, 100:120] = 0
    gray[100:110, 130:150] = 0
    mask, stats = whiten_generative.build_mask(gray, [80, 80, 170, 150], dilate=11)
    assert mask.dtype == bool and mask.shape == (H, W)
    assert stats["fallback"] is None and stats["comps_kept"] == 2 and stats["comps_dropped"] == 0
    assert stats["comps_total"] == 2 and stats["ink_px"] == 20 * 30 + 20 * 10
    assert mask[100, 100] and mask[100, 140]          # 字形像素被掩膜
    assert mask[89, 100]                               # 11px 膨胀（字形上缘 100 → 89）
    assert not mask[5, 5]                              # 远处不掩膜
    assert stats["mask_bbox"] == [89, 89, 161, 141]
    assert stats["coverage"] > 0
    assert whiten_generative.assess_confidence([80, 80, 170, 150], stats, page_width=W, page_height=H) == []

    # 白描边 halo 被拒绝（暗底暗字）→ 回退全部暗字形；仍低置信
    dark_bg = np.full((H, W), 30, np.uint8)
    dark_bg[100:130, 100:120] = 120
    mask2, stats2 = whiten_generative.build_mask(dark_bg, [80, 80, 170, 150])
    assert stats2["fallback"] == "halo_rejected" and stats2["comps_kept"] == 0 and stats2["comps_dropped"] == 1
    assert mask2[100, 100] and stats2["mask_px"] > 0
    reasons = whiten_generative.assess_confidence([80, 80, 170, 150], stats2, page_width=W, page_height=H)
    assert "halo_filter_rejected" in reasons

    # 无字形 → 框矩形回退
    blank = np.full((H, W), 255, np.uint8)
    mask3, stats3 = whiten_generative.build_mask(blank, [80, 80, 170, 150])
    assert stats3["fallback"] == "bbox" and mask3[80:150, 80:170].all()
    assert int(mask3.sum()) == (170 - 80) * (150 - 80)
    reasons = whiten_generative.assess_confidence([80, 80, 170, 150], stats3, page_width=W, page_height=H)
    assert {"mask_from_bbox", "mask_coverage_large"} <= set(reasons)

    # 极小 / 贴边 / 掩膜触边
    assert "tiny_box" in whiten_generative.assess_confidence([10, 10, 22, 20], stats, page_width=W, page_height=H)
    tiny_box = whiten_generative.assess_confidence(
        [10, 10, 30, 30], {**stats, "mask_bbox": [10, 10, 30, 30]}, page_width=W, page_height=H
    )
    assert "tiny_box" in tiny_box
    edge = whiten_generative.assess_confidence([0, 10, 60, 80], stats, page_width=W, page_height=H)
    assert "edge_touching" in edge
    touch = whiten_generative.assess_confidence(
        [10, 10, 60, 80], {**stats, "mask_bbox": [0, 10, 60, 80]}, page_width=W, page_height=H
    )
    assert "mask_touches_edge" in touch
    # 客户端标记
    flagged = whiten_generative.assess_confidence(
        [80, 80, 170, 150], stats, page_width=W, page_height=H, extra_reasons=["client_flagged"]
    )
    assert flagged == ["client_flagged"]


def test_targets_resolve_and_candidates():
    labels = [
        {"i": 1, "group": "框内", "contents": "一", "font": {"box": [0.1, 0.2, 0.3, 0.4]}},
        {"i": 2, "group": "框内", "contents": "二", "font": {"box": [0.5, 0.5, 0.7, 0.7]}},
        {"i": 2, "group": "框外", "contents": "三", "font": {"box": [0.8, 0.8, 0.9, 0.9]}},
    ]
    targets = whiten_generative.page_targets(labels, 1000, 500)
    assert [t["label_key"] for t in targets] == ["1|框内", "2|框内", "2|框外"]
    assert targets[0]["bbox"] == [100, 100, 300, 200]
    assert targets[0]["text"] == "一" and targets[0]["index"] == 1

    manifest = {"boxes": [
        {"label_key": "1|框内", "layer": "layers/01.png", "algorithm": "bubble"},
        {"label_key": "2|框内", "layer": None, "algorithm": "skip"},
    ]}
    cands = whiten_generative.suggest_candidates(targets, manifest)
    assert [c["label_key"] for c in cands] == ["2|框内", "2|框外"]
    assert all(c["suggested"] is True and c["has_safe_layer"] is False for c in cands)
    # 无 manifest → 全部候选
    assert [c["label_key"] for c in whiten_generative.suggest_candidates(targets, None)] == [
        "1|框内", "2|框内", "2|框外",
    ]

    # 匹配：label_key 优先；index 同号多框优先框内；缺失/重复报告
    resolved, invalid = whiten_generative.resolve_targets(
        targets,
        [
            {"label_key": "1|框内"},
            {"label_key": "2|框外"},
            {"label_key": "2|框内", "needs_confirm": True},
            {"index": 2},
            {"label_key": "1|框内"},
            {"label_key": "9|框内"},
        ],
    )
    assert [r["label_key"] for r in resolved] == ["1|框内", "2|框外", "2|框内"]
    assert resolved[-1]["needs_confirm_hint"] is True and resolved[0]["needs_confirm_hint"] is False
    assert sorted(i["reason"] for i in invalid) == ["duplicate_target", "duplicate_target", "target_not_found"]
    # 显式 label_key 不存在时不回退 index（避免旧页/错页误配）；index-only 仍可匹配
    resolved_bad, invalid_bad = whiten_generative.resolve_targets(
        targets, [{"label_key": "9|框内", "index": 1}]
    )
    assert resolved_bad == [] and [i["reason"] for i in invalid_bad] == ["target_not_found"]
    resolved_idx, _ = whiten_generative.resolve_targets(targets, [{"index": 2}])
    assert [r["label_key"] for r in resolved_idx] == ["2|框内"]


def test_model_path_resolution(monkeypatch, tmp_path):
    monkeypatch.delenv(whiten_generative.ENV_MODEL, raising=False)
    candidates = whiten_generative.model_candidates(tmp_path / "data")
    assert candidates[0] == Path(whiten_generative.__file__).resolve().parents[2] / "models" / "lama-manga" / "lama-manga_fp16.onnx"
    assert candidates[1] == tmp_path / "data" / "models" / "lama-manga" / "lama-manga_fp16.onnx"
    info = whiten_generative.model_info(tmp_path / "data")
    assert info["id"] == "lama-manga-fp16" and info["file"] == "lama-manga_fp16.onnx"
    assert isinstance(info["ready"], bool) and info["expected_paths"] == [str(p) for p in candidates]

    # env 显式指定（存在 → 选中；不存在 → LAMA_MODEL_MISSING，只查 env）
    model = tmp_path / "my-lama.onnx"
    model.write_bytes(b"not-a-real-model")
    monkeypatch.setenv(whiten_generative.ENV_MODEL, str(model))
    assert whiten_generative.model_candidates(tmp_path / "data") == [model]
    assert whiten_generative.resolve_model_path(tmp_path / "data") == model
    assert whiten_generative.model_info()["available"] is True
    monkeypatch.setenv(whiten_generative.ENV_MODEL, str(tmp_path / "missing.onnx"))
    with pytest.raises(whiten_generative.GenerativeError) as excinfo:
        whiten_generative.resolve_model_path()
    err = excinfo.value
    assert err.code == "LAMA_MODEL_MISSING" and err.status == 422
    assert err.extra["expected_paths"] == [str(tmp_path / "missing.onnx")]


def test_state_and_generative_path_helpers(tmp_path):
    root = tmp_path / "data"
    assert whiten_layers.state_file(root, "p_x", "f_y") == (
        root / "cache" / "export_browser" / "whiten-state" / "p_x" / "f_y.json"
    )
    assert whiten_layers.generative_page_dir(root, "p_x", "f_y") == (
        root / "cache" / "export_browser" / "whiten-generative" / "p_x" / "f_y"
    )
    for bad in ("..", "../x", "a/b", "", "."):
        with pytest.raises(ValueError):
            whiten_layers.state_file(root, bad, "f_y")
    assert not whiten_layers.is_layer_rel_path("../manifest.json")
    assert not whiten_layers.is_layer_rel_path("layers/../x.png")
    assert not whiten_layers.is_layer_rel_path("overlay.png")
    assert not whiten_layers.is_layer_rel_path("C:\\x\\layers\\01.png")
    assert whiten_layers.is_layer_rel_path("layers/01.png")
    assert whiten_layers.is_layer_rel_path("layers/gen_0123456789ab.png")
    # 裸 state 兼容读取
    path = whiten_layers.state_file(root, "p_x", "f_y")
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = {"version": 1, "master": True, "layers": {}, "orderByTarget": {}, "categories": {}}
    path.write_text(json.dumps(raw), encoding="utf-8")
    envelope = whiten_layers.read_whiten_state(root, "p_x", "f_y")
    assert envelope["state"] == raw and envelope["schema"] == whiten_layers.STATE_SCHEMA
    assert whiten_layers.read_whiten_state(root, "p_missing", "f_y") is None


def test_r28_generative_support_mask_filters_corner_art(tmp_path):
    """R28：生成掩膜在膨胀前按支撑域过滤角部速度线，保留文字区。"""
    import numpy as np
    import cv2

    arr = np.zeros((100, 100, 4), dtype=np.uint8)
    arr[:, :, :3] = 255
    arr[:, :, 3] = 255  # 支撑层：整层（文字支撑语义）
    support_png = tmp_path / "support.png"
    Image.fromarray(arr, "RGBA").save(support_png)
    masks = whiten_generative.build_support_masks(
        [{"label_key": "6|框内", "path": str(support_png), "bbox": [70, 50, 170, 150]}],
        240,
        180,
    )
    support = masks["6|框内"]
    assert support.shape == (180, 240)
    assert support[70, 100] == 255
    assert support[40, 40] == 0

    # 合成页：白底 + 框内文字块 + 框四角速度线暗块（均在 ROI 内、不与文字连通）
    gray = np.full((180, 240), 255, dtype=np.uint8)
    bbox = [30, 30, 210, 150]
    for x0, y0, x1, y1 in ((90, 70, 110, 100), (120, 70, 140, 100)):
        gray[y0:y1, x0:x1] = 0
    corners = ((40, 40, 56, 56), (184, 40, 200, 56), (40, 124, 56, 140), (184, 124, 200, 140))
    for x0, y0, x1, y1 in corners:
        gray[y0:y1, x0:x1] = 0
    # 无支撑（旧行为）：四角暗块会被当字形（halo 通过）→ 掩膜覆盖角部
    old_mask, old_stats = whiten_generative.build_mask(gray, bbox, dilate=4)
    assert bool(old_mask[46, 46]) is True
    # 支撑域：四角暗块与支撑域重叠 0 → 膨胀前被丢弃；文字保留
    mask, stats = whiten_generative.build_mask(
        gray, bbox, dilate=4, support=support, support_pad=4
    )
    assert bool(mask[46, 46]) is False
    assert bool(mask[85, 100]) is True
    assert stats["comps_support_dropped"] >= 4
    assert stats["support_used"] is True
    assert int(mask.sum()) < int(old_mask.sum())
    # 支撑域过小/不可靠（<20% 候选保留）→ 忽略支撑，回到旧行为
    tiny = np.zeros((180, 240), dtype=np.uint8)
    tiny[70:72, 99:101] = 255
    kept_mask, kept_stats = whiten_generative.build_mask(
        gray, bbox, dilate=4, support=tiny, support_pad=0
    )
    assert int(kept_mask.sum()) == int(old_mask.sum())
    assert kept_stats["comps_support_dropped"] == 0

    # 图像亮区气泡检测：白气泡 + 内部文字 + 四角速度线 → 支撑只覆盖气泡内部
    bubble_img = np.full((180, 240), 255, dtype=np.uint8)
    cv2.circle(bubble_img, (120, 90), 58, 0, 4)
    for x0, y0, x1, y1 in ((10, 10, 24, 24), (216, 10, 230, 24), (10, 156, 24, 170), (216, 156, 230, 170)):
        bubble_img[y0:y1, x0:x1] = 0
    bubble_img[80:100, 100:120] = 0
    bsup = whiten_generative.build_bubble_support(bubble_img, [40, 30, 200, 150])
    assert bsup is not None
    assert int(bsup[90, 120]) > 0
    assert int(bsup[16, 16]) == 0
    # 层文件缺失：build_support_masks 跳过，不抛错
    assert whiten_generative.build_support_masks(
        [{"label_key": "6|框内", "path": str(tmp_path / "missing.png"), "bbox": [0, 0, 10, 10]}],
        240,
        180,
    ) == {}
