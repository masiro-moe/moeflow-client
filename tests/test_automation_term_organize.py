"""task-67 · 「仅整理术语库（不翻译）」单元测试（纯 mock；真实 API 集成测试见 test_automation_term_organize_api.py）。

覆盖：
* 选项：organize_only 合法、显式 auto → 422（GlossaryOptionsError code）、缺省/手工构造也强制 manual；
  organize_only 不因 text_llm / 无翻译步降级；旧模式（off/apply/extract_apply）行为不变。
* 提示词/计划：多模态（上下文图片 + 原文 + 已有译文参考）/ 文字（原文 + 既有译文，无视觉）；
  无原文页 / 无既有译文页跳过；文字模式不纳入无译文行。
* 执行：模型只返回 terms（即使混入 translations/corrections/order 也忽略）；候选只进 pending；
  绝不调用 auto_accept_pending / accept；不触发译文校验；revision 计数；强制 manual 双保险。
"""

from __future__ import annotations

import pytest

from moeflow_client.automation import term_organize
from moeflow_client.automation.term_flow import (
    GlossaryOptionsError,
    GlossaryPlan,
    RunGlossary,
    glossary_off_snapshot,
    normalize_glossary_options,
    resolve_glossary_plan,
)
from moeflow_client.automation.term_organize import (
    ORGANIZE_KIND_TEXT,
    ORGANIZE_KIND_VISION,
    build_organize_system,
    build_organize_user,
    organize_kind_for_tool,
    plan_organize_page,
    raw_terms_from_response,
    run_organize_page,
)

VISION_ROWS = [
    {"i": 0, "source": "マリーン", "translation": "玛琳"},
    {"i": 1, "source": "タカシ", "translation": ""},
    {"i": 2, "source": "ヘリを確認した", "translation": "确认直升机"},
]
TEXT_ROWS = [
    {"i": 0, "source": "マリーン", "translation": "玛琳"},
    {"i": 1, "source": "タカシ", "translation": ""},
    {"i": 2, "source": "ヘリを確認した", "translation": "确认直升机"},
]
VISION_CTX = {
    "images": ["data:image/png;base64,AAAA", "data:image/png;base64,BBBB"],
    "prompt": (
        "【图片顺序与上下文】\n- k=1：项目第 1 页（★当前页；只处理这一页）\n"
        "- k=2：项目第 2 页（上下文只读）\n上下页参考正文"
    ),
    "tail": "【随附图片顺序提醒】k=1:项目第1页(★当前页，只处理本页)；k=2:项目第2页(上下文只读)",
}


class FakeAdapter:
    """记录调用；任何自动采纳/接受调用都直接报错（若被调用则测试失败）。"""

    def __init__(self, approved: list[dict] | None = None, pending: list[dict] | None = None):
        self.available = True
        self.approved = list(approved or [])
        self.pending_rows = list(pending or [])
        self.calls: list[tuple] = []
        self.ingested: list[dict] = []

    def resolve(self, db, pid, target_language):
        return {"entries": [dict(item) for item in self.approved], "revision": "rev-1"}

    def pending(self, db, pid, target_language, *, limit=20):
        return [dict(item) for item in self.pending_rows[:limit]]

    def proposal_counts(self, db, pid, target_language):
        return {"pending": len(self.pending_rows), "accepted": 0, "rejected": 0, "merged": 0}

    def ingest(self, db, pid, target_language, run_id, items, *, fid=None, page=None):
        self.calls.append(("ingest", fid, page, run_id))
        self.ingested.extend([dict(item) for item in items])
        proposals = [
            {"id": f"tp_{len(self.ingested) + index}", "source": item["source"], "target": item["target"]}
            for index, item in enumerate(items)
        ]
        return {"created": len(items), "updated": 0, "invalid": [], "proposals": proposals}

    def accept(self, *args, **kwargs):
        self.calls.append(("accept", args, kwargs))
        raise AssertionError("organize_only 不得调用 accept_proposals")

    def auto_accept_pending(self, *args, **kwargs):
        self.calls.append(("auto_accept_pending", args, kwargs))
        raise AssertionError("organize_only 不得调用 auto_accept_pending")

    def auto_accept_calls(self) -> list[tuple]:
        return [c for c in self.calls if c[0] in {"accept", "auto_accept_pending"}]


def make_glossary(*, approved=None, pending=None, review_mode="manual", plan=None) -> tuple[RunGlossary, FakeAdapter]:
    plan = plan or GlossaryPlan(mode="organize_only", review_mode=review_mode)
    adapter = FakeAdapter(approved=approved, pending=pending)
    glossary = RunGlossary(
        db=object(),
        project_id="p1",
        target_language="zh-CN",
        run_id="run-1",
        plan=plan,
        adapter=adapter,
    )
    return glossary, adapter


# ===========================================================================
# 1. 选项 / 强制人工审核
# ===========================================================================
def test_organize_option_normalize_forces_manual_and_rejects_auto():
    normalized = normalize_glossary_options({"mode": "organize_only"})
    assert normalized == {
        "mode": "organize_only",
        "review_mode": "manual",
        "include_pending_candidates": True,
        "max_entries": 80,
    }
    # 显式 manual OK
    assert normalize_glossary_options({"mode": "organize_only", "review_mode": "manual"})["review_mode"] == "manual"
    # 显式 auto → 明确拒绝（防绕过）
    with pytest.raises(GlossaryOptionsError) as excinfo:
        normalize_glossary_options({"mode": "organize_only", "review_mode": "auto"})
    assert excinfo.value.code == "AUTOMATION_GLOSSARY_ORGANIZE_REVIEW_REQUIRED"
    assert "人工" in str(excinfo.value)
    # 其它非法字段仍按旧规则报错
    with pytest.raises(GlossaryOptionsError):
        normalize_glossary_options({"mode": "organize_only", "review_mode": "later"})
    with pytest.raises(GlossaryOptionsError):
        normalize_glossary_options({"mode": "organize_only", "max_entries": 201})


def test_organize_plan_never_downgrades_and_forces_manual():
    plan = resolve_glossary_plan(
        {"mode": "organize_only"},
        requested=True,
        translate_on=True,
        translate_tool="text_llm",
    )
    assert plan.mode == "organize_only"
    assert plan.review_mode == "manual"
    assert plan.downgraded is None
    assert plan.organize_on is True
    assert plan.apply_on is False and plan.extract_on is False
    assert plan.requested is True and plan.requested_mode == "organize_only"

    # 未经 API 校验、translate_on=False 也不降级（API 层会要求保留 translate 步；见集成层）
    no_tr = resolve_glossary_plan(
        {"mode": "organize_only"}, requested=True, translate_on=False, translate_tool=None
    )
    assert no_tr.mode == "organize_only" and no_tr.downgraded is None

    # 非法 auto 请求在 resolve 层（normalize）即 422
    with pytest.raises(GlossaryOptionsError) as excinfo:
        resolve_glossary_plan(
            {"mode": "organize_only", "review_mode": "auto"},
            requested=True,
            translate_on=True,
            translate_tool="vision_llm",
        )
    assert excinfo.value.code == "AUTOMATION_GLOSSARY_ORGANIZE_REVIEW_REQUIRED"

    # 直接构造 plan 也强制 manual
    forced = GlossaryPlan(mode="organize_only", review_mode="auto")
    assert forced.review_mode == "manual"
    assert forced.organize_on is True

    # off_snapshot 带 organize_only 标记
    snap = glossary_off_snapshot(plan)
    assert snap["organize_only"] is True
    assert snap["mode"] == "organize_only" and snap["review_mode"] == "manual"


def test_legacy_glossary_modes_unchanged():
    off = resolve_glossary_plan(None, requested=False, translate_on=True, translate_tool="vision_llm")
    assert off.mode == "off" and off.organize_on is False

    downgraded = resolve_glossary_plan(
        {"mode": "extract_apply", "review_mode": "auto"},
        requested=True,
        translate_on=True,
        translate_tool="text_llm",
    )
    assert downgraded.mode == "apply"
    assert downgraded.downgraded == "text_llm"
    assert downgraded.review_mode == "auto"
    assert downgraded.organize_on is False

    none_tr = resolve_glossary_plan(
        {"mode": "apply"}, requested=True, translate_on=False, translate_tool=None
    )
    assert none_tr.mode == "off" and none_tr.downgraded == "no_translate_step"

    # 旧模式仍接受 auto；只有 organize_only 强制 manual
    legacy = normalize_glossary_options({"mode": "extract_apply", "review_mode": "auto"})
    assert legacy["review_mode"] == "auto"


# ===========================================================================
# 2. 提示词 / 页面计划
# ===========================================================================
def test_organize_kind_for_tool():
    assert organize_kind_for_tool("text_llm") == ORGANIZE_KIND_TEXT
    assert organize_kind_for_tool("vision_llm") == ORGANIZE_KIND_VISION
    assert organize_kind_for_tool("llm") == ORGANIZE_KIND_VISION
    assert organize_kind_for_tool(None) == ORGANIZE_KIND_VISION


def test_plan_organize_page_vision_text_and_skips():
    vision = plan_organize_page(ORGANIZE_KIND_VISION, VISION_ROWS)
    assert vision.skipped_reason is None
    assert [row["source"] for row in vision.rows] == ["マリーン", "タカシ", "ヘリを確認した"]
    assert vision.omitted_untranslated == 0

    text = plan_organize_page(ORGANIZE_KIND_TEXT, TEXT_ROWS)
    assert text.skipped_reason is None
    # 文字模式只纳入有既有译文的行（タカシ 无译文 → 不送模型）
    assert [row["source"] for row in text.rows] == ["マリーン", "ヘリを確認した"]
    assert [row["translation"] for row in text.rows] == ["玛琳", "确认直升机"]
    assert text.omitted_untranslated == 1
    # 保留原始框编号 i（evidence 可回溯）
    assert [row["i"] for row in text.rows] == [0, 2]

    # 无原文页 → no_source（两种模式一致）
    for kind in (ORGANIZE_KIND_VISION, ORGANIZE_KIND_TEXT):
        empty = plan_organize_page(kind, [{"i": 0, "source": "   ", "translation": "x"}])
        assert empty.skipped_reason == "no_source"
        assert empty.rows == []

    # 文字模式：有原文但无任何既有译文 → no_translation（整页跳过，不调用 LLM）
    no_tr = plan_organize_page(
        ORGANIZE_KIND_TEXT,
        [{"i": 0, "source": "マリーン", "translation": ""}, {"i": 1, "source": "タカシ"}],
    )
    assert no_tr.skipped_reason == "no_translation"
    assert no_tr.omitted_untranslated == 2
    assert no_tr.rows == []
    # 多模态同一页仍可整理（只靠图片+原文）
    vision_same = plan_organize_page(
        ORGANIZE_KIND_VISION,
        [{"i": 0, "source": "マリーン", "translation": ""}, {"i": 1, "source": "タカシ"}],
    )
    assert vision_same.skipped_reason is None and len(vision_same.rows) == 2

    # 非 dict / 空行容忍
    messy = plan_organize_page(
        ORGANIZE_KIND_VISION,
        [None, "x", {"i": "bad", "source": "A"}, {"i": 7, "source": "B", "translation": None}],
    )
    assert [row["i"] for row in messy.rows] == [0, 7]


def test_build_organize_system_vision_and_text():
    glossary_text = "【本轮术语表】共 1 条（已审核 1 · 候选 0）\n[锁定][角色] マリーン → 玛琳"
    vision_sys = build_organize_system(
        ORGANIZE_KIND_VISION,
        target_language="zh-CN",
        target_language_name="简体中文",
        glossary_text=glossary_text,
        glossary_count=1,
    )
    assert "仅整理术语库（不翻译）" in vision_sys
    assert "不要翻译整页" in vision_sys
    assert '不要输出 translations / corrections / order' in vision_sys
    assert "简体中文" in vision_sys and "zh-CN" in vision_sys
    assert "マリーン → 玛琳" in vision_sys
    assert "{{glossary}}" not in vision_sys and "{{target_language}}" not in vision_sys
    assert "上下文页只读" in vision_sys
    assert "当前页已有译文参考" in vision_sys

    text_sys = build_organize_system(
        ORGANIZE_KIND_TEXT,
        target_language="zh-CN",
        target_language_name="简体中文",
        glossary_text="",
    )
    assert "仅整理术语库（不翻译 · 文字模式）" in text_sys
    assert "既有译文" in text_sys
    assert "target 必须直接来自当前页既有译文" in text_sys
    assert "不要使用图片" in text_sys
    assert term_organize.NO_GLOSSARY_TEXT in text_sys
    assert "{{glossary}}" not in text_sys


def test_build_organize_user_vision_includes_images_context_and_translation_reference():
    user = build_organize_user(
        ORGANIZE_KIND_VISION,
        target_language="zh-CN",
        target_language_name="简体中文",
        rows=VISION_ROWS,
        vision_context=VISION_CTX["prompt"],
        vision_tail=VISION_CTX["tail"],
        page_context={"page": 1, "page_count": 3},
    )
    assert "目标语言：简体中文（zh-CN）" in user
    assert "【页面上下文】" in user
    assert "【图片顺序与上下文】" in user
    assert "k=2：项目第 2 页（上下文只读）" in user
    assert "当前页原文" in user
    assert "0: マリーン" in user and "1: タカシ" in user
    # 多模态也附当前页已有译文作参考（只读）
    assert "当前页已有译文参考" in user
    assert "原文「マリーン」→ 既有译文「玛琳」" in user
    assert "【随附图片顺序提醒】" in user
    assert "不要输出 translations" in user


def test_build_organize_user_text_has_pairs_and_no_vision():
    plan = plan_organize_page(ORGANIZE_KIND_TEXT, TEXT_ROWS)
    user = build_organize_user(
        ORGANIZE_KIND_TEXT,
        target_language="zh-CN",
        target_language_name="简体中文",
        rows=plan.rows,
        omitted_untranslated=plan.omitted_untranslated,
        page_context={"page": 1},
        vision_context="不应出现的图片上下文",
        vision_tail="不应出现的图片尾部",
    )
    assert "原文「マリーン」→ 既有译文「玛琳」" in user
    assert "原文「ヘリを確認した」→ 既有译文「确认直升机」" in user
    assert "タカシ" not in user
    assert "另有 1 条原文尚无既有译文" in user
    assert "图片顺序与上下文" not in user
    assert "不应出现的图片" not in user
    assert "既有视觉" not in user


def test_raw_terms_from_response_only_terms():
    assert raw_terms_from_response({"terms": [{"source": "A", "target": "B"}]}) == [
        {"source": "A", "target": "B"}
    ]
    # 只有 translations（没有 terms）→ None（不写译文/不创作候选）
    assert raw_terms_from_response({"translations": [{"i": 0, "text": "x"}]}) is None
    assert raw_terms_from_response({"terms": [], "translations": [], "corrections": [], "order": [0]}) == []
    assert raw_terms_from_response("bad") is None


# ===========================================================================
# 3. 执行：多模态 / 文字 / 跳过 / pending / 强制 manual / 不写译文
# ===========================================================================
def test_vision_organize_ingests_pending_only_and_ignores_translation_fields():
    glossary, adapter = make_glossary(
        approved=[
            {"source": "マリーン", "target": "玛琳", "aliases": ["マリン"], "category": "character", "locked": True}
        ]
    )
    calls: list[dict] = []

    def fake_llm(**kwargs):
        calls.append(kwargs)
        return {
            "terms": [
                {
                    "source": "タカシ",
                    "target": "塔卡西",
                    "category": "character",
                    "confidence": 0.9,
                    "evidence": [{"i": 1, "quote": "タカシ"}],
                },
                # 已审核术语（target 不同）→ 只记冲突，不覆盖已审核/不产生候选
                {"source": "マリーン", "target": "玛丽恩", "category": "character", "confidence": 0.8},
            ],
            # 模型即使越界输出译文/纠错/顺序，也必须被忽略
            "translations": [{"i": 0, "text": "绝对不应写入的译文"}],
            "corrections": [{"op": "edit_content", "i": 1, "text": "改原文"}],
            "order": [1, 0],
        }

    result = run_organize_page(
        kind=ORGANIZE_KIND_VISION,
        fid="f1",
        page=1,
        rows=VISION_ROWS,
        glossary=glossary,
        target_language="zh-CN",
        target_language_name="简体中文",
        llm_json=fake_llm,
        vision_context=VISION_CTX,
        page_context={"page": 1, "page_count": 3},
    )
    assert result.status == "ok"
    assert result.kind == ORGANIZE_KIND_VISION
    assert result.rows_used == 3
    assert result.terms_reported == 2
    assert result.ingest_created == 1 and result.new_candidates == 1
    assert result.ingest_updated == 0

    # LLM 调用：带图片（上下文图），system 注入已审核术语，user 带上下文与已有译文参考
    assert len(calls) == 1
    assert calls[0]["images"] == VISION_CTX["images"]
    assert "仅整理术语库（不翻译）" in calls[0]["system"]
    assert "マリーン → 玛琳" in calls[0]["system"]
    assert "【图片顺序与上下文】" in calls[0]["user"]
    assert "当前页已有译文参考" in calls[0]["user"]
    assert "绝对不应写入的译文" not in calls[0]["user"]

    # 仅入库 1 条新候选（タカシ），未调用 accept/auto_accept，未写入已审核
    assert [item["source"] for item in adapter.ingested] == ["タカシ"]
    assert adapter.ingested[0]["target"] == "塔卡西"
    assert adapter.ingested[0]["evidence"][0]["fid"] == "f1"
    assert adapter.auto_accept_calls() == []
    assert [c[0] for c in adapter.calls] == ["ingest"]

    snap = glossary.snapshot()
    assert snap["organize_only"] is True
    assert snap["enabled"] is True
    assert snap["mode"] == "organize_only"
    assert snap["review_mode"] == "manual"
    assert snap["organize_pages"] == 1
    assert snap["organize_skipped"] == 0
    assert snap["ingest_created"] == 1
    assert snap["ingest_updated"] == 0
    assert snap["new_candidates"] == 1
    assert snap["auto_accepted"] == 0
    assert snap["pending_auto_accepted"] == 0
    assert snap["conflict_terms"] == 1
    assert snap["approved_reused"] == 0
    # 仅整理不校验译文使用情况（不伪造 matched/missed）
    assert snap["matched_boxes"] == 0 and snap["missed_boxes"] == 0
    assert snap["missed"] == []


def test_text_organize_uses_pairs_without_vision_and_skips_untranslated_pages():
    glossary, adapter = make_glossary()
    calls: list[dict] = []

    def fake_llm(**kwargs):
        calls.append(kwargs)
        return {
            "terms": [
                {
                    "source": "ヘリ",
                    "target": "直升机",
                    "aliases": ["へり"],
                    "category": "item",
                    "confidence": 0.85,
                    "evidence": [{"i": 2, "quote": "ヘリを確認した"}],
                }
            ],
            "translations": [{"i": 0, "text": "不应写入"}],
        }

    result = run_organize_page(
        kind=ORGANIZE_KIND_TEXT,
        fid="f1",
        page=1,
        rows=TEXT_ROWS,
        glossary=glossary,
        target_language="zh-CN",
        target_language_name="简体中文",
        llm_json=fake_llm,
        vision_context=None,
    )
    assert result.status == "ok"
    assert result.rows_used == 2
    assert result.ingest_created == 1
    assert len(calls) == 1
    # 文字模式：不传图片、system 是文字模式（无视觉）、user 只含原文+既有译文对
    assert calls[0]["images"] is None
    assert "文字模式" in calls[0]["system"] and "不要使用图片" in calls[0]["system"]
    assert "【图片顺序与上下文】" not in calls[0]["user"]
    assert "原文「ヘリを確認した」→ 既有译文「确认直升机」" in calls[0]["user"]
    assert "タカシ" not in calls[0]["user"]
    assert [item["source"] for item in adapter.ingested] == ["ヘリ"]
    assert adapter.auto_accept_calls() == []

    # 无既有译文页：整页跳过、不调用 LLM、只记 skip 计数
    untranslated_rows = [{"i": 0, "source": "マリーン", "translation": ""}]
    skip = run_organize_page(
        kind=ORGANIZE_KIND_TEXT,
        fid="f2",
        page=2,
        rows=untranslated_rows,
        glossary=glossary,
        target_language="zh-CN",
        llm_json=fake_llm,
        vision_context=None,
    )
    assert skip.status == "skipped" and skip.reason == "no_translation"
    assert "没有既有译文" in skip.message
    assert len(calls) == 1  # 未新增 LLM 调用

    # 无原文页：两种模式都跳过、不调用 LLM
    for kind in (ORGANIZE_KIND_VISION, ORGANIZE_KIND_TEXT):
        no_src = run_organize_page(
            kind=kind,
            fid="f3",
            page=3,
            rows=[{"i": 0, "source": "", "translation": ""}],
            glossary=glossary,
            target_language="zh-CN",
            llm_json=fake_llm,
            vision_context=VISION_CTX if kind == ORGANIZE_KIND_VISION else None,
        )
        assert no_src.status == "skipped" and no_src.reason == "no_source"
    assert len(calls) == 1

    snap = glossary.snapshot()
    assert snap["organize_pages"] == 1
    assert snap["organize_skipped"] == 3
    assert snap["organize_skipped_no_translation"] == 1
    assert snap["organize_skipped_no_source"] == 2
    assert snap["auto_accepted"] == 0 and adapter.auto_accept_calls() == []


def test_text_mode_rejects_vision_context_and_vision_requires_images():
    glossary, _adapter = make_glossary()
    called = {"n": 0}

    def fake_llm(**kwargs):  # pragma: no cover - 不应被调用
        called["n"] += 1
        return {"terms": []}

    with pytest.raises(ValueError, match="禁止传入图片上下文"):
        run_organize_page(
            kind=ORGANIZE_KIND_TEXT,
            fid="f1",
            page=1,
            rows=TEXT_ROWS,
            glossary=glossary,
            target_language="zh-CN",
            llm_json=fake_llm,
            vision_context=VISION_CTX,
        )
    with pytest.raises(ValueError, match="缺少图片上下文"):
        run_organize_page(
            kind=ORGANIZE_KIND_VISION,
            fid="f1",
            page=1,
            rows=VISION_ROWS,
            glossary=glossary,
            target_language="zh-CN",
            llm_json=fake_llm,
            vision_context={"images": [], "prompt": "", "tail": ""},
        )
    assert called["n"] == 0


def test_review_forced_manual_even_if_plan_or_runtime_hacked():
    # 1) 手工构造 plan 时 __post_init__ 已强制 manual
    plan = GlossaryPlan(mode="organize_only", review_mode="auto")
    assert plan.review_mode == "manual"

    # 2) 再恶意改回 auto：RunGlossary 初始化仍强制 manual
    plan.review_mode = "auto"
    glossary, adapter = make_glossary(plan=plan)
    assert glossary.review_mode == "manual"
    assert glossary.snapshot()["review_mode"] == "manual"

    # 3) 即使运行期把 review_mode 改成 auto，auto/accept 入口仍被 organize_on 拦住
    glossary.review_mode = "auto"
    glossary._auto_accept_after_ingest([])
    glossary._accept_confirmed_pending()
    assert adapter.auto_accept_calls() == []

    # 4) finish_organize_page 落候选后仍无自动采纳
    glossary.finish_organize_page(
        fid="f1",
        page=1,
        raw_terms=[{"source": "タカシ", "target": "塔卡西", "category": "character"}],
    )
    assert [item["source"] for item in adapter.ingested] == ["タカシ"]
    assert adapter.auto_accept_calls() == []
    snap = glossary.snapshot()
    assert snap["review_mode"] == "manual"
    assert snap["auto_accepted"] == 0 and snap["pending_auto_accepted"] == 0

    # 5) finish_organize_page 只能用于 organize_only
    other = RunGlossary.from_records(plan=GlossaryPlan(mode="apply"))
    with pytest.raises(ValueError, match="organize_only"):
        other.finish_organize_page(fid="f1", page=1, raw_terms=[])


def test_organize_glossary_render_contains_approved_and_pending_but_never_run_new():
    glossary, adapter = make_glossary(
        approved=[{"source": "マリーン", "target": "玛琳", "category": "character"}],
        pending=[{"id": "tp1", "source": "タカシ", "target": "塔卡西", "category": "character"}],
    )
    rendered = glossary.render()
    assert "マリーン → 玛琳" in rendered
    assert "[候选]" in rendered and "タカシ → 塔卡西" in rendered
    assert glossary.count() == 2

    # 整理出的新词不会在本次 run 后续 prompt 里作为「本次新词」注入（只待审核）
    glossary.finish_organize_page(
        fid="f1",
        page=1,
        raw_terms=[{"source": "アリス", "target": "爱丽丝", "category": "character"}],
    )
    assert "アリス" not in glossary.render()
    assert glossary.snapshot()["run_new_injected"] == 0
    assert adapter.ingested and adapter.ingested[0]["source"] == "アリス"
