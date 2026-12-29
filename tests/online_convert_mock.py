# -*- coding: utf-8 -*-
"""task-298：线上项目转换/上传 数据完整性测试用的共享 mock（可编程状态 → httpx.MockTransport）。

同时服务两类测试：
1) 「线上项目 → 本地项目」转换：FakeMoeFlowServer2 模拟线上后端读接口（团队字体库、font-schemes、
   typeset-fonts、chapters、多目标 sources/translations、images）。
2) 「本地项目 → 上传」：转换出来的本地项目再上传到同一个假服务端（走 UploadOrchestrator 的真实阶段），
   断言校对内容/选定、全部章节、字体身份/方案/typeset/原文字体清单都到服务端，且字段一致。
"""
from __future__ import annotations

import hashlib
import io
import json
import re
from typing import Any

import httpx

from font_fake_server import FontFakeMixin

API = "/local/v1"
TEAM = "team-1"
PSET = "pset-1"


def png_bytes(color: tuple[int, int, int] = (30, 120, 200), size: int = 24) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (size, size), color).save(buf, format="PNG")
    return buf.getvalue()


class FakeOnlineWorld(FontFakeMixin):
    """内存假线上服务器：保留 FontFakeMixin 的字体接口，另加 project/target/file/source/chapter/translation。

    用于 httpx.MockTransport：``transport=httpx.MockTransport(world.handle)``。
    """

    def __init__(self, *, token: str = "test-token") -> None:
        super().__init__()
        self.token = token
        self.projects: dict[str, dict[str, Any]] = {}
        self.targets: dict[str, list[dict[str, Any]]] = {}
        self.files: dict[str, dict[str, Any]] = {}
        self.sources: dict[str, dict[str, Any]] = {}
        self.chapters: dict[str, list[dict[str, Any]]] = {}
        self.translations: dict[tuple[str, str, str], dict[str, Any]] = {}  # (source, target, user) → rec
        self.images: dict[str, bytes] = {}  # url path → png
        self.requests: list[httpx.Request] = []
        self.sessions: dict[str, dict[str, Any]] = {}
        self._file_sources: dict[str, list[str]] = {}
        self._counter = 0
        self.attach(self)  # FontFakeMixin._base → 本世界（写接口用 _base.projects/sources）
        self.transport = httpx.MockTransport(self.handle)

    # ------------------------------------------------------------------
    def _next(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter:05d}"

    # ------------------------------------------------------------------
    # 造数
    # ------------------------------------------------------------------
    def add_project(self, *, pid: str, name: str, source_language: str = "ja", target_languages: list[tuple[str, str]] = (), intro: str = "", team: str = TEAM, pset: str = PSET) -> dict[str, Any]:
        proj = {"id": pid, "name": name, "intro": intro, "source_language": {"code": source_language},
                "team": {"id": team, "name": "Default Team"}, "project_set": {"id": pset, "name": "default"}, "status": 0}
        self.projects[pid] = proj
        self.targets[pid] = [{"id": tid, "language": {"code": lang}} for tid, lang in target_languages]
        proj["targets"] = self.targets[pid]  # FontFakeMixin._typeset 读 project["targets"]
        self.chapters[pid] = []
        return proj

    def add_file(self, *, project_id: str, name: str, url: str | None = None, fid: str | None = None, color: tuple[int, int, int] = (30, 120, 200), ftype: int = 2) -> dict[str, Any]:
        fid = fid or self._next("file")
        path = url or f"/storage/{fid}.png"
        self.images[path] = png_bytes(color)
        rec = {"id": fid, "project_id": project_id, "name": name, "type": ftype, "url": path, "parent_id": ""}
        self.files[fid] = rec
        return rec

    def add_source(self, *, file_id: str, sid: str | None = None, content: str = "", x: float = 0.1, y: float = 0.2,
                   vertices: list[float] | None = None, position_type: int = 1, machine: bool = False, blank: bool | None = None) -> dict[str, Any]:
        sid = sid or self._next("os")
        rec = {"id": sid, "file_id": file_id, "content": content, "x": x, "y": y,
               "vertices": vertices if vertices is not None else [0.1, 0.2, 0.5, 0.2, 0.5, 0.5, 0.1, 0.5],
               "position_type": position_type, "machine": machine, "blank": bool(blank) if blank is not None else (content.strip() == "")}
        if not hasattr(self, "_file_sources"):
            self._file_sources = {}
        self.sources[sid] = rec
        self._file_sources.setdefault(file_id, []).append(sid)
        return rec

    def add_chapter(self, *, project_id: str, start_file_id: str, chapter_type: int, seq: int, custom_name: str = "", display_name: str | None = None, cid: str | None = None) -> dict[str, Any]:
        cid = cid or self._next("oc")
        rec = {"id": cid, "project_id": project_id, "start_file_id": start_file_id, "type": chapter_type, "seq": seq,
               "custom_name": custom_name, "display_name": display_name if display_name is not None else (custom_name or self._auto_display(chapter_type, seq))}
        self.chapters[project_id].append(rec)
        return rec

    @staticmethod
    def _auto_display(chapter_type: int, seq: int) -> str:
        return {1: "番外", 2: "封面", 3: "目录", 4: "序章", 5: "尾页", 6: "后记", 7: "其他"}.get(chapter_type, f"第{seq}话" if chapter_type == 0 else "")

    def add_translation(self, *, source_id: str, target_id: str, user: str = "me", content: str = "", proofread_content: str = "", selected: bool = False, tid: str | None = None) -> dict[str, Any]:
        tid = tid or self._next("otr")
        rec = {"id": tid, "source_id": source_id, "target_id": target_id, "user": user, "content": content, "proofread_content": proofread_content, "selected": selected}
        self.translations[(source_id, target_id, user)] = rec
        return rec

    def add_team_font(self, *, font_id: str, kind: int, family: str, family_key: str, weight_key: str = "R", weights: list[str] | None = None,
                      target_language: str = "", taxonomy: int = 0, kana_class: int = 0, script_scope: int = 0, italic: bool = False,
                      dsig: str = "", aliases: list[str] | None = None, family_ja: str = "", family_zh: str = "", team: str = TEAM, kana_pair: dict[str, Any] | None = None) -> dict[str, Any]:
        rec = {"id": font_id, "team": team, "kind": kind, "family": family, "family_key": family_key, "family_ja": family_ja, "family_zh": family_zh,
               "weight_key": weight_key, "weights": list(weights or [weight_key]), "target_language": target_language, "taxonomy": taxonomy,
               "kana_class": kana_class, "script_scope": script_scope, "italic": italic, "dsig": dsig, "aliases": list(aliases or []),
               "ps_names": [], "ps_keys": [], "style": "", "versions": [], "status": 1, "source": 2, "created_at": "", "updated_at": ""}
        if kana_pair:
            rec["kana_pair"] = kana_pair
        self.fonts[font_id] = rec
        return rec

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        method, path = request.method, request.url.path
        # 鉴权（可选：测试可关）
        if getattr(self, "require_auth", True) and request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"code": 3, "error": "AuthFailedError", "message": "未授权"})
        try:
            body: Any = json.loads(request.content.decode("utf-8")) if request.content else None
        except Exception:  # noqa: BLE001
            body = None
        self._body = body
        query = request.url.params
        # 字体相关 GET 由本类的只读存储实现（FontFakeMixin 的 GET 只是写接口的占位）；其余字体写接口
        # （贴图/更新）仍走 mixin（由 _typeset_get 等用自建路由，不上传测试的 PUT typeset 走 mixin）
        is_font_read = method == "GET" and (
            path.endswith("/fonts") or "/font-schemes" in path or path.endswith("/fonts:aggregate")
            or path.endswith("/typeset-fonts")
        )
        if not is_font_read:
            try:
                font_resp = super().handle(request)
            except TypeError:
                font_resp = None
            if font_resp is not None:
                return font_resp
        return self._handle_api(method, path, query, body, request)

    def _handle_api(self, method: str, path: str, query: Any, body: Any, request: httpx.Request) -> httpx.Response:
        # --- 用户/团队/项目集（上传会话预检/目的地用） ---
        if method == "GET" and path == "/v1/user":
            return httpx.Response(200, json={"id": "user-1", "name": "tester"})
        if method == "GET" and path == "/v1/user/teams":
            return httpx.Response(200, json=[{"id": TEAM, "name": "Default Team", "default": True}])
        if method == "GET" and re.match(r"^/v1/teams/[^/]+/project-sets$", path):
            return httpx.Response(200, json=[{"id": PSET, "name": "default", "default": True}])
        if method == "GET" and re.match(r"^/v1/teams/[^/]+/storage-prefs$", path):
            return httpx.Response(200, json={"effective_keep_files_on_finish": False, "can_upload_original": True, "can_keep_files": False, "upload_original_setting": False})
        if method == "GET" and re.match(r"^/v1/projects/[^/]+/upload-policy$", path):
            return httpx.Response(200, json={"ok": True, "known": True, "policy": {"max_pages": 5000, "max_total_kb": 1024 * 1024 * 1024, "max_avg_kb": 1024 * 1024, "max_files": 5000}})
        # --- 团队字体 / 方案 / 类型 字体 / 项目字体 ---
        if method == "GET" and re.match(r"^/v1/teams/[^/]+/fonts$", path):
            page = int(query.get("page") or 1)
            limit = int(query.get("limit") or 20)
            items = [r for r in self.fonts.values() if r.get("team") == TEAM]
            start = max(page - 1, 0) * limit
            return httpx.Response(200, json=items[start:start + limit])
        if method == "GET" and re.match(r"^/v1/teams/[^/]+/project-sets/[^/]+/fonts$", path):
            return httpx.Response(200, json=[r for r in self.fonts.values() if r.get("team") == TEAM])
        # --- 团队/项目集字体方案 GET ---
        if method == "GET" and re.match(r"^/v1/teams/([^/]+)/project-sets/([^/]+)/font-schemes$", path):
            pid_key = path.split("/")[-1]
            m = re.match(r"^/v1/teams/([^/]+)/project-sets/([^/]+)/font-schemes$", path)
            assert m is not None
            return self._scheme_list(m.group(1), m.group(2))
        if method == "GET" and re.match(r"^/v1/teams/([^/]+)/project-sets/([^/]+)/font-schemes/([^/]+)$", path):
            m = re.match(r"^/v1/teams/([^/]+)/project-sets/([^/]+)/font-schemes/([^/]+)$", path)
            assert m is not None
            return self._scheme_detail(m.group(1), m.group(2), m.group(3))
        if method == "GET" and re.match(r"^/v1/teams/([^/]+)/font-schemes$", path):
            m = re.match(r"^/v1/teams/([^/]+)/font-schemes$", path)
            assert m is not None
            return self._scheme_list(m.group(1), None)
        if method == "GET" and re.match(r"^/v1/teams/([^/]+)/font-schemes/([^/]+)$", path):
            m = re.match(r"^/v1/teams/([^/]+)/font-schemes/([^/]+)$", path)
            assert m is not None
            return self._scheme_detail(m.group(1), None, m.group(2))
        # --- 项目详情 / targets / files / sources / chapters / typeset / aggregate ---
        if method == "PUT" and re.match(r"^/v1/projects/[^/]+$", path):
            return httpx.Response(200, json={"id": path.split("/")[-1], **(self.projects.get(path.split("/")[-1]) or {})})
        m = re.match(r"^/v1/projects/([^/]+)$", path)
        if method == "GET" and m:
            p = self.projects.get(m.group(1))
            return httpx.Response(200, json=p) if p else httpx.Response(404, json={"code": 10201, "message": "项目不存在"})
        m = re.match(r"^/v1/projects/([^/]+)/targets$", path)
        if m:
            pid = m.group(1)
            if method == "GET":
                return httpx.Response(200, json=self.targets.get(pid, []))
            lang = (body or {}).get("language") or ""
            tid = self._next("target")
            self.targets.setdefault(pid, []).append({"id": tid, "language": {"code": lang}})
            return httpx.Response(201, json={"id": tid, "language": {"code": lang}})
        m = re.match(r"^/v1/projects/([^/]+)/files$", path)
        if m and method == "GET":
            pid = m.group(1)
            page = int(query.get("page") or 1)
            limit = int(query.get("limit") or 20)
            items = [{"id": f["id"], "name": f["name"], "type": f["type"], "url": f["url"], "parent_id": f.get("parent_id", "")} for f in self.files.values() if f["project_id"] == pid]
            start = max(page - 1, 0) * limit
            return httpx.Response(200, json=items[start:start + limit])
        m = re.match(r"^/v1/files/([^/]+)/sources$", path)
        if m and method == "GET":
            fid = m.group(1)
            tid = query.get("target_id")
            if not tid:
                return httpx.Response(400, json={"code": 10300, "message": "need target"})
            out = []
            for sid in getattr(self, "_file_sources", {}).get(fid, []):
                s = self.sources.get(sid)
                if s is None:
                    continue
                proj = self.files[fid]["project_id"]
                trs = [t for t in self.translations.values() if t["source_id"] == sid and t["target_id"] == tid]
                mine = next((t for t in trs if t["user"] == "me"), None)
                others = [t for t in trs if t["user"] != "me"]
                show_blank = str(query.get("include_empty_content") or "").lower() in ("true", "1")
                if s.get("blank") and not show_blank:
                    continue
                item = {k: s[k] for k in ("id", "content", "x", "y", "position_type", "machine")}
                item["vertices"] = list(s["vertices"])
                item["vertices_unit"] = 1 if s["vertices"] else 0
                item["my_translation"] = {k: v for k, v in mine.items() if k in ("id", "content", "proofread_content", "selected")} if mine else None
                item["translations"] = [
                    {"id": t["id"], "content": t.get("content", ""), "proofread_content": t.get("proofread_content", ""), "selected": bool(t.get("selected"))}
                    for t in others
                ]
                out.append(item)
            return httpx.Response(200, json=out)
        m = re.match(r"^/v1/projects/([^/]+)/chapters$", path)
        if m and method == "GET":
            pid = m.group(1)
            data = []
            for c in self.chapters.get(pid, []):
                sf = self.files.get(c["start_file_id"], {})
                data.append({"id": c["id"], "type": c["type"], "seq": c["seq"], "custom_name": c["custom_name"], "display_name": c["display_name"],
                             "start_file": {"id": sf.get("id"), "name": sf.get("name")}, "start_page_index": 0, "page_count": 1})
            return httpx.Response(200, json={"data": data})
        m = re.match(r"^/v1/projects/([^/]+)/typeset-fonts$", path)
        if m and method == "GET":
            return super()._typeset(request=None, project_id=m.group(1)) if False else self._typeset_get(m.group(1), query.get("target_id"))
        m = re.match(r"^/v1/projects/([^/]+)/fonts:aggregate$", path)
        if m and method == "GET":
            return self._aggregate(m.group(1))
        m = re.match(r"^/v1/projects/([^/]+)/fonts$", path)
        if m and method == "GET":
            return self._list_project_fonts(m.group(1))
        # 图片下载
        if method == "GET" and path in self.images:
            return httpx.Response(200, content=self.images[path], headers={"content-type": "image/png"})
        return httpx.Response(404, json={"code": 404, "error": "NotFound", "message": f"no route {method} {path}"})

    # --- schemes 存储 ---
    def _schemes_default(self) -> None:
        if not hasattr(self, "remote_schemes"):
            self.remote_schemes = {}  # id → scheme doc

    def add_remote_scheme(self, *, scheme_id: str, name: str, scope: str = "team", project_set: str | None = None,
                          strategy: dict[str, Any] | None = None, rules: list[Any] | None = None, is_default: bool = False,
                          target_language: str = "", description: str = "", origin: dict[str, Any] | None = None, status: int = 1) -> dict[str, Any]:
        self._schemes_default()
        doc = {"id": scheme_id, "team": TEAM, "project_set": project_set, "scope_kind": scope, "name": name, "slug": name,
               "description": description, "target_language": target_language, "status": status, "is_default": is_default,
               "default_strategy": "map_by_weight", "strategy": strategy or {}, "rules": rules or [], "scope": {}, "origin": origin or {},
               "version": 2, "stats": {}}
        self.remote_schemes[scheme_id] = doc
        return doc

    def _all_scheme_docs(self) -> dict[str, dict[str, Any]]:
        """合并「预置远端方案（add_remote_scheme）」与「上传写入的方案（FontFakeMixin.schemes）」→ 同一读取视图。"""
        self._schemes_default()
        merged: dict[str, dict[str, Any]] = dict(self.remote_schemes)
        for sid, doc in self.schemes.items():
            if sid not in merged:
                merged[sid] = {
                    "id": sid, "team": doc.get("team"), "project_set": doc.get("project_set"), "name": doc.get("name"),
                    "slug": doc.get("slug", ""), "description": doc.get("description", ""), "target_language": doc.get("target_language", ""),
                    "status": doc.get("status", 1), "is_default": doc.get("is_default", False), "default_strategy": doc.get("default_strategy", "map_by_weight"),
                    "strategy": doc.get("strategy", {}), "rules": doc.get("rules", []), "scope": doc.get("scope", {}), "origin": doc.get("origin", {}),
                    "version": doc.get("version", 1), "stats": doc.get("stats", {}),
                }
        return merged

    def _scheme_list(self, team: str, psid: str | None) -> httpx.Response:
        merged = self._all_scheme_docs()
        items = []
        for s in merged.values():
            if s.get("team") != team or s.get("project_set") != psid:
                continue
            view = {k: v for k, v in s.items() if k != "rules"}
            items.append(view)
        return httpx.Response(200, json=items)
        items = []
        for s in self.remote_schemes.values():
            if s["team"] != team:
                continue
            if s.get("project_set") != psid:
                continue
            view = {k: v for k, v in s.items() if k != "rules"}
            items.append(view)
        return httpx.Response(200, json=items)

    def _scheme_detail(self, team: str, psid: str | None, sid: str) -> httpx.Response:
        s = self._all_scheme_docs().get(sid)
        if s is None or s["team"] != team:
            return httpx.Response(404, json={"code": 11002, "message": "方案不存在"})
        return httpx.Response(200, json={"scheme": dict(s)})

    def _typeset_get(self, pid: str, target_id: str | None) -> httpx.Response:
        rows = [dict(v) for (p, _s, t), v in self.typeset.items() if p == pid and t == target_id]
        return httpx.Response(200, json={"items": rows})

    def _aggregate(self, pid: str) -> httpx.Response:
        if getattr(self, "aggregate_empty", True):
            return httpx.Response(200, json={"schema": "moeflow.font_aggregate", "version": 1, "empty": True, "count_supported": False, "family": {"families": [], "level": "family"}, "font": {"fonts": [], "level": "font", "summary": {"font_count": 0}}, "summary": {"font_count": 0, "by_taxonomy": {}}})
        fonts = getattr(self, "aggregate_fonts", []) or []
        return httpx.Response(200, json={"empty": False, "family": {"families": [{"family": f.get("family"), "weights": f.get("weights", ["R"])} for f in fonts]}, "font": {"fonts": fonts}, "summary": {"font_count": len(fonts)}})

    def _list_project_fonts(self, pid: str) -> httpx.Response:
        items = getattr(self, "project_font_list", {}).get(pid, [])
        return httpx.Response(200, json={"project": {"id": pid, "name": (self.projects.get(pid) or {}).get("name", "")}, "fonts": items, "summary": {"font_count": len(items)}})


def client_from_world(world: FakeOnlineWorld) -> httpx.Client:
    return httpx.Client(base_url="http://mock.local", transport=world.transport)
