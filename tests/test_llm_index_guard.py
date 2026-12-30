"""task-65：LLM 打标/翻译序号错配的防呆测试（mock LLM；零外部网络）。

根因（详见 `_ebook_import_shots/REPORT-llm-index-errors.md`）：
* all-off 图片翻译此前只给 bbox 编号，模型会按自己的阅读顺序重编号，或把上下文页
  （k=1 / 前页文本参考）的内容写进当前页框；
* 响应里重复的 i 此前静默 last-wins，响应不带源文锚点时序号错误无法被见证。

覆盖：
1. all-off prompt 每行带 `i + bbox + text=` 锚点，仍只要求 translations；
2. structured / 组合步 prompt 带对应规则与 text 锚点；
3. 重复 i 冲突 → 丢弃（不再 last-wins）→ 走既有补齐；相同文本去重；
4. 可选 `source`/`src` 回显 → 按已知源文唯一匹配校正编号（不强制模型回显）；
5. 端到端：runtime 把 DB 源文送进 all-off user；重复冲突触发补齐；source 回显校正译文。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_automation_v2 as v2  # noqa: E402
from test_automation_v2 import api, app, llm, make_app  # noqa: E402,F401

from moeflow_client.api.automation import (  # noqa: E402
    _RunContext,
    _extract_translate_prompt_user,
    _mark_ocr_translate_prompt_user,
    _mark_translate_prompt_user,
    _translate_vision_prompt_user,
    _vision_structured_prompt_user,
)


# ---------------------------------------------------------------------------
# 1. prompt 锚点 / 对应规则
# ---------------------------------------------------------------------------
def test_all_off_translate_prompt_has_text_anchors_and_mapping_guard():
    boxes = [
        {"vertices": v2.BOX_A, "content": "原文甲\n二行"},
        {"vertices": v2.BOX_B, "content": 'quote "x"'},
        {"vertices": v2.BOX_A, "content": ""},
    ]
    user = _translate_vision_prompt_user(boxes, "zh-CN")
    # 保留 i: bbox= 前缀（旧测试/fake LLM 依赖），并附 text= 锚点（换行/引号转义）。
    assert '0: bbox=[0.1000,0.1000,0.5000,0.3000] text="原文甲\\n二行"' in user
    assert '1: bbox=[0.5500,0.6000,0.9000,0.8500] text="quote \\"x\\""' in user
    assert '2: bbox=[0.1000,0.1000,0.5000,0.3000] text=""' in user
    assert "不要按你阅读的顺序重新编号" in user
    assert "不得把其它框或上下文页的译文写入本框" in user
    # all-off 仍只要 translations，不要求 corrections/order。
    assert "translations" in user
    assert "corrections" not in user and "order" not in user


def test_structured_and_combined_prompts_have_mapping_guards():
    structured = _vision_structured_prompt_user(
        [
            {
                "vertices": v2.BOX_A,
                "content": "原文甲",
                "translation": "",
                "position_type": 1,
                "text_direction": None,
                "locked": False,
            }
        ],
        "zh-CN",
        checks={"source": False, "boxes": False, "order": False},
    )
    assert '0: bbox=[0.1000,0.1000,0.5000,0.3000]' in structured
    assert 'text="原文甲"' in structured
    assert "不要按你阅读的顺序重新编号" in structured

    mark_t = _mark_translate_prompt_user("zh-CN")
    assert "只输出 JSON（boxes: bbox / translation / position）" in mark_t
    assert "translation 只能翻译该框" in mark_t

    mark_ocr = _mark_ocr_translate_prompt_user("zh-CN")
    assert "只输出 JSON（boxes: bbox / text / translation / position）" in mark_ocr
    assert "text 与 translation 必须来自该 bbox" in mark_ocr

    ext = _extract_translate_prompt_user([{"vertices": v2.BOX_A, "content": "原文甲"}], "zh-CN")
    assert '0: bbox=[0.1000,0.1000,0.5000,0.3000] text="原文甲"' in ext
    assert "原文 text 与译文 translation 都要给" in ext
    assert "i 必须严格等于" in ext


# ---------------------------------------------------------------------------
# 2. 重复 i / 空 / 越界：不再 last-wins
# ---------------------------------------------------------------------------
def test_nonempty_translations_drops_conflicting_duplicates_not_last_wins():
    parsed = {
        "translations": [
            {"i": 0, "text": "A"},
            {"i": 0, "text": "B"},  # 同一编号两条不同译文：两条都不可信
            {"i": 1, "text": "C"},
            {"i": 2, "text": "  "},
            {"i": 9, "text": "越界"},
        ]
    }
    audit: dict = {}
    trans_map, dropped = _RunContext._vision_nonempty_translations(parsed, 3, audit=audit)
    assert trans_map == {1: "C"}
    assert dropped == 3  # 冲突 i0 + 空 i2 + 越界 i9
    assert audit["conflicts"] == [0]


def test_nonempty_translations_dedupes_identical_duplicates():
    trans_map, dropped = _RunContext._vision_nonempty_translations(
        {"translations": [{"i": 0, "text": "A"}, {"i": 0, "text": " A "}]}, 1
    )
    assert trans_map == {0: "A"}
    assert dropped == 1


def test_empty_duplicate_does_not_conflict_with_nonempty():
    # 旧行为/旧测试：同 i 先空后非空 → 保留非空，不算冲突。
    parsed = {
        "translations": [
            {"i": 0, "text": " A "},
            {"i": 1, "text": "   "},
            {"i": 1, "text": "B"},
        ]
    }
    trans_map, dropped = _RunContext._vision_nonempty_translations(parsed, 2)
    assert trans_map == {0: "A", 1: "B"}
    assert dropped == 1


# ---------------------------------------------------------------------------
# 3. 可选 source 回显：唯一匹配才校正，不匹配不猜
# ---------------------------------------------------------------------------
def test_source_echo_remaps_unique_match_and_reports_audit():
    sources = ["リロード!!", "ライオットシールドだ！", "任せろ", "ガッ"]
    parsed = {
        "translations": [
            {"i": 2, "source": "ライオットシールドだ！", "text": "riot盾！"},
            {"i": 0, "src": "リロード!!", "text": "裝填！"},
            {"i": 3, "source": "ガッ", "text": "砰"},
        ]
    }
    audit: dict = {}
    trans_map, dropped = _RunContext._vision_nonempty_translations(
        parsed, len(sources), sources=sources, audit=audit
    )
    assert trans_map == {1: "riot盾！", 0: "裝填！", 3: "砰"}
    assert dropped == 0
    assert audit["remapped"] == [{"from": 2, "to": 1, "source": "ライオットシールドだ！"}]
    assert audit["source_checked"] == 2  # i=0、i=3 回显与当前编号源文一致
    assert audit["source_unverified"] == []


def test_source_echo_without_unique_match_keeps_original_index():
    sources = ["リロード!!", "ライオットシールドだ！"]
    audit: dict = {}
    trans_map, dropped = _RunContext._vision_nonempty_translations(
        {"translations": [{"i": 1, "source": "シールド", "text": "X"}]},
        2,
        sources=sources,
        audit=audit,
    )
    assert trans_map == {1: "X"}  # 不能核对 → 保留原编号，不猜
    assert dropped == 0
    assert audit["source_unverified"] == [1]
    assert audit["remapped"] == []


# ---------------------------------------------------------------------------
# 4. 端到端（ASGI + mock LLM）
# ---------------------------------------------------------------------------
class ScriptedVisionLlm(v2.FakeLLM):
    """按请求顺序返回预置 translations payload；记录 user/body。"""

    def __init__(self, payloads: list[dict]):
        super().__init__()
        self.payloads = list(payloads)

    def handler(self, request):
        import httpx

        body = json.loads(request.content.decode("utf-8"))
        messages = body.get("messages") or []
        system = next((str(m.get("content") or "") for m in messages if m.get("role") == "system"), "")
        user = next((str(m.get("content") or "") for m in messages if m.get("role") == "user"), "")
        images = [img for m in messages for img in (m.get("images") or [])]
        self.requests.append(
            {"body": body, "system": system, "user": user, "images": images, "kind": "translate_vision"}
        )
        index = min(len(self.requests) - 1, len(self.payloads) - 1)
        payload = self.payloads[index]
        return httpx.Response(
            200,
            json={
                "model": body.get("model", "mock"),
                "message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 100,
                "eval_count": 20,
            },
        )


def _vision_payload(pid: str, profile_id: str, vision: dict, **extra) -> dict:
    payload = {
        "project_id": pid,
        "stages": v2.stages2(translate=v2.stage("vision_llm", model=vision, target_language="zh-CN")),
        "target_language": "zh-CN",
    }
    payload.update(extra)
    return payload


def test_all_off_vision_translate_sends_db_source_anchors_e2e(api, app, llm):
    project = v2.new_project(api, name="序号锚点")
    pid = project["id"]
    f1 = v2.upload_file(api, pid, "p01.png")
    v2.create_source(api, f1["id"], content="原文甲", vertices=v2.BOX_A)
    v2.create_source(api, f1["id"], content="原文乙", vertices=v2.BOX_B)
    profile_id = v2.setup_profile(api)
    vision = v2.mref(profile_id, "vision-m")
    run = v2.wait_run(
        api,
        v2.post_run(api, _vision_payload(pid, profile_id, vision, options={"overwrite": "overwrite"}))[
            "id"
        ],
    )
    assert run["status"] == "done" and run["errors"] == []
    req = llm.requests[0]
    assert '0: bbox=[0.1000,0.1000,0.5000,0.3000] text="原文甲"' in req["user"]
    assert '1: bbox=[0.5500,0.6000,0.9000,0.8500] text="原文乙"' in req["user"]
    assert "不要按你阅读的顺序重新编号" in req["user"]
    # 仍只要求 translations；不因加锚点而要求 corrections/order。
    assert "corrections" not in req["system"]
    assert [t["content"] for t in v2.translations_of(app, f1["id"])] == ["图译0-1", "图译1-1"]


def test_duplicate_conflict_is_dropped_and_repaired_e2e(make_app):
    fake = ScriptedVisionLlm(
        [
            {
                "translations": [
                    {"i": 0, "text": "错A"},
                    {"i": 0, "text": "错B"},
                    {"i": 1, "text": "正常B"},
                ]
            },
            {"translations": [{"i": 0, "text": "补齐A"}]},
        ]
    )
    app = make_app(llm=fake)
    api = v2.Api(app)
    project = v2.new_project(api, name="重复序号补齐")
    pid = project["id"]
    f1 = v2.upload_file(api, pid, "p01.png")
    s0 = v2.create_source(api, f1["id"], content="原文甲", vertices=v2.BOX_A)
    s1 = v2.create_source(api, f1["id"], content="原文乙", vertices=v2.BOX_B)
    profile_id = v2.setup_profile(api)
    vision = v2.mref(profile_id, "vision-m")
    run = v2.wait_run(
        api,
        v2.post_run(api, _vision_payload(pid, profile_id, vision, options={"overwrite": "overwrite"}))[
            "id"
        ],
    )
    assert run["status"] == "done" and run["errors"] == [], run
    assert len(fake.requests) == 2
    assert "补齐缺失译文" in fake.requests[1]["user"]
    trs = {t["slid"]: t["content"] for t in v2.translations_of(app, f1["id"])}
    assert trs[s0["id"]] == "补齐A"
    assert trs[s1["id"]] == "正常B"
    codes = [w["code"] for w in run["warnings"]]
    assert "LLM_TRANSLATION_DUPLICATE_INDEX" in codes
    assert "LLM_TRANSLATION_INCOMPLETE" not in codes
    dup = next(w for w in run["warnings"] if w["code"] == "LLM_TRANSLATION_DUPLICATE_INDEX")
    assert dup["indices"] == [0]


def test_source_echo_remap_is_applied_e2e(make_app):
    # 模型把两条译文写反了，但带 source 回显；应按源文唯一匹配校正回正确编号。
    fake = ScriptedVisionLlm(
        [
            {
                "translations": [
                    {"i": 1, "source": "原文甲", "text": "译甲"},
                    {"i": 0, "source": "原文乙", "text": "译乙"},
                ]
            }
        ]
    )
    app = make_app(llm=fake)
    api = v2.Api(app)
    project = v2.new_project(api, name="回显校正")
    pid = project["id"]
    f1 = v2.upload_file(api, pid, "p01.png")
    s0 = v2.create_source(api, f1["id"], content="原文甲", vertices=v2.BOX_A)
    s1 = v2.create_source(api, f1["id"], content="原文乙", vertices=v2.BOX_B)
    profile_id = v2.setup_profile(api)
    vision = v2.mref(profile_id, "vision-m")
    run = v2.wait_run(
        api,
        v2.post_run(api, _vision_payload(pid, profile_id, vision, options={"overwrite": "overwrite"}))[
            "id"
        ],
    )
    assert run["status"] == "done" and run["errors"] == [], run
    trs = {t["slid"]: t["content"] for t in v2.translations_of(app, f1["id"])}
    assert trs[s0["id"]] == "译甲"
    assert trs[s1["id"]] == "译乙"
    remap = next(w for w in run["warnings"] if w["code"] == "LLM_TRANSLATION_SOURCE_REMAPPED")
    assert {item["from"]: item["to"] for item in remap["remapped"]} == {1: 0, 0: 1}
