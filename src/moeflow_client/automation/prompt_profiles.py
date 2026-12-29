"""提示词库 / prompt profiles（task-311 P1）：`data_dir/prompt_profiles.json`。

* 内置唯一默认 profile `pp_default`（= `automation/llm_prompts.py` 的 BASE/SCHEMA/TASKS/CONTRACTS）；
  GET 总是返回**物化后**的完整内容（空串/缺键回退内置）。
* 自定义 profile：`POST /prompt-profiles` 新建 → `pp_<ULID>`；`PUT /prompt-profiles/{id}` 部分更新；
  `{id}/copy` 复制；`{id}/restore` 恢复默认；`DELETE` 仅自定义可删（`pp_default` 不可删）。
* 保存语义：`base/schema/tasks[key]/contracts[key]` 传空字符串 = **回退内置默认**（清覆盖）。
* 校验：name 非空 ≤80；文本 ≤ `MAX_PROMPT_LENGTH`（20000）；tasks/contracts 只允许内置 key
  （未知 key → `PROMPT_PROFILE_INVALID` 422）。损坏文件 → `.corrupt` 备份后回退内置（不崩）。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from ..ids import new_ulid
from .llm_prompts import (
    CONTRACT_KEYS,
    CONTRACT_KEYS as _CONTRACTS,
    TASK_KEYS,
    default_profile,
    materialize_profile,
    out_is_default,
)

PROMPT_PROFILES_FILE = "prompt_profiles.json"
PROMPT_PROFILES_VERSION = 1
PROMPT_PROFILE_ID_PREFIX = "pp"
DEFAULT_PROFILE_ID = "pp_default"
MAX_PROFILE_NAME = 80
MAX_PROFILES = 100
MAX_PROMPT_FIELD_LENGTH = 20000


class PromptProfileValidationError(ValueError):
    """422 PROMPT_PROFILE_INVALID。"""


class PromptProfileNotFoundError(LookupError):
    """404 PROMPT_PROFILE_NOT_FOUND。"""


class PromptProfileDefaultError(ValueError):
    """422 PROMPT_PROFILE_DEFAULT（默认 profile 不可删）。"""


def _clean_name(raw: Any, *, required: bool) -> str:
    text = "" if raw is None else str(raw).strip()
    if not text:
        if required:
            raise PromptProfileValidationError("提示词配置名称不能为空")
        return ""
    if len(text) > MAX_PROFILE_NAME:
        raise PromptProfileValidationError(f"提示词配置名称过长（>{MAX_PROFILE_NAME} 字符）")
    return text


def _clean_text(raw: Any, label: str) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise PromptProfileValidationError(f"{label} 必须是字符串")
    if len(raw) > MAX_PROMPT_FIELD_LENGTH:
        raise PromptProfileValidationError(f"{label} 过长（>{MAX_PROMPT_FIELD_LENGTH} 字符）")
    return raw


def _clean_block_map(raw: Any, allowed: tuple[str, ...], label: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PromptProfileValidationError(f"{label} 必须是对象（key → 文本）")
    out: dict[str, str] = {}
    for key, value in raw.items():
        name = str(key)
        if name not in allowed:
            raise PromptProfileValidationError(
                f"{label} 含未知 key：{name!r}（可选：{' / '.join(allowed)}）"
            )
        if not isinstance(value, str):
            raise PromptProfileValidationError(f"{label}.{name} 必须是字符串")
        if len(value) > MAX_PROMPT_FIELD_LENGTH:
            raise PromptProfileValidationError(
                f"{label}.{name} 过长（>{MAX_PROMPT_FIELD_LENGTH} 字符）"
            )
        out[name] = value
    return out


def _apply_changes(base: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """把部分更新合并到完整 profile（tasks/contracts 逐 key 覆盖；空串保留为“回退内置”）。"""
    out = json.loads(json.dumps(base, ensure_ascii=False))
    if "name" in changes and changes["name"] is not None:
        out["name"] = _clean_name(changes["name"], required=True)
    if "base" in changes and changes["base"] is not None:
        out["base"] = _clean_text(changes["base"], "base")
    if "schema" in changes and changes["schema"] is not None:
        out["schema"] = _clean_text(changes["schema"], "schema")
    if "tasks" in changes and changes["tasks"] is not None:
        tasks = out.get("tasks") if isinstance(out.get("tasks"), dict) else {}
        tasks.update(_clean_block_map(changes["tasks"], TASK_KEYS, "tasks"))
        out["tasks"] = tasks
    if "contracts" in changes and changes["contracts"] is not None:
        contracts = out.get("contracts") if isinstance(out.get("contracts"), dict) else {}
        contracts.update(_clean_block_map(changes["contracts"], _CONTRACTS, "contracts"))
        out["contracts"] = contracts
    return out


def apply_draft_overrides(profile: dict[str, Any], draft: Any) -> tuple[dict[str, Any], list[str]]:
    """preview 的 `draft_overrides`（未保存草稿）叠加到有效 profile 上；返回 (新 profile, warnings)。"""
    if not isinstance(draft, dict):
        return profile, []
    out = json.loads(json.dumps(profile, ensure_ascii=False))
    warnings: list[str] = []
    if draft.get("base") is not None:
        text = _clean_text(draft.get("base"), "draft.base") if isinstance(draft.get("base"), str) else None
        if text is not None:
            out["base"] = text
    if draft.get("schema") is not None and isinstance(draft.get("schema"), str):
        out["schema"] = _clean_text(draft.get("schema"), "draft.schema")
    if isinstance(draft.get("tasks"), dict):
        for key, value in draft["tasks"].items():
            if key not in TASK_KEYS:
                warnings.append(f"draft_overrides.tasks 含未知 key：{key!r}（已忽略）")
                continue
            if isinstance(value, str):
                out.setdefault("tasks", {})[key] = value
    if isinstance(draft.get("contracts"), dict):
        for key, value in draft["contracts"].items():
            if key not in CONTRACT_KEYS:
                warnings.append(f"draft_overrides.contracts 含未知 key：{key!r}（已忽略）")
                continue
            if isinstance(value, str):
                out.setdefault("contracts", {})[key] = value
    if not any(k in draft for k in ("base", "schema", "tasks", "contracts")):
        warnings.append("draft_overrides 没有可识别的字段（base/schema/tasks/contracts），已忽略")
    return out, warnings


class PromptProfileStore:
    """`prompt_profiles.json`（v1）线程安全存储；懒加载；坏文件回退内置；原子写。"""

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / PROMPT_PROFILES_FILE
        self._lock = threading.RLock()
        self._loaded = False
        self._items: list[dict[str, Any]] = []
        self.recovered_from_corrupt: str | None = None
        self.recovered_backup_path: Path | None = None

    # -- 加载 / 保存 --------------------------------------------------------
    def ensure_loaded(self) -> bool:
        with self._lock:
            if self._loaded:
                return False
            recovered = False
            self._items = []
            if self.path.is_file():
                try:
                    document = json.loads(self.path.read_text(encoding="utf-8"))
                    items = self._parse(document)
                    self._items = items
                except Exception as exc:  # noqa: BLE001 - 坏文件回退内置，不崩
                    self.recovered_from_corrupt = f"{type(exc).__name__}: {exc}"[:300]
                    try:
                        backup = self.path.with_name(self.path.name + ".corrupt")
                        backup.write_bytes(self.path.read_bytes())
                        self.recovered_backup_path = backup
                    except OSError:  # pragma: no cover
                        self.recovered_backup_path = None
                    self._items = []
                    recovered = True
            self._loaded = True
            if recovered:
                try:
                    self._save()
                except OSError:  # pragma: no cover
                    pass
            return recovered

    def _parse(self, document: Any) -> list[dict[str, Any]]:
        if not isinstance(document, dict):
            raise ValueError("顶层不是 JSON 对象")
        raw_items = document.get("items")
        if raw_items is None:
            raw_items = []
        if not isinstance(raw_items, list):
            raise ValueError("items 字段不是数组")
        if len(raw_items) > MAX_PROFILES:
            raise ValueError(f"提示词配置数量过多（>{MAX_PROFILES}）")
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                raise ValueError(f"items[{index}] 不是对象")
            pid = str(raw.get("id") or "").strip()
            if not pid or not pid.startswith(PROMPT_PROFILE_ID_PREFIX + "_") or pid in seen:
                raise ValueError(f"items[{index}].id 非法/重复: {pid!r}")
            seen.add(pid)
            name = _clean_name(raw.get("name"), required=True)
            base = _clean_text(raw.get("base"), "base")
            schema = _clean_text(raw.get("schema"), "schema")
            tasks = _clean_block_map(raw.get("tasks"), TASK_KEYS, "tasks")
            contracts = _clean_block_map(raw.get("contracts"), _CONTRACTS, "contracts")
            created_at = raw.get("created_at")
            updated_at = raw.get("updated_at")
            if not isinstance(created_at, int) or isinstance(created_at, bool):
                created_at = 0
            if not isinstance(updated_at, int) or isinstance(updated_at, bool):
                updated_at = created_at
            out.append(
                {
                    "id": pid,
                    "name": name,
                    "base": base,
                    "schema": schema,
                    "tasks": tasks,
                    "contracts": contracts,
                    "is_default": pid == DEFAULT_PROFILE_ID,
                    "created_at": created_at,
                    "updated_at": updated_at,
                }
            )
        return out

    def _save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {"version": PROMPT_PROFILES_VERSION, "items": self._items}
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    @staticmethod
    def _now_ms() -> int:
        import time

        return int(time.time() * 1000)

    # -- 视图 ---------------------------------------------------------------
    def default_id(self) -> str:
        return DEFAULT_PROFILE_ID

    def _find(self, profile_id: str) -> int | None:
        for index, item in enumerate(self._items):
            if item["id"] == profile_id:
                return index
        return None

    def list_items(self) -> list[dict[str, Any]]:
        """物化后的全部 profile（pp_default 恒在首位，即使未落盘）。"""
        with self._lock:
            self.ensure_loaded()
            out: list[dict[str, Any]] = []
            default_raw = next((item for item in self._items if item["id"] == DEFAULT_PROFILE_ID), None)
            materialized = materialize_profile(default_raw)
            materialized["updated_at"] = int((default_raw or {}).get("updated_at", 0) or 0)
            materialized["is_default"] = True
            out.append(materialized)
            for item in self._items:
                if item["id"] == DEFAULT_PROFILE_ID:
                    continue
                eff = materialize_profile(item)
                eff["updated_at"] = int(item.get("updated_at", 0) or 0)
                eff["is_default"] = False
                out.append(eff)
            return out

    def get_effective(self, profile_id: str) -> dict[str, Any] | None:
        """有效（物化）profile；未知 → None。`pp_default` 恒存在。"""
        with self._lock:
            self.ensure_loaded()
            if profile_id == DEFAULT_PROFILE_ID:
                raw = next((item for item in self._items if item["id"] == DEFAULT_PROFILE_ID), None)
                eff = materialize_profile(raw)
                eff["updated_at"] = int((raw or {}).get("updated_at", 0) or 0)
                return eff
            index = self._find(profile_id)
            if index is None:
                return None
            item = self._items[index]
            eff = materialize_profile(item)
            eff["updated_at"] = int(item.get("updated_at", 0) or 0)
            return eff

    def _public(self, raw: dict[str, Any]) -> dict[str, Any]:
        eff = materialize_profile(raw)
        eff["updated_at"] = int(raw.get("updated_at", 0) or 0)
        eff["is_default"] = out_is_default(raw)
        return eff

    # -- 写 -----------------------------------------------------------------
    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            if len(self._items) >= MAX_PROFILES:
                raise PromptProfileValidationError(f"提示词配置数量已达上限（{MAX_PROFILES}）")
            name = _clean_name(data.get("name"), required=True) if data.get("name") is not None else "自定义提示词配置"
            now = self._now_ms()
            base = default_profile()
            candidate = _apply_changes(
                {
                    **base,
                    "name": name,
                    "tasks": {},
                    "contracts": {},
                },
                {
                    key: data.get(key)
                    for key in ("base", "schema", "tasks", "contracts")
                    if key in data
                },
            )
            raw = {
                "id": f"{PROMPT_PROFILE_ID_PREFIX}_{new_ulid()}",
                "name": name,
                "base": candidate.get("base") or "",
                "schema": candidate.get("schema") or "",
                "tasks": candidate.get("tasks") or {},
                "contracts": candidate.get("contracts") or {},
                "is_default": False,
                "created_at": now,
                "updated_at": now,
            }
            self._items.append(raw)
            self._save()
            return self._public(raw)

    def update(self, profile_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        """部分更新。`pp_default` 不存在时创建覆盖记录；未知自定义 id → NotFound。"""
        with self._lock:
            self.ensure_loaded()
            index = self._find(profile_id)
            if index is None:
                if profile_id != DEFAULT_PROFILE_ID:
                    raise PromptProfileNotFoundError(f"提示词配置不存在: {profile_id}")
                base = materialize_profile(None)
                base["tasks"] = {}
                base["contracts"] = {}
                base["created_at"] = 0
                raw = {
                    "id": DEFAULT_PROFILE_ID,
                    "name": base["name"],
                    "base": base["base"],
                    "schema": base["schema"],
                    "tasks": {},
                    "contracts": {},
                    "is_default": True,
                    "created_at": self._now_ms(),
                    "updated_at": self._now_ms(),
                }
                index = len(self._items)
                self._items.append(raw)
            raw = self._items[index]
            # 逐 key 更新：以当前有效内容为底（空串/缺键 → 内置；存储里保留显式值）
            merged = _apply_changes(
                {
                    "name": raw["name"],
                    "base": raw.get("base") or "",
                    "schema": raw.get("schema") or "",
                    "tasks": dict(raw.get("tasks") or {}),
                    "contracts": dict(raw.get("contracts") or {}),
                },
                changes,
            )
            raw.update(
                {
                    "name": merged["name"],
                    "base": merged.get("base") or "",
                    "schema": merged.get("schema") or "",
                    "tasks": merged.get("tasks") or {},
                    "contracts": merged.get("contracts") or {},
                    "updated_at": self._now_ms(),
                }
            )
            raw["is_default"] = profile_id == DEFAULT_PROFILE_ID
            self._items[index] = raw
            self._save()
            return self._public(raw)

    def copy(self, profile_id: str, name: Any = None) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            src = self.get_effective(profile_id)
            if src is None:
                raise PromptProfileNotFoundError(f"提示词配置不存在: {profile_id}")
            if len(self._items) >= MAX_PROFILES:
                raise PromptProfileValidationError(f"提示词配置数量已达上限（{MAX_PROFILES}）")
            now = self._now_ms()
            base_name = f"{src['name']} 副本"
            raw = {
                "id": f"{PROMPT_PROFILE_ID_PREFIX}_{new_ulid()}",
                "name": _clean_name(name, required=True) if name is not None else base_name[:MAX_PROFILE_NAME],
                "base": src["base"],
                "schema": src["schema"],
                "tasks": dict(src["tasks"]),
                "contracts": dict(src["contracts"]),
                "is_default": False,
                "created_at": now,
                "updated_at": now,
            }
            self._items.append(raw)
            self._save()
            return self._public(raw)

    def restore(self, profile_id: str) -> dict[str, Any]:
        """恢复默认：`pp_default` 删除覆盖记录；自定义 profile 重置为内置内容（保留 id/name）。"""
        with self._lock:
            self.ensure_loaded()
            index = self._find(profile_id)
            if profile_id == DEFAULT_PROFILE_ID:
                if index is not None:
                    raw = self._items[index]
                    raw.update(
                        {
                            "name": default_profile()["name"],
                            "base": "",
                            "schema": "",
                            "tasks": {},
                            "contracts": {},
                            "is_default": True,
                            "updated_at": self._now_ms(),
                        }
                    )
                    self._save()
                    return self._public(raw)
                return self.get_effective(DEFAULT_PROFILE_ID) or {}
            if index is None:
                raise PromptProfileNotFoundError(f"提示词配置不存在: {profile_id}")
            raw = self._items[index]
            raw.update(
                {
                    "base": "",
                    "schema": "",
                    "tasks": {},
                    "contracts": {},
                    "updated_at": self._now_ms(),
                }
            )
            self._items[index] = raw
            self._save()
            return self._public(raw)

    def delete(self, profile_id: str) -> dict[str, Any]:
        with self._lock:
            self.ensure_loaded()
            if profile_id == DEFAULT_PROFILE_ID:
                raise PromptProfileDefaultError("默认提示词配置不可删除；可用 restore 恢复内置默认")
            index = self._find(profile_id)
            if index is None:
                raise PromptProfileNotFoundError(f"提示词配置不存在: {profile_id}")
            self._items.pop(index)
            self._save()
            return {"deleted": True, "default_id": DEFAULT_PROFILE_ID}
