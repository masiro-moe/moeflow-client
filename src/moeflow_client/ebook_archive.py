"""ZIP 压缩包 / Labelplus TXT 的「新建项目」导入解析（task-263）。

用户需求（2026-12-26）：「增加圆角虚线框可以章节导入 epub 压缩包 txt 和 pdf
（注意压缩包的多语言和原文兼容）」。

本模块只负责**解析**（把文件读成「页 + 章节 + 批注」的暂存 meta），落库复用
`ebook_import.import_selection`（`meta["annotations"]` 由它写 source / translation）。

支持的 ZIP 布局（自动识别，允许整体套一层目录、允许 `__MACOSX` / `.DS_Store` 等杂物）：

1. **MoeFlow 自己的「图片 + 多语言译文」导出 ZIP**（`exporting.build_export`）::

       images/<页名>                    → 页图（按文件名自然序）
       translations/<code>.txt          → 该语言 Labelplus 译文
       translations/<code>.fonts.txt    → 带字体版（同一份 Labelplus + 头部字体块；解析时忽略字体块）
       project.json                     → name / source_language / target_languages

2. **任意「图片 + Labelplus txt」压缩包**：
   * `<语言 code 或语言名>.txt`（可带 `translations/` 前缀）→ 该语言译文；
   * `原文.txt` / `source.txt` / `*- 原文.txt` → **原文**（Labelplus 同一格式，内容进 source.content）；
   * 未标语言的 Labelplus txt → 通用译文（导入时落到所选第一个目标语言，因此只允许单选目标语言）；
   * 图片可在任意目录；`images/` 前缀会被忽略。

3. **只有 Labelplus 文本、没有图片** → 每个 Labelplus 文件行一个「仅文本占位页」
   （sha256 NULL / file_size_kb 0，与 task-203 的 Labelplus 占位项目同口径）：
   之后仍可在项目里导入 EPUB / PDF 合并图片（task-201 的 merge 流程原样可用）。

4. **只有图片** → 按图片导入（无批注）。

章节规则：
* 图片位于 `images/` 之下的一级子目录（或任意一级子目录）→ 每个目录一章（目录名即章名）；
* 其余（平铺在 `images/` 或根目录）→ 单章「正文」；
* 纯文本占位 → 单章「正文」。

编码：TXT 支持 UTF-8（含 BOM）/ UTF-16（BOM）/ GB18030 / Big5；`project.json` 同理。
"""

from __future__ import annotations

import codecs
import json
import math
import posixpath
import re
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .ebook_import import (
    DEFAULT_CHAPTER_TITLE,
    MAX_CHAPTER_TITLE_LEN,
    EbookError,
    _clean_text,
)
from .labelplus import LabelplusFile, LabelplusParseError, parse_labelplus

__all__ = [
    "AUTO_LANGUAGE",
    "TEXT_ROLE_SOURCE",
    "TEXT_ROLE_TRANSLATION",
    "canonical_language_code",
    "default_txt_title",
    "decode_text",
    "is_source_text_name",
    "parse_txt_into_staging",
    "parse_zip_into_staging",
]

#: 「未标注语言的 Labelplus 译文」占位语言 code（只在 meta 内部使用；导入时落到 targets[0]）
AUTO_LANGUAGE = "*"
#: 独立 TXT 的角色：译文（默认）/ 原文（文件名含「原文」等）
TEXT_ROLE_TRANSLATION = "translation"
TEXT_ROLE_SOURCE = "source"

#: 本地可导入/可选的目标语言 canonical code（与 `api/v1views._CANONICAL_CODES` 一致）
_CANONICAL_CODES = ("ja", "zh-CN", "zh-HK", "zh-TW", "en", "ko")

#: `code` / 中文语言名 / 常见别名 → canonical code（统一小写、下划线→连字符后查表）
_LANG_ALIASES: dict[str, str] = {
    # 日语
    "ja": "ja",
    "ja-jp": "ja",
    "jp": "ja",
    "日语": "ja",
    "日文": "ja",
    "日本語": "ja",
    "japanese": "ja",
    # 中文（简体）
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "zh-hans": "zh-CN",
    "zh-hans-cn": "zh-CN",
    "zh-sg": "zh-CN",
    "zh-chs": "zh-CN",
    "简体中文": "zh-CN",
    "中文（简体）": "zh-CN",
    "中文(简体)": "zh-CN",
    "中文简体": "zh-CN",
    "简体": "zh-CN",
    # 中文（繁体）
    "zh-tw": "zh-TW",
    "zh-hant": "zh-TW",
    "zh-hant-tw": "zh-TW",
    "zh-cht": "zh-TW",
    "繁体中文": "zh-TW",
    "繁體中文": "zh-TW",
    "中文（繁体）": "zh-TW",
    "中文(繁体)": "zh-TW",
    "中文繁體": "zh-TW",
    "中文繁体": "zh-TW",
    "繁体": "zh-TW",
    "繁體": "zh-TW",
    # 中文（香港）
    "zh-hk": "zh-HK",
    "zh-hant-hk": "zh-HK",
    "zh-mo": "zh-HK",
    "zh-hant-mo": "zh-HK",
    "中文（香港）": "zh-HK",
    "中文(香港)": "zh-HK",
    "香港中文": "zh-HK",
    # 英语
    "en": "en",
    "en-us": "en",
    "en-gb": "en",
    "英语": "en",
    "英文": "en",
    "english": "en",
    # 韩语
    "ko": "ko",
    "ko-kr": "ko",
    "韩语": "ko",
    "韩文": "ko",
    "韓語": "ko",
    "korean": "ko",
}
#: 归一后的别名表（小写；下划线先换连字符；全角括号换半角）
_LANG_ALIASES_LOWER: dict[str, str] = {}
for _alias, _code in _LANG_ALIASES.items():
    _norm = _alias.strip().lower().replace("_", "-").replace("（", "(").replace("）", ")")
    _LANG_ALIASES_LOWER[_norm] = _code

_IMAGE_EXTS = frozenset(
    {".png", ".jpg", ".jpeg", ".jpe", ".jfif", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
)

#: 解压后总大小上限（防 zip 炸弹；上传本身最多 500 MB → 解压放宽到 4 倍且至少 256 MB）
_ZIP_BOMB_BYTES = 256 * 1024 * 1024
_ZIP_MAX_ENTRIES = 20000


# ---------------------------------------------------------------------------
# 文本 / 语言小工具
# ---------------------------------------------------------------------------
def decode_text(data: bytes) -> str:
    """TXT / JSON 字节 → 文本：UTF-8(BOM) → UTF-16(BOM) → GB18030 → Big5 → UTF-8 容错。"""
    if data.startswith(codecs.BOM_UTF8):
        return data.decode("utf-8-sig", errors="replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for encoding in ("gb18030", "big5"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _norm_lang_token(value: str) -> str:
    return (
        str(value or "")
        .strip()
        .lower()
        .replace("_", "-")
        .replace("（", "(")
        .replace("）", ")")
    )


def canonical_language_code(raw: str | None) -> str | None:
    """`zh-cn` / `zh-Hans` / `中文（简体）` / `Japanese` 等 → canonical code；认不出 → None。"""
    text = _norm_lang_token(raw or "")
    if not text:
        return None
    if text in _LANG_ALIASES_LOWER:
        return _LANG_ALIASES_LOWER[text]
    # `zh-CN - 简体中文` / `zh-CN.译文` 之类：按空白 / 点切第一段再查
    for token in re.split(r"[\s.]+", text):
        if token in _LANG_ALIASES_LOWER:
            return _LANG_ALIASES_LOWER[token]
    # `zh-CN-简体` 之类：尝试语言 code 前缀
    match = re.match(r"^([a-z]{2,3}(?:-[a-z0-9]{2,8})?)", text)
    if match:
        prefix = match.group(1)
        if prefix in _LANG_ALIASES_LOWER:
            return _LANG_ALIASES_LOWER[prefix]
    return None


def is_source_text_name(name: str | None) -> bool:
    """文件名是否表示「原文」（Labelplus 原文导出 / `原文.txt` / `source.txt` 等）。"""
    base = posixpath.basename(str(name or "").replace("\\", "/")).strip().lower()
    if not base:
        return False
    for suffix in (".fonts.txt", ".txt"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    if "原文" in base:
        return True
    return base in {"source", "origin", "original"} or base.endswith(
        (
            "- source",
            "-source",
            "_source",
            ".source",
            " source",
            "- original",
            "-original",
            "_original",
            ".original",
            " original",
        )
    )


#: TXT 默认项目名：去掉导出文件名末尾的「 - 原文 / - 中文（简体）/ - 简体中文」等后缀
_TXT_TITLE_SUFFIX_RE = re.compile(
    r"\s*[-–—_]\s*(?:原文|译文|source|translation|简体中文|繁体中文|繁體中文|"
    r"中文[（(][^）)]*[）)]|日本語|日语|日文|英语|英文|韩语|韩文|Korean|Japanese|English|"
    r"zh-(?:cn|tw|hk)|ja|en|ko)\s*$",
    re.IGNORECASE,
)


def default_txt_title(filename: str) -> str:
    """独立 TXT 的默认项目名：文件名 stem 去掉「 - 原文 / - 中文（简体）」等后缀。"""
    title = Path(str(filename or "")).stem.strip()
    for _ in range(3):
        stripped = _TXT_TITLE_SUFFIX_RE.sub("", title).strip()
        if stripped == title or not stripped:
            break
        title = stripped
    return title or Path(str(filename or "")).stem.strip()


def _natural_key(text: str) -> list[Any]:
    """自然排序键：`p2` < `p10`；数字段按整数比较。"""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text.lower())]


def _basename(path: str) -> str:
    return posixpath.basename(str(path or "").replace("\\", "/"))


def _stem(name: str) -> str:
    base = _basename(name)
    dot = base.rfind(".")
    return base[:dot] if dot > 0 else base


def _pages_size_kb(pages: Sequence[dict[str, Any]]) -> int:
    """逐页 `ceil(bytes/1024)` 求和（占位页 0 字节 → 0 KB）。"""
    total = 0
    for page in pages:
        size = int(page.get("size") or 0)
        total += math.ceil(size / 1024) if size > 0 else 0
    return total


def _chapter(
    index: int,
    title: str,
    start: int,
    end: int,
    pages: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """与 `ebook_import._parse_epub` 同形的章节记录（`bytes`=页图字节和；`sizeKb`=逐页 ceil 和）。"""
    chunk = pages[start : end + 1]
    return {
        "index": index,
        "title": _clean_text(title, limit=MAX_CHAPTER_TITLE_LEN) or DEFAULT_CHAPTER_TITLE,
        "startPage": start,
        "endPage": end,
        "pageCount": end - start + 1,
        "bytes": sum(int(page.get("size") or 0) for page in chunk),
        "sizeKb": _pages_size_kb(chunk),
    }


def _dedupe_page_name(name: str, used: set[str]) -> str:
    """占位页名字去重（`file` 表 `(pid,parent_fid,name)` 唯一）。"""
    candidate = _clean_text(name) or "未命名页"
    if candidate not in used:
        used.add(candidate)
        return candidate
    index = 2
    while f"{candidate} ({index})" in used:
        index += 1
    candidate = f"{candidate} ({index})"
    used.add(candidate)
    return candidate


# ---------------------------------------------------------------------------
# Labelplus → 页面 / 批注
# ---------------------------------------------------------------------------
def _match_files_to_pages(
    pages: Sequence[dict[str, Any]],
    files: Sequence[LabelplusFile],
) -> list[int | None]:
    """Labelplus 文件行 → 页下标：先按 basename / 去扩展名匹配，再按顺序兜底。

    * 匹配 key 用页的 `source`（ZIP 内原始路径）优先，其次页 `name`；
    * 名字匹配不上的文件：如果「未匹配文件数 == 未用页数」→ 按顺序一一对应
      （兼容改名后的 Labelplus 包）；否则返回 None（调用方记 warning 并忽略）。
    """
    name_index: dict[str, list[int]] = {}
    stem_index: dict[str, list[int]] = {}
    for index, page in enumerate(pages):
        base = _basename(str(page.get("source") or page.get("name") or "")).lower()
        if not base:
            continue
        name_index.setdefault(base, []).append(index)
        stem_index.setdefault(_stem(base).lower(), []).append(index)

    used: set[int] = set()
    matched: list[int | None] = []
    for item in files:
        base = _basename(item.file_name).lower()
        stem = _stem(base).lower()
        chosen: int | None = None
        for index in name_index.get(base, []):
            if index not in used:
                chosen = index
                break
        if chosen is None:
            for index in stem_index.get(stem, []):
                if index not in used:
                    chosen = index
                    break
        matched.append(chosen)
        if chosen is not None:
            used.add(chosen)

    unmatched = [i for i, value in enumerate(matched) if value is None]
    unused = [index for index in range(len(pages)) if index not in used]
    if unmatched and len(unmatched) == len(unused):
        for file_index, page_index in zip(unmatched, unused):
            matched[file_index] = page_index
            used.add(page_index)
    return matched


def _build_annotations(
    pages: Sequence[dict[str, Any]],
    translations_by_lang: dict[str, list[LabelplusFile]],
    source_files: Sequence[LabelplusFile],
    warnings: list[str],
) -> list[dict[str, Any] | None]:
    """把多语言 Labelplus 批注合并成「每页一组 labels（x / y / positionType / source / translations）」。

    * 各语言按文件行分别匹配到同一页；标签按**下标**对齐（同一份导出每框一一对应）；
    * 某一语言多出 / 少几个框时：以最长列表为准，缺的框该语言就没有译文；
    * 原文（`source_files`）内容写进 `label.source`；
    * 没有批注的页 → None。
    """
    page_translations: dict[int, dict[str, list[Any]]] = {}
    for lang, files in translations_by_lang.items():
        matches = _match_files_to_pages(pages, files)
        for item, page_index in zip(files, matches):
            if page_index is None:
                warnings.append(f"已忽略无法对应页面的译文文件行「{item.file_name}」")
                continue
            page_translations.setdefault(page_index, {})[lang] = list(item.labels)

    page_sources: dict[int, list[Any]] = {}
    if source_files:
        matches = _match_files_to_pages(pages, source_files)
        for item, page_index in zip(source_files, matches):
            if page_index is None:
                warnings.append(f"已忽略无法对应页面的原文文件行「{item.file_name}」")
                continue
            page_sources[page_index] = list(item.labels)

    annotations: list[dict[str, Any] | None] = []
    for index in range(len(pages)):
        langs = page_translations.get(index) or {}
        src_labels = page_sources.get(index) or []
        if not langs and not src_labels:
            annotations.append(None)
            continue
        lists: list[list[Any]] = list(langs.values()) + ([src_labels] if src_labels else [])
        count = max(len(items) for items in lists)
        labels: list[dict[str, Any]] = []
        for position in range(count):
            base = next((items[position] for items in lists if position < len(items)), None)
            if base is None:  # pragma: no cover - count 保证至少有一个
                continue
            translations: dict[str, str] = {}
            for lang, items in langs.items():
                if position < len(items):
                    content = items[position].translation
                    if content != "":
                        translations[lang] = content
            source_text = ""
            if position < len(src_labels):
                source_text = src_labels[position].translation
            labels.append(
                {
                    "x": float(base.x),
                    "y": float(base.y),
                    "positionType": int(base.position_type),
                    "source": source_text,
                    "translations": translations,
                }
            )
        annotations.append({"labels": labels} if labels else None)
    return annotations


def _annotation_stats(
    annotations: Sequence[dict[str, Any] | None],
) -> tuple[int, int, list[str]]:
    """→ (标签数, 有原文的标签数, 出现过的译文语言 code 列表)。"""
    label_count = 0
    source_count = 0
    languages: list[str] = []
    for item in annotations:
        if not item:
            continue
        for label in item.get("labels") or []:
            label_count += 1
            if str(label.get("source") or "").strip() != "":
                source_count += 1
            for lang in label.get("translations") or {}:
                if lang not in languages:
                    languages.append(lang)
    return label_count, source_count, languages


# ---------------------------------------------------------------------------
# 独立 Labelplus TXT
# ---------------------------------------------------------------------------
def parse_txt_into_staging(
    source_path: Path,
    staging_dir: Path,
    filename: str,
) -> dict[str, Any]:
    """Labelplus TXT → 仅文本占位页（`placeholder=True`；译文-first 或 原文）。

    * 文件名含「原文」/ `source` 等 → 原文 TXT（内容进 `source.content`，不写译文）；
    * 其余按 Labelplus 译文 TXT 处理 → 译文写进 `AUTO_LANGUAGE`（导入时落到唯一目标语言）；
    * 每个 Labelplus 文件行 → 一个占位页（页名 = 文件行里的文件名）；单章「正文」。
    """
    try:
        text = decode_text(Path(source_path).read_bytes())
    except OSError as exc:  # pragma: no cover - 上传阶段已落盘
        raise EbookError(400, "EBOOK_PARSE_FAILED", f"读取 TXT 失败：{exc}") from exc
    try:
        files = parse_labelplus(text)
    except LabelplusParseError as exc:
        raise EbookError(400, "EBOOK_PARSE_FAILED", f"解析 TXT 失败：{exc}") from exc

    role = TEXT_ROLE_SOURCE if is_source_text_name(filename) else TEXT_ROLE_TRANSLATION
    used_names: set[str] = set()
    pages: list[dict[str, Any]] = []
    annotations: list[dict[str, Any] | None] = []
    for item in files:
        page_name = _dedupe_page_name(_basename(item.file_name), used_names)
        pages.append(
            {
                "name": page_name,
                "size": 0,
                "ext": "none",
                "source": page_name,
                "placeholder": True,
            }
        )
        labels: list[dict[str, Any]] = []
        for label in item.labels:
            if role == TEXT_ROLE_SOURCE:
                labels.append(
                    {
                        "x": float(label.x),
                        "y": float(label.y),
                        "positionType": int(label.position_type),
                        "source": label.translation,
                        "translations": {},
                    }
                )
            else:
                labels.append(
                    {
                        "x": float(label.x),
                        "y": float(label.y),
                        "positionType": int(label.position_type),
                        "source": "",
                        "translations": {AUTO_LANGUAGE: label.translation},
                    }
                )
        annotations.append({"labels": labels})

    label_count, source_count, _ = _annotation_stats(annotations)
    chapters = [_chapter(0, DEFAULT_CHAPTER_TITLE, 0, len(pages) - 1, pages)]
    return {
        "title": default_txt_title(filename),
        "author": "",
        "language": "",
        "pages": pages,
        "chapters": chapters,
        "annotations": annotations,
        "translationLanguages": [],
        "textRole": role,
        "autoTranslation": role == TEXT_ROLE_TRANSLATION,
        "labelCount": label_count,
        "sourceTextCount": source_count,
        "warnings": [],
    }


# ---------------------------------------------------------------------------
# ZIP 压缩包
# ---------------------------------------------------------------------------
def _common_root(names: Sequence[str]) -> str:
    """若所有条目都在同一个顶级目录下 → 返回 `dir/`；否则 ''。"""
    if not names:
        return ""
    parts = [name.split("/") for name in names]
    if any(len(part) < 2 for part in parts):
        return ""
    root = parts[0][0]
    if all(part[0] == root for part in parts):
        return root + "/"
    return ""


def _strip_images_prefix(path: str) -> str:
    """`images/P01.png` → `P01.png`（大小写不敏感；其它目录原样）。"""
    lowered = path.lower()
    if lowered.startswith("images/"):
        return path[len("images/") :]
    return path


def _classify_text_entry(rel_path: str, declared_targets: Sequence[str]) -> tuple[str, str | None, bool]:
    """ZIP 内 .txt → `(kind: translation|source|generic, language code|None, is_fonts)`。"""
    base = _basename(rel_path)
    lowered = base.lower()
    is_fonts = lowered.endswith(".fonts.txt")
    stem = base[: -len(".fonts.txt")] if is_fonts else base[:-4] if lowered.endswith(".txt") else base

    # 1) 语言 code / 中文语言名（`zh-CN.txt`、`中文（简体）.txt`、`zh-CN - 简体.txt`）
    declared = {str(code).lower(): str(code) for code in declared_targets}
    lang = declared.get(stem.strip().lower())
    if lang is None:
        lang = declared.get(stem.strip().split(" ")[0].lower()) if " " in stem.strip() else None
    if lang is None:
        lang = canonical_language_code(stem)
    if lang is not None:
        return "translation", lang, is_fonts

    # 2) 原文：`原文.txt` / `source.txt` / `项目 - 原文.txt`
    if is_source_text_name(base):
        return "source", None, is_fonts

    # 3) 未标语言的 Labelplus → 通用译文
    return "generic", None, is_fonts


def parse_zip_into_staging(
    source_path: Path,
    staging_dir: Path,
    filename: str,
) -> dict[str, Any]:
    """ZIP 压缩包 → 页图（落 `staging/pages/`）+ 章节 + 多语言 / 原文批注。"""
    staging_dir = Path(staging_dir)
    warnings: list[str] = []
    try:
        archive = zipfile.ZipFile(str(source_path))
    except (zipfile.BadZipFile, OSError) as exc:
        raise EbookError(400, "EBOOK_PARSE_FAILED", f"压缩包解析失败：不是有效的 ZIP 文件（{exc}）") from exc

    with archive:
        infos = [info for info in archive.infolist() if not info.is_dir()]
        if len(infos) > _ZIP_MAX_ENTRIES:
            raise EbookError(
                400,
                "EBOOK_PARSE_FAILED",
                f"压缩包内文件过多（{len(infos)} 个，上限 {_ZIP_MAX_ENTRIES} 个），请精简后再导入",
            )
        total_uncompressed = sum(max(0, int(info.file_size or 0)) for info in infos)
        if total_uncompressed > _ZIP_BOMB_BYTES:
            raise EbookError(
                413,
                "EBOOK_TOO_LARGE",
                f"压缩包解压后过大（{total_uncompressed / (1024 * 1024):.1f} MB，"
                f"上限 {_ZIP_BOMB_BYTES // (1024 * 1024)} MB）",
                limit=_ZIP_BOMB_BYTES,
                size=total_uncompressed,
            )

        entries: list[tuple[str, zipfile.ZipInfo]] = []
        for info in infos:
            name = info.filename.replace("\\", "/")
            base = _basename(name)
            if not base or name.startswith("__MACOSX/") or "/__MACOSX/" in name:
                continue
            if base.startswith("._") or base in {".DS_Store", "Thumbs.db", "desktop.ini"}:
                continue
            entries.append((name, info))
        if not entries:
            raise EbookError(400, "EBOOK_PARSE_FAILED", "压缩包是空的，没有可导入的图片或文本")
        root = _common_root([name for name, _ in entries])
        entries = [(name[len(root) :], info) for name, info in entries]

        # --- project.json（可选的元数据；来自 MoeFlow 导出包） ---
        project: dict[str, Any] = {}
        project_info = next((info for name, info in entries if name.lower() == "project.json"), None)
        if project_info is not None:
            try:
                loaded = json.loads(decode_text(archive.read(project_info)))
                if isinstance(loaded, dict):
                    project = loaded
            except Exception:  # noqa: BLE001 - 坏 project.json 不阻塞导入
                warnings.append("project.json 解析失败，已忽略（仍按包内文件导入）")

        declared_targets: list[str] = []
        for raw in project.get("target_languages") or []:
            code = canonical_language_code(str(raw)) or str(raw).strip()
            if code and code not in declared_targets:
                declared_targets.append(code)

        # --- 图片 ---
        image_entries = [
            (name, info)
            for name, info in entries
            if posixpath.splitext(name)[1].lower() in _IMAGE_EXTS
        ]
        image_entries.sort(key=lambda item: _natural_key(_strip_images_prefix(item[0])))

        # --- 文本（多语言译文 / 原文 / 通用） ---
        parsed_translations: dict[str, tuple[bool, list[LabelplusFile]]] = {}
        generic_files: list[tuple[bool, str, list[LabelplusFile]]] = []
        source_files: list[LabelplusFile] = []

        for name, info in entries:
            if not name.lower().endswith(".txt"):
                continue
            if _basename(name).startswith("."):
                continue
            try:
                text = decode_text(archive.read(info))
                files = parse_labelplus(text)
            except LabelplusParseError as exc:
                warnings.append(f"已忽略非 Labelplus 文本「{_basename(name)}」：{exc}")
                continue
            except Exception as exc:  # noqa: BLE001 - 单文件读失败不影响整包
                warnings.append(f"已忽略无法读取的文本「{_basename(name)}」：{exc}")
                continue
            kind, lang, is_fonts = _classify_text_entry(name, declared_targets)
            if kind == "source":
                source_files.extend(files)
            elif kind == "translation" and lang is not None:
                existing = parsed_translations.get(lang)
                if existing is None or (existing[0] and not is_fonts):
                    parsed_translations[lang] = (is_fonts, files)
            else:
                generic_files.append((is_fonts, _basename(name), files))

        translations_by_lang: dict[str, list[LabelplusFile]] = {
            lang: files for lang, (_is_fonts, files) in parsed_translations.items()
        }
        # 通用译文（未标语言）：project.json 里声明的目标语言按顺序兜底；否则留 AUTO（只允许单目标）
        for is_fonts, base_name, files in sorted(generic_files, key=lambda item: _natural_key(item[1])):
            target = next((code for code in declared_targets if code not in translations_by_lang), None)
            if target is not None:
                translations_by_lang[target] = files
            else:
                translations_by_lang.setdefault(AUTO_LANGUAGE, []).extend(files)

        pages: list[dict[str, Any]] = []
        chapters: list[dict[str, Any]] = []
        staging_pages = staging_dir / "pages"
        staging_pages.mkdir(parents=True, exist_ok=True)

        if image_entries:
            # 章：`images/` 之下的一级子目录（任意一级子目录）→ 一章；平铺 → 单章「正文」
            groups: list[tuple[str, list[tuple[str, zipfile.ZipInfo]]]] = []
            group_index: dict[str, int] = {}
            for rel, info in image_entries:
                inner = _strip_images_prefix(rel)
                parts = inner.split("/")
                if len(parts) > 1 and parts[0]:
                    key = parts[0]
                    title = _clean_text(key, limit=MAX_CHAPTER_TITLE_LEN) or DEFAULT_CHAPTER_TITLE
                else:
                    key = "\x00root"
                    title = DEFAULT_CHAPTER_TITLE
                if key not in group_index:
                    group_index[key] = len(groups)
                    groups.append((title, []))
                groups[group_index[key]][1].append((rel, info))

            for chapter_index, (title, items) in enumerate(groups):
                start = len(pages)
                for rel, info in items:
                    ext = posixpath.splitext(rel)[1].lower().lstrip(".")
                    page_name = f"{len(pages) + 1:04d}.{ext}"
                    try:
                        data = archive.read(info)
                    except Exception as exc:
                        raise EbookError(
                            400,
                            "EBOOK_PARSE_FAILED",
                            f"读取压缩包内图片失败「{_basename(rel)}」：{exc}",
                        ) from exc
                    if not data:
                        warnings.append(f"已忽略空图片「{_basename(rel)}」")
                        continue
                    (staging_pages / page_name).write_bytes(data)
                    pages.append(
                        {
                            "name": page_name,
                            "size": len(data),
                            "ext": ext,
                            "source": rel,
                            "placeholder": False,
                        }
                    )
                if len(pages) > start:
                    chapters.append(_chapter(chapter_index, title, start, len(pages) - 1, pages))
                else:
                    # 该组图片都是空文件 → 跳过空章
                    groups[chapter_index] = (title, [])
            # 章 index 连续化
            for index, chapter in enumerate(chapters):
                chapter["index"] = index
            annotations = _build_annotations(pages, translations_by_lang, source_files, warnings)
        else:
            # 纯文本包：每个 Labelplus 文件行 → 一个占位页（译文 / 原文），名字按各语言并集
            ordered_names: list[str] = []
            seen_names: set[str] = set()

            def _collect(files: Sequence[LabelplusFile]) -> None:
                for item in files:
                    base = _basename(item.file_name)
                    if base and base not in seen_names:
                        seen_names.add(base)
                        ordered_names.append(base)

            for files in translations_by_lang.values():
                _collect(files)
            _collect(source_files)
            if not ordered_names:
                detail = "；".join(warnings[:3])
                raise EbookError(
                    400,
                    "EBOOK_PARSE_FAILED",
                    "压缩包内没有找到可导入的图片或 Labelplus 文本"
                    + (f"（{detail}）" if detail else ""),
                )
            used_names: set[str] = set()
            for raw_name in ordered_names:
                pages.append(
                    {
                        "name": _dedupe_page_name(raw_name, used_names),
                        "size": 0,
                        "ext": "none",
                        "source": raw_name,
                        "placeholder": True,
                    }
                )
            annotations = _build_annotations(pages, translations_by_lang, source_files, warnings)
            chapters = [_chapter(0, DEFAULT_CHAPTER_TITLE, 0, len(pages) - 1, pages)]

        if not pages:
            raise EbookError(400, "EBOOK_PARSE_FAILED", "压缩包内没有找到可导入的图片页")

        label_count, source_count, _ = _annotation_stats(annotations)
        translation_languages = [lang for lang in translations_by_lang if lang != AUTO_LANGUAGE]
        auto_translation = AUTO_LANGUAGE in translations_by_lang or any(
            AUTO_LANGUAGE in (label.get("translations") or {})
            for item in annotations
            if item
            for label in item.get("labels") or []
        )

        suggested: list[str] = []
        for code in declared_targets:
            if code not in suggested:
                suggested.append(code)
        for code in translation_languages:
            if code not in suggested:
                suggested.append(code)

        return {
            "title": _clean_text(str(project.get("name") or "")) or Path(filename).stem,
            "author": _clean_text(str(project.get("author") or "")),
            "language": _clean_text(str(project.get("source_language") or "")),
            "pages": pages,
            "chapters": chapters,
            "annotations": annotations,
            "translationLanguages": translation_languages,
            "textRole": None,
            "autoTranslation": auto_translation,
            "labelCount": label_count,
            "sourceTextCount": source_count,
            "warnings": warnings,
            "suggestedTargetLanguages": suggested,
        }
