"""task-48 · 术语库 LLM 侧测试（prompt 块 / options / run glossary / 抽取 / 自动审核 / preview）。

* 纯函数：composer 块顺序与旧输出不变、options 规范化/降级、terms 校验、渲染/预算。
* 集成（真实本机 DB + 真实 term-core `terms.service`，临时 workspace，不触碰 `.demo`）：
  auto 多页→下一轮复用、manual 只进候选、locked 冲突不覆盖、待审候选注入/自动确认、
  text_llm 降级 apply、one-shot（mark+ocr+translate）前向一致、legacy vision、
  fill 零调用仍校验、presets options、options 摘要、prompt-preview 与 runtime 同 composer。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_automation import (  # noqa: E402
    Api,
    FakeLLM,
    add_translation,
    api,
    app,
    create_source,
    llm,
    make_app,
    model_ref,
    new_project,
    post_run,
    setup_profile,
    stages,
    upload_file,
    wait_run,
)

from moeflow_client.automation import term_flow  # noqa: E402
from moeflow_client.automation.llm_prompts import (  # noqa: E402
    GLOSSARY_OUTPUT_CLAUSE,
    TASK_BLOCKS,
    TRANSLATE_KINDS,
    _task_sequence,
    compose_prompt,
)
from moeflow_client.automation.term_flow import (  # noqa: E402
    GLOSSARY_MAX_CHARS,
    NO_GLOSSARY_TEXT,
    GlossaryOptionsError,
    GlossaryPlan,
    RunGlossary,
    normalize_glossary_options,
    parse_extracted_terms,
    resolve_glossary_plan,
)

P = "/automation"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _run(api: Api, payload: dict) -> tuple[dict, dict]:
    body = post_run(api, payload)
    return body, wait_run(api, body["id"])


def seed_terms(
    api: Api,
    pid: str,
    entries: list[dict],
    *,
    target: str = "zh-CN",
    name: str = "测试术语集",
) -> str:
    res = api.post(f"/projects/{pid}/term-sets", json={"name": name, "target_language": target})
    assert res.status_code == 200, res.text
    tsid = res.json()["term_set"]["id"]
    if entries:
        res2 = api.put(f"/projects/{pid}/term-sets/{tsid}/terms:batch", json={"terms": entries})
        assert res2.status_code == 200, res2.text
    return tsid


def seed_pending(api: Api, pid: str, items: list[dict], *, target: str = "zh-CN", run_id: str = "seed-run") -> list[dict]:
    res = api.post(
        f"/projects/{pid}/term-proposals:ingest",
        json={"target_language": target, "run_id": run_id, "items": items},
    )
    assert res.status_code == 200, res.text
    return res.json()["items"]


def pending_proposals(api: Api, pid: str, target: str = "zh-CN") -> list[dict]:
    res = api.get(f"/projects/{pid}/term-proposals", params={"target_language": target, "status": "pending"})
    assert res.status_code == 200, res.text
    return res.json()["items"]


def glossary_of(api: Api, pid: str, target: str = "zh-CN") -> dict:
    res = api.get(f"/projects/{pid}/glossary", params={"target": target})
    assert res.status_code == 200, res.text
    return res.json()


def glossary_terms(run: dict) -> dict:
    return run["glossary"]


def _term_payload(result: str) -> str:
    return "json:" + result


# ===========================================================================
# 1. 纯函数：composer / options / terms 校验 / 渲染
# ===========================================================================
def test_composer_glossary_blocks_order_and_off_unchanged():
    flags = {"source": True, "boxes": True, "order": True}
    base = compose_prompt(kind="translate_vision", checks=flags)
    same = compose_prompt(kind="translate_vision", checks=flags, glossary=None)
    assert same["system_prompt"] == base["system_prompt"]
    assert [b["id"] for b in same["blocks"]] == [b["id"] for b in base["blocks"]]
    assert "术语库" not in base["system_prompt"]
    assert base["contract_key"] == "vision_check_order"

    # apply only：主任务 → task_glossary → 检查/重排 → 契约；无 terms 子句
    text = "【本轮术语表】共 1 条（已审核 1 · 候选 0）— 命中原文/别名时统一使用；[候选] 优先沿用\n[角色] マリーン → 玛琳"
    apply_only = compose_prompt(
        kind="translate_vision",
        checks=flags,
        glossary={"apply": True, "extract": False},
        variables={"glossary": text, "glossary_count": "1"},
    )
    ids = [b["id"] for b in apply_only["blocks"]]
    assert ids == [
        "base",
        "schema",
        "task:translate_vision",
        "task:task_glossary",
        "task:task_check_source",
        "task:task_check_boxes",
        "task:task_reorder",
        "contract",
    ]
    assert "术语库 · 统一用词（已开启）" in apply_only["system_prompt"]
    assert text in apply_only["system_prompt"]
    assert "摘录新术语" not in apply_only["system_prompt"]
    assert GLOSSARY_OUTPUT_CLAUSE not in apply_only["system_prompt"]
    assert apply_only["contract_key"] == "vision_check_order"

    # apply + extract：顺序 main → glossary → extract → checks → 契约；契约末尾追加 terms 子句
    both = compose_prompt(
        kind="translate_vision",
        checks={"source": True, "boxes": False, "order": False},
        glossary={"apply": True, "extract": True},
        variables={"glossary": text, "glossary_count": "1"},
    )
    assert [b["id"] for b in both["blocks"]] == [
        "base",
        "schema",
        "task:translate_vision",
        "task:task_glossary",
        "task:task_glossary_extract",
        "task:task_check_source",
        "contract",
    ]
    both_contract = next(b for b in both["blocks"] if b["id"] == "contract")
    assert both_contract["key"] == "vision_check"
    assert both_contract["text"].endswith(GLOSSARY_OUTPUT_CLAUSE)
    assert "terms" in both_contract["text"]

    # extract only（无 apply）：没有 task_glossary，但仍有 extract + 契约子句
    extract_only = compose_prompt(
        kind="translate_vision",
        checks=None,
        glossary={"apply": False, "extract": True},
    )
    assert [b["id"] for b in extract_only["blocks"]] == [
        "base",
        "schema",
        "task:translate_vision",
        "task:task_glossary_extract",
        "contract",
    ]
    extract_contract = next(b for b in extract_only["blocks"] if b["id"] == "contract")
    assert GLOSSARY_OUTPUT_CLAUSE in extract_contract["text"]

    # 非翻译 kind：忽略 glossary（mark 输出不变）
    mark_base = compose_prompt(kind="mark", checks=None)
    mark_with = compose_prompt(kind="mark", checks=None, glossary={"apply": True, "extract": True})
    assert mark_with["system_prompt"] == mark_base["system_prompt"]

    # 所有翻译 kind 都接受 apply；extract 仅限可读到原文/画面的形态（text_llm 只 apply）
    assert "translate_text" in TRANSLATE_KINDS
    seq_tt = _task_sequence("translate_text", None, {"apply": True, "extract": True})
    assert seq_tt == ["translate_text", "task_glossary"]

    # 旧自定义 prompt：仍保留整段自定义；glossary 块附加其后 + extract 契约子句
    custom = compose_prompt(
        kind="translate_vision",
        custom="旧自定义翻译提示词",
        checks={"source": False, "boxes": False, "order": False},
        glossary={"apply": True, "extract": True},
        variables={"glossary": text},
    )
    assert [b["id"] for b in custom["blocks"]] == [
        "task:custom",
        "task:task_glossary",
        "task:task_glossary_extract",
        "contract",
    ]
    assert custom["system_prompt"].startswith("旧自定义翻译提示词")
    assert GLOSSARY_OUTPUT_CLAUSE in custom["blocks"][-1]["text"]

    # 自定义 + 检查 + glossary：契约块追加 terms 子句
    custom_checks = compose_prompt(
        kind="translate_vision",
        custom="自定义检查翻译",
        checks={"source": True, "boxes": False, "order": False},
        glossary={"apply": True, "extract": True},
    )
    assert [b["id"] for b in custom_checks["blocks"]] == [
        "task:custom",
        "task:task_glossary",
        "task:task_glossary_extract",
        "task:task_check_source",
        "contract",
    ]
    assert GLOSSARY_OUTPUT_CLAUSE in custom_checks["blocks"][-1]["text"]
    assert custom_checks["blocks"][-1]["key"] == "vision_check"

    # {{glossary}} 变量：默认不产生 unknown 警告；运行时渲染进块
    var_result = compose_prompt(kind="translate_vision", custom="参考 {{glossary}} / {{glossary_count}}")
    assert "{{glossary}}" not in var_result["system_prompt"]
    assert "（暂无术语表；保持新专名前后一致）" in var_result["system_prompt"]
    assert not any("glossary" in w for w in var_result["warnings"])
    assert "摘录新术语" in TASK_BLOCKS["task_glossary_extract"]


def test_normalize_glossary_options_plan_and_errors():
    defaults = normalize_glossary_options(None)
    assert defaults == {
        "mode": "off",
        "review_mode": "manual",
        "include_pending_candidates": True,
        "max_entries": 80,
    }
    assert normalize_glossary_options(
        {"mode": "extract_apply", "review_mode": "auto", "include_pending_candidates": "false", "max_entries": "30"}
    ) == {"mode": "extract_apply", "review_mode": "auto", "include_pending_candidates": False, "max_entries": 30}

    for bad_mode in ("prepass", "all", "", "EXTRACT"):
        with pytest.raises(GlossaryOptionsError) as excinfo:
            normalize_glossary_options({"mode": bad_mode})
        assert excinfo.value.code == "AUTOMATION_GLOSSARY_MODE_INVALID"
    with pytest.raises(GlossaryOptionsError) as excinfo:
        normalize_glossary_options({"review_mode": "later"})
    assert excinfo.value.code == "AUTOMATION_GLOSSARY_OPTIONS_INVALID"
    for bad in (-1, 201, "x", True, 1.5):
        with pytest.raises(GlossaryOptionsError):
            normalize_glossary_options({"max_entries": bad})
    with pytest.raises(GlossaryOptionsError):
        normalize_glossary_options({"include_pending_candidates": "maybe"})

    # 缺省/None → off；requested=False 不回显
    off = resolve_glossary_plan(None, requested=False, translate_on=True, translate_tool="vision_llm")
    assert off.mode == "off" and not off.requested and off.echo()["mode"] == "off"
    # text_llm：extract_apply → apply
    downgraded = resolve_glossary_plan(
        {"mode": "extract_apply", "review_mode": "auto"},
        requested=True,
        translate_on=True,
        translate_tool="text_llm",
    )
    assert downgraded.mode == "apply"
    assert downgraded.downgraded == "text_llm"
    assert downgraded.echo() == {
        "mode": "apply",
        "review_mode": "auto",
        "include_pending_candidates": True,
        "max_entries": 80,
        "requested_mode": "extract_apply",
        "downgraded": "text_llm",
    }
    # 无翻译步 → off
    none_tr = resolve_glossary_plan(
        {"mode": "apply"}, requested=True, translate_on=False, translate_tool=None
    )
    assert none_tr.mode == "off" and none_tr.downgraded == "no_translate_step"
    assert none_tr.echo()["requested_mode"] == "apply"


def test_parse_extracted_terms_validation_and_dedupe():
    parsed = parse_extracted_terms("not-a-list")
    assert parsed.invalid == 1 and parsed.items == []

    parsed = parse_extracted_terms(None)
    assert parsed.invalid == 0 and parsed.items == []

    raw = [
        "not-a-dict",
        {"source": "", "target": "x"},
        {"source": "a" * 200, "target": "x"},
        {"source": "x", "target": ""},
    ]
    parsed = parse_extracted_terms(raw)
    assert parsed.invalid == 4 and parsed.items == []

    valid = {
        "source": "お兄ちゃん",
        "aliases": ["おにいちゃん", "お兄ちゃん", "", "おにいちゃん"],
        "category": "称呼",  # → address（修正）
        "target": "哥哥",
        "confidence": 1.7,  # clamp 1.0
        "role": {"speaker": "マリーン", "addressee": "タカシ", "kind": "kinship", "formality": "casual"},
        "evidence": [
            {"i": 1, "quote": "お兄ちゃん、待って！"},
            {"i": "bad", "quote": "x"},
            {"i": 2, "quote": ""},
            {"i": 3, "quote": "a" * 80},
            {"i": 4, "quote": "extra"},
        ],
    }
    parsed = parse_extracted_terms([valid])
    assert parsed.invalid == 0 and parsed.fixed == 1 and len(parsed.items) == 1
    item = parsed.items[0]
    assert item["category"] == "address"
    assert item["aliases"] == ["おにいちゃん"]
    assert item["confidence"] == 1.0
    assert item["role"] == {"speaker": "マリーン", "addressee": "タカシ", "kind": "kinship", "formality": "casual"}
    assert item["relations"] == [item["role"]]
    assert len(item["evidence"]) == 3
    assert item["evidence"][0] == {"i": 1, "quote": "お兄ちゃん、待って！"}
    assert item["evidence"][1] == {"quote": "x"}
    assert item["evidence"][2] == {"i": 2}

    # 非 address 不采信 role；未知 category → concept；confidence 缺省 0.5
    parsed = parse_extracted_terms(
        [
            {"source": "蒼穹砕き", "target": "苍穹碎击", "category": "bogus", "role": {"speaker": "A"}},
            {"source": "王都アルド", "target": "阿尔德王都"},
        ]
    )
    assert [i["category"] for i in parsed.items] == ["concept", "concept"]
    assert parsed.items[0]["role"] is None and parsed.items[0]["relations"] == []
    assert parsed.items[0]["confidence"] == 0.5

    # 同页重复 source：合并证据、保留首 target、异 target 进 variants
    parsed = parse_extracted_terms(
        [
            {"source": "マリーン", "target": "玛琳", "aliases": ["マリン"], "evidence": [{"i": 0, "quote": "マリーン"}]},
            {"source": "マリーン", "target": "玛丽恩", "aliases": ["マリン"], "evidence": [{"i": 1, "quote": "マリーン！"}]},
        ]
    )
    assert len(parsed.items) == 1 and parsed.duplicates == 1
    assert parsed.items[0]["target"] == "玛琳"
    assert parsed.items[0]["variants"] == [{"target": "玛丽恩", "count": 1, "confidence": 0.5}]
    assert len(parsed.items[0]["evidence"]) == 2
    assert len(parsed.variant_notes) == 1

    # 超过 20 条截断
    many = [{"source": f"語{i}", "target": f"词{i}"} for i in range(25)]
    parsed = parse_extracted_terms(many)
    assert len(parsed.items) == 20 and parsed.truncated == 5


def test_render_glossary_format_priority_and_budget():
    plan = GlossaryPlan(mode="apply", review_mode="manual", max_entries=2)
    g = RunGlossary.from_records(
        plan=plan,
        approved=[
            {"source": "王都アルド", "target": "阿尔德王都", "category": "place"},
            {"source": "マリーン", "target": "玛琳", "aliases": ["マリン"], "category": "character", "gender": "female", "locked": True},
        ],
        pending=[
            {"id": "tp1", "source": "お兄ちゃん", "target": "哥哥", "category": "address",
             "relations": [{"speaker": "マリーン", "addressee": "タカシ", "kind": "kinship", "formality": "casual"}]},
        ],
    )
    text = g.render()
    assert text.startswith("【本轮术语表】共 3 条（已审核 2 · 候选 1）")
    assert "[锁定][角色] マリーン → 玛琳（别名：マリン；性别：女）" in text
    assert "[地名] 王都アルド → 阿尔德王都" in text
    assert "[候选][称呼] お兄ちゃん → 哥哥（マリーン→タカシ，亲属·随意）" in text
    # 锁定优先 → 角色先于地名
    assert text.index("マリーン → 玛琳") < text.index("王都アルド")
    assert g.count() == 3

    # 空表 → 占位文本
    empty = RunGlossary.from_records(plan=GlossaryPlan(mode="apply"), approved=[], pending=[])
    assert empty.render() == NO_GLOSSARY_TEXT

    # max_entries 限制已审核注入（候选仍可注入）；超出的计入 truncated_entries
    limited = RunGlossary.from_records(
        plan=GlossaryPlan(mode="apply", max_entries=1),
        approved=[
            {"source": "A", "target": "甲", "category": "character"},
            {"source": "B", "target": "乙", "category": "place"},
        ],
    )
    snap = limited.snapshot()
    assert snap["approved_injected"] == 1 and snap["truncated_entries"] == 1

    # 字符预算：超长表被截断（锁定先保留）
    many = [
        {"source": f"固有名{i}", "target": "译名" + "很长" * 20, "category": "concept", "locked": i == 0}
        for i in range(200)
    ]
    big = RunGlossary.from_records(plan=GlossaryPlan(mode="apply", max_entries=200), approved=many)
    big_text = big.render()
    assert len(big_text) <= GLOSSARY_MAX_CHARS + 80
    assert big.snapshot()["truncated_entries"] > 0
    assert "固有名0" in big_text


# ===========================================================================
# 2. 运行集成：auto / manual / locked / pending / text / one-shot / fill
# ===========================================================================
def test_auto_mode_extract_apply_multipage_and_next_run(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-auto")["id"]
    f1 = upload_file(api, pid, "p01.png")["id"]
    f2 = upload_file(api, pid, "p02.png")["id"]
    create_source(api, f1, content="マリーン！")
    create_source(api, f2, content="マリーン、待って！")
    options = {
        "glossary": {"mode": "extract_apply", "review_mode": "auto"},
        "translate_checks": {"source": True, "boxes": True, "order": True},
    }
    llm.behaviors = [
        _term_payload(
            '{"translations":[{"i":0,"text":"玛琳！"}],"order":[0],"notes":[],'
            '"terms":[{"source":"マリーン","aliases":["マリン"],"category":"character","target":"玛琳",'
            '"confidence":0.95,"evidence":[{"i":0,"quote":"マリーン！"}]}]}'
        ),
        _term_payload('{"translations":[{"i":0,"text":"玛琳，等等！"}],"order":[0],"notes":[]}'),
    ]
    body, run = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "stages": stages(translate="vision_llm"),
            "options": options,
        },
    )
    assert run["status"] == "done", run
    assert body["request"]["options"]["glossary"] == {
        "mode": "extract_apply",
        "review_mode": "auto",
        "include_pending_candidates": True,
        "max_entries": 80,
    }
    assert len(llm.requests) == 2
    # page1：glossary 块 + extract 块 + terms 子句；此时术语表为空（新词不作用于本页）
    sys1 = llm.requests[0]["system"]
    assert "任务：术语库 · 统一用词" in sys1 and "摘录新术语" in sys1
    assert GLOSSARY_OUTPUT_CLAUSE in sys1
    assert "マリーン → 玛琳" not in sys1
    # page2：第 1 页新词进入本 run 术语表（auto 立即生效）
    sys2 = llm.requests[1]["system"]
    assert "[本次新词][角色] マリーン → 玛琳" in sys2
    assert "已审核 0 · 候选 0 · 本次新词 1" in sys2
    assert "（暂无术语表" not in sys2

    g = glossary_terms(run)
    assert g["enabled"] is True and g["available"] is True
    assert g["mode"] == "extract_apply" and g["review_mode"] == "auto"
    assert g["approved_entries"] == 0 and g["pending_seeded"] == 0
    assert g["run_entries"] == 1 and g["new_candidates"] == 1
    assert g["auto_accepted"] == 1 and g["auto_failed"] == 0
    assert g["extract_pages"] == 2 and g["extract_failed_pages"] == 0
    assert g["matched_boxes"] == 1 and g["missed_boxes"] == 0
    assert g["conflict_terms"] == 0
    assert g["run_new_injected"] == 1
    assert g["revision"].startswith("tg2:")

    # 已写入项目术语库（auto-accept → 新术语集），alias 保留、origin=llm
    approved = glossary_of(api, pid)["entries"]
    assert [(e["source"], e["target"]) for e in approved] == [("マリーン", "玛琳")]
    assert approved[0]["aliases"] == ["マリン"]
    assert approved[0]["origin"] == "llm"
    assert approved[0]["evidence"], "evidence 应随候选/条目落库"
    assert any(
        isinstance(ev, dict) and ev.get("fid") == f1 and ev.get("page") == 1
        for ev in approved[0]["evidence"]
    ), "evidence 应带 fid/page/run_id"
    assert pending_proposals(api, pid) == []

    # 第二轮（类似第二话）：resolver 返回已审核术语 → 首轮即注入，run_new 不再出现
    f3 = upload_file(api, pid, "p03.png")["id"]
    create_source(api, f3, content="マリーン！")
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"玛琳！"}],"order":[0],"notes":[]}')]
    llm.requests.clear()
    _, run2 = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "stages": stages(translate="vision_llm"),
            "file_ids": [f3],
            "options": options,
        },
    )
    assert run2["status"] == "done", run2
    sys_next = llm.requests[0]["system"]
    assert "[角色] マリーン → 玛琳" in sys_next
    assert "[本次新词][角色]" not in sys_next
    assert "本次新词 1" not in sys_next
    assert "已审核 1 · 候选 0" in sys_next
    g2 = glossary_terms(run2)
    assert g2["approved_entries"] == 1 and g2["approved_injected"] == 1
    assert g2["run_entries"] == 0 and g2["run_new_injected"] == 0
    assert g2["auto_accepted"] == 0
    assert g2["matched_boxes"] == 1 and g2["missed_boxes"] == 0
    # 第二次 run 没有再新建条目
    assert len(glossary_of(api, pid)["entries"]) == 1


def test_manual_mode_candidates_only_then_accept_and_next_run(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-manual")["id"]
    f1 = upload_file(api, pid, "p01.png")["id"]
    f2 = upload_file(api, pid, "p02.png")["id"]
    create_source(api, f1, content="マリーン！")
    create_source(api, f2, content="マリーン、待って！")
    # 注意：不传 review_mode → 默认 manual（保守）
    options = {"glossary": {"mode": "extract_apply"}}
    llm.behaviors = [
        _term_payload(
            '{"translations":[{"i":0,"text":"玛琳！"}],'
            '"terms":[{"source":"マリーン","category":"character","target":"玛琳","confidence":0.9,'
            '"evidence":[{"i":0,"quote":"マリーン！"}]}]}'
        ),
        _term_payload('{"translations":[{"i":0,"text":"玛丽恩，等等！"}]}'),
    ]
    body, run = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "stages": stages(translate="vision_llm"),
            "options": options,
        },
    )
    assert run["status"] == "done", run
    assert body["request"]["options"]["glossary"] == {
        "mode": "extract_apply",
        "review_mode": "manual",
        "include_pending_candidates": True,
        "max_entries": 80,
    }
    # manual：第 1 页新词不进第 2 页 prompt（只进候选箱）
    sys1 = llm.requests[0]["system"]
    sys2 = llm.requests[1]["system"]
    assert "任务：术语库 · 统一用词" in sys1 and "摘录新术语" in sys1
    assert "（暂无术语表" in sys2
    assert "マリーン → 玛琳" not in sys2
    g = glossary_terms(run)
    assert g["enabled"] is True and g["review_mode"] == "manual"
    assert g["run_entries"] == 1 and g["new_candidates"] == 1
    assert g["auto_accepted"] == 0 and g["run_new_injected"] == 0
    assert g["approved_entries"] == 0 and g["pending_seeded"] == 0
    assert g["extract_pages"] == 2
    assert glossary_of(api, pid)["entries"] == [], "manual 不应自动写入已审核术语"
    pending = pending_proposals(api, pid)
    assert len(pending) == 1
    assert pending[0]["source"] == "マリーン" and pending[0]["target"] == "玛琳"
    assert pending[0]["origin"] == "llm" and pending[0]["evidence"]

    # 用户审核采纳（前端走候选 accept → 之后调用纠错 apply）
    accepted = api.post(
        f"/projects/{pid}/term-proposals:accept-batch",
        json={"ids": [pending[0]["id"]], "conflict_policy": "replace"},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["accepted"] == 1
    assert [(e["source"], e["target"]) for e in glossary_of(api, pid)["entries"]] == [("マリーン", "玛琳")]

    # 采纳后新 run：已审核术语注入（manual 也可用）
    f3 = upload_file(api, pid, "p03.png")["id"]
    create_source(api, f3, content="マリーン！")
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"玛琳！"}]}')]
    llm.requests.clear()
    _, run2 = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "stages": stages(translate="vision_llm"),
            "file_ids": [f3],
            "options": options,
        },
    )
    assert run2["status"] == "done", run2
    assert "[角色] マリーン → 玛琳" in llm.requests[0]["system"]
    g2 = glossary_terms(run2)
    assert g2["approved_entries"] == 1 and g2["approved_injected"] == 1
    assert g2["run_entries"] == 0
    assert g2["matched_boxes"] == 1 and g2["missed_boxes"] == 0


def test_project_set_inheritance_feeds_second_project(api: Api, app, llm: FakeLLM):
    """第一话（项目 A）auto 生成术语库 → 项目集继承 → 第二话（项目 B）首轮即注入。"""
    profile_id = setup_profile(api)
    pid_a = new_project(api, name="系列-第一话")["id"]
    pid_b = new_project(api, name="系列-第二话")["id"]
    fida = upload_file(api, pid_a, "a01.png")["id"]
    create_source(api, fida, content="マリーン！")
    llm.behaviors = [
        _term_payload(
            '{"translations":[{"i":0,"text":"玛琳！"}],'
            '"terms":[{"source":"マリーン","category":"character","target":"玛琳","confidence":0.9,'
            '"evidence":[{"i":0,"quote":"マリーン！"}]}]}'
        )
    ]
    _, run_a = _run(
        api,
        {
            "project_id": pid_a,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "stages": stages(translate="vision_llm"),
            "options": {"glossary": {"mode": "extract_apply", "review_mode": "auto"}},
        },
    )
    assert run_a["status"] == "done", run_a
    assert glossary_terms(run_a)["auto_accepted"] == 1
    # 项目集里出现自动创建/采纳的术语集（sync_to_project_set 默认 true）
    sets = api.get("/teams/local-team/project-sets/local-project-set/term-sets").json()
    synced = [s for s in sets if s["project"]["id"] == pid_a]
    assert len(synced) == 1, sets
    tsid = synced[0]["id"]
    # 项目集侧勾选「继承给全部项目」
    inherit = api.put(
        f"/teams/local-team/project-sets/local-project-set/term-sets/{tsid}/inherit",
        json={"inherit_to_all_projects": True},
    )
    assert inherit.status_code == 200, inherit.text
    assert inherit.json()["term_set"]["inherit_to_all_projects"] is True

    # 项目 B（第二话）resolver 生效 → 首轮 prompt 已注入；无需先跑一次
    gl_b = glossary_of(api, pid_b)["entries"]
    assert [(e["source"], e["target"]) for e in gl_b] == [("マリーン", "玛琳")]
    fidb = upload_file(api, pid_b, "b01.png")["id"]
    create_source(api, fidb, content="マリーン！")
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"玛琳！"}]}')]
    llm.requests.clear()
    _, run_b = _run(
        api,
        {
            "project_id": pid_b,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "stages": stages(translate="vision_llm"),
            "options": {"glossary": {"mode": "apply"}},
        },
    )
    assert run_b["status"] == "done", run_b
    assert "[角色] マリーン → 玛琳" in llm.requests[0]["system"]
    gb = glossary_terms(run_b)
    assert gb["approved_entries"] == 1 and gb["approved_injected"] == 1
    assert gb["matched_boxes"] == 1 and gb["missed_boxes"] == 0


def test_locked_approved_conflict_is_recorded_not_overwritten(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-locked")["id"]
    fid = upload_file(api, pid, "p01.png")["id"]
    create_source(api, fid, content="マリーン！")
    seed_terms(
        api,
        pid,
        [{"source": "マリーン", "target": "玛琳", "category": "character", "locked": True, "origin": "manual"}],
    )
    llm.behaviors = [
        _term_payload(
            '{"translations":[{"i":0,"text":"玛丽恩！"}],'
            '"terms":[{"source":"マリーン","target":"玛丽恩","category":"character","confidence":0.9,'
            '"evidence":[{"i":0,"quote":"マリーン！"}]}]}'
        )
    ]
    _, run = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "stages": stages(translate="vision_llm"),
            "options": {"glossary": {"mode": "extract_apply", "review_mode": "auto"}},
        },
    )
    assert run["status"] == "done", run
    sys = llm.requests[0]["system"]
    assert "[锁定][角色] マリーン → 玛琳" in sys
    g = glossary_terms(run)
    assert g["conflict_terms"] == 1
    assert g["conflicts"][0]["source"] == "マリーン"
    assert g["conflicts"][0]["approved_target"] == "玛琳"
    assert g["conflicts"][0]["llm_target"] == "玛丽恩"
    assert g["conflicts"][0]["where"] == "extract_conflict"
    assert g["auto_accepted"] == 0
    # 已审核（含 locked）不被覆盖；LLM 异译名也不生成候选
    entries = glossary_of(api, pid)["entries"]
    assert [(e["source"], e["target"], e["locked"]) for e in entries] == [("マリーン", "玛琳", True)]
    assert pending_proposals(api, pid) == []
    # 使用校验：译文未用 玛琳 → missed
    assert g["missed_boxes"] == 1 and g["matched_boxes"] == 0


def test_pending_candidates_injection_and_auto_confirmation(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-pending")["id"]
    fid = upload_file(api, pid, "p01.png")["id"]
    create_source(api, fid, content="お兄ちゃん、待って！")
    seeded = seed_pending(
        api,
        pid,
        [
            {
                "source": "お兄ちゃん",
                "target": "哥哥",
                "category": "address",
                "confidence": 0.86,
                "relations": [{"speaker": "マリーン", "addressee": "タカシ", "kind": "kinship", "formality": "casual"}],
                "evidence": [{"i": 0, "quote": "お兄ちゃん、待って！"}],
            }
        ],
    )
    assert seeded[0]["status"] == "pending"

    base = {
        "project_id": pid,
        "model": model_ref(profile_id),
        "target_language": "zh-CN",
        "stages": stages(translate="vision_llm"),
    }
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"哥哥，等等！"}]}')]
    # a) 关闭 include_pending_candidates：不注入、不确认
    _, run_off = _run(api, {**base, "options": {"glossary": {"mode": "apply", "include_pending_candidates": False}}})
    assert run_off["status"] == "done", run_off
    assert "お兄ちゃん → 哥哥" not in llm.requests[-1]["system"]
    assert glossary_terms(run_off)["pending_seeded"] == 0
    assert glossary_terms(run_off)["pending_injected"] == 0
    assert glossary_terms(run_off)["pending_confirmed"] == 0
    assert len(pending_proposals(api, pid)) == 1

    # b) manual + 注入：提示词含 [候选]，本页实际使用 → pending_confirmed 计数，但不自动采纳
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"哥哥，等等！"}]}')]
    llm.requests.clear()
    _, run_manual = _run(
        api,
        {**base, "options": {"overwrite": "overwrite", "glossary": {"mode": "apply", "review_mode": "manual"}}},
    )
    assert run_manual["status"] == "done", run_manual
    sys_m = llm.requests[0]["system"]
    assert "[候选][称呼] お兄ちゃん → 哥哥（マリーン→タカシ，亲属·随意）" in sys_m
    gm = glossary_terms(run_manual)
    assert gm["pending_seeded"] == 1 and gm["pending_injected"] == 1
    assert gm["pending_confirmed"] == 1 and gm["matched_boxes"] == 1
    assert gm["pending_auto_accepted"] == 0
    assert len(pending_proposals(api, pid)) == 1, "manual 不自动采纳"
    assert glossary_of(api, pid)["entries"] == []

    # c) auto + 注入：本页沿用 → 自动确认并采纳（protected human；此处是纯 llm 候选）
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"哥哥，等等！"}]}')]
    llm.requests.clear()
    _, run_auto = _run(
        api,
        {**base, "options": {"overwrite": "overwrite", "glossary": {"mode": "apply", "review_mode": "auto"}}},
    )
    assert run_auto["status"] == "done", run_auto
    assert "[候选][称呼] お兄ちゃん → 哥哥" in llm.requests[0]["system"]
    ga = glossary_terms(run_auto)
    assert ga["pending_seeded"] == 1 and ga["pending_confirmed"] == 1
    assert ga["pending_auto_accepted"] == 1
    assert ga["auto_accepted"] == 1 and ga["auto_failed"] == 0
    assert pending_proposals(api, pid) == []
    entries = glossary_of(api, pid)["entries"]
    assert [(e["source"], e["target"]) for e in entries] == [("お兄ちゃん", "哥哥")]
    assert entries[0]["relations"][0]["kind"] == "kinship"


def test_text_llm_extract_apply_downgrades_to_apply(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-text")["id"]
    fid = upload_file(api, pid, "p01.png")["id"]
    create_source(api, fid, content="マリーン！")
    seed_terms(api, pid, [{"source": "マリーン", "target": "玛琳", "category": "character"}])
    llm.behaviors = [
        _term_payload(
            '{"translations":[{"i":0,"text":"玛琳！"}],'
            '"terms":[{"source":"マリーン","target":"玛琳","category":"character"}]}'
        )
    ]
    body, run = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id, "text-m"),
            "target_language": "zh-CN",
            "stages": stages(translate="text_llm"),
            "options": {"glossary": {"mode": "extract_apply", "review_mode": "auto"}},
        },
    )
    assert run["status"] == "done", run
    echo = body["request"]["options"]["glossary"]
    assert echo["mode"] == "apply"
    assert echo["requested_mode"] == "extract_apply"
    assert echo["downgraded"] == "text_llm"
    sys = llm.requests[0]["system"]
    assert "任务：术语库 · 统一用词" in sys
    assert "摘录新术语" not in sys
    assert GLOSSARY_OUTPUT_CLAUSE not in sys
    assert "[角色] マリーン → 玛琳" in sys
    g = glossary_terms(run)
    assert g["mode"] == "apply" and g["downgraded"] == "text_llm"
    assert g["extract_pages"] == 0 and g["run_entries"] == 0
    assert g["approved_entries"] == 1 and g["matched_boxes"] == 1
    assert g["downgrade_note"]
    # 即使模型多输出了 terms，也不落候选
    assert pending_proposals(api, pid) == []
    assert len(glossary_of(api, pid)["entries"]) == 1


def test_one_shot_mark_ocr_translate_forward_consistency(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-oneshot")["id"]
    f1 = upload_file(api, pid, "p01.png")["id"]
    f2 = upload_file(api, pid, "p02.png")["id"]
    llm.behaviors = [
        _term_payload(
            '{"boxes":[{"bbox":[0.1,0.1,0.5,0.3],"text":"マリーン！","translation":"玛琳！",'
            '"position":"IN","direction":"vertical","confidence":0.9}],'
            '"terms":[{"source":"マリーン","category":"character","target":"玛琳","confidence":0.93,'
            '"evidence":[{"i":0,"quote":"マリーン！"}]}]}'
        ),
        _term_payload(
            '{"boxes":[{"bbox":[0.1,0.1,0.5,0.3],"text":"マリーン、待って！","translation":"玛琳，等等！",'
            '"position":"IN","direction":"vertical","confidence":0.9}]}'
        ),
    ]
    _, run = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "steps": [{"tags": ["mark", "ocr", "translate"], "tool": "llm"}],
            "options": {"glossary": {"mode": "extract_apply", "review_mode": "auto"}},
        },
    )
    assert run["status"] == "done", run
    assert len(llm.requests) == 2
    sys1, sys2 = llm.requests[0]["system"], llm.requests[1]["system"]
    assert "任务：术语库 · 统一用词" in sys1 and "摘录新术语" in sys1
    assert GLOSSARY_OUTPUT_CLAUSE in sys1
    # 本页新词不作用于本页（一次调用同时出译文与术语）
    assert "マリーン → 玛琳" not in sys1
    # 第 2 页使用第 1 页新词
    assert "[本次新词][角色] マリーン → 玛琳" in sys2
    g = glossary_terms(run)
    assert g["run_entries"] == 1 and g["auto_accepted"] == 1
    assert g["matched_boxes"] == 1 and g["missed_boxes"] == 0
    assert g["extract_pages"] == 2
    # 译文与原文均落库
    rows1 = app.state.db.query_all("SELECT content FROM source WHERE fid = ?", (f1,))
    rows2 = app.state.db.query_all("SELECT content FROM source WHERE fid = ?", (f2,))
    assert [r["content"] for r in rows1] == ["マリーン！"]
    assert [r["content"] for r in rows2] == ["マリーン、待って！"]
    trans = app.state.db.query_all(
        "SELECT t.content AS c FROM translation t JOIN source s ON s.slid = t.slid WHERE s.fid = ?",
        (f2,),
    )
    assert [r["c"] for r in trans] == ["玛琳，等等！"]
    assert len(glossary_of(api, pid)["entries"]) == 1


def test_vision_legacy_steps_path_applies_terms_and_verifies(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-legacy")["id"]
    fid = upload_file(api, pid, "p01.png")["id"]
    create_source(api, fid, content="マリーン！")
    seed_terms(api, pid, [{"source": "マリーン", "target": "玛琳", "category": "character"}])
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"玛琳！"}]}')]
    # steps 形态（非 stages）+ vision_llm + 无检查：all-off 路径（只要求 translations，但带 text 锚点）
    _, run = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "steps": [{"tags": ["translate"], "tool": "vision_llm"}],
            "options": {"glossary": {"mode": "apply"}},
        },
    )
    assert run["status"] == "done", run
    sys = llm.requests[0]["system"]
    assert "任务：术语库 · 统一用词" in sys
    assert "摘录新术语" not in sys
    assert "[角色] マリーン → 玛琳" in sys
    assert 'text="マリーン！"' in llm.requests[0]["user"]
    assert "translation=" not in llm.requests[0]["user"]
    g = glossary_terms(run)
    assert g["mode"] == "apply" and g["approved_injected"] == 1
    assert g["matched_boxes"] == 1 and g["missed_boxes"] == 0
    assert g["extract_pages"] == 0


def test_custom_prompt_with_glossary_variable_at_runtime(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-custom")["id"]
    fid = upload_file(api, pid, "p01.png")["id"]
    create_source(api, fid, content="マリーン！")
    seed_terms(api, pid, [{"source": "マリーン", "target": "玛琳", "category": "character", "locked": True}])
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"玛琳！"}]}')]
    _, run = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "steps": [
                {
                    "tags": ["translate"],
                    "tool": "vision_llm",
                    "prompt": "自定义翻译提示词，请遵循：{{glossary}}",
                }
            ],
            "options": {"glossary": {"mode": "apply"}},
        },
    )
    assert run["status"] == "done", run
    sys = llm.requests[0]["system"]
    assert sys.startswith("自定义翻译提示词，请遵循：")
    assert "[锁定][角色] マリーン → 玛琳" in sys
    assert "{{glossary}}" not in sys
    assert "摘录新术语" not in sys
    g = glossary_terms(run)
    assert g["approved_injected"] == 1 and g["matched_boxes"] == 1


def test_mark_translate_one_shot_terms_forward_only(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-mark-translate")["id"]
    f1 = upload_file(api, pid, "p01.png")["id"]
    f2 = upload_file(api, pid, "p02.png")["id"]
    llm.behaviors = [
        _term_payload(
            '{"boxes":[{"bbox":[0.1,0.1,0.5,0.3],"translation":"玛琳！","position":"IN",'
            '"direction":"vertical","confidence":0.9}],'
            '"terms":[{"source":"マリーン","category":"character","target":"玛琳","confidence":0.9,'
            '"evidence":[{"i":0,"quote":"マリーン！"}]}]}'
        ),
        _term_payload(
            '{"boxes":[{"bbox":[0.1,0.1,0.5,0.3],"translation":"玛琳，等等！","position":"IN",'
            '"direction":"vertical","confidence":0.9}]}'
        ),
    ]
    _, run = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "steps": [{"tags": ["mark", "translate"], "tool": "llm"}],
            "options": {"glossary": {"mode": "extract_apply", "review_mode": "auto"}},
        },
    )
    assert run["status"] == "done", run
    assert len(llm.requests) == 2
    sys1, sys2 = llm.requests[0]["system"], llm.requests[1]["system"]
    assert "摘录新术语" in sys1 and "マリーン → 玛琳" not in sys1
    assert "[本次新词][角色] マリーン → 玛琳" in sys2
    g = glossary_terms(run)
    assert g["run_entries"] == 1 and g["auto_accepted"] == 1
    assert g["matched_boxes"] == 0  # mark_translate 不落原文 → 无法做源文匹配校验（仅前向用词）
    # 框与译文落库；原文保持空（不含 ocr tag）
    rows = app.state.db.query_all(
        "SELECT s.content AS c, t.content AS t FROM source s JOIN translation t ON t.slid = s.slid WHERE s.fid = ?",
        (f2,),
    )
    assert [(r["c"], r["t"]) for r in rows] == [("", "玛琳，等等！")]


def test_ocr_translate_extracts_and_applies_terms(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-ocr-translate")["id"]
    f1 = upload_file(api, pid, "p01.png")["id"]
    f2 = upload_file(api, pid, "p02.png")["id"]
    create_source(api, f1, content="マリーン！")
    create_source(api, f2, content="マリーン、待って！")
    llm.behaviors = [
        _term_payload(
            '{"items":[{"i":0,"text":"マリーン！","translation":"玛琳！"}],'
            '"terms":[{"source":"マリーン","category":"character","target":"玛琳","confidence":0.92,'
            '"evidence":[{"i":0,"quote":"マリーン！"}]}]}'
        ),
        _term_payload('{"items":[{"i":0,"text":"マリーン、待って！","translation":"玛琳，等等！"}]}'),
    ]
    _, run = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "steps": [{"tags": ["ocr", "translate"], "tool": "llm"}],
            "options": {"glossary": {"mode": "extract_apply", "review_mode": "auto"}},
        },
    )
    assert run["status"] == "done", run
    assert len(llm.requests) == 2
    sys1, sys2 = llm.requests[0]["system"], llm.requests[1]["system"]
    assert "摘录新术语" in sys1 and "マリーン → 玛琳" not in sys1
    assert "[本次新词][角色] マリーン → 玛琳" in sys2
    g = glossary_terms(run)
    assert g["run_entries"] == 1 and g["auto_accepted"] == 1
    assert g["matched_boxes"] == 1 and g["missed_boxes"] == 0
    assert len(glossary_of(api, pid)["entries"]) == 1


def test_fill_all_translated_does_not_call_llm_but_verifies(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-fill")["id"]
    fid = upload_file(api, pid, "p01.png")["id"]
    src = create_source(api, fid, content="マリーン！")
    add_translation(api, src["id"], "玛丽恩！")
    seed_terms(api, pid, [{"source": "マリーン", "target": "玛琳", "category": "character"}])
    llm.requests.clear()
    _, run = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "stages": stages(translate="vision_llm"),
            "options": {"overwrite": "fill", "glossary": {"mode": "extract_apply", "review_mode": "auto"}},
        },
    )
    assert run["status"] == "done", run
    # 不为摘录额外调用：fill 且全部已有译文 → 0 次 LLM
    assert llm.requests == []
    assert run["stats"]["llm_calls"] == 0
    g = glossary_terms(run)
    assert g["enabled"] is True
    assert g["extract_pages"] == 0 and g["extract_failed_pages"] == 0
    assert g["run_entries"] == 0
    # 仅本地校验既有译文，报告未采用
    assert g["approved_injected"] == 1
    assert g["matched_boxes"] == 0 and g["missed_boxes"] == 1
    assert g["missed"][0]["source"] == "マリーン" and g["missed"][0]["target"] == "玛琳"
    assert g["missed"][0]["missing_kind"] == "term_not_used"
    # 既有译文保持不变
    rows = app.state.db.query_all(
        "SELECT t.content AS c FROM translation t JOIN source s ON s.slid = t.slid WHERE s.fid = ?", (fid,)
    )
    assert [r["c"] for r in rows] == ["玛丽恩！"]


def test_extract_failure_and_service_unavailable_do_not_break_translation(api: Api, app, llm: FakeLLM, monkeypatch):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-degrade")["id"]
    fid = upload_file(api, pid, "p01.png")["id"]
    create_source(api, fid, content="マリーン！")
    base = {
        "project_id": pid,
        "model": model_ref(profile_id),
        "target_language": "zh-CN",
        "stages": stages(translate="vision_llm"),
        "options": {"overwrite": "overwrite", "glossary": {"mode": "extract_apply", "review_mode": "auto"}},
    }

    # a) terms 非数组：计 invalid_terms，翻译照常成功
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"玛琳！"}],"terms":"oops"}')]
    _, run = _run(api, base)
    assert run["status"] == "done", run
    assert glossary_terms(run)["invalid_terms"] == 1
    assert glossary_terms(run)["extract_pages"] == 1
    rows = app.state.db.query_all(
        "SELECT t.content AS c FROM translation t JOIN source s ON s.slid = t.slid WHERE s.fid = ?", (fid,)
    )
    assert [r["c"] for r in rows] == ["玛琳！"]

    # b) ingest 抛异常：抽取失败不拖垮翻译（extract_failed_pages++ / warning；译文仍写入）
    class FailingIngest:
        def resolve_effective_glossary(self, db, project_id, language):
            return {"entries": [], "revision": "tg2:0000000000000000", "entry_count": 0}

        def list_pending_proposals(self, db, project_id, language, *, limit=20):
            return []

        def ingest_llm_terms(self, *args, **kwargs):
            raise RuntimeError("boom-ingest")

    llm.behaviors = [
        _term_payload(
            '{"translations":[{"i":0,"text":"玛丽恩！"}],'
            '"terms":[{"source":"マリーン","category":"character","target":"玛丽恩","confidence":0.9}]}'
        )
    ]
    term_flow.set_term_service(FailingIngest())
    try:
        _, run2 = _run(api, base)
    finally:
        term_flow.set_term_service(None)
    assert run2["status"] == "done", run2
    g2 = glossary_terms(run2)
    assert g2["extract_failed_pages"] == 1 and g2["service_errors"] >= 1
    assert g2["extract_pages"] == 1
    assert any("写入术语候选失败" in w for w in g2["warnings"])
    rows2 = app.state.db.query_all(
        "SELECT t.content AS c FROM translation t JOIN source s ON s.slid = t.slid WHERE s.fid = ?", (fid,)
    )
    assert [r["c"] for r in rows2] == ["玛丽恩！"]

    # c) 术语库 service 不可用：空术语表 + warning，翻译仍写入
    monkeypatch.setattr(term_flow, "_load_service_module", lambda: None)
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"玛琳！"}],"terms":[]}')]
    _, run3 = _run(api, base)
    assert run3["status"] == "done", run3
    g3 = glossary_terms(run3)
    assert g3["enabled"] is True and g3["available"] is False
    assert any("术语库服务不可用" in w for w in g3["warnings"])
    rows3 = app.state.db.query_all(
        "SELECT t.content AS c FROM translation t JOIN source s ON s.slid = t.slid WHERE s.fid = ?", (fid,)
    )
    assert [r["c"] for r in rows3] == ["玛琳！"]


# ===========================================================================
# 3. options / presets / preview
# ===========================================================================
def test_options_glossary_summary_and_preset_options(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-options")["id"]
    fid = upload_file(api, pid, "p01.png")["id"]
    create_source(api, fid, content="マリーン！")
    create_source(api, fid, content="お兄ちゃん")

    # 空库：available true、计数 0；内置预设 options 无 glossary 键（= off）
    body = api.get(f"{P}/options", params={"project_id": pid}).json()
    info = body["glossary"]
    assert info["available"] is True
    assert info["approved_count"] == 0 and info["pending_count"] == 0
    assert info["defaults"] == {
        "mode": "off",
        "review_mode": "manual",
        "include_pending_candidates": True,
        "max_entries": 80,
    }
    assert info["modes"] == ["off", "apply", "extract_apply", "organize_only"]
    # task-67：仅整理术语库模式要求强制人工审核（前端据此禁用自动审核）
    assert info["manual_review_required_modes"] == ["organize_only"]
    assert info["review_modes"] == ["auto", "manual"]
    assert info["target_language"] == "zh-CN"
    presets = api.get(f"{P}/presets").json()
    assert presets["total"] == 14
    assert all("glossary" not in p["options"] for p in presets["items"]), "内置预设缺省不开启术语库"

    seed_terms(api, pid, [{"source": "マリーン", "target": "玛琳", "category": "character"}])
    seed_pending(api, pid, [{"source": "お兄ちゃん", "target": "哥哥", "category": "address"}])
    body2 = api.get(f"{P}/options", params={"project_id": pid, "target_language": "zh-CN"}).json()
    info2 = body2["glossary"]
    assert info2["approved_count"] == 1 and info2["pending_count"] == 1
    assert info2["target_languages"] == ["zh-CN"]
    assert info2["by_language"]["zh-CN"] == {"approved_count": 1, "pending_count": 1}
    assert info2["revision"].startswith("tg2:")

    # 预设：显式 glossary 才规范化保存/回显；非法 → 422 PRESET_INVALID
    bad = api.post(
        f"{P}/presets",
        json={"name": "坏术语预设", "steps": [{"tags": ["translate"], "tool": "vision_llm"}], "options": {"glossary": {"mode": "prepass"}}},
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["code"] == "PRESET_INVALID"
    created = api.post(
        f"{P}/presets",
        json={
            "name": "术语预设",
            "steps": [{"tags": ["translate"], "tool": "vision_llm"}],
            "options": {"overwrite": "fill", "glossary": {"mode": "apply", "review_mode": "auto"}},
        },
    )
    assert created.status_code == 201, created.text
    preset = created.json()
    assert preset["options"]["glossary"] == {
        "mode": "apply",
        "review_mode": "auto",
        "include_pending_candidates": True,
        "max_entries": 80,
    }
    assert api.get(f"{P}/presets").json()["items"][-1]["options"]["glossary"]["mode"] == "apply"

    # prompt-preview 读取预设里的 glossary（无项目 → 示例术语展示）
    pv_preset = api.post(
        f"{P}/prompt-preview",
        json={"preset_id": preset["id"], "target_language": "zh-CN"},
    )
    assert pv_preset.status_code == 200, pv_preset.text
    pv_body = pv_preset.json()
    pv_tr = [s for s in pv_body["stages"] if s["step"] == "translate"][0]
    assert pv_body["glossary"]["enabled"] is True
    assert pv_body["glossary"]["mode"] == "apply"
    assert pv_body["glossary"]["review_mode"] == "auto"
    assert "task:task_glossary" in [b["id"] for b in pv_tr["blocks"]]

    # 预设展开运行：request echo 带 glossary；options 显式 glossary 覆盖预设
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"玛琳！"}]}')]
    body3, run = _run(
        api,
        {
            "project_id": pid,
            "preset_id": preset["id"],
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
        },
    )
    assert run["status"] == "done", run
    assert body3["request"]["options"]["glossary"]["mode"] == "apply"
    assert body3["request"]["options"]["glossary"]["review_mode"] == "auto"
    assert glossary_terms(run)["approved_entries"] == 1
    assert glossary_terms(run)["pending_seeded"] == 1
    assert "[候选][称呼] お兄ちゃん → 哥哥" in llm.requests[0]["system"]

    # options.glossary 显式 off 覆盖预设 → 不注入术语块
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"玛琳！"}]}')]
    body4, run4 = _run(
        api,
        {
            "project_id": pid,
            "preset_id": preset["id"],
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            # task-59：run3 的译文覆盖校验会补齐缺失框；run4 用 overwrite 确保仍有 LLM 调用，
            # 从而验证「显式 glossary off 覆盖预设」确实作用于本次调用的 system prompt。
            "options": {"glossary": {"mode": "off"}, "overwrite": "overwrite"},
        },
    )
    assert run4["status"] == "done", run4
    assert body4["request"]["options"]["glossary"]["mode"] == "off"
    assert "任务：术语库" not in llm.requests[-1]["system"]
    assert glossary_terms(run4)["enabled"] is False


def test_run_glossary_option_validation_errors(api: Api, app):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-validate")["id"]
    fid = upload_file(api, pid, "p01.png")["id"]
    create_source(api, fid, content="マリーン！")
    base = {
        "project_id": pid,
        "model": model_ref(profile_id),
        "target_language": "zh-CN",
        "stages": stages(translate="vision_llm"),
    }

    def code(options: dict, expected: int = 422, **extra) -> str:
        res = api.post(f"{P}/runs", json={**base, "options": options, **extra})
        assert res.status_code == expected, f"{res.status_code} {res.text}"
        return res.json()["code"]

    assert code({"glossary": {"mode": "prepass"}}) == "AUTOMATION_GLOSSARY_MODE_INVALID"
    assert code({"glossary": {"mode": "bogus"}}) == "AUTOMATION_GLOSSARY_MODE_INVALID"
    assert code({"glossary": {"mode": "apply", "review_mode": "later"}}) == "AUTOMATION_GLOSSARY_OPTIONS_INVALID"
    assert code({"glossary": {"mode": "apply", "max_entries": 201}}) == "AUTOMATION_GLOSSARY_OPTIONS_INVALID"
    assert code({"glossary": {"mode": "apply", "max_entries": -1}}) == "AUTOMATION_GLOSSARY_OPTIONS_INVALID"
    # 顶层别名 glossary 与 options.glossary 等价
    res = api.post(
        f"{P}/runs",
        json={**base, "glossary": {"mode": "apply", "review_mode": "manual"}},
    )
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["request"]["options"]["glossary"]["mode"] == "apply"
    assert body["request"]["options"]["glossary"]["review_mode"] == "manual"
    assert wait_run(api, body["id"])["status"] == "done"

    # 无翻译步：mode → off + downgraded=no_translate_step（echo 保留 requested_mode）
    res2 = api.post(
        f"{P}/runs",
        json={
            "project_id": pid,
            "model": model_ref(profile_id),
            "steps": [{"tags": ["mark"], "tool": "llm"}],
            "options": {"glossary": {"mode": "apply"}},
        },
    )
    assert res2.status_code == 202, res2.text
    echo = res2.json()["request"]["options"]["glossary"]
    assert echo["mode"] == "off" and echo["requested_mode"] == "apply" and echo["downgraded"] == "no_translate_step"
    await_done = wait_run(api, res2.json()["id"])
    assert await_done["status"] == "done"
    assert await_done["glossary"]["enabled"] is False


def test_prompt_preview_glossary_blocks_sample_project_text_and_runtime_parity(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="术语-preview")["id"]
    fid = upload_file(api, pid, "p01.png")["id"]
    create_source(api, fid, content="マリーン！")
    seed_terms(
        api,
        pid,
        [{"source": "マリーン", "target": "玛琳", "aliases": ["マリン"], "category": "character", "gender": "female"}],
    )

    # a) 无项目 → 示例术语 + 示例来源；扁平 glossary_* 字段
    res = api.post(
        f"{P}/prompt-preview",
        json={
            "steps": [{"tags": ["translate"], "tool": "vision_llm"}],
            "target_language": "zh-CN",
            "glossary_mode": "extract_apply",
            "glossary_review_mode": "auto",
            "sample": {"sources": [{"bbox": [0.1, 0.1, 0.4, 0.2], "text": "こんにちは", "position": "IN", "direction": "vertical"}]},
        },
    )
    assert res.status_code == 200, res.text
    pv = res.json()
    assert pv["glossary"]["enabled"] is True
    assert pv["glossary"]["source"] == "sample" and pv["glossary"]["sample"] is True
    assert pv["glossary"]["entries_count"] == 2
    assert pv["glossary"]["approved"] == 1 and pv["glossary"]["pending"] == 1
    assert pv["glossary"]["mode"] == "extract_apply" and pv["glossary"]["review_mode"] == "auto"
    tr = pv["stages"][0]
    assert [b["id"] for b in tr["blocks"]] == [
        "base",
        "schema",
        "task:translate_vision",
        "task:task_glossary",
        "task:task_glossary_extract",
        "contract",
    ]
    assert tr["glossary"] == {"apply": True, "extract": True}
    assert GLOSSARY_OUTPUT_CLAUSE in tr["system_prompt"]
    assert "[角色] マリーン → 玛琳" in tr["system_prompt"]
    assert "[候选][称呼] お兄ちゃん → 哥哥" in tr["system_prompt"]
    assert any("示例" in n for n in pv["glossary_notes"])
    assert any("自动审核" in n for n in pv["glossary_notes"])

    # b) 有项目 → 真实生效术语；apply 无 extract；include_pending_candidates=false
    res2 = api.post(
        f"{P}/prompt-preview",
        json={
            "project_id": pid,
            "steps": [{"tags": ["translate"], "tool": "vision_llm"}],
            "target_language": "zh-CN",
            "glossary": {"mode": "apply", "include_pending_candidates": False},
        },
    )
    assert res2.status_code == 200, res2.text
    pv2 = res2.json()
    assert pv2["glossary"]["source"] == "project"
    assert pv2["glossary"]["sample"] is False
    assert pv2["glossary"]["entries_count"] == 1
    assert pv2["glossary"]["approved"] == 1 and pv2["glossary"]["pending"] == 0
    tr2 = [s for s in pv2["stages"] if s["step"] == "translate"][0]
    ids2 = [b["id"] for b in tr2["blocks"]]
    assert ids2 == ["base", "schema", "task:translate_vision", "task:task_glossary", "contract"]
    assert "摘录新术语" not in tr2["system_prompt"]
    assert "[角色] マリーン → 玛琳（别名：マリン；性别：女）" in tr2["system_prompt"]
    assert tr2["glossary"] == {"apply": True, "extract": False}

    # c) preview 与 runtime 用同一 composer：同项目/同检查/同术语 → system 逐字一致
    llm.behaviors = [_term_payload('{"translations":[{"i":0,"text":"玛琳！"}]}')]
    _, run = _run(
        api,
        {
            "project_id": pid,
            "model": model_ref(profile_id),
            "target_language": "zh-CN",
            "stages": stages(translate="vision_llm"),
            "options": {"glossary": {"mode": "apply", "include_pending_candidates": False}},
        },
    )
    assert run["status"] == "done", run
    assert tr2["system_prompt"] == llm.requests[-1]["system"]

    # d) 文字翻译 + extract_apply：降级 apply、无 extract 块、notes 说明
    res3 = api.post(
        f"{P}/prompt-preview",
        json={
            "project_id": pid,
            "steps": [{"tags": ["translate"], "tool": "text_llm"}],
            "target_language": "zh-CN",
            "glossary": {"mode": "extract_apply"},
        },
    )
    assert res3.status_code == 200, res3.text
    pv3 = res3.json()
    assert pv3["glossary"]["mode"] == "apply"
    assert pv3["glossary"]["requested_mode"] == "extract_apply"
    assert pv3["glossary"]["downgraded"] == "text_llm"
    tr3 = pv3["stages"][0]
    assert [b["id"] for b in tr3["blocks"]] == ["base", "task:translate_text", "task:task_glossary", "contract"]
    assert "摘录新术语" not in tr3["system_prompt"]
    assert any("文字翻译不使用图片" in n for n in pv3["glossary_notes"])

    # e) one-shot（mark+ocr+translate）→ notes 提示跨页仅前向一致
    res4 = api.post(
        f"{P}/prompt-preview",
        json={
            "steps": [{"tags": ["mark", "ocr", "translate"], "tool": "llm"}],
            "target_language": "zh-CN",
            "glossary": {"mode": "extract_apply", "review_mode": "auto"},
        },
    )
    assert res4.status_code == 200, res4.text
    pv4 = res4.json()
    assert any("跨页仅前向一致" in n for n in pv4["glossary_notes"])
    tr4 = pv4["stages"][0]
    assert "task:task_glossary" in [b["id"] for b in tr4["blocks"]]
    assert "摘录新术语" in tr4["system_prompt"]

    # f) preview 选项校验：prepass → 422 明确 code
    bad = api.post(
        f"{P}/prompt-preview",
        json={
            "steps": [{"tags": ["translate"], "tool": "vision_llm"}],
            "target_language": "zh-CN",
            "glossary_mode": "prepass",
        },
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["code"] == "AUTOMATION_GLOSSARY_MODE_INVALID"
    bad2 = api.post(
        f"{P}/prompt-preview",
        json={
            "project_id": pid,
            "steps": [{"tags": ["translate"], "tool": "vision_llm"}],
            "target_language": "zh-CN",
            "glossary_max_entries": 999,
        },
    )
    assert bad2.status_code == 422, bad2.text
    assert bad2.json()["code"] == "AUTOMATION_GLOSSARY_OPTIONS_INVALID"
