"""模型商管理（P0）：`/local/v1/llm/providers|profiles|models`。

    GET    /llm/providers                       厂商目录（默认 base_url / 参数模板 / 视觉策略）
    GET    /llm/profiles                        配置列表（**无明文 Key**：has_api_key + 末 4 位）
    POST   /llm/profiles                        新建（同厂商可多套；别名；勾选模型；参数）
    PUT    /llm/profiles/{id}                   改（不传/留空 api_key = 保留原 Key；传新 = 覆盖）
    DELETE /llm/profiles/{id}                   删（连同本机 secrets 里的 Key）
    POST   /llm/profiles/fetch-models           草稿拉模型（新建弹窗未保存时用）
    POST   /llm/profiles/test                   草稿测试连接（真发一条短请求）
    POST   /llm/profiles/{id}/fetch-models      已保存配置拉模型（可带 base_url/api_key 覆盖）
    POST   /llm/profiles/{id}/test              已保存配置测试连接（可覆盖 model / 参数）
    GET    /llm/models                          所有「已勾选」模型（跨 profile；快捷切换用）

⚠️ **LLM 配置与 Key 只存在客户端本地**：profiles 写 `llm_profiles.json`、Key 写
`secrets.json`（只写不读）；这些端点不经过 `/api` 反代，也永不上传服务器。
老接口 `GET/POST /llm/health|chat|test`、`GET/PUT /llm/config` 在 `api/llm.py` 原样保留。
"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Query

from ..db import Database
from ..errors import ApiError
from ..llm.profiles import (
    ProfileCreateRequest,
    ProfileDraftRequest,
    ProfileNotFoundError,
    ProfileStore,
    ProfileUpdateRequest,
    ProfileValidationError,
    parse_profile_id,
)
from ..llm.providers import DEFAULT_PROVIDER, list_providers
from ..llm.service import LlmService
from ..llm.usage_runs import aggregate_usage_runs
from .deps import get_db, get_llm

router = APIRouter(prefix="/llm", tags=["llm-profiles"])


def _store(llm: LlmService) -> ProfileStore:
    return llm.profiles


def _parse_id_or_400(profile_id: str) -> str:
    try:
        return parse_profile_id(profile_id)
    except ProfileValidationError as exc:
        raise ApiError(400, "LLM_PROFILE_ID_INVALID", str(exc)) from exc


def _raise_profile_error(exc: Exception) -> None:
    if isinstance(exc, ProfileNotFoundError):
        raise ApiError(404, "LLM_PROFILE_NOT_FOUND", str(exc)) from exc
    if isinstance(exc, ProfileValidationError):
        raise ApiError(422, "LLM_PROFILE_INVALID", str(exc)) from exc
    raise exc


def _body_or_empty(payload: ProfileDraftRequest | None) -> ProfileDraftRequest:
    return payload or ProfileDraftRequest()


# ---------------------------------------------------------------------------
# 厂商目录
# ---------------------------------------------------------------------------
@router.get("/providers", summary="模型商目录（默认 base URL / 参数模板 / 视觉策略 / 说明）")
def get_providers() -> dict:
    items = list_providers()
    return {
        "items": items,
        "total": len(items),
        "default_provider": DEFAULT_PROVIDER,
        "uploaded_to_server": False,
    }


# ---------------------------------------------------------------------------
# 配置 CRUD
# ---------------------------------------------------------------------------
@router.get("/profiles", summary="模型商配置列表（Key 只给掩码）")
def list_profiles(llm: LlmService = Depends(get_llm)) -> dict:
    store = _store(llm)
    try:
        profiles = store.list_profiles()
        summary = store.summary()
    except ProfileValidationError as exc:
        raise ApiError(409, "LLM_PROFILES_CORRUPT", str(exc)) from exc
    items = [profile.safe_dict(llm.secrets) for profile in profiles]
    return {
        "items": items,
        "total": len(items),
        "summary": summary,
        "store": "llm_profiles.json",
        "key_store": getattr(llm.secrets, "backend", "unknown"),
        "key_encrypted": bool(getattr(llm.secrets, "encrypted", False)),
        "uploaded_to_server": False,
    }


@router.post("/profiles", status_code=201, summary="新建模型商配置")
def create_profile(payload: ProfileCreateRequest, llm: LlmService = Depends(get_llm)) -> dict:
    store = _store(llm)
    try:
        profile = store.create(payload)
    except (ProfileValidationError, ProfileNotFoundError) as exc:
        _raise_profile_error(exc)
        raise  # pragma: no cover - _raise_profile_error 必抛
    return {**profile.safe_dict(llm.secrets), "created": True, "uploaded_to_server": False}


@router.put("/profiles/{profile_id}", summary="修改模型商配置（不传 Key 则保留原 Key）")
def update_profile(
    profile_id: str,
    payload: ProfileUpdateRequest,
    llm: LlmService = Depends(get_llm),
) -> dict:
    pid = _parse_id_or_400(profile_id)
    try:
        profile = _store(llm).update(pid, payload)
    except (ProfileValidationError, ProfileNotFoundError) as exc:
        _raise_profile_error(exc)
        raise  # pragma: no cover
    return {**profile.safe_dict(llm.secrets), "updated": True, "uploaded_to_server": False}


@router.delete("/profiles/{profile_id}", summary="删除模型商配置（含本机保存的 Key）")
def delete_profile(profile_id: str, llm: LlmService = Depends(get_llm)) -> dict:
    pid = _parse_id_or_400(profile_id)
    try:
        removed = _store(llm).delete(pid)
    except (ProfileValidationError, ProfileNotFoundError) as exc:
        _raise_profile_error(exc)
        raise  # pragma: no cover
    return {
        "deleted": True,
        "id": removed.id,
        "alias": removed.alias,
        "key_deleted": True,
        "uploaded_to_server": False,
    }


# ---------------------------------------------------------------------------
# 草稿探测（新建/编辑弹窗：未保存也能拉模型 / 测试连接）
# ---------------------------------------------------------------------------
@router.post("/profiles/fetch-models", summary="拉模型列表（草稿配置；失败也 200 + ok:false）")
async def fetch_models_draft(
    payload: ProfileDraftRequest | None = Body(default=None),
    llm: LlmService = Depends(get_llm),
) -> dict:
    return await llm.fetch_models(_body_or_empty(payload))


@router.post("/profiles/test", summary="测试连接（草稿配置；真发一条短请求）")
async def test_profile_draft(
    payload: ProfileDraftRequest | None = Body(default=None),
    llm: LlmService = Depends(get_llm),
) -> dict:
    return await llm.test_profile(_body_or_empty(payload))


# ---------------------------------------------------------------------------
# 已保存配置的探测
# ---------------------------------------------------------------------------
@router.post("/profiles/{profile_id}/fetch-models", summary="拉模型列表（已保存配置；可覆盖 base_url/key）")
async def fetch_models_saved(
    profile_id: str,
    payload: ProfileDraftRequest | None = Body(default=None),
    llm: LlmService = Depends(get_llm),
) -> dict:
    pid = _parse_id_or_400(profile_id)
    draft = _body_or_empty(payload).model_copy(update={"profile_id": pid})
    return await llm.fetch_models(draft)


@router.post("/profiles/{profile_id}/test", summary="测试连接（已保存配置；可覆盖 model/参数/key）")
async def test_profile_saved(
    profile_id: str,
    payload: ProfileDraftRequest | None = Body(default=None),
    llm: LlmService = Depends(get_llm),
) -> dict:
    pid = _parse_id_or_400(profile_id)
    draft = _body_or_empty(payload).model_copy(update={"profile_id": pid})
    return await llm.test_profile(draft)


# ---------------------------------------------------------------------------
# 快捷切换：所有已勾选模型（跨 profile）
# ---------------------------------------------------------------------------
@router.get("/models", summary="所有已勾选模型（跨配置；快捷切换用）")
def list_models(llm: LlmService = Depends(get_llm)) -> dict:
    try:
        items = _store(llm).checked_models()
    except ProfileValidationError as exc:
        raise ApiError(409, "LLM_PROFILES_CORRUPT", str(exc)) from exc
    return {
        "items": items,
        "total": len(items),
        "uploaded_to_server": False,
    }


# ---------------------------------------------------------------------------
# 别名：`probe-models`（《调研-补充》§7 的命名）= `fetch-models`（task-96 的命名）
# ---------------------------------------------------------------------------
@router.post("/profiles/probe-models", include_in_schema=False)
async def probe_models_draft_alias(
    payload: ProfileDraftRequest | None = Body(default=None),
    llm: LlmService = Depends(get_llm),
) -> dict:
    return await llm.fetch_models(_body_or_empty(payload))


@router.post("/profiles/{profile_id}/probe-models", include_in_schema=False)
async def probe_models_saved_alias(
    profile_id: str,
    payload: ProfileDraftRequest | None = Body(default=None),
    llm: LlmService = Depends(get_llm),
) -> dict:
    pid = _parse_id_or_400(profile_id)
    draft = _body_or_empty(payload).model_copy(update={"profile_id": pid})
    return await llm.fetch_models(draft)


# ---------------------------------------------------------------------------
# 用量（P0 最小接口）：只记 token 样本；成本/聚合/单价表在 task-100
# ---------------------------------------------------------------------------
@router.get("/usage", summary="LLM 用量事件（P0 最小接口：token 样本；成本估算在 task-100）")
def list_usage(
    limit: int = Query(default=50, ge=1, le=500),
    profile_id: str | None = Query(default=None, description="只看某个配置；空 = 全部"),
    db: Database = Depends(get_db),
) -> dict:
    where = ""
    params: list[object] = []
    if profile_id:
        where = "WHERE profile_id = ? "
        params.append(profile_id)
    rows = db.query_all(
        "SELECT id, ts, day, run_id, page_id, profile_id, provider, model, kind, ok, error_code, "
        "tok_uncached_in, tok_cache_read, tok_cache_write, tok_out, tok_reasoning, tok_total, "
        "precision, latency_ms, reasoning_effort, image_count FROM llm_usage_event "
        f"{where}ORDER BY id DESC LIMIT ?",  # noqa: S608 - where 为内部常量 + 占位符
        [*params, limit],
    )
    summary_row = db.query_one(
        "SELECT COUNT(*) AS events, "
        "COALESCE(SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END), 0) AS ok_events, "
        "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS failed_events, "
        "COALESCE(SUM(tok_uncached_in), 0) AS tok_uncached_in, "
        "COALESCE(SUM(tok_cache_read), 0) AS tok_cache_read, "
        "COALESCE(SUM(tok_cache_write), 0) AS tok_cache_write, "
        "COALESCE(SUM(tok_out), 0) AS tok_out, "
        "COALESCE(SUM(tok_reasoning), 0) AS tok_reasoning, "
        "COALESCE(SUM(tok_total), 0) AS tok_total, "
        # task-70：匹配事件中已记录图片数之和（仅新事件有值；旧事件 NULL 不计入）
        "COALESCE(SUM(image_count), 0) AS image_count "
        f"FROM llm_usage_event {where}",  # noqa: S608 - 占位符
        params,
    )
    items = [dict(row) for row in rows]
    summary = dict(summary_row) if summary_row is not None else {}
    return {
        "items": items,
        "total": len(items),
        "summary": summary,
        "image_count_rule": "image_count 为本次调用实际传给模型的图片数；0=纯文本，null=旧记录未采集（不是 0）",
        "token_rule": "reasoning ⊆ output（tok_reasoning 含在 tok_out 内，不重复累加）",
        "pricing": {"enabled": False, "note": "P0 只记录 token 样本；单价表 / 成本估算 / 聚合在 task-100"},
        "uploaded_to_server": False,
    }


@router.get(
    "/usage/runs",
    summary="LLM 消耗按自动化任务（run_id）聚合（总页数/总框数/缓存内外/总耗时；供消耗记录页）",
)
def list_usage_runs(
    limit: int = Query(default=200, ge=1, le=500, description="最多返回多少个任务合集（倒序）"),
    db: Database = Depends(get_db),
) -> dict:
    """task-77：一次自动化 run 一条合集（不逐请求展示）；无 run_id 的调用按日期+场景+模型聚合。

    聚合读取**全部** `llm_usage_event`（不受 500 条限制，一次 run 可能几十次请求），
    并合并 `llm_run_summary` 里的任务级总页数/总框数/任务耗时；旧 run 无汇总时按事件推导
    页数（去重 page_id）、框数显示 —、总耗时取 latency 之和（口径见响应 `rules`）。
    """
    return aggregate_usage_runs(db, limit=limit)
