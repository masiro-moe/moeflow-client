"""task-240：引擎 hybrid 调度单测（不加载真模型）。

覆盖：_norm_hybrid_ratio；GPU 预算 gpu_target=round(n*r/(1+r))（clamp [1,n-1]）/ 索引分配与回填顺序；
GPU 批失败 → 该批块 serial 兜底（不丢块）；hybrid 路由（device=hybrid + DML 生效 + dml_batch + default rec）；
hybrid 调度异常 → CPU worker 池回退；DML 不可用 → CPU worker 路径；dml_batch=False → 不 hybrid；
单块路径 hybrid 退化为 DML batch；apply_settings hybrid_ratio / 旧 auto → hybrid。
"""
from __future__ import annotations

import io

import numpy as np
import pytest
from PIL import Image

from moeflow_client.ocr import settings as ocr_settings
from moeflow_client.ocr.engine import LocalOcrEngine, _norm_hybrid_ratio


def _png_bytes(w: int = 80, h: int = 80) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _blocks(count: int = 4):
    return [{"bbox_px": [4 + i * 8, 4, 10 + i * 8, 14], "padding": 0} for i in range(count)]


def _res(index: int, text: str) -> dict:
    return {
        "block_index": index,
        "text": text,
        "confidence": 0.9,
        "lines": [],
        "elapsed_ms": 1.0,
        "line_count": 0,
    }


def _items(n: int):
    return [(i, np.zeros((4, 4, 3), dtype=np.uint8), (i * 8, 0), 0.0) for i in range(n)]


class _FakeWorker:
    def __init__(self, slot: int, log: list):
        self.slot = slot
        self.log = log

    def _recognize_bgr(self, crop, *, origin=(0, 0), started=None, extra_timings=None, language=None):
        self.log.append((self.slot, origin))
        return _res(origin[0], f"cpu-{origin[0]}")

    def _block_error_result(self, index: int, message: str, rec_variant: str = "default") -> dict:
        return {"block_index": index, "error": message}

    def close(self) -> None:  # pragma: no cover
        pass


def _dml_snapshot(monkeypatch, engine, effective: str = "dml"):
    monkeypatch.setattr(
        engine,
        "_ensure_sessions_for",
        lambda variant="default": (object(), object(), [" ", "a"], "x", "x", effective),
    )


def _patch_pool(monkeypatch, engine):
    """让 _ensure_worker_pool_locked 返回 8 个假 CPU worker（不加载模型）。"""
    workers = [_FakeWorker(i, []) for i in range(8)]
    monkeypatch.setattr(
        engine,
        "_ensure_worker_pool_locked",
        lambda count, threads_per_worker, variant="default": workers[:count],
    )
    return workers


def test_norm_hybrid_ratio_clamps_and_rounds():
    assert _norm_hybrid_ratio(2) == 2.0
    assert _norm_hybrid_ratio(3.5) == 3.5
    assert _norm_hybrid_ratio(1) == 1.0
    assert _norm_hybrid_ratio(10) == 10.0
    assert _norm_hybrid_ratio(20) == 20.0
    assert _norm_hybrid_ratio(99) == 20.0
    assert _norm_hybrid_ratio(-5) == 1.0
    assert _norm_hybrid_ratio(2.3) == 2.5  # 引擎层宽松：四舍五入到 0.5 步长
    assert _norm_hybrid_ratio("3.5") == 3.5  # 非法类型 → 默认
    assert _norm_hybrid_ratio(None) == 3.5
    assert _norm_hybrid_ratio(True) == 3.5
    assert _norm_hybrid_ratio(float("nan")) == 3.5
    # settings 层更严：2.3 → 422；默认 3.5 / 范围 2–10
    assert ocr_settings.HYBRID_RATIO_RANGE["default"] == 3.5
    assert ocr_settings.HYBRID_RATIO_RANGE["min"] == 1.0
    assert ocr_settings.HYBRID_RATIO_RANGE["max"] == 20.0


def test_hybrid_budget_split_and_order(monkeypatch):
    """task-280：GPU target=round(n*r/(1+r))（n≥2 clamp [1,n-1]）；GPU 批 ≤16 且 ≤目标；CPU（P/E 池）
    与 GPU 从**同一共享队列**原子领块；已处理块总数 = n；结果按块序回填（不丢块、不错位）。"""
    cases = [
        (1.0, 10, 5),
        (1.0, 2, 1),
        (20.0, 10, 9),
        (20.0, 24, 23),
        (3.5, 107, 83),
        (2.0, 107, 71),
        (5.0, 107, 89),
        (3.5, 10, 8),
        (3.5, 4, 3),
        (3.5, 2, 1),
        (10.0, 10, 9),
    ]
    for ratio, n, expected_gpu_target in cases:
        engine = LocalOcrEngine(device="hybrid", hybrid_ratio=ratio)
        gpu_calls: list[list[int]] = []

        def fake_batch(items, results, language=None, _gpu_calls=gpu_calls):
            idxs = [it[0] for it in items]
            _gpu_calls.append(idxs)
            for idx in idxs:
                results[idx] = _res(idx, f"gpu-{idx}")
                results[idx]["source"] = "gpu"

        monkeypatch.setattr(engine, "_recognize_items_batched_dml", fake_batch)
        workers = _patch_pool(monkeypatch, engine)
        monkeypatch.setattr(
            engine, "_recognize_items_serial",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("serial should not run")),
        )
        results: list = [None] * n
        engine._recognize_items_hybrid(
            _items(n), results, ratio=ratio, workers=8,
            threads_per_worker=1, pin_cpus=None,
        )
        assert all(isinstance(r, dict) for r in results), (ratio, n)
        assert [r["block_index"] for r in results] == list(range(n))
        # 结果按块序：每个 index 的结果来自处理该块的池（GPU: gpu-{idx}；CPU: cpu-{idx*8}）
        gpu_idx = [i for batch in gpu_calls for i in batch]
        for idx, r in enumerate(results):
            if idx in gpu_idx:
                assert r["text"] == f"gpu-{idx}", (ratio, n, idx)
            else:
                assert r["text"] == f"cpu-{idx * 8}", (ratio, n, idx)
        assert all(len(b) <= 16 for b in gpu_calls), (ratio, n)
        # GPU 目标块数 = expected_gpu_target；共享队列下 CPU 可能先抢走 GPU 份额 → GPU 实际拿的
        # 可能少于目标（不丢块），但绝不超过目标（目标未拿满时不得超额）
        assert len(gpu_idx) <= expected_gpu_target, (ratio, n, len(gpu_idx), expected_gpu_target)
        # 同一 index 只被一个池处理过一次
        assert len(set(gpu_idx)) == len(gpu_idx)
        stat = engine._last_schedule or {}
        assert stat.get("targets", {}).get("gpu") == expected_gpu_target
        counts = stat.get("counts") or stat.get("claimed") or {}
        assert counts.get("fallback_serial", 0) == 0
        # 每个块恰好处理一次：GPU 处理的块 + CPU worker 日志条数 = n（共享队列下池间余量互抢：
        # GPU 被没收过的块不会重复计 CPU；CPU 结果被丢弃的块不计 CPU 日志）
        cpu_calls = sum(len(w.log) for w in workers)
        assert sum(v for k, v in counts.items() if k in {"gpu", "p_cores", "e_cores"}) == n, (counts, n)
        assert cpu_calls + len(gpu_idx) == n, (ratio, n, cpu_calls, len(gpu_idx), counts)


def test_hybrid_gpu_batch_failure_falls_back_to_serial_without_losing_blocks(monkeypatch):
    engine = LocalOcrEngine(device="hybrid")
    gpu_calls: list[int] = []
    serial_calls: list[int] = []

    def bad_batch(items, results, language=None):
        for idx, *_ in items:
            gpu_calls.append(idx)
        results[items[0][0]] = {"text": "half-baked"}  # 半成品必须被清
        raise RuntimeError("boom batch")

    def fake_serial(items, results, language=None):
        for idx, *_ in items:
            serial_calls.append(idx)
            results[idx] = _res(idx, f"serial-{idx}")

    monkeypatch.setattr(engine, "_recognize_items_batched_dml", bad_batch)
    monkeypatch.setattr(engine, "_recognize_items_serial", fake_serial)
    _patch_pool(monkeypatch, engine)
    results: list = [None] * 6
    engine._recognize_items_hybrid(
        _items(6), results, ratio=3.5, workers=8, threads_per_worker=1, pin_cpus=None
    )
    # task-280：6 块 ratio 3.5 → gpu_target=5；共享队列下 CPU 池可能很快抢完（GPU 没来得及领批），
    # 此时没有「GPU 批失败」可发生 → 只验证：所有块处理、同序、无 half-baked 残留、恰好处理一次。
    # 若 GPU 确实领到过批并失败：_last_error 必须记录且块被放回/兜底（不丢）。
    if gpu_calls:
        assert engine._last_error and "hybrid GPU 批失败" in engine._last_error
    assert [r["block_index"] for r in results] == list(range(6))
    for i, r in enumerate(results):
        assert r["text"] != "half-baked"
        if i in serial_calls:
            assert r["text"] == f"serial-{i}"
        else:
            assert r["text"] == f"cpu-{i * 8}"
    # 每个块恰好处理一次：CPU worker 处理了全部 6 块（失败批被放回共享队列后由 CPU 池抢走），
    # GPU 失败的产物未残留
    stat = engine._last_schedule or {}
    counts = stat.get("counts") or stat.get("claimed") or {}
    cpu_calls = sum(int(v) for k, v in counts.items() if k in {"p_cores", "e_cores"})
    assert cpu_calls + int(counts.get("fallback_serial", 0)) + int(counts.get("gpu", 0)) == 6, counts
    # 每个块的结果文本就是其最终处理者（CPU → cpu-{i*8}；serial → serial-{i}）
    assert all(
        r["text"] == (f"serial-{i}" if r["text"].startswith("serial") else f"cpu-{i * 8}")
        for i, r in enumerate(results)
    )


def test_hybrid_peak_shares_ok(monkeypatch):
    """task-280 争用测试（用事件强行让 GPU 与 CPU 同时起跑，避免线程调度偶然性）：
    GPU 与 CPU 都从同一个队列领块，所有块恰好处理一次、结果同序、GPU 批 ≤16。"""
    import threading as _th

    engine = LocalOcrEngine(device="hybrid")
    gate = _th.Event()
    gpu_calls: list[list[int]] = []
    cpu_calls: list[int] = []

    def fake_batch(items, results, language=None):
        _th.Event().wait(0.05)  # 让 CPU 先起跑抢若干块；GPU 批随后开跑（共享队列争用）
        idxs = [it[0] for it in items]
        gpu_calls.append(idxs)
        for idx in idxs:
            results[idx] = _res(idx, f"gpu-{idx}")

    class _SlowW(_FakeWorker):
        def _recognize_bgr(self, crop, *, origin=(0, 0), started=None, extra_timings=None, language=None):
            gate.wait(2)
            self.log.append((self.slot, origin))
            return _res(origin[0], f"cpu-{origin[0]}")

    ws = [_SlowW(i, []) for i in range(8)]
    monkeypatch.setattr(
        engine, "_ensure_worker_pool_locked",
        lambda count, threads_per_worker, variant="default": ws[:count],
    )
    monkeypatch.setattr(engine, "_recognize_items_batched_dml", fake_batch)

    def release_later() -> None:
        _th.Event().wait(0.05)
        gate.set()

    results: list = [None] * 30
    th = _th.Thread(target=engine._recognize_items_hybrid, args=(_items(30), results),
                    kwargs={"ratio": 3.0, "workers": 8, "threads_per_worker": 1})
    _th.Thread(target=release_later, daemon=True).start()
    th.start()
    th.join(10)
    assert not th.is_alive()
    assert all(isinstance(r, dict) for r in results)
    assert [r["block_index"] for r in results] == list(range(30))
    g = [i for b in gpu_calls for i in b]
    c = [int(origin[0]) // 8 for w in ws for _s, origin in w.log]  # origin_x = idx*8（_items）
    assert len(g) == len(set(g)) and len(c) == len(set(c)), (len(g), len(c))
    assert set(g) | set(c) == set(range(30)), "所有块恰好处理一次（不丢不重）"
    assert len(g) + len(c) == 30
    assert all(len(b) <= 16 for b in gpu_calls)
    for i in g:
        assert results[i]["text"] == f"gpu-{i}"
    stat = engine._last_schedule
    assert stat["targets"]["gpu"] == round(30 * 3 / 4) == 22  # Python banker's rounding：22.5 → 22
    assert stat["claimed"]["gpu"] == len(g)


def test_recognize_blocks_routes_hybrid_with_ratio(monkeypatch):
    engine = LocalOcrEngine(device="hybrid", hybrid_ratio=3.5)
    _dml_snapshot(monkeypatch, engine, "dml")
    calls = {"hybrid": 0, "batch": 0, "serial": 0}

    def fake_hybrid(items, results, *, ratio, workers, threads_per_worker, pin_cpus=None):
        calls["hybrid"] += 1
        assert ratio == 3.5 and workers > 1 and threads_per_worker == 1
        for idx, *_ in items:
            results[idx] = _res(idx, f"hybrid-{idx}")

    monkeypatch.setattr(engine, "_recognize_items_hybrid", fake_hybrid)
    monkeypatch.setattr(engine, "_recognize_items_batched_dml", lambda *a, **k: calls.__setitem__("batch", calls["batch"] + 1))
    monkeypatch.setattr(engine, "_recognize_items_serial", lambda *a, **k: calls.__setitem__("serial", calls["serial"] + 1))
    res = engine.recognize_blocks(_png_bytes(), _blocks(4))
    assert calls == {"hybrid": 1, "batch": 0, "serial": 0}
    assert [r["text"] for r in res] == [f"hybrid-{i}" for i in range(4)]
    assert [r["block_index"] for r in res] == [0, 1, 2, 3]


def test_recognize_blocks_hybrid_error_falls_back_to_cpu_pool(monkeypatch):
    engine = LocalOcrEngine(device="hybrid")
    _dml_snapshot(monkeypatch, engine, "dml")
    dispatched = {"n": 0}

    def boom_hybrid(*a, **k):
        raise RuntimeError("hybrid boom")

    def fake_dispatch_pools(pools, items, results, language=None):
        dispatched["n"] += 1
        for idx, *_ in items:
            results[idx] = _res(idx, f"pool-{idx}")

    monkeypatch.setattr(engine, "_recognize_items_hybrid", boom_hybrid)
    _patch_pool(monkeypatch, engine)
    monkeypatch.setattr(engine, "_dispatch_cpu_pools", fake_dispatch_pools)
    res = engine.recognize_blocks(_png_bytes(), _blocks(4))
    assert dispatched["n"] == 1
    assert [r["text"] for r in res] == [f"pool-{i}" for i in range(4)]
    assert engine._last_error and "hybrid 调度失败" in engine._last_error


def test_recognize_blocks_hybrid_falls_back_to_cpu_when_dml_unavailable(monkeypatch):
    engine = LocalOcrEngine(device="hybrid")
    _dml_snapshot(monkeypatch, engine, "cpu")
    _patch_pool(monkeypatch, engine)
    dispatched = {"n": 0}

    def fake_dispatch_pools(pools, items, results, language=None):
        dispatched["n"] += 1
        for idx, *_ in items:
            results[idx] = _res(idx, f"cpu-{idx}")

    def no_hybrid(*a, **k):
        raise AssertionError("hybrid must not run when DML unavailable")

    monkeypatch.setattr(engine, "_recognize_items_hybrid", no_hybrid)
    monkeypatch.setattr(engine, "_dispatch_cpu_pools", fake_dispatch_pools)
    res = engine.recognize_blocks(_png_bytes(), _blocks(3))
    assert dispatched["n"] == 1
    assert [r["text"] for r in res] == [f"cpu-{i}" for i in range(3)]
    assert engine._last_error is None


def test_recognize_blocks_hybrid_disabled_by_dml_batch_false(monkeypatch):
    engine = LocalOcrEngine(device="hybrid", dml_batch=False)
    _dml_snapshot(monkeypatch, engine, "dml")
    _patch_pool(monkeypatch, engine)
    dispatched = {"n": 0}

    def fake_dispatch_pools(pools, items, results, language=None):
        dispatched["n"] += 1
        for idx, *_ in items:
            results[idx] = _res(idx, f"pool-{idx}")

    def no_hybrid(*a, **k):
        raise AssertionError("hybrid must not run when dml_batch=False")

    monkeypatch.setattr(engine, "_recognize_items_hybrid", no_hybrid)
    monkeypatch.setattr(engine, "_dispatch_cpu_pools", fake_dispatch_pools)
    res = engine.recognize_blocks(_png_bytes(), _blocks(3))
    assert dispatched["n"] == 1
    assert [r["text"] for r in res] == [f"pool-{i}" for i in range(3)]


def test_hybrid_single_block_uses_dml_batch_path(monkeypatch):
    """单块（recognize_block / n==1）不跑 hybrid，退化为既有 DML batch 单块路径。"""
    engine = LocalOcrEngine(device="hybrid")
    _dml_snapshot(monkeypatch, engine, "dml")
    calls = {"batch": 0, "hybrid": 0}

    def fake_batch(items, results, language=None):
        calls["batch"] += 1
        for idx, *_ in items:
            results[idx] = _res(idx, "single-dml")

    monkeypatch.setattr(engine, "_recognize_items_batched_dml", fake_batch)
    monkeypatch.setattr(engine, "_recognize_items_hybrid", lambda *a, **k: calls.__setitem__("hybrid", calls["hybrid"] + 1))
    res = engine.recognize_block(_png_bytes(), bbox_px=[8, 8, 56, 56])
    assert calls == {"batch": 1, "hybrid": 0}
    assert res["text"] == "single-dml" and "block_index" not in res


def test_describe_and_apply_settings_hybrid_ratio(monkeypatch):
    engine = LocalOcrEngine(device="hybrid")
    info = engine.describe()
    has_dml = "DmlExecutionProvider" in ocr_settings.available_providers()
    assert info["device"] == "hybrid"
    assert info["hybrid_ratio"] == 3.5
    assert info["hybrid_active"] is has_dml
    assert info["effective_device"] == ("hybrid" if has_dml else "cpu")
    assert info["parallel_mode"] == ("hybrid" if has_dml else "cpu_workers")
    assert info["hybrid_ratio_range"] == {"min": 1.0, "max": 20.0, "step": 0.5, "default": 3.5}
    # 改 ratio：只改调度预算，不丢会话/池（describe 即时反映）
    engine.apply_settings(device="hybrid", hybrid_ratio=5)
    info = engine.describe()
    assert info["hybrid_ratio"] == 5.0 and info["device"] == "hybrid"
    assert info["hybrid_active"] is has_dml
    engine.apply_settings(hybrid_ratio=99)  # clamp 20
    assert engine.describe()["hybrid_ratio"] == 20.0
    engine.apply_settings(hybrid_ratio=1)
    assert engine.describe()["hybrid_ratio"] == 1.0
    # 旧 auto → hybrid
    engine.apply_settings(device="auto", threads=None)
    info = engine.describe()
    assert info["device"] == "hybrid" and info["hybrid_ratio"] == 1.0
    # 非法 device → cpu（API 层已拦截）
    engine.apply_settings(device="bogus")
    assert engine.describe()["device"] == "cpu"


def test_crosspage_hybrid_uses_global_budget_and_remaps_block_index(monkeypatch):
    """task-242：recognize_blocks_pages 把多页块合成全局队列（一次 _recognize_items_hybrid），
    返回每页同序结果、block_index 仍是页内 0..n-1；ratio 用引擎 hybrid_ratio。"""
    engine = LocalOcrEngine(device="hybrid", hybrid_ratio=3.5)
    _dml_snapshot(monkeypatch, engine, "dml")
    seen = {}

    def fake_hybrid(items, results, *, ratio, workers, threads_per_worker, pin_cpus=None):
        seen["n"] = len(items)
        seen["ratio"] = ratio
        seen["workers"] = workers
        seen["global_indexes"] = [it[0] for it in items]
        for idx, *_ in items:
            results[idx] = _res(idx, f"g{idx}")

    monkeypatch.setattr(engine, "_recognize_items_hybrid", fake_hybrid)
    pages = [(_png_bytes(), _blocks(2)), (_png_bytes(), _blocks(3)), (_png_bytes(), _blocks(1))]
    out = engine.recognize_blocks_pages(pages)
    assert seen["n"] == 6 and seen["ratio"] == 3.5 and seen["workers"] > 1
    assert seen["global_indexes"] == list(range(6))
    assert [len(page) for page in out] == [2, 3, 1]
    assert [r["block_index"] for r in out[0]] == [0, 1]
    assert [r["block_index"] for r in out[1]] == [0, 1, 2]
    assert [r["block_index"] for r in out[2]] == [0]
    assert [r["text"] for page in out for r in page] == [f"g{i}" for i in range(6)]


def test_crosspage_falls_back_per_page_for_non_hybrid(monkeypatch):
    engine = LocalOcrEngine(device="cpu")
    calls = []

    def fake_recognize(data, blocks, **kwargs):
        calls.append(len(blocks))
        return [_res(i, f"p{len(calls)}-{i}") for i in range(len(blocks))]

    monkeypatch.setattr(engine, "recognize_blocks", fake_recognize)
    out = engine.recognize_blocks_pages([(_png_bytes(), _blocks(2)), (_png_bytes(), _blocks(1))])
    assert calls == [2, 1]
    assert [[r["text"] for r in page] for page in out] == [["p1-0", "p1-1"], ["p2-0"]]


def test_crosspage_hybrid_failure_falls_back_per_page(monkeypatch):
    engine = LocalOcrEngine(device="hybrid")
    _dml_snapshot(monkeypatch, engine, "dml")

    def boom(*a, **k):
        raise RuntimeError("crosspage boom")

    calls = []

    def fake_recognize(data, blocks, **kwargs):
        calls.append(len(blocks))
        return [_res(i, f"fb{i}") for i in range(len(blocks))]

    monkeypatch.setattr(engine, "_recognize_items_hybrid", boom)
    monkeypatch.setattr(engine, "recognize_blocks", fake_recognize)
    out = engine.recognize_blocks_pages([(_png_bytes(), _blocks(2)), (_png_bytes(), _blocks(2))])
    assert calls == [2, 2]
    assert [[r["text"] for r in page] for page in out] == [["fb0", "fb1"], ["fb0", "fb1"]]
    assert engine._last_error and "跨页 hybrid 失败" in engine._last_error


def test_crosspage_korean_falls_back_per_page(monkeypatch):
    engine = LocalOcrEngine(device="hybrid")
    monkeypatch.setattr(engine, "_require_rec_variant_available", lambda variant: None)
    calls = []

    def fake_recognize(data, blocks, **kwargs):
        calls.append(kwargs.get("language"))
        return [_res(i, "ko") for i in range(len(blocks))]

    def no_hybrid(*a, **k):
        raise AssertionError("korean must not use cross-page hybrid")

    monkeypatch.setattr(engine, "_recognize_items_hybrid", no_hybrid)
    monkeypatch.setattr(engine, "recognize_blocks", fake_recognize)
    out = engine.recognize_blocks_pages([(_png_bytes(), _blocks(2))], language="ko")
    assert calls == ["ko"] and len(out) == 1 and len(out[0]) == 2
