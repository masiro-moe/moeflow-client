"""`/local/v1/workspace/projects` —— 本地项目 CRUD（纯离线，零账号）。

依据 `13-desktop/离线工作区与上传同步.md` §7.2。P0 只做建 / 列 / 详情 / 删；
`PATCH`（改名）、`.mfp` 导入导出、绑定服务端项目都在 P1。
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter

from fastapi import APIRouter, Depends, Query

from ..db import Database, now_ms
from ..errors import ApiError
from ..ids import PREFIX_PROJECT, new_id
from ..labelplus import insert_labelplus_placeholders, prepare_labelplus_for_create
from ..models import (
    FILE_TYPE_IMAGE,
    DeleteResult,
    ProjectCreate,
    ProjectDetail,
    ProjectOut,
    ProjectStats,
    ProjectsResponse,
    project_out,
)
from .deps import get_db, get_storage, require_project

router = APIRouter(prefix="/workspace", tags=["workspace"])

_ALLOWED_MODES = frozenset({"local_only", "mirrored", "diverged"})


@router.post("/projects", response_model=ProjectOut, status_code=201)
def create_project(payload: ProjectCreate, db: Database = Depends(get_db)) -> ProjectOut:
    """建本地项目：**不需要登录、不连服务器**（决策 §L22.1 / §L23）。

    `labelplus_txt` 非空 → 译文-first（task-203）：同一事务写占位 file + source +
    translation（与 `POST /local/v1/user/projects` 同一实现）。为空 / 缺省 → 原行为；
    未给 target_languages 时沿用原行为（[]），但带 labelplus_txt 时默认 `["zh-CN"]`
    （否则译文没有目标语言可落）。非法 TXT / 多目标语言 → 422 且无残留。
    """
    ts = now_ms()
    pid = new_id(PREFIX_PROJECT)
    targets = sorted({lang.strip() for lang in payload.target_languages if lang.strip()})
    if not targets and payload.labelplus_txt and payload.labelplus_txt.strip():
        targets = ["zh-CN"]
    # task-295：归属本地项目集（校验存在；缺省默认集 local-project-set）
    from . import local_project_sets as lps
    set_id = (payload.project_set or payload.project_set_id or "").strip() or lps.DEFAULT_PROJECT_SET_ID
    if lps.get_set_raw(db, set_id) is None:
        raise ApiError(404, "PROJECT_SET_NOT_FOUND", f"本地项目集不存在: {set_id}", project_set_id=set_id)
    labelplus_files = prepare_labelplus_for_create(payload.labelplus_txt, targets)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, project_set_sid, "
            "created_at, updated_at, dirty) VALUES (?, NULL, ?, ?, ?, ?, 'local_only', ?, ?, ?, 1)",
            (pid, payload.name, payload.intro, payload.source_language, json.dumps(targets, ensure_ascii=False), set_id, ts, ts),
        )
        if labelplus_files is not None:
            insert_labelplus_placeholders(
                conn,
                pid=pid,
                files=labelplus_files,
                target_language=targets[0],
                ts=ts,
            )
    row = db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
    assert row is not None  # 刚插入
    return project_out(row)


@router.get("/projects", response_model=ProjectsResponse)
def list_projects(
    db: Database = Depends(get_db),
    mode: str | None = Query(default=None, description="local_only / mirrored / diverged"),
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> ProjectsResponse:
    params: list[object] = []
    where = ""
    if mode is not None:
        if mode not in _ALLOWED_MODES:
            raise ApiError(400, "MODE_INVALID", f"mode 只能是 {sorted(_ALLOWED_MODES)}，收到 {mode!r}")
        where = "WHERE mode = ? "
        params.append(mode)
    total_row = db.query_one(f"SELECT COUNT(*) AS n FROM project {where}", params)  # noqa: S608 - 占位符参数化
    rows = db.query_all(
        f"SELECT * FROM project {where}ORDER BY updated_at DESC, created_at DESC LIMIT ? OFFSET ?",  # noqa: S608
        [*params, limit, offset],
    )
    return ProjectsResponse(items=[project_out(r) for r in rows], total=int(total_row["n"]) if total_row else 0)


@router.get("/projects/{pid}", response_model=ProjectDetail)
def get_project(pid: str, db: Database = Depends(get_db)) -> ProjectDetail:
    row = require_project(db, pid)
    stats = _project_stats(db, pid)
    base = project_out(row)
    return ProjectDetail(**base.model_dump(), stats=stats)


@router.delete("/projects/{pid}", response_model=DeleteResult)
def delete_project(
    pid: str,
    purge: bool = Query(default=False, description="true 才删 storage\\ 里已无引用的原图；默认保留（唯一副本不可轻删）"),
    db: Database = Depends(get_db),
    storage=Depends(get_storage),
) -> DeleteResult:
    require_project(db, pid)
    files = db.query_all("SELECT fid, sha256 FROM file WHERE pid = ?", (pid,))
    ref_counts = Counter(r["sha256"] for r in files if r["sha256"])

    removed_blobs = 0
    with db.transaction() as conn:
        # task-151：项目物理删除 → 其嵌字字体行一并清（显式；FK 亦随 source CASCADE）
        conn.execute("DELETE FROM typeset_font WHERE pid = ?", (pid,))
        # project 删除 → file 级联删除 → source 级联删除（foreign_keys=ON）
        conn.execute("DELETE FROM project WHERE pid = ?", (pid,))
        for sha, n in ref_counts.items():
            conn.execute(
                "UPDATE image_object SET ref_count = MAX(ref_count - ?, 0) WHERE sha256 = ?",
                (n, sha),
            )
        if purge:
            for sha in ref_counts:
                blob = conn.execute("SELECT ext, ref_count FROM image_object WHERE sha256 = ?", (sha,)).fetchone()
                if blob is not None and int(blob["ref_count"]) <= 0:
                    if storage.remove_image(sha, blob["ext"]):
                        removed_blobs += 1
                    conn.execute("DELETE FROM image_object WHERE sha256 = ?", (sha,))

    return DeleteResult(pid=pid, deleted=True, purged=purge, removed_files=len(files), removed_blobs=removed_blobs)


def _project_stats(db: Database, pid: str) -> ProjectStats:
    files = db.query_one(
        "SELECT COUNT(*) AS n FROM file WHERE pid = ? AND type = ?", (pid, FILE_TYPE_IMAGE)
    )
    boxes = db.query_one(
        "SELECT COUNT(*) AS n FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (pid,)
    )
    total = db.query_one(
        "SELECT COALESCE(SUM(io.bytes), 0) AS b FROM file f JOIN image_object io ON io.sha256 = f.sha256 "
        "WHERE f.pid = ?",
        (pid,),
    )
    return ProjectStats(
        files=int(files["n"]) if files else 0,
        boxes=int(boxes["n"]) if boxes else 0,
        bytes=int(total["b"]) if total else 0,
    )
