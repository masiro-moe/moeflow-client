"""本地单项目限额设置：`GET/PUT /local/v1/limits`（`config.toml` 的 `[limits]` 段）。

* 默认 1000 页 / 2048 MB；`PUT` 后立即生效（`upload-policy` 与上传拦截每次请求现读）。
* 只存本地、不上传服务器；非法值 422 `LIMITS_INVALID`（中文原因）。
* 只约束本地单项目页数 / 体积两维；本地导出不限流、不参与线上团队限流。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from ..errors import ApiError
from ..limits import (
    LimitsConfigError,
    load_limits,
    normalize_max_pages,
    normalize_max_project_size_mb,
    save_limits,
)
from ..storage import StorageManager
from .deps import get_storage

router = APIRouter(tags=["limits"])


class LimitsUpdateIn(BaseModel):
    """`PUT /limits`：两项都可选（只改给的那项）；至少给一项。"""

    max_pages_per_project: int | None = None
    max_project_size_mb: int | None = None


@router.get("/limits", summary="读取本地单项目限额（默认 1000 页 / 2048 MB）")
def get_limits(storage: StorageManager = Depends(get_storage)) -> dict[str, Any]:
    return load_limits(storage.root).safe_dict()


@router.put("/limits", summary="保存本地单项目限额（写 config.toml 的 [limits] 段）")
def put_limits(
    payload: LimitsUpdateIn,
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    current = load_limits(storage.root)
    updates: dict[str, int] = {}
    try:
        if payload.max_pages_per_project is not None:
            updates["max_pages_per_project"] = normalize_max_pages(
                payload.max_pages_per_project
            )
        if payload.max_project_size_mb is not None:
            updates["max_project_size_mb"] = normalize_max_project_size_mb(
                payload.max_project_size_mb
            )
    except LimitsConfigError as exc:
        raise ApiError(422, "LIMITS_INVALID", str(exc)) from exc
    if not updates:
        raise ApiError(
            422,
            "LIMITS_INVALID",
            "没有可保存的字段（需要 max_pages_per_project / max_project_size_mb 至少一项）",
        )
    saved = current.with_overrides(**updates)
    save_limits(storage.root, saved)
    return {**saved.safe_dict(), "saved": True}
