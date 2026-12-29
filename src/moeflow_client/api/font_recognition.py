"""task-255：嵌字模式「根据原文 + 框选画面识别字体」本地端点。

    GET  /local/v1/fonts/recognize/health  字体目录 / 候选规模（不抛异常，`ok` 字段）
    POST /local/v1/fonts/recognize         body `{source_id, file_id?, text?, orientation?, top_k?}`

流程（只读，不改任何数据）：
1. `source_id` → `source` 行（原文 `content`、`vertices_json` 框）；
2. `file_id`（可选）→ 仅校验与 source 所属文件一致；
3. 取 `file.sha256` → `image_object.ext` → `storage` 页面图 → 按 vertices 归一化 bbox 裁剪；
4. `fonts.recognition.recognize_text(原文, 裁剪图)` → 按假名/汉字分流的候选 family+weight+score。

`text` 可选覆盖 `source.content`（例如前端刚改过原文但未保存时）；不传就用 source.content。
错误：`FONT_RECOGNITION_NO_TEXT` / `NO_BOX` / `IMAGE_MISSING` / `CROP_TOO_SMALL` /
`FONTS_MISSING` / `FILE_MISMATCH` 等（中文 message + 机器可读 code）。
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import threading
from typing import Any, Literal

from fastapi import APIRouter, Depends
from fontTools.ttLib import TTFont
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field

from ..db import Database
from ..errors import ApiError
from ..fonts import name as font_name
from ..fonts import recognition as font_recognition
from ..storage import StorageManager
from . import local_fonts as local_fonts_api
from .deps import get_db, get_storage, require_source

router = APIRouter(prefix="/fonts", tags=["font-recognition"])

MAX_TEXT_LENGTH = 20000
MAX_TOP_K = font_recognition.MAX_TOP_K


class FontRecognizeIn(BaseModel):
    """`POST /local/v1/fonts/recognize` 请求体。"""

    source_id: str = Field(min_length=1, max_length=64, description="原文（source）本地 id")
    file_id: str | None = Field(
        default=None, max_length=64, description="可选：所属文件 id（仅校验一致）"
    )
    text: str | None = Field(
        default=None, max_length=MAX_TEXT_LENGTH, description="可选：覆盖 source.content 的原文文本"
    )
    orientation: Literal["vertical", "horizontal"] | None = Field(
        default=None, description="可选：强制横/竖排（默认按框 bbox 高≥宽→竖排）"
    )
    top_k: int | None = Field(default=None, ge=1, le=MAX_TOP_K, description="每类候选数（默认 5）")
    # task-279：「前几个字」取样参数：原文前 N 个不同假名 + 前 M 个不同汉字（默认 4 / 4）
    n_kana: int | None = Field(default=None, ge=1, le=20, description="取原文前 N 个不同假名（默认 4）")
    n_kanji: int | None = Field(default=None, ge=1, le=20, description="取原文前 M 个不同汉字（默认 4）")


# ---------------------------------------------------------------------------
# 小工具：vertices / bbox
# ---------------------------------------------------------------------------
def parse_vertices(raw: Any) -> list[float] | None:
    """`source.vertices_json`（8 个归一化浮点：4 点 x,y）→ list[float]；非法 → None。

    兼容直接传 list/tuple；容忍 `[x0,y0,x1,y1]` 形式的 4 数 bbox（若出现）。
    """
    value: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            value = json.loads(text)
        except Exception:  # noqa: BLE001
            return None
    if not isinstance(value, (list, tuple)):
        return None
    if len(value) == 4:
        # 直接给 bbox 的旧数据（x0,y0,x1,y1）
        value = [value[0], value[1], value[2], value[1], value[2], value[3], value[0], value[3]]
    if len(value) != 8:
        return None
    try:
        out = [float(v) for v in value]
    except (TypeError, ValueError):
        return None
    if any(math.isnan(v) or math.isinf(v) for v in out):
        return None
    return out


def bbox_from_vertices(
    vertices: list[float], image_width: int, image_height: int
) -> tuple[list[float], list[int]]:
    """8 浮点顶点 → (归一化 bbox [x0,y0,x1,y1], 像素 bbox [x0,y0,x1,y1])。

    归一化值按 [0,1] 夹紧（允许少量越界）；像素 bbox 向外取整并夹到图内。
    """
    xs = [min(1.0, max(0.0, float(v))) for v in vertices[0::2]]
    ys = [min(1.0, max(0.0, float(v))) for v in vertices[1::2]]
    nx0, nx1 = min(xs), max(xs)
    ny0, ny1 = min(ys), max(ys)
    px0 = max(0, min(image_width, int(math.floor(nx0 * image_width))))
    py0 = max(0, min(image_height, int(math.floor(ny0 * image_height))))
    px1 = max(0, min(image_width, int(math.ceil(nx1 * image_width))))
    py1 = max(0, min(image_height, int(math.ceil(ny1 * image_height))))
    return [round(nx0, 6), round(ny0, 6), round(nx1, 6), round(ny1, 6)], [px0, py0, px1, py1]


def _load_page_image(storage: StorageManager, db: Database, fid: str) -> tuple[Image.Image, str, str]:
    """file → (页面 RGB 图, sha256, ext)。缺图 / 解码失败 → ApiError(422, IMAGE_MISSING)。"""
    file_row = db.query_one("SELECT * FROM file WHERE fid = ?", (fid,))
    if file_row is None:
        raise ApiError(404, "FILE_NOT_FOUND", f"本地文件不存在: {fid}", fid=fid)
    sha = str(file_row["sha256"] or "")
    img_obj = db.query_one("SELECT ext FROM image_object WHERE sha256 = ?", (sha,)) if sha else None
    if img_obj is None:
        raise ApiError(
            422,
            "FONT_RECOGNITION_IMAGE_MISSING",
            "该框所在页面的图片记录不存在（image_object 缺失）→ 无法裁剪识别。",
            file_id=fid,
        )
    ext = str(img_obj["ext"] or "")
    try:
        if not sha or not storage.has_image(sha, ext):
            raise FileNotFoundError(f"storage 里找不到 {sha[:12]}…{ext}")
        data = storage.read_image(sha, ext)
    except Exception as exc:  # noqa: BLE001 - 统一转成清晰错误
        raise ApiError(
            422,
            "FONT_RECOGNITION_IMAGE_MISSING",
            f"页面图片文件不可读（storage 缺图）：{type(exc).__name__}: {exc}",
            file_id=fid,
        ) from exc
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
        image = image.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ApiError(
            422,
            "FONT_RECOGNITION_IMAGE_MISSING",
            f"页面图片解码失败：{type(exc).__name__}: {exc}",
            file_id=fid,
        ) from exc
    return image, sha, ext


# ---------------------------------------------------------------------------
# task-258：候选 → 原文字体库（`font_identity.kind=1`）映射
# ---------------------------------------------------------------------------
def library_index(db: Database, *, kind: int = 1) -> dict[str, dict[str, Any]]:
    """kind=1 原文字体库 → `{family_key: {family, family_ja, font_ids:{weight: fiid}, weights}}`。

    识别候选的 `family_key`（`g-otfshingopro` / `g-otfantiquestd` …）与字体库 `family_key` 同口径
    （`norm_family(family_en)`）；把 Gakusan / Gakusan Kana 录入字体库后，
    候选就能按 key 命中字体库 family。

    task-265：`kind=2` → 备选替换字体库（同样结构；`_attach_library` 两种库都查）。
    """
    rows = db.query_all(
        "SELECT fiid, family, family_ja, family_key, weight_key FROM font_identity "
        "WHERE kind = ? AND status = 1 ORDER BY family_key, weight_key",
        (int(kind),),
    )
    index: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = str(row["family_key"] or "")
        if not key:
            continue
        entry = index.setdefault(
            key,
            {
                "family": str(row["family"] or ""),
                "family_ja": str(row["family_ja"] or ""),
                "font_ids": {},
                "weights": [],
            },
        )
        weight = str(row["weight_key"] or "")
        if not weight:
            continue
        entry["font_ids"][weight] = str(row["fiid"])
        if weight not in entry["weights"]:
            entry["weights"].append(weight)
    return index


# ---------------------------------------------------------------------------
# task-265：库驱动候选 —— 原文字体库(kind=1) + 备选替换字体库(kind=2) + 字体目录文件索引
# ---------------------------------------------------------------------------
#: cmap 位图缓存：key=(normcase(path), size, mtime) → 8192B 覆盖位图（None = 读取失败）
_LIBRARY_CMAP_CACHE: dict[tuple[str, int, int], bytes | None] = {}
_LIBRARY_CACHE_LOCK = threading.Lock()
_LIBRARY_CMAP_CACHE_MAX = 4096


def _norm_ps_key(value: Any) -> str:
    """PostScript 名归一：小写 + 只留字母数字（`MasiroFolk-B` / `MasiroFolk_B` 同键）。"""
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _library_cmap_bits(path: str, size: int, mtime: int) -> bytes | None:
    """字体文件 → cmap 覆盖位图（缓存；按 size+mtime 失效）。失败 → None（跳过该 face）。"""
    key = (os.path.normcase(os.path.abspath(path)), int(size or 0), int(mtime or 0))
    with _LIBRARY_CACHE_LOCK:
        if key in _LIBRARY_CMAP_CACHE:
            return _LIBRARY_CMAP_CACHE[key]
    bits: bytes | None
    try:
        font = TTFont(path, lazy=True, fontNumber=0)
        try:
            cmap = font.getBestCmap() or {}
            bits = font_recognition._encode_cmap(cmap)
        finally:
            font.close()
    except Exception:  # noqa: BLE001 - 坏字体跳过（不拖垮识别）
        bits = None
    with _LIBRARY_CACHE_LOCK:
        if len(_LIBRARY_CMAP_CACHE) >= _LIBRARY_CMAP_CACHE_MAX:
            _LIBRARY_CMAP_CACHE.clear()
        _LIBRARY_CMAP_CACHE[key] = bits
    return bits


def _weight_numeric(weight: str) -> int:
    return {"L": 300, "R": 400, "M": 500, "B": 700, "H": 900}.get(str(weight or "").upper(), 400)


def library_font_catalog(
    db: Database,
) -> tuple[list[font_recognition.CatalogFont], dict[str, Any]]:
    """task-265：从**本地字体库**（kind=1 原文 + kind=2 备选替换）建候选 face 索引。

    - 行：`font_identity` status=1 的 kind=1/2 family/字重（只读）；
    - 文件：按 `font_directory` 设置（原文 = original / 跟随 all；替换 = 各 replacement_paths / 旧单路径 /
      跟随 all；各自 include_subfolders 生效），复用 `api.local_fonts._scan_font_directories()`
      的扫描 / 元数据缓存（不新增第二套目录扫描）；
    - 行 ↔ 文件：优先 PostScript 名（DB `ps_names_json` ∩ 扫描 `ps_names`）；否则 family 名 + 最接近字重；
    - cmap 覆盖位图：仅对匹配到的文件读一次（进程内缓存）；
    - 假名专用（script_scope=1 或 taxonomy=5）→ group=`library_kana`（走假名组合逻辑）；
      其余 → group=`library`（整句 single 候选）。

    返回 `(faces, meta)`。库为空 → `([], meta)`，调用方回退旧 Gakusan 目录（无库字体时的兜底）。
    """
    rows = db.query_all(
        "SELECT fiid, kind, family, family_ja, family_key, weight_key, ps_names_json, "
        "script_scope, taxonomy FROM font_identity WHERE kind IN (1, 2) AND status = 1 "
        "ORDER BY kind, family_key, weight_key"
    )
    meta: dict[str, Any] = {
        "mode": "library",
        "rows": len(rows),
        "family_count": len({str(r["family_key"] or "") for r in rows}),
        "font_count": len(rows),
        "kind1_rows": sum(1 for r in rows if int(r["kind"] or 0) == 1),
        "kind2_rows": sum(1 for r in rows if int(r["kind"] or 0) == 2),
        "kind1_families": len({str(r["family_key"] or "") for r in rows if int(r["kind"] or 0) == 1}),
        "kind2_families": len({str(r["family_key"] or "") for r in rows if int(r["kind"] or 0) == 2}),
        "faces": 0,
        "kind1_faces": 0,
        "kind2_faces": 0,
        "body_faces": 0,
        "kana_faces": 0,
        "matched_rows": 0,
        "unmatched_rows": 0,
        "unmatched_kind2_families": [],
        "scanned_entries": {"1": 0, "2": 0},
        "skipped_cmap": 0,
    }
    if not rows:
        return [], meta

    by_ps: dict[str, list[Any]] = {}
    by_fk_kind: dict[tuple[int, str], list[Any]] = {}
    for row in rows:
        kind = int(row["kind"] or 0)
        fk = str(row["family_key"] or "")
        if not fk:
            continue
        by_fk_kind.setdefault((kind, fk), []).append(row)
        try:
            ps_names = json.loads(row["ps_names_json"] or "[]")
        except Exception:  # noqa: BLE001
            ps_names = []
        for ps in ps_names or []:
            key = _norm_ps_key(ps)
            if key:
                by_ps.setdefault(key, []).append(row)

    scanned_by_kind: dict[int, list[dict[str, Any]]] = {}
    root_fallbacks: dict[int, str] = {}
    for kind in (1, 2):
        try:
            scanned = local_fonts_api._scan_font_directories(db, None, kind=kind, refresh=False)
            entries = list(scanned.get("fonts") or [])
            for root_info in scanned.get("roots") or []:
                if int(root_info.get("kind") or 0) == kind and root_info.get("directory"):
                    root_fallbacks.setdefault(kind, str(root_info["directory"]))
        except Exception:  # noqa: BLE001 - 目录状态异常按空处理（还会回退 Gakusan）
            entries = []
        scanned_by_kind[kind] = entries
        meta["scanned_entries"][str(kind)] = len(entries)

    assigned: dict[str, tuple[int, dict[str, Any], Any]] = {}
    used_entries: set[int] = set()

    def assign(kind: int, entry: dict[str, Any], row: Any) -> None:
        fiid = str(row["fiid"])
        if fiid in assigned:
            return
        assigned[fiid] = (kind, entry, row)
        used_entries.add(id(entry))

    # 1) PostScript 名精确匹配（最可靠；能纠正字重档位差异，如 TakaHand DeBold→M / Ultra→H）
    for kind in (1, 2):
        for entry in scanned_by_kind[kind]:
            for ps in entry.get("ps_names") or []:
                candidates = by_ps.get(_norm_ps_key(ps))
                if not candidates:
                    continue
                same_kind = [r for r in candidates if int(r["kind"] or 0) == kind]
                for row in same_kind or candidates:
                    if str(row["fiid"]) not in assigned:
                        assign(kind, entry, row)
                        break
                if id(entry) in used_entries:
                    break

    # 2) family 名归一 + 最接近字重兜底（PS 名对不上时；只填空缺行，绝不重复占同一行）
    for kind in (1, 2):
        for entry in scanned_by_kind[kind]:
            if id(entry) in used_entries:
                continue
            keys: set[str] = set()
            for family_name_text in entry.get("family_names") or []:
                try:
                    normalized = font_name.norm_family(family_name_text)
                except Exception:  # noqa: BLE001
                    normalized = None
                if normalized:
                    keys.add(str(normalized))
            candidates = []
            for key in keys:
                candidates.extend(by_fk_kind.get((kind, key), []))
            candidates = [r for r in candidates if str(r["fiid"]) not in assigned]
            if not candidates:
                continue
            entry_weight = entry.get("weight")
            if entry_weight is None:
                row = candidates[0]
            else:
                try:
                    target = float(entry_weight)
                except (TypeError, ValueError):
                    target = 400.0
                row = min(
                    candidates,
                    key=lambda r: abs(_weight_numeric(str(r["weight_key"] or "")) - target),
                )
            assign(kind, entry, row)

    # 常改 ProN（G-OTF Jo …）与通常版合并为同一 canonical family（与旧 Gakusan 引擎一致）：
    # 否则库模式下 通常版/常改版 会各自成为独立 family，常改常常以极小分差抢走 top1（回归退化）。
    canonical_names: dict[str, tuple[str, str]] = {}
    for row in rows:
        en = str(row["family"] or "").strip()
        canon = font_recognition._canonical_en(en)
        if en and canon == en:
            canonical_names[font_recognition._family_key_from_en(canon)] = (
                str(row["family_ja"] or "").strip(),
                en,
            )

    faces: list[font_recognition.CatalogFont] = []
    for _fiid, (kind, entry, row) in sorted(
        assigned.items(), key=lambda item: (item[1][0], str(item[1][2]["family_key"] or ""), str(item[1][2]["weight_key"] or ""), item[0])
    ):
        # 单 root 时 local_fonts 的条目不带 root 字段（多 root 才带）；用本次扫描的 roots 兜底
        root = str(entry.get("root") or root_fallbacks.get(kind) or "")
        rel = str(entry.get("file") or "").replace("\\", "/")
        path = os.path.join(root, *rel.split("/")) if root else rel
        bits = _library_cmap_bits(path, int(entry.get("size") or 0), int(entry.get("mtime") or 0))
        if bits is None:
            meta["skipped_cmap"] += 1
            continue
        family_ja = str(row["family_ja"] or "").strip()
        family_en = str(row["family"] or "").strip()
        family_display = family_ja or family_en
        canon_en = font_recognition._canonical_en(family_en)
        is_jo = bool(family_en) and canon_en != family_en
        if is_jo:
            canon_key = font_recognition._family_key_from_en(canon_en)
            canon_ja, canon_display_en = canonical_names.get(
                canon_key, (family_ja.replace("常改", "").strip(), canon_en)
            )
            face_family_key = canon_key
            face_family = canon_ja or canon_display_en or family_display
            face_family_en = canon_display_en or canon_en
            variant_family = family_display
            variant_family_en = family_en
        else:
            face_family_key = str(row["family_key"] or "")
            face_family = family_display
            face_family_en = family_en or family_display
            variant_family = family_display
            variant_family_en = family_en or family_display
        kana_only = int(row["script_scope"] or 0) == 1 or int(row["taxonomy"] or 0) == 5
        ps_names = list(entry.get("ps_names") or [])
        faces.append(
            font_recognition.CatalogFont(
                path=path,
                file=rel,
                group="library_kana" if kana_only else "library",
                family=face_family,
                family_en=face_family_en,
                family_key=face_family_key,
                variant_family=variant_family,
                variant_family_en=variant_family_en,
                is_jo=is_jo,
                weight=str(row["weight_key"] or "R"),
                weight_raw=str(row["weight_key"] or "R"),
                ps_name=ps_names[0] if ps_names else "",
                cmap_bits=bits,
                library_kind=kind,
            )
        )

    meta["faces"] = len(faces)
    meta["kind1_faces"] = sum(1 for f in faces if f.library_kind == 1)
    meta["kind2_faces"] = sum(1 for f in faces if f.library_kind == 2)
    meta["body_faces"] = sum(1 for f in faces if f.group == "library")
    meta["kana_faces"] = sum(1 for f in faces if f.group == "library_kana")
    meta["matched_rows"] = len(assigned)
    meta["unmatched_rows"] = max(0, len(rows) - len(assigned))
    meta["unmatched_kind2_families"] = sorted(
        {str(r["family_key"] or "") for r in rows if int(r["kind"] or 0) == 2 and str(r["fiid"]) not in assigned}
    )
    return faces, meta


def kana_pair_map(db: Database) -> dict[str, str]:
    """task-259：假名 family_key → 配套汉字 family_key（只读 `font_kana_pair`；未配不在 map 里）。

    task-279：返回**原样 key**（DB 里记的可能包含常改 ProN 自己的 key）。真正拿去查候选之前，
    由 `recognize_text` 里的 `canonicalize_kana_pairs` / `kana_pairs_canonical` 归一成 canonical family_key
    （库驱动候选把常改并入通常版，例如 `g-otfjoshingopron` → `g-otfshingopro`）；这里保持原样以免
    影响「字体库编辑页」读取配对行本身。
    """
    rows = db.query_all("SELECT kana_family_key, kanji_family_key FROM font_kana_pair")
    out: dict[str, str] = {}
    for row in rows:
        kana_key = str(row["kana_family_key"] or "")
        kanji_key = str(row["kanji_family_key"] or "")
        if kana_key and kanji_key:
            out[kana_key] = kanji_key
    return out


def kana_pairs_canonical(
    db: Database,
    library_faces: list[font_recognition.CatalogFont] | tuple[font_recognition.CatalogFont, ...] | None = None,
) -> dict[str, str]:
    """task-279：`kana_pair_map(db)` 的 canonical 版（kana / kanji 两侧 key 都对齐到库驱动候选的 family_key）。

    `.demo` 现状：`g-otfantiquestd → g-otfjoshingopron`（常改新ゴ ProN）→ canonical `g-otfshingopro`
    （通常版新ゴ Pro）+ `is_jo` face（variant_family_en=`G-OTF Jo Shin Go ProN`）归并到该 canonical。
    `library_faces` 为空时按 DB 全量 kind=1/2 face 推断别名（不依赖文件定位是否成功）。
    """
    raw = kana_pair_map(db)
    kana_pool = [f for f in (library_faces or []) if f.group == "library_kana"]
    kanji_pool = [f for f in (library_faces or []) if f.group == "library"]
    if not kanji_pool:
        # 没传候选池：用字体库行本身构造别名表（family/family_key；含常改 → canonical）
        rows = db.query_all(
            "SELECT family, family_key FROM font_identity WHERE kind IN (1, 2) AND status = 1"
        )
        kana_like = db.query_all(
            "SELECT family_key FROM font_identity WHERE kind IN (1, 2) AND status = 1 "
            "AND (script_scope = 1 OR taxonomy = 5)"
        )
        kana_keys = {str(r["family_key"] or "") for r in kana_like}
        for row in rows:
            fk = str(row["family_key"] or "")
            fam = str(row["family"] or "")
            if not fk or not fam:
                continue
            font = font_recognition.CatalogFont(
                path="", file="", group="library_kana" if fk in kana_keys else "library",
                family=fam, family_en=fam, family_key=fk, variant_family=fam, variant_family_en=fam,
                is_jo=False, weight="R", weight_raw="R", ps_name="", cmap_bits=b"",
            )
            (kana_pool if fk in kana_keys else kanji_pool).append(font)
    return font_recognition.canonicalize_kana_pairs(raw, kana_pool, kanji_pool)


def _attach_library(db: Database, result: dict[str, Any]) -> dict[str, Any]:
    """给识别结果的每个候选补上「字体库映射」：`in_library` + `library{font_id, weight_ids, …}`。

    task-265：同时查 **原文字体库(kind=1)** 与 **备选替换字体库(kind=2)**；候选 `library_kind` 说明
    它来自哪种库（`library.library_kind`）；两库都有同 family 时优先 kind=1（原字体身份）。
    若候选 family 两库都没有 → `in_library=false`（照旧可用「未在字体库中」路径；warnings 说明）。
    """
    index1 = library_index(db, kind=1)
    index2 = library_index(db, kind=2)
    indexes = {1: index1, 2: index2}
    missing: list[str] = []
    missing_weight: list[str] = []

    def lookup(family_key: str, want_kind: int = 0) -> tuple[dict[str, Any] | None, int | None]:
        if want_kind in (1, 2):
            entry = indexes[want_kind].get(family_key)
            if entry is not None:
                return entry, want_kind
        for kind in (1, 2):
            entry = indexes[kind].get(family_key)
            if entry is not None:
                return entry, kind
        return None, None

    def enrich(cand: dict[str, Any]) -> None:
        family_key = str(cand.get("family_key") or "")
        want_kind = int(cand.get("library_kind") or 0)
        entry, kind = lookup(family_key, want_kind)
        in_library = entry is not None
        weight = str(cand.get("weight") or "")
        font_id = entry["font_ids"].get(weight) if entry else None
        cand["in_library"] = in_library
        cand["library_kind"] = kind if kind is not None else want_kind
        cand["library"] = {
            "in_library": in_library,
            "library_kind": kind,
            "font_id": font_id,
            "weight_ids": dict(entry["font_ids"]) if entry else {},
            "family": entry["family"] if entry else None,
            "family_ja": entry["family_ja"] if entry else None,
            "weights": list(entry["weights"]) if entry else [],
        }
        if in_library and font_id is None:
            missing_weight.append(f"{cand.get('family', family_key)}·{weight}")
        if not in_library and family_key and family_key not in missing:
            missing.append(family_key)

    for key in ("kana", "kanji", "kana_in_body", "candidates", "single_candidates"):
        for cand in result.get(key) or []:
            if isinstance(cand, dict):
                enrich(cand)

    kana_source = result.get("kana_source")
    if isinstance(kana_source, dict):
        for key in ("kana_pool_best", "body_pool_best"):
            short = kana_source.get(key)
            if isinstance(short, dict) and short.get("family_key"):
                fk = str(short["family_key"])
                short["in_library"] = fk in index1 or fk in index2

    # task-259/265：组合候选（combos）的半边 / single 也带上字体库映射（in_library / font_id）
    for combo in result.get("combos") or []:
        if not isinstance(combo, dict):
            continue
        parts = [
            combo.get(key)
            for key in ("kana", "kanji", "single")
            if isinstance(combo.get(key), dict)
        ]
        flags: list[bool] = []
        kinds: list[int] = []
        for part in parts:
            fk = str(part.get("family_key") or "")
            entry, kind = lookup(fk, int(part.get("library_kind") or 0))
            part["in_library"] = entry is not None
            part["library_kind"] = kind if kind is not None else int(part.get("library_kind") or 0)
            part["font_id"] = (
                entry["font_ids"].get(str(part.get("weight") or "")) if entry else None
            )
            flags.append(part["in_library"])
            if kind is not None:
                kinds.append(kind)
        combo["in_library"] = bool(flags) and all(flags)
        if kinds:
            combo["library_kind"] = kinds[0]

    candidate_families = sorted(
        {
            str(c["family_key"])
            for c in (
                (result.get("kana") or [])
                + (result.get("kanji") or [])
                + (result.get("single_candidates") or [])
            )
            if isinstance(c, dict) and c.get("family_key")
        }
    )
    in_library_families = [fk for fk in candidate_families if fk in index1 or fk in index2]
    missing_families = [fk for fk in candidate_families if fk not in index1 and fk not in index2]
    result["library"] = {
        "kind": 1,
        "family_count": len(index1),
        "font_count": sum(len(entry["font_ids"]) for entry in index1.values()),
        "replacement_family_count": len(index2),
        "replacement_font_count": sum(len(entry["font_ids"]) for entry in index2.values()),
        "candidate_families": candidate_families,
        "candidate_families_in_library": in_library_families,
        "candidate_families_missing": missing_families,
        "candidate_library_kinds": sorted(
            {int(c.get("library_kind") or 0) for c in (result.get("single_candidates") or []) if isinstance(c, dict)}
            | {int(c.get("library_kind") or 0) for c in (result.get("combos") or []) if isinstance(c, dict) and c.get("library_kind")}
        ),
        "all_candidates_in_library": bool(candidate_families) and not missing_families,
    }
    warnings = result.setdefault("warnings", [])
    if missing_families:
        warnings.append(
            "候选字体未录入原文字体库（kind=1）/ 备选替换字体库（kind=2）："
            + "、".join(missing_families)
            + " → 点选后只能填原字体名/字重，不会自动带出替换字体；"
            "可先将 Gakusan / Gakusan Kana 字库导入原文字体库后重试。"
        )
    if missing_weight:
        warnings.append(
            "候选字重未在字体库中找到对应条目：" + "、".join(missing_weight)
            + " → 应用时按该 family 默认字重处理。"
        )
    return result


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------
def recognition_health(db: Database) -> dict[str, Any]:
    """候选池状态（单框 health 与批量识别共用；不抛异常）。

    task-265：库驱动优先 —— `library` 字段报告原文字体库(kind=1)+备选替换字体库(kind=2) 可定位的
    faces/families；库里有字体文件时 `candidate_source="library"`、`ok=true`（**不需要** F: Gakusan
    硬编码目录）；库内无字体时才回退旧 Gakusan 目录（`candidate_source="gakusan"`）。
    """
    base = font_recognition.catalog_health()
    try:
        faces, meta = library_font_catalog(db)
    except Exception as exc:  # noqa: BLE001 - health 不抛异常
        faces, meta = [], {"mode": "library", "error": f"{type(exc).__name__}: {exc}", "faces": 0}
    body_faces = [f for f in faces if f.group == "library"]
    kana_faces = [f for f in faces if f.group == "library_kana"]
    meta["body_families"] = len({f.family_key for f in body_faces})
    meta["kana_families"] = len({f.family_key for f in kana_faces})
    # task-279：配对表（原样）与 canonical 版 + 抽样规则（health 可见；不抛异常）
    try:
        raw_pairs = kana_pair_map(db)
        canon_pairs = font_recognition.canonicalize_kana_pairs(raw_pairs, kana_faces, body_faces)
        meta["kana_pairs_raw"] = raw_pairs
        meta["kana_pairs_canonical"] = canon_pairs
        meta["kana_pairs_remapped"] = {k: v for k, v in canon_pairs.items() if raw_pairs.get(k) != v}
        meta["kana_pair_effective"] = {
            k: {"kanji_family_key": v, "kanji_in_candidates": any(f.family_key == v for f in body_faces)}
            for k, v in canon_pairs.items()
        }
    except Exception as exc:  # noqa: BLE001
        meta["kana_pairs_error"] = f"{type(exc).__name__}: {exc}"
    base["sampling"] = {
        "mode": "front",
        "n_kana": font_recognition.FRONT_KANA_CHARS,
        "n_kanji": font_recognition.FRONT_KANJI_CHARS,
        "combo_kinds": list(font_recognition.KIND_GROUP_ORDER),
    }
    base["library"] = meta
    base["candidate_source"] = "library" if faces else "gakusan"
    if faces:
        base["ok"] = True
        base["code"] = ""
        base["kanji_fonts"] = len(body_faces)
        base["kana_fonts"] = len(kana_faces)
        base["kanji_families"] = meta["body_families"]
        base["kana_families"] = meta["kana_families"]
        base["message"] = (
            f"可用（字体库驱动）：原文字体库 kind=1 {meta.get('kind1_faces', 0)} faces / "
            f"备选替换字体库 kind=2 {meta.get('kind2_faces', 0)} faces；"
            f"整句候选池 {meta['body_families']} families + 假名专用 {meta['kana_families']} families"
        )
    return base


@router.get("/recognize/health", summary="字体识别字体目录 / 候选规模（本地）")
def font_recognize_health(db: Database = Depends(get_db)) -> dict[str, Any]:
    """候选池 health（库驱动；库空时回退 Gakusan 目录）。"""
    return recognition_health(db)


@router.post("/recognize", summary="根据原文 + 框选画面识别字体（Gakusan / Gakusan Kana 候选）")
def recognize_font(
    payload: FontRecognizeIn,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """只读：source 原文 + vertices 裁剪 → 候选（假名 = Gakusan Kana；汉字 = Gakusan）。"""
    slid = payload.source_id.strip()
    source = require_source(db, slid)  # 非 s_<ULID> → 400；不存在 → 404 SOURCE_NOT_FOUND
    fid = str(source["fid"])

    if payload.file_id is not None and payload.file_id.strip() != fid:
        raise ApiError(
            422,
            "FONT_RECOGNITION_FILE_MISMATCH",
            f"file_id 与原文所属文件不一致：source {slid} 属于 {fid}，收到 {payload.file_id!r}",
            source_id=slid,
            file_id=fid,
        )

    from_request = payload.text is not None
    text = payload.text if from_request else str(source["content"] or "")
    if not text.strip():
        raise ApiError(
            422,
            "FONT_RECOGNITION_NO_TEXT",
            "原文文本为空：请先填写 / OCR 出原文，再识别字体。",
            source_id=slid,
        )

    vertices = parse_vertices(source["vertices_json"])
    if vertices is None:
        raise ApiError(
            422,
            "FONT_RECOGNITION_NO_BOX",
            "该框没有有效的框选范围（source.vertices_json 缺失或不是 8 个归一化坐标）→ 请先框选后再识别字体。",
            source_id=slid,
        )

    image, sha, ext = _load_page_image(storage, db, fid)
    page_width, page_height = image.size
    bbox_norm, bbox_px = bbox_from_vertices(vertices, page_width, page_height)
    crop_width = bbox_px[2] - bbox_px[0]
    crop_height = bbox_px[3] - bbox_px[1]
    if crop_width < 8 or crop_height < 8:
        raise ApiError(
            422,
            "FONT_RECOGNITION_CROP_TOO_SMALL",
            f"框选区域太小（{crop_width}×{crop_height}px，至少 8×8）→ 请放大框选范围。",
            source_id=slid,
            bbox=bbox_px,
        )
    crop = image.crop((bbox_px[0], bbox_px[1], bbox_px[2], bbox_px[3]))

    # task-265：候选池 = 字体库（kind=1 原文 + kind=2 备选替换）+ font_directory 设置的字体文件；
    # 库内没有可定位字体时才回退旧 Gakusan 目录（load_catalog）。
    try:
        library_faces, library_meta = library_font_catalog(db)
    except Exception:  # noqa: BLE001 - 索引失败按空处理，回退旧目录
        library_faces, library_meta = [], {"mode": "library", "faces": 0}
    if not library_faces:
        library_meta = {**library_meta, "mode": "gakusan_fallback"}

    try:
        pairs_raw = kana_pair_map(db)
        pairs_canonical = font_recognition.canonicalize_kana_pairs(
            pairs_raw,
            [f for f in library_faces if f.group == "library_kana"],
            [f for f in library_faces if f.group == "library"],
        )
        result = font_recognition.recognize_text(
            text,
            crop,
            orientation=payload.orientation,
            top_k=payload.top_k,
            kana_pairs=pairs_canonical,
            library_fonts=(library_faces or None),
            n_kana=payload.n_kana,
            n_kanji=payload.n_kanji,
        )
    except font_recognition.RecognitionError as exc:
        raise ApiError(exc.status, exc.code, exc.message, **exc.extra) from exc

    # task-279：配对原名（font_kana_pair 表里记的，可能含常改 key）与归一后的 canonical 一并回显
    result["kana_pairs"] = {str(k): str(v) for k, v in pairs_canonical.items()}
    result["kana_pairs_raw"] = {str(k): str(v) for k, v in pairs_raw.items()}

    result.update(
        {
            "source_id": slid,
            "file_id": fid,
            "image_sha256": sha,
            "image_ext": ext,
            "page": {"width": page_width, "height": page_height},
            "bbox": bbox_px,
            "bbox_normalized": bbox_norm,
            "text_source": "request" if from_request else "source",
            "library_catalog": library_meta,
        }
    )
    _attach_library(db, result)
    return result
