"""Round37 客户端同步 P0-3 回归（2026-12-30）：`limit=1000` 分页截断。

服务端 APIKIT_PAGINATION_MAX_LIMIT=100；旧客户端请求 limit=1000 被截到 100，又按 len(batch)<1000 判短页
→ >100 文件的项目只处理第一页。这里覆盖：
- online_workspace.fetch_all_online_pages：limit=100、按 x-pagination-count / 短页 / 去重结束；
- online_bridge.refresh_mirror / prepare：203 文件全量建镜像；typeset-fonts 补齐（dirty 保护/删除/本地独有保留）；
- online_actions._all_online_files 与 convert_to_local：>100 文件全部读取/转换。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx

from moeflow_client.db import Database
from moeflow_client.upload import online_actions as oa
from moeflow_client.upload import online_bridge as ob
from moeflow_client.upload.online_workspace import (
    OnlineProvider,
    fetch_all_online_pages,
)

TS = 1700000000000


def _tf_item(osid: str, text: str = "远端原字", *, target: str = "ot1") -> dict:
    return {
        "id": f"tf_{osid}", "source_id": osid, "target_id": target, "original_text": text,
        "original_family_key": "famA", "original_dsig": "dsA", "original_auto": True, "weight": "M",
        "replacement_family_key": "famB", "replacement_dsig": "dsB", "replacement_weight": "R",
        "replacement_manual": True,
    }


class PagedOnline:
    """mock 线上：/files 遵守 page/limit（可模拟服务端把 limit 截到更小），带 x-pagination-count。"""

    def __init__(self, *, files: int = 203, cap: int = 100, total_header: bool = True,
                 ignore_page: bool = False, typeset: list[dict] | None = None):
        self.file_ids = [f"of{i:03d}" for i in range(files)]
        self.source_ids = [f"os{i:03d}" for i in range(files)]
        self.cap = cap
        self.total_header = total_header
        self.ignore_page = ignore_page
        self.typeset = [dict(x) for x in (typeset or [])]
        self.requests: list[tuple[str, str, dict[str, str]]] = []

    def handle(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        q = dict(req.url.params)
        self.requests.append((req.method, path, q))
        if req.method == "GET" and path == "/v1/projects/onpid":
            return httpx.Response(200, json={
                "id": "onpid", "name": "分页测试项目", "intro": "", "status": 0,
                "source_language": {"code": "ja"},
            })
        if req.method == "GET" and path == "/v1/projects/onpid/targets":
            return httpx.Response(200, json=[{"id": "ot1", "language": {"code": "zh-CN"}}])
        if req.method == "GET" and path == "/v1/projects/onpid/files":
            limit = max(1, min(int(q.get("limit") or 30), self.cap))
            page = 1 if self.ignore_page else max(1, int(q.get("page") or 1))
            start = (page - 1) * limit
            batch = [
                {"id": fid, "name": f"{fid}.png", "type": 2, "page_rank": i}
                for i, fid in enumerate(self.file_ids[start:start + limit], start=start)
            ]
            headers = {"x-pagination-count": str(len(self.file_ids))} if self.total_header else {}
            return httpx.Response(200, json=batch, headers=headers)
        if req.method == "GET" and path.startswith("/v1/files/") and path.endswith("/sources"):
            fid = path.split("/")[3]
            idx = self.file_ids.index(fid)
            return httpx.Response(200, json=[{
                "id": self.source_ids[idx], "content": f"原文{idx}", "x": 0.1, "y": 0.2,
                "vertices": [], "position_type": 1, "machine": False, "my_translation": None,
            }])
        if req.method == "GET" and path == "/v1/projects/onpid/chapters":
            return httpx.Response(200, json={"data": []})
        if req.method == "GET" and path == "/v1/projects/onpid/typeset-fonts":
            tid = q.get("target_id")
            return httpx.Response(200, json={"items": [dict(x) for x in self.typeset if str(x.get("target_id")) == str(tid)]})
        if req.method == "GET" and path == "/v1/projects/onpid/fonts:aggregate":
            return httpx.Response(200, json={"empty": True, "font": {"fonts": []}, "family": {"families": []}})
        return httpx.Response(404, json={"code": 404, "message": f"no route {req.method} {path}"})

    def file_requests(self) -> list[dict[str, str]]:
        return [q for (_m, p, q) in self.requests if p == "/v1/projects/onpid/files"]


def _provider(up: PagedOnline) -> OnlineProvider:
    cfg = SimpleNamespace(url="http://mock.local", token="t", api_prefix="", configured=True, timeout_s=10)
    return OnlineProvider(config=cfg, transport=httpx.MockTransport(up.handle))


# ---------------------------------------------------------------------------
# 1) 分页 helper
# ---------------------------------------------------------------------------
def test_fetch_all_online_pages_honors_total_when_server_caps_page_size():
    up = PagedOnline(files=203, cap=60, total_header=True)  # 请求 limit=100，服务端只给 60 + 总数 203
    provider = _provider(up)
    try:
        items = fetch_all_online_pages(provider, "/v1/projects/onpid/files")
    finally:
        provider.close()
    assert [x["id"] for x in items] == up.file_ids
    reqs = up.file_requests()
    assert [int(q["page"]) for q in reqs] == [1, 2, 3, 4]
    assert all(int(q["limit"]) == 100 for q in reqs)  # 不请求 1000
    assert len(reqs) == 4


def test_fetch_all_online_pages_without_total_uses_short_page():
    up = PagedOnline(files=203, cap=100, total_header=False)
    provider = _provider(up)
    try:
        items = fetch_all_online_pages(provider, "/v1/projects/onpid/files")
    finally:
        provider.close()
    assert [x["id"] for x in items] == up.file_ids
    reqs = up.file_requests()
    assert [int(q["page"]) for q in reqs] == [1, 2, 3]
    assert all(int(q["limit"]) == 100 for q in reqs)


def test_fetch_all_online_pages_stops_on_repeated_page_no_new_ids():
    up = PagedOnline(files=150, cap=100, total_header=False, ignore_page=True)
    provider = _provider(up)
    try:
        items = fetch_all_online_pages(provider, "/v1/projects/onpid/files")
    finally:
        provider.close()
    # 服务端忽略 page：第二页全是已见 id → 停止（不无限循环）；拿到的是第一页 100 条
    assert len(items) == 100
    assert len(up.file_requests()) == 2


# ---------------------------------------------------------------------------
# 2) online_bridge：prepare 全量分页 + typeset-fonts
# ---------------------------------------------------------------------------
def test_refresh_mirror_paginates_all_203_files(tmp_path: Path):
    up = PagedOnline(files=203, total_header=True)
    provider = _provider(up)
    db = Database(tmp_path / "app.db")
    try:
        counts = ob.refresh_mirror(db, provider, None, "onpid", with_images=False)
        assert counts["files"] == 203 and counts["sources"] == 203, counts
        assert [int(q["page"]) for q in up.file_requests()] == [1, 2, 3]
        assert all(int(q["limit"]) == 100 for q in up.file_requests())
        local_pid = counts["local_pid"]
        assert db.query_one("SELECT COUNT(*) AS c FROM file WHERE pid = ?", (local_pid,))["c"] == 203
        assert db.query_one("SELECT COUNT(*) AS c FROM online_file_map WHERE online_pid = 'onpid'")["c"] == 203
        assert db.query_one("SELECT COUNT(*) AS c FROM source WHERE fid IN (SELECT fid FROM file WHERE pid = ?)", (local_pid,))["c"] == 203
        # 幂等：再 prepare 不重复建行
        counts2 = ob.refresh_mirror(db, provider, None, "onpid", with_images=False)
        assert counts2["local_pid"] == local_pid and counts2["files"] == 203 and counts2["sources"] == 203
        assert db.query_one("SELECT COUNT(*) AS c FROM file WHERE pid = ?", (local_pid,))["c"] == 203
        assert db.query_one("SELECT COUNT(*) AS c FROM source")["c"] == 203
    finally:
        provider.close()
        db.close()


def test_refresh_mirror_typeset_upsert_dirty_protection_delete_and_local_only(tmp_path: Path):
    up = PagedOnline(files=2, total_header=True, typeset=[_tf_item("os000", "远端原字")])
    provider = _provider(up)
    db = Database(tmp_path / "app.db")
    try:
        counts1 = ob.refresh_mirror(db, provider, None, "onpid", with_images=False)
        local_pid = counts1["local_pid"]
        assert counts1["typeset"] == 1
        rows = {str(r["slid"]): dict(r) for r in db.query_all("SELECT * FROM typeset_font WHERE pid = ? AND target_language = 'zh-CN'", (local_pid,))}
        assert len(rows) == 1
        slid0 = str(db.query_one("SELECT local_slid FROM online_source_map WHERE online_sid = 'os000'")["local_slid"])
        slid1 = str(db.query_one("SELECT local_slid FROM online_source_map WHERE online_sid = 'os001'")["local_slid"])
        assert rows[slid0]["original_text"] == "远端原字" and rows[slid0]["dirty"] == 0

        # 本地自动化选择（dirty=1）；同时准备一个本地独有 source（未映射线上）的 typeset 行
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_dsig, original_auto, weight, replacement_family_key, replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) "
                "VALUES ('tf_dirty_os001', ?, ?, 'zh-CN', '本地自动化原字', 'famL', NULL, 0, 'R', 'repL', NULL, 'R', 1, ?, 1)",
                (local_pid, slid1, TS),
            )
            local_only_slid, local_only_tf = "s_local_only_prepare_r37", "tf_local_only_prepare_r37"
            conn.execute(
                "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, machine, blank, box_source, confidence, updated_at, dirty) "
                "VALUES (?, NULL, (SELECT fid FROM file WHERE pid = ? LIMIT 1), 99, '本地独有', 0.1, 0.2, '[]', 1, 0, 0, 'local', 0, ?, 0)",
                (local_only_slid, local_pid, TS),
            )
            conn.execute(
                "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_dsig, original_auto, weight, replacement_family_key, replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) "
                "VALUES (?, ?, ?, 'zh-CN', '本地独有原字', 'famL', NULL, 0, 'R', 'repL', NULL, 'R', 0, ?, 0)",
                (local_only_tf, local_pid, local_only_slid, TS),
            )

        # 第二次 prepare：os000 更新；os001 本地 dirty → 保留；本地独有 → 保留
        up.typeset = [_tf_item("os000", "远端原字-改"), _tf_item("os001", "远端原字2")]
        counts2 = ob.refresh_mirror(db, provider, None, "onpid", with_images=False)
        assert counts2["typeset"] == 1, counts2
        rows2 = {str(r["slid"]): dict(r) for r in db.query_all("SELECT * FROM typeset_font WHERE pid = ? AND target_language = 'zh-CN'", (local_pid,))}
        assert rows2[slid0]["original_text"] == "远端原字-改"
        assert rows2[slid1]["original_text"] == "本地自动化原字" and rows2[slid1]["dirty"] == 1
        assert rows2[local_only_slid]["original_text"] == "本地独有原字"

        # 本地 dirty 清零 + 线上删除 os001 的 typeset → 删除本地非 dirty 行；本地独有仍保留
        with db.transaction() as conn:
            conn.execute("UPDATE typeset_font SET dirty = 0 WHERE tlfid = 'tf_dirty_os001'")
        up.typeset = [_tf_item("os000", "远端原字-改")]
        counts3 = ob.refresh_mirror(db, provider, None, "onpid", with_images=False)
        assert counts3["typeset"] == 1, counts3
        rows3 = {str(r["slid"]): dict(r) for r in db.query_all("SELECT * FROM typeset_font WHERE pid = ? AND target_language = 'zh-CN'", (local_pid,))}
        assert slid1 not in rows3
        assert slid0 in rows3 and rows3[slid0]["original_text"] == "远端原字-改"
        assert local_only_slid in rows3
    finally:
        provider.close()
        db.close()


# ---------------------------------------------------------------------------
# 3) online_actions：批量读取 / 转换为本地
# ---------------------------------------------------------------------------
def test_online_actions_all_files_paginates_over_100(tmp_path: Path):
    up = PagedOnline(files=203, total_header=True)
    provider = _provider(up)
    try:
        files = oa._all_online_files(provider, "onpid", "ot1")
    finally:
        provider.close()
    assert [f["id"] for f in files] == up.file_ids
    reqs = up.file_requests()
    assert [int(q["page"]) for q in reqs] == [1, 2, 3]
    assert all(int(q["limit"]) == 100 for q in reqs)
    assert all(q.get("target_id") == "ot1" for q in reqs)


def test_convert_to_local_includes_all_files_over_100(tmp_path: Path):
    up = PagedOnline(files=120, total_header=True)
    provider = _provider(up)
    db = Database(tmp_path / "app.db")
    try:
        res = oa.convert_to_local(db, provider, None, "onpid", with_images=False)
        assert res["ok"] is True and res["already_converted"] is False
        local_pid = res["local_pid"]
        assert res["stats"]["files"] == 120 and res["stats"]["sources"] == 120, res["stats"]
        assert db.query_one("SELECT COUNT(*) AS c FROM file WHERE pid = ?", (local_pid,))["c"] == 120
        assert db.query_one("SELECT COUNT(*) AS c FROM source WHERE fid IN (SELECT fid FROM file WHERE pid = ?)", (local_pid,))["c"] == 120
        reqs = up.file_requests()
        assert [int(q["page"]) for q in reqs] == [1, 2]
        assert all(int(q["limit"]) == 100 for q in reqs)
        # 转换只读线上：没有写方法
        assert all(m == "GET" for (m, _p, _q) in up.requests)
    finally:
        provider.close()
        db.close()
