"""与线上 `/v1` **同构**的本地端点（CLIENT_MODE 下 frontend-v2 主界面直接消费）。

## 为什么补同构端点，而不是在前端做适配层

工作页（`ImageViewer` / 4 个模式 / 一步撤回 / redux-saga）说的是服务端契约：
`GET /v1/files/{fid}/sources?target_id=…` 返回 `my_translation` / `translations[]` /
`proofread_content` / `selected` / `user` / `target`…；`PUT /v1/sources/{id}` 要
`vertices` + `x/y` 原子写；`POST /v1/files/{fid}/translations:approve` 直接通过…
把这些语义在 React 里重写一遍 = 两份真相，页面一改就漂移，而且**离线时测不到线上契约**
（正好违背 L22.3 的目的）。所以：**后端补同构端点**，前端只把 axios 的 baseURL 在
客户端模式下从 `/api` 换成 `/local`（见 `apis/index.ts`），组件几乎不改。

## 路由前缀

本 router 在 `app.py` 里以 `API_PREFIX = "/local/v1"` 挂载，因此这里的
`/v1/projects/{pid}` 实际路径是 **`/local/v1/projects/{pid}`** —— 与线上
`/api/v1/projects/{pid}` 路径**逐段同构**（只差 `/local` 与 `/api`）。

## 边界

* 数据只落本地 SQLite（`source` / `translation` / `project` / `file`）；**不联网**。
* 本地 ID 原样透出（`p_/f_/s_/t_<ULID>`），绝不生成 ObjectId。
* 线上才有的概念（章节、字体库、成员/权限、Labelplus 导入）：
  - 章节 → **真实读取本地 `chapter` 表**（task-190；电子书导入会建章；无章节项目仍返回空列表）；
  - 字体库 → 返回**空列表**（UI 如实显示"暂无"，不伪造）；
  - 导出已由 `exports.py` 本地实现（task-85）；目标语言增删见本文件「目标」一节（task-92）；
  - 其余未实现路径 → 404（`ApiError` 信封），不会静默假装成功。
"""

from __future__ import annotations

import json
import shutil
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import AliasChoices, BaseModel, Field, field_validator

from ..db import Database, now_ms
from ..errors import ApiError
from ..exporting import OUTPUT_TYPE_ALL, OUTPUT_TYPE_ONLY_TEXT
from ..fanjian import (
    FanjianUnavailableError,
    classify_language,
    convert_text,
    counterpart_target_language,
    direction_for_language,
)
from ..ids import PREFIX_PROJECT, PREFIX_SOURCE, PREFIX_TRANSLATION, new_id
from ..importing import STATUS_ADDED, import_image, normalize_upload_order
from ..labelplus import insert_labelplus_placeholders, prepare_labelplus_for_create
from ..limits import load_limits
from ..models import (
    BoxGeometryError,
    FILE_TYPE_IMAGE,
    canonical_rect_vertices,
    vertices_to_json,
)
from ..storage import StorageManager
from ..upload import project_map as _pm  # task-300：uploaded_local 列/映射
from . import client_translation_defaults as client_defaults
from . import v1views as views
from .deps import (
    get_db,
    get_storage,
    parse_local_id,
    require_file,
    require_project,
    require_source,
    require_translation,
)

router = APIRouter(tags=["v1-compat"])

# task-291：人工编辑端点 → 手动同步 outbox 助手（延迟/安全：钩子失败绝不影响本地响应）
def _manual_hook(name: str, *args: Any, **kwargs: Any) -> Any:
    try:
        from . import manual_sync_hooks  # noqa: PLC0415

        return getattr(manual_sync_hooks, name)(*args, **kwargs)
    except Exception:  # noqa: BLE001
        return None


def _manual_request_ok(request: Any) -> bool:
    try:
        from . import manual_sync_hooks  # noqa: PLC0415

        return bool(manual_sync_hooks.is_manual_request(request, http=True))
    except Exception:  # noqa: BLE001
        return False


def _local_upload_policy(storage: StorageManager) -> dict[str, Any]:
    """本地单项目限额 → `upload-policy` 的形状（与线上 `ProjectUploadPolicyAPI` 同构）。

    * 2026-12-22（task-92）：默认 **1000 页 / 2048 MB**，来自 `config.toml` 的 `[limits]`
      （`GET/PUT /local/v1/limits`；在客户端「本地工具」页可调），每次请求现读 → 改完立即反映。
    * **本地限额是真拦截**：`import_image` 用同一份限额（`limits.load_limits`）判页数 / 体积，
      超限拒绝（`LOCAL_LIMIT_PAGES` / `LOCAL_LIMIT_SIZE`，带当前/上限/超出数字）。
    * `upload_original=True`：本地存的就是原图字节；但**没有**线上「原图授权跳过体积」的豁免 ——
      前端 `FileList` 对 `source=LOCAL` 同时做页数 / 体积预检与用量着色。
    * 本地不设「平均单文件大小」上限：`max_avg_file_size_kb` 直接等于总体积上限（永不单独触发）。
    """
    limits = load_limits(storage.root)
    return {
        "upload_original": True,
        "can_upload_original": True,
        "max_pages_per_project": limits.max_pages_per_project,
        "max_project_size_kb": limits.max_project_size_kb,
        "max_avg_file_size_kb": limits.max_project_size_kb,
        "source": "LOCAL",
    }


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------
class ProjectCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    intro: str = Field(default="", max_length=1000)
    source_language: str = Field(default="ja", min_length=2, max_length=32)
    target_languages: list[str] | None = None
    # task-295：归属本地项目集（默认集 / 自建集 id）；不传 → 默认集
    project_set: str | None = Field(default=None, description="本地项目集 id（缺省 local-project-set）")
    # task-203：Labelplus 译文-first（「先上传译文创建项目，再导入 EPUB/PDF 合并」）。
    # 文案来自网页版 ProjectCreateForm；axios 的 toUnderScoreCase → `labelplus_txt`，
    # 这里也兼容直传 camelCase `labelplusTXT`（前端若没走 snake_case 转换）。
    labelplus_txt: str | None = Field(
        default=None,
        validation_alias=AliasChoices("labelplus_txt", "labelplusTXT"),
        description="Labelplus 译文 TXT 全文；非空时创建占位 file + source + translation",
    )

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("项目名不能为空")
        return value


class ProjectEditIn(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    intro: str | None = Field(default=None, max_length=1000)
    # 2026-12-22（task-92）：源语言可改（目标语言增删走 POST /projects/{pid}/targets 与
    # DELETE /targets/{tid}，与线上同构；见对应路由）。不能与当前目标语言重复。
    source_language: str | None = Field(default=None, min_length=2, max_length=32)
    # task-295：把本地项目移到另一个本地项目集（空 → 默认集）
    project_set: str | None = Field(default=None, description="归属本地项目集 id")


class TargetCreateIn(BaseModel):
    """`POST /projects/{pid}/targets`：`{language: "<code>"}`（同线上 `CreateProjectTargetSchema`）。

    task-254：可选 ``auto_convert: true`` —— 新语言是中文简/繁时，找**已有的另一中文目标语言**
    （简↔繁）当源，把它的译文（content / 校对内容）用 OpenCC 转换后带入新语言（原文不动）。
    """

    language: str = Field(min_length=2, max_length=32)
    auto_convert: bool = False


class FanjianIn(BaseModel):
    """`POST /projects/{pid}/fanjian`：按目标语言方向做简/繁化。

    目标可以给 ``target_id``（前端路由里的本地目标 id `t_…`）或 ``target_language``（语言 code）；
    ``file_id`` 省略 = 整个项目；``scope``：content（只译文）/ proofread（只校对内容）/ all（默认，两者）。
    """

    target_id: str | None = Field(default=None, max_length=64)
    target_language: str | None = Field(default=None, max_length=32)
    file_id: str | None = Field(default=None, max_length=64)
    scope: Literal["content", "proofread", "all"] = "all"


class SourceCreateIn(BaseModel):
    content: str = Field(default="", max_length=10000)
    x: float = Field(default=0.0, ge=0.0, le=1.0)
    y: float = Field(default=0.0, ge=0.0, le=1.0)
    position_type: int = Field(default=1, ge=1, le=2)
    vertices: list[float] | None = None
    text_direction: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "text_direction", "textDirection", "manual_orientation", "manualOrientation"
        ),
    )


class SourceEditIn(BaseModel):
    content: str | None = Field(default=None, max_length=10000)
    x: float | None = Field(default=None, ge=0.0, le=1.0)
    y: float | None = Field(default=None, ge=0.0, le=1.0)
    position_type: int | None = Field(default=None, ge=1, le=2)
    vertices: list[float] | None = None
    # task-305：手动横竖排（嵌字模式「切换为横排/竖排」持久化）；NULL / "auto" / "" = 清回自动跟随框 bbox。
    # 接受 text_direction / textDirection / manual_orientation / manualOrientation 别名（前端 toUnderScoreCase
    # 后是 text_direction；旧假想字段 manual_orientation 也兼容）。
    text_direction: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "text_direction", "textDirection", "manual_orientation", "manualOrientation"
        ),
    )


class BatchSelectIn(BaseModel):
    source_id: str
    translation_id: str


class TranslationCreateIn(BaseModel):
    content: str = Field(default="", max_length=20000)
    target_id: str = Field(min_length=1, max_length=32)


class TranslationEditIn(BaseModel):
    content: str | None = Field(default=None, max_length=20000)
    proofread_content: str | None = Field(default=None, max_length=20000)
    selected: bool | None = None


class ApproveIn(BaseModel):
    target_id: str = Field(min_length=1, max_length=32)
    source_ids: list[str] | None = None


class RankIn(BaseModel):
    next_source_id: str


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _touch_conn(conn, fid: str) -> None:
    """写操作后更新 file/project 的 updated_at（项目列表按它排序）并置 dirty。"""
    ts = now_ms()
    row = conn.execute("SELECT pid FROM file WHERE fid = ?", (fid,)).fetchone()
    conn.execute("UPDATE file SET updated_at = ?, dirty = 1 WHERE fid = ?", (ts, fid))
    if row is not None:
        conn.execute("UPDATE project SET updated_at = ?, dirty = 1 WHERE pid = ?", (ts, row["pid"]))


def _page_slice(rows: list, response: Response, page: int, limit: int) -> list:
    response.headers["X-Pagination-Count"] = str(len(rows))
    offset = (page - 1) * limit
    return rows[offset : offset + limit]


def _project_langs(db: Database, pid: str) -> list[str]:
    row = db.query_one("SELECT target_languages_json FROM project WHERE pid = ?", (pid,))
    if row is None:  # pragma: no cover - require_project 之后必然存在
        return []
    return views.project_target_languages(row)


def _extra_language_codes(db: Database) -> set[str]:
    """本地库里实际出现过的语言 code（已有的源语言 / 目标语言；语言目录要兼容它们）。"""
    extra: set[str] = set()
    for row in db.query_all("SELECT source_language, target_languages_json FROM project"):
        if row["source_language"]:
            extra.add(str(row["source_language"]))
        extra.update(views.project_target_languages(row))
    return extra


def _known_language_codes(db: Database) -> list[str]:
    """可选语言 code（canonical 语言目录 + 本地库里出现过的额外 code，顺序稳定）。"""
    return [item["code"] for item in views.language_catalog(sorted(_extra_language_codes(db)))]


def _require_known_language(db: Database, code: str, *, field: str = "language") -> str:
    """语言 code 必须在 `/languages` 目录里（未知 code → 422 `LANGUAGE_INVALID`）。"""
    known = _known_language_codes(db)
    if code not in known:
        raise ApiError(
            422,
            "LANGUAGE_INVALID",
            f"不支持的语言 {code!r}（可选：{' / '.join(known)}）",
            field=field,
            allowed=known,
        )
    return code


def _delete_outputs(
    db: Database,
    storage: StorageManager,
    *,
    pid: str,
    output_type: int,
    target_language: str | None = None,
) -> int:
    """删除某类已生成导出（记录 + `exports/<oid>/` 目录）；返回删除条数。

    用于目标语言变化时的「过期导出」清理（`Target.clear()` 的本地等价 + 合并包失效）：
    * 加目标语言：合并包（ALL）里没有新语言 → 清掉 ALL（下次导出重新生成）；
    * 删目标语言：清该语言的 ONLY_TEXT + 合并包 ALL；`ONLY_SOURCE` 与其它语言 txt 不受影响。
    """
    if target_language is None:
        rows = db.query_all(
            "SELECT oid FROM output WHERE pid = ? AND type = ?", (pid, output_type)
        )
    else:
        rows = db.query_all(
            "SELECT oid FROM output WHERE pid = ? AND type = ? AND target_language = ?",
            (pid, output_type, target_language),
        )
    oids = [str(r["oid"]) for r in rows]
    if not oids:
        return 0
    with db.transaction() as conn:
        for oid in oids:
            conn.execute("DELETE FROM output WHERE oid = ?", (oid,))
    for oid in oids:
        shutil.rmtree(storage.root / "exports" / oid, ignore_errors=True)
    return len(oids)


def _resolve_target(db: Database, pid: str, target_id: str | None, *, required: bool) -> str | None:
    """把「本地目标 id（`t_…`）或语言 code」解析成**语言 code**。

    * 前端拿项目 targets 里的 `id`（`t_<ULID 风格>`，无连字符）来调接口 → 正常路径；
    * 语言 code（如 `zh-CN`）也接受（旧链接 / 手写调用 / 测试，向后兼容）；
    * `required=False` 且未给 → 第一个目标语言（没有则 None）。
    """
    langs = _project_langs(db, pid)
    if not target_id:
        if required:
            raise ApiError(422, "TARGET_REQUIRED", "缺少 target_id（目标语言）")
        return langs[0] if langs else None
    for lang in langs:
        if target_id == lang or target_id == views.local_target_id(pid, lang):
            return lang
    # task-256：也接受中文变体别名（项目目标 zh-CN，传 zh-Hans 也算命中）
    wanted = views.canonical_language_code(target_id)
    for lang in langs:
        if views.canonical_language_code(lang) == wanted:
            return lang
    allowed = [views.local_target_id(pid, lang) for lang in langs]
    raise ApiError(
        422,
        "TARGET_LANGUAGE_NOT_CONFIGURED",
        f"项目未配置目标语言 {target_id!r}（已配置 {allowed}）",
        target_id=target_id,
        allowed=allowed,
    )


def _validated_vertices(vertices: list[float] | None) -> list[float] | None:
    """`None` = 不动；`[]` = 清空框；8 浮点 = 归一化矩形（校验见框模型契约）。"""
    if vertices is None:
        return None
    if len(vertices) == 0:
        return []
    try:
        return canonical_rect_vertices(vertices)
    except BoxGeometryError as exc:
        raise ApiError(422, "BOX_VERTICES_INVALID", str(exc), field="vertices") from exc


def _normalize_text_direction(raw: Any) -> str | None:
    """task-305：手动横竖排归一。None / '' / 'auto' → None（清回自动跟随框 bbox）。

    'horizontal' / 'vertical'（忽略大小写与首尾空白）→ 原值小写；其它 → 422 可读错误。
    """
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if text in ("", "auto", "null", "none", "default", "keep"):
        return None
    if text in ("horizontal", "vertical"):
        return text
    raise ApiError(
        422,
        "TEXT_DIRECTION_INVALID",
        "text_direction 只能是 horizontal / vertical / null（自动）",
        field="text_direction",
    )


def _source_base(db: Database, slid: str) -> dict[str, Any]:
    row = db.query_one("SELECT * FROM source WHERE slid = ?", (slid,))
    assert row is not None  # 调用前已 require_source / 刚插入
    return views.source_base_api(row)


# ---------------------------------------------------------------------------
# 语言 / 项目
# ---------------------------------------------------------------------------
@router.get("/languages")
def list_languages(db: Database = Depends(get_db)) -> list[dict[str, Any]]:
    """`GET /v1/languages`：本地可用语言（canonical + 库里实际出现过的 code）。"""
    return views.language_catalog(sorted(_extra_language_codes(db)))


def _local_projects_only(db: Database) -> list[Any]:
    """task-293/294/295：本地工作区「本地项目」列表只列正式本地项目（排除在线项目的只读镜像 mode='mirrored'）。

    转换出的正式本地项目 mode='local_only' 不在 online_project_map，应出现在本地项目列表。
    旧库没有 online_project_map 表时也仍按 mode 排除镜像。
    """
    # task-300：本地创建并上传成功的项目（uploaded_local=1 的 mirrored）仍归「本地项目」（同一份本地文件夹，
    # 同时通过 online_project_map 出现在在线项目里）；只有「在线项目的只读镜像」（uploaded_local=0）才排除。
    _pm.ensure_uploaded_local_column(db)
    try:
        return db.query_all(
            "SELECT p.* FROM project p WHERE COALESCE(p.mode, 'local_only') != 'mirrored' "
            "OR (p.mode = 'mirrored' AND COALESCE(p.uploaded_local, 0) = 1) "
            "ORDER BY p.updated_at DESC, p.created_at DESC"
        )
    except Exception:  # noqa: BLE001 - 极旧库没有 mode/uploaded_local 列
        try:
            return db.query_all(
                "SELECT p.* FROM project p WHERE COALESCE(p.mode, 'local_only') != 'mirrored' "
                "ORDER BY p.updated_at DESC, p.created_at DESC"
            )
        except Exception:  # noqa: BLE001
            return db.query_all("SELECT * FROM project ORDER BY updated_at DESC, created_at DESC")


@router.get("/user/projects")
def list_user_projects(
    response: Response,
    db: Database = Depends(get_db),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=500),
    word: str | None = None,
    status: int | None = None,
    # task-295：可选按本地项目集过滤（传项目集 id；不传 = 全部本地项目，保持旧调用兼容）
    project_set_id: str | None = None,
    project_set: str | None = None,
) -> list[dict[str, Any]]:
    """「我参与的项目」在客户端 = **本地项目**（离线工作区是本地一等公民）。"""
    if status == 1:  # 已完结：本地没有完结流程 → 如实返回空
        response.headers["X-Pagination-Count"] = "0"
        return []
    # task-293：在线项目的本地镜像项目（online_project_map.local_pid）不出现在「本地项目」列表
    rows = _local_projects_only(db)
    filter_set = (project_set_id or project_set or "").strip()
    if filter_set:
        rows = [r for r in rows if _lps().effective_set_id_for_project(r, db) == filter_set]
    if word:
        needle = word.strip().lower()
        rows = [r for r in rows if needle in (r["name"] or "").lower()]
    page_rows = _page_slice(rows, response, page, limit)
    return [views.project_api(db, r) for r in page_rows]


def _create_local_project(payload: ProjectCreateIn, db: Database, project_set_sid: str | None = None) -> dict[str, Any]:
    """建本地项目（+ 可选 Labelplus 占位）的唯一实现：`/user/projects` 与
    `/teams/{team_id}/projects` 共用，保证两条入口行为完全一致。

    `labelplus_txt` 非空 → **译文-first**（task-203）：同一事务里写占位 file（type=2、
    sha256 NULL、file_size_kb 0，page_rank 按 TXT 文件顺序）+ source + translation，
    之后 EPUB/PDF 导入可把图片合并进这些占位（译文、fid 保留）。为空 / 缺省 → 与
    原行为完全一致（只建 project）。非法 TXT / 多目标语言 → 422 且事务回滚、无残留。
    """
    source_language = views.canonical_language_code(payload.source_language)
    ts = now_ms()
    pid = new_id(PREFIX_PROJECT)
    # task-295：归属本地项目集（校验存在；缺省默认集）
    set_id = (project_set_sid or payload.project_set or "").strip() or views.LOCAL_PROJECT_SET_ID
    _require_set(db, views.LOCAL_TEAM_ID, set_id)
    # task-256：别名归一（zh-Hans→zh-CN 等）并去重；旧数据不迁移，仅新建时规范化
    targets = sorted(
        {
            views.canonical_language_code(lang.strip())
            for lang in (payload.target_languages or [])
            if lang.strip()
        }
    )
    if not targets:
        targets = ["zh-CN"]
    labelplus_files = prepare_labelplus_for_create(payload.labelplus_txt, targets)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, project_set_sid, "
            "created_at, updated_at, dirty) VALUES (?, NULL, ?, ?, ?, ?, 'local_only', ?, ?, ?, 1)",
            (pid, payload.name, payload.intro, source_language, json.dumps(targets, ensure_ascii=False), set_id, ts, ts),
        )
        if labelplus_files is not None:
            insert_labelplus_placeholders(
                conn,
                pid=pid,
                files=labelplus_files,
                target_language=targets[0],
                ts=ts,
            )
    return views.project_api(db, require_project(db, pid))


@router.post("/user/projects", status_code=201)
def create_user_project(payload: ProjectCreateIn, db: Database = Depends(get_db)) -> dict[str, Any]:
    """新建本地项目（main UI 的「新建本地项目」；不需要账号、不连服务器）。

    `labelplus_txt` 非空时创建 Labelplus 译文-first 占位（见 `_create_local_project`）。
    """
    return _create_local_project(payload, db)


@router.post("/teams/{team_id}/projects")
def create_team_project(
    team_id: str, payload: ProjectCreateIn, db: Database = Depends(get_db)
) -> dict[str, Any]:
    """`POST /v1/teams/<tid>/projects` 的本地同构入口（网页版 `ProjectCreateForm` 共用）。

    本地只有一个团队 `local-team`（其它 → 404）。线上请求体里的 `project_set` /
    `allow_apply_type` / `application_check_type` / `default_role` 等字段本地忽略
    （本地项目固定归属 `local-project-set`、无成员 / 申请）。`labelplus_txt` 与
    `/user/projects` 同义；返回线上同形 `{message, project}` —— 前端把 baseURL 切到
    `/local` 后 `api.project.createProject` 也可直接用。
    """
    _require_local_team(team_id)
    project = _create_local_project(payload, db)
    return {"message": "创建成功", "project": project}


@router.get("/projects/{pid}")
def get_project(pid: str, db: Database = Depends(get_db)) -> dict[str, Any]:
    """`GET /v1/projects/{pid}`：本地项目详情（角色 = 本地所有者 → 4 个模式都有权限）。"""
    return views.project_api(db, require_project(db, pid))


@router.put("/projects/{pid}")
def update_project(pid: str, payload: ProjectEditIn, db: Database = Depends(get_db), request: Request = None) -> dict[str, Any]:  # type: ignore[assignment]
    """本地项目改名 / 改简介 / **改源语言**（task-92；目标语言增删走 `/targets` 端点）。

    源语言校验：必须是 `/languages` 目录里的 code，且不能与当前目标语言相同
    （422 `SOURCE_LANGUAGE_IN_TARGETS`；要互换请先调目标语言）。
    """
    require_project(db, pid)
    fields: dict[str, Any] = {}
    if payload.project_set is not None:
        set_id = (payload.project_set or "").strip() or views.LOCAL_PROJECT_SET_ID
        _require_set(db, views.LOCAL_TEAM_ID, set_id)
        fields["project_set_sid"] = set_id
    if payload.name is not None:
        name = payload.name.strip()
        if not name:
            raise ApiError(422, "NAME_EMPTY", "项目名不能为空")
        fields["name"] = name
    if payload.intro is not None:
        fields["intro"] = payload.intro
    if payload.source_language is not None:
        # task-256：别名归一（zh-Hans→zh-CN 等）；与项目目标语言比较时也按 canonical
        source_language = views.canonical_language_code(payload.source_language.strip())
        _require_known_language(db, source_language, field="source_language")
        targets = _project_langs(db, pid)
        if any(views.canonical_language_code(item) == source_language for item in targets):
            raise ApiError(
                422,
                "SOURCE_LANGUAGE_IN_TARGETS",
                f"源语言不能与目标语言相同（{source_language}）；请先把 {source_language} 从目标语言里移除，"
                "或换一个源语言",
                source_language=source_language,
                target_languages=targets,
            )
        fields["source_language"] = source_language
    if not fields:
        raise ApiError(422, "NO_VALID_FIELDS", "没有可修改的字段")
    ts = now_ms()
    sets = ", ".join(f"{key} = ?" for key in fields)
    with db.transaction() as conn:
        conn.execute(
            f"UPDATE project SET {sets}, updated_at = ?, dirty = 1 WHERE pid = ?",  # noqa: S608 - 内部白名单列
            (*fields.values(), ts, pid),
        )
    _manual_hook("project_touched", db, pid, list(fields), request=request)
    return views.project_api(db, require_project(db, pid))


# ---------------------------------------------------------------------------
# 目标语言增删（task-92：客户端「修改语言」；与线上 `POST /projects/{pid}/targets` /
# `DELETE /targets/{tid}` 同构，前端直接复用 `api.target.createTarget/deleteTarget`）
# ---------------------------------------------------------------------------
def _auto_convert_for_new_target(
    db: Database, pid: str, *, source_lang: str | None, target_lang: str
) -> dict[str, Any]:
    """task-254：新增中文简/繁目标语言时，把已有另一中文目标语言的译文转换后带入。

    * 来源 = 已有的相反中文变体目标语言（简↔繁；由 ``counterpart_target_language`` 选）；
    * 逐条转换 source 语言的 ``content`` 与校对内容 ``proofread_content``（非空才转）；
    * 新语言译文行：``target_language=新 code``、``selected=0``（不抢选定）、``proofread_content``
      有就一起转换带入；**原文（source）完全不动**（共享原文）。
    * 无来源语言 / 来源语言没有译文 → 正常返回 converted=0 + reason（由接口照常添加语言）。
    """
    direction = direction_for_language(target_lang)
    result: dict[str, Any] = {
        "requested": True,
        "converted": 0,
        "from": source_lang,
        "to": target_lang,
        "direction": direction.to_dict() if direction is not None else None,
    }
    if direction is None:
        result.update(
            reason="unsupported_language",
            message="仅中文简体/繁体目标语言支持自动繁简带入（未转换）",
        )
        return result
    if not source_lang:
        result.update(
            reason="no_counterpart",
            message="项目里没有可用的另一中文简/繁目标语言，未带入译文",
        )
        return result
    rows = db.query_all(
        "SELECT t.slid, t.content, t.proofread_content, f.fid FROM translation t "
        "JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid "
        "WHERE f.pid = ? AND t.target_language = ? ORDER BY f.fid, s.rank",
        (pid, source_lang),
    )
    ts = now_ms()
    inserted = 0
    touched_fids: set[str] = set()
    with db.transaction() as conn:
        for row in rows:
            content = row["content"] or ""
            proofread = row["proofread_content"] or ""
            if content == "" and proofread == "":
                continue
            new_content = convert_text(content, direction.config) if content else ""
            new_proofread = convert_text(proofread, direction.config) if proofread else ""
            conn.execute(
                "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, "
                "selected, updated_at, dirty) VALUES (?, NULL, ?, ?, ?, ?, 0, ?, 1)",
                (
                    new_id(PREFIX_TRANSLATION),
                    row["slid"],
                    target_lang,
                    new_content,
                    new_proofread,
                    ts,
                ),
            )
            inserted += 1
            touched_fids.add(str(row["fid"]))
        for fid in touched_fids:
            _touch_conn(conn, fid)
    result["converted"] = inserted
    if inserted == 0:
        result.update(reason="no_translations", message="来源语言没有可带入的译文（未转换）")
    return result


@router.post("/projects/{pid}/targets")
def create_target(
    pid: str,
    payload: TargetCreateIn,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
    request: Request = None,  # type: ignore[assignment]
) -> dict[str, Any]:
    """`POST /v1/projects/{pid}/targets`：新增目标语言 `{language: code}`。

    校验：code 在 `/languages` 目录内；不能等于源语言（422 `TARGET_LANGUAGE_SAME_AS_SOURCE`）；
    不能重复（409 `TARGET_LANGUAGE_ALREADY_EXISTS`）。
    返回 `{message, target}`（形状同 `GET /targets` 的 `Target.to_api()`）。
    合并包（ALL）已嵌全部语言 → 新增语言后清掉旧的 ALL 导出（下次导出重新生成）；
    已有语言的 ONLY_TEXT / ONLY_SOURCE 不受影响。

    task-254：body 可带 `auto_convert: true` —— 新语言为中文简/繁时，自动把已有的
    相反变体目标语言的译文（content + 校对内容）转换后带入（`selected=0`、原文不动）。
    无来源语言 / 来源无译文时**照常创建**并在返回的 `auto_convert` 里说明原因。
    """
    project = require_project(db, pid)
    # task-256：中文变体别名归一（zh-Hans→zh-CN、zh-Hant→zh-TW、zh-Hant-HK→zh-HK …）
    # → 不再新增重复的简体目标；库里旧 code 数据不动
    code = views.canonical_language_code(payload.language.strip())
    _require_known_language(db, code, field="language")
    source_language = str(project["source_language"] or "")
    if code == views.canonical_language_code(source_language):
        raise ApiError(
            422,
            "TARGET_LANGUAGE_SAME_AS_SOURCE",
            f"目标语言不能与源语言相同（{code}）；如要互换请先修改源语言或换一个目标语言",
            language=code,
        )
    langs = _project_langs(db, pid)
    existing_same = next(
        (item for item in langs if views.canonical_language_code(item) == code), None
    )
    if existing_same is not None:
        detail = f"目标语言已存在：{existing_same}"
        if existing_same != code:
            detail += f"（{existing_same} 与 {code} 视为同一种中文变体，不重复添加）"
        raise ApiError(
            409,
            "TARGET_LANGUAGE_ALREADY_EXISTS",
            detail,
            language=code,
            existing_language=existing_same,
        )
    auto_source = counterpart_target_language(code, langs) if payload.auto_convert else None
    new_langs = [*langs, code]
    ts = now_ms()
    with db.transaction() as conn:
        conn.execute(
            "UPDATE project SET target_languages_json = ?, updated_at = ?, dirty = 1 WHERE pid = ?",
            (json.dumps(new_langs, ensure_ascii=False), ts, pid),
        )
    auto_result: dict[str, Any] | None = None
    if payload.auto_convert:
        try:
            auto_result = _auto_convert_for_new_target(
                db, pid, source_lang=auto_source, target_lang=code
            )
        except FanjianUnavailableError as exc:
            # 语言照常添加成功；转换组件不可用时只提示（不把整个请求变成 500）
            auto_result = {
                "requested": True,
                "converted": 0,
                "from": auto_source,
                "to": code,
                "direction": None,
                "reason": "unavailable",
                "message": str(exc),
            }
    _delete_outputs(db, storage, pid=pid, output_type=OUTPUT_TYPE_ALL)
    result: dict[str, Any] = {
        "message": "添加目标语言成功",
        "target": views.target_api(db, pid, code),
    }
    if auto_result is not None:
        result["auto_convert"] = auto_result
    _manual_hook("target_touched", db, pid, code, request=request)
    return result


@router.post("/projects/{pid}/fanjian")
def fanjian_project(
    pid: str,
    payload: FanjianIn,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """`POST /v1/projects/{pid}/fanjian`：按**当前目标语言**方向，对当前文件（或整个项目）
    的译文 `content` 与校对内容 `proofread_content`（非空时）做简/繁化。

    * 方向：目标繁体 → ``s2twp``（简→繁，台湾用词；香港目标用 ``s2hk``）；
      目标简体 → ``tw2sp``（繁→简）；非中文简/繁目标 → 422 ``FANJIAN_UNSUPPORTED_LANGUAGE``；
    * 只改 translation 文本字段：``selected`` / 选定者 / 译者归属 / 原文（source）都不动；
    * 返回 ``{converted, converted_content, converted_proofread, changed, direction, …}``
      （``converted`` = 有可转换内容的译文行数 → 前端 toast「已转换 N 条」）。
    """
    require_project(db, pid)
    langs = _project_langs(db, pid)
    lang: str
    if payload.target_language:
        # task-256：按 canonical 匹配（传 zh-Hans 也能命中项目里的 zh-CN 或旧 zh-Hans 目标）
        code = views.canonical_language_code(payload.target_language.strip())
        matched_lang = next(
            (item for item in langs if views.canonical_language_code(item) == code),
            None,
        )
        if matched_lang is None:
            raise ApiError(
                422,
                "TARGET_LANGUAGE_NOT_CONFIGURED",
                f"项目未配置目标语言 {code!r}",
                target_language=code,
                allowed=langs,
            )
        lang = matched_lang
    elif payload.target_id:
        tid = payload.target_id.strip()
        if tid in langs:
            lang = tid
        else:
            matched = next(
                (item for item in langs if views.local_target_id(pid, item) == tid), None
            )
            if matched is None:
                raise ApiError(404, "TARGET_NOT_FOUND", f"本地目标不存在: {tid}", target_id=tid)
            lang = matched
    else:
        raise ApiError(422, "TARGET_REQUIRED", "缺少 target_id 或 target_language")

    direction = direction_for_language(lang)
    if direction is None:
        raise ApiError(
            422,
            "FANJIAN_UNSUPPORTED_LANGUAGE",
            f"目标语言 {lang} 不是中文简体/繁体，无法简/繁化",
            target_language=lang,
        )

    file_id = (payload.file_id or "").strip() or None
    if file_id is not None:
        frow = db.query_one("SELECT fid, pid FROM file WHERE fid = ?", (file_id,))
        if frow is None or str(frow["pid"]) != pid:
            raise ApiError(404, "FILE_NOT_FOUND", f"本地文件不存在: {file_id}", file_id=file_id)

    where = ["f.pid = ?", "t.target_language = ?"]
    params: list[Any] = [pid, lang]
    if file_id is not None:
        where.append("f.fid = ?")
        params.append(file_id)
    rows = db.query_all(
        "SELECT t.tlid, t.content, t.proofread_content, f.fid FROM translation t "
        "JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid "
        "WHERE " + " AND ".join(where) + " ORDER BY f.fid, s.rank",
        tuple(params),
    )

    do_content = payload.scope in ("content", "all")
    do_proofread = payload.scope in ("proofread", "all")
    converted = converted_content = converted_proofread = changed = 0
    updates: list[tuple[str, str, int, str]] = []
    touched_fids: set[str] = set()
    ts = now_ms()
    try:
        for row in rows:
            content = row["content"] or ""
            proofread = row["proofread_content"] or ""
            has_content = do_content and content != ""
            has_proofread = do_proofread and proofread != ""
            if not has_content and not has_proofread:
                continue
            new_content = (
                convert_text(content, direction.config) if has_content else content
            )
            new_proofread = (
                convert_text(proofread, direction.config) if has_proofread else proofread
            )
            converted += 1
            if has_content:
                converted_content += 1
            if has_proofread:
                converted_proofread += 1
            if new_content != content or new_proofread != proofread:
                changed += 1
                updates.append((new_content, new_proofread, ts, row["tlid"]))
                touched_fids.add(str(row["fid"]))
    except FanjianUnavailableError as exc:
        raise ApiError(503, "FANJIAN_UNAVAILABLE", str(exc)) from exc

    if updates:
        with db.transaction() as conn:
            for new_content, new_proofread, updated_at, tlid in updates:
                conn.execute(
                    "UPDATE translation SET content = ?, proofread_content = ?, "
                    "updated_at = ?, dirty = 1 WHERE tlid = ?",
                    (new_content, new_proofread, updated_at, tlid),
                )
            for fid in touched_fids:
                _touch_conn(conn, fid)

    return {
        "message": f"简/繁化完成，已转换 {converted} 条",
        "converted": converted,
        "converted_content": converted_content,
        "converted_proofread": converted_proofread,
        "changed": changed,
        "direction": direction.to_dict(),
        "target_language": lang,
        "file_id": file_id,
        "scope": payload.scope,
    }


@router.delete("/targets/{tid}")
def delete_target(
    tid: str,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """`DELETE /v1/targets/{tid}`：删除目标语言（线上 `Target.clear()` 的本地等价）。

    本地没有 target 表：target id 由 `(pid, 语言 code)` 确定性派生（`t_<26 位>`），
    所以遍历项目反查所属项目与语言。

    语义（删除后**不可恢复**）：
      * 目标语言从 `target_languages_json` 移除；**至少保留一个目标语言**（否则 422
        `TARGET_LAST_LANGUAGE`，请先添加新目标语言）；
      * 删除该语言的**全部译文**（`translation.target_language = code`）；
      * 删除该语言的 **ONLY_TEXT 导出** + 旧的 **合并包（ALL）**（`Target.clear()` 清 target 关联
        Outputs 的本地等价 + 合并包嵌了全部语言 → 一并失效；`ONLY_SOURCE` 不动）；
      * 源语言 / 原文 / 图片 / 其它目标语言译文与导出保持不动。
    """
    parse_local_id(tid, PREFIX_TRANSLATION, "目标")
    target_pid: str | None = None
    target_lang: str | None = None
    for row in db.query_all("SELECT pid, target_languages_json FROM project"):
        for lang in views.project_target_languages(row):
            if views.local_target_id(row["pid"], lang) == tid:
                target_pid, target_lang = str(row["pid"]), lang
                break
        if target_pid is not None:
            break
    if target_pid is None or target_lang is None:
        raise ApiError(404, "TARGET_NOT_FOUND", f"本地目标不存在: {tid}", target_id=tid)

    langs = _project_langs(db, target_pid)
    if len(langs) <= 1:
        raise ApiError(
            422,
            "TARGET_LAST_LANGUAGE",
            "至少需要保留一个目标语言（当前只有这一个）；请先添加新的目标语言，再删除它",
            target_id=tid,
            target_languages=langs,
        )

    # 删除前统计（供提示 / 测试；/targets 列表里的 translated_source_count 是"有内容"的原文数）
    rows = db.query_all(
        "SELECT t.selected FROM translation t JOIN source s ON s.slid = t.slid "
        "JOIN file f ON f.fid = s.fid WHERE f.pid = ? AND t.target_language = ?",
        (target_pid, target_lang),
    )
    deleted_translations = len(rows)
    deleted_checked = sum(1 for r in rows if int(r["selected"] or 0) == 1)

    keep = [lang for lang in langs if lang != target_lang]
    ts = now_ms()
    deleted_typeset_fonts = 0
    with db.transaction() as conn:
        # task-151：删除该目标语言 → 删该语言的嵌字字体选择行（其它语言 / 原文保留；字体按语言独立）
        deleted_typeset_fonts = conn.execute(
            "DELETE FROM typeset_font WHERE pid = ? AND target_language = ?",
            (target_pid, target_lang),
        ).rowcount
        conn.execute(
            "DELETE FROM translation WHERE target_language = ? AND slid IN ("
            "SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?)",
            (target_lang, target_pid),
        )
        conn.execute(
            "UPDATE project SET target_languages_json = ?, updated_at = ?, dirty = 1 WHERE pid = ?",
            (json.dumps(keep, ensure_ascii=False), ts, target_pid),
        )
    deleted_outputs = _delete_outputs(
        db, storage, pid=target_pid, output_type=OUTPUT_TYPE_ONLY_TEXT, target_language=target_lang
    )
    deleted_outputs += _delete_outputs(
        db, storage, pid=target_pid, output_type=OUTPUT_TYPE_ALL
    )
    return {
        "message": "删除成功",
        "removed_language": target_lang,
        "removed_target_id": tid,
        "target_languages": keep,
        "deleted_translations": deleted_translations,
        "deleted_checked": deleted_checked,
        "deleted_outputs": deleted_outputs,
        "deleted_typeset_fonts": int(deleted_typeset_fonts or 0),
    }


# ---------------------------------------------------------------------------
# 目标 / 文件 / 上传
# ---------------------------------------------------------------------------
@router.get("/projects/{pid}/targets")
def list_targets(
    pid: str,
    response: Response,
    db: Database = Depends(get_db),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=100, ge=1, le=1_000_000),
    word: str | None = None,
) -> list[dict[str, Any]]:
    """`GET /v1/projects/{pid}/targets`：本地目标 = 项目的 target_languages（id = `t_<26 位>` 派生）。"""
    require_project(db, pid)
    items = [views.target_api(db, pid, lang) for lang in _project_langs(db, pid)]
    if word:
        needle = word.strip().lower()
        items = [
            t
            for t in items
            if needle in (t["language"]["i18n_name"] or "").lower()
            or needle in (t["language"]["en_name"] or "").lower()
            or needle in t["id"].lower()
        ]
    return _page_slice(items, response, page, limit)


@router.get("/projects/{pid}/files")
def list_project_files(
    pid: str,
    response: Response,
    db: Database = Depends(get_db),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=100, ge=1, le=1_000_000),
    word: str | None = None,
    target: str | None = None,
) -> list[dict[str, Any]]:
    """`GET /v1/projects/{pid}/files`：页列表 + 每页原文/译文计数（含 `x-pagination-count`）。"""
    require_project(db, pid)
    # 带 target 才解析目标语言（与网页版一致：不带 target 的列表**没有** file_target_cache，
    # 否则 `FileItem` 的 hasTarget=false 分支与「无 target」语义会错位）
    lang = _resolve_target(db, pid, target, required=False) if target else None
    rows = db.query_all(
        "SELECT * FROM file WHERE pid = ? AND type = ? "
        "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
        (pid, FILE_TYPE_IMAGE),
    )
    if word:
        needle = word.strip().lower()
        rows = [r for r in rows if needle in (r["name"] or "").lower()]
    page_rows = _page_slice(rows, response, page, limit)
    return [views.file_api(db, r, lang) for r in page_rows]


@router.post("/projects/{pid}/files")
async def upload_project_file(
    pid: str,
    request: Request,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """同构上传（main UI 的 FilePond 用；multipart 字段 `file`）。

    与 P0 的 `/workspace/projects/{pid}/files`（字段 `files`、可多张）共用
    `importing.import_image`：校验 → 内容寻址落盘 `storage\\` → 写 `file`/`image_object`。
    返回 `File.to_api()` 形状（FilePond 成功后 `JSON.parse(file.serverId)` 直接当文件用）。
    """
    require_project(db, pid)
    try:
        form = await request.form()
    except Exception as exc:  # pragma: no cover - 畸形 multipart
        raise ApiError(400, "FORM_INVALID", f"multipart 解析失败: {exc}") from exc
    uploads = [
        value
        for key, value in form.multi_items()
        if key in ("file", "files") and hasattr(value, "read")
    ]
    if not uploads:
        raise ApiError(422, "FILE_REQUIRED", "缺少上传文件（multipart 字段 file）")
    # task-226：多图上传的**顺序提示**（前端按自然文件名序给同批文件编号）。
    # 三个 form 字段要么全不带（旧行为：按到达顺序 MAX+1），要么全带。
    # 同一请求里多张（`files` 多值）时，顺序号按出现顺序从 upload_index 起递增。
    try:
        order = normalize_upload_order(
            form.get("upload_batch"),
            form.get("upload_index"),
            form.get("upload_count"),
        )
    except (ValueError, TypeError) as exc:
        raise ApiError(422, "UPLOAD_ORDER_INVALID", f"上传顺序参数非法：{exc}") from exc
    if order is not None and len(uploads) > 1 and order[1] + len(uploads) > order[2]:
        raise ApiError(
            422,
            "UPLOAD_ORDER_INVALID",
            "upload_index + 本次文件数 超过 upload_count",
        )
    # task-69（用户纠正）：绑定项目（mirrored+sid）在**写入前**按网页版 upload_guard 口径预检并阻止；
    # 整批一起算，基数含服务端现有 − 已删旧页 + 已有未同步本地图片 + 本批。未绑定项目不受影响。
    blobs = [
        (str(getattr(upload, "filename", None) or "unnamed"), await upload.read())
        for upload in uploads
    ]
    from ..upload.import_guard import enforce_bound_import  # noqa: PLC0415
    from starlette.concurrency import run_in_threadpool  # noqa: PLC0415

    await run_in_threadpool(
        enforce_bound_import,
        request.app,
        pid,
        incoming=[(name, len(data)) for name, data in blobs],
    )
    last_fid: str | None = None
    for offset, (upload_name, upload_data) in enumerate(blobs):
        outcome = import_image(
            db,
            storage,
            pid,
            upload_name,
            upload_data,
            upload_batch=order[0] if order is not None else None,
            upload_index=order[1] + offset if order is not None else None,
            upload_count=order[2] if order is not None else None,
        )
        if outcome.status != STATUS_ADDED or not outcome.fid:
            if outcome.reason in ("LOCAL_LIMIT_PAGES", "LOCAL_LIMIT_SIZE"):
                # 本地单项目限额（task-92）：独立错误码 + 结构化数字（message 里也带当前/上限/超出）
                raise ApiError(
                    422,
                    outcome.reason,
                    f"{outcome.name}：{outcome.detail}",
                    reason=outcome.reason,
                    limit=outcome.limit,
                    current=outcome.current,
                    adding=outcome.adding,
                    expected=outcome.expected,
                    exceeded=outcome.exceeded,
                    unit=outcome.unit,
                )
            raise ApiError(
                422,
                "UPLOAD_REJECTED",
                f"{outcome.name}：{outcome.detail or outcome.reason}",
                reason=outcome.reason,
            )
        last_fid = outcome.fid
    # task-69：绑定项目新增/替换图片 → 文件级增量同步入队（本地导入已成功，不让钩子影响响应）
    _manual_hook("files_touched", pid, request=request)
    row = db.query_one("SELECT * FROM file WHERE fid = ?", (last_fid,))
    assert row is not None
    return views.file_api(db, row)


@router.get("/projects/{pid}/upload-policy")
def get_upload_policy(
    pid: str,
    request: Request,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """本地导入策略：页数 / 体积上限来自 `[limits]`（默认 1000 页 / 2048 MB，可调、真拦截）。"""
    require_project(db, pid)
    # task-69：已绑定（mirrored+sid）项目 → 返回**网页版生效 upload-policy**（页数/总大小/平均/原图豁免）
    # + 生效用量（服务端现有 − 已删旧页 + 已有未同步本地图片），供 FileList/EbookImportModal 选图预检。
    try:
        from ..upload.import_guard import get_bound_policy  # noqa: PLC0415

        bound = get_bound_policy(request.app, pid)
        if bound is not None:
            return bound
    except Exception:  # noqa: BLE001 - 失败回退本地策略，不让读策略拖垮页面
        pass
    files = db.query_all("SELECT fid, file_size_kb, sha256 FROM file WHERE pid = ?", (pid,))
    count = len(files)
    size_kb = sum(int(f["file_size_kb"] or 0) for f in files)
    bytes_row = db.query_one(
        "SELECT COALESCE(SUM(io.bytes), 0) AS b FROM file f JOIN image_object io ON io.sha256 = f.sha256 "
        "WHERE f.pid = ?",
        (pid,),
    )
    return {
        **_local_upload_policy(storage),
        "project_image_count": count,
        "project_image_size_kb": size_kb,
        "project_image_bytes": int(bytes_row["b"]) if bytes_row else 0,
    }


@router.get("/files/{fid}")
def get_file(
    fid: str,
    db: Database = Depends(get_db),
    target: str | None = None,
) -> dict[str, Any]:
    """`GET /v1/files/{fid}?target=…`：文件详情 + `project_id` + 前后页（翻页面板用）。"""
    row = require_file(db, fid)
    pid = row["pid"]
    lang = _resolve_target(db, pid, target, required=False) if target else None
    data = views.file_api(db, row, lang)  # 带 target 时已含 file_target_cache
    data["project_id"] = pid
    siblings = db.query_all(
        "SELECT * FROM file WHERE pid = ? AND type = ? "
        "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
        (pid, FILE_TYPE_IMAGE),
    )
    ids = [r["fid"] for r in siblings]
    index = ids.index(fid) if fid in ids else -1
    if index > 0:
        data["prev_image"] = views.file_api(db, siblings[index - 1])
    if 0 <= index < len(siblings) - 1:
        data["next_image"] = views.file_api(db, siblings[index + 1])
    # task-277：当前图片在项目页序里的 0-based 下标 + 总数（与网页版 backend-v1 FileAPI.get 同构）；
    # 页码下拉靠它定位 104/203 等超过 100 的页（列表一次最多取 100 条）。
    data["page_index"] = max(0, index)
    data["page_count"] = len(siblings)
    return data


@router.delete("/files/{fid}")
def delete_file(fid: str, request: Request, db: Database = Depends(get_db)) -> dict[str, str]:
    """删本地页（级联删原文/译文/嵌字字体行；`storage\\` 原图保留 —— 唯一副本不轻删）。"""
    row = require_file(db, fid)
    sha = row["sha256"]
    with db.transaction() as conn:
        # task-151：显式删该页 sources 的字体行（FK 亦 CASCADE；双保险）
        conn.execute(
            "DELETE FROM typeset_font WHERE slid IN (SELECT slid FROM source WHERE fid = ?)",
            (fid,),
        )
        conn.execute("DELETE FROM file WHERE fid = ?", (fid,))
        if sha:
            conn.execute(
                "UPDATE image_object SET ref_count = MAX(ref_count - 1, 0) WHERE sha256 = ?", (sha,)
            )
        conn.execute("UPDATE project SET updated_at = ?, dirty = 1 WHERE pid = ?", (now_ms(), row["pid"]))
    # task-69：绑定项目删除本地页 → 文件级增量同步入队（删除旧页后新增的基数才正确）
    _manual_hook("files_touched", row["pid"], request=request)
    return {"message": "删除成功"}


# ---------------------------------------------------------------------------
# 原文（框）/ 译文 —— 工作页的四条读写链路
# ---------------------------------------------------------------------------
@router.get("/files/{fid}/sources")
def list_sources(
    fid: str,
    response: Response,
    db: Database = Depends(get_db),
    target_id: str | None = None,
    paging: bool = True,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=100, ge=1, le=1_000_000),
    include_empty_content: bool = False,
) -> list[dict[str, Any]]:
    """`GET /v1/files/{fid}/sources?target_id=…`：工作页一次拿全「框 + 我的译文」。

    返回 `File.to_translator()` 的形状：每条 = `Source.to_api()` + `my_translation` /
    `translations` / `has_other_language_translation` / `tips`。
    """
    row = require_file(db, fid)
    pid = row["pid"]
    lang = _resolve_target(db, pid, target_id, required=not include_empty_content)
    rows = db.query_all("SELECT * FROM source WHERE fid = ? ORDER BY rank", (fid,))
    if not include_empty_content:
        rows = [r for r in rows if not r["blank"]]
    if paging:
        rows = _page_slice(rows, response, page, limit)
    return [views.source_api(db, r, lang) for r in rows]


@router.post("/files/{fid}/sources", status_code=201)
def create_source(
    fid: str,
    payload: SourceCreateIn,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """新建原文（点模式；随后前端再 PUT 补框，与线上 `CreateImageSourceSchema` 一致）。"""
    require_file(db, fid)
    vertices = _validated_vertices(payload.vertices) or []
    ts = now_ms()
    slid = new_id(PREFIX_SOURCE)
    with db.transaction() as conn:
        rank_row = conn.execute(
            "SELECT COALESCE(MAX(rank), -1) + 1 AS next_rank FROM source WHERE fid = ?", (fid,)
        ).fetchone()
        rank = int(rank_row["next_rank"]) if rank_row is not None else 0
        conn.execute(
            "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, "
            "text_direction, machine, blank, box_source, confidence, updated_at, dirty) "
            "VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 'manual', 0, ?, 1)",
            (
                slid,
                fid,
                rank,
                payload.content,
                float(payload.x),
                float(payload.y),
                vertices_to_json(vertices) if vertices else "[]",
                payload.position_type,
                _normalize_text_direction(payload.text_direction),
                ts,
            ),
        )
        _touch_conn(conn, fid)
    return _source_base(db, slid)


@router.put("/sources/{slid}")
def edit_source(slid: str, payload: SourceEditIn, db: Database = Depends(get_db), request: Request = None) -> dict[str, Any]:  # type: ignore[assignment]
    """改框/改点/改框内外/改原文（`EditImageSourceSchema` 同构；只更新传了的字段）。"""
    row = require_source(db, slid)
    sets: list[str] = []
    params: list[Any] = []
    if payload.content is not None:
        sets.append("content = ?")
        params.append(payload.content)
    if payload.x is not None:
        sets.append("x = ?")
        params.append(float(payload.x))
    if payload.y is not None:
        sets.append("y = ?")
        params.append(float(payload.y))
    if payload.position_type is not None:
        sets.append("position_type = ?")
        params.append(payload.position_type)
    if payload.vertices is not None:
        vertices = _validated_vertices(payload.vertices) or []
        sets.append("vertices_json = ?")
        params.append(vertices_to_json(vertices) if vertices else "[]")
    # task-305：手动横竖排。仅当请求体**带了** text_direction（含显式 null / "auto" / ""）才写：
    #   null / "auto" / "" → 清回自动（NULL，跟随框 bbox）；"horizontal"/"vertical" → 持久化。
    if "text_direction" in payload.model_fields_set:
        direction = _normalize_text_direction(payload.text_direction)
        sets.append("text_direction = ?")
        params.append(direction)
    if not sets:
        raise ApiError(422, "NO_VALID_FIELDS", "没有有效参数")
    ts = now_ms()
    with db.transaction() as conn:
        conn.execute(
            f"UPDATE source SET {', '.join(sets)}, updated_at = ?, dirty = 1 WHERE slid = ?",  # noqa: S608
            (*params, ts, slid),
        )
        _touch_conn(conn, row["fid"])
    _manual_hook(
        "source_touched",
        db,
        slid,
        request=request,
        fields={
            **{
                key: True
                for key in ("content", "x", "y", "position_type", "vertices")
                if getattr(payload, key) is not None
            },
            **({"text_direction": True} if "text_direction" in payload.model_fields_set else {}),
        },
    )
    return _source_base(db, slid)


@router.delete("/sources/{slid}")
def delete_source(slid: str, db: Database = Depends(get_db)) -> dict[str, Any]:
    """删原文（级联删它的译文 + 各语言的嵌字字体行）；返回删除前的基础字段（线上同构）。"""
    row = require_source(db, slid)
    with db.transaction() as conn:
        # task-151：删该 source 的所有语言字体行（该 source 的字体随 source 删）
        conn.execute("DELETE FROM typeset_font WHERE slid = ?", (slid,))
        conn.execute("DELETE FROM source WHERE slid = ?", (slid,))
        _touch_conn(conn, row["fid"])
    return views.source_base_api(row)


@router.put("/sources/{slid}/rank")
def rerank_source(slid: str, payload: RankIn, db: Database = Depends(get_db), request: Request = None) -> dict[str, Any]:  # type: ignore[assignment]
    """调整框顺序：把 `slid` 移到 `next_source_id` 之前（`end` = 移到最后）。

    与线上 `Source.move_ahead` 同语义；本地 `(fid, rank)` 有唯一约束，先写负值再落
    0..n-1，避免 UPDATE 途中撞唯一键（事务内完成）。
    """
    row = require_source(db, slid)
    fid = row["fid"]
    with db.transaction() as conn:
        rows = conn.execute("SELECT slid FROM source WHERE fid = ? ORDER BY rank", (fid,)).fetchall()
        ids = [r["slid"] for r in rows]
        if slid not in ids:  # pragma: no cover - require_source 之后必然存在
            raise ApiError(404, "SOURCE_NOT_FOUND", f"本地原文不存在: {slid}")
        ids.remove(slid)
        if payload.next_source_id == "end":
            ids.append(slid)
        elif payload.next_source_id == slid:
            ids.append(slid)
        elif payload.next_source_id not in ids:
            raise ApiError(
                422,
                "NEXT_SOURCE_NOT_FOUND",
                f"next_source_id 不在同一页内: {payload.next_source_id}",
                next_source_id=payload.next_source_id,
            )
        else:
            ids.insert(ids.index(payload.next_source_id), slid)
        for index, sid in enumerate(ids):
            conn.execute("UPDATE source SET rank = ? WHERE slid = ?", (-(index + 1), sid))
        for index, sid in enumerate(ids):
            conn.execute("UPDATE source SET rank = ? WHERE slid = ?", (index, sid))
        _touch_conn(conn, fid)
    # task-291：人工调整框顺序 → 推服务端 rank（next_source_id 的服务端 source id）
    try:
        if _manual_request_ok(request):
            nxt = db.query_one("SELECT sid FROM source WHERE slid = ?", (payload.next_source_id,))
            _manual_hook(
                "rank_touched", db, slid, request=request,
                next_server_id=(str(nxt["sid"]) if nxt is not None and nxt["sid"] else None) if payload.next_source_id != "end" else "end",
            )
    except Exception:  # noqa: BLE001
        pass
    return _source_base(db, slid)


@router.patch("/files/{fid}/sources")
def batch_select_translations(
    fid: str, items: list[BatchSelectIn], db: Database = Depends(get_db), request: Request = None  # type: ignore[assignment]
) -> dict[str, int]:
    """批量选定译文（`PATCH /v1/files/{fid}/sources` 同构；用于多选确认/直接通过兜底）。"""
    require_file(db, fid)
    selected = 0
    with db.transaction() as conn:
        for item in items:
            translation = conn.execute(
                "SELECT * FROM translation WHERE tlid = ? AND slid = ?",
                (item.translation_id, item.source_id),
            ).fetchone()
            if translation is None:
                continue
            source = conn.execute("SELECT fid FROM source WHERE slid = ?", (item.source_id,)).fetchone()
            if source is None or source["fid"] != fid:
                continue
            ts = now_ms()
            conn.execute(
                "UPDATE translation SET selected = 0 WHERE slid = ? AND target_language = ?",
                (item.source_id, translation["target_language"]),
            )
            conn.execute(
                "UPDATE translation SET selected = 1, updated_at = ?, dirty = 1 WHERE tlid = ?",
                (ts, item.translation_id),
            )
            selected += 1
        if selected:
            _touch_conn(conn, fid)
    if selected:
        for item in items:
            _manual_hook("translation_touched", db, str(item.translation_id), request=request, kind="proofread")
    return {"selected": selected}


@router.post("/files/{fid}/translations:approve")
def approve_translations(fid: str, payload: ApproveIn, db: Database = Depends(get_db), request: Request = None) -> dict[str, Any]:  # type: ignore[assignment]
    """整页 / 多选「直接通过」（`POST /v1/files/{fid}/translations:approve` 同构）。

    与线上同一套规则：有译文的原文 → 校对内容为空时用译文内容补齐 + 标为选定；
    没有译文的原文跳过（保持未翻译，不错误标成已校对）。
    """
    row = require_file(db, fid)
    lang = _resolve_target(db, row["pid"], payload.target_id, required=True)
    sources = db.query_all("SELECT * FROM source WHERE fid = ? ORDER BY rank", (fid,))
    if payload.source_ids:
        wanted = set(payload.source_ids)
        sources = [s for s in sources if s["slid"] in wanted]
    results: list[dict[str, Any]] = []
    skipped = 0
    ts = now_ms()
    with db.transaction() as conn:
        for source in sources:
            translation = conn.execute(
                "SELECT * FROM translation WHERE slid = ? AND target_language = ?",
                (source["slid"], lang),
            ).fetchone()
            content = (translation["content"] if translation is not None else "") or ""
            proofread = (translation["proofread_content"] if translation is not None else "") or ""
            if translation is None or (not content.strip() and not proofread.strip()):
                skipped += 1
                continue
            if content and not proofread:
                proofread = content
            conn.execute(
                "UPDATE translation SET selected = 0 WHERE slid = ? AND target_language = ?",
                (source["slid"], lang),
            )
            conn.execute(
                "UPDATE translation SET proofread_content = ?, selected = 1, updated_at = ?, dirty = 1 "
                "WHERE tlid = ?",
                (proofread, ts, translation["tlid"]),
            )
            results.append(
                {
                    "source_id": source["slid"],
                    "translation_id": translation["tlid"],
                    "content": content,
                    "proofread_content": proofread,
                    "selected": True,
                }
            )
        if results:
            _touch_conn(conn, fid)
    # task-291：多选/整页「直接通过」若来自人工操作 → 按选中项入队校对/选定（去抖合并）
    for item in results:
        _manual_hook("translation_touched", db, str(item["translation_id"]), request=request, kind="proofread")
    return {"approved": len(results), "skipped": skipped, "translations": results}


@router.post("/sources/{slid}/translations")
def create_translation(
    slid: str, payload: TranslationCreateIn, db: Database = Depends(get_db), request: Request = None  # type: ignore[assignment]
):
    """新建/修改「我的译文」（`POST /v1/sources/{sid}/translations` 同构）。

    `content` 为空 = 删除这条译文（返回 204）—— 与线上语义一致。
    """
    source = require_source(db, slid)
    fid = source["fid"]
    pid = db.query_one("SELECT pid FROM file WHERE fid = ?", (fid,))["pid"]
    # payload.target_id 是本地目标 id（`t_…`）或语言 code（兼容）→ 内部一律用语言 code
    lang = _resolve_target(db, pid, payload.target_id, required=True)
    ts = now_ms()
    content = payload.content
    deleted_tlid: str | None = None
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT * FROM translation WHERE slid = ? AND target_language = ?", (slid, lang)
        ).fetchone()
        if content == "" and (existing is None or (existing["proofread_content"] or "") == ""):
            if existing is not None:
                conn.execute("DELETE FROM translation WHERE tlid = ?", (existing["tlid"],))
                _touch_conn(conn, fid)
                deleted_tlid = str(existing["tlid"])
    if content == "" and (existing is None or (existing["proofread_content"] or "") == ""):
        if deleted_tlid is not None:
            # task-291：人工清空译文（事务已提交）→ 入队空内容推送（服务端删我的译文）
            _manual_hook(
                "translation_touched", db, None, slid=slid, language=lang, request=request,
                deleted_tlid=deleted_tlid,
            )
        return Response(status_code=204)
    with db.transaction() as conn:
        if existing is None:
            tlid = new_id(PREFIX_TRANSLATION)
            conn.execute(
                "INSERT INTO translation(tlid, sid, slid, target_language, content, proofread_content, "
                "selected, updated_at, dirty) VALUES (?, NULL, ?, ?, ?, '', 0, ?, 1)",
                (tlid, slid, lang, content, ts),
            )
        else:
            tlid = existing["tlid"]
            conn.execute(
                "UPDATE translation SET content = ?, updated_at = ?, dirty = 1 WHERE tlid = ?",
                (content, ts, tlid),
            )
        _touch_conn(conn, fid)
    _manual_hook("translation_touched", db, tlid, request=request)
    out = db.query_one("SELECT * FROM translation WHERE tlid = ?", (tlid,))
    assert out is not None
    return views.translation_api(db, out)


@router.put("/translations/{tlid}")
def edit_translation(tlid: str, payload: TranslationEditIn, db: Database = Depends(get_db), request: Request = None):  # type: ignore[assignment]
    """改译文 / 校对内容 / 选定（`PUT /v1/translations/{id}` 同构）。"""
    row = require_translation(db, tlid)
    if payload.content is None and payload.proofread_content is None and payload.selected is None:
        raise ApiError(422, "NO_VALID_FIELDS", "没有有效参数")
    content = row["content"] or ""
    proofread = row["proofread_content"] or ""
    ts = now_ms()
    deleted = False
    with db.transaction() as conn:
        if payload.selected is not None:
            if payload.selected:
                conn.execute(
                    "UPDATE translation SET selected = 0 WHERE slid = ? AND target_language = ?",
                    (row["slid"], row["target_language"]),
                )
            conn.execute(
                "UPDATE translation SET selected = ?, updated_at = ?, dirty = 1 WHERE tlid = ?",
                (1 if payload.selected else 0, ts, tlid),
            )
        if payload.content is not None:
            content = payload.content
            conn.execute(
                "UPDATE translation SET content = ?, updated_at = ?, dirty = 1 WHERE tlid = ?",
                (content, ts, tlid),
            )
        if payload.proofread_content is not None:
            proofread = payload.proofread_content
            conn.execute(
                "UPDATE translation SET proofread_content = ?, updated_at = ?, dirty = 1 WHERE tlid = ?",
                (proofread, ts, tlid),
            )
        if content == "" and proofread == "":
            conn.execute("DELETE FROM translation WHERE tlid = ?", (tlid,))
            deleted = True
        source = conn.execute("SELECT fid FROM source WHERE slid = ?", (row["slid"],)).fetchone()
        if source is not None:
            _touch_conn(conn, source["fid"])
    _manual_hook(
        "translation_touched", db, tlid, request=request,
        kind=("translation" if (payload.content is not None or deleted) else "proofread"),
    )
    if deleted:
        return Response(status_code=204)
    out = db.query_one("SELECT * FROM translation WHERE tlid = ?", (tlid,))
    assert out is not None
    return views.translation_api(db, out)


@router.delete("/translations/{tlid}")
def delete_translation(tlid: str, db: Database = Depends(get_db), request: Request = None) -> dict[str, Any]:  # type: ignore[assignment]
    row = require_translation(db, tlid)
    with db.transaction() as conn:
        conn.execute("DELETE FROM translation WHERE tlid = ?", (tlid,))
        source = conn.execute("SELECT fid FROM source WHERE slid = ?", (row["slid"],)).fetchone()
        if source is not None:
            _touch_conn(conn, source["fid"])
    _manual_hook("translation_touched", db, None, slid=row["slid"], language=row["target_language"], request=request, deleted_tlid=tlid)
    return views.translation_api(db, row)


# ---------------------------------------------------------------------------
# 章节（task-190）：真实读取本地 `chapter` 表（电子书导入创建；普通上传项目仍为空）
# ---------------------------------------------------------------------------
# 与网页版 `app/apis/chapter.py` / `app/services/chapter.py` 同口径：
#   * 顺序 = 锚点图在「项目图片页序」中的下标（不是 anchor id 字节序）；
#   * 章节区间 = [本章锚点, 下一章锚点)，最后一章到项目图片末尾；
#   * AUTO 从 1 起；`custom_name` 优先；`type` 返回 effective_type
#     （老数据 AUTO + seq<=0 → PROLOGUE(4)，与 web `Chapter.effective_type()` 同义）；
#   * `progress.page_states` 长度恒等于 `page_count`：0=无标注 / 1=未翻译 /
#     2=已翻译（蓝）/ 3=已校对（绿）。
# 字段形状与 web `_chapter_to_api` 完全一致（frontend-v2 `APIChapter` 直接消费），
# 另附 `name` / `start_file_id` 两个兼容别名（task-190 契约草稿里的写法）。
_CHAPTER_FIXED_DISPLAY_NAMES: dict[int, str] = {
    1: "番外",
    2: "封面",
    3: "目录",
    4: "序章",
    5: "尾页",
    6: "后记",
    7: "其他",
}


def _chapter_ordered_images(db: Database, pid: str) -> list:
    """项目图片页序（与 `/projects/{pid}/files` 同一排序口径，web 07 §2.2 / C-34）。"""
    return db.query_all(
        "SELECT * FROM file WHERE pid = ? AND type = ? "
        "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
        (pid, FILE_TYPE_IMAGE),
    )


def _chapter_effective_type(row) -> int:
    """对外生效的章节类型：老数据 `AUTO + seq<=0` 按序章（4）处理（同 web）。"""
    chapter_type = int(row["type"] or 0)
    if chapter_type == 0 and int(row["seq"] or 0) <= 0:
        return 4
    return chapter_type


def _chapter_display_name(row) -> str:
    """章节显示名：`custom_name` 优先；AUTO → 第N话；其余类型 → 固定中文名。"""
    custom = row["custom_name"] or ""
    if custom:
        return str(custom)
    chapter_type = _chapter_effective_type(row)
    if chapter_type == 0:
        return f"第{int(row['seq'] or 0)}话"
    return _CHAPTER_FIXED_DISPLAY_NAMES.get(chapter_type, "")


def _chapter_windows(db: Database, pid: str) -> tuple[list, list[tuple[Any, int, int]]]:
    """`(images, [(chapter_row, start_page_index, page_count), ...])`，按锚点页序。

    锚点不在图片序列中的章节（数据异常）排到末尾、退化为 0 页（不抛异常，同 web）。
    """
    images = _chapter_ordered_images(db, pid)
    index_of = {row["fid"]: index for index, row in enumerate(images)}
    rows = db.query_all("SELECT * FROM chapter WHERE project_id = ?", (pid,))
    rows.sort(
        key=lambda row: (
            index_of.get(row["start_file_id"], len(images)),
            int(row["seq"] or 0),
            int(row["create_time"] or 0),
            str(row["chapter_id"]),
        )
    )
    windows: list[tuple[Any, int, int]] = []
    for position, row in enumerate(rows):
        start = index_of.get(row["start_file_id"], len(images))
        if position + 1 < len(rows):
            end = index_of.get(rows[position + 1]["start_file_id"], len(images))
        else:
            end = len(images)
        end = max(start, end)
        windows.append((row, start, end - start))
    return images, windows


def _chapter_to_api(
    row, images_by_fid: dict[str, Any], start_page_index: int, page_count: int
) -> dict[str, Any]:
    """单个章节的前端 JSON（web `_chapter_to_api` 同构 + name/start_file_id 别名）。"""
    fid = str(row["start_file_id"])
    start_file = images_by_fid.get(fid)
    display_name = _chapter_display_name(row)
    return {
        "id": row["chapter_id"],
        "type": _chapter_effective_type(row),
        "display_name": display_name,
        "custom_name": row["custom_name"] or "",
        "seq": int(row["seq"] or 0),
        "start_page_index": start_page_index,
        "page_count": page_count,
        "thumbnail": "",
        "start_file": (
            {"id": start_file["fid"], "name": start_file["name"]} if start_file is not None else None
        ),
        "create_time": views.iso_time(row["create_time"]),
        "edit_time": views.iso_time(row["edit_time"]),
        # 兼容别名（以 display_name / start_file 为准，frontend-v2 即用这套）
        "name": display_name,
        "start_file_id": fid,
    }


@router.get("/projects/{pid}/chapters")
def list_chapters(pid: str, db: Database = Depends(get_db)) -> dict[str, Any]:
    """`GET /v1/projects/{pid}/chapters`：本地真实章节（电子书导入创建）。

    没有章节的项目（普通图片上传）仍返回 `{"data": []}`（不伪造）；有章节时按锚点页序。
    """
    require_project(db, pid)
    images, windows = _chapter_windows(db, pid)
    images_by_fid = {row["fid"]: row for row in images}
    return {
        "data": [
            _chapter_to_api(row, images_by_fid, start, page_count)
            for row, start, page_count in windows
        ]
    }


@router.get("/projects/{pid}/chapters/progress")
def chapter_progress(
    pid: str,
    db: Database = Depends(get_db),
    target_id: str | None = None,
) -> dict[str, Any]:
    """`GET /v1/projects/{pid}/chapters/progress`：真实章节四态进度（web 同构）。

    `page_states` 长度恒等于 `page_count`：0=无标注 / 1=未翻译 / 2=已翻译 / 3=已校对；
    计数按 `target_id`（本地目标 id `t_…` 或语言 code 均可；缺省首个目标语言）。
    `target_id` 保持旧行为：传什么回什么（本地目标 id 或语言 code）；未传 → 首目标语言 code。
    """
    require_project(db, pid)
    langs = _project_langs(db, pid)
    lang: str | None = None
    if target_id:
        lang = _resolve_target(db, pid, target_id, required=True)
    elif langs:
        lang = langs[0]
    images, windows = _chapter_windows(db, pid)
    if not windows:
        return {"data": [], "target_id": target_id or lang}

    source_counts: dict[str, int] = {}
    for row in db.query_all(
        "SELECT s.fid AS fid, COUNT(*) AS n FROM source s JOIN file f ON f.fid = s.fid "
        "WHERE f.pid = ? AND f.type = ? GROUP BY s.fid",
        (pid, FILE_TYPE_IMAGE),
    ):
        source_counts[str(row["fid"])] = int(row["n"])
    translated_counts: dict[str, int] = {}
    checked_counts: dict[str, int] = {}
    if lang:
        for row in db.query_all(
            "SELECT s.fid AS fid, COUNT(DISTINCT t.slid) AS n FROM translation t "
            "JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid "
            "WHERE f.pid = ? AND t.target_language = ? "
            "AND (TRIM(t.content) != '' OR TRIM(t.proofread_content) != '') GROUP BY s.fid",
            (pid, lang),
        ):
            translated_counts[str(row["fid"])] = int(row["n"])
        for row in db.query_all(
            "SELECT s.fid AS fid, COUNT(DISTINCT t.slid) AS n FROM translation t "
            "JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid "
            "WHERE f.pid = ? AND t.target_language = ? AND t.selected = 1 GROUP BY s.fid",
            (pid, lang),
        ):
            checked_counts[str(row["fid"])] = int(row["n"])

    progress: list[dict[str, Any]] = []
    for row, start, page_count in windows:
        pages = images[start : start + page_count]
        page_states: list[int] = []
        pages_marked = 0
        entries_total = 0
        entries_translated = 0
        entries_checked = 0
        for image in pages:
            fid = str(image["fid"])
            source_count = source_counts.get(fid, 0)
            translated = translated_counts.get(fid, 0)
            checked = checked_counts.get(fid, 0)
            if source_count <= 0:
                state = 0
            elif checked >= 1:
                state = 3
            elif translated >= 1:
                state = 2
            else:
                state = 1
            page_states.append(state)
            if source_count > 0:
                pages_marked += 1
                entries_total += source_count
                entries_translated += translated
                entries_checked += checked
        pages_checked = sum(1 for state in page_states if state == 3)
        pages_translated = sum(1 for state in page_states if state in (2, 3))
        progress.append(
            {
                "chapter_id": row["chapter_id"],
                "display_name": _chapter_display_name(row),
                "type": _chapter_effective_type(row),
                "start_page_index": start,
                "page_count": page_count,
                "pages_marked": pages_marked,
                "pages_checked": pages_checked,
                "pages_translated": pages_translated,
                "pages_untranslated": pages_marked - pages_translated,
                "pages_unmarked": page_count - pages_marked,
                "entries_total": entries_total,
                "entries_translated": entries_translated,
                "entries_checked": entries_checked,
                "has_content": pages_marked > 0,
                "page_states": page_states,
            }
        )
    return {"data": progress, "target_id": target_id or lang}


@router.get("/user/invitations")
def user_invitations(
    response: Response,
    limit: int = 15,
    status: list[int] | None = None,
) -> list[dict[str, Any]]:
    """本地工作区没有团队/邀请：空列表 + 计数 0（Dashboard 轮询不再 404）。"""
    response.headers["X-Pagination-Count"] = "0"
    return []


@router.get("/user/related-applications")
def user_related_applications(
    response: Response,
    limit: int = 15,
    status: list[int] | None = None,
) -> list[dict[str, Any]]:
    """本地没有「需要我审核的申请」：空列表 + 计数 0。"""
    response.headers["X-Pagination-Count"] = "0"
    return []


@router.get("/user/info")
def user_info() -> dict[str, Any]:
    """当前（虚拟）用户：桌面客户端不需要登录；与 `User.to_api()` 同构。"""
    return {**views.local_user(), "email": ""}


@router.get("/projects/{pid}/fonts")
def project_fonts(pid: str, db: Database = Depends(get_db)) -> dict[str, Any]:
    """本地没有字体清单（P1）：空列表 + 不报错（嵌字模式如实显示"无字体池"）。"""
    require_project(db, pid)
    return {"fonts": []}




# ---------------------------------------------------------------------------
# 本地项目集（task-166）：客户端只有 1 个项目集 local-project-set「本地」
#
# 用户 19:14：「然后给侧边栏加回项目集层级。相关设置先参考网页版 我来进行增减。」
#
# 线上 `Team` 页有「项目集清单 → 项目列表」两层；客户端没有团队/成员，只有一个本地项目集。
# 这里补与线上同构的本地项目集端点（前端 `apis/clientProjectSet.ts` / `LangDefaultsPanel`）：
#   GET       /v1/teams/<tid>/project-sets                     列表（1 条 + X-Pagination-Count）
#   GET       /v1/teams/<tid>/project-sets/<psid>              详情
#   GET       /v1/teams/<tid>/project-sets/<psid>/projects     该项目集下的本地项目（分页）
#   PUT       /v1/teams/<tid>/project-sets/<psid>              基础设置 name / intro → workspace_meta
#   GET|PUT   /v1/teams/<tid>/project-sets/<psid>/settings     默认目标语言（形状同 web lang_defaults）
#
# 存储（workspace_meta，不改表结构）：
#   local_project_set_profile              {"name": "...", "intro": "..."}
#   local_project_set_default_languages   ["zh-CN", ...]（[] = 清除本层设置 → 回落客户端默认）
# 默认目标语言优先级链：项目集 → 团队（客户端暂无团队级设置 = 空）→ 客户端默认
# （「设置 → 模型（LLM）→ 翻译设置」；workspace_meta `client_translation_defaults`，
#   内建默认 ["zh-CN", "zh-TW"]；来源标签 `source="CLIENT"`）。
# （与 task-164 的字体接口不冲突：那些路径都带 /fonts 或 /font-schemes 后缀。）
# ---------------------------------------------------------------------------


class ProjectSetUpdateIn(BaseModel):
    """`PUT /v1/teams/<tid>/project-sets/<psid>`：本地项目集基础设置（name / intro）。"""

    name: str | None = Field(default=None, max_length=100)
    intro: str | None = Field(default=None, max_length=1000)


class ProjectSetLangDefaultsIn(BaseModel):
    """`PUT .../settings`：默认目标语言（`[]` = 清除本层设置 → 回落客户端默认）。"""

    default_target_languages: list[str] = Field(default_factory=list)


def _require_local_team(team_id: str) -> None:
    if team_id != views.LOCAL_TEAM_ID:
        raise ApiError(404, "TEAM_NOT_FOUND", f"本地团队不存在: {team_id}")


def _lps():
    """task-295 本地项目集存储模块（延迟 import 避免循环）。"""
    from . import local_project_sets as lps
    return lps


def _require_local_project_set(team_id: str, project_set_id: str) -> None:
    _require_local_team(team_id)
    if _lps().get_set_raw(db=_request_db_holder.get("db"), set_id=project_set_id) is not None:
        return
    raise ApiError(
        404,
        "PROJECT_SET_NOT_FOUND",
        f"本地项目集不存在: {team_id}/{project_set_id}",
        project_set_id=project_set_id,
    )


#: FastAPI 依赖是请求参数；旧的 _require_local_project_set 调用点没有传 db，用它承接当前请求的 Database。
_request_db_holder: dict[str, Any] = {"db": None}


def _require_set(db: Database, team_id: str, project_set_id: str) -> dict[str, Any]:
    """校验本地团队 + 项目集存在（多项目集）；返回项目集原始行。"""
    _require_local_team(team_id)
    lps = _lps()
    lps.ensure_table(db)
    row = lps.get_set_raw(db, project_set_id)
    if row is None:
        raise ApiError(404, "PROJECT_SET_NOT_FOUND", f"本地项目集不存在: {team_id}/{project_set_id}", project_set_id=project_set_id)
    return row


def _local_project_set_settings_payload(db: Database, project_set_id: str | None = None) -> dict[str, Any]:
    """默认目标语言设置的响应体 —— 与 web `lang_defaults._project_set_payload` 同形。"""
    project_set = views.local_project_set(db, project_set_id or views.LOCAL_PROJECT_SET_ID)
    configured = list(project_set.get("default_target_languages") or [])
    # round9：客户端没有「站点默认」，最低一层兜底 = 客户端默认翻译语言（设置 → 模型（LLM）→ 翻译设置）。
    client_languages = client_defaults.client_default_target_languages(db)
    effective = configured or client_languages
    return {
        "team": {"id": views.LOCAL_TEAM_ID, "name": views.local_team()["name"]},
        "project_set": {
            "id": project_set["id"],
            "name": project_set["name"],
            "default": bool(project_set.get("default")),
        },
        "default_target_languages": effective,
        "source": "PROJECT_SET" if configured else "CLIENT",
        "customized": bool(configured),
        "project_set_languages": configured,
        "team_languages": [],
        # 新增 `client_languages`（客户端最低层）；`site_languages` 仍返回同值保持旧前端兼容。
        "client_languages": client_languages,
        "site_languages": client_languages,
    }


@router.get("/teams/{team_id}/project-sets")
def list_local_project_sets(
    team_id: str,
    response: Response,
    db: Database = Depends(get_db),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=500),
    word: str | None = None,
) -> list[dict[str, Any]]:
    """本地项目集列表（task-295 多集：默认 `local-project-set` + 用户自建；`default` 行排最前）。"""
    _require_local_team(team_id)
    items = _lps().list_sets(db)
    if word:
        needle = word.strip().lower()
        items = [it for it in items if needle in (it.get("name") or "").lower()]
    return _page_slice(items, response, page, limit)


@router.post("/teams/{team_id}/project-sets", status_code=201)
def create_local_project_set(
    team_id: str,
    payload: "LocalProjectSetCreateIn",
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """新建本地项目集（名称/简介；可选默认目标语言）。"""
    _require_local_team(team_id)
    lps = _lps()
    name = (payload.name or "").strip()
    if not name:
        raise ApiError(422, "NAME_EMPTY", "项目集名称不能为空", field="name")
    if len(name) > 100:
        raise ApiError(422, "NAME_TOO_LONG", "项目集名称不能超过 100 个字符", field="name")
    langs: list[str] = []
    for raw in payload.default_target_languages or []:
        code = (raw or "").strip()
        if not code:
            continue
        _require_known_language(db, code, field="default_target_languages")
        if code not in langs:
            langs.append(code)
    data = lps.create_set(db, name=name, intro=payload.intro or "", default_target_languages=langs)
    data["message"] = "创建成功"
    return data


@router.get("/teams/{team_id}/project-sets/{project_set_id}")
def get_local_project_set(
    team_id: str,
    project_set_id: str,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """项目集详情（task-295：任意本地项目集；不存在 → 404）。"""
    _require_set(db, team_id, project_set_id)
    return views.local_project_set(db, project_set_id) | {"project_count": _lps().count_projects_in_set(db, project_set_id)}


@router.get("/teams/{team_id}/project-sets/{project_set_id}/projects")
def list_local_project_set_projects(
    team_id: str,
    project_set_id: str,
    response: Response,
    db: Database = Depends(get_db),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=20, ge=1, le=500),
    word: str | None = None,
    status: int | None = None,
) -> list[dict[str, Any]]:
    """该项目集下的本地项目（排除在线镜像；project_set_sid 空/失效归默认集）。"""
    _require_set(db, team_id, project_set_id)
    if status == 1:
        response.headers["X-Pagination-Count"] = "0"
        return []
    rows = [r for r in _local_projects_only(db) if _lps().effective_set_id_for_project(r, db) == project_set_id]
    if word:
        needle = word.strip().lower()
        rows = [r for r in rows if needle in (r["name"] or "").lower()]
    page_rows = _page_slice(rows, response, page, limit)
    return [views.project_api(db, r) for r in page_rows]


@router.put("/teams/{team_id}/project-sets/{project_set_id}")
def update_local_project_set(
    team_id: str,
    project_set_id: str,
    payload: ProjectSetUpdateIn,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """基础设置：项目集名称 / 简介（task-295：存 local_project_set 行；默认集名称/简介也可改）。"""
    _require_set(db, team_id, project_set_id)
    if payload.name is None and payload.intro is None:
        raise ApiError(422, "NO_VALID_FIELDS", "没有可修改的字段")
    try:
        data = _lps().update_set(db, project_set_id, name=payload.name, intro=payload.intro)
    except ValueError as exc:
        raise ApiError(422, "NAME_EMPTY", str(exc), field="name") from exc
    if data is None:
        raise ApiError(404, "PROJECT_SET_NOT_FOUND", f"本地项目集不存在: {team_id}/{project_set_id}")
    data = views.local_project_set(db, project_set_id) | {"project_count": _lps().count_projects_in_set(db, project_set_id)}
    data["message"] = "修改成功"
    return data


@router.delete("/teams/{team_id}/project-sets/{project_set_id}")
def delete_local_project_set(
    team_id: str,
    project_set_id: str,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """删除本地项目集：默认集不可删（422 CODE：DEFAULT_PROJECT_SET）；非空集不可删（409 PROJECT_SET_NOT_EMPTY，附 project_count）。"""
    _require_set(db, team_id, project_set_id)
    ok, code, cnt = _lps().delete_set(db, project_set_id)
    if not ok:
        if code == "DEFAULT":
            raise ApiError(422, "DEFAULT_PROJECT_SET_CANNOT_DELETE", "默认本地项目集不可删除（可重命名）", project_set_id=project_set_id)
        if code.startswith("NONEMPTY"):
            raise ApiError(409, "PROJECT_SET_NOT_EMPTY", f"该项目集下还有 {cnt} 个本地项目，请先把项目移到其它项目集或删除后再删除项目集", project_set_id=project_set_id, project_count=cnt)
        raise ApiError(404, "PROJECT_SET_NOT_FOUND", f"本地项目集不存在: {team_id}/{project_set_id}")
    return {"deleted": True, "id": project_set_id, "message": "删除成功"}


@router.get("/teams/{team_id}/project-sets/{project_set_id}/settings")
def get_local_project_set_settings(
    team_id: str,
    project_set_id: str,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """项目集设置 · 默认目标语言（task-295 按项目集 id 存 local_project_set 行）。"""
    _require_set(db, team_id, project_set_id)
    return _local_project_set_settings_payload(db, project_set_id)


@router.put("/teams/{team_id}/project-sets/{project_set_id}/settings")
def put_local_project_set_settings(
    team_id: str,
    project_set_id: str,
    payload: ProjectSetLangDefaultsIn,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """设置指定项目集默认目标语言（`[]` = 清除本层设置 → 回落客户端默认）。"""
    _require_set(db, team_id, project_set_id)
    deduped: list[str] = []
    for raw in payload.default_target_languages:
        code = (raw or "").strip()
        if not code:
            continue
        _require_known_language(db, code, field="default_target_languages")
        if code not in deduped:
            deduped.append(code)
    _lps().set_default_languages(db, project_set_id, deduped)
    result = _local_project_set_settings_payload(db, project_set_id)
    result["message"] = "修改成功"
    return result


class LocalProjectSetCreateIn(BaseModel):
    """`POST /v1/teams/<tid>/project-sets`：新建本地项目集。"""

    name: str = Field(min_length=1, max_length=100)
    intro: str = Field(default="", max_length=1000)
    default_target_languages: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 客户端默认翻译语言（round9 / task-74）
#
# 用户：「llm模型页面上方 增加翻译设置 界面 主要设置 客户端默认原文和目标语言
#       （项目集设置中的继承站点设置应该修改为继承客户端设置）」
#       「站点语言设置（客户端界面）补充 繁中」
#
# GET  /local/v1/client/translation-defaults
#   → {"source_language","target_languages","customized","defaults":{...}}
# PUT  /local/v1/client/translation-defaults
#   body {"source_language","target_languages"} → 同 GET + message
# 存储：workspace_meta `client_translation_defaults`（见 client_translation_defaults.py）。
# 未保存时返回内建默认（原文 ja / 目标 zh-CN + zh-TW，含繁中），customized=false。
# 校验：未知语言 422 LANGUAGE_INVALID；目标语言至少一个（去重保序）；
#       源语言不得与目标语言相同 422 TRANSLATION_DEFAULTS_INVALID。
# ---------------------------------------------------------------------------
class ClientTranslationDefaultsIn(BaseModel):
    """`PUT /local/v1/client/translation-defaults`：客户端默认原文 + 目标语言。"""

    source_language: str | None = None
    target_languages: list[str] | None = None


@router.get("/client/translation-defaults")
def get_client_translation_defaults(db: Database = Depends(get_db)) -> dict[str, Any]:
    """读取客户端默认翻译语言（未保存 → 内建默认，含繁中）。"""
    return client_defaults.get_client_translation_defaults(db)


@router.put("/client/translation-defaults")
def put_client_translation_defaults(
    payload: ClientTranslationDefaultsIn,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """保存客户端默认翻译语言（校验后写 workspace_meta；返回同 GET + message）。"""
    known = _known_language_codes(db)
    allowed = " / ".join(known)

    raw_source = payload.source_language
    source = raw_source.strip() if isinstance(raw_source, str) else ""
    if not source:
        raise ApiError(
            422,
            "TRANSLATION_DEFAULTS_INVALID",
            "请选择客户端默认原文语言（source_language）",
            field="source_language",
        )
    if source not in known:
        raise ApiError(
            422,
            "LANGUAGE_INVALID",
            f"不支持的原文语言 {source!r}（可选：{allowed}）",
            field="source_language",
            allowed=known,
        )

    if payload.target_languages is None:
        raise ApiError(
            422,
            "TRANSLATION_DEFAULTS_INVALID",
            "请至少选择一个客户端默认目标语言（target_languages）",
            field="target_languages",
        )
    targets: list[str] = []
    for raw in payload.target_languages:
        code = str(raw).strip() if isinstance(raw, str) else ""
        if not code:
            continue
        if code not in known:
            raise ApiError(
                422,
                "LANGUAGE_INVALID",
                f"不支持的目标语言 {code!r}（可选：{allowed}）",
                field="target_languages",
                allowed=known,
            )
        if code not in targets:
            targets.append(code)
    if not targets:
        raise ApiError(
            422,
            "TRANSLATION_DEFAULTS_INVALID",
            "请至少选择一个客户端默认目标语言",
            field="target_languages",
        )
    if source in targets:
        raise ApiError(
            422,
            "TRANSLATION_DEFAULTS_INVALID",
            f"默认原文语言 {source!r} 不能同时作为目标语言，请取消其中一个后再保存",
            field="target_languages",
            source_language=source,
            target_languages=targets,
        )

    result = client_defaults.save_client_translation_defaults(db, source, targets)
    result["message"] = "保存成功"
    return result
