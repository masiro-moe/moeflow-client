"""人工编辑端点 → 手动同步 outbox 的挂接小工具（task-291）。

`v1compat.py` / `boxes.py` / `translations.py` / `typeset_fonts.py` / `local_fonts.py` 的人工编辑
处理函数在**成功写库之后**调用这里的函数；本模块只做「是否人工来源 + 项目是否已镜像绑定」判断，
然后委托 `upload.manual_sync.ManualSyncManager.enqueue`。任何异常都被吞掉：同步失败/入队失败
**绝不影响**本地编辑的响应。

与 `web-kana-sync` 约定的来源标识（见会话）：
* 请求头 ``X-MoeFlow-Manual: 0 | false | auto | automation`` → 非人工（不入队）；
* query ``manual=0`` → 非人工；
* 请求头 ``X-MoeFlow-Manual: 1 | true | manual`` 或缺省 → 人工（默认）。
"""

from __future__ import annotations

from typing import Any

from fastapi import Request

from .. import upload as _upload_pkg  # noqa: F401 - 确认包可导入
from ..upload.manual_sync import FONT_EDIT_FIELDS, is_manual_source

__all__ = [
    "sync_manager",
    "is_manual_request",
    "enqueue_manual",
    "source_touched",
    "translation_touched",
    "project_touched",
    "target_touched",
    "typeset_touched",
    "font_touched",
    "rank_touched",
    "files_touched",
]

def sync_manager(request: Any) -> Any:
    """取 app 上的 ManualSyncManager；测试/旧 app 没有 → None（钩子静默跳过）。"""
    try:
        app = getattr(request, "app", None)
        state = getattr(app, "state", None)
        return getattr(state, "manual_sync", None)
    except Exception:  # noqa: BLE001
        return None


def is_manual_request(request: Any, *, http: bool = False) -> bool:
    """当前 HTTP 请求是否来自「人工编辑」（默认是；显式标 0/auto 或 query manual=0 → 否）。

    说明：HTTP 线程可能复用「上次设了 manual_source('automation') 的线程」（FastAPI 同步端点
    在线程池里跑）→ **HTTP 请求只看请求头/query，不看线程局部**；只有无请求对象（纯函数/后台
    直接调用）时才回退 ``is_manual_source()``。自动化后台线程直接写 DB，不经 HTTP 人工端点。
    """
    if request is None:
        return is_manual_source()
    try:
        header = request.headers.get("x-moeflow-manual")
    except Exception:  # noqa: BLE001
        header = None
    if header is not None:
        value = str(header).strip().lower()
        if value in ("0", "false", "no", "off", "auto", "automation", "batch"):
            return False
        if value in ("1", "true", "yes", "on", "manual"):
            return True
    try:
        query = request.query_params
        if query is not None:
            raw = str(query.get("manual", "")).strip().lower()
            if raw in ("0", "false", "no", "off"):
                return False
    except Exception:  # noqa: BLE001
        pass
    if http:
        # HTTP 端点：只看显式请求头/query（FastAPI 同步端点在线程池里复用线程，
        # 线程局部可能残留别的请求的自动化标记；不带头的请求一律视为人工）
        return True
    return is_manual_source()


def _manager_for(request: Any, manager: Any) -> Any:
    return manager if manager is not None else sync_manager(request)


def _proceed(request: Any, manager: Any) -> Any:
    if not is_manual_request(request, http=True):
        return None
    mgr = _manager_for(request, manager)
    if mgr is None:
        return None
    return mgr


# ---------------------------------------------------------------------------
# 各人工编辑端点调用（成功后）
# ---------------------------------------------------------------------------
def source_touched(
    db: Any,
    slid: str,
    *,
    request: Request | None = None,
    manager: Any = None,
    fields: dict[str, Any] | None = None,
) -> int | None:
    """本地 source 被人工修改（原文内容 / 坐标 / 框内外 / 顶点）→ 入队。"""
    try:
        mgr = _proceed(request, manager)
        if mgr is None:
            return None
        row = db.query_one(
            "SELECT s.slid, s.sid, f.pid AS pid FROM source s JOIN file f ON f.fid = s.fid WHERE s.slid = ?",
            (slid,),
        )
        if row is None or not row["sid"]:
            return None
        return mgr.enqueue(str(row["pid"]), "source", str(slid), {"fields": sorted(fields or {})})
    except Exception:  # noqa: BLE001 - 钩子绝不抛
        return None


def translation_touched(
    db: Any,
    tlid: str | None,
    *,
    slid: str | None = None,
    language: str | None = None,
    request: Request | None = None,
    manager: Any = None,
    kind: str = "translation",
    deleted_tlid: str | None = None,
) -> int | None:
    """本地译文被人工新增 / 修改 / 删除 → 入队；``kind='proofread'`` 为校对/选定。

    * 删除路径（行已不在 DB）：用 ``deleted_tlid`` + ``slid`` / ``language`` 入队一条
      **空内容** translation（服务端 ``POST .../translations`` content='' = 删除我的译文）。
      本地 ``sid`` 可能 UNIQUE 且被删（极少见）；此时只推空内容，不保留本地幽灵行。
    * 行还在 → 按其 ``tlid`` 入队（去抖合并）。
    """
    try:
        mgr = _proceed(request, manager)
        if mgr is None:
            return None
        row = None
        if tlid and tlid != "deleted":
            row = db.query_one(
                "SELECT t.tlid, t.slid, t.target_language, t.content, t.proofread_content, t.selected, "
                "s.sid AS server_sid, f.pid AS pid FROM translation t JOIN source s ON s.slid = t.slid "
                "JOIN file f ON f.fid = s.fid WHERE t.tlid = ?",
                (tlid,),
            )
        if row is not None:
            pid = str(row["pid"])
            payload: dict[str, Any] = {"target_language": row["target_language"], "slid": row["slid"]}
            if kind == "proofread":
                payload["selected"] = bool(row["selected"])
                if row["proofread_content"]:
                    payload["proofread_content"] = str(row["proofread_content"])
            return mgr.enqueue(pid, kind, str(row["tlid"]), payload)
        # --- 删除路径（本地行已删）---
        source_row = None
        if slid:
            source_row = db.query_one(
                "SELECT s.slid, s.sid AS server_sid, s.blank, s.content, f.pid AS pid FROM source s "
                "JOIN file f ON f.fid = s.fid WHERE s.slid = ?",
                (slid,),
            )
        if source_row is None or not language:
            return None
        ref = str(deleted_tlid or "deleted")
        payload = {
            "target_language": str(language),
            "slid": str(slid),
            "deleted": True,
            "hide_in_list": True,  # 仅用于 outbox；_push_translation 用 source 兜底，不展示原译文内容
        }
        return mgr.enqueue(str(source_row["pid"]), "translation", ref, payload)
    except Exception:  # noqa: BLE001 - 钩子绝不抛
        return None


def project_touched(
    db: Any, pid: str, fields: list[str] | None = None, *, request: Request | None = None, manager: Any = None
) -> int | None:
    try:
        mgr = _proceed(request, manager)
        if mgr is None:
            return None
        row = db.query_one("SELECT pid, name, intro, source_language FROM project WHERE pid = ?", (pid,))
        if row is None:
            return None
        wanted = set(fields or ["name", "intro", "source_language"])
        payload = {k: row[k] for k in ("name", "intro", "source_language") if k in wanted}
        return mgr.enqueue(str(pid), "project", str(pid), payload)
    except Exception:  # noqa: BLE001
        return None


def target_touched(db: Any, pid: str, language: str, *, request: Request | None = None, manager: Any = None) -> int | None:
    try:
        mgr = _proceed(request, manager)
        if mgr is None:
            return None
        return mgr.enqueue(str(pid), "target", str(language), {"language": str(language)})
    except Exception:  # noqa: BLE001
        return None


def typeset_touched(
    db: Any, pid: str, slid: str, language: str, *, request: Request | None = None, manager: Any = None
) -> int | None:
    """本地 `typeset_font` 行被人工保存（PUT typeset-fonts 逐条 / 清除）→ 入队（按 (slid, language) 去抖合并）。"""
    try:
        mgr = _proceed(request, manager)
        if mgr is None:
            return None
        src = db.query_one("SELECT sid AS server_sid FROM source WHERE slid = ?", (slid,))
        server_source_id = src["server_sid"] if src is not None and src["server_sid"] else None
        return mgr.enqueue(
            str(pid),
            "typeset",
            f"{slid}@{language}",
            {"slid": slid, "target_language": language, "server_source_id": server_source_id},
        )
    except Exception:  # noqa: BLE001
        return None


def rank_touched(
    db: Any,
    slid: str,
    *,
    next_server_id: str | None = None,
    request: Request | None = None,
    manager: Any = None,
) -> int | None:
    """人工调整框顺序（rerank）→ 入队 source 变更（_push_source 会带当前本地状态，rank 由服务端 move_ahead 落）。"""
    try:
        mgr = _proceed(request, manager)
        if mgr is None:
            return None
        row = db.query_one(
            "SELECT s.slid, s.sid, f.pid AS pid FROM source s JOIN file f ON f.fid = s.fid WHERE s.slid = ?", (slid,)
        )
        if row is None or not row["sid"]:
            return None
        return mgr.enqueue(str(row["pid"]), "source", str(slid), {"fields": ["rank"], "next_server_id": next_server_id})
    except Exception:  # noqa: BLE001
        return None


def font_touched(
    db: Any, fiid: str, payload: dict[str, Any] | None = None, *, request: Request | None = None, manager: Any = None
) -> int | None:
    """团队字体库条目被人工修改 → 入队（按 fiid；只有 `journal.fonts` 里映射到 server font id 的才推）。"""
    try:
        mgr = _proceed(request, manager)
        if mgr is None:
            return None
        if not fiid:
            return None
        body: dict[str, Any] = {}
        for key in FONT_EDIT_FIELDS:
            if isinstance(payload, dict) and key in payload and payload[key] is not None:
                body[key] = payload[key]
        if not body:
            return None
        return mgr.enqueue(None, "font", str(fiid), body) if False else mgr.enqueue_font(str(fiid), body)
    except Exception:  # noqa: BLE001
        return None


def files_touched(pid: str | None, *, request: Request | None = None, manager: Any = None) -> int | None:
    """task-69：绑定项目本地图片新增/删除/替换 → 入队文件级增量同步。

    与其它 ``*_touched`` 不同：不按“人工来源”过滤——图片导入/删除/ebook 导入都是用户可见的
    本地数据变化，绑定项目必须同步（否则界面会假“已同步”）。是否入队由 manager 再判绑定
    （mode=mirrored + sid）；未登录也会入队，让 worker 落成可见的 needs_attention。
    """
    try:
        mgr = _manager_for(request, manager)
        if mgr is None or not pid:
            return None
        return mgr.enqueue_files(str(pid))
    except Exception:  # noqa: BLE001
        return None
