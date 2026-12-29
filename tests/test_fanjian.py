"""task-254：简/繁化纯逻辑单测（OpenCC 离线方向判定 + 转换 + 语言归类 + 自动带入的来源选择）。

（接口级测试见 test_v1compat.py 的 ``test_fanjian_*`` / ``test_target_add_auto_convert``。）
"""

from __future__ import annotations

import pytest

from moeflow_client.fanjian import (
    SIMPLIFIED,
    TRADITIONAL,
    classify_language,
    convert_text,
    convert_values,
    counterpart_target_language,
    direction_for_language,
    is_hong_kong,
)


@pytest.mark.parametrize(
    "code",
    ["zh-CN", "zh-cn", "zh-Hans", "zh-Hans-CN", "zh-Hans-SG", "zh-SG", "zh-CHS", "zh_CN"],
)
def test_classify_simplified_codes(code: str):
    assert classify_language(code) == SIMPLIFIED
    direction = direction_for_language(code)
    assert direction is not None
    assert direction.config == "tw2sp"
    assert direction.to_variant == SIMPLIFIED
    assert direction.to_traditional is False
    assert "繁" in direction.label and "简" in direction.label


@pytest.mark.parametrize(
    "code",
    ["zh-TW", "zh_Hant", "zh-Hant-TW", "zh-HK", "zh-Hant-HK", "zh-MO", "zh-CHT", "zh-TW-x"],
)
def test_classify_traditional_codes(code: str):
    assert classify_language(code) == TRADITIONAL
    direction = direction_for_language(code)
    assert direction is not None
    assert direction.to_variant == TRADITIONAL
    assert direction.to_traditional is True
    assert "简" in direction.label and "繁" in direction.label


def test_hong_kong_uses_hk_config_others_use_taiwan():
    assert direction_for_language("zh-HK").config == "s2hk"
    assert direction_for_language("zh-Hant-HK").config == "s2hk"
    assert direction_for_language("zh-TW").config == "s2twp"
    assert direction_for_language("zh-Hant").config == "s2twp"
    assert direction_for_language("zh-Hant-TW").config == "s2twp"
    assert is_hong_kong("zh-HK") and is_hong_kong("zh-MO") and not is_hong_kong("zh-TW")


@pytest.mark.parametrize(
    "code",
    ["ja", "en", "ko", "zh", "zh-XX", "", None, "xx-YY"],
)
def test_non_chinese_variants_are_unsupported(code):
    assert classify_language(code) is None
    assert direction_for_language(code) is None


def test_s2twp_taiwan_phrases():
    """简→台繁：一字多词 / 台湾用词（软件→軟體、鼠标→滑鼠、里→裡、服务器→伺服器 …）。"""
    assert convert_text("这个软件很好用，鼠标点里面。", "s2twp") == "這個軟體很好用，滑鼠點裡面。"
    assert convert_text("软件 鼠标 里面 服务器 硬盘 网络 信息 打印机 默认 支持", "s2twp") == (
        "軟體 滑鼠 裡面 伺服器 硬碟 網路 資訊 印表機 預設 支援"
    )


def test_tw2sp_simplified_roundtrip():
    """台繁→简：用词回译（軟體→软件、滑鼠→鼠标、裡面→里面、伺服器→服务器）。"""
    assert convert_text("這個軟體很好用，滑鼠點裡面。", "tw2sp") == "这个软件很好用，鼠标点里面。"
    # OpenCC tw2sp 的用词回译：軟體→软件、滑鼠→鼠标、硬碟→硬盘、網路→网络、印表機→打印机、
    # 預設→缺省（大陆同义词）、支援→支持。这就是「含台湾用词回译」的字典结果。
    assert convert_text("軟體 滑鼠 裡面 伺服器 硬碟 網路 資訊 印表機 預設 支援", "tw2sp") == (
        "软件 鼠标 里面 服务器 硬盘 网络 信息 打印机 缺省 支持"
    )
    traditional = convert_text("这个软件很好用，鼠标点里面。", "s2twp")
    assert convert_text(traditional, "tw2sp") == "这个软件很好用，鼠标点里面。"


def test_direction_driven_conversion():
    tw = direction_for_language("zh-TW")
    cn = direction_for_language("zh-CN")
    assert tw is not None and cn is not None
    assert convert_text("软件里面", tw.config) == "軟體裡面"
    assert convert_text("軟體裡面", cn.config) == "软件里面"


def test_convert_text_keeps_empty_and_newlines():
    assert convert_text("", "s2twp") == ""
    assert convert_text("第一行\n第二行软件", "s2twp") == "第一行\n第二行軟體"
    direction = direction_for_language("zh-TW")
    assert direction is not None
    assert convert_values(direction, ["", "软件", "鼠标 里面"]) == ["", "軟體", "滑鼠 裡面"]


@pytest.mark.parametrize(
    "new_code,existing,expected",
    [
        ("zh-TW", ["zh-CN", "en"], "zh-CN"),
        ("zh-CN", ["en", "zh-TW"], "zh-TW"),
        ("zh-CN", ["zh-HK"], "zh-HK"),
        ("zh-CN", ["zh-Hans", "zh-TW"], "zh-TW"),  # 优先 canonical 繁体
        ("zh-HK", ["zh-CN", "zh-TW"], "zh-CN"),  # 繁体新语言 → 优先简体
        ("zh-Hans-CN", ["zh-Hant-TW"], "zh-Hant-TW"),
        ("zh-Hant", ["zh-Hans"], "zh-Hans"),
    ],
)
def test_counterpart_target_language(new_code: str, existing: list[str], expected: str):
    assert counterpart_target_language(new_code, existing) == expected


@pytest.mark.parametrize(
    "new_code,existing",
    [
        ("en", ["zh-CN", "zh-TW"]),
        ("zh-TW", ["ja", "en"]),
        ("zh-TW", ["zh-HK"]),  # 同为繁体 → 不互转
        ("zh-CN", ["zh-Hans"]),  # 同为简体 → 不互转
        ("zh-TW", ["zh-TW"]),
        ("zh", ["zh-CN"]),
    ],
)
def test_counterpart_target_language_none(new_code: str, existing: list[str]):
    assert counterpart_target_language(new_code, existing) is None
