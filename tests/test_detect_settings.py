"""task-135 · 框选设置（device / cpu_threads / concurrency）+ 引擎 providers/threads 生效 + 页级并发。

纯 mock/假 onnxruntime，不跑真推理；真机验证另见 `_detect_settings_135_shots/`。

task-215（RT-DETRv2 替换）后：
* 默认 `device="cpu"`（Neko 同款 CPU 框选路线）；`auto` 仍可手动选；
* `cpu_threads=null` = 自动 = `os.cpu_count()` **全部逻辑核**（旧 cpu_count−1 已改）；
* 落盘 version 2；v1 的 `device="auto"`（旧默认）迁移为 cpu 并写回（其它设备偏好保留）。

round9（2026-12-28）：框选设置移除 NPU（task-290 误恢复）—— 设备仅 auto/cpu/dml；auto = DirectML→CPU；
PUT / device_options 不再接受/返回 npu；旧保存 device="npu" 安全回落 auto 并写回；显式 npu helper
仅作为休眠内部能力保留（正常设置路径不可达）。
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from moeflow_client.app import create_app
from moeflow_client.detect import settings as ds
from moeflow_client.detect.engine import (
    MODEL_KIND,
    MODEL_NAME,
    ComicDetector,
)
from moeflow_client.detect.tasks import (
    STATUS_CANCELLED,
    STATUS_SUCCEEDED,
    DetectTaskManager,
)

API = "/local/v1"


# ---------------------------------------------------------------------------
# 轻量 ASGI 客户端 + app 夹具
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

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", path, **kwargs)


def close_app(app) -> None:
    app.state.detect_tasks.shutdown(wait=False)
    app.state.automation.shutdown(wait=False)
    try:
        asyncio.run(app.state.proxy_client.aclose())
    except Exception:  # noqa: BLE001, S110
        pass
    app.state.db.close()


@pytest.fixture(autouse=True)
def _detect_tests_cpu_only(monkeypatch):
    """task-240：detect 默认 auto 依赖本机 providers；单测统一按 CPU-only（专门测 provider 的用例会自己 install_fake_ort）。"""
    try:
        import onnxruntime as _ort
    except Exception:  # noqa: BLE001
        return
    monkeypatch.setattr(_ort, "get_available_providers", lambda: ["CPUExecutionProvider"], raising=False)


@pytest.fixture
def make_app(tmp_path: Path):
    apps: list = []
    counter = {"n": 0}

    def _make(**kwargs):
        counter["n"] += 1
        app = create_app(data_dir=tmp_path / f"ws{counter['n']}", **kwargs)
        apps.append(app)
        return app

    yield _make
    for app in apps:
        close_app(app)


@pytest.fixture
def app(make_app):
    return make_app()


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


# ---------------------------------------------------------------------------
# 假 onnxruntime（provider 列表 / 会话记录 / 可指定初始化失败）
# ---------------------------------------------------------------------------
class FakeOrt(types.ModuleType):
    def __init__(
        self,
        providers: list[str],
        *,
        fail_providers: set[str] | None = None,
        input_names: list[str] | None = None,
    ):
        super().__init__("onnxruntime")
        self.__version__ = "1.32.0-fake"
        self.providers = list(providers)
        self.fail_providers = set(fail_providers or ())
        self.input_names = list(input_names or ["images", "orig_target_sizes"])
        self.sessions: list[dict[str, Any]] = []
        self.attempts: list[list[str]] = []
        self.GraphOptimizationLevel = types.SimpleNamespace(ORT_ENABLE_ALL=99)
        self.ExecutionMode = types.SimpleNamespace(ORT_SEQUENTIAL=1, ORT_PARALLEL=0)
        # task-290：默认模拟「EP 被静默丢弃 → session 实际只有 CPU」；为 True 时带 NPU EP 的请求会落到 NPU 上
        self.npu_effective = False

    @staticmethod
    def _first_ep(chain) -> str | None:
        first = chain[0] if chain else None
        if isinstance(first, tuple):
            return str(first[0])
        return str(first) if first else None

    def get_available_providers(self) -> list[str]:
        return list(self.providers)

    def SessionOptions(self):
        entries: dict[str, str] = {}

        def add_session_config_entry(key, value):
            entries[str(key)] = str(value)

        return types.SimpleNamespace(
            intra_op_num_threads=0,
            inter_op_num_threads=0,
            graph_optimization_level=None,
            execution_mode=None,
            log_severity_level=0,
            enable_mem_pattern=True,
            add_session_config_entry=add_session_config_entry,
            _entries=entries,
        )

    def InferenceSession(self, path, options, providers=None, **kw):
        chain = list(providers or ["CPUExecutionProvider"])
        self.attempts.append(chain)
        first_ep = self._first_ep(chain)
        if first_ep and first_ep in self.fail_providers:
            raise RuntimeError(f"mock: cannot load {first_ep}")
        actual = list(chain)
        if first_ep in {"OpenVINOExecutionProvider", "QNNExecutionProvider"}:
            # task-290：与真实 ORT 类似 —— OpenVINO 请求若不带 device_type=NPU（auto 链）或 NPU 设备不可用 →
            # session 实际只落 CPU；显式 NPU 选项 + npu_effective=True → 实际 providers=[EP, CPU]
            opts = chain[0][1] if (chain and isinstance(chain[0], tuple)) else {}
            explicit_npu = (first_ep == "OpenVINOExecutionProvider" and opts.get("device_type") == "NPU") or (
                first_ep == "QNNExecutionProvider" and opts.get("backend_path") in {"qnn", "htp"}
            )
            actual = [first_ep, "CPUExecutionProvider"] if (self.npu_effective and explicit_npu) else ["CPUExecutionProvider"]
        self.sessions.append(
            {
                "path": str(path),
                "providers": actual,
                "requested_providers": [str(x) for x in chain],
                "threads": options.intra_op_num_threads,
                "inter": options.inter_op_num_threads,
                "execution_mode": getattr(options, "execution_mode", None),
                "enable_mem_pattern": getattr(options, "enable_mem_pattern", True),
                "config_entries": dict(getattr(options, "_entries", {})),
            }
        )
        return types.SimpleNamespace(
            get_providers=lambda: list(actual),
            get_inputs=lambda: [types.SimpleNamespace(name=n) for n in self.input_names],
            run=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("mock 不执行推理")),
        )


def install_fake_ort(
    monkeypatch,
    providers: list[str],
    *,
    fail_providers: set[str] | None = None,
    input_names: list[str] | None = None,
) -> FakeOrt:
    fake = FakeOrt(providers, fail_providers=fail_providers, input_names=input_names)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    return fake


def _wait(predicate, timeout: float = 10.0, interval: float = 0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("wait timeout")


def _wait_task(mgr: DetectTaskManager, task_id: str, timeout: float = 15.0) -> dict:
    def _done():
        snap = mgr.get(task_id)
        if snap is not None and snap["status"] not in {"pending", "running"}:
            return snap
        return None

    return _wait(_done, timeout=timeout)


# ===========================================================================
# 1. GET /detect/settings 默认 & health 扩展
# ===========================================================================
def test_settings_defaults_and_health_shape(api: Asgi, app):
    r = api.get("/detect/settings")
    assert r.status_code == 200, r.text
    b = r.json()
    assert set(b) >= {
        "settings",
        "defaults",
        "cpu_count",
        "onnxruntime",
        "providers",
        "device_options",
        "effective_device",
        "available",
        "model",
    }
    # task-240：默认 device=auto（round9：auto 只走 dml→cpu；本单测 CPU-only → effective cpu）；
    # task-229：默认 score_threshold=0.5
    assert b["settings"] == {"device": "auto", "cpu_threads": None, "concurrency": 1, "score_threshold": 0.5}
    assert b["defaults"] == {"device": "auto", "cpu_threads": None, "concurrency": 1, "score_threshold": 0.5}
    cpu = os.cpu_count() or 1
    assert b["cpu_count"] == cpu
    assert isinstance(b["providers"], list) and "CPUExecutionProvider" in b["providers"]
    assert isinstance(b["onnxruntime"], str) and b["onnxruntime"]
    opts = b["device_options"]
    # round9：NPU 已移除；task-246：CUDA 已移除 → 只剩 auto/cpu/dml
    assert [o["id"] for o in opts] == ["auto", "cpu", "dml"]
    for o in opts:
        assert set(o) >= {"id", "label", "description", "available", "reason"}
        assert isinstance(o["available"], bool) and isinstance(o["reason"], str)
        if not o["available"]:
            assert o["reason"], f"不可用设备必须给 reason: {o}"
    assert opts[0]["available"] is True and opts[1]["available"] is True
    # task-240：auto 是默认（GPU 优先，CPU 兜底）
    assert "默认" in next(o for o in opts if o["id"] == "auto")["label"]
    auto_option = next(o for o in opts if o["id"] == "auto")
    assert "GPU" in auto_option["description"] and "DirectML" in auto_option["description"]
    assert "NPU" not in auto_option["description"]
    assert b["effective_device"] == "cpu"  # 本单测 CPU-only fixture → 回退 cpu
    assert b["effective_device"] == ds.effective_device_for("auto", b["providers"])
    assert b["model"]["available"] is True and b["model"]["model_present"] is True
    assert set(b["model"]) >= {"available", "model_present", "model_path", "loaded"}
    # task-215：settings.model 也带展示名（前端 DetectPanel 读 model.name；health 另有 model/model_name/model_kind）
    assert b["model"]["name"] == MODEL_NAME
    assert b["model"]["model_name"] == "RT-DETRv2 r50vd"
    assert b["model"]["model_kind"] == MODEL_KIND
    assert b["applied"]["threads"] == max(1, cpu)
    assert b["applied"]["concurrency"] == 1
    assert b["applied"]["device"] == "auto"
    assert b["applied"]["score_threshold"] == 0.5
    # task-233：CPU 会话关闭 intra-op 自旋（health/describe 均如实暴露）
    assert b["applied"]["cpu_allow_spinning"] is False

    health = api.get("/detect/health").json()
    # 旧字段保留
    for key in ("ok", "available", "model_present", "onnxruntime", "threads", "status", "model_path", "cpu_count"):
        assert key in health, key
    # 新增字段
    assert isinstance(health["providers"], list) and "CPUExecutionProvider" in health["providers"]
    assert health["device"] == "auto"
    assert health["default_device"] == "auto"
    assert health["cpu_count"] == cpu
    assert health["effective_device"] == "cpu"
    assert health["concurrency"] == 1
    assert health["ok"] is True
    # RT-DETRv2 模型/参数/类别映射（task-215）
    assert health["model"] == MODEL_NAME and health["model_kind"] == MODEL_KIND
    assert health["model_id"] == "ogkalu/comic-text-and-bubble-detector"
    assert health["size"] == 640 and health["input_size"] == [640, 640]
    assert health["threshold"] == 0.5 and health["rescale"] == pytest.approx(1 / 255)
    # task-229：阈值默认 0.5 + 可配置/来源字段
    assert health["score_threshold"] == 0.5
    assert health["default_score_threshold"] == 0.5
    assert health["configured_score_threshold"] == 0.5
    assert health["env_score_threshold"] is None
    assert health["threshold_source"] == "settings"
    assert health["cpu_allow_spinning"] is False
    assert health["labels"] == {"bubble": 0, "text_bubble": 1, "text_free": 2}
    assert health["position_types"] == {"text_bubble": 1, "text_free": 2}
    assert health["model_path"].replace("\\", "/").endswith("models/rtdetr/detector.onnx")


# ===========================================================================
# 2. PUT：校验 / 持久化 / 即时应用到 detector 与 tasks
# ===========================================================================
def test_settings_put_apply_validate(api: Asgi, app):
    r = api.put("/detect/settings", json={"device": "cpu", "cpu_threads": 2, "concurrency": 2})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["settings"] == {"device": "cpu", "cpu_threads": 2, "concurrency": 2, "score_threshold": 0.5}
    assert b["effective_device"] == "cpu"
    assert b["applied"]["threads"] == 2 and b["applied"]["concurrency"] == 2
    assert app.state.detector.device == "cpu" and app.state.detector.threads == 2
    assert app.state.detect_tasks.concurrency == 2
    fp = app.state.settings.data_dir / "detect_settings.json"
    assert fp.is_file()
    doc = json.loads(fp.read_text(encoding="utf-8"))
    assert doc == {"version": 3, "device": "cpu", "cpu_threads": 2, "concurrency": 2, "score_threshold": 0.5}
    assert not fp.with_suffix(".json.tmp").exists()

    # 部分更新：只给 concurrency → 其它保留
    b2 = api.put("/detect/settings", json={"concurrency": 4}).json()
    assert b2["settings"] == {"device": "cpu", "cpu_threads": 2, "concurrency": 4, "score_threshold": 0.5}
    assert app.state.detect_tasks.concurrency == 4
    # cpu_threads=null → 自动 = os.cpu_count() 全部逻辑核（task-215：不再 cpu_count−1）
    b3 = api.put("/detect/settings", json={"cpu_threads": None}).json()
    assert b3["settings"]["cpu_threads"] is None
    assert b3["applied"]["threads"] == max(1, os.cpu_count() or 1)
    assert b3["settings"]["device"] == "cpu" and b3["settings"]["concurrency"] == 4
    # 空 body 不改
    b4 = api.put("/detect/settings", json={}).json()
    assert b4["settings"] == b3["settings"]

    # health 反映已生效
    h = api.get("/detect/health").json()
    assert h["device"] == "cpu" and h["effective_device"] == "cpu" and h["concurrency"] == 4

    # 校验错：不改 state
    before = api.get("/detect/settings").json()["settings"]
    cpu = os.cpu_count() or 1
    for payload in (
        {"cpu_threads": 0},
        {"cpu_threads": cpu + 1},
        {"cpu_threads": True},
        {"cpu_threads": "4"},
        {"concurrency": 0},
        {"concurrency": 5},
        {"concurrency": True},
        {"concurrency": None},
        {"device": "vulkan"},
        {"device": "npu"},
        {"device": "NPU"},
        {"device": None},
        {"device": 3},
        {"score_threshold": 0.04},
        {"score_threshold": 0.96},
        {"score_threshold": 0},
        {"score_threshold": 1},
        {"score_threshold": True},
        {"score_threshold": "0.5"},
        {"score_threshold": None},
    ):
        res = api.put("/detect/settings", json=payload)
        assert res.status_code == 422, (payload, res.status_code, res.text)
        assert res.json().get("code") == "DETECT_SETTINGS_INVALID", (payload, res.text)
    assert api.get("/detect/settings").json()["settings"] == before

    # 不可用设备 → 422 DETECT_DEVICE_UNAVAILABLE，含原因；设置不变
    opts = api.get("/detect/settings").json()["device_options"]
    unavailable = [o for o in opts if not o["available"]]
    for opt in unavailable:
        res = api.put("/detect/settings", json={"device": opt["id"]})
        assert res.status_code == 422, (opt["id"], res.text)
        assert res.json().get("code") == "DETECT_DEVICE_UNAVAILABLE", res.text
        assert res.json().get("message"), res.text
    assert api.get("/detect/settings").json()["settings"] == before


# ===========================================================================
# 2b. task-229：置信度阈值 score_threshold（默认 0.5 / 0.05–0.95 / 落盘 / env 覆盖）
# ===========================================================================
def test_settings_score_threshold_put_persist_and_applied(api: Asgi, app):
    b = api.get("/detect/settings").json()
    assert b["settings"]["score_threshold"] == 0.5
    assert b["defaults"]["score_threshold"] == 0.5
    assert b["applied"]["score_threshold"] == 0.5

    # PUT 只传 score_threshold（部分更新）→ 立即生效 + 落盘，其它字段不动
    r = api.put("/detect/settings", json={"score_threshold": 0.6})
    assert r.status_code == 200, r.text
    b2 = r.json()
    assert b2["settings"] == {"device": "auto", "cpu_threads": None, "concurrency": 1, "score_threshold": 0.6}
    assert b2["applied"]["score_threshold"] == 0.6
    assert app.state.detector.configured_score_threshold == 0.6
    assert app.state.detector.score_threshold == 0.6
    h = api.get("/detect/health").json()
    assert h["threshold"] == 0.6 and h["score_threshold"] == 0.6
    assert h["configured_score_threshold"] == 0.6 and h["default_score_threshold"] == 0.5
    assert h["env_score_threshold"] is None and h["threshold_source"] == "settings"
    doc = json.loads(
        (app.state.settings.data_dir / "detect_settings.json").read_text(encoding="utf-8")
    )
    assert doc["score_threshold"] == 0.6

    # 边界 0.05 / 0.95 合法；其它字段保持
    assert api.put("/detect/settings", json={"score_threshold": 0.05}).json()["applied"]["score_threshold"] == 0.05
    assert api.put("/detect/settings", json={"score_threshold": 0.95}).json()["applied"]["score_threshold"] == 0.95
    assert api.put("/detect/settings", json={"score_threshold": 0.5}).json()["applied"]["score_threshold"] == 0.5

    # 非法阈值 → 422 且不改 state（PUT 里其它字段也一起校验；这里只传非法阈值）
    before = api.get("/detect/settings").json()["settings"]
    for bad in (0.049, 0.951, 0.04, 0.96, 0, 1, -0.1, True, "0.5", None, [0.5], {"v": 0.5}):
        res = api.put("/detect/settings", json={"score_threshold": bad})
        assert res.status_code == 422, (bad, res.status_code, res.text)
        assert res.json().get("code") == "DETECT_SETTINGS_INVALID", (bad, res.text)
    assert api.get("/detect/settings").json()["settings"] == before


def test_settings_score_threshold_old_file_defaults_to_0_5(tmp_path: Path):
    """旧 detect_settings.json（无 score_threshold）→ 0.5（不是旧 0.3）；非法落盘值也回默认 0.5。"""
    ws = tmp_path / "old-thr"
    ws.mkdir()
    path = ws / "detect_settings.json"
    path.write_text(
        json.dumps({"version": 2, "device": "cpu", "cpu_threads": None, "concurrency": 1}),
        encoding="utf-8",
    )
    app = create_app(data_dir=ws)
    api = Asgi(app)
    try:
        b = api.get("/detect/settings").json()
        assert b["settings"]["score_threshold"] == 0.5
        assert app.state.detector.score_threshold == 0.5
        h = api.get("/detect/health").json()
        assert h["threshold"] == 0.5 and h["score_threshold"] == 0.5
    finally:
        close_app(app)

    # 落盘值越界/非法 → 夹回默认 0.5（不崩）
    for bad_value in (0.99, 0.01, -1, "x", True, None):
        path.write_text(
            json.dumps(
                {"version": 2, "device": "cpu", "cpu_threads": None, "concurrency": 1, "score_threshold": bad_value}
            ),
            encoding="utf-8",
        )
        s = ds.DetectSettingsStore(ws)
        s.ensure_loaded()
        assert s.get()["score_threshold"] == 0.5, bad_value

    # 合法落盘值保留
    path.write_text(
        json.dumps(
            {"version": 2, "device": "cpu", "cpu_threads": None, "concurrency": 1, "score_threshold": 0.62}
        ),
        encoding="utf-8",
    )
    s = ds.DetectSettingsStore(ws)
    s.ensure_loaded()
    assert s.get()["score_threshold"] == 0.62


def test_settings_score_threshold_env_override(tmp_path: Path, monkeypatch):
    """env MOEFLOW_DETECT_THRESHOLD 合法时覆盖 settings；非法 env 忽略（回默认 0.5）。"""
    monkeypatch.setenv("MOEFLOW_DETECT_THRESHOLD", "0.6")
    app = create_app(data_dir=tmp_path / "ws-env")
    api = Asgi(app)
    try:
        h = api.get("/detect/health").json()
        assert h["threshold"] == 0.6 and h["score_threshold"] == 0.6
        assert h["env_score_threshold"] == 0.6 and h["threshold_source"] == "env"
        assert h["configured_score_threshold"] == 0.5 and h["default_score_threshold"] == 0.5
        assert app.state.detector.score_threshold == 0.6
        b = api.get("/detect/settings").json()
        assert b["settings"]["score_threshold"] == 0.5  # 保存值仍是 settings 的
        assert b["applied"]["score_threshold"] == 0.6  # 生效值 = env
        # PUT 仍保存，但 env 优先 → applied 不变
        r = api.put("/detect/settings", json={"score_threshold": 0.7}).json()
        assert r["settings"]["score_threshold"] == 0.7
        assert r["applied"]["score_threshold"] == 0.6
        assert app.state.detector.configured_score_threshold == 0.7
        assert app.state.detector.score_threshold == 0.6
    finally:
        close_app(app)

    # 非法 env（越界/非数字）→ 忽略，回 settings/默认 0.5
    for bad_env in ("1.2", "0.01", "abc", ""):
        monkeypatch.setenv("MOEFLOW_DETECT_THRESHOLD", bad_env)
        det = ComicDetector(tmp_path / "no-model.onnx")
        d = det.describe()
        assert d["threshold"] == 0.5 and d["score_threshold"] == 0.5, bad_env
        assert d["env_score_threshold"] is None and d["threshold_source"] == "settings"


# ===========================================================================
# 3. device_options / effective_device / provider_chain（纯函数，多 provider 组合）
# ===========================================================================
def test_device_options_and_provider_chains_pure():
    cpu_only = ["CPUExecutionProvider"]
    opts = ds.device_options(cpu_only)
    assert [o["id"] for o in opts] == ["auto", "cpu", "dml"]  # round9：NPU 已移除
    assert {o["id"]: o["available"] for o in opts} == {"auto": True, "cpu": True, "dml": False}
    assert all(o["reason"] for o in opts if o["id"] == "dml")
    assert ds.effective_device_for("auto", cpu_only) == "cpu"
    assert ds.provider_chain_for("auto", cpu_only) == ["CPUExecutionProvider"]
    assert ds.provider_chain_for("dml", cpu_only) == ["CPUExecutionProvider"]

    # task-246：CUDA 选项已移除（即使 ORT 有 CUDA EP 也不选它 / 不在 device_options）
    cuda_only = ["CUDAExecutionProvider", "CPUExecutionProvider"]
    assert "cuda" not in [o["id"] for o in ds.device_options(cuda_only)]
    assert ds.effective_device_for("auto", cuda_only) == "cpu"
    assert ds.provider_chain_for("auto", cuda_only) == ["CPUExecutionProvider"]
    assert ds.effective_device_for("cuda", cuda_only) == "cpu"
    assert "cuda" not in ds.DEVICE_IDS

    dml = ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert ds.effective_device_for("auto", dml) == "dml"
    assert ds.provider_chain_for("auto", dml) == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert ds.provider_chain_for("dml", dml) == ["DmlExecutionProvider", "CPUExecutionProvider"]

    # round9：NPU 已从框选设置移除 —— 即使 ORT 有 QNN / OpenVINO EP：
    # 设备选项没有 npu；auto 只走 dml→cpu（都不选 NPU）；auto 链不含 NPU EP。
    qnn = ["QNNExecutionProvider", "CPUExecutionProvider"]
    ov = ["OpenVINOExecutionProvider", "CPUExecutionProvider"]
    both = ["QNNExecutionProvider", "OpenVINOExecutionProvider", "CPUExecutionProvider"]
    assert "npu" not in ds.DEVICE_IDS
    for providers in (qnn, ov, both):
        assert [o["id"] for o in ds.device_options(providers)] == ["auto", "cpu", "dml"]
        assert ds.effective_device_for("auto", providers) == "cpu"
        assert ds.provider_chain_for("auto", providers) == ["CPUExecutionProvider"]
        auto_opt = ds.device_options(providers)[0]
        assert auto_opt["available"] is True and "NPU" not in auto_opt["description"]

    # DML 存在时 auto 走 DML（即便 NPU EP 也可用）；auto 绝不选 NPU。
    dml_npu = ["DmlExecutionProvider", "OpenVINOExecutionProvider", "CPUExecutionProvider"]
    assert ds.effective_device_for("auto", dml_npu) == "dml"
    assert ds.provider_chain_for("auto", dml_npu) == ["DmlExecutionProvider", "CPUExecutionProvider"]

    # 休眠内部能力（正常设置路径不可达）：只有显式 device="npu" 才进入 NPU 链并带 provider options
    # （OpenVINO 显式 device_type=NPU；只装 QNN 走 backend_path=qnn；无 NPU EP → CPU 兜底）。
    assert ds.effective_device_for("npu", ov) == "npu"
    assert ds.provider_chain_for("npu", ov) == [("OpenVINOExecutionProvider", {"device_type": "NPU"}), "CPUExecutionProvider"]
    assert ds.provider_chain_for("npu", both) == [("OpenVINOExecutionProvider", {"device_type": "NPU"}), "CPUExecutionProvider"]
    assert ds.provider_chain_for("npu", qnn) == [("QNNExecutionProvider", {"backend_path": "qnn"}), "CPUExecutionProvider"]
    assert ds.provider_chain_for("npu", dml) == ["CPUExecutionProvider"]
    assert ds.effective_device_for("auto", []) == "cpu"
    assert ds.effective_device_from_session_providers(["DmlExecutionProvider", "CPUExecutionProvider"]) == "dml"
    assert ds.effective_device_from_session_providers(["CPUExecutionProvider"]) == "cpu"
    assert ds.effective_device_for("bogus", dml) == "cpu"


# ===========================================================================
# 4. 动态 providers：GET/PUT 按 onnxruntime 可用 EP 变化（mock ORT）
# ===========================================================================
def test_settings_follow_available_providers_dynamically(api: Asgi, app, monkeypatch):
    """round9：设备选项动态随 ORT providers 变，但 NPU 不再出现在框选设置里；auto 只走 dml→cpu。"""
    # 只有 QNN（NPU EP）+ CPU：没有 dml → auto 回落 cpu；选项仍只有 auto/cpu/dml。
    install_fake_ort(monkeypatch, ["QNNExecutionProvider", "CPUExecutionProvider"])
    b = api.get("/detect/settings").json()
    assert "QNNExecutionProvider" in b["providers"]
    opts = {o["id"]: o for o in b["device_options"]}
    assert [o["id"] for o in b["device_options"]] == ["auto", "cpu", "dml"]
    assert "npu" not in opts and "cuda" not in opts
    assert opts["dml"]["available"] is False
    assert b["effective_device"] == "cpu"  # auto 不再选 NPU
    assert b["applied"]["device"] == "auto"
    auto = api.put("/detect/settings", json={"device": "auto", "cpu_threads": 3}).json()
    assert auto["settings"]["device"] == "auto" and auto["effective_device"] == "cpu"
    assert auto["applied"]["threads"] == 3 and app.state.detector.device == "auto"

    # PUT device="npu"：选项已移除 → 422 DETECT_SETTINGS_INVALID（不再接受 NPU；不是“设备不可用”）
    res = api.put("/detect/settings", json={"device": "npu"})
    assert res.status_code == 422 and res.json()["code"] == "DETECT_SETTINGS_INVALID"
    assert api.get("/detect/settings").json()["settings"]["device"] == "auto"
    # dml 不可用 → 422
    res = api.put("/detect/settings", json={"device": "dml"})
    assert res.status_code == 422 and res.json()["code"] == "DETECT_DEVICE_UNAVAILABLE"
    # task-246：旧 cuda 选项不再接受 → 422 DETECT_SETTINGS_INVALID
    res = api.put("/detect/settings", json={"device": "cuda"})
    assert res.status_code == 422 and res.json()["code"] == "DETECT_SETTINGS_INVALID"

    # 换机器/换 EP 列表：DML 变可用 + NPU EP 仍在 → auto 只选 dml（不选 NPU）；显式 dml 保留
    install_fake_ort(monkeypatch, ["DmlExecutionProvider", "QNNExecutionProvider", "CPUExecutionProvider"])
    b3 = api.get("/detect/settings").json()
    opts3 = {o["id"]: o for o in b3["device_options"]}
    assert "npu" not in opts3 and opts3["dml"]["available"] is True
    assert b3["settings"]["device"] == "auto" and b3["effective_device"] == "dml"
    b4 = api.put("/detect/settings", json={"device": "dml"}).json()
    assert b4["settings"]["device"] == "dml" and b4["effective_device"] == "dml"
    b5 = api.put("/detect/settings", json={"device": "auto"}).json()
    assert b5["settings"]["device"] == "auto" and b5["effective_device"] == "dml"


# ===========================================================================
# 5. 持久化 / 坏文件回退 / 字段非法夹回
# ===========================================================================
def test_settings_persist_and_corrupt_and_clamp(tmp_path: Path):
    ws = tmp_path / "det-power"
    app1 = create_app(data_dir=ws)
    api1 = Asgi(app1)
    try:
        r = api1.put("/detect/settings", json={"device": "cpu", "cpu_threads": 2, "concurrency": 3})
        assert r.status_code == 200, r.text
    finally:
        close_app(app1)
    assert (ws / "detect_settings.json").is_file()

    app2 = create_app(data_dir=ws)
    api2 = Asgi(app2)
    try:
        b = api2.get("/detect/settings").json()
        assert b["settings"] == {"device": "cpu", "cpu_threads": 2, "concurrency": 3, "score_threshold": 0.5}
        assert app2.state.detector.device == "cpu" and app2.state.detector.threads == 2
        assert app2.state.detect_tasks.concurrency == 3
        assert b["applied"]["threads"] == 2 and b["applied"]["concurrency"] == 3
        assert api2.get("/detect/health").json()["concurrency"] == 3
    finally:
        close_app(app2)

    # 坏 JSON → 备份 .corrupt + 回退默认
    ws2 = tmp_path / "det-bad"
    ws2.mkdir()
    bad = "{ broken !!!"
    (ws2 / "detect_settings.json").write_text(bad, encoding="utf-8")
    app3 = create_app(data_dir=ws2)
    api3 = Asgi(app3)
    try:
        b = api3.get("/detect/settings").json()
        assert b["settings"] == {"device": "auto", "cpu_threads": None, "concurrency": 1, "score_threshold": 0.5}
        assert b["effective_device"] == "cpu"
        assert (ws2 / "detect_settings.json.corrupt").read_text(encoding="utf-8") == bad
        recovered = json.loads((ws2 / "detect_settings.json").read_text(encoding="utf-8"))
        assert recovered == {
            "version": 3,
            "device": "auto",
            "cpu_threads": None,
            "concurrency": 1,
            "score_threshold": 0.5,
        }
        # 回退后可正常 PUT
        assert api3.put("/detect/settings", json={"concurrency": 2}).status_code == 200
    finally:
        close_app(app3)

    # 字段值非法（旧机器留下的 cuda —— task-246 已移除该选项 / 越界值）→ 不崩：device 回落默认 auto、threads/concurrency 夹回默认
    ws3 = tmp_path / "det-det-clamp"
    ws3.mkdir()
    (ws3 / "detect_settings.json").write_text(
        json.dumps({"version": 1, "device": "cuda", "cpu_threads": 999, "concurrency": 99}),
        encoding="utf-8",
    )
    app4 = create_app(data_dir=ws3)
    api4 = Asgi(app4)
    try:
        b = api4.get("/detect/settings").json()
        assert b["settings"] == {
            "device": "auto",
            "cpu_threads": None,
            "concurrency": 1,
            "score_threshold": 0.5,
        }
        # v1 → v3：旧 cuda 不在 DEVICE_IDS → 回落 auto，version 升 3 写回
        written4 = json.loads((ws3 / "detect_settings.json").read_text(encoding="utf-8"))
        assert written4["version"] == 3 and written4["device"] == "auto"
        assert b["effective_device"] == ds.effective_device_for("auto", b["providers"])
        assert app4.state.detector.threads == max(1, os.cpu_count() or 1)
        # 可正常改回 cpu
        assert api4.put("/detect/settings", json={"device": "cpu"}).status_code == 200
    finally:
        close_app(app4)


def test_settings_v1_v2_cpu_migrates_to_auto_and_v3_cpu_stays(tmp_path: Path):
    """task-240：v<3 的 device=cpu 是旧默认 → 迁移成 auto 并写回 v3；v3 的 cpu 是显式选择 → 保留。"""
    ws = tmp_path / "migrate"
    ws.mkdir()
    path = ws / "detect_settings.json"
    path.write_text(
        json.dumps({"version": 1, "device": "auto", "cpu_threads": None, "concurrency": 1}),
        encoding="utf-8",
    )
    store = ds.DetectSettingsStore(ws)
    store.ensure_loaded()
    assert store.get() == {
        "device": "auto",
        "cpu_threads": None,
        "concurrency": 1,
        "score_threshold": 0.5,
    }
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written == {
        "version": 3,
        "device": "auto",
        "cpu_threads": None,
        "concurrency": 1,
        "score_threshold": 0.5,
    }

    # v2 的 device=cpu 是旧默认 → auto 并写回 v3
    path.write_text(
        json.dumps({"version": 2, "device": "cpu", "cpu_threads": 4, "concurrency": 2}),
        encoding="utf-8",
    )
    store2 = ds.DetectSettingsStore(ws)
    store2.ensure_loaded()
    assert store2.get() == {
        "device": "auto",
        "cpu_threads": 4,
        "concurrency": 2,
        "score_threshold": 0.5,
    }
    assert json.loads(path.read_text(encoding="utf-8"))["device"] == "auto"
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 3

    # v2 的 auto / dml 偏好保留，只升 version
    for legacy_device in ("auto", "dml"):
        path.write_text(
            json.dumps({"version": 2, "device": legacy_device, "cpu_threads": None, "concurrency": 1}),
            encoding="utf-8",
        )
        s = ds.DetectSettingsStore(ws)
        s.ensure_loaded()
        assert s.get()["device"] == legacy_device
        assert json.loads(path.read_text(encoding="utf-8"))["version"] == 3

    # round9：v2 / v3 的旧 NPU 偏好 → auto（框选已移除 NPU），写回清理、不再以 NPU 生效
    for npu_version in (2, 3):
        path.write_text(
            json.dumps({"version": npu_version, "device": "npu", "cpu_threads": 2, "concurrency": 1}),
            encoding="utf-8",
        )
        sn = ds.DetectSettingsStore(ws)
        sn.ensure_loaded()
        assert sn.get()["device"] == "auto" and sn.get()["cpu_threads"] == 2
        written_npu = json.loads(path.read_text(encoding="utf-8"))
        assert written_npu["device"] == "auto" and written_npu["version"] == 3

    # task-246：v2 的旧 cuda 偏好 → 回落默认 auto（选项已删）；仍升 version 3 写回
    path.write_text(
        json.dumps({"version": 2, "device": "cuda", "cpu_threads": None, "concurrency": 1}),
        encoding="utf-8",
    )
    sc = ds.DetectSettingsStore(ws)
    sc.ensure_loaded()
    assert sc.get()["device"] == "auto"
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 3

    # v3 明确选 cpu → 保持 cpu（不迁移）
    path.write_text(
        json.dumps({"version": 3, "device": "cpu", "cpu_threads": 2, "concurrency": 1}),
        encoding="utf-8",
    )
    s3 = ds.DetectSettingsStore(ws)
    s3.ensure_loaded()
    assert s3.get()["device"] == "cpu"
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 3

    # 无 version 字段的老文件按 v1 处理（auto → auto，写 v3）
    path.write_text(json.dumps({"device": "auto"}), encoding="utf-8")
    s = ds.DetectSettingsStore(ws)
    s.ensure_loaded()
    assert s.get()["device"] == "auto"
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 3


def test_legacy_saved_npu_setting_falls_back_to_auto_without_npu(tmp_path: Path, monkeypatch):
    """round9：task-290 旧保存 device="npu" → 安全回落 auto（写回清理），不报错、不以 NPU 生效。

    即使 ORT 报告有 NPU EP（QNN/OpenVINO），auto 也只走 dml→cpu；PUT npu 不再接受。
    """
    ws = tmp_path / "legacy-npu"
    ws.mkdir()
    path = ws / "detect_settings.json"
    path.write_text(
        json.dumps(
            {"version": 3, "device": "npu", "cpu_threads": 2, "concurrency": 2, "score_threshold": 0.55}
        ),
        encoding="utf-8",
    )
    app = create_app(data_dir=ws)
    api = Asgi(app)
    try:
        # 读入即回落 auto 并写回清理；其它字段保留
        assert json.loads(path.read_text(encoding="utf-8")) == {
            "version": 3,
            "device": "auto",
            "cpu_threads": 2,
            "concurrency": 2,
            "score_threshold": 0.55,
        }
        assert app.state.detector.device == "auto" and app.state.detector.threads == 2
        assert app.state.detect_tasks.concurrency == 2

        # 即使 ORT 有 NPU EP：设备选项无 npu；auto 生效 cpu（不是 npu），applied.device 是 auto
        install_fake_ort(
            monkeypatch, ["OpenVINOExecutionProvider", "QNNExecutionProvider", "CPUExecutionProvider"]
        )
        b = api.get("/detect/settings").json()
        assert b["settings"] == {
            "device": "auto",
            "cpu_threads": 2,
            "concurrency": 2,
            "score_threshold": 0.55,
        }
        assert [o["id"] for o in b["device_options"]] == ["auto", "cpu", "dml"]
        assert b["effective_device"] == "cpu"
        assert b["applied"]["device"] == "auto"

        # 显式 PUT npu / NPU → 422 DETECT_SETTINGS_INVALID；设置保持 auto
        for bad in ("npu", "NPU"):
            res = api.put("/detect/settings", json={"device": bad})
            assert res.status_code == 422, res.text
            assert res.json()["code"] == "DETECT_SETTINGS_INVALID", res.text
        assert api.get("/detect/settings").json()["settings"]["device"] == "auto"

        # 正常 PUT 其它字段仍工作，落盘 device 仍 auto
        assert api.put("/detect/settings", json={"concurrency": 3}).status_code == 200
        written = json.loads(path.read_text(encoding="utf-8"))
        assert written["device"] == "auto" and written["concurrency"] == 3
    finally:
        close_app(app)


def test_settings_store_set_never_persists_retired_device(tmp_path: Path):
    """round9：即使内部误传 npu / cuda，store.set 也回落 auto 再落盘（不写 NPU）。"""
    store = ds.DetectSettingsStore(tmp_path / "detect-store-retired")
    for bad in ("npu", "NPU", "cuda"):
        saved = store.set({**ds.DEFAULT_SETTINGS, "device": bad})
        assert saved["device"] == "auto", bad
        disk = json.loads((tmp_path / "detect-store-retired" / "detect_settings.json").read_text(encoding="utf-8"))
        assert disk["device"] == "auto", bad


def test_app_startup_migrates_demo_like_v1_auto(tmp_path: Path):
    """整个 app 启动路径：v1 auto 的旧工作区（.demo 同款）→ auto 并写回 v3（本单测 CPU-only → effective cpu）。"""
    ws = tmp_path / "legacy-ws"
    ws.mkdir()
    (ws / "detect_settings.json").write_text(
        json.dumps({"version": 1, "device": "auto", "cpu_threads": None, "concurrency": 1}),
        encoding="utf-8",
    )
    app = create_app(data_dir=ws)
    api = Asgi(app)
    try:
        b = api.get("/detect/settings").json()
        assert b["settings"] == {"device": "auto", "cpu_threads": None, "concurrency": 1, "score_threshold": 0.5}
        assert b["effective_device"] == "cpu"
        assert app.state.detector.device == "auto"
        assert app.state.detector.threads == max(1, os.cpu_count() or 1)
        assert json.loads((ws / "detect_settings.json").read_text(encoding="utf-8")) == {
            "version": 3,
            "device": "auto",
            "cpu_threads": None,
            "concurrency": 1,
            "score_threshold": 0.5,
        }
    finally:
        close_app(app)


# ===========================================================================
# 6. 引擎：apply_settings → providers 链 / intra_op_num_threads / 会话重建 / 回退
# ===========================================================================
def test_engine_apply_settings_providers_and_threads(tmp_path: Path, monkeypatch):
    # task-246：CUDA 选项已移除 → 用 DML 作为「可用 GPU」的引擎级场景
    fake = install_fake_ort(monkeypatch, ["DmlExecutionProvider", "CPUExecutionProvider"])
    model = tmp_path / "m.onnx"
    model.write_bytes(b"fake-onnx")

    det = ComicDetector(model)
    d0 = det.describe()
    assert d0["device"] == "cpu" and d0["effective_device"] == "cpu"
    assert d0["providers"] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert d0["threads"] == max(1, os.cpu_count() or 1)
    assert d0["loaded"] is False
    assert d0["threshold"] == 0.5 and d0["score_threshold"] == 0.5
    assert d0["default_score_threshold"] == 0.5

    det.apply_settings(device="dml", threads=3)
    s1 = det._ensure_session()
    assert len(fake.sessions) == 1
    assert fake.sessions[0]["providers"] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert fake.sessions[0]["threads"] == 3
    assert fake.sessions[0]["inter"] == 1
    assert fake.sessions[0]["execution_mode"] == 1  # ORT_SEQUENTIAL（bench 同款）
    d1 = det.describe()
    assert d1["device"] == "dml" and d1["effective_device"] == "dml" and d1["threads"] == 3
    assert d1["loaded"] is True and d1["session_providers"] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert d1["device_fallback_reason"] is None
    # 同设置再 apply → 不重建 session
    det.apply_settings(device="dml", threads=3)
    assert det._ensure_session() is s1 and len(fake.sessions) == 1

    # 切 cpu + 线程 2 → 丢弃旧 session，下次重建 CPU-only
    det.apply_settings(device="cpu", threads=2)
    d2 = det.describe()
    assert d2["loaded"] is False and d2["effective_device"] == "cpu" and d2["threads"] == 2
    s2 = det._ensure_session()
    assert s2 is not s1 and len(fake.sessions) == 2
    assert fake.sessions[1]["providers"] == ["CPUExecutionProvider"]
    assert fake.sessions[1]["threads"] == 2
    assert det.describe()["effective_device"] == "cpu"

    # 休眠内部能力（正常设置路径不可达）：显式直调 apply_settings(device="npu") 才走 NPU 严格模式。
    # fake 的 providers 没有 NPU EP：默认严格模式（MOEFLOW_NPU_STRICT 默认 1）→ 直接请求 CPU 链（不回退冒充 NPU），
    # session 实际 CPU → 抛错；describe 如实标 effective=cpu + 原因。设置页 / auto / 旧设置均不会传入 npu。
    det.apply_settings(device="npu", threads=2)
    import pytest as _pytest

    with _pytest.raises(RuntimeError, match="请求 NPU"):
        det._ensure_session()
    assert len(fake.sessions) == 3 and fake.sessions[2]["providers"] == ["CPUExecutionProvider"]
    d3 = det.describe()
    assert d3["device"] == "npu" and d3["effective_device"] == "cpu"
    assert d3["session_providers"] == []
    # 关闭严格模式（MOEFLOW_NPU_STRICT=0）→ 恢复旧行为：回退 CPU 并如实标 effective=cpu + fallback reason
    monkeypatch.setenv("MOEFLOW_NPU_STRICT", "0")
    s3 = det._ensure_session()
    assert len(fake.sessions) == 4 and fake.sessions[3]["providers"] == ["CPUExecutionProvider"]
    d3 = det.describe()
    assert d3["device"] == "npu" and d3["effective_device"] == "cpu"
    assert d3["session_providers"] == ["CPUExecutionProvider"]
    assert d3["device_fallback_reason"] and "npu" in d3["device_fallback_reason"] and "回退" in d3["device_fallback_reason"]
    assert s3 is not s2
    monkeypatch.delenv("MOEFLOW_NPU_STRICT", raising=False)

    # auto + threads=None → 自动线程 = 全部逻辑核；auto 选 dml
    det.apply_settings(device="auto", threads=None)
    assert det.threads == max(1, os.cpu_count() or 1)
    det._ensure_session()
    assert len(fake.sessions) == 5 and fake.sessions[4]["providers"][0] == "DmlExecutionProvider"
    assert fake.sessions[4]["threads"] == det.threads
    d4 = det.describe()
    assert d4["effective_device"] == "dml" and d4["device_fallback_reason"] is None

    # task-246：旧 cuda 设备名 → engine 归一化为默认 cpu（comic.detector 构造也不崩）
    det_cuda = ComicDetector(model, device="cuda")
    assert det_cuda.device == "cpu"


def test_engine_auto_never_selects_npu_even_when_npu_ep_available(tmp_path: Path, monkeypatch):
    """round9：auto 只按 DirectML → CPU，不选 NPU；NPU EP 可用也不进入 auto 链。"""
    model = tmp_path / "m.onnx"
    model.write_bytes(b"fake-onnx")

    # NPU 两个 EP 都在，甚至 fake 模拟“真能落在 NPU 上”：auto 仍只请求 CPU 链
    fake = install_fake_ort(
        monkeypatch,
        ["OpenVINOExecutionProvider", "QNNExecutionProvider", "CPUExecutionProvider"],
    )
    fake.npu_effective = True
    det = ComicDetector(model)
    det.apply_settings(device="auto", threads=2)
    det._ensure_session()
    assert fake.attempts == [["CPUExecutionProvider"]]
    assert fake.sessions[0]["providers"] == ["CPUExecutionProvider"]
    d = det.describe()
    assert d["device"] == "auto" and d["effective_device"] == "cpu"
    assert d["session_providers"] == ["CPUExecutionProvider"]
    assert d["device_fallback_reason"] is None

    # DML 存在时 auto 走 DML（NPU EP 同时可用也不影响）
    fake_dml = install_fake_ort(
        monkeypatch,
        ["DmlExecutionProvider", "OpenVINOExecutionProvider", "CPUExecutionProvider"],
    )
    fake_dml.npu_effective = True
    det_dml = ComicDetector(model)
    det_dml.apply_settings(device="auto", threads=2)
    det_dml._ensure_session()
    assert fake_dml.attempts[0][0] == "DmlExecutionProvider"
    assert "OpenVINOExecutionProvider" not in fake_dml.attempts[0]
    d_dml = det_dml.describe()
    assert d_dml["device"] == "auto" and d_dml["effective_device"] == "dml"


def test_engine_threshold_change_keeps_session_and_respects_env(tmp_path: Path, monkeypatch):
    """task-229：apply_settings(score_threshold=...) 只改阈值、不重建 session；env 优先；非法忽略。"""
    fake = install_fake_ort(monkeypatch, ["CPUExecutionProvider"])
    model = tmp_path / "m.onnx"
    model.write_bytes(b"fake-onnx")
    det = ComicDetector(model)
    assert det.score_threshold == 0.5 and det.configured_score_threshold == 0.5
    s1 = det._ensure_session()
    assert len(fake.sessions) == 1

    det.apply_settings(device="cpu", threads=det.threads, score_threshold=0.62)
    assert det.score_threshold == 0.62 and det.configured_score_threshold == 0.62
    assert det.describe()["score_threshold"] == 0.62
    assert det._ensure_session() is s1 and len(fake.sessions) == 1  # 阈值不重建 session

    # 非法阈值忽略（保持 0.62）
    det.apply_settings(device="cpu", threads=det.threads, score_threshold=1.5)
    assert det.score_threshold == 0.62

    # env 覆盖（合法 0.05–0.95）→ 生效值 = env；configured 仍保留
    monkeypatch.setenv("MOEFLOW_DETECT_THRESHOLD", "0.45")
    assert det.score_threshold == 0.45
    d = det.describe()
    assert d["threshold"] == 0.45 and d["score_threshold"] == 0.45
    assert d["configured_score_threshold"] == 0.62
    assert d["env_score_threshold"] == 0.45 and d["threshold_source"] == "env"
    assert det._ensure_session() is s1
    # 构造参数也能指定阈值（无 env 时生效）
    monkeypatch.delenv("MOEFLOW_DETECT_THRESHOLD", raising=False)
    assert ComicDetector(model, score_threshold=0.4).score_threshold == 0.4
    assert ComicDetector(model, score_threshold=9).score_threshold == 0.5  # 非法 → 默认


def test_engine_falls_back_to_cpu_when_provider_init_fails(tmp_path: Path, monkeypatch):
    fake = install_fake_ort(
        monkeypatch,
        ["DmlExecutionProvider", "CPUExecutionProvider"],
        fail_providers={"DmlExecutionProvider"},
    )
    model = tmp_path / "m.onnx"
    model.write_bytes(b"fake-onnx")
    det = ComicDetector(model)
    det.apply_settings(device="dml", threads=2)
    session = det._ensure_session()  # 不崩：DML 初始化失败 → CPU 兜底
    assert session is not None
    assert fake.attempts[0] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert fake.attempts[-1] == ["CPUExecutionProvider"]
    assert fake.sessions and fake.sessions[-1]["providers"] == ["CPUExecutionProvider"]
    d = det.describe()
    assert d["device"] == "dml" and d["effective_device"] == "cpu"
    assert d["session_providers"] == ["CPUExecutionProvider"]
    assert d["device_fallback_reason"] and ("DML" in d["device_fallback_reason"] or "dml" in d["device_fallback_reason"])

    # 没有可用非 CPU EP 时（仅 CPU providers）也不报错
    fake2 = install_fake_ort(monkeypatch, ["CPUExecutionProvider"])
    det2 = ComicDetector(model)
    det2.apply_settings(device="auto", threads=1)
    assert det2._ensure_session() is not None
    assert fake2.sessions[-1]["providers"] == ["CPUExecutionProvider"]
    assert det2.describe()["effective_device"] == "cpu"


def test_engine_rejects_non_rtdetr_model_inputs(tmp_path: Path, monkeypatch):
    """旧 comic_det_int8 模型（inputs 不是 images/orig_target_sizes）→ 清晰报错，不静默乱跑。"""
    install_fake_ort(
        monkeypatch, ["CPUExecutionProvider"], input_names=["images", "orig_target_sizes"]
    )
    # 先确认合法模型名不报错
    ok_model = tmp_path / "ok.onnx"
    ok_model.write_bytes(b"fake-onnx")
    assert ComicDetector(ok_model)._ensure_session() is not None

    legacy = install_fake_ort(monkeypatch, ["CPUExecutionProvider"], input_names=["input", "det"])
    bad_model = tmp_path / "legacy.onnx"
    bad_model.write_bytes(b"fake-onnx")
    det = ComicDetector(bad_model)
    with pytest.raises(RuntimeError, match="RT-DETRv2"):
        det._ensure_session()
    assert det.describe()["loaded"] is False
    # 没被当成「设备失败」去兜底重试：只尝试了 CPU 链一次
    assert legacy.attempts == [["CPUExecutionProvider"]]


def test_engine_skip_result_reports_effective_device(tmp_path: Path):
    # task-215：彩页不再跳过；只有过小页（<300px）会在跑模型前被跳过，不需要模型
    color = Image.new("RGB", (120, 160), (30, 180, 60))
    buf = io.BytesIO()
    color.save(buf, format="JPEG")
    det = ComicDetector(tmp_path / "no-model.onnx")
    result = det.detect_bytes(buf.getvalue())
    assert result["skipped"] == "too_small"
    assert result["boxes"] == []
    assert result["effective_device"] == "cpu"  # 默认 cpu
    assert result["model_kind"] == "rtdetr" and result["threshold"] == 0.5
    assert det.describe()["loaded"] is False  # 没有加载模型
    d = det.describe()
    assert "device" in d and d["effective_device"] == "cpu" and d["device"] in {"auto", "cpu", "dml"}


# ===========================================================================
# 7. 页级并发：DetectTaskManager（mock loader：记录最大并发 + 顺序 + 取消）
# ===========================================================================
def _pages(n: int) -> list[dict[str, object]]:
    return [{"file_id": f"f{i:02d}", "name": f"p{i}.png"} for i in range(n)]


def test_task_manager_concurrency_parallel_and_order():
    lock = threading.Lock()
    state = {"active": 0, "max_active": 0}

    def make_loader(delay: float):
        def loader(meta: dict[str, object]) -> dict[str, object]:
            with lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            time.sleep(delay)
            with lock:
                state["active"] -= 1
            return {
                "width": 100,
                "height": 200,
                "skipped": "",
                "boxes": [{"pixel": [1, 1, 5, 5], "vertices": [0.0] * 8, "confidence": 0.5}],
                "elapsed_ms": 1.0,
            }

        return loader

    mgr = DetectTaskManager(max_workers=1, concurrency=2)
    try:
        assert mgr.concurrency == 2
        st = mgr.submit(_pages(6), loader=make_loader(0.2))
        assert st.concurrency == 2
        final = _wait_task(mgr, st.task_id, timeout=15)
        assert final["status"] == STATUS_SUCCEEDED, final
        assert final["done"] == 6 and final["boxes_total"] == 6 and final["failed"] == 0 and final["skipped"] == 0
        assert final["progress"] == 1.0 and final["percent"] == 100.0
        # 并发度：2 路同时；6×0.2s 顺序要 ≥1.2s，2 路 ~0.6s
        assert state["max_active"] == 2, state
        assert final["elapsed_ms"] < 1150, final["elapsed_ms"]
        assert [p["file_id"] for p in final["pages"]] == [f"f{i:02d}" for i in range(6)], "结果按输入页顺序"
        assert final["concurrency"] == 2

        # concurrency=1 → 严格串行
        state.update(active=0, max_active=0)
        mgr.set_concurrency(1)
        assert mgr.concurrency == 1
        st1 = mgr.submit(_pages(3), loader=make_loader(0.05))
        final1 = _wait_task(mgr, st1.task_id, timeout=10)
        assert final1["status"] == STATUS_SUCCEEDED and final1["done"] == 3
        assert state["max_active"] == 1
        assert [p["file_id"] for p in final1["pages"]] == ["f00", "f01", "f02"]
        assert final1["concurrency"] == 1

        # set_concurrency 夹回 1..4；非数字 → 1
        assert mgr.set_concurrency(3) == 3 and mgr.concurrency == 3
        assert mgr.set_concurrency(0) == 1
        assert mgr.set_concurrency(99) == 4
        assert mgr.set_concurrency("2") == 2
        assert mgr.set_concurrency(None) == 1
    finally:
        mgr.shutdown(wait=True)


def test_task_manager_cancel_with_concurrency():
    mgr = DetectTaskManager(max_workers=1, concurrency=2)
    try:
        def loader(meta: dict[str, object]) -> dict[str, object]:
            time.sleep(0.15)
            return {"width": 10, "height": 10, "skipped": "", "boxes": [], "elapsed_ms": 1.0}

        st = mgr.submit(_pages(10), loader=loader)
        # 等第 1 页完成后取消（此刻另有 1 页在飞，其余排队）
        _wait(lambda: (mgr.get(st.task_id) or {}).get("done", 0) >= 1, timeout=8, interval=0.01)
        assert mgr.cancel(st.task_id) is True
        final = _wait_task(mgr, st.task_id, timeout=15)
        assert final["status"] == STATUS_CANCELLED, final
        assert final["done"] < 10, "取消后不应跑完所有页"
        assert final["done"] == len(final["pages"]) >= 1
        # 并发 2：取消后最多再完成「在飞 + 刚好被 worker 领到」的少量页，绝不跑完全部 10 页
        assert final["done"] <= 6, "取消后不应继续派发剩余页（并发 2 仅允许少量在飞页收尾）"
        assert all(p["status"] == "detected" for p in final["pages"])
        assert final["progress"] < 1.0
        assert final["concurrency"] == 2
    finally:
        mgr.shutdown(wait=True)


# ===========================================================================
# 8. 启动时从 detect_settings.json 应用（app 接线）+ /detect/tasks 旧接口不回归
# ===========================================================================
def test_app_startup_applies_saved_settings(tmp_path: Path):
    ws = tmp_path / "det-startup"
    ws.mkdir()
    (ws / "detect_settings.json").write_text(
        json.dumps({"version": 1, "device": "cpu", "cpu_threads": 2, "concurrency": 3}),
        encoding="utf-8",
    )
    app = create_app(data_dir=ws)
    api = Asgi(app)
    try:
        assert app.state.detector.device == "auto" and app.state.detector.threads == 2
        assert app.state.detect_tasks.concurrency == 3
        b = api.get("/detect/settings").json()
        assert b["settings"] == {"device": "auto", "cpu_threads": 2, "concurrency": 3, "score_threshold": 0.5}
        assert b["applied"] == {
            "device": "auto",
            "threads": 2,
            "concurrency": 3,
            "score_threshold": 0.5,
            "loaded": False,
            "session_providers": [],
            "cpu_allow_spinning": False,
            "fallback_reason": None,
        }
        h = api.get("/detect/health").json()
        assert h["device"] == "auto" and h["effective_device"] == "cpu" and h["concurrency"] == 3
        assert h["threads"] == 2
        assert h["threshold"] == 0.5 and h["score_threshold"] == 0.5
        # 旧 /detect/tasks 接口仍在
        assert api.get("/detect/tasks").status_code == 200
        assert api.get("/detect/tasks/det_nope").status_code == 404
        # 设置页不展示任务，但旧接口 (boxes) 保留（缺 file_id → 422）
        assert api.post("/detect/boxes", json={}).status_code == 422
    finally:
        close_app(app)


def test_app_startup_applies_saved_score_threshold(tmp_path: Path):
    """启动时把 detect_settings.json 的 score_threshold 应用到 detector（重启后仍生效）。"""
    ws = tmp_path / "det-startup-thr"
    ws.mkdir()
    (ws / "detect_settings.json").write_text(
        json.dumps(
            {"version": 2, "device": "cpu", "cpu_threads": 2, "concurrency": 1, "score_threshold": 0.58}
        ),
        encoding="utf-8",
    )
    app = create_app(data_dir=ws)
    api = Asgi(app)
    try:
        assert app.state.detector.score_threshold == 0.58
        assert app.state.detector.configured_score_threshold == 0.58
        b = api.get("/detect/settings").json()
        assert b["settings"]["score_threshold"] == 0.58
        assert b["applied"]["score_threshold"] == 0.58
        h = api.get("/detect/health").json()
        assert h["threshold"] == 0.58 and h["score_threshold"] == 0.58
        assert h["configured_score_threshold"] == 0.58
    finally:
        close_app(app)


# ===========================================================================
# 7. task-233：CPU detect 会话关闭 intra-op 线程池自旋（仅 CPU EP；DML/CUDA 不动）
# ===========================================================================
def test_cpu_session_disables_intra_op_spin(tmp_path: Path, monkeypatch):
    model = tmp_path / "m.onnx"
    model.write_bytes(b"fake-onnx")

    # CPU 会话：allow_spinning=0；describe() 如实标注
    fake = install_fake_ort(monkeypatch, ["DmlExecutionProvider", "CPUExecutionProvider"])
    det = ComicDetector(model, device="cpu", threads=4)
    assert det.describe()["cpu_allow_spinning"] is False
    det._ensure_session()
    s0 = fake.sessions[0]
    assert s0["providers"] == ["CPUExecutionProvider"]
    assert s0["config_entries"].get("session.intra_op.allow_spinning") == "0"
    assert s0["threads"] == 4

    # DML 会话：不设置 allow_spinning（DML 分支只关 mem_pattern）
    fake_dml = install_fake_ort(monkeypatch, ["DmlExecutionProvider", "CPUExecutionProvider"])
    det_dml = ComicDetector(model, device="dml", threads=4)
    det_dml._ensure_session()
    s_dml = fake_dml.sessions[0]
    assert s_dml["providers"][0] == "DmlExecutionProvider"
    assert "session.intra_op.allow_spinning" not in s_dml["config_entries"]
    assert s_dml["enable_mem_pattern"] is False

    # NPU 会话（非 CPU EP）：不设置 allow_spinning（task-246：CUDA 选项移除后改用 NPU）。
    # task-290：fake 需 npu_effective=True 且请求带 NPU 选项才返回 NPU providers（严格模式：请求 NPU 但会话
    # 实际不在 NPU 上 → 抛错不回退）。这里验证「真实 NPU 生效」的会话设置。
    fake_npu = install_fake_ort(monkeypatch, ["QNNExecutionProvider", "CPUExecutionProvider"])
    fake_npu.npu_effective = True
    det_npu = ComicDetector(model, device="npu", threads=4)
    det_npu._ensure_session()
    assert fake_npu.sessions[0]["providers"] == ["QNNExecutionProvider", "CPUExecutionProvider"]
    assert "session.intra_op.allow_spinning" not in fake_npu.sessions[0]["config_entries"]
    # 请求带 NPU 选项（显式 device_type=NPU / backend_path=qnn）
    req0 = fake_npu.attempts[0]
    assert isinstance(req0[0], tuple) and req0[0][0] == "QNNExecutionProvider" and req0[0][1].get("backend_path") == "qnn"

    # 默认线程数未改（task-233 复核：spin=0 后 24 线程仍最优/持平）
    assert ComicDetector(model).threads == max(1, os.cpu_count() or 1)
