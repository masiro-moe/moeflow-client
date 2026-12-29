# -*- coding: utf-8 -*-
"""task-302：线上项目转本地后「完结并删除线上」编排测试（mock 线上；绝不触真实线上）。

覆盖：
1. finish-export：自动创建全本导出（ONLY_TEXT）并轮询到 SUCCEEDED；已有成功导出直接复用不重复创建；
   429 限流时沿用进行中的同类型导出；限流无进行中导出 → 可重试中文错误；导出任务 ERROR → 502；超时 → 504；
   导出无目标语言（400）→ 清晰中文错误；全程不调用 /download（不下载导出文件）。
2. finish-challenge：拿到 challenge_id/expression/expires_in；未导出 423；已完结 409；权限 403；401。
3. finish：重新 finish-precheck 取 export_id → DELETE body {keep_files:false, export_id, challenge_id, answer}；
   成功后清理本地镜像（项目/映射/blob/pull_state/待推 outbox）、关闭来源转换项目 sync_enabled（含历史开启=1），
   不动其它线上项目、不动 local_only 转换副本本体；不采信客户端传入的旧 export_id。
4. 错误映射：答错 409/10103、未导出 423/10130、权限 403、401、5xx 502 —— 失败时线上未完结、本地不清、同步不关。
5. 幂等：线上已完结（precheck.status=1 或 DELETE 4002）→ 仍做本地收尾并返回 already_finished。
6. convert_to_local 默认 sync_enabled=0（显式写入，不自动同步）。
7. HTTP 端点（/local/v1/online/projects/{pid}/finish-export|finish-challenge|finish）接线。
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from moeflow_client.db import Database, now_ms
from moeflow_client.errors import ApiError
from moeflow_client.storage import StorageManager
from moeflow_client.upload import online_actions as oa
from moeflow_client.upload import online_bridge as ob
from moeflow_client.upload import online_finish as of
from moeflow_client.upload import online_workspace as ows
from moeflow_client.upload import pull_sync as ps
from moeflow_client.upload.online_workspace import OnlineProvider

PID = "onpid-final"
OTHER_PID = "onpid-other"


def _png_bytes() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


PNG = _png_bytes()
PNG_SHA = hashlib.sha256(PNG).hexdigest()


class FakeFinishWorld:
    """可编程的假线上服务器（httpx.MockTransport）：finish-precheck / finish-challenge / outputs / DELETE。"""

    def __init__(self, *, pid: str = PID, target_count: int = 1):
        self.pid = pid
        self.requests: list[tuple[str, str, object]] = []
        self.auth_error = False
        self.permission_error = False
        self.finished = False
        self.outputs: list[dict] = []
        self.export_status_plan: list[int] = [0, 1, 3, 4]
        self.throttle_exports = False
        self.throttle_body = {"code": 9003, "message": "内容未修改，120 秒后可重新导出", "wait_seconds": 120, "reason": "TEXT_UNCHANGED"}
        self.targets = [{"id": f"ot{i + 1}", "language": {"code": "zh-CN" if i == 0 else "zh-TW"}} for i in range(target_count)]
        self.expected_answer = 85
        self.expression = "37 + 48 = ?"
        self.delete_calls: list[object] = []
        self.delete_error: tuple[int, dict] | None = None
        self.challenge_error: tuple[int, dict] | None = None
        self.precheck_error: tuple[int, dict] | None = None
        self.post_outputs_error: tuple[int, dict] | None = None
        self.get_outputs_error: tuple[int, dict] | None = None
        self.outputs_get_count = 0
        self.issued_challenges: list[str] = []
        self._seq = 0
        self.transport = httpx.MockTransport(self.handle)

    # ------------------------------------------------------------------
    def _next(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq:03d}"

    def seed_output(self, *, oid: str = "out-old", otype: int = 1, status: int = 4, scope: str = "FULL",
                    chapter_id: str | None = None, target: dict | None = None, plan: list[int] | None = None,
                    skip_get: int = 0) -> dict:
        o = {
            "id": oid, "type": otype, "status": status, "scope": scope, "chapter_id": chapter_id,
            "target": target if target is not None else ({"id": "ot1", "language": {"code": "zh-CN"}} if otype == 1 else None),
            "_plan": list(plan or []), "_skip_get": int(skip_get), "_created": self._next(""),
        }
        self.outputs.append(o)
        return o

    def _eligible(self, o: dict) -> bool:
        if o.get("status") != 4:
            return False
        if o.get("chapter_id"):
            return False
        scope = o.get("scope")
        if scope is not None and str(scope).strip() != "" and str(scope).strip().upper() != "FULL":
            return False
        return o.get("type") in (0, 1)

    def exported(self) -> list[dict]:
        elig = [o for o in self.outputs if self._eligible(o)]
        elig.sort(key=lambda o: str(o.get("_created") or ""), reverse=True)
        return elig

    @staticmethod
    def _public(o: dict) -> dict:
        return {k: v for k, v in o.items() if not k.startswith("_")}

    # ------------------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except Exception:  # noqa: BLE001
                body = request.content[:200]
        self.requests.append((method, path, body))
        base = f"/v1/projects/{self.pid}"
        if self.auth_error:
            return httpx.Response(401, json={"code": 3, "error": "AuthFailedError", "message": "token 失效"})
        if self.permission_error:
            return httpx.Response(400, json={"code": 103, "error": "NoPermissionError", "message": "您没有完结此项目的权限"})

        # ---- finish-precheck ----
        if method == "GET" and path == base + "/finish-precheck":
            if self.precheck_error:
                return httpx.Response(self.precheck_error[0], json=self.precheck_error[1])
            latest = (self.exported() or [None])[0]
            return httpx.Response(200, json={
                "keep_allowed": False,
                "keep_default": False,
                "exported": latest is not None,
                "export_id": None if latest is None else latest["id"],
                "export_type": None if latest is None else latest["type"],
                "export_types_allowed": ["ALL", "ONLY_TEXT"],
                "file_count": 1,
                "total_size_kb": 3,
                "total_bytes": 3072,
                "status": 1 if self.finished else 0,
            })

        # ---- finish-challenge ----
        if method == "POST" and path == base + "/finish-challenge":
            if self.challenge_error:
                return httpx.Response(self.challenge_error[0], json=self.challenge_error[1])
            if self.finished:
                return httpx.Response(400, json={"code": 4002, "error": "ProjectFinishedError", "message": "项目已完结"})
            if self.permission_error:
                return httpx.Response(400, json={"code": 103, "error": "NoPermissionError", "message": "无权限"})
            if not self.exported():
                return httpx.Response(423, json={"code": 10130, "error": "ExportRequiredBeforeFinishError", "message": "请先导出项目文件，再完结项目"})
            cid = self._next("ch")
            self.issued_challenges.append(cid)
            return httpx.Response(200, json={"challenge_id": cid, "expression": self.expression, "expires_in": 600})

        # ---- outputs: GET 轮询 ----
        if method == "GET" and path == base + "/outputs":
            if self.get_outputs_error:
                return httpx.Response(self.get_outputs_error[0], json=self.get_outputs_error[1])
            self.outputs_get_count += 1
            for o in self.outputs:
                if int(o.get("_skip_get") or 0) > 0:
                    o["_skip_get"] = int(o["_skip_get"]) - 1
                elif o.get("_plan"):
                    o["status"] = int(o["_plan"].pop(0))
            return httpx.Response(200, json=[self._public(o) for o in self.outputs])

        # ---- outputs: POST 创建全本导出 ----
        if method == "POST" and path == base + "/outputs":
            if self.post_outputs_error:
                return httpx.Response(self.post_outputs_error[0], json=self.post_outputs_error[1])
            if self.throttle_exports:
                return httpx.Response(429, json=self.throttle_body)
            payload = body if isinstance(body, dict) else {}
            otype = int(payload.get("type") if payload.get("type") is not None else 0)
            scope = str(payload.get("scope") or "FULL")
            if otype != 0 and not self.targets:
                return httpx.Response(400, json={"code": 111, "error": "RequestDataWrongError", "message": "项目还没有目标语言，无法导出"})
            created = []
            plan = list(self.export_status_plan)
            first = plan[0] if plan else 4
            rest = plan[1:]
            if otype == 1:
                for t in self.targets:
                    o = {"id": self._next("out"), "type": otype, "status": first, "scope": scope, "chapter_id": None,
                         "target": {"id": t["id"], "language": t["language"]},
                         "_plan": list(rest), "_skip_get": 0, "_created": self._next("")}
                    self.outputs.append(o)
                    created.append(o)
            else:
                o = {"id": self._next("out"), "type": otype, "status": first, "scope": scope, "chapter_id": None,
                     "target": None, "_plan": list(rest), "_skip_get": 0, "_created": self._next("")}
                self.outputs.append(o)
                created.append(o)
            return httpx.Response(200, json=[self._public(o) for o in created])

        # ---- DELETE 完结 ----
        if method == "DELETE" and path == base:
            self.delete_calls.append(body)
            if self.delete_error:
                return httpx.Response(self.delete_error[0], json=self.delete_error[1])
            if self.finished:
                return httpx.Response(400, json={"code": 4002, "error": "ProjectFinishedError", "message": "项目已完结"})
            payload = body if isinstance(body, dict) else {}
            elig = self.exported()
            if not elig:
                return httpx.Response(423, json={"code": 10130, "error": "ExportRequiredBeforeFinishError", "message": "请先导出项目文件，再完结项目"})
            if payload.get("keep_files") is not False:
                return httpx.Response(400, json={"code": 111, "error": "RequestDataWrongError", "message": "keep_files 必须为 false"})
            if payload.get("export_id") and payload["export_id"] not in {o["id"] for o in elig}:
                return httpx.Response(423, json={"code": 10130, "error": "ExportRequiredBeforeFinishError", "message": "请先导出项目文件，再完结项目"})
            if payload.get("answer") != self.expected_answer or payload.get("challenge_id") not in self.issued_challenges:
                return httpx.Response(409, json={"code": 10103, "error": "ConfirmRequiredError", "message": "确认凭据缺失或错误，请重新验证后再试"})
            self.finished = True
            return httpx.Response(200, json={"message": "完结项目成功"})

        return httpx.Response(404, json={"code": 404, "error": "NotFound", "message": f"no route {method} {path}"})


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------
def _env(tmp_path: Path, *, target_count: int = 1):
    world = FakeFinishWorld(target_count=target_count)
    db = Database(tmp_path / "app.db")
    storage = StorageManager(tmp_path / "storage")
    oa.ensure_tables(db)
    ob.ensure_tables(db)
    with db.transaction() as conn:
        conn.executescript(ps.TABLE_DDL)
        conn.executescript(ows.CREATE_TABLE_SQL)
    cfg = SimpleNamespace(url="http://mock.local", token="jwt-test", api_prefix="", configured=True, timeout_s=10)
    app = SimpleNamespace(state=SimpleNamespace(db=db, storage=storage, server=cfg))
    provider = OnlineProvider(app=app, transport=world.transport)
    app.state.online_provider = provider
    with db.transaction() as conn:
        conn.execute("INSERT INTO pull_sync_state(pid) VALUES (?)", ("p_mirror",))
        conn.execute("INSERT INTO pull_sync_state(pid) VALUES (?)", ("p_conv",))
    return db, storage, world, app, provider


def _seed_mirror_with_cache(db: Database, storage: StorageManager, online_pid: str = PID):
    """播一个本地只读镜像（含 blob / 映射 / pull_state / 待推 outbox）用于验证完结后的缓存清理。"""
    ts = now_ms()
    storage.put_image(PNG, PNG_SHA, "png")
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty) "
            "VALUES ('p_mirror', NULL, '镜像项目', '', 'ja', '[\"zh-CN\"]', 'mirrored', ?, ?, 0)",
            (ts, ts),
        )
        conn.execute("INSERT INTO online_project_map(online_pid, local_pid, created_at, updated_at) VALUES (?, 'p_mirror', ?, ?)", (online_pid, ts, ts))
        conn.execute("INSERT INTO file(fid, pid, parent_fid, name, type, sha256, created_at, updated_at, dirty) VALUES ('f_mirror', 'p_mirror', '', 'p1.png', 2, ?, ?, ?, 0)", (PNG_SHA, ts, ts))
        conn.execute("INSERT INTO image_object(sha256, ext, bytes, width, height, origin, ref_count, created_at, last_used_at) VALUES (?, 'png', ?, 8, 8, 'cache', 1, ?, ?)", (PNG_SHA, len(PNG), ts, ts))
        conn.execute("INSERT INTO source(slid, fid, rank, updated_at, dirty) VALUES ('s_mirror', 'f_mirror', 0, ?, 0)", (ts,))
        conn.execute("INSERT INTO translation(tlid, sid, slid, target_language, content, updated_at, dirty) VALUES ('t_mirror', NULL, 's_mirror', 'zh-CN', '镜像译文', ?, 0)", (ts,))
        conn.execute("INSERT INTO typeset_font(tlfid, pid, slid, target_language, updated_at, dirty) VALUES ('tlf_mirror', 'p_mirror', 's_mirror', 'zh-CN', ?, 0)", (ts,))
        conn.execute("INSERT INTO online_file_map(online_fid, local_fid, online_pid, created_at) VALUES ('of_mirror', 'f_mirror', ?, ?)", (online_pid, ts))
        conn.execute("INSERT INTO online_source_map(online_sid, local_slid, online_fid, created_at) VALUES ('os_mirror', 's_mirror', 'of_mirror', ?)", (ts,))
        conn.execute("INSERT INTO online_outbox(project_id, kind, ref, payload_json, state, created_at, updated_at) VALUES (?, 'translation', 'os_mirror', '{}', 'pending', ?, ?)", (online_pid, ts, ts))
        conn.execute("INSERT INTO online_outbox(project_id, kind, ref, payload_json, state, created_at, updated_at) VALUES (?, 'translation', 'os_old', '{}', 'done', ?, ?)", (online_pid, ts, ts))


def _seed_converted(db: Database, online_pid: str, *, pid: str = "p_conv", sync_enabled: int = 0) -> str:
    """播一个「线上→本地」转换出的 local_only 项目（origin_online_pid=online_pid）。"""
    ts = now_ms()
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty, "
            "origin_online_pid, converted_at, origin_online_name, sync_enabled) VALUES (?, NULL, ?, '简介', 'ja', '[\"zh-CN\"]', 'local_only', ?, ?, 0, ?, ?, ?, ?)",
            (pid, "本地转换项目", ts, ts, online_pid, ts, "线上项目", sync_enabled),
        )
        conn.execute(
            "INSERT INTO online_local_conversion(origin_online_pid, local_pid, online_name, local_name, stats_json, converted_at, updated_at) "
            "VALUES (?, ?, '线上项目', '本地转换项目', '{}', ?, ?)",
            (online_pid, pid, ts, ts),
        )
    return pid


def _seed_export(world: FakeFinishWorld, *, oid: str = "out-exp", otype: int = 1) -> str:
    world.seed_output(oid=oid, otype=otype, status=4, scope="FULL")
    return oid


def _fast(**overrides):
    kw = {"poll_interval_s": 0.001, "timeout_s": 3.0, "sleep_fn": lambda _s: time.sleep(0.001)}
    kw.update(overrides)
    return kw


def _no_download(world: FakeFinishWorld) -> None:
    assert not any("download" in p for _m, p, _b in world.requests), [r for r in world.requests if "download" in r[1]]


# ===========================================================================
# 1) finish-export
# ===========================================================================
def test_prepare_finish_export_creates_only_text_and_polls_to_success_without_download():
    world = FakeFinishWorld()
    provider = OnlineProvider(
        app=SimpleNamespace(state=SimpleNamespace(server=SimpleNamespace(url="http://mock.local", token="t", api_prefix="", configured=True, timeout_s=10))),
        transport=world.transport,
    )
    res = of.prepare_finish_export(provider, PID, **_fast())
    assert res["ok"] is True and res["already_exported"] is False and res["already_finished"] is False
    assert res["status"] == "SUCCEEDED" and res["export_status"] == "SUCCEEDED"
    assert res["export_type"] == 1 and res["export_type_name"] == "ONLY_TEXT"
    assert res["export_id"].startswith("out-") and res["created_output_ids"] == [res["export_id"]]
    posts = [(m, p, b) for m, p, b in world.requests if m == "POST"]
    assert posts == [("POST", f"/v1/projects/{PID}/outputs", {"scope": "FULL", "type": 1})]
    # 0（创建）→ 1 → 3 → 4：3 次 GET 轮询 + 成功后 1 次 precheck
    assert world.outputs_get_count == 3
    prechecks = [r for r in world.requests if r[1].endswith("/finish-precheck")]
    assert len(prechecks) == 2
    assert not any(m == "DELETE" for m, _p, _b in world.requests)
    _no_download(world)

    # 再次调用：已有成功全本导出 → 直接复用，不再创建/轮询
    before = len(world.requests)
    res2 = of.prepare_finish_export(provider, PID, **_fast())
    after = world.requests[before:]
    assert res2["already_exported"] is True and res2["export_id"] == res["export_id"]
    assert res2["status"] == "SUCCEEDED" and res2["created_output_ids"] == []
    assert [m for m, _p, _b in after] == ["GET"]
    assert after[0][1] == f"/v1/projects/{PID}/finish-precheck"
    _no_download(world)


def test_prepare_finish_export_reuses_export_and_adopts_in_progress_on_throttle():
    # 已有成功的全本导出（ONLY_TEXT）→ 直接复用
    world = FakeFinishWorld()
    _seed_export(world, oid="out-already", otype=1)
    provider = OnlineProvider(
        app=SimpleNamespace(state=SimpleNamespace(server=SimpleNamespace(url="http://mock.local", token="t", api_prefix="", configured=True, timeout_s=10))),
        transport=world.transport,
    )
    res = of.prepare_finish_export(provider, PID, **_fast())
    assert res["already_exported"] is True and res["export_id"] == "out-already"
    assert res["export_type"] == 1
    assert world.requests == [("GET", f"/v1/projects/{PID}/finish-precheck", None)]

    # 限流 429：同键已有进行中的全本导出 → 沿用并轮询成功（不再报错）
    world2 = FakeFinishWorld()
    world2.throttle_exports = True
    world2.seed_output(oid="out-running", otype=1, status=0, scope="FULL", plan=[4], skip_get=1)
    provider2 = OnlineProvider(
        app=SimpleNamespace(state=SimpleNamespace(server=SimpleNamespace(url="http://mock.local", token="t", api_prefix="", configured=True, timeout_s=10))),
        transport=world2.transport,
    )
    res2 = of.prepare_finish_export(provider2, PID, **_fast())
    assert res2["ok"] is True and res2["already_exported"] is False
    assert res2["export_id"] == "out-running"
    assert res2["created_output_ids"] == [] and res2["adopted_output_ids"] == ["out-running"]
    # 先 POST 被限流，再 GET 找到进行中导出，轮询到 SUCCEEDED 后以 precheck 为准
    assert world2.requests[1] == ("POST", f"/v1/projects/{PID}/outputs", {"scope": "FULL", "type": 1})
    assert world2.outputs_get_count == 2
    assert any(m == "GET" and p.endswith("/finish-precheck") for m, p, _b in world2.requests)
    _no_download(world2)


def test_prepare_finish_export_throttled_without_in_progress_is_retryable():
    world = FakeFinishWorld()
    world.throttle_exports = True
    provider = OnlineProvider(
        app=SimpleNamespace(state=SimpleNamespace(server=SimpleNamespace(url="http://mock.local", token="t", api_prefix="", configured=True, timeout_s=10))),
        transport=world.transport,
    )
    with pytest.raises(ApiError) as ei:
        of.prepare_finish_export(provider, PID, **_fast())
    err = ei.value
    assert err.status_code == 429 and err.code == "ONLINE_FINISH_EXPORT_THROTTLED"
    assert err.extra.get("wait_seconds") == 120
    assert "限流" in err.message and "线上项目未受影响" in err.message and "120" in err.message
    assert not any(m == "DELETE" for m, _p, _b in world.requests)
    assert world.finished is False
    _no_download(world)


def test_prepare_finish_export_error_paths_failed_timeout_no_targets_auth():
    # 导出任务 ERROR → 502，线上未完结
    world = FakeFinishWorld()
    world.export_status_plan = [0, 5]
    provider = OnlineProvider(
        app=SimpleNamespace(state=SimpleNamespace(server=SimpleNamespace(url="http://mock.local", token="t", api_prefix="", configured=True, timeout_s=10))),
        transport=world.transport,
    )
    with pytest.raises(ApiError) as ei:
        of.prepare_finish_export(provider, PID, **_fast())
    assert ei.value.status_code == 502 and ei.value.code == "ONLINE_FINISH_EXPORT_FAILED"
    assert "自动生成完结导出失败" in ei.value.message and "线上项目未受影响" in ei.value.message
    assert ei.value.extra.get("export_ids")
    assert not any(m == "DELETE" for m, _p, _b in world.requests)
    _no_download(world)

    # 超时 → 504（导出一直进行中）
    world_t = FakeFinishWorld()
    world_t.export_status_plan = [0, 1]
    provider_t = OnlineProvider(
        app=SimpleNamespace(state=SimpleNamespace(server=SimpleNamespace(url="http://mock.local", token="t", api_prefix="", configured=True, timeout_s=10))),
        transport=world_t.transport,
    )
    started = time.monotonic()
    with pytest.raises(ApiError) as ei_t:
        of.prepare_finish_export(provider_t, PID, poll_interval_s=0.005, timeout_s=0.05, sleep_fn=time.sleep)
    elapsed = time.monotonic() - started
    assert ei_t.value.status_code == 504 and ei_t.value.code == "ONLINE_FINISH_EXPORT_TIMEOUT"
    assert "超时" in ei_t.value.message and "不会下载文件" in ei_t.value.message
    assert elapsed < 2.0
    assert not any(m == "DELETE" for m, _p, _b in world_t.requests)

    # 无目标语言（线上 400 / 111）→ 清晰中文错误
    world_nt = FakeFinishWorld(target_count=0)
    provider_nt = OnlineProvider(
        app=SimpleNamespace(state=SimpleNamespace(server=SimpleNamespace(url="http://mock.local", token="t", api_prefix="", configured=True, timeout_s=10))),
        transport=world_nt.transport,
    )
    with pytest.raises(ApiError) as ei_nt:
        of.prepare_finish_export(provider_nt, PID, **_fast())
    assert ei_nt.value.status_code == 400 and ei_nt.value.code == "ONLINE_FINISH_EXPORT_FAILED"
    assert "自动生成完结导出失败" in ei_nt.value.message and "目标语言" in ei_nt.value.message

    # 权限 403（线上 400/code 103 归一化）/ 401
    world_p = FakeFinishWorld()
    world_p.permission_error = True
    provider_p = OnlineProvider(
        app=SimpleNamespace(state=SimpleNamespace(server=SimpleNamespace(url="http://mock.local", token="t", api_prefix="", configured=True, timeout_s=10))),
        transport=world_p.transport,
    )
    with pytest.raises(ApiError) as ei_p:
        of.prepare_finish_export(provider_p, PID, **_fast())
    assert ei_p.value.status_code == 403 and ei_p.value.code == "ONLINE_PERMISSION_DENIED"
    world_p.permission_error = False
    world_p.auth_error = True
    with pytest.raises(ApiError) as ei_a:
        of.prepare_finish_export(provider_p, PID, **_fast())
    assert ei_a.value.status_code == 401 and ei_a.value.code == "ONLINE_AUTH_REQUIRED"


# ===========================================================================
# 2) finish-challenge
# ===========================================================================
def test_prepare_finish_challenge_expression_and_error_mapping():
    world = FakeFinishWorld()
    provider = OnlineProvider(
        app=SimpleNamespace(state=SimpleNamespace(server=SimpleNamespace(url="http://mock.local", token="t", api_prefix="", configured=True, timeout_s=10))),
        transport=world.transport,
    )
    # 未导出 → 423 / 10130
    with pytest.raises(ApiError) as ei:
        of.prepare_finish_challenge(provider, PID)
    assert ei.value.status_code == 423 and ei.value.code == "ONLINE_FINISH_EXPORT_REQUIRED"
    assert "全本导出" in ei.value.message

    _seed_export(world)
    ch = of.prepare_finish_challenge(provider, PID)
    assert ch["ok"] is True and ch["expression"] == "37 + 48 = ?" and ch["expires_in"] == 600
    assert ch["challenge_id"] == world.issued_challenges[0]
    assert world.requests[-1] == ("POST", f"/v1/projects/{PID}/finish-challenge", None)

    # 已完结 → 409 / ONLINE_FINISH_ALREADY_DONE（线上 400/code 4002）
    world.finished = True
    with pytest.raises(ApiError) as ei2:
        of.prepare_finish_challenge(provider, PID)
    assert ei2.value.status_code == 409 and ei2.value.code == "ONLINE_FINISH_ALREADY_DONE"

    # 权限 403
    world.finished = False
    world.permission_error = True
    with pytest.raises(ApiError) as ei3:
        of.prepare_finish_challenge(provider, PID)
    assert ei3.value.status_code == 403 and ei3.value.code == "ONLINE_PERMISSION_DENIED"


# ===========================================================================
# 3) finish + 本地收尾
# ===========================================================================
def test_finish_success_deletes_online_and_cleans_local(tmp_path: Path):
    db, storage, world, app, provider = _env(tmp_path)
    _seed_mirror_with_cache(db, storage)
    _seed_converted(db, PID, pid="p_conv", sync_enabled=1)  # 历史状态：曾手动开启同步 → 完结后必须关掉
    _seed_converted(db, OTHER_PID, pid="p_other", sync_enabled=1)  # 其它线上项目的转换项目：不能误伤
    _seed_export(world, oid="out-keep", otype=0)  # 旧 ALL 导出（也可作为完结凭据）
    world.seed_output(oid="out-latest", otype=1, status=4, scope="FULL", target={"id": "ot1", "language": {"code": "zh-CN"}})

    # 已有成功全本导出 → finish-export 复用；再拿算术题
    prep = of.prepare_finish_export(provider, PID, **_fast())
    assert prep["already_exported"] is True
    export_id = prep["export_id"]
    assert export_id == "out-latest"  # 最新创建的导出
    ch = of.prepare_finish_challenge(provider, PID)

    res = of.finish_online_project(db, provider, storage, PID, challenge_id=ch["challenge_id"], answer=85)
    assert res["ok"] is True and res["finished"] is True and res["already_finished"] is False
    assert res["export_id"] == export_id
    assert res["local_cleaned"] is True and res["mirror_cleaned"] is True
    assert res["converted_local_pids"] == ["p_conv"] and res["sync_disabled_pids"] == ["p_conv"]

    # DELETE body（snake）：keep_files=false + export_id + challenge_id + answer；只发一次
    assert world.delete_calls == [{"keep_files": False, "export_id": export_id, "challenge_id": ch["challenge_id"], "answer": 85}]
    assert world.finished is True
    assert len([r for r in world.requests if r[0] == "DELETE"]) == 1
    _no_download(world)

    # 线上删除后，转换项目本体保留；来源记录保留；sync_enabled 被显式关掉（历史=1 → 0）
    conv = db.query_one("SELECT * FROM project WHERE pid = 'p_conv'")
    assert conv is not None and conv["mode"] == "local_only" and conv["origin_online_pid"] == PID
    assert conv["name"] == "本地转换项目" and int(conv["sync_enabled"]) == 0
    assert db.query_one("SELECT * FROM online_local_conversion WHERE origin_online_pid = ?", (PID,)) is not None
    other = db.query_one("SELECT * FROM project WHERE pid = 'p_other'")
    assert other is not None and int(other["sync_enabled"]) == 1  # 其它线上项目的转换项目不受影响

    # 本地镜像缓存清理：镜像项目 / 映射 / blob / pull_state / 该在线项目的 automation outbox 全清（含 done 历史）
    assert db.query_one("SELECT * FROM project WHERE pid = 'p_mirror'") is None
    assert db.query_one("SELECT * FROM online_project_map WHERE online_pid = ?", (PID,)) is None
    assert db.query_one("SELECT * FROM online_file_map WHERE online_pid = ?", (PID,)) is None
    assert db.query_one("SELECT * FROM online_source_map WHERE online_sid = 'os_mirror'") is None
    assert db.query_one("SELECT * FROM file WHERE pid = 'p_mirror'") is None
    assert db.query_one("SELECT * FROM file WHERE pid = 'p_conv'") is None  # 转换项目本来就没被镜像逻辑污染
    assert db.query_one("SELECT * FROM image_object WHERE sha256 = ?", (PNG_SHA,)) is None
    assert storage.has_image(PNG_SHA, "png") is False
    assert db.query_one("SELECT * FROM pull_sync_state WHERE pid = 'p_mirror'") is None
    assert db.query_all("SELECT * FROM online_outbox WHERE project_id = ?", (PID,)) == []
    # 本地镜像清理不碰转换项目的 pull_sync_state 行（只关 sync_enabled；pull_sync 不再拉取）
    assert db.query_one("SELECT * FROM pull_sync_state WHERE pid = 'p_conv'") is not None

    # 幂等：再次完结 → 线上已完结（precheck.status=1）→ 不发 DELETE，仍返回成功/收尾
    deletes_before = len(world.delete_calls)
    res2 = of.finish_online_project(db, provider, storage, PID, challenge_id=ch["challenge_id"], answer=85)
    assert res2["ok"] is True and res2["finished"] is True and res2["already_finished"] is True
    assert len(world.delete_calls) == deletes_before
    assert "已完结" in res2["message"]


def test_finish_uses_server_precheck_export_id_not_client_value(tmp_path: Path):
    db, storage, world, app, provider = _env(tmp_path)
    _seed_converted(db, PID, sync_enabled=0)
    _seed_export(world, oid="out-server", otype=1)
    ch = of.prepare_finish_challenge(provider, PID)
    res = of.finish_online_project(
        db, provider, storage, PID, challenge_id=ch["challenge_id"], answer=85, export_id="out-stale-from-client"
    )
    assert res["ok"] and res["finished"] and res["export_id"] == "out-server"
    assert world.delete_calls[-1]["export_id"] == "out-server"  # 不采信客户端旧值
    assert world.delete_calls[-1]["keep_files"] is False


def test_finish_preserves_uploaded_local_project_and_detaches_it(tmp_path: Path):
    """task-300 保护：online_project_map 指向 uploaded_local=1 的本地上传项目时，完结清理不能删内容，
    只解绑为独立本地项目（mode=local_only / sid=NULL / sync_enabled=0 / 文件原文译文保留）。"""
    db, storage, world, app, provider = _env(tmp_path)
    ts = now_ms()
    with db.transaction() as conn:
        # task-300 的 uploaded_local 列由上传迁移 add-only 加列；测试库是全新的，这里补上
        conn.execute("ALTER TABLE project ADD COLUMN uploaded_local INTEGER DEFAULT 0")
        conn.execute(
            "INSERT INTO project(pid, sid, name, intro, source_language, target_languages_json, mode, created_at, updated_at, dirty, uploaded_local, sync_enabled) "
            "VALUES ('p_uploaded', ?, '上传的本地项目', '', 'ja', '[\"zh-CN\"]', 'mirrored', ?, ?, 0, 1, 1)",
            (PID, ts, ts),
        )
        conn.execute("INSERT INTO online_project_map(online_pid, local_pid, created_at, updated_at) VALUES (?, 'p_uploaded', ?, ?)", (PID, ts, ts))
        conn.execute("INSERT INTO file(fid, sid, pid, parent_fid, name, type, created_at, updated_at, dirty) VALUES ('f_up', 'of_up', 'p_uploaded', '', 'p1.png', 2, ?, ?, 1)", (ts, ts))
        conn.execute("INSERT INTO source(slid, sid, fid, rank, content, updated_at, dirty) VALUES ('s_up', 'os_up', 'f_up', 0, '原文', ?, 1)", (ts,))
        conn.execute("INSERT INTO translation(tlid, sid, slid, target_language, content, updated_at, dirty) VALUES ('t_up', 'otr_up', 's_up', 'zh-CN', '本地译文', ?, 1)", (ts,))
        conn.execute("INSERT INTO pull_sync_state(pid) VALUES ('p_uploaded')")
    _seed_export(world, oid="out-up", otype=1)
    ch = of.prepare_finish_challenge(provider, PID)
    res = of.finish_online_project(db, provider, storage, PID, challenge_id=ch["challenge_id"], answer=85)
    assert res["ok"] is True and res["finished"] is True
    # 清理动作成功；上传项目被保留/解绑（cleanup_local_mirror 返回 detached_uploaded=True / preserved=True）
    assert res["local_cleaned"] is True
    assert (res.get("local_cleanup") or {}).get("detached_uploaded") is True
    assert (res.get("local_cleanup") or {}).get("preserved") is True
    up = db.query_one("SELECT * FROM project WHERE pid = 'p_uploaded'")
    assert up is not None and up["name"] == "上传的本地项目"
    assert up["mode"] == "local_only" and up["sid"] is None and int(up["uploaded_local"] or 0) == 1
    assert int(up["sync_enabled"] or 0) == 0
    # 文件/原文/译文内容保留，仅 sid 清空、dirty=1（可重新上传）
    f = db.query_one("SELECT * FROM file WHERE fid = 'f_up'")
    s = db.query_one("SELECT * FROM source WHERE slid = 's_up'")
    t = db.query_one("SELECT * FROM translation WHERE tlid = 't_up'")
    assert f is not None and f["sid"] is None and int(f["dirty"]) == 1
    assert s is not None and s["sid"] is None and s["content"] == "原文"
    assert t is not None and t["sid"] is None and t["content"] == "本地译文"
    # 映射/同步状态清掉；该在线项目的 outbox 清掉
    assert db.query_one("SELECT * FROM online_project_map WHERE online_pid = ?", (PID,)) is None
    assert db.query_one("SELECT * FROM pull_sync_state WHERE pid = 'p_uploaded'") is None
    # 上传项目没有 origin_online_pid → 不属于「转换项目」列表，但 cleanup 已把 sync_enabled 置 0
    assert res["converted_local_pids"] == [] and res["sync_disabled_pids"] == []
    _no_download(world)


def test_finish_already_finished_on_online_still_runs_local_cleanup(tmp_path: Path):
    """线上已在别处完结（DELETE 返回 4002 竞态 / precheck.status=1）→ 幂等成功，仍清缓存 + 关闭同步。"""
    db, storage, world, app, provider = _env(tmp_path)
    _seed_mirror_with_cache(db, storage)
    _seed_converted(db, PID, sync_enabled=1)
    _seed_export(world, oid="out-x", otype=1)
    ch = of.prepare_finish_challenge(provider, PID)

    # 情形 A：DELETE 时线上已被别的端完结 → 4002
    world.finished = True  # 但 challenge 已拿到（在 finished 之前）；DELETE 直接返回 4002
    res = of.finish_online_project(db, provider, storage, PID, challenge_id=ch["challenge_id"], answer=85)
    assert res["ok"] is True and res["finished"] is True and res["already_finished"] is True
    assert res["local_cleaned"] is True
    assert res["sync_disabled_pids"] == ["p_conv"]
    assert int(db.query_one("SELECT sync_enabled FROM project WHERE pid = 'p_conv'")["sync_enabled"]) == 0
    assert db.query_one("SELECT * FROM project WHERE pid = 'p_mirror'") is None

    # 情形 B：precheck.status=1 时直接调用 finish（无需 challenge/answer）
    db2, storage2, world2, _app2, provider2 = _env(tmp_path / "b")
    _seed_converted(db2, PID, sync_enabled=1)
    world2.finished = True
    res_b = of.finish_online_project(db2, provider2, storage2, PID, challenge_id="", answer=None)
    assert res_b["ok"] is True and res_b["finished"] is True and res_b["already_finished"] is True
    assert res_b["sync_disabled_pids"] == ["p_conv"]
    assert world2.delete_calls == []
    assert int(db2.query_one("SELECT sync_enabled FROM project WHERE pid = 'p_conv'")["sync_enabled"]) == 0


# ===========================================================================
# 4) 错误映射（失败时不改线上、不清本地、不关同步）
# ===========================================================================
def test_finish_wrong_answer_keeps_online_and_local_intact(tmp_path: Path):
    db, storage, world, app, provider = _env(tmp_path)
    _seed_mirror_with_cache(db, storage)
    _seed_converted(db, PID, sync_enabled=1)
    _seed_export(world, oid="out-exp", otype=1)
    ch = of.prepare_finish_challenge(provider, PID)

    with pytest.raises(ApiError) as ei:
        of.finish_online_project(db, provider, storage, PID, challenge_id=ch["challenge_id"], answer=84)
    err = ei.value
    assert err.status_code == 409 and err.code == "ONLINE_FINISH_CHALLENGE_INVALID"
    assert "算术题答案错误或" in err.message and "过期" in err.message and "线上项目未受影响" in err.message
    assert world.finished is False
    assert int(db.query_one("SELECT sync_enabled FROM project WHERE pid = 'p_conv'")["sync_enabled"]) == 1
    assert db.query_one("SELECT * FROM project WHERE pid = 'p_mirror'") is not None
    assert db.query_one("SELECT * FROM online_project_map WHERE online_pid = ?", (PID,)) is not None

    # 过期/错误的 challenge_id 同样 409（线上 10103）
    with pytest.raises(ApiError) as ei2:
        of.finish_online_project(db, provider, storage, PID, challenge_id="expired-ch", answer=85)
    assert ei2.value.status_code == 409 and ei2.value.code == "ONLINE_FINISH_CHALLENGE_INVALID"

    # 本地前置校验：缺答案 / 非整数答案 / 缺 challenge → 422，且不发 DELETE
    deletes_before = len(world.delete_calls)
    with pytest.raises(ApiError) as ei3:
        of.finish_online_project(db, provider, storage, PID, challenge_id=ch["challenge_id"], answer="")
    assert ei3.value.status_code == 422 and ei3.value.code == "ONLINE_FINISH_ANSWER_REQUIRED"
    with pytest.raises(ApiError) as ei4:
        of.finish_online_project(db, provider, storage, PID, challenge_id=ch["challenge_id"], answer="abc")
    assert ei4.value.status_code == 422 and ei4.value.code == "ONLINE_FINISH_ANSWER_INVALID"
    with pytest.raises(ApiError) as ei5:
        of.finish_online_project(db, provider, storage, PID, challenge_id="  ", answer=85)
    assert ei5.value.status_code == 422 and ei5.value.code == "ONLINE_FINISH_CHALLENGE_REQUIRED"
    assert len(world.delete_calls) == deletes_before

    # 数字字符串也可以（前端/表单容错）：'85' → 85
    res = of.finish_online_project(db, provider, storage, PID, challenge_id=ch["challenge_id"], answer="85")
    assert res["ok"] and res["finished"] and world.delete_calls[-1]["answer"] == 85


def test_finish_error_mapping_423_403_401_5xx(tmp_path: Path):
    db, storage, world, app, provider = _env(tmp_path)
    _seed_converted(db, PID, sync_enabled=1)

    # 未导出（本地 precheck 拦截）→ 423 / ONLINE_FINISH_EXPORT_REQUIRED
    with pytest.raises(ApiError) as ei:
        of.finish_online_project(db, provider, storage, PID, challenge_id="ch", answer=85)
    assert ei.value.status_code == 423 and ei.value.code == "ONLINE_FINISH_EXPORT_REQUIRED"
    assert "全本导出" in ei.value.message and "不会下载文件" in ei.value.message
    assert not any(r[0] == "DELETE" for r in world.requests)

    # 线上 DELETE 返回 423/10130（例如导出刚失效）→ 映射 423，线上未完结，本地未清
    _seed_export(world, oid="out-e", otype=1)
    ch = of.prepare_finish_challenge(provider, PID)
    world.delete_error = (423, {"code": 10130, "error": "ExportRequiredBeforeFinishError", "message": "请先导出项目文件，再完结项目"})
    with pytest.raises(ApiError) as ei2:
        of.finish_online_project(db, provider, storage, PID, challenge_id=ch["challenge_id"], answer=85)
    assert ei2.value.status_code == 423 and ei2.value.code == "ONLINE_FINISH_EXPORT_REQUIRED"
    assert "线上项目未受影响" in ei2.value.message
    assert world.finished is False
    assert int(db.query_one("SELECT sync_enabled FROM project WHERE pid = 'p_conv'")["sync_enabled"]) == 1

    # 线上 5xx → 502，线上未完结、不清理
    world.delete_error = (503, {"code": 500, "message": "upstream down"})
    with pytest.raises(ApiError) as ei3:
        of.finish_online_project(db, provider, storage, PID, challenge_id=ch["challenge_id"], answer=85)
    assert ei3.value.status_code == 502
    assert "线上项目未受影响" in ei3.value.message
    assert world.finished is False
    assert int(db.query_one("SELECT sync_enabled FROM project WHERE pid = 'p_conv'")["sync_enabled"]) == 1

    # 权限 403：precheck 阶段被拒（400/code 103 → 403）
    world.delete_error = None
    world.permission_error = True
    with pytest.raises(ApiError) as ei4:
        of.finish_online_project(db, provider, storage, PID, challenge_id=ch["challenge_id"], answer=85)
    assert ei4.value.status_code == 403 and ei4.value.code == "ONLINE_PERMISSION_DENIED"
    world.permission_error = False
    world.auth_error = True
    with pytest.raises(ApiError) as ei5:
        of.finish_online_project(db, provider, storage, PID, challenge_id=ch["challenge_id"], answer=85)
    assert ei5.value.status_code == 401 and ei5.value.code == "ONLINE_AUTH_REQUIRED"
    assert world.finished is False
    # 未发起有效 DELETE（被拒时在 precheck 就失败了；只有先前的失败尝试记录）
    world.auth_error = False


# ===========================================================================
# 5) convert_to_local 默认 sync_enabled=0
# ===========================================================================
def test_convert_to_local_defaults_sync_enabled_zero(tmp_path: Path):
    from online_convert_mock import FakeOnlineWorld

    world = FakeOnlineWorld()
    world.add_project(pid="onpid", name="线上转本地默认不同步", target_languages=[("ot1", "zh-CN")])
    fid = world.add_file(project_id="onpid", name="p001.png", fid="of1")["id"]
    world.add_source(file_id=fid, sid="os1", content="こんにちは")
    world.add_translation(source_id="os1", target_id="ot1", user="me", content="你好", tid="otr1")

    db = Database(tmp_path / "app.db")
    storage = StorageManager(tmp_path / "storage")
    oa.ensure_tables(db)
    with db.transaction() as conn:
        conn.executescript(ows.CREATE_TABLE_SQL)
    provider = OnlineProvider(
        app=SimpleNamespace(state=SimpleNamespace(server=SimpleNamespace(url="http://mock.local", token=world.token, api_prefix="", configured=True, timeout_s=10))),
        transport=world.transport,
    )
    res = oa.convert_to_local(db, provider, storage, "onpid")
    assert res["ok"] and res["already_converted"] is False
    row = db.query_one("SELECT mode, origin_online_pid, sync_enabled FROM project WHERE pid = ?", (res["local_pid"],))
    assert row is not None
    assert row["mode"] == "local_only" and row["origin_online_pid"] == "onpid"
    assert int(row["sync_enabled"] or 0) == 0, "转换出的本地项目必须默认且不自动同步（sync_enabled=0）"
    # 只有来源记录，没有进入镜像映射 / 没有 outbox 入队
    assert db.query_one("SELECT * FROM online_project_map WHERE online_pid = 'onpid'") is None
    # task-302 解耦：转换不再占用**全局镜像**映射表（online_file/source/translation_map）；改用 owner 作用域的 online_conv_*
    assert db.query_one("SELECT COUNT(*) c FROM online_file_map")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM online_source_map")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM online_translation_map")["c"] == 0
    assert [r["online_fid"] for r in db.query_all("SELECT online_fid, local_fid FROM online_conv_file_map WHERE owner_pid = ?", (res["local_pid"],))] == ["of1"]
    assert db.query_one("SELECT COUNT(*) c FROM online_conv_source_map WHERE owner_pid = ?", (res["local_pid"],))["c"] == 1
    assert db.query_one("SELECT COUNT(*) c FROM online_conv_translation_map WHERE owner_pid = ?", (res["local_pid"],))["c"] == 1
    assert db.query_one("SELECT COUNT(*) c FROM online_outbox")["c"] == 0
    # 幂等重复转换返回同一 local_pid，sync_enabled 仍为 0
    res2 = oa.convert_to_local(db, provider, storage, "onpid")
    assert res2["already_converted"] is True and res2["local_pid"] == res["local_pid"]
    assert int(db.query_one("SELECT sync_enabled FROM project WHERE pid = ?", (res["local_pid"],))["sync_enabled"] or 0) == 0


def test_convert_then_local_mirror_prepare_no_conflict(tmp_path: Path):
    """task-302 回归：convert 后立刻对同一 online pid 准备本地镜像 → 不再 UNIQUE/500（此前冲突：
    转换副本占用全局 online_source_map，镜像 prepare 插入同 online_sid 失败）；全局映射归镜像、owner 映射归转换副本。"""
    from online_convert_mock import FakeOnlineWorld

    world = FakeOnlineWorld()
    world.add_project(pid="onpid", name="转换后镜像不冲突", target_languages=[("ot1", "zh-CN")])
    fid = world.add_file(project_id="onpid", name="p001.png", fid="of1")["id"]
    world.add_source(file_id=fid, sid="os1", content="こんにちは")
    world.add_translation(source_id="os1", target_id="ot1", user="me", content="你好", tid="otr1")

    db = Database(tmp_path / "app.db")
    storage = StorageManager(tmp_path / "storage")
    oa.ensure_tables(db)
    provider = OnlineProvider(
        app=SimpleNamespace(state=SimpleNamespace(server=SimpleNamespace(url="http://mock.local", token=world.token, api_prefix="", configured=True, timeout_s=10))),
        transport=world.transport,
    )
    conv = oa.convert_to_local(db, provider, storage, "onpid")
    local_pid = conv["local_pid"]
    assert db.query_one("SELECT COUNT(*) c FROM online_file_map")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM online_source_map")["c"] == 0

    # 转换后立刻准备镜像（旧实现会 sqlite3.IntegrityError: UNIQUE constraint failed: online_source_map.online_sid）
    m = ob.refresh_mirror(db, provider, storage, "onpid", with_images=True)
    mirror_pid = m["local_pid"]
    assert mirror_pid and mirror_pid != local_pid
    assert m["files"] == 1 and m["sources"] == 1
    # 镜像映射指镜像（不指向转换副本）
    fmap = db.query_one("SELECT local_fid FROM online_file_map WHERE online_fid = 'of1' AND online_pid = 'onpid'")
    assert fmap is not None and fmap["local_fid"] in {r["fid"] for r in db.query_all("SELECT fid FROM file WHERE pid = ?", (mirror_pid,))}
    smap = db.query_one("SELECT local_slid FROM online_source_map WHERE online_sid = 'os1'")
    assert smap is not None and smap["local_slid"] in {r["slid"] for r in db.query_all("SELECT s.slid FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (mirror_pid,))}
    assert db.query_one("SELECT local_pid FROM online_project_map WHERE online_pid = 'onpid'")["local_pid"] == mirror_pid
    # 转换副本的 owner 映射仍指转换副本、与镜像映射互不干扰
    conv_fmap = db.query_all("SELECT online_fid, local_fid FROM online_conv_file_map WHERE owner_pid = ?", (local_pid,))
    assert [r["online_fid"] for r in conv_fmap] == ["of1"]
    assert conv_fmap[0]["local_fid"] in {r["fid"] for r in db.query_all("SELECT fid FROM file WHERE pid = ?", (local_pid,))}

    # 再次 prepare（幂等刷新）：仍成功、不重复建行/不冲突
    m2 = ob.refresh_mirror(db, provider, storage, "onpid", with_images=True)
    assert m2["local_pid"] == mirror_pid and m2["files"] == 1 and m2["sources"] == 1
    assert db.query_one("SELECT COUNT(*) c FROM file WHERE pid = ?", (mirror_pid,))["c"] == 1
    assert db.query_one("SELECT COUNT(*) c FROM project WHERE pid = ?", (local_pid,))["c"] == 1

    # 镜像缓存清理（finish 成功后调用）只清全局镜像映射/镜像项目；转换副本内容与 owner 映射不受影响
    clean = ob.cleanup_local_mirror(db, storage, "onpid")
    assert clean["ok"] is True and clean["cleaned"] is True and clean["local_pid"] == mirror_pid
    assert db.query_one("SELECT COUNT(*) c FROM online_file_map")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM online_source_map")["c"] == 0
    assert db.query_one("SELECT COUNT(*) c FROM project WHERE pid = ?", (mirror_pid,))["c"] == 0
    conv_row = db.query_one("SELECT mode, origin_online_pid, sync_enabled FROM project WHERE pid = ?", (local_pid,))
    assert conv_row is not None and conv_row["mode"] == "local_only" and conv_row["origin_online_pid"] == "onpid"
    assert int(conv_row["sync_enabled"] or 0) == 0
    assert db.query_one("SELECT COUNT(*) c FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?", (local_pid,))["c"] == 1
    assert db.query_one("SELECT COUNT(*) c FROM online_conv_file_map WHERE owner_pid = ?", (local_pid,))["c"] == 1
    assert db.query_one("SELECT COUNT(*) c FROM online_conv_source_map WHERE owner_pid = ?", (local_pid,))["c"] == 1
    assert db.query_one("SELECT COUNT(*) c FROM online_local_conversion WHERE origin_online_pid = 'onpid'")["c"] == 1


# ===========================================================================
# 6) HTTP 端点
# ===========================================================================
def test_http_endpoints_finish_flow(tmp_path: Path):
    from moeflow_client.app import create_app
    from moeflow_client.config import ServerConfig

    world = FakeFinishWorld()
    app = create_app(data_dir=tmp_path / "ws", auto_start_workers=False, upload_transport=world.transport)
    db = app.state.db
    storage = app.state.storage
    oa.ensure_tables(db)
    ob.ensure_tables(db)
    with db.transaction() as conn:
        conn.executescript(ows.CREATE_TABLE_SQL)
    _seed_converted(db, PID, sync_enabled=1)
    _seed_mirror_with_cache(db, storage)

    async def go():
        app.state.server = ServerConfig(url="http://mock.local", token="jwt-test", api_prefix="")
        app.state.online_provider = OnlineProvider(app=app, transport=world.transport)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            # finish-export：自动生成 ONLY_TEXT 导出并轮询成功
            r = await c.post(f"/local/v1/online/projects/{PID}/finish-export", json={})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["ok"] is True and body["already_exported"] is False and body["export_type"] == 1
            export_id = body["export_id"]

            # 再次 finish-export：复用
            r = await c.post(f"/local/v1/online/projects/{PID}/finish-export", json={})
            assert r.status_code == 200 and r.json()["already_exported"] is True and r.json()["export_id"] == export_id

            # finish-challenge
            r = await c.post(f"/local/v1/online/projects/{PID}/finish-challenge")
            assert r.status_code == 200, r.text
            ch = r.json()
            assert ch["challenge_id"] and ch["expression"] == "37 + 48 = ?" and ch["expires_in"] == 600

            # 答错 → 409 / ONLINE_FINISH_CHALLENGE_INVALID，线上未完结
            r = await c.post(f"/local/v1/online/projects/{PID}/finish", json={"challenge_id": ch["challenge_id"], "answer": 1, "export_id": export_id})
            assert r.status_code == 409, r.text
            assert r.json()["code"] == "ONLINE_FINISH_CHALLENGE_INVALID"
            assert world.finished is False

            # 正确 → 完结 + 本地收尾
            r = await c.post(f"/local/v1/online/projects/{PID}/finish", json={"challenge_id": ch["challenge_id"], "answer": 85, "export_id": export_id})
            assert r.status_code == 200, r.text
            done = r.json()
            assert done["ok"] is True and done["finished"] is True and done["already_finished"] is False
            assert done["export_id"] == export_id and done["local_cleaned"] is True
            assert world.delete_calls[-1] == {"keep_files": False, "export_id": export_id, "challenge_id": ch["challenge_id"], "answer": 85}
            assert int(db.query_one("SELECT sync_enabled FROM project WHERE pid = 'p_conv'")["sync_enabled"]) == 0
            assert db.query_one("SELECT * FROM project WHERE pid = 'p_mirror'") is None
            _no_download(world)

    asyncio.run(go())
    try:
        app.state.pull_sync.stop()
    except Exception:  # noqa: BLE001
        pass


def test_http_finish_error_envelope_423(tmp_path: Path):
    """未导出时端点返回统一错误信封（status/code/message），不崩溃。"""
    from moeflow_client.app import create_app
    from moeflow_client.config import ServerConfig

    world = FakeFinishWorld()
    app = create_app(data_dir=tmp_path / "ws2", auto_start_workers=False, upload_transport=world.transport)
    oa.ensure_tables(app.state.db)

    async def go():
        app.state.server = ServerConfig(url="http://mock.local", token="jwt-test", api_prefix="")
        app.state.online_provider = OnlineProvider(app=app, transport=world.transport)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            r = await c.post(f"/local/v1/online/projects/{PID}/finish", json={"challenge_id": "c", "answer": 1})
            assert r.status_code == 423, r.text
            env = r.json()
            assert env["code"] == "ONLINE_FINISH_EXPORT_REQUIRED" and "全本导出" in env["message"]

            # finish-export 限流错误信封：429 + code + wait_seconds
            world.throttle_exports = True
            r2 = await c.post(f"/local/v1/online/projects/{PID}/finish-export", json={})
            assert r2.status_code == 429, r2.text
            e2 = r2.json()
            assert e2["code"] == "ONLINE_FINISH_EXPORT_THROTTLED" and e2.get("wait_seconds") == 120

            # 不支持的导出类型 → 422
            r3 = await c.post(f"/local/v1/online/projects/{PID}/finish-export", json={"export_type": "ZIP"})
            assert r3.status_code == 422 and r3.json()["code"] == "ONLINE_FINISH_EXPORT_TYPE_INVALID"
            assert world.finished is False

    asyncio.run(go())
    try:
        app.state.pull_sync.stop()
    except Exception:  # noqa: BLE001
        pass
