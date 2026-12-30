"""task-311 · LLM 功能翻新后端（P0 + P1 后端）测试。

覆盖（REPORT-llm-flow-renovation §7）：
* 统一提示词 composer：BASE+SCHEMA+任务块+契约、变量渲染、未知变量、旧自定义 prompt 整段语义、旧 default_prompts 不变；
* translate_checks{source,boxes,order} 兼容矩阵（旧 translate_check/reorder_boxes、text_llm 禁用、旧 echo 不变）；
* 新 op：edit_source / set_position / set_direction / split / merge / add / delete；保留 position_type/text_direction；
  人工保护（manual/machine=0）、fill/overwrite、事务原子回滚、run 内幂等；
* 全量 LLM provenance 逐页自动跳过 source/boxes（order 不跳；fill 已有旧框不跳；auto_skip_redundant=false / 步骤 checks=on 强制）；
* fill 全已有译文仍执行检查/重排（旧实现 0 次调用）；
* mark / one-shot 保留模型返回顺序 + direction 落库；
* prompt-preview 与 runtime 同 composer（blocks / full_llm / auto-skipped 预测 / draft_overrides / 文本翻译禁用）；
* prompt-profiles CRUD + 运行时生效；presets v3 保存/运行展开、v2→v3 迁移。
"""

from __future__ import annotations

import json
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
    mark_sources_llm,
    model_ref,
    new_project,
    no_network,
    post_run,
    setup_profile,
    sources_of,
    stages,
    translations_of,
    upload_file,
    use_fake_detector,
    wait_run,
)

from moeflow_client.api import automation as automation_api  # noqa: E402
from moeflow_client.automation.llm_prompts import (  # noqa: E402
    BASE_SYSTEM,
    OUTPUT_CONTRACTS,
    TASK_BLOCKS,
    compose_prompt,
)
from moeflow_client.automation.presets import (  # noqa: E402
    DEFAULT_PROMPTS,
    FlowPresetStore,
    build_system_prompt,
)

P = "/automation"


def _vision_project(api: Api, name: str = "LLM 翻新") -> tuple[str, str, str]:
    profile_id = setup_profile(api)
    project = new_project(api, name=name)
    pid = project["id"]
    fid = upload_file(api, pid, "p01.png")["id"]
    return profile_id, pid, fid


def _run(api: Api, payload: dict) -> tuple[dict, dict]:
    body = post_run(api, payload)
    return body, wait_run(api, body["id"])


def _vision_payload(
    pid: str,
    profile_id: str,
    *,
    steps: list[dict] | None = None,
    stages_: dict | None = None,
    target: str = "zh-CN",
    model: str = "vision-m",
    **extra,
) -> dict:
    payload: dict = {
        "project_id": pid,
        "model": model_ref(profile_id, model),
        "target_language": target,
    }
    if steps is not None:
        payload["steps"] = steps
    if stages_ is not None:
        payload["stages"] = stages_
    payload.update(extra)
    return payload


def _cs(run: dict) -> dict:
    return run["check_stats"]


# ===========================================================================
# 1. 统一提示词 composer / 旧兼容
# ===========================================================================
def test_composer_defaults_custom_legacy_and_variables(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)

    # a) 默认 mark：[BASE, SCHEMA, task:mark, contract]，变量已渲染、无 {{ }}
    _, run = _run(api, _vision_payload(pid, profile_id, stages_=stages(mark="llm")))
    assert run["status"] == "done"
    sys_mark = llm.requests[-1]["system"]
    assert BASE_SYSTEM in sys_mark
    assert "【输入数据结构】" in sys_mark and "【任务：创建文字框" in sys_mark and "【输出契约】" in sys_mark
    assert "{{" not in sys_mark and "rtl" in sys_mark and "direction" in sys_mark
    assert "附加检查模式" not in sys_mark

    # b) 默认 vision 翻译（无检查）：只含翻译任务+契约，不注入检查/重排；user 附 text 锚点（task-65）
    f2 = upload_file(api, pid, "p02.png")
    s0 = create_source(api, f2["id"], content="原文A")
    llm.requests.clear()
    _, run = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="vision_llm"),
            file_ids=[f2["id"]],
        ),
    )
    assert run["status"] == "done"
    sys_v = llm.requests[-1]["system"]
    assert "【任务：漫画翻译（多模态" in sys_v and "【输入数据结构】" in sys_v
    assert "附加检查模式" not in sys_v and "corrections" not in sys_v and "order" not in sys_v
    user_v = llm.requests[-1]["user"]
    assert 'text="原文A"' in user_v  # task-65：all-off 也附源文锚点
    assert "position=" not in user_v and "translation=" not in user_v  # 但仍不发完整 structured 行

    # c) 旧自定义 prompt：整段自定义语义（旧 build_system_prompt + 缺格式关键词追加旧格式块）
    custom = "请只找出本页所有对话框。"
    llm.requests.clear()
    _, run = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            file_ids=[f2["id"]],
            stages_={"mark": {"tool": "llm", "prompt": custom}},
            options={"overwrite": "overwrite"},
        ),
    )
    sys_custom = llm.requests[-1]["system"]
    assert sys_custom == build_system_prompt("mark", custom)
    assert sys_custom.startswith(custom) and "boxes" in sys_custom and "bbox" in sys_custom

    # d) 旧自定义 + 检查：旧整段 system 后追加检查任务块与契约（旧 suffix 的升级）
    f3 = upload_file(api, pid, "p03.png")
    s = create_source(api, f3["id"], content="旧原文")
    mark_sources_llm(app, s["id"])
    llm.behaviors = ['json:{"translations":[{"i":0,"text":"译"}],"corrections":[{"op":"edit_source","i":0,"text":"新原文"}]}']
    llm.requests.clear()
    _, run = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            file_ids=[f3["id"]],
            stages_={"translate": {"tool": "vision_llm", "prompt": "旧自定义翻译提示词"}},
            options={"translate_checks": {"source": True, "boxes": False, "order": False}},
        ),
    )
    sys_custom_check = llm.requests[-1]["system"]
    assert sys_custom_check.startswith("旧自定义翻译提示词")
    assert "附加检查模式" in sys_custom_check and "核对并修正原文" in sys_custom_check
    assert "检查并修正框选" not in sys_custom_check  # boxes 未开
    assert [r["content"] for r in sources_of(app, f3["id"])] == ["新原文"]

    # e) 旧 7 套默认提示词 / build_system_prompt 保持原样（兼容旧调用方与 default_prompts API）
    assert set(DEFAULT_PROMPTS) == {
        "mark", "extract", "translate_text", "translate_vision", "mark_translate", "extract_translate", "mark_ocr_translate",
    }
    assert build_system_prompt("mark", "") == DEFAULT_PROMPTS["mark"]
    assert build_system_prompt("mark", custom) == sys_custom

    # f) 变量渲染：已知变量替换、未知变量原样保留并告警；{{schema}}/{{output_contract}} 可引用
    composed = compose_prompt(
        kind="translate_vision",
        checks={"source": True, "boxes": True, "order": True},
        overrides={"base": "角色 {{target_language}} / {{unknown_var}}", "task": "任务 {{reading_direction}} {{labels}}"},
        variables={"target_language": "简体中文", "reading_direction": "rtl", "labels": "IN/OUT"},
    )
    assert "角色 简体中文 / {{unknown_var}}" in composed["system_prompt"]
    assert "任务 rtl IN/OUT" in composed["system_prompt"]
    assert any("unknown_var" in w for w in composed["warnings"])
    ids = [b["id"] for b in composed["blocks"]]
    assert ids == [
        "base", "schema", "task:translate_vision", "task:task_check_source",
        "task:task_check_boxes", "task:task_reorder", "contract",
    ]
    assert composed["contract_key"] == "vision_check_order"


# ===========================================================================
# 2. prompt-preview：与 runtime 同 composer；自动跳过预测；草稿覆盖；文本翻译禁用
# ===========================================================================
def test_prompt_preview_blocks_auto_skip_and_text_disabled(api: Api, app):
    # a) 全量 LLM 两段式 + overwrite：source/boxes 不注入并被列入 skipped_blocks，order 仍注入
    res = api.post(
        f"{P}/prompt-preview",
        json={
            "preset_id": "fp_all_llm_two_stage",
            "overwrite": True,
            "target_language": "zh-CN",
            "sample": {"sources": [{"bbox": [0.1, 0.1, 0.4, 0.2], "text": "こんにちは", "position": "IN", "direction": "vertical"}]},
        },
    )
    assert res.status_code == 200, res.text
    pv = res.json()
    assert [s["step"] for s in pv["stages"]] == ["mark+ocr", "translate"]
    assert pv["full_llm"] is True
    assert pv["requested_checks"] == {"source": True, "boxes": True, "order": True}
    assert pv["checks"] == {"source": False, "boxes": False, "order": True}
    assert pv["auto_skipped"] == {"source": True, "boxes": True}
    tr = pv["stages"][1]
    ids = [b["id"] for b in tr["blocks"]]
    assert ids == ["base", "schema", "task:translate_vision", "task:task_reorder", "contract"]
    assert "task_check_source" not in json.dumps(tr["blocks"]) and "附加检查模式" not in tr["system_prompt"]
    assert {b["id"] for b in tr["skipped_blocks"]} == {"task:task_check_source", "task:task_check_boxes"}
    assert "全量 LLM" in " ".join(pv["skipped_notes"])
    # 页面上下文/框数据进了 user（与 runtime 同一 builder）
    assert "【页面上下文】" in tr["user_prompt"] and 'text="こんにちは"' in tr["user_prompt"]
    assert "position=IN direction=vertical" in tr["user_prompt"] and "locked=false" in tr["user_prompt"]
    # composed_text 按运行顺序含 system/user
    assert "步骤 1/2" in pv["composed_text"] and "步骤 2/2" in pv["composed_text"]
    assert tr["system_prompt"] in pv["composed_text"] and pv["stages"][0]["user_prompt"] in pv["composed_text"]

    # b) 本地→本地 OCR→多模态（默认预设）：本地步无提示词；只注入原文核对（task-64：默认不纠正框/不重排）
    res2 = api.post(
        f"{P}/prompt-preview",
        json={
            "preset_id": "fp_local_ocr_vision",
            "sample": {"sources": [{"bbox": [0.1, 0.1, 0.4, 0.2], "text": "A", "position": "IN", "direction": "auto"}]},
        },
    )
    pv2 = res2.json()
    assert [(s["step"], s["local"]) for s in pv2["stages"]] == [("mark", True), ("ocr", True), ("translate", False)]
    assert pv2["stages"][0]["system_prompt"] == "" and pv2["stages"][0]["blocks"] == []
    assert pv2["full_llm"] is False
    assert pv2["checks"] == {"source": True, "boxes": False, "order": False}
    assert pv2["auto_skipped"] == {"source": False, "boxes": False}
    tr2 = pv2["stages"][2]
    assert [b["id"] for b in tr2["blocks"]] == [
        "base", "schema", "task:translate_vision", "task:task_check_source", "contract",
    ]
    assert "核对并修正原文" in tr2["system_prompt"]
    assert "检查并修正框选" not in tr2["system_prompt"]
    assert "整理框的顺序" not in tr2["system_prompt"]
    assert tr2["contract_key"] == "vision_check"
    # 可复现：preview 的 system 与同一 composer + 同 variables 的直接调用完全一致
    manifest = compose_prompt(
        kind="translate_vision",
        checks={"source": True, "boxes": False, "order": False},
        variables={
            "target_language": "中文（简体）", "target_language_code": "zh-CN", "source_language": "ja",
            "page": "1", "page_count": "1", "reading_direction": "rtl", "image_width": "1600", "image_height": "2400",
        },
    )
    assert tr2["system_prompt"] == manifest["system_prompt"]

    # c) 文字翻译：三项强制禁用，不注入检查/重排块；给出 skipped 说明
    res3 = api.post(
        f"{P}/prompt-preview",
        json={
            "preset_id": "fp_all_llm_text",
            "translate_checks": {"source": True, "boxes": True, "order": True},
            "target_language": "zh-CN",
        },
    )
    pv3 = res3.json()
    tr3 = pv3["stages"][-1]
    assert tr3["tool"] == "text_llm"
    assert pv3["checks"] == {"source": False, "boxes": False, "order": False}
    assert "附加检查模式" not in tr3["system_prompt"] and "整理框的顺序" not in tr3["system_prompt"]
    assert "【输入数据结构】" not in tr3["system_prompt"]
    assert any("文字翻译不使用图片" in n for n in pv3["skipped_notes"])
    assert pv3["full_llm"] is False

    # d) 草稿覆盖 + 变量渲染：draft_overrides 叠在 profile 上（未保存），未知变量告警
    res4 = api.post(
        f"{P}/prompt-preview",
        json={
            "stages": {"translate": {"tool": "vision_llm"}, "mark": {"tool": "local"}},
            "target_language": "zh-CN",
            "draft_overrides": {
                "base": "草稿基础 {{target_language}} {{nope}}",
                "tasks": {"translate_vision": "草稿翻译任务"},
                "contracts": {"vision_check": "草稿契约"},
            },
            "sample": {"sources": [{"bbox": [0.1, 0.1, 0.4, 0.2], "text": "A"}]},
        },
    )
    assert res4.status_code == 200, res4.text
    pv4 = res4.json()
    tr4 = [s for s in pv4["stages"] if s["step"] == "translate"][0]
    assert "草稿基础 中文（简体） {{nope}}" in tr4["system_prompt"]
    assert "草稿翻译任务" in tr4["system_prompt"]
    assert any("nope" in w for w in pv4["warnings"])


def test_prompt_preview_project_fill_partial_and_auto_skip(api: Api, app):
    profile_id, pid, fid1 = _vision_project(api)
    fid2 = upload_file(api, pid, "p02.png")["id"]
    create_source(api, fid1, content="旧框")

    # 两页：fid1 已有旧框（fill 下 mark 步跳过 → 不跳过检查）；fid2 空页（LLM 重跑 → 自动跳过）
    base = {
        "project_id": pid,
        "preset_id": "fp_all_llm_two_stage",
        "overwrite": False,
        "target_language": "zh-CN",
        "file_ids": [fid1, fid2],
    }
    pv = api.post(f"{P}/prompt-preview", json=base).json()
    assert pv["auto_skipped"] == {"source": False, "boxes": False}, "部分页会跳过时仍展示检查块（未跳过页要检查）"
    assert pv["checks"] == {"source": True, "boxes": True, "order": True}
    assert any("部分页" in n for n in pv["skipped_notes"])
    tr = [s for s in pv["stages"] if s["step"] == "translate"][0]
    assert "task:task_check_source" in [b["id"] for b in tr["blocks"]]
    # 样例来自项目第一页（旧框）
    assert 'text="旧框"' in tr["user_prompt"] and "【页面上下文】" in tr["user_prompt"]

    # 只选空页 → 全部会被 LLM 重跑 → 自动跳过 source/boxes
    pv2 = api.post(f"{P}/prompt-preview", json={**base, "file_ids": [fid2]}).json()
    assert pv2["auto_skipped"] == {"source": True, "boxes": True}
    tr2 = [s for s in pv2["stages"] if s["step"] == "translate"][0]
    assert "task:task_check_boxes" not in [b["id"] for b in tr2["blocks"]]

    # overwrite=true → 即使有旧框也全部重跑 → 自动跳过
    pv3 = api.post(f"{P}/prompt-preview", json={**base, "overwrite": True}).json()
    assert pv3["auto_skipped"] == {"source": True, "boxes": True}

    # auto_skip_redundant=false（仍要检查）→ 不跳过
    pv4 = api.post(f"{P}/prompt-preview", json={**base, "file_ids": [fid2], "auto_skip_redundant": False}).json()
    assert pv4["auto_skipped"] == {"source": False, "boxes": False}
    assert pv4["checks"] == {"source": True, "boxes": True, "order": True}


# ===========================================================================
# 3. 提示词库：CRUD / 恢复默认 / 运行时生效 / 步骤/顶层覆盖
# ===========================================================================
def test_prompt_profiles_crud_and_runtime(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)
    s0 = create_source(api, fid, content="原文")
    mark_sources_llm(app, s0["id"])

    body = api.get(f"{P}/prompt-profiles").json()
    assert body["default_id"] == "pp_default"
    assert [x["id"] for x in body["items"]] == ["pp_default"]
    assert body["items"][0]["is_default"] is True
    assert any(v["name"] == "target_language" for v in body["variables"])
    assert body["prompt_library"]["base"] == BASE_SYSTEM

    # PUT pp_default：覆盖 base + translate_text 任务；其它任务仍回内置
    put = api.put(
        f"{P}/prompt-profiles/pp_default",
        json={"base": "自定义角色 {{target_language}}", "tasks": {"translate_text": "自定义文字翻译任务 {{target_language}}"}, "schema": "自定义 SCHEMA"},
    )
    assert put.status_code == 200, put.text
    eff = put.json()
    assert eff["base"] == "自定义角色 {{target_language}}"
    assert eff["tasks"]["translate_text"] == "自定义文字翻译任务 {{target_language}}"
    assert eff["tasks"]["translate_vision"] == TASK_BLOCKS["translate_vision"]
    assert eff["schema"] == "自定义 SCHEMA"

    # 运行时默认 profile 生效：文字翻译 system = 自定义 base + 任务 + 契约（变量已渲染）
    llm.behaviors = ['json:{"translations":[{"i":0,"text":"译文"}]}']
    llm.requests.clear()
    _, run = _run(
        api,
        _vision_payload(pid, profile_id, stages_={"translate": {"tool": "text_llm"}}, model="text-m"),
    )
    assert run["status"] == "done" and run["errors"] == []
    sys_text = llm.requests[-1]["system"]
    assert sys_text.startswith("自定义角色 中文（简体）")
    assert "自定义文字翻译任务 中文（简体）" in sys_text
    assert "【输出契约】" in sys_text

    # 恢复 pp_default → 回内置
    restored = api.post(f"{P}/prompt-profiles/pp_default/restore").json()
    assert restored["base"] == BASE_SYSTEM and restored["tasks"]["translate_text"] == TASK_BLOCKS["translate_text"]
    assert restored["schema"] == api.get(f"{P}/prompt-profiles").json()["prompt_library"]["schema"]

    # 自定义 profile（POST）→ 运行时按顶层 prompt_profile_id 选择；echo 回显
    created = api.post(
        f"{P}/prompt-profiles",
        json={"name": "我的视觉翻译", "tasks": {"translate_vision": "CUSTOM-VISION {{target_language}}"}},
    )
    assert created.status_code == 201, created.text
    cp = created.json()
    assert cp["id"].startswith("pp_") and cp["is_default"] is False
    llm.behaviors = ['json:{"translations":[{"i":0,"text":"译"}],"corrections":[{"op":"edit_source","i":0,"text":"新原文"}]}']
    llm.requests.clear()
    body2 = post_run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_={"translate": {"tool": "vision_llm"}},
            prompt_profile_id=cp["id"],
            options={"translate_checks": {"source": True, "boxes": False, "order": False}},
        ),
    )
    run2 = wait_run(api, body2["id"])
    assert run2["status"] == "done", run2
    assert body2["request"]["prompt_profile_id"] == cp["id"]
    sys_v = llm.requests[-1]["system"]
    assert "CUSTOM-VISION 中文（简体）" in sys_v
    assert "专业的漫画本地化从业者" in sys_v  # 只覆盖任务层；base 仍为内置
    assert [r["content"] for r in sources_of(app, fid)] == ["新原文"]

    # 步骤级 prompt_overrides（任务层）+ 顶层 profile：overrides 优先于 profile 任务，base 仍来自 profile/内置
    llm.behaviors = ['json:{"translations":[{"i":0,"text":"译2"}],"corrections":[]}']
    llm.requests.clear()
    run3 = wait_run(
        api,
        post_run(
            api,
            _vision_payload(
                pid,
                profile_id,
                steps=[{"tags": ["translate"], "tool": "vision_llm", "prompt_overrides": {"task": "OVERRIDE-TASK {{target_language}}"}}],
                prompt_profile_id=cp["id"],
                options={"overwrite": "overwrite"},
            ),
        )["id"],
    )
    assert run3["status"] == "done"
    assert "OVERRIDE-TASK 中文（简体）" in llm.requests[-1]["system"]
    assert "CUSTOM-VISION" not in llm.requests[-1]["system"]
    assert run3["request"]["steps"][0]["prompt_overrides"] == {"base": "", "task": "OVERRIDE-TASK {{target_language}}"}

    # 复制 / 恢复（自定义 → 内置内容副本）/ 删除
    copied = api.post(f"{P}/prompt-profiles/{cp['id']}/copy", json={"name": "副本"}).json()
    assert copied["id"] != cp["id"] and copied["name"] == "副本" and copied["tasks"]["translate_vision"].startswith("CUSTOM-VISION")
    restored_custom = api.post(f"{P}/prompt-profiles/{cp['id']}/restore").json()
    assert restored_custom["tasks"]["translate_vision"] == TASK_BLOCKS["translate_vision"]
    assert restored_custom["name"] == "我的视觉翻译"
    # 校验 / 边界
    assert api.put(f"{P}/prompt-profiles/pp_nope", json={"base": "x"}).status_code == 404
    assert api.put(f"{P}/prompt-profiles/{cp['id']}", json={"tasks": {"bogus": "x"}}).status_code == 422
    assert api.put(f"{P}/prompt-profiles/{cp['id']}", json={"tasks": {"bogus": "x"}}).json()["code"] == "PROMPT_PROFILE_INVALID"
    assert api.request("DELETE", f"{P}/prompt-profiles/pp_default").status_code == 422
    assert api.request("DELETE", f"{P}/prompt-profiles/pp_default").json()["code"] == "PROMPT_PROFILE_DEFAULT"
    assert api.request("DELETE", f"{P}/prompt-profiles/{cp['id']}").status_code == 200
    assert api.post(f"{P}/prompt-profiles/{cp['id']}/restore").status_code == 404
    # 未知 profile 运行时 → 422
    bad = api.post(
        "/automation/runs",
        json=_vision_payload(pid, profile_id, stages_=stages(translate="vision_llm"), prompt_profile_id="pp_missing"),
    )
    assert bad.status_code == 422 and bad.json()["code"] == "AUTOMATION_PROMPT_PROFILE_NOT_FOUND"


# ===========================================================================
# 4. 流程预设 v3：保存/更新运行展开；v2→v3 迁移
# ===========================================================================
def test_presets_v3_crud_and_runtime_expansion(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)
    s0 = create_source(api, fid, content="旧原文")
    mark_sources_llm(app, s0["id"])

    # 新建 v3 预设：一个 translate 步 + checks（source on / boxes off / order off）+ 任务覆盖 + auto_skip false
    created = api.post(
        f"{P}/presets",
        json={
            "name": "v3 检查预设",
            "description": "测试 v3 字段",
            "tags": ["custom", "llm"],
            "ui": {"llm_full": False, "auto_complete": False},
            "steps": [
                {
                    "tags": ["translate"],
                    "tool": "vision_llm",
                    "prompt_overrides": {"base": "", "task": "PRESET-TASK {{target_language}}"},
                    "checks": {"source": "on", "boxes": "off", "order": "off"},
                }
            ],
            "options": {"overwrite": "fill", "concurrency": 1, "auto_skip_redundant": False},
        },
    )
    assert created.status_code == 201, created.text
    p = created.json()
    assert p["version"] == 3 and p["tags"] == ["custom", "llm"] and p["ui"]["llm_full"] is False
    assert p["steps"][0]["checks"] == {"source": "on", "boxes": "off", "order": "off"}
    assert p["steps"][0]["prompt_overrides"]["task"] == "PRESET-TASK {{target_language}}"
    assert p["options"] == {"overwrite": "fill", "concurrency": 1, "auto_skip_redundant": False}

    # 只给 preset_id（无 steps/stages）→ 后端按预设展开 steps + options 默认；步骤 checks 驱动三项
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译"}],"corrections":[{"op":"edit_source","i":0,"text":"预设改原文"},{"op":"set_position","i":0,"position":"OUT"}]}'
    ]
    llm.requests.clear()
    body = post_run(
        api,
        {"project_id": pid, "preset_id": p["id"], "model": model_ref(profile_id, "vision-m"), "target_language": "zh-CN"},
    )
    assert body["request"]["preset_id"] == p["id"]
    assert body["request"]["steps"][0]["prompt_overrides"]["task"] == "PRESET-TASK {{target_language}}"
    assert body["request"]["steps"][0]["checks"] == {"source": "on", "boxes": "off", "order": "off"}
    assert body["request"]["options"]["translate_checks"] == {"source": True, "boxes": False, "order": False}
    assert body["request"]["options"]["auto_skip_redundant"] is False
    run = wait_run(api, body["id"])
    assert run["status"] == "done" and run["errors"] == [], run
    sysmsg = llm.requests[-1]["system"]
    assert "PRESET-TASK 中文（简体）" in sysmsg and "专业的漫画本地化从业者" in sysmsg
    assert "核对并修正原文" in sysmsg and "检查并修正框选" not in sysmsg and "整理框的顺序" not in sysmsg
    rows = sources_of(app, fid)
    assert [r["content"] for r in rows] == ["预设改原文"]
    assert rows[0]["position_type"] == 1, "boxes=off → set_position 被忽略"
    assert _cs(run)["ignored"] == 1 and _cs(run)["source_edit"] == 1

    # 更新预设：checks 全开 + auto_skip true + tags/ui 更新
    upd = api.put(
        f"{P}/presets/{p['id']}",
        json={
            "tags": ["updated"],
            "ui": {"tools": True},
            "steps": [{"tags": ["translate"], "tool": "vision_llm", "checks": {"source": "on", "boxes": "on", "order": "on"}}],
            "options": {"overwrite": "fill", "concurrency": 2, "auto_skip_redundant": True},
        },
    )
    assert upd.status_code == 200, upd.text
    ub = upd.json()
    assert ub["tags"] == ["updated"] and ub["ui"] == {"tools": True}
    assert ub["steps"][0]["checks"] == {"source": "on", "boxes": "on", "order": "on"}
    assert ub["options"]["auto_skip_redundant"] is True
    assert api.put(f"{P}/presets/{p['id']}", json={"steps": [{"tags": ["translate"], "tool": "vision_llm", "checks": "bogus"}]}).status_code == 422

    # 预设里 checks 三态 "auto"：全量 LLM 场景下可被自动跳过（对比 "on" 强制）
    auto_preset = api.post(
        f"{P}/presets",
        json={
            "name": "auto 检查预设",
            "steps": [
                {"tags": ["mark", "ocr"], "tool": "llm"},
                {"tags": ["translate"], "tool": "vision_llm", "checks": {"source": "auto", "boxes": "auto", "order": "on"}},
            ],
            "options": {"overwrite": "fill", "concurrency": 1, "auto_skip_redundant": True},
        },
    ).json()
    pid2 = new_project(api, name="auto 预设项目")["id"]
    f_q = upload_file(api, pid2, "q.png")["id"]
    llm.behaviors = [
        'json:{"boxes":[{"bbox":[0.1,0.1,0.5,0.25],"text":"あ","position":"IN"}]}',
        'json:{"translations":[{"i":0,"text":"啊"}],"corrections":[{"op":"edit_source","i":0,"text":"不该改"}],"order":[0]}',
    ]
    run_auto = wait_run(
        api,
        post_run(
            api,
            {"project_id": pid2, "preset_id": auto_preset["id"], "model": model_ref(profile_id, "vision-m"), "target_language": "zh-CN"},
        )["id"],
    )
    assert run_auto["status"] == "done" and run_auto["errors"] == [], run_auto
    assert _cs(run_auto)["auto_skipped_source"] == 1 and _cs(run_auto)["auto_skipped_boxes"] == 1
    assert [r["content"] for r in sources_of(app, f_q)] == ["あ"], "auto 检查被跳过 → correction 不落库"
    assert run_auto["skipped_reason"] and "全量 LLM" in run_auto["skipped_reason"]


def test_preset_v2_migration_to_v3(tmp_path: Path):
    ws = tmp_path / "v2-presets"
    ws.mkdir()
    v2 = {
        "version": 2,
        "default_id": "fp_01OLDDEFAULT00000000000000A",
        "presets": [
            {
                "id": "fp_01OLDDEFAULT00000000000000A",
                "name": "全流程：AI 打标+OCR → 多模态翻译",
                "description": "旧 seed①",
                "steps": [
                    {"config_id": None, "tags": ["mark", "ocr"], "tool": "llm", "model": None, "prompt": "", "target_language": None},
                    {"config_id": None, "tags": ["translate"], "tool": "vision_llm", "model": None, "prompt": "", "target_language": None},
                ],
                "options": {"overwrite": "fill", "concurrency": 1},
                "created_at": 100,
                "updated_at": 101,
            },
            {
                "id": "fp_01CUSTOM0000000000000000B",
                "name": "我的旧自定义",
                "description": "",
                "steps": [
                    {"config_id": None, "tags": ["mark"], "tool": "local", "model": None, "prompt": "", "target_language": None},
                    {"config_id": None, "tags": ["translate"], "tool": "text_llm", "model": None, "prompt": "旧翻译", "target_language": "zh-CN"},
                ],
                "options": {"overwrite": "overwrite", "concurrency": 2},
                "created_at": 200,
                "updated_at": 201,
            },
        ],
    }
    (ws / "flow_presets.json").write_text(json.dumps(v2, ensure_ascii=False), encoding="utf-8")
    store = FlowPresetStore(ws)
    assert store.ensure_loaded() is True
    assert store.last_migration == "v2->v3"
    items = [store._public(x) for x in store._presets]
    by_id = {x["id"]: x for x in items}
    # 旧 seed 改名但保留 id/时间戳；translate vision checks 推为 auto/auto/on；options 补 auto_skip
    old_default = by_id["fp_01OLDDEFAULT00000000000000A"]
    assert old_default["name"] == "全量 LLM 两段式：LLM 框选+OCR → LLM 翻译"
    assert old_default["created_at"] == 100 and old_default["updated_at"] == 101
    assert old_default["steps"][0]["checks"] is None and old_default["steps"][0]["prompt_profile_id"] == "pp_default"
    assert old_default["steps"][1]["checks"] == {"source": "auto", "boxes": "auto", "order": "on"}
    assert old_default["options"] == {"overwrite": "fill", "concurrency": 1, "auto_skip_redundant": True}
    assert old_default["tags"] == ["recommended", "llm_full"]
    # 自定义保留 id/名字/prompt；text_llm → checks off/off/off；vision→ auto
    custom = by_id["fp_01CUSTOM0000000000000000B"]
    assert custom["name"] == "我的旧自定义" and custom["steps"][1]["prompt"] == "旧翻译"
    assert custom["steps"][1]["checks"] == {"source": "off", "boxes": "off", "order": "off"}
    assert custom["steps"][0]["checks"] is None
    assert custom["options"]["auto_skip_redundant"] is True
    # 缺失的 v3 seed 被追加（旧 2 条 + 1 条自定义保留；旧 seed① 改名后匹配 1 条新 seed，其余 13 条补齐 → 15）
    assert len(items) == 15
    assert store.default_id() == "fp_01OLDDEFAULT00000000000000A", "旧默认 id 保留"
    doc = json.loads((ws / "flow_presets.json").read_text(encoding="utf-8"))
    assert doc["version"] == 3
    # task-43/64：v2→v3 写入两个一次性默认流程迁移标记；自定义/非旧内置默认保持不变
    assert sorted(doc["migrations"]) == [
        "default_flow_local_5step_v2",
        "default_flow_local_ocr_vision_v1",
    ]
    assert doc["default_id"] == "fp_01OLDDEFAULT00000000000000A"
    # 再次加载幂等（v3 不再迁移/重排）
    store2 = FlowPresetStore(ws)
    assert store2.ensure_loaded() is False
    assert [x["id"] for x in store2._presets] == [x["id"] for x in store._presets]


# ===========================================================================
# 5. translate_checks 兼容矩阵 + 新 op 回填
# ===========================================================================
def test_translate_checks_source_only_and_legacy_echo(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)
    s0 = create_source(api, fid, content="原文A")
    s1 = create_source(api, fid, content="原文B")
    s2 = create_source(api, fid, content="原文C")
    mark_sources_llm(app, s0["id"], s1["id"], s2["id"])
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A"},{"i":1,"text":"译B"},{"i":2,"text":"译C"}],"corrections":['
        '{"op":"edit_source","i":0,"text":"原文A改"},'
        '{"op":"split","i":1,"boxes":[{"bbox":[0.1,0.1,0.3,0.2],"text":"X"}]},'
        '{"op":"set_position","i":2,"position":"OUT"}]}'
    ]
    body, run = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="vision_llm"),
            options={"translate_checks": {"source": True, "boxes": False, "order": False}},
        ),
    )
    assert run["status"] == "done" and run["errors"] == [], run
    opts = body["request"]["options"]
    assert opts["translate_checks"] == {"source": True, "boxes": False, "order": False}
    assert opts["translate_check"] is True and "reorder_boxes" not in opts
    req = llm.requests[-1]
    assert "附加检查模式" in req["system"]
    assert "核对并修正原文" in req["system"] and "检查并修正框选" not in req["system"] and "整理框的顺序" not in req["system"]
    assert 'text="原文A"' in req["user"] and 'translation=""' in req["user"]
    assert "position=IN" in req["user"] and "direction=auto" in req["user"] and "locked=false" in req["user"]
    assert "【页面上下文】" in req["user"]
    rows = sources_of(app, fid)
    assert [(r["slid"], r["content"]) for r in rows] == [(s0["id"], "原文A改"), (s1["id"], "原文B"), (s2["id"], "原文C")]
    assert [(r["slid"], r["rank"]) for r in rows] == [(s0["id"], 0), (s1["id"], 1), (s2["id"], 2)]
    cs = _cs(run)
    assert cs["enabled"] == 1 and cs["source_edit"] == 1 and cs["edit"] == 1 and cs["applied"] == 1
    assert cs["split"] == 0 and cs["position"] == 0 and cs["rebuilt"] == 0
    assert cs["ignored"] == 2 and cs["invalid"] == 0
    assert {t["slid"]: t["content"] for t in translations_of(app, fid)} == {
        s0["id"]: "译A", s1["id"]: "译B", s2["id"]: "译C",
    }
    # check_stats 新字段恒在
    assert {"source_edit", "position", "direction", "layout_applied", "layout_skipped", "ignored", "skipped_protected", "rebuilt", "auto_skipped_source", "auto_skipped_boxes"} <= set(cs)

    # 旧 translate_check=true → source+boxes=true（order 仍 false）；只给旧字段时 echo 不含新字段
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A2"},{"i":1,"text":"译B2"},{"i":2,"text":"译C2"}],"corrections":['
        '{"op":"set_position","i":0,"position":"OUT"},{"op":"set_direction","i":1,"direction":"vertical"},'
        '{"op":"split","i":2,"boxes":[{"bbox":[0.1,0.1,0.3,0.2],"text":"C1","translation":"译C1"}]}]}'
    ]
    body2, run2 = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="vision_llm"),
            options={"translate_check": True, "overwrite": "overwrite"},
        ),
    )
    assert run2["status"] == "done" and run2["errors"] == [], run2
    opts2 = body2["request"]["options"]
    assert opts2.get("translate_check") is True and "translate_checks" not in opts2 and "reorder_boxes" not in opts2
    assert "核对并修正原文" in llm.requests[-1]["system"] and "检查并修正框选" in llm.requests[-1]["system"]
    assert "整理框的顺序" not in llm.requests[-1]["system"]
    rows2 = sources_of(app, fid)
    assert [r["content"] for r in rows2] == ["原文A改", "原文B", "C1"]
    by_content = {r["content"]: r for r in rows2}
    assert by_content["原文A改"]["position_type"] == 2
    assert by_content["原文B"]["text_direction"] == "vertical"
    cs2 = _cs(run2)
    assert cs2["position"] == 1 and cs2["direction"] == 1 and cs2["split"] == 1 and cs2["rebuilt"] == 1


def test_translate_checks_boxes_only_split_inherit_and_preserve(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)
    s0 = create_source(api, fid, content="原文A", position_type=1)
    s1 = create_source(api, fid, content="原文B", position_type=1, text_direction="horizontal")
    s2 = create_source(api, fid, content="原文C", position_type=2, text_direction="vertical")
    s3 = create_source(api, fid, content="原文D", position_type=2, text_direction="vertical")
    mark_sources_llm(app, s0["id"], s1["id"], s2["id"], s3["id"])
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A"},{"i":1,"text":"译B"},{"i":2,"text":"译C"},{"i":3,"text":"译D"}],"corrections":['
        '{"op":"edit_source","i":0,"text":"不该改原文"},'
        '{"op":"set_position","i":1,"position":"OUT"},'
        '{"op":"set_direction","i":2,"direction":"horizontal"},'
        '{"op":"split","i":3,"boxes":['
        '{"bbox":[0.10,0.10,0.30,0.20],"text":"D1","translation":"译D1","position":"IN","direction":"horizontal"},'
        '{"bbox":[0.40,0.10,0.70,0.20],"text":"D2","translation":"译D2"}]}]}'
    ]
    body, run = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="vision_llm"),
            options={"translate_checks": {"source": False, "boxes": True, "order": False}},
        ),
    )
    assert run["status"] == "done" and run["errors"] == [], run
    assert body["request"]["options"]["translate_checks"] == {"source": False, "boxes": True, "order": False}
    assert body["request"]["options"]["translate_check"] is True
    sysmsg = llm.requests[-1]["system"]
    assert "核对并修正原文" not in sysmsg and "检查并修正框选" in sysmsg and "整理框的顺序" not in sysmsg
    rows = sources_of(app, fid)
    assert [r["content"] for r in rows] == ["原文A", "原文B", "原文C", "D1", "D2"]
    assert [r["rank"] for r in rows] == [0, 1, 2, 3, 4]
    # edit_source 被 flags 忽略（content 不变）；set_position / set_direction 原地生效（重建后保留）
    assert [r["position_type"] for r in rows] == [1, 2, 2, 1, 2], "s1→OUT；s2 原 OUT；D1 给定 IN；D2 继承父框 OUT"
    assert [r["text_direction"] for r in rows] == [None, "horizontal", "horizontal", "horizontal", "vertical"]
    # 整页重建 → 新 slid；旧框译文（未结构替换的）保留；split 子框译文用子项
    assert {r["slid"] for r in rows}.isdisjoint({s0["id"], s1["id"], s2["id"], s3["id"]})
    by_slid = {t["slid"]: t["content"] for t in translations_of(app, fid)}
    assert {r["content"]: by_slid.get(r["slid"]) for r in rows} == {
        "原文A": "译A", "原文B": "译B", "原文C": "译C", "D1": "译D1", "D2": "译D2",
    }
    cs = _cs(run)
    assert cs["ignored"] == 1 and cs["source_edit"] == 0 and cs["edit"] == 0
    assert cs["position"] == 1 and cs["direction"] == 1 and cs["layout_applied"] == 2
    assert cs["split"] == 1 and cs["applied"] == 3 and cs["rebuilt"] == 1
    assert cs["invalid"] == 0 and cs["skipped_protected"] == 0


def test_translate_checks_order_only_flags_filter(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)
    s0 = create_source(api, fid, content="A")
    s1 = create_source(api, fid, content="B")
    s2 = create_source(api, fid, content="C")
    mark_sources_llm(app, s0["id"], s1["id"], s2["id"])
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A"},{"i":1,"text":"译B"},{"i":2,"text":"译C"}],"order":[2,0,1],'
        '"corrections":[{"op":"edit_source","i":0,"text":"不该应用"},{"op":"split","i":1,"boxes":[{"bbox":[0.1,0.1,0.3,0.2],"text":"X"}]}]}'
    ]
    body, run = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="vision_llm"),
            options={"translate_checks": {"source": False, "boxes": False, "order": True}},
        ),
    )
    assert run["status"] == "done" and run["errors"] == [], run
    opts = body["request"]["options"]
    assert opts["translate_checks"] == {"source": False, "boxes": False, "order": True}
    assert opts.get("reorder_boxes") is True and "translate_check" not in opts
    sysmsg = llm.requests[-1]["system"]
    assert "整理框的顺序" in sysmsg and "附加检查模式" not in sysmsg
    assert "按阅读顺序" in llm.requests[-1]["user"] and "order" in llm.requests[-1]["user"]
    assert "corrections" not in llm.requests[-1]["user"]
    rows = sources_of(app, fid)
    assert [r["slid"] for r in rows] == [s2["id"], s0["id"], s1["id"]]
    assert [r["content"] for r in rows] == ["C", "A", "B"]
    cs = _cs(run)
    assert cs["order_applied"] == 3 and cs["order_skipped"] == 0 and cs["order_invalid"] == 0
    assert cs["enabled"] == 0 and cs["applied"] == 0 and cs["edit"] == 0 and cs["rebuilt"] == 0


def test_text_llm_disables_checks(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)
    s0 = create_source(api, fid, content="原文")
    llm.behaviors = ['json:{"translations":[{"i":0,"text":"译文"}],"corrections":[{"op":"edit_source","i":0,"text":"不该改"}],"order":[0]}']
    body, run = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="text_llm"),
            model="text-m",
            options={"translate_checks": {"source": True, "boxes": True, "order": True}},
        ),
    )
    assert run["status"] == "done" and run["errors"] == [], run
    # 服务端强制禁用：echo 全 false；不调用检查/重排
    assert body["request"]["options"]["translate_checks"] == {"source": False, "boxes": False, "order": False}
    assert "translate_check" not in body["request"]["options"]
    assert "附加检查模式" not in llm.requests[-1]["system"] and "整理框的顺序" not in llm.requests[-1]["system"]
    assert "核对并修正原文" not in llm.requests[-1]["system"]
    assert [r["content"] for r in sources_of(app, fid)] == ["原文"]
    assert [t["content"] for t in translations_of(app, fid)] == ["译文"]
    cs = _cs(run)
    assert cs["enabled"] == 0 and cs["applied"] == 0 and cs["order_applied"] == 0 and cs["edit"] == 0


# ===========================================================================
# 6. 人工保护 / overwrite / fill
# ===========================================================================
def test_manual_protection_and_overwrite(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)
    s0 = create_source(api, fid, content="人工原文")  # manual / machine=0 → locked
    s1 = create_source(api, fid, content="人工原文2")

    behavior = (
        'json:{"translations":[{"i":0,"text":"译0"},{"i":1,"text":"译1"}],"corrections":['
        '{"op":"edit_source","i":0,"text":"改人工"},'
        '{"op":"set_position","i":0,"position":"OUT"},'
        '{"op":"split","i":1,"boxes":[{"bbox":[0.10,0.10,0.30,0.20],"text":"拆","translation":"拆译"}]},'
        '{"op":"add","bbox":[0.60,0.60,0.80,0.70],"text":"补","translation":"补译","position":"OUT"}]}'
    )
    # fill：人工字段/结构全部受保护（skipped_protected），译文照常
    llm.behaviors = [behavior]
    _, run = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="vision_llm"),
            options={"translate_checks": {"source": True, "boxes": True, "order": False}},
        ),
    )
    assert run["status"] == "done" and run["errors"] == [], run
    rows = sources_of(app, fid)
    assert [(r["slid"], r["content"], r["position_type"]) for r in rows] == [
        (s0["id"], "人工原文", 1), (s1["id"], "人工原文2", 1),
    ]
    assert {t["slid"]: t["content"] for t in translations_of(app, fid)} == {s0["id"]: "译0", s1["id"]: "译1"}
    cs = _cs(run)
    assert cs["applied"] == 0 and cs["rebuilt"] == 0 and cs["source_edit"] == 0
    assert cs["position"] == 0 and cs["direction"] == 0 and cs["split"] == 0
    assert cs["skipped_protected"] == 4, "edit_source + set_position + split + add 全被保护"
    assert cs["layout_skipped"] == 1, "set_position 被保护（layout 类被跳过）"

    # overwrite=true：不受保护 → 字段/结构照常覆盖
    llm.behaviors = [behavior]
    _, run2 = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="vision_llm"),
            options={"translate_checks": {"source": True, "boxes": True, "order": False}, "overwrite": "overwrite"},
        ),
    )
    assert run2["status"] == "done" and run2["errors"] == [], run2
    rows2 = sources_of(app, fid)
    assert [r["content"] for r in rows2] == ["改人工", "拆", "补"]
    assert [r["position_type"] for r in rows2] == [2, 1, 2]
    cs2 = _cs(run2)
    assert cs2["skipped_protected"] == 0 and cs2["rebuilt"] == 1
    assert cs2["source_edit"] == 1 and cs2["position"] == 1 and cs2["split"] == 1 and cs2["add"] == 1
    by_content = {r["content"]: t["content"] for r in rows2 for t in translations_of(app, fid) if t["slid"] == r["slid"]}
    assert by_content == {"改人工": "译0", "拆": "拆译", "补": "补译"}


# ===========================================================================
# 7. 自动跳过 provenance / fill 旧框 / 强制检查 / fill 全已有译文仍检查
# ===========================================================================
def test_auto_skip_full_llm_provenance_and_order(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)
    steps = [
        {"tags": ["mark", "ocr"], "tool": "llm", "model": model_ref(profile_id, "vision-m")},
        {"tags": ["translate"], "tool": "vision_llm", "model": model_ref(profile_id, "vision-m")},
    ]
    llm.behaviors = [
        'json:{"boxes":[{"bbox":[0.1,0.1,0.5,0.25],"text":"こんにちは","position":"IN"},{"bbox":[0.55,0.6,0.9,0.85],"text":"さようなら","position":"OUT"}]}',
        'json:{"translations":[{"i":0,"text":"你好"},{"i":1,"text":"再见"}],"order":[1,0],'
        '"corrections":[{"op":"edit_source","i":0,"text":"不该应用"},{"op":"split","i":1,"boxes":[{"bbox":[0.1,0.1,0.3,0.2],"text":"X"}]}]}',
    ]
    body, run = _run(
        api,
        {
            "project_id": pid,
            "steps": steps,
            "target_language": "zh-CN",
            "options": {"translate_checks": {"source": True, "boxes": True, "order": True}},
        },
    )
    assert run["status"] == "done" and run["errors"] == [], run
    assert len(llm.requests) == 2
    req = llm.requests[-1]
    # source/boxes 跳过：不注入检查任务块；order 仍注入；输入仍是整页框（结构化）
    assert "整理框的顺序" in req["system"] and "附加检查模式" not in req["system"]
    assert "核对并修正原文" not in req["system"] and "检查并修正框选" not in req["system"]
    assert "按阅读顺序" in req["user"] and 'text="こんにちは"' in req["user"]
    rows = sources_of(app, fid)
    assert [r["content"] for r in rows] == ["さようなら", "こんにちは"], "order [1,0] 生效；corrections 被忽略"
    assert [r["rank"] for r in rows] == [0, 1]
    assert {t["slid"]: t["content"] for t in translations_of(app, fid)} == {
        rows[0]["slid"]: "再见", rows[1]["slid"]: "你好",
    }
    cs = _cs(run)
    assert cs["skipped_redundant"] == 1 and cs["auto_skipped_source"] == 1 and cs["auto_skipped_boxes"] == 1
    assert cs["applied"] == 0 and cs["edit"] == 0 and cs["rebuilt"] == 0 and cs["enabled"] == 0
    assert cs["order_applied"] == 2 and cs["ignored"] == 2
    assert run["auto_skip"] == {"enabled": True, "pages_skipped": 1, "source_pages": 1, "boxes_pages": 1}
    assert run["skipped_reason"] and "全量 LLM" in run["skipped_reason"]


def test_auto_skip_fill_existing_sources_still_checks(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)
    s0 = create_source(api, fid, content="旧原文A")
    s1 = create_source(api, fid, content="旧原文B")
    mark_sources_llm(app, s0["id"], s1["id"])
    steps = [
        {"tags": ["mark", "ocr"], "tool": "llm", "model": model_ref(profile_id, "vision-m")},
        {"tags": ["translate"], "tool": "vision_llm", "model": model_ref(profile_id, "vision-m")},
    ]
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A"},{"i":1,"text":"译B"}],"order":[1,0],'
        '"corrections":[{"op":"edit_source","i":0,"text":"新原文A"},{"op":"set_position","i":1,"position":"OUT"}]}'
    ]
    _, run = _run(
        api,
        {
            "project_id": pid,
            "steps": steps,
            "target_language": "zh-CN",
            "options": {"translate_checks": {"source": True, "boxes": True, "order": True}},
        },
    )
    assert run["status"] == "done" and run["errors"] == [], run
    assert len(llm.requests) == 1, "fill 已有框 → mark 步跳过（0 次调用），不产生本轮 provenance"
    req = llm.requests[-1]
    assert "核对并修正原文" in req["system"] and "检查并修正框选" in req["system"] and "整理框的顺序" in req["system"]
    assert "附加检查模式" in req["system"]
    assert 'text="旧原文A"' in req["user"]
    rows = sources_of(app, fid)
    assert [r["content"] for r in rows] == ["旧原文B", "新原文A"]
    assert [r["slid"] for r in rows] == [s1["id"], s0["id"]]
    assert rows[0]["position_type"] == 2, "s1 set_position OUT 生效"
    cs = _cs(run)
    assert cs["skipped_redundant"] == 0 and cs["auto_skipped_source"] == 0 and cs["auto_skipped_boxes"] == 0
    assert cs["enabled"] == 1 and cs["source_edit"] == 1 and cs["position"] == 1 and cs["applied"] == 2
    assert cs["order_applied"] == 2
    assert run["auto_skip"]["pages_skipped"] == 0 and run["skipped_reason"] is None


def test_auto_skip_disabled_and_step_checks_on_force(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)
    steps = [
        {"tags": ["mark", "ocr"], "tool": "llm", "model": model_ref(profile_id, "vision-m")},
        {"tags": ["translate"], "tool": "vision_llm", "model": model_ref(profile_id, "vision-m")},
    ]
    # a) auto_skip_redundant=false → 强制检查（全量 LLM 仍执行 source/boxes）
    llm.behaviors = [
        'json:{"boxes":[{"bbox":[0.1,0.1,0.5,0.25],"text":"こんにちは","position":"IN"},{"bbox":[0.55,0.6,0.9,0.85],"text":"さようなら","position":"OUT"}]}',
        'json:{"translations":[{"i":0,"text":"你好"},{"i":1,"text":"再见"}],"corrections":[{"op":"edit_source","i":0,"text":"こんにちは!"}],"order":[1,0]}',
    ]
    body, run = _run(
        api,
        {
            "project_id": pid,
            "steps": steps,
            "target_language": "zh-CN",
            "options": {"translate_checks": {"source": True, "boxes": True, "order": True}, "auto_skip_redundant": False},
        },
    )
    assert run["status"] == "done" and run["errors"] == [], run
    assert body["request"]["options"]["auto_skip_redundant"] is False
    assert "核对并修正原文" in llm.requests[-1]["system"] and "检查并修正框选" in llm.requests[-1]["system"]
    cs = _cs(run)
    assert cs["skipped_redundant"] == 0 and cs["enabled"] == 1 and cs["source_edit"] == 1
    assert any(r["content"] == "こんにちは!" for r in sources_of(app, fid))
    assert run["auto_skip"]["pages_skipped"] == 0 and run["skipped_reason"] is None

    # b) 步骤 checks 显式 "on"（预设「总是检查」语义）→ 即使 auto_skip_redundant=true 也不跳
    pid2 = new_project(api, name="step on")["id"]
    f_q = upload_file(api, pid2, "q.png")["id"]
    on_checks = {"source": "on", "boxes": "on", "order": "on"}
    steps_on = [
        {"tags": ["mark", "ocr"], "tool": "llm", "model": model_ref(profile_id, "vision-m")},
        {
            "tags": ["translate"],
            "tool": "vision_llm",
            "model": model_ref(profile_id, "vision-m"),
            "checks": on_checks,
        },
    ]
    llm.behaviors = [
        'json:{"boxes":[{"bbox":[0.1,0.1,0.5,0.25],"text":"あ","position":"IN"}]}',
        'json:{"translations":[{"i":0,"text":"啊"}],"corrections":[{"op":"edit_source","i":0,"text":"ア"}]}',
    ]
    body2, run2 = _run(
        api,
        {"project_id": pid2, "steps": steps_on, "target_language": "zh-CN", "options": {"translate_checks": {"source": True, "boxes": True, "order": True}}},
    )
    assert run2["status"] == "done" and run2["errors"] == [], run2
    assert body2["request"]["steps"][1]["checks"] == on_checks
    assert "核对并修正原文" in llm.requests[-1]["system"]
    assert _cs(run2)["skipped_redundant"] == 0 and _cs(run2)["source_edit"] == 1
    assert sources_of(app, f_q)[0]["content"] == "ア"


def test_fill_all_translated_still_checks_and_reorders(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)
    s0 = create_source(api, fid, content="A")
    s1 = create_source(api, fid, content="B")
    mark_sources_llm(app, s0["id"], s1["id"])
    add_translation(api, s0["id"], "旧译A")
    add_translation(api, s1["id"], "旧译B")

    # 全已有译文 + 三项检查开：仍调用模型（旧实现 work 为空直接 return）→ corrections/order 生效；
    # fill 不覆盖已有译文；未结构替换 → slid 保留
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"新译A"},{"i":1,"text":"新译B"}],'
        '"corrections":[{"op":"edit_source","i":0,"text":"A2"},{"op":"set_position","i":1,"position":"OUT"}],"order":[1,0]}'
    ]
    _, run = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="vision_llm"),
            options={"translate_checks": {"source": True, "boxes": True, "order": True}},
        ),
    )
    assert run["status"] == "done" and run["errors"] == [], run
    assert len(llm.requests) == 1, "fill 全已有译文但开了检查/重排 → 仍调用 1 次"
    assert 'text="A"' in llm.requests[-1]["user"] and "translation=\"旧译A\"" in llm.requests[-1]["user"]
    rows = sources_of(app, fid)
    assert [r["slid"] for r in rows] == [s1["id"], s0["id"]]
    assert [r["content"] for r in rows] == ["B", "A2"]
    assert rows[0]["position_type"] == 2
    trs = {t["slid"]: t["content"] for t in translations_of(app, fid)}
    assert trs == {s0["id"]: "旧译A", s1["id"]: "旧译B"}, "fill 不覆盖已有译文"
    cs = _cs(run)
    assert cs["enabled"] == 1 and cs["source_edit"] == 1 and cs["position"] == 1 and cs["applied"] == 2
    assert cs["order_applied"] == 2 and cs["rebuilt"] == 0

    # 全已有译文 + 仅 order：仍调用 1 次（只重排）
    llm.behaviors = ['json:{"translations":[{"i":0,"text":"X"},{"i":1,"text":"Y"}],"order":[0,1]}']
    llm.requests.clear()
    _, run2 = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="vision_llm"),
            options={"translate_checks": {"source": False, "boxes": False, "order": True}},
        ),
    )
    assert run2["status"] == "done" and run2["errors"] == [], run2
    assert len(llm.requests) == 1
    assert [r["slid"] for r in sources_of(app, fid)] == [s1["id"], s0["id"]], "order [0,1] 保持现有顺序不变"

    # 全已有译文 + 三项全关：0 次调用（旧行为保持）
    llm.behaviors = []
    llm.requests.clear()
    _, run3 = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="vision_llm"),
            options={"translate_checks": {"source": False, "boxes": False, "order": False}},
        ),
    )
    assert run3["status"] == "done" and run3["errors"] == []
    assert len(llm.requests) == 0
    assert [t["content"] for t in translations_of(app, fid)] == ["旧译B", "旧译A"]


# ===========================================================================
# 8. 事务原子性：结构重建 + 译文写入在同一事务；中途异常整页回滚
# ===========================================================================
def test_corrections_transaction_rolls_back_on_failure(api: Api, app, llm: FakeLLM, monkeypatch):
    profile_id, pid, fid = _vision_project(api)
    s0 = create_source(api, fid, content="原文A")
    s1 = create_source(api, fid, content="原文B")
    mark_sources_llm(app, s0["id"], s1["id"])
    before = [(r["slid"], r["content"], r["rank"]) for r in sources_of(app, fid)]

    def boom(self, conn, fid_, pairs, *, lang):
        raise RuntimeError("injected-upsert-failure")

    monkeypatch.setattr(automation_api._RunContext, "_upsert_translations_conn", boom)
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A"},{"i":1,"text":"译B"}],"corrections":['
        '{"op":"edit_source","i":0,"text":"改A"},'
        '{"op":"split","i":1,"boxes":[{"bbox":[0.10,0.10,0.30,0.20],"text":"拆","translation":"拆译"}]}]}'
    ]
    _, run = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="vision_llm"),
            options={"translate_checks": {"source": True, "boxes": True, "order": False}},
        ),
    )
    # 该页记错（非致命），但数据库必须整页回滚：旧 source / 译文 / 属性全不变
    assert run["progress"]["files_failed"] == 1
    assert any("injected-upsert-failure" in e["message"] for e in run["errors"])
    assert [(r["slid"], r["content"], r["rank"]) for r in sources_of(app, fid)] == before
    assert translations_of(app, fid) == []
    monkeypatch.undo()

    # 回滚后同页仍可正常重跑（事务未留半状态）
    llm.behaviors = [
        'json:{"translations":[{"i":0,"text":"译A"},{"i":1,"text":"译B"}],"corrections":['
        '{"op":"edit_source","i":0,"text":"改A"},'
        '{"op":"split","i":1,"boxes":[{"bbox":[0.10,0.10,0.30,0.20],"text":"拆","translation":"拆译"}]}]}'
    ]
    _, run2 = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            stages_=stages(translate="vision_llm"),
            options={"translate_checks": {"source": True, "boxes": True, "order": False}, "overwrite": "overwrite"},
        ),
    )
    assert run2["status"] == "done" and run2["errors"] == [], run2
    rows = sources_of(app, fid)
    assert [r["content"] for r in rows] == ["改A", "拆"]
    by_content = {r["content"]: t["content"] for r in rows for t in translations_of(app, fid) if t["slid"] == r["slid"]}
    assert by_content == {"改A": "译A", "拆": "拆译"}


# ===========================================================================
# 9. mark / one-shot：保留模型返回顺序 + direction 落库
# ===========================================================================
def test_mark_and_one_shot_preserve_order_and_direction(api: Api, app, llm: FakeLLM):
    profile_id, pid, fid = _vision_project(api)
    # a) one-shot：数组顺序=阅读顺序（不要按 y/x 重排）；position/direction 落库
    llm.behaviors = [
        'json:{"boxes":['
        '{"bbox":[0.60,0.70,0.90,0.90],"text":"下","translation":"下译","position":"OUT","direction":"vertical"},'
        '{"bbox":[0.10,0.10,0.40,0.25],"text":"上","translation":"上译","position":"IN","direction":"horizontal"}]}'
    ]
    body, run = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            steps=[{"tags": ["mark", "ocr", "translate"], "tool": "llm", "model": model_ref(profile_id, "vision-m")}],
        ),
    )
    assert run["status"] == "done" and run["errors"] == [], run
    assert "【任务：一步完成本页的框选、OCR 原文识别" in llm.requests[-1]["system"]
    rows = sources_of(app, fid)
    assert [r["content"] for r in rows] == ["下", "上"], "保留模型返回顺序（不按 y/x 重排）"
    assert [r["rank"] for r in rows] == [0, 1]
    assert [r["position_type"] for r in rows] == [2, 1]
    assert [r["text_direction"] for r in rows] == ["vertical", "horizontal"]
    assert {t["slid"]: t["content"] for t in translations_of(app, fid)} == {rows[0]["slid"]: "下译", rows[1]["slid"]: "上译"}
    assert run["check_stats"]["enabled"] == 0 and run["check_stats"]["rebuilt"] == 0

    # b) mark [mark] + llm：保留顺序 + direction；不写原文
    f2 = upload_file(api, pid, "p02.png")
    llm.behaviors = [
        'json:{"boxes":['
        '{"bbox":[0.70,0.10,0.90,0.30],"text":"右","position":"IN","direction":"vertical"},'
        '{"bbox":[0.05,0.10,0.25,0.30],"text":"左","position":"IN","direction":"horizontal"}]}'
    ]
    _, run2 = _run(
        api,
        _vision_payload(
            pid,
            profile_id,
            file_ids=[f2["id"]],
            steps=[{"tags": ["mark"], "tool": "llm", "model": model_ref(profile_id, "vision-m")}],
        ),
    )
    assert run2["status"] == "done" and run2["errors"] == [], run2
    rows2 = sources_of(app, f2["id"])
    assert [r["content"] for r in rows2] == ["", ""]
    assert [r["text_direction"] for r in rows2] == ["vertical", "horizontal"]
    assert rows2[0]["vertices_json"] and json.loads(rows2[0]["vertices_json"])[0] == pytest.approx(0.70)
