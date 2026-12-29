"""客户端本地单项目限额：`<data_dir>/config.toml` 的 `[limits]` 段。

用户要求（2026-12-22，`修改要求02.txt` 第 5 条）：

> 客户端本地单项目 改成 1000 页 2048mb 留出本地设置 给用户自行修改

* **默认**：单项目 **1000 页 / 2048 MB**（旧值 10000 页 / 20480 MB 是"本地不限量"的占位；
  现在本地是真正的单项目上限，上传/导入时**真的拦截**）。
* **可调**：客户端「本地工具」页（`/ui/client/local`）→「本地限制」块 → `PUT /local/v1/limits`，
  写入本地 `config.toml` 的 `[limits]` 段（**只存本地、不上传服务器**）；改完
  `GET /local/v1/projects/{pid}/upload-policy` **立即**反映新值（每次请求现读 config.toml）。
* **只管本地**：线上按团队 storage policy 限流是线上侧的事；客户端本地导出**不限流**、
  本地限额只约束本地单项目的页数 / 体积两维（本地不设"平均单文件大小"上限）。
* 配置优先级：`config.toml` > 默认值（不设环境变量覆盖 —— 这是用户在 UI 里可调的值，
  避免"环境变量悄悄压过本地设置"造成困惑）。
* 非法值：`PUT` 时 422 `LIMITS_INVALID`（中文原因）；读取时若 `config.toml` 里有脏值
  → 该项回退默认值（不让一个坏配置把本地工作区弄成 500）。
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

from .llm.config import CONFIG_FILE_NAME, replace_toml_section

__all__ = [
    "DEFAULT_MAX_PAGES_PER_PROJECT",
    "DEFAULT_MAX_PROJECT_SIZE_MB",
    "LimitsConfigError",
    "LocalLimits",
    "LIMITS_SECTION",
    "load_limits",
    "normalize_max_pages",
    "normalize_max_project_size_mb",
    "render_limits_section",
    "save_limits",
]

LIMITS_SECTION = "limits"

#: 默认：单项目 1000 页 / 2048 MB（用户 2026-12-22 要求）
DEFAULT_MAX_PAGES_PER_PROJECT = 1000
DEFAULT_MAX_PROJECT_SIZE_MB = 2048

#: 合理边界（防止 0 页 / 负数 / 天文数字把工作区锁死或算爆）
MIN_PAGES_PER_PROJECT = 1
MAX_PAGES_PER_PROJECT = 100_000
MIN_PROJECT_SIZE_MB = 1
MAX_PROJECT_SIZE_MB = 102_400  # 100 GB


class LimitsConfigError(ValueError):
    """本地限额配置非法（PUT 时 422；读取时回退默认值）。"""


def normalize_max_pages(raw: object) -> int:
    """校验并规范化「单项目页数上限」。"""
    if isinstance(raw, bool):
        raise LimitsConfigError(f"单项目页数上限必须是整数，收到 {raw!r}")
    try:
        value = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise LimitsConfigError(f"单项目页数上限必须是整数，收到 {raw!r}") from exc
    if isinstance(raw, float) and not raw.is_integer():
        raise LimitsConfigError(f"单项目页数上限必须是整数，收到 {raw!r}")
    if not MIN_PAGES_PER_PROJECT <= value <= MAX_PAGES_PER_PROJECT:
        raise LimitsConfigError(
            f"单项目页数上限必须在 {MIN_PAGES_PER_PROJECT}~{MAX_PAGES_PER_PROJECT} 页之间，收到 {raw!r}"
        )
    return value


def normalize_max_project_size_mb(raw: object) -> int:
    """校验并规范化「单项目体积上限（MB）」。"""
    if isinstance(raw, bool):
        raise LimitsConfigError(f"单项目体积上限必须是整数（MB），收到 {raw!r}")
    try:
        value = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise LimitsConfigError(f"单项目体积上限必须是整数（MB），收到 {raw!r}") from exc
    if isinstance(raw, float) and not raw.is_integer():
        raise LimitsConfigError(f"单项目体积上限必须是整数（MB），收到 {raw!r}")
    if not MIN_PROJECT_SIZE_MB <= value <= MAX_PROJECT_SIZE_MB:
        raise LimitsConfigError(
            f"单项目体积上限必须在 {MIN_PROJECT_SIZE_MB}~{MAX_PROJECT_SIZE_MB} MB 之间，收到 {raw!r}"
        )
    return value


@dataclass(frozen=True)
class LocalLimits:
    """一份本地单项目限额（不可变；PUT 时整体替换）。"""

    max_pages_per_project: int = DEFAULT_MAX_PAGES_PER_PROJECT
    max_project_size_mb: int = DEFAULT_MAX_PROJECT_SIZE_MB

    @property
    def max_project_size_kb(self) -> int:
        """体积上限的 KB 口径（与 `file.file_size_kb` / upload-policy 一致，1024 进制）。"""
        return self.max_project_size_mb * 1024

    def with_overrides(self, **kwargs: object) -> "LocalLimits":
        changes = {k: v for k, v in kwargs.items() if v is not None}
        return replace(self, **changes) if changes else self

    def safe_dict(self) -> dict[str, object]:
        """可安全暴露给前端（本地设置页 / upload-policy 附加信息）的摘要。"""
        return {
            "max_pages_per_project": self.max_pages_per_project,
            "max_project_size_mb": self.max_project_size_mb,
            "max_project_size_kb": self.max_project_size_kb,
            "defaults": {
                "max_pages_per_project": DEFAULT_MAX_PAGES_PER_PROJECT,
                "max_project_size_mb": DEFAULT_MAX_PROJECT_SIZE_MB,
            },
            "limits": {
                "min_pages": MIN_PAGES_PER_PROJECT,
                "max_pages": MAX_PAGES_PER_PROJECT,
                "min_size_mb": MIN_PROJECT_SIZE_MB,
                "max_size_mb": MAX_PROJECT_SIZE_MB,
            },
            "stored_in": CONFIG_FILE_NAME,
            "uploaded_to_server": False,
        }


def _read_limits_section(data_dir: str | Path) -> dict[str, object]:
    path = Path(data_dir) / CONFIG_FILE_NAME
    if not path.is_file():
        return {}
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    section = raw.get(LIMITS_SECTION)
    return section if isinstance(section, dict) else {}


def load_limits(data_dir: str | Path) -> LocalLimits:
    """读本地限额（`config.toml` > 默认值；脏值回退默认值）。"""
    section = _read_limits_section(data_dir)
    try:
        pages = normalize_max_pages(section.get("max_pages_per_project"))
    except LimitsConfigError:
        pages = DEFAULT_MAX_PAGES_PER_PROJECT
    try:
        size_mb = normalize_max_project_size_mb(section.get("max_project_size_mb"))
    except LimitsConfigError:
        size_mb = DEFAULT_MAX_PROJECT_SIZE_MB
    return LocalLimits(max_pages_per_project=pages, max_project_size_mb=size_mb)


def render_limits_section(limits: LocalLimits) -> str:
    """把限额渲染成 `[limits]` 段文本（含表头）。"""
    return (
        f"[{LIMITS_SECTION}]\n"
        f"max_pages_per_project = {limits.max_pages_per_project}\n"
        f"max_project_size_mb = {limits.max_project_size_mb}\n"
    )


def save_limits(data_dir: str | Path, limits: LocalLimits) -> Path:
    """把 `[limits]` 段写进 `<data_dir>/config.toml`（原子写，保留其它段与注释）。"""
    path = Path(data_dir) / CONFIG_FILE_NAME
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    new_text = replace_toml_section(old, LIMITS_SECTION, render_limits_section(limits))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(new_text, encoding="utf-8")
    os.replace(tmp, path)
    return path
