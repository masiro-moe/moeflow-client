"""task-247：客户端本地项目维护 —— 删除项目 / 清空标注 / 清空译文（含校对）/ 清空字体配置 / 清空原文。

路由（/local/v1，仅本地客户端）：
  GET    /projects/{pid}/clear-preview   → 各可清空项当前数量（确认弹窗用）
  POST   /projects/{pid}/clear           → body {"scope": "annotations"|"translations"|"fonts"|"source"}
  DELETE /projects/{pid}                 → 删除本地项目（同 `/workspace/projects/{pid}`；默认保留原图 blob）

语义（均为**不可恢复**的本地数据操作）：
  * annotations 清空标注：删除本项目全部 source 行（框/标注）；其 translation / typeset_font 随 FK 级联删除
    （source 是框、原文、译文、字体配置的共同宿主）。
  * translations 清空译文（包含校对）：删除本项目全部 translation 行（含 proofread_content 校对内容与 selected 选定）。
  * fonts 清空字体配置：删除本项目全部 typeset_font 行（各语言的嵌字字体选择；字库 font_identity 不动）。
  * source 清空原文：把本项目 source.content 置空（保留框/译文/字体配置）。

* 不删除导出文件（output 行 / exports 文件）；需要时可在导出页删除或重新导出。
* 删除项目：与 `DELETE /local/v1/workspace/projects/{pid}` 同一实现（project → file → source → translation →
  typeset_font / chapter / output 级联；`purge=true` 才删 storage 里无引用的原图）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from ..errors import ApiError
from ..models import DeleteResult
from . import workspace
from .deps import get_db, get_storage, require_project

router = APIRouter(tags=["project-ops"])

CLEAR_SCOPES = ("annotations", "translations", "fonts", "source")

_SOURCE_PID = "f.pid = ?"
_JOIN_SOURCE_FILE = "FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?"
_JOIN_TRANSLATION = (
    "FROM translation t JOIN source s ON s.slid = t.slid "
    "JOIN file f ON f.fid = s.fid WHERE f.pid = ?"
)


def _counts(db: Any, pid: str) -> dict[str, int]:
    """本项目各可清空项的数量（`clear-preview` / clear 返回共用）。"""
    def one(sql: str, params: tuple = (pid,)) -> int:
        row = db.query_one(sql, params)
        return int(row["n"]) if row is not None else 0

    return {
        "files": one("SELECT COUNT(*) AS n FROM file WHERE pid = ?", (pid,)),
        "annotations": one(f"SELECT COUNT(*) AS n {_JOIN_SOURCE_FILE}"),
        "source_with_content": one(
            f"SELECT COUNT(*) AS n {_JOIN_SOURCE_FILE} AND COALESCE(s.content, '') <> ''"
        ),
        "translations": one(f"SELECT COUNT(*) AS n {_JOIN_TRANSLATION}"),
        "translations_checked": one(
            f"SELECT COUNT(*) AS n {_JOIN_TRANSLATION} "
            "AND (COALESCE(t.selected, 0) = 1 OR COALESCE(t.proofread_content, '') <> '')"
        ),
        "typeset_fonts": one("SELECT COUNT(*) AS n FROM typeset_font WHERE pid = ?"),
    }


@router.get("/projects/{pid}/clear-preview")
def clear_preview(pid: str, db=Depends(get_db)) -> dict[str, Any]:
    """清空操作前的数量统计（确认弹窗显示用）。"""
    require_project(db, pid)
    return {"pid": pid, "counts": _counts(db, pid)}


@router.post("/projects/{pid}/clear")
def clear_project(
    pid: str, payload: dict[str, Any] | None = None, db=Depends(get_db)
) -> dict[str, Any]:
    """清空本项目的一项数据（`scope` 见 `CLEAR_SCOPES`）；返回实际删除/更新数量。"""
    body = payload if isinstance(payload, dict) else {}
    scope = str(body.get("scope") or "").strip().lower()
    if scope not in CLEAR_SCOPES:
        raise ApiError(
            422,
            "PROJECT_CLEAR_INVALID",
            f"scope 必须是 {' / '.join(CLEAR_SCOPES)} 之一，收到 {body.get('scope')!r}",
        )
    require_project(db, pid)
    before = _counts(db, pid)
    cleared: dict[str, int] = {}
    with db.transaction() as conn:
        if scope == "annotations":
            # 删 source（框）→ translation / typeset_font 随 FK ON DELETE CASCADE 一并清理
            cur = conn.execute(
                "DELETE FROM source WHERE fid IN (SELECT fid FROM file WHERE pid = ?)",
                (pid,),
            )
            cleared = {"annotations": int(cur.rowcount or 0)}
        elif scope == "translations":
            cur = conn.execute(
                "DELETE FROM translation WHERE slid IN ("
                " SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?)",
                (pid,),
            )
            cleared = {"translations": int(cur.rowcount or 0)}
        elif scope == "fonts":
            cur = conn.execute("DELETE FROM typeset_font WHERE pid = ?", (pid,))
            cleared = {"typeset_fonts": int(cur.rowcount or 0)}
        elif scope == "source":
            cur = conn.execute(
                "UPDATE source SET content = '' WHERE fid IN (SELECT fid FROM file WHERE pid = ?)",
                (pid,),
            )
            cleared = {"source_cleared": int(cur.rowcount or 0)}
    after = _counts(db, pid)
    return {
        "ok": True,
        "pid": pid,
        "scope": scope,
        "cleared": cleared,
        "before": before,
        "counts": after,
    }


@router.delete("/projects/{pid}", response_model=DeleteResult)
def delete_local_project(
    pid: str,
    purge: bool = Query(
        default=False,
        description="true 才删 storage\\ 里已无引用的原图；默认保留（唯一副本不可轻删）",
    ),
    db=Depends(get_db),
    storage=Depends(get_storage),
) -> DeleteResult:
    """删除本地项目（`DELETE /local/v1/projects/{pid}`；与 `/workspace/projects/{pid}` 同实现）。

    不可恢复：project → file → source → translation / typeset_font / chapter / output 级联删除。
    默认保留原图 blob（`purge=true` 才清理无引用的原图文件）。
    """
    return workspace.delete_project(pid=pid, purge=purge, db=db, storage=storage)
