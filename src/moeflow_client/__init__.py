"""萌翻 MoeFlow 桌面客户端 —— P0 离线工作区 + P1 双通道（反代 / 上传编排）+ P2 本地算力。

* 技术栈（决策 §L1，已锁定）：Python(FastAPI) + pywebview/WebView2 + 复用 React 前端
* 双通道（决策 §L1.4）：`/api` 反代线上、`/local` 本地算力 —— 前端只跟本地进程说话，
  因此**零 CORS**。
* P0：`/api` 未配置服务器时返回 501 `PROXY_OFFLINE`（纯离线可断言）。
* P1：配置了 `config.toml` / 环境变量后，`/api`、`/storage` 由本地进程带 JWT 反代；
  上传编排（断点续传 / 幂等 / 可回滚）见 `moeflow_client.upload`。
* P2：`llm/`（局域网 Ollama / OpenAI 兼容，配置只存本地、绝不上传服务器）与
  `detect/`（CPU 框选，异步任务 + 确认后写 `source.vertices`）。
"""

__version__ = "0.4.2"
APP_NAME = "MoeFlow Client"

__all__ = ["__version__", "APP_NAME"]
