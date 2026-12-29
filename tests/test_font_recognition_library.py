"""task-265：字体识别库驱动候选（kind=1 原文 + kind=2 备选替换）+ 整句 single + 原文字体优先。

覆盖：
- `library_font_catalog`：按 font_directory（original / replacement_paths + include_subfolders）定位
  kind=1/2 字体文件；PS 名匹配；假名专用（script_scope=1 / taxonomy=5）→ library_kana；
- 库里有字体文件时**不依赖** Gakusan 硬编码目录（F: 不可用也能识别）；health 报 library 候选数；
- 设计/正文整句 single 候选（假名+汉字统一打分）；未配对 kana_only 在短文本不再压过整句 single；
- 原文库与备选库近似（分差 ≤ 0.03）→ 原文字体优先（近重复备选不占 single）；
- kind=2 备选替换字体库的字体文件也参与候选。
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_font_recognition import (  # noqa: E402
    _fake_cand,
    _make_page_and_source,
    _render,
    _png_bytes,
    sys_font_catalog,
)
from test_v1compat import Api, api, app, new_project, upload_file, create_source  # noqa: E402
from moeflow_client.api import font_recognition as api_fr  # noqa: E402
from moeflow_client.fonts import recognition as R  # noqa: E402

WIN_FONTS = Path(r"C:\Windows\Fonts")
BOX = [0.0, 0.0, 1.0, 0.0, 1.0, 1.0, 0.0, 1.0]


def _copy_font_dir(tmp_path: Path, sys_font_catalog) -> Path:
    """msgothic → 原文 body；meiryo → kana_only；两个放同一目录（模拟 .demo 字体库目录）。"""
    lib = tmp_path / "library-fonts"
    lib.mkdir()
    shutil.copy2(sys_font_catalog["kanji_dir"] / "msgothic.ttc", lib / "msgothic.ttc")
    shutil.copy2(sys_font_catalog["kana_dir"] / "meiryo.ttc", lib / "meiryo.ttc")
    return lib


def _import_sys_fonts(api: Api, sys_font_catalog) -> None:
    items = R.library_items_from_catalog(sys_font_catalog["catalog"])
    res = api.post("/teams/local-team/fonts", json={"fonts": items})
    assert res.status_code == 200, res.text
    assert res.json()["created"] == 2


def test_library_driven_recognition_without_gakusan_dirs(
    sys_font_catalog, api: Api, app, monkeypatch, tmp_path: Path
):
    """导入字体库 + 设置字体目录后：库驱动候选可用，**不需要** F: Gakusan 目录（证明不是硬编码目录）。"""
    text = "日本語のテストあいう"
    _pid, slid, _page = _make_page_and_source(api, text, sys_font_catalog["kanji_font"])
    lib_dir = _copy_font_dir(tmp_path, sys_font_catalog)
    put = api.put(
        "/client/font-directory",
        json={"original_path": str(lib_dir), "include_subfolders": True},
    )
    assert put.status_code == 200, put.text
    _import_sys_fonts(api, sys_font_catalog)

    # 库索引：kind=1 → 2 faces；msgothic 是正文；meiryo 是假名专用（script_scope=1/taxonomy=5）
    db = app.state.db
    faces, meta = api_fr.library_font_catalog(db)
    assert meta["faces"] == 2 and meta["kind1_faces"] == 2 and meta["kind2_faces"] == 0
    assert meta["matched_rows"] == 2 and meta["skipped_cmap"] == 0
    by_fk = {f.family_key: f for f in faces}
    assert set(by_fk) == {"msgothic", "meiryo"}
    assert by_fk["msgothic"].group == "library" and by_fk["msgothic"].library_kind == 1
    assert by_fk["meiryo"].group == "library_kana" and by_fk["meiryo"].library_kind == 1
    assert all(f.cmap_bits and len(f.cmap_bits) == 8192 for f in faces)

    # 把 Gakusan 硬编码目录指向不存在 → 若走旧 load_catalog 会 503；库驱动应照常成功
    monkeypatch.setenv(R.ENV_KANJI_DIR, str(tmp_path / "missing-kanji"))
    monkeypatch.setenv(R.ENV_KANA_DIR, str(tmp_path / "missing-kana"))
    res = api.post("/fonts/recognize", json={"source_id": slid})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["catalog"]["mode"] == "library"
    assert body["catalog"]["candidate_source"] == "library"
    assert body["catalog"]["library_fonts"] == 2
    assert body["library_catalog"]["faces"] == 2 and body["library_catalog"]["kind1_faces"] == 2
    assert body["library"]["all_candidates_in_library"] is True
    assert body["library"]["candidate_library_kinds"] == [1]
    # 整句 single（假名+汉字统一打分）出现 msgothic；不再只有假名/汉字两半
    assert body["combos"], body
    assert body["combos"][0]["kind"] == "single"
    assert body["combos"][0]["single"]["family_key"] == "msgothic"
    assert body["combos"][0]["in_library"] is True
    assert body["combos"][0]["single"]["in_library"] is True
    assert body["kana"][0]["family_key"] == "meiryo"
    assert body["single_candidates"] and body["single_candidates"][0]["family_key"] == "msgothic"

    # health：库驱动 ok=true / candidate_source=library / library 候选数；即使 Gakusan 目录缺失
    health = api.get("/fonts/recognize/health").json()
    assert health["ok"] is True
    assert health["candidate_source"] == "library"
    assert health["library"]["faces"] == 2
    assert health["kanji_fonts"] == 1 and health["kana_fonts"] == 1


def test_kind2_replacement_library_fonts_join_candidates(
    sys_font_catalog, api: Api, app, monkeypatch, tmp_path: Path
):
    """备选替换字体库（kind=2）+ replacement_paths 的字体文件也参与候选（整句 single, library_kind=2）。"""
    yu = WIN_FONTS / "YuGothR.ttc"
    if not yu.is_file():
        pytest.skip("YuGothR.ttc 缺失")
    repl = tmp_path / "replacement-fonts"
    repl.mkdir()
    shutil.copy2(yu, repl / "YuGothR.ttc")
    # 只放替换路径（原文不配置 → original 跟随 all；库内只有 kind2 时不会因没有 kind1 目录而失败）
    put = api.put(
        "/client/font-directory",
        json={
            "replacement_paths": [
                {"language": "ja", "path": str(repl), "include_subfolders": True}
            ]
        },
    )
    assert put.status_code == 200, put.text
    # kind=2 备选替换字体：family=Yu Gothic（与 YuGothR.ttc name 表一致），权重 R
    r = api.post(
        "/teams/local-team/fonts",
        json={
            "family": "Yu Gothic",
            "family_ja": "Yu Gothic",
            "kind": 2,
            "target_language": "zh-CN",
            "weights": ["R"],
        },
    )
    assert r.status_code == 200, r.text
    db = app.state.db
    faces, meta = api_fr.library_font_catalog(db)
    assert meta["kind2_faces"] >= 1
    kind2 = [f for f in faces if f.library_kind == 2]
    assert any(f.family_key == "yugothic" for f in kind2), [(f.family_key, f.weight) for f in kind2]
    assert any(f.group == "library" for f in kind2)

    # 用 Yu Gothic 渲染 → 整句 single 候选含 kind2 的 yu-gothic（library_kind=2）
    img = _render("日本語のテストあいう", kana_font=str(yu), kanji_font=str(yu))
    res = R.recognize_text("日本語のテストあいう", img, top_k=5, library_fonts=faces)
    assert res["catalog"]["mode"] == "library"
    assert res["catalog"]["library_kind_fonts"]["2"] >= 1
    assert any(c.get("library_kind") == 2 for c in res["single_candidates"]), res["single_candidates"]
    assert any(c.get("library_kind") == 2 for c in res["combos"]), res["combos"]


def test_filter_library_singles_prefers_original_library():
    def cand(key, score, kind):
        return {"family_key": key, "family": key, "family_en": key, "score": score, "library_kind": kind}

    # 备选库仅比原文库高 0.01（≤0.03）→ 近重复，丢备选；明显更高（0.06）→ 保留
    out = R.filter_library_singles(
        [cand("a-otffolkpron", 0.70, 1), cand("masirofolk", 0.71, 2), cand("other", 0.62, 1)]
    )
    assert [c["family_key"] for c in out] == ["a-otffolkpron", "other"]
    out2 = R.filter_library_singles(
        [cand("a-otffolkpron", 0.70, 1), cand("masirofolk", 0.76, 2)]
    )
    assert {c["family_key"] for c in out2} == {"a-otffolkpron", "masirofolk"}
    # 没有原文库候选 → 备选全部保留
    out3 = R.filter_library_singles([cand("masirofolk", 0.70, 2)])
    assert [c["family_key"] for c in out3] == ["masirofolk"]


def test_build_combos_library_single_and_short_text_kana_demote():
    kana = _fake_cand("g-otfneotodaystd", 0.78, family="G-OTF ネオツデイ Std", weight="L")
    kanji = _fake_cand("g-otffutogob101pro", 0.65, group="kanji", family="G-OTF 太ゴB101 Pro", weight="B")
    single = _fake_cand("ap-otffolkpron", 0.72, group="library", family="A P-OTF フォーク ProN", weight="M")
    single["library_kind"] = 1
    single["short_name"] = "フォーク"

    # 2026-12-27 01:24（lead 纠偏）：排序只按**最终置信度（分数）全局降序**，不再用 tier 把未配对 kana_only 压到整句后面。
    # 所以 0.78 (kana_only) > 0.72 (single) → kana_only 第 1、single 第 2；分数不扣、行不隐藏。
    rows = R.build_combos(
        kana_all=[kana], kanji_all=[kanji], kana_source={"recommended": "kana"},
        kana_pairs={}, library_singles=[single], has_kana=True, has_kanji=True,
        demote_unpaired_kana_only=True,
    )
    assert [r["kind"] for r in rows] == ["kana_only", "single"]
    assert rows[0]["score"] == 0.78 and rows[1]["kind"] == "single" and rows[1]["score"] == 0.72
    assert rows[1]["single"]["family_key"] == "ap-otffolkpron" and rows[1]["display"] == "フォーク 72%"
    assert rows[1]["apply"] == {"original_family_key": "1|ap-otffolkpron|n", "weight": "M"}
    assert rows[1]["combo_kind"] == "single_unified"
    kana_rows = [r for r in rows if r["kind"] == "kana_only"]
    assert len(kana_rows) == 1 and kana_rows[0]["score"] == 0.78  # 分数原样（不扣分）
    assert kana_rows[0]["kana_unpaired"] is True and kana_rows[0]["has_kanji"] is True
    assert "只扫假名" in (kana_rows[0]["note"] or "") and "非整句" in (kana_rows[0]["note"] or "")
    # 2026-12-27：rank 改为全局连续编号（按 combos 列表顺序 1,2,…），按分数降序。
    assert [r["rank"] for r in rows] == [1, 2]
    assert [r["rank"] for r in rows if r["kind"] == "kana_only"] == [1]

    # 纯假名（原文没有汉字）：假名专用字体是对口类别 → 未配对 kana_only 排第一，整句 single 在后
    rows2 = R.build_combos(
        kana_all=[kana], kanji_all=[kanji], kana_source={"recommended": "kana"},
        kana_pairs={}, library_singles=[single], has_kana=True, has_kanji=False,
    )
    assert rows2[0]["kind"] == "kana_only" and rows2[0]["kana"]["family_key"] == "g-otfneotodaystd"
    assert rows2[0]["has_kanji"] is False
    assert rows2[1]["kind"] == "single" and rows2[1]["single"]["family_key"] == "ap-otffolkpron"

    # 没有 library_singles → 不产生 single；未配对假名专用照常展示（只扫假名）
    rows3 = R.build_combos(
        kana_all=[kana], kanji_all=[kanji], kana_source={"recommended": "kana"}, kana_pairs={}
    )
    assert [r["kind"] for r in rows3] == ["kana_only"]
    assert rows3[0]["kana"]["family_key"] == "g-otfneotodaystd"


def test_pure_kana_whole_pool_includes_kana_pool_faces(
    sys_font_catalog, api: Api, app, monkeypatch, tmp_path: Path
):
    """task-288（用户 23:54 纠正）：「没有汉字 → 只以字体的假名部分识别（不是只用假名字体）」。

    纯假名（原文无汉字）时：假名专用字体（library_kana）也进 `whole_pool_base`，与正文字体同池、
    同 scale（whole_sfs）、同样本（前 N 假名）用 single_unified 打分，按分数一起排序；
    不再只由 kana_only（kana_pool 旧口径 sfs）代表假名专用字体。
    """
    from PIL import Image
    from PIL import ImageFont
    from PIL import ImageDraw

    # 白底黑字图：假名用正文 msgothic 渲染，逐字画（不依赖测试夹具的生图 helper）
    text = "ここは…？"
    sfs = sys_font_catalog["kanji_font"]
    font = ImageFont.truetype(sfs, 44)
    img = Image.new("RGB", (44 * len(text) + 60, 110), "white")
    draw = ImageDraw.Draw(img)
    for i, ch in enumerate(text):
        draw.text((30 + i * 44, 30), ch, font=font, fill="black")

    # 假名专用字体（meiryo）+ 正文字体（msgothic）各一份 library face
    # cmap 覆盖测试用字（covers() 按位图判断，没给 cmap 会被 cover_fonts 过滤掉）
    _cmap_bits = R._encode_cmap({ord(ch) for ch in text + "漢字"})
    library_faces = [
        R.CatalogFont(
            path=sfs, file="msgothic.ttc", group="library", family="MS Gothic", family_en="MS Gothic",
            family_key="msgothic", variant_family="MS Gothic", variant_family_en="MS Gothic",
            is_jo=False, weight="R", weight_raw="R", ps_name="", cmap_bits=_cmap_bits, library_kind=1,
        ),
        R.CatalogFont(
            path=sys_font_catalog["kana_font"], file="meiryo.ttc", group="library_kana",
            family="Meiryo", family_en="Meiryo", family_key="meiryo", variant_family="Meiryo",
            variant_family_en="Meiryo", is_jo=False, weight="R", weight_raw="R", ps_name="",
            cmap_bits=_cmap_bits, library_kind=1,
        ),
    ]

    # ---- 1) 真跑一次：数据驱动断言（不 mock）→ whole/single_unified 里两种池的 family 都在 ----
    res = R.recognize_text(text, img, top_k=5, library_fonts=library_faces)
    assert res["catalog"]["mode"] == "library"
    assert res["script"]["kanji_scored"] == ""
    assert res["script"]["kana_scored"] and res["script"]["whole_scored"] == res["script"]["kana_scored"]
    singles = [c for c in res["combos"] if c["kind"] == "single"]
    single_keys = {c["single"]["family_key"] for c in singles}
    # 假名专用字体（meiryo）进同池 whole 评分，不再是 only kana_only
    assert "meiryo" in single_keys, singles
    assert "msgothic" in single_keys, singles
    for c in singles:
        assert c["combo_kind"] == "single_unified" and c["scope"] == "whole"
        assert c["samples"]["whole"] == "こは"  # 前 4 假名前 2 个实际存在字符（こ は）
        assert c["samples"]["kanji"] == "" and c["samples"]["kana"] == c["samples"]["whole"]
        assert c["used_chars"] == len(c["samples"]["whole"])
    # single 行按分数降序（rank 同类 1..n）
    assert [c["score"] for c in singles] == sorted((c["score"] for c in singles), reverse=True)
    # 同 family 的 kana_only（若 ≥60%）与 single 并存时，不要求 single 一定排在前（旧排序 guard 仍在）；
    # 但两者分数口径不同，kana_only 是 kana_pool 旧尺度、single 是 whole_sfs 同池——都要带得出。
    kana_only = [c for c in res["combos"] if c["kind"] == "kana_only"]
    for k in kana_only:
        assert k["combo_kind"] == "kana_only" and k["scope"] == "kana"
        assert "meiryo" == k["kana"]["family_key"]

    # ---- 2) 直接校验 whole_pool_base 行为：拦截 score_group_fast，记录 whole 调用收到的字体池 ----
    calls = []
    real_score = R.score_group_fast

    def spy(ink, em, chars, fonts, **kw):
        calls.append({"chars": list(chars), "fonts": [f.family_key for f in fonts], "scale": kw.get("scale_factors")})
        return real_score(ink, em, chars, fonts, **kw)

    monkeypatch.setattr(R, "score_group_fast", spy)
    R.recognize_text(text, img, top_k=5, library_fonts=library_faces)
    # 纯假名样本 ["こ","は"] 会被调用两次：一次是 kana_pool（假名专用字体旧口径，只含 meiryo、旧尺度），
    # 一次是 whole 池（whole_pool_base = kanji_pool + kana_pool，同尺度 whole_sfs）——按池成员区分
    whole_calls = [c for c in calls if c["chars"] == ["こ", "は"] and len(c["fonts"]) > 1]
    # whole 调用里：同时有正文和假名专用的 face，且用 whole scale_factors（6 档）
    assert len(whole_calls) == 1
    assert set(whole_calls[0]["fonts"]) == {"msgothic", "meiryo"}
    assert list(whole_calls[0]["scale"]) == list(R.LIBRARY_SCALE_FACTORS)
    # 对照：kana_pool 旧口径调用只含假名专用 face（库模式 SFS 3 档）
    kana_pool_calls = [c for c in calls if c["chars"] == ["こ", "は"] and c["fonts"] == ["meiryo"]]
    assert len(kana_pool_calls) == 1 and list(kana_pool_calls[0]["scale"]) == list(R.SCALE_FACTORS)

    # ---- 3) 有汉字时：假名专用字体不混入 whole 池（保持原行为）----
    calls.clear()
    img2 = Image.new("RGB", (44 * 5 + 60, 110), "white")
    d2 = ImageDraw.Draw(img2)
    for i, ch in enumerate("ここは漢字"):
        d2.text((30 + i * 44, 30), ch, font=font, fill="black")
    res2 = R.recognize_text("ここは漢字", img2, top_k=5, library_fonts=library_faces)
    whole_with_kanji = [c for c in calls if "漢" in c["chars"]]
    assert whole_with_kanji, calls
    assert all("meiryo" not in c["fonts"] for c in whole_with_kanji), whole_with_kanji
    assert all("msgothic" in c["fonts"] for c in whole_with_kanji)
    assert res2["script"]["kanji_scored"] == "漢字"
