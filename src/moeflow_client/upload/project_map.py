# -*- coding: utf-8 -*-
"""task-300：上传成功项目与在线项目映射统一 + 启动回填（uploaded_local）。

## 背景
本地「上传项目」成功后 `project.mode='mirrored'` 且 `project.sid=服务端项目 id`；
而在线工作区（online_bridge）用 `online_project_map` 识别「在线项目已有本地镜像」。
此前上传成功只改 project，不写 online_project_map → 本地项目列表按 `mode != 'mirrored'` 把它藏起来、
在线工作区又按 map 查不到 → 打开在线项目会重新 prepare 一份镜像（同一项目在本地出现两份）。

## 约定
- `project.uploaded_local`（add-only 列，默认 0）= 1 表示该镜像项目是**本地创建并上传的**（归「本地项目」列表），
  区别于「在线项目只读镜像」的 mirrored（uploaded_local=0，仍只在在线项目里）。
- 上传成功写 online_project_map(online_pid=server project, local_pid=pid) 及 online_file/source/translation/target_map
  （用 file.sid/source.sid/translation.sid + journal target_ids）→ 在线工作区 local_lookup 直接得到同一本地 pid，
  不会再 prepare 新镜像；sync-local（自动化脏行）也能靠这些映射工作。
- 回填 `backfill_uploaded_projects(db, data_dir)`：启动时扫 upload_journal.json（state=succeeded 且 server.project_id），
  幂等写 uploaded_local=1 与缺失映射；**绝不抢已有别的 local_pid 的 online_pid 映射**（只写不存在或同 pid 的行）。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from ..db import Database, now_ms

logger = logging.getLogger("moeflow_client.upload.project_map")

#: upload_journal state（与 journal.py 的 STATE_SUCCEEDED 同值；避免循环 import）
STATE_SUCCEEDED = "succeeded"

ADD_COLUMN_SQL = "ALTER TABLE project ADD COLUMN uploaded_local INTEGER NOT NULL DEFAULT 0"


def ensure_uploaded_local_column(db: Database) -> None:
    """只确保 project.uploaded_local 列存在（add-only ALTER；幂等；不建 online_* 表）。"""
    try:
        cols = {str(r[1]) for r in db.query_all("PRAGMA table_info(project)")}
        if "uploaded_local" not in cols:
            try:
                with db.transaction() as conn:
                    conn.execute(ADD_COLUMN_SQL)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass


def ensure_tables(db: Database) -> None:
    """幂等：建 online_* 映射表（online_bridge.ensure_tables）+ project.uploaded_local 列（add-only）。"""
    try:
        from .online_bridge import ensure_tables as ensure_online_tables  # noqa: PLC0415

        ensure_online_tables(db)
    except Exception:  # noqa: BLE001 - 表已建/旧库异常都不阻断启动
        logger.debug("online_bridge.ensure_tables failed", exc_info=True)
    ensure_uploaded_local_column(db)


def _journal_server(journal: dict[str, Any] | None) -> dict[str, Any] | None:
    """成功且绑定了 server project 的 journal → server 块；否则 None。"""
    if not isinstance(journal, dict) or journal.get("state") != STATE_SUCCEEDED:
        return None
    server = journal.get("server")
    if not isinstance(server, dict):
        return None
    if not server.get("project_id"):
        return None
    return server


def register_uploaded_project(
    db: Database,
    pid: str,
    server_project_id: str,
    server_block: dict[str, Any] | None = None,
    *,
    now: int | None = None,
) -> dict[str, Any]:
    """上传成功后统一登记：project.uploaded_local=1、online_project_map、online_file/source/translation/target_map。

    幂等；**不覆盖**已有别的 local_pid 的 online_pid 映射（返回 conflicts 列表）；只处理 ``project.sid`` 与
    ``server_project_id`` 匹配（或 sid 为空刚绑定）的项目。返回 ``{ok, online_pid, local_pid, uploaded_local, conflicts, files, sources, translations, targets}``。
    """
    ts = int(now if now is not None else now_ms())
    pid = str(pid)
    online_pid = str(server_project_id or "")
    out: dict[str, Any] = {"ok": False, "online_pid": online_pid, "local_pid": pid, "uploaded_local": 0, "conflicts": [],
                           "files": 0, "sources": 0, "translations": 0, "targets": 0}
    if not online_pid:
        return out
    ensure_tables(db)
    try:
        proj = db.query_one("SELECT pid, mode, sid FROM project WHERE pid = ?", (pid,))
    except Exception:  # noqa: BLE001
        return out
    if proj is None:
        return out
    sid = str(proj["sid"] or "")
    if sid and sid != online_pid:
        # 该项目的 sid 指向另一个服务端项目（被其它流程改绑）→ 不写映射，避免把错的项目绑到 online pid
        out["conflicts"].append({"kind": "project_sid_mismatch", "local_sid": sid})
        return out
    target_ids: dict[str, str] = {}
    if isinstance(server_block, dict) and isinstance(server_block.get("target_ids"), dict):
        target_ids = {str(k): str(v) for k, v in server_block["target_ids"].items() if k and v}
    try:
        with db.transaction() as conn:
            # ---- 先查冲突（不抢别人的映射）：任一冲突 → 整个登记不动（连 uploaded_local 也不标）
            existing = conn.execute("SELECT local_pid FROM online_project_map WHERE online_pid = ?", (online_pid,)).fetchone()
            if existing is not None and str(existing["local_pid"]) != pid:
                out["conflicts"].append({"kind": "online_project_map", "online_pid": online_pid, "existing_local_pid": str(existing["local_pid"])})
            other = conn.execute("SELECT online_pid FROM online_project_map WHERE local_pid = ? AND online_pid != ?", (pid, online_pid)).fetchone()
            if other is not None:
                out["conflicts"].append({"kind": "local_pid_mapped_elsewhere", "local_pid": pid, "existing_online_pid": str(other["online_pid"])})
            if out["conflicts"]:
                return out
            conn.execute("UPDATE project SET uploaded_local = 1, updated_at = ? WHERE pid = ?", (ts, pid))
            out["uploaded_local"] = 1
            # ---- 项目映射（不存在则写；同 pid 已存在 → 更新 updated_at）
            conn.execute(
                "INSERT INTO online_project_map(online_pid, local_pid, created_at, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(online_pid) DO UPDATE SET updated_at = excluded.updated_at",
                (online_pid, pid, ts, ts),
            )
            out["ok"] = True
            # ---- target_map（online target id → 语言）：来自 journal.server.target_ids（lang→tid 反向）
            for lang, tid in target_ids.items():
                existing_t = conn.execute("SELECT online_tid, online_pid, local_lang FROM online_target_map WHERE online_tid = ?", (tid,)).fetchone()
                if existing_t is not None:
                    if str(existing_t["online_pid"]) != online_pid or str(existing_t["local_lang"]) != lang:
                        out["conflicts"].append({"kind": "online_target_map", "online_tid": tid})
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO online_target_map(online_tid, online_pid, local_lang, created_at) VALUES (?, ?, ?, ?)",
                    (tid, online_pid, lang, ts),
                )
                out["targets"] += 1
            # ---- file_map：本地 pid 的 file.sid（server fid）→ local fid
            file_rows = conn.execute("SELECT fid, sid FROM file WHERE pid = ? AND sid IS NOT NULL AND sid != ''", (pid,)).fetchall()
            for fr in file_rows:
                online_fid = str(fr["sid"])
                local_fid = str(fr["fid"])
                ex_f = conn.execute("SELECT online_fid, local_fid, online_pid FROM online_file_map WHERE online_fid = ? OR local_fid = ?", (online_fid, local_fid)).fetchone()
                if ex_f is not None:
                    if str(ex_f["online_fid"]) != online_fid or str(ex_f["local_fid"]) != local_fid or str(ex_f["online_pid"]) != online_pid:
                        out["conflicts"].append({"kind": "online_file_map", "online_fid": online_fid})
                    continue
                conn.execute(
                    "INSERT INTO online_file_map(online_fid, local_fid, online_pid, created_at) VALUES (?, ?, ?, ?)",
                    (online_fid, local_fid, online_pid, ts),
                )
                out["files"] += 1
            # ---- source_map：source.sid（server source id）→ slid；online_fid 归属来自 file.sid
            src_rows = conn.execute(
                "SELECT s.slid, s.sid, f.sid AS fsid FROM source s JOIN file f ON f.fid = s.fid "
                "WHERE f.pid = ? AND s.sid IS NOT NULL AND s.sid != ''",
                (pid,),
            ).fetchall()
            for sr in src_rows:
                online_sid = str(sr["sid"])
                local_slid = str(sr["slid"])
                online_fid = str(sr["fsid"] or "")
                ex_s = conn.execute("SELECT online_sid, local_slid, online_fid FROM online_source_map WHERE online_sid = ? OR local_slid = ?", (online_sid, local_slid)).fetchone()
                if ex_s is not None:
                    if str(ex_s["online_sid"]) != online_sid or str(ex_s["local_slid"]) != local_slid:
                        out["conflicts"].append({"kind": "online_source_map", "online_sid": online_sid})
                    continue
                conn.execute(
                    "INSERT INTO online_source_map(online_sid, local_slid, online_fid, created_at) VALUES (?, ?, ?, ?)",
                    (online_sid, local_slid, online_fid, ts),
                )
                out["sources"] += 1
            # ---- translation_map：translation.sid（server translation id）→ tlid；target_id 由语言映射
            tr_rows = conn.execute(
                "SELECT t.tlid, t.sid, t.target_language FROM translation t JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid "
                "WHERE f.pid = ? AND t.sid IS NOT NULL AND t.sid != ''",
                (pid,),
            ).fetchall()
            for tr in tr_rows:
                online_tid = str(tr["sid"])
                local_tlid = str(tr["tlid"])
                target_id = target_ids.get(str(tr["target_language"] or ""), "")
                ex_t = conn.execute("SELECT online_tid, local_tlid FROM online_translation_map WHERE online_tid = ? OR local_tlid = ?", (online_tid, local_tlid)).fetchone()
                if ex_t is not None:
                    if str(ex_t["online_tid"]) != online_tid or str(ex_t["local_tlid"]) != local_tlid:
                        # 旧只读镜像的残留译文映射（local_tlid 早已不存在）→ 它只是缓存映射，指向本项目真实译文行：
                        # 删掉旧行，写回「本项目 tlid」的正确映射（同 online_tid 服务端唯一，本地唯一译文行）。
                        if str(ex_t["online_tid"]) == online_tid:
                            orphan = conn.execute("SELECT 1 AS x FROM translation WHERE tlid = ?", (str(ex_t["local_tlid"]),)).fetchone()
                            if orphan is None:
                                conn.execute("DELETE FROM online_translation_map WHERE online_tid = ? AND local_tlid = ?", (online_tid, str(ex_t["local_tlid"])))
                                conn.execute(
                                    "INSERT OR REPLACE INTO online_translation_map(online_tid, local_tlid, target_id, created_at) VALUES (?, ?, ?, ?)",
                                    (online_tid, local_tlid, target_id, ts),
                                )
                                out["translations"] += 1
                                continue
                        out["conflicts"].append({"kind": "online_translation_map", "online_tid": online_tid})
                    elif target_id:
                        conn.execute("UPDATE online_translation_map SET target_id = ? WHERE online_tid = ? AND (target_id = '' OR target_id IS NULL)", (target_id, online_tid))
                    continue
                conn.execute(
                    "INSERT INTO online_translation_map(online_tid, local_tlid, target_id, created_at) VALUES (?, ?, ?, ?)",
                    (online_tid, local_tlid, target_id, ts),
                )
                out["translations"] += 1
    except Exception:  # noqa: BLE001 - 映射失败不应破坏上传成功结果
        logger.exception("register_uploaded_project failed pid=%s online=%s", pid, online_pid)
        return out
    return out


def clear_uploaded_mapping(db: Database, pid: str, online_pid: str | None = None) -> None:
    """回滚/解绑时清理 online_* 映射（只清属于该 local pid 的行；尽量按 online_pid 指定）。"""
    pid = str(pid)
    online_pid = str(online_pid or "")
    try:
        ensure_tables(db)
    except Exception:  # noqa: BLE001
        pass
    try:
        with db.transaction() as conn:
            # 项目映射：online_pid 对应 local_pid==pid 才删
            if online_pid:
                conn.execute("DELETE FROM online_project_map WHERE online_pid = ? AND local_pid = ?", (online_pid, pid))
            else:
                conn.execute("DELETE FROM online_project_map WHERE local_pid = ?", (pid,))
            # 文件/来源/译文映射只能按本项目的本地行归集删除
            fids = [str(r["fid"]) for r in conn.execute("SELECT fid FROM file WHERE pid = ?", (pid,)).fetchall()]
            for fid in fids:
                conn.execute("DELETE FROM online_file_map WHERE local_fid = ?", (fid,))
            slid_rows = conn.execute("SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (pid,)).fetchall()
            for sr in slid_rows:
                conn.execute("DELETE FROM online_source_map WHERE local_slid = ?", (str(sr["slid"]),))
            tl_rows = conn.execute(
                "SELECT t.tlid FROM translation t JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (pid,)
            ).fetchall()
            for tr in tl_rows:
                conn.execute("DELETE FROM online_translation_map WHERE local_tlid = ?", (str(tr["tlid"]),))
            if online_pid:
                conn.execute("DELETE FROM online_target_map WHERE online_pid = ?", (online_pid,))
            conn.execute("UPDATE project SET uploaded_local = 0 WHERE pid = ?", (pid,))
    except Exception:  # noqa: BLE001
        logger.debug("clear_uploaded_mapping failed pid=%s", pid, exc_info=True)


def _iter_journal_files(data_dir: str | Path) -> list[tuple[str, dict[str, Any]]]:
    projects_dir = Path(data_dir) / "projects"
    out: list[tuple[str, dict[str, Any]]] = []
    if not projects_dir.is_dir():
        return out
    for path in sorted(projects_dir.glob("*/upload_journal.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 坏文件跳过
            continue
        if isinstance(doc, dict):
            out.append((path.parent.name, doc))
    return out


def backfill_uploaded_projects(db: Database, data_dir: str | Path, *, now: int | None = None) -> dict[str, Any]:
    """task-300：启动时回填历史「本地创建→上传成功」项目。

    扫描 ``<data_dir>/projects/*/upload_journal.json``：state=succeeded 且 server.project_id 存在：
    - 本地 project 行存在且 mode='mirrored'（或 sid == server project）→ 写 uploaded_local=1 + 缺的 online_* map；
    - 已有别的 local_pid 占用 online_pid → 跳过并计数（不抢映射）；
    - journal 的 pid 目录名与 journal["pid"] 不一致（极端）→ 以 project.sid 匹配为准，只在 sid==server.project_id 时处理。
    """
    ts = int(now if now is not None else now_ms())
    ensure_tables(db)
    stats: dict[str, Any] = {"scanned": 0, "registered": 0, "skipped": 0, "conflicts": 0, "errors": 0}
    for dir_pid, journal in _iter_journal_files(data_dir):
        stats["scanned"] += 1
        server = _journal_server(journal)
        if server is None:
            continue
        jpid = str(journal.get("pid") or dir_pid)
        online_pid = str(server["project_id"])
        try:
            row = db.query_one("SELECT pid, mode, sid FROM project WHERE pid = ?", (jpid,))
            if row is None:
                stats["skipped"] += 1
                continue
            sid = str(row["sid"] or "")
            # 只处理：sid 等于 journal server project（上传写回到 project.sid）；或 sid 为空且 mode != local_only（极端旧数据）
            if sid and sid != online_pid:
                stats["skipped"] += 1
                continue
            if not sid:
                # journal 成功但 project.sid 空（旧 bug）→ 若 mode=mirrored 且无别的 online_pid 冲突，补 sid 也安全吗？
                # 保守：仅当 online_project_map 中该 online_pid 没有别的 local_pid 时，才视为它绑定成功。
                ex = db.query_one("SELECT local_pid FROM online_project_map WHERE online_pid = ?", (online_pid,))
                if ex is not None and str(ex["local_pid"]) != jpid:
                    stats["conflicts"] += 1
                    continue
                try:
                    with db.transaction() as conn:
                        conn.execute("UPDATE project SET sid = ? WHERE pid = ? AND (sid IS NULL OR sid = '')", (online_pid, jpid))
                except Exception:  # noqa: BLE001
                    stats["errors"] += 1
                    continue
            res = register_uploaded_project(db, jpid, online_pid, server, now=ts)
            if res.get("ok"):
                stats["registered"] += 1
            elif res.get("conflicts"):
                stats["conflicts"] += 1
            else:
                stats["skipped"] += 1
            if res.get("conflicts"):
                stats.setdefault("conflict_details", []).append({"pid": jpid, "online_pid": online_pid, "conflicts": res["conflicts"]})
        except Exception:  # noqa: BLE001
            stats["errors"] += 1
            logger.debug("backfill failed pid=%s", jpid, exc_info=True)
    return stats
