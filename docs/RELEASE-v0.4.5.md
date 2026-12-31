# MoeFlow Client v0.4.5（R35：客户端在线项目列表、进出与编辑体验优化）

- **发布日期**：2026-12-31
- **仓库**：<https://github.com/masiro-moe/moeflow-client>
- **Tag**：`v0.4.5`
- **版本**：`moeflow_client.__version__ = "0.4.5"`，`pyproject.toml` = `0.4.5`；前端构建 `index-5MEfQd2I.js`（客户端 `/ui` 版 index sha256 `f22f6aaa8fa0fe6dd9b1b007fe51bd1f095a2942f4bf16263c440999ca00ab26`）
- **性质**：**仅客户端在线项目**的体验优化版；包含此前 0.4.4 / 0.4.3 / 0.4.2 全部累积修复
- **范围**：**网页版前端、线上后端、线上数据均未修改或部署**。共享前端组件的新增能力均以客户端在线模式属性/回调门控，网页版行为不变。
- **许可**：客户端代码 MIT；psd-studio ISC；第三方依赖、前端构建产物、字体与模型适用各自许可（见 [`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md)）

## 概要

0.4.5（R35）针对客户端在线项目的三个痛点：

1. **看不到完整清单**：在线列表改为服务端分页 + 搜索 + 真实总数 + 进行中/已完结标签，团队 / 项目集 / 项目三层均可翻页查看全部条目；
2. **进出项目慢**：已有本地只读镜像时直接复用、不再每次进入全量 prepare；移除重复项目详情请求；准备请求单飞且可取消等待；
3. **编辑卡手**：远端变化不再整块重挂载工作区、不再触发全量 prepare；`/api` 直写纳入 self-write grace，避免自己编辑触发全量拉取的反馈环。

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

## 发布资产

GitHub Release 提供两份客户端资产（均在 `msr-artifacts` 同时生成 `.sha256`）；**历史 v0.4.2 / v0.4.3 / v0.4.4 Release 保留原资产，不覆盖。**

### 1）无模型完整客户端

- 文件：`MoeFlow-R15-win-x64-nomodels.zip`
- 大小：**231,433,903 B**
- SHA-256：`92379e75ff29052003861d230d4d33cdbdb84b3e741261073553d5991382bcd8`
- 解压后：**10,085 文件 / 641,869,226 B（612.1 MB）**
- 内容：完整便携 Python 3.11 runtime、site-packages、应用 **0.4.5**、最终 R35 前端（客户端 `/ui` 版 `index-5MEfQd2I.js`，index sha256 `f22f6aaa8fa0fe6dd9b1b007fe51bd1f095a2942f4bf16263c440999ca00ab26`）、psd-studio、`node.exe`、空 `data/`；无任何 `.onnx`/模型权重、无用户数据、无 `.map`。
- 使用：解压后双击 `启动 MoeFlow 测试版.cmd`；模型按 [`docs/models/README.md`](models/README.md) 另行放置或使用正式渠道含模型包。

### 2）v0.4.4 → v0.4.5 app 文件夹一键覆盖包

- 文件：`MoeFlow-R15-patch-r35-v0.4.5.zip`
- 大小：**1,407,497 B**
- SHA-256：`4c550e069fa3cb74f72aed7a731c1f9407f7ed7c61d8176079276bddc09421bd`
- 适用：**v0.4.4 完整客户端**（去模型包已验证；含模型如为官方 v0.4.4 包同样为覆盖文件）。**不适用于 v0.4.3 及更早版本**，请使用完整包或先升到 v0.4.4。
- 内容：**18 个覆盖文件**（修改后的 `app/moeflow_client` 源码/相关 `.pyc`、最终前端静态资源、`BUILD-INFO.json`、`使用说明.txt`）+ `升级说明-R35-v0.4.5.txt` + `overlay-r35-v0.4.5-manifest.json`；**不含** `runtime/`、`models/`、`data/`、模型权重、`.map`。
- 使用：关闭客户端 → 解压到客户端根目录（与 `runtime/`、`app/`、`data/` 同级）并覆盖 → 重启；`/local/v1/health` 版本应为 `0.4.5`。原有 `data/` 保留；只新增 add-only 表 `online_manual_write`（首次手工直写自动创建）。
- 说明：旧前端资源（`index-RbfCCJv6.js`、`onlineApi-B3MljCzU.js`、`webExport-svkVzdEI.js`、`zip-fs-wasm-BJJ4_CwV.js`）留在原处无害，新 index 不再引用；overlay 清单的 `removed_files` 记录这些旧资源。

## 验证

- **前端**：全量 Jest **197 suites / 3272 tests passed**；`tsc --noEmit` 为与上一版相同的 129 个既有错误，改动文件 0 新增；新增 `onlineList.test.ts` 与扩展 `onlineApi.test.ts`。
- **客户端后端**：`pytest` 相关集合 **143 passed**，其中新增 `test_online_self_write.py` / `test_online_mirror_singleflight.py` 共 **20 passed**，`test_pull_sync_probe.py` **18 passed**；覆盖路径解析、缺失表安全、proxy 成功/失败/GET、grace/min-interval、并发单飞/异常传播/清理/重入。
- **完整包**：逐文件 SHA-256 对照 manifest 通过（`FULL_ZIP_MANIFEST_OK`；10,085 文件、总字节 641,869,226、无 `.onnx`、`data/` 为空、无凭据/配置/演示数据）；便携包启动 `/local/v1/health` 返回 `version=0.4.5`，`/ui/` 引用 `index-5MEfQd2I.js`，index sha256 `f22f6aaa…ab26`。
- **覆盖包**：应用到干净 v0.4.4 完整包后 18 个 payload 文件逐一校验通过（`OVERLAY_TEST_OK`）；应用后的包可启动，`/local/v1/health` = `0.4.5`。
- **隔离客户端实测**（复制自用户数据，不触碰 `.demo` 原数据，无后台 worker）：
  - 真实数据：进行中 1 项 / 已完结 3 项切换正确；项目搜索命中 1 项；进入测试项目后返回，团队/项目集/搜索词/状态标签恢复；无控制台/网络错误。
  - 进入已有本地镜像的项目：工作区壳约 125ms 可见，项目详情仅 1 次 GET，**0 次 `/local/v1/online/projects/<pid>/local-mirror/prepare`**；此前每次进入都会触发全量 prepare。
  - 模拟大数据（25 团队 / 25 项目集 / 30 项目，CDP 拦截列表接口）：团队 20+5、项目集 20+5、项目 12+12+6 翻页；真实总数 25/25/30；搜索「模拟项目 30」回到第 1 页并命中 1 项；已完结 5 项；请求参数带 `page/limit/word/project_set/status`，无控制台错误。
  - 真实截图：`online-list` 列表页、返回列表页；模拟分页截图见交付报告。
- **网页版**：本次未构建部署网页版、未改线上后端/`/www/wwwroot/moeflow-v2/frontend`；仅桌面客户端静态前端与成品包更新。

## 已知限制与后续

- 本次范围仅客户端在线项目；网页版前端、线上后端、线上数据未改。
- 团队深链 `?team=<id>` 指向不在恢复/第一页（每页 20）的团队时会回落到当前页第一个团队。
- 离开工作区会取消前端等待与状态更新；客户端本地服务中已开始的 prepare 可能仍在后台收尾一次。prepare 仍持有镜像写锁完成整次刷新；本版通过「已有镜像不再自动 prepare + 前后端单飞 + 离开取消等待」降低影响。
- 持续编辑期间，每次 `/api` 写入都会刷新 8 秒 grace，下行全量会延后到停止编辑并静默后执行；这避免编辑时被全量打断，但其他端的修改在持续编辑期间也会延后。
- 未包含（后续）：无独显机器自动/GPU 模式的硬件回退、自动化生成式 LLM 判断、已选页的 PSD 内容裁剪、在线后端增量同步协议、把 prepare 的网络阶段完全移出镜像写锁。

## 主要文件

- 前端（私有 monorepo `frontend-v2`，仅客户端在线项目相关）：
  - `src/components/client-online/ClientOnlinePage.tsx`
  - `src/components/client-online/onlineList.ts`（新增）
  - `src/components/client-online/onlineApi.ts`
  - `src/components/client-online/ClientOnlineWorkspace.tsx`
  - `src/pages/ProjectFiles.tsx`、`src/components/project/FileList.tsx`、`src/pages/ImageTranslator.tsx`、`src/components/project/AutomationBar.tsx`（可选属性门控，仅客户端在线模式启用）
  - 测试：`onlineApi.test.ts`、`onlineList.test.ts`、`SyncStatusBar.test.ts`、`SyncBarGate.test.ts`
- 客户端后端：
  - `src/moeflow_client/upload/online_workspace.py`
  - `src/moeflow_client/api/proxy.py`
  - `src/moeflow_client/upload/pull_sync.py`
  - `src/moeflow_client/upload/online_bridge.py`
  - `tests/test_online_self_write.py`、`tests/test_online_mirror_singleflight.py`
- 客户端静态前端：`src/moeflow_client/static/web/`（30 个构建文件 + `moeflow-build.json`，无 `.map`）

> 更早版本：见 [0.4.4 发布说明](RELEASE-v0.4.4.md)、[0.4.3 发布说明](RELEASE-v0.4.3.md)、[0.4.2 发布说明](RELEASE-v0.4.2.md)、[0.4.1 发布说明](RELEASE-v0.4.1.md)。
