"""R32 客户端回滚准入（本地策略层，放在服务端 24h 窗口 / 内容 guard 之前）。

用户口径：**只有刚上传成功、且此后没有任何本地改动 / 线上协作改动时**，才在短窗口内
提供「回滚服务端项目」。规则：

* 上传会话必须是 ``succeeded``（draft / failed / running / rolled_back 一律不可回滚）；
* 距上传完成不超过 ``ROLLBACK_FRESH_WINDOW_MINUTES``（默认 10 分钟；环境变量
  ``MOEFLOW_ROLLBACK_FRESH_WINDOW_MINUTES`` 可调，测试里也可直接改 manager 属性）；
* 上传后本地没有修改 / 未同步改动：project / file / source / translation 的 ``dirty``
  标志、``manual_sync_outbox`` 的 pending/inflight/needs_attention 行、或上传完成后
  新建的任何 outbox 行（已同步的 ``done`` 也算发生过本地编辑）；
* 服务端会话 ``rollback.allowed`` 为真，且 dry-run 不返回 ``already`` / ``blockers`` / 4xx
  （网络调用与 ApiError 映射在 ``manager.py``；本模块只放纯判定 / DB 只读查询）。

为什么不用 ``project.updated_at`` 作为「上传完成时间」/「是否改过」的判据：task-300 的
启动回填 ``backfill_uploaded_projects`` 每次启动都会把已上传项目的 ``project.updated_at``
刷新成启动时刻；拿它和清单比会误判「刚上传后重启 = 本地改过」。上传完成时刻改为在
journal 里持久化 ``completed_at``（成功时惰性回填，dry-run 刷新 journal 后也不会漂移）。
"""

from __future__ import annotations

import math
import os
from typing import Any

__all__ = [
    "DEFAULT_ROLLBACK_FRESH_WINDOW_MS",
    "ENV_ROLLBACK_FRESH_WINDOW_MINUTES",
    "ROLLBACK_FRESH_WINDOW_MINUTES",
    "local_change_signals",
    "local_rollback_reasons",
    "resolve_completion_anchor",
    "resolve_fresh_window_ms",
    "server_error_info",
]

ROLLBACK_FRESH_WINDOW_MINUTES = 10
ENV_ROLLBACK_FRESH_WINDOW_MINUTES = "MOEFLOW_ROLLBACK_FRESH_WINDOW_MINUTES"
DEFAULT_ROLLBACK_FRESH_WINDOW_MS = ROLLBACK_FRESH_WINDOW_MINUTES * 60 * 1000

_STATE_SUCCEEDED = "succeeded"
_ACTIVE_OUTBOX_STATES = ("pending", "inflight", "needs_attention")


def resolve_fresh_window_ms(override_ms: int | None = None) -> int:
    """回滚新鲜窗口（毫秒）。显式参数 > 环境变量 > 默认 10 分钟；非法/非正值回落默认。"""
    if override_ms is not None:
        try:
            value = int(override_ms)
        except (TypeError, ValueError):
            value = 0
        return value if value > 0 else DEFAULT_ROLLBACK_FRESH_WINDOW_MS
    raw = (os.environ.get(ENV_ROLLBACK_FRESH_WINDOW_MINUTES) or "").strip()
    if raw:
        try:
            minutes = float(raw)
        except ValueError:
            minutes = float("nan")
        if math.isfinite(minutes) and minutes > 0:
            return int(minutes * 60_000)
    return DEFAULT_ROLLBACK_FRESH_WINDOW_MS


def _positive_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def resolve_completion_anchor(
    journal: dict[str, Any], *, project_updated_at: Any = None
) -> tuple[int | None, str]:
    """上传完成锚点（毫秒时间戳）→ ``(anchor_ms, source)``；``None`` 表示未知。

    新日志：``journal["completed_at"]``（成功后的第一次准入检查惰性写入并持久化）。
    旧日志（v0.4.1 升级）：没有该字段时用 ``min(journal.updated_at, project.updated_at)``：
    - 上传完成时 ``project.updated_at`` = 完成时刻；之后启动回填会把它推晚，
      dry-run 预览会把 ``journal.updated_at`` 推晚 —— 两者取 min 能还原完成时刻；
    - 若上传后本地改过，幂等 / dirty 检查会隐藏按钮，锚点略偏晚也不会误放行。
    """
    raw = _positive_int(journal.get("completed_at"))
    if raw is not None:
        return raw, "journal.completed_at"
    if str(journal.get("state") or "") != _STATE_SUCCEEDED:
        return None, "none"
    candidates: list[int] = []
    journal_ts = _positive_int(journal.get("updated_at"))
    if journal_ts is not None:
        candidates.append(journal_ts)
    project_ts = _positive_int(project_updated_at)
    if project_ts is not None:
        candidates.append(project_ts)
    if not candidates:
        return None, "none"
    return min(candidates), "legacy_min(journal.updated_at,project.updated_at)"


def _count(db: Any, sql: str, params: tuple[Any, ...]) -> int:
    try:
        row = db.query_one(sql, params)
    except Exception:  # noqa: BLE001 - 旧库/测试夹具可能没有某张表
        return 0
    if row is None:
        return 0
    try:
        return int(row["c"])
    except Exception:  # noqa: BLE001 - 形状异常按 0 处理
        return 0


def local_change_signals(db: Any, pid: str, anchor_ms: int | None) -> dict[str, Any]:
    """上传后本地是否有改动 / 待同步（只读本地 SQLite；缺表按无信号处理）。"""
    out: dict[str, Any] = {
        "dirty_files": 0,
        "dirty_sources": 0,
        "dirty_translations": 0,
        "outbox_pending": 0,
        "outbox_after_upload": 0,
    }
    out["dirty_files"] = _count(
        db, "SELECT COUNT(*) AS c FROM file WHERE pid = ? AND dirty = 1", (pid,)
    )
    out["dirty_sources"] = _count(
        db,
        "SELECT COUNT(*) AS c FROM source s JOIN file f ON f.fid = s.fid "
        "WHERE f.pid = ? AND s.dirty = 1",
        (pid,),
    )
    out["dirty_translations"] = _count(
        db,
        "SELECT COUNT(*) AS c FROM translation t JOIN source s ON s.slid = t.slid "
        "JOIN file f ON f.fid = s.fid WHERE f.pid = ? AND t.dirty = 1",
        (pid,),
    )
    placeholders = ",".join("?" for _ in _ACTIVE_OUTBOX_STATES)
    out["outbox_pending"] = _count(
        db,
        f"SELECT COUNT(*) AS c FROM manual_sync_outbox WHERE pid = ? AND state IN ({placeholders})",
        (pid, *_ACTIVE_OUTBOX_STATES),
    )
    if anchor_ms is not None:
        # 上传完成后新建的任何 manual outbox 行（含已 done/discarded）都说明用户改过本地；
        # 上传前遗留的行会由 on_upload_finished 置 discarded，created_at 仍早于锚点。
        out["outbox_after_upload"] = _count(
            db,
            "SELECT COUNT(*) AS c FROM manual_sync_outbox WHERE pid = ? AND created_at > ?",
            (pid, int(anchor_ms)),
        )
    return out


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def local_rollback_reasons(
    journal: dict[str, Any],
    project: dict[str, Any] | None,
    *,
    anchor_ms: int | None,
    now_ms: int,
    window_ms: int,
    signals: dict[str, Any],
) -> tuple[list[str], dict[str, Any]]:
    """本地准入判定的机器可读 reasons + 诊断细节。

    reasons 里的字符串会原样出现在 ``rollback-availability`` 响应里，并在
    ``manager.rollback`` 里映射成 409 业务码（本地策略拒绝，不打服务端）。
    """
    reasons: list[str] = []
    state = str(journal.get("state") or "")
    server = journal.get("server") or {}
    server_project = str(server.get("project_id") or "")
    if not server_project:
        reasons.append("UPLOAD_NOT_BOUND")
    if state != _STATE_SUCCEEDED:
        reasons.append("ROLLBACK_NOT_SUCCEEDED")
    if project is None:
        reasons.append("PROJECT_MISSING")
    else:
        mode = str(project["mode"] or "")
        sid = str(project["sid"] or "")
        if mode != "mirrored" or not sid or sid != server_project:
            reasons.append("PROJECT_NOT_MIRRORED")
        if int(project["dirty"] or 0):
            reasons.append("LOCAL_MODIFIED")
    if anchor_ms is None:
        if state == _STATE_SUCCEEDED:
            reasons.append("ROLLBACK_ANCHOR_UNKNOWN")
    elif now_ms >= anchor_ms + max(0, int(window_ms)):
        reasons.append("ROLLBACK_WINDOW_EXPIRED")
    if int(signals.get("outbox_pending") or 0) > 0:
        reasons.append("LOCAL_SYNC_PENDING")
    if (
        int(signals.get("dirty_files") or 0)
        or int(signals.get("dirty_sources") or 0)
        or int(signals.get("dirty_translations") or 0)
    ) and "LOCAL_MODIFIED" not in reasons:
        reasons.append("LOCAL_MODIFIED")
    if (
        int(signals.get("outbox_after_upload") or 0) > 0
        and "LOCAL_MODIFIED" not in reasons
        and "LOCAL_SYNC_PENDING" not in reasons
    ):
        reasons.append("LOCAL_CHANGED_AFTER_UPLOAD")
    details = {
        "state": state or None,
        "server_project": server_project or None,
        "anchor_ms": anchor_ms,
        "window_ms": int(window_ms),
        "deadline": anchor_ms + int(window_ms) if anchor_ms is not None else None,
        "signals": dict(signals),
    }
    return _dedupe(reasons), details


def server_error_info(exc: Any) -> dict[str, Any]:
    """把 ``ServerError`` 归一成可透传的字段（原 HTTP 状态 / 业务码 / message / blockers / hint）。"""
    body = getattr(exc, "body", None)
    body = body if isinstance(body, dict) else {}
    raw_message = body.get("message")
    if isinstance(raw_message, str) and raw_message.strip():
        message = raw_message
    elif raw_message:
        message = str(raw_message)
    else:
        message = str(exc)
    blockers = body.get("blockers")
    hint = body.get("hint")
    return {
        "status": int(getattr(exc, "status_code", 0) or 0),
        "code": getattr(exc, "code", None),
        "message": message,
        "blockers": list(blockers) if isinstance(blockers, list) else [],
        "hint": hint if isinstance(hint, str) else None,
        "error": body.get("error") if isinstance(body.get("error"), str) else None,
    }
