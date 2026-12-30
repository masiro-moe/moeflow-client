# MoeFlow Client v0.4.2（R32 修正版；验证码超时修复重建）

- **发布日期**：2026-12-30
- **仓库**：<https://github.com/masiro-moe/moeflow-client>
- **Tag**：`v0.4.2`
- **版本**：`moeflow_client.__version__ = "0.4.2"`，`pyproject.toml` = `0.4.2`；前端构建为 **1.2.1**
- **性质**：0.4.1 的修正版本；**同日再次重建仍为 v0.4.2**（此前同日重建已删除「生成式修图」设置页 DirectML 可用时的绿色提示框；本次重建修复登录验证码超时等待与错误提示）
- **许可**：客户端代码 MIT；psd-studio ISC；第三方依赖、前端构建产物、字体与模型适用各自许可（见 [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md)）

## 概要

0.4.2（R32）是 0.4.1 的修正版本，涵盖回滚准入、上传速度、生成式修图 GPU、字体识别默认行为、在线图片/头像、登录身份显示、同步安全修复，以及本次同日再次重建的登录验证码超时修复。

本版本**代码与 GitHub 自动生成的源码包不包含任何模型权重**。GitHub Release 提供**去模型完整客户端** `MoeFlow-R15-win-x64-nomodels.zip`：含完整便携 runtime、应用、前端与 PSD 工具链，解压即可直接运行，但**不含任何模型权重**（不是覆盖升级包）；含模型的完整便携包仍只通过正式分发渠道提供（见下文）。

同日再次重建（版本号仍为 0.4.2）：GitHub Release 已用包含验证码超时修复的**去模型完整客户端**覆盖；并为已安装上一版 v0.4.2 的用户额外提供覆盖更新小补丁 `MoeFlow-R15-patch-r32-timeout-fix.zip`。本轮没有重新导出含模型完整包，上一版 v0.4.2 含模型包可直接应用该小补丁。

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

### 8. 登录验证码超时修复（同日再次重建）
- **现象**：部分慢网络用户在上传与同步页获取验证码时看到“请求超时，请检查服务器地址与网络”；但生产日志显示 `POST /v1/captchas` 最终返回 200，且该客户端没有发出登录请求。账号状态经核对正常。
- **根因**：前端本地接口的等待上限过短——验证码 20 秒、登录 30 秒，而后端 `ServerClient` 单次上游超时默认 60 秒。慢网络下验证码在 20 多秒后才返回，前端已先 `AbortController.abort()`，显示通用“请求超时”，用户反复重试仍卡在登录前。
- **前端等待上限**：验证码 / 登录态刷新 70 秒；登录 / 上传预检 / 创建上传会话 / 回滚 140 秒；上传目标列表 200 秒。后端单次上游超时默认仍为 60 秒。
- **清晰错误提示**：验证码上游超时返回 504 `CAPTCHA_TIMEOUT`，界面显示“验证码超时，请检查服务器地址与网络后重试。”；连接失败返回 502 `CAPTCHA_UNREACHABLE`，界面显示“无法获取验证码，请检查服务器地址与网络后重试。”。不再显示 `HTTP 0 POST /v1/captchas: 上游超时: timed out` 这类技术细节；前端本地等待超时的兜底也映射为“验证码超时”文案。
- **回归验证**：25 秒慢上游仿真验证码成功加载、无超时错误；短上游超时仿真界面显示上述清晰文案；覆盖更新补丁应用到上一版 v0.4.2 后启动验证同样显示该文案。版本号保持 0.4.2、前端保持 1.2.1。

## 字体识别说明（对旧文档的更正）

旧版文档曾把 Gakusan 字体写成字体识别的必备前置，并给出 `fonts/Gakusan` 放置路径。这只对应 0.4.1 及更早的旧行为，**不再适用于 0.4.2**：

- 默认字体识别从系统/用户字体目录读取，**无需 Gakusan**，也无需把字体放到 `fonts/Gakusan`。
- `fonts/Gakusan` 仅属于旧版双目录兼容路径；该路径现在只有在显式设置上述环境变量时启用，且本仓库不分发商业字体。

## 模型与 DirectML 兼容模型

- 本仓库与 GitHub Release 的去模型完整版**不包含任何模型权重**。OCR/框选/原始 LaMa 权重的下载地址、大小、SHA-256 见 [`docs/models/README.md`](models/README.md)，可用 `scripts/download_models.ps1` 下载校验；下载后按文档目录结构放到客户端根目录 `models/`。
- R32 新增的 `lama-manga_fp16_dml.onnx`（110,404,318 B；SHA-256 `e7aea310ae76374941426b56a51abf18c930d1899be8e8ef3ea717575d008fe3`）是对 fp16 模型做权重不变图变换的兼容版；**正式分发渠道的含模型完整包已随附**，不随本仓库或 GitHub Release 分发（GitHub 去模型完整版不含）。
- 仅从源码运行或使用 GitHub 去模型完整版且没有该文件时，生成式修图自动使用 CPU；需要 GPU 时可运行公开脚本 [`scripts/build_lama_dml.py`](../scripts/build_lama_dml.py) 从已下载的 fp16 模型生成（需 `onnx`；`--verify` 另需 onnxruntime）。详细说明见 [`docs/models/README.md`](models/README.md)。

## GitHub Release 资产（v0.4.2）

- `MoeFlow-R15-win-x64-nomodels.zip`：**249,553,533 B（238.0 MB）**，SHA-256 `3aa9d0d384c8f621be55ab146840423b90f6d87d2db867cf91dfe0df6e8b4bcf`
  - **v0.4.2 去模型完整客户端**，解压后即可直接运行；**不是仅覆盖升级包**。
  - 包含完整便携 Python 3.11 runtime 与 site-packages、应用（v0.4.2）、最终 R32 前端 `static/web`（1.2.1）、psd-studio 与 `node.exe`、空 `data/`；解压后 10,086 个文件 / 611.7 MB。双击 `启动 MoeFlow 测试版.cmd` 即可；不需要系统 Python/Node。
  - **不含任何模型权重（全包无 `.onnx`）**。为满足去模型要求，也剔除了第三方依赖自带的 `.onnx` 资源（PyMuPDF 版面/OCR 资源、onnx/onnxruntime 测试样例）与 psd-studio 第三方 `.map`；MoeFlow 客户端不使用这些第三方可选资源，PDF 导入/渲染、界面与 PSD 导出均已验证正常。详见包内 `使用说明.txt` 与 `BUILD-INFO.json` 的 `excluded.embedded_third_party_model_assets`。
  - 模型不在包内：OCR / 框选 / 生成式重绘需按 [`docs/models/README.md`](models/README.md) 下载并放到解压目录的 `models/` 后重启，或使用正式分发渠道的**含模型完整包**。R32 的 DirectML 兼容模型也不在包内：CPU 可用；GPU 需自备或按 [`scripts/build_lama_dml.py`](../scripts/build_lama_dml.py) 生成。
  - 同名 `.sha256` 随 Release 提供；下载后请核对 SHA-256。
- `MoeFlow-R15-patch-r32-timeout-fix.zip`：**566,066 B（0.54 MB）**，SHA-256 `9c671739365e4a6dc80886f4b219e4d47ac48f92e2f737cb3cada83b53e21f85`
  - **适用于上一版 v0.4.2 的覆盖更新小补丁**：上一版去模型完整包（SHA-256 `7d4b7810…`）或含模型完整包（SHA-256 `ccd0ab0f…`）的 `app/` 源码与前端相同，均可使用。
  - 只含本次验证码超时修复涉及的 `server_session.py`、对应 `.pyc`、新前端 `index.html`/主资源/`moeflow-build.json`、`BUILD-INFO.json` 与 `使用说明.txt`；不含 runtime/tools/data/模型权重。解压覆盖到上一版 v0.4.2 客户端根目录即可，无数据迁移；旧前端主资源残留无害。
  - 新用户，或 0.4.1 及更早版本用户，请直接下载去模型完整包，不需要使用本补丁。同名 `.sha256` 随 Release 提供。
- GitHub 自动生成的 Source code (zip/tar.gz)：源码，不含模型权重。
- **含模型完整客户端**（`MoeFlow-R15-win-x64.zip`，约 722.4 MB，含 OCR/框选/LaMa 与 DML 兼容模型）**不随 GitHub 发布**；请通过正式分发渠道获取。**请勿把含模型的完整包上传到公开 Release。** 本轮修复未重新导出含模型完整包；上一版 v0.4.2 含模型包可应用上述小补丁。
- 历史说明：v0.4.2 首次发布的 R31→R32 无模型覆盖升级包 `MoeFlow-R15-patch-r32-nomodels.zip` 及其 `.sha256` 已从本 Release 移除，不再作为 GitHub 下载资产。当前 Release 以去模型完整客户端为主资产，并额外提供上述验证码超时修复小补丁。

## 验证摘要

- 前端最终构建：全量 Jest **187 suites / 3097 tests passed**；`tsc --noEmit` 122 个既有错误（改动文件新增 0）。
- 本轮登录/验证码定向回归：客户端 `tests/test_server_session.py` **8 passed**（含新增验证码超时/不可达清晰文案 2 项）；公共仓库同一测试文件 **8 passed**。R32 其余定向回归（manual_sync 只读镜像防护、上传批量、回滚等）沿用上一版构建的通过结果。
- UI 回归：25 秒慢上游仿真验证码成功加载、不报超时；上游短超时仿真界面显示“验证码超时，请检查服务器地址与网络后重试。”，无 `HTTP 0`/路径/异常细节；将补丁覆盖到上一版 v0.4.2 去模型包后启动，验证同样显示该文案。
- 覆盖补丁回归：上一版 v0.4.2 去模型包解压后应用 `MoeFlow-R15-patch-r32-timeout-fix.zip`，内容校验通过（无缺失/无多余，未含 `.onnx`），新增验证码文案与前端主资源均一致；旧前端主资源残留无害。
- 去模型完整客户端：`verify_package.py` 全部预期检查通过（`server_python_in_package` / `runtime_self_contained` / `webview_ready` / `fresh_db_empty` / `package_data_empty` / `psd_cli_e2e` / `psd_app_api` / `process_cleanup` / `package_unchanged` / `no_user_data_files` / `launchers_no_abs_source_path` / `no_onnx_model_files` / `no_source_maps` / `no_models_dir` 均为 PASS；`models_available` 与 `models_in_package` 按无模型包预期为 false）；启动到 health **3.4s**；全包用户数据/密钥扫描无命中。

## 下载、安装与回退

1. 从本 Release 下载 `MoeFlow-R15-win-x64-nomodels.zip` 与 `MoeFlow-R15-win-x64-nomodels.zip.sha256`，核对 SHA-256 后**完整解压**到可写目录（不要在压缩包内直接运行）。
2. 双击 `启动 MoeFlow 测试版.cmd`。首次启动会初始化空的 `data/`；如需本地 OCR / 框选 / 生成式重绘，按 [`docs/models/README.md`](models/README.md) 下载模型并放到解压目录的 `models/` 后重启（或使用正式分发渠道的含模型完整包）。
3. **已安装上一版 v0.4.2 的用户**：可下载 `MoeFlow-R15-patch-r32-timeout-fix.zip` 与 `.sha256`，核对后关闭客户端，将补丁内文件按原目录结构解压覆盖到客户端根目录（包含 runtime、app、data 的目录），重新启动即可；无需重新下载完整包，也不影响模型与数据。
4. 已有 0.4.1 / 0.4.0 用户：建议直接用去模型完整包解压到新目录，保留旧数据目录备份，并在新客户端中继续使用或迁移 `data/`；**不要再用旧客户端 0.4.1 及更早版本打开线上项目**。不要用只适用于上一版 v0.4.2 的小补丁跨版本升级。
5. 回退：关闭客户端后切回旧版本目录；回退版本 0.4.1 及更早仍含 `manual_sync` 风险，仅用于离线排查，不要用于线上项目同步。使用小补丁前可备份 `app/` 与 `BUILD-INFO.json` / `使用说明.txt`，回退时还原。请始终保留数据目录备份。

## 已知限制

- DirectML GPU 需要可选兼容模型；没有时自动 CPU（功能可用、速度较慢）。
- 回滚仅限上传成功后 10 分钟窗口且无本地/线上修改；已成功导出或服务端 blocker 也会取消回滚。
- 若历史设置中显式把原文字体目录指向不存在的路径，仍会提示该目录无效；留空即可使用系统字体目录。
- 测试/文档/许可仍以各上游声明为准；LaMa-Manga 上游训练数据披露不完整，商业发行前请法务复核。
- 本仓库以源码为主，并在 GitHub Release 提供去模型完整客户端；可执行包与 tag 均未做代码签名/GPG 签名，请只从本仓库与官方 Release 获取。
