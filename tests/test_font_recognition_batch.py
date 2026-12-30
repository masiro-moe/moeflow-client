"""task-260：批量字体识别（对所选页所有框跑识别 → 写 typeset_font 原字体）测试。

覆盖：
* `_choice_from_combo` / `apply_combo_to_typeset_font`：combo / kana_only / single / kanji_only 的
  `apply` 落库字段（`1|<family>|n` + weight + original_text）；默认不覆盖已有选择、overwrite 覆盖；
  备选手动保留 / 自动清空；family 未变保留；
* API：202 → 轮询 → done；统计（applied / skipped_* / by_kind / sources_done）；
  <60%（combos=[]）不写；未配对假名只给假名（写 kana family）；kana_pairs 透传；
  范围（file_ids 当前页 / 章 / 全部）、覆盖策略、排序、cancel（queued / running 边界）、
  字体目录不可用 503、无框/无原文/无文件/无 source/错误目标语言 / 非法 file_ids；
* 图片缺失 → files_failed + errors，不拖垮其它页。
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from test_v1compat import (  # noqa: E402
    Api,
    api,
    app,
    create_source,
    make_png,
    new_project,
    upload_file,
)

from moeflow_client.api import font_recognition_batch as fb  # noqa: E402
from moeflow_client.api import font_recognition as api_fr  # noqa: E402

BOX = [0.0, 0.0, 1.0, 0.0, 1.0, 1.0, 0.0, 1.0]
IMAGE_SIZE = (200, 300)


# ---------------------------------------------------------------------------
# 组合结果 fixture（模拟 `fonts.recognition.recognize_text` 的 combos 输出）
# ---------------------------------------------------------------------------
def _part(family_key: str, family: str, short: str, weight: str, score: float) -> dict:
    return {
        "family_key": family_key,
        "family": family,
        "short_name": short,
        "weight": weight,
        "weight_raw": weight,
        "score": score,
        "percent": int(round(score * 100)),
    }


def _combo_payload(text: str) -> list[dict]:
    """按原文首字母返回虚构 combos：A=配对组合，B=未配对假名，C=全<60，D=仅汉字，E=整句单一。"""
    c = (text.strip()[:1] or "").upper()
    if c == "A":
        kana = _part("g-otfantiquestd", "G-OTF アンチック Std", "アンチック", "B", 0.78)
        kanji = _part("g-otffutogob101pro", "G-OTF 太ゴB101 Pro", "太ゴB101", "B", 0.86)
        return [
            {
                "id": "combo:g-otfantiquestd+g-otffutogob101pro",
                "kind": "combo",
                "rank": 1,
                "display": "アンチック 78% 太ゴB101 86%",
                "short": "アンチック + 太ゴB101",
                "kana": kana,
                "kanji": kanji,
                "score": 0.82,
                "percent": 82,
                "paired": True,
                "note": None,
                "apply": {
                    "original_family_key": "1|g-otfantiquestd|n",
                    "weight": "B",
                    "kana_family_key": "g-otfantiquestd",
                    "kanji_family_key": "g-otffutogob101pro",
                },
            }
        ]
    if c == "B":
        kana = _part("g-otfneotodaystd", "G-OTF ネオトゥデイ Std", "ネオトゥデイ", "R", 0.72)
        return [
            {
                "id": "kana_only:g-otfneotodaystd",
                "kind": "kana_only",
                "rank": 1,
                "display": "ネオトゥデイ 72%",
                "short": "ネオトゥデイ",
                "kana": kana,
                "score": 0.72,
                "percent": 72,
                "paired": False,
                "kana_unpaired": True,
                "has_kanji": True,
                "note": None,
                "apply": {"original_family_key": "1|g-otfneotodaystd|n", "weight": "R"},
            }
        ]
    if c == "C":
        return []  # 全部候选 <60% → 不写
    if c == "D":
        kanji = _part("g-otfshingopro", "G-OTF 新ゴ Pro", "新ゴ", "M", 0.81)
        return [
            {
                "id": "kanji_only:g-otfshingopro",
                "kind": "kanji_only",
                "rank": 1,
                "display": "新ゴ 81%",
                "short": "新ゴ",
                "kanji": kanji,
                "score": 0.81,
                "percent": 81,
                "paired": False,
                "note": None,
                "apply": {"original_family_key": "1|g-otfshingopro|n", "weight": "M"},
            }
        ]
    if c == "E":
        single = _part("g-otfryuminpro", "G-OTF リュウミン Pro", "リュウミン", "B", 0.77)
        single.update({"kana_score": 0.76, "kanji_score": 0.78})
        return [
            {
                "id": "single:g-otfryuminpro",
                "kind": "single",
                "rank": 1,
                "display": "リュウミン 77%",
                "short": "リュウミン",
                "single": single,
                "score": 0.77,
                "percent": 77,
                "paired": False,
                "note": "整句同一字体（假名也来自它）",
                "apply": {"original_family_key": "1|g-otfryuminpro|n", "weight": "B"},
            }
        ]
    return []


@pytest.fixture()
def mock_recognize(monkeypatch):
    """用确定性的假识别器替换 `fonts.recognition.recognize_text`（不依赖旧版 Gakusan 字库 / 慢打分）。"""
    calls: list[dict] = []

    def fake_recognize(text, image, **kwargs):
        calls.append(
            {
                "text": text,
                "size": (image.width, image.height),
                "kwargs": dict(kwargs),
            }
        )
        return {"ok": True, "combos": _combo_payload(text)}

    monkeypatch.setattr(fb.font_recognition, "recognize_text", fake_recognize)
    # round-32：health / 候选池解析也 mock 掉，避免批量单测去扫描真实系统字体目录
    monkeypatch.setattr(
        api_fr,
        "recognition_health",
        lambda db: {
            "ok": True,
            "message": "mock ok",
            "candidate_source": "gakusan",
            "kanji_fonts": 2,
            "kana_fonts": 1,
        },
    )
    monkeypatch.setattr(
        api_fr,
        "resolve_candidate_pool",
        lambda db: ([], {"mode": "gakusan", "candidate_source": "gakusan", "faces": 0}),
    )
    return calls


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _project_with_sources(api: Api, texts: list[str], *, with_box: bool = True):
    pid = new_project(api)["id"]
    fid = upload_file(api, pid, "page.png", make_png(*IMAGE_SIZE))["id"]
    sids: list[str] = []
    for text in texts:
        src = create_source(api, fid, x=0.5, y=0.5, content=text)
        sid = src["id"]
        if with_box:
            put = api.put(f"/sources/{sid}", json={"vertices": BOX})
            assert put.status_code == 200, put.text
        sids.append(sid)
    return pid, fid, sids


def _wait_job(api: Api, job_id: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    body: dict = {}
    while time.time() < deadline:
        res = api.get(f"/automation/fonts/recognize-batch/{job_id}")
        assert res.status_code == 200, res.text
        body = res.json()
        if body["status"] not in {"queued", "running"}:
            return body
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} 未在 {timeout}s 内结束：{body.get('status')}")


def _submit(api: Api, pid: str, **extra) -> dict:
    body = {"project_id": pid, "target_language": "zh-CN", **extra}
    res = api.post("/automation/fonts/recognize-batch", json=body)
    assert res.status_code == 202, res.text
    return res.json()


def _run_batch(api: Api, pid: str, **extra) -> dict:
    created = _submit(api, pid, **extra)
    return _wait_job(api, created["id"])


def _rows(app, pid: str) -> dict[str, dict]:
    return {
        str(row["slid"]): dict(row)
        for row in app.state.db.query_all(
            "SELECT * FROM typeset_font WHERE pid = ? AND target_language = 'zh-CN'", (pid,)
        )
    }


def _wait_until(predicate, timeout: float = 10.0, interval: float = 0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return False


# ---------------------------------------------------------------------------
# 1. 纯函数：组合 → typeset_font choice
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "family_key", "family_text", "weight"),
    [
        ("A", "1|g-otfantiquestd|n", "G-OTF アンチック Std", "B"),  # combo：假名 family + 假名字重
        ("B", "1|g-otfneotodaystd|n", "G-OTF ネオトゥデイ Std", "R"),  # 未配对假名只给假名
        ("D", "1|g-otfshingopro|n", "G-OTF 新ゴ Pro", "M"),
        ("E", "1|g-otfryuminpro|n", "G-OTF リュウミン Pro", "B"),
    ],
)
def test_choice_from_combo_uses_apply_family_and_weight(text, family_key, family_text, weight):
    choice = fb._choice_from_combo(_combo_payload(text)[0])
    assert choice == {
        "original_family_key": family_key,
        "original_text": family_text,
        "weight": weight,
    }


def test_choice_from_combo_rejects_missing_family():
    assert fb._choice_from_combo({"kind": "combo", "apply": {}}) is None
    assert fb._choice_from_combo({"kind": "kanji_only", "kanji": {"family_key": "k"}}) is None
    assert fb._choice_from_combo({"kind": "combo", "apply": {"original_family_key": "1|x|n"}}) is None


# ---------------------------------------------------------------------------
# 2. 写库：新增 / 已有跳过 / overwrite / 备选保留策略
# ---------------------------------------------------------------------------
def test_apply_combo_new_row_then_skip_existing_then_overwrite(app, api, mock_recognize):
    pid, _fid, sids = _project_with_sources(api, ["A"])
    slid = sids[0]
    db = app.state.db
    combo_a = _combo_payload("A")[0]
    combo_b = _combo_payload("B")[0]

    assert (
        fb.apply_combo_to_typeset_font(
            db, pid=pid, slid=slid, lang="zh-CN", combo=combo_a, overwrite=False
        )
        == "applied"
    )
    row = _rows(app, pid)[slid]
    assert row["original_family_key"] == "1|g-otfantiquestd|n"
    assert row["original_text"] == "G-OTF アンチック Std"
    assert row["weight"] == "B"
    assert row["original_dsig"] is None and row["original_auto"] == 0
    assert row["replacement_family_key"] is None and row["replacement_manual"] == 0
    assert row["dirty"] == 1

    # 默认保守：已有选择 → 跳过、不改
    assert (
        fb.apply_combo_to_typeset_font(
            db, pid=pid, slid=slid, lang="zh-CN", combo=combo_b, overwrite=False
        )
        == "skipped_existing"
    )
    assert _rows(app, pid)[slid]["original_family_key"] == "1|g-otfantiquestd|n"

    # overwrite=true → 覆盖
    assert (
        fb.apply_combo_to_typeset_font(
            db, pid=pid, slid=slid, lang="zh-CN", combo=combo_b, overwrite=True
        )
        == "applied"
    )
    row = _rows(app, pid)[slid]
    assert row["original_family_key"] == "1|g-otfneotodaystd|n"
    assert row["original_text"] == "G-OTF ネオトゥデイ Std"
    assert row["weight"] == "R"


def test_apply_combo_manual_replacement_preserved_auto_cleared(app, api, mock_recognize):
    pid, _fid, sids = _project_with_sources(api, ["A", "A", "A"])
    db = app.state.db
    now = 123
    rows = [
        # 0: 手选备选（replacement_manual=1）→ 换 family 也保留
        ("tf_manual", sids[0], "1|old|n", "Old", "R", "1|rep|n", "Rep", "B", 1),
        # 1: 自动备选（manual=0）→ 换 family 清空
        ("tf_auto", sids[1], "1|old|n", "Old", "R", "1|rep|n", "Rep", "B", 0),
        # 2: 同 family → 备选保留（即使 manual=0）
        ("tf_same", sids[2], "1|g-otfantiquestd|n", "アンチック", "B", "1|rep|n", "Rep", "R", 0),
    ]
    with db.transaction() as conn:
        for tlfid, slid, key, text, weight, rep_key, rep_dsig, rep_weight, manual in rows:
            conn.execute(
                "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, "
                "original_family_key, original_dsig, original_auto, weight, replacement_family_key, "
                "replacement_dsig, replacement_weight, replacement_manual, updated_at, dirty) "
                "VALUES (?, ?, ?, 'zh-CN', ?, ?, NULL, 0, ?, ?, ?, ?, ?, ?, 1)",
                (
                    tlfid,
                    pid,
                    slid,
                    text,
                    key,
                    weight,
                    rep_key,
                    rep_dsig,
                    rep_weight,
                    manual,
                    now,
                ),
            )
    combo = _combo_payload("A")[0]
    for slid in sids:
        assert (
            fb.apply_combo_to_typeset_font(
                db, pid=pid, slid=slid, lang="zh-CN", combo=combo, overwrite=True
            )
            == "applied"
        )
    out = _rows(app, pid)
    # 0: manual=1 → 保留
    assert out[sids[0]]["replacement_family_key"] == "1|rep|n"
    assert out[sids[0]]["replacement_manual"] == 1
    assert out[sids[0]]["replacement_weight"] == "B"
    # 1: manual=0 且 family 变了 → 清空
    assert out[sids[1]]["replacement_family_key"] is None
    assert out[sids[1]]["replacement_manual"] == 0
    assert out[sids[1]]["replacement_weight"] is None
    # 2: 同 family → 保留
    assert out[sids[2]]["replacement_family_key"] == "1|rep|n"


# ---------------------------------------------------------------------------
# 3. API：全流程 + 统计 + 60% 过滤 + 未配对假名
# ---------------------------------------------------------------------------
def test_batch_api_e2e_stats_and_applied_rows(app, api, mock_recognize):
    pid, fid, sids = _project_with_sources(api, ["A", "B", "C", "D", "E", ""])
    # 再加一个没有框（vertices 空）的 source
    nobox = create_source(api, fid, x=0.5, y=0.5, content="A")["id"]
    expected_total = 7

    created = _submit(api, pid)
    assert created["status"] in {"queued", "running"}
    assert created["target_language"] == "zh-CN"
    assert created["request"]["overwrite"] is False
    assert created["request"]["threshold_percent"] == 60
    assert created["request"]["strategy"] == "skip_existing"
    assert created["request"]["file_ids"] == [fid]
    assert created["progress"]["sources_total"] == expected_total
    assert created["progress"]["files_total"] == 1

    body = _wait_job(api, created["id"])
    assert body["status"] == "done", body
    assert body["current"] is None
    assert body["errors"] == []
    progress = body["progress"]
    assert progress["sources_total"] == expected_total
    assert progress["sources_done"] == expected_total
    assert progress["files_done"] == 1 and progress["files_failed"] == 0
    assert progress["applied"] == 4
    assert progress["skipped_low_confidence"] == 1  # C：combos=[]（<60%）
    assert progress["skipped_no_text"] == 1  # 空原文
    assert progress["skipped_no_box"] == 1  # 无框
    assert progress["failed"] == 0
    assert progress["by_kind"] == {"combo": 1, "single": 1, "kana_only": 1, "kanji_only": 1}
    for key in ("skipped_existing", "skipped_small_crop", "skipped_empty_crop", "skipped_no_chars"):
        assert progress[key] == 0

    rows = _rows(app, pid)
    assert set(rows) == {sids[0], sids[1], sids[3], sids[4]}
    # A 配对组合：只写假名 family（配套汉字由 font_kana_pair 推导）+ 假名字重
    assert rows[sids[0]]["original_family_key"] == "1|g-otfantiquestd|n"
    assert rows[sids[0]]["weight"] == "B"
    assert rows[sids[0]]["original_text"] == "G-OTF アンチック Std"
    # B 未配对假名：只给假名
    assert rows[sids[1]]["original_family_key"] == "1|g-otfneotodaystd|n"
    assert rows[sids[1]]["weight"] == "R"
    assert rows[sids[1]]["original_text"] == "G-OTF ネオトゥデイ Std"
    # C 全 <60% → 没有行
    assert sids[2] not in rows
    # D 仅汉字
    assert rows[sids[3]]["original_family_key"] == "1|g-otfshingopro|n"
    assert rows[sids[3]]["weight"] == "M"
    # E 整句 single
    assert rows[sids[4]]["original_family_key"] == "1|g-otfryuminpro|n"
    assert rows[sids[4]]["weight"] == "B"
    for row in rows.values():
        assert row["original_auto"] == 0
        assert row["original_dsig"] is None
        assert row["original_text"]
        assert row["dirty"] == 1

    # 识别器只对「有原文 + 有框」的 5 个框调用（空原文/无框不调）
    assert [call["text"] for call in mock_recognize] == ["A", "B", "C", "D", "E"]
    assert all(call["size"] == IMAGE_SIZE for call in mock_recognize)
    assert all(call["kwargs"]["top_k"] == 5 for call in mock_recognize)
    assert all(call["kwargs"]["orientation"] is None for call in mock_recognize)


def test_batch_api_skip_existing_then_overwrite(app, api, mock_recognize):
    pid, _fid, sids = _project_with_sources(api, ["A", "B", "C"])
    first = _run_batch(api, pid)
    assert first["progress"]["applied"] == 2
    assert first["progress"]["skipped_low_confidence"] == 1
    rows_before = _rows(app, pid)

    # 用户手动改掉第一个框（手选：不同 family）
    with app.state.db.transaction() as conn:
        conn.execute(
            "UPDATE typeset_font SET original_family_key = '1|manual|n', original_text = '手选字体', "
            "weight = 'H' WHERE slid = ? AND target_language = 'zh-CN'",
            (sids[0],),
        )
    manual = dict(_rows(app, pid)[sids[0]])

    second = _run_batch(api, pid)  # 默认 overwrite=False
    assert second["progress"]["applied"] == 0
    assert second["progress"]["skipped_existing"] == 2
    assert second["progress"]["skipped_low_confidence"] == 1
    rows_after = _rows(app, pid)
    assert rows_after[sids[0]]["original_family_key"] == "1|manual|n"  # 手选保留
    assert rows_after[sids[1]]["original_family_key"] == rows_before[sids[1]]["original_family_key"]

    third = _run_batch(api, pid, overwrite=True)
    assert third["progress"]["applied"] == 2
    assert third["progress"]["skipped_existing"] == 0
    rows_over = _rows(app, pid)
    assert rows_over[sids[0]]["original_family_key"] == "1|g-otfantiquestd|n"
    assert rows_over[sids[0]]["original_text"] == "G-OTF アンチック Std"
    assert rows_over[sids[0]]["weight"] == "B"
    # 手动备选槽未被碰过（没有 replacement_manual 行）→ 仍为空
    assert rows_over[sids[0]]["replacement_family_key"] is None
    # 未应用的手选行仍可在 overwrite=true 时被替换（已确认）
    assert rows_over[sids[1]]["original_family_key"] == "1|g-otfneotodaystd|n"
    assert manual["original_family_key"] == "1|manual|n"


def test_batch_api_scope_file_ids_and_project_guards(api, mock_recognize):
    pid = new_project(api, name="范围项目")["id"]
    fid1 = upload_file(api, pid, "p1.png", make_png(*IMAGE_SIZE))["id"]
    fid2 = upload_file(api, pid, "p2.png", make_png(*IMAGE_SIZE))["id"]
    s1 = create_source(api, fid1, x=0.5, y=0.5, content="A")["id"]
    s2 = create_source(api, fid2, x=0.5, y=0.5, content="B")["id"]
    for sid in (s1, s2):
        assert api.put(f"/sources/{sid}", json={"vertices": BOX}).status_code == 200

    # 只选第二页（章节/本页的作用域由 file_ids 决定）
    scoped = _run_batch(api, pid, file_ids=[fid2])
    assert scoped["request"]["file_ids"] == [fid2]
    assert scoped["progress"]["sources_total"] == 1
    assert scoped["progress"]["files_total"] == 1
    assert scoped["progress"]["applied"] == 1
    calls = [c["text"] for c in mock_recognize]
    assert calls == ["B"]
    rows = _rows(api.app, pid)
    assert set(rows) == {s2}

    # 不传 file_ids = 全部页
    whole = _run_batch(api, pid)
    assert whole["request"]["file_ids"] == [fid1, fid2]
    assert whole["progress"]["sources_total"] == 2
    assert whole["progress"]["applied"] == 1
    assert whole["progress"]["skipped_existing"] == 1
    assert set(_rows(api.app, pid)) == {s1, s2}

    # 空 file_ids → 422
    res = api.post(
        "/automation/fonts/recognize-batch",
        json={"project_id": pid, "target_language": "zh-CN", "file_ids": []},
    )
    assert res.status_code == 422 and res.json()["code"] == "FONT_BATCH_NO_FILES"

    # 非本项目的文件 → 422
    other_pid = new_project(api, name="别的项目")["id"]
    other_fid = upload_file(api, other_pid, "o.png", make_png(*IMAGE_SIZE))["id"]
    res = api.post(
        "/automation/fonts/recognize-batch",
        json={"project_id": pid, "target_language": "zh-CN", "file_ids": [other_fid]},
    )
    assert res.status_code == 422 and res.json()["code"] == "FONT_BATCH_FILE_NOT_IN_PROJECT"

    # 不存在的文件 → 404
    res = api.post(
        "/automation/fonts/recognize-batch",
        json={"project_id": pid, "target_language": "zh-CN", "file_ids": ["f_" + "0" * 26]},
    )
    assert res.status_code == 404


def test_batch_api_validation_errors(api, mock_recognize, monkeypatch):
    # 无图片页 → 422 FONT_BATCH_NO_FILES
    empty_pid = new_project(api, name="空项目")["id"]
    res = api.post(
        "/automation/fonts/recognize-batch",
        json={"project_id": empty_pid, "target_language": "zh-CN"},
    )
    assert res.status_code == 422 and res.json()["code"] == "FONT_BATCH_NO_FILES"

    # 有页无框 → 422 FONT_BATCH_NO_SOURCES
    pid = new_project(api, name="无框项目")["id"]
    upload_file(api, pid, "p.png", make_png(*IMAGE_SIZE))
    res = api.post(
        "/automation/fonts/recognize-batch",
        json={"project_id": pid, "target_language": "zh-CN"},
    )
    assert res.status_code == 422 and res.json()["code"] == "FONT_BATCH_NO_SOURCES"

    # 缺 target_language → 422 TARGET_REQUIRED
    res = api.post("/automation/fonts/recognize-batch", json={"project_id": pid})
    assert res.status_code == 422
    assert res.json()["code"] == "TARGET_REQUIRED"

    # 目标语言不在项目 → 422
    res = api.post(
        "/automation/fonts/recognize-batch",
        json={"project_id": pid, "target_language": "fr-FR"},
    )
    assert res.status_code == 422
    assert res.json()["code"] == "TARGET_LANGUAGE_NOT_CONFIGURED"

    # 项目不存在 → 404
    res = api.post(
        "/automation/fonts/recognize-batch",
        json={"project_id": "p_" + "0" * 26, "target_language": "zh-CN"},
    )
    assert res.status_code == 404

    # 字体目录不可用 → 503（先建一个可用框的项目）
    pid2, _fid, _sids = _project_with_sources(api, ["A"])
    monkeypatch.setattr(
        api_fr,
        "recognition_health",
        lambda db: {
            "ok": False,
            "code": "FONT_RECOGNITION_FONTS_MISSING",
            "message": "缺字体目录",
        },
    )
    res = api.post(
        "/automation/fonts/recognize-batch",
        json={"project_id": pid2, "target_language": "zh-CN"},
    )
    assert res.status_code == 503
    assert res.json()["code"] == "FONT_RECOGNITION_FONTS_MISSING"


def test_batch_api_passes_kana_pairs(app, api, mock_recognize):
    pid, _fid, _sids = _project_with_sources(api, ["A"])
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO font_kana_pair(team_id, kana_family_key, kanji_family_key, weight_map_json, "
            "note, source, created_at, updated_at) VALUES ('local-team', 'g-otfantiquestd', "
            "'g-otffutogob101pro', '{}', '', 2, 0, 0)"
        )
    body = _run_batch(api, pid, top_k=3)
    assert body["status"] == "done"
    assert body["progress"]["applied"] == 1
    assert mock_recognize[-1]["kwargs"]["kana_pairs"] == {
        "g-otfantiquestd": "g-otffutogob101pro"
    }
    assert mock_recognize[-1]["kwargs"]["top_k"] == 3


def test_batch_api_unknown_job_and_list(api, mock_recognize):
    res = api.get("/automation/fonts/recognize-batch/frb_nope")
    assert res.status_code == 404 and res.json()["code"] == "FONT_BATCH_NOT_FOUND"
    res = api.post("/automation/fonts/recognize-batch/frb_nope/cancel")
    assert res.status_code == 404

    pid, _fid, _sids = _project_with_sources(api, ["A"])
    first = _run_batch(api, pid)
    second = _run_batch(api, pid)
    listed = api.get(f"/automation/fonts/recognize-batch?project_id={pid}&limit=5")
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] == 2
    assert [item["id"] for item in body["items"]] == [second["id"], first["id"]]
    assert body["items"][0]["status"] == "done"
    # 其它项目看不到
    other = api.get("/automation/fonts/recognize-batch?project_id=p_" + "0" * 26)
    assert other.status_code == 200 and other.json()["total"] == 0


def test_batch_api_page_image_missing_records_error(app, api, mock_recognize):
    pid = new_project(api, name="缺图项目")["id"]
    fid = upload_file(api, pid, "p.png", make_png(*IMAGE_SIZE))["id"]
    sid = create_source(api, fid, x=0.5, y=0.5, content="A")["id"]
    api.put(f"/sources/{sid}", json={"vertices": BOX})
    row = app.state.db.query_one(
        "SELECT f.sha256, i.ext FROM file f JOIN image_object i ON i.sha256 = f.sha256 WHERE f.fid = ?",
        (fid,),
    )
    app.state.storage.blob_path(str(row["sha256"]), str(row["ext"])).unlink()

    body = _run_batch(api, pid)
    assert body["status"] == "done"
    assert body["progress"]["files_failed"] == 1
    assert body["progress"]["sources_done"] == 0
    assert body["progress"]["applied"] == 0
    assert len(body["errors"]) == 1
    assert body["errors"][0]["file_id"] == fid
    assert body["errors"][0]["stage"] == "font"
    assert _rows(app, pid) == {}


def test_batch_cancel_queued(app, api, mock_recognize, monkeypatch):
    """单工作线程：第一个 job 占住线程时，第二个 queued job 可直接取消（不执行）。"""
    gate = {"started": False, "release": False}

    def slow_recognize(text, image, **kwargs):
        gate["started"] = True
        while not gate["release"]:
            time.sleep(0.01)
        return {"ok": True, "combos": _combo_payload(text)}

    monkeypatch.setattr(fb.font_recognition, "recognize_text", slow_recognize)

    pid, _fid, _sids = _project_with_sources(api, ["A", "A"])
    job1 = _submit(api, pid)
    assert _wait_until(lambda: gate["started"], timeout=10.0), "job1 未开始"

    job2 = _submit(api, pid)
    assert job2["status"] == "queued"
    cancelled = api.post(f"/automation/fonts/recognize-batch/{job2['id']}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled"

    gate["release"] = True
    done1 = _wait_job(api, job1["id"])
    assert done1["status"] == "done"
    done2 = _wait_job(api, job2["id"], timeout=2.0)
    assert done2["status"] == "cancelled"
    assert done2["progress"]["sources_done"] == 0
    assert done2["progress"]["applied"] == 0
    # 只有 job1 写了 2 行（job2 一条都没写）
    assert len(_rows(app, pid)) == 2


def test_batch_cancel_running_takes_effect_between_sources(app, api, mock_recognize, monkeypatch):
    """running 取消：当前框结束后停（不再处理后续 source / 不再写库）。"""
    started = {"count": 0}

    def slow_recognize(text, image, **kwargs):
        started["count"] += 1
        time.sleep(0.12)
        return {"ok": True, "combos": _combo_payload(text)}

    monkeypatch.setattr(fb.font_recognition, "recognize_text", slow_recognize)

    pid, _fid, sids = _project_with_sources(api, ["A", "A", "A", "A", "A"])
    created = _submit(api, pid)
    job_id = created["id"]
    assert _wait_until(
        lambda: api.get(f"/automation/fonts/recognize-batch/{job_id}").json()["progress"].get(
            "sources_done", 0
        )
        >= 1,
        timeout=10.0,
    ), "job 未开始处理 source"
    res = api.post(f"/automation/fonts/recognize-batch/{job_id}/cancel")
    assert res.status_code == 200
    assert res.json()["status"] == "running"  # 当前框还在处理中
    body = _wait_job(api, job_id)
    assert body["status"] == "cancelled"
    progress = body["progress"]
    assert 1 <= progress["sources_done"] < 5
    assert progress["applied"] == progress["sources_done"]
    assert len(_rows(app, pid)) == progress["applied"]
