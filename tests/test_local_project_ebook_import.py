"""客户端本地电子书「导入到已有项目」（task-197）测试 —— task-201 起按新语义更新。

task-201 新规则改变了「已有项目」的适用范围：
* **有真实图片后被 gate 禁止**（`EBOOK_PROJECT_HAS_IMAGES`）：旧 task-197 里「已有实图项目再追加
  导入」的场景被新规则取代 → 改为 gate 测试；「已有项目」现在只能是 **Labelplus 译文占位项目**
  （占位 file：sha256 NULL / file_size_kb 0）或空项目。
* 占位项目的合并导入（name/order、skip/import、占位回填、合并限额、回滚）详见
  `test_local_project_ebook_merge.py`；本文件保留 task-197 的基础契约 + 新 gate/占位限额/回滚。

覆盖：
* project inspect 与 team 同形（+ `projectContext`）、token meta `scope/projectID`、`sizeKb`/
  `totalSizeKb`；项目不存在 404、非法 pid 400；
* 空项目（无占位）→ v2 导入 2 章 → 0001..、seq 1..2；成功后 gate（有实图禁止再导）；
* gate：有实图项目 inspect/import 422 `EBOOK_PROJECT_HAS_IMAGES`（中文）；坏文件也先 gate；
  DELETE 不受限；
* 占位项目：seq 接续只看 AUTO（COVER 不参与）；合并限额（页数只加新页/含占位 current；
  大小含匹配回填页）；回滚恢复占位（fill 失败）；token scope / 跨项目 / 过期 / DELETE 幂等；
* 坏文件 / 上传上限（EPUB & PDF）；
* 真 EPUB：空项目 175 页/18 章 → 导 [0,2,17]（17 页/3 章）；再 inspect/import → gate 422。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import httpx
import pytest

from moeflow_client import ebook_import
from moeflow_client.db import now_ms
from moeflow_client.ids import PREFIX_CHAPTER, is_local_id, new_id

# 复用 task-190 的测试脚手架（同 tests/ 目录，pytest 可直接 import）
from test_local_ebook_import import (  # noqa: E402, F401
    Api,
    api,
    app,
    build_epub,
    build_pdf,
    create_source,
    create_translation,
    import_ebook,
    inspect_ok,
    inspect_upload,
    make_noise_png,
    make_png,
    set_selected,
    small_book,
)
from test_local_project_ebook_merge import (  # noqa: E402
    blob_snapshot,
    file_rows,
    insert_placeholders,
    objects_snapshot,
    sources_snapshot,
    translations_snapshot,
)

V1 = "/local/v1"
TEAM = "local-team"
REAL_EPUB = Path(os.environ.get("MOEFLOW_REAL_EPUB", str(Path(__file__).resolve().parent / "fixtures" / "sample.epub")))
MESSAGE_V2 = "导入成功，已追加到项目"
MESSAGE_MERGE = "导入成功，已合并译文并追加图片"
GATE = "EBOOK_PROJECT_HAS_IMAGES"


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def new_project(
    api: Api, name: str = "已有项目", *, targets: list[str] | None = None, source: str = "ja"
) -> dict:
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


def project_inspect_ok(
    api: Api, pid: str, data: bytes, filename: str = "book.epub", content_type: str = "application/epub+zip"
) -> dict:
    res = project_inspect(api, pid, data, filename, content_type)
    assert res.status_code == 200, res.text
    return res.json()


def project_import(
    api: Api, pid: str, token: str, payload: dict | None = None
) -> httpx.Response:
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


def insert_chapter(
    db,
    *,
    pid: str,
    fid: str,
    seq: int = 1,
    chapter_type: int = 0,
    custom_name: str = "已有章节",
) -> str:
    """直接写一条 chapter（本地暂无章节写接口；模拟「已有项目里已有章节」）。"""
    chapter_id = new_id(PREFIX_CHAPTER)
    ts = now_ms()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO chapter(chapter_id, project_id, type, seq, custom_name, start_file_id, thumbnail, "
            "create_time, edit_time, dirty) VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, 1)",
            (chapter_id, pid, chapter_type, seq, custom_name, fid, ts, ts),
        )
    return chapter_id


def staging_dir(api: Api, token: str) -> Path:
    return Path(api.app.state.settings.data_dir) / "ebooks_tmp" / token


def _all_staging_entries(api: Api) -> list[Path]:
    root = Path(api.app.state.settings.data_dir) / "ebooks_tmp"
    if not root.exists():
        return []
    return [p for p in root.iterdir() if p.is_dir()]


def _kb_of(images: list[bytes]) -> int:
    return sum((len(img) + 1023) // 1024 for img in images)


# ---------------------------------------------------------------------------
# 1. project inspect：同 team 形状（+ projectContext）+ token scope + sizeKb
# ---------------------------------------------------------------------------
def test_project_inspect_same_payload_and_token_scope(api: Api, small_book):
    project = new_project(api, "项目A")
    pid = project["id"]

    team_body = inspect_ok(api, small_book["data"])
    res = project_inspect(api, pid, small_book["data"])
    assert res.status_code == 200, res.text
    body = res.json()

    # 与 team inspect 同形，仅多 projectContext（task-201；team 不带）
    assert set(body) == set(team_body) | {"projectContext"}
    assert "projectContext" not in team_body
    assert set(body["chapters"][0]) == set(team_body["chapters"][0])
    assert body["kind"] == "epub" and body["pageCount"] == 6
    assert len(body["chapters"]) == 3
    assert body["title"] == team_body["title"] and body["author"] == team_body["author"]
    assert body["totalBytes"] == team_body["totalBytes"]
    assert body["sourceBytes"] == team_body["sourceBytes"] == len(small_book["data"])
    assert body["limits"] == team_body["limits"]
    assert body["limits"]["uploadOriginalExempt"] is False
    assert body["defaultTargetLanguages"] == ["zh-CN", "zh-TW"]
    assert len(body["token"]) == 32

    # additive sizeKb：逐页 ceil(bytes/1024) 之和（与 file_size_kb 同口径）
    assert all(isinstance(c["sizeKb"], int) for c in body["chapters"])
    assert [c["sizeKb"] for c in body["chapters"]] == [
        _kb_of(small_book["images"][0:2]),
        _kb_of(small_book["images"][2:4]),
        _kb_of(small_book["images"][4:6]),
    ]
    assert sum(c["sizeKb"] for c in body["chapters"]) == _kb_of(small_book["images"])
    assert body["totalSizeKb"] == _kb_of(small_book["images"]) == team_body["totalSizeKb"]
    assert sum(c["bytes"] for c in body["chapters"]) == body["totalBytes"]

    # projectContext（空项目）：translationCount 0；pageSources/pageSizeKb 与页数等长
    ctx = body["projectContext"]
    assert set(ctx) == {"hasImages", "translationCount", "translationFiles", "pageSources", "pageSizeKb"}
    assert ctx["hasImages"] is False
    assert ctx["translationCount"] == 0 and ctx["translationFiles"] == []
    assert ctx["pageSources"] == [f"OEBPS/Images/img{i:04d}.png" for i in range(6)]
    assert ctx["pageSizeKb"] == [_kb_of([img]) for img in small_book["images"]]
    assert len(ctx["pageSources"]) == len(ctx["pageSizeKb"]) == body["pageCount"] == 6
    assert sum(ctx["pageSizeKb"]) == body["totalSizeKb"] == 6

    # token meta：scope=project + projectID
    meta = json.loads((staging_dir(api, body["token"]) / "meta.json").read_text(encoding="utf-8"))
    assert meta["scope"] == "project" and meta["projectID"] == pid
    team_meta = json.loads((staging_dir(api, team_body["token"]) / "meta.json").read_text(encoding="utf-8"))
    assert team_meta["scope"] == "team" and "projectID" not in team_meta

    # inspect 不写项目数据
    assert files_of(api, pid) == [] and chapters_of(api, pid) == []

    # DELETE 幂等（各自入口）
    d = project_delete(api, pid, body["token"])
    assert d.status_code == 200 and d.json() == {"message": "已清理", "removed": True}
    assert not staging_dir(api, body["token"]).exists()
    d = project_delete(api, pid, body["token"])
    assert d.status_code == 200 and d.json() == {"message": "已清理", "removed": False}
    td = api.delete(f"/teams/{TEAM}/ebooks/{team_body['token']}")
    assert td.status_code == 200 and td.json()["removed"] is True


# ---------------------------------------------------------------------------
# 2. 空项目（无占位）→ v2：inspect → import 2 章 → 0001.. 文件 + seq 1..2；成功后 gate
# ---------------------------------------------------------------------------
def test_import_into_empty_project_two_chapters(api: Api, small_book):
    project = new_project(api, "空项目")
    pid = project["id"]
    body = project_inspect_ok(api, pid, small_book["data"])
    assert body["limits"]["maxPagesPerProject"] == 1000
    assert body["projectContext"]["translationCount"] == 0

    res = project_import(api, pid, body["token"], {"chapterIndexes": [0, 2]})
    assert res.status_code == 200, res.text
    got = res.json()
    assert got == {
        "projectID": pid,
        "chapters": 2,
        "pages": 4,
        "message": MESSAGE_V2,
    }
    assert "projectSetID" not in got

    # 项目属性不变；没有新建项目
    all_projects = api.get("/user/projects").json()
    assert [p["id"] for p in all_projects] == [pid]
    after = api.get(f"/projects/{pid}").json()
    assert after["name"] == "空项目"
    assert after["source_language"]["code"] == "ja"
    assert after["target_languages"] == ["zh-CN"]

    # 文件：空项目 → 0001..0004；page_rank 0..3；顺序 append
    files = files_of(api, pid)
    assert [f["name"] for f in files] == ["0001.png", "0002.png", "0003.png", "0004.png"]
    db = api.app.state.db
    rows = db.query_all(
        "SELECT fid, name, page_rank, file_size_kb, type FROM file WHERE pid = ? ORDER BY page_rank", (pid,)
    )
    assert [r["page_rank"] for r in rows] == [0, 1, 2, 3]
    assert [r["fid"] for r in rows] == [f["id"] for f in files]
    assert all(r["type"] == 2 for r in rows)
    selected_pages = small_book["images"][0:2] + small_book["images"][4:6]
    assert [int(r["file_size_kb"]) for r in rows] == [(len(img) + 1023) // 1024 for img in selected_pages]

    # 章节：只选中章；seq 1..2；= 章标题；锚点=各章第一页
    chapters = chapters_of(api, pid)
    assert chapter_tuples(chapters) == [
        (1, "封面", "封面", 0, 0, 2),
        (2, "第二话", "第二话", 0, 2, 2),
    ]
    assert all(is_local_id(c["id"], "c") for c in chapters)
    assert chapters[0]["start_file"] == {"id": files[0]["id"], "name": "0001.png"}
    assert chapters[1]["start_file"] == {"id": files[2]["id"], "name": "0003.png"}
    assert chapters[0]["start_file_id"] == files[0]["id"]
    assert chapters[1]["start_page_index"] == 2 and chapters[1]["page_count"] == 2

    # 进度可读
    prog = api.get(f"/projects/{pid}/chapters/progress").json()
    assert prog["target_id"] == "zh-CN"
    assert [p["page_count"] for p in prog["data"]] == [2, 2]
    assert [p["start_page_index"] for p in prog["data"]] == [0, 2]
    assert [p["page_states"] for p in prog["data"]] == [[0, 0], [0, 0]]

    # upload-policy 反映当前用量
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["project_image_count"] == 4
    assert policy["project_image_size_kb"] == sum(int(r["file_size_kb"]) for r in rows)

    # 成功即删 token 暂存；有实图后 inspect / import 均 gate 422（gate 先于 token → 已消费 token 也 422）
    assert not staging_dir(api, body["token"]).exists()
    again = project_inspect(api, pid, small_book["data"])
    assert again.status_code == 422 and again.json()["code"] == GATE
    assert again.json()["message"] == "当前项目已有图片，不能使用 EPUB / PDF 导入"
    again = project_import(api, pid, body["token"], {"chapterIndexes": [0]})
    assert again.status_code == 422 and again.json()["code"] == GATE
    # DELETE 不受 gate 影响（token 已消费 → removed=false 幂等）
    assert project_delete(api, pid, body["token"]).json() == {"message": "已清理", "removed": False}


# ---------------------------------------------------------------------------
# 3. gate：已有真实图片（sha256 / file_size_kb>0）→ inspect/import 422；数据不动
# ---------------------------------------------------------------------------
def test_gate_blocks_existing_real_image_project(api: Api, small_book):
    project = new_project(api, "已有三页")
    pid = project["id"]
    db = api.app.state.db
    # 先签一个 project token（此时项目为空 → 允许 inspect）
    token = project_inspect_ok(api, pid, small_book["data"])["token"]
    # 上传 3 张真实图片（旧 task-197「已有实图再追加导入」场景，task-201 起被 gate 禁止）
    old_files = [
        upload_page(api, pid, f"a0{i}.png", make_png(48, 36, (i * 10, 200, 50))) for i in (1, 2, 3)
    ]
    before_files = [f["id"] for f in files_of(api, pid)]
    assert before_files == [f["id"] for f in old_files]
    before_chapter_rows = [tuple(r) for r in db.query_all("SELECT * FROM chapter WHERE project_id = ?", (pid,))]

    # inspect（含坏文件）→ 422 gate（在解析之前）
    for payload, name, mime in (
        (small_book["data"], "book.epub", "application/epub+zip"),
        (b"hello", "x.txt", "text/plain"),
    ):
        r = project_inspect(api, pid, payload, name, mime)
        assert r.status_code == 422, r.text
        err = r.json()
        assert err["code"] == GATE and err["error"] == GATE
        assert err["message"] == "当前项目已有图片，不能使用 EPUB / PDF 导入"
    # import → 422 gate（先前签发的有效 token 也一样；gate 先于 token 校验）
    r = project_import(api, pid, token, {"chapterIndexes": [0]})
    assert r.status_code == 422 and r.json()["code"] == GATE
    # 未改动任何数据；token 仍保留；DELETE 不受 gate 影响
    assert [f["id"] for f in files_of(api, pid)] == before_files
    assert [tuple(r) for r in db.query_all("SELECT * FROM chapter WHERE project_id = ?", (pid,))] == before_chapter_rows
    assert chapters_of(api, pid) == []
    assert staging_dir(api, token).exists()
    assert project_delete(api, pid, token).json() == {"message": "已清理", "removed": True}


def test_seq_continues_only_from_auto_chapters(api: Api, small_book):
    """占位项目合并：seq 取号只看 AUTO（type=0）最大 seq；其它类型（COVER 等）不参与。"""
    project = new_project(api, "类型取号")
    pid = project["id"]
    db = api.app.state.db
    ph = insert_placeholders(api, pid, ["front.jpg", "back.jpg"])  # 与书页名/数字都不匹配
    fids = [p["fid"] for p in ph]
    before_rows = [tuple(r) for r in file_rows(db, pid)]
    # 已有 AUTO seq=5（非连续也接续到 6）；COVER（type=2）seq=9 **不应**影响取号
    auto_cid = insert_chapter(db, pid=pid, fid=fids[0], seq=5, custom_name="旧 AUTO")
    cover_cid = insert_chapter(
        db, pid=pid, fid=fids[1], seq=9, chapter_type=2, custom_name="旧封面"
    )
    before_auto = tuple(db.query_one("SELECT * FROM chapter WHERE chapter_id = ?", (auto_cid,)))
    before_cover = tuple(db.query_one("SELECT * FROM chapter WHERE chapter_id = ?", (cover_cid,)))

    body = project_inspect_ok(api, pid, small_book["data"])
    res = project_import(api, pid, body["token"], {"chapterIndexes": [0]})
    assert res.status_code == 200, res.text
    assert res.json() == {"projectID": pid, "chapters": 1, "pages": 2, "message": MESSAGE_MERGE}
    chapters = chapters_of(api, pid)
    assert [(c["id"], c["seq"], c["custom_name"], c["type"]) for c in chapters] == [
        (auto_cid, 5, "旧 AUTO", 0),
        (cover_cid, 9, "旧封面", 2),
        (chapters[2]["id"], 6, "封面", 0),
    ]
    assert chapter_tuples(chapters) == [
        (5, "旧 AUTO", "旧 AUTO", 0, 0, 1),   # 锚点占位0 → 下一锚点占位1
        (9, "旧封面", "旧封面", 2, 1, 1),     # 锚点占位1 → 下一锚点新页2
        (6, "封面", "封面", 0, 2, 2),         # 新 AUTO；锚点=新页（project index 2）
    ]
    assert chapters[2]["seq"] == 6  # max AUTO seq(5)+1；不是 max(all)=9+1
    assert chapters[2]["start_page_index"] == 2 and chapters[2]["page_count"] == 2
    assert chapters[2]["start_file"]["id"] == files_of(api, pid)[2]["id"]
    # 旧章、旧占位原样；未匹配页（2 页）新建为 0003/0004.png（既有名 front/back 无数字 → count+1）
    assert tuple(db.query_one("SELECT * FROM chapter WHERE chapter_id = ?", (auto_cid,))) == before_auto
    assert tuple(db.query_one("SELECT * FROM chapter WHERE chapter_id = ?", (cover_cid,))) == before_cover
    rows = file_rows(db, pid)
    assert [r["name"] for r in rows] == ["front.jpg", "back.jpg", "0003.png", "0004.png"]
    assert [tuple(rows[i]) for i in range(2)] == [before_rows[0], before_rows[1]]
    assert rows[2]["sha256"] == hashlib.sha256(small_book["images"][0]).hexdigest()
    assert rows[3]["sha256"] == hashlib.sha256(small_book["images"][1]).hexdigest()


# ---------------------------------------------------------------------------
# 4. 限额（合并口径）：页数只加新页（current 含占位；回填不新增页）；== 上限允许
# ---------------------------------------------------------------------------
def test_project_limits_pages_current_plus_adding(api: Api, small_book):
    put = api.put("/limits", json={"max_pages_per_project": 5, "max_project_size_mb": 2048})
    assert put.status_code == 200, put.text
    project = new_project(api, "页数限额")
    pid = project["id"]
    db = api.app.state.db
    ph = insert_placeholders(api, pid, ["001.jpg", "002.jpg"])  # 匹配书页 0,1
    fids = [p["fid"] for p in ph]
    before = {fid: tuple(r) for fid, r in zip(fids, file_rows(db, pid))}
    assert db.count("file") == 2 and db.count("chapter") == 0

    body = project_inspect_ok(api, pid, small_book["data"])
    assert body["limits"]["maxPagesPerProject"] == 5
    assert body["projectContext"]["translationCount"] == 2
    assert sum(c["sizeKb"] for c in body["chapters"]) == _kb_of(small_book["images"])

    # ① 当前 2 个占位 + 新增 4 页（匹配 2 页回填不算新页）= 6 > 5 → LOCAL_LIMIT_PAGES；
    #    不落库、token 保留；adding = 新增页数（不是选中页数 6）
    res = project_import(api, pid, body["token"], {"chapterIndexes": [0, 1, 2]})
    assert res.status_code == 422, res.text
    err = res.json()
    assert err["code"] == "LOCAL_LIMIT_PAGES" and err["error"] == "LOCAL_LIMIT_PAGES"
    assert (err["limit"], err["current"], err["adding"], err["expected"], err["exceeded"], err["unit"]) == (
        5, 2, 4, 6, 1, "page",
    )
    assert "导入后项目将达到 6 页" in err["message"]
    assert "超过本地单项目页数上限 5 页" in err["message"]
    assert "超出 1 页" in err["message"] and "本次新增 4 页" in err["message"]
    assert {fid: tuple(r) for fid, r in zip(fids, file_rows(db, pid))} == before
    assert db.count("file") == 2 and db.count("chapter") == 0
    assert staging_dir(api, body["token"]).exists()
    assert api.get(f"/projects/{pid}/upload-policy").json()["project_image_count"] == 2

    # ② 上限调到 6：2 占位 + 4 新页 = 6 == 上限 → 允许（只 > 才拒）
    put = api.put("/limits", json={"max_pages_per_project": 6, "max_project_size_mb": 2048})
    assert put.status_code == 200, put.text
    ok = project_import(api, pid, body["token"], {"chapterIndexes": [0, 1, 2]})
    assert ok.status_code == 200, ok.text
    assert ok.json() == {"projectID": pid, "chapters": 3, "pages": 6, "message": MESSAGE_MERGE}
    files = files_of(api, pid)
    assert [f["name"] for f in files] == ["001.jpg", "002.jpg", "0003.png", "0004.png", "0005.png", "0006.png"]
    rows = file_rows(db, pid)
    assert [r["page_rank"] for r in rows] == list(range(6))
    assert [r["fid"] for r in rows[:2]] == fids  # 占位回填、fid 保留
    assert chapter_tuples(chapters_of(api, pid)) == [
        (1, "封面", "封面", 0, 0, 2),
        (2, "第一话", "第一话", 0, 2, 2),
        (3, "第二话", "第二话", 0, 4, 2),
    ]
    assert not staging_dir(api, body["token"]).exists()
    # ③ 成功后项目已有实图 → 再 inspect/import 即 gate
    assert project_inspect(api, pid, small_book["data"]).status_code == 422


def test_project_limits_size_current_plus_adding(api: Api, small_book):
    """体积超限（合并口径）：current_kb=Σ已用 + 全部导入页 ceil（含回填占位页）。"""
    noise = [make_noise_png() for _ in range(6)]
    book = build_epub(noise, [(0, "一"), (2, "二"), (4, "三")], title="噪声书")
    first_two_kb = _kb_of(noise[0:2])
    all_kb = _kb_of(noise)
    assert first_two_kb < 1024, "测试素材应能单独一章通过 1MB 上限"
    assert all_kb > 1024, "全选 6 页应超过 1MB 上限"
    put = api.put("/limits", json={"max_pages_per_project": 100, "max_project_size_mb": 1})
    assert put.status_code == 200, put.text

    project = new_project(api, "体积限额")
    pid = project["id"]
    db = api.app.state.db
    ph = insert_placeholders(api, pid, ["001.jpg", "002.jpg"])  # 匹配书页 0,1
    fids = [p["fid"] for p in ph]
    before = {fid: tuple(r) for fid, r in zip(fids, file_rows(db, pid))}
    body = project_inspect_ok(api, pid, book)
    assert body["limits"]["maxProjectSizeKb"] == 1024
    assert body["limits"]["maxProjectSizeMb"] == "1 MB"
    # pageSizeKb 逐页 ceil；Σ == totalSizeKb == adding（全选）
    assert body["projectContext"]["pageSizeKb"] == [_kb_of([img]) for img in noise]
    assert sum(body["projectContext"]["pageSizeKb"]) == body["totalSizeKb"] == all_kb
    assert [c["sizeKb"] for c in body["chapters"]] == [
        _kb_of(noise[0:2]), _kb_of(noise[2:4]), _kb_of(noise[4:6]),
    ]

    # ① 当前 0 + 全选 6 页（2 匹配回填 + 4 新建）→ 0 + all_kb > 1024 → LOCAL_LIMIT_SIZE
    res = project_import(api, pid, body["token"], {"chapterIndexes": [0, 1, 2]})
    assert res.status_code == 422, res.text
    err = res.json()
    assert err["code"] == "LOCAL_LIMIT_SIZE" and err["error"] == "LOCAL_LIMIT_SIZE"
    assert (err["limit"], err["current"], err["adding"], err["expected"], err["unit"]) == (
        1024, 0, all_kb, all_kb, "kb",
    )
    assert err["exceeded"] == all_kb - 1024
    assert "所选章节图片共" in err["message"]
    assert "导入后项目总大小将达到" in err["message"]
    assert "超过本地单项目体积上限 1 MB（1024 KB）" in err["message"]
    assert "超出" in err["message"]
    assert {fid: tuple(r) for fid, r in zip(fids, file_rows(db, pid))} == before
    assert db.count("file") == 2 and db.count("chapter") == 0
    assert staging_dir(api, body["token"]).exists()

    # ② 只选第 1 章（2 页都匹配占位 → 回填）：0 + first_two_kb ≤ 1024 → 成功（无新页/无新名）
    ok = project_import(api, pid, body["token"], {"chapterIndexes": [0]})
    assert ok.status_code == 200, ok.text
    assert ok.json() == {"projectID": pid, "chapters": 1, "pages": 2, "message": MESSAGE_MERGE}
    files = files_of(api, pid)
    assert [f["name"] for f in files] == ["001.jpg", "002.jpg"]  # 未新建、未改名
    rows = file_rows(db, pid)
    assert rows[0]["sha256"] == hashlib.sha256(noise[0]).hexdigest()
    assert rows[1]["sha256"] == hashlib.sha256(noise[1]).hexdigest()
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["project_image_count"] == 2
    assert policy["project_image_size_kb"] == first_two_kb  # 回填页计入体积
    # 锚点=占位 0；章区间到项目末尾（2 个占位）→ 2 页
    assert chapter_tuples(chapters_of(api, pid)) == [(1, "一", "一", 0, 0, 2)]
    assert not staging_dir(api, body["token"]).exists()
    # ③ 已实图 → gate
    assert project_inspect(api, pid, book).status_code == 422


# ---------------------------------------------------------------------------
# 5. 回滚：占位回填中途失败 → 已填占位还原、无残留；token 可重试
# ---------------------------------------------------------------------------
def test_project_import_rollback_only_new(api: Api, small_book, monkeypatch):
    """填第 2 个占位失败 → 第 1 个已填占位必须还原为占位态；sources/translations 不动。"""
    project = new_project(api, "回滚测试")
    pid = project["id"]
    db = api.app.state.db
    names = [f"{i:03d}.jpg" for i in range(1, 7)]  # 6 个占位全匹配 6 页
    ph = insert_placeholders(api, pid, names)
    fids = [p["fid"] for p in ph]
    before_files = [tuple(r) for r in file_rows(db, pid)]
    before_sources = {fid: sources_snapshot(db, fid) for fid in fids}
    before_translations = {fid: translations_snapshot(db, fid) for fid in fids}
    before_blobs = blob_snapshot(api)
    before_objects = objects_snapshot(db)
    before_updated = int(db.query_one("SELECT updated_at FROM project WHERE pid = ?", (pid,))["updated_at"])
    assert before_blobs == [] and before_objects == {}

    body = project_inspect_ok(api, pid, small_book["data"])
    token = body["token"]
    original = ebook_import._fill_placeholder_file
    calls = {"n": 0}

    def flaky_fill(db_, storage_, *, fid, data, info, ts):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ebook_import.EbookError(500, "EBOOK_IMPORT_FAILED", "模拟占位回填失败")
        return original(db_, storage_, fid=fid, data=data, info=info, ts=ts)

    monkeypatch.setattr(ebook_import, "_fill_placeholder_file", flaky_fill)
    res = project_import(api, pid, token, {"chapterIndexes": [0, 1, 2]})
    assert res.status_code == 500, res.text
    err = res.json()
    assert err["code"] == "EBOOK_IMPORT_FAILED"
    assert "模拟占位回填失败" in err["message"]
    assert calls["n"] == 2

    # —— 已填的第 1 个占位还原；全部占位逐列回到最初；无 object/blob/chapter 残留 ——
    assert [tuple(r) for r in file_rows(db, pid)] == before_files
    for fid in fids:
        assert sources_snapshot(db, fid) == before_sources[fid]
        assert translations_snapshot(db, fid) == before_translations[fid]
    assert db.count("file") == 6 and db.count("chapter") == 0
    assert db.count("source") == 6 and db.count("translation") == 6
    assert objects_snapshot(db) == before_objects == {}
    assert blob_snapshot(api) == before_blobs == []
    assert int(db.query_one("SELECT updated_at FROM project WHERE pid = ?", (pid,))["updated_at"]) == before_updated
    # 失败保留 token
    assert staging_dir(api, token).exists()

    # —— 恢复后重试成功：6 个占位全部回填，章节 2/2/2 ——
    monkeypatch.setattr(ebook_import, "_fill_placeholder_file", original)
    retry = project_import(api, pid, token, {"chapterIndexes": [0, 1, 2]})
    assert retry.status_code == 200, retry.text
    assert retry.json() == {"projectID": pid, "chapters": 3, "pages": 6, "message": MESSAGE_MERGE}
    rows = file_rows(db, pid)
    assert [r["name"] for r in rows] == names and [r["fid"] for r in rows] == fids
    for i, row in enumerate(rows):
        assert row["sha256"] == hashlib.sha256(small_book["images"][i]).hexdigest()
    for fid in fids:
        assert sources_snapshot(db, fid) == before_sources[fid]
        assert translations_snapshot(db, fid) == before_translations[fid]
    assert chapter_tuples(chapters_of(api, pid)) == [
        (1, "封面", "封面", 0, 0, 2),
        (2, "第一话", "第一话", 0, 2, 2),
        (3, "第二话", "第二话", 0, 4, 2),
    ]
    assert [c["start_file"]["id"] for c in chapters_of(api, pid)] == [fids[0], fids[2], fids[4]]
    assert db.count("file") == 6 and db.count("chapter") == 3
    assert not staging_dir(api, token).exists()


# ---------------------------------------------------------------------------
# 6. token scope / 跨项目 / 校验 / 过期 / DELETE 幂等 / 忽略多余字段
# ---------------------------------------------------------------------------
def test_project_import_scope_validation_and_delete(api: Api, small_book):
    a = new_project(api, "项目A")
    b = new_project(api, "项目B")
    pida, pidb = a["id"], b["id"]

    # ---- token 属于 A：不能导进 B ----
    body = project_inspect_ok(api, pida, small_book["data"])
    token_a = body["token"]
    res = project_import(api, pidb, token_a, {"chapterIndexes": [0]})
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "EBOOK_TOKEN_SCOPE_MISMATCH"
    assert "不属于当前项目" in res.json()["message"]
    assert files_of(api, pidb) == [] and chapters_of(api, pidb) == []
    assert staging_dir(api, token_a).exists()
    # 用 A 自己的入口仍可用（章节校验错误不消费 token）
    r = project_import(api, pida, token_a, {"chapterIndexes": []})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_CHAPTERS_REQUIRED"
    r = project_import(api, pida, token_a, {"chapterIndexes": [99]})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_CHAPTER_INVALID"
    assert r.json()["chapterIndex"] == 99 and r.json()["chapterCount"] == 3
    r = project_import(api, pida, token_a, {"chapterIndexes": [-1]})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_CHAPTER_INVALID"
    assert files_of(api, pida) == []
    # 多余字段忽略（name/targetLanguage/projectSetID/intro 都不生效）；空项目 → v2
    r = project_import(
        api,
        pida,
        token_a,
        {
            "chapterIndexes": [0],
            "name": "不应改名",
            "targetLanguage": "xx-YY",
            "projectSetID": "nope",
            "intro": "不应写简介",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["projectID"] == pida
    assert r.json()["chapters"] == 1 and r.json()["pages"] == 2
    assert r.json()["message"] == MESSAGE_V2
    after_a = api.get(f"/projects/{pida}").json()
    assert after_a["name"] == "项目A" and after_a["intro"] == ""
    assert after_a["target_languages"] == ["zh-CN"] and after_a["source_language"]["code"] == "ja"
    assert not staging_dir(api, token_a).exists()

    # ---- A 已有实图：再 inspect/import 均 gate 422（先于 token）；DELETE 不受限 ----
    r = project_inspect(api, pida, small_book["data"])
    assert r.status_code == 422 and r.json()["code"] == GATE
    for tok in (token_a, "0" * 32):
        r = project_import(api, pida, tok, {"chapterIndexes": [0]})
        assert r.status_code == 422 and r.json()["code"] == GATE
    assert project_delete(api, pida, token_a).json() == {"message": "已清理", "removed": False}
    assert project_delete(api, pidb, token_a).json() == {"message": "已清理", "removed": False}  # token 已不存在

    # ---- DELETE 归属：B 的活 token 不能从 A / team 入口删；B 入口可以；幂等 ----
    token_del = project_inspect_ok(api, pidb, small_book["data"])["token"]
    r = project_delete(api, pida, token_del)
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_TOKEN_SCOPE_MISMATCH"
    assert staging_dir(api, token_del).exists()
    r = api.delete(f"/teams/{TEAM}/ebooks/{token_del}")
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_TOKEN_SCOPE_MISMATCH"
    assert staging_dir(api, token_del).exists()
    r = project_delete(api, pidb, token_del)
    assert r.status_code == 200 and r.json() == {"message": "已清理", "removed": True}
    assert not staging_dir(api, token_del).exists()
    r = project_delete(api, pidb, token_del)
    assert r.status_code == 200 and r.json() == {"message": "已清理", "removed": False}

    # ---- team token ↔ project（C = 空项目） ----
    c = new_project(api, "项目C")
    pidc = c["id"]
    team_body = inspect_ok(api, small_book["data"])
    token_team = team_body["token"]
    r = project_import(api, pidc, token_team, {"chapterIndexes": [0]})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_TOKEN_SCOPE_MISMATCH"
    assert "用于新建项目" in r.json()["message"]
    assert files_of(api, pidc) == [] and staging_dir(api, token_team).exists()
    # team token 从 project DELETE 入口也不能删
    r = project_delete(api, pidc, token_team)
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_TOKEN_SCOPE_MISMATCH"
    # team 入口仍可用 → 正常新建项目
    r = import_ebook(api, token_team, {"chapterIndexes": [0]})
    assert r.status_code == 200, r.text
    assert r.json()["projectID"] not in (pida, pidb, pidc)

    # ---- project token → team import 入口 / team DELETE 入口：拒绝 ----
    token_p = project_inspect_ok(api, pidc, small_book["data"])["token"]
    before_projects = len(api.get("/user/projects").json())
    r = import_ebook(api, token_p, {"chapterIndexes": [0]})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_TOKEN_SCOPE_MISMATCH"
    assert len(api.get("/user/projects").json()) == before_projects
    assert staging_dir(api, token_p).exists()
    r = api.delete(f"/teams/{TEAM}/ebooks/{token_p}")
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_TOKEN_SCOPE_MISMATCH"
    assert staging_dir(api, token_p).exists()
    r = project_delete(api, pidc, token_p)
    assert r.status_code == 200 and r.json()["removed"] is True

    # ---- 未知 / 畸形 token（C 仍为空项目，允许 gate 通过后 404） ----
    for bad_token in ("0" * 32, "not-a-token", "A" * 32):
        r = project_import(api, pidc, bad_token, {"chapterIndexes": [0]})
        assert r.status_code == 404 and r.json()["code"] == "EBOOK_NOT_FOUND"
        r = project_delete(api, pidc, bad_token)
        assert r.status_code == 200 and r.json() == {"message": "已清理", "removed": False}

    # ---- 过期 token（TTL 2h）→ 410，目录清理 ----
    expired = project_inspect_ok(api, pidc, small_book["data"])
    meta_path = staging_dir(api, expired["token"]) / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["scope"] == "project" and meta["projectID"] == pidc
    assert meta["expiresAt"] - meta["createdAt"] == ebook_import.EBOOK_TOKEN_TTL_MS
    meta["expiresAt"] = 1
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    r = project_import(api, pidc, expired["token"], {"chapterIndexes": [0]})
    assert r.status_code == 410 and r.json()["code"] == "EBOOK_EXPIRED"
    assert not staging_dir(api, expired["token"]).exists()

    # ---- 项目不存在 / 非法 pid ----
    missing = new_id("p")
    r = project_inspect(api, missing, small_book["data"])
    assert r.status_code == 404 and r.json()["code"] == "PROJECT_NOT_FOUND"
    r = project_import(api, missing, "0" * 32, {"chapterIndexes": [0]})
    assert r.status_code == 404 and r.json()["code"] == "PROJECT_NOT_FOUND"
    r = project_delete(api, missing, "0" * 32)
    assert r.status_code == 404 and r.json()["code"] == "PROJECT_NOT_FOUND"
    r = project_inspect(api, "65f0123456789abcdef01234", small_book["data"])
    assert r.status_code == 400 and r.json()["code"] == "LOCAL_ID_INVALID"

    # B 始终没被改动（B 全程只有占位？不：B 空）；临时目录清空
    assert files_of(api, pidb) == [] and chapters_of(api, pidb) == []
    assert _all_staging_entries(api) == []


# ---------------------------------------------------------------------------
# 7. project inspect 的坏文件 / 上传上限（PDF 与 EPUB 同入口同上限）
# ---------------------------------------------------------------------------
def test_project_inspect_bad_files_and_upload_cap(api: Api, monkeypatch):
    project = new_project(api, "坏文件测试")
    pid = project["id"]

    # 缺 multipart file 字段
    r = api.post(f"/projects/{pid}/ebooks/inspect", data={"x": "1"})
    assert r.status_code == 422 and r.json()["code"] == "EBOOK_FILE_REQUIRED"

    # 扩展名 / 空文件 / 坏文件（400 中文）
    r = project_inspect(api, pid, b"hello", "book.txt", "text/plain")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_TYPE_UNSUPPORTED"
    r = project_inspect(api, pid, b"")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_FILE_EMPTY"
    r = project_inspect(api, pid, b"not a zip at all")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"
    r = project_inspect(api, pid, b"\x00\x01not-a-pdf", "bad.pdf", "application/pdf")
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"
    # 普通 zip 改名 .epub
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("hello.txt", "x")
    r = project_inspect(api, pid, buf.getvalue())
    assert r.status_code == 400 and r.json()["code"] == "EBOOK_PARSE_FAILED"

    # 上传文件大小上限（EPUB 与 PDF 同入口）：monkeypatch 成 1KB → 413 EBOOK_TOO_LARGE
    limit = 1000
    monkeypatch.setattr(ebook_import, "MAX_EBOOK_UPLOAD_BYTES", limit)
    epub_big = build_epub([make_noise_png(120, 120) for _ in range(4)], [(0, "一")], title="上限 EPUB")
    pdf_big = build_pdf(3, None, title="上限 PDF", author="")
    assert len(epub_big) > limit and len(pdf_big) > limit
    for payload, name, mime in (
        (epub_big, "big.epub", "application/epub+zip"),
        (pdf_big, "big.pdf", "application/pdf"),
    ):
        r = project_inspect(api, pid, payload, name, mime)
        assert r.status_code == 413, r.text
        err = r.json()
        assert err["code"] == "EBOOK_TOO_LARGE" and err["error"] == "EBOOK_TOO_LARGE"
        assert err["limit"] == limit and err["size"] > limit
        assert "超过上传上限" in err["message"]
    assert _all_staging_entries(api) == []  # 失败不留暂存
    monkeypatch.undo()

    # 项目始终为空、未被污染
    assert files_of(api, pid) == [] and chapters_of(api, pid) == []
    # 正常 inspect 成功（projectContext 也带）
    body = project_inspect_ok(api, pid, build_epub([make_png() for _ in range(2)], None))
    assert body["chapters"][0]["title"] == "正文"
    assert "projectContext" in body and body["projectContext"]["translationCount"] == 0
    assert project_delete(api, pid, body["token"]).json()["removed"] is True


# ---------------------------------------------------------------------------
# 8. 真 EPUB：空项目（v2）导入 175 页/18 章 → 3 章 17 页；之后 gate 禁止再导
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not REAL_EPUB.is_file(), reason="真实 EPUB 素材不存在")
def test_real_epub_import_into_existing_project(api: Api):
    project = new_project(api, "真书导入项目")
    pid = project["id"]
    with REAL_EPUB.open("rb") as fh:
        res = api.post(
            f"/projects/{pid}/ebooks/inspect",
            files={"file": (REAL_EPUB.name, fh, "application/epub+zip")},
        )
    assert res.status_code == 200, res.text[:400]
    body = res.json()
    assert body["pageCount"] == 175 and len(body["chapters"]) == 18
    assert body["chapters"][0]["title"] == "表紙"
    assert body["chapters"][-1]["title"] == "奥付"
    # sizeKb：逐页 ceil 之和；与 totalBytes 的边界关系（每页最多多算 1KB）
    kb_sum = sum(c["sizeKb"] for c in body["chapters"])
    assert body["totalSizeKb"] == kb_sum
    assert body["totalBytes"] <= kb_sum * 1024 <= body["totalBytes"] + body["pageCount"] * 1024
    assert body["limits"]["maxPagesPerProject"] == 1000
    ctx = body["projectContext"]
    assert ctx["hasImages"] is False and ctx["translationCount"] == 0
    assert ctx["translationFiles"] == []
    assert len(ctx["pageSources"]) == len(ctx["pageSizeKb"]) == 175
    assert ctx["pageSources"][0] == "OEBPS/Images/embed0000_HD.jpg"
    assert sum(ctx["pageSizeKb"]) == kb_sum  # 逐页 ceil 之和 == totalSizeKb

    token = body["token"]
    r = project_import(api, pid, token, {"chapterIndexes": [0, 2, 17]})
    assert r.status_code == 200, r.text
    assert r.json() == {
        "projectID": pid,
        "chapters": 3,
        "pages": 17,
        "message": MESSAGE_V2,
    }
    files = files_of(api, pid)
    assert [f["name"] for f in files] == [f"{i:04d}.jpg" for i in range(1, 18)]
    chapters = chapters_of(api, pid)
    assert chapter_tuples(chapters) == [
        (1, "表紙", "表紙", 0, 0, 3),
        (2, "第71話　まひろと自撮りブーム", "第71話　まひろと自撮りブーム", 0, 3, 13),
        (3, "奥付", "奥付", 0, 16, 1),
    ]
    assert [c["start_file"]["id"] for c in chapters] == [files[0]["id"], files[3]["id"], files[16]["id"]]
    # 项目名/语言/项目集不变
    after = api.get(f"/projects/{pid}").json()
    assert after["name"] == "真书导入项目"
    assert after["source_language"]["code"] == "ja" and after["target_languages"] == ["zh-CN"]
    prog = api.get(f"/projects/{pid}/chapters/progress").json()
    assert [p["page_count"] for p in prog["data"]] == [3, 13, 1]
    assert [p["start_page_index"] for p in prog["data"]] == [0, 3, 16]
    assert all(set(p["page_states"]) == {0} for p in prog["data"])
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["project_image_count"] == 17
    # 真图可读（最后一页 = 奥付）
    db = api.app.state.db
    last = db.query_one("SELECT * FROM file WHERE fid = ?", (files[16]["id"],))
    blob = api.app.state.storage.storage_dir / last["sha256"][:2] / f"{last['sha256']}.jpg"
    assert blob.is_file() and blob.stat().st_size > 1000
    assert not staging_dir(api, token).exists()

    # task-201 gate：已有实图 → 再 inspect / import（旧 token 已消费）均 422；数据仍 17 页/3 章
    with REAL_EPUB.open("rb") as fh:
        res2 = api.post(
            f"/projects/{pid}/ebooks/inspect",
            files={"file": (REAL_EPUB.name, fh, "application/epub+zip")},
        )
    assert res2.status_code == 422 and res2.json()["code"] == GATE
    r2 = project_import(api, pid, token, {"chapterIndexes": [1]})
    assert r2.status_code == 422 and r2.json()["code"] == GATE
    assert len(files_of(api, pid)) == 17 and len(chapters_of(api, pid)) == 3
