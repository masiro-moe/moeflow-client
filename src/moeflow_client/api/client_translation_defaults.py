"""客户端默认翻译语言（原文 / 目标语言）—— 本地 workspace_meta 存储。

用户 2026-12-28（round9）：
- 客户端「设置 → 模型（LLM）」顶部新增「翻译设置」：客户端默认原文语言 + 默认目标语言；
- 项目集设置里「继承站点设置」改为「继承客户端设置」；
- 默认目标语言必须同时含简体（zh-CN）与繁体（zh-TW）——即「站点语言设置（客户端界面）补充 繁中」。

存储（workspace_meta，不改表结构）::

    client_translation_defaults = {"source_language": "ja", "target_languages": ["zh-CN", "zh-TW"]}

未保存 / 损坏 / 非法（空目标语言、源语言混进目标语言）→ 回落内建默认::

    {"source_language": "ja", "target_languages": ["zh-CN", "zh-TW"]}

读取侧（GET、项目集兜底、本地电子书导入默认、新建本地项目）统一走
`get_client_translation_defaults` / `client_default_target_languages` /
`client_default_source_language`；写入只由 `PUT /local/v1/client/translation-defaults`
（`api/v1compat.py`）在校验后调用 `save_client_translation_defaults`。
"""

from __future__ import annotations

import json
from typing import Any

#: workspace_meta key（客户端 SQLite；只在本机，不上传）
CLIENT_TRANSLATION_DEFAULTS_KEY = "client_translation_defaults"

#: 客户端默认原文语言（与新建本地项目 / 电子书导入历史默认一致）
DEFAULT_SOURCE_LANGUAGE = "ja"

#: 客户端默认目标语言：简体 + 繁体（用户要求「补充 繁中」）
DEFAULT_TARGET_LANGUAGES: tuple[str, ...] = ("zh-CN", "zh-TW")


def default_translation_defaults() -> dict[str, Any]:
    """内建默认（`customized=False` 时生效；响应里的 `defaults` 也用它）。"""
    return {
        "source_language": DEFAULT_SOURCE_LANGUAGE,
        "target_languages": list(DEFAULT_TARGET_LANGUAGES),
    }


def _clean_targets(raw: Any, source: str) -> list[str]:
    """目标语言：只留非空字符串、去重保序，并剔除与原文语言相同的项。"""
    out: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, str):
                continue
            code = item.strip()
            if code and code != source and code not in out:
                out.append(code)
    return out


def _read_stored(db: Any) -> dict[str, Any] | None:
    """读 workspace_meta 的已保存值（缺省 / 脏数据 → None）。"""
    try:
        raw = db.get_meta(CLIENT_TRANSLATION_DEFAULTS_KEY)
    except Exception:  # noqa: BLE001 - 极旧 db / duck type 兜底
        return None
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _defaults_payload() -> dict[str, Any]:
    defaults = default_translation_defaults()
    return {
        "source_language": defaults["source_language"],
        "target_languages": list(defaults["target_languages"]),
        "customized": False,
        "defaults": defaults,
    }


def get_client_translation_defaults(db: Any) -> dict[str, Any]:
    """当前生效的客户端默认翻译语言（GET / 项目集兜底 / 电子书导入默认共用）。

    未保存 → 内建默认且 `customized=False`；已保存 → 规范化后的已保存值且 `customized=True`。
    `defaults` 始终是内建默认（用于界面展示/恢复默认）。
    """
    defaults = default_translation_defaults()
    stored = _read_stored(db)
    if stored is None:
        return _defaults_payload()

    raw_source = stored.get("source_language")
    source = raw_source.strip() if isinstance(raw_source, str) and raw_source.strip() else defaults["source_language"]
    targets = _clean_targets(stored.get("target_languages"), source)
    if not targets:
        # 已保存值不可用（空 / 全是源语言）→ 视作未自定义，回落内建默认
        return _defaults_payload()
    return {
        "source_language": source,
        "target_languages": targets,
        "customized": True,
        "defaults": defaults,
    }


def client_default_source_language(db: Any) -> str:
    """客户端默认原文语言（本地电子书导入缺省源语言等）。"""
    return str(get_client_translation_defaults(db)["source_language"])


def client_default_target_languages(db: Any) -> list[str]:
    """客户端默认目标语言（项目集未自定义时的兜底 / 电子书导入默认）。"""
    return list(get_client_translation_defaults(db)["target_languages"])


def save_client_translation_defaults(
    db: Any,
    source_language: str,
    target_languages: list[str],
) -> dict[str, Any]:
    """写入 workspace_meta 并返回最新的 GET 响应体（不含 message）。"""
    payload = {
        "source_language": source_language,
        "target_languages": list(target_languages),
    }
    db.set_meta(CLIENT_TRANSLATION_DEFAULTS_KEY, json.dumps(payload, ensure_ascii=False))
    return get_client_translation_defaults(db)
