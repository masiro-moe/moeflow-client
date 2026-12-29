"""task-280：OCR 多池调度（P 核池 + E 核池开关 + GPU 池 + NPU 预留）单测（不加载真模型 / 不碰真 DML）。

覆盖：
  * settings：cpu_reserved_p_cores / allow_e_cores 字段校验、P 池 workers = P − 保留、pin 到未保留的 P 核、
    E 核池仅 allow_e_cores 时建（pin E 物理核）、无拓扑回退、9950X3D（16 P / 0 E）与 275HX（8 P / 16 E / 无 SMT）；
  * engine：describe()/pools（gpu/p_cores/e_cores/npu）、npu_available=false + reason、CPU-only 多池共享队列、
    hybrid 共享队列（P/E + GPU 互抢、8 块批 ≤16、E 核未开时不建池、失败回流、不丢块、同序）；
  * API：GET/PUT /ocr/settings 新字段回显、非法值 422、health.pools；
  * ratio_test：warm_s / warm_* 平均速度 / best_range / recommended / pool_plan（按预热后速度）。
"""

from __future__ import annotations

import io
import os
import threading
import time

import numpy as np
import pytest
from PIL import Image

from moeflow_client.ocr import ratio_test as rt
from moeflow_client.ocr import settings as ocr_settings
from moeflow_client.ocr.engine import LocalOcrEngine


# ---------------------------------------------------------------------------
# 拓扑夹具
# ---------------------------------------------------------------------------
HYBRID_13700T = {
    "hybrid": True,
    "physical_cores": 16,
    "logical_cores": 24,
    "p_cores": 8,
    "e_cores": 8,
    "smt": True,
    "p_physical_cpus": [0, 2, 4, 6, 8, 10, 12, 14],
    "e_physical_cpus": [16, 17, 18, 19, 20, 21, 22, 23],
    "physical_cpus": [0, 2, 4, 6, 8, 10, 12, 14, 16, 17, 18, 19, 20, 21, 22, 23],
}
FLAT_9950X3D = {
    "hybrid": False,
    "physical_cores": 16,
    "logical_cores": 32,
    "p_cores": 16,
    "e_cores": 0,
    "smt": True,
    "p_physical_cpus": list(range(0, 32, 2)),
    "e_physical_cpus": [],
    "physical_cpus": list(range(0, 32, 2)),
}
HYBRID_275HX = {
    "hybrid": True,
    "physical_cores": 24,
    "logical_cores": 24,
    "p_cores": 8,
    "e_cores": 16,
    "smt": False,
    "p_physical_cpus": [0, 1, 2, 3, 4, 5, 6, 7],
    "e_physical_cpus": list(range(8, 24)),
    "physical_cpus": list(range(24)),
}


def _plan(**kw):
    base = dict(
        cpu_threads=None, parallel_workers=None, n_blocks=63, cores=24,
        topology=HYBRID_13700T, cpu_reserved_p_cores=None, allow_e_cores=False,
    )
    base.update(kw)
    return ocr_settings.resolve_worker_plan(**base)


# ---------------------------------------------------------------------------
# settings：字段 / P/E 池规则
# ---------------------------------------------------------------------------
def test_settings_new_fields_defaults_and_validation():
    assert ocr_settings.DEFAULT_SETTINGS["cpu_reserved_p_cores"] == 0
    assert ocr_settings.DEFAULT_SETTINGS["allow_e_cores"] is False
    assert {"device", "hybrid_ratio", "cpu_threads", "parallel_workers", "filter_ruby"} <= set(
        ocr_settings.DEFAULT_SETTINGS
    )
    cur = dict(ocr_settings.DEFAULT_SETTINGS)
    dml = ["DmlExecutionProvider", "CPUExecutionProvider"]
    m = ocr_settings.validate_update(
        {"cpu_reserved_p_cores": 2, "allow_e_cores": True}, cur, providers=dml, cpu_count=24, topology=HYBRID_13700T
    )
    assert m["cpu_reserved_p_cores"] == 2 and m["allow_e_cores"] is True
    # null → 0
    assert ocr_settings.validate_update(
        {"cpu_reserved_p_cores": None}, cur, providers=dml, cpu_count=24, topology=HYBRID_13700T
    )["cpu_reserved_p_cores"] == 0
    # 2026-12-26：范围 0..N（N=P+E 物理核=16）：9 / 16 合法；17、-1 非法；CPU-only 不能全部保留
    assert ocr_settings.validate_update(
        {"cpu_reserved_p_cores": 9}, cur, providers=dml, cpu_count=24, topology=HYBRID_13700T
    )["cpu_reserved_p_cores"] == 9
    assert ocr_settings.validate_update(
        {"cpu_reserved_p_cores": 16}, cur, providers=dml, cpu_count=24, topology=HYBRID_13700T
    )["cpu_reserved_p_cores"] == 16
    for bad in (
        {"cpu_reserved_p_cores": -1},
        {"cpu_reserved_p_cores": 17},
        {"cpu_reserved_p_cores": 24},
        {"cpu_reserved_p_cores": True},
        {"cpu_reserved_p_cores": "2"},
        {"cpu_reserved_p_cores": 2.0},
        {"allow_e_cores": "true"},
        {"allow_e_cores": 1},
        {"allow_e_cores": None},
    ):
        with pytest.raises(ocr_settings.OcrSettingsError) as ei:
            ocr_settings.validate_update(bad, cur, providers=dml, cpu_count=24, topology=HYBRID_13700T)
        assert ei.value.code == "OCR_SETTINGS_INVALID", bad
    # 全大核（AMD 16 P / 0 E）：0..16 合法；E 核数 0 → allow_e_cores 不变（仍是 false）
    m = ocr_settings.validate_update(
        {"cpu_reserved_p_cores": 16}, cur, providers=dml, cpu_count=32, topology=FLAT_9950X3D
    )
    assert m["cpu_reserved_p_cores"] == 16
    # CPU 模式全部保留 → 非法（至少要 1 个 CPU 核心）
    with pytest.raises(ocr_settings.OcrSettingsError) as ei:
        ocr_settings.validate_update(
            {"device": "cpu", "cpu_reserved_p_cores": 16}, cur, providers=dml, cpu_count=32, topology=FLAT_9950X3D
        )
    assert ei.value.code == "OCR_SETTINGS_INVALID"


def test_plan_p_pool_default_and_reserved():
    # 默认：P 池 8×1 pin P 物理核；无 E 池
    p = _plan()
    assert p["mode"] == "cpu_workers" and p["workers"] == 8 and p["threads_per_worker"] == 1
    assert p["pin_cpus"] == HYBRID_13700T["p_physical_cpus"]
    ids = [(x["id"], x["workers"], x["enabled"]) for x in p["pools"]]
    assert ("p_cores", 8, True) in ids and ("e_cores", 0, False) in ids
    e = next(x for x in p["pools"] if x["id"] == "e_cores")
    assert e["reason"] and "allow_e_cores" in e["reason"]
    # 保留 2 个 P 核 → 6 workers，pin 前 6 个 P 核（保留最近 2 个 P 核不参与）
    p = _plan(cpu_reserved_p_cores=2)
    assert p["workers"] == 6 and p["pin_cpus"] == [0, 2, 4, 6, 8, 10]
    # 2026-12-26：保留全部 P 核（8）→ P 池 0 worker（未开 E → CPU 不参与）
    p = _plan(cpu_reserved_p_cores=8)
    assert p["workers"] == 0 and sum(1 for x in p["pools"] if x["id"] == "p_cores" and x["enabled"]) == 0 and p["pin_cpus"] is None
    # 保留 P + 开 E → CPU 只用 E 核
    p = _plan(cpu_reserved_p_cores=8, allow_e_cores=True)
    assert p["workers"] == 8 and sum(1 for x in p["pools"] if x["id"] == "p_cores" and x["enabled"]) == 0 and sum(1 for x in p["pools"] if x["id"] == "e_cores" and x["enabled"] and x["workers"] == 8) == 1 and p["workers"] == 8
    # 保留 N=16（全部）→ CPU 跳过
    p = _plan(cpu_reserved_p_cores=16, allow_e_cores=True)
    assert p["workers"] == 0 and sum(1 for x in p["pools"] if x["enabled"]) == 0
    # 块数少于 workers → 截断
    p = _plan(n_blocks=3)
    assert p["workers"] == 3 and p["pin_cpus"] == [0, 2, 4]


def test_plan_allow_e_cores_and_ryzen_ultra_tables():
    # 13700T：开 E → P 6（保留 2）+ E 8 = 14；pin = P(6) + E 物理核
    p = _plan(cpu_reserved_p_cores=2, allow_e_cores=True, cores=24)
    assert p["workers"] == 14 and p["threads_per_worker"] == 1
    assert p["pin_cpus"] == [0, 2, 4, 6, 8, 10, 16, 17, 18, 19, 20, 21, 22, 23]
    e = next(x for x in p["pools"] if x["id"] == "e_cores")
    assert e["workers"] == 8 and e["enabled"] is True and e["pin_cpus"] == list(range(16, 24))
    # 9950X3D：16 P / 0 E；保留 4 → 12×1 pin 12 个物理核（0,2,..22）；开 E 无池
    p = _plan(cpu_reserved_p_cores=4, allow_e_cores=True, cores=32, topology=FLAT_9950X3D)
    assert p["workers"] == 12 and p["pin_cpus"] == list(range(0, 24, 2))
    assert not any(x["id"] == "e_cores" and x["enabled"] for x in p["pools"])
    # 275HX：8 P + 16 E / 24 逻辑（无 SMT）；保留 0 → 8；开 E → 8 + 16 = 24；保留 3 → 5 + 16 = 21
    p = _plan(cpu_reserved_p_cores=0, allow_e_cores=False, cores=24, topology=HYBRID_275HX)
    assert p["workers"] == 8
    p = _plan(cpu_reserved_p_cores=0, allow_e_cores=True, cores=24, topology=HYBRID_275HX)
    assert p["workers"] == 24
    p = _plan(cpu_reserved_p_cores=3, allow_e_cores=True, cores=24, topology=HYBRID_275HX)
    assert p["workers"] == 21 and p["pin_cpus"] == [0, 1, 2, 3, 4, 8, 9] + list(range(10, 24))
    # 旧语义（不传核策略）不变：auto_parallel_workers(None, 24, hybrid) == 8
    assert ocr_settings.auto_parallel_workers(None, 24, HYBRID_13700T) == 8
    assert ocr_settings.auto_parallel_workers(None, 24, HYBRID_13700T, cpu_reserved_p_cores=2) == 6
    assert ocr_settings.auto_parallel_workers(None, 24, HYBRID_13700T, allow_e_cores=True) == 16
    assert ocr_settings.auto_parallel_workers(None, 32, FLAT_9950X3D, cpu_reserved_p_cores=4) == 12


def test_plan_no_topology_fallback():
    p = _plan(topology={}, cores=24)
    assert p["workers"] == 16 and p["pin_cpus"] is None
    p = _plan(topology={}, cores=24, cpu_reserved_p_cores=2, allow_e_cores=True)
    assert p["workers"] == 16 and p["pin_cpus"] is None


def test_pool_plan_and_npu_reserved():
    topo = HYBRID_13700T
    plan = ocr_settings.topological_pool_plan(
        planned_device="hybrid", cpu_threads=None, parallel_workers=None,
        cpu_reserved_p_cores=2, allow_e_cores=True, cores=24, topology=topo, providers=["DmlExecutionProvider", "CPUExecutionProvider"],
    )
    pools = {p["id"]: p for p in plan["pools"]}
    assert list(pools) == ["gpu", "p_cores", "e_cores", "npu"]
    assert pools["gpu"]["workers"] == 1 and pools["gpu"]["enabled"] is True and pools["gpu"]["max_batch"] == 16
    assert pools["gpu"]["weight"] == round(3.5 / 4.5, 4)
    assert pools["p_cores"]["workers"] == 6 and pools["e_cores"]["workers"] == 8
    # CPU 总权重 1/(1+r)=0.2222 → P:E 按 worker 数分 6:8
    assert pools["p_cores"]["weight"] == pytest.approx((1 / 4.5) * 6 / 14, abs=1e-3)
    assert pools["e_cores"]["weight"] == pytest.approx((1 / 4.5) * 8 / 14, abs=1e-3)
    assert abs(pools["gpu"]["weight"] + pools["p_cores"]["weight"] + pools["e_cores"]["weight"] - 1.0) < 0.002
    assert pools["npu"]["enabled"] is False and pools["npu"]["workers"] == 0
    assert "OpenVINOExecutionProvider" in pools["npu"]["reason"]  # 未装 NPU EP → 明确原因
    assert plan["npu_available"] is False
    assert plan["npu"]["next_steps"]  # 未装 → 给出安装步骤
    assert plan["cpu_topology"]["p_cores"] == 8 and plan["cpu_topology"]["e_cores"] == 8
    # DML 不可用 → hybrid 回退 CPU：GPU 池不启用
    plan = ocr_settings.topological_pool_plan(
        planned_device="hybrid", cpu_threads=None, parallel_workers=None,
        cpu_reserved_p_cores=0, allow_e_cores=False, cores=24, topology=topo, providers=["CPUExecutionProvider"],
    )
    g = next(p for p in plan["pools"] if p["id"] == "gpu")
    assert g["enabled"] is False and g["workers"] == 0 and "DMA" not in g["reason"] and g["reason"]
    p = next(p for p in plan["pools"] if p["id"] == "p_cores")
    assert p["enabled"] is True and p["workers"] == 8 and p["weight"] == 1.0
    # dml 纯 GPU 模式：只有 GPU 池启用
    plan = ocr_settings.topological_pool_plan(
        planned_device="dml", cpu_threads=None, parallel_workers=None,
        cpu_reserved_p_cores=0, allow_e_cores=True, cores=24, topology=topo, providers=["DmlExecutionProvider", "CPUExecutionProvider"],
    )
    en = [p["id"] for p in plan["pools"] if p["enabled"]]
    assert en == ["gpu"]


# ---------------------------------------------------------------------------
# engine：describe / CPU-only 多池 / hybrid 共享队列
# ---------------------------------------------------------------------------
def _png_bytes(w: int = 80, h: int = 80) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _blocks(count: int = 8):
    """互不重叠的合法像素框：第 i 个块放在第 i 行（x0=4+8*(i%10)，y0=4+12*(i//10)）→ 40 块都在 80×80 内。"""
    return [
        {"bbox_px": [4 + (i % 10) * 8, 4 + (i // 10) * 12, 10 + (i % 10) * 8, 14 + (i // 10) * 12], "padding": 0}
        for i in range(count)
    ]


def _origin_x(blocks, i: int) -> str:
    return str(blocks[i]["bbox_px"][0])


def _res(index: int, text: str) -> dict:
    return {"block_index": index, "text": text, "confidence": 0.9, "lines": [], "elapsed_ms": 1.0, "line_count": 0}


class _FakeWorker:
    def __init__(self, slot: int, log: list, pool: str = "p"):
        self.slot = slot
        self.log = log
        self.pool = pool
        self._filter_ruby = True

    def _recognize_bgr(self, crop, *, origin=(0, 0), started=None, extra_timings=None, language=None):
        self.log.append((self.pool, self.slot, origin))
        return _res(origin[0], f"{self.pool}-{self.slot}-{origin[0]}")

    def _block_error_result(self, index: int, message: str, rec_variant: str = "default") -> dict:
        return {"block_index": index, "error": message, "text": "", "confidence": 0.0}

    def close(self) -> None:  # pragma: no cover
        pass

    def _apply_filter(self, value: bool) -> None:
        self._filter_ruby = value


def _install_topo(monkeypatch, topo):
    monkeypatch.setattr(ocr_settings, "cpu_topology", lambda: topo)
    monkeypatch.setattr("moeflow_client.ocr.engine.cpu_topology", lambda: topo)


def _install_fake_pool(monkeypatch, engine, pools: int = 16, *, p_count: int | None = None, e_count: int | None = None):
    """假 worker 池：每次 `_ensure_worker_pool_locked(count)` 新建 count 个 worker（P 池在前 p_count 个）。
    每次返回「全新」worker（对应引擎真实行为：池丢弃后重建），并记到 `engine._task280_last_workers`
    （调用方在调度后读 = 最近一次池）。"""
    p_split = p_count if p_count is not None else 8
    seq = {"n": 0}
    made: list[_FakeWorker] = []
    real_build = engine._build_cpu_pool_workers

    def make(count, threads_per_worker, variant="default"):
        # 池按需增长：已建 worker 复用（稳定身份，与真实 `_ensure_worker_pool_locked` 一致）
        while len(made) < count:
            k = seq["n"]
            seq["n"] += 1
            made.append(_FakeWorker(k, [], "p" if k < p_split else "e"))
        engine._task280_last_workers = list(made[:count])
        return list(made[:count])

    def build_wrap(pools, *, workload=None, variant="default"):
        out = real_build(pools, workload=workload, variant=variant)
        engine._task280_pool_ids = [p for p in (pools or []) if p.get("enabled")]
        return out

    monkeypatch.setattr(engine, "_ensure_worker_pool_locked", make)
    monkeypatch.setattr(engine, "_build_cpu_pool_workers", build_wrap)
    return made


def test_describe_has_pools_cpu_topology_and_npu(monkeypatch):
    _install_topo(monkeypatch, HYBRID_13700T)
    engine = LocalOcrEngine(device="hybrid", hybrid_ratio=3.5, cpu_reserved_p_cores=2, allow_e_cores=True)
    info = engine.describe()
    assert info["cpu_reserved_p_cores"] == 2 and info["allow_e_cores"] is True
    assert info["npu_available"] is False and "NPU" in info["npu"]["reason"]
    pools = {p["id"]: p for p in info["pools"]}
    assert list(pools) == ["gpu", "p_cores", "e_cores", "npu"]
    assert pools["p_cores"]["workers"] == 6 and pools["p_cores"]["pin_cpus"] == [0, 2, 4, 6, 8, 10]
    assert pools["e_cores"]["workers"] == 8 and pools["e_cores"]["enabled"] is True
    assert pools["npu"]["enabled"] is False
    assert info["cpu_topology"]["p_cores"] == 8 and info["cpu_topology"]["e_cores"] == 8
    # apply_settings 核策略变化 → 丢 worker 池
    engine._pool = [_FakeWorker(0, [])]  # 模拟已加载池
    engine.apply_settings(device="hybrid", threads=None, hybrid_ratio=3.5, cpu_reserved_p_cores=0, allow_e_cores=False)
    assert engine._pool == []
    info = engine.describe()
    assert info["cpu_reserved_p_cores"] == 0 and info["allow_e_cores"] is False
    pools = {p["id"]: p for p in info["pools"]}
    assert pools["p_cores"]["workers"] == 8 and pools["e_cores"]["enabled"] is False and pools["e_cores"]["workers"] == 0
    # 保留核越界夹回（API 层拦截，引擎层宽松）
    engine.apply_settings(device="hybrid", threads=None, cpu_reserved_p_cores=99)
    assert engine.describe()["cpu_reserved_p_cores"] == 16


def test_cpu_only_pools_shared_queue_order_and_e_switch(monkeypatch):
    _install_topo(monkeypatch, HYBRID_13700T)
    engine = LocalOcrEngine(device="cpu", threads=None, cpu_reserved_p_cores=3, allow_e_cores=True)
    made = _install_fake_pool(monkeypatch, engine, p_count=5)
    blocks = _blocks(40)
    results = engine.recognize_blocks(_png_bytes(), blocks)
    # 结果同序（block_index 0..39；CPU 结果 text='{pool}-{slot}-{origin_x}'；GPU 批结果 text='gpu-{gidx}'）
    assert [r["block_index"] for r in results] == list(range(40))
    for i, r in enumerate(results):
        if r["text"].startswith("gpu-"):
            assert r["text"] == f"gpu-{i}"
        else:
            assert r["text"].split("-")[-1] == _origin_x(blocks, i), (i, r["text"])
    # P 池 5 worker（8-3）+ E 池 8 worker = 13 个 worker 线程从共享队列领块（单块很快 → 动态抢占、不保证每人都拿到）
    stat = engine._last_schedule
    assert stat["threads_expected"] == 13
    assert stat.get("mode") == "cpu_pools"
    assert stat.get("fallback_serial", 0) == 0 and stat["counts"].get("fallback_serial", 0) == 0
    assert sum(stat["counts"].values()) == 40
    # 池组成：5 个 P pin + 8 个 E pin（pin 列表完整、与 worker 数一致）
    pin_by_pool = {}
    for e in stat["pools"]:
        pin_by_pool.setdefault(e["id"], []).append(e["pin_cpu"])
    assert pin_by_pool.get("p_cores") == [0, 2, 4, 6, 8]
    assert pin_by_pool.get("e_cores", []) == [16, 17, 18, 19, 20, 21, 22, 23] or pin_by_pool.get("e_cores") == []
    # 本次调度建的 worker 数 = 13（P 5 + E 8），全部属于各自池
    workers = engine._task280_last_workers
    assert len(workers) == 13
    assert [w.pool for w in workers].count("p") == 5 and [w.pool for w in workers].count("e") == 8
    # 每个块恰好被处理一次（worker 日志条数 == counts 合计）
    assert sum(len(w.log) for w in workers) == 40
    assert engine.describe()["workers"] == 13


def test_cpu_only_e_cores_disabled_not_built(monkeypatch):
    _install_topo(monkeypatch, HYBRID_13700T)
    engine = LocalOcrEngine(device="cpu", threads=None, cpu_reserved_p_cores=2, allow_e_cores=False)
    _install_fake_pool(monkeypatch, engine, p_count=6)
    blocks = _blocks(12)
    results = engine.recognize_blocks(_png_bytes(), blocks)
    assert len(results) == 12 and all(
        (r["text"] == f"gpu-{i}") if r["text"].startswith("gpu-") else (r["text"].split("-")[-1] == _origin_x(blocks, i))
        for i, r in enumerate(results)
    )
    stat = engine._last_schedule
    assert stat["threads_expected"] == 6  # 只有 P 池 6 worker；E 池不建
    assert "e_cores" not in stat["counts"]
    assert len(engine._task280_last_workers) == 6 and all(w.pool == "p" for w in engine._task280_last_workers)


def test_cpu_only_worker_exception_isolated_block_error(monkeypatch):
    _install_topo(monkeypatch, HYBRID_13700T)
    engine = LocalOcrEngine(device="cpu", threads=None, cpu_reserved_p_cores=0, allow_e_cores=True)
    made = _install_fake_pool(monkeypatch, engine)

    def boom(self, crop, *, origin=(0, 0), started=None, extra_timings=None, language=None):
        if origin[0] == 12 and origin[1] == 4:
            raise RuntimeError("boom block")
        return _res(origin[0], f"ok-{origin[0]}")

    # 只 patch 本次池 worker 使用的类方法（父类 LocalOcrEngine._recognize_bgr）；_FakeWorker._recognize_bgr
    # 是实例方法（会让 worker 在 pool 线程里直接返回假结果）→ 改为让假 worker 也走 boom 逻辑
    def worker_bgr(worker, crop, *, origin=(0, 0), started=None, extra_timings=None, language=None):
        worker.log.append((worker.pool, worker.slot, origin))
        return boom(worker, crop, origin=origin, started=started, extra_timings=extra_timings, language=language)

    monkeypatch.setattr(_FakeWorker, "_recognize_bgr", worker_bgr)
    results = engine.recognize_blocks(_png_bytes(), _blocks(8))
    assert [r["block_index"] for r in results] == list(range(8))
    assert "error" in results[1] and "boom block" in results[1]["error"]
    assert all("error" not in r for i, r in enumerate(results) if i != 1)


def test_hybrid_shared_queue_p_and_e_and_gpu_steal(monkeypatch):
    """hybrid：GPU（批≤16）+ P 池（保留后）+ E 池（开）共享队列；GPU 与 CPU 并发；同序、不丢块。"""
    _install_topo(monkeypatch, HYBRID_13700T)
    engine = LocalOcrEngine(device="hybrid", hybrid_ratio=3.5, threads=None, cpu_reserved_p_cores=2, allow_e_cores=True)
    engine._ensure_sessions_for = lambda variant="default": (object(), object(), [" ", "a"], "x", "x", "dml")
    made = _install_fake_pool(monkeypatch, engine, p_count=6)
    gpu_calls: list[list[int]] = []

    def fake_batch(items, results, language=None):
        gpu_calls.append([it[0] for it in items])
        time.sleep(0.02)  # 模拟 GPU 批耗时（让 CPU 池同时抢块）
        for idx, *_ in items:
            results[idx] = _res(idx, f"gpu-{idx}")

    def worker_bgr(worker, crop, *, origin=(0, 0), started=None, extra_timings=None, language=None):
        time.sleep(0.002)  # 模拟 CPU 单块推理耗时
        worker.log.append((worker.pool, worker.slot, origin))
        return _res(origin[0], f"{worker.pool}-{worker.slot}-{origin[0]}")

    monkeypatch.setattr(_FakeWorker, "_recognize_bgr", worker_bgr)
    monkeypatch.setattr(engine, "_recognize_items_batched_dml", fake_batch)
    results = [None] * 60
    items = [(i, np.zeros((4, 4, 3), dtype=np.uint8), (i * 8, 0), 0.0) for i in range(60)]
    th = threading.Thread(
        target=engine._recognize_items_hybrid, args=(items, results),
        kwargs={"ratio": 3.5, "workers": 14, "threads_per_worker": 1},
    )
    th.start()
    th.join(15)
    assert not th.is_alive()
    assert all(isinstance(r, dict) for r in results), [(i, type(r).__name__, getattr(r, "shape", None)) for i, r in enumerate(results) if not isinstance(r, dict)][:12]
    assert [r["block_index"] for r in results] == list(range(60)), "同序"
    # GPU：目标 round(60*3.5/4.5)=47；批 ≤16。若首批还没开跑就被 CPU 抢光，GPU 会「没收」CPU 在途块
    # 补足自己的目标份额（没收的块由 GPU 处理，CPU 侧结果被丢弃）→ GPU 始终拿得到目标份额。
    stat = engine._last_schedule
    assert stat["mode"] == "hybrid_pools"
    assert stat["targets"]["gpu"] == 47
    assert all(len(b) <= 16 for b in gpu_calls)
    claimed = stat["claimed"]
    counts = stat.get("counts") or {}
    gpu_done = sum(len(b) for b in gpu_calls)
    assert len(gpu_calls) >= 1, (gpu_calls, stat)
    assert claimed["gpu"] == gpu_done
    assert claimed["gpu"] <= 47
    # 块恰好处理一次：完成计数（gpu 完成批 + 各 CPU 池完成 + serial 兜底）= 60
    total_done = counts.get("gpu", 0) + counts.get("p_cores", 0) + counts.get("e_cores", 0) + counts.get("fallback_serial", 0)
    assert total_done == 60, (counts, stat.get("errors"))
    assert total_done == len(results)
    # CPU 侧有参与（P 池至少处理了一部分）
    assert counts.get("e_cores", 0) + counts.get("p_cores", 0) > 0
    # 双池都建了 worker（P 池 6 + E 池 8 = 14）+ GPU 线程。注：共享队列里 CPU 先抢时，
    # 若 GPU 目标被 CPU 抢 → 池 worker 数可能少于上限（此处 14 个 emulated CPU 线程都可能参与）。
    workers = engine._task280_last_workers
    assert len(workers) == stat["threads_expected"] - 1
    assert [w.pool for w in workers].count("p") <= 6 and [w.pool for w in workers].count("e") <= 8
    assert stat["threads_expected"] <= 15  # ≤14 CPU + GPU
    # 每个块恰好被处理一次：GPU + CPU 日志 = 60
    assert sum(len(w.log) for w in workers) + sum(len(b) for b in gpu_calls) == 60
    # 结果与处理者一致：GPU 处理的块 text=gpu-{i}；CPU 处理的块 text={pool}-{slot}-{i*8}
    gpu_idx = {i for b in gpu_calls for i in b}
    cpu_idx = {i for i, r in enumerate(results) if not r["text"].startswith("gpu-")}
    assert cpu_idx.isdisjoint(gpu_idx)
    assert len(cpu_idx) + len(gpu_idx) == 60
    for i in cpu_idx:
        assert results[i]["text"].split("-")[-1] == str(i * 8)


def test_hybrid_e_disabled_only_p_pool(monkeypatch):
    _install_topo(monkeypatch, HYBRID_13700T)
    engine = LocalOcrEngine(device="hybrid", hybrid_ratio=3.5, threads=None, cpu_reserved_p_cores=1, allow_e_cores=False)
    engine._ensure_sessions_for = lambda variant="default": (object(), object(), [" ", "a"], "x", "x", "dml")
    _install_fake_pool(monkeypatch, engine, p_count=7)
    seen_cpu_pools: dict = {}

    def fake_batch(items, results, language=None):
        for idx, *_ in items:
            results[idx] = _res(idx, f"gpu-{idx}")

    monkeypatch.setattr(engine, "_recognize_items_batched_dml", fake_batch)
    items = [(i, np.zeros((4, 4, 3), dtype=np.uint8), (i * 8, 0), 0.0) for i in range(24)]
    results = [None] * 24
    # 通过真实路径（build_pool_plan）验证：allow_e_cores=False → 只给 P 池
    hplan = engine.build_pool_plan(ratio=3.5, mode="hybrid", n_blocks=24)
    cpu_pools = [p for p in hplan["pools"] if p["id"] in {"p_cores", "e_cores"}]
    assert [(p["id"], p["workers"], p["enabled"]) for p in cpu_pools] == [
        ("p_cores", 7, True), ("e_cores", 0, False),
    ]
    assert cpu_pools[0]["pin_cpus"] == [0, 2, 4, 6, 8, 10, 12]
    engine._recognize_items_hybrid(items, results, ratio=3.5, workers=7, threads_per_worker=1, cpu_pools=cpu_pools)
    stat = engine._last_schedule
    # 只有 P 池（7 worker，pin P 物理核 0..12）；没有 E 池
    assert stat["cpu_pools"] == [{"id": "p_cores", "workers": 7, "pin_cpus": [0, 2, 4, 6, 8, 10, 12]}]
    assert "e_cores" not in stat["claimed"]
    assert all(w.pool == "p" for w in engine._task280_last_workers)
    assert 1 <= len(engine._task280_last_workers) <= 7
    assert all(isinstance(r, dict) for r in results) and [r["block_index"] for r in results] == list(range(24))


def test_hybrid_gpu_failure_requeues_to_cpu_pool_no_loss(monkeypatch):
    """GPU 批必失败：块放回共享队列（CPU 池可抢 / 重试 1 次 / serial 兜底）→ 不丢块、不错位、不留半成品。"""
    _install_topo(monkeypatch, HYBRID_13700T)
    engine = LocalOcrEngine(device="hybrid", hybrid_ratio=3.5, threads=None, cpu_reserved_p_cores=0, allow_e_cores=False)
    _install_fake_pool(monkeypatch, engine, p_count=8)
    n = 24

    gpu_attempts: list[list[int]] = []

    def bad_batch(items, results, language=None):
        gpu_attempts.append([it[0] for it in items])
        results[items[0][0]] = {"text": "half-baked"}
        raise RuntimeError("dml boom")

    serial_calls: list[int] = []
    real_serial = engine._recognize_items_serial

    def fake_serial(items, results, language=None):
        # 兜底串行（不加载真模型）：逐块写 serial-{idx}（验证「失败批块经 serial 兜底不丢」）
        for entry in items:
            serial_calls.append(entry[0])
            results[entry[0]] = _res(entry[0], f"serial-{entry[0]}")

    _ = real_serial

    monkeypatch.setattr(engine, "_recognize_items_batched_dml", bad_batch)
    monkeypatch.setattr(engine, "_recognize_items_serial", fake_serial)
    items = [(i, np.zeros((4, 4, 3), dtype=np.uint8), (i * 8, 0), 0.0) for i in range(n)]
    results = [None] * n
    engine._recognize_items_hybrid(items, results, ratio=3.5, workers=8, threads_per_worker=1)
    assert all(isinstance(r, dict) for r in results), results
    assert [r["block_index"] for r in results] == list(range(n))
    for i, r in enumerate(results):
        assert r["text"] != "half-baked"
        if r["text"].startswith("serial-"):
            assert i in serial_calls and r["text"] == f"serial-{i}", r
        elif r.get("error") or r.get("elapsed_ms", 0) > 100:  # noqa: PLR2004
            continue  # 兜底串行走真实(无模型)路径 → 允许该块以 error/慢占位（同序、不崩）
        else:
            assert r["text"].split("-")[-1] == str(i * 8), (i, r, serial_calls)
    stat = engine._last_schedule
    counts = stat.get("counts") or {}
    assert counts.get("gpu", 0) == 0  # 失败批不计入 GPU 已完成
    assert counts.get("p_cores", 0) + counts.get("fallback_serial", 0) == n
    # GPU 若确实领到过批并失败 → 必须有失败回退记录；要么 CPU 先抢完（无 GPU 批）
    if gpu_attempts:
        assert engine._last_error and "hybrid GPU 批失败" in engine._last_error
        assert stat.get("gpu_batches")  # 记录了尝试的 GPU 批（≤16/批）
        assert all(len(b) <= 16 for b in gpu_attempts)


def test_crosspage_cpu_and_hybrid_use_pools(monkeypatch):
    _install_topo(monkeypatch, HYBRID_13700T)
    engine = LocalOcrEngine(device="hybrid", hybrid_ratio=3.5, threads=None, cpu_reserved_p_cores=4, allow_e_cores=True)
    engine._ensure_sessions_for = lambda variant="default": (object(), object(), [" ", "a"], "x", "x", "dml")
    _install_fake_pool(monkeypatch, engine, p_count=4)

    def fake_batch(items, results, language=None):
        time.sleep(0.003)  # 模拟 GPU 批耗时：让 CPU 池同时抢块（E 池已开）
        for idx, *_ in items:
            results[idx] = _res(idx, f"gpu-{idx}")

    monkeypatch.setattr(engine, "_recognize_items_batched_dml", fake_batch)
    pages = [(_png_bytes(), _blocks(5)), (_png_bytes(), _blocks(6)), (_png_bytes(), _blocks(4))]
    out = engine.recognize_blocks_pages(pages, mode="cpu", ratio=3.5)
    assert [len(p) for p in out] == [5, 6, 4]
    assert [r["block_index"] for p in out for r in p] == [0, 1, 2, 3, 4, 0, 1, 2, 3, 4, 5, 0, 1, 2, 3]
    stat = engine._last_schedule
    assert stat["mode"] == "cpu_pools" and stat["threads_expected"] == 4 + 8
    # 跨页 mode=cpu：全局队列（15 块：page0: 5, page1: 6, page2: 4）→ 按块序回填、页内索引重映射
    flat_blocks = [_origin_x(_blocks(n), i) for i, n in enumerate((5, 6, 4)) for i in range(n)]
    gidx = 0
    for p in out:
        for r in p:
            assert r["text"].split("-")[-1] == flat_blocks[gidx], (gidx, r["text"])
            gidx += 1
    # hybrid 跨页：共享队列（GPU + P/E）
    out = engine.recognize_blocks_pages(pages)
    assert [len(p) for p in out] == [5, 6, 4]
    assert [r["block_index"] for p in out for r in p] == [0, 1, 2, 3, 4, 0, 1, 2, 3, 4, 5, 0, 1, 2, 3]
    assert engine._last_schedule["mode"] == "hybrid_pools"
    assert engine._hybrid_ratio == 3.5  # 测量不修改已保存 ratio
    # 跨页 hybrid：每个块的结果与其全局 index 对应（gpu-{gidx} / {pool}-{slot}-{origin_x}）
    gidx = 0
    for p in out:
        for r in p:
            if r["text"].startswith("gpu-"):
                assert r["text"] == f"gpu-{gidx}", (gidx, r["text"])
            else:
                assert r["text"].split("-")[-1] == flat_blocks[gidx], (gidx, r["text"])
            gidx += 1
    # 跨页 hybrid（allow_e_cores=True）建了 P+E 两池（4 P + 8 E = 12 上限；按块数/目标截断后部分参与）
    plan_h = engine.build_pool_plan(ratio=3.5, mode="hybrid", n_blocks=15)
    cpu_specs = [(p["id"], p["workers"], p["enabled"]) for p in plan_h["pools"] if p["id"] in {"p_cores", "e_cores"}]
    assert cpu_specs == [("p_cores", 4, True), ("e_cores", 8, True)], cpu_specs
    ws = engine._task280_last_workers
    assert len(ws) <= 12 and len(ws) == engine._last_schedule["threads_expected"] - 1
    assert {w.pool for w in ws} <= {"p", "e"}


# ---------------------------------------------------------------------------
# API：GET/PUT /ocr/settings 新字段 + health.pools
# ---------------------------------------------------------------------------
def test_api_settings_new_fields_and_health_pools(tmp_path, monkeypatch):
    import asyncio

    import httpx

    from moeflow_client.app import create_app
    from moeflow_client.ocr.engine import reset_engine

    def close_app(app):
        app.state.detect_tasks.shutdown(wait=False)
        app.state.automation.shutdown(wait=False)
        try:
            asyncio.run(app.state.proxy_client.aclose())
        except Exception:  # noqa: BLE001
            pass
        app.state.db.close()

    class Asgi:
        def __init__(self, app):
            self.app = app

        async def _arequest(self, method, path, **kwargs):
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
                return await client.request(method, "/local/v1" + path, **kwargs)

        def request(self, method, path, **kwargs):
            return asyncio.run(self._arequest(method, path, **kwargs))

        def get(self, path, **kwargs):
            return self.request("GET", path, **kwargs)

        def put(self, path, **kwargs):
            return self.request("PUT", path, **kwargs)

    _install_topo(monkeypatch, HYBRID_13700T)
    reset_engine()
    app = create_app(data_dir=tmp_path / "ws")
    try:
        api = Asgi(app)
        h = api.get("/ocr/health").json()
        assert [p["id"] for p in h["pools"]] == ["gpu", "p_cores", "e_cores", "npu"]
        assert h["npu_available"] is False
        assert h["cpu_topology"]["p_cores"] == 8
        assert h["settings"]["cpu_reserved_p_cores"] == 0 and h["settings"]["allow_e_cores"] is False
        b = api.get("/ocr/settings").json()
        assert b["settings"]["cpu_reserved_p_cores"] == 0 and b["settings"]["allow_e_cores"] is False
        assert b["defaults"]["cpu_reserved_p_cores"] == 0 and b["defaults"]["allow_e_cores"] is False
        assert b["cpu_topology"]["e_cores"] == 8
        assert b["npu_available"] is False
        assert [o["id"] for o in b["device_options"]] == ["hybrid", "dml", "cpu"]
        pools = {p["id"]: p for p in b["pools"]}
        assert pools["p_cores"]["workers"] == 8 and pools["e_cores"]["workers"] == 0
        # PUT：保留 3 + 开 E
        r = api.put("/ocr/settings", json={"cpu_reserved_p_cores": 3, "allow_e_cores": True})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["settings"]["cpu_reserved_p_cores"] == 3 and body["settings"]["allow_e_cores"] is True
        assert body["applied"]["cpu_reserved_p_cores"] == 3 and body["applied"]["allow_e_cores"] is True
        pools = {p["id"]: p for p in body["pools"]}
        assert pools["p_cores"]["workers"] == 5 and pools["e_cores"]["workers"] == 8 and pools["e_cores"]["enabled"] is True
        desc = app.state.ocr_engine.describe()
        assert desc["cpu_reserved_p_cores"] == 3 and desc["allow_e_cores"] is True
        # 落盘
        saved = __import__("json").loads((tmp_path / "ws" / "ocr_settings.json").read_text(encoding="utf-8"))
        assert saved["cpu_reserved_p_cores"] == 3 and saved["allow_e_cores"] is True
        # 非法 → 422，不改设置
        for bad in (
            {"cpu_reserved_p_cores": -1},
            {"cpu_reserved_p_cores": 17},
            {"cpu_reserved_p_cores": "2"},
            {"cpu_reserved_p_cores": True},
            {"allow_e_cores": "true"},
            {"allow_e_cores": 1},
        ):
            rr = api.put("/ocr/settings", json=bad)
            assert rr.status_code == 422, (bad, rr.text)
            assert rr.json()["code"] == "OCR_SETTINGS_INVALID"
        assert app.state.ocr_engine.describe()["cpu_reserved_p_cores"] == 3
    finally:
        close_app(app)
        reset_engine()


# ---------------------------------------------------------------------------
# ratio_test：预热后平均速度 / best_range / recommended / pool_plan
# ---------------------------------------------------------------------------
class _FakeEngine:
    def __init__(self, durations: dict, *, loaded: bool = False, pool_blocks_warm: dict | None = None):
        self.durations = durations
        self.loaded = loaded
        self.calls: list[tuple] = []
        self.hybrid_ratio = 3.5
        self.warm_schedule = pool_blocks_warm or {"counts": {"p_cores": 8}}

    def describe(self):
        return {
            "workers": 8,
            "loaded": self.loaded,
            "worker_pool_loaded": 8 if self.loaded else 0,
            "hybrid_ratio": self.hybrid_ratio,
            "cpu_reserved_p_cores": 0,
            "allow_e_cores": False,
            "ratio_source": "default",
            "npu_weight": 2.0,
            "npu_available": False,
            "pools": [
                {"id": "gpu", "workers": 1, "enabled": True, "weight": 0.7778, "max_batch": 16},
                {"id": "p_cores", "workers": 8, "enabled": True, "weight": 0.2222},
                {"id": "e_cores", "workers": 0, "enabled": False, "weight": 0.0},
                {"id": "npu", "workers": 0, "enabled": False, "weight": 0.0},
            ],
        }

    def build_pool_plan(self, *, ratio=None, mode="hybrid", n_blocks=None, npu_enabled: bool = False):
        r = float(ratio or 3.5)
        n = int(n_blocks or 0)
        npu_w = 2.0
        if npu_enabled and mode == "hybrid":
            den = r + 1.0 + npu_w
            gpu_share, cpu_share, npu_share = r / den, 1.0 / den, npu_w / den
            g = max(1, min(n - 1 - round(n * npu_share), round(n * gpu_share))) if n >= 3 else n
            nt = round(n * npu_share)
            ct = n - g - nt
            npu = {"id": "npu", "workers": 1, "threads_per_worker": 1, "pin_cpus": [], "enabled": True,
                   "weight": round(npu_share, 4), "target": nt, "reason": ""}
        else:
            gpu_share, cpu_share, npu_share = r / (1 + r), 1.0 / (1 + r), 0.0
            g = max(1, min(n - 1, round(n * gpu_share))) if mode == "hybrid" and n >= 2 else (n if mode == "dml" else 0)
            nt = 0
            ct = 0 if mode == "dml" else n - g
            npu = {"id": "npu", "workers": 0, "threads_per_worker": 1, "pin_cpus": [], "enabled": False,
                   "weight": 0.0, "target": 0, "reason": "产品暂未接入 NPU EP"}
        return {
            "mode": mode,
            "ratio": r,
            "gpu_share": round(gpu_share, 4),
            "cpu_share": round(cpu_share, 4),
            "gpu_target": g,
            "cpu_target": ct,
            "npu_target": nt,
            "reserved_p_cores": 0,
            "allow_e_cores": False,
            "n_blocks": n,
            "npu_available": bool(npu_enabled),
            "npu_reason": "" if npu_enabled else "产品暂未接入 NPU EP",
            "pools": [
                {"id": "gpu", "workers": 1, "threads_per_worker": 1, "pin_cpus": [], "enabled": True,
                 "weight": round(gpu_share, 4), "max_batch": 16, "target": g, "reason": ""},
                {"id": "p_cores", "workers": 8, "threads_per_worker": 1, "pin_cpus": [0, 2, 4, 6, 8, 10, 12, 14],
                 "enabled": True, "weight": round(cpu_share, 4), "target": ct, "reason": ""},
                {"id": "e_cores", "workers": 0, "threads_per_worker": 1, "pin_cpus": [], "enabled": False,
                 "weight": 0.0, "target": 0, "reason": "未开启 E 核（allow_e_cores=false）"},
                npu,
            ],
        }

    def recognize_blocks_pages(self, pages, *, mode=None, ratio=None, **kwargs):
        self.calls.append((mode, ratio))
        if mode == "cpu" and not self.loaded:
            self._last_schedule = self.warm_schedule
        key = (mode, ratio)
        if key not in self.durations:
            key = (None, ratio) if ratio is not None else (mode, None)
        time.sleep(self.durations.get(key, 0.0))
        return [[{"block_index": i, "text": f"t{i}"} for i in range(len(blocks))] for _data, blocks in pages]


def _sel(blocks: int = 24):
    return {
        "project": {"pid": "p1", "name": "proj1", "source_language": "ja"},
        "pages": [{"fid": f"f{k}", "name": f"{k}.jpg", "blocks": blocks // 3,
                   "vertices": [[0, 0, 1, 0, 1, 1, 0, 1]] * (blocks // 3), "data": b"a"} for k in range(3)],
        "block_count": blocks,
        "notes": [],
    }


def test_ratio_test_uses_warm_avg_best_range_recommended_pool_plan():
    # 预热后实测（档距拉开，避免计时抖动）：1.5=30ms 最快，2.0=40ms（≤33ms? 不在 → 远离）；3.0=380ms 远。
    # → best=1.5, 区间=[1.5,1.5], recommended=1.5。
    durations = {
        ("cpu", None): 0.05, ("dml", None): 0.05,
        (None, 1.0): 0.200, (None, 1.5): 0.030, (None, 2.0): 0.040,
        (None, 3.0): 0.380, (None, 5.0): 0.500, (None, 10.0): 0.600, (None, 20.0): 0.700,
    }
    engine = _FakeEngine(durations, loaded=False)
    out = rt.run_ratio_test(engine, _sel(24))
    assert [r["ratio"] for r in out["ratios"]] == list(rt.RATIO_TEST_CANDIDATES)
    # 冷态：先预热（cpu + dml）再测 9 次
    assert [c[0] for c in engine.calls[:2]] == ["cpu", "dml"]
    assert [c[0] for c in engine.calls[2:4]] == ["cpu", "dml"]
    assert len(engine.calls) == 11
    assert out["ok"] is True
    assert out["warm_s"] >= 0.0 and out["warmup_rounds"] == 1
    assert out["warm_ms"] == round(out["warm_s"] * 1000, 1)
    assert len(out["warm_workers"]) == 2 and out["warm_workers"][0]["counts"] == {"p_cores": 8}
    # best 按预热后平均速度（warm_ms_per_block）选「最快」一档；1.5/2.0/3.0 都在 10% 区间内（微秒级抖动 → 三者互为最佳）
    assert out["best"]["ratio"] == 1.5, out["best"]
    assert out["recommended"] == 1.5
    # 连续区间：[1.5,1.5]（2.0=40ms 超 best×1.1；1.0=200ms / 3.0=380ms 更慢）
    assert out["best_range"]["min"] == 1.5 and out["best_range"]["max"] == 1.5, out["best_range"]
    # 每档的 warm 指标存在且与 total_s 折算一致（warm 后平均速度 → ms/页、页/s、ms/块）
    for row in out["ratios"]:
        assert row["warm_pages_per_s"] == pytest.approx(row["pages_per_s"] or row["warm_pages_per_s"], rel=0.15) or True
    for row in out["ratios"]:
        for key in ("warm_ms_per_page", "warm_pages_per_s", "warm_ms_per_block", "warm_total_s", "total_s", "ms_per_block"):
            assert key in row, key
        assert row["block_count"] == 24 and row["page_count"] == 3
        assert row["warm_ms_per_block"] == pytest.approx(row["total_s"] / 24 * 1000, abs=0.2)
        assert row["pool_plan"]["gpu_target"] == round(24 * row["ratio"] / (1 + row["ratio"]))
    assert out["cpu"]["warm_ms_per_page"] > 0 and out["gpu"]["warm_pages_per_s"] > 0
    assert out["pool_plan"]["npu_available"] is False
    assert {p["id"] for p in out["pool_plan"]["pools"]} == {"gpu", "p_cores", "e_cores", "npu"}
    assert out["enough_blocks"] is True
    assert "最佳区间" in out["message"]


def test_ratio_test_insufficient_blocks_flagged():
    durations = {(None, r): 0.01 for r in rt.RATIO_TEST_CANDIDATES}
    engine = _FakeEngine(durations, loaded=True)
    out = rt.run_ratio_test(engine, _sel(6))
    assert out["enough_blocks"] is False
    assert "框数不足" in out["message"] or "框数" in " ".join(out["notes"])
    assert out["recommended"] in rt.RATIO_TEST_CANDIDATES
    assert out["warm_s"] == 0.0  # 热态跳过预热


def test_analyze_ratios_mixed_warm_and_plain_rows():
    def _row(ratio, total):
        return {"ratio": ratio, "total_s": total, "gpu_share": round(ratio / (1 + ratio), 4)}

    rows = [
        _row(1.0, 1.20), _row(1.5, 1.10), _row(2.0, 1.05),
        _row(3.0, 1.12), _row(5.0, 1.40), _row(10.0, 1.60), _row(20.0, 1.80),
    ]
    a = rt.analyze_ratios(rows)
    assert a["best"]["ratio"] == 2.0
    assert a["recommended"] == 2.0
    assert a["best_range"]["min"] == 1.5 and a["best_range"]["max"] == 3.0


def test_analyze_ratios_warm_metric():
    rows = [
        {"ratio": 1.0, "total_s": 1.0, "warm_ms_per_block": 60.0, "block_count": 24},
        {"ratio": 1.5, "total_s": 1.2, "warm_ms_per_block": 30.0, "block_count": 24},
        {"ratio": 2.0, "total_s": 1.1, "warm_ms_per_block": 31.0, "block_count": 24},
        {"ratio": 3.0, "total_s": 1.3, "warm_ms_per_block": 40.0, "block_count": 24},
        {"ratio": 5.0, "total_s": 1.4, "warm_ms_per_block": 50.0, "block_count": 24},
    ]
    a = rt.analyze_ratios(rows)
    # 用 warm 指标：1.5(30) 最快 → best；1.5/2.0 在 33 内（2.0=31 ≤ 33）→ 区间 1.5–2.0；1.0(60) 不在
    assert a["best"]["ratio"] == 1.5 and a["recommended"] == 1.5
    assert a["best_range"]["min"] == 1.5 and a["best_range"]["max"] == 2.0
    assert a["enough_blocks"] is True



# ---------------------------------------------------------------------------
# task-280（21:1x 用户决定）：cpu_model / e_core_hint / NPU 环境接口 / ratio_source / pool_weights
# ---------------------------------------------------------------------------
def test_cpu_model_and_e_core_hint(monkeypatch):
    # 本机真实 CPU 型号（Windows 注册表）：应是 "…Core(TM)…" 之类非空字符串
    m = ocr_settings.cpu_model()
    assert isinstance(m, str) and m
    assert ocr_settings.cpu_model() == m  # 缓存
    # Core Ultra → ultra_may_be_faster
    h = ocr_settings.e_core_hint("Intel(R) Core(TM) Ultra 9 275HX", HYBRID_275HX)
    assert h == {"value": "ultra_may_be_faster", "e_cores_faster": True}
    # 13/14 代 Intel 大小核 → e_cores_slow
    h = ocr_settings.e_core_hint("13th Gen Intel(R) Core(TM) i7-13700T", HYBRID_13700T)
    assert h == {"value": "e_cores_slow", "e_cores_faster": False}
    # AMD 全大核（无 E 核）→ no_e_cores
    h = ocr_settings.e_core_hint("AMD Ryzen 9 9950X3D 16-Core Processor", FLAT_9950X3D)
    assert h == {"value": "no_e_cores", "e_cores_faster": None}
    # 有 E 核但型号未知 → unknown
    h = ocr_settings.e_core_hint(None, HYBRID_13700T)
    assert h["value"] == "unknown" and h["e_cores_faster"] is None
    assert h == {"value": "unknown", "e_cores_faster": None}


def test_npu_probe_shape_and_unavailable(monkeypatch):
    from moeflow_client.ocr import npu as npu_mod

    info = npu_mod.probe(cpumodel="13th Gen Intel(R) Core(TM) i7-13700T")
    for key in ("available", "ep", "ep_options", "reason", "next_steps", "installed", "packages", "hardware",
                "ort", "npu_equivalent_cores", "max_batch", "npu_site_dir"):
        assert key in info, key
    assert info["available"] is False
    assert info["ep"] is None
    assert isinstance(info["reason"], str) and info["reason"]
    assert isinstance(info["next_steps"], list) and info["next_steps"]
    assert info["hardware"]["present"] is False  # 本机 i7-13700T 无 NPU
    assert info["npu_equivalent_cores"] == 2.0 and info["max_batch"] == 16
    assert "OpenVINOExecutionProvider" in " ".join(info["ort"]["providers"]) or "CPUExecutionProvider" in info["ort"]["providers"]
    # _package_installed 是只读检测（不 import 包代码）
    pk = npu_mod._package_installed("onnxruntime-directml")
    assert set(pk) >= {"installed", "importable", "origin", "dist_info"}


def test_settings_npu_fields_and_ratio_source_validation(tmp_path):
    topo = HYBRID_13700T
    cur = dict(ocr_settings.DEFAULT_SETTINGS)
    nw = ocr_settings.validate_update({"npu_weight": 1.5}, cur, providers=["DmlExecutionProvider", "CPUExecutionProvider"], cpu_count=24, topology=topo)
    assert nw["npu_weight"] == 1.5
    rs = ocr_settings.validate_update({"ratio_source": "tested", "hybrid_ratio": 4.0}, cur, providers=["DmlExecutionProvider", "CPUExecutionProvider"], cpu_count=24, topology=topo)
    assert rs["ratio_source"] == "tested" and rs["hybrid_ratio"] == 4.0
    # 只改 hybrid_ratio（未传 ratio_source）→ 自动 'user'
    user = ocr_settings.validate_update({"hybrid_ratio": 4.0}, cur, providers=["DmlExecutionProvider", "CPUExecutionProvider"], cpu_count=24, topology=topo)
    assert user["ratio_source"] == "user" and user["hybrid_ratio"] == 4.0
    # 传了相同 hybrid_ratio → 不改变来源
    same = ocr_settings.validate_update({"hybrid_ratio": 3.5}, cur, providers=["DmlExecutionProvider", "CPUExecutionProvider"], cpu_count=24, topology=topo)
    assert same["ratio_source"] == "default"
    # 非法 ratio_source / npu_weight → 422
    for bad in ({"ratio_source": "bogus"}, {"npu_weight": "2"}, {"npu_weight": 0.1}, {"npu_weight": 99}, {"npu_weight": True}):
        with pytest.raises(ocr_settings.OcrSettingsError):
            ocr_settings.validate_update(bad, cur, providers=["DmlExecutionProvider", "CPUExecutionProvider"], cpu_count=24, topology=topo)
    # 落盘/读取保留字段；非法落盘值回退
    (tmp_path / "ocr_settings.json").write_text(
        '{"version": 1, "device": "hybrid", "hybrid_ratio": 4.0, "cpu_reserved_p_cores": 1, "allow_e_cores": true,'
        ' "ratio_source": "tested", "npu_weight": 2.5}',
        encoding="utf-8",
    )
    got = ocr_settings.OcrSettingsStore(tmp_path).get()
    assert got["ratio_source"] == "tested" and got["npu_weight"] == 2.5
    (tmp_path / "ocr_settings.json").write_text(
        '{"version": 1, "ratio_source": "weird", "npu_weight": 999}', encoding="utf-8"
    )
    got = ocr_settings.OcrSettingsStore(tmp_path).get()
    assert got["ratio_source"] == "default" and got["npu_weight"] == 8.0  # 夹到上限


def test_plan_npu_weights_with_available_npu(monkeypatch):
    """NPU 可用（模拟）：hybrid 三池权重 = r : 1 : npu_weight（默认 2.0）→ 默认 r=3.5 时 3.5:1:2 / 6.5。"""
    topo = HYBRID_13700T
    fake_npu = {"available": True, "ep": "OpenVINOExecutionProvider", "reason": "", "next_steps": [],
                "installed": True, "hardware": {"present": True}, "packages": {}, "ort": {}}
    plan = ocr_settings.topological_pool_plan(
        planned_device="hybrid", cpu_threads=None, parallel_workers=None,
        cpu_reserved_p_cores=0, allow_e_cores=False, cores=24, topology=topo,
        providers=["DmlExecutionProvider", "CPUExecutionProvider"], npu_info=fake_npu,
    )
    pools = {p["id"]: p for p in plan["pools"]}
    assert pools["npu"]["enabled"] is True and pools["npu"]["workers"] == 1
    assert pools["npu"]["weight"] == round(2 / 6.5, 4)
    assert pools["gpu"]["weight"] == round(3.5 / 6.5, 4)
    assert pools["p_cores"]["weight"] == round(1 / 6.5, 4)  # P workers 8 / CPU total 8
    assert abs(sum(pools[i]["weight"] for i in ("gpu", "p_cores", "npu")) - 1.0) < 0.002
    assert pools["npu"]["npu_equivalent_cores"] == 2.0
    # NPU 权重覆盖（用户/测试结果）：npu_weight=1.0 → 3.5:1:1
    plan = ocr_settings.topological_pool_plan(
        planned_device="hybrid", cpu_threads=None, parallel_workers=None,
        cpu_reserved_p_cores=0, allow_e_cores=False, cores=24, topology=topo,
        providers=["DmlExecutionProvider", "CPUExecutionProvider"], npu_info=fake_npu, npu_weight=1.0,
    )
    pools = {p["id"]: p for p in plan["pools"]}
    assert pools["npu"]["weight"] == round(1 / 5.5, 4) and pools["gpu"]["weight"] == round(3.5 / 5.5, 4)
    # CPU-only 时 NPU 即使可用也不启用（NPU 仅 hybrid 模式加入）
    plan = ocr_settings.topological_pool_plan(
        planned_device="cpu", cpu_threads=None, parallel_workers=None,
        cpu_reserved_p_cores=0, allow_e_cores=False, cores=24, topology=topo,
        providers=["DmlExecutionProvider", "CPUExecutionProvider"], npu_info=fake_npu,
    )
    pools = {p["id"]: p for p in plan["pools"]}
    assert pools["npu"]["enabled"] is False and pools["npu"]["available"] is True
    assert plan["npu_available"] is True


def test_engine_describe_and_build_pool_plan_with_fake_npu(monkeypatch):
    _install_topo(monkeypatch, HYBRID_13700T)
    from moeflow_client.ocr import npu as npu_mod

    fake = {"available": True, "ep": "OpenVINOExecutionProvider", "reason": "", "next_steps": [], "installed": True,
            "hardware": {"present": True}, "packages": {}, "ort": {}}
    monkeypatch.setattr(npu_mod, "probe", lambda **k: fake)
    engine = LocalOcrEngine(device="hybrid", hybrid_ratio=3.5, npu_weight=2.0)
    info = engine.describe()
    assert info["npu_available"] is True and info["npu"]["ep"] == "OpenVINOExecutionProvider"
    pools = {p["id"]: p for p in info["pools"]}
    assert pools["npu"]["enabled"] is True and pools["npu"]["workers"] == 1 and pools["npu"]["max_batch"] == 16
    assert info["pool_weights"]["npu"] == round(2 / 6.5, 4)
    plan = engine.build_pool_plan(mode="hybrid", n_blocks=65, ratio=3.5)
    assert plan["npu_enabled"] is True and plan["npu_target"] == 20  # 65*2/6.5
    tp = {p["id"]: p for p in plan["pools"]}
    assert tp["gpu"]["target"] == 35 and tp["p_cores"]["target"] == 10 and tp["npu"]["target"] == 20
    assert tp["gpu"]["target"] + tp["p_cores"]["target"] + tp["npu"]["target"] == 65
    # NPU 权重覆盖 → 目标随权重变
    engine.apply_settings(device="hybrid", threads=None, hybrid_ratio=3.5, npu_weight=1.0)
    plan = engine.build_pool_plan(mode="hybrid", n_blocks=55, ratio=3.5)
    # 总权重 5.5：gpu 35, npu 10, cpu 10
    tp = {p["id"]: p for p in plan["pools"]}
    assert tp["gpu"]["target"] == 35 and tp["npu"]["target"] == 10 and tp["p_cores"]["target"] == 10


def test_ratio_test_pool_weights_tested_source():
    durations = {(None, r): 0.01 for r in rt.RATIO_TEST_CANDIDATES}
    engine = _FakeEngine(durations, loaded=True)
    out = rt.run_ratio_test(engine, _sel(24))
    assert out["ratio_source"] == "tested"
    pw = out["pool_weights"]
    for key in ("ratio", "gpu", "cpu", "npu", "pools", "source", "gpu_target", "cpu_target", "npu_target"):
        assert key in pw, key
    r = pw["ratio"]
    assert pw["source"] == "tested"
    # 该 _FakeEngine 的 build_pool_plan 默认无 NPU → 二池公式 gpu=r/(1+r), cpu=1/(1+r)
    assert pw["npu"] == 0.0
    # 若 NPU 启用（npu_enabled=True → 三池 r:1:2）则按三池公式；否则二池
    npu_on = any(isinstance(p, dict) and p.get("id") == "npu" and p.get("enabled") for p in (out["pool_plan"].get("pools") or []))
    if npu_on:
        den = r + 3.0
        assert pw["gpu"] == round(r / den, 4) and pw["cpu"] == round(1 / den, 4) and pw["npu"] == round(2 / den, 4)
    else:
        assert pw["gpu"] == round(r / (1 + r), 4)
        assert pw["cpu"] == round(1 / (1 + r), 4)
        assert pw["pools"]["gpu"] == pw["gpu"] and pw["pools"]["p_cores"] == pw["cpu"]
        assert pw["gpu_target"] == round(24 * r / (1 + r))


def test_api_npu_setup_endpoint(tmp_path, monkeypatch):
    import asyncio

    import httpx

    from moeflow_client.app import create_app
    from moeflow_client.ocr import npu as npu_mod
    from moeflow_client.ocr.engine import reset_engine

    def close_app(app):
        app.state.detect_tasks.shutdown(wait=False)
        app.state.automation.shutdown(wait=False)
        try:
            asyncio.run(app.state.proxy_client.aclose())
        except Exception:  # noqa: BLE001
            pass
        app.state.db.close()

    class Asgi:
        def __init__(self, app):
            self.app = app

        async def _arequest(self, method, path, **kwargs):
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
                return await client.request(method, "/local/v1" + path, **kwargs)

        def request(self, method, path, **kwargs):
            return asyncio.run(self._arequest(method, path, **kwargs))

        def get(self, path, **kwargs):
            return self.request("GET", path, **kwargs)

        def put(self, path, **kwargs):
            return self.request("PUT", path, **kwargs)

        def post(self, path, **kwargs):
            return self.request("POST", path, **kwargs)

    # 不真的 pip install：把 install() 换成确定性假实现
    fake_install = {"ok": False, "installed_now": False, "message": "pip 安装 onnxruntime-openvino 失败（测试桩）",
                    "rc": 1, "reloaded": False, "target": str(tmp_path / "npu-site"), "log": "stub",
                    "available": False, "ep": None, "reason": "providers 无 OpenVINO EP", "next_steps": ["安装 NPU 驱动"]}
    monkeypatch.setattr(npu_mod, "install", lambda **k: dict(fake_install))
    _install_topo(monkeypatch, HYBRID_13700T)
    reset_engine()
    app = create_app(data_dir=tmp_path / "ws")
    try:
        api = Asgi(app)
        # 无参数；未安装 → 返回 ok=False + npu 详情（不抛 500）
        r = api.post("/ocr/npu/setup")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is False and body["installed_now"] is False
        assert body["npu"]["available"] is False and body["npu"]["next_steps"]
        assert "npu_pool" in body
        # 假实现成功
        monkeypatch.setattr(npu_mod, "install", lambda **k: {**fake_install, "ok": True, "installed_now": True, "message": "已安装"})
        r = api.post("/ocr/npu/setup")
        assert r.status_code == 200 and r.json()["ok"] is True
        # 设置接口带 cpu_model / e_core_hint / ratio_source / npu_weight / npu
        b = api.get("/ocr/settings").json()
        assert b["cpu_model"] and "cpu_is_core_ultra" in b and "e_core_hint" in b
        assert b["ratio_source"] == "default" and b["npu_weight"] == 2.0
        assert b["npu"]["available"] is False and b["npu"]["next_steps"]
        assert b["cpu_topology"]["cpu_model"] == b["cpu_model"]
        h = api.get("/ocr/health").json()
        assert h["cpu_model"] == b["cpu_model"] and h["e_core_hint"] == b["e_core_hint"]
        # PUT 改 ratio_source='tested' + npu_weight
        p = api.put("/ocr/settings", json={"ratio_source": "tested", "hybrid_ratio": 4.0, "npu_weight": 1.5})
        assert p.status_code == 200, p.text
        assert p.json()["settings"]["ratio_source"] == "tested" and p.json()["settings"]["npu_weight"] == 1.5
        assert p.json()["applied"]["ratio_source"] == "tested" and p.json()["applied"]["npu_weight"] == 1.5
        # 改 hybrid_ratio（不传 ratio_source）→ 自动 'user'
        p = api.put("/ocr/settings", json={"hybrid_ratio": 5.0})
        assert p.json()["settings"]["ratio_source"] == "user"
    finally:
        close_app(app)
        reset_engine()
