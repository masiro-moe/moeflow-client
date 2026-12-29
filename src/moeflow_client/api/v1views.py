"""把本地 SQLite 行投影成**与线上 `/v1` 同构**的 JSON（给 frontend-v2 直接消费）。

## 为什么是后端做投影，而不是前端做适配

工作页（`ImageViewer` / 4 个模式 / 一步撤回 / redux-saga）说的是**服务端契约**：
`my_translation`、`translations[]`、`proofread_content`、`selected`、`user` /
`proofreader` / `selector`、`target`、`vertices_unit`、`x = 上边中点`……
如果在 React 里重写一遍映射，就会有两份语义，页面一改就漂移，而且网页版与客户端
会越来越不像。这里只做"**形状翻译**"：数据读写仍然落本地 SQLite
（`source` / `translation` 表），字段名/语义照抄 backend-v1 的 `to_api()`。

## 本地 ID 与线上 ID 的区别（前端按形态分流）

* 本地：`p_<ULID>` / `f_<ULID>` / `s_<ULID>` / `t_<ULID>`（`ids.py`）
* 线上：24 位 hex ObjectId

本模块**只输出本地 ID**，绝不生成 ObjectId；`target.id` 用 `t_<ULID 风格>`
（`local_target_id(pid, lang)`，由 项目 id + 语言 code 确定性派生，**无连字符**）。
语言 code 仍在 `language.code`（如 `zh-CN`）；`translation.target_language`
存的是语言 code，不是 target id。

⚠️ **为什么 target.id 不能直接用语言 code**：工作页路由是
`/image-translator/:fileID-:targetID`（react-router v5 的 `:fileID` 是**贪婪**匹配，
按最后一个 `-` 切）。线上 `target.id` 是 24 位 hex ObjectId（无 `-`），所以
`fid-zh-Hans` 能正确切成 `fid` / `zh-Hans`；但本地若把 target.id 设成 `zh-CN`，
`f_…-zh-CN` 会被切成 `f_…-zh` / `CN` → 文件/来源接口 400 → 工作页白屏
（2026-12-22 实测踩到）。因此本地 target.id 与线上一样使用**不含 `-` 的不透明 id**。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from ..ids import PREFIX_FILE, PREFIX_PROJECT, PREFIX_SOURCE, PREFIX_TRANSLATION
from ..models import API_PREFIX

__all__ = [
    "LOCAL_USER_ID",
    "LOCAL_TEAM_ID",
    "LOCAL_PROJECT_SET_ID",
    "language_obj",
    "language_catalog",
    "local_user",
    "local_role",
    "local_team",
    "local_project_set",
    "iso_time",
    "project_target_languages",
    "local_target_id",
    "target_api",
    "target_light",
    "project_api",
    "file_api",
    "file_base_api",
    "source_base_api",
    "source_api",
    "translation_api",
    "image_url",
]

# 本地"当前用户"：桌面客户端不需要登录，译文/校对/选定都记在这个虚拟账号上。
# 前端 `index.tsx` 在客户端模式下把 redux user 设成同一个 id（`isMyTranslation` 才成立）。
LOCAL_USER_ID = "local-user"
LOCAL_TEAM_ID = "local-team"
LOCAL_PROJECT_SET_ID = "local-project-set"

# ---------------------------------------------------------------------------
# 语言目录（与 backend-v1 `SYSTEM_LANGUAGES_DATA` 同名同义）
# ---------------------------------------------------------------------------
# 目标语言目录：本地项目存语言 code。
# task-256：中文变体只保留 3 个 canonical（zh-CN / zh-HK / zh-TW）；旧数据里的
# zh-Hans / zh-Hant / zh-Hant-HK / zh-MO 等别名**不迁移数据**（旧项目仍显示正确中文名），
# 但不再出现在 `/v1/languages` 的可选目录里（catalog 按别名归一去重）。
# （target.id 另由 `local_target_id(pid, code)` 派生，见上；这里的 code 是语言 code。）
_LANGUAGE_META: dict[str, tuple[str, str, bool, int]] = {
    "ja": ("Japanese", "日语", True, 10),
    "en": ("English", "英语", False, 20),
    "ko": ("Korean", "韩语", True, 30),
    "zh-CN": ("Chinese (Simplified)", "中文（简体）", True, 40),
    "zh-HK": ("Chinese (Traditional, Hong Kong)", "中文（繁体·香港）", True, 50),
    "zh-TW": ("Chinese (Traditional)", "中文（繁体）", True, 60),
    # 别名（旧项目数据 / 旧链接显示用；不进 canonical 列表）
    "zh-Hans": ("Chinese (Simplified)", "中文（简体）", True, 40),
    "zh-Hant": ("Chinese (Traditional)", "中文（繁体）", True, 60),
}
#: 新建项目 / 目标语言下拉里给的语言（canonical code；中文只有 简体 / 香港繁 / 台湾繁）
_CANONICAL_CODES = ("ja", "zh-CN", "zh-HK", "zh-TW", "en", "ko")

#: 中文变体别名 → canonical code（大小写 / `_` / `-` 归一化后匹配）
_LANGUAGE_ALIASES: dict[str, str] = {
    "zh-hans": "zh-CN",
    "zh-hans-cn": "zh-CN",
    "zh-hans-sg": "zh-CN",
    "zh-cn": "zh-CN",
    "zh-sg": "zh-CN",
    "zh-chs": "zh-CN",
    "zh-hant": "zh-TW",
    "zh-hant-tw": "zh-TW",
    "zh-tw": "zh-TW",
    "zh-cht": "zh-TW",
    "zh-hant-hk": "zh-HK",
    "zh-hant-mo": "zh-HK",
    "zh-hk": "zh-HK",
    "zh-mo": "zh-HK",
}


def canonical_language_code(code: str | None) -> str:
    """中文变体别名 → canonical 三选一（``zh-CN`` / ``zh-HK`` / ``zh-TW``）；其它 code 原样返回。

    * 旧数据 `zh-Hans` → `zh-CN`、`zh-Hant` → `zh-TW`、`zh-Hant-HK` / `zh-MO` → `zh-HK`；
    * 仅用于「可选目录去重 / 创建目标语言校验 / 判断是否已存在」等**比较**；
      **不改库里已有 project.target_languages_json / translation.target_language 数据**。
    """
    raw = (code or "").strip()
    norm = raw.replace("_", "-").lower()
    if not norm:
        return raw
    if norm in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[norm]
    if norm.startswith(("zh-hans-", "zh-cn-", "zh-sg-")):
        return "zh-CN"
    if norm.startswith(("zh-hant-hk-", "zh-hant-mo-", "zh-hk-", "zh-mo-")):
        return "zh-HK"
    if norm.startswith(("zh-hant-", "zh-tw-")):
        return "zh-TW"
    return raw


def language_obj(code: str) -> dict[str, Any]:
    """`Language.to_api()` 同构；未知 code 也给出可显示的名字（不抛错）。

    旧项目里 target_language=zh-Hans 等别名时，按 canonical 的 meta 显示（如「中文（简体）」），
    但 `code` / `id` 保持原样（不改旧数据）。
    """
    meta = _LANGUAGE_META.get(code) or _LANGUAGE_META.get(
        canonical_language_code(code)
    )
    if meta is None:
        meta = (code, code, False, 999)
    en_name, lo_name, no_space, sort = meta
    return {
        "id": code,
        "en_name": en_name,
        "lo_name": lo_name,
        "i18n_name": lo_name,
        "no_space": no_space,
        "code": code,
        "g_tra_code": code,
        "g_ocr_code": code,
        "sort": sort,
    }


def language_catalog(extra_codes: list[str] | None = None) -> list[dict[str, Any]]:
    """`GET /v1/languages`：canonical 列表 + 本地库里出现过的额外 code（别名归一 / 去重）。

    task-256：`zh-Hans` / `zh-Hant` 等别名不再作为额外选项出现
    （→ 已有 canonical 的 zh-CN / zh-TW / zh-HK）；非中文的额外 code 仍保留（兼容旧项目）。
    """
    codes: list[str] = list(_CANONICAL_CODES)
    seen = set(codes)
    for code in extra_codes or []:
        if not code:
            continue
        canonical = canonical_language_code(code)
        if canonical and canonical not in seen:
            codes.append(canonical)
            seen.add(canonical)
    return [language_obj(code) for code in codes]


# ---------------------------------------------------------------------------
# 本地虚拟用户 / 角色 / 团队（离线工作区没有账号体系，但前端要角色判权限）
# ---------------------------------------------------------------------------
#: 与 backend-v1 `ProjectPermission` 一致的权限 id（`can(project, perm)` 按 id 查）
_PROJECT_PERMISSION_NAMES: dict[int, str] = {
    1: "访问项目",
    5: "删除项目",
    10: "设置项目",
    15: "新建角色",
    20: "删除角色",
    101: "审核用户加入申请",
    105: "邀请用户",
    110: "删除用户",
    115: "修改用户角色",
    120: "修改用户备注",
    1010: "完结项目",
    1020: "上传图片",
    1030: "移动文件",
    1040: "修改图片名称",
    1050: "删除图片",
    1060: "导出翻译",
    1080: "新建图片标记",
    1090: "移动图片标记",
    1100: "删除图片标记",
    1110: "新增翻译",
    1120: "删除他人翻译",
    1130: "校对翻译",
    1140: "选定翻译",
    1150: "新增目标语言",
    1160: "修改目标语言",
    1170: "删除目标语言",
}


def local_user() -> dict[str, Any]:
    """`User.to_api()` 同构的本地虚拟用户（id 与前端 redux 里的 `LOCAL_USER_ID` 一致）。"""
    return {
        "id": LOCAL_USER_ID,
        "name": "本地译者",
        "signature": "桌面客户端 · 本地工作区（未上传）",
        "avatar": "",
        "has_avatar": False,
        "locale": {"id": "zh-CN", "name": "简体中文", "intro": "Simplified Chinese"},
        "admin": False,
    }


def local_role() -> dict[str, Any]:
    """`ProjectRole.to_api()` 同构：本地项目 = 本地所有者，拥有全部项目权限。"""
    return {
        "id": "local-role-owner",
        "name": "本地所有者",
        "level": 500,
        "system": True,
        "system_code": "creator",
        "permissions": [
            {"id": pid, "name": name, "intro": ""} for pid, name in _PROJECT_PERMISSION_NAMES.items()
        ],
        "create_time": iso_time(0),
    }


def local_team() -> dict[str, Any]:
    """`Team.to_api()` 的最小子集（ProjectItem / 设置页只用到 name 等少量字段）。"""
    return {
        "id": LOCAL_TEAM_ID,
        "name": "本地工作区",
        "intro": "桌面客户端本地项目（离线；上传后才会出现在线上团队）",
        "avatar": "",
        "has_avatar": False,
        "user_count": 1,
        "max_user": 1,
        "status": 0,
        "role": local_role(),
        "auto_become_team_admin": False,
        "create_time": iso_time(0),
        "edit_time": iso_time(0),
    }


#: task-166：本地项目集（基础信息 / 默认目标语言）在 workspace_meta 的 key（客户端 SQLite）
LOCAL_PROJECT_SET_PROFILE_KEY = "local_project_set_profile"
LOCAL_PROJECT_SET_DEFAULT_LANGUAGES_KEY = "local_project_set_default_languages"


def _meta_json(db: Any, key: str, default: Any) -> Any:
    """读 workspace_meta 的 JSON 值（缺省 / 脏数据 → default；老 db 无 get_meta → default）。"""
    try:
        raw = db.get_meta(key)
    except Exception:  # pragma: no cover - duck type 兜底
        return default
    if not raw:
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def local_project_set(db: Any = None, set_id: str | None = None) -> dict[str, Any]:
    """`ProjectSet.to_api()` 的最小子集（task-295 多本地项目集：读 `local_project_set` 表）。

    - `set_id` 缺省 = 默认项目集 `local-project-set`；传入其它 id 时从表读（不存在 → 回退默认静态值）。
    - 旧库兼容：表不存在/读取失败时回退旧的 workspace_meta `local_project_set_profile` /
      `local_project_set_default_languages`（与 task-166 一样）。
    - 不传 db：默认静态值。
    """
    target_id = set_id or LOCAL_PROJECT_SET_ID
    data: dict[str, Any] = {
        "id": target_id,
        "name": "本地",
        "intro": "",
        "default": target_id == LOCAL_PROJECT_SET_ID,
        "default_target_languages": [],
        "create_time": iso_time(0),
        "edit_time": iso_time(0),
    }
    if db is None:
        return data
    try:
        from . import local_project_sets as lps
        lps.ensure_table(db)
        row = db.query_one("SELECT * FROM local_project_set WHERE id = ?", (target_id,))
        if row is not None:
            return lps._row_to_api(row)
        if target_id != LOCAL_PROJECT_SET_ID:
            return data
    except Exception:  # noqa: BLE001 - 旧库/表缺失回退
        pass
    # 旧兼容：workspace_meta
    profile = _meta_json(db, LOCAL_PROJECT_SET_PROFILE_KEY, {})
    if isinstance(profile, dict):
        name = profile.get("name")
        if isinstance(name, str) and name.strip():
            data["name"] = name.strip()
        intro = profile.get("intro")
        if isinstance(intro, str):
            data["intro"] = intro
    langs = _meta_json(db, LOCAL_PROJECT_SET_DEFAULT_LANGUAGES_KEY, [])
    if isinstance(langs, list):
        data["default_target_languages"] = [
            str(x) for x in langs if isinstance(x, str) and x.strip()
        ]
    return data


# ---------------------------------------------------------------------------
# 时间 / 字段工具
# ---------------------------------------------------------------------------
def iso_time(ms: int | None) -> str:
    """epoch ms → ISO8601（UTC，带 +00:00）—— `create_time` / `edit_time` 的线上格式。"""
    if ms is None:
        return iso_time(0)
    return datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc).isoformat()


def image_url(fid: str) -> str:
    """本地原图地址（同源，直连本地 FastAPI；不经过任何反代）。"""
    return f"{API_PREFIX}/workspace/files/{fid}/image"


def project_target_languages(row: sqlite3.Row) -> list[str]:
    try:
        parsed = json.loads(row["target_languages_json"] or "[]")
    except (json.JSONDecodeError, KeyError, IndexError):  # pragma: no cover - 脏数据兜底
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x) for x in parsed if str(x).strip()]


def _one(db, sql: str, params: tuple = ()) -> sqlite3.Row | None:
    return db.query_one(sql, params)


def _count(db, sql: str, params: tuple = ()) -> int:
    row = db.query_one(sql, params)
    return int(row[0]) if row is not None else 0


def _translated_count(db, *, pid: str | None = None, fid: str | None = None, lang: str) -> int:
    """某目标语言下「有译文/校对内容」的原文数（= 服务器 translated_source_count 口径）。"""
    where = "t.target_language = ? AND (TRIM(t.content) != '' OR TRIM(t.proofread_content) != '')"
    params: list[Any] = [lang]
    if fid is not None:
        where += " AND s.fid = ?"
        params.append(fid)
    elif pid is not None:
        where += " AND f.pid = ?"
        params.append(pid)
    return _count(
        db,
        "SELECT COUNT(DISTINCT t.slid) FROM translation t "
        "JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid WHERE " + where,
        tuple(params),
    )


def _checked_count(db, *, pid: str | None = None, fid: str | None = None, lang: str) -> int:
    """某目标语言下已选定的原文数（= 服务器 checked_source_count 口径）。"""
    where = "t.target_language = ? AND t.selected = 1"
    params: list[Any] = [lang]
    if fid is not None:
        where += " AND s.fid = ?"
        params.append(fid)
    elif pid is not None:
        where += " AND f.pid = ?"
        params.append(pid)
    return _count(
        db,
        "SELECT COUNT(DISTINCT t.slid) FROM translation t "
        "JOIN source s ON s.slid = t.slid JOIN file f ON f.fid = s.fid WHERE " + where,
        tuple(params),
    )


# ---------------------------------------------------------------------------
# 投影
# ---------------------------------------------------------------------------
# Crockford Base32（与 `ids.py` 同字母表；去掉 I/L/O/U）
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def local_target_id(pid: str, lang: str) -> str:
    """本地目标 ID：`t_` + 26 位 Crockford Base32（无连字符，确定性派生）。

    由 `(项目 id, 语言 code)` 哈希得到：同一个项目的同一个目标语言永远同一个 id，
    不需要落库（`project.target_languages_json` 只存语言 code）。
    """
    digest = hashlib.sha256(f"{pid}\x00{lang}".encode("utf-8")).digest()
    n = int.from_bytes(digest[:16], "big")
    chars: list[str] = []
    for _ in range(26):
        chars.append(_CROCKFORD[n & 31])
        n >>= 5
    return "t_" + "".join(reversed(chars))


def target_light(lang: str, pid: str = "") -> dict[str, Any]:
    """嵌在 translation 里的 target：不计数的轻量版（`Target.to_api()` 同构）。"""
    return {
        "id": local_target_id(pid, lang) if pid else lang,
        "language": language_obj(lang),
        "translated_source_count": 0,
        "checked_source_count": 0,
        "create_time": iso_time(0),
        "edit_time": iso_time(0),
        "intro": "",
    }


def target_api(db, pid: str, lang: str) -> dict[str, Any]:
    """`Target.to_api()` 同构；`id` = 本地目标 ID（`t_<ULID 风格>`，无连字符）。"""
    row = _one(db, "SELECT created_at, updated_at FROM project WHERE pid = ?", (pid,))
    ts = int(row["updated_at"]) if row is not None else 0
    return {
        "id": local_target_id(pid, lang),
        "language": language_obj(lang),
        "translated_source_count": _translated_count(db, pid=pid, lang=lang),
        "checked_source_count": _checked_count(db, pid=pid, lang=lang),
        "create_time": iso_time(ts),
        "edit_time": iso_time(ts),
        "intro": "",
    }


def _project_set_of(db: Any, row: sqlite3.Row) -> dict[str, Any]:
    """项目归属的本地项目集（task-295）：project_set_sid 缺失/失效 → 默认集。"""
    try:
        from . import local_project_sets as lps
        sid = lps.effective_set_id_for_project(row, db)
        return local_project_set(db, sid)
    except Exception:  # noqa: BLE001
        return local_project_set(db)


def project_api(db, row: sqlite3.Row) -> dict[str, Any]:
    """`Project.to_api()` 同构。本地项目 = 用户自己在本地建的项目（role = 所有者）。"""
    pid = row["pid"]
    langs = project_target_languages(row)
    source_count = _count(
        db,
        "SELECT COUNT(*) FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ?",
        (pid,),
    )
    translated = sum(_translated_count(db, pid=pid, lang=lang) for lang in langs)
    checked = sum(_checked_count(db, pid=pid, lang=lang) for lang in langs)
    return {
        "group_type": "project",
        "id": pid,
        "name": row["name"],
        "intro": row["intro"] or "",
        "has_avatar": False,
        "avatar": "",
        "max_user": 1,
        "status": 0,  # PROJECT_STATUS.WORKING：本地不做"完结"流程
        "user_count": 1,
        "default_role": "local-role-owner",
        "allow_apply_type": 0,
        "application_check_type": 0,
        "is_need_check_application": False,
        "role": local_role(),  # 本地所有者：全部项目权限 → 4 个模式都能用
        "auto_become_project_admin": False,
        "create_time": iso_time(row["created_at"]),
        "edit_time": iso_time(row["updated_at"]),
        "source_language": language_obj(row["source_language"]),
        "target_languages": langs,
        "target_count": len(langs),
        "source_count": source_count,
        "translated_source_count": translated,
        "checked_source_count": checked,
        # 本地没有 Labelplus 导入流程：直接 SUCCEEDED，ProjectFiles 才会进文件列表
        "import_from_labelplus_status": 2,
        "import_from_labelplus_percent": 100,
        "import_from_labelplus_error_type": 0,
        "import_from_labelplus_error_type_name": "",
        "team": local_team(),
        # task-295：按项目归属项目集（project.project_set_sid；空/失效 → 默认集）返回项目集对象
        "project_set": _project_set_of(db, row),
        # task-300：项目模式/绑定（前端「已绑定线上」Tag、AutomationBar 对本地 mirrored 调 sync-local 用）。
        # 本地项目列表（_local_projects_only）只含 local_only + uploaded_local=1 的 mirrored；
        # uploaded_local 以 0/1 返回（与 SQLite 一致；前端按 Boolean(...) 判断）。
        "mode": str(row["mode"] or "local_only") if _row_has(row, "mode") else "local_only",
        "sid": (str(row["sid"]) if row["sid"] is not None else None) if _row_has(row, "sid") else None,
        "uploaded_local": int(row["uploaded_local"] or 0) if _row_has(row, "uploaded_local") else 0,
    }


def _row_has(row: Any, key: str) -> bool:
    """sqlite3.Row 不支持 `in` 判断列是否存在 → 用 keys()（dict 也行）。"""
    try:
        return key in row.keys()
    except Exception:  # noqa: BLE001
        return False


def file_base_api(row: sqlite3.Row) -> dict[str, Any]:
    """`File.to_api()` 同构（不含 per-target 计数）。"""
    fid = row["fid"]
    url = image_url(fid)
    parent = row["parent_fid"] or ""
    return {
        "id": fid,
        "name": row["name"],
        "save_name": row["name"],
        "type": row["type"],
        "source_count": 0,
        "translated_source_count": 0,
        "checked_source_count": 0,
        "file_not_exist_reason": 0,
        "safe_status": 4,  # FILE_SAFE_STATUS.SAFE（本地文件不做线上安全检测）
        "parse_status": 4,  # PARSE_STATUS.PARSE_SUCCEEDED
        "parse_error_type": 0,
        "parse_error_type_detail_name": "",
        "parse_status_detail_name": "解析成功",
        "parent_id": parent or None,
        "url": url,
        "cover_url": url,
        "safe_check_url": url,
        "image_ocr_percent": 0,
        "image_ocr_percent_detail_name": "",
    }


def file_api(db, row: sqlite3.Row, target: str | None = None) -> dict[str, Any]:
    """`File.to_api()` + 当前页的原文/翻译计数（target = 语言 code 时有值）。

    ⚠️ **带 `target` 时必须同时给 `file_target_cache`** —— 网页版 `ProjectFileListAPI.get`
    在带 target 时给每个文件塞 `file_target_cache: {id, translated_source_count,
    checked_source_count}`；前端 `FileItem` 在 `hasTarget` 时直接读
    `file.fileTargetCache.translatedSourceCount`（非可选），缺了会整页白屏
    （2026-12-22 实测的客户端「点项目白屏」根因）。
    """
    fid = row["fid"]
    data = file_base_api(row)
    data["source_count"] = _count(db, "SELECT COUNT(*) FROM source WHERE fid = ?", (fid,))
    if target:
        translated = _translated_count(db, fid=fid, lang=target)
        checked = _checked_count(db, fid=fid, lang=target)
        data["translated_source_count"] = translated
        data["checked_source_count"] = checked
        # 本地没有 FileTargetCache 表：用 `fid:target` 作稳定 id；计数与上面一致
        data["file_target_cache"] = {
            "id": f"{fid}:{target}",
            "translated_source_count": translated,
            "checked_source_count": checked,
        }
    return data


def _vertices_of(row: sqlite3.Row) -> list[float]:
    raw = row["vertices_json"] or "[]"
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):  # pragma: no cover - 脏数据兜底
        return []
    if isinstance(parsed, list) and len(parsed) == 8:
        try:
            return [float(v) for v in parsed]
        except (TypeError, ValueError):  # pragma: no cover
            return []
    return []


def source_base_api(row: sqlite3.Row) -> dict[str, Any]:
    """`Source.to_api()` 同构：`vertices` + `vertices_unit`（1=归一化 / 0=无框）。"""
    vertices = _vertices_of(row)
    return {
        "id": row["slid"],
        "content": row["content"] or "",
        "x": float(row["x"]),
        "y": float(row["y"]),
        "position_type": int(row["position_type"]),
        # task-305：手动横竖排（NULL=自动跟随框 bbox；'horizontal' | 'vertical'）。
        # 前端 toLowerCamelCase → `textDirection`；exportData 的 buildExportLabelBox 也接受该字段。
        "text_direction": _text_direction_of(row),
        "machine": bool(row["machine"]),
        "vertices": vertices,
        "vertices_unit": 1 if vertices else 0,
    }


_TEXT_DIRECTIONS = ("horizontal", "vertical")


def _text_direction_of(row: sqlite3.Row) -> str | None:
    """读 source.text_direction（旧库可能还没补列 → 当 NULL；脏值 → NULL）。"""
    try:
        raw = row["text_direction"]
    except (IndexError, KeyError):  # pragma: no cover - 未迁移旧库兜底
        return None
    value = str(raw or "").strip().lower()
    return value if value in _TEXT_DIRECTIONS else None


def translation_api(db, row: sqlite3.Row, pid: str | None = None) -> dict[str, Any]:
    """`Translation.to_api()` 同构；本地所有译文都属于虚拟用户 `local-user`。"""
    lang = row["target_language"]
    if pid is None:
        # 译文行的 target 子对象要带本地目标 id（需要项目 id 才能派生）
        prow = _one(
            db,
            "SELECT f.pid AS pid FROM source s JOIN file f ON f.fid = s.fid WHERE s.slid = ?",
            (row["slid"],),
        )
        pid = prow["pid"] if prow is not None else ""
    content = row["content"] or ""
    proofread = row["proofread_content"] or ""
    selected = bool(row["selected"])
    ts = iso_time(row["updated_at"])
    return {
        "source_id": row["slid"],
        "id": row["tlid"],
        "mt": False,
        "content": content,
        "user": local_user(),
        "proofread_content": proofread,
        "proofreader": local_user() if proofread else None,
        "selected": selected,
        "selector": local_user() if selected else None,
        "create_time": ts,
        "edit_time": ts,
        "target": target_light(lang, pid),
    }


def source_api(db, row: sqlite3.Row, target_lang: str | None) -> dict[str, Any]:
    """`File.to_translator()` 里单条 source 的形状：base + 我的译文 / 其他语言标记。

    本地只有"我的译文"一条（`(slid, target_language)` 唯一）：放进 `my_translation`；
    `translations` 恒为空数组（等于服务器上"没有别人的译文"）。
    """
    slid = row["slid"]
    data = source_base_api(row)
    data["translations"] = []
    data["tips"] = []
    data["has_other_language_translation"] = False
    if target_lang:
        trow = _one(
            db,
            "SELECT * FROM translation WHERE slid = ? AND target_language = ?",
            (slid, target_lang),
        )
        if trow is not None:
            data["my_translation"] = translation_api(db, trow)
        other = _one(
            db,
            "SELECT 1 AS one FROM translation WHERE slid = ? AND target_language != ? LIMIT 1",
            (slid, target_lang),
        )
        data["has_other_language_translation"] = other is not None
    return data


# 供 API 层复用的 ID 前缀常量（防止各文件散落字符串）
PREFIX_IDS = {
    "project": PREFIX_PROJECT,
    "file": PREFIX_FILE,
    "source": PREFIX_SOURCE,
    "translation": PREFIX_TRANSLATION,
}
