"""task-77：消耗记录按自动化任务（run_id）聚合 —— `/llm/usage/runs` 与 run 汇总落盘。

覆盖：
1. 一个 run_id → 一条合集；总页数/总框数/任务耗时取 `llm_run_summary`（有汇总）；
2. 旧 run（无汇总）：页数 = 去重 page_id，框数 = null（—），耗时 = latency 之和（≈）；
3. 有汇总但无 LLM 调用的 run（纯本地/排队取消）也出一条（calls=0，页数/框数/耗时仍展示）；
4. 无 run_id 的调用按 day 聚合为「其他 / 手动调用」，不逐条展示；
5. token/图片合计口径：tok_out 含 reasoning；image_count NULL 不冒充 0；
6. 排序（时间倒序）、limit（总合集数/已展示数）、limit 校验、响应不含逐请求 items；
7. 旧库没有 `llm_run_summary` 表时聚合降级为仅事件推导；迁移幂等补表、user_version 不变；
8. `AutomationManager._persist_run_summary`：boxes 取各步最大值（不重复累加）、upsert 幂等。
9. Round24-E：项目名字（summary.project_id 优先；旧 run 经 page_id→file→project 推导；
   多项目「、」连接；无法确定 null）+ 分步数量（mark/ocr|extract/translate；
   同类多步取 max(boxes)/max(pages)；组合步同时计入；旧记录 null 不猜；有匹配且 0 → 0）。
10. Round24-E：旧库 `llm_run_summary` 通过 add-only ALTER 补 `step_stats_json` 列（不改
    user_version）；未迁移的旧库聚合/落盘均降级不报错。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import create_app
from moeflow_client.db import Database
from moeflow_client.llm.usage_runs import aggregate_usage_runs

SERVER = "http://127.0.0.1:5000"

_EVENT_DEFAULTS = {
    "day": "2026-12-28",
    "run_id": None,
    "page_id": None,
    "profile_id": "legacy",
    "provider": "mimo",
    "model": "m1",
    "kind": "translate",
    "ok": 1,
    "error_code": None,
    "tok_uncached_in": 0,
    "tok_cache_read": 0,
    "tok_cache_write": 0,
    "tok_out": 0,
    "tok_reasoning": 0,
    "tok_total": 0,
    "precision": "exact",
    "latency_ms": None,
    "reasoning_effort": None,
    "image_count": None,
}

_SUMMARY_DEFAULTS = {
    "project_id": "p_x",
    "status": "done",
    "pages_total": 1,
    "pages_done": 1,
    "pages_failed": 0,
    "boxes": 0,
    "step_stats_json": None,
    "elapsed_ms": 1000,
    "started_at": 100,
    "finished_at": 1100,
    "created_at": 1100,
    "updated_at": 1100,
}


class Asgi:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
            return await client.request(method, path, **kwargs)

    def get(self, path: str, **kwargs) -> httpx.Response:
        return asyncio.run(self._arequest("GET", path, **kwargs))


@pytest.fixture
def make_app(tmp_path: Path):
    apps: list = []

    def _make():
        app = create_app(
            data_dir=tmp_path / "ws",
            server_url=SERVER,
            proxy_transport=httpx.MockTransport(lambda request: httpx.Response(500)),
            llm_transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        )
        apps.append(app)
        return app

    yield _make
    for app in apps:
        app.state.detect_tasks.shutdown(wait=False)
        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()


def seed_event(app, **overrides) -> int:
    data = {**_EVENT_DEFAULTS, **overrides}
    data.setdefault("created_at", data["ts"])
    cols = ", ".join(data)
    marks = ", ".join("?" for _ in data)
    with app.state.db.transaction() as conn:
        cur = conn.execute(f"INSERT INTO llm_usage_event({cols}) VALUES ({marks})", tuple(data.values()))
        return int(cur.lastrowid)


def seed_summary(app, run_id: str, **overrides) -> None:
    data = {"run_id": run_id, **_SUMMARY_DEFAULTS, **overrides}
    cols = ", ".join(data)
    marks = ", ".join("?" for _ in data)
    with app.state.db.transaction() as conn:
        conn.execute(f"INSERT INTO llm_run_summary({cols}) VALUES ({marks})", tuple(data.values()))


def seed_project(app, pid: str, name: str) -> None:
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, name, source_language, created_at, updated_at) "
            "VALUES (?, ?, 'ja', 0, 0)",
            (pid, name),
        )


def seed_file(app, fid: str, pid: str) -> None:
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO file(fid, pid, name, created_at, updated_at) VALUES (?, ?, ?, 0, 0)",
            (fid, pid, f"{fid}.png"),
        )


def seed_scenario(app) -> None:
    """run A（有汇总，3 次调用：2 成功 1 失败、2 页、2 图+1 未采集）;
    run B（无汇总，2 次调用、2 页）; run C（仅汇总无调用）;
    其他：2026-12-28 两次（1 成 1 败）、2026-12-27 一次。"""
    # Round24-E：项目/文件映射。run A 的 summary.project_id=p_x（汇总项目），但事件页
    # 属于 p_evt（事件项目）→ 证明「summary.project_id 优先」；run B 的页分属两个项目
    # → 多项目「、」连接；run C 只有汇总 → 走 summary.project_id。
    seed_project(app, "p_x", "汇总项目")
    seed_project(app, "p_evt", "事件项目")
    seed_project(app, "p_b1", "项目乙")
    seed_project(app, "p_b2", "项目丙")
    seed_project(app, "p_y", "项目C")
    seed_file(app, "p1", "p_evt")
    seed_file(app, "p2", "p_evt")
    seed_file(app, "p3", "p_b1")
    seed_file(app, "p4", "p_b2")
    # --- run A ---
    seed_event(
        app,
        ts=1000,
        run_id="ar_a",
        page_id="p1",
        provider="mimo",
        model="m1",
        kind="detect",
        tok_uncached_in=10,
        tok_cache_read=2,
        tok_cache_write=1,
        tok_out=5,
        tok_reasoning=2,
        tok_total=18,
        latency_ms=100,
        image_count=2,
    )
    seed_event(
        app,
        ts=2000,
        run_id="ar_a",
        page_id="p2",
        provider="mimo",
        model="m1",
        kind="translate",
        tok_uncached_in=20,
        tok_cache_read=3,
        tok_out=7,
        tok_reasoning=3,
        tok_total=30,
        latency_ms=200,
        image_count=0,
    )
    seed_event(
        app,
        ts=3000,
        run_id="ar_a",
        page_id="p2",
        provider="deepseek",
        model="m2",
        kind="translate",
        ok=0,
        error_code="LLM_TIMEOUT",
        latency_ms=50,
        image_count=None,
    )
    seed_summary(
        app,
        "ar_a",
        project_id="p_x",
        status="done",
        pages_total=10,
        pages_done=8,
        pages_failed=1,
        boxes=37,
        step_stats_json=json.dumps(
            [
                # 两个 mark 步：boxes 取 max(37,30)=37，pages 取 max(8,10)=10（分别取最大）
                {"index": 0, "signature": "mark", "tags": ["mark"], "tool": "local",
                 "pages": 8, "pages_failed": 0, "boxes": 37, "elapsed_ms": 10},
                {"index": 1, "signature": "ocr", "tags": ["ocr"], "tool": "llm",
                 "pages": 8, "pages_failed": 0, "boxes": 20, "elapsed_ms": 20},
                {"index": 2, "signature": "translate", "tags": ["translate"], "tool": "llm",
                 "pages": 8, "pages_failed": 0, "boxes": 12, "elapsed_ms": 30},
                {"index": 3, "signature": "mark", "tags": ["mark"], "tool": "local",
                 "pages": 10, "pages_failed": 0, "boxes": 30, "elapsed_ms": 40},
            ],
            ensure_ascii=False,
        ),
        elapsed_ms=90000,
        started_at=500,
        finished_at=90500,
    )
    # --- run B（无 run 汇总：旧历史 run）---
    seed_event(
        app,
        ts=4000,
        run_id="ar_b",
        page_id="p3",
        provider="ollama",
        model="m3",
        kind="recognize",
        tok_uncached_in=5,
        tok_out=2,
        tok_total=7,
        latency_ms=300,
        image_count=1,
    )
    seed_event(
        app,
        ts=5000,
        run_id="ar_b",
        page_id="p4",
        provider="ollama",
        model="m3",
        kind="recognize",
        tok_uncached_in=6,
        tok_out=4,
        tok_total=10,
        latency_ms=700,
        image_count=None,
    )
    # --- run C（仅汇总，无 LLM 调用：纯本地 / 排队取消）---
    seed_summary(
        app,
        "ar_c",
        project_id="p_y",
        status="cancelled",
        pages_total=3,
        pages_done=3,
        pages_failed=0,
        boxes=5,
        elapsed_ms=1200,
        started_at=100,
        finished_at=1300,
    )
    # --- 无 run_id：2026-12-28 两次（不同模型/场景）---
    seed_event(
        app,
        ts=6000,
        run_id=None,
        day="2026-12-28",
        provider="ollama",
        model="m3",
        kind="test",
        tok_uncached_in=1,
        tok_out=1,
        tok_total=2,
        latency_ms=10,
        image_count=None,
    )
    seed_event(
        app,
        ts=7000,
        run_id=None,
        day="2026-12-28",
        provider="mimo",
        model="m1",
        kind="other",
        ok=0,
        error_code="LLM_UPSTREAM_ERROR",
        latency_ms=20,
        image_count=None,
    )
    # --- 无 run_id：2026-12-27 一次 ---
    seed_event(
        app,
        ts=8000,
        run_id=None,
        day="2026-12-27",
        provider="mimo",
        model="m1",
        kind="test",
        latency_ms=30,
        image_count=None,
    )


# ---------------------------------------------------------------------------
# 1. 聚合
# ---------------------------------------------------------------------------
def test_usage_runs_groups_by_task_with_pages_boxes_tokens_and_elapsed(make_app):
    app = make_app()
    seed_scenario(app)
    api = Asgi(app)
    res = api.get("/local/v1/llm/usage/runs")
    assert res.status_code == 200, res.text
    body = res.json()

    # 不再逐请求：没有 items；一条 run = 一条
    assert "items" not in body
    assert body["total_groups"] == 5
    assert body["run_groups"] == 3 and body["other_groups"] == 2
    assert body["shown_groups"] == 5 and body["limit"] == 200
    assert body["uploaded_to_server"] is False
    assert "rules" in body and "总框数" in body["rules"]["boxes"] and "去重 page_id" in body["rules"]["pages"]
    assert "项目名字" in body["rules"]["project"] and "未知项目" in body["rules"]["project"]
    assert "框选数量" in body["rules"]["stages"] and "旧记录" in body["rules"]["stages"]

    groups = body["groups"]
    # 时间倒序：A(90500) → 其他 12-27(8000) → 其他 12-28(7000) → B(5000) → C(1300)
    assert [g["group_id"] for g in groups] == [
        "run:ar_a",
        "other|2026-12-27",
        "other|2026-12-28",
        "run:ar_b",
        "run:ar_c",
    ]
    a, other27, other28, b, c = groups
    # 不再带逐请求字段
    for field in ("id", "ts", "latencyMs", "imageCount"):
        assert field not in a

    # --- run A：run 汇总优先 ---
    assert a["group_type"] == "run" and a["run_id"] == "ar_a" and a["label"] == "自动化任务"
    assert a["project_id"] == "p_x" and a["run_status"] == "done"
    # Round24-E：项目名优先 summary.project_id（p_x=汇总项目），不被事件页的「事件项目」覆盖
    assert a["project_name"] == "汇总项目" and a["project_names"] == ["汇总项目"]
    assert a["started_at"] == 500 and a["finished_at"] == 90500 and a["time_source"] == "run"
    assert a["pages"] == 10 and a["pages_source"] == "run"
    assert a["pages_total"] == 10 and a["pages_done"] == 8 and a["pages_failed"] == 1
    assert a["boxes"] == 37 and a["boxes_source"] == "run"
    # 分步数量：mark 两取 max(boxes)=37 / max(pages)=10；ocr=20/8；translate=12/8
    assert a["mark_boxes"] == 37 and a["mark_pages"] == 10
    assert a["recognize_boxes"] == 20 and a["recognize_pages"] == 8
    assert a["translate_boxes"] == 12 and a["translate_pages"] == 8
    assert a["step_stats_source"] == "run"
    assert a["calls"] == 3 and a["ok_calls"] == 2 and a["failed_calls"] == 1
    assert a["tok_uncached_in"] == 30 and a["tok_cache_read"] == 5 and a["tok_cache_write"] == 1
    assert a["tok_out"] == 12 and a["tok_reasoning"] == 5 and a["tok_total"] == 48
    assert a["llm_latency_ms"] == 350
    assert a["elapsed_ms"] == 90000 and a["elapsed_source"] == "run" and a["run_elapsed_ms"] == 90000
    assert a["images_total"] == 2 and a["images_recorded"] == 2 and a["images_missing"] == 1
    assert a["image_count"] == 2
    assert a["providers"] == ["mimo", "deepseek"]
    assert a["models"] == ["m1", "m2"]
    assert a["kinds"] == ["translate", "detect"]
    assert a["profiles"] == ["legacy"]
    assert a["error_codes"] == ["LLM_TIMEOUT"]

    # --- 旧 run B：无汇总 → 去重页数 / 框数 — / LLM 耗时之和 ---
    assert b["run_id"] == "ar_b" and b["run_status"] is None and b["project_id"] is None
    # 旧 run：page_id(p3→项目乙, p4→项目丙) → 多项目按事件出现顺序「、」连接
    assert b["project_name"] == "项目乙、项目丙" and b["project_names"] == ["项目乙", "项目丙"]
    assert b["started_at"] == 4000 and b["finished_at"] == 5000 and b["time_source"] == "events"
    assert b["pages"] == 2 and b["pages_source"] == "events_distinct"
    assert b["pages_total"] is None and b["pages_done"] is None and b["pages_failed"] is None
    assert b["boxes"] is None and b["boxes_source"] == "unknown"
    # 旧记录无 step_stats：分步数量全 null（不按事件猜，不写 0）
    assert b["mark_boxes"] is None and b["mark_pages"] is None
    assert b["recognize_boxes"] is None and b["recognize_pages"] is None
    assert b["translate_boxes"] is None and b["translate_pages"] is None
    assert b["step_stats_source"] == "unknown"
    assert b["calls"] == 2 and b["ok_calls"] == 2 and b["failed_calls"] == 0
    assert b["tok_uncached_in"] == 11 and b["tok_out"] == 6 and b["tok_total"] == 17
    assert b["llm_latency_ms"] == 1000
    assert b["elapsed_ms"] == 1000 and b["elapsed_source"] == "llm_sum" and b["run_elapsed_ms"] is None
    assert b["images_total"] == 1 and b["images_recorded"] == 1 and b["images_missing"] == 1
    assert b["image_count"] == 1
    assert b["models"] == ["m3"] and b["providers"] == ["ollama"] and b["kinds"] == ["recognize"]

    # --- run C：只有汇总、无 LLM 调用也展示 ---
    assert c["run_id"] == "ar_c" and c["run_status"] == "cancelled" and c["project_id"] == "p_y"
    assert c["project_name"] == "项目C" and c["project_names"] == ["项目C"]
    assert c["calls"] == 0 and c["tok_total"] == 0 and c["ok_calls"] == 0 and c["failed_calls"] == 0
    assert c["pages"] == 3 and c["pages_source"] == "run" and c["boxes"] == 5
    # 有 summary 但 step_stats_json 为 NULL（升级前落盘的 run）：分步数量仍为 null
    assert c["step_stats_source"] == "unknown"
    assert c["mark_boxes"] is None and c["recognize_boxes"] is None and c["translate_boxes"] is None
    assert c["elapsed_ms"] == 1200 and c["elapsed_source"] == "run"
    assert c["images_total"] == 0 and c["images_recorded"] == 0 and c["images_missing"] == 0
    assert c["image_count"] is None
    assert c["models"] == [] and c["providers"] == [] and c["kinds"] == []
    assert c["started_at"] == 100 and c["finished_at"] == 1300

    # --- 其他 / 手动调用：按 day 聚合（不逐请求）---
    assert other28["group_type"] == "other" and other28["run_id"] is None
    assert other28["label"] == "其他 / 手动调用" and other28["day"] == "2026-12-28"
    # 其他/手动调用不归属项目，也不带分步统计
    assert other28["project_name"] is None and other28["project_names"] == []
    assert other28["mark_boxes"] is None and other28["mark_pages"] is None
    assert other28["recognize_boxes"] is None and other28["recognize_pages"] is None
    assert other28["translate_boxes"] is None and other28["translate_pages"] is None
    assert other28["step_stats_source"] == "unknown"
    assert other28["calls"] == 2 and other28["ok_calls"] == 1 and other28["failed_calls"] == 1
    assert other28["pages"] is None and other28["pages_source"] == "unknown"
    assert other28["boxes"] is None and other28["boxes_source"] == "unknown"
    assert other28["elapsed_ms"] == 30 and other28["elapsed_source"] == "llm_sum"
    assert other28["tok_uncached_in"] == 1 and other28["tok_total"] == 2
    assert other28["images_total"] == 0 and other28["images_recorded"] == 0 and other28["images_missing"] == 2
    assert other28["image_count"] is None
    assert other28["providers"] == ["mimo", "ollama"] and other28["models"] == ["m1", "m3"]
    assert other28["kinds"] == ["other", "test"]
    assert other28["error_codes"] == ["LLM_UPSTREAM_ERROR"]
    assert other27["day"] == "2026-12-27" and other27["calls"] == 1 and other27["elapsed_ms"] == 30

    # --- 全库 summary（不受 limit 影响）---
    s = body["summary"]
    assert s["events"] == 8 and s["ok_events"] == 6 and s["failed_events"] == 2
    assert s["tok_uncached_in"] == 42
    assert s["tok_cache_read"] == 5 and s["tok_cache_write"] == 1
    assert s["tok_out"] == 19 and s["tok_reasoning"] == 5 and s["tok_total"] == 67
    assert s["llm_latency_ms"] == 1410
    assert s["images_total"] == 3 and s["images_recorded"] == 3 and s["images_missing"] == 5
    assert s["image_count"] == 3
    assert s["run_groups"] == 3 and s["other_groups"] == 2 and s["total_groups"] == 5


def test_usage_runs_limit_paging_and_validation(make_app):
    app = make_app()
    seed_scenario(app)
    api = Asgi(app)
    body = api.get("/local/v1/llm/usage/runs", params={"limit": 2}).json()
    assert body["total_groups"] == 5
    assert body["shown_groups"] == 2 and body["limit"] == 2
    assert [g["group_id"] for g in body["groups"]] == ["run:ar_a", "other|2026-12-27"]
    # summary 仍是全库（不是只算前 2 个合集）
    assert body["summary"]["events"] == 8

    empty_limit = api.get("/local/v1/llm/usage/runs", params={"limit": 0})
    assert empty_limit.status_code == 422
    too_large = api.get("/local/v1/llm/usage/runs", params={"limit": 501})
    assert too_large.status_code == 422
    assert api.get("/local/v1/llm/usage/runs", params={"limit": 500}).status_code == 200


def test_usage_runs_empty_database(make_app):
    app = make_app()
    api = Asgi(app)
    body = api.get("/local/v1/llm/usage/runs").json()
    assert body["groups"] == []
    assert body["total_groups"] == 0 and body["shown_groups"] == 0
    assert body["summary"]["events"] == 0 and body["summary"]["image_count"] is None


# ---------------------------------------------------------------------------
# 2. 旧库兼容：没有 llm_run_summary 表时降级为仅事件推导
# ---------------------------------------------------------------------------
class _EventsOnlyDB:
    def __init__(self, rows):
        self.rows = rows

    def query_all(self, sql, params=()):
        if "llm_run_summary" in sql:
            raise sqlite3.OperationalError("no such table: llm_run_summary")
        return self.rows


def test_aggregate_degrades_when_summary_table_missing():
    rows = [
        {
            "ts": 1000,
            "day": "2026-12-28",
            "run_id": "ar_old",
            "page_id": "p1",
            "profile_id": "legacy",
            "provider": "mimo",
            "model": "m1",
            "kind": "translate",
            "ok": 1,
            "error_code": None,
            "tok_uncached_in": 10,
            "tok_cache_read": 2,
            "tok_cache_write": 0,
            "tok_out": 5,
            "tok_reasoning": 1,
            "tok_total": 17,
            "latency_ms": 80,
            "image_count": None,
        },
        {
            "ts": 2000,
            "day": "2026-12-28",
            "run_id": "ar_old",
            "page_id": "p2",
            "profile_id": "legacy",
            "provider": "mimo",
            "model": "m1",
            "kind": "translate",
            "ok": 1,
            "error_code": None,
            "tok_uncached_in": 5,
            "tok_cache_read": 0,
            "tok_cache_write": 0,
            "tok_out": 3,
            "tok_reasoning": 0,
            "tok_total": 8,
            "latency_ms": 20,
            "image_count": None,
        },
    ]
    body = aggregate_usage_runs(_EventsOnlyDB(rows), limit=10)
    group = body["groups"][0]
    assert group["run_id"] == "ar_old"
    assert group["pages"] == 2 and group["pages_source"] == "events_distinct"
    assert group["boxes"] is None and group["boxes_source"] == "unknown"
    assert group["elapsed_ms"] == 100 and group["elapsed_source"] == "llm_sum"
    assert group["tok_total"] == 25 and group["calls"] == 2
    assert group["image_count"] is None and group["images_missing"] == 2
    # 旧库/缺表：项目名与分步数量均无法确定 → null（不编造）
    assert group["project_name"] is None and group["project_names"] == []
    assert group["mark_boxes"] is None and group["mark_pages"] is None
    assert group["recognize_boxes"] is None and group["recognize_pages"] is None
    assert group["translate_boxes"] is None and group["translate_pages"] is None
    assert group["step_stats_source"] == "unknown"
    assert body["total_groups"] == 1


class _LegacySummaryDB:
    """模拟「表已是旧 schema、尚未 ALTER 出 step_stats_json 列」的旧库（读降级用）。"""

    def __init__(self, event_rows, summary_rows):
        self.event_rows = event_rows
        self.summary_rows = summary_rows

    def query_all(self, sql, params=()):
        if "llm_run_summary" in sql:
            if "step_stats_json" in sql:
                raise sqlite3.OperationalError("no such column: step_stats_json")
            return self.summary_rows
        if "FROM project" in sql or "FROM file" in sql:
            return []
        return self.event_rows


def test_aggregate_degrades_when_old_summary_table_lacks_step_stats_column():
    event_rows = [
        {
            "ts": 1000,
            "day": "2026-12-28",
            "run_id": "ar_legacy",
            "page_id": "p1",
            "profile_id": "legacy",
            "provider": "mimo",
            "model": "m1",
            "kind": "translate",
            "ok": 1,
            "error_code": None,
            "tok_uncached_in": 10,
            "tok_cache_read": 0,
            "tok_cache_write": 0,
            "tok_out": 5,
            "tok_reasoning": 1,
            "tok_total": 15,
            "latency_ms": 80,
            "image_count": None,
        }
    ]
    summary_rows = [
        {
            "run_id": "ar_legacy",
            "project_id": None,
            "status": "done",
            "pages_total": 6,
            "pages_done": 5,
            "pages_failed": 1,
            "boxes": 9,
            "elapsed_ms": 2000,
            "started_at": 100,
            "finished_at": 2100,
        }
    ]
    body = aggregate_usage_runs(_LegacySummaryDB(event_rows, summary_rows), limit=10)
    group = body["groups"][0]
    # 旧 schema 不含 step_stats_json：仍读取 run 汇总（页数/框数/耗时），分步数量为 null
    assert group["pages"] == 6 and group["pages_source"] == "run"
    assert group["boxes"] == 9 and group["boxes_source"] == "run"
    assert group["elapsed_ms"] == 2000 and group["elapsed_source"] == "run"
    assert group["mark_boxes"] is None and group["recognize_boxes"] is None
    assert group["translate_boxes"] is None and group["step_stats_source"] == "unknown"
    assert group["project_name"] is None


def test_project_name_and_stage_stats_mapping_for_new_records(make_app):
    """Round24-E 映射细则：组合步、同类多步、0 框、仅 font 步、坏 JSON、多项目顺序、
    summary.project_id 失效回退事件、无法映射。"""
    app = make_app()
    seed_project(app, "p_1", "项目一")
    seed_project(app, "p_2", "项目二")
    seed_file(app, "f1", "p_1")
    seed_file(app, "f2", "p_2")

    # 组合步 + 多个同类别步骤 + 0 框：mark+ocr 同时计入框选与识别；font 步不计入任何分步
    seed_event(app, ts=100, run_id="ar_combine", page_id="f1")
    seed_summary(
        app,
        "ar_combine",
        project_id="p_1",
        boxes=8,
        step_stats_json=json.dumps(
            [
                {"index": 0, "tags": ["mark", "ocr"], "boxes": 5, "pages": 2},
                {"index": 1, "tags": ["extract"], "boxes": 8, "pages": 1},
                {"index": 2, "tags": ["translate"], "boxes": 0, "pages": 3},
                {"index": 3, "tags": ["font"], "boxes": 99, "pages": 9},
            ],
            ensure_ascii=False,
        ),
    )
    # 只有非分步步骤（font/export）→ 没有任何匹配 step → 全部 null（不是 0）
    seed_summary(
        app,
        "ar_nostage",
        project_id="p_1",
        boxes=99,
        step_stats_json=json.dumps(
            [
                {"index": 0, "tags": ["font"], "boxes": 99, "pages": 5},
                {"index": 1, "tags": ["export"], "boxes": 0, "pages": 5},
            ],
            ensure_ascii=False,
        ),
    )
    # step_stats_json 损坏 → 无法确定（全部 null，source=unknown），不抛错
    seed_summary(app, "ar_badjson", project_id="p_1", step_stats_json="{not-json")
    # 旧 run：多项目按事件首次出现顺序连接；未登记/已删除的 page_id 忽略
    seed_event(app, ts=200, run_id="ar_multi", page_id="f2")
    seed_event(app, ts=300, run_id="ar_multi", page_id="f1")
    seed_event(app, ts=400, run_id="ar_multi", page_id="f_deleted")
    # summary.project_id 已失效（项目不存在）→ 回退事件页推导
    seed_event(app, ts=500, run_id="ar_fallback", page_id="f1")
    seed_summary(app, "ar_fallback", project_id="p_missing")
    # 无法解析任何项目（页已删除且无汇总）→ null
    seed_event(app, ts=600, run_id="ar_unknown", page_id="f_deleted")

    body = Asgi(app).get("/local/v1/llm/usage/runs").json()
    groups = {g["run_id"]: g for g in body["groups"]}

    combine = groups["ar_combine"]
    assert combine["project_name"] == "项目一" and combine["project_names"] == ["项目一"]
    assert combine["mark_boxes"] == 5 and combine["mark_pages"] == 2
    # 识别 class = ocr/extract：mark+ocr 步(5/2) 与 extract 步(8/1) 取 max → 8 框 / 2 页
    assert combine["recognize_boxes"] == 8 and combine["recognize_pages"] == 2
    assert combine["translate_boxes"] == 0 and combine["translate_pages"] == 3
    assert combine["step_stats_source"] == "run"

    nostage = groups["ar_nostage"]
    assert nostage["mark_boxes"] is None and nostage["mark_pages"] is None
    assert nostage["recognize_boxes"] is None and nostage["recognize_pages"] is None
    assert nostage["translate_boxes"] is None and nostage["translate_pages"] is None
    assert nostage["step_stats_source"] == "run"

    bad = groups["ar_badjson"]
    assert bad["mark_boxes"] is None and bad["recognize_boxes"] is None
    assert bad["translate_boxes"] is None and bad["translate_pages"] is None
    assert bad["step_stats_source"] == "unknown"

    multi = groups["ar_multi"]
    assert multi["project_id"] is None and multi["project_names"] == ["项目二", "项目一"]
    assert multi["project_name"] == "项目二、项目一"
    assert multi["mark_boxes"] is None and multi["step_stats_source"] == "unknown"

    fallback = groups["ar_fallback"]
    assert fallback["project_name"] == "项目一" and fallback["project_names"] == ["项目一"]
    assert fallback["step_stats_source"] == "unknown"

    unknown = groups["ar_unknown"]
    assert unknown["project_name"] is None and unknown["project_names"] == []


# ---------------------------------------------------------------------------
# 3. 迁移 + run 汇总写入
# ---------------------------------------------------------------------------
def test_run_summary_table_is_created_additively_without_user_version_bump(tmp_path: Path):
    path = tmp_path / "run-summary.db"
    db = Database(path)
    cols = {row["name"] for row in db.query_all("PRAGMA table_info(llm_run_summary)")}
    assert {
        "run_id",
        "project_id",
        "status",
        "pages_total",
        "pages_done",
        "pages_failed",
        "boxes",
        "step_stats_json",
        "elapsed_ms",
        "started_at",
        "finished_at",
        "created_at",
        "updated_at",
    } <= cols
    assert db.schema_version == 3  # add-only：不改 user_version
    db.close()

    # 模拟 task-77 之前的旧库：没有 llm_run_summary 表 → 重开自动补表，幂等
    raw = sqlite3.connect(path)
    raw.execute("DROP TABLE llm_run_summary")
    raw.commit()
    raw.close()
    db = Database(path)
    tables = {row["name"] for row in db.query_all("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "llm_run_summary" in tables
    assert db.schema_version == 3
    db.close()


def test_old_run_summary_table_is_altered_to_add_step_stats_json(tmp_path: Path):
    """旧库（无 step_stats_json 列）打开时 add-only ALTER 补列；旧行保留且新列为 NULL。"""
    path = tmp_path / "run-summary-old-schema.db"
    raw = sqlite3.connect(path)
    raw.executescript(
        """
        CREATE TABLE llm_run_summary (
            run_id          TEXT PRIMARY KEY,
            project_id      TEXT,
            status          TEXT NOT NULL DEFAULT '',
            pages_total     INTEGER,
            pages_done      INTEGER,
            pages_failed    INTEGER,
            boxes           INTEGER,
            elapsed_ms      INTEGER,
            started_at      INTEGER,
            finished_at     INTEGER,
            created_at      INTEGER NOT NULL,
            updated_at      INTEGER NOT NULL
        );
        INSERT INTO llm_run_summary(run_id, project_id, status, pages_total, pages_done,
            pages_failed, boxes, elapsed_ms, started_at, finished_at, created_at, updated_at)
        VALUES ('ar_legacy', 'p_legacy', 'done', 4, 4, 0, 9, 500, 100, 600, 600, 600);
        """
    )
    raw.commit()
    raw.close()

    db = Database(path)
    try:
        cols = {row["name"] for row in db.query_all("PRAGMA table_info(llm_run_summary)")}
        assert "step_stats_json" in cols
        # add-only：不改 user_version，旧数据行保留，新列为 NULL（旧记录未保存分步统计）
        assert db.schema_version == 3
        row = dict(db.query_one("SELECT * FROM llm_run_summary WHERE run_id = ?", ("ar_legacy",)))
        assert row["project_id"] == "p_legacy" and row["boxes"] == 9
        assert row["pages_total"] == 4 and row["elapsed_ms"] == 500
        assert row["step_stats_json"] is None
    finally:
        db.close()


def test_persist_run_summary_uses_max_step_boxes_and_upserts(tmp_path: Path):
    from moeflow_client.api.automation import AutomationManager, RunState

    db = Database(tmp_path / "run-summary-unit.db")
    manager = AutomationManager(db=db, storage=None, llm=None, detector=None)
    try:
        state = RunState(
            id="ar_unit_1",
            project_id="p_1",
            plan=None,  # type: ignore[arg-type] - 单测只验证汇总落盘，不执行任务
            request={},
            created_at=1000,
            status="done",
            started_at=1100,
            finished_at=2100,
            progress={"files_total": 5, "files_done": 4, "files_failed": 1},
            step_stats=[
                {
                    "index": 0,
                    "signature": "mark",
                    "tags": ["mark"],
                    "tool": "local",
                    "pages": 2,
                    "pages_failed": 0,
                    "boxes": 2,
                    "elapsed_ms": 5,
                    "started_at": 1100,
                    "finished_at": 1200,
                    "organize_only": False,
                    "label": "框选",
                    "secret": "drop-me",
                },
                {"index": 1, "signature": "ocr", "tags": ["ocr"], "tool": "local", "pages": 2, "boxes": 7},
                {"index": 2, "signature": "translate", "tags": ["translate"], "tool": "llm", "pages": 2, "boxes": 7},
                {"index": 3, "signature": "font", "tags": ["font"], "tool": "local", "pages": 2, "boxes": 0},
            ],
        )
        manager._persist_run_summary(state)
        row = dict(db.query_one("SELECT * FROM llm_run_summary WHERE run_id = ?", ("ar_unit_1",)))
        assert row["project_id"] == "p_1" and row["status"] == "done"
        assert row["pages_total"] == 5 and row["pages_done"] == 4 and row["pages_failed"] == 1
        assert row["boxes"] == 7  # 各步最大值，不是 2+7+7+0=16
        assert row["elapsed_ms"] == 1000
        assert row["started_at"] == 1100 and row["finished_at"] == 2100
        # Round24-E：step_stats 以紧凑 JSON 落盘；只保留白名单字段，中文不转义
        raw_json = row["step_stats_json"]
        assert raw_json.startswith('[{"index":0') and ", " not in raw_json
        assert "框选" in raw_json and "\\u" not in raw_json
        stored = json.loads(raw_json)
        assert [item["boxes"] for item in stored] == [2, 7, 7, 0]
        assert stored[0]["tags"] == ["mark"] and stored[0]["label"] == "框选"
        assert "secret" not in stored[0]
        assert set(stored[0]) <= {
            "index", "signature", "tags", "tool", "pages", "pages_failed", "boxes",
            "elapsed_ms", "started_at", "finished_at", "organize_only", "label",
        }

        # 再落一次（同 run upsert）：不重复、字段更新
        state.status = "cancelled"
        state.finished_at = 2200
        state.progress = {"files_total": 5, "files_done": 0, "files_failed": 0}
        state.step_stats = []
        manager._persist_run_summary(state)
        rows = db.query_all("SELECT * FROM llm_run_summary WHERE run_id = ?", ("ar_unit_1",))
        assert len(rows) == 1
        row = dict(rows[0])
        assert row["status"] == "cancelled" and row["boxes"] == 0 and row["elapsed_ms"] == 1100
        assert row["step_stats_json"] == "[]"
        assert row["updated_at"] >= row["created_at"]

        # 排队取消（无 started_at/finished_at / 无 step_stats）也落一条
        queued = RunState(
            id="ar_unit_2",
            project_id="p_2",
            plan=None,  # type: ignore[arg-type]
            request={},
            created_at=3000,
            status="cancelled",
            finished_at=3100,
            progress={"files_total": 2, "files_done": 0, "files_failed": 0},
            step_stats=[],
        )
        manager._persist_run_summary(queued)
        row2 = dict(db.query_one("SELECT * FROM llm_run_summary WHERE run_id = ?", ("ar_unit_2",)))
        assert row2["status"] == "cancelled" and row2["pages_total"] == 2
        assert row2["boxes"] == 0 and row2["elapsed_ms"] == 0 and row2["started_at"] is None
        assert row2["step_stats_json"] == "[]"
    finally:
        manager._pool.shutdown(wait=False, cancel_futures=True)
        db.close()


def test_persist_run_summary_degrades_when_old_table_lacks_step_stats_json(tmp_path: Path):
    """极旧库（未补 step_stats_json 列）落盘：降级为不含分步统计的汇总写入，不抛错。"""
    from moeflow_client.api.automation import AutomationManager, RunState

    path = tmp_path / "run-summary-legacy-write.db"
    raw = sqlite3.connect(path)
    raw.executescript(
        """
        CREATE TABLE llm_run_summary (
            run_id          TEXT PRIMARY KEY,
            project_id      TEXT,
            status          TEXT NOT NULL DEFAULT '',
            pages_total     INTEGER,
            pages_done      INTEGER,
            pages_failed    INTEGER,
            boxes           INTEGER,
            elapsed_ms      INTEGER,
            started_at      INTEGER,
            finished_at     INTEGER,
            created_at      INTEGER NOT NULL,
            updated_at      INTEGER NOT NULL
        );
        """
    )
    raw.commit()
    raw.close()

    class _OldDB:
        def __init__(self) -> None:
            self.conn = sqlite3.connect(str(path), isolation_level=None)
            self.conn.row_factory = sqlite3.Row

        @contextmanager
        def transaction(self):
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.rollback()
                raise
            else:
                self.conn.commit()

        def close(self) -> None:
            self.conn.close()

    old_db = _OldDB()
    manager = AutomationManager(db=old_db, storage=None, llm=None, detector=None)  # type: ignore[arg-type]
    try:
        state = RunState(
            id="ar_old_db",
            project_id="p_old",
            plan=None,  # type: ignore[arg-type]
            request={},
            created_at=1000,
            status="done",
            started_at=1100,
            finished_at=2100,
            progress={"files_total": 3, "files_done": 3, "files_failed": 0},
            step_stats=[{"index": 0, "tags": ["mark"], "boxes": 6, "pages": 3}],
        )
        manager._persist_run_summary(state)  # 不抛错
        row = dict(
            old_db.conn.execute(
                "SELECT * FROM llm_run_summary WHERE run_id = ?", ("ar_old_db",)
            ).fetchone()
        )
        assert row["project_id"] == "p_old" and row["status"] == "done"
        assert row["boxes"] == 6 and row["pages_total"] == 3 and row["elapsed_ms"] == 1000
        cols = {item[1] for item in old_db.conn.execute("PRAGMA table_info(llm_run_summary)")}
        assert "step_stats_json" not in cols
    finally:
        manager._pool.shutdown(wait=False, cancel_futures=True)
        old_db.close()
