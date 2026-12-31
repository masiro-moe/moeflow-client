# -*- coding: utf-8 -*-
"""task-104：online_bridge.refresh_mirror 按 online_pid 单飞（single-flight）。

覆盖：
- 同一 online_pid 的并发 prepare：只真正执行一次（线上只请求一份），其余线程等待并拿到同一个结果；
- 失败：leader 的异常原样传给所有等待者（同一个异常对象），finally 清理注册表（不缓存失败）；
- 完成后注册表清空：之后的新调用仍正常重新 prepare（不是永久缓存）；
- 不同 online_pid 各自执行（不互相吞并），DB 写入仍经 _MIRROR_WRITE_LOCK 串行化；
- 同线程重入不等待自己（不死锁）；并发等待不遗留线程。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

import httpx
import pytest

from moeflow_client.config import ServerConfig
from moeflow_client.db import Database
from moeflow_client.upload import online_bridge as ob
from moeflow_client.upload.online_workspace import OnlineHttpError, OnlineProvider


class _Remote:
    """可编排的假线上（httpx.MockTransport handler）；block=True 时首个请求停住直到 release。"""

    def __init__(self, *, block: bool = False, fail: bool = False):
        self.block = block
        self.fail = fail
        self.requests: list[tuple[str, str]] = []
        self._lock = threading.Lock()
        self.entered = threading.Event()
        self.release = threading.Event()

    def calls(self, path: str) -> int:
        with self._lock:
            return sum(1 for _method, p in self.requests if p == path)

    def __call__(self, req: httpx.Request) -> httpx.Response:
        with self._lock:
            self.requests.append((req.method, req.url.path))
        self.entered.set()
        if self.block and not self.release.wait(timeout=10):
            # 测试释放前一直停住 leader（等待者应停在事件上，而不是再次请求线上）
            raise AssertionError("测试未释放单飞 leader（疑似死锁/等待超时）")
        if self.fail:
            return httpx.Response(500, json={"error": "mirror boom"})
        path = req.url.path
        parts = path.strip("/").split("/")
        # /v1/projects/<pid>[/targets|/files|/typeset-fonts]；/v1/files/<fid>/sources
        if len(parts) >= 3 and parts[:2] == ["v1", "projects"]:
            pid = parts[2]
            if len(parts) == 3:
                return httpx.Response(200, json={
                    "id": pid, "name": "在线单飞项目", "intro": "intro",
                    "source_language": {"code": "ja"}, "status": 0,
                })
            if parts[3] == "targets":
                return httpx.Response(200, json=[{"id": f"ontarget-{pid}", "language": {"code": "zh-CN"}}])
            if parts[3] == "files":
                return httpx.Response(200, json=[{"id": f"onfile-{pid}", "name": "p1.png", "type": 2}])
            if parts[3] == "typeset-fonts":
                return httpx.Response(200, json={"items": []})
        if len(parts) >= 4 and parts[:2] == ["v1", "files"] and parts[3] == "sources":
            fid = parts[2]
            return httpx.Response(200, json=[{
                "id": f"onsrc-{fid}", "content": "本文", "x": 0.1, "y": 0.2,
                "position_type": 1, "vertices": [], "vertices_unit": 1,
                "my_translation": {"id": f"ontr-{fid}", "content": "译文1", "proofread_content": "", "selected": False},
            }])
        return httpx.Response(404, json={"error": "nope", "path": path})


def _provider(remote: _Remote) -> OnlineProvider:
    cfg = ServerConfig(url="http://mock.local", token="t", api_prefix="", timeout_s=10)
    return OnlineProvider(config=cfg, transport=httpx.MockTransport(remote))


def _start_workers(n: int, target):
    """n 个线程在 Barrier 后同时调用 target()；返回 (threads, results, errors)。"""
    barrier = threading.Barrier(n)
    results: list[object] = [None] * n
    errors: list[BaseException] = []

    def worker(i: int) -> None:
        barrier.wait(timeout=10)
        try:
            results[i] = target()
        except BaseException as exc:  # noqa: BLE001 - 测试收集所有异常
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(n)]
    for t in threads:
        t.start()
    return threads, results, errors


def _join_all(threads, timeout: float = 10.0) -> None:
    for t in threads:
        t.join(timeout)
    assert all(not t.is_alive() for t in threads), "并发 refresh_mirror 未结束（疑似死锁）"


# ---------------------------------------------------------------------------
# 1) 同 pid 并发：只执行一次，等待者共享同一个结果
# ---------------------------------------------------------------------------
def test_concurrent_refresh_mirror_same_pid_runs_once_and_shares_result(tmp_path: Path):
    db = Database(tmp_path / "app.db")
    remote = _Remote(block=True)
    provider = _provider(remote)
    try:
        threads, results, errors = _start_workers(
            4, lambda: ob.refresh_mirror(db, provider, None, "onpid", with_images=False)
        )
        assert remote.entered.wait(5), "leader 未开始请求线上"
        # 等其余线程进入 refresh_mirror 并停在同一个 flight 上（leader 仍被 remote 阻塞）
        time.sleep(0.35)
        assert remote.calls("/v1/projects/onpid") == 1, "prepare 在途期间不应重复请求线上"
        remote.release.set()
        _join_all(threads)

        assert errors == []
        assert all(isinstance(r, dict) for r in results)
        assert all(r is results[0] for r in results), "等待者应共享同一次执行的结果对象"
        first = results[0]
        assert first["online_pid"] == "onpid" and str(first["local_pid"]).startswith("p_")
        assert first["files"] == 1 and first["sources"] == 1 and first["translations"] == 1
        # 整个并发批次只向线上请求了一份项目数据
        assert remote.calls("/v1/projects/onpid") == 1
        assert remote.calls("/v1/projects/onpid/files") == 1
        assert remote.calls("/v1/files/onfile-onpid/sources") == 1
        assert db.query_one("SELECT COUNT(*) AS c FROM project")["c"] == 1
        assert db.query_one("SELECT COUNT(*) AS c FROM source")["c"] == 1
        assert ob._MIRROR_INFLIGHT == {}

        # 不缓存结果：完成后的下一次调用仍会重新 prepare（幂等，不重复建行）
        again = ob.refresh_mirror(db, provider, None, "onpid", with_images=False)
        assert again["local_pid"] == first["local_pid"]
        assert remote.calls("/v1/projects/onpid") == 2
        assert db.query_one("SELECT COUNT(*) AS c FROM project")["c"] == 1
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 2) 失败传播：同一个异常对象给所有等待者；finally 清理注册表；失败不缓存
# ---------------------------------------------------------------------------
def test_concurrent_refresh_mirror_error_propagates_and_cleans_up(tmp_path: Path):
    db = Database(tmp_path / "app.db")
    remote = _Remote(block=True, fail=True)
    provider = _provider(remote)
    try:
        threads, results, errors = _start_workers(
            3, lambda: ob.refresh_mirror(db, provider, None, "onpid", with_images=False)
        )
        assert remote.entered.wait(5), "leader 未开始请求线上"
        time.sleep(0.35)
        assert remote.calls("/v1/projects/onpid") == 1
        remote.release.set()
        _join_all(threads)

        assert all(r is None for r in results)
        assert len(errors) == 3, f"所有等待者都应收到异常: {errors!r}"
        assert all(isinstance(e, OnlineHttpError) for e in errors)
        assert all(e is errors[0] for e in errors), "等待者应收到 leader 的同一个异常对象"
        assert remote.calls("/v1/projects/onpid") == 1
        assert ob._MIRROR_INFLIGHT == {}, "leader 失败后必须在 finally 清理注册表"
        assert db.query_one("SELECT COUNT(*) AS c FROM project")["c"] == 0

        # 失败未缓存：线上恢复后新的调用重新执行并成功
        remote.fail = False
        remote.block = False
        remote.requests.clear()
        counts = ob.refresh_mirror(db, provider, None, "onpid", with_images=False)
        assert counts["files"] == 1 and counts["sources"] == 1 and counts["translations"] == 1
        assert remote.calls("/v1/projects/onpid") == 1
        assert ob._MIRROR_INFLIGHT == {}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3) 不同 online_pid 各自执行（单飞按项目隔离），DB 写入仍串行/正确
# ---------------------------------------------------------------------------
def test_concurrent_refresh_mirror_different_pids_both_run(tmp_path: Path):
    db = Database(tmp_path / "app.db")
    remote = _Remote(block=False)
    provider = _provider(remote)
    try:
        results: dict[str, dict] = {}
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def worker(pid: str) -> None:
            barrier.wait(timeout=10)
            try:
                results[pid] = ob.refresh_mirror(db, provider, None, pid, with_images=False)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(pid,), daemon=True) for pid in ("onpid_a", "onpid_b")]
        for t in threads:
            t.start()
        _join_all(threads)

        assert errors == []
        assert set(results) == {"onpid_a", "onpid_b"}
        assert results["onpid_a"]["online_pid"] == "onpid_a"
        assert results["onpid_b"]["online_pid"] == "onpid_b"
        assert results["onpid_a"]["local_pid"] != results["onpid_b"]["local_pid"]
        assert remote.calls("/v1/projects/onpid_a") == 1
        assert remote.calls("/v1/projects/onpid_b") == 1
        assert db.query_one("SELECT COUNT(*) AS c FROM project")["c"] == 2
        assert ob._MIRROR_INFLIGHT == {}
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 4) 同线程重入：不等待自己（RLock 可重入语义保留，避免自死锁）
# ---------------------------------------------------------------------------
def test_refresh_mirror_same_thread_reentrant_does_not_deadlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = Database(tmp_path / "app.db")
    remote = _Remote(block=False)
    provider = _provider(remote)
    original = ob._refresh_mirror_unlocked
    calls = {"n": 0}

    def nested(db_, provider_, storage_, online_pid, *, with_images=True):
        calls["n"] += 1
        if calls["n"] == 1:
            inner = ob.refresh_mirror(db_, provider_, storage_, online_pid, with_images=with_images)
            assert str(inner["local_pid"]).startswith("p_")
        return original(db_, provider_, storage_, online_pid, with_images=with_images)

    monkeypatch.setattr(ob, "_refresh_mirror_unlocked", nested)
    out: dict[str, object] = {}

    def run() -> None:
        try:
            out["res"] = ob.refresh_mirror(db, provider, None, "onpid_reentrant", with_images=False)
        except BaseException as exc:  # noqa: BLE001
            out["err"] = exc

    try:
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(10)
        assert not t.is_alive(), "同线程重入 refresh_mirror 发生死锁"
        assert "err" not in out, f"unexpected error: {out.get('err')!r}"
        res = out["res"]
        assert isinstance(res, dict) and res["online_pid"] == "onpid_reentrant"
        assert calls["n"] == 2, "重入调用应直接再跑一次（RLock 可重入），而不是等待自己"
        assert ob._MIRROR_INFLIGHT == {}
        assert db.query_one("SELECT COUNT(*) AS c FROM project")["c"] == 1
    finally:
        db.close()
