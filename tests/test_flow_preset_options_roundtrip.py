"""round31：P0 流程预设数据保留回归（options.glossary / 未知 options、ui / 步骤配置 v3）。

验收：
* 含 glossary、未知 options 字段、未知 ui 字段的预设，POST → GET → PUT（前端 load→save 形态）
  逐字段不变，且落盘文件不丢；
* 步骤配置的 prompt_profile_id / prompt_overrides / checks 在旧 UI 形态的部分更新后保留，
  并被引用它的预设解析进步骤（供流程节点摘要展示）。
"""

from __future__ import annotations

import json
from pathlib import Path

from test_automation import Api, api, app, llm, make_app  # noqa: F401  (pytest fixtures)

P = "/automation"


def test_preset_options_glossary_and_unknown_fields_roundtrip(api: Api, app):
    glossary = {
        "mode": "apply",
        "review_mode": "auto",
        "include_pending_candidates": False,
        "max_entries": 120,
    }
    options = {
        "overwrite": "fill",
        "concurrency": 2,
        "auto_skip_redundant": False,
        "glossary": glossary,
        "future_option": {"nested_value": {"keep_me": [1, "a"]}},
        "another_future": "keep",
    }
    ui = {
        "llm_full": True,
        "tools": True,
        "future_banner": {"tone": "info", "retries": [1, 2]},
    }
    res = api.post(
        f"{P}/presets",
        json={
            "name": "往返预设",
            "steps": [
                {
                    "tags": ["translate"],
                    "tool": "vision_llm",
                    "prompt": "",
                    "target_language": "zh-CN",
                }
            ],
            "options": options,
            "ui": ui,
        },
    )
    assert res.status_code == 201, res.text
    created = res.json()
    assert created["options"] == options
    assert created["ui"] == ui

    # 从 GET 读回（后端实际持久化 + 回显），再原样 PUT（模拟前端 load→save）
    listed = api.get(f"{P}/presets").json()["items"]
    loaded = next(p for p in listed if p["id"] == created["id"])
    assert loaded["options"] == options
    assert loaded["ui"] == ui

    put = api.put(
        f"{P}/presets/{created['id']}",
        json={
            "name": "往返预设（改名）",
            "description": "",
            "steps": loaded["steps"],
            "options": loaded["options"],
            "ui": loaded["ui"],
        },
    )
    assert put.status_code == 200, put.text
    saved = put.json()
    assert saved["options"] == options
    assert saved["ui"] == ui

    # 落盘文件里也逐字段保留（重载后仍然不丢）
    store_path: Path = app.state.flow_presets.path
    on_disk = json.loads(store_path.read_text(encoding="utf-8"))
    disk_item = next(p for p in on_disk["presets"] if p["id"] == created["id"])
    assert disk_item["options"] == options
    assert disk_item["ui"] == ui


def test_step_config_v3_fields_survive_partial_update_and_resolve_into_preset(api: Api):
    overrides = {"base": "BASE_OVERRIDE", "task": "TASK_OVERRIDE"}
    checks = {"source": "on", "boxes": "off", "order": "auto"}
    res = api.post(
        f"{P}/step-configs",
        json={
            "name": "V3 翻译配置",
            "tags": ["translate"],
            "tool": "vision_llm",
            "model": None,
            "prompt": "",
            "target_language": "zh-CN",
            "prompt_profile_id": "pp_custom",
            "prompt_overrides": overrides,
            "checks": checks,
        },
    )
    assert res.status_code == 201, res.text
    cfg = res.json()
    assert cfg["prompt_profile_id"] == "pp_custom"
    assert cfg["prompt_overrides"] == overrides
    assert cfg["checks"] == checks

    # 旧 UI 形态的步骤配置保存：只发旧字段（不发送 v3）→ 部分更新必须保留已有 v3 字段
    upd = api.put(
        f"{P}/step-configs/{cfg['id']}",
        json={
            "name": "V3 翻译配置（改名）",
            "tags": ["translate"],
            "tool": "vision_llm",
            "prompt": "自定义翻译提示词",
            "target_language": "zh-CN",
        },
    )
    assert upd.status_code == 200, upd.text
    updated = upd.json()
    assert updated["prompt"] == "自定义翻译提示词"
    assert updated["prompt_profile_id"] == "pp_custom"
    assert updated["prompt_overrides"] == overrides
    assert updated["checks"] == checks

    # 预设仅引用 config_id（steps 无 inline v3）→ GET 解析后步骤应带上 config 的 v3，供摘要展示
    pres = api.post(
        f"{P}/presets",
        json={
            "name": "引用 V3 配置的预设",
            "steps": [{"config_id": cfg["id"]}],
        },
    )
    assert pres.status_code == 201, pres.text
    step = pres.json()["steps"][0]
    assert step["config_id"] == cfg["id"]
    assert step["prompt_profile_id"] == "pp_custom"
    assert step["prompt_overrides"] == overrides
    assert step["checks"] == checks

    fetched = api.get(f"{P}/presets").json()["items"]
    resolved = next(p for p in fetched if p["id"] == pres.json()["id"])
    assert resolved["steps"][0]["prompt_profile_id"] == "pp_custom"
    assert resolved["steps"][0]["prompt_overrides"] == overrides
    assert resolved["steps"][0]["checks"] == checks
