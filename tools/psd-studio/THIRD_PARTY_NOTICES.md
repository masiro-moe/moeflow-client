# psd-studio 第三方组件声明

`tools/psd-studio` 是 MoeFlow 的 PSD 生成工具链（CLI + 核心库）。psd-studio 自身以 **ISC** 许可发布（见本目录 `LICENSE` 与 `package.json` 的 `"license": "ISC"`）。它使用下列 npm 依赖；这些依赖不随本仓库分发，请在首次使用时执行 `npm ci` 安装（`node_modules` 已被 `.gitignore` 忽略）。

## 直接依赖

| 包 | 版本（package-lock 解析） | 许可 | 用途 |
| --- | --- | --- | --- |
| `@napi-rs/canvas` | 1.2.1 | MIT | 文字光栅化 / Canvas 渲染（带各平台可选二进制包） |
| `adm-zip` | 0.6.1 | MIT | 读写 ZIP |
| `ag-psd` | 34.2.8 | MIT | 写入/回读 PSD |
| `jpeg-js` | 0.4.4 | BSD-3-Clause | JPEG 解码 |
| `pngjs` | 7.0.0 | MIT | PNG 编解码 |

## 传递依赖（package-lock）

| 包 | 版本 | 许可 |
| --- | --- | --- |
| `base64-js` | 1.5.1 | MIT |
| `pako` | 2.1.0 | MIT AND Zlib |
| `@napi-rs/canvas-*`（各平台预编译二进制） | 1.2.1 | MIT |

安装后，每个包的完整许可文本位于 `node_modules/<包名>/LICENSE*` 或随包的 `package.json` 中。若分发包含 `node_modules` 的便携包，请一并保留这些许可文件与 Node.js 自身的 LICENSE。

## 格式兼容与商标

- LabelPlus 文本格式与 PS-Script 的选项行为参考 [LabelPlus/PS-Script](https://github.com/LabelPlus/PS-Script)（v1.8.1）；本工具是独立的兼容实现，与 LabelPlus、Adobe 无隶属关系。
- Photoshop 是 Adobe 的商标。本工具不包含 Photoshop，也不要求安装 Photoshop 才能生成 PSD。
- 使用本工具处理第三方图片、字体与文本时，请自行确认相应素材的权利与许可。
