# LabelPlus PSD Studio

> **本仓库收录说明**：此目录来自 MoeFlow 的 psd-studio，公开仓库仅收录 CLI / 核心库（`lib/`、`cli.mjs`、`whiten-cache-cli.mjs`、`whiten-hybrid-cache-cli.mjs`）及其测试。网页 UI（`server.mjs`、`public/`、`start.bat`）、`samples/`、`e2e/`、内部 `docs/` 未收录。下文涉及网页 UI、示例包、e2e 或内部报告的说明仅作上游工具通用说明；在本仓库请以 CLI 为准，首次使用前在本目录执行 `npm ci`（`node_modules` 不入库）。

> **拖入 LabelPlus 导出的文本（或完整 ZIP），直接生成分层 PSD。**  
> 不需要打开 Photoshop，不需要安装 PS 插件脚本。每个图片页 → 一个 `.psd`：原图是背景图层，每个 LabelPlus 文本框是一个独立、可编辑的文字图层；最后打包成 ZIP 下载。

覆盖 [LabelPlus/PS-Script](https://github.com/LabelPlus/PS-Script) 插件的核心功能（解析文本、建文字层、选择文件/分组、更换图源、文本替换、字体/字号/行距/方向/颜色/消除锯齿/PPI、导出标号、不分组、自动涂白近似），并**新增「按框字体」**：读取带字体版导出 `*.fonts.txt` 里每框的替换字体 / 原文字体，按规则替换字体。

生成 PSD 的文字层默认带**预渲染 bitmap**（`rasterText`，可在高级选项关闭），用 Photoshop 打开**直接见字**、仍是可编辑文字层；已在 Photoshop 2022 实开验证（见 `docs/core-report.md` §7.3、`samples/previews/`）。

> 原插件依赖 Photoshop 的「自定义动作」**不支持**（需要 Photoshop 才能执行 PS 动作）；不能导入 `.psd` 文档模板（提供「PS 中文 / 英文默认模板」**格式预设**做近似，中文竖排为实验项）。详见下方[功能对照 / 差异表](#功能对照--差异表)。

---

## 目录

- [30 秒上手](#30-秒上手)
- [界面怎么用](#界面怎么用)
- [输入说明](#输入说明)
- [选项说明（对照 PS-Script）](#选项说明对照-ps-script)
- [功能对照 / 差异表](#功能对照--差异表)
- [输出 ZIP 与 PSD 结构](#输出-zip-与-psd-结构)
- [命令行 CLI](#命令行-cli)
- [常见问题 FAQ](#常见问题-faq)
- [API（进阶）](#api进阶)
- [开发、目录与测试](#开发目录与测试)
- [隐私与安全](#隐私与安全)
- [致谢与许可](#致谢与许可)

---

## 30 秒上手

**环境**：Windows 10/11（macOS / Linux 也能用命令行方式跑）；[Node.js 18 或更新](https://nodejs.org/)（推荐 LTS）。首次使用请在本目录执行 `npm ci` 安装依赖（`node_modules` 不入库）。

### 方式 A：双击 `start.bat`（推荐）

1. 双击本目录的 **`start.bat`**。
2. 黑窗口会显示 `http://127.0.0.1:8790/`，并**自动打开默认浏览器**（Edge / Chrome 等现代浏览器均可）。
3. 把 `.txt` / `.fonts.txt` / `.zip` 拖进页面顶部区域，检查摘要与选项，点 **「生成 PSD」**。
4. 生成完成后点 **「下载 ZIP」**，解压即可得到 `PSD/*.psd`。

> 使用期间不要关闭黑窗口；关闭窗口或 `Ctrl+C` 即停止服务。  
> 首次运行如果目录里没有 `node_modules`，`start.bat` 会自动执行一次 `npm install`（需要联网）。

### 方式 B：命令行

```bat
cd tools\psd-studio
npm start                    :: = node server.mjs --open，自动开浏览器
node server.mjs              :: 只启动服务，手动打开 http://127.0.0.1:8790/
node server.mjs --port 8791  :: 换端口（若 8790 被占用）
```

停止服务：`Ctrl+C`。

**常用启动参数**

| 参数 | 说明 |
|---|---|
| `--port <n>` / `-p <n>` | 端口，默认 `8790`；也可用环境变量 `PORT` 或 `PSD_PORT` |
| `--open` | 启动后自动打开浏览器（`start.bat` 默认带上） |
| `--max-upload-mb <n>` | 单文件上传上限，默认 `1024` MB（也可用 `PSD_MAX_UPLOAD_MB`） |
| `--help` | 显示帮助 |

> 服务**只监听 `127.0.0.1`**，同一局域网的其他设备访问不到；所有文件只在本机处理，不联网、不上传。

---

## 界面怎么用

1. **导入输入**：把文件拖到虚线框（或点击选择 / 点「载入示例包」）。支持 `.txt`、`.fonts.txt`、`.json`、`.zip`。一次一个文件。
2. **看摘要，选内容**：
   - 顶部 4 个数字：文件（页）数、文本框数、分组数、图片匹配数；
   - 「文本语言」：ZIP 里有多套译文时可切换（切换后会重新读取该语言的文件与分组）；
   - 警告区：缺图、未匹配、无字体块、按顺序自动匹配等提示；
   - **文件列表**：勾选要生成的文件，显示每文件的文本框数、是否带按框字体、图片是否匹配；
   - **分组列表**：勾选要导入的分组（如 `框内` / `框外`），默认全选。
3. **设置选项**（右侧，对齐 PS 插件；详见[选项说明](#选项说明对照-ps-script)）：
   - 快速预设：「默认 · 不用模板」（自动字号 + 横排）、「PS 中文默认模板」（SimHei 18pt 竖排，实验项，仅套用格式）、「PS 英文默认模板」（ArialMT 18pt 横排）；
   - 格式：全局字体、字号、行距、文字方向、文字颜色、消除锯齿、PPI、文本替换；
   - 按框字体：启用开关 + 字体优先顺序；
   - 高级：不分组 / 不输出未标号图片 / 导出标号 / 预渲染文字 bitmap（默认开）/ 自动涂白 / 图源匹配 / 缺图空白画布。
4. **生成**：点「生成 PSD」。下方出现进度条、阶段（解析 → 生成 → 打包）和实时日志。
5. **下载**：完成后显示「生成完成 · N 个 PSD」、每个 PSD 的尺寸/文字层数/大小，点 **「下载 ZIP」** 保存。
   - 改了选项或文件/分组选择后，直接再点「重新生成 PSD」即可，不用重新拖文件。
   - 生成失败会显示原因、建议和完整日志。
6. **再次上传**：点击输入卡片（或拖入新文件）即可替换当前输入。

**临时文件**：上传与生成结果放在 `%TEMP%\psd-studio\port-<端口>\`（可在启动日志里看到完整路径），默认保留 **12 小时**，之后自动清理；同一端口下次启动时会清空上次的临时文件。重要结果请及时下载保存。

---

## 输入说明

### 1. 标准 LabelPlus 文本（`.txt`）

LabelPlus 导出的原始文本格式，大致结构：

```text
1,0
-
框内
框外
-
comment（可省略）
-
>>>>>>>>[0001.jpg]<<<<<<<<
----------------[1]----------------[0.12,0.30,1]
第一句文本
----------------[2]----------------[0.44,0.30,2]
第二句文本
```

- `>>>>>>>>[文件名]<<<<<<<<`：一个图片页 / 一个 PSD；
- `----------------[i]----------------[x,y,groupIdx]`：一个文本框；`x,y` 是 0–1 的归一化坐标，`groupIdx` 从 1 开始对应头部的分组名；
- 框内容到下一个框 / 下一个文件行为止；空内容框会被跳过。
- 标准 `LabelPlus/PS-Script` 插件可以直接读取这种文本；本软件也一样。

### 2. 带字体版（`.fonts.txt` / `*.fonts.txt`）

在**标准 LabelPlus 文本**的头部注释块之后再追加一个 `-` 分隔块（不改变原有任何行）：

```text
1,0
-
框内
框外
-
可使用 LabelPlus Photoshop 脚本导入 psd 中
-
#MOEFLOW-FONTS 1
{"kind":"meta","v":1,"lang":"zh-CN"}
{"kind":"file","name":"0001.jpg","labels":[{"i":1,"of":"黑体","ow":"H","ofk":"...","rf":"微软雅黑","rw":"B","rfk":"...","rm":false},{"i":2,"of":"宋体","ow":"R"}]}
>>>>>>>>[0001.jpg]<<<<<<<<
----------------[1]----------------[0.12,0.30,1]
...
```

- `of` / `ow`：原文字体显示名 / 字重（`R` 常规、`B` 粗体、`H` 等）；`rf` / `rw`：替换字体显示名 / 字重；`rm`：是否手动指定替换（本软件只做字体选择参考）。
- **可选 additive 字段** `ops` / `rps`：原文字体 / 替换字体的 **PostScript 名数组**（如 `["SimHei"]`）。PS 的 `style.font.name` 要 PostScript 名（`rps[0]` 优先，其次 `rf` → 内置别名表；`ops[0]` 优先，其次 `of` → 别名表）；旧导出没有这两个字段也能用显示名 + 别名表映射（如 `微软雅黑 → MicrosoftYaHei`）。
- 只有 `rf` 的框用替换字体；没有 `rf` 的框按「原文字体」；没有字体信息的框回退到全局字体 / 默认字体（`SimSun`）。
- **兼容性**：带字体版只多出 `#MOEFLOW-FONTS 1` 块，原 PS 插件会忽略它、照常导入；不带字体版功能不受影响。
- 本软件同时兼容：只有 `.txt`（标准版）、只有 `.fonts.txt`、ZIP 里两份都在（默认优先带字体版，两个文件按同名自动关联）。

### 3. 完整包（`.zip`）

由 Moeflow 导出「图片 + 译文包」时得到的 ZIP，推荐结构：

```text
project.zip
├─ images/
│  ├─ 0001.jpg
│  └─ 0002.jpg
├─ translations/
│  ├─ zh-CN.txt            ← 标准版
│  └─ zh-CN.fonts.txt      ← 带字体版（有新导出才有）
├─ project.json            ← 可选，提供语言/标题
└─ errors.txt              ← 可选，忽略
```

- 图片按**文件名**与文本里的 `>>>>>>>>[文件名]<<<<<<<<` 匹配；
- `translations/` 下有多套语言时，界面会列出「文本语言」供切换；
- 旧格式 `translations.txt` / `translations.fonts.txt` 也能识别；
- 图片匹配不到时见下方「缺图怎么办」。

### 4. 其他输入

- **`.json`**：LabelPlus 项目 JSON 结构（`{path, groups, images}` 等）。
- **只有 txt、图片在别处**：拖入 `.txt` 后，展开「高级选项 → 图源匹配」，在**「外部图源文件夹」**填本机图片文件夹的绝对路径（如 `D:\data\project\images`）。修改后会自动重新分析；也可设置「图片匹配方式」与「替换图源后缀」。
- **只有 txt、完全没有图片**：
  - 勾选「高级选项 → 图源匹配 → **缺图时用空白画布生成（仅文字）**」，并设置宽高（默认 `1000 × 1500`）。缺图页面会生成白色空白画布 + 文字图层；纯 txt 也能直接出 PSD。
  - 不勾选时，缺图页面会被跳过；如果全部缺图，会失败并提示原因。

---

## 选项说明（对照 PS-Script）

界面右侧「生成选项」与原插件设置一一对应（括号里是 PS-Script 原选项名）。所有选项都有默认值，不改也能直接生成。

### 格式

| 界面选项 | PS-Script 对应 | 取值 / 默认 | 说明 |
|---|---|---|---|
| 全局字体 (`font`) | 字体（Font） | 默认空 | 字体名 / PostScript 名（如 `Microsoft YaHei`、`SimSun`、`微软雅黑` 会按内置别名转成 `MicrosoftYaHei`）。仅在「按框字体」没有给出字体时兜底；留空最终用默认 `SimSun`。 |
| 字号 (`fontSize`) | 字号 | pt，默认 `0` | `0` = **自动**：`min(宽,高) ÷ 90` 像素换算成 pt（`pt = px × 72 / 有效 PPI`；有效 PPI = `ppi>0 ? ppi : 72`，默认 72 时 px 与 pt 数值相同，所以自动字号在高 PPI 下仍是同样的像素大小）。可填小数（如 `28.5`）。 |
| 行距 (`textLeading`) | 行距 | `%`，默认 `120` | 自动行距百分比（`autoLeading`）。`0` 表示不改。 |
| 文字方向 (`textDirection`) | 文字方向 | `keep` 保持（默认）/ `horizontal` 横排 / `vertical` 竖排 | 写入 PSD 文字层方向。`keep` 与 `horizontal` 都输出横排（`orientation: horizontal`）。**竖排为实验项**：写 `orientation: vertical` + 竖排光栅近似（PS 2022 实测可重绘；ag-psd 提示可能影响兼容性），选中时界面会出现醒目提示；标点旋转 / 字距 / 换列等细节未完全模拟，以 PS 重排为准。 |
| 文字颜色 (`textColor`) | 文字颜色 | `#RRGGBB`，默认 `#000000` | 界面默认勾选「启用文字颜色」。取消勾选 = 不改颜色（发送空值，保持文字层原色）。`fillColor` 经 PSD 描述符往返有 <0.001 的浮点误差（PS 显示为整数）。 |
| 消除锯齿 (`antiAlias`) | 消除锯齿 | 默认 `5 平滑` | `5 平滑`、`4 浑厚`、`3 犀利`、`2 锐利`、`1 无`（`0` = 不改，界面不提供）。写入 PSD 的 `antiAlias`。 |
| 分辨率 (`ppi`) | 设置 PPI | 默认关；开启后默认 `300` | 只写 PSD 的分辨率元数据（`resolutionInfo`），**不重采样像素**。关 = 72 PPI。**显式字号下 PPI 越高，同一 pt 在 PS 里显示越大**（PS 重绘 `px = pt × PPI / 72`）；自动字号会按有效 PPI 自动换算 pt，等效像素不变。不读取原图 DPI；需要对齐时请显式传 `ppi`。 |
| 文本替换 (`textReplace`) | 文本替换 | 默认空；格式 `A->B\|C->D` | 与 PS 插件相同：`|` 分隔多条，逐条循环替换（`while` 方式）。替换文本包含原文时只替换一次（防死循环 warning）；格式错误会报错。只能写在一行内。 |

### 按框字体（本软件新增；带字体文本）

| 界面选项 | 取值 / 默认 | 说明 |
|---|---|---|
| 启用按框字体 (`useFontInfo`) | 默认开 | 关闭后等价「仅用全局字体」（忽略 `.fonts.txt` 的字体信息），即 `fontMode: 'global'`。 |
| 字体优先顺序 (`fontMode`) | `replace`（默认）/ `original` / `global` | `replace`：**替换字体 → 原文字体 → 全局字体 → 默认 `SimSun`**；`original`：原文字体 → 全局 → 默认；`global`：只用全局字体 → 默认。每个字体取 `rps[0]/ops[0]`（PostScript 名）优先，否则显示名 + 别名字典。 |
| 字重（`ow` / `rw` 的 `B`/`H`） | 默认自动近似 | 字重为粗体时，用 `fauxBold` 近似（PSD 文字层 `fauxBold` 标记）；没有真实粗体字体文件。CLI 可用 `--no-weight` 关闭；本界面固定自动。 |

> 字体只记录字体名（PSD 不内嵌字体文件）。文字层字体名始终保留；**预渲染 bitmap** 可能回退到本机已装字体并在日志/warnings 里说明。电脑上没装的字体，Photoshop 会以替代字体显示——安装字体后重新打开 PSD 即可。

### 高级选项（对齐 PS 插件「输出 / 自动化 / 图源」）

| 界面选项 | PS-Script 对应 | 默认 | 说明 |
|---|---|---|---|
| 不对图层进行分组 (`noLayerGroup`) | 不对图层进行分组 | 关 | 开：文字层平铺（不建 `框内` / `框外` 等图层组）。「导出标号」的 `Label` 组仍会保留。 |
| 不输出未标号图片 (`ignoreNoLabelImg`) | 不输出未标号图片 | 关 | 跳过没有任何文本框（按完整文本判断）的图片。 |
| 导出标号 (`outputLabelIndex`) | 导出标号 | 关 | 每个文本框（含空内容框）额外生成一个 ArialMT 序号文字层（`1`、`2`…），归入 `Label` 组；**位置与正文相同（会叠在首字上，PS 同样如此）**，字号 = 正文有效字号，消锯齿 smooth。 |
| 预渲染文字 bitmap (`rasterText`) | —（新增；默认开） | 开 | 为每个文字层（含序号层）写入裁剪后的 raster `imageData` + 边界，并合成进 PSD 预览图；**保留 text 块**（仍可编辑）。PS 打开直接见字（已用 Photoshop 2022 实测）；关闭 = 旧行为（PS 打开文字层可能为空，需要 Update text layers）。光栅为近似预览，编辑文字后以 PS 重排为准；光栅化字体找不到时会回退本机字体并 warning（文字层字体名不变）。 |
| 对指定分组自动涂白 (`dialogOverlayLabelGroups` / `dialogOverlayTolerance`) | 启用对话框自动涂白 + 指定分组 + 容差 | 关；分组空；容差 `16` | **近似实现**：从文字位置 `(x,y)` 的像素起按容差（0–255，逐通道）做 4 邻域连续填充得到选区 S → 再并入被 S 包住的「洞」（气泡里的旧文字墨迹）→ 略微收缩（2pt）→ 生成单独的 `dialog-overlay` 图层（位于 `bg` 之上、文字层之下）。**旧文字会被大面积抹掉，笔画中心可能少量残留**；只对指定分组生效，且按**全量 label** 的分组匹配（不受文件/分组勾选影响）。保护：选区/填充面积 ≥85% 画面、bbox 任一维 < 20pt 等效像素、过小时跳过并 warning。分组名多个用英文逗号分隔（如 `框内`、`框外,心理`）；建议只对「气泡内」分组启用并先小批量试。 |
| 外部图源文件夹 (`imagesDir`) | 图源文件夹 | 空 | 指定本机图片文件夹的绝对路径（等价 PS 插件选「图源文件夹」）。留空 = 用 ZIP 里的 `images/` 或 txt 同级的 `images/`。 |
| 图片匹配方式 (`match`) | 按顺序匹配图片文件 | `auto` 自动（先按文件名，再按顺序） | 可选 `name` 仅按文件名、`order` 按顺序。`auto` 在按名一个都对不上时自动按顺序并在摘要/日志里提示（请核对）。 |
| 替换图源后缀 (`imageSuffix`) | 替换图片后缀名 | 空 | 例如 `.png`：用同名 `.png` 代替文本里的 `.jpg` 图源。 |
| 缺图时用空白画布生成 (`textOnly`, `width`, `height`) | —（新增） | 关；`1000 × 1500` | 缺图页面改用白色空白画布生成（只写文字图层）。纯 txt 直接出 PSD 的方式。宽高可改。 |
| 选择文件 / 选择分组 (`selectedFiles`, `selectedGroups`) | 导入图片选择 / 导入分组选择 | 默认全选 | 在「输入摘要」里勾选。未选中的文件/分组不写入 PSD。 |
| 文本语言 (`lang`) | 选择文本文件 | 自动（优先带字体版） | ZIP 多语言时在「输入摘要 → 文本语言」切换。 |

### 不支持 / 不适用的 PS 插件能力

| PS-Script 能力 | 本软件 | 说明 |
|---|---|---|
| 自定义动作（每导入一段文字后 / 打开、关闭文档时执行 PS Action） | ❌ **不支持** | PS 动作依赖 Photoshop 本体执行，本软件不运行 Photoshop。需要批处理时请生成 PSD 后在 Photoshop 里手动运行动作。 |
| 文档模板（`doc_template`：自动 / 不使用 / 自定义模板） | ⚠️ 不导入 `.psd` 模板 | 默认「不使用模板」：直接新建 PSD，自动字号 = `min(宽,高)/90` 像素、横排。**不读取**用户的 `.psd` 模板图层/样式。原始 PS-Script 的 Auto 模板在中文 PS 里是 `zh.psd`（SimHei 18pt 竖排）、英文是 ArialMT 18pt 横排——界面顶部「快速预设」可套用**格式近似**（仅字体 / 字号 / 方向；中文竖排实验项），不等价于导入模板。 |
| 输出文件类型（PSD / TIFF / PNG / JPG） | 仅 PSD | 固定输出 PSD（每个图片页一个）。 |
| 「导入后不关闭文档」「导入完成后在 PS 中保持打开」 | 不适用 | 本软件不操作 Photoshop 窗口；生成的文件在 ZIP 里。 |
| 在 PS 中打开的文档内直接修改文字（预览 / 撤销） | 不适用 | 生成的是新 PSD 文件；改内容请重新导出文本再生成（或直接用 PS 编辑 PSD）。 |
| 根据当前打开的 PSD 模板、图层结构处理 | 不适用 | 输入只有文本 / 图片包；不读取用户现有 PSD 模板。 |

---

## 功能对照 / 差异表

| 功能 | PS-Script 插件 | LabelPlus PSD Studio |
|---|---|---|
| 解析 LabelPlus 文本、创建可编辑文字层 | ✅ 在 Photoshop 当前文档中创建 | ✅ 直接写入 PSD 文字层（`ag-psd`），默认带预渲染 bitmap，PS 直接见字（2022 实测） |
| 带字体版文本 / 按框替换字体 | ❌ 原插件不读字体块 | ✅ **新增**：`rps/ops` PostScript 名 → 显示名 → 别名表；`rf → of → 全局 → 默认` 可切换，`B/H` 字重近似 |
| 选择性导入部分文件、分组 | ✅ | ✅ 界面勾选 + CLI `--files` / `--groups` |
| 更换图源：不同尺寸 / 按顺序 / 替换后缀 / 外部图源文件夹 | ✅ | ✅ 自动/文件名/顺序匹配、`--image-suffix`、`imagesDir` / 外部图源文件夹 |
| 文本替换 `A->B|C->D` | ✅ | ✅ 同格式、同循环替换语义 |
| 字体、字号、行距、文字方向 | ✅ | ✅ 同名选项（竖排为实验性） |
| 文字颜色、消除锯齿、PPI | ✅ | ✅（PPI 只改元数据，不重采样） |
| 导出标号 | ✅ | ✅ 额外 Arial 序号层，`Label` 组 |
| 不对图层分组 | ✅ | ✅ |
| 不输出未标号图片 | ✅ | ✅ |
| 自动涂白（对话框） | ✅ 实验功能 | ⚠️ **近似实现**：背景色 4 邻域填充 + 并入被包住的旧字墨迹 + 2pt 收缩 + 单独 `dialog-overlay` 层；旧字大面积抹掉、笔画中心可能少量残留；85% 画面 / 20pt 下限保护；效果可能与 PS 不同，请人工检查 |
| 多语言完整包 | 需要自己选对 txt | ✅ 自动列出候选语言，界面切换 |
| 纯 txt、无图片 | 需先有图源文件夹 | ✅ 外部图源文件夹；或 `textOnly` 空白画布（默认 1000×1500） |
| 自动识别图片 / 完整包 | 手动选图源文件夹 | ✅ ZIP 自动用 `images/`，支持按名 / 按序 / 后缀 |
| 自定义动作（PS Action） | ✅ | ❌ **不支持**（依赖 Photoshop） |
| 文档模板（doc_template） | ✅ 默认 Auto → 中文 PS 的 `zh.psd`（SimHei 18pt 竖排）/ 英文 ArialMT 18pt 横排 | ❌ 不导入 `.psd` 模板；默认「无模板 → 自动字号 + 横排」；提供「PS 中文 / 英文默认模板」**格式预设**做近似（中文竖排实验项） |
| 输出 TIFF / PNG / JPG | ✅ | ❌ 仅 PSD |
| 文字层预渲染 bitmap（PS 打开直接见字） | PS 自己排版 | ✅ 新增 `rasterText`（默认开，PS 2022 实测可见字）；PS 里编辑文字后以 PS 重排为准 |
| 需要安装 Photoshop | ✅ 必须 | ❌ 不需要；纯 Node.js，本机离线 |
| 运行环境 | Photoshop + JSX 脚本 | Node.js 本地 Web 服务（浏览器界面）+ CLI |
| 可脚本化 / 批处理 | JSX | CLI（`cli.mjs`）与本地 HTTP API |

**坐标 / 字号 / PPI 说明**

- 文本位置 `(x, y)` 是相对页面宽高的归一化坐标，写入 PSD 文字层的 `transform = [1, 0, 0, 1, width × x, height × y]`（与 PS 插件 `textItemRef.position = [doc.width*x, doc.height*y]` 对应）。文字层首行基线左端在 `(tx, ty)`。
- 字号以 **pt** 写入 PSD。自动字号：`auto_px = min(宽, 高) / 90`，`pt = auto_px × 72 / 有效PPI`（有效 PPI = `ppi > 0 ? ppi : 72`）。默认 72 PPI 时 pt 数值 = px 数值；设置 PPI 后自动字号自动换算，**渲染出来的像素大小不变**。
- 显式字号（如 28pt）时：PS 重绘像素 `px = pt × PPI / 72`。所以 **PPI 越高，同一 pt 在 PS 里显示越大**（300 PPI 下 28pt ≈ 116.7px；72 PPI 下 28pt ≈ 28px）。想保持固定像素大小就同时调整 pt，或把 PPI 留在 72。
- 不读取原图自带的 DPI 元数据（统一按上面的有效 PPI 计算）；要匹配原图 DPI 请显式传 `ppi`。
- 更细的 PS 行为研究 / 实测（含 PS 2022 开图验证）见 `docs/research.md`、`docs/core-report.md`。

---

## 输出 ZIP 与 PSD 结构

下载的文件名：`<输入名>-PSD.zip`（如 `demo.zip` → `demo-PSD.zip`）。解压后：

```text
demo-PSD.zip
├─ PSD/
│  ├─ 0001.psd
│  └─ 0002.psd
├─ manifest.json      ← 生成时间、源文件、语言、所用选项、统计、每页尺寸/文字层数、警告
└─ 说明.txt            ← 打开提示
```

**每个 PSD 的图层结构**（从下到上）：

```text
bg                        ← 背景层：原图（完整尺寸、原始像素）
├─ dialog-overlay         ← 仅当启用自动涂白且命中时：近似涂白层（在文字层之下；透明底全画布 RGBA）
├─ 框内                    ← 分组（按 LabelPlus 分组名；「不分组」时文字层平铺成子层）
│  ├─ 你好，世界！          ← 可编辑文字图层（图层名 = 文本；换行显示为空格；默认带 raster imageData）
│  └─ …
├─ 框外
│  └─ …
└─ Label                  ← 仅当「导出标号」开启：序号文字层（ArialMT；位置同正文）
   ├─ 1
   └─ 2
```

- 图层顺序 / 分组与 PS 插件尽量对齐（`children` 自底向上：`bg` → `dialog-overlay` → 分组/平铺文字层 → `Label`）；文字层内容与 LabelPlus 文本一致（应用文本替换后）。
- **文字层默认带预渲染 bitmap**（`rasterText: true`）：每个文字层写 `imageData` + 边界，并 alpha-over 进 PSD 的 composite 预览 → Photoshop 打开**直接见字**，文字仍是可编辑的 `LayerKind.TEXT`（PS 2022 实测）。在 PS 里编辑文字 / Update 后，PS 按 text 块重排；光栅只是近似初始预览（竖排标点、字距等细节未完全模拟）。关闭后（`rasterText:false`）恢复旧行为：只有文本块，PS 打开可能看不到字，需要 Update text layers。
- **空内容文本框**不生成正文文字层（计入「跳过空框」）；若开启「导出标号」，空框仍会获得序号层（PS 同）。
- **序号层**：每个被选中的框（含空内容）一个，`Label` 组下；字体 `ArialMT`、字号 = 正文有效字号、消锯齿 smooth、横排、**位置与正文相同（会叠在首字上）**；字号/位置与 PS-Script 模板 18pt 的行为略有差异，已在此注明。
- **自动涂白层** `dialog-overlay`：在 `bg` 之上、文字层之下；仅当有命中且通过安全阀时存在（否则 warning）。详见[选项说明](#选项说明对照-ps-script)。
- 缺少图片的页默认跳过（或 `textOnly` 白色空白画布生成）；`textOnly` 页 `missingImage=true` 但 PSD 正常输出。
- `manifest.json` 里没有绝对路径（只记录源文件名与选项），可随项目归档。
- 文字层可编辑性、字体名、字号、颜色、行距、方向、PPI、raster imageData、分组、坐标等已用 `ag-psd` 回读断言（见 `e2e/` 与 `tests/`）；Photoshop 2022 实际打开结果见 `docs/core-report.md` §7.3 与 `samples/previews/`。最终显示以 Photoshop 为准。

> 提示：文字层带光栅 bitmap 后 PSD 会更大（每层一张裁剪后的 RGBA 预览）；大页 / 很多框时生成也会更慢（示例 2 页 800×1200、13 个光栅层约 1 秒）。追求速度可在高级里关掉「预渲染文字 bitmap」（但 PS 打开可能不显示字）。

---

## 命令行 CLI

不打开界面也能批量生成（同一套核心引擎）：

```bat
:: 生成完整包
node cli.mjs samples\demo.zip --out out\demo

:: 只看输入摘要
node cli.mjs samples\demo.zip --analyze

:: 带字体 txt + 外部图源 + 常用选项
node cli.mjs translations\zh-CN.fonts.txt --images-dir images --out out\zh-CN ^
  --font "Microsoft YaHei" --font-size 28 --leading 130 ^
  --direction horizontal --color "#d11a2a" --antialias 4 --ppi 300 ^
  --font-mode replace --index --no-layer-group --files 0001.jpg,0002.jpg --groups 框内,框外

:: 纯 txt、无图片 → 空白画布
node cli.mjs translations\zh-CN.fonts.txt --out out\blank --text-only --width 1200 --height 1600
```

`node cli.mjs --help` 有全部参数（`--replace`、`--overlay-groups`、`--overlay-tolerance`、`--match order`、`--image-suffix .png`、`--no-font-info`、`--json` 等）。常用选项与界面一致。

---

## 常见问题 FAQ

### Q1：双击 `start.bat` 提示找不到 Node.js / 版本太旧？
装 [Node.js 18+ LTS](https://nodejs.org/)（Windows 选 `.msi` 安装包，一路下一步），重新双击 `start.bat`。或者用命令行 `node server.mjs` 启动。`start.bat` 里的报错窗口会停住显示原因。

### Q2：端口 8790 被占用 / 浏览器没自动打开？
- 如果已经有一个 PSD Studio 在跑，直接打开 <http://127.0.0.1:8790/> 即可。
- 换端口：`start.bat --port 8791`，然后手动打开 <http://127.0.0.1:8791/>。
- 浏览器没弹出：复制黑窗口里打印的 `本地地址`（`http://127.0.0.1:8790/`）到浏览器打开。推荐 Edge / Chrome。

### Q3：生成时提示缺图 / 没有生成任何 PSD？
- 用完整 ZIP（带 `images/`）最省事；或把 txt 拖入后，在「高级选项 → 图源匹配 → 外部图源文件夹」填图片文件夹**绝对路径**（如 `D:\project\images`），等待自动重新分析，确认摘要里的「图片匹配」变成 `n / n`。
- 检查图片文件名是否与文本里的 `>>>>>>>>[文件名]<<<<<<<<` 一致（大小写、扩展名）；也可以改用「替换图源后缀」（如 `.png`）或「按顺序匹配」。
- 真的没有图片：勾选「缺图时用空白画布生成（仅文字）」，设好宽高（纯 txt 也能生成）。
- 生成失败页会给出原因；展开「查看生成日志」可看到每页是被跳过还是解析失败。

### Q4：打开 PSD 后字体不对 / 变成替代字体？
PSD 的文字层只记录字体名（不嵌入字体文件）。请在本机安装对应字体，或把「全局字体」改成你电脑上有的字体（如 `Microsoft YaHei` / `SimSun`）；带字体文本的「替换字体」也可在导出端改成已装字体。PS 里缺字体时用替代字体显示是正常现象，安装后重新打开 PSD 即可。
文字层字体名始终保留；**预渲染 bitmap** 若找不到对应光栅字体，会回退到本机已装字体并写 warning（所以刚打开看到的 bitmap 可能和最终字体略有差别；在 PS 里编辑 / Update 文字后按 PS 实际字体重排）。
`字体优先顺序` 选 `replace` 时，替换字体优先于原文字体；想强制全部用某个字体，可关掉「按框字体」开关并填全局字体（或选 `仅用全局字体`）。

### Q5：竖排文字排得不对？
「竖排」是**实验项**：写入 `orientation: vertical` + 竖排光栅近似（PS 2022 实测简单竖排可以重绘）。但 ag-psd 官方仍提示竖排可能影响文件兼容性，标点旋转 / 字距 / 换列等细节也未完全模拟，不同 PS 版本可能有差异。**默认横排更稳**；如需要「PS 中文默认模板」可点顶部快速预设（SimHei 18pt 竖排），生成后务必先在 Photoshop 里检查。若不对，改回横排或直接在 PS 中手动调整。

### Q6：自动涂白好像没效果 / 被跳过 / 涂过头？
自动涂白是**近似实现**：从文字位置按背景色做 4 邻域填充得到选区，并并入被选区包住的旧文字墨迹，略微收缩 2pt 后画在单独的 `dialog-overlay` 层上。
- 会**抹掉旧字**，但 2pt 收缩可能让笔画中心少量残留；复杂渐变 / 网点 / 不封闭气泡 / 相邻气泡相连可能漏选或多选。
- 只对「涂白分组」里列出的分组生效；按**全量 label** 的分组匹配（不受文件 / 分组勾选影响）。多个组名用英文逗号分隔（如 `框内`、`框外,心理`）；建议只对气泡内分组启用，先小批量试。
- 保护规则（命中会写 warning 并跳过）：选区或填充面积 ≥ 85% 画面（多半是整页背景色）、包围盒任一维 < 20pt 等效像素、面积过小、无命中。容差 0–255 可调。
- 效果与 PS 的魔棒/填充可能有差异，生成后请人工检查。

### Q7：大文件 / 大 ZIP 会不会很慢 / 上传失败？
- 单文件上传上限默认 **1024 MB**，可用 `--max-upload-mb 2048` 调大；超限会明确报错。
- 上传时顶部显示上传百分比；生成时有阶段进度和日志。PSD 写入是单线程顺序处理，页数多时请耐心等待（黑窗口不要关）。
- 默认 `rasterText=true` 会为每个文字层渲染 bitmap，**较慢也更大**（示例 2 页 800×1200、13 个光栅层约 1 秒）；大页 / 很多框时可在高级里关掉「预渲染文字 bitmap」，但 PS 打开可能先看不到字。
- 临时文件在 `%TEMP%\psd-studio\port-8790\`；磁盘空间要留够（每页 PSD ≈ 原图 + 文字 bitmap）。生成结果默认保留 12 小时，重启服务会清空上次临时文件。
- 如内存吃紧，建议分批选文件 / 分组生成。

### Q8：多语言 ZIP 怎么选语言？会同时生成多套吗？
不会同时生成。ZIP 里有多套译文时，摘要区会显示「文本语言」，默认通常优先带字体版；切换语言会重新分析（文件/分组会重置为该语言）。一次生成一种语言；要另一语言再切一次生成即可。

### Q9：带字体版 txt 里的字体显示名和 PSD 里的字体名不一样？怎么知道实际写入了什么字体？
会做常见「显示名 → PostScript 名」映射（如 `微软雅黑 → MicrosoftYaHei`、`黑体 → SimHei`、`Arial → ArialMT`）；不认识的名称**原样写入**（PS 可能替代成别的字体）。优先用带字体 JSON 里的 `ops`/`rps`（PostScript 名），没有才用显示名 + 别名表。
**生成结果页会显示「实际写入字体」**（PS 字体名 × 层数），可以据此核对。真实数据里很多字体只有显示名、命中不了别名表（例如 `黑体W12`、`圆体原文`），此时建议：在导出端补 PostScript 名；或把「全局字体」改成本机已装字体（关掉按框字体 / 选 `仅用全局字体`）；或 CLI 用 `--font-map "显示名=PS名|…"` 自定义映射（界面暂无 font-map 输入）。

### Q10：生成后想改文字 / 改字体但不想重新导出？
可以直接在 Photoshop 里编辑 PSD 文字层；或改导出文本 / 带字体文本后，重新拖入生成。点「重新生成 PSD」会用当前选项重新跑一次（不需要重新上传）。

### Q11：怎么把生成结果分享给别人 / 归档？
`PSD/` 里的 `.psd` 可直接发送；`manifest.json` 记录了生成选项与警告。软件本身不上传任何数据。

### Q12：Windows 以外的系统能用吗？
服务端和 CLI 是纯 Node.js，macOS / Linux 都能 `npm start` / `node server.mjs` / `node cli.mjs`；`start.bat` 仅 Windows。打开 `http://127.0.0.1:8790/` 用浏览器操作即可。

### Q13：Photoshop 打开后文字层是空的 / 看不到字？
请确认高级选项里的 **「预渲染文字 bitmap」** 是开启的（默认开）。`ag-psd` 只写 text 块时，Photoshop 打开文字层 `bounds=0`、不显示字（实测）；本软件默认给每个文字层写入 raster `imageData` 并合成进预览，所以 PS 打开应直接见字。若你手动关掉了它，重新打开再生成一次；或在 PS 里选中文字层执行 Update text layers。
光栅化依赖 `@napi-rs/canvas`（已随 npm 依赖安装）；如果它加载失败，生成日志 / warnings 会提示「文字层光栅化不可用」，此时文字层只有文本块。

### Q14：为什么 28pt 的字体在 300 PPI 下看起来很大？
PPI 是分辨率元数据，不重采样像素。Photoshop 重绘时按 `px = pt × PPI / 72` 换算：28pt 在 72 PPI ≈ 28px，在 300 PPI ≈ 117px。想保持同样的像素大小，请把字号按 `72/PPI` 调小，或把「设置 PPI」关掉（72）。自动字号（0）已经按有效 PPI 自动换算 pt，所以像素大小不变。

### Q15：为什么生成结果里没有出现某个空文本框？序号层却多了？
空内容的 LabelPlus 框会被跳过、不生成正文文字层（界面「跳过空框」有计数，PS 插件也是这样）；如果勾选了「导出标号」，每个被选中的框（含空框）仍会有一个序号层（PS 同）。

### Q16：生成时选了分组 / 文件，为什么自动涂白还会用到没选中的框？
自动涂白按**全量 label** 的分组匹配（PS 语义），不受文件 / 分组勾选影响；勾选只决定哪些页 / 哪些组的文字层会生成。若不想让某组被涂白，请改「涂白分组」的组名列表。

---

## API（进阶）

本地服务除了页面还提供 JSON API（`Content-Type: application/json`；错误统一 `{ok:false, error:{message, code, detail?}}`）。仅本机 `127.0.0.1` 可访问，并校验 `Host` / `Origin`。

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/health` | `{ok, name, version, port, node, core:{ready,error}, sample, maxUploadMB}` |
| `POST` | `/api/analyze` | **上传**：`multipart/form-data`，字段 `file`（.txt/.fonts.txt/.json/.zip）；可带 `imagesDir`、`match`、`imageSuffix` 字段。返回 `{ok, inputId, name, size, sourceOpts, summary}`。**重新分析**：JSON `{inputId, lang?, imagesDir?, match?, imageSuffix?}`。 |
| `POST` | `/api/generate` | JSON `{inputId, options}` → `{ok, jobId}`（后台生成）。`options` 字段见下。 |
| `GET` | `/api/jobs/:jobId` | `{ok, job:{status:'queued'|'running'|'done'|'error', stage, stageLabel, progress, logs[], error?, result?}}`。`result` 含 `downloadUrl`、`downloadName`、`zipSize`、`stats`、`pages[]`、`warnings[]`、`manifest`。 |
| `GET` | `/api/download/:jobId` | 下载结果 ZIP（`Content-Disposition: attachment`）。 |
| `GET` | `/api/sample` | 下载示例包（`samples/demo.zip`，若存在）。 |

**`options` 字段**（全部可省略；默认值见括号）：

```jsonc
{
  "font": "",                  // 全局字体（""=不覆盖）
  "fontSize": 0,               // pt；0=自动
  "textLeading": 120,          // %
  "textDirection": "keep",     // keep | horizontal | vertical
  "textColor": "#000000",      // #RRGGBB；""=不改
  "antiAlias": 5,              // 0=不改 1=无 2=锐利 3=犀利 4=浑厚 5=平滑
  "ppi": 0,                    // 0=不改；>0 仅元数据
  "textReplace": "",           // "A->B|C->D"
  "outputLabelIndex": false,
  "noLayerGroup": false,
  "ignoreNoLabelImg": false,
  "dialogOverlayLabelGroups": "",
  "dialogOverlayTolerance": 16,
  "useFontInfo": true,
  "fontMode": "replace",       // replace | original | global
  "selectedFiles": ["0001.png"],   // [] = 全部
  "selectedGroups": ["框内", "框外"], // [] = 全部
  "lang": "zh-CN",
  "match": "auto",             // auto | name | order
  "imageSuffix": "",
  "imagesDir": "",             // 外部图源绝对路径
  "textOnly": false,           // 缺图页 → 空白画布（仅文字）
  "width": 1000, "height": 1500,
  "rasterText": true,          // 预渲染文字 bitmap（默认 true；false = 仅 text 块）
  "docTemplate": "no"          // 界面固定 no；core 另支持 "ps-zh" / "ps-en" 格式预设
}
```

示例（Node 22+，使用内置 `fetch` / `FormData`）：

```js
import { readFileSync } from 'node:fs';
const base = 'http://127.0.0.1:8790';
const fd = new FormData();
fd.append('file', new Blob([readFileSync('samples/demo.zip')]), 'demo.zip');
const a = await (await fetch(`${base}/api/analyze`, { method: 'POST', body: fd })).json();
const g = await (await fetch(`${base}/api/generate`, {
  method: 'POST', headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ inputId: a.inputId, options: { fontSize: 28, textColor: '#d11a2a', antiAlias: 4, ppi: 300 } }),
})).json();
let job;
for (;;) { job = (await (await fetch(`${base}/api/jobs/${g.jobId}`)).json()).job; if (job.status === 'done' || job.status === 'error') break; await new Promise(r => setTimeout(r, 300)); }
if (job.status === 'done') {
  const zip = Buffer.from(await (await fetch(base + job.result.downloadUrl)).arrayBuffer());
  // zip → PSD/0001.psd ... + manifest.json + 说明.txt
  console.log(job.result.stats, job.result.downloadName);
}
```

**安全限制**：仅 `127.0.0.1`；`Host` 必须是 `127.0.0.1:<port>` / `localhost:<port>`；跨站 `Origin` 的 `POST` 会被 403 拒绝；上传上限 `--max-upload-mb`；只接受 `.txt/.fonts.txt/.json/.zip`；上传以随机 ID 存在临时目录，下载 ID 随机不可枚举；`imagesDir` 只能读取本机绝对路径目录（本机单用户工具，无登录鉴权，请勿用端口转发暴露到公网）。

---

## 开发、目录与测试

```text
psd-studio/
├─ start.bat              双击启动（检查 Node → 启动服务 → 打开浏览器）
├─ server.mjs             本地 Web 服务（node:http；静态 + API；multipart 流式上传）
├─ public/                前端界面（index.html / styles.css / app.js / favicon.svg）—— 无框架、无构建
├─ lib/                   核心引擎（ESM）：labelplus 解析、zip/txt 输入、图源匹配、PSD 构建、涂白、光栅化
│  ├─ index.mjs           loadInput / generatePages / parseText / psdOptionsFromUi / readPsd …
│  ├─ labelplus.mjs       标准 + 带字体文本解析（含 ops/rps）、文本替换
│  ├─ input.mjs           txt/zip/json/目录 → 摘要
│  ├─ image-match.mjs     图源匹配（名称/顺序/后缀）
│  ├─ psd-builder.mjs     单页 PSD 构建（ag-psd）
│  ├─ raster-text.mjs     文字层预渲染 bitmap（@napi-rs/canvas）
│  ├─ overlay.mjs         自动涂白近似
│  └─ image.mjs           PNG/JPEG 解码
├─ cli.mjs                命令行（node cli.mjs …）
├─ tests/                 核心测试（node:test；57 tests：解析/输入/PSD/涂白/图片/CLI）
├─ samples/               演示样例（详见 samples/README.md）：
│  ├─ demo.zip            2 页 800×1200、zh-CN + en-US 各含 .txt/.fonts.txt、project.json（e2e 上传用）
│  ├─ demo/               解压目录形态
│  ├─ demo-psd/          默认输出样例；demo-psd-overlay/ 涂白+序号样例
│  ├─ previews/          合成预览图 + PS 2022 实开截图（ps2022-open-demo-psd-overlay-0001.jpg）
│  └─ demo-fonts-export.zip、demo-zh-CN.fonts.txt、real-222-*.txt  带 ops/rps 的真实导出样例
├─ e2e/                   CDP 端到端（cdp.mjs + run-e2e.mjs；真实 Edge + 上传 + 下载 + ag-psd 回读）
├─ docs/                  PLAN.md、research.md、core-report.md、ui-report.md、screenshots/
└─ package.json           scripts：start / e2e / test / cli
```

### 测试

```bat
:: 核心单测（psd-core）—— 57 tests / 57 pass
npm test                      :: 核心单测（node --test "tests/*.test.mjs"；57 tests / 57 pass）

:: 浏览器端到端（启动自己的临时服务 8791 + headless Edge 9342；约 70s）
npm run e2e                   :: = node e2e/run-e2e.mjs；需本机 Edge/Chrome 与 samples\demo.zip
```

> e2e 默认使用 8791 / 9342 端口；若被占用可 `node e2e/run-e2e.mjs --port 8797 --cdp-port 9345`；`--zip <file>` 可换样例；`--no-server` 连已启动的服务；`--keep-server` 保留服务调试。

- e2e 会：启动本地服务（8791） → headless Edge 打开 UI → 通过真实 `<input type=file>` 上传 `samples/demo.zip` → 检查摘要/选择 → 设置选项（含快速预设）→ 点生成 → 等结果 → 点「下载 ZIP」→ 用 `ag-psd` 回读 PSD 断言（文字层、字体、字号、颜色、消锯齿、坐标、PPI、分组、raster imageData、fauxBold）→ 再测「取消选文件/分组 + 不分组 + 导出标号 + 仅全局字体 + 文本替换」→ 切换语言 en-US 再生成 → 测「纯 txt 缺图报错 → 空白画布成功」→ 测「外部图源文件夹自动重新分析并生成」→ 测 UI 拦截不支持文件类型 → 测移动端布局 → 截图到 `docs/screenshots/` → 报告 `e2e/_out/report.json`。
- 端到端结果与截图见 `docs/ui-report.md`；核心设计与验证见 `docs/core-report.md`、`docs/research.md`、`docs/PLAN.md`。
- 没有 UI 时，也可用任意 HTTP 客户端按上面的 API 验证。`e2e/_out/` 下有下载到的 ZIP、`server.log`、`report.json` 等产物（运行 e2e 后生成）。

---

## 隐私与安全

- 服务**只绑定 `127.0.0.1`**；页面只加载本地 `public/` 资源（无 CDN、无统计、无外链字体），所有处理在本机完成。
- 上传的文件、生成的 PSD / ZIP 存在系统临时目录（`%TEMP%\psd-studio\port-<端口>\`），默认 12 小时后清理，不写入项目目录、不上传网络。
- 界面上「外部图源文件夹」允许服务读取本机你填写的目录（仅用于读图片）——这是本机工具的正常功能，不会把文件发到别处。
- 上传上限、文件类型白名单、文件名清洗、随机 ID、Host/Origin 校验、CSP（`default-src 'self'`）等已实现；但本工具**没有登录/权限系统**，请不要把它暴露到局域网/公网或通过反向代理给他人使用。

---

## 致谢与许可

- 文本格式与选项行为参考 [LabelPlus/PS-Script](https://github.com/LabelPlus/PS-Script)（v1.8.1）；带字体版格式为该项目的兼容增量。
- PSD 写入：[ag-psd](https://github.com/Agamnentzar/ag-psd)；PNG/JPEG 解码：`pngjs`、`jpeg-js`；ZIP：`adm-zip`。
- psd-studio 自身以 **ISC** 许可发布，见本目录 `LICENSE` 与 `package.json`；npm 依赖许可见 `THIRD_PARTY_NOTICES.md`。
- 本项目为独立工具，与 LabelPlus / Adobe 无隶属关系；Photoshop 是 Adobe 的商标。
