"""嵌字字体数据集 `typeset_font` 本地端点（task-151；契约 `15-client/嵌字字体-数据集.md`）。

与 web `GET/PUT /v1/projects/{project_id}/typeset-fonts` **同路径同契约**（本地前缀 `/local/v1`）：

* `GET  /projects/{pid}/typeset-fonts?target_id=<本地目标 id 或语言 code>` → `{items:[...]}`（只返回已保存行）；
* `PUT  /projects/{pid}/typeset-fonts` `{target_id, items:[{source_id, ...9 choice 字段}]}` → 逐条 upsert
  （唯一键 `(slid, target_language)`）；**全默认空 choice → 删除该行**；`{message:"保存成功", saved, deleted}`。

数据模型：**原文一份多语言共享**（`source.content` 不动，本表不复制原文）；**字体选择按目标语言独立**
（`target_language` + `pid`，`target_id` 在响应里由 `views.local_target_id(pid, lang)` 派生，不落库）。
存储表 `typeset_font` 见 `db.py`（`slid REFERENCES source(slid) ON DELETE CASCADE`；删 source/file/project 自动清）。

删除级联（另有显式 DELETE，双保险）：
* `DELETE /local/v1/targets/{tid}` → 删该语言全部 `typeset_font` 行（其它语言 / 原文保留），见 `v1compat.delete_target`；
* `DELETE /local/v1/sources/{sid}` → 删该 source 行，见 `v1compat.delete_source`；
* `DELETE /local/v1/files/{fid}` → 其 sources 的行（显式 + FK CASCADE），见 `v1compat.delete_file`；
* `DELETE /local/v1/projects/{pid}` → 随 project/source CASCADE + 显式 DELETE，见 `workspace.delete_project`；
* 本地**没有**「完结项目」接口（`status` 恒 0）；导出只写 `output`/`exports/`，不删 source/translation/typeset_font →
  「保留数据只删文件」语义下字体行保留（见 REPORT-client.md）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from ..db import Database, now_ms
from ..errors import ApiError
from ..ids import PREFIX_SOURCE, PREFIX_TYPESET_FONT, new_id
from . import v1views as views
from .deps import get_db, parse_local_id, require_project
from .v1compat import _resolve_target

router = APIRouter(tags=["typeset-fonts"])

TYPESET_FONT_ID_PREFIX = PREFIX_TYPESET_FONT
MAX_ORIGINAL_TEXT = 20000
MAX_KEY_LENGTH = 300
MAX_WEIGHT_LENGTH = 20
_WEIGHT_CHOICES = {"L", "R", "M", "B", "H"}

#: 9 个 choice 字段（顺序与契约表一致；`source_id` / `target_id` 不放进 choice）
CHOICE_FIELDS: tuple[str, ...] = (
    "original_text",
    "original_family_key",
    "original_dsig",
    "original_auto",
    "weight",
    "replacement_family_key",
    "replacement_dsig",
    "replacement_weight",
    "replacement_manual",
)


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------
class TypesetFontItemIn(BaseModel):
    """一条字体选择（缺失字段按契约默认：original_text=""、weight="R"、布尔 false、可空 null）。"""

    source_id: str = Field(min_length=1, max_length=64)
    original_text: str | None = Field(default="", max_length=MAX_ORIGINAL_TEXT)
    original_family_key: str | None = Field(default=None, max_length=MAX_KEY_LENGTH)
    original_dsig: str | None = Field(default=None, max_length=MAX_KEY_LENGTH)
    original_auto: bool = False
    weight: str | None = Field(default="R", max_length=MAX_WEIGHT_LENGTH)
    replacement_family_key: str | None = Field(default=None, max_length=MAX_KEY_LENGTH)
    replacement_dsig: str | None = Field(default=None, max_length=MAX_KEY_LENGTH)
    replacement_weight: str | None = Field(default=None, max_length=MAX_WEIGHT_LENGTH)
    replacement_manual: bool = False


class TypesetFontPutIn(BaseModel):
    target_id: str = Field(min_length=1, max_length=64)
    items: list[TypesetFontItemIn] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 规范化 / 视图 / DB helpers
# ---------------------------------------------------------------------------
def _none_if_blank(value: str | None) -> str | None:
    """可空字符串：None / "" / 空白 → None（契约默认 null）。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _clean_weight(value: str | None) -> str:
    """字重：None/"" → 默认 "R"；单字母 L/R/M/B/H 统一大写；其它原样（宽松，避免误伤前端自定义值）。"""
    text = "" if value is None else str(value).strip()
    if not text:
        return "R"
    if len(text) == 1 and text.upper() in _WEIGHT_CHOICES:
        return text.upper()
    return text


def _clean_choice(item: TypesetFontItemIn) -> dict[str, Any]:
    """规范化 9 个 choice 字段（空文本→""；可空串→None；weight 默认 R）。"""
    original_text = "" if item.original_text is None else str(item.original_text)
    if not original_text.strip():
        original_text = ""
    return {
        "original_text": original_text,
        "original_family_key": _none_if_blank(item.original_family_key),
        "original_dsig": _none_if_blank(item.original_dsig),
        "original_auto": bool(item.original_auto),
        "weight": _clean_weight(item.weight),
        "replacement_family_key": _none_if_blank(item.replacement_family_key),
        "replacement_dsig": _none_if_blank(item.replacement_dsig),
        "replacement_weight": _none_if_blank(item.replacement_weight),
        "replacement_manual": bool(item.replacement_manual),
    }


def _is_default_choice(choice: dict[str, Any]) -> bool:
    """全默认空 choice（等价「清除该框字体选择」）→ 不落行 / 删行。"""
    return (
        not choice["original_text"]
        and choice["original_family_key"] is None
        and choice["original_dsig"] is None
        and not choice["original_auto"]
        and choice["weight"] == "R"
        and choice["replacement_family_key"] is None
        and choice["replacement_dsig"] is None
        and choice["replacement_weight"] is None
        and not choice["replacement_manual"]
    )


def _item_api(row: Any, pid: str) -> dict[str, Any]:
    """DB row → 契约 JSON（snake_case；id/source_id/target_id + 9 choice 字段）。"""
    return {
        "id": str(row["tlfid"]),
        "source_id": str(row["slid"]),
        "target_id": views.local_target_id(pid, str(row["target_language"])),
        "original_text": str(row["original_text"] or ""),
        "original_family_key": row["original_family_key"],
        "original_dsig": row["original_dsig"],
        "original_auto": bool(row["original_auto"]),
        "weight": str(row["weight"] or "R"),
        "replacement_family_key": row["replacement_family_key"],
        "replacement_dsig": row["replacement_dsig"],
        "replacement_weight": row["replacement_weight"],
        "replacement_manual": bool(row["replacement_manual"]),
    }


def _require_sources_in_project(db: Database, pid: str, items: list[TypesetFontItemIn]) -> None:
    """校验所有 source_id 属于该项目（先全量校验再写：一条非法 → 整单拒绝，不半写）。"""
    seen: set[str] = set()
    for index, item in enumerate(items):
        slid = item.source_id.strip()
        if not slid:
            raise ApiError(
                422,
                "TYPESET_FONT_SOURCE_INVALID",
                f"items[{index}].source_id 不能为空",
                field="source_id",
                index=index,
            )
        if slid in seen:
            continue
        seen.add(slid)
        parse_local_id(slid, PREFIX_SOURCE, "原文")  # 非 s_<ULID> → 400 LOCAL_ID_INVALID
        row = db.query_one(
            "SELECT s.slid, f.pid AS pid FROM source s JOIN file f ON f.fid = s.fid WHERE s.slid = ?",
            (slid,),
        )
        if row is None:
            raise ApiError(404, "SOURCE_NOT_FOUND", f"本地原文不存在: {slid}", slid=slid)
        if str(row["pid"]) != pid:
            raise ApiError(
                422,
                "TYPESET_FONT_SOURCE_NOT_IN_PROJECT",
                f"原文不属于该项目：{slid}（source 属于 {row['pid']}，请求项目 {pid}）",
                source_id=slid,
                project_id=pid,
                index=index,
            )


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------
@router.get("/projects/{pid}/typeset-fonts", summary="某目标语言的嵌字字体选择（只返回已保存行）")
def list_typeset_fonts(
    pid: str,
    target_id: str | None = Query(default=None, description="本地目标 id（t_…）或语言 code；必填"),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    require_project(db, pid)
    lang = _resolve_target(db, pid, target_id, required=True)
    assert lang is not None  # required=True 保证
    rows = db.query_all(
        "SELECT tf.* FROM typeset_font tf "
        "JOIN source s ON s.slid = tf.slid JOIN file f ON f.fid = s.fid "
        "WHERE tf.pid = ? AND tf.target_language = ? AND f.pid = ? "
        "ORDER BY f.fid, s.rank, tf.tlfid",
        (pid, lang, pid),
    )
    return {"items": [_item_api(row, pid) for row in rows]}


@router.put("/projects/{pid}/typeset-fonts", summary="保存嵌字字体选择（逐条 upsert；全默认空 choice 删行）")
def put_typeset_fonts(
    pid: str,
    payload: TypesetFontPutIn,
    db: Database = Depends(get_db),
    request: Request = None,  # type: ignore[assignment]  # FastAPI 自动注入
) -> dict[str, Any]:
    require_project(db, pid)
    lang = _resolve_target(db, pid, payload.target_id, required=True)
    assert lang is not None
    _require_sources_in_project(db, pid, payload.items)

    ts = now_ms()
    saved = 0
    deleted = 0
    with db.transaction() as conn:
        for item in payload.items:
            slid = item.source_id.strip()
            choice = _clean_choice(item)
            if _is_default_choice(choice):
                # 等价清空：全默认空 choice → 删除该 (source, target) 行（不存在则无操作）
                cur = conn.execute(
                    "DELETE FROM typeset_font WHERE slid = ? AND target_language = ?",
                    (slid, lang),
                )
                if cur.rowcount:
                    deleted += 1
                continue
            existing = conn.execute(
                "SELECT tlfid FROM typeset_font WHERE slid = ? AND target_language = ?",
                (slid, lang),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, "
                    "original_family_key, original_dsig, original_auto, weight, replacement_family_key, "
                    "replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    (
                        new_id(TYPESET_FONT_ID_PREFIX),
                        pid,
                        slid,
                        lang,
                        choice["original_text"],
                        choice["original_family_key"],
                        choice["original_dsig"],
                        1 if choice["original_auto"] else 0,
                        choice["weight"],
                        choice["replacement_family_key"],
                        choice["replacement_dsig"],
                        choice["replacement_weight"],
                        1 if choice["replacement_manual"] else 0,
                        ts,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE typeset_font SET pid = ?, original_text = ?, original_family_key = ?, "
                    "original_dsig = ?, original_auto = ?, weight = ?, replacement_family_key = ?, "
                    "replacement_dsig = ?, replacement_weight = ?, replacement_manual = ?, "
                    "updated_at = ?, dirty = 1 WHERE tlfid = ?",
                    (
                        pid,
                        choice["original_text"],
                        choice["original_family_key"],
                        choice["original_dsig"],
                        1 if choice["original_auto"] else 0,
                        choice["weight"],
                        choice["replacement_family_key"],
                        choice["replacement_dsig"],
                        choice["replacement_weight"],
                        1 if choice["replacement_manual"] else 0,
                        ts,
                        str(existing["tlfid"]),
                    ),
                )
            saved += 1

    # task-291：人工逐框选定/清空字体（事务已提交）→ 入队即时上推（按 (slid, lang) 去抖合并）
    try:
        from .manual_sync_hooks import is_manual_request, typeset_touched  # noqa: PLC0415

        if payload.items and _manual_request_ok_for_typeset(request):
            for item in payload.items:
                typeset_touched(db, pid, item.source_id.strip(), lang, request=request)
    except Exception:  # noqa: BLE001
        pass
    return {"message": "保存成功", "saved": saved, "deleted": deleted}


def _manual_request_ok_for_typeset(request: Any) -> bool:
    try:
        from .manual_sync_hooks import is_manual_request  # noqa: PLC0415

        return bool(is_manual_request(request, http=True))
    except Exception:  # noqa: BLE001
        return False
