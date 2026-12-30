# -*- coding: utf-8 -*-
"""字体名称层（客户端）：读 name 表 → 归一化 → ``pskey`` / 别名 / ``family_key``。

权威设计：``C:\\msr\\moeflow-refactor\\13-desktop\\字体名称归一化.md``
（§3 别名集合、§4 N-A 归一化、§4.6 family_key 取值优先级、§8.2 改版三证据）。

## 职责边界（§L19：**字体文件永不上传**）

* **本模块只在客户端跑**：字体文件在用户磁盘上，解析结果（字符串/哈希）才上报；
* 服务端只收字符串，不解析字体（``backend-v1/app/services/font_name.py`` 是同一套
  归一化规则的服务端副本，只做软校验与召回）；
* 上报的每条记录只有值 + 元数据，**不含路径、不含字节**。

## 归一化必须与后端**逐字节一致**

``ALGO_NORM = "n1"`` 的 A0–A8 规则在本文件与 ``backend-v1/app/services/font_name.py``
各有一份实现（两个独立仓库/venv，不能互相 import）。两份实现的一致性由
``GOLDEN_VECTORS``（设计文档 §4.7 的单值验证表）在两侧同时断言：

```bash
# 客户端自检（不需要字体文件）
python -m moeflow_client.fonts.name --self-check

# 解析一个真实字体文件（只读，不写、不传）
python -m moeflow_client.fonts.name "C:\\Windows\\Fonts\\msyh.ttc" --font-number 0
```

## 实测口径（2532 文件 / 2563 面）

* ``nameID 6`` **不唯一**（35 值 → 76 面）、**不跨语言一致**（14 面仅 langID 变）；
* ``ps_names[]`` 必须存**全部** nameID6 值（一个文件最多 3 个，见 §5.5）；
* 一个面平均 5.97 条别名、最大 12 条（§1.8）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

__all__ = [
    "ALGO_NORM",
    "ALGO_NAME_FP",
    "NAME_LIKE_IDS",
    "VERSION_ID",
    "MAX_PS_NAMES",
    "MAX_NAME_FACTS",
    "QUALITY_GOOD",
    "QUALITY_POOR",
    "QUALITY_BAD",
    "NAME_SOURCE_WIN_EN",
    "NAME_SOURCE_WIN_JA",
    "NAME_SOURCE_WIN_ANY",
    "NAME_SOURCE_MAC_ANY",
    "NAME_SOURCE_FILENAME",
    "EDITOR_MARKERS",
    "GOLDEN_VECTORS",
    "NameRecord",
    "FaceNameInfo",
    "is_cjk",
    "quality",
    "nfkc_cjk_safe",
    "norm_ps",
    "norm_family",
    "pskey",
    "ps_names",
    "ps_keys",
    "name_fingerprint",
    "family_key",
    "build_name_facts",
    "has_editor_mark",
    "name_structure_signature",
    "detect_variant",
    "read_name_records",
    "file_fingerprint",
    "describe_face",
    "self_check",
]

#: 归一化算法版本（与后端 ``backend-v1/app/services/font_name.py`` 必须一致）
ALGO_NORM = "n1"
ALGO_NAME_FP = "n1"

#: §3.1 白名单（只收这些 nameID 进别名集合）
NAME_LIKE_IDS = (1, 2, 4, 6, 16, 17, 18, 21, 22)
#: §3.1 例外：Version 不进别名，单独存（E2 编辑器痕迹）
VERSION_ID = 5

#: §2.4 / §9.1 上限
MAX_PS_NAMES = 8
MAX_NAME_FACTS = 16

#: §5.2 质量分
QUALITY_GOOD = 0
QUALITY_POOR = 1
QUALITY_BAD = 2

#: §4.6 取值来源
NAME_SOURCE_WIN_EN = 1
NAME_SOURCE_WIN_JA = 2
NAME_SOURCE_WIN_ANY = 3
NAME_SOURCE_MAC_ANY = 4
NAME_SOURCE_FILENAME = 5

#: §8.2 E2 编辑器标识
EDITOR_MARKERS = (
    "FontCreator",
    "FontForge",
    "FontLab",
    "High-Logic",
    "Birdfont",
    "Glyphs",
    "AsiaFont",
)

_PLATFORM_MAC = 1
_PLATFORM_WIN = 3
_LANG_WIN_EN = 0x0409
_LANG_WIN_JA = 0x0411
_LANG_MAC_EN = 0

_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_SPACES = "\u0020\u00a0\u3000\u2002\u2003\u2009"
_DASHES = {
    0x2010: 0x2D,
    0x2011: 0x2D,
    0x2012: 0x2D,
    0x2013: 0x2D,
    0x2014: 0x2D,
    0x2015: 0x2D,
    0x2212: 0x2D,
    0xFF0D: 0x2D,
}
_FW2HW = {c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)}
_FW2HW.update({0xFF5F: 0x28, 0xFF60: 0x29, 0xFF0D: 0x2D, 0x3000: 0x20})
_SEP = re.compile(r"-+")
_NAMEID3_REWRITE = re.compile(r":\s*[Vv]ersion\b")


# ---------------------------------------------------------------------------
# 纯函数：归一化（与后端逐字节一致）
# ---------------------------------------------------------------------------


def is_cjk(ch: str) -> bool:
    """是否 CJK 段（NFKC 不作用的区间）。"""
    o = ord(ch)
    return (
        0x2E80 <= o <= 0x9FFF
        or 0xAC00 <= o <= 0xD7AF
        or 0xF900 <= o <= 0xFAFF
        or 0xFE30 <= o <= 0xFE4F
        or (0xFF00 <= o <= 0xFFEF and not (0xFF01 <= o <= 0xFF5E))
        or 0x20000 <= o <= 0x2FA1F
    )


def quality(s: str) -> int:
    """§5.2 质量分：0 好 / 1 差（纯标记）/ 2 坏。"""
    if not s:
        return QUALITY_BAD
    if _CTRL.search(s):
        return QUALITY_BAD
    if s.count("?") >= 2:
        return QUALITY_BAD
    has_lower = any(c.islower() for c in s)
    has_cjk = any(is_cjk(c) for c in s)
    if not has_lower and not has_cjk and len(s) <= 6:
        return QUALITY_POOR
    if not (has_lower or has_cjk or any(c.isupper() for c in s)):
        return QUALITY_POOR
    return QUALITY_GOOD


def nfkc_cjk_safe(s: str) -> str:
    """A3：NFKC 只作用于非 CJK 段；CJK 段**原样保留**。

    ⚠️ 与设计 §4.3 伪代码的必要修正：CJK 兼容表意（``U+F900–FAFF``）的分解是**规范**
    分解，``NFC`` 也会把它们折叠（``NFC("\\ufa19") == "神"``），达不到 A3/B5 要求的
    "``神`` 保持 ``神``" → CJK 段完全不做 normalize。必须与后端
    ``backend-v1/app/services/font_name.py`` 的实现保持一致。
    """
    out: list[str] = []
    buf: list[str] = []
    buf_is_cjk: bool | None = None
    for ch in s:
        c = is_cjk(ch)
        if buf_is_cjk is None or c == buf_is_cjk:
            buf.append(ch)
            buf_is_cjk = c
        else:
            out.append(
                "".join(buf) if buf_is_cjk else unicodedata.normalize("NFKC", "".join(buf))
            )
            buf, buf_is_cjk = [ch], c
    if buf:
        out.append(
            "".join(buf) if buf_is_cjk else unicodedata.normalize("NFKC", "".join(buf))
        )
    return "".join(out)


def norm_ps(s: str | None) -> str | None:
    """A0–A7：归一化成可比较键体（不含 ``n1:`` 前缀）；不可用记录返回 ``None``。"""
    if not s:
        return None
    if quality(s) == QUALITY_BAD:
        return None
    text = s.strip(_SPACES)
    if not text:
        return None
    text = text.translate(_FW2HW)
    text = nfkc_cjk_safe(text)
    text = text.casefold()
    text = text.translate(_DASHES)
    for space in _SPACES:
        text = text.replace(space, "")
    if not text:
        return None
    text = text.replace("_", "-")
    text = _SEP.sub("-", text)
    return text or None


def norm_family(s: str | None) -> str | None:
    """``family_key`` 的归一化（复用同一套 A0–A7，§6.4 硬接线 1）。"""
    return norm_ps(s)


def pskey(s: str | None) -> str | None:
    """召回键 = ``"n1:" + norm_ps(s)``。"""
    normalized = norm_ps(s)
    return None if normalized is None else "{}:{}".format(ALGO_NORM, normalized)


# ---------------------------------------------------------------------------
# 纯函数：一个面的 PS 名 / 别名 / family_key / 指纹
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NameRecord:
    """一条 name 表记录。"""

    name_id: int
    platform_id: int
    language_id: int
    value: str
    encoding_id: int = 0


def _coerce(records: Iterable) -> list[NameRecord]:
    out = []
    for record in records or ():
        if isinstance(record, NameRecord):
            out.append(record)
        elif isinstance(record, Mapping):
            try:
                out.append(
                    NameRecord(
                        int(record["name_id"]),
                        int(record["platform_id"]),
                        int(record["language_id"]),
                        record["value"],
                        int(record.get("encoding_id", 0) or 0),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        elif isinstance(record, (tuple, list)) and len(record) in (4, 5):
            if len(record) == 4:
                nid, plat, lang, value = record
                out.append(NameRecord(int(nid), int(plat), int(lang), value))
            else:
                nid, plat, enc, lang, value = record
                out.append(NameRecord(int(nid), int(plat), int(lang), value, int(enc)))
    return out


def ps_names(records: Iterable) -> list[str]:
    """该面**全部** nameID 6 原始值（去重、保序、不归一化、≤8）。"""
    seen: set[str] = set()
    out: list[str] = []
    for record in _coerce(records):
        if record.name_id != 6 or quality(record.value) == QUALITY_BAD:
            continue
        if record.value in seen:
            continue
        seen.add(record.value)
        out.append(record.value)
    return out[:MAX_PS_NAMES]


def ps_keys(records: Iterable) -> list[str]:
    """该面全部 nameID 6 的 ``pskey``（与 ``ps_names()`` 一一对应、≤8）。"""
    seen: set[str] = set()
    out: list[str] = []
    for name in ps_names(records):
        key = pskey(name)
        if key is None or key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out[:MAX_PS_NAMES]


def name_fingerprint(keys: Iterable[str]) -> str:
    """``name_fp = "n1:" + sha256(sorted(全部 pskey))[:16]``（只发现不一致，不用于匹配）。"""
    joined = "\n".join(sorted({k for k in keys if k}))
    return "{}:{}".format(
        ALGO_NAME_FP, hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]
    )


def build_name_facts(records: Iterable, limit: int = MAX_NAME_FACTS) -> list[dict]:
    """§3.2 / §3.3：投影成 ``name_facts[]``（按**值**去重、只收白名单、只收 q∈{0,1}）。"""
    if limit is not None and limit <= 0:
        return []
    best: dict[str, dict] = {}
    order: list[str] = []
    for record in _coerce(records):
        if record.name_id not in NAME_LIKE_IDS:
            continue
        value = record.value
        q = quality(value)
        if q == QUALITY_BAD:
            continue
        fact = {
            "v": value,
            "nid": record.name_id,
            "lang": record.language_id,
            "plat": record.platform_id,
            "enc": record.encoding_id,
            "q": q,
            "k": pskey(value) or "",
        }
        if value not in best:
            best[value] = fact
            order.append(value)
        elif q < best[value]["q"]:
            best[value] = fact
    facts = [best[value] for value in order]
    return facts if limit is None else facts[:limit]


def _pick_for_nid(records: Sequence[NameRecord], name_id: int):
    same_nid = [
        r for r in records if r.name_id == name_id and quality(r.value) != QUALITY_BAD
    ]
    if not same_nid:
        return None, 0
    win = [r for r in same_nid if r.platform_id == _PLATFORM_WIN]
    win_en = [r for r in win if r.language_id == _LANG_WIN_EN]
    if win_en:
        return win_en[0], NAME_SOURCE_WIN_EN
    win_ja = [r for r in win if r.language_id == _LANG_WIN_JA]
    if win_ja:
        return win_ja[0], NAME_SOURCE_WIN_JA
    if win:
        return min(win, key=lambda r: r.language_id), NAME_SOURCE_WIN_ANY
    mac = [r for r in same_nid if r.platform_id == _PLATFORM_MAC]
    if mac:
        mac_en = [r for r in mac if r.language_id == _LANG_MAC_EN]
        if mac_en:
            return mac_en[0], NAME_SOURCE_MAC_ANY
        return min(mac, key=lambda r: r.language_id), NAME_SOURCE_MAC_ANY
    return None, 0


def family_key(records: Iterable, filename: str = "") -> dict:
    """§4.6：``family_key`` 取值 + 来源（**固定优先级**，签名跨机可复现的关键）。

    优先级：``Win/0x0409`` → ``Win/0x0411`` → ``Win 最小 langID`` → ``Mac/0`` →
    ``Mac 任意`` → 文件名。``n16`` 优先于 ``n1``（``n16`` 才是纯家族名）。

    返回 ``{"key", "raw", "name_source", "quality", "name_id"}``；
    ``key`` **不带算法前缀**（直接进 ``fsig`` 的 sha256）。
    """
    coerced = _coerce(records)
    for name_id in (16, 1):
        record, source = _pick_for_nid(coerced, name_id)
        if record is None:
            continue
        key = norm_family(record.value)
        if key:
            return {
                "key": key,
                "raw": record.value,
                "name_source": source,
                "quality": quality(record.value),
                "name_id": name_id,
            }
    stem = os.path.splitext(os.path.basename(filename or ""))[0]
    key = norm_family(stem) if stem else None
    return {
        "key": key or "",
        "raw": stem or "",
        "name_source": NAME_SOURCE_FILENAME,
        "quality": quality(stem) if stem else QUALITY_BAD,
        "name_id": 0,
    }


def has_editor_mark(version_raw: str | None) -> bool:
    """§8.2 E2：``nameID 5`` 是否含字体编辑器标识。"""
    if not version_raw:
        return False
    lowered = version_raw.lower()
    return any(marker.lower() in lowered for marker in EDITOR_MARKERS)


def name_structure_signature(records: Iterable) -> str:
    """§8.2 E3②：``(platformID, platEncID, languageID)`` 有序集合的签名。"""
    triples = sorted(
        {(r.platform_id, r.encoding_id, r.language_id) for r in _coerce(records)}
    )
    return ";".join(
        "{}/{}/{}".format(platform, encoding, lang)
        for platform, encoding, lang in triples
    )


def has_version_in_nameid3(value: str | None) -> bool:
    """§8.2 E3①：``nameID 3`` 被改写成 ``family:Version x``。"""
    return bool(value) and bool(_NAMEID3_REWRITE.search(value or ""))


def detect_variant(
    *,
    ffp: str | None = None,
    baseline_ffp: str | None = None,
    version_raw: str | None = None,
    structure: str | None = None,
    baseline_structure: str | None = None,
) -> dict:
    """§8.2：改版三证据（E1 ffp 不同 / E2 编辑器痕迹 / E3 结构变化），任一成立即为改版。"""
    e1 = bool(ffp and baseline_ffp and ffp != baseline_ffp)
    e2 = has_editor_mark(version_raw)
    e3 = bool(structure and baseline_structure and structure != baseline_structure)
    evidence = []
    if e1:
        evidence.append("E1:ffp_differs")
    if e2:
        evidence.append("E2:editor_mark")
    if e3:
        evidence.append("E3:name_structure_changed")
    return {
        "e1_file_differs": e1,
        "e2_editor_mark": e2,
        "e3_structure_changed": e3,
        "is_variant": e1 or e2 or e3,
        "evidence": evidence,
    }


# ---------------------------------------------------------------------------
# 字体文件解析（fonttools；**只在客户端**）
# ---------------------------------------------------------------------------


#: 附录 D 的兜底解码表：``(platformID, platEncID) → 候选 codec``。
#:
#: * ``(3, 4)`` 声明 UCS-4、实为 UTF-16BE 的脏数据：**故意按 latin-1 解**（解出带
#:   ``\x00`` 的乱码 → ``quality()`` 判 q=2 → 不进 pskey/别名）。按 UTF-16BE 解会把
#:   符号字体的垃圾解成"像名字的串"（q=0）而污染索引；设计文档 §4.7 的口径也是前者。
#: * Mac 特殊编码（25 等）按 mac_roman 取原样字节（设计文档里 q=2 的乱码值即来自此）。
_FALLBACK_CODECS = {
    (3, 0): ("utf-16-be",),
    (3, 1): ("utf-16-be",),
    (3, 4): ("latin-1",),
    (3, 10): ("utf-16-be",),
    (1, 0): ("mac_roman",),
    (1, 1): ("mac_roman",),
    (1, 2): ("mac_roman",),
    (1, 3): ("mac_roman",),
    (1, 25): ("mac_roman",),
    (0, 3): ("utf-16-be",),
}
_DEFAULT_FALLBACK_CODECS = ("utf-16-be", "mac_roman", "latin-1")


def _fallback_decode(platform_id: int, encoding_id: int, raw) -> str:
    """``toUnicode()`` 失败时的显式解码（设计附录 D）。"""
    if isinstance(raw, str):
        return raw
    codecs = _FALLBACK_CODECS.get((platform_id, encoding_id), _DEFAULT_FALLBACK_CODECS)
    for codec in codecs:
        try:
            return raw.decode(codec)
        except Exception:  # noqa: BLE001 - 换下一个 codec
            continue
    return raw.decode("latin-1", "replace")


def _require_fonttools():
    try:
        from fontTools import ttLib  # noqa: F401
    except ImportError as exc:  # pragma: no cover - 依赖缺失只在部署环境出现
        raise RuntimeError(
            "读取字体 name 表需要 fonttools：pip install fonttools"
            "（moeflow-client 的 pyproject 尚未声明该依赖，安装后即可）"
        ) from exc
    return ttLib


def file_fingerprint(path: str, chunk_size: int = 1024 * 1024) -> str:
    """§1.1 S3：``ffp = "s:" + sha256(文件字节)``（不读全文件进内存；**不上传文件**）。

    这是**唯一**能判"是不是同一个二进制"的键（E1 最硬的那条证据）。
    """
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return "s:" + digest.hexdigest()


def read_name_records(path: str, font_number: int = 0) -> list[NameRecord]:
    """读一个 face 的 name 表（``.ttc`` 用 ``font_number`` 选面）。

    解码**不走 ``toUnicode()`` 单一路径**：Mac ``platEncID=25`` 与部分 Windows
    ``platEncID=4``（实为 UTF-16BE 却声明 UCS-4）会让它抛异常（设计附录 D）→ 按显式
    ``(platform, encoding) → codec`` 表兜底；兜出来的乱码记录保留（``quality()`` 判
    q=2，不产生 ``pskey``），因为 E3 结构签名需要知道"这条记录存在过"。
    """
    ttLib = _require_fonttools()
    font = ttLib.TTFont(path, lazy=True, fontNumber=font_number)
    try:
        try:
            name_table = font["name"]
        except KeyError:
            return []
        records = []
        for rec in name_table.names:
            try:
                value = rec.toUnicode()
            except Exception:  # noqa: BLE001 - 解码失败是数据现实，按附录 D 兜底
                value = _fallback_decode(rec.platformID, rec.platEncID, rec.string)
            records.append(
                NameRecord(
                    name_id=rec.nameID,
                    platform_id=rec.platformID,
                    # fontTools 4.x 的 NameRecord 字段名是 `langID`（不是 `languageID`）
                    language_id=rec.langID,
                    value=value,
                    encoding_id=rec.platEncID,
                )
            )
        return records
    finally:
        font.close()


def count_faces(path: str) -> int:
    """该文件包含几个 face（``.ttc`` 多面；其余为 1）。"""
    ttLib = _require_fonttools()
    if not path.lower().endswith(".ttc"):
        return 1
    collection = ttLib.TTCollection(path, lazy=True)
    try:
        return len(collection.fonts)
    finally:
        collection.close()


@dataclass(frozen=True)
class FaceNameInfo:
    """一个 face 的名字层全部产出（客户端本地索引行 / 上报体的原料）。"""

    path: str
    font_number: int
    ps_names: list[str]
    pskeys: list[str]
    name_facts: list[dict]
    family_key: str
    name_source: int
    family_raw: str
    version_raw: str
    structure: str
    name_fp: str
    ffp: str

    def to_api(self) -> dict:
        """上报体：**只有字符串/整数，没有路径、没有字节**（§L19）。"""
        return {
            "ps_names": list(self.ps_names),
            "pskeys": list(self.pskeys),
            "name_facts": [dict(fact) for fact in self.name_facts],
            "family_key": self.family_key,
            "name_source": self.name_source,
            "version_raw": self.version_raw,
            "name_structure": self.structure,
            "name_fp": self.name_fp,
            "ffp": self.ffp,
        }


def describe_face(
    path: str, font_number: int = 0, *, with_ffp: bool = True
) -> FaceNameInfo:
    """解析一个 face → 名字层全部产出（pskey / 别名 / family_key / E2 / E3 / ffp）。"""
    records = read_name_records(path, font_number)
    facts = build_name_facts(records)
    family = family_key(records, filename=path)
    version_raw = ""
    for record in records:
        if record.name_id == VERSION_ID and record.value:
            version_raw = record.value
            break
    keys = ps_keys(records)
    return FaceNameInfo(
        path=os.path.abspath(path),
        font_number=font_number,
        ps_names=ps_names(records),
        pskeys=keys,
        name_facts=facts,
        family_key=family["key"],
        name_source=family["name_source"],
        family_raw=family["raw"],
        version_raw=version_raw,
        structure=name_structure_signature(records),
        name_fp=name_fingerprint(keys),
        ffp=file_fingerprint(path) if with_ffp else "",
    )


# ---------------------------------------------------------------------------
# 一致性自检（与后端 GOLDEN VECTORS 相同）
# ---------------------------------------------------------------------------

#: 设计文档 §4.7 的单值验证表 —— **两份实现（客户端/后端）都断言这张表**。
#: 每一项是 ``(输入, 期望的 pskey 或 None)``。
GOLDEN_VECTORS = (
    ("ＭＳ Ｐゴシック", "n1:mspゴシック"),  # 全角→半角，CJK 不动
    ("MS PGothic", "n1:mspgothic"),
    ("MS-PGothic", "n1:ms-pgothic"),  # ⚠️ 与上一行**不等价**（有意为之）
    ("A P-OTF 秀英アンチック+ StdN B", "n1:ap-otf秀英アンチック+stdnb"),  # + 保留
    ("A P-OTF 秀英アンチック StdN B", "n1:ap-otf秀英アンチックstdnb"),  # 与上不同
    ("MasiroScaredLiHei-", "n1:masiroscaredlihei-"),  # 尾 - 保留
    ("MasiroScaredLiHei-Regular", "n1:masiroscaredlihei-regular"),
    ("熱情儷中宋v1.0", "n1:熱情儷中宋v1.0"),  # CJK 原样
    ("\x1f}\x0cHÝSe", None),  # 乱码被拦下（q=2）
)


def self_check() -> list[str]:
    """对 ``GOLDEN_VECTORS`` 跑一遍，返回失败项（空列表 = 通过）。"""
    failures = []
    for raw, expected in GOLDEN_VECTORS:
        actual = pskey(raw)
        if actual != expected:
            failures.append(
                "pskey({!r}) = {!r}，期望 {!r}".format(raw, actual, expected)
            )
    return failures


def _main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if args[0] == "--self-check":
        failures = self_check()
        for failure in failures:
            print("FAIL: " + failure)
        print("golden vectors: {}/{} 通过".format(
            len(GOLDEN_VECTORS) - len(failures), len(GOLDEN_VECTORS)
        ))
        return 1 if failures else 0

    font_number = 0
    if "--font-number" in args:
        index = args.index("--font-number")
        font_number = int(args[index + 1])
        del args[index : index + 2]
    with_ffp = "--no-ffp" not in args
    args = [arg for arg in args if arg != "--no-ffp"]
    if not args:
        print("缺少字体路径", file=sys.stderr)
        return 2
    path = args[0]
    info = describe_face(path, font_number, with_ffp=with_ffp)
    print(json.dumps(info.to_api(), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())