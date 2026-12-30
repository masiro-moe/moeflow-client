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
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends
from fontTools.ttLib import TTFont
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field

from ..db import Database
from ..errors import ApiError
from ..fonts import name as font_name
from ..fonts import recognition as font_recognition
from ..fonts import script_classify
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
    （`norm_family(family_en)`）；导入脚本 `_ocr_perf/font_recognition/import_gakusan_fonts.py`
    把 Gakusan / Gakusan Kana 录入后，候选就能按 key 命中字体库 family。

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

    返回 `(faces, meta)`。库为空/无可定位文件 → `([], meta)`，调用方回退字体目录
    （系统/用户字体目录，或用户显式设置的原文字体目录；见 `resolve_candidate_pool`）。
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
        except Exception:  # noqa: BLE001 - 目录状态异常按空处理（还会回退字体目录）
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


# ---------------------------------------------------------------------------
# round-32：默认字体回退 —— 系统/用户字体目录（或用户设置的字体目录）→ 库形态候选
# ---------------------------------------------------------------------------
#: 字体 family 末尾的字重词（`Yu Gothic Medium` → `Yu Gothic` + `Medium`）：
#: 系统字体常把字重写进 family 名，这里拆出来并归一到界面档位 L/R/M/B/H，避免同一 family
#: 在候选里按「Yu Gothic / Yu Gothic Medium / Yu Gothic Light」拆成多个家族。
_WEIGHT_SUFFIX_RE = re.compile(
    r"\s+(?P<w>Extra\s*Light|Ultra\s*Light|Semi\s*Light|Semi\s*Bold|Demi\s*Bold|"
    r"Extra\s*Bold|Ultra\s*Bold|Extra\s*Black|Ultra\s*Black|Semilight|Semibold|Demibold|"
    r"Thin|Light|Regular|Book|Roman|Normal|Medium|Bold|Black|Heavy)\s*$",
    re.IGNORECASE,
)
#: 日文字体 family 名（平假名/片假名/汉字/兼容汉字）判定；用来从扫描到的多语言 family_names
#: 里挑日文显示名（如 `游ゴシック` / `ＭＳ ゴシック`）与英文名（`Yu Gothic` / `MS Gothic`）。
_JP_FAMILY_NAME_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff]")
_DIRECTORY_FONT_EXTS = (".ttf", ".ttc", ".otf", ".otc")


def _env_gakusan_configured() -> bool:
    """是否显式设置了旧 Gakusan 兼容环境变量（非默认路径）。"""
    return bool(
        (os.environ.get(font_recognition.ENV_KANJI_DIR) or "").strip()
        or (os.environ.get(font_recognition.ENV_KANA_DIR) or "").strip()
    )


def _split_weight_suffix(name: str) -> tuple[str, str]:
    """`Yu Gothic Medium` → (`Yu Gothic`, `Medium`)；无字重后缀 → 原名 + 空串。"""
    text = str(name or "").strip()
    match = _WEIGHT_SUFFIX_RE.search(text)
    if not match:
        return text, ""
    base = text[: match.start()].strip()
    if not base:
        return text, ""
    return base, re.sub(r"\s+", " ", match.group("w")).strip()


def _weight_letter_from_token(token: str) -> str:
    """字重词 → L/R/M/B/H；未知 → ""。"""
    key = re.sub(r"[\s_-]+", "", str(token or "").lower())
    if key in ("thin", "extralight", "ultralight", "semilight", "light"):
        return "L"
    if key in ("regular", "book", "roman", "normal"):
        return "R"
    if key == "medium":
        return "M"
    if key in ("semibold", "demibold", "bold"):
        return "B"
    if key in ("extrabold", "ultrabold", "black", "heavy", "extrablack", "ultrablack"):
        return "H"
    return ""


def _weight_label_from_numeric(value: Any) -> str:
    """OS/2 usWeightClass → 可读字重名（无值/非法 → ""）。"""
    try:
        weight = int(float(value))
    except (TypeError, ValueError):
        return ""
    if weight <= 150:
        return "Thin"
    if weight <= 250:
        return "ExtraLight"
    if weight <= 350:
        return "Light"
    if weight <= 450:
        return "Regular"
    if weight <= 550:
        return "Medium"
    if weight <= 650:
        return "Semibold"
    if weight <= 750:
        return "Bold"
    if weight <= 850:
        return "ExtraBold"
    return "Black"


def _directory_family_names(entry: dict[str, Any]) -> tuple[str, str, str]:
    """扫描条目 → (family_ja, family_en, weight_token)。

    扫描条目来自 `local_fonts._scan_font_directory()`：family_names 为多语言/多 nameID 的并集。
    优先取含日文字符的作为显示名、不含的作为英文名；再去掉末尾字重词。
    """
    raw_names = [str(n).strip() for n in (entry.get("family_names") or []) if str(n).strip()]
    if not raw_names:
        raw_names = [str(n).strip() for n in (entry.get("full_names") or []) if str(n).strip()]
    if not raw_names:
        stem = os.path.splitext(os.path.basename(str(entry.get("file") or "")))[0]
        raw_names = [stem] if stem else []
    ja_raw = next((name for name in raw_names if _JP_FAMILY_NAME_RE.search(name)), "")
    en_raw = next((name for name in raw_names if not _JP_FAMILY_NAME_RE.search(name)), "")
    if not en_raw:
        en_raw = ja_raw
    if not ja_raw:
        ja_raw = en_raw
    en_base, en_weight = _split_weight_suffix(en_raw)
    ja_base, ja_weight = _split_weight_suffix(ja_raw)
    return (ja_base or ja_raw), (en_base or en_raw), (en_weight or ja_weight)


def _directory_face_group(entry: dict[str, Any]) -> str | None:
    """扫描条目的 cmap 分类 → 候选池 group（`library` 正文 / `library_kana` 假名专用）。

    与 `fonts/script_classify.py` 同口径（BODY_MIN_KANJI=500 / KANA_MIN_GLYPHS=40）；
    额外收录「有≥40 假名 + 少量汉字」的 unknown（小字库/汉字不全的日文字体），
    由识别阶段按实际字符 cmap 覆盖再过滤（cover_fonts）。拉丁/韩文等无假名字体 → None（不进候选）。
    """
    script = entry.get("script") or {}
    kind = str(script.get("kind") or "unknown")
    kana = int(script.get("kana_glyphs") or 0)
    kanji = int(script.get("kanji_glyphs") or 0)
    min_kana = int(script_classify.KANA_MIN_GLYPHS)
    if kind == "kana_only" or (kind == "unknown" and kana >= min_kana and kanji == 0):
        return "library_kana"
    if kind == "body" or (kind == "unknown" and kana >= min_kana and kanji > 0):
        return "library"
    return None


def _directory_context(db: Database) -> tuple[dict[str, Any], bool]:
    """读取字体目录设置 → (生效路径, 是否显式设置了原文目录)。

    显式 = `font_directory_v2.original` 或 `font_directory_v2.all` 非空（旧 `font_directory`
    已由 local_fonts 读成 all）。只设置了替换目录 → 原文目录仍是默认系统/用户字体目录。
    """
    paths = local_fonts_api._font_directory_paths(db, None)  # type: ignore[arg-type]
    configured = paths.get("configured") or {}
    explicit = bool(
        str(configured.get("original") or "").strip()
        or str(configured.get("all") or "").strip()
    )
    return paths, explicit


def directory_font_catalog(
    db: Database,
    *,
    paths: dict[str, Any] | None = None,
    explicit: bool | None = None,
) -> tuple[list[font_recognition.CatalogFont], dict[str, Any]]:
    """round-32：把生效的原文字体目录（系统+用户 / 用户设置目录）扫描成**库形态**候选 face。

    - 复用 `local_fonts._scan_font_directories()` 的扫描与元数据缓存（不新增第二套目录配置/扫描）；
    - cmap 位图复用 `_library_cmap_bits()`（仅对进入候选的 face 读一次并缓存）；
    - body → group=`library`（整句/正文）；kana_only → group=`library_kana`（假名专用）；
    - `library_kind=0`：非 font_identity 行映射（外部目录候选）；`_attach_library` 会标 in_library=false；
    - 显式目录不存在 / 无可用字体 → `RecognitionError`，message 准确指向该目录并提示可留空用系统字体；
    - 默认目录不存在/无可识别字体 → 同样给出明确错误（不再回退/检查 F: Gakusan）。
    """
    if paths is None or explicit is None:
        paths, explicit = _directory_context(db)
    configured = paths.get("configured") or {}
    roots = [
        str(root)
        for root in (paths.get("original_roots") or [paths.get("original") or ""])
        if str(root)
    ]
    configured_dir = str(configured.get("original") or configured.get("all") or "").strip()
    source = "directory" if explicit else "system"
    started = time.perf_counter()
    roots_display = roots

    existing = [root for root in roots if os.path.isdir(root)]
    if not existing:
        detail = "；".join(roots) if roots else "（未解析到字体目录）"
        if explicit:
            message = (
                f"已设置的原文字体目录不存在：{detail}。"
                "请在「字库管理 → 字体目录设置」检查原文字体文件夹；"
                "或将原文字体文件夹留空以使用系统字体目录。"
            )
        else:
            message = (
                f"系统字体目录不存在：{detail}。"
                "请确认系统字体已安装，或在「字库管理 → 字体目录设置」中设置可用的字体文件夹。"
            )
        raise font_recognition.RecognitionError(
            "FONT_RECOGNITION_FONTS_MISSING",
            message,
            503,
            missing=roots,
            directories=roots,
            configured_dir=configured_dir,
            source=source,
        )

    scanned = local_fonts_api._scan_font_directories(db, None, kind=1, refresh=False)
    entries = list(scanned.get("fonts") or [])
    root_states = [
        root for root in (scanned.get("roots") or []) if int(root.get("kind") or 0) == 1
    ]
    roots_display = [str(item.get("directory") or "") for item in root_states if item.get("directory")]
    root_fallback = roots_display[0] if roots_display else existing[0]

    faces: list[font_recognition.CatalogFont] = []
    seen: set[tuple[str, str, str]] = set()
    skipped_cmap = 0
    for entry in entries:
        rel = str(entry.get("file") or "").replace("\\", "/")
        if not rel:
            continue
        ext = os.path.splitext(rel)[1].lower()
        if ext not in _DIRECTORY_FONT_EXTS:
            continue  # woff/woff2 不能交给 Pillow/FreeType 做模板渲染
        if entry.get("italic") and ext != ".ttc":
            # 独立斜体文件不进默认候选池（避免稀释）；TTC 的 italic 是「任一面斜体」的合并标记
            #（如 meiryo.ttc 内含 Meiryo-Italic），不能据此跳过整个集合。
            continue
        group = _directory_face_group(entry)
        if group is None:
            continue
        family_ja, family_en, weight_token = _directory_family_names(entry)
        if not family_en:
            continue
        family_key = font_recognition._family_key_from_en(family_en)
        numeric_weight = entry.get("weight")
        weight = (
            _weight_letter_from_token(_weight_label_from_numeric(numeric_weight))
            or _weight_letter_from_token(weight_token)
            or "R"
        )
        weight_raw = weight_token or _weight_label_from_numeric(numeric_weight) or weight
        dedupe_key = (family_key, weight, group)
        if dedupe_key in seen:
            continue
        root = str(entry.get("root") or root_fallback)
        path = os.path.join(root, *rel.split("/"))
        bits = _library_cmap_bits(path, int(entry.get("size") or 0), int(entry.get("mtime") or 0))
        if bits is None:
            skipped_cmap += 1
            continue
        seen.add(dedupe_key)
        ps_names = list(entry.get("ps_names") or [])
        faces.append(
            font_recognition.CatalogFont(
                path=path,
                file=rel,
                group=group,
                family=family_ja or family_en,
                family_en=family_en,
                family_key=family_key,
                variant_family=family_ja or family_en,
                variant_family_en=family_en,
                is_jo=False,
                weight=weight,
                weight_raw=weight_raw,
                ps_name=str(ps_names[0]) if ps_names else "",
                cmap_bits=bits,
                library_kind=0,
            )
        )

    if not faces:
        target = configured_dir if explicit else "；".join(roots_display or roots)
        if explicit:
            message = (
                f"原文字体目录里没有可用于字体识别的日文/中文字体（OTF/TTF/TTC）：{target}。"
                "请在「字库管理 → 字体目录设置」检查原文字体文件夹；"
                "或将原文字体文件夹留空以使用系统字体目录。"
            )
        else:
            message = (
                f"系统字体目录里没有可用于字体识别的日文/中文字体（OTF/TTF/TTC）：{target}。"
                "请确认系统字体已安装，或在「字库管理 → 字体目录设置」中设置可用的字体文件夹。"
            )
        raise font_recognition.RecognitionError(
            "FONT_RECOGNITION_FONTS_EMPTY",
            message,
            503,
            directories=roots_display or roots,
            configured_dir=configured_dir,
            source=source,
        )

    body_faces = [face for face in faces if face.group == "library"]
    kana_faces = [face for face in faces if face.group == "library_kana"]
    meta: dict[str, Any] = {
        "mode": source,
        "candidate_source": source,
        "source": source,
        "configured": bool(explicit),
        "configured_dir": configured_dir,
        "roots": roots_display or existing,
        "directories": roots_display or existing,
        "rows": 0,
        "font_count": 0,
        "faces": len(faces),
        "kind1_faces": 0,
        "kind2_faces": 0,
        "body_faces": len(body_faces),
        "kana_faces": len(kana_faces),
        "body_families": len({face.family_key for face in body_faces}),
        "kana_families": len({face.family_key for face in kana_faces}),
        "matched_rows": 0,
        "unmatched_rows": 0,
        "scanned_entries": len(entries),
        "skipped_cmap": skipped_cmap,
        "truncated": bool(scanned.get("truncated")),
        "truncated_reason": scanned.get("truncated_reason"),
        "include_subfolders": bool(
            (paths.get("include_subfolders") or {}).get("original", True)
        ),
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }
    return faces, meta


def resolve_candidate_pool(
    db: Database,
) -> tuple[list[font_recognition.CatalogFont], dict[str, Any]]:
    """字体识别候选池解析（单框 / 批量 / health 共用；**不抛异常**以外的目录错误）。

    优先级：
    1. 字体库驱动（font_identity kind=1/2 + 可定位字体文件）—— 保持既有识别质量与库映射；
    2. 用户**显式**设置原文字体目录（`font_directory_v2.original` / `all` / 旧 `font_directory`）
       → 扫描该目录（不要求 font_identity 行匹配；缺目录/无字体 → 明确指向该目录的错误）；
    3. 显式设置 Gakusan 兼容环境变量 → 旧双目录（`candidate_source="gakusan"`）；
    4. 默认 → 系统字体目录 + 存在的当前用户字体目录（`candidate_source="system"`）。

    返回 `(faces, meta)`：`faces` 为空且 source=`gakusan` 时，调用方让 `recognize_text`
    走旧 `load_catalog()`（仅显式 env）；其余情况 `faces` 为库形态候选（`library_kind=0`）。
    """
    try:
        faces, meta = library_font_catalog(db)
    except Exception as exc:  # noqa: BLE001 - 库索引异常仍可回退字体目录
        faces, meta = [], {
            "mode": "library",
            "candidate_source": "library",
            "faces": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
    if faces:
        meta = {**meta, "mode": "library", "candidate_source": "library"}
        return faces, meta

    paths, explicit = _directory_context(db)
    if not explicit and _env_gakusan_configured():
        kanji_dir, kana_dir = font_recognition.font_dirs()
        return [], {
            "mode": "gakusan",
            "candidate_source": "gakusan",
            "faces": 0,
            "kanji_dir": kanji_dir,
            "kana_dir": kana_dir,
            "note": "检测到显式 Gakusan 兼容环境变量（MOEFLOW_FONT_RECOGNITION_KANJI_DIR / KANA_DIR）；使用旧双目录候选。",
        }
    return directory_font_catalog(db, paths=paths, explicit=explicit)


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
        source = str((result.get("library_catalog") or {}).get("candidate_source") or "library")
        only_gakusan_missing = all(
            family_key.startswith(("g-otf", "g-otfjo")) for family_key in missing_families
        )
        if source in ("system", "directory") or not only_gakusan_missing:
            hint = "可在「字库管理」导入对应字体后再识别。"
            if source in ("system", "directory"):
                hint = "候选来自本机字体目录（系统/用户字体目录或字体目录设置），" + hint
        else:
            hint = (
                "可运行 `_ocr_perf/font_recognition/import_gakusan_fonts.py --apply` "
                "把 Gakusan 字库导入原文字体库。"
            )
        missing_text = "、".join(missing_families[:8])
        if len(missing_families) > 8:
            missing_text += f" 等 {len(missing_families)} 个"
        warnings.append(
            "候选字体未录入原文字体库（kind=1）/ 备选替换字体库（kind=2）："
            + missing_text
            + " → 点选后只能填原字体名/字重，不会自动带出替换字体；"
            + hint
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

    候选来源优先级（round-32，与 `resolve_candidate_pool` 一致）：
    - `library`：原文字体库(kind=1)+备选替换字体库(kind=2) 能按字体目录定位到文件；
    - `directory`：用户显式设置的原文字体目录（目录不存在/无字体 → ok=false + 指向该目录的错误）；
    - `gakusan`：显式设置旧 Gakusan 兼容环境变量（非默认）；
    - `system`：默认系统字体目录 + 存在的当前用户字体目录。
    默认流程不再检查 F: 的 Gakusan 目录。
    """
    try:
        faces, meta = resolve_candidate_pool(db)
    except font_recognition.RecognitionError as exc:
        faces = []
        meta = {
            "mode": "error",
            "candidate_source": "none",
            "faces": 0,
            "code": exc.code,
            "message": exc.message,
        }
        for key in ("missing", "directories", "configured_dir", "source"):
            if key in exc.extra:
                meta[key] = exc.extra[key]
    except Exception as exc:  # noqa: BLE001 - health 不抛异常
        faces = []
        meta = {
            "mode": "error",
            "candidate_source": "none",
            "faces": 0,
            "code": "FONT_RECOGNITION_FONTS_UNAVAILABLE",
            "message": f"字体识别候选池不可用：{type(exc).__name__}: {exc}",
        }
    candidate_source = str(meta.get("candidate_source") or "none")
    if candidate_source == "gakusan":
        base = font_recognition.catalog_health()
    else:
        base = {
            "ok": False,
            "engine": font_recognition.ENGINE,
            "kanji_dir": "",
            "kana_dir": "",
            "kanji_dir_exists": False,
            "kana_dir_exists": False,
            "kanji_fonts": 0,
            "kana_fonts": 0,
            "kanji_families": 0,
            "kana_families": 0,
            "message": "",
        }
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
    base["candidate_source"] = candidate_source
    if candidate_source == "gakusan":
        return base
    if faces:
        base["ok"] = True
        base["code"] = ""
        base["kanji_fonts"] = len(body_faces)
        base["kana_fonts"] = len(kana_faces)
        base["kanji_families"] = meta["body_families"]
        base["kana_families"] = meta["kana_families"]
        roots = [str(root) for root in (meta.get("roots") or []) if root]
        if roots:
            base["kanji_dir"] = roots[0]
            base["kana_dir"] = roots[0]
            base["kanji_dir_exists"] = os.path.isdir(roots[0])
            base["kana_dir_exists"] = os.path.isdir(roots[0])
        if candidate_source == "library":
            base["message"] = (
                f"可用（字体库驱动）：原文字体库 kind=1 {meta.get('kind1_faces', 0)} faces / "
                f"备选替换字体库 kind=2 {meta.get('kind2_faces', 0)} faces；"
                f"整句候选池 {meta['body_families']} families + 假名专用 {meta['kana_families']} families"
            )
        else:
            label = "系统/用户字体目录" if candidate_source == "system" else "原文字体目录"
            base["message"] = (
                f"可用（{label}）：正文候选 {meta['body_families']} families / {len(body_faces)} faces；"
                f"假名专用 {meta['kana_families']} families / {len(kana_faces)} faces"
                + (f"；目录：{'；'.join(roots)}" if roots else "")
            )
        return base
    base["code"] = str(meta.get("code") or "FONT_RECOGNITION_FONTS_MISSING")
    base["message"] = str(
        meta.get("message")
        or "字体识别候选不可用：请检查系统字体目录，或在「字库管理 → 字体目录设置」中设置原文字体文件夹。"
    )
    return base


@router.get("/recognize/health", summary="字体识别字体目录 / 候选规模（本地）")
def font_recognize_health(db: Database = Depends(get_db)) -> dict[str, Any]:
    """候选池 health（库驱动优先；默认回退系统/用户字体目录，或用户设置的原文字体目录）。"""
    return recognition_health(db)


@router.post("/recognize", summary="根据原文 + 框选画面识别字体（字体库 / 系统字体目录候选）")
def recognize_font(
    payload: FontRecognizeIn,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """只读：source 原文 + vertices 裁剪 → 候选（假名专用 / 正文；来源见 `catalog.candidate_source`）。"""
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

    # task-265 / round-32：候选池 = 字体库（kind=1 原文 + kind=2 备选替换）+ 字体目录设置定位到的文件；
    # 库内没有可定位字体时回退：显式原文字体目录 → 显式 Gakusan env → 系统/用户字体目录。
    try:
        library_faces, library_meta = resolve_candidate_pool(db)
    except font_recognition.RecognitionError as exc:
        raise ApiError(exc.status, exc.code, exc.message, **exc.extra) from exc
    candidate_source = str(library_meta.get("candidate_source") or "library")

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
            candidate_source=candidate_source,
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
