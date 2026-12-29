"""诊断：在真 WebView2 里打开 `/ui/`，把 SPA 实际请求的资源**逐个打出来**。

用途：frontend-v2 白屏时回答"到底哪个资源没取到 / 哪个请求 404"，
而不是盯着空窗口猜。退出码 0 = 所有前端资源（/ui/*、/assets/*、/static/*）都是 200。

用法：
    .venv\\Scripts\\python.exe scripts\\diagnose_frontend_v2.py --server-url http://127.0.0.1:5000
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from moeflow_client.app import WEB_INDEX, create_app  # noqa: E402
from moeflow_client.__main__ import _wait_started, find_free_port  # noqa: E402

HOST = "127.0.0.1"
CSS_OR_JS = (".js", ".css", ".json", ".png", ".jpg", ".ico", ".html", ".svg", ".woff", ".woff2")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="frontend-v2 真 WebView2 诊断")
    parser.add_argument("--data-dir", default=str(Path.cwd() / ".ui-diagnose"))
    parser.add_argument("--server-url", default=None)
    parser.add_argument("--seconds", type=float, default=10.0, help="打开窗口观察多久")
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    if not WEB_INDEX.is_file():
        print("[FAIL] frontend-v2 未安装")
        return 1

    import uvicorn
    import webview

    records: list[tuple[str, int, str]] = []

    app = create_app(data_dir=data_dir, server_url=args.server_url)

    @app.middleware("http")
    async def _record(request, call_next):
        response = await call_next(request)
        records.append((request.method, response.status_code, request.url.path))
        return response

    port = find_free_port(HOST)
    url = f"http://{HOST}:{port}/ui/"
    server = uvicorn.Server(
        uvicorn.Config(app, host=HOST, port=port, log_level="warning", access_log=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    if not _wait_started(server):
        print("[FAIL] 服务没起来")
        return 1

    window = webview.create_window("MoeFlow diagnose", url, width=1280, height=860)

    def close_later():
        time.sleep(float(args.seconds))
        try:
            dom = window.evaluate_js(
                "JSON.stringify({root: (document.getElementById('root')||{}).children ? "
                "document.getElementById('root').children.length : -1, title: document.title})"
            )
            print(f"[页面] {dom}")
        except Exception as exc:  # pragma: no cover
            print(f"[页面] 无法读取 DOM: {exc}")
        try:
            window.destroy()
        except Exception:
            pass

    timer = threading.Thread(target=close_later, daemon=True)
    timer.start()
    webview.start()
    server.should_exit = True
    thread.join(timeout=5)
    app.state.db.close()

    print("=" * 76)
    print(f" SPA 请求清单（{url}）")
    print("=" * 76)
    failures = []
    for method, status, path in records:
        if path.startswith(("/ui/", "/assets/", "/static/")) or path.endswith(CSS_OR_JS):
            flag = "OK " if status < 400 else "BAD"
            print(f" {flag} {status}  {method} {path}")
            if status >= 400:
                failures.append((status, path))
        else:
            print(f" --  {status}  {method} {path}")
    print("-" * 76)
    if failures:
        print(f" 结论: FAIL — {len(failures)} 个资源请求失败: {failures[:10]}")
        return 1
    print(" 结论: 所有前端资源都取到了（若仍白屏，是 JS 运行时错误，需要 devtools 看 console）")
    return 0


if __name__ == "__main__":
    sys.exit(main())