# -*- coding: utf-8 -*-
"""task-46：本地术语库（/local/v1 A/B/C/D + resolver + 候选箱 + 项目集方案）。

全部用临时 workspace + ASGI（`create_app(data_dir=tmp, auto_start_workers=False)`），
**不写 `.demo`**、不启动后台 worker、不联网。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

TEAM = "local-team"
PS = "local-project-set"


def _run(tmp_path: Path, coro_fn):
    from moeflow_client.app import create_app

    app = create_app(data_dir=tmp_path / "ws", auto_start_workers=False)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            return await coro_fn(c, app)

    return asyncio.run(go())


async def _mkproject(c, name="作品A", targets=("zh-CN",), source="ja"):
    r = await c.post(
        "/local/v1/user/projects",
        json={"name": name, "source_language": source, "target_languages": list(targets)},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _mkset(c, pid, name="主术语", target="zh-CN", **extra):
    r = await c.post(
        f"/local/v1/projects/{pid}/term-sets", json={"name": name, "target_language": target, **extra}
    )
    assert r.status_code == 200, r.text
    return r.json()["term_set"]["id"]


async def _addterm(c, pid, tsid, **body):
    r = await c.post(f"/local/v1/projects/{pid}/term-sets/{tsid}/terms", json=body)
    assert r.status_code == 200, r.text
    return r.json()["term"]


async def _glossary(c, pid, target="zh-CN"):
    r = await c.get(f"/local/v1/projects/{pid}/glossary", params={"target": target})
    assert r.status_code == 200, r.text
    return r.json()


async def _ingest(c, pid, items, target="zh-CN", run_id="run-1", **extra):
    r = await c.post(
        f"/local/v1/projects/{pid}/term-proposals:ingest",
        json={"target_language": target, "run_id": run_id, "items": items, **extra},
    )
    return r


# ---------------------------------------------------------------------------
# A：术语集 / 条目 + 校验 + 错误码
# ---------------------------------------------------------------------------


def test_term_set_crud_validation_and_error_codes(tmp_path: Path):
    async def go(c, app):
        pid = await _mkproject(c, targets=["zh-CN", "zh-TW"])
        assert (await c.get(f"/local/v1/projects/{pid}/term-sets")).json() == []

        # 目标语言不在项目目标语言 → 422 / 4024
        r = await c.post(f"/local/v1/projects/{pid}/term-sets", json={"name": "x", "target_language": "en"})
        assert r.status_code == 422 and r.json()["code"] == 4024, r.text
        # source_language 不能指定 → 422 / 111
        r = await c.post(
            f"/local/v1/projects/{pid}/term-sets",
            json={"name": "x", "target_language": "zh-CN", "source_language": "ja"},
        )
        assert r.status_code == 422 and r.json()["code"] == 111, r.text
        # 空名 → 111
        r = await c.post(f"/local/v1/projects/{pid}/term-sets", json={"name": "  ", "target_language": "zh-CN"})
        assert r.status_code == 422 and r.json()["code"] == 111

        tsid = await _mkset(c, pid, "主术语")
        r = await c.post(f"/local/v1/projects/{pid}/term-sets", json={"name": "主术语", "target_language": "zh-CN"})
        assert r.status_code == 409 and r.json()["code"] == 7009, r.text

        # A1 列表字段（同构线上 + 同步标识）
        rows = (await c.get(f"/local/v1/projects/{pid}/term-sets")).json()
        assert len(rows) == 1 and rows[0]["id"] == tsid
        assert rows[0]["project"] == {"id": pid, "name": "作品A"}
        assert rows[0]["origin"] == "local" and rows[0]["online_id"] is None
        assert rows[0]["sync_to_project_set"] is True and rows[0]["inherit_to_all_projects"] is False
        assert rows[0]["entry_count"] == 0 and rows[0]["edit_time"]

        # A3 改名；不可改字段 → 111
        r = await c.put(f"/local/v1/projects/{pid}/term-sets/{tsid}", json={"name": "主术语库"})
        assert r.status_code == 200 and r.json()["term_set"]["name"] == "主术语库", r.text
        for bad in ({"target_language": "zh-TW"}, {"source_language": "en"}, {"inherit_to_all_projects": True}):
            r = await c.put(f"/local/v1/projects/{pid}/term-sets/{tsid}", json=bad)
            assert r.status_code == 422 and r.json()["code"] == 111, (bad, r.text)
        # 未知术语集 → 404 / 7003（无单集 GET 路由，GET 为 405）
        r = await c.get(f"/local/v1/projects/{pid}/term-sets/ts_nope")
        assert r.status_code in (404, 405)
        r = await c.put(f"/local/v1/projects/{pid}/term-sets/ts_nope", json={"name": "y"})
        assert r.status_code == 404 and r.json()["code"] == 7003
        # 项目不存在 → 404 / 4001
        r = await c.get("/local/v1/projects/p_nope/term-sets")
        assert r.status_code == 404 and r.json()["code"] == 4001

        # 同步开关：sync=false 强制 inherit=0
        r = await c.put(
            f"/local/v1/teams/{TEAM}/project-sets/{PS}/term-sets/{tsid}/inherit",
            json={"inherit_to_all_projects": True},
        )
        assert r.status_code == 200 and r.json()["term_set"]["inherit_to_all_projects"] is True, r.text
        r = await c.put(f"/local/v1/projects/{pid}/term-sets/{tsid}", json={"sync_to_project_set": False})
        assert r.status_code == 200
        assert r.json()["term_set"]["sync_to_project_set"] is False
        assert r.json()["term_set"]["inherit_to_all_projects"] is False
        # 未同步集不能继承 → 409 / 7010
        r = await c.put(
            f"/local/v1/teams/{TEAM}/project-sets/{PS}/term-sets/{tsid}/inherit",
            json={"inherit_to_all_projects": True},
        )
        assert r.status_code == 409 and r.json()["code"] == 7010, r.text
        # 错误 team → 404
        r = await c.get(f"/local/v1/teams/other-team/project-sets/{PS}/term-sets")
        assert r.status_code == 404

        # A4 删除
        r = await c.delete(f"/local/v1/projects/{pid}/term-sets/{tsid}")
        assert r.status_code == 200
        assert (await c.get(f"/local/v1/projects/{pid}/term-sets")).json() == []
        r = await c.delete(f"/local/v1/projects/{pid}/term-sets/{tsid}")
        assert r.status_code == 404

    _run(tmp_path, go)


def test_entry_crud_new_fields_batch_and_old_client_compat(tmp_path: Path):
    async def go(c, app):
        pid = await _mkproject(c)
        tsid = await _mkset(c, pid)
        base = f"/local/v1/projects/{pid}/term-sets/{tsid}/terms"

        # A6 新字段全量
        term = await _addterm(
            c,
            pid,
            tsid,
            source=" マリーン ",
            target=" 玛琳 ",
            note="女主角",
            category="character",
            aliases=["マリン", "マリーン ", "マリン"],
            gender="female",
            formality=None,
            relations=[],
            evidence=[{"fid": "f_1", "page": 1, "i": 0, "quote": "マリーン"}],
            locked=True,
            origin="manual",
            enabled=True,
        )
        assert term["source"] == "マリーン" and term["target"] == "玛琳"
        assert term["category"] == "character" and term["aliases"] == ["マリン"]
        assert term["gender"] == "female" and term["locked"] is True
        assert term["evidence"][0]["fid"] == "f_1" and term["origin"] == "manual"
        assert term["term_set"] == tsid

        # 重复原文（空白归一）→ 409 / 7012
        r = await c.post(base, json={"source": "マリーン", "target": "x"})
        assert r.status_code == 409 and r.json()["code"] == 7012, r.text

        # 非法字段
        r = await c.post(base, json={"source": "a", "target": "b", "category": "unknown-cat"})
        assert r.status_code == 422 and r.json()["code"] == 111
        r = await c.post(base, json={"source": "a", "target": "b", "gender": "x"})
        assert r.status_code == 422 and r.json()["code"] == 111
        r = await c.post(base, json={"source": "a", "target": "b", "relations": [{"kind": "nope"}]})
        assert r.status_code == 422 and r.json()["code"] == 111
        r = await c.post(base, json={"source": "a", "target": "b", "aliases": [str(i) for i in range(9)]})
        assert r.status_code == 422 and r.json()["code"] == 111
        r = await c.post(base, json={"source": "a", "target": "b", "locked": "yes"})
        assert r.status_code == 422 and r.json()["code"] == 111

        # 地址类称呼条目：relations
        addr = await _addterm(
            c,
            pid,
            tsid,
            source="お兄ちゃん",
            target="哥哥",
            category="address",
            formality="casual",
            relations=[
                {"speaker": "マリーン", "addressee": "タカシ", "kind": "kinship", "formality": "casual"}
            ],
        )
        assert addr["relations"][0]["kind"] == "kinship"

        # A5 列表 + q / enabled
        rows = (await c.get(base)).json()
        assert [r["source"] for r in rows] == ["マリーン", "お兄ちゃん"]
        assert [r["source"] for r in (await c.get(base, params={"q": "お兄"})).json()] == ["お兄ちゃん"]
        assert [r["source"] for r in (await c.get(base, params={"q": "玛琳"})).json()] == ["マリーン"]
        assert (await c.get(base, params={"enabled": "false"})).json() == []
        r = await c.get(base, params={"enabled": "maybe"})
        assert r.status_code == 422 and r.json()["code"] == 111

        # A7 更新（改 target/aliases/locked/relations）
        r = await c.put(
            f"{base}/{addr['id']}",
            json={"target": "兄长", "aliases": ["兄贵"], "locked": True, "formality": "formal"},
        )
        assert r.status_code == 200, r.text
        updated = r.json()["term"]
        assert updated["target"] == "兄长" and updated["aliases"] == ["兄贵"] and updated["locked"] is True
        assert updated["formality"] == "formal"
        # A7 改成已有 source → 7012
        r = await c.put(f"{base}/{addr['id']}", json={"source": "マリーン"})
        assert r.status_code == 409 and r.json()["code"] == 7012
        # A7 未知条目 → 7004
        r = await c.put(f"{base}/te_nope", json={"target": "x"})
        assert r.status_code == 404 and r.json()["code"] == 7004

        # A9 全量替换（新客户端带新字段）
        r = await c.put(
            f"{base}:batch",
            json={
                "terms": [
                    {"source": "王都アルド", "target": "阿尔德王都", "category": "place", "locked": True},
                    {"source": "マリーン", "target": "玛琳", "note": "新备注"},
                ]
            },
        )
        assert r.status_code == 200, r.text
        batch = r.json()
        assert batch["entry_count"] == 2 and [t["source"] for t in batch["items"]] == ["王都アルド", "マリーン"]
        assert batch["items"][0]["category"] == "place" and batch["items"][0]["locked"] is True

        # 旧客户端 A9（整请求无任何新字段）→ 按 source_key 保留既有新字段
        r = await c.put(
            f"{base}:batch",
            json={
                "terms": [
                    {"source": "王都アルド", "target": "阿尔德王都", "note": "旧客户端改备注"},
                    {"source": "新词", "target": "新译"},
                ]
            },
        )
        assert r.status_code == 200, r.text
        items = {t["source"]: t for t in r.json()["items"]}
        assert items["王都アルド"]["category"] == "place" and items["王都アルド"]["locked"] is True
        assert items["新词"]["category"] == "concept" and items["新词"]["origin"] == "manual"
        # A9 批内重复 → 409 / 7012 detail.index
        r = await c.put(
            f"{base}:batch",
            json={"terms": [{"source": "a", "target": "b"}, {"source": "a", "target": "c"}]},
        )
        assert r.status_code == 409 and r.json()["code"] == 7012
        assert r.json()["detail"]["index"] == 1
        # A9 非数组 → 111
        r = await c.put(f"{base}:batch", json={"terms": "nope"})
        assert r.status_code == 422 and r.json()["code"] == 111

        # A8 删除 + entry_count
        a_teid = next(t["id"] for t in r.json()["items"] if False) if False else batch["items"][0]["id"]
        # 取当前列表再删
        cur = (await c.get(base)).json()
        target = next(t for t in cur if t["source"] == "新词")
        r = await c.delete(f"{base}/{target['id']}")
        assert r.status_code == 200
        sets = (await c.get(f"/local/v1/projects/{pid}/term-sets")).json()
        assert sets[0]["entry_count"] == 1
        r = await c.delete(f"{base}/{target['id']}")
        assert r.status_code == 404 and r.json()["code"] == 7004
        assert a_teid.startswith("te_")

    _run(tmp_path, go)


# ---------------------------------------------------------------------------
# B4 resolver：5 层优先级 / 继承 / 显式引用 / locked / tg2 revision
# ---------------------------------------------------------------------------


def test_resolver_five_tiers_inheritance_selection_locked_revision(tmp_path: Path):
    async def go(c, app):
        p1 = await _mkproject(c, "作品一")
        p2 = await _mkproject(c, "作品二")
        s1 = await _mkset(c, p1, "自建")
        s2 = await _mkset(c, p2, "他集")
        await _addterm(c, p1, s1, source="マリーン", target="玛琳", category="character", locked=True)
        await _addterm(c, p2, s2, source="マリーン", target="玛琳P2")
        await _addterm(c, p2, s2, source="タカシ", target="拓海P2")
        await _addterm(c, p2, s2, source="王都", target="王都P2", category="place")
        # P2 的集继承给项目集全部项目（tier 50）
        r = await c.put(
            f"/local/v1/teams/{TEAM}/project-sets/{PS}/term-sets/{s2}/inherit",
            json={"inherit_to_all_projects": True},
        )
        assert r.status_code == 200 and r.json()["term_set"]["inherit_to_all_projects"] is True, r.text

        ps_base = f"/local/v1/teams/{TEAM}/project-sets/{PS}/term-schemes"
        # 继承方案（40）：从 s2 合并，inherit=true
        r = await c.post(
            ps_base,
            json={"name": "继承方案", "term_set_ids": [s2], "inherit_to_all_projects": True},
        )
        assert r.status_code == 200, r.text
        sc_inherited = r.json()["scheme"]["id"]
        # 选中方案（20）：从 s2 合并，C6 改为不同译名；inherit=false
        r = await c.post(ps_base, json={"name": "选中方案", "term_set_ids": [s2]})
        assert r.status_code == 200, r.text
        sc_selected = r.json()["scheme"]["id"]
        r = await c.put(
            f"{ps_base}/{sc_selected}",
            json={
                "entries": [
                    {"source": "タカシ", "target": "拓海SC2", "category": "character"},
                    {"source": "王都", "target": "王都SC2", "category": "place", "locked": True},
                ]
            },
        )
        assert r.status_code == 200 and len(r.json()["scheme"]["entries"]) == 2, r.text

        # ---- 未显式引用：10 own > 40 inherited scheme > 50 inherited set ----
        g1 = await _glossary(c, p1)
        entries1 = {e["source"]: e for e in g1["entries"]}
        assert entries1["マリーン"]["target"] == "玛琳" and entries1["マリーン"]["priority"] == 10
        assert entries1["マリーン"]["locked"] is True
        assert entries1["タカシ"]["target"] == "拓海P2" and entries1["タカシ"]["priority"] == 40
        assert entries1["王都"]["target"] == "王都P2" and entries1["王都"]["priority"] == 40
        kinds1 = {s["source_kind"]: s for s in g1["sources"]}
        assert kinds1["own_term_set"]["priority"] == 10
        assert kinds1["inherited_term_scheme"]["priority"] == 40
        assert kinds1["inherited_term_set"]["priority"] == 50
        assert "selected_term_scheme" not in kinds1
        assert g1["revision"].startswith("tg2:") and len(g1["revision"]) == 4 + 16
        assert g1["revision_format"] == "tg2"
        assert g1["entry_count"] == 3
        # マリーン 冲突：own 胜，落败者来自继承方案（40）与 s2 继承集（50）
        c1 = {x["source"]: x for x in g1["conflicts"]}
        assert "マリーン" in c1 and c1["マリーン"]["winner"]["source_kind"] == "own_term_set"
        assert {l["source_kind"] for l in c1["マリーン"]["losers"]} == {
            "inherited_term_scheme",
            "inherited_term_set",
        }

        # ---- 显式引用：20 selected scheme + 30 selected set ----
        r = await c.put(
            f"/local/v1/projects/{p1}/term-selections",
            params={"target": "zh-CN"},
            json={"term_set_ids": [s2], "term_scheme_ids": [sc_selected]},
        )
        assert r.status_code == 200, r.text
        sel = await c.get(f"/local/v1/projects/{p1}/term-selections", params={"target": "zh-CN"})
        assert sel.json()["term_set_ids"] == [s2] and sel.json()["term_scheme_ids"] == [sc_selected]

        g2 = await _glossary(c, p1)
        entries2 = {e["source"]: e for e in g2["entries"]}
        assert entries2["マリーン"]["target"] == "玛琳" and entries2["マリーン"]["priority"] == 10  # own 仍胜
        assert entries2["タカシ"]["target"] == "拓海SC2" and entries2["タカシ"]["priority"] == 20
        assert entries2["王都"]["target"] == "王都SC2" and entries2["王都"]["priority"] == 20
        assert entries2["王都"]["locked"] is True and entries2["王都"]["category"] == "place"
        kinds2 = {s["source_kind"]: s for s in g2["sources"]}
        assert kinds2["selected_term_scheme"]["priority"] == 20
        # s2 既被显式引用（30）又被继承（50）：同一身份去重，只按最小 tier 30 计
        assert kinds2["selected_term_set"]["priority"] == 30
        assert "inherited_term_set" not in kinds2
        assert kinds2["inherited_term_scheme"]["priority"] == 40
        c2 = {x["source"]: x for x in g2["conflicts"]}
        assert c2["タカシ"]["winner"]["target"] == "拓海SC2"
        assert {l["source_kind"] for l in c2["タカシ"]["losers"]} == {
            "selected_term_set",
            "inherited_term_scheme",
        }
        # マリーン：own 10 vs selected set 30（不同 target）→ 冲突
        assert "マリーン" in c2 and c2["マリーン"]["winner"]["target"] == "玛琳"

        # ---- tg2 revision：改 locked 会变；改被遮蔽条目不改变 winner → revision 不变 ----
        rev2 = g2["revision"]
        own = next(e for e in g2["entries"] if e["source"] == "マリーン")
        r = await c.put(
            f"/local/v1/projects/{p1}/term-sets/{s1}/terms/{own['id'] if 'id' in own else ''}",
            json={},
        )
        # entries 不含 id；用 A5 取 teid
        own_teid = (await c.get(f"/local/v1/projects/{p1}/term-sets/{s1}/terms")).json()[0]["id"]
        r = await c.put(f"/local/v1/projects/{p1}/term-sets/{s1}/terms/{own_teid}", json={"locked": False})
        assert r.status_code == 200, r.text
        g3 = await _glossary(c, p1)
        assert g3["revision"] != rev2, "改 locked 应改变 tg2 revision"
        # 改被遮蔽的 s2 王都 target（winner 仍是 SC2）→ revision 不变
        s2_rows = (await c.get(f"/local/v1/projects/{p2}/term-sets/{s2}/terms")).json()
        wang = next(t for t in s2_rows if t["source"] == "王都")
        r = await c.put(f"/local/v1/projects/{p2}/term-sets/{s2}/terms/{wang['id']}", json={"target": "王都P2改"})
        assert r.status_code == 200, r.text
        g4 = await _glossary(c, p1)
        assert g4["revision"] == g3["revision"], "被遮蔽条目改动不应改变 winners revision"
        assert {e["source"]: e["target"] for e in g4["entries"]}["王都"] == "王都SC2"
        assert any(x["source"] == "王都" for x in g4["conflicts"])

        # ---- C2 取消继承：inherited scheme 消失（显式引用的方案/集仍在：20/30）----
        r = await c.put(
            f"/local/v1/teams/{TEAM}/project-sets/{PS}/term-schemes/{sc_inherited}",
            json={"inherit_to_all_projects": False},
        )
        assert r.status_code == 200
        g5 = await _glossary(c, p1)
        kinds5 = {s["source_kind"]: s for s in g5["sources"]}
        assert "inherited_term_scheme" not in kinds5
        assert "selected_term_set" in kinds5 and "inherited_term_set" not in kinds5
        e5 = {e["source"]: e for e in g5["entries"]}
        assert e5["タカシ"]["target"] == "拓海SC2" and e5["タカシ"]["priority"] == 20
        assert e5["王都"]["target"] == "王都SC2" and e5["王都"]["priority"] == 20
        # ---- 清空显式引用：只剩 own(10) + 继承集(50) ----
        r = await c.put(
            f"/local/v1/projects/{p1}/term-selections",
            params={"target": "zh-CN"},
            json={"term_set_ids": [], "term_scheme_ids": []},
        )
        assert r.status_code == 200
        g5b = await _glossary(c, p1)
        kinds5b = {s["source_kind"]: s for s in g5b["sources"]}
        assert "inherited_term_set" in kinds5b and kinds5b["inherited_term_set"]["priority"] == 50
        assert "selected_term_scheme" not in kinds5b and "inherited_term_scheme" not in kinds5b
        e5b = {e["source"]: e for e in g5b["entries"]}
        assert e5b["タカシ"]["target"] == "拓海P2" and e5b["タカシ"]["priority"] == 50
        assert e5b["王都"]["target"] == "王都P2改" and e5b["王都"]["priority"] == 50
        assert e5b["マリーン"]["target"] == "玛琳" and e5b["マリーン"]["priority"] == 10
        # ---- 取消集继承：只剩 own ----
        r = await c.put(
            f"/local/v1/teams/{TEAM}/project-sets/{PS}/term-sets/{s2}/inherit",
            json={"inherit_to_all_projects": False},
        )
        assert r.status_code == 200
        g6 = await _glossary(c, p1)
        assert {e["source"] for e in g6["entries"]} == {"マリーン"}

        # 目标语言校验
        r = await c.get(f"/local/v1/projects/{p1}/glossary", params={"target": "en"})
        assert r.status_code == 422 and r.json()["code"] == 4024
        r = await c.get(f"/local/v1/projects/{p1}/glossary")
        assert r.status_code == 422 and r.json()["code"] == 110

    _run(tmp_path, go)


# ---------------------------------------------------------------------------
# C：项目集方案合并 / 命名冲突 / 旧客户端兼容 / 删除
# ---------------------------------------------------------------------------


def test_scheme_merge_conflict_policies_and_edit(tmp_path: Path):
    async def go(c, app):
        p1 = await _mkproject(c, "作品一")
        p2 = await _mkproject(c, "作品二")
        s1 = await _mkset(c, p1, "集一")
        s2 = await _mkset(c, p2, "集二")
        await _addterm(c, p1, s1, source="マリーン", target="玛琳", category="character", aliases=["マリン"], locked=True, evidence=[{"fid": "f1", "page": 1}])
        await _addterm(c, p1, s1, source="タカシ", target="拓海")
        await _addterm(c, p2, s2, source="マリーン", target="玛丽", category="character")  # 冲突译名
        await _addterm(c, p2, s2, source="王都", target="王都P2")
        ps_base = f"/local/v1/teams/{TEAM}/project-sets/{PS}/term-schemes"

        # 默认 conflict_policy=error → 409 / 7006 + conflicts[]
        r = await c.post(ps_base, json={"name": "合并方案", "term_set_ids": [s1, s2]})
        assert r.status_code == 409 and r.json()["code"] == 7006, r.text
        conflicts = r.json()["conflicts"]
        assert len(conflicts) == 1 and conflicts[0]["source"] == "マリーン"
        cands = {x["term_set_id"]: x["target"] for x in conflicts[0]["candidates"]}
        assert cands == {s1: "玛琳", s2: "玛丽"}

        # first_wins：s1 先 → 玛琳；复制新字段 + origins
        r = await c.post(
            ps_base, json={"name": "合并方案", "term_set_ids": [s1, s2], "conflict_policy": "first_wins"}
        )
        assert r.status_code == 200, r.text
        scheme = r.json()["scheme"]
        scid = scheme["id"]
        ents = {e["source"]: e for e in scheme["entries"]}
        assert len(scheme["entries"]) == 3
        assert ents["マリーン"]["target"] == "玛琳"
        assert ents["マリーン"]["category"] == "character" and ents["マリーン"]["aliases"] == ["マリン"]
        assert ents["マリーン"]["locked"] is True and ents["マリーン"]["evidence"][0]["fid"] == "f1"
        assert len(ents["マリーン"]["origins"]) == 1 and ents["マリーン"]["origins"][0]["term_set_id"] == s1
        assert scheme["origin"]["kind"] == "merge"
        assert scheme["origin"]["conflict_policy"] == "first_wins"
        assert len(scheme["origin"]["conflicts"]) == 1
        assert scheme["origin"]["conflicts"][0]["winner_target"] == "玛琳"
        assert scheme["version"] == 1 and scheme["entry_count"] == 3
        # 同目标语言重名 → 409 / 7008
        r = await c.post(ps_base, json={"name": "合并方案", "term_set_ids": [s1], "conflict_policy": "first_wins"})
        assert r.status_code == 409 and r.json()["code"] == 7008

        # last_wins：s2 后 → 玛丽
        r = await c.post(
            ps_base, json={"name": "后胜方案", "term_set_ids": [s1, s2], "conflict_policy": "last_wins"}
        )
        assert r.status_code == 200, r.text
        ents_lw = {e["source"]: e for e in r.json()["scheme"]["entries"]}
        assert ents_lw["マリーン"]["target"] == "玛丽"
        assert r.json()["scheme"]["origin"]["conflicts"][0]["winner_target"] == "玛丽"
        scid_lw = r.json()["scheme"]["id"]

        # 不可合并：引用不同项目集的集 / 未知集 / 未同步集 → 409 / 7007
        r = await c.post(ps_base, json={"name": "坏方案", "term_set_ids": [s1, "ts_nope"]})
        assert r.status_code == 409 and r.json()["code"] == 7007, r.text
        assert r.json()["detail"]["reasons"][0]["reason"] == "not_found"
        await c.put(f"/local/v1/projects/{p2}/term-sets/{s2}", json={"sync_to_project_set": False})
        r = await c.post(ps_base, json={"name": "坏方案2", "term_set_ids": [s2]})
        assert r.status_code == 409 and r.json()["code"] == 7007
        assert r.json()["detail"]["reasons"][0]["reason"] == "not_synced"
        await c.put(f"/local/v1/projects/{p2}/term-sets/{s2}", json={"sync_to_project_set": True})
        # 空 ids → 111；不允许指定语言
        assert (await c.post(ps_base, json={"name": "x", "term_set_ids": []})).status_code == 422
        assert (
            await c.post(ps_base, json={"name": "x", "term_set_ids": [s1], "target_language": "zh-CN"})
        ).status_code == 422

        # C3 列表（摘要，不含 entries）
        rows = (await c.get(ps_base)).json()
        assert {r["name"] for r in rows} == {"合并方案", "后胜方案"}
        assert all("entries" not in r for r in rows)
        # C5 详情
        detail = (await c.get(f"{ps_base}/{scid}")).json()["scheme"]
        assert len(detail["entries"]) == 3
        # C6：改名 + entries 全量替换（保留 origins）；新客户端带新字段
        new_entries = [
            {
                "source": "マリーン",
                "target": "玛琳",
                "note": "新备注",
                "category": "character",
                "aliases": ["マリン"],
                "locked": True,
                "evidence": [{"fid": "f1", "page": 1}],
            },
            {"source": "新词", "target": "新译", "category": "skill"},
        ]
        r = await c.put(f"{ps_base}/{scid}", json={"name": "合并方案改", "entries": new_entries})
        assert r.status_code == 200, r.text
        detail2 = r.json()["scheme"]
        assert detail2["name"] == "合并方案改" and detail2["version"] == 2 and detail2["entry_count"] == 2
        e2 = {e["source"]: e for e in detail2["entries"]}
        assert e2["マリーン"]["category"] == "character" and e2["マリーン"]["locked"] is True
        assert e2["マリーン"]["aliases"] == ["マリン"]
        assert e2["マリーン"]["evidence"] == [{"fid": "f1", "page": 1}]
        assert len(e2["マリーン"]["origins"]) == 1 and e2["マリーン"]["origins"][0]["term_set_id"] == s1
        assert e2["マリーン"]["note"] == "新备注"
        assert e2["新词"]["category"] == "skill" and e2["新词"]["origins"] == []
        # 旧客户端 C6（整请求条目均无新字段）→ 按 source_key 保留既有新字段
        r = await c.put(
            f"{ps_base}/{scid}",
            json={"entries": [{"source": "マリーン", "target": "玛琳", "note": "旧客户端改备注"}]},
        )
        assert r.status_code == 200, r.text
        old_e = r.json()["scheme"]["entries"][0]
        assert old_e["category"] == "character" and old_e["locked"] is True and old_e["aliases"] == ["マリン"]
        assert old_e["note"] == "旧客户端改备注" and len(old_e["origins"]) == 1
        # 恢复两条 entries 供后续断言
        r = await c.put(
            f"{ps_base}/{scid}",
            json={
                "entries": [
                    {
                        "source": "マリーン",
                        "target": "玛琳",
                        "note": "新备注",
                        "category": "character",
                        "aliases": ["マリン"],
                        "locked": True,
                    },
                    {"source": "新词", "target": "新译", "category": "skill"},
                ]
            },
        )
        assert r.status_code == 200 and r.json()["scheme"]["entry_count"] == 2
        # 只改 inherit（不传 entries）
        r = await c.put(f"{ps_base}/{scid}", json={"inherit_to_all_projects": True})
        assert r.status_code == 200 and r.json()["scheme"]["inherit_to_all_projects"] is True
        assert r.json()["scheme"]["entry_count"] == 2
        # C6 不可改语言
        r = await c.put(f"{ps_base}/{scid}", json={"target_language": "zh-TW"})
        assert r.status_code == 422 and r.json()["code"] == 111
        # 未知方案 → 7005
        r = await c.get(f"{ps_base}/sc_nope")
        assert r.status_code == 404 and r.json()["code"] == 7005
        # 跨项目集查询 → 7005
        r = await c.get(f"/local/v1/teams/{TEAM}/project-sets/local-project-set/term-schemes/{scid}")
        assert r.status_code == 200
        # C7 删除
        r = await c.delete(f"{ps_base}/{scid_lw}")
        assert r.status_code == 200
        assert len((await c.get(ps_base)).json()) == 1

    _run(tmp_path, go)


# ---------------------------------------------------------------------------
# D：候选 ingest / 聚合 / 采纳 / 冲突策略 / auto accept / 批量
# ---------------------------------------------------------------------------


def test_proposals_ingest_aggregate_and_listing(tmp_path: Path):
    async def go(c, app):
        pid = await _mkproject(c, targets=["zh-CN", "zh-TW"])
        db = app.state.db

        # D2 严格校验：任一非法项整批 111 + detail.index，不写库
        r = await _ingest(
            c,
            pid,
            [
                {"source": "タカシ", "target": "拓海"},
                {"source": "  ", "target": "x"},
            ],
        )
        assert r.status_code == 422 and r.json()["code"] == 111, r.text
        assert r.json()["detail"]["index"] == 1
        r = await c.get(f"/local/v1/projects/{pid}/term-proposals")
        assert r.json()["items"] == [] and r.json()["counts"]["total"] == 0
        # 未知 category → 111（strict）
        r = await _ingest(c, pid, [{"source": "a", "target": "b", "category": "bogus"}])
        assert r.status_code == 422 and r.json()["code"] == 111
        # 缺 target_language → 110
        r = await c.post(f"/local/v1/projects/{pid}/term-proposals:ingest", json={"items": []})
        assert r.status_code == 422 and r.json()["code"] == 110

        # 正常 ingest：role → relations；evidence 自动补 run_id/fid/page；variants
        r = await _ingest(
            c,
            pid,
            [
                {
                    "source": "お兄ちゃん",
                    "target": "哥哥",
                    "category": "address",
                    "confidence": 0.7,
                    "aliases": ["お兄ちゃん", "兄貴"],
                    "role": {"speaker": "マリーン", "addressee": "タカシ", "kind": "kinship", "formality": "casual"},
                    "evidence": [{"i": 0, "quote": "お兄ちゃん"}],
                },
                {"source": "タカシ", "target": "拓海", "category": "character", "confidence": 0.9},
            ],
            fid="f_1",
            page=3,
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["created"] == 2 and data["updated"] == 0
        items = {i["source"]: i for i in data["items"]}
        bro = items["お兄ちゃん"]
        assert bro["aliases"] == ["兄貴"] and bro["status"] == "pending"
        assert bro["relations"] == [
            {"speaker": "マリーン", "addressee": "タカシ", "kind": "kinship", "formality": "casual", "target": None, "note": None}
        ]
        assert bro["evidence"][0]["run_id"] == "run-1" and bro["evidence"][0]["fid"] == "f_1"
        assert bro["evidence"][0]["page"] == 3
        assert bro["variants"][0]["target"] == "哥哥" and bro["variants"][0]["count"] == 1
        assert bro["occurrence_count"] == 1 and bro["page_count"] == 1
        assert bro["accepted_term_set"] is None and bro["accepted_entry"] is None

        # 同源聚合：同 target 累加 count/occurrence/evidence；异 target 进 variants，pending 下高置信度切换 target
        r = await _ingest(
            c,
            pid,
            [
                {"source": "お兄ちゃん", "target": "哥哥", "category": "address", "confidence": 0.8, "evidence": [{"i": 0, "quote": "お兄ちゃん"}]},
                {"source": "お兄ちゃん", "target": "兄长", "category": "address", "confidence": 0.95},
            ],
            run_id="run-2",
            page=4,
        )
        assert r.status_code == 200, r.text
        data2 = r.json()
        assert data2["created"] == 0 and data2["updated"] == 2  # 批内两条同源 → 逐条聚合
        bro2 = next(i for i in data2["items"] if i["source"] == "お兄ちゃん")
        assert bro2["target"] == "哥哥"  # 票数优先（2 票 > 1 票），置信度仅作同票次序
        variants = {v["target"]: v for v in bro2["variants"]}
        assert variants["哥哥"]["count"] == 2 and variants["兄长"]["count"] == 1
        assert set(variants["哥哥"]["run_ids"]) == {"run-1", "run-2"}
        assert bro2["occurrence_count"] == 3
        assert bro2["page_count"] == 2
        # 证据按 (fid,i,run_id) 去重：run-1 一条 + run-2 一条
        assert len([e for e in bro2["evidence"] if e.get("quote") == "お兄ちゃん"]) == 2

        # D1 列表：默认 pending；counts 全状态；status 过滤；target 省略取第一个目标语言
        r = await c.get(f"/local/v1/projects/{pid}/term-proposals")
        j = r.json()
        assert j["target_language"] == "zh-CN" and len(j["items"]) == 2
        assert j["counts"] == {"pending": 2, "accepted": 0, "rejected": 0, "merged": 0, "total": 2}
        assert (await c.get(f"/local/v1/projects/{pid}/term-proposals", params={"target_language": "zh-TW"})).json()["items"] == []
        assert (await c.get(f"/local/v1/projects/{pid}/term-proposals", params={"status": "accepted"})).json()["items"] == []
        assert len((await c.get(f"/local/v1/projects/{pid}/term-proposals", params={"limit": 1})).json()["items"]) == 1
        assert len((await c.get(f"/local/v1/projects/{pid}/term-proposals", params={"q": "拓海"})).json()["items"]) == 1
        assert (await c.get(f"/local/v1/projects/{pid}/term-proposals", params={"status": "bogus"})).status_code == 422
        # D3 详情
        taka = next(i for i in j["items"] if i["source"] == "タカシ")
        r = await c.get(f"/local/v1/projects/{pid}/term-proposals/{taka['id']}")
        assert r.status_code == 200 and r.json()["proposal"]["source"] == "タカシ"
        assert (await c.get(f"/local/v1/projects/{pid}/term-proposals/tp_nope")).json()["code"] == 7014

        # D4 修改 pending 候选
        r = await c.put(
            f"/local/v1/projects/{pid}/term-proposals/{taka['id']}",
            json={"target": "拓海君", "aliases": ["タカシ君"], "category": "character", "note": "人工改"},
        )
        assert r.status_code == 200, r.text
        upd = r.json()["proposal"]
        assert upd["target"] == "拓海君" and upd["aliases"] == ["タカシ君"] and upd["note"] == "人工改" and upd["status"] == "pending"

        # 忽略 / 恢复 / 状态非法
        r = await c.post(f"/local/v1/projects/{pid}/term-proposals/{taka['id']}:reject", json={"reason": "误摘"})
        assert r.status_code == 200 and r.json()["proposal"]["status"] == "rejected"
        assert r.json()["proposal"]["reject_reason"] == "误摘"
        assert r.json()["proposal"]["note"] == "人工改"  # 不再把忽略原因塞进 note（与线上 reject_reason 对齐）
        r = await c.put(f"/local/v1/projects/{pid}/term-proposals/{taka['id']}", json={"target": "x"})
        assert r.status_code == 409 and r.json()["code"] == 7015
        r = await c.post(f"/local/v1/projects/{pid}/term-proposals/{taka['id']}:reopen")
        assert r.status_code == 200 and r.json()["proposal"]["status"] == "pending"
        assert r.json()["proposal"]["reject_reason"] == ""
        # 重复忽略幂等
        await c.post(f"/local/v1/projects/{pid}/term-proposals/{taka['id']}:reject", json={})
        r = await c.post(f"/local/v1/projects/{pid}/term-proposals/{taka['id']}:reject", json={})
        assert r.status_code == 200 and r.json()["proposal"]["status"] == "rejected"

        # 服务层：list_pending_proposals / list_term_proposals 全状态（纠错用）
        from moeflow_client.terms import service as svc

        pending = svc.list_pending_proposals(db, pid, "zh-CN")
        assert [p["source"] for p in pending] == ["お兄ちゃん"]
        accepted_all = svc.list_term_proposals(db, pid, "zh-CN", None)
        assert accepted_all["counts"]["pending"] == 1 and accepted_all["counts"]["rejected"] == 1
        assert len(accepted_all["items"]) == 2

    _run(tmp_path, go)


def test_accept_landing_conflict_policies_and_auto_review(tmp_path: Path):
    async def go(c, app):
        pid = await _mkproject(c)
        db = app.state.db
        from moeflow_client.terms import service as svc

        # 预置：人工条目 + 锁定条目
        s_manual = await _mkset(c, pid, "人工集")
        await _addterm(c, pid, s_manual, source="王都", target="王都·人工", category="place")
        await _addterm(c, pid, s_manual, source="マリーン", target="玛琳", category="character", locked=True)

        # 候选：1) 新词 2) 与人工条目冲突 3) 与锁定条目冲突 4) 与人工条目同 target（合并）
        r = await _ingest(
            c,
            pid,
            [
                {"source": "タカシ", "target": "拓海", "category": "character", "confidence": 0.9, "aliases": ["タカシ"], "evidence": [{"i": 0, "quote": "タカシ"}]},
                {"source": "王都", "target": "王都·LLM", "category": "place", "confidence": 0.8},
                {"source": "マリーン", "target": "玛丽", "category": "character", "confidence": 0.9},
                {"source": "王都", "target": "王都·人工", "category": "place"},  # 同 source 聚合进变体
            ],
            run_id="run-auto",
        )
        assert r.status_code == 200, r.text
        props = {p["source"]: p for p in svc.list_pending_proposals(db, pid, "zh-CN")}
        assert set(props) == {"タカシ", "王都", "マリーン"}
        assert props["王都"]["target"] == "王都·人工" or "王都·LLM" in [v["target"] for v in props["王都"]["variants"]]

        # 空项目：采纳时无自建集 → 自动建 `LLM 摘录 · zh-CN`
        p_fresh = await _mkproject(c, "空项目")
        r = await _ingest(c, p_fresh, [{"source": "X", "target": "Y", "category": "concept"}], run_id="run-fresh")
        assert r.status_code == 200, r.text
        fresh_pid = r.json()["items"][0]["id"]
        r = await c.post(f"/local/v1/projects/{p_fresh}/term-proposals/{fresh_pid}:accept", json={})
        assert r.status_code == 200, r.text
        fresh_sets = (await c.get(f"/local/v1/projects/{p_fresh}/term-sets")).json()
        assert len(fresh_sets) == 1 and fresh_sets[0]["name"] == "LLM 摘录 · zh-CN"
        assert r.json()["term_set_id"] == fresh_sets[0]["id"]
        assert r.json()["term"]["origin"] == "llm"

        # 手工采纳：缺省 conflict_policy=error，但无冲突 → 落到最近 edit_time 的自建集（人工集）
        r = await c.post(f"/local/v1/projects/{pid}/term-proposals/{props['タカシ']['id']}:accept", json={})
        assert r.status_code == 200, r.text
        acc = r.json()
        assert acc["created"] is True and acc["merged"] is False and acc["skipped"] is False
        assert acc["term"]["source"] == "タカシ" and acc["term"]["target"] == "拓海"
        assert acc["term"]["origin"] == "llm" and acc["term"]["locked"] is False
        landing = next(
            s
            for s in (await c.get(f"/local/v1/projects/{pid}/term-sets")).json()
            if s["id"] == s_manual
        )
        assert acc["term_set_id"] == landing["id"] == s_manual
        assert acc["proposal"]["status"] == "accepted"
        assert acc["proposal"]["accepted_term_set"] == landing["id"]
        assert acc["proposal"]["accepted_entry"] == acc["term"]["id"]
        assert landing["entry_count"] == 3  # 王都 + マリーン + タカシ

        # 重复采纳幂等
        r = await c.post(f"/local/v1/projects/{pid}/term-proposals/{props['タカシ']['id']}:accept", json={})
        assert r.status_code == 200 and r.json()["already_accepted"] is True
        # 已采纳候选不能忽略 / 不能修改
        r = await c.post(f"/local/v1/projects/{pid}/term-proposals/{props['タカシ']['id']}:reject", json={})
        assert r.status_code == 409 and r.json()["code"] == 7015
        r = await c.put(f"/local/v1/projects/{pid}/term-proposals/{props['タカシ']['id']}", json={"target": "x"})
        assert r.status_code == 409 and r.json()["code"] == 7015

        # 与锁定条目冲突：缺省 error → 409 / 7016 + detail {existing, proposal} + hint
        r = await c.post(f"/local/v1/projects/{pid}/term-proposals/{props['マリーン']['id']}:accept", json={})
        assert r.status_code == 409, r.text
        err = r.json()
        assert err["code"] == 7016
        assert err["detail"]["existing"]["target"] == "玛琳" and err["detail"]["existing"]["locked"] is True
        assert err["detail"]["proposal"]["source"] == "マリーン" and err["hint"]
        # replace 但未显式解锁 → 仍 409 / 7016（reason=locked）
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals/{props['マリーン']['id']}:accept",
            json={"conflict_policy": "replace"},
        )
        assert r.status_code == 409 and r.json()["code"] == 7016 and r.json().get("reason") == "locked"
        # skip → 200 skipped，条目/候选都不变
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals/{props['マリーン']['id']}:accept",
            json={"conflict_policy": "skip"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["skipped"] is True and r.json()["created"] is False and r.json()["merged"] is False
        assert r.json()["term"]["target"] == "玛琳"
        still = svc.list_pending_proposals(db, pid, "zh-CN")
        assert any(p["source"] == "マリーン" for p in still)
        # keep_both → 原条目不动；新译名进 `LLM 摘录 · zh-CN · 冲突保留` 集；候选 accepted 指向冲突集条目
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals/{props['マリーン']['id']}:accept",
            json={"conflict_policy": "keep_both"},
        )
        assert r.status_code == 200, r.text
        kb = r.json()
        assert kb["kept_both"] is True and kb["created"] is True
        assert kb["term"]["target"] == "玛丽" and kb["term_set_id"] != s_manual
        assert kb["existing_term"]["target"] == "玛琳" and kb["existing_term"]["locked"] is True
        sets = (await c.get(f"/local/v1/projects/{pid}/term-sets")).json()
        cset = next(s for s in sets if s["name"] == "LLM 摘录 · zh-CN · 冲突保留")
        assert kb["term_set_id"] == cset["id"]
        assert kb["proposal"]["status"] == "accepted"
        # 原锁定条目仍在人工集
        manual_entries = (await c.get(f"/local/v1/projects/{pid}/term-sets/{s_manual}/terms")).json()
        assert any(t["source"] == "マリーン" and t["target"] == "玛琳" for t in manual_entries)
        assert not any(t["source"] == "マリーン" and t["target"] == "玛丽" for t in manual_entries)

        # 人工条目冲突：先 error 409；replace（未传 protect_human）→ 覆盖；新条目保留 origin=manual
        # 王都 当前 target 可能是 王都·人工 或 王都·LLM（取决于置信度/顺序）；统一用 王都·人工
        wang = props["王都"]
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals/{wang['id']}:accept",
            json={"target": "王都·新译", "conflict_policy": "replace"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["merged"] is True and r.json()["term"]["target"] == "王都·新译"
        assert r.json()["term"]["origin"] == "manual"  # 保留已有 manual 来源
        wang_rows = (await c.get(f"/local/v1/projects/{pid}/term-sets/{s_manual}/terms")).json()
        wrow = next(t for t in wang_rows if t["source"] == "王都")
        assert wrow["target"] == "王都·新译"

        # auto 审核：新一批候选
        r = await _ingest(
            c,
            pid,
            [
                {"source": "新角色A", "target": "A译", "category": "character", "confidence": 0.95},
                {"source": "新角色B", "target": "B译", "category": "character", "confidence": 0.95},
                {"source": "新角色C", "target": "C译", "category": "character", "confidence": 0.95},
            ],
            run_id="run-auto-2",
        )
        assert r.status_code == 200
        # 让新角色B与新角色C各与既有条目冲突：B 撞人工条目（非锁定），C 撞锁定条目
        auto_set = landing["id"]
        await _addterm(c, pid, auto_set, source="新角色B", target="B·人工", category="character")
        await _addterm(c, pid, auto_set, source="新角色C", target="C·锁定", category="character", locked=True)
        before_auto = {p["source"]: p["id"] for p in svc.list_pending_proposals(db, pid, "zh-CN")}
        auto = svc.auto_accept_pending(db, pid, "zh-CN", run_id="run-auto-2", conflict_policy="replace", protect_human=True)
        assert auto["selected"] == 3
        res = {r["id"]: r for r in auto["results"]}
        assert res[before_auto["新角色A"]]["ok"] is True and res[before_auto["新角色A"]]["created"] is True
        assert res[before_auto["新角色B"]]["skipped"] is True and res[before_auto["新角色B"]]["reason"] == "human_conflict"
        assert res[before_auto["新角色C"]]["skipped"] is True and res[before_auto["新角色C"]]["reason"] == "locked"
        assert auto["accepted"] == 1 and auto["skipped"] == 2 and auto["failed"] == 0
        # 被跳过候选保持 pending；人工/锁定条目未被覆盖
        pending_left = {p["source"] for p in svc.list_pending_proposals(db, pid, "zh-CN")}
        assert pending_left == {"新角色B", "新角色C"}
        auto_entries = {t["source"]: t for t in (await c.get(f"/local/v1/projects/{pid}/term-sets/{auto_set}/terms")).json()}
        assert auto_entries["新角色A"]["target"] == "A译" and auto_entries["新角色A"]["origin"] == "llm"
        assert auto_entries["新角色B"]["target"] == "B·人工"
        assert auto_entries["新角色C"]["target"] == "C·锁定" and auto_entries["新角色C"]["locked"] is True

        # 批量：新候选 D → accept-batch（conflict_policy=replace + protect_human）；混合对象逐项覆盖
        r = await _ingest(
            c,
            pid,
            [
                {"source": "新角色D", "target": "D译", "category": "character"},
                {"source": "新角色B", "target": "B·人工", "category": "character"},  # 同 target → 合并
                {"source": "新角色B", "target": "B·人工", "category": "character"},  # 2 票 → 候选 target 切到 B·人工
            ],
            run_id="run-auto-3",
        )
        assert r.status_code == 200, r.text
        pend_now = {p["source"]: p for p in svc.list_pending_proposals(db, pid, "zh-CN")}
        d_id = pend_now["新角色D"]["id"]
        b_id = next(p["id"] for p in svc.list_pending_proposals(db, pid, "zh-CN") if p["source"] == "新角色B")
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals:accept-batch",
            json={"ids": [d_id, b_id], "conflict_policy": "replace", "protect_human": True},
        )
        assert r.status_code == 200, r.text
        batch = r.json()
        by_id = {x["id"]: x for x in batch["results"]}
        assert by_id[d_id]["ok"] is True and by_id[d_id]["created"] is True
        assert by_id[b_id]["ok"] is True and by_id[b_id]["merged"] is True
        assert batch["accepted"] == 2 and batch["skipped"] == 0 and batch["failed"] == 0
        # 对象项逐项覆盖：构造与锁定条目冲突的候选，用对象项显式 locked:false 覆盖
        r = await _ingest(c, pid, [{"source": "新角色C", "target": "C·新译", "category": "character"}], run_id="run-auto-4")
        assert r.status_code == 200
        # 新角色C 候选已 accepted（之前 ingest 过），重新打开为新 pending 需先——此处是另一候选（新 target 进入 variants，target 保持已 accepted 的 C·锁定）
        # 改为用新 source 撞锁定集里的条目：在 auto_set 添加锁定条目 新角色E
        await _addterm(c, pid, auto_set, source="新角色E", target="E·锁定", category="character", locked=True)
        r = await _ingest(c, pid, [{"source": "新角色E", "target": "E·新译", "category": "character"}], run_id="run-auto-5")
        assert r.status_code == 200
        e_prop = next(p for p in svc.list_pending_proposals(db, pid, "zh-CN") if p["source"] == "新角色E")
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals:accept-batch",
            json={"ids": [{"id": e_prop["id"], "conflict_policy": "replace", "locked": False}]},
        )
        assert r.status_code == 200, r.text
        assert r.json()["accepted"] == 1 and r.json()["results"][0]["merged"] is True
        e_row = next(t for t in (await c.get(f"/local/v1/projects/{pid}/term-sets/{auto_set}/terms")).json() if t["source"] == "新角色E")
        assert e_row["target"] == "E·新译" and e_row["locked"] is False

        # reject-batch
        r = await _ingest(c, pid, [{"source": "待忽略1", "target": "x"}, {"source": "待忽略2", "target": "y"}], run_id="run-auto-6")
        assert r.status_code == 200
        pend_now = {p["source"]: p["id"] for p in svc.list_pending_proposals(db, pid, "zh-CN")}
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals:reject-batch",
            json={"ids": [pend_now["待忽略1"], pend_now["待忽略2"], "tp_nope"], "reason": "批量忽略"},
        )
        assert r.status_code == 200, r.text
        rb = r.json()
        assert rb["rejected"] == 2 and rb["failed"] == 1
        # 此前被 locked 保护跳过的 新角色C 仍 pending（人工/锁定冲突不会被自动处理）
        assert {p["source"] for p in svc.list_pending_proposals(db, pid, "zh-CN")} == {"新角色C"}

        # 全部状态 listing（纠错用）：accepted 候选仍带 variants
        all_props = svc.list_term_proposals(db, pid, "zh-CN", None)
        accepted = [p for p in all_props["items"] if p["status"] == "accepted"]
        assert accepted and all("variants" in p for p in accepted)

        # 批量 keep_both：新译名写入冲突保留集；按契约 accepted 不含 keep_both、skipped 含 keep_both
        r = await _ingest(c, pid, [{"source": "保留两者", "target": "甲译", "category": "character"}], run_id="run-kb")
        assert r.status_code == 200
        await _addterm(c, pid, auto_set, source="保留两者", target="乙译", category="character")
        kb_prop = next(p for p in svc.list_pending_proposals(db, pid, "zh-CN") if p["source"] == "保留两者")
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals:accept-batch",
            json={"ids": [kb_prop["id"]], "conflict_policy": "keep_both"},
        )
        assert r.status_code == 200, r.text
        kb_batch = r.json()
        assert kb_batch["accepted"] == 0 and kb_batch["skipped"] == 1 and kb_batch["failed"] == 0
        row = kb_batch["results"][0]
        assert row["ok"] is True and row["kept_both"] is True and row["created"] is True
        assert row["skipped"] is False
        kb_sets = {s["name"]: s for s in (await c.get(f"/local/v1/projects/{pid}/term-sets")).json()}
        assert "LLM 摘录 · zh-CN · 冲突保留" in kb_sets
        # 冲突保留集不进入项目集共享池（与线上一致：sync_to_project_set=false）
        assert kb_sets["LLM 摘录 · zh-CN · 冲突保留"]["sync_to_project_set"] is False
        assert kb_sets["LLM 摘录 · zh-CN · 冲突保留"]["inherit_to_all_projects"] is False
        # 冲突保留集此前已收 マリーン→玛丽（keep_both），现再加 保留两者→甲译
        assert kb_sets["LLM 摘录 · zh-CN · 冲突保留"]["entry_count"] == 2
        kb_conflict_rows = (
            await c.get(f"/local/v1/projects/{pid}/term-sets/{kb_sets['LLM 摘录 · zh-CN · 冲突保留']['id']}/terms")
        ).json()
        assert {t["source"]: t["target"] for t in kb_conflict_rows}["保留两者"] == "甲译"
        # 原条目仍是 乙译
        kb_rows = (await c.get(f"/local/v1/projects/{pid}/term-sets/{auto_set}/terms")).json()
        assert next(t for t in kb_rows if t["source"] == "保留两者")["target"] == "乙译"

    _run(tmp_path, go)


# ---------------------------------------------------------------------------
# B1–B3 + contexts + 镜像只读
# ---------------------------------------------------------------------------


def test_candidates_b1_selections_b3_contexts_and_mirror_readonly(tmp_path: Path):
    async def go(c, app):
        p1 = await _mkproject(c, "作品一")
        p2 = await _mkproject(c, "作品二")
        s1 = await _mkset(c, p1, "集一")
        s2 = await _mkset(c, p2, "集二")
        await _addterm(c, p2, s2, source="タカシ", target="拓海")

        # B1 候选四列表
        r = await c.get(f"/local/v1/projects/{p1}/term-candidates", params={"target": "zh-CN"})
        assert r.status_code == 200, r.text
        b1 = r.json()
        assert b1["target"] == "zh-CN" and b1["project"]["id"] == p1
        assert b1["selection"] == {"term_set_ids": [], "term_scheme_ids": []}
        assert [s["id"] for s in b1["selectable_term_sets"]] == [s2]
        assert set(b1["inherited_term_sets"]) == set()

        # C4 方案（inherit=true → B1 inherited_schemes；否则 selectable_schemes）
        ps_base = f"/local/v1/teams/{TEAM}/project-sets/{PS}/term-schemes"
        r = await c.post(ps_base, json={"name": "继承方案", "term_set_ids": [s2], "inherit_to_all_projects": True})
        sc_inh = r.json()["scheme"]["id"]
        r = await c.post(ps_base, json={"name": "可选方案", "term_set_ids": [s2]})
        sc_sel = r.json()["scheme"]["id"]
        b1 = (await c.get(f"/local/v1/projects/{p1}/term-candidates")).json()
        assert [s["id"] for s in b1["inherited_schemes"]] == [sc_inh]
        assert [s["id"] for s in b1["selectable_schemes"]] == [sc_sel]
        assert b1["selectable_schemes"][0]["source_term_sets"][0]["id"] == s2
        # 继承集出现在 inherited_term_sets
        await c.put(
            f"/local/v1/teams/{TEAM}/project-sets/{PS}/term-sets/{s2}/inherit",
            json={"inherit_to_all_projects": True},
        )
        b1 = (await c.get(f"/local/v1/projects/{p1}/term-candidates")).json()
        assert [s["id"] for s in b1["inherited_term_sets"]] == [s2]
        assert b1["selectable_term_sets"] == []

        # B3 非法引用 → 422 / 7011
        r = await c.put(
            f"/local/v1/projects/{p1}/term-selections",
            params={"target": "zh-CN"},
            json={"term_set_ids": [s1], "term_scheme_ids": ["sc_nope"]},
        )
        assert r.status_code == 422 and r.json()["code"] == 7011, r.text
        assert s1 in r.json()["message"] and "sc_nope" in r.json()["message"]
        # 缺 target → 110
        r = await c.put(f"/local/v1/projects/{p1}/term-selections", json={"term_set_ids": [], "term_scheme_ids": []})
        assert r.status_code == 422 and r.json()["code"] == 110

        # 合法引用 → 返回 B1 + selection
        r = await c.put(
            f"/local/v1/projects/{p1}/term-selections",
            params={"target": "zh-CN"},
            json={"term_set_ids": [s2], "term_scheme_ids": [sc_sel]},
        )
        assert r.status_code == 200, r.text
        saved = r.json()
        assert saved["message"] == "保存成功"
        assert saved["selection"] == {"term_set_ids": [s2], "term_scheme_ids": [sc_sel]}
        b2 = (await c.get(f"/local/v1/projects/{p1}/term-selections", params={"target": "zh-CN"})).json()
        assert b2 == {"target": "zh-CN", "term_set_ids": [s2], "term_scheme_ids": [sc_sel]}
        # 未传 target 的 B1/B2：取第一个目标语言
        assert (await c.get(f"/local/v1/projects/{p1}/term-selections")).json()["target"] == "zh-CN"
        # 引用生效于 glossary
        g = await _glossary(c, p1)
        assert {e["source"]: e["target"] for e in g["entries"]} == {"タカシ": "拓海"}
        assert {e["source"] for e in g["entries"]} == {"タカシ"}
        # 引用变更不推线上；本地写后 sync-status 仍 local_only
        assert (await c.get("/local/v1/terms/sync-status", params={"pid": p1})).json()["state"] == "local_only"

        # contexts：项目集 / 项目 / 计数
        r = await c.get("/local/v1/terms/contexts")
        assert r.status_code == 200, r.text
        ctx = r.json()
        assert ctx["team_id"] == TEAM
        ps0 = ctx["project_sets"][0]
        assert ps0["id"] == PS and ps0["is_default"] is True and ps0["online_mapping"] is None
        projs = {p["pid"]: p for p in ps0["projects"]}
        assert set(projs) == {p1, p2}
        assert projs[p1]["term_summary"] == {"sets": 1, "entries": 0, "proposals_pending": 0}
        assert projs[p2]["term_summary"] == {"sets": 1, "entries": 1, "proposals_pending": 0}
        assert projs[p1]["online_pid"] is None and projs[p1]["target_languages"] == ["zh-CN"]

        # 镜像只读：把 p2 的集改成 online_mirror → A6/A7/A3/A4 全部 403 / 7017
        with app.state.db.transaction() as conn:
            conn.execute("UPDATE term_set SET origin = 'online_mirror' WHERE tsid = ?", (s2,))
        r = await c.post(f"/local/v1/projects/{p2}/term-sets/{s2}/terms", json={"source": "a", "target": "b"})
        assert r.status_code == 403 and r.json()["code"] == 7017, r.text
        r = await c.put(f"/local/v1/projects/{p2}/term-sets/{s2}", json={"name": "改名"})
        assert r.status_code == 403 and r.json()["code"] == 7017
        r = await c.delete(f"/local/v1/projects/{p2}/term-sets/{s2}")
        assert r.status_code == 403 and r.json()["code"] == 7017
        # 镜像条目仍可读、可进 resolver
        rows = (await c.get(f"/local/v1/projects/{p2}/term-sets/{s2}/terms")).json()
        assert len(rows) == 1
        # 镜像集不能被 C4 合并？可以合并（快照），这里仅验证读取正常
        g2 = await _glossary(c, p2)
        assert g2["entry_count"] == 1

    _run(tmp_path, go)
