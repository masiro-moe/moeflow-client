# -*- coding: utf-8 -*-
"""术语归一化 / 枚举 / 上限（与线上 v1 + 设计 §3.4 对齐）。

三种用途严格分开（设计 §3.4）：
- **条目唯一键** ``source_key`` = trim + 连续空白→单空格（不 NFKC/不大写）；
- **候选聚合键** ``dedupe_key`` = NFKC + trim + 空白折叠 + 拉丁小写（不折叠假名/汉字/标点）；
- **Prompt 匹配** ``normalize_match``：与 dedupe_key 同规则（供 LLM 注入筛选/高亮用）。
"""
from __future__ import annotations

import re
import unicodedata

__all__ = [
    "DEFAULT_TEAM_ID",
    "DEFAULT_PROJECT_SET_ID",
    "CATEGORIES",
    "GENDERS",
    "FORMALITIES",
    "RELATION_KINDS",
    "ORIGINS",
    "PROPOSAL_STATUSES",
    "SOURCE_KINDS",
    "PRIORITY_OWN_TERM_SET",
    "PRIORITY_SELECTED_TERM_SCHEME",
    "PRIORITY_SELECTED_TERM_SET",
    "PRIORITY_INHERITED_TERM_SCHEME",
    "PRIORITY_INHERITED_TERM_SET",
    "MAX_TERM_ENTRIES_PER_SET",
    "MAX_SCHEME_ENTRIES",
    "MAX_TERM_SETS_PER_MERGE",
    "MAX_TERM_SELECTIONS_PER_TARGET",
    "MAX_TERM_SOURCE_LENGTH",
    "MAX_TERM_TARGET_LENGTH",
    "MAX_TERM_NOTE_LENGTH",
    "MAX_ALIASES",
    "MAX_ALIAS_LENGTH",
    "MAX_RELATIONS",
    "MAX_EVIDENCE",
    "MAX_VARIANTS",
    "MAX_PROPOSALS_PER_INGEST",
    "MAX_PROPOSALS_PER_BATCH",
    "CATEGORY_LABELS",
    "normalize_source",
    "normalize_match",
    "source_key_of",
    "dedupe_key_of",
    "clean_newlines",
]

DEFAULT_TEAM_ID = "local-team"
DEFAULT_PROJECT_SET_ID = "local-project-set"

#: 类别枚举（P0；title/item/creature 先入 schema，UI 可按空类别隐藏）
CATEGORIES = (
    "character",
    "address",
    "place",
    "skill",
    "organization",
    "title",
    "item",
    "creature",
    "concept",
)
CATEGORY_LABELS = {
    "character": "角色",
    "address": "称呼",
    "place": "地名",
    "skill": "技能",
    "organization": "组织",
    "title": "头衔",
    "item": "道具",
    "creature": "生物",
    "concept": "专有名词",
}
GENDERS = ("male", "female", "other", "unknown")
FORMALITIES = ("formal", "casual", "rough")
RELATION_KINDS = ("kinship", "respect", "intimate", "insult", "title", "neutral", "other")
ORIGINS = ("manual", "import", "llm", "online")
PROPOSAL_STATUSES = ("pending", "accepted", "rejected", "merged")

#: resolver 5 层（与线上 v1 完全一致）
PRIORITY_OWN_TERM_SET = 10
PRIORITY_SELECTED_TERM_SCHEME = 20
PRIORITY_SELECTED_TERM_SET = 30
PRIORITY_INHERITED_TERM_SCHEME = 40
PRIORITY_INHERITED_TERM_SET = 50

SOURCE_KINDS = (
    "own_term_set",
    "selected_term_scheme",
    "selected_term_set",
    "inherited_term_scheme",
    "inherited_term_set",
)

MAX_TERM_ENTRIES_PER_SET = 5000
MAX_SCHEME_ENTRIES = 10000
MAX_TERM_SETS_PER_MERGE = 20
MAX_TERM_SELECTIONS_PER_TARGET = 50
MAX_TERM_SOURCE_LENGTH = 512
MAX_TERM_TARGET_LENGTH = 1024
MAX_TERM_NOTE_LENGTH = 1024
MAX_ALIASES = 8
MAX_ALIAS_LENGTH = 256
MAX_RELATIONS = 20
MAX_EVIDENCE = 20
MAX_VARIANTS = 20
MAX_PROPOSALS_PER_INGEST = 200
MAX_PROPOSALS_PER_BATCH = 200
#: LLM 解析契约（设计 §5.7）：单条 source/target ≤ 120 字（比条目上限更紧）
MAX_LLM_TERM_SOURCE = 120
MAX_LLM_TERM_TARGET = 120
MAX_LLM_EVIDENCE_QUOTE = 200

_WS_RE = re.compile(r"\s+")


def clean_newlines(value: str) -> str:
    """去掉 CR/LF（source 里不保留换行；空白交给 normalize 折叠）。"""
    return value.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def normalize_source(source: str) -> str:
    """条目唯一键：trim + 连续空白折叠为单空格（**不** NFKC、不大写）。"""
    text = clean_newlines(str(source or "")).strip()
    return _WS_RE.sub(" ", text)


def normalize_match(text: str) -> str:
    """匹配/聚合键：NFKC + trim + 空白折叠 + 拉丁字母小写（不做假名/汉字折叠）。"""
    raw = clean_newlines(str(text or ""))
    try:
        normalized = unicodedata.normalize("NFKC", raw)
    except (TypeError, ValueError):
        normalized = raw
    normalized = _WS_RE.sub(" ", normalized).strip()
    return normalized.lower()


def source_key_of(source: str) -> str:
    return normalize_source(source)


def dedupe_key_of(source: str) -> str:
    return normalize_match(source)
