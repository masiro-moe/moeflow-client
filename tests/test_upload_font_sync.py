"""task-286：本地项目上传时同步「字体设置 + 项目应用的字体替换方案」。

离线：`tests/font_fake_server.py` 在内存里按 backend-v1 真实语义实现字体接口
（团队字体库 upsert / 项目集勾选 / kana-pair / font-schemes / typeset-fonts /
projects fonts:attach），通过 `httpx.MockTransport` 注入，不启端口、不碰 MongoDB。

覆盖：
1. 真实形态的本地数据（复合选择键 ``2|masirotake|n``、假名专用 5/1、kana pair、
   团队级 + 项目集级 scheme、typeset 多语言多页）→ 全链路成功，服务端可回读；
2. id 映射：本地 fiid → server font id；scheme 策略/规则里的 font_id 被改写；
   source slid → server source id；target_language → server target id；
3. 本机字体目录（workspace_meta.font_directory_v2）绝不上传、payload 无 path/file；
4. 幂等：重复上传（日志丢失后重放）不重复建字体 / 方案 / typeset / 清单；
5. 失败可重试：某子阶段 500 → state=failed、stage=fonts、已完成子项不重放；
6. 向后兼容：无字体数据的旧项目跳过 fonts 不报错；旧日志（无 fonts 键）可继续；
7. 旧服务端（团队字体入口 404）→ 方案引用了未入库字体（11005）→ 跳过不阻断。
"""

from __future__ import annotations

import asyncio
import io
import sys
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client.app import create_app

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_server import FakeMoeFlowServer  # noqa: E402
from font_fake_server import FontFakeMixin  # noqa: E402

API = "/local/v1"
TERMINAL = {"succeeded", "failed", "rolled_back"}

KANA_FI = "fi_01KANAANTIQUE0000000000001"
KANJI_FI = "fi_01KANJIJOSHINGO00000000001"
REPL_FI_R = "fi_01MASIROTAKE0000000000000R"
REPL_FI_B = "fi_01MASIROTAKE0000000000000B"
UNUSED_FI = "fi_01UNUSEDFONT000000000000001"


class Asgi:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)

        async def _run():
            async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(_run())

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", path, **kwargs)


@pytest.fixture
def fake() -> FakeMoeFlowServer:
    server = FakeMoeFlowServer(token="test-token")
    font_fake = server.enable_fonts(FontFakeMixin())
    server.fonts = font_fake.fonts
    server.font_selected = font_fake.font_selected
    server.kana_pairs = font_fake.kana_pairs
    server.schemes = font_fake.schemes
    server.typeset = font_fake.typeset
    server.project_fonts = font_fake.project_fonts
    return server


@pytest.fixture
def app(tmp_path: Path, fake: FakeMoeFlowServer):
    application = create_app(
        data_dir=tmp_path / "MoeFlow",
        server_url="http://127.0.0.1:5000",
        server_token="test-token",
        proxy_transport=fake.transport,
        upload_transport=fake.transport,
    )
    yield application
    asyncio.run(application.state.proxy_client.aclose())
    application.state.db.close()


@pytest.fixture
def api(app) -> Asgi:
    return Asgi(app)


def make_png(seed: int = 0, size: int = 24) -> bytes:
    buf = io.BytesIO()
    pixels = bytes(((seed * 37 + x * 11 + y * 7) % 256) for y in range(size) for x in range(size) for _ in range(3))
    Image.frombytes("RGB", (size, size), pixels).save(buf, format="PNG")
    return buf.getvalue()


def make_project(api: Asgi, *, targets: list[str] | None = None, name: str = "字体同步测试") -> str:
    res = api.post(
        f"{API}/workspace/projects",
        json={"name": name, "source_language": "ja", "target_languages": targets or ["zh-CN", "zh-TW"]},
    )
    assert res.status_code == 201, res.text
    return res.json()["pid"]


def import_pages(api: Asgi, pid: str, names: list[str]) -> list[dict]:
    files = [("files", (name, make_png(index + 1), "image/png")) for index, name in enumerate(names)]
    res = api.post(f"{API}/workspace/projects/{pid}/files", files=files)
    assert res.status_code == 200, res.text
    return res.json()["added"]


BOX_1 = {"vertices": [0.10, 0.10, 0.50, 0.10, 0.50, 0.30, 0.10, 0.30], "content": "ミナ"}
BOX_2 = {"vertices": [0.20, 0.60, 0.80, 0.60, 0.80, 0.90, 0.20, 0.90], "content": "お前"}


def save_boxes(api: Asgi, fid: str, boxes: list[dict]) -> list[dict]:
    res = api.put(f"{API}/workspace/files/{fid}/boxes", json={"boxes": boxes})
    assert res.status_code == 200, res.text
    return res.json()["boxes"]


def wait_terminal(api: Asgi, upid: str, *, timeout_s: float = 25.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        res = api.get(f"{API}/upload/sessions/{upid}")
        body = res.json()
        if body["journal"]["state"] in TERMINAL and not body["running"]:
            return body["journal"]
        time.sleep(0.02)
    raise AssertionError("上传会话超时")


def new_session(api: Asgi, pid: str) -> dict:
    res = api.post(f"{API}/upload/sessions", json={"project_id": pid, "dest": {}})
    assert res.status_code == 201, res.text
    return res.json()["journal"]


def start(api: Asgi, upid: str) -> dict:
    res = api.post(f"{API}/upload/sessions/{upid}:start")
    assert res.status_code == 200, res.text
    return res.json()


def upload(api: Asgi, pid: str) -> tuple[str, dict]:
    journal = new_session(api, pid)
    start(api, journal["upid"])
    return journal["upid"], wait_terminal(api, journal["upid"])


# ---------------------------------------------------------------------------
# 本地字体数据种子（直接写本地 SQLite 表；与 local_fonts / font_scheme_api 落库形状一致）
# ---------------------------------------------------------------------------
def seed_fonts(db, *, pid: str, slids: list[str], scheme: bool = True) -> None:
    ts = 1_700_000_000_000
    with db.transaction() as conn:
        rows = [
            # (fiid, kind, tl, family, family_key, weight_key, weights_json, taxonomy, kana_class, script_scope)
            (KANA_FI, 1, "", "G-OTF 秀英アンチック Std", "g-otfantiquestd", "M", '["M"]', 5, 2, 1),
            (KANJI_FI, 1, "", "G-OTF 魚新ゴ Pr6N", "g-otfjoshingopron", "M", '["M"]', 1, 0, 2),
            (REPL_FI_R, 2, "zh-TW", "Masiro Take", "masirotake", "R", '["R"]', 0, 0, 0),
            (REPL_FI_B, 2, "zh-TW", "Masiro Take", "masirotake", "B", '["B"]', 0, 0, 0),
            (UNUSED_FI, 1, "", "Unused Font", "unusedfont", "R", '["R"]', 4, 0, 2),
        ]
        for fiid, kind, tl, family, fk, wk, weights, taxonomy, kana_class, scope in rows:
            conn.execute(
                "INSERT INTO font_identity(fiid, team_id, kind, target_language, family, family_key, taxonomy, "
                "kana_class, script_scope, weights_json, weight_key, source, status, created_at, updated_at) "
                "VALUES (?, 'local-team', ?, ?, ?, ?, ?, ?, ?, ?, ?, 2, 1, ?, ?)",
                (fiid, kind, tl, family, fk, taxonomy, kana_class, scope, weights, wk, ts, ts),
            )
        conn.execute(
            "INSERT INTO font_kana_pair(team_id, kana_family_key, kanji_family_key, weight_map_json, note, source, created_at, updated_at) "
            "VALUES ('local-team', 'g-otfantiquestd', 'g-otfjoshingopron', '{}', '', 2, ?, ?)",
            (ts, ts),
        )
        # 最小可用：1 个源 + 2 个语言（zh-TW：kana 原文 + 替换；zh-CN：kana 原文 + 替换、manual）
        conn.execute(
            "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, "
            "original_auto, weight, replacement_family_key, replacement_weight, replacement_manual, updated_at, dirty) "
            "VALUES ('tf_1', ?, ?, 'zh-TW', 'ミナ', '1|g-otfantiquestd|n', 1, 'M', ?, 'B', 0, ?, 1)",
            (pid, slids[0], "2|masirotake|n", ts),
        )
        conn.execute(
            "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, "
            "original_auto, weight, replacement_family_key, replacement_weight, replacement_manual, updated_at, dirty) "
            "VALUES ('tf_3', ?, ?, 'zh-CN', 'ミナ', '1|g-otfantiquestd|n', 0, 'M', ?, 'R', 1, ?, 1)",
            (pid, slids[0], "2|masirotake|n", ts),
        )
        if scheme:
            strategy = {
                "unify": {
                    "gothic": {
                        "enabled": True,
                        "groups": [
                            {
                                "target": {"font_id": REPL_FI_B, "weight": "B"},
                                "sources": [{"font_id": KANJI_FI, "weight": ""}],
                            }
                        ],
                    },
                    "mincho": {"enabled": False, "groups": []},
                    "maru": {"enabled": False, "groups": []},
                },
                "kana_groups": [],
                "weight_aggregate": {"enabled": False, "pairs": []},
                "out_fonts": {"enabled": False, "fonts": []},
            }
            conn.execute(
                "INSERT INTO font_scheme(fschid, team_id, project_set_id, name, slug, description, target_language, "
                "status, is_default, default_strategy, strategy_json, rules_json, scope_json, origin_json, stats_json, "
                "version, created_at, updated_at) VALUES (?, 'local-team', '', ?, '', '', 'zh-TW', 1, 1, "
                "'map_by_weight', ?, '[]', '{}', '{}', '{}', 1, ?, ?)",
                ("fs_01TEAMSCHEME00000000000001", "默认替换方案", __import__("json").dumps(strategy, ensure_ascii=False), ts, ts),
            )
            # 项目集级方案：legacy rules（match_kind=family → 本地原文字体家族）
            rules = [
                {
                    "match_kind": "family",
                    "match_key": "g-otfantiquestd",
                    "src": {},
                    "targets": [{"rank": 1, "kind": "font", "dsig": "", "family": "Masiro Take"}],
                    "default_rank": 1,
                    "mode": "map_by_weight",
                    "weight_map": {},
                    "note": "",
                    "enabled": True,
                }
            ]
            conn.execute(
                "INSERT INTO font_scheme(fschid, team_id, project_set_id, name, slug, description, target_language, "
                "status, is_default, default_strategy, strategy_json, rules_json, scope_json, origin_json, stats_json, "
                "version, created_at, updated_at) VALUES (?, 'local-team', 'ps_local', ?, '', '', '', 1, 1, "
                "'map_by_weight', '{}', ?, '{}', '{}', '{}', 1, ?, ?)",
                ("fs_01PSSCHENE0000000000000002", "项目集方案", __import__("json").dumps(rules, ensure_ascii=False), ts, ts),
            )


def count_req(fake: FakeMoeFlowServer, method: str, path_contains: str) -> int:
    """数请求（排除 /font-schemes 列表 GET 之类误命中；只匹配精确资源）。"""
    if path_contains == "/fonts":
        return sum(
            1 for r in fake.requests
            if r.method == method and (r.url.path.endswith("/fonts") or r.url.path.endswith("/fonts:attach"))
        )
    return sum(1 for r in fake.requests if r.method == method and path_contains in r.url.path)


# ---------------------------------------------------------------------------
# 1. 完整链路
# ---------------------------------------------------------------------------
def test_full_upload_syncs_fonts_settings_scheme_typeset_and_manifest(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    pages = import_pages(api, pid, ["p001.png", "p002.png"])
    b1 = save_boxes(api, pages[0]["fid"], [BOX_1, BOX_2])
    save_boxes(api, pages[1]["fid"], [BOX_1])
    slids = [b1[0]["slid"], b1[1]["slid"]]
    seed_fonts(app.state.db, pid=pid, slids=slids)

    upid, final = upload(api, pid)
    assert final["state"] == "succeeded", final.get("last_error")
    assert final["stage"] == "finish"
    assert final["fonts"]["state"] == "done"
    assert final["progress"]["percent"] == 100.0
    assert final["progress"]["fonts_total"] > 0
    assert final["progress"]["fonts_done"] == final["progress"]["fonts_total"]

    fonts = fake.fonts
    # 只同步「项目用到的 + 方案/配套对引用」的字体：kana（5/1）+ kanji + 替换字重 R/B；未用的不传
    by_family_weight = {
        (r["kind"], r["family_key"], r["weight_key"]): r for r in fonts.values()
    }
    assert set(by_family_weight) == {
        (1, "g-otfantiquestd", "M"),
        (1, "g-otfjoshingopron", "M"),
        (2, "masirotake", "R"),
        (2, "masirotake", "B"),
    }
    kana = by_family_weight[(1, "g-otfantiquestd", "M")]
    assert kana["taxonomy"] == 5 and kana["script_scope"] == 1 and kana["kana_class"] == 2
    assert kana["family_key"] == "g-otfantiquestd"
    assert kana["family"] == "G-OTF 秀英アンチック Std"
    repl = by_family_weight[(2, "masirotake", "B")]
    assert repl["target_language"] == "zh-TW" and repl["kind"] == 2

    # 项目集勾选：字体挂在 ps-1 下
    assert {f["id"] for f in fonts.values()} <= fake.font_selected.get("pset-1", set() - set())
    assert len(fake.font_selected.get("pset-1", set())) == 4

    # 配套对：假名 → 汉字（用 server font id）
    pair = fake.kana_pairs[("team-1", "g-otfantiquestd")]
    assert pair["kanji_family_key"] == "g-otfjoshingopron"

    # 方案：团队级（stratgegy font_id 被改写为 server id）+ 项目集级（legacy rules）
    team_schemes = [s for s in fake.schemes.values() if s["project_set"] is None]
    ps_schemes = [s for s in fake.schemes.values() if s["project_set"] == "pset-1"]
    assert len(team_schemes) == 1 and len(ps_schemes) == 1
    ts = team_schemes[0]
    assert ts["name"] == "默认替换方案" and ts["is_default"] is True
    group = ts["strategy"]["unify"]["gothic"]["groups"][0]
    assert group["target"]["font_id"] == by_family_weight[(2, "masirotake", "B")]["id"]
    assert group["sources"][0]["font_id"] == by_family_weight[(1, "g-otfjoshingopron", "M")]["id"]
    ps = ps_schemes[0]
    assert ps["name"] == "项目集方案" and ps["is_default"] is True
    assert ps["rules"][0]["match_kind"] == "family"
    assert ps["rules"][0]["targets"][0]["family"] == "Masiro Take"

    # 逐框选择：server source id + server target id 映射；family 选择键原值保留
    server_pid = final["server"]["project_id"]
    project_sources = {
        s["id"]: s for s in fake.sources.values()
        if (fake.files[s["file_id"]].get("project_id") == server_pid)
    }
    rows = list(fake.typeset.values())
    assert len(rows) == 2
    targets = {t["language"]["code"]: t["id"] for t in fake.projects[server_pid]["targets"]}
    tw_rows = [r for r in rows if r["target_id"] == targets["zh-TW"]]
    assert len(tw_rows) == 1
    mapped = tw_rows[0]
    assert mapped["original_family_key"] == "1|g-otfantiquestd|n"
    assert mapped["weight"] == "M"
    assert mapped["replacement_family_key"] == "2|masirotake|n"
    assert mapped["replacement_weight"] == "B"
    assert mapped["original_auto"] is True and mapped["replacement_manual"] is False
    # source 是本次新建的服务端 source（不是本地 slid）
    for r in rows:
        assert r["source_id"] in project_sources
        assert r["source_id"].startswith("src-")
        assert r["source_id"] not in slids
    zh_row = next(r for r in rows if r["target_id"] == targets["zh-CN"])
    assert zh_row["replacement_weight"] == "R" and zh_row["replacement_manual"] is True
    assert zh_row["original_auto"] is False
    # 两个语言块各自指向自己的 target（zh-TW ≠ zh-CN）
    assert zh_row["target_id"] != mapped["target_id"]

    # 项目原文字体清单：假名 + 汉字（不含替换字体）
    attached = fake.project_fonts[server_pid]
    kinds = {(f["family"], f["taxonomy"], f["script_scope"]) for f in attached.values()}
    assert ("G-OTF 秀英アンチック Std", 5, 1) in kinds
    assert ("G-OTF 魚新ゴ Pr6N", 1, 2) in kinds
    assert all("Masiro" not in f["family"] for f in attached.values())
    kana_attach = next(f for f in attached.values() if f["family"] == "G-OTF 秀英アンチック Std")
    assert kana_attach["weight_range"] == ["M"]

    # 本机目录 / 文件绝不上传：只查「字体相关请求」的 body（图片上传 multipart 里本来就有 file 字段）
    font_requests = [
        r for r in fake.requests
        if ("/fonts" in r.url.path or "/font-schemes" in r.url.path
            or r.url.path.endswith("/kana-pair") or r.url.path.endswith("/typeset-fonts"))
    ]
    assert font_requests, "应该发过字体相关请求"
    for req in font_requests:
        text = req.content.decode("utf-8", "ignore")
        assert "font_directory" not in text and "user-fonts" not in text
        assert '"path"' not in text and '"file"' not in text and '"content"' not in text
        assert "user-fonts" not in text and "data:font" not in text
        # 也没有把本地 fi_ id 当字体引用发上去（已改写为服务端 id）
        assert '"font_id": "fi_' not in text


def test_local_font_directory_meta_is_never_synced(api: Asgi, app, fake: FakeMoeFlowServer):
    app.state.db.set_meta("font_directory_v2", '{"original": "D:\\\\user-fonts\\\\sample"}')
    pid = make_project(api)
    upload(api, pid)
    for req in fake.requests:
        assert b"font_directory" not in req.content and b"user-fonts" not in req.content


# ---------------------------------------------------------------------------
# 2. 幂等：同一项目日志丢失 → 重放不重复建
# ---------------------------------------------------------------------------
def test_republish_is_idempotent_when_journal_is_lost(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    pages = import_pages(api, pid, ["p001.png"])
    boxes = save_boxes(api, pages[0]["fid"], [BOX_1])
    seed_fonts(app.state.db, pid=pid, slids=[boxes[0]["slid"]])

    upid, final = upload(api, pid)
    assert final["state"] == "succeeded", final.get("last_error")
    first_counts = (
        len(fake.fonts), len(fake.schemes), len(fake.typeset), len(fake.project_fonts[final["server"]["project_id"]])
    )

    # 模拟「日志整个丢了 + 本地不知道已上传」
    data_dir = Path(app.state.settings.data_dir)
    (data_dir / "projects" / pid / "upload_journal.json").unlink()
    with app.state.db.transaction() as conn:
        conn.execute("UPDATE project SET mode='local_only', sid=NULL WHERE pid=?", (pid,))
        conn.execute("UPDATE file SET sid=NULL WHERE pid=?", (pid,))
        conn.execute("UPDATE source SET sid=NULL WHERE fid IN (SELECT fid FROM file WHERE pid=?)", (pid,))

    again = new_session(api, pid)
    assert again["upid"] == upid
    start(api, again["upid"])
    final2 = wait_terminal(api, again["upid"])
    assert final2["state"] == "succeeded", final2.get("last_error")
    second_counts = (
        len(fake.fonts), len(fake.schemes), len(fake.typeset), len(fake.project_fonts[final["server"]["project_id"]])
    )
    assert second_counts == first_counts, (first_counts, second_counts)
    assert len(fake.sessions) == 1 and len(fake.projects) == 1
    # 重放时字体是 upsert（updated），不是新建
    assert next(r for r in fake.requests if r.url.path.endswith("/fonts") and r.method == "POST")


# ---------------------------------------------------------------------------
# 3. 失败可重试：字体接口 500 → stage=fonts、可续传、已完成字体不重放
# ---------------------------------------------------------------------------
def test_font_stage_failure_is_recorded_and_retry_resumes(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    pages = import_pages(api, pid, ["p001.png", "p002.png"])
    boxes = save_boxes(api, pages[0]["fid"], [BOX_1])
    seed_fonts(app.state.db, pid=pid, slids=[boxes[0]["slid"]])

    journal = new_session(api, pid)
    upid = journal["upid"]
    # 方案创建失败一次（500）
    fake.fail_next(method="POST", path_contains="/font-schemes", times=1, status=500)
    start(api, upid)
    failed = wait_terminal(api, upid)
    assert failed["state"] == "failed"
    assert failed["stage"] == "fonts"
    assert failed["last_error"]["status"] == 500
    assert failed["fonts"]["state"] == "failed"
    assert failed["server"]["sealed"] is False, "字体阶段失败不能封存"
    fonts_before = len(fake.fonts)
    assert fonts_before == 4
    assert all(item["state"] == "done" for item in failed["fonts"]["fonts"].values())
    assert failed["fonts"]["pairs"]["g-otfantiquestd"]["state"] == "done"

    # 重试：已 done 的字体/配套对不再重放；从失败处继续
    # （只数字体入库 + 配套对请求；/font-schemes 是失败处本身会重试）
    def font_import_calls() -> int:
        return sum(
            1 for r in fake.requests
            if (r.method == "POST" and r.url.path.endswith("/fonts")) or (r.method == "PUT" and r.url.path.endswith("/kana-pair"))
        )
    import_calls_before = font_import_calls()
    start(api, upid)
    final = wait_terminal(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")
    import_calls_after = font_import_calls()
    assert import_calls_after == import_calls_before, "已完成的字体导入/配套对不应重放"
    assert len(fake.fonts) == fonts_before
    assert len(fake.schemes) == 2
    assert len(fake.typeset) == 2
    assert final["attempts"] == 2


def test_flush_then_upload_sends_real_typeset_choices(api: Asgi, app, fake: FakeMoeFlowServer):
    """用本地 API 真实写入 typeset-fonts（PUT）+ 字体库 POST，再上传 → 服务端回读一致。"""
    pid = make_project(api, targets=["zh-TW"])
    page = import_pages(api, pid, ["p001.png"])[0]
    boxes = save_boxes(api, page["fid"], [BOX_1, BOX_2])
    ts = 1_700_000_000_000
    with app.state.db.transaction() as conn:
        for fiid, kind, tl, family, fk, wk, weights, taxonomy, kana_class, scope in (
            (KANA_FI, 1, "", "A-OTF Antique Std", "a-otfantiquestd", "M", '["M"]', 5, 1, 1),
            (KANJI_FI, 1, "", "A-OTF Shingo Std", "a-otfshingostd", "M", '["M"]', 1, 0, 2),
            (REPL_FI_R, 2, "zh-TW", "Masiro Take", "masirotake", "R", '["R"]', 0, 0, 0),
            (REPL_FI_B, 2, "zh-TW", "Masiro Take", "masirotake", "B", '["B"]', 0, 0, 0),
        ):
            conn.execute(
                "INSERT INTO font_identity(fiid, team_id, kind, target_language, family, family_key, taxonomy, "
                "kana_class, script_scope, weights_json, weight_key, source, status, created_at, updated_at) "
                "VALUES (?, 'local-team', ?, ?, ?, ?, ?, ?, ?, ?, ?, 2, 1, ?, ?)",
                (fiid, kind, tl, family, fk, taxonomy, kana_class, scope, weights, wk, ts, ts),
            )
        conn.execute(
            "INSERT INTO font_kana_pair(team_id, kana_family_key, kanji_family_key, weight_map_json, note, source, created_at, updated_at) "
            "VALUES ('local-team', 'a-otfantiquestd', 'a-otfshingostd', '{\"M\": \"M\"}', 'n', 2, ?, ?)",
            (ts, ts),
        )
    # 逐框选择经本地 HTTP API 写入（与前端 PUT /local/v1/projects/<pid>/typeset-fonts 同契约）
    res = api.put(
        f"{API}/projects/{pid}/typeset-fonts",
        json={
            "target_id": "zh-TW",
            "items": [
                {
                    "source_id": boxes[0]["slid"],
                    "original_text": BOX_1["content"],
                    "original_family_key": "1|a-otfantiquestd|n",
                    "original_dsig": None,
                    "original_auto": True,
                    "weight": "M",
                    "replacement_family_key": "2|masirotake|n",
                    "replacement_dsig": None,
                    "replacement_weight": "B",
                    "replacement_manual": False,
                },
                {
                    "source_id": boxes[1]["slid"],
                    "original_text": BOX_2["content"],
                    "original_family_key": "1|a-otfshingostd|n",
                    "weight": "M",
                },
            ],
        },
    )
    assert res.status_code == 200, res.text
    upid, final = upload(api, pid)
    assert final["state"] == "succeeded", final.get("last_error")
    server_pid = final["server"]["project_id"]
    target_id = fake.projects[server_pid]["targets"][0]["id"]
    rows = [r for (p, _s, t), r in fake.typeset.items() if p == server_pid and t == target_id]
    assert len(rows) == 2
    first = next(r for r in rows if r["original_text"] == BOX_1["content"])
    assert first["original_family_key"] == "1|a-otfantiquestd|n"
    assert first["replacement_family_key"] == "2|masirotake|n" and first["replacement_weight"] == "B"
    assert first["original_auto"] is True and first["replacement_manual"] is False
    server_source_ids = {
        s["id"]: s for s in fake.sources.values() if fake.files[s["file_id"]]["project_id"] == server_pid
    }
    assert first["source_id"] in server_source_ids
    # 每条 typeset 的 source_id 都是服务端新建的 source、且 content 对得上
    assert server_source_ids[first["source_id"]]["content"] == BOX_1["content"]
    # 分类字段在服务端保留：假名专用 5/1 + kana_class=1
    kana = next(f for f in fake.fonts.values() if f["family_key"] == "a-otfantiquestd")
    assert kana["taxonomy"] == 5 and kana["script_scope"] == 1 and kana["kana_class"] == 1
    pair = fake.kana_pairs[("team-1", "a-otfantiquestd")]
    assert pair["kanji_family_key"] == "a-otfshingostd" and pair["weight_map"] == {"M": "M"} and pair["note"] == "n"
    # 清单
    families = {f["family"] for f in fake.project_fonts[server_pid].values()}
    assert families == {"A-OTF Antique Std", "A-OTF Shingo Std"}


def test_rollback_then_reupload_recreates_fonts_and_typeset(api: Asgi, app, fake: FakeMoeFlowServer):
    """回滚 → 服务端项目/字体选择被删（字体库保留）→ 重新上传（新 upid）字体阶段重跑且成功。"""
    pid = make_project(api)
    pages = import_pages(api, pid, ["p001.png"])
    boxes = save_boxes(api, pages[0]["fid"], [BOX_1])
    seed_fonts(app.state.db, pid=pid, slids=[boxes[0]["slid"]])
    upid, final = upload(api, pid)
    assert final["state"] == "succeeded", final.get("last_error")
    server_pid = final["server"]["project_id"]
    assert len(fake.typeset) == 2 and len(fake.project_fonts[server_pid]) == 2

    # 回滚：假服务端删除项目 + 关联 source；测试里同步清掉项目范围字体数据（字体库/方案保留）
    plan = api.post(f"{API}/upload/sessions/{upid}:rollback", json={"dry_run": True}).json()["plan"]
    done = api.post(f"{API}/upload/sessions/{upid}:rollback", json={"dry_run": False})
    assert done.status_code == 200 and done.json()["already"] is False
    assert server_pid not in fake.projects
    fake.typeset.clear()
    fake.project_fonts.pop(server_pid, None)
    assert fake.fonts and fake.schemes, "团队字体库与替换方案不随项目回滚删除"

    fresh = new_session(api, pid)
    assert fresh["upid"] != upid
    start(api, fresh["upid"])
    final2 = wait_terminal(api, fresh["upid"])
    assert final2["state"] == "succeeded", final2.get("last_error")
    new_server_pid = final2["server"]["project_id"]
    assert new_server_pid != server_pid
    assert len(fake.fonts) == 4, "重传不重复建字体"
    assert len(fake.schemes) == 2, "重传不重复建方案"
    assert len(fake.typeset) == 2 and all(p == new_server_pid for (p, _s, _t) in fake.typeset)
    assert len(fake.project_fonts[new_server_pid]) == 2


def test_typeset_failure_retry_and_attach_skipped_without_original(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    pages = import_pages(api, pid, ["p001.png"])
    boxes = save_boxes(api, pages[0]["fid"], [BOX_1])
    # scheme=False：只同步 typeset / attach（不涉及方案）
    seed_fonts(app.state.db, pid=pid, slids=[boxes[0]["slid"]], scheme=False)
    upid = new_session(api, pid)["upid"]
    # typeset 按语言排序（zh-CN 先、zh-TW 后）逐个 PUT；第一次（zh-CN）503
    fake.fail_next(method="PUT", path_contains="/typeset-fonts", times=1, status=503)
    start(api, upid)
    failed = wait_terminal(api, upid)
    assert failed["state"] == "failed" and failed["stage"] == "fonts"
    assert failed["fonts"]["typeset"]["zh-CN"]["state"] == "failed"
    assert failed["fonts"]["typeset"]["zh-CN"]["error"]
    assert "zh-TW" not in failed["fonts"]["typeset"], "zh-CN 失败后不该已经写 zh-TW"
    start(api, upid)
    final = wait_terminal(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")
    assert len(fake.typeset) == 2


def test_project_with_only_typeset_no_identity_attaches_unknown_original_family(api: Asgi, app, fake: FakeMoeFlowServer):
    """本地字体库是空的（或 typeset 键与库不匹配）：typeset 仍上传（选择键原值），清单用 family_key 兜底。"""
    pid = make_project(api)
    pages = import_pages(api, pid, ["p001.png"])
    boxes = save_boxes(api, pages[0]["fid"], [BOX_1])
    ts = 1_700_000_000_000
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, "
            "original_auto, weight, replacement_family_key, replacement_weight, replacement_manual, updated_at, dirty) "
            "VALUES ('tf_only', ?, ?, 'zh-TW', 'ミナ', '1|g-otfantiquestd|n', 1, 'M', '2|masirotake|n', 'B', 0, ?, 1)",
            (pid, boxes[0]["slid"], ts),
        )
    upid, final = upload(api, pid)
    assert final["state"] == "succeeded", final.get("last_error")
    assert len(fake.fonts) == 0, "库里没有对应字体 → 不凭空造字体条目"
    assert len(fake.typeset) == 1
    row = next(iter(fake.typeset.values()))
    assert row["original_family_key"] == "1|g-otfantiquestd|n"
    assert row["replacement_family_key"] == "2|masirotake|n"
    attached = fake.project_fonts[final["server"]["project_id"]]
    assert len(attached) == 1
    only = next(iter(attached.values()))
    assert only["family"] == "g-otfantiquestd"[:255] and only["family_key"] == "g-otfantiquestd"
    assert only["taxonomy"] == 0 and only["script_scope"] == 0
    assert only["weight_range"] == ["M"]


# ---------------------------------------------------------------------------
# 4. 向后兼容
# ---------------------------------------------------------------------------
def test_project_without_font_data_skips_font_stage(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    pages = import_pages(api, pid, ["p001.png"])
    save_boxes(api, pages[0]["fid"], [BOX_1])
    upid, final = upload(api, pid)
    assert final["state"] == "succeeded", final.get("last_error")
    assert final["fonts"]["state"] == "done"
    assert final["fonts"]["skipped"] == "no_font_data"
    assert count_req(fake, "POST", "/fonts") == 0
    assert count_req(fake, "PUT", "/typeset-fonts") == 0
    assert count_req(fake, "POST", "/fonts:attach") == 0
    assert final["progress"]["fonts_total"] == 0
    assert final["progress"]["percent"] == 100.0


def test_legacy_journal_without_fonts_key_continues(api: Asgi, app, fake: FakeMoeFlowServer):
    """旧日志（没有 fonts 键、已到 sources done、尚未上传译文）→ 继续上传能补上字体阶段。"""
    pid = make_project(api)
    pages = import_pages(api, pid, ["p001.png"])
    boxes = save_boxes(api, pages[0]["fid"], [BOX_1])
    seed_fonts(app.state.db, pid=pid, slids=[boxes[0]["slid"]], scheme=False)
    journal = new_session(api, pid)
    upid = journal["upid"]
    # 模拟旧版本：先跑到 sources 失败（译文阶段前），手工删掉 fonts 键
    fake.fail_next(method="POST", path_contains="/translations", times=0)  # 不注入；只是演示
    start(api, upid)
    final = wait_terminal(api, upid)
    assert final["state"] == "succeeded", final.get("last_error")
    path = Path(app.state.settings.data_dir) / "projects" / pid / "upload_journal.json"
    import json as _json

    legacy = _json.loads(path.read_text(encoding="utf-8"))
    legacy.pop("fonts", None)
    legacy["state"] = "failed"
    legacy["stage"] = "translations"
    legacy["server"]["sealed"] = False
    legacy["translations"] = {}
    path.write_text(_json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    with app.state.db.transaction() as conn:
        conn.execute("UPDATE project SET mode='local_only', dirty=1, updated_at=1 WHERE pid=?", (pid,))
    # 重新跑：旧日志没有 fonts 键 → 补空块 → 字体阶段补齐
    start(api, upid)
    final2 = wait_terminal(api, upid)
    assert final2["state"] == "succeeded", final2.get("last_error")
    assert final2["fonts"]["state"] == "done" and final2["fonts"].get("counts", {}).get("fonts") == 4


def test_old_server_without_project_set_font_endpoint_falls_back_to_team_endpoint(api: Asgi, app, fake: FakeMoeFlowServer):
    pid = make_project(api)
    pages = import_pages(api, pid, ["p001.png"])
    boxes = save_boxes(api, pages[0]["fid"], [BOX_1])
    seed_fonts(app.state.db, pid=pid, slids=[boxes[0]["slid"]], scheme=False)
    # 旧服务端没有项目集字体入口 → 404；回退团队入口后成功
    fake.fail_next(method="POST", path_contains="/project-sets/pset-1/fonts", times=9, status=404)
    upid, final = upload(api, pid)
    assert final["state"] == "succeeded", final.get("last_error")
    assert len(fake.fonts) == 4
    assert fake.font_selected.get("pset-1", set()) == set(), "回退路径不自动勾选"


def test_scheme_with_unresolvable_font_refs_is_skipped_not_blocking(api: Asgi, app, fake: FakeMoeFlowServer):
    """策略引用了本地库里不存在的 server font → 服务端 11005 → 方案 skipped，上传仍成功。"""
    pid = make_project(api)
    pages = import_pages(api, pid, ["p001.png"])
    boxes = save_boxes(api, pages[0]["fid"], [BOX_1])
    seed_fonts(app.state.db, pid=pid, slids=[boxes[0]["slid"]], scheme=False)
    ts = 1_700_000_000_000
    bad_strategy = {
        "unify": {"gothic": {"enabled": True, "groups": [
            {"target": {"font_id": "font_missing_on_server", "weight": "B"}, "sources": []}
        ]}},
        "kana_groups": [],
        "weight_aggregate": {"enabled": False, "pairs": []},
        "out_fonts": {"enabled": False, "fonts": []},
    }
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO font_scheme(fschid, team_id, project_set_id, name, slug, description, target_language, "
            "status, is_default, default_strategy, strategy_json, rules_json, scope_json, origin_json, stats_json, "
            "version, created_at, updated_at) VALUES ('fs_01BADSCHENE000000000000003', 'local-team', '', '坏方案', '', '', '', 1, 0, "
            "'map_by_weight', ?, '[]', '{}', '{}', '{}', 1, ?, ?)",
            (__import__("json").dumps(bad_strategy, ensure_ascii=False), ts, ts),
        )
    upid, final = upload(api, pid)
    assert final["state"] == "succeeded", final.get("last_error")
    assert final["fonts"]["schemes"]["fs_01BADSCHENE000000000000003"]["state"] == "skipped"
    assert final["fonts"]["schemes"]["fs_01BADSCHENE000000000000003"]["skipped"] == "unresolved_font_refs"


# ---------------------------------------------------------------------------
# 5. 纯函数
# ---------------------------------------------------------------------------
def test_font_sync_pure_helpers():
    from moeflow_client.upload import font_sync as fs

    assert fs.parse_family_selector("2|masirotake|n") == (2, "masirotake", False)
    assert fs.parse_family_selector("1|g-otfantiquestd|i") == (1, "g-otfantiquestd", True)
    assert fs.parse_family_selector("g-otfantiquestd") == (1, "g-otfantiquestd", None)
    assert fs.parse_family_selector(None) == (1, "", None)

    payload = fs.font_identity_payload(
        {
            "fiid": KANA_FI, "kind": 1, "target_language": "", "family": "G-OTF 秀英アンチック Std",
            "family_ja": "", "family_zh": "", "family_key": "g-otfantiquestd", "aliases_json": "[]",
            "ps_names_json": '["AntiqueStd-ANM"]', "taxonomy": 5, "kana_class": 2, "script_scope": 1,
            "weights_json": '["M"]', "weight_key": "M", "italic": 0, "style": "", "versions_json": "[]",
            "license_note": "", "source": 2, "source_note": "", "status": 1,
            "dsig": "", "fsig": "", "ffp": "", "gguard": "", "vendor_key": "", "product": "",
        }
    )
    assert payload["taxonomy"] == 5 and payload["script_scope"] == 1 and payload["kana_class"] == 2
    assert payload["weights"] == ["M"]
    assert "path" not in payload and "file" not in payload and "font_directory" not in str(payload)

    strategy = {
        "unify": {"gothic": {"enabled": True, "groups": [
            {"target": {"font_id": "font-0001", "weight": "B"}, "sources": [{"font_id": KANA_FI}]}
        ]}},
        "out_fonts": {"enabled": True, "fonts": [{"font_id": "font-0002", "weight": "M"}]},
    }
    rewritten = fs.rewrite_strategy_font_ids(strategy, {KANA_FI: "font-0009"})
    assert rewritten["unify"]["gothic"]["groups"][0]["sources"][0]["font_id"] == "font-0009"
    assert rewritten["unify"]["gothic"]["groups"][0]["target"]["font_id"] == "font-0001"
    assert fs.scheme_font_ids({"strategy": strategy}) == {KANA_FI, "font-0001", "font-0002"}
    rules = [{"match_key": "fi_abc", "src": {"font_id": KANA_FI}, "targets": [{"font_id": "font-0001"}]}]
    rewritten_rules = fs.rewrite_rules_font_ids(rules, {KANA_FI: "font-0009", "fi_abc": KANA_FI})
    assert rewritten_rules[0]["match_key"] == KANA_FI
    assert rewritten_rules[0]["src"]["font_id"] == "font-0009"
    assert fs.scheme_font_roles({"rules": rules})["sources"] == {KANA_FI, "fi_abc"}
