"""R26：涂白叠加层（Safe + 生成式）共享存储/布局 helper。

纯 Python（不依赖 FastAPI / DB），供 `api/export_browser.py` 与 `psd_export.py` 共用。

目录布局（`<data_dir>` = `storage.root`，即 PSD 导出 `--whiten-cache-dir` 的上级）：

```
<data_dir>/cache/export_browser/
  whiten/<key>/{manifest.json, overlay.png, layers/NN.png}          # Safe 缓存（psd-studio 写）
  whiten-hybrid/<key>/{manifest.json, overlay.png, layers/NN.png}   # 旧 hybrid 缓存（兼容）
  whiten-state/<project_id>/<file_id>.json                          # 前端图层状态（信封）
  whiten-generative/<project_id>/<file_id>/manifest.json            # 生成式层清单
  whiten-generative/<project_id>/<file_id>/layers/gen_<hash>.png    # 生成式透明层
```

图层类别（契约 §2.1）：

```
experiment === 'ink-only-patch' 或 experimentalKind ∈ {screentone, translucent}      → dot
experiment ∈ {dark-bright-erase, solid-bg-fill}
  或 experimentalKind ∈ {dark-bg-white-text, flat-bg-auto-text}                     → solid
experiment === 'pattern-bubble-fill'                                                 → bubble
algorithm === 'text'                                                                 → text
其他有图层的框                                                                       → bubble
无图层 / skip                                                                        → None（无确定性层）
```

whiten state 文件是**信封**（前端 PUT 的 state 原样存 `state` 字段）：

```json
{
  "schema": "moeflow.whiten-state.v1", "version": 1,
  "project_id": "p_...", "file_id": "f_...", "file_name": "01.jpg",
  "image_sha256": "...", "updated_at": "2026-12-29T08:00:00.000000Z",
  "state": {"version": 1, "categories": {...}, "master": true,
            "layers": {...}, "orderByTarget": {...}}
}
```
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "CACHE_PARTS",
    "HYBRID_CACHE_PARTS",
    "STATE_PARTS",
    "GENERATIVE_PARTS",
    "STATE_SCHEMA",
    "STATE_VERSION",
    "STATE_CATEGORY_KEYS",
    "GENERATIVE_SCHEMA",
    "GENERATIVE_VERSION",
    "safe_cache_root",
    "hybrid_cache_root",
    "state_root",
    "state_file",
    "read_whiten_state",
    "write_whiten_state",
    "delete_whiten_state",
    "prepare_whiten_state",
    "generative_root",
    "generative_page_dir",
    "generative_manifest_path",
    "read_generative_manifest",
    "is_layer_rel_path",
    "safe_layer_rel_path",
    "generative_layer_rel_path",
    "resolve_layer_file",
    "layer_category",
    "annotate_boxes",
    "atomic_write_json",
    "read_json_file",
    "utc_now_iso",
]

CACHE_PARTS = ("cache", "export_browser", "whiten")
HYBRID_CACHE_PARTS = ("cache", "export_browser", "whiten-hybrid")
STATE_PARTS = ("cache", "export_browser", "whiten-state")
GENERATIVE_PARTS = ("cache", "export_browser", "whiten-generative")

STATE_SCHEMA = "moeflow.whiten-state.v1"
STATE_VERSION = 1
#: whiten-state.categories 的五个图层类别（缺省视为可见；automation 初始化时全 true）。
STATE_CATEGORY_KEYS = ("bubble", "text", "solid", "dot", "generative")
GENERATIVE_SCHEMA = "moeflow.whiten-generative.v1"
GENERATIVE_VERSION = 1

#: 项目/文件 ID 作为路径段：仅允许安全字符，禁止 `.`/`..`。
_ID_COMPONENT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,160}$")
#: 缓存/生成式层相对路径：`layers/<name>.png`（禁止目录穿越；之后还会与 manifest 精确比对）。
_LAYER_REL_RE = re.compile(r"^layers/[A-Za-z0-9][A-Za-z0-9_.-]{0,120}\.png$")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _component(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text or text in (".", "..") or not _ID_COMPONENT_RE.match(text):
        raise ValueError(f"{label} 不是合法的路径段：{value!r}")
    return text


def safe_cache_root(storage_root: str | Path) -> Path:
    return Path(storage_root).joinpath(*CACHE_PARTS)


def hybrid_cache_root(storage_root: str | Path) -> Path:
    return Path(storage_root).joinpath(*HYBRID_CACHE_PARTS)


def state_root(storage_root: str | Path) -> Path:
    return Path(storage_root).joinpath(*STATE_PARTS)


def state_file(storage_root: str | Path, project_id: str, file_id: str) -> Path:
    """`<data_dir>/cache/export_browser/whiten-state/<project_id>/<file_id>.json`。"""
    return state_root(storage_root) / _component(project_id, "project_id") / (
        _component(file_id, "file_id") + ".json"
    )


def generative_root(storage_root: str | Path) -> Path:
    return Path(storage_root).joinpath(*GENERATIVE_PARTS)


def generative_page_dir(storage_root: str | Path, project_id: str, file_id: str) -> Path:
    """`<data_dir>/cache/export_browser/whiten-generative/<project_id>/<file_id>/`。"""
    return generative_root(storage_root) / _component(project_id, "project_id") / _component(file_id, "file_id")


def generative_manifest_path(storage_root: str | Path, project_id: str, file_id: str) -> Path:
    return generative_page_dir(storage_root, project_id, file_id) / "manifest.json"


def read_json_file(path: str | Path) -> Any:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def atomic_write_json(path: str | Path, payload: Any, *, indent: int | None = None) -> None:
    """原子写 JSON（同目录临时文件 + fsync + os.replace）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}-{threading.get_ident()}-{os.urandom(4).hex()}")
    try:
        text = json.dumps(payload, ensure_ascii=False, indent=indent)
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# whiten state（前端拥有、后端只存取）
# ---------------------------------------------------------------------------


def _state_like(payload: Mapping[str, Any]) -> bool:
    return any(k in payload for k in ("categories", "master", "layers", "orderByTarget", "version", "selectedTargets"))


def read_whiten_state(storage_root: str | Path, project_id: str, file_id: str) -> dict[str, Any] | None:
    """读取 state 信封；不存在/损坏 → None。

    兼容直接写入的裸 state（无 `state` 字段）：包成信封返回，不修改磁盘。
    """
    try:
        path = state_file(storage_root, project_id, file_id)
    except ValueError:
        return None
    payload = read_json_file(path)
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("state"), dict):
        return payload
    if _state_like(payload):
        return {
            "schema": STATE_SCHEMA,
            "version": STATE_VERSION,
            "project_id": project_id,
            "file_id": file_id,
            "file_name": "",
            "image_sha256": "",
            "updated_at": "",
            "state": payload,
        }
    return None


def write_whiten_state(
    storage_root: str | Path,
    project_id: str,
    file_id: str,
    state: Mapping[str, Any],
    *,
    file_name: str = "",
    image_sha256: str = "",
) -> dict[str, Any]:
    """整体替换写入 state 信封（`state` 原样保存）并返回信封。"""
    if not isinstance(state, Mapping):
        raise ValueError("state 必须是 JSON object")
    envelope: dict[str, Any] = {
        "schema": STATE_SCHEMA,
        "version": STATE_VERSION,
        "project_id": str(project_id),
        "file_id": str(file_id),
        "file_name": str(file_name or ""),
        "image_sha256": str(image_sha256 or ""),
        "updated_at": utc_now_iso(),
        "state": dict(state),
    }
    atomic_write_json(state_file(storage_root, project_id, file_id), envelope, indent=2)
    return envelope


def delete_whiten_state(storage_root: str | Path, project_id: str, file_id: str) -> bool:
    try:
        path = state_file(storage_root, project_id, file_id)
        if path.is_file():
            path.unlink()
            return True
    except (OSError, ValueError):
        return False
    return False


def prepare_whiten_state(
    existing: Mapping[str, Any] | None,
    layer_ids: Sequence[str] = (),
    *,
    restore_deleted: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """合并已有 whiten-state 与本次可用图层 id（自动化涂白用；纯函数，不改输入）。

    规则（与 psd-studio `planWhitenStateEntries` 的可见性语义一致）：

    - 已有 state 的 `layers` / `visible` / `order` / `orderByTarget` / `categories` /
      `master` / `deletedLayers` / 其它字段全部保留（深拷贝后只做补缺与 `deletedLayers`
      显式恢复）；**不会**改写已有图层的可见性/顺序，也不会把新层写进 `orderByTarget`
      （psd-studio 会按默认覆盖优先级插入未列出的层）。
    - `categories` 缺的类别补 true，`master` 缺省补 true（已有 false 保留）。
    - 新图层 id（`layer_ids` 里尚未出现在 `layers` 的）：补 `{"visible": True}`；已在
      `deletedLayers` 的不复活（除非 `restore_deleted=True`，此时只从 `deletedLayers`
      移除本次显式重新生成的 id；该开关默认关闭）。
    - 已有图层在 `layers` 中 `visible=false` 的保持隐藏；缺失的 `order` 不补（避免打乱
      用户顺序/默认优先级）。
    - 新建 state：`version=1`、五类 categories 全 true、`master=true`、`layers` 列出
      全部 `layer_ids`（visible=true）、`orderByTarget={}`、`selectedTargets=[]`、
      `declinedTargets=[]`。

    返回 `(state, report)`；`report` 记录 created / added_layer_ids / kept_deleted_layer_ids /
    kept_hidden_layer_ids / restored_layer_ids / categories_initialized 等，供 API 回传。
    """
    created = not isinstance(existing, Mapping)
    state: dict[str, Any] = {} if created else copy.deepcopy(dict(existing))
    report: dict[str, Any] = {
        "created": created,
        "added_layer_ids": [],
        "existed_layer_ids": [],
        "kept_hidden_layer_ids": [],
        "kept_deleted_layer_ids": [],
        "restored_layer_ids": [],
        "categories_initialized": [],
        "master_initialized": False,
        "order_by_target_initialized": False,
    }
    if "version" not in state:
        state["version"] = STATE_VERSION

    raw_categories = state.get("categories")
    categories = dict(raw_categories) if isinstance(raw_categories, Mapping) else {}
    for key in STATE_CATEGORY_KEYS:
        if key not in categories:
            categories[key] = True
            report["categories_initialized"].append(key)
    state["categories"] = categories
    if "master" not in state:
        state["master"] = True
        report["master_initialized"] = True
    if not isinstance(state.get("orderByTarget"), Mapping):
        state["orderByTarget"] = {}
        report["order_by_target_initialized"] = True
    for key in ("selectedTargets", "declinedTargets"):
        if key not in state:
            state[key] = []

    raw_layers = state.get("layers")
    layers: dict[str, Any] = dict(raw_layers) if isinstance(raw_layers, Mapping) else {}
    raw_deleted = state.get("deletedLayers")
    had_deleted_field = isinstance(raw_deleted, list)
    deleted = [str(item) for item in raw_deleted] if had_deleted_field else []
    deleted_set = set(deleted)

    seen: set[str] = set()
    for raw_id in layer_ids:
        lid = str(raw_id or "").strip()
        if not lid or lid in seen:
            continue
        seen.add(lid)
        if lid in deleted_set:
            if restore_deleted:
                deleted = [item for item in deleted if item != lid]
                deleted_set.discard(lid)
                report["restored_layer_ids"].append(lid)
            else:
                report["kept_deleted_layer_ids"].append(lid)
                continue
        current = layers.get(lid)
        if not isinstance(current, Mapping):
            layers[lid] = {"visible": True}
            report["added_layer_ids"].append(lid)
        else:
            report["existed_layer_ids"].append(lid)
            if current.get("visible") is False:
                report["kept_hidden_layer_ids"].append(lid)
    state["layers"] = layers
    if had_deleted_field or restore_deleted:
        state["deletedLayers"] = deleted
    return state, report


# ---------------------------------------------------------------------------
# 生成式层清单
# ---------------------------------------------------------------------------


def read_generative_manifest(
    storage_root: str | Path,
    project_id: str,
    file_id: str,
    *,
    expected_image_sha: str | None = None,
) -> dict[str, Any] | None:
    """读取生成式页清单。

    - 文件不存在 / 损坏 / schema 不符 → None；
    - `expected_image_sha` 给定且与 `manifest.image.sha256` 不同 → None（stale，整份忽略）；
    - `layers` 中 `path` 不合法的条目被剔除（只保留本模块生成的 `layers/*.png`）。
    """
    try:
        manifest_path = generative_manifest_path(storage_root, project_id, file_id)
    except ValueError:
        return None
    payload = read_json_file(manifest_path)
    if not isinstance(payload, dict):
        return None
    if payload.get("schema") != GENERATIVE_SCHEMA:
        return None
    image = payload.get("image")
    if not isinstance(image, dict):
        return None
    if expected_image_sha and str(image.get("sha256") or "") != str(expected_image_sha):
        return None
    layers: list[dict[str, Any]] = []
    for layer in payload.get("layers") or []:
        if isinstance(layer, dict) and is_layer_rel_path(layer.get("path")):
            layers.append(dict(layer))
    out = dict(payload)
    out["layers"] = layers
    return out


# ---------------------------------------------------------------------------
# 层文件路径校验
# ---------------------------------------------------------------------------


def is_layer_rel_path(value: Any) -> bool:
    """是否为 `layers/<name>.png` 形式（禁止绝对路径/反斜杠/穿越）。"""
    text = str(value or "").strip()
    if not text or "\\" in text or ".." in text:
        return False
    return bool(_LAYER_REL_RE.match(text))


def safe_layer_rel_path(value: Any) -> bool:
    """Safe 缓存层允许的相对路径（`layers/NN.png` / 任意安全文件名，与 manifest 精确比对）。"""
    return is_layer_rel_path(value)


def generative_layer_rel_path(value: Any) -> bool:
    """生成式层允许的相对路径（`layers/gen_<hash>.png`，与 manifest 精确比对）。"""
    return is_layer_rel_path(value)


def resolve_layer_file(base_dir: str | Path, rel_path: Any) -> Path | None:
    """把已通过 allowlist 的 `layers/*.png` 解析到 `base_dir` 内；越界 → None。"""
    if not is_layer_rel_path(rel_path):
        return None
    base = Path(base_dir).resolve()
    candidate = (base / str(rel_path)).resolve()
    try:
        if not candidate.is_relative_to(base):
            return None
    except AttributeError:  # pragma: no cover - Python < 3.9 兼容
        if base not in candidate.parents:
            return None
    if candidate.suffix.lower() != ".png" or not candidate.is_file():
        return None
    return candidate


# ---------------------------------------------------------------------------
# 图层类别映射（契约 §2.1；供 API 与导出侧共用）
# ---------------------------------------------------------------------------

_DOT_EXPERIMENTS = frozenset({"ink-only-patch"})
_DOT_KINDS = frozenset({"screentone", "translucent"})
_SOLID_EXPERIMENTS = frozenset({"dark-bright-erase", "solid-bg-fill"})
_SOLID_KINDS = frozenset({"dark-bg-white-text", "flat-bg-auto-text"})


def layer_category(box: Mapping[str, Any] | None) -> str | None:
    """manifest box → R26 图层类别（`bubble`/`text`/`solid`/`dot`）；无确定性层 → None。"""
    if not isinstance(box, Mapping):
        return None
    layer = box.get("layer")
    algorithm = str(box.get("algorithm") or "").strip().lower()
    if not layer or algorithm == "skip":
        return None
    experiment = str(box.get("experiment") or "").strip()
    kind = str(box.get("experimentalKind") or box.get("experimentKind") or "").strip()
    if experiment in _DOT_EXPERIMENTS or kind in _DOT_KINDS:
        return "dot"
    if experiment in _SOLID_EXPERIMENTS or kind in _SOLID_KINDS:
        return "solid"
    if experiment == "pattern-bubble-fill":
        return "bubble"
    if algorithm == "text":
        return "text"
    # 其它有图层的框（含旧 hybrid 层：hybrid-b / hybrid-a / hybrid-n）归 bubble，避免前端丢层。
    return "bubble"


def annotate_boxes(manifest: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """返回 manifest 副本：boxes 补 `layer_category` 与 `suggested_generative`。

    - `layer_category`: 契约 §2.1 类别；无层 → None；
    - `suggested_generative`: 该框没有确定性层（Safe skipped）→ True（生成式建议项）。

    不修改输入 manifest；旧字段全部保留。
    """
    if not isinstance(manifest, Mapping):
        return None
    boxes: list[dict[str, Any]] = []
    for box in manifest.get("boxes") or []:
        if not isinstance(box, Mapping):
            boxes.append(box)  # type: ignore[arg-type]
            continue
        item = dict(box)
        category = layer_category(item)
        item["layer_category"] = category
        item["suggested_generative"] = not bool(item.get("layer"))
        boxes.append(item)
    out = dict(manifest)
    out["boxes"] = boxes
    return out
