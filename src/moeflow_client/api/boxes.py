"""框 CRUD：`/local/v1/workspace/files/{fid}/boxes`。

契约（`13-desktop/框模型设计.md` §1.3，已裁决）：
* `vertices` 归一化扁平 8 浮点 `[l,t, r,t, r,b, l,b]`，值域 0~1，TL→TR→BR→BL
* 派生锚点 `x = l + (r-l)/2`、`y = t`（框上边中点，服务端语义）
* 自然键 `(fid, rank)` —— PUT 是"整页替换"语义：同 rank 保持原 `slid`（ID 稳定，
  后续上传才能按 rank 配对），未出现的 rank 被删除
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ..db import Database, now_ms
from ..errors import ApiError
from ..ids import PREFIX_SOURCE, new_id
from ..models import (
    BoxIn,
    BoxesPutRequest,
    BoxesResponse,
    box_out,
    derive_anchor,
    vertices_to_json,
)
from .deps import get_db, require_file

router = APIRouter(prefix="/workspace/files", tags=["boxes"])


def _boxes_of(db: Database, fid: str) -> list:
    rows = db.query_all("SELECT * FROM source WHERE fid = ? ORDER BY rank", (fid,))
    return [box_out(r) for r in rows]


@router.get("/{fid}/boxes", response_model=BoxesResponse)
def list_boxes(fid: str, db: Database = Depends(get_db)) -> BoxesResponse:
    require_file(db, fid)
    boxes = _boxes_of(db, fid)
    return BoxesResponse(fid=fid, boxes=boxes, total=len(boxes))


@router.put("/{fid}/boxes", response_model=BoxesResponse)
def put_boxes(fid: str, payload: BoxesPutRequest, db: Database = Depends(get_db)) -> BoxesResponse:
    """批量保存整页框（幂等：同 rank 复用原 slid）。"""
    require_file(db, fid)

    # rank 唯一性（在写库前一次性判掉，避免半成功）
    seen: dict[int, BoxIn] = {}
    for index, box in enumerate(payload.boxes):
        rank = index if box.rank is None else box.rank
        if rank in seen:
            raise ApiError(
                422,
                "BOX_RANK_DUPLICATE",
                f"同一页内 rank 不能重复（rank={rank} 出现两次）",
                rank=rank,
            )
        seen[rank] = box

    ts = now_ms()
    created = updated = deleted = 0
    with db.transaction() as conn:
        existing = {
            int(row["rank"]): row["slid"]
            for row in conn.execute("SELECT slid, rank FROM source WHERE fid = ?", (fid,)).fetchall()
        }

        for rank in sorted(seen):
            box = seen[rank]
            x, y = derive_anchor(box.vertices)
            vertices_json = vertices_to_json(box.vertices)
            values = (
                box.content,
                x,
                y,
                vertices_json,
                box.position_type,
                int(box.machine),
                box.box_source,
                box.confidence,
                ts,
            )
            if rank in existing:
                conn.execute(
                    "UPDATE source SET content = ?, x = ?, y = ?, vertices_json = ?, position_type = ?, "
                    "machine = ?, box_source = ?, confidence = ?, updated_at = ?, dirty = 1 WHERE slid = ?",
                    (*values, existing[rank]),
                )
                updated += 1
            else:
                slid = new_id(PREFIX_SOURCE)
                conn.execute(
                    "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, "
                    "machine, blank, box_source, confidence, updated_at, dirty) "
                    "VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 1)",
                    (slid, fid, rank, *values),
                )
                created += 1

        ranks = sorted(seen)
        if ranks:
            placeholders = ", ".join("?" for _ in ranks)
            deleted = conn.execute(
                f"DELETE FROM source WHERE fid = ? AND rank NOT IN ({placeholders})",  # noqa: S608 - 占位符
                (fid, *ranks),
            ).rowcount
        else:
            deleted = conn.execute("DELETE FROM source WHERE fid = ?", (fid,)).rowcount

    boxes = _boxes_of(db, fid)
    return BoxesResponse(fid=fid, boxes=boxes, total=len(boxes), created=created, updated=updated, deleted=deleted)