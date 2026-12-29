"""绑定项目图片增删/替换的增量同步（task-69）。

背景（用户场景）：已绑定/已同步（`mode=mirrored` + `uploaded_local=1`）的本地项目删除旧页、
导入新页；此前本地图片新增（`importing.import_image`）与删除（`DELETE /local/v1/files/<fid>`）
只写 SQLite，**没有任何上行同步**。界面只看 manual_sync outbox（无文件项）→ 永远“已同步”，
而线上仍是旧页；若新页平均体积超服务端 `max_avg_file_size_kb`（默认 1536KB）也无从提示。

本模块只做**纯计算 + 简短错误归一**（网络/DB 写入在 `manual_sync.ManualSyncManager._push_files`）：

* 删除集合：journal 里 `state=done` 且有 `server_fid`、但本地已不存在的旧页（只删本次上传自建的
  页，不碰线上新增/未映射文件）。
* 新增集合：本地没有 `sid` 的图片（新增/替换后的新页；同名替换也先按删除+新增处理）。
* 预检基数：`服务端 upload-policy 当前值 − 本地已删旧页 + 本地新增页`，顺序/单位/取整与
  `upload_guard.precheck_upload` 一致（页数 → 原图豁免 → 总大小 → 平均）。
  **必须扣除本次将删除的旧页**：否则「删旧 3 页 + 加新 5 页（平均 1747KB/页）」会被误算成
  `(3+5) 页平均 1094KB/页` 而放行。删除旧页后正确基数是 `0 + 5 页 → 1747KB/页 > 1536KB/页`。
* 预检不通过 → 不删远端、不传任何新页；错误进 manual outbox `needs_attention`（可见、可重试）。
* 预检通过 → 先删旧页、再逐张上传新页；每传完一张回填 `file.sid` + journal（失败可续传/重试）。
"""

from __future__ import annotations

from typing import Any

from .orchestrator import (
    PRECHECK_LIMITS,
    LocalFile,
    LocalSnapshot,
    _kb_to_mb_text,
    brief_limit_message,
    evaluate_precheck,
)

#: 图片类型（与 orchestrator.FILE_TYPE_IMAGE / backend FileType.IMAGE 同值）
FILE_TYPE_IMAGE = 2


def load_local_images(db: Any, pid: str) -> tuple[list[LocalFile], dict[str, str]]:
    """按服务端/编排器同一排序读本地图片 → (LocalFile 列表, fid→server sid 映射)。

    容忍 Labelplus 占位页（`sha256/ext` 为空）：仍计入页数（`bytes=0`），但
    `build_file_sync_plan` 不会尝试上传没有原图的占位页。
    """
    rows = db.query_all(
        "SELECT f.fid, f.name, f.sha256, f.content_type, f.page_rank, f.sid AS server_sid, "
        "io.ext, io.bytes "
        "FROM file f LEFT JOIN image_object io ON io.sha256 = f.sha256 "
        "WHERE f.pid = ? AND f.type = ? "
        "ORDER BY COALESCE(f.page_rank, 2147483647), f.sort_name, f.name",
        (pid, FILE_TYPE_IMAGE),
    )
    files: list[LocalFile] = []
    sid_by_fid: dict[str, str] = {}
    for index, row in enumerate(rows):
        sid = str(row["server_sid"] or "")
        if sid:
            sid_by_fid[str(row["fid"])] = sid
        files.append(
            LocalFile(
                fid=str(row["fid"]),
                name=str(row["name"]),
                sha256=str(row["sha256"] or ""),
                ext=str(row["ext"] or ""),
                content_type=str(row["content_type"] or "application/octet-stream"),
                bytes=int(row["bytes"] or 0),
                order=index,
            )
        )
    return files, sid_by_fid


def _split_deleted(
    local_files: list[LocalFile], journal: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """journal 中已 done、有 server_fid、但本地已不存在的旧页（只删本次上传自建的页）。"""
    journal = journal or {}
    journal_files = journal.get("files") if isinstance(journal.get("files"), dict) else {}
    local_ids = {item.fid for item in local_files}
    deleted: list[dict[str, Any]] = []
    for fid, item in journal_files.items():
        if not isinstance(item, dict) or item.get("state") != "done" or not item.get("server_fid"):
            continue
        if str(fid) in local_ids:
            continue
        byte_count = int(item.get("bytes") or 0)
        deleted.append(
            {
                "fid": str(fid),
                "server_fid": str(item["server_fid"]),
                "bytes": byte_count,
                # 与后端 math.ceil(size/1024) 同口径；旧日志缺 bytes 时按 0（保守不少扣）
                "kb": (byte_count + 1023) // 1024 if byte_count > 0 else 0,
                "name": str(item.get("name") or ""),
            }
        )
    return deleted


def _base_from_server(
    policy: dict[str, Any], deleted: list[dict[str, Any]]
) -> tuple[tuple[int, int, int], dict[str, Any]]:
    """服务端现有 − 本次将删除的旧页 → (base_count, base_kb, base_bytes), 调整后的 policy。"""
    deleted_kb = sum(int(item["kb"]) for item in deleted)
    deleted_bytes = sum(int(item["bytes"]) for item in deleted)
    base_count = max(int(policy["project_image_count"]) - len(deleted), 0)
    base_kb = max(int(policy["project_image_size_kb"]) - deleted_kb, 0)
    base_bytes = max(int(policy["project_image_bytes"]) - deleted_bytes, 0)
    base_policy = {
        **policy,
        "project_image_count": base_count,
        "project_image_size_kb": base_kb,
        "project_image_bytes": base_bytes,
    }
    return (base_count, base_kb, base_bytes), base_policy


def effective_policy_payload(
    project_policy: dict[str, Any] | None,
    journal: dict[str, Any] | None,
    local_files: list[LocalFile],
    sid_by_fid: dict[str, str],
) -> dict[str, Any]:
    """绑定项目 `/upload-policy` 的「生效用量」：服务端现有 − 已删旧页 + 已有未同步本地图片。

    返回服务端生效上限（页数/总大小/平均/原图豁免/source）＋ effective current。
    前端 FileList / EbookImportModal 再叠加「本次选中」即可与后端入口闸门同基数。
    """
    pp = dict(project_policy or {})
    policy = _normalize_policy(pp)
    deleted = _split_deleted(local_files, journal)
    (base_count, base_kb, base_bytes), _ = _base_from_server(policy, deleted)
    unsynced = [item for item in local_files if not sid_by_fid.get(item.fid)]
    unsynced_kb = sum((int(item.bytes or 0) + 1023) // 1024 for item in unsynced)
    unsynced_bytes = sum(int(item.bytes or 0) for item in unsynced)
    return {
        **pp,
        "upload_original": bool(policy["upload_original"]),
        "can_upload_original": bool(policy["can_upload_original"]),
        "max_pages_per_project": int(policy["max_pages_per_project"]),
        "max_project_size_kb": int(policy["max_project_size_kb"]),
        "max_avg_file_size_kb": int(policy["max_avg_file_size_kb"]),
        "project_image_count": base_count + len(unsynced),
        "project_image_size_kb": base_kb + unsynced_kb,
        "project_image_bytes": base_bytes + unsynced_bytes,
        "pending_file_count": len(unsynced),
        "deleted_file_count": len(deleted),
    }


def build_import_precheck(
    *,
    pid: str,
    local_files: list[LocalFile],
    sid_by_fid: dict[str, str],
    journal: dict[str, Any] | None,
    project_policy: dict[str, Any] | None,
    incoming: list[tuple[str, int]],
    extra_kb: int = 0,
) -> dict[str, Any]:
    """本地新增/导入入口的强制预检（commit 前）。

    基数 = 服务端现有 − 已删旧页 + 已有未同步本地图片（sid=NULL） + 本次新增/替换页；
    页面数/总大小/平均顺序与 upload_guard 一致（原图豁免只跳体积两项）。
    ``incoming`` 为 ``[(name, size_bytes), ...]``（本批整批相加）；``extra_kb`` 用于
    ebook merge 的「回填占位页」：占位页已在基数里（页数不增），只增加体积。
    """
    policy = _normalize_policy(project_policy)
    deleted = _split_deleted(local_files, journal)
    (base_count, base_kb, base_bytes), base_policy = _base_from_server(policy, deleted)
    unsynced = [item for item in local_files if not sid_by_fid.get(item.fid)]
    adding: list[LocalFile] = list(unsynced)
    for index, (name, size) in enumerate(incoming):
        adding.append(
            LocalFile(
                fid=f"__incoming_{index}",
                name=str(name),
                sha256="",
                ext="",
                content_type="",
                bytes=int(size or 0),
                order=len(local_files) + index,
            )
        )
    if extra_kb:
        base_policy = {
            **base_policy,
            "project_image_size_kb": int(base_policy["project_image_size_kb"]) + int(extra_kb),
            "project_image_bytes": int(base_policy["project_image_bytes"]) + int(extra_kb) * 1024,
        }
    snapshot = LocalSnapshot(
        pid=pid, name="", intro="", source_language="", target_languages=[], files=list(local_files)
    )
    precheck = evaluate_precheck(snapshot, adding, base_policy)
    return {
        "ok": not precheck.get("blocked"),
        "precheck": precheck,
        "deleted": deleted,
        "base": {
            "count": base_count,
            "size_kb": base_kb,
            "bytes": base_bytes,
            "deleted_count": len(deleted),
            "unsynced_count": len(unsynced),
            "incoming_count": len(incoming),
        },
    }


def _normalize_policy(project_policy: dict[str, Any] | None) -> dict[str, Any]:
    """服务端 upload-policy → 预检 policy（缺字段回退内置默认，与 orchestrator 一致）。"""
    pp = project_policy or {}

    def _int(value: Any, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    current_count = _int(pp.get("project_image_count"), 0)
    current_kb = _int(pp.get("project_image_size_kb"), 0)
    current_bytes = _int(pp.get("project_image_bytes"), current_kb * 1024)
    return {
        "max_pages_per_project": _int(pp.get("max_pages_per_project"), PRECHECK_LIMITS["max_pages"]),
        "max_project_size_kb": _int(pp.get("max_project_size_kb"), PRECHECK_LIMITS["max_total_kb"]),
        "max_avg_file_size_kb": _int(pp.get("max_avg_file_size_kb"), PRECHECK_LIMITS["max_avg_kb"]),
        # upload-policy 的 upload_original 已是「两级授权与」的生效值
        "upload_original": bool(pp.get("upload_original")),
        "can_upload_original": bool(pp.get("can_upload_original")),
        "upload_original_setting": bool(pp.get("upload_original_setting")),
        "can_keep_files": bool(pp.get("can_keep_files")),
        "effective_keep_files_on_finish": bool(pp.get("effective_keep_files_on_finish")),
        "project_image_count": current_count,
        "project_image_size_kb": current_kb,
        "project_image_bytes": current_bytes,
        "source": str(pp.get("source") or "SITE_DEFAULT"),
        "fallback_defaults": not all(
            pp.get(k) is not None
            for k in ("max_pages_per_project", "max_project_size_kb", "max_avg_file_size_kb")
        ),
    }


def build_file_sync_plan(
    *,
    pid: str,
    local_files: list[LocalFile],
    sid_by_fid: dict[str, str],
    journal: dict[str, Any] | None,
    project_policy: dict[str, Any] | None,
) -> dict[str, Any]:
    """算出本次图片同步的删除/新增集合 + 与服务端同口径的预检结果（纯函数，可单测）。"""
    policy = _normalize_policy(project_policy)
    deleted = _split_deleted(local_files, journal)
    deleted_kb = sum(int(item["kb"]) for item in deleted)
    # 服务端现有 − 本次将删除的旧页 = 上传/删除动作发生前的有效基数
    (base_count, base_kb, base_bytes), base_policy = _base_from_server(policy, deleted)
    # 只上传有原图的新页；Labelplus 占位页（sha/ext 为空）不计入 adding（也不上传）
    adding = [
        item
        for item in local_files
        if not sid_by_fid.get(item.fid) and item.sha256 and item.ext
    ]
    snapshot = LocalSnapshot(
        pid=pid,
        name="",
        intro="",
        source_language="",
        target_languages=[],
        files=list(local_files),
    )
    precheck = evaluate_precheck(snapshot, adding, base_policy)
    return {
        "ok": not precheck.get("blocked"),
        "deleted": deleted,
        "adding": adding,
        "precheck": precheck,
        "policy": base_policy,
        "base": {
            "count": base_count,
            "size_kb": base_kb,
            "bytes": base_bytes,
            "deleted_count": len(deleted),
            "deleted_kb": deleted_kb,
            "adding_count": len(adding),
            "adding_kb": int(precheck.get("adding_kb") or 0),
            "expected_count": int(precheck.get("pages_expected") or 0),
            "expected_kb": int(precheck.get("total_kb") or 0),
            "avg_kb": int(precheck.get("avg_kb") or 0),
        },
    }


def limit_rejection_from_server(exc: Any) -> dict[str, Any] | None:
    """把服务端 10110/10202/10203 拒绝归一成预检同形 blocker（含短文案）；非限额错误返回 None。

    服务端 `upload_guard.precheck_upload` 是唯一真相：即便本地预检放行，403 也要落到可见状态。
    """
    body = exc.body if isinstance(getattr(exc, "body", None), dict) else {}
    raw_code: Any = body.get("code", getattr(exc, "code", None))
    try:
        code_num = int(raw_code)
    except (TypeError, ValueError):
        code_num = None

    def _int(value: Any, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    if code_num == 10203:
        file_count = _int(body.get("file_count"))
        total_kb = _int(body.get("total_kb") or body.get("expected"))
        avg_kb = _int(body.get("avg"), (total_kb // file_count) if file_count > 0 else 0)
        limit = _int(body.get("limit"))
        limit_text = str(body.get("limit_text") or f"{_kb_to_mb_text(limit)} / 页")
        blocker = {
            "code": "AVG_SIZE",
            "limit_kb": limit,
            "limit_text": limit_text,
            "current_kb": _int(body.get("current")),
            "adding_kb": _int(body.get("adding")),
            "expected_kb": total_kb,
            "expected_count": file_count,
            "avg_kb": avg_kb,
            "avg_text": _kb_to_mb_text(avg_kb),
            "exceeded_kb": avg_kb - limit,
            "message": str(body.get("message") or "文件平均大小超过限制，请压缩后重新上传"),
        }
        blocker["short"] = (
            f"超过上传限制：文件平均大小超限（上传后平均 {_kb_to_mb_text(avg_kb)}/页，"
            f"上限 {_kb_to_mb_text(limit)}/页）"
        )
        blocker["server_code"] = 10203
        return blocker
    if code_num == 10202:
        limit = _int(body.get("limit"))
        expected = _int(body.get("expected"))
        limit_text = str(body.get("limit_text") or _kb_to_mb_text(limit))
        blocker = {
            "code": "TOTAL_SIZE",
            "limit_kb": limit,
            "limit_text": limit_text,
            "current_kb": _int(body.get("current")),
            "adding_kb": _int(body.get("adding")),
            "expected_kb": expected,
            "exceeded_kb": expected - limit,
            "message": str(body.get("message") or "项目总大小超过限制，请压缩后重新上传"),
        }
        blocker["short"] = (
            f"超过上传限制：总大小超限（上传后 {_kb_to_mb_text(expected)}，上限 {limit_text}）"
        )
        blocker["server_code"] = 10202
        return blocker
    if code_num == 10110:
        limit = _int(body.get("limit"))
        expected = _int(body.get("expected"))
        blocker = {
            "code": "PAGE_LIMIT",
            "limit": limit,
            "current": _int(body.get("current")),
            "adding": _int(body.get("adding")),
            "expected": expected,
            "exceeded": expected - limit,
            "message": str(body.get("message") or "项目页数超过限制"),
        }
        blocker["short"] = f"超过上传限制：页数超限（上传后共 {expected} 页，上限 {limit} 页）"
        blocker["server_code"] = 10110
        return blocker
    return None


def brief_precheck_blocker(blocker: dict[str, Any]) -> str:
    """预检 blocker → 界面短文案（缺失 short 时按字段补算）。"""
    return brief_limit_message(blocker)


_LIMIT_CODE_NUM = {"PAGE_LIMIT": 10110, "TOTAL_SIZE": 10202, "AVG_SIZE": 10203}


def api_error_fields(blocker: dict[str, Any]) -> dict[str, Any]:
    """预检 blocker → 本地入口 422 响应体（网页版 UploadLimitErrorPayload 字段 + 短文案）。

    数值 code 与线上 `upload_guard` 同码（10110/10202/10203），FileList 的
    `parseUploadLimitError` 可识别并弹「网页版同款」算数弹窗；`message` 为统一短文案，
    `detail` 保留长算数（日志/tooltip）。
    """
    code = str(blocker.get("code") or "")
    payload: dict[str, Any] = {
        "code": _LIMIT_CODE_NUM.get(code, code),
        "error": "UploadLimitBlocked",
        "message": brief_precheck_blocker(blocker),
        "detail": str(blocker.get("message") or ""),
    }
    if code == "PAGE_LIMIT":
        payload.update(
            {
                "limit": blocker.get("limit"),
                "current": blocker.get("current"),
                "adding": blocker.get("adding"),
                "expected": blocker.get("expected"),
                "exceeded": blocker.get("exceeded"),
            }
        )
    elif code == "TOTAL_SIZE":
        payload.update(
            {
                "limit": blocker.get("limit_kb"),
                "current": blocker.get("current_kb"),
                "adding": blocker.get("adding_kb"),
                "expected": blocker.get("expected_kb"),
                "exceeded": blocker.get("exceeded_kb"),
                "limit_text": blocker.get("limit_text"),
            }
        )
    elif code == "AVG_SIZE":
        payload.update(
            {
                "limit": blocker.get("limit_kb"),
                "current": blocker.get("current_kb"),
                "adding": blocker.get("adding_kb"),
                "expected": blocker.get("expected_kb"),
                "file_count": blocker.get("expected_count"),
                "total_kb": blocker.get("expected_kb"),
                "avg": blocker.get("avg_kb"),
                "avg_text": blocker.get("avg_text"),
                "limit_text": blocker.get("limit_text"),
                "exceeded": blocker.get("exceeded_kb"),
            }
        )
    return payload
