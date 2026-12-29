"""task-216 本地 OCR：纯后处理 / 行合并 / 裁块 / 设置 / API 单测（不跑真模型）。

真模型 1 块 smoke 在 `test_ocr_smoke.py`（模型/bench 页面缺失自动 skip）。
"""

from __future__ import annotations

import asyncio
import json
import os
import types
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image

from moeflow_client.app import create_app
from moeflow_client.ocr import postprocess as pp
from moeflow_client.ocr import settings as ocr_settings
from moeflow_client.ocr.engine import (
    DEFAULT_PADDING_RATIO,
    LocalOcrEngine,
    OcrInputError,
    OcrUnavailableError,
    reset_engine,
    resolve_block_bbox,
)

API = "/local/v1"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
class Asgi:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
            return await client.request(method, API + path, **kwargs)

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", path, **kwargs)


def close_app(app) -> None:
    app.state.detect_tasks.shutdown(wait=False)
    app.state.automation.shutdown(wait=False)
    try:
        asyncio.run(app.state.proxy_client.aclose())
    except Exception:  # noqa: BLE001
        pass
    app.state.db.close()


def quad(x0: float, y0: float, x1: float, y1: float):
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


@pytest.fixture(autouse=True)
def _fresh_engine():
    """每个用例前后丢弃 OCR 单例（避免设置/临时模型目录串味）。"""
    reset_engine()
    yield
    reset_engine()


# ---------------------------------------------------------------------------
# CTC / resize / rotate crop
# ---------------------------------------------------------------------------
def _one_hot_probs(seq, classes: int, p: float = 0.75):
    """(1, T, C) 概率：每帧 argmax 概率 p，其余均分。"""
    probs = np.full((1, len(seq), classes), (1.0 - p) / (classes - 1), dtype=np.float32)
    for t, k in enumerate(seq):
        probs[0, t, k] = p
    return probs


def test_ctc_decode_greedy_dedupe_and_confidence():
    chars = ["blank", "a", "b", " "]
    # blank, a, a(重复), blank, b, b(重复), blank → "ab"，conf = mean(0.75, 0.75)
    probs = _one_hot_probs([0, 1, 1, 0, 2, 2, 0], len(chars), p=0.75)
    text, conf = pp.ctc_decode(probs, chars)
    assert text == "ab"
    assert conf == pytest.approx(0.75, abs=1e-6)

    # 2D 输入也接受（T, C）
    text2, conf2 = pp.ctc_decode(probs[0], chars)
    assert (text2, conf2) == (text, conf)


def test_ctc_decode_blank_repeat_and_space():
    chars = ["blank", "a", "b", " "]
    # a, blank, a → "aa"（blank 分隔的两个 a 都保留）
    text, conf = pp.ctc_decode(_one_hot_probs([1, 0, 1], len(chars), p=0.9), chars)
    assert text == "aa"
    assert conf == pytest.approx(0.9, abs=1e-6)

    # 空格字符（字典末位）也解码
    text, _ = pp.ctc_decode(_one_hot_probs([1, 3, 2], len(chars), p=0.8), chars)
    assert text == "a b"

    # 全 blank → ("", 0.0)
    empty, conf = pp.ctc_decode(_one_hot_probs([0, 0, 0], len(chars), p=0.95), chars)
    assert (empty, conf) == ("", 0.0)
    assert pp.ctc_decode(np.zeros((0, len(chars)), dtype=np.float32), chars) == ("", 0.0)


def test_resize_norm_rec_shape_values_and_padding():
    # 高 96 / 宽 192 → ratio 2 → resized_w = ceil(48*2) = 96
    img = np.full((96, 192, 3), 255, dtype=np.uint8)
    out = pp.resize_norm_rec(img, 48, 320)
    assert out.shape == (3, 48, 320)
    assert out.dtype == np.float32
    # 白 → (255/255 - 0.5)/0.5 = 1.0；右侧 padding 为 0
    assert np.allclose(out[:, :, :96], 1.0, atol=1e-5)
    assert np.all(out[:, :, 96:] == 0.0)

    # 通道顺序保持 BGR：B=255 → 第 0 通道 +1，G/R=0 → -1
    bgr = np.zeros((48, 48, 3), dtype=np.uint8)
    bgr[:, :, 0] = 255
    out2 = pp.resize_norm_rec(bgr, 48, 320)
    assert out2[0, 0, 0] == pytest.approx(1.0, abs=1e-5)
    assert out2[1, 0, 0] == pytest.approx(-1.0, abs=1e-5)
    assert out2[2, 0, 0] == pytest.approx(-1.0, abs=1e-5)
    # 宽图被限宽 320，不会越界
    wide = np.full((40, 1000, 3), 128, dtype=np.uint8)
    out3 = pp.resize_norm_rec(wide, 48, 320)
    assert out3.shape == (3, 48, 320)
    assert np.all(out3[:, :, -1] != 0.0)


def test_get_rotate_crop_image_rotates_tall_line_and_keeps_wide_line():
    img = np.zeros((120, 200, 3), dtype=np.uint8)
    # 竖排行：w=20, h=60 → 裁正后 60x20，再 rot90 → 20x60（宽>高，供 rec 读）
    tall = np.array([[10, 10], [30, 10], [30, 70], [10, 70]], dtype=np.float32)
    out = pp.get_rotate_crop_image(img, tall)
    assert out.shape == (20, 60, 3)

    # 横排行：w=60, h=20 → 不旋转，保持 (20, 60, 3)
    wide = np.array([[10, 10], [70, 10], [70, 30], [10, 30]], dtype=np.float32)
    out2 = pp.get_rotate_crop_image(img, wide)
    assert out2.shape == (20, 60, 3)


# ---------------------------------------------------------------------------
# 块裁图坐标（crop by vertices）
# ---------------------------------------------------------------------------
def test_resolve_block_bbox_vertices_and_pixels():
    W, H = 1000, 2000
    verts = [0.1, 0.2, 0.5, 0.2, 0.5, 0.6, 0.1, 0.6]
    assert resolve_block_bbox(W, H, verts, padding=0) == [100, 400, 500, 1200]
    # padding = 1% × 长边 800 = 8px
    assert resolve_block_bbox(W, H, verts, padding=0.01) == [92, 392, 508, 1208]
    assert resolve_block_bbox(W, H, verts, padding=DEFAULT_PADDING_RATIO) == [92, 392, 508, 1208]
    # 4 对 [x,y]（归一化）= 同 8 浮点
    pairs = [[0.1, 0.2], [0.5, 0.2], [0.5, 0.6], [0.1, 0.6]]
    assert resolve_block_bbox(W, H, pairs, padding=0) == [100, 400, 500, 1200]
    # 4 个数字 = 整页像素 bbox
    assert resolve_block_bbox(W, H, [10, 20, 110, 220], padding=0) == [10, 20, 110, 220]
    assert resolve_block_bbox(W, H, bbox_px=[10, 20, 110, 220], padding=0) == [10, 20, 110, 220]
    # 任意角点顺序 / 反向 bbox 均取 min/max
    shuffled = [0.5, 0.6, 0.1, 0.2, 0.5, 0.2, 0.1, 0.6]
    assert resolve_block_bbox(W, H, shuffled, padding=0) == [100, 400, 500, 1200]
    assert resolve_block_bbox(W, H, bbox_px=[110, 220, 10, 20], padding=0) == [10, 20, 110, 220]


def test_resolve_block_bbox_padding_clamped_to_page():
    assert resolve_block_bbox(100, 100, bbox_px=[0, 0, 10, 10], padding=0.5) == [0, 0, 15, 15]
    assert resolve_block_bbox(100, 100, bbox_px=[90, 90, 100, 100], padding=0.5) == [85, 85, 100, 100]
    assert resolve_block_bbox(100, 100, bbox_px=[-20, -20, 50, 50], padding=0) == [0, 0, 50, 50]


def test_resolve_block_bbox_rejects_bad_input():
    W, H = 1000, 2000
    with pytest.raises(OcrInputError):
        resolve_block_bbox(W, H, None)
    # 8 个 float 必须是归一化坐标（给像素值 → 明确报错）
    with pytest.raises(OcrInputError):
        resolve_block_bbox(W, H, [100, 200, 500, 200, 500, 600, 100, 600])
    # 4 个数字按像素解释；全在 0~1 的“归一化 bbox”被拒绝并提示
    with pytest.raises(OcrInputError):
        resolve_block_bbox(W, H, [0.1, 0.2, 0.5, 0.6])
    # 退化 / 过小
    with pytest.raises(OcrInputError):
        resolve_block_bbox(W, H, [0.1, 0.2, 0.1, 0.2, 0.1, 0.2, 0.1, 0.2], padding=0)
    with pytest.raises(OcrInputError):
        resolve_block_bbox(W, H, bbox_px=[10, 10, 11, 11], padding=0)
    with pytest.raises(OcrInputError):
        resolve_block_bbox(W, H, bbox_px=[10, 10, 110])  # 3 个数
    with pytest.raises(OcrInputError):
        resolve_block_bbox(W, H, [float("nan"), 0, 1, 0, 1, 1, 0, 1])


# ---------------------------------------------------------------------------
# 行排序 / 合并
# ---------------------------------------------------------------------------
def test_merge_horizontal_rows_top_to_bottom():
    lines = [
        {"text": "第二行", "box": quad(10, 100, 200, 130)},
        {"text": "第一行", "box": quad(10, 10, 200, 40)},
    ]
    text, ordered, vertical = pp.merge_lines(lines)
    assert vertical is False
    assert [l["text"] for l in ordered] == ["第一行", "第二行"]
    assert text == "第一行\n第二行"


def test_merge_horizontal_same_row_gap_rule():
    # 同一行、间隙 65 > 0.8×行高(39) → 补空格；间隙 5 → 直接拼接
    lines = [
        {"text": "まひろと子ギャル軍団", "box": quad(452, 1607, 802, 1646)},
        {"text": "おまけ……", "box": quad(217, 1608, 387, 1647)},
        {"text": "161", "box": quad(1123, 1613, 1191, 1643)},
    ]
    text, ordered, vertical = pp.merge_lines(lines)
    assert vertical is False
    assert [l["text"] for l in ordered] == ["おまけ……", "まひろと子ギャル軍団", "161"]
    assert text == "おまけ…… まひろと子ギャル軍団 161"

    lines2 = [
        {"text": "第71話", "box": quad(0, 0, 100, 30)},
        {"text": "まひろ", "box": quad(105, 0, 200, 30)},
    ]
    text2, _, _ = pp.merge_lines(lines2)
    assert text2 == "第71話まひろ"  # gap 5 ≤ 24 → 无空格（CJK 行被切段）


def test_merge_vertical_columns_right_to_left_and_top_to_bottom():
    # 右列被 det 切成两段（こん / にちは）→ 同列直接拼接；列间 \n；顺序：右 → 左
    lines = [
        {"text": "世界", "box": quad(120, 10, 160, 200)},
        {"text": "こん", "box": quad(200, 10, 240, 90)},
        {"text": "にちは", "box": quad(200, 100, 240, 200)},
        {"text": "テスト", "box": quad(30, 10, 70, 200)},
    ]
    text, ordered, vertical = pp.merge_lines(lines)
    assert vertical is True
    assert [l["text"] for l in ordered] == ["こん", "にちは", "世界", "テスト"]
    assert text == "こんにちは\n世界\nテスト"

    # 列内の上下が入力で逆でも、上 → 下に並ぶ
    lines_rev = [
        {"text": "下", "box": quad(200, 110, 240, 200)},
        {"text": "上", "box": quad(200, 10, 240, 90)},
    ]
    text2, ordered2, vertical2 = pp.merge_lines(lines_rev)
    assert vertical2 is True
    assert [l["text"] for l in ordered2] == ["上", "下"]
    assert text2 == "上下"


def test_merge_vertical_square_characters_heuristic():
    # 单字框近方形（高宽比 ≈1）→ 由中心铺开方向判断：竖向排列 → 竖排
    lines = [
        {"text": "い", "box": quad(100, 50, 125, 75)},
        {"text": "あ", "box": quad(100, 10, 125, 35)},
        {"text": "う", "box": quad(100, 90, 125, 115)},
    ]
    text, ordered, vertical = pp.merge_lines(lines)
    assert vertical is True
    assert [l["text"] for l in ordered] == ["あ", "い", "う"]
    assert text == "あいう"

    # 横向排列的方框 → 横排
    lines_h = [
        {"text": "い", "box": quad(50, 10, 75, 35)},
        {"text": "あ", "box": quad(10, 10, 35, 35)},
        {"text": "う", "box": quad(90, 10, 115, 35)},
    ]
    text_h, ordered_h, vertical_h = pp.merge_lines(lines_h)
    assert vertical_h is False
    assert text_h == "あいう"
    assert [l["text"] for l in ordered_h] == ["あ", "い", "う"]


def test_merge_filters_empty_lines():
    lines = [
        {"text": "第一行", "box": quad(10, 10, 200, 40)},
        {"text": "   ", "box": quad(10, 60, 200, 90)},
        {"text": "第二行", "box": quad(10, 110, 200, 140)},
    ]
    text, ordered, _vertical = pp.merge_lines(lines)
    assert text == "第一行\n第二行"
    assert [l["text"] for l in ordered] == ["第一行", "第二行"]
    assert pp.merge_lines([{"text": "", "box": quad(0, 0, 10, 10)}]) == ("", [], False)
    assert pp.merge_lines([]) == ("", [], False)


def test_merge_exposes_rect_helpers_consistent():
    # 纯函数 _line_rect 接受 box 四角 / bbox / 扁平 8 浮点
    from moeflow_client.ocr.postprocess import _line_rect

    r1 = _line_rect({"box": quad(10, 20, 110, 60)})
    r2 = _line_rect({"bbox": [10, 20, 110, 60]})
    r3 = _line_rect({"box": [10, 20, 110, 20, 110, 60, 10, 60]})
    for r in (r1, r2, r3):
        assert (r["x0"], r["y0"], r["x1"], r["y1"], r["w"], r["h"]) == (10, 20, 110, 60, 100, 40)
    assert r1["cx"] == 60 and r1["cy"] == 40


# ---------------------------------------------------------------------------
# 设置（settings.py）
# ---------------------------------------------------------------------------
def test_settings_defaults_and_validate_update():
    assert ocr_settings.DEFAULT_SETTINGS == {
        "device": "hybrid",
        "hybrid_ratio": 3.5,
        "cpu_threads": None,
        "parallel_workers": None,
        "cpu_reserved_p_cores": 0,
        "allow_e_cores": False,
        "ratio_source": "default",
        "npu_weight": 2.0,
        "npu_enabled": True,
        "filter_ruby": True,
    }
    # task-290：新增单 NPU 设备（OpenVINO/QNN NPU EP，device_type=NPU；不在 UI_DEVICE_IDS）
    assert ocr_settings.DEVICE_IDS == ("hybrid", "dml", "cpu", "auto", "npu")
    assert ocr_settings.HYBRID_RATIO_RANGE == {
        "min": 1.0, "max": 20.0, "step": 0.5, "default": 3.5,
    }
    cores = 24
    dml = ["DmlExecutionProvider", "CPUExecutionProvider"]
    cpu_only = ["CPUExecutionProvider"]
    current = dict(ocr_settings.DEFAULT_SETTINGS)

    merged = ocr_settings.validate_update({"cpu_threads": 8}, current, providers=dml, cpu_count=cores)
    assert merged == {**current, "cpu_threads": 8}
    merged = ocr_settings.validate_update({"device": "dml", "cpu_threads": None}, current, providers=dml, cpu_count=cores)
    assert merged == {**current, "device": "dml"}
    # task-240：旧 auto 兼容映射 → hybrid
    merged = ocr_settings.validate_update(
        {"device": "auto"},
        {**current, "cpu_threads": 4, "parallel_workers": 4},
        providers=dml, cpu_count=cores,
    )
    assert merged == {**current, "device": "hybrid", "cpu_threads": 4, "parallel_workers": 4}
    assert ocr_settings.validate_update({}, current, providers=dml, cpu_count=cores) == current
    # filter_ruby 默认开、可关、支持部分字段
    assert ocr_settings.validate_update({"filter_ruby": False}, current, providers=dml, cpu_count=cores) == {**current, "filter_ruby": False}
    assert ocr_settings.validate_update({"cpu_threads": 8}, {"device": "cpu", "cpu_threads": None, "filter_ruby": False}, providers=dml, cpu_count=cores)["filter_ruby"] is False
    # parallel_workers（null=auto；1..cpu_count）
    assert ocr_settings.validate_update({"parallel_workers": 8}, current, providers=dml, cpu_count=cores)["parallel_workers"] == 8
    assert ocr_settings.validate_update({"parallel_workers": None}, {"device": "cpu", "cpu_threads": 2, "parallel_workers": 4}, providers=dml, cpu_count=cores)["parallel_workers"] is None
    assert ocr_settings.validate_update({"parallel_workers": 24}, current, providers=dml, cpu_count=cores)["parallel_workers"] == 24
    # task-244：hybrid_ratio 1–20，步长 0.5（int/float 都可，存 float）
    for value, expected in ((1, 1.0), (1.5, 1.5), (2, 2.0), (2.5, 2.5), (3.5, 3.5), (4, 4.0), (7.5, 7.5), (10, 10.0), (20, 20.0)):
        assert ocr_settings.validate_update({"hybrid_ratio": value}, current, providers=dml, cpu_count=cores)["hybrid_ratio"] == expected
    # 非法 device / 线程 / ratio（bool 也是非法）
    for payload in (
        {"device": "directml"},
        {"device": "gpu"},
        {"device": None},
        {"cpu_threads": 0},
        {"cpu_threads": -1},
        {"cpu_threads": 25},
        {"cpu_threads": True},
        {"cpu_threads": "4"},
        {"cpu_threads": 4.0},
        {"filter_ruby": "false"},
        {"filter_ruby": 1},
        {"filter_ruby": 0},
        {"filter_ruby": None},
        {"parallel_workers": 0},
        {"parallel_workers": -1},
        {"parallel_workers": 25},
        {"parallel_workers": True},
        {"parallel_workers": "4"},
        {"parallel_workers": 4.0},
        {"hybrid_ratio": 0.5},
        {"hybrid_ratio": 0.9},
        {"hybrid_ratio": 20.5},
        {"hybrid_ratio": 2.3},
        {"hybrid_ratio": 3.75},
        {"hybrid_ratio": "3.5"},
        {"hybrid_ratio": True},
        {"hybrid_ratio": None},
        {"hybrid_ratio": float("nan")},
        {"hybrid_ratio": float("inf")},
    ):
        with pytest.raises(ocr_settings.OcrSettingsError) as ei:
            ocr_settings.validate_update(payload, current, providers=dml, cpu_count=cores)
        assert ei.value.code == "OCR_SETTINGS_INVALID", payload

    # 无 DmlExecutionProvider → dml 422 OCR_DEVICE_UNAVAILABLE；hybrid 仍可（回退 CPU）；auto → hybrid
    with pytest.raises(ocr_settings.OcrSettingsError) as ei:
        ocr_settings.validate_update({"device": "dml"}, current, providers=cpu_only, cpu_count=cores)
    assert ei.value.code == "OCR_DEVICE_UNAVAILABLE"
    assert ocr_settings.validate_update({"device": "hybrid"}, current, providers=cpu_only, cpu_count=cores)["device"] == "hybrid"
    assert ocr_settings.validate_update({"device": "auto"}, current, providers=cpu_only, cpu_count=cores)["device"] == "hybrid"
    with pytest.raises(ocr_settings.OcrSettingsError) as ei:
        ocr_settings.validate_update(["not", "dict"], current, providers=dml, cpu_count=cores)
    assert ei.value.code == "OCR_SETTINGS_INVALID"


def test_settings_threads_and_device_helpers():
    assert ocr_settings.resolve_threads(None, 24) == 24  # 自动全核
    assert ocr_settings.resolve_threads(8, 24) == 8
    assert ocr_settings.resolve_threads(999, 24) == 24
    assert ocr_settings.resolve_threads(0, 24) == 1
    dml = ["DmlExecutionProvider", "CPUExecutionProvider"]
    cpu_only = ["CPUExecutionProvider"]
    assert ocr_settings.effective_device_for("cpu", dml) == "cpu"
    assert ocr_settings.effective_device_for("dml", dml) == "dml"
    assert ocr_settings.effective_device_for("dml", cpu_only) == "cpu"
    assert ocr_settings.effective_device_for("auto", dml) == "hybrid"
    assert ocr_settings.effective_device_for("auto", cpu_only) == "cpu"
    assert ocr_settings.effective_device_for("hybrid", dml) == "hybrid"
    assert ocr_settings.effective_device_for("hybrid", cpu_only) == "cpu"
    assert ocr_settings.provider_chain_for("cpu", dml) == ["CPUExecutionProvider"]
    assert ocr_settings.provider_chain_for("dml", dml) == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert ocr_settings.provider_chain_for("dml", cpu_only) == ["CPUExecutionProvider"]
    assert ocr_settings.provider_chain_for("auto", dml) == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert ocr_settings.provider_chain_for("hybrid", dml) == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert ocr_settings.provider_chain_for("hybrid", cpu_only) == ["CPUExecutionProvider"]
    assert ocr_settings.effective_device_from_session_providers(dml) == "dml"
    assert ocr_settings.effective_device_from_session_providers(cpu_only) == "cpu"

    # task-228：worker 计划（纯函数；用显式 topology 保证跨机确定性）
    hybrid_topo = {
        "hybrid": True,
        "p_cores": 8,
        "e_cores": 8,
        "physical_cores": 16,
        "logical_cores": 24,
        "smt": True,
        "p_physical_cpus": list(range(0, 16, 2)),  # 0,2,…,14（每 P 核 1 逻辑）
        "e_physical_cpus": list(range(16, 24)),
        "physical_cpus": list(range(0, 16, 2)) + list(range(16, 24)),
    }
    flat_topo = {
        "hybrid": False,
        "p_cores": 8,
        "e_cores": 0,
        "physical_cores": 8,
        "logical_cores": 16,
        "smt": True,
        "p_physical_cpus": [0, 2, 4, 6, 8, 10, 12, 14],
        "e_physical_cpus": [],
        "physical_cpus": [0, 2, 4, 6, 8, 10, 12, 14],
    }
    assert ocr_settings.auto_parallel_workers(None, 24, hybrid_topo) == 8  # P 核数
    assert ocr_settings.auto_parallel_workers(None, 16, flat_topo) == 8  # 非混合 → 物理核数
    assert ocr_settings.auto_parallel_workers(None, 8, hybrid_topo) == 8  # 受预算约束
    assert ocr_settings.auto_parallel_workers(4, 24, hybrid_topo) == 4
    plan = ocr_settings.resolve_worker_plan(
        cpu_threads=None, parallel_workers=None, n_blocks=63, cores=24, topology=hybrid_topo
    )
    assert plan["mode"] == "cpu_workers"
    assert plan["workers"] == 8 and plan["threads_per_worker"] == 1 and plan["effective_threads"] == 8
    assert plan["pin_cpus"] == list(range(0, 16, 2))  # auto：pin 到每 P 核 1 个逻辑 CPU
    plan = ocr_settings.resolve_worker_plan(
        cpu_threads=None, parallel_workers=None, n_blocks=63, cores=16, topology=flat_topo
    )
    assert plan["workers"] == 8 and plan["threads_per_worker"] == 1
    assert plan["pin_cpus"] == [0, 2, 4, 6, 8, 10, 12, 14]
    plan = ocr_settings.resolve_worker_plan(
        cpu_threads=None, parallel_workers=8, n_blocks=63, cores=24, topology=hybrid_topo
    )
    assert plan["workers"] == 8 and plan["threads_per_worker"] == 3 and plan["effective_threads"] == 24
    assert plan["pin_cpus"] is None  # 显式 workers：不 pin（预算/workers 线程）
    plan = ocr_settings.resolve_worker_plan(
        cpu_threads=None, parallel_workers=1, n_blocks=63, cores=24, topology=hybrid_topo
    )
    assert plan["workers"] == 1 and plan["threads_per_worker"] == 24
    plan = ocr_settings.resolve_worker_plan(
        cpu_threads=None, parallel_workers=None, n_blocks=2, cores=24, topology=hybrid_topo
    )
    assert plan["mode"] == "cpu_workers" and plan["workers"] == 2 and plan["threads_per_worker"] == 1
    assert plan["pin_cpus"] == [0, 2]
    plan = ocr_settings.resolve_worker_plan(
        cpu_threads=None, parallel_workers=None, n_blocks=1, cores=24, topology=hybrid_topo
    )
    assert plan["mode"] == "single" and plan["workers"] == 1 and plan["threads_per_worker"] == 24
    assert plan["pin_cpus"] is None
    plan = ocr_settings.resolve_worker_plan(
        cpu_threads=None, parallel_workers=None, n_blocks=63, cores=24, effective_device="dml",
        topology=hybrid_topo,
    )
    assert plan["mode"] == "dml_serial" and plan["workers"] == 1 and plan["threads_per_worker"] == 24
    plan = ocr_settings.resolve_worker_plan(
        cpu_threads=8, parallel_workers=None, n_blocks=63, cores=24, topology=hybrid_topo
    )
    assert plan["workers"] == 8 and plan["threads_per_worker"] == 1
    # 无拓扑（非 Windows）：退回 min(预算, 16) 个 worker × 1 线程（不 pin）
    plan = ocr_settings.resolve_worker_plan(
        cpu_threads=None, parallel_workers=None, n_blocks=63, cores=24, topology={}
    )
    assert plan["workers"] == 16 and plan["threads_per_worker"] == 1 and plan["pin_cpus"] is None

    opts = ocr_settings.device_options(dml)
    assert [o["id"] for o in opts] == ["hybrid", "dml", "cpu"]  # task-240 顺序
    assert all(o["available"] for o in opts)
    assert opts[0]["description"] and "hybrid_ratio" in opts[0]["description"]
    opts_cpu = ocr_settings.device_options(cpu_only)
    by_id = {o["id"]: o for o in opts_cpu}
    assert by_id["cpu"]["available"] is True
    assert by_id["dml"]["available"] is False and by_id["dml"]["reason"]
    assert by_id["hybrid"]["available"] is True and "回退" in by_id["hybrid"]["description"]


def test_settings_store_roundtrip_corrupt_and_clamp(tmp_path: Path):
    data = tmp_path / "ws"
    store = ocr_settings.OcrSettingsStore(data)
    base = {
        "device": "hybrid",
        "hybrid_ratio": 3.5,
        "cpu_threads": None,
        "parallel_workers": None,
        "cpu_reserved_p_cores": 0,
        "allow_e_cores": False,
        "ratio_source": "default",
        "npu_weight": 2.0,
        "npu_enabled": True,
        "filter_ruby": True,
    }
    assert store.get() == base
    store.set({"device": "cpu", "cpu_threads": 6})
    raw = json.loads((data / "ocr_settings.json").read_text(encoding="utf-8"))
    assert raw == {
        "version": 1,
        "device": "cpu",
        "hybrid_ratio": 3.5,
        "cpu_threads": 6,
        "parallel_workers": None,
        "cpu_reserved_p_cores": 0,
        "allow_e_cores": False,
        "ratio_source": "default",
        "npu_weight": 2.0,
        "npu_enabled": True,
        "filter_ruby": True,
    }
    assert ocr_settings.OcrSettingsStore(data).get() == {
        "device": "cpu",
        "hybrid_ratio": 3.5,
        "cpu_threads": 6,
        "parallel_workers": None,
        "cpu_reserved_p_cores": 0,
        "allow_e_cores": False,
        "ratio_source": "default",
        "npu_weight": 2.0,
        "npu_enabled": True,
        "filter_ruby": True,
    }
    # task-240：hybrid_ratio 持久化
    store.set({"device": "hybrid", "hybrid_ratio": 5.0, "cpu_threads": 6, "parallel_workers": 4, "filter_ruby": True})
    got = ocr_settings.OcrSettingsStore(data).get()
    assert got["device"] == "hybrid" and got["hybrid_ratio"] == 5.0 and got["parallel_workers"] == 4
    assert json.loads((data / "ocr_settings.json").read_text(encoding="utf-8"))["hybrid_ratio"] == 5.0
    store.set({"device": "hybrid", "hybrid_ratio": 3.5, "cpu_threads": 6, "filter_ruby": False})
    assert json.loads((data / "ocr_settings.json").read_text(encoding="utf-8"))["filter_ruby"] is False

    # 坏 JSON → 备份 .corrupt + 回退默认
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / "ocr_settings.json").write_text("{not json", encoding="utf-8")
    bad = ocr_settings.OcrSettingsStore(bad_dir)
    assert bad.get() == base
    assert (bad_dir / "ocr_settings.json.corrupt").is_file()
    assert bad.recovered_from_corrupt

    # 非法字段宽松夹回：device 非法→默认 hybrid；旧 auto→hybrid；线程越界→null
    clamp_dir = tmp_path / "clamp"
    clamp_dir.mkdir()
    (clamp_dir / "ocr_settings.json").write_text(
        json.dumps({"version": 1, "device": "directml", "cpu_threads": 0}), encoding="utf-8"
    )
    assert ocr_settings.OcrSettingsStore(clamp_dir).get() == base
    (clamp_dir / "ocr_settings.json").write_text(
        json.dumps({"version": 1, "device": "auto", "hybrid_ratio": 5}), encoding="utf-8"
    )
    old_auto = ocr_settings.OcrSettingsStore(clamp_dir).get()
    assert old_auto["device"] == "hybrid" and old_auto["hybrid_ratio"] == 5.0
    (clamp_dir / "ocr_settings.json").write_text(
        json.dumps({"version": 1, "device": "dml", "cpu_threads": 99999}), encoding="utf-8"
    )
    assert ocr_settings.OcrSettingsStore(clamp_dir).get() == {
        "device": "dml", "hybrid_ratio": 3.5, "cpu_threads": None,
        "parallel_workers": None, "cpu_reserved_p_cores": 0, "allow_e_cores": False, "ratio_source": "default", "npu_weight": 2.0, "npu_enabled": True, "filter_ruby": True,
    }
    # hybrid_ratio 越界/非法 → 3.5；合法值（0.5 步长）保留
    for bad_value in (0.5, 0.9, 20.5, 2.3, "5", None, True):
        (clamp_dir / "ocr_settings.json").write_text(
            json.dumps({"version": 1, "device": "hybrid", "hybrid_ratio": bad_value}),
            encoding="utf-8",
        )
        assert ocr_settings.OcrSettingsStore(clamp_dir).get()["hybrid_ratio"] == 3.5, bad_value
    (clamp_dir / "ocr_settings.json").write_text(
        json.dumps({"version": 1, "device": "hybrid", "hybrid_ratio": 7.5}), encoding="utf-8"
    )
    assert ocr_settings.OcrSettingsStore(clamp_dir).get()["hybrid_ratio"] == 7.5
    for good_value in (1.0, 20.0):
        (clamp_dir / "ocr_settings.json").write_text(
            json.dumps({"version": 1, "device": "hybrid", "hybrid_ratio": good_value}),
            encoding="utf-8",
        )
    assert ocr_settings.OcrSettingsStore(clamp_dir).get()["hybrid_ratio"] == good_value
    # task-280：cpu_reserved_p_cores 越界/非法 → 夹回 0..P核数（无拓扑 → 0）；allow_e_cores 非布尔 → false
    (clamp_dir / "ocr_settings.json").write_text(
        json.dumps({"version": 1, "device": "hybrid", "cpu_reserved_p_cores": 99, "allow_e_cores": True}),
        encoding="utf-8",
    )
    _topo_p = len(ocr_settings.cpu_topology().get("p_physical_cpus") or []) if ocr_settings.cpu_topology() else 0
    _topo_e = len(ocr_settings.cpu_topology().get("e_physical_cpus") or []) if ocr_settings.cpu_topology() else 0
    _clamped = ocr_settings.OcrSettingsStore(clamp_dir).get()
    # 2026-12-26：范围 0..N（N = P+E 物理核）
    assert _clamped["cpu_reserved_p_cores"] == _topo_p + _topo_e
    assert _clamped["allow_e_cores"] is True
    (clamp_dir / "ocr_settings.json").write_text(
        json.dumps({"version": 1, "device": "hybrid", "cpu_reserved_p_cores": -3, "allow_e_cores": "yes"}),
        encoding="utf-8",
    )
    _clamped = ocr_settings.OcrSettingsStore(clamp_dir).get()
    assert _clamped["cpu_reserved_p_cores"] == 0
    assert _clamped["allow_e_cores"] is False
    # parallel_workers 越界/非法 → 回退 null（auto）；合法值保留
    (clamp_dir / "ocr_settings.json").write_text(
        json.dumps({"version": 1, "device": "cpu", "parallel_workers": 99999}), encoding="utf-8"
    )
    assert ocr_settings.OcrSettingsStore(clamp_dir).get()["parallel_workers"] is None
    (clamp_dir / "ocr_settings.json").write_text(
        json.dumps({"version": 1, "device": "cpu", "parallel_workers": 8}), encoding="utf-8"
    )
    assert ocr_settings.OcrSettingsStore(clamp_dir).get()["parallel_workers"] == 8


# ---------------------------------------------------------------------------
# 引擎：惰性 / 缺模型 / 缺依赖
# ---------------------------------------------------------------------------
def _png_bytes(w: int = 64, h: int = 64) -> bytes:
    import io

    buf = io.BytesIO()
    Image.new("RGB", (w, h), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def test_engine_missing_model_is_unavailable_lazy_and_raises(tmp_path: Path):
    engine = LocalOcrEngine(model_dir=tmp_path / "no-such-model")
    info = engine.describe()
    assert info["available"] is False
    assert info["model_present"] is False
    assert info["loaded"] is False
    assert "missing" in info["reason"] or "缺失" in info["reason"]
    assert info["model_dir"] == str(tmp_path / "no-such-model")
    assert info["device"] == "cpu" and info["effective_device"] == "cpu"
    assert info["threads"] == (os.cpu_count() or 1)  # 默认 CPU 全核
    assert info["wait_policy"] == "none"

    with pytest.raises(OcrUnavailableError) as ei:
        engine.recognize_block(_png_bytes(), bbox_px=[8, 8, 56, 56])
    assert "missing" in str(ei.value).lower() or "缺失" in str(ei.value)
    assert ei.value.reason
    after = engine.describe()
    assert after["loaded"] is False  # 没有偷偷建会话


def test_engine_apply_settings_threads_and_no_reload_when_unchanged(tmp_path: Path):
    engine = LocalOcrEngine(model_dir=tmp_path / "no-such-model")
    cores = os.cpu_count() or 1
    engine.apply_settings(device="cpu", threads=6)
    info = engine.describe()
    assert info["threads"] == min(6, cores)
    assert info["requested_threads"] == min(6, cores)
    assert info["device"] == "cpu"
    assert info["filter_ruby"] is True  # task-225：默认开
    # task-228：workers 计划（cpu_threads=总线程预算；parallel_workers=null→auto）
    budget6 = min(6, cores)
    assert info["parallel_workers"] is None
    assert info["auto_workers"] == ocr_settings.auto_parallel_workers(6, cores)
    assert info["workers"] == info["auto_workers"] <= budget6
    assert info["threads_per_worker"] == 1  # auto：每 worker 1 线程
    assert info["effective_threads"] == info["workers"] * info["threads_per_worker"]
    assert info["parallel_mode"] == "cpu_workers"
    engine.apply_settings(device="cpu", threads=6, parallel_workers=4)
    info = engine.describe()
    assert info["parallel_workers"] == 4 and info["workers"] == min(4, budget6)
    assert info["threads_per_worker"] == max(1, budget6 // min(4, budget6))
    engine.apply_settings(device="cpu", threads=6, parallel_workers=1)
    info = engine.describe()
    assert info["parallel_workers"] == 1 and info["workers"] == 1
    assert info["threads_per_worker"] == budget6
    engine.apply_settings(device="cpu", threads=6)  # 缺省回到 auto
    assert engine.describe()["parallel_workers"] is None
    # filter_ruby 单独变更：只改后处理开关（不重置线程/设备）
    engine.apply_settings(device="cpu", threads=6, filter_ruby=False)
    info = engine.describe()
    assert info["filter_ruby"] is False
    assert info["threads"] == min(6, cores)
    assert info["requested_threads"] == min(6, cores)
    engine.apply_settings(device="cpu", threads=None)
    info = engine.describe()
    assert info["threads"] == cores
    assert info["requested_threads"] is None
    assert info["workers"] == ocr_settings.auto_parallel_workers(None, cores)
    assert info["threads_per_worker"] == 1  # auto：每 worker 1 线程
    if info.get("cpu_topology") and info["cpu_topology"].get("hybrid"):
        assert info["workers"] == info["cpu_topology"]["p_cores"]
        assert info["pin_cpus"] and len(info["pin_cpus"]) == info["workers"]
    else:
        assert info["pin_cpus"] is None
    # 非法 device 在引擎层归一为 cpu（API 层已拦截）
    engine.apply_settings(device="bogus", threads=None)
    assert engine.describe()["device"] == "cpu"
    # task-240：auto → hybrid（无 DML 时预期 cpu；有 DML 时 hybrid；未加载 → 预期值）
    engine.apply_settings(device="auto", threads=None)
    has_dml = "DmlExecutionProvider" in ocr_settings.available_providers()
    info_auto = engine.describe()
    assert info_auto["device"] == "hybrid"
    assert info_auto["effective_device"] == ("hybrid" if has_dml else "cpu")


class _FakeSession:
    """只用于验证「DML 初始化失败 → 回退 CPU」的状态机，不跑推理。"""

    def __init__(self, providers, out_classes: int):
        self._providers = list(providers)
        self._out_classes = out_classes

    def get_providers(self):
        return list(self._providers)

    def get_inputs(self):
        return [types.SimpleNamespace(name="x")]

    def get_outputs(self):
        return [types.SimpleNamespace(shape=[None, None, self._out_classes])]

    def run(self, *args, **kwargs):  # pragma: no cover - 本用例不调用
        raise AssertionError("fake session run() should not be called")


def test_engine_dml_init_failure_falls_back_to_cpu_and_records_reason(monkeypatch):
    engine = LocalOcrEngine()
    info0 = engine.describe()
    if not info0["model_present"]:
        pytest.skip("模型文件不存在，跳过回退状态机测试")
    characters = engine._load_characters()
    calls: list[str] = []

    def fake_create_session(ort, path, device, threads):
        calls.append(device)
        if device == "dml":
            raise RuntimeError("fake DirectML init failure")
        return _FakeSession(["CPUExecutionProvider"], len(characters))

    monkeypatch.setattr(LocalOcrEngine, "_create_session", staticmethod(fake_create_session))
    engine.apply_settings(device="dml", threads=4)
    det, rec = engine._ensure_sessions()[:2]
    assert isinstance(det, _FakeSession) and isinstance(rec, _FakeSession)
    assert calls[-1] == "cpu"
    if "DmlExecutionProvider" in info0["providers"]:
        assert calls[:2] == ["dml", "cpu"]
    after = engine.describe()
    assert after["loaded"] is True
    assert after["device"] == "dml"  # 请求值保留
    assert after["effective_device"] == "cpu"  # 实际生效为 CPU
    assert after["session_providers"] == ["CPUExecutionProvider"]
    assert after["device_fallback_reason"]
    assert "回退" in after["device_fallback_reason"] or "CPU" in after["device_fallback_reason"]
    assert after["load_ms"] is not None


# ---------------------------------------------------------------------------
# HTTP API（health / settings）
# ---------------------------------------------------------------------------
def test_api_ocr_health_and_settings_roundtrip(tmp_path: Path):
    reset_engine()
    app = create_app(data_dir=tmp_path / "ws")
    try:
        api = Asgi(app)
        r = api.get("/ocr/health")
        assert r.status_code == 200, r.text
        health = r.json()
        for key in (
            "ok", "status", "message", "available", "model_present", "model_dir",
            "model_name", "tier", "device", "effective_device", "providers",
            "session_providers", "cpu_count", "threads", "requested_threads", "loaded",
            "load_ms", "onnxruntime", "dependencies_present", "missing_dependencies",
            "device_fallback_reason", "inference_count", "last_elapsed_ms", "wait_policy",
            "filter_ruby", "image_shape", "det_thresh", "det_box_thresh", "det_unclip_ratio",
            "det_max_candidates", "hybrid_ratio", "hybrid_active", "parallel_mode",
        ):
            assert key in health, key
        assert health["model_name"] == "PP-OCRv6 medium"
        assert health["tier"] == "medium"
        assert health["ok"] is bool(health["available"])
        assert health["status"] == ("ready" if health["available"] else "unavailable")
        assert health["wait_policy"] == "none"
        assert health["loaded"] is False
        assert health["filter_ruby"] is True
        has_dml = "DmlExecutionProvider" in health["providers"]
        # task-240：默认 hybrid / 3.5；effective hybrid（无 DML → cpu）
        assert health["device"] == "hybrid"
        assert health["hybrid_ratio"] == 3.5
        assert health["hybrid_active"] is has_dml
        assert health["effective_device"] == ("hybrid" if has_dml else "cpu")
        assert health["parallel_mode"] == ("hybrid" if has_dml else "cpu_workers")
        assert health["parallel_workers"] is None
        assert health["workers"] == ocr_settings.auto_parallel_workers(None, health["cpu_count"])
        assert health["threads_per_worker"] == 1
        assert health["settings"] == {
            "device": "hybrid",
            "hybrid_ratio": 3.5,
            "cpu_threads": None,
            "parallel_workers": None,
            "cpu_reserved_p_cores": 0,
            "allow_e_cores": False,
            "ratio_source": "default",
            "npu_weight": 2.0,
            "npu_enabled": True,
            "filter_ruby": True,
        }
        assert health["image_shape"] == [3, 48, 320]

        r = api.get("/ocr/settings")
        assert r.status_code == 200, r.text
        bundle = r.json()
        assert bundle["settings"] == {
            "device": "hybrid",
            "hybrid_ratio": 3.5,
            "cpu_threads": None,
            "parallel_workers": None,
            "cpu_reserved_p_cores": 0,
            "allow_e_cores": False,
            "ratio_source": "default",
            "npu_weight": 2.0,
            "npu_enabled": True,
            "filter_ruby": True,
        }
        assert bundle["defaults"] == {
            "device": "hybrid",
            "hybrid_ratio": 3.5,
            "cpu_threads": None,
            "parallel_workers": None,
            "cpu_reserved_p_cores": 0,
            "allow_e_cores": False,
            "ratio_source": "default",
            "npu_weight": 2.0,
            "npu_enabled": True,
            "filter_ruby": True,
        }
        assert bundle["hybrid_ratio_range"] == {
            "min": 1.0, "max": 20.0, "step": 0.5, "default": 3.5,
        }
        assert bundle["hybrid_ratio"] == 3.5
        assert bundle["hybrid_active"] is has_dml
        assert bundle["effective_device"] == ("hybrid" if has_dml else "cpu")
        assert [o["id"] for o in bundle["device_options"]] == ["hybrid", "dml", "cpu"]
        by_id = {o["id"]: o for o in bundle["device_options"]}
        assert by_id["hybrid"]["available"] is True and by_id["hybrid"]["label"]
        assert by_id["dml"]["available"] is has_dml
        assert by_id["cpu"]["available"] is True
        assert bundle["applied"]["device"] == "hybrid"
        assert bundle["applied"]["hybrid_ratio"] == 3.5
        assert bundle["applied"]["hybrid_active"] is has_dml
        assert bundle["workers"] == ocr_settings.auto_parallel_workers(None, bundle["cpu_count"])
        assert bundle["threads_per_worker"] == 1
        assert bundle["worker_pool_loaded"] == 0

        # task-244：PUT hybrid_ratio（1–20，0.5 步长）→ 即时应用 + 回显
        for value in (1, 1.5, 2, 2.5, 5, 10, 20):
            rr = api.put("/ocr/settings", json={"hybrid_ratio": value})
            assert rr.status_code == 200, rr.text
            body = rr.json()
            assert body["settings"]["hybrid_ratio"] == float(value)
            assert body["applied"]["hybrid_ratio"] == float(value)
            assert app.state.ocr_engine.describe()["hybrid_ratio"] == float(value)
            assert body["settings"]["device"] == "hybrid"  # 部分字段保留
        # 非法值 → 422 OCR_SETTINGS_INVALID，不改设置
        for payload in (
            {"hybrid_ratio": 0.5},
            {"hybrid_ratio": 20.5},
            {"hybrid_ratio": 2.3},
            {"hybrid_ratio": 3.75},
            {"hybrid_ratio": "3.5"},
            {"hybrid_ratio": True},
            {"hybrid_ratio": None},
            {"device": "directml"},
            {"device": "gpu"},
            {"cpu_threads": 0},
            {"cpu_threads": True},
            {"cpu_threads": "4"},
            {"filter_ruby": "false"},
            {"parallel_workers": 0},
            {"parallel_workers": True},
        ):
            rr = api.put("/ocr/settings", json=payload)
            assert rr.status_code == 422, (payload, rr.text)
            assert rr.json()["code"] == "OCR_SETTINGS_INVALID"
        assert app.state.ocr_engine.describe()["hybrid_ratio"] == 20.0
        assert app.state.ocr_engine.describe()["device"] == "hybrid"

        # device=dml / cpu：切换即时生效；hybrid_ratio 保留
        rr = api.put("/ocr/settings", json={"device": "dml"})
        if has_dml:
            assert rr.status_code == 200, rr.text
            body = rr.json()
            assert body["settings"]["device"] == "dml"
            assert body["effective_device"] == "dml"
            assert body["applied"]["device"] == "dml"
            assert body["applied"]["hybrid_active"] is False
            assert body["settings"]["hybrid_ratio"] == 20.0
            rr = api.put("/ocr/settings", json={"device": "cpu"})
            assert rr.status_code == 200
            assert rr.json()["effective_device"] == "cpu"
            assert rr.json()["settings"]["device"] == "cpu"
            assert rr.json()["applied"]["hybrid_active"] is False
        else:
            assert rr.status_code == 422 and rr.json()["code"] == "OCR_DEVICE_UNAVAILABLE"
        # 旧 auto 兼容 → hybrid
        rr = api.put("/ocr/settings", json={"device": "auto"})
        assert rr.status_code == 200, rr.text
        assert rr.json()["settings"]["device"] == "hybrid"
        assert rr.json()["effective_device"] == ("hybrid" if has_dml else "cpu")
        assert rr.json()["settings"]["hybrid_ratio"] == 20.0
        saved = json.loads((tmp_path / "ws" / "ocr_settings.json").read_text(encoding="utf-8"))
        assert saved["version"] == 1 and saved["device"] == "hybrid" and saved["hybrid_ratio"] == 20.0
    finally:
        close_app(app)
        reset_engine()


def test_api_settings_persist_across_app_restart(tmp_path: Path):
    reset_engine()
    ws = tmp_path / "ws"
    app1 = create_app(data_dir=ws)
    try:
        api1 = Asgi(app1)
        rr = api1.put(
            "/ocr/settings",
            json={
                "device": "cpu",
                "hybrid_ratio": 4.5,
                "cpu_threads": 3,
                "parallel_workers": 2,
                "filter_ruby": False,
            },
        )
        assert rr.status_code == 200, rr.text
    finally:
        close_app(app1)
        reset_engine()

    app2 = create_app(data_dir=ws)
    try:
        bundle = Asgi(app2).get("/ocr/settings").json()
        assert bundle["settings"] == {
            "device": "cpu",
            "hybrid_ratio": 4.5,
            "cpu_threads": 3,
            "parallel_workers": 2,
            "cpu_reserved_p_cores": 0,
            "allow_e_cores": False,
            # PUT 里显式改了 hybrid_ratio → ratio_source 自动记为 'user'（task-280 21:1x）
            "ratio_source": "user",
            "npu_weight": 2.0,
            "npu_enabled": True,
            "filter_ruby": False,
        }
        assert bundle["threads"] == min(3, os.cpu_count() or 1)
        assert bundle["workers"] == min(2, min(3, os.cpu_count() or 1), 16)
        assert bundle["threads_per_worker"] == max(1, min(3, os.cpu_count() or 1) // bundle["workers"])
        desc = app2.state.ocr_engine.describe()
        assert desc["threads"] == min(3, os.cpu_count() or 1)
        assert desc["filter_ruby"] is False
        assert desc["parallel_workers"] == 2
        assert desc["cpu_reserved_p_cores"] == 0 and desc["allow_e_cores"] is False
        assert desc["hybrid_ratio"] == 4.5  # app 启动时应用持久化的 ratio
        assert desc["device"] == "cpu"
    finally:
        close_app(app2)
        reset_engine()


def test_api_health_reports_missing_model(tmp_path: Path, monkeypatch):
    reset_engine()
    monkeypatch.setenv("MOEFLOW_OCR_MODEL_DIR", str(tmp_path / "missing-model-dir"))
    app = create_app(data_dir=tmp_path / "ws")
    try:
        api = Asgi(app)
        health = api.get("/ocr/health").json()
        assert health["available"] is False
        assert health["model_present"] is False
        assert health["ok"] is False
        assert health["status"] == "unavailable"
        assert health["model_dir"] == str(tmp_path / "missing-model-dir")
        assert health.get("message")
        assert health["loaded"] is False
        bundle = api.get("/ocr/settings").json()
        assert bundle["available"] is False
        assert bundle["model"]["model_present"] is False
        # 缺模型不影响启动；识别才会抛 OcrUnavailableError（不偷偷加载）
        with pytest.raises(OcrUnavailableError):
            app.state.ocr_engine.recognize_block(_png_bytes(), bbox_px=[8, 8, 56, 56])
    finally:
        close_app(app)
        reset_engine()
