"""R26-D（task-98）+ R27-B（task-101）：PSD 导出读取导出浏览 whiten state / 生成式层 / hybrid 方法层。

覆盖：
- 新导出设置 whitenExportAll（默认 true）/ whitenGenerativeAuto（默认 false）→ 归一化/别名/校验/CLI。
- whiten state 信封（`<data_dir>/cache/export_browser/whiten-state/<pid>/<fid>.json`）读取 → CLI `--whiten-state-map`。
- 生成式层 manifest（`whiten-generative/<pid>/<fid>/manifest.json`）→ 计划条目（绝对路径/几何/名称），
  image.sha256 校验（stale 忽略）、缺文件/路径越界跳过并 warning。
- R27：hybrid 缓存（`whiten-hybrid/<key>/manifest.json`，按原图 sha256 取最新 createdAt）→ 计划
  `hybridLayers`（id `hybrid:<label_key>`、层名/类别/几何/fallback、绝对路径），缺缓存/stale/缺文件只 warning；
  state 无 hybrid ID 时仍读取（由 psd-studio 默认插到 safe 前）；autoWhiten=false 也复用 hybrid 缓存。
- state image_sha256 与当前页不一致 → 整份 state 忽略（按默认导出）。
- 无 state → 不传 `--whiten-state-map`，旧行为（含 cache-dir 仅在 autoWhiten 时传）；有 state 且 autoWhiten=false
  仍传缓存目录（复用已生成 Safe 缓存层，不现算）。
- manifest 记录 whitenState 统计 / 新增设置默认值 / 警告。

真实 psd-studio 的顺序/隐藏/生成式层行为由 `psd-studio/tests/whiten-state.test.mjs` 覆盖；这里用 fake CLI 验证
Python → CLI 的契约与计划文件。真实端到端另见报告中的临时验证。
"""
from __future__ import annotations

import hashlib
import io
import json
import sys
import zipfile
from pathlib import Path

import pytest

from moeflow_client import psd_export

PID = "p_r26_psd"
FID1 = "f_r26_psd_1"
FID2 = "f_r26_psd_2"
PAGE1 = "0001.png"
PAGE2 = "0002.png"

FAKE_CLI_SOURCE = r'''
import json, os, sys, zipfile
from pathlib import Path

args = sys.argv[1:]

def val(flag, default=None):
    if flag in args:
        return args[args.index(flag) + 1]
    return default

input_zip = next((a for a in args if not a.startswith("--")), None)
out_dir = Path(val("--out"))
lang = val("--lang") or (val("--languages") or "").split(",")[0]
state_map_path = val("--whiten-state-map")
capture = os.environ.get("R26_FAKE_CAPTURE")
state_pages = {}
if capture:
    payload = {"argv": args}
    if state_map_path:
        payload["state_map_path"] = state_map_path
        payload["state_map"] = json.loads(Path(state_map_path).read_text(encoding="utf-8"))
        state_pages = payload["state_map"].get("pages") or {}
    Path(capture).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
elif state_map_path:
    state_pages = (json.loads(Path(state_map_path).read_text(encoding="utf-8")).get("pages") or {})
out_dir.mkdir(parents=True, exist_ok=True)
outputs = []
with zipfile.ZipFile(input_zip) as z:
    images = sorted(n for n in z.namelist() if n.startswith("images/") and not n.endswith("/"))
for n in images:
    name = n.split("/", 1)[1]
    psd_name = Path(name).stem + ".psd"
    data = b"8BPS" + b"\x00" + (lang + "|" + name + "|").encode("utf-8")
    (out_dir / psd_name).write_bytes(data)
    overlay = None
    entry = state_pages.get(name)
    if entry:
        ids = set()
        for arr in (entry.get("state", {}).get("orderByTarget") or {}).values():
            ids.update(arr)
        overlay = {
            "whitenState": {
                "enabled": True,
                "safeLayers": sum(1 for i in ids if str(i).startswith("safe:")),
                "generativeLayers": len(entry.get("generativeLayers") or []),
                "hybridLayers": len(entry.get("hybridLayers") or []),
                "hybridAvailable": len(entry.get("hybridLayers") or []),
                "hybridCacheKey": entry.get("hybridKey") or None,
            },
        }
    outputs.append({
        "file": psd_name, "name": name, "width": 48, "height": 36,
        "textLayers": 0, "indexLayers": 0, "skippedLabels": 0,
        "missingImage": False, "fontsUsed": {}, "warnings": [],
        **({"overlay": overlay} if overlay else {}),
    })
payload = {
    "ok": True, "outputs": outputs, "pages": outputs,
    "stats": {"pages": len(outputs), "textLayers": 0, "indexLayers": 0, "skippedLabels": 0},
    "warnings": [], "skipped": [], "language": lang, "languages": [],
}
print(json.dumps(payload))
'''


@pytest.fixture
def fake_env(tmp_path: Path, monkeypatch):
    studio = tmp_path / "fake-psd-studio"
    studio.mkdir()
    cli = studio / "cli.mjs"
    cli.write_text(FAKE_CLI_SOURCE, encoding="utf-8")
    capture = tmp_path / "capture.json"
    monkeypatch.setenv("R26_FAKE_CAPTURE", str(capture))
    env = psd_export.PsdEnv(
        node=Path(sys.executable), studio_dir=studio, cli=cli, timeout_s=30.0
    )
    return env, capture


def make_all_zip(pages=(PAGE1, PAGE2)) -> tuple[bytes, dict[str, str]]:
    """最小 ALL zip（fake CLI 只读 images/ 名）；返回 (bytes, page → sha256)。"""
    sha: dict[str, str] = {}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for i, name in enumerate(pages, 1):
            data = b"\x89PNG\r\n\x1a\n" + f"page-{i}".encode()
            archive.writestr(f"images/{name}", data)
            sha[name] = hashlib.sha256(data).hexdigest()
        archive.writestr("project.json", json.dumps({"name": "R26 测试"}))
    return buf.getvalue(), sha


def make_duplicate_image_zip(pages=(PAGE1, PAGE2)) -> tuple[bytes, dict[str, str]]:
    """两页使用完全相同原图字节（sha256 相同）的 ALL zip；返回 (bytes, page → 同一 sha)。"""
    shared = b"\x89PNG\r\n\x1a\nduplicate-image-for-hybrid-ids"
    digest = hashlib.sha256(shared).hexdigest()
    sha: dict[str, str] = {}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in pages:
            archive.writestr(f"images/{name}", shared)
            sha[name] = digest
        archive.writestr("project.json", json.dumps({"name": "重复原图页测试"}))
    return buf.getvalue(), sha


def zip_entries(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def browser_root(tmp_path: Path) -> Path:
    return tmp_path / "cache" / "export_browser"


def write_state(
    root: Path,
    *,
    pid: str = PID,
    fid: str = FID1,
    page_name: str = PAGE1,
    image_sha256: str | None = None,
    state: dict | None = None,
    envelope_overrides: dict | None = None,
) -> Path:
    directory = root / "whiten-state" / pid
    directory.mkdir(parents=True, exist_ok=True)
    envelope = {
        "schema": "moeflow.whiten-state.v1",
        "version": 1,
        "project_id": pid,
        "file_id": fid,
        "file_name": page_name,
        "image_sha256": image_sha256,
        "updated_at": "2026-12-29T00:00:00Z",
        "state": state
        if state is not None
        else {
            "version": 1,
            "categories": {
                "bubble": True,
                "text": True,
                "solid": True,
                "dot": True,
                "generative": True,
            },
            "master": True,
            "layers": {
                "safe:1|框内": {"visible": True, "order": 0},
                "safe:2|框内": {"visible": False, "order": 1},
            },
            "orderByTarget": {
                "1|框内": ["safe:1|框内"],
                "2|框内": ["safe:2|框内"],
            },
        },
    }
    if envelope_overrides:
        envelope.update(envelope_overrides)
    path = directory / f"{fid}.json"
    path.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")
    return path


def write_generative(
    root: Path,
    *,
    pid: str = PID,
    fid: str = FID1,
    page_name: str = PAGE1,
    image_sha256: str | None = None,
    layers: list[dict] | None = None,
    manifest_overrides: dict | None = None,
    files: dict[str, bytes] | None = None,
) -> Path:
    page_dir = root / "whiten-generative" / pid / fid
    (page_dir / "layers").mkdir(parents=True, exist_ok=True)
    manifest_layers = []
    for rec in (layers if layers is not None else [{}]):
        manifest_layers.append(
            {
                "id": "gen:1|框内:lama-manga-fp16",
                "target_label_key": "1|框内",
                "label_key": "1|框内",
                "index": 1,
                "group": "框内",
                "category": "generative",
                "source": "generative",
                "model": "lama-manga-fp16",
                "path": "layers/gen_ab12cd34ef56.png",
                "left": 120,
                "top": 90,
                "width": 200,
                "height": 150,
                "bbox": [120, 90, 320, 240],
                **rec,
            }
        )
    for rel, data in (files or {}).items():
        path = page_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    manifest = {
        "schema": "moeflow.whiten-generative.v1",
        "version": 1,
        "project_id": pid,
        "file_id": fid,
        "file_name": page_name,
        "image": {"sha256": image_sha256, "width": 900, "height": 700},
        "model": {"id": "lama-manga-fp16", "file": "lama-manga_fp16.onnx"},
        "layers": manifest_layers,
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    (page_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return page_dir


HYBRID_DEFAULT_LAYERS: list[dict] = [
    {
        "label_key": "1|框内",
        "index": 1,
        "group": "框内",
        "algorithm": "hybrid-b",
        "hybridKind": "b",
        "fallback": "edge",
        "path": "layers/01.png",
        "left": 100,
        "top": 120,
        "right": 160,
        "bottom": 160,
    },
    {
        "label_key": "2|框内",
        "index": 2,
        "group": "框内",
        "algorithm": "hybrid-a",
        "hybridKind": "a",
        "fallback": "inktrace",
        "path": "layers/02.png",
        "left": 600,
        "top": 300,
        "right": 650,
        "bottom": 330,
    },
]


def write_hybrid(
    root: Path,
    *,
    pid: str = PID,
    fid: str = FID1,
    image_sha256: str | None = None,
    key: str | None = None,
    created_at: str = "2026-12-29T00:00:00Z",
    layers: list[dict] | None = None,
    manifest_overrides: dict | None = None,
    files: dict[str, bytes] | None = None,
) -> tuple[Path, str]:
    """写一份 `<root>/whiten-hybrid/<key>/{manifest.json,layers/*.png}`；返回 (目录, key)。"""
    specs = layers if layers is not None else [dict(rec) for rec in HYBRID_DEFAULT_LAYERS]
    if key is None:
        seed = json.dumps(
            {"pid": pid, "fid": fid, "sha": image_sha256, "createdAt": created_at, "layers": specs},
            ensure_ascii=False,
            sort_keys=True,
        )
        key = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    entry = root / "whiten-hybrid" / key
    (entry / "layers").mkdir(parents=True, exist_ok=True)
    manifest_layers: list[dict] = []
    boxes: list[dict] = []
    for rec in specs:
        item = {
            "index": 1,
            "group": "框内",
            "label_key": "1|框内",
            "algorithm": "hybrid-b",
            "hybridKind": "b",
            "fallback": None,
            "path": "layers/01.png",
            "left": 10,
            "top": 10,
            "right": 50,
            "bottom": 40,
            "fill": "#ffffff",
            "fillMode": "solid",
            "maskPx": 100,
            "coverage": 0.9,
            **rec,
        }
        item.setdefault("width", item["right"] - item["left"])
        item.setdefault("height", item["bottom"] - item["top"])
        manifest_layers.append(item)
        boxes.append(
            {
                "index": item["index"],
                "group": item["group"],
                "label_key": item["label_key"],
                "algorithm": item["algorithm"],
                "fallback": item.get("fallback"),
                "hybridKind": item.get("hybridKind"),
                "bbox": {
                    "x0": item["left"],
                    "y0": item["top"],
                    "x1": item["right"],
                    "y1": item["bottom"],
                },
                "layer": item["path"],
            }
        )
    if files is not None:
        for rel, data in files.items():
            path = entry / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    else:
        for item in manifest_layers:
            path = entry / item["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"\x89PNG\r\n\x1a\nHYBRID")
    manifest = {
        "cacheVersion": "whiten-hybrid-cache-v1",
        "algorithmVersion": "whiten-hybrid-v1",
        "previewAlgorithm": "hybrid",
        "key": key,
        "projectId": pid,
        "fileId": fid,
        "image": {"sha256": image_sha256, "width": 900, "height": 700},
        "createdAt": created_at,
        "boxes": boxes,
        "layers": manifest_layers,
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    (entry / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return entry, key


def run_export(
    tmp_path: Path,
    env: psd_export.PsdEnv,
    *,
    options: dict | None = None,
    all_zip: bytes | None = None,
    whiten_cache_dir: str | Path | None = "auto",
    cache_root: Path | None = None,
):
    if all_zip is None:
        all_zip, _sha = make_all_zip()
    kwargs = {}
    if whiten_cache_dir == "auto":
        kwargs["whiten_cache_dir"] = cache_root or browser_root(tmp_path) / "whiten"
    elif whiten_cache_dir is not None:
        kwargs["whiten_cache_dir"] = whiten_cache_dir
    return psd_export.build_psd_export(
        all_zip=all_zip,
        language="zh-CN",
        project={"pid": PID, "name": "R26 测试"},
        output_id="o_r26",
        env=env,
        options=options,
        **kwargs,
    )


def read_manifest(result) -> dict:
    return json.loads(zip_entries(result.data)["manifest.json"])


# ---------------------------------------------------------------------------
# 1. 导出设置字段
# ---------------------------------------------------------------------------
def test_r26_export_option_defaults_aliases_and_cli():
    defaults = psd_export.normalize_psd_export_options(None)
    assert defaults["whitenExportAll"] is True
    assert defaults["whitenOverlayExportMode"] == "allWithVisibility"
    assert defaults["whitenGenerativeAuto"] is False

    snake = psd_export.normalize_psd_export_options(
        {"whiten_export_all": False, "whiten_generative_auto": True}
    )
    assert snake["whitenExportAll"] is False
    assert snake["whitenOverlayExportMode"] == "visibleOnly"
    assert snake["whitenGenerativeAuto"] is True
    # R38：新三态字段；旧 whitenExportAll 兼容映射（true→allWithVisibility / false→visibleOnly）
    assert (
        psd_export.normalize_psd_export_options({"whitenExportAll": True})[
            "whitenOverlayExportMode"
        ]
        == "allWithVisibility"
    )
    assert (
        psd_export.normalize_psd_export_options({"whitenExportAll": False})[
            "whitenOverlayExportMode"
        ]
        == "visibleOnly"
    )
    assert (
        psd_export.normalize_psd_export_options({"whiten_overlay_export_mode": "all"})[
            "whitenOverlayExportMode"
        ]
        == "all"
    )
    assert (
        psd_export.normalize_psd_export_options({"overlayExportMode": "all"})[
            "whitenOverlayExportMode"
        ]
        == "all"
    )
    explicit = psd_export.normalize_psd_export_options(
        {"whitenOverlayExportMode": "all", "whitenExportAll": False}
    )
    assert explicit["whitenOverlayExportMode"] == "all"
    assert explicit["whitenExportAll"] is True
    explicit_vis = psd_export.normalize_psd_export_options(
        {"whitenOverlayExportMode": "visibleOnly", "whitenExportAll": True}
    )
    assert explicit_vis["whitenOverlayExportMode"] == "visibleOnly"
    assert explicit_vis["whitenExportAll"] is False

    # 默认值不产生 CLI 参数（旧行为逐项等价）
    assert "--no-whiten-export-all" not in psd_export.build_psd_cli_args(None)
    assert "--no-whiten-export-all" not in psd_export.build_psd_cli_args({"autoWhiten": True})
    assert "--whiten-overlay-export-mode" not in psd_export.build_psd_cli_args(None)
    # 关闭 → --no-whiten-export-all（即使 autoWhiten=false 也独立生效）
    args = psd_export.build_psd_cli_args({"whitenExportAll": False})
    assert args == [
        "--whiten-overlay-export-mode",
        "visibleOnly",
        "--no-whiten-export-all",
    ]
    args = psd_export.build_psd_cli_args({"autoWhiten": True, "whitenExportAll": False})
    assert "--no-whiten-export-all" in args
    assert "--whiten-overlay-export-mode" in args
    # R38：三态透传（默认 allWithVisibility 不传；all / visibleOnly 显式传）
    assert psd_export.build_psd_cli_args(
        {"whitenOverlayExportMode": "allWithVisibility"}
    ) == []
    assert psd_export.build_psd_cli_args({"whitenOverlayExportMode": "all"}) == [
        "--whiten-overlay-export-mode",
        "all",
    ]
    only_args = psd_export.build_psd_cli_args({"whitenOverlayExportMode": "visibleOnly"})
    assert only_args == [
        "--whiten-overlay-export-mode",
        "visibleOnly",
        "--no-whiten-export-all",
    ]
    # whitenGenerativeAuto 只进 manifest/设置，不传给 psd-studio
    assert "--whiten-generative-auto" not in psd_export.build_psd_cli_args(
        {"whitenGenerativeAuto": True}
    )


@pytest.mark.parametrize("bad", ["bogus", "all_visible_only", 1, [], {"x": 1}])
def test_r38_overlay_export_mode_validation(bad):
    with pytest.raises(psd_export.PsdExportError) as excinfo:
        psd_export.normalize_psd_export_options({"whitenOverlayExportMode": bad})
    assert excinfo.value.code == "PSD_OPTIONS_INVALID"
    assert "whitenOverlayExportMode" in str(excinfo.value)


@pytest.mark.parametrize("key", ["whitenExportAll", "whitenGenerativeAuto"])
@pytest.mark.parametrize("bad", ["maybe", [], {"x": 1}])
def test_r26_export_option_bool_validation(key, bad):
    with pytest.raises(psd_export.PsdExportError) as excinfo:
        psd_export.normalize_psd_export_options({key: bad})
    assert excinfo.value.code == "PSD_OPTIONS_INVALID"


# ---------------------------------------------------------------------------
# 2. state 信封 + 生成式 manifest → CLI 计划
# ---------------------------------------------------------------------------
def test_state_plan_reaches_cli_with_generative_layers(tmp_path: Path, fake_env):
    env, capture = fake_env
    _all_zip, sha = make_all_zip()
    write_state(
        browser_root(tmp_path),
        image_sha256=sha[PAGE1],
        state={
            "version": 1,
            "categories": {
                "bubble": True,
                "text": True,
                "solid": True,
                "dot": True,
                "generative": True,
            },
            "master": True,
            "layers": {
                "safe:1|框内": {"visible": True, "order": 0},
                "safe:2|框内": {"visible": False, "order": 1},
                "gen:1|框内:lama-manga-fp16": {"visible": True, "order": 1},
            },
            "orderByTarget": {
                "1|框内": ["gen:1|框内:lama-manga-fp16", "safe:1|框内"],
                "2|框内": ["safe:2|框内"],
            },
        },
    )
    write_generative(
        browser_root(tmp_path),
        image_sha256=sha[PAGE1],
        files={"layers/gen_ab12cd34ef56.png": b"\x89PNG\r\n\x1a\nGEN"},
    )

    result = run_export(tmp_path, env, options={"autoWhiten": True, "whitenExportAll": True})
    captured = json.loads(capture.read_text(encoding="utf-8"))
    argv = captured["argv"]
    assert "--whiten-state-map" in argv
    plan_path = Path(argv[argv.index("--whiten-state-map") + 1])
    assert plan_path.name == "whiten-state-plan.json"
    plan = captured["state_map"]
    assert plan["projectId"] == PID
    assert list(plan["pages"]) == [PAGE1]
    entry = plan["pages"][PAGE1]
    assert entry["fileId"] == FID1
    assert entry["state"]["orderByTarget"]["1|框内"] == [
        "gen:1|框内:lama-manga-fp16",
        "safe:1|框内",
    ]
    assert entry["state"]["layers"]["safe:2|框内"]["visible"] is False
    gens = entry["generativeLayers"]
    assert len(gens) == 1
    gen = gens[0]
    assert gen["id"] == "gen:1|框内:lama-manga-fp16"
    assert gen["target_label_key"] == "1|框内"
    assert Path(gen["path"]).is_absolute() and Path(gen["path"]).is_file()
    assert gen["left"] == 120 and gen["top"] == 90
    assert gen["width"] == 200 and gen["height"] == 150
    assert gen["model"] == "lama-manga-fp16"

    manifest = read_manifest(result)
    ws = manifest["whitenState"]
    assert ws["enabled"] is True and ws["pages"] == 1
    assert ws["exportAll"] is True
    assert ws["exportMode"] == "allWithVisibility"
    assert ws["generativeLayers"] == 1
    page_state = ws["pageStates"][0]["state"]
    assert page_state["safeLayers"] == 2  # CLI 计划包含全部 Safe 层（顺序/可见性由 psd-builder 应用）
    assert page_state["generativeLayers"] == 1
    assert manifest["options"]["whitenExportAll"] is True
    assert manifest["options"]["whitenOverlayExportMode"] == "allWithVisibility"
    assert manifest["options"]["whitenGenerativeAuto"] is False
    assert manifest["whitenCache"]["hits"] == 0 and manifest["whitenCache"]["misses"] == 0


def test_whiten_export_all_false_is_passed_to_cli_and_manifest(tmp_path: Path, fake_env):
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256=sha[PAGE1])
    result = run_export(
        tmp_path,
        env,
        options={
            "autoWhiten": True,
            "whitenExportAll": False,
            "whitenGenerativeAuto": True,
        },
        all_zip=all_zip,
    )
    argv = json.loads(capture.read_text(encoding="utf-8"))["argv"]
    assert "--no-whiten-export-all" in argv
    assert "--whiten-overlay-export-mode" in argv
    assert argv[argv.index("--whiten-overlay-export-mode") + 1] == "visibleOnly"
    manifest = read_manifest(result)
    assert manifest["options"]["whitenExportAll"] is False
    assert manifest["options"]["whitenOverlayExportMode"] == "visibleOnly"
    assert manifest["options"]["whitenGenerativeAuto"] is True
    assert manifest["whitenState"]["exportAll"] is False
    assert manifest["whitenState"]["exportMode"] == "visibleOnly"
    # 有 state 且只有 1 页有 state：计划只含该页
    assert manifest["whitenState"]["pages"] == 1


def test_whiten_overlay_export_mode_all_is_passed_to_cli_and_manifest(
    tmp_path: Path, fake_env
):
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256=sha[PAGE1])
    result = run_export(
        tmp_path,
        env,
        options={"autoWhiten": True, "whitenOverlayExportMode": "all"},
        all_zip=all_zip,
    )
    argv = json.loads(capture.read_text(encoding="utf-8"))["argv"]
    assert argv[argv.index("--whiten-overlay-export-mode") + 1] == "all"
    assert "--no-whiten-export-all" not in argv
    manifest = read_manifest(result)
    assert manifest["options"]["whitenExportAll"] is True
    assert manifest["options"]["whitenOverlayExportMode"] == "all"
    assert manifest["whitenState"]["exportAll"] is True
    assert manifest["whitenState"]["exportMode"] == "all"


def test_whiten_overlay_export_mode_all_with_visibility_default_not_passed(
    tmp_path: Path, fake_env
):
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256=sha[PAGE1])
    result = run_export(
        tmp_path,
        env,
        options={"autoWhiten": True, "whitenOverlayExportMode": "allWithVisibility"},
        all_zip=all_zip,
    )
    argv = json.loads(capture.read_text(encoding="utf-8"))["argv"]
    assert "--whiten-overlay-export-mode" not in argv
    assert "--no-whiten-export-all" not in argv
    manifest = read_manifest(result)
    assert manifest["options"]["whitenOverlayExportMode"] == "allWithVisibility"
    assert manifest["whitenState"]["exportMode"] == "allWithVisibility"


# ---------------------------------------------------------------------------
# 3. 旧行为兼容 / 无 state
# ---------------------------------------------------------------------------
def test_no_state_keeps_old_behavior(tmp_path: Path, fake_env):
    env, capture = fake_env
    result = run_export(tmp_path, env, options=None)
    argv = json.loads(capture.read_text(encoding="utf-8"))["argv"]
    assert "--whiten-state-map" not in argv
    # autoWhiten 关闭且无 state → 不传缓存目录（task-313 旧行为）
    assert "--whiten-cache-dir" not in argv
    manifest = read_manifest(result)
    assert manifest["options"]["whitenExportAll"] is True
    assert manifest["options"]["whitenGenerativeAuto"] is False
    assert manifest["whitenState"]["enabled"] is False
    assert manifest["whitenState"]["pages"] == 0
    assert all(p.get("whitenState") is None for p in manifest["pages"])

    # autoWhiten 开启且无 state → 仍传缓存目录，但不传 state map
    result_on = run_export(tmp_path, env, options={"autoWhiten": True})
    argv_on = json.loads(capture.read_text(encoding="utf-8"))["argv"]
    assert "--whiten-state-map" not in argv_on
    assert "--whiten-cache-dir" in argv_on
    assert read_manifest(result_on)["whitenState"]["enabled"] is False


def test_state_with_auto_whiten_false_still_passes_cache_dir(tmp_path: Path, fake_env):
    """有 state 但 autoWhiten=false：仍传缓存目录（复用已生成 Safe 缓存层；不现算），并传 state 计划。"""
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256=sha[PAGE1])
    run_export(tmp_path, env, options={"autoWhiten": False, "whitenExportAll": True}, all_zip=all_zip)
    argv = json.loads(capture.read_text(encoding="utf-8"))["argv"]
    assert "--whiten-state-map" in argv
    assert "--whiten-cache-dir" in argv
    assert "--auto-whiten" not in argv


# ---------------------------------------------------------------------------
# 4. stale / 缺文件 / 路径安全
# ---------------------------------------------------------------------------
def test_stale_state_is_ignored(tmp_path: Path, fake_env):
    env, capture = fake_env
    all_zip, _sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256="0" * 64)  # 与当前页不一致
    result = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    argv = json.loads(capture.read_text(encoding="utf-8"))["argv"]
    assert "--whiten-state-map" not in argv
    manifest = read_manifest(result)
    assert manifest["whitenState"]["enabled"] is False
    assert any("stale" in w and PAGE1 in w for w in manifest["warnings"])


def test_stale_generative_manifest_is_ignored_but_state_kept(tmp_path: Path, fake_env):
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256=sha[PAGE1])
    write_generative(
        browser_root(tmp_path),
        image_sha256="f" * 64,  # 生成式 manifest 与当前页不一致
        files={"layers/gen_ab12cd34ef56.png": b"x"},
    )
    result = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    captured = json.loads(capture.read_text(encoding="utf-8"))
    assert "--whiten-state-map" in captured["argv"]
    entry = captured["state_map"]["pages"][PAGE1]
    assert entry["state"]["orderByTarget"]
    assert entry["generativeLayers"] == []
    manifest = read_manifest(result)
    assert any("生成式层" in w and "stale" in w for w in manifest["warnings"])


def test_missing_generative_file_is_skipped_with_warning(tmp_path: Path, fake_env):
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256=sha[PAGE1])
    # 不写 layers/*.png → 文件缺失
    write_generative(browser_root(tmp_path), image_sha256=sha[PAGE1])
    result = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    entry = json.loads(capture.read_text(encoding="utf-8"))["state_map"]["pages"][PAGE1]
    assert entry["generativeLayers"] == []
    manifest = read_manifest(result)
    assert any("生成式层" in w and "文件缺失" in w for w in manifest["warnings"])
    # 状态本身仍生效（Safe 层的可见性/顺序）
    assert manifest["whitenState"]["pages"] == 1


def test_generative_path_traversal_is_rejected(tmp_path: Path, fake_env):
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256=sha[PAGE1])
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"evil")
    write_generative(
        browser_root(tmp_path),
        image_sha256=sha[PAGE1],
        layers=[{"path": "../../../../outside.png"}],
        files={"layers/gen_ab12cd34ef56.png": b"x"},
    )
    result = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    entry = json.loads(capture.read_text(encoding="utf-8"))["state_map"]["pages"][PAGE1]
    assert entry["generativeLayers"] == []
    manifest = read_manifest(result)
    assert any("路径非法" in w or "文件缺失" in w for w in manifest["warnings"])


def test_state_page_mapping_fallback_by_image_sha(tmp_path: Path, fake_env):
    """信封缺 file_name 时按 image_sha256 映射到当前页（R26-C 契约兜底）。"""
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(
        browser_root(tmp_path),
        image_sha256=sha[PAGE2],
        envelope_overrides={"file_name": None},
        state={"version": 1, "layers": {"safe:1|框内": {"visible": False}}},
    )
    run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    plan = json.loads(capture.read_text(encoding="utf-8"))["state_map"]
    assert list(plan["pages"]) == [PAGE2]


def test_bare_state_without_envelope_is_accepted(tmp_path: Path, fake_env):
    """兼容裸 state（无 `state` 信封；与 whiten_layers.read_whiten_state 同规则）。"""
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    state_dir = browser_root(tmp_path) / "whiten-state" / PID
    state_dir.mkdir(parents=True, exist_ok=True)
    bare = {
        "version": 1,
        "file_name": PAGE1,
        "image_sha256": sha[PAGE1],
        "categories": {"bubble": True, "text": True, "solid": True, "dot": True, "generative": True},
        "master": True,
        "layers": {"safe:1|框内": {"visible": False}},
        "orderByTarget": {"1|框内": ["safe:1|框内"]},
    }
    (state_dir / "f_bare.json").write_text(json.dumps(bare, ensure_ascii=False), encoding="utf-8")
    run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    plan = json.loads(capture.read_text(encoding="utf-8"))["state_map"]
    assert list(plan["pages"]) == [PAGE1]
    assert plan["pages"][PAGE1]["fileId"] == "f_bare"
    assert plan["pages"][PAGE1]["state"]["layers"]["safe:1|框内"]["visible"] is False


def test_state_for_other_page_not_in_export_is_ignored(tmp_path: Path, fake_env):
    """章节/部分页导出：不属于本次 ALL zip 的 state 文件不进入计划，也不产生警告。"""
    env, capture = fake_env
    all_zip, _sha = make_all_zip(pages=(PAGE1,))
    write_state(
        browser_root(tmp_path),
        fid=FID2,
        page_name="9999.png",
        image_sha256="a" * 64,
    )
    result = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    argv = json.loads(capture.read_text(encoding="utf-8"))["argv"]
    assert "--whiten-state-map" not in argv
    assert read_manifest(result)["warnings"] == []


def test_two_pages_only_one_with_state(tmp_path: Path, fake_env):
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256=sha[PAGE1])
    result = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    plan = json.loads(capture.read_text(encoding="utf-8"))["state_map"]
    assert list(plan["pages"]) == [PAGE1]
    assert {p["source"] for p in read_manifest(result)["pages"]} == {PAGE1, PAGE2}


def test_corrupt_state_file_is_ignored_without_breaking_export(tmp_path: Path, fake_env):
    env, capture = fake_env
    all_zip, _sha = make_all_zip()
    state_dir = browser_root(tmp_path) / "whiten-state" / PID
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "f_bad.json").write_text("{not json", encoding="utf-8")
    result = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    argv = json.loads(capture.read_text(encoding="utf-8"))["argv"]
    assert "--whiten-state-map" not in argv
    assert any("无法解析" in w for w in read_manifest(result)["warnings"])


# ---------------------------------------------------------------------------
# 5. R27-B（task-101）：hybrid 方法层
# ---------------------------------------------------------------------------
def test_state_plan_includes_latest_matching_hybrid_layers(tmp_path: Path, fake_env):
    """读取该页最新且原图 sha 匹配的 hybrid 缓存 → plan hybridLayers（id/层名/类别/几何/路径）。"""
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(
        browser_root(tmp_path),
        image_sha256=sha[PAGE1],
        state={
            "version": 1,
            "categories": {
                "bubble": True,
                "text": True,
                "solid": True,
                "dot": True,
                "generative": True,
            },
            "master": True,
            "layers": {
                "safe:1|框内": {"visible": True, "order": 0},
                "safe:2|框内": {"visible": True, "order": 1},
                "hybrid:1|框内": {"visible": True, "order": 0},
                "hybrid:2|框内": {"visible": False, "order": 1},
                "gen:1|框内:lama-manga-fp16": {"visible": True, "order": 0},
            },
            "orderByTarget": {
                "1|框内": [
                    "gen:1|框内:lama-manga-fp16",
                    "hybrid:1|框内",
                    "safe:1|框内",
                ],
                "2|框内": ["hybrid:2|框内", "safe:2|框内"],
            },
        },
    )
    write_generative(
        browser_root(tmp_path),
        image_sha256=sha[PAGE1],
        files={"layers/gen_ab12cd34ef56.png": b"\x89PNG\r\n\x1a\nGEN"},
    )
    root = browser_root(tmp_path)
    write_hybrid(
        root,
        image_sha256=sha[PAGE1],
        key="1" * 64,
        created_at="2026-12-29T01:00:00Z",
    )
    _new_dir, new_key = write_hybrid(
        root,
        image_sha256=sha[PAGE1],
        key="2" * 64,
        created_at="2026-12-29T04:00:00Z",
    )
    # 更晚但原图 sha 不一致（stale）的缓存不应被选中。
    write_hybrid(
        root,
        image_sha256="f" * 64,
        key="3" * 64,
        created_at="2026-12-29T05:00:00Z",
        layers=[{**HYBRID_DEFAULT_LAYERS[0], "left": 999, "top": 999, "right": 999, "bottom": 999}],
    )

    result = run_export(
        tmp_path,
        env,
        options={"autoWhiten": True, "whitenExportAll": True},
        all_zip=all_zip,
    )
    plan = json.loads(capture.read_text(encoding="utf-8"))["state_map"]
    entry = plan["pages"][PAGE1]
    assert entry["hybridKey"] == new_key
    hybs = entry["hybridLayers"]
    assert len(hybs) == 2, "只采用最新且 sha 匹配的 hybrid 缓存；stale 缓存不进入计划"
    first, second = hybs
    assert first["id"] == "hybrid:1|框内"
    assert first["target_label_key"] == "1|框内"
    assert first["label_key"] == "1|框内"
    assert first["source"] == "hybrid" and first["engine"] == "hybrid"
    first_path = Path(first["path"])
    assert first_path.is_absolute() and first_path.is_file()
    assert new_key in first_path.parts and first_path.name == "01.png"
    assert first["algorithm"] == "hybrid-b"
    assert first["hybridKind"] == "b"
    assert first["category"] == "bubble"
    assert first["fallback"] == "edge"
    assert first["label"] == "混合模式（整泡）"
    assert first["name"] == "#01 混合模式（整泡）"
    assert first["index"] == 1
    assert first["group"] == "框内"
    assert (
        first["left"],
        first["top"],
        first["right"],
        first["bottom"],
        first["width"],
        first["height"],
    ) == (100, 120, 160, 160, 60, 40)
    assert first["bbox"] == {"x0": 100, "y0": 120, "x1": 160, "y1": 160}
    assert second["id"] == "hybrid:2|框内"
    assert second["target_label_key"] == "2|框内"
    second_path = Path(second["path"])
    assert second_path.is_absolute() and second_path.is_file()
    assert new_key in second_path.parts and second_path.name == "02.png"
    assert second["algorithm"] == "hybrid-a"
    assert second["hybridKind"] == "a"
    assert second["category"] == "text"
    assert second["fallback"] == "inktrace"
    assert second["name"] == "#02 混合模式（仅文字）"
    assert (
        second["left"],
        second["top"],
        second["right"],
        second["bottom"],
        second["width"],
        second["height"],
    ) == (600, 300, 650, 330, 50, 30)
    # 原有 state / 生成式计划不受影响
    assert entry["state"]["orderByTarget"]["1|框内"] == [
        "gen:1|框内:lama-manga-fp16",
        "hybrid:1|框内",
        "safe:1|框内",
    ]
    assert entry["generativeLayers"][0]["id"] == "gen:1|框内:lama-manga-fp16"

    manifest = read_manifest(result)
    ws = manifest["whitenState"]
    assert ws["enabled"] is True and ws["pages"] == 1
    assert ws["hybridLayers"] == 2
    assert ws["hybridPages"] == 1
    page_state = ws["pageStates"][0]["state"]
    assert page_state["hybridLayers"] == 2
    assert page_state["hybridAvailable"] == 2
    assert page_state["hybridCacheKey"] == new_key
    assert not any("hybrid 层" in w for w in manifest["warnings"])


def test_duplicate_image_pages_prefer_same_page_hybrid_cache(tmp_path: Path, fake_env):
    """Round38 修复：重复原图（sha 相同）时优先同页（projectId/fileId）hybrid 缓存。

    PAGE1 自己的缓存更早、PAGE2 的缓存更晚；旧排序 (created, mtime, idsMatch, key) 会让
    PAGE1 选中 PAGE2 的方法层（串页）。同页匹配必须优先于时间。
    """
    env, capture = fake_env
    all_zip, sha = make_duplicate_image_zip()
    root = browser_root(tmp_path)
    write_state(root, fid="f_dup_a", page_name=PAGE1, image_sha256=sha[PAGE1])
    write_state(root, fid="f_dup_b", page_name=PAGE2, image_sha256=sha[PAGE2])
    a_key, b_key = "a" * 64, "b" * 64
    write_hybrid(
        root,
        pid=PID,
        fid="f_dup_a",
        image_sha256=sha[PAGE1],
        key=a_key,
        created_at="2026-12-29T01:00:00Z",
        layers=[
            {
                **HYBRID_DEFAULT_LAYERS[0],
                "left": 11,
                "top": 12,
                "right": 51,
                "bottom": 42,
            }
        ],
    )
    write_hybrid(
        root,
        pid=PID,
        fid="f_dup_b",
        image_sha256=sha[PAGE2],
        key=b_key,
        created_at="2026-12-29T04:00:00Z",
        layers=[
            {
                **HYBRID_DEFAULT_LAYERS[0],
                "left": 77,
                "top": 78,
                "right": 117,
                "bottom": 108,
            }
        ],
    )
    result = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    plan = json.loads(capture.read_text(encoding="utf-8"))["state_map"]
    assert set(plan["pages"]) == {PAGE1, PAGE2}
    page_a = plan["pages"][PAGE1]
    page_b = plan["pages"][PAGE2]
    assert page_a["fileId"] == "f_dup_a" and page_b["fileId"] == "f_dup_b"
    assert page_a["hybridKey"] == a_key, "较早的 PAGE1 应选自己的同页缓存，不能选到更晚的 PAGE2 缓存"
    assert page_b["hybridKey"] == b_key
    assert page_a["hybridLayers"][0]["left"] == 11
    assert page_b["hybridLayers"][0]["left"] == 77
    warnings = read_manifest(result)["warnings"]
    assert not any("没有同页匹配" in w or "回退选择" in w for w in warnings)


def test_duplicate_image_page_without_own_cache_falls_back_with_warning(
    tmp_path: Path, fake_env
):
    """同页无 hybrid 缓存时保留旧行为回退（同 sha 最新缓存），但必须 warning 说明可能来自其他页。"""
    env, capture = fake_env
    all_zip, sha = make_duplicate_image_zip()
    root = browser_root(tmp_path)
    write_state(root, fid="f_dup_a", page_name=PAGE1, image_sha256=sha[PAGE1])
    write_state(root, fid="f_dup_b", page_name=PAGE2, image_sha256=sha[PAGE2])
    b_key = "b" * 64
    write_hybrid(
        root,
        pid=PID,
        fid="f_dup_b",
        image_sha256=sha[PAGE2],
        key=b_key,
        created_at="2026-12-29T04:00:00Z",
    )
    result = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    plan = json.loads(capture.read_text(encoding="utf-8"))["state_map"]
    page_a = plan["pages"][PAGE1]
    page_b = plan["pages"][PAGE2]
    assert page_a["hybridKey"] == b_key, "无同页缓存 → 回退旧行为（同 sha 最新缓存）"
    assert page_b["hybridKey"] == b_key
    warnings = read_manifest(result)["warnings"]
    assert any(
        PAGE1 in w and "没有同页匹配" in w and "回退选择" in w for w in warnings
    ), f"回退选其它页缓存时应 warning：{warnings}"
    assert not any(
        PAGE2 in w and "没有同页匹配" in w for w in warnings
    ), "PAGE2 有自己的同页缓存，不应出现回退 warning"


def test_old_state_without_hybrid_ids_still_gets_hybrid_layers(tmp_path: Path, fake_env):
    """旧 state 未含 hybrid ID / 未列入 orderByTarget 时仍读取 hybrid 缓存并进入计划。"""
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256=sha[PAGE1])
    write_hybrid(browser_root(tmp_path), image_sha256=sha[PAGE1], key="4" * 64)
    result = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    plan = json.loads(capture.read_text(encoding="utf-8"))["state_map"]
    entry = plan["pages"][PAGE1]
    assert "hybrid:1|框内" not in entry["state"]["layers"]
    assert entry["state"]["orderByTarget"] == {
        "1|框内": ["safe:1|框内"],
        "2|框内": ["safe:2|框内"],
    }
    assert [item["id"] for item in entry["hybridLayers"]] == [
        "hybrid:1|框内",
        "hybrid:2|框内",
    ]
    assert entry["hybridKey"] == "4" * 64
    assert read_manifest(result)["whitenState"]["hybridLayers"] == 2


def test_missing_or_stale_hybrid_cache_only_warns(tmp_path: Path, fake_env):
    """hybrid 缓存缺失 / stale：导出成功、计划 hybridLayers=[]，只在 manifest warnings 提示。"""
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256=sha[PAGE1])
    result = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    entry = json.loads(capture.read_text(encoding="utf-8"))["state_map"]["pages"][PAGE1]
    assert entry["hybridLayers"] == []
    assert entry["hybridKey"] == ""
    manifest = read_manifest(result)
    assert any(
        "hybrid 层" in w and PAGE1 in w and "缓存" in w
        for w in manifest["warnings"]
    )
    assert manifest["whitenState"]["enabled"] is True
    assert manifest["whitenState"]["hybridLayers"] == 0
    assert manifest["whitenState"]["hybridPages"] == 0

    # 缓存存在但原图 sha 不一致（stale）→ 同样只 warning、不采用。
    write_hybrid(browser_root(tmp_path), image_sha256="f" * 64, key="5" * 64)
    result2 = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    entry2 = json.loads(capture.read_text(encoding="utf-8"))["state_map"]["pages"][PAGE1]
    assert entry2["hybridLayers"] == []
    assert entry2["hybridKey"] == ""
    manifest2 = read_manifest(result2)
    assert any(
        "hybrid 层" in w and "stale" in w for w in manifest2["warnings"]
    )
    assert manifest2["whitenState"]["hybridPages"] == 0


def test_hybrid_layer_files_missing_or_traversal_skipped_with_warning(tmp_path: Path, fake_env):
    """hybrid 层文件缺失 / 路径越界：跳过该层并 warning；合法层仍进入计划。"""
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256=sha[PAGE1])
    root = browser_root(tmp_path)
    outside = root / "outside-hybrid.png"
    outside.write_bytes(b"evil")
    layers = [
        {**HYBRID_DEFAULT_LAYERS[0], "label_key": "1|框内", "path": "layers/missing.png"},
        {**HYBRID_DEFAULT_LAYERS[1], "label_key": "2|框内", "path": "../../outside-hybrid.png"},
        {
            **HYBRID_DEFAULT_LAYERS[1],
            "label_key": "3|框内",
            "index": 3,
            "path": "layers/03.png",
            "algorithm": "hybrid-n",
            "hybridKind": "n",
            "fallback": "non-bubble",
        },
    ]
    write_hybrid(
        root,
        image_sha256=sha[PAGE1],
        key="6" * 64,
        layers=layers,
        files={"layers/03.png": b"\x89PNG\r\n\x1a\nOK"},
    )
    result = run_export(tmp_path, env, options={"autoWhiten": True}, all_zip=all_zip)
    entry = json.loads(capture.read_text(encoding="utf-8"))["state_map"]["pages"][PAGE1]
    assert entry["hybridKey"] == "6" * 64
    assert [item["id"] for item in entry["hybridLayers"]] == ["hybrid:3|框内"]
    only = entry["hybridLayers"][0]
    assert Path(only["path"]).is_file() and Path(only["path"]).name == "03.png"
    assert only["algorithm"] == "hybrid-n"
    assert only["category"] == "text"
    assert only["name"] == "#03 混合模式（仅文字·非气泡）"
    assert only["fallback"] == "non-bubble"
    manifest = read_manifest(result)
    assert manifest["whitenState"]["hybridLayers"] == 1
    assert any(
        "hybrid:1|框内" in w and "文件缺失或路径非法" in w for w in manifest["warnings"]
    )
    assert any(
        "hybrid:2|框内" in w and "文件缺失或路径非法" in w for w in manifest["warnings"]
    )


def test_auto_whiten_false_still_reads_hybrid_cache(tmp_path: Path, fake_env):
    """autoWhiten=false + state：仍传缓存目录，并读取 hybrid 缓存进入计划（复用已生成层）。"""
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_state(browser_root(tmp_path), image_sha256=sha[PAGE1])
    write_hybrid(browser_root(tmp_path), image_sha256=sha[PAGE1], key="7" * 64)
    result = run_export(
        tmp_path,
        env,
        options={"autoWhiten": False, "whitenExportAll": True},
        all_zip=all_zip,
    )
    captured = json.loads(capture.read_text(encoding="utf-8"))
    argv = captured["argv"]
    assert "--whiten-state-map" in argv
    assert "--whiten-cache-dir" in argv
    assert "--auto-whiten" not in argv
    entry = captured["state_map"]["pages"][PAGE1]
    assert entry["hybridKey"] == "7" * 64
    assert [item["id"] for item in entry["hybridLayers"]] == [
        "hybrid:1|框内",
        "hybrid:2|框内",
    ]
    manifest = read_manifest(result)
    assert manifest["whitenState"]["hybridLayers"] == 2
    assert manifest["options"]["autoWhiten"] is False


def test_hybrid_cache_without_state_does_not_enable_state_mode(tmp_path: Path, fake_env):
    """只有 hybrid 缓存、没有 state：不传 state map，无 state 页旧行为不变。"""
    env, capture = fake_env
    all_zip, sha = make_all_zip()
    write_hybrid(browser_root(tmp_path), image_sha256=sha[PAGE1], key="8" * 64)
    result = run_export(tmp_path, env, options=None, all_zip=all_zip)
    captured = json.loads(capture.read_text(encoding="utf-8"))
    assert "--whiten-state-map" not in captured["argv"]
    assert "--whiten-cache-dir" not in captured["argv"]
    manifest = read_manifest(result)
    assert manifest["whitenState"]["enabled"] is False
    assert manifest["whitenState"]["hybridLayers"] == 0
    assert not any("hybrid 层" in w for w in manifest["warnings"])
