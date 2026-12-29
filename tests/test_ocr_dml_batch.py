"""task-238：DML 批量化单测（不加载真模型）。

覆盖：同宽 rec 分组（不同宽绝不混批）/ batch 上限 / 每样本 T 解码 / det 同尺寸分组 /
DML 路由到 batch / 批处理异常回退旧逐块路径 / 设置开关（dml_batch + env）/ 单块入口。
"""
from __future__ import annotations

import io

import numpy as np
from PIL import Image

from moeflow_client.ocr import postprocess as pp
from moeflow_client.ocr.engine import (
    DML_BATCH_MAX,
    LocalOcrEngine,
    _dml_batch_enabled,
    _dml_batch_max,
    _dml_decode_rec_batch,
    _dml_det_groups,
    _dml_rec_chunks,
    _dml_rec_T,
)


def _png_bytes(w: int = 80, h: int = 80) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _blocks(count: int = 4):
    return [{"bbox_px": [4 + i * 8, 4, 10 + i * 8, 14], "padding": 0} for i in range(count)]


def _fake_result(index: int, x0: int = 4):
    return {
        "block_index": index,
        "text": f"x{x0}",
        "confidence": 0.9,
        "lines": [],
        "elapsed_ms": 1.0,
        "vertical": False,
        "line_count": 0,
        "detected_lines": 0,
        "ruby_dropped": [],
        "ruby_dropped_count": 0,
        "ruby_filter_enabled": True,
        "effective_device": "dml",
        "rec_variant": "default",
        "timings_ms": {"total_ms": 1.0},
    }


# ---------------------------------------------------------------------------
# 纯函数：T / batch 上限 / 同宽分组 / 同尺寸分组 / 每样本 T 解码
# ---------------------------------------------------------------------------
def test_dml_rec_T_matches_measured_widths():
    expected = {320: 40, 321: 40, 333: 42, 340: 42, 384: 48, 512: 64,
                729: 91, 735: 92, 768: 96, 819: 102}
    for w, t in expected.items():
        assert _dml_rec_T(w) == t
    assert _dml_rec_T(1) >= 1


def test_dml_batch_max_bounds_and_byte_limits():
    # 本 workload：w=320 + 18710 classes → 32（<=DML_BATCH_MAX）
    assert _dml_batch_max(320, 18710) == min(DML_BATCH_MAX, 32)
    assert 1 <= _dml_batch_max(4000, 18710) < DML_BATCH_MAX  # 长行按输出字节降 B
    assert _dml_batch_max(8000, 18710) == 1
    assert _dml_batch_max(320, 10 ** 8) == 1  # classes 极大 → 输出字节上限 → 单条


def test_dml_rec_chunks_same_width_only():
    widths = [320, 320, 346, 320, 346, 512, 320, 512]
    chunks = _dml_rec_chunks(widths, 18710)
    assert sorted(i for c in chunks for i in c) == list(range(len(widths)))
    for chunk in chunks:
        ws = {widths[i] for i in chunk}
        assert len(ws) == 1, chunk  # 绝不混宽（padding 会改变输出）
        assert chunk == sorted(chunk)  # 组内保持原顺序
    # 320 有 4 条（<32）→ 1 块；346 2 条 → 1 块；512 2 条 → 1 块
    assert len(chunks) == 3
    assert {widths[c[0]]: len(c) for c in chunks} == {320: 4, 346: 2, 512: 2}


def test_dml_rec_chunks_split_at_limit():
    chunks = _dml_rec_chunks([320] * 40, 18710)
    assert [len(c) for c in chunks] == [32, 8]
    # 输出字节上限把 limit 压到 1（classes 极大）→ 全部单条
    tiny = _dml_rec_chunks([320, 320, 346], 10 ** 8)
    assert all(len(c) == 1 for c in tiny) and len(tiny) == 3
    assert _dml_rec_chunks([], 18710) == []


def test_dml_det_groups_same_size_keeps_order():
    sizes = [(64, 160), (64, 160), (96, 64), (224, 96), (96, 64), (64, 160)]
    groups = _dml_det_groups(sizes)
    assert groups == [[0, 1, 5], [2, 4], [3]]
    assert _dml_det_groups([]) == []


def test_dml_decode_uses_per_sample_T():
    # characters: 0=blank, 1=a, 2=b, 3=c, 4=' '
    chars = ["blank", "a", "b", "c", " "]
    probs = np.zeros((2, 8, len(chars)), dtype=np.float32)
    probs[:, :, 0] = 1.0

    def set_frame(b: int, t: int, k: int):
        probs[b, t, :] = 0.0
        probs[b, t, k] = 1.0

    # 样本 0：有效 T=4 → a,a,blank,b → "ab"；4..7 帧放垃圾 c（若用 T_max=8 会多出 c）
    set_frame(0, 0, 1), set_frame(0, 1, 1), set_frame(0, 2, 0), set_frame(0, 3, 2)
    for t in range(4, 8):
        set_frame(0, t, 3)
    # 样本 1：有效 T=6 → blank,b,blank,c,' ',blank → "bc "；6..7 帧垃圾 a
    set_frame(1, 0, 0), set_frame(1, 1, 2), set_frame(1, 2, 0)
    set_frame(1, 3, 3), set_frame(1, 4, 4), set_frame(1, 5, 0)
    set_frame(1, 6, 1), set_frame(1, 7, 1)

    decoded = _dml_decode_rec_batch(probs, [4, 6], chars)
    assert [d[0] for d in decoded] == ["ab", "bc "]
    # 与逐条自取前 T 帧的 ctc_decode 完全一致
    for k, t in enumerate([4, 6]):
        text, conf = pp.ctc_decode(probs[k, :t], chars)
        assert decoded[k] == (text, conf)
    # 反例：共享 T_max 解码会读入 padding 帧垃圾 → 文本会多出 c / a
    assert pp.ctc_decode(probs[0], chars)[0] != "ab"
    assert pp.ctc_decode(probs[1], chars)[0] != "bc "


# ---------------------------------------------------------------------------
# 路由 / 回退 / 开关
# ---------------------------------------------------------------------------
def _dml_fake(monkeypatch, engine):
    """让 `_ensure_sessions_for` 返回 effective='dml' 的假快照（不加载模型）。"""
    monkeypatch.setattr(
        engine,
        "_ensure_sessions_for",
        lambda variant="default": (object(), object(), [" ", "a"], "x", "x", "dml"),
    )


def test_recognize_blocks_dml_routes_to_batch(monkeypatch):
    engine = LocalOcrEngine(device="dml", threads=8)
    _dml_fake(monkeypatch, engine)
    calls = {"batch": 0, "serial": 0}

    def fake_batch(items, results, language=None):
        calls["batch"] += 1
        for idx, _crop, origin, _crop_ms in items:
            results[idx] = _fake_result(idx, x0=int(origin[0]))

    def fake_serial(items, results, language=None):
        calls["serial"] += 1

    monkeypatch.setattr(engine, "_recognize_items_batched_dml", fake_batch)
    monkeypatch.setattr(engine, "_recognize_items_serial", fake_serial)
    res = engine.recognize_blocks(_png_bytes(), _blocks(3))
    assert calls == {"batch": 1, "serial": 0}
    assert [r["block_index"] for r in res] == [0, 1, 2]
    assert [r["text"] for r in res] == ["x4", "x12", "x20"]


def test_recognize_blocks_dml_batch_failure_falls_back_to_serial(monkeypatch):
    engine = LocalOcrEngine(device="dml", threads=8)
    _dml_fake(monkeypatch, engine)
    calls = {"batch": 0, "serial": 0}

    def bad_batch(items, results, language=None):
        calls["batch"] += 1
        results[items[0][0]] = {"text": "partial-halfbaked"}  # 半成品必须被清掉
        raise RuntimeError("boom batch")

    def fake_serial(items, results, language=None):
        calls["serial"] += 1
        for idx, _crop, origin, _crop_ms in items:
            results[idx] = _fake_result(idx, x0=int(origin[0]))

    monkeypatch.setattr(engine, "_recognize_items_batched_dml", bad_batch)
    monkeypatch.setattr(engine, "_recognize_items_serial", fake_serial)
    res = engine.recognize_blocks(_png_bytes(), _blocks(2))
    assert calls == {"batch": 1, "serial": 1}
    assert [r["text"] for r in res] == ["x4", "x12"]  # 半成品被重置，结果来自旧逐块路径
    assert all(r["block_index"] == i for i, r in enumerate(res))
    assert "回退" in (engine._last_error or "") and "RuntimeError" in engine._last_error


def test_recognize_blocks_dml_batch_disabled_goes_serial(monkeypatch):
    engine = LocalOcrEngine(device="dml", threads=8, dml_batch=False)
    _dml_fake(monkeypatch, engine)
    calls = {"batch": 0, "serial": 0}

    def fake_batch(items, results, language=None):
        calls["batch"] += 1

    def fake_serial(items, results, language=None):
        calls["serial"] += 1
        for idx, _crop, origin, _crop_ms in items:
            results[idx] = _fake_result(idx, x0=int(origin[0]))

    monkeypatch.setattr(engine, "_recognize_items_batched_dml", fake_batch)
    monkeypatch.setattr(engine, "_recognize_items_serial", fake_serial)
    res = engine.recognize_blocks(_png_bytes(), _blocks(2))
    assert calls == {"batch": 0, "serial": 1}
    assert [r["text"] for r in res] == ["x4", "x12"]
    assert engine.describe()["dml_batch"] is False


def test_recognize_block_dml_uses_batch_and_keeps_no_block_index(monkeypatch):
    engine = LocalOcrEngine(device="dml", threads=8)
    _dml_fake(monkeypatch, engine)

    def fake_batch(items, results, language=None):
        results[0] = _fake_result(0, x0=4)

    monkeypatch.setattr(engine, "_recognize_items_batched_dml", fake_batch)
    r = engine.recognize_block(_png_bytes(), bbox_px=[4, 4, 10, 14], padding=0)
    assert r["text"] == "x4"
    assert "block_index" not in r  # recognize_block 旧字段不变
    # recognize_page(blocks=None) 仍带 block_index=0
    rp = engine.recognize_page(_png_bytes())
    assert rp[0]["block_index"] == 0 and rp[0]["text"] == "x4"


def test_dml_batch_setting_default_env_and_describe(monkeypatch):
    monkeypatch.delenv("MOEFLOW_OCR_DML_BATCH", raising=False)
    assert _dml_batch_enabled() is True
    assert LocalOcrEngine(device="cpu").describe()["dml_batch"] is True
    assert LocalOcrEngine(device="cpu", dml_batch=False).describe()["dml_batch"] is False
    monkeypatch.setenv("MOEFLOW_OCR_DML_BATCH", "0")
    assert _dml_batch_enabled() is False
    assert LocalOcrEngine(device="cpu").describe()["dml_batch"] is False
    monkeypatch.setenv("MOEFLOW_OCR_DML_BATCH", "1")
    assert LocalOcrEngine(device="cpu").describe()["dml_batch"] is True
    # 显式参数优先于 env
    assert _dml_batch_enabled(False) is False


def test_recognize_blocks_dml_korean_keeps_old_serial_path(monkeypatch):
    """韩语 rec（非 default 变体）不走 DML 批处理：保持旧逐块路径（task-235 行为不动）。"""
    engine = LocalOcrEngine(device="dml", threads=8)
    _dml_fake(monkeypatch, engine)
    calls = {"batch": 0, "serial": 0}

    def fake_batch(items, results, language=None):
        calls["batch"] += 1

    def fake_serial(items, results, language=None):
        calls["serial"] += 1
        for idx, _crop, origin, _crop_ms in items:
            results[idx] = _fake_result(idx, x0=int(origin[0]))

    monkeypatch.setattr(engine, "_recognize_items_batched_dml", fake_batch)
    monkeypatch.setattr(engine, "_recognize_items_serial", fake_serial)
    res = engine.recognize_blocks(_png_bytes(), _blocks(2), language="ko")
    assert calls == {"batch": 0, "serial": 1}
    assert [r["text"] for r in res] == ["x4", "x12"]
