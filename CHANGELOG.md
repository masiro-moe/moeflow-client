# Changelog

本项目的显著变更记录。版本号遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)；发布说明与逐项许可见 `docs/RELEASE-v0.4.4.md`（历史版本 `docs/RELEASE-v0.4.3.md`、`docs/RELEASE-v0.4.2.md`、`docs/RELEASE-v0.4.1.md`）与 `THIRD_PARTY_NOTICES.md`。

## [0.4.4] — 2026-12-31

**R34 修复与功能更新版**：字体特殊后缀字重三端同步、线上项目 PSD 导出修复、PSD 逐框结构与叠加层三态、自动化「涂白」与「已选」、同步 P0 修复；客户端版本 0.4.4，前端保持 1.2.1。

### 新增/改进
- **字体特殊后缀字重（线上前端/线上后端/客户端）**：字体导入按 nameID 17/子族名优先识别 `-KL`/`-DB` 等显式后缀（`B-KL`/`H-KL`/`M-KL`/`L-KL`/`DB-KL` 等），修正 OS/2 阈值错分；字体替换方案原文字体下拉按家族合并并标出可用字重；批量导入保留 `style`、搜索支持特殊后缀；客户端/线上后端补全别名。线上旧记录不自动迁移。
- **PSD 涂白逐框与两种结构**：hybrid 每个接受框独立成层（整泡/仅文字），不再合并为全局两层；`whitenLayerMode` 对 Safe/hybrid（含导出浏览 whiten-state）生效：独立涂白组按框子组 / 每框同组（涂白 + 文字）。修复重复原图页 hybrid 缓存跨页误选（同页 idsMatch 优先）。
- **导出叠加层三态**：`whitenOverlayExportMode` = `all` / `allWithVisibility`（默认）/ `visibleOnly`；旧 `whitenExportAll` 自动映射；导出设置面板升级为三选一，hybrid 下图层结构可选择。
- **自动化「涂白」**：原导出步骤改为「涂白」；可独立开启自动涂白（范围内所有图片生成 Safe + hybrid 两套层）、自动化生成（自动 / 全部；LLM判断灰置占位）、完成后自动导出（PSD 文件夹或压缩包）、完成后打开对应项目导出文件夹。新增本地 `automation_whiten` 批量接口（含异步 job）与 PSD 文件夹展开接口。
- **自动化「已选」范围**：复用 Ctrl/Shift 多选图片；框选/识别文本/字体/翻译/涂白/生成式按多选执行；在线项目映射本地镜像文件 ID。
- **同步降载与数据正确性**：只读镜像 typeset 按本地 `slid`+UPSERT 修复 UNIQUE；100 上限分页改为按 `x-pagination-count` 翻完（pull/prepare/online_actions）；只读镜像仅活跃工作区自动轮询；全量 TTL/最小间隔/失败退避/并发去重/熔断；`/sync/status` 增加失败指标，prepare 补齐 typeset-fonts。

### 修复
- **客户端导出线上项目 PSD**：不再向线上发送线上不支持的 `type=3`；在线项目统一用本地镜像项目 ID 调本地 PSD 导出并投递工作区；`ExportModal` 在线 PSD 同步修复；错误信封解析不再显示 `[object Object]`。
- 修复在线项目按章节 PSD 导出映射、在线/本地 PSD 导出设置透传（当前导出设置与目标语言）。
- 修复同步 `UNIQUE constraint failed: typeset_font.slid, typeset_font.target_language`、文件列表 >100 截断、只读镜像后台全量过频与失败重试风暴。

### 已知限制
- 自动化「已选」不裁剪 PSD 自动导出内容；生成式「LLM判断」仅灰置占位。
- 本版未包含无独显 GPU 自动回退、在线团队/项目集/在线项目列表分页/搜索/性能优化、同步增量协议与 `/api` 直写 self-write 抑制；后续版本继续。

### 发布
- 新建 GitHub Release `v0.4.4`（保留 v0.4.2 / v0.4.3 Release 不变）。主资产：`MoeFlow-R15-win-x64-nomodels.zip`（231,418,241 B；SHA-256 `4500e8e12a33d72a089b75b96a038db78a6b0c36b5c8de8b516aef2641fc66ed`），完整去模型客户端（10,085 个文件 / 641,822,060 B），含最终 R34 前端与逐框结构/三态 psd-studio。
- 覆盖补丁：`MoeFlow-R15-patch-r34-v0.4.4.zip`（1,717,926 B；SHA-256 `34cc813f2c8d6d2499b59889a0add95afd898f2dc16192cafee695009f6c7624`），适用于 v0.4.3 完整客户端（去模型已验证）；33 个覆盖文件，含 app 源码/相关 `.pyc`、最终前端资源、psd-studio 运行时 3 文件、说明。不含 runtime/models/data/模型权重；解压覆盖即可升级。v0.4.2 及更早请直接使用完整包。
- 含模型完整客户端仍只通过正式分发渠道提供；本轮未重新导出含模型完整包。

## [0.4.3] — 2026-12-30

**0.4.2 的功能更新版（R33）**，包含本轮 5 项改进与修复，以及此前 0.4.2 的全部累积修复。客户端版本 0.4.3，前端保持 1.2.1。

### 新增/改进
- **在线项目「嵌字模式 → 识别字体」**：识别前先通过本地 `/local/v1/workspace/online-lookup` 把线上 source ID 映射为镜像 `s_<ULID>`，并携带面板当前显示的原文；映射未就绪时给出可操作提示，不再把线上 ID 直接发给本地引擎。
- **大项目镜像刷新**：`prepareOnlineLocalMirror` 专用超时从默认 30 秒提升到 600 秒（27 页实例实测约 65~84 秒），超时错误统一映射为明确的“请求超时”提示。
- **「上传与同步」清理本地缓存**：对在线项目的本地只读镜像（`mode=mirrored`、`uploaded_local=0`、无上传会话）显示「清理本地缓存」，需二次点击确认；只删除本机镜像项目/文件/原文/译文映射/outbox/无引用原图，不影响线上项目。本地列表接口新增 `uploaded_local` 字段用于区分。
- **「新建本地项目」多选图片拖拽建项**：支持一次多选/拖入多张图片，自然文件名排序、默认首张图片名作项目名、本地页数/体积限额预检、创建后批量导入、失败回滚新建空项目、追加/移除/清空；图片与文档不可混合导入，文档仍一次一个；修复多选时 FileList 被提前清空的问题。
- **导出弹窗「最近导出」**：本地导出列表新增只读磁盘状态 `file_exists` / `workspace_saved`；主列表只显示工作区已有副本的导出，未保存或原始文件缺失的历史记录默认收进可展开的「查看历史导出」。未保存历史需显式点「保存到工作区」（只复制已有文件，不会重新生成）；缺失记录标明不可用；打开导出、切换内容或点击已保存记录的「打开所在目录」都不会创建导出。

### 修复
- 修复进入导出时显示一份“实际不在工作区”的导出、点击后却自动生成压缩包的问题：旧版会把历史记录当作工作区文件，并在点「打开所在目录」时静默补齐工作区副本；现在该动作仅对已确认保存的记录可用，且只读打开目录。
- 同步包含此前 0.4.2 的全部修复：回滚准入、上传提速与 409 修复、生成式修图 DirectML GPU、字体识别默认使用系统字体、在线图片/头像加载、登录身份显示、同步安全、验证码超时、在线镜像/同步状态/自动化加载。

### 发布
- 新建 GitHub Release `v0.4.3`（保留 v0.4.2 Release 不变）。主资产：`MoeFlow-R15-win-x64-nomodels.zip`（231,311,506 B；SHA-256 `217282a7ed4c67740e9e41fbec0b583923c167a0fd02c73ce576f325c0d72acb`），完整去模型客户端（10,086 个文件 / 641,481,542 B），含最终 R33 前端与导出历史修复。
- 累积覆盖更新补丁：`MoeFlow-R15-patch-r33-v0.4.3.zip`（1,676,278 B；SHA-256 `c14d733928e1b4ddba3e9fa0f26494b3e629dfe9da2efa55d9f2d0d350fac4a9`），适用于此前任意 v0.4.2 客户端（原始去模型/含模型、验证码修复版、在线镜像修复版），共 25 个文件，不含 runtime/tools/data/模型权重；解压覆盖即可升级。
- 含模型完整客户端仍只通过正式分发渠道提供；本轮未重新导出含模型完整包，此前 v0.4.2 含模型包可应用上述累积补丁。

## [0.4.2] — 2026-12-30

**0.4.1 的修正版本（R32；同日再次重建，版本号保持 0.4.2）**。

### 新增/改进
- 设置页「生成式修图」：DirectML GPU 支持（新增权重不变的图变换兼容模型 `lama-manga_fp16_dml.onnx`；`auto` 优先 GPU，失败自动回退 CPU）；删除顶部蓝色提示框与 DirectML 可用时的绿色提示框。
- 上传与同步：原文/译文批量接口、图片 3 路有界并发、首次上传去除冗余清理；20 页基准 227s → 42s。
- 登录身份：侧栏左下角与「上传与同步」账号卡显示线上用户名与真实头像。
- 新增公开的 `scripts/build_lama_dml.py`（从 fp16 模型生成 DirectML 兼容模型；不随仓库分发权重）。

### 修复
- 在线项目本地镜像刷新：兼容早期 `source.sid` 与 `online_source_map` 两种映射，自动补齐映射表，并为 `source(fid, rank)` 冲突选择空闲 rank；镜像刷新与后台 `pull_sync` 写入串行化，修复 `local-mirror/prepare` 触发 `UNIQUE constraint failed: source.fid, source.rank` 返回 HTTP 500、镜像缺页/缺原文的问题。
- 在线工作区同步状态：修正 SyncStatusBar 的兜底查找路由为 `/local/v1/workspace/online-lookup`；进入项目先复用已有镜像映射；远端 `counts`/`remote_cursor` 变化也会触发项目与镜像刷新（新增文件时 version 可能不变）；刷新失败时保留已有镜像并继续启用自动化。
- 自动化选项加载：`/automation/options` 每个请求只探测一次本地 OCR（此前重复 3~4 次，每次约 3.4 秒），并缓存 5 分钟；自动化条加载由 10~18 秒降至首次约 4~6 秒、之后约毫秒级。
- 登录验证码超时：前端本地接口等待上限从验证码 20 秒 / 登录 30 秒提升到验证码与刷新 70 秒、登录/预检/创建上传会话/回滚 140 秒、上传目标列表 200 秒，覆盖后端默认 60 秒单次上游超时；慢网络下服务端验证码最终 200 时不再被前端抢先判超时。验证码上游超时返回 504 `CAPTCHA_TIMEOUT` 并显示“验证码超时，请检查服务器地址与网络后重试。”，连接失败返回 502 `CAPTCHA_UNREACHABLE` 并显示“无法获取验证码，请检查服务器地址与网络后重试。”，不再暴露 `HTTP 0`/路径/异常细节。
- 回滚按钮仅在上传成功后 10 分钟内、本地无改动、线上无协作修改时可用；超时/有修改自动取消，4xx 业务码与 blockers 原样透传。
- 字体识别默认从系统/用户字体目录读取候选，不再依赖 Gakusan 字体或硬编码测试目录；旧 Gakusan 双目录仅作显式环境变量兼容路径。
- 在线项目图片、用户头像、团队头像加载失败（Cloudflare 本地 Referer 403）：`Referrer-Policy: no-referrer` + `/storage` 反代剥离 Referer/Origin + 前端同源 storage URL 归一。
- 修复打开线上项目时 `manual_sync` 将只读镜像误当未上传本地项目、自动重传图片覆盖线上原图的问题（入队/对账/推送三层防护）。
- 修复带校对/选定译文 PUT 漏导入头导致 409 与回滚阻断的旧缺陷。

### 发布
- GitHub Release `v0.4.2` 主资产覆盖为更新后的**去模型完整客户端** `MoeFlow-R15-win-x64-nomodels.zip`（249,558,609 B；SHA-256 `a5b847dd574171cd57b53ada7c2434d84b7300349401788cf39660a21fe2bc29`；含完整便携 runtime、应用、含在线镜像/自动化与验证码修复的最终前端、PSD 工具链，可直接解压运行；不含任何模型权重/`.onnx`，也不含第三方依赖的 source map）。OCR/框选/生成式模型需按 `docs/models/README.md` 自行下载并放到 `models/`，或使用正式分发渠道的含模型完整包。
- 提供累积覆盖更新小补丁 `MoeFlow-R15-patch-r32-online-mirror-fix.zip`（976,212 B；SHA-256 `824e6246193f7915f1da26c6d0c0d69019f442888418ede68aa12fd506401e79`），同时包含在线镜像/自动化修复与上一轮验证码超时修复，不含 runtime/tools/data/模型权重；适用于此前原始 v0.4.2 去模型包/含模型完整包与验证码修复版。上一轮 `MoeFlow-R15-patch-r32-timeout-fix.zip` 已合并并移除。本轮未重新导出含模型完整包。
- 历史说明：R31→R32 的旧无模型覆盖升级包 `MoeFlow-R15-patch-r32-nomodels.zip` 与上一轮 `MoeFlow-R15-patch-r32-timeout-fix.zip` 已从 Release 移除；含模型完整包仍只通过正式分发渠道提供。

## [0.4.1] — 2026-12-30

**0.4.0 的修正版本（R31）**，首个公开客户端源码发布。

### 新增
- 设置页新增「生成式修图」算力设置（设备 / CPU 线程数），本地持久化；新增 `GET/PUT /local/v1/export-browser/whiten/generative/settings`。
- 新增模型下载/校验脚本 `scripts/download_models.ps1` 与完整模型下载表、许可说明。

### 修复
- 导出浏览左上显示控制（涂白三态、文本框标点、译文显示）跨页面/退出/重启保持。
- 低置信度掩膜确认与「跳过/覆盖」确认弹窗改为视口级固定定位，按钮始终可见、目标列表自身滚动。
- 流程预设保存/加载不再丢失 `options.glossary` 等字段；步骤配置 v3 的 prompt profile 与覆盖项可见；翻译提示词统一加入按语义/语气适当换行要求。
- 统一版本号为 `0.4.1`，同步 R31 冻结的前端构建。

### 发布与文档
- 新增公开仓库 README、MIT LICENSE、第三方许可汇总（含 PyMuPDF AGPL、Font Awesome CC-BY-4.0、ABeeZee OFL 等披露）、架构/开发/安全文档。
- 公开仓库移除模型权重、`.venv`、`node_modules`、`.demo`、用户数据、test fixtures 与内部打包脚本。

## [0.4.0] — 未单独公开发布（0.4.1 的基准）

包含 R27–R30 的客户端能力：

- R27：hybrid 作为独立方法层按框管理，PSD 导出同步层状态。
- R28：导出预览可显示文本框线与框序号。
- R29：右栏简化为「图层组」视图与生成操作。
- R30：框/层多选、批量生成、单层删除与重新生成补回、默认层序与用户顺序、导出设置精简、进图不自动生成/落盘。
- 应用版本升级到 0.4.0；其余本地工作区、OCR/框选、LLM、自动化、导出浏览、生成式重涂实验能力见 README。

[0.4.1]: https://github.com/masiro-moe/moeflow-client/releases/tag/v0.4.1
[0.4.2]: https://github.com/masiro-moe/moeflow-client/releases/tag/v0.4.2
[0.4.3]: https://github.com/masiro-moe/moeflow-client/releases/tag/v0.4.3
[0.4.4]: https://github.com/masiro-moe/moeflow-client/releases/tag/v0.4.4
