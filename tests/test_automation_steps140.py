"""task-140 · 有序 tag 组合步骤 + 组合步骤「一次 LLM 调用」执行（mock LLM）。

* 校验：tags / tool 组合 / 跨步骤 tag 重复 / model / target / NO_SOURCES / steps 空
* 执行：mark-only(llm，不写 text)、mark+ocr、mark+translate、ocr+translate、mark+ocr+translate
  （每种组合每页 1 次调用；fill/overwrite 语义；错误 stage=tag 签名）
* steps 里 config_id 解析（config 现值覆盖 inline；缺失→inline 兜底）；顶层 target 优先、步骤 target 兜底
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_automation_v2 as v2  # noqa: E402
from test_automation_v2 import (  # noqa: E402
    Api,
    api,
    app,
    create_source,
    add_translation,
    llm,
    make_app,
    make_png,
    mref,
    new_project,
    no_network,
    post_run,
    setup_profile,
    sources_of,
    translations_of,
    upload_file,
    usage_events,
    wait_run,
)


class FakeLLM140(v2.FakeLLM):
    """在 v2 FakeLLM 之上识别 3 个新组合提示词（user 文本判 kind）。"""

    @staticmethod
    def _classify_combined(user: str) -> str | None:
        if "只输出 JSON（boxes: bbox / translation / position）" in user:
            return "mark_translate"
        if "只输出 JSON（boxes: bbox / text / translation / position）" in user:
            return "mark_ocr_translate"
        if "原文 text 与译文 translation 都要给" in user:
            return "extract_translate"
        return None

    def handler(self, request):
        import httpx

        body = json.loads(request.content.decode("utf-8"))
        messages = body.get("messages") or []
        system = next((str(m.get("content") or "") for m in messages if m.get("role") == "system"), "")
        user = next((str(m.get("content") or "") for m in messages if m.get("role") == "user"), "")
        images = [img for m in messages for img in (m.get("images") or [])]
        kind = self._classify_combined(user)
        if kind is None:
            return super().handler(request)
        self.requests.append(
            {
                "kind": kind,
                "body": body,
                "system": system,
                "user": user,
                "images": images,
                "model": body.get("model"),
                "url": str(request.url),
            }
        )
        behavior = self.behaviors.pop(0) if self.behaviors else None
        if behavior == "garbage":
            return self._respond(body, "不是 JSON")
        if behavior == "http500":
            return httpx.Response(500, json={"error": "mock boom"})
        if behavior and behavior.startswith("sleep:"):
            time.sleep(float(behavior.split(":", 1)[1]))
        if kind == "mark_translate":
            payload = {
                "boxes": [
                    {"bbox": [0.1, 0.1, 0.5, 0.25], "translation": "译甲", "position": "IN"},
                    {"bbox": [0.55, 0.6, 0.9, 0.85], "translation": "译乙", "position": "OUT"},
                ]
            }
        elif kind == "mark_ocr_translate":
            payload = {
                "boxes": [
                    {"bbox": [0.1, 0.1, 0.5, 0.25], "text": "原文甲", "translation": "译甲", "position": "IN"},
                    {"bbox": [0.55, 0.6, 0.9, 0.85], "text": "原文乙", "translation": "译乙", "position": "OUT"},
                ]
            }
        else:  # extract_translate
            ids = [int(m.group(1)) for m in re.finditer(r"^(\d+): bbox=", user, re.M)]
            payload = {"items": [{"i": i, "text": f"原文{i}", "translation": f"译文{i}"} for i in ids]}
        return self._respond(body, json.dumps(payload, ensure_ascii=False))


@pytest.fixture
def llm140() -> FakeLLM140:
    return FakeLLM140()


@pytest.fixture
def app140(make_app, llm140):
    return make_app(llm=llm140)


@pytest.fixture
def api140(app140) -> Api:
    return Api(app140)


def dp(api: Api) -> dict:
    return api.get("/automation/presets").json()["default_prompts"]


def sget(api: Api, cid: str) -> dict:
    body = api.get("/automation/step-configs").json()
    return next(x for x in body["items"] if x["id"] == cid)


def mk_steps(*steps):
    """便捷构造 steps 输入：mk_steps((["mark","ocr"], "llm", model), ...)"""
    out = []
    for item in steps:
        tags, tool, model = item
        step = {"tags": list(tags), "tool": tool}
        if model is not None:
            step["model"] = model
        out.append(step)
    return out


# ===========================================================================
# 1. steps 校验（codes / 字段 / 错误文案）
# ===========================================================================
def test_steps_validation_errors(api140: Api, app140, llm140: FakeLLM140):
    project = new_project(api140, name="steps 校验")
    pid = project["id"]
    f1 = upload_file(api140, pid, "p01.png")
    profile_id = setup_profile(api140)
    vision, text = mref(profile_id, "vision-m"), mref(profile_id, "text-m")
    base = {"project_id": pid, "target_language": "zh-CN"}

    def err(payload: dict) -> dict:
        res = api140.post("/automation/runs", json=payload)
        assert res.status_code == 422, f"{res.status_code} {res.text}"
        return res.json()

    # steps 空 / 旧 stages 全 off → NO_STAGES
    assert err({**base, "steps": []})["code"] == "AUTOMATION_NO_STAGES"
    assert err({**base, "stages": v2.stages2()})["code"] == "AUTOMATION_NO_STAGES"
    # 旧 stages 非法 tool 仍走旧 code
    assert err({**base, "stages": v2.stages2(mark={"tool": "vision_llm"})})["code"] == "AUTOMATION_TOOL_INVALID"
    assert err({**base, "stages": v2.stages2(extract={"tool": "ocr"})})["code"] == "AUTOMATION_TOOL_UNAVAILABLE"

    # tags：缺失 / 空 / 未知 / 同 step 重复 / 签名当 tag
    for bad_tags in (None, [], ["bogus"], ["mark", "mark"], ["mark+ocr"]):
        step: dict = {"tool": "llm", "model": vision}
        if bad_tags is not None:
            step["tags"] = bad_tags
        b = err({**base, "steps": [step]})
        assert b["code"] == "AUTOMATION_TAGS_INVALID", (bad_tags, b)

    # tool 必须匹配组合（含 translate 的组合只能 llm 等；task-217：ocr / mark+ocr 的 local 已合法，见 test_automation_local_ocr.py）
    for tags, tool in (
        (["mark"], "text_llm"),
        (["mark", "translate"], "text_llm"),
        (["mark", "translate"], "vision_llm"),
        (["ocr", "translate"], "vision_llm"),
        (["mark", "ocr", "translate"], "text_llm"),
    ):
        b = err({**base, "steps": [{"tags": tags, "tool": tool, "model": vision}]})
        assert b["code"] == "AUTOMATION_TOOL_INVALID", (tags, tool, b)
        assert b.get("step") == 0 and b.get("tags") == tags
    # translate 旧别名 llm → text_llm（allowed）
    ok_alias = api140.post(
        "/automation/runs",
        json={**base, "file_ids": [f1["id"]], "steps": [{"tags": ["translate"], "tool": "llm", "model": text}]},
    )
    # 无 source → 说明 tool 已通过，落到 NO_SOURCES
    assert ok_alias.status_code == 422 and ok_alias.json()["code"] == "AUTOMATION_NO_SOURCES"

    # 跨步骤 tag 重复 → 422 AUTOMATION_DUPLICATE_TAG（带 tag / step_indices）
    b = err(
        {
            **base,
            "steps": [
                {"tags": ["mark", "ocr"], "tool": "llm", "model": vision},
                {"tags": ["ocr", "translate"], "tool": "llm", "model": vision},
            ],
        }
    )
    assert b["code"] == "AUTOMATION_DUPLICATE_TAG" and b["tag"] == "ocr" and b["step_indices"] == [0, 1]
    assert "重复" in b["message"] and "第 2 步" in b["message"] and "第 1 步" in b["message"]
    b2 = err(
        {
            **base,
            "steps": [
                {"tags": ["translate"], "tool": "text_llm", "model": text},
                {"tags": ["mark"], "tool": "llm", "model": vision},
                {"tags": ["translate"], "tool": "vision_llm", "model": vision},
            ],
        }
    )
    assert b2["code"] == "AUTOMATION_DUPLICATE_TAG" and b2["tag"] == "translate" and b2["step_indices"] == [0, 2]

    # model：缺 model → REQUIRED（带 stage=签名, step）；text 模型用于视觉步骤 → NOT_VISION；不存在的模型 → NOT_FOUND
    b = err({**base, "steps": [{"tags": ["mark", "ocr"], "tool": "llm"}]})
    assert b["code"] == "AUTOMATION_MODEL_REQUIRED" and b["stage"] == "mark+ocr" and b["step"] == 0
    b = err({**base, "steps": [{"tags": ["mark"], "tool": "local"}, {"tags": ["ocr"], "tool": "llm"}]})
    assert b["code"] == "AUTOMATION_MODEL_REQUIRED" and b["stage"] == "ocr" and b["step"] == 1
    b = err({**base, "steps": [{"tags": ["mark", "translate"], "tool": "llm", "model": text}]})
    assert b["code"] == "AUTOMATION_MODEL_NOT_VISION" and b["stage"] == "mark+translate" and b["step"] == 0
    b = err({**base, "steps": [{"tags": ["translate"], "tool": "vision_llm", "model": text}]})
    assert b["code"] == "AUTOMATION_MODEL_NOT_VISION" and b["stage"] == "translate"
    b = err({**base, "steps": [{"tags": ["ocr"], "tool": "llm", "model": {"profile_id": "lp_nope", "model": "x"}}]})
    assert b["code"] == "AUTOMATION_MODEL_NOT_FOUND" and b["stage"] == "ocr" and b["step"] == 0

    # 未知 config_id 且无 inline tags → TAGS_INVALID
    b = err({**base, "steps": [{"config_id": "sc_nope", "model": vision}]})
    assert b["code"] == "AUTOMATION_TAGS_INVALID" and "config_id" in b["message"]

    # 目标语言：translate 步骤缺 target → REQUIRED；非法 → INVALID
    b = err({"project_id": pid, "steps": [{"tags": ["translate"], "tool": "text_llm", "model": text}]})
    assert b["code"] == "AUTOMATION_TARGET_LANGUAGE_REQUIRED"
    b = err(
        {
            "project_id": pid,
            "target_language": "xx-YY",
            "steps": [{"tags": ["translate"], "tool": "text_llm", "model": text}],
        }
    )
    assert b["code"] == "AUTOMATION_TARGET_LANGUAGE_INVALID"

    # NO_SOURCES：有 translate 且没有任何步骤含 mark tag & 范围无 source
    b = err({**base, "steps": [{"tags": ["translate"], "tool": "text_llm", "model": text}]})
    assert b["code"] == "AUTOMATION_NO_SOURCES" and "标注" in b["message"]
    b = err({**base, "steps": [{"tags": ["ocr", "translate"], "tool": "llm", "model": vision}]})
    assert b["code"] == "AUTOMATION_NO_SOURCES"
    # 仅 ocr（无 translate）→ 不触发 NO_SOURCES；运行 done，逐页非致命 error（stage=ocr）
    r = post_run(api140, {**base, "steps": [{"tags": ["ocr"], "tool": "llm", "model": vision}]})
    run = wait_run(api140, r["id"])
    assert run["status"] == "done" and run["progress"]["files_failed"] == 0
    assert any(e["stage"] == "ocr" and "无框" in e["message"] for e in run["errors"])
    assert run["stats"]["llm_calls"] == 0
    # 有 mark tag 的组合（mark+translate）→ 无 source 也允许；1 次调用写框+译文
    r2 = post_run(api140, {**base, "steps": [{"tags": ["mark", "translate"], "tool": "llm", "model": vision}]})
    run2 = wait_run(api140, r2["id"])
    assert run2["status"] == "done" and run2["errors"] == []
    assert len(sources_of(app140, f1["id"])) == 2 and len(translations_of(app140, f1["id"])) == 2
    assert run2["stats"]["llm_calls"] == 1
    assert [e["kind"] for e in usage_events(app140, run2["id"])] == ["detect"]


# ===========================================================================
# 2. [mark] + llm：AI 仅出框（不写 text）；fill 跳过；detector 本地框选
# ===========================================================================
def test_step_mark_only_llm_and_local(api140: Api, app140, llm140: FakeLLM140):
    pid = new_project(api140, name="仅打标")["id"]
    f1 = upload_file(api140, pid, "p01.png")
    f2 = upload_file(api140, pid, "p02.png")
    profile_id = setup_profile(api140)
    vision = mref(profile_id, "vision-m")
    payload = {"project_id": pid, "file_ids": [f1["id"]], "steps": [{"tags": ["mark"], "tool": "llm", "model": vision}]}
    r = post_run(api140, payload)
    assert r["request"]["steps"] == [
        {"config_id": None, "tags": ["mark"], "tool": "llm", "model": vision, "prompt": "", "target_language": None}
    ]
    run = wait_run(api140, r["id"])
    assert run["status"] == "done" and run["errors"] == []
    assert [x["kind"] for x in llm140.requests] == ["mark"]
    assert llm140.requests[0]["images"], "AI 仅出框必须带图片"
    # task-311：默认提示词走统一组合式（BASE + SCHEMA + 任务块 + 契约）；旧 default_prompts 保留兼容
    sys_mark = llm140.requests[0]["system"]
    assert "专业的漫画本地化从业者" in sys_mark and "【任务：创建文字框" in sys_mark
    assert "【输出契约】" in sys_mark and "{{" not in sys_mark
    rows = sources_of(app140, f1["id"])
    assert len(rows) == 2 and [x["content"] for x in rows] == ["", ""], "tags 只有 mark（无 ocr）→ text 不写入"
    assert all(x["box_source"] == "llm" for x in rows)
    assert run["progress"]["sources_added"] == 2 and run["progress"]["contents_written"] == 0
    assert translations_of(app140, f1["id"]) == []
    assert [e["kind"] for e in usage_events(app140, run["id"])] == ["detect"]
    assert run["stats"]["llm_calls"] == 1
    # fill：已有框 → 跳过（0 次调用）
    run2 = wait_run(api140, post_run(api140, payload)["id"])
    assert run2["status"] == "done" and len(llm140.requests) == 1
    assert run2["progress"]["sources_added"] == 0

    # [mark] + local：走 detector；仍不写 text
    fake = v2.use_fake_detector(app140)
    run3 = wait_run(
        api140,
        post_run(
            api140,
            {"project_id": pid, "file_ids": [f2["id"]], "steps": [{"tags": ["mark"], "tool": "local"}]},
        )["id"],
    )
    assert run3["status"] == "done" and run3["errors"] == [] and fake.calls == 1
    assert len(llm140.requests) == 1, "local 步骤不调用 LLM"
    rows2 = sources_of(app140, f2["id"])
    assert len(rows2) == 2 and [x["content"] for x in rows2] == ["", ""]
    assert all(x["box_source"] == "local" for x in rows2)
    assert run3["request"]["steps"][0]["tags"] == ["mark"] and run3["request"]["steps"][0]["tool"] == "local"


# ===========================================================================
# 3. [mark,ocr] 一次调用：写框+原文；fill 整步跳过；overwrite 替换
# ===========================================================================
def test_step_mark_ocr_single_call(api140: Api, app140, llm140: FakeLLM140):
    pid = new_project(api140, name="打标OCR")["id"]
    f1 = upload_file(api140, pid, "p01.png")
    profile_id = setup_profile(api140)
    vision = mref(profile_id, "vision-m")
    payload = {"project_id": pid, "steps": [{"tags": ["mark", "ocr"], "tool": "llm", "model": vision}]}
    run = wait_run(api140, post_run(api140, payload)["id"])
    assert run["status"] == "done" and run["errors"] == []
    assert [x["kind"] for x in llm140.requests] == ["mark"], "mark+ocr 合成一步：只 1 次调用"
    assert len(llm140.requests) == 1
    sys_mark = llm140.requests[0]["system"]
    assert "专业的漫画本地化从业者" in sys_mark and "【任务：创建文字框" in sys_mark
    rows = sources_of(app140, f1["id"])
    assert [x["content"] for x in rows] == ["こんにちは", "さようなら"]
    assert [x["position_type"] for x in rows] == [1, 2]
    assert all(x["box_source"] == "llm" for x in rows)
    assert run["progress"]["sources_added"] == 2 and run["progress"]["contents_written"] == 2
    assert run["progress"]["sources_updated"] == 0
    assert translations_of(app140, f1["id"]) == []
    assert [e["kind"] for e in usage_events(app140, run["id"])] == ["detect"]
    assert run["stats"]["llm_calls"] == 1
    old_slids = [x["slid"] for x in rows]

    # fill：已有框 → 整步跳过（不再 OCR 已有框；0 次调用）
    run2 = wait_run(api140, post_run(api140, payload)["id"])
    assert run2["status"] == "done" and len(llm140.requests) == 1
    assert [x["content"] for x in sources_of(app140, f1["id"])] == ["こんにちは", "さようなら"]

    # overwrite：替换旧框（新 slid）/ 新原文
    run3 = wait_run(api140, post_run(api140, {**payload, "options": {"overwrite": "overwrite"}})["id"])
    assert run3["status"] == "done" and len(llm140.requests) == 2
    rows3 = sources_of(app140, f1["id"])
    assert [x["content"] for x in rows3] == ["こんにちは", "さようなら"]
    assert {x["slid"] for x in rows3}.isdisjoint(old_slids)
    assert run3["progress"]["sources_added"] == 2 and run3["progress"]["contents_written"] == 2


# ===========================================================================
# 4. [mark,translate]：1 次视觉调用 → 出框（content 空）+ 译文
# ===========================================================================
def test_step_mark_translate_single_call(api140: Api, app140, llm140: FakeLLM140):
    pid = new_project(api140, name="打标翻译")["id"]
    f1 = upload_file(api140, pid, "p01.png")
    profile_id = setup_profile(api140)
    vision = mref(profile_id, "vision-m")
    payload = {
        "project_id": pid,
        "target_language": "zh-CN",
        "steps": [{"tags": ["mark", "translate"], "tool": "llm", "model": vision}],
    }
    run = wait_run(api140, post_run(api140, payload)["id"])
    assert run["status"] == "done" and run["errors"] == []
    assert len(llm140.requests) == 1 and llm140.requests[0]["kind"] == "mark_translate"
    req = llm140.requests[0]
    assert "【任务：打标 + 翻译" in req["system"] and "专业的漫画本地化从业者" in req["system"]
    assert "目标语言：中文（简体）（zh-CN）" in req["user"] and "不要输出原文" in req["user"]
    assert req["images"], "mark+translate 是视觉调用（带图片）"
    # Round18：profile 未显式设置 max_tokens（默认 null）→ 首试不发送 num_predict，用模型自带默认
    assert "num_predict" not in req["body"]["options"]
    assert "temperature" not in req["body"]["options"]
    rows = sources_of(app140, f1["id"])
    assert len(rows) == 2 and [x["content"] for x in rows] == ["", ""], "mark+translate 不含 ocr → content 保持空"
    assert [x["position_type"] for x in rows] == [1, 2]
    assert all(x["box_source"] == "llm" for x in rows)
    trs = translations_of(app140, f1["id"])
    assert [t["content"] for t in trs] == ["译甲", "译乙"], "译文按框 y/x 顺序对齐新 source"
    assert all(t["target_language"] == "zh-CN" for t in trs)
    assert [t["slid"] for t in trs] == [x["slid"] for x in rows]
    assert run["progress"]["sources_added"] == 2 and run["progress"]["contents_written"] == 0
    assert run["progress"]["translations_added"] == 2 and run["progress"]["translations_updated"] == 0
    ev = usage_events(app140, run["id"])
    assert [(e["kind"], e["ok"]) for e in ev] == [("detect", 1)], "一次调用=一条 usage 事件（kind=detect）"
    assert run["stats"]["llm_calls"] == 1
    assert run["request"]["steps"] == [
        {"config_id": None, "tags": ["mark", "translate"], "tool": "llm", "model": vision, "prompt": "", "target_language": "zh-CN"}
    ]
    assert run["request"]["stages"]["mark"]["tool"] == "llm" and run["request"]["stages"]["extract"]["tool"] == "off"
    assert run["request"]["stages"]["translate"]["tool"] == "llm"
    assert run["request"]["stages"]["translate"]["target_language"] == "zh-CN"

    # fill：已有框 → 跳过（0 次新调用、不改译文）
    run2 = wait_run(api140, post_run(api140, payload)["id"])
    assert run2["status"] == "done" and len(llm140.requests) == 1
    assert [t["content"] for t in translations_of(app140, f1["id"])] == ["译甲", "译乙"]

    # overwrite + 自定义 prompt（缺格式关键词 → 追加 FORMAT_BLOCKS["mark_translate"]）
    custom = "直接看图：找出文字框并翻译成中文。"
    run3 = wait_run(
        api140,
        post_run(
            api140,
            {
                **payload,
                "options": {"overwrite": "overwrite"},
                "steps": [{"tags": ["mark", "translate"], "tool": "llm", "model": vision, "prompt": custom}],
            },
        )["id"],
    )
    assert run3["status"] == "done" and run3["errors"] == [] and len(llm140.requests) == 2
    sysmsg = llm140.requests[1]["system"]
    assert sysmsg.startswith(custom) and "boxes" in sysmsg and "translation" in sysmsg and "JSON" in sysmsg
    assert sysmsg != custom and len(sysmsg) > len(custom)
    assert run3["request"]["steps"][0]["prompt"] == custom
    assert [t["content"] for t in translations_of(app140, f1["id"])] == ["译甲", "译乙"]
    assert run3["progress"]["sources_added"] == 2 and run3["progress"]["translations_added"] == 2
    assert run3["stats"]["llm_calls"] == 1


# ===========================================================================
# 5. [mark,ocr,translate]：1 次视觉调用 → 框+原文+译文
# ===========================================================================
def test_step_mark_ocr_translate_single_call(api140: Api, app140, llm140: FakeLLM140):
    pid = new_project(api140, name="一步到位")["id"]
    f1 = upload_file(api140, pid, "p01.png")
    profile_id = setup_profile(api140)
    vision = mref(profile_id, "vision-m")
    payload = {
        "project_id": pid,
        "target_language": "zh-CN",
        "steps": [{"tags": ["mark", "ocr", "translate"], "tool": "llm", "model": vision}],
    }
    run = wait_run(api140, post_run(api140, payload)["id"])
    assert run["status"] == "done" and run["errors"] == []
    assert len(llm140.requests) == 1 and llm140.requests[0]["kind"] == "mark_ocr_translate"
    req = llm140.requests[0]
    assert "【任务：一步完成本页的框选、OCR 原文识别" in req["system"] and "专业的漫画本地化从业者" in req["system"]
    assert "目标语言：中文（简体）（zh-CN）" in req["user"] and "translation" in req["user"]
    assert req["images"]
    rows = sources_of(app140, f1["id"])
    assert [x["content"] for x in rows] == ["原文甲", "原文乙"]
    assert [x["position_type"] for x in rows] == [1, 2]
    trs = translations_of(app140, f1["id"])
    assert [t["content"] for t in trs] == ["译甲", "译乙"]
    assert [t["slid"] for t in trs] == [x["slid"] for x in rows]
    assert run["progress"]["sources_added"] == 2 and run["progress"]["contents_written"] == 2
    assert run["progress"]["translations_added"] == 2
    assert [e["kind"] for e in usage_events(app140, run["id"])] == ["detect"]
    assert run["stats"]["llm_calls"] == 1
    old_slids = [x["slid"] for x in rows]

    # fill skip（0 次新调用）；overwrite 替换（新 slid，新框+原文+译文）
    run2 = wait_run(api140, post_run(api140, payload)["id"])
    assert run2["status"] == "done" and len(llm140.requests) == 1
    run3 = wait_run(api140, post_run(api140, {**payload, "options": {"overwrite": "overwrite"}})["id"])
    assert run3["status"] == "done" and len(llm140.requests) == 2
    rows3 = sources_of(app140, f1["id"])
    assert [x["content"] for x in rows3] == ["原文甲", "原文乙"]
    assert {x["slid"] for x in rows3}.isdisjoint(old_slids)
    assert [t["content"] for t in translations_of(app140, f1["id"])] == ["译甲", "译乙"]
    assert run3["progress"]["sources_added"] == 2 and run3["progress"]["contents_written"] == 2
    assert run3["progress"]["translations_added"] == 2

    # 错误：坏 JSON → errors stage = mark+ocr+translate；该页失败、不改库
    f2 = upload_file(api140, pid, "p02.png")
    llm140.behaviors = ["garbage"]
    run4 = wait_run(
        api140,
        post_run(
            api140,
            {"project_id": pid, "file_ids": [f2["id"]], "target_language": "zh-CN", "steps": payload["steps"]},
        )["id"],
    )
    assert run4["status"] == "done"
    assert run4["progress"]["files_failed"] == 1 and run4["progress"]["files_done"] == 1
    assert len(run4["errors"]) == 1 and run4["errors"][0]["stage"] == "mark+ocr+translate"
    assert "无法解析为 JSON" in run4["errors"][0]["message"]
    assert sources_of(app140, f2["id"]) == []
    assert run4["stats"]["llm_calls"] == 1 and run4["stats"]["failed_calls"] == 0
    assert [e["ok"] for e in usage_events(app140, run4["id"])] == [1], "坏 JSON 仍是一次成功 HTTP 调用"


# ===========================================================================
# 6. [ocr,translate]：已有框 → 1 次调用 → 原文+译文；fill 只补空 / overwrite 全量；无框非致命
# ===========================================================================
def test_step_ocr_translate_single_call(api140: Api, app140, llm140: FakeLLM140):
    pid = new_project(api140, name="OCR翻译")["id"]
    f1 = upload_file(api140, pid, "p01.png")
    profile_id = setup_profile(api140)
    vision = mref(profile_id, "vision-m")
    s0 = create_source(api140, f1["id"], content="原文A", vertices=v2.BOX_A)
    s1 = create_source(api140, f1["id"], content="", vertices=v2.BOX_B)
    payload = {
        "project_id": pid,
        "target_language": "zh-CN",
        "steps": [{"tags": ["ocr", "translate"], "tool": "llm", "model": vision}],
    }
    run = wait_run(api140, post_run(api140, payload)["id"])
    assert run["status"] == "done" and run["errors"] == []
    assert len(llm140.requests) == 1 and llm140.requests[0]["kind"] == "extract_translate"
    req = llm140.requests[0]
    assert "【任务：提取原文 + 翻译" in req["system"] and "专业的漫画本地化从业者" in req["system"]
    assert "目标语言：中文（简体）（zh-CN）" in req["user"]
    assert "0: bbox=" in req["user"] and "1: bbox=" in req["user"]
    assert req["images"], "ocr+translate 一次调用需带图片"
    # Round18：profile 未显式设置 max_tokens（默认 null）→ 首试不发送 num_predict，用模型自带默认
    assert "num_predict" not in req["body"]["options"]
    assert "temperature" not in req["body"]["options"]
    rows = sources_of(app140, f1["id"])
    assert [x["content"] for x in rows] == ["原文A", "原文1"], "fill：已有原文保留；空原文补上"
    trs = translations_of(app140, f1["id"])
    assert [t["content"] for t in trs] == ["译文0", "译文1"]
    assert all(t["target_language"] == "zh-CN" for t in trs)
    assert [t["slid"] for t in trs] == [x["slid"] for x in rows]
    assert run["progress"]["sources_updated"] == 1 and run["progress"]["contents_written"] == 1
    assert run["progress"]["translations_added"] == 2 and run["progress"]["translations_updated"] == 0
    assert run["stats"]["llm_calls"] == 1
    ev = usage_events(app140, run["id"])
    assert [(e["kind"], e["ok"]) for e in ev] == [("recognize", 1)], "1 次调用 → 1 条 usage 事件 kind=recognize"
    assert run["request"]["steps"] == [
        {"config_id": None, "tags": ["ocr", "translate"], "tool": "llm", "model": vision, "prompt": "", "target_language": "zh-CN"}
    ]

    # fill 再跑：原文与译文都齐 → 0 次调用
    run2 = wait_run(api140, post_run(api140, payload)["id"])
    assert run2["status"] == "done" and len(llm140.requests) == 1

    # overwrite：全部框重跑（1 次调用）；原文覆盖为 原文0/原文1
    run3 = wait_run(api140, post_run(api140, {**payload, "options": {"overwrite": "overwrite"}})["id"])
    assert run3["status"] == "done" and run3["errors"] == [] and len(llm140.requests) == 2
    assert [x["content"] for x in sources_of(app140, f1["id"])] == ["原文0", "原文1"]
    assert [t["content"] for t in translations_of(app140, f1["id"])] == ["译文0", "译文1"]
    assert len(sources_of(app140, f1["id"])) == 2 and len(translations_of(app140, f1["id"])) == 2

    # 部分 fill：s2 有原文+译文（跳过）；s3 有原文无译文（只补译文、不覆盖原文）
    f2 = upload_file(api140, pid, "p02.png")
    s2 = create_source(api140, f2["id"], content="已有原文A", vertices=v2.BOX_A)
    add_translation(api140, s2["id"], "已有译文")
    s3 = create_source(api140, f2["id"], content="已有原文B", vertices=v2.BOX_B)
    llm140.requests.clear()
    run4 = wait_run(
        api140,
        post_run(api140, {"project_id": pid, "file_ids": [f2["id"]], "target_language": "zh-CN", "steps": payload["steps"]})["id"],
    )
    assert run4["status"] == "done" and len(llm140.requests) == 1
    assert llm140.requests[0]["user"].count("bbox=") == 1 and "0: bbox=" in llm140.requests[0]["user"]
    assert "已有原文A" not in llm140.requests[0]["user"], "已有原文+译文的框不再发送"
    assert [x["content"] for x in sources_of(app140, f2["id"])] == ["已有原文A", "已有原文B"]
    trs2 = translations_of(app140, f2["id"])
    assert [t["content"] for t in trs2] == ["已有译文", "译文0"]
    assert run4["progress"]["sources_updated"] == 0 and run4["progress"]["contents_written"] == 0
    assert run4["progress"]["translations_added"] == 1

    # 无框页：范围里有框页（f2）放行；无框的 f3 → 非致命 error（stage=ocr+translate）；files_failed 不增加；0 次调用
    # （整批无框且无 mark 步骤 → 提交时 422 AUTOMATION_NO_SOURCES，见校验测试）
    f3 = upload_file(api140, pid, "p03.png")
    llm140.requests.clear()
    run5 = wait_run(
        api140,
        post_run(api140, {"project_id": pid, "file_ids": [f2["id"], f3["id"]], "target_language": "zh-CN", "steps": payload["steps"]})["id"],
    )
    assert run5["status"] == "done" and run5["progress"]["files_failed"] == 0 and run5["progress"]["files_done"] == 2
    assert len(run5["errors"]) == 1 and run5["errors"][0]["stage"] == "ocr+translate"
    assert run5["errors"][0]["file_id"] == f3["id"]
    assert "无框" in run5["errors"][0]["message"]
    assert len(llm140.requests) == 0

    # 错误：坏 JSON → stage=ocr+translate；sources 不变
    llm140.behaviors = ["garbage"]
    run6 = wait_run(
        api140,
        post_run(api140, {"project_id": pid, "file_ids": [f2["id"]], "target_language": "zh-CN", "steps": payload["steps"], "options": {"overwrite": "overwrite"}})["id"],
    )
    assert run6["status"] == "done" and run6["progress"]["files_failed"] == 1
    assert run6["errors"][0]["stage"] == "ocr+translate" and "无法解析为 JSON" in run6["errors"][0]["message"]


# ===========================================================================
# 7. steps 里 config_id 解析 / inline 兜底 / config 优先 / target 优先级 / 非视觉模型
# ===========================================================================
def test_steps_config_id_resolution_and_target_priority(api140: Api, app140, llm140: FakeLLM140):
    pid = new_project(api140, name="steps 配置解析", targets=["zh-CN", "en-US"])["id"]
    f1 = upload_file(api140, pid, "p01.png")
    f2 = upload_file(api140, pid, "p02.png")
    f3 = upload_file(api140, pid, "p03.png")
    profile_id = setup_profile(api140)
    vision, text = mref(profile_id, "vision-m"), mref(profile_id, "text-m")

    # A) 只给 config_id（无 inline）：config 的 tags/tool/prompt 生效；model 回退顶层；target 顶层
    cfg = api140.post(
        "/automation/step-configs",
        json={"name": "打标翻译配置", "tags": ["mark", "translate"], "tool": "llm", "prompt": "配置里的打标翻译提示词"},
    ).json()
    run = wait_run(
        api140,
        post_run(
            api140,
            {"project_id": pid, "file_ids": [f1["id"]], "steps": [{"config_id": cfg["id"]}], "model": vision, "target_language": "zh-CN"},
        )["id"],
    )
    assert run["status"] == "done" and run["errors"] == []
    assert run["request"]["steps"] == [
        {
            "config_id": cfg["id"],
            "tags": ["mark", "translate"],
            "tool": "llm",
            "model": vision,
            "prompt": "配置里的打标翻译提示词",
            "target_language": "zh-CN",
            # task-311：内嵌组合步（mark+translate）的 checks = embedded（config 已规范化）
            "checks": {"source": "embedded", "boxes": "embedded", "order": "embedded"},
        }
    ]
    assert llm140.requests[0]["kind"] == "mark_translate"
    assert llm140.requests[0]["system"].startswith("配置里的打标翻译提示词") and "boxes" in llm140.requests[0]["system"]
    assert [t["content"] for t in translations_of(app140, f1["id"])] == ["译甲", "译乙"]

    # B) config 现值改变 → 下一次 run 立即生效（新页 f2；config + inline 冲突时 config 优先）
    api140.put(f"/automation/step-configs/{cfg['id']}", json={"prompt": "改后的配置提示词"})
    llm140.requests.clear()
    run2 = wait_run(
        api140,
        post_run(
            api140,
            {
                "project_id": pid,
                "file_ids": [f2["id"]],
                "steps": [{"config_id": cfg["id"], "tags": ["mark"], "tool": "local", "prompt": "inline 应被忽略"}],
                "model": vision,
                "target_language": "zh-CN",
            },
        )["id"],
    )
    assert run2["status"] == "done" and run2["errors"] == []
    assert run2["request"]["steps"][0]["tags"] == ["mark", "translate"] and run2["request"]["steps"][0]["tool"] == "llm"
    assert run2["request"]["steps"][0]["prompt"] == "改后的配置提示词"
    assert llm140.requests[0]["system"].startswith("改后的配置提示词")
    assert len(sources_of(app140, f2["id"])) == 2 and len(translations_of(app140, f2["id"])) == 2

    # C) 缺 config_id → inline 兜底（tags/tool/prompt 用 inline）
    f4 = upload_file(api140, pid, "p04.png")
    run3 = wait_run(
        api140,
        post_run(
            api140,
            {
                "project_id": pid,
                "file_ids": [f4["id"]],
                "steps": [{"config_id": "sc_nope", "tags": ["mark", "translate"], "tool": "llm", "prompt": "inline 兜底提示词"}],
                "model": vision,
                "target_language": "zh-CN",
            },
        )["id"],
    )
    assert run3["status"] == "done" and run3["errors"] == []
    assert run3["request"]["steps"][0]["config_id"] == "sc_nope"
    assert run3["request"]["steps"][0]["prompt"] == "inline 兜底提示词"
    assert len(translations_of(app140, f4["id"])) == 2

    # D) target 优先级：顶层 target 优先于步骤 target（config target）；没顶层时步骤 target 兜底
    tcfg = api140.post(
        "/automation/step-configs",
        json={"name": "翻译配置target", "tags": ["translate"], "tool": "text_llm", "model": text, "target_language": "zh-CN"},
    ).json()
    s1 = create_source(api140, f3["id"], content="原文Z", vertices=v2.BOX_A)
    run4 = wait_run(
        api140,
        post_run(api140, {"project_id": pid, "file_ids": [f3["id"]], "steps": [{"config_id": tcfg["id"]}], "model": vision})["id"],
    )
    assert run4["status"] == "done" and run4["errors"] == []
    assert run4["request"]["target_language"] == "zh-CN", "顶层没给 → 用 config 的 target 兜底"
    assert translations_of(app140, f3["id"])[0]["target_language"] == "zh-CN"
    # 顶层 en-US 优先
    run5 = wait_run(
        api140,
        post_run(
            api140,
            {"project_id": pid, "file_ids": [f3["id"]], "steps": [{"config_id": tcfg["id"]}], "model": vision, "target_language": "en-US", "options": {"overwrite": "overwrite"}},
        )["id"],
    )
    assert run5["status"] == "done" and run5["request"]["target_language"] == "en-US"
    assert {t["target_language"] for t in translations_of(app140, f3["id"])} == {"zh-CN", "en-US"}, "顶层 target 优先（新增 en-US 译文）"

    # E) 步骤 inline target 兜底（无顶层）
    f5 = upload_file(api140, pid, "p05.png")
    create_source(api140, f5["id"], content="原文Y", vertices=v2.BOX_A)
    run6 = wait_run(
        api140,
        post_run(
            api140,
            {
                "project_id": pid,
                "file_ids": [f5["id"]],
                "steps": [{"tags": ["translate"], "tool": "text_llm", "model": text, "target_language": "en-US"}],
            },
        )["id"],
    )
    assert run6["status"] == "done" and run6["request"]["target_language"] == "en-US"
    assert translations_of(app140, f5["id"])[0]["target_language"] == "en-US"

    # F) config 里 model 是非视觉 + 视觉步骤 → 422 NOT_VISION（stage=签名）
    bad_cfg = api140.post(
        "/automation/step-configs",
        json={"name": "非视觉打标翻译", "tags": ["mark", "translate"], "tool": "llm", "model": text},
    ).json()
    res = api140.post(
        "/automation/runs",
        json={"project_id": pid, "steps": [{"config_id": bad_cfg["id"]}], "target_language": "zh-CN"},
    )
    assert res.status_code == 422 and res.json()["code"] == "AUTOMATION_MODEL_NOT_VISION"
    assert res.json()["stage"] == "mark+translate" and res.json()["step"] == 0


# ===========================================================================
# 8. steps echo / 错误 stage=签名 / 逐页继续
# ===========================================================================
def test_steps_echo_error_stage_and_continue(api140: Api, app140, llm140: FakeLLM140):
    pid = new_project(api140, name="steps echo")["id"]
    f1 = upload_file(api140, pid, "p01.png")
    f2 = upload_file(api140, pid, "p02.png")
    profile_id = setup_profile(api140)
    vision = mref(profile_id, "vision-m")
    llm140.behaviors = ["garbage"]
    r = post_run(
        api140,
        {
            "project_id": pid,
            "steps": [{"tags": ["mark", "translate"], "tool": "llm", "model": vision}],
            "target_language": "zh-CN",
        },
    )
    # echo：新 steps（含 config_id）+ 派生 stages（旧视图，无 config_id）
    assert r["request"]["steps"] == [
        {"config_id": None, "tags": ["mark", "translate"], "tool": "llm", "model": vision, "prompt": "", "target_language": "zh-CN"}
    ]
    st = r["request"]["stages"]
    assert st["mark"] == {"tool": "llm", "model": vision, "prompt": ""}
    assert st["extract"] == {"tool": "off", "model": None, "prompt": ""}
    assert st["translate"] == {"tool": "llm", "model": vision, "prompt": "", "target_language": "zh-CN"}
    assert "config_id" not in st["mark"]
    run = wait_run(api140, r["id"])
    assert run["status"] == "done" and run["progress"]["files_done"] == 2 and run["progress"]["files_failed"] == 1
    assert len(run["errors"]) == 1
    err = run["errors"][0]
    assert err["file_id"] == f1["id"] and err["stage"] == "mark+translate"
    assert "无法解析为 JSON" in err["message"]
    assert sources_of(app140, f1["id"]) == []
    assert len(sources_of(app140, f2["id"])) == 2 and len(translations_of(app140, f2["id"])) == 2
    assert run["stats"]["llm_calls"] == 2 and run["stats"]["failed_calls"] == 0
    assert [(e["kind"], e["ok"], e["page_id"]) for e in usage_events(app140, run["id"])] == [
        ("detect", 1, f1["id"]),
        ("detect", 1, f2["id"]),
    ]
    assert run["current"] is None
