# MoeFlow Client（萌翻 MoeFlow 桌面客户端）

> **本地优先的漫画翻译工作台**：离线项目、OCR、LLM 翻译/校对、嵌字、PSD 导出与涂白；数据默认留在你的电脑。
> A local-first manga translation desktop client for Windows. Version **0.4.5** (R35 online-project UX + R40 cumulative fixes: online source-direction mirrored locally, font recognition prewarm, and per-weight Chinese replacement fonts, synced across client, web frontend and online backend; version unchanged).

[组织 masiro-moe](https://github.com/masiro-moe) · [Releases](https://github.com/masiro-moe/moeflow-client/releases) · [模型下载与许可](docs/models/README.md) · [0.4.5 发布说明](docs/RELEASE-v0.4.5.md) · [0.4.4 发布说明](docs/RELEASE-v0.4.4.md) · [0.4.3 发布说明](docs/RELEASE-v0.4.3.md) · [第三方许可](THIRD_PARTY_NOTICES.md)

> **本仓库不包含模型权重、用户数据、演示数据、测试用真实页面/字体库或任何密钥；GitHub Release 提供的去模型完整客户端同样不含模型权重。** 客户端源码以 MIT 许可发布；第三方依赖、前端构建产物、字体与模型适用各自许可，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
>
> Web 端与后端位于同组织的私有 monorepo [`masiro-moe/moeflow`](https://github.com/masiro-moe/moeflow)（当前为 **private**，访问需组织授权）。本仓库是独立、公开的桌面客户端源码仓库，可离线运行；在线登录/上传/同步需要你自己可访问的 MoeFlow 服务端。

---

## 0.4.5 更新摘要（R35 在线项目体验 + R40 横竖排/字体字重替换累积修正）

**R35 原始发布**更新桌面客户端在线项目体验；**2026-12-31 晚以同一版本号 0.4.5 追加 R40 累积修正**，已同步到线上网页前端、线上后端与客户端（线上数据未改）：
- **在线项目横竖排修复**：嵌字模式切换横排/竖排不再向线上发送无字段 PUT，改为写本机在线镜像（`source-direction`，`dirty=0`、不进 outbox、不触达线上），刷新/重进由 `online-lookup.sourceDirections` 恢复；手动方向仅存本机。
- **字体识别预热**：进入嵌字/聚焦框时后台预热本地字体库索引；fontTools timestamp 警告为无害提示。
- **字体替换方案按原文+字重分别映射不同中文替换字体**：每个原文可选全部字重或指定一档；同桶可多原文，不同桶可选不同中文替换字体。已验证 `antique + 粗黑MB101 + BBB中黑（字重留空=全部）→ 中黑`、`仅新黑 H → 粗黑`，新黑其它字重不命中。

R35 主要变化：

- **在线项目列表可完整浏览**：团队 / 项目集 / 项目三层改用服务端分页（每页 20 / 20 / 12），读取 `x-pagination-count` 展示真实总数；每层搜索框（约 300ms 防抖）；项目层新增「进行中 / 已完结」标签页（服务端 `status` 过滤，默认进行中）。已完结项目不再占用进行中的分页名额，三层都可以翻页/搜索查看全部条目；快速切换或输入时会取消/忽略过期请求。
- **返回列表保留上下文**：从客户端在线项目进入工作区再返回，会恢复原来的团队、项目集、页码、搜索词和状态标签；先用 sessionStorage 缓存页立即显示，再后台刷新（SWR）。
- **进入在线项目更快**：已有本地只读镜像时直接复用，不再每次进入都全量 prepare；只有尚未建立镜像的项目才后台准备一次。同一项目的准备请求前端单飞，离开项目/工作区时取消等待；项目详情只请求一次，不再重复请求项目与 online-lookup。
- **编辑不再被整块重挂载打断**：远端同步变化时原地静默刷新项目元数据、当前页文件/章节/进度与图片页 sources，不再用 key 重建工作区，也不再触发全量 prepare；镜像未就绪/失败时自动化条提供重试入口。
- **自身写入回声抑制**：客户端 `/api` 直写线上成功后记录 `online_manual_write`；下行同步在 8 秒 grace 内识别为自己的写入并暂缓全量拉取，避免「自己编辑 → 全量拉取 → 刷新工作区」反馈环。后端 `refresh_mirror` 增加同项目单飞，并发 prepare 共享一次执行。
- **同步状态显示修正**：自动化产物写回队列（`online_outbox`）的失败/需处理项不再把整体状态变成红色「同步异常」；下行同步健康时仍显示「已同步」，失败项以琥珀色「自动化失败 N」单独提示（不影响线上同步，可在「自动化限速」中重试或丢弃）。状态条 tooltip 把「全量拉取 F 次」与「轻量探测 P 次」分开显示，不再把轻量探测次数写成「共 N 次拉取」。页面隐藏/最小化时心跳发送 `active:false`，暂停只读在线镜像的快速探测，回到前台立即恢复。
- **自动化范围导出修复**：自动化范围选「已选 / 本页 / 章节」时，PSD 自动导出只包含所选页（ZIP 或 PSD 文件夹均按范围裁剪）；此前自动化步骤按范围执行，但自动导出仍导出整本。使用独立选择范围记录（文件名如 `<项目> - 已选 3 页 - PSD.zip`），不会覆盖整本或真实章节导出；同一组页面重导仍覆盖同一份。
- **版本与发布**：客户端版本 **0.4.5**（`__version__` / `pyproject.toml`；**沿用 0.4.5，不升 0.4.6**），前端构建 `index-CqENYLiq.js`（客户端 `/ui` 版 index sha256 `76f08cb1…dcbe`）；GitHub Release 提供去模型完整包与适用于 v0.4.4 的 app 覆盖补丁（均含 R35 + R40 累积修正）；**未重新导出含模型完整包**。

本版未包含（后续迭代）：无独显机器自动/GPU 模式的硬件回退修复（请在设置中选 CPU 规避）、自动化生成式的 LLM 判断、在线后端的增量同步协议；镜像 prepare 仍持有写锁完成整次刷新。详见 [0.4.5 发布说明](docs/RELEASE-v0.4.5.md)。

## 历史：0.4.4 更新摘要（R34）

本版是 **0.4.3 的修复与功能更新版**，同时包含此前 0.4.3 / 0.4.2 的全部累积修复。主要变化：

- **特殊后缀字重修复（线上前端 / 线上后端 / 客户端三端）**：字体导入优先识别 nameID 17 / 子族名中的 `-KL` / `-DB` 等显式后缀（如 `B-KL`、`H-KL`、`M-KL`、`L-KL`、`DB-KL`），不再被 OS/2 `usWeightClass` 错分；字体替换方案的「原文字体」下拉按家族合并，同家族多字重只显示一项并标出可用字重（`L/R/M/B/H`）；批量导入保留 `style`，搜索支持特殊后缀。线上旧记录不会自动迁移；重新导入后使用修正规则。
- **客户端导出线上项目 PSD 修复**：原「导出」步骤向线上发送 PSD 专属的 `type=3`，但线上仅支持 ZIP/文本，导致约 400ms 即失败且错误显示 `[object Object]`。现在在线项目使用**本地镜像项目 ID** 在客户端本地生成 PSD 并保存到工作区；错误信息可正确显示接口 `message`/`code`（兼容 `BASIC_FAILURE` / `VALIDATION_FAILURE` 等失败信封）。
- **PSD 涂白逐框与两种结构**：hybrid 不再把全部框的「整泡」「仅文字」合并成全局两层，每个接受框独立成层；`whitenLayerMode` 对 Safe/hybrid（含导出浏览 whiten-state）均生效：`独立涂白组（按框分组）`（`bg → 涂白组 → 每框子组 #NN → 文字组`）与 `每框同组（文字 + 涂白）`（`框内/框外 → 每框子组 #NN → 涂白层 + 文字层`）。
- **导出叠加层三态**：导出设置的「导出叠加层」三选一：全部写入且全部可见 / 全部写入并跟随导出浏览显隐（默认，隐藏层作为不可见图层保留）/ 仅导出当前可见叠加层。旧「导出全部涂白」开关自动迁移。
- **自动化「涂白」**：原导出步骤改为「涂白」。可选自动涂白（为范围内全部图片生成 Safe + hybrid 两套涂白层）、开启自动化生成（自动 / 全部；`LLM判断` 本版灰置占位）、完成后自动导出（PSD 文件夹或压缩包）、完成后打开对应项目导出文件夹；自动涂白与生成式可独立开启。
- **自动化范围「已选」**：复用图片总览 Ctrl/Shift 多选（批量删除的同一份选择集合）；框选、识别文本、识别字体、翻译、涂白/生成式按所选图片执行；在线项目映射为本地镜像 file ID。**PSD 自动导出仍按整个项目/章节导出，不裁剪已选页**（限制）。
- **同步降载与数据正确性**：修复只读镜像 `typeset_font` 的 `UNIQUE(slid,target_language)`（按本地 `slid` + UPSERT）；修复 100 文件分页截断（按 `x-pagination-count` 翻完，prepare 补齐 typeset-fonts）；只读镜像仅在线工作区活跃时后台自动轮询，降低全量频率/失败重试风暴并增加失败指标。
- **版本与兼容**：客户端版本 **0.4.4**（`__version__` / `pyproject.toml`），前端保持 **1.2.1**；本轮含 GitHub Release 去模型完整包与适用于 v0.4.3 的覆盖补丁；未重新导出含模型完整包。

本版未包含（后续迭代）：无独显机器自动/GPU 模式的硬件回退修复（请在设置中选 CPU 规避）、在线团队/项目集/在线项目列表的翻页/搜索/进出性能优化、自动化生成式的 LLM 判断、已选页的 PSD 内容裁剪。详见 [0.4.4 发布说明](docs/RELEASE-v0.4.4.md)。

## 历史：0.4.3 更新摘要（R33）

本版是 **0.4.2 的功能更新版**，包含本轮 5 项改进与修复，以及此前 0.4.2 的全部累积修复（登录验证码超时、在线镜像刷新/同步状态/自动化加载、上传提速、回滚规则、同步安全等）。主要变化：

- **在线项目「嵌字模式 → 识别字体」**：线上原文 ID 先经本地 `online-lookup` 映射为镜像 `s_<ULID>`，并带上面板当前显示的原文；不再出现“原文 ID 必须是 `s_<ULID>`”。镜像映射尚未就绪时提示等待刷新，而不是把线上 ID 直接交给本地引擎。
- **大项目镜像刷新**：`prepareOnlineLocalMirror` 专用超时由默认 30 秒提高到 **600 秒**；27 页项目实测约 65~84 秒完成，不再误报“无法连接本地客户端服务或线上服务器”。真正超时时显示明确的“请求超时”文案。
- **「上传与同步」清理本地缓存**：在线项目的本地只读镜像右侧新增「清理本地缓存」，第一次点只进入确认态、**再点一次才清理**；只删本机镜像缓存，不影响线上项目与图片；本地上传项目不显示按钮。
- **「新建本地项目」多选图片拖拽建项**：同一虚线框支持一次多选 / 拖入多张图片，按自然文件名序成页，默认取首张图片名作项目名；创建后批量导入，可追加 / 移除 / 清空；导入完全失败时回滚新建的空项目；EPUB / PDF / ZIP / TXT 原有流程不变，图片与文档不可混合导入。
- **导出弹窗「最近导出」历史记录修复**：本地导出列表新增只读磁盘状态 `file_exists` / `workspace_saved`；「最近导出」主列表只显示工作区已有副本的导出，未保存或原始文件缺失的历史记录默认收进可展开的「查看历史导出」。未保存记录需显式点「保存到工作区」（只复制已有文件，**不会重新生成导出**）；原始文件已缺失的记录明确标注不可用。打开导出、切换导出内容、点击已保存记录的「打开所在目录」都不会创建导出。
- **版本与兼容**：客户端版本 **0.4.3**（`__version__` 与 `pyproject.toml`），前端保持 **1.2.1**；继续包含此前 0.4.2 的全部修复。含模型完整客户端仍只通过正式分发渠道提供。

更早的 0.4.2（R32）能力——回滚规则、上传提速、生成式修图 GPU、字体识别默认行为、在线图片/头像、登录身份、同步安全、验证码超时与在线镜像/自动化修复——以及 0.4.1（R31）、0.4.0 的界面/导出能力一并包含。详见 [0.4.3 发布说明](docs/RELEASE-v0.4.3.md)、[0.4.2 发布说明](docs/RELEASE-v0.4.2.md)、[0.4.1 发布说明](docs/RELEASE-v0.4.1.md) 与 [CHANGELOG](CHANGELOG.md)。

## 这是什么

MoeFlow Client 是 MoeFlow 的 Windows 桌面客户端：用 Python（FastAPI）+ pywebview/WebView2 作为本机外壳，复用 React 构建的 `frontend-v2` 界面。它把「本地工作区」放在第一位——不需要账号也能建项目、导入图片、框选、识别文本、翻译/校对、嵌字并导出；在配置了服务器之后，才通过本机反代把项目上传/同步到线上。

它适合这样的工作流：

1. 在本地项目里导入漫画页，自动或手动框选文本块；
2. 用本地 OCR 或视觉 LLM 提取原文，用文本 LLM 批量翻译；
3. 在翻译 / 校对 / 嵌字 / 全能四个模式里修正文本与样式；
4. 导出 LabelPlus 文本、ZIP 合并包、逐语言 txt 或分层 PSD；
5. 按需把项目上传到 MoeFlow 服务端（断点续传、幂等、可回滚）。

## 功能概览

- **离线工作区**：本地项目、页/原图、文本框（8 浮点 vertices，支持框内/框外类型）、原文、译文、校对；SQLite 持久化；关掉重开数据仍在。
- **工作页四模式**：翻译 / 校对 / 嵌字 / 全能；本地项目设置、语言增删、4 套主题、Ctrl+Z 撤回（框操作）等。
- **本地项目限额**：默认 1000 页 / 2048 MB，可按项目在本地设置中调整；超限导入会被拦截并给出明确提示。
- **可选在线同步**：配置服务器 URL / 令牌后，本机进程将 `/api`、`/storage` 反代到线上；上传编排支持幂等建会话、断点续传、失败回滚（计划哈希 / 确认令牌）与进度查询。未配置时 `/api` 返回 501 `PROXY_OFFLINE`。
- **自动化流水线**：图片总览页的「自动处理」可组合打标（本地框选 / 视觉 LLM）、提取文本（本地 OCR / 视觉 LLM）、翻译（文本 LLM）等步骤；支持预设、步骤配置、取消、按页报告与运行记录。
- **本地 OCR**：PP-OCRv6 medium det + rec，支持韩语（PP-OCRv5 Korean mobile rec）与竖排/注音过滤；需要用户自备模型与可选的 ONNX Runtime。
- **本地框选**：RT-DETRv2 comic text & bubble detector；异步任务，结果确认后写回文本框。
- **本地 LLM**：Ollama / OpenAI 兼容端点（配置目录另含多家厂商默认值）；模型、参数、API Key 只存本机，可测试连接。
- **字体与嵌字**：本地字体库管理、按框字体、字体替换方案、字体识别（假名/汉字候选）；字体识别默认使用系统/用户字体目录，**不需要 Gakusan 字体**（旧 Gakusan 双目录仅作显式环境变量兼容路径，见下文）。
- **导出**：LabelPlus txt（原文 / 每语言译文）、ZIP 合并包、PSD 分层包（通过本机 Node.js 调用 `tools/psd-studio` CLI）。客户端本地导出后自动保存到工作区 exports；「最近导出」区分工作区已有文件与历史记录，未保存的历史记录须显式「保存到工作区」（只复制、不重新生成），原始文件缺失的旧记录会明确标注。
- **导出浏览与涂白**：可预览每页分层结果；支持 Safe 涂抹、hybrid 方法层、逐框图层管理/排序/显隐、生成式重涂（LaMa-Manga，实验性，可设算力）；PSD 导出按图层状态输出。
- **本地数据目录可迁移**：可在客户端设置里修改数据目录，重启生效；空目标目录会复制现有数据，已有工作区可直接使用。

## 系统要求

- **Windows 10 / 11 x64**（主要支持与验证环境；ARM64 / 32 位不支持）。
- **Python 3.11+**（源码运行）。
- **Node.js 18+**（仅 PSD 导出 / psd-studio 需要；不在仓库内）。
- 桌面窗口依赖 **Microsoft Edge WebView2 Runtime**（Win11 通常自带；Win10 可能需要安装）。没有 WebView2 时可用 `--serve-only` 在浏览器中运行。
- 可选：ONNX Runtime（Windows 的 DirectML 版包含 CPU EP）用于 OCR / 框选 / 生成式重涂；或安装 CPU 版 `onnxruntime`。
- 磁盘：除 Python/Node 依赖外，模型约 410 MiB（可选 DML 兼容模型另约 105 MiB）；工作区图片/缓存另计。

## 快速开始（源码运行）

```powershell
git clone https://github.com/masiro-moe/moeflow-client.git
cd moeflow-client

# 1) Python 虚拟环境与基础依赖
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install -e .

# 2) 可选：本地 OCR / 框选 / 生成式重涂的 ONNX Runtime
#    Windows 推荐用 DirectML 版（含 CPU EP；OCR/框选可用 DML，生成式修图在兼容模型可用时优先 GPU，否则 CPU）：
.\.venv\Scripts\python.exe -m pip install -e ".[ocr]"
#    只需要 CPU 版 onnxruntime 时，可改为：
#    .\.venv\Scripts\python.exe -m pip install onnxruntime pyclipper opencv-python-headless PyYAML
#    注意：onnxruntime 与 onnxruntime-directml 都提供 onnxruntime 模块，二选一即可，不要同时安装。

# 3) 可选：PSD 导出所需的 psd-studio 依赖（node_modules 不入库）
cd tools\psd-studio
npm ci
cd ..\..

# 4) 可选：下载模型（不随仓库分发；约 410 MiB；DML 兼容模型可选另计）
.\scripts\download_models.ps1

# 5) 启动（首次会初始化工作区）
.\run.ps1
# 或只起本机 HTTP 服务，在浏览器打开：
.\.venv\Scripts\python.exe -m moeflow_client --serve-only --data-dir .\.demo
```

> 若 PowerShell 执行策略阻止运行脚本，可用：
> `powershell -NoProfile -ExecutionPolicy Bypass -File .\run.ps1`
> 或直接运行 `.venv\Scripts\python.exe -m moeflow_client`。
>
> `run.ps1` 在未指定 `-DataDir`、且没有数据目录指针时默认使用仓库内 `.demo/`；直接运行 `python -m moeflow_client` 未指定 `--data-dir` 时默认使用 `%LOCALAPPDATA%\MoeFlow`。`.demo/` 已被 `.gitignore` 忽略，不会进入版本库。

启动后默认只监听本机 `127.0.0.1`。打开方式与端口会在终端打印；窗口模式入口为 `/ui/`。**不要把本机端口暴露到局域网/公网。**

### 字体识别使用哪些字体（不需要 Gakusan）

字体识别（假名 / 汉字候选）默认读取**本机字体目录**：Windows 系统字体目录（`%WINDIR%\Fonts`）+ 当前用户字体目录；也可以在客户端「字库管理 → 字体目录设置」中指定原文字体目录，或使用已导入的原文字体库 / 替换字体库。**默认不需要 Morisawa Gakusan / Gakusan Kana 等商业字体**，本仓库也不分发这些字体。

只有在你明确要使用旧版双目录候选时，才需要自备 Gakusan / Gakusan Kana，并通过环境变量 `MOEFLOW_FONT_RECOGNITION_KANJI_DIR` / `MOEFLOW_FONT_RECOGNITION_KANA_DIR` 显式指定；不设置时不会读取或报错旧 Gakusan 路径。若显式设置的目录不存在，客户端会提示该目录不可用，可在设置中留空改用系统字体目录。

## 模型下载与许可（摘要）

模型**不随仓库或 GitHub Release 分发**。完整下载地址、修订、大小、SHA-256、目录结构与校验命令见 **[docs/models/README.md](docs/models/README.md)**；也可直接运行 `.\scripts\download_models.ps1` 下载并校验。GitHub Release v0.4.5 提供的是**去模型完整客户端**（含 runtime / 界面 / PSD，可直接解压运行，但不含任何模型权重）；含模型的完整便携包仍只通过正式分发渠道提供。使用 GitHub 去模型完整版时，请把下载好的模型按文档目录结构放到客户端根目录 `models/` 后重启（详见下文“版本、发布与校验”）。

| 模型 | 用途 | 许可 | 上游 |
| --- | --- | --- | --- |
| RT-DETRv2 comic text and bubble detector | 框选 | Apache-2.0 | [ogkalu/comic-text-and-bubble-detector](https://huggingface.co/ogkalu/comic-text-and-bubble-detector) |
| PP-OCRv6 medium det / rec | OCR 文本检测 / 识别 | Apache-2.0 | [PaddlePaddle/PP-OCRv6_medium_det_onnx](https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_det_onnx) / [PP-OCRv6_medium_rec_onnx](https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_rec_onnx) |
| Korean PP-OCRv5 mobile rec | 韩语 OCR | Apache-2.0 | [PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx](https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx) |
| LaMa-Manga fp16 ONNX（实验性） | 生成式重涂 | Apache-2.0 链 + AnimeMangaInpainting MIT 声明 | [Liiesl/lama-manga-onnx-quant](https://huggingface.co/Liiesl/lama-manga-onnx-quant) |

- 模型按 **AS IS** 提供；Apache-2.0 不构成对训练数据权利的保证。LaMa-Manga 为实验性模型，上游训练数据披露不完整，**正式商业使用/再分发前请法务复核**。
- 运行时默认在 `<repo>/models/` 查找模型；也可用 `MOEFLOW_DETECT_MODEL`、`MOEFLOW_OCR_MODEL_DIR`、`MOEFLOW_LAMA_MODEL` 覆盖。
- 许可全文与逐项声明见 [docs/models/THIRD_PARTY_MODEL_NOTICES.md](docs/models/THIRD_PARTY_MODEL_NOTICES.md)。

> **R32 可选 DirectML 兼容模型**：`models/lama-manga/lama-manga_fp16_dml.onnx`（110,404,318 B，SHA-256 `e7aea310ae76374941426b56a51abf18c930d1899be8e8ef3ea717575d008fe3`）是对 fp16 模型做权重不变的图变换版，仅用于让同一权重在 DirectML 上运行。它**不随本仓库 / GitHub Release 分发**；正式分发渠道的**含模型完整包**已随附，GitHub Release 的**去模型完整版不含任何模型权重**。仅从源码运行或使用去模型完整版且缺少该文件时，生成式修图自动使用 CPU；如需 GPU，可用 `scripts/build_lama_dml.py` 由已下载的 fp16 模型生成（需 `onnx`，详见 [docs/models/README.md](docs/models/README.md)）。

## 配置与本地数据

### 服务器与本地 LLM

可在 `<数据目录>/config.toml` 或环境变量中配置（详见 [`src/moeflow_client/config.py`](src/moeflow_client/config.py) 与代码注释）：

```toml
[server]
url = "http://127.0.0.1:5000"   # 你的 MoeFlow 服务端地址；留空 = 纯离线（/api 返回 501）
# token = "<JWT>"               # 也可用环境变量 MOEFLOW_SERVER_TOKEN；只存本地
api_prefix = ""                 # 裸 Flask 直接暴露 /v1/* → 留空；nginx 在 /api/v1 → "/api"

[llm]
provider = "ollama"             # ollama | openai（OpenAI 兼容）
base_url = "http://127.0.0.1:11434"
model = "gemma4:E4B-Q6"
temperature = 0.2
think = false
# api_key = "..."               # 仅 OpenAI 兼容端点需要；只存本地
```

- 客户端登录复用线上账号体系（邮箱/密码 + 验证码）；令牌只保存在本机进程与本机加密存储中（Windows 使用 DPAPI）。
- **本地 LLM 配置与 API Key 不上传服务器**；但当你调用 LLM（尤其局域网/云端端点）时，图片/文本会发送到你所配置的端点，请自行确认该端点的隐私与合规性。
- 只有你配置了服务器并执行登录/上传/同步时，项目数据才会发往该服务器。
- 网页版与后端的接口/实现位于私有 monorepo；本仓库客户端对服务端协议做了兼容实现。

### 本地数据目录

- 默认/通过 `--data-dir` 指定；客户端设置里也可修改并在重启后生效（迁移或直接使用已有工作区）。
- 典型内容：`app.db`（SQLite）、`storage/`（原图）、`cache/`（可清理缓存）、`exports/`（本地导出）、`config.toml`、`secrets.json`、`webview/`、`generative_settings.json` 等。
- 数据目录内的内容属于你的本地数据：**不要提交、不要随包分发**。`.gitignore` 已忽略 `.demo/`、`.seed-test/`、`data/`、`*.db`、`config.toml`、`secrets.json` 等。
- 导出/缓存文件可能包含漫画原图、译文与生成式结果；分享前请自行检查。

## 目录结构

```text
moeflow-client/
├─ README.md / LICENSE / THIRD_PARTY_NOTICES.md / CHANGELOG.md / SECURITY.md
├─ pyproject.toml / requirements.txt / run.ps1
├─ src/moeflow_client/                 # Python 客户端（FastAPI 本机服务 + 桌面外壳）
│  ├─ app.py / __main__.py             # 应用工厂、窗口 / HTTP 启动
│  ├─ api/                             # /local/v1/*、/api 反代、导出浏览、OCR、检测等路由
│  ├─ upload/                          # 上传编排（会话 / journal / 回滚）
│  ├─ llm/ / detect/ / ocr/ / fonts/   # 本地 LLM、RT-DETRv2、PP-OCR、字体识别
│  ├─ automation/ / terms/             # 自动化步骤、术语库
│  ├─ psd_export.py / whiten_*.py      # PSD 导出、涂白图层与生成式重涂
│  └─ static/                          # P0 极简页 + web/（frontend-v2 构建，含 /ui 前缀）
├─ scripts/                            # 演示数据、前端安装、冒烟、E2E、模型下载、DML 兼容模型生成
├─ tests/                              # pytest 测试（部分需自备模型/真实素材，缺则 skip）
├─ docs/
│  ├─ RELEASE-v0.4.5.md                # 当前发布说明
│  ├─ RELEASE-v0.4.4.md / RELEASE-v0.4.3.md / RELEASE-v0.4.2.md / RELEASE-v0.4.1.md # 历史发布说明
│  ├─ ARCHITECTURE.md / DEVELOPMENT.md # 架构与开发说明
│  ├─ models/                          # 模型下载表、许可与来源（不含权重）
│  └─ licenses/                        # 构建产物字体（OFL）与前端直接依赖许可表
├─ models/README.md                    # 仅说明；权重目录被 .gitignore 忽略
└─ tools/psd-studio/                   # PSD 工具链（ISC）：CLI、lib、测试、依赖声明
```

## 构建与测试

### Python 测试

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
.\.venv\Scripts\python.exe -m pytest tests -q
```

- 测试以 ASGI 直连与本地 mock 为主，不联网、不启动浏览器。
- **部分测试需要自备素材**：真实模型、真漫画页、真实 EPUB、可选 Gakusan 兼容字体库或本机 psd-studio/Node；缺少时对应测试会自动 skip（不会伪造通过）。字体识别的系统字体回退测试需要 Windows 日文系统字体（缺失时 skip）。公开仓库已移除用户数据类 fixtures 与依赖它们的测试（真实页面裁剪、字体库快照、OCR 页面捕获等）。
- 需要 Node 的集成测试（如导出浏览真实预计算）会跳过，除非你已安装 psd-studio 依赖并能让客户端找到它（默认探测 `tools/psd-studio`，或设置 `MOEFLOW_PSD_STUDIO_DIR`）。

### PSD 工具链测试

```powershell
cd tools\psd-studio
npm ci
npm test
```

- 公开仓库只带 CLI/核心库与测试；部分依赖私有 POC 样例的测试会 skip。
- 测试会生成本地临时文件；不要提交 `out/` 等输出。

### 前端静态构建

`src/moeflow_client/static/web/` 已包含 0.4.5 的 R35 + R40 前端构建（含 R35 的客户端在线项目列表分页/搜索/状态标签/上下文恢复、在线工作区原地刷新与懒镜像准备、同步状态区分自动化失败与同步错误、自动化已选范围导出；R40 的在线项目横竖排本机镜像恢复、字体识别预热与字体方案按原文+字重替换；以及 0.4.4 及更早的全部累积改动，不含 `.map`），可直接运行。当前 index 引用 `index-CqENYLiq.js`（index sha256 `76f08cb1…dcbe`）。若要从源码重建：

1. 在 monorepo（`masiro-moe/moeflow`，私有）中构建 `frontend-v2`，得到 `build/`；
2. 在客户端仓库执行：
   ```powershell
   .\.venv\Scripts\python.exe scripts\install_frontend_v2.py --source ..\moeflow\frontend-v2\build
   ```
   脚本会复制构建产物、重写 `/ui` 资源前缀、校验引用并写入 `moeflow-build.json`（默认跳过 `.map`；调试可加 `--with-maps`）。

### 便携打包（维护者）

本公开仓库**不包含**内部便携打包器（会打包 Python/Node 运行时、依赖与可选模型）。维护者使用内部打包工具先以 `--without-models` 生成**去模型完整包**（含 runtime / 界面 / PSD，剔除模型权重与第三方自带的 `.onnx` 资源/source map），再作为 GitHub Release 主资产发布，并附 `.sha256`。旧的覆盖升级包（overlay）只作为内部/历史文件，不再替代完整包；**不要把模型权重提交到本仓库、Release 源码包或公开 Release**。

## 许可与第三方声明

- **MoeFlow Client 代码**：MIT，Copyright (c) 2024 MoeFlow — 见 [`LICENSE`](LICENSE)。
- **psd-studio**：ISC，Copyright (c) 2024 MoeFlow — 见 [`tools/psd-studio/LICENSE`](tools/psd-studio/LICENSE)。npm 依赖为 MIT / BSD-3-Clause 等。
- **前端构建产物**：`frontend-v2` 为 MIT（Copyright (c) 2022 kozzzx）；其中内嵌的第三方 JS 依赖各自适用其许可（多数 MIT；Font Awesome Free 图标为 **CC-BY-4.0 AND MIT**，`@zip.js/zip.js`、`qs`、`react-intl` 为 BSD-3-Clause，`react-use` 为 Unlicense，`zod-to-json-schema` 为 ISC），见 [`docs/licenses/FRONTEND_DEPENDENCIES.md`](docs/licenses/FRONTEND_DEPENDENCIES.md)。
- **字体**：构建产物中的 `Label-Number-*.ttf` 为 **ABeeZee** 子字体，SIL Open Font License 1.1 — 见 [`docs/licenses/ABeeZee-OFL.txt`](docs/licenses/ABeeZee-OFL.txt)。
- **Python 依赖**：多数为 MIT / BSD / Apache-2.0；**PyMuPDF 为 AGPL-3.0 或 Artifex 商业许可**（PDF/电子书导入）——对外分发含该依赖的包前需履行 AGPL 义务或取得商业授权。
- **模型**：见 [docs/models/README.md](docs/models/README.md) 与 [docs/models/THIRD_PARTY_MODEL_NOTICES.md](docs/models/THIRD_PARTY_MODEL_NOTICES.md)。模型权重不随仓库分发。
- 完整汇总（含未随仓库分发的运行时说明）见 **[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)**。

> 再次强调：**“客户端代码 MIT”不等于“整个仓库仅 MIT”**。PyMuPDF 的 AGPL、Font Awesome 的 CC-BY-4.0、ABeeZee 的 OFL 以及各模型许可都需要在再分发时单独遵守。

## 版本、发布与校验

- 当前版本：**0.4.5**（R35 在线项目体验 + R40 累积修正：在线项目横竖排写本机镜像、字体识别预热、字体方案按原文+字重分别映射不同中文替换字体；R40 已同步客户端、线上网页前端与线上后端，线上数据未改；版本号沿用 0.4.5）。
- 发布说明：[docs/RELEASE-v0.4.5.md](docs/RELEASE-v0.4.5.md)；历史版本：[0.4.4 发布说明](docs/RELEASE-v0.4.4.md)、[0.4.3 发布说明](docs/RELEASE-v0.4.3.md)、[0.4.2 发布说明](docs/RELEASE-v0.4.2.md)、[0.4.1 发布说明](docs/RELEASE-v0.4.1.md)；变更记录：[CHANGELOG.md](CHANGELOG.md)。
- **v0.4.5 Release 资产**（历史 v0.4.2 / v0.4.3 / v0.4.4 Release 保留不变，不覆盖）：
  - `MoeFlow-R15-win-x64-nomodels.zip`（**231,443,040 B / 约 220.7 MB**；SHA-256 `ea5c45a8e5e78be25c2f3a7a1f353da942382cdd1a807611b426654b24753c50`）—— **v0.4.5（R35 + R40 累积修正）去模型完整客户端**：完整便携 runtime、应用 0.4.5、最终 R35 + R40 前端（客户端 `/ui` 版 `index-CqENYLiq.js`，index sha256 `76f08cb16c899bc3a9a00ba049da70aadb2899d65069609f6a895adc4a47dcbe`）、psd-studio、node.exe、空 `data/`；解压后 10,085 个文件 / 641,893,888 B（612.2 MB）；无任何 `.onnx`/模型权重、无用户数据、无 `.map`。解压后双击 `启动 MoeFlow 测试版.cmd`；同名 `.sha256` 随 Release 提供。
  - `MoeFlow-R15-patch-r35-v0.4.5.zip`（**1,449,587 B / 约 1.38 MB**；SHA-256 `57f583044669a276fb86aa91380d95b30c008c7e32fea7fb9d89f55b305f9e42`）—— **v0.4.4 → v0.4.5（R35 + R40 累积修正）的 app 文件夹一键覆盖包**（去模型已验证；含模型如为官方 v0.4.4 包同样为覆盖文件）：解压覆盖到客户端根目录即可升级到 0.4.5，保留 `data/`；不适用于 v0.4.3 及更早版本。共 20 个覆盖文件（修改后的 `app/moeflow_client` 源码/相关 `.pyc`、最终 R35 + R40 前端静态资源、`BUILD-INFO.json`、`使用说明.txt`）加升级说明/overlay 清单；无 `runtime/`、`models/`、`data/`、模型权重；旧前端资源残留无害。同名 `.sha256` 随 Release 提供。
  - 模型不在包内：OCR / 框选 / 生成式重绘需按 [docs/models/README.md](docs/models/README.md) 下载并放到解压目录的 `models/`，或使用正式分发渠道的**含模型完整包**。本轮未重新导出含模型完整包；官方 v0.4.4 含模型完整包可应用上述 v0.4.5 覆盖补丁，或使用去模型完整包 + 自备模型。
  - GitHub 自动生成的 Source code (zip/tar.gz)：源码，**不含模型权重**。
  - R40（2026-12-31 晚）已将在线项目横竖排修复、字体识别预热与字体方案按字重替换同步到**线上网页前端、线上后端与客户端**；线上已有字体方案数据与其它线上数据未改；`v0.4.5` Release 不修改 v0.4.2 / v0.4.3 / v0.4.4 的历史 Release。
- **历史 v0.4.4 Release 资产（保留不变，不覆盖）**：
  - `MoeFlow-R15-win-x64-nomodels.zip`（**231,418,241 B / 约 220.7 MB**；SHA-256 `4500e8e12a33d72a089b75b96a038db78a6b0c36b5c8de8b516aef2641fc66ed`）—— **v0.4.4 去模型完整客户端**：10,085 个文件 / 641,822,060 B（612.1 MB）；含完整 runtime、应用与 R34 前端（1.2.1）、psd-studio、node.exe、空 `data/`；无任何 `.onnx`/模型权重、无用户数据、无 `.map`。
  - `MoeFlow-R15-patch-r34-v0.4.4.zip`（**1,717,926 B / 约 1.64 MB**；SHA-256 `34cc813f2c8d6d2499b59889a0add95afd898f2dc16192cafee695009f6c7624`）—— **适用于 v0.4.3 客户端的覆盖更新补丁**：解压覆盖到客户端根目录即可升级到 0.4.4；共 33 个覆盖文件加升级说明/overlay 清单；不含 runtime/models/data/模型权重。
  - GitHub 自动生成的 Source code (zip/tar.gz)：源码，**不含模型权重**。
- **历史 v0.4.3 Release 资产（保留不变，不覆盖）**：
  - `MoeFlow-R15-win-x64-nomodels.zip`（**231,311,506 B / 220.6 MB**；SHA-256 `217282a7ed4c67740e9e41fbec0b583923c167a0fd02c73ce576f325c0d72acb`）—— **v0.4.3 去模型完整客户端**，解压后即可直接运行（不是仅覆盖升级包）：含完整便携 Python 3.11 runtime 与 site-packages、应用、最终 R33 前端 `static/web`（1.2.1，含导出历史修复与 R33 全部功能）、psd-studio 与 `node.exe`、空 `data/`；解压后 10,086 个文件 / 641,481,542 B（611.8 MB）；**不含任何模型权重（无 `.onnx`）**。为满足去模型要求，也剔除了第三方依赖自带的 `.onnx` 资源与 psd-studio 第三方 source map（详见包内 `使用说明.txt`）。解压后双击 `启动 MoeFlow 测试版.cmd`；无需系统 Python/Node。同名 `.sha256` 随 Release 提供。
  - `MoeFlow-R15-patch-r33-v0.4.3.zip`（**1,676,278 B / 1.60 MB**；SHA-256 `c14d733928e1b4ddba3e9fa0f26494b3e629dfe9da2efa55d9f2d0d350fac4a9`）—— **适用于此前任意 v0.4.2 客户端、累积升级到 v0.4.3 的覆盖更新小补丁**：包含 0.4.2 的全部累积修复与本轮 5 项改进（在线字体映射、600 秒镜像超时、清理本地缓存、多图拖拽建项、导出历史修复）。只含相关应用源码与 `.pyc`（`__init__.py`、`models.py`、`api/exports.py`、`api/export_delivery.py`、`api/automation.py`、`server_session.py`、`upload/online_bridge.py`、`upload/pull_sync.py`）、新前端 `index.html`/`moeflow-build.json`/新增资源、`BUILD-INFO.json`、`使用说明.txt`、升级说明与清单，共 25 个文件；不含 runtime/tools/data/模型权重；解压覆盖到客户端根目录即可，无数据迁移；旧前端资源残留无害。可用基线：原始 v0.4.2 去模型包（SHA-256 `7d4b7810…`）、原始含模型完整包（`ccd0ab0f…`）、验证码修复版（`3aa9d0d3…`）、在线镜像修复版（`a5b847dd…`）。新用户或 0.4.1 及更早用户请直接下载 v0.4.3 完整包。同名 `.sha256` 随 Release 提供。
  - 模型不在包内：OCR / 框选 / 生成式重绘需按 [docs/models/README.md](docs/models/README.md) 下载并放到解压目录的 `models/`，或使用正式分发渠道的**含模型完整包**。R32 的 DirectML 兼容模型也不在包内：CPU 可用，GPU 需自备或按 `scripts/build_lama_dml.py` 生成。
  - GitHub 自动生成的 Source code (zip/tar.gz)：源码，**不含模型权重**。
  - **含模型完整客户端** `MoeFlow-R15-win-x64.zip`（约 722.4 MB，含 OCR/框选/LaMa 与 R32 DML 兼容模型）**不随 GitHub 发布**；请通过正式分发渠道获取。**请勿把含模型的完整包上传到公开 Release。** 本轮未重新导出含模型完整包；此前 v0.4.2 含模型包可直接应用 `MoeFlow-R15-patch-r33-v0.4.3.zip` 升级到 0.4.3。
  - 历史说明：v0.4.2 / v0.4.3 / v0.4.4 Release 均保留原资产供旧版用户使用，v0.4.5 不修改这些 Release。
- **模型校验**：每个模型的大小与 SHA-256 在 [docs/models/README.md](docs/models/README.md)；`scripts/download_models.ps1` 会自动校验，或使用 `Get-FileHash -Algorithm SHA256` / `sha256sum` 对照。校验失败时不要使用该模型。
- 本仓库以**源码**为主，并在 GitHub Release 提供可直接运行的**去模型完整客户端**；当前未对可执行文件签名，GitHub tag 也未做 GPG 签名。请以本仓库与 GitHub Release 页面为准，警惕其他来源的二次打包。
- 请勿在公开 issue 中粘贴令牌、Cookie、服务器地址、工作区数据或含个人信息的截图。

## 已知限制与免责声明

- 主要面向 **Windows 10/11 x64**；其他平台未做完整验证（psd-studio CLI 可在 macOS/Linux 运行，但客户端桌面外壳/PSD 自动探测未在此仓库承诺）。
- **模型与字体不随仓库分发（GitHub Release 去模型完整版也不含模型）**；未下载模型时，OCR/框选/生成式功能会如实显示不可用。字体识别默认使用系统/用户字体目录，**Gakusan 不是默认依赖**；仅在显式设置旧 Gakusan 兼容环境变量时才需要自备对应字体。
- **已知问题（v0.4.5 尚未修复）**：无独显机器在自动/GPU 模式下，框选/OCR 仍可能选择 DirectML 导致 0 框或崩溃；本版尚未加入硬件能力门控与「强制 GPU」开关，临时规避请在设置中选用 CPU。
- **v0.4.5 范围与限制**：R35 原始范围只更新客户端在线项目；R40 已把在线项目横竖排修复、字体识别预热与字体方案按字重替换同步到客户端、线上网页前端与线上后端（线上已有字体方案数据与其它线上数据未改）。团队深链 `?team=<id>` 指向不在当前/第一页（每页 20）的团队时会回落到当前页第一个团队；离开在线项目会取消前端等待与状态更新，但本地服务中已开始的 prepare 可能仍会收尾一次，且 prepare 仍持有本地镜像写锁完成整次刷新；持续编辑期间（每次写入刷新 8 秒 grace）下行全量会延后到停止编辑并静默后执行。自动化「已选 / 本页 / 章节」已按范围裁剪 PSD 自动导出；生成式「LLM判断」为灰置占位；同步仍为「探测变化 → 全量快照」，不含后端增量协议。
- **自动化产物失败项**：`online_outbox` 的失败/需处理项会在同步条上以琥珀色「自动化失败 N」单独提示，不再误报「同步异常」；本版不自动删除或丢弃这些条目，请在「自动化限速」面板中重试或丢弃。
- **LaMa-Manga 生成式重涂为实验性功能**；DirectML GPU 需要 R32 兼容模型（正式分发渠道的含模型完整包随附；GitHub 去模型完整版不含，或由 `scripts/build_lama_dml.py` 生成），缺少时 `auto` 使用 CPU，失败也会回退 CPU；低置信度目标需要手动确认掩膜；生成式图层的缓存不随设备/线程变化自动失效。
- **自动化视觉翻译需要多模态模型**：默认“自动翻译”使用视觉 LLM，请在「设置 → 模型」勾选支持图片的模型；若本地只有纯文本模型，请使用本地 OCR + 文字翻译，或安装可用的视觉模型。
- **PyMuPDF 为 AGPL-3.0/商业双许可**；商业闭源分发前需要法务评估，或采用不依赖它的替代构建。
- **前端源码位于私有 monorepo**；本仓库只包含构建产物。若要修改界面，需要 monorepo 访问权限后重新构建并同步 `static/web`。
- 这是一个持续开发中的客户端，可能包含未完成的边界情况；请保留本地数据备份，重要项目先在副本上验证。
- 本项目与 PaddleOCR、PaddlePaddle、RT-DETR、LabelPlus、Adobe、Font Awesome 等上游无隶属关系；相关名称为其各自权利人的商标或名称。
- 除适用法律要求外，本软件按 **“AS IS”** 提供，不附带任何明示或默示担保；使用本软件处理素材、模型与分发成果的责任由使用者自行承担。

## 链接

- GitHub 组织：[`masiro-moe`](https://github.com/masiro-moe)
- 服务端 / Web 前端 monorepo：[`masiro-moe/moeflow`](https://github.com/masiro-moe/moeflow)（**私有**）
- 本仓库 Releases：<https://github.com/masiro-moe/moeflow-client/releases>
- 问题反馈：<https://github.com/masiro-moe/moeflow-client/issues>

---

## English summary

**MoeFlow Client** is a local-first manga translation desktop client for Windows (Python/FastAPI + pywebview/WebView2 + a React frontend build). It supports offline projects, image import, box editing, local OCR (PP-OCRv6 + Korean), RT-DETRv2 text detection, local/Ollama/OpenAI-compatible LLM workflows, translation/proofreading/typesetting modes, LabelPlus/ZIP/PSD export, whiten/overlay tools, and optional sync/upload to a configured MoeFlow server. Version **0.4.5** is a client-only online-project UX release (server-side pagination/search/real totals/status tabs for teams, project sets and projects; context restore; lazy/coalesced local-mirror preparation; in-place silent refreshes without remounting; and self-write echo suppression for direct `/api` edits), and includes all 0.4.4 / 0.4.3 / 0.4.2 fixes. The web frontend and online backend were not changed or deployed in this release.

- **Model weights are NOT included in this repository or in the GitHub Release.** The v0.4.5 GitHub Release ships a full, ready-to-run **no-model** Windows client (portable Python runtime, frontend, PSD toolchain) and an app-folder update overlay for v0.4.4 — extract and run; download OCR/detection/generative models from the official Hugging Face URLs in [`docs/models/README.md`](docs/models/README.md), verify SHA-256 and place them under `models/`, or use the official model-inclusive package distributed through official channels. The v0.4.2 / v0.4.3 / v0.4.4 GitHub Releases remain available for older builds. RT-DETRv2 / PP-OCR models are Apache-2.0; LaMa-Manga is Apache-2.0 along its ONNX chain with an AnimeMangaInpainting MIT declaration (experimental; training-data provenance needs legal review before commercial use).
- **Licensing is mixed**: client code is MIT, psd-studio is ISC, the frontend build is MIT with bundled third-party JS under their own licenses (Font Awesome icons are CC-BY-4.0 AND MIT; the bundled ABeeZee font is OFL-1.1), and **PyMuPDF is AGPL-3.0 or commercial**. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
- The web/backend monorepo [`masiro-moe/moeflow`](https://github.com/masiro-moe/moeflow) is private. This repository can run offline; online sync requires access to a MoeFlow server you configure.
- This repository publishes source; the GitHub Release also provides an unsigned, non-code-signed no-model portable client (the tag is not GPG-signed). Do not expose the local client port to untrusted networks, and never commit your data directory, tokens, models, or user assets.

No warranty; use at your own risk and review third-party / model licenses before redistribution.
