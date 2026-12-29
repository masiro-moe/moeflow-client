"""task-43/64：默认流程迁移测试。

覆盖：
* v3 存量：默认 = 旧内置默认 `fp_01MAG...` → 切到 `fp_local_ocr_vision`；旧显示名/描述更新；
* task-64（第二个一次性迁移 `default_flow_local_5step_v2`）：未改动的旧内置默认
  `fp_local_ocr_vision` → 5 步一键汉化（本地框选 → 本地识别 → LLM 纠正原文+翻译 → 识别字体 → 导出；
  translate checks = source on / boxes off / order off；ui.local_tail_steps=[font, export]）；
  保留 id、时间戳、config_id 链接；用户改过/自定义预设/自定义默认/旧预设一律保留；
* 一次性：迁移后写入 `migrations` 标记；再次加载 / 用户事后把旧预设设回默认 / 用户改回默认 → 不再覆盖；
* 默认缺失/无效 → 切到 fp_local_ocr_vision；目标预设被删 → 保持现有默认（只写标记）；
* v1 / v2 → v3 同样应用默认迁移（旧内置默认切换、自定义默认保留）；
* fresh seed 默认 = fp_local_ocr_vision（5 步一键汉化）；
* API 级：GET /automation/presets 的 default_id / is_default / 名称 / checks；重启后用户默认不被重置。
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_automation_v2 import Api  # noqa: E402

from moeflow_client.app import create_app  # noqa: E402
from moeflow_client.automation.presets import (  # noqa: E402
    DEFAULT_FLOW_MIGRATION,
    DEFAULT_FLOW_5STEP_MIGRATION,
    DEFAULT_SEED_PRESET_ID,
    LEGACY_SEED_PRESET_ID,
    FlowPresetStore,
)

OLD_TARGET_NAME = "本地框选 → 本地 OCR → 多模态翻译+检查/重排"
OLD_TARGET_DESC = (
    "稳：本地框选与 OCR 出框/原文；多模态按图上下文翻译，同时可核对原文、"
    "修正框选（拆/并/补/删/框内外/横竖排）、重排框顺序。"
)
NEW_TARGET_NAME = "本地框选 → 本地 OCR → 多模态修正+翻译"
OLD_CURRENT_TARGET_DESC = (
    "默认：本地框选 + 本地 OCR 出框/原文；多模态按图核对并修正原文、检查框选"
    "（拆/并/补/删/框内外/横竖排）、重排框顺序并翻译。可按需增减步骤或调整细节。"
)
NEW_5STEP_NAME = "本地框选 → 本地识别 → LLM 纠正原文+翻译 → 识别字体 → 导出"
NEW_5STEP_DESC = (
    "默认一键流程：①本地框选打标 ②本地识别（OCR）③LLM 按图核对并纠正原文、输出翻译"
    "（默认不纠正框、不重排框顺序）④本地批量识别字体 ⑤导出（默认 ZIP 下载）。"
    "字体/导出为本地收尾步骤；可在自动化条手动取消任意步骤或调整选项。"
)
OLD_CHECKS = {"source": "on", "boxes": "on", "order": "on"}
NEW_CHECKS = {"source": "on", "boxes": "off", "order": "off"}
NEW_TAIL_UI = {"default_hint": True, "local_tail_steps": ["font", "export"]}
#: `_save()` 对 set 排序后落盘
BOTH_MIGRATIONS = sorted([DEFAULT_FLOW_MIGRATION, DEFAULT_FLOW_5STEP_MIGRATION])
CUSTOM_ID = "fp_01CUSTOM0000000000000000A"


def _step(tags: list[str], tool: str, checks: dict[str, str] | None = None, **extra):
    base = {
        "config_id": None,
        "tags": list(tags),
        "tool": tool,
        "model": None,
        "prompt": "",
        "target_language": None,
        "prompt_profile_id": None if tool == "local" else "pp_default",
        "prompt_overrides": {"base": "", "task": ""},
        "checks": checks,
    }
    base.update(extra)
    return base


def _target_preset(name: str = OLD_TARGET_NAME, description: str = OLD_TARGET_DESC):
    return {
        "id": DEFAULT_SEED_PRESET_ID,
        "name": name,
        "description": description,
        "steps": [
            _step(["mark"], "local"),
            _step(["ocr"], "local"),
            _step(["translate"], "vision_llm", {"source": "on", "boxes": "on", "order": "on"}),
        ],
        "options": {"overwrite": "fill", "concurrency": 1, "auto_skip_redundant": True},
        "tags": ["recommended"],
        "ui": {"default_hint": True},
        "created_at": 1798394021643,
        "updated_at": 1798394021643,
    }


def _legacy_preset():
    return {
        "id": LEGACY_SEED_PRESET_ID,
        "name": "LLM 框选+OCR → 文字翻译",
        "description": "旧 seed",
        "steps": [
            _step(["mark", "ocr"], "llm"),
            _step(["translate"], "text_llm", {"source": "off", "boxes": "off", "order": "off"}),
        ],
        "options": {"overwrite": "fill", "concurrency": 1, "auto_skip_redundant": True},
        "tags": ["llm"],
        "ui": {},
        "created_at": 1797994265621,
        "updated_at": 1797994265621,
    }


def _custom_preset():
    return {
        "id": CUSTOM_ID,
        "name": "我的自定义流程",
        "description": "用户自己的流程",
        "steps": [
            _step(["mark"], "local"),
            _step(
                ["translate"],
                "vision_llm",
                {"source": "off", "boxes": "off", "order": "on"},
                prompt="自定义翻译提示词",
                prompt_overrides={"base": "我的 BASE", "task": "我的任务"},
            ),
        ],
        "options": {"overwrite": "overwrite", "concurrency": 2, "auto_skip_redundant": False},
        "tags": [],
        "ui": {},
        "created_at": 1799000000000,
        "updated_at": 1799000000001,
    }


def _v3_doc(
    default_id: str | None,
    *,
    target=_target_preset(),
    presets: list[dict] | None = None,
    migrations: list[str] | None = None,
    order: tuple[str, ...] = ("target", "legacy", "custom"),
) -> dict:
    by_key = {
        "target": copy.deepcopy(target),
        "legacy": _legacy_preset(),
        "custom": _custom_preset(),
    }
    items = [by_key[key] for key in order if by_key.get(key) is not None]
    if presets is not None:
        items.extend(copy.deepcopy(presets))
    doc: dict = {"version": 3, "presets": items}
    if default_id is not None:
        doc["default_id"] = default_id
    if migrations is not None:
        doc["migrations"] = list(migrations)
    return doc


def _write(ws: Path, doc: dict) -> Path:
    ws.mkdir(parents=True, exist_ok=True)
    path = ws / "flow_presets.json"
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return path


def _read_doc(ws: Path) -> dict:
    return json.loads((ws / "flow_presets.json").read_text(encoding="utf-8"))


def _by_id(presets: list[dict]) -> dict[str, dict]:
    return {p["id"]: p for p in presets}


def _close_app(app) -> None:
    app.state.automation.shutdown(wait=False)
    app.state.detect_tasks.shutdown(wait=False)
    try:
        asyncio.run(app.state.proxy_client.aclose())
    except Exception:  # noqa: BLE001
        pass
    app.state.db.close()


# ===========================================================================
# 1. v3 存量：旧内置默认 → 新默认 + 内置显示名更新
# ===========================================================================
def test_v3_legacy_default_migrates_to_local_ocr_vision(tmp_path: Path):
    ws = tmp_path / "v3-legacy"
    original = _v3_doc(LEGACY_SEED_PRESET_ID)
    wrote = _write(ws, original)
    store = FlowPresetStore(ws)
    assert store.ensure_loaded() is False, "默认迁移不触发 seed config_id 补链（返回值仅表示需要补链）"
    assert store.last_migration == "default->local_5step"
    assert store.default_id() == DEFAULT_SEED_PRESET_ID

    items = _by_id(store.list_presets())
    target = items[DEFAULT_SEED_PRESET_ID]
    assert target["name"] == NEW_5STEP_NAME
    assert target["description"] == NEW_5STEP_DESC
    assert target["is_default"] is True
    # task-64：名称/描述/checks/ui 升级；其余（id、config_id 链接、选项、标签、时间戳）保持
    tpl = _by_id(original["presets"])[DEFAULT_SEED_PRESET_ID]
    assert [(s["tags"], s["tool"], s["config_id"]) for s in target["steps"]] == [
        (s["tags"], s["tool"], s["config_id"]) for s in tpl["steps"]
    ]
    assert [s["checks"] for s in target["steps"]] == [None, None, NEW_CHECKS]
    assert target["options"] == tpl["options"]
    assert target["tags"] == tpl["tags"] and target["ui"] == NEW_TAIL_UI
    assert target["created_at"] == tpl["created_at"] and target["updated_at"] == tpl["updated_at"]

    # 旧默认预设与自定义预设内容一字不动
    assert items[LEGACY_SEED_PRESET_ID]["is_default"] is False
    legacy_before = _by_id(original["presets"])[LEGACY_SEED_PRESET_ID]
    legacy_after = {k: v for k, v in items[LEGACY_SEED_PRESET_ID].items() if k not in ("is_default", "version")}
    assert legacy_after == legacy_before
    custom_before = _by_id(original["presets"])[CUSTOM_ID]
    custom_after = {k: v for k, v in items[CUSTOM_ID].items() if k not in ("is_default", "version")}
    assert custom_after == custom_before, "自定义预设内容/时间戳不得被迁移改动"

    doc = _read_doc(ws)
    assert doc["version"] == 3 and doc["default_id"] == DEFAULT_SEED_PRESET_ID
    assert doc["migrations"] == BOTH_MIGRATIONS
    assert not (ws / "flow_presets.json.tmp").exists()
    assert set(doc["presets"][0]) >= {"id", "steps", "options", "tags", "ui"}

    # 再次加载：不再迁移、不再写文件
    bytes_before = wrote.read_bytes()
    store2 = FlowPresetStore(ws)
    assert store2.ensure_loaded() is False
    assert store2.last_migration is None
    assert store2.default_id() == DEFAULT_SEED_PRESET_ID
    assert wrote.read_bytes() == bytes_before


def test_v3_old_marker_untouched_default_upgrades_to_5step_keeps_config_links(tmp_path: Path):
    """`.demo` 现状：已有 task-43 标记、默认=旧内置、已链 config_id → 只升级为 5 步，链接/时间戳保留。"""
    ws = tmp_path / "v3-demo-like"
    target = _target_preset(name="本地框选 → 本地 OCR → 多模态修正+翻译", description=OLD_CURRENT_TARGET_DESC)
    target["steps"][0]["config_id"] = "sc_mark_local"
    target["steps"][2]["config_id"] = "sc_translate_vision"
    _write(ws, _v3_doc(DEFAULT_SEED_PRESET_ID, target=target, migrations=[DEFAULT_FLOW_MIGRATION]))

    store = FlowPresetStore(ws)
    assert store.ensure_loaded() is False
    assert store.last_migration == "default->local_5step"
    assert store.default_id() == DEFAULT_SEED_PRESET_ID
    item = _by_id(store.list_presets())[DEFAULT_SEED_PRESET_ID]
    assert item["name"] == NEW_5STEP_NAME and item["description"] == NEW_5STEP_DESC
    assert [s["checks"] for s in item["steps"]] == [None, None, NEW_CHECKS]
    assert [(s["config_id"], s["tags"], s["tool"]) for s in item["steps"]] == [
        ("sc_mark_local", ["mark"], "local"),
        (None, ["ocr"], "local"),
        ("sc_translate_vision", ["translate"], "vision_llm"),
    ]
    assert item["ui"] == NEW_TAIL_UI
    assert item["created_at"] == target["created_at"] and item["updated_at"] == target["updated_at"]
    assert _read_doc(ws)["migrations"] == BOTH_MIGRATIONS

    bytes_before = (ws / "flow_presets.json").read_bytes()
    store2 = FlowPresetStore(ws)
    assert store2.ensure_loaded() is False and store2.last_migration is None
    assert (ws / "flow_presets.json").read_bytes() == bytes_before


def test_v3_user_modified_default_preset_not_upgraded(tmp_path: Path):
    """用户改过内置默认的 checks（仍是旧默认 id/名称）→ 不得覆盖，默认也不再被改。"""
    ws = tmp_path / "v3-modified-default"
    target = _target_preset()
    target["steps"][2]["checks"] = {"source": "on", "boxes": "on", "order": "off"}
    before = copy.deepcopy(target)
    _write(ws, _v3_doc(DEFAULT_SEED_PRESET_ID, target=target, migrations=[DEFAULT_FLOW_MIGRATION]))

    store = FlowPresetStore(ws)
    assert store.ensure_loaded() is False
    assert store.last_migration is None
    assert store.default_id() == DEFAULT_SEED_PRESET_ID
    items = _by_id(store.list_presets())
    after = {k: v for k, v in items[DEFAULT_SEED_PRESET_ID].items() if k not in ("is_default", "version")}
    assert after == before, "用户改过的内置默认（checks）必须原样保留"
    assert _read_doc(ws)["migrations"] == BOTH_MIGRATIONS


def test_v3_legacy_default_not_migrated_again_after_user_sets_it(tmp_path: Path):
    ws = tmp_path / "v3-user-sets-legacy"
    _write(ws, _v3_doc(LEGACY_SEED_PRESET_ID))
    store = FlowPresetStore(ws)
    store.ensure_loaded()
    assert store.default_id() == DEFAULT_SEED_PRESET_ID

    # 用户后来显式把旧预设设回默认 → 持久化（带标记）
    assert store.set_default(LEGACY_SEED_PRESET_ID) == {"default_id": LEGACY_SEED_PRESET_ID}
    assert _read_doc(ws)["migrations"] == BOTH_MIGRATIONS

    # 重新加载（模拟后端重启）：默认必须保持用户选择，不被再次迁移
    store2 = FlowPresetStore(ws)
    assert store2.ensure_loaded() is False
    assert store2.default_id() == LEGACY_SEED_PRESET_ID
    assert store2.last_migration is None
    assert _by_id(store2.list_presets())[LEGACY_SEED_PRESET_ID]["is_default"] is True
    assert _by_id(store2.list_presets())[DEFAULT_SEED_PRESET_ID]["is_default"] is False
    assert _by_id(store2.list_presets())[DEFAULT_SEED_PRESET_ID]["name"] == NEW_5STEP_NAME


# ===========================================================================
# 2. 保留自定义默认 / 自定义预设
# ===========================================================================
def test_v3_custom_default_preserved_while_seed_display_updates(tmp_path: Path):
    ws = tmp_path / "v3-custom-default"
    original = _v3_doc(CUSTOM_ID)
    _write(ws, original)
    store = FlowPresetStore(ws)
    assert store.ensure_loaded() is False
    assert store.last_migration == "seed->local_5step", "默认未变，只升级了内置 seed（非默认）"
    assert store.default_id() == CUSTOM_ID, "用户显式设置的自定义默认必须保留"

    items = _by_id(store.list_presets())
    assert items[CUSTOM_ID]["is_default"] is True
    assert items[DEFAULT_SEED_PRESET_ID]["is_default"] is False
    assert items[DEFAULT_SEED_PRESET_ID]["name"] == NEW_5STEP_NAME
    assert [s["checks"] for s in items[DEFAULT_SEED_PRESET_ID]["steps"]] == [None, None, NEW_CHECKS]
    # 自定义默认/自定义预设内容完全不改
    before = _by_id(original["presets"])
    for pid in (CUSTOM_ID, LEGACY_SEED_PRESET_ID):
        after = {k: v for k, v in items[pid].items() if k not in ("is_default", "version")}
        assert after == before[pid], pid

    doc = _read_doc(ws)
    assert doc["default_id"] == CUSTOM_ID
    assert doc["migrations"] == BOTH_MIGRATIONS

    # 后续用户设旧预设为默认 → 重启后仍是用户选择
    store.set_default(LEGACY_SEED_PRESET_ID)
    store2 = FlowPresetStore(ws)
    assert store2.ensure_loaded() is False
    assert store2.default_id() == LEGACY_SEED_PRESET_ID
    # 标记存在 → 不再迁移
    store2.set_default(DEFAULT_SEED_PRESET_ID)
    store3 = FlowPresetStore(ws)
    assert store3.ensure_loaded() is False
    assert store3.default_id() == DEFAULT_SEED_PRESET_ID


def test_v3_user_renamed_seed_not_overwritten(tmp_path: Path):
    ws = tmp_path / "v3-renamed-seed"
    custom_named = _target_preset(name="我的本地 OCR 流程", description="我自己改的描述")
    _write(ws, _v3_doc(LEGACY_SEED_PRESET_ID, target=custom_named))
    before = copy.deepcopy(custom_named)

    store = FlowPresetStore(ws)
    store.ensure_loaded()
    assert store.default_id() == DEFAULT_SEED_PRESET_ID, "默认仍切到内置预设（id 不变）"
    target = _by_id(store.list_presets())[DEFAULT_SEED_PRESET_ID]
    assert target["name"] == before["name"], "用户改过的名称不得覆盖"
    assert target["description"] == before["description"], "用户改过的描述不得覆盖"
    assert target["steps"] == before["steps"]
    assert target["is_default"] is True
    assert target["ui"] == before["ui"]
    assert target["description"] == before["description"]
    assert _read_doc(ws)["migrations"] == BOTH_MIGRATIONS


def test_v3_custom_preset_with_legacy_like_name_preserved(tmp_path: Path):
    ws = tmp_path / "v3-custom-named"
    # 用户自建同名预设（不同 id）→ 迁移只认内置 id，不碰用户预设
    mine = _custom_preset()
    mine["name"] = OLD_TARGET_NAME
    mine["id"] = "fp_01MYCOPY0000000000000000A"
    original = _v3_doc(CUSTOM_ID, presets=[mine], order=("target", "legacy", "custom"))
    _write(ws, original)
    store = FlowPresetStore(ws)
    store.ensure_loaded()
    items = _by_id(store.list_presets())
    assert items[mine["id"]] == {**mine, "is_default": False, "version": 3}
    assert items[DEFAULT_SEED_PRESET_ID]["name"] == NEW_5STEP_NAME
    assert store.default_id() == CUSTOM_ID


# ===========================================================================
# 3. 缺失 / 无效默认；目标被删；标记已存在
# ===========================================================================
def test_v3_missing_or_invalid_default_falls_back_to_seed(tmp_path: Path):
    # 缺失 default_id（presets[0] 是旧预设）
    ws = tmp_path / "v3-missing-default"
    doc = _v3_doc(None, order=("legacy", "custom", "target"))
    assert "default_id" not in doc
    _write(ws, doc)
    store = FlowPresetStore(ws)
    assert store.ensure_loaded() is False
    assert store.default_id() == DEFAULT_SEED_PRESET_ID
    assert store.last_migration == "default->local_5step"
    assert _read_doc(ws)["migrations"] == BOTH_MIGRATIONS

    # 无效 default_id（指向已不存在的预设）
    ws2 = tmp_path / "v3-invalid-default"
    _write(ws2, _v3_doc("fp_01DELETED0000000000000000A", order=("legacy", "custom", "target")))
    store2 = FlowPresetStore(ws2)
    assert store2.ensure_loaded() is False
    assert store2.default_id() == DEFAULT_SEED_PRESET_ID
    assert store2.last_migration == "default->local_5step"
    assert _read_doc(ws2)["migrations"] == BOTH_MIGRATIONS


def test_v3_target_deleted_keeps_valid_default_and_writes_marker(tmp_path: Path):
    ws = tmp_path / "v3-target-missing"
    doc = _v3_doc(LEGACY_SEED_PRESET_ID, order=("legacy", "custom"))
    _write(ws, doc)
    store = FlowPresetStore(ws)
    assert store.ensure_loaded() is False
    assert store.default_id() == LEGACY_SEED_PRESET_ID, "fp_local_ocr_vision 被删时无法切换，保持现有默认"
    assert store.last_migration is None
    assert _read_doc(ws)["migrations"] == BOTH_MIGRATIONS, "仍写标记，避免以后重复尝试/重复写盘"

    # 用户后来把目标预设新建回来（不同 id 同名不算）→ 重启不再自动改默认
    ws2 = tmp_path / "v3-target-missing-no-repeat"
    _write(ws2, doc)
    store2 = FlowPresetStore(ws2)
    store2.ensure_loaded()
    store2.set_default(CUSTOM_ID)
    store3 = FlowPresetStore(ws2)
    assert store3.ensure_loaded() is False
    assert store3.default_id() == CUSTOM_ID


def test_v3_migration_marker_prevents_any_rerun(tmp_path: Path):
    ws = tmp_path / "v3-marked"
    # 只有 task-43 的旧标记（`.demo` 现状）：旧默认迁移不重跑，但 task-64 的 5 步升级仍会跑一次；
    # 用户把旧预设设回默认 → 默认保持不变；内置 preset 未改动 → 升级为 5 步。
    _write(ws, _v3_doc(LEGACY_SEED_PRESET_ID, migrations=[DEFAULT_FLOW_MIGRATION]))
    store = FlowPresetStore(ws)
    assert store.ensure_loaded() is False
    assert store.last_migration == "seed->local_5step"
    assert store.default_id() == LEGACY_SEED_PRESET_ID
    items = _by_id(store.list_presets())
    assert items[DEFAULT_SEED_PRESET_ID]["name"] == NEW_5STEP_NAME
    assert [s["checks"] for s in items[DEFAULT_SEED_PRESET_ID]["steps"]] == [None, None, NEW_CHECKS]
    assert items[LEGACY_SEED_PRESET_ID]["is_default"] is True
    assert _read_doc(ws)["default_id"] == LEGACY_SEED_PRESET_ID
    assert _read_doc(ws)["migrations"] == BOTH_MIGRATIONS


def test_v3_both_migration_markers_prevent_any_rerun(tmp_path: Path):
    ws = tmp_path / "v3-both-marked"
    # 两个迁移标记都在 + 内置预设仍是旧名/旧 checks + 用户把旧预设设回默认：任何迁移都不得重跑
    _write(
        ws,
        _v3_doc(
            LEGACY_SEED_PRESET_ID,
            migrations=BOTH_MIGRATIONS,
        ),
    )
    store = FlowPresetStore(ws)
    assert store.ensure_loaded() is False
    assert store.last_migration is None
    assert store.default_id() == LEGACY_SEED_PRESET_ID
    items = _by_id(store.list_presets())
    assert items[DEFAULT_SEED_PRESET_ID]["name"] == OLD_TARGET_NAME
    assert [s["checks"] for s in items[DEFAULT_SEED_PRESET_ID]["steps"]] == [None, None, OLD_CHECKS]
    assert items[LEGACY_SEED_PRESET_ID]["is_default"] is True
    assert _read_doc(ws)["default_id"] == LEGACY_SEED_PRESET_ID
    assert _read_doc(ws)["migrations"] == BOTH_MIGRATIONS


# ===========================================================================
# 4. fresh seed
# ===========================================================================
def test_fresh_seed_default_is_local_ocr_vision(tmp_path: Path):
    ws = tmp_path / "fresh"
    store = FlowPresetStore(ws)
    assert store.ensure_loaded() is True
    assert store.last_migration is None
    assert store.default_id() == DEFAULT_SEED_PRESET_ID
    items = _by_id(store.list_presets())
    target = items[DEFAULT_SEED_PRESET_ID]
    assert target["name"] == NEW_5STEP_NAME
    assert target["is_default"] is True
    assert [("+".join(s["tags"]), s["tool"]) for s in target["steps"]] == [
        ("mark", "local"),
        ("ocr", "local"),
        ("translate", "vision_llm"),
    ]
    assert target["steps"][2]["checks"] == NEW_CHECKS
    assert target["tags"] == ["recommended"] and target["ui"] == NEW_TAIL_UI
    doc = _read_doc(ws)
    assert doc["version"] == 3 and doc["default_id"] == DEFAULT_SEED_PRESET_ID
    assert doc["migrations"] == BOTH_MIGRATIONS
    assert not (ws / "flow_presets.json.tmp").exists()

    store2 = FlowPresetStore(ws)
    assert store2.ensure_loaded() is False
    assert store2.default_id() == DEFAULT_SEED_PRESET_ID


# ===========================================================================
# 5. v1 / v2 → v3 默认迁移一致性
# ===========================================================================
V2_LEGACY_DEFAULT = {
    "version": 2,
    "default_id": LEGACY_SEED_PRESET_ID,
    "presets": [
        {
            "id": LEGACY_SEED_PRESET_ID,
            "name": "全流程：AI 打标+OCR → 文字翻译",
            "description": "旧 v2 seed",
            "steps": [
                {"config_id": None, "tags": ["mark", "ocr"], "tool": "llm", "model": None, "prompt": "", "target_language": None},
                {"config_id": None, "tags": ["translate"], "tool": "text_llm", "model": None, "prompt": "", "target_language": None},
            ],
            "options": {"overwrite": "fill", "concurrency": 1},
            "created_at": 100,
            "updated_at": 101,
        }
    ],
}

V2_CUSTOM_DEFAULT = {
    "version": 2,
    "default_id": "fp_01V2CUSTOM000000000000000A",
    "presets": [
        {
            "id": "fp_01V2CUSTOM000000000000000A",
            "name": "我的 v2 自定义",
            "description": "v2 自定义默认",
            "steps": [
                {"config_id": None, "tags": ["mark"], "tool": "local", "model": None, "prompt": "", "target_language": None},
                {"config_id": None, "tags": ["translate"], "tool": "text_llm", "model": None, "prompt": "v2 翻译", "target_language": "zh-CN"},
            ],
            "options": {"overwrite": "overwrite", "concurrency": 2},
            "created_at": 200,
            "updated_at": 201,
        }
    ],
}


def test_v2_legacy_default_switches_and_custom_default_preserved(tmp_path: Path):
    # 旧内置默认 → 新默认；旧 seed 改名保留；补足 v3 seed；写标记
    ws = tmp_path / "v2-legacy"
    _write(ws, V2_LEGACY_DEFAULT)
    store = FlowPresetStore(ws)
    assert store.ensure_loaded() is True
    assert store.last_migration == "v2->v3"
    assert store.default_id() == DEFAULT_SEED_PRESET_ID
    doc = _read_doc(ws)
    assert doc["version"] == 3 and doc["default_id"] == DEFAULT_SEED_PRESET_ID
    assert doc["migrations"] == BOTH_MIGRATIONS
    items = _by_id(store.list_presets())
    assert items[LEGACY_SEED_PRESET_ID]["name"] == "LLM 框选+OCR → 文字翻译"
    assert items[LEGACY_SEED_PRESET_ID]["created_at"] == 100
    assert items[DEFAULT_SEED_PRESET_ID]["name"] == NEW_5STEP_NAME
    assert items[DEFAULT_SEED_PRESET_ID]["is_default"] is True
    assert len(items) == 14
    # 之后用户把旧预设设默认 → 重启不被覆盖
    store.set_default(LEGACY_SEED_PRESET_ID)
    store2 = FlowPresetStore(ws)
    assert store2.ensure_loaded() is False
    assert store2.default_id() == LEGACY_SEED_PRESET_ID

    # 自定义默认 → 保留；同样写标记
    ws2 = tmp_path / "v2-custom"
    _write(ws2, V2_CUSTOM_DEFAULT)
    store3 = FlowPresetStore(ws2)
    assert store3.ensure_loaded() is True
    assert store3.default_id() == "fp_01V2CUSTOM000000000000000A"
    assert store3.last_migration == "v2->v3"
    doc2 = _read_doc(ws2)
    assert doc2["default_id"] == "fp_01V2CUSTOM000000000000000A"
    assert doc2["migrations"] == BOTH_MIGRATIONS
    custom = _by_id(store3.list_presets())["fp_01V2CUSTOM000000000000000A"]
    assert custom["name"] == "我的 v2 自定义" and custom["steps"][1]["prompt"] == "v2 翻译"
    assert custom["is_default"] is True


V1_LEGACY_DEFAULT = {
    "version": 1,
    "default_id": LEGACY_SEED_PRESET_ID,
    "presets": [
        {
            "id": LEGACY_SEED_PRESET_ID,
            "name": "全流程（视觉 LLM 打标 + 提取 → 文字翻译）",
            "description": "旧 v1 seed",
            "stages": {
                "mark": {"tool": "llm", "config_id": None, "model": None, "prompt": "", "target_language": None},
                "extract": {"tool": "llm", "config_id": None, "model": None, "prompt": "", "target_language": None},
                "translate": {"tool": "text_llm", "config_id": None, "model": None, "prompt": "", "target_language": "zh-CN"},
            },
            "options": {"overwrite": "fill", "concurrency": 1},
            "created_at": 2000,
            "updated_at": 2001,
        }
    ],
}

V1_CUSTOM_DEFAULT = {
    "version": 1,
    "default_id": "fp_01V1CUSTOM000000000000000A",
    "presets": [
        {
            "id": "fp_01V1CUSTOM000000000000000A",
            "name": "我的 v1 自定义",
            "description": "v1 自定义默认",
            "stages": {
                "mark": {"tool": "local"},
                "extract": {"tool": "off"},
                "translate": {"tool": "vision_llm", "prompt": "v1 自定义翻译"},
            },
            "options": {"overwrite": "fill", "concurrency": 1},
            "created_at": 3000,
            "updated_at": 3001,
        }
    ],
}


def test_v1_legacy_default_switches_and_custom_default_preserved(tmp_path: Path):
    ws = tmp_path / "v1-legacy"
    _write(ws, V1_LEGACY_DEFAULT)
    store = FlowPresetStore(ws)
    assert store.ensure_loaded() is True
    assert store.last_migration == "v1->v3"
    assert store.default_id() == DEFAULT_SEED_PRESET_ID
    doc = _read_doc(ws)
    assert doc["version"] == 3 and doc["default_id"] == DEFAULT_SEED_PRESET_ID
    assert doc["migrations"] == BOTH_MIGRATIONS
    items = _by_id(store.list_presets())
    legacy = items[LEGACY_SEED_PRESET_ID]
    assert legacy["name"] == "LLM 框选+OCR → 文字翻译" and legacy["is_default"] is False
    assert legacy["created_at"] == 2000 and legacy["updated_at"] == 2001
    target = items[DEFAULT_SEED_PRESET_ID]
    assert target["name"] == NEW_5STEP_NAME and target["is_default"] is True
    assert [s["checks"] for s in target["steps"]] == [None, None, NEW_CHECKS]

    ws2 = tmp_path / "v1-custom"
    _write(ws2, V1_CUSTOM_DEFAULT)
    store2 = FlowPresetStore(ws2)
    assert store2.ensure_loaded() is True
    assert store2.default_id() == "fp_01V1CUSTOM000000000000000A"
    doc2 = _read_doc(ws2)
    assert doc2["default_id"] == "fp_01V1CUSTOM000000000000000A"
    assert doc2["migrations"] == BOTH_MIGRATIONS
    custom = _by_id(store2.list_presets())["fp_01V1CUSTOM000000000000000A"]
    assert custom["name"] == "我的 v1 自定义"
    assert custom["steps"][1]["prompt"] == "v1 自定义翻译"
    assert custom["is_default"] is True
    assert "fp_local_ocr_vision" in _by_id(store2.list_presets())


# ===========================================================================
# 6. API 级：GET /automation/presets + 设置默认 + 重启不回退
# ===========================================================================
def test_api_presets_default_migration_and_user_override_survives_restart(tmp_path: Path):
    ws = tmp_path / "api-v3-legacy"
    _write(ws, _v3_doc(LEGACY_SEED_PRESET_ID))

    app = create_app(data_dir=ws)
    try:
        body = Api(app).get("/automation/presets").json()
        assert body["default_id"] == DEFAULT_SEED_PRESET_ID
        items = _by_id(body["items"])
        assert items[DEFAULT_SEED_PRESET_ID]["name"] == NEW_5STEP_NAME
        assert items[DEFAULT_SEED_PRESET_ID]["is_default"] is True
        assert items[LEGACY_SEED_PRESET_ID]["is_default"] is False
        assert [s["checks"] for s in items[DEFAULT_SEED_PRESET_ID]["steps"]] == [
            None,
            None,
            NEW_CHECKS,
        ]
        doc = _read_doc(ws)
        assert doc["default_id"] == DEFAULT_SEED_PRESET_ID
        assert doc["migrations"] == BOTH_MIGRATIONS

        # 用户显式把旧预设设回默认
        res = Api(app).post(f"/automation/presets/{LEGACY_SEED_PRESET_ID}/default")
        assert res.status_code == 200 and res.json() == {"default_id": LEGACY_SEED_PRESET_ID}
        assert Api(app).get("/automation/presets").json()["default_id"] == LEGACY_SEED_PRESET_ID
    finally:
        _close_app(app)

    # 重启（新 app / 新 store）：用户选择保留，不再迁移
    app2 = create_app(data_dir=ws)
    try:
        body2 = Api(app2).get("/automation/presets").json()
        assert body2["default_id"] == LEGACY_SEED_PRESET_ID
        items2 = _by_id(body2["items"])
        assert items2[LEGACY_SEED_PRESET_ID]["is_default"] is True
        assert items2[DEFAULT_SEED_PRESET_ID]["is_default"] is False
        assert items2[DEFAULT_SEED_PRESET_ID]["name"] == NEW_5STEP_NAME
        assert _read_doc(ws)["default_id"] == LEGACY_SEED_PRESET_ID
    finally:
        _close_app(app2)
