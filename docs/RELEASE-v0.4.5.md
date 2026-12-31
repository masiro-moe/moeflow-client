# MoeFlow Client v0.4.5（R35 修正版：客户端在线项目列表、进出与编辑体验优化 + 同步状态显示修正 + 自动化范围导出）

- **发布日期**：2026-12-31
- **仓库**：<https://github.com/masiro-moe/moeflow-client>
- **Tag**：`v0.4.5`
- **版本**：`moeflow_client.__version__ = "0.4.5"`，`pyproject.toml` = `0.4.5`；前端构建 `index-BgO9jfsz.js`（客户端 `/ui` 版 index sha256 `4613446fe176713d75815071b86ac68612519efc0158e843e70d7c9173d4c345`）
- **性质**：**仅客户端在线项目**的体验优化版；包含此前 0.4.4 / 0.4.3 / 0.4.2 全部累积修复
- **范围**：**网页版前端、线上后端、线上数据均未修改或部署**。共享前端组件的新增能力均以客户端在线模式属性/回调门控，网页版行为不变。
- **许可**：客户端代码 MIT；psd-studio ISC；第三方依赖、前端构建产物、字体与模型适用各自许可（见 [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md)）

## 概要

0.4.5（R35）针对客户端在线项目的三个痛点，并在修正版中修复反馈的「同步异常/反复拉取」显示问题：

1. **看不到完整清单**：在线列表改为服务端分页 + 搜索 + 真实总数 + 进行中/已完结标签，团队 / 项目集 / 项目三层均可翻页查看全部条目；
2. **进出项目慢**：已有本地只读镜像时直接复用、不再每次进入全量 prepare；移除重复项目详情请求；准备请求单飞且可取消等待；
3. **编辑卡手**：远端变化不再整块重挂载工作区、不再触发全量 prepare；`/api` 直写纳入 self-write grace，避免自己编辑触发全量拉取的反馈环。
4. **误报同步异常**：自动化产物写回队列的失败不再把整体状态标成「同步异常」；状态条分开显示全量拉取与轻量探测次数，页面隐藏时暂停只读在线镜像的快速探测。
5. **自动化范围导出**：自动化范围选「已选 / 本页 / 章节」时，PSD 自动导出只包含所选页，不再导出整本。

## 本轮改动

### 1. 在线项目列表（仅客户端）

- **服务端分页**：团队 20 条/页、项目集 20 条/页、项目 12 条/页；读取响应头 `x-pagination-count` 显示真实总数（团队/项目集标题、项目标题与面包屑），不再用当前页数组长度当总数。
- **搜索**：三层各有搜索框（约 300ms 防抖；输入后回到第 1 页；清空后恢复完整当前页）。项目搜索与项目集、团队搜索都走服务端 `word` 参数。
- **项目状态标签**：`进行中`（`status=0`，默认）/ `已完结`（`status=1`）由服务端 `status` 过滤，前端不再二次过滤。已完结项目不再占用进行中的分页名额，两边的真实总数各自显示。
- **请求取消/防串台**：每层使用 `AbortController` + 递增 seq + 当前上下文 ref；快速切换团队/项目集、搜索或翻页时旧响应被忽略；取消映射为 `CANCELED`，不弹错误。
- **上下文恢复**：离开在线项目再返回，从 `sessionStorage` 恢复团队、项目集、页码、搜索词和状态标签；同时缓存最近一页数据，先立即显示再后台刷新（SWR）；刷新按钮重拉当前活跃层。
- **状态反馈**：区分加载、空、搜索无结果与错误（顶部错误栏 + 各列内联重试）；有旧数据时用轻量 loading 指示；页码越界自动夹到最后一页并重取。
- **深链**：保留 `?team=<id>`（`initialTeamId`）覆盖；若该团队不在恢复/第一页中会回落到当前页第一个团队（已知限制）。

### 2. 进入/退出与编辑流畅性

- **已有镜像直接复用**：打开在线项目时先本地 `online-lookup`；已有映射立即 `mirrorReady=true`，**不自动调用 `local-mirror/prepare`**；只有尚无镜像的项目才后台准备一次。状态条显示「本地镜像准备中…」。
- **移除重复项目请求**：删除在线工作区壳层重复的 `setCurrentProjectSaga`；项目详情统一由 `OnlineProjectFiles` 只拉一次并写入 redux。从列表进入总览实测 `/api/v1/projects/<pid>` 1 次。
- **prepare 单飞/取消等待**：前端同一项目并发触发共享同一个 Promise；离开项目/工作区时 `AbortController.abort()` 取消等待与状态更新（服务端可能继续收尾，见限制）。`prepareOnlineLocalMirror` 支持 `{ signal }`；后端 `refresh_mirror` 也按 `online_pid` 单飞，并发请求共享一次执行与异常。
- **远端变化原地刷新**：`SyncStatusBar.onRemoteChange` 不再 `reloadKey++` 重建 `ProjectFiles`，也不再调用 `prepareMirror`；改为更新项目元数据、刷新本地映射，并递增 `refreshToken` 让：
  - `ProjectFiles` 原地重校验目标；
  - `FileList` 原地重拉当前页/章节/进度/图片顺序；
  - `ImageTranslator` 只静默重拉当前页 sources（不清空 file、不整页重载）。
- **显式操作**：项目设置保存、目标增删、批量操作仍刷新元数据/当前页；目标变更仍会触发一次镜像准备（本地自动化需要新目标映射）；新增自动化条「重试准备本地镜像」按钮。
- **返回列表**：恢复列表上下文（与第 1 节联动）。

### 3. 客户端后端：自身写入抑制与 prepare 单飞

- **`online_manual_write`（add-only 表）**：`online_workspace.record_online_manual_write(db, method, path)` 仅对成功的 POST/PUT/PATCH/DELETE、`/v1/` 路径生效；从 `/v1/projects/<pid>` 直接取 pid，或从 `/v1/files/<fid>`、`/v1/sources/<sid>`、`/v1/translations/<tid>` 经 `online_*_map` 镜像表（及本地 `.sid` 兜底）解析 online pid；写入 `(online_pid, last_write_at, method, path)`，同项目只留最新一条。
- **proxy 接线**：`api/proxy.py` 在原有「写方法成功 + `/api/`」分支中，剥离 `/api` 与 `api_prefix` 后调用记录；独立 try/except，绝不改变响应或阻断原有 outbox 作废。
- **pull_sync 抑制**：`_last_self_write_at(pid, sid)` 纳入 `online_manual_write`；已有 8 秒 grace（`MOEFLOW_PULL_SELF_WRITE_GRACE_MS`）现在覆盖在线工作区直接 `/api` 手工写；grace 与最小全量间隔逻辑不变。
- **prepare 单飞**：`online_bridge.refresh_mirror` 使用进程内 registry + Event；leader 仍持 `_MIRROR_WRITE_LOCK` 执行，等待者不持镜像锁；失败异常原样传给等待者，finally 清理注册表，不缓存成功结果。

### 4. 同步状态显示修正（0.4.5 修正版）

用户反馈进入客户端在线项目后出现「同步异常/同步失败、反复拉取」。用 `C:\MSRMF` 的已有账号与数据副本检查并复现：

- 截图状态实际为：下行 `pull` 健康（`down.state=synced`、`version=15`、`full_pull_count=15`、`applied_total=24`），但 `online_outbox` 有 **5 条自动化产物写回失败**（`failed=5`，`done=100`）。
- `/local/v1/sync/status` 的聚合状态把 `online_outbox.failed/needs_attention` 也判为 `error`，于是顶部显示红色「同步异常」。这些失败项只是自动化产物写回失败，不影响线上项目同步（下行/manual 均正常）。
- 状态条 tooltip 将 `pull_count`（含轻量探测）写成「共 1912 次拉取」；实际 `full_pull_count=15`，其余 1897 次是轻量探测，因此看起来像“反复全量拉取”。
- 同时在线工作区持续发送 `active:true` 心跳，只读镜像每 8 秒做一次轻量探测；页面在后台/最小化时也继续探测，进一步增加计数与请求。

修正：

- `pull_sync` 聚合状态不再因 `online_outbox.failed/needs_attention` 判为 `error`；下行/manual 的真实错误仍为 `error`，待推/进行中的自动化项仍计入 `pending_up` 并显示 `syncing`。失败/已推计数仍原样保留在 `online_outbox`。
- `SyncStatusBar` 在同步状态正常时显示绿色「已同步」，自动化失败单独显示琥珀色「自动化失败 N」；tooltip 说明不影响线上同步、可在「自动化限速」中重试或丢弃。
- tooltip 改为「全量拉取 F 次 · 轻量探测 P 次」，兼容旧后端字段缺失时回退旧文案。
- 页面隐藏/最小化时心跳发送 `active:false`（回到前台立即 `active:true`），暂停只读在线镜像的快速探测；本地上传项目的后台下行仍按慢速间隔工作。
- 未自动删除或丢弃任何自动化失败项（用户数据），失败项在「自动化限速」面板中仍可重试或丢弃。

### 5. 自动化范围导出修复（0.4.5 修正版）

用户反馈：自动化流程多选执行时，框选/OCR/字体/翻译/涂白按所选范围执行，但**自动导出没有按选择范围导出**。

- 根因：`AutomationBar` 已按范围生成 `fileIDs`（本页 / 章节 / 已选，全部=null）并用于 run/font/whiten，但自动导出调用 `createLocalProjectOutput({projectID, format:'psd', exportOptions, languages})` 时**没有传 `fileIDs`**；后端 `/outputs` 只能按整本 `FULL` 或真实章节 `CHAPTER` 导出，所以始终导出整本。
- 修复：
  - 前端 `createLocalProjectOutput` 新增 `fileIDs` / `selectionName`，请求体发送 `file_ids` / `selection_name`。
  - `AutomationBar` 自动导出在非「全部」范围携带 `fileIDs` 与范围名称：本页→`当前页（N 页）`、章节→章节显示名、已选→`已选 N 页`；全部范围仍不传 `fileIDs`，保持整本导出。
  - 后端 `POST /local/v1/projects/{pid}/outputs` 支持 `file_ids`：仅当 `output_type=3`(PSD) 时允许，按项目页面顺序筛选所选页（不按选择顺序重排）；以独立选择键 `chapter_id=sel_<sha1(sorted ids)[:16]>` 存入现有 CHAPTER 范围，**不与整本 FULL 或真实章节导出互相覆盖**；同一组页面重导复用同一 oid（覆盖），不同选择各自一条；`selection_name` 用于输出文件名/历史显示（默认 `已选 N 页`）。
  - 选择范围导出返回 `scope=CHAPTER`、`chapter_name` 为范围名；最近导出列表以「范围：…」显示（不伪装成真实章节）。
  - 新增校验：空选择 → 422 `OUTPUT_FILE_IDS_EMPTY`；未知/不属于项目的 file id → 422 `OUTPUT_FILE_IDS_INVALID`；非 PSD 携带 file_ids → 422 `OUTPUT_SELECTION_UNSUPPORTED`；file_ids 与 scope=CHAPTER 同用 → 422 `OUTPUT_SELECTION_CONFLICT`。
- UI 说明文案同步更新（不再写“PSD 自动导出不裁剪已选页”）。

## 发布资产

GitHub Release 提供两份客户端资产（均在 `msr-artifacts` 同时生成 `.sha256`）；**历史 v0.4.2 / v0.4.3 / v0.4.4 Release 保留原资产，不覆盖。** 本次同步状态修正版沿用版本号 **0.4.5**，替换了同日 v0.4.5 Release 的四个资产与 tag 指向；下载时请以本节列出的新 SHA-256 为准。

### 1）无模型完整客户端

- 文件：`MoeFlow-R15-win-x64-nomodels.zip`
- 大小：**231,437,192 B**
- SHA-256：`5645fedd68756df2686716ffef329d20f90c0f144c824b81c211def7706cc53f`
- 解压后：**10,085 文件 / 641,878,301 B（612.1 MB）**
- 内容：完整便携 Python 3.11 runtime、site-packages、应用 **0.4.5**、最终 R35（修正版）前端（客户端 `/ui` 版 `index-BgO9jfsz.js`，index sha256 `4613446fe176713d75815071b86ac68612519efc0158e843e70d7c9173d4c345`）、psd-studio、`node.exe`、空 `data/`；无任何 `.onnx`/模型权重、无用户数据、无 `.map`。
- 使用：解压后双击 `启动 MoeFlow 测试版.cmd`；模型按 [`docs/models/README.md`](models/README.md) 另行放置或使用正式渠道含模型包。

### 2）v0.4.4 → v0.4.5 app 文件夹一键覆盖包

- 文件：`MoeFlow-R15-patch-r35-v0.4.5.zip`
- 大小：**1,442,742 B**
- SHA-256：`57d0c3581450fc0ec74c074f9791235d3ec2cbc2e93c5beacd3677291f062bb0`
- 适用：**v0.4.4 完整客户端**（去模型包已验证；含模型如为官方 v0.4.4 包同样为覆盖文件）。**不适用于 v0.4.3 及更早版本**，请使用完整包或先升到 v0.4.4。
- 内容：**20 个覆盖文件**（修改后的 `app/moeflow_client` 源码/相关 `.pyc`、最终前端静态资源、`BUILD-INFO.json`、`使用说明.txt`）+ `升级说明-R35-v0.4.5.txt` + `overlay-r35-v0.4.5-manifest.json`；**不含** `runtime/`、`models/`、`data/`、模型权重、`.map`。
- 使用：关闭客户端 → 解压到客户端根目录（与 `runtime/`、`app/`、`data/` 同级）并覆盖 → 重启；`/local/v1/health` 版本应为 `0.4.5`。原有 `data/` 保留；只新增 add-only 表 `online_manual_write`（首次手工直写自动创建）。
- 说明：旧前端资源（`index-RbfCCJv6.js`、`onlineApi-B3MljCzU.js`、`webExport-svkVzdEI.js`、`zip-fs-wasm-BJJ4_CwV.js`）留在原处无害，新 index 不再引用；overlay 清单的 `removed_files` 记录这些旧资源。

## 验证

- **前端**：全量 Jest **197 suites / 3276 tests passed**；`tsc --noEmit` 为与上一版相同的 129 个既有错误，改动文件 0 新增；新增 `onlineList.test.ts` 与扩展 `onlineApi.test.ts`、`SyncStatusBar.test.ts`、自动化导出相关测试。
- **客户端后端**：sync/proxy 相关集合 **162 passed**；`test_psd_export.py` + `test_exports.py` **108 passed**（含新增的已选范围导出 2 个用例）；`test_automation_whiten.py` **17 passed**；其中 `test_online_self_write.py` / `test_online_mirror_singleflight.py` 共 **20 passed**。
- **完整包**：逐文件 SHA-256 对照 manifest 通过（`FULL_ZIP_MANIFEST_OK`；10,085 文件、总字节 641,878,301、无 `.onnx`、`data/` 为空、无凭据/配置/演示数据）；便携包启动 `/local/v1/health` 返回 `version=0.4.5`，`/ui/` 引用 `index-BgO9jfsz.js`，index sha256 `4613446f…c345`。
- **覆盖包**：应用到干净 v0.4.4 完整包后 20 个 payload 文件逐一校验通过（`OVERLAY_TEST_OK`）；应用后的包可启动，`/local/v1/health` = `0.4.5`。
- **隔离客户端实测**（复制自用户数据，不触碰 `.demo` 原数据，无后台 worker）：
  - 真实数据：进行中 1 项 / 已完结 3 项切换正确；项目搜索命中 1 项；进入测试项目后返回，团队/项目集/搜索词/状态标签恢复；无控制台/网络错误。
  - 进入已有本地镜像的项目：工作区壳约 125ms 可见，项目详情仅 1 次 GET，**0 次 `/local/v1/online/projects/<pid>/local-mirror/prepare`**；此前每次进入都会触发全量 prepare。
  - 模拟大数据（25 团队 / 25 项目集 / 30 项目，CDP 拦截列表接口）：团队 20+5、项目集 20+5、项目 12+12+6 翻页；真实总数 25/25/30；搜索「模拟项目 30」回到第 1 页并命中 1 项；已完结 5 项；请求参数带 `page/limit/word/project_set/status`，无控制台错误。
  - 真实截图：`online-list` 列表页、返回列表页；模拟分页截图见交付报告。
- **同步状态修复实测**（用 `C:\MSRMF` 账号/数据副本 + 注入 5 条自动化失败项复现截图状态）：
  - 修复前：`/sync/status` 顶层 `state=error`（down 为 `synced`，version 15，`full_pull_count=15`，`probe_count=1912`，outbox failed 5 / done 100）；UI 显示「同步异常」。
  - 修复后：顶层 `state=synced`；UI 显示绿色「已同步」+ 琥珀色「自动化失败 5」，tooltip 为「全量拉取 15 次 · 轻量探测 1912 次」，不再出现「同步异常」；准备/等待待推状态仍为 `syncing`。
  - 用 `C:\MSRMF` 实际客户端目录更新到 v0.4.5（保留 data/models）并以已有账号启动：登录成功，进入「测试项目1」后状态 `synced`；首次 pull 将 version 从 2 升到 3、`full_pull_count` 25→26；无控制台/网络错误；测试日志位于 `C:\MSRMF\MoeFlow\data\logs\`。
- **自动化已选导出实测**（`C:\MSRMF` 账号/数据副本，真实 psd-studio）：
  - 对本地镜像项目选取第 1、3 页（3 页项目）请求 `POST /local/v1/projects/<pid>/outputs`：`type=3, file_ids=[f1,f3], selection_name="已选 2 页"`；
  - 返回 `scope=CHAPTER, chapter_id=sel_5c48b1f2b5bec9fd, file_name="测试项目1 - 已选 2 页 - PSD.zip"`；
  - 真实 PSD ZIP 仅含 `PSD/1c338342….psd` 与 `PSD/宣传图手机.psd`（共 2 页），`manifest.json` 的 pages 只包含所选两张原图，`chapter.name="已选 2 页"`；
  - 同组重导复用同一 oid，不同选择/整本导出互不覆盖（backend tests 覆盖）。
- **网页版**：本次未构建部署网页版、未改线上后端/`/www/wwwroot/moeflow-v2/frontend`；仅桌面客户端静态前端与成品包更新。

## 已知限制与后续

- 本次范围仅客户端在线项目；网页版前端、线上后端、线上数据未改。
- 团队深链 `?team=<id>` 指向不在恢复/第一页（每页 20）的团队时会回落到当前页第一个团队。
- 离开工作区会取消前端等待与状态更新；客户端本地服务中已开始的 prepare 可能仍在后台收尾一次。prepare 仍持有镜像写锁完成整次刷新；本版通过「已有镜像不再自动 prepare + 前后端单飞 + 离开取消等待」降低影响。
- 持续编辑期间，每次 `/api` 写入都会刷新 8 秒 grace，下行全量会延后到停止编辑并静默后执行；这避免编辑时被全量打断，但其他端的修改在持续编辑期间也会延后。
- 自动化产物队列的失败项仍会保留并显示「自动化失败 N」；本版不自动删除/丢弃这些条目，需要用户在「自动化限速」中重试或丢弃。
- 未包含（后续）：无独显机器自动/GPU 模式的硬件回退、自动化生成式 LLM 判断、在线后端增量同步协议、把 prepare 的网络阶段完全移出镜像写锁。

## 主要文件

- 前端（私有 monorepo `frontend-v2`，仅客户端在线项目相关）：
  - `src/components/client-online/ClientOnlinePage.tsx`
  - `src/components/client-online/onlineList.ts`（新增）
  - `src/components/client-online/onlineApi.ts`
  - `src/components/client-online/ClientOnlineWorkspace.tsx`
  - `src/components/client-server/SyncStatusBar.tsx`
  - `src/pages/ProjectFiles.tsx`、`src/components/project/FileList.tsx`、`src/pages/ImageTranslator.tsx`、`src/components/project/AutomationBar.tsx`（可选属性门控，仅客户端在线模式启用）
  - 测试：`onlineApi.test.ts`、`onlineList.test.ts`、`SyncStatusBar.test.ts`、`SyncBarGate.test.ts`
- 客户端后端：
  - `src/moeflow_client/upload/online_workspace.py`
  - `src/moeflow_client/api/proxy.py`
  - `src/moeflow_client/api/exports.py`
  - `src/moeflow_client/upload/pull_sync.py`
  - `src/moeflow_client/upload/online_bridge.py`
  - `tests/test_online_self_write.py`、`tests/test_online_mirror_singleflight.py`、`tests/test_pull_sync.py`、`tests/test_psd_export.py`
- 客户端静态前端：`src/moeflow_client/static/web/`（30 个构建文件 + `moeflow-build.json`，无 `.map`）

> 更早版本：见 [0.4.4 发布说明](RELEASE-v0.4.4.md)、[0.4.3 发布说明](RELEASE-v0.4.3.md)、[0.4.2 发布说明](RELEASE-v0.4.2.md)、[0.4.1 发布说明](RELEASE-v0.4.1.md)。
