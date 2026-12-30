"""本地导出（task-85）：生成物格式与线上 `to_labelplus` / `tasks/output_project.py` 同构。

导出内容类型（与 backend-v1 `OutputTypes` 同值，**只追加不复用**）：

| 值 | 名称 | 产物 |
|---|---|---|
| 0 | `ALL` | **1 个 ZIP 合并包**：`images/`（原图 1 份）+ `translations/<code>.txt`（每语言一份 Labelplus）+ `project.json` |
| 1 | `ONLY_TEXT` | **每目标语言一份**译文 Labelplus txt（`<项目> - <语言名>.txt`） |
| 2 | `ONLY_SOURCE` | **1 份原文** Labelplus txt（`<项目> - 原文.txt`；与目标语言无关） |
| 3 | `PSD` | **每目标语言一份** PSD 分层 ZIP（`<项目> - <语言名> - PSD.zip`；**仅桌面客户端本地导出**） |

> `PSD`(3)（task-231）：仅客户端本地支持（调本机 psd-studio CLI，见 `psd_export.py`）；
> 线上 backend-v1 没有这个类型，前端只在桌面客户端显示该选项。本模块只负责常量 /
> 下载名 / 其余 0/1/2 的纯内存生成；PSD 的生成在 `psd_export.py`（复用本模块的 ALL ZIP）。

> 2026-12-22 用户需求：「多语言导出带图片的时候 是多语言翻译+图片 压缩包一起」「导出原文」。
> 线上实现见 `backend-v1/app/tasks/output_project.py` 与 `app/models/{project,file}.py`；
> 这里**照抄结构**（Labelplus 头 / 文件行 / 标签行 / 换行规则 / ZIP 目录 / project.json 字段），
> 只是数据来自本地 SQLite + `storage\\`，且**同步生成**（客户端没有 celery）。

本模块是纯函数层（不做 IO、不碰 DB）：`api/exports.py` 负责读库、写盘、登记 `output` 表。
"""

from __future__ import annotations

import io
import json
import math
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

__all__ = [
    "OUTPUT_TYPE_ALL",
    "OUTPUT_TYPE_ONLY_TEXT",
    "OUTPUT_TYPE_ONLY_SOURCE",
    "OUTPUT_TYPE_PSD",
    "OUTPUT_TYPES",
    "OUTPUT_SCOPE_FULL",
    "OUTPUT_SCOPE_CHAPTER",
    "OUTPUT_SCOPES",
    "OUTPUT_STATUS_SUCCEEDED",
    "OUTPUT_STATUS_ERROR",
    "FONTS_MARKER",
    "FONTS_VERSION",
    "ExportResult",
    "output_status_details",
    "labelplus_header",
    "file_labelplus",
    "project_labelplus",
    "font_download_name",
    "parse_family_key",
    "font_label_payload",
    "project_labelplus_fonts",
    "translation_content_of",
    "source_content_of",
    "output_download_name",
    "sanitize_export_name",
    "size_kb",
    "build_export",
]

# ---- 与 backend-v1 `app/constants/output.py` 同值 ----
OUTPUT_TYPE_ALL = 0
OUTPUT_TYPE_ONLY_TEXT = 1
OUTPUT_TYPE_ONLY_SOURCE = 2
OUTPUT_TYPE_PSD = 3
OUTPUT_TYPES = (
    OUTPUT_TYPE_ALL,
    OUTPUT_TYPE_ONLY_TEXT,
    OUTPUT_TYPE_ONLY_SOURCE,
    OUTPUT_TYPE_PSD,
)

OUTPUT_SCOPE_FULL = "FULL"
OUTPUT_SCOPE_CHAPTER = "CHAPTER"
OUTPUT_SCOPES = (OUTPUT_SCOPE_FULL, OUTPUT_SCOPE_CHAPTER)

OUTPUT_STATUS_SUCCEEDED = 4
OUTPUT_STATUS_ERROR = 5

#: 与线上 `OutputStatus.details` 同一套中文名（`status_details` 按 id 升序，同 `to_api()`）
_STATUS_NAMES: tuple[tuple[int, str], ...] = (
    (0, "排队中"),
    (1, "源文件整理中"),
    (2, "翻译整理中"),
    (3, "压缩中"),
    (4, "已完成"),
    (5, "导出错误，请重试"),
)

#: Labelplus 文件头（照抄 `Project._labelplus_header()`；中文文案 = 线上 gettext 的中文）
_LABELPLUS_HEADER = (
    "1,0\r\n"
    "-\r\n"
    "框内\r\n"
    "框外\r\n"
    "-\r\n"
    "可使用 LabelPlus Photoshop 脚本导入 psd 中\r\n"
)

#: 带字体块（MOEFLOW-FONTS 1；契约 `C:\msr\psd-studio\docs\PLAN.md` §1）
FONTS_MARKER = "#MOEFLOW-FONTS 1"
FONTS_VERSION = 1

#: Windows 非法文件名字符（线上 `SAFE_FILENAME_REGEX` 的同义替换 → `□`）
_ILLEGAL_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def output_status_details() -> list[dict[str, Any]]:
    """`OutputStatus.to_api()` 同构：`[{id, name, intro}]`（按 id 升序）。"""
    return [{"id": sid, "name": name, "intro": ""} for sid, name in _STATUS_NAMES]


# ---------------------------------------------------------------------------
# Labelplus
# ---------------------------------------------------------------------------
def labelplus_header() -> str:
    """Labelplus 文件头（译文导出 / 原文导出共用）。"""
    return _LABELPLUS_HEADER


def _fmt_number(value: Any) -> str:
    """x / y 的文本形态：与线上 `str(source.x)`（Python float 的 str）一致。"""
    return str(float(value))


def _normalize_content(text: str | None) -> str:
    """统一 Windows 换行：`\\n` → `\\r\\n`（线上 `to_labelplus` 同款；不重复加 CR）。"""
    return (text or "").replace("\n", "\r\n")


def file_labelplus(
    name: str,
    sources: Sequence[Mapping[str, Any]],
    content_of: Callable[[Mapping[str, Any]], str],
) -> str:
    """单页 Labelplus：文件行 → 每框标签行 + 内容行（`to_labelplus` / `to_labelplus_source` 共用）。

    文件行：`>>>>>>>>[name]<<<<<<<<`（8 个 `>` / 8 个 `<`）
    标签行：`----------------[id]----------------[x,y,group]`（16 个 `-`；id 从 1 起）
    """
    data = f">>>>>>>>[{name}]<<<<<<<<\r\n"
    for index, source in enumerate(sources, start=1):
        group_id = int(source["position_type"])
        data += (
            f"----------------[{index}]----------------"
            f"[{_fmt_number(source['x'])},{_fmt_number(source['y'])},{group_id}]\r\n"
        )
        data += _normalize_content(content_of(source)) + "\r\n"
    return data


def project_labelplus(
    pages: Sequence[Mapping[str, Any]],
    content_of: Callable[[Mapping[str, Any]], str],
) -> str:
    """整本 Labelplus：文件头 + 每页（按页序）。本地无文件夹 → 文件行不带路径前缀。"""
    data = labelplus_header()
    for page in pages:
        data += file_labelplus(str(page["name"]), page.get("sources") or [], content_of)
    return data


# ---------------------------------------------------------------------------
# 带字体版（2026-12-24 task-210）：与线上 backend-v1 `app/utils/font_export.py` 同构
#
# 带字体版 = 标准文本原样 + 头部注释块之后追加一个 `-` 分隔块：
#   -
#   #MOEFLOW-FONTS 1
#   {"kind":"meta","v":1,"lang":"zh-CN"}
#   {"kind":"file","name":"P01.png","labels":[{"i":1,"of":"...","ow":"H","ofk":"...",...}]}
# 字体块在**第一个文件行之前** → PS-Script `lpTextParser`（blocks[0]/[1] 不变）与
# 我们自己的 `load_from_labelplus`（首个文件行之前全部忽略）都向后兼容。
# 字段：i/of/ow/ofk/ops + rf/rw/rfk/rm/rps；未知省略（不用 null）。
# `ofk/rfk` 真实数据是前端复合选择键 `${kind}|${familyKey}|${italic?'i':'n'}`。
# 原文导出（ONLY_SOURCE）只含 i/of/ow/ofk/ops、lang="source"。
# ---------------------------------------------------------------------------
def parse_family_key(key: Any, default_kind: int = 1) -> tuple[str, int, bool | None]:
    """`typeset_font` 存的 family 选择键 → `(family_key, kind, italic_hint)`。

    真实数据（前端 `fontMatch.fontFamilyKey()`）= `${kind}|${familyKey}|${i|n}`；
    旧数据 / 测试可能直接存裸 `family_key`（不含 `|`）。
    """
    raw = str(key or "").strip()
    parts = raw.split("|")
    if len(parts) == 3 and parts[0] in ("1", "2") and parts[2] in ("i", "n"):
        return parts[1], int(parts[0]), parts[2] == "i"
    return raw, default_kind, None


def _font_identity_index(identities: Sequence[Mapping[str, Any]] | None) -> dict:
    """`[(kind, family_key)] → [identity, ...]`（只收 active；ps_names 归一成 list）。"""
    index: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for raw in identities or []:
        ident = dict(raw)
        ps_names = ident.get("ps_names")
        if ps_names is None:
            ps_names = ident.get("ps_names_json")
            if isinstance(ps_names, str):
                try:
                    ps_names = json.loads(ps_names or "[]")
                except ValueError:
                    ps_names = []
        ident["ps_names"] = list(ps_names or [])
        try:
            if int(ident.get("status", 1)) != 1:  # 1 = active
                continue
        except (TypeError, ValueError):
            pass
        try:
            kind = int(ident.get("kind") or 1)
        except (TypeError, ValueError):
            kind = 1
        family_key = str(ident.get("family_key") or "")
        if not family_key:
            continue
        index.setdefault((kind, family_key), []).append(ident)
    return index


def _resolve_font(
    key: str | None,
    *,
    kind: int,
    weight: str | None,
    index: dict,
) -> tuple[str | None, list[str], str | None]:
    """存储键 → `(显示名, ps_names, 回退 family_key)`（与线上 `_identity_choice_map` 同口径）。"""
    raw = str(key or "").strip()
    if not raw:
        return None, [], None
    family_key, _selector_kind, italic_hint = parse_family_key(raw, kind)
    candidates = index.get((kind, family_key)) or []
    if not candidates:
        return None, [], family_key

    def _rank(ident: Mapping[str, Any]):
        italic = bool(ident.get("italic"))
        if italic_hint is None:
            italic_rank = 0
        else:
            italic_rank = 0 if italic == italic_hint else 1
        weight_rank = 0 if (weight and str(ident.get("weight_key") or "") == weight) else 1
        return (italic_rank, weight_rank, 1 if italic else 0, str(ident.get("fiid") or ""))

    best = min(candidates, key=_rank)
    display = (
        str(best.get("family") or "").strip()
        or str(best.get("family_zh") or "").strip()
        or None
    )
    ps_names: list[str] = []
    for raw_name in best.get("ps_names") or []:
        name = str(raw_name or "").strip()
        if name and name not in ps_names:
            ps_names.append(name)
    return display, ps_names, family_key


def _label_direction(source: Mapping[str, Any] | None) -> str | None:
    """task-305：source 上的手动横竖排（text_direction / 别名）→ 'horizontal' | 'vertical' | None。"""
    if not source:
        return None
    for key in ("text_direction", "textDirection", "manual_orientation", "manualOrientation"):
        raw = source.get(key)
        if raw is None:
            continue
        value = str(raw).strip().lower()
        if value in ("horizontal", "vertical"):
            return value
    return None


def _label_box(source: Mapping[str, Any] | None) -> list[float] | None:
    """task-305：source.vertices_json → 归一化外接矩形 [l,t,r,b]（4 浮点；非法/缺失 = None）。"""
    if not source:
        return None
    raw = source.get("vertices")
    if raw is None:
        raw = source.get("vertices_json")
    if raw is None:
        return None
    import json as _json

    if isinstance(raw, str):
        try:
            raw = _json.loads(raw)
        except (TypeError, ValueError):
            return None
    if not isinstance(raw, (list, tuple)):
        return None
    try:
        nums = [float(n) for n in raw]
    except (TypeError, ValueError):
        return None
    if len(nums) == 8:
        xs = nums[0::2]
        ys = nums[1::2]
    elif len(nums) == 4:
        xs = [nums[0], nums[2]]
        ys = [nums[1], nums[3]]
    else:
        return None
    left, top, right, bottom = min(xs), min(ys), max(xs), max(ys)
    if not (right > left) or not (bottom > top):
        return None
    return [left, top, right, bottom]


def _label_polygon(
    source: Mapping[str, Any] | None,
    page_width: float | None = None,
    page_height: float | None = None,
) -> list[float] | None:
    """task-306：source.vertices_json → 归一化 8 浮点多边形 [x1,y1,…,x4,y4]（涂白 ROI）。

    本地 source.vertices_json 为归一化 4 点（8 浮点）；也接受 4 元组（4 标量 bbox 或 4 对点）。
    旧像素单位（任一坐标 >1.5）按页面宽高换算；无页面尺寸/非法 → None（不阻塞方向用的 box）。
    """
    if not source:
        return None
    raw = source.get("vertices")
    if raw is None:
        raw = source.get("vertices_json")
    if raw is None:
        return None
    import json as _json

    if isinstance(raw, str):
        try:
            raw = _json.loads(raw)
        except (TypeError, ValueError):
            return None
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    # 4 对点 → 8 标量
    if all(isinstance(p, (list, tuple)) and len(p) >= 2 for p in raw):
        flat = [n for p in raw for n in p[:2]]
    else:
        try:
            flat = [float(n) for n in raw]
        except (TypeError, ValueError):
            return None
    if len(flat) == 4:
        l, t, r, b = flat
        flat = [l, t, r, t, r, b, l, b]
    if len(flat) != 8 or any(not isinstance(n, (int, float)) for n in flat):
        return None
    try:
        nums = [float(n) for n in flat]
    except (TypeError, ValueError):
        return None
    if any(not (abs(n) < 1e9) for n in nums):
        return None
    if max(abs(n) for n in nums) > 1.5:
        width = float(page_width or 0)
        height = float(page_height or 0)
        if not (width > 0) or not (height > 0):
            return None
        for i in range(0, 8, 2):
            nums[i] = nums[i] / width
            nums[i + 1] = nums[i + 1] / height
    xs = nums[0::2]
    ys = nums[1::2]
    if not (max(xs) > min(xs)) or not (max(ys) > min(ys)):
        return None
    return [round(min(1.0, max(0.0, n)), 6) for n in nums]


def font_label_payload(
    index_no: int,
    row: Mapping[str, Any] | None,
    *,
    identities_index: dict | None = None,
    source_only: bool = False,
    source: Mapping[str, Any] | None = None,
    page_width: float | None = None,
    page_height: float | None = None,
) -> dict[str, Any]:
    """一个框的字体 JSON（`i` 必填；未知字段省略）。与线上 `label_payload` 同构。

    task-305：可选追加 `dir`（手动横竖排：来自 source.text_direction）与 `box`（归一化外接矩形
    [l,t,r,b]：来自 source.vertices_json）—— psd-studio 把它们挂到 label.font 上，在
    `--direction keep` 时逐框决定方向（手动 dir 优先；否则按 box 的像素宽高：高≥宽=竖排）。
    没有这两项时输出与旧完全一致（旧测试 / 线上字体标签字节不变）。
    """
    identities_index = identities_index or {}
    payload: dict[str, Any] = {"i": index_no}
    direction = _label_direction(source)
    if direction:
        payload["dir"] = direction
    box = _label_box(source)
    if box:
        payload["box"] = box
    # task-306：涂白 ROI（归一化 8 浮点；与 dir/box 独立；无 vertices 时不写，旧标签字节不变）
    poly = _label_polygon(source, page_width, page_height)
    if poly:
        payload["poly"] = poly
    # task-313：缓存 key / manifest 用的稳定框标识（slid/rank/position_type；旧标签无 source 时不写）
    if source:
        slid = str(source.get("slid") or "").strip()
        if slid:
            payload["slid"] = slid
        for key_name in ("rank", "position_type"):
            raw_meta = source.get(key_name)
            if raw_meta is not None:
                try:
                    payload[key_name] = int(raw_meta)
                except (TypeError, ValueError):
                    pass
    if row is None:
        return payload
    original_text = str(row.get("original_text") or "").strip()
    ofk = str(row.get("original_family_key") or "").strip() or None
    display, ps_names, fallback = (
        _resolve_font(
            ofk, kind=1, weight=str(row.get("weight") or "R"), index=identities_index
        )
        if ofk
        else (None, [], None)
    )
    of = original_text or display or fallback
    if of:
        payload["of"] = of
        payload["ow"] = str(row.get("weight") or "").strip() or "R"
    if ofk:
        payload["ofk"] = ofk
        if ps_names:
            payload["ops"] = ps_names
    if source_only:
        return payload

    rfk = str(row.get("replacement_family_key") or "").strip() or None
    if rfk:
        rw = str(row.get("replacement_weight") or "").strip()
        r_display, r_ps, r_fallback = _resolve_font(
            rfk, kind=2, weight=rw, index=identities_index
        )
        payload["rf"] = r_display or r_fallback or rfk
        if rw:
            payload["rw"] = rw
        payload["rfk"] = rfk
        payload["rm"] = bool(row.get("replacement_manual"))
        if r_ps:
            payload["rps"] = r_ps
    return payload


def project_labelplus_fonts(
    pages: Sequence[Mapping[str, Any]],
    content_of: Callable[[Mapping[str, Any]], str],
    *,
    lang: str,
    typeset_rows: Sequence[Mapping[str, Any]] | None = None,
    font_identities: Sequence[Mapping[str, Any]] | None = None,
    source_only: bool = False,
) -> str:
    """整本「带字体」Labelplus：标准文本原样 + 头部注释块后的 `#MOEFLOW-FONTS 1` 块。

    :param lang: 目标语言 code；原文导出传 `"source"`
    :param typeset_rows: `typeset_font` 行（dict；含 `slid` / `target_language` / 各字体字段）
    :param font_identities: `font_identity` 行（dict；取 `family` / `family_zh` /
        `family_key` / `weight_key` / `italic` / `ps_names`）；不给 → 只有 family_key 回退
    :param source_only: 原文导出（`i/of/ow/ofk/ops`，无替换字段）
    """
    standard = project_labelplus(pages, content_of)
    header = labelplus_header()
    body = standard[len(header):]
    rows_by_slid: dict[str, list[Mapping[str, Any]]] = {}
    for raw_row in typeset_rows or []:
        slid = raw_row.get("slid")
        if slid is None:
            continue
        rows_by_slid.setdefault(str(slid), []).append(raw_row)
    identities_index = _font_identity_index(font_identities)

    meta = {"kind": "meta", "v": FONTS_VERSION, "lang": lang or "source"}
    lines = [json.dumps(meta, ensure_ascii=False, separators=(",", ":"))]
    for page in pages:
        labels: list[dict[str, Any]] = []
        for index_no, source in enumerate(page.get("sources") or [], start=1):
            candidates = rows_by_slid.get(str(source.get("slid") or ""), [])
            if source_only:
                # 原文与 target 无关（多 target 行值相同）→ 取 tlfid 最小的一条（稳定）
                row = (
                    min(candidates, key=lambda item: str(item.get("tlfid") or ""))
                    if candidates
                    else None
                )
            else:
                row = next(
                    (item for item in candidates if item.get("target_language") == lang),
                    None,
                )
            labels.append(
                font_label_payload(
                    index_no,
                    row,
                    identities_index=identities_index,
                    source_only=source_only,
                    # task-305：手动方向 + 框 bbox → 客户端 PSD 逐框方向（keep 跟随项目）
                    source=source,
                    # task-306：涂白 ROI（归一化多边形；旧像素单位按页面尺寸换算）
                    page_width=(page.get("width") or None),
                    page_height=(page.get("height") or None),
                )
            )
        file_obj = {"kind": "file", "name": str(page["name"]), "labels": labels}
        lines.append(json.dumps(file_obj, ensure_ascii=False, separators=(",", ":")))
    block = "-\r\n" + FONTS_MARKER + "\r\n" + "".join(line + "\r\n" for line in lines)
    return header + block + body


def font_download_name(file_name: str) -> str:
    """标准 txt 文件名 → 带字体版文件名（`X.txt` → `X.fonts.txt`）。"""
    if file_name.endswith(".txt"):
        return file_name[:-4] + ".fonts.txt"
    return file_name + ".fonts.txt"


def source_content_of(source: Mapping[str, Any]) -> str:
    """原文内容（`to_labelplus_source` 的口径：`source.content`，空原文留空行）。"""
    return source.get("content") or ""


def translation_content_of(language: str) -> Callable[[Mapping[str, Any]], str]:
    """某目标语言的译文内容：**优先校对稿**，其次译文；没有 / 空则空串。

    与线上 `File._labelplus_translation_content` 一致：
    `proofread_content` 非空取它，否则 `content`。
    """

    def _content(source: Mapping[str, Any]) -> str:
        translations = source.get("translations") or {}
        tr = translations.get(language)
        if not tr:
            return ""
        proofread = tr.get("proofread_content") or ""
        if proofread:
            return proofread
        return tr.get("content") or ""

    return _content


# ---------------------------------------------------------------------------
# 文件名 / 大小
# ---------------------------------------------------------------------------
def sanitize_export_name(name: str | None, *, fallback: str = "项目") -> str:
    """项目名 → 安全的下载文件名片段（非法字符 → `□`；去首尾空白/尾点）。"""
    cleaned = _ILLEGAL_NAME_CHARS.sub("□", (name or "").strip()).strip().rstrip(". ")
    return cleaned or fallback


def output_download_name(
    project_name: str,
    output_type: int,
    *,
    language_name: str | None = None,
    chapter_name: str | None = None,
) -> str:
    """下载显示名（在线 `download_name` 的本地版：无项目集；task-287 起支持章节名 / 多语言合并）：

    * `ALL` → `<项目名>.zip`
    * `ONLY_TEXT` → `<项目名> - <语言中文名>.txt`
    * `ONLY_SOURCE` → `<项目名> - 原文.txt`
    * `PSD` → `<项目名> - <语言中文名> - PSD.zip`（单语言整本；task-231 旧命名）；
      多语言合并（不传 language_name）→ `<项目名> - PSD.zip`；
      按章节导出 → `<项目名> - <章节名> - PSD.zip`（task-287；多选语言都在同一份里）
    """
    base = sanitize_export_name(project_name)
    if output_type == OUTPUT_TYPE_ALL:
        return f"{base}.zip"
    if output_type == OUTPUT_TYPE_ONLY_SOURCE:
        return f"{base} - 原文.txt"
    if output_type == OUTPUT_TYPE_ONLY_TEXT:
        return f"{base} - {sanitize_export_name(language_name or '译文')}.txt"
    if output_type == OUTPUT_TYPE_PSD:
        if chapter_name:
            return f"{base} - {sanitize_export_name(chapter_name)} - PSD.zip"
        if language_name:
            return f"{base} - {sanitize_export_name(language_name)} - PSD.zip"
        return f"{base} - PSD.zip"
    raise ValueError(f"未知导出类型: {output_type!r}")


def size_kb(data: bytes) -> int:
    """导出产物字节数 → KB（向上取整；空数据 0）——与线上 `_size_kb` 同口径。"""
    return math.ceil(len(data) / 1024) if data else 0


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ExportResult:
    """一次导出（单个 Output）的产物。

    文本类导出（``ONLY_TEXT`` / ``ONLY_SOURCE``）一次出 2 份：``data`` = 标准 txt；
    ``font_data`` = 带字体版 txt（``font_file_name``，默认 ``X.fonts.txt``）。
    ``ALL`` 的 ZIP 里已直接含 ``translations/<code>.fonts.txt`` → ``font_data=None``。
    """

    data: bytes
    file_name: str
    suffix: str  # ".zip" / ".txt"（落盘文件名 = `<oid><suffix>`）
    errors: list[str] = field(default_factory=list)
    font_data: bytes | None = None
    font_file_name: str | None = None


def _project_json(
    project: Mapping[str, Any],
    targets: Sequence[Mapping[str, Any]],
    output_id: str,
) -> dict[str, Any]:
    """`project.json`（`Project.to_output_json()` + 线上导出补的 output 字段）。"""
    return {
        "name": project.get("name") or "",
        "intro": project.get("intro") or "",
        # 线上是 default_role.system_code；本地角色 system_code == "creator"
        "default_role": "creator",
        "allow_apply_type": 0,
        "application_check_type": 0,
        "is_need_check_application": False,
        "create_time": project.get("create_time") or "",
        "edit_time": project.get("edit_time") or "",
        "source_language": project.get("source_language") or "",
        "target_languages": [t["code"] for t in targets],
        "output_id": output_id,
        # 合并包：旧字段「输出语言」只对单目标有意义 → null（读 output_languages）
        "output_language": None,
        "output_languages": [
            {
                "id": t["id"],
                # 线上是 Language ObjectId；本地语言身份 = code（没有 language 表）
                "language_id": t["code"],
                "code": t["code"],
                "name": t["name"],
            }
            for t in targets
        ],
    }


def _errors_txt(
    project: Mapping[str, Any],
    targets: Sequence[Mapping[str, Any]],
    output_id: str,
    errors: Sequence[str],
) -> str:
    """ZIP 内 `errors.txt`（缺图时才有；格式照抄线上合并包分支）。"""
    target_line = "Targets:      " + ", ".join(t["code"] for t in targets)
    return (
        f"Project Name: {project.get('name') or ''}\r\n"
        f"Project ID:   {project.get('pid') or ''}\r\n"
        f"{target_line}\r\n"
        f"Output ID:    {output_id}\r\n"
        "------------------------\r\n"
        + "".join(errors)
    )


def _zip_bytes(entries: Sequence[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buf.getvalue()


def build_export(
    *,
    output_type: int,
    output_id: str,
    project: Mapping[str, Any],
    targets: Sequence[Mapping[str, Any]],
    pages: Sequence[Mapping[str, Any]],
    target_language: str | None = None,
    image_reader: Callable[[str], bytes | None] | None = None,
    typeset_rows: Sequence[Mapping[str, Any]] | None = None,
    font_identities: Sequence[Mapping[str, Any]] | None = None,
) -> ExportResult:
    """生成一次导出的产物（纯内存；不写盘）。

    参数：
    * `project`：`{pid, name, intro, source_language, create_time, edit_time}`
    * `targets`：`[{id, code, name, sort}]`（**已按语言 sort 排序**；合并包按此顺序写 txt）
    * `pages`：`[{fid, name, sources: [{slid, content, x, y, position_type,
      translations: {lang: {content, proofread_content}}}]}]`（按页序）
    * `target_language`：`ONLY_TEXT` 必填（语言 code）
    * `image_reader(fid)`：读原图字节；缺失/异常返回 `None`（ZIP 里记 errors.txt，不中断）
    * `typeset_rows` / `font_identities`（2026-12-24 task-210）：带字体版用；
      不给 → 仍产出带字体版（labels 全为 `{"i": n}`，与线上「无 typeset_font」一致）
    """
    if output_type == OUTPUT_TYPE_ONLY_SOURCE:
        text = project_labelplus(pages, source_content_of)
        fonts_text = project_labelplus_fonts(
            pages,
            source_content_of,
            lang="source",
            typeset_rows=typeset_rows,
            font_identities=font_identities,
            source_only=True,
        )
        file_name = output_download_name(project.get("name") or "", output_type)
        return ExportResult(
            data=text.encode("utf-8"),
            file_name=file_name,
            suffix=".txt",
            font_data=fonts_text.encode("utf-8"),
            font_file_name=font_download_name(file_name),
        )

    if output_type == OUTPUT_TYPE_ONLY_TEXT:
        if not target_language:
            raise ValueError("ONLY_TEXT 导出必须指定 target_language")
        target = next((t for t in targets if t["code"] == target_language), None)
        text = project_labelplus(pages, translation_content_of(target_language))
        fonts_text = project_labelplus_fonts(
            pages,
            translation_content_of(target_language),
            lang=target_language,
            typeset_rows=typeset_rows,
            font_identities=font_identities,
        )
        file_name = output_download_name(
            project.get("name") or "",
            output_type,
            language_name=(target or {}).get("name") or target_language,
        )
        return ExportResult(
            data=text.encode("utf-8"),
            file_name=file_name,
            suffix=".txt",
            font_data=fonts_text.encode("utf-8"),
            font_file_name=font_download_name(file_name),
        )

    if output_type != OUTPUT_TYPE_ALL:
        raise ValueError(f"未知导出类型: {output_type!r}")

    errors: list[str] = []
    image_entries: list[tuple[str, bytes]] = []
    for page in pages:
        fid = str(page["fid"])
        data = image_reader(fid) if image_reader is not None else None
        if data is None:
            errors.append(f"File {page['name']}<{fid}> is not found in local storage.\r\n")
            continue
        image_entries.append((f"images/{page['name']}", data))

    translation_entries: list[tuple[str, bytes]] = []
    for target in targets:
        text = project_labelplus(pages, translation_content_of(target["code"]))
        translation_entries.append((f"translations/{target['code']}.txt", text.encode("utf-8")))
        # 带字体版：translations/<code>.fonts.txt（紧邻标准版；标准版字节不变）
        fonts_text = project_labelplus_fonts(
            pages,
            translation_content_of(target["code"]),
            lang=target["code"],
            typeset_rows=typeset_rows,
            font_identities=font_identities,
        )
        translation_entries.append(
            (f"translations/{target['code']}.fonts.txt", fonts_text.encode("utf-8"))
        )

    project_json = _project_json(project, targets, output_id)
    metadata_entries: list[tuple[str, bytes]] = [
        ("project.json", json.dumps(project_json, ensure_ascii=False, indent=2).encode("utf-8")),
    ]
    if errors:
        metadata_entries.append(
            ("errors.txt", _errors_txt(project, targets, output_id, errors).encode("utf-8"))
        )
    data = _zip_bytes(image_entries + translation_entries + metadata_entries)
    return ExportResult(
        data=data,
        file_name=output_download_name(project.get("name") or "", OUTPUT_TYPE_ALL),
        suffix=".zip",
        errors=errors,
    )
