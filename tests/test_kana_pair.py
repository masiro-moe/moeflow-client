"""task-259：假名字体「配套汉字字体」—— `font_kana_pair` 表 / API / 对齐 / 悬空 / 导入兼容 测试。

覆盖：
* 未配对 = `kana_pair: null` → 列表（group / flat / 单条）读侧 enrich；非假名没有该字段；
* `PUT /teams/<tid>/fonts/<fiid>/kana-pair` 设置 → paired（同档自动对齐 / 缺档 / weight_map 覆盖 / 清除）；
* 校验：非假名 / 配自己 / 配假名 / 目标不存在 / 坏 weight_map / 未知 fiid；
* 悬空：删汉字 family → status=missing → 重导入自动恢复；
* 导入不要求配对、不报错；可选 `kana_pair` 字段；重复导入不动既有配对。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_v1compat import Api, api, app  # noqa: F401

TEAM = "local-team"

ANTIQUE = {
    "family": "G-OTF Antique Std",
    "family_ja": "G-OTF アンチック Std",
    "weights": ["R", "M", "B"],
    "taxonomy": 5,
    "script_scope": 1,
}
NEOTODAY = {
    "family": "G-OTF Neotoday Std",
    "family_ja": "G-OTF ネオツデイ Std",
    "weights": ["L", "R", "M", "B", "H"],
    "taxonomy": 5,
    "script_scope": 1,
}
FUTOGO = {
    "family": "G-OTF Futo Go B101 Pro",
    "family_ja": "G-OTF 太ゴB101 Pro",
    "weights": ["B"],
    "taxonomy": 1,
    "script_scope": 2,
}
SHINGO = {
    "family": "G-OTF Shin Go Pro",
    "family_ja": "G-OTF 新ゴ Pro",
    "weights": ["L", "R", "M", "B", "H"],
    "taxonomy": 1,
    "script_scope": 2,
}


def _items(spec: dict, *, extra: dict | None = None) -> list[dict]:
    out = []
    for weight in spec["weights"]:
        item = {
            "kind": 1,
            "family": spec["family"],
            "family_ja": spec.get("family_ja", ""),
            "weights": [weight],
            "taxonomy": spec.get("taxonomy", 0),
            "script_scope": spec.get("script_scope", 0),
        }
        if extra:
            item.update(extra)
        out.append(item)
    return out


def _import(api: Api, specs: list[dict], *, extras: dict | None = None) -> dict:
    items: list[dict] = []
    for spec in specs:
        extra = (extras or {}).get(spec["family"])
        items.extend(_items(spec, extra=extra))
    res = api.post(f"/teams/{TEAM}/fonts", json={"fonts": items})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["failed"] == [], body["failed"]
    return body


def _groups(api: Api) -> dict[str, dict]:
    res = api.get(f"/teams/{TEAM}/fonts?kind=1&group=family&limit=100")
    assert res.status_code == 200, res.text
    return {row["family_key"]: row for row in res.json()}


def _flat(api: Api) -> dict[str, list[dict]]:
    res = api.get(f"/teams/{TEAM}/fonts?kind=1&limit=100")
    assert res.status_code == 200, res.text
    out: dict[str, list[dict]] = {}
    for row in res.json():
        out.setdefault(row["family_key"], []).append(row)
    return out


def test_kana_pair_set_list_clear_and_alignment(api: Api):
    _import(api, [ANTIQUE, NEOTODAY, FUTOGO, SHINGO])
    groups = _groups(api)

    # 未配：假名 group 的 kana_pair = null；非假名没有该字段
    assert groups["g-otfantiquestd"]["kana_pair"] is None
    assert groups["g-otfneotodaystd"]["kana_pair"] is None
    assert "kana_pair" not in groups["g-otffutogob101pro"]
    # flat 行同样
    flat = _flat(api)
    assert all(r["kana_pair"] is None for r in flat["g-otfantiquestd"])
    assert "kana_pair" not in flat["g-otffutogob101pro"][0]

    antique_group = groups["g-otfantiquestd"]
    assert antique_group["weights"] == ["R", "M", "B"]
    antique_id = antique_group["id"]

    # 设置配对：アンチック(R/M/B) → 太ゴB101(B)；只有 B 同档 → 其余 2 档缺
    res = api.put(
        f"/teams/{TEAM}/fonts/{antique_id}/kana-pair",
        json={"kanji_family_key": "g-otffutogob101pro"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    pair = body["kana_pair"]
    assert body["message"]
    assert pair["status"] == "paired"
    assert pair["kanji_family_key"] == "g-otffutogob101pro"
    assert pair["kanji_family"] == "G-OTF Futo Go B101 Pro"
    assert pair["kanji_family_ja"] == "G-OTF 太ゴB101 Pro"
    assert pair["kana_weights"] == ["R", "M", "B"]
    assert pair["kanji_weights"] == ["B"]
    assert pair["aligned_weights"] == ["B"]
    assert pair["kana_only_weights"] == ["R", "M"]
    assert pair["kanji_only_weights"] == []
    assert pair["weight_map"] == {} and pair["note"] == ""

    # 列表（group / flat / 单条）都带同一个 kana_pair
    groups = _groups(api)
    assert groups["g-otfantiquestd"]["kana_pair"]["status"] == "paired"
    assert groups["g-otfantiquestd"]["kana_pair"]["aligned_weights"] == ["B"]
    flat = _flat(api)
    assert flat["g-otfantiquestd"][0]["kana_pair"]["kanji_family_key"] == "g-otffutogob101pro"
    assert flat["g-otfantiquestd"][0]["kana_pair"]["aligned_weights"] == ["B"]
    one = api.get(f"/teams/{TEAM}/fonts/{antique_id}").json()["font"]
    assert one["kana_pair"]["kanji_family_key"] == "g-otffutogob101pro"

    # 用同 family 的任意一条字重记录 fiid 都能设置（family 级）
    another_id = flat["g-otfantiquestd"][1]["id"]
    res = api.put(
        f"/teams/{TEAM}/fonts/{another_id}/kana-pair",
        json={"kanji_family_key": "g-otfshingopro"},
    )
    assert res.status_code == 200, res.text
    pair = res.json()["kana_pair"]
    assert pair["kanji_family_key"] == "g-otfshingopro"
    assert pair["kanji_weights"] == ["L", "R", "M", "B", "H"]
    assert pair["aligned_weights"] == ["R", "M", "B"]
    assert pair["kana_only_weights"] == []
    assert pair["kanji_only_weights"] == ["L", "H"]
    assert _groups(api)["g-otfantiquestd"]["kana_pair"]["kanji_family_key"] == "g-otfshingopro"

    # weight_map 逐档覆盖：R→B 后 R/B 对齐、M 缺；B 已被占用 → kanji_only 为空
    res = api.put(
        f"/teams/{TEAM}/fonts/{antique_id}/kana-pair",
        json={"kanji_family_key": "g-otffutogob101pro", "weight_map": {"R": "B"}},
    )
    assert res.status_code == 200, res.text
    pair = res.json()["kana_pair"]
    assert pair["weight_map"] == {"R": "B"}
    assert pair["aligned_weights"] == ["R", "B"]
    assert pair["kana_only_weights"] == ["M"]
    assert pair["kanji_only_weights"] == []

    # 清除配对 → 回到缺少汉字字体（kana_pair=null）
    res = api.put(f"/teams/{TEAM}/fonts/{antique_id}/kana-pair", json={"kanji_family_key": ""})
    assert res.status_code == 200 and res.json()["kana_pair"] is None
    assert _groups(api)["g-otfantiquestd"]["kana_pair"] is None
    # 重复清除也 OK（幂等）
    res = api.put(f"/teams/{TEAM}/fonts/{antique_id}/kana-pair", json={"kanji_family_key": ""})
    assert res.status_code == 200 and res.json()["kana_pair"] is None


def test_kana_pair_validation(api: Api):
    _import(api, [ANTIQUE, NEOTODAY, FUTOGO])
    flat = _flat(api)
    antique_id = flat["g-otfantiquestd"][0]["id"]
    futo_id = flat["g-otffutogob101pro"][0]["id"]

    # 非假名 family 不能配
    res = api.put(f"/teams/{TEAM}/fonts/{futo_id}/kana-pair", json={"kanji_family_key": "g-otfshingopro"})
    assert res.status_code == 422 and res.json()["code"] == "FONT_KANA_PAIR_INVALID"
    # 目标不存在
    res = api.put(f"/teams/{TEAM}/fonts/{antique_id}/kana-pair", json={"kanji_family_key": "g-otfnope"})
    assert res.status_code == 422 and res.json()["code"] == "FONT_KANA_PAIR_INVALID"
    # 目标不能是假名自己 / 别的假名
    res = api.put(f"/teams/{TEAM}/fonts/{antique_id}/kana-pair", json={"kanji_family_key": "g-otfantiquestd"})
    assert res.status_code == 422 and res.json()["code"] == "FONT_KANA_PAIR_INVALID"
    res = api.put(f"/teams/{TEAM}/fonts/{antique_id}/kana-pair", json={"kanji_family_key": "g-otfneotodaystd"})
    assert res.status_code == 422 and res.json()["code"] == "FONT_KANA_PAIR_INVALID"
    # 非法 weight_map
    res = api.put(
        f"/teams/{TEAM}/fonts/{antique_id}/kana-pair",
        json={"kanji_family_key": "g-otffutogob101pro", "weight_map": {"R": "Z"}},
    )
    assert res.status_code == 422 and res.json()["code"] == "FONT_KANA_PAIR_INVALID"
    res = api.put(
        f"/teams/{TEAM}/fonts/{antique_id}/kana-pair",
        json={"kanji_family_key": "g-otffutogob101pro", "weight_map": "oops"},
    )
    assert res.status_code == 422 and res.json()["code"] == "FONT_KANA_PAIR_INVALID"
    # 未知 fiid
    res = api.put(f"/teams/{TEAM}/fonts/fi_nope/kana-pair", json={"kanji_family_key": "g-otffutogob101pro"})
    assert res.status_code == 404 and res.json()["code"] == "FONT_NOT_FOUND"
    # 失败后未写进库
    assert _groups(api)["g-otfantiquestd"]["kana_pair"] is None


def test_kana_pair_dangling_and_reimport(api: Api):
    _import(api, [ANTIQUE, FUTOGO])
    flat = _flat(api)
    antique_id = flat["g-otfantiquestd"][0]["id"]
    futo_id = flat["g-otffutogob101pro"][0]["id"]

    res = api.put(f"/teams/{TEAM}/fonts/{antique_id}/kana-pair", json={"kanji_family_key": "g-otffutogob101pro"})
    assert res.status_code == 200

    # 删除汉字 family（太ゴ只有 B 一条）→ kana_pair 变 missing（仍显示「缺少汉字字体」）
    res = api.delete(f"/teams/{TEAM}/fonts/{futo_id}")
    assert res.status_code == 200, res.text
    pair = _groups(api)["g-otfantiquestd"]["kana_pair"]
    assert pair is not None
    assert pair["status"] == "missing"
    assert pair["kanji_family_key"] == "g-otffutogob101pro"
    assert pair["aligned_weights"] == [] and pair["kanji_weights"] == []
    assert pair["kana_only_weights"] == ["R", "M", "B"]

    # 重新导入汉字 family → 自动恢复 paired（无需重设）
    _import(api, [FUTOGO])
    pair = _groups(api)["g-otfantiquestd"]["kana_pair"]
    assert pair["status"] == "paired"
    assert pair["aligned_weights"] == ["B"]


def test_kana_pair_import_optional(api: Api):
    # 导入假名（无 kana_pair）：不报错 → 未配
    body = _import(api, [ANTIQUE])
    assert body["created"] == 3 and body["failed"] == []
    assert _groups(api)["g-otfantiquestd"]["kana_pair"] is None

    # 可选 kana_pair 字段：同批含假名 + 汉字 → 自动配上；目标不存在也不报错（悬空）
    kshin = {
        "family": "G-OTF KShin Go Std",
        "family_ja": "G-OTF K新ゴ Std",
        "weights": ["R", "M", "B"],
        "taxonomy": 5,
        "script_scope": 1,
    }
    kkyou = {
        "family": "G-OTF KKyoukasho ICA Std",
        "family_ja": "G-OTF K教科書ICA Std",
        "weights": ["L", "M", "R"],
        "taxonomy": 5,
        "script_scope": 1,
    }
    kshin_maru = {
        "family": "G-OTF KShin Maru Go Std",
        "family_ja": "G-OTF K新丸ゴ Std",
        "weights": ["R", "M", "B"],
        "taxonomy": 5,
        "script_scope": 1,
    }
    extras = {
        "G-OTF KShin Go Std": {"kana_pair": {"kanji_family_key": "g-otfshingopro"}},
        "G-OTF KKyoukasho ICA Std": {"kana_pair": {"kanji_family_key": "g-otfnope"}},
        "G-OTF KShin Maru Go Std": {"kana_pair": {"kanji_family_key": "g-otfshinmarugopro"}},
    }
    body = _import(api, [kshin, kkyou, kshin_maru, SHINGO], extras=extras)
    assert body["failed"] == []
    groups = _groups(api)
    # 同批里的新ゴ Pro 已导入 → paired；同档 R/M/B
    pair = groups["g-otfkshingostd"]["kana_pair"]
    assert pair["status"] == "paired" and pair["kanji_family_key"] == "g-otfshingopro"
    assert pair["aligned_weights"] == ["R", "M", "B"]
    assert pair["kana_only_weights"] == [] and pair["kanji_only_weights"] == ["L", "H"]
    # 目标不存在 → 不报错；悬空 missing（仍显示缺少汉字字体）
    pair = groups["g-otfkkyoukashoicastd"]["kana_pair"]
    assert pair["status"] == "missing" and pair["kanji_family_key"] == "g-otfnope"
    # 同批目标在但未导入（新丸ゴ Pro 不在本批）→ 悬空 missing
    assert groups["g-otfkshinmarugostd"]["kana_pair"]["status"] == "missing"

    # 重复导入：**不动既有配对**（显式 PUT 才改）
    res = api.post(
        f"/teams/{TEAM}/fonts",
        json={"fonts": _items(kshin, extra={"kana_pair": {"kanji_family_key": "g-otffutogob101pro"}})},
    )
    assert res.status_code == 200 and res.json()["failed"] == []
    assert _groups(api)["g-otfkshingostd"]["kana_pair"]["kanji_family_key"] == "g-otfshingopro"

    # 导入返回结构不变（created/updated/failed/fonts）→ 没有新增错误码
    assert set(body) >= {"message", "created", "updated", "failed", "fonts"}
