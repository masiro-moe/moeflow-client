"""本地框选（RT-DETRv2 · ogkalu/comic-text-and-bubble-detector），**异步 + 进度 + 确认后才落库**。

    POST /local/v1/detect/boxes         {file_id} / {file_ids: [...]}  → 202 + task_id
    GET  /local/v1/detect/tasks/{id}    查进度 / 结果（结果只在内存里）
    GET  /local/v1/detect/tasks         最近的任务
    POST /local/v1/detect/tasks/{id}/cancel
    GET  /local/v1/detect/health        模型 / onnxruntime 可用性
    POST /local/v1/detect/apply         {file_id, boxes} → 写本地 `source.vertices`

设计要点：
* **默认自动**（`device="auto"`：DirectML GPU 优先、CPU 兜底；round9 起框选设置不再提供 NPU）；
  CPU 线程自动 = `os.cpu_count()` 全部逻辑核；task-233 起 CPU 会话 `intra_op.allow_spinning=0`，
  `describe()["cpu_allow_spinning"]=false`；RT-DETRv2 640×640 RGB、阈值默认 **0.5**
  （`detect_settings.score_threshold` 0.05–0.95 可配；env `MOEFLOW_DETECT_THRESHOLD` 覆盖）；
  `0=bubble` 丢弃、`1=text_bubble → position_type=1`（框内）、`2=text_free → position_type=2`（框外）；
  单页 ≈0.31s（24 逻辑核，spin=0 热身后，8 页均值；旧 spin=1 时 ≈0.47s）；首次含模型加载 ≈1.3s，
  批量检测必须异步；
* **默认不落库**：`boxes` 只存在任务结果里，用户点"应用"才走 `apply`；
* 只有过小页（任一边 <300px）在引擎里跳过（`skipped=too_small`），API 原样上报；彩页不再跳过；
* `apply` 复用框表 `(fid, rank)` 自然键：同 rank 保留 `slid`（ID 稳定），
  默认整页替换（`replace_existing=true`），也可以追加（`false`）；`boxes[].position_type` 透传写库
  （1=框内 / 2=框外；不传默认 1，兼容旧客户端）。
"""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from ..db import Database, now_ms
from ..detect import settings as detect_settings
from ..detect.engine import ComicDetector, boxes_to_vertices
from ..detect.tasks import MAX_PAGES_PER_TASK, DetectTaskManager
from ..errors import ApiError
from ..ids import PREFIX_SOURCE, new_id
from ..models import (
    POSITION_IN,
    BoxesResponse,
    BoxGeometryError,
    BoxOut,
    box_out,
    canonical_rect_vertices,
    derive_anchor,
    vertices_to_json,
)
from ..storage import StorageManager
from .deps import get_db, get_detect_tasks, get_detector, get_storage, require_file

router = APIRouter(prefix="/detect", tags=["detect"])


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class DetectRequest(BaseModel):
    file_id: str | None = Field(default=None, description="单页 file_id")
    file_ids: list[str] | None = Field(
        default=None, max_length=MAX_PAGES_PER_TASK, description="批量（一本书 = 一个任务）"
    )

    @model_validator(mode="after")
    def _need_target(self) -> DetectRequest:
        if not self.file_id and not self.file_ids:
            raise ValueError("必须提供 file_id 或 file_ids")
        return self

    def ordered_ids(self) -> list[str]:
        ids: list[str] = []
        if self.file_id:
            ids.append(self.file_id)
        for fid in self.file_ids or []:
            if fid and fid not in ids:
                ids.append(fid)
        return ids


class ApplyBox(BaseModel):
    """`apply` 的每个框：给归一化 8 浮点，或给像素框 + 由服务端按页面尺寸换算。

    `position_type` 透传 RT-DETRv2 的框内外类型（1=框内 text_bubble / 2=框外 text_free）；
    旧客户端不传 → 默认 1（框内）。
    """

    vertices: list[float] | None = Field(default=None, description="归一化 8 浮点 [l,t,r,t,r,b,l,b]")
    pixel: list[float] | None = Field(default=None, description="像素框 [x0,y0,x1,y1]")
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    content: str = Field(default="", max_length=10000)
    position_type: int = Field(
        default=POSITION_IN,
        ge=1,
        le=2,
        description="1=框内（text_bubble）/ 2=框外（text_free）；不传默认 1（兼容旧客户端）",
    )

    @model_validator(mode="after")
    def _one_form(self) -> ApplyBox:
        if self.vertices is None and self.pixel is None:
            raise ValueError("每个框必须提供 vertices 或 pixel")
        if self.pixel is not None and len(self.pixel) != 4:
            raise ValueError("pixel 必须是 4 个数 [x0,y0,x1,y1]")
        return self


class ApplyRequest(BaseModel):
    file_id: str
    boxes: list[ApplyBox] = Field(default_factory=list, max_length=5000)
    replace_existing: bool = Field(default=True, description="true = 整页替换（用户确认后的默认）")


# ---------------------------------------------------------------------------
# 健康检查
# ---------------------------------------------------------------------------
@router.get("/health", summary="框选引擎可用性（模型 / onnxruntime）")
def detect_health(
    detector: ComicDetector = Depends(get_detector),
    tasks: DetectTaskManager = Depends(get_detect_tasks),
) -> dict:
    info = detector.describe()
    info["ok"] = bool(info["available"])
    info["status"] = "ready" if info["available"] else "unavailable"
    if not info["model_present"]:
        info["message"] = f"模型文件不存在：{info['model_path']}"
    elif not info["onnxruntime"]:
        info["message"] = "未安装 onnxruntime（CPU 推理依赖）"
    else:
        info["message"] = f"可用（{info.get('effective_device', 'cpu')}）"
    # task-135：health 保留旧字段 + providers/device/cpu_count/effective_device（describe 已带）+ 当前并发
    info["concurrency"] = tasks.concurrency
    info["running_tasks"] = sum(
        1 for task in tasks.list(limit=50) if task["status"] in {"pending", "running"}
    )
    return info


# ---------------------------------------------------------------------------
# 框选设置（task-135）：设备 / CPU 线程数 / 并发路数
# ---------------------------------------------------------------------------
def _detect_settings_store(request: Request) -> detect_settings.DetectSettingsStore:
    store = getattr(request.app.state, "detect_settings", None)
    if store is None:  # pragma: no cover - 正常由 app.py 初始化
        raise ApiError(500, "DETECT_SETTINGS_UNAVAILABLE", "框选设置存储未初始化")
    return store


def _detect_settings_bundle(
    detector: ComicDetector,
    tasks: DetectTaskManager,
    store: detect_settings.DetectSettingsStore,
) -> dict[str, Any]:
    store.ensure_loaded()
    current = store.get()
    info = detector.describe()
    providers = info.get("providers") if isinstance(info.get("providers"), list) else detect_settings.available_providers()
    cpu_count = int(os.cpu_count() or 1)
    effective = info.get("effective_device") or detect_settings.effective_device_for(
        str(current.get("device") or detect_settings.DEFAULT_DEVICE), list(providers)
    )
    return {
        "settings": {
            "device": current["device"],
            "cpu_threads": current["cpu_threads"],
            "concurrency": current["concurrency"],
            "score_threshold": current["score_threshold"],
        },
        "defaults": dict(detect_settings.DEFAULT_SETTINGS),
        "cpu_count": cpu_count,
        "onnxruntime": info.get("onnxruntime"),
        "providers": list(providers),
        "device_options": detect_settings.device_options(list(providers)),
        "effective_device": effective,
        "available": bool(info.get("available")),
        "model": {
            "available": bool(info.get("available")),
            "model_present": bool(info.get("model_present")),
            "model_path": info.get("model_path"),
            "loaded": bool(info.get("loaded")),
            # task-215：模型展示名（前端 DetectPanel 读 model.name；health 也有 model/model_name/model_kind）
            "name": info.get("model"),
            "model_name": info.get("model_name"),
            "model_kind": info.get("model_kind"),
        },
        # 附加：实际已应用值（便于前端/验收确认 PUT 已即时生效）
        "applied": {
            "device": info.get("device"),
            "threads": info.get("threads"),
            "concurrency": tasks.concurrency,
            "score_threshold": info.get("score_threshold"),
            "loaded": bool(info.get("loaded")),
            "session_providers": list(info.get("session_providers") or []),
            "cpu_allow_spinning": info.get("cpu_allow_spinning"),
            "fallback_reason": info.get("device_fallback_reason"),
        },
    }


@router.get("/settings", summary="框选设置（设备 / CPU 线程数 / 并发路数）")
def get_detect_settings(
    request: Request,
    detector: ComicDetector = Depends(get_detector),
    tasks: DetectTaskManager = Depends(get_detect_tasks),
) -> dict[str, Any]:
    return _detect_settings_bundle(detector, tasks, _detect_settings_store(request))


@router.put("/settings", summary="修改框选设置（部分字段）→ 校验/持久化并即时应用到 detector 与 task manager")
def put_detect_settings(
    payload: dict[str, Any],
    request: Request,
    detector: ComicDetector = Depends(get_detector),
    tasks: DetectTaskManager = Depends(get_detect_tasks),
) -> dict[str, Any]:
    store = _detect_settings_store(request)
    store.ensure_loaded()
    try:
        merged = detect_settings.validate_update(
            payload,
            store.get(),
            providers=detect_settings.available_providers(),
            cpu_count=int(os.cpu_count() or 1),
        )
    except detect_settings.DetectSettingsError as exc:
        raise ApiError(422, exc.code, exc.message) from exc
    store.set(merged)
    detector.apply_settings(
        device=merged["device"],
        threads=merged["cpu_threads"],
        score_threshold=merged["score_threshold"],
    )
    tasks.set_concurrency(int(merged["concurrency"]))
    return _detect_settings_bundle(detector, tasks, store)


# ---------------------------------------------------------------------------
# 异步检测
# ---------------------------------------------------------------------------
def _make_page_loader(
    db: Database, storage: StorageManager, detector: ComicDetector
):
    """构造工作线程用的"读原图 → 检测"闭包（DB/存储都是线程安全的）。"""

    def _load(meta: dict[str, object]) -> dict[str, object]:
        fid = str(meta.get("file_id") or "")
        row = db.query_one("SELECT fid, sha256, name, width, height FROM file WHERE fid = ?", (fid,))
        if row is None:
            raise FileNotFoundError(f"文件不存在: {fid}")
        sha = row["sha256"]
        if not sha:
            raise ValueError(f"文件还没有原图: {fid}")
        obj = db.query_one("SELECT ext FROM image_object WHERE sha256 = ?", (sha,))
        if obj is None:
            raise ValueError(f"原图索引丢失: {sha}")
        data = storage.read_image(str(sha), str(obj["ext"]))
        result = detector.detect_bytes(data)
        result["file_id"] = fid
        result["name"] = row["name"]
        return result

    return _load


def _require_detect_available(detector: ComicDetector) -> None:
    info = detector.describe()
    if not info["model_present"]:
        raise ApiError(
            503,
            "DETECT_MODEL_MISSING",
            f"框选模型不存在: {info['model_path']}（可用环境变量 MOEFLOW_DETECT_MODEL 指定）",
            model_path=info["model_path"],
        )
    if not info["onnxruntime"]:
        raise ApiError(
            503,
            "DETECT_DEPENDENCY_MISSING",
            "未安装 onnxruntime（CPU 推理依赖），请先 pip install onnxruntime",
        )


@router.post("/boxes", status_code=202, summary="提交框选任务（异步，立即返回 task_id）")
def detect_boxes(
    payload: DetectRequest,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
    detector: ComicDetector = Depends(get_detector),
    tasks: DetectTaskManager = Depends(get_detect_tasks),
) -> JSONResponse:
    _require_detect_available(detector)
    file_ids = payload.ordered_ids()
    if len(file_ids) > MAX_PAGES_PER_TASK:
        raise ApiError(
            422,
            "DETECT_TOO_MANY_PAGES",
            f"单次最多检测 {MAX_PAGES_PER_TASK} 页，收到 {len(file_ids)} 页",
        )
    pages: list[dict[str, object]] = []
    for fid in file_ids:
        row = require_file(db, fid)  # 非法 ID → 400；不存在 → 404（在提交任务前就报）
        pages.append(
            {"file_id": fid, "name": row["name"], "width": row["width"], "height": row["height"]}
        )
    state = tasks.submit(pages, loader=_make_page_loader(db, storage, detector))
    body = state.to_dict()
    body["status_url"] = f"/local/v1/detect/tasks/{state.task_id}"
    return JSONResponse(status_code=202, content=body)


@router.get("/tasks", summary="最近的框选任务（含进度）")
def list_detect_tasks(
    limit: int = 20,
    tasks: DetectTaskManager = Depends(get_detect_tasks),
) -> dict:
    items = tasks.list(limit=limit)
    return {"items": items, "total": len(items)}


@router.get("/tasks/{task_id}", summary="查询框选任务进度 / 结果")
def get_detect_task(
    task_id: str, tasks: DetectTaskManager = Depends(get_detect_tasks)
) -> dict:
    body = tasks.get(task_id)
    if body is None:
        raise ApiError(404, "DETECT_TASK_NOT_FOUND", f"框选任务不存在（可能已被清理）: {task_id}")
    return body


@router.post("/tasks/{task_id}/cancel", summary="取消框选任务（当前页跑完后停下）")
def cancel_detect_task(
    task_id: str, tasks: DetectTaskManager = Depends(get_detect_tasks)
) -> dict:
    if tasks.get(task_id) is None:
        raise ApiError(404, "DETECT_TASK_NOT_FOUND", f"框选任务不存在: {task_id}")
    cancelled = tasks.cancel(task_id)
    return {"task_id": task_id, "cancelled": cancelled}


# ---------------------------------------------------------------------------
# 应用（唯一的落库入口）
# ---------------------------------------------------------------------------
def _resolve_vertices(box: ApplyBox, width: int, height: int) -> list[float]:
    try:
        if box.vertices is not None:
            return canonical_rect_vertices(box.vertices)
        assert box.pixel is not None
        vertices = boxes_to_vertices(box.pixel, width, height)
        if not vertices:
            raise BoxGeometryError(f"像素框在页面外或退化: {box.pixel!r}")
        return canonical_rect_vertices(vertices)
    except BoxGeometryError as exc:
        raise ApiError(422, "BOX_VERTICES_INVALID", str(exc)) from exc


@router.post("/apply", response_model=BoxesResponse, summary="把框写入本地 source.vertices")
def apply_boxes(
    payload: ApplyRequest,
    db: Database = Depends(get_db),
) -> BoxesResponse:
    row = require_file(db, payload.file_id)
    width = int(row["width"] or 0)
    height = int(row["height"] or 0)
    if width <= 0 or height <= 0:
        raise ApiError(
            409,
            "IMAGE_SIZE_UNKNOWN",
            f"文件没有页面尺寸，无法把像素框换算成归一化坐标: {payload.file_id}",
            fid=payload.file_id,
        )
    resolved = [_resolve_vertices(box, width, height) for box in payload.boxes]

    ts = now_ms()
    created = updated = deleted = 0
    with db.transaction() as conn:
        existing_rows = conn.execute(
            "SELECT slid, rank, content FROM source WHERE fid = ? ORDER BY rank", (payload.file_id,)
        ).fetchall()
        existing = {int(item["rank"]): item for item in existing_rows}
        base_rank = 0
        if not payload.replace_existing:
            base_rank = (max(existing) + 1) if existing else 0

        kept_ranks: list[int] = []
        for index, (box, vertices) in enumerate(zip(payload.boxes, resolved)):
            rank = base_rank + index
            kept_ranks.append(rank)
            x, y = derive_anchor(vertices)
            previous = existing.get(rank) if payload.replace_existing else None
            # 同 rank 的旧内容默认保留（用户只确认了框位置，不代表要清空已有原文）
            content = box.content if box.content else (str(previous["content"]) if previous else "")
            values = (
                content,
                x,
                y,
                vertices_to_json(vertices),
                int(box.position_type),  # 1=框内(text_bubble) / 2=框外(text_free)，由调用方透传
                1,  # machine = 1（机器检测出来的）
                "local",  # box_source = local（CPU 本地检测）
                float(box.confidence),
                ts,
            )
            if previous is not None:
                conn.execute(
                    "UPDATE source SET content = ?, x = ?, y = ?, vertices_json = ?, position_type = ?, "
                    "machine = ?, box_source = ?, confidence = ?, updated_at = ?, dirty = 1 WHERE slid = ?",
                    (*values, previous["slid"]),
                )
                updated += 1
            else:
                slid = new_id(PREFIX_SOURCE)
                conn.execute(
                    "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, "
                    "machine, blank, box_source, confidence, updated_at, dirty) "
                    "VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 1)",
                    (slid, payload.file_id, rank, *values),
                )
                created += 1

        if payload.replace_existing:
            if kept_ranks:
                placeholders = ", ".join("?" for _ in kept_ranks)
                deleted = conn.execute(
                    f"DELETE FROM source WHERE fid = ? AND rank NOT IN ({placeholders})",
                    (payload.file_id, *kept_ranks),
                ).rowcount
            else:
                deleted = conn.execute(
                    "DELETE FROM source WHERE fid = ?", (payload.file_id,)
                ).rowcount

    rows = db.query_all("SELECT * FROM source WHERE fid = ? ORDER BY rank", (payload.file_id,))
    boxes: list[BoxOut] = [box_out(item) for item in rows]
    return BoxesResponse(
        fid=payload.file_id,
        boxes=boxes,
        total=len(boxes),
        created=created,
        updated=updated,
        deleted=deleted,
    )
