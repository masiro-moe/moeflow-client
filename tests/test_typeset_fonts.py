"""task-151 · 嵌字字体数据集 `typeset_font`（客户端本地：SQLite 表 + `/local/v1` GET/PUT + 删除级联）。

契约：`15-client/嵌字字体-数据集.md`（web `/v1` 与本地 `/local/v1` 同路径同契约）。
复用 `test_v1compat.py` 的 `Api` / `api` / `app` 夹具与建项目/上传/建框 helper（全部本地 ASGI，零网络）。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_v1compat import (  # noqa: E402
    BOX,
    Api,
    api,
    app,
    create_source,
    make_png,
    new_project,
    upload_file,
)
from moeflow_client.app import create_app  # noqa: E402
from moeflow_client.db import SCHEMA_VERSION  # noqa: E402

ITEM_KEYS = {
    "id",
    "source_id",
    "target_id",
    "original_text",
    "original_family_key",
    "original_dsig",
    "original_auto",
    "weight",
    "replacement_family_key",
    "replacement_dsig",
    "replacement_weight",
    "replacement_manual",
}
CHOICE_FIELDS = (
    "original_text",
    "original_family_key",
    "original_dsig",
    "original_auto",
    "weight",
    "replacement_family_key",
    "replacement_dsig",
    "replacement_weight",
    "replacement_manual",
)
TABLE_COLUMNS = {
    "tlfid",
    "pid",
    "slid",
    "target_language",
    "original_text",
    "original_family_key",
    "original_dsig",
    "original_auto",
    "weight",
    "replacement_family_key",
    "replacement_dsig",
    "replacement_weight",
    "replacement_manual",
    "updated_at",
    "dirty",
}


def close_app(app) -> None:
    try:
        app.state.automation.shutdown(wait=False)
    except Exception:  # noqa: BLE001
        pass
    try:
        app.state.detect_tasks.shutdown(wait=False)
    except Exception:  # noqa: BLE001
        pass
    try:
        asyncio.run(app.state.proxy_client.aclose())
    except Exception:  # noqa: BLE001
        pass
    app.state.db.close()


def targets_of(api: Api, pid: str) -> dict[str, dict]:
    res = api.get(f"/projects/{pid}/targets")
    assert res.status_code == 200, res.text
    return {t["language"]["code"]: t for t in res.json()}


def get_fonts(api: Api, pid: str, target_id: str):
    return api.get(f"/projects/{pid}/typeset-fonts", params={"target_id": target_id})


def put_fonts(api: Api, pid: str, target_id: str, items: list[dict]):
    return api.put(f"/projects/{pid}/typeset-fonts", json={"target_id": target_id, "items": items})


def font_rows(app, pid: str | None = None) -> list[dict]:
    rows = app.state.db.query_all("SELECT * FROM typeset_font ORDER BY tlfid")
    out = [dict(r) for r in rows]
    if pid is not None:
        out = [r for r in out if r["pid"] == pid]
    return out


def full_item(source_id: str, **overrides) -> dict:
    item = {
        "source_id": source_id,
        "original_text": "原字体文本",
        "original_family_key": "fam_original",
        "original_dsig": "sig_original",
        "original_auto": False,
        "weight": "B",
        "replacement_family_key": "fam_replacement",
        "replacement_dsig": "sig_replacement",
        "replacement_weight": "M",
        "replacement_manual": False,
    }
    item.update(overrides)
    return item


# ===========================================================================
# 1. schema：新表 + add-only 迁移（旧库打开自动建表；数据保留；user_version 不变）
# ===========================================================================
def test_typeset_font_table_schema_and_additive_migration(tmp_path: Path):
    ws = tmp_path / "schema-ws"
    app1 = create_app(data_dir=ws)
    try:
        db = app1.state.db
        assert SCHEMA_VERSION == 3, "add-only 不改 SCHEMA_VERSION"
        assert db.schema_version == 3, "user_version 保持 3（不是新 v4）"
        cols = {str(r["name"]) for r in db.query_all("PRAGMA table_info(typeset_font)")}
        assert cols == TABLE_COLUMNS, cols
        # 唯一键 (slid, target_language) + 外键（ON DELETE CASCADE）
        uniques = [r for r in db.query_all("PRAGMA index_list(typeset_font)") if int(r["unique"]) == 1]
        assert uniques, "需要 UNIQUE(slid, target_language)"
        ucols = [str(r["name"]) for r in db.query_all(f'PRAGMA index_info("{uniques[0]["name"]}")')]
        assert set(ucols) == {"slid", "target_language"}
        fks = {str(r["from"]): (str(r["table"]), str(r["on_delete"])) for r in db.query_all("PRAGMA foreign_key_list(typeset_font)")}
        assert fks.get("slid") == ("source", "CASCADE"), fks
        assert fks.get("pid") == ("project", "CASCADE"), fks
        # 造点数据（项目 / 框 / 其它表），随后模拟“旧库没有 typeset_font 表”
        project = new_project(Api(app1), name="迁移旧库")
        pid = project["id"]
        fid = upload_file(Api(app1), pid)["id"]
        src = create_source(Api(app1), fid, content="原文一")
        api1 = Api(app1)
        tid = targets_of(api1, pid)["zh-CN"]["id"]
        assert put_fonts(api1, pid, tid, [full_item(src["id"])]).status_code == 200
        n_before = len(font_rows(app1))
        assert n_before == 1
    finally:
        close_app(app1)

    # 用原生 sqlite 再打开：DROP TABLE typeset_font → 模拟旧库；user_version 仍 3
    import sqlite3

    conn = sqlite3.connect(ws / "app.db")
    try:
        conn.execute("DROP TABLE typeset_font")
        conn.commit()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM project").fetchone()[0] == 1
    finally:
        conn.close()

    app2 = create_app(data_dir=ws)
    try:
        db2 = app2.state.db
        assert db2.schema_version == 3
        cols2 = {str(r["name"]) for r in db2.query_all("PRAGMA table_info(typeset_font)")}
        assert cols2 == TABLE_COLUMNS, "旧库重新打开 → add-only 自动重建 typeset_font"
        assert db2.query_one("SELECT COUNT(*) AS c FROM project")["c"] == 1, "既有数据不动"
        assert db2.query_one("SELECT COUNT(*) AS c FROM source")["c"] == 1
        assert db2.query_one("SELECT COUNT(*) AS c FROM typeset_font")["c"] == 0, "旧库原本无字体行"
    finally:
        close_app(app2)


# ===========================================================================
# 2. GET 空 → PUT → GET 回读；9 choice 字段 / id / target_id / source_id
# ===========================================================================
def test_get_empty_put_get_roundtrip(api: Api, app):
    project = new_project(api, name="字体往返")
    pid = project["id"]
    fid = upload_file(api, pid)["id"]
    s1 = create_source(api, fid, content="原文一")
    s2 = create_source(api, fid, content="原文二")
    tz = targets_of(api, pid)["zh-CN"]
    tid = tz["id"]

    empty = get_fonts(api, pid, tid)
    assert empty.status_code == 200 and empty.json() == {"items": []}, "没有行 = 该语言无字体选择（默认空 choice）"
    # 语言 code 也可当 target_id（旧链接 / 手写兼容）
    assert get_fonts(api, pid, "zh-CN").json() == {"items": []}

    r = put_fonts(
        api,
        pid,
        tid,
        [
            full_item(s1["id"], original_text="原文一", original_auto=True, replacement_manual=True),
            {"source_id": s2["id"], "original_text": "原文二", "weight": "H"},
        ],
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"message": "保存成功", "saved": 2, "deleted": 0}

    got = get_fonts(api, pid, tid)
    assert got.status_code == 200
    body = got.json()
    assert set(body) == {"items"} and len(body["items"]) == 2
    items = body["items"]
    assert [i["source_id"] for i in items] == [s1["id"], s2["id"]], "按 source 顺序返回"
    for it in items:
        assert set(it) == ITEM_KEYS, "契约字段 = id/source_id/target_id + 9 choice"
        assert it["id"].startswith("tf_") and it["target_id"] == tid
    a, b = items
    assert a["id"] != b["id"]
    assert a == {
        "id": a["id"],
        "source_id": s1["id"],
        "target_id": tid,
        "original_text": "原文一",
        "original_family_key": "fam_original",
        "original_dsig": "sig_original",
        "original_auto": True,
        "weight": "B",
        "replacement_family_key": "fam_replacement",
        "replacement_dsig": "sig_replacement",
        "replacement_weight": "M",
        "replacement_manual": True,
    }
    assert b == {
        "id": b["id"],
        "source_id": s2["id"],
        "target_id": tid,
        "original_text": "原文二",
        "original_family_key": None,
        "original_dsig": None,
        "original_auto": False,
        "weight": "H",
        "replacement_family_key": None,
        "replacement_dsig": None,
        "replacement_weight": None,
        "replacement_manual": False,
    }
    # 用语言 code 查询等价
    assert get_fonts(api, pid, "zh-CN").json()["items"] == items
    # 落库：tlfid / pid / slid / target_language / dirty=1；原文表未被字体写入（原文字段独立，不改 source.content）
    rows = font_rows(app, pid)
    assert len(rows) == 2
    assert {r["slid"] for r in rows} == {s1["id"], s2["id"]}
    assert all(r["target_language"] == "zh-CN" and r["pid"] == pid and r["dirty"] == 1 for r in rows)
    assert {r["tlfid"] for r in rows} == {a["id"], b["id"]}
    srcs = api.get(f"/files/{fid}/sources", params={"target_id": tid, "paging": "false", "include_empty_content": "true"}).json()
    assert [x["content"] for x in srcs] == ["原文一", "原文二"], "source.content 不动（原文一份，多语言共享）"

    # 另一目标语言 → 空（按语言独立）
    added = api.post(f"/projects/{pid}/targets", json={"language": "en"})
    assert added.status_code == 200, added.text
    en = added.json()["target"]
    assert get_fonts(api, pid, en["id"]).json() == {"items": []}


# ===========================================================================
# 3. 默认值 / upsert / 全默认空 choice 删行 / items 空
# ===========================================================================
def test_put_defaults_upsert_and_empty_choice_delete(api: Api, app):
    project = new_project(api, name="字体 upsert")
    pid = project["id"]
    fid = upload_file(api, pid)["id"]
    s1 = create_source(api, fid, content="原文一")
    s2 = create_source(api, fid, content="原文二")
    tid = targets_of(api, pid)["zh-CN"]["id"]

    # items 为空 → 无操作
    assert put_fonts(api, pid, tid, []).json() == {"message": "保存成功", "saved": 0, "deleted": 0}
    assert font_rows(app, pid) == []

    # 只有 source_id（其余缺省 = 全默认空 choice）→ 不落行、deleted 0
    r0 = put_fonts(api, pid, tid, [{"source_id": s1["id"]}])
    assert r0.status_code == 200 and r0.json() == {"message": "保存成功", "saved": 0, "deleted": 0}
    assert get_fonts(api, pid, tid).json() == {"items": []}
    assert font_rows(app, pid) == []

    # 全默认显式值（含空白原文 / "" 可空串 / weight "" → R）→ 同样视为空 choice，不落行
    blank = {
        "source_id": s1["id"],
        "original_text": "   ",
        "original_family_key": "",
        "original_dsig": "",
        "original_auto": False,
        "weight": "",
        "replacement_family_key": "",
        "replacement_dsig": "",
        "replacement_weight": "",
        "replacement_manual": False,
    }
    assert put_fonts(api, pid, tid, [blank]).json() == {"message": "保存成功", "saved": 0, "deleted": 0}
    assert font_rows(app, pid) == []

    # 仅 original_text 非空（weight 缺省 → "R"）→ 保存；默认字段补齐
    r1 = put_fonts(api, pid, tid, [{"source_id": s1["id"], "original_text": "原文一"}])
    assert r1.json() == {"message": "保存成功", "saved": 1, "deleted": 0}
    items = get_fonts(api, pid, tid).json()["items"]
    assert len(items) == 1
    it = items[0]
    assert it["original_text"] == "原文一" and it["weight"] == "R"
    assert it["original_family_key"] is None and it["original_dsig"] is None
    assert it["original_auto"] is False and it["replacement_manual"] is False
    assert it["replacement_family_key"] is None and it["replacement_dsig"] is None and it["replacement_weight"] is None
    first_id = it["id"]

    # upsert（同 source+target）→ 仍 1 行、id 稳定、内容更新、saved=1 deleted=0
    r2 = put_fonts(api, pid, tid, [full_item(s1["id"], original_text="新原文", weight="M", replacement_manual=True)])
    assert r2.json() == {"message": "保存成功", "saved": 1, "deleted": 0}
    items2 = get_fonts(api, pid, tid).json()["items"]
    assert len(items2) == 1 and items2[0]["id"] == first_id, "upsert 保留原 tlfid"
    assert items2[0]["original_text"] == "新原文" and items2[0]["weight"] == "M"
    assert items2[0]["original_family_key"] == "fam_original" and items2[0]["replacement_manual"] is True
    assert len(font_rows(app, pid)) == 1

    # 全默认空 choice（只给 source_id）→ 删行（deleted=1）；GET 空
    r3 = put_fonts(api, pid, tid, [{"source_id": s1["id"]}])
    assert r3.json() == {"message": "保存成功", "saved": 0, "deleted": 1}
    assert get_fonts(api, pid, tid).json() == {"items": []}
    assert font_rows(app, pid) == []
    # 已不存在再发空 choice → 无操作 deleted=0
    assert put_fonts(api, pid, tid, [{"source_id": s1["id"]}]).json() == {"message": "保存成功", "saved": 0, "deleted": 0}

    # 每个“非全默认”的单字段都算已选（不应被删）：original_auto / replacement_manual / weight != R / replacement_weight
    for idx, patch in enumerate(
        (
            {"original_auto": True},
            {"replacement_manual": True},
            {"weight": "B"},
            {"replacement_weight": "L"},
            {"replacement_family_key": "rk"},
            {"original_dsig": "os"},
        )
    ):
        sid = s2["id"] if idx == 0 else s1["id"]
        rr = put_fonts(api, pid, tid, [{"source_id": sid, **patch}])
        assert rr.json()["saved"] == 1, (patch, rr.text)
        got = [x for x in get_fonts(api, pid, tid).json()["items"] if x["source_id"] == sid]
        assert len(got) == 1, patch
        assert got[0]["weight"] == (patch.get("weight") if "weight" in patch else "R")
    assert len(font_rows(app, pid)) == 2

    # 批量混合：一条更新 + 一条清空（全默认）+ 一条新增
    s3 = create_source(api, fid, content="原文三")
    r4 = put_fonts(
        api,
        pid,
        tid,
        [
            full_item(s1["id"], weight="R", original_text="原文一"),
            {"source_id": s2["id"]},  # 清空
            {"source_id": s3["id"], "original_text": "原文三", "weight": "L"},
        ],
    )
    assert r4.json() == {"message": "保存成功", "saved": 2, "deleted": 1}
    got_ids = {x["source_id"] for x in get_fonts(api, pid, tid).json()["items"]}
    assert got_ids == {s1["id"], s3["id"]}


# ===========================================================================
# 4. 按语言隔离：同 source 两个 target 各一份；原文只有一份（共享）；译文独立
# ===========================================================================
def test_language_isolation_same_source_two_targets(api: Api, app):
    project = new_project(api, name="字体按语言隔离")
    pid = project["id"]
    fid = upload_file(api, pid)["id"]
    src = create_source(api, fid, content="原文一")
    sid = src["id"]
    t1 = targets_of(api, pid)["zh-CN"]
    added = api.post(f"/projects/{pid}/targets", json={"language": "zh-TW"})
    assert added.status_code == 200
    t2 = added.json()["target"]

    # 同 source：zh-CN 选 A，zh-TW 选 B（字段完全不同）
    assert put_fonts(api, pid, t1["id"], [full_item(sid, original_text="原文一", original_family_key="k_zh", weight="B")]).json() == {"message": "保存成功", "saved": 1, "deleted": 0}
    assert put_fonts(api, pid, t2["id"], [full_item(sid, original_text="原文一", original_family_key="k_tw", weight="M", replacement_family_key="r_tw")]).json() == {"message": "保存成功", "saved": 1, "deleted": 0}

    i1 = get_fonts(api, pid, t1["id"]).json()["items"]
    i2 = get_fonts(api, pid, t2["id"]).json()["items"]
    assert len(i1) == 1 and len(i2) == 1
    a, b = i1[0], i2[0]
    assert a["source_id"] == b["source_id"] == sid
    assert a["target_id"] == t1["id"] and b["target_id"] == t2["id"]
    assert a["id"] != b["id"], "不同语言 → 不同字体记录"
    assert a["original_family_key"] == "k_zh" and a["weight"] == "B" and a["replacement_family_key"] == "fam_replacement"
    assert b["original_family_key"] == "k_tw" and b["weight"] == "M" and b["replacement_family_key"] == "r_tw"
    assert len(font_rows(app, pid)) == 2

    # 原文一份多语言共享：source 仍只有 1 行、content 不变；两语言译文独立（不影响字体）
    assert api.get(f"/files/{fid}/sources", params={"target_id": t1["id"], "paging": "false", "include_empty_content": "true"}).json()[0]["content"] == "原文一"
    assert app.state.db.query_one("SELECT COUNT(*) AS c FROM source WHERE fid = ?", (fid,))["c"] == 1
    tr1 = api.post(f"/sources/{sid}/translations", json={"content": "你好", "target_id": t1["id"]})
    tr2 = api.post(f"/sources/{sid}/translations", json={"content": "妳好", "target_id": t2["id"]})
    assert tr1.status_code == 200 and tr2.status_code == 200
    assert api.get(f"/files/{fid}/sources", params={"target_id": t1["id"], "paging": "false"}).json()[0]["my_translation"]["content"] == "你好"
    assert api.get(f"/files/{fid}/sources", params={"target_id": t2["id"], "paging": "false"}).json()[0]["my_translation"]["content"] == "妳好"
    # 改 zh-CN 字体不影响 zh-TW；反之亦然
    assert put_fonts(api, pid, t1["id"], [{"source_id": sid, "original_text": "原文一", "original_family_key": "k_zh_2", "weight": "H"}]).json()["saved"] == 1
    assert get_fonts(api, pid, t2["id"]).json()["items"][0]["original_family_key"] == "k_tw"
    assert get_fonts(api, pid, t1["id"]).json()["items"][0]["original_family_key"] == "k_zh_2"
    assert len(font_rows(app, pid)) == 2


# ===========================================================================
# 5. 删 target（该语言）→ 只删该语言字体行；其它语言字体/译文/原文保留
# ===========================================================================
def test_delete_target_cascades_only_that_language(api: Api, app):
    project = new_project(api, name="删语言级联")
    pid = project["id"]
    fid = upload_file(api, pid)["id"]
    s1 = create_source(api, fid, content="原文一")
    s2 = create_source(api, fid, content="原文二")
    zh = targets_of(api, pid)["zh-CN"]
    en = api.post(f"/projects/{pid}/targets", json={"language": "en"}).json()["target"]
    # 两语言都有：译文 + 字体选择
    for s in (s1, s2):
        assert api.post(f"/sources/{s['id']}/translations", json={"content": "中文-" + s["content"], "target_id": zh["id"]}).status_code == 200
        assert api.post(f"/sources/{s['id']}/translations", json={"content": "EN-" + s["content"], "target_id": en["id"]}).status_code == 200
    assert put_fonts(api, pid, zh["id"], [full_item(s1["id"], original_family_key="zh1", weight="B"), full_item(s2["id"], original_family_key="zh2", weight="M")]).json()["saved"] == 2
    assert put_fonts(api, pid, en["id"], [full_item(s1["id"], original_family_key="en1", weight="L"), full_item(s2["id"], original_family_key="en2", weight="H")]).json()["saved"] == 2
    zh_before = get_fonts(api, pid, zh["id"]).json()["items"]
    en_before = get_fonts(api, pid, en["id"]).json()["items"]
    assert len(font_rows(app, pid)) == 4

    removed = api.delete(f"/targets/{en['id']}")
    assert removed.status_code == 200, removed.text
    rb = removed.json()
    assert rb["removed_language"] == "en" and rb["removed_target_id"] == en["id"]
    assert rb["deleted_typeset_fonts"] == 2, rb
    assert rb["deleted_translations"] == 2, rb
    assert rb["target_languages"] == ["zh-CN"]

    # 字体：en 行 0、zh 行 2（同 id，内容不变）
    rows = font_rows(app, pid)
    assert len(rows) == 2 and all(r["target_language"] == "zh-CN" for r in rows)
    assert get_fonts(api, pid, zh["id"]).json()["items"] == zh_before
    # en target 已不存在 → GET → 4xx（TARGET_LANGUAGE_NOT_CONFIGURED）；DB 也无 en 行
    gone = get_fonts(api, pid, en["id"])
    assert gone.status_code == 422 and gone.json()["code"] == "TARGET_LANGUAGE_NOT_CONFIGURED"
    assert app.state.db.query_one("SELECT COUNT(*) AS c FROM typeset_font WHERE target_language = 'en'")["c"] == 0
    # 译文：en 0、zh 2；原文 2 条保持（多语言共享）
    assert app.state.db.query_one("SELECT COUNT(*) AS c FROM translation WHERE target_language = 'en'")["c"] == 0
    assert app.state.db.query_one("SELECT COUNT(*) AS c FROM translation WHERE target_language = 'zh-CN'")["c"] == 2
    assert app.state.db.query_one("SELECT COUNT(*) AS c FROM source WHERE fid = ?", (fid,))["c"] == 2
    assert [x["content"] for x in api.get(f"/files/{fid}/sources", params={"target_id": zh["id"], "paging": "false"}).json()] == ["原文一", "原文二"]

    # 删一个没有字体行的语言 → deleted_typeset_fonts 0
    pt2 = new_project(api, name="无字体行删语言")
    p2 = pt2["id"]
    api.post(f"/projects/{p2}/targets", json={"language": "en"})
    t2 = targets_of(api, p2)
    removed2 = api.delete(f"/targets/{t2['en']['id']}")
    assert removed2.status_code == 200 and removed2.json()["deleted_typeset_fonts"] == 0


# ===========================================================================
# 6. 删 source → 该 source 所有语言字体行 0；其它 source 的行保留
# ===========================================================================
def test_delete_source_cascades_all_languages(api: Api, app):
    project = new_project(api, name="删框级联")
    pid = project["id"]
    fid = upload_file(api, pid)["id"]
    s1 = create_source(api, fid, content="原文一")
    s2 = create_source(api, fid, content="原文二")
    zh = targets_of(api, pid)["zh-CN"]
    en = api.post(f"/projects/{pid}/targets", json={"language": "en"}).json()["target"]
    for tid in (zh["id"], en["id"]):
        assert put_fonts(api, pid, tid, [full_item(s1["id"], original_family_key="a"), full_item(s2["id"], original_family_key="b")]).json()["saved"] == 2
    assert len(font_rows(app, pid)) == 4

    removed = api.delete(f"/sources/{s1['id']}")
    assert removed.status_code == 200, removed.text
    assert removed.json()["id"] == s1["id"]
    rows = font_rows(app, pid)
    assert len(rows) == 2 and all(r["slid"] == s2["id"] for r in rows)
    for tid in (zh["id"], en["id"]):
        items = get_fonts(api, pid, tid).json()["items"]
        assert [x["source_id"] for x in items] == [s2["id"]]
    assert app.state.db.query_one("SELECT COUNT(*) AS c FROM typeset_font WHERE slid = ?", (s1["id"],))["c"] == 0


# ===========================================================================
# 7. 删 file / 删 project / 原生 source 删除（FK CASCADE）都清理字体行
# ===========================================================================
def test_delete_file_project_and_fk_cascade(api: Api, app):
    p1 = new_project(api, name="删页删项目")
    pid = p1["id"]
    f1 = upload_file(api, pid, "a.png")["id"]
    f2 = upload_file(api, pid, "b.png")["id"]
    a1 = create_source(api, f1, content="A1")
    a2 = create_source(api, f1, content="A2")
    b1 = create_source(api, f2, content="B1")
    zh = targets_of(api, pid)["zh-CN"]
    en = api.post(f"/projects/{pid}/targets", json={"language": "en"}).json()["target"]
    for tid in (zh["id"], en["id"]):
        assert put_fonts(api, pid, tid, [full_item(a1["id"]), full_item(a2["id"]), full_item(b1["id"])]).json()["saved"] == 3
    assert len(font_rows(app, pid)) == 6

    # 删 file → 该页 sources 的字体行清；其它页保留
    assert api.delete(f"/files/{f1}").status_code == 200
    rows = font_rows(app, pid)
    assert len(rows) == 2 and all(r["slid"] == b1["id"] for r in rows)
    assert [x["source_id"] for x in get_fonts(api, pid, zh["id"]).json()["items"]] == [b1["id"]]
    assert [x["source_id"] for x in get_fonts(api, pid, en["id"]).json()["items"]] == [b1["id"]]

    # 再建一个项目（对照：删 p1 不应影响 p2 的字体行）
    p2 = new_project(api, name="对照项目")
    p2id = p2["id"]
    p2f = upload_file(api, p2id)["id"]
    p2s = create_source(api, p2f, content="P2")
    p2zh = targets_of(api, p2id)["zh-CN"]
    assert put_fonts(api, p2id, p2zh["id"], [full_item(p2s["id"], original_family_key="p2")]).json()["saved"] == 1

    # 项目物理删除走 /workspace/projects/{pid}（workspace 路由；v1compat 的 /projects/{pid} 无 DELETE）
    assert api.delete(f"/workspace/projects/{pid}").status_code == 200
    assert fn_count(app, pid) == 0
    assert len(font_rows(app, p2id)) == 1, "其它项目字体行不受影响"

    # FK CASCADE：绕过显式 delete 路径（如框选/自动化批量删 source 的 `DELETE FROM source`）→ 字体行也随删
    s_fk = create_source(api, p2f, content="FK")
    assert put_fonts(api, p2id, p2zh["id"], [full_item(s_fk["id"], original_family_key="fk")]).json()["saved"] == 1
    assert len(font_rows(app, p2id)) == 2
    with app.state.db.transaction() as conn:
        conn.execute("DELETE FROM source WHERE slid = ?", (s_fk["id"],))
    assert [r["slid"] for r in font_rows(app, p2id)] == [p2s["id"]], "source 删除 → FK ON DELETE CASCADE 清字体行"
    assert {x["source_id"] for x in get_fonts(api, p2id, p2zh["id"]).json()["items"]} == {p2s["id"]}


def fn_count(app, pid: str) -> int:
    return int(app.state.db.query_one("SELECT COUNT(*) AS c FROM typeset_font WHERE pid = ?", (pid,))["c"])


# ===========================================================================
# 8. 校验 / 错误：target、source 归属、原子性、兼容忽略未知字段
# ===========================================================================
def test_validation_and_errors(api: Api, app):
    project = new_project(api, name="字体校验")
    pid = project["id"]
    other = new_project(api, name="别的项目")
    pid2 = other["id"]
    fid = upload_file(api, pid)["id"]
    fid2 = upload_file(api, pid2)["id"]
    s1 = create_source(api, fid, content="原文一")
    foreign_src = create_source(api, fid2, content="别项目原文")
    zh = targets_of(api, pid)["zh-CN"]
    other_zh = targets_of(api, pid2)["zh-CN"]

    # GET：缺 target_id → 422 TARGET_REQUIRED；未知 / 别的项目的 target → 422 TARGET_LANGUAGE_NOT_CONFIGURED
    r = api.get(f"/projects/{pid}/typeset-fonts")
    assert r.status_code == 422 and r.json()["code"] == "TARGET_REQUIRED"
    r = get_fonts(api, pid, "t_" + "0" * 26)
    assert r.status_code == 422 and r.json()["code"] == "TARGET_LANGUAGE_NOT_CONFIGURED"
    r = get_fonts(api, pid, other_zh["id"])
    assert r.status_code == 422 and r.json()["code"] == "TARGET_LANGUAGE_NOT_CONFIGURED"
    # 未知项目 → 404；非法 pid → 400 LOCAL_ID_INVALID
    assert get_fonts(api, "p_" + "0" * 26, zh["id"]).status_code == 404
    assert api.get("/projects/not-a-pid/typeset-fonts", params={"target_id": zh["id"]}).status_code == 400

    # PUT：缺 target_id → FastAPI 422；未知 target → 422 code；别的项目 target → 422
    r = api.put(f"/projects/{pid}/typeset-fonts", json={"items": [full_item(s1["id"])]})
    assert r.status_code == 422
    r = put_fonts(api, pid, "t_" + "0" * 26, [full_item(s1["id"])])
    assert r.status_code == 422 and r.json()["code"] == "TARGET_LANGUAGE_NOT_CONFIGURED"
    r = put_fonts(api, pid, other_zh["id"], [full_item(s1["id"])])
    assert r.status_code == 422 and r.json()["code"] == "TARGET_LANGUAGE_NOT_CONFIGURED"
    assert font_rows(app, pid) == []

    # source 不存在（格式合法）→ 404 SOURCE_NOT_FOUND；source 是别项目的 → 422；source 格式非法 → 400
    r = put_fonts(api, pid, zh["id"], [full_item("s_" + "0" * 26)])
    assert r.status_code == 404 and r.json()["code"] == "SOURCE_NOT_FOUND"
    r = put_fonts(api, pid, zh["id"], [full_item(foreign_src["id"])])
    assert r.status_code == 422 and r.json()["code"] == "TYPESET_FONT_SOURCE_NOT_IN_PROJECT"
    r = put_fonts(api, pid, zh["id"], [full_item("not-a-source")])
    assert r.status_code == 400 and r.json()["code"] == "LOCAL_ID_INVALID"
    r = put_fonts(api, pid, zh["id"], [{"source_id": ""}])
    assert r.status_code == 422
    r = put_fonts(api, pid, zh["id"], [{"source_id": s1["id"], "original_auto": "maybe"}])
    assert r.status_code == 422
    assert font_rows(app, pid) == [], "非法请求不应写入"

    # 原子性：items = [合法 s1, 非法（别项目）] → 422，整单不写（合法那条也不能落库）
    r = put_fonts(api, pid, zh["id"], [full_item(s1["id"], original_text="合法"), full_item(foreign_src["id"])])
    assert r.status_code == 422 and r.json()["code"] == "TYPESET_FONT_SOURCE_NOT_IN_PROJECT"
    assert font_rows(app, pid) == [], "校验先于写入 → 不半写"
    assert get_fonts(api, pid, zh["id"]).json() == {"items": []}

    # 未知字段忽略（前端可能带 id/target_id 等）；source_id 前后空白容忍
    r = put_fonts(
        api,
        pid,
        zh["id"],
        [{**full_item(s1["id"], original_text="带未知字段"), "id": "whatever", "target_id": "x", "extra": 1}],
    )
    assert r.status_code == 200 and r.json()["saved"] == 1
    it = get_fonts(api, pid, zh["id"]).json()["items"][0]
    assert set(it) == ITEM_KEYS and it["source_id"] == s1["id"]
    assert it["id"].startswith("tf_") and it["id"] != "whatever"

    # 别项目用我们项目的 source → 422；target 合法（它自己的）→ source 校验失败，不写
    r = put_fonts(api, pid2, other_zh["id"], [full_item(s1["id"])])
    assert r.status_code == 422 and r.json()["code"] == "TYPESET_FONT_SOURCE_NOT_IN_PROJECT"
    assert font_rows(app, pid2) == []


# ===========================================================================
# 9. 持久化：重启 / 重连 DB 后仍在；再 PUT 复用原 id（不重复行）
# ===========================================================================
def test_persist_across_restart(tmp_path: Path):
    ws = tmp_path / "persist-ws"
    app1 = create_app(data_dir=ws)
    api1 = Api(app1)
    try:
        pid = new_project(api1, name="字体持久")["id"]
        fid = upload_file(api1, pid)["id"]
        s1 = create_source(api1, fid, content="原文一")
        zh = targets_of(api1, pid)["zh-CN"]
        assert put_fonts(api1, pid, zh["id"], [full_item(s1["id"], original_text="原文一", original_family_key="persist_fam", weight="B")]).json()["saved"] == 1
        before = get_fonts(api1, pid, zh["id"]).json()
    finally:
        close_app(app1)

    app2 = create_app(data_dir=ws)
    api2 = Api(app2)
    try:
        after = get_fonts(api2, pid, zh["id"]).json()
        assert after == before, "重启后字体行仍在（含 id / 9 字段 / target_id）"
        assert app2.state.db.schema_version == 3
        # 重启后再 PUT 同一 source → upsert，不新增行 / 不改 id
        r = put_fonts(api2, pid, zh["id"], [full_item(s1["id"], original_family_key="persist_fam2", weight="H")])
        assert r.json() == {"message": "保存成功", "saved": 1, "deleted": 0}
        got = get_fonts(api2, pid, zh["id"]).json()["items"]
        assert len(got) == 1 and got[0]["id"] == before["items"][0]["id"]
        assert got[0]["original_family_key"] == "persist_fam2" and got[0]["weight"] == "H"
        # 清空 → 删行；重启后仍空
        assert put_fonts(api2, pid, zh["id"], [{"source_id": s1["id"]}]).json()["deleted"] == 1
        assert get_fonts(api2, pid, zh["id"]).json() == {"items": []}
    finally:
        close_app(app2)

    app3 = create_app(data_dir=ws)
    try:
        assert get_fonts(Api(app3), pid, zh["id"]).json() == {"items": []}
        assert font_rows(app3, pid) == []
    finally:
        close_app(app3)


# ===========================================================================
# 10. 字体与译文独立：删译文不清字体；导出/“只删文件”语义不删字体；本地无完结接口
# ===========================================================================
def test_delete_translation_keeps_font_and_export_keeps_data(api: Api, app):
    project = new_project(api, name="字体独立于译文")
    pid = project["id"]
    fid = upload_file(api, pid)["id"]
    s1 = create_source(api, fid, content="原文一")
    zh = targets_of(api, pid)["zh-CN"]
    tr = api.post(f"/sources/{s1['id']}/translations", json={"content": "译文一", "target_id": zh["id"]}).json()
    tlid = tr["id"]
    assert put_fonts(api, pid, zh["id"], [full_item(s1["id"], original_family_key="keep_font", weight="M")]).json()["saved"] == 1
    font_before = get_fonts(api, pid, zh["id"]).json()

    # 删单条译文（清空译文）→ 字体选择保留、原文保留
    assert api.delete(f"/translations/{tlid}").status_code == 200
    assert api.get(f"/files/{fid}/sources", params={"target_id": zh["id"], "paging": "false"}).json()[0].get("my_translation") is None
    assert get_fonts(api, pid, zh["id"]).json() == font_before, "删译文不清字体行"
    assert app.state.db.query_one("SELECT COUNT(*) AS c FROM source WHERE slid = ?", (s1["id"],))["c"] == 1

    # 本地导出（只写 output/exports/，不删数据）→ 字体行保留
    outs = api.post(f"/projects/{pid}/outputs", json={"type": 0})
    assert outs.status_code == 200, outs.text
    assert api.post(f"/projects/{pid}/outputs", json={"type": 1}).status_code == 200
    assert get_fonts(api, pid, zh["id"]).json() == font_before
    assert len(font_rows(app, pid)) == 1

    # 本地没有「完结项目」流程：status=1 过滤恒空；没有完结接口 → 无“只删文件保留数据”的额外路径
    assert api.get("/user/projects", params={"status": 1}).json() == []
    # 删除项目（物理删除，唯一本地删除树）→ 字体行随删
    assert api.delete(f"/workspace/projects/{pid}").status_code == 200
    assert font_rows(app, pid) == []
