"""字体接口的假服务端插件（task-286）：挂在 `FakeMoeFlowServer` 上，按 backend-v1 真实语义。

覆盖接口（与 `backend-v1/app/apis/{team_font,font_scheme,typeset_font,project_font}.py` 对齐）：

    POST /v1/teams/<tid>/fonts                         批量 upsert（唯一键 team+kind+family_key+weight_key+italic）
    POST /v1/teams/<tid>/project-sets/<psid>/fonts     同上 + 自动勾选进项目集（`fonts` / `font_ids`）
    PUT  /v1/teams/<tid>/fonts/<fid>/kana-pair         配套汉字（仅假名专用 taxonomy=5/script_scope=1 的 kind=1）
    GET/POST /v1/teams/<tid>/font-schemes               方案列表 / 新建
    GET/PUT  /v1/teams/<tid>/font-schemes/<sid>         详情 / 更新
    POST /v1/teams/<tid>/font-schemes/<sid>:set-default 唯一默认
    GET/POST/PUT  /v1/teams/<tid>/project-sets/<psid>/font-schemes[/<sid>][:set-default]
    GET/PUT /v1/projects/<pid>/typeset-fonts            逐框选择（(source,target) 唯一；全默认删行）
    POST /v1/projects/<pid>/fonts:attach                原文字体清单（(project,dsig) 唯一；空 dsig 用 family 兜底）
    GET  /v1/projects/<pid>/fonts

用法：``fake.fonts = FontFakeMixin()``; ``fake.fonts.attach(fake)``（测试 fixture 里一行搞定）。
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

_TEAM_FONTS_RE = re.compile(r"^/v1/teams/(?P<tid>[^/]+)/fonts$")
_PS_FONTS_RE = re.compile(r"^/v1/teams/(?P<tid>[^/]+)/project-sets/(?P<psid>[^/]+)/fonts$")
_KANA_PAIR_RE = re.compile(r"^/v1/teams/(?P<tid>[^/]+)/fonts/(?P<fid>[^/]+)/kana-pair$")
_TEAM_FONT_ITEM_RE = re.compile(r"^/v1/teams/(?P<tid>[^/]+)/fonts/(?P<fid>[^/]+)$")
_TEAM_SCHEMES_RE = re.compile(r"^/v1/teams/(?P<tid>[^/]+)/font-schemes$")
_TEAM_SCHEME_RE = re.compile(r"^/v1/teams/(?P<tid>[^/]+)/font-schemes/(?P<sid>[^/]+)$")
_TEAM_SCHEME_DEFAULT_RE = re.compile(r"^/v1/teams/(?P<tid>[^/]+)/font-schemes/(?P<sid>[^/]+):set-default$")
_PS_SCHEMES_RE = re.compile(r"^/v1/teams/(?P<tid>[^/]+)/project-sets/(?P<psid>[^/]+)/font-schemes$")
_PS_SCHEME_RE = re.compile(r"^/v1/teams/(?P<tid>[^/]+)/project-sets/(?P<psid>[^/]+)/font-schemes/(?P<sid>[^/]+)$")
_PS_SCHEME_DEFAULT_RE = re.compile(
    r"^/v1/teams/(?P<tid>[^/]+)/project-sets/(?P<psid>[^/]+)/font-schemes/(?P<sid>[^/]+):set-default$"
)
_TYPESET_RE = re.compile(r"^/v1/projects/(?P<pid>[^/]+)/typeset-fonts$")
_PROJECT_FONTS_RE = re.compile(r"^/v1/projects/(?P<pid>[^/]+)/fonts:attach$")
_PROJECT_FONTS_GET_RE = re.compile(r"^/v1/projects/(?P<pid>[^/]+)/fonts$")

_FORBIDDEN_KEYS = {"file", "files", "blob", "blobs", "bytes", "base64", "path", "data", "content", "url"}


def _norm_family(value: Any) -> str:
    text = str(value or "").strip().casefold()
    return re.sub(r"\s+", "", text)


class FontFakeMixin:
    """字体接口的内存实现（状态挂在 base 上，测试直接断言 ``fake.fonts``）。"""

    def __init__(self) -> None:
        self.fonts: dict[str, dict[str, Any]] = {}  # id → record
        self.font_selected: dict[str, set[str]] = {}  # project_set_id → font ids
        self.kana_pairs: dict[tuple[str, str], dict[str, Any]] = {}
        self.schemes: dict[str, dict[str, Any]] = {}
        self.typeset: dict[tuple[str, str, str], dict[str, Any]] = {}  # (project, source, target)
        self.project_fonts: dict[str, dict[str, dict[str, Any]]] = {}
        self._seq = 0
        self._base = None
        self.calls: list[tuple[str, str]] = []

    def attach(self, base: Any) -> "FontFakeMixin":
        self._base = base
        self.base = base
        return self

    def _next(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq:04d}"

    # -- 路由 --------------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response | None:
        method = request.method
        path = request.url.path
        self.calls.append((method, path))
        # 故障注入：与 FakeMoeFlowServer.fail_next 同款（匹配 方法 + 路径子串）
        if self._base is not None and getattr(self._base, "_failures", None):
            injected = self._base._take_failure(request)
            if injected is not None:
                return injected
        if match := _KANA_PAIR_RE.match(path):
            return self._kana_pair(request, match["tid"], match["fid"])
        if match := _PS_FONTS_RE.match(path):
            return self._import_fonts(request, match["tid"], match["psid"])
        if match := _TEAM_FONTS_RE.match(path):
            return self._import_fonts(request, match["tid"], None)
        if match := _TEAM_FONT_ITEM_RE.match(path):
            return self._update_font(request, match["tid"], match["fid"])
        if match := _TEAM_SCHEME_DEFAULT_RE.match(path):
            return self._set_default(match["tid"], None, match["sid"])
        if match := _PS_SCHEME_DEFAULT_RE.match(path):
            return self._set_default(match["tid"], match["psid"], match["sid"])
        if match := _PS_SCHEME_RE.match(path):
            return self._scheme_item(request, match["tid"], match["psid"], match["sid"])
        if match := _TEAM_SCHEME_RE.match(path):
            return self._scheme_item(request, match["tid"], None, match["sid"])
        if match := _PS_SCHEMES_RE.match(path):
            return self._schemes(request, match["tid"], match["psid"])
        if match := _TEAM_SCHEMES_RE.match(path):
            return self._schemes(request, match["tid"], None)
        if match := _TYPESET_RE.match(path):
            return self._typeset(request, match["pid"])
        if match := _PROJECT_FONTS_RE.match(path):
            return self._attach_project_fonts(request, match["pid"])
        if match := _PROJECT_FONTS_GET_RE.match(path):
            return self._list_project_fonts(match["pid"])
        return None

    # -- 字体库 ------------------------------------------------------------
    def _import_fonts(self, request: httpx.Request, team_id: str, psid: str | None) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        raw = json.dumps(body, ensure_ascii=False)
        for forbidden in _FORBIDDEN_KEYS:
            if f'"{forbidden}"' in raw:
                return httpx.Response(403, json={"code": 11004, "message": f"请求体包含被禁止的字段：{forbidden}"})
        if psid is not None and "fonts" not in body:
            return httpx.Response(400, json={"code": 11001, "message": "missing fonts"})
        items = body.get("fonts") or []
        created = updated = 0
        failed: list[dict[str, Any]] = []
        records: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            kind = int(item.get("kind") or 1)
            if kind == 2 and not str(item.get("target_language") or "").strip():
                failed.append({"index": index, "family": item.get("family"), "error": "备选替换字体必须选择目标语言"})
                continue
            if kind == 2:
                tl = str(item.get("target_language") or "").strip()
                aliases = {"zh-cn": "zh-CN", "zh_cn": "zh-CN", "zh-hans": "zh-CN", "zh-tw": "zh-TW", "zh-hant": "zh-TW"}
                canonical = aliases.get(tl.lower(), tl)
                if canonical not in ("zh-CN", "zh-TW", "zh", "en", "ko", "ja"):
                    failed.append({"index": index, "family": item.get("family"), "error": "备选替换字体目标语言不合法"})
                    continue
            family = str(item.get("family") or "").strip()
            if not family:
                failed.append({"index": index, "family": "", "error": "family 不能为空"})
                continue
            family_key = self._server_family_key(item, family)
            weights = item.get("weights") or []
            weight_key = str(item.get("weight_key") or (weights[0] if weights else "R")).strip().upper() or "R"
            italic = bool(item.get("italic"))
            existing = next(
                (
                    rec
                    for rec in self.fonts.values()
                    if rec["team"] == team_id
                    and rec["kind"] == kind
                    and _norm_family(rec["family_key"]) == _norm_family(family_key)
                    and rec["weight_key"] == weight_key
                    and rec["italic"] == italic
                ),
                None,
            )
            fields = {
                "kind": kind,
                "target_language": str(item.get("target_language") or "") if kind == 2 else "",
                "dsig": str(item.get("dsig") or ""),
                "family": family,
                "family_ja": str(item.get("family_ja") or ""),
                "family_zh": str(item.get("family_zh") or ""),
                "family_key": family_key,
                "aliases": list(item.get("aliases") or []),
                "ps_names": list(item.get("ps_names") or []),
                "taxonomy": int(item.get("taxonomy") or 0),
                "kana_class": int(item.get("kana_class") or 0),
                "script_scope": int(item.get("script_scope") or 0),
                "weights": list(weights) or [weight_key],
                "weight_key": weight_key,
                "italic": italic,
                "style": str(item.get("style") or ""),
                "versions": list(item.get("versions") or []),
                "license_note": str(item.get("license_note") or ""),
                "source": int(item.get("source") or 2),
                "source_note": str(item.get("source_note") or ""),
                "status": int(item.get("status") if item.get("status") is not None else 1),
            }
            if existing is None:
                record_id = self._next("font")
                record = {"id": record_id, "team": team_id, **fields}
                self.fonts[record_id] = record
                created += 1
            else:
                existing.update(fields)
                record = existing
                updated += 1
            records.append(record)
            if psid is not None:
                self.font_selected.setdefault(psid, set()).add(record["id"])
        return httpx.Response(
            200,
            json={
                "message": "批量导入完成",
                "created": created,
                "updated": updated,
                "failed": failed,
                "fonts": [dict(r) for r in records],
                "selected": created + updated if psid is not None else None,
            },
        )

    @staticmethod
    def _server_family_key(item: dict[str, Any], family: str) -> str:
        """模拟 `font_library.build_identity_fields`：优先 name_records 的 nameID 16/1（Win en-US →
        Win ja-JP → Mac），没有才用传入的 family_key / 归一化 family。"""
        records = [r for r in (item.get("name_records") or []) if isinstance(r, dict)]
        for name_id in (16, 1):
            same = [r for r in records if int(r.get("name_id") or 0) == name_id]
            for platform, lang in ((3, 0x0409), (3, 0x0411), (1, 0)):
                for record in same:
                    if int(record.get("platform_id") or 0) == platform and int(record.get("language_id") or 0) == lang:
                        return _norm_family(record.get("value"))
            if same:
                return _norm_family(same[0].get("value"))
        return str(item.get("family_key") or "").strip() or _norm_family(family)

    def _kana_pair(self, request: httpx.Request, team_id: str, font_id: str) -> httpx.Response:
        font = self.fonts.get(font_id)
        if font is None or font["team"] != team_id:
            return httpx.Response(404, json={"code": 11001, "message": "字体不存在"})
        body = json.loads(request.content or b"{}")
        if font["kind"] != 1 or not (font["taxonomy"] == 5 or font["script_scope"] == 1):
            return httpx.Response(400, json={"code": 11002, "message": "只有假名专用字体才能设置配套汉字字体"})
        kana_key = font["family_key"]
        # 服务端 set_pair 用 family_key 精确匹配；按客户端 `_norm_family` 口径比对（模拟 norm_family）
        kanji_key = str(body.get("kanji_family_key") or "").strip()
        kanji_key = _norm_family(kanji_key)
        if not kanji_key:
            self.kana_pairs.pop((team_id, kana_key), None)
            return httpx.Response(200, json={"message": "已清除配套汉字字体", "kana_pair": None})
        kanji = next(
            (f for f in self.fonts.values() if f["team"] == team_id and f["kind"] == 1 and _norm_family(f["family_key"]) == kanji_key),
            None,
        )
        if kanji is None:
            return httpx.Response(400, json={"code": 11002, "message": f"配套汉字字体不存在：{kanji_key}"})
        if kanji["taxonomy"] == 5 or kanji["script_scope"] == 1:
            return httpx.Response(400, json={"code": 11002, "message": "配套汉字字体不能是假名专用字体"})
        self.kana_pairs[(team_id, kana_key)] = {
            "team": team_id,
            "kana_family_key": kana_key,
            "kanji_family_key": kanji_key,
            "weight_map": dict(body.get("weight_map") or {}),
            "note": str(body.get("note") or ""),
        }
        return httpx.Response(200, json={"message": "已保存配套汉字字体", "kana_pair": self.kana_pairs[(team_id, kana_key)]})

    def _update_font(self, request: httpx.Request, team_id: str, font_id: str) -> httpx.Response:
        """`PUT /v1/teams/<tid>/fonts/<fid>`：部分更新（taxonomy=5 联动 script_scope=1，非 5 且旧 1 → 0）。"""
        font = self.fonts.get(font_id)
        if font is None or font["team"] != team_id:
            return httpx.Response(404, json={"code": 11001, "message": "字体不存在"})
        body = json.loads(request.content or b"{}")
        if request.method == "PUT":
            for key in ("family", "family_ja", "family_zh", "aliases", "ps_names", "taxonomy", "kana_class", "script_scope",
                        "style", "versions", "license_note", "source_note", "vendor_key", "product", "target_language", "status"):
                if key in body and body[key] is not None:
                    font[key] = body[key]
            # 与 backend-v1 `build_identity_update_fields` 同规则：显式传了 script_scope 就尊重它，
            # 只有「只改 taxonomy」才联动（5 → 1；非 5 且旧 1 → 0）。
            if "taxonomy" in body and "script_scope" not in body and "scriptScope" not in body:
                if int(body["taxonomy"] or 0) == 5 and font.get("script_scope") != 1:
                    font["script_scope"] = 1
                elif font.get("script_scope") == 1 and int(body["taxonomy"] or 0) != 5:
                    font["script_scope"] = 0
            self.calls.append(("PUT", request.url.path))
            return httpx.Response(200, json={"message": "修改成功", "font": dict(font)})
        return httpx.Response(200, json={"font": dict(font)})

    # -- 方案 --------------------------------------------------------------
    def _schemes(self, request: httpx.Request, team_id: str, psid: str | None) -> httpx.Response:
        if request.method == "GET":
            items = [
                {k: v for k, v in scheme.items() if k != "rules"}
                for scheme in self.schemes.values()
                if scheme["team"] == team_id and scheme["project_set"] == psid
            ]
            # 分页：与真实后端一致（page/limit，默认 limit=20 时容易拆页）
            page = int(request.url.params.get("page") or 1)
            limit = int(request.url.params.get("limit") or 20)
            start = max(page - 1, 0) * limit
            return httpx.Response(200, json={"data": items[start : start + limit]})
        body = json.loads(request.content or b"{}")
        name = str(body.get("name") or "").strip()
        if not name:
            return httpx.Response(400, json={"code": 2, "message": "name 必填"})
        strategy = body.get("strategy") or {}
        # 校验引用：strategy/rules 里引用的 font_id 必须已在该团队库
        for font_id in self._referenced_ids(body):
            if font_id not in self.fonts or self.fonts[font_id]["team"] != team_id:
                return httpx.Response(400, json={"code": 11005, "message": f"以下字体尚未在团队字体库录入：{font_id}"})
        scheme_id = self._next("scheme")
        scheme = {
            "id": scheme_id,
            "team": team_id,
            "project_set": psid,
            "name": name,
            "slug": str(body.get("slug") or ""),
            "description": str(body.get("description") or ""),
            "target_language": str(body.get("target_language") or ""),
            "status": int(body.get("status") if body.get("status") is not None else 1),
            "is_default": False,
            "default_strategy": str(body.get("default_strategy") or "map_by_weight"),
            "strategy": strategy,
            "scope": dict(body.get("scope") or {}),
            "origin": dict(body.get("origin") or {}),
            "rules": list(body.get("rules") or []),
            "version": 1,
        }
        self.schemes[scheme_id] = scheme
        if body.get("is_default"):
            self._do_set_default(team_id, psid, scheme_id)
        return httpx.Response(200, json={"message": "创建成功", "scheme": dict(scheme)})

    def _scheme_item(self, request: httpx.Request, team_id: str, psid: str | None, scheme_id: str) -> httpx.Response:
        scheme = self.schemes.get(scheme_id)
        if scheme is None or scheme["team"] != team_id or scheme["project_set"] != psid:
            return httpx.Response(404, json={"code": 11002, "message": "字体方案不存在"})
        if request.method == "GET":
            return httpx.Response(200, json={"scheme": dict(scheme)})
        body = json.loads(request.content or b"{}")
        for font_id in self._referenced_ids(body):
            if font_id not in self.fonts or self.fonts[font_id]["team"] != team_id:
                return httpx.Response(400, json={"code": 11005, "message": f"以下字体尚未在团队字体库录入：{font_id}"})
        for key in ("name", "description", "target_language", "scope", "origin", "default_strategy", "strategy", "rules"):
            if key in body and body[key] is not None:
                scheme[key] = body[key]
        if "status" in body and body["status"] is not None:
            scheme["status"] = int(body["status"])
        scheme["version"] += 1
        return httpx.Response(200, json={"message": "修改成功", "scheme": dict(scheme)})

    def _set_default(self, team_id: str, psid: str | None, scheme_id: str) -> httpx.Response:
        scheme = self.schemes.get(scheme_id)
        if scheme is None or scheme["team"] != team_id or scheme["project_set"] != psid:
            return httpx.Response(404, json={"code": 11002, "message": "字体方案不存在"})
        self._do_set_default(team_id, psid, scheme_id)
        return httpx.Response(200, json={"message": "已设为默认方案", "scheme": dict(scheme)})

    def _do_set_default(self, team_id: str, psid: str | None, scheme_id: str) -> None:
        for other in self.schemes.values():
            if other["team"] == team_id and other["project_set"] == psid:
                other["is_default"] = other["id"] == scheme_id

    @staticmethod
    def _referenced_ids(body: dict[str, Any]) -> list[str]:
        ids: list[str] = []

        def _walk(value: Any, key: str | None = None) -> None:
            if isinstance(value, dict):
                for k, v in value.items():
                    _walk(v, str(k))
            elif isinstance(value, list):
                for item in value:
                    _walk(item, key)
            elif isinstance(value, str) and key in ("font_id", "from_font", "to_font"):
                ids.append(value)

        _walk(body.get("strategy"))
        _walk(body.get("rules"))
        return ids

    # -- 逐框字体选择 ------------------------------------------------------
    def _project(self, project_id: str) -> dict[str, Any] | None:
        return self._base.projects.get(project_id) if self._base is not None else None

    def _typeset(self, request: httpx.Request, project_id: str) -> httpx.Response:
        project = self._project(project_id)
        if project is None:
            return httpx.Response(404, json={"code": 10201, "message": "项目不存在"})
        targets = {t["id"]: t["language"]["code"] for t in project["targets"]}
        if request.method == "GET":
            target_id = request.url.params.get("target_id")
            if target_id not in targets:
                return httpx.Response(400, json={"code": 4024, "message": "目标语言不存在"})
            rows = [
                {k: v for k, v in row.items() if k != "project"}
                for (pid, _source, tid), row in self.typeset.items()
                if pid == project_id and tid == target_id
            ]
            return httpx.Response(200, json={"items": rows})
        body = json.loads(request.content or b"{}")
        target_id = str(body.get("target_id") or "")
        if target_id not in targets:
            return httpx.Response(400, json={"code": 4024, "message": "目标语言不存在"})
        items = body.get("items") or []
        if not items:
            return httpx.Response(200, json={"message": "保存成功", "saved": 0, "deleted": 0})
        project_source_ids = {
            str(sid) for sid, s in (self._base.sources if self._base is not None else {}).items()
            if (self._base.files.get(s["file_id"]) or {}).get("project_id") == project_id
        }
        bad = [str(i["source_id"]) for i in items if str(i["source_id"]) not in project_source_ids]
        if bad:
            return httpx.Response(400, json={"code": 10400, "message": f"以下 source 不属于该项目：{bad}"})
        saved = deleted = 0
        defaults = {
            "original_text": "",
            "original_family_key": None,
            "original_dsig": None,
            "original_auto": False,
            "weight": "R",
            "replacement_family_key": None,
            "replacement_dsig": None,
            "replacement_weight": None,
            "replacement_manual": False,
        }
        for item in items:
            values = {key: item.get(key, default) if item.get(key) is not None or default is None else default
                      for key, default in defaults.items()}
            values["weight"] = str(values.get("weight") or "R")
            values["original_text"] = str(values.get("original_text") or "")
            values["original_auto"] = bool(values.get("original_auto"))
            values["replacement_manual"] = bool(values.get("replacement_manual"))
            key = (project_id, str(item["source_id"]), target_id)
            if all(values[k] == defaults[k] for k in defaults):
                if key in self.typeset:
                    self.typeset.pop(key)
                    deleted += 1
                continue
            row = self.typeset.setdefault(key, {})
            row.update({"source_id": str(item["source_id"]), "target_id": target_id, **values})
            saved += 1
        return httpx.Response(200, json={"message": "保存成功", "saved": saved, "deleted": deleted})

    # -- 项目字体清单 ------------------------------------------------------
    def _attach_project_fonts(self, request: httpx.Request, project_id: str) -> httpx.Response:
        if self._project(project_id) is None:
            return httpx.Response(404, json={"code": 10201, "message": "项目不存在"})
        body = json.loads(request.content or b"{}")
        fonts = body.get("fonts") or []
        if not fonts:
            return httpx.Response(400, json={"code": 2, "message": "fonts 必填"})
        bucket = self.project_fonts.setdefault(project_id, {})
        created = updated = 0
        for item in fonts:
            family = str(item.get("family") or "").strip()
            if not family:
                return httpx.Response(400, json={"code": 2, "message": "字体清单条目需要 family 名字"})
            dsig = str(item.get("dsig") or "").strip()
            key = dsig or f"family:{_norm_family(item.get('family_key') or family)}"
            if key in bucket:
                updated += 1
            else:
                created += 1
                bucket[key] = {
                    "dsig": dsig,
                    "family": family,
                    "family_key": str(item.get("family_key") or ""),
                    "taxonomy": int(item.get("taxonomy") or 0),
                    "kana_class": int(item.get("kana_class") or 0),
                    "script_scope": int(item.get("script_scope") or 0),
                    "weight_range": list(item.get("weight_range") or item.get("weights") or []),
                }
        return httpx.Response(
            200,
            json={"message": "已写入项目字体清单", "created": created, "updated": updated, "fonts": list(bucket.values())},
        )

    def _list_project_fonts(self, project_id: str) -> httpx.Response:
        if self._project(project_id) is None:
            return httpx.Response(404, json={"code": 10201, "message": "项目不存在"})
        return httpx.Response(200, json={"fonts": list(self.project_fonts.get(project_id, {}).values())})
