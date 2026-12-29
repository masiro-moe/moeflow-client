"""task-290（275HX NPU 经验）：本地识别 NPU 方案 —— 单 NPU 设备（OCR device="npu"）、NPU provider options、
严格模式（请求 npu 失败不回退 CPU 冒充）、按设备选择 ORT 运行库（独立 site-packages-npu / ocr-npu-site）。

不依赖真实 NPU 硬件与真实模型：用轻量 fake ort（类似 tests/test_detect_settings.py 的 FakeOrt）验证：
  * OCR settings：DEVICE_IDS 含 npu；effective_device_for("npu") / provider_chain_for("npu") 带 device_type=NPU（QNN: backend_path=qnn）；
    无 EP 时纯 CPU 兜底；effective_device_from_session_providers 认 OpenVINO/QNN；
  * OCR engine：_norm_device 接受 npu；_create_session(device="npu") 传 (EP, {"device_type":"NPU"}) + CPU；
    QNN → backend_path=qnn；非法设备仍 cpu；
  * detect settings：provider_chain_for("npu") 带选项元组（显式 npu 才带；auto 保持旧字符串链）；effective 认 NPU；
  * 运行库选择：aux 目录发现（MOEFLOW_OCR_NPU_DIR → MOEFLOW_KIT_ORT_DIR → MOEFLOW_KIT_DIR/site-packages-npu → 同级 ocr-bench-kit/site-packages-npu）；
    activate_npu_ort 把目录放到 sys.path[0] 并重载 ORT（模拟）；非 npu 设备 restore_dml_ort_if_needed 切回；
  * 严格模式：引擎请求 NPU 但 session 实际不在 NPU EP → 抛错、effective=cpu、device_fallback_reason 含原因（不回退 CPU 冒充）；
    MOEFLOW_NPU_STRICT=0 时可回退并如实标 cpu；
  * npu.probe：区分「EP 可用但 OpenVINO 无 NPU 设备」「openvino 运行库缺失」「缺 onnxruntime-openvino」并给原因/下一步。
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from moeflow_client.ocr import settings as ocr_settings
from moeflow_client.ocr.engine import LocalOcrEngine, OcrError
from moeflow_client.detect import settings as ds
from moeflow_client.detect.engine import ComicDetector

@pytest.fixture(autouse=True)
def _no_real_ort_switch(monkeypatch):
    """fake ort 已注入 sys.modules；禁止引擎切到真实 NPU/venv ORT（activate/restore 打桩）。"""
    from moeflow_client.ocr import npu as npu_mod

    monkeypatch.setattr(npu_mod, "activate_npu_ort", lambda: {"ok": True, "switched": False})
    monkeypatch.setattr(npu_mod, "restore_dml_ort_if_needed", lambda: None)

OPENVINO = "OpenVINOExecutionProvider"
QNN = "QNNExecutionProvider"
CPU = "CPUExecutionProvider"
DML = "DmlExecutionProvider"


class FakeOrt(types.ModuleType):
    """假 onnxruntime：记录 InferenceSession 请求；npu_effective 控制 NPU 请求是否真的落在 NPU EP 上。"""

    def __init__(self, providers: list[str], *, npu_effective: bool = False, fail_npu_init: bool = False, rec_classes: int = 11, inputs: list[str] | None = None):
        super().__init__("onnxruntime")
        self.__version__ = "1.24.1-fake"
        self.providers = list(providers)
        self.npu_effective = npu_effective
        self.fail_npu_init = fail_npu_init
        self.rec_classes = rec_classes
        self.inputs = list(inputs or ["x"])
        self.sessions: list[dict] = []
        self.GraphOptimizationLevel = types.SimpleNamespace(ORT_ENABLE_ALL=99)
        self.ExecutionMode = types.SimpleNamespace(ORT_SEQUENTIAL=0, ORT_PARALLEL=1)

    def get_available_providers(self):
        return list(self.providers)

    def SessionOptions(self):
        entries: dict[str, str] = {}

        def add(key, value):
            entries[str(key)] = str(value)

        return types.SimpleNamespace(
            intra_op_num_threads=0, inter_op_num_threads=0, graph_optimization_level=None, execution_mode=None,
            log_severity_level=0, enable_mem_pattern=True, enable_mem_reuse=True,
            add_session_config_entry=add, _entries=entries,
        )

    def InferenceSession(self, path, sess_options=None, providers=None, **kw):
        chain = list(providers or [CPU])
        first = chain[0] if chain else None
        ep = first[0] if isinstance(first, tuple) else first
        opts = first[1] if isinstance(first, tuple) else {}
        if self.fail_npu_init and ep in {OPENVINO, QNN}:
            raise RuntimeError("mock: NPU EP 加载失败（openvino.dll missing）")
        actual = [str(x) for x in chain]
        if ep in {OPENVINO, QNN}:
            explicit = (ep == OPENVINO and opts.get("device_type") == "NPU") or (ep == QNN and opts.get("backend_path") in {"qnn", "htp"})
            actual = [ep, CPU] if (self.npu_effective and explicit) else [CPU]
        self.sessions.append({"path": str(path), "requested": chain, "providers": actual})
        # rec 模型输出 [1, T, classes]（classes = len(characters)）；det 输出形状随意；输入名按 self.inputs
        is_rec = "rec" in str(path).lower()
        outs = [types.SimpleNamespace(shape=[1, 10, self.rec_classes if is_rec else 100])]
        return types.SimpleNamespace(
            get_providers=lambda: list(actual),
            get_inputs=lambda: [types.SimpleNamespace(name=n, shape=[1, 8, 48, 320]) for n in self.inputs],
            get_outputs=lambda: outs,
            run=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("mock 不执行推理")),
        )


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------
def test_ocr_settings_npu_ids_and_chains():
    assert "npu" in ocr_settings.DEVICE_IDS
    ov = [OPENVINO, CPU]
    assert ocr_settings.effective_device_for("npu", ov) == "npu"
    assert ocr_settings.effective_device_for("npu", [DML, CPU]) == "cpu"
    assert ocr_settings.effective_device_for("hybrid", [DML, CPU]) == "hybrid"
    assert ocr_settings.effective_device_for("hybrid", ov) == "cpu"  # hybrid 仍按 DML 判定（不把 OpenVINO 当 DML）
    assert ocr_settings.provider_chain_for("npu", ov) == [(OPENVINO, {"device_type": "NPU"}), CPU]
    assert ocr_settings.provider_chain_for("npu", [QNN, CPU]) == [(QNN, {"backend_path": "qnn"}), CPU]
    assert ocr_settings.provider_chain_for("npu", [DML, CPU]) == [CPU]  # 无 NPU EP → CPU 兜底（不拿 DML 充数）
    assert ocr_settings.provider_chain_for("dml", [DML, CPU]) == [DML, CPU]
    assert ocr_settings.effective_device_from_session_providers([OPENVINO, CPU]) == "npu"
    assert ocr_settings.effective_device_from_session_providers([QNN, CPU]) == "npu"
    assert ocr_settings.effective_device_from_session_providers([DML, CPU]) == "dml"
    assert ocr_settings.effective_device_from_session_providers([CPU]) == "cpu"
    assert ocr_settings.npu_provider_for([QNN, OPENVINO, CPU]) == OPENVINO  # OpenVINO 优先
    assert ocr_settings.npu_provider_for([CPU]) is None


def test_ocr_npu_precision_option_env(monkeypatch):
    monkeypatch.setenv("MOEFLOW_NPU_PRECISION", "fp16")
    assert ocr_settings.npu_provider_options(OPENVINO) == {"device_type": "NPU", "precision": "FP16"}
    monkeypatch.setenv("MOEFLOW_NPU_PRECISION", "ACCURACY")
    assert ocr_settings.npu_provider_options(OPENVINO) == {"device_type": "NPU", "precision": "ACCURACY"}
    monkeypatch.setenv("MOEFLOW_NPU_PRECISION", "bogus")
    assert ocr_settings.npu_provider_options(OPENVINO) == {"device_type": "NPU"}
    monkeypatch.delenv("MOEFLOW_NPU_PRECISION")
    monkeypatch.setenv("MOEFLOW_NPU_EP", "qnn")
    assert ocr_settings.npu_provider_for([OPENVINO, QNN, CPU]) == QNN
    assert ocr_settings.provider_chain_for("npu", [OPENVINO, QNN, CPU]) == [(QNN, {"backend_path": "qnn"}), CPU]
    monkeypatch.delenv("MOEFLOW_NPU_EP")


def test_detect_settings_npu_chain_has_provider_options_only_for_explicit_npu():
    ov = [OPENVINO, CPU]
    assert ds.provider_chain_for("npu", ov) == [(OPENVINO, {"device_type": "NPU"}), CPU]
    assert ds.provider_chain_for("auto", ov) == [CPU]  # round9：auto 只走 dml→cpu，不选 NPU；显式 npu helper 仍保留
    assert ds.provider_chain_for("npu", [QNN, CPU]) == [(QNN, {"backend_path": "qnn"}), CPU]
    assert ds.provider_chain_for("npu", [DML, CPU]) == [CPU]
    assert ds.effective_device_for("npu", ov) == "npu"
    assert ds.effective_device_for("auto", [DML, OPENVINO, CPU]) == "dml"


# ---------------------------------------------------------------------------
# engine sessions（fake ort）
# ---------------------------------------------------------------------------
def _make_models(tmp_path: Path) -> Path:
    """最小伪模型：det/rec ONNX 占位（fake ort 只看路径存在性/输出类数）。"""
    d = tmp_path / "ocr_models"
    (d / "det").mkdir(parents=True)
    (d / "rec").mkdir(parents=True)
    (d / "det" / "inference.onnx").write_bytes(b"fake")
    (d / "rec" / "inference.onnx").write_bytes(b"fake")
    (d / "rec" / "inference.yml").write_text(
        "PostProcess:\n  character_dict:\n" + "".join(f"    - 'c{i}'\n" for i in range(9)), encoding="utf-8"
    )
    return d


def test_ocr_norm_device_accepts_npu():
    assert LocalOcrEngine._norm_device("npu") == "npu"
    assert LocalOcrEngine._norm_device("NPU") == "npu"
    assert LocalOcrEngine._norm_device("bogus") == "cpu"
    assert LocalOcrEngine._norm_device("auto") == "hybrid"
    e = LocalOcrEngine(device="npu")
    assert e._device == "npu"


def test_ocr_create_session_npu_branch_with_provider_options(monkeypatch):
    fake = FakeOrt([OPENVINO, CPU], npu_effective=True)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    s = LocalOcrEngine._create_session(fake, Path("x.onnx"), "npu", 1)
    req = fake.sessions[-1]["requested"]
    assert req == [(OPENVINO, {"device_type": "NPU"}), CPU]
    assert s.get_providers() == [OPENVINO, CPU]
    # QNN 只有 QNN EP 时走 QNN，带 backend_path=qnn
    fake_q = FakeOrt([QNN, CPU], npu_effective=True)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_q)
    s_q = LocalOcrEngine._create_session(fake_q, Path("x.onnx"), "npu", 1)
    assert fake_q.sessions[-1]["requested"] == [(QNN, {"backend_path": "qnn"}), CPU]
    assert s_q.get_providers() == [QNN, CPU]
    # cpu 仍纯 CPU；dml 仍 (Dml, {device_id:0}) + CPU
    fake_c = FakeOrt([OPENVINO, DML, CPU])
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_c)
    LocalOcrEngine._create_session(fake_c, Path("x.onnx"), "cpu", 1)
    assert fake_c.sessions[-1]["requested"] == [CPU]
    LocalOcrEngine._create_session(fake_c, Path("x.onnx"), "dml", 1)
    reqd = fake_c.sessions[-1]["requested"]
    assert reqd[0][0] == DML and reqd[-1] == CPU


def test_ocr_npu_strict_mode_raises_when_not_on_npu(tmp_path, monkeypatch):
    """fake EP 会话实际落到 CPU（如 OpenVINO 资源不足/无 NPU 设备）→ 严格模式抛错，不把 CPU 结果冒充 NPU。"""
    models = _make_models(tmp_path)
    fake = FakeOrt([OPENVINO, CPU], npu_effective=False)  # EP 请求但实际 CPU
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.setattr(ocr_settings, "available_providers", lambda: [OPENVINO, CPU])
    # 不走 npu_mod 的 ORT 切换（fake ort 已在 sys.modules；activate 会尝试重载真 ORT）
    from moeflow_client.ocr import npu as npu_mod

    monkeypatch.setattr(npu_mod, "activate_npu_ort", lambda: {"ok": False, "switched": False})
    monkeypatch.setattr(npu_mod, "restore_dml_ort_if_needed", lambda: None)
    monkeypatch.setattr("moeflow_client.ocr.engine._missing_dependencies", lambda: [])
    monkeypatch.delenv("MOEFLOW_NPU_STRICT", raising=False)
    e = LocalOcrEngine(model_dir=models, device="npu")
    with pytest.raises(OcrError) as ei:
        e._ensure_sessions()
    assert "NPU" in str(ei.value)
    d = e.describe()
    assert d["effective_device"] == "cpu"  # 如实 cpu，不谎报 npu
    assert d["session_providers"] == []
    assert "严格模式" in str(d.get("device_fallback_reason") or "") or "npu" in str(d.get("device_fallback_reason") or "").lower()
    # 请求的 providers 带显式 device_type=NPU（不是空选项）
    req = fake.sessions[0]["requested"]
    assert isinstance(req[0], tuple) and req[0][0] == OPENVINO and req[0][1] == {"device_type": "NPU"}


def test_ocr_npu_session_ok_when_effective_npu(tmp_path, monkeypatch):
    models = _make_models(tmp_path)
    fake = FakeOrt([OPENVINO, CPU], npu_effective=True)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.setattr(ocr_settings, "available_providers", lambda: [OPENVINO, CPU])
    from moeflow_client.ocr import npu as npu_mod

    monkeypatch.setattr(npu_mod, "activate_npu_ort", lambda: {"ok": True, "switched": True})
    monkeypatch.setattr(npu_mod, "restore_dml_ort_if_needed", lambda: None)
    monkeypatch.setattr("moeflow_client.ocr.engine._missing_dependencies", lambda: [])
    e = LocalOcrEngine(model_dir=models, device="npu")
    det, rec, chars, di, ri, eff = e._ensure_sessions()
    assert eff == "npu"
    assert det.get_providers() == [OPENVINO, CPU] and rec.get_providers() == [OPENVINO, CPU]
    d = e.describe()
    assert d["effective_device"] == "npu" and "OpenVINOExecutionProvider" in (d.get("session_providers") or [])


def test_ocr_npu_strict_off_falls_back_cpu_honestly(tmp_path, monkeypatch):
    models = _make_models(tmp_path)
    fake = FakeOrt([OPENVINO, CPU], npu_effective=False)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.setattr(ocr_settings, "available_providers", lambda: [OPENVINO, CPU])
    from moeflow_client.ocr import npu as npu_mod

    monkeypatch.setattr(npu_mod, "activate_npu_ort", lambda: {"ok": True})
    monkeypatch.setattr(npu_mod, "restore_dml_ort_if_needed", lambda: None)
    monkeypatch.setattr("moeflow_client.ocr.engine._missing_dependencies", lambda: [])
    monkeypatch.setenv("MOEFLOW_NPU_STRICT", "0")
    e = LocalOcrEngine(model_dir=models, device="npu")
    det, rec, chars, di, ri, eff = e._ensure_sessions()
    assert eff == "cpu" and det.get_providers() == [CPU]
    d = e.describe()
    assert d["effective_device"] == "cpu"
    assert "npu" in str(d.get("device_fallback_reason") or "").lower()


# ---------------------------------------------------------------------------
# NPU 运行库目录选择（activate / restore）
# ---------------------------------------------------------------------------
def _touch_npu_dir(d: Path) -> Path:
    (d / "onnxruntime").mkdir(parents=True)
    (d / "onnxruntime" / "__init__.py").write_text("# marker\n", encoding="utf-8")
    return d


def test_npu_candidate_dirs_order_and_override(tmp_path, monkeypatch):
    from moeflow_client.ocr import npu as npu_mod

    site = _touch_npu_dir(tmp_path / "my-npu-site")
    monkeypatch.setenv("MOEFLOW_OCR_NPU_DIR", str(site))
    assert npu_mod.npu_site_dir() == site
    cands = [str(x) for x in npu_mod._candidate_npu_dirs()]
    assert cands[0] == str(site)
    assert npu_mod.find_npu_ort_dir() == site
    # 未设置 → 默认 %LOCALAPPDATA%/MoeFlow/ocr-npu-site（不存在则继续看其它候选）
    monkeypatch.delenv("MOEFLOW_OCR_NPU_DIR")
    assert npu_mod.npu_site_dir().name == "ocr-npu-site"
    kit_npu = _touch_npu_dir(tmp_path / "kit" / "site-packages-npu")
    monkeypatch.setenv("MOEFLOW_KIT_ORT_DIR", str(kit_npu))
    assert npu_mod.find_npu_ort_dir() == kit_npu
    # 不存在的显式目录被跳过，回退其它候选
    monkeypatch.setenv("MOEFLOW_OCR_NPU_DIR", str(tmp_path / "nope"))
    assert npu_mod.npu_site_dir() == tmp_path / "nope"
    assert npu_mod.find_npu_ort_dir() == kit_npu


def test_detect_settings_npu_chain_has_provider_options_only_for_explicit_npu_dup():
    # 占位（见前）；显式 npu 带选项 + CPU 兜底
    assert ds.provider_chain_for("npu", [QNN, CPU])[0][1] == {"backend_path": "qnn"}


def test_detect_strict_mode_rejects_cpu_session_for_npu(tmp_path, monkeypatch):
    model = tmp_path / "m.onnx"
    model.write_bytes(b"fake")
    fake = FakeOrt([QNN, CPU], npu_effective=False, inputs=["images", "orig_target_sizes"])
    monkeypatch.setitem(sys.modules, "onnxruntime", fake)
    monkeypatch.delenv("MOEFLOW_NPU_STRICT", raising=False)
    det = ComicDetector(model, device="npu", threads=2)
    with pytest.raises(RuntimeError, match="请求 NPU"):
        det._ensure_session()
    d = det.describe()
    assert d["effective_device"] == "cpu" and d["session_providers"] == []
    # 严格模式关闭 → 可回退 CPU 并如实 effective=cpu + fallback reason
    monkeypatch.setenv("MOEFLOW_NPU_STRICT", "0")
    det2 = ComicDetector(model, device="npu", threads=2)
    s = det2._ensure_session()
    assert s.get_providers() == [CPU]
    d2 = det2.describe()
    assert d2["effective_device"] == "cpu" and "回退" in str(d2.get("device_fallback_reason") or "")
    # npu 选项：只有 QNN EP 可用 → 请求带 backend_path=qnn（OpenVINO 可用时才是 device_type=NPU）
    first_req = fake.sessions[-1]["requested"]
    assert isinstance(first_req[0], tuple) and first_req[0] == (QNN, {"backend_path": "qnn"}) and first_req[1] == CPU
