"""task-260：批量字体识别 —— 对所选页 / 全部 / 章节 / 当前页的所有框跑字体识别并写入原字体。

接口（经 ``automation.router.include_router`` 挂载 → ``/local/v1/automation/fonts/recognize-batch``）：

    POST /fonts/recognize-batch                    → 202 job
    GET  /fonts/recognize-batch?project_id=&limit= → {items, total}
    GET  /fonts/recognize-batch/{job_id}           → job（进度 / 统计 / 错误 / 当前框）
    POST /fonts/recognize-batch/{job_id}/cancel    → job

识别逻辑与单框 ``POST /fonts/recognize`` **同源**：``fonts.recognition.recognize_text(text, crop,
kana_pairs=...)`` → ``combos``（task-279：三类候选=整句同字体 single / 假名专用+配对汉字 combo（两半各自 ≥60%）/
未配对假名专用只扫假名 kana_only；不再隐藏/扣分未配对假名；原文顺序前 N 假名 + 前 M 汉字取样）。
本模块只取 ``combos[0]``（展示顺序第一名），把它的 ``apply`` 写入 ``typeset_font``（task-279：对含汉字框，
只评假名的 kana_only 排在整句同字体 single 之后，不会仅凭假名分抢先写入）：

* ``original_family_key = apply.original_family_key``（``1|<family_key>|n``；combo = 假名 family，
  配套汉字由 ``font_kana_pair`` 推导；kana_only = 未配对假名只给假名；single/kanji_only = 正文字体）；
* ``weight = apply.weight``（combo = 假名字重）；``original_text = 那一半的 family``；
* ``original_dsig = NULL``、``original_auto = 0``（与单框「识别字体 → 应用」一致）；
* ``combos`` 为空（所有候选 <60%）→ **不写**（skipped_low_confidence）。

覆盖策略（默认保守，**不覆盖**用户已有选择）：

* 行内 ``original_family_key`` 或 ``original_text`` 非空 → 视为已有选择 → ``skipped_existing``；
  除非请求 ``overwrite=true``；
* 覆盖时：``replacement_manual=1`` 的备选槽原样保留；family 未变也保留；否则清空自动备选槽
  （与单框应用换 family 时的行为一致）；
* 没有行 / 行为空 → 新增（INSERT）。

进度：逐 source 粒度（``sources_done / sources_total`` + ``current`` 当前框）；
取消：source 边界生效（`cancel` 后不再写库）；统计：applied / skipped_* / by_kind / failed。
run 注册表只在内存（与 ``automation`` runs 一致；重启丢失）。
"""

from __future__ import annotations

import io
import json
import math
import queue
import threading
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field

from ..db import Database, now_ms
from ..errors import ApiError
from ..fonts import recognition as font_recognition
from ..ids import PREFIX_TYPESET_FONT, new_id, new_ulid
from ..models import FILE_TYPE_IMAGE
from ..storage import StorageManager
from .deps import get_db, get_storage, require_project
from .v1compat import _resolve_target

router = APIRouter(prefix="/fonts/recognize-batch", tags=["font-recognition-batch"])

PREFIX_JOB = "frb"
MAX_ERRORS = 20
MAX_KEEP_JOBS = 30
MIN_SCORE_PERCENT = 60
DEFAULT_TOP_K = 5

#: 统计用：跳过的原因（与 progress 的 key 一一对应；按 source 计）
SKIP_REASONS: tuple[str, ...] = (
    "skipped_existing",
    "skipped_low_confidence",
    "skipped_no_text",
    "skipped_no_box",
    "skipped_small_crop",
    "skipped_empty_crop",
    "skipped_no_chars",
)

#: 识别错误 code → 统计 key（非致命；逐框跳过）
_ERROR_CODE_TO_SKIP: dict[str, str] = {
    "FONT_RECOGNITION_NO_TEXT": "skipped_no_text",
    "FONT_RECOGNITION_NO_BOX": "skipped_no_box",
    "FONT_RECOGNITION_CROP_TOO_SMALL": "skipped_small_crop",
    "FONT_RECOGNITION_EMPTY_CROP": "skipped_empty_crop",
    "FONT_RECOGNITION_NO_TEXT_CHARS": "skipped_no_chars",
}


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class FontBatchCreateIn(BaseModel):
    """`POST /automation/fonts/recognize-batch` 请求体。"""

    project_id: str = Field(min_length=1, max_length=64, description="项目 pid")
    file_ids: list[str] | None = Field(
        default=None, description="null/缺省 = 整个项目全部图片；数组 = 仅这些文件（页）"
    )
    target_language: str | None = Field(
        default=None, max_length=64, description="目标语言 code 或本地 target id（必填）"
    )
    overwrite: bool = Field(
        default=False, description="是否覆盖已有原字体选择（默认 false：已有选择跳过）"
    )
    top_k: int | None = Field(
        default=None, ge=1, le=font_recognition.MAX_TOP_K, description="组合候选数（默认 5）"
    )


# ---------------------------------------------------------------------------
# 纯逻辑：vertices / bbox / 裁剪（与 api.font_recognition 同口径；独立实现避免耦合）
# ---------------------------------------------------------------------------
def parse_vertices(raw: Any) -> list[float] | None:
    """``source.vertices_json``（8 个归一化浮点）→ list[float]；非法 → None。"""
    value: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            value = json.loads(text)
        except Exception:  # noqa: BLE001
            return None
    if not isinstance(value, (list, tuple)):
        return None
    if len(value) == 4:  # 旧 bbox 数据 [x0,y0,x1,y1]
        value = [value[0], value[1], value[2], value[1], value[2], value[3], value[0], value[3]]
    if len(value) != 8:
        return None
    try:
        out = [float(v) for v in value]
    except (TypeError, ValueError):
        return None
    if any(math.isnan(v) or math.isinf(v) for v in out):
        return None
    return out


def bbox_from_vertices(
    vertices: list[float], image_width: int, image_height: int
) -> list[int]:
    """8 浮点顶点 → 像素 bbox [x0,y0,x1,y1]（夹到图内；与单框接口同口径）。"""
    xs = [min(1.0, max(0.0, float(v))) for v in vertices[0::2]]
    ys = [min(1.0, max(0.0, float(v))) for v in vertices[1::2]]
    px0 = max(0, min(image_width, int(math.floor(min(xs) * image_width))))
    py0 = max(0, min(image_height, int(math.floor(min(ys) * image_height))))
    px1 = max(0, min(image_width, int(math.ceil(max(xs) * image_width))))
    py1 = max(0, min(image_height, int(math.ceil(max(ys) * image_height))))
    return [px0, py0, px1, py1]


# ---------------------------------------------------------------------------
# 读库 helpers
# ---------------------------------------------------------------------------
def _kana_pairs(db: Database) -> dict[str, str]:
    """假名 family_key → 配套汉字 family_key（与 ``api.font_recognition.kana_pair_map`` 同源）。"""
    rows = db.query_all("SELECT kana_family_key, kanji_family_key FROM font_kana_pair")
    out: dict[str, str] = {}
    for row in rows:
        kana_key = str(row["kana_family_key"] or "")
        kanji_key = str(row["kanji_family_key"] or "")
        if kana_key and kanji_key:
            out[kana_key] = kanji_key
    return out


def _load_page_image(
    storage: StorageManager, db: Database, fid: str
) -> tuple[Image.Image, str]:
    """file → (页面 RGB 图, sha256)；缺图 / 解码失败 → ValueError（中文原因）。"""
    file_row = db.query_one("SELECT * FROM file WHERE fid = ?", (fid,))
    if file_row is None:
        raise ValueError(f"本地文件不存在: {fid}")
    sha = str(file_row["sha256"] or "")
    img_obj = db.query_one("SELECT ext FROM image_object WHERE sha256 = ?", (sha,)) if sha else None
    if img_obj is None:
        raise ValueError("该页的图片记录不存在（image_object 缺失）→ 无法裁剪识别")
    ext = str(img_obj["ext"] or "")
    try:
        if not sha or not storage.has_image(sha, ext):
            raise FileNotFoundError(f"storage 里找不到 {sha[:12]}…{ext}")
        data = storage.read_image(sha, ext)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"页面图片文件不可读（storage 缺图）：{type(exc).__name__}: {exc}") from exc
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
        return image.convert("RGB"), sha
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ValueError(f"页面图片解码失败：{type(exc).__name__}: {exc}") from exc


def _resolve_files(
    db: Database, pid: str, file_ids: list[str] | None
) -> list[dict[str, str]]:
    """与 automation ``_validate_run`` 同口径：缺省 = 项目全部图片（页序）；数组 = 校验后按给定序。"""
    if file_ids is None:
        rows = db.query_all(
            "SELECT fid, name FROM file WHERE pid = ? AND type = ? "
            "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
            (pid, FILE_TYPE_IMAGE),
        )
        files = [{"fid": str(r["fid"]), "name": str(r["name"] or "")} for r in rows]
        if not files:
            raise ApiError(422, "FONT_BATCH_NO_FILES", "项目里还没有图片页，无法批量识别字体")
        return files
    if len(file_ids) == 0:
        raise ApiError(422, "FONT_BATCH_NO_FILES", "file_ids 为空：至少选择一页")
    if len(file_ids) > 2000:
        raise ApiError(422, "FONT_BATCH_TOO_MANY_FILES", "单次最多处理 2000 页")
    seen: set[str] = set()
    files: list[dict[str, str]] = []
    for fid in file_ids:
        if not isinstance(fid, str) or not fid.strip():
            raise ApiError(422, "FONT_BATCH_FILE_INVALID", "file_ids 里包含空/非法 id")
        if fid in seen:
            continue
        seen.add(fid)
        row = db.query_one("SELECT fid, pid, type, name FROM file WHERE fid = ?", (fid,))
        if row is None:
            raise ApiError(404, "FILE_NOT_FOUND", f"本地文件不存在: {fid}", file_id=fid)
        if str(row["pid"]) != pid:
            raise ApiError(
                422,
                "FONT_BATCH_FILE_NOT_IN_PROJECT",
                f"文件不属于该项目：{fid}",
                file_id=fid,
            )
        if int(row["type"]) != FILE_TYPE_IMAGE:
            raise ApiError(
                422,
                "FONT_BATCH_FILE_NOT_IMAGE",
                f"不是图片页，不能识别字体：{row['name']}（{fid}）",
                file_id=fid,
            )
        files.append({"fid": fid, "name": str(row["name"] or "")})
    return files


def _count_sources(db: Database, fids: list[str]) -> int:
    if not fids:
        return 0
    placeholders = ", ".join("?" for _ in fids)
    row = db.query_one(
        f"SELECT COUNT(*) AS c FROM source WHERE fid IN ({placeholders})",  # noqa: S608 - 占位符
        tuple(fids),
    )
    return int(row["c"] or 0) if row is not None else 0


# ---------------------------------------------------------------------------
# 应用一行组合结果 → typeset_font
# ---------------------------------------------------------------------------
def _choice_from_combo(combo: dict[str, Any]) -> dict[str, str] | None:
    """组合结果 → 要写入的 4 个字段（family_key 为空 / family 为空 → None）。"""
    apply = combo.get("apply") if isinstance(combo.get("apply"), dict) else {}
    family_key = str(apply.get("original_family_key") or "").strip()
    weight = str(apply.get("weight") or "").strip() or "R"
    part = combo.get("single") or combo.get("kana") or combo.get("kanji") or {}
    family_text = str(part.get("family") or "").strip()
    if not family_key or not family_text:
        return None
    return {
        "original_family_key": family_key,
        "original_text": family_text,
        "weight": weight,
    }


def apply_combo_to_typeset_font(
    db: Database,
    *,
    pid: str,
    slid: str,
    lang: str,
    combo: dict[str, Any],
    overwrite: bool,
) -> str:
    """把组合结果写入 ``typeset_font`` 的原字体；返回统计 key。

    * ``applied`` — 写入成功（新增或覆盖）；
    * ``skipped_existing`` — 已有原字体选择且 ``overwrite=False``（默认保守策略）；
    * ``skipped_low_confidence`` — 组合缺 family（理论上不会；防御）。
    """
    choice = _choice_from_combo(combo)
    if choice is None:
        return "skipped_low_confidence"
    existing = db.query_one(
        "SELECT * FROM typeset_font WHERE slid = ? AND target_language = ?",
        (slid, lang),
    )
    if existing is not None:
        has_choice = bool(
            str(existing["original_family_key"] or "").strip()
            or str(existing["original_text"] or "").strip()
        )
        if has_choice and not overwrite:
            return "skipped_existing"

    ts = now_ms()
    if existing is None:
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, "
                "original_family_key, original_dsig, original_auto, weight, replacement_family_key, "
                "replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) "
                "VALUES (?, ?, ?, ?, ?, ?, NULL, 0, ?, NULL, NULL, NULL, 0, ?, 1)",
                (
                    new_id(PREFIX_TYPESET_FONT),
                    pid,
                    slid,
                    lang,
                    choice["original_text"],
                    choice["original_family_key"],
                    choice["weight"],
                    ts,
                ),
            )
        return "applied"

    same_family = str(existing["original_family_key"] or "") == choice["original_family_key"]
    keep_replacement = same_family or bool(existing["replacement_manual"])
    with db.transaction() as conn:
        if keep_replacement:
            conn.execute(
                "UPDATE typeset_font SET pid = ?, original_text = ?, original_family_key = ?, "
                "original_dsig = NULL, original_auto = 0, weight = ?, updated_at = ?, dirty = 1 "
                "WHERE tlfid = ?",
                (
                    pid,
                    choice["original_text"],
                    choice["original_family_key"],
                    choice["weight"],
                    ts,
                    str(existing["tlfid"]),
                ),
            )
        else:
            conn.execute(
                "UPDATE typeset_font SET pid = ?, original_text = ?, original_family_key = ?, "
                "original_dsig = NULL, original_auto = 0, weight = ?, replacement_family_key = NULL, "
                "replacement_dsig = NULL, replacement_weight = NULL, replacement_manual = 0, "
                "updated_at = ?, dirty = 1 WHERE tlfid = ?",
                (
                    pid,
                    choice["original_text"],
                    choice["original_family_key"],
                    choice["weight"],
                    ts,
                    str(existing["tlfid"]),
                ),
            )
    return "applied"


# ---------------------------------------------------------------------------
# 任务状态 / 管理器（内存注册表 + 单工作线程（daemon）；与 AutomationManager 相互独立）
# ---------------------------------------------------------------------------
@dataclass
class FontBatchPlan:
    project_id: str
    target_language: str
    files: list[dict[str, str]]  # [{fid, name}]
    overwrite: bool
    top_k: int
    request: dict[str, Any]


@dataclass
class FontBatchJob:
    id: str
    project_id: str
    plan: FontBatchPlan
    request: dict[str, Any]
    created_at: int
    status: str = "queued"  # queued | running | done | failed | cancelled
    started_at: int | None = None
    finished_at: int | None = None
    cancelled: bool = False
    progress: dict[str, Any] = field(default_factory=dict)
    current: dict[str, Any] | None = None
    errors: list[dict[str, Any]] = field(default_factory=list)
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)


def _job_id() -> str:
    return f"{PREFIX_JOB}_{new_ulid()}"


def _empty_progress(sources_total: int, files_total: int) -> dict[str, Any]:
    progress: dict[str, Any] = {
        "files_total": files_total,
        "files_done": 0,
        "files_failed": 0,
        "sources_total": sources_total,
        "sources_done": 0,
        "applied": 0,
        "failed": 0,
        "by_kind": {"combo": 0, "single": 0, "kana_only": 0, "kanji_only": 0},
        "min_score_percent": MIN_SCORE_PERCENT,
    }
    for key in SKIP_REASONS:
        progress[key] = 0
    return progress


class FontBatchManager:
    """批量字体识别任务注册表：单个 daemon 工作线程按提交顺序执行（一次一个 job）。"""

    def __init__(self, *, db: Database, storage: StorageManager, max_keep: int = MAX_KEEP_JOBS):
        self.db = db
        self.storage = storage
        self._jobs: dict[str, FontBatchJob] = {}
        self._order: list[str] = []
        self._lock = threading.RLock()
        self._max_keep = max(1, int(max_keep))
        self._queue: "queue.Queue[str | None]" = queue.Queue()
        self._worker: threading.Thread | None = None
        self._stop = False

    # -- 提交 / 查询 ---------------------------------------------------------
    def submit(self, plan: FontBatchPlan, sources_total: int) -> FontBatchJob:
        job = FontBatchJob(
            id=_job_id(),
            project_id=plan.project_id,
            plan=plan,
            request=plan.request,
            created_at=now_ms(),
            progress=_empty_progress(sources_total, len(plan.files)),
        )
        with self._lock:
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._trim_locked()
            self._ensure_worker_locked()
        self._queue.put(job.id)
        return job

    def get(self, job_id: str) -> FontBatchJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self, *, project_id: str | None = None, limit: int = 10) -> list[FontBatchJob]:
        with self._lock:
            out: list[FontBatchJob] = []
            for job_id in reversed(self._order):
                job = self._jobs.get(job_id)
                if job is None:
                    continue
                if project_id and job.project_id != project_id:
                    continue
                out.append(job)
                if len(out) >= max(1, int(limit)):
                    break
            return out

    def cancel(self, job_id: str) -> FontBatchJob | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            with job.lock:
                if job.status == "queued":
                    job.cancelled = True
                    job.status = "cancelled"
                    job.current = None
                    job.finished_at = now_ms()
                elif job.status == "running":
                    job.cancelled = True
                return job

    # -- 输出 ---------------------------------------------------------------
    def to_dict(self, job: FontBatchJob) -> dict[str, Any]:
        with job.lock:
            snap = {
                "id": job.id,
                "project_id": job.project_id,
                "target_language": job.plan.target_language,
                "status": job.status,
                "created_at": job.created_at,
                "started_at": job.started_at,
                "finished_at": job.finished_at,
                "request": job.request,
                "progress": json.loads(json.dumps(job.progress, ensure_ascii=False)),
                "current": dict(job.current) if job.current else None,
                "errors": [dict(e) for e in job.errors],
            }
        return snap

    # -- 内部 ---------------------------------------------------------------
    def _trim_locked(self) -> None:
        while len(self._order) > self._max_keep:
            oldest = self._order[0]
            job = self._jobs.get(oldest)
            if job is not None and job.status in {"queued", "running"}:
                break
            self._order.pop(0)
            self._jobs.pop(oldest, None)

    def _ensure_worker_locked(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(
            target=self._worker_loop, name="moeflow-font-batch", daemon=True
        )
        self._worker.start()

    def _worker_loop(self) -> None:
        while not self._stop:
            try:
                job_id = self._queue.get()
            except Exception:  # noqa: BLE001 - pragma: no cover
                continue
            if job_id is None:
                break
            job = self.get(job_id)
            if job is None:
                continue
            with job.lock:
                if job.cancelled or job.status == "cancelled":
                    if job.finished_at is None:
                        job.finished_at = now_ms()
                    continue
                job.status = "running"
                job.started_at = now_ms()
            try:
                self._run_job(job)
                with job.lock:
                    if job.status not in {"failed", "cancelled"}:
                        job.status = "cancelled" if job.cancelled else "done"
            except BaseException as exc:  # noqa: BLE001 - 工作线程不能静默丢异常
                with job.lock:
                    if job.cancelled:
                        job.status = "cancelled"
                    else:
                        job.status = "failed"
                        if len(job.errors) < MAX_ERRORS:
                            job.errors.append(
                                {
                                    "file_id": "",
                                    "source_id": "",
                                    "stage": "font",
                                    "message": f"批量字体识别异常：{type(exc).__name__}: {str(exc)[:300]}",
                                }
                            )
            finally:
                with job.lock:
                    job.current = None
                    if job.finished_at is None:
                        job.finished_at = now_ms()

    def _bump(self, job: FontBatchJob, **counts: int) -> None:
        with job.lock:
            for name, value in counts.items():
                job.progress[name] = int(job.progress.get(name, 0)) + int(value)

    def _bump_kind(self, job: FontBatchJob, kind: str) -> None:
        with job.lock:
            by_kind = job.progress.setdefault("by_kind", {})
            by_kind[kind] = int(by_kind.get(kind, 0)) + 1

    def _record_error(self, job: FontBatchJob, fid: str, sid: str, message: str) -> None:
        with job.lock:
            if len(job.errors) < MAX_ERRORS:
                job.errors.append(
                    {
                        "file_id": fid,
                        "source_id": sid,
                        "stage": "font",
                        "message": str(message)[:500],
                    }
                )

    def _run_job(self, job: FontBatchJob) -> None:
        plan = job.plan
        db = self.db
        storage = self.storage
        pairs = _kana_pairs(db)
        # task-265 / round-32：候选池 = 原文字体库(kind=1)+备选替换字体库(kind=2)；
        # 库内无可定位字体时回退：显式原文字体目录 → 显式 Gakusan env → 系统/用户字体目录。
        candidate_source = "library"
        try:
            from .font_recognition import resolve_candidate_pool

            library_faces, library_meta = resolve_candidate_pool(db)
            candidate_source = str(library_meta.get("candidate_source") or "library")
        except Exception:  # noqa: BLE001 - 索引失败按空处理（recognize_text 会回退旧目录）
            library_faces = []
            library_meta = {"mode": "library", "candidate_source": "library"}
        # task-279：配对 key 对齐到 canonical family_key（常改 ProN → 通常版合并后的 key，如
        # g-otfjoshingopron → g-otfshingopro；否则 アンチック 之类的组合永远配不上）。
        try:
            from .font_recognition import kana_pairs_canonical

            pairs = kana_pairs_canonical(db, library_faces)
        except Exception:  # noqa: BLE001 - 归一失败退回原样（不配就对）
            pass
        total_files = len(plan.files)
        for page_no, meta in enumerate(plan.files, start=1):
            if job.cancelled:
                return
            fid = meta["fid"]
            try:
                image, _sha = _load_page_image(storage, db, fid)
            except ValueError as exc:
                self._record_error(job, fid, "", f"{meta['name']}：{exc}")
                self._bump(job, files_failed=1, files_done=1)
                continue
            rows = db.query_all(
                "SELECT slid, content, vertices_json, rank FROM source WHERE fid = ? ORDER BY rank",
                (fid,),
            )
            source_total = len(rows)
            for index, row in enumerate(rows):
                if job.cancelled:
                    return
                slid = str(row["slid"])
                with job.lock:
                    job.current = {
                        "file_id": fid,
                        "file_name": meta["name"],
                        "page": page_no,
                        "source_id": slid,
                        "source_index": index + 1,
                        "source_total": source_total,
                    }
                try:
                    outcome = self._recognize_source(
                        job, fid=fid, slid=slid, row=row, image=image, lang=plan.target_language,
                        pairs=pairs, top_k=plan.top_k, overwrite=plan.overwrite,
                        library_faces=library_faces,
                        candidate_source=candidate_source,
                    )
                except Exception as exc:  # noqa: BLE001 - 单框失败不拖垮整批
                    self._record_error(job, fid, slid, f"{type(exc).__name__}: {exc}")
                    self._bump(job, failed=1)
                    outcome = "failed"
                self._bump(job, sources_done=1)
                if outcome == "applied":
                    self._bump(job, applied=1)
                elif outcome == "failed":
                    pass
                else:
                    self._bump(job, **{outcome: 1})
            self._bump(job, files_done=1)

    def _recognize_source(
        self,
        job: FontBatchJob,
        *,
        fid: str,
        slid: str,
        row: Any,
        image: Image.Image,
        lang: str,
        pairs: dict[str, str],
        top_k: int,
        overwrite: bool,
        library_faces: list | None = None,
        candidate_source: str | None = None,
    ) -> str:
        """单个框：原文/框 → recognize_text → combos[0] → 写原字体；返回统计 key。"""
        text = str(row["content"] or "")
        if not text.strip():
            return "skipped_no_text"
        vertices = parse_vertices(row["vertices_json"])
        if vertices is None:
            return "skipped_no_box"
        width, height = image.size
        bbox = bbox_from_vertices(vertices, width, height)
        crop_w, crop_h = bbox[2] - bbox[0], bbox[3] - bbox[1]
        if crop_w < 8 or crop_h < 8:
            return "skipped_small_crop"
        crop = image.crop((bbox[0], bbox[1], bbox[2], bbox[3]))
        try:
            result = font_recognition.recognize_text(
                text,
                crop,
                orientation=None,
                top_k=top_k,
                kana_pairs=pairs,
                library_fonts=(library_faces or None),
                candidate_source=candidate_source,
            )
        except font_recognition.RecognitionError as exc:
            skip_key = _ERROR_CODE_TO_SKIP.get(str(exc.code))
            if skip_key is not None:
                return skip_key
            self._record_error(job, fid, slid, exc.message)
            return "failed"
        combos = result.get("combos") or []
        if not combos:
            return "skipped_low_confidence"
        combo = combos[0]
        outcome = apply_combo_to_typeset_font(
            self.db, pid=job.project_id, slid=slid, lang=lang, combo=combo, overwrite=overwrite
        )
        if outcome == "applied":
            kind = str(combo.get("kind") or "")
            if kind in ("combo", "single", "kana_only", "kanji_only"):
                self._bump_kind(job, kind)
        return outcome

    def shutdown(self, wait: bool = False) -> None:  # pragma: no cover - 关停路径
        self._stop = True
        self._queue.put(None)
        worker = self._worker
        if wait and worker is not None:
            worker.join(timeout=0.5)


# ---------------------------------------------------------------------------
# 管理器拿取（挂到 automation manager 上：app.py 的 shutdown 已调 automation.shutdown）
# ---------------------------------------------------------------------------
def get_font_batch_manager(request: Request) -> FontBatchManager:
    automation_mgr = getattr(request.app.state, "automation", None)
    manager = getattr(automation_mgr, "font_batch", None) if automation_mgr is not None else None
    if manager is None:
        manager = FontBatchManager(
            db=request.app.state.db, storage=request.app.state.storage
        )
        if automation_mgr is not None:
            automation_mgr.font_batch = manager
        else:  # pragma: no cover - 正常 app 必有 automation
            request.app.state.font_batch = manager
    return manager


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@router.post("", status_code=202, summary="提交批量字体识别任务（202；后台线程执行）")
def create_font_batch(
    payload: FontBatchCreateIn,
    request: Request,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> JSONResponse:
    """对所选页所有框跑字体识别 → 写 typeset_font 原字体；返回 202 + job。"""
    project = require_project(db, payload.project_id)
    pid = str(project["pid"])
    lang = _resolve_target(db, pid, payload.target_language, required=True)
    assert lang is not None  # required=True 保证
    files = _resolve_files(db, pid, payload.file_ids)
    fids = [item["fid"] for item in files]
    sources_total = _count_sources(db, fids)
    if sources_total == 0:
        raise ApiError(
            422,
            "FONT_BATCH_NO_SOURCES",
            "所选页面没有文本框 → 请先「框选」或「识别文本」，再做批量字体识别",
            files=len(fids),
            sources=0,
        )
    # task-265 / round-32：候选池 health（库驱动优先；默认回退系统/用户字体目录，或用户设置的字体目录）
    from .font_recognition import recognition_health

    health = recognition_health(db)
    if not health.get("ok"):
        raise ApiError(
            503,
            str(health.get("code") or "FONT_RECOGNITION_FONTS_MISSING"),
            str(
                health.get("message")
                or "字体识别不可用：请检查系统字体目录，或在「字库管理 → 字体目录设置」中设置原文字体文件夹"
            ),
        )
    top_k = int(payload.top_k or DEFAULT_TOP_K)
    plan = FontBatchPlan(
        project_id=pid,
        target_language=lang,
        files=files,
        overwrite=bool(payload.overwrite),
        top_k=top_k,
        request={
            "project_id": pid,
            "file_ids": fids,
            "target_language": lang,
            "overwrite": bool(payload.overwrite),
            "top_k": top_k,
            "threshold_percent": MIN_SCORE_PERCENT,
            "strategy": "overwrite" if payload.overwrite else "skip_existing",
        },
    )
    manager = get_font_batch_manager(request)
    job = manager.submit(plan, sources_total)
    body = manager.to_dict(job)
    body["status_url"] = f"/local/v1/automation/fonts/recognize-batch/{job.id}"
    return JSONResponse(status_code=202, content=body)


@router.get("", summary="批量字体识别任务列表（?project_id=&limit=；新的在前）")
def list_font_batches(
    request: Request,
    project_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=10, ge=1, le=50),
) -> dict[str, Any]:
    manager = get_font_batch_manager(request)
    jobs = manager.list(project_id=project_id, limit=limit)
    items = [manager.to_dict(job) for job in jobs]
    return {"items": items, "total": len(items)}


@router.get("/{job_id}", summary="批量字体识别任务进度 / 统计 / 错误")
def get_font_batch(job_id: str, request: Request) -> dict[str, Any]:
    manager = get_font_batch_manager(request)
    job = manager.get(job_id)
    if job is None:
        raise ApiError(
            404,
            "FONT_BATCH_NOT_FOUND",
            f"批量字体识别任务不存在（可能已被清理，或服务重启后内存任务丢失）：{job_id}",
        )
    return manager.to_dict(job)


@router.post("/{job_id}/cancel", summary="取消批量字体识别任务（source 边界生效）")
def cancel_font_batch(job_id: str, request: Request) -> dict[str, Any]:
    manager = get_font_batch_manager(request)
    job = manager.cancel(job_id)
    if job is None:
        raise ApiError(404, "FONT_BATCH_NOT_FOUND", f"批量字体识别任务不存在：{job_id}")
    return manager.to_dict(job)
