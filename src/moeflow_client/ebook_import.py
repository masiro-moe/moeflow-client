"""EPUB / PDF 电子书解析 + 按章节导入（客户端本地工作区）。

用户需求（2026-12-24）：「双端：制作 epub pdf 导入并新建项目功能。并按照文件中已有
章节同步创建章节。并根据章节单选、多选或全选导入。」

流程（与网页版 `/v1/teams/{teamID}/ebooks/...` 同构，客户端根 = `/local/v1`）：

1. `inspect`：上传 `.epub` / `.pdf` → 解析成「页图 + 章节」→ 暂存到
   `<data_dir>/ebooks_tmp/<32hex>/`（`pages/0001.jpg`… + `meta.json`；TTL 2h）。
   返回 token、书名/作者/语言、页数、字节数、章节（0 基闭区间）。
2. `:import`：按 `chapterIndexes`（单选 / 多选 / 全选）→ 新建本地项目 →
   逐页走**现有** `import_image`（内容寻址落盘 + file/image_object + 本地限额）→
   写入 `chapter` 表（type=AUTO、seq=1..n、custom_name=章标题、start_file=章第一页）。
3. `DELETE`：清理临时目录。

解析口径（与 ebook-web / task-189 对齐）：

* **EPUB**（stdlib zipfile + xml）：OPF spine 顺序逐项找图片（`img/@src` 或
  `svg image/@xlink:href`）→ 一页一张图；nav.xhtml（`epub:type=toc`）优先、
  否则 toc.ncx → href 映射到 spine 位置 → 章节范围 `[本章, 下一章)`。
* **PDF**（PyMuPDF）：逐页渲染 JPEG（长边约 1600px、quality 80，与 ebook-web 同参数）；章节 = outline
  的**顶级**条目（level 1）。
* 无 TOC → 单章「正文」；首个锚点 > 0 的空白页并入首章（startPage=0）；
  重复锚点只保留第一条（按页序）；标题截断 80 字符。
* 全无有效图片 / 坏文件 → 400 `EBOOK_PARSE_FAILED` 中文 message。
* `totalBytes` = **页图字节和**（限额口径）；`sourceBytes` = 上传的原始文件字节。
* 限额：**沿用本地** `limits.py`（`config.toml [limits]`，默认 1000 页 / 2048 MB，
  用户可调；本地不设独立平均上限）。超限 → `EbookError`（422
  `LOCAL_LIMIT_PAGES` / `LOCAL_LIMIT_SIZE`，带 limit/current/adding/expected/
  exceeded/unit），与现有本地图片上传同一口径、同一套错误码。

task-201（project-scoped 后续：有图 gate + Labelplus 译文占位合并，与 ebook-web v3 对齐）：

* **gate**：项目已有真实图片（`sha256 IS NOT NULL` 或 `file_size_kb > 0`）→ 422
  `EBOOK_PROJECT_HAS_IMAGES`（「当前项目已有图片，不能使用 EPUB / PDF 导入」）；仅空项目或
  **Labelplus 译文占位**（`sha256 NULL / file_size_kb 0 / width,height,content_type NULL`）可导入。
* **projectContext**（project inspect 才有）：`{hasImages, translationCount, translationFiles[],
  pageSources[], pageSizeKb[]}`；pages 的 `source` 在解析时记录（EPUB zip 内路径 / PDF `pdf:N`）。
* **merge**（项目有占位时）：`merge.matchMode`=`name`（**key 外层**：每页先按 `stem(basename(source))`
  找第一个未用译文，未命中再按 `str(i+1)`；译文 `stem(name)` 小写相等 / 同为纯数字且数值相等；
  页序贪心一对一）或 `order`（页 i ↔ 译文 i）；
  `unmatchedPages`=`import`（默认）/`skip`。匹配页**回填原占位**（保留 fid/name/page_rank/
  sources/translations，不新建重复 file）；未匹配且 import 的页续编新 file；章只为有导入页的
  选中章建、`seq` 接续现有最大 AUTO；0 可导页 → 422 `EBOOK_NOTHING_TO_IMPORT`（token 保留）。
  合并限额：页数只加新页（`current` 含占位）、大小含全部导入页（回填页也计）；失败回滚本次
  新建 + **占位还原**（sha/size/宽高/content_type/updated_at/dirty 回旧值，译文/source 不动）。

task-263（2026-12-26：新建项目空白页虚线框导入 ZIP 压缩包 / Labelplus TXT）：

* `kind_from_filename` 新增 `.zip` → `zip`、`.txt` → `txt`；解析在 `ebook_archive.py`；
* `meta["annotations"]`（仅 zip/txt）：逐页 `{labels:[{x,y,positionType,source,translations}]}` →
  `import_selection` 写 source（原文）/ translation（选中目标语言；`*` = 未标语言译文落到首个目标
  语言）；没有图片的页 `placeholder=True` → 写 `sha256 NULL / file_size_kb 0` 占位 file；
* 纯文本占位导入**不建 chapter**（同 task-203；之后 EPUB/PDF merge 仍按电子书章节建章）；
* `_page_size_kb`：占位页（0 字节）不计 1 KB；真实页仍 `ceil(bytes/1024)`（限额口径不变）。
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import re
import secrets
import shutil
import time
import zipfile
from pathlib import Path
from typing import Any, Sequence
from xml.etree import ElementTree as ET

from .db import Database, now_ms
from .ids import (
    PREFIX_CHAPTER,
    PREFIX_FILE,
    PREFIX_PROJECT,
    PREFIX_SOURCE,
    PREFIX_TRANSLATION,
    new_id,
)
from .importing import STATUS_ADDED, import_image
from .limits import LocalLimits, load_limits
from .models import FILE_TYPE_IMAGE, build_sort_name
from .storage import (
    ImageDecodeError,
    ImageTooLargeError,
    StorageManager,
    file_size_kb,
    inspect_image_bytes,
)

__all__ = [
    "DEFAULT_CHAPTER_TITLE",
    "EBOOK_TOKEN_TTL_MS",
    "EBOOK_TMP_DIR",
    "MAX_CHAPTER_TITLE_LEN",
    "MAX_DEFAULT_PROJECT_NAME_LEN",
    "MAX_EBOOK_UPLOAD_BYTES",
    "MERGE_SUCCESS_MESSAGE",
    "NOTHING_TO_IMPORT_CODE",
    "NOTHING_TO_IMPORT_MESSAGE",
    "PROJECT_HAS_IMAGES_CODE",
    "PROJECT_HAS_IMAGES_MESSAGE",
    "EbookError",
    "begin_staging",
    "build_project_context",
    "check_merge_limits",
    "check_selection_limits",
    "cleanup_expired",
    "cleanup_staged",
    "ensure_project_allows_ebook_import",
    "ensure_token_scope",
    "import_selection",
    "import_selection_into_project",
    "import_selection_into_project_merge",
    "kind_from_filename",
    "load_staged_meta",
    "match_pages_for_merge",
    "normalize_chapter_indexes",
    "normalize_merge_options",
    "parse_into_staging",
    "peek_staged_meta",
    "plan_merge_selection",
    "project_has_real_images",
    "project_image_rows",
    "project_translation_files",
    "selected_chapters",
    "selection_page_indexes",
]

logger = logging.getLogger("moeflow_client.ebooks")

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
#: 临时电子书暂存目录（相对 `<data_dir>`）
EBOOK_TMP_DIR = "ebooks_tmp"
#: token 有效期（毫秒）：2 小时（与 ebook-web 对齐）
EBOOK_TOKEN_TTL_MS = 2 * 60 * 60 * 1000
#: token 形态：32 位小写 hex（路径参数安全）
EBOOK_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
#: 单次上传上限（原始电子书文件，默认 500 MB；可用环境变量覆盖）
MAX_EBOOK_UPLOAD_BYTES = max(1, int(os.environ.get("MOEFLOW_MAX_EBOOK_MB", "500"))) * 1024 * 1024
#: 章节标题 / 默认项目名的截断长度（与 ebook-web 对齐）
MAX_CHAPTER_TITLE_LEN = 80
MAX_DEFAULT_PROJECT_NAME_LEN = 40
#: 没有 TOC 时的单章标题
DEFAULT_CHAPTER_TITLE = "正文"
#: PDF 渲染参数：长边像素上限 / JPEG quality —— **与 ebook-web 完全同口径**
#: （`PDF_MAX_EDGE=1600 / PDF_MAX_ZOOM=2.0 / PDF_JPEG_QUALITY=80`，无 zoom 下限）：
#: 同一 PDF 在双端渲染出的页图字节一致（UI 预检数字/章节字节可对齐；平均页图远低于 1.5MB）。
PDF_RENDER_MAX_LONG_SIDE = 1600.0
PDF_RENDER_MAX_ZOOM = 2.0
PDF_RENDER_JPEG_QUALITY = 80
#: 可导入文件扩展名 → kind（task-263 新增 ZIP 压缩包 / Labelplus TXT）
_SUFFIX_KIND = {".epub": "epub", ".pdf": "pdf", ".zip": "zip", ".txt": "txt"}
#: 「未标注语言的 Labelplus 译文」占位语言 code（`ebook_archive` 同值；meta 内使用）
ANNOTATION_AUTO_LANGUAGE = "*"


class EbookError(Exception):
    """电子书导入的可预期错误（API 层统一转 `ApiError` 信封）。"""

    def __init__(self, status_code: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = code
        self.message = message
        self.extra = extra


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _clean_text(value: Any, *, limit: int | None = None) -> str:
    """压缩 ASCII 空白 / 换行（保留日文全角空格），可选截断。"""
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    text = re.sub(r"[\t\r\n ]+", " ", text).strip()
    if limit is not None:
        text = text[:limit].strip()
    return text


def _kb_text(kb: int) -> str:
    if kb >= 1024:
        return f"{kb} KB（{kb / 1024:.1f} MB）"
    return f"{kb} KB"


def _page_size_kb(page: dict[str, Any]) -> int:
    """页的 file_size_kb 口径大小：真实图片 = ceil(bytes/1024)（最小 1）；占位页（0 字节）= 0。

    task-263：ZIP / TXT 的「仅文本占位页」`size=0` 不应按 `file_size_kb(0)=1` 计 1 KB；
    真实图片页仍与 `storage.file_size_kb` 完全一致（既有行为不变）。
    """
    try:
        size = int(page.get("size") or 0)
    except (TypeError, ValueError):  # pragma: no cover - 脏 meta
        return 0
    return file_size_kb(size) if size > 0 else 0


def kind_from_filename(filename: str) -> str:
    """按扩展名判定 kind；不支持的扩展名 → 400 `EBOOK_TYPE_UNSUPPORTED`。"""
    suffix = Path(filename or "").suffix.lower()
    kind = _SUFFIX_KIND.get(suffix)
    if kind is None:
        raise EbookError(
            400,
            "EBOOK_TYPE_UNSUPPORTED",
            f"仅支持 EPUB（.epub）、PDF（.pdf）、压缩包（.zip）或 Labelplus 文本（.txt），收到 {filename!r}",
            filename=filename,
        )
    return kind


# ---------------------------------------------------------------------------
# 暂存（token 目录）
# ---------------------------------------------------------------------------
def ebooks_root(data_dir: str | Path) -> Path:
    return Path(data_dir) / EBOOK_TMP_DIR


def new_token() -> str:
    return secrets.token_hex(16)


def _token_dir(data_dir: str | Path, token: str) -> Path:
    if not isinstance(token, str) or not EBOOK_TOKEN_RE.fullmatch(token):
        raise EbookError(404, "EBOOK_NOT_FOUND", "电子书临时文件不存在或已过期，请重新上传", token=token)
    return ebooks_root(data_dir) / token


def _force_rmtree(path: Path, *, attempts: int = 5) -> None:
    """尽力删除目录：Windows 上文件句柄可能延迟释放 → 短暂重试（不抛异常）。"""
    for attempt in range(attempts):
        if not path.exists():
            return
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            return
        time.sleep(0.03 * (attempt + 1))


def begin_staging(data_dir: str | Path) -> tuple[str, Path]:
    """新建一个 token 目录（顺手清理过期暂存）；返回 `(token, dir)`。"""
    cleanup_expired(data_dir)
    root = ebooks_root(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    for _ in range(10):
        token = new_token()
        directory = root / token
        try:
            directory.mkdir()
        except FileExistsError:  # pragma: no cover - 32 位随机碰撞
            continue
        return token, directory
    raise EbookError(500, "EBOOK_TMP_CREATE_FAILED", "无法创建电子书临时目录，请重试")


def cleanup_staged(data_dir: str | Path, token: str) -> bool:
    """删除某 token 的暂存目录（幂等；非法 token 直接 False）。"""
    if not isinstance(token, str) or not EBOOK_TOKEN_RE.fullmatch(token):
        return False
    directory = ebooks_root(data_dir) / token
    if not directory.is_dir():
        return False
    _force_rmtree(directory)
    return not directory.exists()


def cleanup_expired(data_dir: str | Path, *, now: int | None = None) -> int:
    """清理过期（TTL 2h）的暂存目录；返回清理数。任何异常都吞掉（不阻塞主流程）。"""
    root = ebooks_root(data_dir)
    if not root.is_dir():
        return 0
    cutoff = int(now if now is not None else now_ms())
    removed = 0
    try:
        entries = list(root.iterdir())
    except OSError:  # pragma: no cover
        return 0
    for entry in entries:
        if not entry.is_dir() or not EBOOK_TOKEN_RE.fullmatch(entry.name):
            continue
        expires = 0
        meta_path = entry / "meta.json"
        try:
            if meta_path.is_file():
                expires = int(json.loads(meta_path.read_text(encoding="utf-8")).get("expiresAt", 0) or 0)
            if not expires:
                expires = int(entry.stat().st_mtime * 1000)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            continue
        if expires < cutoff:
            _force_rmtree(entry)
            removed += 1
    return removed


def load_staged_meta(data_dir: str | Path, token: str) -> dict[str, Any]:
    """读取 token 的 meta（不存在 → 404；过期 → 清理并 410）。"""
    directory = _token_dir(data_dir, token)
    meta_path = directory / "meta.json"
    if not meta_path.is_file():
        raise EbookError(404, "EBOOK_NOT_FOUND", "电子书临时文件不存在或已过期，请重新上传", token=token)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EbookError(404, "EBOOK_NOT_FOUND", "电子书临时文件已损坏或已过期，请重新上传", token=token) from exc
    if not isinstance(meta, dict) or meta.get("token") != token or not isinstance(meta.get("chapters"), list):
        raise EbookError(404, "EBOOK_NOT_FOUND", "电子书临时文件已损坏或已过期，请重新上传", token=token)
    expires = int(meta.get("expiresAt", 0) or 0)
    if expires and expires < now_ms():
        _force_rmtree(directory)
        raise EbookError(410, "EBOOK_EXPIRED", "电子书临时文件已过期（超过 2 小时），请重新上传", token=token)
    return meta


def peek_staged_meta(data_dir: str | Path, token: str) -> dict[str, Any] | None:
    """只读 meta（**不校验过期**、不抛异常；非法 token / 不存在 / 损坏 → None）。

    DELETE 端点用它在清理前做 token scope 归属校验（过期 token 仍归原 scope）。
    """
    if not isinstance(token, str) or not EBOOK_TOKEN_RE.fullmatch(token):
        return None
    meta_path = ebooks_root(data_dir) / token / "meta.json"
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def ensure_token_scope(
    meta: dict[str, Any], *, scope: str, project_id: str | None = None
) -> None:
    """校验 token 的 scope / projectID（task-197：team ↔ project 互串一律拒绝）。

    * 旧 token（task-190 签发，meta 无 `scope`）视为 `team`（向后兼容）；
    * project token 必须 `scope == "project"` 且 `projectID == project_id`；
    * 不匹配 → 422 `EBOOK_TOKEN_SCOPE_MISMATCH`（中文 message）。
    """
    token_scope = str(meta.get("scope") or "team")
    if token_scope != scope:
        if scope == "project":
            raise EbookError(
                422,
                "EBOOK_TOKEN_SCOPE_MISMATCH",
                "该导入凭证用于新建项目（团队导入），不能导入到当前项目；请重新选择电子书",
            )
        raise EbookError(
            422,
            "EBOOK_TOKEN_SCOPE_MISMATCH",
            "该导入凭证用于导入到已有项目，不能用于新建项目；请重新选择电子书",
        )
    if scope == "project" and str(meta.get("projectID") or "") != str(project_id or ""):
        raise EbookError(
            422,
            "EBOOK_TOKEN_SCOPE_MISMATCH",
            "该导入凭证不属于当前项目，请重新选择电子书",
            projectID=meta.get("projectID"),
        )


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# EPUB 解析（stdlib zipfile + xml.etree）
# ---------------------------------------------------------------------------
def _localname(tag: Any) -> str:
    return str(tag).rsplit("}", 1)[-1].lower()


def _attr(element: ET.Element, *names: str) -> str:
    """按「属性 localname」取第一个非空值（忽略命名空间前缀：xlink:href / href / epub:type）。"""
    wanted = [name.lower() for name in names]
    for key, value in element.attrib.items():
        if _localname(key) in wanted and value:
            return value
    return ""


def _decode_xml(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")  # pragma: no cover


_PERCENT_ESCAPE_RE = re.compile(r"%([0-9A-Fa-f]{2})")


def _url_unquote(value: str) -> str:
    """最小的 URL 百分比解码（不依赖 urllib；包内禁止 urllib 联网 token）。"""
    if not value or "%" not in value:
        return value or ""
    out = bytearray()
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char == "%" and index + 2 < length and _PERCENT_ESCAPE_RE.fullmatch(value[index : index + 3]):
            out.append(int(value[index + 1 : index + 3], 16))
            index += 3
        else:
            out.extend(char.encode("utf-8"))
            index += 1
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:  # pragma: no cover - 非 UTF-8 百分号编码兜底
        return out.decode("utf-8", errors="replace")


def _href_path_only(href: str) -> str:
    """href 去掉 `?query` / `#fragment`，只留路径部分。"""
    return (href or "").split("#", 1)[0].split("?", 1)[0]


def _normalize_zip_path(path: str) -> str:
    """把 href 解析成 zip 内部 POSIX 路径（去 `./`、合并 `..`）；越界返回空串。"""
    raw = _url_unquote(path or "").replace("\\", "/").strip()
    if not raw:
        return ""
    normalized = posixpath.normpath(raw).lstrip("/")
    if normalized in ("", ".", "..") or normalized.startswith("../"):
        return ""
    return normalized


def _resolve_href(base_dir: str, href: str) -> str:
    """相对 base_dir 解析 href（去掉 ?query / #fragment；URL 解码）；外链/越界 → 空串。"""
    href = (href or "").strip()
    if not href:
        return ""
    path = _url_unquote(_href_path_only(href)).replace("\\", "/")
    if not path:
        return ""
    lower = path.lower()
    if "://" in path or lower.startswith(("data:", "mailto:", "javascript:")):
        return ""  # 不跟随外部协议（EPUB 内只读 zip 本地成员，不发起任何请求）
    if path.startswith("/"):
        return _normalize_zip_path(path)
    return _normalize_zip_path(posixpath.join(base_dir, path))


def _dirname(path: str) -> str:
    return posixpath.dirname(path) or ""


class _ZipBook:
    """zip 成员查找（大小写不敏感兜底；记录 namelist 避免重复）。"""

    def __init__(self, zf: zipfile.ZipFile):
        self.zf = zf
        self.names = list(zf.namelist())
        self.name_set = set(self.names)
        self.lower_map: dict[str, str] = {}
        for name in self.names:
            self.lower_map.setdefault(name.lower(), name)
        self.basename_map: dict[str, str] = {}
        for name in self.names:
            self.basename_map.setdefault(posixpath.basename(name).lower(), name)

    def find(self, path: str) -> str:
        if not path:
            return ""
        if path in self.name_set:
            return path
        return self.lower_map.get(path.lower(), "")

    def find_basename(self, name: str) -> str:
        return self.basename_map.get(posixpath.basename(name).lower(), "")

    def read(self, path: str) -> bytes:
        return self.zf.read(path)


def _xml_root(data: bytes) -> ET.Element | None:
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        return None


def _epub_spine_and_manifest(
    root: ET.Element, opf_dir: str, book: _ZipBook
) -> tuple[dict[str, dict[str, str]], list[str]]:
    """解析 OPF：manifest(id→{path, media_type, properties}) + spine 顺序的 xhtml 路径列表。"""
    items: dict[str, dict[str, str]] = {}
    spine_idrefs: list[str] = []
    for element in root.iter():
        local = _localname(element.tag)
        if local == "item":
            item_id = element.attrib.get("id", "")
            href = element.attrib.get("href", "")
            if not item_id or not href:
                continue
            resolved = _resolve_href(opf_dir, href)
            items[item_id] = {
                "path": book.find(resolved) or resolved,
                "media_type": element.attrib.get("media-type", "").lower(),
                "properties": element.attrib.get("properties", ""),
                "href": href,
            }
        elif local == "itemref":
            idref = element.attrib.get("idref", "")
            if idref:
                spine_idrefs.append(idref)

    spine_paths: list[str] = []
    for idref in spine_idrefs:
        item = items.get(idref)
        if item is None:
            continue
        path = item["path"]
        if not path or not book.find(path):
            continue
        spine_paths.append(path)
    return items, spine_paths


def _candidate_image_hrefs(xhtml_bytes: bytes) -> list[str]:
    """按文档顺序返回一个 XHTML 里的图片引用（img/@src、image/@href、object/@data）。"""
    candidates: list[str] = []
    root = _xml_root(xhtml_bytes)
    if root is not None:
        for element in root.iter():
            local = _localname(element.tag)
            if local == "img":
                value = _attr(element, "src", "data-src")
            elif local == "image":
                value = _attr(element, "href")
            elif local == "object":
                value = _attr(element, "data")
            else:
                continue
            if value and value not in candidates:
                candidates.append(value)
        return candidates
    # XML 极少数情况下不合法（未声明实体等）→ 正则兜底，只看 img/image 标签
    text = _decode_xml(xhtml_bytes)
    pattern = re.compile(
        r"<(?:image|img)\b[^>]*?(?:xlink:href|href|src)\s*=\s*[\"']([^\"']+)[\"']",
        re.IGNORECASE | re.DOTALL,
    )
    for match in pattern.finditer(text):
        value = match.group(1)
        if value not in candidates:
            candidates.append(value)
    return candidates


def _epub_toc_pairs(
    root: ET.Element, items: dict[str, dict[str, str]], book: _ZipBook, opf_dir: str
) -> list[tuple[str, str]]:
    """从 nav.xhtml / toc.ncx 提取 `(href, title)`（保留文档顺序；href 相对 TOC 文件）。"""
    # ① nav.xhtml（manifest properties 含 nav）
    nav_paths: list[str] = []
    for item in items.values():
        if "nav" in (item.get("properties") or "").split():
            path = book.find(item["path"])
            if path and path not in nav_paths:
                nav_paths.append(path)
    # 没有 properties=nav 时按文件名兜底（*nav*.xhtml）
    for name in book.names:
        lower = name.lower()
        if lower.endswith((".xhtml", ".html", ".htm")) and "nav" in posixpath.basename(lower):
            if name not in nav_paths:
                nav_paths.append(name)

    for nav_path in nav_paths:
        try:
            nav_root = _xml_root(book.read(nav_path))
        except (KeyError, OSError, zipfile.BadZipFile):
            continue
        if nav_root is None:
            continue
        toc_nav: ET.Element | None = None
        for element in nav_root.iter():
            if _localname(element.tag) != "nav":
                continue
            nav_type = _attr(element, "type")
            if "toc" in nav_type.lower().split():
                toc_nav = element
                break
        if toc_nav is None:
            continue
        pairs: list[tuple[str, str]] = []
        for anchor in toc_nav.iter():
            if _localname(anchor.tag) != "a":
                continue
            href = _attr(anchor, "href")
            if not href:
                continue
            title = _clean_text("".join(anchor.itertext()), limit=MAX_CHAPTER_TITLE_LEN)
            pairs.append((href, title))
        if pairs:
            nav_dir = _dirname(nav_path)
            return [(path, title) if (path := _resolve_href(nav_dir, href)) else ("", title) for href, title in pairs]

    # ② toc.ncx
    ncx_paths: list[str] = []
    for item in items.values():
        if "dtbncx" in (item.get("media_type") or "") or item["path"].lower().endswith(".ncx"):
            path = book.find(item["path"])
            if path and path not in ncx_paths:
                ncx_paths.append(path)
    for ncx_path in ncx_paths:
        try:
            ncx_root = _xml_root(book.read(ncx_path))
        except (KeyError, OSError, zipfile.BadZipFile):
            continue
        if ncx_root is None:
            continue
        nav_map: ET.Element | None = next(
            (el for el in ncx_root.iter() if _localname(el.tag) == "navmap"), None
        )
        if nav_map is None:
            continue
        top_points = [el for el in list(nav_map) if _localname(el.tag) == "navpoint"]
        if not top_points:
            top_points = [el for el in nav_map.iter() if _localname(el.tag) == "navpoint"]
        pairs: list[tuple[str, str]] = []
        for point in top_points:
            title = ""
            for label in point.iter():
                if _localname(label.tag) == "text" and label.text:
                    title = _clean_text(label.text, limit=MAX_CHAPTER_TITLE_LEN)
                    break
            src = ""
            for content in point.iter():
                if _localname(content.tag) == "content":
                    src = content.attrib.get("src", "")
                    break
            if not src:
                continue
            path = _resolve_href(_dirname(ncx_path), src)
            if path:
                pairs.append((path, title))
        if pairs:
            return pairs
    return []


def _build_chapters(
    anchors: list[tuple[int, str]], pages: list[dict[str, Any]], page_count: int
) -> list[dict[str, Any]]:
    """把 `(startPage, title)` 锚点规范成章节列表（0 基闭区间 + index + bytes）。"""
    cleaned: list[tuple[int, str]] = []
    seen: set[int] = set()
    for start, title in sorted(anchors, key=lambda item: item[0]):
        start = max(0, int(start))
        if start >= page_count or start in seen:
            continue
        seen.add(start)
        cleaned.append((start, _clean_text(title, limit=MAX_CHAPTER_TITLE_LEN)))
    if not cleaned:
        cleaned = [(0, DEFAULT_CHAPTER_TITLE)]
    if cleaned[0][0] != 0:
        # 首个 TOC 锚点之前的空白页 / 封面页并入首章
        cleaned[0] = (0, cleaned[0][1])
    chapters: list[dict[str, Any]] = []
    for i, (start, title) in enumerate(cleaned):
        end = cleaned[i + 1][0] - 1 if i + 1 < len(cleaned) else page_count - 1
        page_count_i = end - start + 1
        chapters.append(
            {
                "index": i,
                "title": title or f"第{i + 1}章",
                "startPage": start,
                "endPage": end,
                "pageCount": page_count_i,
                "bytes": sum(int(p["size"]) for p in pages[start : end + 1]),
                # task-197（ebook-ui 预检）：该章**逐页** ceil(bytes/1024) 之和，与 file.file_size_kb
                # 同口径；Σ 选中章.sizeKb == 导入时 adding（精确）。bytes 仍为原始字节和。
                "sizeKb": sum(file_size_kb(int(p["size"])) for p in pages[start : end + 1]),
            }
        )
    return chapters


def _parse_epub(source_path: Path, staging_dir: Path) -> dict[str, Any]:
    """解析 EPUB → 把页图写到 `staging_dir/pages/`，返回 title/author/language/pages/chapters。"""
    try:
        zf = zipfile.ZipFile(source_path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise EbookError(400, "EBOOK_PARSE_FAILED", f"EPUB 文件损坏或不是有效的 ZIP：{exc}") from exc
    with zf:
        book = _ZipBook(zf)
        container_path = book.find("META-INF/container.xml")
        opf_path = ""
        if container_path:
            try:
                container = _xml_root(book.read(container_path))
            except (KeyError, OSError, zipfile.BadZipFile):
                container = None
            if container is not None:
                for element in container.iter():
                    if _localname(element.tag) == "rootfile":
                        full_path = _resolve_href("", element.attrib.get("full-path", ""))
                        if full_path and book.find(full_path):
                            opf_path = book.find(full_path)
                            break
        if not opf_path:
            for name in book.names:
                if name.lower().endswith(".opf"):
                    opf_path = name
                    break
        if not opf_path:
            raise EbookError(
                400,
                "EBOOK_PARSE_FAILED",
                "不是有效的 EPUB：缺少 META-INF/container.xml 或 OPF 清单",
            )
        try:
            opf_root = _xml_root(book.read(opf_path))
        except (KeyError, OSError, zipfile.BadZipFile) as exc:
            raise EbookError(400, "EBOOK_PARSE_FAILED", f"EPUB 的 OPF 清单无法读取：{exc}") from exc
        if opf_root is None:
            raise EbookError(400, "EBOOK_PARSE_FAILED", "EPUB 的 OPF 清单不是有效 XML")
        opf_dir = _dirname(opf_path)

        # ---- metadata ----
        title = ""
        creators: list[str] = []
        language = ""
        for element in opf_root.iter():
            local = _localname(element.tag)
            text = _clean_text(element.text)
            if local == "title" and text and not title:
                title = text
            elif local == "creator" and text:
                creators.append(text)
            elif local == "language" and text and not language:
                language = text

        items, spine_paths = _epub_spine_and_manifest(opf_root, opf_dir, book)
        if not spine_paths:
            raise EbookError(400, "EBOOK_PARSE_FAILED", "EPUB 的 OPF spine 为空（无法确定页序）")

        # ---- 逐 spine 页找图片 ----
        pages: list[dict[str, Any]] = []
        # spine_page_start[i] = 第 i 个 spine 项（及其之后）对应的第一个页图下标
        spine_page_start: list[int] = []
        pages_dir = staging_dir / "pages"
        pages_dir.mkdir(parents=True, exist_ok=True)
        for spine_index, xhtml_path in enumerate(spine_paths):
            spine_page_start.append(len(pages))
            try:
                xhtml = book.read(xhtml_path)
            except (KeyError, OSError, zipfile.BadZipFile):
                continue
            xhtml_dir = _dirname(xhtml_path)
            for href in _candidate_image_hrefs(xhtml):
                image_path = ""
                for candidate in (
                    _resolve_href(xhtml_dir, href),
                    _resolve_href(opf_dir, href),
                ):
                    image_path = book.find(candidate)
                    if image_path:
                        break
                if not image_path:
                    image_path = book.find_basename(_href_path_only(href)) if href else ""
                if not image_path:
                    continue
                try:
                    data = book.read(image_path)
                except (KeyError, OSError, zipfile.BadZipFile):
                    continue
                try:
                    info = inspect_image_bytes(data)
                except (ImageDecodeError, ImageTooLargeError):
                    # 该引用不是可用位图（如 SVG / 损坏）→ 继续找同一页的下一个候选
                    continue
                page_number = len(pages) + 1
                page_name = f"{page_number:04d}.{info.ext}"
                (pages_dir / page_name).write_bytes(data)
                pages.append(
                    {
                        "name": page_name,
                        "size": info.size_bytes,
                        "sha256": info.sha256,
                        "width": info.width,
                        "height": info.height,
                        "ext": info.ext,
                        "content_type": info.content_type,
                        # task-201：EPUB 内图片路径（如 OEBPS/Images/embed0000_HD.jpg）→ inspect
                        # projectContext.pageSources / merge name 模式匹配键
                        "source": image_path,
                    }
                )
                break
        spine_page_start.append(len(pages))

        if not pages:
            raise EbookError(
                400,
                "EBOOK_PARSE_FAILED",
                "未在 EPUB 中找到可导入的图片页（仅支持每页为位图的固定版式 EPUB）",
            )

        # ---- TOC → 章节 ----
        spine_index_of = {path: index for index, path in enumerate(spine_paths)}
        anchors: list[tuple[int, str]] = []
        for toc_path, toc_title in _epub_toc_pairs(opf_root, items, book, opf_dir):
            spine_index = spine_index_of.get(toc_path)
            if spine_index is None:
                # 有些书 href 相对 OPF 目录（而不是 nav / ncx 所在目录）→ 再试一次
                spine_index = spine_index_of.get(_resolve_href(opf_dir, toc_path))
            if spine_index is None:
                continue
            anchor_page = spine_page_start[spine_index]
            if anchor_page < len(pages):
                anchors.append((anchor_page, toc_title))

        chapters = _build_chapters(anchors, pages, len(pages))
        return {
            "title": title,
            "author": ", ".join(creators),
            "language": language,
            "pages": pages,
            "chapters": chapters,
        }


# ---------------------------------------------------------------------------
# PDF 解析（PyMuPDF）
# ---------------------------------------------------------------------------
def _import_pymupdf():
    try:
        import pymupdf  # type: ignore[import-not-found]  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - requirements 已列 pymupdf
        raise EbookError(
            500,
            "EBOOK_PDF_UNAVAILABLE",
            "客户端未安装 PyMuPDF，无法解析 PDF 电子书（请重新安装依赖）",
        ) from exc
    return pymupdf


def _pdf_outline_anchors(doc: Any) -> list[tuple[int, str]]:
    """PDF outline 的顶级条目 → `(startPage(0 基), title)`；无效/空 → []。"""
    try:
        toc = doc.get_toc(simple=True) or []
    except Exception:  # noqa: BLE001 - 坏 outline 不影响导入
        return []
    page_count = int(doc.page_count)
    anchors: list[tuple[int, str]] = []
    seen: set[int] = set()
    for entry in toc:
        try:
            level, title, page_number = int(entry[0]), entry[1], int(entry[2])
        except (TypeError, ValueError, IndexError):
            continue
        if level != 1:
            continue
        start = page_number - 1
        if start < 0 or start >= page_count or start in seen:
            continue
        seen.add(start)
        anchors.append((start, _clean_text(title, limit=MAX_CHAPTER_TITLE_LEN)))
    anchors.sort(key=lambda item: item[0])
    return anchors


def _parse_pdf(source_path: Path, staging_dir: Path) -> dict[str, Any]:
    """用 PyMuPDF 逐页渲染 JPEG 并解析顶层 outline → chapters。"""
    try:
        stream = source_path.read_bytes()
    except OSError as exc:
        raise EbookError(400, "EBOOK_PARSE_FAILED", f"PDF 文件无法读取：{exc}") from exc
    if b"%PDF-" not in stream[:1024]:
        raise EbookError(400, "EBOOK_PARSE_FAILED", "不是有效的 PDF 文件（缺少 %PDF- 文件头）")

    pymupdf = _import_pymupdf()
    try:
        # 从内存流打开：不让 MuPDF 持有源文件句柄（Windows 上否则清理暂存可能失败）
        doc = pymupdf.open(stream=stream, filetype="pdf")
    except Exception as exc:  # noqa: BLE001 - PyMuPDF 异常类型随版本不同
        raise EbookError(400, "EBOOK_PARSE_FAILED", f"PDF 文件损坏或无法打开：{exc}") from exc
    try:
        if getattr(doc, "needs_pass", False):
            raise EbookError(400, "EBOOK_PARSE_FAILED", "PDF 已加密，暂不支持导入加密 PDF")
        try:
            page_count = int(doc.page_count)
        except Exception as exc:  # noqa: BLE001
            raise EbookError(400, "EBOOK_PARSE_FAILED", f"PDF 页数读取失败：{exc}") from exc
        if page_count <= 0:
            raise EbookError(400, "EBOOK_PARSE_FAILED", "PDF 没有可导入的页面")

        metadata = doc.metadata or {}
        title = _clean_text(metadata.get("title") or "")
        author = _clean_text(metadata.get("author") or "")
        language = _clean_text(metadata.get("language") or "")

        pages: list[dict[str, Any]] = []
        pages_dir = staging_dir / "pages"
        pages_dir.mkdir(parents=True, exist_ok=True)
        for page_index in range(page_count):
            try:
                page = doc.load_page(page_index)
                rect = page.rect
                long_side = max(float(rect.width), float(rect.height), 1.0)
                # 与 ebook-web 同式：min(2.0, 1600/长边)，无额外下限（对齐双端页图字节）
                zoom = min(PDF_RENDER_MAX_ZOOM, PDF_RENDER_MAX_LONG_SIDE / long_side)
                if zoom <= 0:  # pragma: no cover - long_side 已 max(...,1.0) 保证 >0
                    zoom = 0.01
                pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
                jpeg = pixmap.tobytes("jpeg", jpg_quality=PDF_RENDER_JPEG_QUALITY)
            except Exception as exc:  # noqa: BLE001
                raise EbookError(
                    400, "EBOOK_PARSE_FAILED", f"PDF 第 {page_index + 1} 页渲染失败：{exc}"
                ) from exc
            try:
                info = inspect_image_bytes(jpeg)
            except (ImageDecodeError, ImageTooLargeError) as exc:
                raise EbookError(
                    400, "EBOOK_PARSE_FAILED", f"PDF 第 {page_index + 1} 页渲染结果无法解码：{exc}"
                ) from exc
            page_name = f"{page_index + 1:04d}.{info.ext}"
            (pages_dir / page_name).write_bytes(jpeg)
            pages.append(
                {
                    "name": page_name,
                    "size": info.size_bytes,
                    "sha256": info.sha256,
                    "width": info.width,
                    "height": info.height,
                    "ext": info.ext,
                    "content_type": info.content_type,
                    # task-201：PDF 无文件名 → 与 web 同用 "pdf:N"（1 基）；name 模式仍可
                    # 通过第 2 候选键 str(i+1) 匹配 001.jpg 等译文占位名
                    "source": f"pdf:{page_index + 1}",
                }
            )

        anchors = _pdf_outline_anchors(doc)
        chapters = _build_chapters(anchors, pages, len(pages))
        return {
            "title": title,
            "author": author,
            "language": language,
            "pages": pages,
            "chapters": chapters,
        }
    finally:
        try:
            doc.close()
        except Exception:  # noqa: BLE001 - pragma: no cover
            pass


# ---------------------------------------------------------------------------
# inspect：解析并写入暂存 meta
# ---------------------------------------------------------------------------
def parse_into_staging(
    data_dir: str | Path,
    token: str,
    staging_dir: Path,
    *,
    kind: str,
    filename: str,
    source_path: Path,
    source_bytes: int,
    scope: str = "team",
    project_id: str | None = None,
) -> dict[str, Any]:
    """解析已上传的电子书 → 写 `<staging>/pages/*` + `meta.json`；返回 meta。

    `scope="team"` = 新建项目导入；`scope="project"` + `project_id` = 导入到已有项目
    （task-197：token 归属写进 meta，import/delete 时校验）。
    """
    staging_dir = Path(staging_dir)
    try:
        if kind == "epub":
            parsed = _parse_epub(Path(source_path), staging_dir)
        elif kind == "pdf":
            parsed = _parse_pdf(Path(source_path), staging_dir)
        elif kind == "zip":
            # task-263：ZIP 压缩包（MoeFlow 导出合并包 / 任意「图片 + Labelplus」包）
            from .ebook_archive import parse_zip_into_staging

            parsed = parse_zip_into_staging(Path(source_path), staging_dir, filename)
        elif kind == "txt":
            # task-263：Labelplus TXT（译文-first 占位 或「原文」占位）
            from .ebook_archive import parse_txt_into_staging

            parsed = parse_txt_into_staging(Path(source_path), staging_dir, filename)
        else:  # pragma: no cover - kind_from_filename 已校验
            raise EbookError(400, "EBOOK_TYPE_UNSUPPORTED", f"不支持的电子书类型: {kind!r}")
    except EbookError:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一转中文可判定错误
        logger.exception("ebook parse failed (%s)", kind)
        raise EbookError(400, "EBOOK_PARSE_FAILED", f"解析 {str(kind).upper()} 电子书失败：{exc}") from exc

    pages: list[dict[str, Any]] = parsed["pages"]
    chapters: list[dict[str, Any]] = parsed["chapters"]
    if not pages:
        raise EbookError(400, "EBOOK_PARSE_FAILED", "未在电子书中找到可导入的图片页")
    now = now_ms()
    meta: dict[str, Any] = {
        "version": 1,
        "token": token,
        "kind": kind,
        "filename": filename,
        "title": _clean_text(parsed.get("title") or "") or _clean_text(Path(filename).stem) or filename,
        "author": _clean_text(parsed.get("author") or ""),
        "language": _clean_text(parsed.get("language") or ""),
        "pageCount": len(pages),
        "totalBytes": sum(int(page["size"]) for page in pages),
        "sourceBytes": int(source_bytes),
        "chapters": chapters,
        "pages": pages,
        "scope": str(scope or "team"),
        "createdAt": now,
        "expiresAt": now + EBOOK_TOKEN_TTL_MS,
    }
    # task-263：ZIP / TXT 的批注（多语言译文 / 原文）、语言提示与警告（EPUB/PDF 没有这些键）
    for key in (
        "annotations",
        "translationLanguages",
        "textRole",
        "autoTranslation",
        "labelCount",
        "sourceTextCount",
        "warnings",
        "suggestedTargetLanguages",
    ):
        if key in parsed:
            meta[key] = parsed[key]
    if project_id:
        meta["projectID"] = str(project_id)
    _write_json_atomic(staging_dir / "meta.json", meta)
    return meta


# ---------------------------------------------------------------------------
# 选择 / 限额
# ---------------------------------------------------------------------------
def normalize_chapter_indexes(meta: dict[str, Any], raw: Any) -> list[int]:
    """校验 `chapterIndexes`（非空子集、去重、升序）；非法 → 422 EBOOK_*。"""
    chapters = meta.get("chapters") or []
    if raw is None or not isinstance(raw, (list, tuple)):
        raise EbookError(422, "EBOOK_CHAPTERS_REQUIRED", "请至少选择一个章节（chapterIndexes 为非空数组）")
    seen: set[int] = set()
    result: list[int] = []
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, int):
            raise EbookError(
                422, "EBOOK_CHAPTER_INVALID", f"chapterIndexes 必须是非负整数，收到 {value!r}", chapterIndex=value
            )
        if value < 0 or value >= len(chapters):
            raise EbookError(
                422,
                "EBOOK_CHAPTER_INVALID",
                f"章节序号 {value} 不存在（本书共 {len(chapters)} 章）",
                chapterIndex=value,
                chapterCount=len(chapters),
            )
        if value not in seen:
            seen.add(value)
            result.append(value)
    if not result:
        raise EbookError(422, "EBOOK_CHAPTERS_REQUIRED", "请至少选择一个章节")
    result.sort()
    return result


def selected_chapters(meta: dict[str, Any], chapter_indexes: Sequence[int]) -> list[dict[str, Any]]:
    """按章节 index 升序返回选中的章节记录。"""
    chapters = meta.get("chapters") or []
    return [chapters[int(index)] for index in sorted(chapter_indexes)]


def selection_page_indexes(meta: dict[str, Any], chapter_indexes: Sequence[int]) -> list[int]:
    """选中章节覆盖的页下标（章节升序 + 章内页序；不重复）。"""
    page_indexes: list[int] = []
    for chapter in selected_chapters(meta, chapter_indexes):
        page_indexes.extend(range(int(chapter["startPage"]), int(chapter["endPage"]) + 1))
    return page_indexes


def check_selection_limits(
    meta: dict[str, Any],
    chapter_indexes: Sequence[int],
    limits: LocalLimits,
    *,
    current_pages: int = 0,
    current_kb: int = 0,
) -> dict[str, int]:
    """按本地限额校验选中章节（页数 / 体积）；超限 → `EbookError`（422）。

    口径与 `importing._check_local_limits` / `upload-policy` 完全一致：
    `file_size_kb = ceil(bytes/1024)` 逐页累加；页数 = 选中页数；本地不设平均上限。
    返回 `{"pages", "sizeKb"}`（未超限时供调用方/测试使用）。
    """
    page_indexes = selection_page_indexes(meta, chapter_indexes)
    pages_count = len(page_indexes)
    # task-263：占位页（ZIP/TXT 的仅文本页，size=0）不计 1 KB；真实图片页口径不变
    size_kb = sum(_page_size_kb(meta["pages"][index]) for index in page_indexes)

    max_pages = int(limits.max_pages_per_project)
    expected_pages = int(current_pages) + pages_count
    if expected_pages > max_pages:
        exceeded = expected_pages - max_pages
        raise EbookError(
            422,
            "LOCAL_LIMIT_PAGES",
            f"所选章节共 {pages_count} 页，导入后项目将达到 {expected_pages} 页，"
            f"超过本地单项目页数上限 {max_pages} 页（超出 {exceeded} 页）。"
            "请减少选中章节，或到「本地工具」页的「本地限制」里调大上限。",
            limit=max_pages,
            current=int(current_pages),
            adding=pages_count,
            expected=expected_pages,
            exceeded=exceeded,
            unit="page",
            reason="LOCAL_LIMIT_PAGES",
        )

    max_kb = int(limits.max_project_size_kb)
    expected_kb = int(current_kb) + size_kb
    if expected_kb > max_kb:
        exceeded = expected_kb - max_kb
        raise EbookError(
            422,
            "LOCAL_LIMIT_SIZE",
            f"所选章节图片共 {_kb_text(size_kb)}，导入后项目总大小将达到 {_kb_text(expected_kb)}，"
            f"超过本地单项目体积上限 {limits.max_project_size_mb} MB（{max_kb} KB），"
            f"超出 {_kb_text(exceeded)}。"
            "请减少选中章节，或到「本地工具」页的「本地限制」里调大上限。",
            limit=max_kb,
            current=int(current_kb),
            adding=size_kb,
            expected=expected_kb,
            exceeded=exceeded,
            unit="kb",
            reason="LOCAL_LIMIT_SIZE",
        )
    return {"pages": pages_count, "sizeKb": size_kb}


# ---------------------------------------------------------------------------
# import：新建项目 + 页文件 + 章节
# ---------------------------------------------------------------------------
_PLACEHOLDER_FILE_INSERT = (
    "INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, "
    "page_rank, sha256, file_size_kb, width, height, content_type, created_at, updated_at, dirty) "
    "VALUES (?, NULL, ?, '', ?, ?, ?, '', ?, NULL, 0, NULL, NULL, NULL, ?, ?, 1)"
)
_ANNOTATION_SOURCE_INSERT = (
    "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, "
    "machine, blank, box_source, confidence, updated_at, dirty) "
    "VALUES (?, NULL, ?, ?, ?, ?, ?, '[]', ?, 0, 0, 'manual', 0, ?, 1)"
)
_ANNOTATION_TRANSLATION_INSERT = (
    "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, "
    "selected, updated_at, dirty) VALUES (?, NULL, ?, ?, ?, '', 0, ?, 1)"
)


def _insert_placeholder_page(
    conn: Any,
    *,
    fid: str,
    pid: str,
    name: str,
    page_rank: int,
    ts: int,
) -> None:
    """task-263：ZIP / TXT 的「仅文本占位页」——与 Labelplus 占位（task-203）同口径。

    `sha256 NULL / file_size_kb 0 / width,height,content_type NULL`；不建 image_object / blob。
    """
    conn.execute(
        _PLACEHOLDER_FILE_INSERT,
        (fid, pid, name, FILE_TYPE_IMAGE, build_sort_name(name), page_rank, ts, ts),
    )


def _insert_page_annotations(
    conn: Any,
    *,
    fid: str,
    labels: Sequence[dict[str, Any]],
    targets: Sequence[str],
    ts: int,
) -> int:
    """把一页的批注（ZIP / TXT 的 x/y/框位 + 原文 + 多语言译文）写入 source / translation。

    * `label["translations"]` 的 key = canonical 语言 code；`ANNOTATION_AUTO_LANGUAGE`（`*`）
      是「未标语言的 Labelplus 译文」→ 落到所选**第一个**目标语言（TXT 只允许单目标语言）；
    * 只为**本次选中的目标语言**写译文；其它语言的译文忽略；
    * `source.content` = 原文（没有原文时为空串，与 Labelplus 占位一致）。
    """
    auto_lang = ANNOTATION_AUTO_LANGUAGE
    inserted = 0
    for rank, label in enumerate(labels or []):
        try:
            x = float(label.get("x") or 0)
            y = float(label.get("y") or 0)
            position_type = int(label.get("positionType") or 1)
        except (TypeError, ValueError):  # pragma: no cover - 脏 meta
            continue
        if position_type not in (1, 2):
            position_type = 1
        slid = new_id(PREFIX_SOURCE)
        conn.execute(
            _ANNOTATION_SOURCE_INSERT,
            (slid, fid, rank, str(label.get("source") or ""), x, y, position_type, ts),
        )
        inserted += 1
        translations = label.get("translations") or {}
        for lang in targets:
            content = translations.get(lang)
            if content is None and lang == targets[0]:
                content = translations.get(auto_lang)
            if content is None or content == "":
                continue
            conn.execute(
                _ANNOTATION_TRANSLATION_INSERT,
                (new_id(PREFIX_TRANSLATION), slid, lang, str(content), ts),
            )
    return inserted


def _rollback_import(
    db: Database,
    storage: StorageManager,
    *,
    pid: str,
    created_fids: Sequence[str],
    project_created: bool,
) -> None:
    """导入中途失败的补偿：删章节 / 页 / 项目 + 递减 image_object（孤儿 blob 一并清）。"""
    if not project_created and not created_fids:
        return
    orphan_blobs: list[tuple[str, str]] = []
    try:
        with db.transaction() as conn:
            conn.execute("DELETE FROM chapter WHERE project_id = ?", (pid,))
            for fid in created_fids:
                row = conn.execute("SELECT sha256 FROM file WHERE fid = ?", (fid,)).fetchone()
                conn.execute("DELETE FROM file WHERE fid = ?", (fid,))
                sha = row["sha256"] if row is not None else None
                if sha:
                    conn.execute(
                        "UPDATE image_object SET ref_count = MAX(ref_count - 1, 0) WHERE sha256 = ?",
                        (sha,),
                    )
                    obj = conn.execute(
                        "SELECT ref_count, ext FROM image_object WHERE sha256 = ?", (sha,)
                    ).fetchone()
                    if obj is not None and int(obj["ref_count"]) <= 0:
                        conn.execute("DELETE FROM image_object WHERE sha256 = ?", (sha,))
                        orphan_blobs.append((str(sha), str(obj["ext"])))
            conn.execute("DELETE FROM project WHERE pid = ?", (pid,))
    except Exception:  # noqa: BLE001 - 回滚失败只记录，不掩盖原始异常
        logger.exception("ebook import rollback failed (project=%s)", pid)
        return
    for sha, ext in orphan_blobs:
        try:
            storage.remove_image(sha, ext)
        except Exception:  # noqa: BLE001 - pragma: no cover
            logger.warning("ebook rollback: failed to remove orphan blob %s", sha)


def import_selection(
    db: Database,
    storage: StorageManager,
    *,
    data_dir: str | Path,
    meta: dict[str, Any],
    chapter_indexes: Sequence[int],
    name: str,
    intro: str,
    source_language: str,
    target_languages: Sequence[str],
    project_set_id: str,
) -> dict[str, Any]:
    """按选中章节新建本地项目（project + file/image_object + chapter）。

    * 先校验限额（超限不动库）；再建 project → 逐页 `import_image` → 建 chapter；
    * 任意失败 → 回滚已建对象（删 project/file/chapter、还原 image_object 计数）；
    * 成功后清理 token 暂存目录。
    """
    indexes = normalize_chapter_indexes(meta, chapter_indexes)
    selected = selected_chapters(meta, indexes)
    page_indexes = selection_page_indexes(meta, indexes)
    targets = [str(code) for code in target_languages if str(code).strip()] or ["zh-CN"]
    limits = load_limits(storage.root)
    check_selection_limits(meta, indexes, limits)
    # task-263：ZIP / TXT 的批注（多语言译文 / 原文）；EPUB/PDF 没有这个键
    raw_annotations = meta.get("annotations")
    annotations: Sequence[dict[str, Any] | None] = (
        raw_annotations if isinstance(raw_annotations, list) else []
    )
    has_annotations = any(annotations)

    token = str(meta.get("token") or "")
    try:
        staging_dir = _token_dir(data_dir, token)
    except EbookError:
        staging_dir = ebooks_root(data_dir) / token
    pages_dir = staging_dir / "pages"
    ts = now_ms()
    pid = new_id(PREFIX_PROJECT)
    page_fids: dict[int, str] = {}
    created_fids: list[str] = []
    chapter_rows: list[tuple[str, int, str, str]] = []
    project_created = False
    try:
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, project_set_sid, "
                "created_at, updated_at, dirty) VALUES (?, NULL, ?, ?, ?, ?, 'local_only', ?, ?, ?, 1)",
                (
                    pid,
                    name,
                    intro,
                    source_language,
                    json.dumps(targets, ensure_ascii=False),
                    project_set_id or "local-project-set",
                    ts,
                    ts,
                ),
            )
        project_created = True

        for order, page_index in enumerate(page_indexes, start=1):
            page = meta["pages"][page_index]
            if page.get("placeholder"):
                # task-263：仅文本占位页（ZIP/TXT 无图页）→ 不走 import_image，直接写占位 file
                fid = new_id(PREFIX_FILE)
                page_name = str(page.get("name") or f"{order:04d}.jpg")
                with db.transaction() as conn:
                    _insert_placeholder_page(
                        conn, fid=fid, pid=pid, name=page_name, page_rank=order - 1, ts=ts
                    )
                created_fids.append(fid)
                page_fids[page_index] = fid
                continue
            page_path = pages_dir / str(page["name"])
            try:
                data = page_path.read_bytes()
            except OSError as exc:
                raise EbookError(
                    500,
                    "EBOOK_PAGE_MISSING",
                    f"电子书临时页面文件缺失（第 {page_index + 1} 页），请重新上传电子书",
                    pageIndex=page_index,
                ) from exc
            # 新项目内页名按「选中章顺序 + 章内页序」从 0001 连续编号（与 ebook-web 一致）；
            # 暂存里的原页名只用于定位页图。
            ext = str(page.get("ext") or "jpg")
            target_name = f"{order:04d}.{ext}"
            outcome = import_image(db, storage, pid, target_name, data)
            if outcome.status != STATUS_ADDED or not outcome.fid:
                if outcome.reason in ("LOCAL_LIMIT_PAGES", "LOCAL_LIMIT_SIZE"):
                    raise EbookError(
                        422,
                        outcome.reason,
                        outcome.detail or "所选章节超过本地单项目限额",
                        limit=outcome.limit,
                        current=outcome.current,
                        adding=outcome.adding,
                        expected=outcome.expected,
                        exceeded=outcome.exceeded,
                        unit=outcome.unit,
                        reason=outcome.reason,
                    )
                raise EbookError(
                    500,
                    "EBOOK_IMPORT_FAILED",
                    f"导入第 {page_index + 1} 页失败：{outcome.detail or outcome.reason}",
                    reason=outcome.reason,
                    pageIndex=page_index,
                )
            created_fids.append(str(outcome.fid))
            page_fids[page_index] = str(outcome.fid)

        # task-263：写批注（原文 / 多语言译文）——只写选中章节的页 + 本次选中的目标语言
        if has_annotations:
            with db.transaction() as conn:
                for page_index in page_indexes:
                    annotation = (
                        annotations[page_index] if page_index < len(annotations) else None
                    )
                    if not annotation:
                        continue
                    fid = page_fids.get(page_index)
                    if not fid:
                        continue
                    _insert_page_annotations(
                        conn,
                        fid=fid,
                        labels=annotation.get("labels") or [],
                        targets=targets,
                        ts=ts,
                    )

        # task-263：TXT / 纯文本 ZIP → 全是「仅文本占位页」时不建 chapter
        # （与 task-203 Labelplus 占位项目同口径；这样之后导入 EPUB/PDF 合并图片时，
        #  merge 仍按电子书章节建章，不会撞 `UNIQUE(project_id, start_file_id)`）。
        has_real_page = any(not meta["pages"][index].get("placeholder") for index in page_indexes)
        for position, chapter in enumerate(selected if has_real_page else []):
            anchor = page_fids.get(int(chapter["startPage"]))
            if anchor is None:  # pragma: no cover - page_indexes 覆盖了每章首页
                raise EbookError(
                    500,
                    "EBOOK_IMPORT_FAILED",
                    f"章节「{chapter.get('title')}」缺少起始页，无法建立章节锚点",
                )
            chapter_rows.append(
                (
                    new_id(PREFIX_CHAPTER),
                    position + 1,
                    _clean_text(str(chapter.get("title") or ""), limit=MAX_CHAPTER_TITLE_LEN),
                    anchor,
                )
            )
        with db.transaction() as conn:
            for chapter_id, seq, custom_name, anchor in chapter_rows:
                conn.execute(
                    "INSERT INTO chapter(chapter_id, project_id, type, seq, custom_name, start_file_id, "
                    "thumbnail, create_time, edit_time, dirty) VALUES (?, ?, 0, ?, ?, ?, '', ?, ?, 1)",
                    (chapter_id, pid, seq, custom_name, anchor, ts, ts),
                )
            conn.execute("UPDATE project SET updated_at = ?, dirty = 1 WHERE pid = ?", (ts, pid))
    except BaseException:
        _rollback_import(db, storage, pid=pid, created_fids=created_fids, project_created=project_created)
        raise

    cleanup_staged(data_dir, token)
    return {
        "projectID": pid,
        "projectSetID": project_set_id,
        "chapters": len(chapter_rows),
        "pages": len(created_fids),
        "message": "导入成功，已创建项目",
    }


# ---------------------------------------------------------------------------
# import into existing project（task-197：导入到已有本地项目）
# ---------------------------------------------------------------------------
_PAGE_NAME_NUM_RE = re.compile(r"^(\d+)\.")


def next_page_number(existing_names: Sequence[str], existing_count: int) -> int:
    """新页起始序号：`max(已有最大数字前缀, 已有图片数) + 1`（空项目 = 1）。

    电子书导入到已有项目时新页名继续 `0001.jpg` 风格但**不与已有文件重名**：
    已有 `0001..0003.jpg` → 新页从 `0004.*` 起；已有全是非数字名（如 `p01.png`）→ 从
    `count + 1` 起。真正生成时还会跳过重名（见 `import_selection_into_project`）。
    """
    max_number = 0
    for name in existing_names:
        match = _PAGE_NAME_NUM_RE.match(str(name or ""))
        if match:
            try:
                max_number = max(max_number, int(match.group(1)))
            except ValueError:  # pragma: no cover
                continue
    return max(int(max_number), int(existing_count)) + 1


def _decrement_image_object(
    conn: Any, sha256: str, orphan_blobs: list[tuple[str, str]]
) -> None:
    """`image_object.ref_count -= 1`；归零则删行并把 (sha, ext) 记入待删 blob 列表。

    调用方须在事务内；真正删 blob 放到提交之后（DB 回滚时不误删仍被引用的图）。
    """
    conn.execute(
        "UPDATE image_object SET ref_count = MAX(ref_count - 1, 0) WHERE sha256 = ?",
        (sha256,),
    )
    obj = conn.execute(
        "SELECT ref_count, ext FROM image_object WHERE sha256 = ?", (sha256,)
    ).fetchone()
    if obj is not None and int(obj["ref_count"]) <= 0:
        conn.execute("DELETE FROM image_object WHERE sha256 = ?", (sha256,))
        orphan_blobs.append((str(sha256), str(obj["ext"])))


def _rollback_project_import(
    db: Database,
    storage: StorageManager,
    *,
    pid: str,
    created_fids: Sequence[str],
    created_chapter_ids: Sequence[str] = (),
) -> None:
    """导入到已有项目失败时的补偿：只删**本次**新建的 chapter / file（+ 归零的孤儿 blob）。

    与 team 版 `_rollback_import` 的差别：**不删已有文件/章节、不删 project**；`project.updated_at`
    只在最后成功事务里改，失败无需还原。
    """
    if not created_fids and not created_chapter_ids:
        return
    orphan_blobs: list[tuple[str, str]] = []
    try:
        with db.transaction() as conn:
            for chapter_id in created_chapter_ids:
                conn.execute("DELETE FROM chapter WHERE chapter_id = ?", (chapter_id,))
            for fid in created_fids:
                row = conn.execute("SELECT sha256 FROM file WHERE fid = ?", (fid,)).fetchone()
                conn.execute("DELETE FROM file WHERE fid = ?", (fid,))
                sha = row["sha256"] if row is not None else None
                if sha:
                    _decrement_image_object(conn, str(sha), orphan_blobs)
    except Exception:  # noqa: BLE001 - 回滚失败只记录，不掩盖原始异常
        logger.exception("project ebook import rollback failed (project=%s)", pid)
        return
    for sha, ext in orphan_blobs:
        try:
            storage.remove_image(sha, ext)
        except Exception:  # noqa: BLE001 - pragma: no cover
            logger.warning("project ebook rollback: failed to remove orphan blob %s", sha)


def import_selection_into_project(
    db: Database,
    storage: StorageManager,
    *,
    data_dir: str | Path,
    meta: dict[str, Any],
    project_id: str,
    chapter_indexes: Sequence[int],
) -> dict[str, Any]:
    """按选中章节把电子书页图 + 章节**追加导入到已有本地项目**（task-197）。

    * token 归属先由路由 `ensure_token_scope(..., scope="project", project_id=pid)` 校验；
    * 限额 = 已有图片页数 / `SUM(file_size_kb)` + 本次选中（`check_selection_limits`，超限 422，
      未超限才动库）；
    * 新页走现有 `import_image`（内容寻址 / image_object refcount / 本地限额兜底）；`page_rank`
      续接项目尾部；文件名从 `已有最大数字前缀+1` 起（空项目 = `0001`），不与已有重名；
    * 新章仅选中章：`type=AUTO`、`seq = 现有最大 AUTO seq + 1 …`、`custom_name=章标题(≤80)`、
      `start_file=该章第一页`；
    * 任意失败 → `_rollback_project_import` 只回滚本次新建（不动已有数据/项目），token 保留可重试；
    * 成功 → 删 token，返回 `{projectID, chapters, pages, message}`。
    """
    indexes = normalize_chapter_indexes(meta, chapter_indexes)
    selected = selected_chapters(meta, indexes)
    page_indexes = selection_page_indexes(meta, indexes)

    limits = load_limits(storage.root)
    count_row = db.query_one(
        "SELECT COUNT(*) AS c FROM file WHERE pid = ? AND type = ?", (project_id, FILE_TYPE_IMAGE)
    )
    size_row = db.query_one(
        "SELECT COALESCE(SUM(file_size_kb), 0) AS s FROM file WHERE pid = ? AND type = ?",
        (project_id, FILE_TYPE_IMAGE),
    )
    current_pages = int(count_row["c"] or 0) if count_row is not None else 0
    current_kb = int(size_row["s"] or 0) if size_row is not None else 0
    check_selection_limits(
        meta, indexes, limits, current_pages=current_pages, current_kb=current_kb
    )

    token = str(meta.get("token") or "")
    try:
        staging_dir = _token_dir(data_dir, token)
    except EbookError:  # pragma: no cover - meta 来自 load_staged_meta，token 已校验
        staging_dir = ebooks_root(data_dir) / token
    pages_dir = staging_dir / "pages"
    ts = now_ms()

    existing_rows = db.query_all(
        "SELECT name FROM file WHERE pid = ? AND type = ?", (project_id, FILE_TYPE_IMAGE)
    )
    existing_names = [str(row["name"]) for row in existing_rows]
    next_number = next_page_number(existing_names, current_pages)
    used_names = set(existing_names)

    seq_row = db.query_one(
        "SELECT COALESCE(MAX(seq), 0) AS m FROM chapter "
        "WHERE project_id = ? AND type = 0 AND seq >= 1",
        (project_id,),
    )
    next_seq = int(seq_row["m"] or 0) + 1 if seq_row is not None else 1

    page_fids: dict[int, str] = {}
    created_fids: list[str] = []
    chapter_rows: list[tuple[str, int, str, str]] = []
    try:
        for page_index in page_indexes:
            page = meta["pages"][page_index]
            page_path = pages_dir / str(page["name"])
            try:
                data = page_path.read_bytes()
            except OSError as exc:
                raise EbookError(
                    500,
                    "EBOOK_PAGE_MISSING",
                    f"电子书临时页面文件缺失（第 {page_index + 1} 页），请重新上传电子书",
                    pageIndex=page_index,
                ) from exc
            ext = str(page.get("ext") or "jpg")
            while True:
                target_name = f"{next_number:04d}.{ext}"
                if target_name not in used_names:
                    break
                next_number += 1
            next_number += 1
            used_names.add(target_name)
            outcome = import_image(db, storage, project_id, target_name, data)
            if outcome.status != STATUS_ADDED or not outcome.fid:
                if outcome.reason in ("LOCAL_LIMIT_PAGES", "LOCAL_LIMIT_SIZE"):
                    raise EbookError(
                        422,
                        outcome.reason,
                        outcome.detail or "所选章节超过本地单项目限额",
                        limit=outcome.limit,
                        current=outcome.current,
                        adding=outcome.adding,
                        expected=outcome.expected,
                        exceeded=outcome.exceeded,
                        unit=outcome.unit,
                        reason=outcome.reason,
                    )
                raise EbookError(
                    500,
                    "EBOOK_IMPORT_FAILED",
                    f"导入第 {page_index + 1} 页失败：{outcome.detail or outcome.reason}",
                    reason=outcome.reason,
                    pageIndex=page_index,
                )
            created_fids.append(str(outcome.fid))
            page_fids[page_index] = str(outcome.fid)

        for position, chapter in enumerate(selected):
            anchor = page_fids.get(int(chapter["startPage"]))
            if anchor is None:  # pragma: no cover - page_indexes 已覆盖每章首页
                raise EbookError(
                    500,
                    "EBOOK_IMPORT_FAILED",
                    f"章节「{chapter.get('title')}」缺少起始页，无法建立章节锚点",
                )
            chapter_rows.append(
                (
                    new_id(PREFIX_CHAPTER),
                    next_seq + position,
                    _clean_text(str(chapter.get("title") or ""), limit=MAX_CHAPTER_TITLE_LEN),
                    anchor,
                )
            )
        with db.transaction() as conn:
            for chapter_id, seq, custom_name, anchor in chapter_rows:
                conn.execute(
                    "INSERT INTO chapter(chapter_id, project_id, type, seq, custom_name, start_file_id, "
                    "thumbnail, create_time, edit_time, dirty) VALUES (?, ?, 0, ?, ?, ?, '', ?, ?, 1)",
                    (chapter_id, project_id, seq, custom_name, anchor, ts, ts),
                )
            conn.execute(
                "UPDATE project SET updated_at = ?, dirty = 1 WHERE pid = ?", (ts, project_id)
            )
    except BaseException:
        _rollback_project_import(
            db,
            storage,
            pid=project_id,
            created_fids=created_fids,
            created_chapter_ids=[row[0] for row in chapter_rows],
        )
        raise

    cleanup_staged(data_dir, token)
    return {
        "projectID": project_id,
        "chapters": len(chapter_rows),
        "pages": len(created_fids),
        # 与 ebook-web（task-196）同文案
        "message": "导入成功，已追加到项目",
    }


# ---------------------------------------------------------------------------
# task-201：译文占位项目（Labelplus 先传译文）→ gate / projectContext / 合并导入
# ---------------------------------------------------------------------------
#: 项目已有真实图片 → 禁止 EPUB/PDF 导入（与 ebook-web 同文案）
PROJECT_HAS_IMAGES_CODE = "EBOOK_PROJECT_HAS_IMAGES"
PROJECT_HAS_IMAGES_MESSAGE = "当前项目已有图片，不能使用 EPUB / PDF 导入"
#: 0 页可导（如 unmatchedPages=skip 且 name 模式 0 匹配）→ 422，token 保留、无写入
NOTHING_TO_IMPORT_CODE = "EBOOK_NOTHING_TO_IMPORT"
NOTHING_TO_IMPORT_MESSAGE = (
    "所选章节没有可导入的页面：未匹配到译文（可改用按顺序匹配，或选择导入未匹配页）"
)
MERGE_INVALID_CODE = "EBOOK_MERGE_INVALID"
MERGE_MATCH_MODES = ("name", "order")
MERGE_UNMATCHED_MODES = ("skip", "import")
#: 合并路径成功文案（与 ebook-web 对齐）；无占位 v2 仍「导入成功，已追加到项目」
MERGE_SUCCESS_MESSAGE = "导入成功，已合并译文并追加图片"


def project_has_real_images(db: Database, project_id: str) -> bool:
    """项目是否存在**真实图片** file（task-201 gate）。

    占位 file（Labelplus 先上传译文）= `sha256 IS NULL` 且 `file_size_kb = 0`；
    真实图片 = `sha256 IS NOT NULL` 或 `file_size_kb > 0`（任何一条 image file 即算已有图片）。
    """
    row = db.query_one(
        "SELECT 1 AS one FROM file WHERE pid = ? AND type = ? "
        "AND (sha256 IS NOT NULL OR file_size_kb > 0) LIMIT 1",
        (project_id, FILE_TYPE_IMAGE),
    )
    return row is not None


def ensure_project_allows_ebook_import(db: Database, project_id: str) -> None:
    """gate：项目已有真实图片 → 422 `EBOOK_PROJECT_HAS_IMAGES`（project inspect/import 共用）。"""
    if project_has_real_images(db, project_id):
        raise EbookError(
            422,
            PROJECT_HAS_IMAGES_CODE,
            PROJECT_HAS_IMAGES_MESSAGE,
            reason=PROJECT_HAS_IMAGES_CODE,
        )


def project_image_rows(db: Database, project_id: str) -> list[Any]:
    """项目全部图片 file（含占位），按页序（与 /files、chapters、progress 同口径）。"""
    return db.query_all(
        "SELECT * FROM file WHERE pid = ? AND type = ? "
        "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
        (project_id, FILE_TYPE_IMAGE),
    )


def project_translation_files(db: Database, project_id: str) -> list[str]:
    """Labelplus 占位文件名（项目图片页序）；空项目 = []。"""
    return [str(row["name"]) for row in project_image_rows(db, project_id)]


def build_project_context(
    db: Database, *, project_id: str, meta: dict[str, Any]
) -> dict[str, Any]:
    """project inspect 的 `projectContext`（task-201；team inspect 不加）。

    * translationFiles = 项目全部图片 file 的 name（gate 后 = 全是占位），按项目图片页序；
    * pageSources = 每页来源（EPUB zip 内路径 / PDF `pdf:N`），len == pageCount；
    * pageSizeKb = 每页 ceil(size/1024)（min 1，与 `chapters[].sizeKb` 同口径），
      len == pageCount、Σ == totalSizeKb（additive，与 ebook-web 对齐）。
    """
    files = project_image_rows(db, project_id)
    pages = meta.get("pages") or []
    kind = str(meta.get("kind") or "")
    page_sources: list[str] = []
    page_size_kb: list[int] = []
    for index, page in enumerate(pages):
        source = str(page.get("source") or "")
        if not source and kind == "pdf":
            source = f"pdf:{index + 1}"  # 老 token（task-197 前签发）兼容
        page_sources.append(source)
        page_size_kb.append(_page_size_kb(page))
    return {
        "hasImages": project_has_real_images(db, project_id),
        "translationCount": len(files),
        "translationFiles": [str(row["name"]) for row in files],
        "pageSources": page_sources,
        "pageSizeKb": page_size_kb,
    }


def normalize_merge_options(raw: Any) -> dict[str, str]:
    """校验并归一 `import.merge`：默认 `{matchMode:"name", unmatchedPages:"import"}`。

    非法 → 422 `EBOOK_MERGE_INVALID`（文案与 ebook-web 对齐）。
    """
    if raw is None:
        return {"matchMode": "name", "unmatchedPages": "import"}
    if not isinstance(raw, dict):
        raise EbookError(422, MERGE_INVALID_CODE, "merge 必须是对象", field="merge")
    match_mode = raw["matchMode"] if "matchMode" in raw else "name"
    unmatched = raw["unmatchedPages"] if "unmatchedPages" in raw else "import"
    if match_mode not in MERGE_MATCH_MODES:
        raise EbookError(
            422, MERGE_INVALID_CODE, "matchMode 只能为 name 或 order", field="merge.matchMode"
        )
    if unmatched not in MERGE_UNMATCHED_MODES:
        raise EbookError(
            422,
            MERGE_INVALID_CODE,
            "unmatchedPages 只能为 skip 或 import",
            field="merge.unmatchedPages",
        )
    return {"matchMode": str(match_mode), "unmatchedPages": str(unmatched)}


def _merge_stem_key(name: str) -> str:
    """文件名/路径 → 匹配 key：basename 去扩展名后小写。"""
    text = str(name or "").replace("\\", "/").strip()
    if not text:
        return ""
    stem, _ext = posixpath.splitext(posixpath.basename(text))
    return stem.strip().lower()


def _merge_page_keys(page: dict[str, Any], page_index: int) -> list[str]:
    """一页的候选匹配 key：`stem(basename(source))`（若有）与 `str(pageIndex+1)`。"""
    keys: list[str] = []
    source = str(page.get("source") or "")
    if source:
        key = _merge_stem_key(source)
        if key:
            keys.append(key)
    index_key = str(page_index + 1)
    if index_key not in keys:
        keys.append(index_key)
    return keys


def _merge_keys_equal(a: str, b: str) -> bool:
    """小写相等，或两者都是纯数字且数值相等（001 ↔ 1、0001 ↔ 1）。"""
    if not a or not b:
        return False
    if a == b:
        return True
    return (
        a.isascii()
        and b.isascii()
        and a.isdigit()
        and b.isdigit()
        and int(a) == int(b)
    )


def match_pages_for_merge(
    meta: dict[str, Any],
    translation_files: Sequence[str],
    *,
    match_mode: str = "name",
) -> dict[int, int]:
    """全书页 ↔ 译文占位下标 一一匹配（返回 `{pageIndex: translationIndex}`）。

    * name：页候选 key **按顺序** = `[stem(basename(source)), str(i+1)]`（`i` = 全书 0 基页号）；
      **key 外层**（与 ebook-web task-200 最终确认）：先用 source stem 在译文里找第一个未用匹配；
      未命中再用页码 `str(i+1)` 找第一个未用匹配（译文 key = `stem(name)`；小写相等，或二者同为
      ASCII 纯数字且数值相等）。即 **source stem 优先于页码**（T=[001.jpg, IMG0000.jpg]、页 0
      source=img0000 → 命中 IMG0000.jpg，不会被页码 1 抢走 001.jpg）。
    * order：页 i ↔ 译文 i（`i < len(translationFiles)`）。
    匹配对全部页计算（与选中章节无关）；调用方再按选中页取子集。
    """
    pages = meta.get("pages") or []
    files = [str(name) for name in translation_files]
    if match_mode == "order":
        return {index: index for index in range(min(len(pages), len(files)))}
    if match_mode != "name":
        raise EbookError(
            422, MERGE_INVALID_CODE, "matchMode 只能为 name 或 order", field="merge.matchMode"
        )
    file_keys = [_merge_stem_key(name) for name in files]
    used: set[int] = set()
    matches: dict[int, int] = {}
    for page_index, page in enumerate(pages):
        keys = _merge_page_keys(page, page_index)
        chosen: int | None = None
        for key in keys:  # key 外层：source stem 优先，其次页码
            for file_index, file_key in enumerate(file_keys):
                if file_index in used:
                    continue
                if _merge_keys_equal(file_key, key):
                    chosen = file_index
                    break
            if chosen is not None:
                break
        if chosen is not None:
            matches[page_index] = chosen
            used.add(chosen)
    return matches


def plan_merge_selection(
    meta: dict[str, Any],
    chapter_indexes: Sequence[int],
    translation_files: Sequence[str],
    *,
    match_mode: str = "name",
    unmatched_pages: str = "import",
) -> dict[str, Any]:
    """merge 计划：选中页 → toMerge `[(pageIndex, translationIndex)]`、toCreate `[pageIndex]`。"""
    if unmatched_pages not in MERGE_UNMATCHED_MODES:
        raise EbookError(
            422,
            MERGE_INVALID_CODE,
            "unmatchedPages 只能为 skip 或 import",
            field="merge.unmatchedPages",
        )
    indexes = normalize_chapter_indexes(meta, chapter_indexes)
    selected_pages = selection_page_indexes(meta, indexes)
    matches = match_pages_for_merge(meta, translation_files, match_mode=match_mode)
    to_merge = [
        (page_index, matches[page_index])
        for page_index in selected_pages
        if page_index in matches
    ]
    unmatched = [page_index for page_index in selected_pages if page_index not in matches]
    to_create = list(unmatched) if unmatched_pages == "import" else []
    imported = sorted([page_index for page_index, _ in to_merge] + to_create)
    return {
        "chapterIndexes": indexes,
        "selectedPages": selected_pages,
        "matches": matches,
        "toMerge": to_merge,
        "toCreate": to_create,
        "unmatchedSelected": unmatched,
        "importedPages": imported,
    }


def check_merge_limits(
    *,
    limits: LocalLimits,
    current_pages: int,
    current_kb: int,
    to_merge_count: int,
    to_create_count: int,
    adding_kb_all: int,
) -> None:
    """合并口径限额（task-201，与 ebook-web 同构）：

    * 页数：`current_pages`（= 全部图片 file，**含占位**）+ **新增** `len(to_create)`；匹配回填
      占位的页不新增页；超 → 422 `LOCAL_LIMIT_PAGES`（adding = 新增页数）。
    * 大小：`current_kb`（= Σ file_size_kb）+ **全部导入页** `Σ ceil(bytes/1024)`（含回填占位）；
      超 → 422 `LOCAL_LIMIT_SIZE`（adding = adding_kb_all）。
    * 本地无独立平均上限 / 无原图豁免（页数、总大小都判）。
    """
    adding_new = int(to_create_count)
    expected_pages = int(current_pages) + adding_new
    max_pages = int(limits.max_pages_per_project)
    if expected_pages > max_pages:
        exceeded = expected_pages - max_pages
        message = (
            f"导入后项目将达到 {expected_pages} 页，超过本地单项目页数上限 {max_pages} 页"
            f"（超出 {exceeded} 页；本次新增 {adding_new} 页）。"
            "请减少选中章节，或到「本地工具」页的「本地限制」里调大上限。"
        )
        raise EbookError(
            422,
            "LOCAL_LIMIT_PAGES",
            message,
            limit=max_pages,
            current=int(current_pages),
            adding=adding_new,
            expected=expected_pages,
            exceeded=exceeded,
            unit="page",
            reason="LOCAL_LIMIT_PAGES",
        )
    max_kb = int(limits.max_project_size_kb)
    expected_kb = int(current_kb) + int(adding_kb_all)
    if expected_kb > max_kb:
        exceeded = expected_kb - max_kb
        message = (
            f"所选章节图片共 {_kb_text(int(adding_kb_all))}，导入后项目总大小将达到 "
            f"{_kb_text(expected_kb)}，超过本地单项目体积上限 {limits.max_project_size_mb} MB"
            f"（{max_kb} KB），超出 {_kb_text(exceeded)}。"
            "请减少选中章节，或到「本地工具」页的「本地限制」里调大上限。"
        )
        raise EbookError(
            422,
            "LOCAL_LIMIT_SIZE",
            message,
            limit=max_kb,
            current=int(current_kb),
            adding=int(adding_kb_all),
            expected=expected_kb,
            exceeded=exceeded,
            unit="kb",
            reason="LOCAL_LIMIT_SIZE",
        )


def _fill_placeholder_file(
    db: Database,
    storage: StorageManager,
    *,
    fid: str,
    data: bytes,
    info: Any,
    ts: int,
) -> dict[str, Any]:
    """把页图填入原占位 file（保持 fid/name/page_rank/sort_name/sources/translations）。

    只更新 `sha256/file_size_kb/width/height/content_type/updated_at/dirty`；`image_object`
    引用同 `import_image`（内容寻址，ref_count +1）。返回回滚快照（原占位各字段旧值）。
    """
    row = db.query_one("SELECT * FROM file WHERE fid = ?", (fid,))
    if row is None:
        raise EbookError(500, "EBOOK_IMPORT_FAILED", f"译文占位文件不存在：{fid}", fid=fid)
    if row["sha256"] or int(row["file_size_kb"] or 0) > 0:
        raise EbookError(
            422, PROJECT_HAS_IMAGES_CODE, PROJECT_HAS_IMAGES_MESSAGE, reason=PROJECT_HAS_IMAGES_CODE
        )
    snapshot = {
        "fid": fid,
        "new_sha256": info.sha256,
        "new_ext": info.ext,
        "old_sha256": row["sha256"],
        "old_file_size_kb": row["file_size_kb"],
        "old_width": row["width"],
        "old_height": row["height"],
        "old_content_type": row["content_type"],
        "old_updated_at": row["updated_at"],
        "old_dirty": row["dirty"],
    }
    storage.put_image(data, info.sha256, info.ext)
    with db.transaction() as conn:
        obj = conn.execute(
            "SELECT ref_count FROM image_object WHERE sha256 = ?", (info.sha256,)
        ).fetchone()
        if obj is None:
            conn.execute(
                "INSERT INTO image_object(sha256, ext, bytes, width, height, origin, ref_count, "
                "created_at, last_used_at) VALUES (?, ?, ?, ?, ?, 'local', 1, ?, ?)",
                (info.sha256, info.ext, info.size_bytes, info.width, info.height, ts, ts),
            )
        else:
            conn.execute(
                "UPDATE image_object SET ref_count = ref_count + 1, last_used_at = ? WHERE sha256 = ?",
                (ts, info.sha256),
            )
        conn.execute(
            "UPDATE file SET sha256 = ?, file_size_kb = ?, width = ?, height = ?, content_type = ?, "
            "updated_at = ?, dirty = 1 WHERE fid = ?",
            (
                info.sha256,
                file_size_kb(info.size_bytes),
                info.width,
                info.height,
                info.content_type,
                ts,
                fid,
            ),
        )
    return snapshot


def _rollback_project_merge(
    db: Database,
    storage: StorageManager,
    *,
    pid: str,
    created_fids: Sequence[str],
    created_chapter_ids: Sequence[str] = (),
    filled: Sequence[dict[str, Any]] = (),
    attempted_blobs: Sequence[tuple[str, str]] = (),
) -> None:
    """合并导入失败补偿：删本次新建 chapter/file；**把已回填的占位还原**为占位态。

    * 占位还原：`sha256=NULL, file_size_kb=0, width/height/content_type=NULL, updated_at/dirty=旧值`；
      `fid/name/page_rank/sort_name/created_at/sources/translations` 从未改动，天然保留；
    * image_object ref_count 递减（新建页 + 回填页），归零删对象 + 孤儿 blob；
    * 不删已有文件/章节/项目；`project.updated_at` 只在成功事务里改；
    * 最后清理 `put_image` 已落盘但 DB 未写成（无 image_object 行）的孤儿 blob。
    """
    orphan_blobs: list[tuple[str, str]] = []
    try:
        with db.transaction() as conn:
            for chapter_id in created_chapter_ids:
                conn.execute("DELETE FROM chapter WHERE chapter_id = ?", (chapter_id,))
            for fid in created_fids:
                row = conn.execute("SELECT sha256 FROM file WHERE fid = ?", (fid,)).fetchone()
                conn.execute("DELETE FROM file WHERE fid = ?", (fid,))
                sha = row["sha256"] if row is not None else None
                if sha:
                    _decrement_image_object(conn, str(sha), orphan_blobs)
            for item in reversed(list(filled)):
                _decrement_image_object(conn, str(item["new_sha256"]), orphan_blobs)
                conn.execute(
                    "UPDATE file SET sha256 = ?, file_size_kb = ?, width = ?, height = ?, "
                    "content_type = ?, updated_at = ?, dirty = ? WHERE fid = ?",
                    (
                        item["old_sha256"],
                        item["old_file_size_kb"],
                        item["old_width"],
                        item["old_height"],
                        item["old_content_type"],
                        item["old_updated_at"],
                        item["old_dirty"],
                        item["fid"],
                    ),
                )
    except Exception:  # noqa: BLE001 - 回滚失败只记录，不掩盖原始异常
        logger.exception("project ebook merge rollback failed (project=%s)", pid)
        return
    for sha, ext in orphan_blobs:
        try:
            storage.remove_image(sha, ext)
        except Exception:  # noqa: BLE001 - pragma: no cover
            logger.warning("project ebook merge rollback: failed to remove orphan blob %s", sha)
    for sha, ext in attempted_blobs:
        try:
            if db.query_one("SELECT 1 AS one FROM image_object WHERE sha256 = ?", (sha,)) is None:
                storage.remove_image(sha, ext)
        except Exception:  # noqa: BLE001 - pragma: no cover
            logger.warning("project ebook merge rollback: orphan blob cleanup failed %s", sha)


def import_selection_into_project_merge(
    db: Database,
    storage: StorageManager,
    *,
    data_dir: str | Path,
    meta: dict[str, Any],
    project_id: str,
    chapter_indexes: Sequence[int],
    merge: Any = None,
) -> dict[str, Any]:
    """task-201：把 EPUB/PDF 选中章节**合并**进「Labelplus 先上传译文」的占位项目。

    * 无占位（项目无 image file）→ 完全走 task-197 `import_selection_into_project`（merge 忽略）；
    * 有占位 → name/order 匹配、未匹配页 skip/import；只回填匹配到的占位（不新建重复 file），
      未匹配且 import 的页续编新 file（追加尾部）；章只为有导入页的选中章建，seq 接续；
    * 限额按合并口径（页数只加新页；大小含回填占位页）；超限/无页可导/校验错 → 不写库、token 保留；
    * 失败回滚本次：新建 file/chapter 撤销 + 占位还原（sources/translations 不变）；
    * 成功删 token，返回 `{projectID, chapters, pages, message}`。
    """
    options = normalize_merge_options(merge)
    match_mode = options["matchMode"]
    unmatched_mode = options["unmatchedPages"]

    translation_rows = project_image_rows(db, project_id)
    if not translation_rows:
        return import_selection_into_project(
            db,
            storage,
            data_dir=data_dir,
            meta=meta,
            project_id=project_id,
            chapter_indexes=chapter_indexes,
        )
    if any(
        row["sha256"] is not None or int(row["file_size_kb"] or 0) > 0
        for row in translation_rows
    ):
        raise EbookError(
            422, PROJECT_HAS_IMAGES_CODE, PROJECT_HAS_IMAGES_MESSAGE, reason=PROJECT_HAS_IMAGES_CODE
        )
    translation_files = [str(row["name"]) for row in translation_rows]

    plan = plan_merge_selection(
        meta,
        chapter_indexes,
        translation_files,
        match_mode=match_mode,
        unmatched_pages=unmatched_mode,
    )
    indexes = plan["chapterIndexes"]
    selected = selected_chapters(meta, indexes)
    to_merge: list[tuple[int, int]] = plan["toMerge"]
    to_create: list[int] = plan["toCreate"]
    imported_pages: list[int] = plan["importedPages"]
    if not imported_pages:
        # 如 skip + name 模式 0 匹配：不写库、token 保留（可改 order / import 重试）
        raise EbookError(
            422,
            NOTHING_TO_IMPORT_CODE,
            NOTHING_TO_IMPORT_MESSAGE,
            reason=NOTHING_TO_IMPORT_CODE,
            matchMode=match_mode,
            unmatchedPages=unmatched_mode,
            selectedPages=len(plan["selectedPages"]),
            matchedPages=0,
        )

    pages = meta.get("pages") or []
    limits = load_limits(storage.root)
    current_pages = len(translation_rows)
    current_kb = sum(int(row["file_size_kb"] or 0) for row in translation_rows)
    adding_kb_all = sum(file_size_kb(int(pages[i]["size"])) for i in imported_pages)
    check_merge_limits(
        limits=limits,
        current_pages=current_pages,
        current_kb=current_kb,
        to_merge_count=len(to_merge),
        to_create_count=len(to_create),
        adding_kb_all=adding_kb_all,
    )

    token = str(meta.get("token") or "")
    try:
        staging_dir = _token_dir(data_dir, token)
    except EbookError:  # pragma: no cover - meta 来自 load_staged_meta，token 已校验
        staging_dir = ebooks_root(data_dir) / token
    pages_dir = staging_dir / "pages"
    ts = now_ms()

    existing_rows = db.query_all(
        "SELECT name FROM file WHERE pid = ? AND type = ?", (project_id, FILE_TYPE_IMAGE)
    )
    existing_names = [str(row["name"]) for row in existing_rows]
    next_number = next_page_number(existing_names, current_pages)
    used_names = set(existing_names)

    seq_row = db.query_one(
        "SELECT COALESCE(MAX(seq), 0) AS m FROM chapter "
        "WHERE project_id = ? AND type = 0 AND seq >= 1",
        (project_id,),
    )
    next_seq = int(seq_row["m"] or 0) + 1 if seq_row is not None else 1

    page_fids: dict[int, str] = {}
    created_fids: list[str] = []
    filled: list[dict[str, Any]] = []
    attempted_blobs: list[tuple[str, str]] = []
    chapter_rows: list[tuple[str, int, str, str]] = []
    try:
        # ① 回填匹配到的占位：保持 fid/name/page_rank/sort_name/sources/translations 不变
        for page_index, translation_index in to_merge:
            page = pages[page_index]
            page_path = pages_dir / str(page["name"])
            try:
                data = page_path.read_bytes()
            except OSError as exc:
                raise EbookError(
                    500,
                    "EBOOK_PAGE_MISSING",
                    f"电子书临时页面文件缺失（第 {page_index + 1} 页），请重新上传电子书",
                    pageIndex=page_index,
                ) from exc
            info = inspect_image_bytes(data)
            attempted_blobs.append((info.sha256, info.ext))
            fid = str(translation_rows[translation_index]["fid"])
            snapshot = _fill_placeholder_file(
                db, storage, fid=fid, data=data, info=info, ts=ts
            )
            filled.append(snapshot)
            page_fids[page_index] = fid

        # ② 未匹配且 import 的页：续编新 file（追加尾部；避开已有占位名）
        for page_index in to_create:
            page = pages[page_index]
            page_path = pages_dir / str(page["name"])
            try:
                data = page_path.read_bytes()
            except OSError as exc:
                raise EbookError(
                    500,
                    "EBOOK_PAGE_MISSING",
                    f"电子书临时页面文件缺失（第 {page_index + 1} 页），请重新上传电子书",
                    pageIndex=page_index,
                ) from exc
            ext = str(page.get("ext") or "jpg")
            while True:
                target_name = f"{next_number:04d}.{ext}"
                if target_name not in used_names:
                    break
                next_number += 1
            next_number += 1
            used_names.add(target_name)
            outcome = import_image(db, storage, project_id, target_name, data)
            if outcome.status != STATUS_ADDED or not outcome.fid:
                if outcome.reason in ("LOCAL_LIMIT_PAGES", "LOCAL_LIMIT_SIZE"):
                    raise EbookError(
                        422,
                        outcome.reason,
                        outcome.detail or "所选章节超过本地单项目限额",
                        limit=outcome.limit,
                        current=outcome.current,
                        adding=outcome.adding,
                        expected=outcome.expected,
                        exceeded=outcome.exceeded,
                        unit=outcome.unit,
                        reason=outcome.reason,
                    )
                raise EbookError(
                    500,
                    "EBOOK_IMPORT_FAILED",
                    f"导入第 {page_index + 1} 页失败：{outcome.detail or outcome.reason}",
                    reason=outcome.reason,
                    pageIndex=page_index,
                )
            created_fids.append(str(outcome.fid))
            page_fids[page_index] = str(outcome.fid)

        # ③ 章：只选中的、且至少有 1 个导入页的章；seq 接续（全 skip 的章不建、不占号）
        for chapter in selected:
            start = int(chapter["startPage"])
            end = int(chapter["endPage"])
            chapter_pages = [p for p in range(start, end + 1) if p in page_fids]
            if not chapter_pages:
                continue
            chapter_rows.append(
                (
                    new_id(PREFIX_CHAPTER),
                    next_seq + len(chapter_rows),
                    _clean_text(str(chapter.get("title") or ""), limit=MAX_CHAPTER_TITLE_LEN),
                    page_fids[chapter_pages[0]],
                )
            )
        with db.transaction() as conn:
            for chapter_id, seq, custom_name, anchor in chapter_rows:
                conn.execute(
                    "INSERT INTO chapter(chapter_id, project_id, type, seq, custom_name, start_file_id, "
                    "thumbnail, create_time, edit_time, dirty) VALUES (?, ?, 0, ?, ?, ?, '', ?, ?, 1)",
                    (chapter_id, project_id, seq, custom_name, anchor, ts, ts),
                )
            conn.execute(
                "UPDATE project SET updated_at = ?, dirty = 1 WHERE pid = ?", (ts, project_id)
            )
    except BaseException:
        _rollback_project_merge(
            db,
            storage,
            pid=project_id,
            created_fids=created_fids,
            created_chapter_ids=[row[0] for row in chapter_rows],
            filled=filled,
            attempted_blobs=attempted_blobs,
        )
        raise

    cleanup_staged(data_dir, token)
    return {
        "projectID": project_id,
        "chapters": len(chapter_rows),
        "pages": len(page_fids),
        "message": MERGE_SUCCESS_MESSAGE,
    }
