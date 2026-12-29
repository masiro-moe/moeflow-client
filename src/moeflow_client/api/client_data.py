"""Round24：客户端本地数据目录（设置 → 数据与关于 → 数据目录与本地数据）。

* ``GET    /local/v1/client/data-directory``
  → ``{current, configured, default, pending_restart, editable, package_root,
  location_file, migration_pending, migration_source}``
* ``PUT    /local/v1/client/data-directory`` ``{path}``
  → 校验并登记新数据目录（``mode`` = ``same`` | ``migrate`` | ``use_existing``）：
  只写包根 ``data_location.txt`` / ``data_migration.txt``，**不在运行中搬数据**；
  真正的整目录复制由 ``__main__.py`` 在下次启动打开数据库 / WebView 之前完成。
* ``POST   /local/v1/client/data-directory/open`` ``{which?: "current" | "configured"}``
  → 在系统文件管理器打开当前数据目录或已保存的目标目录（失败如实返回 ``opened=false``）。

错误统一 ``{code, message}``：``DATA_DIR_INVALID``（空/相对/非目录）、``DATA_DIR_NESTED``
（当前目录的父/子目录）、``DATA_DIR_NOT_EMPTY``（目标非空且无 app.db）、
``DATA_DIR_NOT_EDITABLE``（定位不到包根）、``DATA_DIR_NOT_WRITABLE``（目标不可写）均为 422；
``DATA_DIR_WRITE_FAILED``（写包根指针失败）为 500。
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Body, Request

from .. import client_data_dir as cdd
from ..errors import ApiError
from .export_delivery import _open_folder

router = APIRouter(prefix="/client", tags=["client-data"])

#: 校验类错误 → 422；写入失败 → 500。
_VALIDATION_CODES = {
    "DATA_DIR_INVALID",
    "DATA_DIR_NESTED",
    "DATA_DIR_NOT_EMPTY",
    "DATA_DIR_NOT_EDITABLE",
    "DATA_DIR_NOT_WRITABLE",
}


def _current_data_dir(request: Request) -> Path:
    settings = getattr(request.app.state, "settings", None)
    if settings is None:  # pragma: no cover - create_app 总会设置
        raise ApiError(500, "DATA_DIR_UNAVAILABLE", "当前应用未初始化工作区设置")
    return Path(settings.data_dir)


def _error(exc: cdd.DataDirectoryError) -> ApiError:
    status = 422 if exc.code in _VALIDATION_CODES else 500
    return ApiError(status, exc.code, exc.message)


@router.get("/data-directory", summary="查看本地数据目录（当前 / 下次启动 / 是否可编辑）")
def get_data_directory(request: Request) -> dict[str, Any]:
    return cdd.data_directory_state(_current_data_dir(request))


@router.put("/data-directory", summary="设置本地数据目录（重启客户端后生效；目标为空则自动迁移）")
def put_data_directory(
    request: Request,
    payload: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    body = payload if isinstance(payload, dict) else {}
    raw_path = body.get("path")
    current = _current_data_dir(request)
    try:
        return cdd.apply_data_directory_change(current, raw_path)
    except cdd.DataDirectoryError as exc:
        raise _error(exc) from exc


@router.post("/data-directory/open", summary="在系统文件管理器打开当前 / 已配置的数据目录")
def open_data_directory(
    request: Request,
    payload: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    body = payload if isinstance(payload, dict) else {}
    raw_which = body.get("which")
    which = "current" if raw_which is None or str(raw_which).strip() == "" else str(raw_which).strip().lower()
    if which not in {"current", "configured"}:
        raise ApiError(422, "DATA_DIR_INVALID", f"which 只能是 current 或 configured，收到 {raw_which!r}")

    state = cdd.data_directory_state(_current_data_dir(request))
    if which == "configured":
        directory = Path(state["configured"])
        if not directory.is_dir():
            return {
                "opened": False,
                "dir": str(directory),
                "message": f"目标文件夹尚不存在：{directory}",
            }
    else:
        directory = Path(state["current"])
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {
                "opened": False,
                "dir": str(directory),
                "message": f"无法创建数据目录：{type(exc).__name__}: {exc}",
            }
    opened, message = _open_folder(directory)
    return {"opened": opened, "dir": str(directory), "message": message}
