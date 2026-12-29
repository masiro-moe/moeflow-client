"""task-140 · 步骤配置 v2（tag 组合）+ 预设 steps/config_id 解析 + v1→v2 迁移。

复用 `test_automation_v2.py` 的 app/LLM 夹具（全部 mock，零网络）。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_automation_v2 as v2  # noqa: E402
from test_automation_v2 import (  # noqa: E402
    Api,
    api,
    app,
    llm,
    make_app,
    make_png,
    mref,
    new_project,
    no_network,
    setup_profile,
    upload_file,
)
from moeflow_client.app import create_app  # noqa: E402

ALL_COMBOS = [
    "mark",
    "ocr",
    "translate",
    "mark+ocr",
    "mark+translate",
    "ocr+translate",
    "mark+ocr+translate",
]
SEED_NAMES = [
    "AI 小视觉模型·打标+OCR",
    "AI 打标+翻译",
    "AI 提取+翻译",
    "AI 一步到位（打标+OCR+翻译）",
    "本地框选",
    "AI 仅出框",
    "AI 提取原文",
    "文字翻译",
    "多模态翻译",
]


def close_app(app) -> None:
    app.state.automation.shutdown(wait=False)
    app.state.detect_tasks.shutdown(wait=False)
    try:
        asyncio.run(app.state.proxy_client.aclose())
    except Exception:  # noqa: BLE001
        pass
    app.state.db.close()


def sc(api: Api) -> dict:
    res = api.get("/automation/step-configs")
    assert res.status_code == 200, res.text
    return res.json()


def preset_list(api: Api) -> dict:
    res = api.get("/automation/presets")
    assert res.status_code == 200, res.text
    return res.json()


def cfg_by_name(api: Api, name: str) -> dict:
    return next(x for x in sc(api)["items"] if x["name"] == name)


def preset_by_name(api: Api, name: str) -> dict:
    return next(x for x in preset_list(api)["items"] if x["name"] == name)


# ===========================================================================
# 1. seed v2：9 条配置 / 7 组合默认 / tag_combos / presets 链接
# ===========================================================================
def test_step_configs_seed_v2_defaults_and_preset_links(api: Api, app):
    body = sc(api)
    assert set(body) == {"items", "total", "defaults", "default_prompts", "tag_combos"}
    items = body["items"]
    assert body["total"] == len(items) == 9, "task-140：fresh seed 9 条（7 组合都有默认）"
    assert [x["name"] for x in items] == SEED_NAMES
    assert all(x["id"].startswith("sc_") for x in items)
    assert all("step" not in x for x in items), "task-140：step 概念废弃（只有 tags）"
    for x in items:
        assert set(x) == {
            "id",
            "name",
            "tags",
            "tool",
            "model",
            "prompt",
            "target_language",
            "prompt_profile_id",
            "prompt_overrides",
            "checks",
            "created_at",
            "updated_at",
            "is_default",
        }
        assert isinstance(x["tags"], list) and 1 <= len(x["tags"]) <= 3
        assert x["tags"] == [t for t in ("mark", "ocr", "translate") if t in x["tags"]]  # 规范顺序
        assert "+".join(x["tags"]) in ALL_COMBOS
        assert x["target_language"] is None, "seed 未设 target_language（运行时用顶层/预设）"
        assert x["model"] is None and x["prompt"] == ""
        assert isinstance(x["is_default"], bool)

    # 7 组合各 ≥1 条；defaults 7 key 恒在、各 1 个且 tag 匹配；is_default 与 defaults 一致
    assert list(body["defaults"].keys()) == ALL_COMBOS
    by_id = {x["id"]: x for x in items}
    for sig in ALL_COMBOS:
        same = [x for x in items if "+".join(x["tags"]) == sig]
        assert same, f"{sig} 没有 seed 配置"
        did = body["defaults"][sig]
        assert did in by_id and "+".join(by_id[did]["tags"]) == sig
        assert [x["id"] for x in same if x["is_default"]] == [did]

    # 期望的 seed 内容
    want = {
        "mark+ocr": [("AI 小视觉模型·打标+OCR", "llm")],
        "mark+translate": [("AI 打标+翻译", "llm")],
        "ocr+translate": [("AI 提取+翻译", "llm")],
        "mark+ocr+translate": [("AI 一步到位（打标+OCR+翻译）", "llm")],
        "mark": [("本地框选", "local"), ("AI 仅出框", "llm")],
        "ocr": [("AI 提取原文", "llm")],
        "translate": [("文字翻译", "text_llm"), ("多模态翻译", "vision_llm")],
    }
    for sig, pairs in want.items():
        got = [(x["name"], x["tool"]) for x in items if "+".join(x["tags"]) == sig]
        assert got == pairs, sig
    # 各组合默认：mark→本地框选；mark+ocr→AI 小视觉模型；translate→文字翻译
    assert by_id[body["defaults"]["mark"]]["name"] == "本地框选"
    assert by_id[body["defaults"]["mark+ocr"]]["name"] == "AI 小视觉模型·打标+OCR"
    assert by_id[body["defaults"]["ocr"]]["name"] == "AI 提取原文"
    assert by_id[body["defaults"]["translate"]]["name"] == "文字翻译"
    assert by_id[body["defaults"]["mark+ocr+translate"]]["name"] == "AI 一步到位（打标+OCR+翻译）"

    # tag_combos：7 项；id=签名；tool_options 合法；default_tool 在 options 中
    combos = body["tag_combos"]
    assert [c["id"] for c in combos] == ALL_COMBOS
    assert [c["tags"] for c in combos] == [c["id"].split("+") for c in combos]
    for c in combos:
        assert set(c) == {"id", "label", "tags", "description", "default_tool", "tool_options"}
        assert isinstance(c["label"], str) and c["label"] and c["description"]
        opt_ids = [o["id"] for o in c["tool_options"]]
        assert c["default_tool"] in opt_ids
        for o in c["tool_options"]:
            if o["id"] == "local":
                # task-217：local 项带 available（detector / OCR 引擎是否就绪）
                assert set(o) == {"id", "label", "needs_vision", "available"}
                assert isinstance(o["available"], bool)
            else:
                assert set(o) == {"id", "label", "needs_vision"}
        assert isinstance(c["default_tool"], str)
    assert {c["id"]: [o["id"] for o in c["tool_options"]] for c in combos} == {
        "mark": ["local", "llm"],
        "ocr": ["llm", "local"],
        "translate": ["text_llm", "vision_llm"],
        "mark+ocr": ["llm", "local"],
        "mark+translate": ["llm"],
        "ocr+translate": ["llm"],
        "mark+ocr+translate": ["llm"],
    }
    assert next(c for c in combos if c["id"] == "mark")["default_tool"] == "local"
    assert next(c for c in combos if c["id"] == "translate")["default_tool"] == "text_llm"
    assert next(c for c in combos if c["id"] == "mark+ocr")["default_tool"] == "llm"
    # /automation/options 也带 tag_combos（旧字段保留）
    opt = api.get(f"/automation/options?project_id={new_project(api, name='opt')['id']}").json()
    assert opt["tag_combos"] == combos
    assert [s["id"] for s in opt["stages"]] == ["mark", "extract", "translate"]
    assert "presets" in opt and "models" in opt

    # default_prompts 7 个 key
    assert set(body["default_prompts"]) == {
        "mark",
        "extract",
        "translate_text",
        "translate_vision",
        "mark_translate",
        "extract_translate",
        "mark_ocr_translate",
    }
    assert set(preset_list(api)["default_prompts"]) == set(body["default_prompts"])

    # seed 预设（v3 14 条）steps 已链接 config_id（fresh seed 一次性；有对应 seed 步骤配置的组合才链）
    presets = preset_list(api)
    assert presets["total"] == 14
    by_name = {p["name"]: p for p in presets["items"]}
    p1 = by_name["全量 LLM 两段式：LLM 框选+OCR → LLM 翻译"]
    assert [("+".join(s["tags"]), s["tool"]) for s in p1["steps"]] == [("mark+ocr", "llm"), ("translate", "vision_llm")]
    assert p1["steps"][0]["config_id"] == body["defaults"]["mark+ocr"]
    assert p1["steps"][1]["config_id"] == cfg_by_name(api, "多模态翻译")["id"]
    p2 = by_name["LLM 框选+OCR → 文字翻译"]
    assert p2["steps"][0]["config_id"] == body["defaults"]["mark+ocr"]
    assert p2["steps"][1]["config_id"] == body["defaults"]["translate"]
    p3 = by_name["全 LLM 一步到位"]
    assert [("+".join(s["tags"]), s["tool"]) for s in p3["steps"]] == [("mark+ocr+translate", "llm")]
    assert p3["steps"][0]["config_id"] == body["defaults"]["mark+ocr+translate"]
    p4 = by_name["本地框选 → 多模态翻译（不 OCR）"]
    assert [("+".join(s["tags"]), s["tool"]) for s in p4["steps"]] == [("mark", "local"), ("translate", "vision_llm")]
    assert p4["steps"][0]["config_id"] == body["defaults"]["mark"]
    assert p4["steps"][1]["config_id"] == cfg_by_name(api, "多模态翻译")["id"]
    # 本地 OCR 步没有 seed 步骤配置 → config_id 为 None（不强行链）
    p_def = by_name["本地框选 → 本地识别 → LLM 纠正原文+翻译 → 识别字体 → 导出"]
    assert [s["config_id"] for s in p_def["steps"]] == [body["defaults"]["mark"], None, cfg_by_name(api, "多模态翻译")["id"]]
    assert p_def["is_default"] is True
    for p in presets["items"]:
        seen: set[str] = set()
        for s in p["steps"]:
            assert not (seen & set(s["tags"])), f"{p['name']} 跨步骤 tag 重复"
            seen.update(s["tags"])
            if s["config_id"] is not None:
                cfg = by_id[s["config_id"]]
                assert cfg["tags"] == s["tags"] and cfg["tool"] == s["tool"]

    # 落盘：step_configs.json version 2 / defaults 7 key / items 9 / 无 step 字段
    path = app.state.settings.data_dir / "step_configs.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["version"] == 2
    assert set(doc["defaults"]) == set(ALL_COMBOS) and list(doc["defaults"]) == ALL_COMBOS
    assert [x["id"] for x in doc["items"]] == [x["id"] for x in items]
    assert all("step" not in x and x["tags"] for x in doc["items"])
    assert not (app.state.settings.data_dir / "step_configs.json.tmp").exists()
    # flow_presets.json 是 v3
    pdoc = json.loads((app.state.settings.data_dir / "flow_presets.json").read_text(encoding="utf-8"))
    assert pdoc["version"] == 3 and all("steps" in p and "stages" not in p for p in pdoc["presets"])


# ===========================================================================
# 2. CRUD / 校验 / 默认切换 / 删除回退
# ===========================================================================
def test_step_configs_crud_validation_and_defaults(api: Api):
    base = sc(api)
    before_defaults = base["defaults"]

    # -- create：tags 规范化（传 ocr,mark → mark+ocr）；tool 缺省→combo 默认；无 translate → target 忽略 null
    r = api.post(
        "/automation/step-configs",
        json={
            "name": "  OCR 备用  ",
            "tags": ["ocr", "mark"],
            "model": {"profile_id": "lp_x", "model": "v-m", "reasoning": "off"},
            "prompt": "自定义打标+OCR 指令",
            "target_language": "zh-CN",
        },
    )
    assert r.status_code == 201, r.text
    c = r.json()
    assert set(c) == {
        "id",
        "name",
        "tags",
        "tool",
        "model",
        "prompt",
        "target_language",
        "prompt_profile_id",
        "prompt_overrides",
        "checks",
        "created_at",
        "updated_at",
        "is_default",
    }
    assert c["id"].startswith("sc_") and c["name"] == "OCR 备用"
    assert c["tags"] == ["mark", "ocr"] and c["tool"] == "llm"
    assert c["model"] == {"profile_id": "lp_x", "model": "v-m", "reasoning": "off"}
    assert c["prompt"] == "自定义打标+OCR 指令"
    assert c["target_language"] is None, "不含 translate 的组合 target_language 恒 null"
    assert c["is_default"] is False, "mark+ocr 已有默认 → 新建不抢默认"
    assert sc(api)["defaults"] == before_defaults

    # -- create translate：tool 缺省 text_llm；旧别名 llm → text_llm；target 保留
    r2 = api.post(
        "/automation/step-configs",
        json={"name": "翻译备用", "tags": ["translate"], "tool": "llm", "target_language": "zh-CN"},
    )
    assert r2.status_code == 201, r2.text
    c2 = r2.json()
    assert c2["tags"] == ["translate"] and c2["tool"] == "text_llm" and c2["target_language"] == "zh-CN"
    # target 过长 → 422
    assert api.post("/automation/step-configs", json={"name": "x", "tags": ["translate"], "target_language": "x" * 65}).status_code == 422

    # -- create：mark local / mark+translate 等
    c_mark = api.post("/automation/step-configs", json={"name": "本地框选备用", "tags": ["mark"]}).json()
    assert c_mark["tool"] == "local" and c_mark["tags"] == ["mark"]
    c_markllm = api.post("/automation/step-configs", json={"name": "AI 出框备用", "tags": ["mark"], "tool": "llm"}).json()
    assert c_markllm["tool"] == "llm"
    c_om = api.post("/automation/step-configs", json={"name": "打标翻译备用", "tags": ["translate", "mark"]}).json()
    assert c_om["tags"] == ["mark", "translate"] and c_om["tool"] == "llm"

    # -- 校验 422 STEP_CONFIG_INVALID（消息中文）
    def bad(payload: dict) -> dict:
        rr = api.post("/automation/step-configs", json=payload)
        assert rr.status_code == 422, f"{rr.status_code} {rr.text}"
        b = rr.json()
        assert b["code"] == "STEP_CONFIG_INVALID" and b["message"], b
        return b

    bad({"name": "x"})  # tags 缺失
    bad({"name": "x", "tags": []})
    bad({"name": "x", "tags": ["bogus"]})
    bad({"name": "x", "tags": ["mark", "mark"]})
    bad({"name": "x", "tags": ["mark"], "tool": "text_llm"})
    # task-217：ocr / mark+ocr 的 tool=local（本地 OCR）已合法 → 见 test_automation_local_ocr.py
    bad({"name": "x", "tags": ["ocr"], "tool": "text_llm"})
    bad({"name": "x", "tags": ["mark+ocr"], "tool": "llm"})  # tags 需数组
    bad({"name": "   ", "tags": ["ocr"]})
    bad({"name": "x", "tags": ["ocr"], "model": {"profile_id": "", "model": "m"}})
    bad({"name": "x", "tags": ["ocr"], "model": {"profile_id": "p", "model": ""}})
    # prompt 超长 → Pydantic 字段校验（FastAPI 标准 422 detail；语义校验由 STEP_CONFIG_INVALID 负责）
    assert api.post("/automation/step-configs", json={"name": "x", "tags": ["ocr"], "prompt": "x" * 20001}).status_code == 422
    assert sc(api)["total"] == base["total"] + 5, "校验失败不应新增"

    # -- PUT 部分更新：name / prompt / model / target（translate）
    up = api.put(f"/automation/step-configs/{c2['id']}", json={"prompt": "新翻译提示词"})
    assert up.status_code == 200, up.text
    ub = up.json()
    assert ub["prompt"] == "新翻译提示词" and ub["name"] == "翻译备用" and ub["tool"] == "text_llm"
    assert ub["target_language"] == "zh-CN" and ub["created_at"] == c2["created_at"]
    assert ub["updated_at"] >= c2["updated_at"]
    up2 = api.put(f"/automation/step-configs/{c2['id']}", json={"target_language": None, "model": {"profile_id": "lp_y", "model": "t-m"}}).json()
    assert up2["target_language"] is None and up2["model"] == {"profile_id": "lp_y", "model": "t-m"}
    # 不含 translate 的配置传 target → 强制 null
    up3 = api.put(f"/automation/step-configs/{c['id']}", json={"target_language": "zh-CN"}).json()
    assert up3["target_language"] is None
    # PUT 校验错误：tool 不匹配 / name 空 / tags 空 / model 坏
    for payload in (
        {"tool": "text_llm"},  # task-217：mark+ocr 的 local 已合法；text_llm 仍非法
        {"name": "   "},
        {"tags": []},
        {"tags": ["bogus"]},
        {"model": {"profile_id": "", "model": "x"}},
    ):
        rr = api.put(f"/automation/step-configs/{c['id']}", json=payload)
        assert rr.status_code == 422 and rr.json()["code"] == "STEP_CONFIG_INVALID", (payload, rr.text)
    # 未知 id → 404 STEP_CONFIG_NOT_FOUND
    rr = api.put("/automation/step-configs/sc_nope", json={"name": "x"})
    assert rr.status_code == 404 and rr.json()["code"] == "STEP_CONFIG_NOT_FOUND"
    assert api.delete("/automation/step-configs/sc_nope").json()["code"] == "STEP_CONFIG_NOT_FOUND"
    assert api.post("/automation/step-configs/sc_nope/default").status_code == 404

    # -- set default：只改该组合；返回 7 key defaults
    r = api.post(f"/automation/step-configs/{c['id']}/default")
    assert r.status_code == 200 and set(r.json()) == {"defaults"}
    d = r.json()["defaults"]
    assert set(d) == set(ALL_COMBOS)
    assert d["mark+ocr"] == c["id"] and d["translate"] == before_defaults["translate"], "只改该组合默认"
    assert d["mark"] == before_defaults["mark"] and d["ocr"] == before_defaults["ocr"]
    assert cfg_by_name(api, "AI 小视觉模型·打标+OCR")["is_default"] is False
    assert next(x for x in sc(api)["items"] if x["id"] == c["id"])["is_default"] is True

    # -- delete 非默认 → 默认不变
    d1 = api.delete(f"/automation/step-configs/{c_markllm['id']}")
    assert d1.status_code == 200
    assert d1.json()["deleted"] is True and d1.json()["defaults"]["mark"] == before_defaults["mark"]

    # -- delete 默认（mark → 本地框选 默认）→ 回退到该组合剩余第一条
    d2 = api.delete(f"/automation/step-configs/{before_defaults['mark']}")
    assert d2.status_code == 200
    after = sc(api)
    remaining_mark = [x["id"] for x in after["items"] if "+".join(x["tags"]) == "mark"]
    assert after["defaults"]["mark"] == remaining_mark[0] and after["defaults"]["mark"] != before_defaults["mark"]
    assert after["total"] == base["total"] + 3, "base 9 + 5 新建 − 删 c_markllm − 删 seed 本地框选 = 12"

    # -- 删光一个组合 → 该组合默认 null；再新建 → 自动成为默认
    for x in list(sc(api)["items"]):
        if "+".join(x["tags"]) == "ocr":
            assert api.delete(f"/automation/step-configs/{x['id']}").status_code == 200
    assert sc(api)["defaults"]["ocr"] is None
    new_ocr = api.post("/automation/step-configs", json={"name": "新 OCR 默认", "tags": ["ocr"], "tool": "llm"}).json()
    assert new_ocr["is_default"] is True and sc(api)["defaults"]["ocr"] == new_ocr["id"]


def test_step_configs_tags_change_and_default_handling(api: Api):
    body = sc(api)
    defaults = body["defaults"]
    items = {x["name"]: x for x in body["items"]}
    default_mark_ocr = items["AI 小视觉模型·打标+OCR"]

    # 1) 改 tags（去掉 ocr）→ 旧组合默认回退同组合下一条或 null；新组合原本有默认 → 不自动成默认
    up = api.put(f"/automation/step-configs/{default_mark_ocr['id']}", json={"tags": ["mark"]})
    assert up.status_code == 200, up.text
    ub = up.json()
    assert ub["tags"] == ["mark"]
    assert ub["tool"] == "llm", "旧 tool llm 对新 tags mark 仍合法 → 保留"
    d = sc(api)["defaults"]
    assert d["mark+ocr"] is None or next(x for x in sc(api)["items"] if x["id"] == d["mark+ocr"])["id"] != default_mark_ocr["id"]
    # mark+ocr 已无其他配置 → 默认 null；mark 组合默认仍 本地框选
    assert d["mark+ocr"] is None
    assert d["mark"] == defaults["mark"], "新组合（mark）原本有默认 → 不抢默认"
    assert next(x for x in sc(api)["items"] if x["id"] == ub["id"])["is_default"] is False

    # 2) 新组合原本无默认（刚刚 mark+ocr 变 null）→ 把某个配置改成 mark+ocr → 自动成为默认
    extra = api.post("/automation/step-configs", json={"name": "临时", "tags": ["ocr"], "tool": "llm"}).json()
    up2 = api.put(f"/automation/step-configs/{extra['id']}", json={"tags": ["mark", "ocr"]})
    assert up2.status_code == 200, up2.text
    assert up2.json()["tool"] == "llm"
    assert sc(api)["defaults"]["mark+ocr"] == extra["id"], "新组合原本无默认 → 自动成为默认"
    assert sc(api)["defaults"]["ocr"] != extra["id"], "旧组合 ocr 默认不受影响（ocr 仍有 seed 默认）"

    # 3) 只改 tags 且旧 tool 不合法 → 自动取新组合默认 tool
    local = items["本地框选"]
    up3 = api.put(f"/automation/step-configs/{local['id']}", json={"tags": ["mark", "translate"]})
    assert up3.status_code == 200, up3.text
    ub3 = up3.json()
    assert ub3["tags"] == ["mark", "translate"] and ub3["tool"] == "llm", "local 对新组合不合法 → 取默认 llm"
    assert ub3["target_language"] is None
    # mark 组合旧默认（本地框选）已改走 → 默认回退到剩余（AI 仅出框？已被改走 mark→mark+ocr）→ 可能 null
    d3 = sc(api)["defaults"]
    assert d3["mark+translate"] != local["id"], "新组合原本有默认 → 不自动成为默认"
    remaining_mark = [x["id"] for x in sc(api)["items"] if "+".join(x["tags"]) == "mark"]
    assert d3["mark"] == (remaining_mark[0] if remaining_mark else None)

    # 4) 改 tags 时同时给 tool / target：以显式值为准并校验；无 translate → target null
    c = api.post("/automation/step-configs", json={"name": "组合测试", "tags": ["mark", "ocr"], "tool": "llm"}).json()
    up4 = api.put(
        f"/automation/step-configs/{c['id']}",
        json={"tags": ["translate"], "tool": "vision_llm", "target_language": "zh-CN"},
    )
    assert up4.status_code == 200, up4.text
    assert up4.json()["tags"] == ["translate"] and up4.json()["tool"] == "vision_llm" and up4.json()["target_language"] == "zh-CN"
    # translate → mark+ocr：target 强制 null
    up5 = api.put(f"/automation/step-configs/{c['id']}", json={"tags": ["mark", "ocr"], "tool": "llm"}).json()
    assert up5["target_language"] is None
    # 不合法 tool 组合 → 422
    rr = api.put(f"/automation/step-configs/{c['id']}", json={"tags": ["ocr"], "tool": "text_llm"})
    assert rr.status_code == 422 and rr.json()["code"] == "STEP_CONFIG_INVALID"
    assert next(x for x in sc(api)["items"] if x["id"] == c["id"])["tags"] == ["mark", "ocr"], "校验失败不改库"


# ===========================================================================
# 3. 持久化 / 坏文件回退 / v2 空表不 re-seed
# ===========================================================================
def test_step_configs_persist_and_corrupt(tmp_path: Path):
    ws = tmp_path / "cfg-ws"
    app1 = create_app(data_dir=ws)
    api1 = Api(app1)
    try:
        body = sc(api1)
        c = api1.post("/automation/step-configs", json={"name": "持久步骤", "tags": ["mark", "translate"], "prompt": "持久提示词"}).json()
        api1.post(f"/automation/step-configs/{c['id']}/default")
        api1.put(f"/automation/step-configs/{body['defaults']['translate']}", json={"prompt": "改过的文字翻译"})
        saved = sc(api1)
    finally:
        close_app(app1)

    assert (ws / "step_configs.json").is_file() and not (ws / "step_configs.json.tmp").exists()
    doc = json.loads((ws / "step_configs.json").read_text(encoding="utf-8"))
    assert doc["version"] == 2 and set(doc["defaults"]) == set(ALL_COMBOS)

    app2 = create_app(data_dir=ws)
    api2 = Api(app2)
    try:
        again = sc(api2)
        assert again["total"] == saved["total"] == 10
        assert [x["id"] for x in again["items"]] == [x["id"] for x in saved["items"]]
        assert again["defaults"] == saved["defaults"]
        assert again["defaults"]["mark+translate"] == c["id"]
        got = next(x for x in again["items"] if x["id"] == c["id"])
        assert got["is_default"] is True and got["prompt"] == "持久提示词"
        tcfg = next(x for x in again["items"] if x["id"] == again["defaults"]["translate"])
        assert tcfg["prompt"] == "改过的文字翻译"
        assert again["tag_combos"] == saved["tag_combos"]
        # 改动仍生效于关联预设的解析（seed → 文字翻译 config：prompt 现值）
        p2 = preset_by_name(api2, "LLM 框选+OCR → 文字翻译")
        assert p2["steps"][1]["config_id"] == tcfg["id"] and p2["steps"][1]["prompt"] == "改过的文字翻译"
    finally:
        close_app(app2)

    # 坏 JSON → .corrupt 备份 + seed 9 恢复
    ws_bad = tmp_path / "cfg-bad"
    ws_bad.mkdir()
    bad_text = "{ nope"
    (ws_bad / "step_configs.json").write_text(bad_text, encoding="utf-8")
    app3 = create_app(data_dir=ws_bad)
    api3 = Api(app3)
    try:
        b3 = sc(api3)
        assert b3["total"] == 9 and all(b3["defaults"][s] for s in ALL_COMBOS)
        assert (ws_bad / "step_configs.json.corrupt").read_text(encoding="utf-8") == bad_text
        assert json.loads((ws_bad / "step_configs.json").read_text(encoding="utf-8"))["version"] == 2
    finally:
        close_app(app3)

    # v2 结构非法（item 缺 tags / tags 非法）→ 回退 seed 9
    ws_bad2 = tmp_path / "cfg-bad2"
    ws_bad2.mkdir()
    (ws_bad2 / "step_configs.json").write_text(
        json.dumps({"version": 2, "items": [{"id": "sc_x", "name": "x", "tags": ["bogus"], "tool": "llm"}], "defaults": {}}),
        encoding="utf-8",
    )
    app4 = create_app(data_dir=ws_bad2)
    try:
        b4 = sc(Api(app4))
        assert b4["total"] == 9 and all(b4["defaults"][s] for s in ALL_COMBOS)
        assert (ws_bad2 / "step_configs.json.corrupt").is_file()
    finally:
        close_app(app4)

    # v2 空表（用户删光）→ 重启后仍是空表，**不 re-seed**；defaults 7 key 全 null
    ws_empty = tmp_path / "cfg-empty"
    app5 = create_app(data_dir=ws_empty)
    api5 = Api(app5)
    try:
        for x in list(sc(api5)["items"]):
            assert api5.delete(f"/automation/step-configs/{x['id']}").status_code == 200
        assert sc(api5)["total"] == 0
    finally:
        close_app(app5)
    app6 = create_app(data_dir=ws_empty)
    try:
        b6 = sc(Api(app6))
        assert b6["total"] == 0 and b6["defaults"] == {s: None for s in ALL_COMBOS}
    finally:
        close_app(app6)


# ===========================================================================
# 4. 预设 steps：config_id 即时解析 / 缺失回退 snapshot / 删除回退 / 重复 tag
# ===========================================================================
def test_preset_steps_config_resolution_and_fallback(api: Api):
    body = sc(api)
    defaults = body["defaults"]
    translate_cfg = next(x for x in body["items"] if x["id"] == defaults["translate"])
    mark_ocr_cfg = next(x for x in body["items"] if x["id"] == defaults["mark+ocr"])

    # 建一个引用两个 config 的预设（只给 config_id，snapshot 来自 config 现值）
    made = api.post(
        "/automation/presets",
        json={
            "name": "引用配置的预设",
            "steps": [
                {"config_id": mark_ocr_cfg["id"]},
                {"config_id": translate_cfg["id"], "prompt": "inline 应被忽略"},
            ],
        },
    )
    assert made.status_code == 201, made.text
    p = made.json()
    assert p["steps"][0] == {
        "config_id": mark_ocr_cfg["id"],
        "tags": ["mark", "ocr"],
        "tool": "llm",
        "model": None,
        "prompt": "",
        "target_language": None,
        "prompt_profile_id": None,
        "prompt_overrides": {"base": "", "task": ""},
        "checks": None,
    }
    assert p["steps"][1]["config_id"] == translate_cfg["id"]
    assert p["steps"][1]["prompt"] == "" and p["steps"][1]["tool"] == "text_llm"
    # config target 为 null → 步骤 target null（继承顶层）；预设保存后不自动写死顶层 target
    assert p["steps"][1]["target_language"] is None

    # 改 config 现值 → GET presets 立即反映（config_id 不变）；改 config target → 反映到 step target
    api.put(f"/automation/step-configs/{mark_ocr_cfg['id']}", json={"prompt": "改后的打标OCR提示词"})
    api.put(f"/automation/step-configs/{translate_cfg['id']}", json={"prompt": "改后的翻译提示词", "target_language": "zh-CN"})
    got = preset_by_name(api, "引用配置的预设")
    assert got["steps"][0]["prompt"] == "改后的打标OCR提示词"
    assert got["steps"][1]["prompt"] == "改后的翻译提示词"
    assert got["steps"][1]["target_language"] == "zh-CN"
    # seed 预设也实时解析：seed2 的 translate step prompt 同 config 现值
    seed2 = preset_by_name(api, "LLM 框选+OCR → 文字翻译")
    assert seed2["steps"][1]["prompt"] == "改后的翻译提示词"
    assert seed2["steps"][1]["target_language"] == "zh-CN"

    # 删除被引用 config → GET 回退到保存时的 snapshot（原标题/prompt/target），config_id 保留
    api.delete(f"/automation/step-configs/{mark_ocr_cfg['id']}")
    # 重新读「引用配置的预设」：mark+ocr 步回退到创建时 snapshot（"" / ""）
    got2 = preset_by_name(api, "引用配置的预设")
    assert got2["steps"][0]["config_id"] == mark_ocr_cfg["id"]
    assert got2["steps"][0]["tags"] == ["mark", "ocr"] and got2["steps"][0]["tool"] == "llm"
    assert got2["steps"][0]["prompt"] == ""
    # translate config 仍在 → 现值；再删 → 回退 snapshot（创建时的 "" prompt / null target）
    api.delete(f"/automation/step-configs/{translate_cfg['id']}")
    got3 = preset_by_name(api, "引用配置的预设")
    assert got3["steps"][1]["config_id"] == translate_cfg["id"]
    assert got3["steps"][1]["tags"] == ["translate"] and got3["steps"][1]["tool"] == "text_llm"
    assert got3["steps"][1]["prompt"] == "" and got3["steps"][1]["target_language"] is None
    # seed 预设的对应步骤同样回退 snapshot（创建/迁移时快照：空 prompt）
    seed2b = preset_by_name(api, "LLM 框选+OCR → 文字翻译")
    assert seed2b["steps"][1]["config_id"] == translate_cfg["id"]
    assert seed2b["steps"][1]["prompt"] == "" and seed2b["steps"][1]["tool"] == "text_llm"

    # 用已删除 config 的 config_id 保存预设：回退 inline（无 inline tags → 422 PRESET_INVALID）
    rr = api.post("/automation/presets", json={"name": "坏引用", "steps": [{"config_id": "sc_nope"}]})
    assert rr.status_code == 422 and rr.json()["code"] == "PRESET_INVALID"
    # 带 inline → 以 inline 兜底保存（config_id 保留）
    rr2 = api.post(
        "/automation/presets",
        json={
            "name": "坏引用兜底",
            "steps": [{"config_id": "sc_nope", "tags": ["mark", "translate"], "tool": "llm", "prompt": "兜底"}],
        },
    )
    assert rr2.status_code == 201, rr2.text
    fb = rr2.json()["steps"][0]
    assert fb["config_id"] == "sc_nope" and fb["tags"] == ["mark", "translate"] and fb["prompt"] == "兜底"

    # 只给 config_id + 额外 inline 的 preset（config 命中）：inline 被忽略（快照取 config 现值）
    rr3 = api.post(
        "/automation/presets",
        json={"name": "inline 覆盖测试", "steps": [{"config_id": defaults["ocr"], "prompt": "旧 inline", "tool": "local"}]},
    )
    assert rr3.status_code == 201, rr3.text
    s3 = rr3.json()["steps"][0]
    assert s3["tags"] == ["ocr"] and s3["tool"] == "llm" and s3["prompt"] == "", "命中 config → 以 config 现值覆盖 inline"

    # 改某 config tags 导致引用它的预设出现跨步骤 tag 重复：
    #   预设 steps = [该 config（原 mark+ocr）, translate]；把 config 改成 tags ["translate"] → 重复 translate
    scfg = api.post("/automation/step-configs", json={"name": "可改标签", "tags": ["mark", "ocr"], "tool": "llm"}).json()
    dup_p = api.post(
        "/automation/presets",
        json={"name": "重复风险", "steps": [{"config_id": scfg["id"]}, {"tags": ["translate"], "tool": "text_llm"}]},
    ).json()
    api.put(f"/automation/step-configs/{scfg['id']}", json={"tags": ["translate"], "tool": "text_llm"})
    got4 = preset_by_name(api, "重复风险")
    assert [s["tags"] for s in got4["steps"]] == [["translate"], ["translate"]], "GET 如实解析（已重复）"
    # 保存/更新时校验 → 422 AUTOMATION_DUPLICATE_TAG
    rr4 = api.put(f"/automation/presets/{dup_p['id']}", json={"steps": got4["steps"]})
    assert rr4.status_code == 422 and rr4.json()["code"] == "AUTOMATION_DUPLICATE_TAG"


# ===========================================================================
# 5. v1 → v2 迁移（.demo 形态：6 条 v1 seed + 2 条 v1 seed 预设 + 1 条自定义旧预设）
# ===========================================================================
V1_STEP_CONFIGS = {
    "version": 1,
    "defaults": {
        "mark": "sc_01MAGGS39KFGQC3VX8D8SV8F0W",
        "extract": "sc_01MAGGS39KFGQC3VX8D8SV8F0Y",
        "translate": "sc_01MAGGS39KFGQC3VX8D8SV8F10",
    },
    "items": [
        {"id": "sc_01MAGGS39KFGQC3VX8D8SV8F0W", "name": "视觉 LLM 打标", "step": "mark", "tool": "llm", "model": None, "prompt": "旧 mark 自定义", "target_language": None, "created_at": 1000, "updated_at": 1001},
        {"id": "sc_01MAGGS39KFGQC3VX8D8SV8F0X", "name": "本地框选", "step": "mark", "tool": "local", "model": None, "prompt": "", "target_language": None, "created_at": 1010, "updated_at": 1010},
        {"id": "sc_01MAGGS39KFGQC3VX8D8SV8F0Y", "name": "视觉 LLM 提取", "step": "extract", "tool": "llm", "model": None, "prompt": "", "target_language": None, "created_at": 1020, "updated_at": 1020},
        {"id": "sc_01MAGGS39KFGQC3VX8D8SV8F0Z", "name": "关闭提取", "step": "extract", "tool": "off", "model": None, "prompt": "", "target_language": None, "created_at": 1030, "updated_at": 1030},
        {"id": "sc_01MAGGS39KFGQC3VX8D8SV8F10", "name": "文字翻译", "step": "translate", "tool": "text_llm", "model": None, "prompt": "", "target_language": None, "created_at": 1040, "updated_at": 1040},
        {"id": "sc_01MAGGS39KFGQC3VX8D8SV8F11", "name": "图片翻译", "step": "translate", "tool": "vision_llm", "model": None, "prompt": "", "target_language": None, "created_at": 1050, "updated_at": 1050},
    ],
}

V1_PRESETS = {
    "version": 1,
    "default_id": "fp_01MAGCYF0NW4QM87F3YMTYHVYJ",
    "presets": [
        {
            "id": "fp_01MAGCYF0NW4QM87F3YMTYHVYJ",
            "name": "全流程（视觉 LLM 打标 + 提取 → 文字翻译）",
            "description": "旧 seed①",
            "stages": {
                "mark": {"tool": "llm", "config_id": "sc_01MAGGS39KFGQC3VX8D8SV8F0W", "model": None, "prompt": "旧 mark 自定义", "target_language": None},
                "extract": {"tool": "llm", "config_id": "sc_01MAGGS39KFGQC3VX8D8SV8F0Y", "model": None, "prompt": "", "target_language": None},
                "translate": {"tool": "text_llm", "config_id": "sc_01MAGGS39KFGQC3VX8D8SV8F10", "model": None, "prompt": "", "target_language": "zh-CN"},
            },
            "options": {"overwrite": "fill", "concurrency": 1},
            "created_at": 2000,
            "updated_at": 2001,
        },
        {
            "id": "fp_01MAGCYF0NW4QM87F3YMTYHVYK",
            "name": "本地打标 + 图片翻译（跳过提取文本）",
            "description": "旧 seed②",
            "stages": {
                "mark": {"tool": "local", "config_id": "sc_01MAGGS39KFGQC3VX8D8SV8F0X", "model": None, "prompt": "", "target_language": None},
                "extract": {"tool": "off", "config_id": "sc_01MAGGS39KFGQC3VX8D8SV8F0Z", "model": None, "prompt": "", "target_language": None},
                "translate": {"tool": "vision_llm", "config_id": "sc_01MAGGS39KFGQC3VX8D8SV8F11", "model": None, "prompt": "", "target_language": None},
            },
            "options": {"overwrite": "fill", "concurrency": 1},
            "created_at": 2010,
            "updated_at": 2011,
        },
        {
            "id": "fp_01MAGCUSTOM000000000000000AA",
            "name": "我的旧自定义预设",
            "description": "旧自定义",
            "stages": {
                "mark": {"tool": "llm", "model": {"profile_id": "lp_x", "model": "v-m"}, "prompt": "自定义打标指令", "target_language": None},
                "extract": {"tool": "off"},
                "translate": {"tool": "vision_llm", "model": {"profile_id": "lp_x", "model": "v-m"}, "prompt": "自定义翻译指令", "target_language": "zh-CN"},
            },
            "options": {"overwrite": "overwrite", "concurrency": 3},
            "created_at": 3000,
            "updated_at": 3001,
        },
    ],
}


def test_v1_step_configs_and_presets_migration(tmp_path: Path):
    ws = tmp_path / "v1-ws"
    ws.mkdir()
    (ws / "step_configs.json").write_text(json.dumps(V1_STEP_CONFIGS, ensure_ascii=False), encoding="utf-8")
    (ws / "flow_presets.json").write_text(json.dumps(V1_PRESETS, ensure_ascii=False), encoding="utf-8")

    app = create_app(data_dir=ws)
    api = Api(app)
    try:
        body = sc(api)
        items = body["items"]
        # .demo 形态：6 v1 - 1 off + 3 补缺组合 = 8 条；7 组合全有默认
        assert body["total"] == 8, [x["name"] for x in items]
        assert all("step" not in x and x["tags"] for x in items)
        names = [x["name"] for x in items]
        assert "关闭提取" not in names and "视觉 LLM 打标" in names and "视觉 LLM 提取" in names
        # 转换映射
        by_name = {x["name"]: x for x in items}
        assert by_name["视觉 LLM 打标"]["tags"] == ["mark", "ocr"] and by_name["视觉 LLM 打标"]["tool"] == "llm"
        assert by_name["视觉 LLM 打标"]["prompt"] == "旧 mark 自定义" and by_name["视觉 LLM 打标"]["id"] == "sc_01MAGGS39KFGQC3VX8D8SV8F0W"
        assert by_name["视觉 LLM 打标"]["created_at"] == 1000 and by_name["视觉 LLM 打标"]["updated_at"] == 1001
        assert by_name["本地框选"]["tags"] == ["mark"] and by_name["本地框选"]["tool"] == "local"
        assert by_name["视觉 LLM 提取"]["tags"] == ["ocr"] and by_name["视觉 LLM 提取"]["tool"] == "llm"
        assert by_name["文字翻译"]["tags"] == ["translate"] and by_name["文字翻译"]["tool"] == "text_llm"
        assert by_name["图片翻译"]["tags"] == ["translate"] and by_name["图片翻译"]["tool"] == "vision_llm"
        # 补缺：mark+translate / ocr+translate / mark+ocr+translate 各 1 条新 seed
        for sig, nm in (
            ("mark+translate", "AI 打标+翻译"),
            ("ocr+translate", "AI 提取+翻译"),
            ("mark+ocr+translate", "AI 一步到位（打标+OCR+翻译）"),
        ):
            got = [x for x in items if "+".join(x["tags"]) == sig]
            assert len(got) == 1 and got[0]["name"] == nm and got[0]["tool"] == "llm", sig
        # defaults：旧默认映射；mark 默认→本地框选；7 key 全非空且合法
        d = body["defaults"]
        assert set(d) == set(ALL_COMBOS) and all(d[s] for s in ALL_COMBOS)
        assert d["mark+ocr"] == "sc_01MAGGS39KFGQC3VX8D8SV8F0W", "旧 mark 默认（视觉 LLM 打标）→ mark+ocr"
        assert d["ocr"] == "sc_01MAGGS39KFGQC3VX8D8SV8F0Y"
        assert d["translate"] == "sc_01MAGGS39KFGQC3VX8D8SV8F10"
        assert d["mark"] == "sc_01MAGGS39KFGQC3VX8D8SV8F0X", "mark 组合默认 → 本地框选"
        assert d["mark+translate"] == by_name["AI 打标+翻译"]["id"]
        assert d["ocr+translate"] == by_name["AI 提取+翻译"]["id"]
        assert d["mark+ocr+translate"] == by_name["AI 一步到位（打标+OCR+翻译）"]["id"]
        assert all(x["is_default"] for x in items if x["id"] in set(d.values()))

        # 预设：3 v1 → 2 旧 seed 链式改名 + 自定义保留 + 补 12 条新 v3 seed = 15 条
        presets = preset_list(api)
        assert presets["total"] == 15, [p["name"] for p in presets["items"]]
        assert presets["default_id"] == "fp_local_ocr_vision", "task-43：旧内置默认 → 本地框选+OCR → 多模态修正+翻译"
        byp = {p["name"]: p for p in presets["items"]}
        old1 = next(p for p in presets["items"] if p["id"] == "fp_01MAGCYF0NW4QM87F3YMTYHVYJ")
        assert old1["name"] == "LLM 框选+OCR → 文字翻译"
        assert old1["description"] == "旧 seed①"
        assert [(s["tags"], s["tool"], s["config_id"]) for s in old1["steps"]] == [
            (["mark", "ocr"], "llm", "sc_01MAGGS39KFGQC3VX8D8SV8F0W"),
            (["translate"], "text_llm", "sc_01MAGGS39KFGQC3VX8D8SV8F10"),
        ]
        assert old1["created_at"] == 2000 and old1["updated_at"] == 2001
        assert old1["steps"][0]["prompt"] == "旧 mark 自定义"
        assert old1["steps"][1]["target_language"] == "zh-CN"
        assert old1["is_default"] is False, "旧默认预设保留内容/时间戳，但不再默认"
        # v1→v3：旧 seed 的 checks 由 tool 推断（mark+ocr→None；text_llm→off）
        assert old1["steps"][0]["checks"] is None
        assert old1["steps"][1]["checks"] == {"source": "off", "boxes": "off", "order": "off"}
        # 新默认：fp_local_ocr_vision（5 步一键汉化；LLM 只纠正原文+翻译，默认不纠正框/不重排）
        new_default = next(p for p in presets["items"] if p["id"] == "fp_local_ocr_vision")
        assert new_default["name"] == "本地框选 → 本地识别 → LLM 纠正原文+翻译 → 识别字体 → 导出"
        assert new_default["is_default"] is True
        assert [(s["tags"], s["tool"]) for s in new_default["steps"]] == [
            (["mark"], "local"),
            (["ocr"], "local"),
            (["translate"], "vision_llm"),
        ]
        assert new_default["steps"][2]["checks"] == {
            "source": "on",
            "boxes": "off",
            "order": "off",
        }
        assert new_default["tags"] == ["recommended"]
        assert new_default["ui"] == {
            "default_hint": True,
            "local_tail_steps": ["font", "export"],
        }
        old2 = next(p for p in presets["items"] if p["id"] == "fp_01MAGCYF0NW4QM87F3YMTYHVYK")
        assert old2["name"] == "本地框选 → 多模态翻译（不 OCR）"
        assert [(s["tags"], s["tool"], s["config_id"]) for s in old2["steps"]] == [
            (["mark"], "local", "sc_01MAGGS39KFGQC3VX8D8SV8F0X"),
            (["translate"], "vision_llm", "sc_01MAGGS39KFGQC3VX8D8SV8F11"),
        ]
        assert old2["created_at"] == 2010 and old2["updated_at"] == 2011
        assert old2["steps"][1]["checks"] == {"source": "auto", "boxes": "auto", "order": "on"}
        # 新 seed：全量 LLM 两段式（mark+ocr 默认 + 多模态翻译）+ 一步到位
        new_seed = byp["全量 LLM 两段式：LLM 框选+OCR → LLM 翻译"]
        assert [("+".join(s["tags"]), s["tool"]) for s in new_seed["steps"]] == [("mark+ocr", "llm"), ("translate", "vision_llm")]
        assert new_seed["steps"][0]["config_id"] == "sc_01MAGGS39KFGQC3VX8D8SV8F0W"
        assert new_seed["steps"][1]["config_id"] == "sc_01MAGGS39KFGQC3VX8D8SV8F11"
        new_one = byp["全 LLM 一步到位"]
        assert [("+".join(s["tags"]), s["tool"]) for s in new_one["steps"]] == [("mark+ocr+translate", "llm")]
        assert new_one["steps"][0]["config_id"] == d["mark+ocr+translate"]

        # 自定义旧预设：stages → steps（mark llm→[mark,ocr]、extract off 丢弃、translate vision_llm）
        custom = byp["我的旧自定义预设"]
        assert custom["id"] == "fp_01MAGCUSTOM000000000000000AA"
        assert custom["description"] == "旧自定义" and custom["created_at"] == 3000 and custom["updated_at"] == 3001
        assert custom["options"] == {"overwrite": "overwrite", "concurrency": 3, "auto_skip_redundant": True}
        assert [("+".join(s["tags"]), s["tool"]) for s in custom["steps"]] == [("mark+ocr", "llm"), ("translate", "vision_llm")]
        assert custom["steps"][0]["model"] == {"profile_id": "lp_x", "model": "v-m"}
        assert custom["steps"][0]["prompt"] == "自定义打标指令"
        assert custom["steps"][1]["prompt"] == "自定义翻译指令" and custom["steps"][1]["target_language"] == "zh-CN"
        assert custom["steps"][1]["checks"] == {"source": "auto", "boxes": "auto", "order": "on"}
        # 派生 stages（旧 bar 兼容）
        assert custom["stages"]["mark"]["tool"] == "llm" and custom["stages"]["extract"]["tool"] == "llm"
        assert custom["stages"]["translate"]["tool"] == "vision_llm" and custom["stages"]["translate"]["target_language"] == "zh-CN"
        # 落盘 v3：无 stages 字段，version 3
        sdoc = json.loads((ws / "step_configs.json").read_text(encoding="utf-8"))
        assert sdoc["version"] == 2
        assert len(sdoc["items"]) == 8 and all("step" not in x for x in sdoc["items"])
        pdoc = json.loads((ws / "flow_presets.json").read_text(encoding="utf-8"))
        assert pdoc["version"] == 3 and pdoc["default_id"] == "fp_local_ocr_vision"
        assert "default_flow_local_ocr_vision_v1" in pdoc["migrations"]
        assert "default_flow_local_5step_v2" in pdoc["migrations"]
        assert len(pdoc["presets"]) == 15 and all("steps" in p and "stages" not in p for p in pdoc["presets"])
        assert not (ws / "flow_presets.json.tmp").exists() and not (ws / "step_configs.json.tmp").exists()
    finally:
        close_app(app)

    # 重启幂等：再次加载不再迁移/加 seed；id/顺序/时间戳不变
    app2 = create_app(data_dir=ws)
    api2 = Api(app2)
    try:
        b2 = sc(api2)
        assert b2["total"] == 8 and [x["id"] for x in b2["items"]][:5] == [
            x["id"] for x in V1_STEP_CONFIGS["items"] if x["id"] != "sc_01MAGGS39KFGQC3VX8D8SV8F0Z"
        ]
        assert b2["defaults"] == d
        p2 = preset_list(api2)
        assert p2["total"] == 15 and p2["default_id"] == presets["default_id"]
        assert [x["id"] for x in p2["items"]] == [x["id"] for x in presets["items"]]
    finally:
        close_app(app2)


def test_v2_no_reseed_and_seed_link_not_rerun(tmp_path: Path):
    ws = tmp_path / "noseed-ws"
    app1 = create_app(data_dir=ws)
    api1 = Api(app1)
    try:
        # 删一条 seed 预设 & 改另一条的 config_id 为 null（模拟用户自定义）→ 重启后不应补 seed、不重新链 config_id
        ps = preset_list(api1)["items"]
        api1.delete(f"/automation/presets/{ps[3]['id']}")
        step_cfg = sc(api1)["items"][0]
        changed = api1.put(
            f"/automation/presets/{ps[0]['id']}",
            json={"steps": [{"tags": ["mark", "ocr"], "tool": "llm"}, {"tags": ["translate"], "tool": "vision_llm"}]},
        ).json()
        assert changed["steps"][0]["config_id"] is None
    finally:
        close_app(app1)

    app2 = create_app(data_dir=ws)
    api2 = Api(app2)
    try:
        pl = preset_list(api2)
        assert pl["total"] == 13, "v3 不 re-seed（用户删除的 seed 不复活）"
        assert not any(p["name"] == "LLM 仅框选 → 本地 OCR → 多模态翻译+检查/重排" for p in pl["items"])
        got = next(p for p in pl["items"] if p["id"] == ps[0]["id"])
        assert got["steps"][0]["config_id"] is None, "seed link 只做一次（不覆盖用户改过的 steps）"
        assert sc(api2)["total"] == 9
    finally:
        close_app(app2)
