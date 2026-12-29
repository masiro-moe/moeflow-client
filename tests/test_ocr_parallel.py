"""task-228：CPU 按框并行（worker 池）/ `recognize_blocks` 单测（不加载真模型）。

用 monkeypatch 替换 `_ensure_sessions` / `_recognize_bgr`，只验证并行编排、顺序、错误隔离、
池生命周期（filter_ruby 传播 / settings 变化丢弃 / 单块与 DML 回退串行）等编排语义。
"""
from __future__ import annotations

import io
import os
import threading
import time

import pytest
from PIL import Image

from moeflow_client.ocr.engine import LocalOcrEngine, resolve_block_bbox


def _png_bytes(w: int = 80, h: int = 80) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _blocks(count: int = 8):
    """互不重叠、padding=0 的合法像素框（origin_x 各不相同，便于用 text 校验顺序）。"""
    return [
        {"bbox_px": [4 + i * 8, 4, 10 + i * 8, 14], "padding": 0}
        for i in range(count)
    ]


class _FakeOcr:
    """共享状态：每次 `_recognize_bgr` 调用记录 (engine_id, thread_id, origin_x)。"""

    def __init__(
        self, *, raise_on_x: int | None = None, sleep_s: float = 0.01, effective: str = "cpu"
    ):
        self.raise_on_x = raise_on_x
        self.sleep_s = sleep_s
        self.effective = effective
        self.calls: list[tuple[int, int, int]] = []
        self._lock = threading.Lock()
        self.ensure_engines: list[int] = []

    def ensure(self, engine: LocalOcrEngine):
        with self._lock:
            self.ensure_engines.append(id(engine))
        return (object(), object(), [" ", "a"], "x", "x", self.effective)

    def recognize(self, engine: LocalOcrEngine, img, *, origin=(0, 0), started=None, extra_timings=None):
        x0 = int(origin[0])
        with self._lock:
            self.calls.append((id(engine), threading.get_native_id(), x0))
        if self.sleep_s:
            time.sleep(self.sleep_s)
        if self.raise_on_x is not None and x0 == self.raise_on_x:
            raise RuntimeError("boom at x=%d" % x0)
        return {
            "text": f"x{x0}",
            "confidence": 0.9,
            "lines": [{"text": f"x{x0}", "confidence": 0.9, "box": [], "det_score": 0.9}],
            "elapsed_ms": 1.0,
            "vertical": False,
            "line_count": 1,
            "detected_lines": 1,
            "effective_device": "cpu",
            "block_bbox": [x0, int(origin[1]), x0 + 6, int(origin[1]) + 10],
            "block_size": [6, 10],
            "timings_ms": {},
            "ruby_dropped": [],
            "ruby_dropped_count": 0,
            "ruby_filter_enabled": True,
        }


@pytest.fixture
def fake(monkeypatch):
    def install(
        *, raise_on_x: int | None = None, sleep_s: float = 0.01, effective: str = "cpu"
    ) -> _FakeOcr:
        ocr = _FakeOcr(raise_on_x=raise_on_x, sleep_s=sleep_s, effective=effective)
        monkeypatch.setattr(LocalOcrEngine, "_ensure_sessions", lambda engine: ocr.ensure(engine))
        monkeypatch.setattr(
            LocalOcrEngine,
            "_recognize_bgr",
            lambda engine, img, **kwargs: ocr.recognize(engine, img, **kwargs),
        )
        return ocr

    return install


def test_recognize_blocks_parallel_uses_worker_pool_keeps_order(fake):
    ocr = fake(sleep_s=0.02)
    engine = LocalOcrEngine(threads=None, parallel_workers=4)
    cores = os.cpu_count() or 1
    w_expected = min(4, cores)
    blocks = _blocks(8)
    results = engine.recognize_blocks(_png_bytes(), blocks)

    assert [r["block_index"] for r in results] == list(range(8))
    assert [r["text"] for r in results] == [f"x{b['bbox_px'][0]}" for b in blocks]
    # 4 个 worker（独立 engine）参与；主 engine 不走 _recognize_bgr
    engine_ids = {cid for cid, _tid, _x in ocr.calls}
    assert len(engine_ids) == w_expected, engine_ids
    assert id(engine) not in engine_ids
    assert len({tid for _cid, tid, _x in ocr.calls}) == w_expected  # 每个 worker 一个线程并行
    assert sorted(x for _cid, _tid, x in ocr.calls) == [b["bbox_px"][0] for b in blocks]

    info = engine.describe()
    assert info["parallel_workers"] == 4 and info["workers"] == w_expected
    assert info["threads_per_worker"] == max(1, cores // w_expected)
    assert info["parallel_mode"] == "cpu_workers"
    assert info["worker_pool_loaded"] == w_expected
    assert info["loaded"] is False  # 主 session 未加载（CPU 并行直接用 worker 池）
    assert info["inference_count"] == 8
    assert info["last_elapsed_ms"] is not None

    # 第二次：复用同一批 worker（不新建 engine）
    pool_before = [id(w) for w in engine._pool]
    results2 = engine.recognize_blocks(_png_bytes(), blocks)
    assert [r["text"] for r in results2] == [r["text"] for r in results]
    assert [id(w) for w in engine._pool] == pool_before
    assert engine.describe()["worker_pool_loaded"] == w_expected
    assert engine.describe()["inference_count"] == 16


def test_recognize_blocks_mixed_vertices_and_bbox(fake):
    fake()
    engine = LocalOcrEngine(threads=None, parallel_workers=3)
    w = h = 80
    verts = [8 / w, 8 / h, 20 / w, 8 / h, 20 / w, 24 / h, 8 / w, 24 / h]
    blocks = [{"bbox_px": [40, 40, 60, 60], "padding": 0}, verts]
    results = engine.recognize_blocks(_png_bytes(w, h), blocks)
    assert [r["block_index"] for r in results] == [0, 1]
    assert results[0]["text"] == "x40"
    # vertices 走默认 padding=0.01（≥2px）→ x0=8-2=6
    assert results[1]["text"] == "x6"
    # 块数 < workers → 只用 2 个 worker
    assert engine.describe()["worker_pool_loaded"] == 2


def test_recognize_blocks_single_block_serial_full_budget_no_pool(fake):
    ocr = fake(sleep_s=0)
    engine = LocalOcrEngine(threads=8, parallel_workers=8)
    results = engine.recognize_blocks(_png_bytes(), _blocks(1))
    assert len(results) == 1 and results[0]["block_index"] == 0
    assert len(ocr.calls) == 1
    assert ocr.calls[0][0] == id(engine)  # 主 engine（全预算线程）串行
    info = engine.describe()
    assert info["worker_pool_loaded"] == 0
    assert info["parallel_mode"] == "cpu_workers"  # describe 报「满页」计划（非单块）
    cores = os.cpu_count() or 1
    budget = min(8, cores)
    w = min(8, budget)
    assert info["workers"] == w and info["threads_per_worker"] == max(1, budget // w)


def test_recognize_blocks_filter_ruby_change_propagates_to_pool_without_drop(fake):
    fake()
    engine = LocalOcrEngine(threads=None, parallel_workers=2)
    engine.recognize_blocks(_png_bytes(), _blocks(4))
    workers = list(engine._pool)
    assert len(workers) == 2 and all(w._filter_ruby is True for w in workers)
    assert engine.describe()["worker_pool_loaded"] == 2

    # 只改 filter_ruby：不清 worker 池（也不清 session）
    engine.apply_settings(device="cpu", threads=None, filter_ruby=False, parallel_workers=2)
    assert engine.describe()["worker_pool_loaded"] == 2
    assert [id(w) for w in engine._pool] == [id(w) for w in workers]
    assert all(w._filter_ruby is False for w in workers)

    # 改 parallel_workers → 丢池，下次重建
    engine.apply_settings(device="cpu", threads=None, filter_ruby=False, parallel_workers=4)
    assert engine.describe()["worker_pool_loaded"] == 0
    engine.recognize_blocks(_png_bytes(), _blocks(4))
    assert engine.describe()["worker_pool_loaded"] == 4
    assert all(w._filter_ruby is False for w in engine._pool)

    # 改 threads（预算）→ per-worker 线程数变化 → 丢池
    cores = os.cpu_count() or 1
    engine.apply_settings(device="cpu", threads=8, filter_ruby=False, parallel_workers=4)
    assert engine.describe()["worker_pool_loaded"] == 0
    budget = min(8, cores)
    assert engine.describe()["threads_per_worker"] == max(1, budget // min(4, budget))


def test_recognize_blocks_invalid_block_and_inference_error_do_not_abort(fake):
    ocr = fake(raise_on_x=12, sleep_s=0)  # 第 2 个合法块（x0=12）推理抛错
    engine = LocalOcrEngine(threads=None, parallel_workers=2)
    blocks = [
        {"bbox_px": [4, 4, 10, 14], "padding": 0},
        {"bbox_px": [5, 5, 6, 6]},  # 退化块 → resolve 失败
        {"bbox_px": [12, 4, 18, 14], "padding": 0},
        {"bbox_px": [20, 4, 26, 14], "padding": 0},
    ]
    results = engine.recognize_blocks(_png_bytes(), blocks)
    assert len(results) == 4
    assert [r["block_index"] for r in results] == [0, 1, 2, 3]
    assert results[0]["text"] == "x4"
    assert "error" in results[1] and "OcrInputError" in results[1]["error"]
    assert results[1]["text"] == ""
    assert "error" in results[2] and "boom at x=12" in results[2]["error"]
    assert results[3]["text"] == "x20"
    # 只对 3 个合法块跑推理
    assert len(ocr.calls) == 3


def test_recognize_blocks_empty_returns_empty(fake):
    fake()
    engine = LocalOcrEngine()
    assert engine.recognize_blocks(_png_bytes(), []) == []
    with pytest.raises(Exception):
        engine.recognize_blocks(_png_bytes(), "not-a-block-list")


def test_recognize_blocks_dml_effective_stays_serial(fake):
    ocr = fake(sleep_s=0, effective="dml")
    engine = LocalOcrEngine(device="dml", threads=8, parallel_workers=8)
    engine._effective_device = "dml"  # 让 describe 的预期设备也是 dml（不依赖本机是否有 DML）
    # `_ensure_sessions` 假快照返回 effective=dml
    results = engine.recognize_blocks(_png_bytes(), _blocks(4))
    assert [r["text"] for r in results] == [f"x{4 + i * 8}" for i in range(4)]
    assert {cid for cid, _t, _x in ocr.calls} == {id(engine)}
    assert engine.describe()["worker_pool_loaded"] == 0
    assert engine.describe()["parallel_mode"] == "dml_serial"


def test_recognize_page_routes_blocks_to_parallel_and_none_to_serial(fake):
    ocr = fake(sleep_s=0.01)
    engine = LocalOcrEngine(threads=None, parallel_workers=2)
    results = engine.recognize_page(_png_bytes(), _blocks(2))
    assert [r["block_index"] for r in results] == [0, 1]
    assert [r["text"] for r in results] == ["x4", "x12"]
    assert len({cid for cid, _t, _x in ocr.calls}) == 2  # worker 池（非主 engine）
    assert engine.describe()["worker_pool_loaded"] == 2

    # blocks=None：整页 1 块 → 原串行路径（主 engine）
    ocr.calls.clear()
    whole = engine.recognize_page(_png_bytes())
    assert len(whole) == 1 and whole[0]["block_index"] == 0
    assert len(ocr.calls) == 1 and ocr.calls[0][0] == id(engine)
    assert ocr.calls[0][2] == 0
