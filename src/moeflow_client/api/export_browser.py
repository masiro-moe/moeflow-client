"""导出浏览（export-browser）后端：涂白预计算缓存 + 状态/overlay/清除（task-313）。

路由（`/local/v1` 前缀由 app.py include_router 加）：
```
POST   /export-browser/whiten/status   body {project_id, file_id, export_options?}
GET    /export-browser/whiten/status   ?project_id=&file_id=[&export_options=<JSON>]（默认设置）
POST   /export-browser/whiten/page     body {project_id, file_id, export_options?, force?}
GET    /export-browser/whiten/overlay  ?project_id=&file_id=&key=      → image/png
DELETE /export-browser/whiten          ?project_id=&file_id=  |  ?all=1
POST   /export-browser/whiten/clear    body/query 同上（兼容别名）
```
- 只读 DB/storage 原图与框；缓存只写 `<data_dir>/cache/export_browser/whiten/<key>/`（临时目录 + 原子 rename；
  key/manifest 校验/写盘全部由 psd-studio `lib/whiten-cache.mjs` 单点负责，Python 不重算 key）。
- key = 版本 + 图像 sha256/宽高 + 目标框几何(slid/rank/position_type/vertices) + 范围 + 涂白设置 + effPpi；
  不含译文/字体/字号/文字方向/图层分组。
- `autoWhiten=false` → status=none / enabled=false / key=null，不创建缓存。
- 命中/现算统计在导出 PSD（`--whiten-cache-dir`）里写 manifest：`whitenCache.hits/misses/totalMs`、
  每页 `whitenCacheHit/whitenMs/whitenCacheKey`。

task-53：**显式混合（实验）模式**（导出浏览预览；PSD 导出在 Round23 起也可通过导出设置选 hybrid）
- `export_options.previewAlgorithm='hybrid'`（或 body/query 的 `preview_algorithm='hybrid'`；缺省 `safe`）
  → 调用 `psd-studio/whiten-hybrid-cache-cli.mjs`（B+ → A+ → N；彩色页整页 skip），
  缓存写到独立目录 `<data_dir>/cache/export_browser/whiten-hybrid/<key>/`，key/版本（whiten-hybrid-v1）与 Safe 隔离。
- hybrid 模式下 `autoWhiten` 缺省视为 true；显式 `autoWhiten=false` 仍返回 none。
- hybrid 预览默认处理全部 labels（框内+框外；以便清除非气泡字），忽略 autoWhitenGroups；
  响应新增 `preview_algorithm/previewAlgorithm`；boxes 的 algorithm 为 `hybrid-b|hybrid-a|hybrid-n|skip`，
  experimentKind/hybridKind 同步标记。PSD 导出路径不读取 previewAlgorithm。
- Round23：导出设置的 `whitenAlgorithm='hybrid'` 成为合法导出算法（PSD 导出为 2 层涂白：
  气泡整泡 + 仅文字，由 psd-studio 处理）；未显式传 previewAlgorithm 时导出浏览自动按 hybrid 预览。
  显式要求 safe 预览时，仅预览把 whitenAlgorithm 回退为 bubble，不把 hybrid 交给 Safe 引擎；
  导出设置本身不变（PSD 仍按 hybrid 导出）。
- overlay 按 key 在两个缓存根中查找；DELETE/clear 默认同时清 Safe + hybrid 该页缓存（可传 preview_algorithm 限定）。

R19：涂白选项拆分为两项（均仅 autoWhiten 时生效）
- `whitenSolidBg`（默认 true）：纯色底涂白（非白纯色底/黑底/暗底擦字回填；Safe 引擎 D1，暗底亮字逐框白字）。
  写入 Node 输入 `whiten.solidBg` → 进 Safe 缓存 key/manifest；切换后旧缓存不命中（stale → 重算）。
- `whitenExperimental`（默认 false）：pattern-bubble 整泡白填（闭合网点/透明气泡净色填充，实验性）；
  旧 `whitenExperimental=true` 保持开启新语义（仍可触发 S1 兼容）；写入 `whiten.experimental` 并进 key/manifest。
- 响应顶层 `whiten` = `manifest.whiten`（含 solidBg/experimental/textureAuto）；hybrid 预览算法独立，忽略这些项。

R25：新增 `whitenTextureAuto`（默认 true；网点/半透明框自动修复，Safe 引擎 S1 ink-only-patch 保留底纹）
- 写入 Node 输入 `whiten.textureAuto` → 进 Safe 缓存 key/manifest（`manifest.whiten.textureAuto`）；默认 true，
  旧 payload 缺字段按 true；显式 false 时 key 变化（stale → 重算）。
- `whitenExperimental` 保留 = pattern-bubble 整泡白填实验（默认 false），与 textureAuto 独立。
- 响应顶层 `whiten` 透传 `manifest.whiten`（含 solidBg/experimental/textureAuto）；手动 `solidBg`/`textureAuto`
  只影响 Safe 引擎；hybrid 预览算法独立，忽略这些 Safe-only 项。boxes/layers 的 `textColor`/`experiment` 原样透传。

R25 追加（lead 决策）：框外自动注记 `whitenAutoOutside`（默认 None=auto；显式 true/false 才生效）
- 写入 Node 输入 `whiten.autoOutside`（null=auto 由引擎按 solidBg||textureAuto 解析；cache 同规则解析并纳入 key）。
  引擎仅对范围外框外（position_type=2/框外）label 尝试 D1/平涂/S1（不整泡填白、不回退 SafeText）。
- 缓存 signature 在 autoOutside 解析为 true 时也 hash 框外 label 几何；manifest.whiten 记录
  `autoOutside`（解析结果）+ `autoOutsideMode`（auto/on/off）。
- 响应顶层 `whiten` 原样透传这些字段；默认 auto 下 preview key 与 PSD 导出 key 一致。

R26（图层管理 / 生成式）：
```
GET    /export-browser/whiten/layer?project_id=&file_id=&key=&path=layers/NN.png
       → 该缓存 key 下 layers/*.png；生成式层传 source=generative&gen_id=<id>（或 path）
GET    /export-browser/whiten/state?project_id=&file_id=        → {exists,state,...}
PUT    /export-browser/whiten/state  body {project_id,file_id,state}  整体替换（幂等读回）
DELETE /export-browser/whiten/state?project_id=&file_id=
POST   /export-browser/whiten/compose body {project_id,file_id,key,layers:[...]}  bottom→top → image/png
POST   /export-browser/whiten/generative body {project_id,file_id,targets,confirm?,auto?,force?}
DELETE /export-browser/whiten/generative?project_id=&file_id=[&all=1]
```
- status/page 新增（旧字段全部保留）：`layer_urls`（Safe 层 `{path:url}`）、`generative_layers`、
  `generative_candidates`（无 Safe 层的建议框）、`generative_model`（模型/运行时可用性）；
  manifest boxes 补 `layer_category`（bubble/text/solid/dot/null）与 `suggested_generative`。
- whiten state 落盘 `<data_dir>/cache/export_browser/whiten-state/<pid>/<fid>.json`（信封，见
  `whiten_layers.py`）；生成式层落盘 `<data_dir>/cache/export_browser/whiten-generative/<pid>/<fid>/`
  （`manifest.json` + `layers/gen_<hash>.png`）；生成式层 id = `gen:<label_key>:<model>`。
- 生成式推理在 `whiten_generative.py`（LaMa-Manga fp16 ONNX，CPU，512 窗口分组）；
  低置信默认不生成 → `needs_confirm`/`needsMaskConfirm`；`confirm=true` 后生成；
  `auto=true` 时即使 confirm 也不自动跑低置信项，targets 省略则取 `generative_candidates`。

R27（多方式图层组；后端只负责多缓存 compose 与层数据）：
- compose `layers[]` 新增逐层 `key`（兼容 cache_key/cacheKey 别名 + label_key 兜底）；`source` 支持
  `safe|hybrid|generative`，同一请求可按 bottom→top 混用三类层；层数上限仍 256。
  `source='safe'` 优先逐层 key（按 Safe→Hybrid 缓存根定位），省略时回退 R26 顶层 key/最新缓存；
  `source='hybrid'` 用逐层 key 从 `whiten-hybrid` 根解析（省略时回退顶层 hybrid key/最新 hybrid 缓存）。
  命中的每个 manifest 都校验 image sha256；层路径必须命中对应 manifest 的 layers 白名单且为
  `layers/*.png`（resolve_layer_file 再防越界）。旧请求（无逐层 key、顶层 key + safe/gen）行为不变。
- hybrid 的 status/page：boxes 保留 `algorithm`/`hybridKind`/`bbox`/`layer`；`layer_urls` 的 URL 自动带
  `preview_algorithm=hybrid`；hybrid 响应里 boxes 的 `layer_category` 按契约 §1.1 修正为
  hybrid-b→bubble、hybrid-a/hybrid-n→text（Safe 映射不变）。
- `/whiten/layer?key=<hybrid key>&path=layers/NN.png` 直接可用（带不带 `preview_algorithm=hybrid` 均可，
  key 是实际判别依据）；落到 hybrid 缓存根时响应头 `X-Whiten-Layer-Source: hybrid`。
"""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .. import exporting, generative_settings as gs, psd_export, whiten_generative, whiten_layers
from ..db import Database
from ..errors import ApiError
from ..models import API_PREFIX
from ..storage import StorageManager
from .deps import get_db, get_storage, require_file, require_project

router = APIRouter(tags=["export-browser"])

_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
_CACHE_SUBDIR = ("cache", "export_browser", "whiten")
_HYBRID_CACHE_SUBDIR = ("cache", "export_browser", "whiten-hybrid")
_SAFE_CLI = "whiten-cache-cli.mjs"
_HYBRID_CLI = "whiten-hybrid-cache-cli.mjs"
_PREVIEW_ALGORITHMS = ("safe", "hybrid")
_URL_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
)


def _url_quote(value: str) -> str:
    """RFC 3986 percent-encoding for query values.

    本地客户端源码需保持无网络客户端 import（`tests/test_p0.py` 会扫描联网客户端
    相关 token），所以这里不引入 URL/HTTP 客户端模块，仅做纯字符串编码。
    """
    parts: list[str] = []
    for ch in str(value):
        if ch in _URL_UNRESERVED:
            parts.append(ch)
        else:
            parts.extend(f"%{byte:02X}" for byte in ch.encode("utf-8"))
    return "".join(parts)


class WhitenRequest(BaseModel):
    project_id: str | None = None
    file_id: str | None = None
    pid: str | None = None
    fid: str | None = None
    export_options: dict[str, Any] | None = None
    preview_algorithm: str | None = None
    force: bool = False
    all: bool = False


class ComposeLayerIn(BaseModel):
    id: str | None = None
    source: str | None = None
    path: str | None = None
    gen_id: str | None = None
    #: R27：逐层缓存 key（Safe 层用 Safe key，hybrid 层用 hybrid key）；省略时回退 R26 顶层 key/最新缓存。
    key: str | None = None
    #: 逐层 key 的兼容别名（key / cache_key / cacheKey 任给其一）。
    cache_key: str | None = None
    cacheKey: str | None = None
    #: 逐层 label_key 兜底（id 以 safe:/hybrid: 开头时也可解析）。
    label_key: str | None = None
    labelKey: str | None = None


class WhitenComposeRequest(BaseModel):
    project_id: str | None = None
    file_id: str | None = None
    pid: str | None = None
    fid: str | None = None
    key: str | None = None
    layers: list[ComposeLayerIn] = Field(default_factory=list)


class WhitenStatePutRequest(BaseModel):
    project_id: str | None = None
    file_id: str | None = None
    pid: str | None = None
    fid: str | None = None
    #: 前端 state 原样存（不校验内部结构；必须为 JSON object）。
    state: Any | None = None


class GenerativeTargetIn(BaseModel):
    label_key: str | None = None
    labelKey: str | None = None
    index: int | None = None
    box: Any | None = None
    needs_confirm: bool | None = None
    needsConfirm: bool | None = None
    confirmed: bool | None = None
    confirm: bool | None = None


class WhitenGenerativeRequest(BaseModel):
    project_id: str | None = None
    file_id: str | None = None
    pid: str | None = None
    fid: str | None = None
    targets: list[GenerativeTargetIn] | None = None
    export_options: dict[str, Any] | None = None
    auto: bool = False
    confirm: bool = False
    confirmed: bool = False
    force: bool = False
    dilate: int | None = None


#: state JSON 上限（字节）；前端 layer 状态正常远小于此。
_MAX_STATE_BYTES = 2 * 1024 * 1024


def _cache_root(storage: StorageManager) -> Path:
    return storage.root.joinpath(*_CACHE_SUBDIR)


def _hybrid_cache_root(storage: StorageManager) -> Path:
    return storage.root.joinpath(*_HYBRID_CACHE_SUBDIR)


def _cache_root_for(storage: StorageManager, preview: str) -> Path:
    return _hybrid_cache_root(storage) if preview == "hybrid" else _cache_root(storage)


def _norm_key(key: Any) -> str:
    return str(key).replace("_", "").replace("-", "").lower()


def _preview_algorithm(export_options: Mapping[str, Any] | None = None, explicit: str | None = None) -> str:
    """解析预览算法：显式参数优先；否则 export_options 里的 previewAlgorithm/preview_algorithm。

    Round23：未显式传预览算法时，若 export_options.whitenAlgorithm='hybrid'（导出设置选了混合模式），
    预览同样走 hybrid（避免 Safe 引擎收到 hybrid 算法）；否则缺省/空 → 'safe'。
    仅允许 safe|hybrid（别名 standard/default/mix/mixed）；未知值 → 422。
    """
    raw: Any = explicit
    if (raw is None or str(raw).strip() == "") and isinstance(export_options, Mapping):
        for key, value in export_options.items():
            if _norm_key(key) == "previewalgorithm":
                raw = value
                break
    if raw is None or str(raw).strip() == "":
        if isinstance(export_options, Mapping):
            for key, value in export_options.items():
                if _norm_key(key) in ("whitenalgorithm", "whitenalgo") and str(value or "").strip().lower() == "hybrid":
                    return "hybrid"
        return "safe"
    value = str(raw).strip().lower()
    if value in ("safe", "standard", "default"):
        return "safe"
    if value in ("hybrid", "mix", "mixed"):
        return "hybrid"
    raise ApiError(422, "EXPORT_OPTIONS_INVALID", f"导出浏览预览算法 previewAlgorithm 仅支持 safe|hybrid：{raw!r}")


def _has_explicit_auto_whiten(export_options: Mapping[str, Any] | None) -> bool:
    return isinstance(export_options, Mapping) and any(_norm_key(k) == "autowhiten" for k in export_options)


def _effective_export_options(export_options: Mapping[str, Any] | None, preview: str) -> dict[str, Any] | None:
    """按预览算法整理传给 whiten CLI 的 export_options。

    - hybrid 预览：autoWhiten 缺省视为 true（显式 false 仍 none）；其它字段原样保留；
    - safe 预览（显式要求 safe 或普通 Safe）：保持原语义；若导出设置选了 hybrid，则仅本次
      预览把 whitenAlgorithm 退回 bubble，避免 Safe 引擎收到非法算法（导出设置本身不变）；
    - Round23：未显式给预览算法且 export_options.whitenAlgorithm='hybrid' 时，
      `_preview_algorithm` 已推断为 hybrid。
    """
    if not isinstance(export_options, Mapping):
        # 顶层 preview_algorithm=hybrid 且未带 export_options：autoWhiten 缺省视为 true。
        return {"autoWhiten": True} if preview == "hybrid" else export_options
    raw = dict(export_options)
    if preview == "hybrid":
        if not _has_explicit_auto_whiten(raw):
            raw["autoWhiten"] = True
        return raw
    for key in list(raw.keys()):
        if _norm_key(key) in ("whitenalgorithm", "whitenalgo") and str(raw[key] or "").strip().lower() == "hybrid":
            raw[key] = "bubble"
    return raw


def _ids(payload: WhitenRequest | None = None, project_id: str | None = None, file_id: str | None = None,
         pid: str | None = None, fid: str | None = None) -> tuple[str, str]:
    pid_v = (payload.project_id if payload else None) or project_id or (payload.pid if payload else None) or pid or ""
    fid_v = (payload.file_id if payload else None) or file_id or (payload.fid if payload else None) or fid or ""
    pid_v = str(pid_v).strip()
    fid_v = str(fid_v).strip()
    if not pid_v or not fid_v:
        raise ApiError(422, "WHITEN_IDS_REQUIRED", "需要 project_id 与 file_id")
    return pid_v, fid_v


def _page(db: Database, storage: StorageManager, pid: str, fid: str) -> dict[str, Any]:
    """校验项目/图片文件并组装单页输入（labels=font 标签结构 + 图片路径/sha/宽高）。"""
    require_project(db, pid)
    fid = str(require_file(db, fid)["fid"])
    file_row = db.query_one(
        "SELECT f.*, io.ext AS blob_ext FROM file f LEFT JOIN image_object io ON io.sha256 = f.sha256 WHERE f.fid = ?",
        (fid,),
    )
    if file_row is None:
        raise ApiError(404, "FILE_NOT_FOUND", f"本地文件不存在: {fid}", fid=fid)
    if str(file_row["pid"]) != pid:
        raise ApiError(404, "FILE_NOT_FOUND", f"文件不属于项目: {fid}", fid=fid, pid=pid)
    if int(file_row["type"] or 0) != 2:
        raise ApiError(422, "FILE_NOT_IMAGE", "导出浏览只支持图片页", file_id=fid)
    sha = str(file_row["sha256"] or "")
    if not sha:
        raise ApiError(422, "IMAGE_MISSING", "图片缺少存储内容（sha256 为空）", file_id=fid)
    ext = str(file_row["blob_ext"] or "").strip().lstrip(".")
    if not ext:
        ct = str(file_row["content_type"] or "").lower()
        ext = "jpg" if "jpeg" in ct else (ct.split("/")[-1] if ct.startswith("image/") else str(file_row["name"] or "").rsplit(".", 1)[-1])
    try:
        image_path = storage.blob_path(sha, ext)
    except Exception as exc:  # noqa: BLE001
        raise ApiError(422, "IMAGE_PATH_INVALID", f"原图路径非法：{exc}", file_id=fid) from exc
    if not Path(image_path).is_file():
        raise ApiError(404, "IMAGE_NOT_FOUND", "原图文件不存在（可能未同步到本地 storage）", file_id=fid)

    rows = db.query_all("SELECT * FROM source WHERE fid = ? ORDER BY rank, slid", (fid,))
    labels: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        src = dict(row)
        src.setdefault("rank", idx - 1)
        src.setdefault("position_type", 1)
        src.setdefault("vertices", src.get("vertices_json") or "[]")
        src.setdefault("slid", row["slid"] if "slid" in row.keys() else None)
        payload = exporting.font_label_payload(idx, None, source=src)
        group = "框外" if int(src.get("position_type") or 1) == 2 else "框内"
        labels.append(
            {
                "i": idx,
                "pos": idx,
                "x": float(row["x"] or 0),
                "y": float(row["y"] or 0),
                "group": group,
                "contents": str(row["content"] or ""),
                "font": payload,
            }
        )
    return {
        "fid": fid,
        "name": str(file_row["name"] or ""),
        "imagePath": str(image_path),
        "imageSha256": sha,
        "width": int(file_row["width"] or 0),
        "height": int(file_row["height"] or 0),
        "labels": labels,
    }


def _whiten_args(export_options: dict[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """export_options → (规范化 psd_export options, Node 输入 whiten/effPpi 段)。

 R19：`whitenSolidBg` 默认 true → `whiten.solidBg`；`whitenExperimental` 默认 false → `whiten.experimental`；
 R25：`whitenTextureAuto` 默认 true → `whiten.textureAuto`（网点/半透明框 S1 自动修复；与 experimental 独立）；
    均进缓存 key/manifest（切换开关会重新计算，不命中旧缓存）。
    """
    try:
        opts = psd_export.normalize_psd_export_options(export_options)
    except psd_export.PsdExportError as exc:
        raise ApiError(422, exc.code, exc.message) from exc
    ppi = float(opts.get("ppi") or 0)
    eff_ppi: int | float = int(ppi) if ppi > 0 else 72
    range_str = str(opts.get("autoWhitenGroups") or opts.get("dialogOverlayLabelGroups") or "框内").strip() or "框内"
    whiten = {
        "algorithm": opts["whitenAlgorithm"],
        "fill": opts["whitenFill"],
        # R19：纯色底涂白（Safe 引擎 D1；默认常开）；进缓存 key/manifest，切换会重新预计算
        "solidBg": bool(opts.get("whitenSolidBg")),
        # R25：网点/半透明框自动修复（Safe 引擎 S1 ink-only-patch；默认常开）；进缓存 key/manifest
        "textureAuto": bool(opts.get("whitenTextureAuto")),
        # R25 追加：框外自动注记（None=auto → solidBg||textureAuto；true/false 显式）；进缓存 key/manifest
        "autoOutside": opts.get("whitenAutoOutside"),
        # task-51：实验模式（默认关；进缓存 key，与普通安全涂白隔离）
        # R19/R25：语义 = pattern-bubble 整泡白填（实验性）；旧 whitenExperimental=true 保持开启新语义
        "experimental": bool(opts.get("autoWhiten") and opts.get("whitenExperimental")),
        "tolerance": int(opts["dialogOverlayTolerance"]),
        "contract": opts["whitenContract"],
        "seedPad": int(opts["whitenSeedPad"]),
        "range": range_str,
    }
    return opts, {"autoWhiten": bool(opts["autoWhiten"]), "whiten": whiten, "effPpi": eff_ppi}


def _run_node(db: Database, storage: StorageManager, pid: str, fid: str, export_options: dict[str, Any] | None,
              *, mode: str, force: bool = False, preview: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """调用 psd-studio 的涂白预计算 CLI（safe: whiten-cache-cli.mjs；hybrid: whiten-hybrid-cache-cli.mjs）。"""
    preview = _preview_algorithm(export_options, preview)
    raw_options = _effective_export_options(export_options, preview)
    opts, wargs = _whiten_args(raw_options)
    if not wargs["autoWhiten"]:
        return (
            {
                "ok": True, "enabled": False, "status": "none", "key": None, "cacheHit": False, "hit": False,
                "manifest": None, "overlayPath": None, "layersCount": 0, "boxes": [], "skipped": [],
                "warnings": [], "partial": False, "effPpi": wargs["effPpi"],
            },
            {"whiten": wargs["whiten"], "effPpi": wargs["effPpi"], "autoWhiten": False, "previewAlgorithm": preview},
        )
    if preview == "hybrid":
        return _run_hybrid_node(db, storage, pid, fid, raw_options, mode=mode, force=force)
    page = _page(db, storage, pid, fid)
    try:
        env = psd_export.resolve_psd_env(data_dir=storage.root)
    except psd_export.PsdToolUnavailable as exc:
        raise ApiError(422, exc.code, exc.message) from exc
    script = Path(env.studio_dir) / _SAFE_CLI
    if not script.is_file():
        raise ApiError(422, "PSD_TOOL_UNAVAILABLE", f"psd-studio 缺少 {_SAFE_CLI}：{script}")
    payload = {
        "projectId": pid, "fileId": fid, "effPpi": wargs["effPpi"],
        "autoWhiten": True,
        "image": {"path": page["imagePath"], "sha256": page["imageSha256"], "width": page["width"], "height": page["height"], "name": page["name"]},
        "labels": page["labels"],
        "whiten": wargs["whiten"],
    }
    cache_root = _cache_root(storage)
    with tempfile.TemporaryDirectory(prefix="mf-whiten-") as tmp:
        inp = Path(tmp) / "input.json"
        inp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        args = [str(env.node), str(script), "--mode", mode, "--input", str(inp), "--cache-dir", str(cache_root), "--json"]
        if force and mode == "page":
            args.append("--force")
        try:
            proc = subprocess.run(
                args, cwd=str(env.studio_dir), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                timeout=min(float(env.timeout_s or 600), 300.0),
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
        except subprocess.TimeoutExpired as exc:
            raise ApiError(504, "WHITEN_TIMEOUT", "涂白预计算超时（psd-studio whiten-cache-cli）") from exc
        out_lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
        data = None
        for line in reversed(out_lines):
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
        if data is None or not data.get("ok"):
            detail = (data or {}).get("error") or (proc.stderr or proc.stdout or "").strip()[-800:] or f"退出码 {proc.returncode}"
            raise ApiError(422, "WHITEN_FAILED", f"涂白预计算失败：{detail}")
    return data, {"whiten": wargs["whiten"], "effPpi": wargs["effPpi"], "autoWhiten": True, "previewAlgorithm": "safe"}


def _run_hybrid_node(db: Database, storage: StorageManager, pid: str, fid: str, export_options: dict[str, Any] | None,
                     *, mode: str, force: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    """调用 psd-studio/whiten-hybrid-cache-cli.mjs（B+ → A+ → N；独立缓存根/版本/key）。"""
    opts, wargs = _whiten_args(export_options)  # 仍用 psd_export 归一化校验 safe 字段（未知 preview 字段被忽略）
    if not wargs["autoWhiten"]:
        return (
            {
                "ok": True, "enabled": False, "status": "none", "key": None, "cacheHit": False, "hit": False,
                "manifest": None, "overlayPath": None, "layersCount": 0, "boxes": [], "skipped": [],
                "warnings": [], "partial": False, "effPpi": wargs["effPpi"], "previewAlgorithm": "hybrid",
            },
            {"whiten": wargs["whiten"], "effPpi": wargs["effPpi"], "autoWhiten": False, "previewAlgorithm": "hybrid"},
        )
    page = _page(db, storage, pid, fid)
    try:
        env = psd_export.resolve_psd_env(data_dir=storage.root)
    except psd_export.PsdToolUnavailable as exc:
        raise ApiError(422, exc.code, exc.message) from exc
    script = Path(env.studio_dir) / _HYBRID_CLI
    if not script.is_file():
        raise ApiError(422, "PSD_TOOL_UNAVAILABLE", f"psd-studio 缺少 {_HYBRID_CLI}：{script}")
    # hybrid 预览默认处理全部 labels（框内+框外；N/A+ 需要非气泡字）；忽略 autoWhitenGroups 的筛选。
    groups = sorted({str(label.get("group") or "").strip() for label in page["labels"] if str(label.get("group") or "").strip()})
    if not groups:
        groups = ["框内"]
    whiten_hybrid = {
        "algorithm": "hybrid",
        "range": groups,
        "previewAlgorithm": "hybrid",
    }
    payload = {
        "projectId": pid, "fileId": fid, "effPpi": wargs["effPpi"],
        "autoWhiten": True,
        "image": {"path": page["imagePath"], "sha256": page["imageSha256"], "width": page["width"], "height": page["height"], "name": page["name"]},
        "labels": page["labels"],
        "whiten": whiten_hybrid,
    }
    cache_root = _hybrid_cache_root(storage)
    with tempfile.TemporaryDirectory(prefix="mf-whiten-hybrid-") as tmp:
        inp = Path(tmp) / "input.json"
        inp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        args = [str(env.node), str(script), "--mode", mode, "--input", str(inp), "--cache-dir", str(cache_root), "--json"]
        if force and mode == "page":
            args.append("--force")
        try:
            proc = subprocess.run(
                args, cwd=str(env.studio_dir), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                timeout=min(float(env.timeout_s or 600), 300.0),
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
        except subprocess.TimeoutExpired as exc:
            raise ApiError(504, "WHITEN_TIMEOUT", "混合涂白预计算超时（psd-studio whiten-hybrid-cache-cli）") from exc
        out_lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
        data = None
        for line in reversed(out_lines):
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
        if data is None or not data.get("ok"):
            detail = (data or {}).get("error") or (proc.stderr or proc.stdout or "").strip()[-800:] or f"退出码 {proc.returncode}"
            raise ApiError(422, "WHITEN_FAILED", f"混合涂白预计算失败：{detail}")
    return data, {"whiten": wargs["whiten"], "effPpi": wargs["effPpi"], "autoWhiten": True, "previewAlgorithm": "hybrid"}


def _overlay_url(pid: str, fid: str, key: str) -> str:
    return (
        f"{API_PREFIX}/export-browser/whiten/overlay?"
        f"project_id={_url_quote(pid)}&file_id={_url_quote(fid)}&key={_url_quote(key)}"
    )


def _whiten_summary(manifest: dict[str, Any] | None) -> dict[str, Any] | None:
    """当前生效涂白设置摘要（响应顶层 `whiten`）。

    透传 `manifest.whiten`（R25 起含 solidBg/experimental/textureAuto）；旧 manifest（R25 前/旧缓存）
    缺 textureAuto 时补默认 true 作为展示值，manifest 本身原样返回不做改写。
    """
    if not isinstance(manifest, dict):
        return None
    whiten = manifest.get("whiten")
    if not isinstance(whiten, dict):
        return None
    out = dict(whiten)
    # 仅 Safe manifest（旧 manifest 有 solidBg/experimental；hybrid manifest 无这些字段）补 R25 默认值；
    # hybrid 预览忽略 textureAuto，不向响应里注入误导性字段。
    if "solidBg" in whiten or "experimental" in whiten:
        out.setdefault("textureAuto", True)
    return out


def _layer_url(pid: str, fid: str, key: str, path: str, preview_algorithm: str | None = None) -> str:
    url = (
        f"{API_PREFIX}/export-browser/whiten/layer?"
        f"project_id={_url_quote(pid)}&file_id={_url_quote(fid)}&key={_url_quote(key)}"
        f"&path={_url_quote(path)}"
    )
    if preview_algorithm:
        url += f"&preview_algorithm={_url_quote(preview_algorithm)}"
    return url


def _hybrid_box_category(box: Mapping[str, Any]) -> str | None:
    """R27 §1.1：hybrid 层分类 hybrid-b→bubble，hybrid-a/hybrid-n→text；skip/无层→None。"""
    if not isinstance(box, Mapping) or not box.get("layer"):
        return None
    algorithm = str(box.get("algorithm") or "").strip().lower()
    kind = str(box.get("hybridKind") or "").strip().lower()
    if algorithm == "hybrid-b" or kind == "b":
        return "bubble"
    if algorithm in ("hybrid-a", "hybrid-n") or kind in ("a", "n"):
        return "text"
    return None


def _generative_url(pid: str, fid: str, gen_id: str | None, path: str | None = None) -> str:
    parts = [
        f"project_id={_url_quote(pid)}",
        f"file_id={_url_quote(fid)}",
        "source=generative",
    ]
    if gen_id:
        parts.append(f"gen_id={_url_quote(str(gen_id))}")
    if path:
        parts.append(f"path={_url_quote(str(path))}")
    return f"{API_PREFIX}/export-browser/whiten/layer?" + "&".join(parts)


def _add_generative_urls(pid: str, fid: str, layers: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for layer in layers or []:
        if not isinstance(layer, dict):
            continue
        item = dict(layer)
        item["url"] = _generative_url(pid, fid, item.get("id"), item.get("path"))
        out.append(item)
    return out


def _generative_layers_payload(storage: StorageManager, pid: str, fid: str, image_sha: str) -> list[dict[str, Any]]:
    """当前页有效的生成式层（image sha 不符 = stale → 空）。"""
    if not image_sha:
        return []
    try:
        manifest = whiten_layers.read_generative_manifest(
            storage.root, pid, fid, expected_image_sha=image_sha
        )
    except Exception:  # noqa: BLE001
        return []
    if not manifest:
        return []
    return _add_generative_urls(pid, fid, manifest.get("layers") or [])


def _safe_manifest_for_page(storage: StorageManager, pid: str, fid: str, image_sha: str) -> dict[str, Any] | None:
    """该页最新 Safe 缓存 manifest（image sha 必须匹配；用于建议项判定）。"""
    latest = _latest_entry(_cache_root(storage), pid, fid, image_sha)
    if latest is None:
        return None
    if (latest.get("image") or {}).get("sha256") != image_sha:
        return None
    return latest


def _generative_support_layers(
    storage: StorageManager,
    pid: str,
    fid: str,
    image_sha: str,
    target_keys: set[str],
) -> list[dict[str, Any]]:
    """R28：收集同框 Safe/hybrid 缓存层，作为生成掩膜的支撑域（仅裁剪气泡角部等非文字区域）。

    只读缓存、不新增/修改文件；缓存缺失/版本不符或层文件不存在时返回空（生成保持旧行为）。
    """
    by_key: dict[str, dict[str, list[dict[str, Any]]]] = {}
    if not target_keys:
        return []
    for root, source in ((_cache_root(storage), "safe"), (_hybrid_cache_root(storage), "hybrid")):
        latest = _latest_entry(root, pid, fid, image_sha)
        if not latest:
            continue
        if image_sha and (latest.get("image") or {}).get("sha256") != image_sha:
            continue
        key = str(latest.get("key") or "")
        if not _KEY_RE.match(key):
            continue
        cache_dir = root / key
        for box in latest.get("boxes") or []:
            if not isinstance(box, Mapping):
                continue
            label_key = str(box.get("label_key") or "").strip()
            if not label_key and box.get("index") is not None:
                label_key = f"{box.get('index')}|{box.get('group') or '框内'}"
            if label_key not in target_keys:
                continue
            rel = box.get("layer")
            bbox = box.get("bbox")
            if not whiten_layers.is_layer_rel_path(rel) or not isinstance(bbox, Mapping):
                continue
            layer_path = cache_dir / str(rel)
            if not layer_path.is_file():
                continue
            try:
                box_bbox = [int(bbox[k]) for k in ("x0", "y0", "x1", "y1")]
            except (KeyError, TypeError, ValueError):
                continue
            algorithm = str(box.get("algorithm") or "").strip().lower()
            is_bubble = (source == "safe" and algorithm == "bubble") or (
                source == "hybrid" and algorithm == "hybrid-b"
            )
            kind = "bubble" if is_bubble else "text"
            entries = by_key.setdefault(label_key, {"text": [], "bubble": []})[kind]
            entries.append(
                {
                    "label_key": label_key,
                    "kind": kind,
                    "path": str(layer_path),
                    "bbox": box_bbox,
                }
            )
    # R28 选择规则：有文字类确定性层（SafeText / hybrid-a/n）→ 只用文字支撑；
    # 仅有气泡类层（SafeBubble / hybrid-b）→ 标记为 bubble，交由生成端用图像亮区检测气泡内部
    #（气泡层本身可能把角部速度线/白底连进来，不能直接当文字支撑）。
    out: list[dict[str, Any]] = []
    for label_key in sorted(target_keys):
        bucket = by_key.get(label_key)
        if not bucket:
            continue
        if bucket["text"]:
            out.extend(bucket["text"])
        elif bucket["bubble"]:
            out.append(
                {
                    "label_key": label_key,
                    "kind": "bubble",
                    "bbox": bucket["bubble"][0]["bbox"],
                }
            )
    return out


def _decorate_response(
    db: Database, storage: StorageManager, pid: str, fid: str, out: dict[str, Any]
) -> dict[str, Any]:
    """R26：给 status/page 响应补 layer_urls / generative_layers / candidates / 模型信息。

    旧字段全部保留；生成式读取失败不影响旧字段/接口（降级为空）。
    """
    manifest = out.get("manifest") if isinstance(out.get("manifest"), dict) else None
    # stale 响应里 out["key"] 是「当前设置的新 key」，而 manifest 是旧缓存 → 层 URL 必须用 manifest.key。
    cache_key = str((manifest or {}).get("key") or out.get("key") or "")
    image_sha = ""
    targets: list[dict[str, Any]] = []
    try:
        page = _page(db, storage, pid, fid)
        image_sha = page["imageSha256"]
        width = int(page.get("width") or 0)
        height = int(page.get("height") or 0)
        if not width or not height:
            try:
                width, height = whiten_generative.image_size(page["imagePath"])
            except Exception:  # noqa: BLE001
                width = height = 0
        targets = whiten_generative.page_targets(
            page["labels"], width, height
        )
    except ApiError:
        # autoWhiten=false 等早退分支可能未校验项目/文件；保持旧行为（不因装饰失败改变响应）。
        targets = []
    # manifest 的原图 sha 与当前页不一致 = 缓存对当前原图无效 → 不返回其 layer_urls / 不当作确定性层
    manifest_ok = bool(manifest) and (not image_sha or (manifest.get("image") or {}).get("sha256") == image_sha)
    # R27：hybrid 响应的层 URL 带上 preview_algorithm=hybrid（layer 端点同时按 key 自动判别，二者皆可）。
    preview_eff = str(out.get("preview_algorithm") or out.get("previewAlgorithm") or "").strip().lower()
    layer_hint = "hybrid" if (preview_eff == "hybrid" or (manifest or {}).get("previewAlgorithm") == "hybrid") else None
    layer_urls: dict[str, str] = {}
    if manifest and manifest_ok and cache_key:
        for layer in manifest.get("layers") or []:
            if not isinstance(layer, dict):
                continue
            rel = layer.get("path")
            if whiten_layers.is_layer_rel_path(rel):
                layer_urls[str(rel)] = _layer_url(pid, fid, cache_key, str(rel), layer_hint)
    out["layer_urls"] = layer_urls
    out["generative_layers"] = _generative_layers_payload(storage, pid, fid, image_sha) if image_sha else []
    safe_manifest = manifest if manifest_ok else None
    if safe_manifest is None and image_sha:
        safe_manifest = _safe_manifest_for_page(storage, pid, fid, image_sha)
    try:
        out["generative_candidates"] = (
            whiten_generative.suggest_candidates(targets, safe_manifest) if targets else []
        )
    except Exception:  # noqa: BLE001
        out["generative_candidates"] = []
    out["generative_model"] = whiten_generative.model_info(storage.root)
    if manifest is not None:
        annotated = whiten_layers.annotate_boxes(manifest)
        if annotated is not None:
            # R27 §1.1：hybrid 方法层分类与 Safe 不同（hybrid-a/n 属 text）；仅在 hybrid 响应上覆盖，
            # Safe 映射与 whiten_layers.layer_category 的旧行为保持不变。
            hybrid_preview = (
                preview_eff == "hybrid"
                or str(manifest.get("previewAlgorithm") or "").strip().lower() == "hybrid"
            )
            if hybrid_preview:
                hybrid_boxes: list[Any] = []
                for box in annotated.get("boxes") or []:
                    category = _hybrid_box_category(box) if isinstance(box, Mapping) else None
                    if category is not None:
                        box = {**box, "layer_category": category}
                    hybrid_boxes.append(box)
                annotated = {**annotated, "boxes": hybrid_boxes}
            out["manifest"] = annotated
            out["boxes"] = annotated.get("boxes") or []
    return out


def _wrap(node: dict[str, Any], pid: str, fid: str, preview: str = "safe") -> dict[str, Any]:
    manifest = node.get("manifest") or None
    overlay_path = node.get("overlayPath") or None
    overlay_url = None
    if manifest and overlay_path and Path(str(overlay_path)).is_file():
        overlay_key = str(manifest.get("key") or node.get("key") or "")
        if overlay_key:
            overlay_url = _overlay_url(pid, fid, overlay_key)
    status = str(node.get("status") or "none")
    preview_eff = str(node.get("previewAlgorithm") or preview or "safe")
    out: dict[str, Any] = {
        "ok": True,
        "project_id": pid,
        "file_id": fid,
        "key": node.get("key"),
        "status": status,
        "enabled": bool(node.get("enabled", True)),
        "partial": bool(node.get("partial", False)),
        "cache_hit": bool(node.get("cacheHit", node.get("cache_hit", False))),
        "cacheHit": bool(node.get("cacheHit", node.get("cache_hit", False))),
        "manifest": manifest,
        "overlay_url": overlay_url,
        "layers_count": int(node.get("layersCount") or (len(manifest.get("layers", [])) if manifest else 0)),
        "boxes": node.get("boxes") or (manifest.get("boxes", []) if manifest else []),
        "skipped": node.get("skipped") or (manifest.get("skipped", []) if manifest else []),
        "warnings": node.get("warnings") or (manifest.get("warnings", []) if manifest else []),
        "effPpi": node.get("effPpi"),
        "latest_key": node.get("latestKey"),
        "cache_key": node.get("key"),
        # R19/R25：当前生效的涂白设置摘要（manifest.whiten 含 solidBg/experimental/textureAuto；无 manifest 时为 null）
        "whiten": _whiten_summary(manifest),
        "preview_algorithm": preview_eff,
        "previewAlgorithm": preview_eff,
    }
    if manifest is not None:
        # API 返回的 manifest 补 status（磁盘 manifest 不存状态；ready 的可能是当前 key 或 stale 的旧 entry）
        out["manifest"] = {**manifest, "status": "stale" if status == "stale" else "ready"}
    if node.get("durationMs") is not None:
        out["durationMs"] = node["durationMs"]
    return out


def _status_or_page(db: Database, storage: StorageManager, pid: str, fid: str, export_options: dict[str, Any] | None,
                    *, mode: str, force: bool = False, preview: str | None = None) -> dict[str, Any]:
    preview_eff = _preview_algorithm(export_options, preview)
    # 状态查询未带 export_options（例如前端只 GET ?project_id=&file_id=）：无法按当前设置算 key，
    # 回退为「该页最新缓存」摘要（有则 ready，无则 none；settings_known=false）。带 options 时严格按 key 比对。
    # 预览算法由 preview_algorithm / export_options.previewAlgorithm 决定（缺省 safe；hybrid 走独立缓存根）。
    if mode == "status" and export_options is None:
        page = _page(db, storage, pid, fid)
        cache_root = _cache_root_for(storage, preview_eff)
        latest = _latest_entry(cache_root, pid, fid, page["imageSha256"])
        if latest is None:
            out = {
                "ok": True, "project_id": pid, "file_id": fid, "key": None, "status": "none",
                "enabled": True, "partial": False, "cache_hit": False, "cacheHit": False, "manifest": None,
                "overlay_url": None, "layers_count": 0, "boxes": [], "skipped": [], "warnings": [],
                "effPpi": None, "latest_key": None, "cache_key": None, "settings_known": False,
                "whiten": None,
                "preview_algorithm": preview_eff, "previewAlgorithm": preview_eff,
            }
            return _decorate_response(db, storage, pid, fid, out)
        manifest = {**latest, "status": "ready"}
        out = {
            "ok": True, "project_id": pid, "file_id": fid, "key": latest["key"], "status": "ready",
            "enabled": True, "partial": bool(latest.get("partial")), "cache_hit": True, "cacheHit": True,
            "manifest": manifest, "overlay_url": _overlay_url(pid, fid, latest["key"]),
            "layers_count": len(latest.get("layers") or []),
            "boxes": latest.get("boxes") or [], "skipped": latest.get("skipped") or [],
            "warnings": latest.get("warnings") or [], "effPpi": latest.get("effPpi"),
            "latest_key": latest["key"], "cache_key": latest["key"], "settings_known": False,
            "whiten": _whiten_summary(latest),
            "preview_algorithm": preview_eff, "previewAlgorithm": preview_eff,
        }
        return _decorate_response(db, storage, pid, fid, out)
    data, _meta = _run_node(db, storage, pid, fid, export_options, mode=mode, force=force, preview=preview_eff)
    out = _wrap(data, pid, fid, preview_eff)
    out["settings_known"] = export_options is not None
    return _decorate_response(db, storage, pid, fid, out)


@router.post("/export-browser/whiten/status")
def whiten_status_post(payload: WhitenRequest, db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage)):
    pid, fid = _ids(payload)
    return _status_or_page(db, storage, pid, fid, payload.export_options, mode="status", preview=payload.preview_algorithm)


@router.get("/export-browser/whiten/status")
def whiten_status_get(
    project_id: str | None = Query(None), file_id: str | None = Query(None),
    pid: str | None = Query(None), fid: str | None = Query(None),
    export_options: str | None = Query(None),
    preview_algorithm: str | None = Query(None),
    db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage),
):
    pid_v, fid_v = _ids(None, project_id, file_id, pid, fid)
    opts: dict[str, Any] | None = None
    if export_options:
        try:
            parsed = json.loads(export_options)
            if isinstance(parsed, dict):
                opts = parsed
        except ValueError:
            raise ApiError(422, "EXPORT_OPTIONS_INVALID", "export_options 需要 JSON 对象")
    return _status_or_page(db, storage, pid_v, fid_v, opts, mode="status", preview=preview_algorithm)


@router.post("/export-browser/whiten/page")
def whiten_page_post(payload: WhitenRequest, db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage)):
    pid, fid = _ids(payload)
    if not (payload.project_id or payload.pid or payload.file_id or payload.fid):
        raise ApiError(422, "WHITEN_IDS_REQUIRED", "需要 project_id 与 file_id")
    return _status_or_page(db, storage, pid, fid, payload.export_options, mode="page", force=bool(payload.force), preview=payload.preview_algorithm)


def _entry_manifest(cache_root: Path, key: str) -> dict[str, Any] | None:
    if not _KEY_RE.match(str(key or "")):
        return None
    mpath = cache_root / key / "manifest.json"
    try:
        m = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(m, dict) or m.get("key") != key:
        return None
    return m


def _latest_entry(cache_root: Path, project_id: str, file_id: str, image_sha: str | None = None) -> dict[str, Any] | None:
    if not cache_root.is_dir():
        return None
    best = None
    for child in cache_root.iterdir():
        if not child.is_dir() or not _KEY_RE.match(child.name) or child.name.startswith("."):
            continue
        m = _entry_manifest(cache_root, child.name)
        if not m:
            continue
        owned = m.get("projectId") == project_id and m.get("fileId") == file_id
        unowned_same_image = (not m.get("projectId") and image_sha and (m.get("image") or {}).get("sha256") == image_sha)
        if owned or unowned_same_image:
            if best is None or str(m.get("createdAt") or "") > str(best.get("createdAt") or ""):
                best = m
    return best


@router.get("/export-browser/whiten/overlay")
def whiten_overlay_get(
    project_id: str | None = Query(None), file_id: str | None = Query(None),
    pid: str | None = Query(None), fid: str | None = Query(None),
    key: str | None = Query(None),
    preview_algorithm: str | None = Query(None),
    db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage),
):
    pid_v, fid_v = _ids(None, project_id, file_id, pid, fid)
    page = _page(db, storage, pid_v, fid_v)
    safe_root = _cache_root(storage)
    hybrid_root = _hybrid_cache_root(storage)
    preview_explicit = _preview_algorithm(None, preview_algorithm) if preview_algorithm is not None else None
    if preview_explicit == "hybrid":
        roots = [hybrid_root, safe_root]
    elif preview_explicit == "safe":
        roots = [safe_root, hybrid_root]
    else:
        roots = [safe_root, hybrid_root]
    cache_root = safe_root
    if key:
        if not _KEY_RE.match(key):
            raise ApiError(422, "WHITEN_KEY_INVALID", "key 必须是 64 位十六进制 sha256")
        manifest = None
        for root in roots:
            m = _entry_manifest(root, key)
            if m is not None:
                manifest = m
                cache_root = root
                break
    else:
        cache_root = _cache_root_for(storage, preview_explicit or "safe")
        manifest = _latest_entry(cache_root, pid_v, fid_v, page["imageSha256"])
    if not manifest:
        raise ApiError(404, "WHITEN_CACHE_NOT_FOUND", "该页还没有涂白缓存（请先预计算）", file_id=fid_v)
    if (manifest.get("image") or {}).get("sha256") != page["imageSha256"]:
        raise ApiError(409, "WHITEN_CACHE_STALE", "缓存对应的原图与当前页不一致，请重新预计算", file_id=fid_v)
    overlay_file = cache_root / manifest["key"] / "overlay.png"
    if not overlay_file.is_file():
        raise ApiError(404, "WHITEN_OVERLAY_NOT_FOUND", "涂白 overlay 文件不存在（缓存损坏，请重新预计算）")
    body = overlay_file.read_bytes()
    preview_eff = "hybrid" if (manifest.get("previewAlgorithm") == "hybrid" or cache_root == hybrid_root) else "safe"
    return Response(
        content=body, media_type="image/png",
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Whiten-Cache-Key": str(manifest["key"]),
            "X-Whiten-Cache-Created-At": str(manifest.get("createdAt") or ""),
            "X-Whiten-Preview-Algorithm": preview_eff,
            "X-Whiten-Algorithm-Version": str(manifest.get("algorithmVersion") or ""),
        },
    )


def _delete_cache(cache_root: Path, pid: str | None, fid: str | None, *, all_: bool = False, image_sha: str | None = None) -> dict[str, Any]:
    if not cache_root.is_dir():
        return {"ok": True, "cleared_entries": 0, "cleared": 0, "keys": []}
    removed: list[str] = []
    for child in list(cache_root.iterdir()):
        if not child.is_dir():
            continue
        if child.name.startswith(".tmp-") or child.name.startswith(".old-"):
            try:
                import shutil
                shutil.rmtree(child, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass
            continue
        if not _KEY_RE.match(child.name):
            continue
        if all_:
            try:
                import shutil
                shutil.rmtree(child, ignore_errors=True)
                removed.append(child.name)
            except Exception:  # noqa: BLE001
                pass
            continue
        m = _entry_manifest(cache_root, child.name)
        if not m:
            continue
        owned = m.get("projectId") == pid and m.get("fileId") == fid
        unowned_same_image = (not m.get("projectId") and image_sha and (m.get("image") or {}).get("sha256") == image_sha)
        if owned or unowned_same_image:
            try:
                import shutil
                shutil.rmtree(child, ignore_errors=True)
                removed.append(child.name)
            except Exception:  # noqa: BLE001
                pass
    return {"ok": True, "cleared_entries": len(removed), "cleared": len(removed), "keys": removed}


def _delete_roots(roots: list[Path], pid: str | None, fid: str | None, *, all_: bool = False, image_sha: str | None = None) -> dict[str, Any]:
    """在多个缓存根（safe + hybrid）上执行清除并合并结果。"""
    keys: list[str] = []
    for root in roots:
        try:
            res = _delete_cache(root, pid, fid, all_=all_, image_sha=image_sha)
        except Exception:  # noqa: BLE001
            continue
        keys.extend(res.get("keys") or [])
    return {"ok": True, "cleared_entries": len(keys), "cleared": len(keys), "keys": keys}


def _delete_roots_for(storage: StorageManager, preview: str | None) -> list[Path]:
    if preview == "hybrid":
        return [_hybrid_cache_root(storage)]
    if preview == "safe":
        return [_cache_root(storage)]
    return [_cache_root(storage), _hybrid_cache_root(storage)]


@router.delete("/export-browser/whiten")
def whiten_clear_delete(
    project_id: str | None = Query(None), file_id: str | None = Query(None),
    pid: str | None = Query(None), fid: str | None = Query(None),
    all: bool = Query(False),
    preview_algorithm: str | None = Query(None),
    db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage),
):
    preview = _preview_algorithm(None, preview_algorithm) if preview_algorithm is not None else None
    roots = _delete_roots_for(storage, preview)
    if all:
        return _delete_roots(roots, None, None, all_=True)
    pid_v, fid_v = _ids(None, project_id, file_id, pid, fid)
    page = _page(db, storage, pid_v, fid_v)
    return _delete_roots(roots, pid_v, fid_v, image_sha=page["imageSha256"])


@router.post("/export-browser/whiten/clear")
def whiten_clear_post(
    payload: WhitenRequest | None = None,
    all: bool = Query(False),
    project_id: str | None = Query(None), file_id: str | None = Query(None),
    pid: str | None = Query(None), fid: str | None = Query(None),
    preview_algorithm: str | None = Query(None),
    db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage),
):
    preview_raw = preview_algorithm or (payload.preview_algorithm if payload else None)
    preview = _preview_algorithm(None, preview_raw) if preview_raw else None
    roots = _delete_roots_for(storage, preview)
    all_flag = bool(all or (payload.all if payload else False))
    if all_flag:
        return _delete_roots(roots, None, None, all_=True)
    pid_v, fid_v = _ids(payload, project_id, file_id, pid, fid)
    page = _page(db, storage, pid_v, fid_v)
    return _delete_roots(roots, pid_v, fid_v, image_sha=page["imageSha256"])


# ===========================================================================
# R26：图层文件服务 / 状态存储 / 预览合成 / 生成式批量
# ===========================================================================


def _safe_layer_roots(storage: StorageManager, preview_algorithm: str | None = None) -> list[Path]:
    safe_root = _cache_root(storage)
    hybrid_root = _hybrid_cache_root(storage)
    explicit = _preview_algorithm(None, preview_algorithm) if preview_algorithm else None
    if explicit == "hybrid":
        return [hybrid_root, safe_root]
    return [safe_root, hybrid_root]


def _serve_safe_layer(
    storage: StorageManager, pid: str, fid: str, page: dict[str, Any], *,
    key: str | None, path: str | None, preview_algorithm: str | None,
):
    roots = _safe_layer_roots(storage, preview_algorithm)
    manifest = None
    cache_root = None
    raw_key = str(key or "").strip()
    if raw_key:
        if not _KEY_RE.match(raw_key):
            raise ApiError(422, "WHITEN_KEY_INVALID", "key 必须是 64 位十六进制 sha256")
        for root in roots:
            m = _entry_manifest(root, raw_key)
            if m is not None:
                manifest = m
                cache_root = root
                break
        if manifest is None:
            raise ApiError(404, "WHITEN_CACHE_NOT_FOUND", "该页还没有对应的涂白缓存（请先预计算）", file_id=fid)
    else:
        for root in roots:
            m = _latest_entry(root, pid, fid, page["imageSha256"])
            if m is not None:
                manifest = m
                cache_root = root
                break
        if manifest is None:
            raise ApiError(404, "WHITEN_CACHE_NOT_FOUND", "该页还没有涂白缓存（请先预计算）", file_id=fid)
    if (manifest.get("image") or {}).get("sha256") != page["imageSha256"]:
        raise ApiError(409, "WHITEN_CACHE_STALE", "缓存对应的原图与当前页不一致，请重新预计算", file_id=fid)

    rel = str(path or "").strip()
    if not rel:
        raise ApiError(422, "WHITEN_LAYER_PATH_REQUIRED", "需要 path=layers/NN.png")
    if not whiten_layers.safe_layer_rel_path(rel):
        raise ApiError(422, "WHITEN_LAYER_PATH_INVALID", f"非法图层路径（仅允许 layers/*.png）：{rel!r}")
    allowed = {
        str(layer.get("path"))
        for layer in (manifest.get("layers") or [])
        if isinstance(layer, dict) and layer.get("path")
    }
    if rel not in allowed:
        raise ApiError(404, "WHITEN_LAYER_NOT_FOUND", f"图层不在该缓存 manifest 中：{rel}", file_id=fid)
    assert cache_root is not None
    layer_file = whiten_layers.resolve_layer_file(cache_root / str(manifest["key"]), rel)
    if layer_file is None:
        raise ApiError(404, "WHITEN_LAYER_FILE_MISSING", "图层文件不存在（缓存损坏，请重新预计算）", file_id=fid)
    try:
        body = layer_file.read_bytes()
    except OSError as exc:
        raise ApiError(404, "WHITEN_LAYER_FILE_MISSING", f"读取图层失败：{exc}", file_id=fid) from exc
    # R27：hybrid key 自动落到 hybrid 缓存根时，明确标注层来源（前端/诊断可区分）。
    layer_source = "hybrid" if cache_root == _hybrid_cache_root(storage) else "safe"
    return Response(
        content=body,
        media_type="image/png",
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Whiten-Layer-Path": rel,
            "X-Whiten-Cache-Key": str(manifest["key"]),
            "X-Whiten-Layer-Source": layer_source,
        },
    )


def _serve_generative_layer(
    storage: StorageManager, pid: str, fid: str, page: dict[str, Any], *,
    gen_id: str | None, path: str | None,
):
    manifest = whiten_layers.read_generative_manifest(storage.root, pid, fid)
    if manifest is None:
        raise ApiError(404, "WHITEN_GENERATIVE_NOT_FOUND", "该页还没有生成式层，请先生成", file_id=fid)
    if (manifest.get("image") or {}).get("sha256") != page["imageSha256"]:
        raise ApiError(409, "WHITEN_GENERATIVE_STALE", "生成式层对应的原图已变化，请重新生成", file_id=fid)
    layers = [layer for layer in (manifest.get("layers") or []) if isinstance(layer, dict)]
    rel = str(path or "").strip()
    gid = str(gen_id or "").strip()
    target: dict[str, Any] | None = None
    if gid:
        target = next((layer for layer in layers if str(layer.get("id") or "") == gid), None)
        if target is None:
            raise ApiError(404, "WHITEN_LAYER_NOT_FOUND", f"生成式层不存在：{gid}", file_id=fid)
        if rel and rel != str(target.get("path") or ""):
            raise ApiError(422, "WHITEN_LAYER_PATH_MISMATCH", "gen_id 与 path 不指向同一图层")
    elif rel:
        if not whiten_layers.generative_layer_rel_path(rel):
            raise ApiError(422, "WHITEN_LAYER_PATH_INVALID", f"非法图层路径（仅允许 layers/*.png）：{rel!r}")
        target = next((layer for layer in layers if str(layer.get("path") or "") == rel), None)
        if target is None:
            raise ApiError(404, "WHITEN_LAYER_NOT_FOUND", f"生成式层不存在：{rel}", file_id=fid)
    else:
        raise ApiError(422, "WHITEN_LAYER_TARGET_REQUIRED", "需要 gen_id 或 path=layers/gen_*.png")
    rel = str(target.get("path") or "")
    if not whiten_layers.generative_layer_rel_path(rel):
        raise ApiError(404, "WHITEN_LAYER_NOT_FOUND", "生成式层路径非法（清单损坏）", file_id=fid)
    page_dir = whiten_layers.generative_page_dir(storage.root, pid, fid)
    layer_file = whiten_layers.resolve_layer_file(page_dir, rel)
    if layer_file is None:
        raise ApiError(404, "WHITEN_LAYER_FILE_MISSING", "生成式层文件不存在（可重新生成）", file_id=fid)
    try:
        body = layer_file.read_bytes()
    except OSError as exc:
        raise ApiError(404, "WHITEN_LAYER_FILE_MISSING", f"读取生成式层失败：{exc}", file_id=fid) from exc
    return Response(
        content=body,
        media_type="image/png",
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Whiten-Layer-Path": rel,
            "X-Whiten-Layer-Source": "generative",
            # id 含中文/`|`：HTTP header 需 ASCII，按 URL 编码后返回（响应体里是原 id）
            "X-Whiten-Generative-Id": _url_quote(str(target.get("id") or "")),
        },
    )


@router.get("/export-browser/whiten/layer")
def whiten_layer_get(
    project_id: str | None = Query(None), file_id: str | None = Query(None),
    pid: str | None = Query(None), fid: str | None = Query(None),
    key: str | None = Query(None), path: str | None = Query(None),
    source: str | None = Query(None), gen_id: str | None = Query(None),
    preview_algorithm: str | None = Query(None),
    db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage),
):
    """图层文件服务：仅允许当前页缓存 key 下 manifest 中的 `layers/*.png` 与生成式清单中的层。"""
    pid_v, fid_v = _ids(None, project_id, file_id, pid, fid)
    page = _page(db, storage, pid_v, fid_v)
    src = str(source or "").strip().lower()
    rel = str(path or "").strip()
    looks_generative = src in ("generative", "gen", "generative-layer") or (
        src == "" and not key and (bool(gen_id) or rel.startswith("layers/gen_"))
    )
    if looks_generative:
        return _serve_generative_layer(storage, pid_v, fid_v, page, gen_id=gen_id, path=path)
    return _serve_safe_layer(
        storage, pid_v, fid_v, page, key=key, path=path, preview_algorithm=preview_algorithm
    )


def _alpha_paste(canvas, image, left: int, top: int) -> None:
    """把 RGBA 图层 alpha 合成到 canvas（自动裁剪越界部分）。"""
    x0 = max(0, int(left))
    y0 = max(0, int(top))
    x1 = min(canvas.width, int(left) + image.width)
    y1 = min(canvas.height, int(top) + image.height)
    if x1 <= x0 or y1 <= y0:
        return
    crop = image.crop((x0 - int(left), y0 - int(top), x1 - int(left), y1 - int(top)))
    canvas.alpha_composite(crop, (x0, y0))


def _compose_layer_key(item: ComposeLayerIn) -> str:
    """逐层 cache key（兼容 key / cache_key / cacheKey 别名）。"""
    for value in (item.key, item.cache_key, item.cacheKey):
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _compose_validate_key(key: str, idx: int | None = None) -> None:
    if not _KEY_RE.match(key):
        where = f"layers[{idx}] " if idx is not None else ""
        raise ApiError(422, "WHITEN_KEY_INVALID", f"{where}key 必须是 64 位十六进制 sha256")


def _compose_manifest_index(
    manifest: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """manifest.layers → (by_path, by_label, by_id)；只接受 dict 层。"""
    by_path: dict[str, dict[str, Any]] = {}
    by_label: dict[str, dict[str, Any]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for layer in manifest.get("layers") or []:
        if not isinstance(layer, dict):
            continue
        if layer.get("path"):
            by_path[str(layer["path"])] = layer
        label = layer.get("label_key") or layer.get("target_label_key")
        if label:
            by_label[str(label)] = layer
        if layer.get("id"):
            by_id[str(layer["id"])] = layer
    return by_path, by_label, by_id


def _compose_pick_layer(
    index: tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]],
    *,
    rel: str,
    ident: str,
    label: str,
    prefixes: tuple[str, ...],
) -> dict[str, Any] | None:
    """按 path → id/label（去 safe:/hybrid: 前缀）→ 显式 label_key 解析层。"""
    by_path, by_label, by_id = index
    layer = by_path.get(rel) if rel else None
    if layer is None and ident:
        layer = by_id.get(ident)
        if layer is None:
            for prefix in prefixes:
                if ident.startswith(prefix):
                    layer = by_label.get(ident[len(prefix):])
                    break
        if layer is None:
            layer = by_label.get(ident)
    if layer is None and label:
        layer = by_label.get(label)
    return layer


@router.post("/export-browser/whiten/compose")
def whiten_compose_post(
    payload: WhitenComposeRequest,
    db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage),
):
    """按传入顺序（bottom→top）合成透明底 PNG；只接受 manifest 白名单内的层。

    R27：同一请求可混用 Safe + 旧 hybrid + 生成式层。
    - `layers[].source='safe'`：优先用逐层 `key`（Safe→Hybrid 缓存根按 key 定位）；省略时保持
      R26 顶层 `key` / 本页最新缓存逻辑。
    - `layers[].source='hybrid'`：用逐层 `key` 从 `whiten-hybrid` 缓存根解析；省略时回退顶层
      hybrid key / 本页最新 hybrid 缓存。
    - `layers[].source='generative'`：R26 行为不变。
    所有命中的 manifest 都校验 image sha256；层路径必须在对应 manifest 的 layers 白名单内且为
    `layers/*.png`（解析前校验格式、解析后再由 resolve_layer_file 防越界）。
    """
    from PIL import Image

    pid, fid = _ids(payload)
    page = _page(db, storage, pid, fid)
    image_sha = page["imageSha256"]

    safe_root = _cache_root(storage)
    hybrid_root = _hybrid_cache_root(storage)

    layers_in = list(payload.layers or [])
    if len(layers_in) > 256:
        raise ApiError(422, "WHITEN_COMPOSE_TOO_MANY_LAYERS", "compose 单次最多 256 层")

    # R26 兼容：顶层 key 按 Safe→Hybrid 顺序解析；省略时取本页最新缓存（Safe 优先）。
    top_manifest: dict[str, Any] | None = None
    top_root: Path | None = None
    top_key = str(payload.key or "").strip()
    if top_key:
        _compose_validate_key(top_key)
        for root in (safe_root, hybrid_root):
            m = _entry_manifest(root, top_key)
            if m is not None:
                top_manifest, top_root = m, root
                break
        if top_manifest is None:
            raise ApiError(404, "WHITEN_CACHE_NOT_FOUND", "该页还没有对应的涂白缓存（请先预计算）", file_id=fid)
        if (top_manifest.get("image") or {}).get("sha256") != image_sha:
            raise ApiError(409, "WHITEN_CACHE_STALE", "缓存对应的原图与当前页不一致，请重新预计算", file_id=fid)
    else:
        for root in (safe_root, hybrid_root):
            m = _latest_entry(root, pid, fid, image_sha)
            if m is not None and (m.get("image") or {}).get("sha256") == image_sha:
                top_manifest, top_root = m, root
                break

    manifest_cache: dict[tuple[str, str], dict[str, Any]] = {}
    index_cache: dict[
        tuple[str, str], tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]
    ] = {}

    def _load_manifest(root: Path, key: str, idx: int, label: str) -> dict[str, Any]:
        cid = (str(root), key)
        cached = manifest_cache.get(cid)
        if cached is not None:
            return cached
        m = _entry_manifest(root, key)
        if m is None:
            raise ApiError(
                404, "WHITEN_CACHE_NOT_FOUND",
                f"layers[{idx}] 需要 {label} 缓存（key={key}；请先预计算）", file_id=fid,
            )
        if (m.get("image") or {}).get("sha256") != image_sha:
            raise ApiError(
                409, "WHITEN_CACHE_STALE",
                f"layers[{idx}] {label} 缓存对应的原图与当前页不一致，请重新预计算", file_id=fid,
            )
        manifest_cache[cid] = m
        return m

    def _layer_index(root: Path, manifest: dict[str, Any]):
        cid = (str(root), str(manifest.get("key") or ""))
        if cid not in index_cache:
            index_cache[cid] = _compose_manifest_index(manifest)
        return index_cache[cid]

    gen_manifest_any = whiten_layers.read_generative_manifest(storage.root, pid, fid)
    gen_stale = bool(
        gen_manifest_any is not None
        and (gen_manifest_any.get("image") or {}).get("sha256") != image_sha
    )
    gen_manifest = None if gen_stale else gen_manifest_any
    gen_by_id: dict[str, dict[str, Any]] = {}
    gen_by_path: dict[str, dict[str, Any]] = {}
    for layer in (gen_manifest or {}).get("layers") or []:
        if not isinstance(layer, dict):
            continue
        if layer.get("id"):
            gen_by_id[str(layer["id"])] = layer
        if layer.get("path"):
            gen_by_path[str(layer["path"])] = layer

    plan: list[tuple[int, Path, int, int]] = []
    size_manifest: dict[str, Any] | None = top_manifest
    for idx, item in enumerate(layers_in):
        src = str(item.source or "").strip().lower()
        ident = str(item.id or "").strip()
        rel = str(item.path or "").strip()
        gid = str(item.gen_id or "").strip()
        item_key = _compose_layer_key(item)
        item_label = str(item.label_key or item.labelKey or "").strip()
        if not src:
            if gid or ident.startswith("gen:") or (rel and rel.startswith("layers/gen_")):
                src = "generative"
            elif ident.startswith("hybrid:") or (
                item_key
                and _entry_manifest(safe_root, item_key) is None
                and _entry_manifest(hybrid_root, item_key) is not None
            ):
                src = "hybrid"
            else:
                src = "safe"

        layer_file: Path | None = None
        if src in ("generative", "gen", "generative-layer"):
            layer = None
            if gid:
                layer = gen_by_id.get(gid)
            if layer is None and ident:
                layer = gen_by_id.get(ident)
            if layer is None and rel:
                layer = gen_by_path.get(rel)
            if layer is None:
                if gen_stale:
                    raise ApiError(409, "WHITEN_GENERATIVE_STALE", "生成式层对应的原图已变化，请重新生成", file_id=fid)
                raise ApiError(
                    404, "WHITEN_LAYER_NOT_FOUND",
                    f"layers[{idx}] 生成式层不存在：{gid or ident or rel}", file_id=fid,
                )
            rel = str(layer.get("path") or "")
            if not whiten_layers.generative_layer_rel_path(rel):
                raise ApiError(422, "WHITEN_LAYER_PATH_INVALID", f"layers[{idx}] 生成式层路径非法", file_id=fid)
            page_dir = whiten_layers.generative_page_dir(storage.root, pid, fid)
            layer_file = whiten_layers.resolve_layer_file(page_dir, rel)
            left = int(layer.get("left") or 0)
            top = int(layer.get("top") or 0)
        elif src == "hybrid":
            if item_key:
                _compose_validate_key(item_key, idx)
            if rel and not whiten_layers.safe_layer_rel_path(rel):
                raise ApiError(
                    422, "WHITEN_LAYER_PATH_INVALID",
                    f"layers[{idx}] Hybrid 层路径非法（仅允许 layers/*.png）：{rel!r}", file_id=fid,
                )
            layer_manifest: dict[str, Any] | None = None
            if item_key:
                layer_manifest = _load_manifest(hybrid_root, item_key, idx, "Hybrid")
            elif top_manifest is not None and top_root == hybrid_root:
                layer_manifest = top_manifest
            elif top_key and _entry_manifest(hybrid_root, top_key) is not None:
                # 顶层 key 可能是 Safe key：同 key 的 hybrid 缓存存在则用（如一致），否则回退最新 hybrid。
                layer_manifest = _load_manifest(hybrid_root, top_key, idx, "Hybrid")
            if layer_manifest is None and not item_key:
                latest = _latest_entry(hybrid_root, pid, fid, image_sha)
                if latest is not None and (latest.get("image") or {}).get("sha256") == image_sha:
                    layer_manifest = latest
            if layer_manifest is None:
                raise ApiError(404, "WHITEN_CACHE_NOT_FOUND", f"layers[{idx}] 需要 Hybrid 缓存（请先预计算）", file_id=fid)
            layer = _compose_pick_layer(
                _layer_index(hybrid_root, layer_manifest), rel=rel, ident=ident, label=item_label, prefixes=("hybrid:",)
            )
            if layer is None:
                raise ApiError(
                    404, "WHITEN_LAYER_NOT_FOUND",
                    f"layers[{idx}] Hybrid 层不存在：{ident or rel}", file_id=fid,
                )
            rel = str(layer.get("path") or "")
            if not whiten_layers.safe_layer_rel_path(rel):
                raise ApiError(422, "WHITEN_LAYER_PATH_INVALID", f"layers[{idx}] Hybrid 层路径非法", file_id=fid)
            layer_file = whiten_layers.resolve_layer_file(hybrid_root / str(layer_manifest["key"]), rel)
            left = int(layer.get("left") or 0)
            top = int(layer.get("top") or 0)
            if size_manifest is None:
                size_manifest = layer_manifest
        elif src == "safe":
            if item_key:
                _compose_validate_key(item_key, idx)
            if rel and not whiten_layers.safe_layer_rel_path(rel):
                raise ApiError(
                    422, "WHITEN_LAYER_PATH_INVALID",
                    f"layers[{idx}] Safe 层路径非法（仅允许 layers/*.png）：{rel!r}", file_id=fid,
                )
            layer_manifest = None
            layer_root: Path | None = None
            if item_key:
                if _entry_manifest(safe_root, item_key) is not None:
                    layer_root = safe_root
                elif _entry_manifest(hybrid_root, item_key) is not None:
                    layer_root = hybrid_root
                if layer_root is None:
                    raise ApiError(
                        404, "WHITEN_CACHE_NOT_FOUND",
                        f"layers[{idx}] 需要 Safe 缓存（key={item_key}；请先预计算）", file_id=fid,
                    )
                layer_manifest = _load_manifest(layer_root, item_key, idx, "Safe")
            elif top_manifest is not None and top_root is not None:
                layer_manifest, layer_root = top_manifest, top_root
            if layer_manifest is None or layer_root is None:
                raise ApiError(404, "WHITEN_CACHE_NOT_FOUND", f"layers[{idx}] 需要 Safe 缓存（请先预计算）", file_id=fid)
            layer = _compose_pick_layer(
                _layer_index(layer_root, layer_manifest), rel=rel, ident=ident, label=item_label, prefixes=("safe:",)
            )
            if layer is None:
                raise ApiError(
                    404, "WHITEN_LAYER_NOT_FOUND",
                    f"layers[{idx}] Safe 层不存在：{ident or rel}", file_id=fid,
                )
            rel = str(layer.get("path") or "")
            if not whiten_layers.safe_layer_rel_path(rel):
                raise ApiError(422, "WHITEN_LAYER_PATH_INVALID", f"layers[{idx}] Safe 层路径非法", file_id=fid)
            layer_file = whiten_layers.resolve_layer_file(layer_root / str(layer_manifest["key"]), rel)
            left = int(layer.get("left") or 0)
            top = int(layer.get("top") or 0)
            if size_manifest is None:
                size_manifest = layer_manifest
        else:
            raise ApiError(422, "WHITEN_LAYER_SOURCE_INVALID", f"layers[{idx}] source 仅支持 safe|hybrid|generative：{item.source!r}")
        if layer_file is None:
            raise ApiError(404, "WHITEN_LAYER_FILE_MISSING", f"layers[{idx}] 图层文件不存在（缓存损坏）", file_id=fid)
        plan.append((idx, layer_file, left, top))

    width = int(page.get("width") or 0)
    height = int(page.get("height") or 0)
    if (not width or not height) and size_manifest is not None:
        image_meta = size_manifest.get("image") or {}
        width = int(image_meta.get("width") or 0)
        height = int(image_meta.get("height") or 0)
    if not width or not height:
        try:
            width, height = whiten_generative.image_size(page["imagePath"])
        except Exception as exc:  # noqa: BLE001
            raise ApiError(422, "WHITEN_PAGE_SIZE_INVALID", f"无法确定页面尺寸：{exc}", file_id=fid) from exc
    if width <= 0 or height <= 0 or width > 60000 or height > 60000:
        raise ApiError(422, "WHITEN_PAGE_SIZE_INVALID", f"页面尺寸非法：{width}x{height}", file_id=fid)

    canvas = Image.new("RGBA", (int(width), int(height)), (0, 0, 0, 0))
    for idx, layer_file, left, top in plan:
        try:
            with Image.open(layer_file) as im:
                image = im.convert("RGBA")
        except Exception as exc:  # noqa: BLE001
            raise ApiError(422, "WHITEN_LAYER_INVALID", f"layers[{idx}] 图层不是合法 PNG：{exc}", file_id=fid) from exc
        _alpha_paste(canvas, image, left, top)

    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=False)
    return Response(
        content=buf.getvalue(),
        media_type="image/png",
        headers={
            "Cache-Control": "no-store",
            "X-Whiten-Compose-Layers": str(len(layers_in)),
        },
    )


def _state_payload(
    storage: StorageManager, pid: str, fid: str, page: dict[str, Any], envelope: dict[str, Any] | None
) -> dict[str, Any]:
    current_sha = str(page.get("imageSha256") or "")
    base: dict[str, Any] = {
        "ok": True,
        "project_id": pid,
        "file_id": fid,
        "path": str(whiten_layers.state_file(storage.root, pid, fid)),
    }
    if envelope is None:
        base.update(
            {
                "exists": False,
                "state": None,
                "updated_at": None,
                "file_name": str(page.get("name") or ""),
                "image_sha256": current_sha,
                "page_image_sha256": current_sha,
                "state_stale": False,
            }
        )
        return base
    state = envelope.get("state") if isinstance(envelope.get("state"), dict) else {}
    envelope_sha = str(envelope.get("image_sha256") or "")
    base.update(
        {
            "exists": True,
            "state": state,
            "updated_at": envelope.get("updated_at"),
            "file_name": envelope.get("file_name") or str(page.get("name") or ""),
            "image_sha256": envelope_sha or current_sha,
            "page_image_sha256": current_sha,
            "state_stale": bool(envelope_sha and envelope_sha != current_sha),
        }
    )
    return base


@router.get("/export-browser/whiten/state")
def whiten_state_get(
    project_id: str | None = Query(None), file_id: str | None = Query(None),
    pid: str | None = Query(None), fid: str | None = Query(None),
    db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage),
):
    """读取项目+页级图层状态；无状态 → 200 `{exists:false,state:null}`。"""
    pid_v, fid_v = _ids(None, project_id, file_id, pid, fid)
    page = _page(db, storage, pid_v, fid_v)
    envelope = whiten_layers.read_whiten_state(storage.root, pid_v, fid_v)
    return _state_payload(storage, pid_v, fid_v, page, envelope)


@router.put("/export-browser/whiten/state")
def whiten_state_put(
    payload: WhitenStatePutRequest,
    db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage),
):
    """整体替换 state（原样保存/读回；幂等）。"""
    pid, fid = _ids(payload)
    page = _page(db, storage, pid, fid)
    state = payload.state
    if not isinstance(state, dict):
        raise ApiError(422, "WHITEN_STATE_INVALID", "state 必须是 JSON object")
    try:
        encoded = json.dumps(state, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ApiError(422, "WHITEN_STATE_INVALID", f"state 不能序列化为 JSON：{exc}") from exc
    if len(encoded) > _MAX_STATE_BYTES:
        raise ApiError(413, "WHITEN_STATE_TOO_LARGE", f"state 过大（上限 {_MAX_STATE_BYTES} 字节）")
    try:
        envelope = whiten_layers.write_whiten_state(
            storage.root, pid, fid, state,
            file_name=str(page.get("name") or ""), image_sha256=str(page.get("imageSha256") or ""),
        )
    except (OSError, ValueError) as exc:
        raise ApiError(500, "WHITEN_STATE_WRITE_FAILED", f"写入 whiten state 失败：{exc}") from exc
    return _state_payload(storage, pid, fid, page, envelope)


@router.delete("/export-browser/whiten/state")
def whiten_state_delete(
    project_id: str | None = Query(None), file_id: str | None = Query(None),
    pid: str | None = Query(None), fid: str | None = Query(None),
    db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage),
):
    pid_v, fid_v = _ids(None, project_id, file_id, pid, fid)
    _page(db, storage, pid_v, fid_v)
    deleted = whiten_layers.delete_whiten_state(storage.root, pid_v, fid_v)
    return {"ok": True, "project_id": pid_v, "file_id": fid_v, "deleted": deleted}


# ---------------------------------------------------------------------------
# R31：生成式修图模型算力设置（设置 → 生成式修图；OCR 下方 / 本地限制上方）
#
# GET  /local/v1/export-browser/whiten/generative/settings
# PUT  /local/v1/export-browser/whiten/generative/settings  body {device?, cpu_threads?}
#
# 持久化：`<data_dir>/generative_settings.json`；设置在下一次生成时生效（保存后清空 ONNX
# 会话缓存，新会话按新设备/线程创建）。不改已生成的图层缓存 / 旧接口字段。
# R32：DirectML + 兼容模型（lama-manga_fp16_dml.onnx）可运行 LaMa-Manga；auto 优先 DML，
# 兼容模型/provider 缺失时用 CPU；旧设置/环境变量允许 DML 时会话初始化或推理失败自动回退 CPU。
# ---------------------------------------------------------------------------
def _generative_settings_store(request: Request) -> gs.GenerativeSettingsStore:
    store = getattr(request.app.state, "generative_settings", None)
    if store is None:  # pragma: no cover - 正常由 app.py 初始化
        raise ApiError(500, "GENERATIVE_SETTINGS_UNAVAILABLE", "生成式修图设置存储未初始化")
    return store


def _generative_settings_bundle(
    storage: StorageManager,
    store: gs.GenerativeSettingsStore,
) -> dict[str, Any]:
    store.ensure_loaded()
    current = store.get()
    plan = whiten_generative.runtime_plan(storage.root, settings=current)
    compute = whiten_generative.compute_summary(storage.root, settings=current)
    providers = list(plan.get("providers_available") or [])
    dml = plan.get("dml") if isinstance(plan.get("dml"), dict) else gs.dml_status(providers)
    applied = None
    if compute.get("loaded"):
        applied = {
            "loaded": True,
            "requested_device": compute.get("requested_device"),
            "device": compute.get("effective_device"),
            "threads": compute.get("threads"),
            "providers": list(compute.get("providers") or []),
            "fallback_reason": compute.get("fallback_reason"),
            "loaded_at": compute.get("loaded_at"),
            "model_path": compute.get("model_path"),
        }
    return {
        "ok": True,
        "settings": plan["settings"],
        "defaults": plan["defaults"],
        "cpu_count": plan["cpu_count"],
        "providers": providers,
        "provider_chain": list(plan.get("providers") or []),
        "device_options": gs.device_options(providers, dml=dml),
        "effective_device": compute["effective_device"],
        "planned_device": plan["effective_device"],
        "effective_reason": compute["effective_reason"],
        "fallback_reason": compute["fallback_reason"],
        "dml": dml,
        "threads": compute["threads"],
        "model": whiten_generative.model_info(storage.root),
        "applied": applied,
        "concurrency": 1,
        "concurrency_note": "生成任务当前全局串行（1 路）；保存后在下次生成时生效，不改变已生成的图层缓存。",
    }


@router.get(
    "/export-browser/whiten/generative/settings",
    summary="生成式修图模型算力设置（设备 / CPU 线程 / 模型与生效状态）",
)
def generative_settings_get(
    request: Request,
    storage: StorageManager = Depends(get_storage),
):
    return _generative_settings_bundle(storage, _generative_settings_store(request))


@router.put(
    "/export-browser/whiten/generative/settings",
    summary="修改生成式修图算力设置（部分字段）→ 校验/持久化，下一次生成生效",
)
def generative_settings_put(
    payload: dict[str, Any],
    request: Request,
    storage: StorageManager = Depends(get_storage),
):
    store = _generative_settings_store(request)
    store.ensure_loaded()
    try:
        merged = gs.validate_update(
            payload,
            store.get(),
            providers=gs.available_providers(),
            cpu_count_value=int(os.cpu_count() or 1),
            dml_model_available=whiten_generative.dml_model_available(storage.root),
        )
    except gs.GenerativeSettingsError as exc:
        raise ApiError(422, exc.code, exc.message) from exc
    store.set(merged)
    # 保存后丢弃旧 ONNX 会话；下一次生成按新设备/线程重建（已生成的图层缓存不受影响）。
    whiten_generative.clear_session_cache()
    return _generative_settings_bundle(storage, store)


@router.post("/export-browser/whiten/generative")
def whiten_generative_post(
    payload: WhitenGenerativeRequest,
    db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage),
):
    """当前页选中文本框 → LaMa-Manga 生成式层（低置信需 confirm；结果持久化）。"""
    pid, fid = _ids(payload)
    page = _page(db, storage, pid, fid)
    width = int(page.get("width") or 0)
    height = int(page.get("height") or 0)
    if not width or not height:
        try:
            width, height = whiten_generative.image_size(page["imagePath"])
        except Exception as exc:  # noqa: BLE001
            raise ApiError(422, "GENERATIVE_IMAGE_FAILED", f"读取页面原图尺寸失败：{exc}", file_id=fid) from exc
    all_targets = whiten_generative.page_targets(page["labels"], width, height)
    safe_manifest = _safe_manifest_for_page(storage, pid, fid, page["imageSha256"])
    candidates = whiten_generative.suggest_candidates(all_targets, safe_manifest)
    confirm = bool(payload.confirm or payload.confirmed)
    auto = bool(payload.auto)
    raw_targets = [t.model_dump() for t in (payload.targets or [])]
    if not raw_targets:
        if auto:
            raw_targets = [
                {"label_key": c["label_key"], "index": c["index"]} for c in candidates
            ]
        else:
            raise ApiError(
                422, "GENERATIVE_TARGETS_REQUIRED",
                "需要 targets（当前页选中的文本框），或传 auto=true 自动选择建议项",
            )
    resolved, invalid = whiten_generative.resolve_targets(
        all_targets, raw_targets, width=width, height=height
    )
    # R28：生成掩膜支撑域（同框 Safe/hybrid 缓存层）；无缓存时为空，行为与旧版一致。
    support_layers = _generative_support_layers(
        storage,
        pid,
        fid,
        str(page.get("imageSha256") or ""),
        {
            str(target.get("label_key") or "")
            for target in resolved
            if target.get("label_key")
        },
    )
    try:
        result = whiten_generative.generate_targets(
            storage_root=storage.root,
            project_id=pid,
            file_id=fid,
            file_name=str(page.get("name") or ""),
            image_path=page["imagePath"],
            image_sha256=page["imageSha256"],
            targets=resolved,
            confirm=confirm,
            auto=auto,
            force=bool(payload.force),
            dilate=payload.dilate,
            data_dir=storage.root,
            support_layers=support_layers,
        )
    except whiten_generative.GenerativeError as exc:
        raise ApiError(exc.status, exc.code, exc.message, **exc.extra) from exc
    needs_confirm = result.get("needs_confirm") or []
    skipped = list(invalid) + list(result.get("skipped") or [])
    return {
        "ok": True,
        "project_id": pid,
        "file_id": fid,
        "model": result.get("model"),
        "generative_model": whiten_generative.model_info(storage.root),
        "auto": auto,
        "confirm": confirm,
        "generated": result.get("generated") or [],
        "cached": result.get("cached") or [],
        "needs_confirm": needs_confirm,
        # 契约字段名（与 needs_confirm 同内容；前端读哪个都可）
        "needsMaskConfirm": needs_confirm,
        "confirm_required": bool(needs_confirm),
        "skipped": skipped,
        "generative_layers": _add_generative_urls(pid, fid, result.get("generative_layers") or []),
        "candidates": candidates,
        "windows": result.get("windows", 0),
        "inference_ms": result.get("inference_ms", 0),
        "elapsed_ms": result.get("elapsed_ms", 0),
        # R31：本次生成实际使用的算力（设备/线程/providers/回退原因）；旧字段全部保留。
        "compute": result.get("compute") or whiten_generative.compute_summary(storage.root),
    }


@router.delete("/export-browser/whiten/generative")
def whiten_generative_delete(
    project_id: str | None = Query(None), file_id: str | None = Query(None),
    pid: str | None = Query(None), fid: str | None = Query(None),
    all: bool = Query(False),
    db: Database = Depends(get_db), storage: StorageManager = Depends(get_storage),
):
    """清除生成式层缓存（页级）；`all=1` 清全部生成式缓存。不动 state / Safe 缓存。"""
    if all:
        root = whiten_layers.generative_root(storage.root)
        removed = 0
        if root.is_dir():
            for project_dir in list(root.iterdir()):
                if not project_dir.is_dir():
                    continue
                for page_dir in list(project_dir.iterdir()):
                    if page_dir.is_dir():
                        shutil.rmtree(page_dir, ignore_errors=True)
                        removed += 1
                try:
                    project_dir.rmdir()
                except OSError:
                    pass
        return {"ok": True, "cleared_pages": removed, "removed": removed}
    pid_v, fid_v = _ids(None, project_id, file_id, pid, fid)
    _page(db, storage, pid_v, fid_v)
    page_dir = whiten_layers.generative_page_dir(storage.root, pid_v, fid_v)
    removed_page = False
    if page_dir.is_dir():
        shutil.rmtree(page_dir, ignore_errors=True)
        removed_page = True
    return {"ok": True, "project_id": pid_v, "file_id": fid_v, "removed": removed_page}


__all__ = ["router"]
