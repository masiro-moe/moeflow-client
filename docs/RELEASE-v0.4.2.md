# MoeFlow Client v0.4.2（R32 修正版）

- **发布日期**：2026-12-30
- **仓库**：<https://github.com/masiro-moe/moeflow-client>
- **Tag**：`v0.4.2`
- **版本**：`moeflow_client.__version__ = "0.4.2"`，`pyproject.toml` = `0.4.2`；前端构建为 **1.2.1**
- **性质**：0.4.1 的修正版本；**同日重建仍为 v0.4.2**（重建版额外删除了「生成式修图」设置页 DirectML 可用时的绿色提示框）
- **许可**：客户端代码 MIT；psd-studio ISC；第三方依赖、前端构建产物、字体与模型适用各自许可（见 [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md)）

## 概要

0.4.2（R32）是 0.4.1 的修正版本，涵盖回滚准入、上传速度、生成式修图 GPU、字体识别默认行为、在线图片/头像、登录身份显示与同步安全修复。

本版本为**源码发布**：仓库与 GitHub 自动生成的源码包**不包含任何模型权重**；完整客户端便携包与模型权重不随 GitHub 发布。GitHub Release 资产仅为**无模型覆盖升级包**（见下文）。

## 0.4.2 主要修复与改进（R32）

### 1. 回滚按钮新规则
- 只有上传成功后 **10 分钟内**、本地无改动、线上协作无新修改时，回滚按钮才显示且可回滚；不可用时整块不渲染。
- 本地编辑/dirty/待同步、超时、服务端 dry-run blockers、导出/线上修改等都会取消回滚；4xx 业务码、message、blockers、hint 原样透传，5xx 明确映射为 502。
- 窗口锚点使用 `journal.completed_at`，可用 `MOEFLOW_ROLLBACK_FRESH_WINDOW_MINUTES` 调整。

### 2. 上传同步提速
- 原文/译文改为批量接口、首次上传去掉冗余清理、图片 3 路有界并发；20 页/120 框/120 译文基准：**227.15s / 408 请求 → 42.03s / 68 请求（约 5.4×）**，带校对/选定 38.45s。
- 修复带校对/选定译文 PUT 漏带 `X-MoeFlow-Import`、导致同页下一次写 409 与回滚被阻断的旧缺陷。
- 代理为显式 opt-in；默认直连。

### 3. 生成式修图 GPU 与设置页提示
- 根因：LaMa-Manga 的 FFC 使用 rank-5 B 的 MatMul，DirectML 只支持 ≤4 维。
- 新增权重不变的图变换兼容模型 `lama-manga_fp16_dml.onnx`（仅把 5 维 MatMul 展平后再还原）；`auto` 在 DML provider + 兼容模型可用时优先 GPU，初始化/推理失败自动回退 CPU。
- 本机 GTX 1070 实测：真实页 2 窗口 DML 0.885s vs CPU 2.921s（约 3.3×），视觉差异 ≤1/255 RGB；CPU 上与原模型输出一致。
- 删除「生成式修图设置」顶部蓝色提示框；**同版本重建版也删除了 DirectML 可用时的绿色提示框**（「DirectML 可用（CPU 兜底）」），其它警告/错误/回退提示保留。

### 4. 字体识别默认行为修正（重要）
- **不需要 Morisawa Gakusan / Gakusan Kana 字体**。字体识别默认从本机字体目录读取候选：Windows 系统字体目录（`%WINDIR%\Fonts`）+ 当前用户字体目录；也可使用「字库管理 → 字体目录设置」中指定的原文字体目录，或已导入的原文字体库。
- 删除了旧版本对 `Gakusan` 测试目录的硬编码默认依赖；未设置原文字体目录、字体库为空时不再检查/报错 Gakusan，而会扫描系统/用户字体目录。
- 旧 Gakusan 双目录仅作为**显式可选兼容路径**保留：只有设置 `MOEFLOW_FONT_RECOGNITION_KANJI_DIR` / `MOEFLOW_FONT_RECOGNITION_KANA_DIR` 时才会读取；本仓库不包含这些商业字体。
- 若之前显式设置过一个已不存在的原文字体目录，客户端会提示该目录不存在；在「字体目录设置」留空即可改用系统字体目录。

### 5. 在线项目图片 / 头像加载
- 根因：生产 Cloudflare 热链保护对客户端 WebView 的本地 Referer（`http://127.0.0.1:<port>/ui/`）返回 403；用户头像、团队头像同样位于 `/storage/`。
- 修复：客户端本地 HTML 响应加 `Referrer-Policy: no-referrer`；`/storage` 本地反代剥掉 `Referer`/`Origin`（`/api` 不变）；前端在客户端运行时将 `/storage/...` 绝对地址归一为同源 `/storage/...`，覆盖文件列表、图片查看、预览、排版预览、安全检测、导出链接、用户/团队头像与 session 头像。
- 修复后在线项目图片与用户/团队头像可正常加载，导出 zip 经代理仍保留 `Content-Disposition: attachment`。

### 6. 登录身份显示
- 登录后侧栏左下角与「上传与同步」账号卡、页面顶栏显示线上用户名与真实头像；未登录/离线仍显示本地译者/默认头像。
- 支持 legacy token 首次自动 refresh；退出登录后即时回退本地身份。

### 7. 同步安全修复（务必升级）
- 修复打开线上项目时 `manual_sync` 把在线项目的**本地只读镜像**误判为“本地有未上传页面”，自动重传并覆盖线上原图的问题。
- 修复方式：识别只读镜像（`mode=mirrored` + `online_project_map` + 非本地上传项目 + 无上传 journal），在入队、对账、实际推送三层跳过；旧版本残留的 pending 行在推送前也会被丢弃。
- **旧客户端 0.4.1 及更早版本仍含该风险**：升级前不要用旧客户端打开线上项目做验证。若曾在旧客户端打开过线上项目，请升级后检查线上项目图片文件是否被意外替换，并按备份/官方说明处理。

## 字体识别说明（对旧文档的更正）

旧版文档曾把 Gakusan 字体写成字体识别的必备前置，并给出 `fonts/Gakusan` 放置路径。这只对应 0.4.1 及更早的旧行为，**不再适用于 0.4.2**：

- 默认字体识别从系统/用户字体目录读取，**无需 Gakusan**，也无需把字体放到 `fonts/Gakusan`。
- `fonts/Gakusan` 仅属于旧版双目录兼容路径；该路径现在只有在显式设置上述环境变量时启用，且本仓库不分发商业字体。

## 模型与 DirectML 兼容模型

- 仓库与 GitHub Release **不包含模型权重**。OCR/框选/原始 LaMa 权重的下载地址、大小、SHA-256 见 [`docs/models/README.md`](models/README.md)，可用 `scripts/download_models.ps1` 下载校验。
- R32 新增的 `lama-manga_fp16_dml.onnx`（110,404,318 B；SHA-256 `e7aea310ae76374941426b56a51abf18c930d1899be8e8ef3ea717575d008fe3`）是对 fp16 模型做权重不变图变换的兼容版；**官方完整便携包已随附**，不随本仓库或 GitHub Release 分发。
- 仅从源码运行且没有该文件时，生成式修图自动使用 CPU；需要 GPU 时可运行公开脚本 [`scripts/build_lama_dml.py`](../scripts/build_lama_dml.py) 从已下载的 fp16 模型生成（需 `onnx`；`--verify` 另需 onnxruntime）。详细说明见 [`docs/models/README.md`](models/README.md)。

## GitHub Release 资产（v0.4.2）

- `MoeFlow-R15-patch-r32-nomodels.zip`：**3,578,131 B**，SHA-256 `55d5881c5936f47bed407074663e6c1ba7bc10be9be37122a4e24474a1c03259`
  - **0.4.1 → 0.4.2 的无模型覆盖升级包**（v0.4.0 用户请先应用 R31 补丁）。
  - 包含 `app/`、`BUILD-INFO.json`、`使用说明.txt`、升级说明、`overlay-r32-nomodels-manifest.json` 以及更新后的 LaMa 模型声明；**不含 `models` 权重（*.onnx）、`runtime/`、`tools/`、`data/`**。
  - 不包含 DirectML 兼容模型：升级后生成式修图默认走 CPU；GPU 需官方完整包或自行用构建脚本生成兼容模型。
- GitHub 自动生成的 Source code (zip/tar.gz)：源码，不含模型权重。
- **完整客户端便携包**（约 722.4 MB，含模型与 DML 兼容模型）不随 GitHub 发布；请通过正式分发渠道获取。

## 验证摘要

- 前端最终构建：全量 Jest **185 suites / 3087 tests passed**；`tsc --noEmit` 122 个既有错误（改动文件新增 0）。
- 客户端全量 pytest（代码冻结后）：1567 项 = 1558 passed / 8 skipped / 1 timing flake（`test_pull_sync_probe.py::test_daemon_probes_until_remote_changes` 高负载计时抖动，单跑通过）；R32 新增/定向回归（含 manual_sync 只读镜像防护 3 项、P0 网络客户端守卫、上传批量、回滚、代理/前端等）全部通过。
- 公共仓库内运行：R32 核心测试子集 **64 passed**；扩展套件（字体识别、上传/回滚、手动同步、pull 同步、在线项目映射等）**193 项 0 失败 / 5 skipped**（仅 Windows/真实素材测试按预期 skip）。

## 升级与回退

1. 关闭客户端（包括窗口与本地服务）。
2. 选择方式：
   - 已安装 **0.4.1**：解压 `MoeFlow-R15-patch-r32-nomodels.zip` 覆盖到客户端根目录；
   - **0.4.0**：先应用 R31 无模型升级包，再应用本包；
   - 全新安装：使用正式分发渠道的完整便携包，或按 [`docs/DEVELOPMENT.md`](DEVELOPMENT.md) 从源码运行并下载模型。
3. 重新启动；建议保留数据目录备份。
4. 回退：关闭客户端后，用归档的 0.4.1 完整包重新解压（不删除 `models/runtime/data`），或保留旧 `app/`、`BUILD-INFO.json`、`使用说明.txt` 后再覆盖本包。

## 已知限制

- DirectML GPU 需要可选兼容模型；没有时自动 CPU（功能可用、速度较慢）。
- 回滚仅限上传成功后 10 分钟窗口且无本地/线上修改；已成功导出或服务端 blocker 也会取消回滚。
- 若历史设置中显式把原文字体目录指向不存在的路径，仍会提示该目录无效；留空即可使用系统字体目录。
- 测试/文档/许可仍以各上游声明为准；LaMa-Manga 上游训练数据披露不完整，商业发行前请法务复核。
- 本仓库为源码发布；可执行包与 tag 未做代码签名/GPG 签名，请只从本仓库与官方 Release 获取。
