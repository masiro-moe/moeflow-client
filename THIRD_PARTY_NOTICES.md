# 第三方许可与来源声明 / Third-Party Notices

本仓库的 **MoeFlow Client 源码**采用 MIT 许可（见 [`LICENSE`](LICENSE)），`tools/psd-studio` 采用 ISC 许可（见 [`tools/psd-studio/LICENSE`](tools/psd-studio/LICENSE)）。但本仓库包含或依赖的第三方组件、前端构建产物、字体与模型各自适用其原有许可；**不能把整个仓库简单描述为“仅 MIT”**。本文件汇总这些组件；模型权重不随本仓库分发（GitHub Release 的去模型完整版同样不含模型权重）。

> 本文件是工程层面的来源与许可说明，不构成法律意见。对外发布二进制包或商业使用前，请按实际分发内容逐项复核，并随附相应许可全文。

## 1. 本项目代码与前端构建

| 组件 | 位置 | 许可 / 版权 |
| --- | --- | --- |
| MoeFlow Client（Python 客户端、脚本、测试、文档） | 根目录、`src/`、`scripts/`、`tests/`、`docs/` | **MIT**，Copyright (c) 2024 MoeFlow；见 [`LICENSE`](LICENSE) |
| psd-studio（PSD 生成 CLI / 核心库） | `tools/psd-studio/` | **ISC**，Copyright (c) 2024 MoeFlow；见 [`tools/psd-studio/LICENSE`](tools/psd-studio/LICENSE) 与 `package.json` |
| MoeFlow 前端（frontend-v2） | 编译产物 `src/moeflow_client/static/web/` | **MIT**，Copyright (c) 2022 kozzzx（前端源码位于私有 monorepo `masiro-moe/moeflow`；本仓库只带构建产物） |

## 2. Python 运行时依赖

`requirements.txt`、`pyproject.toml` 的直接依赖如下（版本为 0.4.3 验证环境中的解析结果；仓库本身不打包这些包）：

| 包 | 版本（验证环境） | 许可 | 备注 |
| --- | --- | --- | --- |
| `fastapi` | 0.168.4 | MIT | Web 框架 |
| `uvicorn` | 0.58.0 | BSD-3-Clause | ASGI 服务器 |
| `python-multipart` | 0.0.37 | Apache-2.0 | multipart 上传 |
| `pillow` | 13.0.0 | MIT-CMU | 图像处理 |
| `pywebview` | 6.2.1 | BSD-3-Clause | 桌面窗口；Windows 后端另用 `pythonnet`（MIT） |
| `pydantic` | 2.14.4 | MIT | 数据校验 |
| `fonttools` | 4.69.1 | MIT | 字体解析 |
| `pymupdf` | 2.3 | **AGPL-3.0 或 Artifex 商业许可（双许可）** | PDF / 电子书导入；见下方重要提示 |
| `httpx` | 0.29.0 | BSD-3-Clause | HTTP 客户端 |
| `opencc-python-reimplemented` | 0.1.7 | Apache-2.0 | 简繁转换 |
| `onnxruntime`（可选 `detect` extra） | 1.32.0 | MIT | 本地检测 / 生成式推理 |
| `onnxruntime-directml`（可选 `ocr` extra） | 1.24.4 | MIT | Windows 上 OCR/检测的 DirectML 后端（含 CPU EP） |
| `pyclipper`（可选 `ocr` extra） | 1.4.0 | MIT | OCR 后处理 |
| `opencv-python-headless`（可选 `ocr` extra） | 5.1.0.95 | Apache-2.0 | OCR / 字体匹配 |
| `PyYAML`（可选 `ocr` extra） | 6.0.5 | MIT | OCR 配置读取 |
| `pytest`（测试） | 9.2.0 | MIT | 仅测试 |

主要传递依赖包括 `starlette`（BSD-3-Clause）、`anyio`（MIT）、`pydantic-core`（MIT）、`pythonnet`（MIT）、`numpy`（BSD-3-Clause 等）、`PyMuPDF` 的二进制组件等。安装后各包的 `*.dist-info` 中包含完整元数据与许可文件。

> **⚠️ PyMuPDF 许可提示**：PyMuPDF 采用 **GNU AGPL-3.0 或 Artifex 商业许可**。本仓库仅以 MIT 许可其自身代码，不改变 PyMuPDF 的许可。若分发包含 PyMuPDF 的便携包/安装包，需遵守 AGPL-3.0 的对应义务，或另行取得 Artifex 商业授权；商业闭源分发前请务必进行法务评估。若不需要 PDF/电子书导入，可评估移除该依赖的构建方式。

> 若分发自带 Python 运行时/依赖的便携包，请同时随附 Python 自身的 LICENSE 及各依赖 `dist-info` 中的许可文件。

## 3. Node.js 与 psd-studio 依赖

- **psd-studio**：ISC（本仓库 `tools/psd-studio/LICENSE`）。它仅在被调用时由本机 Node.js 运行；`node_modules`、Node.js 运行时均不随本仓库分发。
- **npm 依赖**：`@napi-rs/canvas`（MIT）、`adm-zip`（MIT）、`ag-psd`（MIT）、`jpeg-js`（BSD-3-Clause）、`pngjs`（MIT）；传递依赖包括 `base64-js`（MIT）、`pako`（MIT AND Zlib）与 `@napi-rs/canvas-*` 平台二进制（MIT）。详见 [`tools/psd-studio/THIRD_PARTY_NOTICES.md`](tools/psd-studio/THIRD_PARTY_NOTICES.md)。首次运行请执行 `npm ci`，完整许可文本在安装后的各包中。
- 若分发包含 Node.js 运行时的便携包，请随附 Node.js 的 LICENSE（Node.js 主要采用 MIT 等许可，详见其发行包）。

## 4. 前端构建产物（`static/web/`）

`src/moeflow_client/static/web/` 是 `frontend-v2` 的编译产物，包含 React、Ant Design、Fort Awesome、axios、Redux Toolkit、xsai 等直接依赖及其传递依赖。直接依赖的解析版本与许可见 [`docs/licenses/FRONTEND_DEPENDENCIES.md`](docs/licenses/FRONTEND_DEPENDENCIES.md)。

需要特别留意的项目：

- **Font Awesome Free**（`@fortawesome/free-*` 图标包）：**CC-BY-4.0 AND MIT**。分发时需保留署名（<https://fontawesome.com/license/free>）。
- **`react-use`**：Unlicense；**`@zip.js/zip.js`、`qs`、`react-intl`**：BSD-3-Clause；**`zod-to-json-schema`**：ISC；其余直接依赖多为 MIT。
- **ABeeZee 字体**：构建产物中的 `assets/Label-Number-*.ttf` 是 ABeeZee 的子字体，采用 **SIL Open Font License 1.1**；版权行与许可全文见 [`docs/licenses/ABeeZee-OFL.txt`](docs/licenses/ABeeZee-OFL.txt)。
- **品牌素材**：logo、吉祥物、默认头像等属于 MoeFlow 前端资产；本仓库不对其另行主张第三方许可。再分发前请由前端源仓库确认资产来源与授权。
- **完整许可文本**：本仓库未逐一收录前端所有 npm 包（含传递依赖）的许可全文。若分发含 `static/web` 的二进制包，建议从 monorepo 的 `frontend-v2` 构建环境收集完整第三方许可文本并随附；锁文件（`pnpm-lock.yaml`）与各 `node_modules/<pkg>/LICENSE*` 是权威来源。

## 5. 模型（不随本仓库分发）

| 模型 | 用途 | 上游 | 许可 |
| --- | --- | --- | --- |
| RT-DETRv2 comic text and bubble detector | 文本块 / 气泡检测 | [`ogkalu/comic-text-and-bubble-detector`](https://huggingface.co/ogkalu/comic-text-and-bubble-detector) | Apache-2.0 |
| PP-OCRv6 medium det / rec | OCR 文本检测 / 识别 | [`PaddlePaddle/PP-OCRv6_medium_det_onnx`](https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_det_onnx)、[`PP-OCRv6_medium_rec_onnx`](https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_rec_onnx) | Apache-2.0 |
| Korean PP-OCRv5 mobile rec | 韩语 OCR | [`PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx`](https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx) | Apache-2.0 |
| LaMa-Manga fp16 ONNX（实验性） | 生成式重涂 | [`Liiesl/lama-manga-onnx-quant`](https://huggingface.co/Liiesl/lama-manga-onnx-quant)（派生自 `mayocream/lama-manga-onnx` → `dreMaz/AnimeMangaInpainting` → LaMa） | Apache-2.0 链 + AnimeMangaInpainting MIT 声明 |
| LaMa-Manga fp16 DirectML 兼容版（R32，可选；非上游原样） | DirectML GPU 下的生成式重涂 | 由本项目从 fp16 模型做权重不变的图变换生成（`scripts/build_lama_dml.py`）；正式分发渠道的含模型完整包已包含（GitHub Release 去模型完整版不含） | 与 fp16 相同：Apache-2.0 链 + AnimeMangaInpainting MIT 声明 |

- 下载地址、大小、SHA-256 与运行时路径见 [`docs/models/README.md`](docs/models/README.md)。
- 许可与来源全文见 [`docs/models/THIRD_PARTY_MODEL_NOTICES.md`](docs/models/THIRD_PARTY_MODEL_NOTICES.md)，LaMa 专项见 [`docs/models/lama-manga/`](docs/models/lama-manga/)。
- Apache-2.0 仅覆盖模型权重/代码本身，不构成对训练数据权利的保证；LaMa-Manga 为实验性模型，上游未完整披露训练数据，商用前请法务复核。

## 6. 未随仓库分发的内容

本仓库**不包含**：模型权重（`*.onnx` 等）、Python/Node.js 运行时、`node_modules`、`.venv`、`.demo` / `.seed-test` 等工作数据、用户字体或图片、测试用真实页面/字体库快照、任何令牌/密钥。`.gitignore` 已阻止常见误提交；任何再分发时请勿把本地数据或模型权重混入源码包。

## 7. 商标与免责

- 上游项目名称与标识（PaddleOCR、PaddlePaddle、RT-DETR、Font Awesome、LabelPlus、Adobe、Photoshop 等）为其各自权利人的商标或名称；本声明仅为来源署名，不表示任何上游对本项目的认可或背书。
- 除适用法律要求或书面同意外，本仓库及其第三方组件按 **“AS IS”** 基础提供，不附带任何明示或默示担保。
- 使用本工具处理图片、文本、字体或模型输出时，请确保你拥有相应素材与模型使用所需的权利；具体到你的分发/商业场景，请咨询专业法律意见。
