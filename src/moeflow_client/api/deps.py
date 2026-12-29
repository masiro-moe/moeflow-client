"""路由依赖与"本地 ID 必须是 `<前缀>_<ULID>`"的守卫。

刻意把格式校验放在查库之前：如果调用方误把服务端 24 位 hex ObjectId 发到本地
接口，这里立刻 400 并说明原因，而不是"查不到 → 404"掩盖真正的 bug
（离线工作区 §2.7 的类型安全目的）。
"""

from __future__ import annotations

import sqlite3

from fastapi import Request

from ..db import Database
from ..errors import ApiError
from ..ids import PREFIX_FILE, PREFIX_PROJECT, PREFIX_SOURCE, PREFIX_TRANSLATION, is_local_id, is_objectid_hex
from ..storage import StorageManager

__all__ = [
    "get_db",
    "get_storage",
    "get_llm",
    "get_detector",
    "get_detect_tasks",
    "parse_local_id",
    "require_project",
    "require_file",
    "require_source",
    "require_translation",
]


def get_db(request: Request) -> Database:
    return request.app.state.db


def get_storage(request: Request) -> StorageManager:
    return request.app.state.storage


def get_llm(request: Request):
    """本地 LLM 服务（`app.state.llm`，见 `moeflow_client.llm.LlmService`）。"""
    return request.app.state.llm


def get_detector(request: Request):
    """CPU 框选引擎（`app.state.detector`，见 `moeflow_client.detect.engine`）。"""
    return request.app.state.detector


def get_detect_tasks(request: Request):
    """框选异步任务管理器（`app.state.detect_tasks`）。"""
    return request.app.state.detect_tasks


def parse_local_id(value: str, prefix: str, kind: str) -> str:
    """校验路径参数是本地 ID；不是就 400（含 ObjectId 误用提示）。"""
    if is_local_id(value, prefix):
        return value
    hint = ""
    if is_objectid_hex(value):
        hint = "；这是 24 位 hex（服务端 ObjectId 形态），本地 ID 刻意不用它（离线工作区 §2.7）"
    raise ApiError(
        400,
        "LOCAL_ID_INVALID",
        f"{kind} ID 必须是 `{prefix}_<ULID>`（26 位 Crockford Base32），收到 {value!r}{hint}",
        value=value,
    )


def require_project(db: Database, pid: str) -> sqlite3.Row:
    parse_local_id(pid, PREFIX_PROJECT, "项目")
    row = db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
    if row is None:
        raise ApiError(404, "PROJECT_NOT_FOUND", f"本地项目不存在: {pid}", pid=pid)
    return row


def require_file(db: Database, fid: str) -> sqlite3.Row:
    parse_local_id(fid, PREFIX_FILE, "文件")
    row = db.query_one("SELECT * FROM file WHERE fid = ?", (fid,))
    if row is None:
        raise ApiError(404, "FILE_NOT_FOUND", f"本地文件不存在: {fid}", fid=fid)
    return row


def require_source(db: Database, slid: str) -> sqlite3.Row:
    parse_local_id(slid, PREFIX_SOURCE, "原文")
    row = db.query_one("SELECT * FROM source WHERE slid = ?", (slid,))
    if row is None:
        raise ApiError(404, "SOURCE_NOT_FOUND", f"本地原文不存在: {slid}", slid=slid)
    return row


def require_translation(db: Database, tlid: str) -> sqlite3.Row:
    parse_local_id(tlid, PREFIX_TRANSLATION, "译文")
    row = db.query_one("SELECT * FROM translation WHERE tlid = ?", (tlid,))
    if row is None:
        raise ApiError(404, "TRANSLATION_NOT_FOUND", f"本地译文不存在: {tlid}", tlid=tlid)
    return row