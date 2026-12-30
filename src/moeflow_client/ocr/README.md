# 本地文字识别（PP-OCRv6 medium + Korean rec）

task-216 · 本地 OCR 引擎 + 设置 + `/local/v1/ocr/*` API；task-225 注音过滤；task-235 韩语识别（按原文语言选 rec）。

## 流程

```
整页 image_bytes + 文本块 vertices（8 个归一化浮点，或像素 bbox）
  → 从原图按 bbox 裁块（padding 默认 1% 长边、至少 2px，再 clamp 到页面）
  → 块内 PP-OCRv6 medium det（DB 后处理，阈值照 config/benchmark.json）
  → 行框透视裁正（高宽比 ≥ 1.5 的竖排行 rot90）
  → rec（高 48、动态宽 max(320, ceil(48·w/h))、BGR /255、(x-0.5)/0.5）
       · task-235：按 `language` 选 rec —— `ko*` → PP-OCRv5 Korean mobile rec；其余 → PP-OCRv6 medium rec
  → 贪心 CTC（去 blank、去连续重复）
  → 注音过滤（task-225，默认开）：小号 kana-only 且紧贴主行右侧/上方的行 → `ruby_dropped`
  → 块内合并：竖排按列右→左、列内上→下；横排按行上→下、行内左→右；行间 `\n`
```

算法移植自 `C:\msr\nekoneko-v8-30p-bench\run_bench.py` L481–693（PaddleOCR DBPostProcess
的 ONNX 适配，Apache-2.0），**阈值/公式未改**。

## 模型与来源

- 目录：`MOEFLOW_OCR_MODEL_DIR` → 默认 `<moeflow-client>/models/ppocr/medium`。
  必须包含 `det/inference.onnx`、`rec/inference.onnx`、`rec/inference.yml`。
- 模型：
  - `PaddlePaddle/PP-OCRv6_medium_det_onnx`（62,032,837 B，SHA256 `eb13b44b…`）
  - `PaddlePaddle/PP-OCRv6_medium_rec_onnx`（76,554,979 B，SHA256 `9c09abf0…`）
  - **韩语 rec（task-235）**：`PaddlePaddle/korean_PP-OCRv5_mobile_rec_onnx`（13,418,787 B，SHA256 `92f0b778…`；
    yml 96,039 B，`f757fa1c…`；字典 11,945 字含韩文）→ `models/ppocr/medium/v5/korean-mobile-rec/`；
    见 `models/licenses/korean-ppocrv5-rec-MODEL_CARD.md`。det 仍用 medium det；medium rec 原样不动。
- 许可：**Apache-2.0**（PaddlePaddle PP-OCRv6）；见 `models/models.json`、
  `models/licenses/Apache-2.0.txt`。模型权重按原样捆绑，不自带额外训练。
- `inference.yml` 的 `PostProcess.character_dict` 是 rec 字典；`characters = ["blank"] + 字典 + [" "]`。

## 设置（`data_dir/ocr_settings.json`）

```json
{"version": 1, "device": "cpu", "cpu_threads": null, "parallel_workers": null, "filter_ruby": true}
```

* `device`：`cpu`（默认）/ `dml`（DirectML）/ `auto`（有 DML 用 DML，否则 CPU）。
* `cpu_threads`（task-228 起 = **总线程预算**）：`null` = `os.cpu_count()`；或 1..cpu_count 的整数。
  单 session（串行/单块/DML）时就是该 session 的 `intra_op_num_threads`（旧语义兼容）。
* `parallel_workers`（task-228）：CPU 按框并行 worker 上限；`null` = auto，`1` = 串行（旧行为）。
  **auto（实测推荐）= 混合 CPU 的 P 核数 × 1 线程，并 pin 到每 P 核 1 个逻辑 CPU**
  （i7-13700T：8×1 pin `0,2,…,14` ≈ 2.8–3.1s/63 框；非混合 CPU = 物理核数；无拓扑 = `min(预算,16)`）。
  显式 `N`：workers = min(N, 预算, 块数)，`threads_per_worker = max(1, 预算 // min(N, 预算))`
  （如 `cpu_threads=16, parallel_workers=4` → 4×4）。**实测：1 线程/框最优**（16×1 3.79s；
  4×4 5.88s；8×3 7.05s；1×16 18.05s；1×24 74.6s；E 核 8×1 16.93s；P 物理 8×1 3.12s）。
  DML 生效时强制 1 worker（单 session 不并发 Run；并发 2 个 DML session 本机实测会 DXGI device removed）。
* `filter_ruby`（task-225）：默认 `true`，过滤注音行（见下）；`false` = 旧行为（注音会留在 `text`/`lines`）。
  只改后处理开关，**不**重置 device/threads，也不重建会话。
* CPU：`intra_op_num_threads=threads`、`inter_op_num_threads=1`、`ORT_SEQUENTIAL`。
* DML：`ORT_SEQUENTIAL`、`enable_mem_pattern=False`（并关 `enable_mem_reuse`）、
  providers `[("DmlExecutionProvider", {"device_id": 0}), "CPUExecutionProvider"]`；
  单 session 不并发 `Run`；DML 初始化失败 → 回退 CPU 并在 `describe()["device_fallback_reason"]` 记录。
* **没有 sleep / 冷却 / 预热**：块间、页间连续执行；`describe()["wait_policy"] == "none"`。
* 改 device/threads/parallel_workers → 丢弃旧 session / worker 池，下次识别按新设置惰性重建（不立即加载）；
  只改 `filter_ruby` → 不清 session，只同步 pool 内 worker 的开关。
* 坏 JSON → 备份 `ocr_settings.json.corrupt` 后回退默认；非法字段宽松夹回。

## 引擎 API（`moeflow_client.ocr`）

```python
from moeflow_client.ocr import get_engine, LocalOcrEngine, OcrUnavailableError, OcrInputError

engine = get_engine()             # 进程单例；app 启动/PUT 设置时 apply_settings
info = engine.describe()          # available / model_present / model_dir / device / effective_device /
                                  # providers / cpu_count / threads / loaded / load_ms / ...
res = engine.recognize_block(image_bytes, vertices)
# vertices: 8 个归一化浮点 [x1,y1,x2,y2,x3,y3,x4,y4]（任意角点顺序）或 4 对 [[x,y],...]；
#           4 个数字 = 整页像素 bbox [x0,y0,x1,y1]；也可显式 bbox_px=[x0,y0,x1,y1]
# → {"text","confidence","lines":[{"text","confidence","det_score","box","bbox"}],
#    "elapsed_ms","vertical","line_count","detected_lines","effective_device",
#    "block_bbox","block_size","timings_ms",
#    "ruby_dropped": [...], "ruby_dropped_count": 0, "ruby_filter_enabled": true}
page = engine.recognize_page(image_bytes, blocks=[{"vertices": ...}, ...])  # blocks 走按框并行；None 整页 1 块
results = engine.recognize_blocks(image_bytes, blocks)  # task-228：同序返回；单框失败 → {"block_index", "error", ...}
```

* `lines` 只含**非空正文行**（默认已去掉注音），已按阅读顺序排列；`detected_lines` 是 det 原始行数
  （包含被丢掉的注音行）；`line_count = len(lines)`。
* `box` / `bbox` 均为**整页像素坐标**；`confidence` = 非空行 recognition 置信度均值（无行 0.0）。
* 异常：`OcrUnavailableError`（模型/依赖缺失）、`OcrInputError`（顶点/图片非法，ValueError 子类）、
  `OcrError`（推理失败）；均为 `RuntimeError` 系（`OcrInputError` 兼 ValueError）。
* 会话缓存：det 共用 1 个 `InferenceSession`；**每个 rec 变体（default / korean）各自缓存** session + 字表 +
  输入名（`_rec_sessions[variant]`），可同时存在；用 `reset_engine()` 可强制重建。
* 模型/依赖缺失不影响客户端启动；`available=false` 如实报告，识别抛 `OcrUnavailableError`。

## 韩语识别（task-235）：按原文语言自动选 rec 模型

* **语言归一**：`normalize_language(language)` —— 大小写/下划线不敏感；`ko` / `ko-KR` / `ko_KR` /
  `KO_kr` / `korean` → `"ko"`；`ja` / `zh-CN` / `zh-TW` / `en` / 空 / 未知 → 默认（medium rec）。
  `rec_variant_for_language(language)` → `"korean"`（仅 ko*）或 `"default"`。
* **API 参数**：`recognize_block(..., language=None)`、`recognize_blocks(..., language=None)`、
  `recognize_page(..., language=None)`；默认 `None` = 旧行为（medium rec），完全向后兼容。
  结果新增 `rec_variant: "default"|"korean"`（`error` 占位项也有）。
* **模型选择**：det 不变（PP-OCRv6 medium det）；`ko*` → `v5/korean-mobile-rec/{inference.onnx,inference.yml}`
  （rec 输入同 `image_shape [3,48,320]`，输出 `[N,T,11947]`，`characters = ["blank"] + 11945 字 + [" "]`）；
  其余 → `rec/{inference.onnx,inference.yml}`（18710 类）。
* **缓存 / 并行**：主 engine 与 worker 池中的每个 worker 都按变体缓存 rec（det 共用）。worker 池按
  `variant` 预载：韩语批次只加载 det + Korean rec（不浪费加载 76MB medium rec）；同池切语言时为 worker
  补载另一 rec；池不重建。**不**改 `parallel_workers`/线程预算/调度默认。
* **缺失降级**：Korean 模型文件缺失 → `korean_available=false`（`describe`/health 如实）；
  `recognize_*(..., language="ko")` 抛 `OcrUnavailableError`（中文说明缺哪些文件），**不**静默回退
  medium 字典（medium 18708 字无韩文，回退只会输出空/错字）。`recognize_blocks` 在批次层抛；
  default 模型仍可用时 `available=true`、默认识别不受影响。
* **`describe()` / `GET /local/v1/ocr/health` 新增**：
  - `rec_models: {"default": {...}, "korean": {...}}`：`id, language, languages, model_name, rec_model,
    rec_config, available, model_present, loaded, characters, load_ms`；
  - `korean_available: bool`、`rec_variants: ["default","korean"]`、`supported_languages:
    ["ja","zh-CN","zh-TW","en","ko"]`、`language_to_rec`、`default_rec_variant`、`last_rec_variant`；
  - `GET /local/v1/ocr/settings` 的 `model` 也带 `rec_models` / `korean_available`（给 UI 展示）。
* **automation**：`RunPlan.source_language` 取自 `project.source_language`（`_validate_run` 一次查询）；
  `_local_ocr` 调 `recognize_blocks(..., language=source_language)`。`ocr` 单步、`mark+ocr`、paged /
  pipeline / phased 都走 `_local_ocr`，因此都自动选型；`ja`/`zh-CN`/`zh-TW`/`en`/空/未知 → medium rec。
* **实测**（合成韩语图 `tests/fixtures/ocr_korean/korean_synth.png`，malgun.ttf 3 行，CPU 24 核）：
  `recognize_page(..., language="ko")` → `안녕하세요\n이것은 테스트입니다\n한국어 문자 인식 테스트`（conf 0.9924，
  ≈2.0–2.6s 首调用）；同图 `language="ja"` → medium rec 输出空（无韩文）；`ko_KR` 命中缓存；2-worker 并行
  3 块正确（见 `_ebook_import_shots/REPORT-ocr-korean.md`）。
* **UI**：未改前端（可选）。`health.rec_models` / `settings.model.rec_models` 可直接显示
  「韩语用 Korean rec；其它语言用 PP-OCRv6 medium」。

## 按框并行（task-228）

* `recognize_blocks(image_bytes, blocks)`：decode 一次 → 每框 crop → **CPU worker 池**（每 worker 一个独立
  det/rec session，`_run_lock` 仍保证单 session 不并发 Run）动态取块；结果与输入**同序**（`block_index`），
  单框坐标非法/推理失败 → 该项 `{"block_index": i, "error": "..."}`，其余继续；图片解码/模型不可用等整体错误仍抛。
* `recognize_page(image_bytes, blocks=...)` 走 `recognize_blocks`；`blocks=None`（整页 1 块）与
  `recognize_block`（单块）走原串行路径（主 session × 全预算线程，不退化）。
* `len(blocks)<=1`、`parallel_workers=1` 或 DML 生效 → 串行（主 session 全预算）。
* 实测（i7-13700T 8P+8E/24T，s01 63 框，quiet 窗口）：1×24 74.64s → **auto P核 8×1 ≈ 2.8–3.1s**
  （≈24×1 3.16s，但 RSS 1.9GB vs 5.4GB；16×1 3.79s / 3.7GB）；首次调用含 8 worker 加载 ≈ 7.9s。
* `describe()` 新增：`parallel_workers`（请求值）、`auto_workers`、`workers`、`threads_per_worker`、
  `effective_threads`、`parallel_mode`、`pin_cpus`、`cpu_topology`、`worker_pool_loaded`。
* GPU（DML）：单 worker 串行 ≈ 3.94s/63 框（首次图编译 13.3s 一次性）；**CPU+GPU 同时** = 1 DML worker +
  N CPU worker（动态分块）：1 DML + 6 CPU×1 实测 2.27s（最佳）。**不要**建 2 个并发 DML session。

## 合并规则

* **竖排**（高瘦行占多数；全方块行时看中心铺开方向）：按列**从右到左**、列内**从上到下**；
  同一列的多个 det 片段直接拼接（竖排日文无空格）；列间 `\n`。
* **横排**：按行**从上到下**、行内**从左到右**；同行相邻框水平间隙 > 0.8×行高时补一个空格，
  否则直接拼接；行间 `\n`。
* 用 `\n` 保留视觉换行：翻译/校对可区分行，需要时可折叠空白。空文本行过滤（不计入 `lines`）。

## 注音（ruby / furigana）过滤（task-225）

PP-OCRv6 的 det+rec **只有「行框 + 文字」输出，没有 ruby/注音结构**（见 `inference.yml`：
`PostProcess.character_dict` 只是 18708 字字典；rec 输出是 `[1,T,classes]` 概率，没有配对的 base/ruby 字段）。
Neko 客户端是在上游/LLM prompt 层把注音当噪音去掉（app 内嵌 LLM 提示词明确要求 ignore furigana）；
本项目在 OCR 后处理层做同样的事。

`postprocess.filter_ruby_lines(lines)`（`recognize_block` 默认在 `merge_lines` 前调用）：

1. **kana-only**：文本只有假名（平/片/小假名/ー・）+ 少量标点（`…！？、。` 等），且至少含一个假名文字；
2. **有邻近主行**：主行是「非 kana-only」行（含汉字 / 拉丁 / 数字），并且
   * 竖排：小行在主行**右侧**（cx 更大）、x 重叠 ≥10% 小行宽、y 落在主行内 ≥60%、
     小行中心超出主行右边缘 ≤0.35×主行宽；
   * 横排：小行在主行**上方**（cy 更小）、x 重叠 ≥60% 小行宽、紧贴（gap ≤ max(8% 主行高,1px)）、
     中心距主行顶边 ≤0.40×主行高；
3. **明显更小**：`min(宽,高)`（行厚，字号代理）比主行 < 0.80；
4. **落在非假名字符槽旁**：小行沿阅读轴与主行「非假名字符槽」重叠 ≥20%（避免把主行被 det 切出的
   `ヒ` 这类片段当注音；也避免把「うん」等短假名台词误删——它还须同时更小且紧贴主行）。

满足 → 从 `lines`/`text` 去掉，并保留在 `result["ruby_dropped"]`：原行 `text/confidence/det_score/box/bbox`
+ `reason:"ruby_small_kana"`、`original_index`、`size`、`size_ratio`、`orientation`、
  `slot_overlap`、`anchor{index,text,bbox,size}`。`ruby_dropped_count`、`ruby_filter_enabled` 同步给出。

> 为什么不用全页「中位行高 × 0.55」：竖排行的**高**随列长变化（`ね` 高 44、整列 `寝なさーい！！` 高 335），
> 应该用「行厚」（`min(w,h)`）并与邻近主行比。s22 实测：`はや/早く`=0.53、`ね/寝なさーい！！`=0.45、
> `いえひと/家の人が`=0.74、`レベル/マヒロン LV36`=0.46(横排)。
> 真页实测：s22 丢 9 条、s21 丢 15 条（含横排 `レベル`）、s01 无注音页 0 误删；详见
> `_ebook_import_shots/REPORT-neko-ocr-ruby.md`。

已知边界：注音必须与主行在**同一个块/同一页结果**里（块裁图若只含注音、不含主行则无法判定，会保留）；
横排只处理「上方」注音；极端倾斜/异形边框未覆盖；阈值可在 `postprocess.py` 顶部调。

## HTTP（`api/ocr.py`，挂在 `/local/v1`）

* `GET /local/v1/ocr/health` → `describe()` + `ok` / `status` / `message`。
* `GET /local/v1/ocr/settings` → `{settings, defaults, cpu_count, threads, parallel_workers, workers,
  threads_per_worker, effective_threads, parallel_mode, worker_pool_loaded, providers, device_options,
  effective_device, available, model, applied}`。
* `PUT /local/v1/ocr/settings` → 部分字段（`device` / `cpu_threads` / `parallel_workers` / `filter_ruby`），校验/持久化并即时应用到单例；
  非法 422 `OCR_SETTINGS_INVALID`，dml 不可用 422 `OCR_DEVICE_UNAVAILABLE`。响应同 GET。
