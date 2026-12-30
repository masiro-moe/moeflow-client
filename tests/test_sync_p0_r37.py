# -*- coding: utf-8 -*-
"""Round37 客户端同步 P0 回归（2026-12-30）：

1. typeset_font 映射按本地 slid（不依赖 source.sid）+ UPSERT 兜底：
   - 只读镜像（source.sid=NULL + online_source_map）已有 typeset 行时连续 pull 不再 UNIQUE；
   - 更新/删除/本地 dirty 保护/本地独有 source 保留；
   - source.sid 与 online_source_map 混合；转换副本 online_conv_source_map（旧数据 sync_enabled=1）；
2. 分页：pull 按 limit=100 翻完 203 文件（旧代码 limit=1000 被截到 100 → 只同步前 100）；
3. 降频：只读镜像仅在线工作区活跃时自动轮询；自动全量最小间隔合并；并发去重；
   apply 失败长退避 + 同一快照熔断（不再无限重拉全量）；TTL 默认值在 test_pull_sync_probe.py 覆盖。
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

from moeflow_client.config import ServerConfig
from moeflow_client.db import Database
from moeflow_client.ids import PREFIX_FILE, PREFIX_PROJECT, PREFIX_SOURCE, new_id
from moeflow_client.upload import online_actions as oa
from moeflow_client.upload import online_bridge as ob
from moeflow_client.upload.journal import JournalStore
from moeflow_client.upload.project_map import ensure_uploaded_local_column
from moeflow_client.upload.pull_sync import PullSyncManager

TS = 1700000000000


class Clock:
    def __init__(self, t: float = 1700000000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, ms: int) -> None:
        self.t += ms / 1000.0


class PullRemote:
    """可编程 mock 线上：文件/来源/类型设置/项目指纹；files 按 limit（服务端上限 100）分页。"""

    def __init__(
        self, *, files: int = 1, sources_per_file: int = 1, targets: int = 1,
        with_signal: bool = True, typeset: list[dict[str, Any]] | None = None,
        cap: int = 100, ignore_page: bool = False,
    ):
        self.file_ids = [f"of{i:03d}" for i in range(files)]
        self.source_ids = [[f"os{i * sources_per_file + j:03d}" for j in range(sources_per_file)] for i in range(files)]
        self.target_ids = [f"ot{k + 1}" for k in range(targets)]
        self.target_langs = ["zh-CN", "zh-TW", "en"][:targets]
        self.with_signal = with_signal
        self.edit_time = "2026-12-30T00:00:00"
        self.name = "线上项目"
        self.typeset = [dict(x) for x in (typeset or [])]
        self.source_contents = {osid: f"线上原文{osid}" for row in self.source_ids for osid in row}
        self.cap = cap
        self.ignore_page = ignore_page
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.block_entered: threading.Event | None = None
        self.block_release: threading.Event | None = None
        self.block_first_project_get = False

    def fetch(self, method: str, path: str, params: dict[str, Any] | None = None, json_body: Any = None) -> Any:
        params = dict(params or {})
        self.calls.append((method, path, params))
        if self.block_first_project_get and path == "/v1/projects/srvp":
            self.block_first_project_get = False
            if self.block_entered is not None:
                self.block_entered.set()
            if self.block_release is not None:
                self.block_release.wait(5)
        if path == "/v1/projects/srvp":
            proj: dict[str, Any] = {"id": "srvp", "name": self.name, "intro": "", "source_language": {"code": "ja"}, "status": 0}
            if self.with_signal:
                proj.update({
                    "edit_time": self.edit_time,
                    "source_count": sum(len(x) for x in self.source_ids),
                    "translated_source_count": 0, "checked_source_count": 0,
                    "target_count": len(self.target_ids),
                })
            return proj
        if path == "/v1/projects/srvp/targets":
            return [{"id": tid, "language": {"code": lang}} for tid, lang in zip(self.target_ids, self.target_langs)]
        if path == "/v1/projects/srvp/chapters":
            return {"data": []}
        if path == "/v1/projects/srvp/files":
            limit = min(int(params.get("limit") or 30), self.cap)
            page = 1 if self.ignore_page else int(params.get("page") or 1)
            start = (page - 1) * limit
            return [
                {"id": fid, "name": f"{fid}.jpg", "type": 2, "page_rank": i}
                for i, fid in enumerate(self.file_ids[start:start + limit], start=start)
            ]
        if path.startswith("/v1/files/") and path.endswith("/sources"):
            ofid = path.split("/")[3]
            idx = self.file_ids.index(ofid)
            return [
                {
                    "id": osid, "content": self.source_contents.get(osid, f"线上原文{osid}"),
                    "x": 0.1, "y": 0.2, "vertices": [], "position_type": 1, "machine": False,
                    "my_translation": None,
                }
                for osid in self.source_ids[idx]
            ]
        if path == "/v1/projects/srvp/typeset-fonts":
            tid = params.get("target_id")
            return {"items": [dict(x) for x in self.typeset if str(x.get("target_id")) == str(tid)]}
        raise AssertionError(f"unexpected {method} {path} {params}")


def _tf_local(text: str = "本地旧字", *, fam: str = "famLocal", rep: str = "repLocal", dirty: int = 0) -> dict[str, Any]:
    return {
        "original_text": text, "original_family_key": fam, "original_dsig": None, "original_auto": 0,
        "weight": "R", "replacement_family_key": rep, "replacement_dsig": None, "replacement_weight": "R",
        "replacement_manual": 0, "dirty": int(dirty),
    }


def _tf_item(osid: str, text: str = "线上原字", *, target: str = "ot1") -> dict[str, Any]:
    return {
        "id": f"tf_remote_{osid}", "source_id": osid, "target_id": target, "original_text": text,
        "original_family_key": "famA", "original_dsig": "dsA", "original_auto": True, "weight": "M",
        "replacement_family_key": "famB", "replacement_dsig": "dsB", "replacement_weight": "R",
        "replacement_manual": True,
    }


def _seed(
    tmp_path: Path,
    remote: PullRemote,
    *,
    kind: str = "mirror",
    existing_typeset: list[dict[str, Any]] | None = None,
    uploaded_local: int | None = None,
    source_sid: bool | None = None,
    file_sid: bool | None = None,
    write_journal: bool = False,
    sync_enabled: int = 0,
    clock: Clock | None = None,
    **mgr_kw: Any,
):
    """构造本地项目 + 映射（mirror / upload / convert）。返回 (db, pid, mgr, osid→slid)。"""
    db = Database(tmp_path / "app.db")
    ob.ensure_tables(db)
    ensure_uploaded_local_column(db)
    oa.ensure_tables(db)  # origin_online_pid / sync_enabled 等 add-only 列
    pid = new_id(PREFIX_PROJECT)
    if kind == "convert":
        mode, sid, up = "local_only", None, 0
    elif kind == "upload":
        mode, sid, up = "mirrored", "srvp", 1 if uploaded_local is None else int(uploaded_local)
    else:
        mode, sid, up = "mirrored", "srvp", 0 if uploaded_local is None else int(uploaded_local)
    if source_sid is None:
        source_sid = kind == "upload"
    if file_sid is None:
        file_sid = kind == "upload"
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty, uploaded_local) "
            "VALUES (?, ?, ?, '', 'ja', ?, ?, ?, ?, 0, ?)",
            (pid, sid, "本地项目", __import__("json").dumps(remote.target_langs), mode, TS, TS, up),
        )
        if kind == "convert":
            conn.execute("UPDATE project SET origin_online_pid = 'srvp', sync_enabled = ?, converted_at = ? WHERE pid = ?", (int(sync_enabled), TS, pid))
        else:
            conn.execute("INSERT OR REPLACE INTO online_project_map(online_pid, local_pid, created_at, updated_at) VALUES ('srvp', ?, ?, ?)", (pid, TS, TS))
    slid_by_osid: dict[str, str] = {}
    for i, ofid in enumerate(remote.file_ids):
        lfid = new_id(PREFIX_FILE)
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, page_rank, created_at, updated_at, dirty) "
                "VALUES (?, ?, ?, '', ?, 2, ?, '', ?, ?, ?, 0)",
                (lfid, ofid if file_sid else None, pid, f"{ofid}.jpg", f"{ofid}.jpg", i, TS, TS),
            )
            if kind == "convert":
                conn.execute("INSERT OR REPLACE INTO online_conv_file_map(owner_pid, online_fid, local_fid, created_at) VALUES (?, ?, ?, ?)", (pid, ofid, lfid, TS))
            else:
                conn.execute("INSERT OR REPLACE INTO online_file_map(online_fid, local_fid, online_pid, created_at) VALUES (?, ?, 'srvp', ?)", (ofid, lfid, TS))
        for rank, osid in enumerate(remote.source_ids[i]):
            slid = new_id(PREFIX_SOURCE)
            slid_by_osid[osid] = slid
            with db.transaction() as conn:
                conn.execute(
                    "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) "
                    "VALUES (?, ?, ?, ?, ?, 0.1, 0.2, '[]', 1, 0, 0, 'local', 0, ?, 0)",
                    (slid, osid if source_sid else None, lfid, rank, f"本地原文{osid}", TS),
                )
                if kind == "convert":
                    conn.execute(
                        "INSERT OR REPLACE INTO online_conv_source_map(owner_pid, online_sid, local_slid, online_fid, created_at) VALUES (?, ?, ?, ?, ?)",
                        (pid, osid, slid, ofid, TS),
                    )
                else:
                    conn.execute(
                        "INSERT OR REPLACE INTO online_source_map(online_sid, local_slid, online_fid, created_at) VALUES (?, ?, ?, ?)",
                        (osid, slid, ofid, TS),
                    )
    for row in existing_typeset or []:
        osid = str(row["osid"])
        slid = slid_by_osid[osid]
        fields = row.get("fields") or _tf_local()
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_dsig, original_auto, weight, replacement_family_key, replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"tf_local_{osid}", pid, slid, row.get("target_language", "zh-CN"),
                    fields.get("original_text", ""), fields.get("original_family_key"), fields.get("original_dsig"),
                    int(fields.get("original_auto") or 0), fields.get("weight", "R"), fields.get("replacement_family_key"),
                    fields.get("replacement_dsig"), fields.get("replacement_weight"), int(fields.get("replacement_manual") or 0),
                    TS, int(fields.get("dirty") or 0),
                ),
            )
    if write_journal:
        JournalStore(str(tmp_path)).save(
            {
                "version": 1, "upid": "up_x", "pid": pid, "state": "succeeded", "stage": "sealed",
                "dest": {"target_languages": list(remote.target_langs)},
                "server": {"project_id": "srvp", "sealed": True, "target_ids": {lang: tid for lang, tid in zip(remote.target_langs, remote.target_ids)}},
            },
            now_ms=TS,
        )
    mgr = PullSyncManager(
        db=db, data_dir=str(tmp_path),
        server=ServerConfig(url="http://mock", token="t", api_prefix=""),
        fetch=remote.fetch, clock=clock, **mgr_kw,
    )
    return db, pid, mgr, slid_by_osid


def _tf_rows(db: Database, pid: str, lang: str = "zh-CN") -> dict[str, dict[str, Any]]:
    return {str(r["slid"]): dict(r) for r in db.query_all("SELECT * FROM typeset_font WHERE pid = ? AND target_language = ?", (pid, lang))}


# ---------------------------------------------------------------------------
# 1) P0-1 typeset 映射
# ---------------------------------------------------------------------------
def test_typeset_pull_mirror_existing_rows_no_unique_and_cursor_advances(tmp_path: Path, caplog):
    remote = PullRemote(files=1, sources_per_file=2, typeset=[
        _tf_item("os000", "线上原字第1版"), _tf_item("os001", "线上原字第2版"),
    ])
    db, pid, mgr, slids = _seed(
        tmp_path, remote, kind="mirror",
        existing_typeset=[{"osid": "os000", "target_language": "zh-CN", "fields": _tf_local("本地旧字")}],
        min_full_interval_ms=0,
    )
    with caplog.at_level(logging.WARNING, logger="moeflow_client.pull_sync"):
        r1 = mgr.pull(pid)
    assert r1["ok"] is True and r1["changed"] is True
    st1 = mgr.status(pid)
    assert st1["state"] == "synced" and st1["full_pull_count"] == 1 and st1["remote_cursor"] and st1["version"] == 1
    rows = _tf_rows(db, pid)
    assert set(rows) == {slids["os000"], slids["os001"]}
    # 已有行原地更新（tlfid 不变），没有新建第二行
    assert rows[slids["os000"]]["tlfid"] == "tf_local_os000"
    assert rows[slids["os000"]]["original_text"] == "线上原字第1版" and rows[slids["os000"]]["dirty"] == 0
    assert rows[slids["os001"]]["original_text"] == "线上原字第2版" and rows[slids["os001"]]["dirty"] == 0
    cursor1 = st1["remote_cursor"]

    # 第二次 pull：线上 typeset 变化 + project.edit_time 推进 → 全量成功应用，不再 UNIQUE
    remote.edit_time = "2026-12-30T00:01:00"
    remote.typeset = [_tf_item("os000", "线上原字第1版-改"), _tf_item("os001", "线上原字第2版-改")]
    r2 = mgr.pull(pid)
    assert r2["ok"] is True and r2["changed"] is True and r2["full_pull"] is True
    st2 = mgr.status(pid)
    assert st2["full_pull_count"] == 2 and st2["version"] == 2 and st2["remote_cursor"] != cursor1
    assert st2["state"] == "synced" and st2["last_error"] is None
    assert st2["failed_full_count"] == 0 and st2["last_apply_error"] is None
    texts = {str(r["slid"]): r["original_text"] for r in db.query_all("SELECT slid, original_text FROM typeset_font WHERE pid = ?", (pid,))}
    assert texts == {slids["os000"]: "线上原字第1版-改", slids["os001"]: "线上原字第2版-改"}
    assert "UNIQUE" not in caplog.text and "pull sync failed" not in caplog.text


def test_typeset_pull_mirror_delete_dirty_protection_and_local_only_rows(tmp_path: Path):
    remote = PullRemote(files=1, sources_per_file=2, typeset=[_tf_item("os000", "线上原字")])
    db, pid, mgr, slids = _seed(
        tmp_path, remote, kind="mirror",
        existing_typeset=[
            {"osid": "os000", "target_language": "zh-CN", "fields": _tf_local("旧1")},
            {"osid": "os001", "target_language": "zh-CN", "fields": _tf_local("旧2", dirty=1)},
        ],
        min_full_interval_ms=0,
    )
    # 本地独有 source（未映射线上；如本地新建框尚未上推）+ typeset 行 → 不应被线上删除逻辑误删
    local_only_slid, local_only_tf = "s_local_only_r37", "tf_local_only_r37"
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) "
            "VALUES (?, NULL, (SELECT fid FROM file WHERE pid = ? LIMIT 1), 99, '本地独有', 0.1, 0.2, '[]', 1, 0, 0, 'local', 0, ?, 0)",
            (local_only_slid, pid, TS),
        )
        conn.execute(
            "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_dsig, original_auto, weight, replacement_family_key, replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) "
            "VALUES (?, ?, ?, 'zh-CN', '本地独有原字', 'famL', NULL, 0, 'R', 'repL', NULL, 'R', 0, ?, 0)",
            (local_only_tf, pid, local_only_slid, TS),
        )
    r1 = mgr.pull(pid)
    assert r1["ok"] is True
    rows = _tf_rows(db, pid)
    assert rows[slids["os000"]]["original_text"] == "线上原字"
    # os001 线上已无 typeset，但本地 dirty=1 → 保留
    assert rows[slids["os001"]]["original_text"] == "旧2" and rows[slids["os001"]]["dirty"] == 1
    # 本地独有 source 的行保留
    assert rows[local_only_slid]["original_text"] == "本地独有原字"

    # 清除 os001 dirty + 线上内容变化（cursor 变化）→ 线上已无的 os001 行被删；本地独有仍保留
    with db.transaction() as conn:
        conn.execute("UPDATE typeset_font SET dirty = 0 WHERE slid = ?", (slids["os001"],))
    remote.edit_time = "2026-12-30T00:01:00"
    remote.typeset = [_tf_item("os000", "线上原字-改")]
    r2 = mgr.pull(pid)
    assert r2["ok"] is True
    rows2 = _tf_rows(db, pid)
    assert slids["os001"] not in rows2
    assert rows2[slids["os000"]]["original_text"] == "线上原字-改"
    assert local_only_slid in rows2 and rows2[local_only_slid]["original_text"] == "本地独有原字"

    # 本地 dirty 且线上值不同 → 保护本地、不计覆盖，计入 protected
    with db.transaction() as conn:
        conn.execute("UPDATE typeset_font SET original_text = '本地未推', dirty = 1 WHERE slid = ?", (slids["os000"],))
    remote.edit_time = "2026-12-30T00:02:00"
    remote.typeset = [_tf_item("os000", "线上新值")]
    r3 = mgr.pull(pid)
    assert r3["ok"] is True and r3.get("protected", 0) >= 1
    row = db.query_one("SELECT original_text, dirty FROM typeset_font WHERE slid = ?", (slids["os000"],))
    assert row["original_text"] == "本地未推" and row["dirty"] == 1


def test_typeset_pull_mixed_source_sid_and_online_source_map(tmp_path: Path):
    remote = PullRemote(files=1, sources_per_file=2, typeset=[
        _tf_item("os000", "线上A"), _tf_item("os001", "线上B"),
    ])
    db, pid, mgr, slids = _seed(
        tmp_path, remote, kind="upload",
        existing_typeset=[
            {"osid": "os000", "target_language": "zh-CN", "fields": _tf_local("旧A")},
            {"osid": "os001", "target_language": "zh-CN", "fields": _tf_local("旧B")},
        ],
        min_full_interval_ms=0,
    )
    # os000 走旧式 source.sid；os001 保持 source.sid=NULL 仅 online_source_map
    with db.transaction() as conn:
        conn.execute("UPDATE source SET sid = 'os000' WHERE slid = ?", (slids["os000"],))
    r = mgr.pull(pid)
    assert r["ok"] is True and r["changed"] is True
    rows = _tf_rows(db, pid)
    assert rows[slids["os000"]]["original_text"] == "线上A"
    assert rows[slids["os001"]]["original_text"] == "线上B"
    assert set(rows) == {slids["os000"], slids["os001"]}


def test_typeset_pull_converted_source_map_when_sync_enabled(tmp_path: Path):
    remote = PullRemote(files=1, sources_per_file=2, typeset=[
        _tf_item("os000", "转换线上A"), _tf_item("os001", "转换线上B"),
    ])
    db, pid, mgr, slids = _seed(
        tmp_path, remote, kind="convert", sync_enabled=0,
        existing_typeset=[{"osid": "os000", "target_language": "zh-CN", "fields": _tf_local("转换旧A")}],
        min_full_interval_ms=0,
    )
    # 转换项目默认 sync_enabled=0：不拉
    r0 = mgr.pull(pid)
    assert r0["skipped"] is True and r0["reason"] == "sync_disabled" and remote.calls == []
    assert mgr.auto_pull_allowed(pid)[0] is False
    # 旧数据可能仍是 sync_enabled=1：开启后应按 online_conv_source_map 更新/插入 typeset（source.sid=NULL）
    with db.transaction() as conn:
        conn.execute("UPDATE project SET sync_enabled = 1 WHERE pid = ?", (pid,))
    assert mgr.auto_pull_allowed(pid)[0] is True
    assert [p["pid"] for p in mgr.bound_projects()] == [pid]
    r1 = mgr.pull(pid)
    assert r1["ok"] is True and r1["changed"] is True
    rows = _tf_rows(db, pid)
    assert rows[slids["os000"]]["tlfid"] == "tf_local_os000"
    assert rows[slids["os000"]]["original_text"] == "转换线上A"
    assert rows[slids["os001"]]["original_text"] == "转换线上B"
    assert set(rows) == {slids["os000"], slids["os001"]}
    st = mgr.status(pid)
    assert st["full_pull_count"] == 1 and st["state"] == "synced" and st["last_apply_error"] is None


# ---------------------------------------------------------------------------
# 2) P0-3 分页
# ---------------------------------------------------------------------------
def test_pull_paginates_all_files_and_sources_over_100(tmp_path: Path):
    remote = PullRemote(files=203, sources_per_file=1)
    db, pid, mgr, _ = _seed(tmp_path, remote, kind="upload", min_full_interval_ms=0)
    r = mgr.pull(pid)
    assert r["ok"] is True and r["full_pull"] is True
    assert r["counts"]["files"] == 203 and r["counts"]["sources"] == 203
    # 1 project + 1 targets + 1 chapters + 3 files pages + 203 sources + 1 typeset = 210
    assert r["requests"] == 210, r["requests"]
    file_calls = [(p, q) for (_m, p, q) in remote.calls if p == "/v1/projects/srvp/files"]
    assert [int(q["page"]) for _p, q in file_calls] == [1, 2, 3]
    assert all(int(q["limit"]) == 100 for _p, q in file_calls)
    assert db.query_one("SELECT COUNT(*) AS c FROM file WHERE pid = ?", (pid,))["c"] == 203
    assert db.query_one("SELECT COUNT(*) AS c FROM source WHERE fid IN (SELECT fid FROM file WHERE pid = ?)", (pid,))["c"] == 203
    st = mgr.status(pid)
    assert st["counts"]["files"] == 203 and st["big_project"] is True
    assert st["state"] == "synced"


def test_pull_pagination_stops_when_server_ignores_page(tmp_path: Path):
    remote = PullRemote(files=150, sources_per_file=1, cap=100, ignore_page=True)
    _db, pid, mgr, _ = _seed(tmp_path, remote, kind="upload", min_full_interval_ms=0)
    r = mgr.pull(pid)
    assert r["ok"] is True
    # page1 返回 100；page2 重复同一页（无新增 id）→ 停止，不会无限翻页
    file_calls = [c for c in remote.calls if c[1] == "/v1/projects/srvp/files"]
    assert len(file_calls) == 2
    assert r["counts"]["files"] == 100


# ---------------------------------------------------------------------------
# 3) P0-2 降频 / 去重 / 退避
# ---------------------------------------------------------------------------
def test_readonly_mirror_only_auto_polls_when_active(tmp_path: Path):
    clock = Clock()
    remote = PullRemote(files=1, sources_per_file=1)
    _db, pid, mgr, _ = _seed(tmp_path, remote, kind="mirror", clock=clock, min_full_interval_ms=0)
    # 绑定仍在（状态/手动拉取可用），但非活跃工作区不自动轮询（零请求）
    assert [p["pid"] for p in mgr.bound_projects()] == [pid]
    st = mgr.status(pid)
    assert st["bound"] is True and st["readonly_mirror"] is True
    assert st["auto_pull_enabled"] is False and st["auto_pull_reason"] == "mirror_inactive"
    assert mgr.poll_due() == [] and remote.calls == []
    # 非活跃镜像不轮询，但 due 必须推到未来（否则 daemon 的 _loop_wait_s 会每 50ms 空转）
    assert mgr._next_due[pid] > mgr.now()
    assert mgr._loop_wait_s() > 1.0

    # 在线工作区打开（/sync/active 心跳）→ 允许；下一次探测被提前到活跃间隔内（8s）→ 全量同步
    mgr.mark_active(pid, True)
    st_a = mgr.status(pid)
    assert st_a["auto_pull_enabled"] is True and st_a["auto_pull_reason"] == "active_mirror"
    clock.advance(8000)
    out = mgr.poll_due()
    assert len(out) == 1 and out[0]["ok"] is True and out[0]["full_pull"] is True
    assert remote.calls and mgr.status(pid)["full_pull_count"] == 1

    # 工作区关闭 → 即使 _next_due 到期也不再后台轮询
    mgr.mark_active(pid, False)
    mgr._next_due[pid] = 0
    remote.calls.clear()
    assert mgr.poll_due() == [] and remote.calls == []
    assert mgr.status(pid)["auto_pull_enabled"] is False


def test_uploaded_local_project_still_auto_polls_when_inactive(tmp_path: Path):
    remote = PullRemote(files=1, sources_per_file=1)
    _db, pid, mgr, _ = _seed(tmp_path, remote, kind="upload", min_full_interval_ms=0)
    st = mgr.status(pid)
    assert st["readonly_mirror"] is False and st["auto_pull_enabled"] is True and st["auto_pull_reason"] == "bound"
    out = mgr.poll_due()
    assert len(out) == 1 and out[0]["ok"] is True and out[0]["full_pull"] is True


def test_legacy_upload_with_journal_not_treated_as_readonly_mirror(tmp_path: Path):
    remote = PullRemote(files=1, sources_per_file=1)
    # uploaded_local 尚未回填（=0）但存在成功上传 journal → 旧上传项目，不能当只读镜像停掉自动轮询
    _db, pid, mgr, _ = _seed(tmp_path, remote, kind="mirror", uploaded_local=0, write_journal=True, min_full_interval_ms=0)
    st = mgr.status(pid)
    assert st["readonly_mirror"] is False and st["auto_pull_enabled"] is True and st["auto_pull_reason"] == "bound"
    out = mgr.poll_due()
    assert len(out) == 1 and out[0]["full_pull"] is True


def test_min_full_interval_coalesces_changes_until_due(tmp_path: Path):
    clock = Clock()
    remote = PullRemote(files=1, sources_per_file=1)
    db, pid, mgr, _ = _seed(tmp_path, remote, kind="upload", clock=clock)  # 默认 min_full_interval_ms=60000
    assert mgr.min_full_interval_ms == 60000
    r1 = mgr.pull(pid)
    assert r1["ok"] is True and r1["full_pull"] is True
    st1 = mgr.status(pid)
    fp1, last_full = st1["probe_fingerprint"], st1["last_full_pull_at"]
    assert st1["full_pull_count"] == 1

    # 5s 后远端变化 → 探测看到变化，但距上次全量不足最小间隔 → 合并延迟（只 1 个探测请求）
    clock.advance(5000)
    remote.edit_time = "2026-12-30T00:01:00"
    remote.name = "改名后的项目"
    remote.source_contents["os000"] = "线上新内容"
    remote.calls.clear()
    r2 = mgr.pull(pid)
    assert r2["ok"] is True and r2["probe_changed"] is True and r2["coalesced"] is True
    assert r2["full_pull"] is False and r2["skipped_full"] is True and r2["pending_change"] is True
    assert r2["requests"] == 1 and remote.calls == [("GET", "/v1/projects/srvp", {})]
    st2 = mgr.status(pid)
    assert st2["full_pull_count"] == 1 and st2["probe_fingerprint"] == fp1 and st2["pending_change"] is True
    assert mgr._next_due[pid] == last_full + mgr.min_full_interval_ms

    # 到最小间隔 → 下一次探测发现变化 → 全量应用（多次变更合并为一次）
    clock.advance(mgr.min_full_interval_ms - 5000)
    remote.calls.clear()
    r3 = mgr.pull(pid)
    assert r3["ok"] is True and r3["full_pull"] is True and r3["changed"] is True
    st3 = mgr.status(pid)
    assert st3["full_pull_count"] == 2 and st3["pending_change"] is False
    assert st3["probe_fingerprint"] != fp1
    assert any(p.endswith("/files") for _m, p, _q in remote.calls)
    assert db.query_one("SELECT name FROM project WHERE pid = ?", (pid,))["name"] == "改名后的项目"


def test_manual_pull_bypasses_min_full_interval(tmp_path: Path):
    clock = Clock()
    remote = PullRemote(files=1, sources_per_file=1)
    _db, pid, mgr, _ = _seed(tmp_path, remote, kind="upload", clock=clock)
    mgr.pull(pid)
    clock.advance(1000)
    remote.edit_time = "2026-12-30T00:01:00"
    r = mgr.pull(pid, probe=False)  # 手动「立即拉取」不等最小间隔
    assert r["ok"] is True and r["full_pull"] is True
    assert mgr.status(pid)["full_pull_count"] == 2


def test_ttl_smaller_than_min_interval_still_respects_min_interval(tmp_path: Path):
    """即使把兜底 TTL 配得比最小全量间隔还小，也不会在全量间隔内重复拉全量（探测可用时）。"""
    clock = Clock()
    remote = PullRemote(files=1, sources_per_file=1)
    _db, pid, mgr, _ = _seed(
        tmp_path, remote, kind="upload", clock=clock,
        full_ttl_ms=10000, active_full_ttl_ms=10000, min_full_interval_ms=60000,
    )
    assert mgr.pull(pid)["full_pull"] is True
    clock.advance(10000)  # TTL 到期，但距上次全量仅 10s < 60s
    remote.calls.clear()
    r2 = mgr.pull(pid)
    assert r2["ok"] is True and r2["coalesced"] is True and r2["full_pull"] is False
    assert r2["reason"] == "min_full_interval" and r2["requests"] == 0
    assert remote.calls == []  # 连探测/全量请求都不发
    assert mgr.status(pid)["full_pull_count"] == 1
    clock.advance(50000)  # 距上次全量 60s → 允许全量
    r3 = mgr.pull(pid)
    assert r3["ok"] is True and r3["full_pull"] is True
    assert mgr.status(pid)["full_pull_count"] == 2


def test_pull_inflight_dedupe(tmp_path: Path):
    remote = PullRemote(files=1, sources_per_file=1)
    remote.block_entered = threading.Event()
    remote.block_release = threading.Event()
    remote.block_first_project_get = True
    _db, pid, mgr, _ = _seed(tmp_path, remote, kind="upload", min_full_interval_ms=0)
    results: dict[str, Any] = {}
    t = threading.Thread(target=lambda: results.setdefault("first", mgr.pull(pid)), daemon=True)
    t.start()
    assert remote.block_entered.wait(5), "first pull did not reach remote"
    second = mgr.pull(pid)
    assert second["ok"] is True and second["skipped"] is True and second["reason"] == "in_progress"
    assert second["requests"] == 0 and second.get("inflight") is True
    remote.block_release.set()
    t.join(5)
    assert not t.is_alive()
    first = results["first"]
    assert first["ok"] is True and first["full_pull"] is True and first["changed"] is True
    assert mgr.status(pid)["full_pull_count"] == 1
    assert sum(1 for _m, p, _q in remote.calls if p == "/v1/files/of000/sources") == 1


def test_apply_failure_long_backoff_and_same_snapshot_circuit_breaker(tmp_path: Path, monkeypatch):
    clock = Clock()
    remote = PullRemote(files=1, sources_per_file=1)
    db, pid, mgr, slids = _seed(tmp_path, remote, kind="upload", clock=clock)
    assert mgr.pull(pid)["ok"] is True
    original_apply = mgr.apply_snapshot

    def boom(pid_: str, norm: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("simulated apply boom")

    monkeypatch.setattr(mgr, "apply_snapshot", boom)
    # 第 1 次 apply 失败：60s 起退避（不是 2s），记录 failed_full_count / last_apply_error
    clock.advance(60000)
    remote.edit_time = "2026-12-30T00:01:00"
    remote.source_contents["os000"] = "第一次修改"
    r1 = mgr.pull(pid)
    assert r1["ok"] is False and r1["apply_failed"] is True and r1.get("failed_full") is True
    st = mgr.status(pid)
    assert st["state"] == "error" and st["failed_full_count"] == 1
    assert "simulated apply boom" in (st["last_apply_error"] or "")
    assert st["apply_failures"] == 1 and st["apply_retry_blocked"] is False
    delay1 = mgr._next_due[pid] - mgr.now()
    assert 60000 <= delay1 <= 60000, delay1

    # 第 2 次（退避 120s）
    clock.advance(delay1)
    r2 = mgr.pull(pid)
    assert r2["ok"] is False and r2["apply_failed"] is True
    st = mgr.status(pid)
    assert st["apply_failures"] == 2 and st["failed_full_count"] == 2
    delay2 = mgr._next_due[pid] - mgr.now()
    assert 120000 <= delay2 <= 120000, delay2

    # 第 3 次（退避 240s）；达到阈值 → 熔断
    clock.advance(delay2)
    r3 = mgr.pull(pid)
    assert r3["ok"] is False and r3["apply_failed"] is True
    st = mgr.status(pid)
    assert st["apply_failures"] == 3 and st["apply_retry_blocked"] is True and st["failed_full_count"] == 3
    delay3 = mgr._next_due[pid] - mgr.now()
    assert 240000 <= delay3 <= 240000, delay3

    # 第 4 次：同一远端快照 → 只轻量探测（1 请求），不再重拉整份全量
    clock.advance(delay3)
    remote.calls.clear()
    r4 = mgr.pull(pid)
    assert r4["ok"] is True and r4["apply_retry_blocked"] is True and r4["skipped"] is True
    assert r4["full_pull"] is False and r4["requests"] == 1
    assert remote.calls == [("GET", "/v1/projects/srvp", {})]
    st4 = mgr.status(pid)
    assert st4["full_pull_count"] == 1 and st4["failed_full_count"] == 3 and st4["apply_retry_blocked"] is True
    assert st4["state"] == "error"  # 熔断不掩盖错误

    # 手动 probe=False 不受熔断限制：用户显式「立即拉取」仍会尝试全量（失败时如实报错）
    remote.calls.clear()
    r_manual = mgr.pull(pid, probe=False)
    assert r_manual["ok"] is False and r_manual["apply_failed"] is True
    assert any(p == "/v1/projects/srvp/files" for _m, p, _q in remote.calls)
    st_m = mgr.status(pid)
    assert st_m["apply_failures"] == 4 and st_m["failed_full_count"] == 4

    # 远端指纹变化 + apply 恢复 → 解除熔断，全量成功，清 last_apply_error
    monkeypatch.setattr(mgr, "apply_snapshot", original_apply)
    remote.edit_time = "2026-12-30T00:02:00"
    remote.source_contents["os000"] = "恢复后的线上内容"
    r5 = mgr.pull(pid)
    assert r5["ok"] is True and r5["full_pull"] is True and r5["changed"] is True
    st5 = mgr.status(pid)
    assert st5["state"] == "synced" and st5["apply_failures"] == 0 and st5["apply_retry_blocked"] is False
    assert st5["last_apply_error"] is None and st5["failed_full_count"] == 4
    assert st5["full_pull_count"] == 2
    assert db.query_one("SELECT content FROM source WHERE slid = ?", (slids["os000"],))["content"] == "恢复后的线上内容"


def test_apply_failure_circuit_breaker_without_probe_support(tmp_path: Path, monkeypatch):
    """老服务端（无 edit_time/计数）：apply 连续失败 3 次后，自动轮询只剩 1 个 project GET，不再重复全量。"""
    clock = Clock()
    remote = PullRemote(files=1, sources_per_file=1, with_signal=False)
    _db, pid, mgr, _ = _seed(tmp_path, remote, kind="upload", clock=clock)

    def boom(pid_: str, norm: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("legacy apply boom")

    monkeypatch.setattr(mgr, "apply_snapshot", boom)
    r1 = mgr.pull(pid)
    assert r1["ok"] is False and r1["apply_failed"] is True
    clock.advance(mgr._next_due[pid] - mgr.now())
    r2 = mgr.pull(pid)
    assert r2["ok"] is False and r2["apply_failed"] is True
    clock.advance(mgr._next_due[pid] - mgr.now())
    r3 = mgr.pull(pid)
    assert r3["ok"] is False and r3["apply_failed"] is True
    assert mgr.status(pid)["apply_failures"] == 3
    clock.advance(mgr._next_due[pid] - mgr.now())

    remote.calls.clear()
    r4 = mgr.pull(pid)
    assert r4["ok"] is True and r4["apply_retry_blocked"] is True and r4["skipped"] is True
    # 全量路径只做了 project GET（判 status/指纹），没有 targets/files/sources
    assert remote.calls == [("GET", "/v1/projects/srvp", {})]
    assert r4["requests"] == 1 and r4["full_pull"] is False
    st = mgr.status(pid)
    assert st["full_pull_count"] == 0 and st["failed_full_count"] == 3 and st["apply_retry_blocked"] is True

    # 远端无指纹可比较 → 想要恢复需手动拉取；手动 probe=False 仍会尝试全量
    remote.calls.clear()
    r_manual = mgr.pull(pid, probe=False)
    assert r_manual["ok"] is False and r_manual["apply_failed"] is True
    assert any(p == "/v1/projects/srvp/files" for _m, p, _q in remote.calls)
