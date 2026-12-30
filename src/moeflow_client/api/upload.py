"""上传 API（`/local/v1/upload/...`）：建会话 / 续跑 / 查进度 / 回滚。

对齐 `离线工作区与上传同步.md` §7.3.2 的最小可用子集（P1 不做暂停/取消）：

| Method | Path | 用途 |
|---|---|---|
| POST | `/upload/precheck` | **上传前预检**（按服务端生效策略；页数/总大小/平均/原图豁免；不建会话）|
| POST | `/upload/sessions` | 建上传会话（幂等：同一项目重复 POST 返回同一会话）|
| GET  | `/upload/sessions` | 全部会话（概览）|
| GET  | `/upload/sessions/{upid}` | 进度（stage / 逐项状态 / 百分比 / last_error）|
| GET  | `/upload/sessions/{upid}/rollback-availability` | R32：当前是否可回滚（状态 / 10 分钟窗口 / 本地改动 / 服务端准入 + dry-run）|
| POST | `/upload/sessions/{upid}:start` | 开始或**续跑**（幂等；已在跑则 no-op）|
| POST | `/upload/sessions/{upid}:rollback` | 预演（默认）或执行回滚，成功后本地解绑 |
| GET  | `/upload/projects/{pid}/upload` | 某项目当前的上传会话 |

进度是**可轮询**的：`start` 立刻返回，真正的搬运在后台线程；前端拉 GET 看
`items`/`progress`。失败不抛 500：错误落在 `journal.last_error` 里（含阶段与对象），
重试就是再调一次 `:start`（断点续传）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from ..db import Database
from ..errors import ApiError
from ..upload.manager import UploadManager
from ..upload.manual_sync import ManualSyncManager
from pydantic import BaseModel, Field

__all__ = ["router"]

router = APIRouter(prefix="/upload", tags=["upload"])


class UploadDestination(BaseModel):
    """上传目的地（`离线工作区与上传同步.md` §7.3.1 的 `dest`，P1 先不带 role 相关字段）。"""

    team_id: str | None = Field(default=None, description="目标团队 id；缺省取当前账号第一个团队")
    project_set_id: str | None = Field(default=None, description="项目集 id；缺省取团队默认项目集")
    name: str | None = Field(default=None, max_length=128, description="服务端项目名；缺省用本地项目名")
    intro: str | None = Field(default=None, max_length=1000)
    source_language: str | None = Field(default=None, min_length=2, max_length=32)
    target_languages: list[str] | None = Field(default=None, description="目标语言 code 列表")


class UploadSessionCreate(BaseModel):
    project_id: str = Field(description="本地项目 id（p_<ULID>）")
    dest: UploadDestination = Field(default_factory=UploadDestination)


class UploadPrecheckRequest(UploadSessionCreate):
    """`POST /upload/precheck`：与建会话同一入参；只读，不落盘。"""


class UploadRollbackRequest(BaseModel):
    dry_run: bool = Field(default=True, description="默认只预演；false 才真正删服务端项目")
    acknowledge_exported: bool = Field(default=False, description="已知悉项目有成功导出")


def get_upload_manager(request: Request) -> UploadManager:
    manager: UploadManager | None = getattr(request.app.state, "upload_manager", None)
    if manager is None:  # pragma: no cover - create_app 必然注入
        raise ApiError(500, "UPLOAD_MANAGER_MISSING", "上传管理器未初始化")
    return manager


@router.post("/precheck")
def precheck_upload(
    payload: UploadPrecheckRequest, manager: UploadManager = Depends(get_upload_manager)
) -> dict[str, Any]:
    """上传前预检（task-188）：**服务端生效策略**（非客户端写死的默认值）。

    新项目读 `GET /v1/teams/<tid>/storage-prefs`；有既有会话（续传）时读
    `GET /v1/projects/<sid>/upload-policy` 的当前已上传页数/体积。
    判定顺序与网页 `upload_guard.precheck_upload` 一致：
    页数 → 原图豁免 → 总大小 → 平均。超限时 `blockers` 带完整算数。
    """
    return manager.preflight(payload.project_id, payload.dest.model_dump())


@router.post("/sessions", status_code=201)
def create_session(
    payload: UploadSessionCreate, manager: UploadManager = Depends(get_upload_manager)
) -> dict[str, Any]:
    journal = manager.create(payload.project_id, payload.dest.model_dump())
    return {"journal": journal, "running": manager.status(str(journal["upid"]))["running"]}


@router.get("/sessions")
def list_sessions(manager: UploadManager = Depends(get_upload_manager)) -> dict[str, Any]:
    sessions = manager.list_sessions()
    return {"items": sessions, "total": len(sessions)}


@router.get("/sessions/{upid}")
def get_session(upid: str, manager: UploadManager = Depends(get_upload_manager)) -> dict[str, Any]:
    return manager.status(upid)


@router.get("/sessions/{upid}/rollback-availability")
def rollback_availability(
    upid: str, manager: UploadManager = Depends(get_upload_manager)
) -> dict[str, Any]:
    """R32：回滚按钮能否显示 —— 仅上传成功后短窗口、本地无改动、服务端准入/dry-run 通过。

    返回 `{available, reasons, blockers, expires_in, deadline, ...}`；不可用/检查失败一律
    `available=false`（前端据此隐藏按钮，而不是 disabled）。
    """
    return manager.rollback_availability(upid)


@router.post("/sessions/{upid}:start")
def start_session(upid: str, manager: UploadManager = Depends(get_upload_manager)) -> dict[str, Any]:
    return manager.start(upid)


@router.post("/sessions/{upid}:rollback")
def rollback_session(
    upid: str,
    payload: UploadRollbackRequest | None = None,
    manager: UploadManager = Depends(get_upload_manager),
) -> dict[str, Any]:
    body = payload or UploadRollbackRequest()
    return manager.rollback(
        upid, dry_run=body.dry_run, acknowledge_exported=body.acknowledge_exported
    )


@router.get("/projects/{pid}/upload")
def project_upload(pid: str, manager: UploadManager = Depends(get_upload_manager)) -> dict[str, Any]:
    journal = manager.project_journal(pid)
    if journal is None:
        raise ApiError(404, "UPLOAD_SESSION_NOT_FOUND", f"项目还没有上传会话: {pid}", pid=pid)
    return journal


# ---------------------------------------------------------------------------
# task-291：项目绑定 + 手动修改即时同步状态（outbox）
# ---------------------------------------------------------------------------
def get_manual_sync(request: Request) -> ManualSyncManager | None:
    return getattr(request.app.state, "manual_sync", None)


def _pid_row(db: Database, pid: str) -> Any:
    row = db.query_one("SELECT pid FROM project WHERE pid = ?", (pid,))
    if row is None:
        raise ApiError(404, "PROJECT_NOT_FOUND", f"本地项目不存在: {pid}", pid=pid)
    return row


@router.get("/projects/{pid}/binding")
def project_binding(
    pid: str,
    request: Request,
    sync: ManualSyncManager | None = Depends(get_manual_sync),
) -> dict[str, Any]:
    """项目与服务端的绑定（server_project_id/team/项目集/session/target 映射）+ 手动同步状态。"""
    if sync is None:  # pragma: no cover - create_app 必然注入
        raise ApiError(500, "MANUAL_SYNC_MISSING", "手动同步管理器未初始化")
    _pid_row(request.app.state.db, pid)
    return sync.binding(pid)


@router.get("/bindings")
def list_bindings(
    request: Request,
    sync: ManualSyncManager | None = Depends(get_manual_sync),
) -> dict[str, Any]:
    """所有本地项目的绑定 + 手动同步状态（「上传与同步」页用）。"""
    if sync is None:  # pragma: no cover
        raise ApiError(500, "MANUAL_SYNC_MISSING", "手动同步管理器未初始化")
    rows = request.app.state.db.query_all("SELECT pid FROM project ORDER BY updated_at DESC, pid")
    items = [sync.binding(str(r["pid"])) for r in rows]
    return {"items": items, "total": len(items)}


@router.get("/projects/{pid}/manual-sync/items")
def project_manual_sync_items(
    pid: str,
    request: Request,
    include_done: bool = False,
    limit: int = 100,
    sync: ManualSyncManager | None = Depends(get_manual_sync),
) -> dict[str, Any]:
    """该项目的手动改动 outbox 明细（默认只列 pending / inflight / needs_attention）。"""
    if sync is None:  # pragma: no cover
        raise ApiError(500, "MANUAL_SYNC_MISSING", "手动同步管理器未初始化")
    _pid_row(request.app.state.db, pid)
    items = sync.list_items(pid, include_done=include_done, limit=max(1, min(int(limit), 500)))
    return {"items": items, "total": len(items), "status": sync.sync_status(pid)}


@router.post("/projects/{pid}/manual-sync:retry")
def project_manual_sync_retry(
    pid: str,
    request: Request,
    sync: ManualSyncManager | None = Depends(get_manual_sync),
) -> dict[str, Any]:
    """立即重试该项目所有待推/需确认的手动改动（清退避，唤醒后台 worker，不阻塞）。"""
    if sync is None:  # pragma: no cover
        raise ApiError(500, "MANUAL_SYNC_MISSING", "手动同步管理器未初始化")
    _pid_row(request.app.state.db, pid)
    reset = sync.retry(pid)
    return {"retried": reset, "binding": sync.binding(pid)}


@router.post("/projects/{pid}/binding:unbind")
def project_manual_sync_unbind(
    pid: str,
    request: Request,
    sync: ManualSyncManager | None = Depends(get_manual_sync),
) -> dict[str, Any]:
    """仅解绑本地记录（不动服务端项目；不等同回滚）：清掉该项目待推的手动改动并暂停推送。"""
    if sync is None:  # pragma: no cover
        raise ApiError(500, "MANUAL_SYNC_MISSING", "手动同步管理器未初始化")
    _pid_row(request.app.state.db, pid)
    discarded = sync.discard(pid)
    return {"unbound": False, "discarded": discarded, "note": "绑定由服务端回滚/上传决定；这里只清理待推手动改动", "binding": sync.binding(pid)}


@router.post("/manual-sync:flush")
def manual_sync_flush(
    request: Request,
    sync: ManualSyncManager | None = Depends(get_manual_sync),
) -> dict[str, Any]:
    """立即重试全部待推手动改动（清退避 + 唤醒 worker）。"""
    if sync is None:  # pragma: no cover
        raise ApiError(500, "MANUAL_SYNC_MISSING", "手动同步管理器未初始化")
    reset = sync.retry(None)
    return {"retried": reset, "running": sync.running()}
