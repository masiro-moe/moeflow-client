"""`/local/v1` 同构兼容层测试（CLIENT_MODE 主界面直接消费的那套 `/v1` 形状）。

对应 `api/v1compat.py` / `api/v1views.py`：本地工作区数据 → **与线上 `/v1` 同构**的
JSON，让 frontend-v2 的项目列表 / 项目总览 / 图片工作页 / 4 个模式 / 一步撤回
在客户端里不改组件就能读写本地 SQLite。

覆盖：
* 项目列表/详情/新建/改名（`role` 全权限、`team`/`project_set` 合成、`import_from_labelplus_status=2`）
* 目标列表（id = 语言 code）、文件列表/详情/上传/删除（`x-pagination-count`、`prev_image`/`next_image`）
* 原文（框）CRUD：POST 建点 → PUT 补 8 浮点 vertices → 改框内外/原文 → rerank → DELETE
* 译文：POST upsert（空内容 = 204 删除）、PUT 校对/选定、approve、批量选定
* 章节/字体库：如实返回空（不伪造）
* 本地 ID 守卫（ObjectId 误用 → 400）、未知资源 → 404
* schema v1 → v3 迁移（translation 增加 proofread_content / selected；新增 output 表；旧行保留）
* 工作页整条链路往返 + 关库重开仍在
* **语言编辑（task-92）**：加/删目标语言（`POST /projects/{pid}/targets`、`DELETE /targets/{tid}`；
  删语言清译文 + ONLY_TEXT 导出 + 过期合并包；至少保留 1 个目标语言）、改源语言（`PUT /projects/{pid}`）
* **本地单项目限额（task-92）**：默认 1000 页 / 2048 MB；`GET/PUT /limits`（config.toml `[limits]`，
  持久化/保留其它段）；`upload-policy` 立即反映；上传超页数/超体积 → 422 `LOCAL_LIMIT_PAGES` /
  `LOCAL_LIMIT_SIZE`（带当前/上限/本次/超出数字），改大后恢复可传
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import sqlite3
import time
import zipfile
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client.app import create_app

V1 = "/local/v1"
OBJECTID = "65f0123456789abcdef01234"


# ---------------------------------------------------------------------------
# 零网络守卫（与 test_p0 同款；本文件独立，避免依赖其它测试模块）
# ---------------------------------------------------------------------------
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", ""}


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    attempts: list[tuple[str, object]] = []
    real_connect = socket.socket.connect
    real_create_connection = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def _is_local(host: str) -> bool:
        return host in _LOCAL_HOSTS or host.startswith("127.")

    def guarded_connect(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else str(address)
        if _is_local(str(host)):
            return real_connect(self, address, *args, **kwargs)
        attempts.append(("connect", address))
        raise AssertionError(f"测试禁止外部网络: connect({address!r})")

    def guarded_create_connection(address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else str(address)
        if _is_local(str(host)):
            return real_create_connection(address, *args, **kwargs)
        attempts.append(("create_connection", address))
        raise AssertionError(f"测试禁止外部网络: create_connection({address!r})")

    def guarded_getaddrinfo(host, *args, **kwargs):
        if host in (None, "") or _is_local(str(host)):
            return real_getaddrinfo(host, *args, **kwargs)
        attempts.append(("getaddrinfo", host))
        raise AssertionError(f"测试禁止外部 DNS: getaddrinfo({host!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    yield attempts
    assert attempts == [], f"测试期间发生了外部网络访问: {attempts}"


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

    def patch(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PATCH", V1 + path, **kwargs)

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


def make_png(width: int = 48, height: int = 36, color=(180, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def make_big_png(width: int = 640, height: int = 640) -> bytes:
    """噪声 PNG：几乎不可压缩（640×640 RGB ≈ 1.2 MB，用于体积上限测试）。"""
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), os.urandom(width * height * 3)).save(buf, format="PNG")
    return buf.getvalue()


def zip_names(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return sorted(zf.namelist())


def new_project(api: Api, name: str = "CLIENT_MODE 测试", targets=None, source="ja") -> dict:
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


def upload_file(api: Api, pid: str, name: str = "p01.png", data: bytes | None = None) -> dict:
    res = api.post(
        f"/projects/{pid}/files",
        files={"file": (name, data or make_png(), "image/png")},
    )
    assert res.status_code == 200, res.text
    return res.json()


def create_source(api: Api, fid: str, x: float = 0.2, y: float = 0.2, **extra) -> dict:
    res = api.post(
        f"/files/{fid}/sources",
        json={"x": x, "y": y, "content": "", "position_type": 1, **extra},
    )
    assert res.status_code == 201, res.text
    return res.json()


def list_sources(api: Api, fid: str, target: str = "zh-CN", **params) -> list[dict]:
    res = api.get(f"/files/{fid}/sources", params={"target_id": target, "paging": "false", **params})
    assert res.status_code == 200, res.text
    return res.json()


BOX = [0.1, 0.2, 0.5, 0.2, 0.5, 0.4, 0.1, 0.4]


# ---------------------------------------------------------------------------
# 1. 语言 / 项目（主界面「我参与的项目」）
# ---------------------------------------------------------------------------
def test_languages_catalog(api: Api):
    res = api.get("/languages")
    assert res.status_code == 200
    codes = [item["code"] for item in res.json()]
    for expected in ("ja", "zh-CN", "zh-TW", "en", "ko"):
        assert expected in codes
    zh = next(item for item in res.json() if item["code"] == "zh-CN")
    assert zh["i18n_name"] == "中文（简体）"
    # 同构字段名（前端 toLowerCamelCase 后是 i18nName / enName / noSpace …）
    assert {"id", "en_name", "lo_name", "i18n_name", "no_space", "code", "g_tra_code", "g_ocr_code", "sort"} <= set(zh)


def test_user_projects_returns_local_projects(api: Api):
    first = new_project(api, name="本地 A")
    second = new_project(api, name="本地 B")
    res = api.get("/user/projects")
    assert res.status_code == 200
    items = res.json()
    assert [p["id"] for p in items] == [second["id"], first["id"]], "按 updated_at 倒序"
    assert res.headers["x-pagination-count"] == "2"

    p = items[0]
    # 与线上 Project.to_api 同构的关键字段
    assert p["group_type"] == "project"
    assert p["id"].startswith("p_")
    assert p["target_count"] == 1
    assert p["target_languages"] == ["zh-CN"]
    assert p["source_language"]["i18n_name"] == "日语"
    assert p["status"] == 0
    assert p["import_from_labelplus_status"] == 2, "只有 SUCCEEDED 才会进文件列表"
    assert p["team"]["name"] == "本地工作区"
    assert p["project_set"]["default"] is True
    # 角色 = 本地所有者（全权限）→ 工作页 4 个模式都有权限
    perm_ids = {perm["id"] for perm in p["role"]["permissions"]}
    for needed in (1, 1020, 1080, 1090, 1100, 1110, 1130, 1140):
        assert needed in perm_ids, f"缺权限 {needed}"

    # 已完结过滤：本地没有完结流程 → 如实返回空
    finished = api.get("/user/projects", params={"status": 1})
    assert finished.json() == []
    assert finished.headers["x-pagination-count"] == "0"

    # 搜索 + 分页
    searched = api.get("/user/projects", params={"word": "A"})
    assert [p["name"] for p in searched.json()] == ["本地 A"]
    paged = api.get("/user/projects", params={"page": 1, "limit": 1})
    assert len(paged.json()) == 1 and paged.headers["x-pagination-count"] == "2"


def test_project_detail_and_rename(api: Api):
    project = new_project(api, name="旧名字")
    pid = project["id"]
    detail = api.get(f"/projects/{pid}")
    assert detail.status_code == 200
    assert detail.json()["id"] == pid

    edited = api.put(f"/projects/{pid}", json={"name": "新名字", "intro": "简介"})
    assert edited.status_code == 200
    assert edited.json()["name"] == "新名字"
    assert edited.json()["intro"] == "简介"

    empty = api.put(f"/projects/{pid}", json={"name": "   "})
    assert empty.status_code == 422
    assert api.put(f"/projects/{pid}", json={}).status_code == 422


def test_targets_list(api: Api):
    project = new_project(api, targets=["zh-CN", "zh-TW"])
    pid = project["id"]
    res = api.get(f"/projects/{pid}/targets", params={"limit": 100000})
    assert res.status_code == 200
    targets = res.json()
    # 目标 id 是本地不透明 id（`t_<ULID 风格>`，**无连字符**）；语言 code 在 language.code。
    # 工作页路由 `/image-translator/{fileID}-{targetID}` 按 `-` 切：线上 target.id 是
    # 24-hex ObjectId（无 `-`），本地若用 `zh-CN` 当 target.id 会把 URL 切成
    # `f_…-zh` / `CN` → 400 → 白屏（2026-12-22 实测踩到的坑）。
    assert [t["language"]["code"] for t in targets] == ["zh-CN", "zh-TW"]
    tids = [t["id"] for t in targets]
    assert all(tid.startswith("t_") and "-" not in tid and len(tid) == 28 for tid in tids)
    assert len(set(tids)) == 2
    assert res.headers["x-pagination-count"] == "2"
    assert targets[0]["language"]["i18n_name"] == "中文（简体）"
    assert targets[1]["language"]["i18n_name"] == "中文（繁体）"
    assert targets[0]["translated_source_count"] == 0
    assert targets[0]["checked_source_count"] == 0


def test_target_id_url_safe_and_resolves(api: Api):
    """target.id 无 `-` → 工作页 URL 能正确切分；前端用 target.id 调接口全部可用。"""
    # task-256：中文变体只剩 zh-CN / zh-HK / zh-TW（旧 zh-Hans 归一为 zh-CN，不再重复）
    project = new_project(api, targets=["zh-CN", "zh-HK"])
    pid = project["id"]
    targets = api.get(f"/projects/{pid}/targets").json()
    by_code = {t["language"]["code"]: t for t in targets}
    tid = by_code["zh-CN"]["id"]
    hid = by_code["zh-HK"]["id"]
    assert tid != hid and "-" not in tid and "-" not in hid
    # 文件 id（`f_<ULID>`）也无 `-`：`f"{fid}-{tid}"` 用「最后一个 -」切分与路由一致
    fid = upload_file(api, pid)["id"]
    assert "-" not in fid
    assert f"{fid}-{tid}".rsplit("-", 1) == [fid, tid]
    # 用 target.id 建译文 / 读 sources（工作页真实调用路径）
    sid = create_source(api, fid, content="原文")["id"]
    tr = api.post(f"/sources/{sid}/translations", json={"content": "译文", "target_id": tid})
    assert tr.status_code == 200, tr.text
    assert tr.json()["target"]["id"] == tid
    assert tr.json()["target"]["language"]["code"] == "zh-CN"
    sources = api.get(f"/files/{fid}/sources", params={"target_id": tid, "paging": "false"}).json()
    assert sources[0]["my_translation"]["content"] == "译文"
    # 列表 / 详情带 target id（或语言 code 兼容）都给 file_target_cache 且计数正确
    for param in (tid, "zh-CN"):
        items = api.get(f"/projects/{pid}/files", params={"target": param}).json()
        assert items[0]["file_target_cache"]["translated_source_count"] == 1
        assert api.get(f"/files/{fid}", params={"target": param}).json()["file_target_cache"][
            "translated_source_count"
        ] == 1
    # 另一个语言目标：同一原文可各有一条译文，互不串
    tr2 = api.post(f"/sources/{sid}/translations", json={"content": "譯文", "target_id": hid})
    assert tr2.status_code == 200 and tr2.json()["target"]["id"] == hid
    assert tr2.json()["target"]["language"]["code"] == "zh-HK"
    # 未知 target id → 422，且 allowed 给出的是本地 target id
    bad = api.get(
        f"/files/{fid}/sources",
        params={"target_id": "t_00000000000000000000000000", "paging": "false"},
    )
    assert bad.status_code == 422
    body = bad.json()
    assert body["code"] == "TARGET_LANGUAGE_NOT_CONFIGURED"
    assert set(body["allowed"]) == {tid, hid}


# ---------------------------------------------------------------------------
# 2. 文件：上传 / 列表 / 详情 / 删除
# ---------------------------------------------------------------------------
def test_upload_returns_v1_file_shape(api: Api):
    project = new_project(api)
    pid = project["id"]
    res = api.post(f"/projects/{pid}/files", files={"file": ("p01.png", make_png(), "image/png")})
    assert res.status_code == 200, res.text
    f = res.json()
    assert f["id"].startswith("f_")
    assert f["name"] == "p01.png"
    assert f["type"] == 2
    assert f["parse_status"] == 4 and f["parse_status_detail_name"] == "解析成功"
    assert f["safe_status"] == 4
    assert f["url"] == f"/local/v1/workspace/files/{f['id']}/image"
    assert f["parent_id"] is None
    # 图片地址真的能取到字节（工作页 <img> 用）
    image = api.request("GET", f["url"])
    assert image.status_code == 200 and image.content == make_png()


def test_upload_rejects_unsupported(api: Api):
    project = new_project(api)
    res = api.post(
        f"/projects/{project['id']}/files", files={"file": ("notes.txt", b"hello", "text/plain")}
    )
    assert res.status_code == 422
    assert res.json()["code"] == "UPLOAD_REJECTED"
    assert res.json()["reason"] == "UNSUPPORTED_TYPE"
    # 没被写进库
    files = api.get(f"/projects/{project['id']}/files").json()
    assert files == []


def test_files_list_detail_prev_next_and_delete(api: Api):
    project = new_project(api)
    pid = project["id"]
    a = upload_file(api, pid, "a.png", make_png(color=(10, 10, 10)))
    b = upload_file(api, pid, "b.png", make_png(color=(20, 20, 20)))
    c = upload_file(api, pid, "c.png", make_png(color=(30, 30, 30)))

    listing = api.get(f"/projects/{pid}/files", params={"page": 1, "limit": 100, "target": "zh-CN"})
    assert listing.status_code == 200
    items = listing.json()
    assert [f["id"] for f in items] == [a["id"], b["id"], c["id"]]
    assert listing.headers["x-pagination-count"] == "3"
    assert items[0]["source_count"] == 0 and items[0]["translated_source_count"] == 0
    # ⚠️ 带 target 的列表必须给 file_target_cache（前端 FileItem 直接读它；缺了整页白屏）
    for f in items:
        cache = f["file_target_cache"]
        assert cache["translated_source_count"] == 0 and cache["checked_source_count"] == 0
        assert cache["id"] == f"{f['id']}:zh-CN"
    # 不带 target 的列表 / 详情：没有 file_target_cache（与网页版一致）
    plain = api.get(f"/projects/{pid}/files").json()
    assert all("file_target_cache" not in f for f in plain)
    assert "file_target_cache" not in api.get(f"/files/{a['id']}").json()

    detail = api.get(f"/files/{b['id']}", params={"target": "zh-CN"})
    assert detail.status_code == 200
    body = detail.json()
    assert body["project_id"] == pid
    assert body["prev_image"]["id"] == a["id"]
    assert body["next_image"]["id"] == c["id"]
    assert body["file_target_cache"]["translated_source_count"] == 0

    first = api.get(f"/files/{a['id']}").json()
    assert "prev_image" not in first and first["next_image"]["id"] == b["id"]
    last = api.get(f"/files/{c['id']}").json()
    assert "next_image" not in last

    # 删除（级联：源/译文一起走；storage 原图保留 —— 唯一副本不轻删）
    src = create_source(api, b["id"])
    api.post(f"/sources/{src['id']}/translations", json={"content": "译文", "target_id": "zh-CN"})
    sha = api.app.state.db.query_one("SELECT sha256 FROM file WHERE fid = ?", (b["id"],))["sha256"]
    blob = api.app.state.storage.blob_path(sha, "png")
    deleted = api.delete(f"/files/{b['id']}")
    assert deleted.status_code == 200
    assert api.get(f"/files/{b['id']}").status_code == 404
    assert api.get(f"/files/{b['id']}/sources").status_code == 404
    assert api.app.state.db.count("source") == 0, "删页要级联删掉该页的原文"
    assert api.app.state.db.count("translation") == 0, "删页要级联删掉译文"
    assert blob.is_file(), "storage\\ 原图是唯一副本：删页默认不删 blob"
    assert [f["id"] for f in api.get(f"/projects/{pid}/files").json()] == [a["id"], c["id"]]


# ---------------------------------------------------------------------------
# 3. 原文（框）：建点 → 补框 → 改 → 排序 → 删
# ---------------------------------------------------------------------------
def test_source_create_edit_toggle_and_delete(api: Api):
    project = new_project(api)
    fid = upload_file(api, project["id"])["id"]

    assert list_sources(api, fid) == []

    created = create_source(api, fid, x=0.3, y=0.25)
    slid = created["id"]
    assert slid.startswith("s_")
    assert created == {
        "id": slid,
        "content": "",
        "x": 0.3,
        "y": 0.25,
        "position_type": 1,
        "text_direction": None,
        "machine": False,
        "vertices": [],
        "vertices_unit": 0,
    }

    # 前端 createSourceWithBox：POST 建点 → PUT 补框（x/y + 8 浮点 vertices 原子写）
    edited = api.put(f"/sources/{slid}", json={"x": 0.3, "y": 0.2, "vertices": BOX, "id": slid})
    assert edited.status_code == 200, edited.text
    box = edited.json()
    assert box["vertices"] == BOX
    assert box["vertices_unit"] == 1
    assert box["x"] == 0.3 and box["y"] == 0.2

    # 改框内外 + 改原文
    toggled = api.put(f"/sources/{slid}", json={"position_type": 2, "content": "「こんにちは」"})
    assert toggled.status_code == 200
    assert toggled.json()["position_type"] == 2
    assert toggled.json()["content"] == "「こんにちは」"
    assert toggled.json()["vertices"] == BOX, "只改点/框内外时框不能丢"

    # 读回（工作页 GET sources）
    rows = list_sources(api, fid)
    assert len(rows) == 1
    assert rows[0]["id"] == slid
    assert rows[0]["vertices"] == BOX
    assert rows[0]["vertices_unit"] == 1
    assert rows[0]["position_type"] == 2
    assert rows[0]["machine"] is False
    assert "my_translation" not in rows[0]
    assert rows[0]["translations"] == []
    assert rows[0]["has_other_language_translation"] is False
    assert rows[0]["tips"] == []

    # 清空框 → 回落到点模式（撤销「派生框确认」时会这么写）
    cleared = api.put(f"/sources/{slid}", json={"vertices": []})
    assert cleared.json()["vertices"] == [] and cleared.json()["vertices_unit"] == 0

    # 非法 vertices（7 个 / 越界 / 斜四边形）→ 422
    for bad in ([0.1, 0.2, 0.3], [0.1, 0.2, 1.5, 0.2, 1.5, 0.4, 0.1, 0.4], [0.1, 0.2, 0.4, 0.25, 0.4, 0.4, 0.12, 0.35]):
        res = api.put(f"/sources/{slid}", json={"vertices": bad})
        assert res.status_code == 422, f"{bad} 应被拒绝"
        assert res.json()["code"] == "BOX_VERTICES_INVALID"

    # 空 body ↔ 没有有效参数
    assert api.put(f"/sources/{slid}", json={}).status_code == 422
    # 越界 x
    assert api.put(f"/sources/{slid}", json={"x": 1.5}).status_code == 422

    # 删除
    deleted = api.delete(f"/sources/{slid}")
    assert deleted.status_code == 200
    assert deleted.json()["id"] == slid
    assert list_sources(api, fid) == []
    assert api.delete(f"/sources/{slid}").status_code == 404


def test_source_content_edit_heli_ocr_correction(api: Api):
    """task-282：OCR 把片假名「ヘリ」误识成平假名「へり」→ 前端原文编辑 PUT {content} 纠正。

    工作流（与翻译模式底部「原文」编辑保存相同）：
      1. GET /files/{fid}/sources → content 是「マーリン！\\nへりを確認した！」（OCR 误识）
      2. PUT /sources/{slid} {content: 新原文} → 200，返回体 content 即新值，框/位置/框内外都不动
      3. GET /files/{fid}/sources → 新 content（工作页重新加载/其它面板读到的都是新原文）
      4. 再改一次（中间值）→ 再纠正为片假名「ヘリ」：多次编辑都生效、只有 content 变化
    """
    project = new_project(api)
    fid = upload_file(api, project["id"])["id"]
    ocr_text = "マーリン！\nへりを確認した！"  # OCR 误识（平假名 へり）
    fixed_text = "マーリン！\nヘリを確認した！"  # 正确片假名 ヘリ

    created = create_source(api, fid, x=0.3, y=0.25, content=ocr_text)
    slid = created["id"]
    api.put(f"/sources/{slid}", json={"vertices": BOX})  # 补框（与前端一致）

    # 1) 读回：初始原文 = OCR 结果（含误识 へり）
    rows = list_sources(api, fid)
    assert rows[0]["content"] == ocr_text
    assert rows[0]["vertices"] == BOX

    # 2) PUT {content} → 200，content 更新，其它字段不动
    res = api.put(f"/sources/{slid}", json={"content": fixed_text})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["content"] == fixed_text
    assert body["id"] == slid
    assert body["vertices"] == BOX, "改原文不能丢框"
    assert body["x"] == 0.3 and body["y"] == 0.25
    assert body["position_type"] == 1

    # 3) GET sources 读回新值（刷新/重新 GET 后工作页显示新原文）
    rows = list_sources(api, fid)
    assert rows[0]["content"] == fixed_text
    assert "ヘリ" in rows[0]["content"] and "へり" not in rows[0]["content"]
    assert rows[0]["vertices"] == BOX and rows[0]["position_type"] == 1

    # 4) 再改 → 再纠正：多次编辑、只传 content 也生效
    mid = "マーリン！\nフリを確認した！"
    assert api.put(f"/sources/{slid}", json={"content": mid}).json()["content"] == mid
    assert list_sources(api, fid)[0]["content"] == mid
    again = api.put(f"/sources/{slid}", json={"content": fixed_text})
    assert again.status_code == 200 and again.json()["content"] == fixed_text
    assert list_sources(api, fid)[0]["content"] == fixed_text

    # 5) 原文改动不影响译文数据（译文另走 /translations；这里只有原文）
    assert list_sources(api, fid)[0]["translations"] == []


def test_source_rerank(api: Api):
    project = new_project(api)
    fid = upload_file(api, project["id"])["id"]
    ids = [create_source(api, fid)["id"] for _ in range(3)]

    def order() -> list[str]:
        return [s["id"] for s in list_sources(api, fid)]

    assert order() == ids

    # 把第 3 个移到第 1 个之前（overview 的「上移/下移」）
    res = api.put(f"/sources/{ids[2]}/rank", json={"next_source_id": ids[0]})
    assert res.status_code == 200, res.text
    assert order() == [ids[2], ids[0], ids[1]]

    # 移到末尾
    res = api.put(f"/sources/{ids[2]}/rank", json={"next_source_id": "end"})
    assert res.status_code == 200, res.text
    assert order() == [ids[0], ids[1], ids[2]]

    # 不存在的 next → 422
    res = api.put(f"/sources/{ids[0]}/rank", json={"next_source_id": "s_" + "0" * 26})
    assert res.status_code == 422
    assert res.json()["code"] == "NEXT_SOURCE_NOT_FOUND"


# ---------------------------------------------------------------------------
# 4. 译文 / 校对 / 选定（4 个模式的数据面）
# ---------------------------------------------------------------------------
def test_translation_create_read_update_delete(api: Api):
    project = new_project(api)
    fid = upload_file(api, project["id"])["id"]
    sid = create_source(api, fid, content="原文")["id"]

    # 空内容 → 204（不建行）
    empty = api.post(f"/sources/{sid}/translations", json={"content": "", "target_id": "zh-CN"})
    assert empty.status_code == 204

    created = api.post(f"/sources/{sid}/translations", json={"content": "你好", "target_id": "zh-CN"})
    assert created.status_code == 200, created.text
    tr = created.json()
    tlid = tr["id"]
    assert tlid.startswith("t_")
    assert tr["source_id"] == sid
    assert tr["content"] == "你好"
    assert tr["proofread_content"] == ""
    assert tr["proofreader"] is None
    assert tr["selected"] is False
    assert tr["selector"] is None
    assert tr["mt"] is False
    assert tr["user"]["id"] == "local-user"
    # target 子对象带的是本地目标 id（`t_…`，无连字符），语言 code 在 language.code
    target0 = api.get(f"/projects/{project['id']}/targets").json()[0]
    assert tr["target"]["id"] == target0["id"]
    assert tr["target"]["id"].startswith("t_") and "-" not in tr["target"]["id"]
    assert tr["target"]["language"]["i18n_name"] == "中文（简体）"

    # 工作页读：my_translation 出现（永远在"我的译文"位；translations 为空 = 没有别人的）
    rows = list_sources(api, fid)
    assert rows[0]["my_translation"]["id"] == tlid
    assert rows[0]["my_translation"]["content"] == "你好"
    assert rows[0]["translations"] == []

    # 再 POST 同一 (source, target) = 覆盖（upsert，不新增行）
    again = api.post(f"/sources/{sid}/translations", json={"content": "您好", "target_id": "zh-CN"})
    assert again.status_code == 200 and again.json()["id"] == tlid
    assert again.json()["content"] == "您好"
    assert api.app.state.db.count("translation") == 1

    # 校对：PUT proofread_content
    proof = api.put(f"/translations/{tlid}", json={"proofread_content": "您好（校对）"})
    assert proof.status_code == 200
    assert proof.json()["proofread_content"] == "您好（校对）"
    assert proof.json()["proofreader"]["id"] == "local-user"
    assert proof.json()["content"] == "您好"

    # 选定：PUT selected=true（同 target 的其他译文会被取消选定 —— 本地只有一条）
    sel = api.put(f"/translations/{tlid}", json={"selected": True})
    assert sel.json()["selected"] is True
    assert sel.json()["selector"]["id"] == "local-user"
    rows = list_sources(api, fid)
    assert rows[0]["my_translation"]["selected"] is True

    # 取消选定
    unsel = api.put(f"/translations/{tlid}", json={"selected": False})
    assert unsel.json()["selected"] is False and unsel.json()["selector"] is None

    # 空内容 POST：与服务器同语义 —— 校对内容还在 → 保留行、只清 content（200）
    cleared = api.post(f"/sources/{sid}/translations", json={"content": "", "target_id": "zh-CN"})
    assert cleared.status_code == 200
    assert cleared.json()["id"] == tlid
    assert cleared.json()["content"] == ""
    assert cleared.json()["proofread_content"] == "您好（校对）"
    rows = list_sources(api, fid)
    assert rows[0]["my_translation"]["content"] == ""

    # 再把校对内容也清空（PUT content="" + proofread_content=""）→ 删除行，204
    res = api.put(f"/translations/{tlid}", json={"content": "", "proofread_content": ""})
    assert res.status_code == 204
    assert "my_translation" not in list_sources(api, fid)[0]
    assert api.app.state.db.count("translation") == 0

    # 没有校对内容时，空内容 POST 直接 → 204（不建行）
    removed = api.post(f"/sources/{sid}/translations", json={"content": "", "target_id": "zh-CN"})
    assert removed.status_code == 204
    assert api.app.state.db.count("translation") == 0

    # 重建后：PUT 把 content 清空（且无校对）→ 删除并 204
    tlid2 = api.post(f"/sources/{sid}/translations", json={"content": "x", "target_id": "zh-CN"}).json()["id"]
    res = api.put(f"/translations/{tlid2}", json={"content": ""})
    assert res.status_code == 204
    assert api.app.state.db.count("translation") == 0

    # DELETE 译文（前端在校对清空时兜底调用）
    tlid3 = api.post(f"/sources/{sid}/translations", json={"content": "y", "target_id": "zh-CN"}).json()["id"]
    deleted = api.delete(f"/translations/{tlid3}")
    assert deleted.status_code == 200
    assert deleted.json()["id"] == tlid3
    assert api.delete(f"/translations/{tlid3}").status_code == 404


def test_translation_target_must_be_configured(api: Api):
    project = new_project(api, targets=["zh-CN"])
    fid = upload_file(api, project["id"])["id"]
    sid = create_source(api, fid)["id"]

    bad = api.post(f"/sources/{sid}/translations", json={"content": "x", "target_id": "ja"})
    assert bad.status_code == 422
    assert bad.json()["code"] == "TARGET_LANGUAGE_NOT_CONFIGURED"

    # 目标 id 不存在的 sources 查询 → 422
    res = api.get(f"/files/{fid}/sources", params={"target_id": "ja", "paging": "false"})
    assert res.status_code == 422
    # 缺 target_id 且不是骨架请求 → 422
    res = api.get(f"/files/{fid}/sources", params={"paging": "false"})
    assert res.status_code == 422
    assert res.json()["code"] == "TARGET_REQUIRED"


def test_approve_all_and_selected(api: Api):
    project = new_project(api)
    pid = project["id"]
    fid = upload_file(api, pid)["id"]
    s1 = create_source(api, fid, content="一")["id"]
    s2 = create_source(api, fid, content="二")["id"]
    s3 = create_source(api, fid, content="三")["id"]
    t1 = api.post(f"/sources/{s1}/translations", json={"content": "one", "target_id": "zh-CN"}).json()
    t2 = api.post(f"/sources/{s2}/translations", json={"content": "two", "target_id": "zh-CN"}).json()
    # s3 没有译文

    # 整页「直接通过」：有译文的补齐校对内容 + 选定；没译文的跳过
    res = api.post(f"/files/{fid}/translations:approve", json={"target_id": "zh-CN"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["approved"] == 2
    assert body["skipped"] == 1
    by_source = {item["source_id"]: item for item in body["translations"]}
    assert set(by_source) == {s1, s2}
    assert by_source[s1]["proofread_content"] == "one"
    assert by_source[s1]["selected"] is True
    assert by_source[s1]["translation_id"] == t1["id"]

    rows = {r["id"]: r for r in list_sources(api, fid)}
    assert rows[s1]["my_translation"]["selected"] is True
    assert rows[s1]["my_translation"]["proofread_content"] == "one"
    assert rows[s2]["my_translation"]["selected"] is True
    assert "my_translation" not in rows[s3]

    # 目标语言计数联动：已翻译 2 / 已校对 2
    target = api.get(f"/projects/{pid}/targets").json()[0]
    assert target["translated_source_count"] == 2
    assert target["checked_source_count"] == 2
    file_row = api.get(f"/files/{fid}", params={"target": "zh-CN"}).json()
    assert file_row["source_count"] == 3
    assert file_row["translated_source_count"] == 2
    assert file_row["checked_source_count"] == 2
    proj = api.get(f"/projects/{pid}").json()
    assert proj["source_count"] == 3 and proj["translated_source_count"] == 2

    # 多选确认：只通过指定 source（先取消 s2 的选定）
    api.put(f"/translations/{t2['id']}", json={"selected": False})
    res = api.post(
        f"/files/{fid}/translations:approve",
        json={"target_id": "zh-CN", "source_ids": [s1]},
    )
    assert res.json()["approved"] == 1
    assert [item["source_id"] for item in res.json()["translations"]] == [s1]

    # 批量选定接口（approve 不可用时的兜底路径）：PATCH 数组 body
    api.put(f"/translations/{t1['id']}", json={"selected": False})
    patched = api.patch(
        f"/files/{fid}/sources",
        json=[{"source_id": s1, "translation_id": t1["id"]}],
    )
    assert patched.status_code == 200
    assert patched.json()["selected"] == 1
    assert list_sources(api, fid)[0]["my_translation"]["selected"] is True


# ---------------------------------------------------------------------------
# 5. 章节 / 字体库：如实返回空（不伪造）
# ---------------------------------------------------------------------------
def test_chapters_and_fonts_are_empty_not_faked(api: Api):
    project = new_project(api)
    pid = project["id"]

    chapters = api.get(f"/projects/{pid}/chapters")
    assert chapters.status_code == 200 and chapters.json() == {"data": []}
    progress = api.get(f"/projects/{pid}/chapters/progress", params={"target_id": "zh-CN"})
    assert progress.status_code == 200
    assert progress.json() == {"data": [], "target_id": "zh-CN"}

    fonts = api.get(f"/projects/{pid}/fonts")
    assert fonts.status_code == 200 and fonts.json() == {"fonts": []}

    team_fonts = api.get("/teams/local-team/fonts", params={"kind": 1, "group": "family"})
    assert team_fonts.status_code == 200
    assert team_fonts.json() == []
    assert team_fonts.headers["x-pagination-count"] == "0"

    schemes = api.get("/teams/local-team/font-schemes")
    assert schemes.status_code == 200 and schemes.json() == []

    default_scheme = api.get("/teams/local-team/project-sets/local-project-set/font-schemes:default")
    assert default_scheme.status_code == 200
    assert default_scheme.json() == {"scheme": None, "source": "NONE"}

    # Dashboard 轮询的在线入口：空列表 + X-Pagination-Count=0（不 404、不报错）
    inv = api.get("/user/invitations", params={"limit": 1, "status": [1]})
    assert inv.status_code == 200 and inv.json() == []
    assert inv.headers["x-pagination-count"] == "0"
    rel = api.get("/user/related-applications", params={"limit": 1, "status": [1]})
    assert rel.status_code == 200 and rel.json() == []
    assert rel.headers["x-pagination-count"] == "0"
    # 当前（虚拟）用户
    me = api.get("/user/info")
    assert me.status_code == 200
    assert me.json()["id"] == "local-user" and me.json()["name"] == "本地译者"
    assert me.json()["admin"] is False


# ---------------------------------------------------------------------------
# 6. ID 守卫 / 未知资源
# ---------------------------------------------------------------------------
def test_local_id_guards_and_unknown(api: Api):
    # ObjectId 误发到本地 → 400（ID 体系类型安全）
    res = api.get(f"/projects/{OBJECTID}")
    assert res.status_code == 400
    assert res.json()["code"] == "LOCAL_ID_INVALID"

    for path in ("/projects/p_" + "0" * 26, "/files/f_" + "0" * 26, "/sources/s_" + "0" * 26):
        assert api.get(path).status_code in (404, 405), path

    assert api.get("/files/f_" + "0" * 26).status_code == 404
    assert api.delete("/sources/s_" + "0" * 26).status_code == 404
    assert api.put("/translations/t_" + "0" * 26, json={"selected": True}).status_code == 404
    assert api.get("/files/f_" + "0" * 26 + "/sources", params={"target_id": "zh-CN"}).status_code == 404


# ---------------------------------------------------------------------------
# 7. schema v1 → v3 迁移
# ---------------------------------------------------------------------------
def test_schema_v1_to_v3_migration_preserves_rows(tmp_path: Path):
    from moeflow_client.db import (
        _SCHEMA_ADDITIVE_V1,
        _SCHEMA_V1,
        SCHEMA_VERSION,
        Database,
    )

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(_SCHEMA_V1)
    conn.executescript(_SCHEMA_ADDITIVE_V1)
    conn.execute("PRAGMA user_version=1")
    # 造一条 v1 的译文行（还没有 proofread_content / selected 列）
    now = 1_700_000_000_000
    conn.execute(
        "INSERT INTO project(pid, name, source_language, target_languages_json, mode, created_at, updated_at, dirty) "
        "VALUES ('p_01HQ8Z3K4M5N6P7Q8R9S0T', '旧项目', 'ja', '[\"zh-CN\"]', 'local_only', ?, ?, 1)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO file(fid, pid, name, type, sort_name, page_rank, created_at, updated_at, dirty) "
        "VALUES ('f_01HQ8Z3K4M5N6P7Q8R9S0T', 'p_01HQ8Z3K4M5N6P7Q8R9S0T', 'p1.png', 2, 'p1.png', 0, ?, ?, 1)",
        (now, now),
    )
    conn.execute(
        "INSERT INTO source(slid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, "
        "box_source, confidence, updated_at, dirty) "
        "VALUES ('s_01HQ8Z3K4M5N6P7Q8R9S0T', 'f_01HQ8Z3K4M5N6P7Q8R9S0T', 0, '原文', 0.2, 0.1, '[]', 1, 0, 0, 'manual', 0, ?, 1)",
        (now,),
    )
    conn.execute(
        "INSERT INTO translation(tlid, slid, target_language, content, updated_at, dirty) "
        "VALUES ('t_01HQ8Z3K4M5N6P7Q8R9S0T', 's_01HQ8Z3K4M5N6P7Q8R9S0T', 'zh-CN', '旧译文', ?, 1)",
        (now,),
    )
    conn.commit()
    conn.close()

    assert SCHEMA_VERSION == 3
    db = Database(db_path)
    try:
        assert db.schema_version == 3
        cols = {row[1] for row in db.query_all("PRAGMA table_info(translation)")}
        assert {"proofread_content", "selected"} <= cols
        # v3：output 表（本地导出记录）也随迁移建好（旧库 = 0 条导出）
        assert "output" in {
            row[0] for row in db.query_all("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert db.count("output") == 0
        row = db.query_one("SELECT * FROM translation WHERE tlid = ?", ("t_01HQ8Z3K4M5N6P7Q8R9S0T",))
        assert row["content"] == "旧译文", "旧数据不能丢"
        assert row["proofread_content"] == ""
        assert int(row["selected"]) == 0
        # 重复 migrate 幂等
        db.migrate()
        assert db.schema_version == 3
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 8. 工作页整条链路往返 + 关库重开
# ---------------------------------------------------------------------------
def test_workpage_roundtrip_and_persistence(tmp_path: Path):
    data_dir = tmp_path / "ws"
    app1 = create_app(data_dir=data_dir)
    api1 = Api(app1)
    try:
        project = new_project(api1, name="往返测试")
        pid = project["id"]
        f1 = upload_file(api1, pid, "p01.png", make_png())
        f2 = upload_file(api1, pid, "p02.png", make_png(60, 60, (5, 100, 200)))

        # 工作页流程：POST 建点 → PUT 补框 → POST 译文 → PUT 校对 → PUT 选定
        s1 = create_source(api1, f1["id"], x=0.3, y=0.2, content="セリフ1")
        api1.put(f"/sources/{s1['id']}", json={"x": 0.32, "y": 0.18, "vertices": BOX})
        t1 = api1.post(f"/sources/{s1['id']}/translations", json={"content": "台词1", "target_id": "zh-CN"}).json()
        api1.put(f"/translations/{t1['id']}", json={"proofread_content": "台词一", "selected": True})
        s2 = create_source(api1, f1["id"], x=0.5, y=0.6, content="セリフ2")
    finally:
        app1.state.db.close()

    # 模拟"刷新页面 / 重启客户端"：同一个 data_dir 新开 app
    app2 = create_app(data_dir=data_dir)
    api2 = Api(app2)
    try:
        files = api2.get(f"/projects/{pid}/files", params={"target": "zh-CN"}).json()
        assert [f["id"] for f in files] == [f1["id"], f2["id"]]
        assert files[0]["translated_source_count"] == 1
        assert files[0]["checked_source_count"] == 1

        detail = api2.get(f"/files/{f1['id']}", params={"target": "zh-CN"}).json()
        assert detail["project_id"] == pid
        assert detail["next_image"]["id"] == f2["id"]

        rows = list_sources(api2, f1["id"])
        assert [r["id"] for r in rows] == [s1["id"], s2["id"]]
        first = rows[0]
        assert first["content"] == "セリフ1"
        assert first["vertices"] == BOX
        assert first["vertices_unit"] == 1
        assert first["x"] == 0.32 and first["y"] == 0.18
        assert first["my_translation"]["content"] == "台词1"
        assert first["my_translation"]["proofread_content"] == "台词一"
        assert first["my_translation"]["selected"] is True
        assert "my_translation" not in rows[1]

        # 4 个模式依赖的「角色权限」也在（刷新后重新拉项目详情）
        proj = api2.get(f"/projects/{pid}").json()
        assert {p["id"] for p in proj["role"]["permissions"]} >= {1110, 1130, 1140}
        # 原图仍可读
        assert api2.request("GET", files[0]["url"]).content == make_png()
    finally:
        app2.state.db.close()


def test_existing_p0_endpoints_still_work(api: Api):
    """同构层不能顶掉 P0/P1 原生接口（极简页 / 本地工具 / 上传编排还在用）。"""
    created = api.request("POST", "/local/v1/workspace/projects", json={"name": "P0 项目", "source_language": "ja"})
    assert created.status_code == 201
    pid = created.json()["pid"]
    assert pid.startswith("p_")
    # P0 原生列表
    listing = api.request("GET", "/local/v1/workspace/projects").json()
    assert listing["total"] == 1
    # 同构列表也看得到同一个项目
    v1 = api.get("/user/projects").json()
    assert [p["id"] for p in v1] == [pid]
    # 同构导入后 P0 列表也看得到
    upload_file(api, pid, "x.png", make_png())
    files = api.request("GET", f"/local/v1/workspace/projects/{pid}/files").json()
    assert files["total"] == 1
    assert files["items"][0]["fid"] == api.get(f"/projects/{pid}/files").json()[0]["id"]


# ---------------------------------------------------------------------------
# 10. 语言编辑（task-92：客户端「无法修改语言」→ 可加/删目标语言 + 改源语言）
# ---------------------------------------------------------------------------
def test_target_add_and_remove_reflects_and_clears_translations(api: Api):
    """加目标语言 → targets/工作页/导出可用；删 → 清该语言译文 + ONLY_TEXT + 过期合并包。"""
    project = new_project(api, name="语言编辑", targets=["zh-CN"])
    pid = project["id"]
    zh = api.get(f"/projects/{pid}/targets").json()[0]
    fid = upload_file(api, pid, "p01.png")["id"]
    sid = create_source(api, fid, content="こんにちは")["id"]
    tr = api.post(f"/sources/{sid}/translations", json={"content": "你好", "target_id": zh["id"]})
    assert tr.status_code == 200, tr.text

    # ---- 加目标语言 zh-TW ----
    added = api.post(f"/projects/{pid}/targets", json={"language": "zh-TW"})
    assert added.status_code == 200, added.text
    body = added.json()
    assert body["message"] == "添加目标语言成功"
    tw = body["target"]
    assert tw["language"]["code"] == "zh-TW" and tw["language"]["i18n_name"] == "中文（繁体）"
    assert tw["id"].startswith("t_") and "-" not in tw["id"] and len(tw["id"]) == 28

    targets = api.get(f"/projects/{pid}/targets", params={"limit": 1000}).json()
    assert [t["language"]["code"] for t in targets] == ["zh-CN", "zh-TW"]
    assert [t["id"] for t in targets] == [zh["id"], tw["id"]]
    detail = api.get(f"/projects/{pid}").json()
    assert detail["target_languages"] == ["zh-CN", "zh-TW"] and detail["target_count"] == 2
    # 新语言：工作页可写译文 / 读回 / 计数
    tr_tw = api.post(f"/sources/{sid}/translations", json={"content": "你好（繁）", "target_id": tw["id"]})
    assert tr_tw.status_code == 200 and tr_tw.json()["target"]["id"] == tw["id"]
    rows = api.get(f"/files/{fid}/sources", params={"target_id": tw["id"], "paging": "false"}).json()
    assert rows[0]["my_translation"]["content"] == "你好（繁）"
    targets = api.get(f"/projects/{pid}/targets").json()
    assert targets[1]["translated_source_count"] == 1
    # 新语言进导出：ONLY_TEXT 每语言一份；ALL 合并包带两份译文
    texts = api.post(f"/projects/{pid}/outputs", json={"type": 1}).json()
    assert {o["target"]["language"]["code"] for o in texts} == {"zh-CN", "zh-TW"}
    zip_out = api.post(f"/projects/{pid}/outputs", json={"type": 0}).json()[0]
    assert zip_names(api.request("GET", zip_out["link"]).content) == [
        "images/p01.png",
        "project.json",
        "translations/zh-CN.fonts.txt",
        "translations/zh-CN.txt",
        "translations/zh-TW.fonts.txt",
        "translations/zh-TW.txt",
    ]
    assert len(api.get(f"/projects/{pid}/outputs").json()) == 3  # 2 txt + 1 zip

    # ---- 删目标语言 zh-TW ----
    removed = api.delete(f"/targets/{tw['id']}")
    assert removed.status_code == 200, removed.text
    r = removed.json()
    assert r["message"] == "删除成功"
    assert r["removed_language"] == "zh-TW" and r["removed_target_id"] == tw["id"]
    assert r["target_languages"] == ["zh-CN"]
    assert r["deleted_translations"] == 1 and r["deleted_checked"] == 0
    assert r["deleted_outputs"] == 2, "zh-TW 的 ONLY_TEXT + 过期合并包（ALL）被清"
    # 目标列表 / 项目详情反映
    assert [t["language"]["code"] for t in api.get(f"/projects/{pid}/targets").json()] == ["zh-CN"]
    assert api.get(f"/projects/{pid}").json()["target_count"] == 1
    # zh-TW 译文已删（不再配置 → 422；库里也没有）；zh-CN 译文 / 原文仍在
    assert api.get(f"/files/{fid}/sources", params={"target_id": "zh-TW"}).status_code == 422
    db = api.app.state.db
    assert db.query_one("SELECT COUNT(*) AS c FROM translation WHERE target_language = 'zh-TW'")["c"] == 0
    assert db.query_one("SELECT COUNT(*) AS c FROM translation WHERE target_language = 'zh-CN'")["c"] == 1
    assert api.get(f"/files/{fid}/sources", params={"target_id": zh["id"], "paging": "false"}).json()[0][
        "my_translation"
    ]["content"] == "你好"
    # 导出：只剩 zh-CN 的 txt；合并包已被清（避免下到含已删语言的过期包）；再导即恢复
    outs = api.get(f"/projects/{pid}/outputs").json()
    assert len(outs) == 1 and outs[0]["type"] == 1
    assert outs[0]["target"]["language"]["code"] == "zh-CN"
    assert api.request("GET", zip_out["link"]).status_code == 404
    again_txt = api.post(f"/projects/{pid}/outputs", json={"type": 1}).json()
    assert [o["target"]["language"]["code"] for o in again_txt] == ["zh-CN"]
    again_zip = api.post(f"/projects/{pid}/outputs", json={"type": 0}).json()[0]
    assert zip_names(api.request("GET", again_zip["link"]).content) == [
        "images/p01.png",
        "project.json",
        "translations/zh-CN.fonts.txt",
        "translations/zh-CN.txt",
    ]


def test_target_add_validation_and_last_language(api: Api):
    project = new_project(api, name="语言校验", targets=["zh-CN"], source="ja")
    pid = project["id"]
    zh = api.get(f"/projects/{pid}/targets").json()[0]

    same = api.post(f"/projects/{pid}/targets", json={"language": "ja"})
    assert same.status_code == 422 and same.json()["code"] == "TARGET_LANGUAGE_SAME_AS_SOURCE"
    assert "源语言" in same.json()["message"]
    dup = api.post(f"/projects/{pid}/targets", json={"language": "zh-CN"})
    assert dup.status_code == 409 and dup.json()["code"] == "TARGET_LANGUAGE_ALREADY_EXISTS"
    bad = api.post(f"/projects/{pid}/targets", json={"language": "xx-YY"})
    assert bad.status_code == 422 and bad.json()["code"] == "LANGUAGE_INVALID"
    assert "xx-YY" in bad.json()["message"]
    assert [t["language"]["code"] for t in api.get(f"/projects/{pid}/targets").json()] == ["zh-CN"]

    # 至少保留一个目标语言
    last = api.delete(f"/targets/{zh['id']}")
    assert last.status_code == 422 and last.json()["code"] == "TARGET_LAST_LANGUAGE"
    assert [t["language"]["code"] for t in api.get(f"/projects/{pid}/targets").json()] == ["zh-CN"]
    # 未知 target id / ObjectId 形态
    unknown = api.delete(f"/targets/t_{'0' * 26}")
    assert unknown.status_code == 404 and unknown.json()["code"] == "TARGET_NOT_FOUND"
    oid = api.delete(f"/targets/{OBJECTID}")
    assert oid.status_code == 400 and oid.json()["code"] == "LOCAL_ID_INVALID"


def test_target_add_clears_stale_merged_output(api: Api):
    """加目标语言后旧合并包（缺新语言）自动失效；ONLY_TEXT / 原文导出不受影响。"""
    project = new_project(api, name="合并包失效", targets=["zh-CN"])
    pid = project["id"]
    old_zip = api.post(f"/projects/{pid}/outputs", json={"type": 0}).json()[0]
    src = api.post(f"/projects/{pid}/outputs", json={"type": 2}).json()[0]
    txt = api.post(f"/projects/{pid}/outputs", json={"type": 1}).json()[0]
    assert api.delete(f"/targets/{api.get(f'/projects/{pid}/targets').json()[0]['id']}").status_code == 422

    added = api.post(f"/projects/{pid}/targets", json={"language": "en"})
    assert added.status_code == 200
    outs = {o["id"] for o in api.get(f"/projects/{pid}/outputs").json()}
    assert old_zip["id"] not in outs, "合并包（缺新语言）被清"
    assert src["id"] in outs and txt["id"] in outs, "原文 txt / 已有语言 txt 保留"
    assert api.request("GET", old_zip["link"]).status_code == 404
    new_zip = api.post(f"/projects/{pid}/outputs", json={"type": 0}).json()[0]
    assert (
        "translations/en.txt" in zip_names(api.request("GET", new_zip["link"]).content)
    )


def test_update_source_language(api: Api):
    project = new_project(api, name="改源语言", targets=["zh-CN"], source="ja")
    pid = project["id"]
    zh = api.get(f"/projects/{pid}/targets").json()[0]
    fid = upload_file(api, pid, "p01.png")["id"]
    sid = create_source(api, fid, content="原文")["id"]
    api.post(f"/sources/{sid}/translations", json={"content": "译文", "target_id": zh["id"]})

    # ja → ko
    res = api.put(f"/projects/{pid}", json={"source_language": "ko"})
    assert res.status_code == 200, res.text
    assert res.json()["source_language"]["code"] == "ko"
    assert res.json()["source_language"]["i18n_name"] == "韩语"
    detail = api.get(f"/projects/{pid}").json()
    assert detail["source_language"]["code"] == "ko" and detail["target_languages"] == ["zh-CN"]
    # 不能与目标语言相同
    same = api.put(f"/projects/{pid}", json={"source_language": "zh-CN"})
    assert same.status_code == 422 and same.json()["code"] == "SOURCE_LANGUAGE_IN_TARGETS"
    # 未知语言
    bad = api.put(f"/projects/{pid}", json={"source_language": "xx-YY"})
    assert bad.status_code == 422 and bad.json()["code"] == "LANGUAGE_INVALID"
    # 原源语言 ja 现在可当目标语言加；当前源语言 ko 不行
    assert api.post(f"/projects/{pid}/targets", json={"language": "ja"}).status_code == 200
    ko_target = api.post(f"/projects/{pid}/targets", json={"language": "ko"})
    assert ko_target.status_code == 422 and ko_target.json()["code"] == "TARGET_LANGUAGE_SAME_AS_SOURCE"
    # 已有译文不受影响
    rows = api.get(f"/files/{fid}/sources", params={"target_id": zh["id"], "paging": "false"}).json()
    assert rows[0]["my_translation"]["content"] == "译文"
    # 导出 project.json 的 source_language 同步更新
    out = api.post(f"/projects/{pid}/outputs", json={"type": 0}).json()[0]
    with zipfile.ZipFile(io.BytesIO(api.request("GET", out["link"]).content)) as zf:
        pj = json.loads(zf.read("project.json"))
    assert pj["source_language"] == "ko"
    assert sorted(pj["target_languages"]) == ["ja", "zh-CN"]


# ---------------------------------------------------------------------------
# 11. 本地单项目限额（task-92：默认 1000 页 / 2048 MB + 本地可调 + 真拦截）
# ---------------------------------------------------------------------------
def test_local_limits_defaults_and_policy(api: Api):
    project = new_project(api, name="限额默认")
    pid = project["id"]

    limits = api.get("/limits")
    assert limits.status_code == 200, limits.text
    lim = limits.json()
    assert lim["max_pages_per_project"] == 1000
    assert lim["max_project_size_mb"] == 2048
    assert lim["max_project_size_kb"] == 2048 * 1024
    assert lim["defaults"] == {"max_pages_per_project": 1000, "max_project_size_mb": 2048}
    assert lim["stored_in"] == "config.toml" and lim["uploaded_to_server"] is False

    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["upload_original"] is True and policy["can_upload_original"] is True
    assert policy["max_pages_per_project"] == 1000
    assert policy["max_project_size_kb"] == 2048 * 1024
    assert policy["max_avg_file_size_kb"] == 2048 * 1024  # 本地不设平均上限（= 总上限）
    assert policy["source"] == "LOCAL"
    assert policy["project_image_count"] == 0 and policy["project_image_size_kb"] == 0

    # 上传 1 张后用量随策略返回
    upload_file(api, pid, "p01.png")
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["project_image_count"] == 1 and policy["project_image_size_kb"] >= 1


def test_local_limits_put_persists_and_preserves_other_toml_sections(api: Api):
    data_dir = api.app.state.storage.root
    config_path = data_dir / "config.toml"
    config_path.write_text(
        '[server]\nurl = "http://127.0.0.1:5000"\ntoken = "secret"\n\n[llm]\nprovider = "ollama"\n',
        encoding="utf-8",
    )
    pid = new_project(api, name="限额保存")["id"]

    # 非法值 → 422 LIMITS_INVALID（中文），不落盘
    for payload in (
        {"max_pages_per_project": 0},
        {"max_pages_per_project": 100_001},
        {"max_project_size_mb": 0},
        {"max_project_size_mb": 102_401},
        {},
    ):
        bad = api.put("/limits", json=payload)
        assert bad.status_code == 422, (payload, bad.text)
        assert bad.json()["code"] == "LIMITS_INVALID"
    assert "[limits]" not in config_path.read_text(encoding="utf-8")
    assert api.get("/limits").json()["max_pages_per_project"] == 1000

    # 保存：2 页 / 1 MB
    saved = api.put("/limits", json={"max_pages_per_project": 2, "max_project_size_mb": 1})
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["saved"] is True
    assert body["max_pages_per_project"] == 2 and body["max_project_size_mb"] == 1
    assert body["max_project_size_kb"] == 1024
    text = config_path.read_text(encoding="utf-8")
    assert "[limits]" in text
    assert "max_pages_per_project = 2" in text and "max_project_size_mb = 1" in text
    # 其它段与注释原样保留
    assert '[server]\nurl = "http://127.0.0.1:5000"\ntoken = "secret"' in text
    assert '[llm]\nprovider = "ollama"' in text

    # upload-policy 立即反映（无需重启）
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["max_pages_per_project"] == 2
    assert policy["max_project_size_kb"] == 1024
    assert policy["max_avg_file_size_kb"] == 1024

    # 部分更新：只改体积
    partial = api.put("/limits", json={"max_project_size_mb": 3})
    assert partial.status_code == 200
    assert partial.json()["max_pages_per_project"] == 2
    assert partial.json()["max_project_size_mb"] == 3
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert (policy["max_pages_per_project"], policy["max_project_size_kb"]) == (2, 3072)
    # 重置回默认（恢复默认按钮走同一 PUT）
    reset = api.put("/limits", json={"max_pages_per_project": 1000, "max_project_size_mb": 2048})
    assert reset.status_code == 200 and reset.json()["max_pages_per_project"] == 1000


def test_local_limits_persist_across_reopen(tmp_path: Path):
    data_dir = tmp_path / "ws"
    app1 = create_app(data_dir=data_dir)
    api1 = Api(app1)
    try:
        assert api1.put("/limits", json={"max_pages_per_project": 7, "max_project_size_mb": 5}).status_code == 200
    finally:
        app1.state.db.close()

    app2 = create_app(data_dir=data_dir)
    api2 = Api(app2)
    try:
        lim = api2.get("/limits").json()
        assert (lim["max_pages_per_project"], lim["max_project_size_mb"]) == (7, 5)
        pid = new_project(api2, name="重启后限额")["id"]
        policy = api2.get(f"/projects/{pid}/upload-policy").json()
        assert (policy["max_pages_per_project"], policy["max_project_size_kb"]) == (7, 5 * 1024)
    finally:
        app2.state.db.close()


def test_local_page_limit_blocks_upload_with_numbers(api: Api):
    pid = new_project(api, name="限额-页数")["id"]
    upload_file(api, pid, "p01.png")
    upload_file(api, pid, "p02.png")
    assert api.put("/limits", json={"max_pages_per_project": 2}).status_code == 200
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["max_pages_per_project"] == 2 and policy["project_image_count"] == 2

    blocked = api.post(
        f"/projects/{pid}/files",
        files={"file": ("p03.png", make_png(color=(1, 2, 3)), "image/png")},
    )
    assert blocked.status_code == 422, blocked.text
    body = blocked.json()
    assert body["code"] == "LOCAL_LIMIT_PAGES" and body["reason"] == "LOCAL_LIMIT_PAGES"
    assert (
        body["limit"],
        body["current"],
        body["adding"],
        body["expected"],
        body["exceeded"],
        body["unit"],
    ) == (2, 2, 1, 3, 1, "page")
    msg = body["message"]
    assert "p03.png" in msg
    for piece in ("超过本地单项目页数上限", "当前 2 页", "本次 +1 页", "上限 2 页", "超出 1 页", "本地限制"):
        assert piece in msg, (piece, msg)
    assert [f["name"] for f in api.get(f"/projects/{pid}/files").json()] == ["p01.png", "p02.png"]

    # 调大 → 第 3 页可传；第 4 页再被拦（新上限）
    assert api.put("/limits", json={"max_pages_per_project": 3}).status_code == 200
    upload_file(api, pid, "p03.png", make_png(color=(1, 2, 3)))
    assert len(api.get(f"/projects/{pid}/files").json()) == 3
    blocked2 = api.post(
        f"/projects/{pid}/files", files={"file": ("p04.png", make_png(color=(4, 5, 6)), "image/png")}
    )
    assert blocked2.status_code == 422
    b2 = blocked2.json()
    assert b2["code"] == "LOCAL_LIMIT_PAGES"
    assert (b2["current"], b2["limit"], b2["expected"], b2["exceeded"]) == (3, 3, 4, 1)
    assert "当前 3 页" in b2["message"] and "上限 3 页" in b2["message"]


def test_local_size_limit_blocks_upload_with_numbers(api: Api):
    pid = new_project(api, name="限额-体积")["id"]
    assert api.put("/limits", json={"max_project_size_mb": 1}).status_code == 200
    upload_file(api, pid, "small.png", make_png())
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    current_kb = policy["project_image_size_kb"]
    assert current_kb >= 1 and policy["max_project_size_kb"] == 1024

    big = make_big_png()
    big_kb = max(1, -(-len(big) // 1024))
    assert big_kb > 1024, f"测试图需要 >1MB，实际 {big_kb} KB"
    blocked = api.post(f"/projects/{pid}/files", files={"file": ("big.png", big, "image/png")})
    assert blocked.status_code == 422, blocked.text
    body = blocked.json()
    assert body["code"] == "LOCAL_LIMIT_SIZE" and body["reason"] == "LOCAL_LIMIT_SIZE"
    assert body["unit"] == "kb"
    assert body["limit"] == 1024
    assert body["current"] == current_kb
    assert body["adding"] == big_kb
    assert body["expected"] == current_kb + big_kb
    assert body["exceeded"] == current_kb + big_kb - 1024
    msg = body["message"]
    for piece in (
        "big.png",
        "超过本地单项目体积上限",
        "当前 ",
        "本次 +",
        "上限 1 MB（1024 KB）",
        "超出 ",
        "JPG / WebP",
    ):
        assert piece in msg, (piece, msg)
    # 被拦的图没落库、没进 storage 引用
    assert [f["name"] for f in api.get(f"/projects/{pid}/files").json()] == ["small.png"]
    # 调大体积上限 → 同一张图可传
    assert api.put("/limits", json={"max_project_size_mb": 4}).status_code == 200
    uploaded = upload_file(api, pid, "big.png", big)
    assert uploaded["name"] == "big.png"
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["project_image_count"] == 2 and policy["project_image_size_kb"] == current_kb + big_kb


# ---------------------------------------------------------------------------
# task-254：简/繁化（翻译/校对顶栏按钮的后端）+ 新增目标语言自动繁简带入
# ---------------------------------------------------------------------------
def test_fanjian_converts_content_and_proofread_for_target(api: Api):
    """目标 zh-TW → s2twp：译文与校对内容都转；其它语言 / 其它文件 / 原文 / 选定都不动。"""
    project = new_project(api, name="简繁化-台湾", targets=["zh-TW", "en"])
    pid = project["id"]
    targets = {t["language"]["code"]: t for t in api.get(f"/projects/{pid}/targets").json()}
    tw, en = targets["zh-TW"], targets["en"]
    fid = upload_file(api, pid, "p01.png")["id"]
    fid2 = upload_file(api, pid, "p02.png")["id"]
    s1 = create_source(api, fid, content="原文一")["id"]
    s2 = create_source(api, fid, content="原文二")["id"]
    s3 = create_source(api, fid, content="原文三")["id"]
    s_other = create_source(api, fid2, content="另一页")["id"]

    t1 = api.post(
        f"/sources/{s1}/translations",
        json={"content": "这个软件很好用，鼠标点里面。", "target_id": tw["id"]},
    ).json()
    api.put(
        f"/translations/{t1['id']}",
        json={"proofread_content": "预设在里面，硬盘已就绪。", "selected": True},
    )
    api.post(
        f"/sources/{s2}/translations",
        json={"content": "网络和服务器", "target_id": tw["id"]},
    )
    # 英文目标译文（不应被转）
    api.post(
        f"/sources/{s1}/translations",
        json={"content": "This software is great.", "target_id": en["id"]},
    )
    # 另一页（传 file_id 时不应被转）
    t_other = api.post(
        f"/sources/{s_other}/translations",
        json={"content": "这个软件", "target_id": tw["id"]},
    ).json()

    # 非中文目标 → 422；缺目标 → 422；未知文件 → 404；未知目标 → 404；未配置语言 → 422
    res = api.post(f"/projects/{pid}/fanjian", json={"target_id": en["id"], "file_id": fid})
    assert res.status_code == 422 and res.json()["code"] == "FANJIAN_UNSUPPORTED_LANGUAGE"
    res = api.post(f"/projects/{pid}/fanjian", json={"file_id": fid})
    assert res.status_code == 422 and res.json()["code"] == "TARGET_REQUIRED"
    res = api.post(
        f"/projects/{pid}/fanjian",
        json={"target_id": tw["id"], "file_id": "f_" + "0" * 26},
    )
    assert res.status_code == 404 and res.json()["code"] == "FILE_NOT_FOUND"
    res = api.post(
        f"/projects/{pid}/fanjian", json={"target_id": "t_" + "0" * 26, "file_id": fid}
    )
    assert res.status_code == 404 and res.json()["code"] == "TARGET_NOT_FOUND"
    res = api.post(
        f"/projects/{pid}/fanjian", json={"target_language": "ja", "file_id": fid}
    )
    assert res.status_code == 422 and res.json()["code"] == "TARGET_LANGUAGE_NOT_CONFIGURED"

    # 正常：按 target_id + file_id → 只转当前文件
    res = api.post(f"/projects/{pid}/fanjian", json={"target_id": tw["id"], "file_id": fid})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["converted"] == 2
    assert body["converted_content"] == 2 and body["converted_proofread"] == 1
    assert body["changed"] == 2
    assert body["direction"]["config"] == "s2twp"
    assert body["direction"]["label"] == "简→繁（台湾用词）"
    assert body["direction"]["to"] == "traditional"
    assert body["target_language"] == "zh-TW" and body["file_id"] == fid

    rows = {r["id"]: r for r in list_sources(api, fid, tw["id"])}
    tr1 = rows[s1]["my_translation"]
    assert tr1["id"] == t1["id"]  # 原地改，id 不变（前端 focusedTranslation 不失效）
    assert tr1["content"] == "這個軟體很好用，滑鼠點裡面。"
    assert tr1["proofread_content"] == "預設在裡面，硬碟已就緒。"
    # selected / selector 保持
    assert tr1["selected"] is True and tr1["selector"]["id"] == "local-user"
    assert tr1["user"]["id"] == "local-user"
    assert rows[s2]["my_translation"]["content"] == "網路和伺服器"
    assert "my_translation" not in rows[s3]  # 没译文的行不造
    # 原文不动
    assert rows[s1]["content"] == "原文一"
    # 英文目标 / 另一页 zh-TW 都没动
    assert (
        list_sources(api, fid, en["id"])[0]["my_translation"]["content"]
        == "This software is great."
    )
    other_rows = list_sources(api, fid2, tw["id"])
    assert other_rows[0]["my_translation"]["content"] == "这个软件"
    assert other_rows[0]["my_translation"]["id"] == t_other["id"]

    # 不传 file_id → 整个项目（另一页也被转）；target_language 形式同样可用
    res = api.post(f"/projects/{pid}/fanjian", json={"target_language": "zh-TW"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["file_id"] is None
    assert body["converted"] == 3  # 当前文件 2 条 + 另一页 1 条
    assert list_sources(api, fid2, tw["id"])[0]["my_translation"]["content"] == "這個軟體"


def test_fanjian_scope_content_vs_proofread(api: Api):
    """scope：content 只转译文 / proofread 只转校对内容 / all 都转（默认）。"""
    project = new_project(api, name="简繁化-scope", targets=["zh-TW"])
    pid = project["id"]
    tw = api.get(f"/projects/{pid}/targets").json()[0]
    fid = upload_file(api, pid, "p01.png")["id"]
    sid = create_source(api, fid, content="原文")["id"]
    tr = api.post(
        f"/sources/{sid}/translations", json={"content": "软件", "target_id": tw["id"]}
    ).json()
    api.put(f"/translations/{tr['id']}", json={"proofread_content": "鼠标"})

    res = api.post(
        f"/projects/{pid}/fanjian",
        json={"target_id": tw["id"], "file_id": fid, "scope": "content"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["scope"] == "content"
    assert body["converted"] == 1 and body["converted_content"] == 1
    assert body["converted_proofread"] == 0
    row = list_sources(api, fid, tw["id"])[0]["my_translation"]
    assert row["content"] == "軟體" and row["proofread_content"] == "鼠标"

    res = api.post(
        f"/projects/{pid}/fanjian",
        json={"target_id": tw["id"], "file_id": fid, "scope": "proofread"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["converted"] == 1 and body["converted_content"] == 0
    assert body["converted_proofread"] == 1
    row = list_sources(api, fid, tw["id"])[0]["my_translation"]
    assert row["content"] == "軟體" and row["proofread_content"] == "滑鼠"

    # 已是目标字形 → 再转 changed=0，但仍计入 converted（行里有可转换字段）
    res = api.post(f"/projects/{pid}/fanjian", json={"target_id": tw["id"], "file_id": fid})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["converted"] == 1 and body["changed"] == 0


def test_target_add_auto_convert_carries_translations(api: Api):
    """zh-TW 已有译文 → 新增 zh-CN + auto_convert：tw2sp 转换后带入新语言（selected=False、原文不动）。"""
    project = new_project(api, name="自动繁简带入", targets=["zh-TW"])
    pid = project["id"]
    tw = api.get(f"/projects/{pid}/targets").json()[0]
    fid = upload_file(api, pid, "p01.png")["id"]
    s1 = create_source(api, fid, content="原文一")["id"]
    s2 = create_source(api, fid, content="原文二")["id"]
    s3 = create_source(api, fid, content="原文三")["id"]
    t1 = api.post(
        f"/sources/{s1}/translations",
        json={"content": "這個軟體很好用，滑鼠點裡面。", "target_id": tw["id"]},
    ).json()
    api.put(f"/translations/{t1['id']}", json={"proofread_content": "伺服器", "selected": True})
    api.post(
        f"/sources/{s2}/translations", json={"content": "網路", "target_id": tw["id"]}
    )

    added = api.post(
        f"/projects/{pid}/targets", json={"language": "zh-CN", "auto_convert": True}
    )
    assert added.status_code == 200, added.text
    body = added.json()
    auto = body["auto_convert"]
    assert auto["requested"] is True and auto["converted"] == 2
    assert auto["from"] == "zh-TW" and auto["to"] == "zh-CN"
    assert auto["direction"]["config"] == "tw2sp" and auto["direction"]["to"] == "simplified"
    new_target = body["target"]
    assert new_target["language"]["code"] == "zh-CN"
    assert new_target["translated_source_count"] == 2  # 缓存计数反映带入的译文
    assert [t["language"]["code"] for t in api.get(f"/projects/{pid}/targets").json()] == [
        "zh-TW",
        "zh-CN",
    ]

    rows = {r["id"]: r for r in list_sources(api, fid, new_target["id"])}
    new1 = rows[s1]["my_translation"]
    assert new1["content"] == "这个软件很好用，鼠标点里面。"
    assert new1["proofread_content"] == "服务器"
    assert new1["selected"] is False and new1["selector"] is None
    assert new1["user"]["id"] == "local-user"
    assert new1["target"]["id"] == new_target["id"]
    assert rows[s2]["my_translation"]["content"] == "网络"
    assert "my_translation" not in rows[s3]
    # 原文（共享）/ 原 zh-TW 译文与选定都不动
    assert rows[s1]["content"] == "原文一"
    tw_rows = {r["id"]: r for r in list_sources(api, fid, tw["id"])}
    assert tw_rows[s1]["my_translation"]["content"] == "這個軟體很好用，滑鼠點裡面。"
    assert tw_rows[s1]["my_translation"]["selected"] is True

    # 不传 auto_convert → 老行为：仅加语言，不带译文
    plain = api.post(f"/projects/{pid}/targets", json={"language": "en"})
    assert plain.status_code == 200
    assert "auto_convert" not in plain.json()
    assert plain.json()["target"]["translated_source_count"] == 0


def test_target_add_auto_convert_from_simplified_to_taiwan(api: Api):
    """反向：zh-CN → 新增 zh-TW + auto_convert → s2twp（台湾用词）带入。"""
    project = new_project(api, name="自动繁简带入-台湾", targets=["zh-CN"])
    pid = project["id"]
    cn = api.get(f"/projects/{pid}/targets").json()[0]
    fid = upload_file(api, pid, "p01.png")["id"]
    sid = create_source(api, fid, content="原文")["id"]
    api.post(
        f"/sources/{sid}/translations",
        json={"content": "这个软件好玩，鼠标点里面，服务器很快。", "target_id": cn["id"]},
    )
    added = api.post(
        f"/projects/{pid}/targets", json={"language": "zh-TW", "auto_convert": True}
    )
    assert added.status_code == 200, added.text
    auto = added.json()["auto_convert"]
    assert auto["converted"] == 1 and auto["from"] == "zh-CN" and auto["to"] == "zh-TW"
    assert auto["direction"]["config"] == "s2twp"
    row = list_sources(api, fid, added.json()["target"]["id"])[0]["my_translation"]
    assert row["content"] == "這個軟體好玩，滑鼠點裡面，伺服器很快。"
    assert row["selected"] is False


def test_target_add_auto_convert_no_counterpart_or_no_translations(api: Api):
    """无相反中文变体 / 非中文 / 来源没有译文 → 照常添加目标语言，不转换，并给出原因。"""
    # 无相反变体：项目里只有 en，加 zh-TW + auto_convert
    project = new_project(api, name="无对照", targets=["en"])
    pid = project["id"]
    en = api.get(f"/projects/{pid}/targets").json()[0]
    fid = upload_file(api, pid, "p01.png")["id"]
    sid = create_source(api, fid, content="原文")["id"]
    api.post(
        f"/sources/{sid}/translations", json={"content": "hello", "target_id": en["id"]}
    )
    added = api.post(
        f"/projects/{pid}/targets", json={"language": "zh-TW", "auto_convert": True}
    )
    assert added.status_code == 200, added.text
    auto = added.json()["auto_convert"]
    assert auto["converted"] == 0 and auto["reason"] == "no_counterpart"
    assert auto["from"] is None
    assert "未带入" in auto["message"]
    assert [t["language"]["code"] for t in api.get(f"/projects/{pid}/targets").json()] == [
        "en",
        "zh-TW",
    ]
    assert "my_translation" not in list_sources(api, fid, added.json()["target"]["id"])[0]

    # 非中文目标 + auto_convert → 照常添加，reason=unsupported_language
    ko_added = api.post(
        f"/projects/{pid}/targets", json={"language": "ko", "auto_convert": True}
    )
    assert ko_added.status_code == 200
    assert ko_added.json()["auto_convert"]["reason"] == "unsupported_language"
    assert ko_added.json()["auto_convert"]["converted"] == 0

    # 有相反中文变体但来源没有译文 → no_translations，照常添加
    project2 = new_project(api, name="空来源", targets=["zh-TW"])
    pid2 = project2["id"]
    added2 = api.post(
        f"/projects/{pid2}/targets", json={"language": "zh-CN", "auto_convert": True}
    )
    assert added2.status_code == 200
    auto2 = added2.json()["auto_convert"]
    assert auto2["from"] == "zh-TW" and auto2["converted"] == 0
    assert auto2["reason"] == "no_translations"
    assert [t["language"]["code"] for t in api.get(f"/projects/{pid2}/targets").json()] == [
        "zh-TW",
        "zh-CN",
    ]


# ---------------------------------------------------------------------------
# task-256：语言目录去重（中文只保留 zh-CN / zh-HK / zh-TW）+ alias 归一 + 旧数据兼容
# ---------------------------------------------------------------------------
def test_languages_catalog_three_chinese_variants(api: Api):
    """`GET /languages`：中文只有 简体 / 香港繁 / 台湾繁 各 1 个，没有 zh-Hans / zh-Hant 重复项。"""
    res = api.get("/languages")
    assert res.status_code == 200
    items = res.json()
    codes = [item["code"] for item in items]
    assert codes == ["ja", "zh-CN", "zh-HK", "zh-TW", "en", "ko"]
    assert [c for c in codes if c.startswith("zh")] == ["zh-CN", "zh-HK", "zh-TW"]
    by_code = {item["code"]: item for item in items}
    assert by_code["zh-CN"]["i18n_name"] == "中文（简体）"
    assert by_code["zh-HK"]["i18n_name"] == "中文（繁体·香港）"
    assert by_code["zh-HK"]["en_name"] == "Chinese (Traditional, Hong Kong)"
    assert by_code["zh-HK"]["code"] == "zh-HK" and by_code["zh-HK"]["no_space"] is True
    assert by_code["zh-TW"]["i18n_name"] == "中文（繁体）"
    assert "zh-Hans" not in codes and "zh-Hant" not in codes


def test_language_catalog_dedupes_legacy_zh_aliases(api: Api):
    """旧项目 target=zh-Hans（不迁移）→ 不出现在语言目录；显示仍是「中文（简体）」；不能重复加简体。"""
    project = new_project(api, targets=["zh-CN", "zh-TW"])
    pid = project["id"]
    db = api.app.state.db
    # 模拟 P0 旧数据：直接把目标语言改成 zh-Hans（绕过 API 归一）
    with db.transaction() as conn:
        conn.execute(
            "UPDATE project SET target_languages_json = ? WHERE pid = ?",
            ('["zh-Hans", "zh-TW"]', pid),
        )
    # 语言目录仍然只有 3 个中文变体（zh-Hans 归一为 zh-CN → 不出现额外选项）
    codes = [item["code"] for item in api.get("/languages").json()]
    assert codes == ["ja", "zh-CN", "zh-HK", "zh-TW", "en", "ko"]
    # 目标列表如实返回旧 code（不迁移数据），但显示名正确
    targets = api.get(f"/projects/{pid}/targets").json()
    assert [t["language"]["code"] for t in targets] == ["zh-Hans", "zh-TW"]
    assert targets[0]["language"]["i18n_name"] == "中文（简体）"
    assert targets[1]["language"]["i18n_name"] == "中文（繁体）"
    # 已有 zh-Hans（=简体）时再添加 zh-CN / zh-Hans → 409，不产生第二个简体目标
    for payload in ({"language": "zh-CN"}, {"language": "zh-Hans"}):
        res = api.post(f"/projects/{pid}/targets", json=payload)
        assert res.status_code == 409, res.text
        assert res.json()["code"] == "TARGET_LANGUAGE_ALREADY_EXISTS"
        assert res.json()["existing_language"] == "zh-Hans"
    assert [t["language"]["code"] for t in api.get(f"/projects/{pid}/targets").json()] == [
        "zh-Hans",
        "zh-TW",
    ]
    # 旧 target 仍可正常读写（target id 由旧 code 派生）；用 canonical 别名 zh-CN 也能解析到它
    legacy = targets[0]
    fid = upload_file(api, pid)["id"]
    sid = create_source(api, fid, content="原文")["id"]
    tr = api.post(f"/sources/{sid}/translations", json={"content": "译文", "target_id": legacy["id"]})
    assert tr.status_code == 200 and tr.json()["target"]["language"]["code"] == "zh-Hans"
    rows = list_sources(api, fid, "zh-CN")  # 别名 zh-CN → 旧 zh-Hans target
    assert rows[0]["my_translation"]["content"] == "译文"


def test_create_target_normalizes_zh_aliases(api: Api):
    """POST targets 传 alias：zh-Hans→zh-CN、zh-Hant-HK→zh-HK、zh-Hant→zh-TW；同义重复 → 409。"""
    project = new_project(api, targets=["zh-CN"])
    pid = project["id"]
    # zh-Hans = zh-CN（已存在）→ 409（不新增重复简体）
    dup = api.post(f"/projects/{pid}/targets", json={"language": "zh-Hans"})
    assert dup.status_code == 409 and dup.json()["code"] == "TARGET_LANGUAGE_ALREADY_EXISTS"
    # zh-Hant-HK = zh-HK（未存在）→ 归一后新增 zh-HK
    hk = api.post(f"/projects/{pid}/targets", json={"language": "zh-Hant-HK"})
    assert hk.status_code == 200, hk.text
    assert hk.json()["target"]["language"]["code"] == "zh-HK"
    assert hk.json()["target"]["language"]["i18n_name"] == "中文（繁体·香港）"
    # zh-Hant → zh-TW（未存在，新增）
    tw = api.post(f"/projects/{pid}/targets", json={"language": "zh-Hant"})
    assert tw.status_code == 200 and tw.json()["target"]["language"]["code"] == "zh-TW"
    # 再来一次同义别名 / 已存在 canonical → 409（不产生重复）
    assert api.post(f"/projects/{pid}/targets", json={"language": "zh-Hant-TW"}).status_code == 409
    assert api.post(f"/projects/{pid}/targets", json={"language": "zh-HK"}).status_code == 409
    assert api.post(f"/projects/{pid}/targets", json={"language": "zh-Hant-HK"}).status_code == 409
    assert [t["language"]["code"] for t in api.get(f"/projects/{pid}/targets").json()] == [
        "zh-CN",
        "zh-HK",
        "zh-TW",
    ]
    # 源语言判断也按 canonical：源语言 zh-Hans 归一为 zh-CN 后不能加 zh-Hans
    project2 = new_project(api, name="源语言别名", targets=["en"], source="zh-Hans")
    detail = api.get(f"/projects/{project2['id']}").json()
    assert detail["source_language"]["code"] == "zh-CN"
    same = api.post(f"/projects/{project2['id']}/targets", json={"language": "zh-Hans"})
    assert same.status_code == 422 and same.json()["code"] == "TARGET_LANGUAGE_SAME_AS_SOURCE"


def test_create_project_normalizes_zh_alias_targets(api: Api):
    """新建项目 target_languages 里的别名归一 + 去重（zh-Hans/zh-Hant-HK/zh-Hant/zh-CN → 3 个 canonical）。"""
    project = new_project(
        api,
        name="别名目标归一",
        targets=["zh-Hans", "zh-Hant-HK", "zh-Hant", "zh-CN"],
    )
    assert project["target_languages"] == ["zh-CN", "zh-HK", "zh-TW"]
    assert project["target_count"] == 3


def test_fanjian_accepts_canonical_alias_target_language(api: Api):
    """fanjian 的 target_language 也按 canonical 匹配（项目 zh-TW，传 zh-Hant）。"""
    project = new_project(api, name="别名 fanjian", targets=["zh-TW"])
    pid = project["id"]
    tw = api.get(f"/projects/{pid}/targets").json()[0]
    fid = upload_file(api, pid)["id"]
    sid = create_source(api, fid, content="原文")["id"]
    api.post(f"/sources/{sid}/translations", json={"content": "软件里面", "target_id": tw["id"]})
    res = api.post(f"/projects/{pid}/fanjian", json={"target_language": "zh-Hant", "file_id": fid})
    assert res.status_code == 200, res.text
    assert res.json()["target_language"] == "zh-TW"
    assert res.json()["direction"]["config"] == "s2twp"
    row = list_sources(api, fid, tw["id"])[0]["my_translation"]
    assert row["content"] == "軟體裡面"


# ---------------------------------------------------------------------------
# task-305：source.text_direction（手动横竖排持久化）
# ---------------------------------------------------------------------------
def test_source_text_direction_persist_aliases_and_clear(api: Api):
    """嵌字模式「切换为横排/竖排」→ PUT /sources/{slid} {textDirection: ...} 持久化，可读回/可清空。

    约束：add-only `source.text_direction`（NULL=自动跟随框 bbox）；GET sources 带 `text_direction`；
    PUT 接受 text_direction / textDirection / manual_orientation / manualOrientation 别名；
    null / "auto" / "" 清回自动；非法值 422 TEXT_DIRECTION_INVALID；其它字段不受影响；dirty=1、updated_at 更新。
    """
    project = new_project(api, name="手动横竖排")
    fid = upload_file(api, project["id"])["id"]
    sid = create_source(api, fid, content="原文")["id"]
    api.put(f"/sources/{sid}", json={"x": 0.3, "y": 0.2, "vertices": BOX})
    before = list_sources(api, fid)[0]
    assert before["text_direction"] is None, "默认 = 自动（NULL）"
    ts_before = api.app.state.db.query_one("SELECT updated_at FROM source WHERE slid = ?", (sid,))["updated_at"]

    # 前端 toUnderScoreCase({textDirection:'horizontal'}) → text_direction
    r = api.put(f"/sources/{sid}", json={"text_direction": "horizontal"})
    assert r.status_code == 200, r.text
    assert r.json()["text_direction"] == "horizontal"
    assert r.json()["vertices"] == BOX and r.json()["position_type"] == 1
    row = list_sources(api, fid)[0]
    assert row["text_direction"] == "horizontal"
    dbrow = api.app.state.db.query_one("SELECT text_direction, dirty, updated_at, fid FROM source WHERE slid = ?", (sid,))
    assert dbrow["text_direction"] == "horizontal" and dbrow["dirty"] == 1
    assert dbrow["updated_at"] >= ts_before
    # 持久化后再次 GET / 重新建 Api（相当于重启）仍保留
    assert api.get(f"/files/{fid}/sources", params={"target_id": "zh-CN", "paging": "false"}).json()[0]["text_direction"] == "horizontal"

    # 别名：textDirection / manual_orientation / manualOrientation
    for alias, val in (("textDirection", "vertical"), ("manual_orientation", "horizontal"), ("manualOrientation", "vertical")):
        rr = api.put(f"/sources/{sid}", json={alias: val})
        assert rr.status_code == 200, f"{alias}: {rr.text}"
        assert rr.json()["text_direction"] == val, alias
        assert list_sources(api, fid)[0]["text_direction"] == val

    # 只改其它字段（不带 text_direction）→ 不清掉已有手动方向
    only_content = api.put(f"/sources/{sid}", json={"content": "改原文"})
    assert only_content.status_code == 200
    assert only_content.json()["text_direction"] == "vertical"

    # 清回自动：null / "" / "auto"
    for clear_value in (None, "", "auto"):
        api.put(f"/sources/{sid}", json={"text_direction": "vertical"})
        assert list_sources(api, fid)[0]["text_direction"] == "vertical"
        res = api.put(f"/sources/{sid}", json={"text_direction": clear_value})
        assert res.status_code == 200, res.text
        assert res.json()["text_direction"] is None, f"clear with {clear_value!r}"
        assert list_sources(api, fid)[0]["text_direction"] is None

    # 非法值 → 422 可读错误；不写入（仍 None）
    bad = api.put(f"/sources/{sid}", json={"text_direction": "diagonal"})
    assert bad.status_code == 422
    assert bad.json()["code"] == "TEXT_DIRECTION_INVALID"
    assert list_sources(api, fid)[0]["text_direction"] is None

    # 大小写/空白容错
    ok = api.put(f"/sources/{sid}", json={"text_direction": "  Vertical "})
    assert ok.status_code == 200 and ok.json()["text_direction"] == "vertical"

    # 新建 source 也可带 text_direction
    created = create_source(api, fid, x=0.6, y=0.6, text_direction="horizontal")
    assert created["text_direction"] == "horizontal"


def test_source_text_direction_survives_other_edits_and_default_null(api: Api):
    """旧库迁移：source 表已有 text_direction 列（NULL 默认）；未带该字段的 PUT 不改它。"""
    db = api.app.state.db
    cols = {row[1] for row in db.conn.execute("PRAGMA table_info(source)").fetchall()}
    assert "text_direction" in cols
    project = new_project(api, name="列存在")
    fid = upload_file(api, project["id"])["id"]
    sid = create_source(api, fid, content="x")["id"]
    assert list_sources(api, fid)[0]["text_direction"] is None
    api.put(f"/sources/{sid}", json={"text_direction": "horizontal"})
    api.put(f"/sources/{sid}", json={"vertices": BOX})
    assert list_sources(api, fid)[0]["text_direction"] == "horizontal"
