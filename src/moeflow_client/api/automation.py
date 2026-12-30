"""本地自动化流水线（task-118）：`/local/v1/automation/*`。

用户要求（2026-12-22 23:17）：「将自动化能力做到客户端的图片总览页面下方；
设计一套按钮或者选择方式，供用户用不同工具自动化实现不同阶段的工作，
如 llm 自动打标、提取文本、翻译，一整套流程；测试注意 token 消耗」。

接口契约：`moeflow-refactor/15-client/自动化入口-接口契约.md`（v1）。要点：

* 三阶段可各自选工具：**mark** = off / local（CPU ComicDetector）/ llm（视觉 LLM 出框+原文）；
  **extract** = off / local（task-217：本地 OCR，PP-OCRv6 medium 按已有框识别原文）/ llm（视觉 LLM 按已有框识别原文）；
  **translate** = off / llm（文本 LLM 批量翻译 → upsert 译文）。
* task-217（本地 OCR）：v2 steps 的 `ocr` / `mark+ocr` 组合允许 `tool=local`
  （`ocr`=对已有框逐框本地识别；`mark+ocr`=本地框选 → 写框 → 本地识别）。本地 OCR 走
  `moeflow_client.ocr.get_engine()`（进程单例），无需 LLM 模型；`DEFAULT_TOOL_BY_COMBO` 不变
  （仍默认 `llm`），LLM 的 mark / ocr / 组合步骤行为与提示词完全不变。
* `overwrite=fill`：已有框跳过 mark、只填空原文、只缺译文才翻；
  `overwrite=overwrite`：重跑——mark 替换该页框（旧 sources + translations 清掉）、
  extract 重写 content、translate 覆盖 content。
* 按页执行；单页/单阶段失败 → `errors` 记一条（最多 20 条）→ 继续下一页；取消在页/阶段边界生效
  （in-flight LLM 调用会等它返回，然后停）。
* run 注册表**只在内存**（重启丢失，契约允许）；run_id 写进 `llm_usage_event`，
  `stats` 从该表 run_id 过滤汇总（tok_* / elapsed / tokens_per_s）；`kind`=detect|recognize|translate。
* 视觉输入：`LlmChatRequest.images`（data URL / 裸 base64）；Ollama `messages[].images`、
  OpenAI 兼容 `image_url` content parts、Anthropic `image` block。图片在本地缩到最长边 1024 的 JPEG。
* 页面写入走既有本地表：`source`（`box_source` local/llm、`machine=1`、8 浮点归一化 vertices、rank 按 y/x）、
  `translation`（`target_language`、`dirty=1`、`updated_at`），并 touch file/project 让总览刷新。

仅本模块 + `llm/service.py`（images / usage 归属）+ `app.py`（挂路由、state、shutdown）配套。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..db import Database, now_ms
from ..detect.engine import ComicDetector
from ..errors import ApiError
from ..ids import PREFIX_SOURCE, PREFIX_TRANSLATION, new_id, new_ulid
from ..automation.presets import (
    ALL_TAG_COMBOS,
    COMBO_TOOL_RULES,
    DEFAULT_PROMPTS,
    MAX_PROMPT_LENGTH,
    FlowPresetStore,
    PresetCreateIn,
    PresetDuplicateTagError,
    PresetNotFoundError,
    PresetUpdateIn,
    PresetValidationError,
    build_system_prompt,
    canonical_tags,
    combo_signature,
    convert_stages_to_steps,
    derive_stages_view,
    prompt_kind_for,
    resolve_preset,
    resolve_step_tool,
    tag_combos,
)
from ..automation.llm_prompts import (
    CHECK_KEYS,
    GLOSSARY_EXTRACT_KINDS,
    OUTPUT_CONTRACTS,
    SCHEMA_DOC,
    TASK_BLOCKS,
    TASK_KEYS,
    TRANSLATE_KINDS,
    VARIABLES,
    checks_flags_from_spec,
    checks_forced_on,
    compose_prompt,
    contract_key_for,
    default_profile,
    legacy_prompt_key,
    materialize_profile,
    merge_prompt_overrides,
    normalize_checks_spec,
    prompt_library,
    render_template,
    resolve_translate_checks,
    schema_variables,
    task_key_for,
)
from ..automation.term_correction import apply_term_corrections, plan_term_corrections
from ..automation.term_flow import (
    GLOSSARY_DEFAULT_INCLUDE_PENDING,
    GLOSSARY_DEFAULT_MAX_ENTRIES,
    GLOSSARY_DEFAULT_MODE,
    GLOSSARY_DEFAULT_REVIEW_MODE,
    NO_GLOSSARY_TEXT,
    GlossaryOptionsError,
    GlossaryPlan,
    RunGlossary,
    gather_page_texts,
    glossary_off_snapshot,
    glossary_summary,
    resolve_glossary_plan,
)
from ..automation.term_organize import (
    ORGANIZE_DISPLAY_LABEL,
    ORGANIZE_KIND_VISION,
    ORGANIZE_LLM_KIND,
    organize_kind_for_tool,
    run_organize_page,
)
from ..automation.prompt_profiles import (
    DEFAULT_PROFILE_ID,
    PromptProfileDefaultError,
    PromptProfileNotFoundError,
    PromptProfileStore,
    PromptProfileValidationError,
    apply_draft_overrides,
)
from ..automation.step_configs import (
    STEP_CONFIG_ID_MAX_LENGTH,
    StepConfigCreateIn,
    StepConfigNotFoundError,
    StepConfigStore,
    StepConfigUpdateIn,
    StepConfigValidationError,
)
from ..llm.profiles import ProfileValidationError
from ..llm.providers import get_provider, supports_json_mode
from ..llm.service import ChatMessage, LlmChatRequest, LlmService, LlmStreamAborted
from ..models import (
    FILE_TYPE_IMAGE,
    BoxGeometryError,
    canonical_rect_vertices,
    derive_anchor,
    vertices_to_json,
)
from ..storage import StorageManager
from . import export_delivery, font_recognition_batch
from . import v1views as views
from .deps import get_db, get_detector, get_llm, get_storage, require_file, require_project

router = APIRouter(prefix="/automation", tags=["automation"])

#: run id 前缀（`ar_<ULID>`）；内存注册表，重启即丢（契约允许）
PREFIX_RUN = "ar"
MAX_ERRORS = 20
MAX_CONCURRENCY = 8
#: task-233：本地 [mark,ocr] 单步的跨页排程（auto=按 detector 情况自动选择）
SCHEDULE_IDS = ("auto", "paged", "phased")
MAX_KEEP_RUNS = 50
LLM_TIMEOUT_S = 240.0
#: 步骤级输出预算（**仅用于内部回退/重试兜底**，不再用于首次请求 —— Round18）：
#: 首次调用只发送 profile **显式** `params.max_tokens`；profile 未设（None/缺失）时不发送
#: max_tokens（使用模型/厂商自带默认；reasoning=on 也不抬到 8192）。
#: 只有自动关闭思考（on→off）或截断后升级预算等**内部重试**才用这里的步骤预算
#: （以及 profile 显式值）算出一个明确的兜底预算，保证恢复能力。
VISION_MAX_TOKENS = 3072
TEXT_MAX_TOKENS = 2048
#: 思考开启时**显式预算**的最小值（防止思考把 max_tokens 吃光、正文为空）：
#: 仅在 profile 显式设置了 max_tokens、或内部重试兜底时生效；不会把"未设"变成显式 8192。
REASONING_MIN_MAX_TOKENS = 8192
#: 送视觉模型前把图片缩到最长边 1024 的 JPEG（省 token / 请求体）
VISION_MAX_SIDE = 1024
VISION_JPEG_QUALITY = 82
#: task-59：视觉翻译的多页上下文 —— 当前页 + 前/后各 2 页（最多 5 图）。
#: 当前页保持 1024；上下文页只读、降分辨率（640/JPEG 78）以省 token 与请求体。
VISION_CONTEXT_PAGES_AROUND = 2
VISION_CONTEXT_MAX_IMAGES = 5
VISION_CONTEXT_MAX_SIDE = 640
VISION_CONTEXT_JPEG_QUALITY = 78
#: 上下文页 data URL 的 LRU 容量（当前页前后各 2 页滑动；不随页数累积占用内存）
VISION_CONTEXT_IMAGE_CACHE_MAX = 8
#: task-59：前页已提交文本参考 —— 只取当前页之前 2 页（DB 当前值），控制条数与总字符数。
VISION_TEXT_CONTEXT_PAGES = 2
VISION_TEXT_CONTEXT_ROWS_PER_PAGE = 12
VISION_TEXT_CONTEXT_CHARS = 3200
VISION_TEXT_CONTEXT_ROW_CHARS = 160
#: task-59：思考耗尽（on→off）回退重试的输出预算下限：12 框 translations+corrections+order 至少 4096。
REASONING_FALLBACK_MIN_MAX_TOKENS = 4096
#: task-59：off 调用仍被 length 截断时，最多做一次预算升级；升级后不超过此值。
OFF_TRUNCATION_RETRY_MAX_TOKENS = 16384
#: task-59：思考 on 首试的「首正文」早停（秒）：流式下 45s 仍无正文 → 中止 → 自动 off 重试。
#: 仅对 on 首试生效；off 重试/已 sticky 的调用不设（避免误杀快速模式）。
THINK_FIRST_CONTENT_TIMEOUT_S = 45.0
#: task-59：on 首试虽成功但耗时 ≥ 此值（秒）→ 本 run 后续默认 off（即时性；当前页结果保留）。
REASONING_SLOW_FALLBACK_S = 90.0
#: 思考 on 阶段可触发自动 off 回退的传输错误码（首正文超时/流断/流错误）。
REASONING_FALLBACK_ERROR_CODES = frozenset(
    {"LLM_TIMEOUT", "LLM_STREAM_ERROR", "LLM_STREAM_INCOMPLETE"}
)
#: task-59：run 内 LLM 调用追踪（诊断多图/上下文/回退/耗时，不存图片本体），有界。
MAX_LLM_TRACE = 100

STAGE_ORDER = ("mark", "extract", "translate")
TOOLS: dict[str, tuple[str, ...]] = {
    "mark": ("off", "local", "llm"),
    "extract": ("off", "local", "llm"),  # task-217：local = 本地 OCR；旧 "ocr" 已弃用
    # task-124：translate 新增 text_llm / vision_llm；旧 `llm` 仍接受（= text_llm 别名）
    "translate": ("off", "text_llm", "vision_llm", "llm"),
}
STAGE_META = [
    {"id": "mark", "label": "打标", "hint": "生成文本框"},
    {"id": "extract", "label": "提取文本", "hint": "识别框内原文（本地 OCR 或视觉 LLM）"},
    {"id": "translate", "label": "翻译", "hint": "原文 → 目标语言译文"},
]
PRESETS = [
    {"id": "full", "label": "全流程", "stages": {"mark": "llm", "extract": "llm", "translate": "llm"}},
    {
        "id": "full_local",
        "label": "本地打标+LLM提取+翻译",
        "stages": {"mark": "local", "extract": "llm", "translate": "llm"},
    },
    {"id": "mark", "label": "仅打标", "stages": {"mark": "llm", "extract": "off", "translate": "off"}},
    {"id": "extract", "label": "仅提取文本", "stages": {"mark": "off", "extract": "llm", "translate": "off"}},
    {"id": "translate", "label": "仅翻译", "stages": {"mark": "off", "extract": "off", "translate": "llm"}},
]


# ---------------------------------------------------------------------------
# 请求模型（契约 §2）
# ---------------------------------------------------------------------------
class ModelRefIn(BaseModel):
    profile_id: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=300)
    reasoning: str | None = Field(default=None, max_length=20)


class PromptOverridesIn(BaseModel):
    """分层提示词覆盖：`base` / `task`；"" = 用 profile/内置默认。"""

    base: str | None = Field(default=None, max_length=MAX_PROMPT_LENGTH)
    task: str | None = Field(default=None, max_length=MAX_PROMPT_LENGTH)


class TranslateChecksIn(BaseModel):
    """多模态翻译的三项检查开关（task-311）；缺省子键回退旧 translate_check/reorder_boxes。"""

    source: bool | None = None
    boxes: bool | None = None
    order: bool | None = None
    layout: bool | None = None


class GlossaryOptionsIn(BaseModel):
    """task-48：术语库选项（独立于 translate_checks）。

    * ``mode``：off（默认）| apply（只用已审核术语）| extract_apply（同一次翻译调用顺带摘录 terms[]）；
      task-67 新增 organize_only（仅整理术语库：不翻译、不写译文；必须人工确认审核）；
      ``prepass`` P0 未实现 → 422 AUTOMATION_GLOSSARY_MODE_INVALID；
    * ``review_mode``：manual（默认；新词只进候选箱，等待审核后用纠错端点替换）|
      auto（新词自动合并采纳进项目术语库；已审核/locked 冲突不覆盖，只记冲突）；
    * ``include_pending_candidates``：是否把历史待审候选以 [候选] 注入（默认 true）；
    * ``max_entries``：注入的已审核术语条数上限 0..200（默认 80）；待审候选/本 run 新词另有小上限。
    """

    mode: str = Field(default=GLOSSARY_DEFAULT_MODE, max_length=20)
    review_mode: str = Field(default=GLOSSARY_DEFAULT_REVIEW_MODE, max_length=20)
    include_pending_candidates: bool = GLOSSARY_DEFAULT_INCLUDE_PENDING
    max_entries: int = GLOSSARY_DEFAULT_MAX_ENTRIES


class StageIn(BaseModel):
    """v2：每个阶段可带自己的 model / prompt（translate 另可带 target_language）。

    `model` 缺省 → 回退顶层 `model`（统一模型）；`prompt` 为 None/"" → 用内置默认提示词。
    """

    tool: str = "off"
    config_id: str | None = Field(default=None, max_length=STEP_CONFIG_ID_MAX_LENGTH)
    model: ModelRefIn | None = None
    prompt: str | None = Field(default=None, max_length=MAX_PROMPT_LENGTH)
    target_language: str | None = Field(default=None, max_length=64)
    #: task-311：提示词库 profile / 分层覆盖（旧自定义 prompt 仍优先、整段语义）
    prompt_profile_id: str | None = Field(default=None, max_length=64)
    prompt_overrides: PromptOverridesIn | None = None
    checks: Any = None


class StagesIn(BaseModel):
    mark: StageIn = Field(default_factory=StageIn)
    extract: StageIn = Field(default_factory=StageIn)
    translate: StageIn = Field(default_factory=StageIn)


class StepIn(BaseModel):
    """task-140：一个有序流程步骤 = 能力 tag 组合（+ 可选步骤配置引用）。

    `tags`：`mark` / `ocr` / `translate` 的合法组合（跨步骤不得重复）；`tool` 缺省→该组合默认；
    `config_id` 命中步骤配置时以 config 现值覆盖（inline 仅在 config 缺失时作快照兜底）。
    """

    config_id: str | None = Field(default=None, max_length=STEP_CONFIG_ID_MAX_LENGTH)
    tags: list[str] | None = None
    tool: str | None = Field(default=None, max_length=40)
    model: ModelRefIn | None = None
    prompt: str | None = Field(default=None, max_length=MAX_PROMPT_LENGTH)
    target_language: str | None = Field(default=None, max_length=64)
    prompt_profile_id: str | None = Field(default=None, max_length=64)
    prompt_overrides: PromptOverridesIn | None = None
    checks: Any = None


class RunOptionsIn(BaseModel):
    overwrite: Literal["fill", "overwrite"] = "fill"
    concurrency: int = 1
    #: task-233：跨页排程；auto=按 detector 配置自动选（见 `_RunContext._resolve_schedule`）。
    schedule: str = "auto"
    #: task-270：多模态翻译时同时检查框选/识别问题（edit/split/merge/delete/add）；缺省 False=旧行为
    translate_check: bool = False
    #: task-271：多模态翻译时按阅读顺序整理框（重排 source.rank）；缺省 False=旧行为
    reorder_boxes: bool = False
    #: task-311：三项独立检查（source=核对/修正原文；boxes=检查/修正框选含框内外/横竖排；order=重排）
    translate_checks: TranslateChecksIn | None = None
    #: task-311：全量 LLM 时按本轮 provenance 逐页自动跳过 source/boxes（默认 True）；false = 强制检查
    auto_skip_redundant: bool = True
    #: task-311：强制检查别名（`auto_skip_redundant=false` 等价；二者任一关闭自动跳过）
    force_checks: bool = False
    #: task-48：术语库（缺省/None = off；旧客户端零影响）
    glossary: GlossaryOptionsIn | None = None


class RunCreateIn(BaseModel):
    project_id: str = Field(min_length=1, max_length=64)
    file_ids: list[str] | None = None
    stages: StagesIn | None = None
    steps: list[StepIn] | None = None
    model: ModelRefIn | None = None
    target_language: str | None = Field(default=None, max_length=64)
    options: RunOptionsIn = Field(default_factory=RunOptionsIn)
    #: task-311：流程预设（steps/stages 都缺省时由后端按预设展开 steps + options 默认）
    preset_id: str | None = Field(default=None, max_length=64)
    #: task-311：顶层提示词库 profile / 分层覆盖（优先于步骤级；步骤级用于按步指定）
    prompt_profile_id: str | None = Field(default=None, max_length=64)
    prompt_overrides: PromptOverridesIn | None = None
    #: task-311：顶层别名（options 里的字段优先；见 `_validate_run`）
    translate_checks: TranslateChecksIn | None = None
    auto_skip_redundant: bool | None = None
    force_checks: bool | None = None
    #: task-48：顶层别名（options.glossary 优先；其次 preset options.glossary）
    glossary: GlossaryOptionsIn | None = None


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _run_id() -> str:
    return f"{PREFIX_RUN}_{new_ulid()}"


def _detector_available(detector: Any) -> bool:
    try:
        info = detector.describe()
        return bool(info.get("available")) if isinstance(info, dict) else False
    except Exception:  # noqa: BLE001 - 描述失败按不可用处理
        return False


def _get_ocr_engine() -> Any:
    """本地 OCR 引擎（`moeflow_client.ocr.get_engine()` 进程单例；task-217）。

    惰性导入：OCR 模块/可选依赖缺失、或引擎构造失败 → None（automation 其它功能不受影响）。
    不要自己 new 引擎（会绕开 OCR 设置）；测试可 monkeypatch 本函数注入假引擎。
    """
    try:
        from ..ocr import get_engine
    except Exception:  # noqa: BLE001 - 可选依赖：模块缺失按不可用处理
        return None
    try:
        return get_engine()
    except Exception:  # noqa: BLE001 - 构造失败按不可用处理
        return None


def _engine_describe(engine: Any) -> dict[str, Any] | None:
    if engine is None:
        return None
    try:
        info = engine.describe()
    except Exception:  # noqa: BLE001 - 描述失败按不可用处理
        return None
    return info if isinstance(info, dict) else None


_OCR_DESCRIBE_CACHE_TTL_S = 300.0
_OCR_DESCRIBE_CACHE: dict[str, Any] = {"engine": None, "at": 0.0, "info": None}


def _cached_ocr_describe(engine: Any) -> dict[str, Any] | None:
    """短缓存 OCR describe（一次约 3.4s；自动化选项/健康检查会被反复轮询）。

    describe() 本身不加载会话，但依赖/Provider 探测在打包环境里约 3 秒级。
    缓存 5 分钟避免每次进入在线工作区都重复等待；换引擎实例/过期立即重查。
    """
    if engine is None:
        return None
    now = time.monotonic()
    if (
        _OCR_DESCRIBE_CACHE.get("engine") is engine
        and now - float(_OCR_DESCRIBE_CACHE.get("at") or 0.0) < _OCR_DESCRIBE_CACHE_TTL_S
    ):
        info = _OCR_DESCRIBE_CACHE.get("info")
        if isinstance(info, dict):
            return info
    info = _engine_describe(engine)
    if info is not None:
        _OCR_DESCRIBE_CACHE.update({"engine": engine, "at": now, "info": info})
    return info


def _ocr_available(engine: Any) -> bool:
    info = _engine_describe(engine)
    return bool(info.get("available")) if info else False


def _ocr_unavailable_reason(engine: Any, *, info: dict[str, Any] | None = None) -> str:
    """本地 OCR 不可用的可读原因（给 503 文案 / options.local_tools.ocr.reason）。"""
    if info is None:
        info = _engine_describe(engine)
    if info is None:
        return "未安装 OCR 模块或引擎初始化失败"
    if info.get("available"):
        return ""
    if info.get("model_present") is False:
        return "OCR 模型文件缺失（models/ppocr/medium）"
    missing = info.get("missing_dependencies") or []
    if missing:
        return "缺少依赖：" + ", ".join(str(x) for x in missing)
    return str(info.get("reason") or info.get("message") or "OCR 引擎未就绪").strip() or "OCR 引擎未就绪"


def _local_availability(detector: Any, ocr_engine: Any) -> dict[str, bool]:
    """`tag_combos(local_availability=…)`：各组合 local tool 是否可用。"""
    detect_ok = _detector_available(detector)
    ocr_ok = _ocr_available(ocr_engine)
    return {"mark": detect_ok, "ocr": ocr_ok, "mark+ocr": detect_ok and ocr_ok}


def _checked_models(llm: LlmService) -> list[dict[str, Any]]:
    try:
        return list(llm.profiles.checked_models())
    except ProfileValidationError as exc:
        raise ApiError(409, "LLM_PROFILES_CORRUPT", str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - 配置文件损坏时给明确错误
        raise ApiError(409, "LLM_PROFILES_CORRUPT", f"读取 LLM 模型配置失败：{exc}") from exc


def _model_view(item: dict[str, Any]) -> dict[str, Any]:
    """`/automation/options.models` 的一条（契约字段 + 少量附加能力字段）。"""
    return {
        "profile_id": item.get("profile_id"),
        "profile_alias": item.get("profile_alias"),
        "provider": item.get("provider"),
        "provider_name": item.get("provider_name"),
        "model": item.get("model"),
        "name": item.get("name"),
        "vision": item.get("vision") is True,
        "input": list(item.get("input") or ["text"]),
        "reasoning_efforts": list(item.get("reasoning_efforts") or []),
        "reasoning_default": item.get("reasoning_default"),
        "context_window": item.get("context_window"),
        "max_tokens": item.get("max_tokens"),
    }


def _project_langs(db: Database, pid: str) -> list[str]:
    row = db.query_one("SELECT target_languages_json FROM project WHERE pid = ?", (pid,))
    if row is None:  # pragma: no cover - require_project 之后必然存在
        return []
    return views.project_target_languages(row)


def _resolve_lang(pid: str, langs: list[str], raw: str | None) -> str | None:
    """本地目标 id（`t_…`，`g_…` 旧形态）或语言 code → 语言 code。"""
    if not raw:
        return None
    for lang in langs:
        if raw == lang or raw == views.local_target_id(pid, lang):
            return lang
    return None


def _resolve_model_ref(llm: LlmService, ref: ModelRefIn) -> dict[str, Any]:
    items = _checked_models(llm)
    match = next(
        (it for it in items if it.get("profile_id") == ref.profile_id and it.get("model") == ref.model),
        None,
    )
    if match is None:
        profile = None
        try:
            profile = llm.profiles.get(ref.profile_id)
        except Exception:  # noqa: BLE001 - 非法/不存在的 profile id
            profile = None
        if profile is None:
            raise ApiError(
                422,
                "AUTOMATION_MODEL_NOT_FOUND",
                f"模型配置不存在：{ref.profile_id}（请到「设置 → 模型（LLM）」里检查）",
                profile_id=ref.profile_id,
            )
        if not getattr(profile, "enabled", True):
            raise ApiError(
                422,
                "AUTOMATION_MODEL_UNAVAILABLE",
                f"模型配置已停用：{ref.profile_id}；请启用该配置，或换一个已勾选的模型",
                profile_id=ref.profile_id,
            )
        raise ApiError(
            422,
            "AUTOMATION_MODEL_NOT_CHECKED",
            f"模型未勾选或不存在：{ref.model}（配置 {ref.profile_id}）；请到「设置 → 模型（LLM）」里勾选它",
            profile_id=ref.profile_id,
            model=ref.model,
        )
    efforts = list(match.get("reasoning_efforts") or [])
    reasoning = ref.reasoning if ref.reasoning is not None else match.get("reasoning_default")
    if ref.reasoning is not None and ref.reasoning not in efforts:
        raise ApiError(
            422,
            "AUTOMATION_REASONING_INVALID",
            f"推理档位 {ref.reasoning!r} 不在该模型支持的档位里（{efforts or '无'}）",
            allowed=efforts,
        )
    return {
        "profile_id": str(match.get("profile_id") or ref.profile_id),
        "profile_alias": match.get("profile_alias"),
        "provider": match.get("provider"),
        "model": str(match.get("model") or ref.model),
        "vision": match.get("vision") is True,
        "reasoning": reasoning,
        "reasoning_efforts": efforts,
        "max_tokens": match.get("max_tokens"),
        "context_window": match.get("context_window"),
    }


def _public_model(model: dict[str, Any] | None) -> dict[str, Any] | None:
    if model is None:
        return None
    return {
        "profile_id": model["profile_id"],
        "model": model["model"],
        "reasoning": model.get("reasoning"),
    }


@dataclass
class RunStep:
    """一个已解析的流程步骤：能力 tag 组合 + tool + 模型/提示词/目标语言（task-140）。"""

    index: int
    tags: tuple[str, ...]
    tool: str
    model: dict[str, Any] | None
    prompt: str
    target_language: str | None
    config_id: str | None = None
    #: task-311：提示词库 profile（物化后的有效内容；None = 用内置默认）+ 分层覆盖 + 步骤级 checks
    prompt_profile_id: str | None = None
    prompt_overrides: dict[str, str] = field(default_factory=lambda: {"base": "", "task": ""})
    checks: dict[str, str] | None = None
    profile: dict[str, Any] | None = None
    #: task-67：该步在「仅整理术语库」run 中被转成专用整理步骤（不翻译/不写译文）
    organize_only: bool = False

    @property
    def signature(self) -> str:
        return "+".join(self.tags)

    def echo(self, global_target: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "config_id": self.config_id,
            "tags": list(self.tags),
            "tool": self.tool,
            "model": _public_model(self.model),
            "prompt": self.prompt,
            "target_language": (global_target if "translate" in self.tags else None),
        }
        # 新字段仅在非默认时回显（旧请求 echo 保持逐字段不变）
        if self.prompt_profile_id:
            out["prompt_profile_id"] = self.prompt_profile_id
        if any(self.prompt_overrides.get(k) for k in ("base", "task")):
            out["prompt_overrides"] = {
                "base": self.prompt_overrides.get("base", ""),
                "task": self.prompt_overrides.get("task", ""),
            }
        if self.checks:
            out["checks"] = dict(self.checks)
        if self.organize_only:
            out["organize_only"] = True
        return out


@dataclass
class RunPlan:
    project_id: str
    files: list[dict[str, str]]  # [{fid, name}]
    steps: list[RunStep]  # 有序步骤（已解析）
    top_model: dict[str, Any] | None  # 顶层 model 解析结果（仅回显；可为 None）
    target_language: str | None  # 解析后的目标语言（顶层优先，步骤 target 兜底）
    overwrite: str
    concurrency: int
    #: 旧 body（stages）translate 传旧别名 `llm` 且未走 config → echo 仍写 "llm"
    legacy_llm_alias: bool = False
    #: task-233 / task-240：auto | paged | phased（仅单步 [mark,ocr]+local 生效；其它回退 paged；pipeline 已移除）
    schedule: str = "auto"
    #: task-235：项目原文语言（`project.source_language`）→ 本地 OCR 按语言选 rec 模型
    #: （`ko` / `ko-KR` → Korean rec；其余/None → 默认 PP-OCRv6 medium rec）
    source_language: str | None = None
    #: task-270：多模态翻译同时检查框选/识别问题（False=旧行为）
    translate_check: bool = False
    #: task-271：多模态翻译按阅读顺序整理框（False=不改顺序）
    reorder_boxes: bool = False
    #: task-311：三项独立检查最终生效值（已按 text_llm / 内嵌组合步禁用）；`translate_check`=source||boxes
    checks: dict[str, bool] = field(default_factory=lambda: {"source": False, "boxes": False, "order": False})
    #: 是否由新字段（translate_checks / 步骤 checks）驱动（用于 echo）
    checks_explicit: bool = False
    #: 内嵌检查（[mark,ocr,translate] 等组合步）：无独立 translate checks
    embedded_checks: bool = False
    auto_skip_redundant: bool = True
    force_checks: bool = False
    preset_id: str | None = None
    prompt_profile_id: str | None = None
    #: task-48：术语库计划（effective；缺省 off）
    glossary: GlossaryPlan = field(default_factory=GlossaryPlan)

    def request_echo(self) -> dict[str, Any]:
        steps_echo = [step.echo(self.target_language) for step in self.steps]
        stages_echo = derive_stages_view(steps_echo)  # 旧 stages 派生视图（仅展示；无 config_id）
        for entry in stages_echo.values():
            entry.pop("config_id", None)
        if self.legacy_llm_alias and stages_echo["translate"]["tool"] != "off":
            stages_echo["translate"]["tool"] = "llm"
        options_echo: dict[str, Any] = {
            "overwrite": self.overwrite,
            "concurrency": self.concurrency,
        }
        if self.schedule != "auto":
            # 默认 auto 不在 echo 里多塞字段（保持旧 request echo 契约）；显式指定时回显
            options_echo["schedule"] = self.schedule
        if self.translate_check:
            options_echo["translate_check"] = True
        if self.reorder_boxes:
            options_echo["reorder_boxes"] = True
        if self.checks_explicit:
            options_echo["translate_checks"] = {key: bool(self.checks.get(key)) for key in CHECK_KEYS}
            # 旧镜像字段（兼容旧前端/旧脚本）：translate_check = source||boxes；reorder_boxes = order
            if self.translate_check:
                options_echo["translate_check"] = True
            else:
                options_echo.pop("translate_check", None)
            if self.reorder_boxes:
                options_echo["reorder_boxes"] = True
            else:
                options_echo.pop("reorder_boxes", None)
            if self.embedded_checks:
                options_echo["checks_embedded"] = True
        if not self.auto_skip_redundant:
            options_echo["auto_skip_redundant"] = False
        if self.force_checks:
            options_echo["force_checks"] = True
        # task-48：只有请求/预设显式给了 glossary 才回显（旧请求 echo 保持逐字段不变）
        if self.glossary.requested:
            options_echo["glossary"] = self.glossary.echo()
        body: dict[str, Any] = {
            "file_ids": [item["fid"] for item in self.files],
            "steps": steps_echo,
            "stages": stages_echo,
            "model": _public_model(self.top_model),
            "target_language": self.target_language,
            "options": options_echo,
        }
        if self.preset_id:
            body["preset_id"] = self.preset_id
        if self.prompt_profile_id:
            body["prompt_profile_id"] = self.prompt_profile_id
        return body


#: 旧 stages 入参 tool 合法集（v1 兼容；旧 bar 还在用）
_LEGACY_STAGE_TOOLS: dict[str, tuple[str, ...]] = {
    "mark": ("off", "local", "llm"),
    "extract": ("off", "local", "llm"),  # task-217：local = 本地 OCR（旧 "ocr" 别名已弃用）
    "translate": ("off", "text_llm", "vision_llm", "llm"),
}
_STEP_LABELS = {"mark": "打标", "ocr": "OCR", "translate": "翻译"}


def _step_api_error(exc: ApiError, *, step_index: int, tags: list[str]) -> ApiError:
    """给下层 ApiError 补上 step/tags/stage(=签名) 上下文，保留原 code/status/extra。"""
    sig = "+".join(tags)
    extra = dict(exc.extra)
    extra["stage"] = sig
    extra["step"] = step_index
    extra["tags"] = list(tags)
    return ApiError(exc.status_code, exc.code, exc.message, **extra)


def _validate_run(
    db: Database,
    llm: LlmService,
    detector: Any,
    payload: RunCreateIn,
    step_store: StepConfigStore | None = None,
    ocr_engine: Any = None,
    preset_store: Any = None,
    profile_store: PromptProfileStore | None = None,
) -> RunPlan:
    if ocr_engine is None:
        ocr_engine = _get_ocr_engine()
    project = require_project(db, payload.project_id)
    pid = str(project["pid"])
    # task-235：项目原文语言（本地 OCR 选 rec 模型用；未知/空 → 默认 medium）
    source_language = str(project["source_language"] or "").strip() or None

    # -- 文件：缺省 = 整个项目全部图片（与 FileList 同序） -------------------
    if payload.file_ids is None:
        rows = db.query_all(
            "SELECT fid, name FROM file WHERE pid = ? AND type = ? "
            "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
            (pid, FILE_TYPE_IMAGE),
        )
        files = [{"fid": str(r["fid"]), "name": str(r["name"] or "")} for r in rows]
        if not files:
            raise ApiError(422, "AUTOMATION_NO_FILES", "项目里还没有图片页，无法自动处理")
    else:
        if len(payload.file_ids) == 0:
            raise ApiError(422, "AUTOMATION_NO_FILES", "file_ids 为空：至少选择一页")
        if len(payload.file_ids) > 2000:
            raise ApiError(422, "AUTOMATION_TOO_MANY_FILES", "单次最多处理 2000 页")
        seen: set[str] = set()
        files = []
        for fid in payload.file_ids:
            if not isinstance(fid, str) or not fid.strip():
                raise ApiError(422, "AUTOMATION_FILE_INVALID", "file_ids 里包含空/非法 id")
            if fid in seen:
                continue
            seen.add(fid)
            row = require_file(db, fid)  # 非法 id → 400；不存在 → 404
            if str(row["pid"]) != pid:
                raise ApiError(
                    422,
                    "AUTOMATION_FILE_NOT_IN_PROJECT",
                    f"文件不属于该项目：{fid}",
                    file_id=fid,
                )
            if int(row["type"]) != FILE_TYPE_IMAGE:
                raise ApiError(
                    422,
                    "AUTOMATION_FILE_NOT_IMAGE",
                    f"不是图片页，不能自动处理：{row['name']}（{fid}）",
                    file_id=fid,
                )
            files.append({"fid": fid, "name": str(row["name"] or "")})

    # -- 入参 → 待校验步骤（task-140/311：steps[] 为主；preset_id 可展开；旧 stages 兼容） ----
    preset_id = str(payload.preset_id or "").strip() or None
    preset_options: dict[str, Any] = {}
    legacy_mode = False
    stages = payload.stages or StagesIn()
    config_lookup = step_store.get_raw if step_store is not None else None
    legacy_llm_alias = False
    if payload.steps is None and payload.stages is None and preset_id:
        # task-311：只给 preset_id → 后端按预设展开 steps（含 config 现值解析）+ options 默认
        if preset_store is None:
            raise ApiError(404, "PRESET_NOT_FOUND", f"流程预设不存在: {preset_id}")
        try:
            preset_raw = preset_store.get_preset(preset_id)
        except PresetNotFoundError as exc:
            raise ApiError(404, "PRESET_NOT_FOUND", str(exc)) from exc
        configs = {c["id"]: c for c in step_store.all_raw()} if step_store is not None else {}
        preset_resolved = resolve_preset(preset_raw, configs)
        raw_steps = [s for s in (preset_resolved.get("steps") or []) if isinstance(s, dict)]
        preset_options = preset_raw.get("options") if isinstance(preset_raw.get("options"), dict) else {}
        if not raw_steps:
            raise ApiError(422, "AUTOMATION_NO_STAGES", "流程预设里没有可执行步骤")
    elif payload.steps is not None:
        if len(payload.steps) == 0:
            raise ApiError(422, "AUTOMATION_NO_STAGES", "至少配置一个流程步骤（steps 不能为空）")
        if len(payload.steps) > 20:
            raise ApiError(422, "AUTOMATION_TOO_MANY_STEPS", "单个流程最多 20 个步骤")
        raw_steps: list[dict[str, Any]] = [s.model_dump() for s in payload.steps]
    else:
        legacy_mode = True
        # 旧 stages 先按 v1 规则校验 tool（保持旧错误 code/消息），再转换
        for stage in STAGE_ORDER:
            raw_stage = getattr(stages, stage)
            raw_tool = str(raw_stage.tool or "off").strip().lower()
            if stage == "extract" and raw_tool == "ocr":
                raise ApiError(
                    422,
                    "AUTOMATION_TOOL_UNAVAILABLE",
                    "旧工具名 extract=ocr 已弃用，请改用 extract=local（本地 OCR，PP-OCRv6 medium）；"
                    "或改用视觉 LLM / 先关闭该阶段",
                    stage=stage,
                    tool=raw_tool,
                )
            if raw_tool not in _LEGACY_STAGE_TOOLS[stage]:
                if stage == "extract":
                    raise ApiError(
                        422,
                        "AUTOMATION_TOOL_INVALID",
                        f"阶段 {stage} 不支持工具 {raw_tool!r}（可选：{' / '.join(_LEGACY_STAGE_TOOLS[stage])}）",
                        stage=stage,
                        tool=raw_tool,
                    )
                raise ApiError(
                    422,
                    "AUTOMATION_TOOL_INVALID",
                    f"阶段 {stage} 不支持工具 {raw_tool!r}（可选：{' / '.join(_LEGACY_STAGE_TOOLS[stage])}）",
                    stage=stage,
                    tool=raw_tool,
                )
        tr_raw = stages.translate
        if str(tr_raw.tool or "").strip().lower() == "llm" and not (tr_raw.config_id or "").strip():
            legacy_llm_alias = True  # 旧别名 text_llm：回显保持旧值 "llm"
        raw_steps = convert_stages_to_steps(stages, config_lookup)
        if not raw_steps:
            raise ApiError(422, "AUTOMATION_NO_STAGES", "至少选择一个阶段（打标 / 提取文本 / 翻译）或步骤")

    # -- 逐步骤解析/校验：tags、去重、tool、模型、目标语言 -----------------------
    top_model = _resolve_model_ref(llm, payload.model) if payload.model is not None else None
    top_profile_id = str(payload.prompt_profile_id or "").strip() or None
    top_overrides = (
        {
            "base": payload.prompt_overrides.base or "",
            "task": payload.prompt_overrides.task or "",
        }
        if payload.prompt_overrides is not None
        else {"base": "", "task": ""}
    )
    # task-67：提前判断是否「仅整理术语库」——命中时，不执行的 mark/extract 等步骤不再做
    # 本地工具可用性/模型/提示词 profile 校验（仍校验 tags/tool 合法性）；最终 glossary 解析在下方统一做
    # （显式 auto → 422 等错误仍在那里报）。
    early_glossary_raw: Any = None
    if payload.options.glossary is not None:
        early_glossary_raw = payload.options.glossary
    elif payload.glossary is not None:
        early_glossary_raw = payload.glossary
    elif isinstance(preset_options.get("glossary"), dict):
        early_glossary_raw = preset_options.get("glossary")
    _early_mode_raw = early_glossary_raw
    if hasattr(_early_mode_raw, "model_dump"):
        _early_mode_raw = _early_mode_raw.model_dump()
    # 只读 mode（不在这里抛 auto→422：让下方统一解析按既有顺序报出准确错误码/消息）
    early_organize_requested = (
        isinstance(_early_mode_raw, dict)
        and str(_early_mode_raw.get("mode") or "").strip().lower() == "organize_only"
    )

    resolved_steps: list[RunStep] = []
    seen_tags: dict[str, int] = {}
    for index, raw in enumerate(raw_steps):
        if not isinstance(raw, dict):
            raise ApiError(422, "AUTOMATION_STEP_INVALID", f"第 {index + 1} 个步骤必须是对象", step=index)
        config_id = raw.get("config_id")
        config_id = str(config_id).strip() if config_id is not None else None
        cfg: dict[str, Any] | None = None
        if config_id and step_store is not None:
            found = step_store.get_raw(config_id)
            if isinstance(found, dict):
                cfg = found
        if cfg is not None:
            raw_tags = cfg.get("tags")
            raw_tool = cfg.get("tool")
            raw_model = cfg.get("model")
            raw_prompt = cfg.get("prompt")
            raw_target = cfg.get("target_language")
            cfg_over = cfg.get("prompt_overrides") if isinstance(cfg.get("prompt_overrides"), dict) else {}
            raw_over = {
                "base": str(cfg_over.get("base") or (raw.get("prompt_overrides") or {}).get("base") or ""),
                "task": str(cfg_over.get("task") or (raw.get("prompt_overrides") or {}).get("task") or ""),
            }
            raw_profile = cfg.get("prompt_profile_id") or raw.get("prompt_profile_id")
            raw_checks = cfg.get("checks") if cfg.get("checks") is not None else raw.get("checks")
        else:
            raw_tags = raw.get("tags")
            raw_tool = raw.get("tool")
            raw_model = raw.get("model")
            raw_prompt = raw.get("prompt")
            raw_target = raw.get("target_language")
            raw_over = raw.get("prompt_overrides") or {}
            raw_profile = raw.get("prompt_profile_id")
            raw_checks = raw.get("checks")

        if raw_tags is None:
            raise ApiError(
                422,
                "AUTOMATION_TAGS_INVALID",
                f"第 {index + 1} 步缺少 tags（或提供可命中的 config_id）",
                step=index,
            )
        try:
            tags = canonical_tags(raw_tags)
        except ValueError as exc:
            raise ApiError(
                422,
                "AUTOMATION_TAGS_INVALID",
                f"第 {index + 1} 步 tags 不合法：{exc}",
                step=index,
            ) from exc
        sig = "+".join(tags)
        for tag in tags:
            if tag in seen_tags:
                prev = seen_tags[tag]
                raise ApiError(
                    422,
                    "AUTOMATION_DUPLICATE_TAG",
                    f"tag 重复：{tag}（第 {index + 1} 步与第 {prev + 1} 步）；同一流程里每个 tag 只能用一次",
                    tag=tag,
                    step_indices=[prev, index],
                )
            seen_tags[tag] = index
        try:
            tool = resolve_step_tool(tags, raw_tool)
        except ValueError as exc:
            raise ApiError(
                422,
                "AUTOMATION_TOOL_INVALID",
                f"第 {index + 1} 步（{sig}）：{exc}",
                step=index,
                tags=tags,
            ) from exc
        # 仅整理 run 不会执行非 translate 步：跳过它们的可用性/模型校验（保持校验宽松，避免多余前置阻止整理）
        skip_unused_step = bool(early_organize_requested and "translate" not in tags)
        if tool == "local" and not skip_unused_step:
            if "mark" in tags and not _detector_available(detector):
                raise ApiError(
                    503,
                    "AUTOMATION_TOOL_UNAVAILABLE",
                    "本地框选不可用：框选模型缺失或未安装 onnxruntime（可改用视觉 LLM，或先装好框选依赖）",
                    stage=sig,
                    step=index,
                    tags=tags,
                    tool="local",
                )
            if "ocr" in tags and not _ocr_available(ocr_engine):
                raise ApiError(
                    503,
                    "AUTOMATION_TOOL_UNAVAILABLE",
                    f"本地 OCR 不可用：{_ocr_unavailable_reason(ocr_engine)}"
                    "（可改用视觉 LLM，或先在「本地工具」里检查 OCR 状态/模型）",
                    stage=sig,
                    step=index,
                    tags=tags,
                    tool="local",
                )
        model: dict[str, Any] | None = None
        if tool != "local" and not skip_unused_step:
            ref_obj: ModelRefIn | None = None
            if isinstance(raw_model, dict):
                try:
                    ref_obj = ModelRefIn(**raw_model)
                except Exception as exc:  # noqa: BLE001 - Pydantic ValidationError
                    raise ApiError(
                        422,
                        "AUTOMATION_MODEL_REQUIRED",
                        f"第 {index + 1} 步（{sig}）的模型引用不完整：{exc}",
                        stage=sig,
                        step=index,
                        tags=tags,
                    ) from exc
            elif raw_model is not None:
                raise ApiError(
                    422,
                    "AUTOMATION_MODEL_REQUIRED",
                    f"第 {index + 1} 步（{sig}）的模型引用格式不正确",
                    stage=sig,
                    step=index,
                    tags=tags,
                )
            try:
                resolved_model = _resolve_model_ref(llm, ref_obj) if ref_obj is not None else top_model
            except ApiError as exc:
                raise _step_api_error(exc, step_index=index, tags=tags) from exc
            if resolved_model is None:
                raise ApiError(
                    422,
                    "AUTOMATION_MODEL_REQUIRED",
                    f"第 {index + 1} 步（{sig}）已启用 LLM，但还没有选择模型；请为该步骤选择模型，或开启「统一模型」"
                    + "".join(f"（{_STEP_LABELS.get(t, t)}）" for t in tags),
                    stage=sig,
                    step=index,
                    tags=tags,
                )
            needs_vision = tool in ("llm", "vision_llm")
            if needs_vision and not resolved_model.get("vision"):
                raise ApiError(
                    422,
                    "AUTOMATION_MODEL_NOT_VISION",
                    f"第 {index + 1} 步（{sig}）的模型不支持图片（{resolved_model.get('model')}），请换一个视觉模型；"
                    "含 mark/ocr 或 vision_llm 的步骤只能选带视觉标记的已勾选模型",
                    stage=sig,
                    step=index,
                    tags=tags,
                    profile_id=resolved_model.get("profile_id"),
                    model=resolved_model.get("model"),
                )
            model = resolved_model
        prompt = "" if raw_prompt is None else str(raw_prompt)
        target: str | None = None
        if "translate" in tags and raw_target is not None:
            target = str(raw_target).strip() or None
        # task-311：步骤级 checks（auto|on|off|embedded）；非 translate 步忽略
        step_checks: dict[str, str] | None = None
        if "translate" in tags and raw_checks is not None and not early_organize_requested:
            try:
                step_checks = normalize_checks_spec(raw_checks)
            except ValueError as exc:
                raise ApiError(
                    422,
                    "AUTOMATION_CHECKS_INVALID",
                    f"第 {index + 1} 步（{sig}）的 checks 不合法：{exc}",
                    stage=sig,
                    step=index,
                    tags=tags,
                ) from exc
        # task-311：提示词库 profile（仅 LLM 步；显式 id 才回显，未给则用存储/内置 pp_default）
        explicit_profile = top_profile_id or (
            str(raw_profile).strip() if raw_profile else None
        )
        step_profile: dict[str, Any] | None = None
        # 仅整理 run 不执行翻译 prompt（专用整理 prompt），提示词 profile/overrides 不参与 → 不校验其存在/内容
        if tool != "local" and not skip_unused_step and not early_organize_requested:
            wanted_profile = explicit_profile or DEFAULT_PROFILE_ID
            if profile_store is not None:
                eff = profile_store.get_effective(wanted_profile)
                if eff is None:
                    raise ApiError(
                        422,
                        "AUTOMATION_PROMPT_PROFILE_NOT_FOUND",
                        f"第 {index + 1} 步（{sig}）引用的提示词配置不存在：{wanted_profile}",
                        stage=sig,
                        step=index,
                        tags=tags,
                        profile_id=wanted_profile,
                    )
            elif wanted_profile == DEFAULT_PROFILE_ID:
                eff = materialize_profile(None)
            else:
                raise ApiError(
                    422,
                    "AUTOMATION_PROMPT_PROFILE_NOT_FOUND",
                    f"第 {index + 1} 步（{sig}）引用的提示词配置不存在：{wanted_profile}",
                    stage=sig,
                    step=index,
                    tags=tags,
                    profile_id=wanted_profile,
                )
            step_profile = eff
        resolved_steps.append(
            RunStep(
                index=index,
                tags=tuple(tags),
                tool=tool,
                model=model,
                prompt=prompt,
                target_language=target,
                config_id=config_id,
                prompt_profile_id=explicit_profile,
                prompt_overrides=merge_prompt_overrides(raw_over, top_overrides),
                checks=step_checks,
                profile=step_profile,
            )
        )

    # -- 目标语言（有 translate 步骤必须选；必须是项目目标语言之一；顶层优先、步骤 target 兜底） --
    langs = _project_langs(db, pid)
    translate_on = "translate" in seen_tags
    step_target = next(
        (s.target_language for s in resolved_steps if "translate" in s.tags and s.target_language),
        None,
    )
    raw_target = payload.target_language or step_target
    target_language: str | None = None
    if translate_on:
        if not raw_target:
            raise ApiError(
                422,
                "AUTOMATION_TARGET_LANGUAGE_REQUIRED",
                "仅整理术语库需要选择目标语言" if early_organize_requested else "翻译步骤需要选择目标语言",
            )
        resolved_lang = _resolve_lang(pid, langs, raw_target)
        if resolved_lang is None:
            raise ApiError(
                422,
                "AUTOMATION_TARGET_LANGUAGE_INVALID",
                f"目标语言不在项目的目标语言里：{raw_target}（已配置：{langs}）",
                allowed=langs,
            )
        target_language = resolved_lang
    elif raw_target:
        target_language = _resolve_lang(pid, langs, raw_target) or raw_target

    # -- 数据前提：有 translate 且**没有任何步骤含 mark tag** → 所选范围必须已有 source（框） -----
    # task-67：仅整理术语库不执行 mark/translate；无原文/无既有译文的页逐页跳过并 warning（不在此 422）
    if translate_on and "mark" not in seen_tags and not early_organize_requested:
        fids = [item["fid"] for item in files]
        sources_in_range = 0
        if fids:
            placeholders = ", ".join("?" for _ in fids)
            row = db.query_one(
                f"SELECT COUNT(*) AS c FROM source WHERE fid IN ({placeholders})",  # noqa: S608 - 占位符
                tuple(fids),
            )
            sources_in_range = int(row["c"] or 0) if row is not None else 0
        if sources_in_range == 0:
            raise ApiError(
                422,
                "AUTOMATION_NO_SOURCES",
                "当前所选页面没有标注（文本框），无法跳过打标直接翻译；请先加上含「打标」的步骤，或先给页面打标后再试",
                files=len(fids),
                sources=0,
            )

    # -- options ------------------------------------------------------------
    if not (1 <= int(payload.options.concurrency) <= MAX_CONCURRENCY):
        raise ApiError(
            422,
            "AUTOMATION_CONCURRENCY_INVALID",
            f"concurrency 必须在 1~{MAX_CONCURRENCY} 之间，收到 {payload.options.concurrency}",
        )
    schedule = str(payload.options.schedule or "auto").strip().lower()
    if schedule not in SCHEDULE_IDS:
        raise ApiError(
            422,
            "AUTOMATION_SCHEDULE_INVALID",
            f"schedule 必须是 {' / '.join(SCHEDULE_IDS)} 之一，收到 {payload.options.schedule!r}",
        )

    # -- task-311：三项检查解析（options 显式 > 顶层显式 > 翻译步 checks > 旧字段） --------
    translate_step = next((s for s in resolved_steps if "translate" in s.tags), None)
    embedded_checks = bool(translate_step is not None and len(translate_step.tags) > 1)
    explicit_checks = (
        payload.options.translate_checks
        if payload.options.translate_checks is not None
        else payload.translate_checks
    )
    step_checks = translate_step.checks if translate_step is not None else None
    legacy_tc = bool(payload.options.translate_check)
    legacy_ro = bool(payload.options.reorder_boxes)
    if embedded_checks:
        checks = {"source": False, "boxes": False, "order": False}
        checks_explicit = explicit_checks is not None or step_checks is not None
    else:
        checks, from_new = resolve_translate_checks(
            explicit=explicit_checks,
            step_checks=step_checks,
            legacy_translate_check=legacy_tc,
            legacy_reorder_boxes=legacy_ro,
        )
        checks_explicit = bool(from_new)
    if translate_step is not None and translate_step.tool == "text_llm":
        # 文字翻译无图：三项检查一律禁用（服务端忽略请求；不调用检查/重排）
        checks = {"source": False, "boxes": False, "order": False}
    translate_check_flag = bool(checks["source"] or checks["boxes"])
    reorder_flag = bool(checks["order"])

    # -- task-48：术语库（options.glossary > 顶层 glossary > 预设 options.glossary；缺省 off） --
    glossary_raw: Any = early_glossary_raw
    try:
        glossary_plan = resolve_glossary_plan(
            glossary_raw,
            requested=glossary_raw is not None,
            translate_on=translate_on,
            translate_tool=translate_step.tool if translate_step is not None else None,
        )
    except GlossaryOptionsError as exc:
        raise ApiError(422, exc.code, str(exc)) from exc

    # -- task-67：仅整理术语库（不翻译）------------------------------------------
    # 需要保留 translate 步：只借它确定目标语言、模型与输入方式（多模态/文字）；
    # 不执行任何翻译/打标/OCR 步，不写 source/translation/corrections，也不做译文 repair/顺序纠正。
    organize_only_run = bool(glossary_plan.organize_on)
    if organize_only_run:
        if translate_step is None:
            raise ApiError(
                422,
                "AUTOMATION_GLOSSARY_ORGANIZE_REQUIRES_TRANSLATE",
                "仅整理术语库（不翻译）需要保留「自动翻译」步骤，用于选择目标语言、模型与多模态/文字方式；"
                "不会真正执行翻译",
            )
        # 翻译检查/重排全部关闭（仅整理不检查译文/框选/顺序）
        checks = {"source": False, "boxes": False, "order": False}
        checks_explicit = False
        embedded_checks = False
        translate_check_flag = False
        reorder_flag = False
        translate_step.organize_only = True
        # 只保留这一个整理步骤：mark/extract 等不执行，也不进入 step_stats/报告
        resolved_steps = [translate_step]

    fields_set = set(payload.options.model_fields_set)
    overwrite = payload.options.overwrite
    if "overwrite" not in fields_set and preset_options.get("overwrite") in ("fill", "overwrite"):
        overwrite = str(preset_options["overwrite"])
    concurrency = int(payload.options.concurrency)
    if "concurrency" not in fields_set:
        try:
            preset_concurrency = int(preset_options.get("concurrency", concurrency))
            if 1 <= preset_concurrency <= MAX_CONCURRENCY:
                concurrency = preset_concurrency
        except (TypeError, ValueError):
            pass
    if "auto_skip_redundant" in fields_set:
        auto_skip_redundant = bool(payload.options.auto_skip_redundant)
    elif payload.auto_skip_redundant is not None:
        auto_skip_redundant = bool(payload.auto_skip_redundant)
    elif isinstance(preset_options.get("auto_skip_redundant"), bool):
        auto_skip_redundant = bool(preset_options["auto_skip_redundant"])
    else:
        auto_skip_redundant = True
    if "force_checks" in fields_set:
        force_checks = bool(payload.options.force_checks)
    elif payload.force_checks is not None:
        force_checks = bool(payload.force_checks)
    else:
        force_checks = False

    return RunPlan(
        project_id=pid,
        files=files,
        steps=resolved_steps,
        top_model=top_model,
        target_language=target_language,
        overwrite=overwrite,
        concurrency=concurrency,
        legacy_llm_alias=legacy_llm_alias,
        schedule=schedule,
        source_language=source_language,
        translate_check=translate_check_flag,
        reorder_boxes=reorder_flag,
        checks=checks,
        checks_explicit=checks_explicit,
        embedded_checks=embedded_checks,
        auto_skip_redundant=auto_skip_redundant,
        force_checks=force_checks,
        preset_id=preset_id,
        prompt_profile_id=top_profile_id,
        glossary=glossary_plan,
    )


# ---------------------------------------------------------------------------
# 提示词 & 输出解析
# ---------------------------------------------------------------------------
#: 内置默认提示词（唯一真相 = `automation/presets.py::DEFAULT_PROMPTS`；`GET /automation/presets.default_prompts` 原样下发）。
#: 模块级别名保留（旧代码/测试/脚本引用 `api.automation.MARK_SYSTEM` 等）。
MARK_SYSTEM = DEFAULT_PROMPTS["mark"]
EXTRACT_SYSTEM = DEFAULT_PROMPTS["extract"]
TRANSLATE_SYSTEM = DEFAULT_PROMPTS["translate_text"]
TRANSLATE_VISION_SYSTEM = DEFAULT_PROMPTS["translate_vision"]

MARK_USER = "请分析这一页图片，输出 JSON。"


_THINK_BLOCK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.IGNORECASE | re.DOTALL)


def _strip_think_blocks(text: str) -> str:
    """去掉正文里混入的 `<think>…</think>` 段（**不用于 reasoning 通道**：思考本身常带标签）。"""
    raw = text or ""
    if not raw.strip():
        return ""
    raw = _THINK_BLOCK_RE.sub("", raw)
    lowered = raw.lower()
    if "</think" in lowered:  # 只有闭合标签（模板注入了开启标签）→ 取最后一个闭合标签之后的正文
        idx = lowered.rfind("</think")
        end = raw.find(">", idx)
        if end >= 0:
            raw = raw[end + 1 :]
    return re.sub(r"</?think(?:ing)?>", "", raw, flags=re.IGNORECASE).strip()


def _iter_json_objects(text: str):
    """按出现顺序产出文本里**完整**的顶层 JSON 对象（`raw_decode`，不要求整段都是 JSON）。"""
    decoder = json.JSONDecoder()
    raw = text or ""
    index = 0
    while True:
        start = raw.find("{", index)
        if start < 0:
            return
        try:
            value, end = decoder.raw_decode(raw, start)
        except json.JSONDecodeError:
            index = start + 1
            continue
        if isinstance(value, dict):
            yield value
            index = end
        else:  # pragma: no cover - raw_decode 从 `{` 开始只会得到 dict 或抛错
            index = start + 1


def _extract_json_object(text: str) -> dict[str, Any]:
    """从 LLM **正文**里取一个 JSON 对象（容忍 think 标签 / ```json 围栏 / 前后废话 / 多个对象）。"""
    raw = _strip_think_blocks(text)
    if not raw:
        raise ValueError("空输出")
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        for candidate in _iter_json_objects(raw):
            return candidate
        if "{" not in raw or "}" not in raw:
            raise ValueError("没有找到 JSON 对象") from None
        raise ValueError("JSON 解析失败: 没有完整的 JSON 对象") from None
    if not isinstance(value, dict):
        raise ValueError("顶层不是 JSON 对象")
    return value


def _extract_json_from_reasoning(text: str) -> dict[str, Any]:
    """从 reasoning/thinking 通道**安全恢复** JSON：只接受完整 JSON 对象（取首个）。

    * 不剥离 think 标签（reasoning 通道本身可能被标签包裹）；
    * 容忍代码围栏 / 前后说明；坏 JSON / 没有 JSON → 抛 `ValueError`（调用方继续报清楚的错）。
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("空输出")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        pass
    else:
        if isinstance(value, dict):
            return value
        raise ValueError("顶层不是 JSON 对象")
    for candidate in _iter_json_objects(raw):
        return candidate
    raise ValueError("没有找到 JSON 对象")


def _bbox_to_rect(raw: Any) -> list[float] | None:
    """`[x0,y0,x1,y1]`（任意角）→ 合法 8 浮点矩形；退化/非法返回 None。"""
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        return None
    x0, x1 = sorted((max(0.0, min(1.0, x0)), max(0.0, min(1.0, x1))))
    y0, y1 = sorted((max(0.0, min(1.0, y0)), max(0.0, min(1.0, y1))))
    if x1 - x0 < 0.004 or y1 - y0 < 0.004:
        return None
    rect = [x0, y0, x1, y0, x1, y1, x0, y1]
    try:
        return canonical_rect_vertices(rect)
    except BoxGeometryError:
        return None


def _position_type(value: Any) -> int:
    """IN=1 / OUT=2（默认 IN）。"""
    if isinstance(value, bool):
        return 1
    if isinstance(value, (int, float)):
        return 2 if int(value) == 2 else 1
    text = str(value or "").strip().upper()
    return 2 if text in {"2", "OUT", "OUTSIDE", "OUTER", "TEXT_FREE"} else 1


def _confidence(value: Any, *, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return max(0.0, min(1.0, number))


def _normalize_mark_boxes(parsed: dict[str, Any]) -> list[dict[str, Any]]:
    """LLM 打标结果 → `[{vertices, content, position_type, text_direction, confidence}]`。

    task-311：**保留模型返回顺序**（数组顺序=阅读顺序，按 prompt 的 reading_direction；不再按 y/x 重排，
    否则 RTL 漫画/多分镜的"从右到左"会被抹掉）；并落 `direction` → `text_direction`。
    """
    raw_boxes = parsed.get("boxes")
    if raw_boxes is None:
        # task-140 组合步骤：模型没按约定 JSON 输出时不要静默当空（否则 overwrite 会误删旧框）
        raise ValueError('缺少 boxes 字段（需要 {"boxes":[...]})')
    if not isinstance(raw_boxes, list):
        raise ValueError("boxes 字段不是数组")
    out: list[dict[str, Any]] = []
    for item in raw_boxes:
        if not isinstance(item, dict):
            continue
        rect = _bbox_to_rect(item.get("bbox"))
        if rect is None:
            continue
        _has_dir, direction = _parse_direction(
            item.get("direction") if "direction" in item else item.get("text_direction")
        )
        out.append(
            {
                "vertices": rect,
                "content": str(item.get("text") or "").strip(),
                "position_type": _position_type(item.get("position")),
                "text_direction": direction if _has_dir else None,
                "confidence": _confidence(item.get("confidence"), default=1.0),
            }
        )
    return out


def _normalize_local_boxes(result: dict[str, Any]) -> list[dict[str, Any]]:
    """本地框选 `detect_bytes` 结果 → 同构 boxes（按 y/x 排序；task-217 消费 `position_type`）。

    task-215/neko-detect：RT-DETRv2 输出 `text_bubble`→`position_type=1`（框内）、
    `text_free`→`position_type=2`（框外）；旧引擎没有该字段时按 1（框内）兜底。
    """
    out: list[dict[str, Any]] = []
    for item in list(result.get("boxes") or []):
        if not isinstance(item, dict):
            continue
        vertices = item.get("vertices")
        try:
            rect = canonical_rect_vertices(vertices)
        except BoxGeometryError:
            continue
        out.append(
            {
                "vertices": rect,
                "content": "",
                "position_type": _position_type(item.get("position_type", 1)),
                "confidence": _confidence(item.get("confidence"), default=0.0),
            }
        )
    out.sort(key=lambda b: (round(b["vertices"][1], 6), round(b["vertices"][0], 6)))
    return out


def _encode_vision_image(
    data: bytes, *, max_side: int = VISION_MAX_SIDE, quality: int = VISION_JPEG_QUALITY
) -> str:
    """原图字节 → `data:image/jpeg;base64,…`（默认最长边 1024，JPEG 82）。

    task-59：上下文页传 `max_side=VISION_CONTEXT_MAX_SIDE` / `quality=VISION_CONTEXT_JPEG_QUALITY`（低清只读）。
    """
    with Image.open(io.BytesIO(data)) as raw:
        image = raw.convert("RGB")
        width, height = image.size
        longest = max(width, height)
        if longest > max_side:
            scale = max_side / float(longest)
            image = image.resize(
                (max(1, round(width * scale)), max(1, round(height * scale))), Image.LANCZOS
            )
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _extract_prompt_user(boxes: list[dict[str, Any]]) -> str:
    lines = []
    for index, box in enumerate(boxes):
        v = box["vertices"]
        if not isinstance(v, (list, tuple)) or len(v) != 8:
            v = [0.0] * 8  # 点模式/无框的 source：给零框占位（真实框来自 mark 时必有 8 浮点）
        position = "IN" if int(box.get("position_type") or 1) == 1 else "OUT"
        direction = str(box.get("text_direction") or "auto")
        lines.append(
            f"{index}: bbox=[{v[0]:.4f},{v[1]:.4f},{v[2]:.4f},{v[5]:.4f}] "
            f"position={position} direction={direction} "
            f'text="{_vision_check_quote(box.get("content") or "")}"'
        )
    return (
        "文本框列表（编号 i: 归一化 bbox；position=IN/OUT；direction=vertical/horizontal/auto；text=当前原文，可为空）：\n"
        + "\n".join(lines)
        + "\n请逐个识别框内的原文文字，只输出 JSON。"
    )


def _translate_prompt_user(items: list[dict[str, str]], lang: str) -> str:
    name = views.language_obj(lang).get("i18n_name") or lang
    lines = [f"{index}: {item['text']}" for index, item in enumerate(items)]
    return (
        f"目标语言：{name}（{lang}）\n待翻译原文列表（编号: 原文）：\n"
        + "\n".join(lines)
        + "\n请逐条翻译并只输出 JSON。"
    )


def _translate_vision_prompt_user(
    boxes: list[dict[str, Any]],
    lang: str,
    *,
    vision_context: str = "",
    vision_tail: str = "",
) -> str:
    """图片翻译（legacy/all-off）的 user 消息：目标语言 + 框列表（编号 i / bbox / 当前原文锚点）。

    task-65：all-off 仍只要求 translations（不要求 corrections/order），但每行附 `text=`
    锚点（来自 DB 源文；空源文/换行/引号安全转义并截断）。此前只给 bbox 编号，模型在
    多图上下文下容易按自己的阅读顺序重编号或把上下文页译文写进当前页；锚点让 i 可核对。
    """
    name = views.language_obj(lang).get("i18n_name") or lang
    lines = []
    for index, box in enumerate(boxes):
        v = box["vertices"]
        if not isinstance(v, (list, tuple)) or len(v) != 8:
            v = [0.0] * 8
        lines.append(
            f'{index}: bbox=[{v[0]:.4f},{v[1]:.4f},{v[2]:.4f},{v[5]:.4f}] '
            f'text="{_vision_check_quote(box.get("content") or "")}"'
        )
    return (
        f"目标语言：{name}（{lang}）\n"
        + (vision_context.rstrip() + "\n" if vision_context else "")
        + "文本框列表（编号 i: 归一化 bbox；text=当前已识别原文，可能为空/可能有识别误差，请以图片为准）：\n"
        + "\n".join(lines)
        + "\n请直接根据图片中各框内的原文给出译文（不用输出原文），只输出 JSON。"
        + "\n对应规则：translations 的 i 必须严格等于上面每个框的编号，每个编号恰好一条；"
        "不要按你阅读的顺序重新编号、整体移位或互换；不得把其它框或上下文页的译文写入本框；"
        "看不清或无文字的框可省略该编号或给空串。"
        + (("\n" + vision_tail.rstrip()) if vision_tail else "")
    )


def _build_page_context(
    *,
    page: int,
    page_count: int,
    width: int | None,
    height: int | None,
    source_language: str | None,
    target_language: str | None,
    reading_direction: str = "rtl",
) -> dict[str, Any]:
    """页面上下文（user 消息【页面上下文】/ `{{page}}` 等变量共用；runtime/preview 同一构造）。"""
    return {
        "page": max(1, int(page)),
        "page_count": max(1, int(page_count)),
        "image": {"width": width, "height": height},
        "source_language": source_language or "",
        "target_language": target_language or "",
        "reading_direction": reading_direction or "rtl",
    }


def _prompt_variables(
    *,
    target_language: str | None,
    source_language: str | None,
    page: int,
    page_count: int,
    reading_direction: str = "rtl",
    width: int | None = None,
    height: int | None = None,
) -> dict[str, Any]:
    code = target_language or ""
    return {
        "target_language": (_lang_display(code) if code else ""),
        "target_language_code": code,
        "source_language": source_language or "",
        "page": str(max(1, int(page))),
        "page_count": str(max(1, int(page_count))),
        "reading_direction": reading_direction or "rtl",
        "labels": "IN=框内气泡/对白/独白/框内旁白；OUT=框外拟声词/旁白/标题/说明字",
        "image_width": "" if width is None else str(width),
        "image_height": "" if height is None else str(height),
    }


def _vision_structured_prompt_user(
    boxes: list[dict[str, Any]],
    lang: str,
    *,
    checks: dict[str, bool],
    page_ctx: dict[str, Any] | None = None,
    vision_context: str = "",
    vision_tail: str = "",
) -> str:
    """多模态翻译（结构化模式：任一检查/重排开启）的 user 消息（runtime 与 preview 共用）。

    * 每行：`i: bbox=[...] position=IN/OUT direction=vertical/horizontal/auto text="..." translation="..." locked=false`
      （保留旧 `text=` / `translation=` 形状，旧测试断言兼容）；
    * 仅重排开：含「按阅读顺序」与 `order`，**不含** `corrections`；
    * 检查开：要求 `corrections`；同时开重排：再加 `order`。
    """
    name = _lang_display(lang)
    has_check = bool(checks.get("source") or checks.get("boxes"))
    reorder = bool(checks.get("order"))
    lines: list[str] = []
    for index, box in enumerate(boxes):
        v = box.get("vertices")
        if not isinstance(v, (list, tuple)) or len(v) != 8:
            v = [0.0] * 8
        position = "IN" if int(box.get("position_type") or 1) == 1 else "OUT"
        direction = str(box.get("text_direction") or "auto")
        lines.append(
            f'{index}: bbox=[{v[0]:.4f},{v[1]:.4f},{v[2]:.4f},{v[5]:.4f}] '
            f"position={position} direction={direction} "
            f'text="{_vision_check_quote(box.get("content") or "")}" '
            f'translation="{_vision_check_quote(box.get("translation") or "")}" '
            f'locked={"true" if box.get("locked") else "false"}'
        )
    tail = "请直接根据图片内容翻译"
    wants = ["translations"]
    if has_check:
        tail += "，并检查框选/识别问题"
        wants.append("corrections")
    if reorder:
        tail += "，并按阅读顺序给出所有框的排列"
        wants.append("order")
    header = f"目标语言：{name}（{lang}）\n"
    if page_ctx:
        header += "【页面上下文】" + json.dumps(page_ctx, ensure_ascii=False, separators=(",", ":")) + "\n"
    if vision_context:
        header += vision_context.rstrip() + "\n"
    return (
        header
        + "当前框列表（编号 i；bbox 为归一化 [x0,y0,x1,y1]；position=IN/OUT；direction=vertical/horizontal/auto；"
        "text=当前识别原文；translation=已有译文，可为空；locked=true 为人工确认，不要改动）：\n"
        + "\n".join(lines)
        + f"\n{tail}；只输出 JSON（{' + '.join(wants)}）。"
        + "\n对应规则：translations 的 i 必须严格等于上面每个框的编号（每个编号恰好一条）；"
        "不要按你阅读的顺序重新编号、整体移位或互换；不得把其它框或上下文页的译文写入本框。"
        + (("\n" + vision_tail.rstrip()) if vision_tail else "")
    )


#: task-270：多模态翻译「同时检查框选/识别问题」的附加 system 指令（仅 translate_check 开启时追加）
VISION_CHECK_SYSTEM_SUFFIX = """【附加检查模式（已开启）】除了翻译，还请同时检查本页的框选与原文识别问题：
1) 框选：相邻的两段不同文字（如旁白 + 旁边的框外拟声词）被并成一个框 → 用 split 拆框；漏掉应翻译的文字（框外拟声词/旁白等）→ 用 add 补框；重复/多余的框 → 用 delete 或 merge。
2) 识别：按图片纠正 OCR 错字（例如片假名「フ」被识别成数字「7」）→ 用 edit_content 给出正确原文。
3) 翻译：结合图片上下文（画面场景、语气、前后文）翻译，不要只按文字直译。
请在原有 JSON 顶层追加 "corrections": [...]（没有问题就给 []）。可用操作：
- {"op":"edit_content","i":0,"text":"纠正后的原文"}（可选 "translation":"新译文"）
- {"op":"split","i":1,"boxes":[{"bbox":[x0,y0,x1,y1],"text":"原文","translation":"译文"}, ...]}
- {"op":"merge","indices":[2,3],"text":"合并后的原文","translation":"译文","bbox":[x0,y0,x1,y1]}（bbox 可省略=取并集）
- {"op":"delete","i":4}
- {"op":"add","bbox":[x0,y0,x1,y1],"text":"原文","translation":"译文"}
bbox 为归一化坐标 0~1（x0,y0=左上；x1,y1=右下）；i 为给定框编号；只给确实需要的纠正（最多 20 条）。"""


#: task-271：多模态翻译「按阅读顺序整理框」的附加 system 指令（仅 reorder_boxes 开启时追加）
VISION_ORDER_SYSTEM_SUFFIX = """【整理框的顺序（已开启）】除了翻译（以及在检查模式下的纠错），还请按漫画的阅读顺序重新排列本页所有框：
- 阅读顺序：按漫画分镜的自然顺序——一般从右到左、从上到下；同一分镜内先上后下、同一行从右到左；跨分镜按分镜在页面上的先后（右上→左下…）；竖排文字按列阅读；对白/旁白/拟声词按剧情对话的自然先后插入。
- 请在 JSON 顶层追加 "order": [i, ...]：这是**最终框列表**（应用 corrections 之后）的下标数组（从 0 开始），必须恰好包含每个框一次：长度 = 最终框数，无越界、无重复。
  · 没有 corrections 时：最终框列表 = 你收到的框列表（下标 0..N-1），order 是它的一个排列，例如 [3,0,2,1]。
  · 有 corrections 时：最终框列表 = 原框按下标顺序排，但被 split 的框由其 boxes 依次占位、被 merge 的框在第一个下标处占一个合并框、delete 消失、add 追加在最后；order 应对这个最终列表排序。
- 如果原顺序就是正确阅读顺序，可直接给 [0,1,2,...]；不确定时按画面的上下左右与分镜常识给出。"""


def _vision_check_quote(text: str, limit: int = 400) -> str:
    """检查模式 prompt 里的原文/译文：转义引号与换行、截断（防配方注入与超长）。"""
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "")
        .replace("\n", "\\n")[:limit]
    )


#: task-65：译文条目可选回显源文时接受的字段（source/src/...）；不要求模型一定输出，避免 token 膨胀。
_VISION_SOURCE_ECHO_KEYS: tuple[str, ...] = ("source", "src", "source_text", "original", "text_source")


def _vision_echo_key(text: str) -> str:
    """source 回显校验键：去掉所有空白（换行/空格差异不影响），保留标点与大小写。"""
    return re.sub(r"\s+", "", str(text or ""))


def _vision_order_permutation(raw_order: Any, size: int) -> list[int] | None:
    """task-271：校验 order 是否 0..size-1 的完整排列（覆盖所有框、无越界、无重复）。

    非法 → None（调用方忽略并记 order_skipped/order_invalid，不改原顺序）。
    """
    if isinstance(raw_order, str):
        try:
            raw_order = json.loads(raw_order)
        except Exception:  # noqa: BLE001
            return None
    if not isinstance(raw_order, (list, tuple)) or size <= 0 or len(raw_order) != size:
        return None
    out: list[int] = []
    seen: set[int] = set()
    for value in raw_order:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
        if not num.is_integer():
            return None
        idx = int(num)
        if idx < 0 or idx >= size or idx in seen:
            return None
        seen.add(idx)
        out.append(idx)
    return out


def _translate_vision_check_prompt_user(
    boxes: list[dict[str, Any]],
    lang: str,
    *,
    check: bool = True,
    reorder: bool = False,
) -> str:
    """多模态翻译（结构化模式）的 user 消息：目标语言 + 全部框（编号 i / bbox / 当前原文 / 已有译文）。

    * check=True → 同时要求 corrections（task-270）；reorder=True → 同时要求 order（task-271）。
    * 缺省（check=True, reorder=False）与 task-270 的文本逐字一致。
    """
    name = views.language_obj(lang).get("i18n_name") or lang
    lines = []
    for index, box in enumerate(boxes):
        v = box.get("vertices")
        if not isinstance(v, (list, tuple)) or len(v) != 8:
            v = [0.0] * 8
        lines.append(
            f'{index}: bbox=[{v[0]:.4f},{v[1]:.4f},{v[2]:.4f},{v[5]:.4f}] '
            f'text="{_vision_check_quote(box.get("content") or "")}" '
            f'translation="{_vision_check_quote(box.get("translation") or "")}"'
        )
    tail = "请直接根据图片内容翻译"
    wants = ["translations"]
    if check:
        tail += "，并检查框选/识别问题"
        wants.append("corrections")
    if reorder:
        tail += "，并按阅读顺序给出所有框的排列"
        wants.append("order")
    return (
        f"目标语言：{name}（{lang}）\n"
        "当前框列表（编号 i；bbox 为归一化 [x0,y0,x1,y1]；text=当前识别原文；translation=已有译文，可为空）：\n"
        + "\n".join(lines)
        + f"\n{tail}；只输出 JSON（{' + '.join(wants)}）。"
    )


# ---------------------------------------------------------------------------
# 运行状态（内存）
# ---------------------------------------------------------------------------
@dataclass
class RunState:
    id: str
    project_id: str
    plan: RunPlan
    request: dict[str, Any]
    created_at: int
    status: str = "queued"  # queued | running | done | failed | cancelled
    started_at: int | None = None
    finished_at: int | None = None
    cancelled: bool = False
    progress: dict[str, int] = field(default_factory=dict)
    current: dict[str, Any] | None = None
    errors: list[dict[str, Any]] = field(default_factory=list)
    #: 非致命 warning（如：正文为空/非 JSON，已从 reasoning 恢复 JSON；供排查，不影响页成功）
    warnings: list[dict[str, Any]] = field(default_factory=list)
    #: task-266：每步统计（页数 / 框数 / 耗时；自动完成报告用）
    step_stats: list[dict[str, Any]] = field(default_factory=list)
    #: task-270：多模态翻译「同时检查框选/识别」应用计数（enabled/applied/edit/split/merge/delete/add/invalid）
    check_stats: dict[str, int] = field(default_factory=dict)
    #: task-48：术语库 run 统计块（enabled/mode/revision/注入/抽取/采纳/未采用…；见 to_dict）
    glossary_stats: dict[str, Any] = field(default_factory=dict)
    #: task-59：当前/最近一次 LLM 调用的流式与思考进度（additive；见 _RunContext._publish_llm_live）
    llm_stream: dict[str, Any] | None = None
    #: task-59：思考耗尽自动回退（on→off）的 run 级 sticky 状态（additive）
    reasoning_fallback: dict[str, Any] | None = None
    #: task-59：有界 LLM 调用追踪（多图/上下文/回退/耗时；不含图片与完整文本）
    llm_trace: list[dict[str, Any]] = field(default_factory=list)
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)


class _StageError(Exception):
    """单页/单阶段的致命错误（记入 errors，停掉该页剩余阶段）。"""


class _StageCancelled(Exception):
    """in-flight LLM 调用返回时发现已取消：不再写库、不记错误。"""


class _LlmCallError(_StageError):
    """一次 LLM 调用失败（保留错误码，供 on→off 回退判断 timeout/stream 错误）。"""

    def __init__(self, message: str, *, code: str = ""):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 组合步骤辅助：用户消息 / 输出规范化（task-140）
# ---------------------------------------------------------------------------
def _lang_display(lang: str) -> str:
    return views.language_obj(lang).get("i18n_name") or lang


def _render_vision_context_prompt(
    entries: list[dict[str, Any]],
    *,
    current_k: int,
    page: int,
    page_count: int,
    previous_text: str = "",
    glossary_on: bool = False,
    checks: dict[str, bool] | None = None,
    run_page: int | None = None,
    run_page_count: int | None = None,
    organize_only: bool = False,
) -> str:
    """task-59：多图上下文的 user 消息段（不进 system，保持配置 prompt/缓存前缀稳定）。

    * `entries`：按发送顺序的图片清单 `[{k, page, file_name, current}]`；
    * 单页只有 1 张图时也给出明确说明；无前页已提交文本时省略该段；
    * 只读上下文页、只处理当前页；框编号 i / order 仅指当前页。
    """
    total = len(entries)
    lines: list[str] = ["【图片顺序与上下文】"]
    if total <= 1:
        entry = entries[0] if entries else {"page": page, "file_name": "", "run_page": run_page}
        file_name = f"《{entry.get('file_name')}》" if entry.get("file_name") else ""
        lines.append(
            f"本次只随请求发送当前页 1 张图片：k=1 = 项目第 {entry.get('page', page)} 页{file_name}"
            "（★当前页；只处理这一页）。"
        )
        lines.append(
            f"当前页 = 项目第 {page} 页（k=1）。本次没有上下文页图片；只处理当前页，不要处理其它页。"
        )
    else:
        lines.append(
            f"本次随请求发送 {total} 张图片，按发送顺序编号 k=1..{total}（页序按项目页面顺序）："
            "上下文页只读，仅用于理解剧情、人物、术语、语气与画面衔接。"
        )
        for entry in entries:
            file_name = f"《{entry.get('file_name')}》" if entry.get("file_name") else ""
            run_tag = ""
            run_page_value = entry.get("run_page")
            if run_page_value is not None and int(run_page_value) != int(entry["page"]):
                run_tag = f"（本次运行第 {int(run_page_value)} 页）"
            if int(entry.get("k", 0)) == int(current_k):
                lines.append(
                    f"- k={entry['k']}：项目第 {entry['page']} 页{file_name}{run_tag}（★当前页；只处理这一页）"
                )
            else:
                lines.append(
                    f"- k={entry['k']}：项目第 {entry['page']} 页{file_name}{run_tag}（上下文页，只读）"
                )
        run_note = ""
        if run_page is not None and int(run_page) != int(page):
            run_note = (
                f"本次运行选中 {run_page_count or '?'} 页，当前是其中第 {run_page} 页"
                "（本次运行顺序 ≠ 项目页序，页序标签以项目页序为准）。"
            )
        if checks is None:
            if organize_only:
                # task-67：仅整理术语库 —— 不翻译、不写译文；只用上下文图片+原文整理术语
                task_text = "只对当前页执行术语整理（只输出 terms；不翻译、不写译文、不改原文/框）"
            else:
                task_text = "只对当前页按系统提示词的输出契约执行本步（识别/核对/纠正/翻译等）"
        elif any(bool(checks.get(key)) for key in CHECK_KEYS):
            actions: list[str] = []
            if checks.get("source"):
                actions.append("原文核对/纠正")
            if checks.get("boxes"):
                actions.append("框选拆分/合并/位置/方向纠正")
            actions.append("翻译")
            if checks.get("order"):
                actions.append("阅读顺序整理")
            task_text = "只对当前页执行" + "、".join(actions)
        else:
            task_text = "只对当前页执行翻译"
        lines.append(
            f"当前页 = 项目第 {page} 页（k={current_k}；项目共 {max(1, int(page_count))} 页）。"
            + run_note
            + task_text
            + "；上下文页只读：不得输出上下文页的任何框、原文、译文或纠正，也不得把上下文页内容混入当前页结果。"
            "下面的页面上下文与框列表只针对当前页；框编号 i 与 order 只属于当前页。"
        )
    if previous_text.strip():
        lines.append(previous_text.rstrip())
    if glossary_on:
        lines.append("已确认术语/候选术语已按配置注入系统提示词；前页参考中的译名请保持一致。")
    return "\n".join(lines) + "\n"


def _render_vision_image_tail(entries: list[dict[str, Any]], *, current_k: int) -> str:
    """紧贴请求末尾的图片顺序提醒（模型读图前最后看到的映射；单页也保留）。"""
    if not entries:
        return ""
    parts: list[str] = []
    for entry in entries:
        label = f"k={entry['k']}:项目第{entry['page']}页"
        if int(entry.get("k", 0)) == int(current_k):
            label += "(★当前页，只处理本页)"
        else:
            label += "(上下文只读)"
        parts.append(label)
    if len(entries) <= 1:
        return f"【随附图片顺序提醒】本次仅有 1 张图：{parts[0]}；只输出当前页结果，i/order 仅指当前页。"
    return (
        "【随附图片顺序提醒】"
        + " ".join(parts)
        + "；只输出当前页结果，i/order 仅指当前页，上下文页只读、不得输出。"
    )


def _mark_translate_prompt_user(
    lang: str, *, vision_context: str = "", vision_tail: str = ""
) -> str:
    name = _lang_display(lang)
    return (
        f"目标语言：{name}（{lang}）\n"
        + (vision_context.rstrip() + "\n" if vision_context else "")
        + "请分析这一页漫画图片：找出所有文字区域，并直接给出每个框的目标语言译文。\n"
        "只输出 JSON（boxes: bbox / translation / position），不要输出原文。"
        "\n对应规则：每个框的 translation 只能翻译该框 bbox 内的文字；"
        "不得把相邻框的译文互换成其它框，也不得把上下文页（k≠★当前页）的内容写入；只输出★当前页的框。"
        + (("\n" + vision_tail.rstrip()) if vision_tail else "")
    )


def _mark_ocr_translate_prompt_user(
    lang: str, *, vision_context: str = "", vision_tail: str = ""
) -> str:
    name = _lang_display(lang)
    return (
        f"目标语言：{name}（{lang}）\n"
        + (vision_context.rstrip() + "\n" if vision_context else "")
        + "请分析这一页漫画图片：找出所有文字区域、识别框内原文，并直接给出每个框的目标语言译文。\n"
        "只输出 JSON（boxes: bbox / text / translation / position）。"
        "\n对应规则：每个框对象的 text 与 translation 必须来自该 bbox 内的同一段文字；"
        "不得把相邻框的译文写进本框，也不得把上下文页（k≠★当前页）的内容写入；只输出★当前页的框。"
        + (("\n" + vision_tail.rstrip()) if vision_tail else "")
    )


def _extract_translate_prompt_user(
    boxes: list[dict[str, Any]],
    lang: str,
    *,
    vision_context: str = "",
    vision_tail: str = "",
) -> str:
    name = _lang_display(lang)
    lines = []
    for index, box in enumerate(boxes):
        v = box.get("vertices")
        if not isinstance(v, (list, tuple)) or len(v) != 8:
            v = [0.0] * 8
        lines.append(
            f'{index}: bbox=[{v[0]:.4f},{v[1]:.4f},{v[2]:.4f},{v[5]:.4f}] '
            f'text="{_vision_check_quote(box.get("content") or "")}"'
        )
    return (
        f"目标语言：{name}（{lang}）\n"
        + (vision_context.rstrip() + "\n" if vision_context else "")
        + "文本框列表（编号 i: 归一化 bbox；text=当前已识别原文，可能为空/可能有识别误差）：\n"
        + "\n".join(lines)
        + "\n请逐个识别框内原文并直接给出译文（原文 text 与译文 translation 都要给），只输出 JSON。"
        + "\n对应规则：items 的 i 必须严格等于上面每个框的编号（每个编号恰好一条）；"
        "不要按阅读顺序重新编号、整体移位或互换；只输出当前页的框。"
        + (("\n" + vision_tail.rstrip()) if vision_tail else "")
    )


def _normalize_combined_boxes(parsed: dict[str, Any]) -> list[dict[str, Any]]:
    """组合视觉步骤（mark+translate / mark+ocr+translate）→ `[{vertices, content, translation, position_type, text_direction, confidence}]`。

    * `translation` 为空串也保留（写入时跳过空译文）；
    * task-311：保留模型返回顺序（数组顺序=阅读顺序）；`direction` → `text_direction`。
    """
    raw_boxes = parsed.get("boxes")
    if raw_boxes is None:
        raw_boxes = []
    if not isinstance(raw_boxes, list):
        raise ValueError("boxes 字段不是数组")
    out: list[dict[str, Any]] = []
    for item in raw_boxes:
        if not isinstance(item, dict):
            continue
        rect = _bbox_to_rect(item.get("bbox"))
        if rect is None:
            continue
        _has_dir, direction = _parse_direction(
            item.get("direction") if "direction" in item else item.get("text_direction")
        )
        out.append(
            {
                "vertices": rect,
                "content": str(item.get("text") or "").strip(),
                "translation": str(item.get("translation") or "").strip(),
                "position_type": _position_type(item.get("position")),
                "text_direction": direction if _has_dir else None,
                "confidence": _confidence(item.get("confidence"), default=1.0),
            }
        )
    return out


class _RunContext:
    """一次 run 的执行上下文（单线程内顺序处理页面；页内按 steps 顺序执行）。"""

    def __init__(self, manager: "AutomationManager", state: RunState):
        self.manager = manager
        self.state = state
        self.plan = state.plan
        self.db = manager.db
        self.storage = manager.storage
        self.detector = manager.detector
        self.llm = manager.llm
        self.ocr = _get_ocr_engine()  # task-217：本地 OCR 引擎（get_engine() 单例；测试可 monkeypatch）
        self._page: dict[str, Any] | None = None
        self._raw: bytes | None = None
        self._data_url: str | None = None
        #: task-59：上下文页低清 data URL 的 LRU 缓存（当前页 1024 仍走 `_data_url`）
        self._context_data_urls: OrderedDict[str, str] = OrderedDict()
        #: task-59：项目全部图片页的页序快照（fid → 项目页序；run 只选 1 页时仍取项目相邻页作上下文）
        self._project_pages: list[dict[str, str]] | None = None
        self._page_no: int = 1
        self._page_dims: tuple[int, int] | None = None
        #: task-59：当前/最近一次 LLM 调用的流式进度（内部；`_publish_llm_live` 写 run 状态）
        self._llm_live: dict[str, Any] | None = None
        self._llm_live_buffers: dict[str, str] = {"content": "", "reasoning": ""}
        #: task-59：思考耗尽自动回退（on→off）sticky 状态；None=未触发
        self._reasoning_fallback: dict[str, Any] | None = None
        #: task-266：本步本页「实际尝试处理的框数」（None → 回退计数器差值）
        self._step_boxes_note: int | None = None
        #: task-311：本轮 provenance —— 哪些页的框/原文由本轮 LLM 产出（用于逐页自动跳过 source/boxes 检查）
        self.llm_box_fids: set[str] = set()
        self.llm_source_fids: set[str] = set()
        #: task-311：幂等 —— 本 run 已应用过 corrections/order 的页（同一页不二次应用，避免旧下标错位）
        self._check_applied_fids: set[str] = set()
        #: task-48：run 级术语表（首次进入翻译/run 开始时 lazy init；按目标语言）
        self._glossary: RunGlossary | None = None
        self._glossary_ready: bool = False

    # -- 基础 ---------------------------------------------------------------
    def _cancelled(self) -> bool:
        return bool(self.state.cancelled or self.state.status == "cancelled")

    # -- task-266：每步统计（页数 / 框数 / 耗时） ----------------------------
    _STEP_COUNTER_KEYS = (
        "sources_added",
        "sources_updated",
        "contents_written",
        "translations_added",
        "translations_updated",
    )

    def _step_stat(self, step: RunStep) -> dict[str, Any] | None:
        for item in self.state.step_stats:
            if int(item.get("index", -1)) == int(step.index):
                return item
        return None

    def _step_counters(self) -> dict[str, int]:
        with self.state.lock:
            p = self.state.progress
            return {key: int(p.get(key, 0) or 0) for key in self._STEP_COUNTER_KEYS}

    def _note_step_boxes(self, count: int) -> None:
        """本步本页尝试处理的框数（step_stats.boxes 优先用它；不调用则按计数器差值兜底）。

        口径（task-266 修订）：框数=「本步实际处理的框」而非「改变了多少」——
        否则覆盖翻译遇到相同译文（counters=0）会显示 0 框，误导测试。
        """
        try:
            self._step_boxes_note = max(0, int(count))
        except (TypeError, ValueError):
            self._step_boxes_note = None

    def _record_step_stat(
        self,
        step: RunStep,
        started_ms: int,
        before: dict[str, int],
        *,
        failed: bool = False,
    ) -> None:
        """一次「页×步」调用结束：累计页数/失败页/框数/耗时/起止时间。

        框数口径（按步骤能力）：mark → 新建框数（sources_added）；
        translate → 写入译文条数（added+updated）；ocr → 写入原文条数（contents_written）；
        组合步按 mark > translate > ocr 优先级取主产物数。多页累加。
        """
        now = now_ms()
        after = self._step_counters()
        delta = {key: max(0, after[key] - int(before.get(key, 0))) for key in after}
        tags = set(step.tags)
        note = self._step_boxes_note
        self._step_boxes_note = None
        if note is not None:
            boxes = note
        elif "mark" in tags:
            boxes = delta["sources_added"]
        elif "translate" in tags:
            boxes = delta["translations_added"] + delta["translations_updated"]
        elif "ocr" in tags or "extract" in tags:
            boxes = delta["contents_written"]
        else:
            boxes = 0
        stat = self._step_stat(step)
        if stat is None:
            return
        with self.state.lock:
            stat["pages"] = int(stat.get("pages", 0)) + 1
            if failed:
                stat["pages_failed"] = int(stat.get("pages_failed", 0)) + 1
            stat["boxes"] = int(stat.get("boxes", 0)) + int(boxes)
            stat["elapsed_ms"] = int(stat.get("elapsed_ms", 0)) + max(0, now - started_ms)
            if stat.get("started_at") is None:
                stat["started_at"] = int(started_ms)
            stat["finished_at"] = int(now)

    def _record_phased_step_stats(self) -> None:
        """phased 排程（仅单步 [mark,ocr]+local）绕开 `_process_page` 时补一份粗粒度统计。"""
        steps = self._active_steps()
        if len(steps) != 1:
            return
        step = steps[0]
        stat = self._step_stat(step)
        if stat is None:
            return
        with self.state.lock:
            if stat.get("finished_at") is not None:
                return
            p = self.state.progress
            if not (p.get("files_done") or p.get("sources_added") or p.get("contents_written")):
                return
            now = now_ms()
            stat["pages"] = int(p.get("files_done", 0) or 0)
            stat["pages_failed"] = int(p.get("files_failed", 0) or 0)
            # mark+ocr 组合步：框数取新建框数；没建到框时退回写入原文条数
            stat["boxes"] = int(p.get("sources_added", 0) or 0) or int(
                p.get("contents_written", 0) or 0
            )
            started = self.state.started_at
            stat["elapsed_ms"] = max(0, now - int(started if started is not None else now))
            stat["started_at"] = started
            stat["finished_at"] = int(now)

    def _set_current(self, meta: dict[str, str], page_no: int, stage: str | None) -> None:
        with self.state.lock:
            if stage is None:
                self.state.current = None
            else:
                self.state.current = {
                    "file_id": meta["fid"],
                    "file_name": meta["name"],
                    "page": page_no,
                    "stage": stage,  # task-140：tag 签名（如 mark+ocr / translate / mark+ocr+translate）
                }

    def _record_error(self, fid: str, stage: str, message: str) -> None:
        with self.state.lock:
            if len(self.state.errors) < MAX_ERRORS:
                self.state.errors.append(
                    {"file_id": fid, "stage": stage, "message": str(message)[:500]}
                )

    def _record_warning(
        self, fid: str, stage: str, code: str, message: str, **extra: Any
    ) -> None:
        with self.state.lock:
            if len(self.state.warnings) < MAX_ERRORS:
                entry: dict[str, Any] = {
                    "file_id": fid,
                    "stage": stage,
                    "code": code,
                    "message": str(message)[:500],
                }
                entry.update(extra)
                self.state.warnings.append(entry)

    def _bump(self, **counts: int) -> None:
        with self.state.lock:
            for name, value in counts.items():
                self.state.progress[name] = int(self.state.progress.get(name, 0)) + int(value)

    def _touch(self, conn: Any, fid: str) -> None:
        ts = now_ms()
        row = conn.execute("SELECT pid FROM file WHERE fid = ?", (fid,)).fetchone()
        conn.execute("UPDATE file SET updated_at = ?, dirty = 1 WHERE fid = ?", (ts, fid))
        if row is not None:
            conn.execute(
                "UPDATE project SET updated_at = ?, dirty = 1 WHERE pid = ?", (ts, row["pid"])
            )

    # -- 主循环 -------------------------------------------------------------
    def run(self) -> None:
        # task-48：run 开始时 lazy 加载术语表（按目标语言；项目 + 项目集由 resolver 负责）
        self._run_glossary()
        self._sync_glossary_stats()
        try:
            if self.plan.glossary.organize_on:
                # task-67：仅整理术语库（不翻译）——只跑整理 pass；不执行 mark/ocr/translate/repair/顺序纠正
                self._run_organize_only()
                return
            if self._run_local_schedule_if_eligible():
                self._record_phased_step_stats()
                return
            total = len(self.plan.files)
            for page_no, meta in enumerate(self.plan.files, start=1):
                if self._cancelled():
                    break
                self._page = meta
                self._raw = None
                self._data_url = None
                failed = self._process_page(meta, page_no)
                if self._cancelled():
                    with self.state.lock:
                        self.state.current = None
                    break
                with self.state.lock:
                    self.state.progress["files_done"] = min(
                        total, int(self.state.progress.get("files_done", 0)) + 1
                    )
                    if failed:
                        self.state.progress["files_failed"] = int(
                            self.state.progress.get("files_failed", 0)
                        ) + 1
                    self.state.current = None
            with self.state.lock:
                self.state.current = None
        finally:
            self._sync_glossary_stats()

    def _active_steps(self) -> list[RunStep]:
        return list(self.plan.steps)

    def _process_page(self, meta: dict[str, str], page_no: int) -> bool:
        """按 steps 顺序执行；一步失败 → 记错并跳过该页剩余步骤（错误 stage = tag 签名）。"""
        fid = meta["fid"]
        self._page_no = page_no
        failed = False
        for step in self._active_steps():
            if self._cancelled():
                return failed
            sig = step.signature
            self._set_current(meta, page_no, sig)
            stat_t0 = now_ms()
            stat_before = self._step_counters()
            self._step_boxes_note = None
            try:
                self._run_step(step, fid, meta)
            except _StageCancelled:
                self._record_step_stat(step, stat_t0, stat_before)
                break
            except _StageError as exc:
                self._record_error(fid, sig, str(exc))
                self._record_step_stat(step, stat_t0, stat_before, failed=True)
                failed = True
                break
            except Exception as exc:  # noqa: BLE001 - 单页失败不拖垮整批
                self._record_error(fid, sig, f"{type(exc).__name__}: {exc}")
                self._record_step_stat(step, stat_t0, stat_before, failed=True)
                failed = True
                break
            self._record_step_stat(step, stat_t0, stat_before)
        self._set_current(meta, page_no, None)
        return failed

    # -- task-233：本地 [mark,ocr] 单步的跨页排程 ----------------------------
    def _finish_page(self, failed: bool = False) -> None:
        """原 `run()` 主循环里 files_done/files_failed 的计数逻辑（排程路径复用）。"""
        with self.state.lock:
            total = len(self.plan.files)
            self.state.progress["files_done"] = min(
                total, int(self.state.progress.get("files_done", 0)) + 1
            )
            if failed:
                self.state.progress["files_failed"] = int(
                    self.state.progress.get("files_failed", 0)
                ) + 1

    def _local_schedule_step(self) -> RunStep | None:
        """排程仅适用于：恰好一个步骤，且 tags={mark,ocr} + tool=local。否则返回 None（走原逐页循环）。"""
        steps = self._active_steps()
        if len(steps) != 1:
            return None
        step = steps[0]
        if step.tool != "local" or set(step.tags) != {"mark", "ocr"}:
            return None
        return step

    def _ocr_effective_device(self) -> str:
        """本地 OCR 引擎实际生效设备（describe().effective_device；未知 → ""）。"""
        ocr = getattr(self, "ocr", None)
        try:
            info = ocr.describe() if ocr is not None else None
        except Exception:  # noqa: BLE001 - describe 失败按未知
            info = None
        if isinstance(info, dict):
            return str(info.get("effective_device") or info.get("device") or "")
        return ""

    def _resolve_local_schedule(self) -> str:
        """`plan.schedule` → 实际排程（paged / phased）。

        task-240（用户 16:0x）：**pipeline（前后脚）模式已移除**。
        * `auto`（默认）→ **paged**（逐页 detect → OCR）；**task-242：若 OCR 生效设备为 `hybrid`
          → `phased`（阶段 2 走跨页 `recognize_blocks_pages` 全局队列，GPU 预算按总块数；更快）**；
        * `phased` 显式：先全页 detect，再调用阶段 2 OCR（hybrid 下跨页混合；非 hybrid 时引擎内部回退逐页）；
          仍单 DML session 串行 → 安全；
        * 旧值 `pipeline` 在 PUT/校验层直接 422 `AUTOMATION_SCHEDULE_INVALID`；若直接构造仍收到，
          这里回退 `paged`（不再并发 DML）。
        """
        requested = (self.plan.schedule or "auto").strip().lower()
        if requested == "phased":
            return "phased"
        if requested == "auto" and self._ocr_effective_device() == "hybrid":
            # task-242：OCR=hybrid（GPU 批次 + CPU worker 并发）→ auto 走 phased：
            # 阶段 2 用 `recognize_blocks_pages` 跨页全局队列（GPU 预算按总块数），实测 r3.5≈3.9s。
            return "phased"
        return "paged"

    def _run_local_schedule_if_eligible(self) -> bool:
        """可用排程且非 paged → 执行并返回 True；否则 False（走原逐页循环，语义不变）。"""
        step = self._local_schedule_step()
        if step is None:
            return False
        schedule = self._resolve_local_schedule()
        if schedule != "phased":
            return False
        # 有效页：fill 模式下已有框的页整步跳过（与 `_step_mark_ocr_local` 一致）；overwrite 全部有效
        overwrite = self.plan.overwrite == "overwrite"
        active = [
            (page_no, meta)
            for page_no, meta in enumerate(self.plan.files, start=1)
            if overwrite or self._existing_sources(meta["fid"]) == 0
        ]
        if not active:
            return False  # 全部跳过：交给原循环（不触发 OCR 可用性错误）
        try:
            self._require_ocr()
        except _StageError:
            return False  # OCR 不可用 → 原循环按页记录错误（保持既有错误语义）
        self._run_mark_ocr_phased(step, active)
        return True

    def _run_mark_ocr_pipeline(
        self, step: RunStep, active: list[tuple[int, dict[str, str]]]
    ) -> None:
        """已停用（task-240）：pipeline（前后脚）不再被 `_resolve_local_schedule` / `_run_local_schedule_if_eligible`
        调用（保留方法体作历史参考/内部工具；不再可达）。新默认 auto → paged；phased 显式保留。
        """
        sig = step.signature
        overwrite = self.plan.overwrite == "overwrite"
        total = len(self.plan.files)
        meta_by_page = {page_no: meta for page_no, meta in enumerate(self.plan.files, start=1)}
        active_pages = [page_no for page_no, _meta in active]
        threads: list[threading.Thread] = []
        done_pages: set[int] = set()

        def finish_skip_range(start: int, stop: int) -> None:
            """把 [start, stop) 里 fill 跳过的页计入 files_done（按页序）。"""
            for p in range(start, stop):
                if p not in active_pages and p not in done_pages:
                    done_pages.add(p)
                    self._finish_page()

        def start_detect(page_no: int) -> dict[str, Any]:
            """主线程读原图（DB/storage）→ 后台线程仅跑 detector.detect_bytes + 归一化。"""
            meta = meta_by_page[page_no]
            fid = meta["fid"]
            holder: dict[str, Any] = {}
            try:
                data = self._read_file_raw(fid)
            except Exception as exc:  # noqa: BLE001 - 记录到 page 处理
                holder["error"] = str(exc) if isinstance(exc, _StageError) else f"读取原图失败：{exc}"
                return {"page_no": page_no, "thread": None, "holder": holder}
            holder["data"] = data

            def bg() -> None:
                try:
                    result = self.detector.detect_bytes(data)
                except Exception as exc:  # noqa: BLE001
                    holder["error"] = f"本地框选失败：{type(exc).__name__}: {exc}"
                    return
                skipped = str(result.get("skipped") or "")
                if skipped:
                    holder["error"] = f"本地框选跳过该页：{skipped}（页面过小，<300px）"
                    return
                try:
                    holder["boxes"] = _normalize_local_boxes(result)
                except Exception as exc:  # noqa: BLE001
                    holder["error"] = f"本地框选结果解析失败：{type(exc).__name__}: {exc}"

            th = threading.Thread(target=bg, daemon=True, name=f"ocr-detect-{page_no}")
            th.start()
            threads.append(th)
            return {"page_no": page_no, "thread": th, "holder": holder}

        finish_skip_range(1, active_pages[0])
        cur = start_detect(active_pages[0])
        idx = 0
        try:
            while True:
                page_no = active_pages[idx]
                meta = meta_by_page[page_no]
                fid = meta["fid"]
                if cur["thread"] is not None:
                    cur["thread"].join()
                if self._cancelled():
                    break
                # 先启动下一页 detect（与当前页 OCR 重叠；后台线程只读 detector，不碰 DB）
                nxt: dict[str, Any] | None = None
                if idx + 1 < len(active_pages):
                    nxt = start_detect(active_pages[idx + 1])
                # ---- 主线程：写框 → 批量 OCR → 写 content ----
                holder = cur["holder"]
                failed = False
                self._page = meta
                self._raw = None
                self._data_url = None
                self._set_current(meta, page_no, sig)
                try:
                    if "error" in holder:
                        raise _StageError(holder["error"])
                    boxes = holder["boxes"]
                    slids = self._write_sources(
                        fid, boxes, box_source="local", delete_existing=overwrite
                    )
                    self._bump(sources_added=len(boxes))
                    if boxes:
                        data = holder.get("data") or self._read_file_raw(fid)
                        items = [
                            (slid, box["vertices"]) for slid, box in zip(slids, boxes)
                        ]
                        updates = self._local_ocr(fid, data, items, stage=sig)
                        changed = self._update_contents(fid, updates)
                        self._bump(sources_updated=changed, contents_written=changed)
                except _StageCancelled:
                    self._set_current(meta, page_no, None)
                    break
                except _StageError as exc:
                    self._record_error(fid, sig, str(exc))
                    failed = True
                except Exception as exc:  # noqa: BLE001 - 单页失败不拖垮整批
                    self._record_error(fid, sig, f"{type(exc).__name__}: {exc}")
                    failed = True
                self._set_current(meta, page_no, None)
                done_pages.add(page_no)
                self._finish_page(failed=failed)
                next_boundary = active_pages[idx + 1] if idx + 1 < len(active_pages) else total + 1
                finish_skip_range(page_no + 1, next_boundary)
                if nxt is None:
                    break
                idx += 1
                cur = nxt
        finally:
            for th in threads:
                try:
                    if th.is_alive():
                        th.join()
                except Exception:  # noqa: BLE001
                    pass
            with self.state.lock:
                self.state.current = None

    def _run_mark_ocr_phased(
        self, step: RunStep, active: list[tuple[int, dict[str, str]]]
    ) -> None:
        """task-233 S2/S3/S7（显式 `schedule="phased"`）：先全部页 detect+写框，再逐页 OCR+写 content。"""
        sig = step.signature
        overwrite = self.plan.overwrite == "overwrite"
        active_ids = {meta["fid"] for _page_no, meta in active}
        pending: list[dict[str, Any]] = []
        cancelled = False
        # 阶段 1：全部 detect + 写框（fill 跳过页按序计 files_done；detect 失败页记错并计 failed）
        for page_no, meta in enumerate(self.plan.files, start=1):
            fid = meta["fid"]
            if self._cancelled():
                cancelled = True
                break
            if fid not in active_ids:
                self._finish_page()
                continue
            self._page = meta
            self._raw = None
            self._data_url = None
            self._set_current(meta, page_no, sig)
            try:
                try:
                    result = self.detector.detect_bytes(self._page_raw())
                except _StageError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise _StageError(f"本地框选失败：{type(exc).__name__}: {exc}") from exc
                skipped = str(result.get("skipped") or "")
                if skipped:
                    raise _StageError(f"本地框选跳过该页：{skipped}（页面过小，<300px）")
                boxes = _normalize_local_boxes(result)
                slids = self._write_sources(
                    fid, boxes, box_source="local", delete_existing=overwrite
                )
                self._bump(sources_added=len(boxes))
            except _StageCancelled:
                cancelled = True
                break
            except _StageError as exc:
                self._record_error(fid, sig, str(exc))
                self._finish_page(failed=True)
                self._set_current(meta, page_no, None)
                continue
            except Exception as exc:  # noqa: BLE001
                self._record_error(fid, sig, f"{type(exc).__name__}: {exc}")
                self._finish_page(failed=True)
                self._set_current(meta, page_no, None)
                continue
            pending.append({"page_no": page_no, "meta": meta, "boxes": boxes, "slids": slids})
        # 阶段 2：OCR（不重检；用阶段 1 写好的 slids+vertices）
        # task-242：先尝试跨页混合（recognize_blocks_pages：全局块队列 + 全局 GPU 预算）；
        # 引擎不支持/跨页调用异常 → 回退下方逐页旧路径（错误语义完全同旧）。
        if not cancelled:
            try:
                cross_done = self._run_phased_ocr_crosspage(pending, sig, overwrite)
            except _StageCancelled:
                cross_done = True
            if cross_done:
                with self.state.lock:
                    self.state.current = None
                return
            for item in pending:
                if self._cancelled():
                    break
                page_no = item["page_no"]
                meta = item["meta"]
                fid = str(meta["fid"])
                self._page = meta
                self._raw = None
                self._data_url = None
                self._set_current(meta, page_no, sig)
                failed = False
                try:
                    boxes = item["boxes"]
                    if boxes:
                        data = self._page_raw()
                        items = [
                            (slid, box["vertices"])
                            for slid, box in zip(item["slids"], boxes)
                        ]
                        updates = self._local_ocr(fid, data, items, stage=sig)
                        changed = self._update_contents(fid, updates)
                        self._bump(sources_updated=changed, contents_written=changed)
                except _StageCancelled:
                    self._set_current(meta, page_no, None)
                    break
                except _StageError as exc:
                    self._record_error(fid, sig, str(exc))
                    failed = True
                except Exception as exc:  # noqa: BLE001
                    self._record_error(fid, sig, f"{type(exc).__name__}: {exc}")
                    failed = True
                self._set_current(meta, page_no, None)
                self._finish_page(failed=failed)
        with self.state.lock:
            self.state.current = None

    def _run_phased_ocr_crosspage(
        self, pending: list[dict[str, Any]], sig: str, overwrite: bool
    ) -> bool:
        """task-242：phased 阶段 2 的**跨页 OCR**（`engine.recognize_blocks_pages`，全局队列 + 全局预算）。

        成功处理全部 pending 页 → True（调用方直接收尾）；引擎无该 API / 跨页调用异常 → False
        （调用方回退逐页 `_local_ocr` 旧循环，错误语义不变）。
        错误语义与 `_local_ocr` 对齐：框坐标缺失 → 记录跳过；单框 error/空文本 → 记 error 继续；
        整页 raw 读取失败 → `_record_error` + `finish_page(failed=True)`；取消 → `_StageCancelled`。
        """
        engine = self._require_ocr()
        if not hasattr(engine, "recognize_blocks_pages"):
            return False  # 旧/假引擎：回退逐页
        source_language = getattr(self.plan, "source_language", None)
        prepared: list[dict[str, Any]] = []
        for item in pending:
            if self._cancelled():
                raise _StageCancelled()
            meta = item["meta"]
            page_no = item["page_no"]
            self._page = meta
            self._raw = None
            self._data_url = None
            self._set_current(meta, page_no, sig)
            prep: dict[str, Any] = {
                "item": item, "data": None, "error": None,
                "valid": [], "invalid": [], "page_results": None,
            }
            boxes = item["boxes"]
            if boxes:
                try:
                    prep["data"] = self._page_raw()
                except _StageError as exc:
                    prep["error"] = str(exc)
                except Exception as exc:  # noqa: BLE001
                    prep["error"] = f"{type(exc).__name__}: {exc}"
                total = len(boxes)
                if prep["data"] is not None:
                    for order, (slid, box) in enumerate(zip(item["slids"], boxes), start=1):
                        vertices = box.get("vertices")
                        if not vertices:
                            prep["invalid"].append((order, str(slid), total))
                        else:
                            prep["valid"].append((order, str(slid), vertices))
            prepared.append(prep)
        # 只有 valid 非空的页进一次跨页引擎调用（无框/全无效框的页仍按原流程收尾）
        call_pages = [p for p in prepared if p["valid"]]
        if call_pages:
            try:
                results_pages = engine.recognize_blocks_pages(
                    [(p["data"], [v for _o, _s, v in p["valid"]]) for p in call_pages],
                    language=source_language or None,
                )
            except Exception:  # noqa: BLE001 - 跨页失败 → 回退逐页旧路径（精确错误语义）
                return False
            for prep_item, page_results in zip(call_pages, results_pages):
                prep_item["page_results"] = page_results
        if self._cancelled():
            raise _StageCancelled()
        for prep in prepared:
            item = prep["item"]
            meta = item["meta"]
            page_no = item["page_no"]
            fid = str(meta["fid"])
            self._page = meta
            self._raw = None
            self._data_url = None
            self._set_current(meta, page_no, sig)
            failed = False
            try:
                if prep["error"] is not None:
                    raise _StageError(prep["error"])
                for order, slid, total in prep["invalid"]:
                    self._record_error(
                        fid, sig,
                        f"本地 OCR 跳过第 {order}/{total} 框：框坐标缺失或非法（{slid}）",
                    )
                valid = prep["valid"]
                results = prep["page_results"] or []
                total = len(item["boxes"])
                updates: dict[str, str] = {}
                for pos, (order, slid, _vertices) in enumerate(valid):
                    result = results[pos] if pos < len(results) else None
                    error = result.get("error") if isinstance(result, dict) else None
                    if error:
                        self._record_error(
                            fid, sig, f"本地 OCR 识别失败（第 {order}/{total} 框）：{error}"
                        )
                        continue
                    text = ""
                    if isinstance(result, dict):
                        raw_text = result.get("text")
                        text = "" if raw_text is None else str(raw_text).strip()
                    if not text:
                        self._record_error(
                            fid, sig, f"本地 OCR 未识别到文字（第 {order}/{total} 框）"
                        )
                        continue
                    updates[slid] = text
                changed = self._update_contents(fid, updates)
                self._bump(sources_updated=changed, contents_written=changed)
            except _StageCancelled:
                self._set_current(meta, page_no, None)
                raise
            except _StageError as exc:
                self._record_error(fid, sig, str(exc))
                failed = True
            except Exception as exc:  # noqa: BLE001
                self._record_error(fid, sig, f"{type(exc).__name__}: {exc}")
                failed = True
            self._set_current(meta, page_no, None)
            self._finish_page(failed=failed)
        return True

    def _run_step(self, step: RunStep, fid: str, meta: dict[str, str]) -> None:
        """按 tags+tool 分派一个步骤（组合步骤只做 1 次 LLM 调用）。"""
        tagset = set(step.tags)
        tool = step.tool
        if tagset == {"mark"}:
            if tool == "local":
                self._step_mark_local(step, fid)
            else:
                self._step_mark_llm(step, fid, want_ocr=False)
        elif tagset == {"mark", "ocr"}:
            if tool == "local":
                self._step_mark_ocr_local(step, fid)
            else:
                self._step_mark_llm(step, fid, want_ocr=True)
        elif tagset == {"ocr"}:
            if tool == "local":
                self._step_ocr_local(step, fid)
            else:
                self._step_ocr(step, fid)
        elif tagset == {"translate"}:
            if tool == "vision_llm":
                self._step_translate_vision(step, fid)
            else:
                self._step_translate_text(step, fid)
        elif tagset == {"mark", "translate"}:
            self._step_mark_translate(step, fid)
        elif tagset == {"ocr", "translate"}:
            self._step_ocr_translate(step, fid)
        elif tagset == {"mark", "ocr", "translate"}:
            self._step_mark_ocr_translate(step, fid)
        else:  # pragma: no cover - 提交校验已保证
            raise _StageError(f"不支持的步骤组合：{step.signature} / {tool}")

    # -- 图片读取 -----------------------------------------------------------
    def _read_file_raw(self, fid: str) -> bytes:
        """读某页原图 bytes（显式 fid；不依赖/不修改 `self._page`/`self._raw`；task-233 pipeline 预取用）。"""
        row = self.db.query_one("SELECT fid, sha256 FROM file WHERE fid = ?", (fid,))
        if row is None:
            raise _StageError(f"文件不存在：{fid}")
        sha = row["sha256"]
        if not sha:
            raise _StageError("文件还没有原图（sha256 为空），无法处理")
        obj = self.db.query_one("SELECT ext FROM image_object WHERE sha256 = ?", (sha,))
        if obj is None:
            raise _StageError("原图索引丢失（image_object 无记录）")
        try:
            data = self.storage.read_image(str(sha), str(obj["ext"]))
        except Exception as exc:  # noqa: BLE001
            raise _StageError(f"读取原图失败：{exc}") from exc
        return data

    def _page_raw(self) -> bytes:
        if self._raw is not None:
            return self._raw
        fid = self._page["fid"] if self._page else ""
        self._raw = self._read_file_raw(fid)
        return self._raw

    def _page_data_url(self) -> str:
        if self._data_url is None:
            try:
                self._data_url = _encode_vision_image(self._page_raw())
            except _StageError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise _StageError(f"图片编码失败：{exc}") from exc
        return self._data_url

    # -- task-59：多图上下文（当前页 + 前后各 2 页）与前页已提交文本参考 -----------
    def _project_image_pages(self) -> list[dict[str, str]]:
        """项目全部图片页的页序快照（与 `_validate_run` 缺省文件排序一致）；DB 失败回退 run 文件。

        task-59：上下文页按**项目页序**取（run 只选 1 页也能拿到前后相邻页作只读上下文）。
        """
        cached = getattr(self, "_project_pages", None)
        if cached is not None:
            return cached
        pages: list[dict[str, str]] = []
        try:
            rows = self.db.query_all(
                "SELECT fid, name FROM file WHERE pid = ? AND type = ? "
                "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
                (self.plan.project_id, FILE_TYPE_IMAGE),
            )
            pages = [{"fid": str(r["fid"]), "name": str(r["name"] or "")} for r in rows]
        except Exception:  # noqa: BLE001 - 页序查询失败 → 退回 run 文件
            pages = []
        self._project_pages = pages or list(self.plan.files)
        return self._project_pages

    def _page_index_for(self, fid: str) -> int:
        """fid 在**项目页序**里的 0-based 下标；项目快照找不到时退回 run 页序；再找不到 → -1。"""
        for index, meta in enumerate(self._project_image_pages()):
            if str(meta.get("fid") or "") == fid:
                return index
        for index, meta in enumerate(self.plan.files):
            if str(meta.get("fid") or "") == fid:
                return index
        current = getattr(self, "_page", None) or {}
        if str(current.get("fid") or "") == fid and 1 <= self._page_no <= len(self.plan.files):
            return self._page_no - 1
        return -1

    def _context_data_url(self, meta: dict[str, str]) -> str:
        """上下文页低清图（最长边 640/JPEG 78）；按 fid 做有界 LRU 缓存，避免重复编码与内存累积。"""
        fid = str(meta["fid"])
        cached = self._context_data_urls.get(fid)
        if cached is not None:
            self._context_data_urls.move_to_end(fid)
            return cached
        current = getattr(self, "_page", None) or {}
        raw_value = getattr(self, "_raw", None)
        if current and str(current.get("fid") or "") == fid and raw_value is not None:
            raw = raw_value
        else:
            raw = self._read_file_raw(fid)
        url = _encode_vision_image(
            raw, max_side=VISION_CONTEXT_MAX_SIDE, quality=VISION_CONTEXT_JPEG_QUALITY
        )
        self._context_data_urls[fid] = url
        self._context_data_urls.move_to_end(fid)
        while len(self._context_data_urls) > max(1, int(VISION_CONTEXT_IMAGE_CACHE_MAX)):
            self._context_data_urls.popitem(last=False)
        return url

    def _previous_pages_text_context(self, index: int) -> str:
        """项目页序中当前页之前 2 页的 DB 已提交原文/译文（proofread 优先）紧凑参考；无则返回 ""。"""
        if index <= 0:
            return ""
        lang = self.plan.target_language or ""
        start = max(0, index - VISION_TEXT_CONTEXT_PAGES)
        pages = list(self._project_image_pages()[start:index])
        if not pages:
            return ""
        budget = VISION_TEXT_CONTEXT_CHARS
        header = (
            "【前页已提交内容参考（DB 当前值；只读；用于人物名/术语/语气/剧情衔接，不要输出这些页）】"
        )
        body: list[str] = []
        truncated = False
        for offset, meta in enumerate(pages):
            page_no = start + offset + 1
            name = str(meta.get("name") or "")
            try:
                rows = self.db.query_all(
                    "SELECT s.rank, s.content, t.content AS t_content, t.proofread_content AS t_proofread "
                    "FROM source s LEFT JOIN translation t ON t.slid = s.slid AND t.target_language = ? "
                    "WHERE s.fid = ? ORDER BY s.rank",
                    (lang, meta["fid"]),
                )
            except Exception:  # noqa: BLE001 - 前页文本参考失败不阻断当前页
                continue
            page_lines: list[str] = []
            page_rows = rows[:VISION_TEXT_CONTEXT_ROWS_PER_PAGE]
            for row in page_rows:
                source = " ".join(str(row["content"] or "").split())[:VISION_TEXT_CONTEXT_ROW_CHARS]
                proofread = str(row["t_proofread"] or "").strip()
                translated = proofread or str(row["t_content"] or "").strip()
                translated = " ".join(translated.split())[:VISION_TEXT_CONTEXT_ROW_CHARS]
                if not source and not translated:
                    continue
                source_part = f"原文「{source}」" if source else "原文「（空）」"
                target_part = f"译文「{translated}」" if translated else "译文「（尚未提交）」"
                line = f"- i={int(row['rank'])}: {source_part} → {target_part}"
                if len(line) + 1 > budget:
                    truncated = True
                    break
                page_lines.append(line)
                budget -= len(line) + 1
            if page_lines:
                body.append(f"项目第 {page_no} 页《{name}》：")
                body.extend(page_lines)
                if len(rows) > len(page_rows):
                    body.append(
                        f"（本页仅列前 {len(page_rows)} 框，共 {len(rows)} 框；其余未列出）"
                    )
            if truncated:
                body.append("（前页参考已达字符上限，其余条目省略）")
                break
        if not body:
            return ""
        return (
            header
            + "\n"
            + "\n".join(body)
            + "\n说明：以上 i 是各前页自己的框编号，与当前页框编号无关；请沿用已提交的译名/术语，不要重复输出前页内容。\n"
        )

    def _vision_page_context(
        self, fid: str, *, checks: dict[str, bool] | None = None, organize_only: bool = False
    ) -> dict[str, Any]:
        """task-59：视觉翻译请求的图片序列 + user 消息上下文段。

        * 图片：按**项目页序**（全部图片页快照），当前页 + 前后各 2 页 → 最多 5 张；
          当前页保持 1024，上下文页 640；上下文图读不到时跳过该页（不阻断当前页）；
        * 文本：项目页序中当前页之前 2 页的 DB 已提交原文/译文（proofread 优先）；首 2 页自然为空；
        * `checks`：翻译步 checks（决定 user 提示里列举的动作；全关仅「翻译」）；None=组合步；
        * 返回 `{images, entries, current_k, current_page, page_count, image_pages,
          current_image_k, previous_text_pages, prompt, tail, run_page}`；
          `prompt` 放 user message 前部，`tail` 贴 user message 末尾（不进 system）。
        """
        files = self._project_image_pages()
        index = self._page_index_for(fid)
        run_index = next(
            (i for i, meta in enumerate(self.plan.files) if str(meta.get("fid") or "") == fid), -1
        )
        run_page = run_index + 1 if run_index >= 0 else None
        glossary_on = bool(
            getattr(getattr(self.plan, "glossary", None), "apply_on", False) or organize_only
        )
        if index < 0 or not files:
            name = str((getattr(self, "_page", None) or {}).get("name") or "")
            page_no = max(1, run_page or int(getattr(self, "_page_no", 1) or 1))
            entry = {
                "k": 1,
                "page": page_no,
                "file_name": name,
                "current": True,
                "run_page": page_no,
            }
            prompt = _render_vision_context_prompt(
                [entry],
                current_k=1,
                page=page_no,
                page_count=max(1, len(files)),
                previous_text="",
                glossary_on=glossary_on,
                checks=checks,
                run_page=run_page or page_no,
                run_page_count=max(1, len(self.plan.files)),
                organize_only=organize_only,
            )
            return {
                "images": [self._page_data_url()],
                "entries": [entry],
                "current_k": 1,
                "current_page": page_no,
                "page_count": max(1, len(files)),
                "image_pages": [page_no],
                "current_image_k": 1,
                "previous_text_pages": [],
                "prompt": prompt,
                "tail": _render_vision_image_tail([entry], current_k=1),
                "run_page": run_page or page_no,
            }
        start = max(0, index - VISION_CONTEXT_PAGES_AROUND)
        stop = min(len(files), index + VISION_CONTEXT_PAGES_AROUND + 1)
        # 常数保证 window ≤ 5；若未来调大 around，则向当前页收拢到 VISION_CONTEXT_MAX_IMAGES 张。
        if stop - start > VISION_CONTEXT_MAX_IMAGES:
            keep_before = min(index - start, (VISION_CONTEXT_MAX_IMAGES - 1) // 2)
            keep_after = VISION_CONTEXT_MAX_IMAGES - 1 - keep_before
            start = max(0, index - keep_before)
            stop = min(len(files), index + keep_after + 1)
        images: list[str] = []
        entries: list[dict[str, Any]] = []
        for pos in range(start, stop):
            meta = files[pos]
            is_current = pos == index
            if is_current:
                try:
                    url = self._page_data_url()
                except _StageError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise _StageError(f"当前页图片编码失败：{exc}") from exc
            else:
                try:
                    url = self._context_data_url(meta)
                except Exception:  # noqa: BLE001 - 上下文页读不到 → 跳过该图，不阻断当前页
                    continue
            images.append(url)
            entry: dict[str, Any] = {
                "k": len(images),
                "page": pos + 1,
                "file_name": str(meta.get("name") or ""),
                "current": is_current,
            }
            if run_page is not None:
                entry["run_page"] = run_page
            entries.append(entry)
        current_k = next((int(e["k"]) for e in entries if e.get("current")), 1)
        previous_pages = list(range(start + 1, index + 1))
        previous_text = self._previous_pages_text_context(index)
        prompt = _render_vision_context_prompt(
            entries,
            current_k=current_k,
            page=index + 1,
            page_count=len(files),
            previous_text=previous_text,
            glossary_on=glossary_on,
            checks=checks,
            run_page=run_page,
            run_page_count=len(self.plan.files),
            organize_only=organize_only,
        )
        return {
            "images": images,
            "entries": entries,
            "current_k": current_k,
            "current_page": index + 1,
            "page_count": len(files),
            "image_pages": [int(e["page"]) for e in entries],
            "current_image_k": current_k,
            "previous_text_pages": previous_pages,
            "prompt": prompt,
            "tail": _render_vision_image_tail(entries, current_k=current_k),
            "run_page": run_page,
        }

    # -- task-311：页面上下文 / 提示词变量 / 统一 composer ----------------------
    def _page_size(self) -> tuple[int | None, int | None]:
        """当前页原图尺寸（读一次缓存；图片缺失/损坏时返回 (None, None)，不影响提示词渲染）。"""
        if self._page_dims is None:
            try:
                with Image.open(io.BytesIO(self._page_raw())) as image:
                    self._page_dims = (int(image.size[0]), int(image.size[1]))
            except Exception:  # noqa: BLE001 - 尺寸仅用于上下文/变量，读不到不阻断
                return None, None
        return self._page_dims

    def _page_context(self) -> dict[str, Any]:
        width, height = self._page_size()
        return _build_page_context(
            page=self._page_no,
            page_count=len(self.plan.files),
            width=width,
            height=height,
            source_language=self.plan.source_language,
            target_language=self.plan.target_language,
            reading_direction="rtl",
        )

    def _prompt_vars(self, lang: str | None = None) -> dict[str, Any]:
        width, height = self._page_size()
        return _prompt_variables(
            target_language=lang if lang is not None else self.plan.target_language,
            source_language=self.plan.source_language,
            page=self._page_no,
            page_count=len(self.plan.files),
            reading_direction="rtl",
            width=width,
            height=height,
        )

    # -- task-48：run 级术语表 ------------------------------------------------
    def _run_glossary(self) -> RunGlossary | None:
        """lazy 初始化 run 术语表（按目标语言；mode=off → None）。失败降级为空表，不阻断翻译。"""
        if self._glossary_ready:
            return self._glossary
        self._glossary_ready = True
        plan = self.plan.glossary
        if not (plan.apply_on or plan.extract_on or plan.organize_on):
            self._glossary = None
            return None
        target = self.plan.target_language
        if not target:
            self._glossary = None
            return None
        try:
            page_texts = gather_page_texts(self.db, [meta["fid"] for meta in self.plan.files])
        except Exception:  # noqa: BLE001 - 源文读取失败 → 不做匹配筛选
            page_texts = []
        try:
            self._glossary = RunGlossary(
                db=self.db,
                project_id=self.plan.project_id,
                target_language=target,
                run_id=self.state.id,
                plan=plan,
                page_texts=page_texts,
            )
        except Exception as exc:  # noqa: BLE001 - 术语库初始化失败不阻断翻译
            self._glossary = None
            with self.state.lock:
                self.state.glossary_stats = {
                    **glossary_off_snapshot(plan),
                    "enabled": True,
                    "mode": plan.mode,
                    "available": False,
                    "warnings": [
                        f"术语库初始化失败（{type(exc).__name__}）：{str(exc)[:160]}；本次按空术语表继续"
                    ],
                }
        return self._glossary

    def _sync_glossary_stats(self) -> None:
        with self.state.lock:
            if self._glossary is not None:
                self.state.glossary_stats = self._glossary.snapshot()
            elif not self.state.glossary_stats:
                self.state.glossary_stats = glossary_off_snapshot(self.plan.glossary)

    def _glossary_rows(self, fid: str) -> list[dict[str, Any]]:
        """当前页最终译文行（校对内容优先；供使用校验/待审确认）。"""
        lang = self.plan.target_language
        rows = self.db.query_all(
            "SELECT s.slid, s.content, t.content AS t_content, t.proofread_content AS t_proofread "
            "FROM source s LEFT JOIN translation t ON t.slid = s.slid AND t.target_language = ? "
            "WHERE s.fid = ? ORDER BY s.rank",
            (lang, fid),
        )
        out: list[dict[str, Any]] = []
        for index, row in enumerate(rows):
            translation = str(row["t_proofread"] or "").strip() or str(row["t_content"] or "").strip()
            out.append(
                {
                    "i": index,
                    "slid": str(row["slid"]),
                    "source": str(row["content"] or ""),
                    "translation": translation,
                }
            )
        return out

    def _glossary_finish_page(
        self,
        fid: str,
        *,
        raw_terms: Any = None,
        rows: list[dict[str, Any]] | None = None,
        verify_only: bool = False,
    ) -> None:
        """每页翻译 + 落库后：校验术语使用、处理 terms[]、入候选、auto 审核；异常只记 warning。"""
        g = self._run_glossary()
        if g is None:
            return
        try:
            page_rows = rows if rows is not None else self._glossary_rows(fid)
            g.finish_page(
                fid=fid,
                page=self._page_no,
                rows=page_rows,
                raw_terms=raw_terms,
                verify_only=verify_only,
            )
        except Exception as exc:  # noqa: BLE001 - 术语库失败不拖垮翻译
            g.counters["extract_failed_pages"] += 1
            g.counters["service_errors"] += 1
            g.warnings.append(f"术语库处理失败（{type(exc).__name__}）：{str(exc)[:160]}；不影响翻译结果")
        self._sync_glossary_stats()

    # -- task-67：仅整理术语库（不翻译） --------------------------------------
    def _organize_only_step(self) -> RunStep | None:
        return next((step for step in self.plan.steps if "translate" in step.tags), None)

    def _organize_page(self, step: RunStep, fid: str, page_no: int, kind: str) -> Any:
        """整理一页（不翻译/不写译文）；返回 `term_organize.OrganizePageResult`。

        * 多模态：复用 `_vision_page_context(organize_only=True)`（上下文图片 + 前页文本参考）；
        * 文字：**不读取图片、不传 images**，只用当前页原文+既有译文；
        * 模型输出只取 `terms` 入库候选；LLM 异常向上抛给 `_run_organize_only` 记录为该页失败。
        """
        lang = self.plan.target_language or ""
        rows = self._glossary_rows(fid)
        vision_ctx: dict[str, Any] | None = None
        page_ctx: dict[str, Any] | None = None
        if kind == ORGANIZE_KIND_VISION:
            vision_ctx = self._vision_page_context(fid, organize_only=True)
            page_ctx = self._page_context()
        num_predict = VISION_MAX_TOKENS if kind == ORGANIZE_KIND_VISION else TEXT_MAX_TOKENS

        def _call_llm(**kwargs: Any) -> dict[str, Any]:
            return self._llm_json(
                model=step.model,
                kind=ORGANIZE_LLM_KIND,  # usage 记为 other（不伪装成翻译）；统计仍归本 run_id
                fid=fid,
                num_predict=num_predict,
                vision_meta=vision_ctx,
                **kwargs,
            )

        organizer = self._run_glossary()
        if organizer is None:
            raise _StageError("仅整理术语库初始化失败：术语库未就绪，无法写入候选")
        return run_organize_page(
            kind=kind,
            fid=fid,
            page=page_no,
            rows=rows,
            glossary=organizer,
            target_language=lang,
            target_language_name=_lang_display(lang),
            llm_json=_call_llm,
            vision_context=vision_ctx,
            page_context=page_ctx,
        )

    def _run_organize_only(self) -> None:
        """task-67：仅逐页整理术语库（不翻译、不写译文）。

        * 不调用任何 mark/ocr/translate 步骤，不写 source/translation/corrections/order；
        * 每页 LLM 只输出 terms；候选走 `RunGlossary.finish_organize_page` → 仅 pending；
        * 无原文 / 文字模式无既有译文的页跳过并记 run warning；
        * 每页 `files_done` 照常推进；step_stats 只记本整理步（organize_only/label 供报告展示）。
        """
        step = self._organize_only_step()
        if step is None:  # pragma: no cover - _validate_run 已保证
            raise _StageError("仅整理术语库缺少自动翻译步骤")
        kind = organize_kind_for_tool(step.tool)
        stat = self._step_stat(step)
        if stat is not None:
            stat["organize_only"] = True
            stat["label"] = ORGANIZE_DISPLAY_LABEL
            stat["started_at"] = int(now_ms())
        total = len(self.plan.files)
        for page_no, meta in enumerate(self.plan.files, start=1):
            if self._cancelled():
                break
            fid = meta["fid"]
            self._page = meta
            self._raw = None
            self._data_url = None
            self._page_no = page_no
            self._set_current(meta, page_no, "translate")
            started_page = now_ms()
            failed = False
            candidates = 0
            result: Any = None
            try:
                result = self._organize_page(step, fid, page_no, kind)
            except _StageCancelled:
                break
            except _StageError as exc:
                self._record_error(fid, "glossary_organize", str(exc))
                failed = True
            except Exception as exc:  # noqa: BLE001 - 单页失败不拖垮整批
                self._record_error(fid, "glossary_organize", f"{type(exc).__name__}: {exc}")
                failed = True
            else:
                if result is not None and result.status == "skipped":
                    code = (
                        "GLOSSARY_ORGANIZE_NO_TRANSLATION"
                        if result.reason == "no_translation"
                        else "GLOSSARY_ORGANIZE_NO_SOURCE"
                    )
                    self._record_warning(
                        fid,
                        "glossary_organize",
                        code,
                        result.message or "已跳过",
                        reason=result.reason,
                    )
                elif result is not None:
                    candidates = int(result.ingest_created) + int(result.ingest_updated)
                    if int(result.omitted_rows or 0) > 0:
                        self._record_warning(
                            fid,
                            "glossary_organize",
                            "GLOSSARY_ORGANIZE_TRUNCATED",
                            f"本页原文较多：只整理前 {int(result.rows_used)} 条（其余 {int(result.omitted_rows)} 条未送模型）",
                        )
            if stat is not None:
                with self.state.lock:
                    stat["pages"] = int(stat.get("pages", 0)) + 1
                    if failed:
                        stat["pages_failed"] = int(stat.get("pages_failed", 0)) + 1
                    # boxes 口径：本次入库的候选条数（新增+更新；均为 pending，不自动采纳）
                    stat["boxes"] = int(stat.get("boxes", 0)) + candidates
                    stat["elapsed_ms"] = int(stat.get("elapsed_ms", 0)) + max(0, now_ms() - started_page)
                    stat["finished_at"] = int(now_ms())
            with self.state.lock:
                self.state.progress["files_done"] = min(
                    total, int(self.state.progress.get("files_done", 0)) + 1
                )
                if failed:
                    self.state.progress["files_failed"] = int(
                        self.state.progress.get("files_failed", 0)
                    ) + 1
                self.state.current = None
            self._sync_glossary_stats()
        with self.state.lock:
            if stat is not None:
                stat["organize_only"] = True
                stat["label"] = ORGANIZE_DISPLAY_LABEL
                stat["finished_at"] = int(now_ms())
            self.state.current = None
        self._sync_glossary_stats()

    def _glossary_prompt_context(self, kind: str) -> tuple[dict[str, Any] | None, str, str]:
        """`(compose_prompt 的 glossary flags, {{glossary}}, {{glossary_count}})`。"""
        g = self._run_glossary() if kind in TRANSLATE_KINDS else None
        plan = self.plan.glossary
        if g is None or not plan.apply_on:
            return None, NO_GLOSSARY_TEXT, "0"
        flags = {
            "apply": True,
            "extract": bool(plan.extract_on and kind in GLOSSARY_EXTRACT_KINDS),
            "mode": plan.mode,
        }
        return flags, g.render(), str(g.count())

    def _compose_system(
        self, step: RunStep, kind: str, checks: dict[str, bool] | None = None
    ) -> str:
        """运行时 system prompt 的唯一入口：与 preview 共用 `compose_prompt`（同一份结果）。"""
        glossary_flags, glossary_text, glossary_count = self._glossary_prompt_context(kind)
        variables = self._prompt_vars()
        variables["glossary"] = glossary_text
        variables["glossary_count"] = glossary_count
        result = compose_prompt(
            kind=kind,
            checks=checks,
            custom=step.prompt,
            profile=step.profile,
            overrides=step.prompt_overrides,
            variables=variables,
            glossary=glossary_flags,
        )
        return result["system_prompt"]

    # -- LLM 调用 -----------------------------------------------------------
    def _profile_max_tokens(self, profile_id: str) -> int | None:
        """profile **显式**设置的 `params.max_tokens`（>0）；未设/读取失败 → None。"""
        try:
            profiles = getattr(self.llm, "profiles", None)
            profile = profiles.get(profile_id) if profiles is not None else None
        except Exception:  # noqa: BLE001 - 预算查询失败不拖垮调用
            profile = None
        if profile is None:
            return None
        raw = (getattr(profile, "params", None) or {}).get("max_tokens")
        try:
            parsed = int(raw) if raw is not None and not isinstance(raw, bool) else None
        except (TypeError, ValueError):
            parsed = None
        return parsed if parsed is not None and parsed > 0 else None

    def _effective_num_predict(
        self,
        *,
        profile_id: str,
        step_budget: int,
        reasoning: str | None,
        fallback: bool = False,
    ) -> int | None:
        """本次调用要**显式发送**的输出预算；None = 请求不发送 max_tokens（模型默认）。

        Round18 语义（用户要求「模型温度和最大输出 token 用模型自带配置」）：
        * **初始调用（fallback=False）**：只尊重 profile 显式 `params.max_tokens`（>0）。
          profile 未设（None/缺失）→ 返回 None：不发送步骤预算 `VISION_MAX_TOKENS` /
          `TEXT_MAX_TOKENS`，也**不因 reasoning 非 off 抬到 8192**（首试不设置任何输出上限）；
        * profile 显式设了 `max_tokens` → 保持 task-55 行为：用它（即使比步骤预算小，尊重用户；
          截断时错误会带 finish_reason=length 提示）；`reasoning` 非 off 时至少
          `REASONING_MIN_MAX_TOKENS`（8192）且不低于步骤预算，给思考留空间；
        * **内部回退/重试（fallback=True）**：自动关闭思考（on→off）或截断升级时必须带明确
          预算 → profile 未设时用步骤预算兜底（reasoning 非 off 仍抬到至少 8192）；
        * profile 读取失败（测试替身/配置异常）→ 视同未设，不拖垮整页。
        """
        budget = max(1, int(step_budget))
        profile_max = self._profile_max_tokens(profile_id)
        if profile_max is None:
            if not fallback:
                return None
            effective = budget
        else:
            effective = profile_max
        if reasoning and str(reasoning).strip().lower() != "off":
            effective = max(effective, budget, REASONING_MIN_MAX_TOKENS)
        return max(1, effective)

    def _effective_timeout_s(self, profile_id: str) -> float:
        """本次调用超时：与 profile `params.timeout_s` 对齐（不超过 `LLM_TIMEOUT_S`）。

        task-59：此前硬编码 240s 覆盖了用户 profile 的 120s；现在 profile 设了更短值就尊重它
        （on 首试另有 `first_content_timeout_s=45` 早停；流式下 timeout 语义为读空闲超时）。
        """
        timeout = float(LLM_TIMEOUT_S)
        try:
            profiles = getattr(self.llm, "profiles", None)
            profile = profiles.get(profile_id) if profiles is not None else None
            raw = (getattr(profile, "params", None) or {}).get("timeout_s")
            if raw is not None and not isinstance(raw, bool):
                parsed = float(raw)
                if parsed > 0:
                    timeout = min(timeout, parsed)
        except Exception:  # noqa: BLE001 - 超时查询失败不拖垮调用
            pass
        return max(1.0, timeout)

    # -- task-59：思考回退（on→off）/ sticky / 流式进度 / 调用追踪 -----------------
    _REASONING_OFF_VALUES = {"off", "none", "disabled", "false", "0"}

    @classmethod
    def _reasoning_is_on(cls, value: Any) -> bool:
        if value is None:
            return False
        return str(value).strip().lower() not in cls._REASONING_OFF_VALUES

    def _supports_reasoning_off(self, model: dict[str, Any]) -> bool:
        """该模型是否允许关闭思考（有 `reasoning_efforts` 用其判断，否则查 provider 能力表）。"""
        efforts = model.get("reasoning_efforts")
        if isinstance(efforts, (list, tuple)) and efforts:
            return "off" in {str(item).strip().lower() for item in efforts}
        try:
            spec = get_provider(str(model.get("provider") or ""))
            return "off" in {
                str(item).strip().lower()
                for item in (getattr(spec, "reasoning_options", None) or [])
            }
        except Exception:  # noqa: BLE001 - 能力未知 → 不冒险回退
            return False

    def _publish_llm_live(self) -> None:
        live = getattr(self, "_llm_live", None)
        if not isinstance(live, dict):
            return
        public = {key: value for key, value in live.items() if not key.startswith("_")}
        if not hasattr(self.state, "llm_stream"):
            return
        with self.state.lock:
            self.state.llm_stream = dict(public)
            current = getattr(self.state, "current", None)
            if isinstance(current, dict):
                current["llm_stream"] = dict(public)

    def _start_llm_live(
        self,
        *,
        kind: str,
        fid: str,
        reasoning: str | None,
        attempt_no: int,
        fallback: bool,
        images: list[str] | None,
        vision_meta: dict[str, Any] | None,
    ) -> None:
        now = now_ms()
        self._llm_live_buffers = {"content": "", "reasoning": ""}
        meta = vision_meta or {}
        self._llm_live = {
            "state": "calling",
            "page": int(getattr(self, "_page_no", 1) or 1),
            "file_id": fid,
            "kind": kind,
            "reasoning": "on" if self._reasoning_is_on(reasoning) else "off",
            "attempt": int(attempt_no),
            "fallback": bool(fallback),
            "thinking_chars": 0,
            "content_chars": 0,
            "content_preview": "",
            "thinking_preview": "",
            "image_count": len(images or []),
            "image_pages": list(meta.get("image_pages") or []),
            "current_image_k": meta.get("current_image_k"),
            "previous_text_pages": list(meta.get("previous_text_pages") or []),
            "streamed": None,
            "stream_fallback": None,
            "started_at": now,
            "updated_at": now,
            "elapsed_ms": 0,
            "_published_at": 0,
        }
        self._publish_llm_live()

    def _on_llm_delta(self, kind: str, text: str) -> None:
        """llm-stream `on_delta(kind, text)` 回调：只保留有界计数/预览，不落全量思考与正文。"""
        live = getattr(self, "_llm_live", None)
        if not isinstance(live, dict):
            return
        token = str(kind or "").strip().lower()
        chunk = str(text or "")
        if token in {"content", "text", "message"}:
            self._llm_live_buffers["content"] = (
                self._llm_live_buffers["content"] + chunk
            )[-2000:]
            live["content_chars"] = int(live.get("content_chars", 0)) + len(chunk)
            live["state"] = "streaming"
        elif token in {"reasoning", "thinking", "reasoning_content"}:
            self._llm_live_buffers["reasoning"] = (
                self._llm_live_buffers["reasoning"] + chunk
            )[-2000:]
            live["thinking_chars"] = int(live.get("thinking_chars", 0)) + len(chunk)
            live["state"] = "streaming"
        elif token == "finish":
            live["finish_reason"] = chunk[:40]
        elif token == "fallback":
            live["stream_fallback"] = chunk[:80]
        elif token == "error":
            live["error"] = chunk[:240]
            live["state"] = "error"
        else:
            return
        now = now_ms()
        live["updated_at"] = now
        live["elapsed_ms"] = max(0, now - int(live.get("started_at") or now))
        if token in {"content", "text", "message", "reasoning", "thinking", "reasoning_content"}:
            if now - int(live.get("_published_at") or 0) < 120:
                return
            live["content_preview"] = " ".join(
                self._llm_live_buffers["content"].split()
            )[:200]
            live["thinking_preview"] = " ".join(
                self._llm_live_buffers["reasoning"].split()
            )[-200:]
            live["_published_at"] = now
        self._publish_llm_live()

    def _finish_llm_live(
        self, attempt: dict[str, Any] | None, *, streaming_meta: dict[str, Any] | None = None
    ) -> None:
        live = getattr(self, "_llm_live", None)
        if not isinstance(live, dict):
            return
        now = now_ms()
        data = attempt or {}
        content = str(data.get("content") or "")
        thinking = str(data.get("thinking") or "")
        live["content_chars"] = max(int(live.get("content_chars", 0)), len(content))
        live["thinking_chars"] = max(int(live.get("thinking_chars", 0)), len(thinking))
        live["content_preview"] = " ".join(content.split())[:200]
        live["thinking_preview"] = " ".join(thinking.split())[-200:]
        live["finish_reason"] = str(data.get("finish_reason") or "")
        live["truncated"] = bool(data.get("truncated"))
        live["state"] = (
            "done" if data.get("parsed") is not None and not data.get("truncated") else "error"
        )
        if streaming_meta:
            live["streamed"] = streaming_meta.get("streamed")
            live["stream_fallback"] = streaming_meta.get("stream_fallback")
        live["updated_at"] = now
        live["elapsed_ms"] = int(
            data.get("elapsed_ms") or max(0, now - int(live.get("started_at") or now))
        )
        self._publish_llm_live()

    def _append_llm_trace(
        self,
        *,
        kind: str,
        fid: str,
        attempt: dict[str, Any],
        requested_reasoning: str | None,
        fallback: bool,
        attempt_no: int,
        images: list[str] | None,
        vision_meta: dict[str, Any] | None,
        streaming_meta: dict[str, Any] | None,
    ) -> None:
        if not hasattr(self.state, "llm_trace"):
            return
        meta = vision_meta or {}
        content = str(attempt.get("content") or "")
        if attempt.get("error_code"):
            outcome = "error"
        elif attempt.get("parsed") is not None and not attempt.get("truncated"):
            outcome = "ok"
        elif attempt.get("truncated"):
            outcome = "truncated"
        elif not content.strip():
            outcome = "empty_output"
        else:
            outcome = "invalid_json"
        entry = {
            "page": int(getattr(self, "_page_no", 1) or 1),
            "file_id": fid,
            "kind": kind,
            "requested_reasoning": str(requested_reasoning or ""),
            "reasoning": str(attempt.get("reasoning") or ""),
            "attempt": int(attempt_no),
            "fallback": bool(fallback),
            "budget": int(attempt.get("num_predict") or 0),
            "image_count": len(images or []),
            "image_pages": list(meta.get("image_pages") or []),
            "current_image_k": meta.get("current_image_k"),
            "previous_text_pages": list(meta.get("previous_text_pages") or []),
            "finish_reason": str(attempt.get("finish_reason") or ""),
            "truncated": bool(attempt.get("truncated")),
            "thinking_chars": len(str(attempt.get("thinking") or "")),
            "content_chars": len(content),
            "outcome": outcome,
            "streamed": (streaming_meta or {}).get("streamed"),
            "stream_fallback": (streaming_meta or {}).get("stream_fallback"),
            "elapsed_ms": int(attempt.get("elapsed_ms") or 0),
        }
        with self.state.lock:
            if len(self.state.llm_trace) < MAX_LLM_TRACE:
                self.state.llm_trace.append(entry)

    def _reasoning_fallback_snapshot(self) -> dict[str, Any] | None:
        value = getattr(self, "_reasoning_fallback", None)
        return value if isinstance(value, dict) else None

    def _publish_reasoning_fallback(self) -> None:
        if not hasattr(self.state, "reasoning_fallback"):
            return
        snap = self._reasoning_fallback_snapshot()
        with self.state.lock:
            self.state.reasoning_fallback = dict(snap) if snap else None

    def _begin_reasoning_fallback(
        self,
        *,
        trigger: str,
        fid: str,
        kind: str,
        model: dict[str, Any],
        original_reasoning: str | None,
        attempt: dict[str, Any],
        fallback_budget: int,
    ) -> None:
        snap = self._reasoning_fallback_snapshot()
        if snap is None:
            snap = {
                "active": True,
                "trigger": trigger,
                "page": int(getattr(self, "_page_no", 1) or 1),
                "file_id": fid,
                "stage": kind,
                "at": now_ms(),
                "from_reasoning": str(original_reasoning or ""),
                "to_reasoning": "off",
                "provider": str(model.get("provider") or ""),
                "model": str(model.get("model") or ""),
                "profile_id": str(model.get("profile_id") or ""),
                "budget": int(attempt.get("num_predict") or 0),
                "fallback_budget": int(fallback_budget),
                "fallback_calls": 0,
                "calls_forced_off": 0,
                "fallback_ok": None,
                "first_finish_reason": str(attempt.get("finish_reason") or ""),
                "first_thinking_chars": len(str(attempt.get("thinking") or "")),
                "first_content_chars": len(str(attempt.get("content") or "")),
            }
            self._reasoning_fallback = snap
        snap["fallback_calls"] = int(snap.get("fallback_calls", 0)) + 1
        self._publish_reasoning_fallback()

    def _finish_reasoning_fallback(
        self, *, ok: bool, attempt: dict[str, Any] | None = None, error: str = ""
    ) -> None:
        snap = self._reasoning_fallback_snapshot()
        if snap is None:
            return
        snap["fallback_ok"] = bool(ok)
        snap["finished_at"] = now_ms()
        if attempt is not None:
            snap["fallback_finish_reason"] = str(attempt.get("finish_reason") or "")
            snap["fallback_thinking_chars"] = len(str(attempt.get("thinking") or ""))
            snap["fallback_content_chars"] = len(str(attempt.get("content") or ""))
        if error:
            snap["error"] = error[:300]
        self._publish_reasoning_fallback()

    def _maybe_sticky_slow_on_success(
        self,
        attempt: dict[str, Any],
        *,
        fid: str,
        kind: str,
        model: dict[str, Any],
        original_reasoning: str | None,
    ) -> None:
        """on 成功但耗时 ≥ 阈值（默认 90s）→ 本 run 后续改用 off（当前页结果保留；为即时性）。"""
        elapsed_ms = int(attempt.get("elapsed_ms") or 0)
        threshold_ms = int(REASONING_SLOW_FALLBACK_S * 1000)
        if elapsed_ms < threshold_ms or self._reasoning_fallback_snapshot() is not None:
            return
        snap = {
            "active": True,
            "trigger": "slow",
            "page": int(getattr(self, "_page_no", 1) or 1),
            "file_id": fid,
            "stage": kind,
            "at": now_ms(),
            "from_reasoning": str(original_reasoning or ""),
            "to_reasoning": "off",
            "provider": str(model.get("provider") or ""),
            "model": str(model.get("model") or ""),
            "profile_id": str(model.get("profile_id") or ""),
            "budget": int(attempt.get("num_predict") or 0),
            "fallback_budget": 0,
            "fallback_calls": 0,
            "calls_forced_off": 0,
            "fallback_ok": True,
            "slow_elapsed_ms": elapsed_ms,
            "first_finish_reason": str(attempt.get("finish_reason") or ""),
            "first_thinking_chars": len(str(attempt.get("thinking") or "")),
            "first_content_chars": len(str(attempt.get("content") or "")),
            "finished_at": now_ms(),
        }
        self._reasoning_fallback = snap
        self._publish_reasoning_fallback()
        self._record_warning(
            fid,
            kind,
            "LLM_REASONING_SLOW",
            f"思考开启的调用成功但耗时 {elapsed_ms / 1000:.1f}s（阈值 {REASONING_SLOW_FALLBACK_S:.0f}s）；"
            "本 run 后续 LLM 调用自动改用 off（本页结果保留）",
            trigger="slow",
            sticky=True,
            fallback_ok=True,
            elapsed_ms=elapsed_ms,
            threshold_ms=threshold_ms,
        )

    def _warn_reasoning_fallback(
        self,
        *,
        fid: str,
        kind: str,
        trigger: str,
        attempt: dict[str, Any],
        fallback_ok: bool,
        fallback_budget: int,
        fallback_attempt: dict[str, Any] | None = None,
        fallback_error: str = "",
        accepted_truncated: bool = False,
    ) -> None:
        thinking_chars = len(str(attempt.get("thinking") or ""))
        content_chars = len(str(attempt.get("content") or "").strip())
        if fallback_ok:
            outcome = "重试成功（正文 JSON）；本 run 后续 LLM 调用固定使用 off"
        else:
            outcome = f"重试仍失败（{fallback_error or '正文为空/非 JSON/截断'}）"
            if accepted_truncated:
                outcome += "；已保留正文中完整 JSON（截断风险，另记 warning）"
        message = (
            f"思考开启时输出不可用（{trigger}；finish_reason={attempt.get('finish_reason') or '?'}，"
            f"正文 {content_chars} 字符 / reasoning {thinking_chars} 字符），已自动关闭思考"
            f"（reasoning=off，预算 {int(fallback_budget)}）重试；{outcome}"
        )
        extra: dict[str, Any] = {
            "from_reasoning": "on",
            "to_reasoning": "off",
            "trigger": trigger,
            "fallback_ok": bool(fallback_ok),
            "fallback_budget": int(fallback_budget),
            "thinking_chars": thinking_chars,
            "content_chars": content_chars,
            "finish_reason": str(attempt.get("finish_reason") or ""),
            "sticky": True,
            "elapsed_ms": int(attempt.get("elapsed_ms") or 0),
        }
        if fallback_attempt is not None:
            extra["fallback_finish_reason"] = str(fallback_attempt.get("finish_reason") or "")
            extra["fallback_thinking_chars"] = len(str(fallback_attempt.get("thinking") or ""))
            extra["fallback_content_chars"] = len(str(fallback_attempt.get("content") or ""))
        if fallback_error:
            extra["error"] = fallback_error[:200]
        self._record_warning(
            fid,
            kind,
            "LLM_REASONING_FALLBACK" if fallback_ok else "LLM_REASONING_FALLBACK_FAILED",
            message,
            **extra,
        )

    def _warn_truncated_accepted(
        self, *, fid: str, kind: str, attempt: dict[str, Any], source: str
    ) -> None:
        self._record_warning(
            fid,
            kind,
            "LLM_OUTPUT_TRUNCATED_ACCEPTED",
            "输出达到 max_tokens / 模型默认上限被截断（finish_reason="
            f"{attempt.get('finish_reason') or '?'}），但正文含完整 JSON 对象，已接受并继续；"
            "建议提高 max_tokens 或关闭思考",
            finish_reason=str(attempt.get("finish_reason") or ""),
            truncated=True,
            source=source,
            elapsed_ms=int(attempt.get("elapsed_ms") or 0),
        )

    @staticmethod
    def _next_truncation_budget(current: int | None, *, step_budget: int = 0) -> int | None:
        """截断后的一次预算升级：至少 4096（12 框），最多 16384；不能更高 → None。

        `current=None` 表示首试没有发送 max_tokens（模型默认上限）→ 此时以步骤预算
        `step_budget` 为基数选一个明确的升级预算（TEXT 2048 → 4096；VISION 3072 → 6144）。
        返回的预算仅用于**内部重试**，不会改变首试"未设就不发送"的语义。
        """
        base = int(current) if current is not None else max(1, int(step_budget or 0))
        next_budget = min(
            max(base * 2, REASONING_FALLBACK_MIN_MAX_TOKENS),
            OFF_TRUNCATION_RETRY_MAX_TOKENS,
        )
        if current is None:
            return max(1, next_budget)
        return next_budget if next_budget > int(current) else None

    def _recover_reasoning_last_resort(
        self, attempt: dict[str, Any], *, fid: str, kind: str
    ) -> dict[str, Any] | None:
        """最后兜底：仅当**未被截断**且 reasoning/thinking 中有完整 JSON 对象时恢复；截断时不恢复。"""
        thinking = str(attempt.get("thinking") or "")
        if not thinking.strip() or attempt.get("truncated"):
            return None
        try:
            recovered = _extract_json_from_reasoning(thinking)
        except ValueError:
            return None
        content = str(attempt.get("content") or "")
        reasoning_preview = " ".join(thinking.split())[:160]
        content_preview = " ".join(content.split())[:120]
        self._record_warning(
            fid,
            kind,
            "LLM_JSON_RECOVERED_FROM_REASONING",
            (
                f"正文{'为空' if not content.strip() else '不是合法 JSON'}，已从 reasoning/thinking 恢复 JSON"
                f"（正文 {len(content)} 字符 / reasoning {len(thinking)} 字符）；raw: {reasoning_preview!r}"
            ),
            recovered_from="reasoning",
            content_preview=content_preview,
            reasoning_preview=reasoning_preview,
        )
        return recovered

    @staticmethod
    def _llm_json_failure(attempt: dict[str, Any], *, suffix: str = "") -> _StageError:
        """构造与 task-55 完全兼容的清楚错误（空输出 / 非 JSON / 截断提示）。"""
        content = str(attempt.get("content") or "")
        thinking = str(attempt.get("thinking") or "")
        finish_reason = str(attempt.get("finish_reason") or "")
        note = str(attempt.get("note") or "")
        content_error = str(attempt.get("content_error") or "")
        truncated = bool(attempt.get("truncated"))
        truncation_hint = (
            "；输出达到 max_tokens / 模型默认上限被截断（finish_reason=length）"
            "——请提高 max_tokens 或关闭思考"
            if truncated
            else ""
        )
        if not content.strip():
            detail = note or (
                "返回内容为空（thinking 有内容但 content 为空）；请检查该模型是否支持当前调用方式"
                if thinking.strip()
                else "返回内容为空"
            )
            if thinking.strip():
                detail += f"；reasoning/thinking 有 {len(thinking)} 字符，但未找到完整 JSON 对象"
            detail += truncation_hint
            return _StageError(f"LLM 输出为空：{detail}{suffix}")
        snippet = content.strip().replace("\n", " ")[:160]
        reasoning_hint = (
            f"；reasoning/thinking 有 {len(thinking)} 字符，但未找到完整 JSON 对象"
            if thinking.strip()
            else ""
        )
        return _StageError(
            f"LLM 输出无法解析为 JSON（{content_error or '未知错误'}）：{snippet!r}"
            f"{reasoning_hint}{truncation_hint}{suffix}"
        )

    def _run_chat_request(
        self, request: LlmChatRequest, *, first_content_timeout_s: float | None = None
    ) -> dict[str, Any]:
        """一次 LLM 请求：优先真流式（`chat_stream`，不支持 SSE 的 provider 由其内部回退非流式），否则旧 `chat()`。

        * 传 `should_cancel=self._cancelled`：思考/流式期间取消能在下一个 SSE 事件生效（不等整次调用返回）；
        * `first_content_timeout_s`：on 首试（如 45s）仍无正文 → 早停 → 由 `_llm_json` 自动 off 重试；
          off 重试/普通调用为 None（不设首正文限制）。
        """
        stream_fn = getattr(self.llm, "chat_stream", None)
        if callable(stream_fn):
            def _on_delta(delta_kind: str, text: str) -> None:
                self._on_llm_delta(delta_kind, text)

            try:
                return asyncio.run(
                    stream_fn(
                        request,
                        on_delta=_on_delta,
                        should_cancel=self._cancelled,
                        first_content_timeout_s=first_content_timeout_s,
                    )
                )
            except LlmStreamAborted as exc:  # 调用方取消/主动中止 → 不写库、不记错误
                raise _StageCancelled() from exc
        return asyncio.run(self.llm.chat(request))

    def _llm_json_attempt(
        self,
        *,
        model: dict[str, Any],
        provider: str,
        kind: str,
        fid: str,
        system: str,
        user: str,
        images: list[str] | None,
        reasoning: str | None,
        num_predict: int | None,
        attempt_no: int,
        fallback: bool,
        requested_reasoning: str | None,
        vision_meta: dict[str, Any] | None,
        first_content_timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """发一次 LLM 请求并解析正文 JSON；传输错误抛 `_LlmCallError`（带错误码），空/坏 JSON/截断由调用方决策。

        `num_predict=None` = 不覆盖 profile 的 max_tokens（profile 也没设时请求里就没有
        max_tokens / options.num_predict / options.max_tokens → 使用模型自带默认）。
        """
        budget_trace = int(num_predict) if num_predict is not None else None
        request = LlmChatRequest(
            profile_id=model["profile_id"],
            model=model["model"],
            reasoning=reasoning,
            messages=[ChatMessage(role="system", content=system), ChatMessage(role="user", content=user)],
            # 自动翻译/打标/提取要求 JSON 正文：只对确认支持 JSON 输出约束的 provider 发 format=json
            # （ollama→format:"json"；mimo/openai/deepseek/moonshot→response_format:json_object；
            #  MiMo 2026-12-28 实测；能力表见 llm/providers.py::JSON_MODE_PROVIDERS）。
            # 其余 provider 保持旧行为（不自动附加 response_format，防 400）。
            format="json" if supports_json_mode(provider) else None,
            num_predict=budget_trace,
            timeout_s=self._effective_timeout_s(str(model["profile_id"])),
            images=images or None,
            usage_kind=kind,  # type: ignore[arg-type]
            run_id=self.state.id,
            page_id=fid,
        )
        self._start_llm_live(
            kind=kind,
            fid=fid,
            reasoning=reasoning,
            attempt_no=attempt_no,
            fallback=fallback,
            images=images,
            vision_meta=vision_meta,
        )
        started = time.perf_counter()
        try:
            result = self._run_chat_request(
                request, first_content_timeout_s=first_content_timeout_s
            )
        except _StageCancelled:  # pragma: no cover - 防御
            self._finish_llm_live(None)
            raise
        except ApiError as exc:
            self._finish_llm_live(None)
            self._append_llm_trace(
                kind=kind,
                fid=fid,
                attempt={
                    "parsed": None,
                    "content": "",
                    "thinking": "",
                    "finish_reason": "",
                    "truncated": False,
                    "error_code": str(exc.code or "LLM_ERROR"),
                    "elapsed_ms": int(round((time.perf_counter() - started) * 1000)),
                    "num_predict": budget_trace,
                    "reasoning": reasoning,
                },
                requested_reasoning=requested_reasoning,
                fallback=fallback,
                attempt_no=attempt_no,
                images=images,
                vision_meta=vision_meta,
                streaming_meta=None,
            )
            raise _LlmCallError(
                f"LLM 调用失败：{exc.code}：{exc.message}", code=str(exc.code or "")
            ) from exc
        except Exception as exc:  # noqa: BLE001
            self._finish_llm_live(None)
            self._append_llm_trace(
                kind=kind,
                fid=fid,
                attempt={
                    "parsed": None,
                    "content": "",
                    "thinking": "",
                    "finish_reason": "",
                    "truncated": False,
                    "error_code": type(exc).__name__,
                    "elapsed_ms": int(round((time.perf_counter() - started) * 1000)),
                    "num_predict": budget_trace,
                    "reasoning": reasoning,
                },
                requested_reasoning=requested_reasoning,
                fallback=fallback,
                attempt_no=attempt_no,
                images=images,
                vision_meta=vision_meta,
                streaming_meta=None,
            )
            raise _LlmCallError(
                f"LLM 调用失败：{type(exc).__name__}: {exc}"
            ) from exc
        if self._cancelled():
            self._finish_llm_live(None)
            raise _StageCancelled()
        content = str(result.get("content") or "")
        thinking = str(result.get("thinking") or "")
        finish_reason = result.get("finish_reason") or result.get("done_reason")
        note = str(result.get("note") or "")
        content_error = ""
        parsed: dict[str, Any] | None = None
        if content.strip():
            try:
                parsed = _extract_json_object(content)
            except ValueError as exc:
                content_error = str(exc)
        else:
            content_error = "空输出"
        truncated = str(finish_reason or "").strip().lower() in {"length", "max_tokens"}
        elapsed_ms = int(round((time.perf_counter() - started) * 1000))
        attempt = {
            "parsed": parsed,
            "content": content,
            "thinking": thinking,
            "finish_reason": str(finish_reason or ""),
            "truncated": truncated,
            "content_error": content_error,
            "note": note,
            "elapsed_ms": elapsed_ms,
            "num_predict": budget_trace,
            "reasoning": reasoning,
        }
        streaming_meta = {
            "streamed": result.get("streamed"),
            "stream_fallback": result.get("stream_fallback"),
        }
        self._finish_llm_live(attempt, streaming_meta=streaming_meta)
        self._append_llm_trace(
            kind=kind,
            fid=fid,
            attempt=attempt,
            requested_reasoning=requested_reasoning,
            fallback=fallback,
            attempt_no=attempt_no,
            images=images,
            vision_meta=vision_meta,
            streaming_meta=streaming_meta,
        )
        return attempt

    def _llm_json(
        self,
        *,
        model: dict[str, Any] | None,
        kind: str,
        fid: str,
        system: str,
        user: str,
        images: list[str] | None = None,
        num_predict: int = TEXT_MAX_TOKENS,
        vision_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """一次 JSON 调用（task-59）：

        * **首试（初始调用）**：profile 显式设了 `params.max_tokens` → 按原 task-55 逻辑发送
          （reasoning 非 off 时至少 8192 / 不低于步骤预算）；profile 未设 → 首试**不发送**
          max_tokens / num_predict（`LlmChatRequest.num_predict=None`，用模型自带默认；
          即使 reasoning=on 也不抬到 8192）。步骤预算只用于内部回退/重试兜底；
        * 正文有合法 JSON → 永远优先返回；
        * **reasoning 非 off** 时：正文截断/为空/非 JSON → 自动以 `reasoning=off` 重试（若模型支持 off），
          预算至少 4096（明确重试预算；profile 未设时取步骤预算与 4096 的较大值）；
          成功后写 warning `LLM_REASONING_FALLBACK` 并 **sticky**（本 run 后续默认 off）；
          reasoning 恢复仅作**最后兜底**且**截断时不恢复**；
        * off（或 sticky 强制 off）时：截断且无完整 JSON → 一次预算升级重试（≥4096，≤16384；
          首试未发送预算时以步骤预算为基数升级，如 TEXT 2048 → 4096、VISION 3072 → 6144）；
          正文完整但截断 → 接受并 warning；非截断的 reasoning-only 仍沿用旧恢复语义（兼容 task-55）；
        * 参数：`images`（多图）、`vision_meta`（上下文追踪字段，不进请求）。
        """
        if model is None:  # pragma: no cover - 提交时已校验
            raise _StageError("未选择模型")
        provider = str(model.get("provider") or "")
        profile_id = str(model["profile_id"])
        original_reasoning = model.get("reasoning") or None
        reasoning = original_reasoning
        sticky = self._reasoning_fallback_snapshot()
        if self._reasoning_is_on(reasoning) and sticky and sticky.get("active"):
            # sticky：本 run 已确认思考不可靠 → 后续调用直接 off，不再等 on 的 3–4 分钟。
            reasoning = "off"
            sticky["calls_forced_off"] = int(sticky.get("calls_forced_off", 0)) + 1
            self._publish_reasoning_fallback()
        # 首试预算：profile 显式 max_tokens → 具体值；未设 → None（首试不发送）。
        budget = self._effective_num_predict(
            profile_id=profile_id, step_budget=int(num_predict), reasoning=reasoning
        )

        def _attempt(**overrides: Any) -> dict[str, Any]:
            params: dict[str, Any] = {
                "model": model,
                "provider": provider,
                "kind": kind,
                "fid": fid,
                "system": system,
                "user": user,
                "images": images,
                "reasoning": reasoning,
                "num_predict": budget,
                "attempt_no": 1,
                "fallback": False,
                "requested_reasoning": original_reasoning,
                "vision_meta": vision_meta,
            }
            params.update(overrides)
            # 思考 on 首试：45s 仍无正文 → 早停 → 自动 off 重试；off 重试/普通调用不设首正文超时。
            params["first_content_timeout_s"] = (
                THINK_FIRST_CONTENT_TIMEOUT_S
                if self._reasoning_is_on(params.get("reasoning"))
                else None
            )
            return self._llm_json_attempt(**params)

        try:
            first = _attempt()
        except _StageCancelled:
            raise
        except _LlmCallError as exc:
            # on 首试的早停（LLM_TIMEOUT）/ 流断（LLM_STREAM_INCOMPLETE）/ 流错误（LLM_STREAM_ERROR）
            # 也视为「思考不可靠」→ 自动 off 重试（若模型支持关闭思考）；其它错误照旧直接失败。
            if not (
                self._reasoning_is_on(reasoning)
                and exc.code in REASONING_FALLBACK_ERROR_CODES
                and self._supports_reasoning_off(model)
            ):
                raise
            first = {
                "parsed": None,
                "content": "",
                "thinking": "",
                "finish_reason": "",
                "truncated": False,
                "content_error": "",
                "note": str(exc),
                "elapsed_ms": 0,
                "num_predict": budget,
                "reasoning": reasoning,
                "error_code": exc.code,
            }
            first_transport_trigger = "timeout" if exc.code == "LLM_TIMEOUT" else "stream_error"
        else:
            first_transport_trigger = ""

        if self._reasoning_is_on(reasoning):
            # ---- on 路径：正文完整且未截断才算成功 ----
            if first["parsed"] is not None and not first["truncated"]:
                self._maybe_sticky_slow_on_success(
                    first, fid=fid, kind=kind, model=model, original_reasoning=original_reasoning
                )
                return first["parsed"]
            if first_transport_trigger:
                trigger = first_transport_trigger
            elif first["truncated"]:
                trigger = "length"
            elif not str(first["content"]).strip():
                trigger = "empty"
            else:
                trigger = "invalid_json"
            if not self._supports_reasoning_off(model):
                if first["parsed"] is not None:
                    self._warn_truncated_accepted(fid=fid, kind=kind, attempt=first, source="content_on_truncated")
                    return first["parsed"]
                recovered = self._recover_reasoning_last_resort(first, fid=fid, kind=kind)
                if recovered is not None:
                    return recovered
                raise self._llm_json_failure(
                    first, suffix="；该模型不支持关闭思考（reasoning=off），无法自动回退"
                )
            fallback_budget = max(
                self._effective_num_predict(
                    profile_id=profile_id,
                    step_budget=int(num_predict),
                    reasoning="off",
                    fallback=True,
                )
                or 1,
                REASONING_FALLBACK_MIN_MAX_TOKENS,
            )
            self._begin_reasoning_fallback(
                trigger=trigger,
                fid=fid,
                kind=kind,
                model=model,
                original_reasoning=original_reasoning,
                attempt=first,
                fallback_budget=fallback_budget,
            )
            try:
                second = _attempt(
                    reasoning="off",
                    num_predict=fallback_budget,
                    attempt_no=2,
                    fallback=True,
                )
            except _StageCancelled:
                raise
            except _StageError as exc:
                self._finish_reasoning_fallback(ok=False, error=str(exc))
                self._warn_reasoning_fallback(
                    fid=fid,
                    kind=kind,
                    trigger=trigger,
                    attempt=first,
                    fallback_ok=False,
                    fallback_budget=fallback_budget,
                    fallback_error=str(exc),
                    accepted_truncated=first["parsed"] is not None,
                )
                if first["parsed"] is not None:
                    self._warn_truncated_accepted(
                        fid=fid, kind=kind, attempt=first, source="content_on_truncated"
                    )
                    return first["parsed"]
                recovered = self._recover_reasoning_last_resort(first, fid=fid, kind=kind)
                if recovered is not None:
                    return recovered
                raise _StageError(
                    f"{self._llm_json_failure(first)}；已自动关闭思考（reasoning=off）重试仍失败：{exc}"
                ) from exc
            accepted = second
            if second["parsed"] is None and second["truncated"]:
                nxt = self._next_truncation_budget(fallback_budget)
                if nxt is not None:
                    try:
                        third = _attempt(
                            reasoning="off", num_predict=nxt, attempt_no=3, fallback=True
                        )
                    except _StageCancelled:
                        raise
                    except _StageError:
                        third = None
                    if third is not None:
                        accepted = third
            if accepted["parsed"] is not None and not accepted["truncated"]:
                self._finish_reasoning_fallback(ok=True, attempt=accepted)
                self._warn_reasoning_fallback(
                    fid=fid,
                    kind=kind,
                    trigger=trigger,
                    attempt=first,
                    fallback_ok=True,
                    fallback_budget=int(accepted.get("num_predict") or fallback_budget),
                    fallback_attempt=accepted,
                )
                return accepted["parsed"]
            # 回退仍失败：先保留能拿到的完整 JSON（截断但完整/原 on 正文完整），再考虑 reasoning 兜底。
            self._finish_reasoning_fallback(
                ok=False, attempt=accepted, error="关闭思考后仍无完整 JSON/仍被截断"
            )
            self._warn_reasoning_fallback(
                fid=fid,
                kind=kind,
                trigger=trigger,
                attempt=first,
                fallback_ok=False,
                fallback_budget=int(accepted.get("num_predict") or fallback_budget),
                fallback_attempt=accepted,
                fallback_error="关闭思考后仍无完整 JSON/仍被截断",
                accepted_truncated=(first["parsed"] is not None or accepted["parsed"] is not None),
            )
            if first["parsed"] is not None:
                self._warn_truncated_accepted(
                    fid=fid, kind=kind, attempt=first, source="content_on_truncated"
                )
                return first["parsed"]
            if accepted["parsed"] is not None:
                self._warn_truncated_accepted(
                    fid=fid, kind=kind, attempt=accepted, source="content_off_truncated"
                )
                return accepted["parsed"]
            recovered = self._recover_reasoning_last_resort(first, fid=fid, kind=kind)
            if recovered is not None:
                return recovered
            raise self._llm_json_failure(
                accepted,
                suffix=(
                    f"；已自动关闭思考（reasoning=off，预算 {accepted.get('num_predict') or fallback_budget}）"
                    "重试仍失败"
                ),
            )

        # ---- off 路径（含 sticky 强制 off）：截断时允许一次预算升级；非截断保留旧恢复语义 ----
        candidate = first
        if candidate["truncated"]:
            # 首试可能未发送预算（budget=None，模型默认上限）→ 以步骤预算为基数选升级值。
            nxt = self._next_truncation_budget(budget, step_budget=int(num_predict))
            if nxt is not None:
                try:
                    retry = _attempt(
                        reasoning="off",
                        num_predict=nxt,
                        attempt_no=2,
                        fallback=False,
                    )
                except _StageCancelled:
                    raise
                except _StageError:
                    retry = None
                if retry is not None:
                    candidate = retry
                    if retry["parsed"] is not None and not retry["truncated"]:
                        if budget is None:
                            budget_note = (
                                "未设置 max_tokens（首试使用模型默认输出上限）时被截断"
                            )
                        else:
                            budget_note = f"输出在预算 {budget} 下被截断"
                        self._record_warning(
                            fid,
                            kind,
                            "LLM_OUTPUT_BUDGET_RETRY",
                            f"{budget_note}（finish_reason={first.get('finish_reason') or '?'}），"
                            f"已提高预算到 {nxt} 重试成功（关闭思考后的 12 框输出仍可能不足，建议提高 max_tokens）",
                            from_budget=int(budget) if budget is not None else None,
                            to_budget=int(nxt),
                            finish_reason=str(first.get("finish_reason") or ""),
                            elapsed_ms=int(retry.get("elapsed_ms") or 0),
                        )
                        return retry["parsed"]
        parsed = candidate["parsed"]
        truncated = bool(candidate["truncated"])
        if parsed is not None:
            if truncated:
                self._warn_truncated_accepted(
                    fid=fid, kind=kind, attempt=candidate, source="content_off_truncated"
                )
            return parsed
        if not truncated:
            recovered = self._recover_reasoning_last_resort(candidate, fid=fid, kind=kind)
            if recovered is not None:
                return recovered
        raise self._llm_json_failure(candidate)

    # -- 数据读取辅助 --------------------------------------------------------
    def _existing_sources(self, fid: str) -> int:
        row = self.db.query_one("SELECT COUNT(*) AS c FROM source WHERE fid = ?", (fid,))
        return int(row["c"] or 0) if row is not None else 0

    def _source_rows(self, fid: str, lang: str | None = None) -> list[Any]:
        if lang:
            return self.db.query_all(
                "SELECT s.slid, s.rank, s.vertices_json, s.content, s.position_type, s.text_direction, "
                "s.box_source, s.machine, t.tlid AS tlid, "
                "t.content AS t_content, t.proofread_content AS t_proofread "
                "FROM source s LEFT JOIN translation t ON t.slid = s.slid AND t.target_language = ? "
                "WHERE s.fid = ? ORDER BY s.rank",
                (lang, fid),
            )
        return self.db.query_all(
            "SELECT slid, rank, vertices_json, content, position_type, text_direction, box_source, machine "
            "FROM source WHERE fid = ? ORDER BY rank",
            (fid,),
        )

    @staticmethod
    def _has_translation(row: Any) -> bool:
        return row["tlid"] is not None and (
            bool(str(row["t_content"] or "").strip())
            or bool(str(row["t_proofread"] or "").strip())
        )

    # -- mark ---------------------------------------------------------------
    def _step_mark_local(self, step: RunStep, fid: str) -> None:
        overwrite = self.plan.overwrite == "overwrite"
        if not overwrite and self._existing_sources(fid) > 0:
            return  # fill：已有框的文件跳过 mark
        try:
            result = self.detector.detect_bytes(self._page_raw())
        except _StageError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _StageError(f"本地框选失败：{type(exc).__name__}: {exc}") from exc
        skipped = str(result.get("skipped") or "")
        if skipped:
            raise _StageError(f"本地框选跳过该页：{skipped}（页面过小，<300px）")
        boxes = _normalize_local_boxes(result)
        self._note_step_boxes(len(boxes))
        self._write_sources(fid, boxes, box_source="local", delete_existing=overwrite)
        self._bump(sources_added=len(boxes))

    def _step_mark_llm(self, step: RunStep, fid: str, *, want_ocr: bool) -> None:
        """[mark]+llm → 只出框（content 不写；无 ocr tag 时 text 丢弃）；[mark,ocr]+llm → 现 mark 路径（框+原文）。"""
        overwrite = self.plan.overwrite == "overwrite"
        if not overwrite and self._existing_sources(fid) > 0:
            return  # fill：已有框的文件跳过 mark 类步骤
        parsed = self._llm_json(
            model=step.model,
            kind="detect",
            fid=fid,
            system=self._compose_system(step, "mark"),
            user=MARK_USER,
            images=[self._page_data_url()],
            num_predict=VISION_MAX_TOKENS,
        )
        try:
            boxes = _normalize_mark_boxes(parsed)
        except ValueError as exc:
            raise _StageError(f"打标结果格式不正确：{exc}") from exc
        self._note_step_boxes(len(boxes))
        if not want_ocr:
            for box in boxes:
                box["content"] = ""  # 无 ocr tag：不写入 text
        self._write_sources(fid, boxes, box_source="llm", delete_existing=overwrite)
        # task-311：provenance —— 本轮 LLM 产出该页的框/原文 → 之后同轮多模态翻译可跳过对应检查
        if boxes:
            self.llm_box_fids.add(fid)
            if want_ocr and any(b.get("content") for b in boxes):
                self.llm_source_fids.add(fid)
        if want_ocr:
            self._bump(
                sources_added=len(boxes),
                contents_written=sum(1 for b in boxes if b.get("content")),
            )
        else:
            self._bump(sources_added=len(boxes))

    # -- ocr ----------------------------------------------------------------
    def _step_ocr(self, step: RunStep, fid: str) -> None:
        rows = self.db.query_all("SELECT * FROM source WHERE fid = ? ORDER BY rank", (fid,))
        if not rows:
            self._record_error(fid, "ocr", "无框，跳过提取（未开启打标且该页没有文本框）")
            return
        overwrite = self.plan.overwrite == "overwrite"
        targets = list(rows) if overwrite else [r for r in rows if not str(r["content"] or "").strip()]
        self._note_step_boxes(len(targets))
        if not targets:
            return  # fill：没有空原文 → 不调用 LLM
        box_payload = [
            {
                "vertices": _safe_vertices(r["vertices_json"]),
                "content": str(r["content"] or ""),
                "position_type": int(r["position_type"] or 1),
                "text_direction": r["text_direction"],
            }
            for r in targets
        ]
        parsed = self._llm_json(
            model=step.model,
            kind="recognize",
            fid=fid,
            system=self._compose_system(step, "extract"),
            user=_extract_prompt_user(box_payload),
            images=[self._page_data_url()],
            num_predict=VISION_MAX_TOKENS,
        )
        raw_texts = parsed.get("texts")
        if raw_texts is None:
            raw_texts = []
        if not isinstance(raw_texts, list):
            raise _StageError("提取结果格式不正确：texts 字段不是数组")
        updates: dict[str, str] = {}
        for item in raw_texts:
            if not isinstance(item, dict):
                continue
            try:
                index = int(item.get("i"))
            except (TypeError, ValueError):
                continue
            if index < 0 or index >= len(targets):
                continue
            text = item.get("text")
            if text is None:
                text = ""
            if not isinstance(text, str):
                text = str(text)
            text = text.strip()
            slid = str(targets[index]["slid"])
            if overwrite:
                updates[slid] = text
            elif text:
                updates[slid] = text
        changed = self._update_contents(fid, updates)
        # task-311：provenance —— 本轮 LLM 重新识别了原文（框来自上游/已有）
        if updates:
            self.llm_source_fids.add(fid)
        # `sources_updated` 保持契约字段；`contents_written` = ocr 实际写入/更新的原文条数（fill/overwrite 都计）
        self._bump(sources_updated=changed, contents_written=changed)

    # -- ocr（本地 PP-OCRv6 medium，task-217） ---------------------------------
    def _require_ocr(self) -> Any:
        """本地 OCR 引擎必须可用；否则该页以 `_StageError` 失败（提交时通常已校验）。"""
        engine = self.ocr
        if engine is None or not _ocr_available(engine):
            raise _StageError(f"本地 OCR 不可用：{_ocr_unavailable_reason(engine)}")
        return engine

    def _local_ocr(
        self,
        fid: str,
        data: bytes,
        items: list[tuple[str, list[float]]],
        *,
        stage: str,
    ) -> dict[str, str]:
        """整页批量本地 OCR（task-228）：一次 `recognize_blocks` 并行识别全部框，顺序对应。

        成功且非空 → `{slid: text}`；坐标缺失/单框失败/空文本 → `_record_error` 后继续其它框。
        结果按输入顺序回填（`valid[i]` ↔ `results[i]`），不依赖引擎返回的 `block_index`。
        """
        engine = self._require_ocr()
        updates: dict[str, str] = {}
        total = len(items)
        valid: list[tuple[int, str, list[float]]] = []
        for order, (slid, vertices) in enumerate(items, start=1):
            if self._cancelled():
                raise _StageCancelled()
            if not vertices:
                self._record_error(
                    fid, stage, f"本地 OCR 跳过第 {order}/{total} 框：框坐标缺失或非法（{slid}）"
                )
                continue
            valid.append((order, slid, vertices))
        if not valid:
            return updates
        if self._cancelled():
            raise _StageCancelled()
        # task-235：按项目原文语言选 rec 模型（ko* → Korean rec；其余 → medium rec）
        source_language = getattr(self.plan, "source_language", None)
        try:
            results = engine.recognize_blocks(
                data,
                [vertices for _order, _slid, vertices in valid],
                language=source_language or None,
            )
        except Exception as exc:  # noqa: BLE001 - 整页调用失败：逐框记 error，不中断其它页
            for order, _slid, _vertices in valid:
                self._record_error(
                    fid,
                    stage,
                    f"本地 OCR 识别失败（第 {order}/{total} 框）：{type(exc).__name__}: {exc}",
                )
            return updates
        if self._cancelled():
            raise _StageCancelled()
        for pos, (order, slid, _vertices) in enumerate(valid):
            result = results[pos] if pos < len(results) else None
            error = result.get("error") if isinstance(result, dict) else None
            if error:
                self._record_error(
                    fid, stage, f"本地 OCR 识别失败（第 {order}/{total} 框）：{error}"
                )
                continue
            text = ""
            if isinstance(result, dict):
                raw_text = result.get("text")
                text = "" if raw_text is None else str(raw_text).strip()
            if not text:
                self._record_error(fid, stage, f"本地 OCR 未识别到文字（第 {order}/{total} 框）")
                continue
            updates[slid] = text
        return updates

    def _step_ocr_local(self, step: RunStep, fid: str) -> None:
        """[ocr]+local：对已有框逐框本地 OCR → 写 content（不调用 LLM）。

        * fill：只补空 content；overwrite：全部框重识别（**空文本仍跳过、不覆盖旧原文**，记 error）；
        * 单框失败/空文本 → `_record_error` 后继续；无框 → 非致命 error（与 LLM ocr 一致）；
        * `sources_updated` / `contents_written` = 实际写入/更新的原文条数。
        """
        rows = self.db.query_all("SELECT * FROM source WHERE fid = ? ORDER BY rank", (fid,))
        if not rows:
            self._record_error(fid, "ocr", "无框，跳过提取（未开启打标且该页没有文本框）")
            return
        overwrite = self.plan.overwrite == "overwrite"
        targets = list(rows) if overwrite else [r for r in rows if not str(r["content"] or "").strip()]
        self._note_step_boxes(len(targets))
        if not targets:
            return  # fill：没有空原文 → 不调用 OCR
        data = self._page_raw()
        items = [(str(r["slid"]), _safe_vertices(r["vertices_json"])) for r in targets]
        updates = self._local_ocr(fid, data, items, stage="ocr")
        changed = self._update_contents(fid, updates)
        self._bump(sources_updated=changed, contents_written=changed)

    def _step_mark_ocr_local(self, step: RunStep, fid: str) -> None:
        """[mark,ocr]+local：本地框选 → 写框 → 对新建框逐框本地 OCR → 写 content。

        * fill 且已有框 → 整步跳过（同 `_step_mark_local`）；overwrite → 删旧框/译文后重建；
        * 框先写入（content 空），OCR 单框失败/空文本只记 error、框保留；`sources_added` 照计；
        * 无需 LLM 模型。
        """
        overwrite = self.plan.overwrite == "overwrite"
        if not overwrite and self._existing_sources(fid) > 0:
            return  # fill：已有框的文件跳过 mark+ocr
        self._require_ocr()  # 引擎在中途不可用 → 整页失败（不先写空框）
        try:
            result = self.detector.detect_bytes(self._page_raw())
        except _StageError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _StageError(f"本地框选失败：{type(exc).__name__}: {exc}") from exc
        skipped = str(result.get("skipped") or "")
        if skipped:
            raise _StageError(f"本地框选跳过该页：{skipped}（页面过小，<300px）")
        boxes = _normalize_local_boxes(result)
        slids = self._write_sources(fid, boxes, box_source="local", delete_existing=overwrite)
        self._note_step_boxes(len(boxes))
        self._bump(sources_added=len(boxes))
        if not boxes:
            return
        data = self._page_raw()
        items = [(slid, box["vertices"]) for slid, box in zip(slids, boxes)]
        updates = self._local_ocr(fid, data, items, stage=step.signature)
        changed = self._update_contents(fid, updates)
        self._bump(sources_updated=changed, contents_written=changed)

    def _update_contents(self, fid: str, updates: dict[str, str]) -> int:
        if not updates:
            return 0
        ts = now_ms()
        changed = 0
        with self.db.transaction() as conn:
            for slid, text in updates.items():
                row = conn.execute(
                    "SELECT content FROM source WHERE slid = ? AND fid = ?", (slid, fid)
                ).fetchone()
                if row is None:
                    continue
                if str(row["content"] or "") == text:
                    continue
                conn.execute(
                    "UPDATE source SET content = ?, updated_at = ?, dirty = 1 WHERE slid = ?",
                    (text, ts, slid),
                )
                changed += 1
            if changed:
                self._touch(conn, fid)
        return changed

    # -- translate（文字 / 多模态） -------------------------------------------
    def _translate_work(self, fid: str) -> list[Any]:
        lang = self.plan.target_language
        rows = self.db.query_all(
            "SELECT s.slid, s.rank, s.content, t.tlid AS tlid, t.content AS t_content, "
            "t.proofread_content AS t_proofread "
            "FROM source s LEFT JOIN translation t ON t.slid = s.slid AND t.target_language = ? "
            "WHERE s.fid = ? ORDER BY s.rank",
            (lang, fid),
        )
        overwrite = self.plan.overwrite == "overwrite"
        work: list[Any] = []
        for row in rows:
            source_text = str(row["content"] or "").strip()
            if not source_text:
                continue
            if not overwrite:
                existing = row["tlid"] is not None and (
                    bool(str(row["t_content"] or "").strip())
                    or bool(str(row["t_proofread"] or "").strip())
                )
                if existing:
                    continue
            work.append(row)
        return work

    def _step_translate_text(self, step: RunStep, fid: str) -> None:
        lang = self.plan.target_language
        if not lang:  # pragma: no cover - 提交时已校验
            raise _StageError("未选择目标语言")
        work = self._translate_work(fid)
        self._note_step_boxes(len(work))
        if not work:
            # task-48：不调用 LLM；仅对既有译文做术语使用校验（fill 不为摘录额外调用）
            self._glossary_finish_page(fid, verify_only=True)
            return
        items = [{"text": str(r["content"])} for r in work]
        parsed = self._llm_json(
            model=step.model,
            kind="translate",
            fid=fid,
            system=self._compose_system(step, "translate_text"),
            user=_translate_prompt_user(items, lang),
            images=None,
            num_predict=TEXT_MAX_TOKENS,
        )
        raw_items = parsed.get("translations")
        if raw_items is None:
            raw_items = []
        if not isinstance(raw_items, list):
            raise _StageError("翻译结果格式不正确：translations 字段不是数组")
        pairs: list[tuple[str, str]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            try:
                index = int(item.get("i"))
            except (TypeError, ValueError):
                continue
            if index < 0 or index >= len(work):
                continue
            text = item.get("text")
            if text is None:
                text = ""
            if not isinstance(text, str):
                text = str(text)
            clean = text.strip()
            if not clean:
                continue  # task-59：空译文不写库/不覆盖已有译文
            pairs.append((str(work[index]["slid"]), clean))
        if work and not pairs:
            raise _StageError(
                f"翻译结果为空或编号不匹配（需要 {len(work)} 条；共 {len(work)} 条原文待翻译）"
            )
        added, updated = self._upsert_translations(fid, pairs, lang=lang)
        self._bump(translations_added=added, translations_updated=updated)
        if work and len(pairs) < len(work):
            self._record_incomplete_translations(
                fid=fid,
                kind="translate",
                missing=[i for i in range(len(work)) if str(work[i]["slid"]) not in {s for s, _ in pairs}],
                total=len(work),
            )
        # task-48：文字翻译仅应用术语（apply；extract 已在 validate 降级），不解析 terms
        self._glossary_finish_page(fid)

    def _vision_translate_work(self, fid: str) -> list[Any]:
        lang = self.plan.target_language
        rows = self.db.query_all(
            "SELECT s.slid, s.rank, s.vertices_json, s.content, t.tlid AS tlid, t.content AS t_content, "
            "t.proofread_content AS t_proofread "
            "FROM source s LEFT JOIN translation t ON t.slid = s.slid AND t.target_language = ? "
            "WHERE s.fid = ? ORDER BY s.rank",
            (lang, fid),
        )
        overwrite = self.plan.overwrite == "overwrite"
        work: list[Any] = []
        for row in rows:
            if not overwrite:
                existing = row["tlid"] is not None and (
                    bool(str(row["t_content"] or "").strip())
                    or bool(str(row["t_proofread"] or "").strip())
                )
                if existing:
                    continue
            work.append(row)
        return work

    # -- task-270：多模态翻译「同时检查框选/识别问题」 ----------------------------
    _MAX_VISION_CORRECTIONS = 20
    _MAX_SPLIT_PARTS = 10

    @staticmethod
    def _vision_correction_bbox(raw: Any) -> list[float] | None:
        """校验 corrections 的 bbox：接受归一化 [x0,y0,x1,y1] 或 8 浮点 vertices → 8 浮点；非法 → None。"""
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:  # noqa: BLE001
                return None
        if not isinstance(raw, (list, tuple)):
            return None
        try:
            vals = [float(v) for v in raw]
        except (TypeError, ValueError):
            return None
        if len(vals) == 4:
            x0, y0, x1, y1 = vals
            if not all(-0.001 <= v <= 1.001 for v in vals):
                return None
            x0 = max(0.0, min(1.0, x0))
            y0 = max(0.0, min(1.0, y0))
            x1 = max(0.0, min(1.0, x1))
            y1 = max(0.0, min(1.0, y1))
            if x1 - x0 < 0.002 or y1 - y0 < 0.002:
                return None
            return [x0, y0, x1, y0, x1, y1, x0, y1]
        if len(vals) == 8:
            try:
                return canonical_rect_vertices(vals)
            except Exception:  # noqa: BLE001
                return None
        return None

    def _apply_vision_corrections(
        self,
        fid: str,
        rows: list[Any],
        raw_corrections: Any,
        *,
        lang: str,
        trans_map: dict[int, str],
        target_slids: set[str],
        raw_order: Any = None,
        reorder_on: bool = False,
        source_on: bool = True,
        boxes_on: bool = True,
    ) -> dict[str, int]:
        """task-311：应用多模态翻译返回的 `corrections` + `order`（单事务 / 保留属性 / 人工保护 / 幂等）。

        与 task-270/271 的兼容点：
        * 旧 op `edit_content` 仍是 `edit_source` 的别名（也可带可选 translation，旧语义）；旧响应只需
          `translations` (+`order`)；无结构操作 → 原地改（slid 保留），有 split/merge/delete/add → 整页重建；
        * order 仍相对「应用 corrections 之后的最终框列表」；非法/缺失 → 不改序并记 order_skipped/order_invalid；
        * 旧 check_stats 字段（applied/edit/split/merge/delete/add/invalid/order_*）语义保持。

        新行为（REPORT §2.7）：
        * 原地字段：`edit_source` → source.content；`set_position` → position_type(1/2)；
          `set_direction` → text_direction(horizontal/vertical/NULL)；保留 slid；
        * 结构重建保留未涉及框的 `position_type` / `text_direction`（不再写死 1、不再丢方向）；split/merge
          子项可自带 position/direction（缺省继承原框/首框）；add 缺省 IN + auto(NULL)；
        * 所有写库（字段 / 重建 / 译文 / rank）在**一个事务**里；异常整体回滚；
        * flags 门控：source_on=False 忽略 `edit_source`；boxes_on=False 忽略 set_position/set_direction/
          split/merge/delete/add（计 ignored）；
        * 人工保护（locked = `box_source=='manual'` 或 `machine==0`；overwrite=true 不保护）：
          - 字段类 op 针对 locked 框 → skipped_protected（不写）；
          - 页内存在 locked 框且 overwrite=false → 拒绝整页结构类 op（split/merge/delete/add），
            仍应用非锁定框的原地字段与译文；`skipped_protected` 计数；
        * 幂等：同一 run 内同一页只应用一次（`_check_applied_fids`）；重复调用不二次应用、计 ignored。
        """
        counts = {
            "applied": 0, "edit": 0, "source_edit": 0, "position": 0, "direction": 0,
            "layout_applied": 0, "layout_skipped": 0,
            "split": 0, "merge": 0, "delete": 0, "add": 0, "invalid": 0, "ignored": 0,
            "skipped_protected": 0, "rebuilt": 0,
            "order_applied": 0, "order_skipped": 0, "order_invalid": 0,
        }
        overwrite = self.plan.overwrite == "overwrite"
        if fid in self._check_applied_fids:
            # 同一 run 同一页已应用过（结构重建后旧下标已失效）→ 不二次应用
            counts["ignored"] += 1
            return counts
        if not isinstance(raw_corrections, list):
            raw_corrections = []

        # -- 构造输入框列表（保留 position_type / text_direction / locked / 已有译文与校对） --
        orig: list[dict[str, Any]] = []
        for idx, row in enumerate(rows):
            keys = row.keys() if hasattr(row, "keys") else []
            position_type = int(row["position_type"] or 1) if "position_type" in keys else 1
            text_direction = row["text_direction"] if "text_direction" in keys else None
            box_source = str(row["box_source"] or "") if "box_source" in keys else ""
            machine = int(row["machine"] or 0) if "machine" in keys else 0
            locked = (box_source == "manual") or (machine == 0)
            orig.append(
                {
                    "slid": str(row["slid"]),
                    "vertices": _safe_vertices(row["vertices_json"]),
                    "content": str(row["content"] or ""),
                    "translation": str(row["t_content"] or "") if row["tlid"] is not None else "",
                    "proofread": str(row["t_proofread"] or "") if row["tlid"] is not None else "",
                    "position_type": position_type,
                    "text_direction": text_direction,
                    "locked": bool(locked),
                    "orig": idx,
                }
            )
        page_has_locked = any(entry["locked"] for entry in orig)
        structural_blocked = page_has_locked and not overwrite

        def _part_position(
            part: dict[str, Any], parent: dict[str, Any] | None, default: int = 1
        ) -> int:
            raw_pos = part.get("position") if "position" in part else part.get("position_type")
            parsed = _parse_position(raw_pos)
            if parsed is not None:
                return parsed
            if parent is not None:
                return int(parent.get("position_type") or 1)
            return default

        def _part_direction(
            part: dict[str, Any], parent: dict[str, Any] | None
        ) -> str | None:
            raw_key = (
                "direction"
                if "direction" in part
                else ("text_direction" if "text_direction" in part else None)
            )
            if raw_key is not None:
                ok, value = _parse_direction(part.get(raw_key))
                if ok:
                    return value
            return parent.get("text_direction") if parent is not None else None

        def _new_entry(
            part: Any, parent: dict[str, Any] | None, *, default_position: int = 1
        ) -> dict[str, Any] | None:
            if not isinstance(part, dict):
                return None
            verts = self._vision_correction_bbox(part.get("bbox"))
            if not verts:
                return None
            text = part.get("text")
            trans = part.get("translation")
            return {
                "slid": None,
                "vertices": verts,
                "content": "" if text is None else str(text).strip(),
                "translation": "" if trans is None else str(trans).strip(),
                "proofread": "",
                "position_type": _part_position(part, parent, default=default_position),
                "text_direction": _part_direction(part, parent),
                "orig": None,
            }

        # -- 第一遍：结构类 op（split/merge/delete/add） --------------------------
        replacements: dict[int, list[dict[str, Any]]] = {}
        extra: list[dict[str, Any]] = []
        for item in raw_corrections[: self._MAX_VISION_CORRECTIONS]:
            if not isinstance(item, dict):
                counts["invalid"] += 1
                continue
            op = str(item.get("op") or item.get("type") or "").strip().lower()
            if op in ("edit_source", "edit_content", "edit", "edit_text", "fix_text", "set_position", "set_direction"):
                continue  # 字段类：第二遍统一处理（允许与结构 op 乱序）
            if op not in ("split", "merge", "delete", "add"):
                continue  # 未知 op 留给第二遍统一计 invalid
            if not boxes_on:
                counts["ignored"] += 1
                continue
            if structural_blocked:
                counts["skipped_protected"] += 1
                continue
            if op == "delete":
                idx = _as_int(item.get("i"))
                if idx is None or idx < 0 or idx >= len(orig) or idx in replacements:
                    counts["invalid"] += 1
                    continue
                replacements[idx] = []
                counts["delete"] += 1
                counts["applied"] += 1
            elif op == "split":
                idx = _as_int(item.get("i"))
                parts = item.get("boxes") or item.get("parts") or item.get("items")
                if (
                    idx is None
                    or idx < 0
                    or idx >= len(orig)
                    or idx in replacements
                    or not isinstance(parts, list)
                    or not parts
                ):
                    counts["invalid"] += 1
                    continue
                parent = orig[idx]
                new_parts = [
                    entry
                    for part in parts[: self._MAX_SPLIT_PARTS]
                    if (entry := _new_entry(part, parent)) is not None
                ]
                if not new_parts:
                    counts["invalid"] += 1
                    continue
                replacements[idx] = new_parts
                counts["split"] += 1
                counts["applied"] += 1
            elif op == "merge":
                raw_idxs = item.get("indices") or item.get("indexes") or item.get("i_list")
                if not isinstance(raw_idxs, list):
                    counts["invalid"] += 1
                    continue
                inds: list[int] = []
                bad = False
                for x in raw_idxs:
                    v = _as_int(x)
                    if v is None:
                        bad = True
                        break
                    if v not in inds:
                        inds.append(v)
                if bad or len(inds) < 2 or any(
                    i < 0 or i >= len(orig) or i in replacements for i in inds
                ):
                    counts["invalid"] += 1
                    continue
                verts = self._vision_correction_bbox(item.get("bbox"))
                if verts is None:
                    pts = [v for i in inds for v in (orig[i]["vertices"] or [])]
                    if len(pts) >= 8:
                        xs = pts[0::2]
                        ys = pts[1::2]
                        x0, x1 = max(0.0, min(xs)), min(1.0, max(xs))
                        y0, y1 = max(0.0, min(ys)), min(1.0, max(ys))
                        if x1 > x0 and y1 > y0:
                            verts = [x0, y0, x1, y0, x1, y1, x0, y1]
                if not verts:
                    counts["invalid"] += 1
                    continue
                text = item.get("text")
                trans = item.get("translation")
                first = min(inds)
                content = (
                    str(text).strip()
                    if isinstance(text, str) and text.strip()
                    else "".join(orig[i]["content"] for i in inds)
                )
                trans_text = (
                    str(trans).strip()
                    if isinstance(trans, str) and trans.strip()
                    else "".join(orig[i]["translation"] for i in inds)
                )
                merged = {
                    "slid": None,
                    "vertices": verts,
                    "content": content,
                    "translation": trans_text,
                    "proofread": "",
                    "position_type": _part_position(item, orig[first]),
                    "text_direction": _part_direction(item, orig[first]),
                    "orig": None,
                }
                for i in inds:
                    replacements[i] = [merged] if i == first else []
                counts["merge"] += 1
                counts["applied"] += 1
            elif op == "add":
                entry = _new_entry(item, None, default_position=1)
                if entry is None:
                    counts["invalid"] += 1
                    continue
                extra.append(entry)
                counts["add"] += 1
                counts["applied"] += 1

        # -- 第二遍：字段类 op（edit_source / set_position / set_direction） --------
        edited: dict[int, str] = {}
        edited_trans: dict[int, str] = {}
        positions: dict[int, int] = {}
        directions: dict[int, str | None] = {}
        for item in raw_corrections[: self._MAX_VISION_CORRECTIONS]:
            if not isinstance(item, dict):
                continue
            op = str(item.get("op") or item.get("type") or "").strip().lower()
            if op in ("edit_source", "edit_content", "edit", "edit_text", "fix_text"):
                if not source_on:
                    counts["ignored"] += 1
                    continue
                idx = _as_int(item.get("i"))
                text = item.get("text")
                if (
                    idx is None
                    or idx < 0
                    or idx >= len(orig)
                    or idx in replacements
                    or not isinstance(text, str)
                    or not text.strip()
                ):
                    counts["invalid"] += 1
                    continue
                if orig[idx]["locked"] and not overwrite:
                    counts["skipped_protected"] += 1
                    continue
                edited[idx] = text.strip()
                t = item.get("translation")
                if isinstance(t, str) and t.strip():
                    edited_trans[idx] = t.strip()
                counts["edit"] += 1
                counts["source_edit"] += 1
                counts["applied"] += 1
            elif op == "set_position":
                if not boxes_on:
                    counts["ignored"] += 1
                    continue
                idx = _as_int(item.get("i"))
                raw_pos = item.get("position") if "position" in item else item.get("position_type")
                pos = _parse_position(raw_pos) if ("position" in item or "position_type" in item) else None
                if idx is None or idx < 0 or idx >= len(orig) or idx in replacements or pos is None:
                    counts["invalid"] += 1
                    counts["layout_skipped"] += 1
                    continue
                if orig[idx]["locked"] and not overwrite:
                    counts["skipped_protected"] += 1
                    counts["layout_skipped"] += 1
                    continue
                positions[idx] = pos
                counts["position"] += 1
                counts["layout_applied"] += 1
                counts["applied"] += 1
            elif op == "set_direction":
                if not boxes_on:
                    counts["ignored"] += 1
                    continue
                idx = _as_int(item.get("i"))
                has_dir = "direction" in item or "text_direction" in item
                raw_dir = item.get("direction") if "direction" in item else item.get("text_direction")
                ok, value = _parse_direction(raw_dir) if has_dir else (False, None)
                if idx is None or idx < 0 or idx >= len(orig) or idx in replacements or not ok:
                    counts["invalid"] += 1
                    counts["layout_skipped"] += 1
                    continue
                if orig[idx]["locked"] and not overwrite:
                    counts["skipped_protected"] += 1
                    counts["layout_skipped"] += 1
                    continue
                directions[idx] = value
                counts["direction"] += 1
                counts["layout_applied"] += 1
                counts["applied"] += 1
            elif op in ("split", "merge", "delete", "add"):
                continue  # 第一遍已处理（含 ignored/protected/invalid 计数）
            else:
                counts["invalid"] += 1

        def _apply_edits(entry: dict[str, Any], idx: int | None) -> None:
            if idx is None:
                return
            if idx in edited:
                entry["content"] = edited[idx]
            if idx in positions:
                entry["position_type"] = positions[idx]
            if idx in directions:
                entry["text_direction"] = directions[idx]
            if idx in edited_trans:
                entry["translation"] = edited_trans[idx]

        has_structure = bool(replacements or extra)

        if not has_structure:
            # ------------------- 原地字段更新 + 译文 + rank（单事务） -------------------
            field_updates: dict[str, dict[str, Any]] = {}
            for idx, text in edited.items():
                if text != orig[idx]["content"]:
                    field_updates.setdefault(orig[idx]["slid"], {})["content"] = text
            for idx, pos in positions.items():
                if pos != orig[idx]["position_type"]:
                    field_updates.setdefault(orig[idx]["slid"], {})["position_type"] = pos
            for idx, direction in directions.items():
                if direction != orig[idx]["text_direction"]:
                    field_updates.setdefault(orig[idx]["slid"], {})["text_direction"] = direction
            pairs: list[tuple[str, str, str]] = []
            for idx in range(len(orig)):
                entry = orig[idx]
                slid = str(entry["slid"])
                if idx in edited_trans and (slid in target_slids or overwrite):
                    pairs.append((slid, edited_trans[idx], entry["proofread"] or ""))
                elif idx in trans_map and slid in target_slids:
                    pairs.append((slid, trans_map[idx], entry["proofread"] or ""))
            perm: list[int] | None = None
            if reorder_on:
                perm = _vision_order_permutation(raw_order, len(orig))
                if perm is None:
                    counts["order_skipped"] += 1
                    counts["order_invalid"] += 1
            added = updated = 0
            with self.db.transaction() as conn:
                if field_updates:
                    changed = self._update_source_fields_conn(conn, fid, field_updates)
                    if changed:
                        self._bump(contents_written=changed)
                if pairs:
                    added, updated = self._upsert_translations_conn(conn, fid, pairs, lang=lang)
                if perm is not None:
                    self._rewrite_source_ranks_conn(conn, fid, [orig[i]["slid"] for i in perm])
                    counts["order_applied"] = len(orig)
            if pairs:
                self._bump(translations_added=added, translations_updated=updated)
            if edited or positions or directions or reorder_on:
                self._check_applied_fids.add(fid)
            return counts

        # ------------------- 结构重建（整页单事务） --------------------------------
        final: list[dict[str, Any]] = []
        for i in range(len(orig)):
            entry = orig[i]
            if i in replacements:
                final.extend(replacements[i])
                continue
            rebuilt = dict(entry)
            rebuilt["orig"] = i
            _apply_edits(rebuilt, i)
            # 译文：未替换框保留旧译文/校对；work 返回的新译文覆盖 content；
            # 旧 edit 附带的 translation 仅 work/overwrite 才写（fill 不覆盖已有译文）
            if i in edited_trans and (entry["slid"] in target_slids or overwrite):
                rebuilt["translation"] = edited_trans[i]
            elif i in trans_map and entry["slid"] in target_slids:
                rebuilt["translation"] = trans_map[i]
            final.append(rebuilt)
        final.extend(extra)
        if reorder_on:
            perm = _vision_order_permutation(raw_order, len(final))
            if perm is None:
                counts["order_skipped"] += 1
                counts["order_invalid"] += 1
            else:
                final = [final[i] for i in perm]
                counts["order_applied"] = len(final)
        boxes = [
            {
                "vertices": e["vertices"],
                "content": e["content"],
                "position_type": int(e.get("position_type") or 1),
                "text_direction": e.get("text_direction"),
                "confidence": 0.0,
            }
            for e in final
        ]
        added = updated = 0
        with self.db.transaction() as conn:
            try:
                self._enqueue_online_source_deletes(conn, fid, now_ms())
            except Exception:  # noqa: BLE001 - 入队失败不阻断本地重建
                pass
            conn.execute(
                "DELETE FROM translation WHERE slid IN (SELECT slid FROM source WHERE fid = ?)",
                (fid,),
            )
            conn.execute("DELETE FROM source WHERE fid = ?", (fid,))
            new_slids = self._write_sources_conn(
                conn, fid, boxes, box_source="llm", delete_existing=False
            )
            pairs: list[tuple[str, str, str]] = []
            for slid, entry in zip(new_slids, final):
                content = str(entry.get("translation") or "")
                proofread = ""
                old_idx = entry.get("orig")
                if old_idx is not None:
                    proofread = str(orig[int(old_idx)].get("proofread") or "")
                if content or proofread:
                    pairs.append((slid, content, proofread))
            if pairs:
                added, updated = self._upsert_translations_conn(conn, fid, pairs, lang=lang)
        counts["rebuilt"] = 1
        self._check_applied_fids.add(fid)
        self._bump(
            sources_updated=len(final),
            translations_added=added,
            translations_updated=updated,
        )
        return counts

    def _rewrite_source_ranks(self, fid: str, slids_in_order: list[str]) -> None:
        """task-271：按给定 slid 顺序重写整页 source.rank = 0..n-1（保留 slid / 译文；原地改序）。"""
        with self.db.transaction() as conn:
            self._rewrite_source_ranks_conn(conn, fid, slids_in_order)

    def _rewrite_source_ranks_conn(self, conn: Any, fid: str, slids_in_order: list[str]) -> None:
        if not slids_in_order:
            return
        # 先整体偏移再赋值，避开 (fid, rank) 上可能存在的唯一约束/中间态冲突
        conn.execute("UPDATE source SET rank = rank + 1000000 WHERE fid = ?", (fid,))
        for pos, slid in enumerate(slids_in_order):
            conn.execute(
                "UPDATE source SET rank = ? WHERE fid = ? AND slid = ?", (pos, fid, slid)
            )

    # -- task-59：译文覆盖校验 / 空译文保护 / 缺失补齐 -----------------------------
    @staticmethod
    def _vision_nonempty_translations(
        parsed: dict[str, Any],
        limit: int,
        *,
        sources: list[str] | None = None,
        audit: dict[str, Any] | None = None,
    ) -> tuple[dict[int, str], int]:
        """`translations` → 非空 `{i: text}` + 丢弃计数（空串/非字符串/越界/重复冲突）。

        task-59：空译文绝不进入 trans_map/pairs（防止 overwrite 用空串覆盖已有译文）。
        task-65：
        * 重复 i 不再静默 last-wins：文本一致 → 去重保留；文本不一致 → **丢弃该编号**
          （不进 trans_map，由调用方按缺失编号走一次补齐/重试并记 warning），避免任意
          的后写覆盖先写；
        * 可选 `sources`：若某条译文带 `source`/`src` 回显且能唯一匹配已知源文，而当前 i
          的源文不匹配/越界 → 把译文校正到源文匹配的编号（不要求模型一定要回显，
          仅当响应自愿带该字段时生效；找不到唯一匹配则保留原编号，不改写数据）；
        * 可选 `audit`：回填 conflicts/remapped/source_checked/source_unverified 供告警。
        """
        raw_items = parsed.get("translations")
        if raw_items is None:
            raw_items = []
        if not isinstance(raw_items, list):
            raise _StageError("图片翻译结果格式不正确：translations 字段不是数组")
        if audit is not None:
            audit.setdefault("conflicts", [])
            audit.setdefault("remapped", [])
            audit.setdefault("source_checked", 0)
            audit.setdefault("source_unverified", [])
            audit.setdefault("duplicate_identical", 0)
        source_keys: list[str] = []
        if sources:
            source_keys = [_vision_echo_key(item) for item in sources[:limit]]
        out: dict[int, str] = {}
        conflicts: set[int] = set()
        dropped = 0
        for item in raw_items:
            if not isinstance(item, dict):
                dropped += 1
                continue
            idx = _as_int(item.get("i"))
            if idx is None:
                dropped += 1
                continue
            echo_raw = ""
            for echo_key in _VISION_SOURCE_ECHO_KEYS:
                value = item.get(echo_key)
                if isinstance(value, str) and value.strip():
                    echo_raw = value
                    break
            echo_key = _vision_echo_key(echo_raw)
            if echo_key and source_keys:
                matches = [j for j, key in enumerate(source_keys) if key and key == echo_key]
                current_source = source_keys[idx] if 0 <= idx < len(source_keys) else ""
                if matches and current_source == echo_key:
                    if audit is not None:
                        audit["source_checked"] += 1
                elif matches and len(matches) == 1 and (
                    idx < 0 or idx >= limit or bool(current_source)
                ):
                    # 回显源文唯一匹配另一编号，且当前 i 的已知源文与回显不符（或 i 越界）
                    target = matches[0]
                    if audit is not None:
                        audit["remapped"].append(
                            {"from": idx, "to": target, "source": echo_raw[:80]}
                        )
                    idx = target
                elif audit is not None:
                    # 无法用回显核对（无匹配/多义/当前源文为空）→ 保留原编号，不猜测
                    audit["source_unverified"].append(idx if 0 <= idx < limit else -1)
            if idx < 0 or idx >= limit:
                dropped += 1
                continue
            text = item.get("text")
            clean = text.strip() if isinstance(text, str) else ("" if text is None else str(text).strip())
            if not clean:
                dropped += 1
                continue
            if idx in conflicts:
                dropped += 1
                continue
            previous = out.get(idx)
            if previous is None:
                out[idx] = clean
            elif previous == clean:
                if audit is not None:
                    audit["duplicate_identical"] += 1
                dropped += 1
            else:
                # 同一 i 出现不同译文：不选任意一个（不是 last-wins，也不是 first-wins），
                # 丢弃该编号；调用方会把它当缺失编号补齐并留下告警。
                conflicts.add(idx)
                out.pop(idx, None)
                dropped += 1
        if audit is not None and conflicts:
            audit["conflicts"] = sorted(conflicts)
        return out, dropped

    @staticmethod
    def _vision_correction_covered_indices(raw_corr: Any) -> set[int]:
        """corrections 中已「处置」的原框下标：split/merge/delete 结构操作，或带非空译文的 edit。"""
        covered: set[int] = set()
        if not isinstance(raw_corr, list):
            return covered
        for item in raw_corr:
            if not isinstance(item, dict):
                continue
            op = str(item.get("op") or "").strip().lower()
            if op == "merge":
                for value in item.get("indices") or []:
                    idx = _as_int(value)
                    if idx is not None:
                        covered.add(idx)
            elif op in {"split", "delete"}:
                idx = _as_int(item.get("i"))
                if idx is not None:
                    covered.add(idx)
            elif op in {"edit_source", "edit_content", "edit_text"}:
                idx = _as_int(item.get("i"))
                trans = item.get("translation")
                if idx is not None and isinstance(trans, str) and trans.strip():
                    covered.add(idx)
        return covered

    @staticmethod
    def _vision_empty_correction_translations(raw_corr: Any) -> list[str]:
        """split/merge/add 里「有原文但译文为空」的项（不计入可修补编号，仅告警）。"""
        labels: list[str] = []
        if not isinstance(raw_corr, list):
            return labels
        for item in raw_corr:
            if not isinstance(item, dict):
                continue
            op = str(item.get("op") or "").strip().lower()
            idx = _as_int(item.get("i"))
            if op == "split":
                for j, child in enumerate(item.get("boxes") or []):
                    if not isinstance(child, dict):
                        continue
                    if str(child.get("text") or "").strip() and not str(
                        child.get("translation") or ""
                    ).strip():
                        labels.append(f"split[{idx}][{j}]")
            elif op in {"merge", "add"}:
                if str(item.get("text") or "").strip() and not str(
                    item.get("translation") or ""
                ).strip():
                    label_idx = idx
                    if op == "merge" and label_idx is None:
                        label_idx = _as_int((item.get("indices") or [None])[0])
                    labels.append(f"{op}[{label_idx if label_idx is not None else 'new'}]")
        return labels

    def _vision_missing_indices(
        self,
        *,
        rows: list[Any],
        target_slids: set[str],
        trans_map: dict[int, str],
        raw_corr: Any = None,
        corrections_enabled: bool = False,
    ) -> list[int]:
        """work（`target_slids`）中既无非空译文、又未被结构 corrections 处置、且原文非空的原始下标。

        空原文框（识别为无文字/已被 edit 清空）本就不应有译文 → 不计缺失（避免无意义的补齐调用）。
        """
        covered = (
            self._vision_correction_covered_indices(raw_corr) if corrections_enabled else set()
        )
        edited_text: dict[int, str] = {}
        if corrections_enabled and isinstance(raw_corr, list):
            for item in raw_corr:
                if not isinstance(item, dict):
                    continue
                if str(item.get("op") or "").strip().lower() not in {
                    "edit_source",
                    "edit_content",
                    "edit_text",
                }:
                    continue
                idx = _as_int(item.get("i"))
                text = item.get("text")
                if idx is not None and isinstance(text, str):
                    edited_text[idx] = text
        missing: list[int] = []
        for idx, row in enumerate(rows):
            if str(row["slid"]) not in target_slids:
                continue
            if idx in trans_map or idx in covered:
                continue
            keys = row.keys() if hasattr(row, "keys") else []
            source = (
                edited_text[idx]
                if idx in edited_text
                else (str(row["content"] or "") if "content" in keys else "")
            )
            if not source.strip():
                continue  # 无文字框：不要求译文
            missing.append(idx)
        return missing

    def _vision_repair_missing_translations(
        self,
        *,
        step: RunStep,
        kind: str,
        fid: str,
        system: str,
        user: str,
        images: list[str] | None,
        vision_ctx: dict[str, Any] | None,
        missing_indices: list[int],
        num_predict: int,
    ) -> dict[int, str]:
        """对缺失编号做一次补齐调用（仅取 translations；优先 off 以控时延）。

        system 仍是 `_compose_system` 的配置结果（不绕过配置）；images/上下文保持不变；
        失败只记 warning 并返回 {}（由调用方保留已得部分 + 记不完全告警）。
        """
        if step.model is None or not missing_indices:
            return {}
        model = dict(step.model)
        if self._reasoning_is_on(model.get("reasoning")) and self._supports_reasoning_off(model):
            model["reasoning"] = "off"
        repair_hint = (
            "\n【补齐缺失译文】上一次响应缺少、为空或编号冲突以下编号的译文："
            + ", ".join(str(i) for i in missing_indices)
            + "。请仅针对这些编号补齐目标语言译文，输出 JSON 的 translations 数组"
            "（必须沿用上面的原框编号 i，每个缺失编号恰好一条；不要按阅读顺序重编号、整体移位或互换；"
            "不要输出其它编号；本轮不需要 corrections/order，也不得输出上下文页内容；"
            "请按上面框列表里该编号的 text 锚点或图片核对后再翻译）。"
        )
        try:
            parsed = self._llm_json(
                model=model,
                kind=kind,
                fid=fid,
                system=system,
                user=user + repair_hint,
                images=images,
                num_predict=num_predict,
                vision_meta=vision_ctx,
            )
        except _StageCancelled:
            raise
        except _StageError as exc:
            self._record_warning(
                fid,
                kind,
                "LLM_TRANSLATION_REPAIR_FAILED",
                f"补齐缺失译文的重试失败：{str(exc)[:300]}；保留已得到的部分译文，缺失编号 {missing_indices[:30]}",
                missing=missing_indices[:50],
            )
            return {}
        # task-65：补齐响应同样不允许重复 i 冲突 last-wins；只保留在缺失集合范围内的唯一编号。
        limit = (max(missing_indices) + 1) if missing_indices else 0
        try:
            out, _dropped = self._vision_nonempty_translations(parsed, limit)
        except _StageError:
            out = {}
        return out

    def _record_incomplete_translations(
        self,
        *,
        fid: str,
        kind: str,
        missing: list[int],
        total: int,
        empty_corr: list[str] | None = None,
    ) -> None:
        if not missing and not empty_corr:
            return
        parts: list[str] = []
        if missing:
            parts.append(f"缺失/为空 {len(missing)} 条（编号 {missing[:20]}）")
        if empty_corr:
            parts.append(f"corrections 子项空译文 {len(empty_corr)} 个（{empty_corr[:10]}）")
        self._record_warning(
            fid,
            kind,
            "LLM_TRANSLATION_INCOMPLETE",
            f"模型返回的译文不完整：{'；'.join(parts)}（本页共 {total} 条待译）。"
            "缺失项未写库、未覆盖已有译文；fill 重跑会补齐。",
            missing=list(missing[:50]),
            missing_count=len(missing),
            total=int(total),
            empty_correction_items=list((empty_corr or [])[:20]),
        )

    def _record_vision_index_audit(
        self, fid: str, kind: str, audit: dict[str, Any] | None
    ) -> None:
        """task-65：把译文序号异常（重复冲突 / source 回显校正 / 无法核对）记成 run warning。

        不改正常路径的输出；无异常时零 warning。重复冲突的编号已从 trans_map 丢弃，
        随后走既有的缺失补齐；若补齐仍失败，`LLM_TRANSLATION_INCOMPLETE` 会再记一次。
        """
        if not audit:
            return
        conflicts = [int(item) for item in (audit.get("conflicts") or [])]
        if conflicts:
            self._record_warning(
                fid,
                kind,
                "LLM_TRANSLATION_DUPLICATE_INDEX",
                f"模型返回的同一编号 i 出现多次且译文不一致：i={conflicts[:20]}；"
                "已丢弃这些编号（不再静默 last-wins），将按缺失编号尝试补齐；"
                "如补齐失败，这些编号不会写入/覆盖已有译文。",
                indices=conflicts[:50],
            )
        remapped = [item for item in (audit.get("remapped") or []) if isinstance(item, dict)]
        if remapped:
            mapping = ", ".join(f"{item.get('from')}→{item.get('to')}" for item in remapped[:20])
            self._record_warning(
                fid,
                kind,
                "LLM_TRANSLATION_SOURCE_REMAPPED",
                f"响应带 source 回显且与当前 i 的已知源文不符，已按源文唯一匹配校正 {len(remapped)} 条：{mapping}。",
                remapped=remapped[:20],
            )
        unverified = list(audit.get("source_unverified") or [])
        if unverified:
            self._record_warning(
                fid,
                kind,
                "LLM_TRANSLATION_SOURCE_ECHO_UNVERIFIED",
                f"有 {len(unverified)} 条译文带 source 回显但无法与已知源文唯一匹配"
                f"（保留原编号，未改写数据；建议人工复核）：i={unverified[:20]}。",
                indices=unverified[:50],
            )

    def _step_translate_vision(self, step: RunStep, fid: str) -> None:
        """图片翻译（多模态）：按图片上下文翻译；按勾选执行原文/框选/重排检查并回填（task-311）。

        * 三项检查 `plan.checks{source,boxes,order}`（options/预设/旧字段解析后的最终值）；
        * 全量 LLM 自动跳过（provenance）：`source` 跳过 = 本轮 LLM 产出过该页原文（`llm_source_fids`）；
          `boxes` 跳过 = 本轮 LLM 产出过该页框（`llm_box_fids`）；`order` 从不自动跳过；
          `auto_skip_redundant=false` 或 `force_checks=true` 或步骤 checks 显式 `"on"` → 不跳过；
        * `fill` 且全部已有译文：只要开了任一检查/重排 **仍调用模型**（只检查/重排，不覆盖已有译文；旧实现 0 次调用）；
          全关且无 work → 0 次调用（旧行为）；
        * `text_llm` 时 plan.checks 已全 false（服务端不调用检查/重排）；
        * 结构化模式一次调用同返 translations + corrections + order（`_apply_vision_corrections` 单事务回填）；
        全关 → 只要求 translations、不解析 corrections/order；task-65 起每框附 text 锚点（仍不发 structured 的
        position/translation/locked 行）；
        * 目标语言/覆盖规则/计数/usage kind=translate 与文字翻译一致。
        """
        lang = self.plan.target_language
        if not lang:  # pragma: no cover - 提交时已校验
            raise _StageError("未选择目标语言")
        rows = self.db.query_all("SELECT slid FROM source WHERE fid = ? ORDER BY rank", (fid,))
        if not rows:
            self._record_error(
                fid,
                "translate",
                "无框，跳过图片翻译（图片翻译需要已有标注框；可先勾选打标，或先给页面打标）",
            )
            return
        work = self._vision_translate_work(fid)
        requested = dict(
            getattr(self.plan, "checks", None)
            or {"source": False, "boxes": False, "order": False}
        )
        forced = checks_forced_on(step.checks)
        auto_skip_on = bool(getattr(self.plan, "auto_skip_redundant", True)) and not bool(
            getattr(self.plan, "force_checks", False)
        )
        auto_skip_allowed = {
            key: auto_skip_on and not forced.get(key, False) for key in CHECK_KEYS
        }
        skip_source = bool(
            requested.get("source")
            and auto_skip_allowed["source"]
            and fid in self.llm_source_fids
        )
        skip_boxes = bool(
            requested.get("boxes")
            and auto_skip_allowed["boxes"]
            and fid in self.llm_box_fids
        )
        src_on = bool(requested.get("source")) and not skip_source
        box_on = bool(requested.get("boxes")) and not skip_boxes
        ord_on = bool(requested.get("order"))
        if skip_source or skip_boxes:
            with self.state.lock:
                cs = self.state.check_stats
                cs["skipped_redundant"] = int(cs.get("skipped_redundant", 0)) + 1
                if skip_source:
                    cs["auto_skipped_source"] = int(cs.get("auto_skipped_source", 0)) + 1
                if skip_boxes:
                    cs["auto_skipped_boxes"] = int(cs.get("auto_skipped_boxes", 0)) + 1
        checks_page = {"source": src_on, "boxes": box_on, "order": ord_on}
        structured = bool(src_on or box_on or ord_on)
        if not work and not structured:
            # task-48：0 次调用；仅校验既有译文（不为摘录额外调用）
            self._glossary_finish_page(fid, verify_only=True)
            return  # fill 且全部已有译文、且未开任何检查/重排 → 0 次调用（旧行为）
        if structured:
            all_rows = self._source_rows(fid, lang)
            self._note_step_boxes(len(all_rows))
            box_payload: list[dict[str, Any]] = []
            for r in all_rows:
                keys = r.keys()
                box_payload.append(
                    {
                        "vertices": _safe_vertices(r["vertices_json"]),
                        "content": str(r["content"] or ""),
                        "translation": str(r["t_content"] or "") if r["tlid"] is not None else "",
                        "position_type": int(r["position_type"] or 1)
                        if "position_type" in keys
                        else 1,
                        "text_direction": r["text_direction"] if "text_direction" in keys else None,
                        "locked": bool(
                            ("box_source" in keys and str(r["box_source"] or "") == "manual")
                            or ("machine" in keys and int(r["machine"] or 0) == 0)
                        ),
                    }
                )
            system = self._compose_system(step, "translate_vision", checks=checks_page)
            vision_ctx = self._vision_page_context(fid, checks=checks_page)
            user_text = _vision_structured_prompt_user(
                box_payload,
                lang,
                checks=checks_page,
                page_ctx=self._page_context(),
                vision_context=vision_ctx["prompt"],
                vision_tail=vision_ctx["tail"],
            )
            parsed = self._llm_json(
                model=step.model,
                kind="translate",
                fid=fid,
                system=system,
                user=user_text,
                images=vision_ctx["images"],
                num_predict=VISION_MAX_TOKENS,
                vision_meta=vision_ctx,
            )
            # task-59：空/非法译文不进入 trans_map（防止 overwrite 覆盖已有译文）。
            # task-65：重复冲突不再 last-wins；可选 source 回显按已知源文校正编号并审计。
            audit: dict[str, Any] = {}
            trans_map, dropped = self._vision_nonempty_translations(
                parsed,
                len(all_rows),
                sources=[str(r["content"] or "") for r in all_rows],
                audit=audit,
            )
            self._record_vision_index_audit(fid, "translate", audit)
            target_slids = {str(r["slid"]) for r in work}
            # 只读 flags 过滤：用户/预设要求过检查（含被自动跳过）时仍把模型返回的 corrections 交给
            # `_apply_vision_corrections`（按 flags 忽略并计 ignored）；纯重排（未要求检查）则不解析 corrections。
            corrections_enabled = bool(
                src_on or box_on or requested.get("source") or requested.get("boxes")
            )
            raw_corr = parsed.get("corrections") if corrections_enabled else None
            # task-59：覆盖校验 —— 缺失/为空且未被结构 corrections 处置的 work 框 → 一次 off 补齐。
            missing = self._vision_missing_indices(
                rows=all_rows,
                target_slids=target_slids,
                trans_map=trans_map,
                raw_corr=raw_corr,
                corrections_enabled=corrections_enabled,
            )
            repair_filled = 0
            if missing and work:
                repaired = self._vision_repair_missing_translations(
                    step=step,
                    kind="translate",
                    fid=fid,
                    system=system,
                    user=user_text,
                    images=vision_ctx["images"],
                    vision_ctx=vision_ctx,
                    missing_indices=missing,
                    num_predict=VISION_MAX_TOKENS,
                )
                for idx, text in repaired.items():
                    if idx in missing and 0 <= idx < len(all_rows) and text.strip():
                        trans_map[idx] = text.strip()
                        repair_filled += 1
                if repair_filled:
                    missing = self._vision_missing_indices(
                        rows=all_rows,
                        target_slids=target_slids,
                        trans_map=trans_map,
                        raw_corr=raw_corr,
                        corrections_enabled=corrections_enabled,
                    )
            accepted = [
                i
                for i in trans_map
                if 0 <= i < len(all_rows) and str(all_rows[i]["slid"]) in target_slids
            ]
            if work and not accepted:
                raise _StageError(
                    f"图片翻译结果为空或编号不匹配（需要 {len(work)} 条；共 {len(work)} 个框待翻译）"
                )
            raw_order = parsed.get("order") if ord_on else None
            already_applied = fid in self._check_applied_fids
            apply_corr = raw_corr if isinstance(raw_corr, list) else []
            do_apply = (bool(apply_corr) or ord_on) and not already_applied
            if do_apply:
                counts = self._apply_vision_corrections(
                    fid,
                    all_rows,
                    apply_corr,
                    lang=lang,
                    trans_map=trans_map,
                    target_slids=target_slids,
                    raw_order=raw_order,
                    reorder_on=ord_on,
                    source_on=src_on,
                    boxes_on=box_on,
                )
            else:
                # 纯译文（无 corrections / 无重排 / 已应用过）→ 只落译文（旧行为）
                counts = _empty_check_counts()
                pairs = [(str(all_rows[i]["slid"]), trans_map[i]) for i in accepted]
                added, updated = self._upsert_translations(fid, pairs, lang=lang)
                self._bump(translations_added=added, translations_updated=updated)
                if already_applied and (apply_corr or ord_on):
                    counts["ignored"] += 1
            with self.state.lock:
                cs = self.state.check_stats
                if src_on or box_on:
                    cs["enabled"] = 1
                for key in _CHECK_COUNT_KEYS:
                    cs[key] = int(cs.get(key, 0)) + int(counts.get(key, 0))
            if missing or dropped:
                self._record_incomplete_translations(
                    fid=fid,
                    kind="translate",
                    missing=missing,
                    total=len(work),
                    empty_corr=self._vision_empty_correction_translations(
                        raw_corr if isinstance(raw_corr, list) else []
                    ),
                )
            # task-48：结构化模式（含 corrections 后的最终译文）→ 术语使用校验 + terms[] 入库
            self._glossary_finish_page(fid, raw_terms=parsed.get("terms"))
            return

        # ---- 全关：只要求 translations（不解析 corrections/order）；task-65 给每框附 text 锚点 ----
        self._note_step_boxes(len(work))
        box_payload = [
            {
                "vertices": _safe_vertices(r["vertices_json"]),
                "content": str(r["content"] or ""),
            }
            for r in work
        ]
        vision_ctx = self._vision_page_context(fid, checks=checks_page)
        user_text = _translate_vision_prompt_user(
            box_payload,
            lang,
            vision_context=vision_ctx["prompt"],
            vision_tail=vision_ctx["tail"],
        )
        parsed = self._llm_json(
            model=step.model,
            kind="translate",
            fid=fid,
            system=self._compose_system(step, "translate_vision"),
            user=user_text,
            images=vision_ctx["images"],
            num_predict=VISION_MAX_TOKENS,
            vision_meta=vision_ctx,
        )
        # task-59：空/缺失译文不写库；缺失项一次 off 补齐；仍缺 → warning（fill 重跑可补）。
        # task-65：重复冲突不再 last-wins；可选 source 回显按已知源文校正编号并审计。
        audit = {}
        trans_map, dropped = self._vision_nonempty_translations(
            parsed,
            len(work),
            sources=[str(r["content"] or "") for r in work],
            audit=audit,
        )
        self._record_vision_index_audit(fid, "translate", audit)
        target_slids = {str(r["slid"]) for r in work}
        missing = self._vision_missing_indices(
            rows=work,
            target_slids=target_slids,
            trans_map=trans_map,
            corrections_enabled=False,
        )
        if missing and work:
            repaired = self._vision_repair_missing_translations(
                step=step,
                kind="translate",
                fid=fid,
                system=self._compose_system(step, "translate_vision"),
                user=user_text,
                images=vision_ctx["images"],
                vision_ctx=vision_ctx,
                missing_indices=missing,
                num_predict=VISION_MAX_TOKENS,
            )
            for idx, text in repaired.items():
                if idx in missing and 0 <= idx < len(work) and text.strip():
                    trans_map[idx] = text.strip()
            missing = self._vision_missing_indices(
                rows=work,
                target_slids=target_slids,
                trans_map=trans_map,
                corrections_enabled=False,
            )
        pairs = [
            (str(work[index]["slid"]), trans_map[index])
            for index in sorted(trans_map)
            if 0 <= index < len(work)
        ]
        if work and not pairs:
            raise _StageError(
                f"图片翻译结果为空或编号不匹配（需要 {len(work)} 条；共 {len(work)} 个框待翻译）"
            )
        added, updated = self._upsert_translations(fid, pairs, lang=lang)
        # 图片翻译不写 source.content；只落 translation
        self._bump(translations_added=added, translations_updated=updated)
        if missing or dropped:
            self._record_incomplete_translations(
                fid=fid, kind="translate", missing=missing, total=len(work)
            )
        # task-48：legacy（无检查）路径 → 术语使用校验 + terms[] 入库
        self._glossary_finish_page(fid, raw_terms=parsed.get("terms"))


    # -- 组合步骤：一次 LLM 调用出多产物 ---------------------------------------
    def _step_mark_translate(self, step: RunStep, fid: str) -> None:
        """[mark,translate]：1 次视觉调用 → 出框（content 不写）+ 同响应译文。fill：已有框跳过。"""
        lang = self.plan.target_language
        if not lang:  # pragma: no cover - 提交时已校验
            raise _StageError("未选择目标语言")
        overwrite = self.plan.overwrite == "overwrite"
        if not overwrite and self._existing_sources(fid) > 0:
            self._glossary_finish_page(fid, verify_only=True)
            return
        vision_ctx = self._vision_page_context(fid)
        parsed = self._llm_json(
            model=step.model,
            kind="detect",
            fid=fid,
            system=self._compose_system(step, "mark_translate"),
            user=_mark_translate_prompt_user(
                lang,
                vision_context=vision_ctx["prompt"],
                vision_tail=vision_ctx["tail"],
            ),
            images=vision_ctx["images"],
            num_predict=VISION_MAX_TOKENS,
            vision_meta=vision_ctx,
        )
        try:
            boxes = _normalize_combined_boxes(parsed)
        except ValueError as exc:
            raise _StageError(f"打标+翻译结果格式不正确：{exc}") from exc
        self._note_step_boxes(len(boxes))
        if boxes and not any(box.get("translation") for box in boxes):
            raise _StageError(
                "打标+翻译结果缺少译文（translation）；请确认模型按 JSON 约定输出（建议使用支持视觉指令的模型）"
            )
        # task-48：本页内存行（mark_translate 不落原文；若模型额外给了 text 可用于校验/证据）
        glossary_rows = [
            {
                "i": index,
                "source": str(box.get("content") or ""),
                "translation": str(box.get("translation") or ""),
            }
            for index, box in enumerate(boxes)
        ]
        for box in boxes:
            box["content"] = ""  # 不含 ocr tag：不写原文
        slids = self._write_sources(fid, boxes, box_source="llm", delete_existing=overwrite)
        if boxes:
            self.llm_box_fids.add(fid)  # task-311：本轮 LLM 产出框（无原文）
        pairs = [
            (slid, box["translation"])
            for slid, box in zip(slids, boxes)
            if box.get("translation")
        ]
        added, updated = self._upsert_translations(fid, pairs, lang=lang)
        self._bump(
            sources_added=len(boxes),
            translations_added=added,
            translations_updated=updated,
        )
        self._glossary_finish_page(fid, raw_terms=parsed.get("terms"), rows=glossary_rows)

    def _step_mark_ocr_translate(self, step: RunStep, fid: str) -> None:
        """[mark,ocr,translate]：1 次视觉调用 → 出框 + 原文 + 译文。fill：已有框跳过。"""
        lang = self.plan.target_language
        if not lang:  # pragma: no cover - 提交时已校验
            raise _StageError("未选择目标语言")
        overwrite = self.plan.overwrite == "overwrite"
        if not overwrite and self._existing_sources(fid) > 0:
            self._glossary_finish_page(fid, verify_only=True)
            return
        vision_ctx = self._vision_page_context(fid)
        parsed = self._llm_json(
            model=step.model,
            kind="detect",
            fid=fid,
            system=self._compose_system(step, "mark_ocr_translate"),
            user=_mark_ocr_translate_prompt_user(
                lang,
                vision_context=vision_ctx["prompt"],
                vision_tail=vision_ctx["tail"],
            ),
            images=vision_ctx["images"],
            num_predict=VISION_MAX_TOKENS,
            vision_meta=vision_ctx,
        )
        try:
            boxes = _normalize_combined_boxes(parsed)
        except ValueError as exc:
            raise _StageError(f"打标+OCR+翻译结果格式不正确：{exc}") from exc
        self._note_step_boxes(len(boxes))
        if boxes and not any(box.get("content") for box in boxes):
            raise _StageError(
                "打标+OCR+翻译结果缺少原文（text）；请确认模型按 JSON 约定输出（建议使用支持视觉指令的模型）"
            )
        if boxes and not any(box.get("translation") for box in boxes):
            raise _StageError(
                "打标+OCR+翻译结果缺少译文（translation）；请确认模型按 JSON 约定输出（建议使用支持视觉指令的模型）"
            )
        slids = self._write_sources(fid, boxes, box_source="llm", delete_existing=overwrite)
        if boxes:
            self.llm_box_fids.add(fid)
            if any(b.get("content") for b in boxes):
                self.llm_source_fids.add(fid)
        pairs = [
            (slid, box["translation"])
            for slid, box in zip(slids, boxes)
            if box.get("translation")
        ]
        added, updated = self._upsert_translations(fid, pairs, lang=lang)
        self._bump(
            sources_added=len(boxes),
            contents_written=sum(1 for b in boxes if b.get("content")),
            translations_added=added,
            translations_updated=updated,
        )
        self._glossary_finish_page(
            fid,
            raw_terms=parsed.get("terms"),
            rows=[
                {
                    "i": index,
                    "source": str(box.get("content") or ""),
                    "translation": str(box.get("translation") or ""),
                }
                for index, box in enumerate(boxes)
            ],
        )

    def _step_ocr_translate(self, step: RunStep, fid: str) -> None:
        """[ocr,translate]：已有框 → 1 次视觉调用（图+框列表）→ 写原文 + 译文。

        * fill：工作集 = 原文为空 **或** 无非空译文的框；只补空（不覆盖已有原文/已有译文）；
        * overwrite：全部框都发给模型；原文与译文按响应覆盖（空原文也写，译文空则覆盖为空）；
        * 该页无框 → 记非致命 error（stage=ocr+translate）；无需调用。
        """
        lang = self.plan.target_language
        if not lang:  # pragma: no cover - 提交时已校验
            raise _StageError("未选择目标语言")
        overwrite = self.plan.overwrite == "overwrite"
        rows = self._source_rows(fid, lang)
        if not rows:
            self._record_error(
                fid,
                "ocr+translate",
                "无框，跳过 OCR+翻译（需要已有标注框；可先加含打标的步骤，或先给页面打标）",
            )
            return
        if overwrite:
            work = list(rows)
        else:
            work = [
                r
                for r in rows
                if not str(r["content"] or "").strip() or not self._has_translation(r)
            ]
        self._note_step_boxes(len(work))
        if not work:
            self._glossary_finish_page(fid, verify_only=True)
            return  # fill：原文与译文都已齐 → 不调用 LLM
        box_payload = [
            {"vertices": _safe_vertices(r["vertices_json"]), "content": str(r["content"] or "")}
            for r in work
        ]
        vision_ctx = self._vision_page_context(fid)
        parsed = self._llm_json(
            model=step.model,
            kind="recognize",
            fid=fid,
            system=self._compose_system(step, "extract_translate"),
            user=_extract_translate_prompt_user(
                box_payload,
                lang,
                vision_context=vision_ctx["prompt"],
                vision_tail=vision_ctx["tail"],
            ),
            images=vision_ctx["images"],
            num_predict=VISION_MAX_TOKENS,
            vision_meta=vision_ctx,
        )
        raw_items = parsed.get("items")
        if raw_items is None:
            raw_items = []
        if not isinstance(raw_items, list):
            raise _StageError("提取+翻译结果格式不正确：items 字段不是数组")
        outputs: dict[int, tuple[str, str]] = {}
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            try:
                index = int(item.get("i"))
            except (TypeError, ValueError):
                continue
            if index < 0 or index >= len(work):
                continue
            text = item.get("text")
            if text is None:
                text = ""
            if not isinstance(text, str):
                text = str(text)
            translation = item.get("translation")
            if translation is None:
                translation = ""
            if not isinstance(translation, str):
                translation = str(translation)
            outputs[index] = (text.strip(), translation.strip())
        if work and not outputs:
            raise _StageError(
                f"提取+翻译结果为空或编号不匹配（需要 {len(work)} 条；共 {len(work)} 个框待处理）"
            )
        content_updates: dict[str, str] = {}
        pairs: list[tuple[str, str]] = []
        for index, row in enumerate(work):
            if index not in outputs:
                continue
            text, translation = outputs[index]
            slid = str(row["slid"])
            had_content = bool(str(row["content"] or "").strip())
            has_trans = self._has_translation(row)
            if overwrite:
                content_updates[slid] = text
                pairs.append((slid, translation))  # overwrite：空译文也会覆盖（与文字翻译一致）
            else:
                if not had_content and text:
                    content_updates[slid] = text
                if not has_trans and translation:
                    pairs.append((slid, translation))
        changed = self._update_contents(fid, content_updates)
        added, updated = self._upsert_translations(fid, pairs, lang=lang)
        if outputs:
            # task-311：本轮 LLM 产出原文（框来自已有/本地；不产生框 provenance）
            self.llm_source_fids.add(fid)
        self._bump(
            sources_updated=changed,
            contents_written=changed,
            translations_added=added,
            translations_updated=updated,
        )
        self._glossary_finish_page(fid, raw_terms=parsed.get("terms"))

    def _enqueue_online_source_deletes(self, conn: Any, local_fid: str, ts: int) -> None:
        """把该页旧框（有 online_source_map 映射的）入 online_outbox(kind='source_delete', ref=online_sid)，供后台 worker 删线上旧框。"""
        exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='online_outbox'").fetchone()
        if not exists:
            return
        m = conn.execute("SELECT online_pid FROM online_file_map WHERE local_fid = ?", (local_fid,)).fetchone()
        if m is None:
            return
        online_pid = str(m["online_pid"] if not isinstance(m, dict) else m.get("online_pid"))
        try:
            rows = conn.execute(
                "SELECT os.online_sid, os.local_slid FROM online_source_map os JOIN source s ON s.slid = os.local_slid WHERE s.fid = ?",
                (local_fid,),
            ).fetchall()
        except Exception:  # noqa: BLE001
            return
        kinds = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='online_source_map'").fetchone()
        if not kinds:
            return
        for r in rows:
            online_sid = str(r["online_sid"] if not isinstance(r, dict) else r.get("online_sid"))
            if not online_sid:
                continue
            # 幂等：已有同 (project, kind, ref) pending 行则跳过（enqueue 会合并）
            existed = conn.execute(
                "SELECT id FROM online_outbox WHERE project_id = ? AND kind = 'source_delete' AND ref = ? AND state IN ('pending','inflight','needs_attention','failed') LIMIT 1",
                (online_pid, online_sid),
            ).fetchone()
            if existed is not None:
                continue
            conn.execute(
                "INSERT INTO online_outbox(project_id, target_language, kind, ref, payload_json, source, state, attempts, next_retry_at, created_at, updated_at) "
                "VALUES (?, '', 'source_delete', ?, '{}', 'automation', 'pending', 0, 0, ?, ?)",
                (online_pid, online_sid, ts, ts),
            )
            # 本地映射立即清理（旧 sid 不再指向已删本地框）
            try:
                conn.execute("DELETE FROM online_source_map WHERE online_sid = ?", (online_sid,))
            except Exception:  # noqa: BLE001
                pass

    def _write_sources(
        self,
        fid: str,
        boxes: list[dict[str, Any]],
        *,
        box_source: str,
        delete_existing: bool,
    ) -> list[str]:
        """写入/重建 source；返回按 boxes 顺序的新 slid 列表（组合步骤用于把译文对齐到新框）。"""
        with self.db.transaction() as conn:
            return self._write_sources_conn(
                conn, fid, boxes, box_source=box_source, delete_existing=delete_existing
            )

    def _write_sources_conn(
        self,
        conn: Any,
        fid: str,
        boxes: list[dict[str, Any]],
        *,
        box_source: str,
        delete_existing: bool,
    ) -> list[str]:
        """`_write_sources` 的连接版（调用方持有事务；task-311 单事务重建/回填用）。"""
        ts = now_ms()
        slids: list[str] = []
        if delete_existing:
            # 2026-12-27 23:0x：在线镜像的覆盖重跑 —— 本地旧框被删前，把其线上 sid 入 online_outbox(kind='source_delete')，后台删线上旧框
            try:
                self._enqueue_online_source_deletes(conn, fid, ts)
            except Exception:  # noqa: BLE001 - 入队失败不阻断本地重跑
                pass
            # 显式清译文（不依赖 PRAGMA foreign_keys=cascade 是否开启）
            conn.execute(
                "DELETE FROM translation WHERE slid IN (SELECT slid FROM source WHERE fid = ?)",
                (fid,),
            )
            conn.execute("DELETE FROM source WHERE fid = ?", (fid,))
        for rank, box in enumerate(boxes):
            vertices = box["vertices"]
            try:
                x, y = derive_anchor(vertices)
            except Exception:  # noqa: BLE001 - 空/非法 vertices（点模式未拖框）→ 锚点 (0,0)，不炸整页重建
                x, y = 0.0, 0.0
            slid = new_id(PREFIX_SOURCE)
            conn.execute(
                "INSERT INTO source(slid, sid, fid, rank, content, x, y, vertices_json, position_type, "
                "text_direction, machine, blank, box_source, confidence, updated_at, dirty) "
                "VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, 1)",
                (
                    slid,
                    fid,
                    rank,
                    str(box.get("content") or ""),
                    float(x),
                    float(y),
                    vertices_to_json(vertices),
                    int(box.get("position_type") or 1),
                    box.get("text_direction"),
                    box_source,
                    float(box.get("confidence") or 0.0),
                    ts,
                ),
            )
            slids.append(slid)
        self._touch(conn, fid)
        return slids

    def _update_source_fields_conn(
        self, conn: Any, fid: str, updates: dict[str, dict[str, Any]]
    ) -> int:
        """task-311：原地逐字段更新 source（content / position_type / text_direction）；保留 slid；返回改动框数。"""
        if not updates:
            return 0
        ts = now_ms()
        changed = 0
        for slid, fields in updates.items():
            row = conn.execute(
                "SELECT content, position_type, text_direction FROM source WHERE slid = ? AND fid = ?",
                (slid, fid),
            ).fetchone()
            if row is None:
                continue
            sets: list[str] = []
            params: list[Any] = []
            if "content" in fields and str(row["content"] or "") != str(fields["content"]):
                sets.append("content = ?")
                params.append(str(fields["content"]))
            if "position_type" in fields and int(row["position_type"] or 1) != int(fields["position_type"]):
                sets.append("position_type = ?")
                params.append(int(fields["position_type"]))
            if "text_direction" in fields and (row["text_direction"] or None) != fields["text_direction"]:
                sets.append("text_direction = ?")
                params.append(fields["text_direction"])
            if not sets:
                continue
            sets.extend(["updated_at = ?", "dirty = 1"])
            params.append(ts)
            conn.execute(
                f"UPDATE source SET {', '.join(sets)} WHERE slid = ? AND fid = ?",  # noqa: S608 - 固定列
                (*params, slid, fid),
            )
            changed += 1
        if changed:
            self._touch(conn, fid)
        return changed

    def _upsert_translations(self, fid: str, pairs: list[tuple[str, str]], *, lang: str) -> tuple[int, int]:
        with self.db.transaction() as conn:
            return self._upsert_translations_conn(conn, fid, pairs, lang=lang)

    def _upsert_translations_conn(
        self,
        conn: Any,
        fid: str,
        pairs: list[tuple[Any, ...]],
        *,
        lang: str,
    ) -> tuple[int, int]:
        """`_upsert_translations` 的连接版；pairs 可为 `(slid, text)` 或 `(slid, text, proofread)`。

        * content：与库里相同则不动；不同则覆盖（overwrite/fill 的 work 选择由调用方决定）；
        * proofread_content：仅当给出非空校对文本且与库里不同才写（不清已有校对）。
        """
        if not pairs:
            return 0, 0
        ts = now_ms()
        added = updated = 0
        for pair in pairs:
            slid = str(pair[0])
            text = str(pair[1] if len(pair) > 1 else "")
            proofread = str(pair[2] or "") if len(pair) > 2 else ""
            row = conn.execute(
                "SELECT tlid, content, proofread_content FROM translation WHERE slid = ? AND target_language = ?",
                (slid, lang),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO translation(tlid, sid, slid, target_language, content, "
                    "proofread_content, selected, updated_at, dirty) "
                    "VALUES (?, NULL, ?, ?, ?, ?, 0, ?, 1)",
                    (new_id(PREFIX_TRANSLATION), slid, lang, text, proofread, ts),
                )
                added += 1
                continue
            sets: list[str] = []
            params: list[Any] = []
            if str(row["content"] or "") != text:
                sets.append("content = ?")
                params.append(text)
            if proofread and str(row["proofread_content"] or "") != proofread:
                sets.append("proofread_content = ?")
                params.append(proofread)
            if not sets:
                continue
            sets.extend(["updated_at = ?", "dirty = 1"])
            params.append(ts)
            conn.execute(
                f"UPDATE translation SET {', '.join(sets)} WHERE tlid = ?",  # noqa: S608 - 固定列
                (*params, row["tlid"]),
            )
            updated += 1
        if added or updated:
            self._touch(conn, fid)
        return added, updated


def _as_int(value: Any) -> int | None:
    """宽松整数解析：bool/None/非整数 → None（corrections 下标/数值容错）。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except (TypeError, ValueError):
            return None
        return int(num) if math.isfinite(num) and num.is_integer() else None
    text = str(value).strip()
    if not re.fullmatch(r"-?\d+", text):
        return None
    return int(text)


def _parse_position(value: Any) -> int | None:
    """IN/OUT（或 1/2）→ 1/2；无法识别 → None（= 继承/未给）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            num = int(value)
        except (TypeError, ValueError):
            return None
        return num if num in (1, 2) and float(value) == num else None
    text = str(value).strip().upper()
    if text in {"IN", "1", "INSIDE", "INNER", "BUBBLE"}:
        return 1
    if text in {"OUT", "2", "OUTSIDE", "OUTER", "TEXT_FREE"}:
        return 2
    return None


def _parse_direction(value: Any) -> tuple[bool, str | None]:
    """(是否给出, 目标值)：horizontal/vertical → 值；auto/null/"" → NULL；非法 → (False, None)。"""
    if value is None:
        return True, None
    if isinstance(value, bool):
        return False, None
    text = str(value).strip().lower()
    if text in {"", "auto", "null", "none"}:
        return True, None
    if text in {"horizontal", "h", "横排"}:
        return True, "horizontal"
    if text in {"vertical", "v", "竖排"}:
        return True, "vertical"
    return False, None


#: task-311：`check_stats` 中所有检查计数键（`AutomationManager.submit` 初始化与累加共用）
_CHECK_COUNT_KEYS: tuple[str, ...] = (
    "enabled",
    "applied",
    "edit",
    "source_edit",
    "position",
    "direction",
    "layout_applied",
    "layout_skipped",
    "split",
    "merge",
    "delete",
    "add",
    "invalid",
    "ignored",
    "skipped_protected",
    "skipped_redundant",
    "rebuilt",
    "order_applied",
    "order_skipped",
    "order_invalid",
    "auto_skipped_source",
    "auto_skipped_boxes",
)


def _empty_check_counts() -> dict[str, int]:
    return {key: 0 for key in _CHECK_COUNT_KEYS}


def _safe_vertices(raw: Any) -> list[float]:
    """`vertices_json` → 合法 8 浮点（坏数据给空列表，不拖垮整页）。"""
    try:
        data = json.loads(raw) if isinstance(raw, str) and raw else raw
        return canonical_rect_vertices(data)
    except (BoxGeometryError, ValueError, TypeError):
        return []


# ---------------------------------------------------------------------------
# 管理：run 注册表 + 单工作线程（顺序执行）
# ---------------------------------------------------------------------------
class AutomationManager:
    """内存 run 注册表；单工作线程依次执行（一次一个 run；页面按顺序）。"""

    def __init__(
        self,
        *,
        db: Database,
        storage: StorageManager,
        llm: LlmService,
        detector: ComicDetector | Any,
        max_keep: int = MAX_KEEP_RUNS,
    ):
        self.db = db
        self.storage = storage
        self.llm = llm
        self.detector = detector
        self._runs: dict[str, RunState] = {}
        self._order: list[str] = []
        self._lock = threading.RLock()
        self._max_keep = max(1, int(max_keep))
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="moeflow-automation")

    # -- 提交 / 查询 --------------------------------------------------------
    def submit(self, plan: RunPlan) -> RunState:
        step_stats = [
            {
                "index": int(step.index),
                "signature": step.signature,
                "tags": list(step.tags),
                "tool": step.tool,
                "pages": 0,
                "pages_failed": 0,
                "boxes": 0,
                "elapsed_ms": 0,
                "started_at": None,
                "finished_at": None,
                # task-67：仅整理术语库步骤（不翻译）；报告据此显示「仅整理术语库（不翻译）」
                **(
                    {"organize_only": True, "label": ORGANIZE_DISPLAY_LABEL}
                    if getattr(step, "organize_only", False)
                    else {}
                ),
            }
            for step in plan.steps
        ]
        state = RunState(
            id=_run_id(),
            project_id=plan.project_id,
            plan=plan,
            request=plan.request_echo(),
            created_at=now_ms(),
            progress={
                "files_total": len(plan.files),
                "files_done": 0,
                "files_failed": 0,
                "sources_added": 0,
                "sources_updated": 0,
                "contents_written": 0,
                "translations_added": 0,
                "translations_updated": 0,
            },
            step_stats=step_stats,
            check_stats=_empty_check_counts(),
        )
        with self._lock:
            self._runs[state.id] = state
            self._order.append(state.id)
            self._trim_locked()
        self._pool.submit(self._execute, state)
        return state

    def get(self, run_id: str) -> RunState | None:
        with self._lock:
            return self._runs.get(run_id)

    def list(self, *, project_id: str | None = None, limit: int = 10) -> list[RunState]:
        with self._lock:
            ids = list(reversed(self._order))
            out: list[RunState] = []
            for run_id in ids:
                state = self._runs.get(run_id)
                if state is None:
                    continue
                if project_id and state.project_id != project_id:
                    continue
                out.append(state)
                if len(out) >= max(1, int(limit)):
                    break
            return out

    def cancel(self, run_id: str) -> RunState | None:
        """取消：queued → 立即 cancelled；running → 当前调用/阶段结束后停（status→cancelled）。"""
        with self._lock:
            state = self._runs.get(run_id)
            if state is None:
                return None
            with state.lock:
                if state.status == "queued":
                    state.cancelled = True
                    state.status = "cancelled"
                    state.current = None
                    state.finished_at = now_ms()
                elif state.status == "running":
                    state.cancelled = True
                return state

    # -- 输出 ---------------------------------------------------------------
    def _stats(self, state: RunState) -> dict[str, Any]:
        row = self.db.query_one(
            "SELECT COUNT(*) AS events, "
            "COALESCE(SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END), 0) AS ok_events, "
            "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS failed_events, "
            "COALESCE(SUM(tok_uncached_in), 0) AS tok_uncached_in, "
            "COALESCE(SUM(tok_cache_read), 0) AS tok_cache_read, "
            "COALESCE(SUM(tok_out), 0) AS tok_out, "
            "COALESCE(SUM(tok_reasoning), 0) AS tok_reasoning, "
            "COALESCE(SUM(tok_total), 0) AS tok_total "
            "FROM llm_usage_event WHERE run_id = ?",
            (state.id,),
        )
        events = int(row["events"] or 0) if row is not None else 0
        failed_events = int(row["failed_events"] or 0) if row is not None else 0
        tokens_total = int(row["tok_total"] or 0) if row is not None else 0
        started = state.started_at
        finished = state.finished_at
        if started is None:
            elapsed_ms = 0
        else:
            elapsed_ms = int(max(0, (finished if finished is not None else now_ms()) - started))
        tokens_per_s = (
            round(tokens_total * 1000.0 / elapsed_ms, 1) if elapsed_ms > 0 and tokens_total > 0 else None
        )
        return {
            "llm_calls": events,
            "failed_calls": failed_events,
            "tok_uncached_in": int(row["tok_uncached_in"] or 0) if row is not None else 0,
            "tok_cache_read": int(row["tok_cache_read"] or 0) if row is not None else 0,
            "tok_out": int(row["tok_out"] or 0) if row is not None else 0,
            "tok_reasoning": int(row["tok_reasoning"] or 0) if row is not None else 0,
            "tokens_total": tokens_total,
            "elapsed_ms": elapsed_ms,
            "tokens_per_s": tokens_per_s,
        }

    def to_dict(self, state: RunState) -> dict[str, Any]:
        with state.lock:
            check_stats = {k: int(v) for k, v in (state.check_stats or {}).items()}
            pages_skipped = int(check_stats.get("skipped_redundant", 0))
            auto_skip_enabled = bool(
                getattr(state.plan, "auto_skip_redundant", True)
                and not getattr(state.plan, "force_checks", False)
                and not bool(getattr(getattr(state.plan, "glossary", None), "organize_on", False))
            )
            snap = {
                "id": state.id,
                "project_id": state.project_id,
                "status": state.status,
                "created_at": state.created_at,
                "started_at": state.started_at,
                "finished_at": state.finished_at,
                "request": state.request,
                "progress": dict(state.progress),
                "step_stats": [dict(item) for item in state.step_stats],
                "check_stats": check_stats,
                # task-48：术语库 run 统计（off 时为 {enabled:false, mode:"off", ...}）
                "glossary": (
                    dict(state.glossary_stats)
                    if state.glossary_stats
                    else glossary_off_snapshot(state.plan.glossary)
                ),
                # task-67：仅整理术语库（不翻译）标记（additive；旧 run 无此字段）
                "organize_only": bool(
                    getattr(getattr(state.plan, "glossary", None), "organize_on", False)
                ),
                # task-311：自动跳过结果（供前端显示）；`skipped_reason` 无跳过时 None
                "auto_skip": {
                    "enabled": auto_skip_enabled,
                    "pages_skipped": pages_skipped,
                    "source_pages": int(check_stats.get("auto_skipped_source", 0)),
                    "boxes_pages": int(check_stats.get("auto_skipped_boxes", 0)),
                },
                "skipped_reason": (
                    "全量 LLM：本轮已由 LLM 产出框/原文的页自动跳过核对原文/修正框选；重排与翻译照常。"
                    if pages_skipped > 0
                    else None
                ),
                "current": dict(state.current) if state.current else None,
                # task-59：LLM 调用进度/思考回退/上下文追踪（additive；前端轮询 run 可直接取）
                "llm_stream": dict(state.llm_stream) if state.llm_stream else None,
                "reasoning_fallback": (
                    dict(state.reasoning_fallback) if state.reasoning_fallback else None
                ),
                "llm_trace": [dict(item) for item in state.llm_trace],
                "errors": [dict(e) for e in state.errors],
                # 非致命 warning（reasoning JSON 恢复等）：只在有内容时出现，不影响 status=done
                "warnings": [dict(w) for w in state.warnings],
            }
        snap["stats"] = self._stats(state)
        return snap

    # -- 内部 ---------------------------------------------------------------
    def _trim_locked(self) -> None:
        while len(self._order) > self._max_keep:
            oldest = self._order[0]
            state = self._runs.get(oldest)
            if state is not None and state.status in {"queued", "running"}:
                break
            self._order.pop(0)
            self._runs.pop(oldest, None)

    def _execute(self, state: RunState) -> None:
        with state.lock:
            if state.cancelled or state.status == "cancelled":
                if state.finished_at is None:
                    state.finished_at = now_ms()
                pre_cancelled = True
            else:
                pre_cancelled = False
                state.status = "running"
                state.started_at = now_ms()
        if pre_cancelled:
            # task-77：排队阶段就被取消（未真正开始）也落一条 run 汇总，
            # 保证「消耗记录」里每一次自动化任务都有一条合集（页数/框数=0，耗时=0）。
            self._persist_run_summary(state)
            return
        try:
            _RunContext(self, state).run()
            with state.lock:
                if state.status not in {"failed", "cancelled"}:
                    state.status = "cancelled" if state.cancelled else "done"
        except BaseException as exc:  # noqa: BLE001 - 线程池里不能把异常静默丢掉
            with state.lock:
                if state.cancelled:
                    state.status = "cancelled"
                else:
                    state.status = "failed"
                    if len(state.errors) < MAX_ERRORS:
                        state.errors.append(
                            {
                                "file_id": "",
                                "stage": "run",
                                "message": f"自动化任务异常：{type(exc).__name__}: {str(exc)[:300]}",
                            }
                        )
        finally:
            with state.lock:
                state.current = None
                if state.finished_at is None:
                    state.finished_at = now_ms()
            # task-77：run 结束（done / failed / cancelled）落一条任务级汇总（best-effort）。
            # token/调用/图片数仍由 llm_usage_event 聚合；这里只持久化运行期才有的
            # 总页数 / 已处理页 / 失败页 / 总框数 / 任务耗时 / 状态 —— 重启后不丢。
            self._persist_run_summary(state)

    def _persist_run_summary(self, state: RunState) -> None:
        """task-77：把一次自动化 run 的任务级汇总写入 `llm_run_summary`（add-only；best-effort）。

        口径：
        - `pages_total/pages_done/pages_failed` = 任务计划页数 / 已处理页 / 失败页（progress）；
        - `boxes` = 各步 `step_stats.boxes` 的最大值（同一批框会被多步重复统计，取最大
          避免重复累加；纯本地无步统计时为 0）；
        - `step_stats_json` = Round24-E：各步统计的紧凑 JSON（仅白名单字段；旧记录为 NULL），
          供「消耗记录」展示框选数量/识别数量/翻译数量（同一类多步取最大值）；
        - `elapsed_ms` = run 实际耗时（started_at → finished_at；排队取消 = 0）；
        - `status` = done | failed | cancelled。
        任何异常都吞掉：汇总落盘失败绝不影响自动化任务本身（消耗记录会退回事件推导口径）。
        """
        try:
            with state.lock:
                progress = dict(state.progress or {})
                step_stats = [dict(item) for item in (state.step_stats or [])]
                status = str(state.status or "")
                started_at = state.started_at
                finished_at = state.finished_at

            def _as_int(value: Any, default: int = 0) -> int:
                try:
                    return int(value)
                except (TypeError, ValueError):
                    return default

            # Round24-E：只保留展示分步数量/页数需要的白名单字段，避免把运行期大对象落库。
            _STEP_STAT_KEYS = (
                "index",
                "signature",
                "tags",
                "tool",
                "pages",
                "pages_failed",
                "boxes",
                "elapsed_ms",
                "started_at",
                "finished_at",
                "organize_only",
                "label",
            )

            def _compact_step_stats(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
                compact: list[dict[str, Any]] = []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    entry: dict[str, Any] = {}
                    for key in _STEP_STAT_KEYS:
                        if key not in item:
                            continue
                        value = item[key]
                        if key == "tags":
                            if value is None:
                                value = []
                            elif isinstance(value, str):
                                value = [value]
                            elif isinstance(value, (list, tuple, set)):
                                value = [str(tag) for tag in value]
                            else:
                                value = [str(value)]
                        entry[key] = value
                    compact.append(entry)
                return compact

            try:
                step_stats_json: str | None = json.dumps(
                    _compact_step_stats(step_stats),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            except (TypeError, ValueError):
                # 非 JSON 可序列化的异常 step_stats：宁可不落分步统计，也不拖垮任务汇总。
                step_stats_json = None

            pages_total = max(0, _as_int(progress.get("files_total", 0)))
            pages_done = max(0, _as_int(progress.get("files_done", 0)))
            pages_failed = max(0, _as_int(progress.get("files_failed", 0)))
            boxes_values = [max(0, _as_int(item.get("boxes", 0))) for item in step_stats]
            boxes = max(boxes_values) if boxes_values else 0
            if started_at is not None and finished_at is not None:
                elapsed_ms = max(0, _as_int(finished_at) - _as_int(started_at))
            else:
                elapsed_ms = 0
            now = now_ms()
            base_params = (
                state.id,
                state.project_id,
                status,
                pages_total,
                pages_done,
                pages_failed,
                boxes,
                elapsed_ms,
                started_at,
                finished_at,
                now,
                now,
            )
            sql_new = (
                "INSERT INTO llm_run_summary(run_id, project_id, status, pages_total, "
                "pages_done, pages_failed, boxes, step_stats_json, elapsed_ms, started_at, "
                "finished_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET project_id = excluded.project_id, "
                "status = excluded.status, pages_total = excluded.pages_total, "
                "pages_done = excluded.pages_done, pages_failed = excluded.pages_failed, "
                "boxes = excluded.boxes, step_stats_json = excluded.step_stats_json, "
                "elapsed_ms = excluded.elapsed_ms, started_at = excluded.started_at, "
                "finished_at = excluded.finished_at, updated_at = excluded.updated_at"
            )
            # 极旧库尚未补 step_stats_json 列时的降级写入（仍保留任务级汇总）。
            sql_legacy = (
                "INSERT INTO llm_run_summary(run_id, project_id, status, pages_total, "
                "pages_done, pages_failed, boxes, elapsed_ms, started_at, finished_at, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET project_id = excluded.project_id, "
                "status = excluded.status, pages_total = excluded.pages_total, "
                "pages_done = excluded.pages_done, pages_failed = excluded.pages_failed, "
                "boxes = excluded.boxes, elapsed_ms = excluded.elapsed_ms, "
                "started_at = excluded.started_at, finished_at = excluded.finished_at, "
                "updated_at = excluded.updated_at"
            )
            with self.db.transaction() as conn:
                try:
                    conn.execute(sql_new, (*base_params[:-5], step_stats_json, *base_params[-5:]))
                except Exception as exc:  # noqa: BLE001 - 老库缺列时降级；其它错误交给外层
                    if "step_stats_json" not in str(exc):
                        raise
                    conn.execute(sql_legacy, base_params)
        except Exception:  # noqa: BLE001 - 任务汇总 best-effort，绝不影响 run 结果
            pass

    def shutdown(self, wait: bool = False) -> None:
        # task-260：批量字体识别管理器挂在 automation manager 上（app.py 关停时一并收尾）
        font_batch = getattr(self, "font_batch", None)
        if font_batch is not None:
            font_batch.shutdown(wait=wait)
        self._pool.shutdown(wait=wait, cancel_futures=True)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@router.get("/options", summary="自动化可选阶段 / 工具 / 预设 / 模型 / 目标语言 / 文件统计")
def automation_options(
    project_id: str = Query(..., min_length=1, max_length=64),
    target_language: str | None = Query(default=None, max_length=64),
    db: Database = Depends(get_db),
    llm: LlmService = Depends(get_llm),
    detector: Any = Depends(get_detector),
) -> dict[str, Any]:
    project = require_project(db, project_id)
    pid = str(project["pid"])
    langs = views.project_target_languages(project)
    total = db.query_one(
        "SELECT COUNT(*) AS c FROM file WHERE pid = ? AND type = ?", (pid, FILE_TYPE_IMAGE)
    )
    with_sources = db.query_one(
        "SELECT COUNT(DISTINCT s.fid) AS c FROM source s JOIN file f ON f.fid = s.fid "
        "WHERE f.pid = ? AND f.type = ?",
        (pid, FILE_TYPE_IMAGE),
    )
    with_content = db.query_one(
        "SELECT COUNT(DISTINCT s.fid) AS c FROM source s JOIN file f ON f.fid = s.fid "
        "WHERE f.pid = ? AND f.type = ? AND TRIM(s.content) <> ''",
        (pid, FILE_TYPE_IMAGE),
    )
    with_translations = db.query_one(
        "SELECT COUNT(DISTINCT s.fid) AS c FROM translation t JOIN source s ON s.slid = t.slid "
        "JOIN file f ON f.fid = s.fid WHERE f.pid = ? AND f.type = ? "
        "AND (TRIM(COALESCE(t.content, '')) <> '' OR TRIM(COALESCE(t.proofread_content, '')) <> '')",
        (pid, FILE_TYPE_IMAGE),
    )
    sources_total_row = db.query_one(
        "SELECT COUNT(*) AS c FROM source s JOIN file f ON f.fid = s.fid "
        "WHERE f.pid = ? AND f.type = ?",
        (pid, FILE_TYPE_IMAGE),
    )
    sources_total = int(sources_total_row["c"] or 0) if sources_total_row is not None else 0
    total_files = int(total["c"] or 0)
    files_with_sources = int(with_sources["c"] or 0)
    models = [_model_view(item) for item in _checked_models(llm)]
    # 注意：本地 OCR 的 describe() 会做依赖/Provider 探测（本机约 3.4 秒，见
    # `/local/v1/ocr/health`），不要再经 _ocr_available/_local_availability 重复调用。
    # 否则一个 options 请求会串行探测 3~4 次，10~18 秒才返回，直接把自动化条卡在
    # “正在加载自动化能力…”，也让每次进出在线项目都显得很慢。
    detect_info = _engine_describe(detector) or {}
    local_ok = bool(detect_info.get("available"))
    ocr_engine = _get_ocr_engine()
    ocr_info = _cached_ocr_describe(ocr_engine) or {}
    ocr_ok = bool(ocr_info.get("available"))
    ocr_reason = None if ocr_ok else _ocr_unavailable_reason(ocr_engine, info=ocr_info)
    # task-48：术语库摘要（生效/待审计数；失败降级，不影响 options）
    glossary_lang = _resolve_lang(pid, langs, target_language) if target_language else None
    try:
        glossary_info = glossary_summary(
            db, pid, target_languages=langs, target_language=glossary_lang
        )
    except Exception as exc:  # noqa: BLE001 - 术语库摘要失败不阻断 options
        glossary_info = {
            "available": False,
            "approved_count": 0,
            "pending_count": 0,
            "target_language": glossary_lang or (langs[0] if langs else None),
            "project_target_languages": langs,
            "target_languages": [],
            "by_language": {},
            "note": f"术语库摘要读取失败（{type(exc).__name__}）：{str(exc)[:120]}",
        }
    stages = []
    for meta in STAGE_META:
        sid = meta["id"]
        if sid == "mark":
            tools = [
                {"id": "off", "label": "关闭", "available": True},
                {"id": "local", "label": "本地框选（RT-DETRv2）", "available": local_ok},
                {"id": "llm", "label": "视觉 LLM", "available": True, "needs_vision": True},
            ]
            default_tool = "llm"
        elif sid == "extract":
            tools = [
                {"id": "off", "label": "关闭", "available": True},
                # task-217：本地 OCR（PP-OCRv6 medium）；可用性来自 ocr 引擎 describe().available
                {
                    "id": "local",
                    "label": "本地识别（PP-OCRv6 medium）",
                    "available": ocr_ok,
                    "needs_vision": False,
                },
                {"id": "llm", "label": "视觉 LLM", "available": True, "needs_vision": True},
                # 旧工具名（v1 曾暴露）；validate 仍拒绝并提示改用 local。新前端请用 local。
                {
                    "id": "ocr",
                    "label": "本地 OCR（旧工具名，已弃用；请用 local）",
                    "available": False,
                    "legacy": True,
                },
            ]
            default_tool = "llm"
        else:
            tools = [
                {"id": "off", "label": "关闭", "available": True},
                {
                    "id": "text_llm",
                    "label": "文字翻译（文本 LLM）",
                    "available": True,
                    "needs_vision": False,
                },
                {
                    "id": "vision_llm",
                    "label": "图片翻译（视觉 LLM 直接看图翻译）",
                    "available": True,
                    "needs_vision": True,
                },
                # task-124：旧前端/旧测试兼容（`tool="llm"` 仍被接受，等价 text_llm）。
                # 新前端（v2）请只用 text_llm / vision_llm；旧条目带 legacy=true 可过滤。
                {
                    "id": "llm",
                    "label": "文本 LLM（旧版兼容）",
                    "available": True,
                    "needs_vision": False,
                    "legacy": True,
                },
            ]
            default_tool = "text_llm"
        stages.append({**meta, "tools": tools, "default_tool": default_tool})
    return {
        "project_id": pid,
        "target_languages": langs,
        "default_target_language": langs[0] if langs else None,
        "files": {
            "total": total_files,
            "with_sources": files_with_sources,
            "with_content": int(with_content["c"] or 0),
            "with_translations": int(with_translations["c"] or 0),
            "sources_total": sources_total,
        },
        "annotations": {
            "sources_total": sources_total,
            "files_with_sources": files_with_sources,
            "files_without_sources": max(0, total_files - files_with_sources),
        },
        "stages": stages,
        # task-140：能力 tag 组合（7 种）；task-217：local tool 补 available（detector/ocr 是否就绪）
        "tag_combos": tag_combos({
            "mark": local_ok,
            "ocr": ocr_ok,
            "mark+ocr": local_ok and ocr_ok,
        }),
        # task-217：本地工具可用性总览（前端可直接用 local_tools.ocr.available 判断）
        "local_tools": {
            "detect": {"available": local_ok, "label": "本地框选（RT-DETRv2）"},
            "ocr": {
                "available": ocr_ok,
                "label": "本地识别（PP-OCRv6 medium）",
                "model": str(ocr_info.get("model_name") or "PP-OCRv6 medium"),
                "model_present": bool(ocr_info.get("model_present")) if ocr_info else False,
                "device": ocr_info.get("device"),
                "effective_device": ocr_info.get("effective_device"),
                "threads": ocr_info.get("threads"),
                "reason": ocr_reason,
            },
            "mark_ocr": {
                "available": local_ok and ocr_ok,
                "label": "本地框选+本地识别",
            },
        },
        "presets": PRESETS,
        "models": models,
        "defaults": {
            "model": None,
            "target_language": langs[0] if langs else None,
            "concurrency": 1,
        },
        # task-48：术语库摘要 + 选项默认（供 AutomationBar / 术语选项显示「生效 N · 待审核 M」）
        "glossary": glossary_info,
    }


@router.post("/runs", status_code=202, summary="提交自动化流水线任务（202；后台线程执行）")
def create_automation_run(
    payload: RunCreateIn,
    request: Request,
    db: Database = Depends(get_db),
    llm: LlmService = Depends(get_llm),
    detector: Any = Depends(get_detector),
) -> JSONResponse:
    manager: AutomationManager = request.app.state.automation
    preset_store, step_store = _ensure_automation_stores(request)
    profile_store = _prompt_profiles(request)
    plan = _validate_run(
        db,
        llm,
        detector,
        payload,
        step_store,
        ocr_engine=_get_ocr_engine(),
        preset_store=preset_store,
        profile_store=profile_store,
    )
    state = manager.submit(plan)
    body = manager.to_dict(state)
    body["status_url"] = f"/local/v1/automation/runs/{state.id}"
    return JSONResponse(status_code=202, content=body)


@router.get("/runs", summary="最近的自动化任务（?project_id=&limit=；新的在前）")
def list_automation_runs(
    request: Request,
    project_id: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=10, ge=1, le=50),
) -> dict[str, Any]:
    manager: AutomationManager = request.app.state.automation
    states = manager.list(project_id=project_id, limit=limit)
    items = [manager.to_dict(state) for state in states]
    return {"items": items, "total": len(items)}


@router.get("/runs/{run_id}", summary="查询自动化任务进度 / 当前阶段 / 统计 / 错误")
def get_automation_run(run_id: str, request: Request) -> dict[str, Any]:
    manager: AutomationManager = request.app.state.automation
    state = manager.get(run_id)
    if state is None:
        raise ApiError(
            404,
            "AUTOMATION_RUN_NOT_FOUND",
            f"自动化任务不存在（可能已被清理，或服务重启后内存任务丢失）：{run_id}",
        )
    return manager.to_dict(state)


@router.post("/runs/{run_id}/cancel", summary="取消自动化任务（queued 立即；running 当前调用结束后停）")
def cancel_automation_run(run_id: str, request: Request) -> dict[str, Any]:
    manager: AutomationManager = request.app.state.automation
    state = manager.cancel(run_id)
    if state is None:
        raise ApiError(404, "AUTOMATION_RUN_NOT_FOUND", f"自动化任务不存在：{run_id}")
    return manager.to_dict(state)


# ---------------------------------------------------------------------------
# 流程预设（task-124）：`data_dir/flow_presets.json`（见 `automation/presets.py`）
# ---------------------------------------------------------------------------
def _flow_presets(request: Request) -> FlowPresetStore:
    store = getattr(request.app.state, "flow_presets", None)
    if store is None:  # pragma: no cover - 正常由 app.py 初始化
        raise ApiError(500, "FLOW_PRESETS_UNAVAILABLE", "流程预设存储未初始化")
    return store


def _step_configs_store(request: Request) -> StepConfigStore:
    store = getattr(request.app.state, "step_configs", None)
    if store is None:  # pragma: no cover - 正常由 app.py 初始化
        raise ApiError(500, "STEP_CONFIG_STORE_UNAVAILABLE", "步骤配置存储未初始化")
    return store


def _prompt_profiles(request: Request) -> PromptProfileStore:
    """提示词库 store：懒加载（复用 flow presets 的 data_dir；无需改 app.py）。"""
    store = getattr(request.app.state, "prompt_profiles", None)
    if store is None:
        preset_store = _flow_presets(request)
        store = PromptProfileStore(preset_store.data_dir)
        request.app.state.prompt_profiles = store
    return store


def _ensure_automation_stores(request: Request) -> tuple[FlowPresetStore, StepConfigStore]:
    """懒加载两个 store（task-140 v2）：先迁移/加载步骤配置（v1→v2），再迁移预设（旧 stages→steps 需用新配置）；
    首次 seed / v1→v2 迁移 / 坏文件回退后，给 seed 预设 steps 补 config_id（一次性；幂等，不改时间戳）。"""
    preset_store = _flow_presets(request)
    step_store = _step_configs_store(request)
    seeded_steps = step_store.ensure_loaded()
    migrated_presets = preset_store.ensure_loaded(config_lookup=step_store.get_raw)
    if migrated_presets or seeded_steps:
        preset_store.link_seed_config_ids(step_store.all_raw())
    return preset_store, step_store


def _resolved_preset(preset: dict[str, Any], step_store: StepConfigStore) -> dict[str, Any]:
    """GET/POST/PUT `/presets` 输出：按 steps[].config_id 解析当前步骤配置（缺失则保留 snapshot）+ stages 派生视图。"""
    configs = {c["id"]: c for c in step_store.all_raw()}
    return resolve_preset(preset, configs)


@router.get(
    "/presets",
    summary="流程预设列表（steps v3 + stages 派生视图）+ 当前默认 + 7 套内置默认提示词 + 提示词库",
)
def list_flow_presets(request: Request) -> dict[str, Any]:
    store, step_store = _ensure_automation_stores(request)
    profiles = _prompt_profiles(request)
    items = [_resolved_preset(p, step_store) for p in store.list_presets()]
    return {
        "items": items,
        "total": len(items),
        "default_id": store.default_id(),
        "default_prompts": store.default_prompts(),
        # task-311：提示词库（P1）—— 旧字段保持不变，新字段追加
        "prompt_profiles": profiles.list_items(),
        "default_prompt_profile_id": profiles.default_id(),
        "prompt_library": prompt_library(),
    }


@router.post("/presets", status_code=201, summary="新建流程预设（宽松保存；运行时严格校验）")
def create_flow_preset(payload: PresetCreateIn, request: Request) -> dict[str, Any]:
    store, step_store = _ensure_automation_stores(request)
    try:
        item = store.create_preset(payload.model_dump(), config_lookup=step_store.get_raw)
    except PresetDuplicateTagError as exc:
        raise ApiError(
            422,
            "AUTOMATION_DUPLICATE_TAG",
            str(exc),
            tag=exc.tag,
            step_indices=list(exc.step_indices),
        ) from exc
    except PresetValidationError as exc:
        raise ApiError(422, "PRESET_INVALID", str(exc)) from exc
    return _resolved_preset(item, step_store)


@router.put("/presets/{preset_id}", summary="更新流程预设（部分字段：name/description/steps|stages/options；steps 出现即整体替换）")
def update_flow_preset(
    preset_id: str, payload: PresetUpdateIn, request: Request
) -> dict[str, Any]:
    store, step_store = _ensure_automation_stores(request)
    try:
        item = store.update_preset(
            preset_id,
            payload.model_dump(exclude_unset=True),
            config_lookup=step_store.get_raw,
        )
    except PresetNotFoundError as exc:
        raise ApiError(404, "PRESET_NOT_FOUND", str(exc)) from exc
    except PresetDuplicateTagError as exc:
        raise ApiError(
            422,
            "AUTOMATION_DUPLICATE_TAG",
            str(exc),
            tag=exc.tag,
            step_indices=list(exc.step_indices),
        ) from exc
    except PresetValidationError as exc:
        raise ApiError(422, "PRESET_INVALID", str(exc)) from exc
    return _resolved_preset(item, step_store)


@router.delete("/presets/{preset_id}", summary="删除流程预设（删 default 时默认改为剩余第一条或 null）")
def delete_flow_preset(preset_id: str, request: Request) -> dict[str, Any]:
    store, _step_store = _ensure_automation_stores(request)
    try:
        return store.delete_preset(preset_id)
    except PresetNotFoundError as exc:
        raise ApiError(404, "PRESET_NOT_FOUND", str(exc)) from exc


@router.post("/presets/{preset_id}/default", summary="设为默认流程预设（唯一默认）")
def set_default_flow_preset(preset_id: str, request: Request) -> dict[str, Any]:
    store, _step_store = _ensure_automation_stores(request)
    try:
        return store.set_default(preset_id)
    except PresetNotFoundError as exc:
        raise ApiError(404, "PRESET_NOT_FOUND", str(exc)) from exc


# ---------------------------------------------------------------------------
# 步骤配置（task-133）：`data_dir/step_configs.json`（见 `automation/step_configs.py`）
# ---------------------------------------------------------------------------
@router.get("/step-configs", summary="步骤配置列表（tag 组合 v2）+ 每组合默认 + 7 套内置默认提示词 + tag_combos")
def list_step_configs(request: Request) -> dict[str, Any]:
    store, step_store = _ensure_automation_stores(request)
    items = step_store.list_items()
    detector = getattr(request.app.state, "detector", None)
    return {
        "items": items,
        "total": len(items),
        "defaults": step_store.defaults(),
        "default_prompts": step_store.default_prompts(),
        "tag_combos": tag_combos(_local_availability(detector, _get_ocr_engine())),
    }


@router.post("/step-configs", status_code=201, summary="新建步骤配置（宽松保存；运行时严格校验）")
def create_step_config(payload: StepConfigCreateIn, request: Request) -> dict[str, Any]:
    _preset_store, store = _ensure_automation_stores(request)
    try:
        return store.create(payload.model_dump())
    except StepConfigValidationError as exc:
        raise ApiError(422, "STEP_CONFIG_INVALID", str(exc)) from exc


@router.put("/step-configs/{config_id}", summary="更新步骤配置（部分字段；tags 可改，默认归属/引用自动处理）")
def update_step_config(
    config_id: str, payload: StepConfigUpdateIn, request: Request
) -> dict[str, Any]:
    _preset_store, store = _ensure_automation_stores(request)
    try:
        return store.update(config_id, payload.model_dump(exclude_unset=True))
    except StepConfigNotFoundError as exc:
        raise ApiError(404, "STEP_CONFIG_NOT_FOUND", str(exc)) from exc
    except StepConfigValidationError as exc:
        raise ApiError(422, "STEP_CONFIG_INVALID", str(exc)) from exc


@router.delete("/step-configs/{config_id}", summary="删除步骤配置（删默认时该组合默认改为剩余第一条或 null；预设回退 snapshot）")
def delete_step_config(config_id: str, request: Request) -> dict[str, Any]:
    _preset_store, store = _ensure_automation_stores(request)
    try:
        return store.delete(config_id)
    except StepConfigNotFoundError as exc:
        raise ApiError(404, "STEP_CONFIG_NOT_FOUND", str(exc)) from exc


@router.post("/step-configs/{config_id}/default", summary="设为该组合（tag 签名）的默认配置（只改该组合的默认）")
def set_default_step_config(config_id: str, request: Request) -> dict[str, Any]:
    _preset_store, store = _ensure_automation_stores(request)
    try:
        return store.set_default(config_id)
    except StepConfigNotFoundError as exc:
        raise ApiError(404, "STEP_CONFIG_NOT_FOUND", str(exc)) from exc


# ---------------------------------------------------------------------------
# task-311：提示词库（prompt profiles）+ 提示词拼接预览（preview）
#   GET/POST /automation/prompt-profiles；PUT/DELETE /automation/prompt-profiles/{id}；
#   POST /automation/prompt-profiles/{id}/copy|restore；
#   POST /automation/prompt-preview（runtime 与 preview 共用 `compose_prompt` / user builder）
# ---------------------------------------------------------------------------
class PromptProfileUpdateIn(BaseModel):
    """提示词库写入（部分字段）：`schema` 用 alias 接收，Pydantic 字段名避开 BaseModel.schema。"""

    model_config = ConfigDict(populate_by_name=True)

    name: str | None = Field(default=None, max_length=80)
    base: str | None = Field(default=None, max_length=MAX_PROMPT_LENGTH)
    schema_text: str | None = Field(default=None, alias="schema", max_length=MAX_PROMPT_LENGTH)
    tasks: dict[str, str] | None = None
    contracts: dict[str, str] | None = None


class PromptProfileCreateIn(PromptProfileUpdateIn):
    name: str | None = Field(default=None, max_length=80)


class PromptProfileCopyIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)


def _profile_changes(payload: PromptProfileUpdateIn) -> dict[str, Any]:
    changes = payload.model_dump(exclude_unset=True)
    if "schema_text" in changes:
        changes["schema"] = changes.pop("schema_text")
    return changes


@router.get(
    "/prompt-profiles",
    summary="提示词库：profile 列表（物化内容）+ 变量 + 内置库（base/schema/tasks/contracts）",
)
def list_prompt_profiles(request: Request) -> dict[str, Any]:
    store = _prompt_profiles(request)
    items = store.list_items()
    return {
        "items": items,
        "total": len(items),
        "default_id": store.default_id(),
        "variables": [dict(item) for item in VARIABLES],
        "prompt_library": prompt_library(),
    }


@router.post("/prompt-profiles", status_code=201, summary="新建提示词配置（复制内置默认，可带初始内容）")
def create_prompt_profile(payload: PromptProfileCreateIn, request: Request) -> dict[str, Any]:
    store = _prompt_profiles(request)
    try:
        return store.create(_profile_changes(payload))
    except PromptProfileValidationError as exc:
        raise ApiError(422, "PROMPT_PROFILE_INVALID", str(exc)) from exc


@router.put(
    "/prompt-profiles/{profile_id}",
    summary="更新提示词配置（部分字段；pp_default 可覆盖；空串=回退内置默认）",
)
def update_prompt_profile(
    profile_id: str, payload: PromptProfileUpdateIn, request: Request
) -> dict[str, Any]:
    store = _prompt_profiles(request)
    try:
        return store.update(profile_id, _profile_changes(payload))
    except PromptProfileNotFoundError as exc:
        raise ApiError(404, "PROMPT_PROFILE_NOT_FOUND", str(exc)) from exc
    except PromptProfileValidationError as exc:
        raise ApiError(422, "PROMPT_PROFILE_INVALID", str(exc)) from exc


@router.delete("/prompt-profiles/{profile_id}", summary="删除自定义提示词配置（pp_default 不可删；用 restore）")
def delete_prompt_profile(profile_id: str, request: Request) -> dict[str, Any]:
    store = _prompt_profiles(request)
    try:
        return store.delete(profile_id)
    except PromptProfileNotFoundError as exc:
        raise ApiError(404, "PROMPT_PROFILE_NOT_FOUND", str(exc)) from exc
    except PromptProfileDefaultError as exc:
        raise ApiError(422, "PROMPT_PROFILE_DEFAULT", str(exc)) from exc


@router.post("/prompt-profiles/{profile_id}/copy", status_code=201, summary="复制提示词配置（新 id）")
def copy_prompt_profile(
    profile_id: str, request: Request, payload: PromptProfileCopyIn | None = None
) -> dict[str, Any]:
    store = _prompt_profiles(request)
    try:
        return store.copy(profile_id, payload.name if payload is not None else None)
    except PromptProfileNotFoundError as exc:
        raise ApiError(404, "PROMPT_PROFILE_NOT_FOUND", str(exc)) from exc
    except PromptProfileValidationError as exc:
        raise ApiError(422, "PROMPT_PROFILE_INVALID", str(exc)) from exc


@router.post("/prompt-profiles/{profile_id}/restore", summary="恢复默认（pp_default 清覆盖；自定义回内置内容）")
def restore_prompt_profile(profile_id: str, request: Request) -> dict[str, Any]:
    store = _prompt_profiles(request)
    try:
        return store.restore(profile_id)
    except PromptProfileNotFoundError as exc:
        raise ApiError(404, "PROMPT_PROFILE_NOT_FOUND", str(exc)) from exc


# -- preview -----------------------------------------------------------------
class PromptPreviewIn(BaseModel):
    """`POST /automation/prompt-preview`：用「当前选择的流程/步骤 + 检查项 + 提示词库/草稿」组合出实际 prompt。

    与 runtime 共用 `compose_prompt` 与各 user builder；只读、不写库、不调用 LLM。
    """

    project_id: str | None = Field(default=None, max_length=64)
    preset_id: str | None = Field(default=None, max_length=64)
    steps: list[StepIn] | None = None
    stages: StagesIn | None = None
    checks: TranslateChecksIn | None = None
    translate_checks: TranslateChecksIn | None = None
    translate_check: bool = False
    reorder_boxes: bool = False
    auto_skip_redundant: bool = True
    force_checks: bool = False
    #: 接受 bool（false=fill / true=overwrite）或 "fill"/"overwrite"
    overwrite: bool | str = "fill"
    target_language: str | None = Field(default=None, max_length=64)
    file_ids: list[str] | None = None
    prompt_profile_id: str | None = Field(default=None, max_length=64)
    prompt_overrides: PromptOverridesIn | None = None
    sample: dict[str, Any] | None = None
    draft_overrides: dict[str, Any] | None = None
    #: task-48：术语库预览（嵌套写法，优先）；也接受扁平 glossary_* 字段
    glossary: GlossaryOptionsIn | None = None
    glossary_mode: str | None = Field(default=None, max_length=20)
    glossary_review_mode: str | None = Field(default=None, max_length=20)
    glossary_include_pending_candidates: bool | None = None
    glossary_max_entries: int | None = None


_PREVIEW_LABELS: dict[str, str] = {
    "mark": "框选",
    "ocr": "识别文本",
    "translate": "自动翻译",
    "mark+ocr": "框选 + OCR",
    "mark+translate": "框选 + 翻译",
    "ocr+translate": "OCR + 翻译",
    "mark+ocr+translate": "框选 + OCR + 翻译",
}

_PREVIEW_SYNTHETIC_SOURCES: list[dict[str, Any]] = [
    {
        "i": 0,
        "bbox": [0.72, 0.10, 0.90, 0.25],
        "position": "IN",
        "direction": "vertical",
        "text": "おはようございます",
        "translation": "",
        "locked": False,
    },
    {
        "i": 1,
        "bbox": [0.08, 0.72, 0.34, 0.86],
        "position": "OUT",
        "direction": "horizontal",
        "text": "ドン!!",
        "translation": "",
        "locked": False,
    },
]

#: task-48：无项目/术语库不可用时预览用的示例术语（1 已审核 + 1 候选；source="sample"）
_PREVIEW_GLOSSARY_SAMPLE_APPROVED: list[dict[str, Any]] = [
    {
        "source": "マリーン",
        "target": "玛琳",
        "aliases": ["マリン"],
        "category": "character",
        "gender": "female",
        "origin": "sample",
    }
]
_PREVIEW_GLOSSARY_SAMPLE_PENDING: list[dict[str, Any]] = [
    {
        "id": "sample_1",
        "source": "お兄ちゃん",
        "target": "哥哥",
        "category": "address",
        "relations": [
            {"speaker": "マリーン", "addressee": "タカシ", "kind": "kinship", "formality": "casual"}
        ],
        "origin": "llm",
    }
]


def _preview_overwrite(value: Any) -> str:
    if isinstance(value, bool):
        return "overwrite" if value else "fill"
    text = str(value or "fill").strip().lower()
    return "overwrite" if text in {"overwrite", "true", "1"} else "fill"


def _preview_kind(tags: list[str], tool: str) -> str:
    tagset = set(tags)
    if tagset == {"mark"}:
        return "mark"
    if tagset == {"ocr"}:
        return "ocr"
    if tagset == {"translate"}:
        return "translate_text" if tool == "text_llm" else "translate_vision"
    if tagset == {"mark", "ocr"}:
        return "mark"
    if tagset == {"mark", "translate"}:
        return "mark_translate"
    if tagset == {"ocr", "translate"}:
        return "extract_translate"
    if tagset == {"mark", "ocr", "translate"}:
        return "mark_ocr_translate"
    raise ApiError(422, "AUTOMATION_TAGS_INVALID", f"无法为 tags={sorted(tagset)} 选择提示词")


def _preview_parse_sources(raw_sources: Any) -> list[dict[str, Any]]:
    """样例框 → 提示词/预览用结构（bbox 4 浮点规范成 8 浮点；缺字段给安全缺省）。"""
    out: list[dict[str, Any]] = []
    if not isinstance(raw_sources, list):
        return out
    for index, item in enumerate(raw_sources):
        if not isinstance(item, dict):
            continue
        bbox = item.get("bbox")
        verts: list[float] | None = None
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            try:
                verts = [float(v) for v in bbox]
            except (TypeError, ValueError):
                verts = None
        elif isinstance(item.get("vertices"), (list, tuple)) and len(item["vertices"]) == 8:
            try:
                verts = [float(v) for v in item["vertices"]][:4]
            except (TypeError, ValueError):
                verts = None
        rect = _bbox_to_rect(verts) if verts else None
        if rect is None:
            rect = _bbox_to_rect([0.0, 0.0, 0.02, 0.02]) or [0.0] * 8
        raw_pos = item.get("position", item.get("position_type", 1))
        position_type = _parse_position(raw_pos)
        if position_type is None:
            position_type = _position_type(raw_pos)
        raw_dir = item.get("direction", item.get("text_direction"))
        if raw_dir in (None, "", "auto"):
            text_direction = None
        elif str(raw_dir).strip().lower() in {"vertical", "v", "竖排"}:
            text_direction = "vertical"
        elif str(raw_dir).strip().lower() in {"horizontal", "h", "横排"}:
            text_direction = "horizontal"
        else:
            text_direction = None
        text = item.get("text", item.get("content", ""))
        translation = item.get("translation", "")
        out.append(
            {
                "i": index,
                "vertices": rect,
                "content": "" if text is None else str(text),
                "translation": "" if translation is None else str(translation),
                "position_type": int(position_type),
                "text_direction": text_direction,
                "locked": bool(item.get("locked", False)),
            }
        )
    return out


def _preview_project_sample(
    db: Database, pid: str, fids: list[str], target_language: str | None
) -> dict[str, Any]:
    """从项目第一页（或所选范围第一页）取样例：页面上下文 + 现有框/原文/译文。"""
    rows: list[dict[str, Any]] = []
    page = 1
    page_count = 1
    width: int | None = None
    height: int | None = None
    if fids:
        placeholders = ", ".join("?" for _ in fids)
        file_rows = db.query_all(
            f"SELECT fid, name FROM file WHERE fid IN ({placeholders}) ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",  # noqa: S608 - 占位符
            tuple(fids),
        )
        file_rows = list(file_rows)
        page_count = max(1, len(file_rows))
        if file_rows:
            first_fid = str(file_rows[0]["fid"])
            info = db.query_one(
                "SELECT io.width AS width, io.height AS height FROM file f "
                "LEFT JOIN image_object io ON io.sha256 = f.sha256 WHERE f.fid = ?",
                (first_fid,),
            )
            if info is not None:
                width = int(info["width"]) if info["width"] is not None else None
                height = int(info["height"]) if info["height"] is not None else None
            src_rows = db.query_all(
                "SELECT s.slid, s.rank, s.vertices_json, s.content, s.position_type, s.text_direction, "
                "s.box_source, s.machine, t.tlid AS tlid, t.content AS t_content, t.proofread_content AS t_proofread "
                "FROM source s LEFT JOIN translation t ON t.slid = s.slid AND t.target_language = ? "
                "WHERE s.fid = ? ORDER BY s.rank LIMIT 60",
                (target_language, first_fid),
            )
            for r in src_rows:
                verts = _safe_vertices(r["vertices_json"])
                if len(verts) == 8:
                    bbox = [verts[0], verts[1], verts[4], verts[5]]
                else:
                    bbox = [0.0, 0.0, 0.02, 0.02]
                rows.append(
                    {
                        "bbox": bbox,
                        "position": "IN" if int(r["position_type"] or 1) == 1 else "OUT",
                        "direction": r["text_direction"] or "auto",
                        "text": str(r["content"] or ""),
                        "translation": (
                            str(r["t_content"] or "") if r["tlid"] is not None else ""
                        )
                        or (
                            str(r["t_proofread"] or "") if r["tlid"] is not None else ""
                        ),
                        "locked": bool(
                            str(r["box_source"] or "") == "manual"
                            or int(r["machine"] or 0) == 0
                        ),
                    }
                )
    return {
        "page": page,
        "page_count": page_count,
        "image": {"width": width, "height": height},
        "reading_direction": "rtl",
        "sources": rows,
    }


def _preview_resolve_checks(
    payload: PromptPreviewIn,
    *,
    translate_tool: str | None,
    translate_tags: list[str] | None,
    step_checks: dict[str, str] | None,
    embedded: bool,
) -> tuple[dict[str, bool], bool, bool]:
    """返回 `(requested_checks, auto_skip_allowed, text_disabled)`；与 runtime 解析规则一致。"""
    explicit = payload.translate_checks if payload.translate_checks is not None else payload.checks
    if embedded:
        requested = {"source": False, "boxes": False, "order": False}
    else:
        requested, _from_new = resolve_translate_checks(
            explicit=explicit,
            step_checks=step_checks,
            legacy_translate_check=bool(payload.translate_check),
            legacy_reorder_boxes=bool(payload.reorder_boxes),
        )
    text_disabled = False
    if translate_tool == "text_llm":
        text_disabled = any(requested.values())
        requested = {"source": False, "boxes": False, "order": False}
    forced = checks_forced_on(step_checks)
    auto_skip_on = bool(payload.auto_skip_redundant) and not bool(payload.force_checks)
    return requested, auto_skip_on, text_disabled


def _preview_skipped_note(
    *, source_skip: bool, boxes_skip: bool, partial: list[str], text_disabled: bool,
    auto_skip_allowed: bool, has_producer: bool,
) -> list[str]:
    notes: list[str] = []
    if text_disabled:
        notes.append("文字翻译不使用图片：核对原文 / 修正框选 / 重排已禁用（不调用检查）。")
    if source_skip or boxes_skip:
        flags = []
        if source_skip:
            flags.append("核对原文")
        if boxes_skip:
            flags.append("修正框选")
        notes.append(
            "全量 LLM：本轮上游 LLM 已产出框/原文的页将自动跳过「"
            + "」「".join(flags)
            + "」；重排与翻译照常。"
        )
    if partial:
        notes.append(
            "全量 LLM：部分页将自动跳过「"
            + "」「".join(partial)
            + "」；已有旧框/未由本轮上游产出的页仍会检查；重排与翻译照常。"
        )
    if not auto_skip_allowed and has_producer and not text_disabled:
        notes.append("已关闭自动跳过（仍要检查）：本轮上游 LLM 产出的页仍会执行核对/修正。")
    return notes


@router.post(
    "/prompt-preview",
    summary="提示词拼接预览：按当前流程/步骤/检查项/提示词库（可带未保存草稿）组合出实际 system/user（与 runtime 同一 composer）",
)
def preview_automation_prompt(payload: PromptPreviewIn, request: Request) -> dict[str, Any]:
    db: Database = request.app.state.db
    preset_store, step_store = _ensure_automation_stores(request)
    profile_store = _prompt_profiles(request)

    # ---- 项目 / 样例 -------------------------------------------------------
    project: Any = None
    pid: str | None = None
    files: list[dict[str, str]] = []
    if payload.project_id:
        project = require_project(db, payload.project_id)
        pid = str(project["pid"])
        if payload.file_ids is not None:
            for fid in payload.file_ids:
                row = db.query_one("SELECT fid, name, type, pid FROM file WHERE fid = ?", (fid,))
                if row is None:
                    continue
                if str(row["pid"]) != pid:
                    raise ApiError(422, "AUTOMATION_FILE_NOT_IN_PROJECT", f"文件不属于该项目：{fid}", file_id=fid)
                files.append({"fid": str(row["fid"]), "name": str(row["name"] or "")})
        else:
            rows = db.query_all(
                "SELECT fid, name FROM file WHERE pid = ? AND type = ? "
                "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
                (pid, FILE_TYPE_IMAGE),
            )
            files = [{"fid": str(r["fid"]), "name": str(r["name"] or "")} for r in rows]

    sample_in = payload.sample if isinstance(payload.sample, dict) else {}
    source_language = (
        str(project["source_language"] or "").strip()
        if project is not None
        else str(sample_in.get("source_language") or "ja")
    ) or None
    # 目标语言：请求顶层 > sample > 项目默认
    raw_target = payload.target_language or sample_in.get("target_language")
    target_language: str | None = None
    if project is not None:
        langs = _project_langs(db, pid or "")
        if raw_target:
            target_language = _resolve_lang(pid or "", langs, str(raw_target)) or str(raw_target)
        elif langs:
            target_language = langs[0]
    if not target_language:
        target_language = str(raw_target) if raw_target else "zh-CN"
    sample_boxes_from_sample = "sources" in sample_in
    if sample_boxes_from_sample:
        resolved_sources = _preview_parse_sources(sample_in.get("sources"))
        page = int(sample_in.get("page") or 1)
        page_count = int(sample_in.get("page_count") or (len(files) if files else 1))
        image = sample_in.get("image") if isinstance(sample_in.get("image"), dict) else {"width": None, "height": None}
        reading_direction = str(sample_in.get("reading_direction") or "rtl")
        sample_origin = "sample"
    elif project is not None and pid:
        base_sample = _preview_project_sample(db, pid, [f["fid"] for f in files], target_language)
        resolved_sources = _preview_parse_sources(base_sample["sources"])
        page = int(sample_in.get("page") or base_sample["page"])
        page_count = int(sample_in.get("page_count") or base_sample["page_count"])
        image = sample_in.get("image") if isinstance(sample_in.get("image"), dict) else base_sample["image"]
        reading_direction = str(sample_in.get("reading_direction") or base_sample["reading_direction"])
        sample_origin = "project"
    else:
        resolved_sources = _preview_parse_sources(_PREVIEW_SYNTHETIC_SOURCES)
        page = int(sample_in.get("page") or 1)
        page_count = int(sample_in.get("page_count") or 1)
        image = sample_in.get("image") if isinstance(sample_in.get("image"), dict) else {"width": 1600, "height": 2400}
        reading_direction = str(sample_in.get("reading_direction") or "rtl")
        sample_origin = "synthetic"
    width = image.get("width") if isinstance(image, dict) else None
    height = image.get("height") if isinstance(image, dict) else None
    page_ctx = _build_page_context(
        page=page,
        page_count=page_count,
        width=int(width) if isinstance(width, (int, float)) and not isinstance(width, bool) else None,
        height=int(height) if isinstance(height, (int, float)) and not isinstance(height, bool) else None,
        source_language=source_language,
        target_language=target_language,
        reading_direction=reading_direction,
    )
    variables = _prompt_variables(
        target_language=target_language,
        source_language=source_language,
        page=page,
        page_count=page_count,
        reading_direction=reading_direction,
        width=page_ctx["image"]["width"],
        height=page_ctx["image"]["height"],
    )

    # ---- 步骤解析（不校验模型/本地工具可用性；宽松展示） --------------------
    raw_steps: list[dict[str, Any]]
    preset_id = str(payload.preset_id or "").strip() or None
    preset_resolved: dict[str, Any] | None = None
    preset_options: dict[str, Any] = {}
    if payload.steps is not None:
        if len(payload.steps) == 0:
            raise ApiError(422, "AUTOMATION_NO_STAGES", "steps 不能为空")
        raw_steps = [s.model_dump() for s in payload.steps]
    elif payload.stages is not None:
        raw_steps = convert_stages_to_steps(payload.stages, step_store.get_raw)
        if not raw_steps:
            raise ApiError(422, "AUTOMATION_NO_STAGES", "至少选择一个阶段或步骤")
    elif preset_id:
        try:
            preset_raw = preset_store.get_preset(preset_id)
        except PresetNotFoundError as exc:
            raise ApiError(404, "PRESET_NOT_FOUND", str(exc)) from exc
        configs = {c["id"]: c for c in step_store.all_raw()}
        preset_resolved = resolve_preset(preset_raw, configs)
        preset_options = preset_raw.get("options") if isinstance(preset_raw.get("options"), dict) else {}
        raw_steps = [s for s in (preset_resolved.get("steps") or []) if isinstance(s, dict)]
        if not raw_steps:
            raise ApiError(422, "AUTOMATION_NO_STAGES", "流程预设里没有可执行步骤")
    else:
        raise ApiError(422, "AUTOMATION_NO_STAGES", "预览需要提供 steps / stages / preset_id 之一")

    top_profile_id = str(payload.prompt_profile_id or "").strip() or None
    top_overrides = (
        {"base": payload.prompt_overrides.base or "", "task": payload.prompt_overrides.task or ""}
        if payload.prompt_overrides is not None
        else {"base": "", "task": ""}
    )
    draft = payload.draft_overrides if isinstance(payload.draft_overrides, dict) else None
    warnings: list[str] = []

    resolved: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_steps):
        if not isinstance(raw, dict):
            raise ApiError(422, "AUTOMATION_STEP_INVALID", f"第 {index + 1} 个步骤必须是对象", step=index)
        cfg: dict[str, Any] | None = None
        config_id = str(raw.get("config_id") or "").strip() or None
        if config_id:
            found = step_store.get_raw(config_id)
            if isinstance(found, dict):
                cfg = found
        src = cfg if cfg is not None else raw
        raw_tags = src.get("tags")
        if raw_tags is None:
            raise ApiError(
                422,
                "AUTOMATION_TAGS_INVALID",
                f"第 {index + 1} 步缺少 tags（或提供可命中的 config_id）",
                step=index,
            )
        try:
            tags = canonical_tags(raw_tags)
        except ValueError as exc:
            raise ApiError(422, "AUTOMATION_TAGS_INVALID", f"第 {index + 1} 步 tags 不合法：{exc}", step=index) from exc
        try:
            tool = resolve_step_tool(tags, src.get("tool"))
        except ValueError as exc:
            raise ApiError(
                422, "AUTOMATION_TOOL_INVALID", f"第 {index + 1} 步（{'+'.join(tags)}）：{exc}", step=index, tags=tags
            ) from exc
        cfg_over = src.get("prompt_overrides") if isinstance(src.get("prompt_overrides"), dict) else {}
        fb_over = raw.get("prompt_overrides") if isinstance(raw.get("prompt_overrides"), dict) else {}
        raw_over = {
            "base": str(cfg_over.get("base") or fb_over.get("base") or ""),
            "task": str(cfg_over.get("task") or fb_over.get("task") or ""),
        }
        raw_checks = src.get("checks") if src.get("checks") is not None else raw.get("checks")
        step_checks: dict[str, str] | None = None
        if "translate" in tags and raw_checks is not None:
            try:
                step_checks = normalize_checks_spec(raw_checks)
            except ValueError as exc:
                raise ApiError(
                    422,
                    "AUTOMATION_CHECKS_INVALID",
                    f"第 {index + 1} 步 checks 不合法：{exc}",
                    step=index,
                    tags=tags,
                ) from exc
        raw_profile = src.get("prompt_profile_id") or raw.get("prompt_profile_id")
        explicit_profile = top_profile_id or (str(raw_profile).strip() if raw_profile else None)
        wanted_profile = explicit_profile or DEFAULT_PROFILE_ID
        eff_profile = profile_store.get_effective(wanted_profile)
        if eff_profile is None:
            raise ApiError(
                422,
                "AUTOMATION_PROMPT_PROFILE_NOT_FOUND",
                f"第 {index + 1} 步引用的提示词配置不存在：{wanted_profile}",
                step=index,
                tags=tags,
                profile_id=wanted_profile,
            )
        if draft:
            eff_profile, draft_warnings = apply_draft_overrides(eff_profile, draft)
            warnings.extend(draft_warnings)
        raw_prompt = src.get("prompt")
        raw_target = src.get("target_language")
        target = str(raw_target).strip() or None if "translate" in tags and raw_target is not None else None
        resolved.append(
            {
                "index": index,
                "tags": tags,
                "signature": "+".join(tags),
                "tool": tool,
                "kind": _preview_kind(tags, tool),
                "prompt": "" if raw_prompt is None else str(raw_prompt),
                "model": src.get("model") if isinstance(src.get("model"), dict) else None,
                "target_language": target,
                "profile_id": explicit_profile,
                "effective_profile_id": wanted_profile,
                "profile": eff_profile,
                "overrides": merge_prompt_overrides(raw_over, top_overrides),
                "checks": step_checks,
            }
        )

    translate_step = next((s for s in resolved if "translate" in s["tags"]), None)
    translate_tool = translate_step["tool"] if translate_step else None
    translate_tags = translate_step["tags"] if translate_step else None
    step_checks = translate_step["checks"] if translate_step else None
    embedded = bool(translate_step is not None and len(translate_tags or []) > 1)
    requested, auto_skip_allowed, text_disabled = _preview_resolve_checks(
        payload,
        translate_tool=translate_tool,
        translate_tags=translate_tags,
        step_checks=step_checks,
        embedded=embedded,
    )
    overwrite_mode = _preview_overwrite(payload.overwrite)

    # ---- task-48：术语库选项 / 术语表（与 runtime 同一解析/渲染；只读） ----------
    raw_glossary: Any = None
    if payload.glossary is not None:
        raw_glossary = payload.glossary
    elif any(
        value is not None
        for value in (
            payload.glossary_mode,
            payload.glossary_review_mode,
            payload.glossary_include_pending_candidates,
            payload.glossary_max_entries,
        )
    ):
        raw_glossary = {}
        if payload.glossary_mode is not None:
            raw_glossary["mode"] = payload.glossary_mode
        if payload.glossary_review_mode is not None:
            raw_glossary["review_mode"] = payload.glossary_review_mode
        if payload.glossary_include_pending_candidates is not None:
            raw_glossary["include_pending_candidates"] = payload.glossary_include_pending_candidates
        if payload.glossary_max_entries is not None:
            raw_glossary["max_entries"] = payload.glossary_max_entries
    elif isinstance(preset_options.get("glossary"), dict):
        raw_glossary = preset_options.get("glossary")
    try:
        glossary_plan = resolve_glossary_plan(
            raw_glossary,
            requested=raw_glossary is not None,
            translate_on=translate_step is not None,
            translate_tool=translate_tool,
        )
    except GlossaryOptionsError as exc:
        raise ApiError(422, exc.code, str(exc)) from exc

    glossary_notes: list[str] = []
    glossary_obj: RunGlossary | None = None
    glossary_source = "none"
    glossary_info: dict[str, Any] = {
        "enabled": False,
        "mode": glossary_plan.mode,
        "review_mode": glossary_plan.review_mode,
        "source": "none",
        "entries_count": 0,
        "approved": 0,
        "pending": 0,
        "revision": None,
        "max_entries": glossary_plan.max_entries,
        "include_pending_candidates": glossary_plan.include_pending_candidates,
        "sample": False,
        "available": None,
    }
    if glossary_plan.requested:
        glossary_info["requested_mode"] = glossary_plan.requested_mode
    if glossary_plan.downgraded:
        glossary_info["downgraded"] = glossary_plan.downgraded
    if glossary_plan.apply_on or glossary_plan.extract_on or glossary_plan.organize_on:
        if project is not None and pid:
            try:
                preview_texts = gather_page_texts(db, [item["fid"] for item in files])
            except Exception:  # noqa: BLE001
                preview_texts = []
            try:
                candidate = RunGlossary(
                    db=db,
                    project_id=pid,
                    target_language=target_language,
                    run_id="preview",
                    plan=glossary_plan,
                    page_texts=preview_texts,
                )
            except Exception as exc:  # noqa: BLE001 - 预览降级为示例
                candidate = None
                glossary_notes.append(f"读取术语库失败（{type(exc).__name__}）：{str(exc)[:120]}")
            if candidate is not None and candidate.available:
                glossary_obj = candidate
                glossary_source = "project"
                if candidate.counters.get("service_errors"):
                    glossary_notes.extend(candidate.warnings)
            elif candidate is not None:
                glossary_notes.extend(candidate.warnings)
        if glossary_obj is None:
            glossary_obj = RunGlossary.from_records(
                plan=glossary_plan,
                approved=_PREVIEW_GLOSSARY_SAMPLE_APPROVED,
                pending=_PREVIEW_GLOSSARY_SAMPLE_PENDING if glossary_plan.include_pending_candidates else [],
            )
            glossary_source = "sample"
            glossary_notes.append("示例术语（未连接项目术语库）：预览用，实际运行时注入项目生效术语")
        snap = glossary_obj.snapshot()
        glossary_info = {
            "enabled": True,
            "mode": glossary_plan.mode,
            "review_mode": glossary_plan.review_mode,
            "requested_mode": glossary_plan.requested_mode,
            "downgraded": glossary_plan.downgraded,
            "source": glossary_source,
            "entries_count": glossary_obj.count()
            if (glossary_plan.apply_on or glossary_plan.organize_on)
            else 0,
            "approved": int(snap.get("approved_injected", 0) or 0),
            "pending": int(snap.get("pending_injected", 0) or 0),
            "revision": snap.get("revision"),
            "max_entries": glossary_plan.max_entries,
            "include_pending_candidates": glossary_plan.include_pending_candidates,
            "sample": glossary_source == "sample",
            "available": bool(snap.get("available", True)),
            "truncated_entries": int(snap.get("truncated_entries", 0) or 0),
        }
        if glossary_plan.downgraded == "text_llm":
            glossary_notes.append("文字翻译不使用图片：术语库仅应用已审核术语，不摘录新词（extract_apply → apply）")
        if glossary_plan.organize_on:
            glossary_notes.append(
                "仅整理术语库（不翻译）：实际运行使用专用整理提示词，不执行翻译、不写译文；"
                "整理结果只进入候选审核箱，必须人工确认审核。下方提示词为翻译预览，不会在仅整理模式执行"
            )
        if glossary_plan.extract_on:
            if glossary_plan.review_mode == "auto":
                glossary_notes.append(
                    "自动审核：新摘录术语自动合并采纳（已审核/locked/人工条目冲突不覆盖，只记冲突）；本页新词从下一页起生效"
                )
            else:
                glossary_notes.append(
                    "等待审核：新摘录术语只进候选箱；本 run 只使用已审核术语与历史待审候选；审核采纳后用术语纠错端点替换既有译文"
                )
        one_shot = any(
            step["kind"] in ("mark_translate", "mark_ocr_translate", "extract_translate")
            for step in resolved
        )
        if one_shot and glossary_plan.extract_on:
            glossary_notes.append(
                "一次调用同时出译文与术语：本页新摘录术语不作用于本页，从下一页起生效（跨页仅前向一致）；强一致建议两段式预设"
            )
    glossary_text = (
        glossary_obj.render()
        if (glossary_obj is not None and (glossary_plan.apply_on or glossary_plan.organize_on))
        else NO_GLOSSARY_TEXT
    )
    glossary_count = (
        glossary_obj.count()
        if (glossary_obj is not None and (glossary_plan.apply_on or glossary_plan.organize_on))
        else 0
    )

    # ---- 全量 LLM / 自动跳过预测（与 runtime 同一 provenance 规则） -----------
    mark_ocr_llm = any(
        s["tool"] == "llm" and {"mark", "ocr"}.issubset(set(s["tags"])) for s in resolved
    )
    mark_only_llm = any(s["tool"] == "llm" and s["tags"] == ["mark"] for s in resolved)
    ocr_only_llm = any(
        s["tool"] == "llm"
        and "ocr" in s["tags"]
        and "mark" not in s["tags"]
        and "translate" not in s["tags"]
        for s in resolved
    )
    any_mark_llm = mark_ocr_llm or mark_only_llm or any(
        s["tool"] == "llm" and "mark" in s["tags"] for s in resolved
    )
    box_producer = bool(any_mark_llm)
    source_producer = bool(mark_ocr_llm or ocr_only_llm)
    vision_translate = bool(translate_step is not None and translate_tool == "vision_llm")
    full_llm = bool((mark_ocr_llm and vision_translate) or any(
        s["tool"] == "llm" and set(s["tags"]) == {"mark", "ocr", "translate"} for s in resolved
    ))
    in_scope = [f["fid"] for f in files]
    provenance: dict[str, set[str]] = {"source": set(), "boxes": set()}
    pages_known = bool(project is not None and in_scope)
    if pages_known:
        empty_pages: set[str] = set()
        pages_with_empty_content: set[str] = set()
        placeholders = ", ".join("?" for _ in in_scope)
        total_map = {
            str(r["fid"]): int(r["c"] or 0)
            for r in db.query_all(
                f"SELECT fid, COUNT(*) AS c FROM source WHERE fid IN ({placeholders}) GROUP BY fid",  # noqa: S608
                tuple(in_scope),
            )
        }
        empty_content_ids = [
            str(r["fid"])
            for r in db.query_all(
                f"SELECT DISTINCT fid FROM source WHERE fid IN ({placeholders}) AND TRIM(COALESCE(content, '')) = ''",  # noqa: S608
                tuple(in_scope),
            )
        ]
        pages_with_empty_content = set(empty_content_ids)
        for fid in in_scope:
            if total_map.get(fid, 0) == 0:
                empty_pages.add(fid)
        if overwrite_mode == "overwrite":
            if box_producer:
                provenance["boxes"] = set(in_scope)
            if source_producer:
                provenance["source"] = set(in_scope)
        else:
            if box_producer:
                provenance["boxes"] = set(empty_pages)
            if mark_ocr_llm:
                provenance["source"] |= empty_pages
            if ocr_only_llm:
                provenance["source"] |= set(in_scope) - {
                    fid for fid in in_scope if total_map.get(fid, 0) > 0 and fid not in pages_with_empty_content
                }
    else:
        # 无项目/无页数据：overwrite=true 时所有页都会被 LLM 重跑；fill 无法判定 → 保守不预测全跳过
        if overwrite_mode == "overwrite":
            if box_producer:
                provenance["boxes"] = {"*"}
            if source_producer:
                provenance["source"] = {"*"}

    forced = checks_forced_on(step_checks)
    skip_source = bool(
        requested.get("source")
        and auto_skip_allowed
        and not forced.get("source", False)
        and source_producer
        and (
            (pages_known and provenance["source"] == set(in_scope) and bool(in_scope))
            or (not pages_known and "*" in provenance["source"])
        )
    )
    skip_boxes = bool(
        requested.get("boxes")
        and auto_skip_allowed
        and not forced.get("boxes", False)
        and box_producer
        and (
            (pages_known and provenance["boxes"] == set(in_scope) and bool(in_scope))
            or (not pages_known and "*" in provenance["boxes"])
        )
    )
    partial: list[str] = []
    if pages_known and in_scope and auto_skip_allowed:
        for flag, label, producer in (
            ("source", "核对原文", source_producer),
            ("boxes", "修正框选", box_producer),
        ):
            if not requested.get(flag) or not producer or forced.get(flag, False):
                continue
            skipped_pages = provenance[flag] & set(in_scope)
            if skipped_pages and skipped_pages != set(in_scope):
                partial.append(label)
    preview_checks = {
        "source": bool(requested.get("source")) and not skip_source,
        "boxes": bool(requested.get("boxes")) and not skip_boxes,
        "order": bool(requested.get("order")),
    }
    skipped_blocks: list[dict[str, str]] = []
    if skip_source:
        skipped_blocks.append(
            {"id": "task:task_check_source", "reason": "全量 LLM：本轮上游 LLM 已产出原文 → 自动跳过核对原文"}
        )
    if skip_boxes:
        skipped_blocks.append(
            {"id": "task:task_check_boxes", "reason": "全量 LLM：本轮上游 LLM 已产出框 → 自动跳过修正框选"}
        )
    if text_disabled:
        for key, label in (
            ("source", "核对原文"),
            ("boxes", "修正框选"),
            ("order", "重排框顺序"),
        ):
            if requested is not None and (
                (key == "order" and payload.reorder_boxes)
                or (key != "order" and (payload.translate_check or payload.checks is not None or payload.translate_checks is not None))
            ):
                skipped_blocks.append(
                    {"id": f"task:task_{'reorder' if key == 'order' else 'check_' + key}", "reason": f"文字翻译不使用图片：{label}已禁用"}
                )
    skipped_notes = _preview_skipped_note(
        source_skip=skip_source,
        boxes_skip=skip_boxes,
        partial=partial,
        text_disabled=text_disabled,
        auto_skip_allowed=auto_skip_allowed,
        has_producer=bool(box_producer or source_producer),
    )
    if (
        not pages_known
        and overwrite_mode == "fill"
        and not text_disabled
        and (requested.get("source") or requested.get("boxes"))
    ):
        skipped_notes.append(
            "未提供项目/样例页数据：fill 下「已有旧框的页仍会检查」无法预测，按保守口径展示检查块；实际运行时逐页判定。"
        )

    # ---- 逐步骤组合 system/user（与 runtime 同一 composer / user builder） ----
    def _boxes_payload(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "vertices": src["vertices"],
                "content": src["content"],
                "translation": src["translation"],
                "position_type": src["position_type"],
                "text_direction": src["text_direction"],
                "locked": src["locked"],
            }
            for src in sources
        ]

    stages_out: list[dict[str, Any]] = []
    composed_parts: list[str] = []
    for pos, step in enumerate(resolved, start=1):
        tags = step["tags"]
        sig = step["signature"]
        kind = step["kind"]
        tool = step["tool"]
        step_checks_flags = {
            "source": bool(preview_checks["source"]) if kind == "translate_vision" else False,
            "boxes": bool(preview_checks["boxes"]) if kind == "translate_vision" else False,
            "order": bool(preview_checks["order"]) if kind == "translate_vision" else False,
        }
        # task-48：术语库块只用于翻译类 kind；text_llm 只 apply（extract 已在计划里降级）；本地步无提示词
        stage_glossary_flags: dict[str, Any] | None = None
        if kind in TRANSLATE_KINDS and glossary_plan.apply_on:
            stage_glossary_flags = {
                "apply": True,
                "extract": bool(glossary_plan.extract_on and kind in GLOSSARY_EXTRACT_KINDS),
                "mode": glossary_plan.mode,
            }
        stage_glossary_info = {
            "apply": bool(stage_glossary_flags and stage_glossary_flags.get("apply")),
            "extract": bool(stage_glossary_flags and stage_glossary_flags.get("extract")),
        }
        base_label = _PREVIEW_LABELS.get(sig, sig)
        if tool == "local":
            label = f"{base_label}（本地）"
            stage_entry = {
                "step": sig,
                "label": label,
                "tags": list(tags),
                "tool": tool,
                "model": None,
                "system_prompt": "",
                "user_prompt": "",
                "blocks": [],
                "local": True,
                "note": "本地执行，不调用 LLM，无提示词。",
                "skipped_blocks": [],
                "glossary": stage_glossary_info,
            }
            stages_out.append(stage_entry)
            composed_parts.append(f"===== 步骤 {pos}/{len(resolved)} · {label}（本地，无提示词）=====\n（本地执行，不调用 LLM）")
            continue
        lang_used = step["target_language"] or target_language
        if step["target_language"] and project is not None:
            lang_used = _resolve_lang(pid or "", _project_langs(db, pid or ""), step["target_language"]) or step["target_language"]
        stage_variables = dict(variables)
        if stage_glossary_flags:
            stage_variables["glossary"] = glossary_text
            stage_variables["glossary_count"] = str(glossary_count)
        result = compose_prompt(
            kind=kind,
            checks=step_checks_flags,
            custom=step["prompt"],
            profile=step["profile"],
            overrides=step["overrides"],
            variables=stage_variables,
            glossary=stage_glossary_flags,
        )
        warnings.extend(result["warnings"])
        system_prompt = result["system_prompt"]
        payload_boxes = _boxes_payload(resolved_sources)
        if kind == "mark":
            user_prompt = MARK_USER
        elif kind == "ocr":
            user_prompt = _extract_prompt_user(payload_boxes)
        elif kind == "translate_text":
            user_prompt = _translate_prompt_user(
                [{"text": src["content"]} for src in resolved_sources], lang_used
            )
        elif kind == "translate_vision":
            if any(step_checks_flags.values()):
                user_prompt = _vision_structured_prompt_user(
                    payload_boxes, lang_used, checks=step_checks_flags, page_ctx=page_ctx
                )
            else:
                user_prompt = _translate_vision_prompt_user(payload_boxes, lang_used)
        elif kind == "mark_translate":
            user_prompt = _mark_translate_prompt_user(lang_used)
        elif kind == "mark_ocr_translate":
            user_prompt = _mark_ocr_translate_prompt_user(lang_used)
        elif kind == "extract_translate":
            user_prompt = _extract_translate_prompt_user(payload_boxes, lang_used)
        else:  # pragma: no cover - _preview_kind 已穷举
            user_prompt = MARK_USER
        model_label = ""
        if isinstance(step.get("model"), dict) and step["model"].get("model"):
            model_label = f" · 模型 {step['model']['model']}"
        label = f"{base_label}（{'视觉 LLM' if tool == 'llm' else ('多模态翻译' if tool == 'vision_llm' else '文字翻译')}{model_label}）"
        stage_entry = {
            "step": sig,
            "label": label,
            "tags": list(tags),
            "tool": tool,
            "model": step.get("model"),
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "blocks": result["blocks"],
            "local": False,
            "note": "",
            "skipped_blocks": skipped_blocks if kind == "translate_vision" else [],
            "task_key": result["task_key"],
            "contract_key": result["contract_key"],
            "custom": bool(result["custom"]),
            "glossary": stage_glossary_info,
        }
        stages_out.append(stage_entry)
        composed_parts.append(
            f"===== 步骤 {pos}/{len(resolved)} · {label} =====\n"
            f"[system]\n{system_prompt}\n\n[user]\n{user_prompt}"
        )

    effective_profile_id = None
    for step in resolved:
        if step["tool"] != "local":
            effective_profile_id = step["effective_profile_id"]
            if "translate" in step["tags"]:
                break
    if effective_profile_id is None:
        effective_profile_id = DEFAULT_PROFILE_ID
    return {
        "stages": stages_out,
        "composed_text": "\n\n".join(composed_parts),
        "full_llm": full_llm,
        "checks": preview_checks,
        "requested_checks": requested,
        "auto_skipped": {"source": skip_source, "boxes": skip_boxes},
        "auto_skip_redundant": bool(payload.auto_skip_redundant),
        "force_checks": bool(payload.force_checks),
        "skipped_notes": skipped_notes,
        "prompt_profile_id": effective_profile_id,
        "preset_id": preset_id,
        "target_language": target_language,
        "source_language": source_language,
        "overwrite": overwrite_mode,
        "sample_origin": sample_origin,
        "warnings": list(dict.fromkeys(warnings)),
        "pages": {"total": len(in_scope) if pages_known else None},
        # task-48：术语库预览摘要 + 提示（前端按此显示「生效 N · 待审核 M」「自动审核 / 等待审核」）
        "glossary": glossary_info,
        "glossary_notes": list(dict.fromkeys(glossary_notes)),
    }


# ---------------------------------------------------------------------------
# task-260：v3 悬浮工具条的批量字体识别 + 导出投递
#   `POST /automation/fonts/recognize-batch`（+ GET 列表 / GET 详情 / POST cancel）
#   `POST /automation/exports/save-to-workspace` / `POST /automation/exports/open-folder`
# 由独立小模块实现，这里 include 进 automation 路由（避免改 app.py 的路由表）。
# ---------------------------------------------------------------------------
router.include_router(font_recognition_batch.router)
router.include_router(export_delivery.router)


# ---------------------------------------------------------------------------
# task-48：术语库 → 既有译文纠错（plan 只读 / apply 安全替换；不调用 LLM）
#   `POST /local/v1/automation/term-corrections/plan`
#   `POST /local/v1/automation/term-corrections/apply`
# ---------------------------------------------------------------------------
class TermCorrectionIn(BaseModel):
    """术语库纠错 plan/apply 入参。

    * `target_language`：项目目标语言 code（也接受本地 target id）；
    * `file_ids`：限定页面范围（缺省=项目全部图片页）；
    * `slids`：plan 时限定范围；apply 时作为「用户已确认的条目」允许清单（通常来自 plan）；
    * `only_safe`（默认 true）：apply 仅应用 kind=replace 且 safe=true；false 才应用短变体等 unsafe 替换；
    * `force`（默认 false）/ `include_proofread`（默认 false）：允许写入 proofread_content（校对内容）；
      默认跳过 proofread_content 非空的行（保护人工校对）；写 content 时从不改 proofread_content；
    * `dry_run`：apply 只计算不写库。
    """

    project_id: str = Field(min_length=1, max_length=64)
    target_language: str = Field(min_length=1, max_length=64)
    file_ids: list[str] | None = None
    slids: list[str] | None = None
    only_safe: bool = True
    force: bool = False
    include_proofread: bool = False
    dry_run: bool = False


def _term_correction_files(db: Database, pid: str, file_ids: list[str] | None) -> list[str] | None:
    if file_ids is None:
        return None
    if len(file_ids) > 2000:
        raise ApiError(422, "AUTOMATION_TOO_MANY_FILES", "单次最多处理 2000 页")
    out: list[str] = []
    seen: set[str] = set()
    for fid in file_ids:
        if not isinstance(fid, str) or not fid.strip():
            raise ApiError(422, "AUTOMATION_FILE_INVALID", "file_ids 里包含空/非法 id")
        if fid in seen:
            continue
        seen.add(fid)
        row = require_file(db, fid)
        if str(row["pid"]) != pid:
            raise ApiError(422, "AUTOMATION_FILE_NOT_IN_PROJECT", f"文件不属于该项目：{fid}", file_id=fid)
        if int(row["type"]) != FILE_TYPE_IMAGE:
            raise ApiError(
                422, "AUTOMATION_FILE_NOT_IMAGE", f"不是图片页，不能做术语纠错：{row['name']}（{fid}）", file_id=fid
            )
        out.append(fid)
    return out


def _term_correction_slids(db: Database, pid: str, slids: list[str] | None) -> list[str] | None:
    if slids is None:
        return None
    if len(slids) > 5000:
        raise ApiError(422, "TERM_CORRECTION_TOO_MANY_SLIDS", "单次最多指定 5000 个框")
    out: list[str] = []
    seen: set[str] = set()
    for slid in slids:
        if not isinstance(slid, str) or not slid.strip():
            raise ApiError(422, "TERM_CORRECTION_SLID_INVALID", "slids 里包含空/非法 id")
        if slid in seen:
            continue
        seen.add(slid)
        row = db.query_one(
            "SELECT s.slid, f.pid AS pid FROM source s JOIN file f ON f.fid = s.fid WHERE s.slid = ?",
            (slid,),
        )
        if row is None:
            raise ApiError(404, "SOURCE_NOT_FOUND", f"文本框不存在：{slid}")
        if str(row["pid"]) != pid:
            raise ApiError(422, "TERM_CORRECTION_SLID_INVALID", f"文本框不属于该项目：{slid}", slid=slid)
        out.append(slid)
    return out


def _term_correction_lang(db: Database, pid: str, raw: str) -> str:
    langs = _project_langs(db, pid)
    lang = _resolve_lang(pid, langs, raw)
    if lang is None:
        raise ApiError(
            422,
            "AUTOMATION_TARGET_LANGUAGE_INVALID",
            f"目标语言不在项目的目标语言里：{raw}（已配置：{langs}）",
            allowed=langs,
        )
    return lang


@router.post(
    "/term-corrections/plan",
    summary="术语库纠错（只读）：按已审核术语扫描既有译文，已知旧译→replace 建议，否则 flag",
)
def term_corrections_plan(
    payload: TermCorrectionIn,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    project = require_project(db, payload.project_id)
    pid = str(project["pid"])
    target_language = _term_correction_lang(db, pid, payload.target_language)
    file_ids = _term_correction_files(db, pid, payload.file_ids)
    slids = _term_correction_slids(db, pid, payload.slids)
    return plan_term_corrections(
        db,
        project_id=pid,
        target_language=target_language,
        file_ids=file_ids,
        slids=slids,
        only_safe=payload.only_safe,
        force=payload.force,
        include_proofread=payload.include_proofread,
    )


@router.post(
    "/term-corrections/apply",
    summary="术语库纠错（应用）：仅应用 kind=replace 的确定性替换；默认只安全替换、保护校对内容",
)
def term_corrections_apply(
    payload: TermCorrectionIn,
    request: Request,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    project = require_project(db, payload.project_id)
    pid = str(project["pid"])
    target_language = _term_correction_lang(db, pid, payload.target_language)
    file_ids = _term_correction_files(db, pid, payload.file_ids)
    slids = _term_correction_slids(db, pid, payload.slids)
    return apply_term_corrections(
        db,
        project_id=pid,
        target_language=target_language,
        file_ids=file_ids,
        slids=slids,
        only_safe=payload.only_safe,
        force=payload.force,
        include_proofread=payload.include_proofread,
        dry_run=payload.dry_run,
        request=request,
    )
