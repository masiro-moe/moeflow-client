# -*- coding: utf-8 -*-
"""在线项目自动化产物 outbox（task-292）—— 客户端前端直接处理「线上项目」时的**限速上推**通道。

## 为什么需要

客户端模式下前端 axios baseURL 是 `/local/v1`（本地 SQLite 工作区），线上接口在 `/api/v1/...`
（本地进程反代到配置的 server 并自动补会话 JWT）。「在线项目」页（`pages/ClientOnline.tsx`）
直接调 `/api/v1/...` 读线上数据；**人工单条编辑**也直接 `PUT/POST /api/v1/...`（即时、不排队、不限速）。
而**自动化产物**（批量翻译 / OCR 原文 / 校对·选定 / 字体识别结果）不直连，走这里：

    POST /local/v1/online/projects/<pid>/automation/translations   {target_id, items:[{source_id, content, translation_id?}]}
        → 落本地 SQLite 表 online_outbox（state=pending，按 (kind, ref, lang) 合并）
        → 后台单线程 worker 取到期行 → 经 `upload/throttle.py` 令牌桶放行 → 同步 httpx 打线上
          translation: POST /v1/sources/<sid>/translations {content, target_id}
          proofread:   PUT  /v1/translations/<tid> {proofread_content?, selected?, content?}
          source:      PUT  /v1/sources/<sid> {content/x/y/position_type/vertices}
          typeset:     PUT  /v1/projects/<pid>/typeset-fonts {target_id, items:[{source_id, ...choice}]}
          selection:   PATCH /v1/files/<fid>/sources [{source_id, translation_id}]
        → 成功 done；429/5xx/超时 → attempts+1 + 指数退避（2s→…→120s），超过 max_attempts → failed（可 retry）；
          4xx 业务拒绝 → needs_attention（不无限重试）；状态 `GET .../automation/status` 可查。

* **不写本地 workspace 表**（只建 add-only 新表 `online_outbox`，不 bump `user_version`，同 task-291 约定）；
* **不走** `upload/manual_sync.py`（那是本地镜像项目的人工修改即时同步）；也**不改**它；
* 所有线上请求与 `/api` 反代用同一份 `app.state.server`（含登录时刷新后的会话 token）与同一
  `ServerConfig`（api_prefix / timeout_s）；未配置服务器 → 任务 429 语义外直接失败（PROXY_OFFLINE）。
* 限速参数见 `upload/throttle.py`（默认 120 条/分钟且相邻 ≥300ms；环境变量 / config.toml `[upload_throttle]`）。
"""

from __future__ import annotations

import datetime
import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from ..config import ServerConfig
from ..db import Database
from ..errors import ApiError
from .throttle import (
    ThrottleConfig,
    get_automation_throttle,
)

__all__ = [
    "CREATE_TABLE_SQL", "MANUAL_WRITE_TABLE_SQL", "ONLINE_FILES_PAGE_SIZE", "OnlineHttpError",
    "OnlineOutboxWorker", "OnlineProvider", "ensure_manual_write_table", "fetch_all_online_pages",
    "invalidate_pending_for_manual", "record_online_manual_write", "router",
]

logger = logging.getLogger("moeflow_client.online_workspace")

router = APIRouter(prefix="/online", tags=["online"])

#: add-only 新表（不 bump user_version；不动本地 workspace 表）
CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS online_outbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id      TEXT NOT NULL,
    target_language TEXT NOT NULL DEFAULT '',
    kind            TEXT NOT NULL,
    ref             TEXT NOT NULL,
    payload_json    TEXT NOT NULL DEFAULT '{}',
    source          TEXT NOT NULL DEFAULT 'automation',
    state           TEXT NOT NULL DEFAULT 'pending'
                    CHECK (state IN ('pending','inflight','done','failed','needs_attention','discarded')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_retry_at   INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    remote_id       TEXT,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL,
    sent_at         INTEGER
);
CREATE INDEX IF NOT EXISTS idx_online_outbox_proj_state ON online_outbox(project_id, state, id);
CREATE INDEX IF NOT EXISTS idx_online_outbox_due ON online_outbox(state, next_retry_at, id);
"""

PUSH_KINDS = ("translation", "proofread", "source", "typeset", "selection", "source_create", "source_delete")

#: add-only 新表：每个线上项目最近一次经 /api 手工直写成功的时间（ms）。
#: pull_sync._last_self_write_at 把它纳入 self-write grace：在线工作区直写 /api 后，
#: 自己造成的 project.edit_time 变化不再被当远端变化立刻拉全量。不 bump user_version。
MANUAL_WRITE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS online_manual_write (
    online_pid      TEXT PRIMARY KEY,
    last_write_at   INTEGER NOT NULL DEFAULT 0,
    method          TEXT NOT NULL DEFAULT '',
    path            TEXT NOT NULL DEFAULT ''
);
"""

_MANUAL_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_PROJECT_PATH_RE = re.compile(r"^/v1/projects/([^/]+)(?:/|$)")
_FILE_PATH_RE = re.compile(r"^/v1/files/([^/]+)(?:/|$)")
_SOURCE_PATH_RE = re.compile(r"^/v1/sources/([^/]+)(?:/|$)")
_TRANSLATION_PATH_RE = re.compile(r"^/v1/translations/([^/]+)(?:/|$)")


def _utc_iso(ts_ms: int) -> str:
    try:
        return datetime.datetime.utcfromtimestamp(ts_ms / 1000.0).isoformat() + "Z"
    except (OverflowError, OSError, ValueError):
        return str(ts_ms)


class OnlineHttpError(RuntimeError):
    def __init__(self, error: str, message: str, status: int = 0, detail: Any = None):
        super().__init__(message or error)
        self.error = error
        self.message = message
        self.status = status
        self.status_code = status
        self.detail = detail
        self.retryable = status in (0, 408, 429) or status >= 500


class OnlineProvider:
    """给后台 worker / 本地自动化用的线上 API 客户端（线程内同步 httpx；trust_env=False）。"""

    def __init__(self, app: Any = None, *, transport: httpx.BaseTransport | None = None,
                 config: ServerConfig | None = None):
        self._app = app
        self._transport = transport
        self._fixed_config = config
        self._client: httpx.Client | None = None
        self._lock = threading.Lock()
        self.calls: list[tuple[str, str]] = []  # 调试/测试可观察

    def _config(self) -> ServerConfig:
        if self._fixed_config is not None:
            return self._fixed_config
        cfg = getattr(self._app.state, "server", None) if self._app is not None else None
        return cfg if cfg is not None else ServerConfig()

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    def url(self, path: str) -> str:
        cfg = self._config()
        rest = path if path.startswith("/") else "/" + path
        return (cfg.url or "") + (cfg.api_prefix or "") + rest

    def _transport_url(self, path: str) -> str:
        """Windows 上 `localhost` 会先尝试 ::1 再回退 127.0.0.1（约 2s 延迟）；本地开发服务器只监听
        127.0.0.1 时把 `localhost` 视作 `127.0.0.1`（只用于传输，不改显示的 cfg.url）。"""
        url = self.url(path)
        for scheme in ("http://", "https://"):
            if url.startswith(scheme + "localhost:"):
                return scheme + "127.0.0.1:" + url[len(scheme) + len("localhost:"):]
        return url

    def request(self, method: str, path: str, json_body: Any = None) -> httpx.Response:
        cfg = self._config()
        if not cfg.configured:
            raise OnlineHttpError("PROXY_OFFLINE", "未配置线上服务器（/api 反代未启用）", 0)
        headers: dict[str, str] = {}
        if cfg.token:
            headers["Authorization"] = "Bearer " + cfg.token
        content = None
        if json_body is not None:
            content = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        with self._lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.Client(timeout=httpx.Timeout(cfg.timeout_s or 60.0), follow_redirects=False,
                                            trust_env=False, transport=self._transport)
            client = self._client
        self.calls.append((method, path))
        try:
            url = path if str(path).startswith(("http://", "https://")) else self._transport_url(path)
            if url.startswith("http://localhost:") or url.startswith("https://localhost:"):
                # 绝对 URL 里的本机 localhost 同样避免 Windows ::1 回退 ~2s 延迟（仅传输层）
                scheme = "http://" if url.startswith("http://") else "https://"
                url = scheme + "127.0.0.1:" + url[len(scheme) + len("localhost:"):]
            return client.request(method, url, headers=headers, content=content)
        except httpx.TimeoutException as exc:
            raise OnlineHttpError("PROXY_TIMEOUT", "反代上游超时: " + type(exc).__name__, 504) from exc
        except httpx.TransportError as exc:
            raise OnlineHttpError("PROXY_UNREACHABLE", "反代上游不可达: " + type(exc).__name__, 502) from exc

    def request_json(self, method: str, path: str, json_body: Any = None) -> Any:
        resp = self.request(method, path, json_body)
        if resp.status_code >= 400:
            detail: Any = None
            try:
                detail = resp.json()
            except Exception:  # noqa: BLE001
                detail = resp.text[:500]
            raise OnlineHttpError("HTTP_%s" % resp.status_code, str(detail)[:500], resp.status_code, detail)
        if not resp.content:
            return None
        try:
            return resp.json()
        except Exception:  # noqa: BLE001
            return resp.text


#: 服务端列表分页上限是 100（APIKIT_PAGINATION_MAX_LIMIT）：客户端必须 limit=100 并按页翻完，
#: 不能请求 1000 再按 len<1000 判短页。这里统一给 online_bridge / online_actions 的「全量文件列表」用。
ONLINE_FILES_PAGE_SIZE = 100
ONLINE_LIST_MAX_PAGES = 500


def _request_json_with_headers(provider: OnlineProvider, path: str, params: dict[str, Any] | None = None) -> tuple[Any, httpx.Headers]:
    """GET 一页 JSON + 响应头（OnlineHttpError 语义与 request_json 一致）。"""
    query = {str(k): v for k, v in (params or {}).items() if v is not None}
    # 用已依赖的 httpx.QueryParams 做查询串编码（不新增任何 URL/网络库依赖）
    qs = str(httpx.QueryParams(query)) if query else ""
    url = f"{path}?{qs}" if qs else path
    resp = provider.request("GET", url)
    if resp.status_code >= 400:
        detail: Any = None
        try:
            detail = resp.json()
        except Exception:  # noqa: BLE001
            detail = resp.text[:500]
        raise OnlineHttpError(f"HTTP_{resp.status_code}", str(detail)[:500], resp.status_code, detail)
    if not resp.content:
        return None, resp.headers
    try:
        return resp.json(), resp.headers
    except Exception:  # noqa: BLE001
        return resp.text, resp.headers


def _payload_list(payload: Any) -> list[Any] | None:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("data", "items", "files"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return None


def fetch_all_online_pages(
    provider: OnlineProvider,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    page_size: int = ONLINE_FILES_PAGE_SIZE,
    max_pages: int = ONLINE_LIST_MAX_PAGES,
) -> list[dict[str, Any]]:
    """按服务端分页取全量列表（默认 limit=100，不超过服务端上限）。

    结束条件（任一）：返回空/非列表；``x-pagination-count`` 总数已取满；无总数时本页短于 page_size；
    服务端忽略 page 参数（整页都是已见 id → 本页无新增）→ 防死循环；达到 max_pages。
    ``x-pagination-count`` 存在且总数 > 页大小时以总数为准（服务端把 limit 截得更低也能取全）。
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    size = max(1, int(page_size))
    for page in range(1, max(1, int(max_pages)) + 1):
        query = dict(params or {})
        query["page"] = page
        query["limit"] = size
        payload, headers = _request_json_with_headers(provider, path, query)
        items = _payload_list(payload)
        if not items:
            break
        total: int | None = None
        raw_total = headers.get("x-pagination-count")
        if raw_total is not None and str(raw_total).strip() != "":
            try:
                total = int(str(raw_total).strip())
            except (TypeError, ValueError):
                total = None
        added = 0
        for raw in items:
            if not isinstance(raw, dict):
                continue
            ident = str(raw.get("id") or "")
            if ident:
                if ident in seen:
                    continue
                seen.add(ident)
            out.append(raw)
            added += 1
        if added == 0:
            break
        if total is not None and total > 0:
            if len(out) >= total:
                break
        elif len(items) < size:
            break
    return out


def _discard_outbox_rows(db: Any, rows: list[Any], ts_ms: int) -> int:
    """把给定 online_outbox 行标记 discarded（用户手工修改覆盖自动化待推旧值）。"""
    if not rows:
        return 0
    ids = [int(r["id"]) for r in rows]
    with db.transaction() as conn:
        q = ",".join("?" for _ in ids)
        cur = conn.execute(
            f"UPDATE online_outbox SET state='discarded', last_error='superseded_by_manual', updated_at=? WHERE id IN ({q}) "
            f"AND state IN ('pending','failed','needs_attention')",
            (ts_ms, *ids),
        )
        return int(cur.rowcount or 0)


def invalidate_pending_for_manual(db: Any, method: str, path: str, body: Any = None) -> int:
    """用户手工编辑（/api 直写线上）成功后调用：作废同一行相关的自动化待推 outbox 旧值。

    返回作废（discarded）的行数。任何异常都吞掉（绝不影响手工保存的响应）。
    path 形如 `/v1/sources/<sid>/translations`、`/v1/translations/<tid>`、`/v1/sources/<sid>`、
    `/v1/files/<fid>/sources`、`/v1/projects/<pid>/typeset-fonts`（已去掉 /api 与 api_prefix）。
    """
    try:
        import re as _re
        m = str(method or "").upper()
        path = str(path or "").split("?", 1)[0].rstrip("/")
        if not path.startswith("/v1/"):
            return 0
        try:
            exists = db.query_one("SELECT 1 AS x FROM sqlite_master WHERE type='table' AND name='online_outbox'")
        except Exception:  # noqa: BLE001
            exists = None
        if not exists:
            return 0
        ts = int(time.time() * 1000)
        body = body if isinstance(body, dict) else {}

        def rows_by_kind_ref(kinds: tuple[str, ...], ref: str) -> list[Any]:
            q = ",".join("?" for _ in kinds)
            return list(db.query_all(
                f"SELECT id FROM online_outbox WHERE kind IN ({q}) AND ref = ? AND state IN ('pending','failed','needs_attention')",
                (*kinds, ref),
            ))

        # 1) POST /v1/sources/<sid>/translations  用户手工保存译文
        mm = _re.match(r"^/v1/sources/([^/]+)/translations$", path)
        if mm and m == "POST":
            sid = mm.group(1)
            target = str(body.get("target_id") or body.get("targetId") or "")
            rows = rows_by_kind_ref(("translation",), sid)
            if target:
                # 只作废同目标语言的自动化译文待推行（如果 target_language 已存 online target id）
                rows = [r for r in rows if True]  # target_language 列在不同版本可能为空；保守按 ref 作废（同源多语言各自 target 列匹配）
                rows2 = list(db.query_all(
                    "SELECT id FROM online_outbox WHERE kind='translation' AND ref=? AND (target_language=? OR target_language='' OR target_language IS NULL) "
                    "AND state IN ('pending','failed','needs_attention')",
                    (sid, target),
                ))
                rows = rows2 or rows
            return _discard_outbox_rows(db, rows, ts)

        # 2) PUT /v1/translations/<tid>  用户手工校对/选定/改译文
        mm = _re.match(r"^/v1/translations/([^/]+)$", path)
        if mm and m in ("PUT", "PATCH"):
            tid = mm.group(1)
            rows = rows_by_kind_ref(("proofread", "translation"), tid)
            # 若知道 tid → 本地 slid → online sid，也作废该源该语言的 translation 待推行
            try:
                srow = db.query_one(
                    "SELECT t.slid, t.target_language FROM translation t WHERE t.sid = ? LIMIT 1", (tid,)
                )
                if srow is None:
                    mrow = db.query_one("SELECT local_tlid FROM online_translation_map WHERE online_tid = ?", (tid,))
                    if mrow is not None:
                        srow = db.query_one("SELECT slid, target_language FROM translation WHERE tlid = ?", (str(mrow["local_tlid"]),))
                if srow is not None:
                    ssrc = db.query_one(
                        "SELECT m.online_sid AS osid FROM online_source_map m WHERE m.local_slid = ? "
                        "UNION ALL SELECT s.sid AS osid FROM source s WHERE s.slid = ? LIMIT 1",
                        (str(srow["slid"]), str(srow["slid"])),
                    )
                    if ssrc is not None and ssrc["osid"]:
                        rows += rows_by_kind_ref(("translation",), str(ssrc["osid"]))
            except Exception:  # noqa: BLE001
                pass
            # 去重
            seen = set(); uniq = []
            for r in rows:
                if int(r["id"]) not in seen:
                    seen.add(int(r["id"])); uniq.append(r)
            return _discard_outbox_rows(db, uniq, ts)

        # 3) PUT /v1/sources/<sid> 用户手工改原文/框/几何
        mm = _re.match(r"^/v1/sources/([^/]+)$", path)
        if mm and m in ("PUT", "PATCH"):
            sid = mm.group(1)
            rows = rows_by_kind_ref(("source", "source_delete"), sid)
            # 用户手工改了这个框 → 取消自动化对该框的待删除
            return _discard_outbox_rows(db, rows, ts)

        # 4) DELETE /v1/sources/<sid> 用户手工删框
        if mm and m == "DELETE":
            sid = mm.group(1)
            rows = rows_by_kind_ref(("source", "source_delete"), sid)
            rows += rows_by_kind_ref(("translation",), sid)
            # proofread rows ref=translation tid（该源的全部译文）→ 通过本地映射找
            try:
                for srow in db.query_all(
                    "SELECT t.sid AS tid FROM translation t WHERE t.slid IN ("
                    "SELECT local_slid FROM online_source_map WHERE online_sid = ? UNION SELECT slid FROM source WHERE sid = ?)",
                    (sid, sid),
                ):
                    if srow["tid"]:
                        rows += rows_by_kind_ref(("proofread",), str(srow["tid"]))
            except Exception:  # noqa: BLE001
                pass
            # typeset pending payload items 中若含该 source_id → 从 payload 中剔除；空则作废
            try:
                tf_rows = list(db.query_all(
                    "SELECT id, payload_json FROM online_outbox WHERE kind='typeset' AND state IN ('pending','failed','needs_attention')"
                ))
                for r in tf_rows:
                    payload = json.loads(r["payload_json"] or "{}")
                    items = payload.get("items") if isinstance(payload, dict) else None
                    if isinstance(items, list) and any(str(it.get("source_id")) == sid for it in items if isinstance(it, dict)):
                        payload["items"] = [it for it in items if str(it.get("source_id")) != sid]
                        if payload["items"]:
                            with db.transaction() as conn:
                                conn.execute("UPDATE online_outbox SET payload_json=?, updated_at=? WHERE id=?", (json.dumps(payload, ensure_ascii=False), ts, r["id"]))
                        else:
                            rows.append(r)
            except Exception:  # noqa: BLE001
                pass
            seen = set(); uniq = []
            for r in rows:
                if int(r["id"]) not in seen:
                    seen.add(int(r["id"])); uniq.append(r)
            return _discard_outbox_rows(db, uniq, ts)

        # 5) PATCH /v1/files/<fid>/sources  用户手工选定/勾选
        mm = _re.match(r"^/v1/files/([^/]+)/sources$", path)
        if mm and m in ("PATCH", "PUT"):
            return _discard_outbox_rows(db, rows_by_kind_ref(("selection",), mm.group(1)), ts)

        # 6) PUT/POST /v1/projects/<pid>/typeset-fonts  用户手工嵌字字体选择
        mm = _re.match(r"^/v1/projects/([^/]+)/typeset-fonts$", path)
        if mm and m in ("PUT", "POST"):
            pid = mm.group(1)
            target = str(body.get("target_id") or body.get("targetId") or "")
            rows = []
            for r in db.query_all(
                "SELECT id, ref, payload_json FROM online_outbox WHERE project_id=? AND kind='typeset' AND state IN ('pending','failed','needs_attention')",
                (pid,),
            ):
                if not target or str(r["ref"]) == target or target in str(r["payload_json"] or ""):
                    rows.append(r)
            return _discard_outbox_rows(db, rows, ts)
        return 0
    except Exception:  # noqa: BLE001 - 手工保存绝不受影响
        return 0


# ---------------------------------------------------------------------------
# /api 直写线上的「自身写入」记录（self-write echo 抑制；task-104）
# ---------------------------------------------------------------------------
def ensure_manual_write_table(db: Any) -> bool:
    """幂等确保 add-only 表 online_manual_write 存在（不 bump user_version）；失败返回 False。"""
    try:
        with db.transaction() as conn:
            conn.execute(MANUAL_WRITE_TABLE_SQL)
        return True
    except Exception:  # noqa: BLE001
        logger.debug("ensure online_manual_write failed", exc_info=True)
        return False


def _safe_one(db: Any, sql: str, params: tuple[Any, ...] = ()) -> Any:
    """缺表/缺列/旧库异常时返回 None（self-write 记录绝不影响主流程）。"""
    try:
        return db.query_one(sql, params)
    except Exception:  # noqa: BLE001
        return None


def _online_pid_for_local(db: Any, local_pid: str | None) -> str | None:
    """本地项目 id → 线上项目 id：online_project_map 优先，project.sid 兜底。"""
    if not local_pid:
        return None
    row = _safe_one(db, "SELECT online_pid FROM online_project_map WHERE local_pid = ?", (str(local_pid),))
    if row is not None and row["online_pid"]:
        return str(row["online_pid"])
    row = _safe_one(db, "SELECT sid FROM project WHERE pid = ? AND sid IS NOT NULL AND sid != ''", (str(local_pid),))
    if row is not None and row["sid"]:
        return str(row["sid"])
    return None


def _local_pid_for_local_file(db: Any, local_fid: str | None) -> str | None:
    if not local_fid:
        return None
    row = _safe_one(db, "SELECT pid FROM file WHERE fid = ?", (str(local_fid),))
    return str(row["pid"]) if row is not None and row["pid"] else None


def _online_pid_for_file(db: Any, online_fid: str) -> str | None:
    row = _safe_one(db, "SELECT online_pid FROM online_file_map WHERE online_fid = ?", (online_fid,))
    if row is not None and row["online_pid"]:
        return str(row["online_pid"])
    # 兜底：本地 file.sid = 线上 file id（上传项目/旧式镜像）→ project.sid / online_project_map
    row = _safe_one(db, "SELECT pid FROM file WHERE sid = ?", (online_fid,))
    return _online_pid_for_local(db, str(row["pid"])) if row is not None else None


def _online_pid_for_source(db: Any, online_sid: str) -> str | None:
    # 镜像主路径：online_source_map(online_sid → local_slid, online_fid) → online_file_map.online_pid
    row = _safe_one(db, "SELECT local_slid, online_fid FROM online_source_map WHERE online_sid = ?", (online_sid,))
    if row is not None:
        if row["online_fid"]:
            pid = _online_pid_for_file(db, str(row["online_fid"]))
            if pid:
                return pid
        srow = _safe_one(db, "SELECT fid FROM source WHERE slid = ?", (str(row["local_slid"] or ""),))
        pid = _online_pid_for_local(db, _local_pid_for_local_file(db, srow["fid"] if srow is not None else None))
        if pid:
            return pid
    # 兜底：本地 source.sid = 线上 source id（上传项目/旧式镜像）
    srow = _safe_one(db, "SELECT fid FROM source WHERE sid = ?", (online_sid,))
    return _online_pid_for_local(db, _local_pid_for_local_file(db, srow["fid"] if srow is not None else None))


def _online_pid_for_translation(db: Any, online_tid: str) -> str | None:
    # 镜像主路径：online_translation_map(online_tid → local_tlid) → translation.slid → source → file → 本地项目
    row = _safe_one(db, "SELECT local_tlid FROM online_translation_map WHERE online_tid = ?", (online_tid,))
    if row is not None:
        trow = _safe_one(db, "SELECT slid FROM translation WHERE tlid = ?", (str(row["local_tlid"] or ""),))
        if trow is not None:
            srow = _safe_one(db, "SELECT fid FROM source WHERE slid = ?", (str(trow["slid"] or ""),))
            pid = _online_pid_for_local(db, _local_pid_for_local_file(db, srow["fid"] if srow is not None else None))
            if pid:
                return pid
    # 兜底：本地 translation.sid = 线上 translation id（上传项目/旧式镜像）
    trow = _safe_one(db, "SELECT slid FROM translation WHERE sid = ?", (online_tid,))
    if trow is not None:
        srow = _safe_one(db, "SELECT fid FROM source WHERE slid = ?", (str(trow["slid"] or ""),))
        return _online_pid_for_local(db, _local_pid_for_local_file(db, srow["fid"] if srow is not None else None))
    return None


def _resolve_online_project_for_manual_write(db: Any, path: str) -> str | None:
    """从已去掉 /api 与 api_prefix 的路径解析线上项目 id（解析不到 → None）。"""
    clean = str(path or "").split("?", 1)[0].rstrip("/") or "/"
    m = _PROJECT_PATH_RE.match(clean)
    if m:
        return m.group(1)
    m = _FILE_PATH_RE.match(clean)
    if m:
        return _online_pid_for_file(db, m.group(1))
    m = _SOURCE_PATH_RE.match(clean)
    if m:
        return _online_pid_for_source(db, m.group(1))
    m = _TRANSLATION_PATH_RE.match(clean)
    if m:
        return _online_pid_for_translation(db, m.group(1))
    return None


def record_online_manual_write(db: Any, method: str, path: str) -> str | None:
    """记录一次成功的 /api 手工写线上（供 pull_sync 的 self-write grace 抑制自身回声）。

    仅 POST/PUT/PATCH/DELETE 生效；path 为已去掉 /api 与 api_prefix 的 rest_path
    （如 `/v1/sources/<sid>`、`/v1/translations/<tid>`、`/v1/files/<fid>/sources`、
    `/v1/projects/<pid>/typeset-fonts`）。线上项目 id 由路径解析：
    `/v1/projects/<pid>...` 直接取 pid；`/v1/files/<fid>...`、`/v1/sources/<sid>...`、
    `/v1/translations/<tid>...` 经 online_*_map 镜像映射（并兼容本地 file/source/translation
    的 `.sid` 兜底）。写入 `online_manual_write(online_pid PK, last_write_at ms, method, path)`，
    同一项目只保留最新一条。成功返回解析到的 online_pid；非写方法/解析不到/任何异常返回 None
    （绝不抛出——手工保存响应不受影响）。
    """
    try:
        m = str(method or "").upper()
        if m not in _MANUAL_WRITE_METHODS:
            return None
        clean = str(path or "").split("?", 1)[0].rstrip("/") or "/"
        if not clean.startswith("/v1/"):
            return None
        # 先确保 add-only 表存在（旧库首次手工写入时自动补表；幂等）
        with db.transaction() as conn:
            conn.execute(MANUAL_WRITE_TABLE_SQL)
        online_pid = _resolve_online_project_for_manual_write(db, clean)
        if not online_pid:
            return None
        ts = int(time.time() * 1000)
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO online_manual_write(online_pid, last_write_at, method, path) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(online_pid) DO UPDATE SET "
                "last_write_at = MAX(online_manual_write.last_write_at, excluded.last_write_at), "
                "method = excluded.method, path = excluded.path",
                (online_pid, ts, m, clean[:500]),
            )
        return online_pid
    except Exception:  # noqa: BLE001 - 手工保存绝不受影响
        logger.debug("record_online_manual_write failed (%s %s)", method, path, exc_info=True)
        return None


class OnlineOutboxWorker:
    """在线项目自动化产物 outbox：单线程 + 限速 + 指数退避重试；状态可查。"""

    def __init__(
        self,
        db: Database,
        *,
        provider: OnlineProvider,
        throttle_config: ThrottleConfig | None = None,
        throttle: Any = None,
        clock: Callable[[float], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        poll_interval_s: float = 0.15,
        retry_backoff_s: tuple[float, ...] = (2.0, 5.0, 15.0, 30.0, 60.0, 120.0),
        max_attempts: int | None = None,
    ):
        self.db = db
        self.provider = provider
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        self.poll_interval_s = float(poll_interval_s)
        self.retry_backoff_s = tuple(retry_backoff_s)
        self.max_attempts = max(1, int(max_attempts or 5))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        with self.db.transaction() as conn:
            conn.executescript(CREATE_TABLE_SQL)
        self.throttle = throttle if throttle is not None else get_automation_throttle()
        if throttle_config is not None:
            self.throttle.configure(throttle_config)

    def now_ms(self) -> int:
        return int(float(self._clock()) * 1000)

    # ---------- lifecycle ----------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="moeflow-online-outbox", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ---------- enqueue ----------
    def enqueue(
        self,
        project_id: str,
        *,
        kind: str,
        ref: str,
        payload: dict[str, Any],
        target_language: str = "",
        source: str = "automation",
    ) -> dict[str, Any]:
        if kind not in PUSH_KINDS:
            raise ApiError(422, "ONLINE_OUTBOX_KIND", f"不支持的在线产物类型: {kind}", kind=kind)
        ref = str(ref or "").strip()
        if not ref:
            raise ApiError(422, "ONLINE_OUTBOX_REF", "ref 不能为空", kind=kind)
        ts = self.now_ms()
        payload_json = json.dumps(payload or {}, ensure_ascii=False)
        with self._lock, self.db.transaction() as conn:
            row = conn.execute(
                "SELECT id FROM online_outbox WHERE project_id = ? AND kind = ? AND ref = ? "
                "AND target_language = ? AND state IN ('pending','needs_attention','failed') ORDER BY id DESC LIMIT 1",
                (project_id, kind, ref, target_language),
            ).fetchone()
            if row is not None:
                # 同一 (project, kind, ref, lang) 的待推项合并：覆盖 payload，重置失败状态
                conn.execute(
                    "UPDATE online_outbox SET payload_json = ?, state = 'pending', next_retry_at = 0, "
                    "last_error = NULL, updated_at = ? WHERE id = ?",
                    (payload_json, ts, row["id"]),
                )
                row_id = row["id"]
            else:
                cur = conn.execute(
                    "INSERT INTO online_outbox(project_id, target_language, kind, ref, payload_json, source, "
                    "state, attempts, next_retry_at, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, 0, ?, ?)",
                    (project_id, target_language or "", kind, ref, payload_json, source or "automation", ts, ts),
                )
                row_id = int(cur.lastrowid)
        self._wake.set()
        return self._row_view(self.db.query_one("SELECT * FROM online_outbox WHERE id = ?", (row_id,)))  # type: ignore[return-value]

    def retry(self, project_id: str | None = None, *, item_id: int | None = None) -> int:
        with self._lock, self.db.transaction() as conn:
            if item_id is not None:
                cur = conn.execute(
                    "UPDATE online_outbox SET state='pending', attempts=0, next_retry_at=0, last_error=NULL, updated_at=? "
                    "WHERE id=? AND state IN ('failed','needs_attention')", (self.now_ms(), item_id))
            elif project_id is not None:
                cur = conn.execute(
                    "UPDATE online_outbox SET state='pending', attempts=0, next_retry_at=0, last_error=NULL, updated_at=? "
                    "WHERE project_id=? AND state IN ('failed','needs_attention')", (self.now_ms(), project_id))
            else:
                cur = conn.execute(
                    "UPDATE online_outbox SET state='pending', attempts=0, next_retry_at=0, last_error=NULL, updated_at=? "
                    "WHERE state IN ('failed','needs_attention')", (self.now_ms(),))
            count = int(cur.rowcount or 0)
        if count:
            self._wake.set()
        return count

    def discard(self, project_id: str | None = None, *, item_id: int | None = None) -> int:
        with self._lock, self.db.transaction() as conn:
            if item_id is not None:
                cur = conn.execute(
                    "UPDATE online_outbox SET state='discarded', updated_at=? WHERE id=? AND state IN ('pending','failed','needs_attention')",
                    (self.now_ms(), item_id))
            elif project_id is not None:
                cur = conn.execute(
                    "UPDATE online_outbox SET state='discarded', updated_at=? WHERE project_id=? AND state IN ('pending','failed','needs_attention')",
                    (self.now_ms(), project_id))
            else:
                cur = conn.execute(
                    "UPDATE online_outbox SET state='discarded', updated_at=? WHERE state IN ('pending','failed','needs_attention')",
                    (self.now_ms(),))
            return int(cur.rowcount or 0)

    def recover_inflight(self) -> int:
        """启动时把上次崩溃遗留的 inflight 行放回 pending。"""
        with self._lock, self.db.transaction() as conn:
            cur = conn.execute(
                "UPDATE online_outbox SET state='pending', next_retry_at=0, updated_at=? WHERE state='inflight'", (self.now_ms(),))
            return int(cur.rowcount or 0)

    # ---------- views ----------
    @staticmethod
    def _row_view(row: Any) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        raw = data.pop("payload_json", None) or "{}"
        try:
            data["payload"] = json.loads(raw)
        except Exception:  # noqa: BLE001
            data["payload"] = {}
        data["next_retry_at_iso"] = _utc_iso(int(data.get("next_retry_at") or 0)) if data.get("next_retry_at") else None
        return data

    def list_items(self, project_id: str | None = None, *, include_done: bool = False, limit: int = 100) -> list[dict[str, Any]]:
        sql = "SELECT * FROM online_outbox WHERE 1=1"
        args: list[Any] = []
        if project_id:
            sql += " AND project_id = ?"
            args.append(project_id)
        if not include_done:
            sql += " AND state NOT IN ('done','discarded')"
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(max(1, int(limit)))
        return [self._row_view(r) for r in self.db.query_all(sql, args)]  # type: ignore[misc]

    def status(self, project_id: str | None = None) -> dict[str, Any]:
        where = " WHERE project_id = ?" if project_id else ""
        args = (project_id,) if project_id else ()
        counts: dict[str, int] = {}
        try:
            for row in self.db.query_all(f"SELECT state, COUNT(*) AS n FROM online_outbox{where} GROUP BY state", args):
                counts[str(row["state"])] = int(row["n"])
        except Exception as exc:  # noqa: BLE001 - 表未建等
            logger.debug("online_outbox status: %s", exc)
        pending = counts.get("pending", 0)
        failed = counts.get("failed", 0)
        needs = counts.get("needs_attention", 0)
        state = "inflight" if counts.get("inflight", 0) > 0 else (
            "pending" if pending > 0 else ("failed" if failed > 0 or needs > 0 else "idle"))
        items = self.list_items(project_id, include_done=False, limit=60)
        return {
            "state": state,
            "running": self.running(),
            "counts": {
                "queued": pending,
                "inflight": counts.get("inflight", 0),
                "done": counts.get("done", 0),
                "failed": failed,
                "needs_attention": needs,
                "discarded": counts.get("discarded", 0),
            },
            "items": items,
            "throttle": self.throttle.status(),
            "max_attempts": self.max_attempts,
        }

    # ---------- worker ----------
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self._drain_once()
            except Exception as exc:  # noqa: BLE001 - worker 不因单次异常退出
                logger.warning("online outbox worker 异常: %s", exc)
                worked = False
            if not worked:
                self._wake.wait(self.poll_interval_s)
                self._wake.clear()

    def _drain_once(self) -> bool:
        """取一条到期 pending → 限速器放行 → 推线上 → 回写状态。"""
        now = self.now_ms()
        row = self.db.query_one(
            "SELECT * FROM online_outbox WHERE state='pending' AND next_retry_at <= ? ORDER BY id LIMIT 1", (now,)
        )
        if row is None:
            return False
        with self._lock, self.db.transaction() as conn:
            cur = conn.execute(
                "UPDATE online_outbox SET state='inflight', updated_at=? WHERE id=? AND state='pending'", (now, row["id"])
            )
            if int(cur.rowcount or 0) == 0:
                return False
        done = threading.Event()
        outcome: dict[str, Any] = {}

        def push() -> None:
            try:
                outcome["value"] = self._push(self.db.query_one("SELECT * FROM online_outbox WHERE id = ?", (row["id"],)))
            except BaseException as exc:  # noqa: BLE001 - 交给 _mark_failed 记录
                outcome["error"] = exc
            finally:
                done.set()

        # 显式拉起限速器的后台线程（配置里 auto_start=False 时 submit 不会自启）
        if not self.throttle._auto_start and not self.throttle._pump_started:
            self.throttle._ensure_worker_pump()
        self.throttle.submit(push, kind="online_%s" % row["kind"], label="%s:%s" % (row["kind"], row["ref"]))
        while not done.wait(0.02):
            if self._stop.is_set():
                # 停止时任务可能仍由 throttle 处理；不在此处改状态（下次 start 调 recover_inflight）
                return False
        if "error" in outcome:
            self._mark_failed(row, outcome["error"])
        else:
            self._mark_done(row, outcome.get("value"))
        return True

    def _push(self, row: Any) -> Any:
        if row is None:
            return {"remote_id": None}
        kind = str(row["kind"])
        pid = str(row["project_id"])
        ref = str(row["ref"])
        payload = json.loads(row["payload_json"] or "{}")
        if kind == "translation":
            # 线上：POST /v1/sources/<source_id>/translations {content, target_id}；若带校对/选定则再 PUT /v1/translations/<id>
            body = {"content": str(payload.get("content") or ""),
                    "target_id": str(payload.get("target_id") or payload.get("targetId") or "")}
            resp = self.provider.request_json("POST", f"/v1/sources/{ref}/translations", body)
            remote_id = resp.get("id") if isinstance(resp, dict) else None
            if not remote_id and isinstance(resp, dict) and isinstance(resp.get("translation"), dict):
                remote_id = resp["translation"].get("id")
            extra = {k: payload[k] for k in ("proofread_content", "selected") if k in payload}
            if remote_id and extra:
                self.provider.request_json("PUT", f"/v1/translations/{remote_id}", extra)
            return {"remote_id": remote_id}
        if kind == "proofread":
            body = {k: payload[k] for k in ("proofread_content", "selected", "content") if k in payload}
            resp = self.provider.request_json("PUT", f"/v1/translations/{ref}", body if body else payload)
            return {"remote_id": ref if not isinstance(resp, dict) else (resp.get("id") or ref)}
        if kind == "source":
            body = {k: payload[k] for k in ("content", "x", "y", "position_type", "vertices") if k in payload}
            resp = self.provider.request_json("PUT", f"/v1/sources/{ref}", body if body else payload)
            return {"remote_id": ref if not isinstance(resp, dict) else (resp.get("id") or ref)}
        if kind == "typeset":
            # 字体识别/嵌字选择结果：PUT /v1/projects/<pid>/typeset-fonts {target_id, items:[{source_id, ...choice}]}
            self.provider.request_json("PUT", f"/v1/projects/{pid}/typeset-fonts", payload)
            return {"remote_id": None}
        if kind == "selection":
            items = payload.get("items") if isinstance(payload, dict) else payload
            self.provider.request_json("PATCH", f"/v1/files/{ref}/sources", items)
            return {"remote_id": None}
        if kind == "source_delete":
            # 覆盖重跑：删除线上旧框（translations 随服务端级联删除）
            try:
                self.provider.request_json("DELETE", f"/v1/sources/{ref}")
            except OnlineHttpError as exc:
                if int(getattr(exc, "status", 0) or 0) == 404:
                    return {"remote_id": None}  # 已被删（幂等）
                raise
            self._forget_online_source(ref)
            return {"remote_id": None}
        if kind == "source_create":
            # 新框：POST /v1/files/<online_fid>/sources → PUT vertices → 每语言 POST translation → 字体选择 → 回填映射
            online_fid = str(payload.get("online_fid") or "")
            if not online_fid:
                raise OnlineHttpError("MISSING_ONLINE_FID", "source_create 缺少 online_fid", 400)
            local_slid = str(row["ref"])
            # 幂等/断点续传：若上次已创建成功（映射已写）→ 复用 online_sid，不再重复建框
            online_sid = None
            try:
                mrow = self.db.query_one("SELECT online_sid FROM online_source_map WHERE local_slid = ? LIMIT 1", (local_slid,))
                if mrow is not None and mrow["online_sid"]:
                    online_sid = str(mrow["online_sid"])
            except Exception:  # noqa: BLE001
                online_sid = None
            if not online_sid:
                created = self.provider.request_json("POST", f"/v1/files/{online_fid}/sources", {
                    "content": str(payload.get("content") or ""), "x": float(payload.get("x") or 0.0), "y": float(payload.get("y") or 0.0),
                    "position_type": int(payload.get("position_type") or 1),
                })
                online_sid = created.get("id") if isinstance(created, dict) else None
                if not online_sid and isinstance(created, dict) and isinstance(created.get("source"), dict):
                    online_sid = created["source"].get("id")
                if not online_sid:
                    raise OnlineHttpError("NO_SOURCE_ID", f"创建原文未返回 id: {str(created)[:200]}", 502)
                verts = payload.get("vertices") or []
                if verts:
                    try:
                        self.provider.request_json("PUT", f"/v1/sources/{online_sid}", {"vertices": [float(v) for v in verts]})
                    except OnlineHttpError:
                        self._forget_online_source(online_sid, delete=False)
                        raise
                # 建好即写映射（后续步骤失败重试时不会重复建框）
                self._remember_online_source(online_sid, local_slid, online_fid, pid)
            for tr in (payload.get("translations") or []):
                try:
                    body = {"content": str(tr.get("content") or ""), "target_id": str(tr.get("target_id") or "")}
                    resp = self.provider.request_json("POST", f"/v1/sources/{online_sid}/translations", body)
                    remote_tid = resp.get("id") if isinstance(resp, dict) else None
                    if not remote_tid and isinstance(resp, dict) and isinstance(resp.get("translation"), dict):
                        remote_tid = resp["translation"].get("id")
                    if remote_tid:
                        extra = {k: tr[k] for k in ("proofread_content", "selected") if k in tr}
                        if extra:
                            self.provider.request_json("PUT", f"/v1/translations/{remote_tid}", extra)
                        local_tlid = tr.get("tlid")
                        if local_tlid:
                            with self.db.transaction() as conn:
                                conn.execute("UPDATE translation SET sid = ?, dirty = 0, updated_at = ? WHERE tlid = ?", (str(remote_tid), self.now_ms(), str(local_tlid)))
                            try:
                                with self.db.transaction() as conn:
                                    conn.execute("INSERT OR REPLACE INTO online_translation_map(online_tid, local_tlid, target_id, created_at) VALUES (?, ?, ?, ?)", (str(remote_tid), str(local_tlid), str(tr.get("target_id") or ""), self.now_ms()))
                            except Exception:  # noqa: BLE001
                                pass
                except OnlineHttpError:
                    # 某语言译文失败：保留该译文 dirty，下次 sync-local 再入队（源映射已建立）
                    raise
            # 新框的字体选择/识别结果（typeset_font）随框一起推
            tf_items = payload.get("typeset") or []
            if isinstance(tf_items, list) and tf_items:
                by_tid: dict[str, list[dict[str, Any]]] = {}
                tf_ids: list[str] = []
                for it in tf_items:
                    if not isinstance(it, dict):
                        continue
                    tid = str(it.get("target_id") or "")
                    if not tid:
                        continue
                    by_tid.setdefault(tid, []).append({
                        "source_id": str(online_sid),
                        "original_text": str(it.get("original_text") or ""),
                        "original_family_key": it.get("original_family_key"),
                        "original_dsig": it.get("original_dsig"),
                        "original_auto": bool(it.get("original_auto")),
                        "weight": str(it.get("weight") or "R"),
                        "replacement_family_key": it.get("replacement_family_key"),
                        "replacement_dsig": it.get("replacement_dsig"),
                        "replacement_weight": it.get("replacement_weight"),
                        "replacement_manual": bool(it.get("replacement_manual")),
                    })
                    if it.get("tlfid"):
                        tf_ids.append(str(it["tlfid"]))
                for tid, items in by_tid.items():
                    self.provider.request_json("PUT", f"/v1/projects/{pid}/typeset-fonts", {"target_id": tid, "items": items})
                if tf_ids:
                    with self.db.transaction() as conn:
                        for tlfid in tf_ids:
                            conn.execute("UPDATE typeset_font SET dirty = 0 WHERE tlfid = ?", (tlfid,))
            with self.db.transaction() as conn:
                conn.execute("UPDATE source SET dirty = 0, updated_at = ? WHERE slid = ?", (self.now_ms(), local_slid))
            return {"remote_id": str(online_sid)}
        raise OnlineHttpError("UNKNOWN_KIND", f"未知 kind {kind}", 400)

    def _remember_online_source(self, online_sid: str, local_slid: str, online_fid: str, online_pid: str) -> None:
        try:
            from .online_bridge import ensure_tables as _ensure_bridge  # noqa: PLC0415
            _ensure_bridge(self.db)
        except Exception:  # noqa: BLE001
            pass
        with self.db.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO online_source_map(online_sid, local_slid, online_fid, created_at) VALUES (?, ?, ?, ?)", (online_sid, local_slid, online_fid, self.now_ms()[:] if False else self.now_ms()))
            try:
                conn.execute("UPDATE source SET sid = ? WHERE slid = ? AND (sid IS NULL OR sid = '')", (online_sid, local_slid))
            except Exception:  # noqa: BLE001
                pass

    def _forget_online_source(self, online_sid: str) -> None:
        try:
            with self.db.transaction() as conn:
                conn.execute("DELETE FROM online_source_map WHERE online_sid = ?", (online_sid,))
        except Exception:  # noqa: BLE001
            pass

    def _mark_done(self, row: Any, value: Any) -> None:
        remote = value.get("remote_id") if isinstance(value, dict) else (value if isinstance(value, str) else None)
        ts = self.now_ms()
        with self._lock, self.db.transaction() as conn:
            conn.execute(
                "UPDATE online_outbox SET state='done', remote_id=?, last_error=NULL, updated_at=?, sent_at=? WHERE id=?",
                (str(remote) if remote is not None else None, ts, ts, row["id"]),
            )

    def _mark_failed(self, row: Any, exc: BaseException) -> None:
        ts = self.now_ms()
        status = int(getattr(exc, "status", 0) or 0)
        retryable = bool(getattr(exc, "retryable", True))
        error_text = f"{type(exc).__name__}: {exc}"[:500]
        # task-294：权限类错误（web 线上 NoPermissionError：HTTP 400 + body code=103；或 403；401 登录失效）给出中文可读错误
        detail = getattr(exc, "detail", None)
        body_code = detail.get("code") if isinstance(detail, dict) else None
        err_name = str(detail.get("error") or "") if isinstance(detail, dict) else ""
        raw_msg = ""
        if isinstance(detail, dict):
            m = detail.get("message")
            if isinstance(m, str):
                raw_msg = m
            elif isinstance(m, dict):
                raw_msg = "；".join(str(x) for v in m.values() for x in (v if isinstance(v, list) else [v]))
        if status == 401 or err_name in ("AuthFailedError", "TokenExpiredError"):
            error_text = "登录已过期或无权限（401）：" + (raw_msg or str(detail or error_text))[:300]
        elif status == 403 or body_code == 103 or err_name in ("NoPermissionError", "PermissionError"):
            error_text = "无权限（403）：" + (raw_msg or "当前账号没有执行此自动化写回操作的权限")[:300]
        attempts = int(row["attempts"] or 0) + 1
        limit = self.max_attempts
        with self._lock, self.db.transaction() as conn:
            if retryable and attempts < limit:
                delay = self.retry_backoff_s[min(attempts - 1, len(self.retry_backoff_s) - 1)]
                conn.execute(
                    "UPDATE online_outbox SET state='pending', attempts=?, next_retry_at=?, last_error=?, updated_at=? WHERE id=?",
                    (attempts, ts + int(delay * 1000), error_text, ts, row["id"]),
                )
            elif retryable:
                conn.execute(
                    "UPDATE online_outbox SET state='failed', attempts=?, next_retry_at=0, last_error=?, updated_at=? WHERE id=?",
                    (attempts, error_text, ts, row["id"]),
                )
            else:
                conn.execute(
                    "UPDATE online_outbox SET state='needs_attention', attempts=?, next_retry_at=0, last_error=?, updated_at=? WHERE id=?",
                    (attempts, error_text, ts, row["id"]),
                )


# ---------------------------------------------------------------------------
# HTTP 端点（/local/v1/online/*）
# ---------------------------------------------------------------------------
def _worker(request: Request) -> OnlineOutboxWorker:
    worker = getattr(request.app.state, "online_outbox", None)
    if worker is None:
        provider = getattr(request.app.state, "online_provider", None)
        if provider is None:
            provider = OnlineProvider(request.app)
            request.app.state.online_provider = provider
        worker = OnlineOutboxWorker(request.app.state.db, provider=provider)
        request.app.state.online_outbox = worker
        # 非 auto_start 场景（测试/惰性）由本 worker 自己拉起后台线程
        worker.start()
    return worker


class TranslationItem(BaseModel):
    source_id: str
    content: str = ""
    translation_id: str | None = None


class TranslationBatchIn(BaseModel):
    target_id: str = ""
    items: list[TranslationItem] = Field(default_factory=list)
    source: str = "automation"


class SourceItem(BaseModel):
    source_id: str
    data: dict[str, Any] = Field(default_factory=dict)


class SourceBatchIn(BaseModel):
    items: list[SourceItem] = Field(default_factory=list)
    source: str = "automation"


class ProofreadItem(BaseModel):
    translation_id: str
    proofread_content: str | None = None
    selected: bool | None = None
    content: str | None = None


class ProofreadBatchIn(BaseModel):
    items: list[ProofreadItem] = Field(default_factory=list)
    source: str = "automation"


class TypesetBatchItem(BaseModel):
    source_id: str
    choice: dict[str, Any] = Field(default_factory=dict)


class TypesetBatchIn(BaseModel):
    target_id: str
    items: list[TypesetBatchItem] = Field(default_factory=list)
    source: str = "automation"


class SelectionBatchIn(BaseModel):
    file_id: str
    items: list[dict[str, Any]] = Field(default_factory=list)
    source: str = "automation"


def _reject_non_automation(source: str) -> None:
    if str(source or "").strip().lower() not in ("automation", "auto", "batch"):
        raise ApiError(422, "ONLINE_OUTBOX_SOURCE", "该接口只接受自动化来源；手动编辑请直接 PUT/POST /api/v1")


@router.get("/throttle", summary="自动化产物上行限速器 + outbox 全局状态")
def get_online_throttle(request: Request) -> dict[str, Any]:
    worker = _worker(request)
    status = worker.status(None)
    return {**status, "throttle": worker.throttle.status(), "outbox": status}


@router.get("/projects/{project_id}/automation/status", summary="在线项目自动化产物 outbox + 限速状态")
def online_automation_status(project_id: str, request: Request) -> dict[str, Any]:
    return _worker(request).status(project_id)


@router.post("/projects/{project_id}/automation/translations", summary="自动化译文批量入队（不直接打线上；限速逐条上推）")
def enqueue_automation_translations(project_id: str, payload: TranslationBatchIn, request: Request) -> dict[str, Any]:
    _reject_non_automation(payload.source)
    worker = _worker(request)
    queued = 0
    for item in payload.items:
        worker.enqueue(
            project_id, kind="translation", ref=item.source_id,
            payload={"content": item.content, "target_id": payload.target_id, "translation_id": item.translation_id},
            target_language=payload.target_id, source=payload.source,
        )
        queued += 1
    return {"queued": queued, "status": worker.status(project_id)}


@router.post("/projects/{project_id}/automation/sources", summary="自动化 OCR 原文回写入队（限速）")
def enqueue_automation_sources(project_id: str, payload: SourceBatchIn, request: Request) -> dict[str, Any]:
    _reject_non_automation(payload.source)
    worker = _worker(request)
    for item in payload.items:
        worker.enqueue(project_id, kind="source", ref=item.source_id, payload=dict(item.data), source=payload.source)
    return {"queued": len(payload.items), "status": worker.status(project_id)}


@router.post("/projects/{project_id}/automation/proofreads", summary="自动化校对/选定结果入队（限速）")
def enqueue_automation_proofreads(project_id: str, payload: ProofreadBatchIn, request: Request) -> dict[str, Any]:
    _reject_non_automation(payload.source)
    worker = _worker(request)
    for item in payload.items:
        body: dict[str, Any] = {}
        if item.proofread_content is not None:
            body["proofread_content"] = item.proofread_content
        if item.selected is not None:
            body["selected"] = item.selected
        if item.content is not None:
            body["content"] = item.content
        worker.enqueue(project_id, kind="proofread", ref=item.translation_id, payload=body, source=payload.source)
    return {"queued": len(payload.items), "status": worker.status(project_id)}


@router.post("/projects/{project_id}/automation/typeset-fonts", summary="字体识别/嵌字选择结果入队（限速）")
def enqueue_automation_typeset(project_id: str, payload: TypesetBatchIn, request: Request) -> dict[str, Any]:
    _reject_non_automation(payload.source)
    worker = _worker(request)
    items = [{"source_id": it.source_id, **it.choice} for it in payload.items]
    worker.enqueue(project_id, kind="typeset", ref=payload.target_id,
                   payload={"target_id": payload.target_id, "items": items},
                   target_language=payload.target_id, source=payload.source)
    return {"queued": len(items), "status": worker.status(project_id)}


@router.post("/projects/{project_id}/automation/selection", summary="自动化批量选定结果入队（限速）")
def enqueue_automation_selection(project_id: str, payload: SelectionBatchIn, request: Request) -> dict[str, Any]:
    _reject_non_automation(payload.source)
    worker = _worker(request)
    worker.enqueue(project_id, kind="selection", ref=payload.file_id, payload={"items": payload.items}, source=payload.source)
    return {"queued": len(payload.items), "status": worker.status(project_id)}


@router.get("/projects/{project_id}/automation/items", summary="在线项目自动化 outbox 列表")
def list_automation_items(project_id: str, request: Request, include_done: bool = False, limit: int = 100) -> dict[str, Any]:
    items = _worker(request).list_items(project_id, include_done=include_done, limit=limit)
    return {"items": items, "total": len(items)}


@router.post("/projects/{project_id}/automation/retry", summary="重试失败的自动化产物（全部或指定 item_id）")
def retry_automation_items(project_id: str, request: Request, item_id: int | None = None) -> dict[str, Any]:
    worker = _worker(request)
    count = worker.retry(project_id, item_id=item_id)
    return {"retried": count, "status": worker.status(project_id)}


@router.post("/projects/{project_id}/automation/discard", summary="丢弃 pending / failed 的自动化产物（全部或指定 item_id）")
def discard_automation_items(project_id: str, request: Request, item_id: int | None = None) -> dict[str, Any]:
    worker = _worker(request)
    count = worker.discard(project_id, item_id=item_id)
    return {"discarded": count, "status": worker.status(project_id)}
