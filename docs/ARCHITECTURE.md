# 架构说明（概览）

本文是 MoeFlow Client 0.4.3 的工程概览，面向想阅读/修改源码的人。实现细节以 `src/moeflow_client/` 与测试为准；网页/后端 monorepo 为私有仓库，本仓库只包含客户端与前端构建产物。

## 1. 运行形态

```text
┌──────────────────────────── 本机（Windows） ────────────────────────────┐
│  桌面窗口（pywebview / WebView2） 或 浏览器（--serve-only）             │
│        │  唯一 origin: http://127.0.0.1:<port>                          │
│        ▼                                                                │
│  FastAPI 本机服务（uvicorn，默认只监听 127.0.0.1）                      │
│   ├─ /ui/*        → static/web（frontend-v2 构建，同源）                │
│   ├─ /local/v1/*  → 本地工作区、上传编排、LLM/OCR/框选、导出浏览等       │
│   ├─ /api/*       → 可选：反代到已配置的 MoeFlow 服务端                  │
│   └─ /storage/*   → 可选：反代到服务端图片存储                           │
│        │                                                                │
│        ├─ SQLite（<data_dir>/app.db）                                   │
│        ├─ 本机文件（storage/、cache/、exports/、webview/）              │
│        ├─ 本地 LLM 端点（Ollama / OpenAI 兼容等，可选）                  │
│        ├─ ONNX Runtime（OCR / RT-DETRv2 / LaMa，可选）                   │
│        └─ Node.js 子进程 → tools/psd-studio/cli.mjs（PSD 导出，可选）    │
└──────────────────────────────────────────────────────────────────────────┘
```

- 启动入口：`src/moeflow_client/__main__.py`。窗口模式优先打开 `/ui/`；无 GUI/WebView2 时如实降级为纯 HTTP 并打印地址。`--serve-only` 只起服务。
- 应用工厂：`src/moeflow_client/app.py`（路由、静态托管、生命周期、设置存储）。
- 同源设计：前端只与本机 FastAPI 通信，不直接跨域访问线上；由本机进程转发 `/api` 与 `/storage`，令牌留在本地进程。

## 2. 主要模块

| 路径 | 职责 |
| --- | --- |
| `api/workspace.py`、`files.py`、`boxes.py`、`translations.py` | 本地项目 / 图片 / 文本框 / 译文 |
| `api/v1compat.py`、`v1views.py` | 与线上 `/v1` 同构的本地接口投影，复用前端数据模型 |
| `api/upload.py`、`upload/` | 上传会话、阶段化编排、journal、幂等与回滚 |
| `api/proxy.py` | `/api`、`/storage` 反代；未配置时 501 `PROXY_OFFLINE` |
| `api/automation.py`、`automation/` | 自动处理流水线、步骤配置、提示词、术语库流程 |
| `api/llm.py`、`llm/` | 本地 LLM 配置/会话/用量；Ollama 与 OpenAI 兼容端点；`llm_profiles.json` |
| `api/ocr.py`、`ocr/` | PP-OCRv6 + 韩语 OCR 引擎、设置与任务 |
| `api/detect.py`、`detect/` | RT-DETRv2 文本块检测、异步任务与阈值/设备设置 |
| `api/fonts*`、`local_fonts.py`、`fonts/` | 字体库、字体目录扫描、字体识别（库/系统字体目录候选；旧 Gakusan 仅作显式兼容路径） |
| `api/exports.py`、`exporting.py`、`psd_export.py` | 本地导出（ZIP / txt / PSD）与 psd-studio CLI 桥接 |
| `api/export_browser.py`、`whiten_layers.py`、`whiten_generative.py`、`generative_settings.py` | 导出浏览：涂白预计算、图层状态、生成式重涂与算力设置 |
| `client_data_dir.py`、`storage.py`、`db.py`、`models.py`、`ids.py` | 数据目录指针/迁移、存储、SQLite schema、数据模型与 ID |
| `static/web/` | frontend-v2 构建产物（`/ui` 前缀已在安装脚本中重写） |
| `tools/psd-studio/` | PSD 工具链（Node.js）：CLI、核心库与测试 |

## 3. 本地数据

数据目录由 `--data-dir`、数据目录指针或客户端设置决定（默认因启动方式而异，见 README）。典型内容：

| 路径 | 说明 |
| --- | --- |
| `app.db` | SQLite：项目、页/原图、文本框、原文/译文、上传日志、字体库元数据、术语库等 |
| `config.toml` | 服务器反代 `[server]`、旧版 LLM `[llm]`、限额等本地配置 |
| `llm_profiles.json` | 多模型商配置（不含 API Key） |
| `secrets.json` | 本机密钥（如服务器令牌、LLM key；Windows 使用 DPAPI） |
| `ocr_settings.json`、`detect_settings.json`、`generative_settings.json` | OCR / 框选 / 生成式算力设置 |
| `storage/` | 导入的原图等（不要清理） |
| `cache/` | 可重建缓存（导出预览、涂白缓存等） |
| `exports/` | 本地导出产物 |
| `webview/`、`client_port.txt` | WebView2 持久化与稳定端口记录 |
| `data_location.txt`、`data_migration.txt` | 位于包根/源码根的数据目录指针与迁移标记（不在数据目录内） |

不要把上述本地数据提交到版本库或随源码包分发；`.gitignore` 已覆盖常见文件。

## 4. 网络与安全边界

- **离线优先**：未配置 `[server].url` 时，`/api` 与 `/storage` 返回 501；本地工作区、本地 LLM、本地 OCR/框选均不需要账号。
- **反代**：`/api/*` 与 `/storage/*` 由本机进程转发到 `{server}{api_prefix}/...`，可透传 `Authorization`、`Cookie` 与 MoeFlow 导入头；令牌不注入 WebView。上游 5xx/超时会被归一化为 502/504。
- **监听地址**：默认 `127.0.0.1`；不要将本机端口暴露到局域网或公网，本工具不包含面向多用户的登录/权限层。
- **本地 LLM**：API Key 只存本机 `secrets.json`，不经 `/api` 上传。但调用 LLM 时，图片/文本会发送到你配置的端点（可能是局域网或云端）。
- **上传**：只有在你执行上传/同步时，项目数据才会发送到已配置的 MoeFlow 服务端；上传过程有幂等键、journal 与回滚机制。
- **psd-studio**：本机 Node 子进程，处理本机临时导出文件；不联网。它没有独立的登录/权限系统，仅作为本机工具使用。

## 5. 上传/同步编排（概要）

- 本地项目与线上兼容层共享同一套数据形状；上传由 `LocalSnapshot` 构建项目、图片、章节、原文/框、译文、字体数据等。
- 会话使用 upid（ULID）幂等；journal 记录逐项进度，支持续跑；seal 后标记镜像；回滚先预演（plan_hash / confirm_token）再执行，本地解绑。
- 所需服务端协议与线上 `/v1` 兼容；服务端实现不在本仓库。

## 6. 导出浏览与生成式重涂（概要）

- 前端导出浏览请求本机 `/local/v1/export-browser/*`；后端按页面/设置生成或复用（缓存）Safe / hybrid / 生成式图层，并提供图层状态持久化（`cache/export_browser/...`）。
- 生成式重涂：LaMa-Manga fp16 ONNX，512×512 窗口、掩膜/低置信确认；R32 起 DirectML 可用兼容模型（`lama-manga_fp16_dml.onnx`，权重不变的图变换）在 GPU 上运行，缺兼容模型或失败时自动回退 CPU；模型路径、算力设置、回退语义见 `whiten_generative.py`、`generative_settings.py` 与 R32 发布说明。
- PSD 导出：`psd_export.py` 把导出计划（含图层顺序/可见性/生成式层）交给 `tools/psd-studio/cli.mjs`，在临时目录生成 PSD 并打包返回；Node 不可用/依赖缺失时返回明确的 422 错误。

## 7. 测试策略

- 后端测试以 `httpx.ASGITransport` 直连 FastAPI（不启端口、不联网），外部服务使用 fake server/mock LLM；需要真实模型、真实页面、EPUB 或私有 POC 素材的测试在缺失时 skip。
- psd-studio 使用 Node 内置 `node:test`，自包含合成输入为主；依赖内部 POC 资源的回归测试在资产缺失时 skip。
- 公开仓库不包含用户数据类 fixtures；详见 [DEVELOPMENT.md](DEVELOPMENT.md)。

## 8. 许可边界

客户端代码 MIT、psd-studio ISC、前端构建 MIT（含各自第三方）、模型各自许可；**PyMuPDF 为 AGPL-3.0/商业双许可**。详见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)。不要在未复核的情况下把整个仓库/分发包声称为单一 MIT。
