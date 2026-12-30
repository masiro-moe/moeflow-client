"""假服务端：在内存里模拟 `backend-v1` 的导入相关接口（**纯离线，无 socket**）。

为什么要有它：上传编排的验收点（断点续传 / 幂等 / 回滚 / 进度）必须**能注入故障**
地跑，而真服务器不能随便杀。这个假服务端按后端真实语义实现以下接口：

    GET  /v1/user/teams
    GET  /v1/teams/<tid>/project-sets
    POST /v1/import/sessions                （(operator, upid) 唯一；重复 = 返回同一会话/项目）
    GET  /v1/import/sessions?upid=
    GET  /v1/import/sessions/<sid>
    POST /v1/import/sessions/<sid>/seal      （幂等；SEALED 后再写 → 10305）
    GET  /v1/projects/<pid>/targets
    POST /v1/projects/<pid>/files            （multipart；同名图片**覆盖**，不新增文档）
    GET  /v1/projects/<pid>/chapters
    POST /v1/projects/<pid>/chapters
    POST /v1/files/<fid>/sources             （**不接受 vertices**，与真接口一致）
    PUT  /v1/sources/<sid>                   （这里才接受 vertices：8 浮点 0~1）
    GET  /v1/files/<fid>/sources?target_id=  （隐藏空内容原文，与真接口一致）
    DELETE /v1/sources/<sid>
    POST /v1/sources/<sid>/translations      （按 (source, target, user) upsert）
    POST /v1/projects/<pid>/import:rollback  （dry_run 默认 true → plan_hash + confirm_token）
    GET  /v1/projects/<pid>
    POST /v1/captchas                      （task-188 登录用）
    POST /v1/user/token                    （账号密码 + 图形验证码 → token）
    GET  /v1/user/info
    GET  /v1/teams/<tid>/storage-prefs     （上传预检：三项上限 + 授权生效值）
    GET  /v1/projects/<pid>/upload-policy  （续传预检：生效上限 + 当前已用）

关键语义都照抄真后端（这些正是客户端要依赖的幂等前提）：

* 同名图片上传 = 覆盖（`Project.create_file` 对 IMAGE 是 pass）→ 重传安全；
* 建会话的幂等键是 `(user, upid)` → 同 upid 绝不建第二个项目；
* 回滚是"预演拿 token → 显式执行"，执行后项目真的没了，重复执行返回 `already`；
* 写请求带 `X-MoeFlow-Import` 头（客户端必须带，假服务端也校验它指向有效会话）。

故障注入：`fail_next(...)` / `fail_upload_of(name)` 让"中途失败 → 重试续传"可测。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from typing import Any

import httpx

__all__ = ["FakeMoeFlowServer", "parse_multipart"]

_PROJECT_RE = re.compile(r"^/v1/projects/(?P<pid>[^/]+)$")
_PROJECT_FILES_RE = re.compile(r"^/v1/projects/(?P<pid>[^/]+)/files$")
_PROJECT_TARGETS_RE = re.compile(r"^/v1/projects/(?P<pid>[^/]+)/targets$")
_PROJECT_CHAPTERS_RE = re.compile(r"^/v1/projects/(?P<pid>[^/]+)/chapters$")
_PROJECT_ROLLBACK_RE = re.compile(r"^/v1/projects/(?P<pid>[^/]+)/import:rollback$")
_SESSION_RE = re.compile(r"^/v1/import/sessions/(?P<sid>[^/]+)$")
_SESSION_SEAL_RE = re.compile(r"^/v1/import/sessions/(?P<sid>[^/]+)/seal$")
_FILE_SOURCES_RE = re.compile(r"^/v1/files/(?P<fid>[^/]+)/sources$")
_FILE_SOURCES_BATCH_RE = re.compile(r"^/v1/files/(?P<fid>[^/]+)/sources:batch$")
_FILE_TRANSLATIONS_BATCH_RE = re.compile(r"^/v1/files/(?P<fid>[^/]+)/translations:batch$")
_FILE_RE = re.compile(r"^/v1/files/(?P<fid>[^/]+)$")
_SOURCE_RE = re.compile(r"^/v1/sources/(?P<sid>[^/]+)$")
_SOURCE_TRANSLATIONS_RE = re.compile(r"^/v1/sources/(?P<sid>[^/]+)/translations$")
_TEAM_PROJECT_SETS_RE = re.compile(r"^/v1/teams/(?P<tid>[^/]+)/project-sets$")
_TEAM_STORAGE_PREFS_RE = re.compile(r"^/v1/teams/(?P<tid>[^/]+)/storage-prefs$")
_PROJECT_UPLOAD_POLICY_RE = re.compile(r"^/v1/projects/(?P<pid>[^/]+)/upload-policy$")
# 手动修改即时上推（task-291）：/v1/translations/<id>、approve、/v1/files/<fid>/sources/<sid>/rank
_TRANSLATION_RE = re.compile(r"^/v1/translations/(?P<tlid>[^/]+)$")
_APPROVE_RE = re.compile(r"^/v1/files/(?P<fid>[^/]+)/translations:approve$")
_FILE_SOURCE_RANK_RE = re.compile(r"^/v1/files/(?P<fid>[^/]+)/sources/(?P<sid>[^/]+)/rank$")

STATE_OPEN = "OPEN"
STATE_SEALED = "SEALED"
STATE_ROLLED_BACK = "ROLLED_BACK"


def _safe_body(request: httpx.Request) -> Any:
    try:
        return request.json()
    except Exception:  # noqa: BLE001
        return {}


def parse_multipart(content_type: str, body: bytes) -> dict[str, dict[str, Any]]:
    """最小 multipart/form-data 解析：返回 `{字段名: {"filename":…, "content": bytes}}`。"""
    match = re.search(r'boundary="?([^";]+)"?', content_type or "")
    if not match:
        return {}
    boundary = b"--" + match.group(1).encode()
    fields: dict[str, dict[str, Any]] = {}
    for chunk in body.split(boundary):
        if not chunk or chunk in (b"--\r\n", b"--", b"\r\n"):
            continue
        part = chunk.lstrip(b"\r\n")
        if part.startswith(b"--"):
            continue
        head, _, data = part.partition(b"\r\n\r\n")
        if not data:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        headers = {}
        for line in head.decode("latin-1").split("\r\n"):
            if ":" in line:
                key, _, value = line.partition(":")
                headers[key.strip().lower()] = value.strip()
        disposition = headers.get("content-disposition", "")
        name_match = re.search(r'name="([^"]+)"', disposition)
        if not name_match:
            continue
        filename_match = re.search(r'filename="([^"]*)"', disposition)
        fields[name_match.group(1)] = {
            "filename": filename_match.group(1) if filename_match else None,
            "content": data,
            "content_type": headers.get("content-type"),
        }
    return fields


class FakeMoeFlowServer:
    def __init__(self, *, token: str | None = "test-token", default_target_language: str = "zh-CN"):
        self.token = token
        self.default_target_language = default_target_language
        self.teams = [{"id": "team-1", "name": "默认团队", "default": True}]
        self.project_sets = {"team-1": [{"id": "pset-1", "name": "默认项目集", "default": True}]}
        # -- 认证（task-188）--------------------------------------------
        self.login_email = "demo@example.com"
        self.login_password = "demo-password"
        self.captcha_info = "captcha-info-1"
        self.captcha_code = "1234"
        self.user_info = {"id": "user-1", "name": "演示用户", "email": self.login_email, "avatar": None, "signature": ""}
        # -- 上传生效策略（task-188）-------------------------------------
        # storage-prefs 的三项上限 + 授权；测试可按用例改（如把 max_pages 调小触发阻断）
        self.storage_prefs: dict[str, Any] = {
            "team": {"id": "team-1", "name": "默认团队"},
            "keep_files_on_finish": False,
            "upload_original": False,
            "can_keep_files": False,
            "can_upload_original": False,
            "effective_keep_files_on_finish": False,
            "effective_upload_original": False,
            "has_record": False,
            "max_pages_per_project": 250,
            "max_project_size_kb": 204800,
            "max_avg_file_size_kb": 1536,
            "max_project_size_mb_text": "200 MB",
            "max_avg_file_size_mb_text": "1.5 MB",
            "max_pages_source": "site",
            "export_wait_seconds": 300,
            "export_wait_source": "site",
        }
        self.projects: dict[str, dict[str, Any]] = {}
        self.files: dict[str, dict[str, Any]] = {}
        self.sources: dict[str, dict[str, Any]] = {}
        self.translations: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.sessions_by_upid: dict[str, str] = {}
        self.plans: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.upload_attempts: list[str] = []  # 每次上传请求（含失败）
        self.deleted_projects: list[str] = []
        self.deleted_files: list[str] = []
        self._failures: list[dict[str, Any]] = []
        self._post_failures: list[dict[str, Any]] = []  # 已提交后丢响应（模拟超时）
        self._seq = 0
        # -- 逐页上传并发观测（测试用；默认不延迟）----------------------------
        self.upload_delay_s = 0.0
        self._upload_lock = threading.Lock()
        self._in_flight_uploads = 0
        self.max_concurrent_uploads = 0
        self._seq_lock = threading.Lock()
        # task-286：字体接口插件（不激活时行为与改造前完全一致）
        self._font_fake = None
        # task-291：手动修改即时上推的请求记录（方法/路径/JSON body）；只有整包上传进入
        # 「已建壳」之后（封存/回滚成功后）才开启记录——上传阶段自身的请求不记入。
        self.manual_requests: list[dict[str, Any]] = []
        self._record_manual = False
        # R32：回滚准入 / dry-run 注入（默认保持旧行为）
        self.rollback_denied: list[str] = []  # 会话 rollback.reasons（非空 → allowed=false）
        self.rollback_blockers: list[dict[str, Any]] = []  # dry-run 409 10305 的 blockers
        self.rollback_already: bool = False  # dry-run 200 {already: true}
        self.rollback_window_hours: int = 24
        self.rollback_expires_in: int = 24 * 3600

    def enable_fonts(self, mixin: Any) -> Any:
        """挂上 `font_fake_server.FontFakeMixin`（测试里启用字体接口 + 故障注入）。"""
        self._font_fake = mixin.attach(self)
        return mixin

    # -- 故障注入 ----------------------------------------------------------
    def fail_next(
        self,
        *,
        method: str,
        path_contains: str,
        times: int = 1,
        status: int = 500,
        body: dict[str, Any] | None = None,
        after_commit: bool = False,
    ) -> None:
        failure = {
            "match": lambda request: request.method == method
            and path_contains in request.url.path,
            "times": times,
            "status": status,
            "body": body or {"code": 50000, "message": "假服务端注入的失败"},
        }
        # after_commit=True：请求照常处理（服务端已落库），但把响应换成错误 →
        # 模拟「请求已提交、响应丢了」的超时窗口（批量建原文非幂等的关键测试场景）。
        (self._post_failures if after_commit else self._failures).append(failure)

    def fail_upload_of(self, name: str, *, times: int = 1, status: int = 500) -> None:
        needle = f'filename="{name}"'.encode()

        self._failures.append(
            {
                "match": lambda request: request.method == "POST"
                and request.url.path.endswith("/files")
                and needle in (request.content or b""),
                "times": times,
                "status": status,
                "body": {"code": 50001, "message": f"假服务端：{name} 上传失败"},
            }
        )

    def _take_failure(self, request: httpx.Request) -> httpx.Response | None:
        for failure in self._failures:
            if failure["times"] > 0 and failure["match"](request):
                failure["times"] -= 1
                self._log_manual({"method": request.method, "path": request.url.path, "body": _safe_body(request), "injected_status": failure["status"]})
                return httpx.Response(failure["status"], json=failure["body"])
        return None

    def _take_post_failure(self, request: httpx.Request) -> httpx.Response | None:
        for failure in self._post_failures:
            if failure["times"] > 0 and failure["match"](request):
                failure["times"] -= 1
                return httpx.Response(failure["status"], json=failure["body"])
        return None

    # -- 入口 --------------------------------------------------------------
    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        return self.handle(request)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "POST" and request.url.path.endswith("/files"):
            match = re.search(rb'filename="([^"]+)"', request.content or b"")
            self.upload_attempts.append(
                match.group(1).decode("utf-8", "replace") if match else "<no-filename>"
            )
        injected = self._take_failure(request)
        if injected is not None:
            return injected
        # 登录前的两个端点不需要鉴权（与真后端一致）
        public = request.method == "POST" and request.url.path in {"/v1/captchas", "/v1/user/token"}
        if self.token is not None and not public:
            if request.headers.get("authorization") != f"Bearer {self.token}":
                return httpx.Response(401, json={"code": 1, "message": "未登录"})
        try:
            response = self._route(request)
            post_failure = self._take_post_failure(request)
            return post_failure if post_failure is not None else response
        except AssertionError:  # pragma: no cover - 让测试里"假服务端自己坏了"可见
            raise
        except Exception as exc:  # noqa: BLE001 - 假服务端内部错误 → 500，便于断言
            return httpx.Response(500, json={"code": 99999, "message": f"fake server error: {exc}"})

    # -- 路由 --------------------------------------------------------------
    def _route(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path

        if method == "GET" and path == "/v1/user/teams":
            return httpx.Response(200, json=self.teams)
        if method == "POST" and path == "/v1/captchas":
            return httpx.Response(
                200, json={"info": self.captcha_info, "image": "data:image/jpg;base64,AAAA"}
            )
        if method == "POST" and path == "/v1/user/token":
            return self._login(request)
        if method == "GET" and path == "/v1/user/info":
            return httpx.Response(200, json=self.user_info)
        if match := _TEAM_STORAGE_PREFS_RE.match(path):
            return self._storage_prefs(match["tid"])
        if match := _FILE_SOURCE_RANK_RE.match(path):
            return self._rank_source(match["fid"], match["sid"], request)
        if match := _PROJECT_UPLOAD_POLICY_RE.match(path):
            return self._upload_policy(match["pid"])
        if match := _TEAM_PROJECT_SETS_RE.match(path):
            return httpx.Response(200, json=self.project_sets.get(match["tid"], []))
        if method == "POST" and path == "/v1/import/sessions":
            return self._create_session(request)
        if method == "GET" and path == "/v1/import/sessions":
            return self._get_session_by_upid(request)
        if match := _SESSION_SEAL_RE.match(path):
            return self._seal(match["sid"])
        if match := _SESSION_RE.match(path):
            return self._session_detail(match["sid"])
        if match := _PROJECT_FILES_RE.match(path):
            return self._upload_file(request, match["pid"])
        if match := _PROJECT_TARGETS_RE.match(path):
            return self._targets(match["pid"], request)
        if match := _PROJECT_CHAPTERS_RE.match(path):
            return self._chapters(request, match["pid"])
        if match := _PROJECT_ROLLBACK_RE.match(path):
            return self._rollback(request, match["pid"])
        if match := _PROJECT_RE.match(path):
            return self._project_detail(match["pid"], request)
        if match := _FILE_SOURCES_BATCH_RE.match(path):
            return self._batch_sources(request, match["fid"])
        if match := _FILE_TRANSLATIONS_BATCH_RE.match(path):
            return self._batch_translations(request, match["fid"])
        if match := _FILE_SOURCES_RE.match(path):
            return self._file_sources(request, match["fid"])
        if match := _FILE_RE.match(path):
            return self._file_item(request, match["fid"])
        if match := _SOURCE_TRANSLATIONS_RE.match(path):
            return self._create_translation(request, match["sid"])
        if match := _TRANSLATION_RE.match(path):
            return self._translation_item(request, match["tlid"])
        if match := _APPROVE_RE.match(path):
            return self._approve_translations(request, match["fid"])
        if match := _SOURCE_RE.match(path):
            return self._source(request, match["sid"])
        if self._font_fake is not None:
            handled = self._font_fake.handle(request)
            if handled is not None:
                return handled
        return httpx.Response(404, json={"code": 40400, "message": f"假服务端没有这个接口: {method} {path}"})

    # -- 工具 --------------------------------------------------------------
    def _next_id(self, prefix: str) -> str:
        # 逐页并发上传时多个线程会同时分配 id（真服务端由 DB 保证唯一）
        with self._seq_lock:
            self._seq += 1
            return f"{prefix}-{self._seq:04d}"

    def _log_manual(self, entry: dict[str, Any]) -> None:
        if self._record_manual:
            self.manual_requests.append(entry)

    def _error(self, status: int, code: int, message: str, **extra: Any) -> httpx.Response:
        body: dict[str, Any] = {"code": code, "message": message}
        body.update(extra)
        return httpx.Response(status, json=body)

    # -- 认证 / 上传策略（task-188）----------------------------------------
    def _login(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if str(body.get("email") or "") != self.login_email:
            return httpx.Response(
                400,
                json={"code": 2, "error": "ValidateError", "message": {"email": ["邮箱不存在"]}},
            )
        if str(body.get("captcha_info") or "") != self.captcha_info or str(body.get("captcha") or "") != self.captcha_code:
            return httpx.Response(
                400,
                json={"code": 2, "error": "ValidateError", "message": {"captcha": ["验证码错误"]}},
            )
        if str(body.get("password") or "") != self.login_password:
            return httpx.Response(
                400,
                json={"code": 2, "error": "ValidateError", "message": {"password": ["密码错误"]}},
            )
        return httpx.Response(200, json={"token": self.token or "test-token"})

    def _storage_prefs(self, team_id: str) -> httpx.Response:
        if team_id not in self.project_sets:
            return self._error(404, 10201, "团队不存在")
        return httpx.Response(200, json={**self.storage_prefs, "team": {"id": team_id, "name": "默认团队"}})

    def _upload_policy(self, project_id: str) -> httpx.Response:
        project = self.projects.get(project_id)
        if project is None:
            return self._error(404, 10201, "项目不存在")
        files = [f for f in self.files.values() if f["project_id"] == project_id]
        prefs = self.storage_prefs
        return httpx.Response(
            200,
            json={
                "upload_original": bool(prefs.get("effective_upload_original")),
                "can_upload_original": bool(prefs.get("can_upload_original")),
                "max_pages_per_project": prefs.get("max_pages_per_project", 250),
                "max_project_size_kb": prefs.get("max_project_size_kb", 204800),
                "max_avg_file_size_kb": prefs.get("max_avg_file_size_kb", 1536),
                "export_wait_seconds": 300,
                "export_wait_source": "site",
                "project_image_count": len(files),
                "project_image_size_kb": sum((len(f["content"]) + 1023) // 1024 for f in files),
                "project_image_bytes": sum(len(f["content"]) for f in files),
                "source": "TEAM_OVERRIDE" if prefs.get("max_pages_source") == "team" else "SITE_DEFAULT",
            },
        )

    def _session_of_project(self, project_id: str) -> dict[str, Any] | None:
        for session in self.sessions.values():
            if session["project_id"] == project_id:
                return session
        return None

    def _session_view(self, session: dict[str, Any]) -> dict[str, Any]:
        project_id = session["project_id"]
        project_files = [f for f in self.files.values() if f["project_id"] == project_id]
        file_ids = {f["id"] for f in project_files}
        counts = {
            "files": len(project_files),
            "sources": len([s for s in self.sources.values() if s["file_id"] in file_ids]),
            "translations": len(
                [t for t in self.translations.values() if t["source_id"] in self.sources]
            ),
        }
        reasons = list(self.rollback_denied)
        if session["state"] not in (STATE_OPEN, STATE_SEALED):
            reasons.append(f"STATE_{session['state']}")
        allowed = not reasons
        return {
            "id": session["id"],
            "upid": session["upid"],
            "state": session["state"],
            "project_id": project_id,
            "team_id": session["team_id"],
            "counts": counts,
            "rollback": {
                "allowed": allowed,
                "reasons": reasons,
                "window_hours": self.rollback_window_hours,
                "expires_in": self.rollback_expires_in if allowed else 0,
            },
        }

    # -- 会话 --------------------------------------------------------------
    def _create_session(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        upid = str(body.get("upid") or "")
        team_id = str(body.get("team_id") or "")
        if not upid or not team_id:
            return self._error(400, 10300, "upid/team_id 必填")
        if upid in self.sessions_by_upid:
            session = self.sessions[self.sessions_by_upid[upid]]
            if session["team_id"] != team_id:
                return self._error(400, 10307, "该 upid 已用于另一个团队，请换一个新的 upid")
            view = self._session_view(session)
            return httpx.Response(
                200, json={"created": False, "session_id": view["id"], "project_id": view["project_id"], "session": view}
            )
        project_id = self._next_id("proj")
        # task-291：新一轮整包上传开始 → 清旧记录并暂停记录（上传自身体不记）
        self.manual_requests = []
        self._record_manual = False
        languages = body.get("target_languages") or [self.default_target_language]
        targets = [
            {"id": f"target-{index + 1}", "language": {"code": code, "id": f"lang-{code}"}}
            for index, code in enumerate(languages)
        ]
        self.projects[project_id] = {
            "id": project_id,
            "name": body.get("name") or "未命名项目",
            "team_id": team_id,
            "project_set_id": body.get("project_set_id"),
            "source_language": body.get("source_language") or "ja",
            "targets": targets,
            "file_order": [],
            "chapters": [],
        }
        session_id = self._next_id("sess")
        session = {
            "id": session_id,
            "upid": upid,
            "team_id": team_id,
            "project_id": project_id,
            "state": STATE_OPEN,
            "fingerprint": body.get("fingerprint") or "",
        }
        self.sessions[session_id] = session
        self.sessions_by_upid[upid] = session_id
        view = self._session_view(session)
        return httpx.Response(
            200,
            json={
                "created": True,
                "session_id": session_id,
                "project_id": project_id,
                "session": view,
                "project": {"id": project_id, "name": self.projects[project_id]["name"]},
            },
        )

    def _get_session_by_upid(self, request: httpx.Request) -> httpx.Response:
        upid = request.url.params.get("upid") or ""
        session_id = self.sessions_by_upid.get(upid)
        if session_id is None:
            return self._error(400, 10301, "导入会话不存在")
        return httpx.Response(200, json={"session": self._session_view(self.sessions[session_id])})

    def _session_detail(self, session_id: str) -> httpx.Response:
        session = self.sessions.get(session_id)
        if session is None:
            return self._error(400, 10301, "导入会话不存在")
        return httpx.Response(200, json={"session": self._session_view(session)})

    def _seal(self, session_id: str) -> httpx.Response:
        session = self.sessions.get(session_id)
        if session is None:
            return self._error(400, 10301, "导入会话不存在")
        if session["state"] == STATE_ROLLED_BACK:
            return self._error(400, 10302, "该导入会话当前状态不允许封存")
        session["state"] = STATE_SEALED
        self._record_manual = True
        return httpx.Response(
            200, json={"state": STATE_SEALED, "session": self._session_view(session)}
        )

    # -- 目标语言 / 文件 ---------------------------------------------------
    def _targets(self, project_id: str, request: httpx.Request | None = None) -> httpx.Response:
        project = self.projects.get(project_id)
        if project is None:
            return self._error(400, 10201, "项目不存在")
        if request is not None and request.method == "POST":
            body = json.loads(request.content or b"{}")
            code = str(body.get("language") or "").strip()
            if not code:
                return self._error(400, 10400, "language 必填")
            if any(t["language"]["code"] == code for t in project["targets"]):
                return self._error(409, 10409, "目标语言已存在")
            target = {"id": self._next_id("target"), "language": {"code": code, "id": f"lang-{code}"}}
            project["targets"].append(target)
            self._log_manual({"method": "POST", "path": request.url.path, "body": body})
            return httpx.Response(201, json={"message": "添加目标语言成功", "target": target})
        return httpx.Response(200, json=project["targets"])

    def _upload_file(self, request: httpx.Request, project_id: str) -> httpx.Response:
        with self._upload_lock:
            self._in_flight_uploads += 1
            self.max_concurrent_uploads = max(self.max_concurrent_uploads, self._in_flight_uploads)
        try:
            if self.upload_delay_s:
                time.sleep(self.upload_delay_s)
            return self._upload_file_inner(request, project_id)
        finally:
            with self._upload_lock:
                self._in_flight_uploads -= 1

    def _upload_file_inner(self, request: httpx.Request, project_id: str) -> httpx.Response:
        project = self.projects.get(project_id)
        if project is None:
            return self._error(400, 10201, "项目不存在")
        session = self._session_of_project(project_id)
        header = request.headers.get("X-MoeFlow-Import")
        # task-69：与真后端 import_wiring 一致——只有**带** X-MoeFlow-Import 头才检查会话；
        # 不带头的普通写接口在封存后依然可用（图片增量同步用）。
        if header:
            if session is None or str(session["id"]) != header:
                return self._error(400, 10301, "导入会话不存在")
            if session["state"] == STATE_SEALED:
                return self._error(400, 10305, "导入已封存，不能继续写入")
        fields = parse_multipart(request.headers.get("content-type", ""), request.content or b"")
        upload = fields.get("file")
        if not upload or not upload.get("filename"):
            return self._error(400, 10400, "缺少文件")
        name = str(upload["filename"])
        existing = next(
            (f for f in self.files.values() if f["project_id"] == project_id and f["name"] == name), None
        )
        if existing is not None:
            existing["content"] = upload["content"]
            existing["sha256"] = hashlib.sha256(upload["content"]).hexdigest()
            return httpx.Response(
                200, json={"id": existing["id"], "name": name, "upload_overwrite": True, "type": 2}
            )
        file_id = self._next_id("file")
        self.files[file_id] = {
            "id": file_id,
            "project_id": project_id,
            "name": name,
            "content": upload["content"],
            "sha256": hashlib.sha256(upload["content"]).hexdigest(),
            "sources": [],
        }
        project["file_order"].append(file_id)
        return httpx.Response(200, json={"id": file_id, "name": name, "upload_overwrite": False, "type": 2})

    def _file_item(self, request: httpx.Request, file_id: str) -> httpx.Response:
        """task-69：`DELETE /v1/files/<fid>`（封存后普通写接口；级联删章节锚点）。"""
        if request.method != "DELETE":
            return httpx.Response(404, json={"code": 40400, "message": f"假服务端没有这个接口: {request.method} {request.url.path}"})
        file = self.files.pop(file_id, None)
        if file is None:
            return self._error(404, 10401, "文件不存在")
        project = self.projects.get(file["project_id"])
        if project is not None:
            project["file_order"] = [x for x in project["file_order"] if x != file_id]
            project["chapters"] = [c for c in project.get("chapters", []) if c.get("start_file_id") != file_id]
        self.deleted_files.append(file_id)
        self._log_manual({"method": "DELETE", "path": request.url.path})
        return httpx.Response(200, json={"message": "删除成功"})

    # -- 章节 --------------------------------------------------------------
    def _chapters(self, request: httpx.Request, project_id: str) -> httpx.Response:
        project = self.projects.get(project_id)
        if project is None:
            return self._error(400, 10201, "项目不存在")
        if request.method == "GET":
            data = []
            for chapter in project["chapters"]:
                start_file = self.files.get(chapter["start_file_id"], {})
                data.append(
                    {
                        "id": chapter["id"],
                        "type": chapter["type"],
                        "display_name": chapter["name"],
                        "start_file": {"id": start_file.get("id"), "name": start_file.get("name")},
                    }
                )
            return httpx.Response(200, json={"data": data})
        body = json.loads(request.content or b"{}")
        start_file_id = str(body.get("start_file_id") or "")
        if start_file_id not in self.files or self.files[start_file_id]["project_id"] != project_id:
            return self._error(400, 10300, "start_file_id 非法")
        chapter = {
            "id": self._next_id("chap"),
            "start_file_id": start_file_id,
            "type": int(body.get("type") or 0),
            "name": body.get("name") or f"第{len(project['chapters']) + 1}话",
        }
        project["chapters"].append(chapter)
        return httpx.Response(
            201,
            json={
                "chapter": {
                    "id": chapter["id"],
                    "type": chapter["type"],
                    "display_name": chapter["name"],
                    "start_file": {
                        "id": start_file_id,
                        "name": self.files[start_file_id]["name"],
                    },
                }
            },
        )

    def _project_detail(self, project_id: str, request: httpx.Request | None = None) -> httpx.Response:
        project = self.projects.get(project_id)
        if project is None:
            return self._error(404, 10201, "项目不存在")
        if request is not None and request.method == "PUT":
            body = json.loads(request.content or b"{}")
            for key in ("name", "intro", "source_language"):
                if key in body:
                    project[key] = body[key]
            self._log_manual({"method": "PUT", "path": request.url.path, "body": body})
        return httpx.Response(200, json={"id": project_id, "name": project["name"]})

    # -- 原文 / 框 ---------------------------------------------------------
    def _file_sources(self, request: httpx.Request, file_id: str) -> httpx.Response:
        file = self.files.get(file_id)
        if file is None:
            return self._error(400, 10401, "文件不存在")
        if request.method == "GET":
            target_id = request.url.params.get("target_id")
            include_empty = str(request.url.params.get("include_empty_content") or "").lower() in ("true", "1")
            if not target_id and not include_empty:
                return self._error(400, 10300, "need `target`")
            data = [
                dict(source)
                for source in self.sources.values()
                if source["file_id"] == file_id
                and (include_empty or source["content"].strip() != "")
            ]
            for source in data:
                source.pop("file_id", None)
            return httpx.Response(200, json=data)
        body = json.loads(request.content or b"{}")
        if "vertices" in body:  # 真接口（CreateImageSourceSchema）不接受 vertices
            return self._error(400, 10300, "未知字段 vertices")
        source_id = self._next_id("src")
        self.sources[source_id] = {
            "id": source_id,
            "file_id": file_id,
            "rank": len(file["sources"]),
            "content": body.get("content") or "",
            "x": float(body.get("x") or 0),
            "y": float(body.get("y") or 0),
            "position_type": int(body.get("position_type") or 1),
            "vertices": [],
        }
        file["sources"].append(source_id)
        return httpx.Response(201, json={"id": source_id, "content": self.sources[source_id]["content"]})

    @staticmethod
    def _batch_validation_error(errors: list[dict[str, Any]], *, list_key: str, counters: tuple[str, ...] = ()) -> httpx.Response:
        body: dict[str, Any] = {
            "created": 0,
            list_key: [],
            "errors": errors,
            "code": 2,
            "error": "ValidateError",
            "message": "批量校验失败，本批未写入任何数据",
        }
        for key in counters:
            body[key] = 0
        return httpx.Response(400, json=body)

    def _batch_sources(self, request: httpx.Request, file_id: str) -> httpx.Response:
        """`POST /v1/files/<fid>/sources:batch`：整批校验、全成功或全回滚、响应与请求同序。"""
        file = self.files.get(file_id)
        if file is None:
            return self._error(400, 10401, "文件不存在")
        body = json.loads(request.content or b"{}")
        raw_items = body.get("sources")
        if not isinstance(raw_items, list) or not raw_items:
            return self._batch_validation_error(
                [{"index": -1, "message": "sources 不能为空"}], list_key="sources"
            )
        if len(raw_items) > 500:
            return self._batch_validation_error(
                [{"index": -1, "message": "单次最多提交 500 条原文"}], list_key="sources"
            )
        errors: list[dict[str, Any]] = []
        validated: list[dict[str, Any]] = []
        seen_ranks: dict[int, int] = {}
        for index, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                errors.append({"index": index, "message": "条目必须是对象"})
                continue
            rank = raw.get("rank")
            if isinstance(rank, bool) or not isinstance(rank, int) or rank < 0:
                errors.append({"index": index, "message": "rank: 必填且为非负整数"})
                continue
            if rank in seen_ranks:
                errors.append(
                    {"index": index, "message": f"同一批内 rank 不能重复（与第 {seen_ranks[rank] + 1} 条重复）"}
                )
                continue
            seen_ranks[rank] = index
            content = raw.get("content", "")
            if not isinstance(content, str):
                errors.append({"index": index, "message": "content: 必须是字符串"})
                continue
            x = raw.get("x", 0)
            y = raw.get("y", 0)
            position_type = raw.get("position_type", 1)
            vertices = raw.get("vertices", [])
            if not isinstance(x, (int, float)) or not (0 <= float(x) <= 1):
                errors.append({"index": index, "message": "x: 必须在 0~1 之间"})
                continue
            if not isinstance(y, (int, float)) or not (0 <= float(y) <= 1):
                errors.append({"index": index, "message": "y: 必须在 0~1 之间"})
                continue
            if position_type not in (1, 2):
                errors.append({"index": index, "message": "position_type: 只能是 1 或 2"})
                continue
            if not isinstance(vertices, list) or len(vertices) not in (0, 8):
                errors.append({"index": index, "message": "vertices: 外框必须为 8 个 0~1 之间的数字"})
                continue
            if any(not isinstance(v, (int, float)) or not (0 <= float(v) <= 1) for v in vertices):
                errors.append({"index": index, "message": "vertices: 分量必须在 0~1 之间"})
                continue
            validated.append(
                {
                    "rank": rank,
                    "content": content,
                    "x": float(x),
                    "y": float(y),
                    "position_type": int(position_type),
                    "vertices": [float(v) for v in vertices],
                }
            )
        if errors:
            return self._batch_validation_error(errors, list_key="sources")
        # 全部校验通过后才写入（全成功；本 fake 不会在写入中途失败）
        results: list[dict[str, Any]] = []
        for item in validated:
            source_id = self._next_id("src")
            self.sources[source_id] = {
                "id": source_id,
                "file_id": file_id,
                "rank": item["rank"],
                "content": item["content"],
                "x": item["x"],
                "y": item["y"],
                "position_type": item["position_type"],
                "vertices": item["vertices"],
                "machine": False,
                "blank": False,
            }
            file["sources"].append(source_id)
            results.append({"id": source_id, "rank": item["rank"]})
        return httpx.Response(
            200, json={"created": len(results), "sources": results, "errors": []}
        )

    def _batch_translations(self, request: httpx.Request, file_id: str) -> httpx.Response:
        """`POST /v1/files/<fid>/translations:batch`：按 (source,target) upsert；缺省字段不改。"""
        file = self.files.get(file_id)
        if file is None:
            return self._error(400, 10401, "文件不存在")
        body = json.loads(request.content or b"{}")
        project = self.projects.get(file["project_id"])
        target_id = str(body.get("target_id") or "")
        if project is None or target_id not in {t["id"] for t in project["targets"]}:
            return self._error(400, 10500, "目标语言不存在")
        raw_items = body.get("translations")
        counters = ("updated", "deleted", "skipped")
        if not isinstance(raw_items, list) or not raw_items:
            return self._batch_validation_error(
                [{"index": -1, "message": "translations 不能为空"}],
                list_key="translations",
                counters=counters,
            )
        if len(raw_items) > 500:
            return self._batch_validation_error(
                [{"index": -1, "message": "单次最多提交 500 条译文"}],
                list_key="translations",
                counters=counters,
            )
        errors: list[dict[str, Any]] = []
        validated: list[dict[str, Any]] = []
        seen_sources: dict[str, int] = {}
        for index, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                errors.append({"index": index, "message": "条目必须是对象"})
                continue
            source_id = raw.get("source_id")
            source = self.sources.get(str(source_id or ""))
            if source is None or source["file_id"] != file_id:
                errors.append({"index": index, "message": "原文不存在或不属于该文件"})
                continue
            if str(source_id) in seen_sources:
                errors.append(
                    {"index": index, "message": f"同一批内 source_id 不能重复（与第 {seen_sources[str(source_id)] + 1} 条重复）"}
                )
                continue
            seen_sources[str(source_id)] = index
            content = raw.get("content", "")
            if not isinstance(content, str):
                errors.append({"index": index, "message": "content: 必须是字符串"})
                continue
            proofread = raw.get("proofread_content")
            if proofread is not None and not isinstance(proofread, str):
                errors.append({"index": index, "message": "proofread_content: 必须是字符串"})
                continue
            selected = raw.get("selected")
            if selected is not None and not isinstance(selected, bool):
                errors.append({"index": index, "message": "selected: 必须是布尔值"})
                continue
            validated.append(
                {
                    "source_id": str(source_id),
                    "content": content,
                    "proofread_content": proofread,
                    "selected": selected,
                }
            )
        if errors:
            return self._batch_validation_error(
                errors, list_key="translations", counters=counters
            )
        counts = {"created": 0, "updated": 0, "deleted": 0, "skipped": 0}
        results: list[dict[str, Any]] = []
        for item in validated:
            source_id = item["source_id"]
            key = f"{source_id}::{target_id}"
            existing = self.translations.get(key)
            content = item["content"]
            if content == "":
                if existing is None:
                    counts["skipped"] += 1
                    results.append({"source_id": source_id, "id": None, "action": "skipped"})
                    continue
                if (existing.get("proofread_content") or "") == "":
                    self.translations.pop(key, None)
                    counts["deleted"] += 1
                    results.append({"source_id": source_id, "id": None, "action": "deleted"})
                    continue
                # 已有校对内容：内容清空但译文保留（与后端 Translation.create 一致）
                existing["content"] = ""
                rec = existing
                action = "updated"
                counts["updated"] += 1
            elif existing is not None:
                existing["content"] = content
                rec = existing
                action = "updated"
                counts["updated"] += 1
            else:
                rec = {
                    "id": self._next_id("trans"),
                    "source_id": source_id,
                    "target_id": target_id,
                    "content": content,
                    "proofread_content": "",
                    "selected": False,
                }
                self.translations[key] = rec
                action = "created"
                counts["created"] += 1
            if item["proofread_content"] is not None:
                rec["proofread_content"] = item["proofread_content"]
            if item["selected"] is not None:
                if item["selected"]:
                    for other_key, other in self.translations.items():
                        if (
                            other_key != key
                            and other.get("source_id") == source_id
                            and other.get("target_id") == target_id
                        ):
                            other["selected"] = False
                rec["selected"] = bool(item["selected"])
            results.append({"source_id": source_id, "id": rec["id"], "action": action})
        return httpx.Response(
            200,
            json={
                "created": counts["created"],
                "updated": counts["updated"],
                "deleted": counts["deleted"],
                "skipped": counts["skipped"],
                "translations": results,
                "errors": [],
            },
        )

    def _source(self, request: httpx.Request, source_id: str) -> httpx.Response:
        source = self.sources.get(source_id)
        if source is None:
            return self._error(400, 10301, "原文不存在")
        if request.method == "DELETE":
            self.sources.pop(source_id, None)
            for key in [k for k, v in self.translations.items() if v["source_id"] == source_id]:
                self.translations.pop(key, None)
            return httpx.Response(204)
        body = json.loads(request.content or b"{}")
        if "vertices" in body:
            vertices = body["vertices"]
            if not isinstance(vertices, list) or len(vertices) not in (0, 8):
                return self._error(400, 10300, "外框必须为 8 个 0~1 之间的数字")
            if any(not (0 <= float(component) <= 1) for component in vertices):
                return self._error(400, 10300, "外框的每个分量必须在 0~1 之间")
            source["vertices"] = [float(v) for v in vertices]
        for key in ("content", "x", "y", "position_type"):
            if key in body:
                source[key] = body[key]
        self._log_manual({"method": "PUT", "path": request.url.path, "body": body})
        return httpx.Response(200, json={"id": source_id, "vertices": source["vertices"], "content": source["content"]})

    # -- 译文 --------------------------------------------------------------
    def _create_translation(self, request: httpx.Request, source_id: str) -> httpx.Response:
        source = self.sources.get(source_id)
        if source is None:
            return self._error(400, 10301, "原文不存在")
        body = json.loads(request.content or b"{}")
        target_id = str(body.get("target_id") or "")
        file = self.files[source["file_id"]]
        project = self.projects[file["project_id"]]
        if target_id not in {t["id"] for t in project["targets"]}:
            return self._error(400, 10500, "目标语言不存在")
        content = str(body.get("content") or "")
        key = f"{source_id}::{target_id}"
        if content.strip() == "":
            self.translations.pop(key, None)
            self._log_manual({"method": "POST", "path": request.url.path, "body": {"content": "", "target_id": target_id}})
            return httpx.Response(204)
        translation = self.translations.setdefault(key, {})
        translation.update(
            {
                "id": translation.get("id") or self._next_id("trans"),
                "source_id": source_id,
                "target_id": target_id,
                "content": content,
            }
        )
        self._log_manual({"method": "POST", "path": request.url.path, "body": {"content": content, "target_id": target_id}})
        return httpx.Response(200, json={"translation": {"id": translation["id"], "content": content}})

    def _translation_by_id(self, tlid: str) -> dict[str, Any] | None:
        for value in self.translations.values():
            if value.get("id") == tlid:
                return value
        return None

    def _translation_item(self, request: httpx.Request, tlid: str) -> httpx.Response:
        translation = self._translation_by_id(tlid)
        if translation is None:
            return self._error(404, 10301, "译文不存在")
        if request.method == "PUT":
            body = json.loads(request.content or b"{}")
            for key in ("content", "proofread_content", "selected"):
                if key in body:
                    translation[key] = body[key]
            if body.get("selected") is True:
                for other in self.translations.values():
                    if other is not translation and other.get("source_id") == translation["source_id"] and other.get("target_id") == translation["target_id"]:
                        other["selected"] = False
            elif body.get("selected") is False:
                translation["selected"] = False
            self._log_manual({"method": "PUT", "path": request.url.path, "body": body})
            return httpx.Response(200, json={"id": tlid, **translation})
        if request.method == "DELETE":
            self.translations.pop(f"{translation['source_id']}::{translation['target_id']}", None)
            self._log_manual({"method": "DELETE", "path": request.url.path, "body": {}})
            return httpx.Response(200, json={"id": tlid})
        return httpx.Response(405, json={"code": 10405, "message": "method not allowed"})

    def _approve_translations(self, request: httpx.Request, file_id: str) -> httpx.Response:
        if file_id not in self.files:
            return self._error(404, 10401, "文件不存在")
        body = json.loads(request.content or b"{}")
        target_id = str(body.get("target_id") or "")
        wanted = set(body.get("source_ids") or []) or None
        results = []
        for source_id in self.files[file_id]["sources"]:
            if wanted is not None and source_id not in wanted:
                continue
            translation = self.translations.get(f"{source_id}::{target_id}")
            if translation is None:
                continue
            content = translation.get("content") or ""
            proofread = translation.get("proofread_content") or ""
            if not content.strip() and not proofread.strip():
                continue
            if content and not proofread:
                proofread = content
            translation["proofread_content"] = proofread
            translation["selected"] = True
            results.append({"source_id": source_id, "translation_id": translation["id"], "content": content, "proofread_content": proofread, "selected": True})
        self._log_manual({"method": "POST", "path": request.url.path, "body": body})
        return httpx.Response(200, json={"approved": len(results), "skipped": 0, "translations": results})

    def _rank_source(self, file_id: str, source_id: str, request: httpx.Request) -> httpx.Response:
        if source_id not in self.sources or self.sources[source_id]["file_id"] != file_id:
            return self._error(404, 10401, "原文不存在")
        body = json.loads(request.content or b"{}")
        self._log_manual({"method": "PUT", "path": request.url.path, "body": body})
        return httpx.Response(200, json={"message": "修改成功"})

    # -- 回滚 --------------------------------------------------------------
    def _rollback(self, request: httpx.Request, project_id: str) -> httpx.Response:
        project = self.projects.get(project_id)
        session = self._session_of_project(project_id)
        if project is None:
            # 幂等：项目已经删了 → already
            return httpx.Response(200, json={"already": True, "dry_run": True})
        if session is None:
            return self._error(400, 10301, "该项目不是通过导入创建的，没有导入会话")
        if session["state"] == STATE_ROLLED_BACK:
            return httpx.Response(200, json={"already": True, "dry_run": True})
        if session["state"] not in (STATE_OPEN, STATE_SEALED):
            return self._error(400, 10302, "该导入会话当前状态不允许撤销")
        body = json.loads(request.content or b"{}")
        if body.get("dry_run", True) and self.rollback_blockers:
            return self._error(
                409,
                10305,
                "该项目不能撤销导入",
                blockers=list(self.rollback_blockers),
                hint="如需移除，请先把项目完结（导出 + 完结流程），或联系站点管理员",
            )
        if body.get("dry_run", True) and self.rollback_already:
            return httpx.Response(
                200,
                json={
                    "dry_run": True,
                    "already": True,
                    "blockers": [],
                    "would_delete": {},
                    "project_id": project_id,
                },
            )
        file_ids = set(project["file_order"])
        would_delete = {
            "project": 1,
            "files": len(file_ids),
            "sources": len([s for s in self.sources.values() if s["file_id"] in file_ids]),
            "translations": len(
                [t for t in self.translations.values() if self.sources.get(t["source_id"], {}).get("file_id") in file_ids]
            ),
            "chapters": len(project["chapters"]),
            "targets": len(project["targets"]),
        }
        if body.get("dry_run", True):
            plan_hash = "sha256:" + hashlib.sha256(
                json.dumps(would_delete, sort_keys=True).encode()
            ).hexdigest()[:32]
            plan = {
                "dry_run": True,
                "would_delete": would_delete,
                "blockers": [],
                "plan_hash": plan_hash,
                "confirm_token": f"confirm-{project_id}",
            }
            self.plans[project_id] = plan
            return httpx.Response(200, json=plan)

        plan = self.plans.get(project_id)
        if (
            plan is None
            or body.get("plan_hash") != plan["plan_hash"]
            or body.get("confirm_token") != plan["confirm_token"]
        ):
            return self._error(400, 10302, "回滚确认凭据不匹配或已过期")
        for file_id in list(project["file_order"]):
            self.files.pop(file_id, None)
        for source_id in [
            key for key, value in self.sources.items() if value["file_id"] in file_ids
        ]:
            self.sources.pop(source_id, None)
        for key in [k for k, v in self.translations.items() if v["source_id"] not in self.sources]:
            self.translations.pop(key, None)
        self.projects.pop(project_id, None)
        session["state"] = STATE_ROLLED_BACK
        self._record_manual = False
        self.deleted_projects.append(project_id)
        return httpx.Response(200, json={"dry_run": False, "deleted": would_delete, "already": False})

    # -- 断言辅助 ----------------------------------------------------------
    def project_files(self, project_id: str) -> list[dict[str, Any]]:
        project = self.projects.get(project_id)
        if project is None:
            return []
        files = [self.files[fid] for fid in project["file_order"] if fid in self.files]
        # 真服务端按文件名自然序（sort_name）返回项目文件，而不是上传到达顺序；
        # 逐页并发上传后若仍按到达顺序会与线上不一致（也会让测试随机波动）。
        def natural_key(name: str) -> list[Any]:
            return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]

        return sorted(files, key=lambda item: natural_key(str(item["name"])))

    def file_sources(self, file_id: str) -> list[dict[str, Any]]:
        file = self.files.get(file_id)
        if file is None:
            return []
        return [self.sources[sid] for sid in file["sources"] if sid in self.sources]
