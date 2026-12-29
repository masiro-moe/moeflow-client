"""客户端本地电子书导入（task-190）测试。

覆盖：
* `POST /local/v1/teams/local-team/ebooks/inspect`（EPUB：nav / ncx / 无 TOC；PDF：outline / 无 outline）
* `POST .../ebooks/{token}:import`：单选 / 多选 / 全选 → 新项目 + 页文件 + chapter 表
* `GET /local/v1/projects/{pid}/chapters` + `/chapters/progress`（真实章节 / 四态进度，web 同构）
* 本地限额（`limits.py`：页数 / 体积，超限 422 `LOCAL_LIMIT_PAGES` / `LOCAL_LIMIT_SIZE`，不落半成品）
* 章节标题 / TOC 规则（首锚点>0 并首章、重复锚点、空标题、80 字截断、无 TOC → 正文）
* 错误与清理（坏文件 / 非法 token / 过期 / 幂等 DELETE / 非 local-team）
* 旧库（v3 无 chapter 表）自动补表、不丢数据、不 bump user_version
* 导入中途失败 → 回滚（project/file/chapter/image_object 全清、可重试）
* 真 EPUB 素材（存在时跑）：175 页 / 18 章 / 97MB
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sqlite3
import zipfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

import httpx
import pytest
from PIL import Image

from moeflow_client import ebook_import
from moeflow_client.app import create_app
from moeflow_client.db import Database
from moeflow_client.ids import is_local_id
from moeflow_client.importing import ImportOutcome

V1 = "/local/v1"
TEAM = "local-team"
EBOOKS = f"{V1}/teams/{TEAM}/ebooks"
REAL_EPUB = Path(os.environ.get("MOEFLOW_REAL_EPUB", str(Path(__file__).resolve().parent / "fixtures" / "sample.epub")))


# ---------------------------------------------------------------------------
# API 客户端 / fixtures（同 test_v1compat 的轻量 ASGI 调用）
# ---------------------------------------------------------------------------
class Api:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, **kwargs)

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", V1 + path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", V1 + path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", V1 + path, **kwargs)

    def delete(self, path: str, **kwargs) -> httpx.Response:
        return self.request("DELETE", V1 + path, **kwargs)


@pytest.fixture
def app(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "ws")
    yield app
    app.state.db.close()


@pytest.fixture
def api(app) -> Api:
    return Api(app)


# ---------------------------------------------------------------------------
# 素材构造
# ---------------------------------------------------------------------------
def make_png(width: int = 48, height: int = 36, color=(180, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def make_noise_png(width: int = 300, height: int = 300) -> bytes:
    """噪声 PNG（几乎不可压缩 ≈ 270 KB/页）：用于体积限额测试。"""
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), os.urandom(width * height * 3)).save(buf, format="PNG")
    return buf.getvalue()


def _image_ext_mime(data: bytes) -> tuple[str, str]:
    with Image.open(io.BytesIO(data)) as im:
        fmt = (im.format or "PNG").upper()
    if fmt == "JPEG":
        return "jpg", "image/jpeg"
    return "png", "image/png"


def build_epub(
    pages: list[bytes],
    toc: list[tuple[int, str]] | None = None,
    *,
    toc_mode: str = "nav",
    title: str = "测试之书",
    author: str = "测试作者",
    language: str = "ja",
) -> bytes:
    """构造最小合法 EPUB：pages 为 spine 页图（逐页 xhtml 引用）；toc = [(页下标, 标题)]。"""
    assert pages, "至少一页"
    manifest: list[str] = []
    spine: list[str] = []
    entries: dict[str, bytes] = {}
    for i, data in enumerate(pages):
        ext, mime = _image_ext_mime(data)
        image_href = f"../Images/img{i:04d}.{ext}"
        if i % 2 == 1:  # 一半页面用 SVG <image xlink:href>（覆盖两种引用写法）
            body = (
                '<svg xmlns="http://www.w3.org/2000/svg" '
                'xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 48 36">'
                f'<image width="48" height="36" xlink:href="{image_href}"/></svg>'
            )
        else:
            body = f'<img src="{image_href}" alt="page {i + 1}"/>'
        xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>page</title></head>'
            f"<body>{body}</body></html>"
        )
        entries[f"OEBPS/Text/part{i:04d}.xhtml"] = xhtml.encode("utf-8")
        entries[f"OEBPS/Images/img{i:04d}.{ext}"] = data
        manifest.append(
            f'<item id="p{i}" href="Text/part{i:04d}.xhtml" media-type="application/xhtml+xml"/>'
        )
        manifest.append(f'<item id="img{i}" href="Images/img{i:04d}.{ext}" media-type="{mime}"/>')
        spine.append(f'<itemref idref="p{i}"/>')

    toc = list(toc or [])
    spine_attr = ""
    if toc and toc_mode == "nav":
        items = "".join(
            f'<li><a href="Text/part{page:04d}.xhtml">{xml_escape(text)}</a></li>'
            for page, text in toc
        )
        nav = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops"><head><title>nav</title></head><body>'
            f'<nav epub:type="toc" id="toc"><ol>{items}</ol></nav></body></html>'
        )
        entries["OEBPS/nav.xhtml"] = nav.encode("utf-8")
        manifest.append(
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        )
    elif toc and toc_mode == "ncx":
        points = "".join(
            f'<navPoint id="n{i}" playOrder="{i + 1}"><navLabel><text>{xml_escape(text)}</text>'
            f'</navLabel><content src="Text/part{page:04d}.xhtml"/></navPoint>'
            for i, (page, text) in enumerate(toc)
        )
        ncx = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
            f"<head/><docTitle><text>{xml_escape(title)}</text></docTitle>"
            f"<navMap>{points}</navMap></ncx>"
        )
        entries["OEBPS/toc.ncx"] = ncx.encode("utf-8")
        manifest.append(
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        )
        spine_attr = ' toc="ncx"'

    opf = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        '<dc:identifier id="uid">test-book</dc:identifier>'
        f"<dc:title>{xml_escape(title)}</dc:title>"
        f"<dc:creator>{xml_escape(author)}</dc:creator>"
        f"<dc:language>{xml_escape(language)}</dc:language>"
        "</metadata>"
        f"<manifest>{''.join(manifest)}</manifest>"
        f"<spine{spine_attr}>{''.join(spine)}</spine>"
        "</package>"
    )
    entries["OEBPS/content.opf"] = opf.encode("utf-8")
    container = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles><rootfile full-path=\"OEBPS/content.opf\" "
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr("META-INF/container.xml", container)
        for name, payload in entries.items():
            zf.writestr(name, payload)
    return buf.getvalue()


def build_pdf(
    page_count: int = 6,
    outline: list[tuple[int, str, int]] | None = None,
    *,
    title: str = "PDF 测试书",
    author: str = "PDF 作者",
) -> bytes:
    """用 PyMuPDF 造带 outline 的 PDF（outline 页号 1 基，如 web get_toc）。"""
    import pymupdf

    doc = pymupdf.open()
    for i in range(page_count):
        page = doc.new_page(width=420, height=595)
        page.insert_text((60, 90), f"PDF page {i + 1}", fontsize=24)
        page.draw_rect(pymupdf.Rect(40, 120, 380, 500), color=(0.8, 0.2, 0.2), fill=(0.95, 0.9, 0.9))
    if outline:
        doc.set_toc(outline)
    doc.set_metadata({"title": title or "", "author": author or ""})
    data = doc.tobytes()
    doc.close()
    return data


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def inspect_upload(
    api: Api,
    data: bytes,
    filename: str = "book.epub",
    content_type: str = "application/epub+zip",
) -> httpx.Response:
    return api.post(
        f"/teams/{TEAM}/ebooks/inspect", files={"file": (filename, data, content_type)}
    )


def inspect_ok(api: Api, data: bytes, filename: str = "book.epub") -> dict[str, Any]:
    res = inspect_upload(api, data, filename)
    assert res.status_code == 200, res.text
    return res.json()


def import_ebook(api: Api, token: str, payload: dict[str, Any]) -> httpx.Response:
    return api.post(f"/teams/{TEAM}/ebooks/{token}:import", json=payload)


def create_source(api: Api, fid: str, content: str = "") -> dict[str, Any]:
    res = api.post(
        f"/files/{fid}/sources", json={"content": content, "x": 0.2, "y": 0.2, "position_type": 1}
    )
    assert res.status_code == 201, res.text
    return res.json()


def create_translation(api: Api, slid: str, content: str, target: str = "zh-CN") -> dict[str, Any]:
    res = api.post(f"/sources/{slid}/translations", json={"content": content, "target_id": target})
    assert res.status_code == 200, res.text
    return res.json()


def set_selected(api: Api, tlid: str, selected: bool = True) -> dict[str, Any]:
    res = api.put(f"/translations/{tlid}", json={"selected": selected})
    assert res.status_code == 200, res.text
    return res.json()


# ---------------------------------------------------------------------------
# 1. inspect：EPUB 章节规则（首锚点并入 / 重复锚点 / 空标题 / 截断）
# ---------------------------------------------------------------------------
def test_inspect_epub_chapter_rules(api: Api, tmp_path: Path):
    images = [make_png(48, 36, (i * 20, 60, 120)) for i in range(8)]
    toc = [(2, "第一章"), (2, "重复锚点应丢弃"), (4, "长" * 100), (6, ""), (7, "终章")]
    data = build_epub(images, toc, title="测试之书", author="作者甲", language="ja")

    res = inspect_upload(api, data)
    assert res.status_code == 200, res.text
    body = res.json()
    assert len(body["token"]) == 32 and all(c in "0123456789abcdef" for c in body["token"])
    assert body["filename"] == "book.epub" and body["kind"] == "epub"
    assert body["title"] == "测试之书" and body["author"] == "作者甲" and body["language"] == "ja"
    assert body["pageCount"] == 8
    assert body["sourceBytes"] == len(data)
    assert body["totalBytes"] == sum(len(img) for img in images)

    # limits = 本地默认（1000 页 / 2048 MB；无独立平均上限；本地无原图豁免）
    lim = body["limits"]
    assert lim["maxPagesPerProject"] == 1000 and lim["maxProjectSizeMb"] == "2048 MB"
    assert lim["maxAvgFileSizeMb"] == "2048 MB"
    assert lim["maxProjectSizeKb"] == 2048 * 1024
    assert lim["maxAvgFileSizeKb"] == lim["maxProjectSizeKb"]
    assert lim["uploadOriginalExempt"] is False
    # round9：客户端默认目标语言含繁中（zh-CN + zh-TW）
    assert body["defaultTargetLanguages"] == ["zh-CN", "zh-TW"]

    chapters = body["chapters"]
    assert [c["index"] for c in chapters] == [0, 1, 2, 3]
    assert [c["title"] for c in chapters] == ["第一章", "长" * 80, "第3章", "终章"]
    # 首锚点 2 > 0 → 前 2 页并入首章（startPage=0）；重复锚点只留第一条；空标题用「第N章」
    assert (chapters[0]["startPage"], chapters[0]["endPage"], chapters[0]["pageCount"]) == (0, 3, 4)
    assert (chapters[1]["startPage"], chapters[1]["endPage"], chapters[1]["pageCount"]) == (4, 5, 2)
    assert (chapters[2]["startPage"], chapters[2]["endPage"], chapters[2]["pageCount"]) == (6, 6, 1)
    assert (chapters[3]["startPage"], chapters[3]["endPage"], chapters[3]["pageCount"]) == (7, 7, 1)
    assert chapters[0]["bytes"] == sum(len(img) for img in images[0:4])
    assert sum(c["pageCount"] for c in chapters) == 8
    assert sum(c["bytes"] for c in chapters) == body["totalBytes"]
    # task-197 additive：每章 sizeKb = 章内逐页 ceil(bytes/1024) 之和（不是 ceil(章 bytes/1024)）
    assert chapters[0]["sizeKb"] == sum((len(img) + 1023) // 1024 for img in images[0:4])
    assert sum(c["sizeKb"] for c in chapters) == sum((len(img) + 1023) // 1024 for img in images)
    assert body["totalSizeKb"] == sum(c["sizeKb"] for c in chapters)
    # 区间连续且互不重叠
    for prev, nxt in zip(chapters, chapters[1:]):
        assert nxt["startPage"] == prev["endPage"] + 1

    # 暂存目录：meta.json + pages/（原始 source.epub 已删）
    staging = Path(api.app.state.settings.data_dir) / "ebooks_tmp" / body["token"]
    assert (staging / "meta.json").is_file()
    assert (staging / "pages").is_dir() and len(list((staging / "pages").iterdir())) == 8
    assert not list(staging.glob("source.*"))
    # inspect 不建项目
    assert api.get("/user/projects").json() == []

    # 清理
    d = api.delete(f"/teams/{TEAM}/ebooks/{body['token']}")
    assert d.status_code == 200 and d.json()["removed"] is True
    assert not staging.exists()


def test_inspect_epub_ncx_and_no_toc_fallback(api: Api):
    images = [make_png(40, 30, (i * 30, 90, 30)) for i in range(4)]
    data = build_epub(images, [(1, "NCX 一章"), (3, "NCX 二章")], toc_mode="ncx")
    body = inspect_ok(api, data)
    assert [c["title"] for c in body["chapters"]] == ["NCX 一章", "NCX 二章"]
    assert [(c["startPage"], c["endPage"], c["pageCount"]) for c in body["chapters"]] == [
        (0, 2, 3),
        (3, 3, 1),
    ]

    # 无 TOC → 单章「正文」（全部页）
    data2 = build_epub(images[:3], None)
    body2 = inspect_ok(api, data2)
    assert body2["chapters"] == [
        {
            "index": 0,
            "title": "正文",
            "startPage": 0,
            "endPage": 2,
            "pageCount": 3,
            "bytes": sum(len(img) for img in images[:3]),
            # task-197 additive：逐页 ceil(bytes/1024) 之和（与 file_size_kb 同口径）
            "sizeKb": sum((len(img) + 1023) // 1024 for img in images[:3]),
        }
    ]


# ---------------------------------------------------------------------------
# 2. import：单选 / 多选 / 全选 + chapters API（真实章节）
# ---------------------------------------------------------------------------
@pytest.fixture
def small_book() -> dict[str, Any]:
    """6 页 / 3 章（每章 2 页）的合成 EPUB。"""
    images = [make_png(48, 36, (i * 35, 70, 130)) for i in range(6)]
    toc = [(0, "封面"), (2, "第一话"), (4, "第二话")]
    data = build_epub(images, toc, title="六页测试书", author="著者", language="ja")
    return {"data": data, "images": images, "toc": toc}


def _assert_uploaded_chapters(
    api: Api,
    pid: str,
    *,
    expected: list[tuple[str, int, int]],
    files: list[dict],
) -> list[dict]:
    """核对 chapters API（display_name / seq / start_page_index / page_count / start_file）。"""
    res = api.get(f"/projects/{pid}/chapters")
    assert res.status_code == 200, res.text
    chapters = res.json()["data"]
    assert len(chapters) == len(expected)
    for i, (chapter, (name, start, count)) in enumerate(zip(chapters, expected)):
        assert is_local_id(chapter["id"], "c"), chapter["id"]
        assert chapter["type"] == 0
        assert chapter["seq"] == i + 1
        assert chapter["custom_name"] == name
        assert chapter["display_name"] == name
        assert chapter["name"] == name  # 兼容别名
        assert chapter["start_page_index"] == start
        assert chapter["page_count"] == count
        assert chapter["start_file_id"] == files[start]["id"]
        assert chapter["start_file"] == {"id": files[start]["id"], "name": files[start]["name"]}
        assert chapter["thumbnail"] == ""
        assert chapter["create_time"] and chapter["edit_time"]
    return chapters


def test_import_single_chapter(api: Api, small_book):
    body = inspect_ok(api, small_book["data"])
    token = body["token"]
    res = import_ebook(api, token, {"chapterIndexes": [1]})
    assert res.status_code == 200, res.text
    got = res.json()
    assert got["projectSetID"] == "local-project-set"
    assert got["chapters"] == 1 and got["pages"] == 2
    assert got["message"] == "导入成功，已创建项目"
    pid = got["projectID"]
    assert is_local_id(pid, "p")

    project = api.get(f"/projects/{pid}").json()
    assert project["name"] == "六页测试书"  # 缺省 = 书名
    assert project["intro"] == ""
    assert project["source_language"]["code"] == "ja"
    assert project["target_languages"] == ["zh-CN", "zh-TW"]
    assert project["project_set"]["id"] == "local-project-set"

    files_res = api.get(f"/projects/{pid}/files", params={"limit": 100})
    assert files_res.status_code == 200
    files = files_res.json()
    assert [f["name"] for f in files] == ["0001.png", "0002.png"]
    _assert_uploaded_chapters(api, pid, expected=[("第一话", 0, 2)], files=files)

    # DB：page_rank 连续 0..n-1；chapter 行与文件、项目关联正确
    db = api.app.state.db
    rows = db.query_all("SELECT fid, name, page_rank, type FROM file WHERE pid = ? ORDER BY page_rank", (pid,))
    assert [r["page_rank"] for r in rows] == [0, 1]
    assert all(r["type"] == 2 for r in rows)
    crows = db.query_all("SELECT * FROM chapter WHERE project_id = ?", (pid,))
    assert len(crows) == 1
    assert crows[0]["start_file_id"] == files[0]["id"]
    assert crows[0]["type"] == 0 and crows[0]["seq"] == 1 and crows[0]["custom_name"] == "第一话"
    assert db.query_one("SELECT target_languages_json FROM project WHERE pid = ?", (pid,))[
        "target_languages_json"
    ] == json.dumps(["zh-CN", "zh-TW"], ensure_ascii=False)
    # 每页落盘（内容寻址）且 image_object ref_count = 1
    assert db.count("image_object") == 2
    assert all(r["ref_count"] == 1 for r in db.query_all("SELECT ref_count FROM image_object"))
    for row in rows:
        assert (api.app.state.storage.storage_dir / row["fid"]).exists() is False  # blob 按 sha 存，不按 fid

    # 进度：无标注 → 全 0；target_id 缺省 = 首目标语言 code
    prog = api.get(f"/projects/{pid}/chapters/progress")
    assert prog.status_code == 200
    pbody = prog.json()
    assert pbody["target_id"] == "zh-CN"
    assert len(pbody["data"]) == 1
    item = pbody["data"][0]
    assert item["chapter_id"] == crows[0]["chapter_id"]
    assert item["display_name"] == "第一话" and item["type"] == 0
    assert item["start_page_index"] == 0 and item["page_count"] == 2
    assert item["page_states"] == [0, 0]
    assert item["pages_marked"] == 0 and item["pages_unmarked"] == 2
    assert item["has_content"] is False and item["entries_total"] == 0

    # token 导入成功即删 → 不可重复导入 / DELETE 幂等
    again = import_ebook(api, token, {"chapterIndexes": [0]})
    assert again.status_code == 404 and again.json()["code"] == "EBOOK_NOT_FOUND"
    d = api.delete(f"/teams/{TEAM}/ebooks/{token}")
    assert d.status_code == 200 and d.json() == {"message": "已清理", "removed": False}
    assert not (Path(api.app.state.settings.data_dir) / "ebooks_tmp" / token).exists()


def test_import_multi_and_all_chapters(api: Api, small_book):
    # ---- 多选（乱序 + 重复输入 → 去重并按章序）----
    body = inspect_ok(api, small_book["data"])
    res = import_ebook(
        api,
        body["token"],
        {
            "chapterIndexes": [2, 0, 2],
            "name": "多选项目",
            "intro": "来自 EPUB 的多选导入",
            "targetLanguage": "zh-TW",
            "projectSetID": "local-project-set",
        },
    )
    assert res.status_code == 200, res.text
    got = res.json()
    assert got["chapters"] == 2 and got["pages"] == 4
    pid = got["projectID"]
    project = api.get(f"/projects/{pid}").json()
    assert project["name"] == "多选项目"
    assert project["intro"] == "来自 EPUB 的多选导入"
    assert project["target_languages"] == ["zh-TW"]
    assert project["source_language"]["code"] == "ja"
    files = api.get(f"/projects/{pid}/files", params={"limit": 100}).json()
    assert [f["name"] for f in files] == ["0001.png", "0002.png", "0003.png", "0004.png"]
    chapters = _assert_uploaded_chapters(
        api, pid, expected=[("封面", 0, 2), ("第二话", 2, 2)], files=files
    )
    assert [c["id"] for c in chapters] == sorted(c["id"] for c in chapters)  # ULID 升序 = seq 序

    # ---- 全选（projectSetId 别名；缺省 name）----
    body2 = inspect_ok(api, small_book["data"])
    res2 = import_ebook(
        api,
        body2["token"],
        {"chapterIndexes": [0, 1, 2], "targetLanguage": "en", "projectSetId": "local-project-set"},
    )
    assert res2.status_code == 200, res2.text
    got2 = res2.json()
    assert got2["chapters"] == 3 and got2["pages"] == 6
    pid2 = got2["projectID"]
    p2 = api.get(f"/projects/{pid2}").json()
    assert p2["name"] == "六页测试书" and p2["target_languages"] == ["en"]
    files2 = api.get(f"/projects/{pid2}/files", params={"limit": 100}).json()
    assert [f["name"] for f in files2] == [f"{i:04d}.png" for i in range(1, 7)]
    _assert_uploaded_chapters(
        api, pid2, expected=[("封面", 0, 2), ("第一话", 2, 2), ("第二话", 4, 2)], files=files2
    )
    prog = api.get(f"/projects/{pid2}/chapters/progress").json()
    assert [p["start_page_index"] for p in prog["data"]] == [0, 2, 4]
    assert [p["page_states"] for p in prog["data"]] == [[0, 0], [0, 0], [0, 0]]

    # 项目列表可见三个项目（按 updated_at 倒序）
    listed = api.get("/user/projects").json()
    assert {p["id"] for p in listed} == {pid, pid2}
    assert listed[0]["id"] == pid2


# ---------------------------------------------------------------------------
# 3. 语言：metadata → source_language；targetLanguage 缺省走项目集 → 客户端默认（round9）；name 截断
# ---------------------------------------------------------------------------
def test_import_language_source_target_and_name(api: Api):
    images = [make_png(48, 36, (i * 30, 80, 90)) for i in range(4)]
    long_title = "A Very Long English Title That Must Be Truncated For The Project Name " * 2
    data = build_epub(images, [(0, "One"), (2, "Two")], title=long_title, author="A", language="en")

    # 项目集默认目标语言 = en（task-166 设置）→ inspect.defaultTargetLanguages 跟随
    put = api.put(
        "/teams/local-team/project-sets/local-project-set/settings",
        json={"default_target_languages": ["en"]},
    )
    assert put.status_code == 200, put.text

    body = inspect_ok(api, data)
    assert body["defaultTargetLanguages"] == ["en"]
    # 缺省 target = en；书 metadata=en 与 target 冲突 → source 回退 ja
    res = import_ebook(api, body["token"], {"chapterIndexes": [0]})
    assert res.status_code == 200, res.text
    p1 = api.get(f"/projects/{res.json()['projectID']}").json()
    assert p1["target_languages"] == ["en"]
    assert p1["source_language"]["code"] == "ja"
    assert p1["name"] == long_title[:40].strip()
    assert len(p1["name"]) == 40

    # 显式 targetLanguage=zh-CN → source 取 metadata 的 en；显式 name 去空白；intro 透传
    body2 = inspect_ok(api, data)
    res2 = import_ebook(
        api,
        body2["token"],
        {
            "chapterIndexes": [1],
            "targetLanguage": "zh-CN",
            "name": "  自定义项目名  ",
            "intro": "人工简介",
        },
    )
    assert res2.status_code == 200, res2.text
    p2 = api.get(f"/projects/{res2.json()['projectID']}").json()
    assert p2["name"] == "自定义项目名"
    assert p2["intro"] == "人工简介"
    assert p2["target_languages"] == ["zh-CN"]
    assert p2["source_language"]["code"] == "en"

    # targetLanguage=ja（与书 metadata=ja 的关系：这里书是 en，不冲突）→ source=en 保持
    # 非法 targetLanguage → 422 LANGUAGE_INVALID，token 保留可重试
    body3 = inspect_ok(api, data)
    bad = import_ebook(api, body3["token"], {"chapterIndexes": [0], "targetLanguage": "xx-YY"})
    assert bad.status_code == 422 and bad.json()["code"] == "LANGUAGE_INVALID"
    assert (Path(api.app.state.settings.data_dir) / "ebooks_tmp" / body3["token"]).exists()
    retry = import_ebook(api, body3["token"], {"chapterIndexes": [0], "targetLanguage": "ja"})
    assert retry.status_code == 200, retry.text
    p3 = api.get(f"/projects/{retry.json()['projectID']}").json()
    assert p3["target_languages"] == ["ja"] and p3["source_language"]["code"] == "en"


def test_import_defaults_when_target_omitted(api: Api):
    """缺省 targetLanguage = 项目集默认语言链（全部，与 web `languages_for_project` 同口径）。"""
    data = build_epub([make_png() for _ in range(3)], [(0, "一"), (2, "二")], title="多目标", language="en")
    put = api.put(
        "/teams/local-team/project-sets/local-project-set/settings",
        json={"default_target_languages": ["en", "zh-CN"]},
    )
    assert put.status_code == 200, put.text
    body = inspect_ok(api, data)
    assert body["defaultTargetLanguages"] == ["en", "zh-CN"]
    res = import_ebook(api, body["token"], {"chapterIndexes": [0, 1]})
    assert res.status_code == 200, res.text
    project = api.get(f"/projects/{res.json()['projectID']}").json()
    assert project["target_languages"] == ["en", "zh-CN"]
    # 书 metadata=en 与目标冲突 → 回退 ja（不冲突）
    assert project["source_language"]["code"] == "ja"

    # 显式 targetLanguage 时只建该目标语言
    body2 = inspect_ok(api, data)
    res2 = import_ebook(api, body2["token"], {"chapterIndexes": [0], "targetLanguage": "ko"})
    assert res2.status_code == 200, res2.text
    p2 = api.get(f"/projects/{res2.json()['projectID']}").json()
    assert p2["target_languages"] == ["ko"]
    assert p2["source_language"]["code"] == "en"


def test_import_source_language_conflict_falls_back(api: Api):
    images = [make_png() for _ in range(2)]
    data = build_epub(images, [(0, "唯一章")], title="日语书", language="ja")
    body = inspect_ok(api, data)
    res = import_ebook(api, body["token"], {"chapterIndexes": [0], "targetLanguage": "ja"})
    assert res.status_code == 200, res.text
    p = api.get(f"/projects/{res.json()['projectID']}").json()
    assert p["target_languages"] == ["ja"]
    assert p["source_language"]["code"] != "ja"  # 冲突 → 回退（zh-CN）


def test_inspect_defaults_follow_client_translation_defaults(api: Api):
    """round9：inspect.defaultTargetLanguages / 缺省目标语言 / 缺省原文跟随客户端默认设置。"""
    data = build_epub([make_png() for _ in range(2)], [(0, "一")], title="客户端默认", language="en")
    put = api.put(
        "/client/translation-defaults",
        json={"source_language": "ko", "target_languages": ["zh-HK", "en"]},
    )
    assert put.status_code == 200, put.text

    body = inspect_ok(api, data)
    assert body["defaultTargetLanguages"] == ["zh-HK", "en"]
    res = import_ebook(api, body["token"], {"chapterIndexes": [0]})
    assert res.status_code == 200, res.text
    project = api.get(f"/projects/{res.json()['projectID']}").json()
    assert project["target_languages"] == ["zh-HK", "en"]
    # 书 metadata=en 与目标 en 冲突 → 原文回退到客户端默认原文 ko（不再是写死的 ja）
    assert project["source_language"]["code"] == "ko"


# ---------------------------------------------------------------------------
# 4. 本地限额：页数 / 体积（同本地图片上传口径；超限不落库，token 保留）
# ---------------------------------------------------------------------------
def test_import_limits_pages_and_size(api: Api):
    noise = [make_noise_png() for _ in range(6)]
    data = build_epub(noise, [(0, "一"), (2, "二"), (4, "三")], title="大书")
    expected_kb = sum((len(img) + 1023) // 1024 for img in noise)

    # 调小本地限额：2 页 / 1 MB（task-92 设置；PUT /limits 立即生效）
    put = api.put("/limits", json={"max_pages_per_project": 2, "max_project_size_mb": 1})
    assert put.status_code == 200, put.text

    body = inspect_ok(api, data)
    assert body["limits"]["maxPagesPerProject"] == 2
    assert body["limits"]["maxProjectSizeMb"] == "1 MB"
    assert body["limits"]["maxProjectSizeKb"] == 1024
    token = body["token"]

    # ① 页数超限：6 页 > 2 → 422 LOCAL_LIMIT_PAGES（结构化数字 + 中文 message）
    res = import_ebook(api, token, {"chapterIndexes": [0, 1, 2]})
    assert res.status_code == 422, res.text
    err = res.json()
    assert err["code"] == "LOCAL_LIMIT_PAGES"
    assert err["error"] == "LOCAL_LIMIT_PAGES"
    assert err["limit"] == 2 and err["current"] == 0 and err["adding"] == 6
    assert err["expected"] == 6 and err["exceeded"] == 4 and err["unit"] == "page"
    assert "所选章节共 6 页" in err["message"] and "上限 2 页" in err["message"]
    assert api.get("/user/projects").json() == []  # 不建项目
    assert (Path(api.app.state.settings.data_dir) / "ebooks_tmp" / token).exists()  # token 可重试

    # ② 页数通过（本章 2 页），但 2 页噪声图 ~530KB < 1MB → 成功
    ok = import_ebook(api, token, {"chapterIndexes": [0]})
    assert ok.status_code == 200, ok.text
    assert ok.json()["pages"] == 2

    # ③ 体积超限：页数上限放宽到 100，仍 1MB；全选 ~1.6MB → LOCAL_LIMIT_SIZE
    api.put("/limits", json={"max_pages_per_project": 100})
    body2 = inspect_ok(api, data)
    assert body2["limits"]["maxPagesPerProject"] == 100
    res2 = import_ebook(api, body2["token"], {"chapterIndexes": [0, 1, 2]})
    assert res2.status_code == 422, res2.text
    err2 = res2.json()
    assert err2["code"] == "LOCAL_LIMIT_SIZE" and err2["error"] == "LOCAL_LIMIT_SIZE"
    assert err2["limit"] == 1024 and err2["current"] == 0
    assert err2["adding"] == expected_kb and err2["expected"] == expected_kb
    assert err2["exceeded"] == expected_kb - 1024 and err2["unit"] == "kb"
    assert "超过本地单项目体积上限 1 MB（1024 KB）" in err2["message"]
    assert len(api.get("/user/projects").json()) == 1  # 只有 ② 建的那个
    assert (Path(api.app.state.settings.data_dir) / "ebooks_tmp" / body2["token"]).exists()

    # ④ 2 页通过体积限制 → 成功；全部 6 页仍超体积
    ok2 = import_ebook(api, body2["token"], {"chapterIndexes": [0]})
    assert ok2.status_code == 200, ok2.text
    assert ok2.json()["pages"] == 2
    assert len(api.get("/user/projects").json()) == 2


# ---------------------------------------------------------------------------
# 5. 导入中途失败 → 回滚（project/file/chapter/image_object 全清），token 可重试
# ---------------------------------------------------------------------------
def test_import_rollback_on_midway_failure(api: Api, small_book, monkeypatch):
    body = inspect_ok(api, small_book["data"])
    token = body["token"]
    db = api.app.state.db
    storage = api.app.state.storage
    original = ebook_import.import_image
    calls = {"n": 0}

    def flaky_import_image(db_, storage_, pid, filename, data):
        calls["n"] += 1
        if calls["n"] == 3:
            return ImportOutcome(
                status="rejected", name=filename, reason="DECODE_FAILED", detail="模拟第 3 页解码失败"
            )
        return original(db_, storage_, pid, filename, data)

    monkeypatch.setattr(ebook_import, "import_image", flaky_import_image)
    res = import_ebook(api, token, {"chapterIndexes": [0, 1, 2]})
    assert res.status_code == 500, res.text
    err = res.json()
    assert err["code"] == "EBOOK_IMPORT_FAILED"
    assert "第 3 页" in err["message"] and "模拟第 3 页解码失败" in err["message"]

    # 回滚：无 project / file / chapter / image_object；storage 无孤儿 blob
    assert db.count("project") == 0
    assert db.count("file") == 0
    assert db.count("chapter") == 0
    assert db.count("image_object") == 0
    assert [p for p in storage.storage_dir.rglob("*") if p.is_file()] == []
    assert api.get("/user/projects").json() == []
    # 失败不删 token → 可重试
    assert (Path(api.app.state.settings.data_dir) / "ebooks_tmp" / token).exists()

    monkeypatch.setattr(ebook_import, "import_image", original)
    retry = import_ebook(api, token, {"chapterIndexes": [0, 1, 2]})
    assert retry.status_code == 200, retry.text
    assert retry.json()["chapters"] == 3 and retry.json()["pages"] == 6
    assert db.count("project") == 1 and db.count("file") == 6 and db.count("chapter") == 3
    assert db.count("image_object") == 6  # 6 页颜色各不相同 → 6 个内容 sha
    assert all(row["ref_count"] == 1 for row in db.query_all("SELECT ref_count FROM image_object"))


# ---------------------------------------------------------------------------
# 6. PDF：outline → 章节；无 outline → 正文；分页导入
# ---------------------------------------------------------------------------
def test_pdf_inspect_and_import(api: Api):
    pdf = build_pdf(
        6,
        [(1, "第一章", 1), (1, "第二章", 3), (1, "第三章", 5)],
        title="PDF 测试书",
        author="PDF 作者",
    )
    res = inspect_upload(api, pdf, "book.pdf", "application/pdf")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["kind"] == "pdf" and body["filename"] == "book.pdf"
    assert body["title"] == "PDF 测试书" and body["author"] == "PDF 作者"
    assert body["pageCount"] == 6 and body["sourceBytes"] == len(pdf)
    chapters = body["chapters"]
    assert [c["title"] for c in chapters] == ["第一章", "第二章", "第三章"]
    assert [(c["startPage"], c["endPage"], c["pageCount"]) for c in chapters] == [
        (0, 1, 2),
        (2, 3, 2),
        (4, 5, 2),
    ]
    assert all(c["bytes"] > 0 for c in chapters)
    assert sum(c["bytes"] for c in chapters) == body["totalBytes"]
    assert body["language"] == ""  # PDF metadata 无语言 → 缺省 source ja

    got = import_ebook(api, body["token"], {"chapterIndexes": [1]}).json()
    assert got["chapters"] == 1 and got["pages"] == 2
    pid = got["projectID"]
    project = api.get(f"/projects/{pid}").json()
    assert project["name"] == "PDF 测试书"
    assert project["source_language"]["code"] == "ja"
    files = api.get(f"/projects/{pid}/files", params={"limit": 100}).json()
    assert [f["name"] for f in files] == ["0001.jpg", "0002.jpg"]
    _assert_uploaded_chapters(api, pid, expected=[("第二章", 0, 2)], files=files)
    # 渲染页是 JPEG，长边 ≤ 1600，PDF 2 页 → 文件入库
    db = api.app.state.db
    rows = db.query_all("SELECT * FROM file WHERE pid = ? ORDER BY page_rank", (pid,))
    assert len(rows) == 2
    for row in rows:
        assert row["content_type"] == "image/jpeg" and row["file_size_kb"] > 0
        assert max(row["width"], row["height"]) <= 1600
        with Image.open(io.BytesIO((api.app.state.storage.storage_dir / f"{row['sha256'][:2]}" / f"{row['sha256']}.jpg").read_bytes())) as im:
            assert im.format == "JPEG"

    # 无 outline → 单章「正文」
    pdf2 = build_pdf(3, None, title="无目录 PDF", author="")
    body2 = inspect_ok(api, pdf2, "plain.pdf")
    assert len(body2["chapters"]) == 1
    ch2 = body2["chapters"][0]
    assert {key: ch2[key] for key in ("index", "title", "startPage", "endPage", "pageCount", "bytes")} == {
        "index": 0,
        "title": "正文",
        "startPage": 0,
        "endPage": 2,
        "pageCount": 3,
        "bytes": body2["totalBytes"],
    }
    assert isinstance(ch2["sizeKb"], int) and ch2["sizeKb"] >= ch2["pageCount"]

    # 首锚点 > 0 → 前面页并入首章（startPage=0）；metadata 空 → 书名回落文件名
    pdf3 = build_pdf(5, [(1, "后半", 4)], title="", author="")
    body3 = inspect_ok(api, pdf3, "named.pdf")
    assert len(body3["chapters"]) == 1
    ch3 = body3["chapters"][0]
    assert {key: ch3[key] for key in ("index", "title", "startPage", "endPage", "pageCount", "bytes")} == {
        "index": 0,
        "title": "后半",
        "startPage": 0,
        "endPage": 4,
        "pageCount": 5,
        "bytes": body3["totalBytes"],
    }
    assert isinstance(ch3["sizeKb"], int) and ch3["sizeKb"] >= ch3["pageCount"]
    assert body3["title"] == "named"  # 文件名 stem


# ---------------------------------------------------------------------------
# 7. 章节进度四态（0 无标注 / 1 未翻译 / 2 已翻译 / 3 已校对）+ 目标语言维度
# ---------------------------------------------------------------------------
def test_chapter_progress_four_states(api: Api, small_book):
    body = inspect_ok(api, small_book["data"])
    got = import_ebook(api, body["token"], {"chapterIndexes": [0, 1, 2]}).json()
    pid = got["projectID"]
    files = api.get(f"/projects/{pid}/files", params={"limit": 100}).json()
    assert len(files) == 6

    # 第 0 页：无标注（0）
    # 第 1 页：2 条原文、无译文 → 1（未翻译）
    s1a = create_source(api, files[1]["id"])
    create_source(api, files[1]["id"])
    assert s1a["id"].startswith("s_")
    # 第 2 页：原文 + 译文（未选定）→ 2（已翻译）
    s2 = create_source(api, files[2]["id"])
    create_translation(api, s2["id"], "第二页译文")
    # 第 3 页：原文 + 译文 + 选定 → 3（已校对）
    s3 = create_source(api, files[3]["id"])
    t3 = create_translation(api, s3["id"], "第三页译文")
    set_selected(api, t3["id"], True)
    # 第 4 页：原文 + 译文 + 校对内容 + 选定 → 3（已校对）
    s4 = create_source(api, files[4]["id"])
    t4 = create_translation(api, s4["id"], "第四页译文")
    api.put(f"/translations/{t4['id']}", json={"proofread_content": "第四页校对稿", "selected": True})
    # 第 5 页：无标注（0）

    def progress(target: str | None = None) -> dict[str, Any]:
        params = {"target_id": target} if target else None
        res = api.get(f"/projects/{pid}/chapters/progress", params=params)
        assert res.status_code == 200, res.text
        return res.json()

    pbody = progress()
    assert pbody["target_id"] == "zh-CN"
    data = pbody["data"]
    assert [c["display_name"] for c in data] == ["封面", "第一话", "第二话"]
    ch0, ch1, ch2 = data
    assert ch0["page_states"] == [0, 1]
    assert (ch0["page_count"], ch0["pages_marked"], ch0["pages_translated"], ch0["pages_checked"]) == (2, 1, 0, 0)
    assert (ch0["pages_untranslated"], ch0["pages_unmarked"]) == (1, 1)
    assert (ch0["entries_total"], ch0["entries_translated"], ch0["entries_checked"]) == (2, 0, 0)
    assert ch0["has_content"] is True

    assert ch1["page_states"] == [2, 3]
    assert (ch1["page_count"], ch1["pages_marked"], ch1["pages_translated"], ch1["pages_checked"]) == (2, 2, 2, 1)
    assert (ch1["pages_untranslated"], ch1["pages_unmarked"]) == (0, 0)
    assert (ch1["entries_total"], ch1["entries_translated"], ch1["entries_checked"]) == (2, 2, 1)

    assert ch2["page_states"] == [3, 0]
    assert (ch2["page_count"], ch2["pages_marked"], ch2["pages_translated"], ch2["pages_checked"]) == (2, 1, 1, 1)
    assert (ch2["pages_untranslated"], ch2["pages_unmarked"]) == (0, 1)
    assert (ch2["entries_total"], ch2["entries_translated"], ch2["entries_checked"]) == (1, 1, 1)

    # 传本地目标 id（t_…）也可；target_id 原样回显；数据一致
    targets = api.get(f"/projects/{pid}/targets").json()
    tid = targets[0]["id"]
    assert is_local_id(tid, "t")
    assert progress(tid) == {"data": data, "target_id": tid}

    # 加目标语言 en → 有原文的页变回「未翻译（1）」；无原文页仍 0
    add = api.post(f"/projects/{pid}/targets", json={"language": "en"})
    assert add.status_code == 200, add.text
    en = progress("en")
    assert en["target_id"] == "en"
    assert [c["page_states"] for c in en["data"]] == [[0, 1], [1, 1], [1, 0]]
    assert all(c["pages_translated"] == 0 and c["pages_checked"] == 0 for c in en["data"])
    assert all(c["entries_translated"] == 0 for c in en["data"])
    assert [c["pages_marked"] for c in en["data"]] == [1, 2, 1]


# ---------------------------------------------------------------------------
# 8. 错误 / 校验 / 清理
# ---------------------------------------------------------------------------
def test_inspect_errors(api: Api, monkeypatch):
    good = build_epub([make_png() for _ in range(3)], [(0, "一"), (2, "二")], title="错误测试")

    # 缺 multipart file 字段
    r = api.post(f"/teams/{TEAM}/ebooks/inspect", data={"x": "1"})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_FILE_REQUIRED"

    # 不支持的扩展名（task-263：.txt 已支持 Labelplus 导入；用 .mobi 验不支持类型）
    r = api.post(f"/teams/{TEAM}/ebooks/inspect", files={"file": ("book.mobi", b"hello", "application/octet-stream")})
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_TYPE_UNSUPPORTED"
    # .txt 已支持：内容不是 Labelplus → 解析失败（而不是类型不支持）
    r = api.post(f"/teams/{TEAM}/ebooks/inspect", files={"file": ("book.txt", b"hello", "text/plain")})
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"

    # 空文件
    r = inspect_upload(api, b"")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_FILE_EMPTY"

    # 普通 zip 改名 .epub（无 container/opf）
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.txt", "x")
    r = inspect_upload(api, buf.getvalue())
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"
    assert "EPUB" in r.json()["message"]
    # 不是 zip 的 .epub
    r = inspect_upload(api, b"not a zip at all")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"
    # 不是 PDF 的 .pdf
    r = inspect_upload(api, b"\x00\x01not-a-pdf", "book.pdf", "application/pdf")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"
    assert "PDF" in r.json()["message"]
    # 损坏的 PDF
    r = inspect_upload(api, b"%PDF-1.4\nbroken", "book.pdf", "application/pdf")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"
    # 非 local-team
    r = api.post(f"/teams/other-team/ebooks/inspect", files={"file": ("book.epub", good, "application/epub+zip")})
    assert r.status_code == 404 and r.json()["code"] == "TEAM_NOT_FOUND"
    assert api.delete("/teams/other-team/ebooks/" + "0" * 32).status_code == 404

    # 单文件上传上限（monkeypatch 成 1KB）→ 413 EBOOK_TOO_LARGE；不留下暂存
    monkeypatch.setattr(ebook_import, "MAX_EBOOK_UPLOAD_BYTES", 1000)
    big_enough = build_epub([make_noise_png(120, 120) for _ in range(4)], [(0, "一")], title="上限测试")
    assert len(big_enough) > 1000
    r = inspect_upload(api, big_enough)
    assert r.status_code == 413 and r.json()["code"] == "EBOOK_TOO_LARGE"
    tmp_root = Path(api.app.state.settings.data_dir) / "ebooks_tmp"
    assert not tmp_root.exists() or list(tmp_root.iterdir()) == []
    monkeypatch.undo()

    # 正常 inspect 成功（确认上面的失败没有污染）
    body = inspect_ok(api, good)
    assert body["chapters"][0]["title"] == "一"


def test_import_errors_validation_and_delete(api: Api, app):
    good = build_epub([make_png() for _ in range(3)], [(0, "一"), (2, "二")], title="错误测试")
    body = inspect_ok(api, good)
    token = body["token"]
    tmp_root = Path(app.state.settings.data_dir) / "ebooks_tmp"

    def imp(payload: dict[str, Any], tok: str = token) -> httpx.Response:
        return import_ebook(api, tok, payload)

    # 章节选择校验（token 保留）
    r = imp({"chapterIndexes": []})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_CHAPTERS_REQUIRED"
    r = imp({"chapterIndexes": [9]})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_CHAPTER_INVALID"
    assert r.json()["chapterIndex"] == 9 and r.json()["chapterCount"] == 2
    r = imp({"chapterIndexes": [-1]})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_CHAPTER_INVALID"
    r = imp({"chapterIndexes": [0, 99]})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_CHAPTER_INVALID"

    # projectSetID / targetLanguage
    r = imp({"chapterIndexes": [0], "projectSetID": "another-project-set"})
    assert r.status_code == 404 and r.json()["code"] == "PROJECT_SET_NOT_FOUND"
    r = imp({"chapterIndexes": [0], "targetLanguage": "xx-YY"})
    assert r.status_code == 422 and r.json()["code"] == "LANGUAGE_INVALID"
    assert "字段" not in r.json()

    # 名称 / 简介长度（与 ebook-web、UI 的 40 / 150 口径一致）
    r = imp({"chapterIndexes": [0], "name": "长" * 41})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_NAME_INVALID"
    assert "40" in r.json()["message"] and r.json()["field"] == "name"
    r = imp({"chapterIndexes": [0], "intro": "长" * 151})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_INTRO_INVALID"
    assert "150" in r.json()["message"] and r.json()["field"] == "intro"
    assert api.get("/user/projects").json() == []
    # token 仍在（失败不清 token），可继续
    assert (tmp_root / token).exists()
    assert api.get("/user/projects").json() == []

    # 非法 / 未知 token
    r = imp({"chapterIndexes": [0]}, "0" * 32)
    assert r.status_code == 404 and r.json()["code"] == "EBOOK_NOT_FOUND"
    r = imp({"chapterIndexes": [0]}, "not-a-token")
    assert r.status_code == 404 and r.json()["code"] == "EBOOK_NOT_FOUND"
    r = imp({"chapterIndexes": [0]}, "A" * 32)
    assert r.status_code == 404 and r.json()["code"] == "EBOOK_NOT_FOUND"

    # DELETE 幂等（未知 / 畸形 token → 200 removed=false）
    d = api.delete(f"/teams/{TEAM}/ebooks/{'0' * 32}")
    assert d.status_code == 200 and d.json() == {"message": "已清理", "removed": False}
    d = api.delete(f"/teams/{TEAM}/ebooks/not-a-token")
    assert d.status_code == 200 and d.json() == {"message": "已清理", "removed": False}

    # delete → token 清理 → import 404；再 DELETE 幂等 false
    d = api.delete(f"/teams/{TEAM}/ebooks/{token}")
    assert d.status_code == 200 and d.json() == {"message": "已清理", "removed": True}
    assert not (tmp_root / token).exists()
    r = imp({"chapterIndexes": [0]})
    assert r.status_code == 404 and r.json()["code"] == "EBOOK_NOT_FOUND"
    d = api.delete(f"/teams/{TEAM}/ebooks/{token}")
    assert d.status_code == 200 and d.json()["removed"] is False

    # 过期 token（TTL 2h）→ 410 EBOOK_EXPIRED，目录被清理
    body2 = inspect_ok(api, good)
    token2 = body2["token"]
    meta_path = tmp_root / token2 / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["expiresAt"] - meta["createdAt"] == ebook_import.EBOOK_TOKEN_TTL_MS
    meta["expiresAt"] = 1
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    r = imp({"chapterIndexes": [0]}, token2)
    assert r.status_code == 410 and r.json()["code"] == "EBOOK_EXPIRED"
    assert not (tmp_root / token2).exists()
    assert api.get("/user/projects").json() == []


# ---------------------------------------------------------------------------
# 9. 旧库迁移：v3（无 chapter 表）→ 自动补表；旧数据保留；user_version 仍 3
# ---------------------------------------------------------------------------
def test_old_v3_database_gets_chapter_table_without_data_loss(api: Api, app, tmp_path: Path):
    project = api.post(
        "/user/projects",
        json={"name": "旧库项目", "source_language": "ja", "target_languages": ["zh-CN"]},
    ).json()
    pid = project["id"]
    upload = api.post(
        f"/projects/{pid}/files", files={"file": ("old01.png", make_png(), "image/png")}
    )
    assert upload.status_code == 200, upload.text
    fid = upload.json()["id"]

    db_path = app.state.settings.db_path
    data_dir = app.state.settings.data_dir
    app.state.db.close()  # 关闭当前连接，模拟「老版本客户端写下的 v3 库」

    # 造「旧 v3 库」：没有 chapter 表，user_version=3（v3 时代 add-only 约定）
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DROP TABLE chapter")
        conn.execute("PRAGMA user_version=3")
        conn.commit()
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='chapter'"
        ).fetchone()[0] == 0
    finally:
        conn.close()

    migrated = Database(db_path)
    try:
        assert migrated.schema_version == 3, "add-only 新表不 bump user_version（沿用约定）"
        assert migrated.query_one("SELECT name FROM sqlite_master WHERE type='table' AND name='chapter'") is not None
        columns = {row["name"] for row in migrated.query_all("PRAGMA table_info(chapter)")}
        assert {
            "chapter_id",
            "project_id",
            "type",
            "seq",
            "custom_name",
            "start_file_id",
            "thumbnail",
            "create_time",
            "edit_time",
            "dirty",
        } <= columns
        # 旧数据完好
        assert migrated.count("project") == 1 and migrated.count("file") == 1
        assert migrated.query_one("SELECT name FROM project WHERE pid = ?", (pid,))["name"] == "旧库项目"
        assert migrated.query_one("SELECT fid, name FROM file WHERE fid = ?", (fid,))["name"] == "old01.png"
        # 唯一索引：一个锚点图只能属于一个章节
        ts = 1
        migrated.conn.execute(
            "INSERT INTO chapter(chapter_id, project_id, type, seq, custom_name, start_file_id, thumbnail, "
            "create_time, edit_time, dirty) VALUES ('c_test', ?, 0, 1, '旧库新章', ?, '', ?, ?, 1)",
            (pid, fid, ts, ts),
        )
        with pytest.raises(sqlite3.IntegrityError):
            migrated.conn.execute(
                "INSERT INTO chapter(chapter_id, project_id, type, seq, custom_name, start_file_id, thumbnail, "
                "create_time, edit_time, dirty) VALUES ('c_test2', ?, 0, 2, '重复锚点', ?, '', ?, ?, 1)",
                (pid, fid, ts, ts),
            )
        migrated.conn.execute("DELETE FROM chapter WHERE chapter_id = 'c_test'")
        migrated.conn.commit()
    finally:
        migrated.close()

    # 用新 app 再打开同一个库：旧项目/文件仍在，chapters 可读（此时为空），表已补
    app2 = create_app(data_dir=data_dir)
    try:
        api2 = Api(app2)
        listed = api2.get("/user/projects").json()
        assert [p["id"] for p in listed] == [pid]
        assert api2.get(f"/projects/{pid}/chapters").json() == {"data": []}
        files = api2.get(f"/projects/{pid}/files").json()
        assert [f["id"] for f in files] == [fid]
        row = app2.state.db.query_one(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='chapter'"
        )
        assert row is not None
    finally:
        app2.state.db.close()
    # api/app fixture teardown 会再次 close 旧 app 的 db（已 close，幂等）


# ---------------------------------------------------------------------------
# 10. 真实 EPUB 素材（存在时）：175 页 / 18 TOC 章 / 97MB；选章导入 → 项目 + 文件 + 章节
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not REAL_EPUB.is_file(), reason="真实 EPUB 素材不存在")
def test_real_epub_inspect_and_import(api: Api):
    assert REAL_EPUB.stat().st_size > 90 * 1024 * 1024
    with REAL_EPUB.open("rb") as fh:
        res = api.post(
            f"/teams/{TEAM}/ebooks/inspect",
            files={"file": (REAL_EPUB.name, fh, "application/epub+zip")},
        )
    assert res.status_code == 200, res.text[:500]
    body = res.json()
    assert body["kind"] == "epub"
    assert body["filename"] == REAL_EPUB.name
    assert "お兄ちゃんはおしまい" in body["title"]
    assert body["author"] == "ねことうふ"
    assert body["language"] == "ja"
    assert body["pageCount"] == 175
    assert body["sourceBytes"] == REAL_EPUB.stat().st_size
    chapters = body["chapters"]
    assert len(chapters) == 18
    assert chapters[0]["title"] == "表紙" and chapters[0]["startPage"] == 0
    assert chapters[2]["title"] == "第71話　まひろと自撮りブーム"
    assert chapters[-1]["title"] == "奥付" and chapters[-1]["endPage"] == 174
    assert sum(c["pageCount"] for c in chapters) == 175
    assert sum(c["bytes"] for c in chapters) == body["totalBytes"]
    # 本地 limits 默认 1000 页 / 2048 MB（不是网页站 250 页 / 200MB）
    assert body["limits"]["maxPagesPerProject"] == 1000
    assert body["limits"]["maxProjectSizeMb"] == "2048 MB"

    before = len(api.get("/user/projects").json())
    token = body["token"]
    selected = [0, 2, 17]
    expected_pages = sum(chapters[i]["pageCount"] for i in selected)  # 3 + 13 + 1 = 17
    assert expected_pages == 17
    r = import_ebook(api, token, {"chapterIndexes": selected})
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["chapters"] == 3 and got["pages"] == expected_pages
    pid = got["projectID"]
    assert len(api.get("/user/projects").json()) == before + 1

    project = api.get(f"/projects/{pid}").json()
    assert project["name"] == body["title"][:40]
    assert project["source_language"]["code"] == "ja" and project["target_languages"] == ["zh-CN", "zh-TW"]

    files = api.get(f"/projects/{pid}/files", params={"limit": 100}).json()
    assert len(files) == 17
    assert [f["name"] for f in files] == [f"{i:04d}.jpg" for i in range(1, 18)]
    expected = [
        (chapters[0]["title"], 0, chapters[0]["pageCount"]),
        (chapters[2]["title"], chapters[0]["pageCount"], chapters[2]["pageCount"]),
        (chapters[17]["title"], chapters[0]["pageCount"] + chapters[2]["pageCount"], chapters[17]["pageCount"]),
    ]
    assert expected == [("表紙", 0, 3), ("第71話　まひろと自撮りブーム", 3, 13), ("奥付", 16, 1)]
    api_chapters = _assert_uploaded_chapters(api, pid, expected=expected, files=files)
    # 起始文件 = 该章第一页的导入文件
    assert api_chapters[0]["start_file"]["id"] == files[0]["id"]
    assert api_chapters[1]["start_file"]["id"] == files[3]["id"]
    assert api_chapters[2]["start_file"]["id"] == files[16]["id"]

    # progress 可正常读取（真实章 3 条；无标注全 0）
    prog = api.get(f"/projects/{pid}/chapters/progress").json()
    assert [p["page_count"] for p in prog["data"]] == [3, 13, 1]
    assert all(set(p["page_states"]) == {0} for p in prog["data"])

    # 真图可打开（第一页 = 表紙）
    db = api.app.state.db
    first = db.query_one("SELECT * FROM file WHERE fid = ?", (files[0]["id"],))
    blob = (
        api.app.state.storage.storage_dir
        / first["sha256"][:2]
        / f"{first['sha256']}.{first['content_type'].split('/')[-1].replace('jpeg', 'jpg')}"
    )
    assert blob.is_file()
    with Image.open(blob) as im:
        assert im.width > 500 and im.height > 500

    # token 已清理（导入成功即删）
    assert not (Path(api.app.state.settings.data_dir) / "ebooks_tmp" / token).exists()
