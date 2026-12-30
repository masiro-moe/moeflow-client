"""task-255：嵌字模式「根据原文 + 框选画面识别字体」—— 纯逻辑 / 打分 / 本地 API 测试。

覆盖：
* 权重名 / 常改 family 归一、字符分类（假名 / 汉字 / 字母数字；标点不参与）、取字符、vertices/bbox；
* 无 F: 字库时：用 Windows 系统字体（msgothic → 正文池、meiryo → 假名池）搭临时候选目录，端到端跑
  渲染 → 识别 → 候选（`face`/`family`/`weight`/`score`）以及 API（上传图 → 建框 → POST recognize）；
* 显式设置 MOEFLOW_FONT_RECOGNITION_KANJI_DIR / KANA_DIR 指向 Gakusan 目录时（skipif）：
  真字体合成「アンチック+太ゴ」「リュウミン」「纯假名」三类（旧 Gakusan 兼容路径，非默认）；
* 错误路径：无原文 / 只有标点 / 空墨迹 / 框太小 / 无框 / 无图 / file_id 不一致 / 字体目录缺失。
"""

from __future__ import annotations

import io
import os
import shutil
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_v1compat import (  # noqa: E402
    Api,
    api,
    app,
    create_source,
    new_project,
    upload_file,
)

from moeflow_client.api import font_recognition as api_font_recognition  # noqa: E402
from moeflow_client.fonts import recognition as R  # noqa: E402

WIN_FONTS = Path(r"C:\Windows\Fonts")
#: round-32：默认不再指向 F:；只有测试进程启动时显式设置 env 才跑真 Gakusan 兼容用例。
REAL_FONTS_OK = (
    bool(R.DEFAULT_KANJI_DIR)
    and bool(R.DEFAULT_KANA_DIR)
    and os.path.isdir(R.DEFAULT_KANJI_DIR)
    and os.path.isdir(R.DEFAULT_KANA_DIR)
)
BOX = [0.0, 0.0, 1.0, 0.0, 1.0, 1.0, 0.0, 1.0]


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------
@pytest.fixture()
def sys_font_catalog(tmp_path, monkeypatch):
    """临时候选目录：kanji 池 = msgothic.ttc；kana 池 = meiryo.ttc（不依赖 F: 盘）。"""
    src_kanji = WIN_FONTS / "msgothic.ttc"
    src_kana = WIN_FONTS / "meiryo.ttc"
    if not (src_kanji.is_file() and src_kana.is_file()):
        pytest.skip("Windows 系统字体缺失（msgothic.ttc / meiryo.ttc）")
    kanji_dir = tmp_path / "kanji_fonts"
    kana_dir = tmp_path / "kana_fonts"
    kanji_dir.mkdir()
    kana_dir.mkdir()
    shutil.copy2(src_kanji, kanji_dir / "msgothic.ttc")
    shutil.copy2(src_kana, kana_dir / "meiryo.ttc")
    monkeypatch.setenv(R.ENV_KANJI_DIR, str(kanji_dir))
    monkeypatch.setenv(R.ENV_KANA_DIR, str(kana_dir))
    catalog = R.load_catalog()
    return {
        "kanji_dir": kanji_dir,
        "kana_dir": kana_dir,
        "catalog": catalog,
        "kanji_font": str(src_kanji),
        "kana_font": str(src_kana),
    }


def _render(
    text: str,
    *,
    kana_font: str | None = None,
    kanji_font: str | None = None,
    size: int = 44,
    pad: int = 24,
    gap: int = 4,
) -> Image.Image:
    """把 text 逐字画成白底黑字图（假名用 kana_font，汉字用 kanji_font；缺省用另一池字体）。"""
    fonts: dict[str, ImageFont.FreeTypeFont] = {}
    if kana_font:
        fonts["kana"] = ImageFont.truetype(kana_font, size)
    if kanji_font:
        fonts["kanji"] = ImageFont.truetype(kanji_font, size)
    fallback = next(iter(fonts.values()))

    def pick(ch: str) -> ImageFont.FreeTypeFont:
        return fonts.get(R.classify_char(ch) or "", fallback)

    widths = [int(pick(ch).getlength(ch)) + gap for ch in text]
    img = Image.new("RGB", (sum(widths) + 2 * pad, int(size * 1.6) + 2 * pad), "white")
    draw = ImageDraw.Draw(img)
    x = pad
    for ch, width in zip(text, widths):
        draw.text((x, pad), ch, font=pick(ch), fill="black")
        x += width
    return img


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_page_and_source(api: Api, text: str, font_path: str, *, box=BOX) -> tuple[str, str, Image.Image]:
    """建项目 → 上传渲染页 → 建带原文/框的 source。返回 (pid, slid, page)。"""
    pid = new_project(api)["id"]
    page = _render(text, kanji_font=font_path, kana_font=font_path)
    fid = upload_file(api, pid, "page.png", _png_bytes(page))["id"]
    slid = create_source(api, fid, x=0.5, y=0.5, content=text)["id"]
    if box is not None:
        put = api.put(f"/sources/{slid}", json={"vertices": box})
        assert put.status_code == 200, put.text
    return pid, slid, page


# ---------------------------------------------------------------------------
# 1. 纯逻辑
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("L", "L"),
        ("L-KL", "L"),
        ("Light", "L"),
        ("R", "R"),
        ("R-KL", "R"),
        ("M", "M"),
        ("M-KL", "M"),
        ("Medium", "M"),
        ("34", "M"),  # じゅん Pro 34 = GJun34Pro-Medium
        ("B", "B"),
        ("B-KL", "B"),
        ("Bold", "B"),
        ("501", "B"),  # じゅん Pro 501 = GJun501Pro-Bold
        ("DB", "H"),
        ("DB-KL", "H"),
        ("AN R", "R"),
        ("AN M", "M"),
        ("AN B", "B"),
        ("", "R"),
        ("???", "R"),
    ],
)
def test_normalize_weight(raw, expected):
    assert R.normalize_weight(raw) == expected


def test_family_key_and_canonical_jo():
    assert R._family_key_from_en("G-OTF Shin Go Pro") == "g-otfshingopro"
    assert R._family_key_from_en("G-OTF Kyoukasho ICA Pro") == "g-otfkyoukashoicapro"
    assert R._canonical_en("G-OTF Jo Shin Go ProN") == "G-OTF Shin Go Pro"
    assert R._canonical_en("G-OTF Jo Ryumin ProN") == "G-OTF Ryumin Pro"
    assert R._canonical_en("G-OTF Jo Futo Go B101 ProN") == "G-OTF Futo Go B101 Pro"
    assert R._canonical_en("G-OTF Shin Go Pro") == "G-OTF Shin Go Pro"  # 通常版不变


def test_split_text_chars_groups_and_ignored():
    g = R.split_text_chars("「ようこそ、冒険者さん」8Ａ！…ー〜が")
    assert g["kana"] == list("ようこそさんー〜が")
    assert g["kanji"] == list("冒険者")
    assert g["alnum"] == ["8", "Ａ"]
    assert g["ignored"] == 5  # 「 、 」 ！ …

    # 去重保序 + 组合浊点（か + U+3099）不参与
    g2 = R.split_text_chars("かか\u3099き")
    assert g2["kana"] == ["か", "き"]
    assert g2["ignored"] == 1

    # 纯标点 → 三类皆空
    g3 = R.split_text_chars("、。！？…「」『』・")
    assert g3["kana"] == [] and g3["kanji"] == [] and g3["alnum"] == []
    assert g3["ignored"] == 10


def test_pick_chars_cap_even_spread():
    chars = list("あいうえおかきくけこ")
    picked = R.pick_chars(chars, 5)
    assert len(picked) == 5 and len(set(picked)) == 5
    assert picked[0] == "あ" and picked[-1] == "こ"
    assert all(ch in chars for ch in picked)
    assert R.pick_chars(chars, 99) == chars
    assert R.pick_chars(chars, 1) == ["あ"]
    assert R.pick_chars(chars, 0) == chars


def test_parse_vertices_and_bbox():
    raw = "[0.1, 0.2, 0.5, 0.2, 0.5, 0.4, 0.1, 0.4]"
    assert api_font_recognition.parse_vertices(raw) == [0.1, 0.2, 0.5, 0.2, 0.5, 0.4, 0.1, 0.4]
    assert api_font_recognition.parse_vertices("[]") is None
    assert api_font_recognition.parse_vertices("not-json") is None
    assert api_font_recognition.parse_vertices("[0.1,0.2,0.3]") is None
    assert api_font_recognition.parse_vertices("[0.1,0.2,0.3,0.4,0.5,NaN,0.6,0.7]") is None
    # 4 数 bbox 兼容（x0,y0,x1,y1 → 8 浮点）
    bbox4 = api_font_recognition.parse_vertices("[0.1,0.2,0.5,0.4]")
    assert bbox4 is not None and len(bbox4) == 8

    norm, px = api_font_recognition.bbox_from_vertices(
        [0.1, 0.2, 0.5, 0.25, 0.5, 0.4, 0.1, 0.4], 1000, 500
    )
    assert norm == [0.1, 0.2, 0.5, 0.4]
    assert px == [100, 100, 500, 200]
    # 越界夹紧
    norm2, px2 = api_font_recognition.bbox_from_vertices(
        [-0.2, 0.9, 1.2, 0.9, 1.2, 1.3, -0.2, 1.3], 100, 100
    )
    assert norm2 == [0.0, 0.9, 1.0, 1.0]
    assert px2 == [0, 90, 100, 100]


def test_catalog_health_missing_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(R.ENV_KANJI_DIR, str(tmp_path / "no_kanji"))
    monkeypatch.setenv(R.ENV_KANA_DIR, str(tmp_path / "no_kana"))
    health = R.catalog_health()
    assert health["ok"] is False
    assert health["code"] == "FONT_RECOGNITION_FONTS_MISSING"
    assert "no_kanji" in health["message"]
    with pytest.raises(R.RecognitionError) as exc:
        R.load_catalog()
    assert exc.value.code == "FONT_RECOGNITION_FONTS_MISSING"
    assert exc.value.status == 503
    assert "no_kanji" in exc.value.message


def test_catalog_scan_system_fonts(sys_font_catalog):
    cat = sys_font_catalog["catalog"]
    assert [f.family_key for f in cat.fonts_for("kanji")] == ["msgothic"]
    assert [f.family_key for f in cat.fonts_for("kana")] == ["meiryo"]
    assert cat.family_count("kanji") == 1 and cat.family_count("kana") == 1
    msg = cat.fonts_for("kanji")[0]
    assert msg.weight == "R" and msg.covers("日") and msg.covers("あ")
    assert msg.family_key == "msgothic"
    health = R.catalog_health()
    assert health["ok"] is True
    assert health["kanji_fonts"] == 1 and health["kana_fonts"] == 1
    assert health["kanji_families"] == 1 and health["kana_families"] == 1


# ---------------------------------------------------------------------------
# 2. 打分核心（系统字体临时目录；不依赖 F:）
# ---------------------------------------------------------------------------
def test_recognize_text_system_fonts(sys_font_catalog):
    text = "日本語のテストあいう"
    img = _render(text, kanji_font=sys_font_catalog["kanji_font"])
    res = R.recognize_text(text, img)
    assert res["ok"] is True
    assert res["engine"] == R.ENGINE
    assert res["text"] == text
    assert res["orientation"] == ("vertical" if img.height >= img.width else "horizontal")
    assert res["crop"]["width"] == img.width and res["crop"]["height"] == img.height

    # 汉字 → kanji 池（msgothic）；假名 → kana 池（meiryo）
    assert res["kanji"][0]["family_key"] == "msgothic"
    assert res["kana"][0]["family_key"] == "meiryo"
    top = res["kanji"][0]
    assert set(top) >= {
        "group", "family", "family_en", "family_key", "original_family_key",
        "weight", "weight_raw", "score", "margin", "confidence", "rank", "weights", "variants",
    }
    assert top["group"] == "kanji"
    assert top["original_family_key"] == "1|msgothic|n"
    assert 0.0 <= top["score"] <= 1.0
    assert res["kana"][0]["original_family_key"] == "1|meiryo|n"
    assert res["kana"][0]["group"] == "kana"
    assert res["script"]["kana"] == "のテストあいう"
    assert res["script"]["kanji"] == "日本語"
    # 原图假名其实是 msgothic（正文と同じ）；kana 池只有 meiryo → kana_source 应判 "body"
    assert res["kana_source"]["recommended"] == "body"
    assert res["kana_source"]["body_pool_best"]["family_key"] == "msgothic"
    assert res["kana_in_body"][0]["family_key"] == "msgothic"
    # 合并候选：两组都含；按 group 标注
    groups = {c["group"] for c in res["candidates"]}
    assert groups == {"kana", "kanji"}
    assert isinstance(res["elapsed_ms"], (int, float)) and res["elapsed_ms"] >= 0
    # 候选里应带权重列表 / 原始字重
    assert res["kanji"][0]["weights"][0]["weight"] == res["kanji"][0]["weight"]


def test_recognize_text_top_k_and_max_chars(sys_font_catalog):
    text = "日本語のテストあいう"
    img = _render(text, kanji_font=sys_font_catalog["kanji_font"])
    res = R.recognize_text(text, img, top_k=1, max_chars=2)
    assert len(res["kana"]) <= 1 and len(res["kanji"]) <= 1
    assert len(res["script"]["kana_scored"]) <= 2
    assert len(res["script"]["kanji_scored"]) <= 2
    assert res["catalog"]["candidates_per_group"] == 1
    assert res["catalog"]["max_chars_per_group"] == 2


def test_recognize_text_kana_only(sys_font_catalog):
    text = "あいうえお"
    img = _render(text, kana_font=sys_font_catalog["kana_font"])
    res = R.recognize_text(text, img)
    assert res["kanji"] == []
    assert res["kana"][0]["family_key"] == "meiryo"
    assert res["kana_source"]["recommended"] == "kana"
    assert any("没有汉字" in n for n in res["notes"])


def test_recognize_text_errors(sys_font_catalog):
    img = _render("日本語", kanji_font=sys_font_catalog["kanji_font"])

    with pytest.raises(R.RecognitionError) as exc:
        R.recognize_text("   ", img)
    assert exc.value.code == "FONT_RECOGNITION_NO_TEXT"

    with pytest.raises(R.RecognitionError) as exc:
        R.recognize_text("、。！？…「」", img)
    assert exc.value.code == "FONT_RECOGNITION_NO_TEXT_CHARS"

    blank = Image.new("RGB", (80, 60), "white")
    with pytest.raises(R.RecognitionError) as exc:
        R.recognize_text("日本語", blank)
    assert exc.value.code == "FONT_RECOGNITION_EMPTY_CROP"

    tiny = Image.new("RGB", (6, 6), "white")
    with pytest.raises(R.RecognitionError) as exc:
        R.recognize_text("日本語", tiny)
    assert exc.value.code == "FONT_RECOGNITION_CROP_TOO_SMALL"


# ---------------------------------------------------------------------------
# 3. 真 Gakusan 字库合成（skipif 无 F:）
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not REAL_FONTS_OK, reason="F: Gakusan / Gakusan Kana 字体目录不存在")
def test_recognize_text_gakusan_mixed_and_body():
    kana_antique = os.path.join(R.DEFAULT_KANA_DIR, "G-OTF アンチック Std AN M.otf")
    kanji_futogo = os.path.join(R.DEFAULT_KANJI_DIR, "G-OTF 太ゴB101 Pro .otf")
    text = "日本語のテストあいうえお"
    mixed = _render(text, kana_font=kana_antique, kanji_font=kanji_futogo)
    res = R.recognize_text(text, mixed)
    assert res["kana"][0]["family_key"] == "g-otfantiquestd"
    assert res["kana"][0]["weight"] == "M"
    assert res["kanji"][0]["family_key"] == "g-otffutogob101pro"
    assert res["kanji"][0]["weight"] == "B"
    assert res["kana_source"]["recommended"] == "kana"
    # 常改 ProN 合并：variants 里应列出「常改…」（仅当 F: 目录里该常改 face 文件被收录进目录时才有）。
    # task-279 回归排查：当前机器 F: Gakusan 目录只有 36 个文件 —— 常改新ゴ/新丸ゴ/リュウミン/じゅん/教科書ICA/
    # 中ゴシックBBB 在目录里，但 **太ゴB101 没有常改 ProN 文件**（36 个文件逐一核对）→ 合成图的 kanji top1
    # 是通常版 太ゴB101 Pro（variants=[]）。旧断言假设目录里有常改太ゴB101，是既存失败（旧代码副本同样 variants=[]）。
    top_variants = list(res["kanji"][0].get("variants") or [])
    all_variants = sorted({v for c in res["kanji"] for v in (c.get("variants") or [])})
    if top_variants:
        assert any("常改" in v for v in top_variants)
    else:
        # 本机目录无「常改太ゴB101」文件 → 不误报合并；目录里其余常改 face 仍应被识别为 is_jo 变体（不并入通常版计分）
        assert res["kanji"][0]["family_key"] == "g-otffutogob101pro"
        assert "太ゴB101" in res["kanji"][0]["family"]

    ryumin = os.path.join(R.DEFAULT_KANJI_DIR, "G-OTF リュウミン Pro R-KL.otf")
    body = _render(text, kana_font=ryumin, kanji_font=ryumin)
    res2 = R.recognize_text(text, body)
    assert res2["kanji"][0]["family_key"] == "g-otfryuminpro"
    assert res2["kanji"][0]["weight"] == "R"
    assert res2["kana_source"]["recommended"] == "body"
    assert res2["kana_in_body"][0]["family_key"] == "g-otfryuminpro"


@pytest.mark.skipif(not REAL_FONTS_OK, reason="F: Gakusan / Gakusan Kana 字体目录不存在")
def test_recognize_text_gakusan_kana_only():
    kana_font = os.path.join(R.DEFAULT_KANA_DIR, "G-OTF アンチック Std AN B.otf")
    res = R.recognize_text("まかせとけ", _render("まかせとけ", kana_font=kana_font))
    assert res["kanji"] == []
    assert res["kana"][0]["family_key"] == "g-otfantiquestd"
    assert res["kana"][0]["weight"] == "B"
    assert res["kana_source"]["recommended"] == "kana"


@pytest.mark.skipif(not REAL_FONTS_OK, reason="F: Gakusan / Gakusan Kana 字体目录不存在")
def test_catalog_health_real_gakusan():
    # task-279 回归排查：本机 F: 的 Gakusan 目录实际只有 36 个正文 face（7 family：新ゴ/新丸ゴ/リュウミン/じゅん/
    # 教科書ICA/中ゴシックBBB/太ゴB101）+ Gakusan Kana 17 faces / 5 family。旧注释写 42 faces 是乐观数字
    # （7 个常改 ProN 不在目录里）。task-265 时的旧代码（iso_src 副本）在这台机器上同样得到 kanji_fonts=36、
    # items=53，所以这里按「实际目录」断言（改前 42/59 的断言是既存的已知失败，与 task-279 无关）。
    health = R.catalog_health()
    assert health["ok"] is True
    assert health["kanji_fonts"] == 36 and health["kana_fonts"] == 17
    assert health["kanji_families"] == 7 and health["kana_families"] == 5
    cat = R.load_catalog()
    assert {"g-otfantiquestd", "g-otfkshingostd", "g-otfneotodaystd", "g-otfkkyoukashoicastd", "g-otfkshinmarugostd"} == {
        f.family_key for f in cat.fonts_for("kana")
    }


# ---------------------------------------------------------------------------
# 4. 本地 API（`/local/v1/fonts/recognize` + `/recognize/health`）
# ---------------------------------------------------------------------------
def test_recognize_api_e2e(sys_font_catalog, api: Api):
    text = "日本語のテストあいう"
    pid, slid, page = _make_page_and_source(api, text, sys_font_catalog["kanji_font"])
    health = api.get("/fonts/recognize/health")
    assert health.status_code == 200
    health_body = health.json()
    assert health_body["ok"] is True and health_body["kanji_fonts"] == 1

    res = api.post("/fonts/recognize", json={"source_id": slid})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True
    assert body["source_id"] == slid
    assert body["file_id"] and body["file_id"].startswith("f_")
    assert body["text"] == text and body["text_source"] == "source"
    assert body["page"] == {"width": page.width, "height": page.height}
    assert body["bbox"] == [0, 0, page.width, page.height]
    assert body["bbox_normalized"] == [0.0, 0.0, 1.0, 1.0]
    assert body["orientation"] == ("vertical" if page.height >= page.width else "horizontal")
    assert body["kanji"][0]["family_key"] == "msgothic"
    assert body["kana"][0]["family_key"] == "meiryo"
    assert body["kana_source"]["recommended"] == "body"
    assert isinstance(body["elapsed_ms"], (int, float))
    assert body["catalog"]["kanji_fonts"] == 1
    assert body["image_sha256"] and body["image_ext"] == "png"

    # top_k 透传
    res1 = api.post("/fonts/recognize", json={"source_id": slid, "top_k": 1})
    assert res1.status_code == 200
    assert len(res1.json()["kanji"]) == 1 and len(res1.json()["kana"]) == 1

    # text 覆盖 source.content（未保存草稿场景）
    res2 = api.post("/fonts/recognize", json={"source_id": slid, "text": "日本語あいう"})
    assert res2.status_code == 200, res2.text
    body2 = res2.json()
    assert body2["text"] == "日本語あいう" and body2["text_source"] == "request"
    assert body2["kana"][0]["family_key"] == "meiryo"

    # file_id 与 source 所属文件一致 → OK；不一致 → 422
    res3 = api.post("/fonts/recognize", json={"source_id": slid, "file_id": body["file_id"]})
    assert res3.status_code == 200
    other_fid = upload_file(api, pid, "other.png", _png_bytes(Image.new("RGB", (40, 40), "white")))["id"]
    bad = api.post("/fonts/recognize", json={"source_id": slid, "file_id": other_fid})
    assert bad.status_code == 422
    assert bad.json()["code"] == "FONT_RECOGNITION_FILE_MISMATCH"


def test_recognize_api_errors(sys_font_catalog, api: Api, app, monkeypatch, tmp_path):
    # 无原文
    pid = new_project(api)["id"]
    page = _render("日本語", kanji_font=sys_font_catalog["kanji_font"])
    fid = upload_file(api, pid, "page.png", _png_bytes(page))["id"]
    no_text = create_source(api, fid, x=0.5, y=0.5, content="")["id"]
    api.put(f"/sources/{no_text}", json={"vertices": BOX})
    res = api.post("/fonts/recognize", json={"source_id": no_text})
    assert res.status_code == 422 and res.json()["code"] == "FONT_RECOGNITION_NO_TEXT"

    # 无框（vertices 为空）
    no_box = create_source(api, fid, x=0.5, y=0.5, content="日本語")["id"]
    res = api.post("/fonts/recognize", json={"source_id": no_box})
    assert res.status_code == 422 and res.json()["code"] == "FONT_RECOGNITION_NO_BOX"

    # 只有标点
    punct = create_source(api, fid, x=0.5, y=0.5, content="、。！？…")["id"]
    api.put(f"/sources/{punct}", json={"vertices": BOX})
    res = api.post("/fonts/recognize", json={"source_id": punct})
    assert res.status_code == 422 and res.json()["code"] == "FONT_RECOGNITION_NO_TEXT_CHARS"

    # 空框（选到纯白区域；单独一张 300×300 白页保证框 ≥ 8px）
    blank_fid = upload_file(
        api, pid, "blank.png", _png_bytes(Image.new("RGB", (300, 300), "white"))
    )["id"]
    blank = create_source(api, blank_fid, x=0.5, y=0.5, content="日本語")["id"]
    api.put(f"/sources/{blank}", json={"vertices": [0.1, 0.1, 0.9, 0.1, 0.9, 0.9, 0.1, 0.9]})
    res = api.post("/fonts/recognize", json={"source_id": blank})
    assert res.status_code == 422 and res.json()["code"] == "FONT_RECOGNITION_EMPTY_CROP"

    # 非法 / 不存在 source id
    res = api.post("/fonts/recognize", json={"source_id": "not-a-local-id"})
    assert res.status_code == 400 and res.json()["code"] == "LOCAL_ID_INVALID"
    res = api.post("/fonts/recognize", json={"source_id": "s_" + "0" * 26})
    assert res.status_code == 404 and res.json()["code"] == "SOURCE_NOT_FOUND"

    # 字体目录缺失 → 503（先建好 source，再把 env 指向不存在目录）
    okid = create_source(api, fid, x=0.5, y=0.5, content="日本語")["id"]
    api.put(f"/sources/{okid}", json={"vertices": BOX})
    monkeypatch.setenv(R.ENV_KANJI_DIR, str(tmp_path / "missing_kanji"))
    res = api.post("/fonts/recognize", json={"source_id": okid})
    assert res.status_code == 503
    assert res.json()["code"] == "FONT_RECOGNITION_FONTS_MISSING"
    health = api.get("/fonts/recognize/health").json()
    assert health["ok"] is False and health["code"] == "FONT_RECOGNITION_FONTS_MISSING"

    # 页面图缺失 → 422 IMAGE_MISSING（删掉 storage blob 后，恢复字体目录）
    monkeypatch.setenv(R.ENV_KANJI_DIR, str(sys_font_catalog["kanji_dir"]))
    monkeypatch.setenv(R.ENV_KANA_DIR, str(sys_font_catalog["kana_dir"]))
    row = app.state.db.query_one(
        "SELECT f.sha256, i.ext FROM file f JOIN image_object i ON i.sha256 = f.sha256 WHERE f.fid = ?",
        (fid,),
    )
    blob = app.state.storage.blob_path(str(row["sha256"]), str(row["ext"]))
    blob.unlink()
    res = api.post("/fonts/recognize", json={"source_id": okid})
    assert res.status_code == 422
    assert res.json()["code"] == "FONT_RECOGNITION_IMAGE_MISSING"


# ---------------------------------------------------------------------------
# 5. task-258：Gakusan → 原文字体库（kind=1）导入项 + 候选→字体库映射
# ---------------------------------------------------------------------------
def test_library_items_from_system_fonts(sys_font_catalog):
    items = R.library_items_from_catalog(sys_font_catalog["catalog"])
    assert len(items) == 2
    by_key = {it["family_key"]: it for it in items}
    assert set(by_key) == {"msgothic", "meiryo"}
    kanji, kana = by_key["msgothic"], by_key["meiryo"]
    assert kanji["kind"] == 1 and kanji["script_scope"] == 2 and kanji["aliases"] == ["Gakusan"]
    assert kana["kind"] == 1 and kana["script_scope"] == 1 and kana["aliases"] == ["Gakusan Kana"]
    assert kana["taxonomy"] == 5
    for it in items:
        assert it["family"] and it["family_ja"]
        assert it["ps_names"] and it["weights"] and it["weights"][0] in ("L", "R", "M", "B", "H")
        assert it["source"] == 2 and it["status"] == 1
        assert "Gakusan" in it["source_note"] and "task-258" in it["source_note"]


@pytest.mark.skipif(not REAL_FONTS_OK, reason="F: Gakusan / Gakusan Kana 字体目录不存在")
def test_library_items_real_gakusan():
    # task-279 回归排查：53 = 实际目录齐备的 36 正文 faces（7 通常版 family）+ 15 个常改 ProN face（5 个常改 family：
    # 新丸ゴ 5 / リュウミン 4 / 教科書ICA 3 / じゅん 2 / 中ゴシックBBB 1）+ 17 假名 faces（5 family）→ 17 个 family_key；
    # 旧断言 59/19 是「假定 42 个正文 face（含 7 个常改 family：新ゴ/新丸ゴ/リュウミン/じゅん/教科書ICA/中ゴBBB/太ゴB101）」
    # 的期望，本机目录缺常改新ゴ 5 与常改太ゴB101 1 个文件（共 6）→ 改前就失败（task-265 旧代码副本同样 53/17）。
    cat = R.load_catalog()
    items = R.library_items_from_catalog(cat)
    assert len(items) == 53
    keys = sorted({it["family_key"] for it in items})
    assert len(keys) == 17
    base_kanji = {f.family_key for f in cat.fonts_for("kanji")}
    kana_keys = {f.family_key for f in cat.fonts_for("kana")}
    jo_keys = {R._library_family_key(f) for f in cat.fonts_for("kanji") if f.is_jo}
    # 本机 F: 目录：常改 face 只有 新丸ゴ/リュウミン/じゅん/教科書ICA/中ゴシックBBB 的 5 个 families（15 faces）
    # （常改新ゴ、常改太ゴB101 不在目录里）→ jo_keys 5、keys 19→17（7+5+5=17）
    assert len(base_kanji) == 7 and len(kana_keys) == 5 and len(jo_keys) == 5
    assert set(keys) == set(base_kanji) | set(kana_keys) | set(jo_keys)
    # 无重复 (family_key, weight)：UNIQUE(team_id, kind, family_key, weight_key, italic)
    pairs = [(it["family_key"], it["weights"][0]) for it in items]
    assert len(pairs) == len(set(pairs)) == 53
    for it in items:
        assert it["kind"] == 1 and it["status"] == 1 and it["source"] == 2
        assert it["ps_names"] and it["ps_names"][0]
        assert it["taxonomy"] in (1, 2, 3, 4, 5)
        assert it["script_scope"] in (1, 2)
        if it["family_key"] in kana_keys:
            assert it["taxonomy"] == 5 and it["script_scope"] == 1 and it["aliases"] == ["Gakusan Kana"]
        else:
            assert it["script_scope"] == 2 and it["aliases"] == ["Gakusan"]
    # 新ゴ Pro：5 字重（DB→H）
    shin = sorted(it["weights"][0] for it in items if it["family_key"] == "g-otfshingopro")
    assert shin == ["B", "H", "L", "M", "R"]
    # 识别候选的 canonical family_key 都能在导入项里找到
    cand_keys = {"g-otfshingopro", "g-otfshinmarugopro", "g-otfryuminpro", "g-otfkyoukashoicapro",
                 "g-otfjunpro", "g-otfgothicbbbpro", "g-otffutogob101pro",
                 "g-otfantiquestd", "g-otfkshingostd", "g-otfkshinmarugostd",
                 "g-otfkkyoukashoicastd", "g-otfneotodaystd"}
    assert cand_keys.issubset(set(keys))
    by_key = {it["family_key"]: it for it in items}
    assert by_key["g-otfryuminpro"]["taxonomy"] == 2
    assert by_key["g-otfshinmarugopro"]["taxonomy"] == 3
    assert by_key["g-otfjunpro"]["taxonomy"] == 3  # じゅん = 圆体（旧调研结论）
    assert by_key["g-otfantiquestd"]["taxonomy"] == 5


def test_recognize_api_library_mapping(sys_font_catalog, api: Api):
    text = "日本語のテストあいう"
    _pid, slid, _page = _make_page_and_source(api, text, sys_font_catalog["kanji_font"])

    # 导入前：kind=1 空 → 候选 in_library=false + warning（不静默）
    body = api.post("/fonts/recognize", json={"source_id": slid}).json()
    assert body["library"]["kind"] == 1
    assert body["library"]["family_count"] == 0
    assert body["library"]["all_candidates_in_library"] is False
    assert all(c["in_library"] is False and c["library"]["in_library"] is False
               for c in body["kanji"] + body["kana"])
    assert any("未录入原文字体库" in w for w in body["warnings"])

    # 走正规路径：POST /local/v1/teams/local-team/fonts {"fonts":[...]}（与字体库 UI 同一条）
    items = R.library_items_from_catalog(sys_font_catalog["catalog"])
    res = api.post("/teams/local-team/fonts", json={"fonts": items})
    assert res.status_code == 200, res.text
    created = res.json()
    assert created["created"] == 2 and created["updated"] == 0 and not created["failed"]

    body = api.post("/fonts/recognize", json={"source_id": slid}).json()
    assert body["library"]["all_candidates_in_library"] is True
    assert body["library"]["family_count"] == 2
    assert body["library"]["font_count"] == 2
    assert not any("未录入原文字体库" in w for w in body["warnings"])
    for c in body["kanji"] + body["kana"]:
        assert c["in_library"] is True
        lib = c["library"]
        assert lib["in_library"] is True
        assert lib["font_id"] and lib["font_id"].startswith("fi_")
        assert lib["font_id"] == lib["weight_ids"][c["weight"]]
        assert lib["family_ja"] == c["family"] and lib["family"] == c["family_en"]
        assert c["weight"] in lib["weights"]
    # kana_source 里的简写候选也标了 in_library
    assert body["kana_source"]["kana_pool_best"]["in_library"] is True
    assert body["kana_source"]["body_pool_best"]["in_library"] is True
    # canonical 原字体 key 能对上字体库记录（1|<family_key>|n）
    db = api.app.state.db
    for c in body["kanji"] + body["kana"]:
        row = db.query_one(
            "SELECT family_key, weight_key, kind, status FROM font_identity WHERE fiid = ?",
            (c["library"]["font_id"],),
        )
        assert row is not None and row["kind"] == 1 and row["status"] == 1
        assert row["family_key"] == c["family_key"] and row["weight_key"] == c["weight"]
        assert c["original_family_key"] == f"1|{row['family_key']}|n"


# ---------------------------------------------------------------------------
# 6. task-259：组合结果 combos（两半% + 综合 used_chars 加权）+ 短名派生 + 配对 API
# ---------------------------------------------------------------------------
def _fake_cand(
    family_key: str,
    score: float,
    *,
    group: str = "kana",
    family: str = "",
    weight: str = "R",
    used: int = 8,
) -> dict:
    return {
        "group": group,
        "family_key": family_key,
        "family": family or f"G-OTF {family_key} Std",
        "family_en": family or family_key,
        "weight": weight,
        "weight_raw": weight,
        "score": score,
        "used_chars": used,
        "original_family_key": f"1|{family_key}|n",
    }


def test_short_font_name_derived_from_font_name():
    # 用户 22:5x：不查硬编码简称表；从日文名（或对应语言名）删前后缀
    cases = {
        "G-OTF 中ゴシックBBB Pro": "中ゴシックBBB",
        "G-OTF 新丸ゴ Pro": "新丸ゴ",
        "G-OTF リュウミン Pro": "リュウミン",
        "G-OTF 太ゴB101 Pro": "太ゴB101",
        "G-OTF アンチック Std": "アンチック",
        "G-OTF 新ゴ Pro": "新ゴ",
        "G-OTF 教科書ICA Pro": "教科書ICA",
        "G-OTF ネオツデイ Std": "ネオツデイ",
        "G-OTF 常改新ゴ ProN": "常改新ゴ",
        "G-OTF K新ゴ Std": "K新ゴ",
        "G-OTF K新丸ゴ Std": "K新丸ゴ",
        "G-OTF K教科書ICA Std": "K教科書ICA",
        "G-OTF じゅん Pro": "じゅん",
        "A P-OTF フォーク ProN": "フォーク",
        "A P-OTF ちさき Min2": "ちさき",
        "A-OTF 正楷書CB1 Pr5": "正楷書CB1",
        "A P-OTF 新正楷書CBSK1 Pr5N": "新正楷書CBSK1",
        "A_KSO 昭和楷書": "昭和楷書",
        "A-OTF ひげ文字 Std": "ひげ文字",
    }
    for raw, expected in cases.items():
        assert R.short_font_name("", "", raw) == expected

    # 优先级：family_ja → family_zh → family；空 / 去不掉的回退原样
    assert R.short_font_name("G-OTF 新ゴ Pro", "新哥 Pro", "Shin Go Pro") == "新ゴ"
    assert R.short_font_name("", "新ゴ Pro", "Shin Go Pro") == "新ゴ"
    assert R.short_font_name("", "", "Random Font") == "Random Font"
    assert R.short_font_name("", "", "") == ""
    # 旧入口也走派生（无硬编码表）
    assert R.short_name_for("g-otfshingopro", "G-OTF 新ゴ Pro") == "新ゴ"
    assert R.short_name_for("unknown-key", "") == "unknown-key"


def test_build_combos_threshold_and_kinds():
    kana = _fake_cand("g-otfantiquestd", 0.75, family="G-OTF アンチック Std", weight="M")
    kanji = _fake_cand(
        "g-otffutogob101pro", 0.80, group="kanji", family="G-OTF 太ゴB101 Pro", weight="B", used=2
    )
    pairs = {"g-otfantiquestd": "g-otffutogob101pro"}

    # 已配对 + 两半都 ≥60% → combo；综合 = used_chars 加权；一行只一个 confidence
    # task-279：used_chars 现在以「实际参与打分的样本字符数」为准（_fake_cand 的 used_text 默认 "あ" = 1 字）
    rows = R.build_combos(
        kana_all=[kana], kanji_all=[kanji], kana_source={"recommended": "kana"}, kana_pairs=pairs
    )
    assert len(rows) == 1
    combo = rows[0]
    assert combo["kind"] == "combo"
    assert combo["combo_kind"] == "combo_paired"
    assert combo["display"] == "アンチック 75% 太ゴB101 80%"
    assert combo["kana"]["short_name"] == "アンチック" and combo["kanji"]["short_name"] == "太ゴB101"
    assert combo["kana"]["percent"] == 75 and combo["kanji"]["percent"] == 80
    # kana 未带 used_text → used_chars 取候选声明值 8；kanji used_text「あ」(1 字) 但声明 used=2；
    # task-279：显式 used_chars 优先 → (0.75*8 + 0.80*2) / 10 = 0.76（沿用旧加权口径；显式 samples 见下）
    assert combo["score"] == 0.76
    assert combo["percent"] == 76
    assert combo["used_chars"] == 10 and combo["kana"]["used_chars"] == 8 and combo["kanji"]["used_chars"] == 2
    assert combo["paired"] is True
    assert combo["kana_family_key"] == "g-otfantiquestd" and combo["kanji_family_key"] == "g-otffutogob101pro"
    assert combo["confidence"] in ("high", "medium", "low")
    assert "confidence" not in combo["kana"] and "confidence" not in combo["kanji"]
    assert combo["apply"]["original_family_key"] == "1|g-otfantiquestd|n"
    assert combo["apply"]["weight"] == "M"
    assert combo["apply"]["kanji_family_key"] == "g-otffutogob101pro"
    # 显式样本：前 4 假名 + 前 2 汉字 → used_chars 以样本为准
    rows = R.build_combos(
        kana_all=[kana], kanji_all=[kanji], kana_source={"recommended": "kana"}, kana_pairs=pairs,
        kana_samples=["あ", "い", "う", "え"], kanji_samples=["漢", "字"],
    )
    assert rows[0]["score"] == 0.7667  # (0.75*4 + 0.80*2) / 6
    assert rows[0]["used_chars"] == 6
    # 显式样本：无 used_text 的合成候选直接采用类样本（4 假名 / 2 汉字），used_chars 以实际样本为准
    assert rows[0]["samples"] == {"kana": "あいうえ", "kanji": "漢字", "whole": ""}
    assert rows[0]["kana"]["used_chars"] == 4 and rows[0]["kanji"]["used_chars"] == 2

    # 未配对：只显示假名部分（不凑汉字）；task-279 有汉字时照常展示并标明「只扫假名（非整句）」
    rows = R.build_combos(
        kana_all=[kana], kanji_all=[kanji], kana_source={"recommended": "kana"}, kana_pairs={}
    )
    assert [r["kind"] for r in rows] == ["kana_only"]
    assert rows[0]["display"] == "アンチック 75%"
    assert "kanji" not in rows[0]
    assert rows[0]["combo_kind"] == "kana_only" and rows[0]["paired"] is False
    # 未配对假名 → 前端用它打「缺少汉字字体」badge
    assert rows[0]["kana_unpaired"] is True and rows[0]["has_kanji"] is True
    assert "只扫假名" in (rows[0]["note"] or "") and "非整句" in (rows[0]["note"] or "")

    # 配对但汉字 <60% → 不出 combo，退回 kana_only（带说明）
    low_kanji = _fake_cand(
        "g-otffutogob101pro", 0.55, group="kanji", family="G-OTF 太ゴB101 Pro", weight="B", used=2
    )
    rows = R.build_combos(
        kana_all=[kana], kanji_all=[low_kanji], kana_source={"recommended": "kana"}, kana_pairs=pairs
    )
    assert [r["kind"] for r in rows] == ["kana_only"]
    assert "60%" in (rows[0]["note"] or "")
    assert rows[0]["kana_unpaired"] is False  # 配了但汉字分低（不是没配）

    # 假名自己 <60% → 不展示（过滤）
    low_kana = _fake_cand("g-otfantiquestd", 0.55, family="G-OTF アンチック Std", weight="M")
    assert (
        R.build_combos(
            kana_all=[low_kana], kanji_all=[kanji], kana_source={"recommended": "kana"}, kana_pairs=pairs
        )
        == []
    )
    # 未配对假名 <60% 也不出
    assert (
        R.build_combos(
            kana_all=[low_kana], kanji_all=[kanji], kana_source={"recommended": "kana"}, kana_pairs={}
        )
        == []
    )

    # body 整句同一字体 → single（`リュウミン 76%`）；两半都要 ≥60
    body_ryumin = _fake_cand("g-otfryuminpro", 0.79, group="kana", family="G-OTF リュウミン Pro", weight="B")
    kanji_ryumin = _fake_cand(
        "g-otfryuminpro", 0.71, group="kanji", family="G-OTF リュウミン Pro", weight="B", used=4
    )
    rows = R.build_combos(
        kana_all=[],
        kanji_all=[kanji_ryumin],
        kana_in_body=[body_ryumin],
        kana_source={"recommended": "body"},
    )
    assert [r["kind"] for r in rows] == ["single"]
    # used_chars 取候选声明值（无样本）：body_ryumin used=8、kanji used=4 → (0.79*8 + 0.71*4)/12 = 0.7633 → 76%（与旧口径一致）
    assert rows[0]["display"] == "リュウミン 76%"
    assert rows[0]["combo_kind"] == "single_unified"
    assert rows[0]["single"]["family_key"] == "g-otfryuminpro"
    assert rows[0]["single"]["kana_score"] == 0.79 and rows[0]["single"]["kanji_score"] == 0.71
    assert rows[0]["apply"] == {"original_family_key": "1|g-otfryuminpro|n", "weight": "B"}
    # 汉字半边 <60 → 不出 single
    low_ryumin = _fake_cand("g-otfryuminpro", 0.55, group="kanji", family="G-OTF リュウミン Pro", weight="B", used=4)
    assert (
        R.build_combos(
            kana_all=[], kanji_all=[low_ryumin], kana_in_body=[body_ryumin],
            kana_source={"recommended": "body"},
        )
        == []
    )

    # 只有汉字（recommended none）→ kanji_only；<60 过滤
    rows = R.build_combos(kana_all=[], kanji_all=[kanji], kana_source={"recommended": "none"})
    assert [r["kind"] for r in rows] == ["kanji_only"] and rows[0]["display"] == "太ゴB101 80%"
    assert rows[0]["apply"]["weight"] == "B"
    assert (
        R.build_combos(
            kana_all=[], kanji_all=[_fake_cand("x", 0.59, group="kanji")],
            kana_source={"recommended": "none"},
        )
        == []
    )

    # ambiguous → note 提示人工确认；配对仍出 combo
    rows = R.build_combos(
        kana_all=[kana], kanji_all=[kanji], kana_source={"recommended": "ambiguous"}, kana_pairs=pairs
    )
    assert rows[0]["kind"] == "combo" and "不确定" in (rows[0]["note"] or "")


def test_recognize_text_combos_system_fonts(sys_font_catalog):
    text = "日本語のテストあいう"
    # 整句 msgothic → kana_source=body → single（不是 combo）
    img = _render(text, kanji_font=sys_font_catalog["kanji_font"])
    res = R.recognize_text(text, img)
    assert res["kana_source"]["recommended"] == "body"
    assert res["combo_count"] == len(res["combos"]) >= 1
    assert res["combos"][0]["kind"] == "single"
    assert res["combos"][0]["single"]["family_key"] == "msgothic"
    assert res["combos"][0]["display"].endswith("%")
    assert res["combos_meta"] == {
        "min_score": R.COMBO_MIN_SCORE,
        "min_percent": 60,
        "shown": res["combo_count"],
        "recommended": "body",
    }
    # 旧字段保留 + 短名派生挂在旧候选项 / kana_source 上
    assert res["kana"] and res["kanji"] and res["kana_source"]["body_pool_best"]["short_name"]
    assert all(c.get("short_name") for c in res["kana"] + res["kanji"])

    # 只有假名 + 未配对 → kana_only `meiryo ...%`（不凑汉字）
    kana_img = _render("あいうえお", kana_font=sys_font_catalog["kana_font"])
    res = R.recognize_text("あいうえお", kana_img)
    assert res["kana_source"]["recommended"] == "kana"
    assert res["combos"][0]["kind"] == "kana_only"
    assert res["combos"][0]["kana"]["family_key"] == "meiryo"
    assert "kanji" not in res["combos"][0]
    assert res["combos"][0]["kana_unpaired"] is True and res["combos"][0]["has_kanji"] is False
    assert res["combos"][0]["apply"]["original_family_key"] == "1|meiryo|n"

    # 只有汉字：这条合成短句匹配度 <60% → combos 被过滤为空（原始 kana/kanji 仍保留，note 说明）
    kanji_img = _render("日本語", kanji_font=sys_font_catalog["kanji_font"])
    res = R.recognize_text("日本語", kanji_img)
    assert res["kana_source"]["recommended"] == "none"
    assert res["kanji"] and res["combos"] == [] and res["combo_count"] == 0
    assert any("60%" in n for n in res["notes"])
    # kanji_only 的组装逻辑见 test_build_combos_threshold_and_kinds（纯函数）

    # 混合（假名 meiryo + 汉字 msgothic）+ 配对 → combo `… …% … …%`。
    # task-279：有汉字的框里「只评假名」的 kana_only 不压过整句同字体 single（没 single 时 kana_only 照常第一）；
    #   所以无配对时先找 kana_only（列表里可能在 single 后），配对后 combo 是第一。
    mixed_img = _render(
        text, kana_font=sys_font_catalog["kana_font"], kanji_font=sys_font_catalog["kanji_font"]
    )
    res = R.recognize_text(text, mixed_img, top_k=10)
    assert res["kana_source"]["recommended"] == "kana"
    kana_rows = [c for c in res["combos"] if c["kind"] == "kana_only"]
    assert kana_rows and kana_rows[0]["kana"]["family_key"] == "meiryo"  # 默认无配对
    assert kana_rows[0]["kana_unpaired"] is True and kana_rows[0]["has_kanji"] is True
    assert "只扫假名" in (kana_rows[0]["note"] or "")
    paired = R.recognize_text(text, mixed_img, kana_pairs={"meiryo": "msgothic"})
    combo = paired["combos"][0]
    assert combo["kind"] == "combo"
    assert combo["kana"]["family_key"] == "meiryo" and combo["kanji"]["family_key"] == "msgothic"
    assert combo["display"] == (
        f"{combo['kana']['short_name']} {combo['kana']['percent']}% "
        f"{combo['kanji']['short_name']} {combo['kanji']['percent']}%"
    )
    # 配到不存在的汉字 family → 退回 kana_only（不报错）；task-279：note 说明配对汉字不在候选池（缺字体）
    broken = R.recognize_text(text, mixed_img, kana_pairs={"meiryo": "not-a-family"})
    broken_kana = [c for c in broken["combos"] if c["kind"] == "kana_only"]
    assert broken_kana and broken_kana[0]["kana"]["family_key"] == "meiryo"
    assert "不在候选池" in (broken_kana[0]["note"] or "")
    assert "只扫假名" in (broken_kana[0]["note"] or "")
    assert broken_kana[0]["kana_unpaired"] is True
    # task-279：mixed 有汉字 + 有整句 single（msgothic）→ 整句在前、只评假名的 kana_only 在后
    kinds = [c["kind"] for c in res["combos"]]
    if "single" in kinds:
        assert kinds.index("single") < kinds.index("kana_only")
    # 纯假名框：前 4 个假名 + 整句样本（只有假名）；假名专用行领先则第一，或整句明显胜出时 single 第一
    kana_img2 = _render("あいうえおか", kana_font=sys_font_catalog["kana_font"])
    res_k = R.recognize_text("あいうえおか", kana_img2)
    assert res_k["combos"][0]["kind"] in ("kana_only", "single")
    assert res_k["script"]["kana_scored"] == "あいうえ"  # 前 4 个假名
    assert res_k["script"]["whole_scored"] == "あいうえ"
    assert all(c["kind"] in ("kana_only", "single") for c in res_k["combos"])


@pytest.mark.skipif(not REAL_FONTS_OK, reason="F: Gakusan / Gakusan Kana 字体目录不存在")
def test_recognize_text_combos_real_gakusan():
    kana_antique = os.path.join(R.DEFAULT_KANA_DIR, "G-OTF アンチック Std AN M.otf")
    kanji_futogo = os.path.join(R.DEFAULT_KANJI_DIR, "G-OTF 太ゴB101 Pro .otf")
    text = "日本語のテストあいうえお"
    mixed = _render(text, kana_font=kana_antique, kanji_font=kanji_futogo)

    # 未配对（.demo 现状）：只显示假名部分；task-279 有汉字时 kana_only 照常展示但排在 single 之后
    res = R.recognize_text(text, mixed, top_k=10)
    kana_rows = [c for c in res["combos"] if c["kind"] == "kana_only"]
    assert kana_rows, res["combos"]
    assert kana_rows[0]["kana"]["family_key"] == "g-otfantiquestd"
    assert kana_rows[0]["display"].startswith("アンチック ")
    assert "kanji" not in kana_rows[0]
    assert "只扫假名" in (kana_rows[0]["note"] or "")
    # 短名由 family_ja 派生（不是旧硬编码 antique/太go）
    assert res["kana"][0]["short_name"] == "アンチック"
    assert res["kanji"][0]["short_name"] == "太ゴB101"
    # 旧字段仍保留（兼容）
    assert res["kana"][0]["family_key"] == "g-otfantiquestd"
    assert res["kanji"][0]["family_key"] == "g-otffutogob101pro"

    # 配上 太ゴB101 → combo（两半都 ≥60%）；显示 `アンチック XX% 太ゴB101 YY%`
    paired = R.recognize_text(text, mixed, kana_pairs={"g-otfantiquestd": "g-otffutogob101pro"}, top_k=10)
    combo = [c for c in paired["combos"] if c["kind"] == "combo"][0]
    assert combo["kind"] == "combo"
    assert combo["kana"]["family_key"] == "g-otfantiquestd"
    assert combo["kanji"]["family_key"] == "g-otffutogob101pro"
    assert combo["kana"]["percent"] >= 60 and combo["kanji"]["percent"] >= 60
    assert combo["display"] == (
        f"アンチック {combo['kana']['percent']}% 太ゴB101 {combo['kanji']['percent']}%"
    )
    assert combo["percent"] == int(combo["score"] * 100 + 0.5)
    assert set(combo).issuperset({"id", "kind", "rank", "display", "short", "kana", "kanji",
                                   "score", "percent", "confidence", "paired", "apply", "margin"})
    assert "confidence" not in combo["kana"]
    # task-279：combo 综合分 = used_chars 加权（假名样本=前 4 假名，汉字样本=前 4 汉字）
    assert combo["used_chars"] == combo["kana"]["used_chars"] + combo["kanji"]["used_chars"]
    assert combo["score"] == round(
        (combo["kana"]["score"] * combo["kana"]["used_chars"] + combo["kanji"]["score"] * combo["kanji"]["used_chars"])
        / combo["used_chars"], 4)

    # 整句リュウミン → single `リュウミン XX%`
    ryumin = os.path.join(R.DEFAULT_KANJI_DIR, "G-OTF リュウミン Pro R-KL.otf")
    body = _render(text, kana_font=ryumin, kanji_font=ryumin)
    res = R.recognize_text(text, body)
    assert res["kana_source"]["recommended"] == "body"
    assert res["combos"][0]["kind"] == "single"
    assert res["combos"][0]["single"]["family_key"] == "g-otfryuminpro"
    assert res["combos"][0]["display"].startswith("リュウミン ")

    # 纯假名 → kana_only `アンチック XX%`
    kana_only_img = _render("あいうえお", kana_font=kana_antique)
    res = R.recognize_text("あいうえお", kana_only_img)
    assert res["combos"][0]["kind"] == "kana_only"
    assert res["combos"][0]["display"].startswith("アンチック ")


def _make_mixed_page_and_source(api: Api, text: str, sys_font_catalog) -> tuple[str, str]:
    pid = new_project(api)["id"]
    page = _render(
        text, kana_font=sys_font_catalog["kana_font"], kanji_font=sys_font_catalog["kanji_font"]
    )
    fid = upload_file(api, pid, "mixed_page.png", _png_bytes(page))["id"]
    slid = create_source(api, fid, x=0.5, y=0.5, content=text)["id"]
    put = api.put(f"/sources/{slid}", json={"vertices": BOX})
    assert put.status_code == 200, put.text
    return pid, slid


def test_recognize_api_combos_kana_pair_roundtrip(sys_font_catalog, api: Api):
    text = "日本語のテストあいう"
    _pid, slid = _make_mixed_page_and_source(api, text, sys_font_catalog)

    # 字体库为空 + 没有配对 → combos 仍出；task-279：有汉字的框里 kana_only 照常展示但排在 single 之后
    body = api.post("/fonts/recognize", json={"source_id": slid, "top_k": 10}).json()
    assert body["kana_source"]["recommended"] == "kana"
    kana_rows = [c for c in body["combos"] if c["kind"] == "kana_only"]
    assert kana_rows and kana_rows[0]["kana"]["family_key"] == "meiryo"
    assert kana_rows[0]["in_library"] is False
    assert kana_rows[0]["kana_unpaired"] is True and "只扫假名" in (kana_rows[0]["note"] or "")
    assert body["combo_count"] == len(body["combos"])
    # task-279：响应带 combo_kind / scope / used_chars / samples 等三类字段
    assert all("combo_kind" in c and "samples" in c for c in body["combos"])
    assert body["sampling"]["mode"] == "front" and body["sampling"]["n_kana"] == 4

    # 导入 2 个系统字体（msgothic=正文 / meiryo=假名）
    items = R.library_items_from_catalog(sys_font_catalog["catalog"])
    res = api.post("/teams/local-team/fonts", json={"fonts": items})
    assert res.status_code == 200 and res.json()["created"] == 2
    rows = api.get("/teams/local-team/fonts?kind=1&limit=100").json()
    by_key = {r["family_key"]: r for r in rows}
    meiryo_id = by_key["meiryo"]["id"]
    # 未配对：假名 group 的 kana_pair = null；非假名没有该字段
    assert by_key["meiryo"]["kana_pair"] is None
    assert "kana_pair" not in by_key["msgothic"]

    # 列表（group=family）同样带 kana_pair
    groups = api.get("/teams/local-team/fonts?kind=1&group=family&limit=100").json()
    g_by_key = {r["family_key"]: r for r in groups}
    assert g_by_key["meiryo"]["kana_pair"] is None

    # 设置配对（用假名任意一条字重记录的 fiid 都行）
    res = api.put(f"/teams/local-team/fonts/{meiryo_id}/kana-pair", json={"kanji_family_key": "msgothic"})
    assert res.status_code == 200, res.text
    pair = res.json()["kana_pair"]
    assert pair["status"] == "paired" and pair["kanji_family_key"] == "msgothic"
    assert pair["kanji_family"] == "MS Gothic" or pair["kanji_family"]
    assert pair["aligned_weights"] and pair["aligned_weights"][0] in ("L", "R", "M", "B", "H")
    assert pair["kanji_family_ja"] == by_key["msgothic"]["family_ja"]

    # 配对后识别 → combo；两半 in_library
    body = api.post("/fonts/recognize", json={"source_id": slid, "top_k": 10}).json()
    combo = [c for c in body["combos"] if c["kind"] == "combo"][0]
    assert combo["kind"] == "combo"
    assert combo["kana"]["family_key"] == "meiryo" and combo["kanji"]["family_key"] == "msgothic"
    assert combo["kana"]["in_library"] is True and combo["kanji"]["in_library"] is True
    assert combo["in_library"] is True
    assert combo["display"].startswith(combo["kana"]["short_name"] + " ")
    assert " " + combo["kanji"]["short_name"] + " " in combo["display"]
    assert body["kana_pairs"] == {"meiryo": "msgothic"}

    # 清除配对 → 又回到 kana_only（不再 combo；有汉字时排在 single 后面，仍列出）
    res = api.put(f"/teams/local-team/fonts/{meiryo_id}/kana-pair", json={"kanji_family_key": ""})
    assert res.status_code == 200 and res.json()["kana_pair"] is None
    body = api.post("/fonts/recognize", json={"source_id": slid, "top_k": 10}).json()
    assert not any(c["kind"] == "combo" for c in body["combos"])
    assert [c for c in body["combos"] if c["kind"] == "kana_only"], body["combos"]
    assert body["kana_pairs"] == {}
