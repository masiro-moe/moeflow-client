# -*- coding: utf-8 -*-
"""task-293：在线项目工作区的本地镜像 + 「本地自动化脏行 → 在线限速 outbox」桥接。

## 背景
在线项目工作区（前端 `/client/online/projects/:pid`）**复用本地同款** FileList / ImageTranslator /
AutomationBar（本地引擎 `/local/v1/automation/*`：本地框选、OCR、LLM 翻译、字体识别）。本地引擎只认本地
SQLite 的本地 ID（`p_<ULID>` / `f_<ULID>` / `s_<ULID>` / `t_<ULID>`），在线项目 id 是 24 hex ObjectId；
因此进入在线工作区前由本模块 `POST /local/v1/online/projects/{pid}/local-mirror/prepare` 在本地 DB 里
建立/刷新一份**只读镜像**（项目 + 文件 + 原文 + 当前登录用户的 my_translation，以及按需下载的原图到本地
storage），然后用 `local_lookup` 把 online id 映射到本地镜像 id（供前端调用本地引擎）。

镜像项目行 `project.mode='mirrored'` 且 `online_pid` 记录在新表 `online_project_map`；它**不出现在**
本地项目列表（`/local/v1/user/projects`、`/local/v1/teams/local-team/projects` 过滤 `online_project_map`
里的 local_pid），因此不会污染「本地项目」列表；它只是本地引擎的工作副本。

## 脏行桥接
本地自动化 run 完成后（AutomationBar `onRunFinished`/`onDataChanged`）前端调
`POST /local/v1/online/projects/{pid}/automation/sync-local`：扫描本项目本地镜像的
`translation`（content）→ `POST /v1/sources/<online_sid>/translations`、
`source`（content）→ `PUT /v1/sources/<online_sid>`、
`typeset_font`（原字体/替换字体选择）→ `PUT /v1/projects/<pid>/typeset-fonts` 的 dirty=1 行，
入队 `online_outbox`（source=automation，由 throttle 限速 worker 上推线上），成功后清本地 dirty=0。
**手工编辑**不会写入本地镜像（手工编辑在前端直接 `PUT/POST /api/v1` 即时上推，不再经本地 SQLite），
所以不会被扫入限速 outbox；`manual_sync`（task-291）的 outbox 与钩子也不受影响。

add-only 新表（不 bump user_version）：`online_project_map` / `online_file_map` / `online_source_map` /
`online_translation_map` / `online_target_map`。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from ..db import Database, now_ms
from ..errors import ApiError
from ..ids import (
    PREFIX_FILE,
    PREFIX_PROJECT,
    PREFIX_SOURCE,
    PREFIX_TRANSLATION,
    PREFIX_TYPESET_FONT,
    new_id,
)
from .online_workspace import OnlineOutboxWorker, OnlineProvider, _worker, fetch_all_online_pages

logger = logging.getLogger("moeflow_client.online_bridge")

# 在线只读镜像可能同时被两条通路刷新：
# - `refresh_mirror`（进入在线项目 / 远端变更后的 local-mirror/prepare）
# - `pull_sync.apply_snapshot`（SyncStatusBar 触发的后台监听同步）
# 两者都会按 online id 查找/创建本地 file/source/translation。SQLite 事务只能保证单条
# SQL 原子，不能保证「先查再插」的竞态；历史故障里就出现过 pull 先插入旧式 source.sid 行，
# 随后 prepare 又按 rank 插入同一行 → UNIQUE constraint failed。用进程内可重入锁把两段
# 写入串行化（同一进程内），同时下面兼容两种 source 映射方式。
_MIRROR_WRITE_LOCK = threading.RLock()


def mirror_write_lock() -> threading.RLock:
    """返回在线镜像写入锁（pull_sync 也使用；RLock，避免同线程嵌套死锁）。"""
    return _MIRROR_WRITE_LOCK


# 同一 online_pid 的 prepare 单飞（single-flight）：一个 refresh_mirror 在途时，同进程其它线程
# 对同一项目的调用不再重复请求线上/重复写库，而是等待这一次执行的结果（或同一个异常）。
# 注意：_MIRROR_FLIGHT_LOCK 只保护「注册/查表/清理」的短临界区，绝不包住网络/DB 调用；
# 实际镜像写入仍由 _MIRROR_WRITE_LOCK 串行化。等待者不持有任何镜像锁（不会与 leader 互等）。
_MIRROR_FLIGHT_LOCK = threading.Lock()


class _MirrorFlight:
    """一次在途的 refresh_mirror：leader 完成后把 result/error 交给同 pid 的等待者。"""

    __slots__ = ("error", "event", "owner", "result")

    def __init__(self, owner: int):
        self.event = threading.Event()
        self.owner = owner
        self.result: dict[str, Any] | None = None
        self.error: BaseException | None = None


_MIRROR_INFLIGHT: dict[str, _MirrorFlight] = {}


#: `GET /local/v1/workspace/online-lookup`（挂到 workspace router 同前缀；online/ 前缀之外）
lookup_router = APIRouter(prefix="/workspace", tags=["online"])
router = APIRouter(prefix="/online", tags=["online"])

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS online_project_map (
    online_pid  TEXT PRIMARY KEY,
    local_pid   TEXT NOT NULL UNIQUE,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS online_file_map (
    online_fid  TEXT PRIMARY KEY,
    local_fid   TEXT NOT NULL UNIQUE,
    online_pid  TEXT NOT NULL,
    created_at  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS online_source_map (
    online_sid  TEXT PRIMARY KEY,
    local_slid  TEXT NOT NULL UNIQUE,
    online_fid  TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS online_translation_map (
    online_tid  TEXT PRIMARY KEY,
    local_tlid  TEXT NOT NULL UNIQUE,
    target_id   TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS online_target_map (
    online_tid  TEXT PRIMARY KEY,
    online_pid  TEXT NOT NULL,
    local_lang  TEXT NOT NULL,
    created_at  INTEGER NOT NULL DEFAULT 0
);
-- task-302：转换出的本地副本（local_only, origin_online_pid）专用的 online → 本地映射（owner = 转换项目 pid）。
-- 与镜像/上传使用的 online_*_map 分开存：同一 online 项目可同时有「镜像/上传项目」与「转换副本」两套本地项目，
-- 解耦后互不抢唯一键（旧实现共表会 UNIQUE online_source_map.online_sid 冲突 / 互相覆盖）。
CREATE TABLE IF NOT EXISTS online_conv_file_map (
    owner_pid   TEXT NOT NULL,
    online_fid  TEXT NOT NULL,
    local_fid   TEXT NOT NULL,
    created_at  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (owner_pid, online_fid)
);
CREATE TABLE IF NOT EXISTS online_conv_source_map (
    owner_pid   TEXT NOT NULL,
    online_sid  TEXT NOT NULL,
    local_slid  TEXT NOT NULL,
    online_fid  TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (owner_pid, online_sid)
);
CREATE TABLE IF NOT EXISTS online_conv_translation_map (
    owner_pid   TEXT NOT NULL,
    online_tid  TEXT NOT NULL,
    local_tlid  TEXT NOT NULL,
    target_id   TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (owner_pid, online_tid)
);
"""


def ensure_tables(db: Database) -> None:
    with db.transaction() as conn:
        conn.executescript(CREATE_TABLE_SQL)


def _clean_name(name: str) -> str:
    return str(name or "file")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def online_id_lookup(db: Database) -> dict[str, str]:
    """online id → local id（镜像）映射：项目/文件/原文/译文。"""
    out: dict[str, str] = {}
    try:
        for row in db.query_all("SELECT online_pid, local_pid FROM online_project_map"):
            out[row["online_pid"]] = row["local_pid"]
        for row in db.query_all("SELECT online_fid, local_fid FROM online_file_map"):
            out[row["online_fid"]] = row["local_fid"]
        for row in db.query_all("SELECT online_sid, local_slid FROM online_source_map"):
            out[row["online_sid"]] = row["local_slid"]
        for row in db.query_all("SELECT online_tid, local_tlid FROM online_translation_map"):
            out[row["online_tid"]] = row["local_tlid"]
        for row in db.query_all("SELECT online_tid, online_pid, local_lang FROM online_target_map"):
            out[row["online_tid"]] = f"{row['online_pid']}:{row['local_lang']}"
    except Exception:  # noqa: BLE001 - 表尚未建立
        return out
    return out


def _row_map(db: Database, online_pid: str) -> tuple[str | None, list[dict[str, Any]], list[dict[str, Any]]]:
    project = db.query_one("SELECT * FROM online_project_map WHERE online_pid = ?", (online_pid,))
    local_pid = project["local_pid"] if project is not None else None
    files = [dict(r) for r in db.query_all("SELECT online_fid, local_fid FROM online_file_map WHERE online_pid = ?", (online_pid,))] if local_pid else []
    targets = [dict(r) for r in db.query_all("SELECT online_tid, local_lang FROM online_target_map WHERE online_pid = ?", (online_pid,))]
    return local_pid, files, targets


def _ensure_project_row(db: Database, online_pid: str, meta: dict[str, Any], ts: int) -> str:
    online_pid = str(online_pid)
    existing = db.query_one("SELECT online_pid, local_pid FROM online_project_map WHERE online_pid = ?", (online_pid,))
    # task-300：该线上项目已被某个本地项目「上传绑定」（mode=mirrored + sid=online_pid + uploaded_local=1），
    # 但 online_project_map 还指向别的旧只读镜像（历史上传前 prepare 出来的重复镜像）→ 不新建第二份镜像、也不写
    # project.sid（UNIQUE 会炸）；把映射收敛到上传的本地项目，随后 refresh_mirror 刷新它（uploaded_local=1）。
    uploader = None
    try:
        uploader = db.query_one(
            "SELECT pid FROM project WHERE sid = ? AND mode = 'mirrored' AND COALESCE(uploaded_local, 0) = 1 LIMIT 1",
            (online_pid,),
        )
    except Exception:  # noqa: BLE001 - 旧库/旧表没有 uploaded_local 列
        uploader = None
    if uploader is not None:
        uploader_pid = str(uploader["pid"])
        mapped_pid = str(existing["local_pid"]) if existing is not None else ""
        if mapped_pid == uploader_pid:
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE project SET name = ?, intro = ?, updated_at = ? WHERE pid = ?",
                    (str(meta.get("name") or ""), str(meta.get("intro") or ""), ts, mapped_pid),
                )
                conn.execute("UPDATE online_project_map SET updated_at = ? WHERE online_pid = ?", (ts, online_pid))
            return mapped_pid
        return uploader_pid
    if existing is not None:
        local_pid = str(existing["local_pid"])
        # 只刷新名称/简介/源语言（不覆盖本地自动化改动的原文/译文）
        with db.transaction() as conn:
            # 2026-12-27 用户：打开线上项目（本地镜像）应自动绑定：mirrored 镜像行补 project.sid = online_pid
            # （pull_sync.is_bound / manual_sync.binding 按 mirrored+sid 判定绑定；不带 sid 会显示未绑定、不参与双向同步）
            conn.execute(
                "UPDATE project SET name = ?, intro = ?, sid = COALESCE(NULLIF(sid, ''), ?), updated_at = ? WHERE pid = ?",
                (str(meta.get("name") or ""), str(meta.get("intro") or ""), online_pid, ts, local_pid),
            )
            conn.execute("UPDATE online_project_map SET updated_at = ? WHERE online_pid = ?", (ts, online_pid))
        return local_pid
    local_pid = new_id(PREFIX_PROJECT)
    langs = list(meta.get("target_languages") or [])
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, "
            "created_at, updated_at, dirty) VALUES (?, ?, ?, ?, ?, ?, 'mirrored', ?, ?, 0)",
            (local_pid, online_pid, str(meta.get("name") or online_pid), str(meta.get("intro") or ""), str(meta.get("source_language") or "ja"), json.dumps(langs, ensure_ascii=False), ts, ts),
        )
        conn.execute("INSERT INTO online_project_map(online_pid, local_pid, created_at, updated_at) VALUES (?, ?, ?, ?)", (online_pid, local_pid, ts, ts))
    return local_pid


def _local_target_id(db: Database, local_pid: str, lang: str) -> str:
    from ..api import v1views as views
    return views.local_target_id(local_pid, lang)


def _online_lang(online_target: dict[str, Any]) -> str:
    lang = online_target.get("language")
    if isinstance(lang, dict):
        return str(lang.get("code") or "")
    return str(online_target.get("code") or "")


def _fetch_online(provider: OnlineProvider, method: str, path: str, body: Any = None) -> Any:
    return provider.request_json(method, path, body)


def _typeset_choice_fields(it: dict[str, Any]) -> tuple[Any, ...]:
    """typeset-fonts item → 本地 typeset_font 字段元组（与 pull_sync 应用顺序一致）。"""
    return (
        str(it.get("original_text") or ""), it.get("original_family_key"), it.get("original_dsig"), 1 if it.get("original_auto") else 0,
        str(it.get("weight") or "R"), it.get("replacement_family_key"), it.get("replacement_dsig"), it.get("replacement_weight"), 1 if it.get("replacement_manual") else 0,
    )


def _typeset_has_choice(fields: tuple[Any, ...]) -> bool:
    return bool(fields[1] or fields[2] or fields[5] or fields[6] or fields[8])


def _mirror_local_source_map(db: Database, local_pid: str) -> dict[str, str]:
    """online source id → local slid（镜像 online_source_map + 旧式 source.sid 兜底）。"""
    out: dict[str, str] = {}
    try:
        for r in db.query_all(
            "SELECT m.online_sid AS osid, m.local_slid AS slid FROM online_source_map m "
            "JOIN source s ON s.slid = m.local_slid JOIN file f ON f.fid = s.fid WHERE f.pid = ?",
            (local_pid,),
        ):
            out[str(r["osid"])] = str(r["slid"])
    except Exception:  # noqa: BLE001 - 映射表缺失按无映射处理
        logger.debug("mirror source map(online_source_map) unavailable for %s", local_pid, exc_info=True)
    try:
        for r in db.query_all(
            "SELECT s.sid AS osid, s.slid AS slid FROM source s JOIN file f ON f.fid = s.fid "
            "WHERE f.pid = ? AND s.sid IS NOT NULL AND s.sid != ''",
            (local_pid,),
        ):
            out.setdefault(str(r["osid"]), str(r["slid"]))
    except Exception:  # noqa: BLE001
        logger.debug("mirror source map(source.sid) unavailable for %s", local_pid, exc_info=True)
    return out


def _refresh_mirror_typeset(
    db: Database, provider: OnlineProvider, online_pid: str, local_pid: str,
    targets: list[dict[str, Any]], ts: int, counts: dict[str, Any],
) -> None:
    """把线上每 target 的 typeset-fonts 刷进只读镜像（dirty=1 本地行保护；非 dirty 更新/删除）。

    pull_sync 的全量也拉 typeset；但只读镜像不再无条件后台轮询后，进入在线项目时的 prepare 也必须补齐
    远端既有字体选择（本地字体识别/嵌字依赖），否则镜像里的 typeset 只能来自本次会话。每 target 1 个请求；
    单 target 失败只跳过该 target（老服务端没有该端点也不影响镜像其余数据）。
    """
    osid_to_slid = _mirror_local_source_map(db, local_pid)
    if not osid_to_slid:
        return
    for t in targets:
        tid = str(t.get("id") or "")
        lang = _online_lang(t)
        if not tid or not lang:
            continue
        try:
            doc = _fetch_online(provider, "GET", f"/v1/projects/{online_pid}/typeset-fonts?target_id={tid}")
        except Exception as exc:  # noqa: BLE001 - 字体选择刷新失败不阻塞镜像
            logger.info("online mirror typeset fonts skipped %s/%s: %s", online_pid, tid, exc)
            continue
        items = doc.get("items") if isinstance(doc, dict) else doc
        if not isinstance(items, list):
            continue
        with db.transaction() as conn:
            local_rows = conn.execute(
                "SELECT tf.tlfid, tf.slid, tf.original_text, tf.original_family_key, tf.original_dsig, tf.original_auto, tf.weight, tf.replacement_family_key, tf.replacement_dsig, tf.replacement_weight, tf.replacement_manual, tf.dirty FROM typeset_font tf JOIN source s ON s.slid = tf.slid JOIN file f ON f.fid = s.fid WHERE f.pid = ? AND tf.target_language = ?",
                (local_pid, lang),
            ).fetchall()
            local_by_slid = {str(r["slid"]): dict(r) for r in local_rows}
            remote_slids: set[str] = set()
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                sid = str(raw.get("source_id") or "")
                slid = osid_to_slid.get(sid)
                if not slid:
                    continue
                remote_slids.add(slid)
                fields = _typeset_choice_fields(raw)
                local = local_by_slid.get(slid)
                if local is None:
                    if not _typeset_has_choice(fields):
                        continue
                    cur = conn.execute(
                        "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_dsig, original_auto, weight, replacement_family_key, replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0) "
                        "ON CONFLICT(slid, target_language) DO UPDATE SET original_text = excluded.original_text, original_family_key = excluded.original_family_key, original_dsig = excluded.original_dsig, original_auto = excluded.original_auto, weight = excluded.weight, replacement_family_key = excluded.replacement_family_key, replacement_dsig = excluded.replacement_dsig, replacement_weight = excluded.replacement_weight, replacement_manual = excluded.replacement_manual, updated_at = excluded.updated_at, dirty = 0 WHERE typeset_font.dirty = 0",
                        (new_id(PREFIX_TYPESET_FONT), local_pid, slid, lang, *fields, ts),
                    )
                    if int(cur.rowcount or 0) > 0:
                        counts["typeset"] = int(counts.get("typeset") or 0) + 1
                else:
                    cur_fields = (str(local.get("original_text") or ""), local.get("original_family_key"), local.get("original_dsig"), 1 if local.get("original_auto") else 0, str(local.get("weight") or "R"), local.get("replacement_family_key"), local.get("replacement_dsig"), local.get("replacement_weight"), 1 if local.get("replacement_manual") else 0)
                    if cur_fields == fields:
                        continue
                    if int(local.get("dirty") or 0):
                        continue  # 本地自动化/手工选择未上推 → 保留本地
                    conn.execute(
                        "UPDATE typeset_font SET original_text = ?, original_family_key = ?, original_dsig = ?, original_auto = ?, weight = ?, replacement_family_key = ?, replacement_dsig = ?, replacement_weight = ?, replacement_manual = ?, updated_at = ?, dirty = 0 WHERE tlfid = ?",
                        (*fields, ts, local["tlfid"]),
                    )
                    counts["typeset"] = int(counts.get("typeset") or 0) + 1
            # 线上已删除：只删除「来源映射到线上」且本地非 dirty 的行；本地独有 source 的行保留
            mapped_slids = set(osid_to_slid.values())
            for slid, local in local_by_slid.items():
                if slid not in mapped_slids or slid in remote_slids:
                    continue
                if int(local.get("dirty") or 0):
                    continue
                conn.execute("DELETE FROM typeset_font WHERE tlfid = ?", (local["tlfid"],))
                counts["typeset"] = int(counts.get("typeset") or 0) + 1


def _refresh_mirror_unlocked(db: Database, provider: OnlineProvider, storage: Any, online_pid: str, *, with_images: bool = True) -> dict[str, Any]:
    """在线 → 本地只读镜像（幂等、增量）：项目/文件/原文/我的译文/目标语言映射；原图按内容寻址下载。"""
    ensure_tables(db)
    ts = now_ms()
    online_pid = str(online_pid)
    proj = _fetch_online(provider, "GET", f"/v1/projects/{online_pid}")
    if not isinstance(proj, dict):
        raise ApiError(502, "ONLINE_BAD_RESPONSE", "线上项目详情响应异常")
    targets = _fetch_online(provider, "GET", f"/v1/projects/{online_pid}/targets")
    targets = targets if isinstance(targets, list) else []
    languages = [_online_lang(t) for t in targets if _online_lang(t)]
    src_lang = proj.get("source_language")
    src_code = src_lang.get("code") if isinstance(src_lang, dict) else str(src_lang or "ja")
    local_pid = _ensure_project_row(
        db, online_pid, {"name": proj.get("name"), "intro": proj.get("intro"), "source_language": src_code or "ja", "target_languages": languages}, ts,
    )
    # task-300：收敛后 map 指向「上传的本地项目」（uploaded_local=1）→ 它就是线上同一份，不再建镜像/不改原文译文；
    # 只确保映射/目标语言一致后就返回（刷新本地内容会覆盖上传项目的数据）。
    try:
        up_row = db.query_one("SELECT uploaded_local, mode, sid FROM project WHERE pid = ?", (local_pid,))
    except Exception:  # noqa: BLE001
        up_row = None
    if up_row is not None and int(up_row["uploaded_local"] or 0) == 1 and str(up_row["mode"] or "") == "mirrored" and str(up_row["sid"] or "") == online_pid:
        with db.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO online_project_map(online_pid, local_pid, created_at, updated_at) VALUES (?, ?, ?, ?)", (online_pid, local_pid, ts, ts))
            for t in targets:
                tid = str(t.get("id") or "")
                lang = _online_lang(t)
                if tid and lang:
                    conn.execute(
                        "INSERT INTO online_target_map(online_tid, online_pid, local_lang, created_at) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(online_tid) DO UPDATE SET online_pid = excluded.online_pid, local_lang = excluded.local_lang",
                        (tid, online_pid, lang, ts),
                    )
            conn.execute("UPDATE online_project_map SET updated_at = ? WHERE online_pid = ?", (ts, online_pid))
        return {"local_pid": local_pid, "online_pid": online_pid, "files": 0, "sources": 0, "translations": 0,
                "images_downloaded": 0, "images_present": 0, "reused_uploaded_local": True}
    # 目标语言映射（online target id ↔ local lang）
    with db.transaction() as conn:
        # 刷新 target_languages_json 使镜像与线上目标一致（若线上新增了目标语言）
        cur = conn.execute("SELECT target_languages_json FROM project WHERE pid = ?", (local_pid,)).fetchone()
        try:
            have = set(json.loads(cur["target_languages_json"] or "[]")) if cur is not None else set()
        except Exception:  # noqa: BLE001
            have = set()
        merged = list(languages) + [x for x in sorted(have) if x not in languages]
        if merged != list(have):
            conn.execute("UPDATE project SET target_languages_json = ? WHERE pid = ?", (json.dumps(merged, ensure_ascii=False), local_pid))
        for t in targets:
            tid = str(t.get("id") or "")
            lang = _online_lang(t)
            if tid and lang:
                conn.execute(
                    "INSERT INTO online_target_map(online_tid, online_pid, local_lang, created_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(online_tid) DO UPDATE SET online_pid = excluded.online_pid, local_lang = excluded.local_lang",
                    (tid, online_pid, lang, ts),
                )

    # 文件列表（用第一个目标取计数；文件顺序按线上）。服务端分页上限 100：按页取全（limit=100），
    # 不能只取 page=1&limit=1000（服务端截到 100 后旧代码误判为完整列表 → >100 文件的项目缺文件/缺映射）。
    first_tid = str(targets[0]["id"]) if targets else ""
    files = fetch_all_online_pages(
        provider,
        f"/v1/projects/{online_pid}/files",
        params={"target_id": first_tid} if first_tid else None,
    )
    counts = {"files": 0, "sources": 0, "translations": 0, "images_downloaded": 0, "images_present": 0, "typeset": 0}
    for fi, f in enumerate(files):
        online_fid = str(f.get("id") or "")
        if not online_fid:
            continue
        fmap = db.query_one("SELECT local_fid FROM online_file_map WHERE online_fid = ?", (online_fid,))
        local_fid: str | None = None
        if fmap is not None:
            local_fid = str(fmap["local_fid"])
            # 映射可能指向已删除/别的项目的文件（如转换项目被删/重建后）→ 校验仍属于当前镜像项目
            exists = db.query_one("SELECT fid FROM file WHERE fid = ? AND pid = ?", (local_fid, local_pid))
            if exists is not None:
                # 刷新顺序/名称/计数
                with db.transaction() as conn:
                    conn.execute("UPDATE file SET name = ?, page_rank = ?, updated_at = ? WHERE fid = ?", (str(f.get("name") or online_fid), fi, ts, local_fid))
            else:
                local_fid = None
        if local_fid is None:
            local_fid = new_id(PREFIX_FILE)
            name = str(f.get("name") or online_fid)
            with db.transaction() as conn:
                # task-294：镜像行的 sid 置 NULL（只靠 online_file_map 映射）——避免与转换后的本地文件（旧转换可能已带 sid）
                # 或其它本地项目同名 sid 触发 file.sid UNIQUE 冲突
                conn.execute(
                    "INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, page_rank, "
                    "sha256, file_size_kb, width, height, content_type, created_at, updated_at, dirty) "
                    "VALUES (?, NULL, ?, '', ?, 2, ?, '', ?, NULL, 0, NULL, NULL, NULL, ?, ?, 0)",
                    (local_fid, local_pid, name, name, fi, ts, ts),
                )
                conn.execute(
                    "INSERT INTO online_file_map(online_fid, local_fid, online_pid, created_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(online_fid) DO UPDATE SET local_fid = excluded.local_fid, online_pid = excluded.online_pid",
                    (online_fid, local_fid, online_pid, ts),
                )
        counts["files"] += 1
        # 原图（按内容下载一次）
        if with_images and storage is not None:
            row = db.query_one("SELECT sha256 FROM file WHERE fid = ?", (local_fid,))
            if row is not None and row["sha256"]:
                counts["images_present"] += 1
            else:
                try:
                    url = str(f.get("url") or "")
                    if url:
                        # OnlineProvider._transport_url 会把本机 localhost→127.0.0.1；绝对 URL 直接用
                        resp = provider.request("GET", url)
                        if resp.status_code == 200 and resp.content:
                            data = resp.content
                            from ..storage import inspect_image_bytes
                            info = inspect_image_bytes(data)
                            storage.put_image(data, info.sha256, info.ext)
                            with db.transaction() as conn:
                                ex = conn.execute("SELECT ref_count FROM image_object WHERE sha256 = ?", (info.sha256,)).fetchone()
                                if ex is None:
                                    conn.execute(
                                        "INSERT INTO image_object(sha256, ext, bytes, width, height, origin, ref_count, created_at, last_used_at) "
                                        "VALUES (?, ?, ?, ?, ?, 'cache', 1, ?, ?)",
                                        (info.sha256, info.ext, info.size_bytes, info.width, info.height, ts, ts),
                                    )
                                else:
                                    conn.execute("UPDATE image_object SET ref_count = ref_count + 1, last_used_at = ? WHERE sha256 = ?", (ts, info.sha256))
                                conn.execute(
                                    "UPDATE file SET sha256 = ?, file_size_kb = ?, width = ?, height = ?, content_type = ? WHERE fid = ?",
                                    (info.sha256, max(0, int(info.size_bytes // 1024)), info.width, info.height, info.content_type, local_fid),
                                )
                            counts["images_downloaded"] += 1
                except Exception as exc:  # noqa: BLE001 - 图片下载失败不阻塞镜像（详情页显示占位）
                    logger.warning("online mirror image download failed %s: %s", online_fid, exc)
        # 原文 + 我的译文（每个目标语言）
        for t in targets:
            tid = str(t.get("id") or "")
            lang = _online_lang(t)
            if not tid or not lang:
                continue
            try:
                srcs = _fetch_online(provider, "GET", f"/v1/files/{online_fid}/sources?target_id={tid}&paging=false")
            except Exception as exc:  # noqa: BLE001
                logger.warning("online mirror sources failed %s/%s: %s", online_fid, tid, exc)
                continue
            if not isinstance(srcs, list):
                continue
            # 本地镜像的该文件/该语言当前行（用于 upsert）
            # task-294：镜像 source.sid 置 NULL → 用 online_source_map 查已有镜像行（online_sid → local_slid）
            mapped_rows = db.query_all(
                "SELECT m.online_sid AS sid, s.slid AS slid, s.content AS content, s.rank AS rank FROM online_source_map m "
                "JOIN source s ON s.slid = m.local_slid WHERE s.fid = ?",
                (local_fid,),
            )
            by_sid = {str(r["sid"]): dict(r) for r in mapped_rows if r["sid"]}
            # 兼容旧镜像：早期版本 / pull_sync 某些路径会把 online sid 直接写在
            # source.sid，而不是 online_source_map。只按新表查会让本次刷新把这些
            # 行误判成「线上新增 source」，再用相同 rank INSERT → UNIQUE 冲突，
            # 导致 local-mirror/prepare 每次 500、镜像永远缺新文件/缺映射。
            legacy_rows = db.query_all(
                "SELECT slid, sid, content, rank FROM source WHERE fid = ? AND sid IS NOT NULL AND sid != ''",
                (local_fid,),
            )
            legacy_only_sids: set[str] = set()
            for r in legacy_rows:
                sid = str(r["sid"])
                if sid and sid not in by_sid:
                    by_sid[sid] = dict(r)
                    legacy_only_sids.add(sid)
            for rank, s in enumerate(srcs):
                online_sid = str(s.get("id") or "")
                if not online_sid:
                    continue
                lm = by_sid.get(online_sid)
                verts = s.get("vertices") or []
                if s.get("vertices_unit") not in (1, None) and len(verts) == 8:
                    # 旧像素坐标 → 归一化需要图宽高；线上当前 unit=1 直接存。unit=2 少见，保留原样。
                    pass
                if lm is not None:
                    local_slid = str(lm["slid"])
                    # 原文内容：只在本地未 dirty 时刷新（保留本地自动化 OCR 的 dirty 内容）
                    cur_rank = int(lm.get("rank") or 0)
                    if cur_rank != rank:
                        # 若目标 rank 已被本文件其它 source 占用（例如线上重排 source），
                        # 不强行 UPDATE 触发 UNIQUE；等后续完整同步再收敛，先保证镜像可刷新。
                        occupied = db.query_one(
                            "SELECT 1 AS x FROM source WHERE fid = ? AND rank = ? AND slid != ?",
                            (local_fid, rank, local_slid),
                        )
                        if occupied is None:
                            with db.transaction() as conn:
                                conn.execute("UPDATE source SET rank = ? WHERE slid = ?", (rank, local_slid))
                    # 把旧式 source.sid 映射补进 online_source_map（供 online-lookup / 自动化使用）
                    if online_sid in legacy_only_sids:
                        with db.transaction() as conn:
                            conn.execute(
                                "INSERT OR IGNORE INTO online_source_map(online_sid, local_slid, online_fid, created_at) "
                                "VALUES (?, ?, ?, ?)",
                                (online_sid, local_slid, online_fid, ts),
                            )
                else:
                    local_slid = new_id(PREFIX_SOURCE)
                    insert_rank = rank
                    occupied = db.query_one(
                        "SELECT 1 AS x FROM source WHERE fid = ? AND rank = ?", (local_fid, rank)
                    )
                    if occupied is not None:
                        mx = db.query_one("SELECT COALESCE(MAX(rank), -1) AS m FROM source WHERE fid = ?", (local_fid,))
                        insert_rank = int(mx["m"] if mx is not None else -1) + 1
                    with db.transaction() as conn:
                        conn.execute(
                            "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, "
                            "machine, blank, box_source, confidence, updated_at, dirty) VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'manual', 0, ?, 0)",
                            (local_slid, local_fid, insert_rank, str(s.get("content") or ""), float(s.get("x") or 0.0), float(s.get("y") or 0.0),
                             json.dumps(verts, ensure_ascii=False), int(s.get("position_type") or 1), 1 if s.get("machine") else 0, ts),
                        )
                        conn.execute("INSERT INTO online_source_map(online_sid, local_slid, online_fid, created_at) VALUES (?, ?, ?, ?)", (online_sid, local_slid, online_fid, ts))
                counts["sources"] += 1
                tr = s.get("my_translation") or {}
                if isinstance(tr, dict) and tr.get("id"):
                    online_tid = str(tr["id"])
                    existing_tr = db.query_one("SELECT local_tlid FROM online_translation_map WHERE online_tid = ?", (online_tid,))
                    if existing_tr is None:
                        row_tr = db.query_one("SELECT tlid FROM translation WHERE slid = ? AND target_language = ?", (local_slid, lang))
                        local_tlid = str(row_tr["tlid"]) if row_tr is not None else new_id(PREFIX_TRANSLATION)
                        content = str(tr.get("content") or "")
                        proof = str(tr.get("proofread_content") or "")
                        selected = 1 if tr.get("selected") else 0
                        with db.transaction() as conn:
                            if row_tr is None:
                                conn.execute(
                                    "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) "
                                    "VALUES (?, NULL, ?, ?, ?, ?, ?, ?, 0)",
                                    (local_tlid, local_slid, lang, content, proof, selected, ts),
                                )
                            else:
                                # 不写 translation.sid（UNIQUE，避免与旧转换项目/其它行冲突）；映射走 online_translation_map
                                conn.execute(
                                    "UPDATE translation SET content = ?, proofread_content = ?, selected = ?, updated_at = ?, dirty = 0 WHERE tlid = ?",
                                    (content, proof, selected, ts, local_tlid),
                                )
                            conn.execute(
                                "INSERT INTO online_translation_map(online_tid, local_tlid, target_id, created_at) VALUES (?, ?, ?, ?) "
                                "ON CONFLICT(online_tid) DO UPDATE SET local_tlid = excluded.local_tlid, target_id = excluded.target_id",
                                (online_tid, local_tlid, tid, ts),
                            )
                        counts["translations"] += 1
    # 字体选择：每 target 1 个请求；只读镜像不再无条件后台轮询后，prepare 也要补齐 typeset-fonts，
    # 否则本地字体识别/嵌字在进入项目时看不到远端既有选择（pull 全量也拉，但不能依赖它及时跑）。
    _refresh_mirror_typeset(db, provider, online_pid, local_pid, targets, ts, counts)
    counts["local_pid"] = local_pid
    counts["online_pid"] = online_pid
    return counts


def refresh_mirror(db: Database, provider: OnlineProvider, storage: Any, online_pid: str, *, with_images: bool = True) -> dict[str, Any]:
    """在线 → 本地只读镜像（幂等、增量）；与 pull_sync 写入串行化。

    **同一 online_pid 单飞（single-flight）**：某个 prepare 在途时，其它线程对同一项目的
    refresh_mirror 不再重复请求线上/重复写库，而是等待同一次执行并拿到**同一个结果**
    （失败时收到**同一个异常**）；leader 在 finally 清理注册表并唤醒等待者，之后的新调用
    仍会正常重新 prepare（不缓存结果）。不同 online_pid 的镜像写入仍经
    ``_MIRROR_WRITE_LOCK`` 串行化，语义不变。同一线程重入（RLock 可重入）时直接执行，
    不等待自己，避免死锁。

    调用约定：除同一线程已在 refresh_mirror 内重入外，不要在持有 ``mirror_write_lock()``
    时调用本函数（否则可能与另一线程的 leader 互等；现有调用方均不这样用）。
    """
    key = str(online_pid)
    tid = threading.get_ident()
    leader = False
    flight: _MirrorFlight | None = None
    with _MIRROR_FLIGHT_LOCK:
        current = _MIRROR_INFLIGHT.get(key)
        if current is None:
            flight = _MirrorFlight(tid)
            _MIRROR_INFLIGHT[key] = flight
            leader = True
        elif current.owner != tid:
            flight = current  # 同 pid 已有 prepare 在途 → 等它的结果/异常（不持有写锁等待）
    if leader:
        assert flight is not None
        try:
            with _MIRROR_WRITE_LOCK:
                result = _refresh_mirror_unlocked(db, provider, storage, online_pid, with_images=with_images)
            flight.result = result
            return result
        except BaseException as exc:  # 原样转交给等待者后再抛出
            flight.error = exc
            raise
        finally:
            with _MIRROR_FLIGHT_LOCK:
                if _MIRROR_INFLIGHT.get(key) is flight:
                    _MIRROR_INFLIGHT.pop(key, None)
            flight.event.set()
    if flight is not None:
        flight.event.wait()
        if flight.error is not None:
            raise flight.error
        return flight.result  # type: ignore[return-value]
    # 同一线程重入：本线程就是 leader / 已持有可重入写锁 → 直接执行，不等待自己
    with _MIRROR_WRITE_LOCK:
        return _refresh_mirror_unlocked(db, provider, storage, online_pid, with_images=with_images)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
class PrepareLocalIn(BaseModel):
    with_images: bool = True


@router.post("/projects/{project_id}/local-mirror/prepare", summary="准备/刷新在线项目的本地只读镜像（供本地自动化引擎/字体识别使用）")
def prepare_local_mirror(project_id: str, request: Request, payload: PrepareLocalIn | None = None) -> dict[str, Any]:
    db: Database = request.app.state.db
    provider: OnlineProvider = getattr(request.app.state, "online_provider", None) or OnlineProvider(app=request.app)
    storage = getattr(request.app.state, "storage", None)
    from .online_workspace import OnlineHttpError
    try:
        counts = refresh_mirror(db, provider, storage, project_id, with_images=bool(payload.with_images if payload is not None else True))
    except OnlineHttpError as exc:
        status = 404 if exc.status == 404 else 502
        code = "ONLINE_PROJECT_NOT_FOUND" if exc.status == 404 else ("PROXY_OFFLINE" if exc.error == "PROXY_OFFLINE" else "ONLINE_MIRROR_FAILED")
        raise ApiError(status, code, f"准备本地镜像失败：{exc.message}", project_id=project_id) from exc
    return counts


def cleanup_local_mirror(db: Database, storage: Any, online_pid: str) -> dict[str, Any]:
    """清理某在线项目的本地镜像缓存（本地只读镜像项目 + 映射/同步/待推状态；不动线上项目，也不动 local_only 转换副本）。

    task-300（lead 追加安全保护）：若 online_project_map.local_pid 对应的是**本地创建并上传的项目**
    （project.uploaded_local=1，如上传后绑定同一份的本地项目）→ **绝不删除** 它的 project / file / source /
    translation / typeset / chapter 内容；只清理该在线 pid 的 online_* 映射、pull_sync_state、该在线项目的
    online_outbox 与活跃状态，并把本地项目变为**独立本地项目**（解绑、不再同步）：
    ``mode='local_only', sid=NULL, uploaded_local=1（保持本地项目列表可见）, sync_enabled=0, dirty=1``。
    返回 ``cleaned=True, detached_uploaded=True, preserved=True``。纯只读镜像（uploaded_local=0）仍走原「删除缓存」逻辑。
    """
    from collections import Counter
    ensure_tables(db)
    row = db.query_one("SELECT local_pid FROM online_project_map WHERE online_pid = ?", (online_pid,))
    local_pid = str(row["local_pid"]) if row is not None else None
    removed_files = 0
    removed_blobs = 0
    detached_uploaded = False
    preserved = False
    if local_pid:
        # ---- task-300：上传项目保护：不删内容，只解绑 → 独立本地项目 ----
        proj = None
        try:
            proj = db.query_one("SELECT pid, uploaded_local FROM project WHERE pid = ?", (local_pid,))
        except Exception:  # noqa: BLE001 - 旧库没有 uploaded_local 列
            proj = db.query_one("SELECT pid FROM project WHERE pid = ?", (local_pid,))
        is_uploaded = False
        if proj is not None:
            try:
                is_uploaded = int(proj["uploaded_local"] or 0) == 1
            except Exception:  # noqa: BLE001
                is_uploaded = False
        if is_uploaded:
            detached_uploaded = True
            preserved = True
            ts = now_ms()
            # 旧库可能还没有 sync_enabled 列（convert 时 add-only 加过；测试库/极旧库可能缺）→ 补列（失败忽略）
            try:
                pcols = {str(r[1]) for r in db.query_all("PRAGMA table_info(project)")}
                if "sync_enabled" not in pcols:
                    with db.transaction() as conn:
                        conn.execute("ALTER TABLE project ADD COLUMN sync_enabled INTEGER DEFAULT 0")
            except Exception:  # noqa: BLE001
                pass
            with db.transaction() as conn:
                try:
                    conn.execute(
                        "UPDATE project SET mode = 'local_only', sid = NULL, uploaded_local = 1, sync_enabled = 0, "
                        "dirty = 1, updated_at = ? WHERE pid = ?",
                        (ts, local_pid),
                    )
                except Exception:  # noqa: BLE001 - 极旧库没有 sync_enabled/uploaded_local 列（虽已 ensure）
                    conn.execute(
                        "UPDATE project SET mode = 'local_only', sid = NULL, dirty = 1, updated_at = ? WHERE pid = ?",
                        (ts, local_pid),
                    )
                # 该本地项目的文件/原文/译文 sid 是「它自己上传的服务端 id」；已解绑、不再同步 → 清为 NULL，
                # 之后重新上传/重新绑定时不会复用已删除的在线项目 id。**内容（file/source/translation 行）不动。**
                try:
                    conn.execute("UPDATE file SET sid = NULL WHERE pid = ?", (local_pid,))
                    conn.execute("UPDATE source SET sid = NULL WHERE fid IN (SELECT fid FROM file WHERE pid = ?)", (local_pid,))
                    conn.execute("UPDATE translation SET sid = NULL WHERE slid IN (SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?)", (local_pid,))
                except Exception:  # noqa: BLE001
                    pass
                try:
                    conn.execute("DELETE FROM pull_sync_state WHERE pid = ?", (local_pid,))
                except Exception:  # noqa: BLE001
                    pass
                # dirty：文件/原文/译文都置 1（本地独立项目，未上传；等待用户重新上传/手动处理）
                try:
                    conn.execute("UPDATE file SET dirty = 1 WHERE pid = ?", (local_pid,))
                    conn.execute("UPDATE source SET dirty = 1 WHERE fid IN (SELECT fid FROM file WHERE pid = ?)", (local_pid,))
                    conn.execute("UPDATE translation SET dirty = 1 WHERE slid IN (SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?)", (local_pid,))
                except Exception:  # noqa: BLE001
                    pass
        else:
            files = db.query_all("SELECT fid, sha256 FROM file WHERE pid = ?", (local_pid,))
            removed_files = len(files)
            ref_counts = Counter(r["sha256"] for r in files if r["sha256"])
            with db.transaction() as conn:
                conn.execute("DELETE FROM typeset_font WHERE pid = ?", (local_pid,))
                try:
                    conn.execute("DELETE FROM chapter WHERE project_id = ?", (local_pid,))
                except Exception:  # noqa: BLE001
                    pass
                conn.execute("DELETE FROM project WHERE pid = ?", (local_pid,))
                try:
                    conn.execute("DELETE FROM pull_sync_state WHERE pid = ?", (local_pid,))
                except Exception:  # noqa: BLE001
                    pass
                for sha, n in ref_counts.items():
                    conn.execute("UPDATE image_object SET ref_count = MAX(ref_count - ?, 0) WHERE sha256 = ?", (n, sha))
                if storage is not None:
                    for sha in ref_counts:
                        blob = conn.execute("SELECT ext, ref_count FROM image_object WHERE sha256 = ?", (sha,)).fetchone()
                        if blob is not None and int(blob["ref_count"]) <= 0:
                            try:
                                if storage.remove_image(sha, blob["ext"]):
                                    removed_blobs += 1
                                conn.execute("DELETE FROM image_object WHERE sha256 = ?", (sha,))
                            except Exception:  # noqa: BLE001
                                pass
    # 映射表 & outbox & 内存状态
    with db.transaction() as conn:
        try:
            fids = [str(r["online_fid"]) for r in conn.execute("SELECT online_fid FROM online_file_map WHERE online_pid = ?", (online_pid,)).fetchall()]
        except Exception:  # noqa: BLE001
            fids = []
        # 删除 online_* map by online pid / online file ids
        conn.execute("DELETE FROM online_file_map WHERE online_pid = ?", (online_pid,))
        try:
            conn.execute("DELETE FROM online_target_map WHERE online_pid = ?", (online_pid,))
        except Exception:  # noqa: BLE001
            pass
        for fid in fids:
            conn.execute("DELETE FROM online_source_map WHERE online_fid = ?", (fid,))
        try:
            conn.execute("DELETE FROM online_source_map WHERE online_sid NOT IN (SELECT sid FROM source WHERE sid IS NOT NULL) AND online_fid = ''")
        except Exception:  # noqa: BLE001
            pass
        conn.execute("DELETE FROM online_project_map WHERE online_pid = ?", (online_pid,))
        try:
            # task-300：该在线项目已完结/删除 → 它的 automation outbox 全清（含 done 历史；detached_uploaded 与纯镜像同）
            conn.execute("DELETE FROM online_outbox WHERE project_id = ?", (online_pid,))
        except Exception:  # noqa: BLE001
            pass
        # 额外保护：detached uploaded 情况下，按该本地项目归集的 online_* 残留也清干净（防止 map online_pid 字段不一致留孤儿）
        if detached_uploaded and local_pid:
            try:
                conn.execute("DELETE FROM online_file_map WHERE local_fid IN (SELECT fid FROM file WHERE pid = ?)", (local_pid,))
                conn.execute("DELETE FROM online_source_map WHERE local_slid IN (SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?)", (local_pid,))
                conn.execute("DELETE FROM online_translation_map WHERE local_tlid IN (SELECT t.tlid FROM translation t JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid WHERE f.pid = ?)", (local_pid,))
                conn.execute("DELETE FROM online_project_map WHERE local_pid = ?", (local_pid,))
            except Exception:  # noqa: BLE001
                pass
    return {
        "ok": True, "online_pid": online_pid, "local_pid": local_pid,
        "removed_files": removed_files, "removed_blobs": removed_blobs,
        "cleaned": local_pid is not None,
        # task-300：uploaded_local=1 的上传项目 → 不删内容、解绑为独立本地项目时这些字段为 True
        "detached_uploaded": detached_uploaded, "preserved": preserved,
    }


@router.post("/projects/{project_id}/local-mirror/cleanup", summary="清理某在线项目的本地镜像缓存（已完结项目；不动线上项目与本地转换副本）")
def cleanup_local_mirror_api(project_id: str, request: Request) -> dict[str, Any]:
    db: Database = request.app.state.db
    storage = getattr(request.app.state, "storage", None)
    res = cleanup_local_mirror(db, storage, project_id)
    # 内存状态：清 pull_sync 的 active/cursor、outbox 快照
    try:
        pull = getattr(request.app.state, "pull_sync", None)
        if pull is not None and res.get("local_pid"):
            pull._state.pop(str(res["local_pid"]), None)
            pull._active.pop(str(res["local_pid"]), None) if hasattr(pull, "_active") else None
    except Exception:  # noqa: BLE001
        pass
    return res


class SyncLocalIn(BaseModel):
    since_ms: int | None = None
    target_language: str | None = None


@router.post("/projects/{project_id}/automation/sync-local", summary="把本地镜像中自动化产生的脏行增量入队在线限速 outbox（并清 dirty）")
def sync_local_automation(project_id: str, request: Request, payload: SyncLocalIn | None = None) -> dict[str, Any]:
    db: Database = request.app.state.db
    ensure_tables(db)
    worker: OnlineOutboxWorker = _worker(request)
    online_pid = str(project_id)
    local_pid_row = db.query_one("SELECT local_pid FROM online_project_map WHERE online_pid = ?", (online_pid,))
    if local_pid_row is None:
        raise ApiError(404, "ONLINE_MIRROR_NOT_FOUND", "该在线项目尚未准备本地镜像（先调用 local-mirror/prepare）", project_id=online_pid)
    local_pid = str(local_pid_row["local_pid"])
    # ---- task-300：上传成功项目（uploaded_local=1）同样能走 sync-local —— 映射兜底 ----------------
    targets = db.query_all("SELECT online_tid, local_lang FROM online_target_map WHERE online_pid = ?", (online_pid,))
    lang_to_tid = {str(t["local_lang"]): str(t["online_tid"]) for t in targets}
    journal_server: dict[str, Any] = {}
    # 兜底 1：上传 journal 的 server.target_ids（语言 code → 在线 target id）
    try:
        from .journal import JournalStore  # noqa: PLC0415

        data_dir = getattr(getattr(request.app.state, "settings", None), "data_dir", None)
        if data_dir:
            j = JournalStore(data_dir).load(local_pid) or {}
            js = j.get("server") if isinstance(j, dict) else None
            if isinstance(js, dict):
                journal_server = js
                if str(js.get("project_id") or "") == online_pid and isinstance(js.get("target_ids"), dict):
                    for k, v in js["target_ids"].items():
                        if k and v:
                            lang_to_tid.setdefault(str(k), str(v))
    except Exception:  # noqa: BLE001
        pass
    if not lang_to_tid:
        # 兜底 1b：journal 缺失（已回滚重建/数据搬迁）→ 在线 targets API（GET /v1/projects/<pid>/targets）
        try:
            provider = getattr(request.app.state, "online_provider", None)
            if provider is not None:
                online_targets = provider.request_json("GET", f"/v1/projects/{online_pid}/targets")
                if isinstance(online_targets, list):
                    for ot in online_targets:
                        if not isinstance(ot, dict) or not ot.get("id"):
                            continue
                        lang = _online_lang(ot) or str(ot.get("code") or "")
                        if lang:
                            lang_to_tid[str(lang)] = str(ot["id"])
        except Exception:  # noqa: BLE001
            pass
    # online sid 映射：local slid → online sid
    src_rows = db.query_all("SELECT online_sid, local_slid FROM online_source_map")
    sid_of_slid = {str(r["local_slid"]): str(r["online_sid"]) for r in src_rows}
    # 兜底 2：本地 source.sid（上传阶段已回填，server source id = online sid）→ 只对 uploaded_local 的本项目行
    try:
        for r in db.query_all(
            "SELECT s.slid, s.sid AS ssid, f.sid AS fsid FROM source s JOIN file f ON f.fid = s.fid "
            "WHERE f.pid = ? AND s.sid IS NOT NULL AND s.sid != ''",
            (local_pid,),
        ):
            sid_of_slid.setdefault(str(r["slid"]), str(r["ssid"]))
    except Exception:  # noqa: BLE001
        pass
    only_lang = payload.target_language if payload is not None else None

    queued = 0
    by_kind: dict[str, int] = {}
    skipped = 0
    scanned = 0
    now = now_ms()

    def bump(kind: str) -> None:
        nonlocal queued
        queued += 1
        by_kind[kind] = by_kind.get(kind, 0) + 1

    # 1) translation：dirty=1 的行 → POST /v1/sources/<online_sid>/translations
    tr_rows = db.query_all(
        "SELECT t.tlid, t.slid, t.target_language, t.content, t.proofread_content, t.selected, t.updated_at FROM translation t "
        "JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid WHERE f.pid = ? AND t.dirty = 1",
        (local_pid,),
    )
    done_tlids: list[str] = []
    new_source_trs: dict[str, list[dict[str, Any]]] = {}
    for r in tr_rows:
        scanned += 1
        online_sid = sid_of_slid.get(str(r["slid"]))
        lang = str(r["target_language"])
        online_tid = lang_to_tid.get(lang)
        content = str(r["content"] or "")
        if not online_tid or not content.strip() or (only_lang and lang != only_lang):
            skipped += 1
            continue
        if not online_sid:
            # 新框（本轮新打出的框，线上还没有 sid）：随 source_create 一起推；worker 成功后清 dirty
            new_source_trs.setdefault(str(r["slid"]), []).append({
                "lang": lang, "target_id": online_tid, "content": content, "tlid": str(r["tlid"]),
                "proofread_content": str(r["proofread_content"] or ""), "selected": 1 if r["selected"] else 0,
            })
            continue
        payload: dict[str, Any] = {"content": content, "target_id": online_tid}
        if str(r["proofread_content"] or "").strip() or int(r["selected"] or 0):
            payload["proofread_content"] = str(r["proofread_content"] or "")
            payload["selected"] = 1 if r["selected"] else 0
        worker.enqueue(online_pid, kind="translation", ref=online_sid, payload=payload, target_language=online_tid)
        bump("translation")
        done_tlids.append(str(r["tlid"]))
    # 2) typeset_font：dirty=1 的行按 target_language 分组 → PUT /v1/projects/<pid>/typeset-fonts
    tf_rows = db.query_all(
        "SELECT tf.* FROM typeset_font tf JOIN source s ON s.slid = tf.slid JOIN file f ON f.fid = s.fid "
        "WHERE f.pid = ? AND tf.dirty = 1",
        (local_pid,),
    )
    done_tlfids: list[str] = []
    tf_by_lang: dict[str, list[dict[str, Any]]] = {}
    # 2026-12-27 23:24 P2：新框的字体选择/识别（dirty typeset_font）随 source_create 一起推（按 target 分组附在 payload['typeset']）
    new_source_tf: dict[str, list[dict[str, Any]]] = {}
    for r in tf_rows:
        scanned += 1
        lang = str(r["target_language"])
        slid = str(r["slid"])
        online_sid = sid_of_slid.get(slid)
        if not online_sid and slid in new_source_trs:
            tid = lang_to_tid.get(lang)
            if tid:
                new_source_tf.setdefault(slid, []).append({
                    "tlfid": str(r["tlfid"]), "lang": lang, "target_id": tid,
                    "original_text": str(r["original_text"] or ""),
                    "original_family_key": r["original_family_key"],
                    "original_dsig": r["original_dsig"],
                    "original_auto": bool(r["original_auto"]),
                    "weight": str(r["weight"] or "R"),
                    "replacement_family_key": r["replacement_family_key"],
                    "replacement_dsig": r["replacement_dsig"],
                    "replacement_weight": r["replacement_weight"],
                    "replacement_manual": bool(r["replacement_manual"]),
                })
            continue
        if not online_sid or lang not in lang_to_tid or (only_lang and lang != only_lang):
            skipped += 1
            continue
        tf_by_lang.setdefault(lang, []).append({
            "source_id": online_sid,
            "original_text": str(r["original_text"] or ""),
            "original_family_key": r["original_family_key"],
            "original_dsig": r["original_dsig"],
            "original_auto": bool(r["original_auto"]),
            "weight": str(r["weight"] or "R"),
            "replacement_family_key": r["replacement_family_key"],
            "replacement_dsig": r["replacement_dsig"],
            "replacement_weight": r["replacement_weight"],
            "replacement_manual": bool(r["replacement_manual"]),
        })
        done_tlfids.append(str(r["tlfid"]))
    for lang, items in tf_by_lang.items():
        online_tid = lang_to_tid[lang]
        worker.enqueue(online_pid, kind="typeset", ref=online_tid, payload={"target_id": online_tid, "items": items}, target_language=online_tid, source="automation")
        bump("typeset")
    # 3) source：dirty=1 的行 → 已有 sid 的 PUT /v1/sources/<online_sid>；新框（无 sid）→ source_create（带译文）
    src_dirty = db.query_all(
        "SELECT s.slid, s.fid, s.content, s.x, s.y, s.position_type, s.vertices_json, s.updated_at, s.box_source, f.pid AS lpid "
        "FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ? AND s.dirty = 1",
        (local_pid,),
    )
    done_slids: list[str] = []
    # local fid → online fid
    ofid_by_lfid: dict[str, str] = {}
    try:
        for m in db.query_all("SELECT local_fid, online_fid FROM online_file_map WHERE online_pid = ?", (online_pid,)):
            ofid_by_lfid[str(m["local_fid"])] = str(m["online_fid"])
    except Exception:  # noqa: BLE001
        pass
    # task-300 兜底：本地 file.sid（上传阶段回填的 server fid）= 在线 fid
    try:
        for m in db.query_all("SELECT fid, sid FROM file WHERE pid = ? AND sid IS NOT NULL AND sid != ''", (local_pid,)):
            ofid_by_lfid.setdefault(str(m["fid"]), str(m["sid"]))
    except Exception:  # noqa: BLE001
        pass
    try:
        from ..models import vertices_from_json  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        vertices_from_json = None  # type: ignore
    for r in src_dirty:
        scanned += 1
        online_sid = sid_of_slid.get(str(r["slid"]))
        if online_sid:
            worker.enqueue(online_pid, kind="source", ref=online_sid, payload={"content": str(r["content"] or "")}, source="automation")
            bump("source")
            done_slids.append(str(r["slid"]))
            continue
        # 新框：只推本轮新打的（box_source=local）或任何无 sid dirty 行（新框）
        # task-300：对被 sync-local 扫描到的「无 sid dirty 行」加保护 —— 只允许：
        #   * 自动化创建的新框：box_source in ('local','llm')（不论是空原文还是 OCR 后带内容）；或
        #   * 非 manual 且 content 非空；
        # 上传项目（uploaded_local=1）里遗留的「手工空框」（box_source='manual' 且 sid NULL，上传时本就没上/失败）
        # 绝不能在 sync-local 时被当作新框 POST 到线上（否则线上被凭空塞空 source）。skip 并保持原样（dirty 保持）。
        box_source = str(r["box_source"] or "manual")
        content_text = str(r["content"] or "")
        is_auto_created_box = box_source in ("local", "llm")
        if not is_auto_created_box and not (box_source != "manual" and content_text.strip() != ""):
            skipped += 1
            continue
        online_fid = ofid_by_lfid.get(str(r["fid"]))
        if not online_fid:
            skipped += 1
            continue
        try:
            verts = vertices_from_json(r["vertices_json"]) if vertices_from_json is not None else []
        except Exception:  # noqa: BLE001
            verts = []
        worker.enqueue(
            online_pid, kind="source_create", ref=str(r["slid"]),
            payload={
                "local_fid": str(r["fid"]), "online_fid": online_fid, "content": str(r["content"] or ""),
                "x": float(r["x"] or 0.0), "y": float(r["y"] or 0.0), "position_type": int(r["position_type"] or 1),
                "vertices": verts, "translations": new_source_trs.get(str(r["slid"]), []),
                "typeset": new_source_tf.get(str(r["slid"]), []),
            },
            source="automation",
        )
        bump("source_create")
        # dirty 保持 1（由 worker 完成后清）；避免每次 sync-local 重复入队：靠 enqueue 合并 pending 行（同 kind/ref）幂等
    # 入队成功后清 dirty（只清已入队的行；新框 source 由 worker 清）

    # 入队成功后清 dirty（只清已入队的行；skipped 的保持 dirty 以便下次映射齐后再入队）
    if done_tlids or done_tlfids or done_slids:
        with db.transaction() as conn:
            for tlid in done_tlids:
                conn.execute("UPDATE translation SET dirty = 0 WHERE tlid = ?", (tlid,))
            for tlfid in done_tlfids:
                conn.execute("UPDATE typeset_font SET dirty = 0 WHERE tlfid = ? AND updated_at <= ?", (tlfid, now))
            for slid in done_slids:
                conn.execute("UPDATE source SET dirty = 0 WHERE slid = ?", (slid,))
    return {"queued": queued, "by_kind": by_kind, "skipped": skipped, "scanned": scanned, "status": worker.status(online_pid), "local_pid": local_pid}


def reset_online_dirty_for_tests(db: Database, local_pid: str) -> None:  # pragma: no cover - 测试辅助
    with db.transaction() as conn:
        conn.execute("UPDATE translation SET dirty = 0 WHERE slid IN (SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?)", (local_pid,))
        conn.execute("UPDATE source SET dirty = 0 WHERE fid IN (SELECT fid FROM file WHERE pid = ?)", (local_pid,))


class OnlineSourceDirectionIn(BaseModel):
    """在线项目手动横竖排（本机镜像字段，不回写线上）。"""

    online_source_id: str = Field(min_length=1, max_length=64)
    text_direction: str | None = Field(default=None, max_length=32)


def _normalize_online_source_direction(raw: Any) -> str | None:
    """与 v1compat._normalize_text_direction 同口径：horizontal / vertical / 自动（None）。"""
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if text in ("", "auto", "null", "none", "default", "keep"):
        return None
    if text in ("horizontal", "vertical"):
        return text
    raise ApiError(
        422,
        "TEXT_DIRECTION_INVALID",
        "text_direction 只能是 horizontal / vertical / null（自动）",
        field="text_direction",
    )


@router.put("/projects/{project_id}/source-direction", summary="在线项目手动横竖排（仅写本机在线镜像，不标 dirty、不回写线上）")
def set_online_source_direction(
    project_id: str,
    payload: OnlineSourceDirectionIn,
    request: Request,
) -> dict[str, Any]:
    """在线项目的「切换为横排/竖排」：持久化到本机镜像 ``source.text_direction``。

    为什么单独一个端点、而不是直接 PUT /local/v1/sources/{slid}：
    - 线上后端（r34 等）没有 ``text_direction`` 字段；在线工作区业务 API 走 /api，直发会被
      线上 marshmallow 剥离成空更新并返回「没有有效参数」（用户 2026-12-31 报错）。
    - 本机镜像允许该字段；但它仅用于客户端预览 / 本地 PSD 导出，且**不应**进入自动化 outbox
      （不属于要回写线上的内容）。因此这里只改镜像 ``text_direction`` / ``updated_at``，
      保持 ``dirty=0``，也不触达线上。

    ``project_id`` 接受线上项目 id（24 hex）或本地镜像 p_<ULID>；只操作已存在的镜像，
    不自动抓取线上数据。返回的值以本机落库为准。
    """
    db: Database = request.app.state.db
    ensure_tables(db)
    key = str(project_id or "").strip()
    mapping = db.query_one(
        "SELECT online_pid, local_pid FROM online_project_map WHERE online_pid = ?",
        (key,),
    )
    if mapping is None:
        mapping = db.query_one(
            "SELECT online_pid, local_pid FROM online_project_map WHERE local_pid = ?",
            (key,),
        )
    if mapping is None:
        raise ApiError(
            404,
            "ONLINE_MIRROR_NOT_FOUND",
            f"在线项目的本地镜像尚未准备：{key}",
            project_id=key,
        )
    online_pid = str(mapping["online_pid"])
    local_pid = str(mapping["local_pid"])
    online_sid = str(payload.online_source_id or "").strip()
    row = db.query_one(
        "SELECT m.local_slid FROM online_source_map m "
        "JOIN source s ON s.slid = m.local_slid "
        "JOIN file f ON f.fid = s.fid "
        "WHERE m.online_sid = ? AND f.pid = ?",
        (online_sid, local_pid),
    )
    if row is None:
        raise ApiError(
            404,
            "ONLINE_MIRROR_SOURCE_NOT_FOUND",
            "本地在线镜像尚未包含该原文，请等待镜像刷新完成后重试，或重新进入项目。",
            online_source_id=online_sid,
            online_project_id=online_pid,
        )
    direction = _normalize_online_source_direction(payload.text_direction)
    local_slid = str(row["local_slid"])
    with db.transaction() as conn:
        # 只写镜像；故意不动 dirty，避免进入 automation sync-local / 覆盖线上正文。
        conn.execute(
            "UPDATE source SET text_direction = ?, updated_at = ? WHERE slid = ?",
            (direction, now_ms(), local_slid),
        )
    return {
        "ok": True,
        "online_project_id": online_pid,
        "online_source_id": online_sid,
        "local_source_id": local_slid,
        "text_direction": direction,
    }


@lookup_router.get("/online-lookup", summary="在线 id → 本地镜像 id 映射（项目/文件/原文/译文/目标语言）")
def online_lookup(request: Request) -> dict[str, Any]:
    db: Database = request.app.state.db
    ensure_tables(db)
    proj = {str(r["online_pid"]): str(r["local_pid"]) for r in db.query_all("SELECT online_pid, local_pid FROM online_project_map")}
    files = {str(r["online_fid"]): str(r["local_fid"]) for r in db.query_all("SELECT online_fid, local_fid FROM online_file_map")}
    sources = {str(r["online_sid"]): str(r["local_slid"]) for r in db.query_all("SELECT online_sid, local_slid FROM online_source_map")}
    translations = {str(r["online_tid"]): str(r["local_tlid"]) for r in db.query_all("SELECT online_tid, local_tlid FROM online_translation_map")}
    targets: dict[str, str] = {}
    for r in db.query_all("SELECT online_tid, online_pid, local_lang FROM online_target_map"):
        local_pid = proj.get(str(r["online_pid"]))
        if local_pid:
            targets[str(r["online_tid"])] = _local_target_id(db, local_pid, str(r["local_lang"]))
    local_targets: dict[str, str] = {}
    for r in db.query_all("SELECT online_tid, online_pid, local_lang FROM online_target_map"):
        local_pid = proj.get(str(r["online_pid"]))
        if local_pid:
            local_targets[f"{local_pid}:{r['local_lang']}"] = str(r["online_tid"])
    # task-302：转换副本（owner 映射）不进入 project/file/source/translation 的「镜像」查找空间（保持镜像权威、
    # 不劫持在线工作区 prepare 的 local pid）；单独放 converted 命名空间供需要的调用方按 owner 查。
    converted: dict[str, dict[str, str]] = {}
    try:
        for r in db.query_all("SELECT owner_pid, online_fid, local_fid FROM online_conv_file_map"):
            converted.setdefault(str(r["owner_pid"]), {}).setdefault("files", {})[str(r["online_fid"])] = str(r["local_fid"])
        for r in db.query_all("SELECT owner_pid, online_sid, local_slid FROM online_conv_source_map"):
            converted.setdefault(str(r["owner_pid"]), {}).setdefault("sources", {})[str(r["online_sid"])] = str(r["local_slid"])
        for r in db.query_all("SELECT owner_pid, online_tid, local_tlid FROM online_conv_translation_map"):
            converted.setdefault(str(r["owner_pid"]), {}).setdefault("translations", {})[str(r["online_tid"])] = str(r["local_tlid"])
    except Exception:  # noqa: BLE001 - 极旧库无 conv 表
        converted = {}
    # 2026-12-31：在线项目手动横竖排（B-152 同批反馈）只存在本机镜像；把非空方向一并回给在线工作区，
    # 供嵌字预览 / 列表标签在刷新/重进项目后恢复。没有该字段的旧后端/旧库也安全（空对象）。
    source_directions: dict[str, str] = {}
    try:
        for r in db.query_all(
            "SELECT m.online_sid, s.text_direction FROM online_source_map m "
            "JOIN source s ON s.slid = m.local_slid "
            "WHERE s.text_direction IN ('horizontal', 'vertical')"
        ):
            source_directions[str(r["online_sid"])] = str(r["text_direction"])
    except Exception:  # noqa: BLE001 - 极旧库没有 text_direction / 映射异常时不影响其它 lookup
        source_directions = {}
    return {
        "project": proj,
        "files": files,
        "sources": sources,
        "translations": translations,
        "targets": targets,
        "targetsReverse": local_targets,
        "converted": converted,
        "sourceDirections": source_directions,
    }
