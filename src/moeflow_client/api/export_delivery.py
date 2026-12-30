"""task-260：自动化工具条「导出」的投递端 —— 存到客户端工作区文件夹 + 打开文件夹。

现有本地导出（``api.exports``）已经把文件写到 ``<工作区>/exports/<oid>/<oid>.zip``；
本模块给工具条两个**面向用户**的能力（经 ``automation.router.include_router`` 挂到
``/local/v1/automation/exports/*``，避免改 ``app.py`` 的路由表）：

* ``POST /automation/exports/save-to-workspace`` ``{project_id, output_id}``
  → 把已生成的导出复制一份到用户友好路径
  ``<工作区>/exports/<项目名>/<导出中文文件名>``（如 ``exports/我的漫画/我的漫画 - 简体中文 - PSD.zip``），
  同键重复保存覆盖同名文件（原子替换）；返回 ``{saved, path, dir, file_name, size_kb, ...}``。
  原 ``exports/<oid>/...`` 与 output 记录保持不动（不破坏「最近导出」/下载链接）。
* ``POST /automation/exports/open-folder`` ``{project_id}``
  → 在系统文件管理器打开 ``<工作区>/exports/<项目名>/``（不存在则创建）；返回
  ``{opened, dir, message?}``。只允许打开工作区 exports 根下的目录（不接受任意路径）。
* ``POST /automation/exports/open-file`` ``{project_id, output_id?}``（R26）
  → 用系统默认程序打开导出的主文件（自动化条「自动打开导出的 PSD 包」）；先找工作区投递副本
  ``<工作区>/exports/<项目名>/<导出文件名>``，找不到再回退原导出文件 ``exports/<oid>/<stored_name>``；
  两者都限定在 exports 根内。返回 ``{opened, path, message?}``；打开失败不抛 500。

错误：``OUTPUT_NOT_FOUND``（404）/ ``EXPORT_FILE_NOT_FOUND``（404）/ ``PROJECT_NOT_FOUND``（404）。
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from ..db import Database, now_ms
from ..errors import ApiError
from ..storage import StorageManager
from .deps import get_db, get_storage, require_project

router = APIRouter(prefix="/exports", tags=["export-delivery"])

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MAX_COMPONENT = 120


class SaveExportIn(BaseModel):
    project_id: str = Field(min_length=1, max_length=64)
    output_id: str = Field(min_length=1, max_length=64)


class SaveBlobIn(BaseModel):
    """浏览器内生成的导出（如客户端 ID 文本）→ 保存到工作区 exports/<项目名>/。"""

    project_id: str = Field(min_length=1, max_length=64)
    file_name: str = Field(min_length=1, max_length=255)
    content_base64: str


class OpenExportsIn(BaseModel):
    project_id: str = Field(min_length=1, max_length=64)
    output_id: str | None = Field(default=None, max_length=64)


class OpenExportFileIn(BaseModel):
    """R26：打开导出的主文件（output_id 缺省 = 该项目最近一次导出）。"""

    project_id: str = Field(min_length=1, max_length=64)
    output_id: str | None = Field(default=None, max_length=64)


class ExtractPsdFolderIn(BaseModel):
    """把已生成的 PSD ZIP 解到工作区文件夹（自动化「完成后自动导出」的文件夹模式）。"""

    project_id: str = Field(min_length=1, max_length=64)
    output_id: str = Field(min_length=1, max_length=64)


def _safe_component(value: str | None, fallback: str) -> str:
    """文件名/目录名安全化：去非法字符、首尾空白与点、限长；空 → fallback。"""
    text = _ILLEGAL.sub("_", str(value or "")).strip().strip(".")
    text = re.sub(r"\s+", " ", text)
    if not text:
        text = fallback
    return text[:_MAX_COMPONENT]


def _exports_root(storage: StorageManager) -> Path:
    return (storage.root / "exports").resolve()


def _project_dir(storage: StorageManager, project_name: str) -> Path:
    """``<工作区>/exports/<项目名>/``（强制落在 exports 根内）。"""
    root = _exports_root(storage)
    candidate = (root / _safe_component(project_name, "未命名项目")).resolve()
    if candidate != root and root not in candidate.parents:
        raise ApiError(400, "EXPORT_DIR_INVALID", "导出目录不合法")
    return candidate


def _require_output(db: Database, pid: str, oid: str) -> Any:
    row = db.query_one("SELECT * FROM output WHERE oid = ?", (oid,))
    if row is None or str(row["pid"]) != pid:
        raise ApiError(404, "OUTPUT_NOT_FOUND", f"本地导出不存在: {oid}", oid=oid)
    return row


def _output_file(storage: StorageManager, row: Any) -> Path:
    """已生成导出文件的真实路径（限制在 exports 根内）。"""
    oid = str(row["oid"])
    stored_name = str(row["stored_name"] or "")
    if not stored_name or "/" in stored_name or "\\" in stored_name or ".." in stored_name:
        raise ApiError(404, "EXPORT_FILE_NOT_FOUND", "导出文件不存在（记录缺少文件名）", oid=oid)
    root = _exports_root(storage)
    path = (root / oid / stored_name).resolve()
    if root not in path.parents or not path.is_file():
        raise ApiError(
            404,
            "EXPORT_FILE_NOT_FOUND",
            "导出文件已不存在（可能已被清理），请重新导出",
            oid=oid,
        )
    return path


def _font_output_file(storage: StorageManager, row: Any) -> Path | None:
    """带字体版 txt（text 类导出的第二份）；没有或磁盘缺失 → None（不阻塞主文件投递）。"""
    stored_name = str(row["font_stored_name"] or "")
    oid = str(row["oid"])
    if not stored_name or "/" in stored_name or "\\" in stored_name or ".." in stored_name:
        return None
    root = _exports_root(storage)
    path = (root / oid / stored_name).resolve()
    if root not in path.parents or not path.is_file():
        return None
    return path


def _copy_atomic(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.tmp"
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)  # type: ignore[union-attr]
        except OSError:
            pass
        raise ApiError(500, "EXPORT_SAVE_FAILED", f"保存到工作区失败：{type(exc).__name__}: {exc}") from exc


def _file_entry(storage: StorageManager, dest: Path, kind: str) -> dict[str, Any]:
    root = _exports_root(storage)
    try:
        relative = str(dest.resolve().relative_to(root)).replace("\\", "/")
    except ValueError:  # pragma: no cover - 理论上不会
        relative = dest.name
    return {
        "kind": kind,
        "file_name": dest.name,
        "path": str(dest),
        "relative_path": f"exports/{relative}",
        "size_kb": max(1, int(round(dest.stat().st_size / 1024))),
    }


def _open_folder(directory: Path) -> tuple[bool, str]:
    """在系统文件管理器里打开目录（失败不抛，返回 (opened, message)）。"""
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(directory))  # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(directory)])  # noqa: S603, S607
        else:
            subprocess.Popen(["xdg-open", str(directory)])  # noqa: S603, S607
        return True, ""
    except Exception as exc:  # noqa: BLE001 - 打开失败如实返回，不 500
        return False, f"{type(exc).__name__}: {exc}"


def _open_file(path: Path) -> tuple[bool, str]:
    """用系统默认程序打开文件（失败不抛，返回 (opened, message)）。"""
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(path))  # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])  # noqa: S603, S607
        else:
            subprocess.Popen(["xdg-open", str(path)])  # noqa: S603, S607
        return True, ""
    except Exception as exc:  # noqa: BLE001 - 打开失败如实返回，不 500
        return False, f"{type(exc).__name__}: {exc}"


def _extract_psd_archive(src: Path, dest_dir: Path) -> int:
    """把 PSD 导出 ZIP 安全解到 ``dest_dir``（保持 PSD/ + manifest/说明 结构）。

    只接受由本地导出生成的普通文件成员：拒绝绝对路径、``..``、符号链接与加密项；
    先解到同目录临时目录，成功后再替换目标目录，避免失败留下半个文件夹。
    返回解出的文件数。
    """
    try:
        archive = zipfile.ZipFile(src, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise ApiError(422, "PSD_ARCHIVE_INVALID", f"PSD 导出包不是有效 ZIP：{exc}") from exc
    tmp_dir = dest_dir.parent / f".{dest_dir.name}.tmp"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    count = 0
    try:
        with archive:
            for info in archive.infolist():
                name = str(info.filename or "").replace("\\", "/")
                if not name or name.endswith("/"):
                    continue
                if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                    raise ApiError(422, "PSD_ARCHIVE_INVALID", "PSD 导出包包含非法路径")
                parts = [part for part in name.split("/") if part not in ("", ".")]
                if not parts or any(part == ".." for part in parts):
                    raise ApiError(422, "PSD_ARCHIVE_INVALID", "PSD 导出包包含非法路径")
                mode = (int(getattr(info, "external_attr", 0) or 0) >> 16) & 0o170000
                if mode == stat.S_IFLNK:
                    raise ApiError(422, "PSD_ARCHIVE_INVALID", "PSD 导出包包含符号链接，已拒绝")
                if int(getattr(info, "flag_bits", 0) or 0) & 0x1:
                    raise ApiError(422, "PSD_ARCHIVE_INVALID", "PSD 导出包包含加密项，已拒绝")
                target = (tmp_dir.joinpath(*parts)).resolve()
                if tmp_dir.resolve() not in target.parents:
                    raise ApiError(422, "PSD_ARCHIVE_INVALID", "PSD 导出包包含越界路径")
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info, "r") as reader, target.open("wb") as writer:
                    shutil.copyfileobj(reader, writer)
                count += 1
    except ApiError:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    except Exception as exc:  # noqa: BLE001 - 解压失败统一转成可读错误
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise ApiError(500, "PSD_FOLDER_EXTRACT_FAILED", f"展开 PSD 文件夹失败：{type(exc).__name__}: {exc}") from exc
    if count == 0:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise ApiError(422, "PSD_ARCHIVE_EMPTY", "PSD 导出包为空，无法展开为文件夹")
    try:
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        os.replace(tmp_dir, dest_dir)
    except OSError as exc:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise ApiError(500, "PSD_FOLDER_EXTRACT_FAILED", f"保存 PSD 文件夹失败：{type(exc).__name__}: {exc}") from exc
    return count


def _workspace_primary_file(storage: StorageManager, project_name: str, row: Any) -> Path | None:
    """工作区投递副本 ``<工作区>/exports/<项目名>/<导出中文文件名>``（不存在/不合法 → None）。

    文件名生成规则与 ``save_export_to_workspace`` 保持一致。
    """
    stored_suffix = Path(str(row["stored_name"] or "")).suffix
    fallback = f"{_safe_component(project_name, '项目')}{stored_suffix}"
    name = _safe_component(str(row["file_name"] or ""), fallback)
    if not Path(name).suffix:
        name = f"{name}{stored_suffix}"
    root = _exports_root(storage)
    dest = (_project_dir(storage, project_name) / name).resolve()
    if root not in dest.parents or not dest.is_file():
        return None
    return dest


def output_storage_state(
    storage: StorageManager,
    project_name: str,
    row: Any,
) -> dict[str, bool]:
    """导出记录的磁盘状态（只读；绝不创建文件/目录，供导出弹窗「最近导出」判定）。

    - ``file_exists``：原导出文件 ``exports/<oid>/<stored_name>`` 是否存在；
    - ``workspace_saved``：面向用户的工作区副本
      ``exports/<项目名>/<导出中文文件名>`` 是否存在。

    旧导出可能只有原文件、没有工作区副本（如 Round24 自动保存到工作区之前的记录）。
    前端据此只把工作区里已有文件的记录当作可直接打开；未保存的历史记录须由用户显式
    「保存到工作区」，避免点「打开所在目录」时静默补文件、看起来像自动重新导出。
    """
    try:
        _output_file(storage, row)
        file_exists = True
    except ApiError:
        file_exists = False
    try:
        workspace_saved = _workspace_primary_file(storage, project_name, row) is not None
    except ApiError:  # pragma: no cover - 项目名已安全化，正常不会触发
        workspace_saved = False
    return {"file_exists": file_exists, "workspace_saved": workspace_saved}


def _primary_export_file(storage: StorageManager, project_name: str, row: Any) -> Path | None:
    """导出的主文件：优先工作区投递副本，其次原导出文件；都限定在 exports 根内。"""
    workspace = _workspace_primary_file(storage, project_name, row)
    if workspace is not None:
        return workspace
    try:
        return _output_file(storage, row)
    except ApiError:
        return None


@router.post("/save-to-workspace", summary="把已生成的导出存到客户端工作区 exports/<项目名>/")
def save_export_to_workspace(
    payload: SaveExportIn,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    project = require_project(db, payload.project_id)
    pid = str(project["pid"])
    row = _require_output(db, pid, payload.output_id)
    src = _output_file(storage, row)
    font_src = _font_output_file(storage, row)
    project_name = str(project["name"] or "未命名项目")
    dest_dir = _project_dir(storage, project_name)
    dest_dir.mkdir(parents=True, exist_ok=True)
    file_name = _safe_component(str(row["file_name"] or ""), f"{_safe_component(project_name, '项目')}{src.suffix}")
    # 保留导出文件的后缀（中文文件名可能被清洗掉后缀 → 回退 stored_name 后缀）
    if not Path(file_name).suffix:
        file_name = f"{file_name}{src.suffix}"
    dest = dest_dir / file_name
    _copy_atomic(src, dest)
    files = [_file_entry(storage, dest, "primary")]
    font_file_name = ""
    font_dest = None
    if font_src is not None:
        raw_font_name = str(row["font_file_name"] or "").strip()
        fallback_font = f"{Path(file_name).stem}.fonts{font_src.suffix or '.txt'}"
        font_file_name = _safe_component(raw_font_name, fallback_font)
        if not Path(font_file_name).suffix:
            font_file_name = f"{font_file_name}{font_src.suffix or '.txt'}"
        font_dest = dest_dir / font_file_name
        _copy_atomic(font_src, font_dest)
        files.append(_file_entry(storage, font_dest, "fonts"))
    primary_entry = files[0]
    out: dict[str, Any] = {
        "saved": True,
        "output_id": str(row["oid"]),
        "project_id": pid,
        "file_name": primary_entry["file_name"],
        "path": primary_entry["path"],
        "dir": str(dest_dir),
        "relative_path": primary_entry["relative_path"],
        "size_kb": primary_entry["size_kb"],
        "files": files,
        "saved_at": now_ms(),
    }
    if font_dest is not None:
        font_entry = files[1]
        out.update(
            {
                "font_file_name": font_entry["file_name"],
                "font_path": font_entry["path"],
                "font_relative_path": font_entry["relative_path"],
                "font_size_kb": font_entry["size_kb"],
            }
        )
    return out


@router.post("/save-blob-to-workspace", summary="把浏览器内生成的导出内容存到客户端工作区 exports/<项目名>/")
def save_blob_to_workspace(
    payload: SaveBlobIn,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """用于客户端 ID 文本等浏览器内生成的小文件：JSON(base64) 上传 → 原子写入工作区。"""
    project = require_project(db, payload.project_id)
    pid = str(project["pid"])
    try:
        raw = base64.b64decode(payload.content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ApiError(422, "EXPORT_BLOB_INVALID", f"导出内容 base64 无效：{exc}") from exc
    if not raw:
        raise ApiError(422, "EXPORT_BLOB_EMPTY", "导出内容为空，无法保存")
    if len(raw) > 64 * 1024 * 1024:
        raise ApiError(413, "EXPORT_BLOB_TOO_LARGE", "导出内容超过 64MB；请使用后端导出或联系开发者")
    project_name = str(project["name"] or "未命名项目")
    dest_dir = _project_dir(storage, project_name)
    dest_dir.mkdir(parents=True, exist_ok=True)
    file_name = _safe_component(payload.file_name, f"{_safe_component(project_name, '项目')}.txt")
    dest = dest_dir / file_name
    tmp = dest_dir / f".{file_name}.tmp"
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, dest)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)  # type: ignore[union-attr]
        except OSError:
            pass
        raise ApiError(500, "EXPORT_SAVE_FAILED", f"保存到工作区失败：{type(exc).__name__}: {exc}") from exc
    entry = _file_entry(storage, dest, "primary")
    return {
        "saved": True,
        "output_id": "",
        "project_id": pid,
        "file_name": entry["file_name"],
        "path": entry["path"],
        "dir": str(dest_dir),
        "relative_path": entry["relative_path"],
        "size_kb": entry["size_kb"],
        "files": [entry],
        "saved_at": now_ms(),
    }


@router.post(
    "/save-psd-folder",
    summary="把已生成的 PSD 导出包展开成工作区文件夹 exports/<项目名>/<导出名>/",
)
def save_psd_folder_to_workspace(
    payload: ExtractPsdFolderIn,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """自动化「完成后自动导出」的文件夹模式：PSD 导出 ZIP → 工作区文件夹。

    - 仅接受 type=3（PSD）输出；普通 ZIP/文本导出 → 422 ``OUTPUT_NOT_PSD``；
    - 输出目录 ``<工作区>/exports/<项目名>/<导出文件名去掉 .zip>/``，内含
      ``PSD/*.psd``、``manifest.json``、``说明.txt``（保持导出包内的相对结构）；
    - 同键重复导出会整体替换该文件夹；原导出 ZIP 与 output 记录保持不动；
    - 返回 ``mode='folder'``、``folder_path``、``dir``、``files`` 等，便于自动化条
      显示文件清单并打开项目导出目录。
    """
    project = require_project(db, payload.project_id)
    pid = str(project["pid"])
    row = _require_output(db, pid, payload.output_id)
    try:
        output_type = int(row["type"])
    except (KeyError, TypeError, ValueError):
        output_type = -1
    if output_type != 3:
        raise ApiError(
            422,
            "OUTPUT_NOT_PSD",
            "只有 PSD 导出可以展开为文件夹",
            output_id=str(row["oid"]),
            type=output_type,
        )
    src = _output_file(storage, row)
    if src.suffix.lower() != ".zip":
        raise ApiError(422, "PSD_ARCHIVE_INVALID", "PSD 导出文件不是 ZIP 压缩包，无法展开")
    project_name = str(project["name"] or "未命名项目")
    export_root = _project_dir(storage, project_name)
    export_root.mkdir(parents=True, exist_ok=True)
    stem = src.stem
    display_stem = Path(str(row["file_name"] or "")).stem or stem
    folder_name = _safe_component(display_stem, f"{_safe_component(project_name, '项目')} - PSD")
    dest_dir = (export_root / folder_name).resolve()
    root = _exports_root(storage)
    if root not in dest_dir.parents:
        raise ApiError(400, "EXPORT_DIR_INVALID", "导出目录不合法")
    count = _extract_psd_archive(src, dest_dir)
    files: list[dict[str, Any]] = []
    for file_path in sorted(dest_dir.rglob("*")):
        if not file_path.is_file():
            continue
        rel = str(file_path.relative_to(dest_dir)).replace("\\", "/")
        kind = "psd" if rel.lower().endswith(".psd") else (
            "manifest" if rel.lower() == "manifest.json" else (
                "readme" if rel.startswith("说明") else "file"
            )
        )
        files.append(_file_entry(storage, file_path, kind))
    folder_rel = str(dest_dir.relative_to(root)).replace("\\", "/")
    return {
        "saved": True,
        "mode": "folder",
        "project_id": pid,
        "output_id": str(row["oid"]),
        "file_name": folder_name,
        "folder_name": folder_name,
        "folder_path": str(dest_dir),
        "path": str(dest_dir),
        "dir": str(export_root),
        "relative_path": f"exports/{folder_rel}",
        "file_count": count,
        "files": files,
        "saved_at": now_ms(),
    }


@router.post("/open-folder", summary="在文件管理器打开客户端工作区 exports/<项目名>/")
def open_exports_folder(
    payload: OpenExportsIn,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    project = require_project(db, payload.project_id)
    pid = str(project["pid"])
    if payload.output_id:
        _require_output(db, pid, payload.output_id)
    project_name = str(project["name"] or "未命名项目")
    directory = _project_dir(storage, project_name)
    directory.mkdir(parents=True, exist_ok=True)
    opened, message = _open_folder(directory)
    return {
        "opened": opened,
        "dir": str(directory),
        "project_id": pid,
        "message": message,
    }


@router.post("/open-file", summary="用系统默认程序打开导出的主文件")
def open_export_file(
    payload: OpenExportFileIn,
    db: Database = Depends(get_db),
    storage: StorageManager = Depends(get_storage),
) -> dict[str, Any]:
    """R26：自动化条「自动打开导出的 PSD 包」。

    - 路径只允许在 ``<工作区>/exports/`` 根内：优先投递副本，其次 ``exports/<oid>/`` 原文件；
    - 文件缺失 / 系统打开失败 → 200 ``{opened: false, message}``（不抛 500）；
    - project 不存在 → 404；显式 output_id 不属于本项目 → 404 ``OUTPUT_NOT_FOUND``。
    """
    project = require_project(db, payload.project_id)
    pid = str(project["pid"])
    if payload.output_id:
        row = _require_output(db, pid, payload.output_id)
    else:
        row = db.query_one(
            "SELECT * FROM output WHERE pid = ? ORDER BY created_at DESC LIMIT 1",
            (pid,),
        )
        if row is None:
            return {
                "opened": False,
                "path": "",
                "project_id": pid,
                "output_id": "",
                "file_name": "",
                "message": "还没有导出文件，请先导出",
            }
    project_name = str(project["name"] or "未命名项目")
    oid = str(row["oid"])
    display_name = str(row["file_name"] or "")
    path = _primary_export_file(storage, project_name, row)
    if path is None:
        return {
            "opened": False,
            "path": "",
            "project_id": pid,
            "output_id": oid,
            "file_name": display_name,
            "message": "导出文件已不存在（可能已被清理），请重新导出",
        }
    # 纵深防御：再次确认实际路径在 exports 根内且是文件。
    root = _exports_root(storage)
    if root not in path.parents or not path.is_file():
        return {
            "opened": False,
            "path": str(path),
            "project_id": pid,
            "output_id": oid,
            "file_name": display_name,
            "message": "导出文件不在工作区 exports 目录内或已不存在",
        }
    opened, message = _open_file(path)
    return {
        "opened": opened,
        "path": str(path),
        "project_id": pid,
        "output_id": oid,
        "file_name": path.name,
        "message": message,
    }
