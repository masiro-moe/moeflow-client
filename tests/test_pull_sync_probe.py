# -*- coding: utf-8 -*-
"""task-310：下行同步降载 —— 轻量探测（probe）→ 有变化才全量。

覆盖：
- 探测指纹不变 → 只发 1 个 `GET /v1/projects/<sid>`，不拉全量（无 sources/files/chapters/typeset 请求）；
- edit_time 变化 / 计数变化 / 项目改名 → 触发全量并应用；
- 探测不变但全量兜底 TTL 到期 → 仍做全量（覆盖 typeset/chapter/file rename 等 edit_time 盲区）；
- 手动 pull（probe=False）与 force=True 总是全量；force 额外跳过 cursor 命中；
- 老服务端（project 响应无 edit_time/计数）→ 退回每轮全量（旧行为）；
- 401/403 探测失败 → 退避 + error 状态；恢复后一次探测即可回到 synced；
- 活跃/非活跃探测间隔、大项目倍数、full_ttl；
- 转换项目 sync_enabled=0 不探测、不拉取；
- 探测触发的全量仍保留 LWW/时间序保护；
- daemon：未变化时只探测、不反复全量；远端变化后自动全量；
- 旧库（无 probe 列的 pull_sync_state）启动时 add-only 迁移；
- HTTP：/sync/status 暴露 probe 字段；POST /sync/pull 走全量（跳过探测）。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from moeflow_client.config import ServerConfig
from moeflow_client.db import Database
from moeflow_client.ids import PREFIX_FILE, PREFIX_PROJECT, PREFIX_SOURCE, PREFIX_TRANSLATION, new_id
from moeflow_client.upload.journal import JournalStore
from moeflow_client.upload import pull_sync as ps
from moeflow_client.upload.pull_sync import PullSyncManager
from moeflow_client.upload.server import ServerError


class FakeClock:
    def __init__(self, t: float = 1700000000.0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, ms: int) -> None:
        self.t += ms / 1000.0


class ProbeRemote:
    """模拟线上（项目 sid='srvp'）：project 响应带 edit_time/计数（真实后端形状）。"""

    def __init__(self, *, files: int = 1, targets: int = 1, with_signal: bool = True):
        self.calls: list[tuple[str, str]] = []
        self.with_signal = with_signal
        self.edit_time = "2026-12-28T00:00:00"
        self.name = "线上项目"
        self.intro = "线上简介"
        self.status = 0
        self.translated_count = 1
        self.checked_count = 0
        self.auth_error: int | None = None
        self.fail_sources = False
        self.file_ids = [f"of{i + 1}" for i in range(files)]
        self.target_ids = [f"ot{i + 1}" for i in range(targets)]
        self.target_langs = ["zh-CN", "zh-TW"][:targets]
        self.sources = {
            "os1": {"id": "os1", "content": "线上原文1", "x": 0.1, "y": 0.2, "vertices": [0.1, 0.2, 0.5, 0.2, 0.5, 0.5, 0.1, 0.5], "position_type": 1, "machine": False},
            "os2": {"id": "os2", "content": "线上原文2", "x": 0.3, "y": 0.4, "vertices": [], "position_type": 2, "machine": True},
        }
        self.trans = {
            "os1": {"ot1": {"id": "otr1", "content": "线上译文1", "proofread_content": "", "selected": True}},
            "os2": {"ot1": {"id": "otr2", "content": "线上译文2", "proofread_content": "线上校对2", "selected": False}},
        }
        if targets >= 2:
            self.trans["os1"]["ot2"] = {"id": "otr1b", "content": "线上译文1-tw", "proofread_content": "", "selected": False}
        self.typeset = [{"id": "tf_remote1", "source_id": "os1", "target_id": "ot1", "original_text": "线上原字", "original_family_key": "famA", "original_dsig": "dsA", "original_auto": True, "weight": "M", "replacement_family_key": "famB", "replacement_dsig": "dsB", "replacement_weight": "R", "replacement_manual": True}]

    # --- 统计辅助 ---
    def snapshot_calls(self) -> list[tuple[str, str]]:
        """全量快照独有的请求（sources / files / chapters / typeset）。"""
        out = []
        for m, p in self.calls:
            if p.endswith("/sources") or p.endswith("/files") or p.endswith("/chapters") or p.endswith("/typeset-fonts"):
                out.append((m, p))
        return out

    def project_calls(self) -> list[tuple[str, str]]:
        return [(m, p) for m, p in self.calls if p == "/v1/projects/srvp"]

    def fetch(self, method: str, path: str, params=None, json_body=None):
        self.calls.append((method, path))
        if self.auth_error:
            raise ServerError(self.auth_error, 103 if self.auth_error == 403 else 3, "token/权限错误", method=method, path=path)
        if path == "/v1/projects/srvp/targets":
            return [{"id": tid, "language": {"code": lang}} for tid, lang in zip(self.target_ids, self.target_langs)]
        if path == "/v1/projects/srvp":
            proj = {"id": "srvp", "name": self.name, "intro": self.intro, "source_language": {"code": "ja"}}
            if self.with_signal:
                proj.update({
                    "edit_time": self.edit_time, "status": self.status,
                    "source_count": len(self.sources), "translated_source_count": self.translated_count,
                    "checked_source_count": self.checked_count, "target_count": len(self.target_ids),
                })
            return proj
        if path == "/v1/projects/srvp/chapters":
            return {"data": []}
        if path == "/v1/projects/srvp/files":
            return [{"id": fid, "name": f"p{i + 1}.jpg", "type": 2, "page_rank": i} for i, fid in enumerate(self.file_ids)]
        if path.startswith("/v1/files/") and path.endswith("/sources"):
            fid = path.split("/")[3]
            if fid != "of1":
                return []
            if self.fail_sources:
                raise ServerError(500, 500, "sources boom", method=method, path=path)
            tid = (params or {}).get("target_id")
            out = []
            for sid, s in self.sources.items():
                tr = (self.trans.get(sid) or {}).get(tid)
                out.append({
                    "id": s["id"], "content": s["content"], "x": s["x"], "y": s["y"], "vertices": s["vertices"],
                    "position_type": s["position_type"], "machine": s["machine"], "my_translation": dict(tr) if tr else None,
                })
            return out
        if path == "/v1/projects/srvp/typeset-fonts":
            tid = (params or {}).get("target_id")
            return {"items": [dict(x) for x in self.typeset if x["target_id"] == tid]}
        raise AssertionError(f"unexpected {method} {path}")


def _prepare(tmp_path: Path, *, files: int = 1, targets: int = 1, with_signal: bool = True):
    db = Database(tmp_path / "app.db")
    ts = 1700000000000
    pid = new_id(PREFIX_PROJECT)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty) VALUES (?, 'srvp', ?, ?, 'ja', '[\"zh-CN\"]', 'mirrored', ?, ?, 0)",
            (pid, "本地旧名", "本地旧简介", ts, ts),
        )
        lfid = new_id(PREFIX_FILE)
        conn.execute("INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, page_rank, created_at, updated_at, dirty) VALUES (?, 'of1', ?, '', ?, 2, ?, '', 0, ?, ?, 0)", (lfid, pid, "p1-local-old.jpg", "p1-local-old.jpg", ts, ts))
        for rank, (sid, content) in enumerate((("os1", "本地原文1旧"), ("os2", "本地原文2旧"))):
            slid = new_id(PREFIX_SOURCE)
            conn.execute("INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) VALUES (?, ?, ?, ?, ?, 0, 0, '[]', 1, 0, 0, 'local', 0, ?, 0)", (slid, sid, lfid, rank, content, ts))
        slid1 = conn.execute("SELECT slid FROM source WHERE sid = 'os1'").fetchone()[0]
        slid2 = conn.execute("SELECT slid FROM source WHERE sid = 'os2'").fetchone()[0]
        conn.execute("INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) VALUES (?, 'otr1', ?, 'zh-CN', '本地译文1旧', '', 0, ?, 0)", (new_id(PREFIX_TRANSLATION), slid1, ts))
        conn.execute("INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) VALUES (?, 'otr2', ?, 'zh-CN', '本地译文2旧', '', 0, ?, 0)", (new_id(PREFIX_TRANSLATION), slid2, ts))
        conn.execute("INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_dsig, original_auto, weight, replacement_family_key, replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) VALUES ('tf_local1', ?, ?, 'zh-CN', '本地原字', 'famOld', NULL, 0, 'B', 'famOldB', NULL, 'B', 0, ?, 0)", (pid, slid1, ts))
    from moeflow_client.upload.manual_sync import TABLE_DDL as MS_DDL
    from moeflow_client.upload.online_workspace import CREATE_TABLE_SQL as ONLINE_OUTBOX_DDL
    with db.transaction() as conn:
        conn.executescript(MS_DDL)
        conn.executescript(ONLINE_OUTBOX_DDL)
    JournalStore(str(tmp_path)).save(
        {"version": 1, "upid": "up_x", "pid": pid, "state": "succeeded", "stage": "sealed",
         "dest": {"team_id": "t1", "project_set_id": "ps1", "name": "线上项目", "source_language": "ja", "target_languages": ["zh-CN"]},
         "server": {"project_id": "srvp", "sealed": True, "target_ids": {"zh-CN": "ot1"}}},
        now_ms=1700000000000,
    )
    remote = ProbeRemote(files=files, targets=targets, with_signal=with_signal)
    return db, pid, remote


def _manager(db, tmp_path: Path, remote: ProbeRemote, *, clock: FakeClock | None = None, **kw) -> PullSyncManager:
    return PullSyncManager(
        db=db, data_dir=str(tmp_path), server=ServerConfig(url="http://mock", token="t", api_prefix=""),
        fetch=remote.fetch, clock=clock, **kw,
    )


# ---------------------------------------------------------------------------
# 1) 探测不变 → 不拉全量
# ---------------------------------------------------------------------------
def test_probe_unchanged_skips_full_snapshot(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock)
    # 首次：无 cursor → 直接全量（1 targets + project/chapters/files/sources/typeset = 6）
    r1 = mgr.pull(pid)
    assert r1["ok"] and r1["full_pull"] is True and r1["changed"] is True
    assert r1["requests"] == 6, r1
    assert len(remote.snapshot_calls()) == 4  # chapters/files/sources/typeset（project 单独算）
    st1 = mgr.status(pid)
    assert st1["probe_supported"] is True and st1["full_pull_count"] == 1 and st1["probe_count"] == 0
    assert st1["probe_fingerprint"] and st1["full_pull_due"] is False
    assert st1["state"] == "synced" and st1["version"] == 1

    # 第二次：只探测 1 个 GET /v1/projects/srvp，不拉全量
    remote.calls.clear()
    r2 = mgr.pull(pid)
    assert r2["ok"] and r2["changed"] is False and r2["probe_skipped"] is True and r2["skipped_full"] is True
    assert r2["full_pull"] is False and r2["requests"] == 1
    assert remote.calls == [("GET", "/v1/projects/srvp")], remote.calls
    st2 = mgr.status(pid)
    assert st2["pull_count"] == 2 and st2["probe_count"] == 1 and st2["probe_skips"] == 1 and st2["full_pull_count"] == 1
    assert st2["version"] == 1 and st2["applied_total"] == st1["applied_total"]
    assert st2["last_probe_at"] == mgr.now() and st2["last_success_at"] == mgr.now()
    assert st2["last_full_pull_at"] == st1["last_full_pull_at"]  # 没做全量 → 不变
    assert st2["requests_total"] == r1["requests"] + 1
    assert st2["next_probe_in"] is not None and 0 < st2["next_probe_in"] <= 30000
    assert st2["full_pull_due"] is False and st2["full_ttl_ms"] == ps.DEFAULT_FULL_TTL_MS

    # 第三次：仍不变 → 仍只 1 个探测请求
    remote.calls.clear()
    r3 = mgr.pull(pid)
    assert r3["probe_skipped"] and remote.calls == [("GET", "/v1/projects/srvp")]
    assert mgr.status(pid)["probe_skips"] == 2


# ---------------------------------------------------------------------------
# 2) edit_time 变化 → 全量并应用
# ---------------------------------------------------------------------------
def test_probe_edit_time_change_triggers_full_pull(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock)
    mgr.pull(pid)
    remote.calls.clear()
    assert mgr.pull(pid)["probe_skipped"] is True  # 预热：进入稳定探测态

    # 远端改译文/原文 + project.edit_time 推进（打框/翻译/校对在服务端都会更新 project.edit_time）
    remote.sources["os1"]["content"] = "线上新原文1"
    remote.trans["os1"]["ot1"]["content"] = "线上新译文1"
    remote.edit_time = "2026-12-28T00:00:05"
    # 2026-12-30：自动全量最小间隔（默认 60s）——探测到变化也先合并，到点后再全量
    clock.advance(60000)
    remote.calls.clear()
    r = mgr.pull(pid)
    assert r["ok"] and r["full_pull"] is True and r["probe"] is True and r["probe_changed"] is True
    # 探测响应复用为全量 project（不再重复 GET project）：1 探测 + 5 全量
    assert r["changed"] is True and r["applied"] > 0 and r["requests"] == 6, r
    assert len(remote.snapshot_calls()) == 4
    assert db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] == "线上新原文1"
    assert db.query_one("SELECT content FROM translation WHERE sid = 'otr1'")["content"] == "线上新译文1"
    st = mgr.status(pid)
    assert st["full_pull_count"] == 2 and st["probe_count"] == 2 and st["probe_skips"] == 1
    assert st["version"] == 2
    assert st["last_full_pull_at"] == mgr.now()
    assert st["probe_fingerprint"] == r["probe_fingerprint"]

    # 之后未变化 → 回到仅探测
    remote.calls.clear()
    assert mgr.pull(pid)["probe_skipped"] is True and remote.calls == [("GET", "/v1/projects/srvp")]


# ---------------------------------------------------------------------------
# 3) 计数变化 / 项目改名（不改 edit_time）也会触发全量
# ---------------------------------------------------------------------------
def test_probe_counts_or_name_change_triggers_full_pull(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock)
    mgr.pull(pid)
    assert mgr.pull(pid)["probe_skipped"] is True

    # 仅计数变化（如删除非选定译文/选定变化导致 checked_source_count 变）
    remote.translated_count = 2
    clock.advance(60000)
    remote.calls.clear()
    r = mgr.pull(pid)
    assert r["full_pull"] is True and r["probe_changed"] is True
    assert len(remote.snapshot_calls()) == 4
    assert mgr.status(pid)["full_pull_count"] == 2
    assert mgr.pull(pid)["probe_skipped"] is True  # 再次稳定

    # 仅项目改名（PUT /v1/projects/<id> 不更新 edit_time，但 name 在 project GET 里 → 纳入指纹）
    remote.name = "线上新名字"
    clock.advance(60000)
    remote.calls.clear()
    r2 = mgr.pull(pid)
    assert r2["full_pull"] is True and r2["probe_changed"] is True
    assert db.query_one("SELECT name FROM project WHERE pid = ?", (pid,))["name"] == "线上新名字"
    assert mgr.status(pid)["full_pull_count"] == 3


# ---------------------------------------------------------------------------
# 4) 全量兜底 TTL：探测不变也定期全量（覆盖 typeset/chapter/file rename 等盲区）
# ---------------------------------------------------------------------------
def test_full_ttl_fallback_pulls_when_probe_unchanged(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock, full_ttl_ms=300000, active_full_ttl_ms=60000)
    r1 = mgr.pull(pid)
    assert r1["full_pull"] is True
    clock.advance(1000)
    assert mgr.pull(pid)["probe_skipped"] is True  # 1s 后：仅探测
    assert mgr.status(pid)["full_pull_count"] == 1

    # 推进到 TTL 前 1ms：仍只探测
    clock.advance(298999)
    assert mgr.pull(pid)["probe_skipped"] is True
    assert mgr.status(pid)["full_pull_count"] == 1

    # TTL 到期：即使指纹没变，也做全量（cursor 相同 → 不应用、不增 version，但 full_pull_count/last_full 更新）
    clock.advance(2)
    st_before = mgr.status(pid)
    assert st_before["full_pull_due"] is True
    remote.calls.clear()
    r = mgr.pull(pid)
    assert r["ok"] and r["full_pull"] is True and r["changed"] is False and r["probe"] is False
    assert r["requests"] == 6 and len(remote.snapshot_calls()) == 4
    st_after = mgr.status(pid)
    assert st_after["full_pull_count"] == 2 and st_after["probe_count"] == 2 and st_after["probe_skips"] == 2
    assert st_after["last_full_pull_at"] == mgr.now() and st_after["full_pull_due"] is False
    assert st_after["version"] == 1  # 内容哈希没变 → 不增 version

    # TTL 重置后：下一次又是仅探测
    clock.advance(1000)
    remote.calls.clear()
    assert mgr.pull(pid)["probe_skipped"] is True and remote.calls == [("GET", "/v1/projects/srvp")]


# ---------------------------------------------------------------------------
# 5) 手动 pull（probe=False）与 force=True 总是全量
# ---------------------------------------------------------------------------
def test_force_and_manual_pull_always_full(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock)
    mgr.pull(pid)
    assert mgr.pull(pid)["probe_skipped"] is True

    # probe=False（手动「立即拉取」）：跳过探测直接全量；内容没变 → changed False、version 不变
    remote.calls.clear()
    r = mgr.pull(pid, probe=False)
    assert r["ok"] and r["full_pull"] is True and r["probe"] is False and r["changed"] is False
    assert len(remote.snapshot_calls()) == 4
    # task-76：全量先 GET project 判 status（已完结则立即信息态、不拉 files）；随后才 targets
    assert remote.calls[0] == ("GET", "/v1/projects/srvp")
    assert remote.calls[1] == ("GET", "/v1/projects/srvp/targets")
    assert mgr.status(pid)["version"] == 1

    # force=True：全量 + 跳过 cursor 命中 → 即使内容哈希相同也走 apply 分支、version +1
    r2 = mgr.pull(pid, force=True)
    assert r2["ok"] and r2["full_pull"] is True and r2["applied"] == 0  # 内容无差异 → applied 0
    assert mgr.status(pid)["version"] == 2
    assert mgr.status(pid)["full_pull_count"] == 3
    # force 下远端内容变化（即使不推进 edit_time / cursor 变化）→ 应用并计 changed
    remote.sources["os1"]["content"] = "force 后线上新原文"
    r3 = mgr.pull(pid, force=True)
    assert r3["ok"] and r3["full_pull"] is True and r3["changed"] is True and r3["applied"] > 0
    assert db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] == "force 后线上新原文"
    assert mgr.status(pid)["version"] == 3


# ---------------------------------------------------------------------------
# 6) 老服务端（无 edit_time/计数）→ 每轮全量（旧行为回退）
# ---------------------------------------------------------------------------
def test_probe_unsupported_legacy_server_full_pulls_every_time(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path, with_signal=False)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock)
    r1 = mgr.pull(pid)
    assert r1["full_pull"] is True and mgr.status(pid)["probe_supported"] is False
    remote.calls.clear()
    r2 = mgr.pull(pid)
    assert r2["full_pull"] is True and r2["probe"] is False
    assert len(remote.snapshot_calls()) == 4
    st = mgr.status(pid)
    assert st["probe_count"] == 0 and st["probe_skips"] == 0 and st["full_pull_count"] == 2
    # 老服务端上的变更仍能在每轮全量中被发现
    remote.sources["os1"]["content"] = "老服务端新原文"
    r3 = mgr.pull(pid)
    assert r3["changed"] is True
    assert db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] == "老服务端新原文"


# ---------------------------------------------------------------------------
# 7) 401/403：探测失败退避；恢复后一次探测回 synced
# ---------------------------------------------------------------------------
def test_probe_auth_error_backoff_and_recovery(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock)
    mgr.pull(pid)
    assert mgr.pull(pid)["probe_skipped"] is True

    for code, needle in ((401, "登录已过期"), (403, "无权限")):
        remote.calls.clear()
        remote.auth_error = code
        r = mgr.pull(pid)
        assert r["ok"] is False and needle in r["error"] and r["status"] == code
        assert r["requests"] == 1 and remote.calls == [("GET", "/v1/projects/srvp")]  # 探测失败即止，不拉全量
        st = mgr.status(pid)
        assert st["state"] == "error" and st["full_pull_count"] == 1
        assert mgr._next_due[pid] > mgr.now()  # 退避：下一次不会立刻重试
        clock.advance(3000)
        remote.auth_error = None

    # 恢复：探测成功且指纹未变 → 只 1 个请求、回到 synced、清 last_error
    remote.calls.clear()
    r_ok = mgr.pull(pid)
    assert r_ok["ok"] and r_ok["probe_skipped"] is True and remote.calls == [("GET", "/v1/projects/srvp")]
    st = mgr.status(pid)
    assert st["state"] == "synced" and st["last_error"] is None and st["full_pull_count"] == 1
    assert mgr._errors_backoff == {}


def test_4xx_permanent_error_uses_long_backoff(tmp_path: Path):
    """400（如项目已完结）/404：退避 60s 起，避免每 ~30s 反复打无效的全量/探测。"""
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock)
    remote.auth_error = 400  # 任意 4xx（非 401/403）
    r = mgr.pull(pid)
    assert r["ok"] is False and r["status"] == 400
    delay = mgr._next_due[pid] - mgr.now()
    assert delay >= 60000, delay
    # 连续失败：指数退避（60s → 120s → …，封顶 300s）
    clock.advance(delay + 1)
    r2 = mgr.pull(pid)
    assert r2["ok"] is False
    delay2 = mgr._next_due[pid] - mgr.now()
    assert 120000 <= delay2 <= 300000, delay2
    # 401/403 仍用短退避（≤30s）：确认恢复后能很快回到 synced
    remote.auth_error = 401
    mgr._errors_backoff.pop(pid, None)
    mgr.pull(pid)
    assert mgr._next_due[pid] - mgr.now() <= 30000


# ---------------------------------------------------------------------------
# 8) 活跃/非活跃间隔 + 大项目倍数
# ---------------------------------------------------------------------------
def test_intervals_active_inactive_and_big_project(tmp_path: Path):
    # 小项目
    db, pid, remote = _prepare(tmp_path / "small")
    clock = FakeClock()
    mgr = _manager(db, tmp_path / "small", remote, clock=clock)
    mgr.pull(pid)
    st = mgr.status(pid)
    assert st["big_project"] is False
    assert st["interval_ms"] == 30000 and st["probe_interval_ms"] == 30000
    assert st["active_probe_interval_ms"] == 8000 and st["inactive_probe_interval_ms"] == 30000
    assert st["full_ttl_ms"] == ps.DEFAULT_FULL_TTL_MS
    assert st["next_probe_in"] == 30000
    mgr.mark_active(pid, True)
    st_a = mgr.status(pid)
    assert st_a["active"] is True and st_a["interval_ms"] == 8000 and st_a["full_ttl_ms"] == ps.ACTIVE_FULL_TTL_MS
    mgr.mark_active(pid, False)
    assert mgr.status(pid)["interval_ms"] == 30000

    # 大项目（203 文件规模：用 31 文件验证阈值 > 30）
    db2, pid2, remote2 = _prepare(tmp_path / "big", files=31)
    clock2 = FakeClock()
    mgr2 = _manager(db2, tmp_path / "big", remote2, clock=clock2)
    r = mgr2.pull(pid2)
    assert r["requests"] == 36, r  # targets 1 + project/chapters/files 3 + 31 sources + typeset 1 = 36
    st2 = mgr2.status(pid2)
    assert st2["counts"]["files"] == 31 and st2["big_project"] is True
    assert st2["interval_ms"] == 60000  # 非活跃探测 ×2
    assert st2["full_ttl_ms"] == int(ps.DEFAULT_FULL_TTL_MS * ps.BIG_PROJECT_MULTIPLIER)  # 非活跃全量 TTL ×2
    assert st2["active_probe_interval_ms"] == 8000 and st2["inactive_probe_interval_ms"] == 60000
    assert st2["next_probe_in"] == 60000
    mgr2.mark_active(pid2, True)
    st2a = mgr2.status(pid2)
    assert st2a["interval_ms"] == 8000  # 活跃探测不降速（~8s 内发现远端修改）
    big_active_ttl = int(ps.ACTIVE_FULL_TTL_MS * ps.BIG_PROJECT_MULTIPLIER)
    assert st2a["full_ttl_ms"] == big_active_ttl  # 活跃全量 TTL ×2
    # 活跃大项目：TTL 到期后仍会兜底全量
    clock2.advance(big_active_ttl + 1)
    mgr2.mark_active(pid2, True)  # 心跳续期（真实环境每 5s 一次；ACTIVE_TTL_MS=20s）
    remote2.calls.clear()
    r2 = mgr2.pull(pid2)
    assert r2["full_pull"] is True and r2["probe"] is False
    assert len(remote2.snapshot_calls()) == 34  # 31 sources + chapters + files + typeset


# ---------------------------------------------------------------------------
# 9) 转换项目 sync_enabled=0：不探测、不拉取
# ---------------------------------------------------------------------------
def test_converted_disabled_not_probed(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    with db.transaction() as conn:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(project)").fetchall()}
        if "sync_enabled" not in cols:
            conn.execute("ALTER TABLE project ADD COLUMN sync_enabled INTEGER DEFAULT 0")
        if "origin_online_pid" not in cols:
            conn.execute("ALTER TABLE project ADD COLUMN origin_online_pid TEXT")
        conn.execute("UPDATE project SET mode = 'local_only', origin_online_pid = 'srvp', sync_enabled = 0 WHERE pid = ?", (pid,))
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock)
    st = mgr.status(pid)
    assert st["bound"] is True and st["sync_enabled"] is False and st["state"] == "disabled"
    r = mgr.pull(pid)
    assert r["skipped"] is True and r["reason"] == "sync_disabled" and r["applied"] == 0
    assert remote.calls == []  # 零请求
    assert mgr.bound_projects() == []
    assert mgr.poll_due() == [] and remote.calls == []
    # 开启后才会进入探测/全量（首次全量）
    with db.transaction() as conn:
        conn.execute("UPDATE project SET sync_enabled = 1 WHERE pid = ?", (pid,))
    assert [p["pid"] for p in mgr.bound_projects()] == [pid]
    r2 = mgr.pull(pid)
    assert r2["ok"] and r2["full_pull"] is True and len(remote.snapshot_calls()) == 4


# ---------------------------------------------------------------------------
# 10) 探测触发的全量仍保留 LWW / 时间序保护
# ---------------------------------------------------------------------------
def test_probe_triggered_full_preserves_lww_time_order(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock)
    mgr.pull(pid)
    assert mgr.pull(pid)["probe_skipped"] is True
    # 本地有未推改动（dirty=1，updated_at=刚编辑）
    with db.transaction() as conn:
        conn.execute("UPDATE translation SET content = '本地刚编辑译文1', dirty = 1, updated_at = ? WHERE sid = 'otr1'", (mgr.now(),))
        conn.execute("UPDATE source SET content = '本地刚编辑原文2', dirty = 1 WHERE sid = 'os2'")
    # 远端改了两处 + 推进 project.edit_time；translation.edit_time 是旧时间 → 本地后写应被保护
    remote.trans["os1"]["ot1"]["content"] = "线上旧写译文1"
    remote.trans["os1"]["ot1"]["edit_time"] = "2020-01-01T00:00:00"
    remote.sources["os2"]["content"] = "线上旧写原文2"
    remote.edit_time = "2026-12-28T00:00:09"
    clock.advance(60000)
    r = mgr.pull(pid)
    assert r["ok"] and r["full_pull"] is True and r["probe_changed"] is True
    assert r["protected"] == 2
    assert db.query_one("SELECT content, dirty FROM translation WHERE sid = 'otr1'")["content"] == "本地刚编辑译文1"
    assert db.query_one("SELECT content, dirty FROM source WHERE sid = 'os2'")["content"] == "本地刚编辑原文2"
    assert mgr.status(pid)["lww_conflicts"] == 0
    # 再给线上一个更晚的 translation.edit_time（未来）→ 线上覆盖本地并计 conflict
    remote.trans["os1"]["ot1"]["edit_time"] = "2099-01-01T00:00:00"
    remote.edit_time = "2026-12-28T00:00:10"
    clock.advance(60000)
    r2 = mgr.pull(pid)
    assert r2["ok"] and r2["full_pull"] is True and r2["changed"] is True
    assert db.query_one("SELECT content, dirty FROM translation WHERE sid = 'otr1'")["content"] == "线上旧写译文1"
    assert mgr.status(pid)["lww_conflicts"] == 1
    # 防回声：不写任何 outbox
    assert db.query_one("SELECT COUNT(*) c FROM manual_sync_outbox")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM online_outbox")["c"] == 0


# ---------------------------------------------------------------------------
# 11) daemon：未变化只探测；远端变化自动全量
# ---------------------------------------------------------------------------
def test_daemon_probes_until_remote_changes(tmp_path: Path):
    import time as _t
    db, pid, remote = _prepare(tmp_path)
    mgr = _manager(db, tmp_path, remote, interval_ms=80, active_interval_ms=50, full_ttl_ms=60000, active_full_ttl_ms=60000, min_full_interval_ms=50)
    mgr.start()
    try:
        deadline = _t.time() + 4
        while _t.time() < deadline and mgr.status(pid)["full_pull_count"] < 1:
            _t.sleep(0.02)
        st = mgr.status(pid)
        assert st["full_pull_count"] == 1 and st["state"] == "synced"
        # 等待若干轮探测：应没有第二次全量（不出现新的 sources 请求）
        deadline = _t.time() + 3
        while _t.time() < deadline and mgr.status(pid)["probe_skips"] < 2:
            _t.sleep(0.02)
        st = mgr.status(pid)
        assert st["probe_skips"] >= 2 and st["full_pull_count"] == 1, st
        assert st["probe_count"] >= 2
        # 远端修改 + edit_time 推进 → daemon 自动发现并全量应用
        remote.sources["os1"]["content"] = "daemon 探测后的新原文"
        remote.edit_time = "2026-12-28T00:01:00"
        deadline = _t.time() + 4
        while _t.time() < deadline and db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] != "daemon 探测后的新原文":
            _t.sleep(0.03)
        assert db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] == "daemon 探测后的新原文"
        st2 = mgr.status(pid)
        assert st2["full_pull_count"] >= 2 and st2["version"] >= 2
    finally:
        mgr.stop()
    assert mgr.running() is False


# ---------------------------------------------------------------------------
# 12) 旧库迁移：pull_sync_state 没有 probe 列 → 启动补列，旧 cursor 仍可用
# ---------------------------------------------------------------------------
def test_old_state_table_migrated_add_only(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    old_ddl = """
    CREATE TABLE pull_sync_state (
        pid TEXT PRIMARY KEY, remote_version TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 0,
        pull_count INTEGER NOT NULL DEFAULT 0, applied_total INTEGER NOT NULL DEFAULT 0,
        lww_conflicts INTEGER NOT NULL DEFAULT 0, last_pull_at INTEGER, last_success_at INTEGER,
        last_error TEXT, counts_json TEXT NOT NULL DEFAULT '{}', stats_json TEXT NOT NULL DEFAULT '{}'
    );
    """
    with db.transaction() as conn:
        conn.executescript(old_ddl)
        conn.execute("INSERT INTO pull_sync_state(pid, remote_version, pull_count, last_success_at, counts_json) VALUES (?, 'deadbeef', 7, 1, '{\"files\": 1}')", (pid,))
    mgr = _manager(db, tmp_path, remote, clock=FakeClock())
    cols = {str(r[1]) for r in db.query_all("PRAGMA table_info(pull_sync_state)")}
    for col in ("probe_fingerprint", "probe_supported", "last_probe_at", "probe_count", "probe_skips", "full_pull_count", "last_full_pull_at", "requests_total", "failed_full_count", "last_apply_error"):
        assert col in cols, col
    st = mgr.status(pid)
    assert st["pull_count"] == 7 and st["probe_skips"] == 0 and st["full_pull_count"] == 0
    # 旧 cursor 无 probe_supported/last_full → 首次全量，之后进入探测
    r = mgr.pull(pid)
    assert r["ok"] and r["full_pull"] is True and r["probe"] is False
    assert mgr.status(pid)["full_pull_count"] == 1 and mgr.status(pid)["pull_count"] == 8
    remote.calls.clear()
    r2 = mgr.pull(pid)
    assert r2["probe_skipped"] is True and remote.calls == [("GET", "/v1/projects/srvp")]


# ---------------------------------------------------------------------------
# 13) HTTP：/sync/status 字段 + POST /sync/pull 走全量（跳过探测）
# ---------------------------------------------------------------------------
def test_http_status_fields_and_pull_bypasses_probe(tmp_path: Path):
    from fastapi import FastAPI
    import httpx
    from moeflow_client.upload.pull_sync import router as sync_router

    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock, interval_ms=30000, active_interval_ms=8000)
    app = FastAPI()
    app.state.db = db
    app.state.settings = SimpleNamespace(data_dir=str(tmp_path))
    app.state.server = ServerConfig(url="http://mock", token="t", api_prefix="")
    app.state.pull_sync = mgr
    app.include_router(sync_router, prefix="/local/v1")

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            # 第一次 pull → 全量
            r = await c.post("/local/v1/sync/pull", json={"project_id": pid})
            assert r.status_code == 200, r.text
            assert r.json()["full_pull"] is True and r.json()["probe"] is False
            st = (await c.get(f"/local/v1/sync/status?project_id={pid}")).json()
            d = st["down"]
            assert st["bound"] is True
            for key in ("last_probe_at", "probe_fingerprint", "next_probe_in", "full_pull_due", "probe_skips",
                        "probe_count", "full_pull_count", "full_ttl_ms", "big_project", "probe_enabled",
                        "probe_supported", "requests_total", "last_full_pull_at", "min_full_interval_ms",
                        "readonly_mirror", "auto_pull_enabled", "failed_full_count", "last_apply_error"):
                assert key in d, key
            assert d["probe_supported"] is True and d["full_pull_count"] == 1
            assert st["full_pull_count"] == 1 and st["probe_skips"] == 0 and st["probe_enabled"] is True
            # 手动「立即拉取」不带 force：即使探测指纹未变也应直接全量（不是 1 个探测请求）
            remote.calls.clear()
            r2 = await c.post("/local/v1/sync/pull", json={"project_id": pid})
            body = r2.json()
            assert body["ok"] and body["full_pull"] is True and body["probe"] is False
            assert len(remote.snapshot_calls()) == 4
            assert body["changed"] is False
            st2 = (await c.get(f"/local/v1/sync/status?project_id={pid}")).json()
            assert st2["down"]["full_pull_count"] == 2 and st2["down"]["probe_count"] == 0
            # 手动 force=true → 跳过 cursor 命中，必应用
            remote.calls.clear()
            r3 = await c.post("/local/v1/sync/pull", json={"project_id": pid, "force": True})
            assert r3.json()["full_pull"] is True and r3.json()["force"] is True
            st3 = (await c.get(f"/local/v1/sync/status?project_id={pid}")).json()
            assert st3["down"]["version"] == 2 and st3["down"]["full_pull_count"] == 3
            # /sync/start 可调降载参数（不启动线程也可验证响应/属性）
            r4 = await c.post("/local/v1/sync/start", json={"interval_ms": 25000, "full_ttl_ms": 240000, "probe": True})
            body4 = r4.json()
            assert body4["ok"] and body4["interval_ms"] == 25000 and body4["full_ttl_ms"] == 240000
            await c.post("/local/v1/sync/stop")
    asyncio.run(go())


# ---------------------------------------------------------------------------
# 14) 探测失败（网络/500）不会更新指纹 → 重试仍能发现变更；探测成功但全量失败同样保留旧指纹
# ---------------------------------------------------------------------------
def test_probe_or_full_failure_does_not_advance_fingerprint(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock)
    mgr.pull(pid)
    assert mgr.pull(pid)["probe_skipped"] is True
    old_fp = mgr.status(pid)["probe_fingerprint"]

    # 远端变化 → 探测看到新 edit_time，但全量拉 sources 失败（非 401/403 的 500）
    remote.edit_time = "2026-12-28T00:02:00"
    remote.sources["os1"]["content"] = "失败后重试应拿到"
    remote.fail_sources = True
    clock.advance(60000)  # 超过全量最小间隔，才真正进入全量
    remote.calls.clear()
    r = mgr.pull(pid)
    assert r["ok"] is False and r["probe"] is True
    st = mgr.status(pid)
    assert st["state"] == "error" and st["full_pull_count"] == 1
    assert st["failed_full_count"] == 1 and st["last_apply_error"] is None  # 抓取失败（非 apply）
    assert st["probe_fingerprint"] == old_fp  # 没成功全量 → 不推进指纹
    assert st["probe_count"] == 2  # 探测跑过（1 次成功 + 1 次失败后的探测也计 1）
    # 重试：探测仍看到变化 → 全量；成功后应用新内容并推进指纹
    remote.fail_sources = False
    clock.advance(3000)
    r2 = mgr.pull(pid)
    assert r2["ok"] and r2["full_pull"] is True and r2["probe_changed"] is True
    assert db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] == "失败后重试应拿到"
    st2 = mgr.status(pid)
    assert st2["probe_fingerprint"] != old_fp and st2["full_pull_count"] == 2 and st2["state"] == "synced"
    assert st2["failed_full_count"] == 1  # 成功全量不清历史失败计数


# ---------------------------------------------------------------------------
# 15) 自身写入回声抑制：manual_sync 刚上行 → 探测到的 edit_time 变化先暂缓全量，静默后下一次探测再全量
# ---------------------------------------------------------------------------
def test_manual_sync_self_write_echo_deferred_until_quiet(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock, self_write_grace_ms=8000)
    mgr.pull(pid)
    assert mgr.pull(pid)["probe_skipped"] is True
    old_fp = mgr.status(pid)["probe_fingerprint"]
    old_success = mgr.status(pid)["last_success_at"]

    # 本地人工编辑刚 push 成功（manual_sync_outbox done, sent_at=now）→ 线上 project.edit_time 随之变化
    ts = mgr.now()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO manual_sync_outbox(pid, kind, ref, state, created_at, updated_at, sent_at) VALUES (?, 'translation', 'tr_local', 'done', ?, ?, ?)",
            (pid, ts, ts, ts),
        )
    remote.sources["os1"]["content"] = "自己 push 后的线上内容"
    remote.edit_time = "2026-12-28T00:03:00"
    remote.calls.clear()
    clock.advance(1000)
    r = mgr.pull(pid)
    assert r["ok"] and r["self_write_deferred"] is True and r["pending_change"] is True
    assert r["probe_changed"] is True and r["probe_skipped"] is True and r["full_pull"] is False
    assert r["requests"] == 1 and len(remote.snapshot_calls()) == 0 and remote.calls == [("GET", "/v1/projects/srvp")]
    st = mgr.status(pid)
    assert st["pending_change"] is True and st["full_pull_count"] == 1
    assert st["probe_fingerprint"] == old_fp  # 不推进指纹：变化仍待确认
    assert st["last_success_at"] == old_success  # 未真正同步到远端变化
    assert st["probe_count"] == 2  # 这次探测计数了
    assert db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] != "自己 push 后的线上内容"

    # 仍在 grace 内（距 sent_at 7s）→ 再次探测仍暂缓，不重复全量
    clock.advance(6000)
    r2 = mgr.pull(pid)
    assert r2["self_write_deferred"] is True and mgr.status(pid)["full_pull_count"] == 1

    # 上行静默 ≥ grace 且超过全量最小间隔（距上次全量 60s）→ 下一次探测触发全量，
    # 吸收期间（可能来自其他端的）真实变化
    clock.advance(53000)
    r3 = mgr.pull(pid)
    assert r3["ok"] and r3["full_pull"] is True and r3["changed"] is True and r3["probe_changed"] is True
    assert r3["self_write_deferred"] is False
    assert db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] == "自己 push 后的线上内容"
    st3 = mgr.status(pid)
    assert st3["full_pull_count"] == 2 and st3["pending_change"] is False and st3["probe_fingerprint"] != old_fp


# ---------------------------------------------------------------------------
# 16) 在线镜像 online_outbox 回声抑制；过期的上行记录不抑制；pending/在途也抑制
# ---------------------------------------------------------------------------
def test_online_outbox_echo_deferred_and_stale_write_not_deferred(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock, self_write_grace_ms=8000)
    mgr.pull(pid)
    assert mgr.pull(pid)["probe_skipped"] is True

    # 20s 前的旧上行记录（超过 grace）→ 不抑制；真正的远端变化应立即全量
    old_ts = mgr.now() - 20000
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO online_outbox(project_id, kind, ref, state, created_at, updated_at, sent_at) VALUES ('srvp', 'typeset', 'x', 'done', ?, ?, ?)",
            (old_ts, old_ts, old_ts),
        )
    remote.sources["os1"]["content"] = "远端真实变化（旧上行不抑制）"
    remote.edit_time = "2026-12-28T00:04:00"
    clock.advance(60000)  # 超过全量最小间隔
    r = mgr.pull(pid)
    assert r["full_pull"] is True and r.get("self_write_deferred") is not True and r["probe_changed"] is True
    assert db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] == "远端真实变化（旧上行不抑制）"
    assert mgr.status(pid)["full_pull_count"] == 2
    assert mgr.pull(pid)["probe_skipped"] is True  # 再次稳定

    # 在线镜像自动化产物 outbox 有 pending（在途，updated_at=now）→ 探测变化先当自己的回声暂缓
    ts = mgr.now()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO online_outbox(project_id, kind, ref, state, created_at, updated_at) VALUES ('srvp', 'typeset', 'y', 'pending', ?, ?)",
            (ts, ts),
        )
    remote.sources["os1"]["content"] = "自己在线 outbox 的内容"
    remote.edit_time = "2026-12-28T00:04:10"
    clock.advance(1000)
    r2 = mgr.pull(pid)
    assert r2["ok"] and r2["self_write_deferred"] is True and r2["full_pull"] is False
    assert mgr.status(pid)["full_pull_count"] == 2 and mgr.status(pid)["pending_change"] is True
    # grace 过后再拉 → 全量吸收
    clock.advance(60000)  # 同时超过全量最小间隔
    r3 = mgr.pull(pid)
    assert r3["full_pull"] is True and db.query_one("SELECT content FROM source WHERE sid = 'os1'")["content"] == "自己在线 outbox 的内容"
    assert mgr.status(pid)["full_pull_count"] == 3 and mgr.status(pid)["pending_change"] is False


def test_self_write_grace_zero_disables_deferral(tmp_path: Path):
    db, pid, remote = _prepare(tmp_path)
    clock = FakeClock()
    mgr = _manager(db, tmp_path, remote, clock=clock, self_write_grace_ms=0)
    mgr.pull(pid)
    assert mgr.pull(pid)["probe_skipped"] is True
    ts = mgr.now()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO manual_sync_outbox(pid, kind, ref, state, created_at, updated_at, sent_at) VALUES (?, 'translation', 'tr_local', 'done', ?, ?, ?)",
            (pid, ts, ts, ts),
        )
    remote.sources["os1"]["content"] = "grace=0 时不抑制"
    remote.edit_time = "2026-12-28T00:05:00"
    clock.advance(60000)  # 超过全量最小间隔
    r = mgr.pull(pid)
    assert r["full_pull"] is True and r.get("self_write_deferred") is not True and r["changed"] is True
