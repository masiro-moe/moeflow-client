"""FastAPI 路由包。

* `/local/v1/workspace/*`、`/local/v1/{files,sources}/...`：本地工作区**原生**接口（P0/P1/P2）
* `/local/v1/{projects,user,files,sources,translations,teams,chapters}...`：
  **与线上 `/v1` 同构**的兼容层（`v1compat.py`；CLIENT_MODE 主界面直接消费）
* `/local/v1/projects/{pid}/outputs`、`/local/v1/exports/{oid}/{name}`：本地导出（`exports.py`，task-85）
* `/local/v1/limits`：本地单项目限额（页数 / 体积；`limits.py`，task-92）
* `/local/v1/automation/*`：本地自动化流水线（打标 / 提取文本 / 翻译；`automation.py`，task-118）
* `/local/v1/{llm,detect,upload}/*`：本地算力 / 上传编排
  （`llm.py` = 老单配置兼容 + health/chat/test/config；`llm_profiles.py` = P0 模型商管理）
* `/api/*`、`/storage/*`：反代线上（P1；未配置时 501）
* `/ui/*`：frontend-v2 build（本地托管）
"""

from . import (
    automation,
    boxes,
    detect,
    exports,
    files,
    limits,
    llm,
    llm_profiles,
    local_ebooks,
    local_fonts,
    proxy,
    server,
    translations,
    typeset_fonts,
    upload,
    v1compat,
    workspace,
)

__all__ = [
    "automation",
    "boxes",
    "detect",
    "exports",
    "files",
    "limits",
    "llm",
    "llm_profiles",
    "local_ebooks",
    "local_fonts",
    "proxy",
    "server",
    "translations",
    "typeset_fonts",
    "upload",
    "v1compat",
    "workspace",
]
