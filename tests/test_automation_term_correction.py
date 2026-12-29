"""task-48 · 术语库 → 既有译文纠错（`/automation/term-corrections/plan|apply`）测试。

真实 DB + 真实 term-core service（临时 workspace，不写 `.demo`）：
* plan 只读：已审核术语命中且译文未用 target → 已知旧译（候选 variants/accepted 候选）→ replace；
  无已知旧译 → flag；不调用 LLM；
* apply 默认只应用 kind=replace + safe=true + content 行；proofread_content 非空默认跳过；
  force/include_proofread 才写校对内容；写 content 不碰 proofread_content；
* 幂等、dry_run、slids allowlist、only_safe=false（短变体）、dirty/touch、同步钩子、事务回滚。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_automation import (  # noqa: E402
    Api,
    add_translation,
    api,
    app,
    create_source,
    llm,
    make_app,
    new_project,
    setup_profile,
    upload_file,
)

from moeflow_client.automation import term_correction  # noqa: E402

P = "/automation/term-corrections"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _translation_row(app, slid: str) -> dict:
    row = app.state.db.query_one(
        "SELECT * FROM translation WHERE slid = ? AND target_language = ?", (slid, "zh-CN")
    )
    assert row is not None, f"translation not found for {slid}"
    return dict(row)


def _seed_terms_with_variants(
    api: Api,
    pid: str,
    *,
    source: str,
    target: str,
    variants: list[dict] | None = None,
    aliases: list[str] | None = None,
    category: str = "character",
) -> None:
    """D2 ingest（带 variants）→ D7 采纳（真实术语库 resolver 可见）。"""
    item: dict = {
        "source": source,
        "target": target,
        "category": category,
        "confidence": 0.9,
        "evidence": [{"i": 0, "quote": source}],
    }
    if variants:
        item["variants"] = variants
    if aliases:
        item["aliases"] = aliases
    res = api.post(
        f"/projects/{pid}/term-proposals:ingest",
        json={"target_language": "zh-CN", "run_id": "seed-correction", "items": [item]},
    )
    assert res.status_code == 200, res.text
    ids = [entry["id"] for entry in res.json()["items"]]
    assert ids
    accepted = api.post(
        f"/projects/{pid}/term-proposals:accept-batch",
        json={"ids": ids, "conflict_policy": "replace"},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["accepted"] == 1


def _plan(api: Api, pid: str, **extra) -> dict:
    res = api.post(f"{P}/plan", json={"project_id": pid, "target_language": "zh-CN", **extra})
    assert res.status_code == 200, res.text
    return res.json()


def _apply(api: Api, pid: str, **extra) -> dict:
    res = api.post(f"{P}/apply", json={"project_id": pid, "target_language": "zh-CN", **extra})
    assert res.status_code == 200, res.text
    return res.json()


def _by_slide(plan: dict) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for item in plan["items"]:
        out.setdefault(item["slid"], []).append(item)
    return out


def _setup(api: Api, app, name: str = "术语纠错"):
    profile_id = setup_profile(api)
    pid = new_project(api, name=name)["id"]
    f1 = upload_file(api, pid, "p01.png")["id"]
    f2 = upload_file(api, pid, "p02.png")["id"]
    return profile_id, pid, f1, f2


# ===========================================================================
# 1. plan / apply 核心安全策略
# ===========================================================================
def test_plan_and_apply_safe_replace_flag_and_proofread_protection(api: Api, app, llm, monkeypatch):
    _profile_id, pid, f1, f2 = _setup(api, app)
    _seed_terms_with_variants(
        api,
        pid,
        source="マリーン",
        target="玛琳",
        variants=[{"target": "玛丽恩", "count": 1, "confidence": 0.6}],
        aliases=["マリン"],
    )
    s1 = create_source(api, f1, content="マリーン！")["id"]
    s2 = create_source(api, f1, content="マリーン、待って！")["id"]
    s3 = create_source(api, f1, content="マリーンのこと")["id"]
    s5 = create_source(api, f1, content="マリン！")["id"]
    add_translation(api, s1, "玛丽恩！")
    add_translation(api, s2, "玛琳，等等！")
    add_translation(api, s3, "那个人的事")
    add_translation(api, s5, "玛丽恩！")
    s4 = create_source(api, f2, content="マリーン！")["id"]
    add_translation(api, s4, "旧译文")
    tl4 = _translation_row(app, s4)["tlid"]
    assert api.put(f"/translations/{tl4}", json={"proofread_content": "玛丽恩！"}).status_code == 200

    # ---- plan：只读；不调用 LLM -------------------------------------------------
    llm.requests.clear()
    plan = _plan(api, pid)
    assert llm.requests == []
    assert plan["available"] is True
    assert plan["revision"].startswith("tg2:")
    assert plan["target_language"] == "zh-CN"
    counts = plan["counts"]
    assert counts["translations_scanned"] == 5
    assert counts["terms_checked"] == 1
    assert counts["source_matched"] == 4
    assert counts["terms_used"] == 1
    assert counts["replace"] == 3 and counts["flag"] == 1
    assert counts["safe_replace"] == 3 and counts["unsafe_replace"] == 0
    assert counts["proofread_protected"] == 1
    assert counts["items"] == 4
    assert len(plan["items"]) == 4
    by_slid = _by_slide(plan)
    i1 = by_slid[s1][0]
    assert i1["kind"] == "replace" and i1["safe"] is True
    assert i1["field"] == "content" and i1["suggested"] == "玛琳！"
    assert i1["current"] == "玛丽恩！" and i1["apply_blocked"] is None
    assert i1["reason"] == "known_variant_replaced"
    assert i1["replacements"] == [{"from": "玛丽恩", "to": "玛琳", "count": 1}]
    assert i1["term"]["source"] == "マリーン" and i1["term"]["target"] == "玛琳"
    assert i1["term"]["aliases"] == ["マリン"]
    # 别名匹配（マリン）
    i5 = by_slid[s5][0]
    assert i5["kind"] == "replace" and i5["suggested"] == "玛琳！"
    # 无已知旧译 → flag
    i3 = by_slid[s3][0]
    assert i3["kind"] == "flag" and i3["suggested"] is None and i3["safe"] is False
    assert i3["reason"] == "no_known_old_translation"
    assert i3["apply_blocked"] == "flag_requires_judgement"
    assert i3["replacements"] == []
    # 校对内容非空 → 针对 proofread 字段，默认 apply_blocked=proofread_protected
    i4 = by_slid[s4][0]
    assert i4["field"] == "proofread" and i4["kind"] == "replace"
    assert i4["current"] == "玛丽恩！" and i4["suggested"] == "玛琳！"
    assert i4["apply_blocked"] == "proofread_protected"
    # 已使用 target 的框（s2）不产生条目
    assert s2 not in by_slid
    # plan 只读
    assert _translation_row(app, s1)["content"] == "玛丽恩！"
    assert _translation_row(app, s4)["proofread_content"] == "玛丽恩！"
    assert _translation_row(app, s4)["content"] == "旧译文"

    # slids / file_ids 范围
    plan_s1 = _plan(api, pid, slids=[s1])
    assert [item["slid"] for item in plan_s1["items"]] == [s1]
    plan_f1 = _plan(api, pid, file_ids=[f1])
    assert {item["slid"] for item in plan_f1["items"]} == {s1, s3, s5}
    plan_f2 = _plan(api, pid, file_ids=[f2])
    assert [item["slid"] for item in plan_f2["items"]] == [s4]

    # ---- apply 默认：只应用 safe replace 的 content 行 ---------------------------
    hooks: list[tuple[str, str]] = []
    monkeypatch.setattr(
        term_correction,
        "_translation_touched",
        lambda db, tlid, *, request=None, kind="translation": hooks.append((tlid, kind)),
    )
    applied = _apply(api, pid)
    assert applied["applied"] == 2 and applied["updated"] == 2
    assert applied["skipped"] == 2
    assert applied["skipped_proofread"] == 1
    assert applied["skipped_flag"] == 1
    assert applied["skipped_unsafe"] == 0 and applied["skipped_stale"] == 0
    assert len(applied["items"]) == 2
    applied_slids = {item["slid"] for item in applied["items"]}
    assert applied_slids == {s1, s5}
    for item in applied["items"]:
        assert item["before"] == "玛丽恩！" and item["after"] == "玛琳！"
        assert item["field"] == "content"
        assert item["terms"][0]["target"] == "玛琳"
    # DB：content 已替换；proofread 未被默认 apply 改动
    row1 = _translation_row(app, s1)
    assert row1["content"] == "玛琳！" and row1["proofread_content"] == ""
    assert row1["dirty"] == 1
    row5 = _translation_row(app, s5)
    assert row5["content"] == "玛琳！"
    row3 = _translation_row(app, s3)
    assert row3["content"] == "那个人的事"
    row4 = _translation_row(app, s4)
    assert row4["content"] == "旧译文" and row4["proofread_content"] == "玛丽恩！"
    # dirty / touch
    f1_row = app.state.db.query_one("SELECT dirty FROM file WHERE fid = ?", (f1,))
    assert int(f1_row["dirty"]) == 1
    # 同步钩子：与手动改译文同一路径（只对实际写入的行）
    assert {tlid for tlid, _kind in hooks} == {row1["tlid"], row5["tlid"]}
    assert all(kind == "translation" for _tlid, kind in hooks)

    # ---- 幂等：第二次 apply 0 条 -------------------------------------------------
    hooks.clear()
    again = _apply(api, pid)
    assert again["applied"] == 0 and again["items"] == []
    assert again["skipped"] == 2  # 只剩 s3 的 flag / s4 proofread 仍 blocked
    assert again["skipped_flag"] == 1 and again["skipped_proofread"] == 1
    assert hooks == []
    assert _translation_row(app, s1)["content"] == "玛琳！"

    # ---- force=true：显式允许写 proofread_content（不改 content） -----------------
    forced = _apply(api, pid, force=True, slids=[s4])
    assert forced["applied"] == 1
    assert forced["items"][0]["field"] == "proofread"
    assert forced["items"][0]["before"] == "玛丽恩！" and forced["items"][0]["after"] == "玛琳！"
    row4b = _translation_row(app, s4)
    assert row4b["content"] == "旧译文"
    assert row4b["proofread_content"] == "玛琳！"
    assert hooks and hooks[-1][0] == tl4 and hooks[-1][1] == "proofread"
    # 再次 apply force → 0（幂等；proofread 已含 target）
    assert _apply(api, pid, force=True)["applied"] == 0

    # ---- dry_run / slids allowlist ----------------------------------------------
    s6 = create_source(api, f2, content="マリーン！")["id"]
    add_translation(api, s6, "玛丽恩！")
    dry = _apply(api, pid, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["applied"] == 0 and dry["would_apply"] == 1
    assert [item["slid"] for item in dry["items"]] == [s6]
    assert _translation_row(app, s6)["content"] == "玛丽恩！"
    # allowlist 不含 s6 → 不应用
    assert _apply(api, pid, slids=[s1])["applied"] == 0
    assert _translation_row(app, s6)["content"] == "玛丽恩！"
    only6 = _apply(api, pid, slids=[s6])
    assert only6["applied"] == 1 and only6["items"][0]["slid"] == s6
    assert _translation_row(app, s6)["content"] == "玛琳！"


def test_unsafe_short_variant_requires_only_safe_false(api: Api, app, llm):
    _profile_id, pid, f1, _f2 = _setup(api, app, name="术语纠错-短变体")
    _seed_terms_with_variants(
        api,
        pid,
        source="タカシ",
        target="拓海",
        variants=[{"target": "拓", "count": 1, "confidence": 0.5}],
    )
    s1 = create_source(api, f1, content="タカシ！")["id"]
    add_translation(api, s1, "拓！")
    plan = _plan(api, pid)
    item = plan["items"][0]
    assert item["kind"] == "replace" and item["safe"] is False
    assert item["reason"] == "variant_too_short"
    assert item["apply_blocked"] == "unsafe_variant"
    assert item["suggested"] == "拓海！"
    assert plan["counts"]["unsafe_replace"] == 1 and plan["counts"]["safe_replace"] == 0

    # 默认 only_safe=true → 不应用
    default = _apply(api, pid)
    assert default["applied"] == 0
    assert default["skipped_unsafe"] == 1
    assert _translation_row(app, s1)["content"] == "拓！"
    # only_safe=false → 显式允许短变体替换
    forced = _apply(api, pid, only_safe=False)
    assert forced["applied"] == 1
    assert forced["items"][0]["after"] == "拓海！"
    assert _translation_row(app, s1)["content"] == "拓海！"
    assert forced["skipped_unsafe"] == 0
    assert llm.requests == []


def test_apply_transaction_rolls_back_all_rows_on_failure(api: Api, app, llm):
    _profile_id, pid, f1, _f2 = _setup(api, app, name="术语纠错-事务")
    _seed_terms_with_variants(
        api,
        pid,
        source="マリーン",
        target="玛琳",
        variants=[{"target": "玛丽恩", "count": 1, "confidence": 0.7}],
    )
    s1 = create_source(api, f1, content="マリーン！")["id"]
    s2 = create_source(api, f1, content="マリーン！")["id"]
    add_translation(api, s1, "玛丽恩！")
    add_translation(api, s2, "玛丽恩！")
    # 第二行（s2）更新时触发 ABORT → 整个 apply 事务回滚（s1 也不能被改）
    with app.state.db.transaction() as conn:
        conn.execute(
            "CREATE TRIGGER fail_corr_s2 BEFORE UPDATE ON translation "
            f"WHEN NEW.slid = '{s2}' BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
    try:
        failed = False
        try:
            res = api.post(f"{P}/apply", json={"project_id": pid, "target_language": "zh-CN"})
            failed = res.status_code >= 500
        except Exception:  # noqa: BLE001 - ASGITransport 默认把服务端异常抛出
            failed = True
        assert failed, "事务应因触发器失败"
    finally:
        with app.state.db.transaction() as conn:
            conn.execute("DROP TRIGGER IF EXISTS fail_corr_s2")
    # 回滚：两行都保持旧译文
    assert _translation_row(app, s1)["content"] == "玛丽恩！"
    assert _translation_row(app, s2)["content"] == "玛丽恩！"
    assert llm.requests == []
    # 触发器移除后可正常应用
    assert _apply(api, pid)["applied"] == 2
    assert _translation_row(app, s1)["content"] == "玛琳！"
    assert _translation_row(app, s2)["content"] == "玛琳！"


def test_correction_errors_scope_and_unknown_variants(api: Api, app, llm):
    _profile_id, pid, f1, _f2 = _setup(api, app, name="术语纠错-校验")
    other_pid = new_project(api, name="别项目")["id"]
    other_fid = upload_file(api, other_pid, "x.png")["id"]
    other_slid = create_source(api, other_fid, content="マリーン！")["id"]

    # 缺省（无术语库）/无变体：只 flag
    s1 = create_source(api, f1, content="マリーン！")["id"]
    add_translation(api, s1, "玛丽恩！")
    empty_plan = _plan(api, pid)
    assert empty_plan["items"] == []
    assert empty_plan["counts"]["terms_checked"] == 0

    # 普通已审核术语（无 variants）→ 译文未用 target → flag（不猜测）
    res = api.post(f"/projects/{pid}/term-sets", json={"name": "手工集", "target_language": "zh-CN"})
    tsid = res.json()["term_set"]["id"]
    api.put(
        f"/projects/{pid}/term-sets/{tsid}/terms:batch",
        json={"terms": [{"source": "マリーン", "target": "玛琳", "category": "character"}]},
    )
    plan = _plan(api, pid)
    assert [i["kind"] for i in plan["items"]] == ["flag"]
    assert plan["items"][0]["suggested"] is None
    assert _apply(api, pid)["applied"] == 0
    assert _translation_row(app, s1)["content"] == "玛丽恩！"

    # 校验错误
    bad_project = api.post(f"{P}/plan", json={"project_id": "p_nope", "target_language": "zh-CN"})
    assert bad_project.status_code in {400, 404}
    bad_lang = api.post(f"{P}/plan", json={"project_id": pid, "target_language": "en"})
    assert bad_lang.status_code == 422
    assert bad_lang.json()["code"] == "AUTOMATION_TARGET_LANGUAGE_INVALID"
    bad_file = api.post(
        f"{P}/plan", json={"project_id": pid, "target_language": "zh-CN", "file_ids": [other_fid]}
    )
    assert bad_file.status_code == 422
    assert bad_file.json()["code"] == "AUTOMATION_FILE_NOT_IN_PROJECT"
    bad_slid = api.post(
        f"{P}/plan", json={"project_id": pid, "target_language": "zh-CN", "slids": [other_slid]}
    )
    assert bad_slid.status_code == 422
    assert bad_slid.json()["code"] == "TERM_CORRECTION_SLID_INVALID"
    bad_slid404 = api.post(
        f"{P}/apply", json={"project_id": pid, "target_language": "zh-CN", "slids": ["s_nope"]}
    )
    assert bad_slid404.status_code == 404
    assert llm.requests == []
