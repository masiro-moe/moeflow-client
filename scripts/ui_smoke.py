"""UI 冒烟：真开 WebView2 窗口 → 脚本模拟鼠标拖框 → 点"保存框" → 查 SQLite 校验。

这条脚本回答的是"**画框在真窗口里跑得通吗**"，而不是"接口能不能用"：
它不需要人手动拖鼠标，也不碰网络（只连本机回环的 FastAPI）。

用法：
    .venv\\Scripts\\python.exe scripts\\ui_smoke.py --data-dir .\\.ui-smoke --keep

退出码 0 = 通过；1 = 失败（会打印原因，绝不假装成功）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx  # noqa: E402
from PIL import Image  # noqa: E402

from moeflow_client.app import create_app  # noqa: E402
from moeflow_client.__main__ import _wait_started, find_free_port  # noqa: E402

API = "/local/v1"
HOST = "127.0.0.1"

# 在页面里模拟一次真实拖框：down(0.20,0.20) → move(0.70,0.45) → up → 点保存
DRAG_JS = r"""
(() => {
  const img = document.getElementById('pageImg');
  const ov = document.getElementById('overlay');
  const out = {ok:false, error:null, before:0, after:0, status:''};
  try {
    if (!img || !ov || !img.getAttribute('src')) { out.error = 'page/image not loaded'; return JSON.stringify(out); }
    const r = img.getBoundingClientRect();
    if (!r.width || !r.height) { out.error = 'image has zero size'; return JSON.stringify(out); }
    const mk = (type, x, y) => new PointerEvent(type, {
      bubbles:true, cancelable:true, button:0, buttons:1, pointerId:1, pointerType:'mouse',
      clientX: r.left + x * r.width, clientY: r.top + y * r.height
    });
    out.before = document.querySelectorAll('#overlay .box').length;
    ov.dispatchEvent(mk('pointerdown', 0.20, 0.20));
    ov.dispatchEvent(mk('pointermove', 0.70, 0.45));
    ov.dispatchEvent(mk('pointerup',   0.70, 0.45));
    out.after = document.querySelectorAll('#overlay .box').length;
    const save = document.getElementById('saveBtn');
    out.saveDisabled = save.disabled;
    save.click();
    out.ok = (out.after === out.before + 1) && !out.saveDisabled;
    return JSON.stringify(out);
  } catch (e) { out.error = String(e); return JSON.stringify(out); }
})()
"""

READ_JS = r"""
(() => {
  const out = {status:'', boxes:0, fid:null};
  try {
    out.status = document.getElementById('statusMsg').textContent || '';
    out.boxes = document.querySelectorAll('#overlay .box').length;
    out.fid = (typeof state === 'object' && state.fid) ? state.fid : null;
  } catch (e) { out.status = 'ERR ' + e; }
  return JSON.stringify(out);
})()
"""


def seed(data_dir: Path) -> tuple[str, str]:
    """建项目 + 导 1 页 + 预置 1 个框，返回 (pid, fid)。"""
    buf = open_image_page()
    app = create_app(data_dir=data_dir)

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            project = (await client.post(f"{API}/workspace/projects", json={"name": "UI 冒烟", "source_language": "ja"})).json()
            added = (await client.post(
                f"{API}/workspace/projects/{project['pid']}/files",
                files=[("files", ("smoke.png", buf, "image/png"))],
            )).json()["added"]
            fid = added[0]["fid"]
            await client.put(
                f"{API}/workspace/files/{fid}/boxes",
                json={"boxes": [{"vertices": [0.05, 0.05, 0.5, 0.05, 0.5, 0.15, 0.05, 0.15], "content": "seed"}]},
            )
            return project["pid"], fid

    pid, fid = asyncio.run(go())
    app.state.db.close()
    return pid, fid


def open_image_page() -> bytes:
    import io

    img = Image.new("RGB", (800, 1100), (240, 238, 232))
    from PIL import ImageDraw

    draw = ImageDraw.Draw(img)
    for i, box in enumerate(((30, 30, 770, 330), (30, 360, 380, 700), (410, 360, 770, 700), (30, 730, 770, 1060))):
        draw.rectangle(box, fill=(225 - i * 6, 222 - i * 6, 214 - i * 6), outline=(40, 40, 40), width=3)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


READY_JS = r"""
JSON.stringify((() => {
  const img = document.getElementById('pageImg');
  const r = img ? img.getBoundingClientRect() : null;
  return {
    rs: document.readyState,
    boxes: document.querySelectorAll('#overlay .box').length,
    w: r ? Math.round(r.width) : 0,
    src: !!(img && img.getAttribute('src'))
  };
})())
"""


def run(data_dir: Path) -> int:
    import uvicorn
    import webview

    app = create_app(data_dir=data_dir)
    port = find_free_port(HOST)
    url = f"http://{HOST}:{port}/"
    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=port, log_level="warning", access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    if not _wait_started(server):
        print("[FAIL] 本地 HTTP 服务没起来")
        return 1

    box_before = app.state.db.count("source")
    result: dict[str, object] = {"ok": False, "reason": "未执行"}
    window = webview.create_window("MoeFlow UI Smoke", url, width=1100, height=860)

    def read_ready() -> dict:
        try:
            raw = window.evaluate_js(READY_JS)
            return json.loads(raw) if raw else {}
        except Exception:
            return {}

    def drive():
        nonlocal result
        try:
            ready: dict = {}
            for _ in range(120):  # 最多等 24s：页面 JS → 项目 → 页 → 图 → 框 全就绪
                ready = read_ready()
                if ready.get("rs") == "complete" and ready.get("src") and ready.get("w") and ready.get("boxes", 0) >= 1:
                    break
                time.sleep(0.2)
            result["ready"] = ready
            if not (ready.get("w") and ready.get("boxes", 0) >= 1):
                result["reason"] = f"页面/图片/框未就绪: {ready}"
                return
            drag = json.loads(window.evaluate_js(DRAG_JS) or "{}")
            result["drag"] = drag
            if not drag.get("ok"):
                result["reason"] = f"拖框失败: {drag}"
                return
            time.sleep(1.2)  # 等 PUT 完成
            state = json.loads(window.evaluate_js(READ_JS) or "{}")
            result["state"] = state
            result["ok"] = True
        except Exception as exc:  # pragma: no cover - 环境问题
            result["reason"] = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                window.destroy()
            except Exception:
                pass

    webview.start(drive)
    # 注意：uvicorn 停机会触发 lifespan → 关库，所以要在停服前读结果
    box_after = app.state.db.count("source")
    server.should_exit = True
    thread.join(timeout=5)

    drag = result.get("drag") or {}
    state = result.get("state") or {}
    print("=" * 72)
    print(" UI 冒烟结果：webview 窗口已打开 → 模拟拖框 → 点保存 → 查库")
    print("=" * 72)
    print(f" 页面就绪     : {result.get('ready')}")
    print(f" 拖框 JS 结果 : {drag}")
    print(f" 页面状态     : {state}")
    print(f" SQLite 框数  : {box_before} → {box_after}（应 +1）")
    print(f" 保存在状态栏 : {state.get('status', '')!r}")
    ok = bool(result.get("ok")) and box_after == box_before + 1
    app.state.db.close()
    print("-" * 72)
    print(" 结论: " + ("PASS ✅ 真窗口里拖框并落盘成功" if ok else f"FAIL ❌ {result.get('reason')}"))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="pywebview UI 冒烟：模拟拖框并校验落盘")
    parser.add_argument("--data-dir", default=str(Path.cwd() / ".ui-smoke"))
    parser.add_argument("--keep", action="store_true", help="保留工作区目录（默认保留，方便复查）")
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    pid, fid = seed(data_dir)
    print(f"[准备] 工作区 {data_dir}\n[准备] 项目 {pid} / 页 {fid}（预置 1 个框）")
    return run(data_dir)


if __name__ == "__main__":
    raise SystemExit(main())