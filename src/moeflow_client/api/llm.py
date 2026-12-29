"""本地 LLM 通道：`/local/v1/llm/*`。

    GET  /local/v1/llm/health     探测 + 模型列表（**不可达也返回 200 + status**）
    POST /local/v1/llm/health     同上，但用"未保存的覆盖配置"探测（前端编辑中）
    POST /local/v1/llm/chat        转发到 ollama / OpenAI 兼容端点（强制 think=false）
    POST /local/v1/llm/test        "测试连接"：真发一条短请求，返回延迟与内容
    GET  /local/v1/llm/config      当前配置（**api_key 只给脱敏预览**）
    PUT  /local/v1/llm/config      保存到本地 config.toml

⚠️ **LLM 配置绝不上传服务器**：这些端点只读写本地文件 + 直连 LLM 端点，
不经过 `/api` 反代，请求里也不会带线上 JWT。
"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends
from pydantic import ValidationError

from ..errors import ApiError
from ..llm.config import LlmConfigError
from ..llm.service import (
    TEST_PROMPT,
    LlmChatRequest,
    LlmConfigUpdate,
    LlmHealthRequest,
    LlmService,
)
from .deps import get_llm

router = APIRouter(prefix="/llm", tags=["llm"])


@router.get("/health", summary="探测 LLM 服务并返回可用模型")
async def llm_health(llm: LlmService = Depends(get_llm)) -> dict:
    return await llm.health()


@router.post("/health", summary="用（未保存的）覆盖配置探测 LLM 服务")
async def llm_health_with_overrides(
    payload: LlmHealthRequest | None = None,
    llm: LlmService = Depends(get_llm),
) -> dict:
    return await llm.health(payload or LlmHealthRequest())


@router.post("/chat", summary="转发一次 LLM 对话请求")
async def llm_chat(payload: LlmChatRequest, llm: LlmService = Depends(get_llm)) -> dict:
    return await llm.chat(payload)


@router.post("/test", summary="测试连接：真发一条短请求，返回延迟与返回内容")
async def llm_test(
    payload: dict | None = Body(default=None),
    llm: LlmService = Depends(get_llm),
) -> dict:
    """`payload` 可省略（用当前配置 + 内置短提示词），也可带覆盖值 / 自定义 prompt。"""
    data = dict(payload or {})
    if not (data.get("prompt") or "").strip() and not data.get("messages"):
        data["prompt"] = TEST_PROMPT
    try:
        request = LlmChatRequest(**data)
    except ValidationError as exc:
        raise ApiError(422, "LLM_TEST_INVALID", f"测试请求非法: {exc.errors()[:3]}") from exc
    return await llm.test_connection(request)


@router.get("/config", summary="读取本地 LLM 配置（api_key 脱敏）")
def get_llm_config(llm: LlmService = Depends(get_llm)) -> dict:
    return {**llm.config.safe_dict(), "stored_in": "config.toml", "uploaded_to_server": False}


@router.put("/config", summary="保存本地 LLM 配置（只写本地 config.toml）")
def put_llm_config(payload: LlmConfigUpdate, llm: LlmService = Depends(get_llm)) -> dict:
    try:
        config = llm.merge_update(payload)
    except LlmConfigError as exc:
        raise ApiError(422, "LLM_CONFIG_INVALID", str(exc)) from exc
    llm.update_config(config)
    return {**config.safe_dict(), "stored_in": "config.toml", "uploaded_to_server": False}