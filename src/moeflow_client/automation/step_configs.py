"""步骤配置 v2（task-140）：按「能力 tag 组合」的多套配置 + 每组合一个默认。

存储：`data_dir/step_configs.json`（version 2；原子写；线程锁；v1 自动迁移；坏文件 `.corrupt` 回退 seed）。

```jsonc
{"version": 2,
 "items": [{"id": "sc_<ULID>", "name": "AI 小视觉模型·打标+OCR", "tags": ["mark", "ocr"],
            "tool": "llm", "model": null | {"profile_id","model","reasoning"?},
            "prompt": "", "target_language": null | "zh-CN",
            "created_at": 1700000000000, "updated_at": 1700000000000}],
 "defaults": {"mark": "sc_…", "ocr": "sc_…", "translate": "sc_…", "mark+ocr": "sc_…",
              "mark+translate": "sc_…", "ocr+translate": "sc_…", "mark+ocr+translate": "sc_…"}}
```
* **7 种 tag 组合**（签名固定 mark→ocr→translate）：见 `presets.ALL_TAG_COMBOS`。
* **fresh seed 9 条**（7 组合都有默认）：
  `mark+ocr` AI 小视觉模型·打标+OCR(llm)；`mark+translate` AI 打标+翻译(llm)；`ocr+translate` AI 提取+翻译(llm)；
  `mark+ocr+translate` AI 一步到位（打标+OCR+翻译）(llm)；`mark` 本地框选(local, 默认) + AI 仅出框(llm)；
  `ocr` AI 提取原文(llm)；`translate` 文字翻译(text_llm, 默认) + 多模态翻译(vision_llm)。
* **v1 迁移**（旧 `step`+`tool` → `tags`）：mark llm→[mark,ocr]；mark local→[mark]；extract llm→[ocr]；
  translate text_llm/llm→[translate]+text_llm；translate vision_llm→[translate]+vision_llm；**tool=off 的（关闭提取）丢弃**
  （v2 步骤可省略）；缺的组合从 v2 seed 模板补（`.demo` 迁移后 8 条；fresh 9 条）；defaults 按旧默认映射 + 缺省取该组合第一条。
* 校验：name 非空 ≤80；tags 合法唯一非空（tags 内不可重复）；tool 必须匹配组合（`mark`→local|llm；`ocr`/`mark+ocr`→llm|local（task-217 本地 OCR）；
  `translate`→text_llm|vision_llm，旧 `llm`→text_llm；含 translate+(mark|ocr)→llm）；`target_language` 仅含 translate 的组合可为
  语言码（其余恒 null）；prompt ≤20000；model null 或需 profile_id+model。
* PUT（部分更新）**可改 tags**：旧 tool 若对新 tags 不合法 → 自动取新组合默认 tool；新 tags 不含 translate → target_language 置 null。
  默认归属：若它是旧组合默认且组合变了 → 旧组合默认回退到该组合剩余第一条或 null；**不自动成为新组合默认**，除非新组合原本无默认。
* 删除默认 → 该组合剩余第一条或 null；`items: []` 合法（不自动 re-seed）；新建时该组合无默认 → 自动成默认。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..ids import new_ulid
from .presets import (
    ALL_TAG_COMBOS,
    COMBO_TOOL_RULES,
    DEFAULT_PROMPTS,
    DEFAULT_TOOL_BY_COMBO,
    MAX_PROMPT_LENGTH,
    PresetValidationError,
    PROMPT_KINDS,
    TAG_ORDER,
    _clean_checks,
    _clean_prompt_overrides,
    _clean_prompt_profile_id,
    canonical_tags,
    combo_signature,
    now_ms,
    resolve_step_tool,
    tag_combos,
)

STEP_CONFIG_FILE = "step_configs.json"
STEP_CONFIG_VERSION = 2
STEP_CONFIG_ID_PREFIX = "sc"
MAX_STEP_CONFIG_NAME = 80
MAX_STEP_CONFIGS = 300
STEP_CONFIG_ID_MAX_LENGTH = 64


def _seed_templates() -> list[dict[str, Any]]:
    """fresh seed 9 条；7 组合各至少 1 条且各有一个默认（见 _seed_defaults）。"""
    return [
        {"name": "AI 小视觉模型·打标+OCR", "tags": ["mark", "ocr"], "tool": "llm", "model": None, "prompt": "", "target_language": None},
        {"name": "AI 打标+翻译", "tags": ["mark", "translate"], "tool": "llm", "model": None, "prompt": "", "target_language": None},
        {"name": "AI 提取+翻译", "tags": ["ocr", "translate"], "tool": "llm", "model": None, "prompt": "", "target_language": None},
        {"name": "AI 一步到位（打标+OCR+翻译）", "tags": ["mark", "ocr", "translate"], "tool": "llm", "model": None, "prompt": "", "target_language": None},
        {"name": "本地框选", "tags": ["mark"], "tool": "local", "model": None, "prompt": "", "target_language": None},
        {"name": "AI 仅出框", "tags": ["mark"], "tool": "llm", "model": None, "prompt": "", "target_language": None},
        {"name": "AI 提取原文", "tags": ["ocr"], "tool": "llm", "model": None, "prompt": "", "target_language": None},
        {"name": "文字翻译", "tags": ["translate"], "tool": "text_llm", "model": None, "prompt": "", "target_language": None},
        {"name": "多模态翻译", "tags": ["translate"], "tool": "vision_llm", "model": None, "prompt": "", "target_language": None},
    ]


#: v1 `step`+`tool` → v2 tags / 归一 tool（None = 丢弃：off）
_V1_TO_V2: dict[tuple[str, str], tuple[list[str], str] | None] = {
    ("mark", "llm"): (["mark", "ocr"], "llm"),
    ("mark", "local"): (["mark"], "local"),
    ("mark", "off"): None,
    ("extract", "llm"): (["ocr"], "llm"),
    ("extract", "local"): (["ocr"], "local"),  # task-217：旧 extract=local → 本地 OCR 步骤
    ("extract", "off"): None,
    ("translate", "text_llm"): (["translate"], "text_llm"),
    ("translate", "vision_llm"): (["translate"], "vision_llm"),
    ("translate", "llm"): (["translate"], "text_llm"),
    ("translate", "off"): None,
}


# ---------------------------------------------------------------------------
# 入参模型
# ---------------------------------------------------------------------------
class StepConfigModelIn(BaseModel):
    profile_id: str = Field(default="", max_length=64)
    model: str = Field(default="", max_length=300)
    reasoning: str | None = Field(default=None, max_length=20)


class StepConfigCreateIn(BaseModel):
    name: str = Field(default="", max_length=MAX_STEP_CONFIG_NAME)
    tags: list[str] | None = None
    tool: str | None = Field(default=None, max_length=40)
    model: StepConfigModelIn | None = None
    prompt: str | None = Field(default=None, max_length=MAX_PROMPT_LENGTH)
    target_language: str | None = Field(default=None, max_length=64)
    #: task-311：旧「整段 prompt」之外的可选分层提示词设置（prompt 非空仍整段覆盖）
    prompt_profile_id: str | None = Field(default=None, max_length=64)
    prompt_overrides: dict[str, Any] | None = None
    checks: Any = None


class StepConfigUpdateIn(BaseModel):
    """PUT：只更新出现的字段（tags 可改）。"""

    name: str | None = Field(default=None, max_length=MAX_STEP_CONFIG_NAME)
    tags: list[str] | None = None
    tool: str | None = Field(default=None, max_length=40)
    model: StepConfigModelIn | None = None
    prompt: str | None = Field(default=None, max_length=MAX_PROMPT_LENGTH)
    target_language: str | None = Field(default=None, max_length=64)
    prompt_profile_id: str | None = Field(default=None, max_length=64)
    prompt_overrides: dict[str, Any] | None = None
    checks: Any = None


class StepConfigValidationError(ValueError):
    """422 STEP_CONFIG_INVALID。"""


class StepConfigNotFoundError(LookupError):
    """404 STEP_CONFIG_NOT_FOUND。"""


# ---------------------------------------------------------------------------
# 规范化
# ---------------------------------------------------------------------------
def _clean_name(raw: Any) -> str:
    text = "" if raw is None else str(raw).strip()
    if not text:
        raise StepConfigValidationError("步骤配置名称不能为空")
    if len(text) > MAX_STEP_CONFIG_NAME:
        raise StepConfigValidationError(f"步骤配置名称过长（>{MAX_STEP_CONFIG_NAME} 字符）")
    return text


def _clean_model(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise StepConfigValidationError("model 必须是对象或 null")
    profile_id = str(raw.get("profile_id") or "").strip()
    model = str(raw.get("model") or "").strip()
    if not profile_id or not model:
        raise StepConfigValidationError("model 需要 profile_id 与 model（或给 null）")
    out: dict[str, Any] = {"profile_id": profile_id, "model": model}
    reasoning = raw.get("reasoning")
    if reasoning is not None:
        text = str(reasoning).strip()
        if text:
            out["reasoning"] = text
    return out


def _clean_prompt(raw: Any) -> str:
    text = "" if raw is None else str(raw)
    if len(text) > MAX_PROMPT_LENGTH:
        raise StepConfigValidationError(f"prompt 过长（>{MAX_PROMPT_LENGTH} 字符）")
    return text


def _clean_target(raw: Any, tags: list[str]) -> str | None:
    if "translate" not in tags:
        return None
    if raw is None:
        return None
    text = str(raw).strip() or None
    if text is not None and len(text) > 64:
        raise StepConfigValidationError("translate 组合的 target_language 过长（>64 字符）")
    return text


def _clean_tags(raw: Any) -> list[str]:
    try:
        return canonical_tags(raw)
    except ValueError as exc:
        raise StepConfigValidationError(str(exc)) from None


def _sc_call(fn: Any, *args: Any) -> Any:
    """调用 presets 里的 v3 字段校验（错误统一成 StepConfigValidationError → 422）。"""
    try:
        return fn(*args)
    except PresetValidationError as exc:
        raise StepConfigValidationError(str(exc)) from None


def _norm_item(raw: Any, *, item_id: str, created_at: int, updated_at: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise StepConfigValidationError("步骤配置必须是对象")
    tags = _clean_tags(raw.get("tags"))
    name = _clean_name(raw.get("name"))
    try:
        tool = resolve_step_tool(tags, raw.get("tool"))
    except ValueError as exc:
        raise StepConfigValidationError(str(exc)) from None
    return {
        "id": item_id,
        "name": name,
        "tags": tags,
        "tool": tool,
        "model": _clean_model(raw.get("model")),
        "prompt": _clean_prompt(raw.get("prompt")),
        "target_language": _clean_target(raw.get("target_language"), tags),
        "prompt_profile_id": _sc_call(_clean_prompt_profile_id, raw.get("prompt_profile_id")),
        "prompt_overrides": _sc_call(_clean_prompt_overrides, raw.get("prompt_overrides")),
        "checks": _sc_call(_clean_checks, raw.get("checks"), tags),
        "created_at": created_at,
        "updated_at": updated_at,
    }


def _new_step_config_id() -> str:
    return f"{STEP_CONFIG_ID_PREFIX}_{new_ulid()}"


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------
class StepConfigStore:
    """`step_configs.json`（v2）线程安全存储：懒加载；v1 自动迁移；坏文件回退 seed；原子写。"""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / STEP_CONFIG_FILE
        self._lock = threading.RLock()
        self._loaded = False
        self._items: list[dict[str, Any]] = []
        self._defaults: dict[str, str | None] = {sig: None for sig in ALL_TAG_COMBOS}
        self.recovered_from_corrupt: str | None = None
        self.recovered_backup_path: Path | None = None
        self.last_migration: str | None = None

    # -- 加载 / 保存 --------------------------------------------------------
    def ensure_loaded(self) -> bool:
        """加载；返回本次是否发生了 seed / v1→v2 迁移 / 坏文件回退。"""
        with self._lock:
            if self._loaded:
                return False
            changed = False
            if self.path.is_file():
                try:
                    document = json.loads(self.path.read_text(encoding="utf-8"))
                    if self._looks_v1(document):
                        items, defaults = self._migrate_v1(document)
                        self._items = items
                        self._defaults = defaults
                        self.last_migration = "v1->v2"
                        self._save()
                        changed = True
                    else:
                        items, defaults = self._parse_v2(document)
                        self._items = items
                        self._defaults = defaults
                except Exception as exc:  # noqa: BLE001 - 坏文件一律回退，不崩
                    self._recover_corrupt(f"{type(exc).__name__}: {exc}")
                    changed = True
            else:
                self._seed_defaults()
                self._save()
                changed = True
            self._loaded = True
            return changed

    @staticmethod
    def _looks_v1(document: Any) -> bool:
        if not isinstance(document, dict):
            return False
        if int(document.get("version") or 1) <= 1:
            return True
        items = document.get("items")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and "step" in item and "tags" not in item:
                    return True
        return False

    def _parse_v2(self, document: Any) -> tuple[list[dict[str, Any]], dict[str, str | None]]:
        if not isinstance(document, dict):
            raise ValueError("顶层不是 JSON 对象")
        raw_items = document.get("items")
        if not isinstance(raw_items, list):
            raise ValueError("items 字段不是数组")
        if len(raw_items) > MAX_STEP_CONFIGS:
            raise ValueError(f"步骤配置数量过多（>{MAX_STEP_CONFIGS}）")
        now = now_ms()
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, item in enumerate(raw_items):
            if not isinstance(item, dict):
                raise ValueError(f"items[{index}] 不是对象")
            cid = str(item.get("id") or "").strip()
            if not cid or not cid.startswith(STEP_CONFIG_ID_PREFIX + "_") or cid in seen:
                raise ValueError(f"items[{index}].id 非法/重复: {cid!r}")
            seen.add(cid)
            created_at = item.get("created_at")
            updated_at = item.get("updated_at")
            if not isinstance(created_at, int) or isinstance(created_at, bool):
                created_at = now
            if not isinstance(updated_at, int) or isinstance(updated_at, bool):
                updated_at = created_at
            items.append(_norm_item(item, item_id=cid, created_at=created_at, updated_at=updated_at))
        raw_defaults = document.get("defaults")
        if raw_defaults is None:
            raw_defaults = {}
        if not isinstance(raw_defaults, dict):
            raise ValueError("defaults 字段不是对象")
        by_sig: dict[str, list[str]] = {sig: [] for sig in ALL_TAG_COMBOS}
        for item in items:
            by_sig[combo_signature(item["tags"])].append(item["id"])
        defaults: dict[str, str | None] = {}
        for sig in ALL_TAG_COMBOS:
            wanted = raw_defaults.get(sig)
            if isinstance(wanted, str) and wanted in by_sig[sig]:
                defaults[sig] = wanted
            else:
                defaults[sig] = by_sig[sig][0] if by_sig[sig] else None
        return items, defaults

    def _seed_defaults(self) -> None:
        ts = now_ms()
        self._items = []
        for template in _seed_templates():
            self._items.append(
                _norm_item(
                    template,
                    item_id=_new_step_config_id(),
                    created_at=ts,
                    updated_at=ts,
                )
            )
        self._defaults = {sig: None for sig in ALL_TAG_COMBOS}
        for item in self._items:
            sig = combo_signature(item["tags"])
            if self._defaults[sig] is None:
                self._defaults[sig] = item["id"]

    def _migrate_v1(self, document: Any) -> tuple[list[dict[str, Any]], dict[str, str | None]]:
        """v1（step/tool）→ v2（tags/tool）：保留 id/name/model/prompt/时间戳；补缺组合 seed；defaults 映射。"""
        if not isinstance(document, dict):
            raise ValueError("顶层不是 JSON 对象")
        raw_items = document.get("items")
        if not isinstance(raw_items, list):
            raise ValueError("items 字段不是数组")
        now = now_ms()
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                raise ValueError(f"items[{index}] 不是对象")
            cid = str(raw.get("id") or "").strip()
            if not cid or not cid.startswith(STEP_CONFIG_ID_PREFIX + "_") or cid in seen:
                raise ValueError(f"items[{index}].id 非法/重复: {cid!r}")
            seen.add(cid)
            step = str(raw.get("step") or "").strip().lower()
            tool = str(raw.get("tool") or "off").strip().lower()
            mapped = _V1_TO_V2.get((step, tool))
            if mapped is None:
                continue  # off 类（关闭提取）在 v2 无意义：丢弃（步骤可省略）
            tags, norm_tool = mapped
            created_at = raw.get("created_at")
            updated_at = raw.get("updated_at")
            if not isinstance(created_at, int) or isinstance(created_at, bool):
                created_at = now
            if not isinstance(updated_at, int) or isinstance(updated_at, bool):
                updated_at = created_at
            items.append(
                _norm_item(
                    {
                        "name": raw.get("name"),
                        "tags": tags,
                        "tool": norm_tool,
                        "model": raw.get("model"),
                        "prompt": raw.get("prompt"),
                        "target_language": raw.get("target_language") if "translate" in tags else None,
                    },
                    item_id=cid,
                    created_at=created_at,
                    updated_at=updated_at,
                )
            )
        # 补全缺失组合（从 v2 seed 模板；顺序 = 模板顺序）
        covered = {combo_signature(item["tags"]) for item in items}
        for template in _seed_templates():
            sig = combo_signature(template["tags"])
            if sig in covered:
                continue
            new_item = _norm_item(
                template,
                item_id=_new_step_config_id(),
                created_at=now,
                updated_at=now,
            )
            items.append(new_item)
            covered.add(sig)
        # defaults：旧默认 id → 对应新组合；缺的取该组合第一条
        sig_by_id = {item["id"]: combo_signature(item["tags"]) for item in items}
        defaults: dict[str, str | None] = {sig: None for sig in ALL_TAG_COMBOS}
        raw_defaults = document.get("defaults") or {}
        if isinstance(raw_defaults, dict):
            for _old_step, old_id in raw_defaults.items():
                if isinstance(old_id, str) and old_id in sig_by_id:
                    sig = sig_by_id[old_id]
                    if defaults[sig] is None:
                        defaults[sig] = old_id
        for item in items:
            sig = combo_signature(item["tags"])
            if defaults[sig] is None:
                defaults[sig] = item["id"]
        return items, defaults

    def _recover_corrupt(self, reason: str) -> None:
        self.recovered_from_corrupt = str(reason)[:300]
        try:
            backup = self.path.with_name(self.path.name + ".corrupt")
            backup.write_bytes(self.path.read_bytes())
            self.recovered_backup_path = backup
        except OSError:  # pragma: no cover
            self.recovered_backup_path = None
        self._seed_defaults()
        try:
            self._save()
        except OSError:  # pragma: no cover
            pass

    def _save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": STEP_CONFIG_VERSION,
            "defaults": self._defaults,
            "items": self._items,
        }
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    # -- 视图 ---------------------------------------------------------------
    def _public(self, item: dict[str, Any]) -> dict[str, Any]:
        out = json.loads(json.dumps(item, ensure_ascii=False))
        out["is_default"] = self._defaults.get(combo_signature(item["tags"])) == item["id"]
        return out

    def default_prompts(self) -> dict[str, str]:
        return {key: DEFAULT_PROMPTS[key] for key in PROMPT_KINDS}

    def defaults(self) -> dict[str, str | None]:
        with self._lock:
            self.ensure_loaded()
            return dict(self._defaults)

    def all_raw(self) -> list[dict[str, Any]]:
        with self._lock:
            self.ensure_loaded()
            return json.loads(json.dumps(self._items, ensure_ascii=False))

    def get_raw(self, config_id: str) -> dict[str, Any] | None:
        with self._lock:
            self.ensure_loaded()
            for item in self._items:
                if item["id"] == config_id:
                    return json.loads(json.dumps(item, ensure_ascii=False))
            return None

    def list_items(self) -> list[dict[str, Any]]:
        with self._lock:
            self.ensure_loaded()
            return [self._public(item) for item in self._items]

    def get_item(self, config_id: str) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            for item in self._items:
                if item["id"] == config_id:
                    return self._public(item)
            raise StepConfigNotFoundError(f"步骤配置不存在: {config_id}")

    # -- CRUD ---------------------------------------------------------------
    def _find_index(self, config_id: str) -> int:
        for index, item in enumerate(self._items):
            if item["id"] == config_id:
                return index
        raise StepConfigNotFoundError(f"步骤配置不存在: {config_id}")

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            if len(self._items) >= MAX_STEP_CONFIGS:
                raise StepConfigValidationError(f"步骤配置数量已达上限（{MAX_STEP_CONFIGS}）")
            name = _clean_name(data.get("name"))
            raw_tags = data.get("tags")
            if raw_tags is None:
                raise StepConfigValidationError("tags 必填（如 [\"mark\",\"ocr\"]）")
            tags = _clean_tags(raw_tags)
            try:
                tool = resolve_step_tool(tags, data.get("tool"))
            except ValueError as exc:
                raise StepConfigValidationError(str(exc)) from None
            ts = now_ms()
            item = {
                "id": _new_step_config_id(),
                "name": name,
                "tags": tags,
                "tool": tool,
                "model": _clean_model(data.get("model")),
                "prompt": _clean_prompt(data.get("prompt")),
                "target_language": _clean_target(data.get("target_language"), tags),
                "prompt_profile_id": _sc_call(
                    _clean_prompt_profile_id, data.get("prompt_profile_id")
                ),
                "prompt_overrides": _sc_call(
                    _clean_prompt_overrides, data.get("prompt_overrides")
                ),
                "checks": _sc_call(_clean_checks, data.get("checks"), tags),
                "created_at": ts,
                "updated_at": ts,
            }
            self._items.append(item)
            sig = combo_signature(tags)
            if self._defaults.get(sig) is None:
                self._defaults[sig] = item["id"]  # 该组合无默认 → 自动成为默认
            self._save()
            return self._public(item)

    def update(self, config_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            index = self._find_index(config_id)
            current = self._items[index]
            old_sig = combo_signature(current["tags"])
            candidate = json.loads(json.dumps(current, ensure_ascii=False))

            if "name" in changes:
                candidate["name"] = _clean_name(changes["name"])
            if "tags" in changes:
                if changes["tags"] is None:
                    raise StepConfigValidationError("tags 不能为空")
                new_tags = _clean_tags(changes["tags"])
                candidate["tags"] = new_tags
            else:
                new_tags = list(current["tags"])
            new_sig = combo_signature(new_tags)
            if "tool" in changes:
                if changes["tool"] is None:
                    raise StepConfigValidationError("tool 不能为空")
                try:
                    candidate["tool"] = resolve_step_tool(new_tags, changes["tool"])
                except ValueError as exc:
                    raise StepConfigValidationError(str(exc)) from None
            elif new_sig != old_sig:
                # 只改 tags：旧 tool 仍合法→保留，否则取新组合默认 tool
                try:
                    candidate["tool"] = resolve_step_tool(new_tags, current["tool"])
                except ValueError:
                    candidate["tool"] = DEFAULT_TOOL_BY_COMBO[new_sig]
            if "model" in changes:
                candidate["model"] = _clean_model(changes["model"])
            if "prompt" in changes:
                candidate["prompt"] = _clean_prompt(changes["prompt"])
            if "target_language" in changes:
                candidate["target_language"] = _clean_target(changes["target_language"], new_tags)
            elif "translate" not in new_tags:
                candidate["target_language"] = None  # 新组合不含 translate → 强制 null
            if "prompt_profile_id" in changes:
                candidate["prompt_profile_id"] = _sc_call(
                    _clean_prompt_profile_id, changes["prompt_profile_id"]
                )
            if "prompt_overrides" in changes:
                candidate["prompt_overrides"] = _sc_call(
                    _clean_prompt_overrides, changes["prompt_overrides"]
                )
            if "checks" in changes:
                candidate["checks"] = _sc_call(_clean_checks, changes["checks"], new_tags)
            elif new_sig != old_sig:
                # tags 改变后重新规范化 checks（非 translate → None；组合 translate → embedded）
                candidate["checks"] = _sc_call(_clean_checks, candidate.get("checks"), new_tags)
            candidate["id"] = current["id"]
            candidate["created_at"] = current["created_at"]
            candidate["updated_at"] = now_ms()
            self._items[index] = candidate

            # 默认归属
            if new_sig != old_sig:
                if self._defaults.get(old_sig) == config_id:
                    remaining = [
                        x["id"]
                        for x in self._items
                        if x["id"] != config_id and combo_signature(x["tags"]) == old_sig
                    ]
                    self._defaults[old_sig] = remaining[0] if remaining else None
                if self._defaults.get(new_sig) is None:
                    # 新组合原本无默认 → 这个配置成为默认；否则不自动抢默认
                    self._defaults[new_sig] = config_id
            self._save()
            return self._public(candidate)

    def delete(self, config_id: str) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            index = self._find_index(config_id)
            removed = self._items.pop(index)
            sig = combo_signature(removed["tags"])
            if self._defaults.get(sig) == config_id:
                remaining = [
                    x["id"]
                    for x in self._items
                    if combo_signature(x["tags"]) == sig
                ]
                self._defaults[sig] = remaining[0] if remaining else None
            self._save()
            return {"deleted": True, "defaults": dict(self._defaults)}

    def set_default(self, config_id: str) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            index = self._find_index(config_id)
            sig = combo_signature(self._items[index]["tags"])
            self._defaults[sig] = config_id  # 只改该组合默认
            self._save()
            return {"defaults": dict(self._defaults)}
