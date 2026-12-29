"""译文（`/local/v1/workspace/sources/{slid}/translations`）—— P1 上传编排的数据源。

为什么 P1 才加：P0 只做"建项目 / 导图 / 画框"，本地没有译文可传；但上传编排
（`离线工作区与上传同步.md` §3.2 阶段 7）必须能传译文，否则"上传完整项目"是假的。
所以这里补**最小**的一条本地写链路，语义与服务器
`POST /v1/sources/<source_id>/translations` 完全对齐：

    content 为空 = 删除"我的译文"；否则 upsert（一条原文 × 一个目标语言一条）

不做的事（留给 P2 的译文编辑器 / 术语库）：多用户、校对、选定、机器翻译标记。
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends

from ..db import Database, now_ms
from ..errors import ApiError
from ..ids import PREFIX_TRANSLATION, new_id
from ..models import TranslationIn, TranslationOut, TranslationsResponse
from .deps import get_db, require_source

router = APIRouter(prefix="/workspace/sources", tags=["translations"])


def _translation_out(row) -> TranslationOut:
    return TranslationOut(
        slid=row["slid"],
        tlid=row["tlid"],
        sid=row["sid"],
        target_language=row["target_language"],
        content=row["content"],
        updated_at=row["updated_at"],
    )


def _project_target_languages(db: Database, fid: str) -> list[str]:
    row = db.query_one(
        "SELECT p.target_languages_json AS langs FROM project p JOIN file f ON f.pid = p.pid WHERE f.fid = ?",
        (fid,),
    )
    if row is None:  # pragma: no cover - 由 require_source 之后必然存在
        return []
    try:
        parsed = json.loads(row["langs"] or "[]")
    except json.JSONDecodeError:  # pragma: no cover
        return []
    return [str(x) for x in parsed] if isinstance(parsed, list) else []


def _require_language_allowed(db: Database, slid: str, language: str) -> None:
    row = db.query_one(
        "SELECT f.fid AS fid FROM source s JOIN file f ON f.fid = s.fid WHERE s.slid = ?", (slid,)
    )
    allowed = _project_target_languages(db, row["fid"]) if row else []
    if language not in allowed:
        raise ApiError(
            422,
            "TARGET_LANGUAGE_NOT_CONFIGURED",
            f"项目未配置目标语言 {language!r}：建项目时请带上 target_languages（当前 {allowed}）",
            target_language=language,
            allowed=allowed,
        )


@router.get("/{slid}/translations", response_model=TranslationsResponse)
def list_translations(slid: str, db: Database = Depends(get_db)) -> TranslationsResponse:
    require_source(db, slid)
    rows = db.query_all(
        "SELECT * FROM translation WHERE slid = ? ORDER BY target_language", (slid,)
    )
    items = [_translation_out(r) for r in rows]
    return TranslationsResponse(slid=slid, items=items, total=len(items))


@router.put("/{slid}/translations", response_model=TranslationOut)
def put_translation(
    slid: str, payload: TranslationIn, db: Database = Depends(get_db)
) -> TranslationOut:
    """upsert 我的译文；`content` 为空 = 删除（与服务器语义一致）。"""
    require_source(db, slid)
    language = payload.target_language.strip()
    _require_language_allowed(db, slid, language)
    content = payload.content
    ts = now_ms()

    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT * FROM translation WHERE slid = ? AND target_language = ?", (slid, language)
        ).fetchone()
        if content.strip() == "":
            if existing is not None:
                conn.execute("DELETE FROM translation WHERE tlid = ?", (existing["tlid"],))
            return TranslationOut(
                slid=slid,
                target_language=language,
                content="",
                tlid=None if existing is None else existing["tlid"],
                deleted=True,
                updated_at=ts,
            )
        if existing is None:
            tlid = new_id(PREFIX_TRANSLATION)
            conn.execute(
                "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, selected, updated_at, dirty) "
                "VALUES (?, NULL, ?, ?, ?, ?, ?, ?, 1)",
                (tlid, slid, language, content, payload.proofread_content or "", 1 if payload.selected else 0, ts),
            )
        else:
            tlid = existing["tlid"]
            conn.execute(
                "UPDATE translation SET content = ?, proofread_content = ?, selected = ?, updated_at = ?, dirty = 1 WHERE tlid = ?",
                (content, payload.proofread_content if payload.proofread_content is not None else (existing["proofread_content"] or ""),
                 1 if (payload.selected if payload.selected is not None else bool(existing["selected"])) else 0, ts, tlid),
            )
    row = db.query_one("SELECT * FROM translation WHERE tlid = ?", (tlid,))
    assert row is not None  # 刚写入
    return _translation_out(row)