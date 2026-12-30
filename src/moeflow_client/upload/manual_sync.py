"""手动修改后即时上推（task-291）——「绑定后只对人工手动改动」的增量同步。

## 背景 / 现状（实现前调研）

* **项目绑定**：上传（`orchestrator._stage_session` / `_bind_server_project`）把服务端项目 id
  写进 `project.sid`；`finish` 写 `project.mode='mirrored'`、`dirty=0`；绑定明细（团队 / 项目集 /
  session_id / target 映射）在 `upload_journal.json` 的 `dest` / `server`（`project_id`、
  `session_id`、`sealed`、`target_ids`）；`rollback` 解绑（`sid=NULL, mode='local_only'`）。
* **镜像后的手动改动此前没有任何上行**：`ClientServer.tsx` 头部写明「不做（阶段 2）：下行 pull /
  双向同步 / 冲突合并」。本地编辑只改 SQLite 并置 `dirty=1`（`v1compat._touch_conn` 等），
  没有任何推送。自动化（`api/automation.py::AutomationManager`、批量字体识别等）**直接写 DB**，
  不走人工编辑端点 → 不会打上「手动」标记。
* 本模块 = **outbox（SQLite `manual_sync_outbox` 表，add-only / 不改 user_version）+ 去抖 +
  串行单线程 worker + 失败退避重试 + 状态查询**。

## 只针对手动改动

人工编辑端点（`v1compat.py` / `boxes.py` / `translations.py` / `typeset_fonts.py` /
`local_fonts.py` 的单条编辑）成功写入后调用 `enqueue_manual(...)`。`enqueue_manual` 只在
「当前请求**不是**自动化/批量来源」时入队（`manual_source` 上下文/请求头/批量路径排除）。
自动化批量写（`POST /local/v1/automation/runs` 及其后台线程、`/detect/apply`、批量字体识别、
ebook 导入等）**不触发**逐条推送。

## 推什么（只推「手动改过的那个资源」）

| outbox kind | 服务端 endpoint（都不带 X-MoeFlow-Import；seal 后也可写） |
|---|---|
| `source` | `PUT /v1/sources/<server source id>`：`content/x/y/position_type/vertices`（本地有值才带） |
| `translation` | `POST /v1/sources/<server source id>/translations`：`{content, target_id}`（空内容=删除） |
| `proofread` | `PUT /v1/translations/<server translation id>`：`proofread_content`/`selected` 等（有 sid 才推；否则退化为 POST 新译文） |
| `typeset` | `PUT /v1/projects/<sid>/typeset-fonts` 单条 upsert（`target_id` 来自 target 映射；全默认空 choice=删行） |
| `project` | `PUT /v1/projects/<sid>`：`name/intro/source_language` |
| `target` | `POST /v1/projects/<sid>/targets`：`{language}` |
| `font` | `PUT /v1/teams/<tid>/fonts/<fid>`：改元信息；`taxonomy=5` 联动 `script_scope` 由服务端同规则处理 |
| `files` | task-69：绑定项目图片增删/替换的增量同步（`file_sync.py` 算预检/差异；**先删旧页再传新页**，超限只标 needs_attention 不动远端） |

**不推**（明确边界）：删除（`DELETE source/translation/file/…` 会破坏服务端引用/已有译文）、
章节/合并包/自定义导出、字体文件夹、OCR/字体识别批量结果、自动化结果、ebook 导入。这些
仍然只在「重新上传」时按 orchestrator 处理或在网页端手动操作。

## 幂等 / 顺序 / 重试

* outbox 行有 `id`（自增）、`pid`、`kind`、`ref`（资源本地 id / 自然键）、`payload_json`
  （**请求那一刻的快照**：只含该资源）、`state`（pending/inflight/done）、`attempts`、
  `next_retry_at`、`last_error`、`created_at`/`updated_at`/`sent_at`。
* 入队时对**同 (pid, kind, ref)** 的 pending 行**合并（覆盖 payload）**并重置退避 → 去抖：
  连续编辑同一译文只推最后一次。
* 单线程 worker 串行 FIFO（按 id）取到期 pending 行；`state=inflight` 防止同一条重复取；
  发送前核对 `project.mode == 'mirrored'` 且 `sid` 非空（回滚/解绑后自动丢弃该项目的 pending 行）。
* 成功 → `state=done`（保留近 200 行历史）。失败 → `attempts+1`；`retryable`（5xx/429/超时/网络）
  → `next_retry_at = now + backoff(attempts)`（2/5/15/30/60/120s 封顶 120s），`last_error` 记录；
  `4xx`（非 408/429：业务拒绝：权限/校验）→ `state=needs_attention`（不无限重试，UI 可见），
  用户可 `:retry` 手工重推或继续编辑触发新快照。
* 每条推送前按本地当前状态重读（`ref`）；本地已删除的资源 → 直接丢弃该 outbox 行（`done/skipped`）。
* 成功的翻译 POST 回填 `translation.sid`（若服务端返回 id）→ 之后 proofread 可走 PUT。

## 绑定状态（`GET /local/v1/upload/projects/{pid}/binding` & `GET /local/v1/upload/bindings`）

返回该项目的：`mode`、`bound: bool`、`server_project_id`（= `project.sid`）、`team_id`、
`project_set_id`、`session_id`、`sealed`、`targets: [{language, target_id}]`、`upid`、`journal_state`；
`sync`: `{state: idle|pending|syncing|failed|needs_attention|unbound, pending, inflight, done_total,
failed, next_retry_at, last_success_at, last_error}`。
"""

from __future__ import annotations

import datetime
import json
import logging
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from ..db import Database, now_ms
from ..upload.journal import JournalStore
from ..upload.server import ServerClient, ServerError

__all__ = ["ManualSyncManager", "manual_source"]

logger = logging.getLogger("moeflow_client.manual_sync")

#: 去抖：入队后 worker 至少等这么久再发（同一条的多次编辑会在窗口内合并）
DEBOUNCE_MS = 350
#: 失败退避（秒）；超过最后一个按封顶值
RETRY_BACKOFF_S = (1.0, 3.0, 8.0, 20.0, 60.0, 120.0)
#: 保留的已发送历史行数（每项目）
KEEP_DONE_ROWS = 300
#: 单次轮询最大批量
BATCH_SIZE = 50

TABLE_DDL = """
CREATE TABLE IF NOT EXISTS manual_sync_outbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    pid             TEXT NOT NULL,
    kind            TEXT NOT NULL,
    ref             TEXT NOT NULL,
    payload_json    TEXT NOT NULL DEFAULT '{}',
    state           TEXT NOT NULL DEFAULT 'pending'
                    CHECK (state IN ('pending','inflight','done','needs_attention','discarded')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    push_attempts   INTEGER NOT NULL DEFAULT 0,
    next_retry_at   INTEGER NOT NULL DEFAULT 0,
    last_error_json TEXT,
    deps_json       TEXT NOT NULL DEFAULT '[]',
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL,
    sent_at         INTEGER
);
CREATE INDEX IF NOT EXISTS idx_manual_sync_outbox_pid_state ON manual_sync_outbox(pid, state, id);
CREATE INDEX IF NOT EXISTS idx_manual_sync_outbox_due ON manual_sync_outbox(state, next_retry_at, id);
"""

#: 自动化 / 批量 / 非「人工手动」的调用来源（`manual_source` 上下文值）——入队时一律忽略
AUTOMATION_SOURCES = frozenset(
    {"automation", "detect", "font_batch", "font_recognition", "ocr", "ebook_import", "bulk", "fanjian", "auto"}
)

_thread_state = threading.local()


def current_manual_source() -> str | None:
    """当前线程正在处理的调用来源（None = 默认人工端点）。"""
    return getattr(_thread_state, "source", None)


def is_manual_source(source: str | None = None) -> bool:
    if source is None:
        source = current_manual_source()
    if not source:
        return True
    return str(source).strip().lower() not in AUTOMATION_SOURCES


@contextmanager
def manual_source(source: str | None) -> Iterator[None]:
    """标记**当前线程**后续的编辑来源（自动化/批量后台线程应设为 'automation' 等）。

    ``source=None`` → 恢复「默认（人工端点）」。
    """
    previous = getattr(_thread_state, "source", None)
    _thread_state.source = source
    try:
        yield
    finally:
        _thread_state.source = previous


def _parse_json(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _backoff_ms(attempts: int) -> int:
    index = max(0, min(int(attempts or 0) - 1, len(RETRY_BACKOFF_S) - 1))
    return int(RETRY_BACKOFF_S[index] * 1000)


class ManualSyncError(RuntimeError):
    """一条 outbox 项推送失败（内部用于 worker 决策）。"""

    def __init__(self, message: str, *, retryable: bool, status: int = 0, code: Any = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status
        self.code = code


class ManualSyncManager:
    """手动编辑即时上推：outbox + 去抖 + 单线程串行 worker。"""

    def __init__(
        self,
        *,
        db: Database,
        data_dir: str | Path,
        server: Any,
        storage: Any = None,
        transport: Any = None,
        now_fn: Callable[[], int] = now_ms,
        debounce_ms: int = DEBOUNCE_MS,
        poll_interval_s: float = 0.2,
        client_factory: Callable[[], ServerClient] | None = None,
    ):
        self.db = db
        self.data_dir = Path(data_dir)
        self.server = server
        #: task-69：图片增量同步读原图用（None 时按 data_dir 懒建 StorageManager）
        self.storage = storage
        self.transport = transport
        self._now = now_fn
        self.debounce_ms = max(0, int(debounce_ms))
        self.poll_interval_s = float(poll_interval_s)
        self._client_factory = client_factory
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._was_unbound_notice: dict[str, str] = {}
        #: task-69：既有差异对账（启动/周期）——只做本地可判定的差异，避免漏掉未经过钩子的历史更改
        self.reconcile_interval_s = 15.0
        self._last_reconcile_ms = self._now()
        self._ensure_schema()
        # 进程崩溃留下的 inflight 行 → 放回 pending（不确定发没发 → 幂等重放）
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE manual_sync_outbox SET state='pending', updated_at=? WHERE state='inflight'",
                    (self._now(),),
                )
        except Exception:  # pragma: no cover
            logger.exception("manual_sync outbox 启动恢复失败")

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def _ensure_schema(self) -> None:
        try:
            with self.db.transaction() as conn:
                conn.executescript(TABLE_DDL)
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(manual_sync_outbox)").fetchall()}
                if "push_attempts" not in cols:
                    conn.execute("ALTER TABLE manual_sync_outbox ADD COLUMN push_attempts INTEGER NOT NULL DEFAULT 0")
        except Exception:  # pragma: no cover - 极老库没有 connection 属性等
            logger.exception("manual_sync outbox 建表失败")

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            # task-69：启动即对账一次——进程启动前已存在的图片差异（如删旧页+添新页）也要入队
            try:
                self.reconcile_files()
                self._last_reconcile_ms = self._now()
            except Exception:  # noqa: BLE001 - 对账失败不阻断 worker 启动
                logger.exception("manual_sync 启动图片差异对账失败")
            self._thread = threading.Thread(target=self._loop, name="moeflow-manual-sync", daemon=True)
            self._thread.start()

    def stop(self, *, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def _make_client(self) -> ServerClient:
        if self._client_factory is not None:
            return self._client_factory()
        return ServerClient(self.server, transport=self.transport)

    # ------------------------------------------------------------------
    # 入队（人工编辑端点成功后调用；只读/失败不入队）
    # ------------------------------------------------------------------
    def enqueue(
        self,
        pid: str | None,
        kind: str,
        ref: str,
        payload: dict[str, Any],
        *,
        source: str | None = None,
    ) -> int | None:
        """入队一条手动改动；返回 outbox id（未入队返回 None）。

        条件（任一不满足 → 静默不入队，不影响编辑本身）：
        * 调用来源是人工端点（非 automation / bulk 等）—— ``source`` 显式传入时优先；
        * 项目存在且 ``mode == 'mirrored'`` 且 ``sid`` 非空（未绑定 / 已解绑 / 回滚后 不推）；
        * 服务器已配置且已登录（token 存在）—— 否则不排队垃圾（用户登录后重新编辑即可）。
        """
        if not is_manual_source(source):
            return None
        if not pid or not kind or not ref:
            return None
        try:
            row = self.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
            if row is None:
                return None
            row = dict(row)
            if self._is_readonly_online_mirror(pid):
                # 在线项目的本地只读镜像只供本地算力/字体使用；打开线上项目不能把它当成本地上传源。
                return None
            converted_enabled = str(row["mode"] or "") == "local_only" and bool(row["origin_online_pid"]) and bool(row["sync_enabled"])
            if not converted_enabled and (str(row["mode"] or "") != "mirrored" or not row["sid"]):
                return None
            if self._online_finished(pid):
                return None  # task-76：线上已完结，不再排队上行
            if not getattr(self.server, "configured", False) or not getattr(self.server, "token", None):
                return None
            payload_json = json.dumps(payload or {}, ensure_ascii=False, sort_keys=True)
            ts = self._now()
            with self._lock, self.db.transaction() as conn:
                existing = conn.execute(
                    "SELECT id FROM manual_sync_outbox WHERE pid = ? AND kind = ? AND ref = ? "
                    "AND state = 'pending' ORDER BY id LIMIT 1",
                    (pid, kind, ref),
                ).fetchone()
                if existing is not None:
                    outbox_id = int(existing["id"])
                    conn.execute(
                        "UPDATE manual_sync_outbox SET payload_json = ?, next_retry_at = ?, updated_at = ?, "
                        "attempts = 0, last_error_json = NULL WHERE id = ?",
                        (payload_json, ts + self.debounce_ms, ts, outbox_id),
                    )
                    # 同 (kind, ref) 其它 pending 行（极少见：并发插入）删掉只留一条
                    conn.execute(
                        "DELETE FROM manual_sync_outbox WHERE pid = ? AND kind = ? AND ref = ? "
                        "AND state = 'pending' AND id != ?",
                        (pid, kind, ref, outbox_id),
                    )
                else:
                    cur = conn.execute(
                        "INSERT INTO manual_sync_outbox(pid, kind, ref, payload_json, state, attempts, "
                        "next_retry_at, created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?)",
                        (pid, kind, str(ref), payload_json, ts + self.debounce_ms, ts, ts),
                    )
                    outbox_id = int(cur.lastrowid)
            self._wake.set()
            return outbox_id
        except Exception:  # noqa: BLE001 - 绝不影响本地编辑响应
            logger.exception("manual_sync 入队失败 pid=%s kind=%s ref=%s", pid, kind, ref)
            return None

    def enqueue_font(self, fiid: str, body: dict[str, Any], *, source: str | None = None) -> int | None:
        """团队字体库条目被人工修改 → 入队（按 fiid 去抖合并）。

        只有该字体在最近一次整包上传里映射到了 server font id（`journal.fonts.fonts[fiid].server_id`）
        才会入队；本地新增/未上传的字体不推（等下次整包上传）。``body`` 只含可编辑元信息字段。
        """
        if not is_manual_source(source) or not fiid or not body:
            return None
        try:
            if not getattr(self.server, "configured", False) or not getattr(self.server, "token", None):
                return None
            store = JournalStore(self.data_dir)
            journal = None
            for j in store.list_all():
                fonts = (j.get("fonts") or {}).get("fonts") or {}
                if isinstance(fonts.get(fiid), dict) and fonts[fiid].get("server_id"):
                    if journal is None or int(j.get("updated_at") or 0) > int(journal.get("updated_at") or 0):
                        journal = j
            if journal is None:
                return None
            if self._online_finished(str(journal.get("pid") or "")):
                return None  # task-76：线上已完结，不再排队字体上行
            dest = journal.get("dest") or {}
            payload = dict(body)
            payload["service_team_id"] = str(dest.get("team_id") or "")
            payload["service_project_set_id"] = str(dest.get("project_set_id") or "")
            payload["server_font_id"] = str((journal.get("fonts") or {})["fonts"][fiid]["server_id"])
            payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            ts = self._now()
            with self._lock, self.db.transaction() as conn:
                existing = conn.execute(
                    "SELECT id, payload_json FROM manual_sync_outbox WHERE kind = 'font' AND ref = ? "
                    "AND state = 'pending' ORDER BY id LIMIT 1",
                    (fiid,),
                ).fetchone()
                if existing is not None:
                    payload_json = _merge_font_payload(existing["payload_json"], payload)
                    conn.execute(
                        "UPDATE manual_sync_outbox SET payload_json = ?, next_retry_at = ?, updated_at = ?, attempts = 0, "
                        "last_error_json = NULL WHERE id = ?",
                        (payload_json, ts + self.debounce_ms, ts, int(existing["id"])),
                    )
                    return int(existing["id"])
                cur = conn.execute(
                    "INSERT INTO manual_sync_outbox(pid, kind, ref, payload_json, state, attempts, next_retry_at, "
                    "created_at, updated_at) VALUES (?, 'font', ?, ?, 'pending', 0, ?, ?, ?)",
                    (str(journal.get("pid") or ""), str(fiid), payload_json, ts + self.debounce_ms, ts, ts),
                )
                outbox_id = int(cur.lastrowid)
            self._wake.set()
            return outbox_id
        except Exception:  # noqa: BLE001 - 钩子绝不抛
            logger.exception("manual_sync 字体入队失败 fiid=%s", fiid)
            return None

    # ------------------------------------------------------------------
    # task-69：绑定项目图片增删/替换 → 文件级增量同步
    # ------------------------------------------------------------------
    def enqueue_files(self, pid: str | None, *, reactivate_attention: bool = True) -> int | None:
        """把「该项目本地图片与服务端可能不一致」排入 outbox（kind='files'，每项目一行合并）。

        * 绑定条件：``mode='mirrored'`` 且 ``sid`` 非空（仅本次上传绑定；转换项目另行处理）；
        * 不要求已登录：未登录时 worker 会把行标为 needs_attention（可见），而不是假装“已同步”；
        * ``reactivate_attention=True``（本地新增/删除事件）：把已有的 needs_attention 行重置为
          pending —— 用户压缩/删减后应自动重试；
        * ``reactivate_attention=False``（启动/周期对账）：已有 pending/inflight/needs_attention 行
          时不重复入队，避免每轮把超限失败重新打回 pending 无限重试。
        """
        if not pid:
            return None
        try:
            row = self.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
            if row is None:
                return None
            row = dict(row)
            if self._is_readonly_online_mirror(pid):
                return None
            if str(row["mode"] or "") != "mirrored" or not row["sid"]:
                return None
            if self._online_finished(pid):
                return None  # task-76：线上已完结，不再排队图片同步
            ts = self._now()
            with self._lock, self.db.transaction() as conn:
                existing = conn.execute(
                    "SELECT id, state FROM manual_sync_outbox WHERE pid = ? AND kind = 'files' AND ref = ? "
                    "AND state IN ('pending','inflight','needs_attention') ORDER BY id DESC",
                    (pid, str(pid)),
                ).fetchall()
                states = {str(r["state"]) for r in existing}
                pending = next((r for r in existing if r["state"] == "pending"), None)
                attention = next((r for r in existing if r["state"] == "needs_attention"), None)
                if pending is not None:
                    conn.execute(
                        "UPDATE manual_sync_outbox SET next_retry_at = ?, updated_at = ?, attempts = 0, "
                        "last_error_json = NULL WHERE id = ?",
                        (ts + self.debounce_ms, ts, int(pending["id"])),
                    )
                    outbox_id = int(pending["id"])
                elif attention is not None and not reactivate_attention:
                    return int(attention["id"])
                elif attention is not None:
                    conn.execute(
                        "UPDATE manual_sync_outbox SET state = 'pending', attempts = 0, next_retry_at = ?, "
                        "updated_at = ?, last_error_json = NULL WHERE id = ?",
                        (ts + self.debounce_ms, ts, int(attention["id"])),
                    )
                    outbox_id = int(attention["id"])
                elif "inflight" in states:
                    if not reactivate_attention:
                        return None
                    # 正在同步时本地又改了：另起一行（worker 做完当前行后会再处理这一行）
                    cur = conn.execute(
                        "INSERT INTO manual_sync_outbox(pid, kind, ref, payload_json, state, attempts, "
                        "next_retry_at, created_at, updated_at) VALUES (?, 'files', ?, '{}', 'pending', 0, ?, ?, ?)",
                        (pid, str(pid), ts + self.debounce_ms, ts, ts),
                    )
                    outbox_id = int(cur.lastrowid)
                else:
                    cur = conn.execute(
                        "INSERT INTO manual_sync_outbox(pid, kind, ref, payload_json, state, attempts, "
                        "next_retry_at, created_at, updated_at) VALUES (?, 'files', ?, '{}', 'pending', 0, ?, ?, ?)",
                        (pid, str(pid), ts + self.debounce_ms, ts, ts),
                    )
                    outbox_id = int(cur.lastrowid)
            self._wake.set()
            return outbox_id
        except Exception:  # noqa: BLE001 - 钩子绝不抛
            logger.exception("manual_sync 图片入队失败 pid=%s", pid)
            return None

    def reconcile_files(self) -> int:
        """task-69：扫描所有已绑定项目，把**既有**图片差异补入 outbox（启动/周期对账）。

        可本地判定的差异（不依赖网络）：
          1. 本地有图片 ``file.sid IS NULL`` → 有未上传的新增/替换页；
          2. journal 里 ``done`` 且有 server_fid 的旧页在本地已不存在 → 有未同步的删除。
        返回新入队（或已有）项目数。已有 pending/inflight/needs_attention 行时不重复入队。
        """
        count = 0
        try:
            rows = self.db.query_all(
                "SELECT pid FROM project WHERE mode = 'mirrored' AND sid IS NOT NULL AND sid != ''"
            )
        except Exception:  # pragma: no cover
            return 0
        for row in rows:
            pid = str(row["pid"])
            try:
                if self._online_finished(pid):
                    continue  # task-76：线上已完结，跳过图片对账/上行
                if self._is_readonly_online_mirror(pid):
                    # R32：在线项目只读镜像（uploaded_local=0）绝不由 manual_sync 自动对账上传；
                    # 否则仅打开一个线上项目就会把镜像图片重新 POST 到服务端并替换原图。
                    continue
                if not self._files_need_sync(pid):
                    continue
                if self.enqueue_files(pid, reactivate_attention=False) is not None:
                    count += 1
            except Exception:  # noqa: BLE001 - 单个项目失败不影响其它项目
                logger.exception("图片差异对账失败 pid=%s", pid)
        return count

    def _files_need_sync(self, pid: str) -> bool:
        try:
            local = self.db.query_all("SELECT fid, sid FROM file WHERE pid = ? AND type = 2", (pid,))
        except Exception:  # pragma: no cover
            return False
        if any(not r["sid"] for r in local):
            return True
        journal = self._load_journal(pid) or {}
        files = journal.get("files") if isinstance(journal.get("files"), dict) else {}
        local_ids = {str(r["fid"]) for r in local}
        for fid, item in files.items():
            if (
                isinstance(item, dict)
                and item.get("state") == "done"
                and item.get("server_fid")
                and str(fid) not in local_ids
            ):
                return True
        return False

    # ------------------------------------------------------------------
    # 状态查询（给 API / UI）
    # ------------------------------------------------------------------
    def binding(self, pid: str) -> dict[str, Any]:
        """项目绑定 + 手动同步状态（只读本地，不打网络）。"""
        project = self.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
        if project is not None:
            project = dict(project)
        if project is None:
            return {"pid": pid, "exists": False, "bound": False, "mode": None, "sync": self.sync_status(pid)}
        journal = self._load_journal(pid)
        server_block = (journal or {}).get("server") or {}
        dest = (journal or {}).get("dest") or {}
        session_id = server_block.get("session_id")
        journal_state = (journal or {}).get("state")
        server_pid = server_block.get("project_id")
        sid = project["sid"]
        bound = bool(sid) and str(project["mode"] or "") == "mirrored" and (
            not journal_state or (journal_state not in ("rolled_back",) and (not server_pid or server_pid == sid))
        )
        # 2026-12-27：转换项目（local_only + origin_online_pid）已绑定来源；默认 sync_enabled=0 就不推（用户开启后才上行）
        if str(project["mode"] or "") == "local_only" and project.get("origin_online_pid"):
            sid = project.get("origin_online_pid")
            bound = bool(project.get("sync_enabled"))
            if bound:
                # 开启同步的上行：允许通过绑定判定（journal 不涉及）
                journal_state = None
                server_pid = sid
        target_ids = server_block.get("target_ids") if isinstance(server_block.get("target_ids"), dict) else {}
        targets = [{"language": str(k), "target_id": str(v)} for k, v in sorted(target_ids.items())]
        upid = (journal or {}).get("upid")
        finished = self._online_finished(pid)
        sync = self.sync_status(pid)
        if finished:
            # task-76：线上已完结 = 信息态；不显示同步失败/重试，也不再把旧 outbox 行当错误
            sync = {
                **sync,
                "state": "finished",
                "finished": True,
                "pending": 0,
                "inflight": 0,
                "needs_attention": 0,
                "failed": 0,
                "retries": 0,
                "last_error": None,
            }
        return {
            "pid": pid,
            "exists": True,
            "name": project["name"],
            "mode": project["mode"],
            "bound": bool(bound),
            "finished": bool(finished),
            "online_status": 1 if finished else 0,
            "finished_message": "在线项目已完结。" if finished else None,
            "server_project_id": str(sid) if sid else None,
            "team_id": dest.get("team_id"),
            "project_set_id": dest.get("project_set_id"),
            "session_id": session_id,
            "upid": upid,
            "journal_state": journal_state,
            "sealed": bool(server_block.get("sealed")),
            "targets": targets,
            "server_project_mismatch": bool(bound and server_pid and sid and server_pid != sid),
            "sync": sync,
        }

    def _online_finished(self, pid: str) -> bool:
        """task-76：该项目是否已持久化「线上项目已完结」（只读本地 pull_sync_state）。"""
        try:
            row = self.db.query_one(
                "SELECT COALESCE(finished, 0) AS f, COALESCE(online_status, 0) AS o "
                "FROM pull_sync_state WHERE pid = ?",
                (pid,),
            )
        except Exception:  # noqa: BLE001 - 表/列不存在（旧库/测试）
            return False
        return bool(row is not None and (int(row["f"] or 0) == 1 or int(row["o"] or 0) == 1))

    def _is_readonly_online_mirror(self, pid: str) -> bool:
        """是否是「在线项目 → 本地只读镜像」项目（不应由 manual_sync 上行）。

        R32 事故根因：打开线上项目时 ``online_bridge._ensure_project_row`` 会给镜像
        ``project.sid`` 补上线上项目 id（供 pull_sync/binding 识别绑定）。镜像的
        ``file.sid`` 按 task-294 固定为 NULL，manual_sync 的周期/启动对账会误以为
        「本地有未上传的新页」，进而把只读镜像里的图片 POST 回线上并覆盖原图。

        判定：mode=mirrored + 在 online_project_map 中 + 非本地上传项目
        （uploaded_local != 1）且没有上传 journal（兼容 task-300 回填前的旧上传项目）。
        """
        try:
            row = self.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
            if row is None:
                return False
            row = dict(row)
            if str(row.get("mode") or "") != "mirrored":
                return False
            try:
                if int(row.get("uploaded_local") or 0) == 1:
                    return False
            except (TypeError, ValueError):
                pass
            mapped = self.db.query_one(
                "SELECT 1 AS x FROM online_project_map WHERE local_pid = ?", (pid,)
            )
            if mapped is None:
                return False
            # 旧上传项目在 uploaded_local 回填前也已在 map 中，但有成功的上传 journal → 不能当镜像跳过。
            if self._load_journal(pid) is not None:
                return False
            return True
        except Exception:  # noqa: BLE001 - 极旧库/映射表缺失按旧逻辑
            return False

    def sync_status(self, pid: str) -> dict[str, Any]:
        finished = self._online_finished(pid)
        now = self._now()
        try:
            rows = self.db.query_all(
                "SELECT state, COUNT(*) AS c, MIN(next_retry_at) AS next_at, MAX(updated_at) AS last_at "
                "FROM manual_sync_outbox WHERE pid = ? GROUP BY state",
                (pid,),
            )
        except Exception:  # pragma: no cover
            rows = []
        counts = {str(r["state"]): int(r["c"]) for r in rows}
        pending = counts.get("pending", 0)
        inflight = counts.get("inflight", 0)
        attention = counts.get("needs_attention", 0)
        last_error_row = None
        try:
            last_error_row = self.db.query_one(
                "SELECT id, kind, ref, attempts, last_error_json, updated_at FROM manual_sync_outbox "
                "WHERE pid = ? AND state IN ('pending','needs_attention') AND last_error_json IS NOT NULL "
                "ORDER BY id DESC LIMIT 1",
                (pid,),
            )
            last_success = self.db.query_one(
                "SELECT MAX(sent_at) AS t FROM manual_sync_outbox WHERE pid = ? AND state = 'done'", (pid,)
            )
            done_total = self.db.query_one("SELECT COUNT(*) AS c FROM manual_sync_outbox WHERE pid = ?", (pid,))
            retry_row = self.db.query_one(
                "SELECT COALESCE(SUM(attempts), 0) AS s FROM manual_sync_outbox "
                "WHERE pid = ? AND state IN ('pending','needs_attention','inflight')",
                (pid,),
            )
        except Exception:  # pragma: no cover
            last_error_row = None
            last_success = None
            done_total = None
            retry_row = None
        next_at = None
        for r in rows:
            if r["state"] == "pending" and r["next_at"] is not None:
                next_at = int(r["next_at"]) if next_at is None else min(next_at, int(r["next_at"]))
        last_error = _parse_json(last_error_row["last_error_json"], None) if last_error_row is not None else None
        if inflight or pending:
            state = "syncing"
        elif attention:
            state = "needs_attention"
        else:
            state = "idle"
        out = {
            "state": state,
            "pending": pending,
            "inflight": inflight,
            "needs_attention": attention,
            "failed": attention,
            "retries": int(retry_row["s"]) if retry_row is not None else 0,
            "next_retry_at": next_at if (next_at and next_at > now) else None,
            "last_success_at": int(last_success["t"]) if last_success is not None and last_success["t"] else None,
            "last_error": last_error,
            "pending_kinds": counts,
            "total_rows": int(done_total["c"]) if done_total is not None else 0,
            "finished": finished,
        }
        if finished:
            # task-76：线上已完结 = 信息态（优先于 syncing/needs_attention）
            out.update(
                {
                    "state": "finished",
                    "pending": 0,
                    "inflight": 0,
                    "needs_attention": 0,
                    "failed": 0,
                    "retries": 0,
                    "next_retry_at": None,
                    "last_error": None,
                }
            )
        return out

    def list_items(self, pid: str | None = None, *, include_done: bool = False, limit: int = 100) -> list[dict[str, Any]]:
        where = []
        params: list[Any] = []
        if pid:
            where.append("pid = ?")
            params.append(pid)
        if not include_done:
            where.append("state IN ('pending','inflight','needs_attention')")
        sql = "SELECT * FROM manual_sync_outbox" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
        try:
            rows = self.db.query_all(sql, (*params, int(limit)))
        except Exception:  # pragma: no cover
            return []
        items = []
        for r in rows:
            items.append(
                {
                    "id": int(r["id"]),
                    "pid": r["pid"],
                    "kind": r["kind"],
                    "ref": r["ref"],
                    "payload": _parse_json(r["payload_json"], {}),
                    "state": r["state"],
                    "attempts": int(r["attempts"] or 0),
                    "next_retry_at": int(r["next_retry_at"] or 0),
                    "last_error": _parse_json(r["last_error_json"], None),
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                    "sent_at": r["sent_at"],
                }
            )
        return items

    def _load_journal(self, pid: str) -> dict[str, Any] | None:
        try:
            return JournalStore(self.data_dir).load(pid)
        except Exception:  # pragma: no cover
            return None

    # ------------------------------------------------------------------
    # 手动重试 / 刷新
    # ------------------------------------------------------------------
    def retry(self, pid: str | None = None) -> int:
        """把 pending / needs_attention 行的退避清零，立即唤醒 worker（不阻塞）。返回重置的行数。"""
        now = self._now()
        with self._lock, self.db.transaction() as conn:
            if pid:
                cur = conn.execute(
                    "UPDATE manual_sync_outbox SET next_retry_at = ?, updated_at = ?, attempts = 0, "
                    "state = CASE WHEN state='needs_attention' THEN 'pending' ELSE state END "
                    "WHERE pid = ? AND state IN ('pending','needs_attention')",
                    (now, now, pid),
                )
            else:
                cur = conn.execute(
                    "UPDATE manual_sync_outbox SET next_retry_at = ?, updated_at = ?, attempts = 0, "
                    "state = CASE WHEN state='needs_attention' THEN 'pending' ELSE state END "
                    "WHERE state IN ('pending','needs_attention')",
                    (now, now),
                )
            count = int(cur.rowcount or 0)
        self._wake.set()
        return count

    def discard(self, pid: str) -> int:
        """丢弃某项目全部 pending/inflight/needs_attention（解绑 / 回滚时调用）。"""
        now = self._now()
        with self._lock, self.db.transaction() as conn:
            cur = conn.execute(
                "UPDATE manual_sync_outbox SET state = 'discarded', updated_at = ?, last_error_json = ? "
                "WHERE pid = ? AND state IN ('pending','inflight','needs_attention')",
                (now, json.dumps({"code": "UNBOUND", "message": "项目已解绑/回滚，未发送的手动修改不再推送"}), pid),
            )
            return int(cur.rowcount or 0)

    def on_upload_finished(self, pid: str) -> None:
        """一次完整上传（重新上传 / 新的绑定）成功 → 清掉该项目遗留的手动 outbox。

        整包上传已经带上了本地最新状态，旧的逐条手动变更无需再推（避免重复/过期快照）。
        """
        now = self._now()
        with self._lock, self.db.transaction() as conn:
            conn.execute(
                "UPDATE manual_sync_outbox SET state = 'discarded', updated_at = ?, last_error_json = ? "
                "WHERE pid = ? AND state IN ('pending','inflight','needs_attention')",
                (now, json.dumps({"code": "SUPERSEDED_BY_UPLOAD", "message": "整包上传已包含最新本地内容，旧的手动改动不再重推"}), pid),
            )

    # ------------------------------------------------------------------
    # worker
    # ------------------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                # task-69：周期对账既有图片差异（本地可判定；已有待处理行时不重复入队）
                if self.reconcile_interval_s > 0 and (self._now() - self._last_reconcile_ms) >= int(
                    self.reconcile_interval_s * 1000
                ):
                    self._last_reconcile_ms = self._now()
                    self.reconcile_files()
                did = self._drain_once()
            except Exception:  # noqa: BLE001 - 线程不能死
                logger.exception("manual_sync worker 循环异常")
                did = False
            if not did:
                self._wake.wait(self.poll_interval_s)
                self._wake.clear()

    def _drain_once(self) -> bool:
        now = self._now()
        try:
            # 只取 pending：needs_attention（4xx 需人工确认）不能被反复选中挡住后面的行；
            # 人工按「重试」/ retry() 会把它重置回 pending。
            rows = self.db.query_all(
                "SELECT * FROM manual_sync_outbox WHERE state = 'pending' "
                "AND next_retry_at <= ? ORDER BY id LIMIT ?",
                (now, BATCH_SIZE),
            )
        except Exception:  # pragma: no cover
            return False
        if not rows:
            return False
        # 找第一条可处理的行（proofread 需等其 translation 行完成；挡住时跳过看后面的行）
        row = None
        for candidate in rows:
            if candidate["kind"] == "proofread":
                parent = self.db.query_one(
                    "SELECT 1 AS x FROM manual_sync_outbox WHERE pid = ? AND kind = 'translation' AND ref = ? "
                    "AND state IN ('pending','inflight') LIMIT 1",
                    (candidate["pid"], candidate["ref"]),
                )
                if parent is not None:
                    continue
            row = candidate
            break
        if row is None:
            return False
        outbox_id = int(row["id"])
        # 原子占用
        with self._lock, self.db.transaction() as conn:
            cur = conn.execute(
                "UPDATE manual_sync_outbox SET state='inflight', push_attempts = push_attempts + 1, updated_at=? "
                "WHERE id=? AND state='pending'",
                (self._now(), outbox_id),
            )
            if int(cur.rowcount or 0) == 0:
                return False
        try:
            outcome = self._push(row)
            now = self._now()
            with self.db.transaction() as conn:
                if outcome == "delivered":
                    conn.execute(
                        "UPDATE manual_sync_outbox SET state='done', sent_at=?, updated_at=?, last_error_json=NULL WHERE id=?",
                        (now, now, outbox_id),
                    )
                elif outcome == "discarded":
                    conn.execute(
                        "UPDATE manual_sync_outbox SET state='discarded', updated_at=? WHERE id=?", (now, outbox_id)
                    )
            self._prune(row["pid"])
        except ManualSyncError as exc:
            self._mark_failed(row, exc)
        except ServerError as exc:
            self._mark_failed(
                row,
                ManualSyncError(str(exc), retryable=exc.retryable or exc.status_code == 0, status=exc.status_code, code=exc.code),
            )
        except Exception as exc:  # noqa: BLE001 - 未知错误按可重试
            logger.exception("manual_sync 推送异常 id=%s kind=%s ref=%s", outbox_id, row["kind"], row["ref"])
            self._mark_failed(row, ManualSyncError(f"{type(exc).__name__}: {exc}", retryable=True))
        # 处理完一条就继续看下一条（不 sleep）
        return True

    def _mark_failed(self, row: Any, exc: ManualSyncError) -> None:
        now = self._now()
        if exc.code == "NOT_BOUND" and not exc.retryable:
            # 解绑 / 回滚后的残留行：直接丢弃（不展示为错误）
            try:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE manual_sync_outbox SET state='discarded', updated_at=? WHERE id=?",
                        (now, int(row["id"])),
                    )
            except Exception:  # pragma: no cover
                pass
            return
        attempts = int(row["attempts"] or 0) + 1
        error = {"message": str(exc), "status": int(exc.status or 0), "code": exc.code, "retryable": bool(exc.retryable)}
        if exc.retryable:
            state = "pending"
            next_at = now + _backoff_ms(attempts)
        else:
            state = "needs_attention"
            next_at = 0
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE manual_sync_outbox SET state=?, attempts=?, next_retry_at=?, last_error_json=?, updated_at=? WHERE id=?",
                    (state, attempts, next_at, json.dumps(error, ensure_ascii=False), now, int(row["id"])),
                )
        except Exception:  # pragma: no cover
            logger.exception("manual_sync 记录失败状态失败 id=%s", row["id"])

    def _prune(self, pid: str) -> None:
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    "DELETE FROM manual_sync_outbox WHERE pid = ? AND state = 'done' AND id NOT IN ("
                    "SELECT id FROM manual_sync_outbox WHERE pid = ? AND state = 'done' ORDER BY id DESC LIMIT ?)",
                    (pid, pid, KEEP_DONE_ROWS),
                )
                conn.execute(
                    "DELETE FROM manual_sync_outbox WHERE pid = ? AND state IN ('discarded','needs_attention') AND updated_at < ?",
                    (pid, self._now() - 7 * 24 * 3600 * 1000),
                )
        except Exception:  # pragma: no cover
            pass

    # ------------------------------------------------------------------
    # 单条推送
    # ------------------------------------------------------------------
    def _push(self, row: Any) -> str:
        """把一条 outbox 行推到服务端；返回 'delivered' / 'discarded'；失败抛 ManualSyncError。"""
        pid = str(row["pid"])
        outbox_id = int(row["id"])
        kind = str(row["kind"])
        ref = str(row["ref"])
        payload = _parse_json(row["payload_json"], {})
        project = self.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
        if project is not None:
            project = dict(project)
        if self._online_finished(pid):
            # task-76：线上项目已完结 → 丢弃待推项（不报错、不重试、不请求线上）
            logger.info("在线项目已完结，跳过上行 pid=%s kind=%s", pid, kind)
            return "discarded"
        if self._is_readonly_online_mirror(pid):
            # R32：只读镜像可能因旧版本对账/宕机前入队残留 outbox 行；worker 实际推送前必须再挡一次，
            # 避免升级前已排队的数据在打开线上项目后被 POST 覆盖服务端原图。
            logger.info("在线项目为本地只读镜像，跳过本地上行 pid=%s kind=%s", pid, kind)
            return "discarded"
        if kind == "files":
            # 图片同步行可能在未登录时入队（保证状态不假“已同步”）：给出可读的不可重试错误
            if not getattr(self.server, "configured", False):
                raise ManualSyncError("图片同步失败：尚未配置服务器", retryable=False, code="SERVER_NOT_CONFIGURED")
            if not getattr(self.server, "token", None):
                raise ManualSyncError("图片同步失败：尚未登录服务器", retryable=False, code="LOGIN_REQUIRED")
        if kind == "font":
            with self._make_client() as client:
                return self._push_font(client, payload, ref)
        converted_enabled = bool(project) and project["mode"] == "local_only" and bool(project.get("origin_online_pid")) and bool(project.get("sync_enabled"))
        if project is None or (not converted_enabled and (project["mode"] != "mirrored" or not project["sid"])):
            # 未绑定 / 已回滚：丢弃但没有可展示的 pid（字体 outbox 的 pid 是原 journal pid）
            raise ManualSyncError("项目未绑定（未镜像或已解绑），丢弃", retryable=False, code="NOT_BOUND")
        server_project = str(project["origin_online_pid"] if converted_enabled else project["sid"])
        journal = self._load_journal(pid) or {}
        dest = journal.get("dest") or {}
        server_block = journal.get("server") or {}
        target_ids = {str(k): str(v) for k, v in (server_block.get("target_ids") or {}).items()}
        team_id = str(dest.get("team_id") or "")
        project_set_id = str(dest.get("project_set_id") or "")
        with self._make_client() as client:
            if kind == "files":
                return self._push_files(client, pid, server_project, outbox_id)
            if kind == "source":
                if payload.get("fields") == ["rank"] and payload.get("next_server_id"):
                    src = self.db.query_one(
                        "SELECT s.sid FROM source s WHERE s.slid = ?", (ref,)
                    )
                    if src is None or not src["sid"]:
                        return "discarded"
                    try:
                        client.rank_source(str(src["sid"]), next_source_id=str(payload["next_server_id"]))
                    except ServerError as exc:
                        if exc.status_code not in (404, 405):
                            raise
                        # 旧服务端没有 /v1/sources/<id>/rank → 忽略（不阻断）
                    return "delivered"
                return self._push_source(client, pid, ref, payload, server_project)
            if kind == "translation":
                return self._push_translation(client, pid, ref, payload, server_project, target_ids, outbox_id)
            if kind == "proofread":
                return self._push_proofread(client, pid, ref, payload, server_project, target_ids)
            if kind == "typeset":
                return self._push_typeset(client, pid, ref, payload, server_project, target_ids)
            if kind == "project":
                return self._push_project(client, server_project, payload)
            if kind == "target":
                return self._push_target(client, server_project, payload)
        raise ManualSyncError(f"未知的手动同步类型：{kind}", retryable=False, code="UNKNOWN_KIND")

    # -- source -------------------------------------------------------------
    def _push_source(self, client: ServerClient, pid: str, slid: str, payload: dict[str, Any], server_project: str) -> str:
        row = self.db.query_one(
            "SELECT s.slid, s.sid, s.fid, s.content, s.x, s.y, s.vertices_json, s.position_type, f.pid AS pid "
            "FROM source s JOIN file f ON f.fid = s.fid WHERE s.slid = ?",
            (slid,),
        )
        if row is None:
            return "discarded"
        if not row["sid"]:
            # 不是已上传的服务端 source（例如本地新画、上传前没同步过）→ 单条增量无法映射到服务端，丢弃
            return "discarded"
        # 用「当前本地状态」兜底快照里的值（合并了排队期间的新编辑）
        body: dict[str, Any] = {
            "content": str(row["content"] or ""),
            "x": float(row["x"]),
            "y": float(row["y"]),
            "position_type": int(row["position_type"] or 1),
        }
        vertices = _parse_json(row["vertices_json"], [])
        if isinstance(vertices, list) and vertices:
            body["vertices"] = [float(v) for v in vertices]
        client.edit_source(str(row["sid"]), **body)
        return "delivered"

    # -- translation ---------------------------------------------------------
    def _push_translation(
        self,
        client: ServerClient,
        pid: str,
        tlid: str,
        payload: dict[str, Any],
        server_project: str,
        target_ids: dict[str, str],
        outbox_id: int | None = None,
    ) -> str:
        row = self.db.query_one(
            "SELECT t.tlid, t.slid, t.sid, t.target_language, t.content, t.proofread_content, t.selected, s.sid AS server_sid "
            "FROM translation t JOIN source s ON s.slid = t.slid WHERE t.tlid = ?",
            (tlid,),
        )
        if row is None:
            # 本地译文已被删除（只删译文，source 还在）→ 推空内容（服务端删除我的译文）
            source_sid = payload.get("slid") or ""
            src = None
            if source_sid:
                src = self.db.query_one(
                    "SELECT s.sid AS server_sid FROM source s WHERE s.slid = ?", (str(source_sid),)
                )
            server_sid = str(src["server_sid"]) if src is not None and src["server_sid"] else ""
            language = str(payload.get("target_language") or "")
            target_id = target_ids.get(language)
            if not server_sid:
                return "discarded"
            if not target_id:
                raise ManualSyncError(f"目标语言 {language} 在服务端没有 target 映射", retryable=False, code="NO_TARGET")
            client.create_translation(server_sid, content="", target_id=target_id, session_id=None)
            return "delivered"
        language = row["target_language"]
        target_id = target_ids.get(str(language))
        content = str(row["content"] or "")
        if not row["server_sid"]:
            return "discarded"
        if not target_id:
            raise ManualSyncError(f"目标语言 {language} 在服务端没有 target 映射", retryable=False, code="NO_TARGET")
        response = client.create_translation(str(row["server_sid"]), content=content, target_id=target_id, session_id=None)
        translation = response.get("translation") if isinstance(response, dict) else None
        server_tlid = (translation or {}).get("id") if isinstance(translation, dict) else (response or {}).get("id")
        local_sid = str(row["sid"] or "") if row["sid"] else ""
        if server_tlid and not local_sid:
            try:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE translation SET sid = ? WHERE tlid = ? AND (sid IS NULL OR sid = '')",
                        (str(server_tlid), tlid),
                    )
            except Exception:  # pragma: no cover
                pass
        # served POST 只写 content；若本地还带校对/选定 → 沿 outbox 链排一条 proofread
        # （排在当前行之后，保持「译文先落、再校对」的顺序）
        if row["proofread_content"] or bool(row["selected"]):
            self._chain_after(
                pid,
                outbox_id,
                {
                    "kind": "proofread",
                    "ref": tlid,
                    "payload": {
                        ("proofread_content" if row["proofread_content"] else "x"): str(row["proofread_content"] or ""),
                        "selected": bool(row["selected"]),
                    },
                },
            )
        return "delivered"

    def _chain_after(self, pid: str, after_id: int | None, entry: dict[str, Any]) -> None:
        """把一条后继变更排进 outbox（proofread 行在 translation 行未 done 前会被 _drain_once 跳过）。"""
        kind = str(entry["kind"])
        ref = str(entry["ref"])
        payload = entry.get("payload") or {}
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        try:
            now = self._now()
            with self._lock, self.db.transaction() as conn:
                exists = conn.execute(
                    "SELECT id FROM manual_sync_outbox WHERE pid=? AND kind=? AND ref=? AND state IN ('pending','inflight','needs_attention')",
                    (pid, kind, ref),
                ).fetchone()
                if exists is not None:
                    conn.execute(
                        "UPDATE manual_sync_outbox SET payload_json=?, updated_at=?, last_error_json=NULL WHERE id=?",
                        (payload_json, now, int(exists["id"])),
                    )
                else:
                    conn.execute(
                        "INSERT INTO manual_sync_outbox(pid, kind, ref, payload_json, state, attempts, next_retry_at, "
                        "created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?)",
                        (pid, kind, ref, payload_json, now, now, now),
                    )
            self._wake.set()
        except Exception:  # pragma: no cover
            logger.exception("manual_sync 后继入队失败")

    def _push_proofread(
        self, client: ServerClient, pid: str, tlid: str, payload: dict[str, Any], server_project: str, target_ids: dict[str, str]
    ) -> str:
        row = self.db.query_one(
            "SELECT t.tlid, t.sid, t.slid, t.target_language, t.content, t.proofread_content, t.selected "
            "FROM translation t WHERE t.tlid = ?",
            (tlid,),
        )
        if row is None:
            return "discarded"
        if not row["sid"]:
            # 没有服务端译文 id：按「有译文没译文」走新建（POST 会把校对状态清空，所以这里只发 content）
            if str(row["content"] or "").strip():
                return self._push_translation(client, pid, tlid, payload, server_project, target_ids)
            raise ManualSyncError("服务端译文 id 未知，无法单独推校对", retryable=True, code="NO_TRANSLATION_ID")
        body: dict[str, Any] = {}
        if "proofread_content" in payload:
            body["proofread_content"] = str(row["proofread_content"] or "")
        if "content" in payload:
            body["content"] = str(row["content"] or "")
        if "selected" in payload:
            body["selected"] = bool(row["selected"])
        if not body:
            return "discarded"
        client.edit_translation(str(row["sid"]), **body)
        return "delivered"

    # -- typeset -------------------------------------------------------------
    def _push_typeset(
        self, client: ServerClient, pid: str, ref: str, payload: dict[str, Any], server_project: str, target_ids: dict[str, str]
    ) -> str:
        # ref = "<tlfid>@<target_language>"（tlfid 在本地是 (slid, target_language) 唯一；合并取最新）
        language = str(payload.get("target_language") or "")
        slid = str(payload.get("slid") or "")
        if not language or not slid:
            return "discarded"
        row = self.db.query_one(
            "SELECT tf.*, s.sid AS server_sid FROM typeset_font tf JOIN source s ON s.slid = tf.slid "
            "WHERE tf.pid = ? AND tf.slid = ? AND tf.target_language = ?",
            (pid, slid, language),
        )
        target_id = target_ids.get(language)
        if not target_id:
            raise ManualSyncError(f"目标语言 {language} 在服务端没有 target 映射", retryable=False, code="NO_TARGET")
        if row is None:
            # 本地行被删（清空）→ 服务端 PUT 全默认空 choice = 删除该行
            if not payload.get("server_source_id"):
                return "discarded"
            items = [_empty_typeset_item(str(payload["server_source_id"]))]
        else:
            if not row["server_sid"]:
                return "discarded"
            items = [_typeset_item_from_row(row, str(row["server_sid"]))]
        client.put_project_typeset_fonts(server_project, target_id=target_id, items=items)
        return "delivered"

    # -- project / target / font ---------------------------------------------
    def _push_project(self, client: ServerClient, server_project: str, payload: dict[str, Any]) -> str:
        body: dict[str, Any] = {}
        for key in ("name", "intro", "source_language"):
            if key in payload and payload[key] is not None:
                body[key] = payload[key]
        if not body:
            return "discarded"
        client.edit_project(server_project, **body)
        return "delivered"

    def _push_target(self, client: ServerClient, server_project: str, payload: dict[str, Any]) -> str:
        language = str(payload.get("language") or "").strip()
        if not language:
            return "discarded"
        client.create_target(server_project, language=language)
        return "delivered"

    # -- files（task-69：绑定项目图片增删/替换的增量同步）------------------------
    def _push_files(
        self, client: ServerClient, pid: str, server_project: str, outbox_id: int | None
    ) -> str:
        """同步一个已绑定项目的图片差异。

        顺序写死：读服务端 upload-policy + 本地/journal 差异 → 同口径预检 →
            （超限：只抛 needs_attention，**不删远端、不传任何新页**）→
            先删本次要删的旧页（journal 映射）→ 再逐张上传新增/替换页（不带导入会话头）→
            回填 file.sid + journal。
        每完成一步立即落库，失败重试时会从剩余差异继续（幂等：已传的页已有 sid 不再传，
        已删的旧页已从 journal 移除不再删）。上传/删除失败的远端拒绝（含 10203/10202/10110）
        由 worker 统一落成 needs_attention（短文案），不会伪装成功。
        """
        from ..storage import StorageManager  # noqa: PLC0415
        from . import file_sync  # noqa: PLC0415

        journal = self._load_journal(pid)
        if journal is not None and str(journal.get("state") or "") == "rolled_back":
            return "discarded"
        journal_server = str(((journal or {}).get("server") or {}).get("project_id") or "")
        if journal_server and journal_server != server_project:
            raise ManualSyncError(
                "本地绑定与服务端项目不一致，无法同步图片",
                retryable=False,
                code="BINDING_MISMATCH",
            )
        local_files, sid_by_fid = file_sync.load_local_images(self.db, pid)
        project_policy = client.get_project_upload_policy(server_project)
        plan = file_sync.build_file_sync_plan(
            pid=pid,
            local_files=local_files,
            sid_by_fid=sid_by_fid,
            journal=journal,
            project_policy=project_policy,
        )
        if not plan["ok"]:
            blockers = list(plan["precheck"].get("blockers") or [])
            logger.warning(
                "图片同步预检未通过 pid=%s server=%s base=%s blockers=%s",
                pid,
                server_project,
                json.dumps(plan["base"], ensure_ascii=False),
                json.dumps(blockers, ensure_ascii=False),
            )
            first = blockers[0] if blockers else {"code": "LIMIT", "message": "上传限制未通过"}
            raise ManualSyncError(
                file_sync.brief_precheck_blocker(first),
                retryable=False,
                status=403,
                code=str(first.get("code") or "LIMIT"),
            )
        deleted = list(plan["deleted"])
        adding = list(plan["adding"])
        if not deleted and not adding:
            return "delivered"
        logger.info(
            "图片同步开始 pid=%s server=%s deleted=%d adding=%d base=%s",
            pid,
            server_project,
            len(deleted),
            len(adding),
            json.dumps(plan["base"], ensure_ascii=False),
        )
        has_journal = bool(journal and journal.get("upid") and journal.get("pid"))
        store = JournalStore(self.data_dir)

        # 1) 先删本次同步要删的旧页：服务端 upload_guard 用「当前已存在 + 本次」判平均，
        #    不先删会把已删除的旧页算进基数（用户场景：旧 3 页会让 5 张新图平均被低估）。
        for item in deleted:
            try:
                client.delete_file(str(item["server_fid"]))
            except ServerError as exc:
                if exc.status_code != 404:  # 已不存在 → 幂等视为已删
                    raise
            logger.info(
                "图片同步删除旧页 pid=%s fid=%s server_fid=%s name=%s",
                pid,
                item["fid"],
                item["server_fid"],
                item["name"],
            )
            if has_journal and journal is not None:
                files_map = journal.get("files")
                if isinstance(files_map, dict):
                    files_map.pop(str(item["fid"]), None)
                order = journal.get("file_order")
                if isinstance(order, list):
                    journal["file_order"] = [x for x in order if str(x) != str(item["fid"])]
                store.save(journal, now_ms=self._now())

        # 2) 再逐张上传新增/替换页（封存后普通写接口；不带 X-MoeFlow-Import）
        storage = self.storage if self.storage is not None else StorageManager(self.data_dir)
        for local in adding:
            data = storage.read_image(local.sha256, local.ext)
            try:
                response = client.upload_file(
                    server_project,
                    name=local.name,
                    content=data,
                    content_type=local.content_type,
                    session_id=None,
                )
            except ServerError as exc:
                rejection = file_sync.limit_rejection_from_server(exc)
                if rejection is not None:
                    logger.warning(
                        "图片同步被服务端限额拒绝 pid=%s server=%s name=%s rejection=%s",
                        pid,
                        server_project,
                        local.name,
                        json.dumps(rejection, ensure_ascii=False),
                    )
                    raise ManualSyncError(
                        file_sync.brief_precheck_blocker(rejection),
                        retryable=False,
                        status=exc.status_code,
                        code=str(rejection.get("code") or "LIMIT"),
                    ) from exc
                raise
            server_fid = str(response.get("id") or "")
            if not server_fid:
                raise ServerError(
                    200,
                    "UNEXPECTED_SHAPE",
                    f"上传 {local.name} 后没有拿到文件 id: {response}",
                )
            # 上传期间本地删除了该页 → 不留下线上幽灵页，立刻删掉刚上传的
            still_local = self.db.query_one("SELECT fid FROM file WHERE fid = ?", (local.fid,))
            if still_local is None:
                try:
                    client.delete_file(server_fid)
                except ServerError:
                    logger.exception("图片同步清理已删除本地页的线上副本失败 fid=%s", server_fid)
                continue
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE file SET sid = ?, updated_at = ? WHERE fid = ?",
                    (server_fid, self._now(), local.fid),
                )
            if has_journal and journal is not None:
                files_map = journal.setdefault("files", {})
                if isinstance(files_map, dict):
                    files_map[local.fid] = {
                        "name": local.name,
                        "state": "done",
                        "bytes": local.bytes,
                        "error": None,
                        "server_fid": server_fid,
                        "overwrite": bool(response.get("upload_overwrite")),
                    }
                order = journal.setdefault("file_order", [])
                if isinstance(order, list) and local.fid not in order:
                    order.append(local.fid)
                store.save(journal, now_ms=self._now())
            logger.info(
                "图片同步上传成功 pid=%s local_fid=%s server_fid=%s name=%s",
                pid,
                local.fid,
                server_fid,
                local.name,
            )

        if has_journal and journal is not None:
            progress = journal.setdefault("progress", {})
            if isinstance(progress, dict):
                progress["files_total"] = len(local_files)
                progress["files_done"] = len(local_files)
            journal["precheck"] = {
                **(journal.get("precheck") or {}),
                "ok": True,
                "blocked": False,
                "pages": len(local_files),
                "pages_expected": len(local_files),
                "avg_kb": int(plan["base"].get("avg_kb") or 0),
                "last_file_sync_at": self._now(),
            }
            store.save(journal, now_ms=self._now())
        logger.info(
            "图片同步完成 pid=%s server=%s deleted=%d added=%d",
            pid,
            server_project,
            len(deleted),
            len(adding),
        )
        return "delivered"

    def _push_font(self, client: ServerClient, payload: dict[str, Any], fiid: str) -> str:
        team_id = str(payload.get("service_team_id") or "")
        server_font_id = str(payload.get("server_font_id") or "")
        if not server_font_id:
            return "discarded"
        if not team_id:
            raise ManualSyncError("团队映射未知", retryable=True, code="NO_TEAM")
        body: dict[str, Any] = {}
        # 只推「人工改动的字段白名单」；script_scope 仅在确实有值时随 payload 走（避免把
        # 服务端联动出来的 script_scope=1 用过期本地值覆盖回去）。
        for key in ("family", "family_ja", "family_zh", "aliases", "ps_names", "taxonomy", "kana_class", "script_scope", "status", "target_language", "style", "versions", "license_note", "source_note", "weights", "italic"):
            if key in payload and payload[key] is not None:
                body[key] = payload[key]
        if not body:
            return "discarded"
        client.update_team_font(team_id, server_font_id, body)
        return "delivered"


# ---------------------------------------------------------------------------
# payload helpers（供端点 / 测试复用）
# ---------------------------------------------------------------------------
def _empty_typeset_item(source_id: str) -> dict[str, Any]:
    return {
        "source_id": source_id,
        "original_text": "",
        "original_family_key": None,
        "original_dsig": None,
        "original_auto": False,
        "weight": "R",
        "replacement_family_key": None,
        "replacement_dsig": None,
        "replacement_weight": None,
        "replacement_manual": False,
    }


def _typeset_item_from_row(row: Any, server_source_id: str) -> dict[str, Any]:
    return {
        "source_id": server_source_id,
        "original_text": str(row["original_text"] or ""),
        "original_family_key": row["original_family_key"],
        "original_dsig": row["original_dsig"],
        "original_auto": bool(row["original_auto"]),
        "weight": str(row["weight"] or "R"),
        "replacement_family_key": row["replacement_family_key"],
        "replacement_dsig": row["replacement_dsig"],
        "replacement_weight": row["replacement_weight"],
        "replacement_manual": bool(row["replacement_manual"]),
    }


def _merge_font_payload(existing_json: Any, new_payload: dict[str, Any]) -> str:
    """合并同一字体 pending 行：新改动覆盖同名字段，保留之前未改的字段。"""
    old = _parse_json(existing_json, {})
    merged = dict(old) if isinstance(old, dict) else {}
    merged.update(new_payload)
    return json.dumps(merged, ensure_ascii=False, sort_keys=True)


#: `font_identity` 可手动编辑的字段（白名单）
FONT_EDIT_FIELDS = (
    "family", "family_ja", "family_zh", "aliases", "ps_names", "taxonomy", "kana_class", "script_scope",
    "status", "target_language", "style", "versions", "license_note", "source_note", "weights", "italic",
)


def _utc_now() -> str:  # pragma: no cover - 仅调试用
    return datetime.datetime.utcnow().isoformat()
