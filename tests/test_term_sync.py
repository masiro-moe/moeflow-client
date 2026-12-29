# -*- coding: utf-8 -*-
"""task-46：术语库双向同步（term_outbox + ServerClient 调线上 A/B/C/D；FakeOnline mock 上游）。

不联网、不写 `.demo`：`create_app(data_dir=tmp, upload_transport=MockTransport(fake.handler),
server_url="http://online.test", server_token="test-token", server_api_prefix="/api")`。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from _term_fake_online import FakeOnline


def _run(tmp_path: Path, coro_fn, fake: FakeOnline | None = None, *, server: bool = True):
    from moeflow_client.app import create_app

    fake = fake or FakeOnline()
    kwargs = {}
    if server:
        kwargs = {
            "server_url": "http://online.test",
            "server_token": "test-token",
            "server_api_prefix": "/api",
            "upload_transport": httpx.MockTransport(fake.handler),
        }
    app = create_app(data_dir=tmp_path / "ws", auto_start_workers=False, **kwargs)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            return await coro_fn(c, app, fake)

    return asyncio.run(go())


async def _mkproject(c, name="作品A", targets=("zh-CN",)):
    r = await c.post(
        "/local/v1/user/projects",
        json={"name": name, "source_language": "ja", "target_languages": list(targets)},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _mkset(c, pid, name="主术语", target="zh-CN"):
    r = await c.post(f"/local/v1/projects/{pid}/term-sets", json={"name": name, "target_language": target})
    assert r.status_code == 200, r.text
    return r.json()["term_set"]["id"]


async def _addterm(c, pid, tsid, **body):
    r = await c.post(f"/local/v1/projects/{pid}/term-sets/{tsid}/terms", json=body)
    assert r.status_code == 200, r.text
    return r.json()["term"]


def _bind(app, pid: str, online_pid: str = "online-p1") -> None:
    """模拟「本地项目已上传绑定」：project.mode=mirrored、sid=online_pid、uploaded_local=1 + online_project_map。"""
    db = app.state.db
    from moeflow_client.upload.project_map import register_uploaded_project

    with db.transaction() as conn:
        conn.execute(
            "UPDATE project SET mode = 'mirrored', sid = ?, dirty = 0 WHERE pid = ?", (online_pid, pid)
        )
    result = register_uploaded_project(db, pid, online_pid, {"project_id": online_pid})
    assert result["ok"], result


def _write_journal(app, pid: str, *, team_id: str = "team-1", project_set_id: str = "ps-online",
                   online_pid: str = "online-p1", state: str = "succeeded") -> None:
    from moeflow_client.upload.journal import JournalStore, new_journal

    data_dir = app.state.settings.data_dir
    journal = new_journal(
        upid=f"up_{pid}",
        pid=pid,
        dest={"team_id": team_id, "project_set_id": project_set_id},
        now_ms=1,
    )
    journal["state"] = state
    journal["server"]["project_id"] = online_pid
    JournalStore(data_dir).save(journal, now_ms=2)


async def _entry_rows(c, pid, tsid):
    r = await c.get(f"/local/v1/projects/{pid}/term-sets/{tsid}/terms")
    assert r.status_code == 200, r.text
    return r.json()


async def _status(c, pid=None, psid=None):
    params = {}
    if pid:
        params["pid"] = pid
    if psid:
        params["project_set_sid"] = psid
    r = await c.get("/local/v1/terms/sync-status", params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def _sync(c, **body):
    r = await c.post("/local/v1/terms/sync", json=body)
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# 1) 项目术语集：推送 / 拉取 / 冲突 / 解决 / 删除
# ---------------------------------------------------------------------------


def test_set_push_pull_conflict_resolve_and_delete(tmp_path: Path):
    async def go(c, app, fake):
        pid = await _mkproject(c, "作品A")
        _bind(app, pid)
        tsid = await _mkset(c, pid, "主术语")
        await _addterm(
            c, pid, tsid, source="マリーン", target="玛琳", category="character", aliases=["マリン"], locked=True
        )

        # 写后已入队（项目已绑定）；项目集映射尚未回填 → journal 回填
        st = await _status(c, pid=pid)
        assert st["mapped"] is True and st["online_pid"] == "online-p1"
        assert st["state"] == "pending" and st["pending"] >= 1
        assert any(i["op"] == "ts.push" and i["state"] == "pending" for i in st["items"])
        assert st["project_set_mapped"] is False
        _write_journal(app, pid)
        st = await _status(c, pid=pid)
        assert st["project_set_mapped"] is True
        assert st["online_team_id"] == "team-1" and st["online_project_set_id"] == "ps-online"

        # 推送：A2 创建 + A9 全量替换
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True and res["state"] == "synced", res
        assert res["pushed"] >= 1
        assert len(fake.sets) == 1
        otsid = next(iter(fake.sets))
        assert fake.sets[otsid]["name"] == "主术语" and fake.sets[otsid]["target_language"] == "zh-CN"
        oe = fake.entries[otsid]
        assert len(oe) == 1
        assert oe[0]["source"] == "マリーン" and oe[0]["target"] == "玛琳"
        assert oe[0]["category"] == "character" and oe[0]["aliases"] == ["マリン"] and oe[0]["locked"] is True
        local_sets = (await c.get(f"/local/v1/projects/{pid}/term-sets")).json()
        assert local_sets[0]["online_id"] == otsid and local_sets[0]["dirty"] is False
        st = await _status(c, pid=pid)
        assert st["state"] == "synced" and st["pending"] == 0 and st["last_sync_at"]

        # 无变化 → 不重复建集、不重推
        before = len(fake.requests)
        res = await _sync(c, scope="project", pid=pid)
        assert res["pushed"] == 0 and res["pulled"] == 0 and len(fake.sets) == 1
        assert len(fake.requests) > before  # 仍有 A1 探测（只读）

        # 线上改 → 拉回本地（A5）
        fake.remote_update_entry(otsid, "マリーン", target="玛丽·线上", aliases=["マリン", "マリーンさん"])
        res = await _sync(c, scope="project", pid=pid)
        assert res["pulled"] >= 1 and res["ok"] is True, res
        rows = await _entry_rows(c, pid, tsid)
        assert rows[0]["target"] == "玛丽·线上" and "マリーンさん" in rows[0]["aliases"]

        # 本地改 → 推线上（A9）
        r = await c.put(
            f"/local/v1/projects/{pid}/term-sets/{tsid}/terms/{rows[0]['id']}", json={"target": "玛琳·本地"}
        )
        assert r.status_code == 200
        res = await _sync(c, scope="project", pid=pid)
        assert res["pushed"] >= 1 and res["ok"] is True
        assert fake.entries[otsid][0]["target"] == "玛琳·本地"

        # 冲突：本地 dirty + 线上也改 → 不静默覆盖，标 conflict
        await c.put(
            f"/local/v1/projects/{pid}/term-sets/{tsid}/terms/{rows[0]['id']}", json={"target": "本地冲突译"}
        )
        fake.remote_update_entry(otsid, "マリーン", target="线上冲突译")
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True and res["state"] == "conflict" and res["conflicts"] == 1, res
        st = await _status(c, pid=pid)
        assert st["state"] == "conflict" and len(st["conflicts"]) == 1
        cid = st["conflicts"][0]["id"]
        assert st["conflicts"][0]["kind"] == "both_modified" and st["conflicts"][0]["has_remote"] is True
        # 两边都未被覆盖
        assert (await _entry_rows(c, pid, tsid))[0]["target"] == "本地冲突译"
        assert fake.entries[otsid][0]["target"] == "线上冲突译"

        # 采用线上 → 本地覆盖，冲突清除
        r = await c.post(f"/local/v1/terms/conflicts/{cid}:resolve", json={"choice": "remote"})
        assert r.status_code == 200, r.text
        assert r.json()["state"] == "synced"
        assert (await _entry_rows(c, pid, tsid))[0]["target"] == "线上冲突译"
        st = await _status(c, pid=pid)
        assert st["state"] == "synced" and st["conflicts"] == []

        # 再冲突 → 本地覆盖线上（立刻重推）
        row = (await _entry_rows(c, pid, tsid))[0]
        await c.put(f"/local/v1/projects/{pid}/term-sets/{tsid}/terms/{row['id']}", json={"target": "本地冲突译2"})
        fake.remote_update_entry(otsid, "マリーン", target="线上冲突译2")
        res = await _sync(c, scope="project", pid=pid)
        assert res["state"] == "conflict", res
        cid = (await _status(c, pid=pid))["conflicts"][0]["id"]
        r = await c.post(f"/local/v1/terms/conflicts/{cid}:resolve", json={"choice": "local"})
        assert r.status_code == 200, r.text
        assert r.json()["choice"] == "local" and r.json()["state"] == "synced", r.json()
        assert fake.entries[otsid][0]["target"] == "本地冲突译2"
        assert (await _entry_rows(c, pid, tsid))[0]["target"] == "本地冲突译2"
        st = await _status(c, pid=pid)
        assert st["state"] == "synced" and st["conflicts"] == []

        # 本地删除 → 推远端删除 + 清墓碑
        r = await c.delete(f"/local/v1/projects/{pid}/term-sets/{tsid}")
        assert r.status_code == 200
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True, res
        assert fake.sets == {}
        assert (await c.get(f"/local/v1/projects/{pid}/term-sets")).json() == []

        # 远端删除 → 本地干净时软删并清映射
        tsid2 = await _mkset(c, pid, "待远端删除")
        await _addterm(c, pid, tsid2, source="タカシ", target="拓海")
        res = await _sync(c, scope="project", pid=pid)
        assert len(fake.sets) == 1
        otsid2 = next(iter(fake.sets))
        local_sets = (await c.get(f"/local/v1/projects/{pid}/term-sets")).json()
        assert len(local_sets) == 1 and local_sets[0]["online_id"] == otsid2
        fake.remote_delete_set(otsid2)
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True and res["pulled"] >= 1, res
        assert (await c.get(f"/local/v1/projects/{pid}/term-sets")).json() == []
        assert fake.sets == {}

    _run(tmp_path, go)


# ---------------------------------------------------------------------------
# 2) 项目集方案：C2 继承 / C4+C6 推送 / C5 拉取 / 冲突 / 删除 / 不可推
# ---------------------------------------------------------------------------


def test_scheme_push_pull_inherit_conflict_and_remote_delete(tmp_path: Path):
    async def go(c, app, fake):
        p1 = await _mkproject(c, "作品A")
        p2 = await _mkproject(c, "作品B")  # 未上传（仅本地）
        _bind(app, p1)
        _write_journal(app, p1)
        s1 = await _mkset(c, p1, "主术语")
        await _addterm(c, p1, s1, source="マリーン", target="玛琳", category="character", aliases=["マリン"], locked=True)
        await _addterm(c, p1, s1, source="タカシ", target="拓海")
        res = await _sync(c, scope="project", pid=p1)
        assert res["ok"] is True and len(fake.sets) == 1

        ps_base = "/local/v1/teams/local-team/project-sets/local-project-set/term-schemes"
        r = await c.post(
            ps_base,
            json={"name": "系列术语方案", "term_set_ids": [s1], "inherit_to_all_projects": True},
        )
        assert r.status_code == 200, r.text
        scid = r.json()["scheme"]["id"]
        st = await _status(c, psid="local-project-set")
        assert any(i["op"] == "scheme.push" for i in st["items"])

        res = await _sync(c, scope="project_set", project_set_sid="local-project-set")
        assert res["ok"] is True, res
        assert res["pushed"] >= 1
        assert len(fake.schemes) == 1
        oscid = next(iter(fake.schemes))
        oscheme = fake.schemes[oscid]
        assert oscheme["name"] == "系列术语方案" and oscheme["inherit_to_all_projects"] is True
        oents = {e["source"]: e for e in oscheme["entries"]}
        assert set(oents) == {"マリーン", "タカシ"}
        assert oents["マリーン"]["target"] == "玛琳" and oents["マリーン"]["category"] == "character"
        assert oents["マリーン"]["locked"] is True and oents["マリーン"]["aliases"] == ["マリン"]
        local_sc = (await c.get(f"{ps_base}/{scid}")).json()["scheme"]
        assert local_sc["online_id"] == oscid and local_sc["dirty"] is False
        # C4 的 origin ledger 有线上来源集 id（映射后的 online tsid）
        assert oscheme["origin"]["term_set_ids"] == [next(iter(fake.sets))]
        st = await _status(c, psid="local-project-set")
        assert st["state"] == "synced" and st["project_set_mapped"] is True

        # 线上改方案 → 拉回（C3+C5）
        fake.remote_update_scheme(oscid, source="タカシ", target="拓海·线上")
        res = await _sync(c, scope="project_set", project_set_sid="local-project-set")
        assert res["ok"] is True and res["pulled"] >= 1, res
        local_sc = (await c.get(f"{ps_base}/{scid}")).json()["scheme"]
        assert {e["source"]: e["target"] for e in local_sc["entries"]}["タカシ"] == "拓海·线上"

        # 本地改方案 → 推线上（C6）
        local_sc = (await c.get(f"{ps_base}/{scid}")).json()["scheme"]
        entries = [
            {"source": e["source"], "target": e["target"], "note": e["note"], "category": e["category"],
             "aliases": e["aliases"], "relations": e["relations"], "evidence": e["evidence"], "locked": e["locked"]}
            for e in local_sc["entries"]
        ]
        for e in entries:
            if e["source"] == "タカシ":
                e["target"] = "拓海·本地"
        r = await c.put(f"{ps_base}/{scid}", json={"entries": entries})
        assert r.status_code == 200, r.text
        res = await _sync(c, scope="project_set", project_set_sid="local-project-set")
        assert res["ok"] is True and res["pushed"] >= 1, res
        assert {e["source"]: e["target"] for e in fake.schemes[oscid]["entries"]}["タカシ"] == "拓海·本地"
        # 本地保留的 origins 仍完整
        local_sc = (await c.get(f"{ps_base}/{scid}")).json()["scheme"]
        m = next(e for e in local_sc["entries"] if e["source"] == "マリーン")
        assert m["origins"] and m["aliases"] == ["マリン"] and m["locked"] is True

        # 冲突：本地改 + 线上改
        local_sc = (await c.get(f"{ps_base}/{scid}")).json()["scheme"]
        entries = [dict(e) for e in local_sc["entries"]]
        for e in entries:
            if e["source"] == "タカシ":
                e["target"] = "拓海·本地冲突"
        await c.put(f"{ps_base}/{scid}", json={"entries": entries})
        fake.remote_update_scheme(oscid, source="タカシ", target="拓海·线上冲突")
        res = await _sync(c, scope="project_set", project_set_sid="local-project-set")
        assert res["state"] == "conflict" and res["conflicts"] == 1, res
        st = await _status(c, psid="local-project-set")
        cid = st["conflicts"][0]["id"]
        assert st["conflicts"][0]["entity"] == "term_scheme"
        # 采用线上
        r = await c.post(f"/local/v1/terms/conflicts/{cid}:resolve", json={"choice": "remote"})
        assert r.status_code == 200 and r.json()["state"] == "synced", r.text
        local_sc = (await c.get(f"{ps_base}/{scid}")).json()["scheme"]
        assert {e["source"]: e["target"] for e in local_sc["entries"]}["タカシ"] == "拓海·线上冲突"
        # 再冲突 → 本地覆盖
        entries = [dict(e) for e in local_sc["entries"]]
        for e in entries:
            if e["source"] == "タカシ":
                e["target"] = "拓海·本地胜"
        await c.put(f"{ps_base}/{scid}", json={"entries": entries})
        fake.remote_update_scheme(oscid, source="タカシ", target="拓海·线上又改")
        res = await _sync(c, scope="project_set", project_set_sid="local-project-set")
        assert res["state"] == "conflict", res
        cid = (await _status(c, psid="local-project-set"))["conflicts"][0]["id"]
        r = await c.post(f"/local/v1/terms/conflicts/{cid}:resolve", json={"choice": "local"})
        assert r.status_code == 200 and r.json()["state"] == "synced", r.json()
        assert {e["source"]: e["target"] for e in fake.schemes[oscid]["entries"]}["タカシ"] == "拓海·本地胜"

        # 本地删除 → C7
        r = await c.delete(f"{ps_base}/{scid}")
        assert r.status_code == 200
        res = await _sync(c, scope="project_set", project_set_sid="local-project-set")
        assert res["ok"] is True, res
        assert fake.schemes == {}
        assert (await c.get(ps_base)).json() == []

        # 远端删除（本地干净）→ 本地软删
        r = await c.post(ps_base, json={"name": "远端删方案", "term_set_ids": [s1]})
        res = await _sync(c, scope="project_set", project_set_sid="local-project-set")
        assert len(fake.schemes) == 1
        oscid2 = next(iter(fake.schemes))
        fake.remote_delete_scheme(oscid2)
        res = await _sync(c, scope="project_set", project_set_sid="local-project-set")
        assert res["ok"] is True and res["pulled"] >= 1
        assert (await c.get(ps_base)).json() == []

        # 来源集未上线 → scheme.push failed（不阻断其它），状态可查
        s2 = await _mkset(c, p2, "未上传集")  # p2 未绑定 → ts.push 不入队
        await _addterm(c, p2, s2, source="王都", target="王都P2")
        # p2 不在 local-project-set 默认集？默认在 → 可合并
        r = await c.post(ps_base, json={"name": "仅本地方案", "term_set_ids": [s2]})
        assert r.status_code == 200, r.text
        scid3 = r.json()["scheme"]["id"]
        res = await _sync(c, scope="project_set", project_set_sid="local-project-set")
        assert res["ok"] is False and res["errors"], res
        assert any("来源术语集尚未同步" in str(e.get("error")) for e in res["errors"])
        st = await _status(c, psid="local-project-set")
        assert st["state"] == "error"
        failed_rows = [i for i in st["items"] if i["entity"] == "term_scheme" and i["state"] == "failed"]
        assert failed_rows and "来源术语集尚未同步" in str(failed_rows[0]["last_error"])
        # 本地方案仍在；强制重试可再次尝试（仍失败，不无限重试）
        n_before = len(fake.requests)
        res2 = await _sync(c, scope="project_set", project_set_sid="local-project-set")
        assert res2["ok"] is False and len(fake.requests) > n_before
        # 笔记：本地方案数据完好
        assert (await c.get(f"{ps_base}/{scid3}")).status_code == 200

    _run(tmp_path, go)


# ---------------------------------------------------------------------------
# 3) 候选同步（D2/D4/D5/D6/D1）+ 旧服务器降级
# ---------------------------------------------------------------------------


def test_proposals_sync_and_old_server_degrade(tmp_path: Path):
    async def go(c, app, fake):
        pid = await _mkproject(c, "作品A")
        _bind(app, pid)
        _write_journal(app, pid)
        tsid = await _mkset(c, pid, "主术语")
        await _addterm(c, pid, tsid, source="マリーン", target="玛琳", category="character", locked=True)
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True and len(fake.sets) == 1
        otsid = next(iter(fake.sets))

        # ingest → 本地候选 + proposal.push 入队；同步 → D2
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals:ingest",
            json={
                "target_language": "zh-CN",
                "run_id": "run-1",
                "items": [
                    {"source": "タカシ", "target": "拓海", "category": "character", "confidence": 0.9},
                    {"source": "お兄ちゃん", "target": "哥哥", "category": "address", "confidence": 0.7,
                     "role": {"speaker": "マリーン", "addressee": "タカシ", "kind": "kinship", "formality": "casual"}},
                ],
            },
        )
        assert r.status_code == 200, r.text
        local_props = (await c.get(f"/local/v1/projects/{pid}/term-proposals")).json()["items"]
        by_src = {p["source"]: p for p in local_props}
        assert set(by_src) == {"タカシ", "お兄ちゃん"}
        b_taka = by_src["タカシ"]["id"]
        b_bro = by_src["お兄ちゃん"]["id"]
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True, res
        assert len(fake.proposals) == 2
        remote_by_src = {p["source"]: p for p in fake.proposals.values()}
        assert remote_by_src["タカシ"]["target"] == "拓海"
        assert remote_by_src["タカシ"]["category"] == "character"
        local_props = {p["source"]: p for p in (await c.get(f"/local/v1/projects/{pid}/term-proposals")).json()["items"]}
        assert local_props["タカシ"]["status"] == "pending"
        # 本地已记录 online 映射（dirty 清零）
        st = await _status(c, pid=pid)
        assert st["state"] == "synced" and not any(i["state"] == "pending" for i in st["items"])

        # 本地采纳 → 候选 accepted + 条目进集；同步 → D5（线上也 accepted）
        r = await c.post(f"/local/v1/projects/{pid}/term-proposals/{b_taka}:accept", json={"conflict_policy": "replace"})
        assert r.status_code == 200 and r.json()["created"] is True, r.text
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True, res
        remote_taka = next(p for p in fake.proposals.values() if p["source"] == "タカシ")
        assert remote_taka["status"] == "accepted"
        assert any(e["source"] == "タカシ" and e["target"] == "拓海" for e in fake.entries[otsid])
        local_props = {p["source"]: p for p in (await c.get(f"/local/v1/projects/{pid}/term-proposals", params={"status": "all"})).json()["items"]}
        assert local_props["タカシ"]["status"] == "accepted" and local_props["タカシ"]["accepted_term_set"] == tsid

        # 本地忽略 → D6
        r = await c.post(f"/local/v1/projects/{pid}/term-proposals/{b_bro}:reject", json={"reason": "误摘"})
        assert r.status_code == 200
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True, res
        remote_bro = next(p for p in fake.proposals.values() if p["source"] == "お兄ちゃん")
        assert remote_bro["status"] == "rejected"
        local_props = {p["source"]: p for p in (await c.get(f"/local/v1/projects/{pid}/term-proposals", params={"status": "all"})).json()["items"]}
        assert local_props["お兄ちゃん"]["status"] == "rejected"

        # 线上候选变化 → 拉回本地（D1 全状态；本地干净）
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals:ingest",
            json={"target_language": "zh-CN", "run_id": "run-2", "items": [{"source": "新角色", "target": "新译", "category": "character"}]},
        )
        assert r.status_code == 200
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True
        fake_new = next(p for p in fake.proposals.values() if p["source"] == "新角色")
        fake.remote_update_proposal(fake_new["id"], target="远端建议译")
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True and res["pulled"] >= 1, res
        local_props = {p["source"]: p for p in (await c.get(f"/local/v1/projects/{pid}/term-proposals")).json()["items"]}
        assert local_props["新角色"]["target"] == "远端建议译"

        # 旧服务器（D 接口 404）→ 候选降级 unsupported；术语集/方案照常同步
        fake.d_enabled = False
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals:ingest",
            json={"target_language": "zh-CN", "run_id": "run-3", "items": [{"source": "降级词", "target": "降级译"}]},
        )
        assert r.status_code == 200
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True, res
        assert res["unsupported"] >= 1 and res["degraded"], res
        st = await _status(c, pid=pid)
        assert st["state"] == "synced" and st["unsupported"] >= 1
        [item] = [i for i in st["items"] if i["entity"] == "proposal_batch"]
        assert item["state"] == "unsupported"
        # 本地候选仍在（未丢）
        local_props = {p["source"]: p for p in (await c.get(f"/local/v1/projects/{pid}/term-proposals")).json()["items"]}
        assert "降级词" in local_props
        # 术语条目仍可推送
        await _addterm(c, pid, tsid, source="王都", target="王都·新")
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True and res["pushed"] >= 1, res
        assert any(e["source"] == "王都" for e in fake.entries[otsid])

        # 旧服务器升级后强制同步 → unsupported 重试成功
        fake.d_enabled = True
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True, res
        assert any(p["source"] == "降级词" for p in fake.proposals.values())
        st = await _status(c, pid=pid)
        assert st["state"] == "synced" and st["unsupported"] == 0

    _run(tmp_path, go)


# ---------------------------------------------------------------------------
# 4) 重试/401/未绑定项目 + 映射歧义/手工/新建
# ---------------------------------------------------------------------------


def test_retry_backoff_401_and_unbound_local_only(tmp_path: Path):
    async def go(c, app, fake):
        pid = await _mkproject(c, "作品A")
        _bind(app, pid)
        _write_journal(app, pid)
        tsid = await _mkset(c, pid, "主术语")
        await _addterm(c, pid, tsid, source="マリーン", target="玛琳")
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True and len(fake.sets) == 1
        otsid = next(iter(fake.sets))
        row = (await _entry_rows(c, pid, tsid))[0]

        # 1) 5xx → 可重试：outbox 回 pending + 退避；下一次强制同步成功（A2 7009 → 同名复用）
        fake.fail_next = [("PUT", "terms:batch", 503, 503, "busy")]
        await c.put(f"/local/v1/projects/{pid}/term-sets/{tsid}/terms/{row['id']}", json={"target": "玛琳·重试"})
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is False and res["state"] == "pending", res
        assert any(e.get("retry") for e in res["errors"]), res["errors"]
        st = await _status(c, pid=pid)
        assert st["state"] == "pending" and st["pending"] >= 1
        item = next(i for i in st["items"] if i["op"] == "ts.push")
        assert item["state"] == "pending" and "503" in str(item["last_error"])
        assert len(fake.sets) == 1  # 不重复建集
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True, res
        assert len(fake.sets) == 1  # 7009 → 复用同名集，未产生第二集
        assert fake.entries[otsid][0]["target"] == "玛琳·重试"
        st = await _status(c, pid=pid)
        assert st["state"] == "synced" and st["pending"] == 0

        # 2) 401 → 暂停（不无限重试）；重新登录后手动同步成功
        fake.fail_next = [("GET", "term-sets", 401, 401, "unauthorized")]
        row = (await _entry_rows(c, pid, tsid))[0]
        await c.put(f"/local/v1/projects/{pid}/term-sets/{tsid}/terms/{row['id']}", json={"target": "玛琳·401"})
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is False and res["paused"] is True, res
        assert any("401" in str(e.get("error")) for e in res["errors"])
        st = await _status(c, pid=pid)
        assert st["state"] == "error" and st["failed"] >= 1
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True, res
        assert fake.entries[otsid][0]["target"] == "玛琳·401"

        # 3) 未绑定项目 + 未映射项目集：纯本地，不入队、不发请求
        #    （task-66：若项目所在项目集已有线上映射，scope=project 会顺带同步项目集方案/继承）
        ps_local = (
            await c.post("/local/v1/teams/local-team/project-sets", json={"name": "未映射项目集"})
        ).json()["id"]
        r_local = await c.post(
            "/local/v1/user/projects",
            json={
                "name": "纯本地作品",
                "source_language": "ja",
                "target_languages": ["zh-CN"],
                "project_set": ps_local,
            },
        )
        assert r_local.status_code == 201, r_local.text
        p_local = r_local.json()["id"]
        s_local = await _mkset(c, p_local, "仅本地集")
        await _addterm(c, p_local, s_local, source="ローカル", target="本地")
        st = await _status(c, pid=p_local)
        assert st["state"] == "local_only" and st["mapped"] is False
        assert st["pending"] == 0 and st["items"] == []
        n_before = len(fake.requests)
        res = await _sync(c, scope="project", pid=p_local)
        assert res["state"] == "local_only" and res["pushed"] == 0 and res["pulled"] == 0
        assert len(fake.requests) == n_before
        # 绑定后（上传完成）再同步：历史 dirty 集被扫描入队并推送
        with app.state.db.transaction() as conn:
            conn.execute("UPDATE project SET mode = 'mirrored', sid = 'online-p2', uploaded_local = 1 WHERE pid = ?", (p_local,))
        res = await _sync(c, scope="project", pid=p_local)
        assert res["ok"] is True and res["pushed"] >= 1, res
        assert any(s["name"] == "仅本地集" for s in fake.sets.values())

    _run(tmp_path, go)


def test_mapping_backfill_ambiguous_manual_and_create_if_missing(tmp_path: Path):
    async def go(c, app, fake):
        p_a = await _mkproject(c, "作品A")
        p_b = await _mkproject(c, "作品B")
        # 两项目在同一本地项目集，但 journal 指向不同线上项目集 → ambiguous，不自动选
        _write_journal(app, p_a, project_set_id="ps-a")
        _write_journal(app, p_b, project_set_id="ps-b")
        m = (await c.get("/local/v1/terms/mapping", params={"project_set_sid": "local-project-set"})).json()
        assert m["mapping"] is None
        assert m["backfill"]["ambiguous"] and len(m["backfill"]["ambiguous"]) == 1
        cands = {(x["online_team_id"], x["online_project_set_id"]) for x in m["candidates"]}
        assert cands == {("team-1", "ps-a"), ("team-1", "ps-b")}
        # 手工选择 ps-b → 写入（source=manual）；即使回填歧义也保留 manual
        r = await c.post(
            "/local/v1/terms/mapping",
            json={"project_set_sid": "local-project-set", "team_id": "team-1", "project_set_id": "ps-b"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True and r.json()["mapping"]["online_project_set_id"] == "ps-b"
        assert r.json()["mapping"]["source"] == "manual"
        m = (await c.get("/local/v1/terms/mapping", params={"project_set_sid": "local-project-set"})).json()
        assert m["mapping"]["online_project_set_id"] == "ps-b"
        st = await _status(c, psid="local-project-set")
        assert st["online_project_set_id"] == "ps-b" and st["project_set_mapped"] is True
        # 删除映射
        r = await c.delete("/local/v1/terms/mapping", params={"project_set_sid": "local-project-set"})
        assert r.status_code == 200 and r.json()["deleted"] is True
        m = (await c.get("/local/v1/terms/mapping", params={"project_set_sid": "local-project-set"})).json()
        assert m["mapping"] is None
        # create_if_missing：按名复用或线上新建
        r = await c.post(
            "/local/v1/terms/mapping",
            json={
                "project_set_sid": "local-project-set",
                "team_id": "team-1",
                "create_if_missing": True,
                "name": "新系列项目集",
            },
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["created"] is True and data["mapping"]["online_project_set_id"].startswith("ps")
        assert data["mapping"]["online_team_id"] == "team-1" and data["mapping"]["source"] == "manual"
        names = [ps["name"] for ps in fake.team_project_sets["team-1"]]
        assert "新系列项目集" in names
        # 同名再建 → 复用（不新建）
        n_sets = len(fake.team_project_sets["team-1"])
        r = await c.post(
            "/local/v1/terms/mapping",
            json={"project_set_sid": "local-project-set", "team_id": "team-1", "create_if_missing": True, "name": "新系列项目集"},
        )
        assert r.status_code == 200 and r.json()["created"] is False
        assert len(fake.team_project_sets["team-1"]) == n_sets
        # 参数校验
        assert (await c.post("/local/v1/terms/mapping", json={"project_set_sid": "local-project-set", "team_id": "team-1"})).status_code == 422
        assert (await c.post("/local/v1/terms/mapping", json={"team_id": "team-1", "project_set_id": "ps"})).status_code == 422
        # 未知项目集 → 404 / 4022
        r = await c.post(
            "/local/v1/terms/mapping",
            json={"project_set_sid": "local-ps-nope", "team_id": "team-1", "project_set_id": "ps-a"},
        )
        assert r.status_code == 404 and r.json()["code"] == 4022

    _run(tmp_path, go)


def test_sync_api_local_only_when_server_not_configured(tmp_path: Path):
    async def go(c, app, fake):
        pid = await _mkproject(c, "作品A")
        tsid = await _mkset(c, pid, "主术语")
        await _addterm(c, pid, tsid, source="マリーン", target="玛琳")
        st = await _status(c, pid=pid)
        assert st["state"] == "local_only" and st["mapped"] is False
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is False and res["state"] == "local_only"
        assert res.get("message")
        assert fake.requests == []
        # contexts 仍可用
        ctx = (await c.get("/local/v1/terms/contexts")).json()
        assert ctx["project_sets"][0]["projects"][0]["pid"] == pid
        assert ctx["project_sets"][0]["projects"][0]["term_summary"]["sets"] == 1

    _run(tmp_path, go, server=False)


def test_multiple_local_project_sets_mapping_contexts_and_scheme_push(tmp_path: Path):
    """多项目集：各自映射/回填/上下文分组；第二个项目集的术语集与方案独立推送。"""

    async def go(c, app, fake):
        fake.project_set_of["online-p2"] = "ps-online-2"
        fake.project_team["online-p2"] = "team-1"
        p1 = await _mkproject(c, "第一系列作品")
        _bind(app, p1, online_pid="online-p1")
        _write_journal(app, p1, project_set_id="ps-online", online_pid="online-p1")
        # 第二个本地项目集
        r = await c.post("/local/v1/teams/local-team/project-sets", json={"name": "第二系列"})
        assert r.status_code == 201, r.text
        ps2 = r.json()["id"]
        p2 = await _mkproject(c, "第二系列作品")
        r = await c.put(f"/local/v1/projects/{p2}", json={"project_set": ps2})
        assert r.status_code == 200, r.text
        _bind(app, p2, online_pid="online-p2")
        _write_journal(app, p2, project_set_id="ps-online-2", online_pid="online-p2")

        # 各自映射回填：默认集 → ps-online；ps2 → ps-online-2
        ctx = (await c.get("/local/v1/terms/contexts")).json()
        by_id = {ps["id"]: ps for ps in ctx["project_sets"]}
        assert set(by_id) == {"local-project-set", ps2}
        assert by_id["local-project-set"]["online_mapping"]["online_project_set_id"] == "ps-online"
        assert by_id[ps2]["online_mapping"]["online_project_set_id"] == "ps-online-2"
        assert [p["pid"] for p in by_id["local-project-set"]["projects"]] == [p1]
        assert [p["pid"] for p in by_id[ps2]["projects"]] == [p2]
        assert by_id[ps2]["projects"][0]["online_pid"] == "online-p2"

        # 两个项目集各自的术语集 + 方案独立推送
        s1 = await _mkset(c, p1, "系列一术语")
        await _addterm(c, p1, s1, source="マリーン", target="玛琳")
        s2 = await _mkset(c, p2, "系列二术语")
        await _addterm(c, p2, s2, source="タカシ", target="拓海")
        res = await _sync(c, scope="all")
        assert res["ok"] is True, res
        assert {s["project"]["id"] for s in fake.sets.values()} == {"online-p1", "online-p2"}
        ps_base = "/local/v1/teams/local-team/project-sets"
        r = await c.post(f"{ps_base}/{ps2}/term-schemes", json={"name": "系列二方案", "term_set_ids": [s2], "inherit_to_all_projects": True})
        assert r.status_code == 200, r.text
        scid = r.json()["scheme"]["id"]
        res = await _sync(c, scope="project_set", project_set_sid=ps2)
        assert res["ok"] is True, res
        assert len(fake.schemes) == 1
        osc = next(iter(fake.schemes.values()))
        assert osc["project_set"] == "ps-online-2" and osc["name"] == "系列二方案"
        assert {e["source"]: e["target"] for e in osc["entries"]} == {"タカシ": "拓海"}
        local_sc = (await c.get(f"{ps_base}/{ps2}/term-schemes/{scid}")).json()["scheme"]
        assert local_sc["online_id"] == next(iter(fake.schemes))
        # 另一个项目集列表里看不到它
        assert (await c.get(f"{ps_base}/local-project-set/term-schemes")).json() == []
        # 状态互不串扰
        st1 = await _status(c, psid="local-project-set")
        st2 = await _status(c, psid=ps2)
        assert st1["state"] == "synced" and st2["state"] == "synced"
        assert st2["online_project_set_id"] == "ps-online-2"

    _run(tmp_path, go)


# ---------------------------------------------------------------------------
# 5) task-66：自动推送 / D1 分页 / relations sanitize / 项目集 scope / 显式引用
# ---------------------------------------------------------------------------


def test_proposal_sync_uses_limit_200_and_paginates(tmp_path: Path):
    """线上 D1 上限 200：拉取 205 条要分页；推送时按 dedupe_key 找到第二页的线上候选。"""

    async def go(c, app, fake):
        pid = await _mkproject(c, "作品A")
        _bind(app, pid)
        _write_journal(app, pid)
        items = [
            {"source": f"来源{i:03d}", "target": f"译{i:03d}", "category": "concept"}
            for i in range(205)
        ]
        r = fake._ingest(
            "online-p1", {"target_language": "zh-CN", "run_id": "run-remote", "items": items}
        )
        assert r.status_code == 200
        assert len(fake.proposals) == 205

        # 本地干净：拉取必须 limit<=200 + offset 分页取全 205 条（旧实现 limit=500 → 线上 400/111）
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True, res
        assert res["pulled"] >= 205, res
        d1 = [
            q
            for q in fake.requests
            if q[0] == "GET" and q[1].endswith("/term-proposals")
        ]
        assert d1, "未调用 D1"
        assert all(int(q[2].get("limit", "0")) <= 200 for q in d1), d1[:5]
        assert any(q[2].get("offset") == "200" for q in d1), d1[:5]
        local_all = await c.get(
            f"/local/v1/projects/{pid}/term-proposals",
            params={"status": "all", "limit": 200, "offset": 0},
        )
        assert local_all.status_code == 200, local_all.text
        assert local_all.json()["counts"]["total"] == 205

        # 本地修改第二页里的候选（D4）→ 推送时列出两页，按 dedupe_key 命中线上候选并 D4 更新，不重复建
        local_one = await c.get(
            f"/local/v1/projects/{pid}/term-proposals",
            params={"status": "all", "limit": 200, "offset": 0, "q": "来源204"},
        )
        local_items = {p["source"]: p for p in local_one.json()["items"]}
        assert local_items["来源204"]["target"] == "译204"
        r = await c.put(
            f"/local/v1/projects/{pid}/term-proposals/{local_items['来源204']['id']}",
            json={"target": "本地改译"},
        )
        assert r.status_code == 200, r.text
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True, res
        assert len(fake.proposals) == 205
        remote = next(p for p in fake.proposals.values() if p["source"] == "来源204")
        assert remote["target"] == "本地改译"
        # 分页取全：来源204 在第二页，用 q 精准查询
        local_one = await c.get(
            f"/local/v1/projects/{pid}/term-proposals",
            params={"status": "all", "limit": 200, "offset": 0, "q": "来源204"},
        )
        one = {p["source"]: p for p in local_one.json()["items"]}
        assert one["来源204"]["target"] == "本地改译"
        local_row = app.state.db.query_one(
            "SELECT online_tpid, dirty FROM term_proposal WHERE pid = ? AND source = ?",
            (pid, "来源204"),
        )
        assert local_row["online_tpid"] == remote["id"] and int(local_row["dirty"] or 0) == 0
        # 第二页（offset=200）的候选也已拉取并映射（来源204 为第 205 条）
        page2 = await c.get(
            f"/local/v1/projects/{pid}/term-proposals",
            params={"status": "all", "limit": 200, "offset": 200},
        )
        assert page2.status_code == 200
        assert any(p["source"] == "来源204" for p in page2.json()["items"])

    _run(tmp_path, go)


def test_empty_participant_relations_are_sanitized_on_push(tmp_path: Path):
    """本地 LLM 摘录可能带「空参与人」称呼关系：推送时过滤，A9 不被线上 400/111 拒绝；本地保留原数据。"""

    async def go(c, app, fake):
        pid = await _mkproject(c, "作品A")
        _bind(app, pid)
        _write_journal(app, pid)
        tsid = await _mkset(c, pid, "主术语")
        await _addterm(
            c,
            pid,
            tsid,
            source="バカ",
            target="笨蛋",
            category="address",
            relations=[
                {"kind": "insult", "formality": "rough"},
                {"speaker": "A", "addressee": "B", "kind": "kinship", "formality": "casual"},
            ],
        )
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True, res
        otsid = next(iter(fake.sets))
        pushed_rels = fake.entries[otsid][0]["relations"]
        assert len(pushed_rels) == 1
        assert pushed_rels[0]["speaker"] == "A" and pushed_rels[0]["addressee"] == "B"
        assert pushed_rels[0]["kind"] == "kinship" and pushed_rels[0]["formality"] == "casual"
        # 本地完整保留 2 条（推送过滤只作用于线上 payload）
        local = await _entry_rows(c, pid, tsid)
        assert len(local[0]["relations"]) == 2
        assert local[0]["relations"][0]["kind"] == "insult"

    _run(tmp_path, go)


def test_proposal_accept_also_sanitizes_empty_participant_relations(tmp_path: Path):
    """旧线上 D5 accept 仍会校验称呼关系参与人；本地已采纳候选推送前也必须过滤，否则同步永远 error。"""

    async def go(c, app, fake):
        pid = await _mkproject(c, "作品A")
        _bind(app, pid)
        _write_journal(app, pid)
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals:ingest",
            json={
                "target_language": "zh-CN",
                "run_id": "run-1",
                "items": [
                    {
                        "source": "下僕",
                        "target": "下僕",
                        "category": "address",
                        "confidence": 0.8,
                        "relations": [{"kind": "insult", "formality": "rough"}],
                    }
                ],
            },
        )
        assert r.status_code == 200, r.text
        props = (await c.get(f"/local/v1/projects/{pid}/term-proposals")).json()["items"]
        proposal = next(p for p in props if p["source"] == "下僕")
        # 本地保留空参与人关系（真实 LLM 摘录形态）
        assert proposal["relations"] and proposal["relations"][0]["kind"] == "insult"
        r = await c.post(
            f"/local/v1/projects/{pid}/term-proposals/{proposal['id']}:accept",
            json={"conflict_policy": "replace"},
        )
        assert r.status_code == 200, r.text

        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True, res
        remote = next(p for p in fake.proposals.values() if p["source"] == "下僕")
        assert remote["status"] == "accepted"
        st = await _status(c, pid=pid)
        assert st["state"] == "synced", st
        otsid = next(iter(fake.sets))
        entry = next(e for e in fake.entries[otsid] if e["source"] == "下僕")
        # 线上采纳时不会收到空参与人关系
        assert entry["relations"] == []
        # 本地仍保留原关系
        local_props = (
            await c.get(f"/local/v1/projects/{pid}/term-proposals", params={"status": "all"})
        ).json()["items"]
        local = next(p for p in local_props if p["id"] == proposal["id"])
        assert local["relations"] and local["relations"][0]["kind"] == "insult"

    _run(tmp_path, go)


def test_worker_auto_push_and_periodic_pull(tmp_path: Path):
    """TermSyncWorker：到期 pending 自动推送（不再被扫描入队重置跳过）；周期拉取线上修改。"""
    import time

    from moeflow_client.terms.sync import TermSyncWorker
    from moeflow_client.upload.server import ServerClient

    async def go(c, app, fake):
        pid = await _mkproject(c, "作品A")
        _bind(app, pid)
        _write_journal(app, pid)
        tsid = await _mkset(c, pid, "主术语")
        await _addterm(c, pid, tsid, source="マリーン", target="玛琳")
        db = app.state.db
        # 模拟升级前遗留：因 A9 空参与人 relations 被线上 400 拒绝的 failed 行。
        # 修复后 worker.start() 会一次性恢复这类已知已修复错误 → 首轮自动补推（无需手动 force）。
        with db.transaction() as conn:
            conn.execute(
                "UPDATE term_outbox SET state = 'failed', attempts = 1, next_retry_at = NULL, "
                "last_error = '线上拒绝（400/111）：请求参数错误: relations 第 1 项至少需要 speaker 或 addressee' "
                "WHERE state = 'pending'"
            )

        def factory():
            return ServerClient(app.state.server, transport=httpx.MockTransport(fake.handler))

        worker = TermSyncWorker(
            db,
            app.state.settings.data_dir,
            client_factory=factory,
            interval_s=0.3,
            pull_interval_s=0.8,
        )
        worker.start()
        try:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                if fake.sets and fake.entries.get(next(iter(fake.sets))):
                    break
                await asyncio.sleep(0.1)
            assert fake.sets, "worker 未自动推送术语集（outbox 仍卡在 pending）"
            otsid = next(iter(fake.sets))
            assert fake.entries[otsid][0]["target"] == "玛琳"
            st = await _status(c, pid=pid)
            assert st["state"] == "synced" and st["pending"] == 0, st

            # 线上修改 → worker 周期拉取（本地无任何 dirty）→ 本地覆盖为线上值
            fake.remote_update_entry(otsid, "マリーン", target="玛琳·远端")
            deadline = time.monotonic() + 8.0
            target = None
            while time.monotonic() < deadline:
                row = db.query_one(
                    "SELECT target FROM term_entry WHERE tsid = ? AND source = ?", (tsid, "マリーン")
                )
                if row is not None and row["target"] == "玛琳·远端":
                    target = row["target"]
                    break
                await asyncio.sleep(0.1)
            assert target == "玛琳·远端", "worker 周期拉取未把线上修改同步回本地"
        finally:
            worker.stop()

    _run(tmp_path, go)


def test_unbound_project_scope_still_syncs_mapped_project_set_schemes(tmp_path: Path):
    """未上传的本地项目，其所在项目集已有线上映射：scope=project 也要同步项目集方案/继承。"""

    async def go(c, app, fake):
        p1 = await _mkproject(c, "已绑定作品")
        _bind(app, p1)
        _write_journal(app, p1)
        s1 = await _mkset(c, p1, "来源术语")
        await _addterm(c, p1, s1, source="マリーン", target="玛琳")
        res = await _sync(c, scope="project", pid=p1)
        assert res["ok"] is True, res
        ps_base = "/local/v1/teams/local-team/project-sets/local-project-set"
        r = await c.post(
            f"{ps_base}/term-schemes",
            json={"name": "项目集方案", "term_set_ids": [s1], "inherit_to_all_projects": True},
        )
        assert r.status_code == 200, r.text
        # 未上传（未绑定）但属于已映射的默认项目集
        p2 = await _mkproject(c, "本地未绑定作品")
        res = await _sync(c, scope="project", pid=p2)
        assert res["ok"] is True, res
        assert len(fake.schemes) == 1
        assert next(iter(fake.schemes.values()))["name"] == "项目集方案"
        # 项目本体的术语没有被误推
        assert all(s["project"]["id"] != "online-never" for s in fake.sets.values())
        local_projects = (await c.get("/local/v1/terms/contexts")).json()
        assert any(p["pid"] == p2 for p in local_projects["project_sets"][0]["projects"])

    _run(tmp_path, go)


def test_selection_sync_push_pull_conflict_and_resolve(tmp_path: Path):
    """B2/B3 显式引用：本地→线上推送、线上→本地拉取、双改冲突及 local/remote 解决。"""

    async def go(c, app, fake):
        fake.project_set_of["online-p2"] = "ps-online"
        fake.project_team["online-p2"] = "team-1"
        p1 = await _mkproject(c, "作品A")
        _bind(app, p1, online_pid="online-p1")
        _write_journal(app, p1, online_pid="online-p1")
        p2 = await _mkproject(c, "作品B")
        _bind(app, p2, online_pid="online-p2")
        s1 = await _mkset(c, p1, "甲术语")
        await _addterm(c, p1, s1, source="源甲", target="译甲")
        s2 = await _mkset(c, p2, "乙术语")
        await _addterm(c, p2, s2, source="源乙", target="译乙")
        res = await _sync(c, scope="all")
        assert res["ok"] is True, res
        online_by_name = {s["name"]: s["id"] for s in fake.sets.values()}
        o_s2 = online_by_name["乙术语"]
        assert online_by_name["甲术语"]
        # 项目集方案（引用项目集内另一项目的术语集 s2）
        ps_base = "/local/v1/teams/local-team/project-sets/local-project-set"
        r = await c.post(
            f"{ps_base}/term-schemes",
            json={"name": "合并方案", "term_set_ids": [s2], "inherit_to_all_projects": False},
        )
        assert r.status_code == 200, r.text
        scid = r.json()["scheme"]["id"]
        res = await _sync(c, scope="project_set", project_set_sid="local-project-set")
        assert res["ok"] is True, res
        osc = next(iter(fake.schemes.values()))

        # 本地选择乙术语集 + 方案 → 推送 B3（线上 id）
        r = await c.put(
            f"/local/v1/projects/{p1}/term-selections?target=zh-CN",
            json={"term_set_ids": [s2], "term_scheme_ids": [scid]},
        )
        assert r.status_code == 200, r.text
        res = await _sync(c, scope="project", pid=p1)
        assert res["ok"] is True, res
        assert fake.selections["online-p1"]["zh-CN"] == {
            "term_set_ids": [o_s2],
            "term_scheme_ids": [osc["id"]],
        }
        st = await _status(c, pid=p1)
        assert st["state"] == "synced" and st["conflicts"] == [], st

        # 线上只保留乙术语集 → 本地干净时拉取覆盖
        fake.remote_set_selection("online-p1", "zh-CN", term_set_ids=[o_s2], term_scheme_ids=[])
        res = await _sync(c, scope="project", pid=p1)
        assert res["ok"] is True, res
        local_sel = (
            await c.get(f"/local/v1/projects/{p1}/term-selections", params={"target": "zh-CN"})
        ).json()
        assert local_sel["term_set_ids"] == [s2] and local_sel["term_scheme_ids"] == []

        # 双改冲突：本地改为只选方案；线上改为仍选集 + 方案 → 不静默覆盖
        r = await c.put(
            f"/local/v1/projects/{p1}/term-selections?target=zh-CN",
            json={"term_set_ids": [], "term_scheme_ids": [scid]},
        )
        assert r.status_code == 200, r.text
        fake.remote_set_selection(
            "online-p1", "zh-CN", term_set_ids=[o_s2], term_scheme_ids=[osc["id"]]
        )
        res = await _sync(c, scope="project", pid=p1)
        st = await _status(c, pid=p1)
        conflicts = [x for x in st["conflicts"] if x.get("entity") == "selection"]
        assert conflicts, st
        cid = conflicts[0]["id"]
        # 选本地优先 → 重新推送本地（只选方案）
        r = await c.post(
            f"/local/v1/terms/conflicts/{cid}:resolve", json={"choice": "local"}
        )
        assert r.status_code == 200, r.text
        assert fake.selections["online-p1"]["zh-CN"] == {
            "term_set_ids": [],
            "term_scheme_ids": [osc["id"]],
        }

        # 再制造冲突，选线上优先 → 本地采用线上（集 + 方案）
        r = await c.put(
            f"/local/v1/projects/{p1}/term-selections?target=zh-CN",
            json={"term_set_ids": [s2], "term_scheme_ids": []},
        )
        assert r.status_code == 200, r.text
        fake.remote_set_selection(
            "online-p1", "zh-CN", term_set_ids=[o_s2], term_scheme_ids=[osc["id"]]
        )
        res = await _sync(c, scope="project", pid=p1)
        st = await _status(c, pid=p1)
        conflicts = [x for x in st["conflicts"] if x.get("entity") == "selection"]
        assert conflicts, st
        r = await c.post(
            f"/local/v1/terms/conflicts/{conflicts[0]['id']}:resolve", json={"choice": "remote"}
        )
        assert r.status_code == 200, r.text
        local_sel = (
            await c.get(f"/local/v1/projects/{p1}/term-selections", params={"target": "zh-CN"})
        ).json()
        assert local_sel["term_set_ids"] == [s2] and local_sel["term_scheme_ids"] == [scid]
        st = await _status(c, pid=p1)
        assert st["state"] == "synced" and st["conflicts"] == [], st

        # 线上引用了本地无法映射的 id：拉取保留在快照，本地选择不报错；本地上行时该 id 不被误删
        fake.remote_set_selection(
            "online-p1",
            "zh-CN",
            term_set_ids=[o_s2, "ts-other-client"],
            term_scheme_ids=[osc["id"]],
        )
        res = await _sync(c, scope="project", pid=p1)
        assert res["ok"] is True, res
        local_sel = (
            await c.get(f"/local/v1/projects/{p1}/term-selections", params={"target": "zh-CN"})
        ).json()
        assert local_sel["term_set_ids"] == [s2]
        # 本地改动方案选择为空 → 推送时保留未知线上 id
        r = await c.put(
            f"/local/v1/projects/{p1}/term-selections?target=zh-CN",
            json={"term_set_ids": [], "term_scheme_ids": []},
        )
        assert r.status_code == 200, r.text
        res = await _sync(c, scope="project", pid=p1)
        assert res["ok"] is True, res
        assert fake.selections["online-p1"]["zh-CN"] == {
            "term_set_ids": ["ts-other-client"],
            "term_scheme_ids": [],
        }

    _run(tmp_path, go)


def test_enqueue_project_terms_after_upload_hook(tmp_path: Path):
    """上传完成钩子：绑定后把本地既有 dirty 术语集/候选/显式引用补入 outbox（不发起网络请求）。"""

    async def go(c, app, fake):
        pid = await _mkproject(c, "作品A")
        tsid = await _mkset(c, pid, "主术语")
        await _addterm(c, pid, tsid, source="マリーン", target="玛琳")
        st = await _status(c, pid=pid)
        assert st["state"] == "local_only" and st["pending"] == 0 and st["items"] == []
        _bind(app, pid)
        db = app.state.db
        from moeflow_client.terms import sync as term_sync

        queued = term_sync.enqueue_project_terms(db, pid)
        assert queued["sets"] >= 1, queued
        rows = db.query_all("SELECT op, state FROM term_outbox WHERE pid = ?", (pid,))
        assert any(r["op"] == "ts.push" and r["state"] == "pending" for r in rows), rows
        assert fake.requests == []  # 钩子只入队，不发网络请求
        res = await _sync(c, scope="project", pid=pid)
        assert res["ok"] is True and fake.sets, res
        assert fake.entries[next(iter(fake.sets))][0]["target"] == "玛琳"

    _run(tmp_path, go)
