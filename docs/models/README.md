# 模型下载、放置与许可

**本仓库不包含模型权重。** 客户端在首次使用 OCR、自动框选或生成式重涂时，需要你从上游官方地址下载模型并放到 `models/` 下。模型文件均按上游原样使用（不修改）；各模型的许可证与免责声明见 [`THIRD_PARTY_MODEL_NOTICES.md`](THIRD_PARTY_MODEL_NOTICES.md)。

> 核对日期：2026-12-30（Asia/Shanghai）。来源 URL、上游修订、许可证、文件大小与 SHA-256 已对照 Hugging Face API 与直链核对；SHA-256 同时与本地文件逐一比对（YAML 为小文件，已下载比对）。上游 `main` 可能更新，复现时请以所列修订或 SHA-256 为准。

## 1. 需要哪些文件（默认 medium 档）

| 用途 | 运行时路径 | 大小 (B) | SHA-256 |
| --- | --- | ---: | --- |
| RT-DETRv2 文本块 / 气泡检测 | `models/rtdetr/detector.onnx` | 168,481,531 | `065744e91c0594ad8663aa8b870ce3fb27222942eded5a3cc388ce23421bd195` |
| PP-OCRv6 medium 文本检测 | `models/ppocr/medium/det/inference.onnx` | 62,032,837 | `eb13b44b25bb36f89528b68720af8a61d9cf381176107f465db1757b65d086e1` |
| PP-OCRv6 medium 文本识别 | `models/ppocr/medium/rec/inference.onnx` | 76,554,979 | `9c09abf0957f7968c7586464b7397b84ad2387a0497a351af40e9acc71b673ba` |
| PP-OCRv6 medium 识别配置 | `models/ppocr/medium/rec/inference.yml` | 150,580 | `991b700facf5b50a7de193468207d5f4255b538dde0d312ae3b7c7a9b6873129` |
| 韩语 OCR 文本识别（PP-OCRv5 mobile rec） | `models/ppocr/medium/v5/korean-mobile-rec/inference.onnx` | 13,418,787 | `92f0b7785e64fc9090106a241cf4c1eb97472824558272751b88a2a4476d3a08` |
| 韩语 OCR 识别配置 | `models/ppocr/medium/v5/korean-mobile-rec/inference.yml` | 96,039 | `f757fa1c40e99edcf27e9cce879b93eb2a51fa46f5ef39095689b8c37dd75998` |
| LaMa-Manga fp16 生成式重涂（实验性） | `models/lama-manga/lama-manga_fp16.onnx` | 108,818,588 | `043946afd8c66db5680a76266a4fd5269149a7a91f6d45357b63fb429e340e1e` |

合计 **429,553,341 B（约 410 MiB）**。`models/` 目录默认也用于客户端自动探测。

## 2. 下载地址、来源修订与许可

下载 URL 均使用各上游的 `main`；如需固定版本，可把 URL 中的 `main` 换成所列修订（commit）后再下载。

| 模型 | 上游仓库 / 修订 | 下载地址 | 许可 |
| --- | --- | --- | --- |
| RT-DETRv2 comic text and bubble detector | [`ogkalu/comic-text-and-bubble-detector`](https://huggingface.co/ogkalu/comic-text-and-bubble-detector) @ `16e8a622f91fabc6b5b65c96d32d1183f8843546` | <https://huggingface.co/ogkalu/comic-text-and-bubble-detector/resolve/main/detector.onnx> | Apache-2.0 |
| PP-OCRv6 medium det | [`PaddlePaddle/PP-OCRv6_medium_det_onnx`](https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_det_onnx) @ `61323801669c338b7891481ec7bac61ce31b576a` | <https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_det_onnx/resolve/main/inference.onnx> | Apache-2.0 |
| PP-OCRv6 medium rec | [`PaddlePaddle/PP-OCRv6_medium_rec_onnx`](https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_rec_onnx) @ `50c7eacafc52fa7bcf4194e8cd08e46f8558504b` | <https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_rec_onnx/resolve/main/inference.onnx> · [inference.yml](https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_rec_onnx/resolve/main/inference.yml) | Apache-2.0 |
| Korean PP-OCRv5 mobile rec | [`PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx`](https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx) @ `5c6f574b8e2230adf4287b33e736d71b9fabd28e`；源模型 [`korean_PP-OCRv5_mobile_rec`](https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec)（Apache-2.0） | <https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx/resolve/main/inference.onnx> · [inference.yml](https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx/resolve/main/inference.yml) | Apache-2.0 |
| LaMa-Manga fp16 ONNX（实验性） | [`Liiesl/lama-manga-onnx-quant`](https://huggingface.co/Liiesl/lama-manga-onnx-quant) @ `51d07e18caf9b1258585d3706fec8986ccbb8cfb`；派生自 `mayocream/lama-manga-onnx`（Apache-2.0）→ `dreMaz/AnimeMangaInpainting`（MIT 声明）→ LaMa（Apache-2.0） | <https://huggingface.co/Liiesl/lama-manga-onnx-quant/resolve/main/lama-manga_fp16.onnx> | Apache-2.0 链 + AnimeMangaInpainting MIT 声明（见 [`lama-manga/`](lama-manga/)） |

> 上表中的 RT-DETRv2 与 PP-OCR 模型为 Apache-2.0；LaMa-Manga 权重上游 `Liiesl/lama-manga-onnx-quant` 的模型卡声明 Apache-2.0，其来源链中的 AnimeMangaInpainting 微调权重声明 MIT。请保留 [`lama-manga/NOTICE.txt`](lama-manga/NOTICE.txt)、[`lama-manga/THIRD_PARTY_NOTICES.txt`](lama-manga/THIRD_PARTY_NOTICES.txt) 与许可全文。训练数据披露与商用风险提示见模型声明，**正式商业发行前建议另行法务复核**。

## 3. 下载与校验

在仓库根目录执行（`scripts/download_models.ps1` 会按同一张表下载并逐个校验 SHA-256）：

```powershell
# 只检查已有文件
.\scripts\download_models.ps1 -CheckOnly

# 下载缺失的文件并校验；-Force 可强制重新下载
.\scripts\download_models.ps1
```

也可以手动下载其中一个文件并校验：

```powershell
$dest = "models\rtdetr\detector.onnx"
New-Item -ItemType Directory -Force (Split-Path $dest) | Out-Null
curl.exe -L --fail -o $dest "https://huggingface.co/ogkalu/comic-text-and-bubble-detector/resolve/main/detector.onnx"
(Get-FileHash -Algorithm SHA256 $dest).Hash.ToLower()
# 应为 065744e91c0594ad8663aa8b870ce3fb27222942eded5a3cc388ce23421bd195
```

macOS / Linux 可使用 `sha256sum` 对照上表；文件路径相同。模型目录结构最终应当为：

```text
models/
├─ rtdetr/detector.onnx
├─ ppocr/medium/det/inference.onnx
├─ ppocr/medium/rec/inference.onnx
├─ ppocr/medium/rec/inference.yml
├─ ppocr/medium/v5/korean-mobile-rec/inference.onnx
├─ ppocr/medium/v5/korean-mobile-rec/inference.yml
└─ lama-manga/lama-manga_fp16.onnx
```

## 4. 可选位置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MOEFLOW_DETECT_MODEL` | `<repo>/models/rtdetr/detector.onnx` | RT-DETRv2 检测模型文件 |
| `MOEFLOW_OCR_MODEL_DIR` | `<repo>/models/ppocr/medium` | OCR 模型目录（需包含 `det/`、`rec/`、`v5/korean-mobile-rec/`） |
| `MOEFLOW_LAMA_MODEL` | `<repo>/models/lama-manga/lama-manga_fp16.onnx` | LaMa-Manga 生成式重涂模型文件 |

环境变量优先于默认路径。模型缺失时，相关功能会如实报告不可用，不影响其余功能。

## 5. 关于 `models.json`

[`models.json`](models.json) 是开发期模型清单（`pack_version` 1.1.1），包含 RT-DETRv2、PP-OCRv6 的 tiny/small/medium 档与韩语模型来源、大小、SHA-256；它**不包含** LaMa-Manga。客户端默认使用 **medium** 档；tiny/small 为可选档位，未随默认部署使用，也不需要为本仓库的默认功能下载。`models.json` 仅作来源核对清单，不替代各模型的许可证声明。

## 6. 字体识别所需的字体（非模型，另行准备）

嵌字模式的旧版「Gakusan / Gakusan Kana」字体识别候选使用 Morisawa 的 Gakusan 字体文件。**本仓库不分发这些商业字体**。如你需要该功能，请自行从合法渠道准备字体，并放到：

```text
fonts/Gakusan/       # 汉字候选
fonts/Gakusan Kana/  # 假名候选
```

或设置 `MOEFLOW_FONT_RECOGNITION_KANJI_DIR` / `MOEFLOW_FONT_RECOGNITION_KANA_DIR`。`fonts/` 已列入 `.gitignore`。字体库驱动的候选（原文字体库 / 替换字体库）使用你在客户端内导入的字体元数据，详见客户端设置。

## 7. 许可与免责

- 模型按 **AS IS** 基础提供，不附带任何明示或默示担保；各上游项目名称与标识为其各自权利人的商标或名称。
- Apache-2.0 仅覆盖模型权重/代码本身，不构成对训练数据权利的保证；上游模型卡未完整披露训练数据许可。
- 本仓库不分发模型权重，模型下载后由你自行按上游许可使用；如需再分发，请随附对应许可证、NOTICE 与来源说明。
- 完整声明：[`THIRD_PARTY_MODEL_NOTICES.md`](THIRD_PARTY_MODEL_NOTICES.md)；LaMa 专项声明：[`lama-manga/THIRD_PARTY_NOTICES.txt`](lama-manga/THIRD_PARTY_NOTICES.txt)。
