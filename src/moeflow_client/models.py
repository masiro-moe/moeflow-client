"""本地数据模型（Pydantic）+ 框（vertices）几何契约。

框契约（`13-desktop/框模型设计.md` §1.3，2026-12-21 已裁决，**不要改口径**）：

    vertices = [l, t,  r, t,  r, b,  l, b]      # 归一化 8 浮点，值域 0~1
    # TL → TR → BR → BL，顺时针；矩形框 = 退化四边形
    派生字段（不单独存，读时算）：
        x = l + (r - l) / 2      # 框上边中点 x
        y = t                    # 框上边中点 y
        w = r - l ;  h = b - t

P0 只接受**轴对齐矩形**（任意起始角都会规范化为 TL 起点的标准序）；倾斜四边形
留给 P1（检测框/旋转气泡）。规范化而不是静默改写：非轴对齐输入直接 422。

服务端字段语义照抄（离线工作区 §1.2）：
* `file.file_size_kb` 单位是 **KB**（不是字节）
* `source.position_type`：1 = IN（框内，默认）、2 = OUT
* `source.machine`：人工拖框 = False / 0
* `file.type`：1 = FOLDER、2 = IMAGE、3 = TEXT
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Literal, Sequence

from pydantic import AliasChoices, BaseModel, Field, field_validator

from .db import now_ms

__all__ = [
    "API_PREFIX",
    "FILE_TYPE_FOLDER",
    "FILE_TYPE_IMAGE",
    "FILE_TYPE_TEXT",
    "POSITION_IN",
    "POSITION_OUT",
    "BoxIn",
    "BoxOut",
    "BoxesResponse",
    "BoxesPutRequest",
    "DeleteResult",
    "FileOut",
    "FilesResponse",
    "HealthResponse",
    "ImportRejected",
    "ImportResult",
    "ImportSkipped",
    "ProjectCreate",
    "ProjectDetail",
    "ProjectOut",
    "ProjectStats",
    "ProjectsResponse",
    "TranslationIn",
    "TranslationOut",
    "TranslationsResponse",
    "canonical_rect_vertices",
    "derive_anchor",
    "build_sort_name",
    "image_url_for",
    "project_out",
    "file_out",
    "box_out",
    "vertices_to_json",
]

API_PREFIX = "/local/v1"

FILE_TYPE_FOLDER = 1
FILE_TYPE_IMAGE = 2
FILE_TYPE_TEXT = 3

POSITION_IN = 1
POSITION_OUT = 2

# 判断四边形"是否落在轴对齐包围盒上"的容差（纯浮点误差，不是语义容差）
_EPS = 1e-9


# ---------------------------------------------------------------------------
# 框几何
# ---------------------------------------------------------------------------
class BoxGeometryError(ValueError):
    """vertices 不满足契约。"""


def canonical_rect_vertices(values: Sequence[float]) -> list[float]:
    """校验并把 8 浮点框规范化为 `[l, t, r, t, r, b, l, b]`。

    允许任意起始角（如 TR→BR→BL→TL），只要 4 个点确实是一个轴对齐矩形的
    四个角；返回标准序。**不静默改写形状**：斜四边形 / 退化 / 越界一律报错。
    """
    if not isinstance(values, (list, tuple)) or len(values) != 8:
        raise BoxGeometryError(f"vertices 必须是 8 个浮点数 [l,t, r,t, r,b, l,b]，实际收到 {values!r}")

    floats: list[float] = []
    for v in values:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise BoxGeometryError(f"vertices 只能是数字，收到 {v!r}")
        fv = float(v)
        if not math.isfinite(fv):
            raise BoxGeometryError("vertices 不能是 NaN / Infinity")
        if fv < -_EPS or fv > 1 + _EPS:
            raise BoxGeometryError(f"vertices 必须归一化到 0~1（值域外: {fv!r}）")
        floats.append(min(1.0, max(0.0, fv)))

    pts = [(floats[i], floats[i + 1]) for i in range(0, 8, 2)]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    l, r, t, b = min(xs), max(xs), min(ys), max(ys)

    if r - l <= _EPS or b - t <= _EPS:
        raise BoxGeometryError("vertices 退化（宽或高为 0），框必须有面积")

    for x, y in pts:
        on_x = abs(x - l) <= _EPS or abs(x - r) <= _EPS
        on_y = abs(y - t) <= _EPS or abs(y - b) <= _EPS
        if not (on_x and on_y):
            raise BoxGeometryError(
                "P0 只支持轴对齐矩形框；该 vertices 不是矩形的四个角（倾斜四边形留 P1）"
            )

    return [l, t, r, t, r, b, l, b]


def derive_anchor(vertices: Sequence[float]) -> tuple[float, float]:
    """由 8 浮点框派生服务端语义的锚点 `(x, y)` = 框上边中点。"""
    l, t, r, _, _, _, _, _ = vertices
    return (l + (r - l) / 2.0, t)


def vertices_to_json(vertices: Sequence[float]) -> str:
    return json.dumps([float(v) for v in vertices], ensure_ascii=False, separators=(",", ":"))


def vertices_from_json(raw: str | None) -> list[float]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:  # pragma: no cover - 库里不该出现坏 JSON
        return []
    return [float(v) for v in data] if isinstance(data, list) else []


# ---------------------------------------------------------------------------
# 排序键
# ---------------------------------------------------------------------------
def build_sort_name(name: str, *, width: int = 10) -> str:
    """补零排序键：`第2话` < `第10话`（自然序），对应服务端 `file.sort_name`。"""
    return re.sub(r"\d+", lambda m: m.group(0).zfill(width), name).lower()


def image_url_for(fid: str) -> str:
    return f"{API_PREFIX}/workspace/files/{fid}/image"


# ---------------------------------------------------------------------------
# Pydantic 模型
# ---------------------------------------------------------------------------
class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200, description="项目名（本地不要求唯一）")
    source_language: str = Field(default="ja", min_length=2, max_length=32, description="源语言，如 ja")
    target_languages: list[str] = Field(default_factory=list, description="目标语言（P0 仅记录，P1 落到 target 表）")
    intro: str = Field(default="", max_length=1000)
    # task-295：归属本地项目集 id（缺省默认集 local-project-set）
    project_set: str | None = Field(default=None, description="本地项目集 id（project_set_sid）")
    project_set_id: str | None = Field(default=None, description="兼容别名：本地项目集 id")
    # task-203：Labelplus 译文-first；与 v1compat.ProjectCreateIn 同字段（兼容 snake / camel）。
    labelplus_txt: str | None = Field(
        default=None,
        validation_alias=AliasChoices("labelplus_txt", "labelplusTXT"),
        description="Labelplus 译文 TXT 全文；非空时创建占位 file + source + translation",
    )

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("项目名不能为空")
        return v


class ProjectOut(BaseModel):
    pid: str
    sid: str | None = None
    name: str
    intro: str = ""
    source_language: str
    target_languages: list[str] = Field(default_factory=list)
    mode: str = "local_only"
    # 2026-12-30：1 = 本地创建并上传成功的项目（本地项目保留）；0 = 在线项目只读镜像（可清理本地缓存）。
    uploaded_local: int = 0
    created_at: int
    updated_at: int
    dirty: int = 1


class ProjectStats(BaseModel):
    files: int = 0
    boxes: int = 0
    bytes: int = 0


class ProjectDetail(ProjectOut):
    stats: ProjectStats = Field(default_factory=ProjectStats)


class ProjectsResponse(BaseModel):
    items: list[ProjectOut]
    total: int


class FileOut(BaseModel):
    fid: str
    sid: str | None = None
    pid: str
    name: str
    type: int = FILE_TYPE_IMAGE
    page_rank: int | None = None
    sort_name: str = ""
    sha256: str | None = None
    file_size_bytes: int = 0
    file_size_kb: int = 0
    width: int | None = None
    height: int | None = None
    content_type: str | None = None
    created_at: int
    updated_at: int
    dirty: int = 1
    image_url: str


class FilesResponse(BaseModel):
    items: list[FileOut]
    total: int


class ImportSkipped(BaseModel):
    name: str
    reason: str
    detail: str = ""


class ImportRejected(BaseModel):
    name: str
    reason: str
    detail: str = ""
    # 本地单项目限额拒绝（LOCAL_LIMIT_PAGES / LOCAL_LIMIT_SIZE）时的结构化数字（其它原因留空）
    limit: int | None = None
    current: int | None = None
    adding: int | None = None
    expected: int | None = None
    exceeded: int | None = None
    unit: str = ""


class ImportResult(BaseModel):
    added: list[FileOut] = Field(default_factory=list)
    skipped: list[ImportSkipped] = Field(default_factory=list)
    rejected: list[ImportRejected] = Field(default_factory=list)


class BoxIn(BaseModel):
    rank: int | None = Field(default=None, ge=0, description="页内序号；省略则按数组下标")
    vertices: list[float] = Field(description="归一化 8 浮点 [l,t, r,t, r,b, l,b]")
    content: str = Field(default="", max_length=10000)
    position_type: int = Field(default=POSITION_IN, ge=1, le=2)
    machine: bool = False
    box_source: Literal["local", "llm", "manual"] = "manual"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)

    @field_validator("vertices")
    @classmethod
    def _canonicalize(cls, v: list[float]) -> list[float]:
        return canonical_rect_vertices(v)


class BoxesPutRequest(BaseModel):
    boxes: list[BoxIn] = Field(default_factory=list, max_length=5000)


class BoxOut(BaseModel):
    slid: str
    sid: str | None = None
    fid: str
    rank: int
    vertices: list[float]
    x: float
    y: float
    content: str = ""
    position_type: int = POSITION_IN
    machine: bool = False
    box_source: str = "manual"
    confidence: float = 0.0
    updated_at: int
    dirty: int = 1


class BoxesResponse(BaseModel):
    fid: str
    boxes: list[BoxOut]
    total: int
    created: int = 0
    updated: int = 0
    deleted: int = 0


class DeleteResult(BaseModel):
    pid: str
    deleted: bool
    purged: bool = False
    removed_files: int = 0
    removed_blobs: int = 0


class TranslationIn(BaseModel):
    """`PUT /local/v1/workspace/sources/{slid}/translations` 的请求体。

    语义与服务器 `POST /v1/sources/<sid>/translations` 对齐：**一条原文 × 一个目标语言
    只有"我的译文"一条**；`content` 为空 = 删除这条译文。
    """

    target_language: str = Field(min_length=2, max_length=32, description="目标语言 code，如 zh-CN")
    content: str = Field(default="", max_length=20000)
    # task-298：本地工作区译文接口也支持校对/选定（P1 上传要把它们一起带到服务端；缺省不影响旧调用）
    proofread_content: str | None = Field(default=None, max_length=20000)
    selected: bool | None = None


class TranslationOut(BaseModel):
    slid: str
    target_language: str
    content: str = ""
    tlid: str | None = None
    sid: str | None = None
    deleted: bool = False
    updated_at: int


class TranslationsResponse(BaseModel):
    slid: str
    items: list[TranslationOut]
    total: int


class HealthResponse(BaseModel):
    status: str
    app: str
    version: str
    schema_version: int
    offline: bool = True
    data_dir: str
    db_path: str
    storage_dir: str
    cache_dir: str
    counts: dict[str, int]
    storage: dict[str, Any]
    cache: dict[str, Any]
    server: dict[str, Any] = Field(default_factory=dict)
    frontend: dict[str, Any] = Field(default_factory=dict)
    #: P2 本地能力摘要（LLM 配置脱敏 / 框选可用性）；网页版没有这一段
    local: dict[str, Any] = Field(default_factory=dict)
    pid: int
    time: int


# ---------------------------------------------------------------------------
# 行 → API 对象
# ---------------------------------------------------------------------------
def project_out(row: Any) -> ProjectOut:
    langs: list[str] = []
    raw = row["target_languages_json"] if "target_languages_json" in row.keys() else "[]"
    try:
        parsed = json.loads(raw or "[]")
        if isinstance(parsed, list):
            langs = [str(x) for x in parsed]
    except json.JSONDecodeError:  # pragma: no cover
        langs = []
    try:
        uploaded_local = int(row["uploaded_local"] or 0)
    except (IndexError, KeyError, TypeError, ValueError):
        uploaded_local = 0
    return ProjectOut(
        pid=row["pid"],
        sid=row["sid"],
        name=row["name"],
        intro=row["intro"],
        source_language=row["source_language"],
        target_languages=langs,
        mode=row["mode"],
        uploaded_local=uploaded_local,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        dirty=row["dirty"],
    )


def file_out(row: Any) -> FileOut:
    kb = int(row["file_size_kb"] or 0)
    return FileOut(
        fid=row["fid"],
        sid=row["sid"],
        pid=row["pid"],
        name=row["name"],
        type=row["type"],
        page_rank=row["page_rank"],
        sort_name=row["sort_name"] or "",
        sha256=row["sha256"],
        file_size_bytes=kb * 1024,
        file_size_kb=kb,
        width=row["width"],
        height=row["height"],
        content_type=row["content_type"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        dirty=row["dirty"],
        image_url=image_url_for(row["fid"]),
    )


def box_out(row: Any) -> BoxOut:
    vertices = vertices_from_json(row["vertices_json"])
    return BoxOut(
        slid=row["slid"],
        sid=row["sid"],
        fid=row["fid"],
        rank=row["rank"],
        vertices=vertices,
        x=row["x"],
        y=row["y"],
        content=row["content"],
        position_type=row["position_type"],
        machine=bool(row["machine"]),
        box_source=row["box_source"],
        confidence=row["confidence"],
        updated_at=row["updated_at"],
        dirty=row["dirty"],
    )


def now() -> int:
    return now_ms()
