"""task-77：把本机 LLM 用量事件按自动化任务（run_id）聚合，供客户端「消耗记录」页展示。

数据来源（全部本机 SQLite，只读；不上传）：
- `llm_usage_event`：token / 调用次数 / 图片数 / latency 等（聚合时不做 500 条截断，
  因为一次自动化 run 可能包含几十次请求；「消耗记录」页不再逐请求展示）；
- `llm_run_summary`（task-77 新增 add-only 表）：自动化 run 结束时由
  `api/automation.py::AutomationManager._persist_run_summary` 落盘的任务级汇总
  （总页数 / 已处理页 / 失败页 / 总框数 / 分步统计 step_stats / 任务耗时 / 状态）。重启后仍在。
- `project` / `file`：Round24-E 用于把 run 事件里的 `page_id`（= file.fid）解析到
  `file.pid` → `project.name`，给「项目名字」列提供旧记录可推导的项目名（只读）。

聚合口径（页面/报告/RULES 一致）：
- 自动化任务：一个 `run_id` = 一条；有 run 汇总但无 LLM 调用（纯本地 OCR/框选）的
  run 也展示（tokens=0，页数/框数/耗时仍可看）。
- 历史 run（无 run 汇总）：页数 = 有 LLM 调用记录的去重 `page_id` 数（**不等于**任务总页数，
  可能偏小）；框数 = null → 页面显示「—」；总耗时 = 各次 LLM 调用 `latency_ms` 之和
  （≈，不含本地 OCR/框选等步骤）；状态未知；项目名字尝试由 page_id 推导（失败=未知）。
- 无 `run_id` 的调用：按 本地日期（day）聚合为「其他 / 手动调用」合集（每天一条；
  模型/场景/配置在该条内用数组列出），不逐条展示。
- 项目名字：run 组优先 `summary.project_id → project.name`；旧记录无汇总时用该 run 事件
  去重 `page_id → file.fid → file.pid → project.name` 推导，多项目用「、」连接（按事件
  首次出现顺序，稳定）；无法确定 = null（页面显示「未知项目」，不编造）；other 组 = null。
- 分步数量（框选/识别/翻译）：只来自 `summary.step_stats_json`。tags 含 mark=框选；
  含 ocr/extract=识别；含 translate=翻译；组合步同时计入对应类别。同类多步取
  max(boxes) / max(pages)；旧记录无 step_stats 或没有匹配 step → null（不按事件猜，
  不写 0）；有匹配 step 且 boxes=0 → 0。
- `tok_out` 已含 `tok_reasoning`（不重复累加）；不估算费用。
- `image_count` 为 NULL 的旧事件单列 `images_missing`，**不当 0**；`image_count`
  仅当至少有一条已记录图片数时才给出合计，否则为 null（页面显示「—」）。
"""

from __future__ import annotations

import json
from typing import Any

USAGE_RUNS_LIMIT_DEFAULT = 200
USAGE_RUNS_LIMIT_MAX = 500

USAGE_RUN_RULES: dict[str, str] = {
    "group": "自动化任务：一个 run_id 为一条合集（不逐请求展示）；无 run_id 的调用按本机日期聚合为「其他 / 手动调用」（每天一条，不逐请求）。",
    "project": "项目名字：run 组优先用 run 汇总的 project_id → project.name；旧记录无汇总/项目已删除时，用该 run 事件去重 page_id(=file.fid) → file.pid → project.name 推导；多项目用「、」连接（按事件首次出现顺序，稳定）；无法确定=null（页面显示「未知项目」，不编造）；「其他 / 手动调用」固定不归属项目。",
    "pages": "页数（总页数）：有 run 汇总=任务计划页数（files_total，附已处理页/失败页）；旧记录无汇总时=有 LLM 调用记录的去重 page_id 数（仅代表有调用的页，可能小于任务总页数）；都没有则显示 —。",
    "boxes": "框数（总框数）：各步 step_stats.boxes 的最大值（同一批框会在多步重复统计，取最大避免重复累加）；旧记录无持久来源时显示 —，不编造。",
    "stages": "框选数量/识别数量/翻译数量：来自 run 汇总保存的 step_stats（tags 含 mark=框选；含 ocr 或 extract=识别；含 translate=翻译；组合步可同时计入对应类别）；同一 run 内同类多步取 boxes 最大值、页数取 pages 最大值（与总框数 max 口径一致）；旧记录无 step_stats（或 JSON 损坏）→ boxes/pages 全为 null（页面显示 —，不按事件次数/总框数猜）；有匹配 step 且 boxes=0 → 0。",
    "elapsed": "耗时（总耗时）：有 run 汇总=任务实际耗时（开始→结束，含本地步骤）；旧记录无汇总=各次 LLM 调用 latency_ms 之和（≈，不含本地 OCR/框选等）；无耗时数据时显示 —。",
    "tokens": "输入（缓存外输入）/缓存输入（缓存内输入）/缓存写/输出/其中思考/总token 均为该任务下所有 LLM 调用之和；tok_out 已含 tok_reasoning，不重复累加；不估算费用。",
    "images": "图片传入合计=该任务下各调用 image_count 之和；旧记录未采集的条数单列（images_missing），不用 0 顶替；全部未采集时显示 —。",
    "calls": "调用次数/成功/失败=该任务下的 llm_usage_event 条数（失败调用也记一条；400 回退等只记最终成功一次，沿用既有埋点口径）。",
}

_EVENTS_SQL = (
    "SELECT ts, day, run_id, page_id, profile_id, provider, model, kind, ok, error_code, "
    "tok_uncached_in, tok_cache_read, tok_cache_write, tok_out, tok_reasoning, tok_total, "
    "latency_ms, image_count FROM llm_usage_event ORDER BY ts ASC, id ASC"
)
_SUMMARY_SQL = (
    "SELECT run_id, project_id, status, pages_total, pages_done, pages_failed, boxes, "
    "step_stats_json, elapsed_ms, started_at, finished_at FROM llm_run_summary"
)
# 旧库尚未补 step_stats_json 列时的降级查询（分步数量按旧记录处理为 null）。
_SUMMARY_SQL_LEGACY = (
    "SELECT run_id, project_id, status, pages_total, pages_done, pages_failed, boxes, elapsed_ms, "
    "started_at, finished_at FROM llm_run_summary"
)
_PROJECT_SQL = "SELECT pid, name FROM project"
_FILE_SQL = "SELECT fid, pid FROM file"

_TOKEN_FIELDS = (
    "tok_uncached_in",
    "tok_cache_read",
    "tok_cache_write",
    "tok_out",
    "tok_reasoning",
    "tok_total",
)

#: 分步数量分类（Round24-E）：tag → 用户用词。
_STAGE_TAG_MATCHERS: dict[str, tuple[str, ...]] = {
    "mark": ("mark",),
    "recognize": ("ocr", "extract"),
    "translate": ("translate",),
}
_STAGE_FIELDS: tuple[str, ...] = (
    "mark_boxes",
    "mark_pages",
    "recognize_boxes",
    "recognize_pages",
    "translate_boxes",
    "translate_pages",
)


def _new_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "ok_calls": 0,
        "failed_calls": 0,
        "tok_uncached_in": 0,
        "tok_cache_read": 0,
        "tok_cache_write": 0,
        "tok_out": 0,
        "tok_reasoning": 0,
        "tok_total": 0,
        "llm_latency_ms": 0,
        "latency_known": 0,
        "images_total": 0,
        "images_recorded": 0,
        "images_missing": 0,
        "first_event_ts": None,
        "last_event_ts": None,
        "page_ids": set(),
        "page_ids_order": [],
        "model_counts": {},
        "provider_counts": {},
        "kind_counts": {},
        "profile_counts": {},
        "error_codes": [],
    }


def _bump(counts: dict[str, int], value: Any) -> None:
    key = str(value or "").strip()
    if key:
        counts[key] = counts.get(key, 0) + 1


def _ordered(counts: dict[str, int]) -> list[str]:
    """按出现次数降序、同频按名称升序；用于「涉及模型/provider/场景」展示。"""
    return [key for key, _count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]


def _add_event(bucket: dict[str, Any], row: Any) -> None:
    bucket["calls"] += 1
    if int(row["ok"] or 0):
        bucket["ok_calls"] += 1
    else:
        bucket["failed_calls"] += 1
    for field in _TOKEN_FIELDS:
        bucket[field] += int(row[field] or 0)
    ts = row["ts"]
    if ts is not None:
        ts = int(ts)
        if bucket["first_event_ts"] is None or ts < bucket["first_event_ts"]:
            bucket["first_event_ts"] = ts
        if bucket["last_event_ts"] is None or ts > bucket["last_event_ts"]:
            bucket["last_event_ts"] = ts
    page_id = str(row["page_id"] or "").strip()
    if page_id:
        if page_id not in bucket["page_ids"]:
            bucket["page_ids_order"].append(page_id)
        bucket["page_ids"].add(page_id)
    latency = row["latency_ms"]
    if latency is not None:
        bucket["latency_known"] += 1
        bucket["llm_latency_ms"] += max(0, int(latency))
    image_count = row["image_count"]
    if image_count is None:
        # 旧事件未采集：只计数，绝不当作 0 累加
        bucket["images_missing"] += 1
    else:
        bucket["images_recorded"] += 1
        bucket["images_total"] += max(0, int(image_count))
    _bump(bucket["model_counts"], row["model"])
    _bump(bucket["provider_counts"], row["provider"])
    _bump(bucket["kind_counts"], row["kind"])
    _bump(bucket["profile_counts"], row["profile_id"])
    error_code = str(row["error_code"] or "").strip()
    if not int(row["ok"] or 0) and error_code and error_code not in bucket["error_codes"]:
        bucket["error_codes"].append(error_code)


def _int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _elapsed_fields(
    bucket: dict[str, Any], summary: dict[str, Any] | None
) -> tuple[int | None, str, int | None]:
    """返回 (elapsed_ms, elapsed_source, run_elapsed_ms)。"""
    run_elapsed = _int_or_none(summary.get("elapsed_ms")) if summary else None
    if run_elapsed is not None:
        return run_elapsed, "run", run_elapsed
    if bucket["calls"] > 0 and bucket["latency_known"] > 0:
        return bucket["llm_latency_ms"], "llm_sum", None
    return None, "unknown", None


def _query_rows(db: Any, sql: str) -> list[dict[str, Any]]:
    """只读查询；旧库/降级 DB 缺表缺列时返回空列表（不拖垮事件聚合）。"""
    try:
        return [dict(row) for row in db.query_all(sql)]
    except Exception:  # noqa: BLE001 - 仅用于项目名/分步统计的辅助查询
        return []


def _load_project_lookup(db: Any) -> tuple[dict[str, str], dict[str, str]]:
    """加载 (pid→项目名, fid→pid) 两张只读映射；「项目名字」解析用。"""
    project_names: dict[str, str] = {}
    for row in _query_rows(db, _PROJECT_SQL):
        pid = str(row.get("pid") or "").strip()
        name = str(row.get("name") or "").strip()
        if pid and name:
            project_names[pid] = name
    fid_pid: dict[str, str] = {}
    for row in _query_rows(db, _FILE_SQL):
        fid = str(row.get("fid") or "").strip()
        pid = str(row.get("pid") or "").strip()
        if fid and pid:
            fid_pid[fid] = pid
    return project_names, fid_pid


def _resolve_project_name(
    summary: dict[str, Any] | None,
    bucket: dict[str, Any],
    project_names: dict[str, str],
    fid_pid: dict[str, str],
) -> tuple[str | None, list[str]]:
    """返回 (project_name, project_names)。

    优先 run 汇总的 project_id → project.name；否则用该 run 事件去重 page_id
    （= file.fid）→ file.pid → project.name 推导。多项目按事件首次出现顺序用「、」连接；
    无法确定返回 (None, [])，绝不编造。
    """
    summary_pid = str(((summary or {}).get("project_id")) or "").strip()
    if summary_pid:
        summary_name = project_names.get(summary_pid)
        if summary_name:
            return summary_name, [summary_name]
    names: list[str] = []
    for page_id in bucket.get("page_ids_order", []):
        pid = fid_pid.get(page_id)
        if not pid:
            continue
        name = project_names.get(pid)
        if name and name not in names:
            names.append(name)
    if names:
        return "、".join(names), names
    return None, []


def _parse_step_stats(summary: dict[str, Any] | None) -> tuple[list[dict[str, Any]] | None, str]:
    """解析 `summary.step_stats_json`。

    返回 (steps, source)：source='run' = 新记录保存了合法 JSON 列表（可能为空）；
    'unknown' = 旧记录未保存 / 空串 / JSON 损坏 / 不是列表（分步数量一律 null）。
    """
    raw = (summary or {}).get("step_stats_json")
    if raw is None:
        return None, "unknown"
    text = str(raw).strip()
    if not text:
        return None, "unknown"
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None, "unknown"
    if not isinstance(parsed, list):
        return None, "unknown"
    return [item for item in parsed if isinstance(item, dict)], "run"


def _step_tags(step: dict[str, Any]) -> set[str]:
    raw = step.get("tags")
    if raw is None:
        return set()
    if isinstance(raw, str):
        values = [raw]
    elif isinstance(raw, (list, tuple, set)):
        values = [str(tag) for tag in raw]
    else:
        values = [str(raw)]
    return {tag.strip().lower() for tag in values if tag.strip()}


def _nonnegative_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _stage_counts(steps: list[dict[str, Any]] | None) -> dict[str, int | None]:
    """按 tags 归类，同类多步取 max(boxes) / max(pages)；组合步可同时计入多类。"""
    out: dict[str, int | None] = {}
    for stage, wanted in _STAGE_TAG_MATCHERS.items():
        boxes_values: list[int] = []
        pages_values: list[int] = []
        for step in steps or []:
            if not _step_tags(step).intersection(wanted):
                continue
            boxes = _nonnegative_int(step.get("boxes"))
            pages = _nonnegative_int(step.get("pages"))
            if boxes is not None:
                boxes_values.append(boxes)
            if pages is not None:
                pages_values.append(pages)
        out[f"{stage}_boxes"] = max(boxes_values) if boxes_values else None
        out[f"{stage}_pages"] = max(pages_values) if pages_values else None
    return out


def _stage_payload(summary: dict[str, Any] | None) -> dict[str, Any]:
    steps, source = _parse_step_stats(summary)
    payload: dict[str, Any] = dict(_stage_counts(steps))
    payload["step_stats_source"] = source
    return payload


def _empty_stage_payload() -> dict[str, Any]:
    payload: dict[str, Any] = {field: None for field in _STAGE_FIELDS}
    payload["step_stats_source"] = "unknown"
    return payload


def _common_totals(bucket: dict[str, Any]) -> dict[str, Any]:
    return {
        "calls": bucket["calls"],
        "ok_calls": bucket["ok_calls"],
        "failed_calls": bucket["failed_calls"],
        "tok_uncached_in": bucket["tok_uncached_in"],
        "tok_cache_read": bucket["tok_cache_read"],
        "tok_cache_write": bucket["tok_cache_write"],
        "tok_out": bucket["tok_out"],
        "tok_reasoning": bucket["tok_reasoning"],
        "tok_total": bucket["tok_total"],
        "llm_latency_ms": bucket["llm_latency_ms"],
        "images_total": bucket["images_total"],
        "images_recorded": bucket["images_recorded"],
        "images_missing": bucket["images_missing"],
        "image_count": bucket["images_total"] if bucket["images_recorded"] > 0 else None,
        "providers": _ordered(bucket["provider_counts"]),
        "models": _ordered(bucket["model_counts"]),
        "kinds": _ordered(bucket["kind_counts"]),
        "profiles": _ordered(bucket["profile_counts"]),
        "error_codes": list(bucket["error_codes"]),
    }


def _build_run_group(
    run_id: str,
    bucket: dict[str, Any],
    summary: dict[str, Any] | None,
    *,
    project_names: dict[str, str] | None = None,
    fid_pid: dict[str, str] | None = None,
) -> dict[str, Any]:
    started_at = (
        _int_or_none(summary.get("started_at")) if summary else None
    )
    finished_at = (
        _int_or_none(summary.get("finished_at")) if summary else None
    )
    time_source = (
        "run" if started_at is not None else ("events" if bucket["calls"] else "unknown")
    )
    if started_at is None:
        started_at = bucket["first_event_ts"]
    if finished_at is None:
        finished_at = bucket["last_event_ts"]

    pages_total = _int_or_none(summary.get("pages_total")) if summary else None
    pages_done = _int_or_none(summary.get("pages_done")) if summary else None
    pages_failed = _int_or_none(summary.get("pages_failed")) if summary else None
    if pages_total is not None:
        pages, pages_source = pages_total, "run"
    elif bucket["page_ids"]:
        # 旧记录：只能推导「有 LLM 调用记录的去重页数」，不是任务总页数
        pages, pages_source = len(bucket["page_ids"]), "events_distinct"
    else:
        pages, pages_source = None, "unknown"

    boxes = _int_or_none(summary.get("boxes")) if summary else None
    boxes_source = "run" if boxes is not None else "unknown"
    project_name, resolved_project_names = _resolve_project_name(
        summary, bucket, project_names or {}, fid_pid or {}
    )
    elapsed_ms, elapsed_source, run_elapsed_ms = _elapsed_fields(bucket, summary)
    sort_candidates = [
        value
        for value in (finished_at, started_at, bucket["last_event_ts"], bucket["first_event_ts"])
        if value is not None
    ]
    return {
        "group_id": f"run:{run_id}",
        "group_type": "run",
        "run_id": run_id,
        "label": "自动化任务",
        "project_id": (summary or {}).get("project_id"),
        "project_name": project_name,
        "project_names": resolved_project_names,
        "run_status": (summary or {}).get("status"),
        "started_at": started_at,
        "finished_at": finished_at,
        "time_source": time_source,
        "first_event_ts": bucket["first_event_ts"],
        "last_event_ts": bucket["last_event_ts"],
        "pages": pages,
        "pages_source": pages_source,
        "pages_total": pages_total,
        "pages_done": pages_done,
        "pages_failed": pages_failed,
        "boxes": boxes,
        "boxes_source": boxes_source,
        **_stage_payload(summary),
        "elapsed_ms": elapsed_ms,
        "elapsed_source": elapsed_source,
        "run_elapsed_ms": run_elapsed_ms,
        **_common_totals(bucket),
        "_sort_ts": max(sort_candidates) if sort_candidates else 0,
    }


def _build_other_group(day: str, bucket: dict[str, Any]) -> dict[str, Any]:
    pages = len(bucket["page_ids"]) if bucket["page_ids"] else None
    elapsed_ms, elapsed_source, run_elapsed_ms = _elapsed_fields(bucket, None)
    started_at = bucket["first_event_ts"]
    finished_at = bucket["last_event_ts"]
    sort_candidates = [value for value in (finished_at, started_at) if value is not None]
    return {
        "group_id": "other|" + (day or "unknown"),
        "group_type": "other",
        "run_id": None,
        "label": "其他 / 手动调用",
        "project_id": None,
        "project_name": None,
        "project_names": [],
        "run_status": None,
        "day": day or None,
        "started_at": started_at,
        "finished_at": finished_at,
        "time_source": "events" if bucket["calls"] else "unknown",
        "first_event_ts": bucket["first_event_ts"],
        "last_event_ts": bucket["last_event_ts"],
        "pages": pages,
        "pages_source": "events_distinct" if pages is not None else "unknown",
        "pages_total": None,
        "pages_done": None,
        "pages_failed": None,
        "boxes": None,
        "boxes_source": "unknown",
        **_empty_stage_payload(),
        "elapsed_ms": elapsed_ms,
        "elapsed_source": elapsed_source,
        "run_elapsed_ms": run_elapsed_ms,
        **_common_totals(bucket),
        "_sort_ts": max(sort_candidates) if sort_candidates else 0,
    }


def aggregate_usage_runs(db: Any, *, limit: int = USAGE_RUNS_LIMIT_DEFAULT) -> dict[str, Any]:
    """聚合全部本机事件 + run 汇总，返回 `/llm/usage/runs` 响应体（snake_case）。"""
    try:
        limit_value = int(limit)
    except (TypeError, ValueError):
        limit_value = USAGE_RUNS_LIMIT_DEFAULT
    limit_value = max(1, min(USAGE_RUNS_LIMIT_MAX, limit_value))

    rows = db.query_all(_EVENTS_SQL)
    summary_rows: list[dict[str, Any]] = []
    try:
        summary_rows = [dict(row) for row in db.query_all(_SUMMARY_SQL)]
    except Exception:  # noqa: BLE001 - 旧库未迁移（无 step_stats_json 列）时回退旧查询
        try:
            summary_rows = [dict(row) for row in db.query_all(_SUMMARY_SQL_LEGACY)]
        except Exception:  # noqa: BLE001 - 无表时降级为仅事件聚合
            summary_rows = []
    summaries: dict[str, dict[str, Any]] = {}
    for item in summary_rows:
        run_id = str(item.get("run_id") or "").strip()
        if run_id:
            summaries[run_id] = item
    # Round24-E：项目名字解析映射（只读；缺表时为空，不影响其它字段聚合）
    project_names, fid_pid = _load_project_lookup(db)

    run_buckets: dict[str, dict[str, Any]] = {}
    other_buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        run_id = str(row["run_id"] or "").strip()
        if run_id:
            bucket = run_buckets.setdefault(run_id, _new_bucket())
        else:
            key = str(row["day"] or "")
            bucket = other_buckets.setdefault(key, _new_bucket())
        _add_event(bucket, row)

    groups: list[dict[str, Any]] = []
    for run_id, bucket in run_buckets.items():
        groups.append(
            _build_run_group(
                run_id,
                bucket,
                summaries.get(run_id),
                project_names=project_names,
                fid_pid=fid_pid,
            )
        )
    # 有 run 汇总但没有任何 LLM 调用（纯本地步骤 / 很早失败 / 排队取消）的 run 也要一条
    for run_id, summary in summaries.items():
        if run_id not in run_buckets:
            groups.append(
                _build_run_group(
                    run_id,
                    _new_bucket(),
                    summary,
                    project_names=project_names,
                    fid_pid=fid_pid,
                )
            )
    for day, bucket in other_buckets.items():
        groups.append(_build_other_group(day, bucket))

    groups.sort(
        key=lambda group: (int(group.get("_sort_ts") or 0), str(group.get("group_id") or "")),
        reverse=True,
    )
    total_groups = len(groups)
    total_run_groups = sum(1 for group in groups if group["group_type"] == "run")
    total_other_groups = total_groups - total_run_groups
    shown = groups[:limit_value]
    for group in groups:
        group.pop("_sort_ts", None)

    # 全库总量（不受 limit 影响；用于页面汇总条与复制摘要的「本机累计」）
    totals = _new_bucket()
    for bucket in [*run_buckets.values(), *other_buckets.values()]:
        for field in (
            "calls",
            "ok_calls",
            "failed_calls",
            *_TOKEN_FIELDS,
            "llm_latency_ms",
            "latency_known",
            "images_total",
            "images_recorded",
            "images_missing",
        ):
            totals[field] += bucket[field]
    summary = {
        "events": totals["calls"],
        "ok_events": totals["ok_calls"],
        "failed_events": totals["failed_calls"],
        "tok_uncached_in": totals["tok_uncached_in"],
        "tok_cache_read": totals["tok_cache_read"],
        "tok_cache_write": totals["tok_cache_write"],
        "tok_out": totals["tok_out"],
        "tok_reasoning": totals["tok_reasoning"],
        "tok_total": totals["tok_total"],
        "llm_latency_ms": totals["llm_latency_ms"],
        "images_total": totals["images_total"],
        "images_recorded": totals["images_recorded"],
        "images_missing": totals["images_missing"],
        "image_count": totals["images_total"] if totals["images_recorded"] > 0 else None,
        "run_groups": total_run_groups,
        "other_groups": total_other_groups,
        "total_groups": total_groups,
    }
    return {
        "groups": shown,
        "total_groups": total_groups,
        "shown_groups": len(shown),
        "limit": limit_value,
        "run_groups": total_run_groups,
        "other_groups": total_other_groups,
        "summary": summary,
        "rules": dict(USAGE_RUN_RULES),
        "uploaded_to_server": False,
    }
