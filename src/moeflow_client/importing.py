"""单张图片导入的**共享实现**。

两套入口共用同一份落盘/落库逻辑，避免"P0 导入"和"main UI 上传"行为分叉：

* `POST /local/v1/workspace/projects/{pid}/files`  （P0 / 极简页；multipart 字段 `files`，可多张）
* `POST /local/v1/projects/{pid}/files`            （与线上 `/v1/projects/{pid}/files` 同构；main UI FilePond 用）

两者都：校验类型 → Pillow 真解码 → 同名检查 → **本地单项目限额（页数 / 体积）** →
内容寻址落盘 `storage\\` → 写 `file` + `image_object`（对已有内容 `ref_count + 1`）。
**纯本地行为，不触达服务端**（决策 §L23.3：本地导入不触发线上配额闸门）。

⚠️ 2026-12-22（task-92）：本地单项目限额**真的拦截**（之前只是显示）：
页数 / 体积任一超限 → `rejected`（`reason = LOCAL_LIMIT_PAGES` / `LOCAL_LIMIT_SIZE`，
`detail` 带当前/上限/本次/超出数字 + 结构化字段 `limit/current/adding/expected/exceeded/unit`）。
限额读 `<data_dir>/config.toml` 的 `[limits]`（默认 1000 页 / 2048 MB，可在「本地工具」页调）。

📌 2026-12-25（task-226）**多图上传页序**：
`page_rank` 是本地权威页序，但 FilePond 会并发 POST 多张图（`maxParallelUploads=5`）——
若按 `MAX(page_rank)+1` 的**到达顺序**分配，页序就会乱（用户报的 bug）。
调用方（`api/v1compat.py::upload_project_file`）可随每个请求带
`upload_batch` / `upload_index` / `upload_count`（前端按**自然文件名序**给同批文件编号）；
本模块在写事务里为新批次登记一段 `page_rank` 预留区间（`upload_batch` 表），
每个文件拿 `base_rank + upload_index` —— 与并发到达顺序无关、且跨批按批次顺序排后。
不带这三个字段时行为不变（逐张追加到 `MAX(page_rank)+1`，仍会把已登记批次区间
也算进「下一个空闲位」，不会与并发批次的预留区间撞号）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .db import Database, now_ms
from .ids import PREFIX_FILE, new_id
from .limits import load_limits
from .models import FILE_TYPE_IMAGE, build_sort_name
from .storage import (
    ALLOWED_SUFFIXES,
    ImageDecodeError,
    ImageTooLargeError,
    StorageManager,
    file_size_kb,
    inspect_image_bytes,
    sanitize_filename,
)

__all__ = ["ImportOutcome", "import_image", "normalize_upload_order"]

STATUS_ADDED = "added"
STATUS_SKIPPED = "skipped"
STATUS_REJECTED = "rejected"

#: 上传批次登记（`upload_batch` 表）保留时长：24h（晚到的重试仍拿到同一个 base_rank）
UPLOAD_BATCH_TTL_MS = 24 * 60 * 60 * 1000
#: 单批最多文件数（防御性上限：`upload_count` 只用于预留区间，不能无限大）
MAX_UPLOAD_BATCH_COUNT = 10_000
#: 批次 id 最大长度（前端用 `ub_<uuid>`，39 字符）
MAX_UPLOAD_BATCH_ID_LEN = 64


def _to_int(value: object, field: str) -> int:
    if isinstance(value, bool):
        raise TypeError(f"{field} 必须是整数")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text and (text.isdigit() or (text[0] in "+-" and text[1:].isdigit())):
            return int(text)
        raise ValueError(f"{field} 必须是整数")
    raise TypeError(f"{field} 必须是整数")


def normalize_upload_order(
    upload_batch: object, upload_index: object, upload_count: object
) -> tuple[str, int, int] | None:
    """校验并归一化上传顺序提示（`upload_batch` / `upload_index` / `upload_count`）。

    三者要么**全缺省**（旧前端 / 单张上传 → 保持 `MAX(page_rank)+1` 追加），要么**全给出**：

    * `upload_batch`：1..64 字符的非空字符串（前端用 `ub_<uuid>`）；
    * `upload_count`：1..10000 的整数（本批文件数）；
    * `upload_index`：0 <= index < count 的整数（自然文件名序，0 起）。

    非法入参 → `ValueError` / `TypeError`（`api/v1compat.py` 会映射成 422 `UPLOAD_ORDER_INVALID`）。
    """
    fields = (upload_batch, upload_index, upload_count)
    blank = [
        value is None or (isinstance(value, str) and value.strip() == "")
        for value in fields
    ]
    if all(blank):
        return None
    if any(blank):
        raise ValueError(
            "upload_batch / upload_index / upload_count 必须同时提供（或全部省略）"
        )
    if not isinstance(upload_batch, str):
        raise TypeError("upload_batch 必须是字符串")
    batch = upload_batch.strip()
    if not batch or len(batch) > MAX_UPLOAD_BATCH_ID_LEN:
        raise ValueError(
            f"upload_batch 长度必须在 1..{MAX_UPLOAD_BATCH_ID_LEN} 之间"
        )
    count = _to_int(upload_count, "upload_count")
    index = _to_int(upload_index, "upload_index")
    if count < 1 or count > MAX_UPLOAD_BATCH_COUNT:
        raise ValueError(f"upload_count 必须在 1..{MAX_UPLOAD_BATCH_COUNT} 之间")
    if index < 0 or index >= count:
        raise ValueError("upload_index 必须在 0..upload_count-1 之间")
    return batch, index, count


def _next_free_page_rank(conn: sqlite3.Connection, pid: str) -> int:
    """项目尾部下一个可用 page_rank：`MAX(MAX(page_rank)+1, 所有批次预留末尾)`。

    必须把**已登记但还没落库完的批次预留区间**也算进去，否则并发批次会撞号。
    """
    row = conn.execute(
        "SELECT MAX("
        "COALESCE((SELECT MAX(page_rank) + 1 FROM file WHERE pid = ?), 0), "
        "COALESCE((SELECT MAX(base_rank + file_count) FROM upload_batch WHERE pid = ?), 0)"
        ") AS next_rank",
        (pid, pid),
    ).fetchone()
    if row is None or row["next_rank"] is None:
        return 0
    return int(row["next_rank"])


def _batch_base_rank(
    conn: sqlite3.Connection, pid: str, batch: str, count: int, now: int
) -> int:
    """取（或登记）本批的起始 page_rank —— 必须在写事务里调用（`BEGIN IMMEDIATE`）。"""
    row = conn.execute(
        "SELECT base_rank FROM upload_batch WHERE pid = ? AND batch_id = ?",
        (pid, batch),
    ).fetchone()
    if row is not None:
        return int(row["base_rank"])
    # 过期登记清理（24h 前）：只在新登记时做，避免每条请求都扫表
    conn.execute(
        "DELETE FROM upload_batch WHERE created_at < ?", (now - UPLOAD_BATCH_TTL_MS,)
    )
    base = _next_free_page_rank(conn, pid)
    conn.execute(
        "INSERT INTO upload_batch(pid, batch_id, base_rank, file_count, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (pid, batch, base, count, now),
    )
    return base


@dataclass(frozen=True)
class ImportOutcome:
    status: str  # added | skipped | rejected
    name: str
    reason: str = ""
    detail: str = ""
    fid: str | None = None
    # 本地限额拒绝时的结构化数字（页数 / KB；其它原因保持 None）
    limit: int | None = None
    current: int | None = None
    adding: int | None = None
    expected: int | None = None
    exceeded: int | None = None
    unit: str = ""


def _reject(name: str, reason: str, detail: str, **extra: object) -> ImportOutcome:
    return ImportOutcome(status=STATUS_REJECTED, name=name, reason=reason, detail=detail, **extra)  # type: ignore[arg-type]


def _kb_text(kb: int) -> str:
    """KB → 中文可读文本（大数带 MB，方便用户对照「本地限制」里的 MB 输入框）。"""
    if kb >= 1024:
        return f"{kb} KB（{kb / 1024:.1f} MB）"
    return f"{kb} KB"


def _check_local_limits(
    db: Database, storage: StorageManager, pid: str, name: str, size_bytes: int
) -> ImportOutcome | None:
    """本地单项目限额（页数 / 体积）：超限 → 拒绝结果；未超 → None。

    口径与 upload-policy 完全一致（`project_image_count` = `file(type=2)` 行数；
    `project_image_size_kb` = `SUM(file_size_kb)`；上限来自 `[limits]`）。
    先查页数再查体积（与网页端上传校验顺序一致）。新图本身不能用「重名跳过」逃过限额：
    同页同内容重复导入在前面已按 `skipped` 返回，不会走到这里。
    """
    limits = load_limits(storage.root)
    pages_row = db.query_one(
        "SELECT COUNT(*) AS c FROM file WHERE pid = ? AND type = ?", (pid, FILE_TYPE_IMAGE)
    )
    pages = int(pages_row["c"]) if pages_row is not None else 0
    size_row = db.query_one(
        "SELECT COALESCE(SUM(file_size_kb), 0) AS s FROM file WHERE pid = ? AND type = ?",
        (pid, FILE_TYPE_IMAGE),
    )
    current_kb = int(size_row["s"]) if size_row is not None else 0
    new_kb = file_size_kb(size_bytes)

    # ① 页数上限
    expected_pages = pages + 1
    if expected_pages > limits.max_pages_per_project:
        exceeded = expected_pages - limits.max_pages_per_project
        return _reject(
            name,
            "LOCAL_LIMIT_PAGES",
            f"超过本地单项目页数上限：当前 {pages} 页，本次 +1 页，上限 "
            f"{limits.max_pages_per_project} 页，超出 {exceeded} 页。"
            "请到「本地工具」页的「本地限制」里调大上限，或拆分项目后再上传。",
            limit=limits.max_pages_per_project,
            current=pages,
            adding=1,
            expected=expected_pages,
            exceeded=exceeded,
            unit="page",
        )

    # ② 总体积上限（本地不设平均单文件大小上限）
    expected_kb = current_kb + new_kb
    max_kb = limits.max_project_size_kb
    if expected_kb > max_kb:
        exceeded = expected_kb - max_kb
        limit_text = f"{limits.max_project_size_mb} MB（{max_kb} KB）"
        return _reject(
            name,
            "LOCAL_LIMIT_SIZE",
            f"超过本地单项目体积上限：当前 {_kb_text(current_kb)}，本次 +{_kb_text(new_kb)}，"
            f"上限 {limit_text}，超出 {_kb_text(exceeded)}。"
            "请压缩图片（JPG / WebP）后重试，或到「本地工具」页的「本地限制」里调大上限。",
            limit=max_kb,
            current=current_kb,
            adding=new_kb,
            expected=expected_kb,
            exceeded=exceeded,
            unit="kb",
        )
    return None


def import_image(
    db: Database,
    storage: StorageManager,
    pid: str,
    filename: str | None,
    data: bytes,
    *,
    upload_batch: str | int | None = None,
    upload_index: str | int | None = None,
    upload_count: str | int | None = None,
) -> ImportOutcome:
    """导入一张图片（返回 added/skipped/rejected 三态之一）。

    `upload_batch` / `upload_index` / `upload_count`（task-226，可选，三者同给）：
    同一批并发上传时按 `base_rank + upload_index` 分配 `page_rank`（批次首次出现时
    在写事务里登记预留区间），保证**最终页序 = 前端给出的顺序号**，与到达顺序无关。
    三者全部省略 → 维持旧行为：追加到项目尾部 `MAX(page_rank)+1`（仍避开已登记批次区间）。
    """
    order = normalize_upload_order(upload_batch, upload_index, upload_count)
    name = sanitize_filename(filename, fallback="image.png")
    suffix = Path(name).suffix.lower().lstrip(".")
    if suffix not in ALLOWED_SUFFIXES:
        return _reject(
            name,
            "UNSUPPORTED_TYPE",
            f"仅支持图片类型 {sorted(ALLOWED_SUFFIXES)}（收到 {suffix or '无扩展名'}）",
        )

    try:
        info = inspect_image_bytes(data)
    except ImageTooLargeError as exc:
        return _reject(name, "TOO_LARGE", str(exc))
    except ImageDecodeError as exc:
        return _reject(name, "DECODE_FAILED", str(exc))

    existing = db.query_one(
        "SELECT fid, sha256 FROM file WHERE pid = ? AND parent_fid = '' AND name = ?", (pid, name)
    )
    if existing is not None:
        if existing["sha256"] == info.sha256:
            return ImportOutcome(
                status=STATUS_SKIPPED,
                name=name,
                reason="DUPLICATE_NAME",
                detail="同名且内容相同，已跳过（幂等导入）",
            )
        return _reject(name, "DUPLICATE_NAME", "项目内已存在同名但内容不同的图片；请改名后再导入")

    # 本地单项目限额（task-92）：超页数 / 超体积 → 拒绝（带当前/上限/超出数字），不落盘不写库
    limit_outcome = _check_local_limits(db, storage, pid, name, info.size_bytes)
    if limit_outcome is not None:
        return limit_outcome

    # 先落盘（幂等、内容寻址），再写库；DB 失败最多留一个孤儿 blob，不影响正确性
    storage.put_image(data, info.sha256, info.ext)

    fid = new_id(PREFIX_FILE)
    ts = now_ms()
    try:
        with db.transaction() as conn:
            obj = conn.execute(
                "SELECT ref_count FROM image_object WHERE sha256 = ?", (info.sha256,)
            ).fetchone()
            if obj is None:
                conn.execute(
                    "INSERT INTO image_object(sha256, ext, bytes, width, height, origin, ref_count, "
                    "created_at, last_used_at) VALUES (?, ?, ?, ?, ?, 'local', 1, ?, ?)",
                    (info.sha256, info.ext, info.size_bytes, info.width, info.height, ts, ts),
                )
            else:
                conn.execute(
                    "UPDATE image_object SET ref_count = ref_count + 1, last_used_at = ? WHERE sha256 = ?",
                    (ts, info.sha256),
                )
            if order is not None:
                batch, index, count = order
                page_rank = _batch_base_rank(conn, pid, batch, count, ts) + index
            else:
                # 旧路径：追加到项目尾部（同样把批次预留区间算进「下一个空闲位」）
                page_rank = _next_free_page_rank(conn, pid)
            conn.execute(
                "INSERT INTO file(fid, sid, pid, parent_fid, name, type, sort_name, dir_sort_name, "
                "page_rank, sha256, file_size_kb, width, height, content_type, created_at, updated_at, dirty) "
                "VALUES (?, NULL, ?, '', ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                (
                    fid,
                    pid,
                    name,
                    FILE_TYPE_IMAGE,
                    build_sort_name(name),
                    page_rank,
                    info.sha256,
                    file_size_kb(info.size_bytes),
                    info.width,
                    info.height,
                    info.content_type,
                    ts,
                    ts,
                ),
            )
    except sqlite3.IntegrityError:
        return _reject(name, "DUPLICATE_NAME", "导入时同名文件已被并发写入，请重试")

    return ImportOutcome(status=STATUS_ADDED, name=name, fid=fid)
