"""P0 核心验收：**离线工作区**端到端测试。

验收口径（决策 §L23 / task-46）：
1. 建项目（不需要账号、不连服务器）
2. 导入图片（2 张，列表正确，原图可回读）
3. 画框 → 写 8 浮点归一化 vertices → 读回一致
4. **关库再开 → 数据仍在**（重启后还在）
5. 断言本地 ID 是 `p_/f_/s_<ULID>` 且**不是** 24 位 hex
6. 断言**全程零网络**（ASGI 直连，不启端口；非回环 socket 一律拦截）

运行：
    .venv\\Scripts\\python.exe -m pytest tests -v
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import socket
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client import __version__
from moeflow_client.app import create_app
from moeflow_client.ids import is_local_id, is_objectid_hex

API = "/local/v1"
OBJECTID_RE = re.compile(r"^[0-9a-fA-F]{24}$")
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")

# ---------------------------------------------------------------------------
# 零网络守卫：任何非回环 socket 连出 / DNS 解析都直接失败，并记录
# ---------------------------------------------------------------------------
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", ""}


def _host_of(address) -> str:
    if isinstance(address, tuple):
        return str(address[0])
    return str(address)


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    attempts: list[tuple[str, object]] = []
    real_connect = socket.socket.connect
    real_create_connection = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def _is_local(host: str) -> bool:
        return host in _LOCAL_HOSTS or host.startswith("127.")

    def guarded_connect(self, address, *args, **kwargs):
        host = _host_of(address)
        if _is_local(host):
            return real_connect(self, address, *args, **kwargs)
        attempts.append(("connect", address))
        raise AssertionError(f"P0 测试禁止外部网络访问: connect({address!r})")

    def guarded_create_connection(address, *args, **kwargs):
        host = _host_of(address)
        if _is_local(host):
            return real_create_connection(address, *args, **kwargs)
        attempts.append(("create_connection", address))
        raise AssertionError(f"P0 测试禁止外部网络访问: create_connection({address!r})")

    def guarded_getaddrinfo(host, *args, **kwargs):
        if host in (None, "") or _is_local(str(host)):
            return real_getaddrinfo(host, *args, **kwargs)
        attempts.append(("getaddrinfo", host))
        raise AssertionError(f"P0 测试禁止外部 DNS 解析: getaddrinfo({host!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    yield attempts
    assert attempts == [], f"测试期间发生了外部网络访问: {attempts}"


# ---------------------------------------------------------------------------
# ASGI 直连客户端（httpx.ASGITransport：不启真端口、不碰网络）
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
        return self.request("GET", API + path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", API + path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", API + path, **kwargs)

    def delete(self, path: str, **kwargs) -> httpx.Response:
        return self.request("DELETE", API + path, **kwargs)


# ---------------------------------------------------------------------------
# 夹具与工具
# ---------------------------------------------------------------------------
@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "MoeFlow"


@pytest.fixture
def app(data_dir: Path):
    app = create_app(data_dir=data_dir)
    yield app
    app.state.db.close()


@pytest.fixture
def api(app) -> Api:
    return Api(app)


def make_png(width: int = 40, height: int = 30, color=(180, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def make_noisy_png(width: int = 120, height: int = 120) -> bytes:
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), os.urandom(width * height * 3)).save(buf, format="PNG")
    return buf.getvalue()


def create_project(api: Api, name: str = "第01话 试炼", language: str = "ja") -> dict:
    res = api.post("/workspace/projects", json={"name": name, "source_language": language})
    assert res.status_code == 201, res.text
    return res.json()


def import_images(api: Api, pid: str, images: list[tuple[str, bytes]]) -> dict:
    files = [("files", (name, data, "image/png")) for name, data in images]
    res = api.post(f"/workspace/projects/{pid}/files", files=files)
    assert res.status_code == 200, res.text
    return res.json()


def list_files(api: Api, pid: str) -> list[dict]:
    res = api.get(f"/workspace/projects/{pid}/files")
    assert res.status_code == 200, res.text
    return res.json()["items"]


def save_boxes(api: Api, fid: str, boxes: list[dict]) -> dict:
    res = api.put(f"/workspace/files/{fid}/boxes", json={"boxes": boxes})
    assert res.status_code == 200, res.text
    return res.json()


def get_boxes(api: Api, fid: str) -> list[dict]:
    res = api.get(f"/workspace/files/{fid}/boxes")
    assert res.status_code == 200, res.text
    return res.json()["boxes"]


def raw(db, sql: str, params=()):
    return db.query_all(sql, params)


# ---------------------------------------------------------------------------
# 1. 健康检查 / 目录布局
# ---------------------------------------------------------------------------
def test_health_reports_offline_workspace(api: Api, data_dir: Path):
    res = api.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["offline"] is True
    assert body["version"] == __version__
    # v3：v2 的 translation 校对/选定列 + v3 的 output 导出表
    assert body["schema_version"] == 3
    assert Path(body["data_dir"]) == data_dir.resolve()
    assert Path(body["db_path"]) == (data_dir / "app.db").resolve()
    assert Path(body["db_path"]).is_file()
    assert Path(body["storage_dir"]).is_dir()
    assert Path(body["cache_dir"]).is_dir()
    assert body["counts"] == {"projects": 0, "files": 0, "boxes": 0, "images": 0}


def test_storage_and_cache_dirs_are_separate(api: Api, data_dir: Path):
    """原图必须进 storage\\（不可清），cache\\ 单独存在。"""
    project = create_project(api)
    png = make_png()
    import_images(api, project["pid"], [("p01.png", png)])

    files = list_files(api, project["pid"])
    sha = files[0]["sha256"]
    blob = data_dir / "storage" / sha[:2] / f"{sha}.png"
    assert blob.is_file(), f"原图不在 storage\\: {blob}"
    assert blob.read_bytes() == png
    assert not any((data_dir / "cache").rglob("*.png")), "原图绝不能落到 cache\\"

    row = api.app.state.db.query_one("SELECT * FROM file_blob WHERE fid = ?", (files[0]["fid"],))
    assert row is not None
    assert row["rel_path"] == f"storage/{sha[:2]}/{sha}.png"
    assert row["ext"] == "png"


# ---------------------------------------------------------------------------
# 2. 建项目 / 列表 / 详情 / ID 形态
# ---------------------------------------------------------------------------
def test_create_project_local_id_and_fields(api: Api):
    body = create_project(api, name="  离线测试项目  ")
    pid = body["pid"]
    assert body["name"] == "离线测试项目"  # 首尾空白被 strip
    assert body["mode"] == "local_only"
    assert body["sid"] is None
    assert body["dirty"] == 1
    assert body["source_language"] == "ja"

    # 约束 1：p_<ULID>，刻意不是 24 位 hex
    assert pid.startswith("p_")
    assert is_local_id(pid, "p")
    assert ULID_RE.fullmatch(pid[2:]), pid
    assert not OBJECTID_RE.fullmatch(pid)
    assert not is_objectid_hex(pid)
    assert len(pid) == 28


def test_list_projects_and_mode_filter(api: Api):
    first = create_project(api, name="A 项目")
    second = create_project(api, name="B 项目")
    res = api.get("/workspace/projects")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 2
    assert {p["pid"] for p in body["items"]} == {first["pid"], second["pid"]}
    # 按 updated_at DESC：后建的在前
    assert body["items"][0]["pid"] == second["pid"]

    filtered = api.get("/workspace/projects", params={"mode": "local_only"})
    assert filtered.json()["total"] == 2
    bad = api.get("/workspace/projects", params={"mode": "nope"})
    assert bad.status_code == 400
    assert bad.json()["code"] == "MODE_INVALID"


def test_project_detail_stats(api: Api):
    project = create_project(api)
    pid = project["pid"]
    detail = api.get(f"/workspace/projects/{pid}").json()
    assert detail["pid"] == pid
    assert detail["stats"] == {"files": 0, "boxes": 0, "bytes": 0}

    png_a, png_b = make_png(), make_png(50, 50)
    files = import_images(api, pid, [("001.png", png_a), ("002.png", png_b)])["added"]
    fid = files[0]["fid"]
    save_boxes(api, fid, [{"vertices": [0.1, 0.1, 0.5, 0.1, 0.5, 0.5, 0.1, 0.5]}])

    detail = api.get(f"/workspace/projects/{pid}").json()
    assert detail["stats"]["files"] == 2
    assert detail["stats"]["boxes"] == 1
    assert detail["stats"]["bytes"] == len(png_a) + len(png_b)


def test_unknown_and_malformed_ids(api: Api):
    # 格式对但不存在 → 404
    unknown = "p_" + "0" * 26
    res = api.get(f"/workspace/projects/{unknown}")
    assert res.status_code == 404
    assert res.json()["code"] == "PROJECT_NOT_FOUND"

    # 误把服务端 24 位 hex ObjectId 发到本地接口 → 400（ID 体系的第一道防线）
    oid = "65f0123456789abcdef01234"
    res = api.get(f"/workspace/projects/{oid}")
    assert res.status_code == 400
    assert res.json()["code"] == "LOCAL_ID_INVALID"

    # 乱写 → 400
    assert api.get("/workspace/projects/abc").status_code == 400


# ---------------------------------------------------------------------------
# 3. 导入图片
# ---------------------------------------------------------------------------
def test_import_two_images_and_list(api: Api, data_dir: Path):
    project = create_project(api)
    pid = project["pid"]
    png_a = make_png(64, 48)
    png_b = make_png(80, 60, color=(10, 200, 10))
    result = import_images(api, pid, [("第1页.png", png_a), ("第2页.png", png_b)])
    assert len(result["added"]) == 2
    assert result["skipped"] == [] and result["rejected"] == []

    files = list_files(api, pid)
    assert len(files) == 2
    names = [f["name"] for f in files]
    assert names == ["第1页.png", "第2页.png"], "页序应按 page_rank/sort_name 稳定"
    assert [f["page_rank"] for f in files] == [0, 1]

    first, second = files
    assert first["fid"].startswith("f_") and is_local_id(first["fid"], "f")
    assert not is_objectid_hex(first["fid"])
    assert first["width"] == 64 and first["height"] == 48
    assert second["width"] == 80 and second["height"] == 60
    assert first["sha256"] and re.fullmatch(r"[0-9a-f]{64}", first["sha256"])
    # 约束：file_size_kb 是 KB（不是字节）
    assert first["file_size_kb"] == max(1, -(-len(png_a) // 1024))
    assert first["file_size_bytes"] == first["file_size_kb"] * 1024
    assert first["image_url"] == f"{API}/workspace/files/{first['fid']}/image"
    assert first["dirty"] == 1

    # 库里原图索引正确
    obj = api.app.state.db.query_one("SELECT * FROM image_object WHERE sha256 = ?", (first["sha256"],))
    assert obj["origin"] == "local"
    assert obj["ext"] == "png"
    assert obj["ref_count"] == 1


def test_file_size_kb_ceil_for_large_image(api: Api):
    project = create_project(api)
    noisy = make_noisy_png()
    assert len(noisy) > 10 * 1024, "噪声图应明显大于 10KB，才能验证 KB 口径"
    files = import_images(api, project["pid"], [("noise.png", noisy)])["added"]
    assert files[0]["file_size_kb"] == -(-len(noisy) // 1024)
    assert files[0]["file_size_kb"] > 10


def test_get_image_bytes_roundtrip(api: Api):
    project = create_project(api)
    png = make_png(32, 24)
    fid = import_images(api, project["pid"], [("a.png", png)])["added"][0]["fid"]

    res = api.get(f"/workspace/files/{fid}/image")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("image/png")
    assert res.content == png, "回读的原图必须与导入字节完全一致（唯一副本）"
    etag = res.headers["etag"]
    assert etag.strip('"') == files_sha(api, project["pid"], fid)

    not_modified = api.get(f"/workspace/files/{fid}/image", headers={"If-None-Match": etag})
    assert not_modified.status_code == 304


def files_sha(api: Api, pid: str, fid: str) -> str:
    for f in list_files(api, pid):
        if f["fid"] == fid:
            return f["sha256"]
    raise AssertionError("file not found")


def test_import_is_idempotent_and_rejects_duplicate_name(api: Api):
    project = create_project(api)
    pid = project["pid"]
    png = make_png()
    import_images(api, pid, [("same.png", png)])

    # 同名同内容 → 幂等跳过
    again = import_images(api, pid, [("same.png", png)])
    assert again["added"] == []
    assert len(again["skipped"]) == 1
    assert again["skipped"][0]["reason"] == "DUPLICATE_NAME"

    # 同名不同内容 → 拒绝
    different = import_images(api, pid, [("same.png", make_png(60, 60, (1, 2, 3)))])
    assert different["added"] == []
    assert different["rejected"][0]["reason"] == "DUPLICATE_NAME"

    assert len(list_files(api, pid)) == 1


def test_import_rejects_unsupported_and_corrupt(api: Api):
    project = create_project(api)
    pid = project["pid"]

    unsupported = import_images(api, pid, [("notes.txt", b"hello world")])
    assert unsupported["added"] == []
    assert unsupported["rejected"][0]["reason"] == "UNSUPPORTED_TYPE"

    corrupt = import_images(api, pid, [("broken.png", b"\x89PNG\r\n\x1a\n not really a png")])
    assert corrupt["added"] == []
    assert corrupt["rejected"][0]["reason"] == "DECODE_FAILED"

    empty = import_images(api, pid, [("empty.png", b"")])
    assert empty["added"] == []
    assert empty["rejected"][0]["reason"] == "DECODE_FAILED"

    assert list_files(api, pid) == []


def test_same_content_different_name_shares_one_blob(api: Api, data_dir: Path):
    project = create_project(api)
    png = make_png(70, 70)
    added = import_images(api, project["pid"], [("a.png", png), ("b-copy.png", png)])["added"]
    assert len(added) == 2
    assert added[0]["sha256"] == added[1]["sha256"]

    blobs = [p for p in (data_dir / "storage").rglob("*") if p.is_file()]
    assert len(blobs) == 1, f"内容寻址应只落一份原图，实际 {blobs}"
    obj = api.app.state.db.query_one("SELECT ref_count FROM image_object WHERE sha256 = ?", (added[0]["sha256"],))
    assert obj["ref_count"] == 2


def test_filename_path_traversal_is_sanitized(api: Api, data_dir: Path):
    project = create_project(api)
    added = import_images(api, project["pid"], [("..\\..\\evil.png", make_png())])["added"]
    assert added[0]["name"] == "evil.png"
    # 原图只在 storage\ 里，绝不越出工作区
    resolved = (data_dir / "storage").resolve()
    blob = next(p for p in (data_dir / "storage").rglob("*") if p.is_file())
    assert resolved in blob.resolve().parents


# ---------------------------------------------------------------------------
# 4. 框：8 浮点归一化契约
# ---------------------------------------------------------------------------
def _two_boxes() -> list[dict]:
    return [
        {"vertices": [0.1, 0.2, 0.4, 0.2, 0.4, 0.35, 0.1, 0.35], "content": "こんにちは"},
        {"vertices": [0.5, 0.6, 0.9, 0.6, 0.9, 0.8, 0.5, 0.8], "content": ""},
    ]


def test_save_boxes_roundtrip_8_floats(api: Api):
    project = create_project(api)
    fid = import_images(api, project["pid"], [("p1.png", make_png())])["added"][0]["fid"]
    payload = _two_boxes()

    saved = save_boxes(api, fid, payload)
    assert saved["created"] == 2 and saved["updated"] == 0 and saved["deleted"] == 0
    assert saved["total"] == 2
    assert [b["rank"] for b in saved["boxes"]] == [0, 1]

    for got, want in zip(saved["boxes"], payload):
        # 契约 3：归一化 8 浮点，且**读回一致**
        assert len(got["vertices"]) == 8
        assert all(isinstance(v, float) for v in got["vertices"])
        assert got["vertices"] == want["vertices"]
        l, t, r, _, _, _, _, _ = want["vertices"]
        # 派生锚点 = 框上边中点
        assert got["x"] == pytest.approx(l + (r - l) / 2)
        assert got["y"] == pytest.approx(t)
        assert got["content"] == want["content"]
        assert got["position_type"] == 1
        assert got["machine"] is False  # 人工拖框
        assert got["box_source"] == "manual"
        # 约束 1：框 ID 是 s_<ULID>
        assert got["slid"].startswith("s_") and is_local_id(got["slid"], "s")
        assert not is_objectid_hex(got["slid"])
        assert got["dirty"] == 1

    # 再 GET 一次，仍然一致
    fetched = get_boxes(api, fid)
    assert [b["vertices"] for b in fetched] == [b["vertices"] for b in payload]

    # 库里存的确实是 8 个 float，且归一化
    row = api.app.state.db.query_one("SELECT vertices_json, x, y, dirty FROM source WHERE slid = ?", (fetched[0]["slid"],))
    stored = json.loads(row["vertices_json"])
    assert stored == payload[0]["vertices"]
    assert all(0.0 <= v <= 1.0 for v in stored)
    assert row["dirty"] == 1


def test_box_rank_identity_is_stable_on_resave(api: Api):
    project = create_project(api)
    fid = import_images(api, project["pid"], [("p1.png", make_png())])["added"][0]["fid"]

    first = save_boxes(api, fid, _two_boxes())
    slids = [b["slid"] for b in first["boxes"]]

    changed = _two_boxes()
    changed[0]["vertices"] = [0.05, 0.05, 0.6, 0.05, 0.6, 0.4, 0.05, 0.4]
    second = save_boxes(api, fid, changed)

    assert second["created"] == 0
    assert second["updated"] == 2
    assert [b["slid"] for b in second["boxes"]] == slids, "同 rank 必须复用原 slid（自然键 (fid, rank)）"
    assert second["boxes"][0]["vertices"] == changed[0]["vertices"]


def test_box_removal_by_omission(api: Api):
    project = create_project(api)
    fid = import_images(api, project["pid"], [("p1.png", make_png())])["added"][0]["fid"]

    first = save_boxes(api, fid, _two_boxes())
    keep_slid = first["boxes"][0]["slid"]
    result = save_boxes(api, fid, [_two_boxes()[0]])
    assert result["deleted"] == 1
    assert result["total"] == 1
    assert result["boxes"][0]["slid"] == keep_slid

    cleared = save_boxes(api, fid, [])
    assert cleared["total"] == 0
    assert cleared["deleted"] == 1
    assert get_boxes(api, fid) == []


@pytest.mark.parametrize(
    ("bad_vertices", "why"),
    [
        ([0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7], "只有 7 个浮点"),
        ([0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9], "9 个浮点"),
        ([0.1, 0.2, 1.5, 0.2, 1.5, 0.4, 0.1, 0.4], "超出 0~1"),
        ([-0.1, 0.2, 0.5, 0.2, 0.5, 0.4, -0.1, 0.4], "负值"),
        ([0.1, 0.2, 0.4, 0.25, 0.4, 0.4, 0.12, 0.35], "不是轴对齐矩形的四角（斜四边形）"),
        ([0.3, 0.3, 0.3, 0.3, 0.3, 0.3, 0.3, 0.3], "退化（面积为 0）"),
    ],
)
def test_box_vertices_validation(api: Api, bad_vertices, why):
    project = create_project(api)
    fid = import_images(api, project["pid"], [("p1.png", make_png())])["added"][0]["fid"]
    res = api.put(f"/workspace/files/{fid}/boxes", json={"boxes": [{"vertices": bad_vertices}]})
    assert res.status_code == 422, f"{why} 应被拒绝，实际 {res.status_code}: {res.text}"
    assert get_boxes(api, fid) == []


def test_box_duplicate_rank_rejected(api: Api):
    project = create_project(api)
    fid = import_images(api, project["pid"], [("p1.png", make_png())])["added"][0]["fid"]
    res = api.put(
        f"/workspace/files/{fid}/boxes",
        json={
            "boxes": [
                {"rank": 0, "vertices": [0.1, 0.1, 0.2, 0.1, 0.2, 0.2, 0.1, 0.2]},
                {"rank": 0, "vertices": [0.3, 0.3, 0.4, 0.3, 0.4, 0.4, 0.3, 0.4]},
            ]
        },
    )
    assert res.status_code == 422
    assert res.json()["code"] == "BOX_RANK_DUPLICATE"


def test_boxes_404_for_unknown_file(api: Api):
    res = api.get("/workspace/files/f_" + "0" * 26 + "/boxes")
    assert res.status_code == 404
    assert res.json()["code"] == "FILE_NOT_FOUND"


# ---------------------------------------------------------------------------
# 5. 持久化：关库再开，数据仍在
# ---------------------------------------------------------------------------
def test_persistence_after_close_and_reopen(data_dir: Path):
    app1 = create_app(data_dir=data_dir)
    api1 = Api(app1)
    try:
        project = create_project(api1)
        pid = project["pid"]
        fid = import_images(api1, pid, [("001.png", make_png()), ("002.png", make_png(50, 50))])["added"][0]["fid"]
        saved = save_boxes(api1, fid, _two_boxes())
        slids = [b["slid"] for b in saved["boxes"]]
        files_before = list_files(api1, pid)
    finally:
        app1.state.db.close()

    # 模拟"关掉客户端再打开"：同一个 data_dir 重新建 app
    app2 = create_app(data_dir=data_dir)
    api2 = Api(app2)
    try:
        projects = api2.get("/workspace/projects").json()["items"]
        assert [p["pid"] for p in projects] == [pid]
        assert projects[0]["name"] == project["name"]

        files_after = list_files(api2, pid)
        assert [f["fid"] for f in files_after] == [f["fid"] for f in files_before]
        assert [f["sha256"] for f in files_after] == [f["sha256"] for f in files_before]

        boxes_after = get_boxes(api2, fid)
        assert [b["slid"] for b in boxes_after] == slids
        assert [b["vertices"] for b in boxes_after] == [b["vertices"] for b in _two_boxes()]

        # 原图字节也还在
        res = api2.get(f"/workspace/files/{fid}/image")
        assert res.status_code == 200 and res.content == make_png()

        # 保存的锚点 / dirty 标记也持久化了
        row = app2.state.db.query_one("SELECT x, y, dirty, vertices_json FROM source WHERE fid = ? ORDER BY rank LIMIT 1", (fid,))
        assert row["dirty"] == 1
        assert row["vertices_json"] == json.dumps(_two_boxes()[0]["vertices"], separators=(",", ":"))
    finally:
        app2.state.db.close()


def test_p0_acceptance_offline_end_to_end(tmp_path: Path):
    """P0 五项验收一条龙：建项目 / 导入 / 画框 / 保存 / 重启仍在，且不连网。"""
    data_dir = tmp_path / "workspace"
    app1 = create_app(data_dir=data_dir)
    api1 = Api(app1)
    try:
        health = api1.get("/health").json()
        assert health["offline"] is True and health["counts"]["projects"] == 0

        project = create_project(api1, name="P0 验收")
        pid = project["pid"]
        imported = import_images(api1, pid, [("01.png", make_png()), ("02.png", make_png(50, 50))])
        assert len(imported["added"]) == 2 and imported["rejected"] == []

        fid = imported["added"][0]["fid"]
        assert api1.get(f"/workspace/files/{fid}/image").status_code == 200
        boxes = [{"vertices": [0.12, 0.18, 0.62, 0.18, 0.62, 0.42, 0.12, 0.42]}]
        assert save_boxes(api1, fid, boxes)["total"] == 1
    finally:
        app1.state.db.close()

    app2 = create_app(data_dir=data_dir)
    api2 = Api(app2)
    try:
        assert api2.get(f"/workspace/projects/{pid}").status_code == 200
        assert len(list_files(api2, pid)) == 2
        assert get_boxes(api2, fid)[0]["vertices"] == boxes[0]["vertices"]
        # /api 未接入 → 501，说明"没有偷偷联网/伪造在线数据"
        assert api2.request("GET", API.replace("/local/v1", "/api") + "/v1/projects").status_code == 501
    finally:
        app2.state.db.close()


# ---------------------------------------------------------------------------
# 6. ID 体系 / dirty / schema
# ---------------------------------------------------------------------------
def test_all_local_ids_are_prefixed_ulids_not_objectid(api: Api):
    project = create_project(api)
    fid = import_images(api, project["pid"], [("p1.png", make_png())])["added"][0]["fid"]
    slid = save_boxes(api, fid, _two_boxes())["boxes"][0]["slid"]

    for value, prefix in ((project["pid"], "p"), (fid, "f"), (slid, "s")):
        assert is_local_id(value, prefix)
        assert ULID_RE.fullmatch(value[2:]), f"{value} 的后半段不是 ULID"
        assert not OBJECTID_RE.fullmatch(value), "本地 ID 绝不能是 24 位 hex"
        # ObjectId 形态的字符串才可能被服务端当作 _id；这里必须不可能
        assert not is_objectid_hex(value)
        assert value[0] == prefix and value[1] == "_"


def test_dirty_flags_and_schema_version(api: Api, data_dir: Path):
    project = create_project(api)
    fid = import_images(api, project["pid"], [("p1.png", make_png())])["added"][0]["fid"]
    save_boxes(api, fid, _two_boxes())
    db = api.app.state.db

    # 约束 5：所有表带 dirty 标记（为双向同步预留）
    for table in ("project", "file", "source"):
        rows = raw(db, f"SELECT dirty FROM {table}")  # noqa: S608 - 表名来自固定白名单
        assert rows, f"{table} 应有数据"
        assert all(int(r["dirty"]) == 1 for r in rows), f"{table}.dirty 必须为 1"

    assert db.schema_version == 3
    assert db.get_meta("schema_version") == "3"
    assert db.get_meta("workspace_root") == str(data_dir.resolve())
    assert db.get_meta("app_version") == __version__
    assert db.get_meta("last_opened_at") is not None

    # WAL 模式（离线工作区 §1.3）
    journal = db.query_one("PRAGMA journal_mode")
    assert str(journal[0]).lower() == "wal"
    # 外键级联是"删项目 = 删页 = 删框"的前提
    assert int(db.query_one("PRAGMA foreign_keys")[0]) == 1


# ---------------------------------------------------------------------------
# 7. 删除项目（级联 + purge 语义）
# ---------------------------------------------------------------------------
def test_delete_project_cascades_and_purge_semantics(api: Api, data_dir: Path):
    project = create_project(api)
    pid = project["pid"]
    fid = import_images(api, pid, [("p1.png", make_png())])["added"][0]["fid"]
    save_boxes(api, fid, _two_boxes())
    sha = list_files(api, pid)[0]["sha256"]
    blob = data_dir / "storage" / sha[:2] / f"{sha}.png"
    assert blob.is_file()

    res = api.delete(f"/workspace/projects/{pid}")
    assert res.status_code == 200
    body = res.json()
    assert body["deleted"] is True and body["removed_files"] == 1
    assert body["purged"] is False

    # 级联：项目 / 页 / 框全没了
    assert api.get(f"/workspace/projects/{pid}").status_code == 404
    assert api.get(f"/workspace/files/{fid}/boxes").status_code == 404
    assert api.app.state.db.count("source") == 0
    # 默认不清 storage\（唯一副本不可轻删）
    assert blob.is_file()
    assert api.app.state.db.query_one("SELECT ref_count FROM image_object WHERE sha256 = ?", (sha,))["ref_count"] == 0

    # purge=true 才清无引用原图
    project2 = create_project(api, name="要清理的")
    fid2 = import_images(api, project2["pid"], [("p2.png", make_png(33, 33))])["added"][0]["fid"]
    sha2 = list_files(api, project2["pid"])[0]["sha256"]
    blob2 = data_dir / "storage" / sha2[:2] / f"{sha2}.png"
    assert blob2.is_file()
    purged = api.delete(f"/workspace/projects/{project2['pid']}", params={"purge": "true"}).json()
    assert purged["removed_blobs"] == 1
    assert not blob2.exists()
    assert api.app.state.db.query_one("SELECT * FROM image_object WHERE sha256 = ?", (sha2,)) is None
    assert fid2  # 仅为可读性


# ---------------------------------------------------------------------------
# 8. 离线占位 / 前端页面 / 令牌
# ---------------------------------------------------------------------------
def test_api_proxy_returns_501_and_never_fakes_data(api: Api):
    for method, path in (
        ("GET", "/api/v1/projects"),
        ("POST", "/api/v1/files"),
        ("GET", "/storage/foo.png"),
    ):
        res = api.request(method, path)
        assert res.status_code == 501
        body = res.json()
        assert body["code"] == "PROXY_OFFLINE"
        assert body["online"] is False
        assert "data" not in body, "/api 在 P0 绝不能伪造在线数据"


def test_static_index_served_without_external_resources(api: Api):
    res = api.request("GET", "/")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/html")
    html = res.text
    assert "P0 离线工作区" in html
    assert "/local/v1" in html
    # 单文件、零外链：不能出现任何外部 URL / 离线打不开的资源
    assert "http://" not in html
    assert "https://" not in html
    assert "cdn." not in html.lower()
    assert api.request("GET", "/favicon.ico").status_code == 204


def test_local_token_guard(data_dir: Path):
    app = create_app(data_dir=data_dir, local_token="s3cret")
    api = Api(app)
    try:
        assert api.get("/health").status_code == 401
        assert api.get("/health").json()["code"] == "LOCAL_TOKEN_MISSING"
        assert api.get("/health", headers={"X-MoeFlow-Local": "wrong"}).status_code == 403
        ok = api.get("/health", headers={"X-MoeFlow-Local": "s3cret"})
        assert ok.status_code == 200 and ok.json()["status"] == "ok"
        # 页面本身不需要令牌（WebView 首屏），只有 /local/v1 受保护
        assert api.request("GET", "/").status_code == 200
    finally:
        app.state.db.close()


# ---------------------------------------------------------------------------
# 9. 零网络：既"运行期拦截"，也"源码里没有联网代码"
# ---------------------------------------------------------------------------
def test_network_guard_actually_blocks(no_external_network):
    """证明守卫不是空转：真的拦得住外部连接（拦截记录已预期，清掉避免误报）。"""
    with pytest.raises(AssertionError):
        socket.create_connection(("example.com", 80), timeout=0.01)
    assert no_external_network, "守卫应记录到被拦截的外部连接"
    no_external_network.clear()


def test_source_has_no_network_client_code():
    """包内源码不得出现"偷偷连外网"的 HTTP 客户端 / 未登记的外部 URL。

    P2 起客户端有**两条**显式网络能力，都只连"用户配置的那一个端点"，且都不经过
    线上服务器：`/api` 反代（P1，地址来自配置，源码里没有）与本地 LLM
    （`llm/providers.py` 厂商目录的默认 base URL + `llm/config.py` 的本机默认地址）。

    P0 模型商管理起，厂商目录里（task-122 起 17 家）的**默认 base URL / endpoints 官方线路**
    （用户点「选厂商自动填 / 线路按钮」用）—— 这些是"用户可选的目标端点"，不是偷偷外联。
    允许的外部 host = 回环 + 厂商目录 `default_base_url` /
    `endpoints[].base_url` / `billing_options[].regions[].base_url` 的 host；
    **其它任何 URL 仍不允许**（新增厂商必须走目录，不能散落在业务代码里）。
    """
    import moeflow_client
    from moeflow_client.llm.providers import PROVIDER_LIST
    from urllib.parse import urlparse

    package_dir = Path(moeflow_client.__file__).parent
    banned = (
        "import requests",
        "from requests",
        "import urllib",
        "from urllib",
        "http.client",
        "socket.create_connection",
        "aiohttp",
    )
    allowed_hosts = {"127.0.0.1", "localhost"}
    for spec in PROVIDER_LIST:
        if spec.default_base_url:
            host = urlparse(spec.default_base_url).hostname
            if host:
                allowed_hosts.add(host)
        # MiMo 计费/区域变体（token-plan-cn/sg/eu 等）也是目录里登记的端点
        for option in spec.billing_options:
            for region in option.get("regions", []):
                host = urlparse(str(region.get("base_url") or "")).hostname
                if host:
                    allowed_hosts.add(host)
        # task-122：官方线路 endpoints（qwen 国际 / Z.ai / moonshot.ai / minimax.io 等）
        for endpoint in spec.endpoints:
            host = urlparse(str(endpoint.get("base_url") or "")).hostname
            if host:
                allowed_hosts.add(host)
    url_re = re.compile(r"https?://([A-Za-z0-9_.\-]+)")
    offenders: list[str] = []
    for py in sorted(package_dir.rglob("*.py")):
        text = py.read_text(encoding="utf-8")
        for token in banned:
            if token in text:
                offenders.append(f"{py.name}: {token}")
        for match in url_re.finditer(text):
            host = match.group(1)
            if host not in allowed_hosts:  # 只允许回环 + 厂商目录登记过的 host
                offenders.append(f"{py.name}: 外部 URL host -> {host}")
    assert offenders == [], f"发现联网代码/外部 URL: {offenders}"
    # 静态文件同样零外链
    html = (package_dir / "static" / "index.html").read_text(encoding="utf-8")
    assert "http://" not in html and "https://" not in html


def test_serve_only_refuses_non_loopback_host(tmp_path: Path, capsys):
    """P0 只允许绑回环：非回环 --host 直接拒绝（不启动服务、不联网）。"""
    from moeflow_client.__main__ import main

    rc = main(["--serve-only", "--host", "0.0.0.0", "--data-dir", str(tmp_path / "ws")])
    assert rc == 2
    assert "只允许绑定本机回环地址" in capsys.readouterr().err


def test_db_quick_check_and_workspace_meta(api: Api):
    db = api.app.state.db
    assert str(db.query_one("PRAGMA quick_check")[0]).lower() == "ok"
    tables = {r["name"] for r in raw(db, "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    for expected in ("project", "file", "source", "image_object", "workspace_meta", "file_blob"):
        assert expected in tables, f"缺少表/视图 {expected}: {sorted(tables)}"


# ---------------------------------------------------------------------------
# 13. 本地单项目限额（task-92）：P0 导入同样按 [limits] 真拦截（默认 1000 页 / 2048 MB）
# ---------------------------------------------------------------------------
def test_p0_import_blocked_by_local_page_limit(api: Api):
    project = create_project(api, name="P0 限额-页数")
    pid = project["pid"]
    first = import_images(api, pid, [("p01.png", make_png()), ("p02.png", make_png(color=(1, 2, 3)))])
    assert len(first["added"]) == 2 and not first["rejected"]
    assert api.put("/limits", json={"max_pages_per_project": 2}).status_code == 200

    res = import_images(api, pid, [("p03.png", make_png(color=(9, 9, 9)))])
    assert len(res["added"]) == 0 and len(res["rejected"]) == 1
    rej = res["rejected"][0]
    assert rej["name"] == "p03.png" and rej["reason"] == "LOCAL_LIMIT_PAGES"
    assert (
        rej["limit"],
        rej["current"],
        rej["adding"],
        rej["expected"],
        rej["exceeded"],
        rej["unit"],
    ) == (2, 2, 1, 3, 1, "page")
    for piece in ("超过本地单项目页数上限", "当前 2 页", "本次 +1 页", "上限 2 页", "超出 1 页"):
        assert piece in rej["detail"], (piece, rej["detail"])
    assert [f["name"] for f in list_files(api, pid)] == ["p01.png", "p02.png"]

    # 批量导入同一批内累计：上限 3 → 第 1 张进 added、第 2 张进 rejected
    assert api.put("/limits", json={"max_pages_per_project": 3}).status_code == 200
    batch = import_images(
        api, pid, [("p03.png", make_png(color=(1, 1, 1))), ("p04.png", make_png(color=(2, 2, 2)))]
    )
    assert [f["name"] for f in batch["added"]] == ["p03.png"]
    assert [r["name"] for r in batch["rejected"]] == ["p04.png"]
    assert batch["rejected"][0]["reason"] == "LOCAL_LIMIT_PAGES"
    assert batch["rejected"][0]["exceeded"] == 1
    assert [f["name"] for f in list_files(api, pid)] == ["p01.png", "p02.png", "p03.png"]


def test_p0_import_blocked_by_local_size_limit(api: Api):
    pid = create_project(api, name="P0 限额-体积")["pid"]
    assert api.put("/limits", json={"max_project_size_mb": 1}).status_code == 200
    small = import_images(api, pid, [("small.png", make_png())])
    assert len(small["added"]) == 1
    policy = api.request("GET", f"{API}/projects/{pid}/upload-policy").json()
    assert policy["max_project_size_kb"] == 1024
    current_kb = policy["project_image_size_kb"]

    big = make_noisy_png(640, 640)  # 噪声 PNG ≈ 1.2 MB
    big_kb = max(1, -(-len(big) // 1024))
    assert big_kb > 1024, f"测试图需要 >1MB，实际 {big_kb} KB"
    res = import_images(api, pid, [("big.png", big)])
    assert len(res["added"]) == 0 and len(res["rejected"]) == 1
    rej = res["rejected"][0]
    assert rej["name"] == "big.png" and rej["reason"] == "LOCAL_LIMIT_SIZE" and rej["unit"] == "kb"
    assert rej["limit"] == 1024 and rej["current"] == current_kb and rej["adding"] == big_kb
    assert rej["expected"] == current_kb + big_kb
    assert rej["exceeded"] == current_kb + big_kb - 1024
    for piece in ("超过本地单项目体积上限", "上限 1 MB（1024 KB）", "JPG / WebP"):
        assert piece in rej["detail"], (piece, rej["detail"])
    assert [f["name"] for f in list_files(api, pid)] == ["small.png"]

    # 调大体积上限 → 同一张图可导
    assert api.put("/limits", json={"max_project_size_mb": 4}).status_code == 200
    ok = import_images(api, pid, [("big.png", big)])
    assert len(ok["added"]) == 1 and not ok["rejected"]
    assert [f["name"] for f in list_files(api, pid)] == ["small.png", "big.png"]
