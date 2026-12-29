# -*- coding: utf-8 -*-
"""task-46 同步测试用：内存版线上术语库（A/B/C + D 接口）+ httpx.MockTransport handler。

只实现术语同步器会调用的接口；形状按线上 v1 + D 契约。可注入失败（``fail_next``）与关闭 D 接口
（``d_enabled=False`` → 404）模拟旧服务器。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from moeflow_client.terms.normalize import dedupe_key_of, source_key_of


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm(text: str) -> str:
    return dedupe_key_of(text)


def _entry_api(source: str, target: str, **extra: Any) -> dict[str, Any]:
    data = {
        "id": extra.pop("id", None) or "te_fake",
        "term_set": extra.pop("term_set", None),
        "source": source,
        "source_key": source_key_of(source),
        "target": target,
        "note": extra.pop("note", "") or "",
        "enabled": extra.pop("enabled", True),
        "sort": extra.pop("sort", 0),
        "category": extra.pop("category", "concept"),
        "aliases": extra.pop("aliases", []) or [],
        "gender": extra.pop("gender", None),
        "formality": extra.pop("formality", None),
        "relations": extra.pop("relations", []) or [],
        "evidence": extra.pop("evidence", []) or [],
        "locked": bool(extra.pop("locked", False)),
        "origin": extra.pop("origin", "manual"),
        "create_time": _iso(),
        "edit_time": _iso(),
    }
    data.update(extra)
    return data


class FakeOnline:
    """一个团队（team-1）/ 项目集（ps-online）/ 项目（online-p1）的内存线上术语库。"""

    def __init__(self, *, d_enabled: bool = True) -> None:
        self.d_enabled = d_enabled
        self.sets: dict[str, dict[str, Any]] = {}
        self.entries: dict[str, list[dict[str, Any]]] = {}
        self.schemes: dict[str, dict[str, Any]] = {}
        self.proposals: dict[str, dict[str, Any]] = {}
        #: 显式引用（B2/B3）：{online_pid: {target: {"term_set_ids": [...], "term_scheme_ids": [...]}}}
        self.selections: dict[str, dict[str, dict[str, list[str]]]] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.fail_next: list[tuple[str, str, int, Any, str]] = []
        self.team_project_sets: dict[str, list[dict[str, Any]]] = {
            "team-1": [{"id": "ps-online", "name": "系列项目集"}]
        }
        self.project_team: dict[str, str] = {"online-p1": "team-1"}
        self.project_set_of: dict[str, str] = {"online-p1": "ps-online"}
        self._seq = 0

    # -- 内部 -----------------------------------------------------------------
    def _id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}{self._seq:06d}"

    def _team(self, team_id: str) -> bool:
        return team_id in self.team_project_sets

    def _sets_for_project(self, pid: str) -> list[dict[str, Any]]:
        rows = [s for s in self.sets.values() if s["project"]["id"] == pid]
        rows.sort(key=lambda s: (s["target_language"], s["name"]))
        return rows

    def _set_api(self, a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": a["id"],
            "team": a["team"],
            "project": {"id": a["project"]["id"], "name": a["project"]["name"]},
            "name": a["name"],
            "description": a["description"],
            "source_language": a["source_language"],
            "target_language": a["target_language"],
            "sync_to_project_set": bool(a["sync_to_project_set"]),
            "inherit_to_all_projects": bool(a["inherit_to_all_projects"]),
            "entry_count": len(b),
            "created_by": None,
            "updated_by": None,
            "create_time": a["create_time"],
            "edit_time": a["edit_time"],
        }

    def _set_to_api(self, tsid: str) -> dict[str, Any]:
        a = self.sets[tsid]
        return self._set_api(a, self.entries.get(tsid, []))

    def _bump_set(self, tsid: str) -> None:
        if tsid in self.sets:
            self.sets[tsid]["edit_time"] = _iso()

    def _scheme_summary(self, scid: str) -> dict[str, Any]:
        s = self.schemes[scid]
        return {
            "id": s["id"],
            "project_set": s["project_set"],
            "name": s["name"],
            "description": s["description"],
            "source_language": s["source_language"],
            "target_language": s["target_language"],
            "inherit_to_all_projects": bool(s["inherit_to_all_projects"]),
            "entry_count": len(s["entries"]),
            "origin": s["origin"],
            "version": s["version"],
            "created_by": None,
            "updated_by": None,
            "create_time": s["create_time"],
            "edit_time": s["edit_time"],
        }

    def _scheme_full(self, scid: str) -> dict[str, Any]:
        data = self._scheme_summary(scid)
        data["entries"] = [dict(e) for e in self.schemes[scid]["entries"]]
        return data

    def _proposal_api(self, p: dict[str, Any]) -> dict[str, Any]:
        return {k: (list(v) if isinstance(v, list) else v) for k, v in p.items()}

    def _counts(self, pid: str, target: str) -> dict[str, int]:
        counts = {"pending": 0, "accepted": 0, "rejected": 0, "merged": 0}
        for p in self.proposals.values():
            if p["project"] == pid and p["target_language"] == target:
                counts[p["status"]] = counts.get(p["status"], 0) + 1
        counts["total"] = sum(counts.values())
        return counts

    # -- 测试辅助：直接改远端（模拟网页端/其他客户端编辑）---------------------
    def remote_update_entry(self, tsid: str, source: str, **changes: Any) -> dict[str, Any]:
        entry = next(e for e in self.entries[tsid] if e["source"] == source)
        for key, value in changes.items():
            entry[key] = value
        entry["edit_time"] = _iso()
        self._bump_set(tsid)
        return entry

    def remote_add_entry(self, tsid: str, source: str, target: str, **extra: Any) -> dict[str, Any]:
        entry = _entry_api(source, target, term_set=tsid, sort=len(self.entries.get(tsid, [])), **extra)
        entry["id"] = self._id("te")
        self.entries.setdefault(tsid, []).append(entry)
        self._bump_set(tsid)
        return entry

    def remote_delete_set(self, tsid: str) -> None:
        self.sets.pop(tsid, None)
        self.entries.pop(tsid, None)

    def remote_update_scheme(self, scid: str, *, name: str | None = None, target: str | None = None,
                             source: str | None = None, inherit: bool | None = None) -> dict[str, Any]:
        scheme = self.schemes[scid]
        if name is not None:
            scheme["name"] = name
        if inherit is not None:
            scheme["inherit_to_all_projects"] = inherit
        if target is not None and source is not None:
            for entry in scheme["entries"]:
                if entry["source"] == source:
                    entry["target"] = target
        scheme["version"] += 1
        scheme["edit_time"] = _iso()
        return scheme

    def remote_delete_scheme(self, scid: str) -> None:
        self.schemes.pop(scid, None)

    def remote_update_proposal(self, tpid: str, **changes: Any) -> dict[str, Any]:
        p = self.proposals[tpid]
        p.update(changes)
        p["edit_time"] = _iso()
        return p

    def remote_set_selection(
        self,
        online_pid: str,
        target: str,
        *,
        term_set_ids: list[str] | None = None,
        term_scheme_ids: list[str] | None = None,
    ) -> dict[str, list[str]]:
        """模拟网页端/其他端修改显式引用（B3）。"""
        body = {
            "term_set_ids": sorted(term_set_ids or []),
            "term_scheme_ids": sorted(term_scheme_ids or []),
        }
        self.selections.setdefault(online_pid, {})[target] = body
        return body

    # -- HTTP handler ---------------------------------------------------------
    def handler(self, request: httpx.Request) -> httpx.Response:
        method = request.method
        path = request.url.path
        params = dict(request.url.params)
        body: Any = {}
        if request.content:
            try:
                body = json.loads(request.content.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                body = {}
        self.requests.append((method, path, params))
        for index, (fm, fp, status, code, message) in enumerate(self.fail_next):
            if fm == method and fp in path:
                self.fail_next.pop(index)
                return httpx.Response(status, json={"code": code, "message": message})
        if path.startswith("/api"):
            path = path[len("/api"):]
        return self._route(method, path, params, body if isinstance(body, dict) else {})

    def _err(self, status: int, code: Any, message: str) -> httpx.Response:
        return httpx.Response(status, json={"code": code, "message": message})

    def _route(self, method: str, path: str, params: dict[str, str], body: dict[str, Any]) -> httpx.Response:
        # ---- 团队 / 项目集 ----
        m = re.match(r"^/v1/teams/([^/]+)/project-sets$", path)
        if m:
            if not self._team(m.group(1)):
                return self._err(404, 4001, "团队不存在")
            if method == "GET":
                return httpx.Response(200, json=self.team_project_sets[m.group(1)])
            if method == "POST":
                name = str(body.get("name") or "").strip()
                if not name:
                    return self._err(400, 111, "name 不能为空")
                ps = {"id": self._id("ps"), "name": name}
                self.team_project_sets[m.group(1)].append(ps)
                return httpx.Response(200, json={"message": "创建成功", "project_set": ps})
        m = re.match(r"^/v1/teams/([^/]+)/project-sets/([^/]+)/term-sets$", path)
        if m:
            team_id, psid = m.group(1), m.group(2)
            rows = [
                self._set_to_api(tsid)
                for tsid, s in self.sets.items()
                if s["team"] == team_id
                and s["sync_to_project_set"]
                and self.project_set_of.get(s["project"]["id"]) == psid
                and (not params.get("target_language") or s["target_language"] == params["target_language"])
            ]
            rows.sort(key=lambda s: (s["target_language"], s["project"]["name"], s["name"]))
            return httpx.Response(200, json=rows)
        m = re.match(r"^/v1/teams/([^/]+)/project-sets/([^/]+)/term-sets/([^/]+)/inherit$", path)
        if m and method == "PUT":
            team_id, psid, tsid = m.group(1), m.group(2), m.group(3)
            s = self.sets.get(tsid)
            if s is None or s["team"] != team_id or self.project_set_of.get(s["project"]["id"]) != psid:
                return self._err(404, 7003, "术语集不存在")
            s["inherit_to_all_projects"] = bool(body.get("inherit_to_all_projects"))
            s["edit_time"] = _iso()
            return httpx.Response(200, json={"message": "修改成功", "term_set": self._set_to_api(tsid)})
        m = re.match(r"^/v1/teams/([^/]+)/project-sets/([^/]+)/term-schemes$", path)
        if m:
            team_id, psid = m.group(1), m.group(2)
            if method == "GET":
                rows = [
                    self._scheme_summary(scid)
                    for scid, s in self.schemes.items()
                    if s["_team"] == team_id
                    and s["project_set"] == psid
                    and (not params.get("target_language") or s["target_language"] == params["target_language"])
                ]
                rows.sort(key=lambda s: (s["target_language"], s["edit_time"]), reverse=False)
                rows.sort(key=lambda s: s["edit_time"], reverse=True)
                rows.sort(key=lambda s: s["target_language"])
                return httpx.Response(200, json=rows)
            if method == "POST":
                return self._create_scheme(team_id, psid, body)
        m = re.match(r"^/v1/teams/([^/]+)/project-sets/([^/]+)/term-schemes/([^/]+)$", path)
        if m:
            team_id, psid, scid = m.group(1), m.group(2), m.group(3)
            s = self.schemes.get(scid)
            if s is None or s["_team"] != team_id or s["project_set"] != psid:
                return self._err(404, 7005, "术语方案不存在")
            if method == "GET":
                return httpx.Response(200, json={"scheme": self._scheme_full(scid)})
            if method == "PUT":
                return self._update_scheme(scid, body)
            if method == "DELETE":
                self.schemes.pop(scid, None)
                return httpx.Response(200, json={"message": "删除成功"})
        # ---- 显式引用 B2/B3 ----
        m = re.match(r"^/v1/projects/([^/]+)/term-selections$", path)
        if m:
            online_pid = m.group(1)
            target = params.get("target")
            if not target:
                return self._err(400, 110, "缺少 target")
            current = (self.selections.get(online_pid) or {}).get(target) or {
                "term_set_ids": [],
                "term_scheme_ids": [],
            }
            if method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "target": target,
                        "term_set_ids": list(current["term_set_ids"]),
                        "term_scheme_ids": list(current["term_scheme_ids"]),
                    },
                )
            if method == "PUT":
                sets = body.get("term_set_ids")
                schemes = body.get("term_scheme_ids")
                if not isinstance(sets, list) or not isinstance(schemes, list):
                    return self._err(400, 111, "term_set_ids / term_scheme_ids 必须是数组")
                self.selections.setdefault(online_pid, {})[target] = {
                    "term_set_ids": sorted({str(x) for x in sets if x}),
                    "term_scheme_ids": sorted({str(x) for x in schemes if x}),
                }
                return httpx.Response(
                    200,
                    json={
                        "message": "保存成功",
                        "target": target,
                        "term_set_ids": self.selections[online_pid][target]["term_set_ids"],
                        "term_scheme_ids": self.selections[online_pid][target]["term_scheme_ids"],
                    },
                )
        # ---- 项目术语集 / 条目 ----
        m = re.match(r"^/v1/projects/([^/]+)/term-sets$", path)
        if m:
            pid = m.group(1)
            if method == "GET":
                rows = [self._set_to_api(s["id"]) for s in self._sets_for_project(pid)]
                if params.get("target_language"):
                    rows = [s for s in rows if s["target_language"] == params["target_language"]]
                return httpx.Response(200, json=rows)
            if method == "POST":
                name = str(body.get("name") or "").strip()
                target = str(body.get("target_language") or "").strip()
                if not name or not target:
                    return self._err(400, 111, "name/target_language 必填")
                team = self.project_team.get(pid, "team-1")
                for sid, s in self.sets.items():
                    if s["project"]["id"] == pid and s["target_language"] == target and s["name"] == name:
                        return self._err(409, 7009, "术语集重名")
                tsid = self._id("ts")
                now = _iso()
                self.sets[tsid] = {
                    "id": tsid,
                    "team": team,
                    "project": {"id": pid, "name": "作品A"},
                    "name": name,
                    "description": str(body.get("description") or ""),
                    "source_language": "ja",
                    "target_language": target,
                    "sync_to_project_set": bool(body.get("sync_to_project_set", True)),
                    "inherit_to_all_projects": False,
                    "create_time": now,
                    "edit_time": now,
                }
                self.entries[tsid] = []
                return httpx.Response(200, json={"message": "创建成功", "term_set": self._set_to_api(tsid)})
        m = re.match(r"^/v1/projects/([^/]+)/term-sets/([^/]+)$", path)
        if m:
            pid, tsid = m.group(1), m.group(2)
            s = self.sets.get(tsid)
            if s is None or s["project"]["id"] != pid:
                return self._err(404, 7003, "术语集不存在")
            if method == "PUT":
                for key in ("name", "description", "sync_to_project_set"):
                    if key in body:
                        s[key] = body[key]
                if not s["sync_to_project_set"]:
                    s["inherit_to_all_projects"] = False
                s["edit_time"] = _iso()
                return httpx.Response(200, json={"message": "修改成功", "term_set": self._set_to_api(tsid)})
            if method == "DELETE":
                self.sets.pop(tsid, None)
                self.entries.pop(tsid, None)
                return httpx.Response(200, json={"message": "删除成功"})
        m = re.match(r"^/v1/projects/([^/]+)/term-sets/([^/]+)/terms$", path)
        if m and method == "GET":
            pid, tsid = m.group(1), m.group(2)
            s = self.sets.get(tsid)
            if s is None or s["project"]["id"] != pid:
                return self._err(404, 7003, "术语集不存在")
            return httpx.Response(200, json=[dict(e) for e in self.entries.get(tsid, [])])
        m = re.match(r"^/v1/projects/([^/]+)/term-sets/([^/]+)/terms:batch$", path)
        if m and method == "PUT":
            pid, tsid = m.group(1), m.group(2)
            s = self.sets.get(tsid)
            if s is None or s["project"]["id"] != pid:
                return self._err(404, 7003, "术语集不存在")
            terms = body.get("terms")
            if not isinstance(terms, list):
                return self._err(400, 111, "terms 必须是数组")
            seen: set[str] = set()
            rows: list[dict[str, Any]] = []
            for index, raw in enumerate(terms):
                if not isinstance(raw, dict):
                    return self._err(400, 111, f"第 {index + 1} 行格式错误")
                # 模拟线上 A9 严格校验（旧线上行为）：空参与人 relations 会让整集 400/111。
                # 客户端推送前必须过滤（task-66）；线上 validator 放宽后仍兼容。
                for rindex, rel in enumerate(raw.get("relations") or []):
                    if isinstance(rel, dict) and not (
                        str(rel.get("speaker") or "").strip()
                        or str(rel.get("addressee") or "").strip()
                    ):
                        return self._err(
                            400,
                            111,
                            f"relations 第 {rindex + 1} 项至少需要 speaker 或 addressee",
                        )
                source = str(raw.get("source") or "").strip()
                target = str(raw.get("target") or "").strip()
                if not source or not target:
                    return self._err(400, 111, f"第 {index + 1} 行原文/译文不能为空")
                key = source_key_of(source)
                if key in seen:
                    return httpx.Response(409, json={"code": 7012, "message": "重复原文", "detail": {"index": index}})
                seen.add(key)
                row = _entry_api(
                    source,
                    target,
                    term_set=tsid,
                    note=raw.get("note") or "",
                    enabled=raw.get("enabled", True),
                    sort=raw.get("sort", index),
                    category=raw.get("category") or "concept",
                    aliases=raw.get("aliases") or [],
                    gender=raw.get("gender"),
                    formality=raw.get("formality"),
                    relations=raw.get("relations") or [],
                    evidence=raw.get("evidence") or [],
                    locked=bool(raw.get("locked")),
                    origin=raw.get("origin") or "manual",
                )
                row["id"] = self._id("te")
                rows.append(row)
            self.entries[tsid] = rows
            self._bump_set(tsid)
            return httpx.Response(200, json={"message": "保存成功", "items": rows, "entry_count": len(rows)})
        # ---- 候选 D 接口 ----
        m = re.match(r"^/v1/projects/([^/]+)/term-proposals$", path)
        if m and method == "GET":
            if not self.d_enabled:
                return self._err(404, 404, "Not Found")
            pid = m.group(1)
            target = params.get("target_language") or "zh-CN"
            status = params.get("status") or "pending"
            items = [
                self._proposal_api(p)
                for p in self.proposals.values()
                if p["project"] == pid
                and p["target_language"] == target
                and (status == "all" or p["status"] == status)
            ]
            items.sort(key=lambda p: p["last_seen_at"], reverse=True)
            limit = int(params.get("limit") or 50)
            offset = int(params.get("offset") or 0)
            if limit < 1 or limit > 200:
                return self._err(400, 111, "请求参数错误: limit 必须在 1~200 之间")
            return httpx.Response(
                200,
                json={
                    "target_language": target,
                    "items": items[offset : offset + limit],
                    "counts": self._counts(pid, target),
                    "limit": limit,
                    "offset": offset,
                },
            )
        m = re.match(r"^/v1/projects/([^/]+)/term-proposals:ingest$", path)
        if m and method == "POST":
            if not self.d_enabled:
                return self._err(404, 404, "Not Found")
            return self._ingest(m.group(1), body)
        m = re.match(r"^/v1/projects/([^/]+)/term-proposals/([^/]+):accept$", path)
        if m and method == "POST":
            if not self.d_enabled:
                return self._err(404, 404, "Not Found")
            return self._accept(m.group(1), m.group(2), body)
        m = re.match(r"^/v1/projects/([^/]+)/term-proposals/([^/]+):reject$", path)
        if m and method == "POST":
            if not self.d_enabled:
                return self._err(404, 404, "Not Found")
            p = self.proposals.get(m.group(2))
            if p is None or p["project"] != m.group(1):
                return self._err(404, 7014, "候选不存在")
            if p["status"] == "accepted":
                return self._err(409, 7015, "已采纳候选不能忽略")
            p["status"] = "rejected"
            p["edit_time"] = _iso()
            return httpx.Response(200, json={"message": "已忽略", "proposal": self._proposal_api(p)})
        m = re.match(r"^/v1/projects/([^/]+)/term-proposals/([^/]+)$", path)
        if m:
            if not self.d_enabled:
                return self._err(404, 404, "Not Found")
            pid, tpid = m.group(1), m.group(2)
            p = self.proposals.get(tpid)
            if p is None or p["project"] != pid:
                return self._err(404, 7014, "候选不存在")
            if method == "GET":
                return httpx.Response(200, json={"proposal": self._proposal_api(p)})
            if method == "PUT":
                if p["status"] != "pending":
                    return self._err(409, 7015, "仅待审核候选可修改")
                for key in ("target", "category", "aliases", "relations", "note", "confidence"):
                    if key in body:
                        p[key] = body[key]
                p["edit_time"] = _iso()
                return httpx.Response(200, json={"message": "修改成功", "proposal": self._proposal_api(p)})
        if path.startswith("/v1/") and "/term-proposals" in path:
            return self._err(404, 404, "Not Found")
        return self._err(404, 404, f"fake online: no route {method} {path}")

    # -- 方案 ----
    def _create_scheme(self, team_id: str, psid: str, body: dict[str, Any]) -> httpx.Response:
        name = str(body.get("name") or "").strip()
        ids = [str(x) for x in (body.get("term_set_ids") or [])]
        if not name or not ids:
            return self._err(400, 111, "name/term_set_ids 必填")
        sets: list[dict[str, Any]] = []
        for tsid in ids:
            s = self.sets.get(tsid)
            if s is None or s["team"] != team_id or self.project_set_of.get(s["project"]["id"]) != psid:
                return self._err(409, 7007, "所选术语集不能合并")
            sets.append(s)
        target = sets[0]["target_language"]
        source_language = sets[0]["source_language"]
        for s in sets[1:]:
            if (s["source_language"], s["target_language"]) != (source_language, target):
                return self._err(409, 7007, "语言不一致")
        for sid, s in self.schemes.items():
            if s["project_set"] == psid and s["target_language"] == target and s["name"] == name:
                return self._err(409, 7008, "方案重名")
        policy = body.get("conflict_policy") or "error"
        working: dict[str, dict[str, Any]] = {}
        conflicts: list[dict[str, Any]] = []
        for s in sets:
            tsid = s["id"]
            for e in self.entries.get(tsid, []):
                if not e.get("enabled", True):
                    continue
                key = e["source_key"]
                origin = {
                    "term_set_id": tsid,
                    "term_set_name": s["name"],
                    "project_id": s["project"]["id"],
                    "project_name": s["project"]["name"],
                    "term_entry_id": e["id"],
                }
                if key not in working:
                    working[key] = {
                        "source": e["source"],
                        "target": e["target"],
                        "note": e.get("note", ""),
                        "category": e.get("category", "concept"),
                        "aliases": list(e.get("aliases") or []),
                        "gender": e.get("gender"),
                        "formality": e.get("formality"),
                        "relations": list(e.get("relations") or []),
                        "evidence": list(e.get("evidence") or []),
                        "locked": bool(e.get("locked")),
                        "origin": e.get("origin", "manual"),
                        "origins": [origin],
                    }
                    continue
                current = working[key]
                if current["target"] == e["target"]:
                    current["origins"].append(origin)
                    continue
                if policy == "error":
                    conflicts.append({"source": e["source"], "source_key": key, "winner_target": current["target"], "loser_target": e["target"]})
                elif policy == "last_wins":
                    working[key] = {
                        "source": e["source"],
                        "target": e["target"],
                        "note": e.get("note", ""),
                        "category": e.get("category", "concept"),
                        "aliases": list(e.get("aliases") or []),
                        "gender": e.get("gender"),
                        "formality": e.get("formality"),
                        "relations": list(e.get("relations") or []),
                        "evidence": list(e.get("evidence") or []),
                        "locked": bool(e.get("locked")),
                        "origin": e.get("origin", "manual"),
                        "origins": [origin],
                    }
        if conflicts and policy == "error":
            return httpx.Response(409, json={"code": 7006, "message": "合并存在冲突", "conflicts": conflicts})
        scid = self._id("sc")
        now = _iso()
        entries = []
        for index, (key, item) in enumerate(working.items()):
            row = _entry_api(
                item["source"],
                item["target"],
                term_set=scid,
                note=item["note"],
                sort=index,
                category=item["category"],
                aliases=item["aliases"],
                gender=item["gender"],
                formality=item["formality"],
                relations=item["relations"],
                evidence=item["evidence"],
                locked=item["locked"],
                origin=item["origin"],
            )
            row["id"] = self._id("sce")
            row["origins"] = item["origins"]
            entries.append(row)
        self.schemes[scid] = {
            "id": scid,
            "_team": team_id,
            "project_set": psid,
            "name": name,
            "description": str(body.get("description") or ""),
            "source_language": source_language,
            "target_language": target,
            "inherit_to_all_projects": bool(body.get("inherit_to_all_projects")),
            "origin": {
                "kind": "merge",
                "term_set_ids": ids,
                "conflict_policy": policy,
                "conflicts": conflicts,
            },
            "version": 1,
            "entries": entries,
            "create_time": now,
            "edit_time": now,
        }
        return httpx.Response(200, json={"message": "创建成功", "scheme": self._scheme_full(scid)})

    def _update_scheme(self, scid: str, body: dict[str, Any]) -> httpx.Response:
        s = self.schemes[scid]
        if "name" in body:
            for other_id, other in self.schemes.items():
                if other_id != scid and other["project_set"] == s["project_set"] and other["target_language"] == s["target_language"] and other["name"] == body["name"]:
                    return self._err(409, 7008, "方案重名")
            s["name"] = body["name"]
        if "description" in body:
            s["description"] = body["description"]
        if "inherit_to_all_projects" in body:
            s["inherit_to_all_projects"] = bool(body["inherit_to_all_projects"])
        if "entries" in body and body["entries"] is not None:
            old = {e["source_key"]: e for e in s["entries"]}
            new_entries: list[dict[str, Any]] = []
            seen: set[str] = set()
            for index, raw in enumerate(body["entries"]):
                source = str(raw.get("source") or "").strip()
                target = str(raw.get("target") or "").strip()
                if not source or not target:
                    return self._err(400, 111, f"第 {index + 1} 行原文/译文不能为空")
                key = source_key_of(source)
                if key in seen:
                    return httpx.Response(409, json={"code": 7012, "message": "重复原文", "detail": {"index": index}})
                seen.add(key)
                row = _entry_api(
                    source,
                    target,
                    term_set=scid,
                    note=raw.get("note") or "",
                    enabled=raw.get("enabled", True),
                    sort=index,
                    category=raw.get("category") or "concept",
                    aliases=raw.get("aliases") or [],
                    gender=raw.get("gender"),
                    formality=raw.get("formality"),
                    relations=raw.get("relations") or [],
                    evidence=raw.get("evidence") or [],
                    locked=bool(raw.get("locked")),
                    origin=raw.get("origin") or "manual",
                )
                row["id"] = old[key]["id"] if key in old else self._id("sce")
                row["origins"] = old[key].get("origins", []) if key in old else []
                new_entries.append(row)
            s["entries"] = new_entries
        s["version"] = int(s.get("version") or 1) + 1
        s["edit_time"] = _iso()
        return httpx.Response(200, json={"message": "修改成功", "scheme": self._scheme_full(scid)})

    # -- 候选 ----
    def _ingest(self, pid: str, body: dict[str, Any]) -> httpx.Response:
        target = str(body.get("target_language") or "")
        run_id = str(body.get("run_id") or "run-fake")
        items = body.get("items")
        if not isinstance(items, list):
            items = body.get("terms") or []
        created = updated = 0
        touched: list[str] = []
        now = _iso()
        for raw in items:
            if not isinstance(raw, dict):
                continue
            source = str(raw.get("source") or "").strip()
            tgt = str(raw.get("target") or "").strip()
            if not source or not tgt:
                return httpx.Response(400, json={"code": 111, "message": "第 1 条候选原文/译文不能为空", "detail": {"index": 0}})
            dk = _norm(source)
            existing = next(
                (p for p in self.proposals.values() if p["project"] == pid and p["target_language"] == target and p["dedupe_key"] == dk),
                None,
            )
            variants = raw.get("variants") or [{"target": tgt, "count": 1, "confidence": raw.get("confidence", 0.5)}]
            if existing is None:
                tpid = self._id("tp")
                p = {
                    "id": tpid,
                    "project": pid,
                    "source_language": "ja",
                    "target_language": target,
                    "source": source,
                    "source_key": source_key_of(source),
                    "dedupe_key": dk,
                    "category": raw.get("category") or "concept",
                    "aliases": list(raw.get("aliases") or []),
                    "target": tgt,
                    "variants": [
                        {
                            "target": v.get("target", tgt),
                            "count": int(v.get("count") or 1),
                            "confidence": v.get("confidence"),
                            "run_ids": [run_id],
                            "see_pages": [],
                            "first_page": None,
                            "last_page": None,
                        }
                        for v in variants
                    ],
                    "confidence": raw.get("confidence", 0.5),
                    "relations": list(raw.get("relations") or []),
                    "evidence": list(raw.get("evidence") or []),
                    "note": raw.get("note") or "",
                    "occurrence_count": sum(int(v.get("count") or 1) for v in variants),
                    "page_count": 1,
                    "status": "pending",
                    "accepted_term_set": None,
                    "accepted_entry": None,
                    "origin": raw.get("origin") or "llm",
                    "run_ids": [run_id],
                    "first_seen_at": now,
                    "last_seen_at": now,
                    "create_time": now,
                    "edit_time": now,
                }
                self.proposals[tpid] = p
                created += 1
                touched.append(tpid)
            else:
                existing["occurrence_count"] = int(existing.get("occurrence_count") or 1) + 1
                existing["last_seen_at"] = now
                existing["edit_time"] = now
                existing["evidence"] = list(existing.get("evidence") or []) + list(raw.get("evidence") or [])
                if run_id not in existing["run_ids"]:
                    existing["run_ids"].append(run_id)
                for v in existing["variants"]:
                    if v["target"] == tgt:
                        v["count"] += 1
                        break
                else:
                    existing["variants"].append(
                        {"target": tgt, "count": 1, "confidence": raw.get("confidence"), "run_ids": [run_id], "see_pages": [], "first_page": None, "last_page": None}
                    )
                updated += 1
                touched.append(existing["id"])
        items_out = [self._proposal_api(self.proposals[t]) for t in touched]
        briefs = [
            {"id": self.proposals[t]["id"], "source": self.proposals[t]["source"], "target": self.proposals[t]["target"], "status": self.proposals[t]["status"], "category": self.proposals[t]["category"]}
            for t in touched
        ]
        return httpx.Response(
            200,
            json={"message": "已聚合", "created": created, "updated": updated, "items": items_out, "proposals": briefs},
        )

    def _accept(self, pid: str, tpid: str, body: dict[str, Any]) -> httpx.Response:
        p = self.proposals.get(tpid)
        if p is None or p["project"] != pid:
            return self._err(404, 7014, "候选不存在")
        # task-66 follow-up：模拟仍有旧 D5 校验的线上服务：
        # 采纳时携带的 relations 若没有 speaker/addressee 会 400/111。
        if body.get("relations") is not None:
            for rindex, rel in enumerate(body.get("relations") or []):
                if not isinstance(rel, dict) or not (
                    str(rel.get("speaker") or "").strip()
                    or str(rel.get("addressee") or "").strip()
                ):
                    return self._err(
                        400,
                        111,
                        f"请求参数错误: relations 第 {rindex + 1} 项至少需要 speaker 或 addressee",
                    )
        policy = body.get("conflict_policy") or "error"
        if p["status"] == "accepted":
            entry = next(
                (e for e in self.entries.get(p.get("accepted_term_set") or "", []) if e["id"] == p.get("accepted_entry")),
                None,
            )
            return httpx.Response(200, json={"message": "候选已采纳", "term": entry, "proposal": self._proposal_api(p), "created": False, "merged": False, "skipped": False, "term_set_id": p.get("accepted_term_set")})
        final_target = str(body.get("target") or p["target"])
        term_set_id = body.get("term_set_id")
        if term_set_id:
            s = self.sets.get(term_set_id)
            if s is None or s["project"]["id"] != pid:
                return self._err(404, 7003, "术语集不存在")
            tsid = term_set_id
        else:
            cands = [
                s
                for s in self._sets_for_project(pid)
                if s["target_language"] == p["target_language"] and "冲突保留" not in s["name"]
            ]
            cands.sort(key=lambda s: s["edit_time"], reverse=True)
            if cands:
                tsid = cands[0]["id"]
            else:
                now = _iso()
                tsid = self._id("ts")
                self.sets[tsid] = {
                    "id": tsid,
                    "team": self.project_team.get(pid, "team-1"),
                    "project": {"id": pid, "name": "作品A"},
                    "name": f"LLM 摘录 · {p['target_language']}",
                    "description": "",
                    "source_language": "ja",
                    "target_language": p["target_language"],
                    "sync_to_project_set": True,
                    "inherit_to_all_projects": False,
                    "create_time": now,
                    "edit_time": now,
                }
                self.entries[tsid] = []
        entries = self.entries.setdefault(tsid, [])
        existing = next((e for e in entries if e["source_key"] == p["source_key"]), None)
        created = merged = skipped = False
        if existing is not None and existing["target"] != final_target:
            if policy == "skip":
                skipped = True
                return httpx.Response(
                    200,
                    json={
                        "message": "已跳过",
                        "term": dict(existing),
                        "proposal": self._proposal_api(p),
                        "term_set_id": tsid,
                        "created": False,
                        "merged": False,
                        "skipped": True,
                    },
                )
            if policy == "error":
                return httpx.Response(409, json={"code": 7016, "message": "候选与现有术语译名冲突", "detail": {"existing": dict(existing), "proposal": self._proposal_api(p)}, "hint": "conflict"})
            if policy == "replace":
                if existing["locked"] and body.get("locked") is not False:
                    return httpx.Response(409, json={"code": 7016, "message": "现有条目已锁定", "detail": {"existing": dict(existing), "proposal": self._proposal_api(p)}, "hint": "locked"})
                existing["target"] = final_target
                existing["edit_time"] = _iso()
                merged = True
            else:  # keep_both
                return self._err(409, 7016, "keep_both 在 fake 中未实现")
        elif existing is not None:
            merged = True
            existing["edit_time"] = _iso()
        else:
            entry = _entry_api(
                p["source"],
                final_target,
                term_set=tsid,
                note=body.get("note", p.get("note") or ""),
                category=body.get("category", p.get("category") or "concept"),
                aliases=body.get("aliases", p.get("aliases") or []),
                relations=body.get("relations", p.get("relations") or []),
                evidence=p.get("evidence") or [],
                locked=bool(body.get("locked")),
                origin="llm",
            )
            entry["id"] = self._id("te")
            entry["sort"] = len(entries)
            entries.append(entry)
            existing = entry
            created = True
        p["status"] = "accepted"
        p["accepted_term_set"] = tsid
        p["accepted_entry"] = existing["id"]
        p["edit_time"] = _iso()
        self._bump_set(tsid)
        return httpx.Response(
            200,
            json={
                "message": "采纳成功",
                "term": dict(existing),
                "proposal": self._proposal_api(p),
                "created": created,
                "merged": merged,
                "skipped": skipped,
                "kept_both": False,
                "term_set_id": tsid,
            },
        )
