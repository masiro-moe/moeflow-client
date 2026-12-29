"""上传会话管理：建会话 / 后台跑 / 查进度 / 回滚。

分工：本类只管"生命周期与线程"，真正搬数据的是 `orchestrator.UploadOrchestrator`。
一个项目同时最多一个上传线程（`start` 幂等：已经在跑就直接返回，不重复起）。

为什么用线程而不是 asyncio 任务：传输层是**同步** `httpx.Client`（上传要流式分块、
要在测试里注入 `MockTransport`），放线程里跑既不会卡住 FastAPI 事件循环，也避免了
"async 里套 sync HTTP" 的老问题。
"""

from __future__ import annotations

import logging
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
from .server import ServerClient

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
    ):
        self.db = db
        self.storage = storage
        self.server = server
        self.store = jr.JournalStore(data_dir)
        self.transport = transport
        self._now = now_fn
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
    # 回滚
    # ------------------------------------------------------------------
    def rollback(self, upid: str, *, dry_run: bool = True, acknowledge_exported: bool = False) -> dict[str, Any]:
        journal = self._require(upid)
        if journal.get("state") == jr.STATE_ROLLED_BACK:
            return {"dry_run": dry_run, "already": True, "journal": journal}
        if self._is_running(upid):
            raise ApiError(409, "UPLOAD_RUNNING", "上传正在进行中；请等它结束或失败后再回滚", upid=upid)
        if not journal.get("server", {}).get("project_id"):
            raise ApiError(
                409,
                "UPLOAD_NOT_BOUND",
                "这个上传会话还没有在服务端建出项目（建会话阶段就失败了），没有可回滚的东西",
                upid=upid,
            )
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
        finally:
            client.close()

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
