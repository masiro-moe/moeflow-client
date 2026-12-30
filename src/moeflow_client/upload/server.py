"""线上服务器 API 客户端（**同步**；上传编排在后台线程里跑，逐页图片阶段最多 3 个线程共用同一连接池）。

职责边界：只做"HTTP + 错误归一化 + 响应形状容错"，**不做**业务决策（重试/探测/回滚
编排都在 `orchestrator.py`）。这样测试可以注入 `httpx.MockTransport`，全链路离线可跑。

形状容错：本项目服务器的列表接口返回形状不统一（有的直接是 JSON 数组，例如
`GET /v1/projects/<pid>/targets`；有的是 `{"data": [...]}`，例如章节列表），
`_as_list()` 统一接住 —— 不猜、不抛，认不出来就报错。

写请求（阶段 3 起）一律带 `X-MoeFlow-Import: <session_id>`：这是后端
`services/import_wiring.py` 的钩子，缺了它 = "老客户端路径"，导入无法被回滚。
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from ..config import ServerConfig

__all__ = ["ServerClient", "ServerError", "IMPORT_HEADER"]

IMPORT_HEADER = "X-MoeFlow-Import"

DEFAULT_TIMEOUT_S = 60.0

#: 可选：显式代理 URL（如 `http://127.0.0.1:7890`）或跟随系统代理环境变量。
#: 默认**仍不**自动跟随系统代理（保持既有"只打配置里的上游"行为；坏代理会阻断上传），
#: 需要时显式开启。代理地址可能含凭据，任何日志/错误里都不要回显它。
ENV_SERVER_PROXY = "MOEFLOW_SERVER_PROXY"
ENV_SERVER_USE_ENV_PROXY = "MOEFLOW_SERVER_USE_ENV_PROXY"


def _resolve_server_proxy(base_url: str) -> str | None:
    """按环境变量解析出用于 `httpx.Client(proxy=...)` 的代理 URL；默认返回 None。

    * `MOEFLOW_SERVER_PROXY`：显式代理（优先；http/https 代理）。
    * `MOEFLOW_SERVER_USE_ENV_PROXY=1`：跟随 `HTTP(S)_PROXY` / `ALL_PROXY`，并遵守
      `NO_PROXY`。这里自己读环境变量而不用 `trust_env=True`：httpx 0.29 在 `NO_PROXY`
      含 `[::1]` 时会在构造阶段抛 `InvalidURL`（本机环境实测），手动解析可绕开。
    * 其余情况（默认）直连，不读系统代理环境变量。
    """
    try:
        parsed = httpx.URL(base_url)
        host = (parsed.host or "").lower()
        scheme = parsed.scheme.lower()
    except Exception:  # noqa: BLE001
        host, scheme = "", ""
    local_hosts = {"localhost", "127.0.0.1", "::1"}
    explicit = (os.environ.get(ENV_SERVER_PROXY) or "").strip()
    if explicit:
        # 本地回环永远直连；只接受 http/https 代理（避免把无效 URL 传进 httpx）
        if host in local_hosts or not explicit.lower().startswith(("http://", "https://")):
            return None
        return explicit
    flag = (os.environ.get(ENV_SERVER_USE_ENV_PROXY) or "").strip().lower()
    if flag not in {"1", "true", "yes", "on"}:
        return None
    if not host or host in local_hosts:
        return None

    def _env(*names: str) -> str:
        for name in names:
            value = (os.environ.get(name) or "").strip()
            if value:
                return value
        return ""

    no_proxy = _env("NO_PROXY", "no_proxy")
    for raw in no_proxy.replace(",", " ").split():
        entry = raw.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return None
        entry = entry.split("://")[-1].split("/")[0]
        if entry.startswith("["):
            entry = entry[1:].split("]")[0]
        elif entry.count(":") == 1:
            entry = entry.split(":")[0]
        if entry.startswith("*."):
            entry = entry[2:]
        entry = entry.lstrip(".").rstrip(".")
        if entry and (host == entry or host.endswith("." + entry)):
            return None

    if scheme == "https":
        candidate = _env("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy")
    else:
        candidate = _env("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    if not candidate.lower().startswith(("http://", "https://")):
        return None
    return candidate


class ServerError(RuntimeError):
    """上游返回非 2xx（或响应不是预期形状）。"""

    def __init__(
        self,
        status_code: int,
        code: Any,
        message: str,
        *,
        body: Any = None,
        method: str = "",
        path: str = "",
    ):
        self.status_code = status_code
        self.code = code
        self.body = body
        self.method = method
        self.path = path
        super().__init__(f"HTTP {status_code} {method} {path}: {message}")

    @property
    def retryable(self) -> bool:
        """5xx / 429 可以整体重试；4xx 是"请求本身不对"，重试也没用。"""
        return self.status_code >= 500 or self.status_code == 429

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status_code,
            "code": self.code,
            "message": str(self),
            "method": self.method,
            "path": self.path,
            "retryable": self.retryable,
        }


def _as_list(payload: Any, *, what: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("items", "data", "list", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    raise ServerError(200, "UNEXPECTED_SHAPE", f"{what} 返回形状无法识别: {type(payload).__name__}")


class ServerClient:
    """最小封装：一个 base_url + 一份 JWT + 一条可注入 transport。"""

    def __init__(
        self,
        server: ServerConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ):
        if not server.configured:
            raise ValueError("ServerClient 需要已配置的 server.url")
        self.server = server
        # 2026-12-27 23:36：Windows 上 localhost 会先尝试 ::1 再回退 127.0.0.1（实测每次请求 ~2.0s 延迟！）。
        # 配置里是 http://localhost:<端口> 时，传输层改用 127.0.0.1（只改 base_url 的 host，不改 server.url 的显示值）。
        # 上传（每文件/每原文/每译文/字体都是独立请求）与 pull 快照都受益；与 OnlineProvider 的 _transport_url 同款处理。
        base_url = (server.url or "") + server.api_prefix
        transport_base_url = base_url
        for scheme in ("http://", "https://"):
            if base_url.startswith(scheme + "localhost:"):
                transport_base_url = scheme + "127.0.0.1:" + base_url[len(scheme + "localhost:"):]
                break
        # 测试注入 transport（MockTransport）时**绝不**碰代理，否则 httpx 会绕开 mock。
        proxy = _resolve_server_proxy(base_url) if transport is None else None
        client_kwargs: dict[str, Any] = {
            "base_url": transport_base_url,
            "timeout": httpx.Timeout(server.timeout_s or DEFAULT_TIMEOUT_S),
            "follow_redirects": False,
            # 只打配置里的那一个上游，不跟随系统代理环境变量（除非显式开启，见上）
            "trust_env": False,
            "transport": transport,
        }
        if proxy:
            client_kwargs["proxy"] = proxy
        self._client = httpx.Client(
            **client_kwargs,
        )

    # -- 生命周期 ----------------------------------------------------------
    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "ServerClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- 底层 --------------------------------------------------------------
    def _headers(self, import_session: str | None) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.server.token:
            headers["Authorization"] = f"Bearer {self.server.token}"
        if import_session:
            headers[IMPORT_HEADER] = import_session
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        files: Any = None,
        data: Any = None,
        params: Any = None,
        import_session: str | None = None,
    ) -> Any:
        url = "/" + path.lstrip("/")
        try:
            response = self._client.request(
                method,
                url,
                json=json,
                files=files,
                data=data,
                params=params,
                headers=self._headers(import_session),
            )
        except httpx.TimeoutException as exc:
            raise ServerError(0, "TIMEOUT", f"上游超时: {exc}", method=method, path=url) from exc
        except httpx.HTTPError as exc:
            raise ServerError(0, "UNREACHABLE", f"上游不可达: {exc}", method=method, path=url) from exc

        if response.status_code < 200 or response.status_code >= 300:
            try:
                body: Any = response.json()
            except ValueError:
                body = response.text[:500]
            code = body.get("code") if isinstance(body, dict) else None
            message = body.get("message") if isinstance(body, dict) else str(body)
            raise ServerError(
                response.status_code,
                code,
                str(message or response.reason_phrase),
                body=body,
                method=method,
                path=url,
            )
        if response.status_code == 204 or not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            return {"raw": response.text}

    # -- 认证 / 会话（task-188）：与网页登录同一套接口 ----------------------
    def get_captcha(self) -> dict[str, Any]:
        payload = self._request("POST", "/v1/captchas", json={})
        return payload if isinstance(payload, dict) else {}

    def login(self, *, email: str, password: str, captcha_info: str, captcha: str) -> dict[str, Any]:
        payload = self._request(
            "POST",
            "/v1/user/token",
            json={
                "email": email,
                "password": password,
                "captcha_info": captcha_info,
                "captcha": captcha,
            },
        )
        return payload if isinstance(payload, dict) else {}

    def user_info(self) -> dict[str, Any]:
        payload = self._request("GET", "/v1/user/info")
        if isinstance(payload, dict) and isinstance(payload.get("user"), dict):
            payload = payload["user"]
        return payload if isinstance(payload, dict) else {}

    # -- 上传策略（与网页上传 `upload_guard.py` 同口径的生效值）---------------
    def get_team_storage_prefs(self, team_id: str) -> dict[str, Any]:
        """`GET /v1/teams/<tid>/storage-prefs`：三项上限 + 授权生效值（建壳前预检用）。"""
        payload = self._request("GET", f"/v1/teams/{team_id}/storage-prefs")
        return payload if isinstance(payload, dict) else {}

    def get_project_upload_policy(self, project_id: str) -> dict[str, Any]:
        """`GET /v1/projects/<pid>/upload-policy`：生效上限 + 当前已用页数/体积。"""
        payload = self._request("GET", f"/v1/projects/{project_id}/upload-policy")
        return payload if isinstance(payload, dict) else {}

    # -- 阶段 0：团队 / 项目集（向导缺省值）--------------------------------
    def list_teams(self) -> list[dict[str, Any]]:
        return _as_list(self._request("GET", "/v1/user/teams"), what="团队列表")

    def list_project_sets(self, team_id: str) -> list[dict[str, Any]]:
        return _as_list(
            self._request("GET", f"/v1/teams/{team_id}/project-sets"), what="项目集列表"
        )

    # -- 阶段 1：导入会话 --------------------------------------------------
    def create_import_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/v1/import/sessions", json=payload)

    def get_session_by_upid(self, upid: str) -> dict[str, Any]:
        return self._request("GET", "/v1/import/sessions", params={"upid": upid})

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/import/sessions/{session_id}")

    def seal_session(self, session_id: str) -> dict[str, Any]:
        return self._request("POST", f"/v1/import/sessions/{session_id}/seal")

    # -- 阶段 2：目标语言 --------------------------------------------------
    def list_targets(self, project_id: str) -> list[dict[str, Any]]:
        return _as_list(
            self._request("GET", f"/v1/projects/{project_id}/targets"), what="目标语言列表"
        )

    # -- 阶段 3：文件 ------------------------------------------------------
    def upload_file(
        self,
        project_id: str,
        *,
        name: str,
        content: bytes,
        content_type: str,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """上传一页图片。

        ``session_id=None`` → 不带 `X-MoeFlow-Import`，走「封存后的普通写接口」
        （task-69 已绑定项目的图片增量同步用）；建壳/整包上传仍必须传 session。
        """
        payload = self._request(
            "POST",
            f"/v1/projects/{project_id}/files",
            files={"file": (name, content, content_type)},
            import_session=session_id,
        )
        if isinstance(payload, dict) and isinstance(payload.get("file"), dict):
            payload = payload["file"]
        return payload if isinstance(payload, dict) else {}

    def delete_file(self, file_id: str) -> None:
        """`DELETE /v1/files/<fid>`：删除线上页面（task-69 图片增量同步用；服务端级联删源/译文/章节锚点）。"""
        self._request("DELETE", f"/v1/files/{file_id}")

    # -- 阶段 4：章节 ------------------------------------------------------
    def create_chapter(
        self,
        project_id: str,
        *,
        start_file_id: str,
        chapter_type: int = 0,
        name: str | None = None,
        session_id: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"start_file_id": start_file_id, "type": chapter_type}
        if name:
            body["name"] = name
        payload = self._request(
            "POST", f"/v1/projects/{project_id}/chapters", json=body, import_session=session_id
        )
        if isinstance(payload, dict) and isinstance(payload.get("chapter"), dict):
            payload = payload["chapter"]
        return payload if isinstance(payload, dict) else {}

    def list_chapters(self, project_id: str) -> list[dict[str, Any]]:
        return _as_list(
            self._request("GET", f"/v1/projects/{project_id}/chapters"), what="章节列表"
        )

    # -- 阶段 5：原文 / 框 -------------------------------------------------
    def create_source(
        self,
        file_id: str,
        *,
        content: str,
        x: float,
        y: float,
        position_type: int,
        session_id: str,
    ) -> dict[str, Any]:
        payload = self._request(
            "POST",
            f"/v1/files/{file_id}/sources",
            json={"content": content, "x": x, "y": y, "position_type": position_type},
            import_session=session_id,
        )
        return payload if isinstance(payload, dict) else {}

    def update_source_vertices(
        self, source_id: str, *, vertices: list[float], session_id: str
    ) -> dict[str, Any]:
        """`vertices` 只能走 PUT：`CreateImageSourceSchema` **不暴露**该字段（已核实）。"""
        payload = self._request(
            "PUT",
            f"/v1/sources/{source_id}",
            json={"vertices": [float(v) for v in vertices]},
            import_session=session_id,
        )
        return payload if isinstance(payload, dict) else {}

    def list_file_sources(self, file_id: str, *, target_id: str) -> list[dict[str, Any]]:
        """按目标语言读某页原文（服务器此接口**必须**带 target_id；`paging=false` 取全量）。"""
        return _as_list(
            self._request(
                "GET",
                f"/v1/files/{file_id}/sources",
                params={"target_id": target_id, "paging": "false"},
            ),
            what="原文列表",
        )

    def list_file_source_skeleton(self, file_id: str) -> list[dict[str, Any]]:
        """`GET /v1/files/<fid>/sources?include_empty_content=true`（**不带** target_id）。

        返回某页**全部**原文骨架（含空内容原文，按 rank 升序）。导入重试/幂等重放时
        用它列干净远端半成品，再逐条删除；旧服务端若只支持带 target_id 的列表接口，
        调用方回退到 `list_file_sources`（会漏空内容原文，与旧行为一致）。
        """
        return _as_list(
            self._request(
                "GET",
                f"/v1/files/{file_id}/sources",
                params={"include_empty_content": "true"},
            ),
            what="原文骨架",
        )

    def delete_source(self, source_id: str, *, session_id: str) -> None:
        self._request("DELETE", f"/v1/sources/{source_id}", import_session=session_id)

    def create_sources_batch(
        self, file_id: str, *, sources: list[dict[str, Any]], session_id: str
    ) -> dict[str, Any]:
        """`POST /v1/files/<fid>/sources:batch`：一次 1~500 条原文（含 `rank` / `vertices`）。

        全成功或全回滚；响应 `{"created": N, "sources": [{"id", "rank"}...], "errors": []}`
        与请求**同序**。**非幂等**：请求超时后重试可能重复建框，所以编排器在重试前
        先用骨架清理该页（见 `orchestrator._stage_sources`）。
        """
        payload = self._request(
            "POST",
            f"/v1/files/{file_id}/sources:batch",
            json={"sources": sources},
            import_session=session_id,
        )
        return payload if isinstance(payload, dict) else {}

    # -- 阶段 7：译文 ------------------------------------------------------
    def create_translation(
        self, source_id: str, *, content: str, target_id: str, session_id: str
    ) -> dict[str, Any]:
        payload = self._request(
            "POST",
            f"/v1/sources/{source_id}/translations",
            json={"content": content, "target_id": target_id},
            import_session=session_id,
        )
        return payload if isinstance(payload, dict) else {}

    def create_translations_batch(
        self,
        file_id: str,
        *,
        target_id: str,
        translations: list[dict[str, Any]],
        session_id: str,
    ) -> dict[str, Any]:
        """`POST /v1/files/<fid>/translations:batch`：一次 1~500 条译文（按自然键 upsert）。

        `proofread_content` / `selected` **缺省 = 不修改**（传 `""` / `False` 才是清空）；
        响应 `{"translations": [{"source_id", "id", "action"}...]}` 与请求同序，
        `action` ∈ created / updated / deleted / skipped（空内容无既有译文 → skipped，`id=None`）。
        幂等：超时后重试同一份数据不会重复建行。
        """
        payload = self._request(
            "POST",
            f"/v1/files/{file_id}/translations:batch",
            json={"target_id": target_id, "translations": translations},
            import_session=session_id,
        )
        return payload if isinstance(payload, dict) else {}

    # -- 阶段 8：字体（task-286）--------------------------------------------
    # 团队字体库按「归一化名字」upsert，团队方案/项目字体选择/原文字体清单都是
    # 独立接口（不带 X-MoeFlow-Import：导入会话只约束 files/chapters/sources/translations）。
    def import_team_fonts(
        self, team_id: str, fonts: list[dict[str, Any]], *, project_set_id: str | None = None
    ) -> dict[str, Any]:
        """`POST /v1/teams/<tid>/fonts`（`{"fonts": [...]}` 批量导入 = 幂等 upsert）。

        带 ``project_set_id`` 时走项目集入口：同时导入团队全量库并**自动勾选**进该项目集
        （需求 12）——这样项目集字体池里能立刻看到项目用到的字体。
        """
        if project_set_id:
            path = f"/v1/teams/{team_id}/project-sets/{project_set_id}/fonts"
        else:
            path = f"/v1/teams/{team_id}/fonts"
        payload = self._request("POST", path, json={"fonts": fonts})
        return payload if isinstance(payload, dict) else {}

    def set_font_kana_pair(
        self, team_id: str, font_id: str, *, kanji_family_key: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """`PUT /v1/teams/<tid>/fonts/<id>/kana-pair`：假名 family → 配套汉字 family。"""
        body: dict[str, Any] = {"kanji_family_key": kanji_family_key}
        for key in ("weight_map", "note"):
            if isinstance(payload, dict) and key in payload:
                body[key] = payload[key]
        response = self._request("PUT", f"/v1/teams/{team_id}/fonts/{font_id}/kana-pair", json=body)
        return response if isinstance(response, dict) else {}

    def list_font_schemes(
        self,
        team_id: str,
        *,
        project_set_id: str | None = None,
        page: int = 1,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """`GET .../font-schemes`（分页包在 data 里）→ 方案列表（不带 rules）。"""
        path = (
            f"/v1/teams/{team_id}/project-sets/{project_set_id}/font-schemes"
            if project_set_id
            else f"/v1/teams/{team_id}/font-schemes"
        )
        return _as_list(
            self._request("GET", path, params={"page": page, "limit": limit}),
            what="字体替换方案列表",
        )

    def get_font_scheme(
        self, team_id: str, scheme_id: str, *, project_set_id: str | None = None
    ) -> dict[str, Any]:
        """`GET .../font-schemes/<id>` → `{"scheme": {...含 rules...}}` 里的 scheme。"""
        path = (
            f"/v1/teams/{team_id}/project-sets/{project_set_id}/font-schemes/{scheme_id}"
            if project_set_id
            else f"/v1/teams/{team_id}/font-schemes/{scheme_id}"
        )
        payload = self._request("GET", path)
        scheme = payload.get("scheme") if isinstance(payload, dict) else None
        return scheme if isinstance(scheme, dict) else {}

    def create_font_scheme(
        self, team_id: str, body: dict[str, Any], *, project_set_id: str | None = None
    ) -> dict[str, Any]:
        path = (
            f"/v1/teams/{team_id}/project-sets/{project_set_id}/font-schemes"
            if project_set_id
            else f"/v1/teams/{team_id}/font-schemes"
        )
        payload = self._request("POST", path, json=body)
        return payload if isinstance(payload, dict) else {}

    def update_font_scheme(
        self, team_id: str, scheme_id: str, body: dict[str, Any], *, project_set_id: str | None = None
    ) -> dict[str, Any]:
        path = (
            f"/v1/teams/{team_id}/project-sets/{project_set_id}/font-schemes/{scheme_id}"
            if project_set_id
            else f"/v1/teams/{team_id}/font-schemes/{scheme_id}"
        )
        payload = self._request("PUT", path, json=body)
        return payload if isinstance(payload, dict) else {}

    def set_default_font_scheme(
        self, team_id: str, scheme_id: str, *, project_set_id: str | None = None
    ) -> dict[str, Any]:
        path = (
            f"/v1/teams/{team_id}/project-sets/{project_set_id}/font-schemes/{scheme_id}:set-default"
            if project_set_id
            else f"/v1/teams/{team_id}/font-schemes/{scheme_id}:set-default"
        )
        payload = self._request("POST", path, json={})
        return payload if isinstance(payload, dict) else {}

    def list_project_typeset_fonts(self, project_id: str, *, target_id: str) -> dict[str, Any]:
        """`GET /v1/projects/<pid>/typeset-fonts?target_id=` → `{items: [...]}`（只含已保存行）。"""
        payload = self._request(
            "GET", f"/v1/projects/{project_id}/typeset-fonts", params={"target_id": target_id}
        )
        return payload if isinstance(payload, dict) else {}

    def put_project_typeset_fonts(
        self, project_id: str, *, target_id: str, items: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """`PUT /v1/projects/<pid>/typeset-fonts`：按 (source,target) upsert 逐框字体选择。"""
        payload = self._request(
            "PUT",
            f"/v1/projects/{project_id}/typeset-fonts",
            json={"target_id": target_id, "items": items},
        )
        return payload if isinstance(payload, dict) else {}

    def attach_project_fonts(self, project_id: str, fonts: list[dict[str, Any]]) -> dict[str, Any]:
        """`POST /v1/projects/<pid>/fonts:attach`：幂等写入「项目原文字体清单」。"""
        payload = self._request("POST", f"/v1/projects/{project_id}/fonts:attach", json={"fonts": fonts})
        return payload if isinstance(payload, dict) else {}

    # -- 阶段 9/回滚 -------------------------------------------------------
    def rollback_project(
        self,
        project_id: str,
        *,
        dry_run: bool,
        plan_hash: str | None = None,
        confirm_token: str | None = None,
        acknowledge_exported: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"dry_run": bool(dry_run), "acknowledge_exported": bool(acknowledge_exported)}
        if plan_hash:
            body["plan_hash"] = plan_hash
        if confirm_token:
            body["confirm_token"] = confirm_token
        return self._request("POST", f"/v1/projects/{project_id}/import:rollback", json=body)

    def get_project(self, project_id: str) -> dict[str, Any]:
        return self._request("GET", f"/v1/projects/{project_id}")

    # -- 手动修改即时上推（task-291）----------------------------------------
    # 都是普通线上写接口（不带 X-MoeFlow-Import：seal 后也允许改；服务端按项目成员权限校验）。
    def edit_source(
        self,
        source_id: str,
        *,
        content: str | None = None,
        x: float | None = None,
        y: float | None = None,
        position_type: int | None = None,
        vertices: list[float] | None = None,
    ) -> dict[str, Any]:
        """`PUT /v1/sources/<sid>`：改原文内容 / 坐标 / 框内外 / 顶点（只带传了的字段）。"""
        body: dict[str, Any] = {}
        if content is not None:
            body["content"] = content
        if x is not None:
            body["x"] = float(x)
        if y is not None:
            body["y"] = float(y)
        if position_type is not None:
            body["position_type"] = int(position_type)
        if vertices is not None:
            body["vertices"] = [float(v) for v in vertices]
        payload = self._request("PUT", f"/v1/sources/{source_id}", json=body)
        return payload if isinstance(payload, dict) else {}

    def edit_translation(
        self,
        translation_id: str,
        *,
        content: str | None = None,
        proofread_content: str | None = None,
        selected: bool | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """`PUT /v1/translations/<tlid>`：改译文 / 校对内容 / 选定（部分更新）。

        ``session_id`` 仅整包上传的兼容回退路径会传：带上 `X-MoeFlow-Import` 后，
        服务端才会在写后重算该页 `guard_hash`（否则第二次写该页会 10305 冲突，
        回滚也会被 DIRTY_PAGE 拦住）。封存后的手动修改不传，行为不变。
        """
        body: dict[str, Any] = {}
        if content is not None:
            body["content"] = content
        if proofread_content is not None:
            body["proofread_content"] = proofread_content
        if selected is not None:
            body["selected"] = bool(selected)
        payload = self._request(
            "PUT",
            f"/v1/translations/{translation_id}",
            json=body,
            import_session=session_id,
        )
        return payload if isinstance(payload, dict) else {}

    def edit_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        intro: str | None = None,
        source_language: str | None = None,
    ) -> dict[str, Any]:
        """`PUT /v1/projects/<sid>`：改项目名 / 简介 / 源语言。"""
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if intro is not None:
            body["intro"] = intro
        if source_language is not None:
            body["source_language"] = source_language
        payload = self._request("PUT", f"/v1/projects/{project_id}", json=body)
        return payload if isinstance(payload, dict) else {}

    def create_target(self, project_id: str, *, language: str) -> dict[str, Any]:
        """`POST /v1/projects/<sid>/targets`：新增目标语言（`{language}`）。"""
        payload = self._request("POST", f"/v1/projects/{project_id}/targets", json={"language": language})
        return payload if isinstance(payload, dict) else {}

    def update_team_font(self, team_id: str, font_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """`PUT /v1/teams/<tid>/fonts/<fid>`：手动改字体元信息（名字/别名/分类…；taxonomy=5 由服务端联动 script_scope）。"""
        payload = self._request("PUT", f"/v1/teams/{team_id}/fonts/{font_id}", json=body)
        return payload if isinstance(payload, dict) else {}

    def rank_source(self, source_id: str, *, next_source_id: str) -> dict[str, Any]:
        """`PUT /v1/sources/<sid>/rank`：调整原文顺序（next_source_id='end' 或目标 source 的服务端 id）。"""
        payload = self._request(
            "PUT", f"/v1/sources/{source_id}/rank", json={"next_source_id": next_source_id}
        )
        return payload if isinstance(payload, dict) else {}

    # -- 术语库（task-46）：线上 A/B/C + 候选 D 接口 ---------------------------------
    # 契约：`POST /v1/...` 返回 `{message, ...}`；除特别说明外列表接口返回 JSON 数组。
    # 错误：`ServerError(status, code, message, body)`（线上数值 code 如 7003/7009/7012/7016）。

    def create_project_set(self, team_id: str, name: str) -> dict[str, Any]:
        """`POST /v1/teams/<tid>/project-sets`：新建线上项目集（术语映射 `create_if_missing` 用）。"""
        payload = self._request(
            "POST", f"/v1/teams/{team_id}/project-sets", json={"name": name}
        )
        return payload if isinstance(payload, dict) else {}

    # -- A1–A9 项目术语集 / 条目 ---------------------------------------------------
    def list_term_sets(self, project_id: str, *, target_language: str | None = None) -> list[dict[str, Any]]:
        params = {"target_language": target_language} if target_language else None
        return _as_list(
            self._request("GET", f"/v1/projects/{project_id}/term-sets", params=params),
            what="项目术语集列表",
        )

    def create_term_set(self, project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        payload = self._request("POST", f"/v1/projects/{project_id}/term-sets", json=body)
        return payload if isinstance(payload, dict) else {}

    def update_term_set(self, project_id: str, term_set_id: str, body: dict[str, Any]) -> dict[str, Any]:
        payload = self._request(
            "PUT", f"/v1/projects/{project_id}/term-sets/{term_set_id}", json=body
        )
        return payload if isinstance(payload, dict) else {}

    def delete_term_set(self, project_id: str, term_set_id: str) -> dict[str, Any]:
        payload = self._request(
            "DELETE", f"/v1/projects/{project_id}/term-sets/{term_set_id}"
        )
        return payload if isinstance(payload, dict) else {}

    def list_term_entries(
        self,
        project_id: str,
        term_set_id: str,
        *,
        q: str | None = None,
        enabled: bool | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if q:
            params["q"] = q
        if enabled is not None:
            params["enabled"] = "true" if enabled else "false"
        return _as_list(
            self._request(
                "GET",
                f"/v1/projects/{project_id}/term-sets/{term_set_id}/terms",
                params=params or None,
            ),
            what="术语条目列表",
        )

    def replace_term_entries(
        self, project_id: str, term_set_id: str, terms: list[dict[str, Any]]
    ) -> dict[str, Any]:
        payload = self._request(
            "PUT",
            f"/v1/projects/{project_id}/term-sets/{term_set_id}/terms:batch",
            json={"terms": terms},
        )
        return payload if isinstance(payload, dict) else {}

    def list_glossary(self, project_id: str, target: str) -> dict[str, Any]:
        payload = self._request(
            "GET", f"/v1/projects/{project_id}/glossary", params={"target": target}
        )
        return payload if isinstance(payload, dict) else {}

    def get_term_selections(self, project_id: str, *, target: str) -> dict[str, Any]:
        """B2：当前 target 的显式引用 id（线上 id）。"""
        payload = self._request(
            "GET", f"/v1/projects/{project_id}/term-selections", params={"target": target}
        )
        return payload if isinstance(payload, dict) else {}

    def replace_term_selections(
        self, project_id: str, target: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """B3：按 target 整体替换显式引用（body 两个 key 均必填）。"""
        payload = self._request(
            "PUT",
            f"/v1/projects/{project_id}/term-selections",
            params={"target": target},
            json=body,
        )
        return payload if isinstance(payload, dict) else {}

    # -- C1–C7 项目集术语库 --------------------------------------------------------
    def list_project_set_term_sets(
        self, team_id: str, project_set_id: str, *, target_language: str | None = None
    ) -> list[dict[str, Any]]:
        params = {"target_language": target_language} if target_language else None
        return _as_list(
            self._request(
                "GET",
                f"/v1/teams/{team_id}/project-sets/{project_set_id}/term-sets",
                params=params,
            ),
            what="项目集已同步术语集列表",
        )

    def set_term_set_inherit(
        self, team_id: str, project_set_id: str, term_set_id: str, inherit: bool
    ) -> dict[str, Any]:
        payload = self._request(
            "PUT",
            f"/v1/teams/{team_id}/project-sets/{project_set_id}/term-sets/{term_set_id}/inherit",
            json={"inherit_to_all_projects": bool(inherit)},
        )
        return payload if isinstance(payload, dict) else {}

    def list_term_schemes(
        self, team_id: str, project_set_id: str, *, target_language: str | None = None
    ) -> list[dict[str, Any]]:
        params = {"target_language": target_language} if target_language else None
        return _as_list(
            self._request(
                "GET",
                f"/v1/teams/{team_id}/project-sets/{project_set_id}/term-schemes",
                params=params,
            ),
            what="术语方案列表",
        )

    def create_term_scheme(
        self, team_id: str, project_set_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        payload = self._request(
            "POST",
            f"/v1/teams/{team_id}/project-sets/{project_set_id}/term-schemes",
            json=body,
        )
        return payload if isinstance(payload, dict) else {}

    def get_term_scheme(
        self, team_id: str, project_set_id: str, scheme_id: str
    ) -> dict[str, Any]:
        payload = self._request(
            "GET",
            f"/v1/teams/{team_id}/project-sets/{project_set_id}/term-schemes/{scheme_id}",
        )
        return payload if isinstance(payload, dict) else {}

    def update_term_scheme(
        self, team_id: str, project_set_id: str, scheme_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        payload = self._request(
            "PUT",
            f"/v1/teams/{team_id}/project-sets/{project_set_id}/term-schemes/{scheme_id}",
            json=body,
        )
        return payload if isinstance(payload, dict) else {}

    def delete_term_scheme(self, team_id: str, project_set_id: str, scheme_id: str) -> dict[str, Any]:
        payload = self._request(
            "DELETE",
            f"/v1/teams/{team_id}/project-sets/{project_set_id}/term-schemes/{scheme_id}",
        )
        return payload if isinstance(payload, dict) else {}

    # -- D1–D8 候选（线上术语库 v2；旧服务器 404/405 时由调用方降级） ------------------
    def list_term_proposals(
        self, project_id: str, *, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        payload = self._request(
            "GET", f"/v1/projects/{project_id}/term-proposals", params=params
        )
        return payload if isinstance(payload, dict) else {}

    def ingest_term_proposals(self, project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        payload = self._request(
            "POST", f"/v1/projects/{project_id}/term-proposals:ingest", json=body
        )
        return payload if isinstance(payload, dict) else {}

    def update_term_proposal(
        self, project_id: str, proposal_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        payload = self._request(
            "PUT", f"/v1/projects/{project_id}/term-proposals/{proposal_id}", json=body
        )
        return payload if isinstance(payload, dict) else {}

    def accept_term_proposal(
        self, project_id: str, proposal_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        payload = self._request(
            "POST",
            f"/v1/projects/{project_id}/term-proposals/{proposal_id}:accept",
            json=body,
        )
        return payload if isinstance(payload, dict) else {}

    def reject_term_proposal(
        self, project_id: str, proposal_id: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        payload = self._request(
            "POST",
            f"/v1/projects/{project_id}/term-proposals/{proposal_id}:reject",
            json=body or {},
        )
        return payload if isinstance(payload, dict) else {}
