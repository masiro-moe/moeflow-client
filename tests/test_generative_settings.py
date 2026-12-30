"""R31/R32：生成式修图模型算力设置（设备 / CPU 线程）+ 会话构建回退 + API。

覆盖：
* 设置存储（默认 / 落盘 / 坏文件恢复 / 宽松夹取）、PUT 校验错误码；
* R32 DirectML：FFC 的 5 维 MatMul 是根因；兼容模型 lama-manga_fp16_dml.onnx 可用时
  auto 默认走 DML + CPU 兜底；provider/兼容模型缺失或不兼容时 auto 走 CPU；显式 dml /
  env 解锁 / 运行期失败都安全回退 CPU，不阻断生成；
* CPU 线程数传入 ORT SessionOptions；会话缓存按设备/线程/模型区分，设置保存后清空；
* GET/PUT `/local/v1/export-browser/whiten/generative/settings` 与生成响应的 compute 字段。

不下载/不联网；真实模型推理只在 `test_runtime_dml_failure_retries_on_cpu_generation`
里用假 onnxruntime（返回固定数组）验证回退路径，不跑真实模型。
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from PIL import Image, ImageDraw

from moeflow_client import generative_settings as gs
from moeflow_client import whiten_generative
from moeflow_client.app import create_app

API = "/local/v1"


# ---------------------------------------------------------------------------
# 轻量 ASGI 客户端 / 夹具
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


@pytest.fixture(autouse=True)
def _reset_generative_runtime(monkeypatch):
    """每个用例重置进程内 DML 失败状态/会话缓存；默认不允许 env 解锁 DML。"""
    monkeypatch.delenv(gs.ENV_ALLOW_DML, raising=False)
    monkeypatch.setattr(whiten_generative, "_DML_RUNTIME_FAILURE", None)
    whiten_generative.clear_session_cache()
    yield
    whiten_generative.clear_session_cache()


@pytest.fixture
def app(tmp_path: Path, monkeypatch):
    monkeypatch.delenv(whiten_generative.ENV_MODEL, raising=False)
    application = create_app(data_dir=tmp_path / "ws")
    yield application
    try:
        application.state.detect_tasks.shutdown(wait=False)
        application.state.automation.shutdown(wait=False)
    except Exception:  # noqa: BLE001
        pass
    try:
        asyncio.run(application.state.proxy_client.aclose())
    except Exception:  # noqa: BLE001
        pass
    application.state.db.close()


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


# ---------------------------------------------------------------------------
# 假 onnxruntime：记录 providers / 线程 / 会话；可模拟 DML 初始化失败、静默回退、run 失败
# ---------------------------------------------------------------------------
class FakeOrt(types.ModuleType):
    def __init__(
        self,
        providers: list[str],
        *,
        fail_dml_init: bool = False,
        silent_dml_fallback: bool = False,
        dml_run_fails: bool = False,
    ):
        super().__init__("onnxruntime")
        self.__version__ = "1.24.4-fake"
        self.providers = list(providers)
        self.fail_dml_init = fail_dml_init
        self.silent_dml_fallback = silent_dml_fallback
        self.dml_run_fails = dml_run_fails
        self.attempts: list[list[str]] = []
        self.sessions: list[dict[str, Any]] = []
        self.GraphOptimizationLevel = types.SimpleNamespace(ORT_ENABLE_ALL=99)

    def get_available_providers(self) -> list[str]:
        return list(self.providers)

    def SessionOptions(self):
        return types.SimpleNamespace(
            intra_op_num_threads=0,
            graph_optimization_level=None,
        )

    def InferenceSession(self, path, sess_options=None, providers=None, **kw):
        chain = [str(p) for p in (providers or ["CPUExecutionProvider"])]
        self.attempts.append(chain)
        first = chain[0]
        if first == "DmlExecutionProvider" and self.fail_dml_init:
            raise RuntimeError("mock: DmlExecutionProvider init failed")
        actual = list(chain)
        if first == "DmlExecutionProvider" and self.silent_dml_fallback:
            actual = ["CPUExecutionProvider"]
        self.sessions.append(
            {
                "path": str(path),
                "requested_providers": chain,
                "providers": actual,
                "threads": getattr(sess_options, "intra_op_num_threads", 0),
            }
        )

        def run(*args, **kwargs):
            if "DmlExecutionProvider" in actual and self.dml_run_fails:
                raise UnicodeDecodeError("utf-8", b"\xb2", 0, 1, "invalid start byte")
            return [np.full((1, 3, 512, 512), 0.5, dtype=np.float32)]

        return types.SimpleNamespace(
            get_providers=lambda: list(actual),
            get_inputs=lambda: [types.SimpleNamespace(name="input")],
            run=run,
        )


def install_fake_ort(monkeypatch, providers: list[str], **kwargs) -> FakeOrt:
    fake = FakeOrt(providers, **kwargs)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    return fake


def _write_settings(data_dir: Path, payload: Any) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / gs.GENERATIVE_SETTINGS_FILE
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _write_models(root: Path, *, base: bool = True, dml: bool = True) -> tuple[Path, Path]:
    """在 root/models/lama-manga 下写假模型（只用于路径/发现逻辑，不加载）。"""
    model_dir = root / "models" / "lama-manga"
    model_dir.mkdir(parents=True, exist_ok=True)
    base_path = model_dir / whiten_generative.MODEL_FILENAME
    dml_path = model_dir / whiten_generative.MODEL_DML_FILENAME
    if base:
        base_path.write_bytes(b"fake-base-model")
    if dml:
        dml_path.write_bytes(b"fake-dml-model")
    return base_path, dml_path


def _gen_image(path: Path) -> str:
    """白页 + 高置信黑色字形块（供 generate_targets 跑一个真实 512 窗口）。"""
    img = Image.new("RGB", (600, 500), (255, 255, 255))
    dr = ImageDraw.Draw(img)
    dr.rectangle([150, 180, 179, 219], fill=(0, 0, 0))
    dr.rectangle([190, 180, 209, 219], fill=(0, 0, 0))
    dr.rectangle([150, 230, 209, 239], fill=(0, 0, 0))
    img.save(path, format="PNG")
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


# ===========================================================================
# 1. 设置存储 / 宽松解析 / 校验
# ===========================================================================
def test_store_defaults_persist_clamp_and_corrupt_recovery(tmp_path: Path):
    store = gs.GenerativeSettingsStore(tmp_path)
    assert store.get() == {"device": "auto", "cpu_threads": None}
    assert not store.path.exists()  # 仅读取不写盘

    saved = store.set({"device": "cpu", "cpu_threads": 3})
    assert saved == {"device": "cpu", "cpu_threads": 3}
    doc = json.loads(store.path.read_text(encoding="utf-8"))
    assert doc == {"version": gs.GENERATIVE_SETTINGS_VERSION, "device": "cpu", "cpu_threads": 3}
    assert gs.GenerativeSettingsStore(tmp_path).get() == {"device": "cpu", "cpu_threads": 3}

    # 宽松解析：非法 device → auto；越界/非法线程 → null；dml 是合法保存值（保留偏好）
    for raw, expected in [
        ({"device": "npu", "cpu_threads": 4}, {"device": "auto", "cpu_threads": 4}),
        ({"device": "GPU", "cpu_threads": 0}, {"device": "auto", "cpu_threads": None}),
        ({"device": "dml", "cpu_threads": 999}, {"device": "dml", "cpu_threads": None}),
        ({"device": "dml", "cpu_threads": True}, {"device": "dml", "cpu_threads": None}),
        ({"cpu_threads": "4"}, {"device": "auto", "cpu_threads": None}),
    ]:
        assert gs.GenerativeSettingsStore(tmp_path).set(raw) == expected

    # 坏文件：备份 .corrupt、回默认、重写合法文件；不崩溃
    store.path.write_text("{not-json", encoding="utf-8")
    recovered = gs.GenerativeSettingsStore(tmp_path)
    assert recovered.get() == {"device": "auto", "cpu_threads": None}
    assert recovered.recovered_from_corrupt
    backup = tmp_path / (gs.GENERATIVE_SETTINGS_FILE + ".corrupt")
    assert backup.is_file()
    assert json.loads(store.path.read_text(encoding="utf-8"))["device"] == "auto"


def test_validate_update_codes_ranges_and_availability(monkeypatch):
    cores = 8
    current = {"device": "auto", "cpu_threads": None}
    # CPU-only：dml 不可用；auto/cpu 可保存；线程 1..cores / null
    assert gs.validate_update({"device": "cpu"}, current, providers=["CPUExecutionProvider"], cpu_count_value=cores) == {
        "device": "cpu",
        "cpu_threads": None,
    }
    assert gs.validate_update(
        {"device": "auto", "cpu_threads": cores}, current, providers=["CPUExecutionProvider"], cpu_count_value=cores
    )["cpu_threads"] == cores
    assert gs.validate_update(
        {"cpu_threads": None}, {"device": "cpu", "cpu_threads": 4}, providers=["CPUExecutionProvider"], cpu_count_value=cores
    ) == {"device": "cpu", "cpu_threads": None}

    # CPU-only：dml 不可用
    with pytest.raises(gs.GenerativeSettingsError) as exc:
        gs.validate_update({"device": "dml"}, current, providers=["CPUExecutionProvider"], cpu_count_value=cores)
    assert exc.value.code == "GENERATIVE_DEVICE_UNAVAILABLE"
    # R32：DML provider + 兼容模型（默认可用）→ 可选
    assert gs.validate_update(
        {"device": "dml"}, current, providers=["DmlExecutionProvider", "CPUExecutionProvider"], cpu_count_value=cores
    )["device"] == "dml"
    # 兼容模型缺失 → 422（即使 provider 存在）
    with pytest.raises(gs.GenerativeSettingsError) as exc:
        gs.validate_update(
            {"device": "dml"},
            current,
            providers=["DmlExecutionProvider", "CPUExecutionProvider"],
            cpu_count_value=cores,
            dml_model_available=False,
        )
    assert exc.value.code == "GENERATIVE_DEVICE_UNAVAILABLE"
    assert whiten_generative.MODEL_DML_FILENAME in exc.value.message

    for bad in ("npu", "cuda", "GPU", None, 3, ""):
        with pytest.raises(gs.GenerativeSettingsError) as exc:
            gs.validate_update({"device": bad}, current, providers=["CPUExecutionProvider"], cpu_count_value=cores)
        assert exc.value.code == "GENERATIVE_SETTINGS_INVALID", bad
    for bad in (0, cores + 1, -1, True, "2", 2.5, [2]):
        with pytest.raises(gs.GenerativeSettingsError) as exc:
            gs.validate_update({"cpu_threads": bad}, current, providers=["CPUExecutionProvider"], cpu_count_value=cores)
        assert exc.value.code == "GENERATIVE_SETTINGS_INVALID", bad

    # 兼容性实测为 False 时：默认 422；env 解锁可选，且不改变 compatible 实测值
    monkeypatch.setattr(gs, "DML_LAMA_COMPATIBLE", False)
    with pytest.raises(gs.GenerativeSettingsError) as exc:
        gs.validate_update(
            {"device": "dml"}, current, providers=["DmlExecutionProvider", "CPUExecutionProvider"], cpu_count_value=cores
        )
    assert exc.value.code == "GENERATIVE_DEVICE_UNAVAILABLE"
    monkeypatch.setenv(gs.ENV_ALLOW_DML, "1")
    info = gs.dml_status(["DmlExecutionProvider", "CPUExecutionProvider"])
    assert info["available"] is True and info["compatible"] is False and info["source"] == "env"
    assert gs.validate_update(
        {"device": "dml"}, current, providers=["DmlExecutionProvider", "CPUExecutionProvider"], cpu_count_value=cores
    )["device"] == "dml"


def test_device_options_and_plan_default_to_dml_when_available_and_fallback_when_incompatible():
    providers = ["DmlExecutionProvider", "CPUExecutionProvider"]
    default_plan = gs.resolve_plan(gs.DEFAULT_SETTINGS, providers, cpu_count_value=8)
    assert default_plan["requested_device"] == "auto"
    assert default_plan["effective_device"] == "dml"  # R32：DML + 兼容模型 → auto 优先 GPU
    assert default_plan["providers"] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert default_plan["threads"] is None
    assert "DirectML" in default_plan["effective_reason"]

    opts = gs.device_options(providers)
    assert [o["id"] for o in opts] == ["auto", "cpu", "dml"]
    assert opts[0]["available"] is True and "GPU" in opts[0]["label"]
    assert opts[1]["available"] is True
    assert opts[2]["available"] is True

    # 显式 dml 保存值 → 生效 DML（CPU 兜底）
    dml_plan = gs.resolve_plan({"device": "dml", "cpu_threads": 3}, providers, cpu_count_value=8)
    assert dml_plan["requested_device"] == "dml" and dml_plan["effective_device"] == "dml"
    assert dml_plan["providers"] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert dml_plan["fallback_reason"] is None
    assert dml_plan["threads"] == 3

    # 实测不兼容（如未来回退 DML_LAMA_COMPATIBLE=False）→ auto CPU、dml 不可用、显式 dml 回退
    incompatible = gs.dml_status(providers, compatible=False)
    assert incompatible["available"] is False and incompatible["source"] == "incompatible"
    fallback_plan = gs.resolve_plan({"device": "auto"}, providers, dml=incompatible, cpu_count_value=8)
    assert fallback_plan["effective_device"] == "cpu"
    assert fallback_plan["providers"] == ["CPUExecutionProvider"]
    dml_plan = gs.resolve_plan({"device": "dml", "cpu_threads": 3}, providers, dml=incompatible, cpu_count_value=8)
    assert dml_plan["requested_device"] == "dml" and dml_plan["effective_device"] == "cpu"
    assert dml_plan["providers"] == ["CPUExecutionProvider"]
    assert dml_plan["fallback_reason"] and "DirectML" in dml_plan["fallback_reason"]
    assert dml_plan["threads"] == 3

    # 兼容模型缺失 → auto CPU，dml 不可用且原因带文件名
    missing = gs.dml_status(providers, model_available=False)
    assert missing["available"] is False and missing["source"] == "model_missing"
    assert whiten_generative.MODEL_DML_FILENAME in missing["reason"]
    missing_plan = gs.resolve_plan({"device": "auto"}, providers, dml=missing, cpu_count_value=8)
    assert missing_plan["effective_device"] == "cpu"
    assert gs.device_options(providers, dml=missing)[2]["available"] is False

    # CPU-only 机器：dml 不可用原因是缺 provider
    assert "DmlExecutionProvider" in gs.dml_status(["CPUExecutionProvider"])["reason"]
    # 实测兼容（或 env 解锁）时 auto 优先 DML，且链末尾 CPU 兜底
    plan = gs.resolve_plan({"device": "auto"}, providers, dml=gs.dml_status(providers, compatible=True), cpu_count_value=8)
    assert plan["effective_device"] == "dml"
    assert plan["providers"] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert gs.resolve_plan({"device": "cpu"}, providers, dml=gs.dml_status(providers, compatible=True))["effective_device"] == "cpu"


def test_resolve_threads_bounds():
    assert gs.resolve_threads(None, 8) is None
    assert gs.resolve_threads(3, 8) == 3
    assert gs.resolve_threads(0, 8) == 1
    assert gs.resolve_threads(99, 8) == 8
    assert gs.resolve_threads("bad", 8) is None  # type: ignore[arg-type]


# ===========================================================================
# 2. 会话构建：CPU 线程 / 缓存 / DML 回退
# ===========================================================================
def test_auto_default_uses_dml_session_with_compat_model(tmp_path: Path, monkeypatch):
    """R32：auto + DML provider + 兼容模型 → 用 dml 变体建 DML 会话（CPU 兜底）。"""
    fake = install_fake_ort(monkeypatch, ["DmlExecutionProvider", "CPUExecutionProvider"])
    monkeypatch.delenv(whiten_generative.ENV_MODEL, raising=False)
    client_root = tmp_path / "client"
    monkeypatch.setattr(whiten_generative, "_client_root", lambda: client_root)
    base, dml = _write_models(client_root)
    data_dir = tmp_path / "data"

    assert whiten_generative.dml_model_available(data_dir) is True
    info = whiten_generative.model_info(data_dir)
    assert info["available"] is True and info["dml_available"] is True
    assert info["file"] == whiten_generative.MODEL_FILENAME
    assert info["dml"]["file"] == whiten_generative.MODEL_DML_FILENAME
    assert info["dml"]["available"] is True and info["dml"]["transform"]
    assert info["dml"]["size"] == dml.stat().st_size and len(info["dml"]["sha256"]) == 64

    bundle = whiten_generative._get_session(base, data_dir=data_dir)
    meta = bundle["meta"]
    assert meta["requested_device"] == "auto"
    assert meta["effective_device"] == "dml"
    assert meta["session_providers"] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert meta["fallback_reason"] is None
    assert Path(meta["model_path"]) == dml.resolve()
    assert meta["model_variant"] == "dml"
    assert fake.attempts == [["DmlExecutionProvider", "CPUExecutionProvider"]]
    assert Path(fake.sessions[0]["path"]) == dml.resolve()
    assert fake.sessions[0]["threads"] == 0  # auto：不设置 intra_op_num_threads
    assert whiten_generative.session_state()["effective_device"] == "dml"

    summary = whiten_generative.compute_summary(data_dir)
    assert summary["loaded"] is True and summary["effective_device"] == "dml"
    assert Path(summary["model_path"]) == dml.resolve()


def test_auto_falls_back_to_cpu_when_dml_compat_model_missing(tmp_path: Path, monkeypatch):
    """兼容模型缺失：auto 直接用 CPU（不尝试 DML、不打印回退错误）。"""
    fake = install_fake_ort(monkeypatch, ["DmlExecutionProvider", "CPUExecutionProvider"])
    monkeypatch.delenv(whiten_generative.ENV_MODEL, raising=False)
    client_root = tmp_path / "client"
    monkeypatch.setattr(whiten_generative, "_client_root", lambda: client_root)
    base, _ = _write_models(client_root, base=True, dml=False)
    data_dir = tmp_path / "data"

    plan = whiten_generative.runtime_plan(data_dir)
    assert plan["effective_device"] == "cpu"
    assert plan["dml"]["available"] is False and plan["dml"]["source"] == "model_missing"
    assert whiten_generative.MODEL_DML_FILENAME in plan["effective_reason"]

    bundle = whiten_generative._get_session(base, data_dir=data_dir)
    meta = bundle["meta"]
    assert meta["requested_device"] == "auto"
    assert meta["effective_device"] == "cpu"
    assert meta["session_providers"] == ["CPUExecutionProvider"]
    assert meta["fallback_reason"] is None
    assert Path(meta["model_path"]) == base.resolve()
    assert meta["model_variant"] == "cpu"
    assert fake.attempts == [["CPUExecutionProvider"]]
    assert fake.sessions[0]["threads"] == 0
    assert whiten_generative.session_state()["effective_device"] == "cpu"

    summary = whiten_generative.compute_summary(data_dir)
    assert summary["loaded"] is True and summary["effective_device"] == "cpu"


def test_cpu_threads_applied_and_session_cache_keyed_by_device_threads(tmp_path: Path, monkeypatch):
    fake = install_fake_ort(monkeypatch, ["CPUExecutionProvider"])
    model = tmp_path / "fake-lama.onnx"
    model.write_bytes(b"fake")
    store = gs.GenerativeSettingsStore(tmp_path)
    store.set({"device": "cpu", "cpu_threads": 4})

    first = whiten_generative._get_session(model, data_dir=tmp_path)
    assert first["meta"]["threads"] == 4
    assert fake.sessions[0]["threads"] == 4
    assert fake.sessions[0]["providers"] == ["CPUExecutionProvider"]

    # 相同设置命中缓存：不新建会话
    again = whiten_generative._get_session(model, data_dir=tmp_path)
    assert again["session"] is first["session"]
    assert len(fake.sessions) == 1

    # 线程数变化 → 不同 cache key → 重建会话；旧会话被替换（只保留一个）
    store.set({"device": "cpu", "cpu_threads": None})
    second = whiten_generative._get_session(model, data_dir=tmp_path)
    assert second["session"] is not first["session"]
    assert second["meta"]["threads"] is None
    assert fake.sessions[1]["threads"] == 0
    assert len(fake.sessions) == 2
    assert len(whiten_generative._SESSION_CACHE) == 1

    # 手动清空后重建
    whiten_generative.clear_session_cache()
    assert whiten_generative.session_state() is None
    third = whiten_generative._get_session(model, data_dir=tmp_path)
    assert third["session"] is not second["session"]
    assert len(fake.sessions) == 3


def test_explicit_dml_init_failure_falls_back_to_cpu_and_records_reason(tmp_path: Path, monkeypatch):
    fake = install_fake_ort(
        monkeypatch,
        ["DmlExecutionProvider", "CPUExecutionProvider"],
        fail_dml_init=True,
    )
    monkeypatch.setattr(gs, "DML_LAMA_COMPATIBLE", True)
    model = tmp_path / "fake-lama.onnx"
    model.write_bytes(b"fake")
    monkeypatch.setenv(whiten_generative.ENV_MODEL, str(model))
    gs.GenerativeSettingsStore(tmp_path).set({"device": "dml", "cpu_threads": 2})

    bundle = whiten_generative._get_session(model, data_dir=tmp_path)
    meta = bundle["meta"]
    assert meta["requested_device"] == "dml"
    assert meta["effective_device"] == "cpu"
    assert meta["fallback_reason"] and "DirectML" in meta["fallback_reason"]
    assert meta["session_providers"] == ["CPUExecutionProvider"]
    assert fake.attempts == [["DmlExecutionProvider", "CPUExecutionProvider"], ["CPUExecutionProvider"]]
    assert fake.sessions[0]["providers"] == ["CPUExecutionProvider"]  # 回退会话仍带线程设置
    assert fake.sessions[0]["threads"] == 2

    # 失败被记住：之后的 plan/summary 直接走 CPU，避免反复尝试
    plan = whiten_generative.runtime_plan(tmp_path)
    assert plan["effective_device"] == "cpu"
    assert plan["dml"]["available"] is False and plan["dml"]["source"] == "runtime_fallback"
    summary = whiten_generative.compute_summary(tmp_path)
    assert summary["loaded"] is True and summary["effective_device"] == "cpu"
    assert summary["fallback_reason"]
    assert "DirectML" in summary["effective_reason"]

    # 下一次取会话不再请求 DML
    before = len(fake.attempts)
    _ = whiten_generative._get_session(model, data_dir=tmp_path)
    assert len(fake.attempts) == before + 1
    assert all(a[0] == "CPUExecutionProvider" for a in fake.attempts[before:])


def test_dml_silent_cpu_fallback_is_detected(tmp_path: Path, monkeypatch):
    fake = install_fake_ort(
        monkeypatch,
        ["DmlExecutionProvider", "CPUExecutionProvider"],
        silent_dml_fallback=True,
    )
    monkeypatch.setattr(gs, "DML_LAMA_COMPATIBLE", True)
    model = tmp_path / "fake-lama.onnx"
    model.write_bytes(b"fake")
    monkeypatch.setenv(whiten_generative.ENV_MODEL, str(model))
    gs.GenerativeSettingsStore(tmp_path).set({"device": "dml"})

    bundle = whiten_generative._get_session(model, data_dir=tmp_path)
    assert bundle["meta"]["effective_device"] == "cpu"
    assert "回退" in bundle["meta"]["fallback_reason"]
    assert bundle["meta"]["session_providers"] == ["CPUExecutionProvider"]
    assert fake.attempts == [["DmlExecutionProvider", "CPUExecutionProvider"]]  # ORT 已返回 CPU-only 会话，无需重建
    assert whiten_generative.session_state()["effective_device"] == "cpu"


def test_runtime_dml_failure_retries_on_cpu_generation(tmp_path: Path, monkeypatch):
    """DML 能建会话但 run 失败 → 生成自动回退 CPU 并成功落盘（不破坏生成）。"""
    fake = install_fake_ort(
        monkeypatch,
        ["DmlExecutionProvider", "CPUExecutionProvider"],
        dml_run_fails=True,
    )
    monkeypatch.setattr(gs, "DML_LAMA_COMPATIBLE", True)
    model = tmp_path / "fake-lama.onnx"
    model.write_bytes(b"fake")
    monkeypatch.setenv(whiten_generative.ENV_MODEL, str(model))
    data_dir = tmp_path / "data"
    gs.GenerativeSettingsStore(data_dir).set({"device": "dml", "cpu_threads": 3})
    image_path = tmp_path / "page.png"
    image_sha = _gen_image(image_path)

    result = whiten_generative.generate_targets(
        storage_root=data_dir,
        project_id="p_test",
        file_id="f_test",
        file_name="page.png",
        image_path=image_path,
        image_sha256=image_sha,
        targets=[
            {
                "label_key": "1|框内",
                "index": 1,
                "group": "框内",
                "bbox": [120, 150, 260, 280],
                "text": "测试",
            }
        ],
        data_dir=data_dir,
    )
    assert result["generated"] == ["gen:1|框内:lama-manga-fp16"]
    assert result["generative_layers"]
    compute = result["compute"]
    assert compute["loaded"] is True
    assert compute["requested_device"] == "dml"
    assert compute["effective_device"] == "cpu"
    assert compute["fallback_reason"] and "DirectML 推理失败" in compute["fallback_reason"]
    assert compute["providers"] == ["CPUExecutionProvider"]
    # 先 DML 会话（run 抛 UnicodeDecodeError），再 CPU 会话重试成功
    assert fake.attempts[0] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert ["CPUExecutionProvider"] in fake.attempts[1:]
    assert fake.sessions[-1]["providers"] == ["CPUExecutionProvider"]
    assert fake.sessions[-1]["threads"] == 3
    assert whiten_generative._DML_RUNTIME_FAILURE

    # 生成层已落盘
    layer = result["generative_layers"][0]
    page_dir = data_dir / "cache" / "export_browser" / "whiten-generative" / "p_test" / "f_test"
    assert (page_dir / layer["path"]).is_file()


# ===========================================================================
# 3. API：GET/PUT 设置 + 持久化 + 回退 + 健康信息
# ===========================================================================
def test_api_get_settings_defaults_shape(api: Asgi, app, monkeypatch, tmp_path: Path):
    monkeypatch.setattr(
        gs,
        "available_providers",
        lambda: ["DmlExecutionProvider", "CPUExecutionProvider"],
    )
    # Public repo does not ship model weights: make the R32 DML-compatible model
    # discoverable with lightweight placeholder files (the API only checks paths/metadata).
    client_root = tmp_path / "client"
    _write_models(client_root, base=True, dml=True)
    monkeypatch.setattr(whiten_generative, "_client_root", lambda: client_root)
    res = api.get("/export-browser/whiten/generative/settings")
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["ok"] is True
    assert d["settings"] == {"device": "auto", "cpu_threads": None}
    assert d["defaults"] == {"device": "auto", "cpu_threads": None}
    assert d["cpu_count"] >= 1
    assert d["providers"] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert d["provider_chain"] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert d["effective_device"] == "dml"
    assert d["planned_device"] == "dml"
    assert d["fallback_reason"] is None
    assert d["applied"] is None
    assert d["concurrency"] == 1 and "串行" in d["concurrency_note"]
    # R32：DirectML provider + 兼容模型都在 → 可用（CPU 兜底）
    assert d["dml"]["provider_available"] is True
    assert d["dml"]["compatible"] is True
    assert d["dml"]["available"] is True
    assert d["dml"]["tested"] is True and d["dml"]["source"] == "measured"
    assert d["dml"]["model_available"] is True
    assert d["dml"]["model_file"] == whiten_generative.MODEL_DML_FILENAME
    assert "5 维 MatMul" in d["dml"]["evidence"]
    options = {o["id"]: o for o in d["device_options"]}
    assert list(options) == ["auto", "cpu", "dml"]
    assert options["auto"]["available"] is True and "GPU" in options["auto"]["label"]
    assert options["dml"]["available"] is True
    assert d["model"]["id"] == "lama-manga-fp16"
    assert d["model"]["runtime_version"]
    assert d["model"]["file"] == whiten_generative.MODEL_FILENAME
    assert d["model"]["dml"]["file"] == whiten_generative.MODEL_DML_FILENAME
    assert d["model"]["dml"]["available"] is True
    assert d["model"]["dml"]["sha256"]


def test_api_put_persist_validate_and_clear_session(api: Asgi, app, monkeypatch):
    monkeypatch.setattr(gs, "available_providers", lambda: ["CPUExecutionProvider"])
    before = api.get("/export-browser/whiten/generative/settings").json()
    assert before["settings"] == {"device": "auto", "cpu_threads": None}
    assert before["dml"]["available"] is False and "DmlExecutionProvider" in before["dml"]["reason"]

    # 假会话状态：保存后应清空（下一次生成按新设置重建）
    monkeypatch.setattr(whiten_generative, "_SESSION_CACHE", {"x": {"session": object()}})
    monkeypatch.setattr(whiten_generative, "_SESSION_STATE", {"settings_key": "old"})
    res = api.put(
        "/export-browser/whiten/generative/settings",
        json={"device": "cpu", "cpu_threads": 4},
    )
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["settings"] == {"device": "cpu", "cpu_threads": 4}
    assert d["effective_device"] == "cpu"
    assert d["applied"] is None
    assert d["threads"] == 4
    assert whiten_generative._SESSION_CACHE == {}
    assert whiten_generative._SESSION_STATE is None

    doc = json.loads((app.state.settings.data_dir / gs.GENERATIVE_SETTINGS_FILE).read_text(encoding="utf-8"))
    assert doc == {"version": gs.GENERATIVE_SETTINGS_VERSION, "device": "cpu", "cpu_threads": 4}
    assert api.get("/export-browser/whiten/generative/settings").json()["settings"] == {
        "device": "cpu",
        "cpu_threads": 4,
    }

    # 非法值 → 422 + 机器可读 code；失败不改设置/文件
    for payload, code in [
        ({"device": "npu"}, "GENERATIVE_SETTINGS_INVALID"),
        ({"device": None}, "GENERATIVE_SETTINGS_INVALID"),
        ({"cpu_threads": 0}, "GENERATIVE_SETTINGS_INVALID"),
        ({"cpu_threads": 10_000}, "GENERATIVE_SETTINGS_INVALID"),
        ({"cpu_threads": "4"}, "GENERATIVE_SETTINGS_INVALID"),
        ({"cpu_threads": True}, "GENERATIVE_SETTINGS_INVALID"),
        ({"device": "dml"}, "GENERATIVE_DEVICE_UNAVAILABLE"),
    ]:
        res = api.put("/export-browser/whiten/generative/settings", json=payload)
        assert res.status_code == 422, (payload, res.text)
        assert res.json()["code"] == code, (payload, res.text)
        assert res.json()["message"]
    assert api.get("/export-browser/whiten/generative/settings").json()["settings"] == {
        "device": "cpu",
        "cpu_threads": 4,
    }
    assert json.loads((app.state.settings.data_dir / gs.GENERATIVE_SETTINGS_FILE).read_text(encoding="utf-8"))["cpu_threads"] == 4

    # 部分更新 + 自动线程（null）
    d2 = api.put("/export-browser/whiten/generative/settings", json={"cpu_threads": None}).json()
    assert d2["settings"] == {"device": "cpu", "cpu_threads": None}
    assert d2["threads"] is None
    d3 = api.put("/export-browser/whiten/generative/settings", json={"device": "auto"}).json()
    assert d3["settings"] == {"device": "auto", "cpu_threads": None}


def test_api_saved_dml_setting_is_effective_and_falls_back_when_compat_model_missing(
    api: Asgi, app, monkeypatch, tmp_path: Path
):
    monkeypatch.setattr(
        gs,
        "available_providers",
        lambda: ["DmlExecutionProvider", "CPUExecutionProvider"],
    )
    client_root = tmp_path / "client"
    base, dml_model = _write_models(client_root, base=True, dml=True)
    monkeypatch.setattr(whiten_generative, "_client_root", lambda: client_root)
    _write_settings(
        app.state.settings.data_dir,
        {"version": gs.GENERATIVE_SETTINGS_VERSION, "device": "dml", "cpu_threads": 2},
    )
    res = api.get("/export-browser/whiten/generative/settings")
    assert res.status_code == 200, res.text
    d = res.json()
    # R32：DML provider + 兼容模型可用 → 保存的 dml 生效
    assert d["settings"] == {"device": "dml", "cpu_threads": 2}
    assert d["effective_device"] == "dml"
    assert d["planned_device"] == "dml"
    assert d["fallback_reason"] is None
    assert d["provider_chain"] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    assert d["dml"]["available"] is True
    assert d["model"]["ready"] is True and d["model"]["dml"]["available"] is True

    # 兼容模型缺失：偏好保留，但生效 CPU 且明确给出回退原因
    dml_model.unlink()
    res = api.get("/export-browser/whiten/generative/settings")
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["settings"] == {"device": "dml", "cpu_threads": 2}
    assert d["effective_device"] == "cpu"
    assert d["planned_device"] == "cpu"
    assert d["fallback_reason"] and whiten_generative.MODEL_DML_FILENAME in d["fallback_reason"]
    assert d["provider_chain"] == ["CPUExecutionProvider"]
    assert d["dml"]["available"] is False and d["dml"]["source"] == "model_missing"
    assert d["model"]["ready"] is True
    assert d["model"]["dml"]["available"] is False
    assert base.is_file()


def test_api_put_dml_allowed_when_available_env_unlocks_incompatible_and_missing_model_rejected(
    api: Asgi, app, monkeypatch, tmp_path: Path
):
    monkeypatch.setattr(
        gs,
        "available_providers",
        lambda: ["DmlExecutionProvider", "CPUExecutionProvider"],
    )
    client_root = tmp_path / "client"
    _base, dml_model = _write_models(client_root, base=True, dml=True)
    monkeypatch.setattr(whiten_generative, "_client_root", lambda: client_root)

    # R32：兼容模型可用 → dml 可选，计划优先 DML + CPU 兜底
    res = api.put("/export-browser/whiten/generative/settings", json={"device": "dml"})
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["settings"]["device"] == "dml"
    assert d["dml"]["available"] is True and d["dml"]["source"] == "measured"
    assert d["effective_device"] == "dml"
    assert d["provider_chain"] == ["DmlExecutionProvider", "CPUExecutionProvider"]
    opts = {o["id"]: o for o in d["device_options"]}
    assert opts["auto"]["label"] == "自动选择（默认，GPU 优先）"
    assert opts["dml"]["available"] is True

    # 实测不兼容时：默认 422；env 解锁（试验 DirectML）→ 200，source=env
    monkeypatch.setattr(gs, "DML_LAMA_COMPATIBLE", False)
    res = api.put("/export-browser/whiten/generative/settings", json={"device": "dml"})
    assert res.status_code == 422 and res.json()["code"] == "GENERATIVE_DEVICE_UNAVAILABLE"
    monkeypatch.setenv(gs.ENV_ALLOW_DML, "1")
    res = api.put("/export-browser/whiten/generative/settings", json={"device": "dml"})
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["settings"]["device"] == "dml"
    assert d["dml"]["available"] is True and d["dml"]["source"] == "env"
    assert d["effective_device"] == "dml"
    assert d["provider_chain"] == ["DmlExecutionProvider", "CPUExecutionProvider"]

    # 兼容模型缺失（即使 provider 在、env 允许）→ 422
    monkeypatch.setattr(gs, "DML_LAMA_COMPATIBLE", True)
    monkeypatch.delenv(gs.ENV_ALLOW_DML, raising=False)
    dml_model.unlink()
    res = api.put("/export-browser/whiten/generative/settings", json={"device": "dml"})
    assert res.status_code == 422 and res.json()["code"] == "GENERATIVE_DEVICE_UNAVAILABLE"
    assert whiten_generative.MODEL_DML_FILENAME in res.json()["message"]
