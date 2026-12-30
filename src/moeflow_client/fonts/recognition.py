"""嵌字模式「根据原文 + 框选画面识别字体」（task-255）。

输入：`Source.content`（原文，已有）+ `Source.vertices_json`（框选区域）对应的页面图裁剪。
输出：按「假名 / 汉字」分流的候选字体（family + weight + score）；另附 `kana_in_body`
（假名是否其实来自正文字体，如整句リュウミン）与 `kana_source` 建议。

候选来源（task-265 + round-32 字体回退修复）：
- 默认：API 层从「原文字体库 + 备选替换字体库」里能按字体目录定位到的 face 建候选；
  没有可定位的库字体时，从**系统字体目录 + 当前用户字体目录**（用户显式设置原文字体目录时用该目录）
  扫描并分类成假名专用 / 正文候选，不再要求 F: 的 Gakusan 测试目录存在。
- 兼容：显式设置 `MOEFLOW_FONT_RECOGNITION_KANJI_DIR` / `..._KANA_DIR` 时，仍可用本模块
  `load_catalog()` 读取旧 Gakusan / Gakusan Kana 双目录（非默认）。

算法（CPU、无网络；Pillow + numpy + fontTools，有 cv2 时用 cv2.matchTemplate）：
1. 裁剪 → 灰度 → Otsu 二值化（墨迹 = 少数类，白字黑底也能处理）→ 估字号 em。
2. 原文按字符分类：假名（平/片/ー）、汉字（含 々）、字母数字；标点/符号不参与打分。
3. **逐字滑动模板匹配**：对候选字体逐字渲染（64px → 按 em×{0.85,1.0,1.15} 缩放），
   在裁剪墨迹图上做 `TM_CCOEFF_NORMED` 滑动，每字取最大响应；候选分 = 各字最大值均值。
   不要求切字 / 对齐 / 阅读顺序 → 对 ruby、标点、多列、顺序错乱、额外墨迹都不敏感。
4. 候选池按「假名专用 / 正文」分组：库候选沿用字体库的 script_scope / taxonomy；系统字体回退用
   `fonts/script_classify.py` 的 cmap 覆盖分类。常改 ProN 与通常版字形一致时按同一 canonical
   family 合并计分，`variants` 标出。
5. `kana_in_body`：拿原文里的假名，再对「汉字 top-2 正文字体家族」的字重打分；
   若明显高于假名专用池最佳 → `kana_source.recommended = "body"`（整句同一明朝等）。
6. 候选按 family 聚合：同家族取最高分字重；`weight` 归一成界面档位 L/R/M/B/H；
   `weight_raw` 保留原字重名（DB / B-KL / AN M / 34 …）。

限制（详见 REPORT-font-recognition.md）：
- 渲染模板比对依赖原文与画面文字大体一致；错字/漏字会拉低绝对分（逐字取最大 + 取均值，
  比整句模板稳健，但字符数错得多仍会失真）。
- 画面太小（em < ~14px）、整块旋转（斜排拟声词/特效字）、描边/手写/变形字不在适用范围。
- 相近字体（新ゴ vs 新丸ゴ、常改 vs 通常版）分差常常很小 → 用 `margin` / `confidence="low"`
  提示人工确认；本模块只给候选，不自动改数据。
"""

from __future__ import annotations

import math
import os
import re
import threading
import time
import unicodedata
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import numpy as np
from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw, ImageFont

# ---------------------------------------------------------------------------
# 常量 / 配置
# ---------------------------------------------------------------------------
ENV_KANJI_DIR = "MOEFLOW_FONT_RECOGNITION_KANJI_DIR"
ENV_KANA_DIR = "MOEFLOW_FONT_RECOGNITION_KANA_DIR"
#: round-32：**默认不再指向 F: 的 Gakusan / Gakusan Kana 测试目录**。
#: 旧 Gakusan 双目录只作为显式 opt-in 兼容路径（设置 ENV_KANJI_DIR / ENV_KANA_DIR）。
#: 这两个常量保留给旧脚本/测试引用：默认空串；进程启动时若已设置环境变量则取其值。
DEFAULT_KANJI_DIR = os.environ.get(ENV_KANJI_DIR, "")
DEFAULT_KANA_DIR = os.environ.get(ENV_KANA_DIR, "")

#: 每个字尝试的模板缩放（相对估算字号 em）。实测 3 档足够；全 1 档会在 ±15% 字号误差时掉分。
SCALE_FACTORS: tuple[float, ...] = (0.85, 1.0, 1.15)
#: task-265：库驱动候选（原文字体库 + 备选替换字体库）的**整句**模板缩放。
#: 比 Gakusan 默认更宽：小字 / 带标点（！？）/ 带注音（ruby）时全局 em 估计常偏大或偏小
#: （实测 12/13 页「つ！」「何!?」：em 33 时真正匹配在 ~22px；em 30 时真正匹配在 ~45px）。
LIBRARY_SCALE_FACTORS: tuple[float, ...] = (0.65, 0.8, 0.95, 1.1, 1.3, 1.5)
#: task-265：备选库(kind=2)整句候选与原文库(kind=1)最高分差 ≤ 此值 → 视为近似重复，原文字体优先。
LIBRARY_REPLACEMENT_TIE_MARGIN = 0.03
#: task-265：库模式已有整句 single 候选，而「未配对 kana_only」分差 ≤ 此值 → 不展示该 kana_only
#: （它只覆盖假名、缺汉字字体；用户 00:4x 投诉的正是它凭纯假名分压过整句候选）。
LIBRARY_KANA_ONLY_REPLACE_MARGIN = 0.10
#: task-279：版式类单字假名（つ・ク・り… 与 アンチック/ネオツデイ 这类假名专用字体的「○＋棒/圆圈」构造
#: 天然相似）上，假名专用分虚高、且它并没有评整句 → 纯假名短框里要让「整句同字体」候选**明显胜出**
#: 才把它排前面；差别很小（≤ 该值）时仍由假名专用字体领衔（贴合用户「クソッ 是アンチック」的直觉）。
#: 0.055 的来源（真实数据，见 REPORT-font-recognition-front-chars.md §4.2/§7）：
#:   くそっ    楷書 0.7471 − アンチック 0.7165 = 0.0306 → 未达门槛 → 假名专用（アンチック）领衔；
#:   クリア    フォーク 0.8034 − ネオツデイ 0.7474 = 0.0560 → 达门槛 → 整句同字体领衔（12/13 页回归 9/10）；
#:   まずいぞ  フォーク 0.7749 − ネオツデイ 0.7014 = 0.0735 → 整句领衔；
#:   つ！      フォーク 0.9169 − ネオツデイ 0.7590 = 0.1579 → 整句领衔。
#: 仅用于「原文没有汉字」的纯假名短框；有汉字的框走「整句同字体优先、kana_only 排后（不扣分）」规则。
KANA_ONLY_SINGLE_GUARD_MARGIN = 0.055
#: task-265：只在「短文本」（去重可打分字符 ≤ 16，典型漫画对白框）启用「未配对 kana_only 不压整句 single」。
#: 长文本（合成 eval 45+ 字）取样的 8 个字符对整句代表性下降，仍按 Gakusan 假名逻辑展示 kana_only。
LIBRARY_KANA_ONLY_DEMOTE_MAX_CHARS = 16
#: task-268：并行评分数上限（0/None = 自动 min(8, CPU)；1 = 顺序旧路径）。
#: 小图 `cv2.matchTemplate` 用默认 24 线程反而慢（线程同步开销 >> 计算量）：
#: cv2 单线程 + ThreadPool 按 face 分片，实测单框可从 4.49s → 0.34s（同分同结果）。
SCORE_WORKERS_AUTO_MAX = 8
#: 每类（假名 / 汉字）最多取多少个不同字符打分（均匀取样；控制耗时）。
#: task-279 起 `recognize_text` 默认改用「前 N 假名 + 前 M 汉字」（见 FRONT_KANA_CHARS / FRONT_KANJI_CHARS）；
#: 本常量保留为 `pick_chars` 的旧默认值（兼容旧调用/单测）。
MAX_CHARS_PER_GROUP = 8
#: task-279：取样 = 原文顺序里的**前 N 个不同假名 + 前 M 个不同汉字**（不再均匀摊到全句）。
FRONT_KANA_CHARS = 4
FRONT_KANJI_CHARS = 4
#: 返回候选数（每类）。
DEFAULT_TOP_K = 5
MAX_TOP_K = 10
#: 模板渲染尺寸（再缩放）。
TEMPLATE_RENDER_SIZE = 64
#: `kana_in_body` 用：对「汉字 top-N 正文字体家族」的假名再打分。
KANA_BODY_TOP_FAMILIES = 2
#: `kana_source` 判定阈值：|假名字体最佳分 − 正文字体最佳分| > 阈值才下结论。
KANA_SOURCE_THRESHOLD = 0.01
#: 低分/并列阈值（置信度是启发式，不是概率）。
TIE_MARGIN = 0.02
HIGH_SCORE = 0.60
HIGH_MARGIN = 0.05
MEDIUM_SCORE = 0.45
MEDIUM_MARGIN = 0.02
# 2026-12-27 22:0x 用户：字体识别 <70% 的候选显示为低（此前 0.45 起就显示中）
MEDIUM_DISPLAY_SCORE = 0.70
#: em 低于此值给警告（字太小，模板匹配不可靠）。
SMALL_EM = 15.0
#: task-259 组合结果：匹配度（score×100）低于此值不进 `combos`（用户 22:4x：「先忽略置信度60以下的」）。
COMBO_MIN_SCORE = 0.60
COMBO_MIN_PERCENT = 60

#: task-259 短名派生（用户 22:5x 修正：**不要硬编码简称表**，从字体名删前后缀）：
#: 例 `G-OTF 太ゴB101 Pro` → `太ゴB101`；`G-OTF アンチック Std` → `アンチック`；`G-OTF 常改新ゴ ProN` → `常改新ゴ`。
#: 去前缀：`G-OTF ` / `A-OTF ` / `A P-OTF ` / `A_KSO ` 等厂牌系列前缀（通用：以 OTF / _KSO 收尾的 token 串 + 空格）。
FONT_NAME_PREFIX_RE = re.compile(
    r"^(?:[A-Za-z0-9]+(?:\s+[A-Za-z0-9&.'-]+){0,2}[- ]?OTF|[A-Za-z0-9]+_KSO)\s+",
    re.IGNORECASE,
)
#: 去后缀：Pro / ProN / Std / StdN / Min2 / Pr5 / Pr5N … 等款式/格式后缀（只去末尾、只去一次）。
FONT_NAME_SUFFIX_RE = re.compile(r"\s+(?:ProN?|StdN?|Min\d+|Pr\d+N?)\s*$", re.IGNORECASE)

ENGINE = "gakusan-sliding-ncc-v1"


class RecognitionError(Exception):
    """字体识别的业务错误（API 层转成 `ApiError`）。"""

    def __init__(self, code: str, message: str, status: int = 422, **extra: Any):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = int(status)
        self.extra = extra


# ---------------------------------------------------------------------------
# 字体目录 / 目录清单
# ---------------------------------------------------------------------------
def font_dirs() -> tuple[str, str]:
    """(kanji_dir, kana_dir)：**仅**显式环境变量指定的 Gakusan 兼容目录；未设置 → ("", "")。

    round-32：默认字体识别不再读取 F: 的 Gakusan / Gakusan Kana 测试目录。
    未显式设置这两个环境变量时，API 层会从系统/用户字体目录或用户设置的字体目录构造候选；
    这里返回空串，避免默认流程检查/报错 F: 目录。
    """
    kanji = (os.environ.get(ENV_KANJI_DIR) or "").strip()
    kana = (os.environ.get(ENV_KANA_DIR) or "").strip()
    return kanji, kana


_WEIGHT_L = {"L", "L-KL", "LIGHT"}
_WEIGHT_M = {"M", "M-KL", "MEDIUM", "34"}  # じゅん Pro 34: PS 名 GJun34Pro-Medium
_WEIGHT_R = {"R", "R-KL", "REGULAR"}
_WEIGHT_B = {"B", "B-KL", "BOLD", "501"}  # じゅん Pro 501: PS 名 GJun501Pro-Bold
_WEIGHT_H = {"DB", "DB-KL", "EXTRABOLD", "HEAVY", "H", "H-KL"}


def normalize_weight(raw: str | None, ps_name: str | None = None) -> str:
    """Gakusan 风格字重名 → 界面档位 L/R/M/B/H。

    - アンチック Std 的 style 是 `AN R` / `AN M` / `AN B`（先去掉 `AN `）；
    - `DB`（新ゴ/新丸ゴ 特粗）→ H；`B-KL`（リュウミン）→ B；`34`→M；`501`→B。
    """
    token = (raw or "").strip()
    if not token and ps_name and "-" in ps_name:
        token = ps_name.rsplit("-", 1)[-1]
    token = re.sub(r"^AN\s+", "", token)
    t = token.upper().replace("_", "-")
    if t in _WEIGHT_H:
        return "H"
    if t in _WEIGHT_L:
        return "L"
    if t in _WEIGHT_M:
        return "M"
    if t in _WEIGHT_R:
        return "R"
    if t in _WEIGHT_B:
        return "B"
    return "R"


def _pick_name(font: TTFont, name_id: int, lang: int | None = None) -> str | None:
    best: str | None = None
    for rec in font["name"].names:
        if rec.nameID != name_id:
            continue
        try:
            value = rec.toUnicode().strip()
        except Exception:  # noqa: BLE001 - 坏 name 记录跳过
            continue
        if not value:
            continue
        if lang is not None and rec.platformID == 3 and rec.langID == lang:
            return value
        if best is None:
            best = value
    return best


def _family_key_from_en(family_en: str) -> str:
    """英文 family → 家族键（与字体库 familyKey 同口径：小写、去空格/点/下划线，保留连字符）。"""
    return re.sub(r"[\s._]+", "", family_en).lower()


def _canonical_en(family_en: str) -> str:
    """常改 ProN（`G-OTF Jo … ProN`）→ 通常版 `G-OTF … Pro` 的英文 family。"""
    if family_en.startswith("G-OTF Jo ") and family_en.endswith("ProN"):
        return "G-OTF " + family_en[len("G-OTF Jo ") : -1]
    return family_en


def _encode_cmap(cmap: Any) -> bytes:
    """cmap → BMP 位图（8KB / 字体）：用于「这个字体有没有这个字」的快速判断。"""
    buf = bytearray(8192)
    for cp in cmap:
        if 0 <= cp < 0x10000:
            buf[cp >> 3] |= 1 << (cp & 7)
    return bytes(buf)


@dataclass(frozen=True)
class CatalogFont:
    """候选字体目录里的一个 face（OTF/TTF）。"""

    path: str
    file: str
    #: "kanji"/"kana" = 旧 Gakusan 双目录；"library"（正文）/ "library_kana"（假名专用）= 库形态候选
    group: str
    family: str  # 规范 family 显示名（日文；常改与通常版合并到同一 family）
    family_en: str
    family_key: str  # 规范 family 键（小写 slug；original_family_key 用它）
    variant_family: str  # 本 face 自己的 family 名（常改 ProN 时与 family 不同）
    variant_family_en: str
    is_jo: bool
    weight: str  # 界面档位 L/R/M/B/H
    weight_raw: str  # 原字重名（DB / B-KL / AN M / 34 / Medium …）
    ps_name: str
    cmap_bits: bytes = field(repr=False, compare=False)
    #: task-265 / round-32：候选来源（1 原文字体库 / 2 备选替换字体库；
    #: 0 = 外部字体目录回退候选：系统/用户字体目录或用户设置的原文字体目录）
    library_kind: int = 0

    def covers(self, ch: str) -> bool:
        cp = ord(ch)
        if cp < 0 or cp >= 0x10000:
            return False
        return bool(self.cmap_bits[cp >> 3] & (1 << (cp & 7)))


@dataclass(frozen=True)
class Catalog:
    """一次扫描得到的候选字体目录（不可变；按目录+mtime 缓存）。"""

    kanji_dir: str
    kana_dir: str
    fonts: tuple[CatalogFont, ...]

    def fonts_for(self, group: str) -> tuple[CatalogFont, ...]:
        return tuple(f for f in self.fonts if f.group == group)

    def family_count(self, group: str) -> int:
        return len({f.family_key for f in self.fonts if f.group == group})

    def family_fonts(self, family_key: str, *, include_jo: bool = True) -> tuple[CatalogFont, ...]:
        return tuple(
            f
            for f in self.fonts
            if f.family_key == family_key and (include_jo or not f.is_jo)
        )


def _parse_style(font: TTFont, filename: str) -> str:
    style = _pick_name(font, 17)
    if style:
        return style.strip()
    ps = _pick_name(font, 6) or ""
    if "-" in ps:
        return ps.rsplit("-", 1)[-1]
    stem = os.path.splitext(filename)[0]
    match = re.search(r"(?:ProN?|Std|AN)\s+([A-Za-z0-9\-]+)\s*$", stem)
    if match:
        return match.group(1)
    return ""


def _scan_dir(directory: str, group: str) -> list[tuple[CatalogFont, bool]]:
    """扫描一个字体目录 → (CatalogFont 里除 canonical 名称外的部分 + raw en)。"""
    raw: list[dict[str, Any]] = []
    if not os.path.isdir(directory):
        return []
    for filename in sorted(os.listdir(directory)):
        if not filename.lower().endswith((".otf", ".ttf", ".otc", ".ttc")):
            continue
        path = os.path.join(directory, filename)
        try:
            font = TTFont(path, lazy=True, fontNumber=0)
        except Exception:  # noqa: BLE001 - 损坏字体跳过（scan 不因单个坏文件失败）
            continue
        try:
            family_en = (
                _pick_name(font, 16, 0x409)
                or _pick_name(font, 1, 0x409)
                or os.path.splitext(filename)[0]
            ).strip()
            family_ja = (
                _pick_name(font, 16, 0x411)
                or _pick_name(font, 1, 0x411)
                or family_en
            ).strip()
            style = _parse_style(font, filename)
            ps_name = _pick_name(font, 6) or ""
            if not style and "-" in ps_name:
                style = ps_name.rsplit("-", 1)[-1]
            weight = normalize_weight(style, ps_name)
            try:
                cmap = font.getBestCmap() or {}
            except Exception:  # noqa: BLE001
                cmap = {}
            raw.append(
                {
                    "path": path,
                    "file": filename,
                    "family_ja": family_ja,
                    "family_en": family_en,
                    "weight": weight,
                    "weight_raw": style,
                    "ps_name": ps_name,
                    "cmap_bits": _encode_cmap(cmap),
                }
            )
        finally:
            font.close()

    # 规范 family：优先取「非 常改」的通常版名字（常改版合并到通常版 family）。
    canon_names: dict[str, tuple[str, str]] = {}
    for item in raw:
        canon_en = _canonical_en(item["family_en"])
        if canon_en == item["family_en"]:
            canon_names.setdefault(_family_key_from_en(canon_en), (item["family_ja"], canon_en))

    out: list[tuple[CatalogFont, bool]] = []
    for item in raw:
        canon_en = _canonical_en(item["family_en"])
        key = _family_key_from_en(canon_en)
        family_ja, family_en = canon_names.get(key, (item["family_ja"], canon_en))
        is_jo = canon_en != item["family_en"]
        out.append(
            (
                CatalogFont(
                    path=item["path"],
                    file=item["file"],
                    group=group,
                    family=family_ja,
                    family_en=family_en,
                    family_key=key,
                    variant_family=item["family_ja"],
                    variant_family_en=item["family_en"],
                    is_jo=is_jo,
                    weight=item["weight"],
                    weight_raw=item["weight_raw"],
                    ps_name=item["ps_name"],
                    cmap_bits=item["cmap_bits"],
                ),
                is_jo,
            )
        )
    return out


_CATALOG_CACHE: dict[tuple[Any, ...], Catalog] = {}
_CATALOG_LOCK = threading.Lock()


def _dir_stamp(directory: str) -> float | None:
    try:
        return os.stat(directory).st_mtime
    except OSError:
        return None


def load_catalog(kanji_dir: str | None = None, kana_dir: str | None = None) -> Catalog:
    """扫描 / 取缓存旧 Gakusan 双目录（**仅显式 env / 显式参数**的兼容路径）。

    - 未设置环境变量（且未显式传目录）→ `FONT_RECOGNITION_GAKUSAN_NOT_CONFIGURED`；
      默认字体识别不经过这里，而是由 API 层从系统/用户字体目录或字体目录设置建候选；
    - 显式目录缺失 → `FONT_RECOGNITION_FONTS_MISSING`，错误只指向用户显式指定的目录。
    """
    d_kanji, d_kana = font_dirs()
    kanji_dir = kanji_dir if kanji_dir is not None else d_kanji
    kana_dir = kana_dir if kana_dir is not None else d_kana
    if not kanji_dir and not kana_dir:
        raise RecognitionError(
            "FONT_RECOGNITION_GAKUSAN_NOT_CONFIGURED",
            "未配置 Gakusan 兼容字体目录（仅在显式设置 "
            f"{ENV_KANJI_DIR} / {ENV_KANA_DIR} 时使用）。"
            "字体识别默认从系统字体目录（以及当前用户字体目录 / 字体目录设置）读取候选。",
            503,
            kanji_dir="",
            kana_dir="",
        )
    missing = [p for p in (kanji_dir, kana_dir) if not os.path.isdir(p)]
    if missing:
        detail = "；".join(path or "（环境变量未设置）" for path in missing)
        raise RecognitionError(
            "FONT_RECOGNITION_FONTS_MISSING",
            f"字体目录不存在：{detail}。请检查环境变量 {ENV_KANJI_DIR} / {ENV_KANA_DIR} "
            "指定的 Gakusan 兼容字体目录；留空（不设置）时字体识别使用系统字体目录 / 字体目录设置。",
            503,
            missing=missing,
            kanji_dir=kanji_dir,
            kana_dir=kana_dir,
        )
    cache_key = (
        os.path.abspath(kanji_dir),
        os.path.abspath(kana_dir),
        _dir_stamp(kanji_dir),
        _dir_stamp(kana_dir),
    )
    with _CATALOG_LOCK:
        cached = _CATALOG_CACHE.get(cache_key)
        if cached is not None:
            return cached
        fonts: list[CatalogFont] = []
        fonts.extend(cf for cf, _ in _scan_dir(kanji_dir, "kanji"))
        fonts.extend(cf for cf, _ in _scan_dir(kana_dir, "kana"))
        if not fonts:
            raise RecognitionError(
                "FONT_RECOGNITION_FONTS_EMPTY",
                f"字体目录里没有可用的 OTF/TTF 字体：{kanji_dir}；{kana_dir}",
                503,
                kanji_dir=kanji_dir,
                kana_dir=kana_dir,
            )
        catalog = Catalog(kanji_dir=kanji_dir, kana_dir=kana_dir, fonts=tuple(fonts))
        # 只保留当前目录（+上一版）的缓存，避免测试/换目录后无限增长
        _CATALOG_CACHE.clear()
        _CATALOG_CACHE[cache_key] = catalog
        return catalog


def catalog_health() -> dict[str, Any]:
    """旧 Gakusan 兼容目录状态（不抛异常）。

    round-32：只检查**显式 env** 的目录；未设置时返回 ok=false +
    `FONT_RECOGNITION_GAKUSAN_NOT_CONFIGURED`，不再去检查 F:。API 的
    `recognition_health()` 在默认模式下会用系统/用户字体目录（或用户设置的字体目录）覆盖此结果。
    """
    kanji_dir, kana_dir = font_dirs()
    out: dict[str, Any] = {
        "ok": False,
        "engine": ENGINE,
        "kanji_dir": kanji_dir,
        "kana_dir": kana_dir,
        "kanji_dir_exists": os.path.isdir(kanji_dir),
        "kana_dir_exists": os.path.isdir(kana_dir),
        "kanji_fonts": 0,
        "kana_fonts": 0,
        "kanji_families": 0,
        "kana_families": 0,
        "message": "",
    }
    if not kanji_dir and not kana_dir:
        out["code"] = "FONT_RECOGNITION_GAKUSAN_NOT_CONFIGURED"
        out["message"] = (
            "未显式配置 Gakusan 兼容字体目录（可选）；字体识别默认从系统字体目录 / 字体目录设置读取候选。"
        )
        return out
    try:
        cat = load_catalog()
    except RecognitionError as exc:
        out["message"] = exc.message
        out["code"] = exc.code
        return out
    out["kanji_fonts"] = len(cat.fonts_for("kanji"))
    out["kana_fonts"] = len(cat.fonts_for("kana"))
    out["kanji_families"] = cat.family_count("kanji")
    out["kana_families"] = cat.family_count("kana")
    out["ok"] = True
    out["message"] = (
        f"可用：Gakusan {out['kanji_fonts']} faces / {out['kanji_families']} families；"
        f"Gakusan Kana {out['kana_fonts']} faces / {out['kana_families']} families"
    )
    return out


# ---------------------------------------------------------------------------
# 字符分类 / 取样
# ---------------------------------------------------------------------------
_KANA_RANGES = ((0x3041, 0x309F), (0x30A0, 0x30FF), (0xFF66, 0xFF9F))
_KANJI_RANGES = ((0x4E00, 0x9FFF), (0x3400, 0x4DBF), (0xF900, 0xFAFF), (0x20000, 0x2FFFF))
_KANA_EXTRAS = "ー〜～"
_KANJI_EXTRAS = "々〆ヶ〇"


def _is_kana(ch: str) -> bool:
    code = ord(ch)
    return any(lo <= code <= hi for lo, hi in _KANA_RANGES) or ch in _KANA_EXTRAS


def _is_kanji(ch: str) -> bool:
    code = ord(ch)
    return any(lo <= code <= hi for lo, hi in _KANJI_RANGES) or ch in _KANJI_EXTRAS


def classify_char(ch: str) -> str | None:
    """单字符 → `kana` | `kanji` | `alnum` | None（标点/空白/符号/组合浊点不参与打分）。"""
    if not ch or ch.isspace():
        return None
    code = ord(ch)
    if 0x3099 <= code <= 0x309A:  # 组合用浊点/半浊点
        return None
    if ch in _KANA_EXTRAS:
        return "kana"
    category = unicodedata.category(ch)
    if category[0] in ("P", "S", "Z", "C"):
        # 标点/符号/分隔/控制：字体间差异极小或不可靠 → 不参与打分
        return None
    if _is_kana(ch):
        return "kana"
    if _is_kanji(ch):
        return "kanji"
    if ch.isalnum():
        return "alnum"
    return None


def split_text_chars(text: str) -> dict[str, Any]:
    """原文 → 去重保序的 `{kana, kanji, alnum}` 字符表 + `ignored`（被忽略的标点/符号数）。"""
    out: dict[str, Any] = {"kana": [], "kanji": [], "alnum": [], "ignored": 0}
    seen: set[str] = set()
    for ch in text or "":
        if ch in seen:
            continue
        kind = classify_char(ch)
        if kind is None:
            if not ch.isspace():
                out["ignored"] += 1
            continue
        seen.add(ch)
        out[kind].append(ch)
    return out


def front_chars(
    text: str,
    n_kana: int = FRONT_KANA_CHARS,
    n_kanji: int = FRONT_KANJI_CHARS,
) -> dict[str, Any]:
    """task-279：从原文里取「前几个字」= 原文顺序里**前 n_kana 个不同假名 + 前 n_kanji 个不同汉字**。

    - 标点 / 空白 / 符号不算（`classify_char` 为准）；`ー 〜 ～ 々 〆 ヶ 〇` 归各自类；
    - 同一字符只取第一次出现（去重保序，与 `split_text_chars` 的全句表同口径）；
    - 字母数字不进两类，单独去重后作为 `alnum` 返回（只用于「纯字母数字」框和假名/汉字组的兼容回退）；
    - `whole` = 前 n_kana 假名 + 前 n_kanji 汉字（整句统一打分 / 三段式字体的样本）。
    > 顺序是「原文出现顺序」而非阅读顺序（竖排右→左时字符串仍是原文顺序）。
    """
    nk = max(0, int(n_kana))
    nh = max(0, int(n_kanji))
    kana: list[str] = []
    kanji: list[str] = []
    alnum: list[str] = []
    seen: set[str] = set()
    for ch in text or "":
        if ch in seen:
            continue
        kind = classify_char(ch)
        if kind is None:
            continue
        seen.add(ch)
        if kind == "kana" and len(kana) < nk:
            kana.append(ch)
        elif kind == "kanji" and len(kanji) < nh:
            kanji.append(ch)
        elif kind == "alnum":
            alnum.append(ch)
    return {
        "kana": kana,
        "kanji": kanji,
        "alnum": alnum,
        "whole": kana + kanji,
        "n_kana": nk,
        "n_kanji": nh,
    }


def pick_chars(chars: list[str], cap: int = MAX_CHARS_PER_GROUP) -> list[str]:
    """从去重字符表里均匀取最多 `cap` 个（保留首尾；顺序稳定）。"""
    if cap <= 0 or len(chars) <= cap:
        return list(chars)
    if cap == 1:
        return [chars[0]]
    idx = [round(i * (len(chars) - 1) / (cap - 1)) for i in range(cap)]
    out: list[str] = []
    for i in idx:
        ch = chars[i]
        if ch not in out:
            out.append(ch)
    return out


# ---------------------------------------------------------------------------
# 图像：Otsu / 墨迹 / 字号估算
# ---------------------------------------------------------------------------
def otsu_threshold(gray: np.ndarray) -> int:
    """Otsu 阈值（0..255）。"""
    hist = np.bincount(gray.ravel(), minlength=256).astype(np.float64)
    total = float(gray.size)
    if total <= 0:
        return 127
    sum_all = float(np.dot(np.arange(256), hist))
    w0 = 0.0
    s0 = 0.0
    best = -1.0
    thr = 127
    for t in range(256):
        w0 += hist[t]
        if w0 == 0:
            continue
        w1 = total - w0
        if w1 == 0:
            break
        s0 += t * hist[t]
        between = w0 * w1 * (s0 / w0 - (sum_all - s0) / w1) ** 2
        if between > best:
            best = between
            thr = t
    return thr


def crop_to_ink(image: Image.Image) -> tuple[np.ndarray, dict[str, Any]]:
    """裁剪图 → 墨迹 float32 掩码（0..1）。墨迹 = Otsu 两类里的**少数类**（白字黑底也能认）。"""
    gray = np.asarray(image.convert("L"), dtype=np.uint8)
    threshold = otsu_threshold(gray)
    dark = gray <= threshold
    ink_bool = dark if int(dark.sum()) <= int((~dark).sum()) else ~dark
    return ink_bool.astype(np.float32), {
        "otsu": int(threshold),
        "ink_fraction": round(float(ink_bool.mean()), 4),
        "width": int(gray.shape[1]),
        "height": int(gray.shape[0]),
    }


def _connected_components(mask: np.ndarray) -> list[tuple[int, int, int, int, int]]:
    """4-连通域（BFS）→ [(x0, y0, x1, y1, area)]（x1/y1 右/下开区间）。"""
    height, width = mask.shape
    seen = np.zeros((height, width), dtype=bool)
    comps: list[tuple[int, int, int, int, int]] = []
    ys_all, xs_all = np.nonzero(mask)
    for y0, x0 in zip(ys_all.tolist(), xs_all.tolist()):
        if seen[y0, x0]:
            continue
        queue = deque([(y0, x0)])
        seen[y0, x0] = True
        xa = xb = x0
        ya = yb = y0
        area = 0
        while queue:
            cy, cx = queue.popleft()
            area += 1
            if cx < xa:
                xa = cx
            if cx > xb:
                xb = cx
            if cy < ya:
                ya = cy
            if cy > yb:
                yb = cy
            if cy > 0 and mask[cy - 1, cx] and not seen[cy - 1, cx]:
                seen[cy - 1, cx] = True
                queue.append((cy - 1, cx))
            if cy + 1 < height and mask[cy + 1, cx] and not seen[cy + 1, cx]:
                seen[cy + 1, cx] = True
                queue.append((cy + 1, cx))
            if cx > 0 and mask[cy, cx - 1] and not seen[cy, cx - 1]:
                seen[cy, cx - 1] = True
                queue.append((cy, cx - 1))
            if cx + 1 < width and mask[cy, cx + 1] and not seen[cy, cx + 1]:
                seen[cy, cx + 1] = True
                queue.append((cy, cx + 1))
        comps.append((xa, ya, xb + 1, yb + 1, area))
    return comps


def estimate_em(ink: np.ndarray) -> float:
    """估算字号（像素）：连通域长边（宽/高较大者）的 75 分位（跳过小点/噪点）。"""
    comps = _connected_components(ink > 0.5)
    dims = sorted(
        max(x1 - x0, y1 - y0) for x0, y0, x1, y1, area in comps if area >= 6
    )
    if not dims:
        return max(12.0, 0.2 * min(ink.shape[0], ink.shape[1]))
    return float(max(8.0, dims[int(len(dims) * 0.75)]))


# ---------------------------------------------------------------------------
# 渲染模板 / 滑动匹配（cv2 优先；无 cv2 时 numpy FFT 回退）
# ---------------------------------------------------------------------------
try:  # pragma: no cover - 取决于环境
    import cv2 as _cv2
except Exception:  # noqa: BLE001
    _cv2 = None


@lru_cache(maxsize=8192)
def _render_mask(path: str, ch: str, size: int = TEMPLATE_RENDER_SIZE) -> np.ndarray | None:
    """把一个字渲成 float32 墨迹掩码（裁到墨迹 bbox）；缺字/失败 → None。"""
    with _FONT_RENDER_LOCK:
        return _render_mask_locked(path, ch, size)


_FONT_RENDER_LOCK = threading.RLock()


@lru_cache(maxsize=1024)
def _pil_font(path: str, size: int) -> ImageFont.FreeTypeFont | None:
    """task-268：PIL 字体对象缓存（原实现每个 (face, 字) 都 ImageFont.truetype 重新开文件）。"""
    try:
        return ImageFont.truetype(path, size)
    except Exception:  # noqa: BLE001
        return None


def _render_mask_locked(path: str, ch: str, size: int = TEMPLATE_RENDER_SIZE) -> np.ndarray | None:
    font = _pil_font(path, size)
    if font is None:
        return None
    try:
        box = font.getbbox(ch)
    except Exception:  # noqa: BLE001
        return None
    if not box or box[2] <= box[0] or box[3] <= box[1]:
        return None
    pad = 4
    width = box[2] - box[0] + pad * 2
    height = box[3] - box[1] + pad * 2
    canvas = Image.new("L", (max(1, width), max(1, height)), 0)
    draw = ImageDraw.Draw(canvas)
    draw.text((pad - box[0], pad - box[1]), ch, font=font, fill=255)
    arr = np.asarray(canvas, dtype=np.float32) / 255.0
    ys, xs = np.nonzero(arr > 0.25)
    if len(ys) == 0:
        return None
    mask = np.ascontiguousarray(arr[ys.min() : ys.max() + 1, xs.min() : xs.max() + 1])
    mask.setflags(write=False)
    return mask


@lru_cache(maxsize=8192)
def _cached_resized_mask(path: str, ch: str, height: int) -> np.ndarray | None:
    """_(path, ch, height)_ → 已缩放到目标高度的模板（task-268：同一字/字号多候选/多组复用）。"""
    base = _render_mask(path, ch)
    if base is None:
        return None
    mask = _resize_mask(base, height)
    mask.setflags(write=False)
    return mask


def _resize_mask(mask: np.ndarray, height: int) -> np.ndarray:
    """把模板缩放到目标墨迹高度（保持宽高比；cv2 / PIL 均可）。"""
    src_h, src_w = mask.shape
    width = max(4, int(round(src_w * height / max(1, src_h))))
    if _cv2 is not None:
        return _cv2.resize(mask, (width, height), interpolation=_cv2.INTER_AREA)
    img = Image.fromarray((np.clip(mask, 0.0, 1.0) * 255).astype(np.uint8)).resize(
        (width, height), Image.BILINEAR
    )
    return np.asarray(img, dtype=np.float32) / 255.0


def _best_ncc(ink: np.ndarray, template: np.ndarray) -> float:
    """模板在墨迹图上滑动的最大归一化互相关（TM_CCOEFF_NORMED）。"""
    if template.shape[0] >= ink.shape[0] or template.shape[1] >= ink.shape[1]:
        return -1.0
    if _cv2 is not None:
        res = _cv2.matchTemplate(ink, template, _cv2.TM_CCOEFF_NORMED)
        return float(res.max())
    return _best_ncc_numpy(ink, template)


def _best_ncc_numpy(ink: np.ndarray, template: np.ndarray) -> float:
    """无 cv2 时的 numpy FFT 回退实现（TM_CCOEFF_NORMED；较慢，只作降级）。"""
    ih, iw = ink.shape
    th, tw = template.shape
    fh = 1 << int(math.ceil(math.log2(ih + th - 1)))
    fw = 1 << int(math.ceil(math.log2(iw + tw - 1)))
    image_f = np.fft.rfft2(ink, s=(fh, fw))
    tmpl_f = np.fft.rfft2(template[::-1, ::-1], s=(fh, fw))
    corr = np.fft.irfft2(image_f * np.conj(tmpl_f), s=(fh, fw))
    valid = corr[th - 1 : ih, tw - 1 : iw]
    # 窗口均值 / 方差（积分图）
    pad_img = np.pad(ink.astype(np.float64), ((1, 0), (1, 0)))
    ii = pad_img.cumsum(axis=0).cumsum(axis=1)
    ii2 = (pad_img * pad_img).cumsum(axis=0).cumsum(axis=1)
    n = float(th * tw)
    win_sum = ii[th:, tw:] - ii[: ih - th + 1, tw:] - ii[th:, : iw - tw + 1] + ii[: ih - th + 1, : iw - tw + 1]
    win_sq = ii2[th:, tw:] - ii2[: ih - th + 1, tw:] - ii2[th:, : iw - tw + 1] + ii2[: ih - th + 1, : iw - tw + 1]
    t = template.astype(np.float64)
    t_mean = float(t.mean())
    t_ss = float(((t - t_mean) ** 2).sum())
    if t_ss <= 1e-9:
        return 0.0
    num = valid - win_sum * t_mean
    den = np.sqrt(np.maximum(win_sq - win_sum * win_sum / n, 0.0) * t_ss)
    ncc = np.where(den > 1e-9, num / np.maximum(den, 1e-9), 0.0)
    return float(ncc.max()) if ncc.size else -1.0


@dataclass
class FontScore:
    """某候选 face 在一组字符上的得分。"""

    font: CatalogFont
    score: float
    per_char: list[tuple[str, float]]
    used_chars: int


def score_group(
    ink: np.ndarray,
    em: float,
    chars: list[str],
    fonts: tuple[CatalogFont, ...] | list[CatalogFont],
    *,
    scale_factors: tuple[float, ...] = SCALE_FACTORS,
) -> list[FontScore]:
    """一组字符 × 一组候选 face → 每 face 的平均「逐字最佳 NCC」。

    - 每字在 `em * scale` 三档里取最大 NCC（画面字号与估算有误差也能对齐）；
    - 该 face 不覆盖的字符跳过（不当作 0 分）；没有任何覆盖字符 → 不产出该 face。
    """
    if not chars or not fonts:
        return []
    out: list[FontScore] = []
    for font in fonts:
        per_char: list[tuple[str, float]] = []
        for ch in chars:
            if not font.covers(ch):
                continue
            if _render_mask(font.path, ch) is None:
                continue
            best = -1.0
            for factor in scale_factors:
                height = max(8, int(round(em * factor)))
                template = _cached_resized_mask(font.path, ch, height)
                if template is None:
                    continue
                if template.shape[0] >= ink.shape[0] or template.shape[1] >= ink.shape[1]:
                    continue
                ncc = _best_ncc(ink, template)
                if ncc > best:
                    best = ncc
            if best > -1.0:
                per_char.append((ch, max(0.0, float(best))))
        if not per_char:
            continue
        score = float(sum(v for _, v in per_char) / len(per_char))
        out.append(FontScore(font=font, score=score, per_char=per_char, used_chars=len(per_char)))
    return out


def score_group_fast(
    ink: np.ndarray,
    em: float,
    chars: list[str],
    fonts: tuple[CatalogFont, ...] | list[CatalogFont],
    *,
    scale_factors: tuple[float, ...] = SCALE_FACTORS,
    workers: int | None = None,
) -> list[FontScore]:
    """task-268：`score_group` 的并行版（结果与顺序版逐项一致）。

    - `workers is None` / 0 → 自动 `min(8, CPU)` 个线程按 face 分片；
    - `workers <= 1` 或 face 数 < 8 → 直接走 `score_group`（不改 cv2 线程设置，旧路径等价）；
    - 并行时临时 `cv2.setNumThreads(1)`（小图 matchTemplate 默认多线程反而慢），结束后恢复。
      每个 face 独立、只读 ink/模板 → 无共享写，结果确定。
    """
    faces = list(fonts)
    if not chars or not faces:
        return []
    if workers is None or int(workers) <= 0:
        workers = min(SCORE_WORKERS_AUTO_MAX, max(1, os.cpu_count() or 1))
    workers = int(workers)
    if workers <= 1 or len(faces) < 8:
        return score_group(ink, em, chars, faces, scale_factors=scale_factors)
    chunks = [faces[i::workers] for i in range(workers)]
    chunks = [chunk for chunk in chunks if chunk]
    previous_threads: int | None = None
    if _cv2 is not None:
        try:
            previous_threads = int(_cv2.getNumThreads())
            _cv2.setNumThreads(1)
        except Exception:  # noqa: BLE001
            previous_threads = None
    try:
        with ThreadPoolExecutor(max_workers=len(chunks)) as pool:
            parts = list(
                pool.map(
                    lambda chunk: score_group(
                        ink, em, chars, chunk, scale_factors=scale_factors
                    ),
                    chunks,
                )
            )
    finally:
        if _cv2 is not None and previous_threads is not None:
            try:
                _cv2.setNumThreads(previous_threads)
            except Exception:  # noqa: BLE001
                pass
    return [score for part in parts for score in part]


# ---------------------------------------------------------------------------
# 候选聚合 / 置信度
# ---------------------------------------------------------------------------
def _confidence(score: float, margin: float, *, is_first: bool = True) -> str:
    """字体识别置信度（启发式，不是概率）。

    2026-12-27 15:10 用户口径（不再「每条都与下一条对比」）：
    - 第 1 名（或整句候选的 top）：先看分数——够高（≥ HIGH_SCORE=0.60）→ 高；
      **只有与下一名拉不开差距（margin < HIGH_MARGIN=0.05）才降档为中**；分数 < HIGH_SCORE 且 ≥ MEDIUM_SCORE → 中，否则低。
    - 第 2 名及以后：**只看分数，不和下一条对比**：score ≥ MEDIUM_SCORE=0.45 → 中；否则低（不会给「高」）。
      → 列表中置信度只可能是 「高/中/中/低…」 或 「中/中/中/低…」 这类形态；
        不会因为第 4 名与第 5 名分差较大就把第 4 名抬成中、而第 2/3 名低。
    """
    sc = float(score or 0.0)
    # 2026-12-27 22:0x 用户：「字体识别将70以下的显示为低」→ 统一 70% 下限：
    # 任何候选 score < MEDIUM_DISPLAY_SCORE(0.70) 一律 low；≥0.70 时第 1 名才可能 high（且需与下一名拉开 ≥0.05），其余中。
    if sc < MEDIUM_DISPLAY_SCORE:
        return "low"
    if is_first:
        if sc >= HIGH_SCORE:
            return "high" if float(margin or 0.0) >= HIGH_MARGIN else "medium"
        return "medium"
    return "medium"


def _aggregate_group(
    group: str,
    scores: list[FontScore],
    chars: list[str],
    top_k: int,
) -> list[dict[str, Any]]:
    """face 分数 → canonical family 候选（同 family 取最高分字重；含 margin / 置信度）。

    `weights`：该家族各字重（跨常改/通常版取最好）的分数列表；
    `variants`：该家族里的常改 ProN 版 family 名（若被合并计分）。
    """
    by_family: dict[str, list[FontScore]] = {}
    for fs in scores:
        by_family.setdefault(fs.font.family_key, []).append(fs)

    built: list[dict[str, Any]] = []
    for family_key, rows in by_family.items():
        # 每个界面字重取最高分 face（常改/通常版二选一）
        best_by_weight: dict[str, FontScore] = {}
        for fs in rows:
            cur = best_by_weight.get(fs.font.weight)
            if cur is None or fs.score > cur.score:
                best_by_weight[fs.font.weight] = fs
        ranked = sorted(best_by_weight.values(), key=lambda fs: -fs.score)
        top = ranked[0]
        font = top.font
        variants = sorted(
            {fs.font.variant_family for fs in rows if fs.font.is_jo}
        )
        weights = [
            {
                "weight": fs.font.weight,
                "weight_raw": fs.font.weight_raw,
                "score": round(fs.score, 4),
                "file": fs.font.file,
                "variant_family": fs.font.variant_family if fs.font.is_jo else None,
            }
            for fs in ranked
        ]
        built.append(
            {
                "group": group,
                "family": font.family,
                "family_en": font.family_en,
                "family_key": font.family_key,
                "original_family_key": f"1|{font.family_key}|n",
                "weight": font.weight,
                "weight_raw": font.weight_raw,
                "score": round(top.score, 4),
                "file": font.file,
                "variant_family": font.variant_family if font.is_jo else None,
                "used_chars": top.used_chars,
                "used_text": "".join(ch for ch, _ in top.per_char),
                "weights": weights,
                "variants": variants,
                "library_kind": int(getattr(font, "library_kind", 0) or 0),
            }
        )
    built.sort(key=lambda item: (-item["score"], item["family_key"]))
    for index, item in enumerate(built):
        nxt = built[index + 1]["score"] if index + 1 < len(built) else 0.0
        item["rank"] = index + 1
        item["margin"] = round(max(0.0, item["score"] - nxt), 4)
        item["tie"] = item["margin"] < TIE_MARGIN
        item["confidence"] = _confidence(item["score"], item["margin"], is_first=(index == 0))
    return built[: max(1, top_k)]


def _short_candidate(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if item is None:
        return None
    return {
        "family": item["family"],
        "family_en": item["family_en"],
        "family_key": item["family_key"],
        "weight": item["weight"],
        "weight_raw": item["weight_raw"],
        "score": item["score"],
    }


def cover_fonts(
    fonts: tuple[CatalogFont, ...] | list[CatalogFont],
    chars: list[str],
    *,
    min_ratio: float = 1.0,
) -> list[CatalogFont]:
    """task-265：只保留覆盖了足够多待测字符的候选 face（整句 / 假名 / 汉字统一口径）。

    旧 Gakusan 池都是全字库，缺字极少；原文字体库里有大量设计字体（部分只含假名 / 少量汉字），
    若不过滤，缺字字体只用 1-2 个字符的分数平均就可能“以少胜多”。默认要求覆盖全部取样子符；
    `min_ratio` 可放宽（如 0.8）。
    """
    if not chars:
        return []
    need = max(1, int(math.ceil(len(chars) * float(min_ratio))))
    return [f for f in fonts if sum(1 for ch in chars if f.covers(ch)) >= need]


def filter_library_singles(
    candidates: list[dict[str, Any]],
    *,
    margin: float = LIBRARY_REPLACEMENT_TIE_MARGIN,
) -> list[dict[str, Any]]:
    """task-265：整句库候选去近重复 —— 备选库(kind=2)与原文库(kind=1)最高分差 ≤ margin 时，
    丢掉备选库那一条（同一字形在原文库与备选库都有时，原字体身份优先 = kind=1）。

    `family_key` 不同的备选库字体若明显高于原文库最高分（> margin）仍保留。
    """
    kind1 = [c for c in candidates if int(c.get("library_kind") or 0) == 1]
    if not kind1:
        return list(candidates)
    best_kind1 = max(float(c.get("score") or 0.0) for c in kind1)
    kept: list[dict[str, Any]] = []
    for cand in candidates:
        if int(cand.get("library_kind") or 0) == 2 and float(cand.get("score") or 0.0) <= best_kind1 + float(margin):
            continue
        kept.append(cand)
    return kept


# ---------------------------------------------------------------------------
# task-259：组合结果（combos）—— 假名简称+% / 汉字简称+%（不再分两区展示）
# ---------------------------------------------------------------------------
def short_font_name(family_ja: str = "", family_zh: str = "", family: str = "") -> str:
    """从字体名派生识别行显示的短名（用户 22:5x）：优先日文名 family_ja → family_zh → family；
    删厂牌/系列前缀（G-OTF / A-OTF / A P-OTF / A_KSO …）与款式后缀（Pro / ProN / Std / StdN / Min2 / Pr5 / Pr5N …）。

    例：`G-OTF 太ゴB101 Pro`→`太ゴB101` · `G-OTF 新丸ゴ Pro`→`新丸ゴ` · `G-OTF リュウミン Pro`→`リュウミン` ·
    `G-OTF アンチック Std`→`アンチック` · `G-OTF 常改新ゴ ProN`→`常改新ゴ` · `A P-OTF フォーク ProN`→`フォーク`。
    去不掉 / 空 → 原样回退（不抛错、不查硬编码表）。
    """
    raw = ""
    for value in (family_ja, family_zh, family):
        text = str(value or "").strip()
        if text:
            raw = text
            break
    if not raw:
        return ""
    name = FONT_NAME_PREFIX_RE.sub("", raw, count=1).strip()
    name = FONT_NAME_SUFFIX_RE.sub("", name, count=1).strip()
    return name or raw


def short_name_for(family_key: str, family: str = "", family_en: str = "") -> str:
    """候选 → 短名（旧入口，保留兼容；内部改用 `short_font_name` 派生，不再有硬编码简称表）。"""
    return (
        short_font_name("", "", family)
        or short_font_name("", "", family_en)
        or str(family_key or "")
    )


def _combo_pct(score: float) -> int:
    """匹配度百分比（0–100 整数；`score` 是逐字 NCC 均值，不是概率）。"""
    return int(float(score) * 100 + 0.5)


def _combo_ok(score: float) -> bool:
    """匹配度（四舍五入后的 %）≥ 60 才进 `combos`（与显示口径一致）。"""
    return _combo_pct(score) >= COMBO_MIN_PERCENT


def _combine_score(kana_score: float, kana_used: int, kanji_score: float, kanji_used: int) -> float:
    """综合匹配度 = 按 `used_chars` 加权的 NCC 均值（= 合并两半逐字分的总均值）。"""
    nk = max(0, int(kana_used or 0))
    nh = max(0, int(kanji_used or 0))
    if nk + nh <= 0:
        return round((float(kana_score) + float(kanji_score)) / 2.0, 4)
    return round((float(kana_score) * nk + float(kanji_score) * nh) / (nk + nh), 4)


def _combo_part(cand: dict[str, Any]) -> dict[str, Any]:
    """一个半边的展示 part（简称 / 字重 / 匹配度）。"""
    key = str(cand.get("family_key") or "")
    return {
        "family_key": key,
        "family": str(cand.get("family") or ""),
        "short_name": short_name_for(key, str(cand.get("family") or ""), str(cand.get("family_en") or "")),
        "weight": str(cand.get("weight") or ""),
        "weight_raw": str(cand.get("weight_raw") or ""),
    }


# ---------------------------------------------------------------------------
# task-279：「前几个字」取样 + 三类候选（整句 single / 假名+配对汉字 combo / 假名专用未配对）
# ---------------------------------------------------------------------------
#: 三类候选（`combo_kind`）：整句同字体（假名+汉字一起扫）/ 假名专用+配对汉字（分别扫）/ 假名专用未配对（只扫假名）。
#: 前端与展示顺序用这几组；`combo_kind` 与 `kind` 的映射见 `_COMBO_KIND_OF_KIND`。
KIND_SINGLE_UNIFIED = "single_unified"
KIND_COMBO_PAIRED = "combo_paired"
KIND_KANA_ONLY = "kana_only"
KIND_KANJI_ONLY = "kanji_only"
KIND_GROUP_ORDER = (KIND_SINGLE_UNIFIED, KIND_COMBO_PAIRED, KIND_KANA_ONLY, KIND_KANJI_ONLY)
_COMBO_KIND_OF_KIND = {
    "single": KIND_SINGLE_UNIFIED,
    "combo": KIND_COMBO_PAIRED,
    "kana_only": KIND_KANA_ONLY,
    "kanji_only": KIND_KANJI_ONLY,
}
_COMBO_KIND_LABEL = {
    KIND_SINGLE_UNIFIED: "整句同字体（假名+汉字一起扫）",
    KIND_COMBO_PAIRED: "假名专用 + 配对汉字（分别扫）",
    KIND_KANA_ONLY: "假名专用（只扫假名）",
    KIND_KANJI_ONLY: "汉字（只扫汉字）",
}


def _combo_kind_of(row: dict[str, Any]) -> str:
    if row.get("combo_kind"):
        return str(row["combo_kind"])
    return _COMBO_KIND_OF_KIND.get(str(row.get("kind") or ""), KIND_SINGLE_UNIFIED)


def _combo_groups_summary(combos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """task-279：按三类汇总展示行（数量 / 最佳分；`id` 用于前端定位）。

    2026-12-27：`rank` 与 margin/confidence 改为全局（combos 列表按最终置信度全局排序 + 连续 1..n）→
    组汇总里的 `best_id/best_score/best_percent/ids` 取该组在全局顺序中的第一行（仍保留，前端若要按类分组显示可用），
    但前端应当直接按 `combos` 顺序渲染（顺序=rank），不要按 combo_groups 重排。
    """
    out: list[dict[str, Any]] = []
    for ck in KIND_GROUP_ORDER:
        members = [c for c in combos if _combo_kind_of(c) == ck]
        if not members:
            continue
        best = max(members, key=lambda c: (float(c.get("score") or 0.0), -int(c.get("rank") or 10**9)))
        out.append(
            {
                "combo_kind": ck,
                "label": _COMBO_KIND_LABEL[ck],
                "kind": str(best.get("kind") or ""),
                "count": len(members),
                "best_id": str(best.get("id") or ""),
                "best_score": float(best.get("score") or 0.0),
                "best_percent": int(best.get("percent") or 0),
                "best_rank": int(best.get("rank") or 0),
                "ids": [str(c.get("id") or "") for c in members],
            }
        )
    return out


def canonicalize_kana_pairs(
    kana_pairs: dict[str, str] | None,
    kana_pool: tuple[CatalogFont, ...] | list[CatalogFont] | None = None,
    kanji_pool: tuple[CatalogFont, ...] | list[CatalogFont] | None = None,
) -> dict[str, str]:
    """task-279：把 `font_kana_pair` 的 key 规范成**候选里的 canonical family_key**。

    背景（task-277 发现）：库驱动候选把「常改 ProN」并进通常版 canonical family
    （`g-otfjoshingopron` → `g-otfshingopro`，`is_jo=True`、`variant_family_en=原 family_en`）。
    而 `font_kana_pair.kanji_family_key` 可能记的是常改自己的 key（如 `.demo` 里
    `g-otfantiquestd → g-otfjoshingopron`，实际是「常改新ゴ ProN」）→ 库里查不到候选，
    配对永远失效、アンチック 永远只能走 kana_only。

    规则（通用，不硬编码字体名）：
    - 真值 = 候选池里存在该 canonical family（`kanji_pool` 的 `family_key`）；
    - 若不是，但 `kanji_pool` 里有 face 的 `variant_family_en`/`family_en` 归一后等于该 key（常改被并入）；
    - 或按字体名同一套 canon（`_canonical_en`）算出 canonical key 且候选池存在；
    - 以上都不成立 → 保持原值（视为未配对 / 缺字体，由上层给 note）。
    kana 侧 key 同理（`.demo` 的 kana 都是通常版，不变）。
    """
    pairs: dict[str, str] = {}
    raw = {
        str(k).strip(): str(v).strip()
        for k, v in (kana_pairs or {}).items()
        if str(k).strip() and str(v).strip()
    }
    if not raw:
        return pairs
    alias_kanji: dict[str, str] = {}
    for f in kanji_pool or ():
        keys = [f.family_key]
        for en in (getattr(f, "variant_family_en", ""), getattr(f, "family_en", ""), getattr(f, "variant_family", "")):
            if not en:
                continue
            keys.append(_family_key_from_en(en))
            try:
                canon = _canonical_en(en)
                if canon:
                    keys.append(_family_key_from_en(canon))
            except Exception:  # noqa: BLE001 - 别名归一失败不影响主映射
                pass
        for k in keys:
            if k and k not in alias_kanji:
                alias_kanji[k] = f.family_key
    alias_kana: dict[str, str] = {}
    for f in kana_pool or ():
        keys = [f.family_key]
        for en in (getattr(f, "variant_family_en", ""), getattr(f, "family_en", ""), getattr(f, "variant_family", "")):
            if not en:
                continue
            keys.append(_family_key_from_en(en))
            try:
                canon = _canonical_en(en)
                if canon:
                    keys.append(_family_key_from_en(canon))
            except Exception:  # noqa: BLE001
                pass
        for k in keys:
            if k and k not in alias_kana:
                alias_kana[k] = f.family_key
    for kana_key, kanji_key in raw.items():
        ck = alias_kana.get(kana_key, kana_key)
        cj = alias_kanji.get(kanji_key, kanji_key)
        pairs.setdefault(ck, cj)
    return pairs


def _pair_state(
    pairs: dict[str, str],
    kana_key: str,
    kanji_by_key: dict[str, dict[str, Any]],
    has_kanji: bool,
) -> tuple[str, dict[str, Any] | None]:
    """假名 family 的配对状态 → (state, kanji_cand)。

    `paired`=配对表有 / 汉字候选在池（即便分数 <60% 也是「有搭配」）；
    `missing_kanji_font`=配对表有，但搭配的汉字字体不在候选池（缺字体/改名）；
    `unpaired`=配对表没有；`no_kanji_text`=原文没有汉字（无需搭配）。
    """
    if kana_key not in pairs:
        return ("unpaired" if has_kanji else "no_kanji_text"), None
    cand = kanji_by_key.get(pairs[kana_key])
    if cand is not None:
        return "paired", cand
    # 配对表里有、但配对汉字字体不在候选池 → missing_kanji_font（缺字体/改名）。
    # 2026-12-27：纯假名框时 kanji_by_key 为空（kanji 不打分）但 recognize_text 会把「配对表里设置的、
    # 且在池里的」配对汉字放进 kanji_all 的占位（`_pair_placeholder=True`），所以 pure-kana 有配对的仍走 paired。
    return "missing_kanji_font", None


def build_combos(
    *,
    kana_all: list[dict[str, Any]],
    kanji_all: list[dict[str, Any]],
    kana_in_body: list[dict[str, Any]] | None = None,
    kana_source: dict[str, Any] | None = None,
    kana_pairs: dict[str, str] | None = None,
    top_k: int = DEFAULT_TOP_K,
    has_kana: bool = True,
    has_kanji: bool = True,
    library_singles: list[dict[str, Any]] | None = None,
    demote_unpaired_kana_only: bool = False,
    kana_samples: list[str] | None = None,
    kanji_samples: list[str] | None = None,
    whole_samples: list[str] | None = None,
) -> list[dict[str, Any]]:
    """task-259/279：把假名/汉字两半的结果**合成一行**（用户 22:4x 拍板；task-279 改为三类 + 只扫假名不再被压）。

    task-279 规则（用户「识别不应该是纯设计……应该有字体搭配就分别扫，没搭配就只扫假名，其它字体假名汉字一起扫」）：

    - `single`（`combo_kind=single_unified`）：非假名专用字体（正文字体 / 设计字体）**假名+汉字一起扫**：
      整句一个分（字体库 `library_singles` = 同一字体对「前 N 假名 + 前 M 汉字」统一打的整句分）；
      只有假名/只有汉字时 = 该字体只对那一类字打分（仍是 `single`）。
    - `combo`（`combo_kind=combo_paired`）：假名专用 family 在配对表里有搭配汉字字体 → **分别扫**：
      假名字体只评假名、配对汉字字体只评汉字；`score = used_chars 加权均值`；**两半各自 ≥ 60% 且综合 ≥ 60%** 才出；
      否则退回 kana_only（note 说明是哪一半没到线）。`paired=True`、`kana_family_key` / `kanji_family_key`。
    - `kana_only`（`combo_kind=kana_only`）：假名专用 family **没有配对**（或配对字体缺字体/没到线）→
      **只扫假名、跳过汉字部分**：`score` 只来自假名样本，绝不因为原文有汉字而给 0/扣分/被隐藏；
      `paired=False`、`kana_unpaired=True`、`has_kanji=原文有没有汉字`、`note` 标「只扫假名 / 非整句」。
    - 纯假名框 + 假名专用字体**有配对汉字字体**（`font_kana_pair` 设置了）→ `kind=combo` 优先组合行：
      `combo_score_semantics="kana_only"`、`paired=True`、`kanji` 为配对字体展示（`score=None`、`paired_display_only=True`）、
      `score/percent` = 假名分（同池同尺度 single_unified 分；无汉字不能编分）；排在 `combos` 最前（tier -2）。
      没有设置配对 / 配对字体不在池 → 不产生 combo，`kana_only`（`kana_unpaired=True`）。仍按「无汉字=只用假名部分」：
      假名专用与正文字体同池同尺度评分（`single_unified`），有配对的同 family single 被优先组合行取代（去重）。
    - `kanji_only`：原文没有可扫的假名（只有汉字）→ 只扫汉字。
    - 过滤：所有展示的匹配度 < 60% 的候选都不进 `combos`（用户：「先忽略置信度60以下的」）。
    - **2026-12-27（用户 00:50）**：`combos` 按**最终置信度（score / percent）全局降序**，`rank` 全局连续 1、2、3…；
      同分时 combo > single > kana_only > kanji_only（再按 id 稳定）。不再按类别各自编号（避免两个 1）。
      例外：纯假名框的「优先组合」行（tier -2）与未配对 `kana_only` 行（tier -1）在候选前展示（用户：只要假名的框
      识别出对应假名字体也应该优先展示组合，除非没有设置汉字字体）；有汉字 + 未配对 `kana_only` 排到整句同字体之后
      （tier 1，不扣分）。`margin`/`confidence` 是与**同 tier 档**下一名的差距（普通档内 combo/single 等按全局分数比）。
    - `samples` / `kana_samples` / `kanji_samples` / `whole_samples`：可传实际参与打分的字符（P 优先 / M 回退），
      缺省用 `used_text` 或类分样本；`used_chars` 为该行实际计入的字符数。
    """
    pairs = {
        str(k).strip(): str(v).strip()
        for k, v in (kana_pairs or {}).items()
        if str(k).strip() and str(v).strip()
    }
    kanji_by_key = {str(c["family_key"]): c for c in (kanji_all or []) if c.get("family_key")}
    recommended = str((kana_source or {}).get("recommended") or "none")
    rows: list[dict[str, Any]] = []
    kana_samples_list = [str(s) for s in (kana_samples or []) if str(s)]
    kanji_samples_list = [str(s) for s in (kanji_samples or []) if str(s)]
    whole_samples_list = [str(s) for s in (whole_samples or []) if str(s)]

    def part_with_score(cand: dict[str, Any], role: str, default_samples: list[str]) -> dict[str, Any]:
        part = _combo_part(cand)
        score = float(cand.get("score") or 0.0)
        used_text = str(cand.get("used_text") or "")
        if used_text:
            samples = [s for s in default_samples if s in used_text]
            if not samples:
                samples = [s for s in used_text if s]
        else:
            # 没带 used_text（旧调用 / 合成候选）：直接采用调用方给的类样本（前 N 假名 / 前 M 汉字）
            samples = [s for s in default_samples if s]
        part["score"] = round(score, 4)
        part["percent"] = _combo_pct(score)
        # 实际计入字符数：优先样本长度；无样本（旧调用/单测 _fake_cand 没给 used_text）→ 用候选声明的 used_chars
        declared = int(cand.get("used_chars") or 0)
        part["used_chars"] = len(samples) if samples else declared
        part["samples"] = "".join(samples)
        part["scope"] = role
        part["role"] = role
        return part

    def make_combo(kana_cand: dict[str, Any], kanji_cand: dict[str, Any]) -> dict[str, Any] | None:
        ks = float(kana_cand.get("score") or 0.0)
        js = float(kanji_cand.get("score") or 0.0)
        if not _combo_ok(ks) or not _combo_ok(js):
            return None
        kpart = part_with_score(kana_cand, "kana", kana_samples_list)
        jpart = part_with_score(kanji_cand, "kanji", kanji_samples_list)
        score = _combine_score(ks, kpart["used_chars"], js, jpart["used_chars"])
        if not _combo_ok(score):
            return None
        used = kpart["used_chars"] + jpart["used_chars"]
        return {
            "id": f"combo:{kpart['family_key']}+{jpart['family_key']}",
            "kind": "combo",
            "combo_kind": KIND_COMBO_PAIRED,
            "combo_kind_label": _COMBO_KIND_LABEL[KIND_COMBO_PAIRED],
            "display": f"{kpart['short_name']} {kpart['percent']}% {jpart['short_name']} {jpart['percent']}%",
            "short": f"{kpart['short_name']} + {jpart['short_name']}",
            "kana": kpart,
            "kanji": jpart,
            "score": score,
            "percent": _combo_pct(score),
            "scope": "kana+kanji",
            "used_chars": used,
            "samples": {"kana": kpart["samples"], "kanji": jpart["samples"], "whole": ""},
            "paired": True,
            "kana_family_key": kpart["family_key"],
            "kanji_family_key": jpart["family_key"],
            "note": "假名专用 + 配对汉字分别扫（假名字体只评假名、配对汉字字体只评汉字）",
            "apply": {
                "original_family_key": str(kana_cand.get("original_family_key") or f"1|{kpart['family_key']}|n"),
                "weight": kpart["weight"],
                "kana_family_key": kpart["family_key"],
                "kanji_family_key": jpart["family_key"],
            },
        }

    def make_single(kana_cand: dict[str, Any], kanji_cand: dict[str, Any]) -> dict[str, Any] | None:
        ks = float(kana_cand.get("score") or 0.0)
        js = float(kanji_cand.get("score") or 0.0)
        if not _combo_ok(ks) or not _combo_ok(js):
            return None
        k_used = int(kana_cand.get("used_chars") or 0) or len(kana_samples_list)
        j_used = int(kanji_cand.get("used_chars") or 0) or len(kanji_samples_list)
        score = _combine_score(ks, k_used, js, j_used)
        if not _combo_ok(score):
            return None
        key = str(kanji_cand.get("family_key") or "")
        part = _combo_part(kanji_cand)
        part.update(
            {
                "kana_score": round(ks, 4),
                "kanji_score": round(js, 4),
                "score": score,
                "percent": _combo_pct(score),
                "role": "whole",
                "scope": "whole",
                "used_chars": k_used + j_used,
                "samples": "".join(kana_samples_list) + "".join(kanji_samples_list),
            }
        )
        return {
            "id": f"single:{key}",
            "kind": "single",
            "combo_kind": KIND_SINGLE_UNIFIED,
            "combo_kind_label": _COMBO_KIND_LABEL[KIND_SINGLE_UNIFIED],
            "display": f"{part['short_name']} {part['percent']}%",
            "short": part["short_name"],
            "single": part,
            "score": score,
            "percent": _combo_pct(score),
            "scope": "whole",
            "used_chars": k_used + j_used,
            "samples": {"kana": "".join(kana_samples_list), "kanji": "".join(kanji_samples_list), "whole": part["samples"]},
            "paired": False,
            "note": "整句同一字体（假名也来自它；假名+汉字统一打分）",
            "apply": {
                "original_family_key": str(kanji_cand.get("original_family_key") or f"1|{key}|n"),
                "weight": part["weight"],
            },
        }

    def make_kana_only(kana_cand: dict[str, Any], note: str | None = None) -> dict[str, Any] | None:
        ks = float(kana_cand.get("score") or 0.0)
        if not _combo_ok(ks):
            return None
        part = part_with_score(kana_cand, "kana", kana_samples_list)
        return {
            "id": f"kana_only:{part['family_key']}",
            "kind": "kana_only",
            "combo_kind": KIND_KANA_ONLY,
            "combo_kind_label": _COMBO_KIND_LABEL[KIND_KANA_ONLY],
            "display": f"{part['short_name']} {part['percent']}%",
            "short": part["short_name"],
            "kana": part,
            "score": round(ks, 4),
            "percent": _combo_pct(ks),
            "scope": "kana",
            "used_chars": part["used_chars"],
            "samples": {"kana": part["samples"], "kanji": "", "whole": ""},
            "paired": False,
            "kana_family_key": part["family_key"],
            "note": note,
            "apply": {
                "original_family_key": str(kana_cand.get("original_family_key") or f"1|{part['family_key']}|n"),
                "weight": part["weight"],
            },
        }

    def make_priority_kana_combo(
        kana_cand: dict[str, Any], kanji_cand: dict[str, Any], kanji_key: str | None = None
    ) -> dict[str, Any] | None:
        """2026-12-27（用户 00:50）：纯假名框（原文没有汉字）+ 假名专用字体**设置了配对汉字字体且在候选池** →
        优先展示「假名+配对汉字」组合。

        - 假名那一半：照常评分（只评假名样本）；`score/percent` = 假名分（没有汉字可评，不能编分）。
        - 配对汉字那一半：只作 `kanji` 搭配展示（family/weight 从配对字体 `kanji_cand`；权重优先常规档 R/M，其次 L/B/H…），
          `score=None`、`percent=None`，`used_chars=0`、`samples=""`；`combo_score_semantics="kana_only"` 标明。
        - `combo_kind` 仍用 `combo_paired`（同一类「假名专用 + 配对汉字」）；`paired=True`；
          `apply.kanji_family_key` = 配对汉字（前端/原字体应用时一并写入）；`kana_unpaired=False`。
        - 没有配对 / 配对字体不在池 → 不调用（上层走 kana_only / single，不显示组合）。
        """
        ks = float(kana_cand.get("score") or 0.0)
        if not _combo_ok(ks):
            return None
        kpart = part_with_score(kana_cand, "kana", kana_samples_list)
        key = str(kanji_key or kanji_cand.get("family_key") or "")
        # 配对汉字字体的常规档字重（R 优先，其次 M…）；若无 weights 信息就用 kanji_cand 本身的 weight。
        weight = str(kanji_cand.get("weight") or "R")
        weights = [str(w.get("weight") or "") for w in (kanji_cand.get("weights") or []) if w.get("weight")] or [
            str(w) for w in (kanji_cand.get("weight_list") or []) if str(w)
        ]
        if weights:
            for pref in ("R", "M", "L", "B", "H", "DB", "E", "U"):
                if pref in weights:
                    weight = pref
                    break
            else:
                weight = sorted(weights)[0]
        fam_name = str(kanji_cand.get("family") or "") or key
        fam_short = str(kanji_cand.get("short_name") or "") or short_font_name("", "", fam_name) or key
        jpart: dict[str, Any] = {
            "family_key": key,
            "family": fam_name,
            "family_en": str(kanji_cand.get("family_en") or fam_name),
            "short_name": fam_short,
            "weight": weight,
            "weight_raw": weight,
            "score": None,
            "percent": None,
            "used_chars": 0,
            "samples": "",
            "scope": "kanji",
            "role": "kanji",
            "paired_display_only": True,
            "library_kind": int(kanji_cand.get("library_kind") or 0),
        }
        return {
            "id": f"combo:{kpart['family_key']}+{jpart['family_key']}",
            "kind": "combo",
            "combo_kind": KIND_COMBO_PAIRED,
            "combo_kind_label": _COMBO_KIND_LABEL[KIND_COMBO_PAIRED],
            "display": f"{kpart['short_name']} {kpart['percent']}% {jpart['short_name']}（配对汉字）",
            "short": f"{kpart['short_name']} + {jpart['short_name']}",
            "kana": kpart,
            "kanji": jpart,
            "score": round(ks, 4),
            "percent": _combo_pct(ks),
            "scope": "kana+kanji",
            "used_chars": kpart["used_chars"],
            "samples": {"kana": kpart["samples"], "kanji": "", "whole": ""},
            "paired": True,
            "kana_family_key": kpart["family_key"],
            "kanji_family_key": jpart["family_key"],
            "combo_score_semantics": "kana_only",
            "kana_unpaired": False,
            "has_kanji": False,
            "note": (
                "假名专用 + 配对汉字（原文没有汉字 → 只评假名分；配对汉字字体仅作搭配展示，未评汉字）"
            ),
            "apply": {
                "original_family_key": str(kana_cand.get("original_family_key") or f"1|{kpart['family_key']}|n"),
                "weight": kpart["weight"],
                "kana_family_key": kpart["family_key"],
                "kanji_family_key": jpart["family_key"],
            },
        }

    def make_kanji_only(kanji_cand: dict[str, Any]) -> dict[str, Any] | None:
        js = float(kanji_cand.get("score") or 0.0)
        if not _combo_ok(js):
            return None
        part = part_with_score(kanji_cand, "kanji", kanji_samples_list)
        return {
            "id": f"kanji_only:{part['family_key']}",
            "kind": "kanji_only",
            "combo_kind": KIND_KANJI_ONLY,
            "combo_kind_label": _COMBO_KIND_LABEL[KIND_KANJI_ONLY],
            "display": f"{part['short_name']} {part['percent']}%",
            "short": part["short_name"],
            "kanji": part,
            "score": round(js, 4),
            "percent": _combo_pct(js),
            "scope": "kanji",
            "used_chars": part["used_chars"],
            "samples": {"kana": "", "kanji": part["samples"], "whole": ""},
            "paired": False,
            "kanji_family_key": part["family_key"],
            "note": None,
            "apply": {
                "original_family_key": str(kanji_cand.get("original_family_key") or f"1|{part['family_key']}|n"),
                "weight": part["weight"],
            },
        }

    def make_library_single(cand: dict[str, Any]) -> dict[str, Any] | None:
        """task-265/279：字体库整句 single 候选（字体库非假名专用字体：假名+汉字一起打分，不是两半加权）。

        `score` 就是「前 N 假名 + 前 M 汉字」样本（纯假名/纯汉字框 = 该字体对前 N / 前 M 字）的逐字最佳 NCC 均值。
        """
        score = float(cand.get("score") or 0.0)
        if not _combo_ok(score):
            return None
        key = str(cand.get("family_key") or "")
        part = _combo_part(cand)
        used_text = str(cand.get("used_text") or "")
        if whole_samples_list:
            samples = "".join(s for s in whole_samples_list if s in used_text) if used_text else "".join(whole_samples_list)
        else:
            samples = "".join(s for s in used_text if s)
        used = len(samples) or int(cand.get("used_chars") or 0)
        part.update(
            {
                "score": round(score, 4),
                "percent": _combo_pct(score),
                "library_kind": int(cand.get("library_kind") or 0),
                "role": "whole",
                "scope": "whole",
                "used_chars": used,
                "samples": samples,
            }
        )
        kana_part = "".join(s for s in kana_samples_list if s in samples)
        kanji_part = "".join(s for s in kanji_samples_list if s in samples)
        return {
            "id": f"single:{key}",
            "kind": "single",
            "combo_kind": KIND_SINGLE_UNIFIED,
            "combo_kind_label": _COMBO_KIND_LABEL[KIND_SINGLE_UNIFIED],
            "display": f"{part['short_name']} {part['percent']}%",
            "short": part["short_name"],
            "single": part,
            "score": round(score, 4),
            "percent": _combo_pct(score),
            "scope": "whole",
            "used_chars": used,
            "samples": {"kana": kana_part, "kanji": kanji_part, "whole": samples},
            "paired": False,
            "note": "同一字体假名+汉字一起扫（整句统一打分；字体库候选）",
            "library_kind": int(cand.get("library_kind") or 0),
            "apply": {
                "original_family_key": str(
                    cand.get("original_family_key") or f"1|{key}|n"
                ),
                "weight": part["weight"],
            },
        }

    if recommended == "body":
        seen: set[str] = set()
        for body_cand in kana_in_body or []:
            key = str(body_cand.get("family_key") or "")
            if not key or key in seen:
                continue
            kanji_cand = kanji_by_key.get(key)
            if kanji_cand is None:
                continue
            seen.add(key)
            row = make_single(body_cand, kanji_cand)
            if row is not None:
                rows.append(row)
    elif recommended in ("kana", "ambiguous"):
        for kana_cand in kana_all:
            key = str(kana_cand.get("family_key") or "")
            row: dict[str, Any] | None = None
            state, kanji_cand = _pair_state(pairs, key, kanji_by_key, bool(has_kanji))
            if not has_kanji and state == "paired" and key in pairs and pairs[key] in kanji_by_key:
                # 2026-12-27 用户：「只要假名的框识别出对应假名字体也应该优先展示组合，除非没有设置汉字字体」。
                # 纯假名框（原文没有汉字）：假名专用 family 在配对表里设置了配对汉字字体，且该配对字体在候选池/字体库里
                # （`recognize_text` 为纯假名给配对汉字建了 `_pair_placeholder` 占位，`pairs[key] in kanji_by_key`）→
                # 展示「假名+配对汉字」组合行。组合行的假名分取**同池同尺度**（whole/single_unified）的该假名专用字体分
                # （`make_combo_prio`：有同池同尺度分就用它，没有就用 kana 池分）；配对汉字那一半没有原文字符可扫
                # （不编造汉字匹配分）：`kanji` 只作搭配展示（权重首选常规档 R/M…），`kanji.score/percent` 为 None，
                # `note` 写明仅作搭配展示（未评汉字）。
                # 没设置配对 / 配对汉字字体不在候选池（如旧 G-OTF 的配对字体已不在库）→ 不显示组合，走下面 kana_only/
                # single（不回归 12/13 フォーク 9/10）。
                row = make_priority_kana_combo(kana_cand, kanji_cand, pairs[key])
                if row is None:
                    row = make_kana_only(kana_cand)
            elif state == "paired" and kanji_cand is not None and kanji_cand.get("_pair_placeholder"):
                # 纯假名 + 配对字体在池（占位）但未建优先组合（例如同池同尺度 single 已有同 family 行）→ 不重复造 combo。
                row = make_kana_only(kana_cand)
            elif state == "paired" and kanji_cand is not None:
                row = make_combo(kana_cand, kanji_cand)
                if row is None:
                    row = make_kana_only(
                        kana_cand,
                        note="有配对汉字字体，但假名或配对汉字匹配度低于 60% → 只显示假名部分（只扫假名）",
                    )
            elif state == "missing_kanji_font":
                row = make_kana_only(
                    kana_cand,
                    note="有配对记录，但配对汉字字体不在候选池（缺字体/不在原文字体库）→ 只扫假名（非整句）",
                )
            else:
                # 未配对 → 只扫假名部分，不扫汉字（不因缺汉字字体被隐藏或扣分）
                if state == "unpaired":
                    row = make_kana_only(
                        kana_cand,
                        note="假名专用（未配对 / 缺汉字字体）→ 只扫假名，跳过汉字部分（非整句，未评汉字）",
                    )
                else:
                    row = make_kana_only(kana_cand)
            if row is not None:
                rows.append(row)
    elif recommended == "none":
        if not has_kana or not kana_all:
            for kanji_cand in kanji_all:
                row = make_kanji_only(kanji_cand)
                if row is not None:
                    rows.append(row)
        else:
            for kana_cand in kana_all:
                row = make_kana_only(kana_cand)
                if row is not None:
                    rows.append(row)
    else:
        for kana_cand in kana_all:
            row = make_kana_only(kana_cand)
            if row is not None:
                rows.append(row)

    # task-265：字体库整句 single 候选（原文字体库 + 备选替换字体库；同一字体假名+汉字一起扫）
    if library_singles:
        for cand in library_singles:
            row = make_library_single(cand)
            if row is not None:
                rows.append(row)

    # 同 family 的 single（旧 body 加权 single 与整句库 single）只留分数更高的那条。
    # 2026-12-27 01:24（lead 纠偏）：纯假名 + 配对占位组成了「优先组合」行（combo_score_semantics=kana_only）时，
    # combo 行的假名分应与同池同尺度的 single_unified 分**一致**（取两者较高者）；若同 family single_unified 分更高，
    # 把它的分同步给 combo（否则 combo 用旧 kana 池 66% 的「アンチック 66%」会排在很后面、甚至被截掉——
    # 用户要求纯假名按假名字形同池同尺度识别，アンチック 应 ~82%/84% 而不是 66%）。
    if not has_kanji:
        single_top: dict[str, float] = {}
        for r in rows:
            if r.get("kind") == "single":
                k = str((r.get("single") or {}).get("family_key") or "")
                if k:
                    single_top[k] = max(single_top.get(k, 0.0), float(r.get("score") or 0.0))
        for r in rows:
            if r.get("kind") == "combo" and r.get("combo_score_semantics") == "kana_only":
                k = str((r.get("kana") or {}).get("family_key") or "")
                if k in single_top and single_top[k] > float(r.get("score") or 0.0):
                    new_sc = float(single_top[k])
                    r["score"] = round(new_sc, 4)
                    r["percent"] = _combo_pct(new_sc)
                    if isinstance(r.get("kana"), dict):
                        r["kana"]["score"] = round(new_sc, 4)
                        r["kana"]["percent"] = _combo_pct(new_sc)
                    if r.get("display"):
                        # display 里的百分比同步为新的假名分
                        kana_short = str((r.get("kana") or {}).get("short_name") or "")
                        kanji_short = str((r.get("kanji") or {}).get("short_name") or "")
                        r["display"] = f"{kana_short} {_combo_pct(new_sc)}% {kanji_short}（配对汉字）"
                    r["note"] = (
                        "假名专用 + 配对汉字（原文没有汉字 → 假名分取同池同尺度 single_unified 分；配对汉字字体仅作搭配展示，未评汉字）"
                    )
    # 同 family 的 single（旧 body 加权 single 与整句库 single）只留分数更高的那条
    deduped: list[dict[str, Any]] = []
    single_pos: dict[str, int] = {}
    for row in rows:
        if row.get("kind") == "single":
            key = str(row.get("id") or "")
            if key in single_pos:
                old = deduped[single_pos[key]]
                if float(row.get("score") or 0.0) > float(old.get("score") or 0.0):
                    deduped[single_pos[key]] = row
                continue
            single_pos[key] = len(deduped)
        deduped.append(row)
    rows = deduped

    # 2026-12-27（用户 02:0x）：只有汉字的框（如 0013 第 4 框「何!?」，kana_scored 为空）出现重复候选：
    #   1 カクミン 77%（single） / 2 カクミン 77%（kanji_only） / 3 フォーク 76%（single） / 4 フォーク 76%（kanji_only）…
    # 根因：recommended == "none" 且无假名样本时先按 kanji_all 生成 kanji_only 行；随后字体库整句 single_unified 行（whole 样本=汉字）
    # 对同一 family 用同一汉字样本/同一得分再生成一行 → 同 family、同分、同字体出现两行（只是 kind 不同）。
    # 处理：纯汉字框里同 family 已有 single_unified 行时，丢弃重复的 kanji_only 行（保留 single_unified——它同样只扫了汉字，
    # 且它是统一说明「整句同字体」的那一行）；没有 single_unified 的 family（例如字体库候选外只有 kanji 池的）保留 kanji_only。
    if (not has_kana) and any(r.get("kind") == "single" for r in rows):
        single_families_kanji = {
            str((r.get("single") or {}).get("family_key") or "")
            for r in rows
            if r.get("kind") == "single"
        }
        rows = [
            r for r in rows
            if not (
                r.get("kind") == "kanji_only"
                and str((r.get("kanji") or {}).get("family_key") or "") in single_families_kanji
            )
        ]

    # 2026-12-27 用户纠正后的口径：无汉字（纯假名）时「只以字体的假名部分识别（所有字体同池同尺度）」——
    # 假名专用字体也已进入整句 single_unified 评分。此时同 family 的 kana_only 行（旧三档 kana 池分）与 single_unified 重复，
    # 且旧分通常低于同尺度分、却凭类别顺序排前（如 104 框7：kana_only アンチック 72% 压在 single アンチック 77% 前面）→ 去重保留 single。
    # 2026-12-27 再调（用户 00:50 + lead 01:24 纠偏）：「只要假名的框识别出对应假名字体也应该优先展示组合，除非没有设置汉字字体」
    #   - 有配对的假名专用 family → 上面已生成「假名+配对汉字」优先组合行（kind=combo, combo_score_semantics=kana_only），
    #     它与同 family 的单行（kana_only 旧分 / single_unified 同池同尺度假名分）是同一份假名分的两种展示 → 同 family 只留
    #     一条：有优先组合行就留优先组合（组合行显示「假名+配对汉字」，分数=假名分，照样参与**全局按分数排序**，
    #     不再 tier 硬排）；单个 family 的显示格式变了，**绝不让该假名专用 family 消失**（lead 01:24：アンチック必须仍在）。
    #   - 没有配对的假名专用 family 的 kana_only + 同 family single_unified → 只留 single_unified（同池同尺度分）。
    if not has_kanji and any(r.get("kind") == "single" for r in rows):
        combo_kana_families_q: set[str] = {
            str((r.get("kana") or {}).get("family_key") or "")
            for r in rows
            if r.get("kind") == "combo"
        }
        single_families = {
            str((r.get("single") or {}).get("family_key") or "")
            for r in rows
            if r.get("kind") == "single"
        }
        # 同 family 只留一条展示：有 combo 行 → 留 combo（组合显示，分数=假名分）；否则 kana_only + single_unified → 留 single。
        rows = [
            r for r in rows
            if not (
                r.get("kind") == "kana_only"
                and str((r.get("kana") or {}).get("family_key") or "") in single_families
            )
            and not (
                r.get("kind") == "single"
                and str((r.get("single") or {}).get("family_key") or "") in combo_kana_families_q
            )
        ]

    if recommended == "ambiguous":
        for row in rows:
            # task-279：配对 combo 行本身已有描述性 note（「假名专用 + 配对汉字分别扫…」）；来源不确定提示
            # 追加到 note 里（不覆盖），使前端/调用方仍能看到「不确定」提示。
            base = str(row.get("note") or "")
            hint = "假名来源不确定（假名池与正文字体分差 ≤ 阈值）→ 请人工确认"
            row["note"] = f"{base} · {hint}" if base and hint not in base else (base or hint)

    # task-279：kana_only 行明确标注「是否未配对 / 原文是否有汉字 / 只扫假名（非整句）」
    # 「未配对」= 配对表里**没有**该假名 family，或它指向的配对汉字字体**不在候选池**（缺字体/改名 →
    # 实际配不上，前端应显示「缺少汉字字体」）。配对表里有且汉字字体在池里、只是分数 <60% 的 → 不是未配对。
    for row in rows:
        if row.get("kind") == "kana_only":
            kana_key = str((row.get("kana") or {}).get("family_key") or "")
            if kana_key in pairs and kanji_by_key.get(pairs[kana_key]) is not None:
                unpaired = False
            else:
                unpaired = True
            row["kana_unpaired"] = unpaired
            row["has_kanji"] = bool(has_kanji)
            if has_kanji:
                if row.get("note"):
                    row["note"] = f"{row['note']} · 只扫假名（非整句，未评汉字）"
                elif unpaired:
                    row["note"] = "假名专用（未配对 / 缺汉字字体）→ 只扫假名，跳过汉字部分（非整句，未评汉字）"
                else:
                    row["note"] = "只扫假名（非整句，未评汉字）"
            elif not row.get("note"):
                if kana_key in pairs and unpaired:
                    row["note"] = (
                        "假名专用（配对汉字不在候选池/未评到）→ 只扫假名（原文没有汉字；"
                        "配对汉字未计入本分）"
                    )
                else:
                    row["note"] = "假名专用（原文没有汉字）→ 只扫假名"
            row["scope"] = "kana"
            row["paired"] = False

    # 2026-12-27（用户 00:50，lead 01:24 纠偏）：
    #  排序 = **最终置信度（score / percent）全局降序**；rank = 全榜连续 1、2、3…（不再按类别各自编号出现两个 1）。
    #  同分（score 相等 / 同 percent）时：组合优先于单字体：combo > single > kana_only > kanji_only，再按 id 稳定。
    #  **不再用 tier 把某类硬顶到高分前面**（lead 01:24：80% 组合不能压过 81% リュウミン）。
    #  「优先展示组合」= 假名专用 family 被识别出来 + 设置了配对汉字（且在候选池）→ 为该 family 生成 combo 行
    #  （显示「假名 82% ＋ 配对汉字（配对汉字）」，分数=该假名分，与原 single_unified 同分）；同 family 的
    #  single_unified / kana_only 不再单列同一行重复数据 —— combo 行就是该假名专用 family 的展示，**绝不删除该 family**。
    #  没有配对 / 配对字体不在池 → 还是原来的 single_unified（同池同尺度）或 kana_only（只扫假名）。
    #  有汉字 + 未配对 kana_only 的排序：按分数全局排（lead 01:24：不要 tier 硬排），只保留一个极小的同分 tie-break。
    _ = demote_unpaired_kana_only  # 旧入参保留兼容（2026-12-27 01:24 起排序只按最终置信度，旧的 tier/guard 规则不再参与排序）
    _KIND_TIE_ORDER = {"combo": 0, "single": 1, "kana_only": 2, "kanji_only": 3}

    def display_key(row: dict[str, Any]) -> tuple[float, int, str]:
        # 最终置信度全局降序（score 优先；percent 是同一次 round 的派生值）；同分时 combo 优先，再按 id 稳定。
        return (-float(row.get("score") or 0.0), _KIND_TIE_ORDER.get(str(row.get("kind") or ""), 9), str(row.get("id") or ""))

    # 1) 全局排序（分数降序 → 同分 combo 优先 → id 稳定）
    rows.sort(key=display_key)
    # 2) 全局连续 rank：1, 2, 3, …（与 combos 列表顺序一一对应；相等分数按 kind 优先，名次仍连续不复号）
    for idx, row in enumerate(rows, start=1):
        row["rank"] = idx
    # 3) margin / confidence：margin 仍记录与全榜下一名的分差（供展示/参考）；confidence 按 2026-12-27 15:10 口径：
    #    仅第 1 名看分差（拉不开差距才降为中），后续只看分数（≥0.45 中，否则低）；启发式、不是概率。
    for i, row in enumerate(rows):
        sc = float(row.get("score") or 0.0)
        nxt_sc = float(rows[i + 1].get("score") or 0.0) if i + 1 < len(rows) else None
        row["margin"] = round(max(0.0, sc - nxt_sc), 4) if nxt_sc is not None else round(sc, 4)
        # 2026-12-27 15:10 用户口径：只有第 1 名才看与下一名的分差（拉不开差距→中），后续只看分数（≥0.45 中，否则低）
        row["confidence"] = _confidence(sc, row["margin"], is_first=(i == 0))
    # 4) 截 top_k → 返回（保持全局顺序 / rank 已编好）
    del rows[max(1, int(top_k)) :]
    return rows




def _catalog_info(
    *,
    library_mode: bool,
    cat: Catalog | None,
    candidate_source: str | None = None,
    library_faces: tuple[CatalogFont, ...],
    kanji_pool: tuple[CatalogFont, ...],
    kana_pool: tuple[CatalogFont, ...],
    sfs: tuple[float, ...],
    whole_sfs: tuple[float, ...] | None = None,
    cap: int,
    top_k: int,
    whole_chars: list[str],
    sampling: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """`result["catalog"]`：候选池规模 / 模式。

    - `mode` / `candidate_source`：
      `library` = 字体库驱动（font_identity kind=1/2 + 可定位文件）；
      `system` = 默认系统/用户字体目录回退（library 形态候选，library_kind=0）；
      `directory` = 用户显式设置的原文字体目录回退（library 形态候选，library_kind=0）；
      `gakusan` = 显式 env 的旧 Gakusan 双目录兼容路径。
    """
    sampling_fields = {"sampling": dict(sampling or {"mode": "front"})}
    if library_mode:
        kind_fonts = {"1": 0, "2": 0}
        for face in library_faces:
            key = str(int(getattr(face, "library_kind", 0) or 0))
            kind_fonts[key] = kind_fonts.get(key, 0) + 1
        if candidate_source is None:
            candidate_source = (
                "library"
                if any(int(getattr(face, "library_kind", 0) or 0) in (1, 2) for face in library_faces)
                else "directory"
            )
        mode = (
            candidate_source
            if candidate_source in ("system", "directory")
            else "library"
        )
        return {
            "engine": ENGINE,
            "mode": mode,
            "candidate_source": candidate_source,
            "kanji_dir": "",
            "kana_dir": "",
            "kanji_fonts": len(kanji_pool),
            "kana_fonts": len(kana_pool),
            "kanji_families": len({f.family_key for f in kanji_pool}),
            "kana_families": len({f.family_key for f in kana_pool}),
            "library_fonts": len(library_faces),
            "library_families": len({f.family_key for f in library_faces}),
            "library_kind_fonts": kind_fonts,
            "scale_factors": list(sfs),
            "whole_scale_factors": list(whole_sfs or sfs),
            "max_chars_per_group": cap,
            "candidates_per_group": top_k,
            "whole_chars": "".join(whole_chars),
            "sampling": sampling_fields["sampling"],
        }
    if cat is None:
        raise RecognitionError("FONT_RECOGNITION_FONTS_MISSING", "候选字体目录为空。", 503)
    source = candidate_source or "gakusan"
    return {
        "engine": ENGINE,
        "mode": source,
        "candidate_source": source,
        "kanji_dir": cat.kanji_dir,
        "kana_dir": cat.kana_dir,
        "kanji_fonts": len(kanji_pool),
        "kana_fonts": len(kana_pool),
        "kanji_families": cat.family_count("kanji"),
        "kana_families": cat.family_count("kana"),
        "scale_factors": list(sfs),
        "max_chars_per_group": cap,
        "candidates_per_group": top_k,
        "sampling": sampling_fields["sampling"],
    }


def recognize_text(
    text: str,
    image: Image.Image,
    *,
    orientation: str | None = None,
    top_k: int | None = None,
    max_chars: int | None = None,
    catalog: Catalog | None = None,
    scale_factors: tuple[float, ...] | None = None,
    kana_pairs: dict[str, str] | None = None,
    library_fonts: tuple[CatalogFont, ...] | list[CatalogFont] | None = None,
    candidate_source: str | None = None,
    score_workers: int | None = None,
    n_kana: int | None = None,
    n_kanji: int | None = None,
) -> dict[str, Any]:
    """原文 + 裁剪图 → 候选字体（按假名 / 汉字分流）。

    `image` 是**框选区域的裁剪图**（不是整页）。`orientation` 仅影响回显（可传 None 自动：
    高 ≥ 宽 → vertical，与前端横竖排标签同口径）。不修改任何数据。

    `candidate_source`：仅用于结果里 `catalog.mode` / `catalog.candidate_source` 的回显
    （`library` / `system` / `directory` / `gakusan`）；不传时按候选 face 推断。
    `library_fonts` 为空时仍走旧 Gakusan 兼容目录（仅显式 env）。

    task-279 取样：`n_kana`（默认 `FRONT_KANA_CHARS`=4）个**前 N 个不同假名** + `n_kanji`（默认 4）个
    **前 M 个不同汉字**（原文顺序、去重；标点/符号不算；字母数字单独兜底）。`max_chars` 为旧参数：
    显式传入时视为每类位数上限（并限制前 N / 前 M，兼容旧 API）。
    """
    t0 = time.perf_counter()
    library_faces = tuple(library_fonts or ())
    library_mode = bool(library_faces)
    # task-265/268 校准：
    # - 假名 / 汉字 / kana_in_body 分组打分沿用 Gakusan 校准的 3 档 scale（多字时，wide 会让新丸ゴ盖过新ゴ）；
    # - 整句 single（设计字体）用更宽的 6 档（小字 / 带标点 / 带 ruby 时 em 偏差大）；
    # - 纯汉字（无假名/字母）整句 == 汉字 → 该组也用 6 档（1 个汉字也能被放大到正确尺寸）。
    explicit_scales = tuple(scale_factors) if scale_factors is not None else None
    sfs: tuple[float, ...] = explicit_scales if explicit_scales is not None else SCALE_FACTORS
    whole_sfs: tuple[float, ...] = (
        explicit_scales
        if explicit_scales is not None
        else (LIBRARY_SCALE_FACTORS if library_mode else SCALE_FACTORS)
    )
    kanji_sfs: tuple[float, ...] = sfs
    text = "" if text is None else str(text)
    if not text.strip():
        raise RecognitionError(
            "FONT_RECOGNITION_NO_TEXT",
            "原文文本为空：请先填写 / OCR 出原文，再识别字体。",
            422,
        )
    if image is None or image.width < 8 or image.height < 8:
        raise RecognitionError(
            "FONT_RECOGNITION_CROP_TOO_SMALL",
            "框选画面太小（宽/高 < 8px），无法识别字体。",
            422,
        )
    if top_k is None:
        top_k = DEFAULT_TOP_K
    top_k = max(1, min(MAX_TOP_K, int(top_k)))
    legacy_cap = None if max_chars is None else max(1, min(20, int(max_chars)))
    f_n = FRONT_KANA_CHARS if n_kana is None else max(1, min(20, int(n_kana)))
    f_m = FRONT_KANJI_CHARS if n_kanji is None else max(1, min(20, int(n_kanji)))
    if legacy_cap is not None:
        f_n = min(f_n, legacy_cap)
        f_m = min(f_m, legacy_cap)
    cap = max(f_n, f_m)

    groups = split_text_chars(text)
    kana_chars_all = list(groups.get("kana") or [])
    kanji_chars_all = list(groups.get("kanji") or [])
    alnum_chars_all = list(groups.get("alnum") or [])
    ignored_chars = int(groups.get("ignored") or 0)
    if not (kana_chars_all or kanji_chars_all or alnum_chars_all):
        raise RecognitionError(
            "FONT_RECOGNITION_NO_TEXT_CHARS",
            "原文里没有可识别的假名 / 汉字 / 字母数字（只有标点或符号）→ 无法打分。",
            422,
        )

    ink, diag = crop_to_ink(image)
    ink_sum = float(ink.sum())
    if ink_sum < 12:
        raise RecognitionError(
            "FONT_RECOGNITION_EMPTY_CROP",
            "框选画面里几乎没有墨迹（框可能选空了 / 选到空白处）→ 无法识别字体。",
            422,
            crop={"width": int(image.width), "height": int(image.height)},
        )
    em = estimate_em(ink)
    auto_orientation = "vertical" if image.height >= image.width else "horizontal"
    final_orientation = orientation if orientation in ("vertical", "horizontal") else auto_orientation

    if library_mode:
        # task-265：候选池 = 本地字体库（原文字体库 kind=1 + 备选替换字体库 kind=2）。
        # round-32：系统/用户字体目录回退也以 library 形态 face 传入；旧 Gakusan 双目录只在
        # 显式 env 兼容路径（library_mode=False 且候选来自 load_catalog）下使用。
        cat = None
        kanji_pool = tuple(f for f in library_faces if f.group == "library")
        kana_pool = tuple(f for f in library_faces if f.group == "library_kana")
    else:
        cat = catalog if catalog is not None else load_catalog()
        kanji_pool = cat.fonts_for("kanji")
        kana_pool = cat.fonts_for("kana")

    # ---- task-279 / 279b：「前几个字」取样 vs 长文本均匀取样 ----
    # 短文本（去重后可打分字符 ≤ LIBRARY_KANA_ONLY_DEMOTE_MAX_CHARS=16，典型漫画对白框）：
    #   前 N 个不同假名 + 前 M 个不同汉字（原文顺序、去重，默认 N=M=4）。
    # 长文本（> 16 个可打分字符：eval 长句 / 说明文）：回退旧的「均匀摊到全句」（pick_chars，cap = max(N,M) 或 max_chars）
    #   —— 前 4 字对长文本代表性不足（task-279 回归：embed kanji 6/6→3/6、synth 14/14→13/14），
    #   按 lead 拍板保留旧行为；`sampling.mode = "uniform"` 可见。
    # 注：阈值 16 与 task-265 的 LIBRARY_KANA_ONLY_DEMOTE_MAX_CHARS 同值同义（短文本分界）→ 直接复用该常量（不再新增重复常量）。
    scored_total = len(kana_chars_all) + len(kanji_chars_all) + len(alnum_chars_all)
    uniform_mode = scored_total > LIBRARY_KANA_ONLY_DEMOTE_MAX_CHARS
    fronts = front_chars(text, f_n, f_m)
    front_kana = list(fronts["kana"])
    front_kanji = list(fronts["kanji"])
    pure_alnum = bool(alnum_chars_all) and not kana_chars_all and not kanji_chars_all
    if uniform_mode:
        # 长文本：旧的均匀取样（保留全句代表性；与 task-265 行为一致：每类最多 MAX_CHARS_PER_GROUP=8 个，
        # 除非调用方显式传了 max_chars）。注意不能复用 cap=max(f_n,f_m)=4 —— 那是「前 N/M 字」的每类上限。
        uniform_cap = legacy_cap if legacy_cap is not None else MAX_CHARS_PER_GROUP
        kana_chars = pick_chars(kana_chars_all + alnum_chars_all, uniform_cap)
        kanji_chars = pick_chars(kanji_chars_all + alnum_chars_all, uniform_cap)
        whole_chars = (
            pick_chars(list(dict.fromkeys(kana_chars_all + kanji_chars_all + alnum_chars_all)), uniform_cap)
            if (library_mode and (kana_chars_all or alnum_chars_all))
            else []
        )
    else:
        if pure_alnum:
            # 纯字母数字框（如「Nooooo」）：没有假名/汉字 → 两队都用字母数字前 f_n 个
            alnum_sample = fronts["alnum"][:f_n]
            kana_chars = list(alnum_sample)
            kanji_chars = list(alnum_sample)
        else:
            # 字母数字：只在对应类为空时兜底（旧行为：假名/汉字组会带上字母数字；有假名/汉字时不再混入）
            kana_chars = list(front_kana) if front_kana else list(fronts["alnum"][:f_n])
            kanji_chars = list(front_kanji) if front_kanji else list(fronts["alnum"][:f_m])
        # 整句 single（同一字体假名+汉字一起扫）的样本 = 前 N 假名 + 前 M 汉字；纯假名/纯汉字框 = 前 N / 前 M
        whole_chars = (kana_chars + kanji_chars) if (front_kana or front_kanji) else []
    kana_pairs = canonicalize_kana_pairs(kana_pairs, kana_pool, kanji_pool)

    warnings: list[str] = []
    notes: list[str] = []

    if library_mode:
        # 设计字体可能只覆盖部分字符：先按覆盖率过滤，避免「只命中 1 个字」的字体以少胜多。
        kana_scoring_pool = cover_fonts(kana_pool, kana_chars) if kana_chars else []
        kanji_scoring_pool = cover_fonts(kanji_pool, kanji_chars) if kanji_chars else []
        # 2026-12-26 用户纠正：「没有汉字 = 只以字体的假名部分识别（每个候选字体都看它的假名字形），不是只用假名字体」
        # → 无汉字（纯假名）时，假名专用字体（kana_pool）也进入「整句库」评分池，与其它字体用同一套 kana 样本/尺度比较。
        whole_pool_base = (
            tuple(kanji_pool) + tuple(f for f in kana_pool if f not in kanji_pool)
            if (whole_chars and not kanji_chars_all)
            else kanji_pool
        )
        whole_pool = cover_fonts(whole_pool_base, whole_chars) if whole_chars else []
        # task-279：只有 true_body 池（group=library，非假名专用）评分；假名专用池（library_kana）按配对表
        # 查到的配对汉字字体不一定在 top 里也要能评到 → 对其配对 family 的 face 补进 whole_pool。
        if whole_pool:
            paired_kanji_keys = {
                kp for kk, kp in kana_pairs.items() if kk in {f.family_key for f in kana_pool}
            }
            extra_whole = [
                f for f in kanji_pool if f.family_key in paired_kanji_keys and f not in whole_pool
            ]
            if extra_whole:
                extra_covered = cover_fonts(extra_whole, whole_chars)
                whole_pool = list(whole_pool) + [f for f in extra_covered if f not in whole_pool]
        kana_scores = (
            score_group_fast(
                ink, em, kana_chars, kana_scoring_pool, scale_factors=sfs, workers=score_workers
            )
            if kana_chars and kana_scoring_pool
            else []
        )
        if not (kana_chars_all or alnum_chars_all):
            kanji_sfs = whole_sfs if len(kanji_chars) <= 2 else sfs
        kanji_scores = (
            score_group_fast(
                ink, em, kanji_chars, kanji_scoring_pool, scale_factors=kanji_sfs, workers=score_workers
            )
            if kanji_chars and kanji_scoring_pool
            else []
        )
        whole_scores = (
            score_group_fast(
                ink, em, whole_chars, whole_pool, scale_factors=whole_sfs, workers=score_workers
            )
            if whole_chars and whole_pool
            else []
        )
    else:
        kana_scores = (
            score_group_fast(ink, em, kana_chars, kana_pool, scale_factors=sfs, workers=score_workers)
            if kana_chars
            else []
        )
        if not (kana_chars_all or alnum_chars_all):
            kanji_sfs = whole_sfs if len(kanji_chars) <= 2 else sfs
        kanji_scores = (
            score_group_fast(ink, em, kanji_chars, kanji_pool, scale_factors=kanji_sfs, workers=score_workers)
            if kanji_chars
            else []
        )
        whole_scores = []
    # task-259：组合结果需要「配对汉字 family」的分数（可能不在 top_k 内）→ 先聚合全量，再截 top_k。
    kana_all = _aggregate_group("kana", kana_scores, kana_chars, 1000) if kana_scores else []
    kanji_all = _aggregate_group("kanji", kanji_scores, kanji_chars, 1000) if kanji_scores else []
    # 2026-12-27：纯假名框（原文没有汉字）→ 汉字候选为空、kanji_by_key 为空 → 无法判断「配对汉字字体在不在候选池」。
    # 用候选池（library_faces / Gakusan catalog）给配对表里设置的配对面建一个**无分数占位**（`_pair_placeholder=True`），
    # 让 `_pair_state` 能判 paired（在池）或 missing（不在池）。只对「假名池里有该 kana family」的配对建占位；
    # 不影响 kanji 打分候选/排序（不进入 kanji_cands；build_combos 里只被 used 为「配对字体存在」的判定）。
    pair_placeholders: list[dict[str, Any]] = []
    if not kanji_chars_all and kana_all and kana_pairs:
        kana_keys_in_pool = {f.family_key for f in kana_pool}
        existing_kanji_keys = {str(c.get("family_key") or "") for c in kanji_all}
        placed: set[str] = set()
        for kk, kv in kana_pairs.items():
            if kk not in kana_keys_in_pool or not kv or kv in existing_kanji_keys or kv in placed:
                continue
            fam_faces = [f for f in kanji_pool if f.family_key == kv]
            if not fam_faces:
                continue  # 配对字体不在池 → 不建占位 → _pair_state 判 missing_kanji_font
            # 展示用字重：常规档 R/M/L 优先（配对汉字是「搭配展示」，不选最粗的）；都没有就取池里第一个
            face = next((f for f in fam_faces if str(getattr(f, "weight", "") or "") in ("R", "M", "L")), fam_faces[0])
            placed.add(kv)
            pair_placeholders.append({
                "group": "kanji", "family_key": kv, "family": face.family or kv, "family_en": getattr(face, "family_en", "") or face.family or kv,
                "short_name": short_font_name(getattr(face, "family_zh", "") or getattr(face, "family_ja", ""), "", face.family or kv),
                "weight": face.weight, "weight_raw": face.weight_raw,
                "weight_list": [str(getattr(f, "weight", "") or "") for f in fam_faces],
                "score": 0.0, "used_chars": 0, "used_text": "", "weights": [], "variants": [],
                "library_kind": int(getattr(face, "library_kind", 0) or 0),
                "original_family_key": f"1|{kv}|n", "_pair_placeholder": True,
            })
        kanji_all = kanji_all + pair_placeholders
    whole_all = (
        _aggregate_group("library", whole_scores, whole_chars, 1000) if whole_scores else []
    )
    if whole_all and library_mode:
        # 备选替换库与原文库近似（分差 ≤ 0.03）→ 原文字体优先，不再重复占一条备选 single。
        whole_all = filter_library_singles(whole_all)
    kana_cands = kana_all[:top_k]
    # 占位（_pair_placeholder）只给 build_combos 判「配对字体在池」，不进入 kanji_cands / 任何展示/统计/合并。
    kanji_cands = [c for c in kanji_all[:top_k] if not c.get("_pair_placeholder")]

    # ---- task-279b（lead 拍板 a）：kana_source（假名到底来自假名专用字体还是正文字体）的判定
    # 单独用**旧的均匀取样**的假名（pick_chars(kana_all+alnum, MAX_CHARS_PER_GROUP=8)）再算一次，
    # 这样短文本改成「前 N 假名 + 前 M 汉字」后 kana_source 的推荐结果仍与 task-265 基线一致
    # （embed0010 a4：front 取样 0.6916 vs 0.6973 差 0.0057 → ambiguous；均匀取样 0.7434 vs 0.7883 差 0.0449 → body）。
    # 只在「有汉字 + 有假名 + 有 kana 候选 + 短文本 front 取样」时才需要另算（长文本 uniform 时已是同一组样本）。
    kana_source_chars = kana_chars
    if not uniform_mode and kanji_chars and kana_chars:
        kana_source_chars = pick_chars(kana_chars_all + alnum_chars_all, legacy_cap if legacy_cap is not None else MAX_CHARS_PER_GROUP)
        if library_mode:
            kana_source_pool = cover_fonts(kana_pool, kana_source_chars)
        else:
            kana_source_pool = kana_pool
        kana_source_scores = (
            score_group_fast(ink, em, kana_source_chars, kana_source_pool, scale_factors=sfs, workers=score_workers)
            if kana_source_pool
            else []
        )
        kana_source_all = (
            _aggregate_group("kana", kana_source_scores, kana_source_chars, 1000) if kana_source_scores else []
        )
        kana_source_cands = kana_source_all[:top_k]
        kana_source_in_body: list[dict[str, Any]] = []
    else:
        kana_source_all = kana_all
        kana_source_cands = kana_cands
        kana_source_in_body = []
    if not kana_source_cands and kana_cands:
        kana_source_all, kana_source_cands = kana_all, kana_cands
    kana_source_sampling = (
        {
            "mode": "uniform",
            "kana_samples": "".join(kana_source_chars),
            "n": len(kana_source_chars),
            "note": "kana_source 推荐判定按旧的均匀取样（与 task-265 基线一致）；打分仍用前 N 假名",
        }
        if kana_source_chars != kana_chars
        else None
    )

    # ---- kana_in_body：假名对「汉字 top-2 正文字体家族」的分数（判是否整句同一字体） ----
    kana_in_body: list[dict[str, Any]] = []
    kana_source: dict[str, Any] = {
        "recommended": "none",
        "kana_pool_best": _short_candidate(kana_source_cands[0] if kana_source_cands else None),
        "body_pool_best": None,
        "margin": None,
        "threshold": KANA_SOURCE_THRESHOLD,
        "note": "",
    }
    if kana_source_sampling is not None:
        kana_source["sampling"] = kana_source_sampling
    kana_pool_label = "字体库假名专用字体" if library_mode else "Gakusan Kana"
    if kana_chars and not kanji_chars:
        kana_source["recommended"] = "kana"
        kana_source["note"] = (
            "原文没有汉字 → 只以各字体的假名部分识别：假名专用字体与正文字体同池、同尺度按假名字形比较（single_unified）。"
        )
    elif kana_chars and kanji_chars and kana_source_cands:
        top_families: list[str] = []
        for cand in kanji_cands:
            if cand["family_key"] not in top_families:
                top_families.append(cand["family_key"])
            if len(top_families) >= KANA_BODY_TOP_FAMILIES:
                break
        if library_mode:
            body_fonts = [
                f for fk in top_families for f in kanji_pool if f.family_key == fk
            ]
            body_fonts = cover_fonts(body_fonts, kana_source_chars) if body_fonts else []
        else:
            body_fonts = [
                f for fk in top_families for f in cat.family_fonts(fk, include_jo=False)
            ]
        body_scores = (
            score_group_fast(
                ink, em, kana_source_chars, body_fonts, scale_factors=sfs, workers=score_workers
            )
            if body_fonts
            else []
        )
        kana_source_in_body = _aggregate_group("kana", body_scores, kana_source_chars, min(top_k, 3))
        if kana_source_chars == kana_chars:
            kana_in_body = kana_source_in_body
        else:
            kana_in_body = kana_source_in_body
        kana_best = float(kana_source_cands[0]["score"]) if kana_source_cands else 0.0
        body_best_item = kana_source_in_body[0] if kana_source_in_body else None
        body_best = float(body_best_item["score"]) if body_best_item else 0.0
        margin = abs(kana_best - body_best)
        kana_source["body_pool_best"] = _short_candidate(body_best_item)
        kana_source["margin"] = round(margin, 4)
        if kana_best - body_best > KANA_SOURCE_THRESHOLD:
            kana_source["recommended"] = "kana"
            kana_source["note"] = (
                f"假名更像{kana_pool_label}「{kana_source_cands[0]['family']}」({kana_best:.3f})，"
                f"高于正文字体候选「{body_best_item['family']}」({body_best:.3f}) → "
                "典型的 アンチック/黑体 组合：假名用假名字体，汉字用正文字体。"
            )
        elif body_best - kana_best > KANA_SOURCE_THRESHOLD:
            kana_source["recommended"] = "body"
            kana_source["note"] = (
                f"假名更像正文字体「{body_best_item['family']}」({body_best:.3f})，"
                f"高于假名字体候选「{kana_source_cands[0]['family']}」({kana_best:.3f}) → "
                "整句可能同一字体（如リュウミン明朝），无需另选假名字体。"
            )
        else:
            kana_source["recommended"] = "ambiguous"
            kana_source["note"] = (
                f"假名来自假名字体（{kana_best:.3f}）与正文字体（{body_best:.3f}）的分数接近"
                "（差距 ≤ 阈值）→ 需人工确认。"
            )
    elif library_mode and kana_chars and kanji_chars and not kana_source_cands:
        kana_source["recommended"] = "body"
        kana_source["note"] = (
            "候选池里没有可用的假名专用字体候选（未录入 / 未找到字体文件 / 未覆盖假名字符）→ "
            "假名也按正文字体处理；整句候选见 combos（假名+汉字统一打分）。"
        )
    elif kanji_chars and not kana_chars:
        kana_source["note"] = "原文没有假名 → 没有假名候选。"

    # round-32：系统/字体目录回退没有 Gakusan 那种独立假名池，正文（body）字体同时负责假名。
    # 纯假名框：若同池整句评分里正文 family 最高（且高于假名专用池候选），kana_source 应判 body，
    # 否则会被误标成「假名候选来自假名字体」。只影响 system/directory 回退，库驱动/Gakusan 兼容路径不变。
    if (
        not kanji_chars_all
        and kana_chars
        and library_mode
        and (
            candidate_source in ("system", "directory")
            or (
                candidate_source is None
                and all(int(getattr(face, "library_kind", 0) or 0) == 0 for face in library_faces)
            )
        )
        and whole_all
    ):
        whole_best = whole_all[0]
        kana_best = kana_all[0] if kana_all else None
        kana_only_keys = {face.family_key for face in kana_pool}
        kana_best_score = float(kana_best["score"]) if kana_best else 0.0
        if whole_best["family_key"] not in kana_only_keys and (
            kana_best is None
            or float(whole_best["score"]) - kana_best_score > KANA_SOURCE_THRESHOLD
        ):
            kana_source["recommended"] = "body"
            kana_source["body_pool_best"] = _short_candidate(whole_best)
            kana_source["margin"] = round(
                abs(float(whole_best["score"]) - kana_best_score), 4
            )
            kana_source["note"] = (
                f"原文没有汉字：正文字体「{whole_best['family']}」在假名上得分最高 "
                f"({float(whole_best['score']):.3f}) → 整句按该字体识别（同池同尺度）。"
            )

    # ---- 汇总 / 提示 ----
    script = {
        "kana": "".join(kana_chars_all),
        "kanji": "".join(kanji_chars_all),
        "alnum": "".join(alnum_chars_all),
        "kana_count": len(kana_chars_all),
        "kanji_count": len(kanji_chars_all),
        "alnum_count": len(alnum_chars_all),
        "ignored_punctuation_count": ignored_chars,
        "kana_scored": "".join(kana_chars),
        "kanji_scored": "".join(kanji_chars),
        "whole_scored": "".join(whole_chars),
        # task-279：「前几个字」取样的规则与结果（原文顺序去重前 N 个假名 + 前 M 个汉字）
        "front_kana": "".join(front_kana),
        "front_kanji": "".join(front_kanji),
        "sampling": {
            "mode": "uniform" if uniform_mode else "front",
            "n_kana": f_n,
            "n_kanji": f_m,
            "kana": "".join(front_kana),
            "kanji": "".join(front_kanji),
            "whole_used": "".join(whole_chars),
            "kana_total_distinct": len(kana_chars_all),
            "kanji_total_distinct": len(kanji_chars_all),
            "scored_total_distinct": scored_total,
            "uniform_threshold": LIBRARY_KANA_ONLY_DEMOTE_MAX_CHARS,
            "legacy_max_chars": legacy_cap,
        },
    }

    if not kana_chars_all and not kanji_chars_all:
        notes.append("原文只有字母数字（没有假名/汉字），两个字体池都按字母数字打分，仅作参考。")
    else:
        if not kana_chars_all:
            notes.append("原文没有假名 → 不做假名字体候选（kana=[]）。")
        if not kanji_chars_all:
            notes.append("原文没有汉字 → 不做正文字体候选（kanji=[]）。")
    # task-279/279b：取样说明（短文本=前 N 假名 + 前 M 汉字；长文本=均匀摊到全句）
    if uniform_mode:
        notes.append(
            f"取样规则（task-279b 长文本）：原文可打分字符 {scored_total} > {LIBRARY_KANA_ONLY_DEMOTE_MAX_CHARS} → "
            f"回退为均匀摊到全句取样（每类最多 {cap} 个；全句假名 {len(kana_chars_all)} / 汉字 {len(kanji_chars_all)} 个）→ "
            f"假名样本「{''.join(kana_chars)}」、汉字样本「{''.join(kanji_chars)}」"
            + (f"、整句样本「{''.join(whole_chars)}」" if whole_chars else "")
            + "。"
        )
    else:
        notes.append(
            f"取样规则（task-279）：取原文前 {f_n} 个不同假名 + 前 {f_m} 个不同汉字分别扫描"
            f"（原文顺序去重；标点不算；全句假名 {len(kana_chars_all)} / 汉字 {len(kanji_chars_all)} 个）→ "
            f"假名样本「{''.join(kana_chars)}」、汉字样本「{''.join(kanji_chars)}」"
            + (f"、整句样本「{''.join(whole_chars)}」" if whole_chars else "")
            + "。"
        )
        if front_kana and len(kana_chars_all) > len(front_kana):
            notes.append(
                f"假名共 {len(kana_chars_all)} 个不同字符，只取前 {len(front_kana)} 个参与打分（不再均匀摊到全句）。"
            )
        if front_kanji and len(kanji_chars_all) > len(front_kanji):
            notes.append(
                f"汉字共 {len(kanji_chars_all)} 个不同字符，只取前 {len(front_kanji)} 个参与打分（不再均匀摊到全句）。"
            )
    if any(c["variants"] for c in kanji_cands):
        notes.append(
            "常改 ProN（JIS2004 更新版）与通常版字形一致时合并为同一 family 计分；"
            "`variants` 列出被合并的常改 family，`variant_family` 标出本次最高分 face 来自哪一版。"
        )
    notes.append(
        "得分为逐字最佳 NCC（TM_CCOEFF_NORMED）的均值（0..1）；置信度是启发式、不是概率：第 1 名按分数判（≥0.60 为高；只有与次名分差 <0.05 才降为中）；其余名次只看分数：≥0.70 为中，<0.70 一律为低（70 以下显示为低）。"
    )
    if em < SMALL_EM:
        warnings.append(f"估算字号偏小（约 {em:.0f}px，< {SMALL_EM:.0f}px）→ 识别结果可能不稳定，建议人工确认。")
    top_scores = [c["score"] for c in kana_cands[:1]] + [c["score"] for c in kanji_cands[:1]]
    if library_mode:
        top_scores += [c["score"] for c in whole_all[:1]]
    top_any = max(top_scores or [0.0])
    if top_any < MEDIUM_SCORE:
        warnings.append(
            f"整体匹配分偏低（最高 {top_any:.3f} < {MEDIUM_SCORE}）：画面可能是旋转/描边/特效字、"
            "或原文与画面不一致；候选仅供参考。"
        )
    for label, cands in (("假名", kana_cands), ("汉字", kanji_cands)):
        if cands and cands[0]["confidence"] == "low":
            warnings.append(
                f"{label}候选置信度低（{cands[0]['family']} {cands[0]['score']:.3f}，"
                f"与次名分差 {cands[0]['margin']:.3f}）→ 建议人工确认。"
            )

    # 合并候选：两类按分数降序（便于总览；UI 通常按 kana / kanji 分区展示）
    merged = sorted(kana_cands + kanji_cands, key=lambda c: (-c["score"], c["group"], c["family_key"]))
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)

    # task-259/279：组合结果（唯一主展示）：
    #   - 整句同字体 single：非假名专用字体（正文字体/设计字体）假名+汉字一起扫 → 整句一个分
    #   - combo：假名专用 + 配对汉字分别扫（两半各自 ≥60% 才出）
    #   - kana_only：假名专用未配对 → 只扫假名、跳过汉字（不再被整句 single 压掉/隐藏）
    # 库模式整句 single 用「假名+汉字统一打分」的 whole_all；没有整句候选（库内无 body face / 旧 Gakusan）
    # 时用 kana_in_body（推荐 body 的 top 家族）+ 其余正文字体做「假名+汉字一起扫」的整句分；
    # 旧的「两半加权 single」仅在连这个也没有时兜底。
    _ = LIBRARY_KANA_ONLY_DEMOTE_MAX_CHARS  # task-265 的「未配对 kana_only 降级隐藏」阈值（task-279 起不再生效）
    kana_in_body_arg = kana_in_body if (kana_source.get("recommended") == "body" and not whole_all) else []
    combos = build_combos(
        kana_all=kana_all,
        kanji_all=kanji_all,
        kana_in_body=kana_in_body_arg,
        kana_source=kana_source,
        kana_pairs=kana_pairs or {},
        top_k=top_k,
        has_kana=bool(kana_chars_all),
        has_kanji=bool(kanji_chars_all),
        library_singles=(whole_all or None),
        demote_unpaired_kana_only=False,
        kana_samples=kana_chars,
        kanji_samples=kanji_chars,
        whole_samples=whole_chars,
    )
    if combos:
        notes.append(
            "combos = 识别候选（2026-12-27 起）：**按最终置信度（score/percent）全局降序 + rank 连续 1、2、3…**"
            "（同分时 combo > single > kana_only > kanji_only）；前端直接按 combos 顺序渲染。"
            "三类：single=同一字体假名+汉字一起扫（整句一个分）；combo=假名专用+配对汉字分别扫（两半各自 ≥60%，"
            "综合按 used_chars 加权；原文没有汉字时 combo 只在有配对汉字字体时展示，score=假名分、"
            "combo_score_semantics=kana_only、配对汉字仅作搭配展示未评汉字）；kana_only=假名专用未配对"
            "（只扫假名、跳过汉字，非整句）。"
        )
    elif kana_all or kanji_all:
        notes.append(
            f"所有候选的匹配度都低于 {_combo_pct(COMBO_MIN_SCORE)}%（已过滤）→ 未给出组合结果；"
            "原始分数见 kana / kanji。"
        )
    if library_mode:
        notes.append(
            "task-265/279：候选池来自本地字体库（原文字体库 kind=1 + 备选替换字体库 kind=2，"
            "只取能按字体目录设置定位到字体文件的 family/字重）；非假名专用字体（正文字体/设计字体）"
            "假名+汉字一起扫（整句 single，样本=前 N 假名 + 前 M 汉字）；假名专用字体（script_scope=1 / taxonomy=5）"
            "有配对汉字 → 分别扫（combo），没配对 → 只扫假名跳过汉字（kana_only，照常展示）；"
            "原文库与备选库近似（分差 ≤ 0.03）时原文字体优先。"
        )

    # task-259：短名派生（从字体名删前后缀）也挂到旧候选项 / kana_source 上（识别候选行与来源提示复用）
    for cand in [*kana_cands, *kanji_cands, *kana_in_body, *whole_all, *merged]:
        if isinstance(cand, dict) and not cand.get("short_name"):
            cand["short_name"] = short_name_for(
                str(cand.get("family_key") or ""),
                str(cand.get("family") or ""),
                str(cand.get("family_en") or ""),
            )
    if isinstance(kana_source, dict):
        for best_key in ("kana_pool_best", "body_pool_best"):
            best = kana_source.get(best_key)
            if isinstance(best, dict) and not best.get("short_name"):
                best["short_name"] = short_name_for(
                    str(best.get("family_key") or ""),
                    str(best.get("family") or ""),
                    str(best.get("family_en") or ""),
                )

    return {
        "ok": True,
        "engine": ENGINE,
        "text": text,
        "orientation": final_orientation,
        "orientation_source": "request" if orientation in ("vertical", "horizontal") else "bbox",
        "crop": {"width": int(image.width), "height": int(image.height), **diag, "em": round(em, 1)},
        "script": script,
        "candidates": merged,
        "single_candidates": whole_all,
        "kana": kana_cands,
        "kanji": kanji_cands,
        "kana_in_body": kana_in_body,
        "kana_source": kana_source,
        "combos": combos,
        "combo_count": len(combos),
        "combos_meta": {
            "min_score": COMBO_MIN_SCORE,
            "min_percent": COMBO_MIN_PERCENT,
            "shown": len(combos),
            "recommended": kana_source.get("recommended"),
        },
        # task-279：三类候选的分组说明（前端可用它渲染类别标签/说明；combos 顺序=全榜顺序）
        "combo_groups": _combo_groups_summary(combos),
        "kana_pairs": {str(k): str(v) for k, v in (kana_pairs or {}).items()},
        "sampling": {
            "mode": "uniform" if uniform_mode else "front",
            "n_kana": f_n,
            "n_kanji": f_m,
            "kana_samples": "".join(kana_chars),
            "kanji_samples": "".join(kanji_chars),
            "whole_samples": "".join(whole_chars),
        },
        "warnings": warnings,
        "notes": notes,
        "elapsed_ms": elapsed_ms,
        "catalog": _catalog_info(
            library_mode=library_mode,
            cat=cat,
            candidate_source=candidate_source,
            library_faces=library_faces,
            kanji_pool=kanji_pool,
            kana_pool=kana_pool,
            sfs=sfs,
            whole_sfs=whole_sfs,
            cap=cap,
            top_k=top_k,
            whole_chars=whole_chars,
            sampling={
                "mode": "uniform" if uniform_mode else "front",
                "n_kana": f_n,
                "n_kanji": f_m,
                "uniform_threshold": LIBRARY_KANA_ONLY_DEMOTE_MAX_CHARS,
            },
        ),
    }


def recognize_crop(
    crop: Image.Image,
    text: str,
    **kwargs: Any,
) -> dict[str, Any]:
    """`recognize_text` 的别名（语义：输入是**裁剪图**）。"""
    return recognize_text(text, crop, **kwargs)


# ---------------------------------------------------------------------------
# 原文字体库（font_identity kind=1）导入项：task-258
# ---------------------------------------------------------------------------
#: 字体分类（与 web `TAXONOMY_*` 一致）：0 未知 / 1 黑体 / 2 宋体 / 3 圆体 /
#: 4 设计字体 / 5 假名专用 / 6 符号 / 7 手写。按 canonical family_key 给 Gakusan 系字体分类。
TAXONOMY_BY_FAMILY: dict[str, int] = {
    # Gakusan 正文（汉字 / 圆黑宋）
    "g-otfshingopro": 1,
    "g-otfjoshingopron": 1,
    "g-otfshinmarugopro": 3,
    "g-otfjoshinmarugopron": 3,
    "g-otfryuminpro": 2,
    "g-otfjoryuminpron": 2,
    "g-otfkyoukashoicapro": 4,  # 教科書体（无独立分类；归设计字体）
    "g-otfjokyoukashoicapron": 4,
    "g-otfjunpro": 3,  # じゅん = 圆体（旧调研：按别名纠正为 round）
    "g-otfjojunpron": 3,
    "g-otfgothicbbbpro": 1,
    "g-otfjogothicbbbpron": 1,
    "g-otffutogob101pro": 1,
    "g-otfjofutogob101pron": 1,
    # Gakusan Kana 假名字体（antique + 黑体组合）
    "g-otfantiquestd": 5,
    "g-otfkshingostd": 5,
    "g-otfkshinmarugostd": 5,
    "g-otfkkyoukashoicastd": 5,
    "g-otfneotodaystd": 5,
}


def _library_family_key(font: CatalogFont) -> str:
    """原文字体库里的 family_key：通常版 = canonical key；常改 ProN = 自己独立的 family。"""
    if font.is_jo:
        return _family_key_from_en(font.variant_family_en)
    return font.family_key


def library_items_from_catalog(catalog: Catalog | None = None) -> list[dict[str, Any]]:
    """把 Gakusan / Gakusan Kana 全部 face → `POST /local/v1/teams/local-team/fonts` 的 `fonts[]` 项。

    **task-258**：用户明确要求把这两个文件夹加入「原文字体」（`font_identity.kind=1`）。
    走正规数据模型（与 `A-OTF 竹 Std` 同款）：family / family_ja / family_key / ps_names /
    weights / weight_key（后端按 weights 计算）/ taxonomy / script_scope / source / source_note。

    - Gakusan 42 faces → 7 个通常版 family（新ゴ/新丸ゴ/リュウミン/教科書ICA/じゅん/中ゴシックBBB/太ゴB101）
      + 7 个常改 ProN family（`G-OTF 常改… ProN`，字重与通常版重合，**必须**独立 family_key，
      否则 `UNIQUE(team, kind, family_key, weight_key, italic)` 会撞）；共 14 family / 42 faces。
    - Gakusan Kana 17 faces → 5 个 family（アンチック Std / K新ゴ Std / K新丸ゴ Std /
      K教科書ICA Std / ネオツデイ Std）。
    - 识别候选只用「通常版 canonical family」的 family_key（`g-otfshingopro` … / `g-otfantiquestd` …），
      这些 key 与字体库 family_key 完全一致 → 候选可 `1|<family_key>|n` 直接命中字体库。
    - 字体库额外保留 7 个常改 family 供用户手动选（识别不单独返回它们：字形接近时合并计分，
      `variants` 标出）。
    """
    cat = catalog or load_catalog()
    items: list[dict[str, Any]] = []
    for font in cat.fonts:
        is_kana = font.group == "kana"
        if font.is_jo:
            family_en = font.variant_family_en
            family_ja = font.variant_family
        else:
            family_en = font.family_en
            family_ja = font.family
        family_key = _library_family_key(font)
        taxonomy = TAXONOMY_BY_FAMILY.get(family_key, 5 if is_kana else 0)
        note = (
            "Gakusan Kana 假名字体（antique+黑体组合）"
            if is_kana
            else "Gakusan 正文（汉字/圆黑宋）"
        )
        items.append(
            {
                "kind": 1,
                "family": family_en,
                "family_ja": family_ja,
                "family_key": family_key,  # 仅记录；后端按 family 重新 norm 计算（应一致）
                "aliases": ["Gakusan Kana"] if is_kana else ["Gakusan"],
                "ps_names": [font.ps_name] if font.ps_name else [],
                "weights": [font.weight],
                "taxonomy": taxonomy,
                "kana_class": 0,  # 无公开数值枚举（antique/… 是文档字符串口径）→ 留未分类
                "script_scope": 1 if is_kana else 2,  # 1 kana_only / 2 full_cjk
                "source": 2,  # 2 = 团队登记
                "source_note": f"{note} · task-258 用户提供 Gakusan 字库",
                "license_note": "用户私有森澤正版字体（仅本机使用，不分发）",
                "status": 1,
            }
        )
    items.sort(key=lambda item: (str(item["family_key"]), str(item["weights"][0])))
    return items
