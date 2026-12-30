# 第三方模型许可声明（Third-Party Model Notices）

**本仓库不随附任何模型权重。** 客户端在用户自行下载模型后使用下列第三方模型。模型权重/配置文件均按上游原样使用（文件内容未修改，仅按本地目录结构存放）；RT-DETRv2 与 PP-OCR 系列适用 Apache License 2.0，LaMa-Manga 适用 Apache-2.0 链并含 AnimeMangaInpainting 的 MIT 声明。除非适用法律要求或书面同意，这些模型按「AS IS」基础提供，不附带任何明示或默示的担保或条件（包括但不限于非侵权、适销性、特定用途适用性）。

来源、修订、文件大小与 SHA-256 核对日期：**2026-12-30**（Hugging Face API 与直链；本地文件哈希一致）。完整下载表见 [`README.md`](README.md)。

## 1. RT-DETRv2 comic text and bubble detector（打框 / 文本块检测）
- 上游：ogkalu/comic-text-and-bubble-detector — <https://huggingface.co/ogkalu/comic-text-and-bubble-detector>
- 修订：`16e8a622f91fabc6b5b65c96d32d1183f8843546`
- 作者/上传者：ogkalu；模型卡描述：RT-DETR-v2 r50vd 在约 11k 张 Manga / Webtoon / Manhua / Western Comic 风格图片上微调（RT-DETR/RT-DETRv2 为 Apache-2.0 项目）。
- 运行时路径：`models/rtdetr/detector.onnx`（168,481,531 B；SHA-256 `065744e91c0594ad8663aa8b870ce3fb27222942eded5a3cc388ce23421bd195`）
- 许可：Apache License 2.0
- 修改：无（与上游 LFS 对象一致）
- 上游仓库未提供 NOTICE 文件。

## 2. PP-OCRv6 medium det（OCR 文本检测）
- 上游：PaddlePaddle/PP-OCRv6_medium_det_onnx — <https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_det_onnx>
- 修订：`61323801669c338b7891481ec7bac61ce31b576a`
- 作者：PaddleOCR team（PaddlePaddle）
- 运行时路径：`models/ppocr/medium/det/inference.onnx`（62,032,837 B；SHA-256 `eb13b44b25bb36f89528b68720af8a61d9cf381176107f465db1757b65d086e1`）
- 许可：Apache License 2.0
- 修改：无（与上游 LFS 对象一致）

## 3. PP-OCRv6 medium rec（OCR 文本识别）
- 上游：PaddlePaddle/PP-OCRv6_medium_rec_onnx — <https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_rec_onnx>
- 修订：`50c7eacafc52fa7bcf4194e8cd08e46f8558504b`
- 作者：PaddleOCR team（PaddlePaddle）
- 运行时路径：
  - `models/ppocr/medium/rec/inference.onnx`（76,554,979 B；SHA-256 `9c09abf0957f7968c7586464b7397b84ad2387a0497a351af40e9acc71b673ba`）
  - `models/ppocr/medium/rec/inference.yml`（150,580 B；SHA-256 `991b700facf5b50a7de193468207d5f4255b538dde0d312ae3b7c7a9b6873129`）
- 许可：Apache License 2.0
- 修改：无（与上游对象一致）

## 4. Korean PP-OCRv5 mobile rec（韩语 OCR 文本识别）
- 上游（ONNX 转换）：PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx — <https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx>
- 修订：`5c6f574b8e2230adf4287b33e736d71b9fabd28e`
- 来源模型：PaddlePaddle/korean_PP-OCRv5_mobile_rec — <https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec>（Apache-2.0）
- 作者：PaddleOCR team（PaddlePaddle）
- 运行时路径：
  - `models/ppocr/medium/v5/korean-mobile-rec/inference.onnx`（13,418,787 B；SHA-256 `92f0b7785e64fc9090106a241cf4c1eb97472824558272751b88a2a4476d3a08`）
  - `models/ppocr/medium/v5/korean-mobile-rec/inference.yml`（96,039 B；SHA-256 `f757fa1c40e99edcf27e9cce879b93eb2a51fa46f5ef39095689b8c37dd75998`）
- 许可：Apache License 2.0
- 修改：无（与上游对象一致）

## 5. LaMa-Manga fp16 ONNX（生成式重涂，实验性）

- 运行时路径：`models/lama-manga/lama-manga_fp16.onnx`（108,818,588 B；SHA-256 `043946afd8c66db5680a76266a4fd5269149a7a91f6d45357b63fb429e340e1e`）
- 上游：`Liiesl/lama-manga-onnx-quant`（Apache-2.0）— <https://huggingface.co/Liiesl/lama-manga-onnx-quant>
  - 修订：`51d07e18caf9b1258585d3706fec8986ccbb8cfb`
  - 派生链：`mayocream/lama-manga-onnx`（Apache-2.0）→ `dreMaz/AnimeMangaInpainting`（MIT 声明）→ LaMa（Apache-2.0，<https://github.com/advimman/lama>）；ONNX 导出/量化参考 `Carve-Photos/lama`、`g-ronimo/lama`（Apache-2.0）。
  - 修改：无（与上游 `lama-manga_fp16.onnx` 一致）。
- 许可：Apache-2.0 链 + AnimeMangaInpainting MIT 声明。随附：
  - [`lama-manga/NOTICE.txt`](lama-manga/NOTICE.txt)
  - [`lama-manga/THIRD_PARTY_NOTICES.txt`](lama-manga/THIRD_PARTY_NOTICES.txt)
  - [`lama-manga/LICENSE-APACHE-2.0.txt`](lama-manga/LICENSE-APACHE-2.0.txt)
  - [`lama-manga/LICENSE-MIT-AnimeMangaInpainting.txt`](lama-manga/LICENSE-MIT-AnimeMangaInpainting.txt)
- 该模型为实验性能力：上游未完整披露训练数据来源；AnimeMangaInpainting 声明 MIT 但上游未提供单独 LICENSE 文件/版权行，本工程按上游声明整理版权行。**正式商业发行前请法务复核许可与训练数据风险，不要移除随附声明。**
- **R32 可选 DirectML 兼容版**：`models/lama-manga/lama-manga_fp16_dml.onnx`（110,404,318 B；SHA-256 `e7aea310ae76374941426b56a51abf18c930d1899be8e8ef3ea717575d008fe3`）是由本项目 [`scripts/build_lama_dml.py`](../../scripts/build_lama_dml.py) 对同一 fp16 权重做的图变换衍生版（仅将 FFC 中 rank-5 B 的 MatMul 展平后再还原，权重未修改、未重新量化），适用与 fp16 相同的上游许可链；说明同步见 [`lama-manga/NOTICE.txt`](lama-manga/NOTICE.txt) 与 [`lama-manga/THIRD_PARTY_NOTICES.txt`](lama-manga/THIRD_PARTY_NOTICES.txt)。它不随本仓库或 GitHub Release 分发；正式分发渠道的含模型完整包已包含。

## 许可全文与免责声明
- Apache License 2.0 全文：[`Apache-2.0.txt`](Apache-2.0.txt)（另见 <https://www.apache.org/licenses/LICENSE-2.0>）。该文件与 PaddleOCR 仓库根 LICENSE 逐字节一致（含 `Copyright (c) 2016 PaddlePaddle Authors. All Rights Reserved.` 版权行）；RT-DETR / PaddleDetection 项目同样采用 Apache-2.0。
- 除非适用法律要求或书面同意，本软件/模型按「AS IS」基础分发，不附带任何明示或默示的担保或条件（包括但不限于非侵权、适销性、特定用途适用性）。
- 上游项目名称与标识（PaddleOCR、PaddlePaddle、RT-DETR 等）为其各自权利人的商标或名称；本声明仅为来源署名，不表示上游对客户端的认可或背书。
- 模型训练数据来源：打框模型卡仅说明使用了约 11k 张 Manga / Webtoon / Manhua / Western Comic 风格图片，未披露数据集来源、授权或同意情况；PP-OCR 模型卡亦未列训练数据许可。Apache-2.0 仅覆盖模型权重/代码本身，不构成对训练数据权利的保证。正式商业发行前建议另行法务评估。

## 其他文件
- [`models.json`](models.json)：开发期模型来源/大小/SHA-256 清单（`pack_version` 1.1.1）；tiny/small 档位未默认落盘，不包含在默认部署范围内。它不包含 LaMa-Manga，后者见 [`README.md`](README.md)。
- [`comic-detector-MODEL_CARD.md`](comic-detector-MODEL_CARD.md)：上游 ogkalu 模型卡原文（README，Apache-2.0 声明与模型说明）。
- [`korean-ppocrv5-rec-MODEL_CARD.md`](korean-ppocrv5-rec-MODEL_CARD.md)：韩语 OCR 模型的来源说明（上游 URL、大小、SHA-256、用途）。

## 客户端其他第三方组件（非模型）
Python 依赖、前端构建产物、psd-studio 及其 npm 依赖的许可声明见根目录 [`THIRD_PARTY_NOTICES.md`](../../THIRD_PARTY_NOTICES.md)。模型权重不随本仓库或本仓库的源码发布包分发。
