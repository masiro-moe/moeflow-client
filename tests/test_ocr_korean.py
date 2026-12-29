"""task-235 韩语识别测试：语言归一 / rec 变体选择 / 缓存隔离 / 缺失降级 / 真模型合成韩语图。

* 离线：语言码归一、`rec_models` 描述、两套 rec 的 session/字表缓存隔离（fake session，不跑模型）、
  韩语模型缺失 → 明确 `OcrUnavailableError`（不静默用 medium 字典）、health API 字段。
* 真模型 smoke：合成韩语图（`tests/fixtures/ocr_korean/korean_synth.png`，malgun.ttf 3 行）
  → `language="ko"` 正确输出韩文；`language="ja"`（default medium rec）无法输出韩文；
  `ko-KR`/`ko_KR` 归一；并行 worker 池下韩语路径 + 同池切换语言不串会话/字表。
"""

from __future__ import annotations

import asyncio
import os
import types
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client.ocr import get_engine, reset_engine
from moeflow_client.ocr.engine import (
    LANGUAGE_TO_REC,
    REC_DEFAULT,
    REC_KOREAN,
    REC_VARIANTS,
    SUPPORTED_LANGUAGES,
    LocalOcrEngine,
    OcrUnavailableError,
    normalize_language,
    rec_variant_for_language,
)

FIXTURES = Path(__file__).parent / "fixtures" / "ocr_korean"
SYNTH = FIXTURES / "korean_synth.png"
EXPECTED_LINES = ["안녕하세요", "이것은 테스트입니다", "한국어 문자 인식 테스트"]
KOREAN_BLOCKS = [
    {"bbox_px": [48, 49, 367, 124]},
    {"bbox_px": [49, 147, 572, 213]},
    {"bbox_px": [50, 238, 576, 294]},
]


@pytest.fixture(autouse=True)
def _fresh_engine():
    reset_engine()
    yield
    reset_engine()


def _png_bytes(w: int = 64, h: int = 64) -> bytes:
    import io

    buf = io.BytesIO()
    Image.new("RGB", (w, h), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


class _FakeSession:
    """只验证 session/字表缓存隔离（不跑推理）。"""

    def __init__(self, path, out_classes: int):
        self.path = str(path)
        self.out_classes = out_classes

    def get_providers(self):
        return ["CPUExecutionProvider"]

    def get_inputs(self):
        return [types.SimpleNamespace(name="x")]

    def get_outputs(self):
        return [types.SimpleNamespace(shape=[1, 8, self.out_classes])]

    def run(self, *args, **kwargs):  # pragma: no cover - 本用例不调用
        raise AssertionError("fake session run() should not be called")


# ---------------------------------------------------------------------------
# 语言归一 / rec 变体选择
# ---------------------------------------------------------------------------
def test_language_normalization_and_rec_variant_selection():
    assert normalize_language(None) is None
    assert normalize_language("") is None
    assert normalize_language("   ") is None
    for raw in ("ko", "KO", "ko-KR", "ko_KR", "ko-kr", " KO_kr ", "korean", "kor", "ko-KP"):
        assert normalize_language(raw) == "ko", raw
        assert rec_variant_for_language(raw) == REC_KOREAN, raw
    for raw in ("ja", "JA", "zh-CN", "zh_CN", "zh-TW", "en", "fr", "unknown"):
        assert rec_variant_for_language(raw) == REC_DEFAULT, raw
    assert rec_variant_for_language(None) == REC_DEFAULT
    assert rec_variant_for_language("") == REC_DEFAULT
    assert normalize_language("zh_CN") == "zh-cn"  # 其它语言仅归一形态，不触发 Korean
    assert normalize_language("ja") == "ja"

    assert REC_VARIANTS == ("default", "korean")
    assert SUPPORTED_LANGUAGES == ("ja", "zh-CN", "zh-TW", "en", "ko")
    assert LANGUAGE_TO_REC == {
        "ja": "default",
        "zh-CN": "default",
        "zh-TW": "default",
        "en": "default",
        "ko": "korean",
    }


def test_describe_reports_rec_models_and_korean_availability():
    import json as _json

    engine = LocalOcrEngine()
    info = engine.describe()
    rec_models = info["rec_models"]
    assert set(rec_models) == {"default", "korean"}
    for variant in REC_VARIANTS:
        entry = rec_models[variant]
        for key in (
            "id",
            "language",
            "languages",
            "model_name",
            "rec_model",
            "rec_config",
            "available",
            "model_present",
            "loaded",
            "characters",
            "load_ms",
        ):
            assert key in entry, (variant, key)
        assert entry["id"] == variant
        assert entry["loaded"] is False
        assert entry["characters"] is None
    assert rec_models["default"]["language"] == "ja/zh-CN/zh-TW/en"
    assert rec_models["korean"]["language"] == "ko"
    assert rec_models["korean"]["languages"] == ["ko"]
    assert Path(rec_models["default"]["rec_model"]).name == "inference.onnx"
    assert Path(rec_models["default"]["rec_model"]).parent.name == "rec"
    assert Path(rec_models["korean"]["rec_model"]).parent.name == "korean-mobile-rec"
    assert Path(rec_models["korean"]["rec_config"]).name == "inference.yml"
    assert info["korean_available"] == rec_models["korean"]["available"]
    assert info["supported_languages"] == list(SUPPORTED_LANGUAGES)
    assert info["language_to_rec"]["ko"] == "korean"
    assert info["default_rec_variant"] == "default"
    assert info["last_rec_variant"] is None
    # 本仓库已放韩语模型：available 与文件存在性一致；不依赖它也能描述
    repo = Path(__file__).resolve().parents[1]
    kdir = repo / "models" / "ppocr" / "medium" / "v5" / "korean-mobile-rec"
    expected = (kdir / "inference.onnx").is_file() and (kdir / "inference.yml").is_file()
    assert rec_models["korean"]["model_present"] is expected
    assert rec_models["korean"]["available"] is expected
    assert rec_models["default"]["available"] is info["available"]
    # health 样例可 JSON 序列化
    _json.dumps(info, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 缓存隔离：default / korean 各自 session + 字表；det 共用
# ---------------------------------------------------------------------------
def test_rec_variant_session_and_character_cache_isolation(monkeypatch):
    engine = LocalOcrEngine()
    info0 = engine.describe()
    if not info0["model_present"] or not info0["korean_available"]:
        pytest.skip("default 或 Korean rec 模型缺失")

    calls: list[str] = []

    def fake_create_session(ort, path, device, threads):
        calls.append(str(path))
        out_classes = 11947 if "korean-mobile-rec" in str(path) else 18710
        return _FakeSession(path, out_classes)

    monkeypatch.setattr(
        LocalOcrEngine, "_create_session", staticmethod(fake_create_session)
    )

    det_k, rec_k, chars_k, _din_k, _rin_k, eff_k = engine._ensure_sessions(REC_KOREAN)
    assert rec_k is not None and Path(rec_k.path).parent.name == "korean-mobile-rec"
    assert len(chars_k) == 11947 and "가" in chars_k and chars_k[0] == "blank" and chars_k[-1] == " "
    assert "a" in chars_k

    det_d, rec_d, chars_d, _din_d, _rin_d, eff_d = engine._ensure_sessions()
    assert det_d is det_k, "det 共用（不按语言重复加载）"
    assert rec_d is not None and rec_d is not rec_k
    assert Path(rec_d.path).parent.name == "rec"
    assert len(chars_d) == 18710 and "가" not in chars_d
    assert eff_k == eff_d == "cpu"

    default_path = str(engine.rec_model_paths(REC_DEFAULT)["rec"])
    korean_path = str(engine.rec_model_paths(REC_KOREAN)["rec"])
    det_path = str(engine.model_paths()["det"])
    assert calls == [det_path, korean_path, default_path], "det 一次 + 两个 rec 各一次"

    # 再次取用：命中缓存，不新建 session
    again_k = engine._ensure_sessions(REC_KOREAN)
    again_d = engine._ensure_sessions()
    assert again_k[1] is rec_k and again_k[2] is chars_k
    assert again_d[1] is rec_d and again_d[2] is chars_d
    assert calls == [det_path, korean_path, default_path]

    info = engine.describe()
    assert info["loaded"] is True
    assert info["rec_models"]["korean"]["loaded"] is True
    assert info["rec_models"]["default"]["loaded"] is True
    assert info["rec_models"]["korean"]["characters"] == 11947
    assert info["rec_models"]["default"]["characters"] == 18710
    assert info["last_rec_variant"] is None  # 未走 _recognize_bgr
    assert info["load_ms"] is not None and info["rec_load_ms"] is not None

    # 反序（先 default 后 korean）同样 det 只建一次
    engine2 = LocalOcrEngine()
    calls2: list[str] = []

    def fake_create2(ort, path, device, threads):
        calls2.append(str(path))
        out_classes = 11947 if "korean-mobile-rec" in str(path) else 18710
        return _FakeSession(path, out_classes)

    monkeypatch.setattr(LocalOcrEngine, "_create_session", staticmethod(fake_create2))
    engine2._ensure_sessions()
    engine2._ensure_sessions(REC_KOREAN)
    assert calls2 == [det_path, default_path, korean_path]


def test_missing_korean_model_raises_clear_error_and_default_stays_available(
    tmp_path: Path, monkeypatch
):
    engine = LocalOcrEngine()
    info0 = engine.describe()
    if not info0["model_present"]:
        pytest.skip("default 模型缺失，跳过")
    original = engine.rec_model_paths

    def fake_rec_model_paths(variant=REC_DEFAULT):
        if variant == REC_KOREAN:
            return {
                "rec": tmp_path / "missing-korean.onnx",
                "rec_config": tmp_path / "missing-korean.yml",
            }
        return original(variant)

    monkeypatch.setattr(engine, "rec_model_paths", fake_rec_model_paths)
    info = engine.describe()
    assert info["available"] is True  # default 模型仍可用
    assert info["korean_available"] is False
    assert info["rec_models"]["korean"]["model_present"] is False
    assert info["rec_models"]["korean"]["available"] is False
    assert info["rec_models"]["korean"]["loaded"] is False
    assert info["rec_models"]["default"]["available"] is True
    assert info["last_error"] is None

    data = _png_bytes()
    # 批量路径：批次层明确报错（不静默用 medium 字典）
    with pytest.raises(OcrUnavailableError) as ei:
        engine.recognize_blocks(data, [{"bbox_px": [8, 8, 56, 56]}], language="ko")
    assert "Korean" in str(ei.value) or "韩语" in str(ei.value) or "缺失" in str(ei.value)
    assert "korean" in str(ei.value).lower() or "Korean" in str(ei.value)
    assert engine.describe()["loaded"] is False

    # 单块 / 整页路径同样明确报错
    with pytest.raises(OcrUnavailableError):
        engine.recognize_block(data, bbox_px=[8, 8, 56, 56], language="ko-KR")
    with pytest.raises(OcrUnavailableError):
        engine.recognize_page(data, language="ko_KR")
    assert engine.describe()["loaded"] is False
    assert engine.describe()["last_rec_variant"] is None
    assert engine.describe()["available"] is True


# ---------------------------------------------------------------------------
# health API：rec_models / korean_available / supported_languages
# ---------------------------------------------------------------------------
def _api_get(app, path: str) -> httpx.Response:
    async def _run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
            return await client.get(path)

    return asyncio.run(_run())


def _close_app(app) -> None:
    app.state.detect_tasks.shutdown(wait=False)
    app.state.automation.shutdown(wait=False)
    try:
        asyncio.run(app.state.proxy_client.aclose())
    except Exception:  # noqa: BLE001
        pass
    app.state.db.close()


def test_api_health_reports_rec_models(tmp_path: Path):
    from moeflow_client.app import create_app

    reset_engine()
    app = create_app(data_dir=tmp_path / "ws")
    try:
        r = _api_get(app, "/local/v1/ocr/health")
        assert r.status_code == 200, r.text
        health = r.json()
        rec_models = health["rec_models"]
        assert set(rec_models) == {"default", "korean"}
        assert rec_models["korean"]["language"] == "ko"
        assert rec_models["default"]["language"] == "ja/zh-CN/zh-TW/en"
        assert health["korean_available"] == rec_models["korean"]["available"]
        assert health["supported_languages"] == ["ja", "zh-CN", "zh-TW", "en", "ko"]
        assert health["language_to_rec"] == {
            "ja": "default",
            "zh-CN": "default",
            "zh-TW": "default",
            "en": "default",
            "ko": "korean",
        }
        assert health["default_rec_variant"] == "default"
        assert health["last_rec_variant"] is None
        assert rec_models["korean"]["loaded"] is False
        assert rec_models["korean"]["characters"] is None
        # 本仓库模型存在 → korean_available true（若模型被移走则为 false，与文件一致）
        kdir = Path(__file__).resolve().parents[1] / "models" / "ppocr" / "medium" / "v5" / "korean-mobile-rec"
        expected = (kdir / "inference.onnx").is_file() and (kdir / "inference.yml").is_file()
        assert health["korean_available"] is expected
        assert Path(rec_models["korean"]["rec_model"]).parent.name == "korean-mobile-rec"

        settings = _api_get(app, "/local/v1/ocr/settings").json()
        # settings 里的 model 也带 rec_models/korean_available（给 UI 显示用；可选字段）
        assert settings["model"].get("rec_models") == rec_models
        assert settings["model"].get("korean_available") is expected
    finally:
        _close_app(app)
        reset_engine()


# ---------------------------------------------------------------------------
# 真模型 smoke：合成韩语图（malgun.ttf 3 行；fixture 图片）
# ---------------------------------------------------------------------------
def _ready_engine():
    engine = get_engine()
    info = engine.describe()
    if not info["available"]:
        pytest.skip(f"OCR 模型/依赖不可用: {info.get('reason')}")
    if not info["korean_available"]:
        pytest.skip("Korean rec 模型缺失")
    if not SYNTH.is_file():
        pytest.skip(f"韩语测试图不存在: {SYNTH}")
    return engine


def test_smoke_korean_synth_serial_and_language_switch():
    engine = _ready_engine()
    data = SYNTH.read_bytes()
    engine.apply_settings(device="cpu", threads=None, parallel_workers=1, filter_ruby=True)

    res_list = engine.recognize_page(data, language="ko")
    assert len(res_list) == 1
    res = res_list[0]
    assert res["rec_variant"] == "korean"
    assert [line["text"] for line in res["lines"]] == EXPECTED_LINES
    assert res["text"] == "\n".join(EXPECTED_LINES)
    assert res["confidence"] > 0.9
    assert res["line_count"] == 3 and res["detected_lines"] == 3
    assert res["ruby_dropped_count"] == 0  # 韩语不应被注音过滤误伤

    info = engine.describe()
    assert info["loaded"] is True
    assert info["last_rec_variant"] == "korean"
    assert info["rec_models"]["korean"]["loaded"] is True
    assert info["rec_models"]["korean"]["characters"] == 11947
    assert info["rec_models"]["default"]["loaded"] is False
    korean_load_ms = info["rec_models"]["korean"]["load_ms"]
    assert korean_load_ms is not None

    # 同一张图用 default（ja）→ medium rec 字典无韩文，不能输出韩文（证明需要 Korean rec）
    res_ja = engine.recognize_page(data, language="ja")[0]
    assert res_ja["rec_variant"] == "default"
    assert "안녕하세요" not in res_ja["text"]
    assert not any("\uac00" <= ch <= "\ud7a3" for ch in res_ja["text"])
    info2 = engine.describe()
    assert info2["rec_models"]["default"]["loaded"] is True
    assert info2["rec_models"]["default"]["characters"] == 18710
    assert info2["rec_models"]["korean"]["loaded"] is True  # 两套并存

    # 切回韩语（ko_KR 别名）命中缓存：不重新加载 Korean rec；韩文仍正确
    res_ko2 = engine.recognize_page(data, language="ko_KR")[0]
    assert res_ko2["rec_variant"] == "korean"
    assert res_ko2["text"] == "\n".join(EXPECTED_LINES)
    info3 = engine.describe()
    assert info3["rec_models"]["korean"]["load_ms"] == korean_load_ms
    assert info3["rec_models"]["default"]["loaded"] is True
    assert info3["last_rec_variant"] == "korean"

    # 单块 recognize_block 也支持 language
    single = engine.recognize_block(data, bbox_px=[48, 49, 367, 124], language="ko-KR")
    assert single["rec_variant"] == "korean"
    assert single["text"] == "안녕하세요"
    assert single["confidence"] > 0.9

    print(
        f"[ocr-korean-serial] ko={res['text']!r} conf={res['confidence']} "
        f"elapsed_ms={res['elapsed_ms']} load_ms={info['load_ms']} "
        f"ja_text={res_ja['text']!r}"
    )


def test_smoke_korean_parallel_worker_pool_and_language_switch():
    if (os.cpu_count() or 1) < 2:
        pytest.skip("需要 >=2 逻辑核才会走 worker 池")
    engine = _ready_engine()
    data = SYNTH.read_bytes()
    engine.apply_settings(device="cpu", threads=None, parallel_workers=2, filter_ruby=True)
    expected_pool = 2

    # recognize_page(blocks=...) → 走 recognize_blocks → CPU worker 池；每 worker 按语言加载 Korean rec
    res_ko = engine.recognize_page(data, KOREAN_BLOCKS, language="ko")
    assert [r["rec_variant"] for r in res_ko] == ["korean"] * 3
    assert [r["text"] for r in res_ko] == EXPECTED_LINES
    assert all(r["confidence"] > 0.9 for r in res_ko)
    assert all(r.get("error") is None for r in res_ko)
    info = engine.describe()
    assert info["worker_pool_loaded"] == expected_pool
    assert info["last_rec_variant"] == "korean"
    assert info["rec_models"]["korean"]["loaded"] is False  # 主 engine 未加载（worker 各自持有）

    # 同一 worker 池切到 default（ja）：worker 为另一语言补载 default rec；det 复用，池不重建
    pool_ids = [id(worker) for worker in engine._pool]
    res_ja = engine.recognize_blocks(data, KOREAN_BLOCKS, language="ja")
    assert [r["rec_variant"] for r in res_ja] == ["default"] * 3
    assert all("안녕하세요" not in r["text"] for r in res_ja)
    assert all(not any("\uac00" <= ch <= "\ud7a3" for ch in r["text"]) for r in res_ja)
    assert [id(worker) for worker in engine._pool] == pool_ids
    assert engine.describe()["worker_pool_loaded"] == expected_pool

    # 再切回韩语（ko_KR）：同一池、命中 worker 内的 Korean rec 缓存 → 韩文正确
    res_ko2 = engine.recognize_blocks(data, KOREAN_BLOCKS, language="ko_KR")
    assert [r["rec_variant"] for r in res_ko2] == ["korean"] * 3
    assert [r["text"] for r in res_ko2] == EXPECTED_LINES
    assert [id(worker) for worker in engine._pool] == pool_ids
    assert engine.describe()["last_rec_variant"] == "korean"
    print(
        f"[ocr-korean-parallel] ko={[r['text'] for r in res_ko]} "
        f"ja={[r['text'] for r in res_ja]} pool={expected_pool}"
    )
