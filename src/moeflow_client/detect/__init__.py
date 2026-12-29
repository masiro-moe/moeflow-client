"""本地框选：引擎（`ComicDetector`，RT-DETRv2 文本块检测）+ 异步任务（`DetectTaskManager`）。

* 引擎只负责"图 → 框"，**不写库**；
* 任务池负责"批量 + 进度"，**结果只在内存里**；
* 写库只有一条路：`POST /local/v1/detect/apply`（用户确认）。

模型：`ogkalu/comic-text-and-bubble-detector`（RT-DETRv2 r50vd，640×640 RGB，阈值默认 0.5 / 0.05–0.95 可配）。
`0=bubble` 丢弃；`1=text_bubble → position_type=1`（框内）；`2=text_free → position_type=2`（框外）。
默认 `device="cpu"`、CPU 线程自动 = `os.cpu_count()` 全逻辑核。

依赖 onnxruntime 是**可选导入**：缺依赖时客户端仍能启动，`/detect/health`
如实报告 `available=false`，检测接口返回 503 而不是崩。
"""

from .engine import (
    DEFAULT_MODEL_PATH,
    LABEL_BUBBLE,
    LABEL_TEXT_BUBBLE,
    LABEL_TEXT_FREE,
    MODEL_ID,
    MODEL_KIND,
    MODEL_NAME,
    MODEL_SHORT_NAME,
    POSITION_TYPE_BY_LABEL,
    SIZE,
    THRESHOLD,
    ComicDetector,
    boxes_to_vertices,
    default_model_path,
    postprocess_detections,
    preprocess_image,
    should_skip,
)
from .tasks import (
    MAX_PAGES_PER_TASK,
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    DetectTaskManager,
    DetectTaskState,
)

__all__ = [
    "DEFAULT_MODEL_PATH",
    "LABEL_BUBBLE",
    "LABEL_TEXT_BUBBLE",
    "LABEL_TEXT_FREE",
    "MAX_PAGES_PER_TASK",
    "MODEL_ID",
    "MODEL_KIND",
    "MODEL_NAME",
    "MODEL_SHORT_NAME",
    "POSITION_TYPE_BY_LABEL",
    "SIZE",
    "STATUS_CANCELLED",
    "STATUS_FAILED",
    "STATUS_PENDING",
    "STATUS_RUNNING",
    "STATUS_SUCCEEDED",
    "THRESHOLD",
    "ComicDetector",
    "DetectTaskManager",
    "DetectTaskState",
    "boxes_to_vertices",
    "default_model_path",
    "postprocess_detections",
    "preprocess_image",
    "should_skip",
]
