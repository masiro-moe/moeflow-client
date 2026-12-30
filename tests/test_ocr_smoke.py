"""task-216 真模型 smoke：**只跑 1 页上的 1 个块**（s01），不压测、不循环。

* 默认只跑 CPU（全核）；模型 / 依赖 / bench 页面缺失 → skip。
* DML 真机 smoke 默认 skip；单独跑：`MOEFLOW_OCR_TEST_DML=1 pytest tests/test_ocr_smoke.py -k dml -s`。
* 实测记录见 `_ebook_import_shots/REPORT-neko-ocr.md`。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from moeflow_client.ocr.engine import get_engine, reset_engine

PAGE = Path(
    os.environ.get(
        "MOEFLOW_OCR_SMOKE_PAGE",
        r"C:\msr\nekoneko-v8-30p-bench\pages\s01_spine003_part0003.jpg",
    )
)
#: s01 目录页第一行：第71話 まひろと自撮りブーム 003（整页像素 bbox）
BLOCK_BOX = [190, 480, 1190, 590]
PAGE_SIZE = (1350, 1920)


@pytest.fixture(autouse=True)
def _fresh_engine():
    reset_engine()
    yield
    reset_engine()


def _ready():
    engine = get_engine()
    info = engine.describe()
    if not info["available"]:
        pytest.skip(f"OCR 模型/依赖不可用: {info.get('reason')}")
    if not PAGE.is_file():
        pytest.skip(f"bench 页面不存在: {PAGE}")
    return engine, PAGE.read_bytes()


def _assert_block_result(result: dict, page_bytes_len: int):
    assert page_bytes_len > 0
    assert "text" in result and isinstance(result["text"], str)
    assert result["line_count"] == len(result["lines"]) >= 1
    assert result["detected_lines"] >= result["line_count"]
    assert result["confidence"] > 0.5
    assert result["vertical"] is False
    assert result["elapsed_ms"] > 0
    assert "timings_ms" in result and result["timings_ms"]["total_ms"] == result["elapsed_ms"]
    # 只识别了给定块：行框都落在（含 padding 的）块 bbox 内
    bx0, by0, bx1, by1 = result["block_bbox"]
    assert 0 <= bx0 < bx1 <= PAGE_SIZE[0] and 0 <= by0 < by1 <= PAGE_SIZE[1]
    for line in result["lines"]:
        assert line["text"].strip()
        assert 0.0 <= line["confidence"] <= 1.0
        assert 0.0 <= line["det_score"] <= 1.0
        assert len(line["box"]) == 4
        for x, y in line["box"]:
            assert bx0 <= x <= bx1 and by0 <= y <= by1
        assert line["bbox"] == [
            min(p[0] for p in line["box"]),
            min(p[1] for p in line["box"]),
            max(p[0] for p in line["box"]),
            max(p[1] for p in line["box"]),
        ]
    # s01 第一行含「第71話 … 003」；真实模型应能认出来（不要求逐字全对）
    assert "71" in result["text"]
    assert "003" in result["text"]


def test_smoke_cpu_one_block_s01():
    engine, data = _ready()
    engine.apply_settings(device="cpu", threads=None)
    before = engine.describe()
    assert before["device"] == "cpu" and before["threads"] == (os.cpu_count() or 1)
    assert before["loaded"] is False  # 惰性：调用前不加载

    result = engine.recognize_block(data, bbox_px=BLOCK_BOX)
    _assert_block_result(result, len(data))
    assert result["effective_device"] == "cpu"

    after = engine.describe()
    assert after["loaded"] is True
    assert after["inference_count"] >= 1
    assert after["load_ms"] is not None and after["load_ms"] > 0
    assert after["session_providers"] == ["CPUExecutionProvider"]
    assert after["effective_device"] == "cpu"
    assert after["threads"] == (os.cpu_count() or 1)
    assert after["wait_policy"] == "none"
    print(
        f"[ocr-cpu] text={result['text']!r} conf={result['confidence']} "
        f"elapsed_ms={result['elapsed_ms']} load_ms={after['load_ms']} "
        f"timings={result['timings_ms']}"
    )


@pytest.mark.skipif(
    os.environ.get("MOEFLOW_OCR_TEST_DML") != "1",
    reason="DML 真机 smoke 需 MOEFLOW_OCR_TEST_DML=1（首次有图编译；一次只跑 1 块）",
)
def test_smoke_dml_one_block_s01():
    engine, data = _ready()
    if "DmlExecutionProvider" not in engine.describe()["providers"]:
        pytest.skip("DmlExecutionProvider 不可用")
    engine.apply_settings(device="dml", threads=None)
    result = engine.recognize_block(data, bbox_px=BLOCK_BOX)
    _assert_block_result(result, len(data))
    after = engine.describe()
    assert result["effective_device"] in {"dml", "cpu"}
    if result["effective_device"] == "cpu":
        # 请求 DML 失败 → 必须回退 CPU 且如实记录原因
        assert after["device"] == "dml"
        assert after["effective_device"] == "cpu"
        assert after["device_fallback_reason"]
    else:
        assert after["effective_device"] == "dml"
        assert "DmlExecutionProvider" in after["session_providers"]
        assert after["device_fallback_reason"] is None
    print(
        f"[ocr-dml] text={result['text']!r} conf={result['confidence']} "
        f"elapsed_ms={result['elapsed_ms']} load_ms={after['load_ms']} "
        f"effective={result['effective_device']} timings={result['timings_ms']}"
    )
