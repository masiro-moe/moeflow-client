"""图片导入 / 列表 / 原图字节（`/local/v1/workspace/...`）。

导入是**纯本地行为**（决策 §L23.3）：不触达服务端、不触发任何**线上**配额闸门；
但会按**本地单项目限额**（1000 页 / 2048 MB，可在「本地工具」页调；`[limits]`）拦截，
超限项进 `rejected`（`LOCAL_LIMIT_PAGES` / `LOCAL_LIMIT_SIZE`，带数字）。
原图落在 `storage\\`（内容寻址，唯一副本，不可清）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Request, Response, UploadFile
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from ..db import Database
from ..errors import ApiError
from ..importing import STATUS_ADDED, STATUS_SKIPPED, import_image
from ..models import (
    FILE_TYPE_IMAGE,
    FilesResponse,
    ImportRejected,
    ImportResult,
    ImportSkipped,
    file_out,
)
from ..storage import EXT_CONTENT_TYPE, StorageManager
from .deps import get_db, get_storage, require_file, require_project

router = APIRouter(prefix="/workspace", tags=["files"])


@router.post("/projects/{pid}/files", response_model=ImportResult)
async def import_files(
    pid: str,
    request: Request,
    files: list[UploadFile] = File(..., description="一张或多张图片（multipart，字段名 files）"),
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> ImportResult:
    require_project(db, pid)
    result = ImportResult()
    # task-69（用户纠正）：绑定项目整批导入前按网页版 upload_guard 预检；超限直接 422，不写任何一张。
    blobs = [
        (str(getattr(upload, "filename", None) or "unnamed"), await upload.read()) for upload in files
    ]
    from ..upload.import_guard import enforce_bound_import  # noqa: PLC0415

    await run_in_threadpool(
        enforce_bound_import,
        request.app,
        pid,
        incoming=[(name, len(data)) for name, data in blobs],
    )

    for upload_name, upload_data in blobs:
        outcome = import_image(db, storage, pid, upload_name, upload_data)
        if outcome.status == STATUS_ADDED and outcome.fid:
            row = db.query_one("SELECT * FROM file WHERE fid = ?", (outcome.fid,))
            if row is not None:
                result.added.append(file_out(row))
        elif outcome.status == STATUS_SKIPPED:
            result.skipped.append(
                ImportSkipped(name=outcome.name, reason=outcome.reason, detail=outcome.detail)
            )
        else:
            result.rejected.append(
                ImportRejected(
                    name=outcome.name,
                    reason=outcome.reason,
                    detail=outcome.detail,
                    limit=outcome.limit,
                    current=outcome.current,
                    adding=outcome.adding,
                    expected=outcome.expected,
                    exceeded=outcome.exceeded,
                    unit=outcome.unit,
                )
            )

    # task-69：绑定项目新增/替换图片 → 入队文件级增量同步（超限/失败进可见 sync 状态）
    if result.added:
        try:
            from . import manual_sync_hooks  # noqa: PLC0415

            manual_sync_hooks.files_touched(pid, request=request)
        except Exception:  # noqa: BLE001 - 钩子失败不影响本地导入
            pass
    return result


@router.get("/projects/{pid}/files", response_model=FilesResponse)
def list_files(pid: str, db: Database = Depends(get_db)) -> FilesResponse:
    require_project(db, pid)
    rows = db.query_all(
        "SELECT * FROM file WHERE pid = ? AND type = ? "
        "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
        (pid, FILE_TYPE_IMAGE),
    )
    return FilesResponse(items=[file_out(r) for r in rows], total=len(rows))


@router.get("/files/{fid}/image")
def get_image(
    fid: str,
    request: Request,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
):
    """原图字节（唯一副本 → 直接从 storage\\ 流式返回）。"""
    row = require_file(db, fid)
    sha = row["sha256"]
    if not sha:
        raise ApiError(409, "IMAGE_NOT_READY", f"文件还没有原图: {fid}", fid=fid)
    obj = db.query_one("SELECT ext FROM image_object WHERE sha256 = ?", (sha,))
    if obj is None:
        raise ApiError(410, "IMAGE_BLOB_MISSING", f"原图索引丢失: {sha}", fid=fid)
    ext = str(obj["ext"])
    path = storage.blob_path(sha, ext)
    if not path.is_file():
        raise ApiError(410, "IMAGE_BLOB_MISSING", f"原图文件不存在（storage 被清理？）: {path.name}", fid=fid)

    etag = f'"{sha}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, max-age=3600"})
    return FileResponse(
        path,
        media_type=EXT_CONTENT_TYPE.get(ext, "application/octet-stream"),
        headers={"ETag": etag, "Cache-Control": "private, max-age=3600"},
    )
