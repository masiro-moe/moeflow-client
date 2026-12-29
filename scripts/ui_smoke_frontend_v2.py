"""frontend-v2 真 WebView2 冒烟：验证 `/ui/` 能加载、`/local` 与 `/api` 两条通道都能调通。

它回答三个问题（不是"假装加载成功"）：

1. WebView2 真窗口里 `frontend-v2` 的 React 是否挂载（`#root` 有子节点、title=MoeFlow）；
2. **编译产物真的从本地 FastAPI 取到了**（`performance` 里有 `/ui/assets/*.js`）；
3. 同源双通道都能用：
   * `GET  /local/v1/health` → 本地工作区（这个进程）；
   * `POST /api/v1/captchas`  → 经本地反代打到线上服务器（拿回真 captcha 图片）。

   未配置服务器时 `/api` 必须是 501 `PROXY_OFFLINE` —— 这也是合规结果（如实报告）。

用法：
    # 先确认 backend-v1 在 http://127.0.0.1:5000（可选；不配也能跑，只是 /api = 501）
    .venv\\Scripts\\python.exe scripts\\ui_smoke_frontend_v2.py --server-url http://127.0.0.1:5000

退出码 0 = 通过；1 = 失败（打印真实原因）。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from moeflow_client.app import WEB_INDEX, create_app  # noqa: E402
from moeflow_client.__main__ import _wait_started, find_free_port  # noqa: E402

HOST = "127.0.0.1"

PROBE_JS = r"""
(() => {
  const probe = window.__mfProbe = window.__mfProbe || {started: true};
  if (probe.local || probe.startedRequest) return 'already';
  probe.startedRequest = true;
  const done = (key, value) => { probe[key] = value; };

  // ① 本地通道
  fetch('/local/v1/health').then(r => r.json().then(j => done('local', {status: r.status, body: j})))
    .catch(e => done('local', {error: String(e)}));

  // ② 线上通道（经本地反代）
  fetch('/api/v1/captchas', {method: 'POST'}).then(async r => {
    const text = await r.text();
    let body = null; try { body = JSON.parse(text); } catch (e) { body = {raw: text.slice(0, 120)}; }
    done('api', {
      status: r.status,
      contentType: r.headers.get('content-type'),
      ok: !!body && (body.image ? String(body.image).startsWith('data:image') : true),
      code: body && body.code,
    });
  }).catch(e => done('api', {error: String(e)}));

  // ③ build 产物是否真的从本地取到
  fetch('/ui/static/manifest.json').then(r => done('manifest', {status: r.status}))
    .catch(e => done('manifest', {error: String(e)}));
  return 'started';
})()
"""

READY_JS = r"""
JSON.stringify((() => {
  const entries = performance.getEntriesByType('resource')
    .map(e => e.name)
    .filter(n => n.indexOf('/ui/') >= 0);
  const root = document.getElementById('root');
  return {
    readyState: document.readyState,
    title: document.title,
    rootChildren: root ? root.children.length : -1,
    inputs: document.querySelectorAll('input').length,
    uiResources: entries.length,
    jsLoaded: entries.filter(n => n.indexOf('/ui/assets/') >= 0 && n.endsWith('.js')).length,
    probeStarted: !!(window.__mfProbe && window.__mfProbe.startedRequest),
  };
})())
"""

READ_PROBE_JS = "JSON.stringify(window.__mfProbe || {})"


def run(data_dir: Path, server_url: str | None) -> int:
    import uvicorn
    import webview

    if not WEB_INDEX.is_file():
        print("[FAIL] frontend-v2 未安装：先跑 scripts/install_frontend_v2.py")
        return 1

    app = create_app(data_dir=data_dir, server_url=server_url)
    port = find_free_port(HOST)
    url = f"http://{HOST}:{port}/ui/"
    server = uvicorn.Server(
        uvicorn.Config(app, host=HOST, port=port, log_level="warning", access_log=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    if not _wait_started(server):
        print("[FAIL] 本地 HTTP 服务没起来")
        return 1

    result: dict[str, object] = {"ok": False, "reason": "未执行"}
    window = webview.create_window("MoeFlow frontend-v2 Smoke", url, width=1280, height=860)

    def evaluate(script: str):
        try:
            return json.loads(window.evaluate_js(script) or "null")
        except Exception as exc:  # pragma: no cover - 环境问题
            return {"error": f"{type(exc).__name__}: {exc}"}

    def drive():
        nonlocal result
        try:
            ready: dict = {}
            for _ in range(150):  # 30s
                ready = evaluate(READY_JS) or {}
                if ready.get("readyState") == "complete" and ready.get("rootChildren", 0) > 0:
                    break
                time.sleep(0.2)
            result["ready"] = ready
            if not ready.get("rootChildren", 0):
                result["reason"] = f"React 没有挂载（#root 为空）: {ready}"
                return

            # 页面就绪后再起探测（这时相对路径 /local/v1、/api/v1 才有意义）
            window.evaluate_js(PROBE_JS)
            probe: dict = {}
            for _ in range(150):
                probe = evaluate(READ_PROBE_JS) or {}
                if probe.get("local") and probe.get("api"):
                    break
                time.sleep(0.2)
            result["probe"] = probe
            if not probe.get("local") or not probe.get("api"):
                result["reason"] = f"双通道探测未完成: {probe}"
                return
            result["ok"] = True
        except Exception as exc:  # pragma: no cover
            result["reason"] = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                window.destroy()
            except Exception:
                pass

    webview.start(drive)
    server.should_exit = True
    thread.join(timeout=5)
    app.state.db.close()

    ready = result.get("ready") or {}
    probe = result.get("probe") or {}
    local = probe.get("local") or {}
    api = probe.get("api") or {}
    manifest = probe.get("manifest") or {}

    local_body = local.get("body") or {}
    api_ok = api.get("status") == 200 and api.get("ok") is True
    api_offline = api.get("status") == 501 and api.get("code") == "PROXY_OFFLINE"

    print("=" * 76)
    print(" frontend-v2 WebView2 冒烟")
    print("=" * 76)
    print(f" 目标 URL     : {url}")
    print(f" 线上服务器   : {server_url or '（未配置 → /api 应为 501 PROXY_OFFLINE）'}")
    print(f" React 挂载   : title={ready.get('title')!r} #root.children={ready.get('rootChildren')}")
    print(f" build 资源   : /ui/* 资源 {ready.get('uiResources')} 个（其中 js {ready.get('jsLoaded')} 个）")
    print(f" manifest     : {manifest}")
    print(f" /local/v1/health : HTTP {local.get('status')} status={local_body.get('status')!r} "
          f"version={local_body.get('version')!r} frontend_v2={local_body.get('frontend')}")
    print(f" /api/v1/captchas : {api}")
    print("-" * 76)

    checks = {
        # 挂载后 title 会被 i18n 改写成「登录 · 萌翻」，所以只校验"有真实 UI 且非空"
        "React 挂载": ready.get("rootChildren", 0) > 0 and bool(str(ready.get("title") or "").strip()),
        "业务 UI 已渲染": ready.get("inputs", 0) >= 1,
        "build 资源从本地取到": ready.get("jsLoaded", 0) >= 1 and ready.get("uiResources", 0) >= 2,
        "/local 通道通": local.get("status") == 200 and local_body.get("status") == "ok",
        "/api 通道（反代）": api_ok or api_offline,
    }
    for name, value in checks.items():
        print(f" {name:<12}: {'PASS' if value else 'FAIL'}")
    if api_ok:
        print(" 说明         : /api 已真实打到线上服务器（captcha 图片回传成功）")
    elif api_offline:
        print(" 说明         : /api 未配置服务器 → 501 PROXY_OFFLINE（P0 语义，符合预期）")

    ok = bool(result.get("ok")) and all(checks.values())
    report = {
        "url": url,
        "server_url": server_url,
        "ready": ready,
        "probe": probe,
        "checks": checks,
        "passed": ok,
        "reason": result.get("reason"),
    }
    try:
        (data_dir / "smoke-result.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f" 结果明细     : {data_dir / 'smoke-result.json'}")
    except OSError:  # pragma: no cover
        pass
    if not ok:
        print(f" 失败原因     : {result.get('reason')}")
    print("=" * 76)
    print(" 结论: " + ("PASS — WebView2 加载 frontend-v2 并调通双通道" if ok else "FAIL"))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="frontend-v2 真 WebView2 冒烟（/ui + /local + /api）")
    parser.add_argument("--data-dir", default=str(Path.cwd() / ".ui-smoke-v2"))
    parser.add_argument("--server-url", default=None, help="线上服务器 origin，如 http://127.0.0.1:5000")
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    print(f"[准备] 工作区 {data_dir}")
    return run(data_dir, args.server_url)


if __name__ == "__main__":
    sys.exit(main())