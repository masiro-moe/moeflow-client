# -*- coding: utf-8 -*-
"""术语库本地 API（``/local/v1``，task-46）：A/B/C 镜像线上 v1 + D 候选 + 同步/上下文/映射。

与线上契约同构（详见 ``terms/README`` 与 ``REPORT-term-local-backend.md``）：
- 错误体 ``{code: <数字>, message, detail?, hint?, conflicts?, reason?}``；HTTP 404/409/422/403；
- 所有写操作本地直接生效（本地模式可写；``origin=online_mirror`` 集/方案只读 → 403/7017）；
- 写后 ``dirty=1`` 并尝试入 ``term_outbox``（仅当项目已绑定线上/项目集已映射）；
- 在线项目工作区（client 的 ``/client/online``）不走本 API：前端直接 ``/api/v1`` 线上接口。

路由分组：
- A1–A9：``/projects/{pid}/term-sets*``、``.../terms*``、``.../terms:batch``
- B1–B4：``/projects/{pid}/term-candidates|term-selections|glossary``
- C1–C7：``/teams/local-team/project-sets/{psid}/term-sets|term-schemes*``
- D1–D8：``/projects/{pid}/term-proposals*``
- 同步：``/terms/contexts|sync-status|sync|mapping|conflicts/{id}:resolve``
"""
from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Body, Depends, Request

from ..db import Database
from ..errors import ApiError
from ..terms import service as svc
from ..terms import sync as term_sync
from ..terms.errors import TermError
from ..terms.normalize import DEFAULT_TEAM_ID, MAX_PROPOSALS_PER_BATCH
from ..upload.server import ServerClient, ServerError
from .deps import get_db

router = APIRouter(tags=["term-library"])


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _api(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """执行 service 函数并映射错误（TermError → 数值 code；ServerError → 502）。"""
    try:
        return fn(*args, **kwargs)
    except TermError as exc:
        raise ApiError(exc.status_code, exc.code, exc.message, **exc.extra) from exc
    except ServerError as exc:
        body = exc.body if isinstance(exc.body, dict) else {}
        message = str(body.get("message") or "线上请求失败")
        raise ApiError(
            502,
            "ONLINE_REQUEST_FAILED",
            f"线上请求失败（{exc.status_code}）：{message}",
            online_status=exc.status_code,
            online_code=exc.code,
        ) from exc


def _body(body: Any) -> dict[str, Any]:
    return body if isinstance(body, dict) else {}


def _require_local_team(team_id: str) -> None:
    if str(team_id) != DEFAULT_TEAM_ID:
        raise ApiError(404, 4001, f"团队不存在（本地仅支持 {DEFAULT_TEAM_ID}）")


def _data_dir(request: Request) -> Any:
    settings = getattr(request.app.state, "settings", None)
    return getattr(settings, "data_dir", None)


def _sync_client(request: Request) -> Any:
    """同步用上游客户端：优先 app.state.term_sync_client_factory（测试可注入），
    否则用已配置/已登录的 ServerConfig + 上传通道 transport。未登录 → None（仅本地）。"""
    factory = getattr(request.app.state, "term_sync_client_factory", None)
    if callable(factory):
        try:
            return factory()
        except Exception as exc:  # noqa: BLE001
            raise ApiError(502, "ONLINE_CLIENT_INIT_FAILED", f"同步客户端初始化失败: {exc}") from exc
    cfg = getattr(request.app.state, "server", None)
    if cfg is None or not getattr(cfg, "configured", False) or not getattr(cfg, "token", None):
        return None
    return ServerClient(cfg, transport=getattr(request.app.state, "upload_transport", None))


def _parse_int(value: Any, *, field: str, default: int, minimum: int = 0, maximum: int | None = None) -> int:
    if value is None or value == "":
        return default
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise ApiError(422, 111, f"{field} 必须是整数", field=field) from None
    if number < minimum:
        number = minimum
    if maximum is not None and number > maximum:
        number = maximum
    return number


def _parse_bool_query(value: Any, *, default: bool = True) -> bool:
    if value is None or value == "":
        return default
    return str(value).strip().lower() not in ("false", "0", "no", "off")


# ---------------------------------------------------------------------------
# A1–A4 项目术语集
# ---------------------------------------------------------------------------


@router.get("/projects/{pid}/term-sets")
def list_term_sets(
    pid: str,
    target_language: str | None = None,
    db: Database = Depends(get_db),
) -> list[dict[str, Any]]:
    return _api(svc.list_term_sets, db, pid, target_language=target_language)


@router.post("/projects/{pid}/term-sets")
def create_term_set(
    pid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return _api(svc.create_term_set, db, pid, _body(body))


@router.put("/projects/{pid}/term-sets/{tsid}")
def update_term_set(
    pid: str,
    tsid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return _api(svc.update_term_set, db, tsid, _body(body), pid=pid)


@router.delete("/projects/{pid}/term-sets/{tsid}")
def delete_term_set(pid: str, tsid: str, db: Database = Depends(get_db)) -> dict[str, Any]:
    return _api(svc.delete_term_set, db, tsid, pid=pid)


# ---------------------------------------------------------------------------
# A5–A9 项目术语条目
# ---------------------------------------------------------------------------


@router.get("/projects/{pid}/term-sets/{tsid}/terms")
def list_terms(
    pid: str,
    tsid: str,
    q: str | None = None,
    enabled: str | None = None,
    db: Database = Depends(get_db),
) -> list[dict[str, Any]]:
    enabled_filter: bool | None = None
    if enabled is not None and enabled != "":
        lowered = enabled.strip().lower()
        if lowered in ("true", "1", "yes"):
            enabled_filter = True
        elif lowered in ("false", "0", "no"):
            enabled_filter = False
        else:
            raise ApiError(422, 111, "enabled 只能是 true 或 false", field="enabled")
    return _api(svc.list_entries, db, tsid, q=q, enabled=enabled_filter, pid=pid)


@router.post("/projects/{pid}/term-sets/{tsid}/terms")
def create_term(
    pid: str,
    tsid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return _api(svc.create_entry, db, tsid, _body(body), pid=pid)


@router.put("/projects/{pid}/term-sets/{tsid}/terms:batch")
def batch_replace_terms(
    pid: str,
    tsid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    payload = _body(body)
    if "terms" not in payload:
        raise ApiError(422, 111, "缺少 terms 数组", field="terms")
    return _api(svc.replace_entries, db, tsid, payload.get("terms"), pid=pid)


@router.put("/projects/{pid}/term-sets/{tsid}/terms/{teid}")
def update_term(
    pid: str,
    tsid: str,
    teid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return _api(svc.update_entry, db, teid, _body(body), tsid=tsid)


@router.delete("/projects/{pid}/term-sets/{tsid}/terms/{teid}")
def delete_term(pid: str, tsid: str, teid: str, db: Database = Depends(get_db)) -> dict[str, Any]:
    return _api(svc.delete_entry, db, teid, tsid=tsid)


# ---------------------------------------------------------------------------
# B1–B4 候选来源 / 显式引用 / 生效术语
# ---------------------------------------------------------------------------


@router.get("/projects/{pid}/term-candidates")
def get_term_candidates(
    pid: str, target: str | None = None, db: Database = Depends(get_db)
) -> dict[str, Any]:
    return _api(svc.build_term_candidates, db, pid, target)


@router.get("/projects/{pid}/term-selections")
def get_term_selections(
    pid: str, target: str | None = None, db: Database = Depends(get_db)
) -> dict[str, Any]:
    return _api(svc.get_term_selections, db, pid, target)


@router.put("/projects/{pid}/term-selections")
def put_term_selections(
    pid: str,
    target: str | None = None,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    payload = _body(body)
    return _api(
        svc.replace_term_selections,
        db,
        pid,
        target,
        payload.get("term_set_ids", []),
        payload.get("term_scheme_ids", []),
    )


@router.get("/projects/{pid}/glossary")
def get_glossary(
    pid: str, target: str | None = None, db: Database = Depends(get_db)
) -> dict[str, Any]:
    return _api(svc.resolve_effective_glossary, db, pid, target)


# ---------------------------------------------------------------------------
# C1–C7 项目集：已同步术语集 / 继承 / 术语方案
# ---------------------------------------------------------------------------


@router.get("/teams/{team_id}/project-sets/{psid}/term-sets")
def list_project_set_term_sets(
    team_id: str,
    psid: str,
    target_language: str | None = None,
    db: Database = Depends(get_db),
) -> list[dict[str, Any]]:
    _require_local_team(team_id)
    return _api(svc.list_synced_term_sets, db, psid, target_language=target_language)


@router.put("/teams/{team_id}/project-sets/{psid}/term-sets/{tsid}/inherit")
def put_term_set_inherit(
    team_id: str,
    psid: str,
    tsid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    _require_local_team(team_id)
    payload = _body(body)
    if "inherit_to_all_projects" not in payload:
        raise ApiError(422, 111, "缺少 inherit_to_all_projects", field="inherit_to_all_projects")
    return _api(
        svc.set_term_set_inherit,
        db,
        tsid,
        payload.get("inherit_to_all_projects"),
        team_id=team_id,
        project_set_sid=psid,
    )


@router.get("/teams/{team_id}/project-sets/{psid}/term-schemes")
def list_term_schemes(
    team_id: str,
    psid: str,
    target_language: str | None = None,
    db: Database = Depends(get_db),
) -> list[dict[str, Any]]:
    _require_local_team(team_id)
    return _api(svc.list_schemes, db, psid, target_language=target_language)


@router.post("/teams/{team_id}/project-sets/{psid}/term-schemes")
def create_term_scheme(
    team_id: str,
    psid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    _require_local_team(team_id)
    return _api(svc.create_scheme, db, psid, _body(body))


@router.get("/teams/{team_id}/project-sets/{psid}/term-schemes/{scid}")
def get_term_scheme(
    team_id: str, psid: str, scid: str, db: Database = Depends(get_db)
) -> dict[str, Any]:
    _require_local_team(team_id)
    return _api(svc.get_scheme, db, scid, project_set_sid=psid)


@router.put("/teams/{team_id}/project-sets/{psid}/term-schemes/{scid}")
def update_term_scheme(
    team_id: str,
    psid: str,
    scid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    _require_local_team(team_id)
    return _api(svc.update_scheme, db, scid, _body(body), project_set_sid=psid)


@router.delete("/teams/{team_id}/project-sets/{psid}/term-schemes/{scid}")
def delete_term_scheme(
    team_id: str, psid: str, scid: str, db: Database = Depends(get_db)
) -> dict[str, Any]:
    _require_local_team(team_id)
    return _api(svc.delete_scheme, db, scid, project_set_sid=psid)


# ---------------------------------------------------------------------------
# D1–D8 候选箱
# ---------------------------------------------------------------------------


@router.get("/projects/{pid}/term-proposals")
def list_term_proposals(
    pid: str,
    target_language: str | None = None,
    status: str | None = "pending",
    category: str | None = None,
    q: str | None = None,
    limit: str | None = "50",
    offset: str | None = "0",
    include_evidence: str | None = "true",
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    limit_value: int | None
    if limit is None or limit == "" or str(limit).strip().lower() == "all":
        limit_value = None
    else:
        # 与线上 MAX_PROPOSAL_LIST_LIMIT=200 对齐（task-66：客户端曾传 500，线上 400/111）
        limit_value = _parse_int(limit, field="limit", default=50, minimum=1, maximum=200)
    offset_value = _parse_int(offset, field="offset", default=0, minimum=0)
    status_value: str | None = None if status in (None, "", "all") else str(status)
    include = _parse_bool_query(include_evidence, default=True)
    return _api(
        svc.list_term_proposals,
        db,
        pid,
        target_language,
        status_value,
        category=category or None,
        q=q or None,
        limit=limit_value,
        offset=offset_value,
        include_evidence=include,
    )


@router.post("/projects/{pid}/term-proposals:ingest")
def ingest_term_proposals(
    pid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    payload = _body(body)
    target = payload.get("target_language")
    if not isinstance(target, str) or not target.strip():
        raise ApiError(422, 110, "缺少 target_language", field="target_language")
    if "items" in payload:
        items = payload.get("items")
    elif "terms" in payload:
        items = payload.get("terms")
    else:
        raise ApiError(422, 110, "缺少 items 数组", field="items")
    if items is None:
        items = []
    run_id = str(payload.get("run_id") or "").strip() or f"api-{int(time.time() * 1000)}"
    origin = payload.get("origin") if isinstance(payload.get("origin"), str) else "llm"
    result = _api(
        svc.ingest_llm_terms,
        db,
        pid,
        target,
        run_id,
        items,
        fid=payload.get("fid"),
        page=payload.get("page"),
        origin=origin or "llm",
        strict=True,
        source_language=payload.get("source_language") if isinstance(payload.get("source_language"), str) else None,
    )
    items_full: list[dict[str, Any]] = []
    for brief in result.get("proposals") or []:
        try:
            items_full.append(svc.get_proposal(db, pid, str(brief["id"]))["proposal"])
        except TermError:
            continue
    return {
        "message": "已聚合",
        "created": result["created"],
        "updated": result["updated"],
        "total": result["total"],
        "items": items_full,
        "proposals": result["proposals"],
        "invalid": result.get("invalid") or [],
    }


@router.post("/projects/{pid}/term-proposals:accept-batch")
def accept_term_proposals_batch(
    pid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    payload = _body(body)
    raw_ids = payload.get("ids")
    if raw_ids is None:
        raw_ids = payload.get("proposal_ids")
    if not isinstance(raw_ids, list):
        raise ApiError(422, 111, "ids 必须是数组", field="ids")
    if len(raw_ids) > MAX_PROPOSALS_PER_BATCH:
        raise ApiError(422, 111, f"一次最多处理 {MAX_PROPOSALS_PER_BATCH} 条候选", field="ids")
    ids: list[str] = []
    per_item: dict[str, dict[str, Any]] = {}
    for entry in raw_ids:
        if isinstance(entry, str):
            if entry.strip():
                ids.append(entry.strip())
        elif isinstance(entry, dict):
            tpid = entry.get("id") or entry.get("tpid")
            if not tpid:
                continue
            tpid = str(tpid)
            ids.append(tpid)
            overrides = {
                k: entry[k]
                for k in (
                    "term_set_id",
                    "target",
                    "category",
                    "aliases",
                    "relations",
                    "locked",
                    "gender",
                    "formality",
                    "note",
                    "conflict_policy",
                    "force",
                    "protect_human",
                )
                if k in entry
            }
            if overrides:
                per_item[tpid] = overrides
    conflict_policy = payload.get("conflict_policy") or "error"
    locked = payload.get("locked") if "locked" in payload else None
    return _api(
        svc.accept_proposals,
        db,
        pid,
        ids,
        target_language=payload.get("target_language") if isinstance(payload.get("target_language"), str) else None,
        term_set_id=payload.get("term_set_id"),
        conflict_policy=conflict_policy,
        locked=locked,
        force=bool(payload.get("force", False)),
        protect_human=bool(payload.get("protect_human", False)),
        per_item=per_item or None,
    )


@router.post("/projects/{pid}/term-proposals:reject-batch")
def reject_term_proposals_batch(
    pid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    payload = _body(body)
    raw_ids = payload.get("ids")
    if raw_ids is None:
        raw_ids = payload.get("proposal_ids")
    if not isinstance(raw_ids, list):
        raise ApiError(422, 111, "ids 必须是数组", field="ids")
    ids = [str(x) for x in raw_ids if isinstance(x, str) and x.strip()]
    reason = payload.get("reason") if isinstance(payload.get("reason"), str) else ""
    return _api(svc.reject_proposals, db, pid, ids, reason=reason)


@router.get("/projects/{pid}/term-proposals/{tpid}")
def get_term_proposal(pid: str, tpid: str, db: Database = Depends(get_db)) -> dict[str, Any]:
    return _api(svc.get_proposal, db, pid, tpid)


@router.put("/projects/{pid}/term-proposals/{tpid}")
def update_term_proposal(
    pid: str,
    tpid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return _api(svc.update_proposal, db, pid, tpid, _body(body))


@router.post("/projects/{pid}/term-proposals/{tpid}:accept")
def accept_term_proposal(
    pid: str,
    tpid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    payload = _body(body)
    locked = payload.get("locked") if "locked" in payload else None
    return _api(
        svc.accept_proposal,
        db,
        pid,
        tpid,
        term_set_id=payload.get("term_set_id"),
        target=payload.get("target"),
        category=payload.get("category"),
        aliases=payload.get("aliases"),
        relations=payload.get("relations"),
        locked=locked,
        gender=payload.get("gender"),
        formality=payload.get("formality"),
        note=payload.get("note"),
        conflict_policy=payload.get("conflict_policy") or "error",
        force=bool(payload.get("force", False)),
        protect_human=bool(payload.get("protect_human", False)),
    )


@router.post("/projects/{pid}/term-proposals/{tpid}:reject")
def reject_term_proposal(
    pid: str,
    tpid: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    payload = _body(body)
    reason = payload.get("reason") if isinstance(payload.get("reason"), str) else ""
    return _api(svc.reject_proposal, db, pid, tpid, reason=reason)


@router.post("/projects/{pid}/term-proposals/{tpid}:reopen")
def reopen_term_proposal(pid: str, tpid: str, db: Database = Depends(get_db)) -> dict[str, Any]:
    return _api(svc.reopen_proposal, db, pid, tpid)


# ---------------------------------------------------------------------------
# 同步 / 上下文 / 映射 / 冲突
# ---------------------------------------------------------------------------


@router.get("/terms/contexts")
def get_terms_contexts(request: Request, db: Database = Depends(get_db)) -> dict[str, Any]:
    return _api(term_sync.terms_contexts, db, _data_dir(request))


@router.get("/terms/sync-status")
def get_sync_status(
    request: Request,
    project_set_sid: str | None = None,
    pid: str | None = None,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return _api(
        term_sync.sync_status,
        db,
        _data_dir(request),
        pid=pid or None,
        project_set_sid=project_set_sid or None,
    )


@router.post("/terms/sync")
def post_terms_sync(
    request: Request,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    payload = _body(body)
    scope = str(payload.get("scope") or "all")
    if scope not in ("all", "project", "project_set"):
        raise ApiError(422, 111, "scope 只能是 all / project / project_set", field="scope")
    client = _sync_client(request)
    return _api(
        term_sync.run_sync,
        db,
        _data_dir(request),
        scope=scope,
        pid=payload.get("pid") or None,
        project_set_sid=payload.get("project_set_sid") or None,
        force=bool(payload.get("force", True)),
        client=client,
    )


@router.get("/terms/mapping")
def get_terms_mapping(
    request: Request,
    project_set_sid: str | None = None,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    data_dir = _data_dir(request)
    backfill: dict[str, Any] | None = None
    if data_dir is not None:
        try:
            backfill = _api(term_sync.backfill_project_set_online_map, db, data_dir)
        except ApiError:
            backfill = None
    psid = project_set_sid or None
    mapping = _api(term_sync.get_mapping, db, psid) if psid else None
    candidates = _api(term_sync.journal_destinations, db, data_dir) if data_dir is not None else []
    flat_candidates: list[dict[str, Any]] = []
    for group in candidates:
        for dest in group.get("destinations") or []:
            flat_candidates.append(
                {
                    "local_project_set_sid": group["local_project_set_sid"],
                    "online_team_id": dest["online_team_id"],
                    "online_project_set_id": dest["online_project_set_id"],
                    "project_count": dest.get("project_count", 0),
                    "pids": dest.get("pids", []),
                }
            )
    return {
        "project_set_sid": psid,
        "mapping": mapping,
        "mappings": _api(term_sync.list_mappings, db),
        "candidates": flat_candidates,
        "backfill": (
            {"updated": backfill["updated"], "ambiguous": backfill["ambiguous"], "kept_manual": backfill["kept_manual"]}
            if backfill
            else None
        ),
    }


@router.post("/terms/mapping")
def post_terms_mapping(
    request: Request,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    payload = _body(body)
    psid = str(payload.get("project_set_sid") or "").strip()
    if not psid:
        raise ApiError(422, 111, "project_set_sid 必填", field="project_set_sid")
    team_id = str(payload.get("team_id") or "").strip()
    online_psid = str(payload.get("project_set_id") or "").strip()
    name = payload.get("name") if isinstance(payload.get("name"), str) else None
    created = False
    if not online_psid:
        if not payload.get("create_if_missing"):
            raise ApiError(422, 111, "project_set_id 必填（或传 create_if_missing:true）", field="project_set_id")
        if not team_id:
            raise ApiError(422, 111, "create_if_missing 时 team_id 必填", field="team_id")
        client = _sync_client(request)
        if client is None:
            raise ApiError(422, "SERVER_NOT_CONFIGURED", "尚未登录/配置线上服务器，无法创建线上项目集")
        ps_name = name
        if not ps_name:
            row = db.query_one("SELECT name FROM local_project_set WHERE id = ?", (psid,))
            ps_name = str(row["name"]) if row is not None and row["name"] else "本地术语库"
        try:
            existing_sets = client.list_project_sets(team_id)
            found = next(
                (s for s in existing_sets if str(s.get("name") or "") == str(ps_name) and s.get("id")),
                None,
            )
            if found is not None:
                online_psid = str(found["id"])
            else:
                created_resp = client.create_project_set(team_id, str(ps_name))
                created_ps = created_resp.get("project_set") if isinstance(created_resp.get("project_set"), dict) else None
                online_psid = str((created_ps or {}).get("id") or created_resp.get("id") or "")
                created = True
                if not online_psid:
                    raise ApiError(502, "ONLINE_REQUEST_FAILED", "线上创建项目集未返回 id")
        except ServerError as exc:
            b = exc.body if isinstance(exc.body, dict) else {}
            raise ApiError(
                502,
                "ONLINE_REQUEST_FAILED",
                f"线上项目集创建失败（{exc.status_code}）：{b.get('message') or '未知错误'}",
                online_status=exc.status_code,
                online_code=exc.code,
            ) from exc
    if not team_id:
        raise ApiError(422, 111, "team_id 必填", field="team_id")
    mapping = _api(term_sync.upsert_mapping, db, psid, team_id, online_psid, source="manual", name=name)
    return {"ok": True, "mapping": mapping, "created": created}


@router.delete("/terms/mapping")
def delete_terms_mapping(
    project_set_sid: str | None = None,
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    if not project_set_sid:
        raise ApiError(422, 111, "project_set_sid 必填", field="project_set_sid")
    deleted = _api(term_sync.delete_mapping, db, project_set_sid)
    return {"ok": True, "deleted": bool(deleted), "project_set_sid": project_set_sid}


@router.post("/terms/conflicts/{conflict_id}:resolve")
def post_resolve_conflict(
    request: Request,
    conflict_id: str,
    body: dict[str, Any] | None = Body(default=None),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    payload = _body(body)
    choice = str(payload.get("choice") or "").strip()
    if choice not in ("local", "remote", "later"):
        raise ApiError(422, 111, "choice 只能是 local / remote / later", field="choice")
    client = _sync_client(request) if choice == "local" else None
    return _api(
        term_sync.resolve_conflict,
        db,
        conflict_id,
        choice,
        client=client,
        data_dir=_data_dir(request),
    )
