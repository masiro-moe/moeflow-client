"""R34：特殊后缀字重（-KL / DB）归一化。

前端 `sfnt.ts` 已按 nameID 17 的显式后缀把 `B-KL/H-KL/M-KL/L-KL` 识别为
`B/H/M/L`；这里锁定客户端后端对同一组原始写法也能归一（旧前端/直接调用方
上报原始风格串时不会丢字重落成默认 R）。
"""

from moeflow_client.font_strategy_local import normalize_weights, weight_letter


def test_special_weight_suffixes_map_to_letters():
    assert weight_letter("L-KL") == "L"
    assert weight_letter("M-KL") == "M"
    assert weight_letter("B-KL") == "B"
    assert weight_letter("H-KL") == "H"
    assert weight_letter("DB") == "H"
    assert weight_letter("DB-KL") == "H"
    assert weight_letter("EB") == "H"


def test_normalize_weights_accepts_special_suffixes():
    assert normalize_weights(["H-KL", "L-KL", "B-KL", "M-KL"]) == ["L", "M", "B", "H"]
    assert normalize_weights(["B-KL", "bogus", "DB-KL"]) == ["B", "H"]
    assert normalize_weights(["Light", "Medium", "Bold", "Heavy"]) == ["L", "M", "B", "H"]
