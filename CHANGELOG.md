# Changelog

本项目的显著变更记录。版本号遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)；发布说明与逐项许可见 `docs/RELEASE-v0.4.1.md` 与 `THIRD_PARTY_NOTICES.md`。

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
