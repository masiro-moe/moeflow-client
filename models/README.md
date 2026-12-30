# `models/` — 模型权重目录（不随仓库分发）

本仓库**不包含任何模型权重**。模型需要由用户从上游官方地址自行下载，并按各自的许可使用。GitHub Release 提供的**去模型完整客户端**同样不含模型（但已含运行环境与界面）；请按本文档下载后放到该客户端解压目录的 `models/`。

请按照 [`docs/models/README.md`](../docs/models/README.md) 的下载表，把文件放到以下位置：

```text
models/
├─ rtdetr/detector.onnx                              # RT-DETRv2 打框，Apache-2.0
├─ ppocr/medium/det/inference.onnx                   # PP-OCRv6 medium det，Apache-2.0
├─ ppocr/medium/rec/inference.onnx                   # PP-OCRv6 medium rec，Apache-2.0
├─ ppocr/medium/rec/inference.yml
├─ ppocr/medium/v5/korean-mobile-rec/inference.onnx  # 韩语 rec，Apache-2.0
├─ ppocr/medium/v5/korean-mobile-rec/inference.yml
├─ lama-manga/lama-manga_fp16.onnx                   # LaMa-Manga fp16（实验性生成式），Apache-2.0 链 + MIT 声明
└─ lama-manga/lama-manga_fp16_dml.onnx               # R32 可选 DirectML 兼容版（图变换、权重不变）；可由 scripts/build_lama_dml.py 生成
```

- 必需文件总大小约 **410 MB**（可选 DML 兼容版另约 105 MB）；每个文件的大小与 SHA-256 见下载表。
- 也可用环境变量 `MOEFLOW_DETECT_MODEL`、`MOEFLOW_OCR_MODEL_DIR`、`MOEFLOW_LAMA_MODEL` 指定其他位置。
- 本目录只跟踪本 `README.md`；权重文件（`*.onnx` 等）已被 `.gitignore` 忽略。
- 模型许可、来源与免责声明见 [`docs/models/THIRD_PARTY_MODEL_NOTICES.md`](../docs/models/THIRD_PARTY_MODEL_NOTICES.md)。
