"""上传编排：把本地项目**收敛地**搬到服务端（断点续传 / 幂等 / 可回滚）。

完整链路（`离线工作区与上传同步.md` §3.2，顺序写死）：

    0 precheck   读服务端生效策略（storage-prefs / upload-policy）做与网页 upload_guard
                 同口径的预检；超限在建壳/传输之前硬阻断（task-188）
    1 session    POST /v1/import/sessions（upid 幂等）→ session_id + project_id
    2 targets    会话已按 target_languages 建好；这里只读回 target_id 做映射
    3 files      POST /v1/projects/<pid>/files（一次一页，带 X-MoeFlow-Import；最多 3 页有界并发）
    4 chapters   POST /v1/projects/<pid>/chapters（首个文件锚点）
    5 sources    POST /v1/files/<fid>/sources:batch（一次 ≤500 条，rank + vertices 一步到位）
    7 translations POST /v1/files/<fid>/translations:batch（按目标语言，一次 ≤500 条）
    9 seal       POST /v1/import/sessions/<sid>/seal
    10 finish    本地 project.mode = mirrored + dirty 清零

三条保证怎么落地：

* **断点续传**：每完成一个最小组装单元（一页文件 / 一页的框 / 一页一语言译文）
  立刻写 `upload_journal.json`。重跑时 `done` 的项**直接跳过**——这是"不重复上传"
  的唯一依据。`running` 的项是"上次死在半路"，先 probe 再决定（章节查列表、
  框查该页原文并先清空）；文件/译文按服务端自然键重放是幂等的（同名图片覆盖、
  译文 upsert），所以直接重做即可。
* **幂等**：`upid` 是客户端生成的 ULID，存在 `workspace_meta`，跨进程/跨日志丢失
  都复用它 → `POST /v1/import/sessions` 重复调用返回**同一个会话、同一个项目**；
  日志整个丢了也只是重传，服务端每个自然键至多一份。
* **失败可回滚**：任何阶段失败都把 `state=failed` + 出错阶段/对象写进日志；
  `:rollback` 先调 `import:rollback` 预演拿 `plan_hash`/`confirm_token`，再显式
  `dry_run=false` 执行；成功后本地**解绑**（project.sid = NULL、mode 回 local_only），
  并清掉 upid（服务端 upid 一次性，回滚后必须换新）。

已知服务端缺口（如实记录，不伪造成"已支持"）：
1. `machine` / `box_source` / `confidence` 只在模型层，接口层未开 → 这三个字段
   **传不上去**（本地仍保留，等后端开接口）。
2. 批量创建原文**没有自然键/不是幂等**：请求超时（服务端已落库、响应丢了）后盲重试
   会重复建框。因此只有"上次死在半路"（journal 项 `running`）或"复用了已有导入会话"
   （`created=false`，如日志丢失后的重放）才先清空该页再重建；首次上传的 `pending`
   页远端必为空，不做无谓的 list + delete（老版本每页都清）。
3. 旧服务端若没有批量接口，回退到逐条 `POST sources` + `PUT vertices` /
   `POST translations` + `PUT translations`；回退路径的 PUT 也带导入头（否则 guard_hash
   不更新，第二次写同一页会 10305、回滚被 DIRTY_PAGE 拦住）。回退路径清理用的列表
   接口看不到空内容原文，空内容残留的旧边界仍在（新服务端用骨架列表已覆盖）。
"""

from __future__ import annotations

import copy
import logging
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Callable

from ..db import Database, now_ms
from ..storage import EXT_CONTENT_TYPE, StorageManager
from .journal import (
    STATE_FAILED,
    STATE_ROLLED_BACK,
    STATE_RUNNING,
    STATE_SUCCEEDED,
    new_journal,
)
from .server import ServerClient, ServerError

__all__ = [
    "UploadOrchestrator",
    "LocalSnapshot",
    "PRECHECK_LIMITS",
    "UploadLimitBlocked",
    "evaluate_precheck",
    "brief_limit_message",
]

logger = logging.getLogger("moeflow_client.upload")

#: **兜底默认值**（`06 §7.13` / §7.9）。正常路径**不**用它们判定：
#: 预检读服务端生效策略（建壳前 `GET /v1/teams/<tid>/storage-prefs`，续传
#: `GET /v1/projects/<pid>/upload-policy`）。只有旧服务端缺字段时才回退到
#: 这三个值，并在 `precheck.policy.fallback_defaults=true` 里如实标注。
PRECHECK_LIMITS = {
    "max_pages": 250,
    "max_total_kb": 200 * 1024,  # 200 MiB
    "max_avg_kb": 1536,  # 1.5 MiB
}

#: `upload-policy.source` / storage-prefs 来源 → 中文
POLICY_SOURCE_TEXT = {
    "TEAM_OVERRIDE": "团队自定义",
    "SITE_DEFAULT": "站点默认",
    "FALLBACK": "内置默认",
    "LOCAL": "本地限制",
}


class UploadLimitBlocked(RuntimeError):
    """服务端生效策略预检未通过 —— 在**建壳/传输之前**硬阻断（与网页 upload_guard 同口径）。

    `blockers` 的每一项都带完整算数（limit / current / adding / expected），
    文案直接可显示；不是"传了才发现 403"。
    """

    def __init__(self, blockers: list[dict[str, Any]]):
        self.blockers = blockers
        message = "；".join(
            brief_limit_message(item) for item in blockers
        )
        super().__init__(message or "上传预检未通过")


def _kb_to_mb_text(kb: int) -> str:
    """与后端 `storage_policy._kb_to_mb_text` 同口径（1024 进制、去掉多余 0）。"""
    return f"{round(kb / 1024, 2):g} MB"


def brief_limit_message(blocker: dict[str, Any]) -> str:
    """界面用的短提示：「超过上传限制：<原因>」。

    详细算数留在 ``blocker["message"]``（tooltip / 日志 / 测试断言），界面只显示这一句。
    既接受预检 blocker（有 ``short``），也接受服务端 10203/10202/10110 归一化后的 dict。
    """
    short = blocker.get("short")
    if short:
        return str(short)
    code = str(blocker.get("code") or "")
    if code == "PAGE_LIMIT":
        return (
            f"超过上传限制：页数超限（上传后共 {blocker.get('expected')} 页，"
            f"上限 {blocker.get('limit')} 页）"
        )
    if code == "TOTAL_SIZE":
        limit_kb = int(blocker.get("limit_kb") or blocker.get("limit") or 0)
        expected_kb = int(blocker.get("expected_kb") or 0)
        return (
            f"超过上传限制：总大小超限（上传后 {_kb_to_mb_text(expected_kb)}，"
            f"上限 {blocker.get('limit_text') or _kb_to_mb_text(limit_kb)}）"
        )
    if code == "AVG_SIZE":
        limit_kb = int(blocker.get("limit_kb") or blocker.get("limit") or 0)
        avg_kb = int(blocker.get("avg_kb") or 0)
        return (
            f"超过上传限制：文件平均大小超限（上传后平均 {_kb_to_mb_text(avg_kb)}/页，"
            f"上限 {blocker.get('limit_text') or (_kb_to_mb_text(limit_kb) + ' / 页')}）"
        )
    return f"超过上传限制：{(blocker.get('message') or code or '未知原因')}"


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def policy_from_sources(
    prefs: dict[str, Any] | None, project_policy: dict[str, Any] | None = None
) -> dict[str, Any]:
    """把服务端两种「生效策略」响应归一成一份预检用 policy。

    * 新项目（尚未建壳）：`prefs = GET /v1/teams/<tid>/storage-prefs`，current=0；
    * 续传（已绑定 server project）：`project_policy = GET /v1/projects/<sid>/upload-policy`
      （带当前已上传页数/体积），prefs 只用来补 can_keep_files 等展示字段。
    """
    prefs = prefs or {}
    pp = project_policy or {}
    fallback = False
    max_pages = _int_or_none(pp.get("max_pages_per_project"))
    if max_pages is None:
        max_pages = _int_or_none(prefs.get("max_pages_per_project"))
    max_total = _int_or_none(pp.get("max_project_size_kb"))
    if max_total is None:
        max_total = _int_or_none(prefs.get("max_project_size_kb"))
    max_avg = _int_or_none(pp.get("max_avg_file_size_kb"))
    if max_avg is None:
        max_avg = _int_or_none(prefs.get("max_avg_file_size_kb"))
    if max_pages is None or max_total is None or max_avg is None:
        fallback = True
        max_pages = max_pages if max_pages is not None else PRECHECK_LIMITS["max_pages"]
        max_total = max_total if max_total is not None else PRECHECK_LIMITS["max_total_kb"]
        max_avg = max_avg if max_avg is not None else PRECHECK_LIMITS["max_avg_kb"]

    can_original = bool(pp.get("can_upload_original", prefs.get("can_upload_original")))
    team_original = bool(prefs.get("upload_original"))
    if project_policy is not None:
        # upload-policy 的 upload_original 已是「两级授权的与」的结果
        effective_original = bool(pp.get("upload_original"))
        current_count = _int_or_none(pp.get("project_image_count")) or 0
        current_kb = _int_or_none(pp.get("project_image_size_kb")) or 0
        current_bytes = _int_or_none(pp.get("project_image_bytes"))
        if current_bytes is None:
            current_bytes = current_kb * 1024
        source = str(pp.get("source") or ("FALLBACK" if fallback else "SITE_DEFAULT"))
    else:
        effective_original = bool(
            prefs.get("effective_upload_original", can_original and team_original)
        )
        current_count = 0
        current_kb = 0
        current_bytes = 0
        if fallback:
            source = "FALLBACK"
        else:
            source = "TEAM_OVERRIDE" if prefs.get("max_pages_source") == "team" else "SITE_DEFAULT"

    return {
        "max_pages_per_project": int(max_pages),
        "max_project_size_kb": int(max_total),
        "max_avg_file_size_kb": int(max_avg),
        # 两级授权都成立才生效（生效后只跳过体积两项；页数照查）
        "upload_original": effective_original,
        "can_upload_original": can_original,
        "upload_original_setting": team_original,
        "can_keep_files": bool(prefs.get("can_keep_files")),
        "keep_files_on_finish": bool(prefs.get("keep_files_on_finish")),
        "effective_keep_files_on_finish": bool(prefs.get("effective_keep_files_on_finish")),
        "project_image_count": current_count,
        "project_image_size_kb": current_kb,
        "project_image_bytes": current_bytes,
        "source": source,
        "fallback_defaults": fallback,
    }


def evaluate_precheck(
    snapshot: LocalSnapshot, adding: list[LocalFile], policy: dict[str, Any]
) -> dict[str, Any]:
    """按**服务端 `upload_guard.precheck_upload` 的同一套顺序/单位/取整**算预检。

    顺序写死：页数 →（原图豁免）→ 总大小 → 平均大小。
    `current_*` 是服务端已经有的（续传时来自 upload-policy），`adding_*` 是
    本次**尚未 done** 的页；`expected = current + adding`。数字全部来自同一
    公式，`blockers` 里给出 limit/current/adding/expected/exceeded 供 UI 直显。

    `adding == 0` 时不判 old data（旧项目不追溯）：只把当前用量如实摆出来，
    不因"上限后来调低"挡住收尾（与网页对已有文件不追溯一致）。
    """
    adding_count = len(adding)
    adding_bytes = sum(int(item.bytes or 0) for item in adding)
    # 与后端 `math.ceil(size / 1024)` 同口径（KB，零换算）
    adding_kb = sum((int(item.bytes or 0) + 1023) // 1024 for item in adding)
    current_count = int(policy.get("project_image_count") or 0)
    current_kb = int(policy.get("project_image_size_kb") or 0)
    current_bytes = int(policy.get("project_image_bytes") or current_kb * 1024)
    expected_count = current_count + adding_count
    expected_kb = current_kb + adding_kb
    avg_kb = expected_kb // expected_count if expected_count else 0
    max_pages = int(policy["max_pages_per_project"])
    max_total = int(policy["max_project_size_kb"])
    max_avg = int(policy["max_avg_file_size_kb"])
    effective_original = bool(policy.get("upload_original"))
    source_text = POLICY_SOURCE_TEXT.get(str(policy.get("source") or ""), str(policy.get("source") or "服务端"))
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    options: list[dict[str, Any]] = []

    if adding_count > 0:
        # ① 页数：永不豁免（原图授权也不跳）
        if expected_count > max_pages:
            short = (
                f"超过上传限制：页数超限（上传后共 {expected_count} 页，上限 {max_pages} 页）"
            )
            blockers.append(
                {
                    "code": "PAGE_LIMIT",
                    "short": short,
                    "limit": max_pages,
                    "current": current_count,
                    "adding": adding_count,
                    "expected": expected_count,
                    "exceeded": expected_count - max_pages,
                    "message": (
                        f"上传后项目共 {expected_count} 页（已上传 {current_count} + 本次 {adding_count}），"
                        f"超过上限 {max_pages} 页（{source_text}）；请删减页数后重新上传。"
                    ),
                }
            )
        # ② 原图授权生效 → 只跳过体积两项
        if not effective_original:
            # ③ 总大小（整批相加后一次判定；等于上限允许）
            if expected_kb > max_total:
                short = (
                    f"超过上传限制：总大小超限（上传后 {_kb_to_mb_text(expected_kb)}，"
                    f"上限 {_kb_to_mb_text(max_total)}）"
                )
                blockers.append(
                    {
                        "code": "TOTAL_SIZE",
                        "short": short,
                        "limit_kb": max_total,
                        "limit_text": _kb_to_mb_text(max_total),
                        "current_kb": current_kb,
                        "adding_kb": adding_kb,
                        "expected_kb": expected_kb,
                        "exceeded_kb": expected_kb - max_total,
                        "message": (
                            f"上传后项目总大小 {_kb_to_mb_text(expected_kb)}（{expected_kb} KB），"
                            f"超过上限 {_kb_to_mb_text(max_total)}（{max_total} KB；{source_text}）："
                            f"已上传 {_kb_to_mb_text(current_kb)}，本次 {_kb_to_mb_text(adding_kb)}。"
                            "请压缩图片后重新上传。"
                        ),
                    }
                )
            # ④ 平均大小：只看「上传后」整体平均，不判任何单张
            if expected_count > 0 and expected_kb > max_avg * expected_count:
                short = (
                    f"超过上传限制：文件平均大小超限（上传后平均 {_kb_to_mb_text(avg_kb)}/页，"
                    f"上限 {_kb_to_mb_text(max_avg)}/页）"
                )
                blockers.append(
                    {
                        "code": "AVG_SIZE",
                        "short": short,
                        "limit_kb": max_avg,
                        "limit_text": f"{_kb_to_mb_text(max_avg)} / 页",
                        "current_kb": current_kb,
                        "adding_kb": adding_kb,
                        "expected_kb": expected_kb,
                        "expected_count": expected_count,
                        "avg_kb": avg_kb,
                        "avg_text": _kb_to_mb_text(avg_kb),
                        "exceeded_kb": avg_kb - max_avg,
                        "message": (
                            f"上传后平均每页 {_kb_to_mb_text(avg_kb)}（{avg_kb} KB），"
                            f"超过上限 {_kb_to_mb_text(max_avg)}/页（{max_avg} KB/页；{source_text}）："
                            f"{expected_count} 页共 {_kb_to_mb_text(expected_kb)}（{expected_kb} KB）。"
                            "请压缩图片后重新上传。"
                        ),
                    }
                )
        else:
            size_would_exceed = expected_kb > max_total or (
                expected_count > 0 and expected_kb > max_avg * expected_count
            )
            if size_would_exceed:
                warnings.append(
                    {
                        "code": "ORIGINAL_EXEMPT",
                        "message": "团队已启用「上传原图」：总大小 / 平均大小两项豁免；页数上限仍生效。",
                    }
                )
    elif current_count > 0 or current_kb > 0:
        if current_count > max_pages or (not effective_original and (
            current_kb > max_total or (current_count > 0 and current_kb > max_avg * current_count)
        )):
            warnings.append(
                {
                    "code": "ALREADY_OVER_LIMIT",
                    "message": "当前已上传内容按现行上限已超限（历史数据不追溯）；本次没有新增页面。",
                }
            )

    if any(item["code"] == "PAGE_LIMIT" for item in blockers):
        options.append(
            {"code": "REDUCE_PAGES", "message": f"删减到 {max_pages} 页以内后重新上传。"}
        )
    if any(item["code"] in {"TOTAL_SIZE", "AVG_SIZE"} for item in blockers):
        options.append(
            {"code": "COMPRESS_AND_REIMPORT", "message": "压缩图片后重新上传（与网页上传提示一致）。"}
        )
        if not policy.get("can_upload_original"):
            options.append(
                {
                    "code": "REQUEST_ORIGINAL",
                    "message": "联系站点管理员为团队授予「上传原图」权限，并由团队管理员在团队设置中开启（仅跳过体积两项，页数仍限）。",
                }
            )
        else:
            options.append(
                {
                    "code": "ENABLE_ORIGINAL",
                    "message": "团队尚未开启「上传原图」自选开关：请团队管理员在团队设置中开启后重试（仅跳过体积两项，页数仍限）。",
                }
            )

    return {
        "ok": not blockers,
        "blocked": bool(blockers),
        # 已不是「只告知」：超限会在建壳/传输前硬阻断（与网页同口径）
        "advisory": False,
        "pages": adding_count,
        "pages_done": max(len(snapshot.files) - adding_count, 0),
        "pages_current": current_count,
        "pages_expected": expected_count,
        "bytes_total": adding_bytes,
        "bytes_current": current_bytes,
        "bytes_expected": current_bytes + adding_bytes,
        "adding_kb": adding_kb,
        "current_kb": current_kb,
        "total_kb": expected_kb,
        "avg_kb": avg_kb,
        "limits": {
            "max_pages": max_pages,
            "max_total_kb": max_total,
            "max_avg_kb": max_avg,
            "upload_original": effective_original,
            "can_upload_original": bool(policy.get("can_upload_original")),
            "upload_original_setting": bool(policy.get("upload_original_setting")),
            "can_keep_files": bool(policy.get("can_keep_files")),
            "effective_keep_files_on_finish": bool(policy.get("effective_keep_files_on_finish")),
        },
        "policy": policy,
        "blockers": blockers,
        "warnings": warnings,
        "options": options,
        "note": (
            "按服务端生效上传策略预检（与网页 upload_guard 同一口径：页数 → 原图豁免 → 总大小 → 平均）。"
            "最终判定以服务端 precheck_upload 为准。"
        ),
    }

FILE_TYPE_IMAGE = 2
UPID_META_KEY = "upload_upid:{}"

#: 批量接口单次条数上限（与 backend-v1 `BATCH_SOURCE_LIMIT` / `BATCH_TRANSLATION_LIMIT` 对齐）
BATCH_SOURCE_LIMIT = 500
BATCH_TRANSLATION_LIMIT = 500

#: 逐页图片上传的有界并发上限（连接复用 + 失败后不再派发新页；journal 写入加锁）
FILE_UPLOAD_CONCURRENCY = 3


@dataclass
class LocalFile:
    fid: str
    name: str
    sha256: str
    ext: str
    content_type: str
    bytes: int
    order: int


@dataclass
class LocalBox:
    slid: str
    rank: int
    content: str
    x: float
    y: float
    position_type: int
    vertices: list[float]


@dataclass
class LocalSnapshot:
    pid: str
    name: str
    intro: str
    source_language: str
    target_languages: list[str]
    files: list[LocalFile] = field(default_factory=list)
    boxes: dict[str, list[LocalBox]] = field(default_factory=dict)
    #: (fid, language) → [(slid, content, proofread_content, selected)]（task-298 增加校对/选定；兼容旧的 2-tuple）
    translations: dict[tuple[str, str], list[tuple[Any, ...]]] = field(default_factory=dict)
    # -- task-286：字体同步（本地 → 团队字体库 / 替换方案 / 逐框选择 / 原文字体清单）--
    #: 本地 `font_identity` 行（dict；原始 JSON 列原样保留，编排器按需解析）
    font_identities: list[dict[str, Any]] = field(default_factory=list)
    #: 本地 `font_kana_pair` 行（假名 family → 配套汉字 family）
    font_kana_pairs: list[dict[str, Any]] = field(default_factory=list)
    #: 本地 `font_scheme` 行（团队级 project_set_id='' + 项目集级）
    font_schemes: list[dict[str, Any]] = field(default_factory=list)
    #: 本地 `typeset_font` 行（项目实际生效的逐框逐语言字体选择）
    typeset_fonts: list[dict[str, Any]] = field(default_factory=list)
    #: task-298：本地章节行（按锚点页序；每个 dict 含 chapter_id/type/seq/custom_name/start_file_id/…）
    chapters: list[dict[str, Any]] = field(default_factory=list)
    #: task-298：fid → 页序（用于按页序排章节）
    file_order_by_fid: dict[str, int] = field(default_factory=dict)
    #: 本地项目绑定的团队 / 项目集（旧数据可为 None）
    team_sid: str | None = None
    project_set_sid: str | None = None
    #: 本地 workspace_meta.font_directory_v2（**仅本机目录配置，绝不上传**）
    local_font_directory: Any = None

    @property
    def has_font_data(self) -> bool:
        """是否有任何需要同步的字体数据（无数据 → fonts 阶段直接跳过）。"""
        return bool(
            self.font_identities
            or self.font_kana_pairs
            or self.font_schemes
            or self.typeset_fonts
        )

    @property
    def files_by_id(self) -> dict[str, LocalFile]:
        return {f.fid: f for f in self.files}

    @property
    def total_bytes(self) -> int:
        return sum(f.bytes for f in self.files)


def _json_list(raw: str | None) -> list[str]:
    import json  # noqa: PLC0415 - 仅此处需要

    try:
        parsed = json.loads(raw or "[]")
    except json.JSONDecodeError:  # pragma: no cover
        return []
    return [str(x) for x in parsed] if isinstance(parsed, list) else []


def _vertices(raw: str | None) -> list[float]:
    from ..models import vertices_from_json  # noqa: PLC0415 - 避免循环依赖

    return vertices_from_json(raw)


class UploadOrchestrator:
    """一次上传 = 一个后台线程跑一次 `run()`；可重入（失败后再跑即续传）。"""

    def __init__(
        self,
        *,
        db: Database,
        storage: StorageManager,
        client: ServerClient,
        save: Callable[[dict[str, Any]], None],
        now_fn: Callable[[], int] = now_ms,
    ):
        self.db = db
        self.storage = storage
        self.client = client
        self._save = save
        self._now = now_fn
        #: 逐页图片并发上传时保护 journal 字典的修改/序列化（`_save` 本身另有文件锁）
        self._journal_lock = threading.RLock()
        #: task-291：手动修改上推管理器（由 UploadManager 注入；None = 旧用法）
        self.manual_sync: Any = None
        #: task-298：本轮 fonts 计划用的目标项目集（journal.dest.project_set_id；本地 project_set_sid 为空时兜底）
        self._font_dest_psid: str | None = None

    # ------------------------------------------------------------------
    # 快照（本地权威数据 → 上传所需的最小视图）
    # ------------------------------------------------------------------
    def load_snapshot(self, pid: str) -> LocalSnapshot:
        project = self.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
        if project is None:
            raise RuntimeError(f"本地项目不存在: {pid}")
        snapshot = LocalSnapshot(
            pid=pid,
            name=project["name"],
            intro=project["intro"] or "",
            source_language=project["source_language"],
            target_languages=_json_list(project["target_languages_json"]),
        )
        file_rows = self.db.query_all(
            "SELECT f.fid, f.name, f.sha256, f.content_type, f.page_rank, io.ext, io.bytes "
            "FROM file f LEFT JOIN image_object io ON io.sha256 = f.sha256 "
            "WHERE f.pid = ? AND f.type = ? "
            "ORDER BY COALESCE(f.page_rank, 2147483647), f.sort_name, f.name",
            (pid, FILE_TYPE_IMAGE),
        )
        for index, row in enumerate(file_rows):
            if not row["sha256"] or not row["ext"]:  # pragma: no cover - P0 导入必然有原图
                raise RuntimeError(f"本地文件缺少原图，无法上传: {row['name']}")
            snapshot.files.append(
                LocalFile(
                    fid=row["fid"],
                    name=row["name"],
                    sha256=row["sha256"],
                    ext=str(row["ext"]),
                    content_type=row["content_type"] or EXT_CONTENT_TYPE.get(str(row["ext"]), "application/octet-stream"),
                    bytes=int(row["bytes"] or 0),
                    order=index,
                )
            )
        source_rows = self.db.query_all(
            "SELECT s.* FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ? ORDER BY s.fid, s.rank",
            (pid,),
        )
        for row in source_rows:
            snapshot.boxes.setdefault(row["fid"], []).append(
                LocalBox(
                    slid=row["slid"],
                    rank=int(row["rank"]),
                    content=row["content"] or "",
                    x=float(row["x"]),
                    y=float(row["y"]),
                    position_type=int(row["position_type"]),
                    vertices=_vertices(row["vertices_json"]),
                )
            )
        translation_rows = self.db.query_all(
            "SELECT t.slid, t.target_language, t.content, t.proofread_content, t.selected, f.fid AS fid FROM translation t "
            "JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid WHERE f.pid = ? ORDER BY f.fid, t.slid",
            (pid,),
        )
        for row in translation_rows:
            key = (row["fid"], row["target_language"])
            snapshot.translations.setdefault(key, []).append(
                (row["slid"], row["content"] or "", row["proofread_content"] or "", 1 if row["selected"] else 0)
            )
        # 章节（task-298）：本地 chapter 全量（按锚点在图片页序里的位置排，其次 seq）
        snapshot.chapters = self._safe_chapter_rows(pid)
        snapshot.file_order_by_fid = {f.fid: f.order for f in snapshot.files}
        # -- task-286：字体数据（表可能不存在于极老库 → 容错为空）---------------
        snapshot.team_sid = str(project["team_sid"] or "") or None
        snapshot.project_set_sid = str(project["project_set_sid"] or "") or None
        snapshot.font_identities = self._safe_font_rows(
            "SELECT * FROM font_identity WHERE team_id = 'local-team' ORDER BY kind, family_key, weight_key, fiid"
        )
        snapshot.font_kana_pairs = self._safe_font_rows(
            "SELECT * FROM font_kana_pair WHERE team_id = 'local-team' ORDER BY kana_family_key"
        )
        snapshot.font_schemes = self._safe_font_rows(
            "SELECT * FROM font_scheme WHERE team_id = 'local-team' ORDER BY project_set_id, is_default DESC, fschid"
        )
        snapshot.typeset_fonts = self._safe_font_rows(
            "SELECT tf.* FROM typeset_font tf "
            "JOIN source s ON s.slid = tf.slid JOIN file f ON f.fid = s.fid "
            "WHERE f.pid = ? ORDER BY tf.target_language, f.fid, s.rank, tf.tlfid",
            (pid,),
        )
        snapshot.local_font_directory = self.db.get_meta("font_directory_v2")
        return snapshot

    def _safe_chapter_rows(self, pid: str) -> list[dict[str, Any]]:
        """task-298：读本地章节（表可能不存在 → 空列表）。按锚点页序（与 v1compat._chapter_windows 同口径）。"""
        try:
            rows = self.db.query_all("SELECT * FROM chapter WHERE project_id = ?", (pid,))
            if not rows:
                return []
            images = self.db.query_all(
                "SELECT fid FROM file WHERE pid = ? AND type = ? ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
                (pid, FILE_TYPE_IMAGE),
            )
        except Exception:  # noqa: BLE001 - 缺表/旧库按无章节
            return []
        index_of = {str(r["fid"]): i for i, r in enumerate(images)}
        ordered = sorted(
            rows,
            key=lambda r: (
                index_of.get(str(r["start_file_id"]), len(images)),
                int(r["seq"] or 0),
                int(r["create_time"] or 0),
                str(r["chapter_id"]),
            ),
        )
        return [dict(r) for r in ordered]

    def _safe_font_rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        """字体表可能不存在于极老库 / 部分夹具 → 读失败按「无字体数据」处理（不阻断上传）。"""
        try:
            return [dict(row) for row in self.db.query_all(sql, params)]
        except Exception:  # noqa: BLE001 - 缺表/缺列都按无数据处理
            logger.debug("字体数据读取失败，按无字体数据处理", exc_info=True)
            return []

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    def run(self, journal: dict[str, Any]) -> dict[str, Any]:
        journal["attempts"] = int(journal.get("attempts") or 0) + 1
        journal["state"] = STATE_RUNNING
        journal["last_error"] = None
        journal["stage"] = "precheck"
        self._save(journal)

        stage = "precheck"
        try:
            snapshot = self.load_snapshot(str(journal["pid"]))
            self._init_items(journal, snapshot)
            self._stage_precheck(journal, snapshot)
            if journal["precheck"].get("blocked"):
                raise UploadLimitBlocked(list(journal["precheck"].get("blockers") or []))
            stage = "session"
            self._stage_session(journal, snapshot)
            if journal["server"].get("sealed"):
                # 上次已封存（崩溃在写完日志之前）：剩下内容项在服务端已写完，直接收尾；
                # 字体阶段可能还没写（崩溃在 fonts 与 seal 之间）→ 字体接口不走导入会话、不受封存限制，补写。
                font_block = journal.get("fonts")
                fonts_finished = isinstance(font_block, dict) and (
                    font_block.get("skipped") == "no_font_data" and not snapshot.has_font_data
                    or font_block.get("state") == "done" and not font_block.get("stale")
                )
                if not fonts_finished:
                    stage = "fonts"
                    self._stage_fonts(journal, snapshot)
                self._mark_all_done(journal)
                self._finish_local(journal, snapshot)
                journal["state"] = STATE_SUCCEEDED
                journal["stage"] = "finish"
                self._recompute_progress(journal)
                self._save(journal)
                return journal
            stage = "files"
            self._stage_files(journal, snapshot)
            stage = "chapters"
            self._stage_chapters(journal, snapshot)
            stage = "sources"
            self._stage_sources(journal, snapshot)
            stage = "translations"
            self._stage_translations(journal, snapshot)
            stage = "fonts"
            self._stage_fonts(journal, snapshot)
            stage = "seal"
            self._stage_seal(journal)
            stage = "finish"
            self._finish_local(journal, snapshot)
            journal["state"] = STATE_SUCCEEDED
            journal["stage"] = "finish"
            self._recompute_progress(journal)
            self._save(journal)
            self._notify_upload_finished(str(journal["pid"]))
            logger.info("上传完成 pid=%s upid=%s files=%d", journal["pid"], journal["upid"], len(snapshot.files))
            return journal
        except UploadLimitBlocked as exc:
            # 服务端生效策略预检未通过：在建壳 / 传输之前阻断，错误里带完整算数
            self._fail(
                journal,
                "precheck",
                {
                    "status": 403,
                    "code": "UPLOAD_LIMIT_BLOCKED",
                    "message": str(exc),
                    "retryable": False,
                    "blockers": exc.blockers,
                },
            )
            raise
        except ServerError as exc:
            self._fail(journal, stage, exc.as_dict())
            raise
        except Exception as exc:  # noqa: BLE001 - 线程必须把任何异常落到日志里
            logger.exception("上传失败 pid=%s stage=%s", journal.get("pid"), stage)
            self._fail(
                journal,
                stage,
                {"status": 0, "code": type(exc).__name__, "message": str(exc), "retryable": True},
            )
            raise

    # ------------------------------------------------------------------
    # 0. precheck（读服务端生效策略；超限硬阻断，与网页 upload_guard 同口径）
    # ------------------------------------------------------------------
    def _stage_precheck(self, journal: dict[str, Any], snapshot: LocalSnapshot) -> None:
        """预检：建壳前读 `storage-prefs`；续传时读 `upload-policy` 的当前用量。

        `current` = 服务端已经有的页数/体积；`adding` = 本次 journal 里还没
        `done` 的页（done 的已在远端，不再计入 adding）。判定公式与后端
        `services/upload_guard.py::precheck_upload` 一致（页数 → 原图豁免 →
        总大小 → 平均）；超限由 `run()` 在建壳 / 传输前抛 `UploadLimitBlocked`。
        """
        journal["stage"] = "precheck"
        self._resolve_destination(journal, snapshot)
        dest = journal["dest"]
        server = journal["server"]
        team_id = str(dest.get("team_id") or "")
        server_project = server.get("project_id")
        prefs = self.client.get_team_storage_prefs(team_id)
        project_policy: dict[str, Any] | None = None
        if server_project:
            project_policy = self.client.get_project_upload_policy(str(server_project))
        policy = policy_from_sources(prefs, project_policy)
        adding = self._adding_files(journal, snapshot)
        precheck = evaluate_precheck(snapshot, adding, policy)
        precheck.update(
            {
                "checked_at": self._now(),
                "team_id": team_id,
                "project_set_id": dest.get("project_set_id"),
                "server_project_id": server_project,
                "files_done": len(snapshot.files) - len(adding),
            }
        )
        journal["precheck"] = precheck
        self._save(journal)

    @staticmethod
    def _adding_files(journal: dict[str, Any], snapshot: LocalSnapshot) -> list[LocalFile]:
        """本次真正还要上传的页 = journal 里未 `done` 的（无 journal 则全部）。"""
        states = journal.get("files") or {}
        return [
            local
            for local in snapshot.files
            if str((states.get(local.fid) or {}).get("state") or "pending") != "done"
        ]

    def _resolve_destination(self, journal: dict[str, Any], snapshot: LocalSnapshot) -> None:
        """缺省团队 / 项目集：取账号下第一个团队（优先 default）与其默认项目集。"""
        dest = journal["dest"]
        changed = False
        if not dest.get("team_id"):
            teams = self.client.list_teams()
            if not teams:
                raise RuntimeError("当前账号没有任何团队，无法创建导入会话")
            chosen_team = next((team for team in teams if team.get("default")), teams[0])
            dest["team_id"] = str(chosen_team["id"])
            changed = True
        if not dest.get("project_set_id"):
            project_sets = self.client.list_project_sets(str(dest["team_id"]))
            chosen = next(
                (item for item in project_sets if item.get("default")),
                project_sets[0] if project_sets else None,
            )
            if chosen is None:
                raise RuntimeError(f"团队 {dest['team_id']} 下没有项目集，无法创建导入会话")
            dest["project_set_id"] = str(chosen["id"])
            changed = True
        if changed:
            self._save(journal)

    # ------------------------------------------------------------------
    # 预检 API 用：不改真实 journal（深拷贝后算），返回 precheck 对象
    # ------------------------------------------------------------------
    def preflight(
        self,
        pid: str,
        dest: dict[str, Any] | None = None,
        *,
        existing_journal: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        snapshot = self.load_snapshot(pid)
        if existing_journal is not None:
            journal = copy.deepcopy(existing_journal)
            journal["precheck"] = {}
            merged = dict(journal.get("dest") or {})
            for key, value in (dest or {}).items():
                if value not in (None, "", []):
                    merged[key] = value
            journal["dest"] = merged
            if journal.get("state") == STATE_ROLLED_BACK:
                journal["server"] = {"session_id": None, "project_id": None, "sealed": False}
                # 回滚后服务端项目已删：旧的 done 状态不再成立 → 重新上传要按全部页算
                journal["files"] = {}
                journal["sources"] = {}
                journal["translations"] = {}
                journal["chapters"] = {}
                journal["fonts"] = {"state": "pending", "error": None}
        else:
            journal = new_journal(
                upid="up_preflight", pid=pid, dest=dict(dest or {}), now_ms=self._now()
            )
            journal["server"] = {"session_id": None, "project_id": None, "sealed": False}
        self._init_items(journal, snapshot)
        self._stage_precheck(journal, snapshot)
        return journal["precheck"]

    # ------------------------------------------------------------------
    # 1. session（upid 幂等；崩溃恢复 GET ?upid=）
    # ------------------------------------------------------------------
    def _stage_session(self, journal: dict[str, Any], snapshot: LocalSnapshot) -> None:
        journal["stage"] = "session"
        server = journal["server"]
        if server.get("session_id") and server.get("project_id"):
            self._bind_server_project(str(journal["pid"]), str(server["project_id"]))
            self._save(journal)
            return

        dest = journal["dest"]
        self._resolve_destination(journal, snapshot)

        payload: dict[str, Any] = {
            "upid": journal["upid"],
            "team_id": str(dest["team_id"]),
            "project_set_id": str(dest["project_set_id"]),
            "name": dest.get("name") or snapshot.name,
            "fingerprint": self._fingerprint(snapshot),
            "source_language": dest.get("source_language") or snapshot.source_language,
            "target_languages": dest.get("target_languages") or snapshot.target_languages,
        }
        response = self.client.create_import_session(payload)
        session_id = response.get("session_id") or (response.get("session") or {}).get("id")
        project_id = response.get("project_id") or (response.get("project") or {}).get("id")
        if not session_id or not project_id:
            raise ServerError(200, "UNEXPECTED_SHAPE", f"创建导入会话返回缺少 id: {response}")
        server["session_id"] = str(session_id)
        server["project_id"] = str(project_id)
        server["created"] = bool(response.get("created"))
        state = (response.get("session") or {}).get("state")
        server["sealed"] = str(state or "").upper() == "SEALED"
        self._bind_server_project(str(journal["pid"]), str(project_id))
        self._save(journal)

    def _bind_server_project(self, pid: str, server_project_id: str) -> None:
        """把服务端项目 id 回填到 `project.sid`（镜像层的映射；mode 等 seal 后再改）。"""
        ts = self._now()
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE project SET sid = ?, updated_at = ? WHERE pid = ?",
                (server_project_id, ts, pid),
            )

    # ------------------------------------------------------------------
    # 3. files（同名覆盖 = 服务端自然键幂等；journal done = 不重传）
    # ------------------------------------------------------------------
    def _stage_files(self, journal: dict[str, Any], snapshot: LocalSnapshot) -> None:
        journal["stage"] = "files"
        server_project = str(journal["server"]["project_id"])
        session_id = str(journal["server"]["session_id"])
        pending = [
            local
            for local in snapshot.files
            if str((journal["files"].get(local.fid) or {}).get("state") or "pending") != "done"
        ]
        if not pending:
            return
        workers = min(FILE_UPLOAD_CONCURRENCY, len(pending))
        if workers <= 1:
            for local in pending:
                self._upload_one_file(journal, local, server_project, session_id)
            return

        # 有界窗口并发：最多 workers 页同时在飞；任何一页失败后不再派发新页，
        # 但在飞的页让它跑完并如实落 journal（已成功的页重试时跳过，不重复上传）。
        failure: list[BaseException] = []
        stop = threading.Event()
        iterator = iter(pending)
        exhausted = False
        in_flight: dict[Any, LocalFile] = {}
        with ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="moeflow-upload-file"
        ) as pool:

            def _submit_next() -> None:
                nonlocal exhausted
                if stop.is_set() or exhausted:
                    return
                local = next(iterator, None)
                if local is None:
                    exhausted = True
                    return
                future = pool.submit(
                    self._upload_one_file, journal, local, server_project, session_id
                )
                in_flight[future] = local

            for _ in range(workers):
                _submit_next()
            while in_flight:
                done, _ = wait(list(in_flight), return_when=FIRST_COMPLETED)
                for future in done:
                    in_flight.pop(future, None)
                    exc = future.exception()
                    if exc is not None and not failure:
                        failure.append(exc)
                        stop.set()
                while len(in_flight) < workers and not stop.is_set() and not exhausted:
                    _submit_next()
        if failure:
            raise failure[0]

    def _upload_one_file(
        self,
        journal: dict[str, Any],
        local: LocalFile,
        server_project: str,
        session_id: str,
    ) -> None:
        item = journal["files"].setdefault(local.fid, {"name": local.name, "state": "pending"})
        if item.get("state") == "done":
            return
        with self._journal_lock:
            item["state"] = "running"
            item["error"] = None
            self._save(journal)
        data = self.storage.read_image(local.sha256, local.ext)
        response = self.client.upload_file(
            server_project,
            name=local.name,
            content=data,
            content_type=local.content_type,
            session_id=session_id,
        )
        server_fid = response.get("id")
        if not server_fid:
            raise ServerError(200, "UNEXPECTED_SHAPE", f"上传 {local.name} 后没有拿到文件 id: {response}")
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE file SET sid = ?, updated_at = ? WHERE fid = ?",
                (server_fid, self._now(), local.fid),
            )
        with self._journal_lock:
            item["state"] = "done"
            item["server_fid"] = str(server_fid)
            item["overwrite"] = bool(response.get("upload_overwrite"))
            self._recompute_progress(journal)
            self._save(journal)

    # ------------------------------------------------------------------
    # 4. chapters（默认章节锚在首页；probe 防重复建）
    # ------------------------------------------------------------------
    def _stage_chapters(self, journal: dict[str, Any], snapshot: LocalSnapshot) -> None:
        """task-298：按本地 chapter 顺序逐个创建（不再只建 1 个默认章节）。

        journal["chapters"] = {key: {"state","server_id","name","start_file_id","probe"}}：
        * key = 本地 chapter_id（稳定，支持断点续传；旧日志的 "default" 兼容：若唯一/首页章节已 done 则视为已覆盖）。
        * start_file 映射：本地 start_file_id（fid）→ files 阶段回填的 server fid；
        * type / seq / custom_name 原样提交（AUTO 从 1 起由服务端自动编号，不传 seq 也可；这里传 type/name）。
        * probe：先 list_chapters 按 start_file 锚点找已存在的 → adopted，避免重复建（重试/崩溃恢复幂等）。
        * 本地没有章节（普通项目/老库）→ 建 1 个默认章节锚在首页（type=0），保持旧行为。
        * 本地章节锚点不在当前图片里/没有 server fid → 该项 skipped（不阻断上传）。
        """
        journal["stage"] = "chapters"
        chapters = journal["chapters"]
        server_project = str(journal["server"]["project_id"])
        session_id = str(journal["server"]["session_id"])
        local_ch = list(snapshot.chapters or [])
        if not snapshot.files:
            chapters.setdefault("default", {"state": "done", "skipped": "no_files"})
            self._save(journal)
            return
        server_fid_by_local = {fid: item.get("server_fid") for fid, item in journal["files"].items() if item.get("server_fid")}
        remote_chapters: list[dict[str, Any]] | None = None

        def _remote() -> list[dict[str, Any]]:
            nonlocal remote_chapters
            if remote_chapters is None:
                try:
                    remote_chapters = self.client.list_chapters(server_project)
                except Exception:  # noqa: BLE001 - probe 失败不阻断：直接按本地清单创建
                    remote_chapters = []
            return remote_chapters

        def _find_remote_by_anchor(server_fid: str) -> dict[str, Any] | None:
            for remote in _remote():
                sf = remote.get("start_file") or {}
                if str(sf.get("id") or "") == str(server_fid):
                    return remote
            return None

        if local_ch:
            # 旧日志兼容：如果旧版只建了 "default"（首页锚点 type=0）且现在本地多了章节 → 把它当「首页对应的本地章节已建」
            legacy = chapters.pop("default", None) if isinstance(chapters.get("default"), dict) else None
            if legacy and legacy.get("state") == "done":
                first_server_fid = str(server_fid_by_local.get(local_ch[0]["start_file_id"]) or "")
                if legacy.get("probe") == "adopted" or legacy.get("server_id"):
                    # 把 legacy 的 done 状态映射到首页对应章节的 key（若本地章节里存在同一锚点）
                    for ch in local_ch:
                        if str(server_fid_by_local.get(ch["start_file_id"]) or "") == first_server_fid or not first_server_fid:
                            target = chapters.setdefault(str(ch["chapter_id"]), dict(legacy))
                            target.setdefault("state", "done")
                            break
            # 清理本地已删除章节遗留的 journal 项（不影响其它）
            valid_keys = {str(ch["chapter_id"]) for ch in local_ch}
            for stale_key in [k for k, v in chapters.items() if k not in valid_keys and isinstance(v, dict) and v.get("state") != "done"]:
                chapters.pop(stale_key, None)
            for ch in local_ch:
                if not ch.get("chapter_id") or not ch.get("start_file_id"):
                    continue
                key = str(ch["chapter_id"])
                server_fid = str(server_fid_by_local.get(ch["start_file_id"]) or "")
                item = chapters.setdefault(
                    key,
                    {"state": "pending", "name": str(ch.get("custom_name") or ""), "start_file_id": ch.get("start_file_id"),
                     "type": int(ch.get("type") if ch.get("type") is not None else 0), "seq": int(ch.get("seq") or 0)},
                )
                item.setdefault("name", str(ch.get("custom_name") or ""))
                item.setdefault("start_file_id", ch.get("start_file_id"))
                item["type"] = int(ch.get("type") if ch.get("type") is not None else 0)
                item["seq"] = int(ch.get("seq") or 0)
                if item.get("state") == "done":
                    continue
                if not server_fid:
                    item.update({"state": "skipped", "skipped": "anchor_not_uploaded"})
                    self._save(journal)
                    continue
                item["state"] = "running"
                item.pop("error", None)
                self._save(journal)
                existing = _find_remote_by_anchor(server_fid)
                if existing is not None:
                    item.update({"state": "done", "server_id": str(existing.get("id")), "probe": "adopted"})
                    self._save(journal)
                    continue
                try:
                    response = self.client.create_chapter(
                        server_project,
                        start_file_id=server_fid,
                        chapter_type=int(ch.get("type") if ch.get("type") is not None else 0),
                        name=str(ch.get("custom_name") or "") or None,
                        session_id=session_id,
                    )
                except ServerError as exc:
                    # 章节类型唯一性等（409/400）：不阻断整包，记录该章节失败原因
                    item.update({"state": "failed", "error": str(exc), "status": exc.status_code})
                    self._save(journal)
                    continue
                item.update({"state": "done", "server_id": str(response.get("id"))})
                self._recompute_progress(journal)
                self._save(journal)
            self._recompute_progress(journal)
            self._save(journal)
            return

        # --- 无本地章节：默认 1 个首页锚点章节（type=0，旧行为） ---
        chapter = chapters.setdefault("default", {"state": "pending"})
        if chapter.get("state") == "done":
            return
        first = snapshot.files[0]
        first_server_fid = journal["files"][first.fid].get("server_fid")
        if not first_server_fid:  # pragma: no cover - files 阶段保证
            raise RuntimeError("首页还没有服务端 id，无法建章节")
        chapter["state"] = "running"
        self._save(journal)
        existing = _find_remote_by_anchor(str(first_server_fid))
        if existing is not None:
            chapter.update({"state": "done", "server_id": str(existing.get("id")), "probe": "adopted"})
            self._save(journal)
            return
        response = self.client.create_chapter(
            server_project,
            start_file_id=str(first_server_fid),
            chapter_type=0,
            session_id=session_id,
        )
        chapter.update({"state": "done", "server_id": str(response.get("id"))})
        self._recompute_progress(journal)
        self._save(journal)

    # ------------------------------------------------------------------
    # 5. sources（原文 + 框：批量一步到位；重试才清理远端半成品）
    # ------------------------------------------------------------------
    def _stage_sources(self, journal: dict[str, Any], snapshot: LocalSnapshot) -> None:
        journal["stage"] = "sources"
        server_project = str(journal["server"]["project_id"])
        session_id = str(journal["server"]["session_id"])
        # 目标语言映射只读一次并缓存进 journal：manual_sync / 字体阶段 / 旧服务端清理都用它。
        # （旧实现是每次 sources 阶段用 _probe_target_id 顺带取一次，效果相同。）
        self._target_ids(journal, server_project)
        # 复用已有导入会话（created=false，例如日志丢失后的重放）或旧日志没有 created
        # 字段时，远端可能有本页上次写下的原文；只有这种"可能已有"的情况才清理。
        # 首次新建会话（created=true）的 pending 页远端必为空 → 不做 list + delete。
        replay_risk = not bool(journal["server"].get("created"))
        for local in snapshot.files:
            boxes = snapshot.boxes.get(local.fid) or []
            item = journal["sources"].setdefault(local.fid, {"state": "pending", "count": len(boxes)})
            if item.get("state") == "done":
                continue
            if not boxes:
                item.update({"state": "done", "count": 0})
                self._save(journal)
                continue
            server_fid = journal["files"].get(local.fid, {}).get("server_fid")
            if not server_fid:  # pragma: no cover - files 阶段保证
                raise RuntimeError(f"页 {local.name} 没有服务端 id，无法上传框")
            needs_cleanup = item.get("state") == "running" or replay_risk
            item["state"] = "running"
            item["error"] = None
            self._save(journal)

            # 批量接口非幂等：上次死在半路（状态 running）时，服务端可能已经写入了
            # 整批或半批原文 → 先清掉该页全部原文（含空内容；骨架列表）再重建。
            # 首次上传 / 续传里尚未开始过的页（pending 且非重放）不做无谓清理。
            if needs_cleanup:
                self._clear_remote_sources(journal, str(server_fid), server_project, session_id)

            try:
                self._create_sources_batch(str(server_fid), boxes, session_id)
            except ServerError as exc:
                if exc.status_code in (404, 405):
                    # 旧服务端没有批量接口 → 回退逐条（语义与改造前一致）
                    self._create_sources_legacy(str(server_fid), boxes, session_id)
                else:
                    raise
            item.update({"state": "done", "count": len(boxes)})
            self._recompute_progress(journal)
            self._save(journal)

    def _create_sources_batch(self, server_fid: str, boxes: list[LocalBox], session_id: str) -> None:
        """`sources:batch` 分块建原文（≤500/批），按响应同序回填本地 `source.sid`。"""
        for chunk in self._chunks(list(boxes), BATCH_SOURCE_LIMIT):
            payload: list[dict[str, Any]] = []
            for box in chunk:
                entry: dict[str, Any] = {
                    "rank": int(box.rank),
                    "content": box.content,
                    "x": float(box.x),
                    "y": float(box.y),
                    "position_type": int(box.position_type),
                }
                if box.vertices:
                    entry["vertices"] = [float(v) for v in box.vertices]
                payload.append(entry)
            response = self.client.create_sources_batch(
                server_fid, sources=payload, session_id=session_id
            )
            returned = response.get("sources")
            if not isinstance(returned, list) or len(returned) != len(chunk):
                got = len(returned) if isinstance(returned, list) else type(returned).__name__
                raise ServerError(
                    200,
                    "UNEXPECTED_SHAPE",
                    f"批量创建原文返回条数不符: 期望 {len(chunk)}，得到 {got}",
                )
            now = self._now()
            with self.db.transaction() as conn:
                for box, created in zip(chunk, returned):
                    server_sid = created.get("id") if isinstance(created, dict) else None
                    if not server_sid:
                        raise ServerError(200, "UNEXPECTED_SHAPE", "批量创建原文返回缺少 id")
                    conn.execute(
                        "UPDATE source SET sid = ?, updated_at = ? WHERE slid = ?",
                        (str(server_sid), now, box.slid),
                    )

    def _create_sources_legacy(self, server_fid: str, boxes: list[LocalBox], session_id: str) -> None:
        """旧服务端回退：逐条 POST 建原文 + PUT 补 vertices（与改造前一致）。"""
        for box in boxes:
            created = self.client.create_source(
                server_fid,
                content=box.content,
                x=box.x,
                y=box.y,
                position_type=box.position_type,
                session_id=session_id,
            )
            server_sid = created.get("id")
            if not server_sid:
                raise ServerError(200, "UNEXPECTED_SHAPE", f"创建原文后没有 id: {created}")
            if box.vertices:
                # 框（归一化 8 浮点）在单条接口只能 PUT —— CreateImageSourceSchema 不暴露 vertices
                self.client.update_source_vertices(
                    str(server_sid), vertices=box.vertices, session_id=session_id
                )
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE source SET sid = ?, updated_at = ? WHERE slid = ?",
                    (str(server_sid), self._now(), box.slid),
                )

    def _clear_remote_sources(
        self, journal: dict[str, Any], server_fid: str, server_project: str, session_id: str
    ) -> None:
        """清空某页远端全部原文（重试/重放前用）。

        优先用不带 target_id 的骨架接口（`include_empty_content=true`）→ 连空内容原文
        一起列出来删掉；旧服务端不认这个形状时回退到带 target_id 的旧列表接口。
        """
        try:
            remotes = self.client.list_file_source_skeleton(server_fid)
        except ServerError as exc:
            if exc.status_code not in (400, 404, 405, 422):
                raise
            target_id = self._probe_target_id(journal, server_project)
            if not target_id:  # 旧服务端没有目标语言就无法列出原文；不冒险清理
                return
            remotes = self.client.list_file_sources(server_fid, target_id=target_id)
        for remote in remotes:
            remote_id = remote.get("id")
            if remote_id:
                self.client.delete_source(str(remote_id), session_id=session_id)

    # ------------------------------------------------------------------
    # 7. translations（按目标语言；批量 upsert + 校对/选定一步写入）
    # ------------------------------------------------------------------
    def _stage_translations(self, journal: dict[str, Any], snapshot: LocalSnapshot) -> None:
        """译文阶段（task-298 补齐校对/选定）：

        * 主路径：`POST /v1/files/<fid>/translations:batch`（按目标语言分组，≤500 条/批）。
          每条带 `source_id` + `content`；本地有校对/选定才带 `proofread_content` /
          `selected`（服务端缺省 = 不修改，与旧 PUT 只改传入字段一致）。
          一次请求同时写 content + 校对 + 选定，且带 `X-MoeFlow-Import` → 服务端
          写后重算 guard_hash（旧路径的 PUT 没带导入头，写第二页/回滚会被 10305 /
          DIRTY_PAGE 拦住）。
        * 响应按 `source_id` 回填本地 `translation.sid`；空内容被删/跳过（无 id）时清掉
          旧 sid 并记录 warning。
        * 旧服务端 404/405 → 回退逐条 POST + PUT（PUT 也带导入头，修掉 guard 问题）。
        """
        journal["stage"] = "translations"
        if not snapshot.translations:
            journal["translations"] = {}
            self._save(journal)
            return
        server_project = str(journal["server"]["project_id"])
        session_id = str(journal["server"]["session_id"])
        targets = self._target_ids(journal, server_project)
        for (fid, language), rows in sorted(snapshot.translations.items()):
            item = journal["translations"].setdefault(fid, {}).setdefault(
                language, {"state": "pending", "count": len(rows)}
            )
            if item.get("state") == "done":
                continue
            target_id = targets.get(language)
            if not target_id:
                item.update({"state": "failed", "error": f"服务端没有目标语言 {language} 的 target"})
                self._save(journal)
                raise RuntimeError(f"服务端项目没有目标语言 {language}（会话建壳时应已创建）")
            server_fid = journal["files"].get(fid, {}).get("server_fid")
            if not server_fid:
                file_row = self.db.query_one("SELECT sid FROM file WHERE fid = ?", (fid,))
                server_fid = file_row["sid"] if file_row else None
            if not server_fid:
                item.update({"state": "failed", "error": f"页 {fid} 没有服务端 id"})
                self._save(journal)
                raise RuntimeError(f"页 {fid} 没有服务端 id，无法上传译文")
            server_sid_by_slid = {
                str(row["slid"]): (str(row["sid"]) if row["sid"] else None)
                for row in self.db.query_all("SELECT slid, sid FROM source WHERE fid = ?", (fid,))
            }
            entries: list[dict[str, Any]] = []
            for row in rows:
                slid, content = row[0], row[1] if len(row) > 1 else ""
                proofread = str(row[2] or "") if len(row) > 2 else ""
                selected = bool(row[3]) if len(row) > 3 else False
                server_sid = server_sid_by_slid.get(str(slid))
                if not server_sid:
                    item.update({"state": "failed", "error": f"原文 {slid} 没有服务端 id"})
                    self._save(journal)
                    raise RuntimeError(f"原文 {slid} 没有服务端 id，无法上传译文")
                payload: dict[str, Any] = {"source_id": server_sid, "content": content}
                if proofread:
                    payload["proofread_content"] = proofread
                if selected:
                    payload["selected"] = True
                entries.append(
                    {
                        "slid": str(slid),
                        "server_sid": server_sid,
                        "content": content,
                        "proofread": proofread,
                        "selected": selected,
                        "payload": payload,
                    }
                )
            item["state"] = "running"
            item["error"] = None
            self._save(journal)
            try:
                self._create_translations_batch(
                    str(server_fid), target_id, language, entries, item, session_id
                )
            except ServerError as exc:
                if exc.status_code in (404, 405):
                    self._create_translations_legacy(
                        target_id, language, entries, item, session_id
                    )
                else:
                    raise
            item.update({"state": "done", "count": len(rows)})
            self._recompute_progress(journal)
            self._save(journal)

    def _create_translations_batch(
        self,
        server_fid: str,
        target_id: str,
        language: str,
        entries: list[dict[str, Any]],
        item: dict[str, Any],
        session_id: str,
    ) -> None:
        """`translations:batch` 分块 upsert（≤500/批），按 source_id 回填本地 `translation.sid`。"""
        proofread_updated = int(item.get("proofread_updated") or 0)
        for chunk in self._chunks(entries, BATCH_TRANSLATION_LIMIT):
            response = self.client.create_translations_batch(
                server_fid,
                target_id=target_id,
                translations=[entry["payload"] for entry in chunk],
                session_id=session_id,
            )
            returned = response.get("translations")
            if not isinstance(returned, list) or len(returned) != len(chunk):
                got = len(returned) if isinstance(returned, list) else type(returned).__name__
                raise ServerError(
                    200,
                    "UNEXPECTED_SHAPE",
                    f"批量上传译文返回条数不符: 期望 {len(chunk)}，得到 {got}",
                )
            by_source = {
                str(result["source_id"]): result
                for result in returned
                if isinstance(result, dict) and result.get("source_id")
            }
            now = self._now()
            with self.db.transaction() as conn:
                for index, entry in enumerate(chunk):
                    result = by_source.get(entry["server_sid"])
                    if result is None:
                        result = returned[index] if isinstance(returned[index], dict) else {}
                    action = str(result.get("action") or "")
                    server_tlid = result.get("id")
                    if server_tlid:
                        conn.execute(
                            "UPDATE translation SET sid = ?, updated_at = ? "
                            "WHERE slid = ? AND target_language = ?",
                            (str(server_tlid), now, entry["slid"], language),
                        )
                        if entry["proofread"] or entry["selected"]:
                            proofread_updated += 1
                        continue
                    if entry["content"] != "":
                        raise ServerError(
                            200,
                            "UNEXPECTED_SHAPE",
                            f"批量上传译文缺少 id（action={action or '?'}）",
                        )
                    # 空内容 = 服务端删除（deleted）或无既有译文跳过（skipped）：本地不保留旧 sid
                    conn.execute(
                        "UPDATE translation SET sid = NULL, updated_at = ? "
                        "WHERE slid = ? AND target_language = ?",
                        (now, entry["slid"], language),
                    )
                    if entry["proofread"] or entry["selected"]:
                        item.setdefault("warnings", []).append(
                            f"校对/选定未能上传（服务端 {action or 'skipped'}）: {entry['slid']}@{language}"
                        )
        item["proofread_updated"] = proofread_updated

    def _create_translations_legacy(
        self,
        target_id: str,
        language: str,
        entries: list[dict[str, Any]],
        item: dict[str, Any],
        session_id: str,
    ) -> None:
        """旧服务端回退：逐条 POST 译文 + 有校对/选定时 PUT（**带导入头** 以重算 guard_hash）。"""
        for entry in entries:
            response = self.client.create_translation(
                entry["server_sid"],
                content=entry["content"],
                target_id=target_id,
                session_id=session_id,
            )
            translation = response.get("translation") if isinstance(response, dict) else None
            server_tlid = (translation or {}).get("id") if isinstance(translation, dict) else response.get("id")
            if server_tlid:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE translation SET sid = ?, updated_at = ? WHERE slid = ? AND target_language = ?",
                        (str(server_tlid), self._now(), entry["slid"], language),
                    )
            if entry["proofread"] or entry["selected"]:
                if not server_tlid:
                    server_tlid = self._resolve_server_translation_id(
                        entry["server_sid"], target_id, language
                    )
                if server_tlid:
                    body: dict[str, Any] = {}
                    if entry["proofread"]:
                        body["proofread_content"] = entry["proofread"]
                    if entry["selected"]:
                        body["selected"] = True
                    self.client.edit_translation(
                        str(server_tlid), session_id=session_id, **body
                    )
                    item["proofread_updated"] = int(item.get("proofread_updated") or 0) + 1
                else:
                    # 无法拿到服务端译文 id：记录但不阻断（不丢 content）
                    item.setdefault("warnings", []).append(
                        f"校对/选定未能上传（缺 server translation id）: {entry['slid']}@{language}"
                    )

    def _resolve_server_translation_id(self, server_source_id: str, target_id: str, language: str) -> str | None:
        """POST 译文没有返回 id（或响应形状不同）时，从 GET /v1/files/<fid>/sources?target_id= 的
        my_translation.id 兜底找服务端译文 id（仅旧服务端回退路径用于 PUT proofread/selected）。"""
        try:
            file_row = self.db.query_one("SELECT f.sid AS fid FROM source s JOIN file f ON f.fid = s.fid WHERE s.sid = ?", (server_source_id,))
            server_fid = file_row["fid"] if file_row else None
            if not server_fid:
                return None
            for src in self.client.list_file_sources(str(server_fid), target_id=target_id):
                if str(src.get("id")) != str(server_source_id):
                    continue
                mine = src.get("my_translation")
                if isinstance(mine, dict) and mine.get("id"):
                    return str(mine["id"])
        except Exception:  # noqa: BLE001
            return None
        return None

    # ------------------------------------------------------------------
    # 8. fonts（task-286）：字体设置 + 替换方案 + 逐框字体选择 + 原文字体清单
    # ------------------------------------------------------------------
    def _stage_fonts(self, journal: dict[str, Any], snapshot: LocalSnapshot) -> None:
        """把本地字体数据同步到目标团队 / 项目。

        顺序（都幂等，失败后重跑即续传）：

        1. 需要的 `font_identity` → ``POST /v1/teams/<tid>/project-sets/<psid>/fonts``
           （写入团队全量库并自动勾选进目标项目集；假名专用 5/1 等分类原样保留）；
        2. 配套对 → ``PUT /v1/teams/<tid>/fonts/<kana 的 server id>/kana-pair``；
        3. `font_scheme`（团队级 + 项目集级）→ ``POST .../font-schemes`` /
           已存在则 ``PUT .../font-schemes/<id>``（引用本地 font_id 的改写成 server id），
           `is_default` 的再 ``:set-default``；
        4. 项目实际生效的逐框选择 `typeset_font` → ``PUT /v1/projects/<sid>/typeset-fonts``
           （按目标语言分组；``source_id`` = server source id，``target_id`` = server target id，
           family 选择键保持原值）；
        5. 项目原文字体清单 → ``POST /v1/projects/<sid>/fonts:attach``（幂等 upsert）。

        **不上传**：字体文件/二进制、本机字体目录（`workspace_meta.font_directory_v2`）。
        无任何字体数据（旧项目）→ 记 ``skipped=no_font_data`` 不报错。
        """
        journal["stage"] = "fonts"
        block = self._fonts_block(journal)
        if not snapshot.has_font_data:
            if block.get("skipped") != "no_font_data":
                # 本地后来才加了字体（项目已镜像）→ 重传时要把字体补上去
                block.clear()
                block.update({"state": "done", "skipped": "no_font_data"})
                self._recompute_progress(journal)
                self._save(journal)
            return
        if block.get("state") == "skipped":
            # 旧日志曾被标成 no_font_data、现在有数据了 → 允许重新同步
            block.pop("skipped", None)
            block["state"] = "pending"
        if block.get("state") == "done" and not block.get("stale"):
            return
        block["state"] = "running"
        block["error"] = None
        self._save(journal)
        try:
            self._sync_fonts(journal, snapshot, block)
        except Exception as exc:
            block["state"] = "failed"
            block["error"] = str(exc)
            self._recompute_progress(journal)
            self._save(journal)
            raise
        block["state"] = "done"
        block.pop("stale", None)
        self._recompute_progress(journal)
        self._save(journal)

    @staticmethod
    def _fonts_block(journal: dict[str, Any]) -> dict[str, Any]:
        """旧日志 / 回滚后 → 补齐 `journal["fonts"]`（保留已有子项状态，断点续传）。"""
        block = journal.get("fonts")
        if not isinstance(block, dict):
            block = {"state": "pending", "error": None}
            journal["fonts"] = block
        block.setdefault("state", "pending")
        block.setdefault("error", None)
        return block

    def _fonts_plan(self, snapshot: LocalSnapshot) -> dict[str, Any]:
        """算「这一轮要同步哪些字体」：项目用到的 + 方案/配套对引用的闭包。"""
        from . import font_sync as fs  # noqa: PLC0415

        identities = list(snapshot.font_identities)
        by_id = {str(row["fiid"]): row for row in identities}
        by_identity = {fs.identity_lookup_key(row): row for row in identities}
        by_family: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for row in identities:
            by_family.setdefault((int(row["kind"] or 1), str(row["family_key"] or "")), []).append(row)

        def _lookup(kind: int, family_key: str, weight: str | None = None, italic: bool | None = None) -> dict[str, Any] | None:
            for key_weight in (str(weight or "").strip().upper() or "R", "R"):
                for key_italic in ((italic, False) if italic is not None else (False, True)):
                    hit = by_identity.get(fs.font_lookup_key(kind, family_key, key_weight, key_italic))
                    if hit is not None:
                        return hit
            for (k, fk), rows in by_family.items():
                if k == kind and (fk == family_key or fs._norm_family(fk) == fs._norm_family(family_key)):
                    return rows[0]
            return None

        def _family_all(kind: int, family_key: str) -> list[dict[str, Any]]:
            normalized = fs._norm_family(family_key)
            for (k, fk), rows in by_family.items():
                if k == kind and (fk == family_key or fs._norm_family(fk) == normalized):
                    return rows
            return []

        needed: set[str] = set()

        # 1) typeset_font 的 original / replacement（family 选择键 → 该家族全部字重进库）
        for row in snapshot.typeset_fonts:
            for selector, weight, default_kind in (
                (row.get("original_family_key"), row.get("weight"), 1),
                (row.get("replacement_family_key"), row.get("replacement_weight"), 2),
            ):
                kind, family_key, italic_hint = fs.parse_family_selector(selector, default_kind=default_kind)
                if not family_key:
                    continue
                rows = _family_all(kind, family_key)
                if italic_hint is not None:
                    rows = [r for r in rows if bool(r.get("italic")) == bool(italic_hint)]
                for r in rows:
                    needed.add(str(r["fiid"]))

        # 2) 方案：团队级 + 项目集级（项目本地 project_set_sid；没有就收全部项目集级）
        schemes: list[dict[str, Any]] = []
        seen_schemes: set[str] = set()
        # 目标项目集：本地 project.project_set_sid 优先；没设时用 journal.dest.project_set_id（任务/套餐选择的项目集）
        # 目标项目集：本地 project.project_set_sid（排除默认占位 local-project-set）→ journal.dest.project_set_id 兜底。
        local_psid = str(snapshot.project_set_sid or "")
        if local_psid in ("", "local-project-set"):
            local_psid = ""
        psid = local_psid or str(self._font_dest_psid or "")
        # 单机库里的项目集级方案可能沿用了旧的自建 project_set_id（如测试夹具 ps_local）→ 当目标项目集
        # 下没有任何方案匹配时，收敛到「本地唯一那个项目集级方案」所属 id（仍只收该一个项目集级方案）。
        if psid and snapshot.font_schemes:
            scoped = {str(r.get("project_set_id") or "") for r in snapshot.font_schemes if str(r.get("project_set_id") or "")}
            if psid not in scoped and len(scoped) == 1:
                psid = next(iter(scoped))
        for row in snapshot.font_schemes:
            scope = str(row.get("project_set_id") or "")
            if scope and psid and scope != psid:
                continue
            fschid = str(row["fschid"])
            if fschid in seen_schemes:
                continue
            seen_schemes.add(fschid)
            schemes.append(row)

        # 3) 方案引用的字体 → 闭包
        changed = True
        while changed:
            changed = False
            for scheme in schemes:
                for fiid in self._scheme_font_refs(snapshot, scheme, _lookup):
                    if fiid in by_id and fiid not in needed:
                        needed.add(fiid)
                        changed = True

        # 4) 配套对：kana family 或 kanji family 在用 → 双方都要进库
        pairs: list[dict[str, Any]] = []
        for pair in snapshot.font_kana_pairs:
            kana_key = str(pair.get("kana_family_key") or "")
            kanji_key = str(pair.get("kanji_family_key") or "")
            kana_rows = by_family.get((1, kana_key), [])
            kanji_rows = by_family.get((1, kanji_key), []) if kanji_key else []
            kana_needed = any(str(r["fiid"]) in needed for r in kana_rows)
            kanji_needed = any(str(r["fiid"]) in needed for r in kanji_rows)
            if not (kana_needed or kanji_needed):
                continue
            pairs.append(pair)
            for row in kana_rows + kanji_rows:
                needed.add(str(row["fiid"]))

        return {
            "identities": [by_id[fiid] for fiid in sorted(needed) if fiid in by_id],
            "pairs": pairs,
            "schemes": schemes,
            "by_id": by_id,
            "by_family": by_family,
        }

    def _scheme_font_refs(self, snapshot: LocalSnapshot, scheme: dict[str, Any], lookup: Any) -> set[str]:
        """一个方案里引用的本地字体 fiid（策略 font_id / 规则 src-targets / family 匹配）。"""
        from . import font_sync as fs  # noqa: PLC0415

        import json  # noqa: PLC0415

        refs: set[str] = set()
        strategy = fs.parse_json_dict(scheme.get("strategy_json"))
        refs.update(fs.scheme_font_ids({"strategy": strategy}))
        try:
            parsed_rules = json.loads(scheme.get("rules_json") or "[]")
        except (TypeError, ValueError):
            parsed_rules = []
        if isinstance(parsed_rules, list):
            refs.update(fs.scheme_font_ids({"rules": parsed_rules}))
            for rule in parsed_rules:
                if not isinstance(rule, dict):
                    continue
                if str(rule.get("match_kind") or "dsig") == "family":
                    hit = lookup(1, str(rule.get("match_key") or ""))
                    if hit is not None:
                        refs.add(str(hit["fiid"]))
        return refs

    def _sync_fonts(self, journal: dict[str, Any], snapshot: LocalSnapshot, block: dict[str, Any]) -> None:
        """字体阶段主体：逐子项落 journal（done 的跳过；running/pending/failed 重放）。"""
        import json  # noqa: PLC0415

        from . import font_sync as fs  # noqa: PLC0415

        server_project = str(journal["server"]["project_id"])
        dest = journal.get("dest") or {}
        team_id = str(dest.get("team_id") or "")
        project_set_id = str(dest.get("project_set_id") or "")

        self._font_dest_psid = project_set_id or None
        plan = self._fonts_plan(snapshot)
        identities: list[dict[str, Any]] = plan["identities"]
        pairs: list[dict[str, Any]] = plan["pairs"]
        schemes: list[dict[str, Any]] = plan["schemes"]

        # ---- 1) 团队字体库批量 upsert（项目集入口 → 自动勾选）---------------
        font_items = block.setdefault("fonts", {})
        pending_rows: list[dict[str, Any]] = []
        for row in identities:
            fiid = str(row["fiid"])
            item = font_items.setdefault(fiid, {"state": "pending", "server_id": None})
            item["family"] = str(row.get("family") or "")
            item["kind"] = int(row.get("kind") or 1)
            if item.get("state") == "done" and item.get("server_id"):
                continue
            pending_rows.append(row)

        mapping: dict[tuple[int, str, str, bool], str] = {}
        for fiid, item in font_items.items():
            if item.get("server_id"):
                row = plan["by_id"].get(fiid)
                if row is not None:
                    mapping[fs.identity_lookup_key(row)] = str(item["server_id"])

        for chunk in self._chunks(pending_rows, 200):
            payload = [fs.font_identity_payload(row) for row in chunk]
            for row in chunk:
                font_items[str(row["fiid"])]["state"] = "running"
            self._save(journal)
            try:
                response = self.client.import_team_fonts(
                    team_id, payload, project_set_id=project_set_id or None
                )
            except ServerError as exc:
                # 旧服务端不认识项目集字体入口（404/405）→ 回退团队入口（不自动勾选）
                if exc.status_code in (404, 405) and project_set_id:
                    response = self.client.import_team_fonts(team_id, payload)
                else:
                    raise
            returned = response.get("fonts") or []
            failed = {
                int(item.get("index", -1)): item
                for item in (response.get("failed") or [])
                if isinstance(item, dict)
            }
            for index, row in enumerate(chunk):
                fiid = str(row["fiid"])
                item = font_items[fiid]
                if index in failed:
                    item["state"] = "failed"
                    item["error"] = str(failed[index].get("error") or "导入失败")
                    continue
                returned_font = (
                    returned[index] if index < len(returned) and isinstance(returned[index], dict) else {}
                )
                server_id = returned_font.get("id")
                if not server_id:
                    # 兜底：按身份唯一键在响应里找
                    key = fs.identity_lookup_key(row)
                    for candidate in returned:
                        if not isinstance(candidate, dict):
                            continue
                        if (
                            int(candidate.get("kind") or 1) == key[0]
                            and fs._norm_family(str(candidate.get("family_key") or "")) == key[1]
                            and str(candidate.get("weight_key") or "R").strip().upper() == key[2]
                            and bool(candidate.get("italic")) == key[3]
                        ):
                            server_id = candidate.get("id")
                            break
                if not server_id:
                    item["state"] = "failed"
                    item["error"] = "服务端未返回字体 id"
                    continue
                item["state"] = "done"
                item["server_id"] = str(server_id)
                item.pop("error", None)
                if returned_font.get("family_key"):
                    item["server_family_key"] = str(returned_font["family_key"])
                mapping[fs.identity_lookup_key(row)] = str(server_id)
            self._recompute_fonts_progress(journal)
            self._save(journal)
        unresolved = [str(fiid) for fiid, item in font_items.items() if item.get("state") != "done"]
        if unresolved:
            raise RuntimeError(f"字体导入未完成：{', '.join(unresolved[:10])}")

        # ---- 2) 配套对 -------------------------------------------------------
        pair_items = block.setdefault("pairs", {})
        for pair in pairs:
            kana_key = str(pair.get("kana_family_key") or "")
            item = pair_items.setdefault(kana_key, {"state": "pending", "server_id": None})
            item["state"] = item.get("state") or "pending"
            if item.get("state") == "done":
                continue
            kana_rows = plan["by_family"].get((1, kana_key), [])
            kana_server_id = None
            for row in kana_rows:
                kana_server_id = font_items.get(str(row["fiid"]), {}).get("server_id")
                if kana_server_id:
                    break
            if not kana_server_id:
                item.update({"state": "failed", "error": f"假名字体未入库：{kana_key}"})
                raise RuntimeError(f"配套对失败：本地字体库没有假名字体 {kana_key}")
            item["state"] = "running"
            item["server_id"] = str(kana_server_id)
            self._save(journal)
            pair_body = fs.kana_pair_targets(pair)
            # 服务端 kana-pair 按**服务端落库的 family_key** 匹配配套汉字字体；本地 family_key
            # 可能因名称归一化口径不同而与服务端重算值有细微差异 → 尽量用服务端返回的键。
            kanji_rows = plan["by_family"].get((1, str(pair.get("kanji_family_key") or "")), [])
            kanji_server_key = next(
                (
                    str(font_items[str(row["fiid"])].get("server_family_key"))
                    for row in kanji_rows
                    if font_items.get(str(row["fiid"]), {}).get("server_family_key")
                ),
                None,
            )
            if kanji_server_key:
                pair_body["kanji_family_key"] = kanji_server_key
            self.client.set_font_kana_pair(
                team_id, str(kana_server_id),
                kanji_family_key=pair_body["kanji_family_key"], payload=pair_body,
            )
            item["state"] = "done"
            item.pop("error", None)
            self._recompute_fonts_progress(journal)
            self._save(journal)

        # ---- 3) 字体替换方案（团队级 / 项目集级）---------------------------
        scheme_items = block.setdefault("schemes", {})
        local_to_server: dict[str, str] = {
            fiid: str(item["server_id"]) for fiid, item in font_items.items() if item.get("server_id")
        }
        for scheme in schemes:
            fschid = str(scheme["fschid"])
            scope_psid = str(scheme.get("project_set_id") or "")
            target_psid = (project_set_id or None) if scope_psid else None
            item = scheme_items.setdefault(
                fschid,
                {"state": "pending", "server_id": None, "scope": "project_set" if scope_psid else "team",
                 "name": str(scheme.get("name") or "")},
            )
            if item.get("state") == "done" and item.get("server_id"):
                continue
            item["state"] = "running"
            item.pop("error", None)
            self._save(journal)
            try:
                body = self._scheme_remote_body(scheme, local_to_server, fs, json)
                existing_id = item.get("server_id") or self._find_remote_scheme(
                    team_id, target_psid, str(scheme.get("name") or ""), str(scheme.get("slug") or "")
                )
                if existing_id:
                    self.client.update_font_scheme(team_id, str(existing_id), body, project_set_id=target_psid)
                    server_scheme_id = str(existing_id)
                else:
                    created = self.client.create_font_scheme(team_id, body, project_set_id=target_psid)
                    server_scheme = created.get("scheme") if isinstance(created.get("scheme"), dict) else {}
                    server_scheme_id = str(server_scheme.get("id") or "")
                    if not server_scheme_id:
                        raise ServerError(200, "UNEXPECTED_SHAPE", f"创建字体方案没有返回 id: {created}")
                if bool(scheme.get("is_default")):
                    self.client.set_default_font_scheme(team_id, server_scheme_id, project_set_id=target_psid)
                item["state"] = "done"
                item["server_id"] = server_scheme_id
            except ServerError as exc:
                if self._scheme_unresolvable_refs(exc, body):
                    # 策略/规则引用了本地字体库里没有的字体 → 不阻断上传，记录原因
                    item.update({"state": "skipped", "skipped": "unresolved_font_refs", "error": str(exc)})
                else:
                    item.update({"state": "failed", "error": str(exc)})
                    self._recompute_fonts_progress(journal)
                    self._save(journal)
                    raise
            self._recompute_fonts_progress(journal)
            self._save(journal)

        # ---- 4) 项目逐框字体选择（typeset_font）------------------------------
        typeset_items = block.setdefault("typeset", {})
        targets = self._target_ids(journal, server_project)
        by_target: dict[str, list[dict[str, Any]]] = {}
        for row in snapshot.typeset_fonts:
            by_target.setdefault(str(row.get("target_language") or ""), []).append(row)
        for language, rows in sorted(by_target.items()):
            item = typeset_items.setdefault(language, {"state": "pending", "count": len(rows)})
            item["count"] = len(rows)
            if item.get("state") == "done":
                continue
            target_id = targets.get(language)
            if not target_id:
                item.update({"state": "skipped", "skipped": "no_server_target", "error": f"服务端没有目标语言 {language}"})
                self._save(journal)
                continue
            item["state"] = "running"
            item.pop("error", None)
            self._save(journal)
            items: list[dict[str, Any]] = []
            unsent = 0
            for row in rows:
                source_row = self.db.query_one("SELECT sid FROM source WHERE slid = ?", (row["slid"],))
                server_sid = source_row["sid"] if source_row else None
                if not server_sid:
                    unsent += 1
                    continue
                items.append(
                    {
                        "source_id": str(server_sid),
                        "original_text": str(row.get("original_text") or ""),
                        "original_family_key": row.get("original_family_key"),
                        "original_dsig": row.get("original_dsig"),
                        "original_auto": bool(row.get("original_auto")),
                        "weight": str(row.get("weight") or "R"),
                        "replacement_family_key": row.get("replacement_family_key"),
                        "replacement_dsig": row.get("replacement_dsig"),
                        "replacement_weight": row.get("replacement_weight"),
                        "replacement_manual": bool(row.get("replacement_manual")),
                    }
                )
            try:
                if items:
                    response = self.client.put_project_typeset_fonts(server_project, target_id=target_id, items=items)
                    item["saved"] = response.get("saved", len(items))
            except Exception as exc:
                item["state"] = "failed"
                item["error"] = str(exc)
                self._recompute_fonts_progress(journal)
                self._save(journal)
                raise
            item["sent"] = len(items)
            item["skipped_no_source"] = unsent
            item["state"] = "done"
            self._recompute_fonts_progress(journal)
            self._save(journal)

        # ---- 5) 项目原文字体清单 attach --------------------------------------
        attach_item = block.setdefault("attach", {"state": "pending", "count": 0})
        attach_fonts = self._attach_fonts(snapshot, mapping, fs, json)
        attach_item["count"] = len(attach_fonts)
        if attach_item.get("state") != "done":
            attach_item["state"] = "running"
            attach_item.pop("error", None)
            self._save(journal)
            if attach_fonts:
                response = self.client.attach_project_fonts(server_project, attach_fonts)
                attach_item["created"] = response.get("created")
                attach_item["updated"] = response.get("updated")
            attach_item["state"] = "done"
            self._recompute_fonts_progress(journal)
            self._save(journal)

        block["counts"] = {
            "fonts": len(font_items),
            "pairs": len(pair_items),
            "schemes": len(scheme_items),
            "typeset": sum(int(item.get("sent") or 0) for item in typeset_items.values()),
            "attach": len(attach_fonts),
        }

    def _scheme_remote_body(self, scheme: dict[str, Any], id_map: dict[str, str], fs: Any, json: Any) -> dict[str, Any]:
        """本地 font_scheme 行 → 服务端创建/更新 body（引用改写成服务端 font id）。"""
        strategy = fs.parse_json_dict(scheme.get("strategy_json"))
        try:
            rules = json.loads(scheme.get("rules_json") or "[]")
        except (TypeError, ValueError):
            rules = []
        origin = fs.rewrite_origin_font_ids(fs.parse_json_dict(scheme.get("origin_json")), id_map)
        body: dict[str, Any] = {
            "name": str(scheme.get("name") or "未命名方案"),
            "slug": "",
            "description": str(scheme.get("description") or ""),
            "default_strategy": str(scheme.get("default_strategy") or "map_by_weight"),
            "target_language": str(scheme.get("target_language") or ""),
            "status": int(scheme.get("status") if scheme.get("status") is not None else 1),
            "scope": fs.parse_json_dict(scheme.get("scope_json")),
            "origin": origin,
        }
        strategy_body = fs.rewrite_strategy_font_ids(strategy, id_map) if isinstance(strategy, dict) and strategy else {}
        rules_body = fs.rewrite_rules_font_ids(rules, id_map) if isinstance(rules, list) else []
        if strategy_body:
            body["strategy"] = strategy_body
        if isinstance(rules_body, list) and rules_body:
            body["rules"] = rules_body
        else:
            body.setdefault("rules", [])
        return body

    def _find_remote_scheme(self, team_id: str, project_set_id: str | None, name: str, slug: str) -> str | None:
        """按名称（优先）/ slug 找服务端已有方案 → 同名重传 = 更新而非重复建。

        列表是分页的（后端默认一页 20）→ 逐页翻到没有为止（最多 50 页防失控）。
        只做「同名」匹配：不按 slug 误撞别人的方案（本地 slug 可能为空/重名）。
        """
        try:
            for page in range(1, 51):
                remote = self.client.list_font_schemes(
                    team_id, project_set_id=project_set_id, page=page, limit=100
                )
                if not remote:
                    break
                for item in remote:
                    if name and str(item.get("name") or "") == name:
                        return str(item.get("id") or "") or None
                if len(remote) < 100:
                    break
        except ServerError as exc:
            if exc.status_code in (404, 405):
                return None
            raise
        return None

    @staticmethod
    def _scheme_unresolvable_refs(exc: ServerError, body: dict[str, Any]) -> bool:
        """方案被拒是因为引用了本地库里不存在的字体（11005 / 规则目标非法）→ 跳过不阻断。"""
        message = str(exc)
        return exc.status_code in (400, 422) and (
            "11005" in message
            or "尚未在团队字体库录入" in message
            or "FontNotRecorded" in message
            or (isinstance(exc.code, str) and "NOT_RECORDED" in exc.code.upper())
        )

    def _attach_fonts(
        self,
        snapshot: LocalSnapshot,
        mapping: dict[tuple[int, str, str, bool], str],
        fs2: Any,
        json: Any,
    ) -> list[dict[str, Any]]:
        """项目原文字体清单（`POST /v1/projects/<sid>/fonts:attach` 的 fonts[]）。

        来源：`typeset_font.original_*` 指向的原文字体 + 项目方案里“原字体侧”
        （sources / from_font / rule src）引用的原文字体；每条带 ``dsig``（有就带，
        无则空串——服务端 `validate_dsig` 允许空）、``family``、分类、``weight_range``。
        没有任何原文字体信息 → 返回 []（不调 attach：服务端要求 fonts 非空）。
        """
        fs = fs2
        by_family_index: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for row in snapshot.font_identities:
            by_family_index.setdefault((int(row["kind"] or 1), str(row["family_key"] or "")), []).append(row)

        def _family_rows(family_key: str, kind: int = 1) -> list[dict[str, Any]]:
            normalized = fs._norm_family(family_key)
            for (k, fk), rows in by_family_index.items():
                if k == kind and (fk == family_key or fs._norm_family(fk) == normalized):
                    return rows
            return []

        collected: dict[str, dict[str, Any]] = {}

        def _add_identity(row: dict[str, Any]) -> None:
            family_key = str(row.get("family_key") or "")
            if not family_key:
                return
            entry = collected.setdefault(
                family_key,
                {
                    "dsig": str(row.get("dsig") or "")[:80],
                    "family": str(row.get("family") or "")[:255],
                    "family_key": family_key[:255],
                    "family_ja": str(row.get("family_ja") or "")[:255],
                    "family_zh": str(row.get("family_zh") or "")[:255],
                    "taxonomy": int(row.get("taxonomy") or 0),
                    "kana_class": int(row.get("kana_class") or 0),
                    "script_scope": int(row.get("script_scope") or 0),
                    "weights": set(),
                },
            )
            weights = fs.parse_json_list(row.get("weights_json")) or [str(row.get("weight_key") or "R")]
            for weight in weights:
                entry["weights"].add(str(weight))

        for row in snapshot.typeset_fonts:
            raw = str(row.get("original_family_key") or "").strip()
            if not raw:
                continue
            _kind, family_key, _italic = fs.parse_family_selector(raw, default_kind=1)
            rows = _family_rows(family_key, 1)
            if rows:
                for ident in rows:
                    _add_identity(ident)
            else:
                entry = collected.setdefault(
                    family_key,
                    {
                        "dsig": "",
                        "family": family_key[:255],
                        "family_key": family_key[:255],
                        "taxonomy": 0,
                        "kana_class": 0,
                        "script_scope": 0,
                        "weights": set(),
                    },
                )
                entry["weights"].add(str(row.get("weight") or "R"))

        for scheme in snapshot.font_schemes:
            roles = fs.scheme_font_roles(
                {
                    "strategy": fs.parse_json_dict(scheme.get("strategy_json")),
                    "rules": self._safe_json_list(scheme.get("rules_json")),
                }
            )
            for fiid in roles.get("sources", set()):
                row = next((r for r in snapshot.font_identities if str(r["fiid"]) == fiid), None)
                if row is not None and int(row.get("kind") or 1) == 1:
                    _add_identity(row)

        if not collected:
            return []
        result: list[dict[str, Any]] = []
        for family_key in sorted(collected):
            entry = collected[family_key]
            weights = sorted(
                (w for w in entry.pop("weights") if w),
                key=lambda w: fs.WEIGHT_ORDER.index(w) if w in fs.WEIGHT_ORDER else len(fs.WEIGHT_ORDER),
            )
            payload = dict(entry)
            payload["weight_range"] = weights or ["R"]
            result.append(payload)
        return result

    def _recompute_fonts_progress(self, journal: dict[str, Any]) -> None:
        block = journal.get("fonts") or {}
        progress = journal.setdefault("progress", {})
        for name in ("fonts", "pairs", "schemes", "typeset"):
            items = block.get(name) or {}
            progress[f"{name}_total"] = len(items)
            progress[f"{name}_done"] = sum(
                1 for item in items.values() if isinstance(item, dict) and item.get("state") == "done"
            )
        attach = block.get("attach")
        if isinstance(attach, dict):
            progress["attach_total"] = 1
            progress["attach_done"] = 1 if attach.get("state") == "done" else 0
        total, done = self._fonts_units(journal)
        progress["fonts_units_total"] = total
        progress["fonts_units_done"] = done

    def _fonts_units(self, journal: dict[str, Any]) -> tuple[int, int]:
        """字体阶段对总进度贡献的 (total, done) 单元数。

        * 旧日志（没有 `fonts` 键）→ (0, 0)，与改造前完全一致；
        * 无字体数据 → (0, 0)；
        * 有字体 → 每个子项（字体/配套对/方案/语言块/清单）各 1 单元。
        """
        block = journal.get("fonts")
        if not isinstance(block, dict) or block.get("skipped") == "no_font_data":
            return 0, 0
        total = 0
        done = 0
        for name in ("fonts", "pairs", "schemes", "typeset"):
            items = block.get(name) or {}
            if not isinstance(items, dict):
                continue
            total += len(items)
            done += sum(1 for item in items.values() if isinstance(item, dict) and item.get("state") == "done")
        if isinstance(block.get("attach"), dict):
            total += 1
            if block["attach"].get("state") == "done":
                done += 1
        return total, done

    @staticmethod
    def _chunks(items: list[Any], size: int) -> list[list[Any]]:
        return [items[index : index + size] for index in range(0, len(items), size)]

    @staticmethod
    def _safe_json_list(raw: Any) -> list[Any]:
        import json  # noqa: PLC0415

        if isinstance(raw, list):
            return raw
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return []
        return parsed if isinstance(parsed, list) else []

    # ------------------------------------------------------------------
    # 9. seal
    # ------------------------------------------------------------------
    def _stage_seal(self, journal: dict[str, Any]) -> None:
        journal["stage"] = "seal"
        if journal["server"].get("sealed"):
            return
        self.client.seal_session(str(journal["server"]["session_id"]))
        journal["server"]["sealed"] = True
        self._recompute_progress(journal)
        self._save(journal)

    # ------------------------------------------------------------------
    # 10. finish（mark mirrored）
    # ------------------------------------------------------------------
    def _finish_local(self, journal: dict[str, Any], snapshot: LocalSnapshot) -> None:
        journal["stage"] = "finish"
        pid = str(journal["pid"])
        server_project = journal["server"].get("project_id")
        ts = self._now()
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE project SET mode = 'mirrored', sid = ?, dirty = 0, updated_at = ? WHERE pid = ?",
                (server_project, ts, pid),
            )
            conn.execute("UPDATE file SET dirty = 0, updated_at = ? WHERE pid = ?", (ts, pid))
            conn.execute(
                "UPDATE source SET dirty = 0, updated_at = ? WHERE fid IN (SELECT fid FROM file WHERE pid = ?)",
                (ts, pid),
            )
            conn.execute(
                "UPDATE translation SET dirty = 0, updated_at = ? "
                "WHERE slid IN (SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?)",
                (ts, pid),
            )
        # task-300：上传成功的项目 = 「本地创建并上传」的镜像（归本地项目列表）+ 在线项目同一份（online_project_map）。
        # 先写 uploaded_local / online_*_map，再保存 journal（写日志失败也保留映射，启动回填会兜底）。
        try:
            from .project_map import register_uploaded_project  # noqa: PLC0415

            if server_project:
                register_uploaded_project(self.db, pid, str(server_project), journal.get("server"), now=ts)
        except Exception:  # noqa: BLE001 - 映射登记失败不影响上传成功
            logger.exception("task-300 上传完成登记映射失败 pid=%s", pid)
        self._recompute_progress(journal)
        self._save(journal)
        # task-66：上传完成即把该项目的术语集/候选/项目集方案/显式引用补入同步队列（仅入本地 outbox，
        # 不新增 stage、不改上传结果；后台 worker 或手动「立即同步」随后推送/拉取）。
        try:
            from ..terms import sync as term_sync  # noqa: PLC0415

            term_sync.enqueue_project_terms(self.db, pid)
        except Exception:  # noqa: BLE001 - 术语入队失败不影响上传成功
            logger.exception("task-66 上传完成术语入队失败 pid=%s", pid)

    # ------------------------------------------------------------------
    # 回滚（预演 → 执行 → 本地解绑）
    # ------------------------------------------------------------------
    def rollback(
        self,
        journal: dict[str, Any],
        *,
        dry_run: bool = True,
        acknowledge_exported: bool = False,
    ) -> dict[str, Any]:
        server_project = journal.get("server", {}).get("project_id")
        if not server_project:
            raise RuntimeError("这个上传会话还没有在服务端建出项目，无法回滚")
        if journal["state"] == STATE_ROLLED_BACK:
            return {"already": True, "state": STATE_ROLLED_BACK, "rollback": journal.get("rollback")}

        plan = self.client.rollback_project(
            str(server_project), dry_run=True, acknowledge_exported=acknowledge_exported
        )
        journal["rollback"] = {"plan": plan}
        self._save(journal)
        if dry_run:
            return {"dry_run": True, "plan": plan}

        already = bool(plan.get("already"))
        result: dict[str, Any] = plan
        if not already:
            plan_hash = plan.get("plan_hash")
            confirm_token = plan.get("confirm_token")
            if not plan_hash or not confirm_token:
                raise RuntimeError(f"回滚预演没有返回 plan_hash/confirm_token: {plan}")
            result = self.client.rollback_project(
                str(server_project),
                dry_run=False,
                plan_hash=str(plan_hash),
                confirm_token=str(confirm_token),
                acknowledge_exported=acknowledge_exported,
            )
        self._unbind_local(str(journal["pid"]))
        # task-300：回滚成功后清掉该项目的 online_* 映射（只清属于它的行）与 uploaded_local
        try:
            from .project_map import clear_uploaded_mapping  # noqa: PLC0415

            clear_uploaded_mapping(self.db, str(journal["pid"]), str(server_project) if server_project else None)
        except Exception:  # noqa: BLE001
            logger.debug("task-300 clear mapping on rollback failed", exc_info=True)
        self._notify_manual_sync("discard", str(journal["pid"]))
        journal["state"] = STATE_ROLLED_BACK
        journal["stage"] = "rollback"
        journal["rollback"] = {"plan": plan, "result": result, "already": already}
        # 服务端 upid 一次性：回滚后必须换新，否则下一次导入会命中已终态会话
        self.db.delete_meta(UPID_META_KEY.format(str(journal["pid"])))
        self._save(journal)
        logger.info("已回滚 pid=%s server=%s already=%s", journal["pid"], server_project, already)
        return {"dry_run": False, "already": already, "plan": plan, "result": result}

    def _notify_manual_sync(self, action: str, pid: str) -> None:
        """task-291：整包上传完成 / 回滚时处理手动同步 outbox（失败不影响上传结果）。"""
        mgr = getattr(self, "manual_sync", None)
        if mgr is None:
            return
        try:
            if action == "finished":
                mgr.on_upload_finished(pid)
            elif action == "discard":
                mgr.discard(pid)
        except Exception:  # noqa: BLE001 - 旁路钩子
            logger.exception("manual_sync 通知失败 action=%s pid=%s", action, pid)

    def _notify_upload_finished(self, pid: str) -> None:
        self._notify_manual_sync("finished", pid)

    def _unbind_local(self, pid: str) -> None:
        """服务端项目已删 → 本地解绑（sid 全部清空，mode 回 local_only，置 dirty 待重传）。"""
        ts = self._now()
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE project SET sid = NULL, mode = 'local_only', uploaded_local = 0, dirty = 1, updated_at = ? WHERE pid = ?",
                (ts, pid),
            )
            conn.execute("UPDATE file SET sid = NULL, dirty = 1, updated_at = ? WHERE pid = ?", (ts, pid))
            conn.execute(
                "UPDATE source SET sid = NULL, dirty = 1, updated_at = ? WHERE fid IN (SELECT fid FROM file WHERE pid = ?)",
                (ts, pid),
            )
            conn.execute(
                "UPDATE translation SET sid = NULL, dirty = 1, updated_at = ? "
                "WHERE slid IN (SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?)",
                (ts, pid),
            )

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _init_items(self, journal: dict[str, Any], snapshot: LocalSnapshot) -> None:
        """初始化逐项状态（已有状态一律保留 —— 断点由此续上）。"""
        journal["file_order"] = [f.fid for f in snapshot.files]
        for local in snapshot.files:
            item = journal["files"].setdefault(local.fid, {"name": local.name, "state": "pending"})
            item["name"] = local.name
            item["bytes"] = local.bytes
            item.setdefault("state", "pending")
        for local in snapshot.files:
            journal["sources"].setdefault(
                local.fid, {"state": "pending", "count": len(snapshot.boxes.get(local.fid) or [])}
            )
        for (fid, language), rows in snapshot.translations.items():
            journal["translations"].setdefault(fid, {}).setdefault(
                language, {"state": "pending", "count": len(rows)}
            )
        # task-298：本地有 chapter 行 → 逐章节初始化 journal 项（按 chapter_id）；否则旧默认 1 个
        if snapshot.chapters:
            journal["chapters"].pop("default", None) if not journal["chapters"].get("default", {}).get("state") == "done" else None
            for ch in snapshot.chapters:
                if not ch.get("chapter_id"):
                    continue
                journal["chapters"].setdefault(
                    str(ch["chapter_id"]),
                    {"state": "pending", "name": str(ch.get("custom_name") or ""), "start_file_id": ch.get("start_file_id")},
                )
        else:
            journal["chapters"].setdefault("default", {"state": "pending"})
        # task-286：旧日志没有 fonts 键 → 补空块（已有子项状态保留，断点续传）
        self._fonts_block(journal)
        self._recompute_progress(journal)
        self._save(journal)

    def _mark_all_done(self, journal: dict[str, Any]) -> None:
        """服务端已 SEALED 的崩溃恢复：内容侧不再逐项补写。

        只把日志项标成 done（不重放写请求）；个别 `file.sid` 若因崩溃没回填，
        留给 P2 的"对账"（§7.4）去补 —— 这里宁可少写不可重写，避免往已封存的
        会话里发写请求被 10305 拒。
        """
        for item in journal["files"].values():
            item["state"] = "done"
        for item in journal["sources"].values():
            item["state"] = "done"
        for per_language in journal["translations"].values():
            for item in per_language.values():
                item["state"] = "done"
        for item in journal["chapters"].values():
            item["state"] = "done"

    def _fail(self, journal: dict[str, Any], stage: str, error: dict[str, Any]) -> None:
        journal["state"] = STATE_FAILED
        journal["stage"] = stage
        journal["last_error"] = error
        self._recompute_progress(journal)
        try:
            self._save(journal)
        except Exception:  # pragma: no cover - 保存失败不能掩盖原始错误
            logger.exception("上传失败日志写入失败")

    def _recompute_progress(self, journal: dict[str, Any]) -> None:
        files = list(journal["files"].values())
        files_done = sum(1 for item in files if item.get("state") == "done")
        sources_total = sum(int(item.get("count") or 0) for item in journal["sources"].values())
        sources_done = sum(
            int(item.get("count") or 0) for item in journal["sources"].values() if item.get("state") == "done"
        )
        translations_total = sum(
            int(item.get("count") or 0)
            for per_language in journal["translations"].values()
            for item in per_language.values()
        )
        translations_done = sum(
            int(item.get("count") or 0)
            for per_language in journal["translations"].values()
            for item in per_language.values()
            if item.get("state") == "done"
        )
        chapter_items = list(journal["chapters"].values())
        # 兼容旧日志：旧版只有 "default" 且新本地章节清单存在时（极端：升级后立刻续传）按仍有 default 计
        chapter_total = len(chapter_items)
        chapter_done = sum(1 for item in chapter_items if item.get("state") in ("done", "skipped"))
        seal_total = 1
        seal_done = 1 if journal["server"].get("sealed") else 0
        fonts_total, fonts_done = self._fonts_units(journal)

        units_total = len(files) + len(journal["sources"]) + sum(
            len(per_language) for per_language in journal["translations"].values()
        ) + chapter_total + fonts_total + seal_total
        units_done = (
            files_done
            + sum(1 for item in journal["sources"].values() if item.get("state") == "done")
            + sum(
                1
                for per_language in journal["translations"].values()
                for item in per_language.values()
                if item.get("state") == "done"
            )
            + chapter_done
            + fonts_done
            + seal_done
        )
        bytes_total = sum(int(item.get("bytes") or 0) for item in files)
        bytes_done = sum(int(item.get("bytes") or 0) for item in files if item.get("state") == "done")
        journal["progress"] = {
            "files_total": len(files),
            "files_done": files_done,
            "sources_total": sources_total,
            "sources_done": sources_done,
            "translations_total": translations_total,
            "translations_done": translations_done,
            "chapters_total": chapter_total,
            "chapters_done": chapter_done,
            "bytes_total": bytes_total,
            "bytes_done": bytes_done,
            "units_total": units_total,
            "units_done": units_done,
            "fonts_total": fonts_total,
            "fonts_done": fonts_done,
            "percent": round(100.0 * units_done / units_total, 1) if units_total else 0.0,
        }

    def _probe_target_id(self, journal: dict[str, Any], server_project: str) -> str | None:
        """列原文需要 target_id；清理半成品与具体语言无关，取第一个即可。"""
        targets = self._target_ids(journal, server_project)
        return next(iter(targets.values()), None)

    def _target_ids(self, journal: dict[str, Any], server_project: str) -> dict[str, str]:
        cached = journal["server"].get("target_ids")
        if isinstance(cached, dict) and cached:
            return {str(k): str(v) for k, v in cached.items()}
        mapping: dict[str, str] = {}
        for target in self.client.list_targets(server_project):
            language = target.get("language") or {}
            code = language.get("code") if isinstance(language, dict) else None
            if code and target.get("id"):
                mapping[str(code)] = str(target["id"])
        journal["server"]["target_ids"] = mapping
        self._save(journal)
        return mapping

    @staticmethod
    def _fingerprint(snapshot: LocalSnapshot) -> str:
        """内容指纹（`§3.5 L3`）：路径 + 每页 sha256 + 框 + 译文，用于"误传两次"提示。"""
        import hashlib
        import json  # noqa: PLC0415

        digest = hashlib.sha256()
        for local in snapshot.files:
            digest.update(f"{local.name}\x00{local.sha256}\x00".encode())
            for box in snapshot.boxes.get(local.fid) or []:
                digest.update(
                    json.dumps(
                        [box.rank, box.content, round(box.x, 6), round(box.y, 6), box.position_type, box.vertices],
                        ensure_ascii=False,
                        sort_keys=True,
                    ).encode()
                )
            for (fid, language), rows in sorted(snapshot.translations.items()):
                if fid != local.fid:
                    continue
                for row in rows:
                    # 2-tuple（旧）或 4-tuple（task-298：slid, content, proofread, selected）
                    slid = row[0]
                    content = row[1] if len(row) > 1 else ""
                    proofread = row[2] if len(row) > 2 else ""
                    selected = row[3] if len(row) > 3 else 0
                    digest.update(f"\x01{language}\x00{content}\x00{proofread}\x00{int(selected or 0)}".encode())
        return digest.hexdigest()[:64]
