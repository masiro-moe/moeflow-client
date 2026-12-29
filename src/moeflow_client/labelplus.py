"""Labelplus TXT 解析 + 「译文-first」占位项目落库（task-203）。

背景：用户要求「先上传译文创建项目、再导入 EPUB/PDF 合并译文+图片」。
`POST /local/v1/user/projects`（`api/v1compat.py`）与
`POST /local/v1/workspace/projects`（`api/workspace.py`）收到 `labelplus_txt` 时：

1. 按 backend-v1 `app/utils/labelplus.py` 的同一套规则解析 TXT（文件行 / 标签行 /
   其余行累积为译文，末尾去一个 `\\n`）；
2. 同一事务里写 project → **占位 file**（type=IMAGE、无原图：sha256 NULL、
   file_size_kb=0、width/height/content_type NULL、page_rank = TXT 文件顺序）→
   source（content=""、x / y / position_type）→ translation（content=译文，
   target_language = 项目唯一目标语言）。

占位 file 的定义与 `ebook-client`（task-201）的合并逻辑对齐：只看 file 表
`type=2 AND sha256 IS NULL AND file_size_kb=0` 即「仅译文占位」；**不建 image_object /
blob**，也**不建 chapter**（章节由 ebook 导入按 EPUB 重建）。
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field

from .errors import ApiError
from .ids import PREFIX_FILE, PREFIX_SOURCE, PREFIX_TRANSLATION, new_id
from .models import FILE_TYPE_IMAGE, build_sort_name

__all__ = [
    "LabelplusFile",
    "LabelplusImportStats",
    "LabelplusLabel",
    "LabelplusParseError",
    "insert_labelplus_placeholders",
    "parse_labelplus",
    "prepare_labelplus_for_create",
]

#: 文件行：`>>>>>>>>[001.jpg]<<<<<<<<`（前后可有任意内容；同 backend-v1 `load_from_labelplus`）
_FILE_LINE_RE = re.compile(r".+>>>\[(.+)\]<<<.+")
#: 标签行：`----------------[1]----------------[0.509,0.270,1]` → x, y, position_type
_LABEL_LINE_RE = re.compile(r".+---\[.+\]---.+\[(.+),(.+),(.+)\]")

#: 与 `SourcePositionType` 同值：1 = IN（框内）、2 = OUT（框外）
POSITION_TYPES = (1, 2)


class LabelplusParseError(ValueError):
    """Labelplus TXT 不是可解析的格式（message 为中文可展示原因）。"""


@dataclass
class LabelplusLabel:
    x: float
    y: float
    position_type: int
    translation: str = ""


@dataclass
class LabelplusFile:
    file_name: str
    labels: list[LabelplusLabel] = field(default_factory=list)


def _parse_coordinate(raw: str, axis: str, lineno: int) -> float:
    text = raw.strip()
    try:
        value = float(text)
    except ValueError:
        raise LabelplusParseError(
            f"第 {lineno} 行标签的 {axis} 坐标不是数字：{text!r}（应形如 0.509）"
        ) from None
    if not math.isfinite(value) or value < 0 or value > 1:
        raise LabelplusParseError(f"第 {lineno} 行标签的 {axis} 坐标超出 0~1 范围：{text!r}")
    return value


def _parse_position_type(raw: str, lineno: int) -> int:
    text = raw.strip()
    try:
        value = int(text)
    except ValueError:
        raise LabelplusParseError(
            f"第 {lineno} 行标签的位置类型不是整数：{text!r}（只能是 1=框内 或 2=框外）"
        ) from None
    if value not in POSITION_TYPES:
        raise LabelplusParseError(
            f"第 {lineno} 行标签的位置类型只能是 1（框内）或 2（框外），收到 {text!r}"
        )
    return value


def parse_labelplus(text: str) -> list[LabelplusFile]:
    """按 backend-v1 `load_from_labelplus` 的规则解析 Labelplus TXT。

    * 文件行 → 新 `LabelplusFile`（name = 组 1）；
    * 标签行 → 新 label（x, y, position_type），之前累积的文本算上一个 label 的译文；
    * 其余行 → 累积到当前 label 的译文（逐行 `\\n` 连接；末尾去掉**一个** `\\n`）；
    * 文件头 / 首个文件行之前 / 标签行之前（但已有文件行之后）的其余文本忽略。

    与 backend 解析器的差别（都是为了让「非法 TXT → 422」而不是静默成功 / 500）：
    * 标签行出现在任何文件行之前 → 报错（backend 会 IndexError）；
    * x / y 必须是 0~1 的有限数、position_type 必须是 1/2（backend 只做 float()/int()）；
    * 文件名去首尾空白后不能为空、不能重复（本地 `file` 表有 `(pid, parent_fid, name)` 唯一键）；
    * 全文至少有一个文件行（backend 返回 []；本地照做会建出没有占位的空项目）。
    """
    if not isinstance(text, str):
        raise LabelplusParseError("Labelplus TXT 必须是文本")
    lines = text.lstrip("\ufeff").splitlines()

    files: list[LabelplusFile] = []
    seen_names: set[str] = set()
    current_file: LabelplusFile | None = None
    current_label: LabelplusLabel | None = None
    pending: list[str] = []

    def finish_label() -> None:
        nonlocal current_label, pending
        if current_label is not None:
            content = "".join(line + "\n" for line in pending)
            content = content.removesuffix("\n")
            current_label.translation = content
        current_label = None
        pending = []

    for lineno, line in enumerate(lines, start=1):
        # ① 文件行
        file_match = _FILE_LINE_RE.match(line)
        if file_match and file_match.group(1):
            finish_label()
            file_name = file_match.group(1).strip()
            if not file_name:
                raise LabelplusParseError(f"第 {lineno} 行文件行的文件名为空")
            if file_name in seen_names:
                raise LabelplusParseError(
                    f"第 {lineno} 行文件行的文件名重复：{file_name!r}；同一项目内文件名必须唯一"
                )
            seen_names.add(file_name)
            current_file = LabelplusFile(file_name=file_name)
            files.append(current_file)
            continue

        # ② 标签行
        label_match = _LABEL_LINE_RE.match(line)
        if label_match and label_match.group(1):
            if current_file is None:
                raise LabelplusParseError(
                    f"第 {lineno} 行是标签行，但前面没有任何文件行"
                    "（应形如 >>>>>>>>[001.jpg]<<<<<<<<）"
                )
            finish_label()
            x = _parse_coordinate(label_match.group(1), "x", lineno)
            y = _parse_coordinate(label_match.group(2), "y", lineno)
            position_type = _parse_position_type(label_match.group(3), lineno)
            current_label = LabelplusLabel(x=x, y=y, position_type=position_type)
            current_file.labels.append(current_label)
            continue

        # ③ 其余行 → 当前 label 的译文（只在有当前 label 时累积）
        if current_label is not None:
            pending.append(line)

    finish_label()

    if not files:
        raise LabelplusParseError(
            "未找到 Labelplus 文件行（应形如 >>>>>>>>[001.jpg]<<<<<<<<）；"
            "请确认上传的是 MoeTra 导出的 Labelplus 译文 TXT"
        )
    return files


def prepare_labelplus_for_create(
    labelplus_txt: str | None,
    target_languages: Sequence[str],
) -> list[LabelplusFile] | None:
    """校验并解析译文-first 的 Labelplus TXT；为空 → None（保持原创建行为）。

    多目标语言：与 web 前端一致 —— Labelplus TXT 只在**单目标语言**时可用
    （前端选多目标时会隐藏 TXT 上传）；本地直接 422，不猜测该把同一份译文写到哪个
    语言（写全部目标语言会把同一译文污染到别的语言）。错误统一为 ApiError
    （422 + 中文 message）。
    """
    if labelplus_txt is None or not labelplus_txt.strip():
        return None
    targets = [str(lang).strip() for lang in target_languages if str(lang).strip()]
    if len(targets) > 1:
        raise ApiError(
            422,
            "LABELPLUS_MULTI_TARGET",
            "使用 Labelplus 译文创建项目时只能选择一个目标语言（当前选择了 "
            f"{len(targets)} 个：{' / '.join(targets)}）；请只保留一个目标语言后再创建。",
            field="target_languages",
            target_languages=targets,
        )
    if not targets:
        raise ApiError(
            422,
            "LABELPLUS_TARGET_REQUIRED",
            "使用 Labelplus 译文创建项目时必须指定一个目标语言（target_languages）",
            field="target_languages",
        )
    try:
        return parse_labelplus(labelplus_txt)
    except LabelplusParseError as exc:
        raise ApiError(
            422,
            "LABELPLUS_TXT_INVALID",
            f"Labelplus TXT 解析失败：{exc}",
            field="labelplus_txt",
        ) from exc


@dataclass(frozen=True)
class LabelplusImportStats:
    """一次 Labelplus 占位导入写入的条数（测试 / 调用方观测用）。"""

    files: int
    sources: int
    translations: int


_FILE_INSERT = (
    "INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, "
    "page_rank, sha256, file_size_kb, width, height, content_type, created_at, updated_at, dirty) "
    "VALUES (?, NULL, ?, '', ?, ?, ?, '', ?, NULL, 0, NULL, NULL, NULL, ?, ?, 1)"
)
_SOURCE_INSERT = (
    "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, "
    "machine, blank, box_source, confidence, updated_at, dirty) "
    "VALUES (?, NULL, ?, ?, '', ?, ?, '[]', ?, 0, 0, 'manual', 0, ?, 1)"
)
_TRANSLATION_INSERT = (
    "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, "
    "selected, updated_at, dirty) VALUES (?, NULL, ?, ?, ?, '', 0, ?, 1)"
)


def insert_labelplus_placeholders(
    conn: sqlite3.Connection,
    *,
    pid: str,
    files: Sequence[LabelplusFile],
    target_language: str,
    ts: int,
) -> LabelplusImportStats:
    """在**调用方的事务**里写入占位 file + source + translation（返回条数）。

    * file：type=IMAGE(2)、sha256 NULL、file_size_kb=0、width/height/content_type NULL、
      page_rank = TXT 文件顺序 0..n-1、sort_name = `build_sort_name(name)`、dirty=1；
      **不建 image_object / blob**，也不建 chapter（ebook 合并时再填图）。
    * source：content=""、x / y / position_type 来自标签行、vertices_json '[]'（无框）、
      rank = 页内 0..m-1。
    * translation：content=译文（可为空串）、target_language=唯一目标语言、
      proofread_content=''、selected=0。

    调用方必须保证 `pid` 是刚建好的项目、且与 project 的 INSERT 在同一个
    `db.transaction()` 里 —— 任何异常都会整体回滚，不留半成品。
    """
    stats_files = 0
    stats_sources = 0
    stats_translations = 0
    for page_rank, lp_file in enumerate(files):
        fid = new_id(PREFIX_FILE)
        conn.execute(
            _FILE_INSERT,
            (
                fid,
                pid,
                lp_file.file_name,
                FILE_TYPE_IMAGE,
                build_sort_name(lp_file.file_name),
                page_rank,
                ts,
                ts,
            ),
        )
        stats_files += 1
        for rank, label in enumerate(lp_file.labels):
            slid = new_id(PREFIX_SOURCE)
            conn.execute(
                _SOURCE_INSERT,
                (
                    slid,
                    fid,
                    rank,
                    float(label.x),
                    float(label.y),
                    int(label.position_type),
                    ts,
                ),
            )
            tlid = new_id(PREFIX_TRANSLATION)
            conn.execute(
                _TRANSLATION_INSERT,
                (tlid, slid, target_language, label.translation, ts),
            )
            stats_sources += 1
            stats_translations += 1
    return LabelplusImportStats(
        files=stats_files, sources=stats_sources, translations=stats_translations
    )
