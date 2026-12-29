"""task-176 · B-64 客户端字体目录字体文件 API 测试。

覆盖：
* `GET /local/v1/client/font-directory/fonts`：目录缺失/空目录 → 0；递归扫描（ttf/otf/ttc/大写扩展名）；
  fontTools 读 name 表（family 1/16/21、full 4、PS 6、多语言去重）、weight(OS/2)、italic(head/OS2/post)；
  ttc union；坏文件进 skipped 不 500；非字体文件忽略；按 file 排序；
  缓存（size+mtime_ns；未变不重解析）、改动一个文件只重解析该文件、`?refresh=1` 全量重解析；
  护栏（FONT_SCAN_MAX_FILES / FONT_SCAN_TIME_BUDGET_S）→ truncated；
  真实字体（可用 MOEFLOW_REAL_FONT_DIR 指定的目录，若存在）names 验证。
 * `GET /local/v1/client/font-directory/fonts/file?file=`：字节一致、Content-Type（ttf/otf/collection）、
  中文/子目录/URL 编码；404；`..`/绝对路径/盘符/反斜杠穿越/符号链接越界 → 403；非字体/缺参 → 400；
  目录不存在 → 404。
 * B-64 修复（默认多 root）：默认「全部地址」（及跟随它的原/替换目录）= 系统字体目录 + 当前用户字体目录
   （`%LOCALAPPDATA%\\Microsoft\\Windows\\Fonts`，存在才参与）；自定义目录不自动加；两 root 扫描/列表/按序去重/
   serve；用户目录不存在 / 动态出现 / 移除；`_user_font_dir()` 的 `%LOCALAPPDATA%` 缺失回落。
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_v1compat import Api, api, app  # noqa: E402
from moeflow_client.api import local_fonts  # noqa: E402

FF = os.environ.get("MOEFLOW_REAL_FONT_DIR", str(Path(__file__).resolve().parent / "fixtures" / "real_fonts"))
REAL_SAMPLES = ["真白萌歌人體.otf", "真白萌竹體M.otf", "真白萌角明体M.otf"]


@pytest.fixture(autouse=True)
def _clear_font_meta_cache():
    local_fonts._FONT_META_CACHE.clear()
    yield
    local_fonts._FONT_META_CACHE.clear()


# ---------------------------------------------------------------------------
# 合成字体（fontTools FontBuilder；TTF / TTC；不依赖外部字体）
# ---------------------------------------------------------------------------
def build_font(
    path: Path,
    *,
    family: str,
    full: str | None = None,
    ps: str | None = None,
    weight: int = 400,
    italic: bool = False,
    typo_family: str | None = None,
) -> Path:
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen

    path.parent.mkdir(parents=True, exist_ok=True)
    fb = FontBuilder(1000, isTTF=True)
    fb.setupGlyphOrder([".notdef"])
    fb.setupCharacterMap({})
    pen = TTGlyphPen(None)
    fb.setupGlyf({".notdef": pen.glyph()})
    fb.setupHorizontalMetrics({".notdef": (600, 0)})
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    names = {1: family, 2: "Regular", 4: full or family, 6: ps or family.replace(" ", "")}
    names[16] = typo_family or family
    fb.setupNameTable(names)
    fb.setupOS2(
        sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200,
        usWeightClass=weight, fsSelection=0x01 if italic else 0x40,
    )
    fb.setupPost(italicAngle=-12 if italic else 0)
    if italic:
        fb.font["head"].macStyle = 0x02
    fb.save(str(path))
    return path


def build_ttc(path: Path, font_paths: list[Path]) -> Path:
    from fontTools.ttLib import TTCollection, TTFont

    coll = TTCollection()
    coll.fonts = [TTFont(str(p)) for p in font_paths]
    path.parent.mkdir(parents=True, exist_ok=True)
    coll.save(str(path))
    return path


def set_dir(api: Api, directory: Path | str) -> dict:
    r = api.put("/client/font-directory", json={"path": str(directory)})
    assert r.status_code == 200, r.text[:300]
    return r.json()


def scan(api: Api, **params) -> dict:
    r = api.get("/client/font-directory/fonts", params=params)
    assert r.status_code == 200, r.text[:500]
    return r.json()


def by_file(body: dict) -> dict[str, dict]:
    return {f["file"]: f for f in body["fonts"]}


def serve(api: Api, rel: str | None = None, **params):
    p = dict(params)
    if rel is not None:
        p["file"] = rel
    return api.get("/client/font-directory/fonts/file", params=p)


ENTRY_KEYS = {"file", "size", "mtime", "family_names", "full_names", "ps_names", "weight", "italic", "script"}
#: task-283：`script` = 该字体 cmap 的假名/汉字覆盖统计（纯数字，不含字体字节）


# ===========================================================================
# 1. 目录缺失 / 空目录 → 200 + 0 条（不报错）
# ===========================================================================
def test_font_files_empty_and_missing_directory(api: Api, tmp_path: Path, monkeypatch):
    # task-192：默认「全部地址」= 系统字体文件夹；用不存在的临时系统目录模拟「目录缺失」
    system_dir = os.path.abspath(str(tmp_path / "system-fonts-missing"))
    # B-64 修复：默认还会扫当前用户字体目录 → 这里也指向不存在的临时目录（不受本机用户字体影响）
    user_dir = os.path.abspath(str(tmp_path / "user-fonts-missing"))
    monkeypatch.setattr(local_fonts, "_system_font_dir", lambda: system_dir)
    monkeypatch.setattr(local_fonts, "_user_font_dir", lambda: user_dir)
    # 默认目录（系统字体文件夹）尚不存在 → 200 exists:false count:0（原/替换都跟随 all）
    r = api.get("/client/font-directory/fonts")
    assert r.status_code == 200, r.text
    b = r.json()
    d0 = api.get("/client/font-directory").json()
    assert d0["default_path"] == system_dir and d0["path"] == system_dir
    assert b["directory"] == d0["path"] and b["directory"] == d0["default_path"]
    assert b["exists"] is False and b["count"] == 0 and b["fonts"] == [] and b["skipped"] == []
    assert b["truncated"] is False and b["total_candidates"] == 0 and b["scanned"] == 0
    assert b["max_files"] == local_fonts.FONT_SCAN_MAX_FILES and b["cached"] is False and b["parsed"] == 0
    # kind=1 / kind=2（原/替换都跟随 all）也同样为空，directory 仍是同一个
    for params in ({"kind": 1}, {"kind": 2}):
        bk = scan(api, **params)
        assert bk["exists"] is False and bk["count"] == 0 and bk["directory"] == system_dir
    # 不创建目录
    assert not os.path.exists(system_dir)

    # 空目录（存在）→ exists:true count:0
    empty = tmp_path / "empty-fonts"
    empty.mkdir()
    set_dir(api, empty)
    b2 = scan(api)
    assert b2["exists"] is True and b2["count"] == 0 and b2["fonts"] == [] and b2["skipped"] == []
    assert b2["truncated"] is False and b2["total_candidates"] == 0 and b2["scanned"] == 0
    assert os.path.normcase(b2["directory"]) == os.path.normcase(str(empty))


# ===========================================================================
# 2. 扫描解析：name 表（family 1/16/21、full 4、PS 6）、weight/italic、ttc union、
#    子目录/大小写扩展名、坏文件 skipped、非字体忽略、排序
# ===========================================================================
def test_scan_parses_names_weights_italic_recursive_and_skips_bad(api: Api, tmp_path: Path):
    d = tmp_path / "font-scan"
    d.mkdir()
    a = build_font(d / "FamilyA.ttf", family="Test Family A", full="Test Family A Regular",
                   ps="TestFamilyA-Regular", weight=700, italic=False)
    b = build_font(d / "nested" / "測試字體B.ttf", family="Test Family B", typo_family="Test Family B Typo",
                   full="Test Family B Italic", ps="TestFamilyB-Italic", weight=400, italic=True)
    c = build_font(d / "_ttc_src" / "C.ttf", family="Family C", full="Family C Regular", ps="FamilyC-Regular", weight=500)
    dd = build_font(d / "_ttc_src" / "D.ttf", family="Family D", full="Family D Full", ps="FamilyD-Book", weight=600)
    # 不把 _ttc_src 的 .ttf 留在扫描目录里：把源移出目录后再放 ttc
    src_dir = tmp_path / "_ttc_src_outside"
    shutil.move(str(d / "_ttc_src"), str(src_dir))
    ttc = build_ttc(d / "Bundled.ttc", [src_dir / "C.ttf", src_dir / "D.ttf"])
    up = build_font(d / "Upper" / "UP.TTF", family="Upper Font", full="Upper Font Regular",
                    ps="UpperFont-Regular", weight=800)
    bad = d / "bad.ttf"
    bad.write_bytes(b"this is not a font file")
    (d / "readme.txt").write_text("ignore me", encoding="utf-8")
    (d / "nested" / "cover.png").write_bytes(b"\x89PNG\r\n")

    set_dir(api, d)
    body = scan(api)
    assert body["exists"] is True and body["truncated"] is False
    assert body["total_candidates"] == 5, body["total_candidates"]
    assert body["scanned"] == 5 and body["count"] == 4
    assert body["cached"] is False and body["parsed"] == 5, "parsed = 实际调用 fontTools 的候选数（含 1 个失败进 skipped）"
    assert [f["file"] for f in body["fonts"]] == [
        "Bundled.ttc", "FamilyA.ttf", "nested/測試字體B.ttf", "Upper/UP.TTF",
    ], [f["file"] for f in body["fonts"]]
    assert len(body["skipped"]) == 1 and body["skipped"][0]["file"] == "bad.ttf"
    assert body["skipped"][0]["reason"]
    for entry in body["fonts"]:
        assert set(entry) == ENTRY_KEYS, entry
        assert set(entry["script"]) == {"kind", "source", "kana_glyphs", "kanji_glyphs"}, entry
        assert entry["script"]["kind"] in ("kana_only", "body", "unknown")
        assert entry["family_names"] and entry["full_names"] and entry["ps_names"]
        assert isinstance(entry["size"], int) and entry["size"] > 0
        assert isinstance(entry["mtime"], int) and entry["mtime"] > 1_000_000_000

    f = by_file(body)
    # FamilyA：family 列表只来自 nameID 1/16/21（去重）；full=4；ps=6；OS/2 usWeightClass=700
    fa = f["FamilyA.ttf"]
    assert fa["family_names"] == ["Test Family A"]
    assert fa["full_names"] == ["Test Family A Regular"]
    assert fa["ps_names"] == ["TestFamilyA-Regular"]
    assert fa["weight"] == 700 and fa["italic"] is False
    assert fa["size"] == a.stat().st_size and abs(fa["mtime"] - int(a.stat().st_mtime)) <= 1
    # 子目录 + 中文名 + typographic family(16) 与 family(1) 都收；italic=True
    fb = f["nested/測試字體B.ttf"]
    assert fb["family_names"] == ["Test Family B", "Test Family B Typo"], fb["family_names"]
    assert fb["full_names"] == ["Test Family B Italic"] and fb["ps_names"] == ["TestFamilyB-Italic"]
    assert fb["weight"] == 400 and fb["italic"] is True
    assert fb["size"] == b.stat().st_size
    # TTC：所有子字体 names 并集；weight 取第一个；full/ps 并集
    tc = f["Bundled.ttc"]
    assert tc["size"] == ttc.stat().st_size
    assert tc["family_names"] == ["Family C", "Family D"]
    assert tc["full_names"] == ["Family C Regular", "Family D Full"]
    assert tc["ps_names"] == ["FamilyC-Regular", "FamilyD-Book"]
    assert tc["weight"] == 500 and tc["italic"] is False
    # 大写扩展名 .TTF 也扫描；weight 800
    uf = f["Upper/UP.TTF"]
    assert uf["family_names"] == ["Upper Font"] and uf["weight"] == 800 and uf["italic"] is False
    # 非字体文件不被列入 fonts 也不进 skipped；坏文件进 skipped
    assert "readme.txt" not in f and "nested/cover.png" not in f
    assert "bad.ttf" not in f


# ===========================================================================
# 3. 缓存：size+mtime_ns 命中不重解析；单文件改动只重解析它；refresh=1 全量
# ===========================================================================
def test_scan_cache_mtime_size_and_refresh(api: Api, tmp_path: Path, monkeypatch):
    d = tmp_path / "font-cache"
    d.mkdir()
    p1 = build_font(d / "One.ttf", family="Cache One", weight=400)
    p2 = build_font(d / "Two.ttf", family="Cache Two", weight=400)
    set_dir(api, d)

    orig_parse = local_fonts._parse_font_file
    calls: list[str] = []

    def counting(path, ext):
        calls.append(os.path.basename(path))
        return orig_parse(path, ext)

    monkeypatch.setattr(local_fonts, "_parse_font_file", counting)

    b1 = scan(api)
    assert b1["parsed"] == 2 and b1["cached"] is False and len(calls) == 2
    assert b1["count"] == 2

    # 未变 → 命中缓存，不解析
    b2 = scan(api)
    assert b2["parsed"] == 0 and b2["cached"] is True and len(calls) == 2
    assert [x["family_names"] for x in b2["fonts"]] == [["Cache One"], ["Cache Two"]]

    # 只改 One（size 变；mtime 显式推进）→ 只重解析 One
    build_font(p1, family="Cache One Changed", weight=700)
    os.utime(p1, (p1.stat().st_atime + 5, p1.stat().st_mtime + 5))
    b3 = scan(api)
    assert b3["parsed"] == 1 and b3["cached"] is False and len(calls) == 3
    f3 = by_file(b3)
    assert f3["One.ttf"]["family_names"] == ["Cache One Changed"] and f3["One.ttf"]["weight"] == 700
    assert f3["Two.ttf"]["family_names"] == ["Cache Two"]

    # ?refresh=1 → 强制全量重解析
    b4 = scan(api, refresh=1)
    assert b4["parsed"] == 2 and b4["cached"] is False and len(calls) == 5
    assert b4["count"] == 2
    # refresh 之后仍写回缓存 → 下一次无 refresh 命中
    b5 = scan(api)
    assert b5["parsed"] == 0 and b5["cached"] is True and len(calls) == 5

    # 只改 mtime（内容/size 相同）→ 失效并重解析
    os.utime(p2, (p2.stat().st_atime + 9, p2.stat().st_mtime + 9))
    b6 = scan(api)
    assert b6["parsed"] == 1 and len(calls) == 6

    # 新增一个文件 → 只解析新增
    p3 = build_font(d / "Three.ttf", family="Cache Three", weight=300)
    b7 = scan(api)
    assert b7["count"] == 3 and b7["parsed"] == 1 and len(calls) == 7
    assert by_file(b7)["Three.ttf"]["family_names"] == ["Cache Three"]

    # 删除一个文件 → 列表移除（不残留）
    os.remove(p3)
    b8 = scan(api)
    assert b8["count"] == 2 and "Three.ttf" not in by_file(b8)
    assert b8["parsed"] == 0 and b8["cached"] is True


# ===========================================================================
# 4. 真实字体样例（用户自备目录；不存在则 skip）
# ===========================================================================
def test_scan_real_font_samples_if_available(api: Api, tmp_path: Path):
    src_dir = Path(FF)
    missing = [n for n in REAL_SAMPLES if not (src_dir / n).is_file()]
    if missing:
        pytest.skip(f"真实字体样例不存在：{missing}")
    d = tmp_path / "real-fonts"
    d.mkdir()
    for name in REAL_SAMPLES:
        shutil.copyfile(src_dir / name, d / name)
    set_dir(api, d)
    body = scan(api)
    assert body["exists"] is True and body["truncated"] is False
    assert body["count"] == 3 and body["skipped"] == []
    f = by_file(body)
    assert set(f) == set(REAL_SAMPLES)
    # 真白萌歌人體.otf：nameID 16 有 真白萌-歌人體 / Masiro Utayomi；nameID 1 带字重后缀 M
    uta = f["真白萌歌人體.otf"]
    assert "真白萌-歌人體" in uta["family_names"] and "Masiro Utayomi" in uta["family_names"]
    assert "真白萌-歌人體 M" in uta["family_names"] and "Masiro Utayomi M" in uta["family_names"]
    assert "Masiro Utayomi M" in uta["full_names"] and "MasiroUtayomi-M" in uta["ps_names"]
    assert uta["weight"] == 500 and uta["italic"] is False and uta["size"] == (d / "真白萌歌人體.otf").stat().st_size
    take = f["真白萌竹體M.otf"]
    assert "真白萌-竹體" in take["family_names"] and "Masiro Take" in take["family_names"]
    assert "Masiro Take M" in take["full_names"] and "MasiroTake-M" in take["ps_names"]
    assert take["weight"] == 500 and take["italic"] is False
    kaku = f["真白萌角明体M.otf"]
    assert "真白萌-角明體" in kaku["family_names"] and "Masiro Kakumin" in kaku["family_names"]
    assert "Masiro Kakumin M" in kaku["full_names"] and "MasiroKakumin-M" in kaku["ps_names"]
    assert kaku["weight"] == 505 and kaku["italic"] is False, "macStyle=1 是 bold 位，不是 italic 位"
    # 文件名字体「体」与 name 表「體」不同 → 前端应按 names 匹配（契约匹配建议）
    assert "真白萌角明体M.otf" in f
    # serve 真字体：字节一致 + font/otf + Content-Length
    r = serve(api, "真白萌歌人體.otf")
    assert r.status_code == 200, r.text[:200]
    data = (d / "真白萌歌人體.otf").read_bytes()
    assert r.content == data
    assert r.headers["content-type"].split(";")[0] == "font/otf"
    assert int(r.headers["content-length"]) == len(data)
    assert r.content[:4] in (b"OTTO", b"\x00\x01\x00\x00", b"true"), "otf 容器（可能是 CFF 或 TrueType outlines）"
    assert "nosniff" in r.headers.get("x-content-type-options", "")


# ===========================================================================
# 5. 字体文件 serve：Content-Type / 中文子目录 / 安全校验 / 错误码
# ===========================================================================
def test_font_file_serve_content_types_and_errors(api: Api, tmp_path: Path):
    d = tmp_path / "serve-fonts"
    d.mkdir()
    ttf = build_font(d / "FamilyA.ttf", family="Serve A", ps="ServeA-Regular", weight=400)
    otf = build_font(d / "sub" / "字体 B.otf", family="Serve B", ps="ServeB-Regular", weight=500)
    c = build_font(tmp_path / "_srv_src" / "C.ttf", family="Serve C", ps="ServeC-Regular")
    dd = build_font(tmp_path / "_srv_src" / "D.ttf", family="Serve D", ps="ServeD-Book")
    ttc = build_ttc(d / "Bundled.ttc", [c, dd])
    (d / "note.txt").write_text("not a font", encoding="utf-8")
    outside = tmp_path / "secret.ttf"
    outside.write_bytes(b"\x00\x01\x00\x00OUTSIDE-SECRET")
    set_dir(api, d)

    # ttf
    r = serve(api, "FamilyA.ttf")
    assert r.status_code == 200 and r.content == ttf.read_bytes()
    assert r.headers["content-type"].split(";")[0] == "font/ttf"
    assert "private" in r.headers.get("cache-control", "").lower()
    # 子目录 + 中文 + 空格（params 自动 URL 编码）
    r2 = serve(api, "sub/字体 B.otf")
    assert r2.status_code == 200 and r2.content == otf.read_bytes()
    assert r2.headers["content-type"].split(";")[0] == "font/otf"
    # 显式 URL 编码字符串（不依赖 httpx params）
    from urllib.parse import quote

    r2b = api.request("GET", "/local/v1/client/font-directory/fonts/file?file=" + quote("sub/字体 B.otf", safe=""))
    assert r2b.status_code == 200 and r2b.content == otf.read_bytes()
    # ttc → font/collection
    r3 = serve(api, "Bundled.ttc")
    assert r3.status_code == 200 and r3.content == ttc.read_bytes()
    assert r3.headers["content-type"].split(";")[0] == "font/collection"

    # 404：不存在 / 目录内不存在的扩展名合法文件
    nf = serve(api, "nope.ttf")
    assert nf.status_code == 404 and nf.json()["code"] == "FONT_FILE_NOT_FOUND"
    # 400：缺 file / 空 / 非字体扩展名（即使文件存在）
    for params in ({}, {"file": ""}, {"file": "   "}):
        rr = api.get("/client/font-directory/fonts/file", params=params)
        assert rr.status_code == 400 and rr.json()["code"] == "FONT_FILE_INVALID", (params, rr.text[:120])
    nt = serve(api, "note.txt")
    assert nt.status_code == 400 and nt.json()["code"] == "FONT_FILE_INVALID"
    # 403：路径穿越（.. / 绝对路径 / 盘符 / 反斜杠 / 中间 ..）
    for bad in (
        "../secret.ttf",
        "sub/../../secret.ttf",
        "..\\secret.ttf",
        "sub\\..\\..\\secret.ttf",
        str(outside),
        str(outside).replace("\\", "/"),
        "C:/Windows/win.ini",
        "C:\\Windows\\win.ini",
        "sub/../FamilyA.ttf",
        "FamilyA.ttf:Zone.Identifier",
    ):
        rb = serve(api, bad)
        assert rb.status_code in (400, 403), (bad, rb.status_code, rb.text[:120])
        assert rb.status_code == 403 and rb.json()["code"] == "FONT_FILE_FORBIDDEN", (bad, rb.status_code, rb.text[:160])
    # 目录（无扩展名 / 有合法扩展名的目录）→ 404 或 400，不返回目录
    for bad in ("sub", "sub/", ".", "./"):
        rb = serve(api, bad)
        assert rb.status_code in (400, 403, 404), (bad, rb.status_code)
    # 符号链接越界（Windows 可能没有创建权限 → 尝试失败就跳过）：列扫描进 skipped，serve → 403
    link = d / "escape.ttf"
    link_ok = False
    try:
        os.symlink(outside, link)
        link_ok = True
    except (OSError, NotImplementedError):
        link_ok = False
    if link_ok:
        rl = serve(api, "escape.ttf")
        assert rl.status_code == 403 and rl.json()["code"] == "FONT_FILE_FORBIDDEN"
        sb = scan(api, refresh=1)
        assert "escape.ttf" not in by_file(sb)
        assert any(x["file"] == "escape.ttf" for x in sb["skipped"])
        os.remove(link)

    # 目录不存在 → list exists:false；file → 404 FONT_DIRECTORY_NOT_FOUND
    shutil.rmtree(d)
    lb = scan(api)
    assert lb["exists"] is False and lb["count"] == 0 and lb["fonts"] == []
    rd = serve(api, "FamilyA.ttf")
    assert rd.status_code == 404 and rd.json()["code"] == "FONT_DIRECTORY_NOT_FOUND"


# ===========================================================================
# 6. 大目录护栏：max_files / time_budget → truncated（不 500）
# ===========================================================================
def test_scan_guardrails_truncation(api: Api, tmp_path: Path, monkeypatch):
    d = tmp_path / "guard-fonts"
    d.mkdir()
    for i in range(4):
        build_font(d / f"G{i}.ttf", family=f"Guard {i}")
    set_dir(api, d)

    # 先正常扫一遍（4 条）
    b0 = scan(api)
    assert b0["count"] == 4 and b0["truncated"] is False and b0["total_candidates"] == 4

    # count 上限 = 2 → 只取排序后前 2 个，truncated=true reason=max_files
    monkeypatch.setattr(local_fonts, "FONT_SCAN_MAX_FILES", 2)
    b1 = scan(api)
    assert b1["truncated"] is True and b1["truncated_reason"] == "max_files"
    assert b1["total_candidates"] == 4 and b1["count"] == 2 and b1["scanned"] == 2 and b1["max_files"] == 2
    assert [f["file"] for f in b1["fonts"]] == ["G0.ttf", "G1.ttf"]

    # 时间预算耗尽（负数预算 → 第一条前就停）→ truncated=true reason=time_budget, 0 条
    monkeypatch.setattr(local_fonts, "FONT_SCAN_MAX_FILES", 2000)
    monkeypatch.setattr(local_fonts, "FONT_SCAN_TIME_BUDGET_S", -1.0)
    b2 = scan(api, refresh=1)
    assert b2["truncated"] is True and b2["truncated_reason"] == "time_budget"
    assert b2["count"] == 0 and b2["scanned"] == 0 and b2["total_candidates"] == 4
    # 恢复预算 → 正常
    monkeypatch.setattr(local_fonts, "FONT_SCAN_TIME_BUDGET_S", 20.0)
    b3 = scan(api)
    assert b3["count"] == 4 and b3["truncated"] is False and b3["truncated_reason"] is None


# ===========================================================================
# 7. 切换字体目录 → 扫描新目录（不串缓存）；恢复默认 → 扫描默认目录
# ===========================================================================
def test_font_directory_switch_rescans_new_dir(api: Api, tmp_path: Path, monkeypatch):
    # task-192：恢复默认 = 系统字体文件夹；用空的临时系统目录验证「恢复默认 → 扫默认目录」
    system_dir = os.path.abspath(str(tmp_path / "system-fonts-empty"))
    # B-64 修复：默认还会扫当前用户字体目录 → 这里也指向不存在的临时目录
    user_dir = os.path.abspath(str(tmp_path / "user-fonts-empty-missing"))
    monkeypatch.setattr(local_fonts, "_system_font_dir", lambda: system_dir)
    monkeypatch.setattr(local_fonts, "_user_font_dir", lambda: user_dir)
    d1 = tmp_path / "switch-one"
    d1.mkdir()
    build_font(d1 / "One.ttf", family="Switch One")
    d2 = tmp_path / "switch-two"
    d2.mkdir()
    build_font(d2 / "Two.ttf", family="Switch Two")
    set_dir(api, d1)
    b1 = scan(api)
    assert [f["file"] for f in b1["fonts"]] == ["One.ttf"]
    assert b1["directory"] == str(d1)

    set_dir(api, d2)
    b2 = scan(api)
    assert [f["file"] for f in b2["fonts"]] == ["Two.ttf"]
    assert b2["directory"] == str(d2)

    # 恢复默认 → 扫默认目录（reset 会创建默认目录；空 → 0 条）
    r = api.put("/client/font-directory", json={"path": ""})
    assert r.status_code == 200 and r.json()["is_default"] is True
    b3 = scan(api)
    assert b3["directory"] == r.json()["default_path"]
    assert b3["exists"] is True and b3["count"] == 0 and b3["fonts"] == []
    # 字体目录设置状态未因扫描改变
    g = api.get("/client/font-directory").json()
    assert g["path"] == r.json()["default_path"] and g["is_default"] is True


# ===========================================================================
# 8. task-192：3 个地址框 —— 扫描 kind（原文/替换/合并）+ 文件服务 kind
# ===========================================================================
def test_scan_kind_three_directories_and_merged(api: Api, tmp_path: Path):
    all_dir = tmp_path / "kind-all"
    all_dir.mkdir()
    build_font(all_dir / "All.ttf", family="All Font")
    orig_dir = tmp_path / "kind-orig"
    orig_dir.mkdir()
    build_font(orig_dir / "Orig.ttf", family="Original Font O")
    build_font(orig_dir / "Same.ttf", family="Original Same")
    repl_dir = tmp_path / "kind-repl"
    repl_dir.mkdir()
    build_font(repl_dir / "Repl.ttf", family="Replacement Font R")
    build_font(repl_dir / "Same.ttf", family="Replacement Same")

    # 全部地址自定义 + 原文/替换分别设置
    r = api.put(
        "/client/font-directory",
        json={
            "all_path": str(all_dir),
            "original_path": str(orig_dir),
            "replacement_path": str(repl_dir),
        },
    )
    assert r.status_code == 200, r.text

    # kind=1 → 只扫原文字体文件夹；单 root → 条目与原单目录相同（不含 kind/root）
    b1 = scan(api, kind=1)
    assert b1["kind"] == 1 and b1["directory"] == str(orig_dir)
    assert b1["exists"] is True and b1["count"] == 2
    assert [f["file"] for f in b1["fonts"]] == ["Orig.ttf", "Same.ttf"]
    assert ENTRY_KEYS == set(b1["fonts"][0])
    assert b1["fonts"][0]["family_names"] == ["Original Font O"]
    assert b1["directories"] == [str(orig_dir)]
    assert b1["roots"][0]["kind"] == 1 and b1["roots"][0]["directory"] == str(orig_dir)

    # kind=2 → 只扫替换字体文件夹
    b2 = scan(api, kind=2)
    assert b2["kind"] == 2 and b2["directory"] == str(repl_dir)
    assert [f["file"] for f in b2["fonts"]] == ["Repl.ttf", "Same.ttf"]
    assert b2["fonts"][1]["family_names"] == ["Replacement Same"]
    assert ENTRY_KEYS == set(b2["fonts"][0])

    # 缺省（合并）：两边都扫；同名文件各保留一条（用 kind/root 区分）；按 file 排序
    bm = scan(api)
    assert bm["kind"] is None and bm["directory"] == ""
    assert bm["directories"] == [str(orig_dir), str(repl_dir)]
    assert [root["kind"] for root in bm["roots"]] == [1, 2]
    assert bm["exists"] is True and bm["count"] == 4
    assert [(f["file"], f["kind"], f["root"], f["family_names"][0]) for f in bm["fonts"]] == [
        ("Orig.ttf", 1, str(orig_dir), "Original Font O"),
        ("Repl.ttf", 2, str(repl_dir), "Replacement Font R"),
        ("Same.ttf", 1, str(orig_dir), "Original Same"),
        ("Same.ttf", 2, str(repl_dir), "Replacement Same"),
    ]
    assert ENTRY_KEYS | {"kind", "root"} == set(bm["fonts"][0])
    assert bm["total_candidates"] == 4 and bm["scanned"] == 4
    assert bm["cached"] is True and bm["parsed"] == 0  # kind=1/2 已解析并缓存 → 合并扫描命中缓存

    # 原文/替换都清空（跟随全部）→ 缺省只扫「全部地址」一份（同目录不重复）；kind=1/2 也扫该目录
    r2 = api.put("/client/font-directory", json={"original_path": "", "replacement_path": ""})
    assert r2.status_code == 200
    ba = scan(api)
    assert ba["directory"] == str(all_dir) and ba["count"] == 1
    assert ba["fonts"][0]["file"] == "All.ttf"
    assert "kind" not in ba["fonts"][0] and "root" not in ba["fonts"][0]
    assert [root["directory"] for root in ba["roots"]] == [str(all_dir), str(all_dir)]
    b1a = scan(api, kind=1)
    assert b1a["directory"] == str(all_dir) and b1a["kind"] == 1 and b1a["count"] == 1
    b2a = scan(api, kind=2)
    assert b2a["directory"] == str(all_dir) and b2a["kind"] == 2 and b2a["count"] == 1

    # kind 非法 → 422 FONT_INVALID
    bad = api.get("/client/font-directory/fonts", params={"kind": 3})
    assert bad.status_code == 422 and bad.json()["code"] == "FONT_INVALID"

    # 原文字体文件夹被删掉（未重新保存）→ kind=1 exists:false；缺省合并仍能扫替换那边（跟随 all）
    orig2 = tmp_path / "orig-gone"
    assert api.put("/client/font-directory", json={"original_path": str(orig2)}).status_code == 200
    shutil.rmtree(orig2)
    bg1 = scan(api, kind=1)
    assert bg1["exists"] is False and bg1["count"] == 0 and bg1["directory"] == str(orig2)
    bm2 = scan(api)
    assert bm2["exists"] is True and bm2["count"] == 1
    assert bm2["fonts"][0]["file"] == "All.ttf"


def test_font_file_serve_kind_and_merged_lookup(api: Api, tmp_path: Path):
    all_dir = tmp_path / "serve-all"
    all_dir.mkdir()
    orig_dir = tmp_path / "serve-orig"
    orig_dir.mkdir()
    repl_dir = tmp_path / "serve-repl"
    repl_dir.mkdir()
    orig_same = build_font(orig_dir / "Same.ttf", family="Serve Original Same")
    repl_same = build_font(repl_dir / "Same.ttf", family="Serve Replacement Same")
    build_font(orig_dir / "Orig.ttf", family="Serve Orig Only")
    build_font(repl_dir / "Repl.ttf", family="Serve Repl Only")
    r = api.put(
        "/client/font-directory",
        json={
            "all_path": str(all_dir),
            "original_path": str(orig_dir),
            "replacement_path": str(repl_dir),
        },
    )
    assert r.status_code == 200, r.text

    # 不带 kind：依次找原文、替换 → 两边重名时优先原文
    assert serve(api, "Same.ttf").content == orig_same.read_bytes()
    assert serve(api, "Same.ttf", kind=1).content == orig_same.read_bytes()
    assert serve(api, "Same.ttf", kind=2).content == repl_same.read_bytes()
    # 只在一边的字体：不带 kind 也能找到；kind 指错目录 → 404
    assert serve(api, "Orig.ttf").status_code == 200
    assert serve(api, "Repl.ttf").status_code == 200
    wrong1 = serve(api, "Repl.ttf", kind=1)
    assert wrong1.status_code == 404 and wrong1.json()["code"] == "FONT_FILE_NOT_FOUND"
    wrong2 = serve(api, "Orig.ttf", kind=2)
    assert wrong2.status_code == 404 and wrong2.json()["code"] == "FONT_FILE_NOT_FOUND"
    nf = serve(api, "Nope.ttf", kind=2)
    assert nf.status_code == 404 and nf.json()["code"] == "FONT_FILE_NOT_FOUND"

    # 安全：带 kind 仍拒绝穿越 / 绝对路径 / 盘符
    for params in (
        {"file": "../secret.ttf"},
        {"file": "..\\secret.ttf", "kind": 2},
        {"file": "C:\\Windows\\win.ini", "kind": 1},
        {"file": "/etc/passwd", "kind": 2},
    ):
        rr = api.get("/client/font-directory/fonts/file", params=params)
        assert rr.status_code == 403, (params, rr.status_code, rr.text[:120])

    # 非字体扩展名 → 400；kind 非法 → 422
    (orig_dir / "note.txt").write_text("x", encoding="utf-8")
    assert serve(api, "note.txt", kind=1).status_code == 400
    assert (
        api.get(
            "/client/font-directory/fonts/file",
            params={"file": "Same.ttf", "kind": 9},
        ).status_code
        == 422
    )

    # kind 指向的目录不存在 → 404 FONT_DIRECTORY_NOT_FOUND
    shutil.rmtree(repl_dir)
    dg = serve(api, "Repl.ttf", kind=2)
    assert dg.status_code == 404 and dg.json()["code"] == "FONT_DIRECTORY_NOT_FOUND"
    # 不带 kind：原文仍能取；替换目录已删 → 404 FONT_FILE_NOT_FOUND（原文目录还在）
    assert serve(api, "Orig.ttf").status_code == 200
    gone = serve(api, "Repl.ttf")
    assert gone.status_code == 404 and gone.json()["code"] == "FONT_FILE_NOT_FOUND"


# ===========================================================================
# 9. B-64 修复：默认「全部地址」= 系统字体目录 + 当前用户字体目录
#    （Windows `%LOCALAPPDATA%\Microsoft\Windows\Fonts`；存在才参与；自定义目录不自动加）
# ===========================================================================
def test_default_scan_includes_user_font_dir_and_serves_both(
    api: Api, tmp_path: Path, monkeypatch
):
    system_dir = tmp_path / "default-system"
    user_dir = tmp_path / "default-user"
    system_dir.mkdir()
    user_dir.mkdir()
    sysabs = os.path.abspath(str(system_dir))
    userabs = os.path.abspath(str(user_dir))
    sys_font = build_font(system_dir / "SystemOnly.ttf", family="System Only Font",
                          ps="SystemOnly-Regular", weight=400)
    # 模拟用户按用户安装的 Masiro Folk（只在当前用户字体目录，不在系统字体目录）
    usr_font = build_font(user_dir / "真白萌角新書R.otf", family="Masiro Folk",
                          typo_family="Masiro Folk", ps="MasiroFolk-R", weight=400)
    usr_other = build_font(user_dir / "UserExtra.ttf", family="User Extra Font", weight=500)
    # 两个 root 里同相对路径同名 → 按 root 顺序（系统在前）保留系统那份
    shared_sys = build_font(system_dir / "Shared.ttf", family="Shared System")
    build_font(user_dir / "Shared.ttf", family="Shared User")
    monkeypatch.setattr(local_fonts, "_system_font_dir", lambda: sysabs)
    monkeypatch.setattr(local_fonts, "_user_font_dir", lambda: userabs)

    # 字体目录设置：默认 all / original / replacement 的生效 roots 都是 [系统, 用户]
    state = api.get("/client/font-directory").json()
    assert state["system_font_dir"] == sysabs
    assert state["user_font_dir"] == userabs
    assert state["default_font_dirs"] == [sysabs, userabs]
    assert state["all"]["path"] == sysabs  # 旧字段 = 第一个 root
    assert state["all"]["paths"] == [sysabs, userabs]
    assert state["original"]["paths"] == [sysabs, userabs]
    assert state["replacement"]["paths"] == [sysabs, userabs]
    assert state["all"]["is_default"] is True and state["all"]["source"] == "system_default"

    # kind=2：系统 + 用户都列；Masiro Folk（只装在用户目录）出现
    b2 = scan(api, kind=2)
    assert b2["kind"] == 2 and b2["directory"] == ""
    assert b2["directories"] == [sysabs, userabs] and b2["paths"] == [sysabs, userabs]
    assert [(r["kind"], r["directory"]) for r in b2["roots"]] == [(2, sysabs), (2, userabs)]
    assert [r["count"] for r in b2["roots"]] == [2, 3]  # 用户侧 raw 3（Shared 同名被去重）
    assert b2["exists"] is True and b2["truncated"] is False
    assert b2["count"] == 4  # 系统 2 + 用户独有 2（Shared 只保留系统那份）
    f2 = by_file(b2)
    assert "真白萌角新書R.otf" in f2
    assert "Masiro Folk" in f2["真白萌角新書R.otf"]["family_names"]
    assert "MasiroFolk-R" in f2["真白萌角新書R.otf"]["ps_names"]
    assert f2["真白萌角新書R.otf"]["weight"] == 400
    assert f2["真白萌角新書R.otf"]["root"] == userabs
    assert f2["SystemOnly.ttf"]["root"] == sysabs
    assert f2["Shared.ttf"]["root"] == sysabs
    assert f2["Shared.ttf"]["family_names"] == ["Shared System"]
    assert f2["UserExtra.ttf"]["root"] == userabs
    # 单 kind 多 root → 条目只加 root（kind 在顶层）
    assert "kind" not in f2["Shared.ttf"]
    assert ENTRY_KEYS | {"root"} == set(f2["真白萌角新書R.otf"])

    # kind=1 同样列出用户字体
    b1 = scan(api, kind=1)
    assert b1["directories"] == [sysabs, userabs] and b1["count"] == b2["count"]
    assert "真白萌角新書R.otf" in by_file(b1)

    # kind=None（缺省）：原/替换 root 集相同 → 只收一份；roots = (1,2) × (系统,用户)
    bm = scan(api)
    assert bm["kind"] is None and bm["directory"] == ""
    assert bm["directories"] == [sysabs, userabs]
    assert [(r["kind"], r["directory"]) for r in bm["roots"]] == [
        (1, sysabs), (1, userabs), (2, sysabs), (2, userabs),
    ]
    assert bm["count"] == b2["count"]
    assert "kind" not in by_file(bm)["真白萌角新書R.otf"]
    assert by_file(bm)["真白萌角新書R.otf"]["root"] == userabs

    # serve：用户目录里的字体（kind=2 / kind=1 / 不带 kind）都能取到，字节一致
    for params in ({"kind": 2}, {"kind": 1}, {}):
        r = serve(api, "真白萌角新書R.otf", **params)
        assert r.status_code == 200, (params, r.text[:200])
        assert r.content == usr_font.read_bytes()
        assert r.headers["content-type"].split(";")[0] == "font/otf"
        assert "nosniff" in r.headers.get("x-content-type-options", "")
    # 系统目录里的字体照常可取
    r_sys = serve(api, "SystemOnly.ttf", kind=2)
    assert r_sys.status_code == 200 and r_sys.content == sys_font.read_bytes()
    assert r_sys.headers["content-type"].split(";")[0] == "font/ttf"
    # 同名文件：查找顺序 = root 顺序 → 系统先命中
    r_shared = serve(api, "Shared.ttf", kind=2)
    assert r_shared.status_code == 200 and r_shared.content == shared_sys.read_bytes()
    # 用户目录独有文件不带 kind 也能取到
    assert serve(api, "UserExtra.ttf").content == usr_other.read_bytes()
    # 不存在 → FONT_FILE_NOT_FOUND（目录都在）
    nf = serve(api, "Nope.otf", kind=2)
    assert nf.status_code == 404 and nf.json()["code"] == "FONT_FILE_NOT_FOUND"


def test_custom_font_dirs_do_not_include_user_fonts(
    api: Api, tmp_path: Path, monkeypatch
):
    system_dir = tmp_path / "custom-system"
    user_dir = tmp_path / "custom-user"
    system_dir.mkdir()
    user_dir.mkdir()
    sysabs = os.path.abspath(str(system_dir))
    userabs = os.path.abspath(str(user_dir))
    build_font(system_dir / "Sys.ttf", family="Sys Font")
    build_font(user_dir / "UserOnly.ttf", family="User Only Font")
    custom_all = tmp_path / "custom-all"
    custom_all.mkdir()
    build_font(custom_all / "All.ttf", family="Custom All Font")
    custom_orig = tmp_path / "custom-orig"
    custom_orig.mkdir()
    orig_font = build_font(custom_orig / "Orig.ttf", family="Custom Orig Font")
    custom_repl = tmp_path / "custom-repl"
    custom_repl.mkdir()
    build_font(custom_repl / "Repl.ttf", family="Custom Repl Font")
    monkeypatch.setattr(local_fonts, "_system_font_dir", lambda: sysabs)
    monkeypatch.setattr(local_fonts, "_user_font_dir", lambda: userabs)

    # 自定义「全部地址」→ 只扫自定义目录（不自动加系统 / 用户字体目录）
    r = api.put("/client/font-directory", json={"all_path": str(custom_all)})
    assert r.status_code == 200, r.text
    st = r.json()
    assert st["all"]["paths"] == [str(custom_all)]
    assert st["original"]["paths"] == [str(custom_all)]
    assert st["replacement"]["paths"] == [str(custom_all)]
    assert st["all"]["is_default"] is False
    assert st["default_font_dirs"] == [sysabs, userabs]  # 「恢复默认」时仍会回两处
    for kind in (1, 2, None):
        params = {"kind": kind} if kind is not None else {}
        b = scan(api, **params)
        assert b["directories"] == [str(custom_all)]
        assert b["directory"] == str(custom_all)
        assert [f["file"] for f in b["fonts"]] == ["All.ttf"]
        assert "UserOnly.ttf" not in by_file(b) and "Sys.ttf" not in by_file(b)

    # 自定义原/替换目录 → 各扫各的；不自动加用户目录
    r2 = api.put(
        "/client/font-directory",
        json={"original_path": str(custom_orig), "replacement_path": str(custom_repl)},
    )
    assert r2.status_code == 200, r2.text
    st2 = r2.json()
    assert st2["original"]["paths"] == [str(custom_orig)]
    assert st2["replacement"]["paths"] == [str(custom_repl)]
    b1 = scan(api, kind=1)
    b2 = scan(api, kind=2)
    assert [f["file"] for f in b1["fonts"]] == ["Orig.ttf"]
    assert b1["directories"] == [str(custom_orig)]
    assert [f["file"] for f in b2["fonts"]] == ["Repl.ttf"]
    assert b2["directories"] == [str(custom_repl)]
    bm = scan(api)
    assert bm["directory"] == ""
    assert bm["directories"] == [str(custom_orig), str(custom_repl)]
    assert [(f["file"], f["kind"]) for f in bm["fonts"]] == [("Orig.ttf", 1), ("Repl.ttf", 2)]
    assert not any(f["file"] == "UserOnly.ttf" for f in bm["fonts"])
    assert serve(api, "UserOnly.ttf", kind=2).status_code == 404
    assert serve(api, "Orig.ttf", kind=1).content == orig_font.read_bytes()

    # 显式把所有地址设成用户字体目录 → 自定义（只有用户目录，不带系统目录）
    r3 = api.put(
        "/client/font-directory",
        json={"all_path": userabs, "original_path": "", "replacement_path": ""},
    )
    assert r3.status_code == 200, r3.text
    st3 = r3.json()
    assert st3["all"]["paths"] == [userabs] and st3["all"]["is_default"] is False
    b3 = scan(api, kind=2)
    assert b3["directories"] == [userabs]
    assert [f["file"] for f in b3["fonts"]] == ["UserOnly.ttf"]

    # 清空 all → 恢复默认 = 系统 + 用户两处
    r4 = api.put("/client/font-directory", json={"all_path": ""})
    assert r4.status_code == 200
    st4 = r4.json()
    assert st4["all"]["is_default"] is True
    assert st4["all"]["paths"] == [sysabs, userabs]
    b4 = scan(api, kind=2)
    assert sorted(f["file"] for f in b4["fonts"]) == ["Sys.ttf", "UserOnly.ttf"]


def test_default_scan_user_font_dir_missing_and_dynamic(
    api: Api, tmp_path: Path, monkeypatch
):
    system_dir = tmp_path / "dyn-system"
    system_dir.mkdir()
    sysabs = os.path.abspath(str(system_dir))
    user_dir = tmp_path / "dyn-user"  # 尚不存在
    userabs = os.path.abspath(str(user_dir))
    build_font(system_dir / "Sys.ttf", family="Dynamic Sys")
    monkeypatch.setattr(local_fonts, "_system_font_dir", lambda: sysabs)
    monkeypatch.setattr(local_fonts, "_user_font_dir", lambda: userabs)

    # 用户目录不存在 → 只扫系统目录（不影响默认列表；路径仍回显给设置页）
    st = api.get("/client/font-directory").json()
    assert st["user_font_dir"] == userabs
    assert st["default_font_dirs"] == [sysabs]
    assert st["all"]["paths"] == [sysabs]
    b = scan(api, kind=2)
    assert b["directories"] == [sysabs] and b["directory"] == sysabs
    assert [f["file"] for f in b["fonts"]] == ["Sys.ttf"]
    assert b["roots"][0]["count"] == 1

    # 用户目录后来出现 → 无需改设置，下一次扫描自动纳入（仅存在时参与）
    user_dir.mkdir()
    build_font(user_dir / "UserLater.ttf", family="User Later Font")
    st2 = api.get("/client/font-directory").json()
    assert st2["default_font_dirs"] == [sysabs, userabs]
    b2 = scan(api, kind=2)
    assert b2["directories"] == [sysabs, userabs]
    assert sorted(f["file"] for f in b2["fonts"]) == ["Sys.ttf", "UserLater.ttf"]

    # 用户目录再次不存在 → 自动回退为只系统目录
    shutil.rmtree(user_dir)
    b3 = scan(api, kind=2)
    assert b3["directories"] == [sysabs] and [f["file"] for f in b3["fonts"]] == ["Sys.ttf"]


def test_user_font_dir_resolution(tmp_path: Path, monkeypatch):
    if os.name != "nt":
        pytest.skip("Windows 当前用户字体目录规则（%LOCALAPPDATA%\\Microsoft\\Windows\\Fonts）")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    expected = os.path.abspath(str(tmp_path / "lad" / "Microsoft" / "Windows" / "Fonts"))
    assert local_fonts._user_font_dir() == expected

    # LOCALAPPDATA 缺失 → ~/AppData/Local/Microsoft/Windows/Fonts
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    home = tmp_path / "home"
    monkeypatch.setenv("USERPROFILE", str(home))
    fallback = os.path.abspath(
        os.path.join(str(home), "AppData", "Local", "Microsoft", "Windows", "Fonts")
    )
    assert os.path.normcase(local_fonts._user_font_dir()) == os.path.normcase(fallback)
