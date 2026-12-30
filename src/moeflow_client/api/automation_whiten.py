"""自动化涂白 / 生成式准备（本地客户端后端）。

给「自动化」步骤提供页面级与批量入口：为范围内图片页生成 **Safe + hybrid 两套涂白缓存**、
按需生成 **生成式层**，并确保该页 `whiten-state` 能让后续 PSD 导出读到全部已有层
（Safe 逐框层 + hybrid 整泡/仅文字层 + 生成式层）。

路由（`/local/v1` 前缀由 app.py include_router 加）：
```
POST /automation/whiten/page                 单页：Safe+hybrid 缓存 / 生成式 / state
POST /automation/whiten/prepare              批量：按 file_ids（null=全部页，页序）逐页执行；
                                             `async=true` → 202 + job（后台线程），否则同步返回完整结果
GET  /automation/whiten/prepare/jobs/{id}    job 进度 / 结果（含已完成页的完整 page 结果）
GET  /automation/whiten/prepare/jobs         job 列表（?project_id=&limit=）
POST /automation/whiten/prepare/jobs/{id}/cancel  取消（queued 立即；running 当前页结束后停）
```

设计要点
--------
- **复用现有实现**：缓存计算直接调用 `export_browser._run_node`（psd-studio Safe/hybrid CLI，
  含 key/manifest 校验、缓存命中复用、原子写）；生成式直接调用
  `whiten_generative.generate_targets`；hybrid 层读取复用 `psd_export._collect_hybrid_layers`。
- **两套缓存都生成**：`auto_whiten=true` 时分别以 `preview='safe'` 和 `preview='hybrid'` 调
  `_run_node(mode='page')`。Safe 使用 `export_options` 的涂白参数；hybrid 用现有的
  「全部 labels」默认（忽略 Safe-only 选项与 autoWhitenGroups）。两项独立：Safe/hybrid 一项失败
  不影响另一项，也不影响生成式。
- **autoWhiten 开关**：自动化里勾选「自动涂白」就是明确要求生成/准备涂白层，所以即使
  `export_options.autoWhiten=false`，本模块也会为缓存计算强制 `autoWhiten=true`（其它涂白参数
  原样保留）。生成出的 Safe 缓存 key 与导出时（state 模式下 autoWhiten=false 走 stateOnlyCache）
  使用的 key 一致——key 本身不含 autoWhiten。若导出 `whitenAlgorithm='hybrid'`，Safe 缓存按
  bubble 计算（与 psd-studio state 模式一致），hybrid 缓存独立生成。
- **生成式模式**（`generative`）：
  * `off`：不生成；
  * `auto`：沿用现有自动候选（`suggest_candidates`：当前页没有确定性 Safe 层的框），
    高置信自动生成、低置信进入 `needs_confirm` 跳过（`auto=True`）；
  * `all`：对当前页**全部目标框**生成（含已有 Safe 层的框；低置信也生成，即 `confirm=True`）；
  * `llm`：未实现，直接 422 `GENERATIVE_TARGET_MODE_UNSUPPORTED`（不会静默当成 auto）。
  超过单次 96 目标 / 64 窗口限制时自动按目标二分重试（已生成的层会被下一次调用当作缓存复用），
  仍失败才记入 errors。
- **whiten-state**：
  * 无 state → 创建最小合法 state（version=1、categories 五类全 true、master=true、
    layers 列出全部已有层 id 且 visible=true、orderByTarget={}）；
  * 已有 state（同原图 sha）→ 保留 layers/visible/order/orderByTarget/categories/master/
    deletedLayers 及未知字段，只补缺失层 id（`{"visible": true}`，不写 order、不改
    orderByTarget，让 psd-studio 按默认优先级插入）；分类缺项补 true、master 缺省补 true；
    **不复活** `deletedLayers` 里的层、不把用户隐藏的层改成可见；
  * 已有 state 的原图 sha 与当前页不一致（stale）/损坏 → 按当前页重建（旧可见性/删除设置不沿用），
    返回 warning；无层可写且无可用 state → 不写 state（`state.action='skipped'`）。
  * 写盘复用 `whiten_layers.write_whiten_state`（信封 + 原子写，带当前 file_name/image_sha256）。
- **失败降级**：鉴权/参数/项目不存在等请求级错误 → 4xx ApiError；单页内 Safe/hybrid/生成式/state
  任一阶段失败只记录 `errors[]`（含 stage/code/message），其余阶段继续，接口仍 200（page）并在
  批量里逐页返回；`status` 为 `ok` / `partial` / `error` / `skipped`。生成式模型缺失时 Safe/hybrid
  与 state 仍会完成（state 仍会写入已有层 id）。

响应契约（摘要；字段只增不减）
------------------------------
page 响应：
```
{ok, status, project_id, file_id, file_name, image_sha256, auto_whiten, generative_mode, force,
 safe: {ok, stage, requested, key, cache_hit, layers_count, warnings, error, ...} | null,
 hybrid: {...同上, preview_algorithm:'hybrid'} | null,
 generative: {ok, stage, requested, mode, targets, candidates, generated:[id], cached:[id],
              needs_confirm:[...], confirm_required, skipped_targets:[...], layers_count,
              model, chunks, windows, inference_ms, elapsed_ms, warnings, error, errors} | null,
 layers: {safe:[id], hybrid:[id], generative:[id], total},
 state: {action:'created'|'updated'|'unchanged'|'skipped'|'error', created, updated, path,
         layers_count, added_layer_ids, kept_deleted_layer_ids, kept_hidden_layer_ids,
         categories, master, stale_replaced, disabled_categories, error},
 warnings:[str], errors:[{stage, code, message[, ...]}]}
```
批量响应：`{ok, project_id, auto_whiten, generative_mode, force, total, done, pages:[page...],
counts:{pages, pages_ok, pages_partial, pages_error, pages_skipped, safe, hybrid, safe_hybrid,
generative, generated_layers, cache_hits, state_created, state_updated, errors, warnings},
warnings:[str]}`；`done == total`（同步）或 job 的已完成页数；`ok = 所有页 status ∈ {ok,skipped}`。
job：`{job_id, id, status:'queued'|'running'|'done'|'failed'|'cancelled', ok:null|bool, project_id,
total, done, current, created_at, started_at, finished_at, request, pages, counts, warnings, errors,
status_url}`；轮询 `status_url` 直到 `status` 不再为 queued/running。
"""
from __future__ import annotations

import copy
import queue
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from .. import psd_export, whiten_generative, whiten_layers
from ..db import Database
from ..errors import ApiError
from ..ids import new_ulid
from ..models import API_PREFIX
from ..storage import StorageManager
from . import export_browser
from .deps import get_db, get_storage, require_project

router = APIRouter(prefix="/automation/whiten", tags=["automation-whiten"])

_GENERATIVE_MODES = ("off", "auto", "all")
#: 单次 generate_targets 的目标/窗口上限（whiten_generative.MAX_TARGETS / MAX_WINDOWS）；
#: 自动化分批时用它做初始块大小（≤ MAX_TARGETS，留出拆分空间）。
_GENERATIVE_CHUNK_SIZE = 48
_GENERATIVE_SPLIT_CODES = frozenset({"GENERATIVE_TOO_MANY_TARGETS", "GENERATIVE_TOO_MANY_WINDOWS"})
_MAX_BATCH_FILES = 2000
_MAX_JOBS = 20
_JOB_PREFIX = "awjob_"
#: 单页最大目标数保护（生成式单次上限 96；自动化 all 模式会分批，这里只防异常超大页面）。
_MAX_PAGE_TARGETS = 2000


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------


class _WhitenRunIn(BaseModel):
    """page / prepare 共享参数（camelCase 别名兼容前端）。"""

    model_config = ConfigDict(populate_by_name=True)

    project_id: str | None = None
    export_options: dict[str, Any] | None = None
    auto_whiten: bool = Field(
        True, validation_alias=AliasChoices("auto_whiten", "autoWhiten")
    )
    generative: str | None = Field(
        "off",
        validation_alias=AliasChoices("generative", "generative_mode", "generativeMode"),
    )
    force: bool = False


class AutomationWhitenPageIn(_WhitenRunIn):
    file_id: str | None = None


class AutomationWhitenPrepareIn(_WhitenRunIn):
    file_ids: list[str] | None = Field(
        None, validation_alias=AliasChoices("file_ids", "fileIds")
    )
    #: true → 202 + job（后台线程），false/缺省 → 同步返回完整结果。
    async_: bool = Field(
        False, validation_alias=AliasChoices("async", "async_mode", "asyncMode")
    )


# ---------------------------------------------------------------------------
# 参数校验 / 目标模式
# ---------------------------------------------------------------------------


def _page_ids(payload: AutomationWhitenPageIn) -> tuple[str, str]:
    pid = str(payload.project_id or "").strip()
    fid = str(payload.file_id or "").strip()
    if not pid or not fid:
        raise ApiError(
            422, "AUTOMATION_WHITEN_IDS_REQUIRED", "需要 project_id 与 file_id"
        )
    return pid, fid


def _validate_export_options(
    export_options: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """提前用 psd_export 归一化校验（非法值在跑任何 Node/生成式前 422）。"""
    if export_options is not None and not isinstance(export_options, Mapping):
        raise ApiError(422, "EXPORT_OPTIONS_INVALID", "export_options 必须是 JSON 对象")
    try:
        psd_export.normalize_psd_export_options(export_options)
    except psd_export.PsdExportError as exc:
        raise ApiError(422, exc.code, exc.message) from exc
    return dict(export_options) if isinstance(export_options, Mapping) else None


def _resolve_generative_mode(raw: Any) -> str:
    """`off|auto|all`；`llm` 明确未实现；其它值 422（绝不静默降级）。"""
    if raw is None:
        return "off"
    if isinstance(raw, bool):
        raise ApiError(
            422,
            "GENERATIVE_TARGET_MODE_INVALID",
            f"生成式目标模式需要字符串 off|auto|all，收到布尔值 {raw!r}",
        )
    text = str(raw).strip().lower()
    if text == "":
        return "off"
    if text in ("off", "none", "false", "0"):
        return "off"
    if text == "auto":
        return "auto"
    if text == "all":
        return "all"
    if text in ("llm", "ai", "model"):
        raise ApiError(
            422,
            "GENERATIVE_TARGET_MODE_UNSUPPORTED",
            "生成式目标模式 llm 尚未实现；当前仅支持 off|auto|all（auto=自动候选，all=全部目标框）",
        )
    raise ApiError(
        422,
        "GENERATIVE_TARGET_MODE_INVALID",
        f"生成式目标模式无效：{raw!r}（仅支持 off|auto|all）",
    )


def _force_auto_whiten(options: Mapping[str, Any] | None) -> dict[str, Any]:
    """缓存计算用：强制 autoWhiten=true（保留其它涂白参数；别名/大小写归一）。"""
    raw = dict(options) if isinstance(options, Mapping) else {}
    for key in list(raw.keys()):
        if str(key).replace("_", "").replace("-", "").lower() == "autowhiten":
            raw.pop(key)
    raw["autoWhiten"] = True
    return raw


def _stage_error(stage: str, code: str, message: str, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"stage": stage, "code": code, "message": message}
    out.update(extra)
    return out


# ---------------------------------------------------------------------------
# 缓存阶段（Safe / hybrid）
# ---------------------------------------------------------------------------


def _run_cache_stage(
    db: Database,
    storage: StorageManager,
    pid: str,
    fid: str,
    export_options: Mapping[str, Any] | None,
    *,
    preview: str,
    force: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """调用现有 `_run_node(mode='page')`，把异常收敛成 stage 结果（不向外抛）。"""
    try:
        data, _meta = export_browser._run_node(
            db, storage, pid, fid, export_options, mode="page", force=force, preview=preview
        )
    except ApiError as exc:
        return None, {
            "ok": False,
            "stage": preview,
            "requested": True,
            "key": None,
            "cache_hit": False,
            "status": None,
            "layers_count": 0,
            "warnings": [],
            "error": _stage_error(preview, exc.code, exc.message),
        }
    except Exception as exc:  # noqa: BLE001 - 单阶段失败不能拖垮整页/整批
        return None, {
            "ok": False,
            "stage": preview,
            "requested": True,
            "key": None,
            "cache_hit": False,
            "status": None,
            "layers_count": 0,
            "warnings": [],
            "error": _stage_error(
                preview,
                "WHITEN_STAGE_FAILED",
                f"{preview} 涂白阶段异常：{type(exc).__name__}: {str(exc)[:500]}",
            ),
        }
    manifest = data.get("manifest") if isinstance(data.get("manifest"), Mapping) else None
    warnings: list[str] = []
    for item in list(data.get("warnings") or []) + list(
        (manifest or {}).get("warnings") or []
    ):
        text = str(item or "").strip()
        if text and text not in warnings:
            warnings.append(text)
    key = str(data.get("key") or (manifest or {}).get("key") or "").strip() or None
    layers_count = int(
        data.get("layersCount")
        or len((manifest or {}).get("layers") or [])
        or 0
    )
    summary: dict[str, Any] = {
        "ok": True,
        "stage": preview,
        "requested": True,
        "key": key,
        "cache_hit": bool(data.get("cacheHit", data.get("cache_hit", False))),
        "status": str(data.get("status") or ("ready" if manifest is not None else "none")),
        "layers_count": layers_count,
        "warnings": warnings,
        "error": None,
    }
    if preview == "hybrid":
        summary["preview_algorithm"] = "hybrid"
    else:
        summary["preview_algorithm"] = "safe"
    return dict(manifest) if manifest is not None else None, summary


# ---------------------------------------------------------------------------
# 生成式阶段
# ---------------------------------------------------------------------------


def _generate_chunked(
    *,
    storage_root: Any,
    project_id: str,
    file_id: str,
    file_name: str,
    image_path: str,
    image_sha256: str,
    targets: Sequence[Mapping[str, Any]],
    confirm: bool,
    auto: bool,
    force: bool,
    support_layers: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按目标分批调用 `generate_targets`；超限时二分重试，返回 (results, errors)。"""
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    aborted = False

    def call(chunk: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        return whiten_generative.generate_targets(
            storage_root=storage_root,
            project_id=project_id,
            file_id=file_id,
            file_name=file_name,
            image_path=image_path,
            image_sha256=image_sha256,
            targets=chunk,
            confirm=confirm,
            auto=auto,
            force=force,
            dilate=None,
            data_dir=storage_root,
            support_layers=support_layers,
        )

    def visit(chunk: list[Mapping[str, Any]]) -> None:
        nonlocal aborted
        if aborted or not chunk:
            return
        try:
            results.append(call(chunk))
            return
        except whiten_generative.GenerativeError as exc:
            if exc.code in _GENERATIVE_SPLIT_CODES and len(chunk) > 1:
                mid = len(chunk) // 2
                visit(chunk[:mid])
                visit(chunk[mid:])
                return
            errors.append(
                _stage_error("generative", exc.code, exc.message, **getattr(exc, "extra", {}))
            )
            # 模型缺失/推理失败等非容量类错误：后续块无需再试。
            if exc.code not in _GENERATIVE_SPLIT_CODES:
                aborted = True
        except Exception as exc:  # noqa: BLE001
            errors.append(
                _stage_error(
                    "generative",
                    "GENERATIVE_FAILED",
                    f"生成式阶段异常：{type(exc).__name__}: {str(exc)[:500]}",
                )
            )
            aborted = True

    target_list = list(targets)
    if len(target_list) <= _GENERATIVE_CHUNK_SIZE:
        visit(target_list)
    else:
        for start in range(0, len(target_list), _GENERATIVE_CHUNK_SIZE):
            visit(target_list[start : start + _GENERATIVE_CHUNK_SIZE])
    return results, errors


def _run_generative_stage(
    storage: StorageManager,
    pid: str,
    fid: str,
    page: dict[str, Any],
    *,
    mode: str,
    force: bool,
) -> dict[str, Any]:
    """`generative=auto|all` 的选择/生成逻辑（异常收敛为 errors，不向外抛）。"""
    stage_warnings: list[str] = []

    def base_summary() -> dict[str, Any]:
        return {
            "ok": True,
            "stage": "generative",
            "requested": True,
            "mode": mode,
            "targets": 0,
            "candidates": 0,
            "generated": [],
            "cached": [],
            "needs_confirm": [],
            "confirm_required": False,
            "skipped_targets": [],
            "layers_count": 0,
            "model": None,
            "chunks": 0,
            "windows": 0,
            "inference_ms": 0,
            "elapsed_ms": 0,
            "warnings": stage_warnings,
            "error": None,
            "errors": [],
        }

    def fail(code: str, message: str, **extra: Any) -> dict[str, Any]:
        summary = base_summary()
        err = _stage_error("generative", code, message, **extra)
        summary.update({"ok": False, "error": err, "errors": [err]})
        return summary

    width = int(page.get("width") or 0)
    height = int(page.get("height") or 0)
    if not width or not height:
        try:
            width, height = whiten_generative.image_size(page["imagePath"])
        except Exception as exc:  # noqa: BLE001
            return fail(
                "GENERATIVE_IMAGE_FAILED", f"读取页面原图尺寸失败：{exc}"
            )
    width = int(width)
    height = int(height)
    labels = page.get("labels") or []
    all_targets = whiten_generative.page_targets(labels, width, height)
    if len(all_targets) > _MAX_PAGE_TARGETS:
        return fail(
            "GENERATIVE_TOO_MANY_TARGETS",
            f"当前页有 {len(all_targets)} 个目标框，超过自动化上限 {_MAX_PAGE_TARGETS}",
        )

    candidates: list[dict[str, Any]] = []
    if mode == "auto":
        safe_manifest = export_browser._safe_manifest_for_page(
            storage, pid, fid, str(page.get("imageSha256") or "")
        )
        candidates = whiten_generative.suggest_candidates(all_targets, safe_manifest)
        raw_targets: list[dict[str, Any]] = [
            {"label_key": c["label_key"], "index": c["index"]} for c in candidates
        ]
        auto, confirm = True, False
    else:
        raw_targets = [
            {"label_key": t["label_key"], "index": t["index"]} for t in all_targets
        ]
        auto, confirm = False, True

    resolved, invalid = whiten_generative.resolve_targets(
        all_targets, raw_targets, width=width, height=height
    )
    # 始终读取现有生成式 manifest（供 layers_count / 已有层统计；无生成也不报错）。
    def existing_layers() -> list[dict[str, Any]]:
        try:
            manifest = whiten_layers.read_generative_manifest(
                storage.root, pid, fid, expected_image_sha=str(page.get("imageSha256") or "")
            )
        except Exception:  # noqa: BLE001
            return []
        return list((manifest or {}).get("layers") or [])

    if not resolved:
        summary = base_summary()
        summary["skipped_targets"] = list(invalid)
        summary["layers_count"] = len(existing_layers())
        if mode == "auto":
            stage_warnings.append("没有自动候选目标（所有框都已有确定性 Safe 层，或页面没有目标框）")
        else:
            stage_warnings.append("页面没有可生成的目标框")
        return summary

    target_keys = {
        str(target.get("label_key") or "")
        for target in resolved
        if target.get("label_key")
    }
    try:
        support_layers = export_browser._generative_support_layers(
            storage, pid, fid, str(page.get("imageSha256") or ""), target_keys
        )
    except Exception as exc:  # noqa: BLE001 - 支撑域读取失败只降级，不阻断生成
        support_layers = []
        stage_warnings.append(f"生成掩膜支撑层读取失败（按无支撑继续）：{type(exc).__name__}: {exc}")

    results, errors = _generate_chunked(
        storage_root=storage.root,
        project_id=pid,
        file_id=fid,
        file_name=str(page.get("name") or ""),
        image_path=str(page.get("imagePath") or ""),
        image_sha256=str(page.get("imageSha256") or ""),
        targets=resolved,
        confirm=confirm,
        auto=auto,
        force=force,
        support_layers=support_layers,
    )

    summary = base_summary()
    summary["targets"] = len(resolved)
    summary["candidates"] = len(candidates) if mode == "auto" else 0
    generated: list[str] = []
    cached: list[str] = []
    needs_confirm: list[dict[str, Any]] = []
    skipped_targets: list[dict[str, Any]] = list(invalid)
    windows = 0
    inference_ms = 0
    elapsed_ms = 0
    model: Any = None
    for result in results:
        generated.extend(str(x) for x in (result.get("generated") or []))
        cached.extend(str(x) for x in (result.get("cached") or []))
        needs_confirm.extend(list(result.get("needs_confirm") or []))
        skipped_targets.extend(list(result.get("skipped") or []))
        windows += int(result.get("windows") or 0)
        inference_ms += int(result.get("inference_ms") or 0)
        elapsed_ms += int(result.get("elapsed_ms") or 0)
        if result.get("model"):
            model = result.get("model")
    summary.update(
        {
            "generated": generated,
            "cached": cached,
            "needs_confirm": needs_confirm,
            "confirm_required": bool(needs_confirm),
            "skipped_targets": skipped_targets,
            "layers_count": len(existing_layers()),
            "model": model,
            "chunks": len(results),
            "windows": windows,
            "inference_ms": inference_ms,
            "elapsed_ms": elapsed_ms,
        }
    )
    if errors:
        summary["ok"] = False
        summary["errors"] = errors
        summary["error"] = errors[0]
    return summary


# ---------------------------------------------------------------------------
# 图层收集 / whiten-state 合并
# ---------------------------------------------------------------------------


def _collect_layers(
    storage: StorageManager,
    pid: str,
    fid: str,
    page: dict[str, Any],
    *,
    safe_manifest: Mapping[str, Any] | None,
    include_hybrid_warnings: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """收集当前页可用的 Safe / hybrid / 生成式层记录（供 state 增补与响应摘要）。"""
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    warnings: list[str] = []
    sha = str(page.get("imageSha256") or "")

    def add(lid: str, source: str, target: str, category: str) -> None:
        lid = str(lid or "").strip()
        if not lid or lid in seen:
            return
        seen.add(lid)
        records.append(
            {
                "id": lid,
                "source": source,
                "target_label_key": str(target or ""),
                "category": str(category or "bubble"),
            }
        )

    # ---- Safe：本次生成的 manifest 优先；否则取该页最新同图 Safe 缓存（尽力而为）----
    manifest: Mapping[str, Any] | None = safe_manifest or None
    if not isinstance(manifest, Mapping):
        manifest = export_browser._safe_manifest_for_page(storage, pid, fid, sha)
    if isinstance(manifest, Mapping) and (manifest.get("image") or {}).get("sha256") == sha:
        key = str(manifest.get("key") or "")
        cache_dir = export_browser._cache_root(storage) / key
        if export_browser._KEY_RE.match(key):
            for box in manifest.get("boxes") or []:
                if not isinstance(box, Mapping):
                    continue
                label_key = str(box.get("label_key") or "").strip()
                rel = box.get("layer")
                if not label_key or not whiten_layers.is_layer_rel_path(rel):
                    continue
                if not (cache_dir / str(rel)).is_file():
                    continue
                category = whiten_layers.layer_category(box) or "bubble"
                add(f"safe:{label_key}", "safe", label_key, category)

    # ---- hybrid：与 psd_export 完全同源（取最新且原图 sha 匹配的 hybrid 缓存）----
    try:
        hybrid_layers, hybrid_warnings, _hybrid_key = psd_export._collect_hybrid_layers(
            project_id=pid,
            file_id=fid,
            page_name=str(page.get("name") or fid),
            page_sha=sha,
            hybrid_dir=whiten_layers.hybrid_cache_root(storage.root),
        )
    except Exception as exc:  # noqa: BLE001 - 读取失败只降级
        hybrid_layers = []
        hybrid_warnings = []
        if include_hybrid_warnings:
            warnings.append(f"hybrid 层读取失败：{type(exc).__name__}: {exc}")
    else:
        if include_hybrid_warnings:
            for item in hybrid_warnings:
                text = str(item or "").strip()
                if text and text not in warnings:
                    warnings.append(text)
    for layer in hybrid_layers:
        if not isinstance(layer, Mapping):
            continue
        lid = str(layer.get("id") or "").strip()
        target = str(layer.get("target_label_key") or layer.get("label_key") or "").strip()
        category = str(layer.get("category") or "bubble")
        if lid:
            add(lid, "hybrid", target, category)

    # ---- 生成式：当前页有效 manifest（含之前已生成、本次未重新生成的层）----
    try:
        gen_manifest = whiten_layers.read_generative_manifest(
            storage.root, pid, fid, expected_image_sha=sha
        )
    except Exception:  # noqa: BLE001
        gen_manifest = None
    if gen_manifest:
        page_dir = whiten_layers.generative_page_dir(storage.root, pid, fid)
        for layer in gen_manifest.get("layers") or []:
            if not isinstance(layer, Mapping):
                continue
            lid = str(layer.get("id") or "").strip()
            rel = layer.get("path")
            if not lid or whiten_layers.resolve_layer_file(page_dir, rel) is None:
                continue
            target = str(
                layer.get("target_label_key") or layer.get("label_key") or ""
            ).strip()
            if not target and lid.startswith("gen:"):
                target = lid[4:].split(":", 1)[0]
            add(lid, "generative", target, "generative")
    return records, warnings


def _update_state(
    storage: StorageManager,
    pid: str,
    fid: str,
    page: dict[str, Any],
    records: Sequence[Mapping[str, Any]],
    *,
    warnings: list[str],
    errors: list[dict[str, Any]],
) -> dict[str, Any]:
    """读取/合并/写盘 whiten-state；保留用户设置，补缺失层 id。"""
    current_sha = str(page.get("imageSha256") or "")
    path = whiten_layers.state_file(storage.root, pid, fid)
    existing_env = whiten_layers.read_whiten_state(storage.root, pid, fid)
    report_template: dict[str, Any] = {
        "action": "skipped",
        "created": False,
        "updated": False,
        "path": None,
        "layers_count": 0,
        "added_layer_ids": [],
        "kept_deleted_layer_ids": [],
        "kept_hidden_layer_ids": [],
        "categories": None,
        "master": None,
        "stale_replaced": False,
        "disabled_categories": {},
        "error": None,
    }
    existing_state: dict[str, Any] | None = None
    env_sha = ""
    stale_replaced = False
    if isinstance(existing_env, Mapping):
        env_sha = str(existing_env.get("image_sha256") or "")
        candidate = existing_env.get("state")
        if env_sha and current_sha and env_sha != current_sha:
            stale_replaced = True
            warnings.append(
                "whiten-state 的原图 sha256 与当前页不一致（stale），已按当前页重建（旧 visible/deleted 设置不沿用）"
            )
        elif isinstance(candidate, Mapping):
            existing_state = dict(candidate)
        elif path.is_file():
            warnings.append("已有 whiten-state 缺少 state 对象，将按当前页重建")
    elif path.is_file():
        warnings.append("已有 whiten-state 无法解析，将按当前页重建")

    layer_ids = [str(r.get("id") or "") for r in records if r.get("id")]
    if existing_state is None and not layer_ids:
        report_template["stale_replaced"] = stale_replaced
        report_template["reason"] = "no_existing_state_and_no_layers"
        return report_template

    merged, report = whiten_layers.prepare_whiten_state(existing_state, layer_ids)
    changed = existing_state is None or merged != existing_state
    sha_changed = existing_env is not None and existing_state is not None and env_sha != current_sha
    report_template.update(
        {
            "layers_count": len(merged.get("layers") or {}),
            "added_layer_ids": list(report.get("added_layer_ids") or []),
            "kept_deleted_layer_ids": list(report.get("kept_deleted_layer_ids") or []),
            "kept_hidden_layer_ids": list(report.get("kept_hidden_layer_ids") or []),
            "restored_layer_ids": list(report.get("restored_layer_ids") or []),
            "categories": dict(merged.get("categories") or {}),
            "master": merged.get("master"),
            "stale_replaced": stale_replaced,
        }
    )
    if changed or sha_changed:
        try:
            whiten_layers.write_whiten_state(
                storage.root,
                pid,
                fid,
                merged,
                file_name=str(page.get("name") or ""),
                image_sha256=current_sha,
            )
        except (OSError, ValueError) as exc:
            err = _stage_error("state", "WHITEN_STATE_WRITE_FAILED", f"写入 whiten-state 失败：{exc}")
            errors.append(err)
            report_template.update(
                {"action": "error", "path": str(path), "error": err}
            )
        else:
            action = "created" if existing_state is None else "updated"
            report_template.update(
                {"action": action, "created": action == "created", "updated": action == "updated", "path": str(path)}
            )
    else:
        report_template.update({"action": "unchanged", "path": str(path)})

    deleted_ids = set(report_template["kept_deleted_layer_ids"])
    if deleted_ids:
        warnings.append(
            f"{len(deleted_ids)} 个图层处于用户删除状态（deletedLayers），自动化未复活；如需导出请在导出浏览中恢复"
        )
    disabled: dict[str, int] = {}
    categories = merged.get("categories") or {}
    for rec in records:
        if str(rec.get("id") or "") in deleted_ids:
            continue
        category = str(rec.get("category") or "bubble")
        if categories.get(category) is False:
            disabled[category] = disabled.get(category, 0) + 1
    if disabled:
        detail = "、".join(f"{key}×{count}" for key, count in sorted(disabled.items()))
        warnings.append(
            f"whiten-state 分类已关闭（{detail}），对应图层不会进入 PSD 导出（保留用户设置）"
        )
    report_template["disabled_categories"] = disabled
    return report_template


# ---------------------------------------------------------------------------
# 单页主流程
# ---------------------------------------------------------------------------


def _empty_stage(stage: str) -> dict[str, Any]:
    return {
        "ok": True,
        "stage": stage,
        "requested": False,
        "key": None,
        "cache_hit": False,
        "status": None,
        "layers_count": 0,
        "warnings": [],
        "error": None,
    }


def _prepare_page_core(
    db: Database,
    storage: StorageManager,
    pid: str,
    fid: str,
    *,
    export_options: Mapping[str, Any] | None,
    auto_whiten: bool,
    generative_mode: str,
    force: bool,
) -> dict[str, Any]:
    """单页：生成缓存/图层、合并 state；阶段失败记入 errors 不抛出。"""
    page = export_browser._page(db, storage, pid, fid)
    result: dict[str, Any] = {
        "ok": False,
        "status": "error",
        "project_id": pid,
        "file_id": fid,
        "file_name": str(page.get("name") or ""),
        "image_sha256": str(page.get("imageSha256") or ""),
        "auto_whiten": bool(auto_whiten),
        "generative_mode": generative_mode,
        "force": bool(force),
        "safe": None,
        "hybrid": None,
        "generative": None,
        "layers": {"safe": [], "hybrid": [], "generative": [], "total": 0},
        "state": {"action": "skipped", "reason": "nothing_requested"},
        "warnings": [],
        "errors": [],
    }
    warnings: list[str] = []
    errors: list[dict[str, Any]] = []

    if not auto_whiten and generative_mode == "off":
        result.update({"ok": True, "status": "skipped"})
        return result

    safe_manifest: dict[str, Any] | None = None
    hybrid_manifest: dict[str, Any] | None = None
    if auto_whiten:
        cache_options = _force_auto_whiten(export_options)
        safe_manifest, safe_summary = _run_cache_stage(
            db, storage, pid, fid, cache_options, preview="safe", force=force
        )
        hybrid_manifest, hybrid_summary = _run_cache_stage(
            db, storage, pid, fid, cache_options, preview="hybrid", force=force
        )
        result["safe"] = safe_summary
        result["hybrid"] = hybrid_summary
        if not safe_summary.get("ok") and safe_summary.get("error"):
            errors.append(dict(safe_summary["error"]))
        if not hybrid_summary.get("ok") and hybrid_summary.get("error"):
            errors.append(dict(hybrid_summary["error"]))
        warnings.extend(str(w) for w in (safe_summary.get("warnings") or []))
        warnings.extend(str(w) for w in (hybrid_summary.get("warnings") or []))
    else:
        result["safe"] = _empty_stage("safe")
        result["hybrid"] = _empty_stage("hybrid")

    if generative_mode != "off":
        gen_summary = _run_generative_stage(
            storage, pid, fid, page, mode=generative_mode, force=force
        )
        result["generative"] = gen_summary
        errors.extend(list(gen_summary.get("errors") or []))
        warnings.extend(str(w) for w in (gen_summary.get("warnings") or []))
    else:
        result["generative"] = {
            "ok": True,
            "stage": "generative",
            "requested": False,
            "mode": "off",
            "targets": 0,
            "candidates": 0,
            "generated": [],
            "cached": [],
            "needs_confirm": [],
            "confirm_required": False,
            "skipped_targets": [],
            "layers_count": 0,
            "model": None,
            "chunks": 0,
            "windows": 0,
            "inference_ms": 0,
            "elapsed_ms": 0,
            "warnings": [],
            "error": None,
            "errors": [],
        }

    # 收集全部可用层（包括之前已有、本次未重算的层），并补进 state。
    records, layer_warnings = _collect_layers(
        storage,
        pid,
        fid,
        page,
        safe_manifest=safe_manifest if isinstance(safe_manifest, Mapping) else None,
        include_hybrid_warnings=bool(auto_whiten),
    )
    warnings.extend(layer_warnings)
    _ = hybrid_manifest  # 仅保留形状；hybrid 层 id 以 psd_export 同源读取为准

    state_report = _update_state(
        storage, pid, fid, page, records, warnings=warnings, errors=errors
    )
    result["state"] = state_report

    grouped: dict[str, list[str]] = {"safe": [], "hybrid": [], "generative": []}
    for rec in records:
        grouped.setdefault(str(rec.get("source") or ""), []).append(str(rec.get("id") or ""))
    result["layers"] = {
        "safe": grouped.get("safe", []),
        "hybrid": grouped.get("hybrid", []),
        "generative": grouped.get("generative", []),
        "total": len(records),
    }

    # 聚合 warnings（去重，保持顺序）
    deduped: list[str] = []
    for item in warnings:
        text = str(item or "").strip()
        if text and text not in deduped:
            deduped.append(text)
    result["warnings"] = deduped
    result["errors"] = errors

    stages: list[dict[str, Any]] = []
    if auto_whiten:
        stages.append(result["safe"] or {})
        stages.append(result["hybrid"] or {})
    if generative_mode != "off":
        stages.append(result["generative"] or {})
    ok_stages = sum(1 for stage in stages if stage.get("ok"))
    if errors:
        status = "partial" if ok_stages > 0 else "error"
    else:
        status = "ok"
    result["status"] = status
    result["ok"] = status in ("ok", "skipped")
    return result


def _page_error_result(
    pid: str,
    fid: str,
    *,
    auto_whiten: bool,
    generative_mode: str,
    force: bool,
    error: Mapping[str, Any],
) -> dict[str, Any]:
    """页面级失败（文件不存在/不属于项目/非图片等）的批量结果（不拖垮整批）。"""
    return {
        "ok": False,
        "status": "error",
        "project_id": pid,
        "file_id": fid,
        "file_name": "",
        "image_sha256": "",
        "auto_whiten": bool(auto_whiten),
        "generative_mode": generative_mode,
        "force": bool(force),
        "safe": None,
        "hybrid": None,
        "generative": None,
        "layers": {"safe": [], "hybrid": [], "generative": [], "total": 0},
        "state": {"action": "skipped", "reason": "page_invalid"},
        "warnings": [],
        "errors": [dict(error)],
    }


def _resolve_page_file_ids(
    db: Database, pid: str, file_ids: Sequence[str] | None
) -> tuple[list[str], list[str]]:
    """null/缺省 = 项目全部图片（页序）；显式数组 = 按其顺序（重复项去重）。"""
    warnings: list[str] = []
    if file_ids is None:
        rows = db.query_all(
            "SELECT fid FROM file WHERE pid = ? AND type = ? "
            "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
            (pid, 2),
        )
        return [str(row["fid"]) for row in rows], warnings
    if len(file_ids) == 0:
        raise ApiError(
            422,
            "AUTOMATION_WHITEN_FILE_IDS_EMPTY",
            "file_ids 为空：至少选择一页（不传或 null 表示项目全部图片页）",
        )
    if len(file_ids) > _MAX_BATCH_FILES:
        raise ApiError(
            422,
            "AUTOMATION_WHITEN_TOO_MANY_FILES",
            f"单次最多处理 {_MAX_BATCH_FILES} 页（收到 {len(file_ids)}）",
        )
    out: list[str] = []
    seen: set[str] = set()
    for raw in file_ids:
        fid = str(raw or "").strip()
        if not fid:
            raise ApiError(
                422, "AUTOMATION_WHITEN_FILE_ID_INVALID", "file_ids 里包含空/非法 id"
            )
        if fid in seen:
            warnings.append(f"file_ids 重复，已忽略重复项：{fid}")
            continue
        seen.add(fid)
        out.append(fid)
    return out, warnings


def _page_counts(pages: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {
        "pages": len(pages),
        "pages_ok": 0,
        "pages_partial": 0,
        "pages_error": 0,
        "pages_skipped": 0,
        "safe": 0,
        "hybrid": 0,
        "safe_hybrid": 0,
        "generative": 0,
        "generated_layers": 0,
        "cache_hits": 0,
        "state_created": 0,
        "state_updated": 0,
        "errors": 0,
        "warnings": 0,
    }
    for page in pages:
        status = str(page.get("status") or "error")
        key = f"pages_{status}"
        if key in counts:
            counts[key] += 1
        safe = page.get("safe") if isinstance(page.get("safe"), Mapping) else {}
        hybrid = page.get("hybrid") if isinstance(page.get("hybrid"), Mapping) else {}
        safe_ready = bool(safe.get("ok") and safe.get("key"))
        hybrid_ready = bool(hybrid.get("ok") and hybrid.get("key"))
        if safe_ready:
            counts["safe"] += 1
        if hybrid_ready:
            counts["hybrid"] += 1
        if safe_ready and hybrid_ready:
            counts["safe_hybrid"] += 1
        generative = page.get("generative") if isinstance(page.get("generative"), Mapping) else {}
        if str(page.get("generative_mode") or "off") != "off" and generative.get("ok"):
            counts["generative"] += 1
        counts["generated_layers"] += len(generative.get("generated") or [])
        for stage in (safe, hybrid):
            if stage.get("cache_hit"):
                counts["cache_hits"] += 1
        state = page.get("state") if isinstance(page.get("state"), Mapping) else {}
        if state.get("action") == "created":
            counts["state_created"] += 1
        elif state.get("action") == "updated":
            counts["state_updated"] += 1
        counts["errors"] += len(page.get("errors") or [])
        counts["warnings"] += len(page.get("warnings") or [])
    return counts


def _run_prepare(
    db: Database,
    storage: StorageManager,
    pid: str,
    file_ids: Sequence[str],
    *,
    export_options: Mapping[str, Any] | None,
    auto_whiten: bool,
    generative_mode: str,
    force: bool,
    extra_warnings: Sequence[str] = (),
) -> dict[str, Any]:
    """同步批量：逐页执行并汇总；任一页失败不影响其它页。"""
    pages: list[dict[str, Any]] = []
    for fid in file_ids:
        try:
            page_result = _prepare_page_core(
                db,
                storage,
                pid,
                fid,
                export_options=export_options,
                auto_whiten=auto_whiten,
                generative_mode=generative_mode,
                force=force,
            )
        except ApiError as exc:
            page_result = _page_error_result(
                pid,
                fid,
                auto_whiten=auto_whiten,
                generative_mode=generative_mode,
                force=force,
                error=_stage_error("page", exc.code, exc.message),
            )
        except Exception as exc:  # noqa: BLE001 - 单页异常不能拖垮整个项目
            page_result = _page_error_result(
                pid,
                fid,
                auto_whiten=auto_whiten,
                generative_mode=generative_mode,
                force=force,
                error=_stage_error(
                    "page",
                    "AUTOMATION_WHITEN_PAGE_FAILED",
                    f"页面处理异常：{type(exc).__name__}: {str(exc)[:500]}",
                ),
            )
        pages.append(page_result)
    counts = _page_counts(pages)
    warnings: list[str] = [str(w) for w in extra_warnings if str(w or "").strip()]
    if not file_ids:
        warnings.append("项目没有图片页（未处理任何页）")
    for page in pages:
        fid = str(page.get("file_id") or "")
        for item in page.get("warnings") or []:
            msg = f"[{fid}] {item}"
            if msg not in warnings:
                warnings.append(msg)
    return {
        "ok": all(bool(page.get("ok")) for page in pages),
        "project_id": pid,
        "auto_whiten": bool(auto_whiten),
        "generative_mode": generative_mode,
        "force": bool(force),
        "total": len(file_ids),
        "done": len(pages),
        "pages": pages,
        "counts": counts,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 批量 job（可选，async=true；内存注册表 + 单 daemon 工作线程串行执行）
# ---------------------------------------------------------------------------


@dataclass
class WhitenPrepareJob:
    id: str
    project_id: str
    file_ids: list[str]
    export_options: dict[str, Any] | None
    auto_whiten: bool
    generative_mode: str
    force: bool
    extra_warnings: list[str] = field(default_factory=list)
    status: str = "queued"  # queued | running | done | failed | cancelled
    created_at: int = field(default_factory=lambda: int(time.time() * 1000))
    started_at: int | None = None
    finished_at: int | None = None
    cancelled: bool = False
    done: int = 0
    current: dict[str, Any] | None = None
    pages: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)


class WhitenPrepareJobManager:
    """自动化涂白批量任务：单工作线程串行执行；结果（含每页完整结果）保留最近 20 个。"""

    def __init__(self, *, db: Database, storage: StorageManager, max_keep: int = _MAX_JOBS):
        self.db = db
        self.storage = storage
        self._jobs: dict[str, WhitenPrepareJob] = {}
        self._order: list[str] = []
        self._lock = threading.RLock()
        self._max_keep = max(1, int(max_keep))
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._stop = False

    # -- 提交 / 查询 --------------------------------------------------------
    def submit(
        self,
        *,
        project_id: str,
        file_ids: Sequence[str],
        export_options: Mapping[str, Any] | None,
        auto_whiten: bool,
        generative_mode: str,
        force: bool,
        extra_warnings: Sequence[str] = (),
    ) -> WhitenPrepareJob:
        job = WhitenPrepareJob(
            id=f"{_JOB_PREFIX}{new_ulid()}",
            project_id=project_id,
            file_ids=list(file_ids),
            export_options=dict(export_options) if isinstance(export_options, Mapping) else None,
            auto_whiten=bool(auto_whiten),
            generative_mode=generative_mode,
            force=bool(force),
            extra_warnings=[str(w) for w in extra_warnings if str(w or "").strip()],
            warnings=[str(w) for w in extra_warnings if str(w or "").strip()],
        )
        with self._lock:
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._trim_locked()
            self._ensure_worker_locked()
        self._queue.put(job.id)
        return job

    def get(self, job_id: str) -> WhitenPrepareJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self, *, project_id: str | None = None, limit: int = 10) -> list[WhitenPrepareJob]:
        with self._lock:
            out: list[WhitenPrepareJob] = []
            for job_id in reversed(self._order):
                job = self._jobs.get(job_id)
                if job is None:
                    continue
                if project_id and job.project_id != project_id:
                    continue
                out.append(job)
                if len(out) >= max(1, int(limit)):
                    break
            return out

    def cancel(self, job_id: str) -> WhitenPrepareJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return None
        with job.lock:
            if job.status == "queued":
                job.cancelled = True
                job.status = "cancelled"
                job.finished_at = int(time.time() * 1000)
            elif job.status == "running":
                job.cancelled = True
        return job

    # -- 输出 ---------------------------------------------------------------
    def to_dict(self, job: WhitenPrepareJob) -> dict[str, Any]:
        with job.lock:
            pages = copy.deepcopy(job.pages)
            status = job.status
            if status in ("queued", "running"):
                ok: bool | None = None
            else:
                ok = status == "done" and all(bool(p.get("ok")) for p in pages)
            snapshot: dict[str, Any] = {
                "ok": ok,
                "job_id": job.id,
                "id": job.id,
                "status": status,
                "project_id": job.project_id,
                "total": len(job.file_ids),
                "done": job.done,
                "current": dict(job.current) if job.current else None,
                "created_at": job.created_at,
                "started_at": job.started_at,
                "finished_at": job.finished_at,
                "request": {
                    "auto_whiten": job.auto_whiten,
                    "generative": job.generative_mode,
                    "force": job.force,
                    "file_ids": list(job.file_ids),
                    "export_options": copy.deepcopy(job.export_options),
                },
                "pages": pages,
                "counts": _page_counts(pages),
                "warnings": list(job.warnings),
                "errors": [dict(e) for e in job.errors],
                "status_url": f"{API_PREFIX}/automation/whiten/prepare/jobs/{job.id}",
            }
        return snapshot

    # -- 内部 ---------------------------------------------------------------
    def _trim_locked(self) -> None:
        while len(self._order) > self._max_keep:
            oldest = self._order[0]
            job = self._jobs.get(oldest)
            if job is not None and job.status in {"queued", "running"}:
                break
            self._order.pop(0)
            self._jobs.pop(oldest, None)

    def _ensure_worker_locked(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(
            target=self._worker_loop, name="moeflow-whiten-prepare", daemon=True
        )
        self._worker.start()

    def _worker_loop(self) -> None:  # pragma: no cover - 由 job 测试覆盖
        while not self._stop:
            try:
                job_id = self._queue.get()
            except Exception:  # noqa: BLE001, S112 - 队列异常时继续取下一个任务
                continue
            if job_id is None:
                break
            job = self.get(job_id)
            if job is None:
                continue
            with job.lock:
                if job.cancelled or job.status == "cancelled":
                    if job.finished_at is None:
                        job.finished_at = int(time.time() * 1000)
                    continue
                job.status = "running"
                job.started_at = int(time.time() * 1000)
            try:
                self._run_job(job)
                with job.lock:
                    if job.status not in {"failed", "cancelled"}:
                        job.status = "cancelled" if job.cancelled else "done"
            except BaseException as exc:  # noqa: BLE001 - 工作线程不能静默丢异常
                with job.lock:
                    job.status = "cancelled" if job.cancelled else "failed"
                    job.errors.append(
                        _stage_error(
                            "job",
                            "AUTOMATION_WHITEN_JOB_FAILED",
                            f"自动化涂白批量任务异常：{type(exc).__name__}: {str(exc)[:500]}",
                        )
                    )
            finally:
                with job.lock:
                    job.current = None
                    if job.finished_at is None:
                        job.finished_at = int(time.time() * 1000)

    def _run_job(self, job: WhitenPrepareJob) -> None:
        for index, fid in enumerate(job.file_ids):
            with job.lock:
                if job.cancelled:
                    return
                job.current = {"index": index, "file_id": fid, "state": "running"}
            try:
                page_result = _prepare_page_core(
                    self.db,
                    self.storage,
                    job.project_id,
                    fid,
                    export_options=job.export_options,
                    auto_whiten=job.auto_whiten,
                    generative_mode=job.generative_mode,
                    force=job.force,
                )
            except ApiError as exc:
                page_result = _page_error_result(
                    job.project_id,
                    fid,
                    auto_whiten=job.auto_whiten,
                    generative_mode=job.generative_mode,
                    force=job.force,
                    error=_stage_error("page", exc.code, exc.message),
                )
            except Exception as exc:  # noqa: BLE001 - 工作线程继续下一页
                page_result = _page_error_result(
                    job.project_id,
                    fid,
                    auto_whiten=job.auto_whiten,
                    generative_mode=job.generative_mode,
                    force=job.force,
                    error=_stage_error(
                        "page",
                        "AUTOMATION_WHITEN_PAGE_FAILED",
                        f"页面处理异常：{type(exc).__name__}: {str(exc)[:500]}",
                    ),
                )
            with job.lock:
                job.pages.append(page_result)
                job.done = len(job.pages)
                for item in page_result.get("warnings") or []:
                    msg = f"[{fid}] {item}"
                    if msg not in job.warnings:
                        job.warnings.append(msg)
                job.current = None

    def shutdown(self, wait: bool = False) -> None:  # pragma: no cover - 关停路径
        self._stop = True
        self._queue.put(None)
        worker = self._worker
        if wait and worker is not None:
            worker.join(timeout=0.5)


def _get_job_manager(request: Request) -> WhitenPrepareJobManager:
    """挂在 automation manager 上（与 font_batch 同模式）；测试/独立 app 也可用。"""
    automation_mgr = getattr(request.app.state, "automation", None)
    manager = (
        getattr(automation_mgr, "whiten_prepare_jobs", None)
        if automation_mgr is not None
        else None
    )
    if manager is None:
        manager = WhitenPrepareJobManager(
            db=request.app.state.db, storage=request.app.state.storage
        )
        if automation_mgr is not None:
            automation_mgr.whiten_prepare_jobs = manager
        else:  # pragma: no cover - 正常 app 必有 automation
            request.app.state.whiten_prepare_jobs = manager
    return manager


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@router.post("/page", summary="自动化涂白（单页）：Safe+hybrid 缓存 / 生成式 / whiten-state")
def automation_whiten_page(
    payload: AutomationWhitenPageIn,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    pid, fid = _page_ids(payload)
    export_options = _validate_export_options(payload.export_options)
    generative_mode = _resolve_generative_mode(payload.generative)
    return _prepare_page_core(
        db,
        storage,
        pid,
        fid,
        export_options=export_options,
        auto_whiten=bool(payload.auto_whiten),
        generative_mode=generative_mode,
        force=bool(payload.force),
    )


@router.post(
    "/prepare",
    summary="自动化涂白（批量）：按页准备 Safe+hybrid/生成式/state；async=true 返回 job",
    status_code=200,
)
def automation_whiten_prepare(
    payload: AutomationWhitenPrepareIn,
    request: Request,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
):
    pid = str(payload.project_id or "").strip()
    if not pid:
        raise ApiError(422, "AUTOMATION_WHITEN_IDS_REQUIRED", "需要 project_id")
    require_project(db, pid)
    export_options = _validate_export_options(payload.export_options)
    generative_mode = _resolve_generative_mode(payload.generative)
    file_ids, extra_warnings = _resolve_page_file_ids(db, pid, payload.file_ids)
    if payload.async_:
        manager = _get_job_manager(request)
        job = manager.submit(
            project_id=pid,
            file_ids=file_ids,
            export_options=export_options,
            auto_whiten=bool(payload.auto_whiten),
            generative_mode=generative_mode,
            force=bool(payload.force),
            extra_warnings=extra_warnings,
        )
        return JSONResponse(status_code=202, content=manager.to_dict(job))
    return _run_prepare(
        db,
        storage,
        pid,
        file_ids,
        export_options=export_options,
        auto_whiten=bool(payload.auto_whiten),
        generative_mode=generative_mode,
        force=bool(payload.force),
        extra_warnings=extra_warnings,
    )


@router.get("/prepare/jobs", summary="自动化涂白批量任务列表（?project_id=&limit=；新的在前）")
def automation_whiten_prepare_jobs(
    request: Request,
    project_id: str | None = Query(default=None, max_length=128),
    limit: int = Query(default=10, ge=1, le=50),
) -> dict[str, Any]:
    manager = _get_job_manager(request)
    jobs = manager.list(project_id=project_id, limit=limit)
    return {"items": [manager.to_dict(job) for job in jobs], "total": len(jobs)}


@router.get(
    "/prepare/jobs/{job_id}",
    summary="自动化涂白批量任务进度 / 结果（轮询直到 status 不是 queued/running）",
)
def automation_whiten_prepare_job_get(job_id: str, request: Request) -> dict[str, Any]:
    manager = _get_job_manager(request)
    job = manager.get(job_id)
    if job is None:
        raise ApiError(
            404,
            "AUTOMATION_WHITEN_JOB_NOT_FOUND",
            f"自动化涂白批量任务不存在（可能已被清理或服务重启；已完成页的缓存与 state 已落盘，可重新提交续跑）：{job_id}",
        )
    return manager.to_dict(job)


@router.post(
    "/prepare/jobs/{job_id}/cancel",
    summary="取消自动化涂白批量任务（queued 立即；running 当前页结束后停）",
)
def automation_whiten_prepare_job_cancel(job_id: str, request: Request) -> dict[str, Any]:
    manager = _get_job_manager(request)
    job = manager.cancel(job_id)
    if job is None:
        raise ApiError(
            404,
            "AUTOMATION_WHITEN_JOB_NOT_FOUND",
            f"自动化涂白批量任务不存在：{job_id}",
        )
    return manager.to_dict(job)


__all__ = [
    "WhitenPrepareJob",
    "WhitenPrepareJobManager",
    "router",
]
