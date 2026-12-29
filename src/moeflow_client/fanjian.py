"""简/繁化（OpenCC 离线中文转换）—— 目标语言方向判定 + 文本转换。

用途（task-254）：
  * 翻译模式 / 校对模式顶栏「简/繁化」：按**当前目标语言**对译文 `content` 与
    校对内容 `proofread_content` 做简→繁 / 繁→简转换（`POST /local/v1/projects/{pid}/fanjian`）；
  * 「新增目标语言」勾选自动繁简化：把已有另一种中文目标语言的译文转换后带入新语言
    （`POST /local/v1/projects/{pid}/targets` 的 `auto_convert`）。

方案：**opencc-python-reimplemented**（纯 Python 版 OpenCC，随包带词典，**完全离线**）。
  * 目标为台湾繁体（zh-TW / zh-Hant / zh-Hant-TW …）→ ``s2twp``
    （Simplified → Traditional, Taiwan standard, with phrases：含台湾用词，如 软件→軟體、鼠标→滑鼠）；
  * 目标为简体（zh-CN / zh-Hans / zh-Hans-CN …）→ ``tw2sp``
    （Traditional (Taiwan) → Simplified, with phrases：如 軟體→软件、滑鼠→鼠标）；
  * 香港繁体（zh-HK / zh-Hant-HK / zh-MO …）→ ``s2hk`` / ``hk2s``（地区用词按香港标准）；
  * 其它可识别的 Hant/Hans 变体 → ``s2twp`` / ``tw2sp``（台湾繁体是产品默认「繁体」）。

也可以直接参考「繁化姬」：它是在线服务（简繁 + 地区词模块，底层同源 OpenCC 词典），
但需要联网 + 把待转换文本发给第三方 + 有调用频率限制，不适合本地离线工作区；
因此这里用同一套 OpenCC 词典在本地完成（详见 REPORT-fanjian.md 的方案对比）。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

SIMPLIFIED = "simplified"
TRADITIONAL = "traditional"

# 语言 code 归类（大小写 / `_` / `-` 归一化后比较）：
#   简：zh-CN, zh-Hans, zh-Hans-CN, zh-Hans-SG, zh-SG, zh-CHS, zh-CN-* …
#   繁：zh-TW, zh-Hant, zh-Hant-TW, zh-HK, zh-Hant-HK, zh-MO, zh-Hant-MO, zh-CHT …
_SIMPLIFIED_EXACT = {
    "zh-cn",
    "zh-sg",
    "zh-hans",
    "zh-hans-cn",
    "zh-hans-sg",
    "zh-chs",
}
_TRADITIONAL_EXACT = {
    "zh-tw",
    "zh-hant",
    "zh-hant-tw",
    "zh-hk",
    "zh-hant-hk",
    "zh-mo",
    "zh-hant-mo",
    "zh-cht",
}
_HK_EXACT = {"zh-hk", "zh-hant-hk", "zh-mo", "zh-hant-mo"}

# 新增目标语言自动带入时，对方语言（简↔繁）的优先顺序：
# 默认用最常见的 canonical 对（简体 zh-CN ↔ 台湾繁体 zh-TW / zh-Hant），找不到再取项目里
# 任何另一个中文变体（保持项目目标语言顺序）。
_PREFER_COUNTERPART_FOR_SIMPLIFIED = ("zh-TW", "zh-Hant", "zh-Hant-TW", "zh-HK", "zh-Hant-HK")
_PREFER_COUNTERPART_FOR_TRADITIONAL = ("zh-CN", "zh-Hans", "zh-Hans-CN", "zh-SG")


def normalize_language_code(code: str | None) -> str:
    """语言 code 归一化：去空白、`_`→`-`、小写（仅用于比较，不改原 code）。"""
    return (code or "").strip().replace("_", "-").lower()


def classify_language(code: str | None) -> str | None:
    """把语言 code 归类为 ``SIMPLIFIED`` / ``TRADITIONAL`` / ``None``（非中文简繁）。

    含 `zh-CN` / `zh-Hans`（简）与 `zh-TW` / `zh-Hant` / `zh-HK` / `zh-Hant-TW`（繁）等。
    裸 `zh` 或未知中文变体返回 None（不猜，避免把不确定的文本转坏）。
    """
    norm = normalize_language_code(code)
    if not norm or not norm.startswith("zh"):
        return None
    if norm in _SIMPLIFIED_EXACT or norm.startswith(("zh-hans-", "zh-cn-", "zh-sg-")):
        return SIMPLIFIED
    if norm in _TRADITIONAL_EXACT or norm.startswith(("zh-hant-", "zh-tw-", "zh-hk-", "zh-mo-")):
        return TRADITIONAL
    return None


def is_hong_kong(code: str | None) -> bool:
    """是否香港/澳门繁体（地区用词按香港标准，s2hk / hk2s）。"""
    norm = normalize_language_code(code)
    return norm in _HK_EXACT or norm.startswith(("zh-hk-", "zh-mo-"))


@dataclass(frozen=True)
class FanjianDirection:
    """「简/繁化」方向：OpenCC 配置 + 方向说明（给 API / 前端展示）。"""

    config: str
    from_variant: str
    to_variant: str
    label: str
    target_language: str

    @property
    def to_traditional(self) -> bool:
        return self.to_variant == TRADITIONAL

    def to_dict(self) -> dict[str, str]:
        return {
            "config": self.config,
            "from": self.from_variant,
            "to": self.to_variant,
            "label": self.label,
            "target_language": self.target_language,
        }


def direction_for_language(code: str | None) -> FanjianDirection | None:
    """按**目标语言**决定转换方向；非中文简/繁（或无法识别）返回 None。

    * 目标简体 → 繁→简：``tw2sp``（台湾繁体 → 简体，含用词回译）
    * 目标繁体（台湾 / 通用 Hant）→ 简→繁：``s2twp``（含台湾用词）
    * 目标繁体（香港/澳门）→ 简→繁：``s2hk``（香港用词）
    """
    variant = classify_language(code)
    if variant is None:
        return None
    target = str(code or "").strip()
    if variant == SIMPLIFIED:
        return FanjianDirection(
            config="tw2sp",
            from_variant=TRADITIONAL,
            to_variant=SIMPLIFIED,
            label="繁→简（含台湾用词回译）",
            target_language=target,
        )
    if is_hong_kong(target):
        return FanjianDirection(
            config="s2hk",
            from_variant=SIMPLIFIED,
            to_variant=TRADITIONAL,
            label="简→繁（香港用词）",
            target_language=target,
        )
    return FanjianDirection(
        config="s2twp",
        from_variant=SIMPLIFIED,
        to_variant=TRADITIONAL,
        label="简→繁（台湾用词）",
        target_language=target,
    )


def counterpart_target_language(code: str | None, existing_codes: list[str] | tuple[str, ...]) -> str | None:
    """为「新增目标语言自动繁简带入」找**已有的相反中文变体**目标语言。

    * 新语言是简体 → 在已有目标语言里找繁体；优先 zh-TW / zh-Hant，再取任意繁体；
    * 新语言是繁体 → 在已有目标语言里找简体；优先 zh-CN / zh-Hans，再取任意简体；
    * 非中文简繁 / 没有相反变体 → None。
    """
    variant = classify_language(code)
    if variant is None:
        return None
    candidates = [
        str(item)
        for item in existing_codes
        if str(item) != str(code) and classify_language(item) not in (None, variant)
    ]
    if not candidates:
        return None
    preferred = (
        _PREFER_COUNTERPART_FOR_SIMPLIFIED
        if variant == SIMPLIFIED
        else _PREFER_COUNTERPART_FOR_TRADITIONAL
    )
    by_norm = {normalize_language_code(item): item for item in candidates}
    for code_pref in preferred:
        hit = by_norm.get(normalize_language_code(code_pref))
        if hit is not None:
            return hit
    return candidates[0]


class FanjianUnavailableError(RuntimeError):
    """OpenCC 未安装 / 加载失败（简/繁化组件不可用）。"""


@lru_cache(maxsize=8)
def _converter(config: str):
    try:
        from opencc import OpenCC
    except Exception as exc:  # pragma: no cover - 依赖缺失时的兜底
        raise FanjianUnavailableError(
            f"简/繁化组件不可用：未安装 opencc（opencc-python-reimplemented）：{exc}"
        ) from exc
    try:
        return OpenCC(config)
    except Exception as exc:  # pragma: no cover - 配置名错误等
        raise FanjianUnavailableError(f"OpenCC 配置加载失败（{config}）：{exc}") from exc


def convert_text(text: str, config: str) -> str:
    """用 OpenCC 配置转换一段文本；空串 / 非字符串原样返回；不改换行与空白。"""
    if not isinstance(text, str) or text == "":
        return text if isinstance(text, str) else ""
    return _converter(config).convert(text)


def convert_values(direction: FanjianDirection, values: list[str]) -> list[str]:
    """按同一方向批量转换（保持顺序 / 长度 / 空串）。"""
    return [convert_text(value, direction.config) if value else value for value in values]
