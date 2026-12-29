"""ZIP 压缩包 / Labelplus TXT 的「新建项目」导入（task-263）测试。

覆盖：
* 独立 Labelplus TXT：译文-first 占位 / 原文 TXT（source.content + 之后 EPUB 合并图片）；
  单目标语言限制（多目标 → 422 `LABELPLUS_MULTI_TARGET`）；
* ZIP：MoeFlow「图片 + 多语言译文」合并包（`images/` + `translations/<code>.txt` +
  `.fonts.txt` + `原文.txt` + `project.json`）→ 多语言译文 / 原文 / 页图 / 章节；
  * 目标语言只选其中一种 → 只导该语言译文；
  * `images/<章>/` 子目录 → 按章导入；
  * 纯文本包（无图）→ 占位页；
  * 仅图片包 → 无批注；
  * 未标语言的 Labelplus 译文（generic）→ 只允许单目标语言；
* 编码：GB18030 / UTF-16 / UTF-8 BOM 不乱码；
* 源语言显式传参（`sourceLanguage`）：与目标相同 → 422；未知 → 422；缺省回退 metadata；
* 限额沿用（页数 / 体积）：超限 422 不落库，选中子集可成功；
* 坏文件错误：非 ZIP / 空包 / 非 Labelplus TXT；
* 仅新建项目入口（project-scope inspect 仍拒绝 ZIP / TXT）。
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from typing import Any

import httpx
import pytest

from test_local_ebook_import import (  # noqa: E402
    TEAM,
    Api,  # noqa: F401
    app,  # noqa: F401
    api,  # noqa: F401
    build_epub,
    import_ebook,
    make_noise_png,
    make_png,
)

V1 = "/local/v1"
EBOOKS = f"{V1}/teams/{TEAM}/ebooks"


# ---------------------------------------------------------------------------
# 构造器
# ---------------------------------------------------------------------------
def build_labelplus(
    pages: list[tuple[str, list[tuple[float, float, int, str]]]],
) -> str:
    """标准 Labelplus 文本（文件头 / 文件行 / 标签行 / 译文），与线上导出同格式。"""
    from moeflow_client import exporting

    out = exporting.labelplus_header()
    for name, labels in pages:
        out += f">>>>>>>>[{name}]<<<<<<<<\r\n"
        for index, (x, y, position, text) in enumerate(labels, start=1):
            out += f"----------------[{index}]----------------[{x},{y},{position}]\r\n"
            out += text + "\r\n"
    return out


def make_fonts_variant(plain: str, lang: str) -> str:
    """`*.fonts.txt`：头部 + `#MOEFLOW-FONTS 1` 块 + 标准 Labelplus 正文（与 exporting 同构）。"""
    from moeflow_client import exporting

    header = exporting.labelplus_header()
    body = plain[len(header) :] if plain.startswith(header) else plain
    block = (
        "-\r\n#MOEFLOW-FONTS 1\r\n"
        + json.dumps({"kind": "meta", "v": 1, "lang": lang}, ensure_ascii=False)
        + "\r\n"
        + json.dumps({"kind": "file", "name": "P01.png", "labels": [{"i": 1}]}, ensure_ascii=False)
        + "\r\n"
    )
    return header + block + body


def build_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buf.getvalue()


def inspect_any(
    api: Api,
    data: bytes,
    filename: str,
) -> httpx.Response:
    return api.post(f"/teams/{TEAM}/ebooks/inspect", files={"file": (filename, data, "application/octet-stream")})


def inspect_ok_any(api: Api, data: bytes, filename: str) -> dict[str, Any]:
    res = inspect_any(api, data, filename)
    assert res.status_code == 200, res.text
    return res.json()


def import_payload(api: Api, token: str, payload: dict[str, Any]) -> httpx.Response:
    return api.post(f"/teams/{TEAM}/ebooks/{token}:import", json=payload)


def page_files(api: Api, pid: str) -> list[dict[str, Any]]:
    res = api.get(f"/projects/{pid}/files", params={"limit": 100})
    assert res.status_code == 200, res.text
    return res.json()


def db_sources(db: Any, pid: str) -> list[Any]:
    return db.query_all(
        "SELECT s.slid, s.fid, s.rank, s.content, s.x, s.y, s.position_type, f.name AS file_name "
        "FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ? "
        "ORDER BY f.page_rank, s.rank",
        (pid,),
    )


def db_translations(db: Any, pid: str) -> list[Any]:
    return db.query_all(
        "SELECT t.target_language, t.content, s.rank, f.name AS file_name "
        "FROM translation t JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid "
        "WHERE f.pid = ? ORDER BY f.page_rank, s.rank, t.target_language",
        (pid,),
    )


# ---------------------------------------------------------------------------
# 1. Labelplus TXT：译文-first 占位
# ---------------------------------------------------------------------------
TXT_PAGES = [
    ("1.jpg", [(0.2, 0.3, 1, "第一行\n第二行"), (0.6, 0.7, 2, "框外译文")]),
    ("2.jpg", [(0.1, 0.1, 1, "第二页译文")]),
]


def test_txt_translation_inspect_and_import_placeholders(api: Api, app):
    text = build_labelplus(TXT_PAGES)
    body = inspect_ok_any(api, text.encode("utf-8"), "译文.txt")

    assert body["kind"] == "txt"
    assert body["pageCount"] == 2
    assert body["totalBytes"] == 0 and body["totalSizeKb"] == 0
    assert body["textRole"] == "translation"
    assert body["autoTranslation"] is True
    assert body["labelCount"] == 3 and body["sourceTextCount"] == 0
    assert body["translationLanguages"] == []
    assert body["defaultTargetLanguages"] == ["zh-CN", "zh-TW"]
    assert len(body["chapters"]) == 1
    chapter = body["chapters"][0]
    assert (chapter["title"], chapter["startPage"], chapter["endPage"], chapter["pageCount"]) == (
        "正文",
        0,
        1,
        2,
    )
    assert chapter["bytes"] == 0 and chapter["sizeKb"] == 0
    token = body["token"]

    res = import_payload(
        api,
        token,
        {
            "name": "TXT 译文占位项目",
            "chapterIndexes": [0],
            "targetLanguages": ["zh-CN"],
            "sourceLanguage": "ja",
        },
    )
    assert res.status_code == 200, res.text
    got = res.json()
    # 仅文本占位项目不建章节（同 task-203 Labelplus 占位）；之后合并电子书图片时再建章
    assert got["chapters"] == 0 and got["pages"] == 2
    pid = got["projectID"]

    project = api.get(f"/projects/{pid}").json()
    assert project["name"] == "TXT 译文占位项目"
    assert project["intro"] == ""
    assert project["source_language"]["code"] == "ja"
    assert project["target_languages"] == ["zh-CN"]

    files = page_files(api, pid)
    assert [f["name"] for f in files] == ["1.jpg", "2.jpg"]
    db = app.state.db
    rows = db.query_all("SELECT fid, name, sha256, file_size_kb, page_rank FROM file WHERE pid = ?", (pid,))
    assert all(r["sha256"] is None for r in rows)
    assert all(int(r["file_size_kb"]) == 0 for r in rows)
    assert sorted(int(r["page_rank"]) for r in rows) == [0, 1]

    # 占位页：不建 image_object / blob；upload-policy 的页数含占位、大小 0
    assert db.query_one("SELECT COUNT(*) AS n FROM image_object")["n"] == 0
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["project_image_count"] == 2
    assert policy["project_image_size_kb"] == 0

    sources = db_sources(db, pid)
    assert [s["content"] for s in sources] == ["", "", ""]
    assert [s["position_type"] for s in sources] == [1, 2, 1]
    assert sources[0]["x"] == pytest.approx(0.2) and sources[0]["y"] == pytest.approx(0.3)
    assert sources[2]["x"] == pytest.approx(0.1)
    translations = db_translations(db, pid)
    assert [(t["target_language"], t["content"]) for t in translations] == [
        ("zh-CN", "第一行\n第二行"),
        ("zh-CN", "框外译文"),
        ("zh-CN", "第二页译文"),
    ]

    # 仅文本占位项目不建章节（同 task-203 Labelplus 占位）
    assert api.get(f"/projects/{pid}/chapters").json()["data"] == []

    # 读链路（v1compat）：sources 带译文
    got_sources = api.get(f"/files/{files[0]['id']}/sources", params={"target_id": "zh-CN"}).json()
    assert [s["content"] for s in got_sources] == ["", ""]
    assert got_sources[0]["my_translation"]["content"] == "第一行\n第二行"
    assert got_sources[1]["my_translation"]["content"] == "框外译文"


def test_txt_default_title_strips_export_suffixes():
    from moeflow_client.ebook_archive import default_txt_title

    assert default_txt_title("多语言演示 · 第01话 - 原文.txt") == "多语言演示 · 第01话"
    assert default_txt_title("多语言演示 · 第01话 - 中文（简体）.txt") == "多语言演示 · 第01话"
    assert default_txt_title("译文.txt") == "译文"
    assert default_txt_title("sample-original.txt") == "sample-original"


def test_txt_source_role_then_merge_epub_keeps_source_text(api: Api, app):
    text = build_labelplus([("1.jpg", [(0.2, 0.3, 1, "原文一"), (0.6, 0.7, 2, "原文二")])])
    body = inspect_ok_any(api, text.encode("utf-8"), "演示 - 原文.txt")
    assert body["textRole"] == "source"
    assert body["autoTranslation"] is False
    assert body["sourceTextCount"] == 2 and body["labelCount"] == 2
    assert body["pageCount"] == 1 and body["totalSizeKb"] == 0

    res = import_payload(
        api,
        body["token"],
        {"name": "原文占位项目", "chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 200, res.text
    pid = res.json()["projectID"]
    db = app.state.db
    assert [s["content"] for s in db_sources(db, pid)] == ["原文一", "原文二"]
    assert db_translations(db, pid) == []
    files = page_files(api, pid)
    assert [f["name"] for f in files] == ["1.jpg"]

    # 之后在项目里导入 EPUB → 合并进占位页，原文/框位置保留
    epub = build_epub([make_png()], [(0, "封面")], title="原文书", language="ja")
    inspect_res = api.post(
        f"/projects/{pid}/ebooks/inspect",
        files={"file": ("book.epub", epub, "application/epub+zip")},
    )
    assert inspect_res.status_code == 200, inspect_res.text
    ibody = inspect_res.json()
    assert ibody["projectContext"]["translationCount"] == 1
    merge_res = api.post(
        f"/projects/{pid}/ebooks/{ibody['token']}:import",
        json={"chapterIndexes": [0], "merge": {"matchMode": "name", "unmatchedPages": "import"}},
    )
    assert merge_res.status_code == 200, merge_res.text
    assert merge_res.json()["pages"] == 1
    chapters = api.get(f"/projects/{pid}/chapters").json()["data"]
    assert len(chapters) == 1 and chapters[0]["custom_name"] == "封面"
    assert chapters[0]["start_file"]["name"] == "1.jpg"

    files_after = page_files(api, pid)
    assert len(files_after) == 1 and files_after[0]["name"] == "1.jpg"
    row = db.query_one("SELECT sha256, file_size_kb FROM file WHERE fid = ?", (files_after[0]["id"],))
    assert row["sha256"] and int(row["file_size_kb"]) > 0
    assert [s["content"] for s in db_sources(db, pid)] == ["原文一", "原文二"]
    assert db_translations(db, pid) == []


def test_txt_multi_target_rejected_then_single_ok(api: Api):
    body = inspect_ok_any(api, build_labelplus(TXT_PAGES).encode("utf-8"), "译文.txt")
    res = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN", "en"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "LABELPLUS_MULTI_TARGET"
    # 不落库、token 保留；改成单目标语言可成功
    assert api.get("/user/projects").json() == []
    retry = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["pages"] == 2


# ---------------------------------------------------------------------------
# 2. ZIP：MoeFlow 导出合并包（多语言 + 原文 + 字体版）
# ---------------------------------------------------------------------------
export_images = [make_png(48, 36, (200, 60, 60)), make_png(48, 36, (60, 120, 200))]
zip_translations = {
    "zh-CN": build_labelplus(
        [
            ("P01.png", [(0.1, 0.2, 1, "你好"), (0.5, 0.6, 2, "世界")]),
            ("P02.png", [(0.3, 0.4, 1, "第二页")]),
        ]
    ),
    "zh-TW": build_labelplus(
        [
            ("P01.png", [(0.1, 0.2, 1, "你好"), (0.5, 0.6, 2, "世界")]),
            ("P02.png", [(0.3, 0.4, 1, "第二頁")]),
        ]
    ),
}
zip_source = build_labelplus(
    [
        ("P01.png", [(0.1, 0.2, 1, "こんにちは"), (0.5, 0.6, 2, "世界")]),
        ("P02.png", [(0.3, 0.4, 1, "二ページ目")]),
    ]
)


def build_export_like_zip(*, extras: dict[str, bytes] | None = None) -> bytes:
    entries = {
        "images/P01.png": export_images[0],
        "images/P02.png": export_images[1],
        "translations/zh-CN.txt": zip_translations["zh-CN"].encode("utf-8"),
        "translations/zh-CN.fonts.txt": make_fonts_variant(zip_translations["zh-CN"], "zh-CN").encode("utf-8"),
        "translations/zh-TW.txt": zip_translations["zh-TW"].encode("utf-8"),
        "translations/zh-TW.fonts.txt": make_fonts_variant(zip_translations["zh-TW"], "zh-TW").encode("utf-8"),
        "原文.txt": zip_source.encode("utf-8"),
        "project.json": json.dumps(
            {
                "name": "ZIP 多语言项目",
                "intro": "压缩包导入",
                "source_language": "ja",
                "target_languages": ["zh-CN", "zh-TW"],
            },
            ensure_ascii=False,
        ).encode("utf-8"),
    }
    entries.update(extras or {})
    return build_zip(entries)


def test_zip_export_multilang_source_and_chapter(api: Api, app):
    body = inspect_ok_any(api, build_export_like_zip(), "ZIP 多语言项目.zip")
    assert body["kind"] == "zip"
    assert body["title"] == "ZIP 多语言项目"
    assert body["language"] == "ja"
    assert body["pageCount"] == 2
    assert body["totalBytes"] == sum(len(img) for img in export_images)
    assert body["totalSizeKb"] == sum((len(img) + 1023) // 1024 for img in export_images)
    assert body["defaultTargetLanguages"] == ["zh-CN", "zh-TW"]
    assert body["translationLanguages"] == ["zh-CN", "zh-TW"]
    assert body["textRole"] is None
    assert body["autoTranslation"] is False
    assert body["labelCount"] == 3
    assert body["sourceTextCount"] == 3
    assert "warnings" not in body
    assert len(body["chapters"]) == 1
    chapter = body["chapters"][0]
    assert (chapter["title"], chapter["startPage"], chapter["endPage"], chapter["pageCount"]) == (
        "正文",
        0,
        1,
        2,
    )
    assert chapter["bytes"] == sum(len(img) for img in export_images)

    res = import_payload(
        api,
        body["token"],
        {
            "name": "ZIP 多语言项目",
            "chapterIndexes": [0],
            "targetLanguages": ["zh-CN", "zh-TW"],
            "sourceLanguage": "ja",
        },
    )
    assert res.status_code == 200, res.text
    got = res.json()
    assert got["chapters"] == 1 and got["pages"] == 2
    pid = got["projectID"]

    project = api.get(f"/projects/{pid}").json()
    assert project["name"] == "ZIP 多语言项目"
    assert project["source_language"]["code"] == "ja"
    assert project["target_languages"] == ["zh-CN", "zh-TW"]

    files = page_files(api, pid)
    assert [f["name"] for f in files] == ["0001.png", "0002.png"]
    db = app.state.db
    rows = db.query_all("SELECT name, sha256, file_size_kb FROM file WHERE pid = ? ORDER BY page_rank", (pid,))
    assert [r["sha256"] for r in rows] == [hashlib.sha256(img).hexdigest() for img in export_images]
    assert all(int(r["file_size_kb"]) > 0 for r in rows)

    sources = db_sources(db, pid)
    assert [s["content"] for s in sources] == ["こんにちは", "世界", "二ページ目"]
    assert [s["position_type"] for s in sources] == [1, 2, 1]
    assert sources[0]["x"] == pytest.approx(0.1) and sources[0]["y"] == pytest.approx(0.2)
    assert sources[1]["x"] == pytest.approx(0.5) and sources[1]["y"] == pytest.approx(0.6)

    translations = db_translations(db, pid)
    pairs = [(t["target_language"], t["content"]) for t in translations]
    assert pairs == [
        ("zh-CN", "你好"),
        ("zh-TW", "你好"),
        ("zh-CN", "世界"),
        ("zh-TW", "世界"),
        ("zh-CN", "第二页"),
        ("zh-TW", "第二頁"),
    ]
    # 两页的框数 / 译文数
    assert sum(1 for t in translations if t["target_language"] == "zh-CN") == 3
    assert sum(1 for t in translations if t["target_language"] == "zh-TW") == 3

    # 读链路：同一 source 的 my_translation 只带当前目标语言
    got_sources = api.get(f"/files/{files[0]['id']}/sources", params={"target_id": "zh-CN"}).json()
    assert got_sources[0]["content"] == "こんにちは"
    assert got_sources[0]["my_translation"]["content"] == "你好"
    got_tw = api.get(f"/files/{files[1]['id']}/sources", params={"target_id": "zh-TW"}).json()
    assert got_tw[0]["content"] == "二ページ目"
    assert got_tw[0]["my_translation"]["content"] == "第二頁"

    chapters = api.get(f"/projects/{pid}/chapters").json()["data"]
    assert len(chapters) == 1 and chapters[0]["custom_name"] == "正文"
    assert chapters[0]["start_file"]["name"] == "0001.png"


def test_zip_target_subset_only_imports_selected_language(api: Api, app):
    body = inspect_ok_any(api, build_export_like_zip(), "book.zip")
    res = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-TW"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 200, res.text
    pid = res.json()["projectID"]
    assert api.get(f"/projects/{pid}").json()["target_languages"] == ["zh-TW"]
    db = app.state.db
    translations = db_translations(db, pid)
    assert len(translations) == 3
    assert {t["target_language"] for t in translations} == {"zh-TW"}
    assert [t["content"] for t in translations] == ["你好", "世界", "第二頁"]
    # 原文仍写入（与目标语言无关）
    assert [s["content"] for s in db_sources(db, pid)] == ["こんにちは", "世界", "二ページ目"]


def test_zip_readme_and_bad_txt_are_warnings_not_fatal(api: Api):
    extra = {
        "README.txt": "这不是 Labelplus，只是一份说明。".encode("utf-8"),
        "translations/zh-CN.txt": zip_translations["zh-CN"].encode("utf-8"),
    }
    data = build_zip(
        {
            "images/P01.png": export_images[0],
            "images/P02.png": export_images[1],
            **extra,
        }
    )
    body = inspect_ok_any(api, data, "with-readme.zip")
    assert body["pageCount"] == 2
    assert body["translationLanguages"] == ["zh-CN"]
    assert len(body["warnings"]) == 1
    assert "README.txt" in body["warnings"][0]
    res = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["pages"] == 2


def test_zip_with_top_level_folder_and_multilang_targets(api: Api, app):
    """ZIP 整体套一层目录（用户把导出文件夹再打包）也能识别；targetLanguages 未给 sourceLanguage 时缺省回退包内 source_language。"""
    prefix = "多语言导出包/"
    base_entries: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(build_export_like_zip())) as zf:
        for name in zf.namelist():
            base_entries[name] = zf.read(name)
    # 去掉外层 README 的干扰，只放一个目录包裹的全部条目
    wrapped = build_zip({f"{prefix}{name}": data for name, data in base_entries.items()})
    body = inspect_ok_any(api, wrapped, "wrapped.zip")
    assert body["kind"] == "zip"
    assert body["title"] == "ZIP 多语言项目"
    assert body["language"] == "ja"
    assert body["pageCount"] == 2
    assert body["translationLanguages"] == ["zh-CN", "zh-TW"]
    assert body["sourceTextCount"] == 3
    assert body["defaultTargetLanguages"] == ["zh-CN", "zh-TW"]

    # 不传 sourceLanguage → 回退 metadata.language（ja）；targetLanguages 多语言照常生效
    res = import_payload(
        api,
        body["token"],
        {"name": "嵌套目录 ZIP", "chapterIndexes": [0], "targetLanguages": ["zh-CN", "zh-TW"]},
    )
    assert res.status_code == 200, res.text
    pid = res.json()["projectID"]
    detail = api.get(f"/projects/{pid}").json()
    assert detail["source_language"]["code"] == "ja"
    assert detail["target_languages"] == ["zh-CN", "zh-TW"]
    db = app.state.db
    assert len(db_sources(db, pid)) == 3
    assert len(db_translations(db, pid)) == 6


# ---------------------------------------------------------------------------
# 3. ZIP：章节（images/<章>/ 子目录）+ 只导入选中章
# ---------------------------------------------------------------------------
def test_zip_subfolder_chapters_import_selected(api: Api, app):
    ch1a = make_png(48, 36, (200, 10, 10))
    ch1b = make_png(48, 36, (10, 200, 10))
    ch2a = make_png(48, 36, (10, 10, 200))
    lp = build_labelplus(
        [
            ("ch1_01.png", [(0.1, 0.1, 1, "第一话页一")]),
            ("ch1_02.png", [(0.2, 0.2, 1, "第一话页二")]),
            ("ch2_01.png", [(0.3, 0.3, 1, "第二话页一")]),
        ]
    )
    data = build_zip(
        {
            "images/第1话/ch1_01.png": ch1a,
            "images/第1话/ch1_02.png": ch1b,
            "images/第2话/ch2_01.png": ch2a,
            "translations/zh-CN.txt": lp.encode("utf-8"),
            "project.json": json.dumps(
                {"name": "分章 ZIP", "source_language": "ja", "target_languages": ["zh-CN"]},
                ensure_ascii=False,
            ).encode("utf-8"),
        }
    )
    body = inspect_ok_any(api, data, "分章.zip")
    assert body["pageCount"] == 3
    assert [c["title"] for c in body["chapters"]] == ["第1话", "第2话"]
    assert [(c["startPage"], c["endPage"], c["pageCount"]) for c in body["chapters"]] == [
        (0, 1, 2),
        (2, 2, 1),
    ]
    assert [c["index"] for c in body["chapters"]] == [0, 1]

    # 只导入第 2 章
    res = import_payload(
        api,
        body["token"],
        {"name": "分章 ZIP", "chapterIndexes": [1], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 200, res.text
    got = res.json()
    assert got["chapters"] == 1 and got["pages"] == 1
    pid = got["projectID"]
    files = page_files(api, pid)
    assert [f["name"] for f in files] == ["0001.png"]
    db = app.state.db
    row = db.query_one("SELECT sha256 FROM file WHERE fid = ?", (files[0]["id"],))
    assert row["sha256"] == hashlib.sha256(ch2a).hexdigest()
    sources = db_sources(db, pid)
    assert [s["content"] for s in sources] == [""]
    assert [t["content"] for t in db_translations(db, pid)] == ["第二话页一"]
    chapters = api.get(f"/projects/{pid}/chapters").json()["data"]
    assert len(chapters) == 1
    assert chapters[0]["custom_name"] == "第2话"
    assert chapters[0]["start_page_index"] == 0 and chapters[0]["page_count"] == 1


# ---------------------------------------------------------------------------
# 4. ZIP：纯文本包（占位页）/ 仅图片包 / 未标语言译文
# ---------------------------------------------------------------------------
def test_zip_text_only_creates_placeholders(api: Api, app):
    data = build_zip(
        {
            "translations/zh-CN.txt": zip_translations["zh-CN"].encode("utf-8"),
            "translations/zh-TW.txt": zip_translations["zh-TW"].encode("utf-8"),
            "原文.txt": zip_source.encode("utf-8"),
        }
    )
    body = inspect_ok_any(api, data, "纯文本包.zip")
    assert body["kind"] == "zip"
    assert body["pageCount"] == 2
    assert body["totalBytes"] == 0 and body["totalSizeKb"] == 0
    assert body["translationLanguages"] == ["zh-CN", "zh-TW"]
    assert body["sourceTextCount"] == 3
    assert [c["title"] for c in body["chapters"]] == ["正文"]

    res = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN", "zh-TW"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 200, res.text
    got = res.json()
    # 纯文本占位项目不建章节（同 task-203 Labelplus 占位）
    assert got["chapters"] == 0
    pid = got["projectID"]
    db = app.state.db
    rows = db.query_all("SELECT name, sha256, file_size_kb, page_rank FROM file WHERE pid = ?", (pid,))
    assert [r["name"] for r in rows] == ["P01.png", "P02.png"]
    assert all(r["sha256"] is None for r in rows) and all(int(r["file_size_kb"]) == 0 for r in rows)
    assert db.query_one("SELECT COUNT(*) AS n FROM image_object")["n"] == 0
    assert [s["content"] for s in db_sources(db, pid)] == ["こんにちは", "世界", "二ページ目"]
    pairs = [(t["target_language"], t["content"]) for t in db_translations(db, pid)]
    assert pairs == [
        ("zh-CN", "你好"),
        ("zh-TW", "你好"),
        ("zh-CN", "世界"),
        ("zh-TW", "世界"),
        ("zh-CN", "第二页"),
        ("zh-TW", "第二頁"),
    ]


def test_zip_images_only_imports_without_annotations(api: Api, app):
    data = build_zip({"001.png": export_images[0], "002.png": export_images[1]})
    body = inspect_ok_any(api, data, "仅图片.zip")
    assert body["kind"] == "zip"
    assert body["pageCount"] == 2
    assert body["translationLanguages"] == []
    assert body["labelCount"] == 0 and body["sourceTextCount"] == 0
    assert body["autoTranslation"] is False
    assert body["defaultTargetLanguages"] == ["zh-CN", "zh-TW"]
    assert [c["title"] for c in body["chapters"]] == ["正文"]
    res = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 200, res.text
    pid = res.json()["projectID"]
    db = app.state.db
    assert db.query_one("SELECT COUNT(*) AS n FROM source")["n"] == 0
    assert db.query_one("SELECT COUNT(*) AS n FROM translation")["n"] == 0
    assert len(page_files(api, pid)) == 2


def test_zip_generic_labelplus_requires_single_target(api: Api, app):
    lp = build_labelplus([("001.png", [(0.1, 0.2, 1, "通用译文一")]), ("002.png", [(0.3, 0.4, 1, "通用译文二")])])
    data = build_zip({"001.png": export_images[0], "002.png": export_images[1], "译文.txt": lp.encode("utf-8")})
    body = inspect_ok_any(api, data, "通用译文.zip")
    assert body["autoTranslation"] is True
    assert body["translationLanguages"] == []
    assert body["defaultTargetLanguages"] == ["zh-CN", "zh-TW"]

    bad = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN", "en"], "sourceLanguage": "ja"},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "LABELPLUS_MULTI_TARGET"

    ok = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert ok.status_code == 200, ok.text
    pid = ok.json()["projectID"]
    assert [t["content"] for t in db_translations(app.state.db, pid)] == ["通用译文一", "通用译文二"]


# ---------------------------------------------------------------------------
# 5. 编码：GB18030 / UTF-16
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("encoding", ["gb18030", "utf-16", "utf-8-sig"])
def test_txt_encoding_no_mojibake(api: Api, app, encoding: str):
    text = build_labelplus([("1.jpg", [(0.2, 0.3, 1, "第一行\n第二行"), (0.6, 0.7, 2, "框外译文")])])
    body = inspect_ok_any(api, text.encode(encoding), "译文.txt")
    res = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 200, res.text
    pid = res.json()["projectID"]
    assert [t["content"] for t in db_translations(app.state.db, pid)] == ["第一行\n第二行", "框外译文"]


def test_zip_txt_gb18030_not_garbled(api: Api, app):
    lp = build_labelplus([("P01.png", [(0.1, 0.2, 1, "简体中文译文")])])
    data = build_zip(
        {
            "images/P01.png": export_images[0],
            "translations/zh-CN.txt": lp.encode("gb18030"),
            "project.json": json.dumps(
                {"name": "GBK 包", "source_language": "ja", "target_languages": ["zh-CN"]},
                ensure_ascii=False,
            ).encode("gb18030"),
        }
    )
    body = inspect_ok_any(api, data, "gbk.zip")
    assert body["title"] == "GBK 包"
    res = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 200, res.text
    assert [t["content"] for t in db_translations(app.state.db, res.json()["projectID"])] == ["简体中文译文"]


# ---------------------------------------------------------------------------
# 6. 源语言显式传参
# ---------------------------------------------------------------------------
def test_source_language_validation_and_explicit_value(api: Api, app):
    body = inspect_ok_any(api, build_labelplus(TXT_PAGES).encode("utf-8"), "译文.txt")

    same = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "zh-CN"},
    )
    assert same.status_code == 422 and same.json()["code"] == "EBOOK_SOURCE_TARGET_SAME"

    bad = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "xx-XX"},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "LANGUAGE_INVALID"
    assert bad.json().get("field") == "sourceLanguage"

    ok = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "en"},
    )
    assert ok.status_code == 200, ok.text
    pid = ok.json()["projectID"]
    assert api.get(f"/projects/{pid}").json()["source_language"]["code"] == "en"


# ---------------------------------------------------------------------------
# 7. 限额沿用（页数 / 体积）
# ---------------------------------------------------------------------------
def _chaptered_zip(images_by_chapter: dict[str, list[bytes]], *, names: dict[str, list[str]] | None = None) -> bytes:
    entries: dict[str, bytes] = {}
    for chapter, images in images_by_chapter.items():
        for index, data in enumerate(images, start=1):
            name = (names or {}).get(chapter, [f"p{i:02d}.png" for i in range(1, len(images) + 1)])[index - 1]
            entries[f"images/{chapter}/{name}"] = data
    return build_zip(entries)


def test_zip_page_limit_blocks_and_subset_succeeds(api: Api):
    api.put("/limits", json={"max_pages_per_project": 2, "max_project_size_mb": 2048})
    data = _chaptered_zip(
        {
            "第1话": [make_png(48, 36, (10, 20, 30)), make_png(48, 36, (40, 50, 60))],
            "第2话": [make_png(48, 36, (70, 80, 90))],
        }
    )
    body = inspect_ok_any(api, data, "超页数.zip")
    assert body["limits"]["maxPagesPerProject"] == 2
    res = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0, 1], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "LOCAL_LIMIT_PAGES"
    assert api.get("/user/projects").json() == []

    ok = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["pages"] == 2


def test_zip_size_limit_blocks_and_subset_succeeds(api: Api):
    api.put("/limits", json={"max_pages_per_project": 1000, "max_project_size_mb": 1})
    noise = make_noise_png(300, 300)
    assert len(noise) > 200 * 1024
    data = _chaptered_zip(
        {
            "第1话": [noise, noise],
            "第2话": [noise, noise],
        },
        names={chapter: ["a.png", "b.png"] for chapter in ("第1话", "第2话")},
    )
    body = inspect_ok_any(api, data, "超体积.zip")
    res = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0, 1], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "LOCAL_LIMIT_SIZE"
    assert api.get("/user/projects").json() == []

    ok = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["pages"] == 2


def test_txt_page_limit(api: Api):
    api.put("/limits", json={"max_pages_per_project": 1, "max_project_size_mb": 2048})
    body = inspect_ok_any(api, build_labelplus(TXT_PAGES).encode("utf-8"), "译文.txt")
    res = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "LOCAL_LIMIT_PAGES"
    assert api.get("/user/projects").json() == []


# ---------------------------------------------------------------------------
# 8. 错误 / 边界
# ---------------------------------------------------------------------------
def test_zip_and_txt_bad_files(api: Api):
    # 不是 ZIP
    r = inspect_any(api, b"not a zip at all", "bad.zip")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"
    assert "ZIP" in r.json()["message"] or "压缩包" in r.json()["message"]

    # 空 ZIP（0 条目）→ 解析失败
    empty = build_zip({})
    r = inspect_any(api, empty, "empty.zip")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"

    # ZIP 里只有无法识别的文件
    r = inspect_any(api, build_zip({"readme.md": b"# hi", "notes.json": b"{}"}), "nothing.zip")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"
    assert "没有找到" in r.json()["message"]

    # 非 Labelplus 的 TXT
    r = inspect_any(api, "just some plain text".encode("utf-8"), "bad.txt")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"
    assert "TXT" in r.json()["message"]

    # 非法 ZIP 字节的 .zip
    r = inspect_any(api, b"PK\x03\x04broken", "broken.zip")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"

    # 失败不留下暂存 token
    from pathlib import Path

    tmp_root = Path(api.app.state.settings.data_dir) / "ebooks_tmp"
    assert not tmp_root.exists() or list(tmp_root.iterdir()) == []


def test_project_scope_still_rejects_zip_and_txt(api: Api):
    project = api.post(
        "/workspace/projects",
        json={"name": "空项目", "source_language": "ja", "target_languages": ["zh-CN"]},
    ).json()
    pid = project["pid"]
    for filename, data in (
        ("book.zip", build_export_like_zip()),
        ("译文.txt", build_labelplus(TXT_PAGES).encode("utf-8")),
    ):
        r = api.post(
            f"/projects/{pid}/ebooks/inspect",
            files={"file": (filename, data, "application/octet-stream")},
        )
        assert r.status_code == 400, r.text
        assert r.json()["code"] == "EBOOK_TYPE_UNSUPPORTED"
        assert "新建本地项目" in r.json()["message"]


def test_zip_with_encrypted_or_broken_image_fails_cleanly(api: Api, app):
    """图片字节不是有效图片 → import 失败并回滚（不留下项目/文件/章节/批注）。"""
    data = build_zip(
        {
            "images/P01.png": b"not really an image",
            "translations/zh-CN.txt": zip_translations["zh-CN"].encode("utf-8"),
        }
    )
    body = inspect_ok_any(api, data, "坏图.zip")
    res = import_payload(
        api,
        body["token"],
        {"chapterIndexes": [0], "targetLanguages": ["zh-CN"], "sourceLanguage": "ja"},
    )
    assert res.status_code == 500, res.text
    assert res.json()["code"] == "EBOOK_IMPORT_FAILED"
    assert api.get("/user/projects").json() == []
    db = app.state.db
    assert db.query_one("SELECT COUNT(*) AS n FROM file")["n"] == 0
    assert db.query_one("SELECT COUNT(*) AS n FROM source")["n"] == 0
    assert db.query_one("SELECT COUNT(*) AS n FROM translation")["n"] == 0
    assert db.query_one("SELECT COUNT(*) AS n FROM chapter")["n"] == 0
