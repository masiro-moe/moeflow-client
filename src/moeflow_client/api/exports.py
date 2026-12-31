"""CLIENT_MODE 本地导出 + 导出原文（task-85）：`/local/v1/projects/{pid}/outputs` 与下载。

与线上 `backend-v1/app/apis/project.py::ProjectOutputListAPI` **同路由 / 同入参 / 同返回字段**
（ExportModal 的调用层不用改：客户端模式 axios baseURL 自动从 `/api` 换成 `/local`）：

```
POST /local/v1/projects/{pid}/outputs
     body: {"type": 0|1|2|3, "scope": "FULL"|"CHAPTER", "chapter_id"?: "<id>"}  （全可省略）
     → Output[]（本次新建；本地**同步生成**，返回即 status=4 SUCCEEDED + link/file_name/size_kb）
GET  /local/v1/projects/{pid}/outputs          → Output[]（全部导出；新 → 旧）
GET  /local/v1/exports/{oid}/{stored_name}     → 文件字节（Content-Disposition: attachment）
```

**PSD（type=3，task-231，仅客户端本地）**：复用 ALL 导出 ZIP → 本机 Node + psd-studio CLI
（`psd_export.py`）→ 每页一个 `.psd` 的 ZIP；**每目标语言一份 Output**（`target_language=code`，
下载名 `<项目> - <语言名> - PSD.zip`），同键重导覆盖。Node / psd-studio 缺失、CLI 失败、
超时 → **422** + `{code, message}`（`PSD_TOOL_UNAVAILABLE` / `PSD_GENERATION_FAILED` /
`PSD_TIMEOUT`；中文可读文案，ExportModal 的 4xx 默认处理会直接弹出）。其余类型不变。

与线上的差异（都是本地没有的东西，**如实**处理，不伪造）：

* **同步生成**：没有 celery；POST 返回即已完成（ExportModal 的 `waitForOutputs` 第一次 GET
  就拿到 SUCCEEDED，秒完成）。
* **无章节**：`scope` 只支持 `FULL`；`CHAPTER` → 422 `OUTPUT_SCOPE_UNSUPPORTED`（中文说明）。
* **无签名 URL**：`link` 是本地同源路径 `/local/v1/exports/<oid>/<stored_name>`，
  `window.open(link)` 直接触发下载（`Content-Disposition: attachment` + 中文 `filename*`）。
* **客户端导出不限流（2026-12-22 用户：「客户端导出本地文件不限流」）+ 重复导出 = 覆盖原文件**：
  同 (pid, scope, type, target_language) 再次 POST → **直接重新生成并覆盖**：
  复用同一个 `oid` / 同一个 `link`，重新生成后**原子替换**磁盘文件（`os.replace`），
  更新 `output` 行的 `file_name` / `size_kb` / `created_at`；同键恒只有 1 条记录
  （旧的多余记录/目录一并清掉）。**没有 5 分钟节流、没有「5 分钟内返回 `[]`」**。
  （线上按团队策略限流是线上侧的事；客户端本地导出不参与。）
* **并发保护**：同 (项目, 范围, 类型) 同时只允许一个生成任务；撞车 → 409 `OUTPUT_IN_PROGRESS`
  （本地生成是同步的，不会双跑；也不会出现"进行中"的残留记录）。
* **文件落盘**：`<工作区>/exports/<oid>/<stored_name>`（`stored_name` = `<oid>.zip|.txt`，
  ASCII 安全；中文下载名在 `file_name`，由下载响应头给出）。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .. import exporting, psd_export
from ..db import Database, now_ms
from ..errors import ApiError
from ..ids import PREFIX_OUTPUT, new_id
from ..models import API_PREFIX
from ..storage import StorageManager
from . import v1views as views
from .deps import get_db, get_storage, parse_local_id, require_project
from .export_delivery import output_storage_state

router = APIRouter(tags=["exports"])

#: 本地图片文件的 `type` 值（FileType.IMAGE=2）
_FILE_TYPE_IMAGE = 2

#: 进行中的导出（并发保护）：key = (pid, scope, output_type)。
#: 本地生成是同步的（请求线程内完成），只有**同键正在生成时**第二个请求才会被挡下 → 409。
#: 客户端本地导出**不限流**（无节流窗口）：同键再次 POST = **覆盖原文件**（复用 oid / link）。
_INFLIGHT_GUARD = threading.Lock()
_INFLIGHT: dict[tuple[str, str, int], threading.Lock] = {}


@contextmanager
def _inflight(pid: str, scope: str, output_type: int) -> Iterator[None]:
    """同 (项目, 范围, 类型) 的生成任务互斥；撞车 → 409 `OUTPUT_IN_PROGRESS`。"""
    key = (pid, scope, output_type)
    with _INFLIGHT_GUARD:
        lock = _INFLIGHT.setdefault(key, threading.Lock())
    if not lock.acquire(blocking=False):
        raise ApiError(
            409,
            "OUTPUT_IN_PROGRESS",
            "同一项目/类型的导出正在生成中，请稍候再试（PSD 本地生成可能需要数十秒到数分钟）",
            key=list(key),
        )
    try:
        yield
    finally:
        lock.release()


@contextmanager
def _inflight_key(key: tuple[str, str, int, str]) -> Iterator[None]:
    """task-287：并发键扩展到 (项目, 范围, 类型, 章节)；撞车 → 409 `OUTPUT_IN_PROGRESS`。"""
    with _INFLIGHT_GUARD:
        lock = _INFLIGHT.setdefault(key, threading.Lock())
    if not lock.acquire(blocking=False):
        raise ApiError(
            409,
            "OUTPUT_IN_PROGRESS",
            "同一项目/类型的导出正在生成中，请稍候再试（PSD 本地生成可能需要数十秒到数分钟）",
            key=list(key),
        )
    try:
        yield
    finally:
        lock.release()


class OutputCreateIn(BaseModel):
    """`POST /projects/{pid}/outputs` 请求体（与线上 `CreateProjectOutputSchema` 同义）。

    task-274：`export_options`（可选）= 前端「导出设置」（PSD 用；camelCase 或 snake_case 均可）。
    缺省 / null → psd-studio CLI 默认值（与旧请求完全一致）。
    task-287：PSD 可带 `languages`（目标语言 code 列表，多选；缺省 = 全部目标语言，
    多语言导出合并到**一份** PSD（每页一个 PSD，每语言一个顶层大组）；单语言 = 旧结构）。
    """

    type: int = 0
    scope: str = "FULL"
    chapter_id: str | None = None
    export_options: dict[str, Any] | None = None
    languages: list[str] | None = None
    # 2026-12-31：自动化「已选/本页/章节」导出裁剪：仅导出这些本地 file id（仅 PSD）。
    # 非空时后端以 CHAPTER 键（chapter_id=sel_<hash>）保存，避免覆盖 FULL/真实章节导出；
    # selection_name 仅用于输出文件名/历史显示（如「已选 3 页」「当前页」「第一章」）。
    file_ids: list[str] | None = None
    selection_name: str | None = None


# ---------------------------------------------------------------------------
# 读库：页面 / 译文 / 目标语言 / 项目元数据
# ---------------------------------------------------------------------------
def _load_targets(db: Database, pid: str) -> list[dict[str, Any]]:
    """项目目标语言（按语言 sort, code 排序 —— 合并包里的 txt 顺序稳定）。"""
    row = db.query_one("SELECT target_languages_json FROM project WHERE pid = ?", (pid,))
    langs = views.project_target_languages(row) if row is not None else []
    items = []
    for code in langs:
        language = views.language_obj(code)
        items.append(
            {
                "id": views.local_target_id(pid, code),
                "code": code,
                "name": language["i18n_name"],
                "sort": int(language["sort"]),
            }
        )
    items.sort(key=lambda item: (item["sort"], item["code"]))
    return items


def _load_pages(db: Database, pid: str) -> tuple[list[dict[str, Any]], dict[str, tuple[str | None, str | None]]]:
    """读出页 + 框 + 译文（导出用）。

    返回 `(pages, blobs)`：
    * `pages[i] = {fid, name, sources: [{slid, content, x, y, position_type, translations}]}`
    * `blobs[fid] = (sha256, ext)`（读原图时用；缺失 = `(None, None)`）
    """
    file_rows = db.query_all(
        "SELECT f.*, io.ext AS blob_ext FROM file f "
        "LEFT JOIN image_object io ON io.sha256 = f.sha256 "
        "WHERE f.pid = ? AND f.type = ? "
        "ORDER BY COALESCE(f.page_rank, 2147483647), f.sort_name, f.name",
        (pid, _FILE_TYPE_IMAGE),
    )
    blobs: dict[str, tuple[str | None, str | None]] = {
        row["fid"]: (row["sha256"], row["blob_ext"]) for row in file_rows
    }
    # 一次取回本项目的全部译文：{(slid, lang): {content, proofread_content}}
    translation_rows = db.query_all(
        "SELECT t.slid, t.target_language, t.content, t.proofread_content "
        "FROM translation t JOIN source s ON s.slid = t.slid "
        "JOIN file f ON f.fid = s.fid WHERE f.pid = ?",
        (pid,),
    )
    translations: dict[tuple[str, str], dict[str, str]] = {
        (row["slid"], row["target_language"]): {
            "content": row["content"] or "",
            "proofread_content": row["proofread_content"] or "",
        }
        for row in translation_rows
    }
    pages: list[dict[str, Any]] = []
    for file_row in file_rows:
        fid = file_row["fid"]
        source_rows = db.query_all("SELECT * FROM source WHERE fid = ? ORDER BY rank", (fid,))
        sources = []
        for source in source_rows:
            per_lang = {
                lang: tr
                for (slid, lang), tr in translations.items()
                if slid == source["slid"]
            }
            sources.append(
                {
                    "slid": source["slid"],
                    "rank": int(source["rank"]) if "rank" in source.keys() else 0,
                    "content": source["content"] or "",
                    "x": float(source["x"]),
                    "y": float(source["y"]),
                    "position_type": int(source["position_type"]),
                    # task-305：手动横竖排 + 框 bbox（归一化 8 浮点）→ 字体标签 dir/box
                    # → 客户端 PSD 逐框方向（keep 跟随项目时：手动优先，否则按 bbox 像素宽高）
                    "text_direction": (source["text_direction"] if "text_direction" in source.keys() else None),
                    "vertices": source["vertices_json"] or "[]",
                    "translations": per_lang,
                }
            )
        pages.append(
            {
                "fid": fid,
                "name": file_row["name"],
                # task-306：页面像素尺寸（涂白多边形像素单位换算用；无 vertices 不影响）
                "width": int(file_row["width"] or 0) if "width" in file_row.keys() else 0,
                "height": int(file_row["height"] or 0) if "height" in file_row.keys() else 0,
                "sources": sources,
            }
        )
    return pages, blobs


def _project_meta(row: Any) -> dict[str, Any]:
    return {
        "pid": row["pid"],
        "name": row["name"],
        "intro": row["intro"] or "",
        "source_language": row["source_language"],
        "target_languages": views.project_target_languages(row),
        "create_time": views.iso_time(row["created_at"]),
        "edit_time": views.iso_time(row["updated_at"]),
    }


def _resolve_chapter(db: Database, pid: str, chapter_id: str | None) -> dict[str, Any]:
    """task-287：本地章节解析（按真实章节表 + 锚点页序）。

    口径与 `v1compat._chapter_windows` / `GET /local/v1/projects/{pid}/chapters` 完全一致：
    项目图片页序 = `COALESCE(page_rank, 2147483647), sort_name, name`；章节区间 =
    [本章锚点页下标, 下一章锚点页下标)（按锚点页序的下一章），最后一章到图片末尾。

    返回 `{chapter_id, display_name, start_page_index, page_count}`；
    `chapter_id` 缺失/不存在/0 页 → 422（可读中文）。
    """
    from . import v1compat

    cid = str(chapter_id or "").strip()
    if not cid:
        raise ApiError(
            422,
            "CHAPTER_ID_REQUIRED",
            "按章节导出需要指定章节（chapter_id）",
            scope=exporting.OUTPUT_SCOPE_CHAPTER,
        )
    _images, windows = v1compat._chapter_windows(db, pid)
    for row, start, page_count in windows:
        if str(row["chapter_id"]) == cid:
            return {
                "chapter_id": cid,
                "display_name": v1compat._chapter_display_name(row),
                "start_page_index": int(start),
                "page_count": int(page_count),
            }
    raise ApiError(
        422,
        "CHAPTER_NOT_FOUND",
        f"章节不存在：{cid}",
        chapter_id=cid,
    )


def _resolve_stale_chapter_id(
    db: Database, pid: str, existing_row: Any, chapter_id: str, chapter_name: str
) -> str | None:
    """覆盖导出（UPDATE）时用的 chapter_id：本地 output.chapter_id 可能为空（历史/异常）→
    从 existing 的 chapter_id 或 chapter_name 反查当前章节表，查不到就写 NULL。"""
    if existing_row is None:
        return chapter_id
    if existing_row["chapter_id"]:
        return str(existing_row["chapter_id"])
    from . import v1compat

    _images, windows = v1compat._chapter_windows(db, pid)
    for row, _start, _count in windows:
        if v1compat._chapter_display_name(row) == chapter_name:
            return str(row["chapter_id"])
    return None


def _image_reader(storage: StorageManager, blobs: dict[str, tuple[str | None, str | None]]):
    def _read(fid: str) -> bytes | None:
        sha, ext = blobs.get(fid, (None, None))
        if not sha or not ext:
            return None
        try:
            return storage.read_image(sha, ext)
        except Exception:  # noqa: BLE001 - 缺图/坏图 → 导出记 errors.txt，不中断
            return None

    return _read


def _load_font_data(
    db: Database, pid: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """带字体版用数据（2026-12-24 task-210）：本项目 `typeset_font` 行 + 本地字库。

    与线上 `to_labelplus_with_fonts` 同口径：`typeset_font` 按 (source, target) 取；
    `font_identity`（本地字库，status=1 active）用于 of/rf 显示名与 ops/rps
    （`ps_names_json` → `ps_names`，`exporting._font_identity_index` 内解析）。
    """
    rows = db.query_all("SELECT * FROM typeset_font WHERE pid = ?", (pid,))
    identities = db.query_all("SELECT * FROM font_identity WHERE status = 1")
    return [dict(row) for row in rows], [dict(row) for row in identities]


def _exports_dir(storage: StorageManager) -> Path:
    return storage.root / "exports"


# ---------------------------------------------------------------------------
# 输出记录 → `/v1` Output JSON（同构）
# ---------------------------------------------------------------------------
def _output_api(
    db: Database,
    row: Any,
    storage: StorageManager | None = None,
) -> dict[str, Any]:
    """`Output.to_api()` + `to_api_with_meta()` 的本地同构投影。

    传入 ``storage`` 时附带磁盘状态（只读）：

    * ``file_exists``：原导出文件是否仍存在；
    * ``workspace_saved``：工作区友好副本 ``exports/<项目名>/<导出文件名>`` 是否存在。

    导出弹窗用它们区分「已保存到工作区可直接打开」与「历史记录尚未保存」，
    避免把历史记录当作工作区文件、点击时静默复制文件（2026-12-30 用户反馈）。
    """
    pid = row["pid"]
    project_row = db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
    if project_row is None:  # pragma: no cover - 外键级联后不应发生
        raise ApiError(404, "PROJECT_NOT_FOUND", f"本地项目不存在: {pid}", pid=pid)
    target_language = row["target_language"]
    target = views.target_api(db, pid, target_language) if target_language else None
    data: dict[str, Any] = {
        "id": row["oid"],
        "project": views.project_api(db, project_row),
        "target": target,  # 合并包 / 原文文本 = null（同线上 target=None）
        "user": views.local_user(),
        "type": int(row["type"]),
        "status": int(row["status"]),
        "status_details": exporting.output_status_details(),
        "file_ids_include": [],
        "file_ids_exclude": [],
        "create_time": views.iso_time(row["created_at"]),
        "file_name": row["file_name"],
        "scope": row["scope"],
        "chapter_id": row["chapter_id"],  # 本地恒 None
        "chapter_name": row["chapter_name"],
        "size_kb": int(row["size_kb"]),
        "is_temporary": False,
        # 带字体版（2026-12-24 task-210；仅文本类导出有；ZIP 内含 → 无独立链接）
        "font_file_name": row["font_file_name"] or "",
        "font_size_kb": int(row["font_size_kb"] or 0),
        "font_link": None,
    }
    if int(row["status"]) == exporting.OUTPUT_STATUS_SUCCEEDED and row["stored_name"]:
        data["link"] = f"{API_PREFIX}/exports/{row['oid']}/{row['stored_name']}"
    if int(row["status"]) == exporting.OUTPUT_STATUS_SUCCEEDED and row["font_stored_name"]:
        data["font_link"] = (
            f"{API_PREFIX}/exports/{row['oid']}/{row['font_stored_name']}"
        )
    if storage is not None:
        data.update(
            output_storage_state(
                storage,
                str(project_row["name"] or ""),
                row,
            )
        )
    return data


# ---------------------------------------------------------------------------
# 同键定位 / 清理（本地键 = (pid, scope, type, target_language[, chapter_id])；
# target 维对 ALL/ONLY_SOURCE 为 None；task-287 起 CHAPTER 范围再按 chapter_id 区分）
# ---------------------------------------------------------------------------
def _key_rows(
    db: Database,
    *,
    pid: str,
    scope: str,
    output_type: int,
    target_language: str | None,
    chapter_id: str | None = None,
) -> list[Any]:
    """同键的现有导出（新 → 旧）。正常最多 1 条；历史/异常可能有重复。

    FULL 范围不按 chapter_id 过滤（历史记录 chapter_id 恒 NULL）；CHAPTER 范围必须精确匹配
    chapter_id（同一章节重导才覆盖，不同章节互不影响）。
    """
    sql = (
        "SELECT * FROM output WHERE pid = ? AND scope = ? AND type = ? "
        "AND COALESCE(target_language, '') = ?"
    )
    params: list[Any] = [pid, scope, output_type, target_language or ""]
    if scope == exporting.OUTPUT_SCOPE_CHAPTER:
        sql += " AND COALESCE(chapter_id, '') = ?"
        params.append(chapter_id or "")
    sql += " ORDER BY created_at DESC, oid DESC"
    return db.query_all(sql, tuple(params))


def _cleanup_other_same_key(
    db: Database,
    storage: StorageManager,
    *,
    pid: str,
    scope: str,
    output_type: int,
    target_language: str | None,
    keep_oid: str,
    chapter_id: str | None = None,
) -> list[str]:
    """同键只保留 `keep_oid` 一条：清掉多余记录 + 目录（覆盖导出后的兜底清理）。

    返回被清理的 oid 列表（测试/日志用）。删除失败不影响新导出（旁路）。
    """
    sql = (
        "SELECT oid FROM output WHERE pid = ? AND scope = ? AND type = ? "
        "AND COALESCE(target_language, '') = ?"
    )
    params: list[Any] = [pid, scope, output_type, target_language or ""]
    if scope == exporting.OUTPUT_SCOPE_CHAPTER:
        sql += " AND COALESCE(chapter_id, '') = ?"
        params.append(chapter_id or "")
    sql += " AND oid != ? ORDER BY created_at DESC, oid DESC"
    params.append(keep_oid)
    rows = db.query_all(sql, tuple(params))
    removed: list[str] = []
    if not rows:
        return removed
    exports_dir = _exports_dir(storage)
    with db.transaction() as conn:
        for row in rows:
            conn.execute("DELETE FROM output WHERE oid = ?", (row["oid"],))
    for row in rows:
        try:
            shutil.rmtree(exports_dir / row["oid"], ignore_errors=True)
        except OSError:  # pragma: no cover - 旁路清理失败不影响新导出
            pass
        removed.append(row["oid"])
    return removed


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------
@router.post("/projects/{pid}/outputs")
def create_project_outputs(
    pid: str,
    payload: OutputCreateIn | None = None,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> list[dict[str, Any]]:
    """创建项目导出（整项目；`ALL`/`ONLY_TEXT`/`ONLY_SOURCE`；同步生成）。"""
    project_row = require_project(db, pid)
    data = payload or OutputCreateIn()
    output_type = int(data.type)
    scope = data.scope or exporting.OUTPUT_SCOPE_FULL

    if output_type not in exporting.OUTPUT_TYPES:
        raise ApiError(
            422,
            "OUTPUT_TYPE_INVALID",
            f"不支持的导出内容类型 {output_type!r}"
            "（0=图片+译文合并包 / 1=译文文本 / 2=原文文本 / 3=PSD 分层文件）",
            type=output_type,
        )
    if scope not in exporting.OUTPUT_SCOPES:
        raise ApiError(
            422,
            "OUTPUT_SCOPE_INVALID",
            f"不支持的导出范围 {scope!r}（FULL / CHAPTER）",
            scope=scope,
        )
    # task-287：按章节导出 —— 仅 PSD（type=3）支持（每语言一份 PSD ZIP 带章节名，
    # 输出键含 chapter_id）；0/1/2 在线上的按章节语义本地暂不实现 → 仍 422（如实说明）。
    if scope == exporting.OUTPUT_SCOPE_CHAPTER and output_type != exporting.OUTPUT_TYPE_PSD:
        raise ApiError(
            422,
            "OUTPUT_SCOPE_UNSUPPORTED",
            "客户端本地导出暂不支持按章节（本地没有章节），请选择「整个项目」",
            scope=scope,
        )
    selected_ids: list[str] = []
    if data.file_ids is not None:
        # 2026-12-31：自动化「已选/本页/章节」的 PSD 自动导出裁剪。
        # 客户端 automation 只发 file_ids（+ selection_name）；后端用 CHAPTER 键保存，
        # 以免覆盖整本 FULL 导出或真实章节导出；同一组文件重复导出仍复用同一 oid（覆盖）。
        if output_type != exporting.OUTPUT_TYPE_PSD:
            raise ApiError(
                422,
                "OUTPUT_SELECTION_UNSUPPORTED",
                "按所选图片/页导出目前仅支持 PSD 分层导出",
                type=output_type,
            )
        if scope == exporting.OUTPUT_SCOPE_CHAPTER:
            raise ApiError(
                422,
                "OUTPUT_SELECTION_CONFLICT",
                "file_ids 与 scope=CHAPTER 不能同时使用（二选一）",
                scope=scope,
            )
        seen: set[str] = set()
        for raw_id in data.file_ids:
            fid = str(raw_id or "").strip()
            if fid and fid not in seen:
                seen.add(fid)
                selected_ids.append(fid)
        if not selected_ids:
            raise ApiError(
                422,
                "OUTPUT_FILE_IDS_EMPTY",
                "所选范围为 0 页：请至少选择一张图片后再导出",
                file_ids=list(data.file_ids),
            )
    chapter: dict[str, Any] | None = None
    if selected_ids:
        digest = hashlib.sha1("\x00".join(sorted(selected_ids)).encode("utf-8")).hexdigest()[:16]
        label = str(data.selection_name or "").strip() or f"已选 {len(selected_ids)} 页"
        label = label[:60]
        scope = exporting.OUTPUT_SCOPE_CHAPTER
        chapter = {
            "chapter_id": f"sel_{digest}",
            "display_name": label,
            "start_page_index": 0,
            "page_count": len(selected_ids),
        }
    elif scope == exporting.OUTPUT_SCOPE_CHAPTER:
        chapter = _resolve_chapter(db, pid, data.chapter_id)

    targets = _load_targets(db, pid)
    if (
        output_type
        in (exporting.OUTPUT_TYPE_ALL, exporting.OUTPUT_TYPE_ONLY_TEXT, exporting.OUTPUT_TYPE_PSD)
        and not targets
    ):
        raise ApiError(422, "OUTPUT_NO_TARGETS", "项目还没有目标语言，无法导出", type=output_type)

    # 按章节导出的并发键也包含 chapter_id（不同章节可并行、互不挡）
    inflight_key: tuple[str, str, int, str] = (
        pid,
        scope,
        output_type,
        (chapter or {}).get("chapter_id") or "",
    )
    # 客户端本地导出**不限流**（用户：「客户端导出本地文件不限流」）；同键再次导出 =
    # **覆盖原文件**（复用旧 oid / link，重新生成并原子替换磁盘文件，不返回 []）。
    # 并发保护：同 (项目, 范围, 类型[, 章节]) 同时只允许一个生成任务（撞车 → 409）。
    with _inflight_key(inflight_key):
        all_pages, blobs = _load_pages(db, pid)
        pages = all_pages
        if selected_ids:
            available = {str(p["fid"]) for p in all_pages}
            missing = [fid for fid in selected_ids if fid not in available]
            if missing:
                raise ApiError(
                    422,
                    "OUTPUT_FILE_IDS_INVALID",
                    f"所选图片不存在或不属于当前项目：{'、'.join(missing[:5])}",
                    file_ids=missing[:20],
                )
            wanted = set(selected_ids)
            # 保持项目页面顺序；不按选择顺序重排，PSD 输出顺序与项目一致。
            pages = [p for p in all_pages if str(p["fid"]) in wanted]
            if not pages:
                raise ApiError(
                    422,
                    "PSD_NO_PAGES",
                    "所选范围内没有图片页，无法生成 PSD",
                    type=output_type,
                )
        elif chapter is not None:
            start = chapter["start_page_index"]
            count = chapter["page_count"]
            pages = all_pages[start : start + count]
            if not pages:
                raise ApiError(
                    422,
                    "PSD_NO_PAGES",
                    f"章节「{chapter['display_name']}」没有图片页，无法生成 PSD",
                    chapter_id=chapter["chapter_id"],
                    type=output_type,
                )
        typeset_rows, font_identities = _load_font_data(db, pid)
        project = _project_meta(project_row)
        reader = _image_reader(storage, blobs)

        # 1) 规划：每个键复用已有 oid（覆盖）或新建 oid；生成物里要写 output_id
        psd_languages: list[dict[str, Any]] = []
        if output_type == exporting.OUTPUT_TYPE_PSD:
            # task-287：PSD 一份多语言（多选目标语言合并到一个 PSD，每语言一个顶层大组）。
            # 请求 `languages` 缺省 → 全部目标语言；非法/空 → 422。
            requested = data.languages
            if requested is None:
                psd_languages = list(targets)
            else:
                wanted: list[str] = []
                for raw_code in requested:
                    code = str(raw_code or "").strip()
                    if code and code not in wanted:
                        wanted.append(code)
                by_code = {t["code"]: t for t in targets}
                unknown = [c for c in wanted if c not in by_code]
                if unknown:
                    raise ApiError(
                        422,
                        "PSD_LANGUAGE_INVALID",
                        f"导出语言不在项目目标语言中：{'、'.join(unknown)}",
                        languages=list(requested),
                    )
                # 按项目目标语言顺序排列（输出顺序稳定）
                psd_languages = [t for t in targets if t["code"] in wanted]
                if not psd_languages:
                    raise ApiError(
                        422,
                        "PSD_LANGUAGE_REQUIRED",
                        "请至少选择一个要导出的目标语言",
                        languages=list(requested),
                    )
            specs = [{"target": None, "language": None}]
        elif output_type in (exporting.OUTPUT_TYPE_ALL, exporting.OUTPUT_TYPE_ONLY_SOURCE):
            specs: list[dict[str, Any]] = [{"target": None, "language": None}]
        else:  # ONLY_TEXT：每目标语言一份（各语言是独立键，互不覆盖）
            specs = [{"target": target, "language": target["code"]} for target in targets]
        plans: list[dict[str, Any]] = []
        for spec in specs:
            existing_rows = _key_rows(
                db,
                pid=pid,
                scope=scope,
                output_type=output_type,
                target_language=spec["language"],
                chapter_id=(chapter or {}).get("chapter_id"),
            )
            keeper = existing_rows[0] if existing_rows else None
            plans.append(
                {
                    **spec,
                    "oid": keeper["oid"] if keeper is not None else new_id(PREFIX_OUTPUT),
                    "existing": keeper,
                }
            )

        # 2) 生成（内存；失败 → 可判定错误，旧导出原样保留，不会写坏旧文件）
        try:
            if output_type == exporting.OUTPUT_TYPE_PSD:
                # PSD（task-231）：先复用 ALL 导出（images + translations/<code>(.fonts).txt + project.json）
                # 再调本机 psd-studio CLI。
                # task-287：目标语言多选 → **一份** PSD ZIP（每页一个 PSD，每个语言一个顶层大组）；
                # 单语言仍是旧结构（每组 框内/框外 单层），一条 Output（target_language=None）。
                if not pages:
                    raise ApiError(
                        422,
                        "PSD_NO_PAGES",
                        "项目还没有图片页，无法生成 PSD（请先上传图片）",
                        type=output_type,
                    )
                psd_env = psd_export.resolve_psd_env(data_dir=storage.root)
                all_zip = exporting.build_export(
                    output_type=exporting.OUTPUT_TYPE_ALL,
                    output_id=plans[0]["oid"],
                    project=project,
                    targets=targets,
                    pages=pages,
                    image_reader=reader,
                    typeset_rows=typeset_rows,
                    font_identities=font_identities,
                ).data
                language_codes = [t["code"] for t in psd_languages]
                language_names = {t["code"]: (t.get("name") or t["code"]) for t in psd_languages}
                for plan in plans:
                    plan["result"] = psd_export.build_psd_export(
                        all_zip=all_zip,
                        language=language_codes[0] if language_codes else "",
                        # 单语言整本保持旧命名 `<项目> - <语言名> - PSD.zip`；多语言 → `<项目> - PSD.zip`；
                        # 按章节 → `<项目> - <章节> - PSD.zip`（见 psd_export.build_psd_export）
                        language_name=(
                            language_names.get(language_codes[0], language_codes[0])
                            if len(language_codes) == 1
                            else ""
                        ),
                        project=project,
                        output_id=plan["oid"],
                        env=psd_env,
                        # task-274：导出设置 → psd-studio CLI 参数（None = 默认，行为不变）
                        options=data.export_options,
                        # task-313：涂白预计算缓存（export-browser 预计算 → 导出命中复用；miss 现算并写回）
                        whiten_cache_dir=storage.root / "cache" / "export_browser" / "whiten",
                        # task-287：章节名写进下载文件名 `<项目> - <章节> - PSD.zip`
                        chapter_name=(chapter or {}).get("display_name"),
                        languages=language_codes,
                        language_names=language_names,
                    )
            else:
                for plan in plans:
                    plan["result"] = exporting.build_export(
                        output_type=output_type,
                        output_id=plan["oid"],
                        project=project,
                        targets=targets,
                        pages=pages,
                        target_language=plan["language"],
                        image_reader=reader,
                        typeset_rows=typeset_rows,
                        font_identities=font_identities,
                    )
        except psd_export.PsdExportError as exc:
            # 缺 Node / psd-studio、CLI 失败、超时：给可读中文 422（不裸 500；旧导出不动）
            raise ApiError(
                422, exc.code, exc.message, type=output_type
            ) from exc
        except ApiError:
            raise
        except Exception as exc:  # noqa: BLE001 - 任何生成异常都归一成可判定的 500
            raise ApiError(500, "OUTPUT_FAILED", f"导出失败：{exc}") from exc

        # 3) 落盘（临时文件 → 原子替换）+ 登记（有旧记录 → UPDATE 覆盖；无 → INSERT）
        exports_dir = _exports_dir(storage)
        written: list[tuple[str, bool]] = []  # (oid, 是否本次新建记录)
        try:
            for plan in plans:
                result: exporting.ExportResult = plan["result"]
                oid = plan["oid"]
                existing = plan["existing"]
                out_dir = exports_dir / oid
                out_dir.mkdir(parents=True, exist_ok=True)
                stored_name = f"{oid}{result.suffix}"
                tmp_path = out_dir / f"{stored_name}.tmp"
                tmp_path.write_bytes(result.data)
                os.replace(tmp_path, out_dir / stored_name)  # 原子覆盖旧文件
                # 带字体版（2026-12-24 task-210）：文本类导出的第二份（ALL 已在 zip 内）
                font_file_name = result.font_file_name or ""
                font_stored_name = ""
                font_size_kb = 0
                if result.font_data is not None and font_file_name:
                    font_stored_name = f"{oid}.fonts.txt"
                    tmp_font = out_dir / f"{font_stored_name}.tmp"
                    tmp_font.write_bytes(result.font_data)
                    os.replace(tmp_font, out_dir / font_stored_name)
                    font_size_kb = exporting.size_kb(result.font_data)
                # 旧记录若指向别的文件名（同键同类型后缀一致，理论上不会）→ 删旧文件
                if (
                    existing is not None
                    and existing["stored_name"]
                    and existing["stored_name"] != stored_name
                ):
                    try:
                        (out_dir / existing["stored_name"]).unlink()
                    except OSError:  # pragma: no cover - 旧文件已不在
                        pass
                # 旧带字体版文件：新名不同 / 新记录不再带 → 删旧文件（覆盖语义）
                if (
                    existing is not None
                    and existing["font_stored_name"]
                    and existing["font_stored_name"] != font_stored_name
                ):
                    try:
                        (out_dir / existing["font_stored_name"]).unlink()
                    except OSError:  # pragma: no cover - 旧文件已不在
                        pass
                now = now_ms()
                size_kb = exporting.size_kb(result.data)
                if existing is not None:
                    with db.transaction() as conn:
                        conn.execute(
                            "UPDATE output SET file_name = ?, stored_name = ?, size_kb = ?, "
                            "font_file_name = ?, font_stored_name = ?, font_size_kb = ?, "
                            "status = ?, created_at = ?, dirty = 1, "
                            "chapter_id = ?, chapter_name = ? WHERE oid = ?",
                            (
                                result.file_name,
                                stored_name,
                                size_kb,
                                font_file_name,
                                font_stored_name,
                                font_size_kb,
                                exporting.OUTPUT_STATUS_SUCCEEDED,
                                now,
                                _resolve_stale_chapter_id(
                                    db,
                                    pid,
                                    existing,
                                    (chapter or {}).get("chapter_id") or "",
                                    (chapter or {}).get("display_name") or "",
                                ),
                                (chapter or {}).get("display_name"),
                                oid,
                            ),
                        )
                    written.append((oid, False))
                else:
                    with db.transaction() as conn:
                        conn.execute(
                            "INSERT INTO output(oid, pid, scope, chapter_id, chapter_name, type, "
                            "target_language, file_name, stored_name, size_kb, "
                            "font_file_name, font_stored_name, font_size_kb, "
                            "status, created_at, dirty) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                            (
                                oid,
                                pid,
                                scope,
                                (chapter or {}).get("chapter_id"),
                                (chapter or {}).get("display_name"),
                                output_type,
                                plan["language"],
                                result.file_name,
                                stored_name,
                                size_kb,
                                font_file_name,
                                font_stored_name,
                                font_size_kb,
                                exporting.OUTPUT_STATUS_SUCCEEDED,
                                now,
                            ),
                        )
                    written.append((oid, True))
                # 同键多余记录（历史重复 / 旧实现遗留）→ 清掉，保持同键 1 条
                _cleanup_other_same_key(
                    db,
                    storage,
                    pid=pid,
                    scope=scope,
                    output_type=output_type,
                    target_language=plan["language"],
                    keep_oid=oid,
                    chapter_id=(chapter or {}).get("chapter_id"),
                )
        except ApiError:
            raise
        except Exception as exc:  # noqa: BLE001 - 回滚本次新建的记录/目录后归一成 500
            for oid, is_new in written:
                if not is_new:
                    continue  # 覆盖旧导出：文件已替换，保留（不删用户已有导出）
                try:
                    shutil.rmtree(exports_dir / oid, ignore_errors=True)
                    with db.transaction() as conn:
                        conn.execute("DELETE FROM output WHERE oid = ?", (oid,))
                except Exception:  # noqa: BLE001 - 回滚尽力而为
                    pass
            raise ApiError(500, "OUTPUT_FAILED", f"导出失败：{exc}") from exc

    rows = [db.query_one("SELECT * FROM output WHERE oid = ?", (plan["oid"],)) for plan in plans]
    return [_output_api(db, row, storage) for row in rows if row is not None]


@router.get("/projects/{pid}/outputs")
def list_project_outputs(
    pid: str,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> list[dict[str, Any]]:
    """本项目全部导出（新 → 旧）—— 导出弹窗的「最近导出」/进度轮询/结果展示。"""
    require_project(db, pid)
    rows = db.query_all(
        "SELECT * FROM output WHERE pid = ? ORDER BY created_at DESC, oid DESC", (pid,)
    )
    return [_output_api(db, row, storage) for row in rows]


@router.get("/exports/{oid}/{stored_name}")
def download_export(
    oid: str,
    stored_name: str,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> FileResponse:
    """下载本地导出文件（同源 URL；`Content-Disposition: attachment` + 中文 `file_name`）。"""
    parse_local_id(oid, PREFIX_OUTPUT, "导出")
    row = db.query_one("SELECT * FROM output WHERE oid = ?", (oid,))
    if row is None:
        raise ApiError(404, "OUTPUT_NOT_FOUND", f"本地导出不存在: {oid}", oid=oid)
    # 只认登记过的 stored_name（标准 `o_….zip|.txt` 或带字体版 `o_….fonts.txt`）；
    # 任何别的名字（含路径穿越）→ 404
    allowed_names = {row["stored_name"]}
    if row["font_stored_name"]:
        allowed_names.add(row["font_stored_name"])
    if (
        stored_name not in allowed_names
        or "/" in stored_name
        or "\\" in stored_name
        or ".." in stored_name
    ):
        raise ApiError(
            404,
            "EXPORT_FILE_NOT_FOUND",
            f"导出文件不存在: {stored_name}（请从「最近导出」重新下载）",
            oid=oid,
        )
    exports_root = _exports_dir(storage).resolve()
    path = (exports_root / oid / stored_name).resolve()
    if exports_root not in path.parents or not path.is_file():
        raise ApiError(
            404,
            "EXPORT_FILE_NOT_FOUND",
            "导出文件已不存在（可能已被清理），请重新导出",
            oid=oid,
        )
    media_type = "application/zip" if stored_name.endswith(".zip") else "text/plain; charset=utf-8"
    download_name = (
        row["file_name"]
        if stored_name == row["stored_name"]
        else (row["font_file_name"] or row["file_name"])
    )
    return FileResponse(
        path,
        media_type=media_type,
        filename=download_name,
        headers={"Cache-Control": "no-store"},
    )
