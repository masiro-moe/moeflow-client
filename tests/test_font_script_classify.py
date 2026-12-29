# -*- coding: utf-8 -*-
"""task-283：字体「假名专用」自动分类（cmap 字形覆盖）+ 导入自动写入 + 手动改分类的测试。

覆盖：
* 「通过字体数字/字符」= 读字体文件 cmap 的字形覆盖（假名码点数 / 汉字码点数）：
  - 纯假名（无汉字、假名 ≥ 40）→ kana_only → 自动写 taxonomy=5 / script_scope=1；
  - 有成体系汉字（≥ 500）→ body → script_scope=2、taxonomy 保持 0（未知，不误判成假名专用）；
  - 数据不足/无 cmap/坏文件 → unknown，不写（保持 0/0）；
* 名字线索（アンチック/Antique/Neotoday/かな/kana）只作提示，绝不单独自动写入；
* 导入时调用方显式给了 taxonomy 或 script_scope（哪怕 0）→ 完全尊重，不覆盖；
* 导入时自动按「当前字体目录里扫到的字体文件」匹配（PS 名优先 → 家族名）后读 cmap；
* 手动改分类：PUT taxonomy=5 时 script_scope 同步 1；PUT taxonomy=0 时把 script_scope=1 同步回 0，
  之后 `_is_kana_family` / 字体列表分组 `kana_pair` 补全 / 前端 `isKanaFont` 判定口径一致；
* 扫描接口 `GET /client/font-directory/fonts` 返回 `script` 字段（假名/汉字码点数 + 判定）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_v1compat import Api, api, app  # noqa: E402,F401  （fixtures）
from moeflow_client.api import local_fonts  # noqa: E402
from moeflow_client.fonts import script_classify as sc  # noqa: E402

TEAM = "local-team"
# 假名（与后端 fonts/script_classify._is_kana 同口径，跟真实森澤字体实测一致）：
# 平假名 U+3041–3096（86 个）；片假名 U+30A1–30F6（86 个）；加长音符 ー U+30FC（1 个）= 173。
# 不含：ゝゞ（U+309D–309E）与 ヽヾ（U+30FD–30FE）、浊点/半浊点 U+3097–309A、中点 U+30FB、
# ヷヸヹヺ U+30F7–30FA、半角片假名 —— 只计「能独立成字」的假名，不计标记。
HIRAGANA = list(range(0x3041, 0x3097))
KATAKANA = list(range(0x30A1, 0x30F7))
LONG_MARK = 0x30FC
KANJI = [0x4E00 + i for i in range(600)]


@pytest.fixture(autouse=True)
def _clear_caches():
    local_fonts._FONT_META_CACHE.clear()
    local_fonts._FONT_SCRIPT_CACHE.clear()
    yield
    local_fonts._FONT_META_CACHE.clear()
    local_fonts._FONT_SCRIPT_CACHE.clear()


def build_font(
    path: Path,
    *,
    family: str,
    family_ja: str = "",
    ps: str | None = None,
    cmap: list[int] | None = None,
    with_cmap: bool = True,
) -> Path:
    """合成字体（fontTools FontBuilder）：可指定 cmap 码点；with_cmap=False 时不建 cmap 表。"""
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen

    path.parent.mkdir(parents=True, exist_ok=True)
    fb = FontBuilder(1000, isTTF=True)
    codes = sorted(set(cmap or []))
    glyph_names = [".notdef"] + ["g%05d" % cp for cp in codes]
    fb.setupGlyphOrder(glyph_names)
    pen = TTGlyphPen(None)
    glyph = pen.glyph()
    fb.setupGlyf({name: glyph for name in glyph_names})
    fb.setupHorizontalMetrics({name: (1000, 0) for name in glyph_names})
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    if with_cmap:
        fb.setupCharacterMap({cp: "g%05d" % cp for cp in codes})
    names = {1: family, 2: "Regular", 4: family, 6: ps or family.replace(" ", "")}
    names[16] = family
    if family_ja:
        names[1] = family
    fb.setupNameTable(names)
    if family_ja:
        from fontTools.ttLib.tables._n_a_m_e import makeName

        fb.font["name"].names.append(makeName(family_ja, 1, 3, 1, 0x0411))
        fb.font["name"].names.append(makeName(family_ja, 16, 3, 1, 0x0411))
    # 没有 cmap 表时 setupOS2 会要求先建 cmap → 传一个全 0 的 unicode range（不读 cmap 表）
    fb.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200,
                usWeightClass=400, fsSelection=0x40,
                ulUnicodeRange1=0, ulUnicodeRange2=0, ulUnicodeRange3=0, ulUnicodeRange4=0)
    fb.setupPost()
    fb.save(str(path))
    return path


def set_dir(api: Api, directory: Path | str) -> None:
    r = api.put("/client/font-directory", json={"path": str(directory)})
    assert r.status_code == 200, r.text[:300]


def add_font(api: Api, payload: dict) -> dict:
    res = api.post("/teams/local-team/fonts", json=payload)
    assert res.status_code == 200, res.text[:500]
    return res.json()["font"]


# ===========================================================================
# 1. 纯函数：码点 → 判定
# ===========================================================================
def test_classify_cmap_codepoints_kana_only_vs_body_vs_unknown():
    kana_only = sc.classify_cmap_codepoints(HIRAGANA + KATAKANA + [LONG_MARK, 0x3000, ord("A")])
    assert kana_only["kind"] == "kana_only" and kana_only["source"] == "cmap"
    assert kana_only["kana_glyphs"] == len(HIRAGANA) + len(KATAKANA) + 1
    assert kana_only["kanji_glyphs"] == 0

    body = sc.classify_cmap_codepoints(HIRAGANA + KATAKANA + KANJI + [ord("0")])
    assert body["kind"] == "body"
    assert body["kanji_glyphs"] == len(KANJI)
    assert body["kana_glyphs"] == len(HIRAGANA) + len(KATAKANA)

    # 少于阈值 / 无假名 → 不猜
    assert sc.classify_cmap_codepoints(HIRAGANA[:10])["kind"] == "unknown"
    assert sc.classify_cmap_codepoints(KANJI[:100])["kind"] == "unknown"
    assert sc.classify_cmap_codepoints([ord("A"), ord("1")])["kind"] == "unknown"
    assert sc.classify_cmap_codepoints([])["kind"] == "unknown"
    # 一个字也算汉字 → 绝不当假名专用（宁可不判，也不把带汉字的设计字体误判成假名专用）
    mixed = sc.classify_cmap_codepoints(HIRAGANA + KATAKANA + [0x4E00])
    assert mixed["kind"] == "unknown" and mixed["kanji_glyphs"] == 1
    # 假名的「浊点/重复标记/半角片假名」不算假名基数；ー 算
    assert sc._is_kana(0x3099) is False and sc._is_kana(0x309A) is False and sc._is_kana(0x30FC) is True
    assert sc._is_kana(0x309D) is False and sc._is_kana(0x30FD) is False and sc._is_kana(0x30FB) is False
    assert sc._is_kana(0xFF76) is False  # 半角片假名 ヒ 不算（避免只含半角片假名的装饰字体误判）


def test_name_kana_hint_is_hint_only():
    assert sc.name_kana_hint("A-OTF アンチック Std", "A-OTF Antique Std")
    assert sc.name_kana_hint("A-OTF Antique Std")  # 只给英文 normalized family 也能命中 antiquestd
    assert sc.name_kana_hint("A P-OTF 小琴京かな StdN R")
    assert sc.name_kana_hint("Gakusan Kana") and sc.name_kana_hint("ネオツデイ Std")
    assert not sc.name_kana_hint("A P-OTF 新ゴ Pr6N")
    assert not sc.name_kana_hint("A P-OTF 新丸ゴ Pr6N")
    assert not sc.name_kana_hint("A P-OTF リュウミン Pr6N")
    assert not sc.name_kana_hint("")
    # 只提示：名字带 アンチック/Antique，但没给到 cmap 结论时不自动写入
    analysis = sc.classify_from_meta(None, family_names=["A-OTF アンチック Std", "A-OTF Antique Std"])
    assert analysis["name_hint"] is True and analysis["kind"] == "unknown"
    resolved = sc.resolve_import_classification({}, analysis=analysis)
    assert resolved["taxonomy"] is None and resolved["script_scope"] is None and resolved["auto"] is False


def test_resolve_import_classification_rules():
    kana = {"kind": "kana_only", "source": "cmap", "kana_glyphs": 90, "kanji_glyphs": 0, "name_hint": True}
    body = {"kind": "body", "source": "cmap", "kana_glyphs": 90, "kanji_glyphs": 600, "name_hint": False}
    # 自动：两个字段都没给 → 写
    r = sc.resolve_import_classification({}, analysis=kana)
    assert (r["taxonomy"], r["script_scope"], r["auto"]) == (5, 1, True)
    r = sc.resolve_import_classification({}, analysis=body)
    assert (r["taxonomy"], r["script_scope"], r["auto"]) == (0, 2, True)
    # 显式（含 0）→ 不覆盖、不补写
    for payload in ({"taxonomy": 0}, {"taxonomy": 5, "script_scope": 1}, {"script_scope": 0},
                    {"taxonomy": 1}, {"scriptScope": 2}, {"taxonomy": 0, "script_scope": 0}):
        r = sc.resolve_import_classification(payload, analysis=kana)
        assert r["taxonomy"] is None and r["script_scope"] is None and r["auto"] is False, payload


def test_analyze_real_fonts_cmap_glyph_coverage():
    """真实字体（本机字体目录；不存在则跳过）：Gakusan 系列 fm 已挂整套汉字的假名专用字体
    **不会**被 cmap 误判成 kana_only；其家族名给出 name_hint 提示。"""
    root = Path(os.environ.get("MOEFLOW_FONT_SAMPLE_DIR", str(Path(__file__).resolve().parent / "fixtures" / "font_samples")))
    antique = root / "G-OTF アンチック Std AN M.otf"
    body_font = root / "G-OTF 新ゴ Pro R.otf"
    if not antique.exists() or not body_font.exists():
        pytest.skip("本机没有 G-OTF 实测字体")
    assert sc.analyze_font_file(str(antique))["kind"] == "body"  # 实测：cmap 有整套汉字（175 假名 / 6778 汉字）
    assert sc.analyze_font_file(str(body_font))["kind"] == "body"
    assert sc.name_kana_hint("G-OTF アンチック Std") is True
    # 坏路径 / 非字体文件 → unknown，不抛异常
    assert sc.analyze_font_file(str(root / "不存在.otf"))["kind"] == "unknown"
    assert sc.analyze_font_file(__file__)["kind"] == "unknown"


# ===========================================================================
# 2. 导入自动分类（单条 / 批量 / 显式尊重）
# ===========================================================================
def test_import_cmap_auto_classifies_kana_only_and_body(api: Api, tmp_path: Path):
    font_dir = tmp_path / "fonts-auto"
    build_font(font_dir / "kana.ttf", family="Kana Only Test", family_ja="かな専用テスト",
               ps="KanaOnlyTest-Regular", cmap=HIRAGANA + KATAKANA + [LONG_MARK])
    build_font(font_dir / "body.ttf", family="Body Test Sans", ps="BodyTestSans-Regular",
               cmap=HIRAGANA + KATAKANA + KANJI)
    build_font(font_dir / "nocmap.ttf", family="No Cmap Test", ps="NoCmapTest-Regular", with_cmap=False)
    set_dir(api, font_dir)

    # 扫描接口：带 script（数字）
    scanned = api.get("/client/font-directory/fonts").json()
    by_name = {item["file"]: item for item in scanned["fonts"]}
    assert by_name["kana.ttf"]["script"]["kind"] == "kana_only"
    assert by_name["kana.ttf"]["script"]["kana_glyphs"] == len(HIRAGANA) + len(KATAKANA) + 1
    assert by_name["body.ttf"]["script"]["kind"] == "body"
    assert by_name["body.ttf"]["script"]["kanji_glyphs"] == len(KANJI)
    assert by_name["nocmap.ttf"]["script"]["kind"] == "unknown"

    # ① 单条：前端只给名字/字重（不带 taxonomy / script_scope）→ 后端按 cmap 自动写
    kana_font = add_font(api, {"family": "Kana Only Test", "familyJa": "かな専用テスト",
                               "psNames": ["KanaOnlyTest-Regular"], "kind": 1, "source": 2})
    assert kana_font["taxonomy"] == 5 and kana_font["script_scope"] == 1
    body_font = add_font(api, {"family": "Body Test Sans", "psNames": ["BodyTestSans-Regular"], "kind": 1})
    assert body_font["taxonomy"] == 0 and body_font["script_scope"] == 2
    nocmap_font = add_font(api, {"family": "No Cmap Test", "psNames": ["NoCmapTest-Regular"], "kind": 1})
    assert nocmap_font["taxonomy"] == 0 and nocmap_font["script_scope"] == 0

    # ② 批量：同样自动
    res = api.post("/teams/local-team/fonts", json={"fonts": [
        {"family": "Batch Kana", "psNames": ["BatchKana-Regular"], "kind": 1},
    ]})
    assert res.json()["fonts"][0]["taxonomy"] == 0  # 目录里没有该文件 → 不猜

    # ③ 显式给了 taxonomy / script_scope（哪怕 0）→ 完全尊重（重导已改过的分类不被自动改回）
    manual0 = add_font(api, {"family": "Kana Only Test", "psNames": ["KanaOnlyTest-Regular"],
                            "kind": 1, "taxonomy": 0, "scriptScope": 0})
    assert manual0["taxonomy"] == 0 and manual0["script_scope"] == 0
    manual1 = add_font(api, {"family": "Body Test Sans", "psNames": ["BodyTestSans-Regular"],
                            "kind": 1, "taxonomy": 5, "scriptScope": 1})
    assert manual1["taxonomy"] == 5 and manual1["script_scope"] == 1

    # ④ 名字线索（Kana/Antique）但没有文件 cmap → 不自动写入
    hinted = add_font(api, {"family": "A-OTF Antique Std", "familyJa": "A-OTF アンチック Std",
                            "psNames": ["AntiqueStd-ANM"], "kind": 1})
    assert hinted["taxonomy"] == 0 and hinted["script_scope"] == 0


def test_import_batch_auto_classifies_from_directory(api: Api, tmp_path: Path):
    font_dir = tmp_path / "fonts-batch"
    build_font(font_dir / "kana.ttf", family="Batch Kana Auto", ps="BatchKanaAuto-Regular",
               cmap=HIRAGANA + KATAKANA)
    build_font(font_dir / "body.ttf", family="Batch Body Auto", ps="BatchBodyAuto-Regular",
               cmap=HIRAGANA + KATAKANA + KANJI)
    set_dir(api, font_dir)
    res = api.post("/teams/local-team/fonts", json={"fonts": [
        {"family": "Batch Kana Auto", "psNames": ["BatchKanaAuto-Regular"], "kind": 1, "taxonomy": 0, "scriptScope": 0},
        {"family": "Batch Kana Auto", "psNames": ["BatchKanaAuto-Regular"], "kind": 1, "weights": ["B"]},
        {"family": "Batch Body Auto", "psNames": ["BatchBodyAuto-Regular"], "kind": 1},
        {"family": "Batch Manual", "kind": 1, "taxonomy": 0},
    ]})
    body = res.json()
    assert body["failed"] == []
    fonts = {(f["family"], f["weight_key"]): f for f in body["fonts"]}
    assert fonts[("Batch Kana Auto", "R")]["taxonomy"] == 0 and fonts[("Batch Kana Auto", "R")]["script_scope"] == 0
    assert fonts[("Batch Kana Auto", "B")]["taxonomy"] == 5 and fonts[("Batch Kana Auto", "B")]["script_scope"] == 1
    assert fonts[("Batch Body Auto", "R")]["taxonomy"] == 0 and fonts[("Batch Body Auto", "R")]["script_scope"] == 2
    assert fonts[("Batch Manual", "R")]["taxonomy"] == 0 and fonts[("Batch Manual", "R")]["script_scope"] == 0


# ===========================================================================
# 3. 手动改分类：PUT taxonomy ↔ script_scope 同步 + 判定源一致
# ===========================================================================
def test_manual_taxonomy_put_syncs_script_scope_and_kana_judgement(api: Api):
    font = add_font(api, {"family": "Manual Kana Toggle", "kind": 1, "taxonomy": 0, "scriptScope": 0})
    fid = font["id"]
    assert local_fonts._is_kana_family({"taxonomy": font["taxonomy"], "script_scope": font["script_scope"]}) is False

    # 开：只传 taxonomy=5 → script_scope 同步 1；后端假名判定 / 分组 kana_pair 装饰 / 列表筛选都生效
    r = api.put(f"/teams/local-team/fonts/{fid}", json={"taxonomy": 5})
    assert r.status_code == 200, r.text[:300]
    f = r.json()["font"]
    assert f["taxonomy"] == 5 and f["script_scope"] == 1
    assert local_fonts._is_kana_family(f) is True
    groups = api.get("/teams/local-team/fonts", params={"q": "Manual Kana Toggle", "group": "family"}).json()
    assert groups[0]["taxonomy"] == 5 and "kana_pair" in groups[0] and groups[0]["kana_pair"] is None

    # 关：只传 taxonomy=0 → 旧 script_scope=1 同步回 0（否则「取消」仍被当假名专用）
    r = api.put(f"/teams/local-team/fonts/{fid}", json={"taxonomy": 0})
    f = r.json()["font"]
    assert f["taxonomy"] == 0 and f["script_scope"] == 0
    assert local_fonts._is_kana_family(f) is False
    groups = api.get("/teams/local-team/fonts", params={"q": "Manual Kana Toggle", "group": "family"}).json()
    assert groups[0]["taxonomy"] == 0 and "kana_pair" not in groups[0]

    # 显式 script_scope/scriptScope 一起给 → 以给的为准（不触发同步规则）
    r = api.put(f"/teams/local-team/fonts/{fid}", json={"taxonomy": 1, "scriptScope": 2})
    f = r.json()["font"]
    assert f["taxonomy"] == 1 and f["script_scope"] == 2
    # 只改别的字段不动分类
    r = api.put(f"/teams/local-team/fonts/{fid}", json={"aliases": ["mk"]})
    assert r.json()["font"]["taxonomy"] == 1 and r.json()["font"]["script_scope"] == 2


def test_manual_taxonomy_clears_legacy_script_scope_one(api: Api):
    """旧数据 taxonomy=0 / script_scope=1（只有 scope 的假名专用）→ 取消假名专用后双 0。"""
    font = add_font(api, {"family": "Legacy Scope One", "kind": 1, "taxonomy": 0, "scriptScope": 1})
    assert local_fonts._is_kana_family(font) is True
    f = api.put(f"/teams/local-team/fonts/{font['id']}", json={"taxonomy": 0}).json()["font"]
    assert f["taxonomy"] == 0 and f["script_scope"] == 0
    assert local_fonts._is_kana_family(f) is False


# ===========================================================================
# 4. task-284：与网页端（backend-v1）同口径 —— payload 脚本码点计数优先于目录扫描
# ===========================================================================
def test_analyze_script_payload_counts_and_aliases():
    """服务端按阈值重算 kind（不采信 payload 的 kind）；计数缺/坏 → unknown。"""
    a = sc.analyze_script_payload({"script_glyphs": {"kana": 173, "kanji": 0}})
    assert (a["kind"], a["kana_glyphs"], a["kanji_glyphs"], a["taxonomy"], a["script_scope"]) == (
        "kana_only", 173, 0, 5, 1)
    b = sc.analyze_script_payload({"scriptGlyphs": {"kana": 173, "kanji": 600}})
    assert (b["kind"], b["taxonomy"], b["script_scope"]) == ("body", 0, 2)
    # 客户端说 kana_only 但计数是正文 → 以计数为准
    c = sc.analyze_script_payload({"script_analysis": {"kind": "kana_only", "kana": 50, "kanji": 500}})
    assert (c["kind"], c["script_scope"]) == ("body", 2)
    # 39 假名不足阈值 / 1 个汉字也不判 kana_only / 计数不足 → unknown
    for raw in ({"kana": 39, "kanji": 0}, {"kana": 173, "kanji": 1}, {"kana": 173, "kanji": 499}, {}, None):
        assert sc.analyze_script_payload({"script_glyphs": raw})["kind"] == "unknown", raw
    # 坏计数（负数/字符串非数字/缺键/bool/非对象）→ unknown 不抛错
    for raw in ({"kana": -1, "kanji": 0}, {"kana": "x", "kanji": 0}, {"kana": 173},
                {"kana": True, "kanji": 0}, [173, 0], "173/0", 3):
        assert sc.analyze_script_payload({"script_glyphs": raw})["kind"] == "unknown", raw
    # 名字线索只提示不自动
    h = sc.analyze_script_payload({}, family_names=["A-OTF アンチック Std"])
    assert h["kind"] == "unknown" and h["name_hint"] is True
    assert sc.analyze_script_payload({"script_glyphs": {"kana": 40, "kanji": 0}}, family_names=["x"])["kind"] == "kana_only"


def test_import_uses_payload_script_counts_without_directory(api: Api):
    """字体目录里没有该文件（客户端模拟网页端无本地目录）：payload 计数仍能自动分类。"""
    set_dir(api, Path(sys.modules["test_font_script_classify"].__file__).parent / "__no_such_font_dir__")
    kana = add_font(api, {"family": "Payload Kana Only", "kind": 1, "source": 2,
                          "script_glyphs": {"kana": 173, "kanji": 0}})
    assert kana["taxonomy"] == 5 and kana["script_scope"] == 1
    body = add_font(api, {"family": "Payload Body", "kind": 1, "source": 2,
                          "script_glyphs": {"kana": 173, "kanji": 600}})
    assert body["taxonomy"] == 0 and body["script_scope"] == 2
    unknown = add_font(api, {"family": "Payload Unknown", "kind": 1, "source": 2,
                             "script_glyphs": {"kana": 173, "kanji": 499}})
    assert unknown["taxonomy"] == 0 and unknown["script_scope"] == 0
    # 无任何脚本统计（旧客户端 / 手工粘贴）→ 不写、不报错；名字线索不自动
    hinted = add_font(api, {"family": "A-OTF Antique Std", "familyJa": "A-OTF アンチック Std", "kind": 1})
    assert hinted["taxonomy"] == 0 and hinted["script_scope"] == 0
    # 显式 taxonomy=0（旧前端或用户手改「未知」）→ 尊重，不被计数判回 5
    explicit0 = add_font(api, {"family": "Payload Explicit Zero", "kind": 1, "taxonomy": 0,
                               "script_glyphs": {"kana": 173, "kanji": 0}})
    assert explicit0["taxonomy"] == 0 and explicit0["script_scope"] == 0
    # 显式只给 scriptScope → 完全尊重（taxonomy 默认 0 不补写）
    explicit_scope = add_font(api, {"family": "Payload Explicit Scope", "kind": 1, "scriptScope": 3,
                                    "script_glyphs": {"kana": 173, "kanji": 0}})
    assert explicit_scope["taxonomy"] == 0 and explicit_scope["script_scope"] == 3
    # 批量：逐条按各自计数
    res = api.post("/teams/local-team/fonts", json={"fonts": [
        {"family": "Payload Batch Kana", "kind": 1, "weights": ["R"], "script_glyphs": {"kana": 40, "kanji": 0}},
        {"family": "Payload Batch Body", "kind": 1, "weights": ["R"], "script_glyphs": {"kana": 10, "kanji": 500}},
        {"family": "Payload Batch Zero", "kind": 1, "weights": ["R"], "taxonomy": 0, "script_glyphs": {"kana": 100, "kanji": 0}},
        {"family": "Payload Batch None", "kind": 1, "weights": ["R"]},
    ]})
    assert res.status_code == 200, res.text[:500]
    by_family = {f["family"]: f for f in res.json()["fonts"]}
    assert (by_family["Payload Batch Kana"]["taxonomy"], by_family["Payload Batch Kana"]["script_scope"]) == (5, 1)
    assert (by_family["Payload Batch Body"]["taxonomy"], by_family["Payload Batch Body"]["script_scope"]) == (0, 2)
    assert by_family["Payload Batch Zero"]["taxonomy"] == 0 and by_family["Payload Batch Zero"]["script_scope"] == 0
    assert by_family["Payload Batch None"]["taxonomy"] == 0 and by_family["Payload Batch None"]["script_scope"] == 0


def test_import_payload_counts_override_directory_scan(api: Api, tmp_path: Path):
    """目录里扫到文件时：显式 payload 计数（前端读到的 cmap）优先；没给计数才用目录。"""
    font_dir = tmp_path / "fonts-prio"
    build_font(font_dir / "kana.ttf", family="Prio Kana File", ps="PrioKanaFile-Regular",
               cmap=HIRAGANA + KATAKANA)
    set_dir(api, font_dir)
    # 目录里该文件是纯假名；payload 报正文计数 → 以 payload 为准
    overridden = add_font(api, {"family": "Prio Kana File", "psNames": ["PrioKanaFile-Regular"], "kind": 1,
                                "script_glyphs": {"kana": 175, "kanji": 600}})
    assert overridden["taxonomy"] == 0 and overridden["script_scope"] == 2
    # 没给计数 → 回退目录扫描
    fallback = add_font(api, {"family": "Prio Kana File", "psNames": ["PrioKanaFile-Regular"], "kind": 1, "weights": ["B"]})
    assert fallback["taxonomy"] == 5 and fallback["script_scope"] == 1
