"""客户端本地电子书导入端点（EPUB / PDF → 新建本地项目 / 导入到已有本地项目 + 章节）。

与网页版 `ebook-web`（task-189 / task-196）同一套契约，仅根路径换成客户端 `/local/v1`：

    # team-scoped（task-190）：新建项目
    POST   /local/v1/teams/local-team/ebooks/inspect              multipart file
    POST   /local/v1/teams/local-team/ebooks/{token}:import       JSON  （token 32hex）
    DELETE /local/v1/teams/local-team/ebooks/{token}              → 清理暂存

    # project-scoped（task-197）：导入到已有项目（追加页 + 章节）
    POST   /local/v1/projects/{pid}/ebooks/inspect                multipart file
    POST   /local/v1/projects/{pid}/ebooks/{token}:import         JSON  {chapterIndexes}
    DELETE /local/v1/projects/{pid}/ebooks/{token}                → 清理暂存

* 本地单用户：无需 authorization（与其它 `/local/v1` 端点一致；X-MoeFlow-Local 默认不启用）。
* 团队固定 `local-team`、项目集固定 `local-project-set`（其它 → 404，同本地项目集端点）。
* 限额用**本地** `limits.py`（默认 1000 页 / 2048 MB，用户可调；无独立平均上限），
  `inspect.limits` 返回本地实际值（camelCase，供前端预检 + 展示）；超限 422
  `LOCAL_LIMIT_PAGES` / `LOCAL_LIMIT_SIZE`（与本地图片上传同一套错误码）。project-scoped
  的 `current` 计入项目已有图片页数 / `SUM(file_size_kb)`（`check_selection_limits`）。
* token meta 记 `scope`（`team` | `project`；旧 token 无 scope 视为 `team`）与 `projectID`：
  team / project 互串、跨项目 → 422 `EBOOK_TOKEN_SCOPE_MISMATCH`（import 与 DELETE 均校验）。
* inspect 的 `chapters[]` 另含 additive `sizeKb`（逐页 ceil 之和，供精确预检）。
* 错误信封沿用本地 `ApiError`：`{code, message, ...}`，另附 `error = code` 兼容。

task-201（与 ebook-web v3 对齐）：

* **gate**：project inspect/import 在项目已有真实图片（任何 image file `sha256` 非空 / `file_size_kb>0`）
  时 → 422 `EBOOK_PROJECT_HAS_IMAGES`（「当前项目已有图片，不能使用 EPUB / PDF 导入」）；
  import 的 gate 在 token 校验之前；DELETE 不受限。空项目 / 仅 Labelplus 占位项目允许。
* **project inspect** 多一个 `projectContext`：`{hasImages, translationCount, translationFiles[],
  pageSources[], pageSizeKb[]}`（team inspect 不加；`pageSizeKb` 逐页 ceil、Σ==totalSizeKb）。
* **project import** 请求体可带 `merge?: {matchMode?: "name"|"order", unmatchedPages?: "skip"|"import"}`
  （默认 name/import；name 模式 **source stem 优先于页码**）。项目有占位 → merge 合并（匹配页回填原占位、
  未匹配 import 页续编新 file）；
  无占位 → 完全走 task-197 v2（merge 忽略）。0 可导页 → 422 `EBOOK_NOTHING_TO_IMPORT`；
  非法 merge → 422 `EBOOK_MERGE_INVALID`；合并成功文案「导入成功，已合并译文并追加图片」。

task-263（新建项目空白页的虚线框导入，2026-12-26）：

* inspect / import 的 kind 新增 `zip`（压缩包）与 `txt`（Labelplus）；
* import body 新增 `targetLanguages`（多目标语言数组；兼容老 `targetLanguage`）与
  `sourceLanguage`（空白页面表单的「源语言」；与目标语言相同 → 422 `EBOOK_SOURCE_TARGET_SAME`）；
* inspect 新增 additive 字段：`translationLanguages` / `textRole` / `autoTranslation` /
  `labelCount` / `sourceTextCount` / `warnings`（EPUB/PDF 响应不含，保持兼容）；
* TXT / 未标语言 Labelplus 译文 → `autoTranslation=true`：只允许单目标语言，否则 422
  `LABELPLUS_MULTI_TARGET`；
* project-scope（导入已有项目）仍只支持 EPUB / PDF；ZIP / TXT 只走「新建本地项目」。
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .. import ebook_import as ebooks
from ..db import Database
from ..errors import ApiError
from ..limits import load_limits
from ..storage import StorageManager, sanitize_filename
from . import client_translation_defaults as client_defaults
from . import v1views as views
from .deps import get_db, get_storage, require_project

router = APIRouter(tags=["local-ebooks"])

#: 客户端唯一本地团队 / 项目集（与 v1compat 的 `views.LOCAL_TEAM_ID` 一致）
LOCAL_TEAM_ID = views.LOCAL_TEAM_ID
LOCAL_PROJECT_SET_ID = views.LOCAL_PROJECT_SET_ID


# ---------------------------------------------------------------------------
# 校验 / 工具
# ---------------------------------------------------------------------------
def _require_local_team(team_id: str) -> None:
    if team_id != LOCAL_TEAM_ID:
        raise ApiError(404, "TEAM_NOT_FOUND", f"本地团队不存在: {team_id}", team_id=team_id)


def _api_error(exc: ebooks.EbookError) -> ApiError:
    """EbookError → 本地 `ApiError`（保留结构化字段；`error` = code 兼容网页端信封）。"""
    extra = dict(exc.extra)
    extra.setdefault("error", exc.code)
    return ApiError(exc.status_code, exc.code, exc.message, **extra)


def _known_language_codes(db: Database) -> list[str]:
    """本地可选语言 code（canonical 目录 + 库里实际出现过的 code）。"""
    extra: set[str] = set()
    for row in db.query_all("SELECT source_language, target_languages_json FROM project"):
        if row["source_language"]:
            extra.add(str(row["source_language"]))
        extra.update(views.project_target_languages(row))
    return [item["code"] for item in views.language_catalog(sorted(extra))]


def _default_target_languages(db: Database) -> list[str]:
    """本地默认目标语言链：项目集设置 → 客户端默认（设置 → 模型（LLM）→ 翻译设置）。

    round9：客户端没有「站点默认」；未单独设置的项目集沿用客户端默认目标语言
    （内建默认 `["zh-CN", "zh-TW"]`，含繁中）。
    """
    project_set = views.local_project_set(db)
    configured = [str(x) for x in (project_set.get("default_target_languages") or []) if str(x).strip()]
    return configured or client_defaults.client_default_target_languages(db)


#: 与 ebook-web 同口径的建项目文案限制（`PROJECT_NAME_MAX` / `PROJECT_INTRO_MAX`；UI 同）
PROJECT_NAME_MAX = 40
PROJECT_INTRO_MAX = 150


def _resolve_target_languages(
    db: Database,
    raw: str | None,
    raw_many: list[str] | None = None,
) -> list[str]:
    """目标语言校验 / 缺省。

    task-263：优先 `targetLanguages`（多语言数组；ZIP 多语言译文 / 多目标项目）；
    兼容老的单个 `targetLanguage`；都缺省 → 项目集设置 → 客户端默认（全部）。
    """
    known = _known_language_codes(db)
    if raw_many:
        result: list[str] = []
        for item in raw_many:
            code = views.canonical_language_code(str(item).strip())
            if code not in known:
                raise ApiError(
                    422,
                    "LANGUAGE_INVALID",
                    f"不支持的目标语言 {item!r}（可选：{' / '.join(known)}）",
                    field="targetLanguages",
                    allowed=known,
                )
            if code not in result:
                result.append(code)
        if result:
            return result
    if raw is not None and str(raw).strip():
        code = str(raw).strip()
        if code not in known:
            raise ApiError(
                422,
                "LANGUAGE_INVALID",
                f"不支持的目标语言 {code!r}（可选：{' / '.join(known)}）",
                field="targetLanguage",
                allowed=known,
            )
        return [code]
    defaults = [code for code in _default_target_languages(db) if code in known]
    if defaults:
        return defaults
    # 极端兜底（客户端默认恒含 canonical 的 zh-CN / zh-TW，正常不会走到这里）
    return known[:1]


def _resolve_source_language(
    db: Database,
    raw: str | None,
    meta_language: Any,
    targets: list[str],
    known: list[str],
) -> str:
    """源语言：task-263 显式 `sourceLanguage`（空白页表单的「源语言」）优先。

    * 显式值必须在语言目录内；与任一目标语言相同 → 422 `EBOOK_SOURCE_TARGET_SAME`；
    * 缺省（老调用 / web 兼容）→ 沿用电子书 metadata 语言推断 `_choose_source_language`。
    """
    if raw is not None and str(raw).strip():
        code = views.canonical_language_code(str(raw).strip())
        if code not in known:
            raise ApiError(
                422,
                "LANGUAGE_INVALID",
                f"不支持的源语言 {raw!r}（可选：{' / '.join(known)}）",
                field="sourceLanguage",
                allowed=known,
            )
        if code in set(targets):
            raise ApiError(
                422,
                "EBOOK_SOURCE_TARGET_SAME",
                f"源语言不能与目标语言相同（{code}），请修改源语言或目标语言后再试",
                sourceLanguage=code,
                targetLanguages=list(targets),
            )
        return code
    # round9：缺省源语言优先用「客户端默认原文语言」（可在 设置 → 模型（LLM）→ 翻译设置 修改）
    return _choose_source_language(
        meta_language,
        targets,
        known,
        preferred=client_defaults.client_default_source_language(db),
    )


def _choose_source_language(
    meta_language: Any,
    targets: list[str],
    known: list[str],
    preferred: str | None = None,
) -> str:
    """书的 metadata 语言 → 合法源语言（不得与任一目标语言相同）；否则回退客户端默认 / ja / zh-CN。"""
    target_set = set(targets)
    by_lower = {code.lower(): code for code in known}
    raw = str(meta_language or "").strip().lower().replace("_", "-")
    candidate: str | None = by_lower.get(raw) if raw else None
    if candidate is None and raw:
        base = raw.split("-")[0]
        if base == "zh":
            if any(part in raw for part in ("hant", "tw", "hk", "mo")):
                candidate = by_lower.get("zh-tw") or by_lower.get("zh-hant")
            else:
                candidate = by_lower.get("zh-cn") or by_lower.get("zh-hans")
        else:
            candidate = by_lower.get(base)
    if candidate and candidate not in target_set:
        return candidate
    for fallback in (preferred, "ja", "zh-CN", "en", "ko", "zh-TW"):
        if fallback and fallback in known and fallback not in target_set:
            return fallback
    raise ApiError(
        422,
        "EBOOK_SOURCE_LANGUAGE_UNRESOLVED",
        "无法确定源语言：电子书语言与目标语言相同，请更换目标语言",
        targetLanguages=targets,
    )


def _project_name(meta: dict[str, Any], raw_name: str | None) -> str:
    """项目名：显式 name 优先（去空白）；缺省 = 书名（截断 40）；兜底文件名 / 未命名项目。"""
    if raw_name is not None and str(raw_name).strip():
        return str(raw_name).strip()
    title = ebooks._clean_text(meta.get("title") or "")  # noqa: SLF001 - 同包文本工具
    if not title:
        title = ebooks._clean_text(Path(str(meta.get("filename") or "")).stem)  # noqa: SLF001
    return title[: ebooks.MAX_DEFAULT_PROJECT_NAME_LEN].strip() or "未命名项目"


def _limits_payload(limits: Any) -> dict[str, Any]:
    """inspect.limits（camelCase，与 ebook-web 对齐；客户端=本地限额的实际值）。

    本地不设独立「平均单文件大小」上限 → `maxAvgFileSizeKb` 等于总体积上限（永不单独触发）；
    本地没有线上「原图授权跳过体积」的豁免 → `uploadOriginalExempt=False`；
    `*Mb` 为展示文案（同 ebook-web 的 `"200 MB"` / `"1.5 MB"` 形态）。
    """
    return {
        "maxPagesPerProject": limits.max_pages_per_project,
        "maxProjectSizeKb": limits.max_project_size_kb,
        "maxAvgFileSizeKb": limits.max_project_size_kb,
        "maxProjectSizeMb": f"{limits.max_project_size_mb} MB",
        "maxAvgFileSizeMb": f"{limits.max_project_size_mb} MB",
        "uploadOriginalExempt": False,
    }


def _chapters_payload(meta: dict[str, Any]) -> list[dict[str, Any]]:
    """inspect 返回的 chapters：含 task-197 additive `sizeKb`（逐页 ceil 之和）。

    老 token 的 meta（task-190 签发、无 `sizeKb`）按 pages 现场补算（TTL 2h 内向后兼容）。
    `bytes`/`totalBytes` 仍为原始字节和（不变）。
    """
    chapters = meta.get("chapters") or []
    pages = meta.get("pages") or []
    out: list[dict[str, Any]] = []
    for chapter in chapters:
        item = dict(chapter)
        if "sizeKb" not in item:
            try:
                start = max(0, int(item.get("startPage", 0)))
                end = int(item.get("endPage", start))
                item["sizeKb"] = sum(
                    max(1, -(-int(page.get("size", 0)) // 1024)) for page in pages[start : end + 1]
                )
            except (TypeError, ValueError):  # pragma: no cover - 脏 meta
                item["sizeKb"] = 0
        out.append(item)
    return out


def _inspect_payload(
    meta: dict[str, Any],
    limits: Any,
    defaults: list[str],
    *,
    project_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    chapters = _chapters_payload(meta)
    # task-263：ZIP 的 project.json / 译文语言 → 更贴近包内容的默认目标语言建议
    suggested = [
        str(code).strip()
        for code in (meta.get("suggestedTargetLanguages") or [])
        if str(code).strip()
    ]
    payload = {
        "token": meta["token"],
        "filename": meta["filename"],
        "kind": meta["kind"],
        "title": meta["title"],
        "author": meta["author"],
        "language": meta["language"],
        "pageCount": meta["pageCount"],
        "totalBytes": meta["totalBytes"],
        # task-197（ebook-web 对齐）：全部页逐页 ceil(bytes/1024) 之和 == Σ chapters[].sizeKb；
        # 前端「当前 + 已选」大小预检用；`totalBytes` 仍是原始字节和。
        "totalSizeKb": sum(int(chapter.get("sizeKb") or 0) for chapter in chapters),
        "sourceBytes": meta["sourceBytes"],
        "chapters": chapters,
        "limits": _limits_payload(limits),
        "defaultTargetLanguages": suggested or list(defaults),
    }
    # task-263 additive：ZIP / TXT 的批注信息（EPUB/PDF 不含这些键，响应保持不变）
    for key in (
        "translationLanguages",
        "textRole",
        "autoTranslation",
        "labelCount",
        "sourceTextCount",
    ):
        if key in meta:
            payload[key] = meta[key]
    if meta.get("warnings"):
        payload["warnings"] = list(meta["warnings"])
    # task-201：仅 project-scope inspect 带 `projectContext`（team inspect 不加）
    if project_context is not None:
        payload["projectContext"] = project_context
    return payload


def _check_token_scope_for_delete(
    storage: StorageManager,
    token: str,
    *,
    scope: str,
    project_id: str | None = None,
) -> None:
    """DELETE 前的 token 归属校验（幂等：token 已不存在 → 放行，由 cleanup 返回 false）。

    task-197：project token 不能从 team 入口删、team token 不能从 project 入口删、项目 A 的
    token 不能从项目 B 删（→ 422 `EBOOK_TOKEN_SCOPE_MISMATCH`；token 保留，用对应入口可清）。
    """
    meta = ebooks.peek_staged_meta(storage.root, token)
    if meta is None:
        return
    token_scope = str(meta.get("scope") or "team")
    same_owner = scope != "project" or str(meta.get("projectID") or "") == str(project_id or "")
    if token_scope != scope or not same_owner:
        raise ApiError(
            422,
            "EBOOK_TOKEN_SCOPE_MISMATCH",
            "该导入凭证不属于当前入口，不能在此清理；请使用对应入口（团队导入 / 对应项目）重新操作",
            scope=token_scope,
        )


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------
class EbookImportIn(BaseModel):
    """`POST .../ebooks/{token}:import` 请求体（与 ebook-web 对齐；projectSetId 为别名）。"""

    name: str | None = Field(default=None, max_length=200)
    chapterIndexes: list[int] = Field(default_factory=list)
    targetLanguage: str | None = Field(default=None, max_length=32)
    # task-263：空白项目页的多目标语言 / 显式源语言（兼容老 targetLanguage）
    targetLanguages: list[str] | None = Field(default=None, max_length=20)
    sourceLanguage: str | None = Field(default=None, max_length=32)
    projectSetID: str | None = Field(default=None, max_length=80)
    projectSetId: str | None = Field(default=None, max_length=80)  # 兼容别名（ebook-web 也接受）
    intro: str | None = Field(default=None, max_length=1000)


class ProjectEbookImportIn(BaseModel):
    """`POST /projects/{pid}/ebooks/{token}:import` 请求体（task-197 / task-201）。

    * `chapterIndexes`：选中章（必填，同 v2）；
    * `merge`（task-201，可选）：`{matchMode?: "name"|"order", unmatchedPages?: "skip"|"import"}`，
      默认 name/import；仅当项目有 Labelplus 译文占位时生效（无占位 → 完全走 v2、merge 忽略）。
      用 `Any` 接收，便于对「merge 必须是对象」给出统一 422 `EBOOK_MERGE_INVALID` 错误信封。
    * 其它字段（name/targetLanguage/projectSetID/intro…）**忽略**（项目已存在：名称/语言/项目集不改）。
    """

    chapterIndexes: list[int] = Field(default_factory=list)
    merge: Any = None


# ---------------------------------------------------------------------------
# 端点：inspect（team=新建项目导入 / project=导入已有项目；共用解析实现）
# ---------------------------------------------------------------------------
async def _inspect_from_request(
    request: Request,
    db: Database,
    storage: StorageManager,
    *,
    scope: str,
    project_id: str | None = None,
) -> dict[str, Any]:
    """inspect 公共实现：读 multipart `file` → 校验/解析 → 暂存 token（meta 标 scope）。"""
    try:
        form = await request.form()
    except Exception as exc:  # noqa: BLE001 - 畸形 multipart
        raise ApiError(400, "FORM_INVALID", f"multipart 解析失败: {exc}") from exc
    upload = form.get("file")
    if upload is None or not hasattr(upload, "file") or not hasattr(upload, "filename"):
        raise ApiError(422, "EBOOK_FILE_REQUIRED", "缺少电子书文件（multipart 字段 file）")

    token: str | None = None
    staging_dir: Path | None = None
    try:
        filename = sanitize_filename(getattr(upload, "filename", "") or "", fallback="book")
        kind = ebooks.kind_from_filename(filename)
        if scope == "project" and kind not in ("epub", "pdf"):
            # task-263：ZIP / TXT 只走「新建本地项目」空白页；导入到已有项目仍只支持 EPUB / PDF
            raise ebooks.EbookError(
                400,
                "EBOOK_TYPE_UNSUPPORTED",
                "导入到已有项目仅支持 EPUB / PDF；ZIP 压缩包 / TXT 请从「新建本地项目」页面导入",
                filename=filename,
            )
        declared_size = getattr(upload, "size", None)
        if declared_size is not None and int(declared_size) > ebooks.MAX_EBOOK_UPLOAD_BYTES:
            raise ebooks.EbookError(
                413,
                "EBOOK_TOO_LARGE",
                f"电子书文件超过上传上限 {ebooks.MAX_EBOOK_UPLOAD_BYTES // (1024 * 1024)} MB"
                f"（当前 {int(declared_size) / (1024 * 1024):.1f} MB）",
                limit=ebooks.MAX_EBOOK_UPLOAD_BYTES,
                size=int(declared_size),
            )
        token, staging_dir = ebooks.begin_staging(storage.root)
        source_path = staging_dir / f"source.{kind}"
        try:
            upload.file.seek(0)
        except Exception:  # noqa: BLE001 - pragma: no cover
            pass
        with source_path.open("wb") as out:
            shutil.copyfileobj(upload.file, out, length=1024 * 1024)
        source_bytes = source_path.stat().st_size
        if source_bytes <= 0:
            raise ebooks.EbookError(400, "EBOOK_FILE_EMPTY", "电子书文件为空（0 字节）")
        if source_bytes > ebooks.MAX_EBOOK_UPLOAD_BYTES:
            raise ebooks.EbookError(
                413,
                "EBOOK_TOO_LARGE",
                f"电子书文件超过上传上限 {ebooks.MAX_EBOOK_UPLOAD_BYTES // (1024 * 1024)} MB"
                f"（当前 {source_bytes / (1024 * 1024):.1f} MB）",
                limit=ebooks.MAX_EBOOK_UPLOAD_BYTES,
                size=source_bytes,
            )
        meta = await run_in_threadpool(
            ebooks.parse_into_staging,
            storage.root,
            token,
            staging_dir,
            kind=kind,
            filename=filename,
            source_path=source_path,
            source_bytes=source_bytes,
            scope=scope,
            project_id=project_id,
        )
        # 页图已落在 pages/；原始文件不再需要（清理后 token 目录只留 pages + meta）
        try:
            source_path.unlink()
        except OSError:  # pragma: no cover
            pass
    except ebooks.EbookError as exc:
        if token:
            ebooks.cleanup_staged(storage.root, token)
        raise _api_error(exc) from exc
    except ApiError:
        if token:
            ebooks.cleanup_staged(storage.root, token)
        raise
    except Exception as exc:  # noqa: BLE001 - 兜底成可判定错误
        if token:
            ebooks.cleanup_staged(storage.root, token)
        raise ApiError(500, "EBOOK_PARSE_FAILED", f"解析电子书失败: {exc}") from exc

    limits = load_limits(storage.root)
    payload = _inspect_payload(meta, limits, _default_target_languages(db))
    if scope == "project" and project_id:
        # task-201：译文占位/合并所需的项目上下文（仅 project scope）
        payload["projectContext"] = ebooks.build_project_context(
            db, project_id=project_id, meta=meta
        )
    return payload


@router.post("/teams/{team_id}/ebooks/inspect")
async def inspect_ebook(
    team_id: str,
    request: Request,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """上传 EPUB/PDF（multipart 字段 `file`）→ 解析为页图 + 章节，返回 token 与统计。"""
    _require_local_team(team_id)
    return await _inspect_from_request(request, db, storage, scope="team")


@router.post("/projects/{pid}/ebooks/inspect")
async def inspect_project_ebook(
    pid: str,
    request: Request,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """`POST /local/v1/projects/{pid}/ebooks/inspect`：解析电子书 → 准备**导入已有项目**。

    响应与 team inspect 同形（chapters 含 additive `sizeKb`），并多一个 `projectContext`
    （task-201：`{hasImages, translationCount, translationFiles, pageSources, pageSizeKb}`）；
    token meta 标 `scope="project"` + `projectID=pid`。

    * 项目不存在 → 404 `PROJECT_NOT_FOUND`；
    * **gate（task-201）**：项目已有真实图片 → 422 `EBOOK_PROJECT_HAS_IMAGES`
      （允许空项目 / 仅 Labelplus 译文占位项目；DELETE 不受限）。
    """
    require_project(db, pid)
    try:
        ebooks.ensure_project_allows_ebook_import(db, pid)
    except ebooks.EbookError as exc:
        raise _api_error(exc) from exc
    return await _inspect_from_request(request, db, storage, scope="project", project_id=pid)


@router.post("/teams/{team_id}/ebooks/{token}:import")
def import_ebook(
    team_id: str,
    token: str,
    payload: EbookImportIn,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """按 `chapterIndexes` 导入选中章节 → 新项目 + 页文件 + chapters（AUTO seq 1..n）。"""
    _require_local_team(team_id)
    try:
        meta = ebooks.load_staged_meta(storage.root, token)
        ebooks.cleanup_expired(storage.root)
        # task-197：project-scoped token 不能用于「新建项目」导入（反之亦然）
        ebooks.ensure_token_scope(meta, scope="team")

        project_set_id = payload.projectSetID or payload.projectSetId or LOCAL_PROJECT_SET_ID
        # task-295：任意已存在的本地项目集都可导入（默认 + 自建）
        from . import local_project_sets as _lps
        if _lps.get_set_raw(db, project_set_id) is None:
            raise ApiError(
                404,
                "PROJECT_SET_NOT_FOUND",
                f"本地项目集不存在: {team_id}/{project_set_id}",
                project_set_id=project_set_id,
            )

        indexes = ebooks.normalize_chapter_indexes(meta, payload.chapterIndexes)
        name = _project_name(meta, payload.name)
        if not 1 <= len(name) <= PROJECT_NAME_MAX:
            raise ApiError(
                422,
                "EBOOK_NAME_INVALID",
                f"项目名称长度需为 1 到 {PROJECT_NAME_MAX} 个字符",
                field="name",
                max=PROJECT_NAME_MAX,
            )
        intro = str(payload.intro or "").strip()
        if len(intro) > PROJECT_INTRO_MAX:
            raise ApiError(
                422,
                "EBOOK_INTRO_INVALID",
                f"项目简介不能超过 {PROJECT_INTRO_MAX} 个字符",
                field="intro",
                max=PROJECT_INTRO_MAX,
            )
        target_languages = _resolve_target_languages(
            db, payload.targetLanguage, payload.targetLanguages
        )
        source_language = _resolve_source_language(
            db,
            payload.sourceLanguage,
            meta.get("language"),
            target_languages,
            _known_language_codes(db),
        )
        # task-263：未标注语言的 Labelplus 译文（TXT / ZIP 内通用 txt）只能落到一个目标语言
        if meta.get("autoTranslation") and len(target_languages) > 1:
            raise ApiError(
                422,
                "LABELPLUS_MULTI_TARGET",
                "该文件内的 Labelplus 译文没有标注语言（或来自 TXT），只能对应一个目标语言；"
                f"当前选择了 {len(target_languages)} 个（{' / '.join(target_languages)}），"
                "请只保留一个目标语言后再导入。",
                field="targetLanguages",
                target_languages=target_languages,
            )
        return ebooks.import_selection(
            db,
            storage,
            data_dir=storage.root,
            meta=meta,
            chapter_indexes=indexes,
            name=name,
            intro=intro,
            source_language=source_language,
            target_languages=target_languages,
            project_set_id=project_set_id,
        )
    except ebooks.EbookError as exc:
        raise _api_error(exc) from exc


@router.post("/projects/{pid}/ebooks/{token}:import")
def import_project_ebook(
    pid: str,
    token: str,
    payload: ProjectEbookImportIn,
    request: Request,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """`POST /local/v1/projects/{pid}/ebooks/{token}:import`：按 `chapterIndexes` 导入已有项目。

    * **gate（task-201，先于 token 校验）**：项目已有真实图片 → 422 `EBOOK_PROJECT_HAS_IMAGES`；
    * token 必须属于本项目（inspect 时 meta 记 `scope="project"` + `projectID=pid`），否则 422
      `EBOOK_TOKEN_SCOPE_MISMATCH`；
    * **无 Labelplus 占位（空项目）** → task-197 v2：限额含当前项目用量，新页/新章追加；
    * **有占位（先上传译文项目）** → task-201 merge：`merge.matchMode` name/order +
      `merge.unmatchedPages` skip/import；匹配页回填原占位（不新建重复 file，sources/translations
      保留），未匹配且 import 的页续编新 file；章只为有导入页的选中章建、seq 接续；
      限额按合并口径（页数只加新页；大小含回填页）；0 页可导 → 422 `EBOOK_NOTHING_TO_IMPORT`；
    * 新页 `page_rank` 追加尾部；失败只回滚本次（已回填占位还原为占位态）；成功删 token。
    返回 `{projectID, chapters, pages, message}`（不新建项目、不改名称/语言/项目集）。
    """
    require_project(db, pid)
    try:
        # task-201 gate：有实图禁止导入（在 token 校验之前，与 ebook-web 一致）
        ebooks.ensure_project_allows_ebook_import(db, pid)
        meta = ebooks.load_staged_meta(storage.root, token)
        ebooks.cleanup_expired(storage.root)
        ebooks.ensure_token_scope(meta, scope="project", project_id=pid)
        # task-69（用户纠正）：绑定项目 ebook/PDF 追加图片 → **commit 前**按网页版 upload_guard 口径预检。
        # 整批选中页相加；基数含服务端现有 − 已删旧页 + 已有未同步本地图片；merge 回填占位页只加体积不加页数。
        indexes = ebooks.normalize_chapter_indexes(meta, payload.chapterIndexes)
        pages_meta = meta.get("pages") or []
        is_merge = bool(ebooks.project_translation_files(db, pid))
        if is_merge:
            merge_options = ebooks.normalize_merge_options(payload.merge)
            translation_files = [str(r["name"]) for r in ebooks.project_image_rows(db, pid)]
            merge_plan = ebooks.plan_merge_selection(
                meta,
                indexes,
                translation_files,
                match_mode=merge_options["matchMode"],
                unmatched_pages=merge_options["unmatchedPages"],
            )
            imported_pages = [int(i) for i in merge_plan["importedPages"]]
            create_indexes = {int(i) for i in merge_plan["toCreate"]}
            incoming = [
                (
                    str(pages_meta[i].get("name") or f"page-{i}"),
                    int(pages_meta[i].get("size") or 0),
                )
                for i in imported_pages
                if i in create_indexes
            ]
            extra_kb = sum(
                (int(pages_meta[i].get("size") or 0) + 1023) // 1024
                for i in imported_pages
                if i not in create_indexes
            )
        else:
            page_indexes = ebooks.selection_page_indexes(meta, indexes)
            incoming = [
                (
                    str(pages_meta[i].get("name") or f"page-{i}"),
                    int(pages_meta[i].get("size") or 0),
                )
                for i in page_indexes
            ]
            extra_kb = 0
        if incoming or extra_kb:
            from ..upload.import_guard import enforce_bound_import  # noqa: PLC0415

            enforce_bound_import(request.app, pid, incoming=incoming, extra_kb=extra_kb)
        if is_merge:
            result = ebooks.import_selection_into_project_merge(
                db,
                storage,
                data_dir=storage.root,
                meta=meta,
                project_id=pid,
                chapter_indexes=payload.chapterIndexes,
                merge=payload.merge,
            )
        else:
            result = ebooks.import_selection_into_project(
                db,
                storage,
                data_dir=storage.root,
                meta=meta,
                project_id=pid,
                chapter_indexes=payload.chapterIndexes,
            )
        # task-69：绑定项目经 ebook 追加图片后同样入队文件级增量同步
        if isinstance(result, dict) and int(result.get("pages") or 0) > 0:
            try:
                from . import manual_sync_hooks  # noqa: PLC0415

                manual_sync_hooks.files_touched(pid, request=request)
            except Exception:  # noqa: BLE001
                pass
        return result
    except ebooks.EbookError as exc:
        raise _api_error(exc) from exc


@router.delete("/teams/{team_id}/ebooks/{token}")
def delete_ebook(
    team_id: str,
    token: str,
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """清理临时 token（幂等：不存在 / 已导入 / 已过期也返回 200）。

    task-197：project-scoped token 不能从 team 入口清理（→ 422；token 保留，请用对应项目入口）。
    """
    _require_local_team(team_id)
    _check_token_scope_for_delete(storage, token, scope="team")
    removed = ebooks.cleanup_staged(storage.root, token)
    return {"message": "已清理", "removed": bool(removed)}


@router.delete("/projects/{pid}/ebooks/{token}")
def delete_project_ebook(
    pid: str,
    token: str,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """清理本项目 project-scoped token（幂等；跨项目 / team token 不在此入口删 → 422）。"""
    require_project(db, pid)
    _check_token_scope_for_delete(storage, token, scope="project", project_id=pid)
    removed = ebooks.cleanup_staged(storage.root, token)
    return {"message": "已清理", "removed": bool(removed)}
