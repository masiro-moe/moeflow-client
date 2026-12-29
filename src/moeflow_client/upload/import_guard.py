"""task-69（用户纠正）：已绑定/双端同步项目在**本地新增图片入口**按网页版 upload_guard 预检并硬阻止。

规则（与 `backend-v1/services/upload_guard.py::precheck_upload` 同顺序/单位）：
  页数（永不豁免）→（原图授权生效则跳过体积两项）→ 总大小 → 平均大小。

基数（等价于服务端最终状态）：
  `服务端现有页数/体积 − 本地已删旧页（journal done 且本地缺失） + 已有未同步本地图片（sid=NULL）
   + 本次新增/替换页（整批相加）`

只对 `mode=mirrored` 且 `sid` 非空的项目生效；本地未绑定项目仍走本地限额（`importing`）。
服务端策略实时读取 `GET /v1/projects/<sid>/upload-policy`；读不到（离线/未登录）时用
journal 里最近一次上传预检的 policy 限制值 + 本地当前图片（sid 已同步 + 未同步）保守计算，
不因离线而放行超限导入。服务端拒绝（upload_guard）仍是二道防线。
"""

from __future__ import annotations

from typing import Any

from .orchestrator import PRECHECK_LIMITS
from .journal import JournalStore
from .server import ServerClient
from . import file_sync

__all__ = ["get_bound_policy", "check_bound_import", "enforce_bound_import"]


def _cached_limits(journal: dict[str, Any] | None) -> dict[str, Any]:
    """journal.precheck.policy（最近一次整包/文件同步读到的服务端生效值）→ 限制值。"""
    policy = ((journal or {}).get("precheck") or {}).get("policy")
    if not isinstance(policy, dict):
        policy = {}
    return {
        "max_pages_per_project": int(policy.get("max_pages_per_project") or PRECHECK_LIMITS["max_pages"]),
        "max_project_size_kb": int(policy.get("max_project_size_kb") or PRECHECK_LIMITS["max_total_kb"]),
        "max_avg_file_size_kb": int(policy.get("max_avg_file_size_kb") or PRECHECK_LIMITS["max_avg_kb"]),
        "upload_original": bool(policy.get("upload_original")),
        "can_upload_original": bool(policy.get("can_upload_original")),
        "source": str(policy.get("source") or "SITE_DEFAULT"),
    }


def _live_policy(app: Any, server_project_id: str) -> dict[str, Any] | None:
    """实时读取服务端生效 upload-policy；不可用/字段不全 → None（走保守本地口径）。"""
    state = getattr(app, "state", None)
    cfg = getattr(state, "server", None)
    if cfg is None or not getattr(cfg, "configured", False) or not getattr(cfg, "token", None):
        return None
    try:
        with ServerClient(cfg, transport=getattr(state, "upload_transport", None)) as client:
            payload = client.get_project_upload_policy(server_project_id)
        if not isinstance(payload, dict):
            return None
        required = ("max_pages_per_project", "max_project_size_kb", "max_avg_file_size_kb")
        if any(payload.get(key) is None for key in required):
            return None
        return payload
    except Exception:  # noqa: BLE001 - 读不到策略 → 保守回退；不阻断离线编辑
        return None


def _bound_project(app: Any, pid: str) -> dict[str, Any] | None:
    db = getattr(getattr(app, "state", None), "db", None)
    if db is None:
        return None
    row = db.query_one("SELECT pid, mode, sid FROM project WHERE pid = ?", (pid,))
    if row is None:
        return None
    row = dict(row)
    if str(row["mode"] or "") != "mirrored" or not row["sid"]:
        return None
    return row


def _local_usage_policy(limits: dict[str, Any], local_files: list[Any]) -> dict[str, Any]:
    """离线口径：以本地全部图片作为「服务端最终应有」的当前用量（含未同步）。"""
    count = len(local_files)
    kb = sum((int(f.bytes or 0) + 1023) // 1024 for f in local_files)
    size_bytes = sum(int(f.bytes or 0) for f in local_files)
    return {
        **limits,
        "project_image_count": count,
        "project_image_size_kb": kb,
        "project_image_bytes": size_bytes,
    }


def get_bound_policy(app: Any, pid: str) -> dict[str, Any] | None:
    """绑定项目 → 网页版生效 upload-policy 形状（含生效 current 用量）；非绑定 → None。

    供 `GET /local/v1/projects/<pid>/upload-policy` 使用：前端 FileList / EbookImportModal 的
    选图预检、用量条因此改用服务端页数/总大小/平均限制（而非本地限额）。
    """
    row = _bound_project(app, pid)
    if row is None:
        return None
    state = app.state
    local_files, sid_by_fid = file_sync.load_local_images(state.db, pid)
    journal = JournalStore(state.settings.data_dir).load(pid)
    live = _live_policy(app, str(row["sid"]))
    if live is not None:
        return file_sync.effective_policy_payload(live, journal, local_files, sid_by_fid)
    limits = _cached_limits(journal)
    count = len(local_files)
    kb = sum((int(f.bytes or 0) + 1023) // 1024 for f in local_files)
    size_bytes = sum(int(f.bytes or 0) for f in local_files)
    return {
        **limits,
        "project_image_count": count,
        "project_image_size_kb": kb,
        "project_image_bytes": size_bytes,
        "pending_file_count": sum(1 for f in local_files if not sid_by_fid.get(f.fid)),
        "deleted_file_count": 0,
        "limits_from_cache": True,
    }


def check_bound_import(
    app: Any,
    pid: str,
    *,
    incoming: list[tuple[str, int]],
    extra_kb: int = 0,
) -> dict[str, Any] | None:
    """绑定项目本地导入前预检 → 未超限 None；超限返回第一个 blocker（page→total→avg）。"""
    row = _bound_project(app, pid)
    if row is None:
        return None
    state = app.state
    local_files, sid_by_fid = file_sync.load_local_images(state.db, pid)
    journal = JournalStore(state.settings.data_dir).load(pid)
    live = _live_policy(app, str(row["sid"]))
    if live is not None:
        result = file_sync.build_import_precheck(
            pid=pid,
            local_files=local_files,
            sid_by_fid=sid_by_fid,
            journal=journal,
            project_policy=live,
            incoming=incoming,
            extra_kb=extra_kb,
        )
    else:
        limits = _cached_limits(journal)
        policy = _local_usage_policy(limits, local_files)
        # 离线口径：当前 = 本地全部图片（已同步 + 未同步），不需要再扣 deleted/加 unsynced
        sid_all = {f.fid: (sid_by_fid.get(f.fid) or "__local__") for f in local_files}
        result = file_sync.build_import_precheck(
            pid=pid,
            local_files=local_files,
            sid_by_fid=sid_all,
            journal={},
            project_policy=policy,
            incoming=incoming,
            extra_kb=extra_kb,
        )
    precheck = result["precheck"]
    if not precheck.get("ok"):
        blockers = list(precheck.get("blockers") or [])
        return blockers[0] if blockers else {"code": "LIMIT", "message": "上传限制未通过"}
    return None


def enforce_bound_import(
    app: Any,
    pid: str,
    *,
    incoming: list[tuple[str, int]],
    extra_kb: int = 0,
) -> None:
    """绑定项目超限 → 抛 `ApiError(422, 10110/10202/10203, 短文案, …网页版字段)`。

    调用方在**任何写入之前**调用；超限时本地不新增文件、不入 outbox、不请求服务端写接口。
    """
    from ..errors import ApiError  # noqa: PLC0415

    blocker = check_bound_import(app, pid, incoming=incoming, extra_kb=extra_kb)
    if blocker is None:
        return
    fields = file_sync.api_error_fields(blocker)
    code = fields.pop("code")
    message = fields.pop("message")
    raise ApiError(422, code, message, **fields)
