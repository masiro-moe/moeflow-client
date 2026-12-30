# -*- coding: utf-8 -*-
"""task-302：线上项目「完结并删除」编排（在线项目转本地之后的可选收尾，不下载导出文件）。

用户 2026-12-27 23:49：
「线上项目转本地 则不同步 提示是否删除线上（即完结项目 然后 不用导出下载 但是也要验证二次确认）」

## 线上真实规则（new-moeflow/backend-v1，2026-12-27 核实）
- ``GET  /v1/projects/<pid>/finish-precheck`` → ``{keep_allowed, keep_default, exported, export_id,
  export_type, export_types_allowed, file_count, total_size_kb, total_bytes, status}``
  （``status``：0=进行中，1=已完结）。
- ``POST /v1/projects/<pid>/finish-challenge`` → ``{challenge_id, expression, expires_in}``
  （无成功的全本导出 → 423 / 10130；答案只在后端签名里，前端拿不到）。
- ``DELETE /v1/projects/<pid>`` body（snake）``{keep_files, export_id, challenge_id, answer}``：
  ``keep_files=false`` 必须有 **SUCCEEDED 的全本导出**（type ``ALL``(0) / ``ONLY_TEXT``(1)、scope ``FULL``），
  否则 423 / 10130；算术题错/缺/过期 → 409 / 10103；已完结 → 4002。
- 全本导出：``POST /v1/projects/<pid>/outputs`` body ``{scope:'FULL', type: 0|1}`` → Output 列表；
  ``GET /v1/projects/<pid>/outputs`` 轮询（status：0 排队 / 1 源文件 / 2 翻译整理 / 3 压缩 / 4 成功 / 5 失败）。
  **限流**：``ONLY_TEXT`` 内容未改 30 秒冷却、``ALL`` 按团队 ``export_wait_seconds``（默认 300 秒）；
  被限流 → 429 / 9003；同键有进行中的导出 → POST 直接返回进行中的记录（并发保护）。

## 本模块的设计
- **不下载任何导出文件**：绝不调用 ``/v1/outputs/<id>/download``，也不返回下载链接/文件名；导出只用于满足
  线上完结前置（默认 ``ONLY_TEXT``：只含译文文本，最小最快；可传 ``ALL``；项目无目标语言时线上会拒绝，
  给出明确中文错误）。
- 编排：
  1. ``prepare_finish_export``：finish-precheck → 已有成功全本导出就直接复用 export_id（不重复创建）；
     否则创建全本导出并轮询到 SUCCEEDED（以 finish-precheck 为准）。429 限流时若已有进行中的同类型全本导出
     则沿用并轮询；否则返回清晰的限流错误（带 ``wait_seconds``）。失败/超时同样返回中文错误，**不改线上项目**，
     可重试（再次调用先 precheck / 复用进行中的导出）。
  2. ``prepare_finish_challenge``：向线上要一道随机加减法算术题（二次确认，答案只由用户输入）。
  3. ``finish_online_project``：重新 finish-precheck 取**当前** export_id（不采信客户端传入的旧值），
     ``DELETE`` ``{keep_files:false, export_id, challenge_id, answer}``；成功后：
       * 清理该在线项目的本地镜像缓存（``online_bridge.cleanup_local_mirror``：镜像项目 / 映射 /
         pull 状态 / 待推 outbox / 图片 blob；**不动** local_only 转换副本）；
       * 把 ``origin_online_pid=<pid>`` 的 local_only 转换项目的 ``sync_enabled`` 全部置 0
         （含历史手动开启过的项目，避免继续下拉/上推一个已完结的线上项目）。
     线上已完结（precheck.status != 0，或 DELETE 返回 4002）视为幂等成功：仍执行上面的本地收尾。
- 失败语义：任何一步失败都**不执行**本地清理/关闭同步，并保持线上项目原状；只有 DELETE 确认成功（或线上明确
  已完结）才收尾。DELETE 只发一次，不自动重试（避免「第一次其实成功、重试拿到 4002」造成状态误判）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Callable

from ..db import Database, now_ms
from ..errors import ApiError
from ..upload.online_workspace import OnlineHttpError, OnlineProvider

logger = logging.getLogger("moeflow_client.online_finish")

#: 线上导出类型（backend-v1/app/constants/output.py）
EXPORT_TYPE_ALL = 0
EXPORT_TYPE_ONLY_TEXT = 1
EXPORT_TYPE_LABELS = {EXPORT_TYPE_ALL: "ALL", EXPORT_TYPE_ONLY_TEXT: "ONLY_TEXT"}
EXPORT_TYPE_CODES = {"ALL": EXPORT_TYPE_ALL, "ONLY_TEXT": EXPORT_TYPE_ONLY_TEXT}
#: 能解锁完结的全本导出类型（ONLY_SOURCE(2) 不算）
FULL_BOOK_EXPORT_TYPES = (EXPORT_TYPE_ALL, EXPORT_TYPE_ONLY_TEXT)
#: 线上导出状态（backend-v1/app/constants/output.py）
OUTPUT_QUEUING = 0
OUTPUT_DOWNLOADING = 1
OUTPUT_TRANSLATION_OUTPUTING = 2
OUTPUT_ZIPING = 3
OUTPUT_SUCCEEDED = 4
OUTPUT_ERROR = 5
OUTPUT_IN_PROGRESS = (OUTPUT_QUEUING, OUTPUT_DOWNLOADING, OUTPUT_TRANSLATION_OUTPUTING, OUTPUT_ZIPING)

#: 轮询默认值（env 可调；测试可传参覆盖）
DEFAULT_EXPORT_TIMEOUT_S = 240.0
DEFAULT_EXPORT_POLL_INTERVAL_S = 1.0

_FOOTER_ERROR = "ONLINE_FINISH_"


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def export_timeout_s() -> float:
    """自动生成完结导出的最长等待秒数（默认 240s；env ``MOEFLOW_ONLINE_FINISH_EXPORT_TIMEOUT_S``）。"""
    return max(0.02, _env_float("MOEFLOW_ONLINE_FINISH_EXPORT_TIMEOUT_S", DEFAULT_EXPORT_TIMEOUT_S))


def export_poll_interval_s() -> float:
    """轮询导出状态的间隔秒数（默认 1s；env ``MOEFLOW_ONLINE_FINISH_EXPORT_POLL_INTERVAL_S``）。"""
    return max(0.005, _env_float("MOEFLOW_ONLINE_FINISH_EXPORT_POLL_INTERVAL_S", DEFAULT_EXPORT_POLL_INTERVAL_S))


def resolve_export_type(value: Any) -> int:
    """请求里的导出类型（``ONLY_TEXT`` 默认 / ``ALL``）→ 线上 int 值。"""
    if value is None or str(value).strip() == "":
        return EXPORT_TYPE_ONLY_TEXT
    raw = str(value).strip().upper()
    if raw.isdigit():
        num = int(raw)
        if num in EXPORT_TYPE_LABELS:
            return num
    if raw in EXPORT_TYPE_CODES:
        return EXPORT_TYPE_CODES[raw]
    raise ApiError(
        422,
        "ONLINE_FINISH_EXPORT_TYPE_INVALID",
        f"不支持的完结导出类型：{value}（仅支持 ONLY_TEXT / ALL）",
    )


def normalize_finish_answer(value: Any) -> int | None:
    """算术题答案 → int；空/非整数返回 None（负数也支持：题目是随机加减法）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"[+-]?\d+", text):
        try:
            return int(text)
        except (TypeError, ValueError):
            return None
    return None


def _detail_dict(exc: OnlineHttpError) -> dict[str, Any]:
    d: Any = getattr(exc, "detail", None)
    if isinstance(d, dict):
        return d
    if isinstance(d, str) and d:
        try:
            parsed = json.loads(d)
        except Exception:  # noqa: BLE001
            return {"message": d[:500]}
        if isinstance(parsed, dict):
            return parsed
        return {"message": str(parsed)[:500]}
    return {}


def _detail_message(exc: OnlineHttpError) -> str:
    d = _detail_dict(exc)
    msg = d.get("message")
    if isinstance(msg, dict):
        parts = [str(x) for v in msg.values() for x in (v if isinstance(v, list) else [v])]
        if parts:
            return "；".join(parts)[:300]
    if isinstance(msg, str) and msg:
        return msg[:300]
    if d.get("error"):
        return str(d["error"])[:300]
    return str(getattr(exc, "message", "") or getattr(exc, "error", "") or "")[:300]


def _error_code(exc: OnlineHttpError) -> Any:
    return _detail_dict(exc).get("code")


def _error_name(exc: OnlineHttpError) -> str:
    return str(_detail_dict(exc).get("error") or "")


def _exc_from_response(resp: Any) -> OnlineHttpError:
    detail: Any = None
    try:
        detail = resp.json()
    except Exception:  # noqa: BLE001
        try:
            detail = resp.text[:500]
        except Exception:  # noqa: BLE001
            detail = None
    return OnlineHttpError("HTTP_%s" % getattr(resp, "status_code", 0), str(detail)[:500], int(getattr(resp, "status_code", 0) or 0), detail)


def _is_transient(exc: OnlineHttpError) -> bool:
    """轮询期间可容忍的瞬时错误：网络/超时/429/5xx。"""
    code = _error_code(exc)
    if code == 10130 or code == 10103:
        return False
    return exc.status in (0, 408, 429) or exc.status >= 500


def _api_error(status: int, code: str, message: str, **extra: Any) -> ApiError:
    return ApiError(status, code, message, **extra)


def _map_common(exc: OnlineHttpError, action: str) -> ApiError | None:
    """登录/权限/未配置线上 的统一映射；不匹配返回 None。"""
    if exc.error == "PROXY_OFFLINE":
        return _api_error(502, "PROXY_OFFLINE", "未配置线上服务器（/api 反代未启用），无法完成线上完结操作")
    err_name = _error_name(exc)
    code = _error_code(exc)
    msg = _detail_message(exc)
    suffix = f"（{msg}）" if msg else ""
    if exc.status == 401 or err_name in ("AuthFailedError", "TokenExpiredError", "UnauthorizedError"):
        return _api_error(401, "ONLINE_AUTH_REQUIRED", "登录已过期或未登录，请重新登录后再操作" + suffix)
    if exc.status == 403 or code == 103 or err_name in ("NoPermissionError", "PermissionError"):
        return _api_error(403, "ONLINE_PERMISSION_DENIED", f"无权限{action}：" + (msg or "当前账号没有执行此操作的权限"))
    return None


def _map_not_found(exc: OnlineHttpError) -> ApiError | None:
    if exc.status == 404 or _error_code(exc) in (4001, 4004, 4024):
        return _api_error(404, "ONLINE_PROJECT_NOT_FOUND", "线上项目不存在或已被删除")
    return None


def _map_upstream(exc: OnlineHttpError, *, code: str, message: str, hint: str = "") -> ApiError:
    """通用 5xx / 超时 / 429 映射（保留中文说明）。"""
    msg = _detail_message(exc)
    suffix = f"：{msg}" if msg else ""
    if exc.status == 504 or exc.error == "PROXY_TIMEOUT":
        return _api_error(504, "ONLINE_FINISH_UPSTREAM_TIMEOUT", f"{message}（线上服务器响应超时，请稍后重试）")
    if exc.status == 429:
        return _api_error(429, "ONLINE_FINISH_RATE_LIMITED", f"{message}（线上请求过于频繁，请稍后重试）")
    if exc.status >= 500 or exc.status == 0:
        return _api_error(502, code, f"{message}（线上服务器暂不可用，请稍后重试{suffix}）{hint}")
    detail = f"（{msg}）" if msg else ""
    return _api_error(exc.status, code, f"{message}{detail}{hint}")


# ---------------------------------------------------------------------------
# 线上读取（只读）
# ---------------------------------------------------------------------------
def _project_status(precheck: dict[str, Any]) -> int:
    try:
        return int(precheck.get("status") or 0)
    except (TypeError, ValueError):
        return 0


def get_finish_precheck(provider: OnlineProvider, online_pid: str) -> dict[str, Any]:
    """只读：读取线上完结预检（字段全部由后端算）。"""
    pid = str(online_pid)
    try:
        data = provider.request_json("GET", f"/v1/projects/{pid}/finish-precheck")
    except OnlineHttpError as exc:
        common = _map_common(exc, "读取线上项目完结预检")
        if common is not None:
            raise common from exc
        nf = _map_not_found(exc)
        if nf is not None:
            raise nf from exc
        raise _map_upstream(exc, code="ONLINE_FINISH_PRECHECK_FAILED", message="读取线上完结预检失败，线上项目未受影响") from exc
    if not isinstance(data, dict):
        raise _api_error(502, "ONLINE_FINISH_PRECHECK_FAILED", "读取线上完结预检失败：线上返回格式异常")
    return data


def _get_outputs(provider: OnlineProvider, online_pid: str) -> list[dict[str, Any]]:
    data = provider.request_json("GET", f"/v1/projects/{online_pid}/outputs")
    if isinstance(data, dict):
        data = data.get("data") if isinstance(data.get("data"), list) else data.get("items")
    if not isinstance(data, list):
        return []
    return [o for o in data if isinstance(o, dict)]


def _output_status(output: dict[str, Any]) -> int:
    try:
        return int(output.get("status"))
    except (TypeError, ValueError):
        return -1


def _is_full_book_export(output: dict[str, Any]) -> bool:
    """与线上 ``finish-precheck`` / ``_succeeded_full_book_exports`` 同口径：
    全本（scope=FULL 或旧数据无 meta）、非章节、type ∈ {ALL, ONLY_TEXT}。"""
    if not isinstance(output, dict):
        return False
    if output.get("chapter_id"):
        return False
    scope = output.get("scope")
    if scope is not None and str(scope).strip() != "" and str(scope).strip().upper() != "FULL":
        return False
    try:
        otype = int(output.get("type"))
    except (TypeError, ValueError):
        return False
    return otype in FULL_BOOK_EXPORT_TYPES


def _outputs_created(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [o for o in data if isinstance(o, dict)]
    if isinstance(data, dict) and data.get("id"):
        return [data]
    return []


# ---------------------------------------------------------------------------
# 1) 自动生成（不下载）完结导出
# ---------------------------------------------------------------------------
def prepare_finish_export(
    provider: OnlineProvider,
    online_pid: str,
    *,
    export_type: Any = None,
    timeout_s: float | None = None,
    poll_interval_s: float | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """确保线上项目存在「SUCCEEDED 的全本导出」并返回 export_id（不下载文件）。

    - 已有成功全本导出（precheck.exported）→ 复用，不重复创建；
    - 否则 ``POST /outputs`` 创建（默认 ONLY_TEXT）并轮询到成功；限流 429 时若已有进行中的同类型全本导出则沿用；
    - 线上已完结（status!=0）→ ``already_finished: True``（不创建导出，由调用方走本地收尾）；
    - 任何失败都抛 ``ApiError``（中文消息）；不改线上项目；可重试。
    """
    pid = str(online_pid)
    chosen = resolve_export_type(export_type)
    chosen_label = EXPORT_TYPE_LABELS[chosen]
    timeout = float(timeout_s) if timeout_s is not None else export_timeout_s()
    interval = float(poll_interval_s) if poll_interval_s is not None else export_poll_interval_s()
    sleep = sleep_fn or time.sleep
    now = clock or time.monotonic

    precheck = get_finish_precheck(provider, pid)
    project_status = _project_status(precheck)
    if project_status != 0:
        finished_type = precheck.get("export_type")
        return {
            "ok": True,
            "online_pid": pid,
            "already_finished": True,
            "already_exported": False,
            "export_id": precheck.get("export_id"),
            "export_type": finished_type,
            "export_type_name": EXPORT_TYPE_LABELS.get(int(finished_type)) if finished_type is not None else None,
            "export_status": None,
            "status": "ALREADY_FINISHED",
            "project_status": project_status,
            "created_output_ids": [],
            "waited_ms": 0,
            "message": "线上项目已完结，无需再生成完结导出",
        }
    if precheck.get("exported") and precheck.get("export_id"):
        otype = precheck.get("export_type")
        return {
            "ok": True,
            "online_pid": pid,
            "already_finished": False,
            "already_exported": True,
            "export_id": str(precheck.get("export_id")),
            "export_type": otype if otype is not None else chosen,
            "export_type_name": EXPORT_TYPE_LABELS.get(int(otype), chosen_label) if otype is not None else chosen_label,
            "export_status": "SUCCEEDED",
            "status": "SUCCEEDED",
            "project_status": project_status,
            "created_output_ids": [],
            "waited_ms": 0,
            "message": "线上项目已有成功的全本导出，直接复用（不会下载文件）",
        }

    started = now()
    created_ids: list[str] = []
    adopted_ids: list[str] = []
    try:
        created = _outputs_created(provider.request_json("POST", f"/v1/projects/{pid}/outputs", {"scope": "FULL", "type": chosen}))
    except OnlineHttpError as exc:
        common = _map_common(exc, "自动生成完结导出")
        if common is not None:
            raise common from exc
        nf = _map_not_found(exc)
        if nf is not None:
            raise nf from exc
        code = _error_code(exc)
        err_name = _error_name(exc)
        if code == 4002 or err_name == "ProjectFinishedError":
            # 竞态：刚被别的端完结 → 按已完结返回，由调用方走本地收尾
            return {
                "ok": True,
                "online_pid": pid,
                "already_finished": True,
                "already_exported": False,
                "export_id": None,
                "export_type": None,
                "export_type_name": None,
                "export_status": None,
                "status": "ALREADY_FINISHED",
                "project_status": 1,
                "created_output_ids": [],
                "waited_ms": 0,
                "message": "线上项目已完结，无需再生成完结导出",
            }
        throttled = exc.status == 429 or code == 9003
        if throttled:
            # 限流：若同键已有进行中的全本导出，直接沿用并轮询；否则给清晰的可重试错误
            try:
                existing = _get_outputs(provider, pid)
            except OnlineHttpError:
                existing = []
            for o in existing:
                if not _is_full_book_export(o):
                    continue
                try:
                    same_type = int(o.get("type")) == chosen
                except (TypeError, ValueError):
                    same_type = False
                if same_type and _output_status(o) in OUTPUT_IN_PROGRESS:
                    adopted_ids.append(str(o.get("id") or ""))
            if not adopted_ids:
                wait = _detail_dict(exc).get("wait_seconds")
                wait_txt = f"约 {wait} 秒后可重试" if wait not in (None, "") else "请稍后重试"
                upstream_msg = _detail_message(exc)
                raise _api_error(
                    429,
                    "ONLINE_FINISH_EXPORT_THROTTLED",
                    f"自动生成完结导出被线上限流（{upstream_msg or '导出冷却中'}）；线上项目未受影响，{wait_txt}",
                    online_pid=pid,
                    wait_seconds=wait,
                ) from exc
        else:
            if exc.status == 423 or code == 10130:
                raise _api_error(
                    423,
                    "ONLINE_FINISH_EXPORT_REQUIRED",
                    "线上项目还不满足完结条件：需要先有成功的全本导出，请重试自动生成导出（不会下载文件）",
                    online_pid=pid,
                ) from exc
            raise _map_upstream(
                exc,
                code="ONLINE_FINISH_EXPORT_FAILED",
                message=f"自动生成完结导出失败（{chosen_label}）",
                hint="；线上项目未受影响，请稍后重试",
            ) from exc
    else:
        created_ids = [str(o.get("id")) for o in created if o.get("id")]
        if not created:
            # POST 返回空（理论上只有限流/异常才可能）：先看 precheck，再看进行中的同类型导出
            pre2 = get_finish_precheck(provider, pid)
            if pre2.get("exported") and pre2.get("export_id"):
                return {
                    "ok": True,
                    "online_pid": pid,
                    "already_finished": False,
                    "already_exported": True,
                    "export_id": str(pre2.get("export_id")),
                    "export_type": pre2.get("export_type"),
                    "export_type_name": EXPORT_TYPE_LABELS.get(int(pre2.get("export_type") or 0), chosen_label) if pre2.get("export_type") is not None else chosen_label,
                    "export_status": "SUCCEEDED",
                    "status": "SUCCEEDED",
                    "project_status": _project_status(pre2),
                    "created_output_ids": [],
                    "waited_ms": int((now() - started) * 1000),
                    "message": "线上项目已有成功的全本导出，直接复用（不会下载文件）",
                }
            try:
                existing = _get_outputs(provider, pid)
            except OnlineHttpError:
                existing = []
            for o in existing:
                if not _is_full_book_export(o):
                    continue
                try:
                    same_type = int(o.get("type")) == chosen
                except (TypeError, ValueError):
                    same_type = False
                if same_type and _output_status(o) in OUTPUT_IN_PROGRESS:
                    adopted_ids.append(str(o.get("id") or ""))
            if not adopted_ids:
                raise _api_error(
                    502,
                    "ONLINE_FINISH_EXPORT_FAILED",
                    f"线上未创建完结导出（类型 {chosen_label}；可能项目没有目标语言或被限流）；线上项目未受影响，请稍后重试",
                    online_pid=pid,
                )

    # 轮询到成功（以 finish-precheck 为准）
    tracked_ids = created_ids or adopted_ids
    last_note = ""
    while True:
        try:
            outputs = _get_outputs(provider, pid)
        except OnlineHttpError as exc:
            if _is_transient(exc):
                last_note = _detail_message(exc)
                if now() - started >= timeout:
                    break
                sleep(interval)
                continue
            common = _map_common(exc, "轮询完结导出进度")
            if common is not None:
                raise common from exc
            nf = _map_not_found(exc)
            if nf is not None:
                raise nf from exc
            raise _map_upstream(
                exc,
                code="ONLINE_FINISH_EXPORT_FAILED",
                message="轮询完结导出进度失败",
                hint="；线上项目未受影响，请稍后重试",
            ) from exc

        by_id = {str(o.get("id")): o for o in outputs if o.get("id")}
        tracked = [by_id[i] for i in tracked_ids if i in by_id]
        if not tracked and not tracked_ids:
            tracked = [o for o in outputs if _is_full_book_export(o) and _output_status(o) in OUTPUT_IN_PROGRESS + (OUTPUT_ERROR,)]
            tracked = [o for o in tracked if _safe_int(o.get("type")) == chosen]

        # 成功：任何成功的全本导出 → finish-precheck 为权威口径
        succeeded = [o for o in outputs if _is_full_book_export(o) and _output_status(o) == OUTPUT_SUCCEEDED]
        if succeeded:
            try:
                pre = get_finish_precheck(provider, pid)
            except OnlineHttpError as exc:
                if _is_transient(exc):
                    last_note = _detail_message(exc)
                    if now() - started >= timeout:
                        break
                    sleep(interval)
                    continue
                raise
            if _project_status(pre) != 0:
                return {
                    "ok": True,
                    "online_pid": pid,
                    "already_finished": True,
                    "already_exported": False,
                    "export_id": pre.get("export_id"),
                    "export_type": pre.get("export_type"),
                    "export_type_name": None,
                    "export_status": None,
                    "status": "ALREADY_FINISHED",
                    "project_status": _project_status(pre),
                    "created_output_ids": created_ids,
                    "waited_ms": int((now() - started) * 1000),
                    "message": "线上项目已完结，无需再生成完结导出",
                }
            if pre.get("exported") and pre.get("export_id"):
                otype = pre.get("export_type")
                return {
                    "ok": True,
                    "online_pid": pid,
                    "already_finished": False,
                    "already_exported": False,
                    "export_id": str(pre.get("export_id")),
                    "export_type": otype if otype is not None else chosen,
                    "export_type_name": EXPORT_TYPE_LABELS.get(int(otype), chosen_label) if otype is not None else chosen_label,
                    "export_status": "SUCCEEDED",
                    "status": "SUCCEEDED",
                    "project_status": _project_status(pre),
                    "created_output_ids": created_ids,
                    "adopted_output_ids": adopted_ids,
                    "waited_ms": int((now() - started) * 1000),
                    "message": "已自动生成完结导出（仅用于满足线上完结条件，不会下载文件）",
                }

        # 失败：本次跟踪的导出全部终态且至少一个 ERROR、没有进行中/成功 → 立即失败
        if tracked:
            statuses = [_output_status(o) for o in tracked]
            if (
                OUTPUT_ERROR in statuses
                and OUTPUT_SUCCEEDED not in statuses
                and not any(s in OUTPUT_IN_PROGRESS for s in statuses)
            ):
                bad_ids = [str(o.get("id")) for o in tracked if _output_status(o) == OUTPUT_ERROR]
                raise _api_error(
                    502,
                    "ONLINE_FINISH_EXPORT_FAILED",
                    f"自动生成完结导出失败（线上导出任务报错，类型 {chosen_label}）；线上项目未受影响，请稍后重试",
                    online_pid=pid,
                    export_ids=bad_ids,
                )

        if now() - started >= timeout:
            break
        sleep(interval)

    reason = f"（最后一次错误：{last_note}）" if last_note else ""
    raise _api_error(
        504,
        "ONLINE_FINISH_EXPORT_TIMEOUT",
        f"自动生成完结导出超时（已等待 {int(timeout)} 秒，类型 {chosen_label}）{reason}；线上项目未受影响，"
        "可稍后重试（已生成/进行中的导出会被复用，不会下载文件）",
        online_pid=pid,
        export_ids=tracked_ids,
    )


def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


# ---------------------------------------------------------------------------
# 2) 算术题二次确认
# ---------------------------------------------------------------------------
def prepare_finish_challenge(provider: OnlineProvider, online_pid: str) -> dict[str, Any]:
    """获取完结算术题（答案只在线上签名里；前端展示 expression，由用户输入答案）。"""
    pid = str(online_pid)
    try:
        data = provider.request_json("POST", f"/v1/projects/{pid}/finish-challenge")
    except OnlineHttpError as exc:
        common = _map_common(exc, "获取完结算术题")
        if common is not None:
            raise common from exc
        nf = _map_not_found(exc)
        if nf is not None:
            raise nf from exc
        code = _error_code(exc)
        err_name = _error_name(exc)
        if code == 4002 or err_name == "ProjectFinishedError":
            raise _api_error(409, "ONLINE_FINISH_ALREADY_DONE", "线上项目已完结，无需重复操作") from exc
        if exc.status == 423 or code == 10130:
            raise _api_error(
                423,
                "ONLINE_FINISH_EXPORT_REQUIRED",
                "线上项目还没有已成功的全本导出，无法获取算术题；请先完成自动生成导出（不会下载文件）后重试",
                online_pid=pid,
            ) from exc
        raise _map_upstream(
            exc,
            code="ONLINE_FINISH_CHALLENGE_FAILED",
            message="获取完结算术题失败，线上项目未受影响",
        ) from exc
    if not isinstance(data, dict) or not data.get("challenge_id") or not data.get("expression"):
        raise _api_error(502, "ONLINE_FINISH_CHALLENGE_FAILED", "获取完结算术题失败：线上返回格式异常")
    try:
        expires_in = int(data.get("expires_in") or 600)
    except (TypeError, ValueError):
        expires_in = 600
    return {
        "ok": True,
        "online_pid": pid,
        "challenge_id": str(data["challenge_id"]),
        "expression": str(data["expression"]),
        "expires_in": expires_in,
    }


# ---------------------------------------------------------------------------
# 3) 完结（DELETE）+ 本地收尾
# ---------------------------------------------------------------------------
def _ensure_project_columns(db: Database) -> None:
    """极老库可能缺列：补 origin_online_pid / converted_at / origin_online_name / sync_enabled。"""
    try:
        cols = {str(r[1]) for r in db.query_all("PRAGMA table_info(project)")}
    except Exception:  # noqa: BLE001
        cols = set()
    for name, typ in (
        ("origin_online_pid", "TEXT"),
        ("converted_at", "INTEGER"),
        ("origin_online_name", "TEXT"),
        ("sync_enabled", "INTEGER DEFAULT 0"),
    ):
        if name in cols:
            continue
        try:
            with db.transaction() as conn:
                conn.execute(f"ALTER TABLE project ADD COLUMN {name} {typ}")
        except Exception:  # noqa: BLE001 - 并发/重复加列
            pass


def finalize_local_after_finish(db: Database, storage: Any, online_pid: str) -> dict[str, Any]:
    """完结成功（或线上已完结）后的本地收尾：
    1) 来源该线上项目的 local_only 转换项目 sync_enabled 全部置 0（含历史手动开启过的）；
    2) 清理本地只读镜像缓存（cleanup_local_mirror；不动转换副本与线上）。
    两步各自 try/except：本地收尾失败不影响「线上已完结」的事实，结果里如实返回。
    """
    pid = str(online_pid)
    _ensure_project_columns(db)
    converted_pids: list[str] = []
    sync_disabled_pids: list[str] = []
    try:
        rows = db.query_all(
            "SELECT pid, COALESCE(sync_enabled, 0) AS se FROM project WHERE mode = 'local_only' AND origin_online_pid = ?",
            (pid,),
        )
        converted_pids = [str(r["pid"]) for r in rows]
        sync_disabled_pids = [str(r["pid"]) for r in rows if _safe_int(r["se"]) != 0]
        if sync_disabled_pids or converted_pids:
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE project SET sync_enabled = 0, updated_at = ? WHERE mode = 'local_only' AND origin_online_pid = ?",
                    (now_ms(), pid),
                )
    except Exception:  # noqa: BLE001
        logger.exception("finish: 关闭转换项目同步失败 online_pid=%s", pid)

    cleanup_ok = True
    cleanup: dict[str, Any] = {}
    try:
        from .online_bridge import cleanup_local_mirror

        cleanup = cleanup_local_mirror(db, storage, pid) or {}
    except Exception as exc:  # noqa: BLE001
        cleanup_ok = False
        logger.exception("finish: 清理本地镜像缓存失败 online_pid=%s", pid)
        cleanup = {"ok": False, "error": str(exc)[:200]}
    return {
        "local_cleaned": cleanup_ok,
        "mirror_cleaned": bool(cleanup.get("cleaned")),
        "local_cleanup": cleanup,
        "converted_local_pids": converted_pids,
        "sync_disabled_pids": sync_disabled_pids,
    }


def _map_finish_error(exc: OnlineHttpError, online_pid: str) -> ApiError:
    common = _map_common(exc, "完结此线上项目")
    if common is not None:
        return common
    code = _error_code(exc)
    err_name = _error_name(exc)
    msg = _detail_message(exc)
    if code == 4002 or err_name == "ProjectFinishedError":
        return _api_error(409, "ONLINE_FINISH_ALREADY_DONE", "线上项目已完结，无需重复操作", online_pid=online_pid)
    nf = _map_not_found(exc)
    if nf is not None:
        return nf
    if exc.status == 423 or code == 10130 or err_name == "ExportRequiredBeforeFinishError":
        return _api_error(
            423,
            "ONLINE_FINISH_EXPORT_REQUIRED",
            "线上项目还没有可用的完结导出，无法完结；线上项目未受影响，请重试（会自动重新生成导出，不下载文件）",
            online_pid=online_pid,
        )
    if exc.status == 409 or code == 10103 or err_name == "ConfirmRequiredError":
        return _api_error(
            409,
            "ONLINE_FINISH_CHALLENGE_INVALID",
            "算术题答案错误或题目已过期，请重新获取题目后再试（线上项目未受影响）",
            online_pid=online_pid,
        )
    return _map_upstream(
        exc,
        code="ONLINE_FINISH_FAILED",
        message="完结线上项目失败",
        hint="；线上项目未受影响，请稍后重试",
    )


def finish_online_project(
    db: Database,
    provider: OnlineProvider,
    storage: Any,
    online_pid: str,
    *,
    challenge_id: Any = None,
    answer: Any = None,
    export_id: Any = None,
) -> dict[str, Any]:
    """完结并删除线上项目（keep_files=false，不保留线上文件），成功后做本地收尾。

    - 始终以本次 finish-precheck 的 export_id 为准（忽略客户端传入的 export_id，避免旧值/跨项目值）；
    - 未导出 / 答案缺失 / 凭据缺失在本地先拦（422），线上 423/10130、409/10103 映射成中文错误；
    - 线上已完结（status!=0，或 DELETE 返回 4002）→ 幂等成功，仍执行本地收尾；
    - 只有确认完结后才清理镜像/关闭同步。
    """
    pid = str(online_pid)
    pre = get_finish_precheck(provider, pid)
    project_status = _project_status(pre)

    if project_status != 0:
        local = finalize_local_after_finish(db, storage, pid)
        return {
            "ok": True,
            "finished": True,
            "already_finished": True,
            "online_pid": pid,
            "export_id": pre.get("export_id"),
            "export_type": pre.get("export_type"),
            "message": "线上项目此前已完结；已关闭本地同步并清理镜像缓存",
            **local,
        }

    exp_id = str(pre.get("export_id") or "") if pre.get("exported") else ""
    if not exp_id:
        raise _api_error(
            423,
            "ONLINE_FINISH_EXPORT_REQUIRED",
            "线上项目还没有已成功的全本导出，无法完结；请先完成自动生成导出（不会下载文件）后重试",
            online_pid=pid,
        )

    cid = str(challenge_id or "").strip()
    if not cid:
        raise _api_error(422, "ONLINE_FINISH_CHALLENGE_REQUIRED", "缺少算术题凭据，请重新获取题目后再试", online_pid=pid)
    normalized = normalize_finish_answer(answer)
    if normalized is None:
        if answer is None or str(answer).strip() == "":
            raise _api_error(422, "ONLINE_FINISH_ANSWER_REQUIRED", "请输入算术题的答案后再确认完结", online_pid=pid)
        raise _api_error(422, "ONLINE_FINISH_ANSWER_INVALID", "算术题答案需为整数（例如 85），请重新输入", online_pid=pid)

    requested_export = str(export_id or "").strip()
    if requested_export and requested_export != exp_id:
        logger.info("finish: 客户端 export_id=%s 与 precheck 最新 export_id=%s 不一致，使用服务端最新值", requested_export, exp_id)

    body = {"keep_files": False, "export_id": exp_id, "challenge_id": cid, "answer": normalized}
    try:
        resp = provider.request("DELETE", f"/v1/projects/{pid}", body)
    except OnlineHttpError as exc:
        mapped = _map_finish_error(exc, pid)
        if mapped.code == "ONLINE_FINISH_ALREADY_DONE":
            local = finalize_local_after_finish(db, storage, pid)
            return {
                "ok": True,
                "finished": True,
                "already_finished": True,
                "online_pid": pid,
                "export_id": exp_id,
                "export_type": pre.get("export_type"),
                "message": "线上项目已完结；已关闭本地同步并清理镜像缓存",
                **local,
            }
        raise mapped from exc

    if resp.status_code >= 400:
        mapped = _map_finish_error(_exc_from_response(resp), pid)
        if mapped.code == "ONLINE_FINISH_ALREADY_DONE":
            local = finalize_local_after_finish(db, storage, pid)
            return {
                "ok": True,
                "finished": True,
                "already_finished": True,
                "online_pid": pid,
                "export_id": exp_id,
                "export_type": pre.get("export_type"),
                "message": "线上项目已完结；已关闭本地同步并清理镜像缓存",
                **local,
            }
        raise mapped

    # 只有 DELETE 确认成功后才做本地收尾
    local = finalize_local_after_finish(db, storage, pid)
    return {
        "ok": True,
        "finished": True,
        "already_finished": False,
        "online_pid": pid,
        "export_id": exp_id,
        "export_type": pre.get("export_type"),
        "message": "线上项目已完结并删除",
        **local,
    }
