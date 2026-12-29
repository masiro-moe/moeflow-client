"""框选异步任务：**可查进度 + 页级并发**（task-135：concurrency = 同时检测页数）。

为什么要异步（task-215 RT-DETRv2 实测，24 逻辑核 CPU 全线程）：模型加载 ≈1.2–1.4s，
热身后单页 ≈0.49s（bench s01–s03 均值；首帧冷启动 ≈1.7–2.0s）—— 一本 171 页也要
≈1.5 分钟起，同步接口仍会超时，所以：

* `POST /local/v1/detect/boxes` 立刻返回 `task_id`（HTTP 202）；
* `GET /local/v1/detect/tasks/{id}` 随时查 `progress / pages_done / 当前页 / 框数`；
* 外部队列 `max_workers`（默认 1）决定同时跑几个**任务**；`concurrency`（1..4，来自框选设置）决定**一个任务内**同时
  检测几页（`ThreadPoolExecutor`；取消时未开始的页不再跑、在飞页跑完即停；结果 `pages` 最终按输入顺序）；
  `concurrency>1` 时建议把 cpu_threads 调低（如 24 线程 → 6 线程×4 路），单路 ONNX 已能吃完所设线程；
* 检测结果**只存在内存里**（不落库）；要写到 `source.vertices` 必须显式调
  `POST /local/v1/detect/apply` —— 用户确认才能覆盖本地框。

任务的 `page_loader` 由 API 层提供（读 DB + storage 原图字节），本模块不碰库。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from ..db import now_ms
from ..ids import new_ulid
from .settings import MAX_CONCURRENCY

__all__ = [
    "STATUS_CANCELLED",
    "STATUS_FAILED",
    "STATUS_PENDING",
    "STATUS_RUNNING",
    "STATUS_SUCCEEDED",
    "DetectTaskManager",
    "DetectTaskState",
]

STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

#: 单次任务的最大页数（防止手滑把整个书库丢进来；项目上限 250 页，留余量）
MAX_PAGES_PER_TASK = 500


@dataclass
class DetectTaskState:
    """一次框选任务的可观察状态（只在内存里）。"""

    task_id: str
    file_ids: list[str]
    total: int
    concurrency: int = 1
    status: str = STATUS_PENDING
    done: int = 0
    failed: int = 0
    skipped: int = 0
    boxes_total: int = 0
    pages: list[dict] = field(default_factory=list)
    error: str | None = None
    created_at: int = field(default_factory=now_ms)
    started_at: int | None = None
    finished_at: int | None = None
    elapsed_ms: float | None = None
    cancelled: bool = False

    @property
    def progress(self) -> float:
        if self.total <= 0:
            return 1.0
        if self.status in {STATUS_SUCCEEDED, STATUS_FAILED, STATUS_CANCELLED}:
            return 1.0 if self.status == STATUS_SUCCEEDED else round(self.done / self.total, 4)
        return round(min(self.done, self.total) / self.total, 4)

    def to_dict(self) -> dict[str, object]:
        """快照（返回新 dict；调用方拿到后与内部状态解耦）。"""
        current = self.pages[-1] if self.pages else None
        return {
            "task_id": self.task_id,
            "status": self.status,
            "progress": self.progress,
            "percent": round(self.progress * 100, 1),
            "total": self.total,
            "concurrency": self.concurrency,
            "done": self.done,
            "failed": self.failed,
            "skipped": self.skipped,
            "boxes_total": self.boxes_total,
            "current": None
            if current is None
            else {
                "file_id": current.get("file_id"),
                "name": current.get("name"),
                "status": current.get("status"),
                "elapsed_ms": current.get("elapsed_ms"),
            },
            "file_ids": list(self.file_ids),
            "pages": [dict(page) for page in self.pages],
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_ms": self.elapsed_ms,
        }


class DetectTaskManager:
    """任务池；`page_loader(meta)` 返回引擎的检测结果。

    `concurrency`（1..MAX_CONCURRENCY）= 一个任务内同时检测的页数；由框选设置（`/detect/settings`）驱动，
    可在运行中 `set_concurrency()`（影响之后提交/正在运行的任务？→ 只影响之后提交的任务；任务开始时快照）。
    """

    def __init__(
        self,
        *,
        max_workers: int = 1,
        max_keep: int = 50,
        concurrency: int | None = None,
    ):
        self._tasks: dict[str, DetectTaskState] = {}
        self._order: list[str] = []
        self._lock = threading.RLock()
        self._max_keep = max(1, int(max_keep))
        self._concurrency = self._clamp_concurrency(
            concurrency if concurrency is not None else 1
        )
        self._pool = ThreadPoolExecutor(
            max_workers=max(1, int(max_workers)), thread_name_prefix="moeflow-detect"
        )

    @staticmethod
    def _clamp_concurrency(value: object) -> int:
        try:
            number = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 1
        return max(1, min(MAX_CONCURRENCY, number))

    @property
    def concurrency(self) -> int:
        return self._concurrency

    def set_concurrency(self, concurrency: object) -> int:
        """更新「同时检测页数」（1..MAX_CONCURRENCY）；已提交的任务用提交时的快照。"""
        with self._lock:
            self._concurrency = self._clamp_concurrency(concurrency)
            return self._concurrency

    # -- 提交 / 查询 -------------------------------------------------------
    def submit(
        self,
        pages: list[dict[str, object]],
        *,
        loader: Callable[[dict[str, object]], dict[str, object]],
    ) -> DetectTaskState:
        """登记任务并丢进线程池。`pages[i]` 至少要含 `file_id`。"""
        if not pages:
            raise ValueError("pages 不能为空")
        if len(pages) > MAX_PAGES_PER_TASK:
            raise ValueError(f"单次最多检测 {MAX_PAGES_PER_TASK} 页，收到 {len(pages)}")
        state = DetectTaskState(
            task_id=f"det_{new_ulid()}",
            file_ids=[str(page.get("file_id") or "") for page in pages],
            total=len(pages),
            concurrency=self._concurrency,
        )
        with self._lock:
            self._tasks[state.task_id] = state
            self._order.append(state.task_id)
            self._trim_locked()
        self._pool.submit(self._run, state, list(pages), loader, self._concurrency)
        return state

    def get(self, task_id: str) -> dict[str, object] | None:
        with self._lock:
            state = self._tasks.get(task_id)
            return state.to_dict() if state is not None else None

    def state(self, task_id: str) -> DetectTaskState | None:
        with self._lock:
            return self._tasks.get(task_id)

    def list(self, limit: int = 20) -> list[dict[str, object]]:
        with self._lock:
            ids = list(reversed(self._order))[: max(1, int(limit))]
            return [self._tasks[task_id].to_dict() for task_id in ids if task_id in self._tasks]

    def cancel(self, task_id: str) -> bool:
        """请求取消：当前页跑完后停下（onnxruntime 单次推理不可中断）。"""
        with self._lock:
            state = self._tasks.get(task_id)
            if state is None or state.status in {STATUS_SUCCEEDED, STATUS_FAILED, STATUS_CANCELLED}:
                return False
            state.cancelled = True
            return True

    # -- 内部 --------------------------------------------------------------
    def _trim_locked(self) -> None:
        while len(self._order) > self._max_keep:
            oldest = self._order[0]
            state = self._tasks.get(oldest)
            if state is not None and state.status in {STATUS_PENDING, STATUS_RUNNING}:
                break
            self._order.pop(0)
            self._tasks.pop(oldest, None)

    def _run(
        self,
        state: DetectTaskState,
        pages: list[dict[str, object]],
        loader: Callable[[dict[str, object]], dict[str, object]],
        concurrency: int = 1,
    ) -> None:
        with self._lock:
            state.status = STATUS_RUNNING
            state.started_at = now_ms()
        started = time.perf_counter()

        def _one(index: int) -> tuple[int, dict[str, object]] | None:
            with self._lock:
                if state.cancelled:
                    return None
            meta = pages[index]
            page_id = str(meta.get("file_id") or "")
            name = str(meta.get("name") or "")
            try:
                result = loader(meta)
                skipped = str(result.get("skipped") or "")
                boxes = list(result.get("boxes") or [])
                page_result: dict[str, object] = {
                    "file_id": page_id,
                    "name": name,
                    "status": "skipped" if skipped else "detected",
                    "skipped": skipped,
                    "width": result.get("width"),
                    "height": result.get("height"),
                    "boxes": boxes,
                    "box_count": len(boxes),
                    "elapsed_ms": result.get("elapsed_ms"),
                    "error": None,
                }
            except BaseException as exc:  # noqa: BLE001 - 单页失败不拖垮整批
                page_result = {
                    "file_id": page_id,
                    "name": name,
                    "status": "failed",
                    "skipped": "",
                    "width": meta.get("width"),
                    "height": meta.get("height"),
                    "boxes": [],
                    "box_count": 0,
                    "elapsed_ms": None,
                    "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                }
            return index, page_result

        def _record(page_result: dict[str, object]) -> None:
            with self._lock:
                state.pages.append(page_result)
                state.done += 1
                if page_result["status"] == "skipped":
                    state.skipped += 1
                elif page_result["status"] == "failed":
                    state.failed += 1
                else:
                    state.boxes_total += int(page_result["box_count"] or 0)

        indexed: dict[int, dict[str, object]] = {}
        try:
            n = max(1, min(int(concurrency), MAX_CONCURRENCY, len(pages)))
            if n <= 1:
                for index in range(len(pages)):
                    with self._lock:
                        if state.cancelled:
                            break
                    res = _one(index)
                    if res is None:
                        break
                    idx, page_result = res
                    indexed[idx] = page_result
                    _record(page_result)
            else:
                with ThreadPoolExecutor(
                    max_workers=n, thread_name_prefix="moeflow-detect-page"
                ) as pool:
                    futures = {
                        pool.submit(_one, index): index for index in range(len(pages))
                    }
                    for future in as_completed(futures):
                        try:
                            res = future.result()
                        except BaseException as exc:  # noqa: BLE001 - 防御（_one 内已兜底）
                            index = futures[future]
                            res = (
                                index,
                                {
                                    "file_id": str(pages[index].get("file_id") or ""),
                                    "name": str(pages[index].get("name") or ""),
                                    "status": "failed",
                                    "skipped": "",
                                    "width": None,
                                    "height": None,
                                    "boxes": [],
                                    "box_count": 0,
                                    "elapsed_ms": None,
                                    "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                                },
                            )
                        if res is None:
                            continue
                        idx, page_result = res
                        indexed[idx] = page_result
                        _record(page_result)
        except BaseException as exc:  # noqa: BLE001 - 线程池里不能让异常静默丢掉
            with self._lock:
                state.status = STATUS_FAILED
                state.error = f"{type(exc).__name__}: {str(exc)[:300]}"
        else:
            with self._lock:
                if indexed:
                    # 最终 pages 按输入页码顺序（并发完成顺序可能乱）；运行中 pages 仍是完成顺序供进度显示
                    state.pages = [indexed[i] for i in sorted(indexed)]
                if state.cancelled and state.done < state.total:
                    state.status = STATUS_CANCELLED
                elif state.status == STATUS_RUNNING:
                    if state.done == 0:
                        state.status = STATUS_FAILED
                        state.error = state.error or "没有任何页被处理"
                    else:
                        state.status = STATUS_SUCCEEDED
        finally:
            with self._lock:
                state.finished_at = now_ms()
                state.elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

    def shutdown(self, wait: bool = False) -> None:
        self._pool.shutdown(wait=wait, cancel_futures=True)
