"""上传会话管理：建会话 / 后台跑 / 查进度 / 回滚。

分工：本类只管"生命周期与线程"，真正搬数据的是 `orchestrator.UploadOrchestrator`。
一个项目同时最多一个上传线程（`start` 幂等：已经在跑就直接返回，不重复起）。

为什么用线程而不是 asyncio 任务：传输层是**同步** `httpx.Client`（上传要流式分块、
要在测试里注入 `MockTransport`），放线程里跑既不会卡住 FastAPI 事件循环，也避免了
"async 里套 sync HTTP" 的老问题。
"""

from __future__ import annotations

import logging
import math
import threading
from typing import Any, Callable

import httpx

from ..config import ServerConfig
from ..db import Database, now_ms
from ..errors import ApiError
from ..ids import PREFIX_UPLOAD, new_id
from ..storage import StorageManager
from . import journal as jr
from .orchestrator import UPID_META_KEY, UploadLimitBlocked, UploadOrchestrator
from .rollback_gate import (
    local_change_signals,
    local_rollback_reasons,
    resolve_completion_anchor,
    resolve_fresh_window_ms,
    server_error_info,
)
from .server import ServerClient, ServerError

__all__ = ["UploadManager", "DESTINATION_KEYS"]

logger = logging.getLogger("moeflow_client.upload")

DESTINATION_KEYS = (
    "team_id",
    "project_set_id",
    "name",
    "intro",
    "source_language",
    "target_languages",
)


class UploadManager:
    def __init__(
        self,
        *,
        db: Database,
        storage: StorageManager,
        data_dir: str,
        server: ServerConfig,
        transport: httpx.BaseTransport | None = None,
        now_fn: Callable[[], int] = now_ms,
        rollback_fresh_window_ms: int | None = None,
    ):
        self.db = db
        self.storage = storage
        self.server = server
        self.store = jr.JournalStore(data_dir)
        self.transport = transport
        self._now = now_fn
        #: R32：上传成功后多久内允许回滚（默认 10 分钟；环境变量/构造参数可调）
        self.rollback_fresh_window_ms = resolve_fresh_window_ms(rollback_fresh_window_ms)
        self._lock = threading.RLock()
        self._runners: dict[str, threading.Thread] = {}
        #: task-291：手动修改即时上推管理器（由 app.py 注入；None = 旧用法/测试）
        self.manual_sync: Any = None

    # ------------------------------------------------------------------
    # 公共查询
    # ------------------------------------------------------------------
    def status(self, upid: str) -> dict[str, Any]:
        journal = self._require(upid)
        return {"journal": journal, "running": self._is_running(upid)}

    def project_journal(self, pid: str) -> dict[str, Any] | None:
        journal = self.store.load(pid)
        if journal is None:
            return None
        return {"journal": journal, "running": self._is_running(str(journal["upid"]))}

    def list_sessions(self) -> list[dict[str, Any]]:
        return [
            {"journal": journal, "running": self._is_running(str(journal["upid"]))}
            for journal in self.store.list_all()
        ]

    # ------------------------------------------------------------------
    # 建会话（幂等：已有未回滚的会话 → 原样返回，不新建 upid）
    # ------------------------------------------------------------------
    def create(self, pid: str, dest: dict[str, Any]) -> dict[str, Any]:
        project = self.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
        if project is None:
            raise ApiError(404, "PROJECT_NOT_FOUND", f"本地项目不存在: {pid}", pid=pid)
        if project["mode"] == "mirrored" and project["sid"]:
            raise ApiError(
                409,
                "PROJECT_ALREADY_MIRRORED",
                "该项目已上传并绑定服务端（mode=mirrored）；重复上传请先在服务端回滚或换项目",
                pid=pid,
                server_project_id=project["sid"],
            )
        self._require_server()

        existing = self.store.load(pid)
        if existing is not None and existing.get("state") != jr.STATE_ROLLED_BACK:
            # 幂等：同一个项目重复 POST 不建第二个会话/第二个 upid
            if existing.get("state") == jr.STATE_DRAFT:
                self._merge_destination(existing, dest)
                self.store.save(existing, now_ms=self._now())
            return existing

        upid = self.db.get_meta(UPID_META_KEY.format(pid)) or new_id(PREFIX_UPLOAD)
        self.db.set_meta(UPID_META_KEY.format(pid), upid)
        destination = self._destination_from(project, dest)
        journal = jr.new_journal(upid=upid, pid=pid, dest=destination, now_ms=self._now())
        self._seed_files(journal, pid)
        self.store.save(journal, now_ms=self._now())
        return journal

    # ------------------------------------------------------------------
    # 启动 / 续跑
    # ------------------------------------------------------------------
    def start(self, upid: str) -> dict[str, Any]:
        journal = self._require(upid)
        state = journal.get("state")
        if state == jr.STATE_ROLLED_BACK:
            raise ApiError(
                409,
                "UPLOAD_ROLLED_BACK",
                "该上传会话已回滚；服务端 upid 一次性，请重新建上传会话",
                upid=upid,
            )
        if state == jr.STATE_SUCCEEDED:
            return {"journal": journal, "running": False, "already_succeeded": True}
        if self._is_running(upid):
            return {"journal": journal, "running": True, "already_running": True}
        # 登录态 / 服务器地址在启动线程前先判：没登录时直接 401，而不是后台 401 落失败日志
        self._require_server()

        with self._lock:
            if self._is_running(upid):  # 双检
                return {"journal": journal, "running": True, "already_running": True}
            thread = threading.Thread(
                target=self._run_thread,
                args=(upid,),
                name=f"moeflow-upload-{upid[-8:]}",
                daemon=True,
            )
            self._runners[upid] = thread
            thread.start()
        return {"journal": journal, "running": True, "already_running": False}

    def _run_thread(self, upid: str) -> None:
        client: ServerClient | None = None
        try:
            journal = self.store.find_by_upid(upid)
            if journal is None:  # pragma: no cover - 启动前刚查过
                raise RuntimeError(f"上传会话不存在: {upid}")
            client = self._make_client()
            orchestrator = UploadOrchestrator(
                db=self.db,
                storage=self.storage,
                client=client,
                save=jr.save_hook(self.store, self._now),
                now_fn=self._now,
            )
            orchestrator.manual_sync = self.manual_sync
            orchestrator.run(journal)
        except UploadLimitBlocked as exc:
            # 预检超限是「预期内的业务拒绝」：日志已由编排器写成 failed + UPLOAD_LIMIT_BLOCKED
            logger.info("上传预检未通过（未建壳、未传输）upid=%s: %s", upid, exc)
        except Exception as exc:  # noqa: BLE001 - 线程边界：日志已由编排器落盘，这里只记录
            logger.exception("上传线程结束（失败）upid=%s", upid)
            # 兜底：异常若发生在编排器之外（例如建客户端就失败），日志可能还停在 running，
            # 这里补一个 failed，免得前端把"线程已死"误读成"还在跑"。
            try:
                current = self.store.find_by_upid(upid)
                if current is not None and current.get("state") == jr.STATE_RUNNING:
                    current["state"] = jr.STATE_FAILED
                    current["last_error"] = {
                        "status": 0,
                        "code": type(exc).__name__,
                        "message": str(exc),
                        "retryable": True,
                    }
                    self.store.save(current, now_ms=self._now())
            except Exception:  # pragma: no cover - 兜底失败不能掩盖原始异常
                logger.exception("兜底写入 failed 状态失败 upid=%s", upid)
        finally:
            if client is not None:
                client.close()
            with self._lock:
                self._runners.pop(upid, None)

    # ------------------------------------------------------------------
    # 回滚（R32：仅上传成功后短窗口 + 本地无改动；服务端准入由 dry-run 判定）
    # ------------------------------------------------------------------
    def rollback(self, upid: str, *, dry_run: bool = True, acknowledge_exported: bool = False) -> dict[str, Any]:
        journal = self._require(upid)
        # 本地策略闸（状态 / 10 分钟窗口 / 本地改动）：不通过就不打服务端。
        # 服务端 24h 窗口 / 内容 guard / 权限留给 orchestrator.rollback 的 dry-run 判定，
        # 这样 4xx 能保留服务端原状态与业务码（见下方 except ServerError）。
        self._ensure_rollback_allowed(journal, now=self._now())
        self._require_server()
        client = self._make_client()
        try:
            orchestrator = UploadOrchestrator(
                db=self.db,
                storage=self.storage,
                client=client,
                save=jr.save_hook(self.store, self._now),
                now_fn=self._now,
            )
            orchestrator.manual_sync = self.manual_sync
            return orchestrator.rollback(
                journal, dry_run=dry_run, acknowledge_exported=acknowledge_exported
            )
        except ServerError as exc:
            # P2：服务端拒绝（409/403/400…）原样透传状态 / 业务码 / message / blockers / hint，
            # 不能变成 FastAPI 的未处理异常（本地 500），更不能误判成功。
            raise self._rollback_api_error(exc, upid=upid) from exc
        except RuntimeError as exc:
            # dry-run 响应缺 plan_hash/confirm_token 等形状异常 → 502（不是 500，也不是成功）
            raise ApiError(
                502,
                "ROLLBACK_RESPONSE_INVALID",
                f"服务端回滚响应异常：{exc}",
                upid=upid,
            ) from exc
        finally:
            client.close()

    def rollback_availability(self, upid: str) -> dict[str, Any]:
        """`GET /local/v1/upload/sessions/<upid>/rollback-availability`。

        返回 `{available, reasons, blockers, expires_in, deadline, ...}`：
        - 本地策略（状态 / 10 分钟窗口 / 本地改动）先在本地判定，不通过不访问服务端；
        - 通过后用 `GET /v1/import/sessions/<sid>` 的 `rollback.allowed/reasons/expires_in`
          与 `POST /v1/projects/<pid>/import:rollback {dry_run:true}` 做最终判定；
        - dry-run 返回 `already` / `blockers` 非空 / 4xx → `available=false`，按钮隐藏；
        - `expires_in` / `deadline` 是本地 10 分钟窗口与服务端窗口的较小值。
        - 本接口本身失败（网络等）也应让前端隐藏按钮；这里返回 200 + available=false。
        """
        journal = self._require(upid)
        now = self._now()
        pid = str(journal["pid"])
        project = self._project_row(pid)
        running = self._is_running(upid)
        _, anchor_source = resolve_completion_anchor(
            journal, project_updated_at=(project or {}).get("updated_at")
        )
        anchor = self._ensure_completion_anchor(journal, project, now=now)
        signals = local_change_signals(self.db, pid, anchor)
        reasons, details = local_rollback_reasons(
            journal,
            project,
            anchor_ms=anchor,
            now_ms=now,
            window_ms=self.rollback_fresh_window_ms,
            signals=signals,
        )
        if running:
            reasons.insert(0, "UPLOAD_RUNNING")
            reasons = self._dedupe_reasons(reasons)
        window_minutes = round(self.rollback_fresh_window_ms / 60_000.0, 2)
        result: dict[str, Any] = {
            "available": False,
            "reasons": reasons,
            "blockers": [],
            "expires_in": 0,
            "deadline": None,
            "window_minutes": window_minutes,
            "completed_at": anchor,
            "anchor_source": anchor_source,
            "local": {
                **signals,
                "project_dirty": bool(project is not None and int(project["dirty"] or 0)),
                "window_deadline": details.get("deadline"),
            },
            "server": None,
            "checked_at": now,
        }
        if reasons:
            return result
        if not self.server.configured:
            result["reasons"] = ["SERVER_NOT_CONFIGURED"]
            return result
        if not self.server.token:
            result["reasons"] = ["LOGIN_REQUIRED"]
            return result

        info, server_reasons, blockers, server_error = self._inspect_server_rollback(journal)
        result["server"] = info
        if blockers:
            result["blockers"] = blockers
        if server_error:
            result["server_error"] = server_error
        reasons = list(server_reasons)

        local_deadline = int(anchor) + self.rollback_fresh_window_ms if anchor is not None else now
        deadline = local_deadline
        server_expires = info.get("expires_in")
        if isinstance(server_expires, (int, float)) and not isinstance(server_expires, bool) and server_expires > 0:
            deadline = min(deadline, now + int(server_expires) * 1000)
        remaining_ms = deadline - now
        if remaining_ms <= 0 and not reasons:
            reasons.append("ROLLBACK_WINDOW_EXPIRED")
        result["reasons"] = self._dedupe_reasons(reasons)
        if not reasons and remaining_ms > 0:
            result["available"] = True
            result["deadline"] = int(deadline)
            result["expires_in"] = math.ceil(remaining_ms / 1000.0)
        return result

    def _inspect_server_rollback(
        self, journal: dict[str, Any]
    ) -> tuple[dict[str, Any], list[str], list[Any], dict[str, Any] | None]:
        """查服务端会话准入 + dry-run；返回 (session_info, reasons, blockers, server_error)。"""
        server = journal.get("server") or {}
        session_id = str(server.get("session_id") or "")
        project_id = str(server.get("project_id") or "")
        info: dict[str, Any] = {
            "session_id": session_id,
            "project_id": project_id,
            "state": None,
            "allowed": None,
            "reasons": [],
            "expires_in": None,
            "window_hours": None,
        }
        reasons: list[str] = []
        blockers: list[Any] = []
        error: dict[str, Any] | None = None
        if not session_id:
            return info, ["SERVER_SESSION_MISSING"], blockers, error
        client = self._make_client()
        try:
            try:
                payload = client.get_session(session_id)
            except ServerError as exc:
                error = server_error_info(exc)
                blockers = list(error.get("blockers") or [])
                status = int(error.get("status") or 0)
                if status == 404 or error.get("code") == 10301:
                    reasons.append("SERVER_SESSION_NOT_FOUND")
                elif status == 401:
                    reasons.append("LOGIN_REQUIRED")
                elif status == 0:
                    reasons.append("SERVER_UNREACHABLE")
                elif status == 403:
                    reasons.append("SERVER_ROLLBACK_FORBIDDEN")
                else:
                    reasons.append("SERVER_CHECK_FAILED")
                return info, reasons, blockers, error

            session = (
                payload.get("session")
                if isinstance(payload, dict) and isinstance(payload.get("session"), dict)
                else payload
            )
            if not isinstance(session, dict):
                return (
                    info,
                    ["SERVER_CHECK_FAILED"],
                    blockers,
                    {
                        "status": 200,
                        "code": "UNEXPECTED_SHAPE",
                        "message": "导入会话详情返回形状无法识别",
                        "blockers": [],
                        "hint": None,
                        "error": None,
                    },
                )
            rollback = session.get("rollback") if isinstance(session.get("rollback"), dict) else {}
            info["state"] = session.get("state")
            info["allowed"] = bool(rollback.get("allowed"))
            info["reasons"] = [str(item) for item in (rollback.get("reasons") or [])]
            expires = rollback.get("expires_in")
            if isinstance(expires, (int, float)) and not isinstance(expires, bool):
                info["expires_in"] = int(expires)
            info["window_hours"] = rollback.get("window_hours")
            if not info["allowed"]:
                reasons.append("SERVER_ROLLBACK_NOT_ALLOWED")
            elif info["expires_in"] is not None and info["expires_in"] <= 0:
                reasons.append("SERVER_ROLLBACK_WINDOW_EXPIRED")
            session_project = session.get("project_id")
            if session_project and str(session_project) != project_id:
                reasons.append("SERVER_PROJECT_MISMATCH")
            if reasons:
                return info, reasons, blockers, error

            try:
                # dry-run 用 acknowledge_exported=false：任何 blocker（含「已有成功导出」）都隐藏按钮。
                plan = client.rollback_project(
                    project_id, dry_run=True, acknowledge_exported=False
                )
            except ServerError as exc:
                error = server_error_info(exc)
                blockers = list(error.get("blockers") or [])
                status = int(error.get("status") or 0)
                if status == 409 and blockers:
                    reasons.append("SERVER_ROLLBACK_BLOCKED")
                elif status == 403:
                    reasons.append("SERVER_ROLLBACK_FORBIDDEN")
                elif status == 404:
                    reasons.append("SERVER_SESSION_NOT_FOUND")
                elif status == 401:
                    reasons.append("LOGIN_REQUIRED")
                elif status == 0:
                    reasons.append("SERVER_UNREACHABLE")
                elif status == 400:
                    reasons.append("SERVER_ROLLBACK_REJECTED")
                else:
                    reasons.append("SERVER_CHECK_FAILED")
                return info, reasons, blockers, error

            if not isinstance(plan, dict):
                reasons.append("SERVER_CHECK_FAILED")
                return info, reasons, blockers, error
            plan_project = plan.get("project_id")
            if plan_project and str(plan_project) != project_id:
                reasons.append("SERVER_PROJECT_MISMATCH")
            plan_blockers = plan.get("blockers")
            if isinstance(plan_blockers, list) and plan_blockers:
                blockers = list(plan_blockers)
                reasons.append("SERVER_ROLLBACK_BLOCKED")
            if plan.get("already"):
                reasons.append("SERVER_ALREADY_ROLLED_BACK")
            return info, self._dedupe_reasons(reasons), blockers, error
        finally:
            client.close()

    @staticmethod
    def _dedupe_reasons(items: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for item in items:
            if item not in seen:
                seen.add(item)
                out.append(item)
        return out

    def _project_row(self, pid: str) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT pid, mode, sid, dirty, updated_at FROM project WHERE pid = ?", (pid,)
        )
        return dict(row) if row is not None else None

    def _ensure_completion_anchor(
        self, journal: dict[str, Any], project: dict[str, Any] | None, *, now: int
    ) -> int | None:
        """惰性写入并持久化上传完成锚点（旧日志兜底；dry-run 刷新 journal 后仍不漂移）。"""
        anchor, _source = resolve_completion_anchor(
            journal, project_updated_at=(project or {}).get("updated_at")
        )
        if anchor is None:
            return None
        if journal.get("completed_at") != anchor:
            journal["completed_at"] = anchor
            self.store.save(journal, now_ms=now)
        return anchor

    def _ensure_rollback_allowed(self, journal: dict[str, Any], *, now: int) -> None:
        """本地回滚闸（防绕过）：不通过抛 409 业务码；通过后由 orchestrator 调服务端 dry-run。"""
        pid = str(journal["pid"])
        upid = str(journal["upid"])
        project = self._project_row(pid)
        anchor = self._ensure_completion_anchor(journal, project, now=now)
        signals = local_change_signals(self.db, pid, anchor)
        reasons, details = local_rollback_reasons(
            journal,
            project,
            anchor_ms=anchor,
            now_ms=now,
            window_ms=self.rollback_fresh_window_ms,
            signals=signals,
        )
        if self._is_running(upid):
            reasons.insert(0, "UPLOAD_RUNNING")
        reasons = self._dedupe_reasons(reasons)
        if not reasons:
            return
        reason_set = set(reasons)
        window_minutes = self.rollback_fresh_window_ms / 60_000.0
        if "UPLOAD_RUNNING" in reason_set:
            raise ApiError(409, "UPLOAD_RUNNING", "上传正在进行中；请等它结束或失败后再回滚", upid=upid)
        if "UPLOAD_NOT_BOUND" in reason_set:
            raise ApiError(
                409,
                "UPLOAD_NOT_BOUND",
                "这个上传会话还没有在服务端建出项目（建会话阶段就失败了），没有可回滚的东西",
                upid=upid,
            )
        if "ROLLBACK_NOT_SUCCEEDED" in reason_set:
            state = str(journal.get("state") or "")
            if state == jr.STATE_ROLLED_BACK:
                raise ApiError(
                    409,
                    "ROLLBACK_ALREADY_DONE",
                    "该上传会话已回滚，无需重复回滚；服务端 upid 一次性，请重新上传",
                    upid=upid,
                    state=state,
                )
            raise ApiError(
                409,
                "ROLLBACK_NOT_SUCCEEDED",
                f"只有刚上传成功且仍在回滚窗口内的会话可以回滚（当前状态：{state or 'unknown'}）",
                upid=upid,
                state=state,
            )
        if "ROLLBACK_WINDOW_EXPIRED" in reason_set:
            raise ApiError(
                409,
                "ROLLBACK_WINDOW_EXPIRED",
                f"已超过可回滚时间窗（上传完成后 {window_minutes:g} 分钟内可回滚），服务端项目不再从此处撤销",
                upid=upid,
                window_minutes=window_minutes,
                completed_at=anchor,
                deadline=details.get("deadline"),
            )
        if reason_set & {"LOCAL_SYNC_PENDING", "LOCAL_MODIFIED", "LOCAL_CHANGED_AFTER_UPLOAD"}:
            raise ApiError(
                409,
                "ROLLBACK_LOCAL_CHANGED",
                "上传后本地已有修改或有待同步改动，不能再回滚整包；请先确认本地数据，或到网页端处理",
                upid=upid,
                reasons=reasons,
                signals=signals,
            )
        if "PROJECT_MISSING" in reason_set:
            raise ApiError(409, "ROLLBACK_PROJECT_MISSING", "本地项目已不存在，无法回滚服务端项目", upid=upid)
        if "PROJECT_NOT_MIRRORED" in reason_set:
            raise ApiError(
                409,
                "ROLLBACK_NOT_BOUND",
                "本地项目当前不是已上传绑定状态，不能回滚服务端项目",
                upid=upid,
            )
        if "ROLLBACK_ANCHOR_UNKNOWN" in reason_set:
            raise ApiError(
                409,
                "ROLLBACK_WINDOW_UNKNOWN",
                "无法确定上传完成时间（缺少完成锚点），为了安全不提供回滚；请重新上传",
                upid=upid,
            )
        raise ApiError(409, "ROLLBACK_NOT_AVAILABLE", "当前不满足回滚条件", upid=upid, reasons=reasons)

    @staticmethod
    def _rollback_api_error(exc: ServerError, *, upid: str | None = None) -> ApiError:
        """ServerError → 本地 ApiError：保留 4xx 状态 / 业务码 / message / blockers / hint。"""
        info = server_error_info(exc)
        status = int(info["status"] or 0)
        code = info.get("code")
        if code in (None, ""):
            code = "ROLLBACK_SERVER_ERROR"
        extra: dict[str, Any] = {
            "upid": upid,
            "upstream_status": status,
            "upstream_code": info.get("code"),
            "blockers": list(info.get("blockers") or []),
            "hint": info.get("hint"),
            "server_error": info,
        }
        if 400 <= status < 500:
            if status == 401:
                extra["online"] = True
            return ApiError(status, code, str(info["message"]), **extra)
        if status == 0:
            return ApiError(
                502,
                "ROLLBACK_SERVER_UNREACHABLE",
                str(info["message"]) or "无法连接服务器，请检查服务器地址与网络后重试",
                **extra,
            )
        return ApiError(502, "ROLLBACK_SERVER_ERROR", str(info["message"]), **extra)

    # ------------------------------------------------------------------
    # 预检（只读；不建 journal、不建服务端项目）
    # ------------------------------------------------------------------
    def preflight(self, pid: str, dest: dict[str, Any] | None = None) -> dict[str, Any]:
        """按服务端生效策略预检（`POST /local/v1/upload/precheck`）。

        有既有会话时用它的文件状态（`done` 的不算 adding）与已绑定 server project
        的 `upload-policy`（已上传页数/体积）；纯预检不落盘、不改 journal。
        """
        project = self.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
        if project is None:
            raise ApiError(404, "PROJECT_NOT_FOUND", f"本地项目不存在: {pid}", pid=pid)
        self._require_server()
        existing = self.store.load(pid)
        client = self._make_client()
        try:
            orchestrator = UploadOrchestrator(
                db=self.db,
                storage=self.storage,
                client=client,
                save=lambda _journal: None,
                now_fn=self._now,
            )
            try:
                return orchestrator.preflight(pid, dest, existing_journal=existing)
            except ServerError as exc:
                if exc.status_code == 401:
                    raise ApiError(
                        401,
                        "LOGIN_REQUIRED",
                        "登录已失效，请重新登录后再预检",
                        online=True,
                        upstream_status=401,
                    ) from exc
                if exc.status_code == 0:
                    raise ApiError(
                        502,
                        "SERVER_UNREACHABLE",
                        "无法连接服务器，请检查服务器地址与网络后重试",
                        online=False,
                    ) from exc
                raise ApiError(
                    502,
                    "UPLOAD_PRECHECK_FAILED",
                    f"读取服务端上传策略失败：{exc}",
                    upstream_status=exc.status_code,
                ) from exc
        finally:
            client.close()

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _require(self, upid: str) -> dict[str, Any]:
        journal = self.store.find_by_upid(upid)
        if journal is None:
            raise ApiError(404, "UPLOAD_SESSION_NOT_FOUND", f"上传会话不存在: {upid}", upid=upid)
        return journal

    def _require_server(self) -> None:
        if not self.server.configured:
            raise ApiError(
                501,
                "PROXY_OFFLINE",
                "尚未配置线上服务器；配置 config.toml 的 [server].url 或环境变量 MOEFLOW_SERVER_URL 后再上传",
                online=False,
            )
        if not self.server.token:
            raise ApiError(
                401,
                "LOGIN_REQUIRED",
                "尚未登录服务器账号；请先在「上传与同步」里登录后再上传",
                online=True,
            )

    def _make_client(self) -> ServerClient:
        return ServerClient(self.server, transport=self.transport)

    def _is_running(self, upid: str) -> bool:
        with self._lock:
            thread = self._runners.get(upid)
            return bool(thread is not None and thread.is_alive())

    def _destination_from(self, project, dest: dict[str, Any]) -> dict[str, Any]:
        destination = {key: dest.get(key) for key in DESTINATION_KEYS}
        destination["name"] = (destination.get("name") or project["name"]).strip()
        destination["intro"] = destination.get("intro") or (project["intro"] or "")
        destination["source_language"] = destination.get("source_language") or project["source_language"]
        target_languages = destination.get("target_languages")
        if not target_languages:
            import json  # noqa: PLC0415 - 仅此处需要

            try:
                parsed = json.loads(project["target_languages_json"] or "[]")
            except json.JSONDecodeError:  # pragma: no cover
                parsed = []
            target_languages = [str(x) for x in parsed] if isinstance(parsed, list) else []
        destination["target_languages"] = list(target_languages)
        return destination

    def _merge_destination(self, journal: dict[str, Any], dest: dict[str, Any]) -> None:
        for key in DESTINATION_KEYS:
            value = dest.get(key)
            if value not in (None, "", []):
                journal["dest"][key] = value

    def _seed_files(self, journal: dict[str, Any], pid: str) -> None:
        rows = self.db.query_all(
            "SELECT f.fid, f.name, io.bytes FROM file f LEFT JOIN image_object io ON io.sha256 = f.sha256 "
            "WHERE f.pid = ? AND f.type = 2 ORDER BY COALESCE(f.page_rank, 2147483647), f.sort_name, f.name",
            (pid,),
        )
        journal["file_order"] = [row["fid"] for row in rows]
        for row in rows:
            journal["files"][row["fid"]] = {
                "name": row["name"],
                "state": "pending",
                "bytes": int(row["bytes"] or 0),
            }
        journal["progress"] = {
            "files_total": len(rows),
            "files_done": 0,
            "bytes_total": sum(int(row["bytes"] or 0) for row in rows),
            "bytes_done": 0,
            "percent": 0.0,
        }
