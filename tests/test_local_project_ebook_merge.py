"""客户端本地电子书：有图 gate + 译文占位项目合并导入（task-201）测试。

覆盖：
* gate：有真实图片（`sha256 IS NOT NULL` 或 `file_size_kb>0`）→ project inspect/import 422
  `EBOOK_PROJECT_HAS_IMAGES`（中文 message）；空项目 / 仅 Labelplus 占位允许；DELETE 不受限；
  导入成功后（有实图）再 inspect/import 即拒（import 的 gate 在 token 校验之前）；
* inspect `projectContext`：hasImages / translationCount / translationFiles（页序）/
  pageSources（EPUB zip 内路径、PDF `pdf:N`）/ pageSizeKb（逐页 ceil，Σ==totalSizeKb）；
  team inspect 不带；
* merge 请求：name/order 匹配（**key 外层**：source stem 优先于页码；小写相等、纯数字 001↔1；
  页序贪心、一对一）、
  unmatchedPages skip/import、默认 name/import、0 可导页 422 `EBOOK_NOTHING_TO_IMPORT`、
  非法 merge 422 `EBOOK_MERGE_INVALID`；无占位项目 → merge 忽略走 v2；
* 落库：匹配页回填原占位（fid/name/page_rank/sources/translations 不变、无重复 file、真图可读）；
  未匹配且 import 的页续编新 file（避开占位名、追加尾部）；章只为有导入页的选中章建、seq 接续；
* 限额（合并口径）：页数只加新页（current 含占位；匹配回填不新增页）、大小含匹配回填页
  （current_kb + 全部导入页逐页 ceil）；超限 422 `LOCAL_LIMIT_PAGES` / `LOCAL_LIMIT_SIZE`
  结构化数字 + 中文 message；不落库、token 保留；
* 回滚：已填占位还原为占位态、本次新建 file/chapter/blob 删除、sources/translations 不变；
* 真 EPUB（存在时）：175 个占位 001..175 → 导 [0,2,17]（17 页/3 章）→ 回填 0..16、其余不动。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import httpx
import pytest

from moeflow_client import ebook_import
from moeflow_client.db import now_ms
from moeflow_client.ids import (
    PREFIX_FILE,
    PREFIX_SOURCE,
    PREFIX_TRANSLATION,
    new_id,
)
from moeflow_client.importing import ImportOutcome
from moeflow_client.models import FILE_TYPE_IMAGE, build_sort_name

# 复用 task-190 测试脚手架（同 tests/ 目录）
from test_local_ebook_import import (  # noqa: E402, F401
    Api,
    api,
    app,
    build_epub,
    build_pdf,
    inspect_ok,
    make_noise_png,
    make_png,
    small_book,
)

V1 = "/local/v1"
TEAM = "local-team"
REAL_EPUB = Path(os.environ.get("MOEFLOW_REAL_EPUB", str(Path(__file__).resolve().parent / "fixtures" / "sample.epub")))

MESSAGE_MERGE = "导入成功，已合并译文并追加图片"
MESSAGE_V2 = "导入成功，已追加到项目"
GATE_MESSAGE = "当前项目已有图片，不能使用 EPUB / PDF 导入"
NOTHING_MESSAGE = "所选章节没有可导入的页面：未匹配到译文（可改用按顺序匹配，或选择导入未匹配页）"


# ---------------------------------------------------------------------------
# 小工具（与 task-197 项目测试同风格）
# ---------------------------------------------------------------------------
def new_project(api: Api, name: str = "占位项目", *, targets: list[str] | None = None, source: str = "ja") -> dict:
    res = api.post(
        "/user/projects",
        json={
            "name": name,
            "source_language": source,
            "target_languages": ["zh-CN"] if targets is None else targets,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


def project_inspect(
    api: Api,
    pid: str,
    data: bytes,
    filename: str = "book.epub",
    content_type: str = "application/epub+zip",
) -> httpx.Response:
    return api.post(f"/projects/{pid}/ebooks/inspect", files={"file": (filename, data, content_type)})


def project_inspect_ok(api: Api, pid: str, data: bytes, filename: str = "book.epub", content_type: str = "application/epub+zip") -> dict:
    res = project_inspect(api, pid, data, filename, content_type)
    assert res.status_code == 200, res.text
    return res.json()


def project_import(api: Api, pid: str, token: str, payload: dict | None = None) -> httpx.Response:
    return api.post(
        f"/projects/{pid}/ebooks/{token}:import",
        json={"chapterIndexes": [0]} if payload is None else payload,
    )


def project_delete(api: Api, pid: str, token: str) -> httpx.Response:
    return api.delete(f"/projects/{pid}/ebooks/{token}")


def upload_page(api: Api, pid: str, name: str = "page.png", data: bytes | None = None) -> dict:
    res = api.post(
        f"/projects/{pid}/files",
        files={"file": (name, data if data is not None else make_png(), "image/png")},
    )
    assert res.status_code == 200, res.text
    return res.json()


def files_of(api: Api, pid: str) -> list[dict]:
    res = api.get(f"/projects/{pid}/files", params={"limit": 1000})
    assert res.status_code == 200, res.text
    return res.json()


def chapters_of(api: Api, pid: str) -> list[dict]:
    res = api.get(f"/projects/{pid}/chapters")
    assert res.status_code == 200, res.text
    return res.json()["data"]


def chapter_tuples(chapters: list[dict]) -> list[tuple]:
    return [
        (c["seq"], c["custom_name"], c["display_name"], c["type"], c["start_page_index"], c["page_count"])
        for c in chapters
    ]


def _kb_of(images: list[bytes]) -> int:
    return sum((len(img) + 1023) // 1024 for img in images)


def staging_dir(api: Api, token: str) -> Path:
    return Path(api.app.state.settings.data_dir) / "ebooks_tmp" / token


# ---------------------------------------------------------------------------
# 占位 file / source / translation 构造（模拟 client-labelplus「先上传译文创建项目」）
# ---------------------------------------------------------------------------
def insert_placeholders(
    api: Api, pid: str, names: list[str], *, target: str = "zh-CN", start_rank: int = 0
) -> list[dict]:
    """批量插入 Labelplus 占位：file(type=2, sha NULL, size 0) + source + translation。

    与 client-labelplus 对齐：file 行 sha256 NULL / file_size_kb 0 / width,height,content_type NULL /
    page_rank 按 TXT 顺序；source.fid=占位 fid；translation 指向该 source。**不建 image_object/blob**。
    """
    db = api.app.state.db
    ts = now_ms()
    out: list[dict] = []
    with db.transaction() as conn:
        for offset, name in enumerate(names):
            rank = start_rank + offset
            fid = new_id(PREFIX_FILE)
            slid = new_id(PREFIX_SOURCE)
            tlid = new_id(PREFIX_TRANSLATION)
            conn.execute(
                "INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, "
                "page_rank, sha256, file_size_kb, width, height, content_type, created_at, updated_at, dirty) "
                "VALUES (?, NULL, ?, '', ?, ?, ?, '', ?, NULL, 0, NULL, NULL, NULL, ?, ?, 1)",
                (fid, pid, name, FILE_TYPE_IMAGE, build_sort_name(name), rank, ts, ts),
            )
            conn.execute(
                "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, "
                "machine, blank, box_source, confidence, updated_at, dirty) "
                "VALUES (?, NULL, ?, 0, '', 0.5, 0.5, '[]', 1, 0, 0, 'manual', 0, ?, 1)",
                (slid, fid, ts),
            )
            conn.execute(
                "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, "
                "selected, updated_at, dirty) VALUES (?, NULL, ?, ?, ?, '', 0, ?, 1)",
                (tlid, slid, target, f"译文·{name}", ts),
            )
            out.append({"fid": fid, "slid": slid, "tlid": tlid, "name": name, "page_rank": rank})
    return out


_FILE_COLS = (
    "fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, page_rank, sha256, "
    "file_size_kb, width, height, content_type, created_at, updated_at, dirty"
)


def file_rows(db, pid: str) -> list:
    return db.query_all(
        "SELECT " + _FILE_COLS + " FROM file WHERE pid = ? "
        "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
        (pid,),
    )


def sources_snapshot(db, fid: str) -> list[tuple]:
    return [tuple(r) for r in db.query_all("SELECT * FROM source WHERE fid = ? ORDER BY rank", (fid,))]


def translations_snapshot(db, fid: str) -> list[tuple]:
    return [
        tuple(r)
        for r in db.query_all(
            "SELECT t.* FROM translation t JOIN source s ON s.slid = t.slid WHERE s.fid = ? ORDER BY t.tlid",
            (fid,),
        )
    ]


def blob_snapshot(api: Api) -> list[str]:
    storage_dir = api.app.state.storage.storage_dir
    if not storage_dir.exists():
        return []
    return sorted(str(p.relative_to(storage_dir)) for p in storage_dir.rglob("*") if p.is_file())


def objects_snapshot(db) -> dict:
    return {
        str(r["sha256"]): (int(r["ref_count"]), str(r["ext"]), int(r["bytes"]))
        for r in db.query_all("SELECT sha256, ref_count, ext, bytes FROM image_object")
    }


# ---------------------------------------------------------------------------
# 1. gate：有实图禁止；空项目 / 仅占位允许；DELETE 不受限
# ---------------------------------------------------------------------------
def test_gate_blocks_real_images_but_allows_placeholders_and_empty(api: Api, small_book):
    db = api.app.state.db

    # 空项目：允许
    empty = new_project(api, "空项目-gate")
    pid_empty = empty["id"]
    body_empty = project_inspect_ok(api, pid_empty, small_book["data"])
    assert body_empty["projectContext"]["hasImages"] is False
    assert body_empty["projectContext"]["translationCount"] == 0
    assert project_delete(api, pid_empty, body_empty["token"]).json()["removed"] is True

    # 仅占位：允许
    project = new_project(api, "占位项目-gate")
    pid = project["id"]
    insert_placeholders(api, pid, ["001.jpg", "002.jpg", "003.jpg"])
    assert ebook_import.project_has_real_images(db, pid) is False
    body = project_inspect_ok(api, pid, small_book["data"])
    ctx = body["projectContext"]
    assert ctx["hasImages"] is False and ctx["translationCount"] == 3
    token = body["token"]
    assert staging_dir(api, token).exists()

    # 加一张真实图（占位 + 实图混合）→ gate 422（inspect 与 import 都拦）
    real = upload_page(api, pid, "real.png")
    assert real.get("id")
    assert ebook_import.project_has_real_images(db, pid) is True
    files_before = [f["id"] for f in files_of(api, pid)]

    r = project_inspect(api, pid, small_book["data"])
    assert r.status_code == 422, r.text
    err = r.json()
    assert err["code"] == "EBOOK_PROJECT_HAS_IMAGES" and err["error"] == "EBOOK_PROJECT_HAS_IMAGES"
    assert err["message"] == GATE_MESSAGE

    # gate 在解析之前：坏文件也返 422 gate
    r = project_inspect(api, pid, b"hello", "x.txt", "text/plain")
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_PROJECT_HAS_IMAGES"

    # import gate 在 token 校验之前：先前签发的 token、甚至未知 token 都返 422 gate
    for tok in (token, "0" * 32):
        r = project_import(api, pid, tok, {"chapterIndexes": [0]})
        assert r.status_code == 422, r.text
        assert r.json()["code"] == "EBOOK_PROJECT_HAS_IMAGES"
    # gate 不消费 token、不改数据
    assert staging_dir(api, token).exists()
    assert [f["id"] for f in files_of(api, pid)] == files_before
    assert chapters_of(api, pid) == []

    # DELETE 不受 gate 影响（幂等）
    r = project_delete(api, pid, token)
    assert r.status_code == 200 and r.json() == {"message": "已清理", "removed": True}

    # 纯实图项目同样 gate
    images = new_project(api, "实图项目-gate")
    pid_images = images["id"]
    upload_page(api, pid_images, "only.png")
    r = project_inspect(api, pid_images, small_book["data"])
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_PROJECT_HAS_IMAGES"


# ---------------------------------------------------------------------------
# 2. inspect projectContext：translationFiles 页序 / pageSources / pageSizeKb
# ---------------------------------------------------------------------------
def test_project_inspect_project_context_for_placeholders(api: Api, small_book):
    project = new_project(api, "ctx 项目")
    pid = project["id"]
    db = api.app.state.db
    names = ["001.jpg", "002.png", "003.jpg"]
    insert_placeholders(api, pid, names)
    before_files = [tuple(r) for r in file_rows(db, pid)]
    before_sources = sources_snapshot(db, str(file_rows(db, pid)[0]["fid"]))

    body = project_inspect_ok(api, pid, small_book["data"])
    ctx = body["projectContext"]
    assert set(ctx) == {
        "hasImages",
        "translationCount",
        "translationFiles",
        "pageSources",
        "pageSizeKb",
    }
    assert ctx["hasImages"] is False
    assert ctx["translationCount"] == len(names) == 3
    assert ctx["translationFiles"] == names  # page_rank 顺序
    assert ctx["pageSources"] == [f"OEBPS/Images/img{i:04d}.png" for i in range(6)]
    assert ctx["pageSizeKb"] == [_kb_of([img]) for img in small_book["images"]] == [1, 1, 1, 1, 1, 1]
    assert len(ctx["pageSizeKb"]) == body["pageCount"]
    assert sum(ctx["pageSizeKb"]) == body["totalSizeKb"] == 6
    # team inspect 不带 projectContext；项目占位未被 inspect 改动
    team_body = inspect_ok(api, small_book["data"])
    assert "projectContext" not in team_body
    assert [tuple(r) for r in file_rows(db, pid)] == before_files
    assert sources_snapshot(db, str(file_rows(db, pid)[0]["fid"])) == before_sources

    # PDF：pageSources = pdf:1..N；pageSizeKb 逐页 ceil；translationFiles 仍是占位
    pdf = build_pdf(4, [(1, "一", 1), (1, "二", 3)], title="PDF 占位")
    body_pdf = project_inspect_ok(api, pid, pdf, "book.pdf", "application/pdf")
    ctxp = body_pdf["projectContext"]
    assert ctxp["pageSources"] == ["pdf:1", "pdf:2", "pdf:3", "pdf:4"]
    assert len(ctxp["pageSizeKb"]) == 4 and sum(ctxp["pageSizeKb"]) == body_pdf["totalSizeKb"]
    assert ctxp["translationFiles"] == names and ctxp["translationCount"] == 3
    # 项目仍只有占位（inspect 不写 file/source）
    assert [tuple(r) for r in file_rows(db, pid)] == before_files

    # 清理 3 个 token（team token 走 team 入口）
    assert project_delete(api, pid, body["token"]).json()["removed"] is True
    assert project_delete(api, pid, body_pdf["token"]).json()["removed"] is True
    assert api.delete(f"/teams/{TEAM}/ebooks/{team_body['token']}").json()["removed"] is True


# ---------------------------------------------------------------------------
# 3. name 模式：全部匹配 → 只回填占位（不新建 file），章节 seq/锚点/区间正确
# ---------------------------------------------------------------------------
def test_merge_name_mode_fills_matching_placeholders(api: Api, small_book):
    project = new_project(api, "name 匹配合并")
    pid = project["id"]
    db = api.app.state.db
    # 覆盖：小写相等（IMG0000.PNG ↔ img0000）、纯数字（002 ↔ 2）、source stem（img0002）、
    #       纯数字（0004 ↔ 4）、0005 ↔ 5、0006 ↔ 6；T 顺序 = 书页顺序
    names = ["IMG0000.PNG", "002.jpg", "img0002.png", "0004.jpg", "0005.jpg", "0006.jpg"]
    ph = insert_placeholders(api, pid, names)
    fids = [p["fid"] for p in ph]
    before_files = [tuple(r) for r in file_rows(db, pid)]
    before_sources = {fid: sources_snapshot(db, fid) for fid in fids}
    before_translations = {fid: translations_snapshot(db, fid) for fid in fids}
    assert objects_snapshot(db) == {} and blob_snapshot(api) == []

    body = project_inspect_ok(api, pid, small_book["data"])
    token = body["token"]
    r = project_import(api, pid, token, {"chapterIndexes": [0, 1, 2]})
    assert r.status_code == 200, r.text
    assert r.json() == {
        "projectID": pid,
        "chapters": 3,
        "pages": 6,
        "message": MESSAGE_MERGE,
    }

    # 文件：仍是原 6 个占位（fid/name/页序/排序键/创建时间不变），无新建、无改名
    files = files_of(api, pid)
    assert [f["name"] for f in files] == names
    assert [f["id"] for f in files] == fids
    rows = file_rows(db, pid)
    for i, row in enumerate(rows):
        old = before_files[i]
        assert (row["fid"], row["name"], row["page_rank"], row["sort_name"], row["created_at"]) == (
            old[0], old[4], old[8], old[6], old[14],
        )
    # 每页回填：sha256 / file_size_kb / 宽高 / content_type 与书页一致
    images = small_book["images"]
    for i, row in enumerate(rows):
        img = images[i]
        assert row["sha256"] == hashlib.sha256(img).hexdigest()
        assert row["file_size_kb"] == _kb_of([img]) == 1
        assert row["width"] == 48 and row["height"] == 36 and row["content_type"] == "image/png"
        assert int(row["updated_at"]) >= int(before_files[i][15])  # updated_at 列
    # sources / translations 原样保留
    for fid in fids:
        assert sources_snapshot(db, fid) == before_sources[fid]
        assert translations_snapshot(db, fid) == before_translations[fid]
    assert db.count("file") == 6 and db.count("source") == 6 and db.count("translation") == 6
    # image_object：6 张唯一图 ref_count=1；真图可经原占位 fid 读取
    objs = db.query_all("SELECT sha256, ref_count, ext FROM image_object")
    assert len(objs) == 6 and all(int(o["ref_count"]) == 1 and str(o["ext"]) == "png" for o in objs)
    img_res = api.get(f"/workspace/files/{fids[0]}/image")
    assert img_res.status_code == 200 and img_res.content == images[0]

    # 章节：锚点 = 各章首页占位 fid；seq 1..3；区间 [锚点, 下一锚点) = 2/2/2
    chapters = chapters_of(api, pid)
    assert chapter_tuples(chapters) == [
        (1, "封面", "封面", 0, 0, 2),
        (2, "第一话", "第一话", 0, 2, 2),
        (3, "第二话", "第二话", 0, 4, 2),
    ]
    assert [c["start_file"]["id"] for c in chapters] == [fids[0], fids[2], fids[4]]
    assert [c["start_file"]["name"] for c in chapters] == [names[0], names[2], names[4]]
    prog = api.get(f"/projects/{pid}/chapters/progress").json()
    assert [p["page_count"] for p in prog["data"]] == [2, 2, 2]
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["project_image_count"] == 6 and policy["project_image_size_kb"] == 6

    # 成功删 token；项目已有实图 → 再 inspect / import 即 gate（token 已不存在亦同）
    assert not staging_dir(api, token).exists()
    r2 = project_inspect(api, pid, small_book["data"])
    assert r2.status_code == 422 and r2.json()["code"] == "EBOOK_PROJECT_HAS_IMAGES"
    r3 = project_import(api, pid, token, {"chapterIndexes": [0]})
    assert r3.status_code == 422 and r3.json()["code"] == "EBOOK_PROJECT_HAS_IMAGES"
    # DELETE 幂等（token 已消费 → removed=false）
    assert project_delete(api, pid, token).json() == {"message": "已清理", "removed": False}


def test_merge_source_stem_takes_priority_over_page_number(api: Api, small_book):
    """name 模式 **key 外层**：source stem 命中优先于页码匹配（与 ebook-web task-200 对齐）。

    T 顺序 `[001.jpg, IMG0000.jpg]`：页 0 的 `str(i+1)` = "1" 本可数值匹配 001.jpg（T0），
    但 source stem `img0000` 优先 → 必须命中 IMG0000.jpg（T1）；T0 保持占位不被用。
    """
    project = new_project(api, "source stem 优先")
    pid = project["id"]
    db = api.app.state.db
    names = ["001.jpg", "IMG0000.jpg"]
    ph = insert_placeholders(api, pid, names)
    fids = [p["fid"] for p in ph]
    body = project_inspect_ok(api, pid, small_book["data"])
    r = project_import(api, pid, body["token"], {"chapterIndexes": [0]})  # 默认 name/import
    assert r.status_code == 200, r.text
    assert r.json() == {"projectID": pid, "chapters": 1, "pages": 2, "message": MESSAGE_MERGE}

    rows = file_rows(db, pid)
    # 页 0 → T1(IMG0000.jpg) 回填；页 1 无匹配 → 续编新页 0003.png；T0(001.jpg) 保持占位
    assert [r["name"] for r in rows] == ["001.jpg", "IMG0000.jpg", "0003.png"]
    assert rows[0]["sha256"] is None and rows[0]["file_size_kb"] == 0
    assert rows[1]["sha256"] == hashlib.sha256(small_book["images"][0]).hexdigest()
    assert rows[2]["sha256"] == hashlib.sha256(small_book["images"][1]).hexdigest()
    # 锚点 = 页 0 的回填 file（IMG0000.jpg，项目 index 1）→ start_page_index=1；区间 [1,3)=2
    chapters = chapters_of(api, pid)
    assert [(c["seq"], c["custom_name"], c["start_page_index"], c["page_count"]) for c in chapters] == [
        (1, "封面", 1, 2),
    ]
    assert chapters[0]["start_file"]["id"] == fids[1]
    assert chapters[0]["start_file"]["name"] == "IMG0000.jpg"
    # 未匹配的 001.jpg 的 source/translation 原样保留（缺图译文：前端提示）
    for fid in fids:
        assert len(sources_snapshot(db, fid)) == 1
        assert len(translations_snapshot(db, fid)) == 1


# ---------------------------------------------------------------------------
# 4. order 模式；name 对不上 → 0 匹配；占位多于页（缺图）→ 多余占位保持不动
# ---------------------------------------------------------------------------
def test_merge_order_mode_and_missing_images(api: Api, small_book):
    project = new_project(api, "order 模式 + 缺图")
    pid = project["id"]
    db = api.app.state.db
    names = [f"page-{i:03d}.png" for i in range(1, 6)]  # 5 个占位，书 6 页（有译文缺图）
    ph = insert_placeholders(api, pid, names)
    fids = [p["fid"] for p in ph]
    before = {fid: tuple(r) for fid, r in zip(fids, file_rows(db, pid))}
    before_sources = {fid: sources_snapshot(db, fid) for fid in fids}
    before_translations = {fid: translations_snapshot(db, fid) for fid in fids}

    body = project_inspect_ok(api, pid, small_book["data"])
    token = body["token"]
    assert body["projectContext"]["translationFiles"] == names

    # name 模式 0 匹配（page-001 与 img0000 / 1 都不等）+ skip → 422 NOTHING；token 保留、无写入
    r = project_import(
        api,
        pid,
        token,
        {"chapterIndexes": [0], "merge": {"matchMode": "name", "unmatchedPages": "skip"}},
    )
    assert r.status_code == 422, r.text
    err = r.json()
    assert err["code"] == "EBOOK_NOTHING_TO_IMPORT" and err["error"] == "EBOOK_NOTHING_TO_IMPORT"
    assert err["message"] == NOTHING_MESSAGE
    assert err["matchMode"] == "name" and err["unmatchedPages"] == "skip"
    assert err["selectedPages"] == 2 and err["matchedPages"] == 0
    assert {fid: tuple(r) for fid, r in zip(fids, file_rows(db, pid))} == before
    assert chapters_of(api, pid) == []
    assert staging_dir(api, token).exists()

    # 改 order + skip：页 0,1 ↔ 占位 0,1；多余 3 个占位保持占位态
    r = project_import(
        api,
        pid,
        token,
        {"chapterIndexes": [0], "merge": {"matchMode": "order", "unmatchedPages": "skip"}},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"projectID": pid, "chapters": 1, "pages": 2, "message": MESSAGE_MERGE}
    files = files_of(api, pid)
    assert [f["name"] for f in files] == names and [f["id"] for f in files] == fids
    rows = file_rows(db, pid)
    for i in range(2):
        assert rows[i]["sha256"] == hashlib.sha256(small_book["images"][i]).hexdigest()
        assert rows[i]["file_size_kb"] == 1
    for i in range(2, 5):
        # 多余占位逐列不变（sha NULL / size 0 / 宽高 NULL / 时间与 dirty 原值）
        assert rows[i]["sha256"] is None and rows[i]["file_size_kb"] == 0
        assert rows[i]["width"] is None and rows[i]["height"] is None and rows[i]["content_type"] is None
        assert tuple(rows[i]) == before[fids[i]]
    for fid in fids:
        assert sources_snapshot(db, fid) == before_sources[fid]
        assert translations_snapshot(db, fid) == before_translations[fid]
    # 只建 1 章（封面）；锚点=占位 0；最后一章区间按既有锚点语义到项目末尾（5 个占位）
    chapters = chapters_of(api, pid)
    assert chapter_tuples(chapters) == [(1, "封面", "封面", 0, 0, 5)]
    assert chapters[0]["start_file"]["id"] == fids[0]
    assert db.count("file") == 5 and db.count("chapter") == 1 and db.count("image_object") == 2
    assert not staging_dir(api, token).exists()


# ---------------------------------------------------------------------------
# 5. unmatchedPages：skip 只导有译文页（不新建）；默认 import 未匹配页续编新 file
# ---------------------------------------------------------------------------
def test_merge_skip_vs_import_unmatched_pages(api: Api, small_book):
    db = api.app.state.db
    names = ["img0000.png", "002.jpg"]  # 匹配书页 0,1（source stem + 纯数字）

    # ---- A：skip → 只导匹配页 0,1（2 页）；不新建 file；只给有导入页的章建章 ----
    a = new_project(api, "skip 未匹配页")
    pida = a["id"]
    pha = insert_placeholders(api, pida, names)
    fidsa = [p["fid"] for p in pha]
    bodya = project_inspect_ok(api, pida, small_book["data"])
    ra = project_import(
        api,
        pida,
        bodya["token"],
        {"chapterIndexes": [0, 1, 2], "merge": {"matchMode": "name", "unmatchedPages": "skip"}},
    )
    assert ra.status_code == 200, ra.text
    assert ra.json() == {"projectID": pida, "chapters": 1, "pages": 2, "message": MESSAGE_MERGE}
    assert [f["name"] for f in files_of(api, pida)] == names
    rowsa = file_rows(db, pida)
    assert [r["sha256"] for r in rowsa] == [
        hashlib.sha256(small_book["images"][0]).hexdigest(),
        hashlib.sha256(small_book["images"][1]).hexdigest(),
    ]
    # 只建第 1 章（页面 0-1 有导入页）；第 2/3 章全被 skip → 不建章
    assert chapter_tuples(chapters_of(api, pida)) == [(1, "封面", "封面", 0, 0, 2)]
    assert chapters_of(api, pida)[0]["start_file"]["id"] == fidsa[0]
    # 未匹配页 2..5 没有写入任何 file（sha 不在项目里）
    shas_a = {str(r["sha256"]) for r in rowsa}
    for page_index in range(2, 6):
        assert hashlib.sha256(small_book["images"][page_index]).hexdigest() not in shas_a
    assert db.count("file") == 2 and db.count("chapter") == 1

    # ---- B：省略 merge → 默认 name/import：0,1 回填占位；2..5 新建 file（0003..0006.png）----
    b = new_project(api, "import 未匹配页")
    pidb = b["id"]
    phb = insert_placeholders(api, pidb, names)
    fidsb = [p["fid"] for p in phb]
    bodyb = project_inspect_ok(api, pidb, small_book["data"])
    rb = project_import(api, pidb, bodyb["token"], {"chapterIndexes": [0, 1, 2]})
    assert rb.status_code == 200, rb.text
    assert rb.json() == {"projectID": pidb, "chapters": 3, "pages": 6, "message": MESSAGE_MERGE}
    filesb = files_of(api, pidb)
    expected_names = ["img0000.png", "002.jpg", "0003.png", "0004.png", "0005.png", "0006.png"]
    assert [f["name"] for f in filesb] == expected_names
    rowsb = file_rows(db, pidb)
    assert [r["fid"] for r in rowsb[:2]] == fidsb  # 占位 fid 保留
    assert [r["page_rank"] for r in rowsb] == list(range(6))
    # 新页（书页 2..5）依次为 0003..0006.png，内容 = 对应书页
    for offset, page_index in enumerate(range(2, 6)):
        row = rowsb[2 + offset]
        img = small_book["images"][page_index]
        assert row["name"] == f"{3 + offset:04d}.png"
        assert row["sha256"] == hashlib.sha256(img).hexdigest()
        assert row["file_size_kb"] == _kb_of([img])
    # 占位仍各有 1 source + 1 translation；新建页无 source/translation
    for fid in fidsb:
        assert db.query_one("SELECT COUNT(*) AS c FROM source WHERE fid = ?", (fid,))["c"] == 1
        assert len(translations_snapshot(db, fid)) == 1
    for row in rowsb[2:]:
        assert db.query_one("SELECT COUNT(*) AS c FROM source WHERE fid = ?", (row["fid"],))["c"] == 0
        assert translations_snapshot(db, str(row["fid"])) == []
    # 章节：3 章齐全；锚点 = 占位 0 / 新页 0003(书页2) / 新页 0005(书页4)；区间 2/2/2
    chaptersb = chapters_of(api, pidb)
    assert chapter_tuples(chaptersb) == [
        (1, "封面", "封面", 0, 0, 2),
        (2, "第一话", "第一话", 0, 2, 2),
        (3, "第二话", "第二话", 0, 4, 2),
    ]
    assert [c["start_file"]["id"] for c in chaptersb] == [
        fidsb[0], filesb[2]["id"], filesb[4]["id"],
    ]
    prog = api.get(f"/projects/{pidb}/chapters/progress").json()
    assert [p["page_count"] for p in prog["data"]] == [2, 2, 2]
    policy = api.get(f"/projects/{pidb}/upload-policy").json()
    assert policy["project_image_count"] == 6
    assert policy["project_image_size_kb"] == _kb_of(small_book["images"]) == 6


# ---------------------------------------------------------------------------
# 6. 限额（合并口径）：页数只加新页（current 含占位；回填不新增页）
# ---------------------------------------------------------------------------
def test_merge_limits_pages_only_count_new_pages(api: Api, small_book):
    put = api.put("/limits", json={"max_pages_per_project": 5, "max_project_size_mb": 2048})
    assert put.status_code == 200, put.text
    project = new_project(api, "merge 页数限额")
    pid = project["id"]
    db = api.app.state.db
    names = ["001.jpg", "002.jpg", "extra.jpg"]  # 001/002 匹配页 0/1；extra 不匹配
    ph = insert_placeholders(api, pid, names)
    fids = [p["fid"] for p in ph]
    before = {fid: tuple(r) for fid, r in zip(fids, file_rows(db, pid))}
    body = project_inspect_ok(api, pid, small_book["data"])
    token = body["token"]
    assert body["projectContext"]["translationCount"] == 3

    # 全选 6 页：匹配 0,1 回填占位（不新增页）；2..5 未匹配 → import 新增 4；
    # 页数 current(含占位)=3 + adding_new=4 = 7 > 5 → 422 LOCAL_LIMIT_PAGES
    r = project_import(api, pid, token, {"chapterIndexes": [0, 1, 2]})
    assert r.status_code == 422, r.text
    err = r.json()
    assert err["code"] == "LOCAL_LIMIT_PAGES" and err["error"] == "LOCAL_LIMIT_PAGES"
    assert (err["limit"], err["current"], err["adding"], err["expected"], err["exceeded"], err["unit"]) == (
        5, 3, 4, 7, 2, "page",
    )
    assert "导入后项目将达到 7 页" in err["message"]
    assert "超过本地单项目页数上限 5 页" in err["message"]
    assert "超出 2 页" in err["message"]
    assert "本次新增 4 页" in err["message"]
    assert {fid: tuple(r) for fid, r in zip(fids, file_rows(db, pid))} == before
    assert chapters_of(api, pid) == []
    assert staging_dir(api, token).exists()

    # 上限降到 3（= 当前占位页数）：只选第 1 章（2 页都匹配 → 新增 0）→ 3+0=3 == 上限 → 允许
    put = api.put("/limits", json={"max_pages_per_project": 3, "max_project_size_mb": 2048})
    assert put.status_code == 200, put.text
    r = project_import(api, pid, token, {"chapterIndexes": [0]})
    assert r.status_code == 200, r.text
    assert r.json() == {"projectID": pid, "chapters": 1, "pages": 2, "message": MESSAGE_MERGE}
    # 未新建 file；占位 0,1 回填，extra 保持占位态
    assert [f["name"] for f in files_of(api, pid)] == names
    rows = file_rows(db, pid)
    assert rows[0]["sha256"] == hashlib.sha256(small_book["images"][0]).hexdigest()
    assert rows[1]["sha256"] == hashlib.sha256(small_book["images"][1]).hexdigest()
    assert tuple(rows[2]) == before[fids[2]]
    chapters = chapters_of(api, pid)
    assert len(chapters) == 1 and chapters[0]["start_file"]["id"] == fids[0]
    assert chapters[0]["start_page_index"] == 0 and chapters[0]["seq"] == 1
    assert chapters[0]["custom_name"] == "封面"
    # 有实图后 gate
    r = project_inspect(api, pid, small_book["data"])
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_PROJECT_HAS_IMAGES"


# ---------------------------------------------------------------------------
# 7. 限额（合并口径）：大小含匹配回填页（current_kb + 全部导入页）；无平均
# ---------------------------------------------------------------------------
def test_merge_limits_size_includes_matched_pages(api: Api):
    noise = [make_noise_png() for _ in range(6)]
    book = build_epub(noise, [(0, "一"), (2, "二"), (4, "三")], title="噪声书")
    first_two_kb = _kb_of(noise[0:2])
    all_kb = _kb_of(noise)
    assert first_two_kb < 1024 < all_kb
    put = api.put("/limits", json={"max_pages_per_project": 100, "max_project_size_mb": 1})
    assert put.status_code == 200, put.text

    project = new_project(api, "merge 大小限额")
    pid = project["id"]
    db = api.app.state.db
    names = [f"{i:03d}.jpg" for i in range(1, 7)]  # 001..006 按纯数字匹配页 0..5
    ph = insert_placeholders(api, pid, names)
    fids = [p["fid"] for p in ph]
    before = {fid: tuple(r) for fid, r in zip(fids, file_rows(db, pid))}
    body = project_inspect_ok(api, pid, book)
    token = body["token"]
    assert body["limits"]["maxProjectSizeKb"] == 1024
    assert body["projectContext"]["translationFiles"] == names
    assert body["projectContext"]["pageSizeKb"] == [_kb_of([img]) for img in noise]
    assert sum(body["projectContext"]["pageSizeKb"]) == body["totalSizeKb"]

    # 全选 6 页都匹配占位：新增页数=0（不触发页数），但大小要含回填的 6 页
    # → current_kb=0 + adding_kb_all=all_kb > 1024 → 422 LOCAL_LIMIT_SIZE
    r = project_import(api, pid, token, {"chapterIndexes": [0, 1, 2]})
    assert r.status_code == 422, r.text
    err = r.json()
    assert err["code"] == "LOCAL_LIMIT_SIZE" and err["error"] == "LOCAL_LIMIT_SIZE"
    assert (err["limit"], err["current"], err["adding"], err["expected"], err["unit"]) == (
        1024, 0, all_kb, all_kb, "kb",
    )
    assert err["exceeded"] == all_kb - 1024
    assert "所选章节图片共" in err["message"]
    assert "导入后项目总大小将达到" in err["message"]
    assert "超过本地单项目体积上限 1 MB（1024 KB）" in err["message"]
    assert {fid: tuple(r) for fid, r in zip(fids, file_rows(db, pid))} == before
    assert chapters_of(api, pid) == []
    assert staging_dir(api, token).exists()

    # 只选第 1 章（页 0,1，匹配占位 0,1）：0 + first_two_kb ≤ 1024 → 成功
    r = project_import(api, pid, token, {"chapterIndexes": [0]})
    assert r.status_code == 200, r.text
    assert r.json() == {"projectID": pid, "chapters": 1, "pages": 2, "message": MESSAGE_MERGE}
    assert [f["name"] for f in files_of(api, pid)] == names  # 无新建/无改名
    rows = file_rows(db, pid)
    assert rows[0]["sha256"] == hashlib.sha256(noise[0]).hexdigest()
    assert rows[1]["sha256"] == hashlib.sha256(noise[1]).hexdigest()
    for i in range(2, 6):
        assert tuple(rows[i]) == before[fids[i]]
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["project_image_count"] == 6
    assert policy["project_image_size_kb"] == first_two_kb  # 回填页计入体积；其余占位 0
    chapters = chapters_of(api, pid)
    assert len(chapters) == 1 and chapters[0]["start_file"]["id"] == fids[0]
    assert chapters[0]["seq"] == 1 and chapters[0]["custom_name"] == "一"
    # 有实图后 gate
    assert project_inspect(api, pid, book).status_code == 422


# ---------------------------------------------------------------------------
# 8. 回滚：已填占位还原 + 本次新建 file/chapter/blob 撤销；token 保留可重试
# ---------------------------------------------------------------------------
def test_merge_rollback_restores_placeholders_and_removes_created(api: Api, small_book, monkeypatch):
    project = new_project(api, "merge 回滚")
    pid = project["id"]
    db = api.app.state.db
    names = ["img0000.png", "img0001.png"]  # 匹配页 0,1；页 2..5 → 新建
    ph = insert_placeholders(api, pid, names)
    fids = [p["fid"] for p in ph]
    before_files = [tuple(r) for r in file_rows(db, pid)]
    before_sources = {fid: sources_snapshot(db, fid) for fid in fids}
    before_translations = {fid: translations_snapshot(db, fid) for fid in fids}
    before_blobs = blob_snapshot(api)
    before_objects = objects_snapshot(db)
    before_updated = int(db.query_one("SELECT updated_at FROM project WHERE pid = ?", (pid,))["updated_at"])
    assert before_blobs == [] and before_objects == {}
    before_chapter_max = ebook_import.next_page_number(names, len(names))

    body = project_inspect_ok(api, pid, small_book["data"])
    token = body["token"]
    original = ebook_import.import_image
    calls = {"n": 0}

    def flaky_import_image(db_, storage_, pid_, filename, data):
        calls["n"] += 1
        if calls["n"] == 2:  # 第 1 个新页（书页 2）成功，第 2 个新页（书页 3 / 第 4 页）失败
            return ImportOutcome(
                status="rejected", name=filename, reason="DECODE_FAILED", detail="模拟第 4 页失败"
            )
        return original(db_, storage_, pid_, filename, data)

    monkeypatch.setattr(ebook_import, "import_image", flaky_import_image)
    r = project_import(api, pid, token, {"chapterIndexes": [0, 1, 2]})
    assert r.status_code == 500, r.text
    err = r.json()
    assert err["code"] == "EBOOK_IMPORT_FAILED"
    assert "第 4 页" in err["message"] and "模拟第 4 页失败" in err["message"]
    assert calls["n"] == 2

    # —— 回滚：占位 0,1 已回填后还原；本次新建的 1 个新页删除；无章无残留 ——
    assert [tuple(r) for r in file_rows(db, pid)] == before_files
    for fid in fids:
        assert sources_snapshot(db, fid) == before_sources[fid]
        assert translations_snapshot(db, fid) == before_translations[fid]
    assert db.count("file") == 2 and db.count("chapter") == 0
    assert db.count("source") == 2 and db.count("translation") == 2
    assert objects_snapshot(db) == before_objects == {}
    assert blob_snapshot(api) == before_blobs == []
    assert int(db.query_one("SELECT updated_at FROM project WHERE pid = ?", (pid,))["updated_at"]) == before_updated
    assert staging_dir(api, token).exists()
    assert before_chapter_max == 3  # 现有名 img0000/img0001 → 新页从 0003 起

    # —— 重试成功：2 占位回填 + 4 新页（0003..0006.png）；章 3 个 2/2/2 ——
    monkeypatch.setattr(ebook_import, "import_image", original)
    r = project_import(api, pid, token, {"chapterIndexes": [0, 1, 2]})
    assert r.status_code == 200, r.text
    assert r.json() == {"projectID": pid, "chapters": 3, "pages": 6, "message": MESSAGE_MERGE}
    files = files_of(api, pid)
    assert [f["name"] for f in files] == [
        "img0000.png", "img0001.png", "0003.png", "0004.png", "0005.png", "0006.png",
    ]
    rows = file_rows(db, pid)
    assert [r["page_rank"] for r in rows] == list(range(6))
    for i in range(6):
        assert rows[i]["sha256"] == hashlib.sha256(small_book["images"][i]).hexdigest()
    chapters = chapters_of(api, pid)
    assert chapter_tuples(chapters) == [
        (1, "封面", "封面", 0, 0, 2),
        (2, "第一话", "第一话", 0, 2, 2),
        (3, "第二话", "第二话", 0, 4, 2),
    ]
    assert [c["start_file"]["id"] for c in chapters] == [rows[0]["fid"], rows[2]["fid"], rows[4]["fid"]]
    # 回填后 source/translation 仍逐列不变
    for fid in fids:
        assert sources_snapshot(db, fid) == before_sources[fid]
        assert translations_snapshot(db, fid) == before_translations[fid]
    assert db.count("image_object") == 6 and db.count("chapter") == 3
    assert not staging_dir(api, token).exists()


# ---------------------------------------------------------------------------
# 9. merge 参数校验；0 可导页；无占位项目忽略 merge 走 v2
# ---------------------------------------------------------------------------
def test_merge_options_validation_and_empty_project_ignores_merge(api: Api, small_book):
    db = api.app.state.db

    # ---- 有占位项目：非法 merge / 非法章节索引 / 0 可导页 ----
    project = new_project(api, "merge 校验")
    pid = project["id"]
    names = ["page-001.png", "page-002.png"]
    insert_placeholders(api, pid, names)
    before = [tuple(r) for r in file_rows(db, pid)]
    body = project_inspect_ok(api, pid, small_book["data"])
    token = body["token"]

    for merge, expect in (
        ("not-an-object", "merge 必须是对象"),
        (["x"], "merge 必须是对象"),
        ({"matchMode": "bogus"}, "matchMode 只能为 name 或 order"),
        ({"unmatchedPages": "maybe"}, "unmatchedPages 只能为 skip 或 import"),
    ):
        r = project_import(api, pid, token, {"chapterIndexes": [0], "merge": merge})
        assert r.status_code == 422, r.text
        e = r.json()
        assert e["code"] == "EBOOK_MERGE_INVALID" and e["error"] == "EBOOK_MERGE_INVALID"
        assert expect in e["message"]
    assert [tuple(r) for r in file_rows(db, pid)] == before and chapters_of(api, pid) == []
    assert staging_dir(api, token).exists()

    r = project_import(api, pid, token, {"chapterIndexes": []})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_CHAPTERS_REQUIRED"
    r = project_import(api, pid, token, {"chapterIndexes": [99]})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_CHAPTER_INVALID"

    # name 对不上 + skip → 0 可导页 → 422 EBOOK_NOTHING_TO_IMPORT（token 保留、无写入）
    r = project_import(
        api, pid, token,
        {"chapterIndexes": [0], "merge": {"matchMode": "name", "unmatchedPages": "skip"}},
    )
    assert r.status_code == 422, r.text
    e = r.json()
    assert e["code"] == "EBOOK_NOTHING_TO_IMPORT" and e["error"] == "EBOOK_NOTHING_TO_IMPORT"
    assert e["message"] == NOTHING_MESSAGE
    assert e["matchMode"] == "name" and e["unmatchedPages"] == "skip"
    assert e["selectedPages"] == 2 and e["matchedPages"] == 0
    assert [tuple(r) for r in file_rows(db, pid)] == before and chapters_of(api, pid) == []
    assert staging_dir(api, token).exists()

    # 同一 token 改 order+skip → 成功
    r = project_import(
        api, pid, token,
        {"chapterIndexes": [0], "merge": {"matchMode": "order", "unmatchedPages": "skip"}},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"projectID": pid, "chapters": 1, "pages": 2, "message": MESSAGE_MERGE}
    rows = file_rows(db, pid)
    assert rows[0]["sha256"] == hashlib.sha256(small_book["images"][0]).hexdigest()
    assert rows[1]["sha256"] == hashlib.sha256(small_book["images"][1]).hexdigest()
    assert not staging_dir(api, token).exists()

    # ---- 空项目（无占位）：merge 完全忽略 → 走 v2（非法 merge 也不报错）----
    empty = new_project(api, "空项目忽略 merge")
    epid = empty["id"]
    body2 = project_inspect_ok(api, epid, small_book["data"])
    r = project_import(
        api, epid, body2["token"],
        {"chapterIndexes": [0], "merge": "not-an-object"},
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"projectID": epid, "chapters": 1, "pages": 2, "message": MESSAGE_V2}
    assert [f["name"] for f in files_of(api, epid)] == ["0001.png", "0002.png"]
    assert [c["seq"] for c in chapters_of(api, epid)] == [1]


# ---------------------------------------------------------------------------
# 10. 真 EPUB + 175 个占位：导 [0,2,17] → 回填 001..017；其余占位不变
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not REAL_EPUB.is_file(), reason="真实 EPUB 素材不存在")
def test_real_epub_merge_into_placeholders(api: Api):
    db = api.app.state.db
    project = new_project(api, "真书占位合并")
    pid = project["id"]
    names = [f"{i:03d}.jpg" for i in range(1, 176)]  # 001.jpg .. 175.jpg
    ph = insert_placeholders(api, pid, names)
    fids = [p["fid"] for p in ph]
    before_rows = [tuple(r) for r in file_rows(db, pid)]
    before_sources = sources_snapshot(db, fids[0])
    before_translations = translations_snapshot(db, fids[0])

    with REAL_EPUB.open("rb") as fh:
        res = api.post(
            f"/projects/{pid}/ebooks/inspect",
            files={"file": (REAL_EPUB.name, fh, "application/epub+zip")},
        )
    assert res.status_code == 200, res.text[:400]
    body = res.json()
    ctx = body["projectContext"]
    assert body["pageCount"] == 175 and len(body["chapters"]) == 18
    assert ctx["hasImages"] is False and ctx["translationCount"] == 175
    assert ctx["translationFiles"] == names
    assert len(ctx["pageSources"]) == 175
    assert ctx["pageSources"][0] == "OEBPS/Images/embed0000_HD.jpg"
    assert len(ctx["pageSizeKb"]) == 175 and sum(ctx["pageSizeKb"]) == body["totalSizeKb"]

    token = body["token"]
    r = project_import(api, pid, token, {"chapterIndexes": [0, 2, 17]})
    assert r.status_code == 200, r.text
    assert r.json() == {"projectID": pid, "chapters": 3, "pages": 17, "message": MESSAGE_MERGE}

    # 选中章 [0,2,17] 的页 = 书页 0,1,2 + 4..16 + 174（17 页；目次=3 不在选中）
    # 文件仍是 175 个占位（fid/name 不变、无新建）；只回填这 17 个占位，其余逐列不动
    files = files_of(api, pid)
    assert [f["name"] for f in files] == names
    assert [f["id"] for f in files] == fids
    rows = file_rows(db, pid)
    filled_pages = sorted([0, 1, 2, *range(4, 17), 174])
    assert len(filled_pages) == 17
    for i, row in enumerate(rows):
        if i in filled_pages:
            assert row["sha256"] and row["file_size_kb"] > 0 and row["width"] and row["height"]
        else:
            assert tuple(row) == before_rows[i]
    assert db.count("file") == 175 and db.count("image_object") == 17
    assert db.count("source") == 175 and db.count("translation") == 175
    assert sources_snapshot(db, fids[0]) == before_sources
    assert translations_snapshot(db, fids[0]) == before_translations

    # 锚点 = 表紙(书页0)、第71話(书页4)、奥付(书页174) 对应的占位 fid
    chapters = chapters_of(api, pid)
    assert [(c["seq"], c["custom_name"], c["start_page_index"]) for c in chapters] == [
        (1, "表紙", 0),
        (2, "第71話　まひろと自撮りブーム", 4),
        (3, "奥付", 174),
    ]
    assert [c["start_file"]["id"] for c in chapters] == [fids[0], fids[4], fids[174]]
    # 既有锚点语义（与 ebook-web 确认一致）：区间 = 锚点 → 下一锚点 / 项目末尾图片数。
    # 175 个占位都还在页序里 → 表紙 [0,4)=4（含未选中的目次占位）、第71話 [4,174)=170、奥付 [174,175)=1。
    assert [c["page_count"] for c in chapters] == [4, 170, 1]
    # 回填后的占位真图可读（奥付 = 书页 174）
    img = api.get(f"/workspace/files/{fids[174]}/image")
    assert img.status_code == 200 and len(img.content) > 1000
    assert not staging_dir(api, token).exists()

    # 已有实图 → 再 inspect 即 gate
    rr = project_inspect(api, pid, b"x", "x.txt", "text/plain")
    assert rr.status_code == 422 and rr.json()["code"] == "EBOOK_PROJECT_HAS_IMAGES"
