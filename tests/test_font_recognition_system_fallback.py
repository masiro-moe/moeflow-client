"""round-32：字体识别默认回退「系统/用户字体目录 / 用户设置的原文字体目录」回归测试。

覆盖用户报的 bug：未设置原文字体目录、字体库为空（或只有旧 Gakusan font_identity 行）时，
「识别字体」不应再检查/报错 F: 的 Gakusan 测试目录，而应从本机系统字体目录得到候选。

用例：
1. 干净 data dir + 无 font_identity + 未设置 env / 原文字体目录 → health / recognize 走 system，
   不调用旧 Gakusan load_catalog / catalog_health；真实系统字体（MS Gothic / Meiryo / Yu Gothic /
   MS Mincho）渲染的页能识别回同一 family；信息里不出现 F: 与 Gakusan 目录错误。
2. 纯假名 + 系统字体：正文（body）字体同池评分 → combos 是 single（不是 Gakusan Kana 假名专用）。
3. 旧 Gakusan font_identity 行存在但目录缺失 → 库无匹配 face → 回退 system，正常识别。
4. 显式设置原文字体目录（font_directory_v2.original）→ 只扫该目录；目录不存在 → 503 指向该目录
   并提示可留空用系统字体；目录存在但无可用字体 → FONTS_EMPTY 同样指向该目录。
5. 显式 env 的旧 Gakusan 双目录仍是可选兼容路径（非默认）。
6. 批量识别（/automation/fonts/recognize-batch）默认也走系统字体候选并写入 typeset_font。
7. 「译文按字体渲染」的字体目录接口（/client/font-directory/fonts）默认列系统/用户字体目录，
   字体文件可读取；显式设置原文字体目录时只列该目录。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_font_recognition import _make_page_and_source  # noqa: E402
from test_v1compat import Api, api, app  # noqa: E402

from moeflow_client.api import font_recognition as api_fr  # noqa: E402
from moeflow_client.api import local_fonts as lf  # noqa: E402
from moeflow_client.fonts import recognition as R  # noqa: E402

WIN_FONTS = Path(r"C:\Windows\Fonts")
SYS_MSGOTHIC = WIN_FONTS / "msgothic.ttc"
SYS_MEIRYO = WIN_FONTS / "meiryo.ttc"
SYS_YUGOTH = WIN_FONTS / "YuGothR.ttc"
SYS_MSMINCHO = WIN_FONTS / "msmincho.ttc"


def _system_fonts_ready() -> bool:
    return all(path.is_file() for path in (SYS_MSGOTHIC, SYS_MEIRYO, SYS_YUGOTH, SYS_MSMINCHO))


@pytest.fixture(autouse=True)
def _no_gakusan_env(monkeypatch):
    """默认流程测试：清掉旧 Gakusan 兼容环境变量（避免开发机/CI 继承）。"""
    monkeypatch.delenv(R.ENV_KANJI_DIR, raising=False)
    monkeypatch.delenv(R.ENV_KANA_DIR, raising=False)


def _forbid_legacy_gakusan(monkeypatch):
    """默认流程不允许访问旧 Gakusan 双目录（load_catalog / catalog_health）。

    本机 F: 的 Gakusan 目录实际存在，无法靠「删目录」模拟缺失；这里直接禁用旧入口 →
    若默认流程仍会检查/回退 F:，调用就会抛 AssertionError（测试失败）。
    """

    def forbidden(*args, **kwargs):
        raise AssertionError("默认字体识别流程不应调用旧 Gakusan 目录加载")

    monkeypatch.setattr(R, "load_catalog", forbidden)
    monkeypatch.setattr(R, "catalog_health", forbidden)


def _wait_batch(api: Api, job_id: str, timeout: float = 120.0) -> dict:
    deadline = time.time() + timeout
    body: dict = {}
    while time.time() < deadline:
        res = api.get(f"/automation/fonts/recognize-batch/{job_id}")
        assert res.status_code == 200, res.text
        body = res.json()
        if body["status"] not in {"queued", "running"}:
            return body
        time.sleep(0.05)
    raise AssertionError(f"批量字体识别未在 {timeout}s 内结束：{body.get('status')}")


def _assert_no_gakusan_error(text: str) -> None:
    assert "F:\\" not in text
    assert "F:/" not in text
    assert "Gakusan / Gakusan Kana 字体目录" not in text
    assert "字体目录不存在：F:" not in text


def test_legacy_gakusan_helpers_default_to_unconfigured(monkeypatch):
    """旧 Gakusan 双目录 helper 不再默认指向 F:；未显式 env 时只报告「未配置」。"""
    monkeypatch.setattr(R, "font_dirs", lambda: ("", ""))
    assert R.font_dirs() == ("", "")
    health = R.catalog_health()
    assert health["ok"] is False
    assert health["code"] == "FONT_RECOGNITION_GAKUSAN_NOT_CONFIGURED"
    assert health["kanji_dir"] == "" and health["kana_dir"] == ""
    assert "F:\\" not in str(health.get("message") or "")
    with pytest.raises(R.RecognitionError) as exc:
        R.load_catalog()
    assert exc.value.code == "FONT_RECOGNITION_GAKUSAN_NOT_CONFIGURED"
    assert "F:\\" not in exc.value.message


# ---------------------------------------------------------------------------
# 1. 默认：系统/用户字体目录 → health / recognize（真实 API）
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not _system_fonts_ready(), reason="Windows 日文系统字体缺失")
def test_default_system_fonts_health_and_recognize(api: Api, app, monkeypatch):
    _forbid_legacy_gakusan(monkeypatch)

    health_res = api.get("/fonts/recognize/health")
    assert health_res.status_code == 200, health_res.text
    health = health_res.json()
    assert health["ok"] is True
    assert health["candidate_source"] == "system"
    assert health["library"]["mode"] == "system"
    assert health["library"]["configured"] is False
    assert health["library"]["faces"] >= 10
    assert health["kanji_fonts"] >= 10
    roots = [str(root) for root in (health["library"].get("roots") or [])]
    system_root = os.path.normcase(os.path.abspath(lf._system_font_dir()))
    assert any(os.path.normcase(root) == system_root for root in roots), roots
    assert all("F:\\" not in root and "F:/" not in root for root in roots)
    _assert_no_gakusan_error(str(health.get("message") or ""))
    assert "系统" in str(health.get("message") or "")

    # 真实系统字体（Yu Gothic / MS Gothic / MS Mincho）渲染的页 → 识别回同一 family。
    for font_path, expected_family in (
        (SYS_YUGOTH, "yugothic"),
        (SYS_MSGOTHIC, "msgothic"),
        (SYS_MSMINCHO, "msmincho"),
    ):
        text = "日本語のテストあいう"
        _pid, slid, _page = _make_page_and_source(api, text, str(font_path))
        res = api.post("/fonts/recognize", json={"source_id": slid, "top_k": 5})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["catalog"]["mode"] == "system"
        assert body["catalog"]["candidate_source"] == "system"
        assert body["library_catalog"]["mode"] == "system"
        assert body["library_catalog"]["faces"] == health["library"]["faces"]
        assert body["combos"], body
        assert body["combos"][0]["kind"] == "single"
        single = body["combos"][0]["single"]
        assert single["family_key"] == expected_family, (
            font_path.name,
            single["family_key"],
            single["score"],
            [c["family_key"] for c in body["single_candidates"][:5]],
        )
        assert float(single["score"]) >= 0.70
        # 未录入字体库：仍可给出候选；不报 F: / Gakusan 目录错误，也不推荐导入 Gakusan 脚本。
        assert body["library"]["all_candidates_in_library"] is False
        assert any("未录入原文字体库" in w for w in body["warnings"])
        serialized = json.dumps(
            {
                "catalog": body["catalog"],
                "library_catalog": body["library_catalog"],
                "warnings": body["warnings"],
                "notes": body["notes"],
            },
            ensure_ascii=False,
        )
        _assert_no_gakusan_error(serialized)
        assert "import_gakusan_fonts.py" not in serialized


@pytest.mark.skipif(not _system_fonts_ready(), reason="Windows 日文系统字体缺失")
def test_default_system_fonts_pure_kana_uses_body_single(api: Api, monkeypatch):
    _forbid_legacy_gakusan(monkeypatch)
    text = "あいうえお"
    _pid, slid, _page = _make_page_and_source(api, text, str(SYS_MEIRYO))
    res = api.post("/fonts/recognize", json={"source_id": slid, "top_k": 5})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["catalog"]["candidate_source"] == "system"
    assert body["kana_source"]["recommended"] == "body", body["kana_source"]
    assert body["combos"][0]["kind"] == "single"
    assert body["combos"][0]["single"]["family_key"] == "meiryo"
    assert body["combos"][0]["single"]["scope"] == "whole"
    # 不再把系统正文（Meiryo）当成 Gakusan Kana 假名专用字体
    assert "Gakusan" not in str(body["kana_source"].get("note") or "")
    assert "假名字体" not in str(body["kana_source"].get("note") or "")


# ---------------------------------------------------------------------------
# 2. 旧 Gakusan font_identity 行 + 目录缺失 → 回退系统字体
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not _system_fonts_ready(), reason="Windows 日文系统字体缺失")
def test_legacy_gakusan_identity_rows_fall_back_to_system_fonts(api: Api, app, monkeypatch):
    _forbid_legacy_gakusan(monkeypatch)
    res = api.post(
        "/teams/local-team/fonts",
        json={
            "fonts": [
                {
                    "kind": 1,
                    "family": "G-OTF 新ゴ Pro",
                    "family_ja": "G-OTF 新ゴ Pro",
                    "ps_names": ["GShinGoPro-R"],
                    "weights": ["R"],
                    "taxonomy": 1,
                    "script_scope": 2,
                    "source": 2,
                    "status": 1,
                }
            ]
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["created"] == 1

    # 库里有 1 条旧 Gakusan 行，但在默认系统字体目录里没有可定位文件 → 库候选为空
    faces, meta = api_fr.library_font_catalog(app.state.db)
    assert faces == [] and meta["rows"] == 1 and meta["matched_rows"] == 0

    health = api.get("/fonts/recognize/health").json()
    assert health["ok"] is True
    assert health["candidate_source"] == "system"
    assert health["library"]["mode"] == "system"
    assert health["library"]["faces"] >= 10
    _assert_no_gakusan_error(str(health.get("message") or ""))

    text = "日本語のテストあいう"
    _pid, slid, _page = _make_page_and_source(api, text, str(SYS_MSGOTHIC))
    rec = api.post("/fonts/recognize", json={"source_id": slid, "top_k": 5})
    assert rec.status_code == 200, rec.text
    body = rec.json()
    assert body["catalog"]["candidate_source"] == "system"
    assert body["combos"][0]["single"]["family_key"] == "msgothic"
    assert body["library"]["all_candidates_in_library"] is False


# ---------------------------------------------------------------------------
# 3. 显式原文字体目录
# ---------------------------------------------------------------------------
def _put_original_dir(api: Api, directory: Path) -> None:
    res = api.put(
        "/client/font-directory",
        json={"original_path": str(directory), "include_subfolders": True},
    )
    assert res.status_code == 200, res.text


def test_explicit_original_directory_used_and_missing_dir_errors(api: Api, app, tmp_path: Path):
    lib = tmp_path / "original-fonts"
    lib.mkdir()
    shutil.copy2(SYS_MSGOTHIC, lib / "msgothic.ttc")
    shutil.copy2(SYS_MEIRYO, lib / "meiryo.ttc")
    _put_original_dir(api, lib)

    health = api.get("/fonts/recognize/health").json()
    assert health["ok"] is True
    assert health["candidate_source"] == "directory"
    assert health["library"]["mode"] == "directory"
    assert health["library"]["configured"] is True
    assert [os.path.normcase(root) for root in health["library"]["roots"]] == [
        os.path.normcase(str(lib))
    ]
    assert health["kanji_fonts"] == 2
    assert health["library"]["faces"] == 2
    assert "原文字体目录" in str(health.get("message") or "")

    text = "日本語のテストあいう"
    _pid, slid, _page = _make_page_and_source(api, text, str(SYS_MSGOTHIC))
    rec = api.post("/fonts/recognize", json={"source_id": slid, "top_k": 5})
    assert rec.status_code == 200, rec.text
    body = rec.json()
    assert body["catalog"]["mode"] == "directory"
    assert body["catalog"]["candidate_source"] == "directory"
    assert body["combos"][0]["single"]["family_key"] == "msgothic"
    assert {c["family_key"] for c in body["single_candidates"]} == {"msgothic", "meiryo"}

    # 目录不存在 → 503 指向用户设置的目录，并提示留空使用系统字体（不回退/不报 F:）
    shutil.rmtree(lib)
    health_missing = api.get("/fonts/recognize/health").json()
    assert health_missing["ok"] is False
    assert health_missing["code"] == "FONT_RECOGNITION_FONTS_MISSING"
    assert health_missing["candidate_source"] == "none"
    assert str(lib) in str(health_missing["message"])
    assert "留空" in str(health_missing["message"])
    _assert_no_gakusan_error(str(health_missing["message"]))
    rec_missing = api.post("/fonts/recognize", json={"source_id": slid})
    assert rec_missing.status_code == 503
    assert rec_missing.json()["code"] == "FONT_RECOGNITION_FONTS_MISSING"
    assert str(lib) in rec_missing.json()["message"]
    assert "留空" in rec_missing.json()["message"]

    # 目录存在但没有可用字体 → FONTS_EMPTY，同样指向该目录并提示留空
    empty = tmp_path / "empty-fonts"
    empty.mkdir()
    _put_original_dir(api, empty)
    health_empty = api.get("/fonts/recognize/health").json()
    assert health_empty["ok"] is False
    assert health_empty["code"] == "FONT_RECOGNITION_FONTS_EMPTY"
    assert str(empty) in str(health_empty["message"])
    assert "留空" in str(health_empty["message"])
    _assert_no_gakusan_error(str(health_empty["message"]))


# ---------------------------------------------------------------------------
# 4. 显式 Gakusan 兼容环境变量（可选，非默认）
# ---------------------------------------------------------------------------
def test_explicit_gakusan_env_is_opt_in_compat(api: Api, tmp_path: Path, monkeypatch):
    kanji_dir = tmp_path / "gakusan-kanji"
    kana_dir = tmp_path / "gakusan-kana"
    kanji_dir.mkdir()
    kana_dir.mkdir()
    shutil.copy2(SYS_MSGOTHIC, kanji_dir / "msgothic.ttc")
    shutil.copy2(SYS_MEIRYO, kanji_dir / "meiryo.ttc")
    shutil.copy2(SYS_MEIRYO, kana_dir / "meiryo.ttc")
    monkeypatch.setenv(R.ENV_KANJI_DIR, str(kanji_dir))
    monkeypatch.setenv(R.ENV_KANA_DIR, str(kana_dir))

    health = api.get("/fonts/recognize/health").json()
    assert health["ok"] is True
    assert health["candidate_source"] == "gakusan"
    assert health["kanji_fonts"] == 2 and health["kana_fonts"] == 1
    assert "Gakusan" in str(health.get("message") or "")

    text = "日本語のテストあいう"
    _pid, slid, _page = _make_page_and_source(api, text, str(SYS_MSGOTHIC))
    rec = api.post("/fonts/recognize", json={"source_id": slid, "top_k": 5})
    assert rec.status_code == 200, rec.text
    body = rec.json()
    assert body["catalog"]["mode"] == "gakusan"
    assert body["catalog"]["candidate_source"] == "gakusan"
    assert body["kanji"][0]["family_key"] == "msgothic"
    assert body["kana"][0]["family_key"] == "meiryo"


def test_explicit_env_missing_reports_env_dir_not_f(api: Api, tmp_path: Path, monkeypatch):
    missing = tmp_path / "missing-gakusan"
    monkeypatch.setenv(R.ENV_KANJI_DIR, str(missing))
    monkeypatch.setenv(R.ENV_KANA_DIR, str(tmp_path / "missing-kana"))
    health = api.get("/fonts/recognize/health").json()
    assert health["ok"] is False
    assert health["code"] == "FONT_RECOGNITION_FONTS_MISSING"
    assert str(missing) in str(health["message"])
    _assert_no_gakusan_error(str(health["message"]))


# ---------------------------------------------------------------------------
# 5. 批量识别：默认系统字体候选
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not _system_fonts_ready(), reason="Windows 日文系统字体缺失")
def test_batch_recognition_uses_system_fonts_by_default(api: Api, app, monkeypatch):
    _forbid_legacy_gakusan(monkeypatch)
    pid, _slid, _page = _make_page_and_source(api, "日本語のテストあいう", str(SYS_MSGOTHIC))
    created = api.post(
        "/automation/fonts/recognize-batch",
        json={"project_id": pid, "target_language": "zh-CN"},
    )
    assert created.status_code == 202, created.text
    body = _wait_batch(api, created.json()["id"])
    assert body["status"] == "done", body
    assert body["errors"] == []
    assert body["progress"]["sources_done"] == 1
    assert body["progress"]["applied"] == 1
    assert body["progress"]["by_kind"].get("single") == 1
    rows = app.state.db.query_all(
        "SELECT * FROM typeset_font WHERE pid = ? AND target_language = 'zh-CN'", (pid,)
    )
    assert len(rows) == 1
    row = dict(rows[0])
    assert row["original_family_key"] == "1|msgothic|n"
    assert "ゴシック" in str(row["original_text"])
    assert row["weight"] == "R"


# ---------------------------------------------------------------------------
# 6. 「译文按字体渲染」：字体目录接口默认系统/用户字体目录（显式设置时用用户目录）
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not _system_fonts_ready(), reason="Windows 日文系统字体缺失")
def test_typeset_font_directory_api_defaults_to_system_and_honors_setting(
    api: Api, tmp_path: Path
):
    res = api.get("/client/font-directory/fonts?kind=1")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["exists"] is True
    roots = [
        str(root.get("directory") or "") if isinstance(root, dict) else str(root)
        for root in (body.get("roots") or [])
    ]
    system_root = os.path.normcase(os.path.abspath(lf._system_font_dir()))
    assert any(os.path.normcase(root) == system_root for root in roots), roots
    assert all("F:\\" not in root and "F:/" not in root for root in roots)
    fonts = body["fonts"]
    assert len(fonts) >= 10
    names = {str(name) for entry in fonts for name in (entry.get("family_names") or [])}
    assert "MS Gothic" in names and "Meiryo" in names
    msgothic = next(entry for entry in fonts if str(entry.get("file", "")).lower() == "msgothic.ttc")
    # FontFace 加载路径：按相对路径读取字体字节
    get = api.get(
        "/client/font-directory/fonts/file", params={"file": msgothic["file"], "kind": 1}
    )
    assert get.status_code == 200, get.text
    assert get.content[:4] == b"ttcf" and len(get.content) > 100_000

    # 用户显式设置原文字体目录 → 译文预览字体也只用该目录
    lib = tmp_path / "preview-fonts"
    lib.mkdir()
    shutil.copy2(SYS_MSGOTHIC, lib / "msgothic.ttc")
    _put_original_dir(api, lib)
    res2 = api.get("/client/font-directory/fonts?kind=1")
    assert res2.status_code == 200, res2.text
    body2 = res2.json()
    roots2 = [
        str(root.get("directory") or "") if isinstance(root, dict) else str(root)
        for root in (body2.get("roots") or [])
    ]
    assert [os.path.normcase(root) for root in roots2] == [os.path.normcase(str(lib))]
    assert [entry["file"] for entry in body2["fonts"]] == ["msgothic.ttc"]
    get2 = api.get("/client/font-directory/fonts/file?file=msgothic.ttc&kind=1")
    assert get2.status_code == 200 and get2.content[:4] == b"ttcf"
