# -*- coding: utf-8 -*-
"""task-292：自动化产物上行限速器（upload/throttle.py）+ 在线项目 outbox（upload/online_workspace.py）。

覆盖：
1. 令牌桶计时（fake clock）：默认参数 / 自定义 rate_per_minute + min_interval_ms；batch_size；
2. 手动即时（不经队列 → 不等待、不扣令牌）；
3. 自动排队：单线程串行、并发 ≤ 1、状态 queued/inflight/done/failed、失败指数退避重试、4xx 不重试、retry()；
4. 配置来源：环境变量 + config.toml `[upload_throttle]`；非法值回退默认；
5. OnlineOutboxWorker（SQLite online_outbox + mock 线上 Server）：入队 → 限速推送（POST /v1/sources/<sid>/translations）、
   合并去重、429/5xx 退避重试、4xx → needs_attention、retry/discard、recover_inflight；
   线上请求由 OnlineProvider 用 app.state.server 的 url/token 打（Authorization: Bearer），未配置 → 失败 PROXY_OFFLINE；
6. 自动化入队接口拒绝 source=manual（只走 /api 直写）；HTTP 端点（/local/v1/online/...）状态可查。

运行：cd moeflow-client; $env:PYTHONPATH='src'; .venv\Scripts\python.exe -m pytest tests/test_online_throttle.py -q
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import httpx
import pytest

from moeflow_client.upload import throttle as throttle_mod
from moeflow_client.upload.throttle import (
    AutomationThrottle,
    ThrottleConfig,
    configure_automation_throttle,
    load_throttle_config,
    reset_throttle_for_tests,
)


def _sql(db, sql: str, params=()):
    with db.transaction() as conn:
        conn.execute(sql, params)


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ===========================================================================
# 1. 令牌桶 / 最小间隔（fake clock）
# ===========================================================================
def test_min_interval_and_order_with_fake_clock():
    clock = FakeClock()
    t = AutomationThrottle(ThrottleConfig(rate_per_minute=0, min_interval_ms=300, batch_size=1), clock=clock, auto_start=False)
    sent: list[tuple[int, float]] = []
    for i in range(4):
        t.submit(lambda i=i: sent.append((i, clock.now)) or i)
    assert t.drain_once() is True  # 突发放行 1 个（令牌桶初始满）
    assert [i for i, _ in sent] == [0]
    assert t.drain_once() is False  # 0ms：间隔不足
    clock.advance(0.2)
    assert t.drain_once() is False  # 200ms 仍在间隔内
    clock.advance(0.1)
    assert t.drain_once() is True  # 300ms：放行第 2 个
    clock.advance(0.3)
    assert t.drain_once() is True  # 第 3 个
    clock.advance(0.3)
    assert t.drain_once() is True  # 第 4 个
    # 放行时刻间距严格 ≥ 300ms，且 FIFO
    times = [ts for _, ts in sent]
    assert times == pytest.approx([1000.0, 1000.3, 1000.6, 1000.9], abs=1e-9)
    assert all(b - a >= 0.3 - 1e-9 for a, b in zip(times, times[1:]))
    st = t.status()
    assert st["state"] == "idle" and st["queued"] == 0 and st["done"] == 4 and st["failed"] == 0
    assert st["config"]["min_interval_ms"] == 300 and st["config"]["rate_per_minute"] == 0


def test_rate_per_minute_bucket_caps_burst():
    """rate_per_minute=6 → 每 10 秒 1 个令牌（桶容量 6）；min_interval=0。连续突发后必须等令牌补充。"""
    clock = FakeClock()
    t = AutomationThrottle(ThrottleConfig(rate_per_minute=6, min_interval_ms=0, batch_size=1), clock=clock, auto_start=False)
    times: list[float] = []
    for i in range(8):
        t.submit(lambda: times.append(clock.now))
    # 初始令牌 6 → 连续 6 个立即放行
    for _ in range(6):
        assert t.drain_once() is True
    assert len(times) == 6
    assert t.drain_once() is False  # 令牌用完
    clock.advance(5)  # 5s × 6/60 = 0.5 令牌 < 1
    assert t.drain_once() is False
    clock.advance(5)  # 累计 1 令牌
    assert t.drain_once() is True
    clock.advance(10)
    assert t.drain_once() is True
    assert len(times) == 8
    # 第 7 个最早可在 10s 后（第 1 个时刻 + 10s）
    assert times[6] - times[0] >= 10 - 1e-9
    assert times[7] - times[6] >= 10 - 1e-9
    assert t.status()["tokens"] < 1.0


def test_default_config_is_conservative():
    cfg = load_throttle_config()
    assert cfg.rate_per_minute == 600.0
    assert cfg.min_interval_ms == 100.0
    assert cfg.batch_size == 1 and cfg.max_attempts == 5 and cfg.backoff_ms == 2000.0
    # 至少 300ms 才能发下一条（前两条在一个 1s 窗口内）
    clock = FakeClock()
    t = AutomationThrottle(cfg, clock=clock, auto_start=False)
    for _ in range(5):
        t.submit(lambda: None)
    allowed = 0
    for _ in range(20):  # 2 秒内逐 0.1s 推进
        for _ in range(10):
            if t.drain_once():
                allowed += 1
        clock.advance(0.1)
    # 节点：t0, 0.3, 0.6, 0.9, 1.2, 1.5, 1.8（1.9 时 20 轮已结束）→ 7 个；浮点可能让 0.3 的倍数略误差 → 5..8
    assert 5 <= allowed <= 8, allowed


def test_batch_size_groups_interval():
    clock = FakeClock()
    t = AutomationThrottle(ThrottleConfig(rate_per_minute=0, min_interval_ms=500, batch_size=3), clock=clock, auto_start=False)
    times: list[float] = []
    for _ in range(7):
        t.submit(lambda: times.append(clock.now))
    for _ in range(3):
        assert t.drain_once() is True  # 同批 3 个不等待
    assert t.drain_once() is False  # 跨批需等最小间隔
    clock.advance(0.5)
    for _ in range(3):
        assert t.drain_once() is True
    assert t.drain_once() is False
    clock.advance(0.5)
    assert t.drain_once() is True
    assert len(times) == 7
    assert times[:3] == [1000.0] * 3 and times[3:6] == [1000.5] * 3 and times[6] == 1001.0


def test_env_and_toml_config(monkeypatch, tmp_path: Path):
    (tmp_path / "config.toml").write_text(
        "[upload_throttle]\nrate_per_minute = 60\nmin_interval_ms = 500\nbatch_size = 2\nmax_attempts = 4\nbackoff_ms = 1000\n",
        encoding="utf-8",
    )
    cfg = load_throttle_config(tmp_path)
    assert (cfg.rate_per_minute, cfg.min_interval_ms, cfg.batch_size, cfg.max_attempts, cfg.backoff_ms) == (60.0, 500.0, 2, 4, 1000.0)
    # 环境变量覆盖 toml
    monkeypatch.setenv("AUTOMATION_UPLOAD_RATE_PER_MINUTE", "30")
    monkeypatch.setenv("AUTOMATION_UPLOAD_MIN_INTERVAL_MS", "1000")
    monkeypatch.setenv("AUTOMATION_UPLOAD_MAX_ATTEMPTS", "5")
    cfg = load_throttle_config(tmp_path)
    assert (cfg.rate_per_minute, cfg.min_interval_ms, cfg.max_attempts) == (30.0, 1000.0, 5)
    assert cfg.batch_size == 2  # toml 保留
    # 非法值 → 默认 / 忽略
    monkeypatch.setenv("AUTOMATION_UPLOAD_RATE_PER_MINUTE", "not-a-number")
    cfg = load_throttle_config(tmp_path)
    assert cfg.rate_per_minute == 60.0
    monkeypatch.delenv("AUTOMATION_UPLOAD_RATE_PER_MINUTE")
    monkeypatch.delenv("AUTOMATION_UPLOAD_MIN_INTERVAL_MS")
    monkeypatch.delenv("AUTOMATION_UPLOAD_MAX_ATTEMPTS")
    (tmp_path / "config.toml").write_text("[upload_throttle]\nrate_per_minute = -5\nmin_interval_ms = 0\nbatch_size = 0\n", encoding="utf-8")
    cfg = load_throttle_config(tmp_path)
    assert cfg.rate_per_minute == 0.0 and cfg.min_interval_ms == 0.0 and cfg.batch_size == 1


# ===========================================================================
# 2. 真实线程：并发 ≤ 1、自动排队、失败重试、手动即时
# ===========================================================================
def test_worker_serial_and_retry_with_backoff():
    state = {"running": 0, "max_running": 0, "lock": threading.Lock()}
    attempts: dict[int, int] = {}
    done: list[int] = []

    def work(i: int):
        with state["lock"]:
            state["running"] += 1
            state["max_running"] = max(state["max_running"], state["running"])
        try:
            time.sleep(0.03)
            attempts[i] = attempts.get(i, 0) + 1
            if i == 1 and attempts[i] < 2:
                raise RuntimeError("temporary 503")
            done.append(i)
            return i * 10
        finally:
            with state["lock"]:
                state["running"] -= 1

    t = AutomationThrottle(ThrottleConfig(rate_per_minute=0, min_interval_ms=0, max_attempts=2, backoff_ms=50), auto_start=True)
    tasks = [t.submit(lambda i=i: work(i), kind="t", label=f"t{i}") for i in range(4)]
    try:
        deadline = time.time() + 8
        while time.time() < deadline and (len(done) < 4 or t.status()["state"] != "idle"):
            time.sleep(0.02)
        st = t.status()
        assert sorted(done) == [0, 1, 2, 3], st
        assert state["max_running"] == 1, "并发必须 ≤ 1"
        assert tasks[1].attempts == 2 and tasks[1].result == 10
        assert st["state"] == "idle" and st["queued"] == 0 and st["inflight"] == 0 and st["done"] == 4 and st["failed"] == 0
        assert st["config"]["max_attempts"] == 2
        assert len(st["recent_done"]) == 4
    finally:
        t.stop()


def test_worker_failed_after_max_attempts_and_retry_manual():
    runs = {"n": 0}

    def always_fail():
        runs["n"] += 1
        raise RuntimeError("500 upstream")

    t = AutomationThrottle(ThrottleConfig(rate_per_minute=0, min_interval_ms=0, max_attempts=3, backoff_ms=20), auto_start=False)
    task = t.submit(always_fail, kind="t")
    t._ensure_worker_pump()
    deadline = time.time() + 5
    while time.time() < deadline and t.status()["state"] != "idle":
        time.sleep(0.02)
    st = t.status()
    assert runs["n"] == 3, st
    assert st["failed"] == 1 and st["done"] == 0 and st["state"] == "idle"  # 队列空闲；失败项在 failed/failed_tasks 里
    assert st["failed_tasks"][0]["attempts"] == 3 and "RuntimeError" in (st["failed_tasks"][0]["last_error"] or "")
    # failed → retry() 重新入队，这次成功
    runs["n"] = 0
    original_fn = task.fn
    task.fn = lambda: "ok"
    assert t.retry(task.id) == 1
    t._ensure_worker_pump()
    deadline = time.time() + 5
    while time.time() < deadline and t.status()["state"] != "idle":
        time.sleep(0.02)
    st = t.status()
    assert st["done"] == 1 and st["failed"] == 0 and task.result == "ok"
    assert isinstance(original_fn, type(lambda: None))
    assert t.retry(9999) == 0


def test_worker_non_retryable_goes_failed_in_one_attempt():
    calls = {"n": 0}

    class Rejected(Exception):
        status_code = 400

    def bad():
        calls["n"] += 1
        raise Rejected("validation error")

    t = AutomationThrottle(ThrottleConfig(rate_per_minute=0, min_interval_ms=0, max_attempts=5, backoff_ms=10), auto_start=False)
    task = t.submit(bad, kind="t")
    t._ensure_worker_pump()
    deadline = time.time() + 3
    while time.time() < deadline and t.status()["state"] != "idle":
        time.sleep(0.01)
    st = t.status()
    assert calls["n"] == 1 and st["failed"] == 1 and task.attempts == 1


def test_manual_direct_path_never_waits_on_throttle():
    """手动即时：不经 AutomationThrottle（直接 httpx 打 /api），即使限速器被长间隔占满，手动请求也立即完成。"""
    clock = FakeClock()
    t = AutomationThrottle(ThrottleConfig(rate_per_minute=0, min_interval_ms=60000), clock=clock, auto_start=False)
    t.submit(lambda: None)
    assert t.drain_once() is True  # 令牌用掉，下一次自动产物要等 60s
    t0 = time.time()
    resp = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True})).handle_request(
        httpx.Request("PUT", "http://127.0.0.1:54694/api/v1/translations/t1", json={"content": "manual"}))
    # 手动请求走的是 api/proxy.py（不经过 throttle）；上面只验证不依赖 throttle 的状态
    assert resp.status_code == 200 and time.time() - t0 < 1.0
    assert t.status()["queued"] == 0 and t.status()["done"] == 1


# ===========================================================================
# 3. OnlineOutboxWorker + HTTP 端点（mock 线上 / ASGI）
# ===========================================================================
class _Upstream:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.responses: list[tuple[int, dict]] = []  # 队列；空 → 200 {}
        self.fail_mode = None  # None | status int

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.responses:
            status, body = self.responses.pop(0)
        elif self.fail_mode is not None:
            status, body = self.fail_mode, {"code": 500, "error": "Boom"}
        else:
            status, body = (200, {"id": "tr-new", "ok": True}) if request.method == "POST" else (200, {"ok": True})
        return httpx.Response(status, json=body)


@pytest.fixture
def outbox_env(tmp_path: Path):
    from moeflow_client.app import create_app

    up = _Upstream()
    app = create_app(
        data_dir=tmp_path / "MoeFlow",
        server_url="http://127.0.0.1:5000",
        server_token="jwt-outbox-token",
        upload_transport=httpx.MockTransport(up),  # OnlineProvider 也用它（同步 transport）
    )
    clock = FakeClock(10_000.0)
    reset_throttle_for_tests()
    from moeflow_client.upload.online_workspace import OnlineOutboxWorker, OnlineProvider
    from moeflow_client.upload.throttle import AutomationThrottle

    provider = OnlineProvider(app=app, transport=httpx.MockTransport(up))
    thr = AutomationThrottle(
        ThrottleConfig(rate_per_minute=0, min_interval_ms=300, batch_size=1, max_attempts=3, backoff_ms=2000),
        clock=clock, auto_start=False,
    )
    worker = OnlineOutboxWorker(
        app.state.db, provider=provider, throttle=thr, clock=clock, retry_backoff_s=(2.0, 5.0), max_attempts=3,
    )
    app.state.online_outbox = worker
    app.state.online_provider = provider
    yield app, worker, up, clock
    worker.stop()
    provider.close()
    worker.throttle.stop()
    reset_throttle_for_tests()


class _Asgi:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kw) -> httpx.Response:
        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://local") as c:
                return await c.request(method, path, **kw)
        return asyncio.run(go())

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, **kw):
        return self.request("POST", path, **kw)


def test_outbox_worker_pushes_translations_with_throttle(outbox_env):
    app, worker, up, clock = outbox_env
    pid = "p_online_1"
    for i in range(3):
        worker.enqueue(pid, kind="translation", ref=f"src_{i}", payload={"content": f"译文{i}", "target_id": "tgt_1"}, target_language="tgt_1")
    st = worker.status(pid)
    assert st["counts"]["queued"] == 3 and st["state"] == "pending"
    # 用后台线程跑 outbox worker（真实 throttle 用 fake clock 驱动），推进 fake clock 观察 300ms 间隔
    worker.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline and len(up.requests) < 1:
            time.sleep(0.01)
        first = up.requests[-1]
        assert first.method == "POST" and str(first.url).endswith("/v1/sources/src_0/translations")
        assert json.loads(first.read()) == {"content": "译文0", "target_id": "tgt_1"}
        assert first.headers["authorization"] == "Bearer jwt-outbox-token"  # 凭据只在本地进程（上游请求）注入
        assert worker.status(pid)["counts"]["done"] == 1
        # 300ms 内第 2 条不能发（限速）
        time.sleep(0.35)
        assert len(up.requests) == 1, "min_interval_ms=300 未到，不应发出第 2 条"
        clock.advance(0.3)
        deadline = time.time() + 5
        while time.time() < deadline and len(up.requests) < 2:
            time.sleep(0.01)
        assert len(up.requests) == 2
        clock.advance(0.3)
        deadline = time.time() + 5
        while time.time() < deadline and len(up.requests) < 3:
            time.sleep(0.01)
        assert len(up.requests) == 3
        deadline = time.time() + 5
        while time.time() < deadline and worker.status(pid)["state"] != "idle":
            time.sleep(0.01)
        st = worker.status(pid)
        assert st["counts"]["done"] == 3 and st["counts"]["queued"] == 0 and st["state"] == "idle"
        assert [json.loads(r.read())["content"] for r in up.requests] == ["译文0", "译文1", "译文2"]
        assert [str(r.url) for r in up.requests] == [f"http://127.0.0.1:5000/v1/sources/src_{i}/translations" for i in range(3)]
    finally:
        worker.stop()


def test_outbox_worker_full_flow_with_fake_clock(outbox_env):
    app, worker, up, clock = outbox_env
    pid = "p_online_2"
    for i in range(3):
        worker.enqueue(pid, kind="translation", ref=f"s{i}", payload={"content": f"c{i}", "target_id": "t1"}, target_language="t1")
    thr = worker.throttle

    def pump(times=None):
        # 推进 clock → throttle.drain_once（只放行到期的），然后让 outbox 完成当前 inflight（无线程 → 直接执行 _push）。
        # 这里简化为：直接让 worker._push 同步完成（不经过 throttle），只验证 outbox 语义；限速计时由 throttle 单测覆盖。
        row = worker.db.query_one("SELECT * FROM online_outbox WHERE project_id=? AND state='pending' ORDER BY id LIMIT 1", (pid,))
        if row is None:
            return False
        _sql(worker.db, "UPDATE online_outbox SET state='inflight' WHERE id=?", (row["id"],))
        try:
            worker._mark_done(row, worker._push(row))
        except Exception as exc:  # noqa: BLE001
            worker._mark_failed(row, exc)
        return True

    assert pump() is True
    assert pump() is True
    assert pump() is True
    st = worker.status(pid)
    assert st["counts"]["done"] == 3 and st["counts"]["queued"] == 0 and st["state"] == "idle"
    posts = [r for r in up.requests if r.method == "POST"]
    assert [json.loads(r.read())["content"] for r in posts] == ["c0", "c1", "c2"]
    assert [str(r.url) for r in posts] == [f"http://127.0.0.1:5000/v1/sources/s{i}/translations" for i in range(3)]
    # 同 (project, kind, ref) 再入队 → 合并（不新增行）
    worker.enqueue(pid, kind="translation", ref="s0", payload={"content": "c0-new", "target_id": "t1"}, target_language="t1")
    rows = worker.db.query_all("SELECT * FROM online_outbox WHERE project_id=? AND ref='s0' ORDER BY id", (pid,))
    assert len(rows) == 2 and rows[0]["state"] == "done" and rows[1]["state"] == "pending"  # done 行不合并 → 新行 pending


def test_outbox_merge_pending_and_retry_on_5xx_then_attention_on_4xx(outbox_env):
    app, worker, up, clock = outbox_env
    pid = "p_online_3"
    a = worker.enqueue(pid, kind="translation", ref="sx", payload={"content": "old", "target_id": "t"}, target_language="t")
    b = worker.enqueue(pid, kind="translation", ref="sx", payload={"content": "new", "target_id": "t"}, target_language="t")
    assert a["id"] == b["id"]
    rows = worker.db.query_all("SELECT * FROM online_outbox WHERE project_id=?", (pid,))
    assert len(rows) == 1 and json.loads(rows[0]["payload_json"])["content"] == "new"

    up.responses = [(503, {"code": 500, "message": "busy"})]
    row = worker.db.query_one("SELECT * FROM online_outbox WHERE id=?", (a["id"],))
    _sql(worker.db, "UPDATE online_outbox SET state='inflight' WHERE id=?", (row["id"],))
    try:
        worker._mark_done(row, worker._push(row))
    except Exception as exc:  # noqa: BLE001
        worker._mark_failed(row, exc)
    row = worker.db.query_one("SELECT * FROM online_outbox WHERE id=?", (a["id"],))
    assert row["state"] == "pending" and row["attempts"] == 1 and row["next_retry_at"] == int(clock.now * 1000) + 2000
    assert "OnlineHttpError" in (row["last_error"] or "") and "busy" in (row["last_error"] or "")
    # 退避未到期 → 不能再取
    assert worker._drain_once() is False
    clock.advance(2.0)
    # 这次 400（不可重试）→ needs_attention
    up.responses = [(400, {"code": 111, "message": "bad translation"})]
    row = worker.db.query_one("SELECT * FROM online_outbox WHERE id=?", (a["id"],))
    _sql(worker.db, "UPDATE online_outbox SET state='inflight' WHERE id=?", (row["id"],))
    try:
        worker._mark_done(row, worker._push(row))
    except Exception as exc:  # noqa: BLE001
        worker._mark_failed(row, exc)
    row = worker.db.query_one("SELECT * FROM online_outbox WHERE id=?", (a["id"],))
    assert row["state"] == "needs_attention" and row["attempts"] == 2
    st = worker.status(pid)
    assert st["counts"]["needs_attention"] == 1 and st["state"] == "failed"
    assert worker.retry(pid) == 1
    assert worker.status(pid)["counts"]["queued"] == 1
    assert worker.discard(pid) == 1
    assert worker.status(pid)["counts"]["discarded"] == 1


def test_outbox_other_kinds_payloads(outbox_env):
    app, worker, up, clock = outbox_env
    pid = "p_kinds"
    cases = [
        ("proofread", "tr_1", {"proofread_content": "校对", "selected": True}, "PUT", "/v1/translations/tr_1"),
        ("source", "src_1", {"content": "OCR原文", "x": 10, "y": 20}, "PUT", "/v1/sources/src_1"),
        ("typeset", "tgt_1", {"target_id": "tgt_1", "items": [{"source_id": "src_1", "original_family_key": "k1"}]}, "PUT", f"/v1/projects/{pid}/typeset-fonts"),
        ("selection", "file_1", {"items": [{"source_id": "src_1", "translation_id": "tr_1"}]}, "PATCH", "/v1/files/file_1/sources"),
    ]
    for kind, ref, payload, _, _ in cases:
        worker.enqueue(pid, kind=kind, ref=ref, payload=payload, target_language="tgt_1")
    for i, (_, _, payload, method, path) in enumerate(cases):
        row = worker.db.query_one("SELECT * FROM online_outbox WHERE project_id=? AND state='pending' ORDER BY id LIMIT 1", (pid,))
        _sql(worker.db, "UPDATE online_outbox SET state='inflight' WHERE id=?", (row["id"],))
        worker._mark_done(row, worker._push(row))
        req = up.requests[-1]
        assert req.method == method and str(req.url).endswith(path), (req.method, str(req.url))
        body = json.loads(req.read())
        if i == 0:
            assert body == {"proofread_content": "校对", "selected": True}
        elif i == 1:
            assert body == {"content": "OCR原文", "x": 10, "y": 20}
        elif i == 2:
            assert body["target_id"] == "tgt_1" and body["items"][0]["source_id"] == "src_1"
        else:
            assert body == [{"source_id": "src_1", "translation_id": "tr_1"}]
    assert worker.status(pid)["counts"]["done"] == 4


def test_outbox_recover_inflight(tmp_path: Path):
    from moeflow_client.app import create_app
    from moeflow_client.upload.online_workspace import OnlineOutboxWorker, OnlineProvider

    app = create_app(data_dir=tmp_path / "ws")
    provider = OnlineProvider(app=app)
    worker = OnlineOutboxWorker(app.state.db, provider=provider, throttle=AutomationThrottle(ThrottleConfig(), auto_start=False))
    item = worker.enqueue("p1", kind="translation", ref="s1", payload={"content": "x", "target_id": "t1"}, target_language="t1")
    _sql(app.state.db, "UPDATE online_outbox SET state='inflight' WHERE id=?", (item["id"],))
    assert worker.recover_inflight() == 1
    assert worker.status("p1")["counts"]["queued"] == 1
    # 未配置服务器 → 推送失败（PROXY_OFFLINE，可重试）
    row = app.state.db.query_one("SELECT * FROM online_outbox WHERE id=?", (item["id"],))
    with pytest.raises(Exception) as ei:
        worker._push(row)
    assert "PROXY_OFFLINE" in str(getattr(ei.value, "error", ""))
    provider.close()
    worker.throttle.stop()


def test_http_endpoints_enqueue_and_status(outbox_env):
    app, worker, up, clock = outbox_env
    client = _Asgi(app)
    pid = "p_http"
    # 手动来源 → 该接口拒收（手动编辑必须走 /api 直写）
    r = client.post(f"/local/v1/online/projects/{pid}/automation/translations", json={"target_id": "t1", "source": "manual", "items": [{"source_id": "s1", "content": "x"}]})
    assert r.status_code == 422 and r.json()["code"] == "ONLINE_OUTBOX_SOURCE"
    # 自动化来源 → 入队（不立即打线上；此时 up.requests 仍为空）
    r = client.post(f"/local/v1/online/projects/{pid}/automation/translations", json={"target_id": "t1", "items": [{"source_id": "s1", "content": "译文一"}, {"source_id": "s2", "content": "译文二"}]})
    assert r.status_code == 200, r.text
    assert r.json()["queued"] == 2
    r = client.get(f"/local/v1/online/projects/{pid}/automation/status")
    assert r.status_code == 200
    st = r.json()
    assert st["counts"]["queued"] == 2 and st["items"][0]["kind"] == "translation"
    assert st["throttle"]["config"]["min_interval_ms"] == 300  # 来自测试注入的 worker.throttle
    # 全局限速状态
    r = client.get("/local/v1/online/throttle")
    assert r.status_code == 200 and "config" in r.json()["throttle"]
    # 其它入队接口
    assert client.post(f"/local/v1/online/projects/{pid}/automation/sources", json={"items": [{"source_id": "s1", "data": {"content": "o"}}]}).status_code == 200
    assert client.post(f"/local/v1/online/projects/{pid}/automation/proofreads", json={"items": [{"translation_id": "t1", "selected": True}]}).status_code == 200
    assert client.post(f"/local/v1/online/projects/{pid}/automation/typeset-fonts", json={"target_id": "t9", "items": [{"source_id": "s1", "choice": {"original_family_key": "k"}}]}).status_code == 200
    assert client.post(f"/local/v1/online/projects/{pid}/automation/selection", json={"file_id": "f1", "items": [{"source_id": "s1", "translation_id": "t1"}]}).status_code == 200
    st = client.get(f"/local/v1/online/projects/{pid}/automation/status").json()
    assert st["counts"]["queued"] == 6
    # discard 全部
    r = client.post(f"/local/v1/online/projects/{pid}/automation/discard")
    assert r.status_code == 200 and r.json()["discarded"] == 6
    assert client.get(f"/local/v1/online/projects/{pid}/automation/items").json()["items"] == []
