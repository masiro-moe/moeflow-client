# Korean rec model (PP-OCRv5 Korean mobile) — provenance

- Runtime files: `models/ppocr/medium/v5/korean-mobile-rec/{inference.onnx,inference.yml}`
- Upstream: `PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx` (Hugging Face), revision `5c6f574b8e2230adf4287b33e736d71b9fabd28e`
  - onnx: <https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx/resolve/main/inference.onnx> — 13,418,787 B — SHA-256 `92f0b7785e64fc9090106a241cf4c1eb97472824558272751b88a2a4476d3a08`
  - yml: <https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx/resolve/main/inference.yml> — 96,039 B — SHA-256 `f757fa1c40e99edcf27e9cce879b93eb2a51fa46f5ef39095689b8c37dd75998`
- Source model: `PaddlePaddle/korean_PP-OCRv5_mobile_rec` — <https://huggingface.co/PaddlePaddle/korean_PP-OCRv5_mobile_rec> (Apache-2.0)
- License: **Apache-2.0** (Hugging Face API `cardData.license = "apache-2.0"`). See [`Apache-2.0.txt`](Apache-2.0.txt) and [`THIRD_PARTY_MODEL_NOTICES.md`](THIRD_PARTY_MODEL_NOTICES.md).
- Verified: 2026-12-30 against the Hugging Face API / direct downloads; local SHA-256 values match the table above.
- Used only as the Korean rec (det stays PP-OCRv6 medium det); the default medium rec is unchanged for other languages.
- The weights are **not** bundled in this repository; download them from the upstream URLs above.
