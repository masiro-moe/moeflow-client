"""统一错误信封：`{"code": "...", "message": "...", ...}`。

P0 的每个失败都必须"可判定"——前端不需要猜字符串。沿用离线工作区文档
里的错误码风格（`UNSUPPORTED_TYPE` / `DUPLICATE_NAME` / `DECODE_FAILED` …）。
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

__all__ = ["ApiError", "install_error_handlers"]


class ApiError(HTTPException):
    """带机器可读 code 的 HTTP 错误。"""

    def __init__(self, status_code: int, code: str, message: str, **extra: Any):
        self.code = code
        self.message = message
        self.extra = extra
        super().__init__(status_code=status_code, detail=message)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:  # pragma: no cover - 薄封装
        body: dict[str, Any] = {"code": exc.code, "message": exc.message}
        body.update(exc.extra)
        return JSONResponse(status_code=exc.status_code, content=body)

    @app.exception_handler(HTTPException)
    async def _http_error(_: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict):
            body = dict(detail)
            body.setdefault("code", "HTTP_ERROR")
            body.setdefault("message", str(body.get("code")))
        else:
            body = {"code": "HTTP_ERROR", "message": str(detail)}
        return JSONResponse(status_code=exc.status_code, content=body, headers=getattr(exc, "headers", None))