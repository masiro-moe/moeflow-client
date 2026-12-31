# 开发与贡献说明

面向想运行测试、重建前端静态产物或准备发布的人。命令默认在仓库根目录（Windows PowerShell）执行。运行要求见根 [README](../README.md)。

## 1. 环境

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
# 可选：本地 OCR / 框选 / 生成式重涂（Windows）
.\.venv\Scripts\python.exe -m pip install -e ".[ocr]"
```

- `onnxruntime` 与 `onnxruntime-directml` 都提供 `onnxruntime` 模块，按环境二选一，不要同时安装。
- 版本信息：Python 3.11+；Node.js 18+（仅 PSD）。

## 2. 测试

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

- 大多数测试为离线 ASGI / mock 测试，不需要模型、浏览器或网络。
- 需要外部条件的测试会自动 skip：
  - 模型：`models/rtdetr/detector.onnx`、`models/ppocr/medium/...`（见 [models/README.md](models/README.md)）；
  - 真实页面与 POC 素材：通过环境变量指定，例如 `MOEFLOW_DETECT_REAL_PAGES`、`MOEFLOW_WHITEN_TONE_SYNTH_DIR`、`MOEFLOW_WHITEN_HYBRID_RD_DIR`、`MOEFLOW_FONT_SAMPLE_DIR`、`MOEFLOW_REAL_FONT_DIR`、`MOEFLOW_REAL_EPUB`、`MOEFLOW_OCR_SMOKE_PAGE`；
  - 真字体：`MOEFLOW_FONTS_*` / 本机 `fonts/` 与系统字体（`C:\Windows\Fonts\msgothic.ttc`、`meiryo.ttc` 等）；
  - Node / psd-studio：需要 `node_modules` 可用（默认探测 `tools/psd-studio`，或 `MOEFLOW_PSD_STUDIO_DIR` / `MOEFLOW_PSD_NODE`）。
- 公开仓库不包含用户数据类 fixtures（真实页面裁剪、字体库快照、OCR 页面捕获），并移除了依赖它们的测试文件；缺少真实素材的用例会 skip，不会伪造通过。

PSD 工具链测试：

```powershell
cd tools\psd-studio
npm ci
npm test
```

部分回归测试依赖内部 POC 素材（不在公开仓库）；缺失时 skip。测试不应写入仓库中的用户数据目录。

## 3. 运行

```powershell
# 窗口模式（环境变量 MOEFLOW_PYTHON 可指定 python.exe；默认 .venv）
.\run.ps1
# 显式数据目录 / 只起 HTTP
.\run.ps1 -DataDir .\.demo -ServeOnly
# 直接模块方式
.\.venv\Scripts\python.exe -m moeflow_client --serve-only --data-dir .\.demo
```

- 数据目录中的 `.demo/`、`app.db`、`config.toml`、`secrets.json`、`exports/` 等不要提交；公开仓库的 `.gitignore` 已覆盖常见项。
- `MOEFLOW_PACKAGE_ROOT` 指向源码/包根以定位数据目录指针；仅在需要时设置。
- 演示数据：`scripts/seed_demo.py` / `scripts/seed_client_workspace.py`（会写入你指定的数据目录，默认 `.demo`）；这些是生成脚本，不包含真实用户数据。

## 4. 重建前端静态产物

`src/moeflow_client/static/web/` 已包含 0.4.5 的 R35 构建（含客户端在线项目列表分页/搜索/状态标签/上下文恢复、在线工作区原地刷新与懒镜像准备、同步状态显示修正、自动化已选范围导出，以及此前 0.4.4 的字体字重、PSD 逐框结构、自动化涂白/已选、在线项目 PSD 本地镜像导出等累积改动；不含 `.map`）。修改前端需要：

1. 在私有 monorepo `masiro-moe/moeflow` 的 `frontend-v2` 中构建 production 产物（Vite `build` 目录）；
2. 在本仓库运行：

```powershell
.\.venv\Scripts\python.exe scripts\install_frontend_v2.py --source ..\moeflow\frontend-v2\build
```

脚本会：

- 复制构建产物（默认跳过 `*.map`，`--with-maps` 可保留）；
- 把 `index.html` 中的 `/assets/...`、`/static/...` 重写为 `/ui/...`；
- 校验引用的资源存在；
- 写入 `moeflow-build.json`（来源、构建时间、文件数、index SHA-256）。

> 请不要手工编辑 `static/web/assets/*`；通过 monorepo 构建 + 安装脚本更新。公开仓库的 `static/web/moeflow-build.json` 的 `source` 字段已脱敏为相对路径。

## 5. 模型与字体（开发/测试）

- 下载模型：`.\scripts\download_models.ps1`（校验 SHA-256）；或参考 [models/README.md](models/README.md)。模型不提交。
- 生成式修图的 DirectML 兼容模型（可选）：从已下载的 fp16 模型运行 `scripts/build_lama_dml.py` 生成（需 `onnx`；`--verify` 另需 onnxruntime），输出到 `models/lama-manga/lama-manga_fp16_dml.onnx`；不提交模型权重。
- 字体识别默认使用系统/用户字体目录或客户端字体库，不需要 Gakusan。仅旧 Gakusan 双目录兼容路径需要用户自备字体并通过 `MOEFLOW_FONT_RECOGNITION_KANJI_DIR` / `MOEFLOW_FONT_RECOGNITION_KANA_DIR` 显式指定；不要提交商业字体。
- 测试用真实素材由环境变量指定，不随仓库分发。

## 6. 便携打包（维护者内部）

本公开仓库不包含内部便携打包器（会收集 Python/Node 运行时、依赖、可选模型与 psd-studio 的 `node_modules`）。维护者构建 Windows 便携包时：

- 使用内部打包工具，以 `--without-models` 生成**去模型完整包**（含完整 Python runtime / site-packages / 应用 / `static/web` / psd-studio / `node.exe` / 空 `data/`），并剔除第三方依赖自带的 `.onnx` 资源与 source map，确保全包无模型权重、无 `.onnx`、无 `.map`；
- v0.4.2 起的 GitHub Release 主资产应为该去模型完整包（附带 `.sha256`），不再以覆盖升级包（overlay）替代完整包；同时可提供适用于上一版本客户端的累积补丁；模型权重不进入任何公开资产；
- 不要把模型权重、`.venv`、`node_modules`、用户数据或测试 fixtures 提交到 Git 或 Release 源码包；
- 分发二进制包前，随附 Python/Node 及各依赖的许可文件，并重新评估 **PyMuPDF AGPL-3.0** 义务；若包含前端构建，附上前端第三方许可文本；
- 建议同时提供 `.sha256` 校验文件（Release 资产应单独命名、清晰标注是否含模型）。

## 7. 发布/版本流程（建议）

1. 更新 `src/moeflow_client/__init__.py` 的 `__version__` 与 `pyproject.toml` 的 `version`；
2. 更新 `CHANGELOG.md` 与 `docs/RELEASE-vX.Y.Z.md`；
3. 确认 `static/web` 来自对应前端构建（R33 已刷新；`moeflow-build.json` 记录时间与 index 哈希）；
4. 运行测试与敏感文件扫描：确认没有模型权重、用户数据、密钥、`.demo`、`.venv`、`node_modules`、`*.map`；
5. 提交并打 annotated tag；推送 `main` 与 tag；在 GitHub 创建 Release（明确说明资产是可直接运行的**去模型完整客户端**而非覆盖升级包、不含模型、模型下载放置方式与许可/校验方式）；
6. Release 上传去模型完整包与 `.sha256`，并确认旧 overlay 不再作为主资产；内部/历史 overlay 不替代完整包，不要把模型权重放进任何公开资产；
7. 发布后核对远端 `main` / tag 指向与 Release 资产大小/SHA-256 一致，并确认 `README.md` 与 `docs/RELEASE-vX.Y.Z.md` 没有“Release 只有 overlay / 完整包不发布”的过期表述。

## 8. 安全/隐私检查清单

- 不提交 `<data_dir>`、`.demo/`、`.seed-test/`、`*.db`、`config.toml`、`secrets.json`、`llm_profiles.json`、`data_location.txt`；
- 不提交 `*.onnx` 等模型权重、商业字体、用户图片、真实页面/字体库/OCR 捕获；
- 不在测试中使用真实令牌/账号；测试使用 mock；
- 分享日志/截图前检查是否包含路径、服务器地址、令牌、Cookie 或用户内容。

## 9. 许可注意

- 代码贡献按 MIT（客户端）/ ISC（psd-studio）许可；不要引入与现有许可不兼容的代码或素材。
- 新增依赖时更新 `THIRD_PARTY_NOTICES.md`（以及相关许可文件）；注意 PyMuPDF 的 AGPL 边界。前端依赖变化需重新生成 `docs/licenses/FRONTEND_DEPENDENCIES.md` 并检查 Font Awesome / 字体等特殊许可。
