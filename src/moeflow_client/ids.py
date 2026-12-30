"""本地 ID 体系：`<前缀>_<ULID>`。

依据 `moeflow-refactor/13-desktop/离线工作区与上传同步.md` §2.7：

* **刻意不用 24 位 hex（ObjectId 形态）**。服务端 `object_id` 校验器看到 `p_01H…`
  会立刻 400；如果本地 ID 也是 24 位 hex，"把 lid 当 sid 发出去"会变成静默写到
  另一个合法但错误的文档上。两种格式不同 ⇒ 越界错误立刻暴露。
* ULID 前 48 位是毫秒时间戳 ⇒ 列表默认时序天然正确，可排序、可读。

本模块只做 ID 生成与格式判定，不做任何 IO，也不产生网络请求。
"""

from __future__ import annotations

import os
import re
import threading
import time

__all__ = [
    "CROCKFORD32",
    "PREFIXES",
    "PREFIX_PROJECT",
    "PREFIX_FILE",
    "PREFIX_SOURCE",
    "PREFIX_TARGET",
    "PREFIX_TRANSLATION",
    "PREFIX_UPLOAD",
    "PREFIX_OUTPUT",
    "PREFIX_CHAPTER",
    "PREFIX_TYPESET_FONT",
    "PREFIX_FONT_IDENTITY",
    "PREFIX_FONT_SCHEME",
    "is_ulid",
    "is_local_id",
    "is_objectid_hex",
    "new_ulid",
    "new_id",
]

# Crockford Base32：去掉了 I / L / O / U，避免与 0/1 混淆
CROCKFORD32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_OBJECTID_HEX_RE = re.compile(r"^[0-9a-fA-F]{24}$")

# 前缀表（§2.7）。`g_` 给 target（`t_` 留给 translation）
PREFIX_PROJECT = "p"
PREFIX_TARGET = "g"
PREFIX_FILE = "f"
PREFIX_SOURCE = "s"
PREFIX_TRANSLATION = "t"
PREFIX_UPLOAD = "up"
# 导出件（task-85 本地导出）：`o_<ULID>`；与线上 `Output` 的 24-hex ObjectId 刻意不同
PREFIX_OUTPUT = "o"
# 章节（task-190 电子书导入）：`c_<ULID>`；与线上 Chapter 的 24-hex ObjectId 刻意不同
PREFIX_CHAPTER = "c"
# 嵌字字体选择（task-151 数据集）：`tf_<ULID>`（与线上 ObjectId 形态刻意不同）
PREFIX_TYPESET_FONT = "tf"
# 客户端字库管理（task-164）：字体条目 `fi_<ULID>` / 字体替换方案 `fs_<ULID>`
PREFIX_FONT_IDENTITY = "fi"
PREFIX_FONT_SCHEME = "fs"
PREFIXES = frozenset(
    {
        PREFIX_PROJECT,
        PREFIX_TARGET,
        PREFIX_FILE,
        PREFIX_SOURCE,
        PREFIX_TRANSLATION,
        PREFIX_UPLOAD,
        PREFIX_OUTPUT,
        PREFIX_CHAPTER,
        PREFIX_TYPESET_FONT,
        PREFIX_FONT_IDENTITY,
        PREFIX_FONT_SCHEME,
    }
)

_lock = threading.Lock()
_last_ms = 0
_last_rand = 0


def _b32(value: int, length: int) -> str:
    """把整数编成固定长度的 Crockford Base32（高位在前）。"""
    out = []
    for _ in range(length):
        out.append(CROCKFORD32[value & 0x1F])
        value >>= 5
    return "".join(reversed(out))


def new_ulid(timestamp_ms: int | None = None) -> str:
    """生成 26 字符 ULID。

    同毫秒内单调递增（随机段 +1），保证"先生成的 ID 字典序更小"，列表排序稳定。
    """
    global _last_ms, _last_rand

    with _lock:
        ms = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
        if ms > _last_ms:
            _last_ms = ms
            _last_rand = int.from_bytes(os.urandom(10), "big")
        else:  # 同一毫秒，或时钟回拨 ⇒ 沿用上一次的时间戳并自增随机段
            ms = _last_ms
            _last_rand += 1
            if _last_rand >> 80:  # 80 位溢出（实际上不可能）
                _last_rand = 0
                _last_ms += 1
                ms = _last_ms
        return _b32(ms, 10) + _b32(_last_rand, 16)


def new_id(prefix: str) -> str:
    """生成 `<前缀>_<ULID>`，例如 `p_01HQ8Z3K4M5N6P7Q8R9S0T`。"""
    if prefix not in PREFIXES:
        raise ValueError(f"未知本地 ID 前缀: {prefix!r}")
    return f"{prefix}_{new_ulid()}"


def is_ulid(value: object) -> bool:
    return isinstance(value, str) and bool(_ULID_RE.fullmatch(value))


def is_local_id(value: object, prefix: str | None = None) -> bool:
    """判定是否是合格本地 ID（可选限定前缀）。"""
    if not isinstance(value, str) or "_" not in value:
        return False
    head, _, tail = value.partition("_")
    if head not in PREFIXES or not _ULID_RE.fullmatch(tail):
        return False
    return prefix is None or head == prefix


def is_objectid_hex(value: object) -> bool:
    """是否是 24 位 hex（= 服务端 ObjectId 形态）。本地 ID 必须始终为 False。"""
    return isinstance(value, str) and bool(_OBJECTID_HEX_RE.fullmatch(value))
