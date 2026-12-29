"""真服务器端到端：本地项目 → 上传编排 → seal → 幂等重放 → 回滚（**真机实测**）。

跑在真 `backend-v1`（默认 http://127.0.0.1:5000）上，验证离线测试覆盖不到的
"真实契约细节"：真实响应形状、真实权限、真实 rollback 窗口与前缀。

    # 1) 先用 backend venv 拿 JWT（captcha + Mongo 读验证码，见 13-desktop 文档）
    # 2) 再跑本脚本
    .venv\\Scripts\\python.exe scripts\\e2e_upload_real.py --token <JWT>

验证顺序：
1. 建本地项目（2 页 / 3 个框 / 1 条译文）→ 上传 → succeeded；
2. **真实服务端**确认：项目存在、2 页、框带 8 浮点 vertices、章节锚首页、译文存在；
3. **幂等**：删本地上传日志 + 把本地当"没传过"→ 同 upid 重放 → 服务端 created=false、
   项目 id 不变、文件数不变（同名覆盖），sources 不叠加；
4. **回滚**：预演（plan_hash/confirm_token/blockers）→ 执行 → 项目 404 → 本地解绑；
5. 退出码 0 = 全过。
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx  # noqa: E402
from PIL import Image  # noqa: E402

from moeflow_client.app import create_app  # noqa: E402

LOCAL = "/local/v1"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(("  [PASS] " if ok else "  [FAIL] ") + name + ("  " + detail if detail else ""))


def make_png(seed: int, size: int = 32) -> bytes:
    buf = io.BytesIO()
    pixels = bytes(((seed * 53 + x * 13 + y * 7) % 256) for y in range(size) for x in range(size) for _ in range(3))
    Image.frombytes("RGB", (size, size), pixels).save(buf, format="PNG")
    return buf.getvalue()


class Local:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        async def _run():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://local", timeout=60) as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(_run())

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", path, **kwargs)


def wait_terminal(api: Local, upid: str, timeout_s: float = 240.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last: dict = {}
    while time.monotonic() < deadline:
        res = api.get(f"{LOCAL}/upload/sessions/{upid}")
        assert res.status_code == 200, res.text
        body = res.json()
        last = body["journal"]
        if last["state"] in {"succeeded", "failed", "rolled_back"} and not body["running"]:
            return last
        time.sleep(0.5)
    raise AssertionError(f"上传会话 {upid} 超时，最后状态: {last.get('state')} {last.get('last_error')}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="真服务器上传编排 E2E")
    parser.add_argument("--server-url", default="http://127.0.0.1:5000")
    parser.add_argument("--token", default=None, help="JWT（也可用环境变量 MOEFLOW_SERVER_TOKEN）")
    parser.add_argument("--data-dir", default=str(Path.cwd() / ".e2e-upload-real"))
    args = parser.parse_args(argv)

    token = args.token or __import__("os").environ.get("MOEFLOW_SERVER_TOKEN")
    if not token:
        print("[FAIL] 缺少 JWT：--token 或 MOEFLOW_SERVER_TOKEN")
        return 2
    data_dir = Path(args.data_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    app = create_app(data_dir=data_dir, server_url=args.server_url, server_token=token)
    api = Local(app)
    print("=" * 78)
    print(f" 真服务器上传 E2E  ·  {args.server_url}")
    print("=" * 78)

    try:
        # -- 1. 建本地项目 / 页 / 框 / 译文 ---------------------------------
        project = api.post(
            f"{LOCAL}/workspace/projects",
            json={"name": f"E2E 上传验证 {int(time.time())}", "source_language": "ja", "target_languages": ["zh-CN"]},
        )
        check("建本地项目", project.status_code == 201, project.text[:160])
        pid = project.json()["pid"]

        files = [("files", (f"page{n:03d}.png", make_png(n), "image/png")) for n in (1, 2)]
        imported = api.post(f"{LOCAL}/workspace/projects/{pid}/files", files=files)
        pages = imported.json()["added"]
        check("导 2 页", imported.status_code == 200 and len(pages) == 2, imported.text[:160])

        box_a = {"vertices": [0.10, 0.10, 0.50, 0.10, 0.50, 0.30, 0.10, 0.30], "content": "俺は奴らの…"}
        box_b = {"vertices": [0.20, 0.60, 0.80, 0.60, 0.80, 0.90, 0.20, 0.90], "content": "邪魔だ"}
        saved = api.put(
            f"{LOCAL}/workspace/files/{pages[0]['fid']}/boxes", json={"boxes": [box_a, box_b]}
        ).json()["boxes"]
        api.put(
            f"{LOCAL}/workspace/files/{pages[1]['fid']}/boxes",
            json={"boxes": [box_a]},
        )
        check("保存 3 个框（8 浮点）", len(saved) == 2, f"page1 boxes={len(saved)}")
        tr = api.put(
            f"{LOCAL}/workspace/sources/{saved[0]['slid']}/translations",
            json={"target_language": "zh-CN", "content": "我要把他们…"},
        )
        check("写 1 条本地译文", tr.status_code == 200, tr.text[:160])

        # 建会话（team / project_set 由编排器自动解析）
        created = api.post(f"{LOCAL}/upload/sessions", json={"project_id": pid, "dest": {}})
        check("建上传会话", created.status_code == 201, created.text[:200])
        journal = created.json()["journal"]
        upid = journal["upid"]
        print(f"    upid={upid}")

        started = api.post(f"{LOCAL}/upload/sessions/{upid}:start")
        check("开始上传", started.status_code == 200, started.text[:200])
        final = wait_terminal(api, upid)
        check(
            "上传到 succeeded",
            final["state"] == "succeeded",
            json.dumps(final.get("last_error"), ensure_ascii=False)[:300],
        )
        if final["state"] != "succeeded":
            return finish(app)
        server_pid = final["server"]["project_id"]
        session_id = final["server"]["session_id"]
        print(
            f"    server_project={server_pid} session={session_id} "
            f"files={final['progress']['files_total']} percent={final['progress']['percent']}"
        )

        # -- 2. 真实服务端核对（走反代，顺便验证 /api + 鉴权注入）----------
        detail = api.get(f"/api/v1/projects/{server_pid}")
        check("反代 GET /api/v1/projects/<pid> 200", detail.status_code == 200, f"HTTP {detail.status_code}")
        project_json = detail.json() if detail.status_code == 200 else {}
        check("服务端项目名正确", project_json.get("name") == journal["dest"]["name"], str(project_json.get("name")))

        targets = api.get(f"/api/v1/projects/{server_pid}/targets").json()
        check("服务端目标语言 zh-CN", isinstance(targets, list) and any(
            (t.get("language") or {}).get("code") == "zh-CN" for t in targets
        ), json.dumps(targets, ensure_ascii=False)[:160])
        target_id = next(t["id"] for t in targets if (t.get("language") or {}).get("code") == "zh-CN")

        server_files = api.get(f"/api/v1/projects/{server_pid}/files")
        files_payload = server_files.json()
        if isinstance(files_payload, dict):
            files_payload = files_payload.get("items") or files_payload.get("data") or []
        check("服务端 2 页", len(files_payload) == 2, f"HTTP {server_files.status_code} n={len(files_payload)}")
        first_file_id = files_payload[0]["id"]

        sources = api.get(f"/api/v1/files/{first_file_id}/sources", params={"target_id": target_id, "paging": "false"})
        sources_payload = sources.json()
        check("服务端首页原文可读", sources.status_code == 200 and isinstance(sources_payload, list),
              f"HTTP {sources.status_code}")
        vertices_ok = False
        if isinstance(sources_payload, list) and len(sources_payload) == 2:
            by_content = {s.get("content"): s for s in sources_payload}
            vertices_ok = (
                by_content.get(box_a["content"], {}).get("vertices") == box_a["vertices"]
                and by_content.get(box_b["content"], {}).get("vertices") == box_b["vertices"]
            )
        check("框 vertices 8 浮点原样落库", vertices_ok, json.dumps(sources_payload, ensure_ascii=False)[:240])

        chapters = api.get(f"/api/v1/projects/{server_pid}/chapters").json()
        chapter_list = chapters.get("data") if isinstance(chapters, dict) else chapters
        check("服务端有 1 个章节且锚首页", bool(chapter_list) and chapter_list[0]["start_file"]["id"] == first_file_id,
              json.dumps(chapter_list, ensure_ascii=False)[:200])

        session_detail = api.get(f"/api/v1/import/sessions/{session_id}").json()["session"]
        check("导入会话已 SEALED", session_detail.get("state") == "SEALED", str(session_detail.get("state")))

        local_row = app.state.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
        check("本地 mode=mirrored", local_row["mode"] == "mirrored" and local_row["sid"] == server_pid,
              f"{local_row['mode']}/{local_row['sid']}")

        # -- 3. 幂等：日志全丢 + 本地当没传过 → 同 upid 重放 -----------------
        journal_path = data_dir / "projects" / pid / "upload_journal.json"
        journal_path.unlink(missing_ok=True)
        with app.state.db.transaction() as conn:
            conn.execute("UPDATE project SET mode='local_only', sid=NULL WHERE pid=?", (pid,))
            conn.execute("UPDATE file SET sid=NULL WHERE pid=?", (pid,))
            conn.execute("UPDATE source SET sid=NULL WHERE fid IN (SELECT fid FROM file WHERE pid=?)", (pid,))
        again = api.post(f"{LOCAL}/upload/sessions", json={"project_id": pid, "dest": {}})
        check("重放会话复用同一 upid", again.status_code == 201 and again.json()["journal"]["upid"] == upid,
              again.text[:200])
        api.post(f"{LOCAL}/upload/sessions/{upid}:start")
        replay = wait_terminal(api, upid)
        check("重放到 succeeded", replay["state"] == "succeeded",
              json.dumps(replay.get("last_error"), ensure_ascii=False)[:240])
        check("重放 created=false（同会话）", replay["server"].get("created") is False,
              str(replay["server"].get("created")))
        check("重放项目 id 不变（不建第二个项目）", replay["server"]["project_id"] == server_pid)
        files_after = api.get(f"/api/v1/projects/{server_pid}/files").json()
        if isinstance(files_after, dict):
            files_after = files_after.get("items") or files_after.get("data") or []
        check("重放后仍 2 页（同名覆盖，不重复）", len(files_after) == 2, f"n={len(files_after)}")
        sources_after = api.get(
            f"/api/v1/files/{first_file_id}/sources", params={"target_id": target_id, "paging": "false"}
        ).json()
        check("重放后首页仍 2 条原文（不叠加）", isinstance(sources_after, list) and len(sources_after) == 2,
              f"n={len(sources_after) if isinstance(sources_after, list) else sources_after}")

        # -- 4. 回滚：预演 → 执行 → 项目 404 → 本地解绑 ---------------------
        plan_res = api.post(f"{LOCAL}/upload/sessions/{upid}:rollback", json={"dry_run": True})
        plan_body = plan_res.json() if plan_res.status_code == 200 else {}
        plan = plan_body.get("plan") or {}
        check("回滚预演 200 + plan_hash/confirm_token",
              plan_res.status_code == 200 and bool(plan.get("plan_hash")) and bool(plan.get("confirm_token")),
              json.dumps(plan_body, ensure_ascii=False)[:260])
        check("回滚预演无 blocker", plan.get("blockers") == [], str(plan.get("blockers")))
        still_there = api.get(f"/api/v1/projects/{server_pid}")
        check("预演不删数据", still_there.status_code == 200, f"HTTP {still_there.status_code}")

        done = api.post(f"{LOCAL}/upload/sessions/{upid}:rollback", json={"dry_run": False})
        check("执行回滚 200", done.status_code == 200, done.text[:260])
        gone = api.get(f"/api/v1/projects/{server_pid}")
        # 真后端删掉项目后 `GET /v1/projects/<id>` 是 400（`ProjectNotExistError`），
        # 不是 404 —— 关键判据是"不再 200"。（e2e_import.py 里同样接受 400/403/404）
        check("服务端项目已被删除（非 200）", gone.status_code in (400, 403, 404),
              f"HTTP {gone.status_code} {gone.text[:120]}")
        local_after = app.state.db.query_one("SELECT * FROM project WHERE pid = ?", (pid,))
        check("本地已解绑（local_only / sid=NULL）",
              local_after["mode"] == "local_only" and local_after["sid"] is None,
              f"{local_after['mode']}/{local_after['sid']}")
        repeat = api.post(f"{LOCAL}/upload/sessions/{upid}:rollback", json={"dry_run": True})
        check("重复回滚幂等（already）", repeat.status_code == 200 and repeat.json().get("already") is True,
              repeat.text[:160])
    finally:
        pass
    return finish(app)


def finish(app) -> int:
    asyncio.run(app.state.proxy_client.aclose())
    app.state.db.close()
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print("-" * 78)
    print(f" 汇总: {passed}/{len(RESULTS)} 通过")
    for name, ok, detail in RESULTS:
        if not ok:
            print(f"   失败: {name}  {detail}")
    print("=" * 78)
    return 0 if passed == len(RESULTS) and RESULTS else 1


if __name__ == "__main__":
    sys.exit(main())