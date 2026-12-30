"""SQLite 本地库：连接纪律 + schema 版本 + 建表。

依据 `moeflow-refactor/13-desktop/离线工作区与上传同步.md`：
* §1.3 —— WAL / `synchronous=NORMAL` / **单写者** / `busy_timeout=5000` /
  `PRAGMA user_version` 作本地 schema 版本；启动 `PRAGMA quick_check`
* §1.4 / §1.5 —— 表清单与 DDL（镜像层 project/file/source，原生层 image_object）
* §2.3 / §2.7 —— 每张镜像表都有 `sid` 列（上传回填，immutable）+ 本地 `lid` 主键

P0 实际落地的是"上传会用到"的最小子集；每个字段都按服务端语义照抄，
另外只多出"服务端没有、但同步需要"的列：`sid` / `dirty` / ...
（这些列**绝不进上传 payload**，见离线工作区 §1.2 的注释）。
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

__all__ = ["Database", "DatabaseError", "DatabaseCorruptError", "DatabaseVersionError", "SCHEMA_VERSION"]

# 本地 schema 版本（与翻译缓存的 KVER 无关，不要混）
# v1：P0 镜像层 project/file/source + 原生层 image_object/workspace_meta
# v2：translation 增加 proofread_content（校对内容）/ selected（选定）——
#     工作页「校对 / 全能」两个模式要读写这两个字段（与服务器 Translation 同义）
# v3：新增 output 表（本地导出记录；task-85）——同 (scope, 章节, 类型) 只保留最新 1 份
# 说明（task-190）：chapter 表是 **add-only 新表**（`CREATE TABLE IF NOT EXISTS`），
#   沿用既有 add-only 约定 **不 bump user_version**（仍 = 3）；旧库打开时自动补表，不动旧数据。
SCHEMA_VERSION = 3


class DatabaseError(RuntimeError):
    """本地库基类异常。"""


class DatabaseCorruptError(DatabaseError):
    """`PRAGMA quick_check` 未通过。"""


class DatabaseVersionError(DatabaseError):
    """库文件版本高于本程序支持的版本（降级使用旧客户端）。"""


# ---------------------------------------------------------------------------
# schema（v1）
# ---------------------------------------------------------------------------
_SCHEMA_V1 = """
-- ============================================================
-- 原生层：工作区元数据（任务单里的 workspace_meta）
-- ============================================================
CREATE TABLE IF NOT EXISTS workspace_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

-- ============================================================
-- 镜像层①：project  （自然键：无 —— 同名项目允许并存，靠 sid 列做映射）
-- ============================================================
CREATE TABLE IF NOT EXISTS project (
    pid                    TEXT PRIMARY KEY,               -- p_<ULID>
    sid                    TEXT UNIQUE,                    -- 服务端 ObjectId；未上传 = NULL
    name                   TEXT NOT NULL,
    intro                  TEXT NOT NULL DEFAULT '',
    source_language        TEXT NOT NULL,
    target_languages_json  TEXT NOT NULL DEFAULT '[]',     -- P0 占位；P1 起改用 target 表
    mode                   TEXT NOT NULL DEFAULT 'local_only'
                           CHECK (mode IN ('local_only', 'mirrored', 'diverged')),
    -- 以下 4 项离线时不知道，上传向导（P1）补齐
    team_sid               TEXT,
    project_set_sid        TEXT,
    default_role_sid       TEXT,
    allow_apply_type       INTEGER,
    application_check_type INTEGER,
    created_at             INTEGER NOT NULL,               -- epoch ms
    updated_at             INTEGER NOT NULL,
    dirty                  INTEGER NOT NULL DEFAULT 1 CHECK (dirty IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_project_updated ON project(updated_at DESC);

-- ============================================================
-- 镜像层②：file （自然键：(pid, parent_fid, name)）
--   ⚠ parent_fid 不加外键约束：根目录用 '' 表示（刻意不用 NULL），而 '' 不对应
--     任何 file 行；加 REFERENCES 会让 foreign_keys=ON 的插入直接失败。
-- ============================================================
CREATE TABLE IF NOT EXISTS file (
    fid            TEXT PRIMARY KEY,                       -- f_<ULID>
    sid            TEXT UNIQUE,
    pid            TEXT NOT NULL REFERENCES project(pid) ON DELETE CASCADE,
    parent_fid     TEXT NOT NULL DEFAULT '',                -- '' = 根
    name           TEXT NOT NULL,
    type           INTEGER NOT NULL DEFAULT 2,              -- FileType.IMAGE=2
    sort_name      TEXT NOT NULL DEFAULT '',                -- 补零后的排序键
    dir_sort_name  TEXT NOT NULL DEFAULT '',
    page_rank      INTEGER,                                 -- 页序（本地权威）
    sha256         TEXT,                                    -- 原图内容哈希
    file_size_kb   INTEGER NOT NULL DEFAULT 0,              -- ★ KB，与网页上传同口径
    width          INTEGER,
    height         INTEGER,
    content_type   TEXT,
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL,
    dirty          INTEGER NOT NULL DEFAULT 1 CHECK (dirty IN (0, 1)),
    UNIQUE (pid, parent_fid, name)
);
CREATE INDEX IF NOT EXISTS idx_file_page ON file(pid, parent_fid, page_rank);

-- ============================================================
-- 镜像层③：source （= 一条标点 + 它的框；自然键 (fid, rank)）
--   vertices_json：归一化扁平 8 浮点 [l,t, r,t, r,b, l,b]，值域 0~1
--   x / y：派生锚点（上边中点），照抄服务端语义
-- ============================================================
CREATE TABLE IF NOT EXISTS source (
    slid          TEXT PRIMARY KEY,                         -- s_<ULID>
    sid           TEXT UNIQUE,
    fid           TEXT NOT NULL REFERENCES file(fid) ON DELETE CASCADE,
    rank          INTEGER NOT NULL,                         -- 0 起，页内唯一
    content       TEXT NOT NULL DEFAULT '',
    x             REAL NOT NULL DEFAULT 0,                  -- 归一化 0~1
    y             REAL NOT NULL DEFAULT 0,
    vertices_json TEXT NOT NULL DEFAULT '[]',
    position_type INTEGER NOT NULL DEFAULT 1,               -- SourcePositionType.IN=1 / OUT=2
    text_direction TEXT,                                     -- task-305：手动横竖排（NULL=自动跟随框；horizontal / vertical）
    machine       INTEGER NOT NULL DEFAULT 0,                -- 人工拖框 = 0
    blank         INTEGER NOT NULL DEFAULT 0,
    box_source    TEXT NOT NULL DEFAULT 'manual'
                  CHECK (box_source IN ('local', 'llm', 'manual')),
    confidence    REAL NOT NULL DEFAULT 0,
    updated_at    INTEGER NOT NULL,
    dirty         INTEGER NOT NULL DEFAULT 1 CHECK (dirty IN (0, 1)),
    UNIQUE (fid, rank)
);
CREATE INDEX IF NOT EXISTS idx_source_fid ON source(fid, rank);

-- ============================================================
-- 原生层：图片对象（内容寻址；决定"能不能删 blob"）
--   origin='local' → storage\\（权威原图，永不清）；'cache' → cache\\（可 LRU）
-- ============================================================
CREATE TABLE IF NOT EXISTS image_object (
    sha256       TEXT PRIMARY KEY,
    ext          TEXT NOT NULL,
    bytes        INTEGER NOT NULL,
    width        INTEGER,
    height       INTEGER,
    origin       TEXT NOT NULL DEFAULT 'local' CHECK (origin IN ('local', 'cache')),
    ref_count    INTEGER NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL,
    last_used_at INTEGER
);

-- 任务单里的 file_blob（原图路径映射）：这里做成**派生视图**，不是第二份真相。
CREATE VIEW IF NOT EXISTS file_blob AS
SELECT
    f.fid  AS fid,
    f.sha256 AS sha256,
    io.ext AS ext,
    io.bytes AS bytes,
    'storage/' || substr(f.sha256, 1, 2) || '/' || f.sha256 || '.' || io.ext AS rel_path,
    io.origin AS origin,
    io.ref_count AS ref_count
FROM file f
JOIN image_object io ON io.sha256 = f.sha256;
"""

# ---------------------------------------------------------------------------
# P1 add-only 增量（**不改 user_version**）
# ---------------------------------------------------------------------------
# 为什么不用"v2 迁移"：P0 验收用例把 `PRAGMA user_version == 1` 写成了断言
# （`test_dirty_flags_and_schema_version`），而这一批新增的只有**独立新表**：
# 没有 ALTER、没有回填、没有语义变化，`CREATE TABLE IF NOT EXISTS` 对"旧库"和
# "新库"是同一个收敛动作。等真正需要改已有列时再走 v2 迁移并同步改那条验收断言。
#
# `translation`：P1 上传编排要传译文（`离线工作区与上传同步.md` §3.2 阶段 7）。
# 自然键 `(slid, target_language)`：一条原文在一个目标语言下只有"我的译文"一条，
# 与服务器 `POST /v1/sources/<sid>/translations` 的语义一致。
_SCHEMA_ADDITIVE_V1 = """
CREATE TABLE IF NOT EXISTS translation (
    tlid            TEXT PRIMARY KEY,                    -- t_<ULID>
    sid             TEXT UNIQUE,                         -- 服务端 Translation id；未上传 = NULL
    slid            TEXT NOT NULL REFERENCES source(slid) ON DELETE CASCADE,
    target_language TEXT NOT NULL,                       -- 语言 code，如 zh-CN
    content         TEXT NOT NULL DEFAULT '',
    updated_at      INTEGER NOT NULL,
    dirty           INTEGER NOT NULL DEFAULT 1 CHECK (dirty IN (0, 1)),
    UNIQUE (slid, target_language)
);
CREATE INDEX IF NOT EXISTS idx_translation_target ON translation(target_language, updated_at DESC);
"""

# ---------------------------------------------------------------------------
# v2 迁移：translation 增加校对 / 选定列（幂等 ALTER，兼容旧库）
# ---------------------------------------------------------------------------
# 与服务器 `Translation` 同义：
#   proofread_content = 校对内容（校对模式编辑；「直接通过」时用译文内容补齐）
#   selected          = 是否选定（全能/校对模式勾选；导出时取选定的译文）
# 旧库（v1）里已有 translation 行 → 默认值 '' / 0，语义 = "未校对 / 未选定"。
_SCHEMA_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("proofread_content", "TEXT NOT NULL DEFAULT ''"),
    ("selected", "INTEGER NOT NULL DEFAULT 0"),
)

# ---------------------------------------------------------------------------
# v3 增量：output 表（本地导出记录）
# ---------------------------------------------------------------------------
# 与线上 `Output` + `OutputMeta` 的语义合并成一张本地表（本地只有整项目导出，
# 无 `output_meta` 集合）：
#   * `type`：0=ALL（图片+多语言译文合并包）/ 1=ONLY_TEXT（每语言一份译文 txt）/
#     2=ONLY_SOURCE（原文 txt）/ 3=PSD（每语言一份 PSD 分层 ZIP；**仅客户端本地**，
#     task-231）；与 backend-v1 `OutputTypes` 同值（线上目前只有 0/1/2）
#   * `target_language`：NULL = 合并包 / 原文文本（与目标语言无关）；语言 code =
#     单语言译文 txt（对应线上 `Output.target` / `OutputMeta` 的 target 维）
#   * `scope`：本地恒为 'FULL'（客户端没有章节；`CHAPTER` 接口直接 422）
#   * `file_name` = 下载显示名（中文）；`stored_name` = `exports/<oid>/` 下实际文件名（ASCII）
#   * 导出文件本体在 `<workspace>/exports/<oid>/<stored_name>`（由 `exporting` / `api/exports.py` 写）
#   * 同键（pid, scope, type, target_language）保留最新 1 份（与线上四维键清理同口径）
#   * 2026-12-24 task-210：文本类导出「一次出 2 份」→ output 表加
#     `font_file_name` / `font_stored_name` / `font_size_kb`（additive；旧库 ALTER 补列）。
#     标准 txt 仍是 `file_name` / `stored_name` / `size_kb`；`ALL` 的 ZIP 里直接含
#     `translations/<code>.fonts.txt` → 这三列留空。
_SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS output (
    oid             TEXT PRIMARY KEY,                    -- o_<ULID>
    pid             TEXT NOT NULL REFERENCES project(pid) ON DELETE CASCADE,
    scope           TEXT NOT NULL DEFAULT 'FULL' CHECK (scope IN ('FULL', 'CHAPTER')),
    chapter_id      TEXT,                                -- 本地恒 NULL（无章节）
    chapter_name    TEXT,
    type            INTEGER NOT NULL DEFAULT 0 CHECK (type IN (0, 1, 2, 3)),
    target_language TEXT,                                -- NULL = 合并包/原文；语言 code = 单语言译文
    file_name       TEXT NOT NULL DEFAULT '',            -- 下载显示名（如 `项目 - 原文.txt`）
    stored_name     TEXT NOT NULL DEFAULT '',            -- exports/<oid>/ 下文件名（如 `o_….txt`）
    size_kb         INTEGER NOT NULL DEFAULT 0,          -- ceil(字节/1024)；只记录
    font_file_name   TEXT NOT NULL DEFAULT '',           -- 带字体版下载名（如 `项目 - 原文.fonts.txt`）
    font_stored_name TEXT NOT NULL DEFAULT '',           -- exports/<oid>/ 下带字体版文件名（如 `o_….fonts.txt`）
    font_size_kb     INTEGER NOT NULL DEFAULT 0,         -- 带字体版大小 KB（size_kb 仍是标准版）
    status          INTEGER NOT NULL DEFAULT 4,          -- 本地同步生成 → 恒 4 (SUCCEEDED)
    created_at      INTEGER NOT NULL,                    -- epoch ms
    dirty           INTEGER NOT NULL DEFAULT 1 CHECK (dirty IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_output_project ON output(pid, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_output_key ON output(pid, scope, type, target_language, created_at DESC);
"""

#: v3 output 表的 add-only 增列（2026-12-24 task-210；旧库按列缺失 ALTER 补齐）
_SCHEMA_V3_FONT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("font_file_name", "TEXT NOT NULL DEFAULT ''"),
    ("font_stored_name", "TEXT NOT NULL DEFAULT ''"),
    ("font_size_kb", "INTEGER NOT NULL DEFAULT 0"),
)

# ---------------------------------------------------------------------------
# task-231：旧库 output.type 的 CHECK 只有 (0, 1, 2) → PSD(3) 落库会 CHECK 失败。
# SQLite 不能 ALTER CHECK，只能重建表：output__v4（同列 + 放宽到 0/1/2/3）→ 拷数据 →
# DROP 旧表 → RENAME → 重建两个索引。幂等：只对 CHECK 不含 3 的旧表跑一次。
# ---------------------------------------------------------------------------
_SCHEMA_V3_OUTPUT_WIDEN = """
CREATE TABLE output__v4 (
    oid             TEXT PRIMARY KEY,
    pid             TEXT NOT NULL REFERENCES project(pid) ON DELETE CASCADE,
    scope           TEXT NOT NULL DEFAULT 'FULL' CHECK (scope IN ('FULL', 'CHAPTER')),
    chapter_id      TEXT,
    chapter_name    TEXT,
    type            INTEGER NOT NULL DEFAULT 0 CHECK (type IN (0, 1, 2, 3)),
    target_language TEXT,
    file_name       TEXT NOT NULL DEFAULT '',
    stored_name     TEXT NOT NULL DEFAULT '',
    size_kb         INTEGER NOT NULL DEFAULT 0,
    font_file_name   TEXT NOT NULL DEFAULT '',
    font_stored_name TEXT NOT NULL DEFAULT '',
    font_size_kb     INTEGER NOT NULL DEFAULT 0,
    status          INTEGER NOT NULL DEFAULT 4,
    created_at      INTEGER NOT NULL,
    dirty           INTEGER NOT NULL DEFAULT 1 CHECK (dirty IN (0, 1))
);
"""

_OUTPUT_TYPE_CHECK_RE = re.compile(
    r"CHECK\s*\(\s*type\s+IN\s*\(([^)]*)\)\s*\)", re.IGNORECASE
)


def _output_type_check_allows_psd(conn: sqlite3.Connection) -> bool:
    """旧库 output 表的 type CHECK 是否已允许 3（没有 CHECK 视为允许）。"""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'output'"
    ).fetchone()
    if row is None:
        return True
    match = _OUTPUT_TYPE_CHECK_RE.search(str(row[0] or ""))
    if match is None:
        return True
    return "3" in {part.strip() for part in match.group(1).split(",")}

# ---------------------------------------------------------------------------
# P0 本地自动化 add-only 增量：LLM 用量事件（**不改 user_version**）
# ---------------------------------------------------------------------------
# 依据 `15-client/本地自动化-调研-补充.md` §4.2 / §4.4（口径对齐 DSH token-meter）：
#   * `tok_out` **已含** `tok_reasoning`（reasoning ⊆ output，绝不重复累加）；
#   * Anthropic 的 `tok_uncached_in` = input_tokens（不含 cache 两项）；
#     OpenAI 的 `tok_uncached_in` = prompt_tokens − cached_tokens；
#   * 拿不到 usage → precision='unknown'，全部 0（**不估算成本**）；
#   * 失败/重试各记一条独立事件。
# 单价/成本（`cost`/`price_snapshot`）留 task-100；P0 只记 token 样本 + 最小查询。
_SCHEMA_ADDITIVE_LLM = """
CREATE TABLE IF NOT EXISTS llm_usage_event (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              INTEGER NOT NULL,                    -- 调用完成时刻（epoch ms）
    day             TEXT NOT NULL,                       -- 本地日期 YYYY-MM-DD
    run_id          TEXT,                                -- 自动化 run（P0 恒 NULL）
    page_id         TEXT,                                -- 页/文件 id（P0 恒 NULL）
    profile_id      TEXT NOT NULL DEFAULT 'legacy',      -- 模型商配置；老单配置 = 'legacy'
    provider        TEXT NOT NULL DEFAULT '',
    model           TEXT NOT NULL DEFAULT '',
    kind            TEXT NOT NULL DEFAULT 'other',       -- recognize | translate | detect | other
    ok              INTEGER NOT NULL DEFAULT 1 CHECK (ok IN (0, 1)),
    error_code      TEXT,
    tok_uncached_in INTEGER NOT NULL DEFAULT 0,
    tok_cache_read  INTEGER NOT NULL DEFAULT 0,
    tok_cache_write INTEGER NOT NULL DEFAULT 0,
    tok_out         INTEGER NOT NULL DEFAULT 0,          -- 含 reasoning
    tok_reasoning   INTEGER NOT NULL DEFAULT 0,          -- 仅展示/校验；不额外计费
    tok_total       INTEGER NOT NULL DEFAULT 0,
    precision       TEXT NOT NULL DEFAULT 'unknown'
                    CHECK (precision IN ('exact', 'partial', 'estimated', 'unknown')),
    latency_ms      INTEGER,
    reasoning_effort TEXT,                               -- 本次调用的推理档位（模型级）
    image_count     INTEGER,                             -- task-70：本次调用传入的图片数量；0=纯文本，NULL=旧事件未记录
    created_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_ts ON llm_usage_event(ts DESC);
CREATE INDEX IF NOT EXISTS idx_usage_day ON llm_usage_event(day);
CREATE INDEX IF NOT EXISTS idx_usage_profile ON llm_usage_event(profile_id, day);
CREATE INDEX IF NOT EXISTS idx_usage_model ON llm_usage_event(provider, model, day);
"""

# ---------------------------------------------------------------------------
# task-77 本地消耗记录 add-only：自动化任务级汇总（**不改 user_version**）
# ---------------------------------------------------------------------------
# 「消耗记录」页改为按自动化任务（run_id）一条合集展示。token/调用/图片数可从
# `llm_usage_event` 按 run_id 聚合；但「总页数 / 总框数 / 任务耗时 / run 状态」只在
# 自动化运行期（内存 RunState / step_stats）里，重启即丢 → 在 run 结束时落一条汇总：
#   * pages_total/pages_done/pages_failed = 任务计划页数 / 已处理页 / 失败页；
#   * boxes = 各步 step_stats.boxes 的最大值（同一批框会在多步重复统计，取最大避免重复累加）；
#   * step_stats_json = 各步统计的紧凑 JSON（Round24-E add-only 列；旧记录为 NULL = 未保存，
#     不按事件猜分步数量；旧库打开时由 migrate() 自动 ALTER 补列，不改 user_version）；
#   * elapsed_ms = 任务实际耗时（started_at → finished_at）；
#   * 无 LLM 调用（纯本地步骤）的新 run 也会有一条（tokens=0，页数/框数/耗时仍可展示）。
# 旧 run 没有本表数据：页数退回「有 LLM 调用记录的去重 page_id 数」，框数显示 —（不编造）。
_SCHEMA_ADDITIVE_LLM_RUN_SUMMARY = """
CREATE TABLE IF NOT EXISTS llm_run_summary (
    run_id          TEXT PRIMARY KEY,
    project_id      TEXT,
    status          TEXT NOT NULL DEFAULT '',            -- done | failed | cancelled
    pages_total     INTEGER,                             -- 任务总页数（files_total）
    pages_done      INTEGER,                             -- 已处理页（files_done）
    pages_failed    INTEGER,                             -- 失败页（files_failed）
    boxes           INTEGER,                             -- 各步 step_stats.boxes 的最大值
    step_stats_json TEXT,                                -- Round24-E：各步统计紧凑 JSON；NULL=旧记录未保存
    elapsed_ms      INTEGER,                             -- 任务实际耗时（started_at → finished_at）
    started_at      INTEGER,
    finished_at     INTEGER,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_run_finished ON llm_run_summary(finished_at DESC);
"""

# ---------------------------------------------------------------------------
# P1 嵌字字体数据集 add-only 增量：typeset_font（**不改 user_version**）
# ---------------------------------------------------------------------------
# 用户 15:51 / 15-client/嵌字字体-数据集.md（task-151）：
#   * 原文只有一份（source.content，多语言共享，不复制到本表）；
#   * 字体选择按目标语言独立：唯一键 `(slid, target_language)`；同一 source 的不同语言各存一行；
#   * 9 个 choice 字段 = 原字体文本/家族 key/dsig/auto + 字重 + 备选家族 key/dsig/字重/manual；
#     全默认空 choice 不落行（PUT 时删除该行，等价清空）；
#   * 删除语义：删 target（该语言）→ 删该语言行；删 source → 随 source CASCADE（及显式 delete）；
#     删 file/project → 随 source CASCADE；完结/只删文件（保留数据）→ **不动**；
#   * `pid` 冗余存（便于按项目/语言查/删）；target_id 不落库，由 `views.local_target_id(pid, lang)` 派生。
_SCHEMA_ADDITIVE_TYPESET_FONT = """
CREATE TABLE IF NOT EXISTS typeset_font (
    tlfid               TEXT PRIMARY KEY,                    -- tf_<ULID>
    pid                 TEXT NOT NULL REFERENCES project(pid) ON DELETE CASCADE,
    slid                TEXT NOT NULL REFERENCES source(slid) ON DELETE CASCADE,
    target_language     TEXT NOT NULL,                       -- 语言 code，如 zh-CN
    original_text       TEXT NOT NULL DEFAULT '',            -- 原字体文本（用户输入/自动带出）
    original_family_key TEXT,                                -- 原字体家族 key
    original_dsig       TEXT,                                -- 原字体 dsig
    original_auto       INTEGER NOT NULL DEFAULT 0 CHECK (original_auto IN (0, 1)),
    weight              TEXT NOT NULL DEFAULT 'R',           -- 原字体字重（L/R/M/B/H）
    replacement_family_key TEXT,                             -- 备选替换字体家族 key
    replacement_dsig    TEXT,                                -- 备选替换字体 dsig
    replacement_weight  TEXT,                                -- 备选字重
    replacement_manual  INTEGER NOT NULL DEFAULT 0 CHECK (replacement_manual IN (0, 1)),
    updated_at          INTEGER NOT NULL,
    dirty               INTEGER NOT NULL DEFAULT 1 CHECK (dirty IN (0, 1)),
    UNIQUE (slid, target_language)
);
CREATE INDEX IF NOT EXISTS idx_typeset_font_target ON typeset_font(pid, target_language);
CREATE INDEX IF NOT EXISTS idx_typeset_font_slid ON typeset_font(slid);
"""

# ---------------------------------------------------------------------------
# P1 客户端字库管理 add-only 增量：font_identity / font_scheme（**不改 user_version**）
# ---------------------------------------------------------------------------
# task-164（2026-12-23 19:14 用户「客户端侧边栏字库管理 + 本地字体目录设置」）：
#   * font_identity = 本地团队（固定 local-team）字体库：kind 1 原文字体 / 2 备选替换字体；
#     唯一键 (team_id, kind, family_key, weight_key, italic)（同 web：同名同字重同斜体幂等）；
#     dsig/fsig/ffp/gguard 只是备注，不做 hash 校验；无字体文件/路径/二进制。
#   * font_scheme = 字体替换方案（统一策略 strategy_json + 旧式 rules_json 原样保存）；
#     is_default 部分唯一索引 → 同一 team 至多一个默认方案。
#   * 字体目录 & 项目集字体勾选存 workspace_meta（key font_directory / font_selection）。
#   * 均为 CREATE TABLE/INDEX IF NOT EXISTS，旧库/`.demo` 打开自动补表；不改 user_version=3。
_SCHEMA_ADDITIVE_LOCAL_FONTS = """
CREATE TABLE IF NOT EXISTS font_identity (
    fiid            TEXT PRIMARY KEY,                    -- fi_<ULID>
    team_id         TEXT NOT NULL DEFAULT 'local-team',
    kind            INTEGER NOT NULL DEFAULT 1 CHECK (kind IN (1, 2)),
    target_language TEXT NOT NULL DEFAULT '',            -- kind=2: zh-CN / zh-TW / zh；kind=1: ''
    dsig            TEXT NOT NULL DEFAULT '',
    fsig            TEXT NOT NULL DEFAULT '',
    ffp             TEXT NOT NULL DEFAULT '',
    gguard          TEXT NOT NULL DEFAULT '',
    family          TEXT NOT NULL,
    family_ja       TEXT NOT NULL DEFAULT '',
    family_zh       TEXT NOT NULL DEFAULT '',
    family_key      TEXT NOT NULL DEFAULT '',
    aliases_json    TEXT NOT NULL DEFAULT '[]',
    ps_names_json   TEXT NOT NULL DEFAULT '[]',
    ps_keys_json    TEXT NOT NULL DEFAULT '[]',
    vendor_key      TEXT NOT NULL DEFAULT '',
    product         TEXT NOT NULL DEFAULT '',
    taxonomy        INTEGER NOT NULL DEFAULT 0,
    kana_class      INTEGER NOT NULL DEFAULT 0,
    script_scope    INTEGER NOT NULL DEFAULT 0,
    weights_json    TEXT NOT NULL DEFAULT '[]',
    weight_key      TEXT NOT NULL DEFAULT 'R',
    weight_min      INTEGER NOT NULL DEFAULT 0,
    weight_max      INTEGER NOT NULL DEFAULT 0,
    italic          INTEGER NOT NULL DEFAULT 0 CHECK (italic IN (0, 1)),
    style           TEXT NOT NULL DEFAULT '',
    versions_json   TEXT NOT NULL DEFAULT '[]',
    license_note    TEXT NOT NULL DEFAULT '',
    source          INTEGER NOT NULL DEFAULT 2,
    source_note     TEXT NOT NULL DEFAULT '',
    status          INTEGER NOT NULL DEFAULT 1,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL,
    UNIQUE (team_id, kind, family_key, weight_key, italic)
);
CREATE INDEX IF NOT EXISTS idx_font_identity_team_kind ON font_identity(team_id, kind, status);
CREATE INDEX IF NOT EXISTS idx_font_identity_target ON font_identity(team_id, kind, target_language);
CREATE INDEX IF NOT EXISTS idx_font_identity_family ON font_identity(family_key);

CREATE TABLE IF NOT EXISTS font_scheme (
    fschid           TEXT PRIMARY KEY,                   -- fs_<ULID>
    team_id          TEXT NOT NULL DEFAULT 'local-team',
    project_set_id   TEXT NOT NULL DEFAULT '',           -- task-262：'' = 团队级；非空 = 项目集专属方案
    name             TEXT NOT NULL,
    slug             TEXT NOT NULL DEFAULT '',
    description      TEXT NOT NULL DEFAULT '',
    target_language  TEXT NOT NULL DEFAULT '',
    status           INTEGER NOT NULL DEFAULT 1,
    is_default       INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
    default_strategy TEXT NOT NULL DEFAULT 'map_by_weight',
    strategy_json    TEXT NOT NULL DEFAULT '{}',
    rules_json       TEXT NOT NULL DEFAULT '[]',
    scope_json       TEXT NOT NULL DEFAULT '{}',
    origin_json      TEXT NOT NULL DEFAULT '{}',
    stats_json       TEXT NOT NULL DEFAULT '{}',
    version          INTEGER NOT NULL DEFAULT 1,
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_font_scheme_team ON font_scheme(team_id, status);
-- task-262：默认方案唯一性改为**按作用域**（团队 / 各项目集各自一个默认）：
--   `idx_font_scheme_scope_default ON font_scheme(team_id, project_set_id) WHERE is_default = 1`
--   在 `migrate()` 里「补 project_set_id 列之后」创建（旧库先补列；旧 index 同处删掉）。

-- task-259：假名 family → 配套汉字 family（family 级 1:1；可无）
--   * 键 = family_key（不是 fiid）：family 的字重记录 2–5 条，增删字重 / 重导入不影响配对；
--     与 typeset_font.original_family_key（1|<family_key>|n）、norm_family 同口径。
--   * kanji_family_key = '' → 未配（等价于没行）；配了但汉字 family 不在库 → 读侧给 status="missing"。
--   * weight_map_json：可选逐档覆盖（{"M":"B"}）；{} = 按 L/R/M/B/H 同档自动对齐（缺档跳过）。
--   * 无外键（与 font_identity 的 family_key 松耦合）：删汉字 family 时保留本行 → UI「缺少汉字字体」。
CREATE TABLE IF NOT EXISTS font_kana_pair (
    team_id          TEXT NOT NULL DEFAULT 'local-team',
    kana_family_key  TEXT NOT NULL,
    kanji_family_key TEXT NOT NULL DEFAULT '',
    weight_map_json  TEXT NOT NULL DEFAULT '{}',
    note             TEXT NOT NULL DEFAULT '',
    source           INTEGER NOT NULL DEFAULT 2,
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL,
    PRIMARY KEY (team_id, kana_family_key)
);
CREATE INDEX IF NOT EXISTS idx_font_kana_pair_kanji ON font_kana_pair(team_id, kanji_family_key);
"""


# ---------------------------------------------------------------------------
# P1 电子书导入 add-only 增量：chapter（**不改 user_version**）
# ---------------------------------------------------------------------------
# task-190（2026-12-24 用户「双端：epub/pdf 导入并新建项目；按文件已有章节同步创建章节」）：
#   * 客户端之前没有章节（`/local/v1/projects/{pid}/chapters` 恒 []）；本表是 add-only 新表；
#   * 语义照网页版 `app/models/chapter.py`：
#       - `start_file_id` 锚点 + 「锚点页序 → 下一章锚点」确定章节页区间；
#       - `type`：0=AUTO（1=EXTRA 2=COVER 3=TOC 4=PROLOGUE 5=END 6=AFTERWORD 7=OTHER，同 web）；
#       - `seq`：AUTO 从 1 起（电子书导入 = 选中章在导入结果中的 1..n）；
#       - `custom_name` 优先作显示名（电子书章标题写入这里；空则 AUTO → 「第N话」）；
#       - 唯一索引 `(project_id, start_file_id)`：一个锚点图只能属于一个章节（同 web）。
#   * `thumbnail` 预留（本地暂无缩略图，恒 ''）；`dirty` 为将来上传同步预留。
# 旧库（v1/v2/v3 无 chapter）打开 → 本脚本自动补表；`DELETE file` 经 FK 级联删章节（同 web R7）。


def ensure_font_tables(db: "Database") -> None:
    """task-298：幂等确保本地字体三表（font_identity / font_scheme / font_kana_pair）存在。

    转换/导入等不走完整建库流程的旧库调用；不改 user_version，只 CREATE IF NOT EXISTS。
    """
    conn = getattr(db, "conn", None)
    if conn is None and hasattr(db, "connection"):
        conn = db.connection()
    if conn is None:
        return
    try:
        conn.executescript(_SCHEMA_ADDITIVE_LOCAL_FONTS)
        if "project_set_id" not in _table_columns(conn, "font_scheme"):
            conn.execute("ALTER TABLE font_scheme ADD COLUMN project_set_id TEXT NOT NULL DEFAULT ''")
        conn.commit()
    except Exception:  # noqa: BLE001 - 建表失败由后续写入报错，转换主流程有其他容错
        pass

_SCHEMA_ADDITIVE_CHAPTERS = """
CREATE TABLE IF NOT EXISTS chapter (
    chapter_id    TEXT PRIMARY KEY,                    -- c_<ULID>（本地 ID 形态，非 ObjectId）
    project_id    TEXT NOT NULL REFERENCES project(pid) ON DELETE CASCADE,
    type          INTEGER NOT NULL DEFAULT 0,          -- ChapterType：0=AUTO … 7=OTHER（同 web）
    seq           INTEGER NOT NULL DEFAULT 1,          -- AUTO：1..n；非 AUTO：0
    custom_name   TEXT NOT NULL DEFAULT '',            -- 用户/电子书章标题；空 → 默认显示名
    start_file_id TEXT NOT NULL REFERENCES file(fid) ON DELETE CASCADE,
    thumbnail     TEXT NOT NULL DEFAULT '',            -- 预留（同 web 字段；本地恒 ''）
    create_time   INTEGER NOT NULL,                    -- epoch ms
    edit_time     INTEGER NOT NULL,                    -- epoch ms
    dirty         INTEGER NOT NULL DEFAULT 1 CHECK (dirty IN (0, 1)),
    UNIQUE (project_id, start_file_id)
);
CREATE INDEX IF NOT EXISTS idx_chapter_project ON chapter(project_id, seq, create_time);
"""


# ---------------------------------------------------------------------------
# task-226 add-only 增量：upload_batch（多图上传的页序占位；**不改 user_version**）
# ---------------------------------------------------------------------------
# FilePond 会并发 POST 每一张图（maxParallelUploads=5），`page_rank = MAX+1` 只能按
# **到达顺序**分配 → 21 张图落库顺序随机（用户报的 bug）。前端把同一次选择/拖入的文件
# 按**自然文件名序**排好，随每个请求带 `upload_batch` / `upload_index` / `upload_count`；
# 后端在第一次见到某批时，在同一个 `BEGIN IMMEDIATE` 事务里登记「预留的 page_rank 区间」：
#   * base_rank = max(当前 MAX(page_rank)+1, 已登记批次的 max(base_rank+file_count))
#     → 同批并发请求各自拿 base_rank + upload_index（到达顺序无关）；
#       不同批按**首次到达**的顺序依次排后（前端保证一批传完再开始下一批）。
#   * 被跳过 / 被拒 / 失败 的 index 会在区间里留下空洞 —— page_rank **不需要连续**，
#     所有读取都走 `ORDER BY COALESCE(page_rank, 2147483647), sort_name, name`；
#     下一批从区间末尾继续，不回填空洞（避免并发下挪动别人的页序）。
#   * 批次行保留 24h（`created_at` 清理）——晚到的重试仍拿到同一个 base_rank。
_SCHEMA_ADDITIVE_UPLOAD_BATCH = """
CREATE TABLE IF NOT EXISTS upload_batch (
    pid          TEXT NOT NULL REFERENCES project(pid) ON DELETE CASCADE,
    batch_id     TEXT NOT NULL,
    base_rank    INTEGER NOT NULL,                      -- 本批第 1 张（index=0）的 page_rank
    file_count   INTEGER NOT NULL,                      -- 本批文件数（前端 upload_count）
    created_at   INTEGER NOT NULL,                      -- epoch ms（24h 后清理）
    PRIMARY KEY (pid, batch_id)
);
CREATE INDEX IF NOT EXISTS idx_upload_batch_created ON upload_batch(created_at);
"""


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}  # noqa: S608


def now_ms() -> int:
    """当前时间（epoch 毫秒）。"""
    return int(time.time() * 1000)


class Database:
    """单连接 + 进程内写锁（"单写者"纪律），WAL 让读不阻塞写。

    FastAPI 的同步端点跑在线程池里，因此连接必须 `check_same_thread=False`，
    所有访问都经过本类的一把 `RLock` 串行化 —— 这正是离线工作区 §1.3 要求的
    "一个写连接串行化 + 多读连接"在 P0 的最简正确实现。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = sqlite3.connect(
            str(self.path),
            check_same_thread=False,
            timeout=5.0,
            isolation_level=None,  # 手动 BEGIN，避免隐式事务
        )
        self._conn.row_factory = sqlite3.Row
        self._configure()
        self._check_integrity()
        self.migrate()

    # -- 生命周期 ----------------------------------------------------------
    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise DatabaseError("数据库连接已关闭")
        return self._conn

    def _configure(self) -> None:
        cur = self.conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    def _check_integrity(self) -> None:
        row = self.conn.execute("PRAGMA quick_check").fetchone()
        result = (row[0] if row else "unknown") or "unknown"
        if str(result).lower() != "ok":
            raise DatabaseCorruptError(f"SQLite quick_check 失败: {result} ({self.path})")

    @property
    def schema_version(self) -> int:
        return int(self.conn.execute("PRAGMA user_version").fetchone()[0])

    def migrate(self) -> None:
        with self._lock:
            version = self.schema_version
            if version > SCHEMA_VERSION:
                raise DatabaseVersionError(
                    f"库文件 schema v{version} 高于本程序支持的 v{SCHEMA_VERSION}，请升级客户端"
                )
            if version < 1:
                self.conn.executescript(_SCHEMA_V1)
                self.conn.execute("PRAGMA user_version=1")
                version = 1
            # P1 add-only 增量（幂等；建 translation 表）
            self.conn.executescript(_SCHEMA_ADDITIVE_V1)
            # v2：translation 增加校对 / 选定列（旧库 ALTER；新库同样走一遍，幂等）
            existing_cols = _table_columns(self.conn, "translation")
            for column, ddl in _SCHEMA_V2_COLUMNS:
                if column not in existing_cols:
                    self.conn.execute(f"ALTER TABLE translation ADD COLUMN {column} {ddl}")  # noqa: S608
            # v3：output 表（本地导出记录；幂等建表 / 建索引）
            self.conn.executescript(_SCHEMA_V3)
            # 2026-12-24 task-210：旧库 output 表 add-only 补「带字体版」3 列（幂等）
            existing_output_cols = _table_columns(self.conn, "output")
            for column, ddl in _SCHEMA_V3_FONT_COLUMNS:
                if column not in existing_output_cols:
                    self.conn.execute(f"ALTER TABLE output ADD COLUMN {column} {ddl}")  # noqa: S608
            # task-231：旧库 output 表 type CHECK 只有 (0,1,2) → 重建表放宽到含 PSD(3)
            # （幂等：CHECK 已含 3 的库不动；SQLite 不能 ALTER CHECK，只能重建 + 拷数据）
            if not _output_type_check_allows_psd(self.conn):
                self._widen_output_type_check()
            # P0 本地自动化 add-only：llm_usage_event（幂等建表；不改 user_version）
            self.conn.executescript(_SCHEMA_ADDITIVE_LLM)
            # task-70：llm_usage_event add-only 增加 image_count（旧库 ALTER；旧事件保持 NULL=
            # 当时未记录，不要当 0）。不改 user_version。
            if "image_count" not in _table_columns(self.conn, "llm_usage_event"):
                self.conn.execute("ALTER TABLE llm_usage_event ADD COLUMN image_count INTEGER")
            # task-77：自动化任务级汇总表（add-only；旧库幂等补表；不改 user_version）
            self.conn.executescript(_SCHEMA_ADDITIVE_LLM_RUN_SUMMARY)
            # Round24-E：旧库 llm_run_summary add-only 补 step_stats_json（分步统计；NULL=旧记录未保存）。
            # 新库已在 CREATE TABLE 里；旧库只 ALTER 加列，不改 user_version。
            if "step_stats_json" not in _table_columns(self.conn, "llm_run_summary"):
                self.conn.execute("ALTER TABLE llm_run_summary ADD COLUMN step_stats_json TEXT")
            # P1 嵌字字体数据集 add-only：typeset_font（幂等建表/建索引；不改 user_version）
            self.conn.executescript(_SCHEMA_ADDITIVE_TYPESET_FONT)
            # P1 客户端字库管理 add-only：font_identity / font_scheme（幂等；不改 user_version）
            self.conn.executescript(_SCHEMA_ADDITIVE_LOCAL_FONTS)
            # task-262：font_scheme 增加 project_set_id（旧库 ALTER；新库已在 CREATE TABLE 里），
            # 默认方案唯一索引从「每 team 一个」改为「每 (team, project_set_id) 一个」。
            if "project_set_id" not in _table_columns(self.conn, "font_scheme"):
                self.conn.execute(
                    "ALTER TABLE font_scheme ADD COLUMN project_set_id TEXT NOT NULL DEFAULT ''"
                )
            self.conn.execute("DROP INDEX IF EXISTS idx_font_scheme_one_default")
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_font_scheme_scope_default "
                "ON font_scheme(team_id, project_set_id) WHERE is_default = 1"
            )
            # P1 电子书导入 add-only：chapter 表（task-190；幂等补表/索引；不改 user_version）
            self.conn.executescript(_SCHEMA_ADDITIVE_CHAPTERS)
            # task-226 add-only：upload_batch（多图上传页序占位；幂等补表；不改 user_version）
            self.conn.executescript(_SCHEMA_ADDITIVE_UPLOAD_BATCH)
            # task-305 add-only：source.text_direction（手动横竖排：NULL=自动跟随框 bbox；
            # 'horizontal' / 'vertical' = 用户在嵌字模式点「切换为横排/竖排」持久化的方向）。
            # 旧库幂等 ALTER；不改 user_version（add-only 列，NULL 默认=旧行为）。
            if "text_direction" not in _table_columns(self.conn, "source"):
                self.conn.execute("ALTER TABLE source ADD COLUMN text_direction TEXT")
                self.conn.commit()
            if version < SCHEMA_VERSION:
                self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self.set_meta("schema_version", str(SCHEMA_VERSION), touch=False)
            self.set_meta("last_opened_at", str(now_ms()), touch=False)
            self.set_meta("storage_root", str(self.path.parent), touch=False)
            self.conn.commit()

    def _widen_output_type_check(self) -> None:
        """重建 output 表把 type CHECK 从 (0,1,2) 放宽到 (0,1,2,3)（task-231）。

        SQLite 不支持 ALTER CHECK；这里用 output__v4 新表 → 拷全部行 → 删旧表 → 改名 →
        重建索引（都在一个 BEGIN IMMEDIATE 事务里；失败整体回滚，旧数据不丢）。
        保留列顺序 / 默认值 / FK / 其它 CHECK（scope、dirty）不变。
        """
        columns = (
            "oid, pid, scope, chapter_id, chapter_name, type, target_language, "
            "file_name, stored_name, size_kb, font_file_name, font_stored_name, "
            "font_size_kb, status, created_at, dirty"
        )
        with self.transaction() as conn:
            conn.execute("DROP TABLE IF EXISTS output__v4")
            conn.execute(_SCHEMA_V3_OUTPUT_WIDEN)
            conn.execute(f"INSERT INTO output__v4 ({columns}) SELECT {columns} FROM output")  # noqa: S608
            conn.execute("DROP TABLE output")
            conn.execute("ALTER TABLE output__v4 RENAME TO output")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_output_project ON output(pid, created_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_output_key "
                "ON output(pid, scope, type, target_language, created_at DESC)"
            )

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # -- 事务 --------------------------------------------------------------
    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """写事务：`BEGIN IMMEDIATE` 立刻拿写锁，失败则整体回滚。"""
        with self._lock:
            conn = self.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.rollback()
                raise
            else:
                conn.commit()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self.conn

    # -- 便捷查询 ----------------------------------------------------------
    def query_all(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self.read() as conn:
            return list(conn.execute(sql, params).fetchall())

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self.read() as conn:
            return conn.execute(sql, params).fetchone()

    def count(self, table: str) -> int:
        row = self.query_one(f"SELECT COUNT(*) AS n FROM {table}")  # noqa: S608 - table 来自内部常量
        return int(row["n"]) if row else 0

    # -- workspace_meta ----------------------------------------------------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.query_one("SELECT value FROM workspace_meta WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_meta(self, key: str, value: str, *, touch: bool = True) -> None:
        with self._lock:
            if touch:
                self.conn.execute(
                    "INSERT INTO workspace_meta(key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (key, value, now_ms()),
                )
            else:
                self.conn.execute(
                    "INSERT INTO workspace_meta(key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value, now_ms()),
                )

    def delete_meta(self, key: str) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM workspace_meta WHERE key = ?", (key,))

    def stats(self) -> dict[str, int]:
        return {
            "projects": self.count("project"),
            "files": self.count("file"),
            "boxes": self.count("source"),
            "images": self.count("image_object"),
        }
