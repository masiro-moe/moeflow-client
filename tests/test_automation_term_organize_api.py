"""task-67 · 「仅整理术语库（不翻译）」API 集成测试（真实本地 DB + 真实 term-core，临时 workspace）。

用户原话（2026-12-28 19:4x）：「自动翻译中增加一个选项。仅整理术语库 该功能下 必须用户确认审核。
不执行翻译 只根据译文（无视觉模型）和上下文图片（多模态）、原文整理术语库。」

覆盖：
* 多模态（vision_llm）：请求带 mark+translate 五步流程，但只执行整理——不跑 mark/OCR/翻译/检查/重排；
  输入上下文图片 + 原文 + 已审核术语 + 当前页已有译文参考；模型只输出 terms；候选 pending；不写译文/原文。
* 文字（text_llm，无视觉）：只用原文 + 既有译文对，不传图片；无既有译文的页跳过 + warning。
* 无原文页跳过 + warning；不因无框被 422（与普通翻译不同）。
* 强制人工审核：显式 auto → 422；request echo 为 manual；不会自动 accept；仅 pending 候选。
* 无 translate 步 → 422；只整理有 translate 步的整理动作（mark 等被丢弃）。
* 旧模式（extract_apply/apply）回归由 test_automation_glossary.py 覆盖。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_automation import (  # noqa: E402
    Api,
    FakeDetector,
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
    use_fake_detector,
    wait_run,
)

P = "/automation"


def _run(api: Api, payload: dict) -> tuple[dict, dict]:
    body = post_run(api, payload)
    return body, wait_run(api, body["id"])


def seed_terms(api: Api, pid: str, entries: list[dict], *, target: str = "zh-CN", name: str = "整理测试术语集") -> str:
    res = api.post(f"/projects/{pid}/term-sets", json={"name": name, "target_language": target})
    assert res.status_code == 200, res.text
    tsid = res.json()["term_set"]["id"]
    if entries:
        res2 = api.put(f"/projects/{pid}/term-sets/{tsid}/terms:batch", json={"terms": entries})
        assert res2.status_code == 200, res2.text
    return tsid


def pending_proposals(api: Api, pid: str, target: str = "zh-CN") -> list[dict]:
    res = api.get(f"/projects/{pid}/term-proposals", params={"target_language": target, "status": "pending"})
    assert res.status_code == 200, res.text
    return res.json()["items"]


def glossary_of(api: Api, pid: str, target: str = "zh-CN") -> dict:
    res = api.get(f"/projects/{pid}/glossary", params={"target": target})
    assert res.status_code == 200, res.text
    return res.json()


def _json_behavior(payload: dict) -> str:
    return "json:" + json.dumps(payload, ensure_ascii=False)


def _translation_rows(app, slid: str, target: str = "zh-CN") -> list[dict]:
    return [
        dict(row)
        for row in app.state.db.query_all(
            "SELECT slid, content, proofread_content, target_language FROM translation "
            "WHERE slid = ? AND target_language = ? ORDER BY tlid",
            (slid, target),
        )
    ]


def _source_rows(app, fid: str) -> list[dict]:
    return [
        dict(row)
        for row in app.state.db.query_all(
            "SELECT slid, fid, content, rank, vertices_json, text_direction FROM source "
            "WHERE fid = ? ORDER BY rank",
            (fid,),
        )
    ]


def _translation_count(app) -> int:
    row = app.state.db.query_one("SELECT COUNT(*) AS c FROM translation")
    return int(row["c"] or 0)


# ===========================================================================
# 1. 多模态：上下文图片 + 原文（+ 已有译文参考）；只整理、不翻译、不写库
# ===========================================================================
def test_organize_only_vision_skips_mark_translate_and_only_creates_pending(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="整理-多模态")["id"]
    f1 = upload_file(api, pid, "p01.png")["id"]
    f2 = upload_file(api, pid, "p02.png")["id"]
    f3 = upload_file(api, pid, "p03.png")["id"]  # 无原文页：应跳过 + warning

    s1 = create_source(api, f1, content="マリーン")["id"]
    s2 = create_source(api, f1, content="タカシ")["id"]
    create_source(api, f2, content="ヘリを確認した")
    # 既有译文（必须原样保留；仅整理模式下不得写入/覆盖）
    add_translation(api, s1, "玛琳（既有）")
    add_translation(api, s2, "塔卡西（既有）")
    seed_terms(api, pid, [{"source": "マリーン", "target": "玛琳", "category": "character"}])

    fake_detector = use_fake_detector(app, FakeDetector())
    before_translations = _translation_count(app)
    before_sources_1 = _source_rows(app, f1)
    before_sources_2 = _source_rows(app, f2)
    before_tr = _translation_rows(app, s1)

    llm.behaviors = [
        # 第 1 页：返回 1 条新术语 + 1 条已审核术语冲突；同时越界给出 translations/corrections/order
        _json_behavior(
            {
                "terms": [
                    {
                        "source": "タカシ",
                        "aliases": ["たかし"],
                        "category": "character",
                        "target": "塔卡西",
                        "confidence": 0.9,
                        "evidence": [{"i": 1, "quote": "タカシ"}],
                    },
                    # 已审核（target 不同）→ 只记冲突；不自动替换/不写候选覆盖
                    {"source": "マリーン", "target": "玛丽恩", "category": "character", "confidence": 0.8},
                ],
                "translations": [{"i": 0, "text": "绝对不应写入的译文"}],
                "corrections": [{"op": "edit_content", "i": 0, "text": "不应改写原文"}],
                "order": [1, 0],
            }
        ),
        # 第 2 页：无新术语
        _json_behavior({"terms": []}),
    ]

    body, run = _run(
        api,
        {
            "project_id": pid,
            "file_ids": [f1, f2, f3],
            "model": model_ref(profile_id, "vision-m"),
            "target_language": "zh-CN",
            "stages": stages(mark="local", translate="vision_llm"),
            "options": {"overwrite": "overwrite", "glossary": {"mode": "organize_only"}},
        },
    )

    # 任务成功；无页失败（无原文页是跳过，不是错误）
    assert run["status"] == "done", run
    assert run["errors"] == []
    assert run["organize_only"] is True

    # ---- 请求 echo：只保留整理动作（translate 步），mark 等被丢弃；glossary 强制 manual ----
    echo = body["request"]
    gl_echo = echo["options"]["glossary"]
    assert gl_echo["mode"] == "organize_only"
    assert gl_echo["review_mode"] == "manual"
    assert gl_echo["organize_only"] is True
    # echo 仅在 requested_mode != mode（降级）时回显，旧约定不变
    assert "requested_mode" not in gl_echo
    step_echoes = echo["steps"]
    assert len(step_echoes) == 1, step_echoes
    assert step_echoes[0]["tags"] == ["translate"]
    assert step_echoes[0]["tool"] == "vision_llm"
    assert step_echoes[0]["organize_only"] is True
    assert echo["stages"]["mark"]["tool"] == "off"
    assert echo["stages"]["extract"]["tool"] == "off"
    assert echo["stages"]["translate"]["tool"] == "vision_llm"

    # ---- mark/OCR/翻译步都未执行 ----
    assert fake_detector.calls == 0, "仅整理不应运行本地框选"
    assert len(llm.requests) == 2, "3 页中第 3 页无原文跳过；只有 2 次整理调用"
    g = run["glossary"]
    assert g["enabled"] is True and g["mode"] == "organize_only" and g["organize_only"] is True
    assert g["review_mode"] == "manual"
    assert g["organize_pages"] == 2
    assert g["organize_skipped"] == 1
    assert g["organize_skipped_no_source"] == 1
    assert g["auto_accepted"] == 0 and g["pending_auto_accepted"] == 0
    assert g["matched_boxes"] == 0 and g["missed_boxes"] == 0
    assert run["progress"]["translations_added"] == 0
    assert run["progress"]["translations_updated"] == 0
    assert run["progress"]["sources_added"] == 0 and run["progress"]["sources_updated"] == 0
    assert run["progress"]["contents_written"] == 0
    assert run["progress"]["files_done"] == 3 and run["progress"]["files_failed"] == 0

    # ---- step_stats：只一个「仅整理」步，页数/候选计数正确 ----
    stats = run["step_stats"]
    assert len(stats) == 1, stats
    st = stats[0]
    assert st["tags"] == ["translate"] and st["organize_only"] is True
    assert st["label"] == "仅整理术语库（不翻译）"
    assert st["pages"] == 3 and st["pages_failed"] == 0
    assert st["boxes"] == 1  # 入库候选条数（新增 1）
    assert run["check_stats"].get("applied", 0) == 0
    assert run["check_stats"].get("orderApplied", 0) == 0

    # ---- 无原文页有 warning；无错误 ----
    codes = [w.get("code") for w in run["warnings"]]
    assert "GLOSSARY_ORGANIZE_NO_SOURCE" in codes, run["warnings"]
    assert any(w.get("file_id") == f3 for w in run["warnings"])
    assert run["errors"] == []

    # ---- 不写译文/不改原文：DB 原样 ----
    assert _translation_count(app) == before_translations
    assert _translation_rows(app, s1) == before_tr
    assert _source_rows(app, f1) == before_sources_1
    assert _source_rows(app, f2) == before_sources_2
    assert [row["content"] for row in _source_rows(app, f3)] == []

    # ---- LLM 调用特征：仅整理 prompt + 图片；非翻译 ----
    for req in llm.requests:
        assert "仅整理术语库（不翻译）" in req["system"]
        assert "不要输出 translations / corrections / order" in req["system"]
        assert len(req["images"]) >= 1, "多模态整理必须带上下文图片"
        assert req["kind"] == "unknown"  # FakeLLM 仅按翻译/OCR/打标关键词分类；整理 prompt 不属于翻译
    first = llm.requests[0]
    assert "マリーン → 玛琳" in first["system"]  # 已审核术语注入（已按页面原文裁剪）
    assert "当前页原文" in first["user"] and "タカシ" in first["user"]
    assert "当前页已有译文参考" in first["user"]
    assert "原文「マリーン」→ 既有译文「玛琳（既有）」" in first["user"]
    assert "绝对不应写入的译文" not in first["user"]
    # 第 2 页也有上下文图片（前后页只读）
    assert len(llm.requests[1]["images"]) >= 2
    # usage 记为 other（不伪装成翻译）；本 run 的 LLM 调用仍计入统计
    kinds = [
        str(row["kind"])
        for row in app.state.db.query_all(
            "SELECT kind FROM llm_usage_event WHERE run_id = ? ORDER BY id", (run["id"],)
        )
    ]
    assert kinds == ["other", "other"], kinds
    assert run["stats"]["llm_calls"] == 2

    # ---- 候选：只有 pending；已审核术语未被覆盖；未自动采纳 ----
    pending = pending_proposals(api, pid)
    assert [(p["source"], p["target"], p["status"]) for p in pending] == [("タカシ", "塔卡西", "pending")]
    assert pending[0]["origin"] == "llm"
    entries = glossary_of(api, pid)["entries"]
    assert [(e["source"], e["target"]) for e in entries] == [("マリーン", "玛琳")]
    assert g["conflict_terms"] == 1 and g["ingest_created"] == 1
    # 用户确认后才入已审核库（验证「必须人工确认审核」）
    accepted = api.post(
        f"/projects/{pid}/term-proposals:accept-batch",
        json={"ids": [pending[0]["id"]], "conflict_policy": "replace"},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["accepted"] == 1
    assert {e["source"] for e in glossary_of(api, pid)["entries"]} == {"マリーン", "タカシ"}


# ===========================================================================
# 2. 文字（无视觉模型）：原文 + 既有译文；无译文页跳过 + warning；不传图片
# ===========================================================================
def test_organize_only_text_uses_existing_translations_no_vision_and_skips_untranslated(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="整理-文字")["id"]
    f1 = upload_file(api, pid, "p01.png")["id"]
    f2 = upload_file(api, pid, "p02.png")["id"]

    s1 = create_source(api, f1, content="マリーン")["id"]
    create_source(api, f1, content="タカシ")  # 无译文 → 不纳入本次整理行
    s3 = create_source(api, f1, content="ヘリを確認した")["id"]
    add_translation(api, s1, "玛琳")
    add_translation(api, s3, "确认直升机")
    # 第 2 页只有原文、没有既有译文 → 文字模式整页跳过
    create_source(api, f2, content="オーバー")

    before_translations = _translation_count(app)
    before_tr = _translation_rows(app, s3)
    llm.behaviors = [
        _json_behavior(
            {
                "terms": [
                    {
                        "source": "ヘリ",
                        "aliases": ["へり"],
                        "category": "item",
                        "target": "直升机",
                        "confidence": 0.85,
                        "evidence": [{"i": 2, "quote": "ヘリを確認した"}],
                    }
                ],
                # 越界字段必须被忽略
                "translations": [{"i": 0, "text": "不应写入"}],
            }
        )
    ]

    body, run = _run(
        api,
        {
            "project_id": pid,
            "file_ids": [f1, f2],
            "model": model_ref(profile_id, "text-m"),  # 文字模型（不支持图片）
            "target_language": "zh-CN",
            "stages": stages(translate="text_llm"),
            "options": {"glossary": {"mode": "organize_only"}},
        },
    )

    assert run["status"] == "done", run
    assert run["errors"] == []
    assert run["organize_only"] is True
    assert len(llm.requests) == 1, "第 2 页无既有译文 → 不调用 LLM"

    req = llm.requests[0]
    assert req["images"] == [], "文字模式（无视觉模型）不得传图片"
    assert "仅整理术语库（不翻译 · 文字模式）" in req["system"]
    assert "既有译文" in req["system"] and "不要使用图片" in req["system"]
    assert "【图片顺序与上下文】" not in req["user"]
    assert "当前页已有译文参考" not in req["user"]
    assert "原文「マリーン」→ 既有译文「玛琳」" in req["user"]
    assert "原文「ヘリを確認した」→ 既有译文「确认直升机」" in req["user"]
    assert "タカシ" not in req["user"], "无既有译文的行不纳入文字整理"
    assert "不应写入" not in req["user"]

    g = run["glossary"]
    assert g["mode"] == "organize_only" and g["review_mode"] == "manual"
    assert g["organize_pages"] == 1 and g["organize_skipped"] == 1
    assert g["organize_skipped_no_translation"] == 1
    assert g["ingest_created"] == 1
    assert g["auto_accepted"] == 0

    codes = [w.get("code") for w in run["warnings"]]
    assert "GLOSSARY_ORGANIZE_NO_TRANSLATION" in codes, run["warnings"]
    assert any(w.get("file_id") == f2 for w in run["warnings"])
    assert run["progress"]["files_done"] == 2 and run["progress"]["files_failed"] == 0
    assert run["progress"]["translations_added"] == 0 and run["progress"]["translations_updated"] == 0

    st = run["step_stats"][0]
    assert st["organize_only"] is True and st["label"] == "仅整理术语库（不翻译）"
    assert st["pages"] == 2 and st["boxes"] == 1

    # 不写译文/原文：DB 原样
    assert _translation_count(app) == before_translations
    assert _translation_rows(app, s3) == before_tr
    assert [row["content"] for row in _source_rows(app, f2)] == ["オーバー"]

    # 候选 pending；未自动采纳
    pending = pending_proposals(api, pid)
    assert [(p["source"], p["target"], p["status"]) for p in pending] == [("ヘリ", "直升机", "pending")]
    assert glossary_of(api, pid)["entries"] == []

    # usage kind = other（不伪装成翻译）
    kinds = [
        str(row["kind"])
        for row in app.state.db.query_all(
            "SELECT kind FROM llm_usage_event WHERE run_id = ? ORDER BY id", (run["id"],)
        )
    ]
    assert kinds == ["other"], kinds


# ===========================================================================
# 3. 强制人工审核 / 无 translate 步 / 参数校验
# ===========================================================================
def test_organize_only_rejects_auto_review_and_requires_translate_step(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="整理-校验")["id"]
    f1 = upload_file(api, pid, "p01.png")["id"]
    create_source(api, f1, content="マリーン")

    base = {
        "project_id": pid,
        "file_ids": [f1],
        "model": model_ref(profile_id, "vision-m"),
        "target_language": "zh-CN",
        "stages": stages(translate="vision_llm"),
    }

    # 显式 auto 绕过 → 422（不是静默改 manual）
    res = api.post(f"{P}/runs", json={**base, "options": {"glossary": {"mode": "organize_only", "review_mode": "auto"}}})
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "AUTOMATION_GLOSSARY_ORGANIZE_REVIEW_REQUIRED"
    # 顶层别名同样被拒绝
    res_alias = api.post(
        f"{P}/runs", json={**base, "glossary": {"mode": "organize_only", "review_mode": "auto"}}
    )
    assert res_alias.status_code == 422, res_alias.text
    assert res_alias.json()["code"] == "AUTOMATION_GLOSSARY_ORGANIZE_REVIEW_REQUIRED"
    assert llm.requests == [], "422 不应发起任何 LLM 调用"
    assert pending_proposals(api, pid) == [] and glossary_of(api, pid)["entries"] == []

    # 无 translate 步 → 422（organize 需要 translate 步作为模型/目标语言/方式容器）
    res2 = api.post(
        f"{P}/runs",
        json={
            "project_id": pid,
            "file_ids": [f1],
            "model": model_ref(profile_id, "vision-m"),
            "steps": [{"tags": ["mark"], "tool": "llm"}],
            "options": {"glossary": {"mode": "organize_only"}},
        },
    )
    assert res2.status_code == 422, res2.text
    assert res2.json()["code"] == "AUTOMATION_GLOSSARY_ORGANIZE_REQUIRES_TRANSLATE"

    # 显式 manual 正常接受；request echo 回显 manual/organize_only
    llm.behaviors = [_json_behavior({"terms": []})]
    body, run = _run(
        api,
        {
            **base,
            "options": {"glossary": {"mode": "organize_only", "review_mode": "manual"}},
        },
    )
    assert run["status"] == "done", run
    echo = body["request"]["options"]["glossary"]
    assert echo["mode"] == "organize_only" and echo["review_mode"] == "manual"
    assert echo["organize_only"] is True
    g = run["glossary"]
    assert g["review_mode"] == "manual" and g["auto_accepted"] == 0
    assert run["step_stats"][0]["organize_only"] is True
    assert pending_proposals(api, pid) == []


# ===========================================================================
# 4. 无框且未选 mark：organize 不因「无标注」被 422（逐页跳过 + warning）
# ===========================================================================
def test_organize_only_without_sources_skips_pages_instead_of_no_sources_422(api: Api, app, llm: FakeLLM):
    profile_id = setup_profile(api)
    pid = new_project(api, name="整理-无框")["id"]
    f1 = upload_file(api, pid, "p01.png")["id"]
    # 不加任何 source，也不加 mark 步骤
    body, run = _run(
        api,
        {
            "project_id": pid,
            "file_ids": [f1],
            "model": model_ref(profile_id, "vision-m"),
            "target_language": "zh-CN",
            "stages": stages(translate="vision_llm"),
            "options": {"glossary": {"mode": "organize_only"}},
        },
    )
    assert run["status"] == "done", run
    assert llm.requests == []
    assert run["errors"] == []
    assert run["progress"]["files_done"] == 1 and run["progress"]["files_failed"] == 0
    codes = [w.get("code") for w in run["warnings"]]
    assert codes == ["GLOSSARY_ORGANIZE_NO_SOURCE"], run["warnings"]
    g = run["glossary"]
    assert g["organize_skipped"] == 1 and g["organize_skipped_no_source"] == 1
    assert g["organize_pages"] == 0
    assert run["step_stats"][0]["pages"] == 1 and run["step_stats"][0]["boxes"] == 0
    assert run["step_stats"][0]["organize_only"] is True
    assert pending_proposals(api, pid) == []


# ===========================================================================
# 5. 仅整理不触发翻译 repair/检查：即使模型返回 translations/corrections/order 也不写入
# ===========================================================================
def test_organize_only_model_translation_outputs_are_ignored(api: Api, app, llm: FakeLLM):
    """已有框 + 已有旧译文：organize 请求 overwrite，模型返回错译文/corrections/order → 全部忽略。"""
    profile_id = setup_profile(api)
    pid = new_project(api, name="整理-越界输出")["id"]
    f1 = upload_file(api, pid, "p01.png")["id"]
    s1 = create_source(api, f1, content="マリーン")["id"]
    s2 = create_source(api, f1, content="タカシ")["id"]
    add_translation(api, s1, "旧译文-1")
    add_translation(api, s2, "旧译文-2")
    before = _source_rows(app, f1)

    llm.behaviors = [
        _json_behavior(
            {
                "terms": [{"source": "アリス", "target": "爱丽丝", "category": "character"}],
                "translations": [{"i": 0, "text": "新译文-不应写入"}, {"i": 1, "text": "新译文-不应写入2"}],
                "corrections": [
                    {"op": "edit_content", "i": 0, "text": "改原文"},
                    {"op": "split", "i": 0, "boxes": [{"bbox": [0, 0, 0.5, 0.5], "text": "x", "translation": "y"}]},
                ],
                "order": [1, 0],
            }
        )
    ]
    body, run = _run(
        api,
        {
            "project_id": pid,
            "file_ids": [f1],
            "model": model_ref(profile_id, "vision-m"),
            "target_language": "zh-CN",
            "stages": stages(translate="vision_llm"),
            "options": {
                "overwrite": "overwrite",
                "translate_checks": {"source": True, "boxes": True, "order": True},
                "glossary": {"mode": "organize_only"},
            },
        },
    )
    assert run["status"] == "done", run
    assert len(llm.requests) == 1
    # 模型只被要求输出 terms；system 不是翻译提示词
    assert "仅整理术语库（不翻译）" in llm.requests[0]["system"]
    assert "不要输出 translations / corrections / order" in llm.requests[0]["system"]
    # 译文原样（overwrite 也不生效）；原文/框不变
    assert _translation_rows(app, s1)[0]["content"] == "旧译文-1"
    assert _translation_rows(app, s2)[0]["content"] == "旧译文-2"
    assert _source_rows(app, f1) == before
    assert run["progress"]["translations_added"] == 0 and run["progress"]["translations_updated"] == 0
    cs = run["check_stats"]
    assert cs.get("applied", 0) == 0 and cs.get("orderApplied", 0) == 0
    assert cs.get("sourceEdit", 0) == 0 and cs.get("rebuilt", 0) == 0
    # 只有新术语候选 pending
    pending = pending_proposals(api, pid)
    assert [(p["source"], p["target"], p["status"]) for p in pending] == [("アリス", "爱丽丝", "pending")]
    assert glossary_of(api, pid)["entries"] == []
