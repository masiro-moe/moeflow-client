"""task-73（用户 2026-12-28）：OCR NPU 运行环境「开启/关闭 NPU」真实开关。

覆盖：
  * settings：npu_enabled 默认 true / 旧配置缺省 true / 严格布尔校验 / 持久化 / 落盘非法值回退 true；
  * topological_pool_plan：仅「NPU 可用 + hybrid 生效 + 开关开」启用 NPU 池/权重；关闭时 NPU 池
    enabled=false、workers=0、weight=0、available 仍 true，GPU/CPU 权重回到二池公式；重新开启恢复；
  * engine.describe()/build_pool_plan()/apply_settings()：同样门控；npu_enabled 状态保持/恢复；
  * API：GET/PUT /ocr/settings 部分字段、applied/health 暴露、持久化后重启仍关闭、非法值 422；
  * ratio-test：_pool_weights_for / _public_pool_plan / _pool_plan_summary 的 NPU 开关口径。

不依赖真实 NPU 硬件 / 真实 DML：fake npu.probe + 假 providers（DML+CPU）+ 假 CPU 拓扑。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import create_app
from moeflow_client.ocr import ratio_test as rt
from moeflow_client.ocr import settings as ocr_settings

DML = "DmlExecutionProvider"
CPU = "CPUExecutionProvider"
OPENVINO = "OpenVINOExecutionProvider"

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

FAKE_NPU = {
    "available": True,
    "npu_usable": True,
    "ep": OPENVINO,
    "reason": "",
    "next_steps": [],
    "installed": True,
    "hardware": {"ok": True, "present": True, "devices": [{"name": "Intel(R) AI Boost"}]},
    "packages": {},
    "ort": {},
    "npu_site_dir": None,
    "npu_site_active": False,
    "npu_equivalent_cores": 2.0,
    "max_batch": 16,
}


@pytest.fixture
def fake_npu(monkeypatch):
    """NPU 可用 + DML 可用 + 固定拓扑 → hybrid NPU 池确定性启用。"""
    from moeflow_client.ocr import engine as engine_mod
    from moeflow_client.ocr import npu as npu_mod

    monkeypatch.setattr(npu_mod, "probe", lambda **kwargs: dict(FAKE_NPU))
    monkeypatch.setattr(ocr_settings, "cpu_topology", lambda: HYBRID_13700T)
    monkeypatch.setattr(engine_mod, "cpu_topology", lambda: HYBRID_13700T)
    monkeypatch.setattr(ocr_settings, "available_providers", lambda: [DML, CPU])
    monkeypatch.setattr(engine_mod, "available_providers", lambda: [DML, CPU])
    return npu_mod


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------
def test_npu_enabled_settings_default_validate_and_persist(tmp_path: Path):
    assert ocr_settings.DEFAULT_SETTINGS["npu_enabled"] is True
    providers = [DML, CPU]
    cur = dict(ocr_settings.DEFAULT_SETTINGS)

    # 默认 / 旧 current 缺字段 → true（保持旧行为）
    assert ocr_settings.validate_update({}, cur, providers=providers, cpu_count=24, topology=HYBRID_13700T)["npu_enabled"] is True
    legacy_current = {k: v for k, v in cur.items() if k != "npu_enabled"}
    assert ocr_settings.validate_update({}, legacy_current, providers=providers, cpu_count=24, topology=HYBRID_13700T)["npu_enabled"] is True
    # true/false 均可；部分字段更新不改变其它已保存值
    off = ocr_settings.validate_update(
        {"npu_enabled": False},
        {**cur, "device": "cpu", "hybrid_ratio": 5.0, "cpu_reserved_p_cores": 2},
        providers=providers, cpu_count=24, topology=HYBRID_13700T,
    )
    assert off["npu_enabled"] is False
    assert off["device"] == "cpu" and off["hybrid_ratio"] == 5.0 and off["cpu_reserved_p_cores"] == 2
    assert ocr_settings.validate_update(
        {"npu_enabled": True}, {**cur, "npu_enabled": False}, providers=providers, cpu_count=24, topology=HYBRID_13700T
    )["npu_enabled"] is True

    # 严格布尔；非布尔 → OCR_SETTINGS_INVALID
    for bad in (0, 1, "false", "true", None, [], {}):
        with pytest.raises(ocr_settings.OcrSettingsError) as ei:
            ocr_settings.validate_update(
                {"npu_enabled": bad}, cur, providers=providers, cpu_count=24, topology=HYBRID_13700T
            )
        assert ei.value.code == "OCR_SETTINGS_INVALID", bad

    # 持久化 + 重读
    data = tmp_path / "ws"
    store = ocr_settings.OcrSettingsStore(data)
    assert store.get()["npu_enabled"] is True
    store.set({**cur, "npu_enabled": False})
    raw = json.loads((data / "ocr_settings.json").read_text(encoding="utf-8"))
    assert raw["npu_enabled"] is False and raw["version"] == 1
    assert ocr_settings.OcrSettingsStore(data).get()["npu_enabled"] is False
    # 重新开启写回
    store.set({**cur, "npu_enabled": True})
    assert json.loads((data / "ocr_settings.json").read_text(encoding="utf-8"))["npu_enabled"] is True

    # 旧配置缺字段 → true；落盘非法值放宽回退 true
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "ocr_settings.json").write_text(
        json.dumps({"version": 1, "device": "hybrid"}), encoding="utf-8"
    )
    assert ocr_settings.OcrSettingsStore(legacy).get()["npu_enabled"] is True
    for bad_on_disk in ("false", 0, None, [], {"x": 1}):
        (legacy / "ocr_settings.json").write_text(
            json.dumps({"version": 1, "npu_enabled": bad_on_disk}), encoding="utf-8"
        )
        assert ocr_settings.OcrSettingsStore(legacy).get()["npu_enabled"] is True, bad_on_disk


# ---------------------------------------------------------------------------
# 纯池计划（topological_pool_plan）
# ---------------------------------------------------------------------------
def _plan(**kw):
    base = dict(
        planned_device="hybrid",
        cpu_threads=None,
        parallel_workers=None,
        cpu_reserved_p_cores=0,
        allow_e_cores=False,
        cores=24,
        topology=HYBRID_13700T,
        providers=[DML, CPU],
        npu_info=dict(FAKE_NPU),
        ratio=3.5,
        npu_weight=2.0,
    )
    base.update(kw)
    return ocr_settings.topological_pool_plan(**base)


def test_topological_pool_plan_npu_switch_off_and_on():
    # 开启（默认）：三池 r:1:npu_weight → 3.5:1:2 / 6.5
    on = _plan()
    pools = {p["id"]: p for p in on["pools"]}
    assert on["npu_available"] is True and on["npu_enabled"] is True and on["npu_active"] is True
    assert on["npu"]["enabled"] is True and on["npu"]["active"] is True
    assert pools["npu"]["enabled"] is True and pools["npu"]["workers"] == 1
    assert pools["npu"]["weight"] == round(2 / 6.5, 4)
    assert pools["gpu"]["weight"] == round(3.5 / 6.5, 4)
    assert pools["p_cores"]["weight"] == round(1 / 6.5, 4)
    assert abs(sum(pools[i]["weight"] for i in ("gpu", "p_cores", "npu")) - 1.0) < 0.002
    assert "npu_enabled" in on and on["npu_enabled"] is True

    # 关闭：NPU 池 enabled=false / workers=0 / weight=0；available 仍 true；GPU/CPU 回二池公式
    off = _plan(npu_enabled=False)
    pools = {p["id"]: p for p in off["pools"]}
    assert off["npu_available"] is True and off["npu_enabled"] is False and off["npu_active"] is False
    assert off["npu"]["enabled"] is False and off["npu"]["active"] is False
    assert pools["npu"]["enabled"] is False and pools["npu"]["workers"] == 0
    assert pools["npu"]["weight"] == 0.0 and pools["npu"]["available"] is True
    assert pools["gpu"]["weight"] == round(3.5 / 4.5, 4)
    assert pools["p_cores"]["weight"] == round(1 / 4.5, 4)
    assert abs(pools["gpu"]["weight"] + pools["p_cores"]["weight"] - 1.0) < 0.002
    assert "NPU 已关闭" in pools["npu"]["reason"]

    # CPU 跳过（保留全部 P 核）：关闭 NPU → GPU 独占权重 1.0；开启 → GPU/NPU 按 r:npu_weight 分
    off_skip = _plan(npu_enabled=False, cpu_reserved_p_cores=8)
    pools = {p["id"]: p for p in off_skip["pools"]}
    assert pools["npu"]["enabled"] is False and pools["npu"]["weight"] == 0.0
    assert pools["gpu"]["weight"] == 1.0
    on_skip = _plan(cpu_reserved_p_cores=8)
    pools = {p["id"]: p for p in on_skip["pools"]}
    assert pools["npu"]["enabled"] is True and pools["npu"]["weight"] == round(2 / 5.5, 4)
    assert pools["gpu"]["weight"] == round(3.5 / 5.5, 4)

    # 非 hybrid（CPU-only）：开关即便 true 也不启用 NPU 池（available 仍报告）
    cpu_only = _plan(planned_device="cpu")
    pools = {p["id"]: p for p in cpu_only["pools"]}
    assert cpu_only["npu_enabled"] is True and cpu_only["npu_active"] is False
    assert pools["npu"]["enabled"] is False and pools["npu"]["weight"] == 0.0
    assert cpu_only["npu_available"] is True


def test_topological_pool_plan_npu_unavailable_stays_disabled():
    """NPU 环境不可用：开关 true 也不启用池；reason 来自探测，不被「已关闭」覆盖。"""
    unavailable = {
        "available": False,
        "npu_usable": False,
        "ep": None,
        "reason": "未安装 onnxruntime-openvino（OpenVINO EP）",
        "next_steps": ["安装 onnxruntime-openvino"],
        "installed": False,
        "hardware": {"ok": True, "present": False},
    }
    plan = _plan(npu_info=unavailable)
    pools = {p["id"]: p for p in plan["pools"]}
    assert plan["npu_available"] is False and plan["npu_active"] is False
    assert pools["npu"]["enabled"] is False and pools["npu"]["weight"] == 0.0
    assert "onnxruntime-openvino" in pools["npu"]["reason"]
    assert "已关闭" not in pools["npu"]["reason"]
    assert pools["gpu"]["weight"] == round(3.5 / 4.5, 4)


# ---------------------------------------------------------------------------
# engine：describe / build_pool_plan / apply_settings
# ---------------------------------------------------------------------------
def test_engine_npu_switch_gating_and_restore(fake_npu):
    from moeflow_client.ocr.engine import LocalOcrEngine

    engine = LocalOcrEngine(device="hybrid", hybrid_ratio=3.5, npu_weight=2.0)
    # 默认开启
    info = engine.describe()
    assert info["npu_enabled"] is True and info["npu_active"] is True and info["npu_available"] is True
    pools = {p["id"]: p for p in info["pools"]}
    assert pools["npu"]["enabled"] is True and pools["npu"]["weight"] == round(2 / 6.5, 4)
    assert info["pool_weights"]["npu"] == round(2 / 6.5, 4)
    plan = engine.build_pool_plan(mode="hybrid", n_blocks=65, ratio=3.5)
    assert plan["npu_enabled"] is True and plan["npu_switch"] is True
    assert plan["npu_target"] == 20  # 65 * 2 / 6.5
    tp = {p["id"]: p for p in plan["pools"]}
    assert tp["gpu"]["target"] == 35 and tp["p_cores"]["target"] == 10 and tp["npu"]["target"] == 20
    assert tp["gpu"]["target"] + tp["p_cores"]["target"] + tp["npu"]["target"] == 65

    # 关闭：即时生效（不清会话；池计划/权重切换为二池）
    engine.apply_settings(device="hybrid", threads=None, hybrid_ratio=3.5, npu_enabled=False)
    info = engine.describe()
    assert info["npu_enabled"] is False and info["npu_active"] is False and info["npu_available"] is True
    pools = {p["id"]: p for p in info["pools"]}
    assert pools["npu"]["enabled"] is False and pools["npu"]["workers"] == 0 and pools["npu"]["weight"] == 0.0
    assert pools["npu"]["available"] is True
    assert pools["gpu"]["weight"] == round(3.5 / 4.5, 4) and pools["p_cores"]["weight"] == round(1 / 4.5, 4)
    assert "npu" not in info["pool_weights"]
    plan = engine.build_pool_plan(mode="hybrid", n_blocks=65, ratio=3.5)
    assert plan["npu_enabled"] is False and plan["npu_switch"] is False and plan["npu_active"] is False
    assert plan["npu_target"] == 0
    tp = {p["id"]: p for p in plan["pools"]}
    assert tp["npu"]["enabled"] is False and tp["npu"]["workers"] == 0 and tp["npu"]["weight"] == 0.0
    assert tp["npu"]["target"] == 0
    assert tp["gpu"]["target"] + tp["p_cores"]["target"] == 65
    assert "NPU 已关闭" in plan["npu_reason"]

    # 不传 npu_enabled 的其它 apply_settings 不改变开关（保持关闭）
    engine.apply_settings(device="hybrid", threads=None, hybrid_ratio=3.5)
    assert engine.describe()["npu_enabled"] is False
    assert engine.build_pool_plan(mode="hybrid", n_blocks=24)["npu_enabled"] is False

    # 重新开启 → 恢复三池与目标
    engine.apply_settings(device="hybrid", threads=None, hybrid_ratio=3.5, npu_enabled=True)
    info = engine.describe()
    assert info["npu_enabled"] is True and info["npu_active"] is True
    assert info["pool_weights"]["npu"] == round(2 / 6.5, 4)
    plan = engine.build_pool_plan(mode="hybrid", n_blocks=65, ratio=3.5)
    assert plan["npu_enabled"] is True and plan["npu_target"] == 20
    tp = {p["id"]: p for p in plan["pools"]}
    assert tp["gpu"]["target"] == 35 and tp["p_cores"]["target"] == 10 and tp["npu"]["target"] == 20


def test_engine_ctor_npu_enabled_false(fake_npu):
    from moeflow_client.ocr.engine import LocalOcrEngine

    engine = LocalOcrEngine(device="hybrid", hybrid_ratio=3.5, npu_weight=2.0, npu_enabled=False)
    info = engine.describe()
    assert info["npu_enabled"] is False and info["npu_active"] is False
    pools = {p["id"]: p for p in info["pools"]}
    assert pools["npu"]["enabled"] is False and pools["npu"]["weight"] == 0.0
    assert info["npu_available"] is True


# ---------------------------------------------------------------------------
# API：GET/PUT /ocr/settings + health + 重启持久化
# ---------------------------------------------------------------------------
class _Asgi:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs):
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
            return await client.request(method, "/local/v1" + path, **kwargs)

    def request(self, method: str, path: str, **kwargs):
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs):
        return self.request("GET", path, **kwargs)

    def put(self, path: str, **kwargs):
        return self.request("PUT", path, **kwargs)


def _close_app(app) -> None:
    app.state.detect_tasks.shutdown(wait=False)
    app.state.automation.shutdown(wait=False)
    try:
        asyncio.run(app.state.proxy_client.aclose())
    except Exception:  # noqa: BLE001
        pass
    app.state.db.close()


def test_api_npu_toggle_health_and_restart_persistence(tmp_path: Path, fake_npu):
    from moeflow_client.ocr.engine import reset_engine

    reset_engine()
    ws = tmp_path / "ws"
    app = create_app(data_dir=ws)
    try:
        api = _Asgi(app)
        # 默认开启 + NPU 池启用
        b = api.get("/ocr/settings").json()
        assert b["settings"]["npu_enabled"] is True and b["defaults"]["npu_enabled"] is True
        assert b["npu_enabled"] is True and b["applied"]["npu_enabled"] is True
        assert b["npu_available"] is True and b["npu_active"] is True
        pools = {p["id"]: p for p in b["pools"]}
        assert pools["npu"]["enabled"] is True and pools["npu"]["weight"] == round(2 / 6.5, 4)
        h = api.get("/ocr/health").json()
        assert h["npu_enabled"] is True and h["npu_active"] is True and h["npu_available"] is True
        assert h["settings"]["npu_enabled"] is True
        assert {p["id"]: p for p in h["pools"]}["npu"]["enabled"] is True

        # 部分 PUT {npu_enabled: false}：只改开关，不提交/不改其它字段
        before = dict(b["settings"])
        r = api.put("/ocr/settings", json={"npu_enabled": False})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["settings"]["npu_enabled"] is False
        assert body["npu_enabled"] is False and body["applied"]["npu_enabled"] is False
        assert body["npu_available"] is True and body["npu_active"] is False
        pools = {p["id"]: p for p in body["pools"]}
        assert pools["npu"]["enabled"] is False and pools["npu"]["workers"] == 0 and pools["npu"]["weight"] == 0.0
        assert pools["npu"]["available"] is True
        assert pools["gpu"]["weight"] == round(3.5 / 4.5, 4) and pools["p_cores"]["weight"] == round(1 / 4.5, 4)
        assert "npu" not in body["pool_weights"]
        for key in (
            "device", "hybrid_ratio", "cpu_threads", "parallel_workers", "cpu_reserved_p_cores",
            "allow_e_cores", "ratio_source", "npu_weight", "filter_ruby",
        ):
            assert body["settings"][key] == before[key], key
        saved = json.loads((ws / "ocr_settings.json").read_text(encoding="utf-8"))
        assert saved["npu_enabled"] is False
        # health 暴露当前值；开关已即时应用到引擎
        h = api.get("/ocr/health").json()
        assert h["npu_enabled"] is False and h["npu_active"] is False and h["npu_available"] is True
        assert h["settings"]["npu_enabled"] is False
        assert {p["id"]: p for p in h["pools"]}["npu"]["enabled"] is False
        assert app.state.ocr_engine.describe()["npu_enabled"] is False
        assert app.state.ocr_engine.build_pool_plan(mode="hybrid", n_blocks=24)["npu_enabled"] is False

        # 非法开关值 → 422 OCR_SETTINGS_INVALID，不改设置
        for bad in (0, 1, "false", "true", None):
            rr = api.put("/ocr/settings", json={"npu_enabled": bad})
            assert rr.status_code == 422, (bad, rr.text)
            assert rr.json()["code"] == "OCR_SETTINGS_INVALID"
        assert app.state.ocr_engine.describe()["npu_enabled"] is False
        assert api.get("/ocr/settings").json()["settings"]["npu_enabled"] is False
    finally:
        _close_app(app)
        reset_engine()

    # 重启（新 app 读同一 data_dir）：关闭状态保留，NPU 池仍禁用
    app2 = create_app(data_dir=ws)
    try:
        api2 = _Asgi(app2)
        b = api2.get("/ocr/settings").json()
        assert b["settings"]["npu_enabled"] is False and b["npu_enabled"] is False
        assert b["applied"]["npu_enabled"] is False and b["npu_active"] is False
        pools = {p["id"]: p for p in b["pools"]}
        assert pools["npu"]["enabled"] is False and pools["npu"]["weight"] == 0.0
        assert pools["npu"]["available"] is True
        assert b["npu_available"] is True
        assert app2.state.ocr_engine.describe()["npu_enabled"] is False
        # 用部分 PUT 重新开启 → 恢复三池
        r = api2.put("/ocr/settings", json={"npu_enabled": True})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["settings"]["npu_enabled"] is True and body["npu_active"] is True
        pools = {p["id"]: p for p in body["pools"]}
        assert pools["npu"]["enabled"] is True and pools["npu"]["weight"] == round(2 / 6.5, 4)
        assert app2.state.ocr_engine.describe()["pool_weights"]["npu"] == round(2 / 6.5, 4)
        assert json.loads((ws / "ocr_settings.json").read_text(encoding="utf-8"))["npu_enabled"] is True
    finally:
        _close_app(app2)
        reset_engine()


# ---------------------------------------------------------------------------
# ratio-test 共享逻辑
# ---------------------------------------------------------------------------
def _pools(npu_on: bool):
    return [
        {"id": "gpu", "workers": 1, "threads_per_worker": 1, "pin_cpus": [], "enabled": True,
         "weight": round(3.5 / (5.5 if npu_on else 4.5), 4), "reason": ""},
        {"id": "p_cores", "workers": 8, "threads_per_worker": 1, "pin_cpus": [], "enabled": True,
         "weight": round(1 / (5.5 if npu_on else 4.5), 4), "reason": ""},
        {"id": "npu", "workers": 1 if npu_on else 0, "threads_per_worker": 1, "pin_cpus": [],
         "enabled": npu_on, "available": True, "weight": round(2 / 5.5, 4) if npu_on else 0.0,
         "reason": "" if npu_on else "NPU 已关闭（用户设置 npu_enabled=false）"},
    ]


def test_ratio_test_pool_weights_respect_npu_switch():
    desc_off = {
        "npu_available": True,
        "npu_enabled": False,
        "npu_active": False,
        "npu_weight": 2.0,
        "pools": _pools(False),
    }
    row_off = {
        "ratio": 3.5,
        "pool_plan": {"pools": _pools(False), "gpu_target": 19, "cpu_target": 5, "npu_target": 0},
    }
    pw = rt._pool_weights_for([row_off], 3.5, desc_off)
    assert pw["npu"] == 0.0 and pw["npu_weight_equiv"] is None
    assert pw["npu_target"] == 0
    assert pw["gpu"] == round(3.5 / 4.5, 4)
    assert pw["cpu"] == round(1 / 4.5, 4)
    assert pw["pools"]["npu"] == 0.0

    desc_on = {**desc_off, "npu_enabled": True, "npu_active": True, "pools": _pools(True)}
    row_on = {
        "ratio": 3.5,
        "pool_plan": {"pools": _pools(True), "gpu_target": 25, "cpu_target": 7, "npu_target": 13},
    }
    pw_on = rt._pool_weights_for([row_on], 3.5, desc_on)
    assert pw_on["npu"] == round(2 / 6.5, 4) and pw_on["npu_weight_equiv"] == 2.0
    assert pw_on["gpu"] == round(3.5 / 6.5, 4) and pw_on["cpu"] == round(1 / 6.5, 4)
    assert pw_on["npu_target"] == 13


def test_ratio_test_public_plan_and_summary_carry_npu_switch():
    plan = {
        "mode": "hybrid",
        "ratio": 3.5,
        "gpu_share": round(3.5 / 4.5, 4),
        "cpu_share": round(1 / 4.5, 4),
        "gpu_target": 19,
        "cpu_target": 5,
        "n_blocks": 24,
        "pools": _pools(False),
        "npu_available": True,
        "npu_enabled": False,
        "npu_switch": False,
        "npu_target": 0,
        "npu_reason": "NPU 已关闭（用户设置 npu_enabled=false）",
    }
    pub = rt._public_pool_plan(plan, 24)
    assert pub["npu_available"] is True
    assert pub["npu_enabled"] is False and pub["npu_switch"] is False
    assert pub["npu_target"] == 0
    npu = next(p for p in pub["pools"] if p["id"] == "npu")
    assert npu["enabled"] is False and npu["weight"] == 0.0

    desc = {
        "npu_available": True,
        "npu_enabled": False,
        "npu_active": False,
        "pools": _pools(False),
    }
    summary = rt._pool_plan_summary(desc, 3.5)
    assert summary["npu_available"] is True
    assert summary["npu_enabled"] is False and summary["npu_switch"] is False
    assert next(p for p in summary["pools"] if p["id"] == "npu")["enabled"] is False

    # 开启：实际启用字段为 true
    plan_on = {**plan, "pools": _pools(True), "npu_enabled": True, "npu_switch": True, "npu_target": 13}
    pub_on = rt._public_pool_plan(plan_on, 24)
    assert pub_on["npu_enabled"] is True and pub_on["npu_switch"] is True and pub_on["npu_target"] == 13
    summary_on = rt._pool_plan_summary(
        {**desc, "npu_enabled": True, "npu_active": True, "pools": _pools(True)}, 3.5
    )
    assert summary_on["npu_enabled"] is True and summary_on["npu_switch"] is True
