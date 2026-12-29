"""task-226：本地多图上传的**页序保证**（FilePond 并发上传 → page_rank 不乱）。

根因（修前）：`frontend-v2` 的 FilePond `maxParallelUploads=5` → 5 个并发
`POST /local/v1/projects/{pid}/files` → `importing.import_image` 的
`page_rank = MAX(page_rank)+1` 按**到达顺序**分配 → 21 张图落库顺序随机
（demo 项目 `p_01MAHA0WVFCTNXYXPJ4NRBQXH8` 已复现）。

修法：前端把同批文件按**自然文件名序**编号（0 起），随每个请求带
`upload_batch` / `upload_index` / `upload_count`；后端第一次见到该批时在
`BEGIN IMMEDIATE` 事务里登记 `upload_batch`（base_rank + file_count = 预留区间），
每个文件拿 `page_rank = base_rank + upload_index` —— 与到达顺序无关；
跨批按首次到达顺序依次排后；无顺序提示（旧前端）仍追加到尾部，但不会撞进预留区间。

本文件守护：
1. `normalize_upload_order` 校验（三者同给 / 全缺省 / 越界 / 非法类型）；
2. 乱序到达的同批 `import_image` → `page_rank == base + upload_index`；
3. 21 张**真并发 HTTP**上传（延迟按 index 反序）→ 列表 = 自然文件名序；
4. 跨批 + 无批（旧前端）不撞号；被跳过/被拒 index 留空洞、不回填；
5. 「同名同内容跳过」「同名异内容拒绝」「本地页数限额」语义不变；
6. `/workspace/projects/{pid}/files` 多文件单请求仍按**数组顺序**；
7. 旧库 add-only 补 `upload_batch` 表（user_version 仍 3）；过期批次登记 24h 清理。
"""

from __future__ import annotations

import asyncio
import io
import socket
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client.app import create_app
from moeflow_client.importing import (
    STATUS_ADDED,
    UPLOAD_BATCH_TTL_MS,
    import_image,
    normalize_upload_order,
)

V1 = "/local/v1"


# ---------------------------------------------------------------------------
# 零网络守卫（同其它测试文件；本文件独立，不依赖别的测试模块）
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
# 工具
# ---------------------------------------------------------------------------
def make_png(color=(180, 40, 40), width: int = 24, height: int = 20) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def new_project(api: Api, name: str = "上传顺序测试") -> str:
    res = api.post(
        "/user/projects",
        json={"name": name, "source_language": "ja", "target_languages": ["zh-CN"]},
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def upload_plain(
    api: Api, pid: str, name: str, data: bytes | None = None, **extra
) -> httpx.Response:
    """旧前端路径：不带任何顺序字段。"""
    return api.post(
        f"/projects/{pid}/files",
        files={"file": (name, data if data is not None else make_png(), "image/png")},
        **extra,
    )


def upload_ordered(
    api: Api,
    pid: str,
    name: str,
    data: bytes | None,
    batch: str,
    index: int,
    count: int,
    **extra,
) -> httpx.Response:
    """新前端路径：带 upload_batch / upload_index / upload_count。"""
    return api.post(
        f"/projects/{pid}/files",
        data={
            "upload_batch": batch,
            "upload_index": str(index),
            "upload_count": str(count),
        },
        files={"file": (name, data if data is not None else make_png(), "image/png")},
        **extra,
    )


def list_files(api: Api, pid: str) -> list[dict]:
    res = api.get(f"/projects/{pid}/files", params={"page": 1, "limit": 200})
    assert res.status_code == 200, res.text
    return res.json()


def list_names(api: Api, pid: str) -> list[str]:
    return [f["name"] for f in list_files(api, pid)]


def db_rows(app, pid: str) -> list[sqlite3.Row]:
    return app.state.db.query_all(
        "SELECT name, page_rank FROM file WHERE pid = ? "
        "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
        (pid,),
    )


def db_ranks(app, pid: str) -> list[tuple[str, int | None]]:
    return [(r["name"], r["page_rank"]) for r in db_rows(app, pid)]


#: 21 张图：自然文件名序 = embed0000_HD, embed0001..embed0020
NATURAL_21 = ["embed0000_HD.jpg"] + [f"embed{i:04d}.jpg" for i in range(1, 21)]


# ---------------------------------------------------------------------------
# 1. 参数校验
# ---------------------------------------------------------------------------
def test_normalize_upload_order():
    # 全缺省 / 全空白 → None（旧行为）
    assert normalize_upload_order(None, None, None) is None
    assert normalize_upload_order("", "  ", "") is None
    # 合法（字符串 / 整数都接受）
    assert normalize_upload_order("ub_abc", "0", "3") == ("ub_abc", 0, 3)
    assert normalize_upload_order("ub_abc", 2, 3) == ("ub_abc", 2, 3)
    assert normalize_upload_order(" ub_abc ", 0, 1) == ("ub_abc", 0, 1)

    # 只给了一部分 → 报错（不能悄悄退化成 MAX+1）
    for args in (
        ("ub_abc", None, None),
        (None, "0", "3"),
        ("ub_abc", "0", None),
        ("ub_abc", "", ""),
    ):
        with pytest.raises((ValueError, TypeError)):
            normalize_upload_order(*args)

    # 取值非法
    for args in (
        ("ub_abc", "3", "3"),  # index == count
        ("ub_abc", "-1", "3"),
        ("ub_abc", "0", "0"),  # count < 1
        ("ub_abc", "0", "10001"),  # count 超上限
        ("ub_abc", "abc", "3"),  # 非整数
        ("ub_abc", "0", "3.0"),
        ("", "0", "3"),
        ("x" * 65, "0", "1"),  # batch 太长
        ("ub_abc", True, "3"),  # bool 不算整数
    ):
        with pytest.raises((ValueError, TypeError)):
            normalize_upload_order(*args)

    with pytest.raises(TypeError):
        normalize_upload_order(123, "0", "1")


# ---------------------------------------------------------------------------
# 2. 同批乱序到达：page_rank = base + index（与到达顺序无关）
# ---------------------------------------------------------------------------
def test_same_batch_out_of_order_arrival_lands_in_index_order(app, api):
    pid = new_project(api)
    db = app.state.db
    storage = app.state.storage
    batch = "ub_" + uuid.uuid4().hex

    names = ["b0000_HD.jpg", "b0001.jpg", "b0002.jpg", "b0003.jpg", "b0004.jpg", "b0005.jpg"]
    arrival = [3, 0, 5, 1, 4, 2]  # 故意乱序
    for index in arrival:
        outcome = import_image(
            db,
            storage,
            pid,
            names[index],
            make_png(color=(index * 17 + 3, 80, 120)),
            upload_batch=batch,
            upload_index=index,
            upload_count=len(names),
        )
        assert outcome.status == STATUS_ADDED, outcome

    rows = db_rows(app, pid)
    assert [r["name"] for r in rows] == names, "页序必须 = upload_index 顺序，而不是到达顺序"
    assert [r["page_rank"] for r in rows] == list(range(len(names)))
    # 列表 API 与 DB 同口径
    assert list_names(api, pid) == names
    # 批次登记：base=0, file_count=6
    row = db.query_one(
        "SELECT base_rank, file_count FROM upload_batch WHERE pid = ? AND batch_id = ?", (pid, batch)
    )
    assert row is not None
    assert (row["base_rank"], row["file_count"]) == (0, len(names))


# ---------------------------------------------------------------------------
# 3. 真并发（21 张，延迟反序）→ 列表 = 自然文件名序
# ---------------------------------------------------------------------------
def test_concurrent_21_uploads_keep_index_order(app, api):
    pid = new_project(api)
    batch = "ub_" + uuid.uuid4().hex
    count = len(NATURAL_21)

    def do_upload(index: int) -> int:
        # 反序延迟：index 越小越晚到 → 修前（MAX+1 按到达顺序）必然乱序
        time.sleep((count - index) * 0.004)
        res = upload_ordered(
            api,
            pid,
            NATURAL_21[index],
            make_png(color=(10 + index * 7, 30 + index * 5, 200 - index * 3)),
            batch,
            index,
            count,
        )
        return res.status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(do_upload, range(count)))

    assert codes == [200] * count, f"并发上传有失败: {codes}"
    assert list_names(api, pid) == NATURAL_21
    assert [r["page_rank"] for r in db_rows(app, pid)] == list(range(count))
    # 无重复 page_rank
    dups = app.state.db.query_all(
        "SELECT page_rank, COUNT(*) AS n FROM file WHERE pid = ? "
        "GROUP BY page_rank HAVING n > 1",
        (pid,),
    )
    assert dups == []


# ---------------------------------------------------------------------------
# 4. 跨批 / 无批（旧前端）不撞号；批次按登记顺序排后
# ---------------------------------------------------------------------------
def test_batches_and_plain_uploads_do_not_collide(app, api):
    pid = new_project(api)
    batch_a = "ub_" + uuid.uuid4().hex
    batch_b = "ub_" + uuid.uuid4().hex

    # 批 A（count=3）：先到 index 0、2；index 1 晚到
    assert upload_ordered(api, pid, "a0000_HD.jpg", make_png((1, 1, 1)), batch_a, 0, 3).status_code == 200
    assert upload_ordered(api, pid, "a0002.jpg", make_png((3, 3, 3)), batch_a, 2, 3).status_code == 200
    # 旧前端（无顺序字段）在批 A 还没传完时插进来：必须排到批 A 预留区间之后（rank 3）
    assert upload_plain(api, pid, "legacy.jpg", make_png((9, 9, 9))).status_code == 200
    # 批 A 的 index 1 晚到 → 仍回到 rank 1
    assert upload_ordered(api, pid, "a0001.jpg", make_png((2, 2, 2)), batch_a, 1, 3).status_code == 200
    # 批 B（count=2）→ 排在 A 与 legacy 之后
    assert upload_ordered(api, pid, "b0000.jpg", make_png((4, 4, 4)), batch_b, 0, 2).status_code == 200
    assert upload_ordered(api, pid, "b0001.jpg", make_png((5, 5, 5)), batch_b, 1, 2).status_code == 200

    expected = ["a0000_HD.jpg", "a0001.jpg", "a0002.jpg", "legacy.jpg", "b0000.jpg", "b0001.jpg"]
    assert list_names(api, pid) == expected
    assert db_ranks(app, pid) == [
        ("a0000_HD.jpg", 0),
        ("a0001.jpg", 1),
        ("a0002.jpg", 2),
        ("legacy.jpg", 3),
        ("b0000.jpg", 4),
        ("b0001.jpg", 5),
    ]
    # 批登记各自独立
    rows = {
        r["batch_id"]: (r["base_rank"], r["file_count"])
        for r in app.state.db.query_all(
            "SELECT batch_id, base_rank, file_count FROM upload_batch WHERE pid = ?", (pid,)
        )
    }
    assert rows[batch_a] == (0, 3)
    assert rows[batch_b] == (4, 2)


def test_second_batch_waits_after_first_reserved_block_even_before_any_file_lands(app, api):
    """批 A 只登记了预留（还没落库）时批 B 已到 → B 仍从 A 区间之后开始。"""
    pid = new_project(api)
    batch_a = "ub_" + uuid.uuid4().hex
    batch_b = "ub_" + uuid.uuid4().hex
    # A 的 index=2 先到 → 登记 base=0, count=3（rank 2 落库）
    assert upload_ordered(api, pid, "a2.jpg", make_png((2, 2, 2)), batch_a, 2, 3).status_code == 200
    # B 先到（A 的 0/1 还没到）→ base 必须是 3（不是 MAX+1=1）
    assert upload_ordered(api, pid, "b0.jpg", make_png((10, 10, 10)), batch_b, 0, 1).status_code == 200
    assert upload_ordered(api, pid, "a0.jpg", make_png((0, 0, 0)), batch_a, 0, 3).status_code == 200
    assert upload_ordered(api, pid, "a1.jpg", make_png((1, 1, 1)), batch_a, 1, 3).status_code == 200

    assert db_ranks(app, pid) == [
        ("a0.jpg", 0),
        ("a1.jpg", 1),
        ("a2.jpg", 2),
        ("b0.jpg", 3),
    ]


# ---------------------------------------------------------------------------
# 5. 跳过 / 拒绝 / 限额：语义不变 + 空洞不回填
# ---------------------------------------------------------------------------
def test_skip_keeps_slot_and_later_index_stays_correct(app, api):
    pid = new_project(api)
    batch = "ub_" + uuid.uuid4().hex
    existing = make_png((1, 2, 3))
    # 先有一页 embed0001.jpg
    assert upload_plain(api, pid, "embed0001.jpg", existing).status_code == 200

    # 批：index0=embed0000_HD（新）、index1=embed0001（同名同内容 → skipped）、index2=embed0002（新）
    assert upload_ordered(api, pid, "embed0000_HD.jpg", make_png((7, 7, 7)), batch, 0, 3).status_code == 200
    skipped = upload_ordered(api, pid, "embed0001.jpg", existing, batch, 1, 3)
    assert skipped.status_code == 422, skipped.text
    assert skipped.json()["code"] == "UPLOAD_REJECTED"
    assert skipped.json()["reason"] == "DUPLICATE_NAME"
    assert upload_ordered(api, pid, "embed0002.jpg", make_png((8, 8, 8)), batch, 2, 3).status_code == 200

    # 既有页 rank0；批 base=1；index0→1，index1 跳过（空洞），index2→3
    assert db_ranks(app, pid) == [
        ("embed0001.jpg", 0),
        ("embed0000_HD.jpg", 1),
        ("embed0002.jpg", 3),
    ]
    # 跳过后没有新增行，也没有被重排
    assert len(list_files(api, pid)) == 3


def test_rejected_upload_keeps_reserved_slot(app, api):
    pid = new_project(api)
    batch = "ub_" + uuid.uuid4().hex
    assert upload_plain(api, pid, "dup.jpg", make_png((1, 1, 1))).status_code == 200
    # 同名异内容 → 拒绝
    rejected = upload_ordered(api, pid, "dup.jpg", make_png((9, 9, 9)), batch, 0, 2)
    assert rejected.status_code == 422
    assert rejected.json()["code"] == "UPLOAD_REJECTED"
    assert rejected.json()["reason"] == "DUPLICATE_NAME"
    # index1 仍按自己的位置落库
    assert upload_ordered(api, pid, "ok.jpg", make_png((5, 5, 5)), batch, 1, 2).status_code == 200
    assert db_ranks(app, pid) == [("dup.jpg", 0), ("ok.jpg", 2)]


def test_page_limit_still_rejects_and_reserved_range_is_respected_after(app, api):
    pid = new_project(api)
    batch = "ub_" + uuid.uuid4().hex
    assert api.put("/limits", json={"max_pages_per_project": 2}).status_code == 200

    # 批 3 张，上限 2：index0 / index1 成功，index2 → 422 LOCAL_LIMIT_PAGES
    assert upload_ordered(api, pid, "p0001.jpg", make_png((1, 1, 1)), batch, 0, 3).status_code == 200
    assert upload_ordered(api, pid, "p0002.jpg", make_png((2, 2, 2)), batch, 1, 3).status_code == 200
    limited = upload_ordered(api, pid, "p0003.jpg", make_png((3, 3, 3)), batch, 2, 3)
    assert limited.status_code == 422, limited.text
    assert limited.json()["code"] == "LOCAL_LIMIT_PAGES"
    assert {"limit", "current", "adding", "expected", "exceeded"} <= set(limited.json())

    # 调大上限后再传（新批）：排在已登记区间（0..2）之后 → rank 3（空洞 2 不回填）
    assert api.put("/limits", json={"max_pages_per_project": 10}).status_code == 200
    assert upload_ordered(
        api, pid, "p0004.jpg", make_png((4, 4, 4)), "ub_" + uuid.uuid4().hex, 0, 1
    ).status_code == 200
    assert db_ranks(app, pid) == [("p0001.jpg", 0), ("p0002.jpg", 1), ("p0004.jpg", 3)]


# ---------------------------------------------------------------------------
# 6. /workspace 多文件单请求：仍按数组顺序（与自然文件名无关）
# ---------------------------------------------------------------------------
def test_workspace_multifile_request_keeps_array_order(app, api):
    pid = new_project(api)
    files = [
        ("files", ("z10.png", make_png((10, 10, 10)), "image/png")),
        ("files", ("z2.png", make_png((2, 2, 2)), "image/png")),
        ("files", ("z1.png", make_png((1, 1, 1)), "image/png")),
    ]
    res = api.post(f"/workspace/projects/{pid}/files", files=files)
    assert res.status_code == 200, res.text
    body = res.json()
    assert [f["name"] for f in body["added"]] == ["z10.png", "z2.png", "z1.png"]
    assert list_names(api, pid) == ["z10.png", "z2.png", "z1.png"]
    assert [r["page_rank"] for r in db_rows(app, pid)] == [0, 1, 2]


# ---------------------------------------------------------------------------
# 7. API 参数校验 / 兼容
# ---------------------------------------------------------------------------
def test_bad_order_fields_rejected_with_422(app, api):
    pid = new_project(api)

    # 只给 batch（缺 index/count）
    res = api.post(
        f"/projects/{pid}/files",
        data={"upload_batch": "ub_x"},
        files={"file": ("x1.png", make_png(), "image/png")},
    )
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "UPLOAD_ORDER_INVALID"

    # index == count
    res = upload_ordered(api, pid, "x2.png", make_png((2, 2, 2)), "ub_y", 2, 2)
    assert res.status_code == 422
    assert res.json()["code"] == "UPLOAD_ORDER_INVALID"

    # count 非数字
    res = api.post(
        f"/projects/{pid}/files",
        data={"upload_batch": "ub_y", "upload_index": "0", "upload_count": "two"},
        files={"file": ("x3.png", make_png((3, 3, 3)), "image/png")},
    )
    assert res.status_code == 422
    assert res.json()["code"] == "UPLOAD_ORDER_INVALID"

    # 全部被挡在前面：一页也没落库
    assert list_names(api, pid) == []
    assert app.state.db.count("file") == 0


def test_old_frontend_without_order_fields_still_appends_at_tail(app, api):
    pid = new_project(api)
    for i in range(3):
        res = upload_plain(api, pid, f"legacy{i}.png", make_png((i, i, i)))
        assert res.status_code == 200
    assert db_ranks(app, pid) == [("legacy0.png", 0), ("legacy1.png", 1), ("legacy2.png", 2)]
    # 响应仍是 File.to_api 形状（FilePond 直接 JSON.parse(serverId) 使用）
    first = list_files(api, pid)[0]
    assert {"id", "name", "url"} <= set(first)


# ---------------------------------------------------------------------------
# 8. 迁移 / 清理
# ---------------------------------------------------------------------------
def test_upload_batch_table_is_additive_for_old_db(tmp_path: Path):
    ws = tmp_path / "old-db"
    app1 = create_app(data_dir=ws)
    try:
        db = app1.state.db
        assert db.schema_version == 3, "add-only 新表不改 user_version"
        tables = {r["name"] for r in db.query_all("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "upload_batch" in tables
        cols = {str(r["name"]) for r in db.query_all("PRAGMA table_info(upload_batch)")}
        assert {"pid", "batch_id", "base_rank", "file_count", "created_at"} <= cols
    finally:
        app1.state.db.close()

    # 模拟旧库：DROP upload_batch，user_version 仍 3（文件数据保留）
    raw = sqlite3.connect(ws / "app.db")
    try:
        raw.execute("DROP TABLE upload_batch")
        raw.commit()
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 3
    finally:
        raw.close()

    app2 = create_app(data_dir=ws)
    try:
        db2 = app2.state.db
        assert db2.schema_version == 3
        assert (
            db2.query_one(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='upload_batch'"
            )
            is not None
        )
    finally:
        db2.close()


def test_stale_batch_reservation_is_cleaned_after_ttl(app, api):
    pid = new_project(api)
    stale_batch = "ub_stale"
    app.state.db.query_one("SELECT 1")
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO upload_batch(pid, batch_id, base_rank, file_count, created_at) "
            "VALUES (?, ?, 0, 5, ?)",
            (pid, stale_batch, 1000),
        )
    # 新批次登记时顺手清掉 24h 前的旧登记
    fresh_batch = "ub_" + uuid.uuid4().hex
    assert upload_ordered(api, pid, "fresh.jpg", make_png((8, 8, 8)), fresh_batch, 0, 1).status_code == 200
    remaining = {
        r["batch_id"]
        for r in app.state.db.query_all("SELECT batch_id FROM upload_batch WHERE pid = ?", (pid,))
    }
    assert stale_batch not in remaining
    assert fresh_batch in remaining
    assert UPLOAD_BATCH_TTL_MS == 24 * 60 * 60 * 1000


def test_upload_batch_rows_cascade_on_project_delete(app, api):
    pid = new_project(api)
    batch = "ub_" + uuid.uuid4().hex
    assert upload_ordered(api, pid, "c1.jpg", make_png((1, 1, 1)), batch, 0, 1).status_code == 200
    assert app.state.db.count("upload_batch") == 1
    res = api.delete(f"/workspace/projects/{pid}")
    assert res.status_code == 200, res.text
    assert app.state.db.count("upload_batch") == 0
    assert app.state.db.count("file") == 0
