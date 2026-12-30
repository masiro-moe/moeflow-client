# MoeFlow Client v0.4.1（0.4.0 修正版 / R31）

> **历史发布说明（v0.4.1）**：本文件保留 v0.4.1 当时的记录，部分表述已被 v0.4.2 更新：
> DirectML 已在 v0.4.2 通过权重不变的兼容模型支持；字体识别默认使用系统/用户字体目录，不再要求 Gakusan 字体
> （Gakusan 仅作显式环境变量兼容路径）。当前行为请以 [`RELEASE-v0.4.2.md`](RELEASE-v0.4.2.md) 与 README 为准。

- **发布日期**：2026-12-30
- **仓库**：<https://github.com/masiro-moe/moeflow-client>
- **Tag**：`v0.4.1`
- **版本**：`moeflow_client.__version__ = "0.4.1"`，`pyproject.toml` = `0.4.1`
- **性质**：0.4.0 的修正版本；公开源码发布
- **许可**：客户端代码 MIT；psd-studio ISC；第三方依赖、前端构建产物、字体与模型适用各自许可（见 [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md)）

## 概要

0.4.1 聚焦 R31 的客户端修复与可用性改进，并包含 0.4.0 的全部界面/导出能力。本版本为**源码发布**：仓库和 GitHub 自动生成的源码包**不包含任何模型权重**，也不包含 `.venv`、`node_modules`、`.demo`、用户数据或测试用真实素材。模型需按 [`docs/models/README.md`](models/README.md) 从上游官方地址自行下载并校验。

前端构建为 R31 冻结版本（`index-CwI4v4Sm.js` / `index-DwiJeebX.js`，`with_maps: false`）；Python 客户端版本号与 `pyproject.toml` 均已统一为 0.4.1。

## 0.4.1 修复与改进（R31）

### 1. 生成式修图算力设置
- 设置页新增 **「生成式修图」** 页签，顺序为：框选 → 文本提取（OCR）→ 生成式修图 → 本地限制。
- 可选择生成式修图（LaMa-Manga）使用的**设备**（自动 / CPU / DirectML）与 **CPU 线程数**（自动 / 手动）；面板显示模型、运行时、providers、实际生效算力与最近会话状态，并明确「仅本地生效、不上传」。
- 新增本机 API：`GET/PUT /local/v1/export-browser/whiten/generative/settings`；设置持久化到 `<data_dir>/generative_settings.json`，保存后清空旧的 ONNX 会话，下一次生成（或强制重生成）按新设置创建。
- 当前 ONNX Runtime 的 DirectML 后端对 LaMa-Manga fp16 **不兼容**（实测会话初始化/推理失败）；默认 `auto` 使用 CPU，界面将 DirectML 标为不可用并说明原因。若显式选择 DirectML 且失败，代码会回退 CPU 并在响应/状态中标注。
- 已经生成的图层继续复用缓存；切换设备/线程只影响后续新生成或强制重生成的推理会话。
- 说明：CPU 线程数「自动」保留 ONNX Runtime 自选（本机实测并非越多线程越快）；与框选/OCR 的「自动 = 全部逻辑核」语义不同。

### 2. 导出浏览显示偏好持久化
- 导出浏览左上的三个显示控制现在跨页面、退出重进与重启保持：
  1. 涂白三态（显示涂白 / 半透明涂白 / 隐藏涂白）；
  2. 显示文本框标点（框线 + 框序号）；
  3. 显示 / 隐藏译文。
- 存储为本机 `localStorage` 的独立键 `moeflow.exportBrowser.displayPrefs.v1`；默认值与 R30 一致（涂白 full、译文显示、文本框标点关闭）。这些是纯预览显示偏好，不改变导出设置或 PSD 内容。

### 3. 掩膜确认弹窗视口修复
- 重新生成生成式覆盖层时，低置信度目标的**掩膜确认弹窗**以及「跳过 / 覆盖」确认弹窗改为视口级固定定位：标题、说明与操作按钮始终在画面内，仅目标列表自身在限高区域内滚动；右栏滚动不再带动弹窗。
- 原有的 `data-testid`、ARIA 角色与确认/跳过/覆盖回调语义保持不变。

### 4. 流程预设 / 提示词 P0 修复
- 流程预设保存/加载不再丢失 `options.glossary` 与未知 options/ui 字段；步骤配置 v3 的 prompt profile、base/task 覆盖和检查项可见且不丢字段；整段覆盖提示词库时给出告警。
- 后端 5 个翻译 TASK_BLOCKS、旧 5 个 DEFAULT_PROMPTS 与前端 5 个翻译兜底块统一加入「译文输出时根据语义与语气适当换行」的要求；JSON 契约未改。

> 注：R31 另包含服务端邮件限流等后端改动，属于 monorepo 的服务端范围，不在此客户端仓库内。

### 5. 版本与发布
- 客户端版本统一为 **0.4.1**；R31 前端构建已同步进 `src/moeflow_client/static/web/`。
- 新增公开仓库文档：README、MIT LICENSE、第三方许可声明、模型下载/许可说明、发布说明与架构/开发文档。

## 0.4.0 起已包含（摘要）

0.4.0 是 0.4.1 的基准开发版本（未单独公开）；以下能力随 0.4.1 一并提供：

- **R27 hybrid 方法层**：导出浏览把 hybrid 作为独立方法层，与 Safe / 生成式一起按框管理，PSD 导出按层状态输出。
- **R28 文本框标点预览**：导出预览可显示文本框线与框序号（仅预览，不参与导出）。
- **R29 右栏简化**：右栏聚焦「图层组」；保留「全部隐藏/全部显示」与分类芯片；提供「重新生成涂白」「生成所选」。
- **R30 多选与图层操作**：框头/层行支持单选、Ctrl/⌘ 追加、Shift 连续范围；支持「生成所选 (N)」、单层删除、Delete 删除所选层、Safe/hybrid 重新生成补回、生成式覆盖/跳过选择、默认层序与用户自定义顺序、PSD 同步输出。
- **R30 导出设置精简与进入页面行为**：涂白可见项精简为 6 项；进入页面不再自动补算/预取/落盘；仅在实际修改时保存。
- 其余 P0–P3 基础能力（离线工作区、上传编排、本地 OCR/框选、本地 LLM、自动化、导出浏览、字体识别、生成式重涂实验等）见 [README](../README.md)。

## 下载与校验

### 源码

- 通过 tag 获取：`git clone --branch v0.4.1 https://github.com/masiro-moe/moeflow-client.git`
- Release 页面同时提供 GitHub 自动生成的 `Source code (zip)` / `Source code (tar.gz)`；二者**不含模型权重**。
- 本 Release 还提供 **无模型覆盖升级包**（适用于已安装 0.4.0 的用户）：
  - 文件：`MoeFlow-R15-patch-r31-nomodels.zip`
  - 大小：3,925,561 B
  - SHA-256：`95eb926610f09603cbcc8d939fff0b1ff9d8ef5fe51adacb0b4bdb880ce5250d`
  - 同目录 Release 资产附 `.sha256` 文件；可用 `Get-FileHash -Algorithm SHA256` / `sha256sum` 对照。
  - 内容：`app/`（0.4.1 客户端代码与 R31 前端构建）、`BUILD-INFO.json`、`使用说明.txt`、`升级说明-R31.txt`、`overlay-r31-manifest.json`；**不含 models、runtime、tools、data**，因此不会覆盖/携带模型与运行环境。
  - 用途：已安装 **0.4.0** 的用户，将升级包覆盖到原客户端目录即可升级到 0.4.1；请先阅读包内 `升级说明-R31.txt` 并备份数据目录。**不要把它当作全新安装包**。
- **完整客户端便携包（含模型，约 658.7 MB）不随 GitHub 发布**；本 Release 不提供、也不应上传含模型权重的完整包。需要全新安装的用户请通过正式分发渠道获取完整包，或按 [README](../README.md) 从源码运行并自行下载模型。
- 校验方式：确认 `git rev-parse HEAD` 与 Release / tag 页显示的 `v0.4.1` 指向一致；本仓库当前未对可执行文件或 tag 做代码签名 / GPG 签名，请从本仓库与官方 Release 获取，警惕二次打包。

### 模型（需自行下载，不随发布分发）

完整 URL、修订、大小与 SHA-256 见 [`docs/models/README.md`](models/README.md)。运行 `.\scripts\download_models.ps1` 可下载并自动校验；也可手动 `Get-FileHash -Algorithm SHA256` 对照。文件总大小 **429,553,341 B（约 410 MiB）**。

| 模型 | 用途 | 许可 | 上游 |
| --- | --- | --- | --- |
| RT-DETRv2 comic text and bubble detector | 框选 | Apache-2.0 | <https://huggingface.co/ogkalu/comic-text-and-bubble-detector> |
| PP-OCRv6 medium det | OCR 检测 | Apache-2.0 | <https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_det_onnx> |
| PP-OCRv6 medium rec | OCR 识别 | Apache-2.0 | <https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_rec_onnx> |
| Korean PP-OCRv5 mobile rec | 韩语 OCR | Apache-2.0 | <https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx> |
| LaMa-Manga fp16 ONNX（实验性） | 生成式重涂 | Apache-2.0 链 + AnimeMangaInpainting MIT 声明 | <https://huggingface.co/Liiesl/lama-manga-onnx-quant> |

**模型许可提示**：RT-DETRv2 / PP-OCR 为 Apache-2.0；LaMa-Manga 上游为 Apache-2.0，来源链中的 AnimeMangaInpainting 声明 MIT（上游未提供单独 LICENSE 文件），且训练数据披露不完整。商业使用/再分发前请阅读 [`docs/models/THIRD_PARTY_MODEL_NOTICES.md`](models/THIRD_PARTY_MODEL_NOTICES.md)、[`docs/models/lama-manga/THIRD_PARTY_NOTICES.txt`](models/lama-manga/THIRD_PARTY_NOTICES.txt) 并进行法务复核。

## 许可摘要（不是“全仓仅 MIT”）

- 客户端代码：**MIT**（Copyright (c) 2024 MoeFlow）。
- psd-studio：**ISC**；npm 依赖 MIT / BSD-3-Clause 等。
- 前端构建产物：**MIT**（frontend-v2，Copyright (c) 2022 kozzzx）＋内嵌 npm 依赖各自许可；Font Awesome Free 图标为 **CC-BY-4.0 AND MIT**；ABeeZee 子字体为 **SIL OFL 1.1**。
- Python 依赖：多为 MIT / BSD / Apache-2.0，**其中 PyMuPDF 为 AGPL-3.0 或 Artifex 商业双许可**；分发含 PyMuPDF 的包前请履行相应义务或取得商业授权。
- 模型：见上表与模型声明；权重不随发布分发。

完整披露：[`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md)、[`docs/licenses/FRONTEND_DEPENDENCIES.md`](licenses/FRONTEND_DEPENDENCIES.md)、[`docs/licenses/ABeeZee-OFL.txt`](licenses/ABeeZee-OFL.txt)。

## 运行要求与已知限制

- Windows 10/11 x64；Python 3.11+；PSD 导出需要 Node.js 18+ 并在 `tools/psd-studio` 执行 `npm ci`；桌面窗口需要 WebView2（可用 `--serve-only` 浏览器模式）。
- **模型、Gakusan 字体均不随仓库分发**；缺失时相关功能如实不可用。
- **DirectML 不能运行 LaMa-Manga fp16**（当前验证环境），生成式自动使用 CPU；显式 DirectML 失败会回退 CPU。
- **PyMuPDF AGPL-3.0/商业双许可**；商业闭源分发前需法务评估。
- 前端源码在私有 monorepo；本仓库只带构建产物。
- 本版本为源码发布，未提供已签名的可执行文件；无任何明示或默示担保。升级前请备份本地数据目录，重要项目先在副本验证。
- 请勿在公开 issue 中粘贴令牌、Cookie、服务器地址、用户数据或敏感截图。

## 从 0.4.0 / 0.3.0 升级

- 用本仓库 0.4.1 源码替换旧客户端源码或解压新源码；保留你自己的数据目录（旧数据目录不随仓库分发）。
- 数据目录可在客户端「设置 → 数据与关于」中修改；升级前备份 `app.db`、`config.toml`、`secrets.json` 与 `exports/` 等。
- 已下载的模型与自备字体可继续使用；升级不会自动下载或覆盖它们。
- 若你曾基于旧版本自行打包，请重新生成，并确认新的 `static/web`（R31 构建）与 0.4.1 Python 代码一并更新。

## 反馈

- 问题与功能请求：<https://github.com/masiro-moe/moeflow-client/issues>
- 安全问题：请按 [`SECURITY.md`](../SECURITY.md) 私下报告，不要在公开 issue 中披露敏感信息。
