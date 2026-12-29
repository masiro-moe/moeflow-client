# -*- coding: utf-8 -*-
"""task-294：在线项目「手动批量操作」编排（清译文 / 清框）+ 「线上项目转换为正式本地项目」。

## 设计要点
- 全部**直接调线上真实 API**（`OnlineProvider` 用当前登录 token；线上服务器逐条鉴权）。不写本地镜像 DB、
  不乐观更新、不入 `online_outbox`（那是自动化产物的限速队列；本模块是用户手动触发的同步操作，逐条同步执行）。
- web 后端 `NoPermissionError` 的 HTTP 状态实际是 400（body `code=103, error=NoPermissionError`），
  本模块把它归一化成 **403 PERMISSION_DENIED**；token 失效（401，body 带 code=?）归一化成 **401 AUTH_REQUIRED**。
- 批量执行遇 401/403 立即停止并返回 {ok:false, status, code, message, done, failed, total, items}（已成功的条目数如实报告，部分成功）。
- 429/5xx 有限重试（指数退避，最多 3 次尝试）。

## 端点（挂在 `upload/online_bridge.py` 的 `/online` router）
- `POST /online/projects/{pid}/bulk` body:
    {type: 'translations'|'frames', target_id?: '<online target id>', target_language?: '<code>',
     scope: 'all'|'chapter'|'file', chapter_id?: '<online chapter id>', file_id?: '<online file id>',
     dry_run?: bool}
  * `translations`：清空 **当前登录用户自己的译文**（POST /v1/sources/<sid>/translations `{content:'', target_id}`；
    web 后端空 content = 删除我的译文 + 返回 204，与网页端翻译模式「清译文」完全同义）。
    命中 = 该目标语言下 `my_translation.content` 非空（或 proofread_content 非空）的 source。
  * `frames`：删除框（DELETE /v1/sources/<sid>；web 后端要求 DELETE_LABEL 权限，译文/字体随 source 级联删除）。
    命中 = 范围内全部 source。
  * dry_run=true（默认）只读：GET 全量列表后返回 `{ok, type, scope, total, targets:[...], dry_run:true}`。
  * scope=all（整项目，按 target 全量）；scope=file（file_id 必填）；scope=chapter（chapter_id 必填，按线上
    GET /v1/projects/<pid>/chapters 取该章 start_file 窗口：从 start_file 起到下一章 start_file 前）。
- `POST /online/projects/{pid}/convert-to-local`：完整下载线上项目 → **新建独立的正式本地项目**
  （`mode='local_only'`，出现在本地项目列表；与只读镜像 `mode='mirrored'` 分开；不绑定线上、不会被
  sync-local 扫到、不会写回原线上）。幂等：按新的 `online_local_conversion` 表（origin_online_pid 唯一）
  返回已有 local_pid + `already_converted:true`；若那个本地项目已被删则重新创建。
  保存来源：`online_local_conversion(origin_online_pid, local_pid, online_name, converted_at, stats_json)`。
  拉取：project 基本信息（name/intro/源语言/目标语言）+ 目标语言映射 + chapters + files（含排序/图片下载入
  本地 storage）+ sources（x/y/vertices/position_type/content/machine）+ translations（含 proofread_content/
  selected；线上 `translations` 数组里其它用户的译文也尽量保留为本地 translation 行：sid=online_tid）+
  typeset_fonts（每 target 的 GET /v1/projects/<pid>/typeset-fonts?target_id=<tid>）+ 项目字体清单
  （GET /v1/projects/<pid>/fonts:aggregate 的统计写入 converted 结果；本地无 project_font 表，团队字库
  沿用本地 font_identity，见报告说明）。
  401/403/404/502 错误映射：401 `ONLINE_AUTH_REQUIRED`，403 `ONLINE_PERMISSION_DENIED`，404
  `ONLINE_PROJECT_NOT_FOUND`，其它 `ONLINE_CONVERT_FAILED` / `ONLINE_UPSTREAM_ERROR`。
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from ..db import Database, ensure_font_tables, now_ms
from ..errors import ApiError
from ..ids import (
    PREFIX_CHAPTER,
    PREFIX_FONT_IDENTITY,
    PREFIX_FONT_SCHEME,
    PREFIX_FILE,
    PREFIX_PROJECT,
    PREFIX_SOURCE,
    PREFIX_TRANSLATION,
    PREFIX_TYPESET_FONT,
    new_id,
)
from ..upload.online_workspace import OnlineHttpError, OnlineProvider
from . import font_sync as fsync
from .online_finish import finish_online_project, prepare_finish_challenge, prepare_finish_export

logger = logging.getLogger("moeflow_client.online_actions")

LOCAL_FONT_TEAM = str(fsync.LOCAL_TEAM_ID)

#: 复用 online_bridge 的 /online 前缀（由 online_bridge 注册本 router）
router = APIRouter(prefix="/online", tags=["online"])

CONVERT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS online_local_conversion (
    origin_online_pid  TEXT PRIMARY KEY,
    local_pid          TEXT NOT NULL,
    online_name        TEXT NOT NULL DEFAULT '',
    local_name         TEXT NOT NULL DEFAULT '',
    stats_json         TEXT NOT NULL DEFAULT '{}',
    converted_at       INTEGER NOT NULL,
    updated_at         INTEGER NOT NULL
);
"""

#: 转换出的本地项目 `source` 字段（add-only，旧库缺列时按需 ALTER）
_EXTRA_PROJECT_COLUMNS = (
    ("origin_online_pid", "TEXT"),
    ("converted_at", "INTEGER"),
    ("origin_online_name", "TEXT"),
    # 2026-12-27：转换出的本地项目默认 sync_enabled=0（已绑定来源线上项目但不自动同步）；用户可在「同步设置」开启
    ("sync_enabled", "INTEGER DEFAULT 0"),
)


def ensure_tables(db: Database) -> None:
    with db.transaction() as conn:
        conn.executescript(CONVERT_TABLE_SQL)
    # project 表来源列：SQLite ALTER TABLE ADD COLUMN（缺才加；失败忽略重复/旧库）
    cols = {str(r[1]) for r in db.query_all("PRAGMA table_info(project)")} if hasattr(db, "query_all") else set()
    for name, typ in _EXTRA_PROJECT_COLUMNS:
        if name in cols:
            continue
        try:
            with db.transaction() as conn:
                conn.execute(f"ALTER TABLE project ADD COLUMN {name} {typ}")
        except Exception:  # noqa: BLE001 - 并行/重复加列
            pass


# ---------------------------------------------------------------------------
# 线上错误归一化
# ---------------------------------------------------------------------------
def _detail_message(exc: OnlineHttpError) -> str:
    d: Any = exc.detail
    if isinstance(d, dict):
        msg = d.get("message")
        if isinstance(msg, dict):
            # 字段校验错误 {"field": ["..."]}
            parts = [str(x) for v in msg.values() for x in (v if isinstance(v, list) else [v])]
            if parts:
                return "；".join(parts)[:300]
        if isinstance(msg, str) and msg:
            return msg[:300]
        if d.get("error"):
            return str(d["error"])[:300]
    if isinstance(d, str) and d:
        try:
            d = json.loads(d)
            if isinstance(d, dict):
                return str(d.get("message") or d.get("error") or d)[:300]
        except Exception:  # noqa: BLE001
            pass
        return d[:300]
    return exc.message or exc.error


def _normalize_online_error(exc: OnlineHttpError) -> tuple[int, str, str]:
    """→ (http_status, code, message)。权限 400/code 103 归一成 403。"""
    msg = _detail_message(exc)
    d = exc.detail if isinstance(exc.detail, dict) else {}
    body_code = d.get("code") if isinstance(d, dict) else None
    err_name = str(d.get("error") or "") if isinstance(d, dict) else ""
    if exc.error == "PROXY_OFFLINE" or exc.status == 0 and exc.error in ("PROXY_OFFLINE",):
        return 502, "PROXY_OFFLINE", "未配置线上服务器（/api 反代未启用）"
    if exc.status == 401 or err_name in ("AuthFailedError", "TokenExpiredError", "UnauthorizedError"):
        return 401, "ONLINE_AUTH_REQUIRED", "登录已过期或未登录，请重新登录后再操作" + (f"（{msg}）" if msg else "")
    if exc.status == 403 or body_code == 103 or err_name in ("NoPermissionError", "PermissionError"):
        return 403, "ONLINE_PERMISSION_DENIED", "无权限：" + (msg or "当前账号没有执行此操作的权限")
    if exc.status == 404 or body_code in (4001, 4024, 4004):
        return 404, "ONLINE_NOT_FOUND", msg or "线上对象不存在"
    if exc.status == 429:
        return 429, "ONLINE_RATE_LIMITED", msg or "线上请求过于频繁，请稍后再试"
    if exc.status >= 500 or exc.status == 0:
        return 502, "ONLINE_UPSTREAM_ERROR", msg or "线上服务器暂不可用"
    return exc.status, f"ONLINE_HTTP_{exc.status}", msg or exc.message or "线上操作失败"


def _api_error_from(exc: OnlineHttpError, prefix: str = "") -> ApiError:
    status, code, msg = _normalize_online_error(exc)
    # OAuth/权限语义：403 code 固定 PERMISSION；401 固定 AUTH
    if status == 403:
        return ApiError(403, "ONLINE_PERMISSION_DENIED", (prefix + "：" if prefix else "") + msg)
    if status == 401:
        return ApiError(401, "ONLINE_AUTH_REQUIRED", (prefix + "：" if prefix else "") + msg)
    return ApiError(status, code, (prefix + "：" if prefix else "") + msg)


def _provider(request: Request) -> OnlineProvider:
    return getattr(request.app.state, "online_provider", None) or OnlineProvider(app=request.app)


def _get_json(provider: OnlineProvider, path: str) -> Any:
    return provider.request_json("GET", path)


def _with_retry(provider: OnlineProvider, method: str, path: str, body: Any = None, *, attempts: int = 3, _sleep_fn: Any = None) -> tuple[Any, bool]:
    """发送一次线上写请求（429/5xx 最多 attempts 次，指数退避 0.3s/0.6s）。返回 (响应/None, 是否采用 204 空)。"""
    import time as _time
    last: OnlineHttpError | None = None
    for i in range(attempts):
        try:
            resp = provider.request(method, path, body)
        except OnlineHttpError as exc:
            if exc.status in (408, 429) or exc.status >= 500 or exc.status == 0:
                last = exc
                if i < attempts - 1:
                    (_sleep_fn or _time.sleep)(0.3 * (2 ** i))
                    continue
            raise
        if resp.status_code in (408, 429) or resp.status_code >= 500:
            detail = None
            try:
                detail = resp.json()
            except Exception:  # noqa: BLE001
                detail = resp.text[:500]
            last = OnlineHttpError("HTTP_%s" % resp.status_code, str(detail)[:500], resp.status_code, detail)
            if i < attempts - 1:
                (_sleep_fn or _time.sleep)(0.3 * (2 ** i))
                continue
            raise last
        if resp.status_code >= 400:
            detail = None
            try:
                detail = resp.json()
            except Exception:  # noqa: BLE001
                detail = resp.text[:500]
            raise OnlineHttpError("HTTP_%s" % resp.status_code, str(detail)[:500], resp.status_code, detail)
        if not resp.content:
            return None, True
        try:
            return resp.json(), False
        except Exception:  # noqa: BLE001
            return resp.text, False
    raise last or OnlineHttpError("HTTP_500", "线上请求失败", 500)


# ---------------------------------------------------------------------------
# 批量清译文 / 清框
# ---------------------------------------------------------------------------
class BulkIn(BaseModel):
    type: str = Field(description="translations | frames")
    scope: str = "all"
    target_id: str | None = None
    target_language: str | None = None
    file_id: str | None = None
    chapter_id: str | None = None
    dry_run: bool = True


def _online_targets(provider: OnlineProvider, pid: str) -> list[dict[str, Any]]:
    ts = _get_json(provider, f"/v1/projects/{pid}/targets")
    return ts if isinstance(ts, list) else []


def _target_lang(t: dict[str, Any]) -> str:
    lang = t.get("language")
    return str(lang.get("code") or "") if isinstance(lang, dict) else str(t.get("code") or "")


def _resolve_target(targets: list[dict[str, Any]], target_id: str | None, target_language: str | None) -> dict[str, Any] | None:
    if target_id:
        for t in targets:
            if str(t.get("id")) == target_id:
                return t
        return None
    if target_language:
        for t in targets:
            if _target_lang(t) == target_language:
                return t
        return None
    return targets[0] if targets else None


def _all_online_files(provider: OnlineProvider, pid: str, target_id: str | None) -> list[dict[str, Any]]:
    """分页取项目全部文件（按线上顺序）。limit=1000（线上上限可能 1000/100；按页直到短页）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    page_size = 1000
    for page in range(1, 200):
        q = f"/v1/projects/{pid}/files?page={page}&limit={page_size}"
        if target_id:
            q += f"&target_id={target_id}"
        batch = _get_json(provider, q)
        if not isinstance(batch, list) or not batch:
            break
        for f in batch:
            fid = str(f.get("id") or "")
            if fid and fid not in seen:
                seen.add(fid)
                out.append(f)
        if len(batch) < page_size:
            break
    return out


def _scope_file_ids(provider: OnlineProvider, pid: str, scope: str, file_id: str | None, chapter_id: str | None, targets: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """解析范围 → 线上文件列表（按项目文件顺序）。返回 (files, 描述)。"""
    first_tid = str(targets[0]["id"]) if targets else None
    files = _all_online_files(provider, pid, first_tid)
    scope = (scope or "all").lower()
    if scope == "all":
        return files, "整项目"
    if scope == "file":
        if not file_id:
            raise ApiError(422, "BULK_FILE_REQUIRED", "按文件清除时必须提供 file_id")
        picked = [f for f in files if str(f.get("id")) == file_id]
        if not picked:
            raise ApiError(404, "ONLINE_FILE_NOT_FOUND", "线上项目里找不到该文件")
        return picked, f"文件 {picked[0].get('name') or file_id}"
    if scope == "chapter":
        if not chapter_id:
            raise ApiError(422, "BULK_CHAPTER_REQUIRED", "按章节清除时必须提供 chapter_id")
        ch = _get_json(provider, f"/v1/projects/{pid}/chapters")
        arr = ch.get("data") if isinstance(ch, dict) else ch
        arr = arr if isinstance(arr, list) else []
        idx = None
        for i, c in enumerate(arr):
            if str(c.get("id")) == chapter_id:
                idx = i
                break
        if idx is None:
            raise ApiError(404, "ONLINE_CHAPTER_NOT_FOUND", "线上项目里找不到该章节")
        # 按文件顺序的窗口：start_file（或 start_file_id）到下一个章节 start_file 前
        order = {str(f.get("id")): i for i, f in enumerate(files)}

        def _start_of(c: dict[str, Any]) -> int | None:
            sf = c.get("start_file")
            sid = sf.get("id") if isinstance(sf, dict) else (c.get("start_file_id") or sf)
            return order.get(str(sid)) if sid else None

        start = _start_of(arr[idx])
        if start is None:
            # 退化为 start_page_index
            try:
                start = int(arr[idx].get("start_page_index") or 0)
            except Exception:  # noqa: BLE001
                start = 0
        end = len(files)
        for nxt in arr[idx + 1 :]:
            e = _start_of(nxt)
            if e is not None and e > start:
                end = e
                break
        picked = files[start:end] if 0 <= start < len(files) else []
        desc = str(arr[idx].get("display_name") or arr[idx].get("custom_name") or arr[idx].get("name") or chapter_id)
        return picked, f"章节「{desc}」"
    raise ApiError(422, "BULK_BAD_SCOPE", "scope 必须是 all | chapter | file")


def _collect_bulk_items(provider: OnlineProvider, pid: str, targets: list[dict[str, Any]], files: list[dict[str, Any]], target_id: str | None, type_: str) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """遍历范围内全部文件 → 每条命中 item {file_id, file_name, source_id, translation_id?, content_len?}。"""
    items: list[dict[str, Any]] = []
    stats = {"files": len(files), "sources": 0, "hits": 0, "with_translation": 0}
    # frames 也需要线上所有 source：线上 GET sources 不带 target 可能受限/不同（网页端带 target）→ 用第一个目标语言 tid 拉全部 source
    effective_tid = target_id or (str(targets[0].get("id")) if targets else None)
    qs = f"&target_id={effective_tid}" if effective_tid else ""
    for f in files:
        fid = str(f.get("id") or "")
        if not fid:
            continue
        srcs = _get_json(provider, f"/v1/files/{fid}/sources?paging=false{qs}")
        if not isinstance(srcs, list):
            continue
        for s in srcs:
            sid = str(s.get("id") or "")
            if not sid:
                continue
            stats["sources"] += 1
            if type_ == "frames":
                items.append({"file_id": fid, "file_name": str(f.get("name") or ""), "source_id": sid})
            else:
                my = s.get("my_translation") if isinstance(s.get("my_translation"), dict) else None
                if my and (str(my.get("content") or "") != "" or str(my.get("proofread_content") or "") != ""):
                    stats["with_translation"] += 1
                    items.append({"file_id": fid, "file_name": str(f.get("name") or ""), "source_id": sid, "translation_id": str(my.get("id") or ""), "content_len": len(str(my.get("content") or ""))})
    stats["hits"] = len(items)
    return items, stats


@router.post("/projects/{project_id}/bulk", summary="在线项目批量清除：清译文（我的译文）/清框（source），逐条走线上真实 API 由服务器鉴权；支持 dry_run")
def online_bulk_clear(project_id: str, request: Request, payload: BulkIn) -> dict[str, Any]:
    provider = _provider(request)
    pid = str(project_id)
    type_ = (payload.type or "").strip().lower()
    if type_ not in ("translations", "frames"):
        raise ApiError(422, "BULK_BAD_TYPE", "type 必须是 translations（清译文）或 frames（清框）")
    scope = (payload.scope or "all").strip().lower()
    try:
        targets = _online_targets(provider, pid)
    except OnlineHttpError as exc:
        raise _api_error_from(exc, "读取目标语言失败") from exc
    target: dict[str, Any] | None = None
    if type_ == "translations":
        target = _resolve_target(targets, payload.target_id, payload.target_language)
        if target is None:
            raise ApiError(422, "BULK_TARGET_REQUIRED", "清译文必须指定有效的目标语言（target_id 或 target_language）")
    target_id = str(target.get("id")) if target is not None else None
    target_desc = ""
    if target is not None:
        lang = target.get("language") if isinstance(target.get("language"), dict) else {}
        target_desc = str(lang.get("i18n_name") or lang.get("name") or _target_lang(target) or target_id)
    collected: dict[str, Any] = {
        "ok": True, "type": type_, "scope": scope, "project_id": pid,
        "target_id": target_id, "target_language": _target_lang(target) if target else None, "target_name": target_desc,
        "targets": [{"id": str(t.get("id") or ""), "code": _target_lang(t),
                     "name": str((t.get("language") or {}).get("i18n_name") or (t.get("language") or {}).get("name") or _target_lang(t)),
                     "translated_source_count": int(t.get("translated_source_count") or 0)} for t in targets],
    }
    try:
        files, scope_desc = _scope_file_ids(provider, pid, scope, payload.file_id, payload.chapter_id, targets)
        items, stats = _collect_bulk_items(provider, pid, targets, files, target_id, type_)
    except OnlineHttpError as exc:
        raise _api_error_from(exc, "读取线上数据失败") from exc
    except ApiError:
        raise
    collected.update({"scope_desc": scope_desc, "total": len(items), "stats": stats, "file_count": len(files)})
    if payload.dry_run:
        collected["dry_run"] = True
        collected["items"] = items[:200]
        return collected
    # ---- execute：逐条线上写 ----
    done = 0
    failed = 0
    results: list[dict[str, Any]] = []
    first_error: dict[str, Any] | None = None
    stop = False
    for i, it in enumerate(items):
        sid = it["source_id"]
        try:
            if type_ == "translations":
                # web 端清译文 = POST /v1/sources/<sid>/translations {content:'', target_id} → 空 content 删除我的译文（204）
                _with_retry(provider, "POST", f"/v1/sources/{sid}/translations", {"content": "", "target_id": target_id})
            else:
                _with_retry(provider, "DELETE", f"/v1/sources/{sid}")
            done += 1
            results.append({"source_id": sid, "ok": True})
        except OnlineHttpError as exc:
            failed += 1
            status, code, msg = _normalize_online_error(exc)
            first_error = {"index": i, "source_id": sid, "file_id": it.get("file_id"), "http_status": status, "code": code, "message": msg}
            results.append({"source_id": sid, "ok": False, "code": code, "message": msg})
            if status in (401, 403, 404):
                stop = True
                break
    remaining = len(items) - done - failed
    out: dict[str, Any] = dict(collected)
    out.update({
        "dry_run": False, "done": done, "failed": failed, "remaining": remaining,
        "total": len(items), "items": results[:500], "stopped": stop,
    })
    if first_error is not None:
        out["ok"] = False
        out["first_error"] = first_error
        out["status"] = first_error["http_status"]
        out["code"] = first_error["code"]
        out["message"] = f"已处理 {done} 条，失败 {failed} 条，剩余 {remaining} 条未执行：第 {done + 1} 条失败 — {first_error['message']}"
    else:
        out["message"] = f"已处理 {done} 条"
    return out


# ---------------------------------------------------------------------------
# 线上项目转换为正式本地项目
# ---------------------------------------------------------------------------
class ConvertIn(BaseModel):
    with_images: bool = True
    #: 可选：本地项目名（缺省沿用线上名）
    name: str | None = None


def _proj_langs(meta: dict[str, Any]) -> tuple[str, list[str]]:
    src = meta.get("source_language")
    code = str(src.get("code") or "ja") if isinstance(src, dict) else str(src or "ja")
    return code or "ja", []


# ---------------------------------------------------------------------------
# task-298：线上 → 本地 字体数据反向导入（纯函数；测试可直接调）
# ---------------------------------------------------------------------------
def _font_plan_target_psid(proj: dict[str, Any], scheme_target_id: str = "") -> str:
    """线上项目所属项目集 id（GET /v1/projects/<pid> 的 ``project_set.id`` / ``project_set_id``）。"""
    if scheme_target_id:
        return str(scheme_target_id or "")
    ps = proj.get("project_set")
    if isinstance(ps, dict):
        return str(ps.get("id") or "")
    if isinstance(ps, str):
        return ps
    return str(proj.get("project_set_id") or "")


def _font_plan_team_id(proj: dict[str, Any], scheme_target_id: str = "") -> str:
    if scheme_target_id:
        return str(scheme_target_id or "")
    team = proj.get("team")
    if isinstance(team, dict):
        return str(team.get("id") or "")
    if isinstance(team, str):
        return team
    return str(proj.get("team_id") or "")


# ---------------------------------------------------------------------------
# 同步工具（只读线上，写本地）
# ---------------------------------------------------------------------------
def _download_image(provider: OnlineProvider, storage: Any, url: str) -> dict[str, Any] | None:
    if not url or storage is None:
        return None
    from ..storage import inspect_image_bytes
    resp = provider.request("GET", url)
    if resp.status_code != 200 or not resp.content:
        raise OnlineHttpError("IMAGE_HTTP_%s" % resp.status_code, f"下载原图失败 HTTP {resp.status_code}", resp.status_code if resp.status_code >= 400 else 502)
    data = resp.content
    info = inspect_image_bytes(data)
    storage.put_image(data, info.sha256, info.ext)
    return {"sha256": info.sha256, "ext": info.ext, "bytes": info.size_bytes, "width": info.width, "height": info.height, "content_type": info.content_type}


def _map_convert_error(exc: OnlineHttpError, project_id: str) -> ApiError:
    status, code, msg = _normalize_online_error(exc)
    if status == 401:
        return ApiError(401, "ONLINE_AUTH_REQUIRED", "转换失败：" + msg)
    if status == 403:
        return ApiError(403, "ONLINE_PERMISSION_DENIED", "转换失败：" + msg)
    if status == 404:
        return ApiError(404, "ONLINE_PROJECT_NOT_FOUND", "转换失败：" + msg)
    return ApiError(502 if status >= 500 else status, "ONLINE_CONVERT_FAILED", "转换失败：" + msg, online_pid=str(project_id))


def convert_to_local(db: Database, provider: OnlineProvider, storage: Any, online_pid: str, *, with_images: bool = True, name_override: str | None = None) -> dict[str, Any]:
    """线上 → 正式本地项目（独立 local_pid，mode=local_only，不自动绑定/不回写原线上）。"""
    try:
        return _convert_to_local_impl(db, provider, storage, online_pid, with_images=with_images, name_override=name_override)
    except OnlineHttpError as exc:
        raise _map_convert_error(exc, str(online_pid)) from exc


def _convert_to_local_impl(db: Database, provider: OnlineProvider, storage: Any, online_pid: str, *, with_images: bool = True, name_override: str | None = None) -> dict[str, Any]:
    ensure_tables(db)
    try:
        from .online_bridge import ensure_tables as ensure_bridge_tables
        ensure_bridge_tables(db)
    except Exception:  # noqa: BLE001
        pass
    online_pid = str(online_pid)
    ts = now_ms()
    # ---- 幂等：已有转换记录且本地项目还在 → 直接返回 ----
    existing = db.query_one("SELECT * FROM online_local_conversion WHERE origin_online_pid = ?", (online_pid,))
    if existing is not None:
        row = db.query_one("SELECT pid, mode FROM project WHERE pid = ?", (str(existing["local_pid"]),))
        if row is not None:
            try:
                stats = json.loads(existing["stats_json"] or "{}")
            except Exception:  # noqa: BLE001
                stats = {}
            return {"ok": True, "already_converted": True, "local_pid": str(existing["local_pid"]), "online_pid": online_pid,
                    "online_name": existing["online_name"] or "", "name": existing["local_name"] or row.get("name") if hasattr(row, "get") else existing["local_name"],
                    "converted_at": int(existing["converted_at"] or 0), "stats": stats, "message": "该线上项目已转换为本地项目"}
    # ---- 读取线上（只读） ----
    proj = provider.request_json("GET", f"/v1/projects/{online_pid}")
    if not isinstance(proj, dict) or not proj.get("id"):
        raise OnlineHttpError("BAD_PROJECT", "线上项目详情响应异常", 502)
    targets = provider.request_json("GET", f"/v1/projects/{online_pid}/targets")
    targets = targets if isinstance(targets, list) else []
    languages: list[str] = []
    for t in targets:
        code = _target_lang(t)
        if code and code not in languages:
            languages.append(code)
    src_code, _ = _proj_langs(proj)
    online_name = str(proj.get("name") or online_pid)
    intro = str(proj.get("intro") or "")
    local_name = (name_override or "").strip() or online_name
    local_pid = new_id(PREFIX_PROJECT)
    stats: dict[str, Any] = {
        "files": 0, "sources": 0, "sources_failed": 0, "translations": 0, "proofreads": 0, "selected": 0,
        "typeset_fonts": 0, "typeset_fonts_failed": 0, "chapters": 0, "images_downloaded": 0, "images_failed": 0,
        "other_translations": 0, "other_translations_skipped": 0, "languages": languages,
        # task-298：字体 / 字体方案 / 配套对（此前只写 project_fonts 统计）
        "font_identities_new": 0, "font_identities_existing": 0, "font_schemes": 0, "font_kana_pairs": 0,
    }
    online_team_id = _font_plan_team_id(proj)
    online_psid = _font_plan_target_psid(proj)
    # 先建项目行（local_only，不写 sid；不加入 online_project_map）
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, team_sid, project_set_sid, "
            "created_at, updated_at, dirty, origin_online_pid, converted_at, origin_online_name, sync_enabled) "
            "VALUES (?, NULL, ?, ?, ?, ?, 'local_only', NULL, 'local-project-set', ?, ?, 1, ?, ?, ?, 0)",
            (local_pid, local_name, intro, src_code, json.dumps(languages, ensure_ascii=False), ts, ts, online_pid, ts, online_name),
        )
    # 本地字体身份/方案/配套对 表（极老库可能没有 → 容错，不影响主流程）
    try:
        from ..db import ensure_font_tables  # noqa: PLC0415
        ensure_font_tables(db)
    except Exception:  # noqa: BLE001
        pass

    # ------------------------------------------------------------------
    # 字体导入在提交前的临时区（失败回滚也清掉本次新建的字体行）
    # ------------------------------------------------------------------
    created_fiids: list[str] = []  # 本次新建的本地 font_identity（回滚时只删这些）
    created_fschids: list[str] = []  # 本次新建的本地 font_scheme
    created_kana_keys: list[str] = []  # 本次插入的 kana_pair
    try:
        # ---- 文件（含排序/类型/图片） ----
        first_tid = str(targets[0].get("id")) if targets else ""
        files: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page in range(1, 200):
            q = f"/v1/projects/{online_pid}/files?page={page}&limit=1000" + (f"&target_id={first_tid}" if first_tid else "")
            batch = provider.request_json("GET", q)
            if isinstance(batch, dict):
                batch = batch.get("data") if isinstance(batch.get("data"), list) else batch.get("items")
            if not isinstance(batch, list) or not batch:
                break
            for f in batch:
                fid = str(f.get("id") or "")
                if fid and fid not in seen:
                    seen.add(fid)
                    files.append(f)
            if len(batch) < 1000:
                break
        fid_map: dict[str, str] = {}
        file_sha_by_online: dict[str, str] = {}
        for fi, f in enumerate(files):
            ofid = str(f.get("id") or "")
            if not ofid:
                continue
            lfid = new_id(PREFIX_FILE)
            fname = str(f.get("name") or ofid)
            ftype = int(f.get("type") or 2)
            img: dict[str, Any] | None = None
            if with_images and ftype == 2:
                try:
                    img = _download_image(provider, storage, str(f.get("url") or ""))
                    if img:
                        stats["images_downloaded"] += 1
                except Exception as exc:  # noqa: BLE001
                    stats["images_failed"] += 1
                    logger.warning("convert image failed %s/%s: %s", online_pid, ofid, exc)
                    if isinstance(exc, OnlineHttpError):
                        code, _, _ = _normalize_online_error(exc)
                        if code == 401:
                            raise
            parent_online = f.get("parent_id")
            with db.transaction() as conn:
                conn.execute(
                    "INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, page_rank, sha256, file_size_kb, width, height, content_type, created_at, updated_at, dirty) "
                    "VALUES (?, NULL, ?, '', ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    (lfid, local_pid, fname, ftype, fname, fi,
                     img["sha256"] if img else None, max(0, int((img["bytes"] if img else 0) // 1024)) if img else 0,
                     img["width"] if img else None, img["height"] if img else None, img["content_type"] if img else None, ts, ts),
                )
                if img:
                    ex = conn.execute("SELECT ref_count FROM image_object WHERE sha256 = ?", (img["sha256"],)).fetchone()
                    if ex is None:
                        conn.execute(
                            "INSERT INTO image_object(sha256, ext, bytes, width, height, origin, ref_count, created_at, last_used_at) VALUES (?, ?, ?, ?, ?, 'cache', 1, ?, ?)",
                            (img["sha256"], img["ext"], img["bytes"], img["width"], img["height"], ts, ts),
                        )
                    else:
                        conn.execute("UPDATE image_object SET ref_count = ref_count + 1, last_used_at = ? WHERE sha256 = ?", (ts, img["sha256"]))
            fid_map[ofid] = lfid
            # 2026-12-27：记录在线↔本地转换映射（供开启同步时 pull_sync 定位本地行）
            try:
                with db.transaction() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO online_conv_file_map(owner_pid, online_fid, local_fid, created_at) VALUES (?, ?, ?, ?)",
                        (local_pid, ofid, lfid, ts),
                    )
            except Exception:  # noqa: BLE001
                pass
            if img:
                file_sha_by_online[ofid] = img["sha256"]
            stats["files"] += 1
            _ = parent_online  # 线上 parent 层（文件目录）本地无目录实体：保留扁平

        # ---- 原文 + 译文（**所有目标**逐页拉取原文；原文骨架仅取一次，避免多语言重复建行/丢框） ----
        # 说明（task-298）：线上 GET /v1/files/<fid>/sources?target_id= 必须带目标语言；同一页的 **原文/框几何**
        # 在所有目标语言下相同，而译文（my_translation）/translated_source_count 会随语言不同。
        # 旧实现每个 (language, file) 都从该语言的响应里「首次见到的 source」建本地行 → 第一语言答案里缺失的框
        # （比如 zh-CN 未翻译/被 blank 过滤）在后续语言里也永远建不出来；rank 也按各语言响应序号各排各的。
        # 现在：所有行**按首次出现顺序**统一建（from 任意语言的并集），原文几何来自首个含该 source 的响应；
        # 然后**每个语言**分别用该语言响应的 my_translation/others 写译文。rank = 该源在（主语言响应中的）顺序。
        src_rows: dict[str, dict[str, Any]] = {}  # osid → {slid, fid(ofid), rank, content, x,y,vertices, position_type, machine}
        next_rank_by_fid: dict[str, int] = {}
        for t in targets:
            tid = str(t.get("id") or "")
            lang = _target_lang(t)
            if not tid or not lang:
                continue
            for ofid, lfid in fid_map.items():
                try:
                    # include_empty_content=true：空原文框（blank）线上默认被 to_translator 过滤掉；
                    # 转换要把它们也带回来（本地框总数/几何完整性，task-298）。
                    srcs = provider.request_json("GET", f"/v1/files/{ofid}/sources?target_id={tid}&paging=false&include_empty_content=true")
                except OnlineHttpError as exc:
                    code, _, _ = _normalize_online_error(exc)
                    if code == 401:
                        raise
                    stats["sources_failed"] += 1
                    continue
                if isinstance(srcs, dict):
                    srcs = srcs.get("data") if isinstance(srcs.get("data"), list) else srcs.get("items")
                if not isinstance(srcs, list):
                    continue
                for s in srcs:
                    if not isinstance(s, dict):
                        continue
                    osid = str(s.get("id") or "")
                    if not osid:
                        continue
                    if osid not in src_rows:
                        verts = s.get("vertices") or []
                        if not isinstance(verts, list):
                            verts = []
                        rank_now = next_rank_by_fid.get(ofid, 0)
                        next_rank_by_fid[ofid] = rank_now + 1
                        src_rows[osid] = {
                            "slid": new_id(PREFIX_SOURCE), "ofid": ofid, "lfid": lfid,
                            "rank": rank_now,
                            "content": str(s.get("content") or ""),
                            "x": float(s.get("x") or 0.0), "y": float(s.get("y") or 0.0),
                            "vertices": [float(v) for v in verts],
                            "position_type": int(s.get("position_type") or 1),
                            "machine": 1 if s.get("machine") else 0,
                            "blank": 1 if (bool(s.get("blank")) or str(s.get("content") or "").strip() == "") else 0,
                        }
                        # 顺序：确保 rank 在页内递增（按 source 首次出现顺序）
                        row = src_rows[osid]
                        with db.transaction() as conn:
                            conn.execute(
                                "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) "
                                "VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', 0, ?, 0)",
                                (row["slid"], lfid, row["rank"], row["content"], row["x"], row["y"],
                                 json.dumps(row["vertices"], ensure_ascii=False), row["position_type"], row["machine"], row["blank"], ts),
                            )
                        stats["sources"] += 1
                        try:
                            with db.transaction() as conn:
                                conn.execute(
                                    "INSERT OR REPLACE INTO online_conv_source_map(owner_pid, online_sid, local_slid, online_fid, created_at) VALUES (?, ?, ?, ?, ?)",
                                    (local_pid, osid, row["slid"], ofid, ts),
                                )
                        except Exception:  # noqa: BLE001
                            pass
                    row = src_rows[osid]
                    lslid = row["slid"]
                    my = s.get("my_translation") if isinstance(s.get("my_translation"), dict) else None
                    if isinstance(my, dict) and (my.get("content") is not None or my.get("proofread_content") or my.get("selected")):
                        content = str(my.get("content") or "")
                        proof = str(my.get("proofread_content") or "")
                        selected = 1 if my.get("selected") else 0
                        otid = str(my.get("id") or "")
                        ltlid = new_id(PREFIX_TRANSLATION)
                        with db.transaction() as conn:
                            conn.execute(
                                "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) VALUES (?, NULL, ?, ?, ?, ?, ?, ?, 0)",
                                (ltlid, lslid, lang, content, proof, selected, ts),
                            )
                        stats["translations"] += 1
                        try:
                            with db.transaction() as conn:
                                conn.execute(
                                    "INSERT OR REPLACE INTO online_conv_translation_map(owner_pid, online_tid, local_tlid, target_id, created_at) VALUES (?, ?, ?, ?, ?)",
                                    (local_pid, otid, ltlid, tid, ts),
                                )
                        except Exception:  # noqa: BLE001
                            pass
                        if proof:
                            stats["proofreads"] += 1
                        if selected:
                            stats["selected"] += 1
                    # 其他用户的译文（translations 数组）：本地 translation 表是「每个 source×目标语言 1 行」
                    # （UNIQUE(slid, target_language)），且前端只展示 my_translation。所以：
                    #  - 该 source×语言没有我的译文行 → 取第一位其它用户译文尽力保存（sid=online_tid，保持可追溯）；
                    #  - 已有我的译文行 → 不覆盖（保留我的译文），其它用户译文数量记入 stats["other_translations_skipped"]。
                    others = s.get("translations") if isinstance(s.get("translations"), list) else []
                    for otr in others:
                        if not isinstance(otr, dict) or not otr.get("id"):
                            continue
                        otid = str(otr["id"])
                        if my and str(my.get("id")) == otid:
                            continue
                        exists_row = db.query_one("SELECT tlid FROM translation WHERE slid = ? AND target_language = ?", (lslid, lang))
                        if exists_row is not None:
                            stats["other_translations_skipped"] = stats.get("other_translations_skipped", 0) + 1
                            continue
                        with db.transaction() as conn:
                            conn.execute(
                                "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) VALUES (?, NULL, ?, ?, ?, ?, ?, ?, 0)",
                                (new_id(PREFIX_TRANSLATION), lslid, lang, str(otr.get("content") or ""), str(otr.get("proofread_content") or ""), 1 if otr.get("selected") else 0, ts),
                            )
                        stats["other_translations"] += 1
                        my = {"id": otid}  # 该语言行已占用
        # 源 id 映射（osid → (lslid, lfid, osid)），供 typeset 使用
        src_map: dict[str, tuple[str, str, str]] = {osid: (row["slid"], row["lfid"], osid) for osid, row in src_rows.items()}

        # ---- 章节（锚点 → 本地 chapter；start_file 映射本地 fid） ----
        try:
            ch_resp = provider.request_json("GET", f"/v1/projects/{online_pid}/chapters")
            arr = ch_resp.get("data") if isinstance(ch_resp, dict) else ch_resp
            arr = arr if isinstance(arr, list) else []
            # 线上章节顺序 = 数组顺序（后端按起始页索引排好）；本地 chapter 表没有「顺序」列，
            # 顺序由 start_file_id 在图片页序中的位置决定（v1compat._chapter_windows）。
            # 这里按数组顺序给每个锚点映射 local_start；seq 保留线上的（AUTO 通常从 1 起；若线上是老的 AUTO+seq=0 则按线上原值）。
            for ci, c in enumerate(arr):
                if not isinstance(c, dict):
                    continue
                sf = c.get("start_file")
                if isinstance(sf, dict):
                    of_start = str(sf.get("id") or "")
                elif sf:
                    of_start = str(sf)
                else:
                    of_start = str(c.get("start_file_id") or "")
                local_start = fid_map.get(of_start)
                if not local_start:
                    stats["chapters_skipped"] = stats.get("chapters_skipped", 0) + 1
                    continue
                raw_type = c.get("type")
                ctype = int(raw_type) if raw_type is not None else 0
                # 兼容老数据「AUTO+seq<=0」：线上 to_api 已经返回 effective type（4 序章）
                cseq = int(c.get("seq") or 0)
                if ctype == 0 and cseq <= 0:
                    ctype, cseq = 4, cseq
                custom = str(c.get("custom_name") or "")
                display = str(c.get("display_name") or "")
                # custom_name 原样保留（线上自定义名）；为空时本地按 type/seq 自动生成显示名（第N话/封面…），
                # 与线上 display_name 一致。display 仅用于兜底：若某个老数据只给了 display_name 没给 custom_name
                # 且 display_name 又不像自动名（不是「第N话」/固定名），才当作自定义名保留。
                if not custom and display:
                    auto_like = (
                        bool(re.fullmatch(r"第\d+话", display))
                        or display in ("番外", "封面", "目录", "序章", "尾页", "后记", "其他")
                    )
                    if not auto_like:
                        custom = display
                try:
                    with db.transaction() as conn:
                        conn.execute(
                            "INSERT INTO chapter(chapter_id, project_id, type, seq, custom_name, start_file_id, thumbnail, create_time, edit_time, dirty) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                            (new_id(PREFIX_CHAPTER), local_pid, ctype, cseq, custom, local_start, "", ts, ts),
                        )
                    stats["chapters"] += 1
                except Exception as exc:  # noqa: BLE001 - 重复锚点/非法 type 不应让整个转换失败，跳过并计数
                    stats["chapters_skipped"] = stats.get("chapters_skipped", 0) + 1
                    logger.warning("convert chapter skipped %s/%s: %s", online_pid, c.get("id"), exc)
        except OnlineHttpError as exc:
            code, _, _ = _normalize_online_error(exc)
            if code == 401:
                raise
            logger.warning("convert chapters failed %s: %s", online_pid, exc)

        # ---- 嵌字字体选择（每 target） ----
        for t in targets:
            tid = str(t.get("id") or "")
            lang = _target_lang(t)
            if not tid or not lang:
                continue
            try:
                tf = provider.request_json("GET", f"/v1/projects/{online_pid}/typeset-fonts?target_id={tid}")
            except OnlineHttpError as exc:
                code, _, _ = _normalize_online_error(exc)
                if code == 401:
                    raise
                stats["typeset_fonts_failed"] += 1
                continue
            items = tf.get("items") if isinstance(tf, dict) else tf
            items = items if isinstance(items, list) else []
            for it in items:
                if not isinstance(it, dict):
                    continue
                osid = str(it.get("source_id") or "")
                if osid not in src_map:
                    continue
                lslid = src_map[osid][0]
                with db.transaction() as conn:
                    conn.execute(
                        "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_dsig, original_auto, weight, replacement_family_key, replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                        (new_id(PREFIX_TYPESET_FONT), local_pid, lslid, lang, str(it.get("original_text") or ""), it.get("original_family_key"), it.get("original_dsig"), 1 if it.get("original_auto") else 0,
                         str(it.get("weight") or "R"), it.get("replacement_family_key"), it.get("replacement_dsig"), it.get("replacement_weight"), 1 if it.get("replacement_manual") else 0, ts),
                    )
                stats["typeset_fonts"] += 1

        # ---- 项目字体清单（aggregate 统计；task-298：同时把项目引用到的字体身份/方案/配套对导入本地字体库） ----
        try:
            fa = provider.request_json("GET", f"/v1/projects/{online_pid}/fonts:aggregate")
            if isinstance(fa, dict):
                stats["project_fonts"] = {
                    "family_count": len((fa.get("family") or {}).get("families") or []),
                    "font_count": len((fa.get("font") or {}).get("fonts") or []),
                    "summary": fa.get("summary"),
                }
        except OnlineHttpError as exc:
            code, _, _ = _normalize_online_error(exc)
            if code == 401:
                raise

        # ==== task-298：字体数据反向导入（只读线上）====================================
        # 线上数据来源（各自容错：一个端点 404/空都不影响其它）：
        #  a) typeset_font 里出现的 original_family_key/replacement_family_key（复合选择键 ``kind|family_key|n|i``）
        #     → 需要团队字体库/项目集字体池里对应身份的元信息（family/taxonomy/weights…）→ 写本地 font_identity；
        #  b) 团队级 font-schemes + 项目集级 font-schemes（详情 GET，含 rules）；方案里 font_id 引用 → 解析成
        #     远端字体记录 → 落本地 font_identity 并生成「本地 fiid」映射 → 写本地 font_scheme（strategy/rules/origin
        #     里的 font_id 改成本地 fiid）；
        #  c) 字体身份上的 kana_pair（若团队字体接口带）→ 写本地 font_kana_pair；
        #  d) 项目 fonts:aggregate / GET /v1/projects/<sid>/fonts 的清单里「已记录」的 dsig 身份（若 aggregate 有）。
        try:
            font_stats = _import_online_fonts(
                db, provider, online_pid, online_team_id, online_psid, local_pid, ts,
                created_fiids=created_fiids, created_fschids=created_fschids, created_kana_keys=created_kana_keys,
            )
            stats.update(font_stats)
        except OnlineHttpError as exc:
            code, _, _ = _normalize_online_error(exc)
            if code == 401:
                raise
            logger.warning("convert fonts failed %s: %s", online_pid, exc)
            stats["fonts_failed"] = stats.get("fonts_failed", 0) + 1

        # ---- 记录转换来源 + 统计 ----
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO online_local_conversion(origin_online_pid, local_pid, online_name, local_name, stats_json, converted_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(origin_online_pid) DO UPDATE SET local_pid = excluded.local_pid, online_name = excluded.online_name, local_name = excluded.local_name, stats_json = excluded.stats_json, converted_at = excluded.converted_at, updated_at = excluded.updated_at",
                (online_pid, local_pid, online_name, local_name, json.dumps(stats, ensure_ascii=False), ts, ts),
            )
            # task-302：转换出的本地项目默认且不自动同步（显式再写一次 sync_enabled=0，避免任何旧值/列默认值残留）
            conn.execute("UPDATE project SET updated_at = ?, sync_enabled = 0 WHERE pid = ?", (ts, local_pid))
        return {"ok": True, "already_converted": False, "local_pid": local_pid, "online_pid": online_pid, "online_name": online_name, "name": local_name, "converted_at": ts, "stats": stats, "message": "已转换为本地项目（下载完成）"}
    except Exception:
        # 转换失败：清理本次半成品（不碰线上；只删本次新建的字体行，不动本地原有字体库；不删 file 图片缓存）
        try:
            with db.transaction() as conn:
                for table in ("translation", "typeset_font"):
                    if table == "translation":
                        conn.execute("DELETE FROM translation WHERE slid IN (SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?)", (local_pid,))
                    else:
                        conn.execute("DELETE FROM typeset_font WHERE pid = ?", (local_pid,))
                conn.execute("DELETE FROM source WHERE fid IN (SELECT fid FROM file WHERE pid = ?)", (local_pid,))
                conn.execute("DELETE FROM chapter WHERE project_id = ?", (local_pid,))
                conn.execute("DELETE FROM file WHERE pid = ?", (local_pid,))
                conn.execute("DELETE FROM project WHERE pid = ?", (local_pid,))
                for fiid in created_fiids:
                    conn.execute("DELETE FROM font_identity WHERE fiid = ? AND team_id = ?", (fiid, LOCAL_FONT_TEAM))
                for fschid in created_fschids:
                    conn.execute("DELETE FROM font_scheme WHERE fschid = ?", (fschid,))
                for key in created_kana_keys:
                    conn.execute("DELETE FROM font_kana_pair WHERE team_id = ? AND kana_family_key = ?", (LOCAL_FONT_TEAM, key))
                try:
                    conn.execute("DELETE FROM online_conv_file_map WHERE owner_pid = ?", (local_pid,))
                    conn.execute("DELETE FROM online_conv_source_map WHERE owner_pid = ?", (local_pid,))
                    conn.execute("DELETE FROM online_conv_translation_map WHERE owner_pid = ?", (local_pid,))
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            logger.exception("convert rollback cleanup failed %s", local_pid)
        raise


def _import_online_fonts(
    db: Database,
    provider: OnlineProvider,
    online_pid: str,
    online_team_id: str,
    online_psid: str,
    online_local_pid: str,
    ts: int,
    *,
    created_fiids: list[str],
    created_fschids: list[str],
    created_kana_keys: list[str],
) -> dict[str, Any]:
    """task-298：把「线上项目引用到的字体身份 + 团队/项目集字体替换方案 + 配套对」导入本地字体库。

    只读线上；幂等：本地已有同 (kind, family_key, weight_key, italic) → 复用 fiid；
    本地已有同 ``origin.source_remote_scheme_id`` + 同 scope 的方案 → 更新而不重复建。
    线上本来没有的数据（如项目 fonts:aggregate empty）不会凭空造，只统计为 0。
    """
    import hashlib

    stats: dict[str, Any] = {
        "font_identities_new": 0, "font_identities_existing": 0, "font_schemes": 0,
        "font_kana_pairs": 0, "font_schemes_failed": 0, "font_refs_unresolved": 0,
        "scheme_actions": [], "font_identity_map": {},
    }
    if not online_team_id:
        return stats

    def _safe_get(path: str) -> Any:
        try:
            return provider.request_json("GET", path)
        except OnlineHttpError as exc:
            code, _, _ = _normalize_online_error(exc)
            if code == 401:
                raise
            logger.info("convert fonts GET %s skipped: %s", path, exc)
            return None

    # ---- 1) 远端字体池（团队库 + 项目集字体页；两者条目形状略不同 → 合并同 id） ----
    remote_by_id: dict[str, list[dict[str, Any]]] = {}
    remote_all: list[dict[str, Any]] = []

    def _collect_remote_fonts(path: str) -> None:
        for page in range(1, 51):
            payload = _safe_get(f"{path}?page={page}&limit=200")
            items, has_more = fsync.remote_font_list_items(payload)
            if not items:
                break
            for rec in items:
                fid = str(rec.get("id") or "")
                if fid:
                    remote_by_id.setdefault(fid, []).append(rec)
                remote_all.append(rec)
            if not has_more and len(items) < 200:
                break

    _collect_remote_fonts(f"/v1/teams/{online_team_id}/fonts")
    if online_psid:
        _collect_remote_fonts(f"/v1/teams/{online_team_id}/project-sets/{online_psid}/fonts")
    proj_fonts_doc = _safe_get(f"/v1/projects/{online_pid}/fonts")
    for rec in fsync.remote_font_list_items(proj_fonts_doc)[0]:
        rid0 = str(rec.get("id") or "")
        if rid0:
            remote_by_id.setdefault(rid0, []).append(rec)
            remote_all.append(rec)
    # aggregate（可能为空）：有记录时并入池
    fa_doc = _safe_get(f"/v1/projects/{online_pid}/fonts:aggregate")
    agg_records = fsync.aggregate_font_records(fa_doc) if isinstance(fa_doc, dict) and not fa_doc.get("empty") else []
    for rec in agg_records:
        remote_all.append(rec)
    remote_by_key: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for rec in remote_all:
        key_part = str(rec.get("family_key") or "").strip()
        if key_part:
            remote_by_key.setdefault((int(rec.get("kind") or 1), fsync._norm_family(key_part)), []).append(rec)

    def _pick_by_weight_italic(pool: list[dict[str, Any]], weight: str | None, italic: bool | None) -> dict[str, Any] | None:
        if not pool:
            return None
        want_w = (str(weight or "").strip().upper() or None)
        if want_w:
            for rec in pool:
                if str(rec.get("weight_key") or "").strip().upper() == want_w and (italic is None or bool(rec.get("italic")) == bool(italic)):
                    return rec
        if italic is not None:
            for rec in pool:
                if bool(rec.get("italic")) == bool(italic):
                    return rec
        return pool[0]

    # ---- 2) 方案列表（团队 + 项目集；列表项不带 rules → 逐条取详情） ----
    schemes: list[dict[str, Any]] = []
    for scope_path, scope_psid in (
        (f"/v1/teams/{online_team_id}/font-schemes", ""),
        (f"/v1/teams/{online_team_id}/project-sets/{online_psid}/font-schemes" if online_psid else "", online_psid),
    ):
        if not scope_path:
            continue
        for page in range(1, 51):
            payload = _safe_get(f"{scope_path}?page={page}&limit=100")
            items: list[Any] = []
            if isinstance(payload, list):
                items = payload
            elif isinstance(payload, dict):
                for k in ("data", "items", "schemes"):
                    if isinstance(payload.get(k), list):
                        items = payload[k]
                        break
            if not items:
                break
            for item in items:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or "")
                if not sid:
                    continue
                detail = _safe_get(f"{scope_path}/{sid}")
                scheme_obj = detail.get("scheme") if isinstance(detail, dict) and isinstance(detail.get("scheme"), dict) else (detail if isinstance(detail, dict) else {})
                merged = dict(item)
                merged.update({k: v for k, v in scheme_obj.items() if v is not None})
                merged["project_set"] = scope_psid or None
                merged["scope_kind"] = "project_set" if scope_psid else "team"
                schemes.append(merged)
            if len(items) < 100:
                break

    # ---- 3) 需要导入的远端字体记录（远端 id → 记录；另收集无 id 的 aggregate 兜底） ----
    needed: dict[str, dict[str, Any]] = {}       # remote id → 记录
    unkeyed: list[dict[str, Any]] = []            # aggregate 风格（无 id）
    # 3a) typeset 选择键
    tf_rows = db.query_all(
        "SELECT tf.original_family_key AS ok, tf.weight AS ow, tf.replacement_family_key AS rk, tf.replacement_weight AS rw "
        "FROM typeset_font tf JOIN source s ON s.slid = tf.slid JOIN file f ON f.fid = s.fid WHERE f.pid = ?",
        (online_local_pid,),
    )
    for row in tf_rows:
        for selector, weight, default_kind in ((row["ok"], row["ow"], 1), (row["rk"], row["rw"], 2)):
            kind, family_key, italic_hint = fsync.parse_family_selector(selector, default_kind=default_kind)
            if not family_key:
                continue
            pool = [r for r in (remote_by_key.get((kind, fsync._norm_family(family_key))) or []) if italic_hint is None or bool(r.get("italic")) == bool(italic_hint)]
            if not pool:
                stats["font_refs_unresolved"] += 1
                continue
            hit = _pick_by_weight_italic(pool, weight, italic_hint)
            if hit is not None:
                rid = str(hit.get("id") or "")
                if rid:
                    needed.setdefault(rid, hit)
                elif hit not in unkeyed:
                    unkeyed.append(hit)

    # 3b) 方案里引用的 font_id → 远端字体记录
    unresolved_ids: set[str] = set()

    def _walk_font_refs(value: Any, key: str | None = None) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                _walk_font_refs(v, str(k))
        elif isinstance(value, list):
            for v in value:
                _walk_font_refs(v, key)
        elif isinstance(value, str) and key in ("font_id", "from_font", "to_font", "source_font", "target_font"):
            rid = value.strip()
            if not rid or rid in needed or rid in unresolved_ids:
                return
            rec = fsync._resolve_remote_font_ref(rid, remote_by_id)
            if rec is not None:
                needed[rid] = dict(rec)
            else:
                unresolved_ids.add(rid)
                stats["font_refs_unresolved"] += 1

    for sch in schemes:
        _walk_font_refs(sch.get("strategy"))
        _walk_font_refs(sch.get("rules"))

    # ---- 4) 落本地 font_identity（幂等：按唯一键复用） ----
    def _find_local_identity(rec_fields: dict[str, Any]) -> Any:
        return db.query_one(
            "SELECT fiid FROM font_identity WHERE team_id = ? AND kind = ? AND family_key = ? AND weight_key = ? AND italic = ?",
            (LOCAL_FONT_TEAM, rec_fields["kind"], rec_fields["family_key"], rec_fields["weight_key"], 1 if rec_fields["italic"] else 0),
        )

    def _upsert_identity(rec: dict[str, Any]) -> str | None:
        fields = fsync.local_identity_fields(rec, default_team=LOCAL_FONT_TEAM)
        hit = _find_local_identity(fields)
        if hit is not None:
            stats["font_identities_existing"] += 1
            return str(hit["fiid"])
        fiid = new_id(PREFIX_FONT_IDENTITY)
        cols = ["fiid", "team_id", "created_at", "updated_at"]
        vals: list[Any] = [fiid, LOCAL_FONT_TEAM, ts, ts]
        for col in ("kind", "target_language", "dsig", "fsig", "ffp", "gguard", "family", "family_ja", "family_zh", "family_key",
                    "aliases_json", "ps_names_json", "ps_keys_json", "vendor_key", "product", "taxonomy", "kana_class", "script_scope",
                    "weights_json", "weight_key", "weight_min", "weight_max", "italic", "style", "versions_json", "license_note",
                    "source", "source_note", "status"):
            cols.append(col)
            vals.append(fields[col])
        sql = f"INSERT INTO font_identity({', '.join(cols)}) VALUES ({', '.join(['?'] * len(cols))})"
        try:
            with db.transaction() as conn:
                conn.execute(sql, vals)
        except Exception as exc:  # noqa: BLE001 - 唯一键冲突 → 退回查已有
            hit2 = _find_local_identity(fields)
            if hit2 is not None:
                stats["font_identities_existing"] += 1
                return str(hit2["fiid"])
            logger.warning("convert font identity insert failed %s: %s", fields.get("family_key"), exc)
            return None
        created_fiids.append(fiid)
        stats["font_identities_new"] += 1
        return fiid

    remote_to_local: dict[str, str] = {}
    for rid, rec in needed.items():
        local_id = _upsert_identity(rec)
        if local_id:
            remote_to_local[rid] = local_id
    for rec in unkeyed:
        _upsert_identity(rec)

    # 兜底：aggregate / 无 id 池里「已记录」的字体能按 (kind,family_key,weight_key) 补上 identity
    for rec in agg_records:
        _upsert_identity(rec)
    # unkeyed（aggregate 行）与 needed 远端记录同身份时：给该 rid 一个本地 fiid
    for rid, rec in needed.items():
        if rid in remote_to_local:
            continue
        fields = fsync.local_identity_fields(rec, default_team=LOCAL_FONT_TEAM)
        hit = _find_local_identity(fields)
        if hit is not None:
            remote_to_local[rid] = str(hit["fiid"])

    # ---- 4b) 用「本地 fiid」重写方案中的 font_id 引用 ----
    # 策略：先把所有远端引用 id → 本地 fiid（remote_to_local）；方案里引用的远端记录若已生成占位身份
    # （fsync.remote_scheme_to_local 的 fi_<hash>），则用「同身份的远端→本地」映射把占位替换回正式 fiid。
    known_rows = [dict(r) for r in db.query_all("SELECT * FROM font_identity WHERE team_id = ?", (LOCAL_FONT_TEAM,))]
    local_by_lookup: dict[tuple[int, str, str, bool], str] = {}
    for row in known_rows:
        try:
            local_by_lookup[fsync.identity_lookup_key(row)] = str(row["fiid"])
        except Exception:  # noqa: BLE001
            continue

    def _lookup_local(fields: dict[str, Any]) -> str | None:
        try:
            key = fsync.font_lookup_key(int(fields["kind"]), str(fields["family_key"]), str(fields["weight_key"]), bool(fields["italic"]))
        except Exception:  # noqa: BLE001
            return None
        return local_by_lookup.get(key)

    # 已知远端→本地（按远端记录）
    for rid, rec in remote_to_local.items():
        rec2 = needed.get(rid) or {}
        f2 = fsync.local_identity_fields(rec2, default_team=LOCAL_FONT_TEAM) if rec2 else {}
        lid = _lookup_local(f2) if f2 else None
        if lid:
            remote_to_local[rid] = lid

    def _placeholder_id(rec_fields: dict[str, Any]) -> str:
        key = fsync.font_lookup_key(rec_fields["kind"], rec_fields["family_key"], rec_fields["weight_key"], bool(rec_fields["italic"]))
        return "fi_" + hashlib.sha1("|".join(str(part) for part in key).encode("utf-8")).hexdigest()[:20].upper()

    # ---- 5) 方案 → 本地 font_scheme ----
    for sch in schemes:
        sid = str(sch.get("id") or "")
        if not sid:
            continue
        try:
            fields, extras = fsync.remote_scheme_to_local(sch, remote_by_id, known_identities=known_rows)
        except Exception as exc:  # noqa: BLE001
            stats["font_schemes_failed"] += 1
            logger.warning("convert scheme parse failed %s: %s", sid, exc)
            continue
        # 方案里的远端引用（extras 之外的，如 strategy 源头字体）：remote_to_local 已给出本地 fiid；
        # remote_scheme_to_local 对每个远端引用都算了 placeholder → 把 placeholder/远端 id 都映射到正式 fiid。
        replacement: dict[str, str] = {}
        for rid in list(needed.keys()):
            rec = needed[rid]
            rec_fields = fsync.local_identity_fields(rec, default_team=LOCAL_FONT_TEAM)
            local_id = _lookup_local(rec_fields)
            ph = _placeholder_id(rec_fields)
            if local_id:
                replacement[ph] = local_id
                replacement[rid] = local_id
        # 方案里引用的远端字体（fsync.remote_scheme_to_local 能解析到的）：对齐到本地已有同身份行
        def _extra_remote(extra: dict[str, Any]) -> dict[str, Any] | None:
            pool = remote_by_key.get((int(extra.get("kind") or 1), fsync._norm_family(str(extra.get("family_key") or "")))) or []
            if not pool:
                return None
            return _pick_by_weight_italic(pool, extra.get("weight_key"), bool(extra.get("italic")))

        for extra in extras:
            remote_rec = _extra_remote(extra)
            local_id = None
            if remote_rec is not None:
                rid0 = str(remote_rec.get("id") or "")
                if not rid0:
                    rec_fields = fsync.local_identity_fields(remote_rec, default_team=LOCAL_FONT_TEAM)
                    rec_fields["id"] = "__lookup__"
                    local_id = _lookup_local(rec_fields)
                else:
                    local_id = remote_to_local.get(rid0) or _lookup_local(fsync.local_identity_fields(needed.get(rid0) or remote_rec, default_team=LOCAL_FONT_TEAM))
            if not local_id:
                local_id = _lookup_local(extra)
            if not local_id:
                local_id = _upsert_identity(remote_rec or extra)
            ph = _placeholder_id(extra)
            if local_id:
                replacement[ph] = local_id
        # 还有「远端 id 直接出现在 strategy 里、remote_scheme_to_local 没解析到（remote_by_id 无此 id）」→ 不在 replacement
        strategy = fsync.parse_json_dict(fields["strategy_json"])
        if strategy and replacement:
            fields["strategy_json"] = json.dumps(fsync.rewrite_strategy_font_ids(strategy, replacement), ensure_ascii=False)
        try:
            rules_list = json.loads(fields["rules_json"] or "[]")
        except Exception:  # noqa: BLE001
            rules_list = []
        if isinstance(rules_list, list) and rules_list and replacement:
            fields["rules_json"] = json.dumps(fsync.rewrite_rules_font_ids(rules_list, replacement), ensure_ascii=False)
        origin_doc = fsync.parse_json_dict(fields["origin_json"])
        if origin_doc and replacement:
            origin_doc = fsync.rewrite_origin_font_ids(origin_doc, replacement)
        psid = str(fields.get("project_set_id") or "")
        hit_sch = None
        for row in db.query_all("SELECT * FROM font_scheme WHERE team_id = ?", (LOCAL_FONT_TEAM,)):
            o = fsync.parse_json_dict(row["origin_json"])
            if str(o.get("source_remote_scheme_id") or "") == sid and str(row["project_set_id"] or "") == psid:
                hit_sch = row
                break
        if hit_sch is not None:
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE font_scheme SET name=?, description=?, target_language=?, status=?, is_default=?, default_strategy=?, "
                    "strategy_json=?, rules_json=?, scope_json=?, origin_json=?, stats_json=?, version=?, updated_at=? WHERE fschid=?",
                    (fields["name"], fields["description"], fields["target_language"], fields["status"], fields["is_default"],
                     fields["default_strategy"], fields["strategy_json"], fields["rules_json"], fields["scope_json"],
                     json.dumps(origin_doc, ensure_ascii=False), fields["stats_json"], fields["version"], ts, hit_sch["fschid"]),
                )
            stats["font_schemes"] += 1
            stats["scheme_actions"].append("updated")
            continue
        fschid = new_id(PREFIX_FONT_SCHEME)
        if fields["is_default"]:
            with db.transaction() as conn:
                conn.execute("UPDATE font_scheme SET is_default = 0 WHERE team_id = ? AND project_set_id = ?", (LOCAL_FONT_TEAM, psid))
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO font_scheme(fschid, team_id, project_set_id, name, slug, description, target_language, status, is_default, default_strategy, strategy_json, rules_json, scope_json, origin_json, stats_json, version, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (fschid, LOCAL_FONT_TEAM, psid, fields["name"], fields["slug"], fields["description"], fields["target_language"],
                 fields["status"], fields["is_default"], fields["default_strategy"], fields["strategy_json"], fields["rules_json"],
                 fields["scope_json"], json.dumps(origin_doc, ensure_ascii=False), fields["stats_json"], fields["version"], ts, ts),
            )
        created_fschids.append(fschid)
        stats["font_schemes"] += 1
        stats["scheme_actions"].append("created")

    # ---- 6) 配套对（远端字体记录里的 kana_pair，若端点返回） ----
    try:
        for rec in remote_all:
            if not isinstance(rec, dict):
                continue
            kp = rec.get("kana_pair")
            if not isinstance(kp, dict) or not kp.get("kanji_family_key"):
                continue
            kana_key = str(kp.get("kana_family_key") or rec.get("family_key") or "")
            if not kana_key:
                continue
            kanji_key = str(kp.get("kanji_family_key") or "")
            weight_map = kp.get("weight_map") if isinstance(kp.get("weight_map"), dict) else {}
            note = str(kp.get("note") or "")
            hitp = db.query_one("SELECT 1 AS x FROM font_kana_pair WHERE team_id = ? AND kana_family_key = ?", (LOCAL_FONT_TEAM, kana_key))
            if hitp is not None:
                with db.transaction() as conn:
                    conn.execute(
                        "UPDATE font_kana_pair SET kanji_family_key = ?, weight_map_json = ?, note = ?, updated_at = ? WHERE team_id = ? AND kana_family_key = ?",
                        (kanji_key, json.dumps(weight_map, ensure_ascii=False), note, ts, LOCAL_FONT_TEAM, kana_key),
                    )
                continue
            with db.transaction() as conn:
                conn.execute(
                    "INSERT INTO font_kana_pair(team_id, kana_family_key, kanji_family_key, weight_map_json, note, source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 2, ?, ?)",
                    (LOCAL_FONT_TEAM, kana_key, kanji_key, json.dumps(weight_map, ensure_ascii=False), note, ts, ts),
                )
            created_kana_keys.append(kana_key)
            stats["font_kana_pairs"] += 1
    except Exception as exc:  # noqa: BLE001
        logger.info("convert kana pairs skipped: %s", exc)

    stats["font_identity_map"] = remote_to_local
    return stats


@router.post("/projects/{project_id}/convert-to-local", summary="将线上项目完整下载为正式本地项目（mode=local_only，不绑定原线上）；幂等")
def convert_online_project(project_id: str, request: Request, payload: ConvertIn | None = None) -> dict[str, Any]:
    db: Database = request.app.state.db
    provider = _provider(request)
    storage = getattr(request.app.state, "storage", None)
    result = convert_to_local(db, provider, storage, project_id, with_images=bool(payload.with_images if payload else True), name_override=payload.name if payload else None)
    # task-66：转换完成后立即拉取该线上项目的术语库（术语集/候选/显式引用；项目集方案按已有映射）。
    # 只做只读拉取并写本地镜像，不改变 sync_enabled / 不上行；失败不影响转换结果。
    try:
        local_pid = result.get("local_pid") if isinstance(result, dict) else None
        if result.get("ok") and local_pid:
            factory = getattr(request.app.state, "term_sync_client_factory", None)
            client = None
            if callable(factory):
                try:
                    client = factory()
                except Exception:  # noqa: BLE001
                    client = None
            else:
                cfg = getattr(request.app.state, "server", None)
                if cfg is not None and getattr(cfg, "configured", False) and getattr(cfg, "token", None):
                    from .server import ServerClient  # noqa: PLC0415

                    client = ServerClient(cfg, transport=getattr(request.app.state, "upload_transport", None))
            if client is not None:
                from ..terms import sync as term_sync  # noqa: PLC0415

                data_dir = getattr(getattr(request.app.state, "settings", None), "data_dir", None)
                summary = term_sync.run_sync(
                    db, data_dir, scope="project", pid=str(local_pid), force=False, client=client
                )
                if isinstance(result, dict):
                    result["terms_sync"] = {
                        "state": summary.get("state"),
                        "pulled": summary.get("pulled"),
                        "errors": len(summary.get("errors") or []),
                    }
    except Exception:  # noqa: BLE001 - 术语拉取失败不影响项目转换
        logger.exception("task-66 转换后拉取术语库失败 online_pid=%s", project_id)
    return result


# ---------------------------------------------------------------------------
# task-302：转本地后「完结并删除线上」——不下载导出；自动生成全本导出 → 算术题二次确认 → DELETE → 本地收尾
# 编排实现在 upload/online_finish.py；这里只挂路由（/online router 已随 app.py 注册，无需改 app.py）。
# ---------------------------------------------------------------------------
class FinishExportIn(BaseModel):
    export_type: str | None = Field(default=None, description="ONLY_TEXT（默认，最小最快）| ALL")


class FinishIn(BaseModel):
    challenge_id: str | None = None
    answer: Any = None
    export_id: str | None = None


def _finish_cleanup_memory(request: Request, result: dict[str, Any]) -> None:
    """完结后清 pull_sync 内存态（镜像本地 pid + 转换项目 pid）；DB 已由 cleanup / UPDATE 收尾。"""
    pull = getattr(request.app.state, "pull_sync", None)
    if pull is None:
        return
    pids: set[str] = set()
    try:
        local_pid = (result.get("local_cleanup") or {}).get("local_pid")
        if local_pid:
            pids.add(str(local_pid))
        for p in result.get("converted_local_pids") or []:
            pids.add(str(p))
    except Exception:  # noqa: BLE001
        pass
    for pid in pids:
        try:
            state = getattr(pull, "_state", None)
            if isinstance(state, dict):
                state.pop(pid, None)
            active = getattr(pull, "_active", None)
            if isinstance(active, dict):
                active.pop(pid, None)
        except Exception:  # noqa: BLE001
            pass


@router.post("/projects/{project_id}/finish-export", summary="完结前自动生成全本导出（不下载文件）；已有成功导出则复用")
def finish_export(project_id: str, request: Request, payload: FinishExportIn | None = None) -> dict[str, Any]:
    provider = _provider(request)
    return prepare_finish_export(provider, project_id, export_type=payload.export_type if payload else None)


@router.post("/projects/{project_id}/finish-challenge", summary="获取完结算术验证题（二次确认；答案只在线上签名里）")
def finish_challenge(project_id: str, request: Request) -> dict[str, Any]:
    return prepare_finish_challenge(_provider(request), project_id)


@router.post("/projects/{project_id}/finish", summary="完结并删除线上项目（keep_files=false；成功后清理本地镜像并关闭转换项目同步）")
def finish_project(project_id: str, request: Request, payload: FinishIn | None = None) -> dict[str, Any]:
    db: Database = request.app.state.db
    provider = _provider(request)
    storage = getattr(request.app.state, "storage", None)
    try:
        ensure_tables(db)
    except Exception:  # noqa: BLE001
        pass
    result = finish_online_project(
        db,
        provider,
        storage,
        project_id,
        challenge_id=payload.challenge_id if payload else None,
        answer=payload.answer if payload else None,
        export_id=payload.export_id if payload else None,
    )
    _finish_cleanup_memory(request, result)
    return result
