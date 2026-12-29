"""task-164 · 客户端本地字库管理（font_identity / font_scheme / 字体目录）测试。

覆盖：add-only schema/旧库迁移；字体单条/批量/幂等/加字重/更新/删除/分组分页/过滤/recorded；
方案 CRUD/唯一默认/复制/删除保护/统一策略 resolve（unify / kana / weight_aggregate / 未命中 /
**out_fonts 不参与求值**）；项目集字体勾选与方案回落；字体目录 GET/PUT/恢复默认/自动建目录/非法；
重启持久化。复用 test_v1compat 的 Api/api/app 夹具（本地 ASGI，零网络）。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_v1compat import (  # noqa: E402
    Api,
    api,
    app,
    new_project,
    upload_file,
)
from moeflow_client.app import create_app  # noqa: E402
from moeflow_client.db import SCHEMA_VERSION  # noqa: E402
from moeflow_client.ids import is_local_id, new_id  # noqa: E402

TEAM = "local-team"
PS = "local-project-set"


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


def fonts(api: Api, **params):
    return api.get("/teams/local-team/fonts", params=params)


def add_font(api: Api, family: str, *, kind: int = 1, target_language: str = "", **extra) -> dict:
    payload = {"family": family, "kind": kind, **extra}
    if target_language:
        payload["target_language"] = target_language
    res = api.post("/teams/local-team/fonts", json=payload)
    assert res.status_code == 200, res.text
    return res.json()["font"]


def batch_fonts(api: Api, items: list[dict], *, kind: int | None = None, target_language: str | None = None) -> dict:
    body: dict = {"fonts": items}
    if kind is not None:
        body["kind"] = kind
    if target_language is not None:
        body["target_language"] = target_language
    res = api.post("/teams/local-team/fonts", json=body)
    assert res.status_code == 200, res.text
    return res.json()


def create_scheme(api: Api, name: str, strategy: dict | None = None, **extra):
    body = {"name": name, **extra}
    if strategy is not None:
        body["strategy"] = strategy
    return api.post("/teams/local-team/font-schemes", json=body)


# ===========================================================================
# 1. schema：新表 add-only（旧库打开自动建表；user_version 仍 3；数据保留）
# ===========================================================================
def test_local_font_schema_additive_and_ids(tmp_path: Path):
    assert SCHEMA_VERSION == 3, "add-only 不改 SCHEMA_VERSION"
    ws = tmp_path / "font-schema-ws"
    app1 = create_app(data_dir=ws)
    try:
        db = app1.state.db
        assert db.schema_version == 3
        tables = {r["name"] for r in db.query_all("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"font_identity", "font_scheme"} <= tables
        cols = {str(r["name"]) for r in db.query_all("PRAGMA table_info(font_identity)")}
        assert {
            "fiid", "team_id", "kind", "target_language", "dsig", "fsig", "ffp", "gguard",
            "family", "family_ja", "family_zh", "family_key", "aliases_json", "ps_names_json",
            "ps_keys_json", "vendor_key", "product", "taxonomy", "kana_class", "script_scope",
            "weights_json", "weight_key", "weight_min", "weight_max", "italic", "style",
            "versions_json", "license_note", "source", "source_note", "status", "created_at", "updated_at",
        } <= cols
        scols = {str(r["name"]) for r in db.query_all("PRAGMA table_info(font_scheme)")}
        assert {
            "fschid", "team_id", "name", "slug", "description", "target_language", "status", "is_default",
            "default_strategy", "strategy_json", "rules_json", "scope_json", "origin_json", "stats_json",
            "version", "created_at", "updated_at",
        } <= scols
        # 唯一键：font_identity (team, kind, family_key, weight_key, italic)
        uniques = [dict(r) for r in db.query_all("PRAGMA index_list(font_identity)") if int(r["unique"]) == 1]
        assert uniques, "font_identity 需要唯一索引"
        uidxs = {tuple(r["name"] for r in db.query_all(f'PRAGMA index_info("{u["name"]}")')) for u in uniques}
        assert ("team_id", "kind", "family_key", "weight_key", "italic") in uidxs, uidxs
        # 默认唯一（部分唯一索引）
        sd = db.query_all("PRAGMA index_list(font_scheme)")
        assert any(int(r["unique"]) == 1 for r in sd), "font_scheme 需要 is_default 唯一索引"
        # ids 前缀
        assert is_local_id(new_id("fi"), "fi") and is_local_id(new_id("fs"), "fs")
        # 造数据：字体 + 方案 + 项目
        api1 = Api(app1)
        pid = new_project(api1, name="迁移保数据")["id"]
        add_font(api1, "Old Font", weights=["R"])
        assert create_scheme(api1, "旧方案").status_code == 200
    finally:
        close_app(app1)

    # 原生 sqlite 模拟旧库：DROP 两张新表；user_version 仍 3
    import sqlite3

    conn = sqlite3.connect(ws / "app.db")
    try:
        conn.execute("DROP TABLE font_identity")
        conn.execute("DROP TABLE font_scheme")
        conn.commit()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM project WHERE pid=?", (pid,)).fetchone()[0] == 1
    finally:
        conn.close()

    app2 = create_app(data_dir=ws)
    try:
        db2 = app2.state.db
        assert db2.schema_version == 3
        tables2 = {r["name"] for r in db2.query_all("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"font_identity", "font_scheme"} <= tables2, "旧库打开自动补表"
        assert db2.query_one("SELECT COUNT(*) AS c FROM project WHERE pid=?", (pid,))["c"] == 1, "旧数据保留"
    finally:
        close_app(app2)


# ===========================================================================
# 2. 单条录入 / 幂等 / 批量（单条失败不拖垮）/ 加字重 clone
# ===========================================================================
def test_font_record_single_batch_idempotent_clone(api: Api, app):
    # 单条：name_records 的 nameID 16 优先 → family_key
    records = [
        {"name_id": 1, "platform_id": 3, "language_id": 0x0411, "value": "フォーク ProN R"},
        {"name_id": 16, "platform_id": 3, "language_id": 0x0409, "value": "A P-OTF Folk ProN"},
        {"name_id": 6, "platform_id": 3, "language_id": 0x0409, "value": "FolkProN-Regular"},
    ]
    r = api.post(
        "/teams/local-team/fonts",
        json={
            "family": "Folk ProN", "kind": 1, "weights": ["R"], "taxonomy": 1,
            "name_records": records, "aliases": ["folk", "folk"], "ps_names": ["FolkProN-Regular"],
            "style": "regular", "source": 2, "source_note": "手录",
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["message"] == "录入成功" and body["created"] is True
    f = body["font"]
    assert f["id"].startswith("fi_") and is_local_id(f["id"], "fi")
    assert f["scope"] == "team" and f["team"] == "local-team" and f["project_set"] is None
    assert f["kind"] == 1 and f["kind_name"] == "original"
    assert f["target_language"] == "" and f["target_language_label"] == ""
    assert f["family"] == "Folk ProN" and f["family_key"] == "ap-otffolkpron"  # n16 Win/0x0409 优先（忽略客户端传值）
    assert f["aliases"] == ["folk"] and "FolkProN-Regular" in f["ps_names"]
    assert f["ps_keys"], "ps_keys 由 ps_names/nameID6 生成"
    assert f["weights"] == ["R"] and f["weight_key"] == "R" and f["weight_min"] == 2 and f["weight_max"] == 2
    assert f["taxonomy"] == 1 and f["source"] == 2 and f["status"] == 1 and f["source_note"] == "手录"
    assert isinstance(f["create_time"], str) and f["create_time"]

    # 幂等：同名同字重同斜体重复导入 → updated，同 id，更新元信息
    r2 = api.post(
        "/teams/local-team/fonts",
        json={"family": "Folk ProN", "kind": 1, "weights": ["R"], "aliases": ["new-alias"], "family_zh": "民俗体",
              "name_records": records},
    )
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["created"] is False and b2["message"] == "字体已录入（已更新信息）"
    f2 = b2["font"]
    assert f2["id"] == f["id"] and f2["aliases"] == ["new-alias"] and f2["family_zh"] == "民俗体"
    assert f2["family_key"] == f["family_key"]
    assert fonts(api).headers["x-pagination-count"] == "1", "重复导入不新增条目"

    # 备选替换字体：kind=2 必须 target_language
    bad = api.post("/teams/local-team/fonts", json={"family": "角明", "kind": 2})
    assert bad.status_code == 422 and bad.json()["code"] == "FONT_INVALID"
    rep = api.post("/teams/local-team/fonts", json={"family": "角明", "kind": "replacement", "target_language": "zh-cn", "weights": ["R", "B"]})
    assert rep.status_code == 200, rep.text
    rf = rep.json()["font"]
    assert rf["kind"] == 2 and rf["kind_name"] == "replacement"
    assert rf["target_language"] == "zh-CN" and rf["target_language_label"] == "简中"
    assert rf["weights"] == ["R", "B"] and rf["weight_key"] == "R" and rf["weight_max"] == 4
    # 原文字体忽略 target_language
    orig2 = add_font(api, "源二", target_language="zh-CN", weights=["R"])
    assert orig2["target_language"] == ""
    # 非法 kind / 空 family / 非法 target_language / 非法 taxonomy
    assert api.post("/teams/local-team/fonts", json={"family": "X", "kind": 3}).status_code == 422
    assert api.post("/teams/local-team/fonts", json={"family": "   "}).status_code == 422
    assert api.post("/teams/local-team/fonts", json={"family": "X", "kind": 2, "target_language": "fr"}).status_code == 422
    assert api.post("/teams/local-team/fonts", json={"family": "X", "taxonomy": 99}).status_code == 422

    # 批量：1 updated + 2 created + 1 failed（单条失败不拖垮）
    batch = batch_fonts(
        api,
        [
            {"family": "Folk ProN", "weights": ["R"], "name_records": records},   # updated（name_records → 同 family_key）
            {"family": "Folk ProN", "weights": ["B"], "name_records": records},   # created（同家族另一字重）
            {"family": "角明", "kind": 2, "weights": ["B"]},            # created（顶层 kind=1 被 item 覆盖，需语言 → 失败）
            {"family": "批量新字", "weights": "M"},                      # created? weights 字符串 → 归一化为 ["M"]
        ],
        kind=1,
    )
    # 第 3 条 item kind=2 无 target_language → 失败；其余 3 条成功（1 updated + 2 created）
    assert batch["created"] == 2 and batch["updated"] == 1, batch
    assert len(batch["failed"]) == 1 and batch["failed"][0]["index"] == 2
    assert "目标语言" in batch["failed"][0]["error"]
    assert len(batch["fonts"]) == 3
    assert {x["family"] for x in batch["fonts"]} == {"Folk ProN", "批量新字"}

    # 加字重 clone：沿用源 family_key/名字/分类/目标语言/斜体，只换字重
    folk_r = next(x for x in batch["fonts"] if x["family"] == "Folk ProN" and x["weight_key"] == "R")
    clone = api.post("/teams/local-team/fonts", json={"clone_from": folk_r["id"], "weights": ["H"]})
    assert clone.status_code == 200, clone.text
    cb = clone.json()
    assert cb["created"] is True and cb["message"] == "已添加字重"
    cf = cb["font"]
    assert cf["family_key"] == folk_r["family_key"] and cf["family"] == folk_r["family"]
    assert cf["weight_key"] == "H" and cf["weights"] == ["H"] and cf["weight_min"] == 5 and cf["weight_max"] == 5
    assert cf["aliases"] == folk_r["aliases"] and cf["taxonomy"] == folk_r["taxonomy"]
    assert cf["id"] != folk_r["id"]
    # 同字重再 clone → 幂等（created=false）
    again = api.post("/teams/local-team/fonts", json={"clone_from": folk_r["id"], "weights": ["H"]})
    assert again.status_code == 200 and again.json()["created"] is False
    assert again.json()["font"]["id"] == cf["id"]
    # clone 非法：多档 / 空 / 源不存在
    assert api.post("/teams/local-team/fonts", json={"clone_from": folk_r["id"], "weights": ["B", "H"]}).status_code == 422
    assert api.post("/teams/local-team/fonts", json={"clone_from": folk_r["id"], "weights": ["nope"]}).status_code == 422
    assert api.post("/teams/local-team/fonts", json={"clone_from": "fi_" + "0" * 26, "weights": ["B"]}).status_code == 404
    # 原文字体默认斜体 / 同名字体不同斜体 → 不同条目
    it_res = api.post(
        "/teams/local-team/fonts",
        json={"family": "Folk ProN", "weights": ["R"], "italic": True, "name_records": records},
    )
    assert it_res.status_code == 200, it_res.text
    italic_font = it_res.json()["font"]
    assert italic_font["italic"] is True and italic_font["id"] != folk_r["id"]
    assert italic_font["family_key"] == folk_r["family_key"]


# ===========================================================================
# 3. 列表：过滤 / group=family / 分页 + X-Pagination-Count / 排序 / 版本
# ===========================================================================
def test_font_list_filters_grouping_pagination(api: Api, app):
    # 原文字体家族 Folk: R/B/M/H；角明: M/B；另有一个 deprecated（status=2）
    batch = batch_fonts(
        api,
        [
            {"family": "Folk ProN", "weights": ["R"], "aliases": ["folk-alias"], "ps_names": ["FolkPS-Regular"], "taxonomy": 1},
            {"family": "Folk ProN", "weights": ["B"], "taxonomy": 1},
            {"family": "Folk ProN", "weights": ["M"], "taxonomy": 1},
            {"family": "Folk ProN", "weights": ["H"], "taxonomy": 1},
            {"family": "角明", "weights": ["B", "M"], "taxonomy": 2, "dsig": "d1:jiaoming", "family_zh": "角明"},
            {"family": "旧字体", "weights": ["R"], "status": 2, "taxonomy": 1},
        ],
        kind=1,
    )
    assert batch["created"] == 6, batch
    rep = add_font(api, "热情俪粗黑", kind=2, target_language="zh-CN", weights=["R"], taxonomy=1)
    rep_tw = add_font(api, "华康俪中宋", kind=2, target_language="zh-TW", weights=["R"], taxonomy=1)
    assert rep["kind"] == 2 and rep_tw["target_language"] == "zh-TW"

    # 默认（不含 retired）→ 7 条；分页头 = 总数
    r = fonts(api)
    assert r.status_code == 200 and r.headers["x-pagination-count"] == "7"
    items = r.json()
    assert len(items) == 7 and all(x["status"] == 1 for x in items)
    assert all("is_group" not in x for x in items)
    # 新建在前（created_at desc）；同为批量时按 fiid（ULID 递增）倒序
    assert items[0]["family"] == "华康俪中宋"
    assert items[-1]["family"] == "Folk ProN" and items[-1]["weight_key"] == "R"

    # include_retired=true 显式加引号（FastAPI bool）；8 条
    r_ret = fonts(api, include_retired="true")
    assert r_ret.headers["x-pagination-count"] == "8" and len(r_ret.json()) == 8
    # scope=site → 空；scope=team → 7
    assert fonts(api, scope="site").json() == []
    assert fonts(api, scope="team").headers["x-pagination-count"] == "7"

    # kind / target_language / taxonomy / dsig / q（family_ja / aliases / ps_names / family_key）
    assert fonts(api, kind=1).headers["x-pagination-count"] == "5"
    assert fonts(api, kind="original").headers["x-pagination-count"] == "5"
    assert fonts(api, kind=2).headers["x-pagination-count"] == "2"
    assert fonts(api, kind="replacement", target_language="zh-CN").json()[0]["family"] == "热情俪粗黑"
    assert fonts(api, target_language="zh-TW").json()[0]["family"] == "华康俪中宋"
    assert fonts(api, taxonomy=2).headers["x-pagination-count"] == "1"
    assert fonts(api, dsig="d1:jiaoming").json()[0]["family"] == "角明"
    assert fonts(api, q="folk-alias").json()[0]["family"] == "Folk ProN"
    assert fonts(api, q="FolkPS-Regular").json()[0]["family"] == "Folk ProN"
    assert fonts(api, q="角明").headers["x-pagination-count"] == "1"
    assert fonts(api, q="不存在的字").json() == []
    assert fonts(api, q="folk", kind=1, taxonomy=1).headers["x-pagination-count"] == "4"
    assert fonts(api, kind="bogus").status_code == 422
    assert fonts(api, target_language="fr").status_code == 422

    # 普通分页（总数 = 条目数）
    p1 = fonts(api, page=1, limit=3)
    p2 = fonts(api, page=2, limit=3)
    p3 = fonts(api, page=3, limit=3)
    assert p1.headers["x-pagination-count"] == "7" == p2.headers["x-pagination-count"] == p3.headers["x-pagination-count"]
    assert (len(p1.json()), len(p2.json()), len(p3.json())) == (3, 3, 1)
    assert len({x["id"] for x in p1.json() + p2.json() + p3.json()}) == 7

    # group=family：按 (family_key, italic, kind) 聚合；总数 = 家族数
    g = fonts(api, group="family", kind=1)
    assert g.status_code == 200 and g.headers["x-pagination-count"] == "2", g.headers
    groups = g.json()
    assert [x["family"] for x in groups] == ["角明", "Folk ProN"] or {x["family"] for x in groups} == {"角明", "Folk ProN"}
    folk = next(x for x in groups if x["family"] == "Folk ProN")
    assert folk["is_group"] is True and folk["font_count"] == 4 and folk["deletable_count"] == 4
    assert folk["weights"] == ["R", "M", "B", "H"] and folk["weight_keys"] == ["R", "M", "B", "H"], "字重顺序 L→R→M→B→H"
    assert len(folk["ids"]) == 4 and len(folk["records"]) == 4
    assert [x["weight_key"] for x in folk["records"]] == ["R", "M", "B", "H"]
    assert folk["id"] == folk["ids"][0] == folk["records"][0]["id"], "head = 最低字重记录"
    assert folk["kind"] == 1 and folk["scope"] == "team" and folk["italic"] is False
    jm = next(x for x in groups if x["family"] == "角明")
    assert jm["font_count"] == 1 and jm["weights"] == ["M", "B"] and jm["weight_keys"] == ["M"], "weights 合并自记录声明（按 L→R→M→B→H 排）"
    assert jm["records"][0]["weight_key"] == "M"

    # 分组分页：总数按家族算，页内不拆家族
    gp1 = fonts(api, group="family", kind=1, page=1, limit=1)
    gp2 = fonts(api, group="family", kind=1, page=2, limit=1)
    assert gp1.headers["x-pagination-count"] == "2" == gp2.headers["x-pagination-count"]
    assert len(gp1.json()) == 1 and len(gp2.json()) == 1
    assert gp1.json()[0]["family"] != gp2.json()[0]["family"]
    assert gp1.json()[0]["font_count"] == 4 or gp2.json()[0]["font_count"] == 4

    # 分组 + kind=2 / q 命中任一记录 → 返回该家族全部字重
    g2 = fonts(api, group="family", kind=2)
    assert g2.headers["x-pagination-count"] == "2"
    gq = fonts(api, group="family", kind=1, q="FolkPS-Regular")
    assert gq.headers["x-pagination-count"] == "1" and gq.json()[0]["font_count"] == 4
    # group + q 命中一个较低字重记录（B）→ 仍返回整个家族 4 条
    gq2 = fonts(api, group="family", kind=1, q="Folk ProN")
    assert gq2.headers["x-pagination-count"] == "1" and gq2.json()[0]["font_count"] == 4
    # 未知 team / psid
    assert api.get("/teams/other-team/fonts").status_code == 404
    assert api.get("/teams/other-team/fonts").json()["code"] == "TEAM_NOT_FOUND"


# ===========================================================================
# 4. 详情 / 部分更新 / 冲突 / 删除
# ===========================================================================
def test_font_get_update_delete_and_conflicts(api: Api, app):
    f = add_font(api, "更新字体", weights=["R"], aliases=["old"], taxonomy=2)
    fid = f["id"]
    got = api.get(f"/teams/local-team/fonts/{fid}")
    assert got.status_code == 200 and got.json()["font"] == f
    assert api.get(f"/teams/local-team/fonts/fi_{'0' * 26}").status_code == 404
    assert api.get(f"/teams/other-team/fonts/{fid}").status_code == 404

    # PUT 部分更新：改名（重算 family_key）、aliases、family_ja、taxonomy=7、weights、ps_names
    upd = api.put(
        f"/teams/local-team/fonts/{fid}",
        json={
            "family": "更新后家族", "family_ja": "アップデート", "family_zh": "更新家族",
            "aliases": ["a", "b"], "taxonomy": 7, "weights": ["B", "R"], "style": "hand",
            "ps_names": ["UpdPS-Regular"], "italic": False, "status": 2,
        },
    )
    assert upd.status_code == 200, upd.text
    u = upd.json()["font"]
    assert u["id"] == fid and u["family"] == "更新后家族" and u["family_ja"] == "アップデート"
    assert u["family_key"] == "更新后家族" and u["aliases"] == ["a", "b"] and u["taxonomy"] == 7
    assert u["weights"] == ["R", "B"] and u["weight_key"] == "R" and u["weight_max"] == 4
    assert "UpdPS-Regular" in u["ps_names"] and u["ps_keys"]
    assert u["status"] == 2  # status=2 后默认列表不显示，但 detail 仍可读
    assert all(x["id"] != fid for x in fonts(api).json())
    # 恢复为可用（随后验证列表计数与删除）
    assert api.put(f"/teams/local-team/fonts/{fid}", json={"status": 1}).status_code == 200

    # 同 unique key 冲突：给另一个字体改名成 更新后家族 / 同 R / 非斜体 → FONT_DUPLICATE
    other = add_font(api, "别的字体", weights=["R"])
    clash = api.put(f"/teams/local-team/fonts/{other['id']}", json={"family": "更新后家族"})
    assert clash.status_code == 422 and clash.json()["code"] == "FONT_DUPLICATE"
    # 改斜体后可共存
    clash2 = api.put(f"/teams/local-team/fonts/{other['id']}", json={"family": "更新后家族", "italic": True})
    assert clash2.status_code == 200 and clash2.json()["font"]["italic"] is True

    # 非法 / 空更新
    assert api.put(f"/teams/local-team/fonts/{fid}", json={}).status_code == 422
    assert api.put(f"/teams/local-team/fonts/{fid}", json={"family": "  "}).status_code == 422
    assert api.put(f"/teams/local-team/fonts/fi_{'0' * 26}", json={"family": "x"}).status_code == 404

    # 删除（先恢复 status=1 无所谓）；detail 404；列表减少
    before = int(fonts(api).headers["x-pagination-count"])
    dl = api.delete(f"/teams/local-team/fonts/{fid}")
    assert dl.status_code == 200 and dl.json() == {"message": "删除成功"}
    assert api.get(f"/teams/local-team/fonts/{fid}").status_code == 404
    assert int(fonts(api).headers["x-pagination-count"]) == before - 1
    assert api.delete(f"/teams/local-team/fonts/{fid}").status_code == 404


# ===========================================================================
# 5. fonts:recorded
# ===========================================================================
def test_fonts_recorded(api: Api, app):
    a = add_font(api, "有签名A", weights=["R"], dsig="d1:aaa")
    b = add_font(api, "有签名B", weights=["R"], dsig="d1:bbb")
    add_font(api, "无签名", weights=["R"])
    r = api.get("/teams/local-team/fonts:recorded", params={"dsigs": "d1:aaa,d1:bbb,d1:ccc"})
    assert r.status_code == 200 and r.json() == {"recorded": ["d1:aaa", "d1:bbb"], "missing": ["d1:ccc"]}
    # 重复/空白
    r2 = api.get("/teams/local-team/fonts:recorded", params={"dsigs": " d1:bbb , d1:aaa,d1:bbb "})
    assert r2.json() == {"recorded": ["d1:bbb", "d1:aaa"], "missing": []}
    # 空 → 422
    assert api.get("/teams/local-team/fonts:recorded").status_code == 422
    assert api.get("/teams/local-team/fonts:recorded", params={"dsigs": " , "}).json()["code"] == "FONT_DSIGS_REQUIRED"
    # 删除后 → missing
    api.delete(f"/teams/local-team/fonts/{b['id']}")
    r3 = api.get("/teams/local-team/fonts:recorded", params={"dsigs": "d1:aaa,d1:bbb"})
    assert r3.json() == {"recorded": ["d1:aaa"], "missing": ["d1:bbb"]}
    # 未知 team
    assert api.get("/teams/other-team/fonts:recorded", params={"dsigs": "a"}).status_code == 404
    assert a["dsig"] == "d1:aaa"


# ===========================================================================
# 6. 方案 CRUD / 唯一默认 / 复制 / 删除保护 / 过滤分页
# ===========================================================================
def test_scheme_crud_default_duplicate_and_delete(api: Api, app):
    lst = api.get("/teams/local-team/font-schemes")
    assert lst.status_code == 200 and lst.json() == [] and lst.headers["x-pagination-count"] == "0"
    assert api.get("/teams/local-team/font-schemes:default").json() == {"scheme": None, "source": "NONE"}

    strategy_a = {
        "unify": {
            "gothic": {"enabled": True, "groups": [
                {"target": {"font_id": "fi_targetB", "weight": "B"},
                 "sources": [{"font_id": "fi_srcR", "weight": ""}]}
            ]},
            "mincho": {"enabled": False, "groups": []},
            "maru": {"enabled": False, "groups": []},
        },
        "kana_groups": [{"name": "假名组", "sources": [{"font_id": "fi_kana", "weight": ""}],
                         "target": {"font_id": "fi_kanaT", "weight": "M"}}],
        "weight_aggregate": {"enabled": True, "pairs": [
            {"from_font": "fi_folk", "to_font": "fi_jm", "expand": True, "disabled": ["B"]}
        ]},
        "out_fonts": {"enabled": True, "fonts": [{"font_id": "fi_out", "weight": "R"}]},
    }
    r_a = create_scheme(api, "方案A", strategy_a, description="描述A", target_language="zh-CN")
    assert r_a.status_code == 200, r_a.text
    body_a = r_a.json()
    assert body_a["message"] == "创建成功"
    assert any("手写/框外字体" in w for w in body_a["strategy_warnings"]), "引用了不存在的 out_fonts 字体 → 如实 warning"
    a = body_a["scheme"]
    assert a["id"].startswith("fs_") and is_local_id(a["id"], "fs")
    assert a["team"] == "local-team" and a["project_set"] is None and a["scope_kind"] == "team"
    assert a["name"] == "方案A" and a["description"] == "描述A" and a["target_language"] == "zh-CN"
    assert a["status"] == 1 and a["is_default"] is False and a["version"] == 1
    assert a["default_strategy"] == "map_by_weight" and a["rule_source"] == "self" and a["source_scheme"] is None
    # strategy 归一化：补全三个桶 & out_fonts / weight pair expand / disabled / kana name
    st = a["strategy"]
    assert set(st) == {"unify", "kana_groups", "weight_aggregate", "out_fonts"}
    assert set(st["unify"]) == {"gothic", "mincho", "maru"}
    assert st["unify"]["gothic"]["enabled"] is True and st["unify"]["mincho"] == {"enabled": False, "groups": []}
    assert st["kana_groups"][0]["name"] == "假名组"
    assert st["weight_aggregate"]["pairs"][0]["disabled"] == ["B"] and st["weight_aggregate"]["pairs"][0]["expand"] is True
    assert st["out_fonts"] == {"enabled": True, "fonts": [{"font_id": "fi_out", "weight": "R"}]}
    # strategy_summary
    sm = a["strategy_summary"]
    assert sm["counts"]["enabled_buckets"] == ["gothic"]
    assert sm["counts"]["unify_groups"] == 1 and sm["counts"]["kana_groups"] == 1 and sm["counts"]["weight_pairs"] == 1
    assert sm["counts"]["out_fonts"] == 1
    assert sm["out_fonts"] == {"enabled": True, "count": 1}
    assert sm["weight_aggregate"]["enabled"] is True
    # stats
    assert a["stats"]["strategy_enabled_buckets"] == ["gothic"]
    assert a["stats"]["strategy_unify_group_count"] == 1 and a["stats"]["strategy_kana_group_count"] == 1
    assert a["stats"]["weight_pair_count"] == 1 and a["stats"]["strategy_source_count"] == 2
    assert a["rules"] == []

    # B: 无 strategy，建为默认
    r_b = create_scheme(api, "方案B", is_default=True)
    assert r_b.status_code == 200
    b = r_b.json()["scheme"]
    assert b["is_default"] is True and b["strategy"] == {} and b["strategy_summary"] is None
    assert b["strategy_warnings"] == [] and b["rules"] == []

    # 列表：默认在前；不含 rules；带 strategy/summary/stats
    lst2 = api.get("/teams/local-team/font-schemes")
    assert lst2.status_code == 200 and lst2.headers["x-pagination-count"] == "2"
    rows = lst2.json()
    assert [x["id"] for x in rows] == [b["id"], a["id"]], "is_default DESC, updated_at DESC"
    assert "rules" not in rows[0] and "rules" not in rows[1]
    assert rows[1]["strategy"]["unify"]["gothic"]["enabled"] is True
    assert rows[1]["strategy_summary"]["counts"]["unify_groups"] == 1

    # 详情含 rules；默认方案接口
    det = api.get(f"/teams/local-team/font-schemes/{a['id']}")
    assert det.status_code == 200 and det.json()["scheme"]["id"] == a["id"] and det.json()["scheme"]["rules"] == []
    dflt = api.get("/teams/local-team/font-schemes:default")
    assert dflt.status_code == 200 and dflt.json()["scheme"]["id"] == b["id"] and dflt.json()["source"] == "TEAM"
    assert api.get(f"/teams/local-team/font-schemes/fs_{'0' * 26}").status_code == 404
    assert api.get(f"/teams/local-team/font-schemes/fs_{'0' * 26}").json()["code"] == "FONT_SCHEME_NOT_FOUND"

    # PUT A：改名/描述/目标语言/策略（kana 清空 → 改 unify）/ is_default=true → 唯一默认切换；version+1
    strategy_a2 = {
        "unify": {"gothic": {"enabled": False, "groups": []},
                  "mincho": {"enabled": True, "groups": [
                      {"target": {"font_id": "fi_targetM", "weight": "R"},
                       "sources": [{"font_id": "fi_src", "weight": ""}]}]},
                  "maru": {"enabled": False, "groups": []}},
        "kana_groups": [],
        "weight_aggregate": {"enabled": False, "pairs": []},
        "out_fonts": {"enabled": False, "fonts": []},
    }
    upd = api.put(
        f"/teams/local-team/font-schemes/{a['id']}",
        json={"name": "方案A改", "description": "新描述", "target_language": "zh-TW",
              "strategy": strategy_a2, "is_default": True},
    )
    assert upd.status_code == 200, upd.text
    ub = upd.json()
    assert ub["message"] == "修改成功"
    ua = ub["scheme"]
    assert ua["name"] == "方案A改" and ua["description"] == "新描述" and ua["target_language"] == "zh-TW"
    assert ua["is_default"] is True and ua["version"] == 2
    assert ua["strategy"]["unify"]["mincho"]["enabled"] is True and ua["strategy"]["kana_groups"] == []
    assert ua["strategy_summary"]["counts"]["enabled_buckets"] == ["mincho"]
    # 唯一默认：B 已变 false；直接查 DB 也只有一个默认
    assert int(app.state.db.query_one("SELECT COUNT(*) AS c FROM font_scheme WHERE is_default=1")["c"]) == 1
    assert api.get(f"/teams/local-team/font-schemes/{b['id']}").json()["scheme"]["is_default"] is False
    # 再 set-default A → 幂等；set-default B → A 变 false
    sd = api.post(f"/teams/local-team/font-schemes/{a['id']}:set-default")
    assert sd.status_code == 200 and sd.json()["message"] == "已设为默认方案" and sd.json()["scheme"]["is_default"] is True
    sd2 = api.post(f"/teams/local-team/font-schemes/{b['id']}:set-default")
    assert sd2.status_code == 200
    assert api.get(f"/teams/local-team/font-schemes/{a['id']}").json()["scheme"]["is_default"] is False
    assert int(app.state.db.query_one("SELECT COUNT(*) AS c FROM font_scheme WHERE is_default=1")["c"]) == 1

    # 复制 A（含策略、目标语言、origin）；独立副本；is_default=false
    dup = api.post(f"/teams/local-team/font-schemes/{a['id']}:duplicate", json={"name": "方案A副本"})
    assert dup.status_code == 200, dup.text
    dc = dup.json()
    assert dc["message"] == "复制成功"
    c = dc["scheme"]
    assert c["id"] != a["id"] and c["name"] == "方案A副本" and c["is_default"] is False
    assert c["target_language"] == "zh-TW" and c["strategy"] == ua["strategy"]
    assert c["origin"]["kind"] == "duplicated" and c["origin"]["mode"] == "copied" and c["origin"]["imported_from"] == a["id"]
    assert c["version"] == 1
    # 副本独立：改副本不影响 A
    api.put(f"/teams/local-team/font-schemes/{c['id']}", json={"name": "副本改名"})
    assert api.get(f"/teams/local-team/font-schemes/{a['id']}").json()["scheme"]["name"] == "方案A改"
    # 复制缺 name → 用「原名（副本）」
    dup_noname = api.post(f"/teams/local-team/font-schemes/{a['id']}:duplicate", json={})
    assert dup_noname.status_code == 200 and dup_noname.json()["scheme"]["name"] == "方案A改（副本）"

    # 删除保护：当前默认是 B 且有 4 个方案 → 422 FONT_SCHEME_DEFAULT_DELETE
    blk = api.delete(f"/teams/local-team/font-schemes/{b['id']}")
    assert blk.status_code == 422 and blk.json()["code"] == "FONT_SCHEME_DEFAULT_DELETE"
    # 删非默认 → 成功
    assert api.delete(f"/teams/local-team/font-schemes/{c['id']}").status_code == 200
    # 把默认换到 A，再删 B → 成功
    api.post(f"/teams/local-team/font-schemes/{a['id']}:set-default")
    assert api.delete(f"/teams/local-team/font-schemes/{b['id']}").status_code == 200
    # 清掉剩余，最后只剩默认 A → 可删（web 语义：count==1 允许）
    for row in api.get("/teams/local-team/font-schemes").json():
        if row["id"] != a["id"]:
            assert api.delete(f"/teams/local-team/font-schemes/{row['id']}").status_code == 200
    assert api.delete(f"/teams/local-team/font-schemes/{a['id']}").status_code == 200
    assert api.get("/teams/local-team/font-schemes").json() == []
    assert api.get("/teams/local-team/font-schemes:default").json() == {"scheme": None, "source": "NONE"}


def test_scheme_validation_filters_and_pagination(api: Api, app):
    # 必填 name / 非法 strategy
    assert api.post("/teams/local-team/font-schemes", json={}).status_code == 422
    assert api.post("/teams/local-team/font-schemes", json={"name": "  "}).status_code == 422
    r = create_scheme(api, "坏策略", {"unify": {"gothic": {"enabled": True, "groups": [{"target": {"font_id": "x", "weight": "B"}, "sources": []}]}}})
    assert r.status_code == 422 and r.json()["code"] == "FONT_SCHEME_INVALID"
    r = create_scheme(api, "坏策略2", {"unify": {"gothic": {"enabled": True, "groups": [{"target": {"font_id": "x", "weight": ""}, "sources": [{"font_id": "y"}]}]}}})
    assert r.status_code == 422
    r = create_scheme(api, "坏策略3", {"weight_aggregate": {"enabled": True, "pairs": [{"from_font": "", "to_font": "z"}]}})
    assert r.status_code == 422
    r = create_scheme(api, "坏策略4", {"out_fonts": {"enabled": True, "fonts": [{"font_id": "x", "weight": "Z"}]}})
    assert r.status_code == 422
    r = create_scheme(api, "坏策略5", {"out_fonts": {"enabled": True, "fonts": [{"font_id": "x", "weight": "R"}, {"font_id": "x", "weight": "R"}]}})
    assert r.status_code == 200 and r.json()["scheme"]["strategy"]["out_fonts"]["fonts"] == [{"font_id": "x", "weight": "R"}]

    # 清掉，准备过滤数据
    for scheme in api.get("/teams/local-team/font-schemes").json():
        api.delete(f"/teams/local-team/font-schemes/{scheme['id']}")
    s1 = create_scheme(api, "简中方案", target_language="zh-CN", status=1).json()["scheme"]
    s2 = create_scheme(api, "繁中草稿", target_language="zh-TW", status=0).json()["scheme"]
    s3 = create_scheme(api, "归档方案", target_language="zh-CN", status=2).json()["scheme"]
    s4 = create_scheme(api, "简中方案二", target_language="zh-cn", status=1).json()["scheme"]

    all_rows = api.get("/teams/local-team/font-schemes")
    assert all_rows.headers["x-pagination-count"] == "4"
    q_cn = api.get("/teams/local-team/font-schemes", params={"target_language": "zh-CN"})
    assert q_cn.headers["x-pagination-count"] == "3" and {x["id"] for x in q_cn.json()} == {s1["id"], s3["id"], s4["id"]}
    st0 = api.get("/teams/local-team/font-schemes", params={"status": 0})
    assert [x["id"] for x in st0.json()] == [s2["id"]]
    word = api.get("/teams/local-team/font-schemes", params={"q": "方案二"})
    assert [x["id"] for x in word.json()] == [s4["id"]]
    assert api.get("/teams/local-team/font-schemes", params={"q": "无此"}).json() == []
    page = api.get("/teams/local-team/font-schemes", params={"page": 2, "limit": 2})
    assert page.headers["x-pagination-count"] == "4" and len(page.json()) == 2
    assert api.get("/teams/local-team/font-schemes", params={"target_language": "fr"}).status_code == 422

    # PUT 空 body / 无效 target_language / 不存在
    assert api.put(f"/teams/local-team/font-schemes/{s1['id']}", json={}).status_code == 422
    assert api.put(f"/teams/local-team/font-schemes/{s1['id']}", json={"target_language": "fr"}).status_code == 422
    assert api.put(f"/teams/local-team/font-schemes/fs_{'0' * 26}", json={"name": "x"}).status_code == 404
    assert api.post(f"/teams/local-team/font-schemes/fs_{'0' * 26}:set-default").status_code == 404
    assert api.post(f"/teams/local-team/font-schemes/fs_{'0' * 26}:duplicate", json={"name": "x"}).status_code == 404
    assert api.delete(f"/teams/local-team/font-schemes/fs_{'0' * 26}").status_code == 404
    # 未知 team
    assert api.get("/teams/other-team/font-schemes").status_code == 404
    assert api.get("/teams/other-team/font-schemes:default").status_code == 404


# ===========================================================================
# 7. 统一策略 resolve：weight_aggregate > kana_group > unify_* > none；out_fonts 不参与
# ===========================================================================
def test_scheme_resolve_unified_strategy_and_out_fonts_ignored(api: Api, app):
    batch = batch_fonts(
        api,
        [
            {"family": "AggFam", "weights": ["R", "B", "M", "H"]},     # 原文字体（多字重聚合源）
            {"family": "KanaSrc", "weights": ["R"]},                    # 假名组源
            {"family": "GothSrc", "weights": ["R"]},                    # 黑体桶源
            {"family": "Unmatched", "weights": ["R"]},                  # 无策略命中
            {"family": "角明", "kind": 2, "target_language": "zh-CN", "weights": ["L", "R", "M", "B", "H"]},
            {"family": "KanaTarget", "kind": 2, "target_language": "zh-CN", "weights": ["R", "M"]},
            {"family": "GothTarget", "kind": 2, "target_language": "zh-CN", "weights": ["R"]},
            {"family": "OutFont", "kind": 2, "target_language": "zh-CN", "weights": ["R"]},
        ],
        kind=1,  # 顶层 kind=1 作默认；item 内 kind=2 优先
    )
    assert batch["created"] == 8, batch
    fmap = {f["family"]: f for f in batch["fonts"]}
    agg = fmap["AggFam"]
    kana = fmap["KanaSrc"]
    goth = fmap["GothSrc"]
    unmatched = fmap["Unmatched"]
    jm = fmap["角明"]
    kana_t = fmap["KanaTarget"]
    goth_t = fmap["GothTarget"]
    out_f = fmap["OutFont"]

    strategy = {
        "unify": {
            "gothic": {"enabled": True, "groups": [
                {"target": {"font_id": goth_t["id"], "weight": "R"},
                 "sources": [{"font_id": goth["id"], "weight": ""}], "note": "黑体桶"}
            ]},
            "mincho": {"enabled": False, "groups": []},
            "maru": {"enabled": False, "groups": []},
        },
        "kana_groups": [
            {"name": "假名组一", "sources": [{"font_id": kana["id"], "weight": ""}],
             "target": {"font_id": kana_t["id"], "weight": "M"}}
        ],
        "weight_aggregate": {
            "enabled": True,
            "pairs": [{"from_font": agg["id"], "to_font": jm["id"], "expand": True, "disabled": ["B"]}],
        },
        "out_fonts": {"enabled": True, "fonts": [{"font_id": out_f["id"], "weight": "R"}]},
    }
    sch = create_scheme(api, "统一策略求值", strategy).json()["scheme"]
    sid = sch["id"]
    assert sch["strategy_summary"]["counts"]["weight_pairs"] == 1
    assert sch["strategy_summary"]["out_fonts"] == {"enabled": True, "count": 1}

    def resolve(**params):
        r = api.get(f"/teams/local-team/font-schemes/{sid}/resolve", params=params)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["scheme"]["id"] == sid
        return data["resolved"]

    # ① 多字重聚合：AggFam R → 角明 R（家族展开；disabled B 除外）
    res_r = resolve(font_id=agg["id"], weight="R")
    assert res_r["hit"] is True and res_r["fallback"] is False
    assert res_r["matched_by"] == "weight_aggregate"
    assert "多字重聚合" in res_r["match_source"] and "AggFam" in res_r["match_source"] and "角明" in res_r["match_source"]
    assert res_r["target"]["font_id"] == jm["id"] and res_r["target"]["weight"] == "R"
    assert res_r["target"]["family"] == "角明" and res_r["target"]["family_key"] == jm["family_key"]
    assert res_r["target"]["target_language"] == "zh-CN" and res_r["target"]["italic"] is False
    assert res_r["targets"] == [res_r["target"]]
    assert res_r["source_font_id"] == agg["id"] and res_r["source_weight"] == "R"
    assert res_r["source_family_key"] == agg["family_key"]
    assert res_r["missing_target_count"] == 0
    # H / M 也命中（家族展开）
    res_h = resolve(font_id=agg["id"], weight="H")
    assert res_h["hit"] is True and res_h["matched_by"] == "weight_aggregate" and res_h["target"]["weight"] == "H"
    res_m = resolve(font_id=agg["id"], weight="M")
    assert res_m["hit"] is True and res_m["target"]["weight"] == "M"
    # disabled B → 聚合该档禁用 → 不命中（无 kana/unify 规则）
    res_b = resolve(font_id=agg["id"], weight="B")
    assert res_b["hit"] is False and res_b["fallback"] is True and res_b["matched_by"] == "none"
    assert res_b["target"] is None and res_b["targets"] == []
    assert res_b["source_weight"] == "B" and res_b["source_font_id"] == agg["id"]
    # 无该档（L 不在 from 家族）→ 不命中
    assert resolve(font_id=agg["id"], weight="L")["hit"] is False

    # ② 假名组：KanaSrc → KanaTarget M
    res_k = resolve(font_id=kana["id"], weight="R")
    assert res_k["hit"] is True and res_k["matched_by"] == "kana_group"
    assert "假名组一" in res_k["match_source"]
    assert res_k["target"]["font_id"] == kana_t["id"] and res_k["target"]["weight"] == "M"
    assert res_k["target"]["weights"] == ["R", "M"] and res_k["target"]["family"] == "KanaTarget"

    # ③ 类别统一：GothSrc → GothTarget R
    res_g = resolve(font_id=goth["id"], weight="R")
    assert res_g["hit"] is True and res_g["matched_by"] == "unify_gothic"
    assert "黑体" in res_g["match_source"] and "第 1 桶" in res_g["match_source"]
    assert res_g["target"]["font_id"] == goth_t["id"] and res_g["target"]["family"] == "GothTarget"
    assert res_g["target"]["family_key"] == goth_t["family_key"]

    # 未命中
    res_n = resolve(font_id=unmatched["id"], weight="R")
    assert res_n["hit"] is False and res_n["fallback"] is True and res_n["matched_by"] == "none"
    assert res_n["target"] is None and res_n["targets"] == [] and res_n["missing_target_count"] == 0
    assert res_n["source_font_id"] == unmatched["id"] and res_n["source_family_key"] == unmatched["family_key"]
    assert res_n["source_weight"] == "R" and isinstance(res_n["strategy"], dict)
    # 未知字体 / 不传任何条件 → 不命中
    assert resolve(font_id="fi_" + "0" * 26, weight="R")["hit"] is False
    assert resolve()["hit"] is False
    assert resolve()["matched_by"] == "none"

    # family_key / family 查询（norm 后匹配）；support camelCase 别名
    by_key = resolve(family_key=agg["family_key"].upper(), weight="M")
    assert by_key["hit"] is True and by_key["matched_by"] == "weight_aggregate"
    by_family = resolve(family="AggFam", weight="M")
    assert by_family["hit"] is True and by_family["matched_by"] == "weight_aggregate"
    assert resolve(familyKey="AggFam", weight="M")["hit"] is True
    # font（fontKey 缺省）→ 用 familyKey?? 不传 weight 的聚合不命中
    assert resolve(font_id=agg["id"])["hit"] is False

    # ★ out_fonts 不参与求值：同策略去掉 out_fonts / 只开 out_fonts → 结果逐字段一致
    strategy_no_out = json.loads(json.dumps(strategy))
    strategy_no_out["out_fonts"] = {"enabled": False, "fonts": []}
    sch2 = create_scheme(api, "统一策略无 out_fonts", strategy_no_out).json()["scheme"]
    for params in (
        {"font_id": agg["id"], "weight": "R"},
        {"font_id": agg["id"], "weight": "B"},
        {"font_id": kana["id"], "weight": "R"},
        {"font_id": goth["id"], "weight": "R"},
        {"font_id": unmatched["id"], "weight": "R"},
        {"font_id": out_f["id"], "weight": "R"},
    ):
        a = api.get(f"/teams/local-team/font-schemes/{sid}/resolve", params=params).json()["resolved"]
        b = api.get(f"/teams/local-team/font-schemes/{sch2['id']}/resolve", params=params).json()["resolved"]
        assert a == b, (params, a, b)
    # out_fonts 中的字体本身不会因此被替换；只开 out_fonts 的方案恒不命中
    only_out = {
        "unify": {"gothic": {"enabled": False, "groups": []}, "mincho": {"enabled": False, "groups": []},
                  "maru": {"enabled": False, "groups": []}},
        "kana_groups": [],
        "weight_aggregate": {"enabled": False, "pairs": []},
        "out_fonts": {"enabled": True, "fonts": [{"font_id": out_f["id"], "weight": "R"}, {"font_id": agg["id"], "weight": "R"}]},
    }
    sch3 = create_scheme(api, "只开 out_fonts", only_out).json()["scheme"]
    assert sch3["strategy_summary"]["out_fonts"] == {"enabled": True, "count": 2}
    for params in (
        {"font_id": out_f["id"], "weight": "R"},
        {"font_id": agg["id"], "weight": "R"},
        {"family_key": agg["family_key"], "weight": "R"},
    ):
        rr = api.get(f"/teams/local-team/font-schemes/{sch3['id']}/resolve", params=params).json()["resolved"]
        assert rr["hit"] is False and rr["fallback"] is True and rr["matched_by"] == "none"
        assert rr["target"] is None and rr["targets"] == []

    # 无 strategy 的方案 → 不命中（本地不做旧式 rules 求值）
    empty_scheme = create_scheme(api, "空方案").json()["scheme"]
    rr = api.get(f"/teams/local-team/font-schemes/{empty_scheme['id']}/resolve", params={"font_id": agg["id"], "weight": "R"})
    assert rr.status_code == 200
    rd = rr.json()["resolved"]
    assert rd["hit"] is False and rd["fallback"] is True and rd["matched_by"] == "none" and rd["targets"] == []

    # 存在性不校验：写入引用不存在字体 → 可保存；resolve 不命中；summary 有警告提示
    missing_scheme = create_scheme(
        api, "悬空引用",
        {"unify": {"gothic": {"enabled": True, "groups": [
            {"target": {"font_id": "fi_nope", "weight": "B"}, "sources": [{"font_id": "fi_nope_src", "weight": ""}]}
        ]}},
         "out_fonts": {"enabled": True, "fonts": [{"font_id": "fi_nope_out", "weight": "R"}]}},
    ).json()["scheme"]
    assert "手写/框外字体" in " ".join(missing_scheme["strategy_warnings"])
    assert api.get(f"/teams/local-team/font-schemes/{missing_scheme['id']}/resolve", params={"font_id": agg["id"], "weight": "R"}).json()["resolved"]["hit"] is False

    # 解析参数错误
    bad = api.get(f"/teams/local-team/font-schemes/{sid}/resolve", params={"taxonomy": "abc"})
    assert bad.status_code == 422 and bad.json()["code"] == "FONT_INVALID"
    assert api.get(f"/teams/other-team/font-schemes/{sid}/resolve").status_code == 404


# ===========================================================================
# 8. 项目集字体：默认全选 + 勾选替换 / 单条切换 / 取消勾选 / 批量导入自动勾选
# ===========================================================================
def test_project_set_fonts_selection(api: Api, app):
    batch = batch_fonts(
        api,
        [
            {"family": "原文字体A", "weights": ["R"]},
            {"family": "原文字体A", "weights": ["B"]},
            {"family": "原文字体B", "weights": ["R"]},
            {"family": "替换字体C", "kind": 2, "target_language": "zh-CN", "weights": ["R"]},
        ],
        kind=1,
    )
    assert batch["created"] == 4, batch

    # 无保存勾选 → 默认全选（A 家族 2 个字重 = 2 条记录）
    g = api.get(f"/teams/{TEAM}/project-sets/{PS}/fonts", params={"group": "family", "kind": 1})
    assert g.status_code == 200 and g.headers["x-pagination-count"] == "2"
    groups = g.json()
    ga = next(x for x in groups if x["family"] == "原文字体A")
    assert ga["font_count"] == 2 and ga["selected"] is True and ga["selected_count"] == 2 and ga["partially_selected"] is False
    assert all(r["selected"] is True for r in ga["records"])
    gb = next(x for x in groups if x["family"] == "原文字体B")
    assert gb["selected"] is True and gb["selected_count"] == 1
    a_r = next(x for x in ga["records"] if x["weight_key"] == "R")
    a_b = next(x for x in ga["records"] if x["weight_key"] == "B")
    b = gb["records"][0]
    c = next(x for x in api.get(f"/teams/{TEAM}/fonts", params={"kind": 2}).json() if x["family"] == "替换字体C")
    rows = api.get(f"/teams/{TEAM}/project-sets/{PS}/fonts", params={"kind": 1}).json()
    assert len(rows) == 3 and all(x["selected"] is True for x in rows)

    # POST {font_ids, kind} 全量替换某类勾选：只选 A_R + B（A_B 取消）
    rep = api.post(f"/teams/{TEAM}/project-sets/{PS}/fonts", json={"font_ids": [a_r["id"], b["id"]], "kind": 1})
    assert rep.status_code == 200, rep.text
    rb = rep.json()
    assert rb["message"] == "已保存勾选" and rb["kind"] == 1 and rb["kind_name"] == "original"
    assert rb["selected"] == 2 and rb["added"] == 0 and rb["removed"] == 1
    assert rb["missing"] == [] and set(rb["font_ids"]) == {a_r["id"], b["id"]}
    # 分组：A 半选（1/2）；B 全选
    groups2 = api.get(f"/teams/{TEAM}/project-sets/{PS}/fonts", params={"group": "family", "kind": 1}).json()
    ga2 = next(x for x in groups2 if x["family"] == "原文字体A")
    assert ga2["selected"] is False and ga2["selected_count"] == 1 and ga2["partially_selected"] is True
    assert {r["id"]: r["selected"] for r in ga2["records"]} == {a_r["id"]: True, a_b["id"]: False}
    gb2 = next(x for x in groups2 if x["family"] == "原文字体B")
    assert gb2["selected"] is True and gb2["selected_count"] == 1 and gb2["partially_selected"] is False
    # kind=2 默认仍全选（与 kind=1 独立）
    g2 = api.get(f"/teams/{TEAM}/project-sets/{PS}/fonts", params={"kind": 2}).json()
    assert len(g2) == 1 and g2[0]["selected"] is True

    # PUT 单条切换：A_B → true；A 整组全选
    tg = api.put(f"/teams/{TEAM}/project-sets/{PS}/fonts/{a_b['id']}", json={"selected": True})
    assert tg.status_code == 200, tg.text
    tb = tg.json()
    assert tb["message"] == "已保存勾选" and tb["selected"] is True and tb["font"]["id"] == a_b["id"] and tb["font"]["selected"] is True
    ga3 = next(x for x in api.get(f"/teams/{TEAM}/project-sets/{PS}/fonts", params={"group": "family", "kind": 1}).json() if x["family"] == "原文字体A")
    assert ga3["selected"] is True and ga3["selected_count"] == 2 and ga3["partially_selected"] is False
    # PUT 单条取消 → 半选
    un = api.put(f"/teams/{TEAM}/project-sets/{PS}/fonts/{a_b['id']}", json={"selected": False})
    assert un.status_code == 200 and un.json()["selected"] is False and un.json()["message"] == "已取消勾选"
    assert un.json()["font"]["selected"] is False
    # DELETE → 仅取消勾选，不删团队字体库条目
    de = api.delete(f"/teams/{TEAM}/project-sets/{PS}/fonts/{b['id']}")
    assert de.status_code == 200 and de.json() == {"message": "已取消勾选", "selected": False}
    assert api.get(f"/teams/{TEAM}/fonts/{b['id']}").status_code == 200, "项目集取消勾选不删团队字体"
    assert int(api.get(f"/teams/{TEAM}/fonts").headers["x-pagination-count"]) == 4

    # 项目集批量导入 → 写入团队库 + 自动勾选（当前 kind=1 已保存子集）
    imp = api.post(
        f"/teams/{TEAM}/project-sets/{PS}/fonts",
        json={"fonts": [{"family": "导入新字体D", "weights": ["R"]}], "kind": 1},
    )
    assert imp.status_code == 200, imp.text
    ib = imp.json()
    assert ib["created"] == 1 and ib["selected"] == 1 and len(ib["selected_ids"]) == 1
    d = ib["fonts"][0]
    assert d["family"] == "导入新字体D"
    gd = next(x for x in api.get(f"/teams/{TEAM}/project-sets/{PS}/fonts", params={"group": "family", "kind": 1}).json() if x["family"] == "导入新字体D")
    assert gd["selected"] is True and gd["selected_count"] == 1
    # 团队库也能看到 D（导入写团队全量库）
    assert any(x["id"] == d["id"] for x in api.get(f"/teams/{TEAM}/fonts").json())

    # 替换勾选：不存在的 id / 错 kind → missing，不计入 selected
    rep2 = api.post(
        f"/teams/{TEAM}/project-sets/{PS}/fonts",
        json={"font_ids": [d["id"], c["id"], "fi_" + "0" * 26], "kind": 1},
    )
    assert rep2.status_code == 200
    rb2 = rep2.json()
    assert rb2["missing"] == [c["id"], "fi_" + "0" * 26] and rb2["font_ids"] == [d["id"]] and rb2["selected"] == 1
    # 替换前集合 = {A_R, D}（A_B/B 已取消、D 自动勾选）→ 新集合 {D}：removed 1、added 0
    assert rb2["removed"] == 1 and rb2["added"] == 0

    # 未知 team / psid / font
    assert api.get("/teams/other-team/project-sets/local-project-set/fonts").status_code == 404
    assert api.get(f"/teams/{TEAM}/project-sets/nope/fonts").status_code == 404
    assert api.put(f"/teams/{TEAM}/project-sets/{PS}/fonts/fi_{'0' * 26}", json={"selected": True}).status_code == 404
    assert api.delete(f"/teams/{TEAM}/project-sets/{PS}/fonts/fi_{'0' * 26}").status_code == 404
    assert api.post(f"/teams/{TEAM}/project-sets/nope/fonts", json={"font_ids": []}).status_code == 404
    # :recorded
    assert api.get(f"/teams/{TEAM}/project-sets/{PS}/fonts:recorded", params={"dsigs": "zz"}).json() == {"recorded": [], "missing": ["zz"]}


# ===========================================================================
# 9. 项目集方案：回落团队级同一份数据（default source=TEAM / CRUD / resolve）
# ===========================================================================
def test_project_set_scoped_schemes_and_team_fallback(api: Api, app):
    """task-262：项目集专属方案（可保存/默认继承团队）+ 直接应用/导入后修改/复制/默认保护/跨作用域 404。"""
    team_default = f"/teams/{TEAM}/font-schemes:default"
    ps_base = f"/teams/{TEAM}/project-sets/{PS}/font-schemes"

    # 初始：项目集无自己方案/团队无默认 → NONE（不编造）
    assert api.get(f"{ps_base}:default").json() == {"scheme": None, "source": "NONE"}
    assert api.get(ps_base).json() == []
    assert api.get(f"{ps_base}:default").headers.get("x-pagination-count") is None

    # 团队级默认方案：项目集列表不混入团队方案；:default 回落 TEAM
    team_strategy = {"unify": {"gothic": {"enabled": True, "groups": []}}}
    s = create_scheme(api, "团队默认方案", team_strategy).json()["scheme"]
    assert s["project_set"] is None and s["scope_kind"] == "team"
    api.post(f"/teams/{TEAM}/font-schemes/{s['id']}:set-default")
    pd = api.get(f"{ps_base}:default")
    assert pd.status_code == 200 and pd.json()["source"] == "TEAM" and pd.json()["scheme"]["id"] == s["id"]
    assert api.get(ps_base).json() == []
    # 项目集接口不能看到团队方案详情（作用域隔离）
    assert api.get(f"{ps_base}/{s['id']}").status_code == 404
    assert api.get(f"{ps_base}/{s['id']}/resolve").status_code == 404
    assert api.put(f"{ps_base}/{s['id']}", json={"name": "x"}).status_code == 404
    assert api.delete(f"{ps_base}/{s['id']}").status_code == 404

    # 项目集从头新建（is_default=true → 该项目集默认）
    pc = api.post(ps_base, json={"name": "项目集方案", "strategy": team_strategy, "is_default": True})
    assert pc.status_code == 200, pc.text
    pcs = pc.json()["scheme"]
    assert pcs["project_set"] == PS and pcs["scope_kind"] == "project_set" and pcs["is_default"] is True
    # 团队列表/接口看不到项目集方案；团队默认未被项目集 set-default 清掉
    assert [x["id"] for x in api.get(f"/teams/{TEAM}/font-schemes").json()] == [s["id"]]
    assert api.get(f"/teams/{TEAM}/font-schemes/{pcs['id']}").status_code == 404
    assert api.get(team_default).json()["scheme"]["id"] == s["id"]
    pd2 = api.get(f"{ps_base}:default").json()
    assert pd2["source"] == "PROJECT_SET" and pd2["scheme"]["id"] == pcs["id"]
    plist = api.get(ps_base)
    assert [x["id"] for x in plist.json()] == [pcs["id"]] and plist.headers["x-pagination-count"] == "1"
    assert api.get(f"{ps_base}/{pcs['id']}").json()["scheme"]["id"] == pcs["id"]

    # 「直接应用团队方案」：不复制，跟随来源（团队改 → 项目集跟着变）
    ap = api.post(ps_base, json={"name": "直接应用", "apply_team_scheme": s["id"]}).json()["scheme"]
    assert ap["project_set"] == PS and ap["rule_source"] == "team"
    assert ap["source_scheme"]["id"] == s["id"] and ap["source_scheme"]["name"] == s["name"]
    assert ap["strategy"] == s["strategy"] and ap["stats"]["strategy_enabled_buckets"] == ["gothic"]
    newer_strategy = {"unify": {"maru": {"enabled": True, "groups": []}}}
    upd_s = api.put(f"/teams/{TEAM}/font-schemes/{s['id']}", json={"strategy": newer_strategy}).json()["scheme"]
    assert upd_s["strategy"]["unify"]["maru"]["enabled"] is True
    assert upd_s["strategy"]["unify"]["gothic"]["enabled"] is False
    got_ap = api.get(f"{ps_base}/{ap['id']}").json()["scheme"]
    assert got_ap["strategy"] == upd_s["strategy"] and got_ap["rule_source"] == "team"
    assert got_ap["stats"]["strategy_enabled_buckets"] == ["maru"]
    r_team = api.get(f"/teams/{TEAM}/font-schemes/{s['id']}/resolve", params={"font_id": "fi_x", "weight": "R"}).json()
    r_ps = api.get(f"{ps_base}/{ap['id']}/resolve", params={"font_id": "fi_x", "weight": "R"}).json()
    assert r_ps["resolved"] == r_team["resolved"]
    # apply_team_scheme 只接受团队级来源（项目集方案 / 不存在 → 404）
    bad_apply = api.post(ps_base, json={"name": "bad apply", "apply_team_scheme": pcs["id"]})
    assert bad_apply.status_code == 404
    assert api.post(ps_base, json={"name": "bad apply2", "apply_team_scheme": "fs_missing"}).status_code == 404

    # 「导入后修改」：复制团队策略到自己（origin.mode=copied）；之后互不影响
    cp = api.post(ps_base, json={"name": "导入后修改", "copy_from": s["id"]}).json()["scheme"]
    assert cp["rule_source"] == "self" and cp["source_scheme"] is None
    assert cp["strategy"] == upd_s["strategy"] and cp["origin"]["mode"] == "copied"
    copy_strategy = {"unify": {"gothic": {"enabled": True, "groups": []}}}
    api.put(f"{ps_base}/{cp['id']}", json={"strategy": copy_strategy})
    got_cp = api.get(f"{ps_base}/{cp['id']}").json()["scheme"]
    assert got_cp["strategy"]["unify"]["gothic"]["enabled"] is True
    assert got_cp["strategy"]["unify"]["maru"]["enabled"] is False
    assert api.get(f"/teams/{TEAM}/font-schemes/{s['id']}").json()["scheme"]["strategy"] == upd_s["strategy"]
    # copy_from 不存在 → 404
    assert api.post(ps_base, json={"name": "bad copy", "copy_from": "fs_missing"}).status_code == 404

    # 设为项目集默认：只影响项目集作用域；团队默认仍 s
    sd = api.post(f"{ps_base}/{ap['id']}:set-default")
    assert sd.status_code == 200 and sd.json()["scheme"]["is_default"] is True
    assert api.get(f"{ps_base}:default").json()["scheme"]["id"] == ap["id"]
    assert api.get(team_default).json()["scheme"]["id"] == s["id"]
    # 项目集默认方案在 >1 个方案时不能删
    blk = api.delete(f"{ps_base}/{ap['id']}")
    assert blk.status_code == 422 and blk.json()["code"] == "FONT_SCHEME_DEFAULT_DELETE"
    # 换默认后可以删旧默认
    api.post(f"{ps_base}/{cp['id']}:set-default")
    assert api.delete(f"{ps_base}/{ap['id']}").status_code == 200

    # 复制项目集方案（同项目集独立副本；默认名；不带默认标记）
    dup = api.post(f"{ps_base}/{cp['id']}:duplicate", json={"name": "项目集副本"}).json()["scheme"]
    assert dup["project_set"] == PS and dup["is_default"] is False and dup["name"] == "项目集副本"
    assert dup["strategy"] == got_cp["strategy"] and dup["origin"]["mode"] == "copied"
    assert {x["id"] for x in api.get(ps_base).json()} == {pcs["id"], cp["id"], dup["id"]}

    # 删掉项目集全部方案 → 回到继承团队默认（source=TEAM）
    assert api.delete(f"{ps_base}/{dup['id']}").status_code == 200
    assert api.delete(f"{ps_base}/{pcs['id']}").status_code == 200
    # cp 是唯一（默认）方案 → 允许删（删完回落团队）
    assert api.delete(f"{ps_base}/{cp['id']}").status_code == 200
    assert api.get(ps_base).json() == []
    pd3 = api.get(f"{ps_base}:default").json()
    assert pd3["source"] == "TEAM" and pd3["scheme"]["id"] == s["id"]
    # 团队默认还在 → 项目集继续回落
    assert api.get(team_default).json()["scheme"]["id"] == s["id"]

    # 未知 psid / 跨 team / 跨作用域仍 404
    assert api.get(f"/teams/{TEAM}/project-sets/nope/font-schemes").status_code == 404
    assert api.get(f"/teams/other-team/project-sets/{PS}/font-schemes").status_code == 404
    assert api.post(f"/teams/{TEAM}/project-sets/nope/font-schemes", json={"name": "x"}).status_code == 404


def test_font_scheme_project_set_column_and_scoped_default_index(api: Api, app):
    """task-262：旧库自动补 project_set_id；默认唯一索引按 (team, project_set_id) 作用域。"""
    db = app.state.db
    cols = {row[1] for row in db.conn.execute("PRAGMA table_info(font_scheme)").fetchall()}
    assert "project_set_id" in cols
    indexes = {row[1] for row in db.conn.execute("PRAGMA index_list(font_scheme)").fetchall()}
    assert "idx_font_scheme_scope_default" in indexes
    assert "idx_font_scheme_one_default" not in indexes


# ===========================================================================
# 10. 字体目录设置（task-192：全部地址默认=系统字体文件夹 + 原文字体文件夹 + 替换字体文件夹）
# ===========================================================================
def test_font_directory_three_scopes_defaults_put_legacy_and_persist(tmp_path: Path, monkeypatch):
    import moeflow_client.api.local_fonts as lf

    system_dir = os.path.abspath(str(tmp_path / "system-fonts"))
    # B-64 修复：默认「全部地址」还会扫当前用户字体目录 → 指向不存在的临时目录（不受本机用户字体影响）
    user_dir = os.path.abspath(str(tmp_path / "user-fonts-missing"))
    monkeypatch.setattr(lf, "_system_font_dir", lambda: system_dir)
    monkeypatch.setattr(lf, "_user_font_dir", lambda: user_dir)
    real_probe_writable = lf._probe_writable
    ws = tmp_path / "fontdir-ws"
    app1 = create_app(data_dir=ws)
    api1 = Api(app1)
    custom_all = str(tmp_path / "persist-all")
    custom_orig = str(tmp_path / "persist-orig")
    try:
        # ---- 默认：全部地址 = 系统字体文件夹；原/替换留空 = 跟随全部地址
        r = api1.get("/client/font-directory")
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["version"] == 2 and d["system_font_dir"] == system_dir
        # B-64 修复：默认 all 可含 [系统, 当前用户] 两 root；用户目录不存在 → 只系统目录
        assert d["user_font_dir"] == user_dir and d["default_font_dirs"] == [system_dir]
        assert d["all"]["paths"] == [system_dir]
        assert d["original"]["paths"] == [system_dir] and d["replacement"]["paths"] == [system_dir]
        assert d["all"]["path"] == d["all"]["absolute_path"] == d["all"]["default_path"] == system_dir
        assert d["all"]["configured_path"] == "" and d["all"]["is_default"] is True
        assert d["all"]["source"] == "system_default" and d["all"]["following_all"] is False
        assert d["all"]["exists"] is False and d["all"]["writable"] is False and d["all"]["message"] == ""
        for scope in ("original", "replacement"):
            s = d[scope]
            assert s["path"] == s["absolute_path"] == s["default_path"] == system_dir
            assert s["configured_path"] == "" and s["is_default"] is True
            assert s["following_all"] is True and s["source"] == "follow_all"
            assert s["exists"] is False and s["writable"] is False
        # 旧字段兼容：顶层 == all（「全部地址」）
        assert d["path"] == d["absolute_path"] == d["default_path"] == system_dir
        assert d["configured_path"] == "" and d["is_default"] is True and d["exists"] is False
        # GET 只读：不创建系统字体目录
        assert not os.path.exists(system_dir)

        # ---- 只设「原文字体文件夹」（相对 data-dir）：自动创建 + 可写探测；其它地址不动
        rel = "my-fonts"
        saved = api1.put("/client/font-directory", json={"original_path": f"  {rel}  "})
        assert saved.status_code == 200, saved.text
        sb = saved.json()
        expected = os.path.abspath(str(Path(ws) / rel))
        assert sb["original"]["path"] == expected and sb["original"]["configured_path"] == expected
        assert sb["original"]["is_default"] is False and sb["original"]["following_all"] is False
        assert sb["original"]["source"] == "custom"
        assert sb["original"]["exists"] is True and sb["original"]["writable"] is True
        assert (Path(ws) / rel).is_dir()
        assert sb["all"]["is_default"] is True and sb["replacement"]["following_all"] is True
        assert sb["message"] == "字体目录已保存"

        # ---- 只设「全部地址」：不传的 original 保留；replacement（跟随）跟着新 all 走
        all_dir = str(tmp_path / "abs-fonts" / "nested")
        sa = api1.put("/client/font-directory", json={"all_path": all_dir})
        assert sa.status_code == 200, sa.text
        saj = sa.json()
        assert saj["all"]["path"] == all_dir and saj["all"]["configured_path"] == all_dir
        assert saj["all"]["is_default"] is False and saj["all"]["source"] == "custom"
        assert saj["all"]["exists"] is True and saj["all"]["writable"] is True
        assert (tmp_path / "abs-fonts" / "nested").is_dir()
        assert saj["original"]["path"] == expected  # 不传的字段保留
        assert saj["replacement"]["path"] == all_dir and saj["replacement"]["configured_path"] == ""
        assert saj["replacement"]["following_all"] is True and saj["replacement"]["is_default"] is True

        # ---- 分别设置「替换字体文件夹」；再设成与全部地址相同 → 归为跟随全部
        repl_dir = str(tmp_path / "repl-fonts")
        sr1 = api1.put("/client/font-directory", json={"replacement_path": repl_dir})
        assert sr1.status_code == 200 and sr1.json()["replacement"]["path"] == repl_dir
        assert sr1.json()["replacement"]["following_all"] is False and sr1.json()["replacement"]["source"] == "custom"
        sr2 = api1.put("/client/font-directory", json={"replacement_path": all_dir})
        assert sr2.status_code == 200 and sr2.json()["replacement"]["configured_path"] == ""
        assert sr2.json()["replacement"]["following_all"] is True and sr2.json()["replacement"]["path"] == all_dir

        # ---- 系统字体文件夹（只读）也可作为原/替换目录（读取字体不需要可写）
        monkeypatch.setattr(lf, "_probe_writable", lambda path: False)
        os.makedirs(system_dir, exist_ok=True)
        ssys = api1.put("/client/font-directory", json={"original_path": system_dir})
        assert ssys.status_code == 200, ssys.text
        assert ssys.json()["original"]["path"] == system_dir
        assert ssys.json()["original"]["configured_path"] == system_dir
        assert ssys.json()["original"]["exists"] is True and ssys.json()["original"]["writable"] is False
        # 「全部地址」直接填系统字体目录 = 恢复默认 all（不要求可写、不写自定义）
        sdef = api1.put("/client/font-directory", json={"all_path": system_dir})
        assert sdef.status_code == 200, sdef.text
        assert sdef.json()["all"]["is_default"] is True and sdef.json()["all"]["configured_path"] == ""
        assert sdef.json()["all"]["source"] == "system_default"
        # all 变了之后：原来等于 all（系统字体目录）的 original 自动归为跟随全部
        assert sdef.json()["original"]["following_all"] is True
        assert sdef.json()["original"]["configured_path"] == ""
        monkeypatch.setattr(lf, "_probe_writable", real_probe_writable)

        # ---- 非法输入：422 同旧；失败不应改掉已保存的目录
        before = api1.get("/client/font-directory").json()
        fpath = tmp_path / "a-file.txt"
        fpath.write_text("x", encoding="utf-8")
        bad = api1.put("/client/font-directory", json={"original_path": str(fpath)})
        assert bad.status_code == 422 and bad.json()["code"] == "FONT_DIRECTORY_INVALID"
        assert bad.json().get("scope") == "original" and bad.json().get("field") == "original_path"
        assert api1.put("/client/font-directory", json={"replacement_path": "C:\\x\x00y"}).status_code == 422
        long_path = "C:\\" + ("a" * 1001)
        assert api1.put("/client/font-directory", json={"all_path": long_path}).status_code == 422
        assert api1.put("/client/font-directory", json={"all_path": 123}).status_code == 422
        impossible = api1.put("/client/font-directory", json={"original_path": "Z:\\moeflow-no-such-drive-164\\fonts"})
        assert impossible.status_code == 422 and impossible.json()["code"] == "FONT_DIRECTORY_INVALID"
        # 不可写（自定义、非系统目录）→ FONT_DIRECTORY_NOT_WRITABLE
        monkeypatch.setattr(lf, "_probe_writable", lambda path: False)
        nw = api1.put("/client/font-directory", json={"original_path": str(tmp_path / "abs-fonts")})
        assert nw.status_code == 422 and nw.json()["code"] == "FONT_DIRECTORY_NOT_WRITABLE"
        monkeypatch.setattr(lf, "_probe_writable", real_probe_writable)
        after_bad = api1.get("/client/font-directory").json()
        assert after_bad["all"]["path"] == before["all"]["path"]
        assert after_bad["original"]["path"] == before["original"]["path"]
        assert after_bad["replacement"]["path"] == before["replacement"]["path"]

        # ---- 兼容旧 `{path}`（= all_path）：设置 + `{path:""}` 只恢复 all（原/替换自定义保留）
        legacy_dir = str(tmp_path / "legacy-fonts")
        sl = api1.put("/client/font-directory", json={"path": legacy_dir})
        assert sl.status_code == 200 and sl.json()["all"]["path"] == legacy_dir
        # 给 original 设一个自定义，再 `{path:""}`：只 all 回默认，original 自定义仍在
        orig_keep = str(tmp_path / "orig-keep")
        assert api1.put("/client/font-directory", json={"original_path": orig_keep}).status_code == 200
        reset = api1.put("/client/font-directory", json={"path": ""})
        assert reset.status_code == 200, reset.text
        rj = reset.json()
        assert rj["all"]["path"] == system_dir and rj["all"]["configured_path"] == ""
        assert rj["all"]["is_default"] is True and rj["path"] == system_dir
        assert rj["original"]["path"] == orig_keep and rj["original"]["following_all"] is False
        assert rj["replacement"]["following_all"] is True
        assert rj["message"] == "字体目录已保存"  # 还有 original 自定义 → 不是「全部恢复默认」
        # 再把 original 清空 + all 空 → 「已恢复默认字体目录」；reset all 会尝试创建系统字体目录
        assert api1.put("/client/font-directory", json={"original_path": ""}).status_code == 200
        reset_all = api1.put("/client/font-directory", json={"all_path": "", "replacement_path": ""})
        assert reset_all.status_code == 200, reset_all.text
        ra = reset_all.json()
        assert ra["all"]["path"] == system_dir and ra["all"]["is_default"] is True
        assert ra["original"]["following_all"] is True and ra["replacement"]["following_all"] is True
        assert ra["message"] == "已恢复默认字体目录"
        assert os.path.isdir(system_dir) and ra["all"]["exists"] is True
        assert ra["all"]["paths"] == [system_dir] and ra["default_font_dirs"] == [system_dir]

        # ---- `{}` = 不改任何设置（只改传入字段）
        again = str(tmp_path / "again-fonts")
        api1.put("/client/font-directory", json={"all_path": again})
        before_noop = api1.get("/client/font-directory").json()
        noop = api1.put("/client/font-directory", json={})
        assert noop.status_code == 200
        assert noop.json()["all"]["path"] == before_noop["all"]["path"] == again
        assert noop.json()["all"]["configured_path"] == again
        assert noop.json()["all"]["message"] == ""

        # ---- 旧 workspace_meta `font_directory` 兼容：旧值视为 all；写新 key 后清旧 key
        app1.state.db.delete_meta(lf._FONT_DIRECTORIES_META_KEY)
        app1.state.db.set_meta(lf._FONT_DIRECTORY_META_KEY, legacy_dir)
        gl = api1.get("/client/font-directory").json()
        assert gl["all"]["path"] == legacy_dir and gl["all"]["configured_path"] == legacy_dir
        assert gl["all"]["is_default"] is False
        assert gl["original"]["following_all"] is True and gl["original"]["path"] == legacy_dir
        migrated_orig = str(tmp_path / "migrated-orig")
        sp = api1.put("/client/font-directory", json={"original_path": migrated_orig})
        assert sp.status_code == 200, sp.text
        assert sp.json()["all"]["path"] == legacy_dir  # 旧 all 保留
        assert app1.state.db.get_meta(lf._FONT_DIRECTORY_META_KEY) in (None, "")
        stored = json.loads(app1.state.db.get_meta(lf._FONT_DIRECTORIES_META_KEY) or "{}")
        assert stored.get("all") == legacy_dir and stored.get("original") == migrated_orig

        # ---- 重启持久化：all + original 自定义；replacement 跟随 all
        assert api1.put(
            "/client/font-directory",
            json={"all_path": custom_all, "original_path": custom_orig, "replacement_path": ""},
        ).status_code == 200
    finally:
        close_app(app1)

    app2 = create_app(data_dir=ws)
    try:
        api2 = Api(app2)
        g = api2.get("/client/font-directory").json()
        assert g["all"]["path"] == custom_all and g["all"]["configured_path"] == custom_all
        assert g["original"]["path"] == custom_orig and g["original"]["configured_path"] == custom_orig
        assert g["replacement"]["following_all"] is True and g["replacement"]["path"] == custom_all
        assert g["exists"] is True and g["writable"] is True  # 顶层 == all
    finally:
        close_app(app2)


# ===========================================================================
# 11. 重启持久化（字体库 + 方案 + 默认）& 项目字体清单仍空
# ===========================================================================
def test_local_fonts_persist_across_restart_and_project_fonts_empty(tmp_path: Path):
    ws = tmp_path / "font-persist-ws"
    app1 = create_app(data_dir=ws)
    api1 = Api(app1)
    try:
        pid = new_project(api1, name="字体持久化项目")["id"]
        f = add_font(api1, "持久化字体", weights=["R"], aliases=["keep"])
        s = create_scheme(
            api1, "持久化方案",
            {"unify": {"gothic": {"enabled": True, "groups": [
                {"target": {"font_id": f["id"], "weight": "R"}, "sources": [{"font_id": f["id"], "weight": ""}]}
            ]}}},
            is_default=True,
        ).json()["scheme"]
        # 项目字体清单仍空（契约：暂不做）
        pf = api1.get(f"/projects/{pid}/fonts")
        assert pf.status_code == 200 and pf.json() == {"fonts": []}
    finally:
        close_app(app1)

    app2 = create_app(data_dir=ws)
    try:
        api2 = Api(app2)
        items = api2.get("/teams/local-team/fonts").json()
        assert len(items) == 1 and items[0]["id"] == f["id"] and items[0]["aliases"] == ["keep"]
        det = api2.get(f"/teams/local-team/font-schemes/{s['id']}").json()["scheme"]
        assert det["name"] == "持久化方案" and det["is_default"] is True and det["version"] == 1
        assert det["strategy"]["unify"]["gothic"]["enabled"] is True
        dflt = api2.get("/teams/local-team/font-schemes:default").json()
        assert dflt["scheme"]["id"] == s["id"] and dflt["source"] == "TEAM"
        rr = api2.get(f"/teams/local-team/font-schemes/{s['id']}/resolve", params={"font_id": f["id"], "weight": "R"}).json()["resolved"]
        assert rr["hit"] is True and rr["matched_by"] == "unify_gothic" and rr["target"]["font_id"] == f["id"]
        # 重启后可继续 CRUD（不重复：再 PUT 同名策略）
        upd = api2.put(f"/teams/local-team/font-schemes/{s['id']}", json={"name": "持久化方案2"})
        assert upd.status_code == 200 and upd.json()["scheme"]["version"] == 2
        assert api2.get(f"/projects/{pid}/fonts").json() == {"fonts": []}
    finally:
        close_app(app2)
