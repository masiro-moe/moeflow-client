# Changelog

本项目的显著变更记录。版本号遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)；发布说明与逐项许可见 `docs/RELEASE-v0.4.2.md`（历史版本 `docs/RELEASE-v0.4.1.md`）与 `THIRD_PARTY_NOTICES.md`。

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
