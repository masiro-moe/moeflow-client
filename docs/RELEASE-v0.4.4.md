# MoeFlow Client v0.4.4（R34：字体字重、导出修复、PSD 逐框结构、自动化涂白与同步降载）

- **发布日期**：2026-12-31
- **仓库**：<https://github.com/masiro-moe/moeflow-client>
- **Tag**：`v0.4.4`
- **版本**：`moeflow_client.__version__ = "0.4.4"`，`pyproject.toml` = `0.4.4`；前端构建为 **1.2.1**
- **性质**：R34 修复/功能更新版；包含本轮字体、导出、PSD 涂白、自动化、同步修复，以及此前 0.4.3 / 0.4.2 全部累积修复
- **许可**：客户端代码 MIT；psd-studio ISC；第三方依赖、前端构建产物、字体与模型适用各自许可（见 [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md)）

## 概要

0.4.4（R34）在 0.4.3 的基础上：

1. 修复特殊后缀字重（`-KL` / `-DB` 等）被 OS/2 错分，以及字体替换方案原文字体下拉同家族重复的问题，并同步线上前端、线上后端与客户端；
2. 修复客户端导出线上项目 PSD 时误调线上 `type=3` 接口与错误显示 `[object Object]` 的问题；
3. PSD 涂白改为逐框图层，支持「独立涂白组（按框分组）」与「每框同组（文字 + 涂白）」两种结构；导出叠加层提供三态；
4. 自动化「导出」步骤升级为「涂白」：可生成 Safe + hybrid 两套涂白层、自动跑生成式修图（自动/全部；LLM 判断灰置占位）、自动导出 PSD 文件夹或压缩包、打开项目导出文件夹；自动化范围增加「已选」；
5. 修复在线镜像同步的 `typeset_font` UNIQUE 冲突与 100 文件分页截断，降低只读镜像后台全量频率并增加失败退避/观测；prepare 补齐 typeset-fonts。

GitHub Release 提供**去模型完整客户端** `MoeFlow-R15-win-x64-nomodels.zip` 和**适用于 v0.4.3 的覆盖更新补丁** `MoeFlow-R15-patch-r34-v0.4.4.zip`。**历史 v0.4.2 / v0.4.3 Release 保留不动，不覆盖。** 含模型完整便携包仍只通过正式分发渠道提供，本轮未重新导出含模型完整包。

## 本轮新增与修复

### 1. 字体：特殊后缀字重与家族聚合（线上前端 / 线上后端 / 客户端三端）

- **现象**：字体替换方案编辑器的「原文（可多个）」下拉中，`A P-OTF リュウミン Pr6N` 出现 3 条同名选项；实际字体文件中的字重后缀（如 `B-KL` / `H-KL` / `M-KL` / `L-KL` / `DB-KL`）没有显示，且导入时被 OS/2 `usWeightClass` 错分：
  - `B-KL`=550 被归为 M，`H-KL`=700 被归为 B，`M-KL`=450 被归为 R；
  - 规范映射应为 `B/H/M/L`（`DB`/`DB-KL` 按既有项目约定归 H）。
- **共享前端**：
  - `sfnt.ts` 新增 `weightLetterFromSpecialStyle()`：优先识别 nameID 17 / 子族名中的显式 `-KL` / `-DB` 后缀，不再先看 OS/2 阈值；
  - 批量导入保留 `style`（子族名）并随记录保存；搜索支持 `style`；
  - 字体替换方案原文字体下拉按 `familyKey + italic` 聚合，同家族只显示一项并标出可用字重（`显示名 · L/R/M/B/H（英文/次级名）`）；旧 source 里指向任意字重记录也能正确回显家族项；
  - 目标字体选择、多字重聚合与导出仍沿用原有家族/字重逻辑。
- **客户端后端**：`font_strategy_local.py` 的 `_WEIGHT_ALIASES` 增加 `L-KL` / `R-KL` / `M-KL` / `B-KL` / `H-KL` / `DB` / `DB-KL` / `EB` 等；`DB` 按既有识别基准归 H。
- **线上后端**：`app/services/font_library.py` 的 `WEIGHT_ALIASES` 增加同一组保底别名（线上字体导入本已接收 `style` 字段与 `weight`）；线上前端/后端已同步部署到生产（后端镜像 `r34-20261230`）。
- **存量数据**：不会自动重写已落库的旧 weight_key；旧记录按原值显示。重新导入相关字体后使用修正后的字重解析。

### 2. 客户端导出线上项目 PSD 修复

- **根因 1（架构）**：自动化导出分支把 PSD 的 `type=3` 发给线上 `/v1/projects/<pid>/outputs`，但线上后端只支持 `ALL(0)` / `ONLY_TEXT(1)` / `ONLY_SOURCE(2)`，PSD 由客户端本地 psd-studio 生成。396ms 即失败。
- **修复**：在线项目 PSD 统一使用**本地只读镜像项目 ID** 调用本地导出 `POST /local/v1/projects/<localMirrorPid>/outputs`（`type=3` + 当前导出设置/目标语言），结果保存到客户端工作区并弹「导出完成」；`ExportModal` 的在线 PSD（整项目/按章节）也走本地镜像，镜像未就绪时给出可读错误，绝不回退线上 `type=3`。
- **根因 2（错误展示）**：请求层失败时抛出的 axios 封装对象是 `{type:'BASIC_FAILURE'|'VALIDATION_FAILURE', data:{code,message,...}}`，旧 `automationErrorText()` 只读 `detail` / `message`，最终 `String(error)` 显示 `[object Object]`。
- **修复**：`automationErrorText()` 兼容 `BASIC_FAILURE` / `VALIDATION_FAILURE` / `NETWORK_FAILURE` / `CANCEL_FAILURE` / `OTHER_FAILURE`、嵌套 `data/detail/message/code`、校验字段对象与 FastAPI detail；导出弹窗复用同一解析。
- 非 PSD 内容与网页端的线上导出行为不变。

### 3. PSD 涂白逐框结构、两种结构与导出叠加层三态

- **逐框**：hybrid 导出不再调用 `mergeHybridLayersForExport()` 生成全局「整泡」「仅文字」两层，而是直接使用 `runHybridPage()` 的逐框 `layers`：
  - 每个接受框独立成层，整泡层名 `涂白·整泡（hybrid-b）`，仅文字层名 `涂白·仅文字（hybrid-a/n）`；同框最多 2 层，不跨框合并、不生成空透明占位层；
  - 合成预览顺序仍为 B 在下、A/N 在上，与导出浏览 hybrid overlay 一致。
- **两种结构**（`whitenLayerMode`，对 Safe 与 hybrid 均生效）：
  - `singleGroup`（「独立涂白组（按框分组）」）：`bg → 涂白组 → 每框子组 #NN（该框的涂白层）→ 框内/框外文字组`；
  - `perBox`（「每框同组（文字 + 涂白）」）：`bg → 框内/框外 → 每框子组 #NN（涂白层 + 文字层）`。
  - 多语言与 `noLayerGroup=true` 下 `perBox` 按既有规则安全回退并写 warning；无对应文字层的涂白层仍放入单独「涂白」组。
  - 导出浏览 whiten state 模式也按框建立子组：`singleGroup` 保留框内 state 层顺序，`perBox` 允许（多语言/noLayerGroup 除外）；跨框全局顺序可能与导出浏览平铺清单有细微差异，写入 warning。
  - 修复重复原图页的 hybrid 缓存串页：`_collect_hybrid_layers` 选择排序改为 `(idsMatch, created, mtime, key)`，同页缓存优先；无同页匹配才回退同 sha 最新缓存并 warning。
- **导出叠加层三态**（`whitenOverlayExportMode`，本页存在导出浏览 whiten state 时生效；默认 `allWithVisibility` 保持旧行为）：
  - `all`：全部叠加层，忽略导出浏览 hidden，全部按可见写入 PSD；
  - `allWithVisibility`：全部写入，隐藏层作为不可见图层保留；
  - `visibleOnly`：只导出当前可见叠加层，隐藏层不写出。
  - 旧 `whitenExportAll` 兼容保留并映射：`true → allWithVisibility`、`false → visibleOnly`。
- **界面**：导出设置中可见「图层结构」与「导出叠加层」选择器；hybrid 模式下结构选择不再禁用；相关摘要/提示同步更新。

### 4. 自动化「涂白」与「已选」范围

- **步骤**：底部「导出」步骤改为「涂白」（内部 step id 保留 `export` 兼容旧状态/旧预设）；执行顺序为 run → font → 涂白准备 → 可选自动导出。
- **自动涂白**：为左上范围（本页/本章/全部/已选）内所有图片生成 **Safe + hybrid 两套涂白层**，写入导出浏览缓存与 whiten-state，后续 PSD 导出可按三态叠加层设置读取。新本地后端接口：
  - `POST /local/v1/automation/whiten/page`（单页）
  - `POST /local/v1/automation/whiten/prepare`（批量；`async=true` 返回 job，另有 job 查询/取消接口）
  - 单页失败以 `partial/error` 返回，不拖垮整批；生成式模型缺失时 Safe/hybrid 与 state 仍完成。
- **开启自动化生成**：为范围内图片自动运行生成式修图（LaMa-Manga）；目标模式三选一：
  - `自动`：使用现有自动候选（没有确定性 Safe 层的框），高置信自动生成、低置信跳过；
  - `LLM判断`：**本版灰置占位按钮，尚未实现**（后端 `llm` 明确 422，不会伪装为自动/全部）；
  - `全部`：对范围内所有目标框生成（低置信也生成）。
  - 自动涂白与生成式可独立开启，也可只开一边。
- **完成后自动导出**：可选 `压缩包`（默认，PSD ZIP 保存到工作区）或 `PSD 文件夹`（新接口 `POST /local/v1/automation/exports/save-psd-folder` 把 PSD 导出包展开为 `exports/<项目名>/<导出名>/`，内含 PSD、manifest、说明）；「完成后打开导出文件」只打开对应项目的导出文件夹（保留可直接点击立即打开的按钮），不直接打开 ZIP/PSD。
- **已选范围**：复用图片总览的 Ctrl/Shift 多选选择集合（`useImageMultiSelect`），新增范围 `已选`；框选/识别文本/识别字体/翻译/涂白/生成式均按多选图片执行；空选阻止并提示；在线项目映射为本地镜像文件 ID。摘要/进度/报告显示「已选 N 页」。
- **已知限制**：PSD 自动导出仍按整个项目（或章节）导出，不裁剪已选页（本地 PSD 接口仅支持 FULL/CHAPTER）；「已选」已作用于 run/font/whiten/generative。

### 5. 客户端同步 P0 修复（降频、分页与 UNIQUE）

- **typeset_font UNIQUE**：旧 `pull_sync` 建立本地 typeset 索引只读 `source.sid`，但只读镜像/转换副本该字段为 NULL（映射在 `online_source_map` / `online_conv_source_map`），导致已有 typeset 行被误判为不存在并 INSERT，报 `UNIQUE constraint failed: typeset_font.slid, typeset_font.target_language`；异常使 cursor 不推进、反复全量重试。现已：
  - 以本地 `slid` 为键建立索引与删除判断，覆盖全部三种映射；
  - typeset 段在一个写事务内完成，INSERT 使用 `ON CONFLICT(slid,target_language) DO UPDATE ... WHERE dirty=0` 兜底并发/旧数据；
  - 保留本地 `dirty=1` 行与本地独有 source 行，远端删除只删除安全行。
- **分页截断**：客户端此前多处请求 `limit=1000`，服务端上限 100，且按 `len(batch)<1000` 判短页，导致 203 文件项目只处理前 100。现统一 `limit=100` 并按 `x-pagination-count`/短页/去重翻完；`pull_sync`、`online_bridge` 的 prepare、`online_actions` 批量读取/转换全部覆盖；prepare 同时补齐 `typeset-fonts`。
- **只读镜像降频**：`uploaded_local!=1` 且无上传 journal 的只读在线镜像，仅在在线工作区活跃（`POST /sync/active` 心跳）时参与自动探测/全量；工作区关闭后不发后台请求。本地上传项目、有 journal 的旧上传项目与 `sync_enabled=1` 的转换项目不受影响。
- **TTL/退避**：非活跃全量 TTL 900s、活跃 300s，大项目 ×2；自动全量最小间隔 60s（可配置）；同一项目并发 pull 去重；429/5xx 退避 60s→300s；apply 失败 60s→120s→240s→480s→600s，同一远端快照连续 3 次 apply 失败后停止自动重拉并熔断（手动拉取或远端指纹变化恢复）。
- **观测**：`pull_sync_state` additive 增加 `failed_full_count` / `last_apply_error`；`/sync/status` 返回只读镜像/auto_pull/失败/熔断/最小间隔等字段。`MOEFLOW_PULL_*` 环境变量可调参。
- **未做**：`/api` 直写 self-write 抑制、后端统一 revision/增量协议、prepare 与 pull 单飞合并、在线项目列表分页/搜索/进出速度优化等 P1/P2 项留待后续版本。

## 验证

- **前端**：全量 Jest **196 suites / 3222 tests** 通过；`tsc --noEmit` 仍为仓库既有 **122** 个错误（本轮改动相关文件新增 0）；`ExportSettings` 页浏览器实测加载无控制台/网络错误，能看到「图层结构」「导出叠加层」三态与新的 hybrid 文案。
- **psd-studio**：`node --test "tests/*.test.mjs"` **181 passed / 0 failed**。
- **客户端后端**：导出/导出浏览/PSD/自动化涂白测试组、字体/网络守卫/同步 P0/分页/pull_sync 测试组均通过（含新增回归 17 + 15 + 7 项及字体别名测试）。
- **打包**：
  - 去模型完整包：10,085 个文件，641,822,060 B（612.1 MB），全量 manifest 逐一 SHA-256 校验通过、无 `.onnx`、无用户数据/密钥；
  - 覆盖补丁：应用于干净 v0.4.3 完整包后，33 个 payload 文件逐一校验通过，`BUILD-INFO.app_version=0.4.4`，新前端/工具链已包含；
  - 解压后客户端启动健康检查 `/local/v1/health` → `version=0.4.4`，静态 `/ui/` 使用新 `index-RbfCCJv6.js`。
- **线上**：线上前端已部署本轮字体字重修复构建（保留 workspace notice 与运行时配置）；线上后端新镜像 `r34-20261230` 三服务健康，`/ping` 200，构建号 `r34-20261230`；公网首页加载无控制台错误。

## GitHub Release 资产（v0.4.4）

1. `MoeFlow-R15-win-x64-nomodels.zip`
   - **大小**：231,418,241 B（约 220.7 MB）
   - **SHA-256**：`4500e8e12a33d72a089b75b96a038db78a6b0c36b5c8de8b516aef2641fc66ed`
   - **内容**：v0.4.4 去模型完整客户端：便携 Python 3.11 runtime/site-packages、应用源码与编译 .pyc、最终 R34 前端（1.2.1）、psd-studio（含本轮逐框结构与三态改动）、node.exe、空 `data/`；**无任何模型权重（无 `.onnx`）**、无第三方 source map。解压后双击 `启动 MoeFlow 测试版.cmd`。
2. `MoeFlow-R15-win-x64-nomodels.zip.sha256`
3. `MoeFlow-R15-patch-r34-v0.4.4.zip`
   - **大小**：1,717,926 B（约 1.64 MB）
   - **SHA-256**：`34cc813f2c8d6d2499b59889a0add95afd898f2dc16192cafee695009f6c7624`
   - **适用**：此前 v0.4.3 客户端（去模型或含模型）；解压覆盖到客户端根目录即可升级到 v0.4.4，保留 `data/`；不适用于 v0.4.2 及更早版本（请直接用完整包或先升级 v0.4.3）。
   - **内容**：33 个覆盖文件（app 源码/相关 .pyc、最终前端资源、psd-studio 的 `cli.mjs` / `lib/psd-builder.mjs` / `lib/whiten-hybrid.mjs`、`BUILD-INFO.json`、`使用说明.txt`）以及升级说明/overlay 清单；不含 `runtime/`、`models/`、`data/`、模型权重与 `.map`。旧前端资源不主动删除，新 `index.html` 不再引用。
4. `MoeFlow-R15-patch-r34-v0.4.4.zip.sha256`

## 升级

1. 新用户：下载 `MoeFlow-R15-win-x64-nomodels.zip`，解压到新目录，核对 SHA-256 后启动；模型按 [`docs/models/README.md`](models/README.md) 另行放置或使用正式渠道含模型包。
2. v0.4.3 用户：关闭客户端，下载 `MoeFlow-R15-patch-r34-v0.4.4.zip` 与 `.sha256`，核对 SHA-256，将补丁内文件按原目录结构解压覆盖到客户端根目录，重新启动；无需重新下载完整包，不影响 `data/` 与模型。版本应为 0.4.4。
3. v0.4.2 及更早用户：请直接使用 v0.4.4 去模型完整包，不要跨版本套用仅适用于 v0.4.3 的补丁。

## 已知限制与后续

- 自动化「已选」不裁剪 PSD 自动导出的页内容（FULL/CHAPTER 限制）。
- 自动化生成式的「LLM判断」仅灰置占位，尚未实现。
- 本版**未包含**：无独显机器自动/GPU 模式的硬件回退修复（用户报告的 0 框/崩溃问题仍在队列）、在线团队/项目集/在线项目列表的翻页/搜索与进出性能优化、同步的增量协议与 self-write 回声抑制；这些作为后续迭代继续处理。
- 同步仍为「轻量探测变化 → 全量快照」模式；只读镜像关闭后无后台更新（打开在线工作区时由 prepare 刷新，含 typeset）；同步 apply 熔断为进程内状态。可关注 `/sync/status` 的 `failed_full_count`、`last_apply_error`、`requests_total` 等指标。
