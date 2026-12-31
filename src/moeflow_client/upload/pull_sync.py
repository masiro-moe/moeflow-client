# -*- coding: utf-8 -*-
"""task-296：双向实时同步 —— 线上修改向下覆盖客户端本地项目（mirrored 绑定项目 pull）+ 本地修改即时上行（manual_sync）。

## 背景（用户 14:4x）
「线上项目拉到本地作为本地操作，本地上传线上。我希望线上修改可以向客户端覆盖。同时同步中的项目可以即时同步，
多人多端可以共同作业（操作同一项则覆盖）」

已有能力：
- 上行：本地人工修改 → `manual_sync_outbox`（task-291）去抖 + 立即推线上；本地自动化 → `online_outbox` 限速（task-292/293）；
  在线工作区人工编辑直接 POST/PUT `/api`（成功写入由 proxy 记入 `online_manual_write`，供下行回声抑制，task-104）。
- 本模块：**下行 pull daemon**。对 `project.mode='mirrored'` 且 `project.sid` 非空（上传绑定线上项目）的本地项目，
  定期（2026-12-28 降载起：默认先每 30s 轻量探测（活跃工作区 8s，`POST /sync/active` 心跳加速），探测到变化才拉全量；
  全量兜底 TTL 非活跃 5min / 活跃 1min；见下方「2026-12-28 降载」章节）从线上拉取
  project / targets / files / 每文件的 sources（含 my_translation 的 content/proofread_content/selected）/
  typeset-fonts（每 target）→ 与本地已有内容比较 → **只把差异写回本地 SQLite**（不改 dirty=1、不触发 manual hooks，
  也不入任何 outbox → 防回声：拉下来的更新不会被当成本地手工/自动化改动再推回线上）。

## 覆盖策略（LWW：同一项后写覆盖）
- 以**线上为最新**应用差异（网页端/其他客户端的修改经线上服务器后写覆盖本地旧值）；每项一条记录：
  - translation（content/proofread_content/selected）：本地若有未推/正在推的 dirty 行（`manual_sync_outbox`
    pending/inflight 或 translation.dirty=1）→ 拉取时记录 conflict（`lww_conflicts` 计数 + 日志），**用线上内容覆盖本地**
    （同一项后写覆盖；本地随后再编辑会再次入队上行，不在这条拉取里回推）；
  - source（content/x/y/vertices_json/position_type）：同上（本地 dirty source 被线上覆盖时计 conflict，且把 source.dirty=0）；
  - typeset_font：本地 dirty 被覆盖时计 conflict 并清 dirty；
  - project（name/intro）、files（name/page_rank）、chapters：直接以线上覆盖；targets 不在本地建表（由 v1compat 动态返回）。
- 每次拉取后更新 `pull_sync_state(pid, last_pull_at, last_success_at, remote_version, counts_json, stats_json)`；
  `cursor`（remote_version）按**内容快照哈希**（project 名字/简介 + 每文件 sources（含 my_translation）稳定序列化
  + typeset items）判定：与上次相同 → 不写 DB（只更新 last_pull_at）；变化 → 应用差异并更新 cursor。
- 上行完成后（本地 manual_sync push 成功）线上数据变成本地刚才写的值 → 下一次 pull 比较相等，无差异，无回声。
- 未绑定（mode != mirrored 或 sid 为空 / 无 journal 绑定）→ 不拉（返回 bound=False）。
- 与在线项目镜像（online_bridge，独立 local pid，mode=mirrored 但**不在 upload_journal 绑定**/不是用户本地项目）：
  镜像没有 upload journal，且 mode=mirrored 但 project.sid 为 NULL → 不拉（绑定判定同 manual_sync.binding：sid 非空 +
  mode=mirrored + journal 状态不是 rolled_back）。

## 接口
- `GET  /local/v1/sync/status?project_id=...`（或 `/v1/upload/projects/{pid}/sync-status`）：拉取状态 + 绑定的上行
  manual_sync 状态聚合：`{state:'syncing'|'synced'|'idle'|'error'|'unbound'|'paused', bound, applying, last_pull_at,
  last_success_at, last_error, pull_count, applied_total, lww_conflicts, active, interval_ms, cursor, counts,
  outbox:{...manual_sync.sync_status}}`；
- `POST /local/v1/sync/pull` body `{project_id?, force?}`：立即拉一次（无 project_id → 全部绑定项目），返回每项目结果/汇总；
- `POST /local/v1/sync/active` body `{project_id, active:true|false}`：前端当前打开项目的活跃心跳（让该项目以 fast 间隔轮询并在
  下次轮询后下发 `data_changed` 版本号供前端自动刷新）；
- `POST /local/v1/sync/start|stop`：测试/调试；daemon 在 `create_app(auto_start_workers=True)` 自动启动。
- `GET  /local/v1/sync/events?project_id=...&since=version`（可选 `wait` 长轮询最多 20s）：给前端感知「远端变了」——
  返回 `{version, changed:bool, state, last_success_at, pull_count, applied_total, lww_conflicts, remote_version}`；
  前端轮询这个本地端点（500ms/1s）比轮询线上轻；`version` 在每次 apply 后 +1。

## 性能/实现
- 线上读取复用 `ServerClient`（server.py，`_request` 带当前 server config 的 token、trust_env=False；`upload_transport` 可注入 mock）。
- 每个绑定项目每次 pull：GET /v1/projects/{sid}、/targets、/chapters、/files?limit=100&page=1（服务端上限 100，按页直到短页/总数），
  每文件 GET /v1/files/{fid}/sources?target_id=<each target>&paging=false，每 target GET /typeset-fonts?target_id。
- 逐项目串行（一个 daemon 线程，轮询所有绑定项目）；网络失败不炸线程：记录 last_error、state='error'，按 backoff 重试；
  401/403 记录「无权限/登录过期」并暂停较久（不自动 logout）。
- 写 DB：新增列/表 add-only（不 bump user_version）：`pull_sync_state` 表；不修改现有表结构。

## 2026-12-28 降载：轻量探测（probe）→ 有变化才全量（task-310）

用户：「客户端修改在线项目 同步太过频繁，适当降低频率，并优先检查是否有修改（翻译校对打框），
而不是频繁拉取所有数据」。

旧行为：每个绑定项目每 `interval_ms`（默认 2.5s，活跃 1.2s）都拉整份快照（203 文件项目 ≈ 208 请求/次，
单次 6~35s）；大项目「间隔」只有 1.2s/12s，实际几乎一直在拉全量。实测 5 个绑定项目 ≈ 48 请求/秒。

新行为（两级节奏）：
1. **探测**：先用 1 个请求 `GET /v1/projects/{sid}` 取「便宜指纹」（edit_time + name/intro/status/源语言 +
   source_count/translated_source_count/checked_source_count/target_count）：
   - 指纹与上次成功同步后记录的一致 → **不拉全量**（只更新 last_probe_at/last_success_at/probe_skips）；
   - 指纹变化 → 才执行原 `_fetch_snapshot` + `apply_snapshot`；
   - 响应里没有 edit_time 也没有任何计数（老服务端/测试 mock）→ 标记 `probe_supported=0`，退回每轮全量（旧行为）。
2. **周期兜底全量**：即使探测说没变化，也每 `full_ttl_ms` 做一次全量，覆盖指纹盲区：
   - typeset-fonts PUT（只改 TypesetFont.edit_time，不更新 project.edit_time）、
   - 章节增删改（只改 chapter.edit_time）、
   - 文件重命名（File.rename 不更新 edit_time）、空文件/文件夹新建、
   - 非选定译文删除（计数不变、Translation.clear 不更新 edit_time）等。
   服务端建议（后续可做）：上述写操作也调用 `project.update_cache("edit_time")`，或增加 project.content_revision。
3. 公开且**反映在 project.edit_time / 计数**的变更（已核对 backend-v1 源码）：
   - 打框/移动/改框（PATCH /v1/files/<fid>/sources）→ file.update_cache("edit_time") → project.edit_time；
   - 原文修改（PUT /v1/sources/<sid> → Source.update_cache → file → project.edit_time）；
   - 译文/校对（POST /v1/files/<fid>/translations 或 PUT /v1/translations/<sid> → Translation.update_cache → file → project.edit_time）；
   - 选定/取消选定 → checked_source_count + edit_time；
   - 新增/删除源、文件上传/删除（file.update_cache("edit_time")）、目标增删（target_count 实时值）；
   - 项目名/简介（不更新 edit_time，但 name/intro 在 project GET 里 → 纳入指纹）。

默认值（可用环境变量覆盖，见模块常量）：
- 活跃（前端 `POST /sync/active` 心跳，TTL 20s）：探测间隔 8s，全量兜底 TTL 300s；
- 非活跃：探测间隔 30s，全量兜底 TTL 900s；
- 大项目（上次快照 files > 30）：非活跃探测间隔 ×2（60s）、全量 TTL ×2（活跃 600s / 非活跃 1800s）；
  活跃探测间隔保持 8s（保证 ~10s 内发现远端修改）。
- 同一项目自动全量最小间隔 60s（`MOEFLOW_PULL_MIN_FULL_INTERVAL_MS`）：探测到变化但距上次全量不足该值时
  只记 pending_change、不重拉全量，到点后的下一次探测再拉（多次变更合并为一次全量）。
- 手动 `POST /sync/pull`：跳过探测、直接拉全量（`probe=False`）；`force=true` 仍额外跳过 cursor 命中判断；
- 每条 `pull()` 结果记录 `requests`；`pull_sync_state` 记录 `probe_count/probe_skips/full_pull_count/
  last_probe_at/last_full_pull_at/requests_total/probe_fingerprint/probe_supported`，`/sync/status` 的 `down`
  暴露 `last_probe_at/probe_fingerprint/next_probe_in/full_pull_due/probe_skips/full_pull_count/big_project` 等。
- 环境变量：`MOEFLOW_PULL_PROBE=0` 关闭探测（恢复每轮全量）；`MOEFLOW_PULL_PROBE_INTERVAL_MS`、
  `MOEFLOW_PULL_ACTIVE_PROBE_INTERVAL_MS`、`MOEFLOW_PULL_FULL_TTL_MS`、`MOEFLOW_PULL_ACTIVE_FULL_TTL_MS`、
  `MOEFLOW_PULL_BIG_FILES`、`MOEFLOW_PULL_BIG_MULTIPLIER`、`MOEFLOW_PULL_SELF_WRITE_GRACE_MS`、
  `MOEFLOW_PULL_MIN_FULL_INTERVAL_MS`。

**只读在线镜像（`online_bridge` 的本地镜像）不再无条件后台轮询（2026-12-30）**：`online_project_map` 中
`uploaded_local != 1` 且没有上传 journal 的 mirrored 项目（与 `manual_sync._is_readonly_online_mirror` 同口径）
只在 `POST /sync/active` 心跳标记为活跃（在线工作区打开）时参与自动探测/全量；工作区关闭后不再产生任何
后台请求。本地上传项目（`uploaded_local=1`）和用户明确开启同步的转换项目不受影响；手动「立即拉取」仍可
对任意绑定项目按需全量拉取。prepare（`refresh_mirror`）同时补齐 typeset-fonts，因此镜像的字体选择不依赖
后台 pull。

**自身写入回声抑制（self-write echo grace，默认 8000ms）**：本地人工修改即时上行（manual_sync）、在线镜像
自动化 outbox（online_outbox）或在线工作区直接经 `/api` 的手工写入（`online_manual_write`，task-104）成功后，
线上 project.edit_time 也会变；下一次探测看起来像「远端变化」，但其实本地数据已经是最新。此时若
`manual_sync_outbox` / `online_outbox` / `online_manual_write` 里该项目最近 8s 内有已发送/待发送/在途记录或
直写记录，则**暂缓**这次全量（`self_write_deferred=True`，不推进 probe_fingerprint），等上行静默 ≥ grace 后
下一次探测再全量（并验证/吸收期间其他端的修改）。持续编辑时回声全量还被 `min_full_interval_ms` 合并，最多每
60s 一次（大项目/兜底 TTL 见上）；代价是「自己持续编辑期间」别人同时做的修改最多延迟约 1 个探测周期 + 最小
全量间隔。设 `MOEFLOW_PULL_SELF_WRITE_GRACE_MS=0` 可关闭。经 `/api` 的直写只有**成功**（2xx/3xx，写方法）才记录；
grace 内不拉全量（本地镜像已是刚写入的数据），grace 过后且满足最小全量间隔才全量吸收期间其他端的修改。

错误退避：401/403 与网络错误仍 2s→…→30s；400/404/410（如项目已完结/已删除）为 60s→…→300s；
429/5xx 为 60s→…→300s；**apply 失败**（本地写库异常，例如历史 UNIQUE 冲突）为 60s→…→600s，且同一远端
快照连续 apply 失败 3 次后不再自动重拉全量（保留 last_error；远端指纹变化或手动拉取后重试），避免 cursor
不推进时反复整份全量。`failed_full_count` / `last_apply_error` 持久化并在 `/sync/status` 暴露。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from typing import Any, Callable

from fastapi import APIRouter, Body, Query, Request
from pydantic import BaseModel, Field

from ..db import Database, now_ms
from ..ids import PREFIX_SOURCE, PREFIX_TRANSLATION, PREFIX_TYPESET_FONT, new_id
from .journal import JournalStore
from .server import ServerClient, ServerError

logger = logging.getLogger("moeflow_client.pull_sync")

router = APIRouter(prefix="/sync", tags=["sync"])

TABLE_DDL = """
CREATE TABLE IF NOT EXISTS pull_sync_state (
    pid             TEXT PRIMARY KEY,
    remote_version  TEXT NOT NULL DEFAULT '',
    version         INTEGER NOT NULL DEFAULT 0,
    pull_count      INTEGER NOT NULL DEFAULT 0,
    applied_total   INTEGER NOT NULL DEFAULT 0,
    lww_conflicts   INTEGER NOT NULL DEFAULT 0,
    last_pull_at    INTEGER,
    last_success_at INTEGER,
    last_error      TEXT,
    counts_json     TEXT NOT NULL DEFAULT '{}',
    stats_json      TEXT NOT NULL DEFAULT '{}',
    probe_fingerprint TEXT NOT NULL DEFAULT '',
    probe_supported   INTEGER NOT NULL DEFAULT 0,
    last_probe_at     INTEGER,
    probe_count       INTEGER NOT NULL DEFAULT 0,
    probe_skips       INTEGER NOT NULL DEFAULT 0,
    full_pull_count   INTEGER NOT NULL DEFAULT 0,
    last_full_pull_at INTEGER,
    requests_total    INTEGER NOT NULL DEFAULT 0,
    failed_full_count INTEGER NOT NULL DEFAULT 0,
    last_apply_error  TEXT,
    finished          INTEGER NOT NULL DEFAULT 0,
    online_status     INTEGER NOT NULL DEFAULT 0,
    finished_at       INTEGER
);
"""

# 探测间隔（2026-12-28 降载：原 2500/1200 是「每轮全量」的间隔；现在默认是「轻量探测」的间隔）
DEFAULT_INTERVAL_MS = 30000
ACTIVE_INTERVAL_MS = 8000
# 线上列表分页：服务端 APIKIT_PAGINATION_MAX_LIMIT=100（请求 1000 会被截到 100，旧代码按 len<1000
# 判短页 → >100 文件的项目只同步第一页）。统一 limit=100，按实际返回数/去重/页上限翻页。
FILES_PAGE_SIZE = 100
FILES_MAX_PAGES = 500
# 周期兜底全量 TTL（防探测指纹盲区）。2026-12-30 降频：probe 仍负责发现绝大多数改动，TTL 只兜底
# typeset/chapter/rename 等 edit_time 盲区；原 300s/60s 在活跃项目上仍产生大量全量。
DEFAULT_FULL_TTL_MS = 900000
ACTIVE_FULL_TTL_MS = 300000
# 同一项目自动全量最小间隔（ms）：探测到变化也先合并，避免持续编辑时每 8s 一次全量；手动/force 不受限。
DEFAULT_MIN_FULL_INTERVAL_MS = 60000
# 大项目（上次快照 files > 该值）：非活跃探测间隔与全量 TTL 乘 big_multiplier；活跃只放大全量 TTL
BIG_PROJECT_FILES = 30
BIG_PROJECT_MULTIPLIER = 2.0
ACTIVE_TTL_MS = 20000
MAX_RETRY_MS = 30000
# 自身写入回声抑制窗口（ms）：最近有本地 outbox 上行 → 探测到的 project.edit_time 变化先当回声，静默后再全量
DEFAULT_SELF_WRITE_GRACE_MS = 8000
# 4xx（除 401/403）= 大概率永久错误（如 400 项目已完结 / 404 已删除）：退避 60s 起、封顶 5min，避免反复打无效全量
CLIENT_ERROR_BACKOFF_MS = 60000
CLIENT_ERROR_MAX_BACKOFF_MS = 300000
# 429/5xx：服务端过载或临时故障，退避 60s 起（不沿用 2s 起步），避免失败重试放大
TRANSIENT_ERROR_BACKOFF_MS = 60000
# apply 失败（本地 DB 写入异常）：比网络错误退避更久（60s→…→10min）；同一快照连续失败达到阈值后停止自动重拉
APPLY_ERROR_BACKOFF_MS = 60000
APPLY_ERROR_MAX_BACKOFF_MS = 600000
MAX_APPLY_ATTEMPTS = 3
# task-76：在线项目已完结（status=1）后的低频复查间隔；期间不再拉 files/sources、不再上行
FINISHED_RECHECK_MS = 10 * 60 * 1000

# 旧库 add-only 迁移：CREATE TABLE IF NOT EXISTS 不会给已有表加列，启动时补齐
_PROBE_COLUMNS: dict[str, str] = {
    "probe_fingerprint": "TEXT NOT NULL DEFAULT ''",
    "probe_supported": "INTEGER NOT NULL DEFAULT 0",
    "last_probe_at": "INTEGER",
    "probe_count": "INTEGER NOT NULL DEFAULT 0",
    "probe_skips": "INTEGER NOT NULL DEFAULT 0",
    "full_pull_count": "INTEGER NOT NULL DEFAULT 0",
    "last_full_pull_at": "INTEGER",
    "requests_total": "INTEGER NOT NULL DEFAULT 0",
    "failed_full_count": "INTEGER NOT NULL DEFAULT 0",
    "last_apply_error": "TEXT",
    "finished": "INTEGER NOT NULL DEFAULT 0",
    "online_status": "INTEGER NOT NULL DEFAULT 0",
    "finished_at": "INTEGER",
}


def is_project_finished_error(exc: Any) -> bool:
    """服务端 400「项目已完结」是否是「线上项目已完结」的明确信号（task-76）。

    线上 `ProjectFinishedError` → 400；message 可能是「项目已完结」/「项目已结束」/带
    「项目已完成」。只认 400，避免把权限 403/网络错误当成完结。
    """
    if getattr(exc, "status_code", 0) != 400:
        return False
    body = getattr(exc, "body", None)
    message = ""
    if isinstance(body, dict):
        message = str(body.get("message") or "")
    if not message:
        message = str(exc)
    return any(token in message for token in ("项目已完结", "项目已结束", "项目已完成"))


class OnlineProjectFinished(RuntimeError):
    """内部信号：快照抓取时发现线上 project.status=1（已完结）→ 转信息态，不再拉 files/sources。"""


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return int(default)
    try:
        return int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return int(default)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return float(default)
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return float(default)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return bool(default)
    return str(raw).strip().lower() not in ("0", "false", "off", "no", "disable", "disabled")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _short_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _remote_ts_ms(value: Any) -> int | None:
    """线上时间字符串 → epoch ms（naive ISO 视为 UTC）。解析失败/缺省 → None。"""
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:  # noqa: BLE001
        return None


def _s(v: Any) -> str:
    return "" if v is None else str(v)


def _num(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _verts_json(v: Any) -> str:
    try:
        arr = v if isinstance(v, (list, tuple)) else json.loads(v or "[]")
    except (TypeError, ValueError):
        arr = []
    if not isinstance(arr, (list, tuple)):
        arr = []
    return json.dumps([_num(x) for x in arr], ensure_ascii=False)


def _verts_norm(raw: Any) -> list[float]:
    try:
        arr = raw if isinstance(raw, (list, tuple)) else json.loads(raw or "[]")
    except (TypeError, ValueError):
        arr = []
    if not isinstance(arr, (list, tuple)):
        return []
    return [_num(x) for x in arr]


def _target_lang(t: dict[str, Any]) -> str:
    lang = t.get("language")
    if isinstance(lang, dict):
        return str(lang.get("code") or "")
    return str(t.get("code") or "")


# 探测指纹字段：全部来自 `GET /v1/projects/<sid>`（1 个请求、~0.3-0.4s）。
# - edit_time：打框/原文/译文/校对/选定/增删源/文件上传删除/目标增删 都会更新 project.edit_time；
# - name/intro/status/source_language：项目设置（不更新 edit_time，但同一响应里，顺便覆盖）；
# - source_count/translated_source_count/checked_source_count/target_count：计数变化（如删除非选定译文）也可触发。
PROBE_FIELDS: tuple[str, ...] = (
    "edit_time", "name", "intro", "status", "source_language",
    "source_count", "translated_source_count", "checked_source_count", "target_count",
)


def _probe_fingerprint(proj: dict[str, Any]) -> str:
    """项目级轻量指纹（稳定 JSON → sha1[:16]）。空项目返回稳定值。"""
    src_lang = proj.get("source_language")
    if isinstance(src_lang, dict):
        src_lang = src_lang.get("code")
    payload: dict[str, Any] = {}
    for key in PROBE_FIELDS:
        if key == "source_language":
            payload[key] = _s(src_lang)
        elif key in ("source_count", "translated_source_count", "checked_source_count", "target_count"):
            try:
                payload[key] = int(proj.get(key) or 0)
            except (TypeError, ValueError):
                payload[key] = 0
        else:
            payload[key] = proj.get(key)
    return _short_hash(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str))


def _probe_supported(proj: dict[str, Any]) -> bool:
    """能否用 project 响应做变更探测：需要 edit_time 或任一计数（老服务端/测试 mock 可能只有 name/intro）。"""
    if not isinstance(proj, dict):
        return False
    if proj.get("edit_time"):
        return True
    return any(k in proj for k in ("source_count", "translated_source_count", "checked_source_count", "target_count"))


class PullSyncManager:
    """下行同步 daemon（轮询型，LWW）。"""

    def __init__(
        self,
        *,
        db: Database,
        data_dir: str,
        server: Any,
        transport: Any = None,
        interval_ms: int | None = None,
        active_interval_ms: int | None = None,
        full_ttl_ms: int | None = None,
        active_full_ttl_ms: int | None = None,
        big_files_threshold: int | None = None,
        big_multiplier: float | None = None,
        probe: bool | None = None,
        self_write_grace_ms: int | None = None,
        min_full_interval_ms: int | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        fetch: Callable[[str, str, dict[str, Any] | None, dict[str, Any] | None], Any] | None = None,
    ):
        self.db = db
        self.data_dir = str(data_dir)
        self.server = server
        self.transport = transport
        # interval_ms / active_interval_ms 自 2026-12-28 起语义 = **探测间隔**（旧调用方/测试仍可覆盖属性）
        self.interval_ms = int(interval_ms if interval_ms is not None else _env_int("MOEFLOW_PULL_PROBE_INTERVAL_MS", DEFAULT_INTERVAL_MS))
        self.active_interval_ms = int(active_interval_ms if active_interval_ms is not None else _env_int("MOEFLOW_PULL_ACTIVE_PROBE_INTERVAL_MS", ACTIVE_INTERVAL_MS))
        self.full_ttl_ms = int(full_ttl_ms if full_ttl_ms is not None else _env_int("MOEFLOW_PULL_FULL_TTL_MS", DEFAULT_FULL_TTL_MS))
        self.active_full_ttl_ms = int(active_full_ttl_ms if active_full_ttl_ms is not None else _env_int("MOEFLOW_PULL_ACTIVE_FULL_TTL_MS", ACTIVE_FULL_TTL_MS))
        self.big_files_threshold = int(big_files_threshold if big_files_threshold is not None else _env_int("MOEFLOW_PULL_BIG_FILES", BIG_PROJECT_FILES))
        self.big_multiplier = float(big_multiplier if big_multiplier is not None else _env_float("MOEFLOW_PULL_BIG_MULTIPLIER", BIG_PROJECT_MULTIPLIER))
        self.probe_enabled = bool(probe) if probe is not None else _env_bool("MOEFLOW_PULL_PROBE", True)
        self.self_write_grace_ms = int(self_write_grace_ms if self_write_grace_ms is not None else _env_int("MOEFLOW_PULL_SELF_WRITE_GRACE_MS", DEFAULT_SELF_WRITE_GRACE_MS))
        # 2026-12-30：自动全量最小间隔（探测到变化也合并；手动 probe=False / force 不受限）
        self.min_full_interval_ms = max(
            0,
            int(min_full_interval_ms if min_full_interval_ms is not None else _env_int("MOEFLOW_PULL_MIN_FULL_INTERVAL_MS", DEFAULT_MIN_FULL_INTERVAL_MS)),
        )
        # task-76：线上已完结后的低频复查间隔（默认 10 分钟；force 手动拉取会立即复查）
        self.finished_recheck_ms = int(
            _env_int("MOEFLOW_PULL_FINISHED_RECHECK_MS", FINISHED_RECHECK_MS)
        )
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        self._fetch = fetch  # 测试可注入：fetch(method, path, params, json) -> payload
        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._active: dict[str, int] = {}
        self._state: dict[str, str] = {}
        self._next_due: dict[str, int] = {}
        self._errors_backoff: dict[str, int] = {}
        self._pending_change: dict[str, int] = {}
        # apply 失败计数/失败快照指纹（in-memory；成功全量后清除；同一快照连续失败超过阈值停止自动重试）
        self._apply_failures: dict[str, int] = {}
        self._apply_failed_fp: dict[str, str] = {}
        # 同一项目同一时刻只允许一个 pull（daemon 与手动「立即拉取」并发去重）
        self._inflight: set[str] = set()
        with self.db.transaction() as conn:
            conn.executescript(TABLE_DDL)
            # 旧库（task-296/300 时建的 pull_sync_state 没有 probe 列）→ add-only 补列
            try:
                existing = {str(r[1]) for r in conn.execute("PRAGMA table_info(pull_sync_state)").fetchall()}
                for col, spec in _PROBE_COLUMNS.items():
                    if col not in existing:
                        conn.execute(f"ALTER TABLE pull_sync_state ADD COLUMN {col} {spec}")
            except Exception:  # noqa: BLE001 - 迁移失败不阻塞启动；pull 读取时会按缺省处理
                logger.exception("pull_sync_state probe 列迁移失败")
            # task-76：旧库已记录「400 / 项目已完结」错误 → 升级为已完结信息态（不再显示成同步失败）
            try:
                conn.execute(
                    "UPDATE pull_sync_state SET finished = 1, online_status = 1, "
                    "finished_at = COALESCE(finished_at, last_pull_at), last_error = NULL "
                    "WHERE COALESCE(finished, 0) = 0 AND ("
                    "last_error LIKE '%项目已完结%' OR last_error LIKE '%项目已结束%' OR last_error LIKE '%项目已完成%')"
                )
            except Exception:  # noqa: BLE001
                logger.exception("pull_sync_state 旧错误迁移为已完结失败")

    # ---------------- lifecycle ----------------
    def now(self) -> int:
        return int(float(self._clock()) * 1000)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="moeflow-pull-sync", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_evt.set()
        self._wake_evt.set()
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)

    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            try:
                self.poll_due()
            except Exception:  # noqa: BLE001 - daemon 永不炸
                logger.exception("pull sync loop error")
            wait_s = self._loop_wait_s()
            self._wake_evt.wait(wait_s)
            self._wake_evt.clear()

    def _loop_wait_s(self) -> float:
        """等到最近的 next_due（或最多 5s/最短探测间隔），避免 TTL/探测到期被粗粒度 sleep 拖延。"""
        now = self.now()
        try:
            due = [int(v) for v in self._next_due.values() if v is not None]
        except Exception:  # noqa: BLE001
            due = []
        if due:
            delta = min(due) - now
            return max(0.05, min(5.0, delta / 1000.0))
        return max(0.05, min(5.0, min(self.interval_ms, self.active_interval_ms) / 1000.0))

    # ---------------- HTTP client helper ----------------
    def _client(self) -> ServerClient:
        return ServerClient(self.server, transport=self.transport)

    def _default_fetch(method: str, path: str, params: dict[str, Any] | None = None, json_body: dict[str, Any] | None = None) -> Any:
        raise RuntimeError("no fetch")  # pragma: no cover

    def _http(self, client: ServerClient, method: str, path: str, *, params: dict[str, Any] | None = None, json_body: dict[str, Any] | None = None) -> Any:
        if self._fetch is not None:
            return self._fetch(method, path, params, json_body)
        return client._request(method, path, params=params, json=json_body)  # noqa: SLF001 - ServerClient 内部请求封装

    # ---------------- binding ----------------
    def is_bound(self, pid: str) -> tuple[bool, str | None, dict[str, Any]]:
        """绑定判定（只读本地）：
        - mirrored + sid 非空 + journal 未被回滚/项目不匹配 → 已绑定且参与自动同步（上传后/打开线上项目的镜像自动绑定）。
        - 2026-12-27 用户：「转为本地的默认不开同步。但是也要那个绑定」→ 转换出的 local_only 项目（origin_online_pid 非空）
          也算**已绑定**（bound=True，关联来源线上项目），但默认 sync_enabled=False（不拉不推）；只有用户开启 sync_enabled=1
          才真正参与下行拉取（effective sid = origin_online_pid）。
        """
        project = self.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
        if project is None:
            return False, None, {}
        project = dict(project)
        mode = str(project.get("mode") or "")
        origin = str(project.get("origin_online_pid") or "") or None
        if mode == "local_only" and origin:
            enabled = bool(project.get("sync_enabled"))
            return True, origin, {
                "project": project, "targets": {}, "kind": "converted", "sync_enabled": enabled,
                "origin_online_pid": origin, "enabled": enabled,
            }
        sid = str(project["sid"]) if project.get("sid") else None
        journal = JournalStore(self.data_dir).load(pid)
        server_block = (journal or {}).get("server") or {}
        journal_state = (journal or {}).get("state")
        server_pid = server_block.get("project_id")
        bound = bool(sid) and mode == "mirrored" and (
            not journal_state or (journal_state not in ("rolled_back",) and (not server_pid or server_pid == sid))
        )
        targets = server_block.get("target_ids") if isinstance(server_block.get("target_ids"), dict) else {}
        return bound, sid, {
            "project": project, "targets": {str(k): str(v) for k, v in targets.items()},
            "kind": "mirrored", "sync_enabled": bound, "has_journal": journal is not None,
        }

    def _is_readonly_online_mirror(
        self, pid: str, project: dict[str, Any] | None = None, *, has_journal: bool | None = None,
    ) -> bool:
        """只读在线镜像判定（不需要 journal 文件本身）：

        mode=mirrored + uploaded_local != 1 + 在 online_project_map 中 + 没有上传 journal。
        与 ``manual_sync._is_readonly_online_mirror`` 同口径（那里负责禁止上行，这里负责停止后台自动下行）。
        旧上传项目在 uploaded_local 回填前也已在 map 中，但有成功 journal → 不算只读镜像。
        """
        try:
            row = project if project is not None else self.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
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
            mapped = self.db.query_one("SELECT 1 AS x FROM online_project_map WHERE local_pid = ?", (pid,))
            if mapped is None:
                return False
            if has_journal is None:
                has_journal = JournalStore(self.data_dir).load(pid) is not None
            return not bool(has_journal)
        except Exception:  # noqa: BLE001 - 极旧库/映射表缺失按旧逻辑（不改变既有行为）
            return False

    def auto_pull_allowed(self, pid: str, project: dict[str, Any] | None = None) -> tuple[bool, str]:
        """daemon 是否可以对项目做自动探测/全量。返回 (allowed, reason)。

        - 只读在线镜像：仅当在线工作区打开（``POST /sync/active`` 心跳活跃）时允许；关闭后零后台请求。
        - 本地上传项目 / 有上传 journal 的 mirrored 项目：照常。
        - 转换项目：只有 sync_enabled=1 才允许（与 bound_projects 一致，双保险）。
        """
        try:
            row = project if project is not None else self.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
            if row is None:
                return False, "project_missing"
            row = dict(row)
            mode = str(row.get("mode") or "")
            if mode == "local_only" and row.get("origin_online_pid"):
                if bool(row.get("sync_enabled")):
                    return True, "converted_enabled"
                return False, "sync_disabled"
            if mode == "mirrored" and row.get("sid"):
                if self._is_readonly_online_mirror(pid, row):
                    if self._is_active(pid):
                        return True, "active_mirror"
                    return False, "mirror_inactive"
                return True, "bound"
            return False, "unbound"
        except Exception:  # noqa: BLE001
            return False, "error"

    def bound_projects(self) -> list[dict[str, Any]]:
        """绑定到线上的项目：mirrored+sid 或 转换项目且 sync_enabled=1。

        注意：这里仍是「绑定集合」（/sync/status 全量列表、手动 pull_all 用）；daemon 的自动轮询还会经
        ``auto_pull_allowed`` 过滤——只读在线镜像仅在活跃工作区（_is_active）时参与，关闭后不再后台全量。
        """
        rows = self.db.query_all("SELECT pid, sid, mode, name FROM project WHERE mode = 'mirrored' AND sid IS NOT NULL AND sid != ''")
        out = [dict(r) for r in rows]
        try:
            conv = self.db.query_all(
                "SELECT pid, sid, mode, name FROM project WHERE mode = 'local_only' AND origin_online_pid IS NOT NULL AND origin_online_pid != '' AND COALESCE(sync_enabled, 0) = 1"
            )
            out.extend(dict(r) for r in conv)
        except Exception:  # noqa: BLE001
            pass
        return out

    # ---------------- state / status ----------------
    def _ensure_row(self, pid: str) -> None:
        with self.db.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO pull_sync_state(pid) VALUES (?)", (pid,))

    def state(self, pid: str) -> dict[str, Any] | None:
        self._ensure_row(pid)
        row = self.db.query_one("SELECT * FROM pull_sync_state WHERE pid = ?", (pid,))
        return dict(row) if row is not None else None

    # ---------------- task-76：线上项目已完结（信息态，不是同步失败） ----------------
    def is_finished(self, pid: str) -> bool:
        """本地持久化的「线上项目已完结」标记（只读本地；不触网）。"""
        try:
            row = self.db.query_one(
                "SELECT COALESCE(finished, 0) AS f FROM pull_sync_state WHERE pid = ?", (pid,)
            )
        except Exception:  # noqa: BLE001
            return False
        return bool(row is not None and int(row["f"] or 0) == 1)

    def _mark_finished(self, pid: str, sid: str | None = None) -> None:
        """记录「线上项目已完结」：清掉旧同步错误、停止上行/排队任务；保留本地数据与绑定。"""
        now = self.now()
        with self.db.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO pull_sync_state(pid) VALUES (?)", (pid,))
            conn.execute(
                "UPDATE pull_sync_state SET finished = 1, online_status = 1, "
                "finished_at = COALESCE(finished_at, ?), last_pull_at = ?, last_error = NULL, "
                "probe_fingerprint = '', probe_supported = 0 WHERE pid = ?",
                (now, now, pid),
            )
            # 已完结项目不再上行：丢弃 manual outbox 的待推/失败项（保留 done 历史）
            try:
                conn.execute(
                    "UPDATE manual_sync_outbox SET state = 'discarded', updated_at = ?, last_error_json = ? "
                    "WHERE pid = ? AND state IN ('pending','inflight','needs_attention')",
                    (
                        now,
                        json.dumps({"code": "ONLINE_FINISHED", "message": "在线项目已完结。"}, ensure_ascii=False),
                        pid,
                    ),
                )
            except Exception:  # noqa: BLE001 - 表可能不存在
                pass
            # 在线项目自动化 outbox（按 online pid）：pending/failed/needs_attention 全部丢弃
            if sid:
                try:
                    conn.execute(
                        "UPDATE online_outbox SET state = 'discarded', updated_at = ?, last_error = ? "
                        "WHERE project_id = ? AND state IN ('pending','failed','needs_attention')",
                        (now, "online_finished", sid),
                    )
                except Exception:  # noqa: BLE001
                    pass
        with self._lock:
            self._pending_change.pop(pid, None)
            self._next_due[pid] = now + self.finished_recheck_ms
            self._errors_backoff.pop(pid, None)
        logger.info("online project finished pid=%s sid=%s（已停止该项目的拉取/上行，保留本地数据）", pid, sid)

    def _clear_finished(self, pid: str) -> None:
        """线上恢复为进行中（status≠1）→ 清除完结标记，恢复正常同步。"""
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE pull_sync_state SET finished = 0, online_status = 0, finished_at = NULL WHERE pid = ?",
                (pid,),
            )
        logger.info("online project resumed active pid=%s（清除已完结标记）", pid)

    def _finished_result(self, pid: str, *, requests: int = 0) -> dict[str, Any]:
        return {
            "ok": True,
            "pid": pid,
            "bound": True,
            "finished": True,
            "online_status": 1,
            "state": "finished",
            "skipped": True,
            "reason": "online_finished",
            "changed": False,
            "applied": 0,
            "conflicts": 0,
            "probes": False,
            "probe": False,
            "full_pull": False,
            "requests": requests,
            "message": "在线项目已完结。",
        }

    def mark_active(self, pid: str, active: bool = True) -> None:
        now = self.now()
        with self._lock:
            was_active = self._is_active(pid)
            if active:
                self._active[pid] = now
            else:
                self._active.pop(pid, None)
        if active:
            # 只读镜像从「关闭」→「工作区打开」：把下一次探测提前到活跃探测间隔内（通常 8s），
            # 让在线工作区重新打开后尽快恢复实时同步；每 5s 的心跳不会重复提前（仅状态切换时一次）。
            if not was_active:
                try:
                    if self._is_readonly_online_mirror(pid):
                        cap = now + self._probe_interval_for(True, self._is_big_project(self.state(pid) or {}))
                        with self._lock:
                            cur = self._next_due.get(pid)
                            if cur is None or cur > cap:
                                self._next_due[pid] = cap
                except Exception:  # noqa: BLE001 - 调度优化失败不影响正常心跳
                    logger.debug("mark_active mirror acceleration skipped pid=%s", pid, exc_info=True)
            self._wake_evt.set()

    def _is_active(self, pid: str) -> bool:
        ts = self._active.get(pid)
        if ts is None:
            return False
        if self.now() - ts > ACTIVE_TTL_MS:
            self._active.pop(pid, None)
            return False
        return True

    # ---------------- 降载节奏（探测间隔 / 周期兜底） ----------------
    def _is_big_project(self, row: dict[str, Any] | None) -> bool:
        """大项目判定：以上次成功全量快照的 files 数为准（未拉取过则按小项目）。"""
        try:
            counts = _safe_json((row or {}).get("counts_json"), {})
            return int(counts.get("files") or 0) > self.big_files_threshold
        except Exception:  # noqa: BLE001
            return False

    def _probe_interval_for(self, active: bool, big: bool) -> int:
        """有效探测间隔（ms）：非活跃大项目 ×big_multiplier；活跃探测保持原速（~8s 发现远端修改）。"""
        base = self.active_interval_ms if active else self.interval_ms
        if big and not active:
            base = int(base * max(1.0, self.big_multiplier))
        return max(20, int(base))

    def _full_ttl_for(self, active: bool, big: bool) -> int:
        """有效全量兜底 TTL（ms）：大项目 活跃/非活跃 都 ×big_multiplier。"""
        base = self.active_full_ttl_ms if active else self.full_ttl_ms
        if big:
            base = int(base * max(1.0, self.big_multiplier))
        return max(100, int(base))

    def _next_due_at(self, pid: str, now: int | None = None) -> int:
        """下一次该唤醒的时间 = min(下次探测, 全量兜底到期)。"""
        now = self.now() if now is None else int(now)
        row = self.state(pid) or {}
        active = self._is_active(pid)
        big = self._is_big_project(row)
        due = now + self._probe_interval_for(active, big)
        last_full = int(row.get("last_full_pull_at") or 0)
        if last_full > 0:
            due = min(due, last_full + self._full_ttl_for(active, big))
        else:
            due = now  # 从未全量过 → 尽快（下一轮直接全量）
        return max(now, due)

    def _last_self_write_at(self, pid: str, sid: str | None) -> int:
        """本项目最近一次「本地自己上行」的时间（ms，0=没有/读不到）。

        数据源（只读，表可能不存在 → 忽略）：
        - `manual_sync_outbox`（本地镜像项目人工修改即时上行）：state in done/pending/inflight 的 sent_at / updated_at；
        - `online_outbox`（在线镜像自动化产物 outbox，project_id=线上项目 id）：同上；
        - `online_manual_write`（在线工作区经 `/api` 直接手工写线上成功后由 proxy 记录，
          online_pid=线上项目 id；sid 即该 id）：last_write_at。
        用途：探测发现 project.edit_time 变化时，若上次上行就在几秒内，很可能是自己的回声 → 暂缓全量（见 self_write_grace_ms）。
        """
        latest = 0
        try:
            tables = {str(r["name"]) for r in self.db.query_all("SELECT name FROM sqlite_master WHERE type = 'table'")}
        except Exception:  # noqa: BLE001
            tables = set()
        if "manual_sync_outbox" in tables:
            try:
                r = self.db.query_one(
                    "SELECT MAX(COALESCE(sent_at, updated_at)) AS t FROM manual_sync_outbox WHERE pid = ? AND state IN ('done','pending','inflight')",
                    (pid,),
                )
                if r is not None and r["t"] is not None:
                    latest = max(latest, int(r["t"]))
            except Exception:  # noqa: BLE001
                pass
        if sid and "online_outbox" in tables:
            try:
                r = self.db.query_one(
                    "SELECT MAX(COALESCE(sent_at, updated_at)) AS t FROM online_outbox WHERE project_id = ? AND state IN ('done','pending','inflight')",
                    (sid,),
                )
                if r is not None and r["t"] is not None:
                    latest = max(latest, int(r["t"]))
            except Exception:  # noqa: BLE001
                pass
        if sid and "online_manual_write" in tables:
            try:
                r = self.db.query_one(
                    "SELECT MAX(last_write_at) AS t FROM online_manual_write WHERE online_pid = ?",
                    (sid,),
                )
                if r is not None and r["t"] is not None:
                    latest = max(latest, int(r["t"]))
            except Exception:  # noqa: BLE001
                pass
        return latest

    def status(self, pid: str | None = None) -> dict[str, Any]:
        """聚合状态：下行 pull + 上行 manual_sync（若 app 注入 manager 由 API 层合并；这里只返回下行）。"""
        if pid is None:
            return {"projects": [self.status(p["pid"]) for p in self.bound_projects()]}
        row = self.state(pid) or {}
        bound, sid, _info = self.is_bound(pid)
        counts = _safe_json(row.get("counts_json"), {})
        stats = _safe_json(row.get("stats_json"), {})
        active = pid in self._state and self._state.get(pid) in ("pulling", "applying")
        active_now = self._is_active(pid)
        big = self._is_big_project(row)
        interval = self._probe_interval_for(active_now, big)
        full_ttl = self._full_ttl_for(active_now, big)
        now = self.now()
        last_full = int(row.get("last_full_pull_at") or 0)
        full_due_at = (last_full + full_ttl) if last_full else now
        full_pull_due_in = max(0, full_due_at - now)
        full_pull_due = (not last_full) or full_pull_due_in <= 0
        next_due = self._next_due.get(pid)
        next_probe_in = max(0, int(next_due) - now) if next_due is not None else None
        finished = bool(
            int(row.get("finished") or 0) == 1 or int(row.get("online_status") or 0) == 1
        )
        # task-76：已完结 = 信息态；旧库遗留的「400 项目已完结」错误不再当同步失败显示
        last_error = None if finished else (row.get("last_error") or None)
        last_success = row.get("last_success_at")
        _info = _info or {}
        sync_enabled_flag = bool(_info.get("sync_enabled", True)) if bound else False
        project_row = _info.get("project") if isinstance(_info.get("project"), dict) else None
        readonly_mirror = bool(bound and self._is_readonly_online_mirror(pid, project_row, has_journal=_info.get("has_journal")))
        # 与 auto_pull_allowed 同口径，但复用已读到的绑定/活跃状态，避免 700ms 状态轮询重复读 journal/map
        if not bound:
            auto_allowed, auto_reason = False, "unbound"
        elif readonly_mirror:
            auto_allowed, auto_reason = (True, "active_mirror") if active_now else (False, "mirror_inactive")
        elif _info.get("kind") == "converted":
            auto_allowed, auto_reason = (True, "converted_enabled") if sync_enabled_flag else (False, "sync_disabled")
        else:
            auto_allowed, auto_reason = True, "bound"
        if not bound:
            state = "unbound"
        elif finished:
            state = "finished"
        elif not sync_enabled_flag:
            state = "disabled"
        elif active:
            state = "syncing"
        elif last_error:
            state = "error"
        elif last_success:
            state = "synced"
        else:
            state = "idle"
        return {
            "pid": pid,
            "server_project_id": sid,
            "bound": bound,
            "finished": finished,
            "online_status": 1 if finished else int(row.get("online_status") or 0),
            "finished_at": row.get("finished_at"),
            "finished_message": "在线项目已完结。" if finished else None,
            "sync_enabled": sync_enabled_flag,
            "binding_kind": _info.get("kind"),
            "origin_online_pid": _info.get("origin_online_pid"),
            "readonly_mirror": readonly_mirror,
            "auto_pull_enabled": bool(auto_allowed),
            "auto_pull_reason": auto_reason,
            "state": state,
            "syncing": state == "syncing",
            "active": active_now,
            "interval_ms": interval,
            "probe_interval_ms": interval,
            "active_probe_interval_ms": self._probe_interval_for(True, big),
            "inactive_probe_interval_ms": self._probe_interval_for(False, big),
            "full_ttl_ms": full_ttl,
            "min_full_interval_ms": self.min_full_interval_ms,
            "big_project": big,
            "probe_enabled": self.probe_enabled,
            "probe_supported": bool(int(row.get("probe_supported") or 0)),
            "probe_fingerprint": row.get("probe_fingerprint") or "",
            "last_probe_at": row.get("last_probe_at"),
            "last_full_pull_at": last_full or None,
            "probe_count": int(row.get("probe_count") or 0),
            "probe_skips": int(row.get("probe_skips") or 0),
            "full_pull_count": int(row.get("full_pull_count") or 0),
            "requests_total": int(row.get("requests_total") or 0),
            "failed_full_count": int(row.get("failed_full_count") or 0),
            "last_apply_error": row.get("last_apply_error") or None,
            "apply_failures": int(self._apply_failures.get(pid, 0)),
            "apply_retry_blocked": int(self._apply_failures.get(pid, 0)) >= MAX_APPLY_ATTEMPTS,
            "inflight": pid in self._inflight,
            "next_probe_in": next_probe_in,
            "full_pull_due": full_pull_due,
            "full_pull_due_in": full_pull_due_in,
            "pending_change": pid in self._pending_change,
            "self_write_grace_ms": self.self_write_grace_ms,
            "version": int(row.get("version") or 0),
            "pull_count": int(row.get("pull_count") or 0),
            "applied_total": int(row.get("applied_total") or 0),
            "lww_conflicts": int(row.get("lww_conflicts") or 0),
            "last_pull_at": row.get("last_pull_at"),
            "last_success_at": last_success,
            "last_error": last_error,
            "remote_cursor": row.get("remote_version") or "",
            "counts": counts,
            "stats": stats,
            "running": self.running(),
        }

    # ---------------- pull & apply ----------------
    def _get_json(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        counter: list[int] | None = None,
    ) -> Any:
        """单次线上请求；self._fetch 注入时直接调用（测试 mock），否则新建独立 ServerClient（线程安全并发）。
        counter：本次 pull 的请求计数（含失败请求），用于 stats / requests_total。"""
        try:
            if self._fetch is not None:
                return self._fetch(method, path, params, None)
            client = self._client()
            try:
                return client._request(method, path, params=params)  # noqa: SLF001
            finally:
                client.close()
        finally:
            if counter is not None:
                counter[0] += 1

    def _fetch_snapshot(
        self,
        client: ServerClient,
        sid: str,
        targets: list[dict[str, Any]],
        counter: list[int] | None = None,
        project: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """并发抓取线上快照（服务端每请求 ~2s 延迟，串行 203 文件会到 7 分钟 → 12 线程并发压缩到 ~40s）。
        先取 project/targets/chapters/files（并发），再并发取每文件 sources（每 target）与每 target typeset-fonts。"""
        from concurrent.futures import ThreadPoolExecutor

        _ = client
        workers = 12
        req_before = counter[0] if counter is not None else 0
        if project is None:
            proj = self._get_json("GET", f"/v1/projects/{sid}", None, counter)
            if isinstance(proj, dict) and int(proj.get("status") or 0) == 1:
                raise OnlineProjectFinished(sid)
        else:
            proj = project
        if not isinstance(proj, dict):
            proj = {}
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pull-fetch") as ex:
            f_chap = ex.submit(self._get_json, "GET", f"/v1/projects/{sid}/chapters", None, counter)
            f_files = ex.submit(self._get_json, "GET", f"/v1/projects/{sid}/files", {"page": 1, "limit": FILES_PAGE_SIZE}, counter)
            ch = f_chap.result()
            batch = f_files.result()
            chapters = ch.get("data") if isinstance(ch, dict) else ch
            chapters = chapters if isinstance(chapters, list) else []
            files: list[dict[str, Any]] = []
            seen_fids: set[str] = set()
            page = 1
            while isinstance(batch, list) and batch:
                new_count = 0
                for f in batch:
                    if not isinstance(f, dict):
                        continue
                    ofid = str(f.get("id") or "")
                    if ofid and ofid in seen_fids:
                        continue
                    if ofid:
                        seen_fids.add(ofid)
                    files.append(f)
                    new_count += 1
                # 短页 / 服务端忽略 page（重复同一页，没有新 id）/ 页上限 → 结束
                if len(batch) < FILES_PAGE_SIZE or new_count == 0 or page >= FILES_MAX_PAGES:
                    break
                page += 1
                batch = self._get_json("GET", f"/v1/projects/{sid}/files", {"page": page, "limit": FILES_PAGE_SIZE}, counter)
            target_ids = [str(t.get("id") or "") for t in targets if t.get("id")]
            # 每文件 × 每 target 一个 sources 请求任务
            src_futures: dict[tuple[str, str | None], Any] = {}
            for f in files:
                ofid = str(f.get("id") or "")
                if not ofid:
                    continue
                for tid in (target_ids or [None]):
                    params = {"paging": "false"}
                    if tid:
                        params["target_id"] = tid
                    src_futures[(ofid, tid)] = ex.submit(self._get_json, "GET", f"/v1/files/{ofid}/sources", params, counter)
            tf_futures: dict[str, Any] = {}
            for tid in target_ids:
                tf_futures[tid] = ex.submit(self._get_json, "GET", f"/v1/projects/{sid}/typeset-fonts", {"target_id": tid}, counter)
            # 汇总 sources（保持文件/来源顺序）
            sources_by_file: dict[str, list[dict[str, Any]]] = {}
            for f in files:
                ofid = str(f.get("id") or "")
                if not ofid:
                    continue
                merged: dict[str, dict[str, Any]] = {}
                order: list[str] = []
                for tid in (target_ids or [None]):
                    fut = src_futures.get((ofid, tid))
                    if fut is None:
                        continue
                    try:
                        srcs = fut.result()
                    except ServerError:
                        raise
                    if not isinstance(srcs, list):
                        continue
                    for s in srcs:
                        if not isinstance(s, dict) or not s.get("id"):
                            continue
                        osid = str(s["id"])
                        if osid not in merged:
                            merged[osid] = {**s, "_my_by_target": {}}
                            order.append(osid)
                        merged[osid]["_my_by_target"][tid or ""] = s.get("my_translation")
                sources_by_file[ofid] = [merged[i] for i in order]
            typeset: dict[str, list[dict[str, Any]]] = {}
            for tid, fut in tf_futures.items():
                try:
                    tf = fut.result()
                except ServerError as exc:
                    if getattr(exc, "status_code", 0) in (401, 403):
                        raise
                    tf = {}
                items = tf.get("items") if isinstance(tf, dict) else tf
                typeset[tid] = [x for x in (items or []) if isinstance(x, dict)]
        requests = (counter[0] - req_before) if counter is not None else None
        return {"project": proj, "targets": targets, "chapters": chapters, "files": files, "sources_by_file": sources_by_file, "typeset": typeset, "requests": requests}

    def _normalize_remote(self, snap: dict[str, Any]) -> dict[str, Any]:
        """将线上快照标准化（把 sources 的 my_translation 按 target_id → lang 落到每个 source 的 translations_by_lang）。"""
        targets = snap["targets"]
        tid_to_lang = {str(t.get("id") or ""): _target_lang(t) for t in targets if t.get("id")}
        norm_files: list[dict[str, Any]] = []
        for f in snap["files"]:
            ofid = str(f.get("id") or "")
            norm_files.append({"id": ofid, "name": str(f.get("name") or ofid), "type": int(f.get("type") or 2), "url": f.get("url"), "page_rank": f.get("page_rank")})
        sources: list[dict[str, Any]] = []
        for f in norm_files:
            for s in snap["sources_by_file"].get(f["id"], []):
                osid = str(s.get("id"))
                by_lang: dict[str, Any] = {}
                for tid, tr in (s.get("_my_by_target") or {}).items():
                    lang = tid_to_lang.get(str(tid), "")
                    if lang and isinstance(tr, dict):
                        by_lang[lang] = {"content": _s(tr.get("content")), "proofread_content": _s(tr.get("proofread_content")), "selected": 1 if tr.get("selected") else 0, "edit_time": tr.get("edit_time") or tr.get("update_time") or None, "online_tid": _s(tr.get("id"))}
                norm_sources_row = {
                    "id": osid, "file_id": f["id"], "content": _s(s.get("content")), "x": _num(s.get("x")), "y": _num(s.get("y")),
                    "vertices": _verts_norm(s.get("vertices")), "position_type": int(s.get("position_type") or 1), "machine": 1 if s.get("machine") else 0,
                    "my_translations": by_lang,
                }
                sources.append(norm_sources_row)
        typeset: dict[str, list[dict[str, Any]]] = {}
        for tid, items in snap["typeset"].items():
            lang = tid_to_lang.get(str(tid), "")
            if not lang:
                continue
            typeset[lang] = [dict(x) for x in items]
        return {
            "project": {"name": _s(snap["project"].get("name")), "intro": _s(snap["project"].get("intro")),
                        "source_language": (_s((snap["project"].get("source_language") or {}).get("code") if isinstance(snap["project"].get("source_language"), dict) else snap["project"].get("source_language")) or "ja")},
            "targets": [{"id": str(t.get("id") or ""), "code": _target_lang(t)} for t in targets if _target_lang(t)],
            "chapters": [{"id": str(c.get("id") or ""), "seq": int(c.get("seq") or 0), "custom_name": _s(c.get("custom_name")), "start_file_id": _sid_of(c.get("start_file"))} for c in snap["chapters"]],
            "files": norm_files, "sources": sources, "typeset": typeset,
        }

    def _snapshot_hash(self, norm: dict[str, Any]) -> str:
        canonical = json.dumps(norm, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return _short_hash(canonical)

    def _apply_snapshot_unlocked(self, pid: str, norm: dict[str, Any]) -> dict[str, Any]:
        """把线上标准快照应用到本地（LWW：线上为最新）。返回变更统计（applied/changed/conflicts/...）。"""
        stats: dict[str, int] = {"changed": 0, "applied": 0, "conflicts": 0, "sources_updated": 0, "translations_updated": 0, "translations_inserted": 0, "sources_inserted": 0, "files_updated": 0, "project_updated": 0, "typeset_updated": 0, "typeset_inserted": 0}
        ts = now_ms()
        db = self.db
        # 本地映射（mirrored 项目的本地 ID ↔ 线上 ID）：由 task-291 上传时写 file.sid/source.sid/translation.sid
        # files: 线上 fid ↔ 本地 file.fid（sid=online fid）
        local_files = {str(r["sid"]): dict(r) for r in db.query_all("SELECT fid, sid, name, page_rank FROM file WHERE pid = ? AND sid IS NOT NULL", (pid,))}
        # 2026-12-27：转换出的本地项目 sid 全为 NULL（靠 online_*_map 映射）→ 用映射表补齐 online id → 本地行
        try:
            for r in db.query_all("SELECT f.fid, f.sid, f.name, f.page_rank, m.online_fid AS ofid FROM file f JOIN online_file_map m ON m.local_fid = f.fid WHERE f.pid = ?", (pid,)):
                local_files.setdefault(str(r["ofid"]), {"fid": r["fid"], "sid": r["sid"], "name": r["name"], "page_rank": r["page_rank"]})
        except Exception:  # noqa: BLE001
            pass
        # task-302：转换副本的 owner 映射（online_conv_*_map，仅 owner_pid=本项目）；与镜像/上传映射可并存
        try:
            for r in db.query_all("SELECT f.fid, f.sid, f.name, f.page_rank, m.online_fid AS ofid FROM file f JOIN online_conv_file_map m ON m.local_fid = f.fid AND m.owner_pid = ? WHERE f.pid = ?", (pid, pid)):
                local_files.setdefault(str(r["ofid"]), {"fid": r["fid"], "sid": r["sid"], "name": r["name"], "page_rank": r["page_rank"]})
        except Exception:  # noqa: BLE001
            pass
        # 项目基础信息
        proj = db.query_one("SELECT pid, name, intro, source_language FROM project WHERE pid = ?", (pid,))
        if proj is not None:
            rp = norm["project"]
            if rp["name"] and (proj["name"] != rp["name"] or (proj["intro"] or "") != rp["intro"]):
                with db.transaction() as conn:
                    # 不以 dirty/updated_at 影响 manual_sync（防回声）：只更新 name/intro
                    conn.execute("UPDATE project SET name = ?, intro = ? WHERE pid = ?", (rp["name"], rp["intro"], pid))
                stats["project_updated"] += 1
        for rf in norm["files"]:
            lf = local_files.get(rf["id"])
            if lf is None:
                continue
            if lf["name"] != rf["name"] or int(lf.get("page_rank") or 0) != int(rf["page_rank"] or 0):
                # page_rank 在本地视图由 order 决定? 本地 file.page_rank 可能为空；仅更新 name（不改排序，避免与服务端 rank 定义差异）
                if lf["name"] != rf["name"]:
                    with db.transaction() as conn:
                        conn.execute("UPDATE file SET name = ?, updated_at = ? WHERE fid = ?", (rf["name"], ts, lf["fid"]))
                    stats["files_updated"] += 1
        # 本地 sources（按 sid=online sid）
        local_srcs = {str(r["sid"]): dict(r) for r in db.query_all("SELECT s.slid, s.sid, s.fid, s.content, s.x, s.y, s.vertices_json, s.position_type, s.dirty, s.rank FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ? AND s.sid IS NOT NULL", (pid,))}
        try:
            for r in db.query_all("SELECT s.slid, s.sid, s.fid, s.content, s.x, s.y, s.vertices_json, s.position_type, s.dirty, s.rank, m.online_sid AS osid FROM source s JOIN file f ON f.fid = s.fid JOIN online_source_map m ON m.local_slid = s.slid WHERE f.pid = ?", (pid,)):
                local_srcs.setdefault(str(r["osid"]), {k: r[k] for k in ("slid", "sid", "fid", "content", "x", "y", "vertices_json", "position_type", "dirty", "rank")})
        except Exception:  # noqa: BLE001
            pass
        try:
            for r in db.query_all("SELECT s.slid, s.sid, s.fid, s.content, s.x, s.y, s.vertices_json, s.position_type, s.dirty, s.rank, m.online_sid AS osid FROM source s JOIN file f ON f.fid = s.fid JOIN online_conv_source_map m ON m.local_slid = s.slid AND m.owner_pid = ? WHERE f.pid = ?", (pid, pid)):
                local_srcs.setdefault(str(r["osid"]), {k: r[k] for k in ("slid", "sid", "fid", "content", "x", "y", "vertices_json", "position_type", "dirty", "rank")})
        except Exception:  # noqa: BLE001
            pass
        # 合并结果：changes 记录
        changes: list[dict[str, Any]] = []
        for rs in norm["sources"]:
            osid = rs["id"]
            ls = local_srcs.get(osid)
            if ls is None:
                # 线上新增 source：本地无对应（可能是网页端新增）→ 在本地对应 file 下创建（sid=osid）
                lf = local_files.get(rs["file_id"])
                if lf is None:
                    continue
                new_slid = new_id(PREFIX_SOURCE)
                mx = db.query_one("SELECT COALESCE(MAX(rank), -1) AS m FROM source WHERE fid = ?", (lf["fid"],))
                new_rank = int(mx["m"] if mx is not None else -1) + 1
                with db.transaction() as conn:
                    conn.execute(
                        "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'local', 0, ?, 0)",
                        (new_slid, osid, lf["fid"], new_rank, rs["content"], rs["x"], rs["y"], json.dumps(rs["vertices"], ensure_ascii=False), rs["position_type"], rs["machine"], ts),
                    )
                stats["sources_inserted"] += 1
                stats["applied"] += 1
                stats["changed"] += 1
                local_srcs[osid] = {"slid": new_slid, "sid": osid, "fid": lf["fid"], "content": rs["content"], "x": rs["x"], "y": rs["y"], "vertices_json": json.dumps(rs["vertices"], ensure_ascii=False), "position_type": rs["position_type"], "dirty": 0, "rank": new_rank}
                changes.append({"kind": "source_inserted", "file_id": lf["fid"], "source_id": new_slid})
                ls = local_srcs[osid]
            else:
                lv = _verts_norm(ls.get("vertices_json"))
                if (ls.get("content") or "") != rs["content"] or _num(ls.get("x")) != rs["x"] or _num(ls.get("y")) != rs["y"] or lv != rs["vertices"] or int(ls.get("position_type") or 1) != rs["position_type"]:
                    conflict = bool(int(ls.get("dirty") or 0))
                    # 2026-12-27 时间先后覆盖：本地有未上推改动（dirty）且线上 source 无可靠更晚时间 → 保留本地（本地后写），不让线上旧值冲掉
                    if conflict:
                        stats["protected"] = int(stats.get("protected") or 0) + 1
                        changes.append({"kind": "local_newer_skipped", "source_id": ls["slid"]})
                    else:
                        with db.transaction() as conn:
                            conn.execute(
                                "UPDATE source SET content = ?, x = ?, y = ?, vertices_json = ?, position_type = ?, updated_at = ?, dirty = 0 WHERE slid = ?",
                                (rs["content"], rs["x"], rs["y"], json.dumps(rs["vertices"], ensure_ascii=False), rs["position_type"], ts, ls["slid"]),
                            )
                        stats["sources_updated"] += 1
                        stats["applied"] += 1
                        stats["changed"] += 1
                        ls.update({"content": rs["content"], "x": rs["x"], "y": rs["y"], "vertices_json": json.dumps(rs["vertices"], ensure_ascii=False), "position_type": rs["position_type"], "dirty": 0})
                        changes.append({"kind": "source_updated", "source_id": ls["slid"]})
            # my translations per target lang
            for lang, rtr in (rs.get("my_translations") or {}).items():
                row = db.query_one("SELECT tlid, sid, content, proofread_content, selected, dirty, updated_at FROM translation WHERE slid = ? AND target_language = ?", (ls["slid"], lang))
                if row is None:
                    if not rtr["online_tid"]:
                        continue
                    new_tlid = new_id(PREFIX_TRANSLATION)
                    with db.transaction() as conn:
                        conn.execute(
                            "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                            (new_tlid, rtr["online_tid"] or None, ls["slid"], lang, rtr["content"], rtr["proofread_content"], int(rtr["selected"]), ts),
                        )
                    stats["translations_inserted"] += 1
                    stats["applied"] += 1
                    stats["changed"] += 1
                    changes.append({"kind": "translation_inserted", "source_id": ls["slid"], "target_language": lang})
                else:
                    if (row["content"] or "") != rtr["content"] or (row["proofread_content"] or "") != rtr["proofread_content"] or int(row["selected"] or 0) != int(rtr["selected"]):
                        conflict = bool(int(row["dirty"] or 0))
                        if conflict:
                            rts = _remote_ts_ms(rtr.get("edit_time"))
                            lts = int(row["updated_at"] or 0)
                            # 时间先后：本地更新晚于/等于线上 → 保留本地；线上更晚 → 用线上覆盖并计 conflict
                            if rts is None or rts <= lts:
                                stats["protected"] = int(stats.get("protected") or 0) + 1
                                changes.append({"kind": "translation_local_newer_skipped", "translation_id": row["tlid"], "target_language": lang})
                                continue
                        with db.transaction() as conn:
                            conn.execute(
                                "UPDATE translation SET content = ?, proofread_content = ?, selected = ?, updated_at = ?, dirty = 0 WHERE tlid = ?",
                                (rtr["content"], rtr["proofread_content"], int(rtr["selected"]), ts, row["tlid"]),
                            )
                        stats["translations_updated"] += 1
                        stats["applied"] += 1
                        stats["changed"] += 1
                        if conflict:
                            stats["conflicts"] += 1
                        changes.append({"kind": "translation_updated", "source_id": ls["slid"], "target_language": lang, "translation_id": row["tlid"]})
        # typeset fonts per lang
        for lang, items in norm["typeset"].items():
            by_source: dict[str, dict[str, Any]] = {}
            for it in items:
                sid = str(it.get("source_id") or "")
                if sid:
                    by_source[sid] = it
            # 2026-12-30 P0：本地 typeset 行以 **本地 slid** 为键（不再用 source.sid）。
            # 只读镜像 / 转换副本的 source.sid 为 NULL，映射在 online_source_map / online_conv_source_map，
            # 旧代码只认 s.sid → 已有行被判为不存在 → INSERT 撞 UNIQUE(slid, target_language) → 全量永久失败。
            # 整段 typeset 应用放在一个写事务里：查询与写入之间不会被本地字体识别/手工设置插入的行打断；
            # INSERT 仍带 ON CONFLICT(slid, target_language) DO UPDATE ... WHERE dirty=0 兜底旧数据/并发。
            mapped_local_slids = {str(ls["slid"]) for ls in local_srcs.values() if ls.get("slid")}
            with db.transaction() as conn:
                local_tf_rows = conn.execute(
                    "SELECT tf.tlfid, tf.slid, tf.original_text, tf.original_family_key, tf.original_dsig, tf.original_auto, tf.weight, tf.replacement_family_key, tf.replacement_dsig, tf.replacement_weight, tf.replacement_manual, tf.dirty FROM typeset_font tf JOIN source s ON s.slid = tf.slid JOIN file f ON f.fid = s.fid WHERE f.pid = ? AND tf.target_language = ?",
                    (pid, lang),
                ).fetchall()
                local_by_slid = {str(r["slid"]): dict(r) for r in local_tf_rows}
                remote_local_slids: set[str] = set()
                for osid, it in by_source.items():
                    ls = local_srcs.get(osid)
                    if ls is None:
                        continue
                    slid = str(ls["slid"])
                    remote_local_slids.add(slid)
                    local = local_by_slid.get(slid)
                    fields = (
                        _s(it.get("original_text")), it.get("original_family_key"), it.get("original_dsig"), 1 if it.get("original_auto") else 0,
                        _s(it.get("weight") or "R"), it.get("replacement_family_key"), it.get("replacement_dsig"), it.get("replacement_weight"), 1 if it.get("replacement_manual") else 0,
                    )
                    if local is None:
                        if not fields[1] and not fields[2] and not fields[5] and not fields[6] and not fields[8]:
                            continue
                        new_tlfid = new_id(PREFIX_TYPESET_FONT)
                        cur = conn.execute(
                            "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_dsig, original_auto, weight, replacement_family_key, replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0) "
                            "ON CONFLICT(slid, target_language) DO UPDATE SET original_text = excluded.original_text, original_family_key = excluded.original_family_key, original_dsig = excluded.original_dsig, original_auto = excluded.original_auto, weight = excluded.weight, replacement_family_key = excluded.replacement_family_key, replacement_dsig = excluded.replacement_dsig, replacement_weight = excluded.replacement_weight, replacement_manual = excluded.replacement_manual, updated_at = excluded.updated_at, dirty = 0 WHERE typeset_font.dirty = 0",
                            (new_tlfid, pid, slid, lang, *fields, ts),
                        )
                        if int(cur.rowcount or 0) <= 0:
                            # 兜底：同 (slid, lang) 已有 dirty 行（并发/旧数据未被索引命中）→ 保护本地，不中断整次 pull
                            stats["protected"] = int(stats.get("protected") or 0) + 1
                            continue
                        row_now = conn.execute(
                            "SELECT tlfid FROM typeset_font WHERE slid = ? AND target_language = ?", (slid, lang)
                        ).fetchone()
                        if row_now is not None and str(row_now["tlfid"]) == new_tlfid:
                            stats["typeset_inserted"] += 1
                            changes.append({"kind": "typeset_inserted", "source_id": slid, "target_language": lang})
                        else:
                            # UPSERT 兜底更新了已有行（旧数据/索引缺失）→ 计 updated
                            stats["typeset_updated"] += 1
                            changes.append({"kind": "typeset_updated", "source_id": slid, "target_language": lang})
                        stats["applied"] += 1
                        stats["changed"] += 1
                    else:
                        cur_fields = (_s(local.get("original_text")), local.get("original_family_key"), local.get("original_dsig"), 1 if local.get("original_auto") else 0, _s(local.get("weight") or "R"), local.get("replacement_family_key"), local.get("replacement_dsig"), local.get("replacement_weight"), 1 if local.get("replacement_manual") else 0)
                        if cur_fields != fields:
                            conflict = bool(int(local.get("dirty") or 0))
                            if conflict:
                                stats['protected'] = int(stats.get('protected') or 0) + 1
                                continue
                            conn.execute(
                                "UPDATE typeset_font SET original_text = ?, original_family_key = ?, original_dsig = ?, original_auto = ?, weight = ?, replacement_family_key = ?, replacement_dsig = ?, replacement_weight = ?, replacement_manual = ?, updated_at = ?, dirty = 0 WHERE tlfid = ?",
                                (*fields, ts, local["tlfid"]),
                            )
                            stats["typeset_updated"] += 1
                            stats["applied"] += 1
                            stats["changed"] += 1
                            if conflict:
                                stats["conflicts"] += 1
                            changes.append({"kind": "typeset_updated", "source_id": slid, "target_language": lang})
                # 线上删除了 typeset 行：仅删除「本地 source 映射到线上」且线上已无、本地非 dirty 的行；
                # 本地独有 source（未映射线上）的 typeset 行保留。
                for slid, local in local_by_slid.items():
                    if slid not in mapped_local_slids or slid in remote_local_slids:
                        continue
                    if int(local.get("dirty") or 0):
                        continue
                    conn.execute("DELETE FROM typeset_font WHERE tlfid = ?", (local["tlfid"],))
                    stats["applied"] += 1
                    stats["changed"] += 1
                    stats["typeset_updated"] += 1
                    changes.append({"kind": "typeset_deleted", "target_language": lang})
        # 线上删除了 source（本地有 sid 但线上无）：仅当本地 non-dirty；删除本地 source（级联译文/字体）
        remote_sids = {rs["id"] for rs in norm["sources"]}
        for osid, ls in local_srcs.items():
            if osid in remote_sids:
                continue
            if int(ls.get("dirty") or 0):
                continue
            with db.transaction() as conn:
                conn.execute("DELETE FROM source WHERE slid = ?", (ls["slid"],))
            stats["applied"] += 1
            stats["changed"] += 1
            stats["sources_updated"] += 1
            changes.append({"kind": "source_deleted", "source_id": ls["slid"]})
        stats["changes"] = changes[:200]
        return stats

    def apply_snapshot(self, pid: str, norm: dict[str, Any]) -> dict[str, Any]:
        """把线上快照应用到本地；与 online_bridge.refresh_mirror 串行化，避免两条写入通路
        对同一镜像文件/原文产生「先查再插」竞态（source.fid/rank 唯一约束、映射表冲突）。
        """
        from .online_bridge import mirror_write_lock  # noqa: PLC0415 - 延迟导入避免循环依赖

        with mirror_write_lock():
            return self._apply_snapshot_unlocked(pid, norm)

    def pull(self, pid: str, *, force: bool = False, probe: bool = True) -> dict[str, Any]:
        """同步拉取一个绑定项目（同步调用）；同一项目并发调用会去重（返回 skipped/in_progress）。

        2026-12-28 降载：
          - 默认 probe=True：先 1 个 `GET /v1/projects/<sid>` 探测指纹；没变且未到全量 TTL → **不拉全量**；
            变了 / 到 TTL / 从未全量 / 老服务端不支持探测 → 执行原全量快照 + apply。
          - force=True：跳过探测、跳过 cursor 命中（强制应用、version 必增）。
          - probe=False：跳过探测、直接全量快照（手动「立即拉取」用；cursor 命中仍不应用/不加 version）。
        2026-12-30 降载：
          - 自动全量最小间隔 `min_full_interval_ms`：探测到变化但距上次全量不足 → 只记 pending_change、
            不推进指纹，到点后的下一次探测再拉（多次变更合并为一次全量）；手动 probe=False / force 不受限。
          - 同一远端快照 apply 连续失败 MAX_APPLY_ATTEMPTS 次后停止自动全量重拉（保留错误；远端变化或手动再试）。
        返回 {ok, changed, applied, conflicts, probe, probe_skipped, full_pull, requests, ...}。
        """
        with self._lock:
            if pid in self._inflight:
                return {
                    "ok": True, "pid": pid, "bound": True, "skipped": True, "reason": "in_progress",
                    "state": self._state.get(pid) or "pulling", "changed": False, "applied": 0, "conflicts": 0,
                    "full_pull": False, "probe": False, "requests": 0, "inflight": True,
                }
            self._inflight.add(pid)
        try:
            return self._pull_impl(pid, force=force, probe=probe)
        finally:
            with self._lock:
                self._inflight.discard(pid)

    def _pull_impl(self, pid: str, *, force: bool = False, probe: bool = True) -> dict[str, Any]:
        bound, sid, _info = self.is_bound(pid)
        if not bound or not sid:
            return {"ok": False, "pid": pid, "bound": False, "state": "unbound", "changed": False, "applied": 0, "conflicts": 0}
        if not bool((_info or {}).get("sync_enabled", True)):
            # 转换项目默认不开同步：不拉取（用户须在「同步设置」中开启）
            return {"ok": True, "pid": pid, "bound": True, "skipped": True, "reason": "sync_disabled", "state": "disabled", "changed": False, "applied": 0, "conflicts": 0}
        self._ensure_row(pid)
        counter: list[int] = [0]
        row0 = self.state(pid) or {}
        # task-76：已持久化「线上项目已完结」→ 不再拉 files/sources；仅低频（或 force）复查 project.status
        if int(row0.get("finished") or 0) == 1 or int(row0.get("online_status") or 0) == 1:
            last_at = int(row0.get("last_pull_at") or 0)
            due = bool(force) or (self.now() - last_at >= self.finished_recheck_ms)
            if not due:
                with self._lock:
                    self._next_due[pid] = last_at + self.finished_recheck_ms
                return self._finished_result(pid)
            try:
                proj_check = self._get_json("GET", f"/v1/projects/{sid}", counter=counter)
            except ServerError as exc:
                if is_project_finished_error(exc):
                    self._mark_finished(pid, sid)
                    return self._finished_result(pid, requests=int(counter[0]))
                if int(getattr(exc, "status_code", 0) or 0) == 404:
                    # 线上已删除（非完结）：清掉完结标记，交给原 404 错误处理
                    self._clear_finished(pid)
                else:
                    # 网络/权限/5xx：保持已完结信息态，仅延后复查，不把错误显示成同步失败
                    with self.db.transaction() as conn:
                        conn.execute("UPDATE pull_sync_state SET last_pull_at = ? WHERE pid = ?", (self.now(), pid))
                    with self._lock:
                        self._next_due[pid] = self.now() + self.finished_recheck_ms
                    return self._finished_result(pid, requests=int(counter[0]))
            else:
                if isinstance(proj_check, dict) and int(proj_check.get("status") or 0) == 1:
                    self._mark_finished(pid, sid)
                    return self._finished_result(pid, requests=int(counter[0]))
                # 线上恢复为进行中 → 清除标记继续正常同步
                self._clear_finished(pid)
                row0 = self.state(pid) or {}
        with self._lock:
            self._state[pid] = "pulling"
        prev_cursor = str(row0.get("remote_version") or "")
        prev_fp = str(row0.get("probe_fingerprint") or "")
        probe_supported_prev = bool(int(row0.get("probe_supported") or 0))
        active = self._is_active(pid)
        big = self._is_big_project(row0)
        full_ttl = self._full_ttl_for(active, big)
        last_full = int(row0.get("last_full_pull_at") or 0)
        ttl_due = (not last_full) or (self.now() - last_full >= full_ttl)
        use_probe = bool(
            probe and not force and self.probe_enabled and prev_cursor
            and probe_supported_prev and not ttl_due
        )
        err: str | None = None
        probe_done = False
        probe_ok_at: int | None = None
        probe_changed = False
        full_started = time.monotonic()
        # 2026-12-30：全量最小间隔 / apply 失败熔断 / 复用探测响应（probe 触发的全量不再重复 GET project）
        full_attempted = False
        apply_failed = False
        attempt_fp = ""
        probe_project: dict[str, Any] | None = None
        next_due_override: int | None = None
        result: dict[str, Any] = {"ok": False, "pid": pid, "bound": True, "changed": False, "applied": 0, "conflicts": 0, "force": bool(force), "probe_requested": bool(probe), "self_write_deferred": False}
        try:
            if use_probe:
                proj = self._get_json("GET", f"/v1/projects/{sid}", counter=counter)
                if not isinstance(proj, dict):
                    proj = {}
                # task-76：探测到的 project.status=1 → 立即标完结（不再拉 files/sources）
                if int(proj.get("status") or 0) == 1:
                    self._mark_finished(pid, sid)
                    return self._finished_result(pid, requests=int(counter[0]))
                probe_done = True
                probe_ok_at = self.now()
                probe_fp = _probe_fingerprint(proj)
                probe_supported_now = _probe_supported(proj)
                probe_project = proj
                # 远端指纹已变化（不是上次 apply 失败的同一快照）→ 新快照，允许重新尝试 apply
                failed_fp = self._apply_failed_fp.get(pid) or ""
                if failed_fp and probe_supported_now and probe_fp != failed_fp:
                    self._apply_failures.pop(pid, None)
                    self._apply_failed_fp.pop(pid, None)
                    failed_fp = ""
                if probe_supported_now and prev_fp and probe_fp == prev_fp:
                    # 轻量探测命中「无变化」→ 不拉全量，只更新探测/成功时间
                    with self.db.transaction() as conn:
                        conn.execute(
                            "UPDATE pull_sync_state SET last_probe_at = ?, probe_count = probe_count + 1, last_success_at = ?, last_error = NULL, pull_count = pull_count + 1, probe_skips = probe_skips + 1, requests_total = requests_total + ? WHERE pid = ?",
                            (probe_ok_at, probe_ok_at, counter[0], pid),
                        )
                    with self._lock:
                        self._pending_change.pop(pid, None)
                    result.update({
                        "ok": True, "probe": True, "probe_skipped": True, "skipped_full": True, "full_pull": False,
                        "remote_cursor": prev_cursor, "probe_fingerprint": probe_fp, "requests": counter[0],
                    })
                    return result
                probe_changed = bool(probe_supported_now and prev_fp and probe_fp != prev_fp)
                # apply 失败熔断：同一远端快照连续 apply 失败达到阈值后，只保留轻量探测（1 请求），
                # 不再自动重拉整份全量；远端指纹变化（上面已清除失败状态）或手动拉取后再试。
                if failed_fp and probe_supported_now and probe_fp == failed_fp and int(self._apply_failures.get(pid, 0)) >= MAX_APPLY_ATTEMPTS:
                    with self.db.transaction() as conn:
                        conn.execute(
                            "UPDATE pull_sync_state SET last_probe_at = ?, probe_count = probe_count + 1, pull_count = pull_count + 1, requests_total = requests_total + ? WHERE pid = ?",
                            (probe_ok_at, counter[0], pid),
                        )
                    next_due_override = self.now() + self._probe_interval_for(active, big)
                    with self._lock:
                        self._pending_change[pid] = probe_ok_at
                    result.update({
                        "ok": True, "probe": True, "probe_changed": bool(probe_changed), "skipped": True, "skipped_full": True,
                        "apply_retry_blocked": True, "reason": "apply_failed_same_snapshot", "pending_change": True,
                        "full_pull": False, "remote_cursor": prev_cursor, "probe_fingerprint": prev_fp,
                        "requests": counter[0], "apply_failures": int(self._apply_failures.get(pid, 0)),
                    })
                    return result
                # 自身写入回声抑制：刚有本地 outbox 上行 → project.edit_time 的变化很可能是自己的回声。
                # 暂缓全量、不推进 probe_fingerprint；等上行静默 ≥ grace 后的下一次探测再全量（或 TTL 兜底）。
                if probe_changed and not force and self.self_write_grace_ms > 0:
                    self_write_at = self._last_self_write_at(pid, sid)
                    if self_write_at > 0 and (self.now() - self_write_at) < self.self_write_grace_ms:
                        with self.db.transaction() as conn:
                            conn.execute(
                                "UPDATE pull_sync_state SET last_probe_at = ?, probe_count = probe_count + 1, last_error = NULL, pull_count = pull_count + 1, requests_total = requests_total + ? WHERE pid = ?",
                                (probe_ok_at, counter[0], pid),
                            )
                        with self._lock:
                            self._pending_change[pid] = probe_ok_at
                        result.update({
                            "ok": True, "probe": True, "probe_changed": True, "probe_skipped": True, "skipped_full": True,
                            "full_pull": False, "self_write_deferred": True, "pending_change": True,
                            "remote_cursor": prev_cursor, "probe_fingerprint": prev_fp, "requests": counter[0],
                            "self_write_at": self_write_at,
                        })
                        return result
                # 全量最小间隔：探测已确认有变化，但距上次全量太近 → 合并延迟（不推进 probe_fingerprint，
                # 到点后的下一次探测再全量）。force / 手动 probe=False 不走这里。
                full_allowed = bool(force) or last_full <= 0 or (self.now() - last_full >= self.min_full_interval_ms)
                if not full_allowed:
                    with self.db.transaction() as conn:
                        conn.execute(
                            "UPDATE pull_sync_state SET last_probe_at = ?, probe_count = probe_count + 1, last_error = NULL, pull_count = pull_count + 1, requests_total = requests_total + ? WHERE pid = ?",
                            (probe_ok_at, counter[0], pid),
                        )
                    next_due_override = last_full + self.min_full_interval_ms
                    with self._lock:
                        self._pending_change[pid] = probe_ok_at
                    result.update({
                        "ok": True, "probe": True, "probe_changed": bool(probe_changed), "probe_skipped": True, "skipped_full": True,
                        "coalesced": True, "reason": "min_full_interval", "pending_change": True,
                        "full_pull": False, "remote_cursor": prev_cursor, "probe_fingerprint": prev_fp,
                        "requests": counter[0], "next_full_allowed_at": next_due_override,
                    })
                    return result
            # ---------------- 全量快照（原逻辑） ----------------
            # 注：老服务端（不支持探测）/ 关闭探测时保持「每轮全量」旧行为（这类服务端/场景很少）；
            # apply 失败熔断在下面单独生效，不会在 cursor 不推进时无限重拉。
            # 服务端支持探测时，全量（含 TTL 兜底）也受最小间隔约束（防止 TTL 配得比 min interval 还小）。
            if probe and not force and probe_supported_prev and last_full > 0 and (self.now() - last_full) < self.min_full_interval_ms:
                next_due_override = last_full + self.min_full_interval_ms
                result.update({
                    "ok": True, "skipped": True, "skipped_full": True, "coalesced": True, "reason": "min_full_interval",
                    "full_pull": False, "probe": False, "requests": counter[0], "changed": False,
                    "next_full_allowed_at": next_due_override,
                })
                return result
            full_attempted = True
            # task-76：全量前先看 project.status（1=已完结）→ 直接信息态，避免 files 400
            proj_meta = probe_project if probe_project is not None else self._get_json("GET", f"/v1/projects/{sid}", counter=counter)
            if isinstance(proj_meta, dict) and int(proj_meta.get("status") or 0) == 1:
                self._mark_finished(pid, sid)
                return self._finished_result(pid, requests=int(counter[0]))
            # 同一远端快照连续 apply 失败达到阈值 → 不再自动重拉全量（老服务端/无指纹场景同样熔断）。
            if probe and not force and int(self._apply_failures.get(pid, 0)) >= MAX_APPLY_ATTEMPTS:
                failed_fp = self._apply_failed_fp.get(pid) or ""
                meta_fp = _probe_fingerprint(proj_meta) if isinstance(proj_meta, dict) else ""
                meta_supported = _probe_supported(proj_meta) if isinstance(proj_meta, dict) else False
                if not meta_supported or not failed_fp or not meta_fp or meta_fp == failed_fp:
                    with self.db.transaction() as conn:
                        conn.execute(
                            "UPDATE pull_sync_state SET last_pull_at = ?, pull_count = pull_count + 1, requests_total = requests_total + ? WHERE pid = ?",
                            (self.now(), counter[0], pid),
                        )
                    next_due_override = self.now() + self._probe_interval_for(active, big)
                    result.update({
                        "ok": True, "skipped": True, "skipped_full": True, "apply_retry_blocked": True,
                        "reason": "apply_failed_same_snapshot", "full_pull": False, "probe": False,
                        "requests": counter[0], "changed": False, "remote_cursor": prev_cursor,
                        "apply_failures": int(self._apply_failures.get(pid, 0)),
                    })
                    return result
                self._apply_failures.pop(pid, None)
                self._apply_failed_fp.pop(pid, None)
            client = self._client()
            try:
                targets = client.list_targets(sid) if self._fetch is None else self._http(client, "GET", f"/v1/projects/{sid}/targets")
            finally:
                counter[0] += 1
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
            if not isinstance(targets, list):
                targets = []
            snap = self._fetch_snapshot(client, sid, targets, counter=counter, project=proj_meta)
            norm = self._normalize_remote(snap)
            cursor = self._snapshot_hash(norm)
            remote_proj = snap.get("project") or {}
            full_fp = _probe_fingerprint(remote_proj)
            full_supported = _probe_supported(remote_proj)
            attempt_fp = full_fp or prev_fp
            full_at = self.now()
            requests = int(counter[0])
            duration_ms = int((time.monotonic() - full_started) * 1000)
            counts = {"targets": len(norm["targets"]), "files": len(norm["files"]), "sources": len(norm["sources"]), "typeset": sum(len(v) for v in norm["typeset"].values())}
            probe_meta = {"probe": bool(probe_done), "probe_changed": bool(probe_changed), "requests": requests, "duration_ms": duration_ms}
            probe_count_inc = 1 if probe_done else 0
            if not force and prev_cursor and prev_cursor == cursor:
                # 全量拉取但内容哈希未变：不应用、不写业务表、不增 version；仍算一次 full pull（TTL 兜底）
                full_stats = {"targets": len(norm["targets"]), "files": len(norm["files"]), "sources": len(norm["sources"]), **probe_meta}
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE pull_sync_state SET last_pull_at = ?, last_success_at = ?, last_error = NULL, last_apply_error = NULL, pull_count = pull_count + 1, full_pull_count = full_pull_count + 1, last_full_pull_at = ?, probe_fingerprint = ?, probe_supported = ?, probe_count = probe_count + ?, last_probe_at = COALESCE(?, last_probe_at), counts_json = ?, stats_json = ?, requests_total = requests_total + ? WHERE pid = ?",
                        (full_at, full_at, full_at, full_fp, 1 if full_supported else 0, probe_count_inc, probe_ok_at, json.dumps(counts, ensure_ascii=False), json.dumps(full_stats, ensure_ascii=False), requests, pid),
                    )
                self._apply_failures.pop(pid, None)
                self._apply_failed_fp.pop(pid, None)
                with self._lock:
                    self._pending_change.pop(pid, None)
                result.update({
                    "ok": True, "changed": False, "probe": bool(probe_done), "probe_changed": bool(probe_changed),
                    "probe_skipped": False, "full_pull": True, "remote_cursor": cursor, "probe_fingerprint": full_fp,
                    "requests": requests, "counts": counts, "stats": full_stats,
                })
                return result
            with self._lock:
                self._state[pid] = "applying"
            stats = self.apply_snapshot(pid, norm)
            conflicts = int(stats.get("conflicts") or 0)
            changed = bool(stats.get("applied"))
            stat_out = {k: v for k, v in stats.items() if k != "changes"}
            stat_out.update(probe_meta)
            with self.db.transaction() as conn:
                row0 = conn.execute("SELECT version FROM pull_sync_state WHERE pid = ?", (pid,)).fetchone()
                ver = int(row0["version"] or 0) if row0 is not None else 0
                conn.execute(
                    "UPDATE pull_sync_state SET remote_version = ?, version = ?, pull_count = pull_count + 1, full_pull_count = full_pull_count + 1, last_full_pull_at = ?, probe_fingerprint = ?, probe_supported = ?, probe_count = probe_count + ?, last_probe_at = COALESCE(?, last_probe_at), applied_total = applied_total + ?, lww_conflicts = lww_conflicts + ?, last_pull_at = ?, last_success_at = ?, last_error = NULL, last_apply_error = NULL, counts_json = ?, stats_json = ?, requests_total = requests_total + ? WHERE pid = ?",
                    (cursor, ver + 1, full_at, full_fp, 1 if full_supported else 0, probe_count_inc, probe_ok_at, int(stats.get("applied") or 0), conflicts, full_at, full_at, json.dumps(counts, ensure_ascii=False), json.dumps(stat_out, ensure_ascii=False), requests, pid),
                )
            self._apply_failures.pop(pid, None)
            self._apply_failed_fp.pop(pid, None)
            with self._lock:
                self._pending_change.pop(pid, None)
            result.update({
                "ok": True, "changed": changed, "applied": int(stats.get("applied") or 0), "conflicts": conflicts,
                "protected": int(stats.get("protected") or 0), "probe": bool(probe_done), "probe_changed": bool(probe_changed),
                "probe_skipped": False, "full_pull": True, "remote_cursor": cursor, "probe_fingerprint": full_fp,
                "counts": counts, "stats": stat_out, "changes": stats.get("changes", []), "requests": requests,
            })
            return result
        except OnlineProjectFinished:
            # task-76：快照抓取发现 status=1（并发/直接调用路径）→ 信息态
            self._mark_finished(pid, sid)
            result.update(self._finished_result(pid, requests=int(counter[0])))
            err = None
            return result
        except ServerError as exc:
            # task-76：线上项目已完结的明确 400 → 信息态（不记录同步失败、不重试刷 400）
            if is_project_finished_error(exc):
                self._mark_finished(pid, sid)
                result.update(self._finished_result(pid, requests=int(counter[0])))
                err = None
                return result
            status = int(getattr(exc, "status_code", 0) or 0)
            if status == 401:
                err = "登录已过期（401）：请重新登录后再同步"
            elif status == 403 or getattr(exc, "code", None) == 103:
                err = "无权限（403）：当前账号不能读取该项目"
            else:
                err = f"线上同步失败（{status or '网络'}）：{str(exc)}"[:300]
            result.update({"ok": False, "error": err, "status": status, "probe": bool(probe_done), "requests": int(counter[0])})
            return result
        except Exception as exc:  # noqa: BLE001
            apply_failed = bool(self._state.get(pid) == "applying")
            err = f"同步失败：{type(exc).__name__}: {exc}"[:300]
            logger.warning("pull sync failed pid=%s: %s", pid, exc)
            if apply_failed:
                self._apply_failures[pid] = int(self._apply_failures.get(pid, 0)) + 1
                self._apply_failed_fp[pid] = attempt_fp or prev_fp
            result.update({
                "ok": False, "error": err, "status": 0, "probe": bool(probe_done), "requests": int(counter[0]),
                "apply_failed": apply_failed, "failed_full": bool(full_attempted),
            })
            return result
        finally:
            with self._lock:
                self._state.pop(pid, None)
            if err is not None:
                status_code = int(result.get("status") or 0)
                now = self.now()
                if apply_failed:
                    # apply 失败（本地写库异常）：60s→120s→240s→480s→600s 封顶；同一快照连续失败 3 次后熔断
                    exp = max(0, int(self._apply_failures.get(pid, 0)) - 1)
                    backoff = min(APPLY_ERROR_MAX_BACKOFF_MS, APPLY_ERROR_BACKOFF_MS * (2 ** min(4, exp)))
                elif status_code in (429, 500, 502, 503, 504):
                    # 服务端过载/临时故障：60s 起、300s 封顶（不沿用 2s 起步，避免失败重试风暴）
                    backoff = min(CLIENT_ERROR_MAX_BACKOFF_MS, TRANSIENT_ERROR_BACKOFF_MS * (2 ** min(4, self._errors_backoff.get(pid, 0))))
                    self._errors_backoff[pid] = self._errors_backoff.get(pid, 0) + 1
                elif status_code in (400, 404, 410):
                    backoff = min(CLIENT_ERROR_MAX_BACKOFF_MS, CLIENT_ERROR_BACKOFF_MS * (2 ** min(4, self._errors_backoff.get(pid, 0))))
                    self._errors_backoff[pid] = self._errors_backoff.get(pid, 0) + 1
                else:
                    backoff = min(MAX_RETRY_MS, 2000 * (2 ** min(4, self._errors_backoff.get(pid, 0))))
                    self._errors_backoff[pid] = self._errors_backoff.get(pid, 0) + 1
                self._next_due[pid] = now + backoff
                try:
                    with self.db.transaction() as conn:
                        # 探测成功但全量失败：记录探测次数/时间，但**不**更新 probe_fingerprint（否则重试会误判「没变化」丢变更）
                        conn.execute(
                            "UPDATE pull_sync_state SET last_pull_at = ?, last_error = ?, pull_count = pull_count + 1, requests_total = requests_total + ?, probe_count = probe_count + ?, last_probe_at = COALESCE(?, last_probe_at), failed_full_count = failed_full_count + ?, last_apply_error = COALESCE(?, last_apply_error) WHERE pid = ?",
                            (now, err, int(counter[0]), 1 if probe_done else 0, probe_ok_at, 1 if full_attempted else 0, err if apply_failed else None, pid),
                        )
                except Exception:  # noqa: BLE001
                    pass
            else:
                self._errors_backoff.pop(pid, None)
                if next_due_override is not None:
                    with self._lock:
                        self._next_due[pid] = int(next_due_override)
                elif self.is_finished(pid):
                    # task-76：已完结项目低频复查（不按普通探测间隔轮询）
                    self._next_due[pid] = self.now() + self.finished_recheck_ms
                else:
                    try:
                        self._next_due[pid] = self._next_due_at(pid)
                    except Exception:  # noqa: BLE001
                        self._next_due[pid] = self.now() + self.interval_ms

    def pull_all(self, *, force: bool = False, probe: bool = True) -> dict[str, Any]:
        items = []
        for p in self.bound_projects():
            items.append(self.pull(str(p["pid"]), force=force, probe=probe))
        return {"ok": all(i.get("ok") for i in items), "projects": items, "count": len(items)}

    def poll_due(self) -> list[dict[str, Any]]:
        """daemon 一次轮询：到期的绑定项目执行一次「探测→按需全量」。调度（下次探测/兜底 TTL）由 pull() 记入 _next_due。

        2026-12-30：只读在线镜像仅在活跃工作区（在线项目打开、心跳）时参与自动轮询；关闭后零后台请求。
        本地上传项目（uploaded_local=1）/ 有 journal 的绑定 / 已开启同步的转换项目照旧。
        """
        now = self.now()
        out: list[dict[str, Any]] = []
        for p in self.bound_projects():
            pid = str(p["pid"])
            allowed, _reason = self.auto_pull_allowed(pid)
            if not allowed:
                # 不同只读镜像在非活跃时轮询；但必须把 _next_due 推到未来，否则 _loop_wait_s 会因
                # 过期 due 每 50ms 空转（不发请求但持续查库）。重新打开工作区时 mark_active 会把 due 提前。
                self._next_due[pid] = self.now() + max(30000, int(self.interval_ms))
                continue
            due = self._next_due.get(pid, 0)
            if due and now < due:
                continue
            r = self.pull(pid, force=False)
            out.append(r)
        return out


def _sid_of(sf: Any) -> str:
    if isinstance(sf, dict):
        return str(sf.get("id") or "")
    return str(sf or "")


def _safe_json(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        v = json.loads(raw)
        return v if isinstance(v, type(default)) else default
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def _manager(request: Request) -> PullSyncManager:
    mgr = getattr(request.app.state, "pull_sync", None)
    if mgr is None:
        # 懒创建（兼容未通过 create_app 注入或测试手工挂载）
        mgr = PullSyncManager(db=request.app.state.db, data_dir=str(request.app.state.settings.data_dir), server=request.app.state.server)
        request.app.state.pull_sync = mgr
    return mgr


class PullIn(BaseModel):
    project_id: str | None = None
    force: bool = False


class ActiveIn(BaseModel):
    project_id: str
    active: bool = True


@router.get("/status", summary="双向同步状态（下行 pull daemon + 上行 manual outbox 聚合）")
def pull_sync_status(request: Request, project_id: str | None = Query(default=None)) -> dict[str, Any]:
    mgr = _manager(request)
    from .manual_sync import ManualSyncManager  # noqa: F401
    up = getattr(request.app.state, "manual_sync", None)
    if project_id:
        down = mgr.status(project_id)
        bound, _sid, _ = mgr.is_bound(project_id)
        up_status = up.sync_status(project_id) if up is not None else None
        up_binding = up.binding(project_id) if up is not None else None
        pending_up = int((up_status or {}).get("pending") or 0) + int((up_status or {}).get("inflight") or 0)
        # 2026-12-27 23:24：把在线项目自动化后台队列（online_outbox：新框/译文/typeset/删旧框）也计入上行待推，状态条/设置可见
        online_outbox_info: dict[str, Any] | None = None
        try:
            ow_worker = getattr(request.app.state, "online_outbox", None)
            if ow_worker is not None:
                ow_pid = str(down.get("server_project_id") or down.get("origin_online_pid") or "")
                if ow_pid:
                    ow_status = ow_worker.status(ow_pid)
                    oc = ow_status.get("counts") or {}
                    online_outbox_info = {
                        "queued": int(oc.get("queued") or 0), "inflight": int(oc.get("inflight") or 0),
                        "failed": int(oc.get("failed") or 0), "needs_attention": int(oc.get("needs_attention") or 0),
                        "done": int(oc.get("done") or 0), "discarded": int(oc.get("discarded") or 0),
                        "state": ow_status.get("state"), "running": ow_status.get("running"),
                    }
                    pending_up += int(oc.get("queued") or 0) + int(oc.get("inflight") or 0)
        except Exception:  # noqa: BLE001
            online_outbox_info = None
        # 聚合状态：syncing = 下行正在拉/应用 或 上行有待发送；error = 下行/上行有错；synced = 已成功过；unbound 未绑定；idle 等待首个周期
        if not bound:
            state = "unbound"
        elif bool(down.get("finished")):
            # task-76：线上项目已完结 = 信息态（优先于 syncing/error）；不再显示同步失败
            state = "finished"
        elif not bool(down.get("sync_enabled", True)):
            state = "disabled"
        elif down["state"] == "syncing" or pending_up > 0:
            state = "syncing"
        # 2026-12-31：online_outbox 是自动化产物的写回队列，其 failed/needs_attention 只是自动化产物失败，
        # 不代表线上项目同步异常（下行 pull 可能已经 synced）。此前把它们并入 error，导致仅 5 条自动化失败
        # 就显示红色「同步异常」，容易被误认为反复拉取/同步失败。仍通过 online_outbox 字段暴露计数，
        # 待推/进行中的数量也照旧计入 pending_up；真正的下行/手工同步失败仍由 down.state/last_error 或
        # manual.needs_attention 判为 error。
        elif down["state"] == "error" or (up_status or {}).get("state") == "needs_attention":
            state = "error"
        elif down.get("last_success_at") or (up_status or {}).get("last_success_at"):
            state = "synced"
        else:
            state = "idle"
        return {
            "ok": True, "pid": project_id, "bound": bound, "state": state, "syncing": state == "syncing",
            "finished": bool(down.get("finished")),
            "online_status": int(down.get("online_status") or 0),
            "finished_message": "在线项目已完结。" if bool(down.get("finished")) else None,
            "sync_enabled": bool(down.get("sync_enabled", True)) if bound else False,
            "binding_kind": down.get("binding_kind"), "origin_online_pid": down.get("origin_online_pid"),
            "readonly_mirror": down.get("readonly_mirror"),
            "auto_pull_enabled": down.get("auto_pull_enabled"),
            "down": down, "up": up_status, "binding": up_binding,
            "last_success_at": max(int(down.get("last_success_at") or 0), int((up_status or {}).get("last_success_at") or 0)) or None,
            "manual": up_status, "pending_up": pending_up, "online_outbox": online_outbox_info,
            # 2026-12-28 降载：探测/全量计数也放顶层（与 down 内字段一致，便于前端/排障直接读取）
            "last_probe_at": down.get("last_probe_at"),
            "probe_enabled": down.get("probe_enabled"),
            "probe_supported": down.get("probe_supported"),
            "probe_count": down.get("probe_count"),
            "probe_skips": down.get("probe_skips"),
            "full_pull_count": down.get("full_pull_count"),
            "full_pull_due": down.get("full_pull_due"),
            "next_probe_in": down.get("next_probe_in"),
            "big_project": down.get("big_project"),
            "requests_total": down.get("requests_total"),
            "failed_full_count": down.get("failed_full_count"),
            "last_apply_error": down.get("last_apply_error"),
        }
    projects = []
    for p in mgr.bound_projects():
        projects.append(pull_sync_status(request, project_id=str(p["pid"])))
    return {"ok": True, "projects": projects, "count": len(projects)}


@router.post("/pull", summary="立即拉取线上修改到本地（单个项目或全部绑定项目）")
def pull_sync_now(request: Request, payload: PullIn | None = None) -> dict[str, Any]:
    mgr = _manager(request)
    pid = payload.project_id if payload is not None else None
    force = bool(payload.force) if payload is not None else False
    # 手动「立即拉取」= 强制全量快照（跳过轻量探测）；force 额外跳过 cursor 命中判断。
    if pid:
        return mgr.pull(pid, force=force, probe=False)
    return mgr.pull_all(force=force, probe=False)


@router.post("/active", summary="前端当前打开的项目心跳（活跃期间加速下行轮询）")
def pull_sync_active(request: Request, payload: ActiveIn) -> dict[str, Any]:
    mgr = _manager(request)
    mgr.mark_active(payload.project_id, bool(payload.active))
    return {"ok": True, **mgr.status(payload.project_id)}


class StartIn(BaseModel):
    interval_ms: int | None = None
    active_interval_ms: int | None = None
    # 2026-12-28 降载参数（可选；不传保持环境变量/默认值）
    full_ttl_ms: int | None = None
    active_full_ttl_ms: int | None = None
    probe: bool | None = None


@router.post("/start", summary="启动下行同步 daemon（通常由 auto_start_workers 自动启动；调试/恢复用）")
def pull_sync_start(request: Request, payload: StartIn | None = None) -> dict[str, Any]:
    mgr = _manager(request)
    if payload is not None:
        if payload.interval_ms:
            mgr.interval_ms = max(200, int(payload.interval_ms))
        if payload.active_interval_ms:
            mgr.active_interval_ms = max(200, int(payload.active_interval_ms))
        if payload.full_ttl_ms:
            mgr.full_ttl_ms = max(1000, int(payload.full_ttl_ms))
        if payload.active_full_ttl_ms:
            mgr.active_full_ttl_ms = max(1000, int(payload.active_full_ttl_ms))
        if payload.probe is not None:
            mgr.probe_enabled = bool(payload.probe)
    mgr.start()
    return {
        "ok": True, "running": mgr.running(),
        "interval_ms": mgr.interval_ms, "active_interval_ms": mgr.active_interval_ms,
        "full_ttl_ms": mgr.full_ttl_ms, "active_full_ttl_ms": mgr.active_full_ttl_ms,
        "probe": mgr.probe_enabled,
    }


@router.post("/stop", summary="停止下行同步 daemon")
def pull_sync_stop(request: Request) -> dict[str, Any]:
    mgr = _manager(request)
    mgr.stop()
    return {"ok": True, "running": mgr.running()}


class EnableSyncIn(BaseModel):
    project_id: str
    enabled: bool = True


@router.post("/enable", summary="转换后的本地项目：是否开启与来源线上项目的双向同步（默认关闭；需绑定 origin_online_pid）")
def pull_sync_enable(request: Request, payload: EnableSyncIn) -> dict[str, Any]:
    mgr = _manager(request)
    db = request.app.state.db
    # 保证列存在（旧库）
    try:
        cols = {str(r[1]) for r in db.query_all("PRAGMA table_info(project)")}
        if "sync_enabled" not in cols:
            with db.transaction() as conn:
                conn.execute("ALTER TABLE project ADD COLUMN sync_enabled INTEGER DEFAULT 0")
    except Exception:  # noqa: BLE001
        pass
    project = db.query_one("SELECT pid, mode, sid, origin_online_pid FROM project WHERE pid = ?", (payload.project_id,))
    if project is None:
        return {"ok": False, "error": "PROJECT_NOT_FOUND", "message": "项目不存在"}
    mode = str(project["mode"] or "")
    origin = str(project["origin_online_pid"] or "") or None
    enabled = bool(payload.enabled)
    if mode == "local_only" and origin:
        # 2026-12-28：用户「线上项目转本地 则不同步」→ 转换项目不与线上同步（只保留来源记录）；如需同步请上传为新线上项目/重新打开原线上项目
        return {"ok": False, "error": "CONVERTED_SYNC_UNSUPPORTED", "message": "转换为本地的项目不参与自动同步（来源线上项目仅作记录）；如需同步请上传为新线上项目或重新打开原线上项目"}
    with db.transaction() as conn:
        if mode == "mirrored" and project["sid"]:
            pass  # mirrored 项目固定自动同步（要停用请在「同步设置」暂停自动同步）
        else:
            return {"ok": False, "error": "NOT_BOUND", "message": "该项目未绑定线上项目，无法开启同步（请先上传并绑定）"}
    return {"ok": True, "pid": payload.project_id, "enabled": enabled, "status": pull_sync_status(request, project_id=payload.project_id)}


@router.post("/reset", summary="清空某项目的下行同步 cursor（强制下次全量比较；测试/排障）")
def pull_sync_reset(request: Request, payload: PullIn | None = None) -> dict[str, Any]:
    mgr = _manager(request)
    pid = payload.project_id if payload is not None else None
    if not pid:
        return {"ok": False, "error": "project_id required"}
    with request.app.state.db.transaction() as conn:
        conn.execute("DELETE FROM pull_sync_state WHERE pid = ?", (pid,))
    return {"ok": True, "pid": pid}
