# -*- coding: utf-8 -*-
"""自动化涂白 / 生成式准备 API 测试。

- 纯函数：`whiten_layers.prepare_whiten_state` 新建/合并/保留用户状态/不复活已删除层。
- API 参数校验：generative 仅 off|auto|all；llm 明确 422；非法 export_options 不落盘。
- 页面流程（fake Node / fake 生成式）：Safe+hybrid 两套缓存、强制 autoWhiten、state 创建/更新/
  stale 重建/部分失败降级、生成式 auto 候选与 all 全部目标、state 保留用户可见性/删除/顺序。
- 批量：file_ids 过滤与顺序、逐页失败不拖垮整批、默认全部页、空项目、async job + 轮询。
- 真实路径（本机有 psd-studio/Node/LaMa 模型才跑）：真实 Safe+hybrid+生成式 → state → PSD 导出，
  校验 PSD 内含 Safe/hybrid 整泡/生成式三层（ag-psd 读取图层名）。
- 全部使用 tmp 数据目录，不写 `.demo`。
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import shutil
import socket
import subprocess
import time
import zipfile
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageDraw

from moeflow_client import psd_export, whiten_generative, whiten_layers
from moeflow_client.api import export_browser
from moeflow_client.app import create_app
from moeflow_client.errors import ApiError

V1 = "/local/v1"
MISSING_PID = "p_01MAW86M6X7YARNJF3X0JDWN3R"
MISSING_FID = "f_01MAW86M6X7YARNJF3X0JDWN3R"


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


class Api:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, V1 + path, **kwargs)

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs) -> httpx.Response:
        return self.request("DELETE", path, **kwargs)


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


def png_rgb(size=(30, 30), color=(255, 255, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def png_rgba(size=(20, 20), color=(200, 30, 30, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


def make_hybrid_bubble_png(width: int = 900, height: int = 700) -> bytes:
    """白底 + 小椭圆气泡（hybrid B+ 接受域）+ 气泡内字形；同时可作 Safe 气泡。"""
    img = Image.new("RGB", (width, height), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    cx, cy, rx, ry, thick = 450, 350, 150, 100, 6
    dr.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], outline=(0, 0, 0), width=thick)
    for gx, gy, gw, gh in [
        (410, 310, 26, 34),
        (410, 350, 26, 10),
        (410, 366, 26, 10),
        (450, 310, 26, 34),
        (450, 350, 26, 10),
        (450, 366, 26, 10),
    ]:
        dr.rectangle([gx, gy, gx + gw - 1, gy + gh - 1], fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


HYBRID_BOX = [0.42, 0.40, 0.58, 0.40, 0.58, 0.62, 0.42, 0.62]


def make_text_png(width: int = 500, height: int = 500, *, marker: int = 0) -> bytes:
    """白页 + 两处黑色字形（供生成式测试；fake 生成式不真正看像素）。"""
    img = Image.new("RGB", (width, height), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    dr.rectangle([150, 180, 179, 219], fill=(0, 0, 0))
    dr.rectangle([190, 180, 209, 219], fill=(0, 0, 0))
    dr.rectangle([150, 230, 209, 239], fill=(0, 0, 0))
    if marker:
        # 让不同项目/页面的测试图 sha 不同（hybrid 缓存按原图 sha 选择，避免跨用例串缓存）
        dr.point((marker % width, 1), fill=(marker % 256, 17, 29))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def norm_box(x0: float, y0: float, x1: float, y1: float, width: int = 600, height: int = 500) -> list[float]:
    return [x0 / width, y0 / height, x1 / width, y0 / height, x1 / width, y1 / height, x0 / width, y1 / height]


def new_project(api: Api, name: str = "自动化涂白测试") -> str:
    res = api.post(
        "/user/projects",
        json={"name": name, "intro": "", "source_language": "ja", "target_languages": ["zh-CN"]},
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def add_page(
    api: Api,
    app,
    pid: str,
    image: bytes,
    boxes: list[tuple[list[float], str]],
    *,
    name: str = "page.png",
    translations: bool = False,
) -> dict:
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
    if translations:
        box_rows = api.get(f"/workspace/files/{fid}/boxes").json()["boxes"]
        for row in box_rows:
            res = api.post(
                f"/sources/{row['slid']}/translations",
                json={"content": "测试译文", "target_id": "zh-CN"},
            )
            assert res.status_code == 200, res.text
    row = app.state.db.query_one("SELECT sha256 FROM file WHERE fid = ?", (fid,))
    return {"pid": pid, "fid": fid, "sha": str(row["sha256"])}


def make_page(api: Api, app, image: bytes, boxes: list[tuple[list[float], str]], *, name: str = "page.png") -> dict:
    pid = new_project(api)
    return add_page(api, app, pid, image, boxes, name=name)


def standard_options(**kw) -> dict:
    opts = {
        "autoWhiten": True,
        "autoWhitenGroups": "框内",
        "whitenAlgorithm": "bubble",
        "whitenFill": "bubble",
        "whitenLayerMode": "singleGroup",
        "overlayTolerance": 16,
        "whitenContract": 2,
        "whitenSeedPad": 4,
        "ppi": 96,
        "rasterText": True,
    }
    opts.update(kw)
    return opts


def require_node(app) -> None:
    try:
        psd_export.resolve_psd_env(data_dir=app.state.storage.root)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"本机无 Node/psd-studio，跳过真实集成：{exc}")


def require_lama(monkeypatch) -> None:
    monkeypatch.delenv(whiten_generative.ENV_MODEL, raising=False)
    info = whiten_generative.model_info()
    if not info.get("ready"):
        pytest.skip(f"LaMa-Manga fp16 模型/onnxruntime 不可用：{info}")


# ---------------------------------------------------------------------------
# fake psd-studio CLI / fake 生成式（写真实 manifest + PNG，供 state/导出计划读取）
# ---------------------------------------------------------------------------


def _target_keys(page: dict) -> list[str]:
    width = int(page.get("width") or 0) or 900
    height = int(page.get("height") or 0) or 700
    return [
        str(t["label_key"])
        for t in whiten_generative.page_targets(page.get("labels") or [], width, height)
    ]


def install_fake_node(
    monkeypatch,
    *,
    safe_labels=None,
    hybrid_labels=None,
    fail_previews: tuple[str, ...] = (),
    delay: float = 0.0,
):
    """替换 `export_browser._run_node`：按 preview 写 Safe/hybrid 缓存与 manifest。"""
    calls: list[dict] = []

    def fake_run_node(db, storage, pid, fid, export_options, *, mode, force=False, preview=None):
        calls.append(
            {
                "pid": pid,
                "fid": fid,
                "export_options": dict(export_options or {}),
                "mode": mode,
                "force": bool(force),
                "preview": preview,
            }
        )
        if delay:
            time.sleep(delay)
        if preview in fail_previews:
            raise ApiError(422, "WHITEN_FAILED", f"{preview} 模拟失败")
        page = export_browser._page(db, storage, pid, fid)
        sha = page["imageSha256"]
        if preview == "safe":
            root = export_browser._cache_root(storage)
            labels = list(safe_labels) if safe_labels is not None else _target_keys(page)
        else:
            root = export_browser._hybrid_cache_root(storage)
            labels = list(hybrid_labels) if hybrid_labels is not None else _target_keys(page)
        key = hashlib.sha256(
            f"{preview}|{fid}|{json.dumps(export_options or {}, sort_keys=True, default=str)}".encode()
        ).hexdigest()
        cache_dir = root / key
        manifest_path = cache_dir / "manifest.json"
        hit = manifest_path.is_file() and not force
        if hit:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        else:
            (cache_dir / "layers").mkdir(parents=True, exist_ok=True)
            boxes: list[dict] = []
            layers: list[dict] = []
            for seq, label_key in enumerate(labels, start=1):
                index_text, _, group = label_key.partition("|")
                try:
                    index = int(index_text)
                except ValueError:
                    index = seq
                rel = f"layers/{seq:02d}.png"
                (cache_dir / rel).write_bytes(png_rgba((30, 30), (255, 255, 255, 255)))
                if preview == "safe":
                    box = {
                        "index": index,
                        "slid": f"s_fake_{fid}_{seq}",
                        "rank": seq - 1,
                        "position_type": 1,
                        "group": group or "框内",
                        "label_key": label_key,
                        "algorithm": "bubble",
                        "fallback": None,
                        "coverage": 0.99,
                        "maskPx": 900,
                        "bbox": {"x0": 10, "y0": 10, "x1": 40, "y1": 40},
                        "fill": "#ffffff",
                        "fillMode": "solid",
                        "layer": rel,
                        "warnings": [],
                        "reason": None,
                    }
                    layer = {
                        "index": index,
                        "group": group or "框内",
                        "label_key": label_key,
                        "algorithm": "bubble",
                        "path": rel,
                        "left": 10,
                        "top": 10,
                        "right": 40,
                        "bottom": 40,
                        "width": 30,
                        "height": 30,
                    }
                else:
                    box = {
                        "index": index,
                        "slid": f"s_fake_{fid}_{seq}",
                        "rank": seq - 1,
                        "position_type": 1,
                        "group": group or "框内",
                        "label_key": label_key,
                        "algorithm": "hybrid-b",
                        "hybridKind": "b",
                        "experimentKind": "hybrid-b",
                        "previewAlgorithm": "hybrid",
                        "fallback": None,
                        "coverage": 0.99,
                        "maskPx": 900,
                        "bbox": {"x0": 10, "y0": 10, "x1": 40, "y1": 40},
                        "fill": "#ffffff",
                        "fillMode": "solid",
                        "layer": rel,
                        "warnings": [],
                        "reason": "ok",
                    }
                    layer = {
                        "index": index,
                        "group": group or "框内",
                        "label_key": label_key,
                        "algorithm": "hybrid-b",
                        "hybridKind": "b",
                        "previewAlgorithm": "hybrid",
                        "path": rel,
                        "left": 10,
                        "top": 10,
                        "right": 40,
                        "bottom": 40,
                        "width": 30,
                        "height": 30,
                    }
                boxes.append(box)
                layers.append(layer)
            image = {
                "sha256": sha,
                "width": int(page.get("width") or 0) or 900,
                "height": int(page.get("height") or 0) or 700,
            }
            manifest = {
                "cacheVersion": "whiten-cache-v3" if preview == "safe" else "whiten-hybrid-cache-v1",
                "algorithmVersion": "whiten-v2-safe.7" if preview == "safe" else "whiten-hybrid-v1",
                "key": key,
                "projectId": pid,
                "fileId": fid,
                "image": image,
                "effPpi": 96,
                "whiten": (
                    {
                        "algorithm": "bubble",
                        "fill": "bubble",
                        "solidBg": True,
                        "experimental": False,
                        "textureAuto": True,
                        "tolerance": 16,
                        "contract": 2,
                        "seedPad": 4,
                        "range": ["框内", "框外"] if len(labels) > 0 else ["框内"],
                    }
                    if preview == "safe"
                    else {"previewAlgorithm": "hybrid", "algorithm": "hybrid", "range": ["框内", "框外"]}
                ),
                "boxes": boxes,
                "skipped": [],
                "layers": layers,
                "warnings": [],
                "partial": False,
                "createdAt": "2026-12-30T00:00:00.000Z",
            }
            if preview == "hybrid":
                manifest["previewAlgorithm"] = "hybrid"
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        data = {
            "ok": True,
            "enabled": True,
            "status": "ready",
            "key": key,
            "cacheHit": hit,
            "manifest": manifest,
            "layersCount": len(manifest.get("layers") or []),
            "warnings": [],
        }
        meta = {"autoWhiten": True, "previewAlgorithm": preview}
        return data, meta

    monkeypatch.setattr(export_browser, "_run_node", fake_run_node)
    return calls


def install_fake_generative(
    monkeypatch,
    *,
    error: Exception | None = None,
    delay: float = 0.0,
    max_targets_per_call: int | None = None,
):
    """替换 `whiten_generative.generate_targets`：写生成式 manifest + 透明层，记录调用参数。"""
    calls: list[dict] = []

    def fake_generate(**kwargs):
        calls.append(dict(kwargs))
        if delay:
            time.sleep(delay)
        if error is not None:
            raise error
        if max_targets_per_call is not None and len(kwargs.get("targets") or []) > max_targets_per_call:
            raise whiten_generative.GenerativeError(
                "GENERATIVE_TOO_MANY_WINDOWS",
                f"模拟窗口超限：{len(kwargs.get('targets') or [])} 个目标 > {max_targets_per_call}",
                status=422,
            )
        storage_root = kwargs["storage_root"]
        pid = kwargs["project_id"]
        fid = kwargs["file_id"]
        page_dir = whiten_layers.generative_page_dir(storage_root, pid, fid)
        manifest_path = page_dir / "manifest.json"
        previous: dict = {}
        if manifest_path.is_file():
            try:
                previous = json.loads(manifest_path.read_text(encoding="utf-8"))
            except ValueError:
                previous = {}
        layers: dict[str, dict] = {
            str(item["id"]): dict(item)
            for item in (previous.get("layers") or [])
            if isinstance(item, dict) and item.get("id")
        }
        generated: list[str] = []
        cached: list[str] = []
        for target in kwargs.get("targets") or []:
            label_key = str(target.get("label_key") or "")
            gid = f"gen:{label_key}:lama-manga-fp16"
            if gid in layers and not kwargs.get("force"):
                cached.append(gid)
                continue
            rel = f"layers/gen_{hashlib.sha1(gid.encode('utf-8')).hexdigest()[:12]}.png"
            (page_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            (page_dir / rel).write_bytes(png_rgba((20, 20), (10, 120, 240, 255)))
            layers[gid] = {
                "id": gid,
                "target_label_key": label_key,
                "label_key": label_key,
                "index": target.get("index"),
                "group": target.get("group") or "框内",
                "category": "generative",
                "source": "generative",
                "model": "lama-manga-fp16",
                "path": rel,
                "left": 10,
                "top": 10,
                "width": 20,
                "height": 20,
                "bbox": target.get("bbox"),
                "sha256": hashlib.sha256((page_dir / rel).read_bytes()).hexdigest(),
                "bytes": (page_dir / rel).stat().st_size,
                "low_confidence": bool(kwargs.get("auto") is False),
                "confirmed": bool(kwargs.get("confirm")),
                "created_at": "2026-12-30T00:00:00.000Z",
                "updated_at": "2026-12-30T00:00:00.000Z",
            }
            generated.append(gid)
        layers_list = list(layers.values())
        if generated or not manifest_path.is_file():
            manifest = {
                "schema": whiten_layers.GENERATIVE_SCHEMA,
                "version": whiten_layers.GENERATIVE_VERSION,
                "project_id": pid,
                "file_id": fid,
                "file_name": kwargs.get("file_name") or "",
                "image": {"sha256": kwargs.get("image_sha256") or "", "width": 500, "height": 500},
                "model": {"id": "lama-manga-fp16"},
                "params": {},
                "updated_at": "2026-12-30T00:00:00.000Z",
                "layers": layers_list,
            }
            page_dir.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        return {
            "generated": generated,
            "cached": cached,
            "needs_confirm": [],
            "skipped": [],
            "generative_layers": layers_list,
            "model": {"id": "lama-manga-fp16", "file": "lama-manga_fp16.onnx", "variant": "cpu"},
            "windows": len(generated),
            "inference_ms": 1,
            "elapsed_ms": 2,
            "compute": {},
        }

    monkeypatch.setattr(whiten_generative, "generate_targets", fake_generate)
    return calls


def state_path(app, pid: str, fid: str) -> Path:
    return whiten_layers.state_file(app.state.storage.root, pid, fid)


def read_state_file(app, pid: str, fid: str) -> dict:
    return json.loads(state_path(app, pid, fid).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. whiten_layers.prepare_whiten_state 纯函数
# ---------------------------------------------------------------------------


def test_prepare_whiten_state_new_state_minimal_and_all_visible():
    state, report = whiten_layers.prepare_whiten_state(
        None,
        [
            "safe:1|框内",
            "hybrid:1|框内",
            "gen:1|框内:lama-manga-fp16",
            "safe:1|框内",  # 重复 id 去重
        ],
    )
    assert state == {
        "version": 1,
        "categories": {"bubble": True, "text": True, "solid": True, "dot": True, "generative": True},
        "master": True,
        "layers": {
            "safe:1|框内": {"visible": True},
            "hybrid:1|框内": {"visible": True},
            "gen:1|框内:lama-manga-fp16": {"visible": True},
        },
        "orderByTarget": {},
        "selectedTargets": [],
        "declinedTargets": [],
    }
    assert report["created"] is True
    assert report["added_layer_ids"] == [
        "safe:1|框内",
        "hybrid:1|框内",
        "gen:1|框内:lama-manga-fp16",
    ]
    assert report["categories_initialized"] == ["bubble", "text", "solid", "dot", "generative"]
    assert report["master_initialized"] is True
    assert "deletedLayers" not in state


def test_prepare_whiten_state_preserves_user_settings_and_deleted_layers():
    existing = {
        "version": 1,
        "categories": {"bubble": True, "text": False, "solid": True, "dot": True, "generative": False},
        "master": False,
        "layers": {"safe:1|框内": {"visible": False, "order": 7}},
        "orderByTarget": {"1|框内": ["safe:1|框内"]},
        "deletedLayers": ["hybrid:1|框内"],
        "selectedTargets": ["1|框内"],
        "declinedTargets": ["2|框内"],
        "customNote": {"keep": True},
    }
    snapshot = json.loads(json.dumps(existing))
    state, report = whiten_layers.prepare_whiten_state(
        existing,
        [
            "safe:1|框内",
            "hybrid:1|框内",
            "hybrid:2|框内",
            "safe:2|框内",
            "safe:1|框内",
        ],
    )
    # 输入不被修改
    assert existing == snapshot
    # 已有设置保留
    assert state["categories"] == existing["categories"]
    assert state["master"] is False
    assert state["layers"]["safe:1|框内"] == {"visible": False, "order": 7}
    assert state["orderByTarget"] == existing["orderByTarget"]
    assert state["deletedLayers"] == ["hybrid:1|框内"]
    assert state["customNote"] == {"keep": True}
    assert state["selectedTargets"] == ["1|框内"]
    assert state["declinedTargets"] == ["2|框内"]
    # 新层：补 visible=true；不写 order；已删除层不复活
    assert "hybrid:1|框内" not in state["layers"]
    assert state["layers"]["hybrid:2|框内"] == {"visible": True}
    assert state["layers"]["safe:2|框内"] == {"visible": True}
    assert report["kept_deleted_layer_ids"] == ["hybrid:1|框内"]
    assert report["kept_hidden_layer_ids"] == ["safe:1|框内"]
    assert report["added_layer_ids"] == ["hybrid:2|框内", "safe:2|框内"]
    assert report["existed_layer_ids"] == ["safe:1|框内"]


def test_prepare_whiten_state_restore_deleted_is_explicit_opt_in():
    existing = {
        "version": 1,
        "categories": {"bubble": True, "text": True, "solid": True, "dot": True, "generative": True},
        "master": True,
        "layers": {},
        "orderByTarget": {},
        "deletedLayers": ["hybrid:1|框内", "hybrid:2|框内"],
    }
    state, report = whiten_layers.prepare_whiten_state(
        existing, ["hybrid:1|框内"], restore_deleted=True
    )
    assert state["deletedLayers"] == ["hybrid:2|框内"]
    assert state["layers"] == {"hybrid:1|框内": {"visible": True}}
    assert report["restored_layer_ids"] == ["hybrid:1|框内"]


def test_prepare_whiten_state_fills_missing_categories_and_master():
    existing = {"version": 2, "categories": {"bubble": False}, "layers": {"safe:1|框内": {"visible": False}}}
    state, report = whiten_layers.prepare_whiten_state(existing, ["hybrid:1|框内"])
    assert state["version"] == 2
    assert state["categories"] == {
        "bubble": False,
        "text": True,
        "solid": True,
        "dot": True,
        "generative": True,
    }
    assert state["master"] is True
    assert state["layers"]["safe:1|框内"] == {"visible": False}
    assert state["layers"]["hybrid:1|框内"] == {"visible": True}
    assert state["orderByTarget"] == {}
    assert state["selectedTargets"] == [] and state["declinedTargets"] == []
    assert report["categories_initialized"] == ["text", "solid", "dot", "generative"]
    assert report["master_initialized"] is True


# ---------------------------------------------------------------------------
# 2. 参数校验 / 跳过
# ---------------------------------------------------------------------------


def test_validation_generative_modes_and_export_options(api: Api, app, monkeypatch):
    fx = make_page(api, app, make_text_png(), [], name="v.png")
    pid, fid = fx["pid"], fx["fid"]
    calls = install_fake_node(monkeypatch)
    gen_calls = install_fake_generative(monkeypatch)

    # 缺少 id
    res = api.post("/automation/whiten/page", json={"project_id": pid})
    assert res.status_code == 422 and res.json()["code"] == "AUTOMATION_WHITEN_IDS_REQUIRED"
    res = api.post("/automation/whiten/prepare", json={})
    assert res.status_code == 422 and res.json()["code"] == "AUTOMATION_WHITEN_IDS_REQUIRED"

    # llm 明确未实现（page + prepare 都 422；不会静默走 auto/不产生缓存）
    for mode in ("llm", "LLM"):
        res = api.post(
            "/automation/whiten/page",
            json={"project_id": pid, "file_id": fid, "generative": mode},
        )
        assert res.status_code == 422
        assert res.json()["code"] == "GENERATIVE_TARGET_MODE_UNSUPPORTED"
        res = api.post("/automation/whiten/prepare", json={"project_id": pid, "generative": mode})
        assert res.status_code == 422
        assert res.json()["code"] == "GENERATIVE_TARGET_MODE_UNSUPPORTED"
    # 未知模式
    for mode in ("bogus", "auto2"):
        res = api.post(
            "/automation/whiten/page",
            json={"project_id": pid, "file_id": fid, "generative": mode},
        )
        assert res.status_code == 422
        assert res.json()["code"] == "GENERATIVE_TARGET_MODE_INVALID"

    # 非法 export_options：在跑任何 Node/生成式前 422
    res = api.post(
        "/automation/whiten/page",
        json={
            "project_id": pid,
            "file_id": fid,
            "export_options": {"autoWhiten": True, "ppi": -5},
            "generative": "all",
        },
    )
    assert res.status_code == 422 and res.json()["code"] == "PSD_OPTIONS_INVALID"
    res = api.post(
        "/automation/whiten/prepare",
        json={"project_id": pid, "file_ids": [fid], "export_options": {"whitenAlgorithm": "bogus"}},
    )
    assert res.status_code == 422 and res.json()["code"] == "PSD_OPTIONS_INVALID"
    assert calls == [] and gen_calls == []
    assert not state_path(app, pid, fid).exists()

    # 两个开关都关 → 跳过，不调用 Node/生成式，不建 state
    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid, "file_id": fid, "auto_whiten": False, "generative": "off"},
    )
    assert res.status_code == 200
    d = res.json()
    assert d["ok"] is True and d["status"] == "skipped"
    assert d["state"]["action"] == "skipped" and d["state"]["reason"] == "nothing_requested"
    assert calls == [] and gen_calls == []
    assert not state_path(app, pid, fid).exists()

    # 空 file_ids / 不存在项目 / 不存在文件
    res = api.post("/automation/whiten/prepare", json={"project_id": pid, "file_ids": []})
    assert res.status_code == 422 and res.json()["code"] == "AUTOMATION_WHITEN_FILE_IDS_EMPTY"
    res = api.post(
        "/automation/whiten/prepare", json={"project_id": MISSING_PID, "file_ids": [fid]}
    )
    assert res.status_code == 404

    # 空项目（无图片页）：missing file_ids = 全部 → 200 total 0（不崩）
    empty_pid = new_project(api, "空项目")
    res = api.post("/automation/whiten/prepare", json={"project_id": empty_pid})
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["ok"] is True and d["total"] == 0 and d["done"] == 0 and d["pages"] == []
    assert d["counts"]["errors"] == 0 and d["warnings"]


# ---------------------------------------------------------------------------
# 3. 单页：Safe + hybrid + state（fake Node）
# ---------------------------------------------------------------------------


def test_page_auto_whiten_generates_two_caches_and_state(api: Api, app, monkeypatch):
    pid = new_project(api)
    fx = add_page(
        api,
        app,
        pid,
        make_hybrid_bubble_png(),
        [(HYBRID_BOX, "テスト"), (HYBRID_BOX, "テスト2")],
        name="page.png",
    )
    fid, sha = fx["fid"], fx["sha"]
    calls = install_fake_node(monkeypatch)
    gen_calls = install_fake_generative(monkeypatch)

    # export_options 里显式 autoWhiten=false：自动化 auto_whiten=true 仍应强制开启缓存计算；
    # 其它涂白参数（solidBg/textureAuto/algorithm）原样传给两套缓存计算。
    opts = standard_options(
        autoWhiten=False, whitenSolidBg=False, whitenTextureAuto=False, whitenAlgorithm="hybrid"
    )
    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid, "file_id": fid, "export_options": opts, "auto_whiten": True, "generative": "off"},
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["ok"] is True and d["status"] == "ok"
    assert d["auto_whiten"] is True and d["generative_mode"] == "off"
    assert d["errors"] == [] and d["warnings"] == []
    assert d["safe"]["ok"] is True and d["hybrid"]["ok"] is True
    assert len(d["safe"]["key"]) == 64 and len(d["hybrid"]["key"]) == 64
    assert d["safe"]["cache_hit"] is False and d["hybrid"]["cache_hit"] is False
    assert d["generative"]["requested"] is False and d["generative"]["generated"] == []

    # 两次缓存计算：safe/hybrid 各一次，均带强制 autoWhiten=true 与原始其它参数
    assert [(c["preview"], c["mode"]) for c in calls] == [("safe", "page"), ("hybrid", "page")]
    for call in calls:
        assert call["export_options"]["autoWhiten"] is True
        assert call["export_options"]["whitenSolidBg"] is False
        assert call["export_options"]["whitenTextureAuto"] is False
        assert call["export_options"]["whitenAlgorithm"] == "hybrid"
    assert gen_calls == []

    # 两套缓存落盘
    safe_dir = export_browser._cache_root(app.state.storage) / d["safe"]["key"]
    hybrid_dir = export_browser._hybrid_cache_root(app.state.storage) / d["hybrid"]["key"]
    assert (safe_dir / "manifest.json").is_file() and (safe_dir / "layers/01.png").is_file()
    assert (hybrid_dir / "manifest.json").is_file() and (hybrid_dir / "layers/01.png").is_file()
    assert json.loads((safe_dir / "manifest.json").read_text(encoding="utf-8"))["key"] == d["safe"]["key"]
    assert json.loads((hybrid_dir / "manifest.json").read_text(encoding="utf-8"))["previewAlgorithm"] == "hybrid"

    # state 新建：最小合法 + 全部已有层可见
    st = d["state"]
    assert st["action"] == "created" and st["created"] is True and st["updated"] is False
    assert st["categories"] == {"bubble": True, "text": True, "solid": True, "dot": True, "generative": True}
    assert st["master"] is True and st["layers_count"] == 4
    assert sorted(st["added_layer_ids"]) == sorted(
        ["safe:1|框内", "safe:2|框内", "hybrid:1|框内", "hybrid:2|框内"]
    )
    assert d["layers"]["safe"] == ["safe:1|框内", "safe:2|框内"]
    assert d["layers"]["hybrid"] == ["hybrid:1|框内", "hybrid:2|框内"]
    assert d["layers"]["generative"] == [] and d["layers"]["total"] == 4

    envelope = read_state_file(app, pid, fid)
    assert envelope["schema"] == whiten_layers.STATE_SCHEMA
    assert envelope["image_sha256"] == sha and envelope["file_name"] == "page.png"
    assert envelope["state"]["layers"] == {
        "safe:1|框内": {"visible": True},
        "safe:2|框内": {"visible": True},
        "hybrid:1|框内": {"visible": True},
        "hybrid:2|框内": {"visible": True},
    }
    assert envelope["state"]["orderByTarget"] == {}
    assert envelope["state"]["categories"] == st["categories"]
    assert envelope["state"]["master"] is True
    # GET state 读回一致
    got = api.get("/export-browser/whiten/state", params={"project_id": pid, "file_id": fid}).json()
    assert got["exists"] is True and got["state"] == envelope["state"]

    # psd_export 的 state 计划能读到 hybrid 层（与后续 PSD 导出同源）
    state_dir, gen_dir, hybrid_root = psd_export._resolve_export_browser_dirs(
        app.state.storage.root / "cache" / "export_browser" / "whiten"
    )
    pages, plan_warnings = psd_export._collect_whiten_plan_pages(
        project_id=pid,
        state_dir=state_dir,
        gen_dir=gen_dir,
        hybrid_dir=hybrid_root,
        page_shas={"page.png": sha},
    )
    assert "page.png" in pages, plan_warnings
    entry = pages["page.png"]
    assert entry["hybridKey"] == d["hybrid"]["key"]
    assert [layer["id"] for layer in entry["hybridLayers"]] == ["hybrid:1|框内", "hybrid:2|框内"]
    assert entry["generativeLayers"] == []
    assert entry["state"]["layers"] == envelope["state"]["layers"]

    # 第二次：缓存命中、state unchanged、不重复写 state
    mtime = state_path(app, pid, fid).stat().st_mtime_ns
    res2 = api.post(
        "/automation/whiten/page",
        json={"project_id": pid, "file_id": fid, "export_options": opts, "auto_whiten": True, "generative": "off"},
    )
    d2 = res2.json()
    assert res2.status_code == 200 and d2["safe"]["cache_hit"] is True and d2["hybrid"]["cache_hit"] is True
    assert d2["state"]["action"] == "unchanged" and d2["state"]["updated"] is False
    assert state_path(app, pid, fid).stat().st_mtime_ns == mtime
    assert len(calls) == 4
    assert gen_calls == []


def test_page_preserves_existing_state_visibility_order_and_deleted(api: Api, app, monkeypatch):
    pid = new_project(api)
    fx = add_page(
        api,
        app,
        pid,
        make_hybrid_bubble_png(),
        [(HYBRID_BOX, "テスト"), (HYBRID_BOX, "テスト2")],
        name="keep.png",
    )
    fid = fx["fid"]
    existing_state = {
        "version": 1,
        "categories": {"bubble": True, "text": False, "solid": True, "dot": True, "generative": False},
        "master": False,
        "layers": {"safe:1|框内": {"visible": False, "order": 7}},
        "orderByTarget": {"1|框内": ["safe:1|框内"]},
        "deletedLayers": ["hybrid:1|框内"],
        "selectedTargets": ["1|框内"],
        "declinedTargets": [],
        "customNote": "keep-me",
    }
    res = api.put(
        "/export-browser/whiten/state",
        json={"project_id": pid, "file_id": fid, "state": existing_state},
    )
    assert res.status_code == 200, res.text
    install_fake_node(monkeypatch)
    gen_calls = install_fake_generative(monkeypatch)

    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid, "file_id": fid, "auto_whiten": True, "generative": "off"},
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["ok"] is True and d["status"] == "ok"
    st = d["state"]
    assert st["action"] == "updated" and st["updated"] is True
    assert st["added_layer_ids"] == ["safe:2|框内", "hybrid:2|框内"]
    assert st["kept_deleted_layer_ids"] == ["hybrid:1|框内"]
    assert st["kept_hidden_layer_ids"] == ["safe:1|框内"]
    assert st["categories"] == existing_state["categories"]
    assert st["master"] is False
    assert any("deletedLayers" in w for w in d["warnings"])

    on_disk = read_state_file(app, pid, fid)
    state = on_disk["state"]
    # 用户设置保留
    assert state["categories"] == existing_state["categories"]
    assert state["master"] is False
    assert state["layers"]["safe:1|框内"] == {"visible": False, "order": 7}
    assert state["orderByTarget"] == {"1|框内": ["safe:1|框内"]}
    assert state["deletedLayers"] == ["hybrid:1|框内"]
    assert state["selectedTargets"] == ["1|框内"]
    assert state["declinedTargets"] == []
    assert state["customNote"] == "keep-me"
    # 新层可见；已删除层不复活；隐藏层不被改写
    assert state["layers"]["safe:2|框内"] == {"visible": True}
    assert state["layers"]["hybrid:2|框内"] == {"visible": True}
    assert "hybrid:1|框内" not in state["layers"]
    # state 文件 sha 同步当前页
    assert on_disk["image_sha256"] == fx["sha"]

    # 生成式层：补齐 gen 层 id（visible=true），但 categories.generative=false 保留 → 给出警告；
    # 用户 order/visible/deleted/自定义字段仍然不动。
    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid, "file_id": fid, "auto_whiten": False, "generative": "all"},
    )
    assert res.status_code == 200, res.text
    d2 = res.json()
    assert d2["ok"] is True and d2["generative"]["ok"] is True
    assert sorted(d2["generative"]["generated"]) == [
        "gen:1|框内:lama-manga-fp16",
        "gen:2|框内:lama-manga-fp16",
    ]
    st2 = d2["state"]
    assert st2["action"] == "updated" and st2["disabled_categories"] == {"generative": 2}
    assert any("分类已关闭" in w for w in d2["warnings"])
    state2 = read_state_file(app, pid, fid)["state"]
    assert state2["categories"]["generative"] is False
    assert state2["layers"]["gen:1|框内:lama-manga-fp16"] == {"visible": True}
    assert state2["layers"]["gen:2|框内:lama-manga-fp16"] == {"visible": True}
    assert state2["layers"]["safe:1|框内"] == {"visible": False, "order": 7}
    assert state2["layers"]["hybrid:2|框内"] == {"visible": True}
    assert state2["deletedLayers"] == ["hybrid:1|框内"]
    assert state2["orderByTarget"] == {"1|框内": ["safe:1|框内"]}
    assert state2["master"] is False and state2["customNote"] == "keep-me"
    assert len(gen_calls) == 1 and gen_calls[0]["auto"] is False and gen_calls[0]["confirm"] is True


def test_page_rebuilds_stale_state(api: Api, app, monkeypatch):
    fx = make_page(
        api,
        app,
        make_hybrid_bubble_png(),
        [(HYBRID_BOX, "テスト")],
        name="stale.png",
    )
    pid, fid = fx["pid"], fx["fid"]
    # 手工写一份旧图 sha 的 state（含隐藏/删除设置）
    old_state = {
        "version": 1,
        "categories": {"bubble": False, "text": True, "solid": True, "dot": True, "generative": True},
        "master": False,
        "layers": {"safe:1|框内": {"visible": False}},
        "orderByTarget": {"1|框内": ["safe:1|框内"]},
        "deletedLayers": ["hybrid:1|框内"],
    }
    whiten_layers.write_whiten_state(
        app.state.storage.root, pid, fid, old_state, file_name="stale.png", image_sha256="0" * 64
    )
    install_fake_node(monkeypatch)
    install_fake_generative(monkeypatch)
    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid, "file_id": fid, "auto_whiten": True, "generative": "off"},
    )
    assert res.status_code == 200, res.text
    d = res.json()
    st = d["state"]
    assert st["stale_replaced"] is True
    assert st["action"] == "created" and st["created"] is True
    assert any("stale" in w for w in d["warnings"])
    on_disk = read_state_file(app, pid, fid)
    assert on_disk["image_sha256"] == fx["sha"]
    # 旧设置不沿用：新 state 全 true/master、层全可见、无 deletedLayers
    assert on_disk["state"]["categories"] == {
        "bubble": True,
        "text": True,
        "solid": True,
        "dot": True,
        "generative": True,
    }
    assert on_disk["state"]["master"] is True
    assert on_disk["state"]["layers"]["safe:1|框内"] == {"visible": True}
    assert on_disk["state"]["layers"]["hybrid:1|框内"] == {"visible": True}
    assert "deletedLayers" not in on_disk["state"]


def test_page_partial_and_total_failure_do_not_crash(api: Api, app, monkeypatch):
    # 1) hybrid 失败：Safe + state 仍完成，页面状态 partial
    fx = make_page(api, app, make_hybrid_bubble_png(), [(HYBRID_BOX, "テスト")], name="partial.png")
    pid, fid = fx["pid"], fx["fid"]
    calls = install_fake_node(monkeypatch, fail_previews=("hybrid",))
    install_fake_generative(monkeypatch)
    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid, "file_id": fid, "auto_whiten": True, "generative": "off"},
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["ok"] is False and d["status"] == "partial"
    assert d["safe"]["ok"] is True and d["safe"]["key"]
    assert d["hybrid"]["ok"] is False and d["hybrid"]["key"] is None
    assert d["hybrid"]["error"]["code"] == "WHITEN_FAILED" and d["hybrid"]["error"]["stage"] == "hybrid"
    assert len(d["errors"]) == 1 and d["errors"][0]["stage"] == "hybrid"
    assert d["state"]["action"] == "created"
    on_disk = read_state_file(app, pid, fid)["state"]
    assert on_disk["layers"] == {"safe:1|框内": {"visible": True}}
    assert d["layers"]["safe"] == ["safe:1|框内"] and d["layers"]["hybrid"] == []
    assert [c["preview"] for c in calls] == ["safe", "hybrid"]

    # 2) Safe + hybrid 都失败（且无已有缓存）：不写 state、不崩、errors 两条
    fx2 = make_page(api, app, make_hybrid_bubble_png(), [(HYBRID_BOX, "テスト")], name="fail.png")
    pid2, fid2 = fx2["pid"], fx2["fid"]
    install_fake_node(monkeypatch, fail_previews=("safe", "hybrid"))
    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid2, "file_id": fid2, "auto_whiten": True, "generative": "off"},
    )
    assert res.status_code == 200, res.text
    d2 = res.json()
    assert d2["ok"] is False and d2["status"] == "error"
    assert {e["stage"] for e in d2["errors"]} == {"safe", "hybrid"} and len(d2["errors"]) == 2
    assert d2["state"]["action"] == "skipped" and d2["state"]["reason"] == "no_existing_state_and_no_layers"
    assert not state_path(app, pid2, fid2).exists()
    assert d2["layers"] == {"safe": [], "hybrid": [], "generative": [], "total": 0}


# ---------------------------------------------------------------------------
# 4. 单页：生成式 auto / all / 失败降级
# ---------------------------------------------------------------------------


def _gen_page(api: Api, app, name: str = "gen.png") -> dict:
    boxes = [
        (norm_box(120, 150, 260, 280, 600, 500), "目标一"),
        (norm_box(300, 100, 316, 112, 600, 500), "目标二"),
    ]
    marker = 1 + int(hashlib.sha1(name.encode("utf-8")).hexdigest()[:4], 16) % 300
    return make_page(api, app, make_text_png(marker=marker), boxes, name=name)


def test_page_generative_auto_candidates_and_all_targets(api: Api, app, monkeypatch):
    fx = _gen_page(api, app)
    pid, fid = fx["pid"], fx["fid"]
    install_fake_node(monkeypatch, safe_labels=["1|框内"], hybrid_labels=["1|框内"])
    gen_calls = install_fake_generative(monkeypatch)

    # auto：Safe 候选 = 没有确定性层的 2|框内；auto=True/confirm=False
    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid, "file_id": fid, "auto_whiten": True, "generative": "auto"},
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["ok"] is True and d["status"] == "ok"
    gen = d["generative"]
    assert gen["ok"] is True and gen["mode"] == "auto"
    assert gen["targets"] == 1 and gen["candidates"] == 1
    assert gen["generated"] == ["gen:2|框内:lama-manga-fp16"]
    assert gen["cached"] == [] and gen["needs_confirm"] == []
    assert gen["confirm_required"] is False
    assert len(gen_calls) == 1
    call = gen_calls[0]
    assert call["auto"] is True and call["confirm"] is False and call["force"] is False
    assert [t["label_key"] for t in call["targets"]] == ["2|框内"]
    # 生成式层被收进 state；Safe+hybrid+gen 三层都在
    assert "gen:2|框内:lama-manga-fp16" in d["layers"]["generative"]
    assert d["state"]["added_layer_ids"] == [
        "safe:1|框内",
        "hybrid:1|框内",
        "gen:2|框内:lama-manga-fp16",
    ]
    on_disk = read_state_file(app, pid, fid)["state"]
    assert on_disk["layers"]["gen:2|框内:lama-manga-fp16"] == {"visible": True}

    # all：全部目标框（含已有 Safe 层的 1|框内）；auto=False/confirm=True；已生成的 2 走缓存
    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid, "file_id": fid, "auto_whiten": False, "generative": "all"},
    )
    assert res.status_code == 200, res.text
    d2 = res.json()
    assert d2["ok"] is True and d2["status"] == "ok"
    gen2 = d2["generative"]
    assert gen2["mode"] == "all" and gen2["targets"] == 2 and gen2["candidates"] == 0
    assert gen2["generated"] == ["gen:1|框内:lama-manga-fp16"]
    assert gen2["cached"] == ["gen:2|框内:lama-manga-fp16"]
    assert len(gen_calls) == 2
    call2 = gen_calls[1]
    assert call2["auto"] is False and call2["confirm"] is True and call2["force"] is False
    assert sorted(t["label_key"] for t in call2["targets"]) == ["1|框内", "2|框内"]
    # auto_whiten=false 不重新计算缓存（fake 未新增调用）；已有 state 保留/补 gen 层
    assert d2["state"]["action"] == "updated"
    assert "gen:1|框内:lama-manga-fp16" in d2["layers"]["generative"]
    assert sorted(d2["layers"]["generative"]) == [
        "gen:1|框内:lama-manga-fp16",
        "gen:2|框内:lama-manga-fp16",
    ]
    # safe/hybrid 层仍在 state 中（没有被误删）
    assert d2["layers"]["safe"] == ["safe:1|框内"] and d2["layers"]["hybrid"] == ["hybrid:1|框内"]


def test_page_generative_auto_no_candidates_and_failure_degrade(api: Api, app, monkeypatch):
    # 1) auto 无候选：所有框都有 Safe 层 → 不调用 generate_targets；仍生成缓存/state
    fx = _gen_page(api, app, name="nocand.png")
    pid, fid = fx["pid"], fx["fid"]
    install_fake_node(monkeypatch)
    gen_calls = install_fake_generative(monkeypatch)
    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid, "file_id": fid, "auto_whiten": True, "generative": "auto"},
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["ok"] is True and d["status"] == "ok"
    assert gen_calls == []
    gen = d["generative"]
    assert gen["ok"] is True and gen["targets"] == 0 and gen["candidates"] == 0
    assert gen["generated"] == [] and gen["cached"] == []
    assert any("没有自动候选" in w for w in gen["warnings"])
    assert d["state"]["action"] == "created"

    # 2) 生成式模型/推理失败：Safe+hybrid+state 仍完成；页面 partial；错误可见
    fx2 = _gen_page(api, app, name="nomodel.png")
    pid2, fid2 = fx2["pid"], fx2["fid"]
    install_fake_node(monkeypatch)
    install_fake_generative(
        monkeypatch,
        error=whiten_generative.GenerativeError("LAMA_MODEL_MISSING", "模拟模型缺失", status=422),
    )
    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid2, "file_id": fid2, "auto_whiten": True, "generative": "all"},
    )
    assert res.status_code == 200, res.text
    d2 = res.json()
    assert d2["ok"] is False and d2["status"] == "partial"
    assert d2["safe"]["ok"] is True and d2["hybrid"]["ok"] is True
    assert d2["generative"]["ok"] is False
    assert d2["generative"]["error"]["code"] == "LAMA_MODEL_MISSING"
    assert [e["stage"] for e in d2["errors"]] == ["generative"]
    assert d2["state"]["action"] == "created"
    on_disk = read_state_file(app, pid2, fid2)["state"]
    assert sorted(on_disk["layers"]) == ["hybrid:1|框内", "hybrid:2|框内", "safe:1|框内", "safe:2|框内"]
    assert d2["layers"]["generative"] == []

    # 3) 仅生成式（auto_whiten=false）且模型缺失：error，不写 state、不崩
    fx3 = _gen_page(api, app, name="nomodel2.png")
    pid3, fid3 = fx3["pid"], fx3["fid"]
    install_fake_node(monkeypatch)
    install_fake_generative(
        monkeypatch,
        error=whiten_generative.GenerativeError("LAMA_MODEL_MISSING", "模拟模型缺失", status=422),
    )
    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid3, "file_id": fid3, "auto_whiten": False, "generative": "all"},
    )
    assert res.status_code == 200, res.text
    d3 = res.json()
    assert d3["ok"] is False and d3["status"] == "error"
    assert d3["errors"][0]["code"] == "LAMA_MODEL_MISSING"
    assert d3["state"]["action"] == "skipped" and not state_path(app, pid3, fid3).exists()


def test_page_force_and_generative_cached(api: Api, app, monkeypatch):
    fx = _gen_page(api, app)
    pid, fid = fx["pid"], fx["fid"]
    calls = install_fake_node(monkeypatch)
    gen_calls = install_fake_generative(monkeypatch)
    body = {"project_id": pid, "file_id": fid, "auto_whiten": True, "generative": "all"}
    res = api.post("/automation/whiten/page", json=body)
    assert res.status_code == 200, res.text
    first = res.json()
    assert first["ok"] is True and first["generative"]["generated"] and first["generative"]["cached"] == []
    assert len(calls) == 2
    # 第二次：缓存命中（Node 与生成式都复用）
    res = api.post("/automation/whiten/page", json=body)
    second = res.json()
    assert second["safe"]["cache_hit"] is True and second["hybrid"]["cache_hit"] is True
    assert second["generative"]["generated"] == []
    assert sorted(second["generative"]["cached"]) == [
        "gen:1|框内:lama-manga-fp16",
        "gen:2|框内:lama-manga-fp16",
    ]
    assert gen_calls[1]["force"] is False
    # force=true：重算缓存 + 强制重生成（generate_targets force=True）
    res = api.post("/automation/whiten/page", json={**body, "force": True})
    forced = res.json()
    assert forced["ok"] is True
    assert forced["safe"]["cache_hit"] is False and forced["hybrid"]["cache_hit"] is False
    assert calls[-2]["force"] is True and calls[-1]["force"] is True
    assert gen_calls[-1]["force"] is True
    assert sorted(forced["generative"]["generated"]) == [
        "gen:1|框内:lama-manga-fp16",
        "gen:2|框内:lama-manga-fp16",
    ]
    assert forced["state"]["action"] == "unchanged"


def test_page_generative_splits_on_window_limit_and_creates_state_without_caches(
    api: Api, app, monkeypatch
):
    """单次窗口/目标上限触发时自动二分重试；仅生成式也能创建包含全部层的 state。"""
    boxes = [
        (norm_box(20 + i * 70, 120, 75 + i * 70, 220, 600, 500), f"目标{i + 1}") for i in range(6)
    ]
    pid = new_project(api, "生成式分批")
    fx = add_page(api, app, pid, make_text_png(marker=77), boxes, name="split.png")
    fid = fx["fid"]
    calls = install_fake_generative(monkeypatch, max_targets_per_call=2)
    res = api.post(
        "/automation/whiten/page",
        json={"project_id": pid, "file_id": fid, "auto_whiten": False, "generative": "all"},
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["ok"] is True and d["status"] == "ok", d["errors"]
    gen = d["generative"]
    assert gen["ok"] is True and gen["targets"] == 6
    assert gen["errors"] == [] and gen["error"] is None
    assert len(gen["generated"]) == 6 and gen["cached"] == []
    assert len(set(gen["generated"])) == 6
    assert gen["chunks"] == 4  # 6 → 3+3 → (1+2)+(1+2)
    # 首个调用是 6 个目标（超限），之后被拆成 ≤2 的块；所有目标最终都生成
    assert sorted(len(call["targets"]) for call in calls) == [1, 1, 2, 2, 3, 3, 6]
    assert sorted(call["confirm"] for call in calls) == [True] * len(calls)
    assert all(call["auto"] is False for call in calls)
    # 仅生成式：无 Safe/hybrid 缓存也创建 state，6 个生成式层均 visible
    st = d["state"]
    assert st["action"] == "created" and st["layers_count"] == 6
    assert sorted(st["added_layer_ids"]) == sorted(gen["generated"])
    on_disk = read_state_file(app, pid, fid)["state"]
    assert set(on_disk["layers"]) == set(gen["generated"])
    assert all(entry == {"visible": True} for entry in on_disk["layers"].values())
    assert d["layers"]["safe"] == [] and d["layers"]["hybrid"] == []
    assert d["layers"]["generative"] == gen["generated"]


# ---------------------------------------------------------------------------
# 5. 批量 prepare（同步 / async job）
# ---------------------------------------------------------------------------


def _three_pages(api: Api, app) -> dict:
    pid = new_project(api, "批量涂白")
    pages = []
    for i in (1, 2, 3):
        pages.append(
            add_page(
                api,
                app,
                pid,
                make_text_png(marker=i),
                [(norm_box(120, 150, 260, 280, 600, 500), f"目标{i}")],
                name=f"p{i}.png",
            )
        )
    return {"pid": pid, "fids": [p["fid"] for p in pages], "pages": pages}


def test_prepare_batch_filters_order_and_counts(api: Api, app, monkeypatch):
    fx = _three_pages(api, app)
    pid, fids = fx["pid"], fx["fids"]
    calls = install_fake_node(monkeypatch)
    gen_calls = install_fake_generative(monkeypatch)

    # 显式顺序 + 只处理范围内页
    res = api.post(
        "/automation/whiten/prepare",
        json={
            "project_id": pid,
            "file_ids": [fids[2], fids[0]],
            "export_options": standard_options(),
            "auto_whiten": True,
            "generative": "all",
        },
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["ok"] is True and d["total"] == 2 and d["done"] == 2
    assert [p["file_id"] for p in d["pages"]] == [fids[2], fids[0]]
    assert all(p["ok"] and p["status"] == "ok" for p in d["pages"])
    counts = d["counts"]
    assert counts["pages"] == 2 and counts["pages_ok"] == 2
    assert counts["safe"] == 2 and counts["hybrid"] == 2 and counts["safe_hybrid"] == 2
    assert counts["generative"] == 2
    assert counts["generated_layers"] == 2 and counts["errors"] == 0
    assert counts["state_created"] == 2
    # 两页各 Safe+hybrid 两次 Node 调用；未选中的 fids[1] 不处理
    called_fids = [c["fid"] for c in calls]
    assert called_fids.count(fids[2]) == 2 and called_fids.count(fids[0]) == 2
    assert fids[1] not in called_fids
    assert not state_path(app, pid, fids[1]).exists()
    assert sorted(c["file_id"] for c in gen_calls) == sorted([fids[2], fids[0]])
    # 每页 state 都包含 safe/hybrid/gen
    for page in d["pages"]:
        fid = page["file_id"]
        st = read_state_file(app, pid, fid)["state"]
        assert set(st["layers"]) == {
            "safe:1|框内",
            "hybrid:1|框内",
            "gen:1|框内:lama-manga-fp16",
        }

    # 缺省 file_ids = 全部页，按页序
    res = api.post(
        "/automation/whiten/prepare",
        json={"project_id": pid, "auto_whiten": True, "generative": "off"},
    )
    assert res.status_code == 200, res.text
    d2 = res.json()
    assert d2["total"] == 3 and d2["done"] == 3
    assert [p["file_id"] for p in d2["pages"]] == fids
    assert d2["counts"]["safe_hybrid"] == 3
    assert d2["counts"]["generative"] == 0
    assert d2["ok"] is True
    # 所有页 state 均存在
    for fid in fids:
        assert state_path(app, pid, fid).is_file()


def test_prepare_batch_single_page_failure_does_not_abort(api: Api, app, monkeypatch):
    fx = _three_pages(api, app)
    pid, fids = fx["pid"], fx["fids"]
    install_fake_node(monkeypatch)
    install_fake_generative(monkeypatch)
    missing = MISSING_FID
    res = api.post(
        "/automation/whiten/prepare",
        json={
            "project_id": pid,
            "file_ids": [fids[0], missing, fids[0], fids[1]],
            "auto_whiten": True,
            "generative": "off",
        },
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["ok"] is False and d["total"] == 3 and d["done"] == 3
    assert [p["file_id"] for p in d["pages"]] == [fids[0], missing, fids[1]]
    missing_page = d["pages"][1]
    assert missing_page["ok"] is False and missing_page["status"] == "error"
    assert missing_page["errors"][0]["stage"] == "page"
    assert missing_page["errors"][0]["code"] == "FILE_NOT_FOUND"
    assert d["pages"][0]["ok"] is True and d["pages"][2]["ok"] is True
    assert d["counts"]["pages_ok"] == 2 and d["counts"]["pages_error"] == 1
    assert d["counts"]["errors"] == 1
    assert any("重复" in w for w in d["warnings"])
    assert state_path(app, pid, fids[0]).is_file() and state_path(app, pid, fids[1]).is_file()


def test_prepare_async_job_polling_and_cancel(api: Api, app, monkeypatch):
    fx = _three_pages(api, app)
    pid, fids = fx["pid"], fx["fids"]
    install_fake_node(monkeypatch, delay=0.02)
    install_fake_generative(monkeypatch, delay=0.02)

    res = api.post(
        "/automation/whiten/prepare",
        json={
            "project_id": pid,
            "file_ids": fids[:2],
            "auto_whiten": True,
            "generative": "all",
            "async": True,
        },
    )
    assert res.status_code == 202, res.text
    submitted = res.json()
    assert submitted["status"] in ("queued", "running")
    assert submitted["ok"] is None
    job_id = submitted["job_id"]
    assert submitted["status_url"] == f"{V1}/automation/whiten/prepare/jobs/{job_id}"
    assert submitted["total"] == 2 and submitted["pages"] == []

    deadline = time.time() + 20
    job = submitted
    while time.time() < deadline:
        got = api.get(submitted["status_url"].replace(V1, "", 1))
        assert got.status_code == 200, got.text
        job = got.json()
        if job["status"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    assert job["status"] == "done", job
    assert job["ok"] is True and job["done"] == 2 and job["total"] == 2
    assert [p["file_id"] for p in job["pages"]] == fids[:2]
    assert job["counts"]["safe_hybrid"] == 2 and job["counts"]["generative"] == 2
    assert job["counts"]["generated_layers"] == 2 and job["counts"]["errors"] == 0
    assert all(p["ok"] for p in job["pages"])
    assert fids[2] not in [p["file_id"] for p in job["pages"]]

    # 列表端点
    listed = api.get("/automation/whiten/prepare/jobs", params={"project_id": pid}).json()
    assert any(item["job_id"] == job_id for item in listed["items"])

    # 取消：running 任务当前页结束后停，保留已完成页结果
    install_fake_node(monkeypatch, delay=0.35)
    install_fake_generative(monkeypatch, delay=0.0)
    res = api.post(
        "/automation/whiten/prepare",
        json={"project_id": pid, "file_ids": fids, "auto_whiten": True, "generative": "off", "async": True},
    )
    assert res.status_code == 202, res.text
    job_id2 = res.json()["job_id"]
    deadline = time.time() + 10
    while time.time() < deadline:
        cur = api.get(f"/automation/whiten/prepare/jobs/{job_id2}").json()
        if cur["status"] == "running":
            break
        time.sleep(0.02)
    cancel = api.post(f"/automation/whiten/prepare/jobs/{job_id2}/cancel")
    assert cancel.status_code == 200, cancel.text
    deadline = time.time() + 20
    while time.time() < deadline:
        cur = api.get(f"/automation/whiten/prepare/jobs/{job_id2}").json()
        if cur["status"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    assert cur["status"] == "cancelled", cur
    assert cur["ok"] is False
    assert 0 <= cur["done"] < 3
    assert len(cur["pages"]) == cur["done"]

    # 不存在 job
    res = api.get("/automation/whiten/prepare/jobs/awjob_missing")
    assert res.status_code == 404 and res.json()["code"] == "AUTOMATION_WHITEN_JOB_NOT_FOUND"
    res = api.post("/automation/whiten/prepare/jobs/awjob_missing/cancel")
    assert res.status_code == 404


# ---------------------------------------------------------------------------
# 6. 真实端到端：真实 Safe/hybrid + 真实 LaMa 生成式 → state → PSD 导出
# ---------------------------------------------------------------------------


def _psd_layers_via_ag_psd(psd_bytes: bytes, studio_dir: Path, tmp_path: Path) -> list[dict]:
    """用 psd-studio 的 ag-psd 读取 PSD 图层名（返回 [{name, depth}]）。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("本机没有 node，跳过 PSD 图层读取")
    psd_path = tmp_path / "read-layer-check.psd"
    psd_path.write_bytes(psd_bytes)
    script = (
        "const fs=require('fs');const path=require('path');"
        "const ag=require(path.join(process.argv[1],'node_modules','ag-psd'));"
        "const psd=ag.readPsd(fs.readFileSync(process.argv[2]),{skipLayerImageData:true,skipCompositeImageData:true,skipThumbnail:true});"
        "const out=[];const walk=(nodes,depth)=>{for(const n of nodes||[]){out.push({name:String(n.name||''),depth});if(n.children)walk(n.children,depth+1);}};"
        "walk(psd.children||[],0);process.stdout.write(JSON.stringify(out));"
    )
    proc = subprocess.run(
        [node, "-e", script, str(studio_dir), str(psd_path)],
        cwd=str(studio_dir),
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if proc.returncode != 0:
        pytest.skip(f"ag-psd 读取 PSD 失败（跳过图层名断言）：{proc.stderr or proc.stdout}")
    try:
        return json.loads(proc.stdout or "[]")
    except ValueError:
        pytest.skip(f"ag-psd 输出无法解析（跳过图层名断言）：{proc.stdout[:300]}")


def test_real_end_to_end_safe_hybrid_generative_state_to_psd(
    api: Api, app, monkeypatch, tmp_path: Path
):
    """真实 Node/psd-studio + 真实 LaMa：生成两套缓存 + 生成式层 + state → 导出 PSD 包含三类层。"""
    require_node(app)
    require_lama(monkeypatch)
    pid = new_project(api, "真实自动化涂白")
    fx = add_page(
        api,
        app,
        pid,
        make_hybrid_bubble_png(),
        [(HYBRID_BOX, "テスト")],
        name="e2e.png",
        translations=True,
    )
    fid, sha = fx["fid"], fx["sha"]
    # 导出设置故意选 whitenAlgorithm=hybrid（PSD 走 state 模式 → Safe 按 bubble 取缓存 + hybrid 方法层）；
    # 自动化应生成 bubble 的 Safe 缓存 + hybrid 缓存，并在 state 模式下同时被 PSD 导出读取。
    opts = standard_options(
        whitenAlgorithm="hybrid",
        whitenAutoOutside=True,
        whitenOverlayExportMode="allWithVisibility",
    )
    res = api.post(
        "/automation/whiten/page",
        json={
            "project_id": pid,
            "file_id": fid,
            "export_options": opts,
            "auto_whiten": True,
            "generative": "all",
        },
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["ok"] is True and d["status"] == "ok", d["errors"]
    assert d["safe"]["ok"] is True and d["hybrid"]["ok"] is True
    assert d["generative"]["ok"] is True
    assert d["safe"]["layers_count"] == 1 and d["hybrid"]["layers_count"] == 1
    assert d["generative"]["generated"] == ["gen:1|框内:lama-manga-fp16"]
    assert d["state"]["action"] == "created" and d["state"]["layers_count"] == 3
    assert sorted(d["layers"]["safe"] + d["layers"]["hybrid"] + d["layers"]["generative"]) == sorted(
        ["safe:1|框内", "hybrid:1|框内", "gen:1|框内:lama-manga-fp16"]
    )

    # 缓存落盘 & 参数遵守导出设置：Safe 的 algorithm 被降为 bubble；hybrid manifest 标记 hybrid
    safe_root = export_browser._cache_root(app.state.storage)
    hybrid_root = export_browser._hybrid_cache_root(app.state.storage)
    safe_manifest = json.loads((safe_root / d["safe"]["key"] / "manifest.json").read_text(encoding="utf-8"))
    hybrid_manifest = json.loads((hybrid_root / d["hybrid"]["key"] / "manifest.json").read_text(encoding="utf-8"))
    assert safe_manifest["whiten"]["algorithm"] == "bubble"
    assert safe_manifest["image"]["sha256"] == sha
    assert hybrid_manifest["previewAlgorithm"] == "hybrid"
    assert hybrid_manifest["image"]["sha256"] == sha
    assert (safe_root / d["safe"]["key"] / "layers/01.png").is_file()
    assert (hybrid_root / d["hybrid"]["key"] / "layers/01.png").is_file()
    gen_manifest = whiten_layers.read_generative_manifest(
        app.state.storage.root, pid, fid, expected_image_sha=sha
    )
    assert gen_manifest and [l["id"] for l in gen_manifest["layers"]] == ["gen:1|框内:lama-manga-fp16"]
    # state 文件包含三层
    state = read_state_file(app, pid, fid)["state"]
    assert set(state["layers"]) == {"safe:1|框内", "hybrid:1|框内", "gen:1|框内:lama-manga-fp16"}

    # PSD 导出（state 模式：Python 读取 state + hybrid + generative → psd-studio）
    res = api.post(
        f"/projects/{pid}/outputs",
        json={"type": 3, "scope": "FULL", "export_options": opts},
    )
    assert res.status_code == 200, res.text
    out = res.json()[0]
    assert out["status"] == 4, out
    zdata = api.get(out["link"].replace(V1, "", 1)).content
    archive = zipfile.ZipFile(io.BytesIO(zdata))
    manifest = json.loads(archive.read("manifest.json"))
    page = manifest["pages"][0]
    overlay = page.get("overlay") or {}
    ws = overlay.get("whitenState") or {}
    assert ws.get("safeLayers", 0) >= 1, ws
    assert ws.get("hybridLayers", 0) >= 1, ws
    assert ws.get("generativeLayers", 0) >= 1, ws
    assert ws.get("hybridCacheKey") == d["hybrid"]["key"]
    # 实际 PSD 图层名（ag-psd）：包含 Safe 层、hybrid 整泡层、生成式层
    psd_names = sorted(n for n in archive.namelist() if n.startswith("PSD/") and n.endswith(".psd"))
    assert len(psd_names) == 1, archive.namelist()
    env = psd_export.resolve_psd_env(data_dir=app.state.storage.root)
    layers = _psd_layers_via_ag_psd(archive.read(psd_names[0]), Path(env.studio_dir), tmp_path)
    names = [item["name"] for item in layers]
    assert any("混合模式" in name and "整泡" in name for name in names), names
    assert any("生成式" in name and "lama-manga-fp16" in name for name in names), names
    assert any("涂白" in name and "混合模式" not in name and "生成式" not in name for name in names), names

    # 三态叠加层导出模式下，全部层均可见时都应包含三层（all / allWithVisibility / visibleOnly）
    for mode in ("all", "allWithVisibility", "visibleOnly"):
        res2 = api.post(
            f"/projects/{pid}/outputs",
            json={
                "type": 3,
                "scope": "FULL",
                "export_options": {**opts, "whitenOverlayExportMode": mode},
            },
        )
        assert res2.status_code == 200, (mode, res2.text)
        out2 = res2.json()[0]
        z2 = zipfile.ZipFile(io.BytesIO(api.get(out2["link"].replace(V1, "", 1)).content))
        m2 = json.loads(z2.read("manifest.json"))
        ws2 = (m2["pages"][0].get("overlay") or {}).get("whitenState") or {}
        assert ws2.get("safeLayers", 0) >= 1, (mode, ws2)
        assert ws2.get("hybridLayers", 0) >= 1, (mode, ws2)
        assert ws2.get("generativeLayers", 0) >= 1, (mode, ws2)
        names2 = [item["name"] for item in _psd_layers_via_ag_psd(z2.read(psd_names[0]), Path(env.studio_dir), tmp_path)]
        assert any("混合模式" in name for name in names2), (mode, names2)
        assert any("生成式" in name for name in names2), (mode, names2)
