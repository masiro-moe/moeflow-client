# -*- coding: utf-8 -*-
"""术语库双向同步：本地 SQLite 为源 + ``term_outbox`` + ServerClient 调线上 A/B/C/D。

架构（P0b）：
- **写入**：本地 `/local/v1` 写操作 / auto accept → 置 ``dirty=1`` 并入队 ``term_outbox``
  （合并去抖 1.5s；仅当项目已绑定线上、或项目集已映射时入队，否则仅本地）；
- **推送** ``POST /local/v1/terms/sync``（或后台 worker 轮询）：
  - ``ts.push``：项目术语集。必要时 A2 创建（7009 → 按名称复用）；比对 ``online_edit_time``
    与线上 ``edit_time``，本地 dirty + 线上也变 → 标 ``conflict``（不静默覆盖）；否则
    A3 元信息 + A9 整集全量替换 + C2 继承勾选，成功后回填 ``online_edit_time``/``dirty=0``；
  - ``scheme.push``：项目集术语方案。C4 合并创建（来源集须已映射线上 tsid；新空方案无法
    上线，标记 failed 并提示）→ C6 全量替换（元信息 + entries + inherit）；按 ``online_edit_time``
    检测冲突；删除走 C7；
  - ``proposal.push``：候选/决策。D2 ingest（聚合）→ D4 人工修改 / D5 采纳（``skip`` 防覆盖）/
    D6 忽略；旧线上无 D 接口（404/405）→ state=``unsupported`` 降级（术语集/方案照常同步）。
- **拉取**：A1+A5（绑定项目）、C3+C5（映射项目集）、D1（候选全状态）→ 比较 ``edit_time``；
  本地干净 → 覆盖；本地 dirty 且线上也变 → 新建 ``ts.pull``/``scheme.pull`` 冲突行；
  本地 clean 且线上删除 → 软删本地并清映射；远端新增集/方案 → 建 ``online_mirror`` 镜像；
- **冲突**：``POST /local/v1/terms/conflicts/<outbox:id>:resolve`` ``{choice:"local"|"remote"|"later"}``：
  - ``local``：把本地 base 对齐当前线上（或清映射重建）→ 重新入队强推；
  - ``remote``：用冲突时保存的线上快照覆盖本地（或接受删除）；
  - ``later``：保持 conflict。
- **只本地**：未绑定项目 / 未映射项目集 / 未登录 → 纯本地，不报错；``sync-status`` 返回 ``local_only``。
- **自动触发**：写操作 debounce 入队；后台 ``TermSyncWorker`` 每 3s 处理到期 outbox、发现「已绑定 + dirty
  但还没有 outbox 行」的实体，并按 ``pull_interval_s`` 周期拉取线上修改（含网页端改词）；上传完成 /
  在线转本地后也会把该项目的术语集、候选、项目集方案与显式引用补进入口（见 ``enqueue_project_terms``）。
- **显式引用**（B2/B3）：本地 ``term_selection`` ↔ 线上 ``term-selections`` 双向同步；以
  ``term_selection_sync`` 保存上次线上快照，本地改动与线上改动并发时建 ``selection.pull`` 冲突，
  不静默覆盖；无法映射到本地的线上 id 在推送时保留，避免误删其他项目/方案的引用。
- **在线项目工作区**（``mode=mirrored`` 且 ``uploaded_local=0``）不参与本同步器：前端应直接走
  ``/api/v1`` 线上接口；本模块的 ``online_pid_for_local`` 对此类项目返回 None。

已知限制（P0）：
- 候选冲突/决策是 best-effort + LWW（线上为多端汇聚点）；D5 ``skip`` 冲突会保留本地 dirty
  并报错，不静默改本地；
- 项目迁移项目集后旧方案引用不自动清理（P1）；本地项目集映射在 journal 多目标时需人工选；
- 无三方合并：整集/整方案覆盖前只做 ``edit_time`` 冲突检测。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from ..db import now_ms
from ..upload.server import ServerClient, ServerError
from . import records as rec
from . import service as svc
from .db import (
    dumps,
    ensure_tables,
    iso_from_ms,
    loads_dict,
    loads_list,
    new_sceid,
    new_teid,
    new_tsid,
    new_tselid,
)
from .errors import CODE_REQUEST_INVALID, CODE_SYNC_CONFLICT, TermError
from .normalize import (
    DEFAULT_PROJECT_SET_ID,
    DEFAULT_TEAM_ID,
    MAX_SCHEME_ENTRIES,
    MAX_TERM_ENTRIES_PER_SET,
    ORIGINS,
)

logger = logging.getLogger("moeflow_client.terms.sync")

__all__ = [
    "DEBOUNCE_MS",
    "online_pid_for_local",
    "local_pid_for_online",
    "get_mapping",
    "list_mappings",
    "upsert_mapping",
    "delete_mapping",
    "journal_destinations",
    "backfill_project_set_online_map",
    "enqueue_term_set",
    "enqueue_term_scheme",
    "enqueue_proposals",
    "enqueue_selection",
    "enqueue_project_terms",
    "sync_status",
    "run_sync",
    "resolve_conflict",
    "terms_contexts",
    "TermSyncWorker",
]

DEBOUNCE_MS = 1500
RETRY_BACKOFF_MS = (1000, 5000, 30000, 120000, 600000)
OP_RANK = {"ts.push": 10, "scheme.push": 20, "proposal.push": 30, "selection.push": 40}
JOURNAL_FILE_NAME = "upload_journal.json"
#: 线上 D1 候选列表单页上限（线上 MAX_PROPOSAL_LIST_LIMIT=200；超限会 400/111）
PROPOSAL_PAGE_LIMIT = 200
PROPOSAL_MAX_PAGES = 200
#: 同一进程内串行执行推拉（HTTP 手动同步 / 后台 worker / 冲突解决递归），避免重复推送与游标竞态。
_SYNC_LOCK = threading.RLock()
#: 已知曾由「已修复缺陷」导致的失败（升级前遗留）；worker 启动时一次性恢复以便自动补推。
_LEGACY_FIXED_ERROR_MARKERS = (
    "limit 必须在 1~200 之间",
    "至少需要 speaker 或 addressee",
    # task-66 follow-up：D5 accept 过去未过滤空参与人 relations，导致本地已采纳候选 400/111。
    "线上候选同步失败（400/111）",
)


def _now() -> int:
    return int(now_ms())


def _iso_to_ms(value: Any) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return int(parsed.timestamp() * 1000)
    except (OverflowError, OSError, ValueError):
        return None


def _server_message(exc: ServerError) -> str:
    body = exc.body
    if isinstance(body, dict) and body.get("message"):
        return str(body["message"])
    return str(getattr(exc, "args", ["上游错误"])[0] if getattr(exc, "args", None) else "上游错误")


def _server_code(exc: ServerError) -> Any:
    if exc.code is not None:
        return exc.code
    body = exc.body
    if isinstance(body, dict):
        return body.get("code")
    return None


# =====================================================================
# 1) 项目 / 项目集映射
# =====================================================================


def _row_keys(row: Any) -> set[str]:
    try:
        return set(row.keys())
    except Exception:  # noqa: BLE001
        return set()


def _is_local_project_row(row: Any) -> bool:
    """是否为「本地项目」（在线只读镜像 mirrored 且 uploaded_local=0 → 不是）。"""
    mode = str(row["mode"] or "")
    uploaded_local = int(row["uploaded_local"] or 0) if "uploaded_local" in _row_keys(row) else 0
    if mode == "mirrored":
        return bool(uploaded_local)
    return True


def online_pid_for_local(db: Any, pid: str) -> str | None:
    """本地项目 → 线上项目 id：``origin_online_pid``（转换项目）> ``sid`` > ``online_project_map``。

    在线只读镜像（mirrored 且 uploaded_local=0）不参与术语同步 → None。
    """
    row = db.query_one("SELECT * FROM project WHERE pid = ?", (str(pid),))
    if row is None:
        return None
    if not _is_local_project_row(row):
        return None
    keys = _row_keys(row)
    mode = str(row["mode"] or "")
    origin_online_pid = str(row["origin_online_pid"] or "") if "origin_online_pid" in keys else ""
    if mode == "local_only" and origin_online_pid:
        return origin_online_pid
    sid = str(row["sid"] or "")
    if sid:
        return sid
    try:
        mapped = db.query_one("SELECT online_pid FROM online_project_map WHERE local_pid = ?", (str(pid),))
        if mapped is not None and mapped["online_pid"]:
            return str(mapped["online_pid"])
    except sqlite3.OperationalError:
        pass
    return None


def local_pid_for_online(db: Any, online_pid: str) -> str | None:
    """线上项目 id → 本地项目 id（优先本地项目；在线只读镜像兜底）。"""
    online_pid = str(online_pid or "")
    if not online_pid:
        return None
    rows: list[Any] = []
    try:
        rows = list(db.query_all("SELECT * FROM project WHERE sid = ?", (online_pid,)))
    except sqlite3.OperationalError:
        rows = []
    for row in rows:
        if _is_local_project_row(row):
            return str(row["pid"])
    try:
        for row in db.query_all("SELECT * FROM project WHERE origin_online_pid = ?", (online_pid,)):
            if _is_local_project_row(row):
                return str(row["pid"])
    except sqlite3.OperationalError:
        pass
    try:
        mapped = db.query_one("SELECT local_pid FROM online_project_map WHERE online_pid = ?", (online_pid,))
        if mapped is not None and mapped["local_pid"]:
            return str(mapped["local_pid"])
    except sqlite3.OperationalError:
        pass
    if rows:
        return str(rows[0]["pid"])
    return None


def _mapping_to_api(row: Any) -> dict[str, Any]:
    r = dict(row) if not isinstance(row, dict) else row
    return {
        "local_project_set_sid": r["local_project_set_sid"],
        "online_team_id": r["online_team_id"],
        "online_project_set_id": r["online_project_set_id"],
        "online_project_set_name": r.get("online_project_set_name"),
        "source": r.get("source") or "journal",
        "created_at": r.get("created_at"),
        "updated_at": r.get("updated_at"),
    }


def get_mapping(db: Any, project_set_sid: str) -> dict[str, Any] | None:
    ensure_tables(db)
    row = db.query_one(
        "SELECT * FROM local_project_set_online_map WHERE local_project_set_sid = ?",
        (str(project_set_sid),),
    )
    return _mapping_to_api(row) if row is not None else None


def list_mappings(db: Any) -> list[dict[str, Any]]:
    ensure_tables(db)
    rows = db.query_all("SELECT * FROM local_project_set_online_map ORDER BY updated_at DESC")
    return [_mapping_to_api(r) for r in rows]


def upsert_mapping(
    db: Any,
    project_set_sid: str,
    team_id: str,
    project_set_id: str,
    *,
    source: str = "manual",
    name: str | None = None,
) -> dict[str, Any]:
    ensure_tables(db)
    psid = str(project_set_sid or "").strip()
    team = str(team_id or "").strip()
    online_psid = str(project_set_id or "").strip()
    if not psid:
        raise TermError(422, CODE_REQUEST_INVALID, "project_set_sid 必填")
    if not team:
        raise TermError(422, CODE_REQUEST_INVALID, "team_id 必填")
    if not online_psid:
        raise TermError(422, CODE_REQUEST_INVALID, "project_set_id 必填")
    if source not in ("manual", "journal", "upload"):
        raise TermError(422, CODE_REQUEST_INVALID, "source 不合法")
    svc._assert_project_set_exists(db, psid)  # noqa: SLF001 - 同包内部复用
    now = _now()
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT * FROM local_project_set_online_map WHERE local_project_set_sid = ?", (psid,)
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO local_project_set_online_map(local_project_set_sid, online_team_id, online_project_set_id, "
                "online_project_set_name, source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (psid, team, online_psid, name, source, now, now),
            )
        else:
            conn.execute(
                "UPDATE local_project_set_online_map SET online_team_id = ?, online_project_set_id = ?, "
                "online_project_set_name = COALESCE(?, online_project_set_name), source = ?, updated_at = ? "
                "WHERE local_project_set_sid = ?",
                (team, online_psid, name, source, now, psid),
            )
    mapping = get_mapping(db, psid)
    assert mapping is not None
    return mapping


def delete_mapping(db: Any, project_set_sid: str) -> bool:
    ensure_tables(db)
    with db.transaction() as conn:
        cur = conn.execute(
            "DELETE FROM local_project_set_online_map WHERE local_project_set_sid = ?",
            (str(project_set_sid),),
        )
        return cur.rowcount > 0


def _read_journals(data_dir: Any) -> list[dict[str, Any]]:
    base = Path(str(data_dir)) / "projects"
    if not base.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(base.glob("*/" + JOURNAL_FILE_NAME)):
        try:
            data = loads_dict(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not data or data.get("version") != 1 or data.get("state") != "succeeded":
            continue
        server = data.get("server") if isinstance(data.get("server"), dict) else {}
        if not server.get("project_id"):
            continue
        dest = data.get("dest") if isinstance(data.get("dest"), dict) else {}
        team_id = str(dest.get("team_id") or "").strip()
        project_set_id = str(dest.get("project_set_id") or "").strip()
        if not team_id or not project_set_id:
            continue
        out.append(
            {
                "pid": str(data.get("pid") or path.parent.name),
                "online_pid": str(server["project_id"]),
                "team_id": team_id,
                "project_set_id": project_set_id,
            }
        )
    return out


def journal_destinations(db: Any, data_dir: Any) -> list[dict[str, Any]]:
    """读取本地项目集下已成功上传项目的 journal dest（多个 dest → ambiguous）。"""
    ensure_tables(db)
    projects = {str(r["pid"]): r for r in db.query_all("SELECT * FROM project")}
    groups: dict[str, dict[str, Any]] = {}
    for journal in _read_journals(data_dir):
        pid = journal["pid"]
        prow = projects.get(pid)
        if prow is None or not _is_local_project_row(prow):
            continue
        psid = svc.effective_project_set_id(db, pid)
        group = groups.setdefault(
            psid,
            {"local_project_set_sid": psid, "destinations": {}, "pids": []},
        )
        if pid not in group["pids"]:
            group["pids"].append(pid)
        key = (journal["team_id"], journal["project_set_id"])
        dest = group["destinations"].setdefault(
            key,
            {
                "online_team_id": journal["team_id"],
                "online_project_set_id": journal["project_set_id"],
                "pids": [],
                "project_count": 0,
            },
        )
        if pid not in dest["pids"]:
            dest["pids"].append(pid)
        dest["project_count"] = len(dest["pids"])
    out: list[dict[str, Any]] = []
    for psid in sorted(groups):
        group = groups[psid]
        destinations = [group["destinations"][k] for k in sorted(group["destinations"])]
        out.append(
            {
                "local_project_set_sid": psid,
                "pids": sorted(group["pids"]),
                "destinations": destinations,
                "ambiguous": len(destinations) > 1,
            }
        )
    return out


def backfill_project_set_online_map(db: Any, data_dir: Any) -> dict[str, Any]:
    """journal 回填项目集映射：唯一 dest 自动写入（source=journal）；多个 dest → ambiguous 不自动选；
    既有 manual 映射不被覆盖（dest 不同则记 kept_manual）。幂等。"""
    ensure_tables(db)
    groups = journal_destinations(db, data_dir)
    updated: list[str] = []
    kept_manual: list[str] = []
    ambiguous: list[dict[str, Any]] = []
    for group in groups:
        psid = group["local_project_set_sid"]
        dests = group["destinations"]
        if len(dests) != 1:
            ambiguous.append(
                {
                    "local_project_set_sid": psid,
                    "pids": group["pids"],
                    "destinations": dests,
                }
            )
            continue
        dest = dests[0]
        existing = get_mapping(db, psid)
        if existing is not None and existing["source"] == "manual":
            if (
                existing["online_team_id"] != dest["online_team_id"]
                or existing["online_project_set_id"] != dest["online_project_set_id"]
            ):
                kept_manual.append(psid)
            continue
        already = (
            existing is not None
            and existing["online_team_id"] == dest["online_team_id"]
            and existing["online_project_set_id"] == dest["online_project_set_id"]
        )
        if already:
            continue
        upsert_mapping(
            db,
            psid,
            dest["online_team_id"],
            dest["online_project_set_id"],
            source="journal",
        )
        updated.append(psid)
    return {
        "updated": updated,
        "kept_manual": kept_manual,
        "ambiguous": ambiguous,
        "destinations": groups,
    }


def _mapping_candidates(db: Any, data_dir: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for group in journal_destinations(db, data_dir):
        for dest in group["destinations"]:
            out.append(
                {
                    "local_project_set_sid": group["local_project_set_sid"],
                    "online_team_id": dest["online_team_id"],
                    "online_project_set_id": dest["online_project_set_id"],
                    "project_count": dest.get("project_count", 0),
                    "pids": dest.get("pids", []),
                }
            )
    return out


# =====================================================================
# 2) term_outbox 入队（合并去抖）
# =====================================================================


def _outbox_row_id(row: Any) -> int:
    return int(row["id"])


def _enqueue(
    db: Any,
    *,
    op: str,
    entity: str,
    entity_id: str,
    pid: str | None = None,
    local_project_set_sid: str | None = None,
    target_language: str | None = None,
    payload: dict[str, Any] | None = None,
    base_rev: str | None = None,
    debounce_ms: int = DEBOUNCE_MS,
    reset: bool = True,
) -> int | None:
    """入队/合并。``reset=False`` 用于「扫描 dirty 补入队」：已有行保持原状态/退避/冲突，
    只刷新载荷；否则每次 worker 扫描都会把 next_retry_at 推后、attempts 清零，导致自动推送永远被跳过。"""
    ensure_tables(db)
    now = _now()
    payload_json = dumps(payload or {})
    existing = db.query_one(
        "SELECT * FROM term_outbox WHERE op = ? AND entity = ? AND entity_id = ? "
        "AND state IN ('pending', 'failed', 'conflict') ORDER BY id DESC LIMIT 1",
        (op, entity, entity_id),
    )
    with db.transaction() as conn:
        if existing is not None:
            row_id = _outbox_row_id(existing)
            if str(existing["state"]) == "conflict" or not reset:
                conn.execute(
                    "UPDATE term_outbox SET payload_json = ?, base_rev = COALESCE(?, base_rev), updated_at = ?, "
                    "pid = COALESCE(?, pid), local_project_set_sid = COALESCE(?, local_project_set_sid), "
                    "target_language = COALESCE(?, target_language) WHERE id = ?",
                    (payload_json, base_rev, now, pid, local_project_set_sid, target_language, row_id),
                )
            else:
                conn.execute(
                    "UPDATE term_outbox SET state = 'pending', payload_json = ?, base_rev = COALESCE(?, base_rev), "
                    "next_retry_at = ?, updated_at = ?, last_error = NULL, conflict_json = NULL, attempts = 0, "
                    "pid = COALESCE(?, pid), local_project_set_sid = COALESCE(?, local_project_set_sid), "
                    "target_language = COALESCE(?, target_language) WHERE id = ?",
                    (
                        payload_json,
                        base_rev,
                        now + int(debounce_ms),
                        now,
                        pid,
                        local_project_set_sid,
                        target_language,
                        row_id,
                    ),
                )
            return row_id
        cur = conn.execute(
            "INSERT INTO term_outbox(op, entity, entity_id, pid, local_project_set_sid, target_language, "
            "payload_json, base_rev, state, attempts, next_retry_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)",
            (
                op,
                entity,
                entity_id,
                pid,
                local_project_set_sid,
                target_language,
                payload_json,
                base_rev,
                now + int(debounce_ms),
                now,
                now,
            ),
        )
        return int(cur.lastrowid) if cur.lastrowid is not None else None


def enqueue_term_set(db: Any, tsid: str, *, reset: bool = True) -> int | None:
    """本地术语集写后入队（仅已绑定线上项目 / 已存在线上映射时；仅本地项目不入队）。"""
    ensure_tables(db)
    row = db.query_one("SELECT * FROM term_set WHERE tsid = ?", (str(tsid),))
    if row is None or (row["origin"] or "local") != "local":
        return None
    pid = str(row["pid"])
    if online_pid_for_local(db, pid) is None and not row["online_tsid"]:
        return None
    return _enqueue(
        db,
        op="ts.push",
        entity="term_set",
        entity_id=str(tsid),
        pid=pid,
        target_language=str(row["target_language"]),
        payload={"tsid": str(tsid)},
        base_rev=row["online_edit_time"],
        reset=reset,
    )


def enqueue_term_scheme(db: Any, scid: str, *, reset: bool = True) -> int | None:
    ensure_tables(db)
    row = db.query_one("SELECT * FROM term_scheme WHERE scid = ?", (str(scid),))
    if row is None or (row["origin"] or "local") != "local":
        return None
    psid = str(row["project_set_sid"])
    if get_mapping(db, psid) is None:
        return None
    return _enqueue(
        db,
        op="scheme.push",
        entity="term_scheme",
        entity_id=str(scid),
        local_project_set_sid=psid,
        target_language=str(row["target_language"]),
        payload={"scid": str(scid)},
        base_rev=row["online_edit_time"],
        reset=reset,
    )


def enqueue_proposals(
    db: Any, pid: str, target_language: str | None = None, *, reset: bool = True
) -> list[int]:
    ensure_tables(db)
    if online_pid_for_local(db, str(pid)) is None:
        return []
    if target_language:
        targets = [str(target_language)]
    else:
        targets = [
            str(r["target_language"])
            for r in db.query_all(
                "SELECT DISTINCT target_language FROM term_proposal WHERE pid = ? AND dirty = 1 AND deleted_at IS NULL",
                (str(pid),),
            )
        ]
    ids: list[int] = []
    for target in targets:
        row_id = _enqueue(
            db,
            op="proposal.push",
            entity="proposal_batch",
            entity_id=f"{pid}:{target}",
            pid=str(pid),
            target_language=str(target),
            payload={"pid": str(pid), "target_language": str(target)},
            reset=reset,
        )
        if row_id is not None:
            ids.append(row_id)
    return ids


def _selection_state(db: Any, pid: str, target_language: str) -> Any:
    return db.query_one(
        "SELECT * FROM term_selection_sync WHERE pid = ? AND target_language = ?",
        (str(pid), str(target_language)),
    )


def _save_selection_state(
    db: Any,
    pid: str,
    target_language: str,
    *,
    remote: dict[str, Any] | None = None,
    dirty: bool | None = None,
) -> None:
    now = _now()
    existing = _selection_state(db, pid, target_language)
    remote_json = dumps(remote) if remote is not None else (
        existing["remote_json"] if existing is not None else "{}"
    )
    new_dirty = int(existing["dirty"] or 0) if (dirty is None and existing is not None) else int(bool(dirty))
    with db.transaction() as conn:
        if existing is None:
            conn.execute(
                "INSERT INTO term_selection_sync(pid, target_language, remote_json, dirty, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (str(pid), str(target_language), remote_json, new_dirty, now),
            )
        else:
            conn.execute(
                "UPDATE term_selection_sync SET remote_json = ?, dirty = ?, updated_at = ? "
                "WHERE pid = ? AND target_language = ?",
                (remote_json, new_dirty, now, str(pid), str(target_language)),
            )


def enqueue_selection(db: Any, pid: str, target_language: str, *, reset: bool = True) -> int | None:
    """本地显式引用（B3 写入）后：标记 dirty 并入队。仅项目已绑定线上时入队。"""
    ensure_tables(db)
    target = str(target_language or "")
    if not target:
        return None
    _save_selection_state(db, str(pid), target, dirty=True)
    if online_pid_for_local(db, str(pid)) is None:
        return None
    return _enqueue(
        db,
        op="selection.push",
        entity="selection",
        entity_id=f"{pid}:{target}",
        pid=str(pid),
        target_language=target,
        payload={"pid": str(pid), "target_language": target},
        reset=reset,
    )


def _selection_targets_for_project(db: Any, pid: str) -> list[str]:
    """项目可能涉及显式引用的 target：项目目标语言 ∪ 已存选择 ∪ 同步状态。"""
    targets: set[str] = set()
    row = db.query_one("SELECT target_languages_json FROM project WHERE pid = ?", (str(pid),))
    if row is not None:
        for value in loads_list(row["target_languages_json"]):
            if isinstance(value, str) and value:
                targets.add(value)
    for r in db.query_all(
        "SELECT DISTINCT target_language FROM term_selection WHERE pid = ?", (str(pid),)
    ):
        targets.add(str(r["target_language"]))
    for r in db.query_all(
        "SELECT target_language FROM term_selection_sync WHERE pid = ?", (str(pid),)
    ):
        targets.add(str(r["target_language"]))
    return sorted(t for t in targets if t)


def enqueue_dirty_selections(
    db: Any, pid: str | None = None, *, reset: bool = True
) -> int:
    """扫描显式引用并补入队：``term_selection_sync.dirty=1``，或「有本地选择但还没有同步状态」
    （升级前已有的本地选择 → 首次同步时视为 dirty）。仅已绑定线上项目入队；返回入队/命中行数。"""
    ensure_tables(db)
    if pid:
        pids = [str(pid)]
    else:
        pids = [
            str(r["pid"])
            for r in db.query_all(
                "SELECT DISTINCT pid FROM term_selection UNION SELECT DISTINCT pid FROM term_selection_sync"
            )
        ]
    count = 0
    for p in pids:
        if online_pid_for_local(db, p) is None:
            continue
        for target in _selection_targets_for_project(db, p):
            state = _selection_state(db, p, target)
            if state is None:
                snap = svc.get_term_selections(db, p, target)
                if not (snap.get("term_set_ids") or snap.get("term_scheme_ids")):
                    continue
            elif not int(state["dirty"] or 0):
                continue
            if enqueue_selection(db, p, target, reset=reset) is not None:
                count += 1
    return count


def enqueue_project_terms(db: Any, pid: str) -> dict[str, int]:
    """上传完成 / 转换完成后的术语入口（task-66）：把已绑定项目的 dirty 术语集、候选、
    项目集方案与显式引用置入 outbox（``reset=False`` 不改变已有退避/冲突）；不发起网络请求。"""
    ensure_tables(db)
    pid = str(pid)
    result = {"sets": 0, "proposals": 0, "schemes": 0, "selections": 0}
    if online_pid_for_local(db, pid) is None:
        return result
    for row in db.query_all(
        "SELECT tsid FROM term_set WHERE pid = ? AND origin = 'local' AND dirty = 1", (pid,)
    ):
        if enqueue_term_set(db, str(row["tsid"]), reset=False) is not None:
            result["sets"] += 1
    for row in db.query_all(
        "SELECT DISTINCT target_language FROM term_proposal WHERE pid = ? AND dirty = 1 AND deleted_at IS NULL",
        (pid,),
    ):
        result["proposals"] += len(enqueue_proposals(db, pid, str(row["target_language"]), reset=False))
    psid = svc.effective_project_set_id(db, pid)
    if get_mapping(db, psid) is not None:
        for row in db.query_all(
            "SELECT scid FROM term_scheme WHERE project_set_sid = ? AND origin = 'local' AND dirty = 1",
            (psid,),
        ):
            if enqueue_term_scheme(db, str(row["scid"]), reset=False) is not None:
                result["schemes"] += 1
    result["selections"] = enqueue_dirty_selections(db, pid, reset=False)
    return result


def _remote_selection_shape(remote: Any) -> dict[str, list[str]]:
    data = remote if isinstance(remote, dict) else {}

    def _ids(key: str) -> list[str]:
        raw = data.get(key)
        if not isinstance(raw, list):
            return []
        return sorted({str(x) for x in raw if x})

    return {"term_set_ids": _ids("term_set_ids"), "term_scheme_ids": _ids("term_scheme_ids")}


def _local_selection_snapshot(db: Any, pid: str, target: str) -> dict[str, list[str]]:
    data = svc.get_term_selections(db, str(pid), target)
    return {
        "term_set_ids": sorted({str(x) for x in (data.get("term_set_ids") or []) if x}),
        "term_scheme_ids": sorted({str(x) for x in (data.get("term_scheme_ids") or []) if x}),
    }


def _online_ids_for_local_selection(
    db: Any, pid: str, target: str
) -> tuple[set[str], set[str], list[str]]:
    """本地选择 → 线上 id；返回 (sets, schemes, 尚无线上映射的本地 id)。"""
    snap = _local_selection_snapshot(db, pid, target)
    sets: set[str] = set()
    schemes: set[str] = set()
    missing: list[str] = []
    for tsid in snap["term_set_ids"]:
        row = db.query_one("SELECT online_tsid FROM term_set WHERE tsid = ?", (tsid,))
        if row is not None and row["online_tsid"]:
            sets.add(str(row["online_tsid"]))
        else:
            missing.append(tsid)
    for scid in snap["term_scheme_ids"]:
        row = db.query_one("SELECT online_scid FROM term_scheme WHERE scid = ?", (scid,))
        if row is not None and row["online_scid"]:
            schemes.add(str(row["online_scid"]))
        else:
            missing.append(scid)
    return sets, schemes, missing


def _local_ids_for_remote_selection(
    db: Any, remote: dict[str, list[str]]
) -> tuple[list[str], list[str], list[str], list[str]]:
    """线上 id → 本地 id；返回 (sets, schemes, 无法映射的线上 sets, 无法映射的线上 schemes)。"""
    sets: list[str] = []
    schemes: list[str] = []
    unmapped_sets: list[str] = []
    unmapped_schemes: list[str] = []
    for oid in remote.get("term_set_ids") or []:
        row = db.query_one(
            "SELECT tsid FROM term_set WHERE online_tsid = ? AND deleted_at IS NULL", (str(oid),)
        )
        if row is not None:
            sets.append(str(row["tsid"]))
        else:
            unmapped_sets.append(str(oid))
    for oid in remote.get("term_scheme_ids") or []:
        row = db.query_one(
            "SELECT scid FROM term_scheme WHERE online_scid = ? AND deleted_at IS NULL", (str(oid),)
        )
        if row is not None:
            schemes.append(str(row["scid"]))
        else:
            unmapped_schemes.append(str(oid))
    return sets, schemes, unmapped_sets, unmapped_schemes


def _apply_remote_selection(db: Any, pid: str, target: str, remote: Any) -> bool:
    """采用线上显式引用（choice=remote / 拉取）：线上 id → 本地 id 写 ``term_selection``，
    保存线上快照并清 dirty。返回是否存在无法映射的线上 id（已保留在快照里）。"""
    shape = _remote_selection_shape(remote)
    local_sets, local_schemes, unmapped_sets, unmapped_schemes = _local_ids_for_remote_selection(db, shape)
    now = _now()
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM term_selection WHERE pid = ? AND target_language = ?", (str(pid), str(target))
        )
        for kind, ids in (("term_set", local_sets), ("term_scheme", local_schemes)):
            for ref in ids:
                conn.execute(
                    "INSERT OR IGNORE INTO term_selection(tselid, pid, target_language, kind, ref_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (new_tselid(), str(pid), str(target), kind, ref, now),
                )
    _save_selection_state(db, str(pid), str(target), remote=shape, dirty=False)
    return bool(unmapped_sets or unmapped_schemes)


# =====================================================================
# 3) 状态（sync-status）
# =====================================================================


def _dirty_unenqueued_count(db: Any, *, pid: str | None, psid: str | None, online_pid: str | None, mapping: dict | None) -> int:
    """统计「已 dirty 但 outbox 里还没有对应行」的实体数（避免 pending 重复计数）。"""
    active = "('pending', 'failed', 'conflict', 'inflight', 'unsupported')"
    count = 0
    pids: list[str] = []
    if pid:
        if online_pid:
            pids = [str(pid)]
    elif psid:
        pids = [
            str(r["pid"])
            for r in db.query_all("SELECT pid FROM project")
            if svc.effective_project_set_id(db, str(r["pid"])) == psid
        ]
    for p in pids:
        if online_pid_for_local(db, p) is None:
            continue
        for row in db.query_all(
            "SELECT tsid FROM term_set WHERE pid = ? AND origin = 'local' AND dirty = 1", (p,)
        ):
            has = db.query_one(
                f"SELECT 1 FROM term_outbox WHERE entity = 'term_set' AND entity_id = ? AND state IN {active} LIMIT 1",  # noqa: S608
                (str(row["tsid"]),),
            )
            if has is None:
                count += 1
        for row in db.query_all(
            "SELECT DISTINCT target_language FROM term_proposal WHERE pid = ? AND dirty = 1 AND deleted_at IS NULL",
            (p,),
        ):
            target = str(row["target_language"])
            has = db.query_one(
                f"SELECT 1 FROM term_outbox WHERE op = 'proposal.push' AND entity_id = ? AND state IN {active} LIMIT 1",  # noqa: S608
                (f"{p}:{target}",),
            )
            if has is None:
                count += int(
                    db.query_one(
                        "SELECT COUNT(*) AS n FROM term_proposal WHERE pid = ? AND target_language = ? AND dirty = 1 AND deleted_at IS NULL",
                        (p, target),
                    )["n"]
                )
        try:
            for row in db.query_all(
                "SELECT target_language FROM term_selection_sync WHERE pid = ? AND dirty = 1", (p,)
            ):
                target = str(row["target_language"])
                has = db.query_one(
                    f"SELECT 1 FROM term_outbox WHERE op = 'selection.push' AND entity_id = ? AND state IN {active} LIMIT 1",  # noqa: S608
                    (f"{p}:{target}",),
                )
                if has is None:
                    count += 1
        except sqlite3.OperationalError:
            pass  # 旧库尚未建 term_selection_sync
    if mapping is not None and (psid or pid):
        psids = [str(psid)] if psid else [svc.effective_project_set_id(db, str(pid))]
        for ps in psids:
            for row in db.query_all(
                "SELECT scid FROM term_scheme WHERE project_set_sid = ? AND origin = 'local' AND dirty = 1", (ps,)
            ):
                has = db.query_one(
                    f"SELECT 1 FROM term_outbox WHERE entity = 'term_scheme' AND entity_id = ? AND state IN {active} LIMIT 1",  # noqa: S608
                    (str(row["scid"]),),
                )
                if has is None:
                    count += 1
    return count


def sync_status(
    db: Any, data_dir: Any = None, *, pid: str | None = None, project_set_sid: str | None = None
) -> dict[str, Any]:
    """同步状态（给前端同步 chip）：state / mapped / pending / failed / conflicts / items。"""
    ensure_tables(db)
    backfill: dict[str, Any] | None = None
    if data_dir is not None:
        try:
            backfill = backfill_project_set_online_map(db, data_dir)
        except Exception:  # noqa: BLE001 - 状态查询永不因回填失败
            logger.debug("backfill failed in sync_status", exc_info=True)
    psid: str | None = str(project_set_sid) if project_set_sid else None
    if pid and not psid:
        try:
            svc._project_row(db, str(pid))  # noqa: SLF001
            psid = svc.effective_project_set_id(db, str(pid))
        except TermError:
            psid = None
    mapping = get_mapping(db, psid) if psid else None
    online_pid = online_pid_for_local(db, str(pid)) if pid else None
    # 项目维度：只有项目本身绑定线上才算 mapped（项目集映射只影响方案/继承，不代表该项目术语可推）
    mapped = bool(online_pid) if pid else (mapping is not None)
    rows = db.query_all("SELECT * FROM term_outbox ORDER BY id")
    psid_map: dict[str, str] = {}
    if not pid:
        psid_map = svc._effective_psid_map(db)  # noqa: SLF001

    def _in_scope(row: Any) -> bool:
        if pid:
            if row["pid"] is not None:
                return str(row["pid"]) == str(pid)
            if row["local_project_set_sid"] is not None and psid:
                return str(row["local_project_set_sid"]) == psid
            return False
        if psid:
            if row["local_project_set_sid"] is not None:
                return str(row["local_project_set_sid"]) == psid
            if row["pid"] is not None:
                return psid_map.get(str(row["pid"])) == psid
            return False
        return True

    scoped = [r for r in rows if _in_scope(r)]
    pending_items = [r for r in scoped if r["state"] == "pending"]
    inflight = [r for r in scoped if r["state"] == "inflight"]
    conflict_rows = [r for r in scoped if r["state"] == "conflict"]
    failed_rows = [r for r in scoped if r["state"] == "failed"]
    unsupported_rows = [r for r in scoped if r["state"] == "unsupported"]
    dirty_unenqueued = _dirty_unenqueued_count(
        db, pid=str(pid) if pid else None, psid=psid, online_pid=online_pid, mapping=mapping
    )
    if not mapped and not online_pid and not psid:
        state = "local_only"
    elif conflict_rows:
        state = "conflict"
    elif inflight:
        state = "syncing"
    elif pending_items or dirty_unenqueued:
        state = "pending"
    elif failed_rows:
        state = "error"
    elif not mapped:
        state = "local_only"
    else:
        state = "synced"

    conflicts: list[dict[str, Any]] = []
    for row in conflict_rows:
        detail = loads_dict(row["conflict_json"])
        conflicts.append(
            {
                "id": f"outbox:{row['id']}",
                "outbox_id": int(row["id"]),
                "op": row["op"],
                "entity": row["entity"],
                "entity_id": row["entity_id"],
                "pid": row["pid"],
                "target_language": row["target_language"],
                "kind": detail.get("kind") or "conflict",
                "message": detail.get("message") or row["last_error"] or "同步冲突",
                "has_remote": isinstance(detail.get("remote"), dict),
                "target_name": (detail.get("local", {}).get("set", {}) or {}).get("name")
                if isinstance(detail.get("local"), dict)
                else None,
                "created_at": iso_from_ms(row["created_at"]),
            }
        )
    items = [
        {
            "id": int(r["id"]),
            "op": r["op"],
            "entity": r["entity"],
            "entity_id": r["entity_id"],
            "state": r["state"],
            "attempts": int(r["attempts"] or 0),
            "last_error": r["last_error"],
            "pid": r["pid"],
            "target_language": r["target_language"],
            "conflict_id": f"outbox:{r['id']}" if r["state"] == "conflict" else None,
            "next_retry_at": iso_from_ms(r["next_retry_at"]),
            "updated_at": iso_from_ms(r["updated_at"]),
        }
        for r in scoped
        if r["state"] != "done"
    ]
    scope_keys: list[str] = []
    if pid:
        scope_keys.append(f"project:{pid}")
    if psid:
        scope_keys.append(f"project_set:{psid}")
    last_sync_at: int | None = None
    last_error: str | None = None
    for key in scope_keys:
        st = db.query_one("SELECT * FROM term_sync_state WHERE scope_key = ?", (key,))
        if st is None:
            continue
        if st["last_sync_at"] is not None:
            last_sync_at = max(last_sync_at or 0, int(st["last_sync_at"])) or None
        if st["last_error"]:
            last_error = str(st["last_error"])
    if last_error is None and failed_rows:
        last_error = str(failed_rows[-1]["last_error"] or "") or None
    if last_sync_at is None:
        done_rows = [r for r in scoped if r["state"] == "done" and r["sent_at"]]
        if done_rows:
            last_sync_at = max(int(r["sent_at"]) for r in done_rows)
    return {
        "state": state,
        "mapped": mapped,
        "online_pid": online_pid,
        "online_team_id": mapping["online_team_id"] if mapping else None,
        "online_project_set_id": mapping["online_project_set_id"] if mapping else None,
        "online_project_set_name": mapping.get("online_project_set_name") if mapping else None,
        "project_set_mapped": bool(mapping),
        "project_set_sid": psid,
        "pid": pid,
        "pending": len(pending_items) + dirty_unenqueued,
        "failed": len(failed_rows),
        "unsupported": len(unsupported_rows),
        "conflicts": conflicts,
        "last_sync_at": last_sync_at,
        "last_error": last_error,
        "items": items,
        "backfill": (
            {"updated": backfill["updated"], "ambiguous": backfill["ambiguous"]} if backfill else None
        ),
        "generated_at": iso_from_ms(_now()),
    }


# =====================================================================
# 4) 线上 ↔ 本地快照应用（pull / resolve remote）
# =====================================================================


def _purge_set_row(db: Any, tsid: str) -> None:
    with db.transaction() as conn:
        conn.execute("DELETE FROM term_entry WHERE tsid = ?", (str(tsid),))
        conn.execute("DELETE FROM term_selection WHERE kind = 'term_set' AND ref_id = ?", (str(tsid),))
        conn.execute("DELETE FROM term_set WHERE tsid = ?", (str(tsid),))


def _purge_scheme_row(db: Any, scid: str) -> None:
    with db.transaction() as conn:
        conn.execute("DELETE FROM term_scheme_entry WHERE scid = ?", (str(scid),))
        conn.execute("DELETE FROM term_selection WHERE kind = 'term_scheme' AND ref_id = ?", (str(scid),))
        conn.execute("DELETE FROM term_scheme WHERE scid = ?", (str(scid),))


def _remote_entry_values(entry: dict[str, Any], *, index: int, now: int, scheme: bool = False) -> dict[str, Any] | None:
    source = str(entry.get("source") or "").strip()
    target = str(entry.get("target") or "").strip()
    if not source or not target:
        return None
    aliases = [str(x) for x in (entry.get("aliases") or []) if isinstance(x, str) and x.strip()]
    relations = [r for r in (entry.get("relations") or []) if isinstance(r, dict)]
    evidence = [e for e in (entry.get("evidence") or []) if isinstance(e, dict)]
    enabled = entry.get("enabled")
    sort = entry.get("sort")
    created = _iso_to_ms(entry.get("create_time")) or now
    updated = _iso_to_ms(entry.get("edit_time")) or now
    return {
        "source": source,
        "source_key": svc.source_key_of(source),
        "target": target,
        "note": str(entry.get("note") or ""),
        "category": str(entry.get("category") or "concept"),
        "aliases_json": dumps(aliases),
        "gender": entry.get("gender"),
        "formality": entry.get("formality"),
        "relations_json": dumps(relations),
        "evidence_json": dumps(evidence),
        "origins_json": dumps([o for o in (entry.get("origins") or []) if isinstance(o, dict)]),
        "enabled": 1 if enabled is None else (1 if bool(enabled) else 0),
        "locked": 1 if bool(entry.get("locked")) else 0,
        "origin": str(entry.get("origin") or ("online" if not scheme else "manual")),
        "sort": int(sort) if isinstance(sort, int) and not isinstance(sort, bool) else index,
        "created_at": created,
        "updated_at": updated,
    }


def _insert_remote_entries(
    conn: sqlite3.Connection, tsid: str, pid: str, entries: Iterable[Any], now: int, *, scheme: bool = False
) -> int:
    seen: set[str] = set()
    count = 0
    for index, remote in enumerate(entries or []):
        if not isinstance(remote, dict):
            continue
        values = _remote_entry_values(remote, index=index, now=now, scheme=scheme)
        if values is None or values["source_key"] in seen:
            continue
        seen.add(values["source_key"])
        if scheme:
            conn.execute(
                "INSERT INTO term_scheme_entry(sceid, scid, source, source_key, target, note, category, aliases_json, "
                "gender, formality, relations_json, evidence_json, origins_json, enabled, locked, origin, sort, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new_sceid(),
                    str(tsid),
                    values["source"],
                    values["source_key"],
                    values["target"],
                    values["note"],
                    values["category"],
                    values["aliases_json"],
                    values["gender"],
                    values["formality"],
                    values["relations_json"],
                    values["evidence_json"],
                    values["origins_json"],
                    values["enabled"],
                    values["locked"],
                    values["origin"],
                    values["sort"],
                    values["created_at"],
                    values["updated_at"],
                ),
            )
        else:
            conn.execute(
                "INSERT INTO term_entry(teid, tsid, pid, source, source_key, target, note, category, aliases_json, "
                "gender, formality, relations_json, evidence_json, enabled, locked, origin, sort, version, "
                "created_by, updated_by, dirty, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'local', 'local', 0, ?, ?)",
                (
                    new_teid(),
                    str(tsid),
                    str(pid),
                    values["source"],
                    values["source_key"],
                    values["target"],
                    values["note"],
                    values["category"],
                    values["aliases_json"],
                    values["gender"],
                    values["formality"],
                    values["relations_json"],
                    values["evidence_json"],
                    values["enabled"],
                    values["locked"],
                    values["origin"],
                    values["sort"],
                    values["created_at"],
                    values["updated_at"],
                ),
            )
        count += 1
    return count


def _apply_remote_set(db: Any, tsid: str, remote: dict[str, Any], entries: list[Any]) -> None:
    """用线上术语集快照覆盖本地（保持本地 origin/pid；清 dirty；更新 base）。"""
    local = db.query_one("SELECT * FROM term_set WHERE tsid = ?", (str(tsid),))
    if local is None:
        return
    pid = str(local["pid"])
    now = _now()
    remote_edit = remote.get("edit_time")
    ms = _iso_to_ms(remote_edit)
    with db.transaction() as conn:
        conn.execute("DELETE FROM term_entry WHERE tsid = ?", (str(tsid),))
        count = _insert_remote_entries(conn, str(tsid), pid, entries, now)
        conn.execute(
            "UPDATE term_set SET name = ?, description = ?, sync_to_project_set = ?, inherit_to_all_projects = ?, "
            "entry_count = ?, online_tsid = ?, online_project_id = ?, online_team_id = ?, online_edit_time = ?, "
            "dirty = 0, last_synced_at = ?, updated_at = CASE WHEN ? IS NOT NULL THEN ? ELSE updated_at END, "
            "deleted_at = NULL WHERE tsid = ?",
            (
                str(remote.get("name") or local["name"]),
                str(remote.get("description") or ""),
                1 if bool(remote.get("sync_to_project_set", True)) else 0,
                1 if bool(remote.get("inherit_to_all_projects", False)) else 0,
                count,
                str(remote.get("id") or local["online_tsid"] or ""),
                str((remote.get("project") or {}).get("id") if isinstance(remote.get("project"), dict) else "") or local["online_project_id"],
                str(remote.get("team") or local["online_team_id"] or DEFAULT_TEAM_ID),
                remote_edit,
                now,
                ms,
                ms,
                str(tsid),
            ),
        )


def _insert_mirror_set(db: Any, owner_pid: str, remote: dict[str, Any], entries: list[Any]) -> str:
    now = _now()
    remote_edit = remote.get("edit_time")
    ms = _iso_to_ms(remote_edit)
    tsid = new_tsid()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO term_set(tsid, team_id, pid, name, description, source_language, target_language, "
            "sync_to_project_set, inherit_to_all_projects, entry_count, origin, online_tsid, online_project_id, "
            "online_team_id, online_edit_time, version, created_by, updated_by, dirty, last_synced_at, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'online_mirror', ?, ?, ?, ?, 1, 'online', 'online', 0, ?, ?, ?)",
            (
                tsid,
                str(remote.get("team") or DEFAULT_TEAM_ID),
                str(owner_pid),
                str(remote.get("name") or "线上术语集"),
                str(remote.get("description") or ""),
                str(remote.get("source_language") or ""),
                str(remote.get("target_language") or ""),
                1 if bool(remote.get("sync_to_project_set", True)) else 0,
                1 if bool(remote.get("inherit_to_all_projects", False)) else 0,
                str(remote.get("id") or ""),
                str((remote.get("project") or {}).get("id") if isinstance(remote.get("project"), dict) else ""),
                str(remote.get("team") or DEFAULT_TEAM_ID),
                remote_edit,
                now,
                now,
                ms if ms is not None else now,
            ),
        )
        count = _insert_remote_entries(conn, tsid, owner_pid, entries, now)
        conn.execute("UPDATE term_set SET entry_count = ? WHERE tsid = ?", (count, tsid))
    return tsid


def _apply_remote_scheme(db: Any, scid: str, full: dict[str, Any]) -> None:
    local = db.query_one("SELECT * FROM term_scheme WHERE scid = ?", (str(scid),))
    if local is None:
        return
    now = _now()
    remote_edit = full.get("edit_time")
    ms = _iso_to_ms(remote_edit)
    entries = full.get("entries") if isinstance(full.get("entries"), list) else []
    with db.transaction() as conn:
        conn.execute("DELETE FROM term_scheme_entry WHERE scid = ?", (str(scid),))
        count = _insert_remote_entries(conn, str(scid), "", entries, now, scheme=True)
        conn.execute(
            "UPDATE term_scheme SET name = ?, description = ?, inherit_to_all_projects = ?, entry_count = ?, "
            "origin_json = ?, version = ?, online_scid = ?, online_team_id = ?, online_project_set_id = ?, "
            "online_edit_time = ?, dirty = 0, last_synced_at = ?, updated_at = CASE WHEN ? IS NOT NULL THEN ? ELSE updated_at END, "
            "deleted_at = NULL WHERE scid = ?",
            (
                str(full.get("name") or local["name"]),
                str(full.get("description") or ""),
                1 if bool(full.get("inherit_to_all_projects", False)) else 0,
                count,
                dumps(full.get("origin") if isinstance(full.get("origin"), dict) else {}),
                int(full.get("version") or local["version"] or 1),
                str(full.get("id") or local["online_scid"] or ""),
                str(local["online_team_id"] or DEFAULT_TEAM_ID),
                str(local["online_project_set_id"] or full.get("project_set") or ""),
                remote_edit,
                now,
                ms,
                ms,
                str(scid),
            ),
        )


def _insert_mirror_scheme(db: Any, psid: str, mapping: dict[str, Any], full: dict[str, Any]) -> str:
    now = _now()
    remote_edit = full.get("edit_time")
    ms = _iso_to_ms(remote_edit)
    scid = new_sceid()
    entries = full.get("entries") if isinstance(full.get("entries"), list) else []
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO term_scheme(scid, team_id, project_set_sid, name, description, source_language, target_language, "
            "inherit_to_all_projects, entry_count, origin_json, version, created_by, updated_by, origin, online_scid, "
            "online_team_id, online_project_set_id, online_edit_time, dirty, last_synced_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'online', 'online', 'online_mirror', ?, ?, ?, ?, 0, ?, ?, ?)",
            (
                scid,
                DEFAULT_TEAM_ID,
                str(psid),
                str(full.get("name") or "线上术语方案"),
                str(full.get("description") or ""),
                str(full.get("source_language") or ""),
                str(full.get("target_language") or ""),
                1 if bool(full.get("inherit_to_all_projects", False)) else 0,
                dumps(full.get("origin") if isinstance(full.get("origin"), dict) else {}),
                int(full.get("version") or 1),
                str(full.get("id") or ""),
                mapping["online_team_id"],
                mapping["online_project_set_id"],
                remote_edit,
                now,
                now,
                ms if ms is not None else now,
            ),
        )
        count = _insert_remote_entries(conn, scid, "", entries, now, scheme=True)
        conn.execute("UPDATE term_scheme SET entry_count = ? WHERE scid = ?", (count, scid))
    return scid


def _apply_remote_deleted_set(db: Any, tsid: str) -> None:
    local = db.query_one("SELECT * FROM term_set WHERE tsid = ?", (str(tsid),))
    if local is None:
        return
    if local["deleted_at"] is not None:
        _purge_set_row(db, tsid)
        return
    now = _now()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE term_set SET deleted_at = ?, dirty = 0, online_tsid = NULL, online_edit_time = NULL, updated_at = ? "
            "WHERE tsid = ?",
            (now, now, str(tsid)),
        )
        conn.execute("DELETE FROM term_entry WHERE tsid = ?", (str(tsid),))
        conn.execute("DELETE FROM term_selection WHERE kind = 'term_set' AND ref_id = ?", (str(tsid),))


def _apply_remote_deleted_scheme(db: Any, scid: str) -> None:
    local = db.query_one("SELECT * FROM term_scheme WHERE scid = ?", (str(scid),))
    if local is None:
        return
    if local["deleted_at"] is not None:
        _purge_scheme_row(db, scid)
        return
    now = _now()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE term_scheme SET deleted_at = ?, dirty = 0, online_scid = NULL, online_edit_time = NULL, updated_at = ? "
            "WHERE scid = ?",
            (now, now, str(scid)),
        )
        conn.execute("DELETE FROM term_scheme_entry WHERE scid = ?", (str(scid),))
        conn.execute("DELETE FROM term_selection WHERE kind = 'term_scheme' AND ref_id = ?", (str(scid),))


# =====================================================================
# 5) 冲突行
# =====================================================================


def _create_pull_conflict(
    db: Any,
    *,
    entity: str,
    entity_id: str,
    op: str,
    conflict: dict[str, Any],
    pid: str | None = None,
    project_set_sid: str | None = None,
    target_language: str | None = None,
) -> int:
    now = _now()
    existing = db.query_one(
        "SELECT * FROM term_outbox WHERE op = ? AND entity = ? AND entity_id = ? AND state = 'conflict' ORDER BY id DESC LIMIT 1",
        (op, entity, entity_id),
    )
    message = str(conflict.get("message") or "同步冲突")
    with db.transaction() as conn:
        if existing is not None:
            conn.execute(
                "UPDATE term_outbox SET conflict_json = ?, last_error = ?, updated_at = ?, pid = COALESCE(?, pid), "
                "local_project_set_sid = COALESCE(?, local_project_set_sid), target_language = COALESCE(?, target_language) WHERE id = ?",
                (dumps(conflict), message, now, pid, project_set_sid, target_language, int(existing["id"])),
            )
            return int(existing["id"])
        cur = conn.execute(
            "INSERT INTO term_outbox(op, entity, entity_id, pid, local_project_set_sid, target_language, payload_json, "
            "state, attempts, last_error, conflict_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, '{}', 'conflict', 0, ?, ?, ?, ?)",
            (op, entity, entity_id, pid, project_set_sid, target_language, message, dumps(conflict), now, now),
        )
        return int(cur.lastrowid) if cur.lastrowid is not None else 0


def _conflict_counts(db: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in db.query_all("SELECT * FROM term_outbox WHERE state = 'conflict' ORDER BY id"):
        detail = loads_dict(row["conflict_json"])
        out.append(
            {
                "id": f"outbox:{row['id']}",
                "outbox_id": int(row["id"]),
                "op": row["op"],
                "entity": row["entity"],
                "entity_id": row["entity_id"],
                "kind": detail.get("kind") or "conflict",
                "message": detail.get("message") or row["last_error"],
            }
        )
    return out


# =====================================================================
# 6) 推送：ts.push / scheme.push / proposal.push
# =====================================================================


def _web_safe_relations(relations: Any) -> list[Any]:
    """线上 A9/C6 只接受带 speaker 或 addressee 的称呼关系（线上 D2 ingest 对空参与人关系也是丢弃）。

    本地保留原始数据；推送时过滤掉空参与人关系，避免整集被线上 400/111 拒绝（task-66）。
    """
    if not isinstance(relations, list):
        return []
    out: list[Any] = []
    for rel in relations:
        if not isinstance(rel, dict):
            continue
        if str(rel.get("speaker") or "").strip() or str(rel.get("addressee") or "").strip():
            out.append(rel)
    return out


def _list_remote_proposals_all(
    client: Any,
    online_pid: str,
    target: str,
    *,
    include_evidence: bool = True,
) -> list[dict[str, Any]]:
    """D1 全量候选：线上单页上限 200（``limit=500`` 会被 400/111 拒绝），按 offset 分页并去重。"""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    offset = 0
    for _ in range(PROPOSAL_MAX_PAGES):
        resp = client.list_term_proposals(
            online_pid,
            params={
                "target_language": target,
                "status": "all",
                "limit": PROPOSAL_PAGE_LIMIT,
                "offset": offset,
                "include_evidence": "true" if include_evidence else "false",
            },
        )
        page = resp.get("items") if isinstance(resp, dict) and isinstance(resp.get("items"), list) else []
        added = 0
        for row in page:
            if not isinstance(row, dict):
                continue
            key = str(row.get("id") or "")
            if not key:
                continue
            if key in seen:
                continue
            seen.add(key)
            items.append(row)
            added += 1
        if len(page) < PROPOSAL_PAGE_LIMIT:
            break
        counts = resp.get("counts") if isinstance(resp, dict) else None
        total = counts.get("total") if isinstance(counts, dict) else None
        if isinstance(total, int) and len(items) >= total:
            break
        if added == 0:
            break  # 旧服务器忽略 offset：避免死循环
        offset += len(page)
    return items


def _local_entries_for_push(db: Any, tsid: str) -> list[dict[str, Any]]:
    rows = db.query_all(
        "SELECT * FROM term_entry WHERE tsid = ? ORDER BY sort, created_at, teid", (str(tsid),)
    )
    out: list[dict[str, Any]] = []
    for e in rows:
        out.append(
            {
                "source": e["source"],
                "target": e["target"],
                "note": e["note"] or "",
                "enabled": bool(e["enabled"]),
                "sort": int(e["sort"] or 0),
                "category": e["category"] or "concept",
                "aliases": loads_list(e["aliases_json"]),
                "gender": e["gender"],
                "formality": e["formality"],
                "relations": _web_safe_relations(loads_list(e["relations_json"])),
                "evidence": loads_list(e["evidence_json"]),
                "locked": bool(e["locked"]),
                "origin": e["origin"] or "manual",
            }
        )
    return out


def _local_scheme_entries_for_push(db: Any, scid: str) -> list[dict[str, Any]]:
    rows = db.query_all(
        "SELECT * FROM term_scheme_entry WHERE scid = ? ORDER BY sort, created_at, sceid", (str(scid),)
    )
    out: list[dict[str, Any]] = []
    for e in rows:
        out.append(
            {
                "source": e["source"],
                "target": e["target"],
                "note": e["note"] or "",
                "enabled": bool(e["enabled"]),
                "sort": int(e["sort"] or 0),
                "category": e["category"] or "concept",
                "aliases": loads_list(e["aliases_json"]),
                "gender": e["gender"],
                "formality": e["formality"],
                "relations": _web_safe_relations(loads_list(e["relations_json"])),
                "evidence": loads_list(e["evidence_json"]),
                "locked": bool(e["locked"]),
                "origin": e["origin"] or "manual",
            }
        )
    return out


def _apply_set_sync_state(
    db: Any,
    tsid: str,
    *,
    online_tsid: str,
    online_pid: str,
    team: str | None,
    edit_time: Any,
    now: int,
) -> None:
    ms = _iso_to_ms(edit_time)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE term_set SET online_tsid = ?, online_project_id = ?, online_team_id = ?, online_edit_time = ?, "
            "dirty = 0, last_synced_at = ?, updated_at = CASE WHEN ? IS NOT NULL THEN ? ELSE updated_at END WHERE tsid = ?",
            (online_tsid, online_pid, team, edit_time, now, ms, ms, str(tsid)),
        )


def _push_term_set(db: Any, client: Any, row: Any) -> dict[str, Any]:
    tsid = str(row["entity_id"])
    local = db.query_one("SELECT * FROM term_set WHERE tsid = ?", (tsid,))
    if local is None:
        return {"outcome": "done"}
    pid = str(local["pid"])
    online_pid = online_pid_for_local(db, pid)
    if online_pid is None:
        return {"outcome": "failed", "message": "项目未绑定线上项目（术语集仅本地）"}
    mapping = get_mapping(db, svc.effective_project_set_id(db, pid))
    now = _now()
    local_dto = rec.term_set_to_api(local, svc._project_name(db, pid))  # noqa: SLF001
    local_entries_dto = [
        rec.entry_to_api(e)
        for e in db.query_all(
            "SELECT * FROM term_entry WHERE tsid = ? AND deleted_at IS NULL ORDER BY sort, created_at, teid",
            (tsid,),
        )
    ]

    # ---- 删除（墓碑）----
    if local["deleted_at"] is not None:
        online_tsid = local["online_tsid"]
        if not online_tsid:
            _purge_set_row(db, tsid)
            return {"outcome": "done"}
        remote_sets = client.list_term_sets(online_pid)
        remote = next((s for s in remote_sets if str(s.get("id")) == str(online_tsid)), None)
        if remote is None:
            _purge_set_row(db, tsid)
            return {"outcome": "done"}
        if local["online_edit_time"] and remote.get("edit_time") != local["online_edit_time"]:
            entries = client.list_term_entries(online_pid, str(online_tsid))
            conflict = {
                "kind": "remote_modified",
                "message": "本地已删除术语集，但线上该术语集已被修改",
                "entity": "term_set",
                "entity_id": tsid,
                "pid": pid,
                "target_language": local["target_language"],
                "remote": {"set": remote, "entries": entries},
                "local": {"set": local_dto, "entries": local_entries_dto, "deleted": True},
            }
            return {"outcome": "conflict", "message": conflict["message"], "conflict": conflict}
        try:
            client.delete_term_set(online_pid, str(online_tsid))
        except ServerError as exc:
            if exc.status_code != 404:
                raise
        _purge_set_row(db, tsid)
        return {"outcome": "done"}

    # ---- 正常推送 ----
    if len(local_entries_dto) > MAX_TERM_ENTRIES_PER_SET:
        return {"outcome": "failed", "message": f"术语集条目超过线上上限 {MAX_TERM_ENTRIES_PER_SET}"}
    entries_payload = _local_entries_for_push(db, tsid)
    remote_sets = client.list_term_sets(online_pid)
    online_tsid = str(local["online_tsid"]) if local["online_tsid"] else None
    remote = None
    if online_tsid:
        remote = next((s for s in remote_sets if str(s.get("id")) == online_tsid), None)
    if remote is None and not online_tsid:
        for s in remote_sets:
            if s.get("target_language") == local["target_language"] and s.get("name") == local["name"]:
                remote = s
                online_tsid = str(s["id"])
                break
    base = local["online_edit_time"]
    if remote is not None:
        remote_edit = remote.get("edit_time")
        if base is not None and remote_edit != base and int(local["dirty"] or 0):
            remote_entries = client.list_term_entries(online_pid, str(remote["id"]))
            conflict = {
                "kind": "both_modified",
                "message": "本地与线上术语集都有修改",
                "entity": "term_set",
                "entity_id": tsid,
                "pid": pid,
                "target_language": local["target_language"],
                "remote": {"set": remote, "entries": remote_entries},
                "local": {"set": local_dto, "entries": local_entries_dto},
            }
            return {"outcome": "conflict", "message": conflict["message"], "conflict": conflict}
    if remote is None and online_tsid and base is not None:
        # 线上已删除
        if int(local["dirty"] or 0):
            conflict = {
                "kind": "remote_deleted",
                "message": "线上术语集已被删除，本地仍有修改",
                "entity": "term_set",
                "entity_id": tsid,
                "pid": pid,
                "target_language": local["target_language"],
                "remote": None,
                "local": {"set": local_dto, "entries": local_entries_dto},
            }
            return {"outcome": "conflict", "message": conflict["message"], "conflict": conflict}
        online_tsid = None
        remote = None
    if remote is None:
        try:
            created = client.create_term_set(
                online_pid,
                {
                    "name": local["name"],
                    "target_language": local["target_language"],
                    "description": local["description"] or "",
                    "sync_to_project_set": bool(local["sync_to_project_set"]),
                },
            )
        except ServerError as exc:
            if exc.status_code == 409 or exc.code == 7009:
                remote_sets = client.list_term_sets(online_pid)
                remote = next(
                    (
                        s
                        for s in remote_sets
                        if s.get("target_language") == local["target_language"] and s.get("name") == local["name"]
                    ),
                    None,
                )
                if remote is None:
                    raise
                online_tsid = str(remote["id"])
            else:
                raise
        else:
            remote = created.get("term_set") if isinstance(created.get("term_set"), dict) else None
            online_tsid = str((remote or {}).get("id") or "") or None
            if online_tsid is None:
                remote_sets = client.list_term_sets(online_pid)
                remote = next(
                    (
                        s
                        for s in remote_sets
                        if s.get("target_language") == local["target_language"] and s.get("name") == local["name"]
                    ),
                    None,
                )
                online_tsid = str(remote["id"]) if remote else None
    if not online_tsid or remote is None:
        return {"outcome": "failed", "message": "线上术语集创建/定位失败"}

    # A3 元信息（仅差异字段）
    metadata: dict[str, Any] = {}
    if remote.get("name") != local["name"]:
        metadata["name"] = local["name"]
    if str(remote.get("description") or "") != str(local["description"] or ""):
        metadata["description"] = local["description"] or ""
    if bool(remote.get("sync_to_project_set", True)) != bool(local["sync_to_project_set"]):
        metadata["sync_to_project_set"] = bool(local["sync_to_project_set"])
    if metadata:
        try:
            updated = client.update_term_set(online_pid, online_tsid, metadata)
            if isinstance(updated.get("term_set"), dict):
                remote = updated["term_set"]
        except ServerError as exc:
            if exc.status_code == 404:
                return {"outcome": "failed", "message": "线上术语集在同步过程中被删除（404），请重试"}
            raise

    # A9 整集全量替换
    client.replace_term_entries(online_pid, online_tsid, entries_payload)

    # C2 继承勾选（仅当有项目集映射；且依赖 sync_to_project_set=True）
    if mapping is not None:
        inherit_remote = bool(remote.get("inherit_to_all_projects", False)) if remote else False
        local_inherit = bool(local["inherit_to_all_projects"])
        if local_inherit != inherit_remote:
            try:
                client.set_term_set_inherit(
                    mapping["online_team_id"], mapping["online_project_set_id"], online_tsid, local_inherit
                )
            except ServerError as exc:
                if exc.status_code not in (404, 409):
                    raise
                logger.info("C2 inherit skipped (%s/%s)", getattr(exc, "status_code", "?"), _server_code(exc))

    # 回读 edit_time / team
    remote_after = None
    try:
        remote_sets = client.list_term_sets(online_pid)
        remote_after = next((s for s in remote_sets if str(s.get("id")) == online_tsid), None)
    except ServerError:
        remote_after = None
    team = (remote_after or remote or {}).get("team") or (mapping or {}).get("online_team_id") or DEFAULT_TEAM_ID
    new_edit = (remote_after or {}).get("edit_time")
    _apply_set_sync_state(
        db, tsid, online_tsid=online_tsid, online_pid=online_pid, team=str(team), edit_time=new_edit, now=now
    )
    return {"outcome": "done"}


def _push_term_scheme(db: Any, client: Any, row: Any) -> dict[str, Any]:
    scid = str(row["entity_id"])
    local = db.query_one("SELECT * FROM term_scheme WHERE scid = ?", (scid,))
    if local is None:
        return {"outcome": "done"}
    psid = str(local["project_set_sid"])
    mapping = get_mapping(db, psid)
    if mapping is None:
        return {"outcome": "failed", "message": "本地项目集未映射线上项目集（术语方案仅本地）"}
    team_id = mapping["online_team_id"]
    online_psid = mapping["online_project_set_id"]
    now = _now()
    local_full = rec.scheme_to_api(local, svc._scheme_entries(db, scid))  # noqa: SLF001

    # ---- 删除（墓碑）----
    if local["deleted_at"] is not None:
        online_scid = local["online_scid"]
        if not online_scid:
            _purge_scheme_row(db, scid)
            return {"outcome": "done"}
        remote = None
        remote_full: dict[str, Any] | None = None
        try:
            schemes = client.list_term_schemes(team_id, online_psid)
            remote = next((s for s in schemes if str(s.get("id")) == str(online_scid)), None)
            if remote is not None:
                remote_full = client.get_term_scheme(team_id, online_psid, str(online_scid)).get("scheme")
        except ServerError as exc:
            if exc.status_code != 404:
                raise
        if remote is None:
            _purge_scheme_row(db, scid)
            return {"outcome": "done"}
        if local["online_edit_time"] and remote.get("edit_time") != local["online_edit_time"]:
            conflict = {
                "kind": "remote_modified",
                "message": "本地已删除术语方案，但线上该方案已被修改",
                "entity": "term_scheme",
                "entity_id": scid,
                "local_project_set_sid": psid,
                "remote": {"scheme": remote_full or remote},
                "local": {"scheme": local_full, "deleted": True},
            }
            return {"outcome": "conflict", "message": conflict["message"], "conflict": conflict}
        try:
            client.delete_term_scheme(team_id, online_psid, str(online_scid))
        except ServerError as exc:
            if exc.status_code != 404:
                raise
        _purge_scheme_row(db, scid)
        return {"outcome": "done"}

    # ---- 正常推送 ----
    schemes = client.list_term_schemes(team_id, online_psid)
    online_scid = str(local["online_scid"]) if local["online_scid"] else None
    remote = None
    if online_scid:
        remote = next((s for s in schemes if str(s.get("id")) == online_scid), None)
    if remote is None and not online_scid:
        for s in schemes:
            if s.get("target_language") == local["target_language"] and s.get("name") == local["name"]:
                remote = s
                online_scid = str(s["id"])
                break
    base = local["online_edit_time"]
    if remote is not None and base is not None and remote.get("edit_time") != base and int(local["dirty"] or 0):
        full = client.get_term_scheme(team_id, online_psid, str(remote["id"])).get("scheme") or remote
        conflict = {
            "kind": "both_modified",
            "message": "本地与线上术语方案都有修改",
            "entity": "term_scheme",
            "entity_id": scid,
            "local_project_set_sid": psid,
            "remote": {"scheme": full},
            "local": {"scheme": local_full},
        }
        return {"outcome": "conflict", "message": conflict["message"], "conflict": conflict}
    if remote is None and online_scid and base is not None:
        if int(local["dirty"] or 0):
            conflict = {
                "kind": "remote_deleted",
                "message": "线上术语方案已被删除，本地仍有修改",
                "entity": "term_scheme",
                "entity_id": scid,
                "local_project_set_sid": psid,
                "remote": None,
                "local": {"scheme": local_full},
            }
            return {"outcome": "conflict", "message": conflict["message"], "conflict": conflict}
        online_scid = None
        remote = None
    entries_payload = _local_scheme_entries_for_push(db, scid)
    if len(entries_payload) > MAX_SCHEME_ENTRIES:
        return {"outcome": "failed", "message": f"方案条目超过线上上限 {MAX_SCHEME_ENTRIES}"}
    if online_scid is None:
        origin = loads_dict(local["origin_json"])
        online_source_ids: list[str] = []
        for local_tsid in origin.get("term_set_ids") or []:
            ts = db.query_one("SELECT online_tsid FROM term_set WHERE tsid = ?", (str(local_tsid),))
            if ts is not None and ts["online_tsid"]:
                online_source_ids.append(str(ts["online_tsid"]))
        online_source_ids = list(dict.fromkeys(online_source_ids))
        if not online_source_ids:
            return {
                "outcome": "failed",
                "message": "方案来源术语集尚未同步到线上（请先同步来源项目术语集后再重试）",
            }
        body = {
            "name": local["name"],
            "description": local["description"] or "",
            "term_set_ids": online_source_ids,
            "conflict_policy": "first_wins",
            "inherit_to_all_projects": bool(local["inherit_to_all_projects"]),
        }
        try:
            created = client.create_term_scheme(team_id, online_psid, body)
            remote = created.get("scheme") if isinstance(created.get("scheme"), dict) else None
            online_scid = str((remote or {}).get("id") or "") or None
        except ServerError as exc:
            if exc.status_code == 409 and _server_code(exc) == 7008:
                schemes = client.list_term_schemes(team_id, online_psid)
                remote = next(
                    (
                        s
                        for s in schemes
                        if s.get("target_language") == local["target_language"] and s.get("name") == local["name"]
                    ),
                    None,
                )
                online_scid = str(remote["id"]) if remote else None
            else:
                raise
        if not online_scid or remote is None:
            return {"outcome": "failed", "message": "线上术语方案创建/定位失败"}
    c6 = {
        "name": local["name"],
        "description": local["description"] or "",
        "inherit_to_all_projects": bool(local["inherit_to_all_projects"]),
        "entries": entries_payload,
    }
    try:
        updated = client.update_term_scheme(team_id, online_psid, online_scid, c6)
        if isinstance(updated.get("scheme"), dict):
            remote = updated["scheme"]
    except ServerError as exc:
        if exc.status_code == 404:
            return {"outcome": "failed", "message": "线上术语方案在同步过程中被删除（404），请重试"}
        raise
    new_edit = (remote or {}).get("edit_time")
    if not new_edit:
        try:
            full = client.get_term_scheme(team_id, online_psid, online_scid).get("scheme") or {}
            new_edit = full.get("edit_time") or (remote or {}).get("edit_time")
        except ServerError:
            pass
    ms = _iso_to_ms(new_edit)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE term_scheme SET online_scid = ?, online_team_id = ?, online_project_set_id = ?, online_edit_time = ?, "
            "dirty = 0, last_synced_at = ?, updated_at = CASE WHEN ? IS NOT NULL THEN ? ELSE updated_at END WHERE scid = ?",
            (online_scid, team_id, online_psid, new_edit, now, ms, ms, scid),
        )
    return {"outcome": "done"}


def _proposal_ingest_item(local: Any) -> dict[str, Any]:
    return {
        "source": local["source"],
        "target": local["target"] or local["source"],
        "category": local["category"] or "concept",
        "aliases": loads_list(local["aliases_json"]),
        # task-66 follow-up：D5（以及旧版线上 D2/D4）仍会校验称呼关系至少要有 speaker 或
        # addressee；本地 LLM 摘录可能带「空参与人」关系，推送前与 A9/C6 一样过滤，
        # 本地数据库仍保留原值。否则本地已采纳的候选会卡在 D5 400/111，同步状态永远 error。
        "relations": _web_safe_relations(loads_list(local["relations_json"])),
        "evidence": loads_list(local["evidence_json"]),
        "note": local["note"] or "",
        "confidence": float(local["confidence"]) if local["confidence"] is not None else 0.5,
    }


def _find_remote_proposal(resp: Any, local: Any) -> dict[str, Any] | None:
    if not isinstance(resp, dict):
        return None
    dk = str(local["dedupe_key"] or "")
    items = resp.get("items") if isinstance(resp.get("items"), list) else []
    for cand in items:
        if isinstance(cand, dict) and str(cand.get("dedupe_key") or "") == dk:
            return cand
    if len(items) == 1 and isinstance(items[0], dict) and items[0].get("id"):
        return items[0]
    for cand in resp.get("proposals") or []:
        if isinstance(cand, dict) and cand.get("id") and ("id" in cand):
            if len(resp.get("proposals") or []) == 1:
                return {"id": cand["id"], "dedupe_key": dk, "status": cand.get("status") or "pending", "target": cand.get("target"), "edit_time": None}
    return None


def _push_proposals(db: Any, client: Any, row: Any) -> dict[str, Any]:
    """候选/决策推送（best-effort）：D2 ingest → D4 修改 / D5 采纳 / D6 忽略；旧服务器降级 unsupported。"""
    pid = str(row["pid"] or "")
    target = str(row["target_language"] or "")
    if not pid or not target:
        return {"outcome": "failed", "message": "候选同步缺少 pid/target"}
    online_pid = online_pid_for_local(db, pid)
    if online_pid is None:
        return {"outcome": "failed", "message": "项目未绑定线上项目（候选仅本地）"}
    dirty_rows = db.query_all(
        "SELECT * FROM term_proposal WHERE pid = ? AND target_language = ? AND dirty = 1 AND deleted_at IS NULL "
        "ORDER BY created_at, tpid",
        (pid, target),
    )
    if not dirty_rows:
        return {"outcome": "done"}
    try:
        remote_items = _list_remote_proposals_all(client, online_pid, target, include_evidence=True)
    except ServerError as exc:
        if exc.status_code in (404, 405):
            return {"outcome": "unsupported", "message": "线上服务器未部署候选接口（D1–D8），候选仅本地保存"}
        raise
    remote_by_id = {str(r.get("id")): r for r in remote_items if isinstance(r, dict) and r.get("id")}
    remote_by_key = {
        str(r.get("dedupe_key") or ""): r for r in remote_items if isinstance(r, dict) and r.get("dedupe_key")
    }
    errors: list[str] = []
    for local in dirty_rows:
        tpid = str(local["tpid"])
        dk = str(local["dedupe_key"] or "")
        safe_relations = _web_safe_relations(loads_list(local["relations_json"]))
        remote: dict[str, Any] | None = None
        if local["online_tpid"]:
            remote = remote_by_id.get(str(local["online_tpid"]))
        if remote is None:
            remote = remote_by_key.get(dk)
        if remote is None:
            body = {
                "target_language": target,
                "run_id": (loads_list(local["run_ids_json"]) or [f"local-{tpid}"])[0],
                "origin": local["origin"] if local["origin"] in ORIGINS else "llm",
                "items": [_proposal_ingest_item(local)],
            }
            try:
                resp = client.ingest_term_proposals(online_pid, body)
            except ServerError as exc:
                if exc.status_code in (404, 405):
                    return {"outcome": "unsupported", "message": "线上服务器未部署候选接口（D1–D8），候选仅本地保存"}
                errors.append(f"{tpid[:10]}: D2 ingest 失败（{exc.status_code}/{_server_code(exc)}）")
                continue
            remote = _find_remote_proposal(resp, local)
            if remote is None:
                errors.append(f"{tpid[:10]}: D2 ingest 未返回候选 id")
                continue
        online_tpid = str(remote.get("id") or "")
        if not online_tpid:
            errors.append(f"{tpid[:10]}: 线上候选缺少 id")
            continue
        remote_status = str(remote.get("status") or "pending")
        local_status = str(local["status"] or "pending")
        try:
            if local_status == "pending":
                if remote_status == "pending":
                    d4: dict[str, Any] = {}
                    if str(local["target"] or "") != str(remote.get("target") or ""):
                        d4["target"] = local["target"]
                    if (local["category"] or "concept") != (remote.get("category") or "concept"):
                        d4["category"] = local["category"]
                    if loads_list(local["aliases_json"]) != (remote.get("aliases") or []):
                        d4["aliases"] = loads_list(local["aliases_json"])
                    if safe_relations != (remote.get("relations") or []):
                        d4["relations"] = safe_relations
                    if (local["note"] or "") != (remote.get("note") or ""):
                        d4["note"] = local["note"] or ""
                    if (
                        local["confidence"] is not None
                        and remote.get("confidence") is not None
                        and float(local["confidence"]) != float(remote["confidence"])
                    ):
                        d4["confidence"] = float(local["confidence"])
                    if d4:
                        client.update_term_proposal(online_pid, online_tpid, d4)
            elif local_status == "accepted":
                if remote_status == "pending":
                    body = {
                        "target": local["target"],
                        "category": local["category"],
                        "aliases": loads_list(local["aliases_json"]),
                        "relations": safe_relations,
                        "conflict_policy": "skip",
                    }
                    if local["accepted_tsid"]:
                        ts = db.query_one(
                            "SELECT online_tsid FROM term_set WHERE tsid = ?", (str(local["accepted_tsid"]),)
                        )
                        if ts is not None and ts["online_tsid"]:
                            body["term_set_id"] = str(ts["online_tsid"])
                    try:
                        resp = client.accept_term_proposal(online_pid, online_tpid, body)
                    except ServerError as exc:
                        if exc.status_code == 409:
                            errors.append(
                                f"{tpid[:10]}: 线上采纳冲突（409/{_server_code(exc)}），候选保留在本地待处理"
                            )
                            continue
                        raise
                    if resp.get("skipped"):
                        errors.append(f"{tpid[:10]}: 线上采纳被跳过（冲突），候选保留在本地待处理")
                        continue
                elif remote_status not in ("accepted", "merged"):
                    errors.append(f"{tpid[:10]}: 线上候选状态为 {remote_status}，无法按本地采纳同步")
                    continue
            elif local_status == "rejected":
                if remote_status == "pending":
                    try:
                        client.reject_term_proposal(online_pid, online_tpid, {"reason": "本地忽略"})
                    except ServerError as exc:
                        if exc.status_code == 409:
                            errors.append(f"{tpid[:10]}: 线上候选已被处理，无法按本地忽略同步")
                            continue
                        raise
                elif remote_status != "rejected":
                    errors.append(f"{tpid[:10]}: 线上候选状态为 {remote_status}，无法按本地忽略同步")
                    continue
        except ServerError as exc:
            if exc.status_code in (404, 405):
                return {"outcome": "unsupported", "message": "线上服务器未部署候选接口（D1–D8），候选仅本地保存"}
            errors.append(f"{tpid[:10]}: 线上候选同步失败（{exc.status_code}/{_server_code(exc)}）")
            continue
        new_edit = remote.get("edit_time")
        try:
            refreshed_items = _list_remote_proposals_all(client, online_pid, target, include_evidence=False)
            for cand in refreshed_items:
                if isinstance(cand, dict) and str(cand.get("id")) == online_tpid:
                    new_edit = cand.get("edit_time") or new_edit
                    break
        except ServerError:
            pass
        with db.transaction() as conn:
            conn.execute(
                "UPDATE term_proposal SET online_tpid = ?, online_edit_time = ?, dirty = 0, updated_at = ? WHERE tpid = ?",
                (online_tpid, new_edit, _now(), tpid),
            )
    if errors:
        return {"outcome": "failed", "message": "；".join(errors)[:1000]}
    return {"outcome": "done"}


def _classify_server_error(op: str, exc: ServerError, attempts: int) -> dict[str, Any]:
    status = int(exc.status_code or 0)
    code = _server_code(exc)
    message = _server_message(exc)
    if status == 401:
        return {
            "outcome": "failed",
            "message": "未登录或登录已失效（401）；请重新登录线上账号后重试",
            "pause": True,
        }
    if status == 403:
        return {"outcome": "failed", "message": f"无权限（403）：{message}"}
    if status in (0, 429) or status >= 500:
        return {"outcome": "retry", "message": f"上游暂时不可用（{status or '网络'}）：{message}"}
    if op == "proposal.push" and status in (404, 405):
        return {"outcome": "unsupported", "message": "线上服务器未部署候选接口（D1–D8），候选仅本地保存"}
    return {"outcome": "failed", "message": f"线上拒绝（{status}/{code}）：{message}"}


def _push_selection(db: Any, client: Any, row: Any) -> dict[str, Any]:
    """显式引用上行（B2 读快照 → B3 整体替换）。冲突不静默覆盖；线上多出的未知 id 保留。"""
    pid = str(row["pid"] or "")
    target = str(row["target_language"] or "")
    if not pid or not target:
        return {"outcome": "failed", "message": "显式引用同步缺少 pid/target"}
    online_pid = online_pid_for_local(db, pid)
    if online_pid is None:
        return {"outcome": "failed", "message": "项目未绑定线上项目（显式引用仅本地）"}
    state = _selection_state(db, pid, target)
    dirty = int(state["dirty"] or 0) if state is not None else 0
    base = _remote_selection_shape(loads_dict(state["remote_json"])) if state is not None else None
    try:
        remote = _remote_selection_shape(client.get_term_selections(online_pid, target=target))
    except ServerError as exc:
        if exc.status_code in (404, 405):
            return {"outcome": "unsupported", "message": "线上服务器未部署显式引用接口（B2/B3），引用仅本地保存"}
        raise
    local_sets, local_schemes, missing = _online_ids_for_local_selection(db, pid, target)
    local_snap = _local_selection_snapshot(db, pid, target)
    if not dirty:
        # 没有本地未同步改动：不做覆盖式推送（避免把线上改动抹掉）；交给拉取阶段处理
        return {"outcome": "done"}
    remote_changed = (
        base is None and bool(remote["term_set_ids"] or remote["term_scheme_ids"])
    ) or (base is not None and remote != base)
    if remote_changed:
        same_as_local = set(remote["term_set_ids"]) == local_sets and set(remote["term_scheme_ids"]) == local_schemes
        if not same_as_local:
            conflict = {
                "kind": "both_modified",
                "message": "本地与线上显式引用都有修改",
                "entity": "selection",
                "entity_id": f"{pid}:{target}",
                "pid": pid,
                "target_language": target,
                "remote": remote,
                "local": local_snap,
            }
            return {"outcome": "conflict", "message": conflict["message"], "conflict": conflict}
    if missing:
        return {
            "outcome": "failed",
            "message": "显式引用包含尚未同步到线上的术语集/方案；请先同步术语集/方案后重试",
        }
    known_online_sets = {
        str(r["online_tsid"])
        for r in db.query_all("SELECT online_tsid FROM term_set WHERE online_tsid IS NOT NULL")
    }
    known_online_schemes = {
        str(r["online_scid"])
        for r in db.query_all("SELECT online_scid FROM term_scheme WHERE online_scid IS NOT NULL")
    }
    # 线上引用了本地没有镜像/映射的 id：保留，避免本地上行时误删其他项目/方案引用
    push_sets = sorted(local_sets | {x for x in remote["term_set_ids"] if x not in known_online_sets})
    push_schemes = sorted(
        local_schemes | {x for x in remote["term_scheme_ids"] if x not in known_online_schemes}
    )
    if push_sets != remote["term_set_ids"] or push_schemes != remote["term_scheme_ids"]:
        try:
            client.replace_term_selections(
                online_pid,
                target,
                {"term_set_ids": push_sets, "term_scheme_ids": push_schemes},
            )
        except ServerError as exc:
            if exc.status_code in (404, 405):
                return {"outcome": "unsupported", "message": "线上服务器未部署显式引用接口（B2/B3），引用仅本地保存"}
            raise
    _save_selection_state(
        db,
        pid,
        target,
        remote={"term_set_ids": push_sets, "term_scheme_ids": push_schemes},
        dirty=False,
    )
    return {"outcome": "done"}


def _process_outbox_row(db: Any, client: Any, row: Any, *, force: bool = False) -> dict[str, Any]:
    row_id = int(row["id"])
    op = str(row["op"])
    attempts = int(row["attempts"] or 0) + 1
    now = _now()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE term_outbox SET state = 'inflight', attempts = ?, updated_at = ?, last_error = NULL WHERE id = ?",
            (attempts, now, row_id),
        )
    try:
        if op == "ts.push":
            res = _push_term_set(db, client, row)
        elif op == "scheme.push":
            res = _push_term_scheme(db, client, row)
        elif op == "proposal.push":
            res = _push_proposals(db, client, row)
        elif op == "selection.push":
            res = _push_selection(db, client, row)
        else:
            res = {"outcome": "failed", "message": f"未知同步操作: {op}"}
    except ServerError as exc:
        res = _classify_server_error(op, exc, attempts)
    except TermError as exc:
        res = {"outcome": "failed", "message": exc.message}
    except Exception as exc:  # noqa: BLE001 - 单个 op 失败不拖垮整批
        logger.exception("term sync op failed id=%s op=%s", row_id, op)
        res = {"outcome": "retry", "message": f"内部错误: {exc}"}
    outcome = str(res.get("outcome") or "failed")
    now = _now()
    with db.transaction() as conn:
        if outcome == "done":
            conn.execute(
                "UPDATE term_outbox SET state = 'done', updated_at = ?, sent_at = ?, last_error = NULL, "
                "conflict_json = NULL, next_retry_at = NULL WHERE id = ?",
                (now, now, row_id),
            )
        elif outcome == "conflict":
            conflict = res.get("conflict") if isinstance(res.get("conflict"), dict) else {}
            message = str(conflict.get("message") or res.get("message") or "同步冲突")
            conn.execute(
                "UPDATE term_outbox SET state = 'conflict', updated_at = ?, conflict_json = ?, last_error = ? WHERE id = ?",
                (now, dumps(conflict), message, row_id),
            )
        elif outcome == "unsupported":
            conn.execute(
                "UPDATE term_outbox SET state = 'unsupported', updated_at = ?, last_error = ?, next_retry_at = NULL WHERE id = ?",
                (now, res.get("message"), row_id),
            )
        elif outcome == "retry":
            delay = RETRY_BACKOFF_MS[min(attempts - 1, len(RETRY_BACKOFF_MS) - 1)]
            conn.execute(
                "UPDATE term_outbox SET state = 'pending', updated_at = ?, attempts = ?, next_retry_at = ?, last_error = ? "
                "WHERE id = ?",
                (now, attempts, now + delay, res.get("message"), row_id),
            )
        else:
            conn.execute(
                "UPDATE term_outbox SET state = 'failed', updated_at = ?, last_error = ?, next_retry_at = NULL WHERE id = ?",
                (now, res.get("message") or "同步失败", row_id),
            )
    return {
        "id": row_id,
        "op": op,
        "entity": row["entity"],
        "entity_id": row["entity_id"],
        "outcome": outcome,
        "message": res.get("message"),
        "conflict": res.get("conflict"),
        "attempts": attempts,
    }


# =====================================================================
# 7) 拉取
# =====================================================================


def _apply_remote_proposal(db: Any, tpid: str, remote: dict[str, Any]) -> None:
    local = db.query_one("SELECT * FROM term_proposal WHERE tpid = ?", (str(tpid),))
    if local is None:
        return
    now = _now()
    accepted_tsid, accepted_teid = _map_remote_acceptance(db, local, remote)
    first_seen = _iso_to_ms(remote.get("first_seen_at")) or local["first_seen_at"] or now
    last_seen = _iso_to_ms(remote.get("last_seen_at")) or now
    edit_ms = _iso_to_ms(remote.get("edit_time")) or now
    with db.transaction() as conn:
        conn.execute(
            "UPDATE term_proposal SET source = ?, source_key = ?, dedupe_key = ?, category = ?, aliases_json = ?, "
            "target = ?, variants_json = ?, confidence = ?, relations_json = ?, evidence_json = ?, note = ?, reject_reason = ?, "
            "occurrence_count = ?, page_count = ?, status = ?, accepted_tsid = ?, accepted_teid = ?, origin = ?, "
            "run_ids_json = ?, online_tpid = ?, online_edit_time = ?, dirty = 0, first_seen_at = ?, last_seen_at = ?, "
            "updated_at = ? WHERE tpid = ?",
            (
                str(remote.get("source") or local["source"]),
                str(remote.get("source_key") or local["source_key"]),
                str(remote.get("dedupe_key") or local["dedupe_key"]),
                str(remote.get("category") or "concept"),
                dumps(remote.get("aliases") if isinstance(remote.get("aliases"), list) else []),
                str(remote.get("target") or ""),
                dumps(_remote_variants(remote)),
                remote.get("confidence"),
                dumps(remote.get("relations") if isinstance(remote.get("relations"), list) else []),
                dumps(remote.get("evidence") if isinstance(remote.get("evidence"), list) else []),
                str(remote.get("note") or ""),
                str(remote.get("reject_reason") or ""),
                int(remote.get("occurrence_count") or 1),
                int(remote.get("page_count") or 0),
                str(remote.get("status") or "pending"),
                accepted_tsid,
                accepted_teid,
                str(remote.get("origin") or "llm"),
                dumps(remote.get("run_ids") if isinstance(remote.get("run_ids"), list) else []),
                str(remote.get("id") or local["online_tpid"] or ""),
                remote.get("edit_time"),
                min(int(local["first_seen_at"] or first_seen), first_seen),
                last_seen,
                edit_ms,
                str(tpid),
            ),
        )


def _remote_variants(remote: dict[str, Any]) -> list[dict[str, Any]]:
    raw = remote.get("variants")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("target"):
            continue
        out.append(
            {
                "target": str(item["target"]),
                "count": int(item.get("count") or 1),
                "confidence": item.get("confidence"),
                "run_ids": [str(x) for x in (item.get("run_ids") or []) if x],
                "see_pages": [str(x) for x in (item.get("see_pages") or []) if x is not None],
                "first_page": item.get("first_page"),
                "last_page": item.get("last_page"),
            }
        )
    return out


def _map_remote_acceptance(db: Any, local: Any, remote: dict[str, Any]) -> tuple[str | None, str | None]:
    """把线上 accepted_term_set/accepted_entry 映射为本地 tsid/teid（按 online 映射 + source_key）。"""
    remote_tsid = remote.get("accepted_term_set")
    remote_teid = remote.get("accepted_entry")
    if not remote_tsid:
        return None, None
    local_set = db.query_one("SELECT * FROM term_set WHERE online_tsid = ?", (str(remote_tsid),))
    if local_set is None:
        return None, None
    tsid = str(local_set["tsid"])
    if not remote_teid:
        return tsid, None
    source_key = str(remote.get("source_key") or svc.source_key_of(str(remote.get("source") or "")))
    entry = db.query_one(
        "SELECT teid FROM term_entry WHERE tsid = ? AND source_key = ? AND deleted_at IS NULL",
        (tsid, source_key),
    )
    return tsid, (str(entry["teid"]) if entry is not None else None)


def _insert_remote_proposal(db: Any, pid: str, target: str, remote: dict[str, Any]) -> str:
    now = _now()
    tpid = svc.new_tpid()
    accepted_tsid, accepted_teid = _map_remote_acceptance(db, None, remote)
    first_seen = _iso_to_ms(remote.get("first_seen_at")) or now
    last_seen = _iso_to_ms(remote.get("last_seen_at")) or now
    edit_ms = _iso_to_ms(remote.get("edit_time")) or now
    source = str(remote.get("source") or "")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO term_proposal(tpid, pid, source_language, target_language, source, source_key, dedupe_key, "
            "category, aliases_json, target, variants_json, confidence, relations_json, evidence_json, note, reject_reason, "
            "occurrence_count, page_count, status, accepted_tsid, accepted_teid, origin, run_ids_json, created_by, "
            "updated_by, online_tpid, online_edit_time, dirty, first_seen_at, last_seen_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'online', 'online', ?, ?, 0, ?, ?, ?, ?)",
            (
                tpid,
                str(pid),
                str(remote.get("source_language") or ""),
                target,
                source,
                str(remote.get("source_key") or svc.source_key_of(source)),
                str(remote.get("dedupe_key") or svc.dedupe_key_of(source)),
                str(remote.get("category") or "concept"),
                dumps(remote.get("aliases") if isinstance(remote.get("aliases"), list) else []),
                str(remote.get("target") or ""),
                dumps(_remote_variants(remote)),
                remote.get("confidence"),
                dumps(remote.get("relations") if isinstance(remote.get("relations"), list) else []),
                dumps(remote.get("evidence") if isinstance(remote.get("evidence"), list) else []),
                str(remote.get("note") or ""),
                str(remote.get("reject_reason") or ""),
                int(remote.get("occurrence_count") or 1),
                int(remote.get("page_count") or 0),
                str(remote.get("status") or "pending"),
                accepted_tsid,
                accepted_teid,
                str(remote.get("origin") or "llm"),
                dumps(remote.get("run_ids") if isinstance(remote.get("run_ids"), list) else []),
                str(remote.get("id") or ""),
                remote.get("edit_time"),
                first_seen,
                last_seen,
                edit_ms,
                edit_ms,
            ),
        )
    return tpid


def _pull_selections(db: Any, client: Any, pid: str, online_pid: str, stats: dict[str, Any]) -> None:
    """B2 显式引用拉取：本地 clean → 线上变化覆盖本地（线上 id 映射为本地 id）；
    本地 dirty 且线上也变 → 建 ``selection.pull`` 冲突；线上无法映射的 id 保留在快照中。"""
    for target in _selection_targets_for_project(db, pid):
        try:
            remote = _remote_selection_shape(
                client.get_term_selections(online_pid, target=target)
            )
        except ServerError as exc:
            if exc.status_code in (403, 404, 405):
                stats.setdefault("unsupported_notes", []).append(
                    {"what": "term_selections", "pid": pid, "target_language": target}
                )
                continue
            raise
        state = _selection_state(db, pid, target)
        local_snap = _local_selection_snapshot(db, pid, target)
        entity_id = f"{pid}:{target}"
        if state is None:
            if not (local_snap["term_set_ids"] or local_snap["term_scheme_ids"]):
                if remote["term_set_ids"] or remote["term_scheme_ids"]:
                    if _apply_remote_selection(db, pid, target, remote):
                        stats.setdefault("degraded", []).append(
                            {"what": "term_selections_unmapped", "pid": pid, "target_language": target}
                        )
                    stats["pulled"] += 1
                else:
                    _save_selection_state(db, pid, target, remote=remote, dirty=False)
                continue
            # 升级前已有的本地显式引用：首次建立基线（与线上一致 → clean；否则 dirty 走冲突/推送）
            online_sets, online_schemes, missing = _online_ids_for_local_selection(db, pid, target)
            if (
                not missing
                and set(remote["term_set_ids"]) == online_sets
                and set(remote["term_scheme_ids"]) == online_schemes
            ):
                _save_selection_state(db, pid, target, remote=remote, dirty=False)
                continue
            _save_selection_state(
                db, pid, target, remote={"term_set_ids": [], "term_scheme_ids": []}, dirty=True
            )
            state = _selection_state(db, pid, target)
        dirty = int(state["dirty"] or 0)
        base = _remote_selection_shape(loads_dict(state["remote_json"]))
        if dirty:
            if base == remote:
                continue
            has_conflict = (
                db.query_one(
                    "SELECT 1 FROM term_outbox WHERE entity = 'selection' AND entity_id = ? AND state = 'conflict' LIMIT 1",
                    (entity_id,),
                )
                is not None
            )
            if has_conflict:
                continue
            online_sets, online_schemes, _missing = _online_ids_for_local_selection(db, pid, target)
            if set(remote["term_set_ids"]) == online_sets and set(remote["term_scheme_ids"]) == online_schemes:
                # 线上已与本地一致（例如上一次推送成功但状态未回写）→ 清 dirty，不建无谓冲突
                _save_selection_state(db, pid, target, remote=remote, dirty=False)
                continue
            conflict = {
                "kind": "both_modified",
                "message": "本地与线上显式引用都有修改",
                "entity": "selection",
                "entity_id": entity_id,
                "pid": pid,
                "target_language": target,
                "remote": remote,
                "local": local_snap,
            }
            outbox_id = _create_pull_conflict(
                db,
                entity="selection",
                entity_id=entity_id,
                op="selection.pull",
                conflict=conflict,
                pid=pid,
                target_language=target,
            )
            stats["conflicts"].append(f"outbox:{outbox_id}" if outbox_id else "outbox:0")
            continue
        if base == remote:
            continue
        if _apply_remote_selection(db, pid, target, remote):
            stats.setdefault("degraded", []).append(
                {"what": "term_selections_unmapped", "pid": pid, "target_language": target}
            )
        stats["pulled"] += 1


def _pull_project(db: Any, client: Any, pid: str, stats: dict[str, Any]) -> None:
    online_pid = online_pid_for_local(db, pid)
    if online_pid is None:
        return
    try:
        remote_sets = client.list_term_sets(online_pid)
    except ServerError as exc:
        if exc.status_code in (403, 404):
            return
        raise
    local_sets = db.query_all("SELECT * FROM term_set WHERE pid = ?", (str(pid),))
    by_online = {str(r["online_tsid"]): r for r in local_sets if r["online_tsid"]}
    remote_ids = {str(s.get("id")) for s in remote_sets if s.get("id")}
    for remote in remote_sets:
        rid = str(remote.get("id") or "")
        if not rid:
            continue
        local = by_online.get(rid)
        if local is None:
            candidates = [
                r
                for r in local_sets
                if not r["online_tsid"]
                and r["deleted_at"] is None
                and r["origin"] == "local"
                and r["target_language"] == remote.get("target_language")
                and r["name"] == remote.get("name")
            ]
            if candidates:
                local = candidates[0]
                if int(local["dirty"] or 0):
                    continue
        if local is None:
            owner_online = (
                str((remote.get("project") or {}).get("id"))
                if isinstance(remote.get("project"), dict) and (remote.get("project") or {}).get("id")
                else ""
            )
            owner_local = local_pid_for_online(db, owner_online)
            if not owner_local:
                continue
            entries = client.list_term_entries(online_pid, rid)
            _insert_mirror_set(db, owner_local, remote, entries)
            stats["pulled"] += 1
            continue
        if local["deleted_at"] is not None:
            if rid in remote_ids:
                _purge_set_row(db, str(local["tsid"]))
            continue
        # 已有未决冲突（push 冲突 / 上一次 pull 冲突）→ 不重复建 pull 冲突
        if (
            db.query_one(
                "SELECT 1 FROM term_outbox WHERE entity = 'term_set' AND entity_id = ? AND state = 'conflict' LIMIT 1",
                (str(local["tsid"]),),
            )
            is not None
        ):
            continue
        base = local["online_edit_time"]
        remote_edit = remote.get("edit_time")
        if local["online_tsid"] and remote_edit == base:
            continue
        if int(local["dirty"] or 0):
            if local["online_tsid"] and base is not None and remote_edit != base:
                entries = client.list_term_entries(online_pid, rid)
                local_entries = [
                    rec.entry_to_api(e)
                    for e in db.query_all(
                        "SELECT * FROM term_entry WHERE tsid = ? AND deleted_at IS NULL ORDER BY sort, created_at, teid",
                        (str(local["tsid"]),),
                    )
                ]
                conflict = {
                    "kind": "both_modified",
                    "message": "本地与线上术语集都有修改",
                    "entity": "term_set",
                    "entity_id": str(local["tsid"]),
                    "pid": pid,
                    "target_language": str(local["target_language"]),
                    "remote": {"set": remote, "entries": entries},
                    "local": {
                        "set": rec.term_set_to_api(local, svc._project_name(db, pid)),  # noqa: SLF001
                        "entries": local_entries,
                    },
                }
                outbox_id = _create_pull_conflict(
                    db,
                    entity="term_set",
                    entity_id=str(local["tsid"]),
                    op="ts.pull",
                    conflict=conflict,
                    pid=pid,
                    target_language=str(local["target_language"]),
                )
                stats["conflicts"].append(f"outbox:{outbox_id}" if outbox_id else "outbox:0")
            continue
        entries = client.list_term_entries(online_pid, rid)
        _apply_remote_set(db, str(local["tsid"]), remote, entries)
        stats["pulled"] += 1
    for local in local_sets:
        otsid = local["online_tsid"]
        if not otsid or str(otsid) in remote_ids:
            continue
        if local["deleted_at"] is not None:
            _purge_set_row(db, str(local["tsid"]))
            continue
        if (
            db.query_one(
                "SELECT 1 FROM term_outbox WHERE entity = 'term_set' AND entity_id = ? AND state = 'conflict' LIMIT 1",
                (str(local["tsid"]),),
            )
            is not None
        ):
            continue
        if int(local["dirty"] or 0) and local["online_edit_time"] is not None:
            local_entries = [
                rec.entry_to_api(e)
                for e in db.query_all(
                    "SELECT * FROM term_entry WHERE tsid = ? AND deleted_at IS NULL ORDER BY sort, created_at, teid",
                    (str(local["tsid"]),),
                )
            ]
            conflict = {
                "kind": "remote_deleted",
                "message": "线上术语集已被删除，本地仍有修改",
                "entity": "term_set",
                "entity_id": str(local["tsid"]),
                "pid": pid,
                "target_language": str(local["target_language"]),
                "remote": None,
                "local": {"set": rec.term_set_to_api(local, svc._project_name(db, pid)), "entries": local_entries},  # noqa: SLF001
            }
            outbox_id = _create_pull_conflict(
                db,
                entity="term_set",
                entity_id=str(local["tsid"]),
                op="ts.pull",
                conflict=conflict,
                pid=pid,
                target_language=str(local["target_language"]),
            )
            stats["conflicts"].append(f"outbox:{outbox_id}" if outbox_id else "outbox:0")
            continue
        _apply_remote_deleted_set(db, str(local["tsid"]))
        stats["pulled"] += 1
    try:
        _pull_selections(db, client, pid, online_pid, stats)
    except ServerError as exc:
        stats["errors"].append(
            {"op": "pull.selections", "pid": pid, "error": _server_message(exc), "status": exc.status_code}
        )
    except Exception as exc:  # noqa: BLE001 - 显式引用拉取失败不阻断其它术语拉取
        logger.exception("pull selections failed pid=%s", pid)
        stats["errors"].append({"op": "pull.selections", "pid": pid, "error": str(exc)})


def _pull_project_set(db: Any, client: Any, psid: str, stats: dict[str, Any]) -> None:
    mapping = get_mapping(db, psid)
    if mapping is None:
        return
    team_id = mapping["online_team_id"]
    online_psid = mapping["online_project_set_id"]
    try:
        remote_schemes = client.list_term_schemes(team_id, online_psid)
    except ServerError as exc:
        if exc.status_code in (403, 404):
            return
        raise
    local_schemes = db.query_all("SELECT * FROM term_scheme WHERE project_set_sid = ?", (str(psid),))
    by_online = {str(r["online_scid"]): r for r in local_schemes if r["online_scid"]}
    remote_ids = {str(s.get("id")) for s in remote_schemes if s.get("id")}
    for remote in remote_schemes:
        rid = str(remote.get("id") or "")
        if not rid:
            continue
        local = by_online.get(rid)
        if local is None:
            candidates = [
                r
                for r in local_schemes
                if not r["online_scid"]
                and r["deleted_at"] is None
                and r["origin"] == "local"
                and r["target_language"] == remote.get("target_language")
                and r["name"] == remote.get("name")
            ]
            if candidates:
                local = candidates[0]
                if int(local["dirty"] or 0):
                    continue
            else:
                full = client.get_term_scheme(team_id, online_psid, rid).get("scheme")
                if not isinstance(full, dict):
                    continue
                _insert_mirror_scheme(db, psid, mapping, full)
                stats["pulled"] += 1
                continue
        if local["deleted_at"] is not None:
            if rid in remote_ids:
                _purge_scheme_row(db, str(local["scid"]))
            continue
        if (
            db.query_one(
                "SELECT 1 FROM term_outbox WHERE entity = 'term_scheme' AND entity_id = ? AND state = 'conflict' LIMIT 1",
                (str(local["scid"]),),
            )
            is not None
        ):
            continue
        base = local["online_edit_time"]
        remote_edit = remote.get("edit_time")
        if local["online_scid"] and remote_edit == base:
            continue
        if int(local["dirty"] or 0):
            if local["online_scid"] and base is not None and remote_edit != base:
                full = client.get_term_scheme(team_id, online_psid, rid).get("scheme") or remote
                conflict = {
                    "kind": "both_modified",
                    "message": "本地与线上术语方案都有修改",
                    "entity": "term_scheme",
                    "entity_id": str(local["scid"]),
                    "local_project_set_sid": psid,
                    "remote": {"scheme": full},
                    "local": {"scheme": rec.scheme_to_api(local, svc._scheme_entries(db, str(local["scid"])))},  # noqa: SLF001
                }
                outbox_id = _create_pull_conflict(
                    db,
                    entity="term_scheme",
                    entity_id=str(local["scid"]),
                    op="scheme.pull",
                    conflict=conflict,
                    project_set_sid=psid,
                    target_language=str(local["target_language"]),
                )
                stats["conflicts"].append(f"outbox:{outbox_id}" if outbox_id else "outbox:0")
            continue
        full = client.get_term_scheme(team_id, online_psid, rid).get("scheme")
        if not isinstance(full, dict):
            continue
        _apply_remote_scheme(db, str(local["scid"]), full)
        stats["pulled"] += 1
    for local in local_schemes:
        oscid = local["online_scid"]
        if not oscid or str(oscid) in remote_ids:
            continue
        if local["deleted_at"] is not None:
            _purge_scheme_row(db, str(local["scid"]))
            continue
        if (
            db.query_one(
                "SELECT 1 FROM term_outbox WHERE entity = 'term_scheme' AND entity_id = ? AND state = 'conflict' LIMIT 1",
                (str(local["scid"]),),
            )
            is not None
        ):
            continue
        if int(local["dirty"] or 0) and local["online_edit_time"] is not None:
            conflict = {
                "kind": "remote_deleted",
                "message": "线上术语方案已被删除，本地仍有修改",
                "entity": "term_scheme",
                "entity_id": str(local["scid"]),
                "local_project_set_sid": psid,
                "remote": None,
                "local": {"scheme": rec.scheme_to_api(local, svc._scheme_entries(db, str(local["scid"])))},  # noqa: SLF001
            }
            outbox_id = _create_pull_conflict(
                db,
                entity="term_scheme",
                entity_id=str(local["scid"]),
                op="scheme.pull",
                conflict=conflict,
                project_set_sid=psid,
                target_language=str(local["target_language"]),
            )
            stats["conflicts"].append(f"outbox:{outbox_id}" if outbox_id else "outbox:0")
            continue
        _apply_remote_deleted_scheme(db, str(local["scid"]))
        stats["pulled"] += 1


def _pull_proposals(db: Any, client: Any, pid: str, targets: list[str], stats: dict[str, Any]) -> None:
    online_pid = online_pid_for_local(db, pid)
    if online_pid is None:
        return
    for target in targets:
        if not target:
            continue
        try:
            items = _list_remote_proposals_all(client, online_pid, target, include_evidence=True)
        except ServerError as exc:
            if exc.status_code in (404, 405):
                stats.setdefault("unsupported_notes", []).append(
                    {"what": "term_proposals", "pid": pid, "target_language": target}
                )
                continue
            raise
        for remote in items:
            if not isinstance(remote, dict):
                continue
            dk = str(remote.get("dedupe_key") or "") or svc.dedupe_key_of(str(remote.get("source") or ""))
            if not dk:
                continue
            local = db.query_one(
                "SELECT * FROM term_proposal WHERE pid = ? AND target_language = ? AND dedupe_key = ?",
                (str(pid), target, dk),
            )
            if local is not None and int(local["dirty"] or 0):
                continue
            if (
                local is not None
                and local["online_tpid"] == str(remote.get("id") or "")
                and local["online_edit_time"] == remote.get("edit_time")
            ):
                continue
            if local is None:
                _insert_remote_proposal(db, str(pid), target, remote)
                stats["pulled"] += 1
            else:
                _apply_remote_proposal(db, str(local["tpid"]), remote)
                stats["pulled"] += 1


# =====================================================================
# 8) run_sync（推 → 拉 → 状态）
# =====================================================================


def _save_sync_state(db: Any, scope_key: str, *, stats: dict[str, Any], error: str | None) -> None:
    now = _now()
    with db.transaction() as conn:
        existing = conn.execute("SELECT scope_key FROM term_sync_state WHERE scope_key = ?", (scope_key,)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO term_sync_state(scope_key, last_sync_at, last_error, stats_json) VALUES (?, ?, ?, ?)",
                (scope_key, now, error, dumps(stats)),
            )
        else:
            conn.execute(
                "UPDATE term_sync_state SET last_sync_at = ?, last_error = ?, stats_json = ? WHERE scope_key = ?",
                (now, error, dumps(stats), scope_key),
            )


def run_sync(
    db: Any,
    data_dir: Any = None,
    *,
    scope: str = "all",
    pid: str | None = None,
    project_set_sid: str | None = None,
    force: bool = True,
    client: Any = None,
    client_factory: Callable[[], Any] | None = None,
    server: Any = None,
) -> dict[str, Any]:
    """手动/后台同步入口：进程内串行（RLock）后委托 ``_run_sync_impl``。"""
    with _SYNC_LOCK:
        return _run_sync_impl(
            db,
            data_dir,
            scope=scope,
            pid=pid,
            project_set_sid=project_set_sid,
            force=force,
            client=client,
            client_factory=client_factory,
            server=server,
        )


def _run_sync_impl(
    db: Any,
    data_dir: Any = None,
    *,
    scope: str = "all",
    pid: str | None = None,
    project_set_sid: str | None = None,
    force: bool = True,
    client: Any = None,
    client_factory: Callable[[], Any] | None = None,
    server: Any = None,
) -> dict[str, Any]:
    """手动/后台同步：扫描 dirty → 入队 → 推（ts/scheme/proposal 顺序）→ 拉 → 汇总。"""
    ensure_tables(db)
    scope = str(scope or "all")
    if scope not in ("all", "project", "project_set"):
        raise TermError(422, CODE_REQUEST_INVALID, "scope 只能是 all / project / project_set")
    now = _now()
    backfill: dict[str, Any] | None = None
    if data_dir is not None:
        try:
            backfill = backfill_project_set_online_map(db, data_dir)
        except Exception:  # noqa: BLE001
            logger.debug("backfill failed in run_sync", exc_info=True)
    all_projects = db.query_all("SELECT * FROM project")
    local_projects = [r for r in all_projects if _is_local_project_row(r)]
    try:
        all_psids = sorted({str(r["id"]) for r in db.query_all("SELECT id FROM local_project_set")})
    except sqlite3.OperationalError:
        all_psids = [DEFAULT_PROJECT_SET_ID]
    if scope == "project":
        if not pid:
            raise TermError(422, CODE_REQUEST_INVALID, "scope=project 需要 pid")
        svc._project_row(db, str(pid))  # noqa: SLF001
        pids = [str(pid)]
        # 项目集方案/继承只要项目集已映射线上就随项目上下文一起同步（task-66）：
        # 本地项目未上传、但所属项目集已有映射时，点「立即同步」也应推该集的方案与继承。
        psid_of_pid = svc.effective_project_set_id(db, str(pid))
        psids = (
            [psid_of_pid]
            if online_pid_for_local(db, str(pid)) is not None or get_mapping(db, psid_of_pid) is not None
            else []
        )
    elif scope == "project_set":
        target_psid = str(project_set_sid or "").strip()
        if not target_psid:
            raise TermError(422, CODE_REQUEST_INVALID, "scope=project_set 需要 project_set_sid")
        psids = [target_psid]
        pids = [
            str(r["pid"])
            for r in local_projects
            if svc.effective_project_set_id(db, str(r["pid"])) == target_psid
        ]
    else:
        pids = [str(r["pid"]) for r in local_projects]
        psids = all_psids

    if client is None:
        if client_factory is not None:
            try:
                client = client_factory()
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "state": "error",
                    "error": f"服务器客户端初始化失败: {exc}",
                    "pushed": 0,
                    "pulled": 0,
                    "conflicts": 0,
                    "skipped": 0,
                    "unsupported": 0,
                    "errors": [{"op": "sync", "error": f"服务器客户端初始化失败: {exc}"}],
                    "mapping": None,
                    "backfill": backfill,
                }
        elif server is not None and getattr(server, "configured", False) and getattr(server, "token", None):
            client = ServerClient(server)
    if client is None:
        return {
            "ok": False,
            "state": "local_only",
            "message": "尚未配置或登录线上服务器；术语库仅本地保存",
            "pushed": 0,
            "pulled": 0,
            "conflicts": 0,
            "skipped": 0,
            "unsupported": 0,
            "errors": [],
            "mapping": get_mapping(db, psids[0]) if len(psids) == 1 else None,
            "backfill": backfill,
            "detail": {"scope": scope, "pids": pids, "psids": psids, "reason": "not_configured"},
        }

    # ---- 1) 扫描 dirty → 入队（覆盖「上传后才绑定」的历史本地修改）----
    for p in pids:
        if online_pid_for_local(db, p) is None:
            continue
        for r in db.query_all(
            "SELECT tsid FROM term_set WHERE pid = ? AND origin = 'local' AND dirty = 1 "
            "AND (deleted_at IS NULL OR online_tsid IS NOT NULL)",
            (p,),
        ):
            # reset=False：已有 pending/failed/conflict 行保持状态与退避，避免同一轮被自己重置后跳过
            enqueue_term_set(db, str(r["tsid"]), reset=False)
        for r in db.query_all(
            "SELECT DISTINCT target_language FROM term_proposal WHERE pid = ? AND dirty = 1 AND deleted_at IS NULL",
            (p,),
        ):
            enqueue_proposals(db, p, str(r["target_language"]), reset=False)
        try:
            enqueue_dirty_selections(db, p, reset=False)
        except sqlite3.OperationalError:
            logger.debug("selection sync state table missing (old db)", exc_info=True)
    for ps in psids:
        if get_mapping(db, ps) is None:
            continue
        for r in db.query_all(
            "SELECT scid FROM term_scheme WHERE project_set_sid = ? AND origin = 'local' AND dirty = 1", (ps,)
        ):
            enqueue_term_scheme(db, str(r["scid"]), reset=False)

    # ---- 2) 推 ----
    stats: dict[str, Any] = {
        "pushed": 0,
        "pulled": 0,
        "conflicts": [],
        "skipped": 0,
        "unsupported": 0,
        "errors": [],
        "degraded": [],
        "paused": False,
    }
    rows = db.query_all("SELECT * FROM term_outbox ORDER BY id")
    pid_set = set(pids)
    psid_set = set(psids)
    candidates: list[Any] = []
    for r in rows:
        in_scope = False
        if r["pid"] is not None and str(r["pid"]) in pid_set:
            in_scope = True
        if r["local_project_set_sid"] is not None and str(r["local_project_set_sid"]) in psid_set:
            in_scope = True
        if in_scope:
            candidates.append(r)
    candidates.sort(key=lambda r: (OP_RANK.get(str(r["op"]), 99), int(r["id"])))
    for r in candidates:
        state = str(r["state"])
        if state == "done":
            continue
        if state == "conflict":
            stats["conflicts"].append(f"outbox:{r['id']}")
            continue
        if state == "unsupported":
            if not force:
                stats["unsupported"] += 1
                stats["degraded"].append(str(r["last_error"] or "线上候选接口未部署"))
                continue
        if state == "failed" and not force:
            stats["errors"].append(
                {
                    "id": int(r["id"]),
                    "op": r["op"],
                    "entity": r["entity"],
                    "entity_id": r["entity_id"],
                    "error": r["last_error"] or "同步失败（此前）",
                }
            )
            continue
        if state == "pending" and not force:
            nxt = r["next_retry_at"]
            if nxt is not None and int(nxt) > now:
                stats["skipped"] += 1
                continue
        res = _process_outbox_row(db, client, r, force=force)
        outcome = res["outcome"]
        if outcome == "done":
            stats["pushed"] += 1
        elif outcome == "conflict":
            stats["conflicts"].append(f"outbox:{res['id']}")
        elif outcome == "unsupported":
            stats["unsupported"] += 1
            stats["degraded"].append(str(res.get("message") or "线上候选接口未部署"))
        elif outcome == "failed":
            stats["errors"].append(
                {
                    "id": res["id"],
                    "op": res["op"],
                    "entity": res["entity"],
                    "entity_id": res["entity_id"],
                    "error": res.get("message"),
                }
            )
            if res.get("message") and "401" in str(res.get("message")):
                stats["paused"] = True
                break
        elif outcome == "retry":
            stats["errors"].append(
                {
                    "id": res["id"],
                    "op": res["op"],
                    "entity": res["entity"],
                    "entity_id": res["entity_id"],
                    "error": res.get("message"),
                    "retry": True,
                }
            )

    # ---- 3) 拉 ----
    if not stats["paused"]:
        for p in pids:
            if online_pid_for_local(db, p) is None:
                continue
            try:
                _pull_project(db, client, p, stats)
            except ServerError as exc:
                stats["errors"].append(
                    {"op": "pull.project", "pid": p, "error": _server_message(exc), "status": exc.status_code}
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("pull project terms failed pid=%s", p)
                stats["errors"].append({"op": "pull.project", "pid": p, "error": str(exc)})
            try:
                prow = db.query_one("SELECT target_languages_json FROM project WHERE pid = ?", (p,))
                targets = sorted(
                    {
                        str(x)
                        for x in loads_list(prow["target_languages_json"] if prow is not None else "[]")
                        if isinstance(x, str)
                    }
                )
                if targets:
                    _pull_proposals(db, client, p, targets, stats)
            except ServerError as exc:
                stats["errors"].append(
                    {"op": "pull.proposals", "pid": p, "error": _server_message(exc), "status": exc.status_code}
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("pull proposals failed pid=%s", p)
                stats["errors"].append({"op": "pull.proposals", "pid": p, "error": str(exc)})
        for ps in psids:
            if get_mapping(db, ps) is None:
                continue
            try:
                _pull_project_set(db, client, ps, stats)
            except ServerError as exc:
                stats["errors"].append(
                    {
                        "op": "pull.project_set",
                        "project_set_sid": ps,
                        "error": _server_message(exc),
                        "status": exc.status_code,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("pull project set terms failed psid=%s", ps)
                stats["errors"].append({"op": "pull.project_set", "project_set_sid": ps, "error": str(exc)})

    # ---- 4) 记录同步状态 ----
    unsupported_notes = stats.pop("unsupported_notes", [])
    if unsupported_notes:
        stats["unsupported"] += len(unsupported_notes)
        stats["degraded"].append("线上服务器未部署候选接口（D1–D8），候选仅本地保存")
    error_text: str | None = None
    if stats["errors"]:
        first = stats["errors"][0]
        error_text = str(first.get("error") or "同步存在错误")[:500]
    state_stats = {
        "pushed": stats["pushed"],
        "pulled": stats["pulled"],
        "conflicts": len(stats["conflicts"]),
        "errors": len(stats["errors"]),
        "unsupported": stats["unsupported"],
        "paused": stats["paused"],
    }
    for ps in psids:
        _save_sync_state(db, f"project_set:{ps}", stats=state_stats, error=error_text)
    for p in pids:
        _save_sync_state(db, f"project:{p}", stats=state_stats, error=error_text)

    status = sync_status(
        db,
        None,
        pid=(pids[0] if scope == "project" and pids else None),
        project_set_sid=(psids[0] if scope == "project_set" and psids else None),
    )
    return {
        "ok": not stats["errors"] and not stats["paused"],
        "state": status["state"],
        "pushed": stats["pushed"],
        "pulled": stats["pulled"],
        "conflicts": len(stats["conflicts"]),
        "conflict_ids": stats["conflicts"],
        "skipped": stats["skipped"],
        "unsupported": stats["unsupported"],
        "errors": stats["errors"],
        "degraded": stats["degraded"],
        "paused": stats["paused"],
        "mapping": get_mapping(db, psids[0]) if len(psids) == 1 else None,
        "backfill": backfill,
        "detail": {
            "scope": scope,
            "pids": pids,
            "psids": psids,
            "pushed": stats["pushed"],
            "pulled": stats["pulled"],
            "conflicts": len(stats["conflicts"]),
            "errors": len(stats["errors"]),
            "unsupported": stats["unsupported"],
        },
    }


# =====================================================================
# 9) 冲突解决
# =====================================================================


def _parse_conflict_id(conflict_id: Any) -> int:
    text = str(conflict_id or "").strip()
    if text.startswith("outbox:"):
        text = text[len("outbox:") :]
    try:
        return int(text)
    except (TypeError, ValueError):
        raise TermError(404, CODE_SYNC_CONFLICT, f"同步冲突不存在: {conflict_id}") from None


def resolve_conflict(
    db: Any,
    conflict_id: Any,
    choice: str,
    *,
    client: Any = None,
    data_dir: Any = None,
) -> dict[str, Any]:
    """解决冲突：``local``（本地覆盖线上）/ ``remote``（采用线上）/ ``later``（保留）。"""
    ensure_tables(db)
    if choice not in ("local", "remote", "later"):
        raise TermError(422, CODE_REQUEST_INVALID, "choice 只能是 local / remote / later")
    row_id = _parse_conflict_id(conflict_id)
    row = db.query_one("SELECT * FROM term_outbox WHERE id = ?", (row_id,))
    if row is None or row["state"] != "conflict":
        raise TermError(404, CODE_SYNC_CONFLICT, "同步冲突不存在或已解决")
    conflict = loads_dict(row["conflict_json"])
    entity = str(row["entity"])
    entity_id = str(row["entity_id"])
    pid = str(row["pid"]) if row["pid"] else None
    psid = str(row["local_project_set_sid"]) if row["local_project_set_sid"] else None
    cid = f"outbox:{row_id}"
    if choice == "later":
        return {
            "ok": True,
            "choice": "later",
            "state": "conflict",
            "conflict_id": cid,
            "message": "已保留冲突，稍后处理",
        }
    remote = conflict.get("remote")
    now = _now()
    if choice == "remote":
        if entity == "term_set":
            if isinstance(remote, dict) and isinstance(remote.get("set"), dict):
                _apply_remote_set(db, entity_id, remote["set"], remote.get("entries") if isinstance(remote.get("entries"), list) else [])
            else:
                _apply_remote_deleted_set(db, entity_id)
        elif entity == "term_scheme":
            if isinstance(remote, dict) and isinstance(remote.get("scheme"), dict):
                _apply_remote_scheme(db, entity_id, remote["scheme"])
            else:
                _apply_remote_deleted_scheme(db, entity_id)
        elif entity == "selection":
            target = str(row["target_language"] or "")
            conflict_pid = str(row["pid"] or entity_id.split(":", 1)[0])
            _apply_remote_selection(db, conflict_pid, target, remote if isinstance(remote, dict) else {})
        with db.transaction() as conn:
            conn.execute(
                "UPDATE term_outbox SET state = 'done', conflict_json = NULL, last_error = NULL, sent_at = ?, updated_at = ? WHERE id = ?",
                (now, now, row_id),
            )
            # 同实体可能还有 pending 推送行，避免旧 edit 再推：把该实体 pending 行标记 done
            conn.execute(
                "UPDATE term_outbox SET state = 'done', updated_at = ?, last_error = NULL WHERE entity = ? AND entity_id = ? "
                "AND state = 'pending' AND id != ?",
                (now, entity, entity_id, row_id),
            )
        return {
            "ok": True,
            "choice": "remote",
            "state": "synced",
            "conflict_id": cid,
            "message": "已采用线上版本",
        }
    # choice == "local"
    if entity == "term_set":
        local = db.query_one("SELECT * FROM term_set WHERE tsid = ?", (entity_id,))
        if local is None:
            with db.transaction() as conn:
                conn.execute("UPDATE term_outbox SET state = 'done', conflict_json = NULL, updated_at = ? WHERE id = ?", (now, row_id))
            return {"ok": True, "choice": "local", "state": "synced", "conflict_id": cid, "message": "本地术语集已不存在，冲突已关闭"}
        remote_set = remote.get("set") if isinstance(remote, dict) else None
        updates: list[str] = ["dirty = 1", "updated_at = ?", "version = version + 1"]
        params: list[Any] = [now]
        if isinstance(remote_set, dict) and remote_set.get("edit_time"):
            updates.append("online_edit_time = ?")
            params.append(remote_set.get("edit_time"))
            if remote_set.get("id"):
                updates.append("online_tsid = ?")
                params.append(str(remote_set["id"]))
        elif remote is None:
            # 线上已删：清映射后重建
            updates.extend(["online_tsid = NULL", "online_edit_time = NULL"])
        params.append(entity_id)
        with db.transaction() as conn:
            conn.execute(f"UPDATE term_set SET {', '.join(updates)} WHERE tsid = ?", params)  # noqa: S608
            conn.execute(
                "UPDATE term_outbox SET state = 'pending', conflict_json = NULL, last_error = NULL, attempts = 0, "
                "next_retry_at = ?, updated_at = ?, base_rev = (SELECT online_edit_time FROM term_set WHERE tsid = ?) WHERE id = ?",
                (now - 1, now, entity_id, row_id),
            )
    elif entity == "term_scheme":
        local = db.query_one("SELECT * FROM term_scheme WHERE scid = ?", (entity_id,))
        if local is None:
            with db.transaction() as conn:
                conn.execute("UPDATE term_outbox SET state = 'done', conflict_json = NULL, updated_at = ? WHERE id = ?", (now, row_id))
            return {"ok": True, "choice": "local", "state": "synced", "conflict_id": cid, "message": "本地术语方案已不存在，冲突已关闭"}
        remote_full = remote.get("scheme") if isinstance(remote, dict) else None
        updates = ["dirty = 1", "updated_at = ?", "version = version + 1"]
        params = [now]
        if isinstance(remote_full, dict) and remote_full.get("edit_time"):
            updates.append("online_edit_time = ?")
            params.append(remote_full.get("edit_time"))
            if remote_full.get("id"):
                updates.append("online_scid = ?")
                params.append(str(remote_full["id"]))
        elif remote is None:
            updates.extend(["online_scid = NULL", "online_edit_time = NULL"])
        params.append(entity_id)
        with db.transaction() as conn:
            conn.execute(f"UPDATE term_scheme SET {', '.join(updates)} WHERE scid = ?", params)  # noqa: S608
            conn.execute(
                "UPDATE term_outbox SET state = 'pending', conflict_json = NULL, last_error = NULL, attempts = 0, "
                "next_retry_at = ?, updated_at = ?, base_rev = (SELECT online_edit_time FROM term_scheme WHERE scid = ?) WHERE id = ?",
                (now - 1, now, entity_id, row_id),
            )
    elif entity == "selection":
        target = str(row["target_language"] or "")
        conflict_pid = str(row["pid"] or entity_id.split(":", 1)[0])
        remote_sel = _remote_selection_shape(remote if isinstance(remote, dict) else {})
        _save_selection_state(db, conflict_pid, target, remote=remote_sel, dirty=True)
        with db.transaction() as conn:
            conn.execute(
                "UPDATE term_outbox SET op = 'selection.push', state = 'pending', conflict_json = NULL, "
                "last_error = NULL, attempts = 0, next_retry_at = ?, updated_at = ? WHERE id = ?",
                (now - 1, now, row_id),
            )
    else:
        raise TermError(409, CODE_SYNC_CONFLICT, f"该冲突类型不支持本地覆盖: {entity}")

    sync_summary: dict[str, Any] | None = None
    if client is not None:
        if pid:
            sync_summary = run_sync(db, data_dir, scope="project", pid=pid, force=True, client=client)
        elif psid:
            sync_summary = run_sync(db, data_dir, scope="project_set", project_set_sid=psid, force=True, client=client)
        else:
            sync_summary = run_sync(db, data_dir, scope="all", force=True, client=client)
    return {
        "ok": True,
        "choice": "local",
        "state": (sync_summary or {}).get("state", "pending"),
        "conflict_id": cid,
        "message": "已选择本地覆盖线上" + ("，并已重新推送" if sync_summary is not None else "；将在下次同步时推送"),
        "sync": sync_summary,
    }


# =====================================================================
# 10) 后台 worker（可选；自动同步）
# =====================================================================


def terms_contexts(db: Any, data_dir: Any = None) -> dict[str, Any]:
    """``GET /local/v1/terms/contexts``：左栏数据（项目集 / 项目 / 映射 / 术语计数）。"""
    ensure_tables(db)
    if data_dir is not None:
        try:
            backfill_project_set_online_map(db, data_dir)
        except Exception:  # noqa: BLE001
            logger.debug("backfill failed in terms_contexts", exc_info=True)
    try:
        from ..api.local_project_sets import ensure_table as _ensure_local_sets  # noqa: PLC0415

        _ensure_local_sets(db)
    except Exception:  # noqa: BLE001 - 单测/无 app 场景容忍
        pass
    try:
        ps_rows = db.query_all(
            "SELECT * FROM local_project_set ORDER BY is_default DESC, sort ASC, created_at ASC"
        )
    except sqlite3.OperationalError:
        ps_rows = []
    if not ps_rows:
        ps_rows = [{"id": DEFAULT_PROJECT_SET_ID, "name": "本地", "intro": "", "is_default": 1}]
    ps_map = svc._effective_psid_map(db)  # noqa: SLF001
    mappings = {m["local_project_set_sid"]: m for m in list_mappings(db)}
    grouped: dict[str, list[dict[str, Any]]] = {str(r["id"]): [] for r in ps_rows}
    for prow in db.query_all("SELECT * FROM project"):
        if not _is_local_project_row(prow):
            continue
        pid = str(prow["pid"])
        psid = ps_map.get(pid, DEFAULT_PROJECT_SET_ID)
        if psid not in grouped:
            psid = DEFAULT_PROJECT_SET_ID
        targets = [str(x) for x in loads_list(prow["target_languages_json"]) if isinstance(x, str)]
        sets_count = db.query_one(
            "SELECT COUNT(*) AS n FROM term_set WHERE pid = ? AND deleted_at IS NULL", (pid,)
        )
        entries_sum = db.query_one(
            "SELECT COALESCE(SUM(entry_count), 0) AS n FROM term_set WHERE pid = ? AND deleted_at IS NULL",
            (pid,),
        )
        pending = db.query_one(
            "SELECT COUNT(*) AS n FROM term_proposal WHERE pid = ? AND status = 'pending' AND deleted_at IS NULL",
            (pid,),
        )
        uploaded_local = (
            bool(int(prow["uploaded_local"] or 0)) if "uploaded_local" in _row_keys(prow) else False
        )
        grouped.setdefault(psid, []).append(
            {
                "pid": pid,
                "name": str(prow["name"] or ""),
                "mode": str(prow["mode"] or "local_only"),
                "uploaded_local": uploaded_local,
                "online_pid": online_pid_for_local(db, pid),
                "source_language": str(prow["source_language"] or ""),
                "target_languages": targets,
                "project_set_sid": psid,
                "term_summary": {
                    "sets": int(sets_count["n"] or 0) if sets_count is not None else 0,
                    "entries": int(entries_sum["n"] or 0) if entries_sum is not None else 0,
                    "proposals_pending": int(pending["n"] or 0) if pending is not None else 0,
                },
            }
        )
    out: list[dict[str, Any]] = []
    for r in ps_rows:
        d = dict(r) if isinstance(r, dict) else {k: r[k] for k in r.keys()}
        psid = str(d.get("id"))
        out.append(
            {
                "id": psid,
                "name": str(d.get("name") or "本地"),
                "intro": str(d.get("intro") or ""),
                "is_default": bool(d.get("is_default")),
                "online_mapping": mappings.get(psid),
                "projects": sorted(grouped.get(psid, []), key=lambda x: x["name"]),
            }
        )
    return {
        "team_id": DEFAULT_TEAM_ID,
        "project_sets": out,
        "generated_at": iso_from_ms(_now()),
    }


def recover_legacy_failed_rows(db: Any) -> int:
    """升级后一次性恢复：把此前因已知已修复缺陷（D1 ``limit=500`` 被 400、A9 空参与人
    relations 被 400、D5 候选采纳携带空参与人 relations 被 400）而 ``failed`` 的 outbox 行
    重置为 pending，让 worker 自动补推。

    仅由 ``TermSyncWorker.start()`` 调用（进程启动一次）；不触碰 ``conflict``，也不重试
    普通业务失败（权限/404/重名等）。返回恢复的行数。"""
    with _SYNC_LOCK:
        ensure_tables(db)
        now = _now()
        count = 0
        with db.transaction() as conn:
            rows = conn.execute(
                "SELECT id, last_error FROM term_outbox WHERE state = 'failed'"
            ).fetchall()
            for row in rows:
                err = str(row["last_error"] or "")
                if not any(marker in err for marker in _LEGACY_FIXED_ERROR_MARKERS):
                    continue
                conn.execute(
                    "UPDATE term_outbox SET state = 'pending', attempts = 0, next_retry_at = 0, "
                    "last_error = NULL, updated_at = ? WHERE id = ?",
                    (now, int(row["id"])),
                )
                count += 1
    if count:
        logger.info("task-66 恢复 %d 条因已知已修复缺陷失败的术语同步行（将自动补推）", count)
    return count


class TermSyncWorker:
    """轻量后台同步线程：每 ``interval_s`` 秒扫 pending outbox（尊重 next_retry_at/debounce）。

    仅当 app ``auto_start_workers=True`` 时启用；测试/隔离环境不启动。
    """

    def __init__(
        self,
        db: Any,
        data_dir: Any = None,
        *,
        server: Any = None,
        client_factory: Callable[[], Any] | None = None,
        interval_s: float = 3.0,
        pull_interval_s: float = 0.0,
    ) -> None:
        self.db = db
        self.data_dir = data_dir
        self.server = server
        self.client_factory = client_factory
        self.interval_s = max(0.5, float(interval_s))
        #: 周期拉取间隔（秒）；0 = 关闭（测试默认）。线上修改/网页端改词靠它落回本地。
        self.pull_interval_s = max(0.0, float(pull_interval_s))
        self._stop = False
        self._thread: Any = None
        self._last_pull_at = 0.0

    def start(self) -> None:
        import threading

        if self._thread is not None and self._thread.is_alive():
            return
        try:
            # 升级后自动恢复此前被 limit=500 / 空参与人 relations（A9 与 D5）卡住的 failed 行（一次性；仅启动时）
            recover_legacy_failed_rows(self.db)
        except Exception:  # noqa: BLE001 - 恢复失败不影响 worker
            logger.debug("recover legacy failed term sync rows failed", exc_info=True)
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="term-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop = True
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._thread = None

    def _run(self) -> None:
        import time

        while not self._stop:
            try:
                ran = False
                if self._has_due_work():
                    run_sync(
                        self.db,
                        self.data_dir,
                        scope="all",
                        force=False,
                        client_factory=self.client_factory,
                        server=self.server,
                    )
                    ran = True
                # task-66：周期拉取（本地无 dirty 也能拿到网页端修改；不覆盖 dirty/outbox，run_sync 内部判断冲突）
                if self.pull_interval_s > 0:
                    now = time.monotonic()
                    if self._last_pull_at == 0.0 or now - self._last_pull_at >= self.pull_interval_s:
                        if not ran:
                            run_sync(
                                self.db,
                                self.data_dir,
                                scope="all",
                                force=False,
                                client_factory=self.client_factory,
                                server=self.server,
                            )
                        self._last_pull_at = time.monotonic()
            except Exception:  # noqa: BLE001 - worker 永不崩
                logger.exception("term sync worker iteration failed")
            slept = 0.0
            while slept < self.interval_s and not self._stop:
                time.sleep(0.25)
                slept += 0.25

    def _has_due_work(self) -> bool:
        try:
            row = self.db.query_one(
                "SELECT id FROM term_outbox WHERE state = 'pending' AND (next_retry_at IS NULL OR next_retry_at <= ?) LIMIT 1",
                (_now(),),
            )
            if row is not None:
                return True
            # 上传完成/转换后可能只有 dirty、尚无 outbox 行（未改 orchestrator）：worker 主动发现
            if _has_unenqueued_dirty(self.db):
                return True
            return False
        except Exception:  # noqa: BLE001
            return False


def _has_unenqueued_dirty(db: Any) -> bool:
    """存在「已绑定/已映射 + dirty」但 outbox 还没有对应行的实体（供 worker 自动触发同步）。"""
    active = "('pending', 'failed', 'conflict', 'inflight', 'unsupported')"
    try:
        for row in db.query_all(
            "SELECT tsid, pid FROM term_set WHERE origin = 'local' AND dirty = 1 LIMIT 200"
        ):
            if online_pid_for_local(db, str(row["pid"])) is None:
                continue
            has = db.query_one(
                f"SELECT 1 FROM term_outbox WHERE entity = 'term_set' AND entity_id = ? AND state IN {active} LIMIT 1",  # noqa: S608
                (str(row["tsid"]),),
            )
            if has is None:
                return True
        for row in db.query_all(
            "SELECT DISTINCT pid, target_language FROM term_proposal WHERE dirty = 1 AND deleted_at IS NULL LIMIT 200"
        ):
            if online_pid_for_local(db, str(row["pid"])) is None:
                continue
            has = db.query_one(
                f"SELECT 1 FROM term_outbox WHERE op = 'proposal.push' AND entity_id = ? AND state IN {active} LIMIT 1",  # noqa: S608
                (f"{row['pid']}:{row['target_language']}",),
            )
            if has is None:
                return True
        for row in db.query_all(
            "SELECT scid, project_set_sid FROM term_scheme WHERE origin = 'local' AND dirty = 1 LIMIT 200"
        ):
            if get_mapping(db, str(row["project_set_sid"])) is None:
                continue
            has = db.query_one(
                f"SELECT 1 FROM term_outbox WHERE entity = 'term_scheme' AND entity_id = ? AND state IN {active} LIMIT 1",  # noqa: S608
                (str(row["scid"]),),
            )
            if has is None:
                return True
        try:
            for row in db.query_all("SELECT * FROM term_selection_sync WHERE dirty = 1 LIMIT 200"):
                p = str(row["pid"])
                if online_pid_for_local(db, p) is None:
                    continue
                has = db.query_one(
                    f"SELECT 1 FROM term_outbox WHERE op = 'selection.push' AND entity_id = ? AND state IN {active} LIMIT 1",  # noqa: S608
                    (f"{p}:{row['target_language']}",),
                )
                if has is None:
                    return True
            for row in db.query_all(
                "SELECT DISTINCT pid, target_language FROM term_selection LIMIT 500"
            ):
                p = str(row["pid"])
                if online_pid_for_local(db, p) is None:
                    continue
                target = str(row["target_language"])
                if db.query_one(
                    "SELECT 1 FROM term_selection_sync WHERE pid = ? AND target_language = ?",
                    (p, target),
                ) is not None:
                    continue  # 有状态行：dirty 由上面的循环处理
                has = db.query_one(
                    f"SELECT 1 FROM term_outbox WHERE op = 'selection.push' AND entity_id = ? AND state IN {active} LIMIT 1",  # noqa: S608
                    (f"{p}:{target}",),
                )
                if has is None:
                    return True
        except sqlite3.OperationalError:
            pass  # 旧库尚未建 term_selection_sync
    except Exception:  # noqa: BLE001 - worker 探测失败不致命
        return False
    return False
