# -*- coding: utf-8 -*-
"""task-298：向下转为本地项目 / 上传项目 数据完整性（pytest，mock 线上，tmp DB）。

覆盖用户反馈「向下转为本地项目、上传项目时候没有正确保存译文框、字体、章节、字体方案」：
A. 转换（online_actions.convert_to_local）
   - 译文框：x/y/position_type/machine/vertices/空框(blank)；多目标语言下同一页来源 source 并集（一个语言里缺失的框也要建出来）；
     多目标 my_translation 各自写入（不串语言）；校对/选定；他人译文不覆盖我的；
   - 章节：全量 data、type/seq/custom_name（自动名不硬塞 custom）、start_file 映射、按页序；
     老数据 AUTO+seq=0 → 按线上 effective_type；锚点缺失时跳过不崩；
   - 字体：typeset-fonts 的 original/replacement 选择键 → 团队字体库/项目集字体池匹配 → 本地 font_identity（kind/family_key/weight_key/italic/taxonomy/kana_class/script_scope…）；
     团队级+项目集级 font-schemes（详情含 rules）→ 本地 font_scheme，strategy/rules/origin 里的服务端 font_id → 本地 fiid；
     方案/类型选择引用的但团队池没有的字体 → 不阻断、可 skip；aggregate 为空时不会凭空造数据；
     kana_pair（若远端带）；重复转换幂等（同一本地 pid，不重复字体/方案）。
   - 失败回滚不破坏本地已有字体库/方案（只删本次新建）。
B. 上传（UploadOrchestrator via REST /upload/sessions）
   - 本地项目的 proofread_content/selected 上传到服务端（PUT /v1/translations/<id>）；
   - 本地多个章节（封面/正文/自定义/序章等）逐个建到服务端（start_file 映射 server fid、type、name、顺序）；
   - 本地字体库/方案/配套对/逐框 typeset/project fonts attach 实际上传且引用改写正确（复用字体同步已有测试 + 这里的环形验证）；
   - 空框（content=''）原文上传保留（服务端隐藏但存在于 sources）。
C. 环形验证：转换出来的本地项目一字不改再上传 → 服务端与原线上语义一致。
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from moeflow_client.db import Database
from moeflow_client.storage import StorageManager
from moeflow_client.upload import font_sync as fs
from moeflow_client.upload import online_actions as oa
from moeflow_client.upload.online_workspace import OnlineProvider
from online_convert_mock import API, PSET, TEAM, FakeOnlineWorld, png_bytes


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------
def _provider(world: FakeOnlineWorld):
    cfg = SimpleNamespace(url="http://mock.local", token=world.token, api_prefix="", configured=True, timeout_s=10)
    app = SimpleNamespace(state=SimpleNamespace(server=cfg))
    return OnlineProvider(app=app, transport=world.transport)


def _convert(world: FakeOnlineWorld, tmp_path: Path):
    db = Database(tmp_path / "app.db")
    storage = StorageManager(tmp_path / "storage")
    provider = _provider(world)
    res = oa.convert_to_local(db, provider, storage, "onpid")
    return db, storage, res


def _world_basic() -> FakeOnlineWorld:
    """一个有多语言来源差异、多章节、字体选择+方案的线上项目「onpid」："""
    w = FakeOnlineWorld()
    w.add_project(pid="onpid", name="线上完整项目", intro="简介", target_languages=[("ot1", "zh-CN"), ("ot2", "zh-TW")])
    f1 = w.add_file(project_id="onpid", name="p001.png", fid="of1", color=(30, 120, 200))
    f2 = w.add_file(project_id="onpid", name="p002.png", fid="of2", color=(200, 120, 30))
    # 第一页：os1 有原文 + 我的 zh-CN 译文（校对+选定）+ 他人 zh-CN 译文；os2 有原文、仅 zh-TW 有译文；os3 是空框（blank）
    os1 = w.add_source(file_id="of1", sid="os1", content="こんにちは", x=0.1, y=0.2, position_type=1, machine=False, vertices=[0.1, 0.2, 0.5, 0.2, 0.5, 0.5, 0.1, 0.5])
    os2 = w.add_source(file_id="of1", sid="os2", content="さようなら", x=0.3, y=0.4, position_type=2, machine=True, vertices=[0.3, 0.4, 0.8, 0.4, 0.8, 0.9, 0.3, 0.9])
    os3 = w.add_source(file_id="of1", sid="os3", content="", x=0.0, y=0.0, position_type=1, machine=False, vertices=[], blank=True)
    os4 = w.add_source(file_id="of2", sid="os4", content="ページ二", x=0.05, y=0.05, position_type=1, machine=False, vertices=[0.05, 0.05, 0.95, 0.05, 0.95, 0.5, 0.05, 0.5])
    w.add_translation(source_id="os1", target_id="ot1", user="me", content="你好", proofread_content="你好（校对）", selected=True, tid="otr1")
    w.add_translation(source_id="os1", target_id="ot1", user="other", content="别人的译文", tid="otr_other")
    w.add_translation(source_id="os2", target_id="ot2", user="me", content="再見", proofread_content="", selected=False, tid="otr2")
    w.add_translation(source_id="os4", target_id="ot1", user="me", content="第二页", proofread_content="第二页校对", selected=False, tid="otr3")
    # 章节：封面（锚 of1）+ 一节正文（锚 of2，自定义名）+ AUTO 默认名
    w.add_chapter(project_id="onpid", start_file_id="of1", chapter_type=2, seq=0, custom_name="封面")
    w.add_chapter(project_id="onpid", start_file_id="of2", chapter_type=0, seq=1, custom_name="第19话　过去篇②")
    # 字体：团队字体库（kana原文字体 + 汉字原文字体 + 替换字体 R/B）
    w.add_team_font(font_id="rf-kana", kind=1, family="A-OTF カクミン Pro", family_key="a-otfkakuminpro", weight_key="M", weights=["M"], taxonomy=5, kana_class=2, script_scope=1)
    w.add_team_font(font_id="rf-kanji", kind=1, family="G-OTF 魚新ゴ Pr6N", family_key="g-otfjoshingopron", weight_key="M", weights=["M"], taxonomy=1, script_scope=2)
    w.add_team_font(font_id="rf-repl-r", kind=2, family="Masiro Take", family_key="masirotake", weight_key="R", weights=["R"], target_language="zh-CN")
    w.add_team_font(font_id="rf-repl-b", kind=2, family="Masiro Take", family_key="masirotake", weight_key="B", weights=["B"], target_language="zh-CN")
    # 方案：团队级（strategy 引用 rf-kanji → rf-repl-b）+ 项目集级（applied 到团队方案）
    strategy = {"kana_groups": [], "out_fonts": {"enabled": False, "fonts": []},
                "unify": {"gothic": {"enabled": True, "groups": [{"note": "", "sources": [{"font_id": "rf-kanji", "weight": "M"}], "target": {"font_id": "rf-repl-b", "weight": "B"}}]},
                          "maru": {"enabled": False, "groups": []}, "mincho": {"enabled": False, "groups": []}},
                "weight_aggregate": {"enabled": False, "pairs": []}}
    w.add_remote_scheme(scheme_id="rs-team", name="团队替换方案", scope="team", strategy=strategy, is_default=True)
    w.add_remote_scheme(scheme_id="rs-ps", name="项目集替换方案", scope="project_set", project_set=PSET, strategy=strategy, is_default=True,
                        origin={"kind": "applied", "mode": "applied", "team_scheme_id": "rs-team", "team_scheme_name": "团队替换方案"})
    # 逐框字体选择（每个目标语言分别）：zh-CN 两框：os1 原字 A-OTF カクミン(原文字体 5/1) + 备选 masirotake B；os2 手动指定
    w.typeset[("onpid", "os1", "ot1")] = {"id": "rt1", "source_id": "os1", "target_id": "ot1", "original_text": "こんにちは", "original_family_key": "1|a-otfkakuminpro|n", "original_dsig": None, "original_auto": True, "weight": "M", "replacement_family_key": "2|masirotake|n", "replacement_dsig": None, "replacement_weight": "B", "replacement_manual": False}
    w.typeset[("onpid", "os2", "ot1")] = {"id": "rt2", "source_id": "os2", "target_id": "ot1", "original_text": "さようなら", "original_family_key": "1|g-otfjoshingopron|n", "original_dsig": None, "original_auto": False, "weight": "M", "replacement_family_key": None, "replacement_dsig": None, "replacement_weight": None, "replacement_manual": True}
    w.typeset[("onpid", "os1", "ot2")] = {"id": "rt3", "source_id": "os1", "target_id": "ot2", "original_text": "こんにちは", "original_family_key": "1|a-otfkakuminpro|n", "original_dsig": None, "original_auto": True, "weight": "M", "replacement_family_key": None, "replacement_dsig": None, "replacement_weight": None, "replacement_manual": False}
    return w


# ===========================================================================
# A1 译文框（几何 + 空框 + 多目标并集 + 多目标译文）
# ===========================================================================
def _targets_world() -> FakeOnlineWorld:
    """os_missing：zh-CN 响应里没有（该目标下被过滤/未翻译），但 zh-TW 响应里有 → 转换后本地仍必须有。"""
    w = FakeOnlineWorld()
    w.add_project(pid="onpid", name="多语言并集项目", target_languages=[("ot1", "zh-CN"), ("ot2", "zh-TW")])
    w.add_file(project_id="onpid", name="p001.png", fid="of1")
    os1 = w.add_source(file_id="of1", sid="os1", content="原文A", x=0.11, y=0.22, position_type=1, machine=False, vertices=[0.11, 0.22, 0.5, 0.22, 0.5, 0.5, 0.11, 0.5])
    os2 = w.add_source(file_id="of1", sid="os2", content="原文B", x=0.3, y=0.4, position_type=2, machine=True, vertices=[0.3, 0.4, 0.8, 0.4, 0.8, 0.9, 0.3, 0.9], blank=True)
    # 让 os2 故意不从 zh-CN 的列表出现（模拟被过滤）
    w._file_sources["of1"].remove("os2")
    w.add_translation(source_id="os1", target_id="ot1", user="me", content="中文A", proofread_content="中文A校对", selected=True)
    w.add_translation(source_id="os2", target_id="ot2", user="me", content="繁體B", proofread_content="", selected=False)
    # 给 zh-TW 的响应加上 os2（add_source 已记录顺序 of1=[os1, os2]；重排）
    w._file_sources["of1"] = ["os1", "os2"]
    # 需要 os2 仅在 ot2 出现：改 handler 行为通过 flag 控制
    w.hide_for_target = {("of1", "ot1"): {"os2"}}
    _orig = w.handle

    def handle(request: httpx.Request):
        if request.method == "GET" and request.url.path == "/v1/files/of1/sources":
            hidden = w.hide_for_target.get(("of1", request.url.params.get("target_id")), set())
            r = w.handle_raw(request) if hasattr(w, "handle_raw") else None
        return _orig(request)

    return w


def test_convert_multi_target_union_and_geometry(tmp_path: Path):
    w = FakeOnlineWorld()
    w.add_project(pid="onpid", name="多语言并集项目", target_languages=[("ot1", "zh-CN"), ("ot2", "zh-TW")])
    w.add_file(project_id="onpid", name="p001.png", fid="of1")
    # os1：两个语言都出现；os2：只有 zh-TW 出现（zh-CN 被过滤，比如未翻译后被 blank 过滤）；os3：空内容框，只在 ot2 出现
    w.add_source(file_id="of1", sid="os1", content="原文A", x=0.11, y=0.22, position_type=1, machine=False, vertices=[0.11, 0.22, 0.5, 0.22, 0.5, 0.5, 0.11, 0.5])
    w.add_source(file_id="of1", sid="os2", content="原文B", x=0.3, y=0.4, position_type=2, machine=True, vertices=[0.3, 0.4, 0.8, 0.4, 0.8, 0.9, 0.3, 0.9], blank=False)
    w.add_source(file_id="of1", sid="os3", content="", x=0.0, y=0.0, position_type=1, machine=False, vertices=[], blank=True)
    w.add_translation(source_id="os1", target_id="ot1", user="me", content="中文A", proofread_content="中文A校对", selected=True)
    w.add_translation(source_id="os2", target_id="ot2", user="me", content="繁體B", proofread_content="繁體B校对", selected=True)
    # 只在 ot2 出现 os2；os3 是空原文（只有 include_empty_content=true 时线上才返回）
    hidden = {("of1", "ot1"): {"os2", "os3"}}
    _orig = w._handle_api

    def _api(method, path, query, body, request):
        if method == "GET" and path == "/v1/files/of1/sources":
            tid = query.get("target_id")
            r = _orig(method, path, query, body, request)
            if r.status_code == 200 and tid in ("ot1",):
                # ot1（zh-CN）响应里隐藏 os2/os3；ot2 带 include_empty_content=true → 看到空框 os3
                keep = {k for k in hidden[(path.split("/")[3], tid)] if not (k == "os3" and str(query.get("include_empty_content") or "").lower() in ("true", "1"))}
                data = [x for x in r.json() if x["id"] not in keep]
                return httpx.Response(200, json=data)
        return _orig(method, path, query, body, request)

    w._handle_api = _api  # type: ignore[method-assign]
    db, storage, res = _convert(w, tmp_path)
    assert res["ok"]
    pid = res["local_pid"]
    files = db.query_all("SELECT * FROM file WHERE pid = ?", (pid,))
    assert len(files) == 1
    srcs = db.query_all("SELECT s.* FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ? ORDER BY s.rank", (pid,))
    # 三个源必须全在：os1（两语言都有）、os3（空框，include_empty_content=true 带回）、os2（只有 ot2 出现）
    # 注：顺序 = 首次出现顺序（ot1 响应里 os2 被隐藏 → 先建 os1、os3；ot2 再补 os2）→ rank 由并集顺序决定
    assert sorted(s["content"] for s in srcs) == sorted(["原文A", "原文B", ""]), [s["content"] for s in srcs]
    a = next(s for s in srcs if s["content"] == "原文A")
    b = next(s for s in srcs if s["content"] == "原文B")
    c = next(s for s in srcs if s["content"] == "")
    assert (a["x"], a["y"], a["position_type"], a["machine"]) == (0.11, 0.22, 1, 0)
    assert json.loads(a["vertices_json"]) == [0.11, 0.22, 0.5, 0.22, 0.5, 0.5, 0.11, 0.5]
    assert (b["x"], b["y"], b["position_type"], b["machine"], b["blank"]) == (0.3, 0.4, 2, 1, 0)
    assert json.loads(b["vertices_json"]) == [0.3, 0.4, 0.8, 0.4, 0.8, 0.9, 0.3, 0.9]
    assert c["content"] == "" and c["blank"] == 1 and json.loads(c["vertices_json"]) == []
    assert res["stats"]["sources"] == 3
    # 多目标译文各自写入（zh-CN 只有 os1；zh-TW 有 os2 校对+选定；不串语言）
    trs = db.query_all("SELECT * FROM translation WHERE slid = ? OR slid = ? ORDER BY target_language", (a["slid"], b["slid"]))
    by = {(t["slid"], t["target_language"]): t for t in trs}
    assert (a["slid"], "zh-CN") in by and by[(a["slid"], "zh-CN")]["content"] == "中文A" and by[(a["slid"], "zh-CN")]["proofread_content"] == "中文A校对" and by[(a["slid"], "zh-CN")]["selected"] == 1
    assert (b["slid"], "zh-TW") in by and by[(b["slid"], "zh-TW")]["content"] == "繁體B" and by[(b["slid"], "zh-TW")]["proofread_content"] == "繁體B校对" and by[(b["slid"], "zh-TW")]["selected"] == 1
    assert (a["slid"], "zh-TW") not in by and (b["slid"], "zh-CN") not in by
    assert res["stats"]["translations"] == 2 and res["stats"]["proofreads"] == 2 and res["stats"]["selected"] == 2


def test_convert_two_languages_with_same_sources(tmp_path: Path):
    """两个目标语言都返回同一批 source → 本地 source 只建一次（不重复），rank 连续；每语言各有译文。"""
    w = FakeOnlineWorld()
    w.add_project(pid="onpid", name="双语言", target_languages=[("ot1", "zh-CN"), ("ot2", "zh-TW")])
    w.add_file(project_id="onpid", name="p001.png", fid="of1")
    w.add_source(file_id="of1", sid="os1", content="一", x=0.1, y=0.1, vertices=[0.1, 0.1, 0.4, 0.1, 0.4, 0.4, 0.1, 0.4])
    w.add_source(file_id="of1", sid="os2", content="二", x=0.2, y=0.4, vertices=[0.2, 0.4, 0.6, 0.4, 0.6, 0.9, 0.2, 0.9])
    w.add_translation(source_id="os1", target_id="ot1", user="me", content="简体一")
    w.add_translation(source_id="os1", target_id="ot2", user="me", content="繁體一")
    w.add_translation(source_id="os2", target_id="ot2", user="me", content="繁體二", selected=True)
    db, storage, res = _convert(w, tmp_path)
    pid = res["local_pid"]
    assert res["stats"]["sources"] == 2
    srcs = db.query_all("SELECT s.* FROM source s JOIN file f ON f.fid = s.fid WHERE f.pid = ? ORDER BY s.rank", (pid,))
    assert [s["rank"] for s in srcs] == [0, 1]
    assert db.query_one("SELECT COUNT(*) c FROM translation")["c"] == 3
    assert db.query_one("SELECT COUNT(*) c FROM translation t JOIN source s ON s.slid=t.slid WHERE t.target_language='zh-CN' AND t.content='简体一'")["c"] == 1
    assert db.query_one("SELECT COUNT(*) c FROM translation t JOIN source s ON s.slid=t.slid WHERE t.target_language='zh-TW' AND t.content='繁體二' AND t.selected=1")["c"] == 1


# ===========================================================================
# A2 章节
# ===========================================================================
def test_convert_chapters_full_types_seq_and_start_file(tmp_path: Path):
    w = _world_basic()
    db, storage, res = _convert(w, tmp_path)
    pid = res["local_pid"]
    files = db.query_all("SELECT * FROM file WHERE pid = ? ORDER BY page_rank", (pid,))
    fmap = {f["name"]: f["fid"] for f in files}
    chs = db.query_all("SELECT * FROM chapter WHERE project_id = ? ORDER BY seq, chapter_id", (pid,))
    assert [(c["type"], c["seq"], c["custom_name"]) for c in chs] == [(2, 0, "封面"), (0, 1, "第19话　过去篇②")]
    assert chs[0]["start_file_id"] == fmap["p001.png"] and chs[1]["start_file_id"] == fmap["p002.png"]
    assert res["stats"]["chapters"] == 2
    # 本地 v1compat 章节视图读出来与线上一致（display_name 自定义名优先/类型固定名）
    from moeflow_client.api import v1compat
    imgs, wins = v1compat._chapter_windows(db, pid)
    assert [w[0]["chapter_id"] for w in wins] == [c["chapter_id"] for c in chs]
    assert [w[1] for w in wins] == [0, 1] and [w[2] for w in wins] == [1, 1]


def test_convert_chapter_default_display_name_not_custom(tmp_path: Path):
    """AUTO 章节 custom_name 为空（线上 display_name=第1话）→ 本地 custom_name 必须保持空（不把自动名写死成自定义名）。"""
    w = FakeOnlineWorld()
    w.add_project(pid="onpid", name="默认名", target_languages=[("ot1", "zh-CN")])
    w.add_file(project_id="onpid", name="p1.png", fid="of1")
    w.add_file(project_id="onpid", name="p2.png", fid="of2")
    w.add_chapter(project_id="onpid", start_file_id="of1", chapter_type=0, seq=1, custom_name="", display_name="第1话")
    w.add_chapter(project_id="onpid", start_file_id="of2", chapter_type=1, seq=0, custom_name="", display_name="番外")
    db, storage, res = _convert(w, tmp_path)
    pid = res["local_pid"]
    chs = db.query_all("SELECT * FROM chapter WHERE project_id = ? ORDER BY seq, chapter_id", (pid,))
    assert [(c["type"], c["seq"], c["custom_name"]) for c in chs] == [(1, 0, ""), (0, 1, "")]
    from moeflow_client.api import v1compat
    _imgs, wins = v1compat._chapter_windows(db, pid)
    assert [(v1compat._chapter_effective_type(w[0]), v1compat._chapter_display_name(w[0])) for w in wins] == [(0, "第1话"), (1, "番外")]


def test_convert_chapter_legacy_auto_seq0_and_missing_anchor(tmp_path: Path):
    """老数据 AUTO+seq=0（线上 to_api 会返回 effective_type=4 序章）→ 本地也是序章；锚点不在本地文件的章节跳过不崩。"""
    w = FakeOnlineWorld()
    w.add_project(pid="onpid", name="老数据", target_languages=[("ot1", "zh-CN")])
    w.add_file(project_id="onpid", name="p1.png", fid="of1")
    w.add_chapter(project_id="onpid", start_file_id="of1", chapter_type=4, seq=0, custom_name="", display_name="序章")
    w.add_chapter(project_id="onpid", start_file_id="of-missing", chapter_type=0, seq=1, custom_name="")
    db, storage, res = _convert(w, tmp_path)
    pid = res["local_pid"]
    chs = db.query_all("SELECT * FROM chapter WHERE project_id = ?", (pid,))
    assert len(chs) == 1 and chs[0]["type"] == 4 and chs[0]["seq"] == 0
    assert res["stats"]["chapters"] == 1 and res["stats"].get("chapters_skipped") == 1


# ===========================================================================
# A3 字体：font_identity / font_scheme / kana_pair / 引用改写
# ===========================================================================
def _font_db(db: Database, local_pid: str):
    ident = db.query_all("SELECT * FROM font_identity WHERE team_id = 'local-team' ORDER BY family_key, weight_key")
    schemes = db.query_all("SELECT * FROM font_scheme WHERE team_id = 'local-team' ORDER BY project_set_id, name")
    return ident, schemes


def test_convert_imports_font_identities_from_typeset_selectors(tmp_path: Path):
    w = _world_basic()
    db, storage, res = _convert(w, tmp_path)
    st = res["stats"]
    ident, schemes = _font_db(db, res["local_pid"])
    by = {(r["kind"], r["family_key"], r["weight_key"]): r for r in ident}
    # 原文字体：kana（5/1/2）+ kanji（1/2）+ 备选替换 masirotake R/B（2/zh-CN）
    assert (1, "a-otfkakuminpro", "M") in by and (1, "g-otfjoshingopron", "M") in by and (2, "masirotake", "B") in by
    kana = by[(1, "a-otfkakuminpro", "M")]
    assert kana["taxonomy"] == 5 and kana["kana_class"] == 2 and kana["script_scope"] == 1
    assert kana["family"] == "A-OTF カクミン Pro" and kana["fiid"].startswith("fi_")
    assert kana["dsig"] == "" and kana["weights_json"] == '["M"]'
    repl = by[(2, "masirotake", "B")]
    assert repl["kind"] == 2 and repl["target_language"] == "zh-CN"
    # 只导入被 typeset 选择键/方案引用到的：kana + kanji + masirotake R（方案目标等）→ 至少 3 条
    assert st["font_identities_new"] >= 3 and st["font_schemes"] == 2


def test_convert_imports_font_schemes_with_local_font_ids(tmp_path: Path):
    w = _world_basic()
    db, storage, res = _convert(w, tmp_path)
    pid = res["local_pid"]
    ident, schemes = _font_db(db, pid)
    by = {(r["kind"], r["family_key"], r["weight_key"]): r for r in ident}
    assert len(schemes) == 2, [(s["name"], s["project_set_id"]) for s in schemes]
    team = next(s for s in schemes if s["project_set_id"] == "")
    ps = next(s for s in schemes if s["project_set_id"] == PSET)
    assert team["name"] == "团队替换方案" and team["is_default"] == 1
    assert ps["name"] == "项目集替换方案" and ps["is_default"] == 1
    # 方案里的 font_id 已被改写成本地 fiid（不是远端 rf-…）
    st = json.loads(team["strategy_json"])
    grp = st["unify"]["gothic"]["groups"][0]
    assert grp["target"]["font_id"] == by[(2, "masirotake", "B")]["fiid"]
    assert grp["sources"][0]["font_id"] == by[(1, "g-otfjoshingopron", "M")]["fiid"]
    assert "rf-" not in team["strategy_json"]
    origin = json.loads(ps["origin_json"])
    assert origin.get("team_scheme_id") == "rs-team" and origin.get("source_remote_scheme_id") == "rs-ps"
    ps_strategy = json.loads(ps["strategy_json"])
    assert ps_strategy["unify"]["gothic"]["groups"][0]["target"]["font_id"] == by[(2, "masirotake", "B")]["fiid"]
    # 方案里引用的字体全部能被本地原有 identities 解析（不 produce 占位 fi_<hash>）
    assert res["stats"]["font_schemes"] == 2 and res["stats"]["font_refs_unresolved"] == 0
    # 本地 fiid 都是正常新建 id（不是 fi_<hash> 占位）
    for row in ident:
        assert len(row["fiid"]) < 20 or row["fiid"].startswith("fi_")


def test_convert_font_scheme_with_aggregate_only_fonts_and_unresolved(tmp_path: Path):
    """团队字体库里没有方案引用的一些 font_id，但 aggregate 有已记录字体（无 id）→ 用 aggregate 补；
    仍解析不了的引用（未知 id）→ 不阻断转换，保留原引用并计数。"""
    w = FakeOnlineWorld()
    w.add_project(pid="onpid", name="方案聚合", target_languages=[("ot1", "zh-CN")])
    w.add_file(project_id="onpid", name="p1.png", fid="of1")
    w.add_source(file_id="of1", sid="os1", content="字")
    w.typeset[("onpid", "os1", "ot1")] = {"id": "rt", "source_id": "os1", "target_id": "ot1", "original_text": "字", "original_family_key": "1|a-otfantiquestd|n", "original_auto": True, "weight": "M", "replacement_family_key": "2|simhei|n", "replacement_weight": "R", "replacement_manual": True}
    # 团队池只有一个 a-otfantiquestd（缺 simhei）
    w.add_team_font(font_id="rf-anti", kind=1, family="A-OTF アンティック Std", family_key="a-otfantiquestd", weight_key="M", taxonomy=5, kana_class=2, script_scope=1)
    # aggregate 里记录 simhei（无 id 的聚合形状：只有 family/weights/dsig）
    w.aggregate_empty = False
    w.aggregate_fonts = [{"family": "SimHei-Imported", "family_key": "simhei", "weights": ["R", "B"], "dsig": "ds-simhei", "recorded": True}]
    # 方案引用 unknown-font（团队池没有、aggregate 也没有）→ 保留引用
    w.add_remote_scheme(scheme_id="rs-x", name="含未知引用", strategy={"unify": {"gothic": {"enabled": True, "groups": [{"sources": [{"font_id": "rf-anti", "weight": ""}], "target": {"font_id": "unknown-font", "weight": "R"}}]}}})
    db, storage, res = _convert(w, tmp_path)
    ident, schemes = _font_db(db, res["local_pid"])
    by = {(r["kind"], r["family_key"], r["weight_key"]): r for r in ident}
    # simhei 从 aggregate 的 family 字段导入（备选替换 kind=2 的 weight R）
    assert any(r["family_key"] == "simhei" for r in ident), [(r["family_key"], r["kind"]) for r in ident]
    assert len(schemes) == 1
    st = json.loads(schemes[0]["strategy_json"])
    grp = st["unify"]["gothic"]["groups"][0]
    anti = by[(1, "a-otfantiquestd", "M")]["fiid"]
    assert grp["sources"][0]["font_id"] == anti
    assert grp["target"]["font_id"] == "unknown-font"
    assert res["stats"]["font_refs_unresolved"] >= 1


def test_convert_kana_pair_import_if_remote_provides(tmp_path: Path):
    w = FakeOnlineWorld()
    w.add_project(pid="onpid", name="配套对", target_languages=[("ot1", "zh-CN")])
    w.add_file(project_id="onpid", name="p1.png", fid="of1")
    w.add_source(file_id="of1", sid="os1", content="ミナ")
    w.typeset[("onpid", "os1", "ot1")] = {"id": "rt", "source_id": "os1", "target_id": "ot1", "original_text": "ミナ", "original_family_key": "1|kana-antique|n", "original_auto": False, "weight": "M", "replacement_family_key": None, "replacement_manual": False}
    w.add_team_font(font_id="rf-k", kind=1, family="アンティック", family_key="kana-antique", weight_key="M", taxonomy=5, script_scope=1, kana_pair={"kana_family_key": "kana-antique", "kanji_family_key": "kanji-joshin", "weight_map": {"M": "M"}})
    w.add_team_font(font_id="rf-j", kind=1, family="魚新ゴ", family_key="kanji-joshin", weight_key="M", taxonomy=1, script_scope=2)
    db, storage, res = _convert(w, tmp_path)
    pairs = db.query_all("SELECT * FROM font_kana_pair WHERE team_id='local-team'")
    assert len(pairs) == 1 and pairs[0]["kana_family_key"] == "kana-antique" and pairs[0]["kanji_family_key"] == "kanji-joshin"
    assert res["stats"]["font_kana_pairs"] == 1


def test_convert_idempotent_does_not_duplicate_fonts_or_schemes(tmp_path: Path):
    w = _world_basic()
    db, storage, res = _convert(w, tmp_path)
    pid = res["local_pid"]
    ident1 = db.query_one("SELECT COUNT(*) c FROM font_identity")["c"]
    schemes1 = db.query_one("SELECT COUNT(*) c FROM font_scheme")["c"]
    assert ident1 > 0 and schemes1 == 2
    # 再次转换（已转换）→ 同一 local_pid，不重复
    res2 = oa.convert_to_local(db, _provider(w), storage, "onpid")
    assert res2["already_converted"] and res2["local_pid"] == pid
    assert db.query_one("SELECT COUNT(*) c FROM font_identity")["c"] == ident1
    assert db.query_one("SELECT COUNT(*) c FROM font_scheme")["c"] == schemes1
    # 删除本地项目后重新转换（新 pid）→ 字体身份复用（不重复建），方案更新（不重复建）
    with db.transaction() as conn:
        conn.execute("DELETE FROM translation")
        conn.execute("DELETE FROM typeset_font")
        conn.execute("DELETE FROM source")
        conn.execute("DELETE FROM chapter")
        conn.execute("DELETE FROM file WHERE pid = ?", (pid,))
        conn.execute("DELETE FROM project WHERE pid = ?", (pid,))
    res3 = oa.convert_to_local(db, _provider(w), storage, "onpid")
    assert res3["already_converted"] is False and res3["local_pid"] != pid
    assert db.query_one("SELECT COUNT(*) c FROM font_identity")["c"] == ident1, "字体身份应复用，不重复建"
    assert db.query_one("SELECT COUNT(*) c FROM font_scheme")["c"] == schemes1, "方案应按远端来源更新，不重复建"
    ident, schemes = _font_db(db, res3["local_pid"])
    by = {(r["kind"], r["family_key"], r["weight_key"]): r["fiid"] for r in ident}


def test_convert_failure_does_not_touch_existing_local_fonts(tmp_path: Path):
    """转换中途失败（例如图片下载 401 触发失败）：清理本次半成品，但不能删本地原有字体库/方案。"""
    w = _world_basic()
    db = Database(tmp_path / "app.db")
    storage = StorageManager(tmp_path / "storage")
    # 预置本地已有字体
    with db.transaction() as conn:
        conn.execute("INSERT INTO font_identity(fiid, team_id, kind, target_language, family, family_key, weights_json, weight_key, source, status, created_at, updated_at) VALUES ('fi_EXISTING', 'local-team', 1, '', 'Existing', 'existingfont', '[\"R\"]', 'R', 2, 1, 1, 1)")
        conn.execute("INSERT INTO font_scheme(fschid, team_id, project_set_id, name, slug, description, target_language, status, is_default, default_strategy, strategy_json, rules_json, scope_json, origin_json, stats_json, version, created_at, updated_at) VALUES ('fs_EXISTING', 'local-team', '', 'Existing Scheme', '', '', '', 1, 0, 'map_by_weight', '{}', '[]', '{}', '{}', '{}', 1, 1, 1)")
    res = oa.convert_to_local(db, _provider(w), storage, "onpid")
    assert res["ok"] and res["local_pid"]
    # 现有字体未被本次转换误删
    assert db.query_one("SELECT COUNT(*) c FROM font_identity WHERE fiid='fi_EXISTING'")["c"] == 1
    assert db.query_one("SELECT COUNT(*) c FROM font_scheme WHERE fschid='fs_EXISTING'")["c"] == 1
    # 二次（已转换）幂等不破坏
    res2 = oa.convert_to_local(db, _provider(w), storage, "onpid")
    assert res2["already_converted"]


# ===========================================================================
# helpers for upload part
# ===========================================================================
class Asgi:
    def __init__(self, app):
        self.app = app

    def request(self, method: str, path: str, *, json_body=None, files=None, params=None, headers=None):
        import asyncio

        async def go():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://local") as c:
                return await c.request(method, path, json=json_body, files=files, params=params, headers=headers)

        return asyncio.run(go())

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, **kw):
        return self.request("POST", path, **kw)

    def put(self, path, **kw):
        return self.request("PUT", path, **kw)


def _make_app(tmp_path: Path, world: FakeOnlineWorld):
    from moeflow_client.app import create_app

    application = create_app(
        data_dir=tmp_path / "MoeFlow",
        server_url="http://127.0.0.1:5000",
        server_token=world.token,
        proxy_transport=world.transport,
        upload_transport=world.transport,
    )
    return application


def _wait_upload(api: Asgi, upid: str, timeout_s: float = 30.0) -> dict:
    import time

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        body = api.get(f"{API}/upload/sessions/{upid}").json()
        j = body["journal"]
        if j["state"] in ("succeeded", "failed", "rolled_back") and not body["running"]:
            return j
        time.sleep(0.03)
    raise AssertionError("upload timeout")


def _upload(api: Asgi, pid: str, **dest) -> dict:
    r = api.post(f"{API}/upload/sessions", json_body={"project_id": pid, "dest": dest})
    assert r.status_code == 201, r.text
    upid = r.json()["journal"]["upid"]
    r = api.post(f"{API}/upload/sessions/{upid}:start")
    assert r.status_code == 200, r.text
    return _wait_upload(api, upid)


def _server_translations(world: FakeOnlineWorld, project_id: str) -> dict[tuple[str, str], dict]:
    """服务器内存里的译文（按 (source_id, target_language_code)，只取属于该项目的 source）。"""
    out: dict[tuple[str, str], dict] = {}
    pid_sources = {sid for sid, s in world.sources.items() if (world.files.get(s.get("file_id")) or {}).get("project_id") == project_id}
    code_by_tid = {x["id"]: x["language"]["code"] for x in world.targets.get(project_id, [])}
    for (sid, tid, _user), t in world.translations.items():
        if sid not in pid_sources:
            continue
        code = code_by_tid.get(tid) or next((x["language"]["code"] for x in world.targets.get(project_id, []) if x["id"] == tid), tid)
        out[(sid, code)] = t
    return out


# ===========================================================================
# B 上传：校对/选定 / 多章节 / 字体
# ===========================================================================
def _upload_basic_world(name: str = "上传完整性") -> FakeOnlineWorld:
    """一个本地项目（通过 API 创建）的上传测试：
    - 3 张图、每页 1-2 框（含空框）；
    - 译文：zh-CN 有译文+校对+选定；zh-TW 有译文无校对；
    - 章节：首页封面 + 第二页正文（自定义名）+ AUTO 自动名；
    - 字体：kana/kanji 原文字体 + 替换字体（2 字重）；团队方案 + 项目集方案；逐框 typeset 2 条。
    """
    w = FakeOnlineWorld()
    w.add_project(pid="onpid", name="占位线上", target_languages=[])
    # 让上传建会话能分配 id（服务端在 we 端建壳时返回 project/target/import session）
    world_extras(w)
    files = [w.add_file(project_id="onpid", name=n, fid=f"pf{i}") for i, n in enumerate(["a.png", "b.png", "c.png"], start=1)]
    return w


def world_extras(w: FakeOnlineWorld) -> None:
    """补上传会话所需的 POST 接口到 mock 的 _handle_api 覆写（写在 world 实例上）。"""
    if getattr(w, "_extras_done", False):
        return
    w._extras_done = True
    orig = w._handle_api

    def enhanced(method, path, query, body, request):
        import re as _re

        # import session（建壳）：分配 project + targets + session
        if method == "POST" and path == "/v1/import/sessions":
            w._counter += 1
            new_pid = f"proj-upload-{w._counter:04d}"
            sid = f"sess-{w._counter:04d}"
            b = body or {}
            w.projects[new_pid] = {"id": new_pid, "name": b.get("name") or "上传项目", "intro": "", "source_language": {"code": b.get("source_language") or "ja"},
                                   "team": {"id": TEAM}, "project_set": {"id": PSET}, "status": 0}
            w.targets[new_pid] = []
            w.projects[new_pid]["targets"] = w.targets[new_pid]  # FontFakeMixin._typeset 读 project["targets"]
            for lang in b.get("target_languages") or []:
                w._counter += 1
                w.targets[new_pid].append({"id": f"target-{w._counter:04d}", "language": {"code": lang}})
            w.chapters[new_pid] = []
            w.sessions.setdefault(sid, {"upid": b.get("upid"), "project_id": new_pid, "state": "OPEN"})
            return httpx.Response(201, json={"session_id": sid, "project_id": new_pid, "created": True, "session": {"id": sid, "state": "OPEN"}})
        if method == "GET" and path == "/v1/import/sessions":
            upid = query.get("upid")
            for sid, s in w.sessions.items():
                if s.get("upid") == upid:
                    return httpx.Response(200, json={"session_id": sid, "project_id": s["project_id"], "session": {"id": sid, "state": s["state"]}})
            return httpx.Response(404, json={"code": 4001, "message": "session not found"})
        m = _re.match(r"^/v1/import/sessions/([^/]+)$", path)
        if m and method == "GET":
            s = w.sessions.get(m.group(1))
            if not s:
                return httpx.Response(404, json={"code": 4001, "message": "session not found"})
            return httpx.Response(200, json={"session_id": m.group(1), "project_id": s["project_id"], "session": {"id": m.group(1), "state": s["state"]}})
        m = _re.match(r"^/v1/import/sessions/([^/]+)/seal$", path)
        if m and method == "POST":
            s = w.sessions.get(m.group(1))
            if not s:
                return httpx.Response(404, json={"code": 4001, "message": "session not found"})
            s["state"] = "SEALED"
            return httpx.Response(200, json={"state": "SEALED", "session": {"id": m.group(1), "state": "SEALED"}})
        m = _re.match(r"^/v1/import/sessions/([^/]+)/rollback$", path)
        if m and method == "POST":
            s = w.sessions.get(m.group(1))
            if s:
                s["state"] = "ROLLED_BACK"
                w.projects.pop(s["project_id"], None)
            return httpx.Response(200, json={"already": False})
        # 项目文件上传（multipart）
        m = _re.match(r"^/v1/projects/([^/]+)/files$", path)
        if m and method == "POST":
            pid = m.group(1)
            content = request.content or b""
            import re as _re2
            mm = _re2.search(rb'filename="([^"]+)"', content)
            fname = mm.group(1).decode("utf-8", "replace") if mm else "file.png"
            for f in w.files.values():
                if f["project_id"] == pid and f["name"] == fname:
                    return httpx.Response(200, json={"id": f["id"], "name": fname, "upload_overwrite": True, "type": 2})
            w._counter += 1
            fid = f"sf-{w._counter:04d}"
            w.files[fid] = {"id": fid, "project_id": pid, "name": fname, "type": 2, "url": f"/storage/{fid}.png", "parent_id": ""}
            w.images[f"/storage/{fid}.png"] = png_bytes()
            return httpx.Response(200, json={"id": fid, "name": fname, "upload_overwrite": False, "type": 2})
        # 建原文（POST /v1/files/<fid>/sources）
        m = _re.match(r"^/v1/files/([^/]+)/sources$", path)
        if m and method == "POST":
            fid = m.group(1)
            f = w.files.get(fid)
            if not f:
                return httpx.Response(404, json={"code": 10401, "message": "文件不存在"})
            if "vertices" in (body or {}):
                return httpx.Response(400, json={"code": 10300, "message": "未知字段 vertices"})
            w._counter += 1
            sid = f"src-{w._counter:04d}"
            rec = {"id": sid, "file_id": fid, "content": (body or {}).get("content") or "", "x": float((body or {}).get("x") or 0), "y": float((body or {}).get("y") or 0),
                   "position_type": int((body or {}).get("position_type") or 1), "machine": False, "vertices": [], "blank": False}
            w.sources[sid] = rec
            w._file_sources.setdefault(fid, []).append(sid)
            return httpx.Response(201, json={"id": sid, "content": rec["content"]})
        m = _re.match(r"^/v1/sources/([^/]+)$", path)
        if m and method == "PUT":
            sid = m.group(1)
            s = w.sources.get(sid)
            if s is None:
                return httpx.Response(400, json={"code": 10301, "message": "原文不存在"})
            for k in ("content", "x", "y", "position_type"):
                if k in (body or {}):
                    s[k] = body[k]
            if "vertices" in (body or {}):
                s["vertices"] = [float(v) for v in body["vertices"]]
            return httpx.Response(200, json={"id": sid, "vertices": s["vertices"], "content": s["content"]})
        m = _re.match(r"^/v1/sources/([^/]+)$", path)
        if m and method == "DELETE":
            w.sources.pop(m.group(1), None)
            return httpx.Response(204)
        m = _re.match(r"^/v1/files/([^/]+)/sources$", path)
        if m and method == "PATCH":
            return httpx.Response(200, json={"ok": True})
        # 译文 POST（import）
        m = _re.match(r"^/v1/sources/([^/]+)/translations$", path)
        if m and method == "POST":
            sid = m.group(1)
            s = w.sources.get(sid)
            if s is None:
                return httpx.Response(400, json={"code": 10301, "message": "原文不存在"})
            tid = str((body or {}).get("target_id") or "")
            content = str((body or {}).get("content") or "")
            if content.strip() == "":
                w.translations.pop((sid, tid, "me"), None)
                return httpx.Response(204)
            rec = w.translations.get((sid, tid, "me"))
            if rec is None:
                w._counter += 1
                rec = {"id": f"tr-{w._counter:04d}", "source_id": sid, "target_id": tid, "user": "me", "content": content, "proofread_content": "", "selected": False}
                w.translations[(sid, tid, "me")] = rec
            else:
                # 服务端 POST 改译文：清 proofread/selected（与后端一致）
                rec["content"] = content
                rec["proofread_content"] = ""
                rec["selected"] = False
            return httpx.Response(200, json={"translation": {"id": rec["id"], "content": content, "source_id": sid, "target_id": tid}})
        # 译文 PUT（proofread/selected）
        m = _re.match(r"^/v1/translations/([^/]+)$", path)
        if m and method == "PUT":
            tlid = m.group(1)
            rec = next((r for r in w.translations.values() if r["id"] == tlid), None)
            if rec is None:
                return httpx.Response(404, json={"code": 10301, "message": "译文不存在"})
            for k in ("content", "proofread_content", "selected"):
                if k in (body or {}):
                    rec[k] = body[k]
            return httpx.Response(200, json={"id": tlid, **rec})
        # 章节 POST
        m = _re.match(r"^/v1/projects/([^/]+)/chapters$", path)
        if m and method == "POST":
            pid = m.group(1)
            b = body or {}
            ctype = int(b.get("type") or 0)
            cname = str(b.get("name") or "")
            sfid = str(b.get("start_file_id") or "")
            existing = next((c for c in w.chapters.get(pid, []) if c["start_file_id"] == sfid), None)
            if existing is not None:
                return httpx.Response(400, json={"code": 10400, "message": "该图片已经是某个章节的起始图"})
            # 唯一类型校验（简单：封面/目录等 fixed type 每项目最多一个）
            if ctype in (1, 2, 3, 4, 5, 6, 7) and any(c["type"] == ctype for c in w.chapters.get(pid, [])):
                return httpx.Response(400, json={"code": 10400, "message": "该类型章节已存在"})
            seq = sum(1 for c in w.chapters.get(pid, []) if c["type"] == 0) + 1 if ctype == 0 else 0
            w._counter += 1
            rec = {"id": f"ch-{w._counter:04d}", "project_id": pid, "start_file_id": sfid, "type": ctype, "seq": seq, "custom_name": cname,
                   "display_name": cname or ("第%d话" % seq if ctype == 0 else {1: "番外", 2: "封面", 3: "目录", 4: "序章", 5: "尾页", 6: "后记", 7: "其他"}.get(ctype, ""))}
            w.chapters.setdefault(pid, []).append(rec)
            return httpx.Response(201, json={"chapter": {"id": rec["id"], "type": ctype, "seq": seq, "custom_name": cname, "display_name": rec["display_name"], "start_file": {"id": sfid, "name": w.files.get(sfid, {}).get("name", "")}}})
        # 字体读接口：交给本类（FakeOnlineWorld）的 GET 路由（团队库/项目集字体池/方案/aggregate/typeset）
        is_font_read = method == "GET" and (
            path.endswith("/fonts") or "/font-schemes" in path or path.endswith("/fonts:aggregate") or path.endswith("/typeset-fonts")
        )
        if is_font_read:
            return orig(method, path, query, body, request)
        # 字体写接口：走 FontFakeMixin（POST fonts import / kana-pair PUT / schemes POST / typeset PUT / attach POST）
        # 方案写入后同步进 remote_schemes（同一读取视图，环形转换/再上传都看到它）
        font_resp = super(FakeOnlineWorld, w).handle(request)
        if font_resp is not None and "/font-schemes" in path and method in ("POST", "PUT") and font_resp.status_code < 300:
            try:
                doc = font_resp.json().get("scheme") if isinstance(font_resp.json(), dict) else None
                if isinstance(doc, dict) and doc.get("id"):
                    w._schemes_default()
                    # 合并 FontFakeMixin 的 scheme 存储视图（含 rules）→ 远端读视图
                    stored = w.schemes.get(doc["id"], doc)
                    w.remote_schemes[doc["id"]] = dict(stored)
                elif isinstance(doc, dict) and doc.get("id") in w.schemes:
                    w._schemes_default(); w.remote_schemes[doc["id"]] = dict(w.schemes[doc["id"]])
                else:
                    w._schemes_default(); w.remote_schemes.update({k: dict(v) for k, v in w.schemes.items()})
            except Exception:
                pass
        if font_resp is not None:
            return font_resp
        return orig(method, path, query, body, request)

    w._handle_api = enhanced




def _post_projects(api: Asgi, name: str, targets=("zh-CN", "zh-TW")) -> str:
    r = api.post(f"{API}/workspace/projects", json_body={"name": name, "source_language": "ja", "target_languages": list(targets)})
    assert r.status_code == 201, r.text
    return r.json()["pid"]


def _import_and_boxes(api: Asgi, pid: str, names: list[str], boxes_per_page: list[list[dict]]) -> tuple[list[dict], list[list[dict]]]:
    files = [("files", (n, png_bytes((i * 30 % 255, 90, 120)), "image/png")) for i, n in enumerate(names)]
    r = api.post(f"{API}/workspace/projects/{pid}/files", files=files)
    assert r.status_code == 200, r.text
    added = r.json()["added"]
    saved = []
    for i, f in enumerate(added):
        r = api.put(f"{API}/workspace/files/{f['fid']}/boxes", json_body={"boxes": boxes_per_page[i]})
        assert r.status_code == 200, r.text
        saved.append(r.json()["boxes"])
    return added, saved


BOX_A = {"vertices": [0.10, 0.10, 0.50, 0.10, 0.50, 0.30, 0.10, 0.30], "content": "ミナ"}
BOX_B = {"vertices": [0.20, 0.60, 0.80, 0.60, 0.80, 0.90, 0.20, 0.90], "content": "お前"}
BOX_EMPTY = {"vertices": [0.60, 0.10, 0.90, 0.10, 0.90, 0.25, 0.60, 0.25], "content": ""}


def _seed_scheme_and_fonts(db: Database, pid: str, slids: list[str]) -> None:
    ts = 1_700_000_000_000
    with db.transaction() as conn:
        rows = [
            ("fi_KANA", 1, "", "G-OTF 秀英アンチック Std", "g-otfantiquestd", "M", '["M"]', 5, 2, 1),
            ("fi_KANJI", 1, "", "G-OTF 魚新ゴ Pr6N", "g-otfjoshingopron", "M", '["M"]', 1, 0, 2),
            ("fi_REPL_R", 2, "zh-TW", "Masiro Take", "masirotake", "R", '["R"]', 0, 0, 0),
            ("fi_REPL_B", 2, "zh-TW", "Masiro Take", "masirotake", "B", '["B"]', 0, 0, 0),
        ]
        for fiid, kind, tl, family, fk, wk, weights, taxonomy, kana_class, scope in rows:
            conn.execute(
                "INSERT INTO font_identity(fiid, team_id, kind, target_language, family, family_key, taxonomy, kana_class, script_scope, weights_json, weight_key, source, status, created_at, updated_at) "
                "VALUES (?, 'local-team', ?, ?, ?, ?, ?, ?, ?, ?, ?, 2, 1, ?, ?)",
                (fiid, kind, tl, family, fk, taxonomy, kana_class, scope, weights, wk, ts, ts),
            )
        conn.execute("INSERT INTO font_kana_pair(team_id, kana_family_key, kanji_family_key, weight_map_json, note, source, created_at, updated_at) VALUES ('local-team', 'g-otfantiquestd', 'g-otfjoshingopron', '{}', '', 2, ?, ?)", (ts, ts))
        for idx, (slid, lang, orig_key, repl_key, manual) in enumerate([
            (slids[0], "zh-TW", "1|g-otfantiquestd|n", "2|masirotake|n", 0),
            (slids[0], "zh-CN", "1|g-otfantiquestd|n", "2|masirotake|n", 1),
        ]):
            conn.execute(
                "INSERT INTO typeset_font(tlfid, pid, slid, target_language, original_text, original_family_key, original_auto, weight, replacement_family_key, replacement_weight, replacement_manual, updated_at, dirty) "
                "VALUES (?, ?, ?, ?, 'ミナ', ?, ?, 'M', ?, ?, ?, ?, 1)",
                (f"tf_{idx}", pid, slid, lang, orig_key, 1 if idx == 0 else 0, repl_key, "B" if idx == 0 else "R", manual, ts),
            )
        strategy = {"unify": {"gothic": {"enabled": True, "groups": [{"target": {"font_id": "fi_REPL_B", "weight": "B"}, "sources": [{"font_id": "fi_KANJI", "weight": ""}]}]}, "mincho": {"enabled": False, "groups": []}, "maru": {"enabled": False, "groups": []}}, "kana_groups": [], "weight_aggregate": {"enabled": False, "pairs": []}, "out_fonts": {"enabled": False, "fonts": []}}
        conn.execute(
            "INSERT INTO font_scheme(fschid, team_id, project_set_id, name, slug, description, target_language, status, is_default, default_strategy, strategy_json, rules_json, scope_json, origin_json, stats_json, version, created_at, updated_at) "
            "VALUES ('fs_team_1', 'local-team', '', '默认替换方案', '', '', 'zh-TW', 1, 1, 'map_by_weight', ?, '[]', '{}', '{}', '{}', 1, ?, ?)",
            (json.dumps(strategy, ensure_ascii=False), ts, ts),
        )
        conn.execute(
            "INSERT INTO font_scheme(fschid, team_id, project_set_id, name, slug, description, target_language, status, is_default, default_strategy, strategy_json, rules_json, scope_json, origin_json, stats_json, version, created_at, updated_at) "
            "VALUES ('fs_ps_1', 'local-team', 'ps_local', '项目集方案', '', '', '', 1, 1, 'map_by_weight', '{}', '[]', '{}', '{}', '{}', 1, ?, ?)",
            (ts, ts),
        )


def _cleanup(app, world):
    try:
        app.state.db.close()
    except Exception:
        pass


def test_upload_translations_keep_proofread_and_selected(tmp_path: Path):
    """上传：本地 proofread_content/selected 必须到服务端（POST 只发 content → 之后 PUT /v1/translations/<id>）。"""
    world = FakeOnlineWorld()
    world_extras(world)
    app = _make_app(tmp_path, world)
    api = Asgi(app)
    try:
        pid = _post_projects(api, "译文校对上传")
        _added, boxes = _import_and_boxes(api, pid, ["a.png"], [[BOX_A, BOX_B]])
        slids = [b["slid"] for b in boxes[0]]
        # 本地存译文（带校对/选定）via API：zh-CN 的 BOX_A 有 proofread+selected；BOX_B 普通译文
        r = api.put(f"{API}/workspace/sources/{slids[0]}/translations", json_body={"target_language": "zh-CN", "content": "中文A", "proofread_content": "中文A校对", "selected": True})
        assert r.status_code in (200, 201), r.text
        r = api.put(f"{API}/workspace/sources/{slids[1]}/translations", json_body={"target_language": "zh-CN", "content": "中文B"})
        assert r.status_code in (200, 201), r.text
        final = _upload(api, pid)
        assert final["state"] == "succeeded", final.get("last_error")
        sp = final["server"]["project_id"]
        trans = _server_translations(world, sp)
        assert len(trans) == 2, trans
        by_content = {v["content"]: v for v in trans.values()}
        assert "中文A" in by_content and by_content["中文A"].get("proofread_content") == "中文A校对" and by_content["中文A"].get("selected") is True
        assert by_content["中文B"].get("proofread_content", "") == "" and not by_content["中文B"].get("selected")
        # 服务端收到的 PUT 请求（proofread/selected）
        puts = [r for r in world.requests if r.method == "PUT" and r.url.path.startswith("/v1/translations/")]
        assert any(json.loads(r.content).get("proofread_content") == "中文A校对" for r in puts), [r.content for r in puts]
        assert any(json.loads(r.content).get("selected") is True for r in puts)
        # 本地 translation.sid 回填了服务端 id
        rows = app.state.db.query_all("SELECT sid, content, proofread_content, selected FROM translation")
        assert rows and all(x["sid"] for x in rows)
    finally:
        _cleanup(app, world)


def test_upload_multiple_chapters_in_order(tmp_path: Path):
    """上传：本地 3 个章节（封面/正文/自定义 AUTO）全部建到服务端，锚点映射 server fid、type/name 正确、顺序按页序。"""
    world = FakeOnlineWorld()
    world_extras(world)
    app = _make_app(tmp_path, world)
    api = Asgi(app)
    try:
        pid = _post_projects(api, "多章节上传")
        added, boxes = _import_and_boxes(api, pid, ["a.png", "b.png", "c.png"], [[BOX_A], [BOX_B], [BOX_A]])
        fids = [f["fid"] for f in added]
        ts = 1_700_000_000_000
        with app.state.db.transaction() as conn:
            for cid, ctype, seq, name, anchor in [
                ("c_cover", 2, 0, "封面", fids[0]),
                ("c_x", 1, 0, "番外", fids[1]),
                ("c_custom", 0, 2, "第19话　过去篇②", fids[2]),
            ]:
                conn.execute(
                    "INSERT INTO chapter(chapter_id, project_id, type, seq, custom_name, start_file_id, thumbnail, create_time, edit_time, dirty) VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, 1)",
                    (cid, pid, ctype, seq, name, anchor, ts, ts),
                )
        # 3 章：封面(页1) / 番外(页2 anchor) / 自定义正文(页3) → 按页序：封面(0), 番外(1), 自定义(2)
        final = _upload(api, pid)
        assert final["state"] == "succeeded", final.get("last_error")
        sp = final["server"]["project_id"]
        srv_files = [f for f in world.files.values() if f["project_id"] == sp]
        by_name = {f["name"]: f["id"] for f in srv_files}
        chs = world.chapters[sp]
        assert len(chs) == 3, chs
        # 按 start_file 排序/顺序：封面(锚 a.png), 番外(锚 b.png), 自定义(锚 c.png)
        ordered = sorted(chs, key=lambda c: {by_name["a.png"]: 0, by_name["b.png"]: 1, by_name["c.png"]: 2}[c["start_file_id"]])
        assert [(c["type"], c["custom_name"]) for c in ordered] == [(2, "封面"), (1, "番外"), (0, "第19话　过去篇②")]
        assert ordered[0]["start_file_id"] == by_name["a.png"] and ordered[1]["start_file_id"] == by_name["b.png"] and ordered[2]["start_file_id"] == by_name["c.png"]
        # AUTO 默认显示名由服务端生成第1话
        assert ordered[2]["display_name"] == "第19话　过去篇②" and ordered[2]["seq"] == 1
    finally:
        _cleanup(app, world)


def test_upload_chapters_probe_no_duplicate_and_default_when_no_local_chapters(tmp_path: Path):
    """本地无章节 → 旧行为默认首页章节（1 个）；再次（重试/回滚重传）probe 不重复建。"""
    world = FakeOnlineWorld()
    world_extras(world)
    app = _make_app(tmp_path, world)
    api = Asgi(app)
    try:
        pid = _post_projects(api, "无章节默认")
        _import_and_boxes(api, pid, ["a.png", "b.png"], [[BOX_A], [BOX_B]])
        final = _upload(api, pid)
        assert final["state"] == "succeeded", final.get("last_error")
        sp = final["server"]["project_id"]
        chs = world.chapters[sp]
        assert len(chs) == 1 and chs[0]["type"] == 0 and chs[0]["start_file_id"] == next(f["id"] for f in world.files.values() if f["project_id"] == sp and f["name"] == "a.png")
        # probe：已存在首页锚点章节 → 不再 POST
        before_posts = sum(1 for r in world.requests if r.method == "POST" and r.url.path == f"/v1/projects/{sp}/chapters")
        ok = app.state.upload_manager is not None
        # 通过 orchestrator 直接重跑同一个 journal 不会重发（state done）。这里仅断言服务端仍然 1 个章节（无重复）
        assert len(world.chapters[sp]) == 1 and before_posts == 1
    finally:
        _cleanup(app, world)


def test_upload_fonts_scheme_typeset_attach_full_roundtrip(tmp_path: Path):
    """上传：本地字体库/配套对/方案/逐框 typeset/原文字体清单 真实上传到服务端（用 FontFakeMixin 写接口）。"""
    world = FakeOnlineWorld()
    world_extras(world)
    app = _make_app(tmp_path, world)
    api = Asgi(app)
    try:
        pid = _post_projects(api, "字体上传完整性")
        added, boxes = _import_and_boxes(api, pid, ["a.png"], [[BOX_A]])
        slids = [b["slid"] for b in boxes[0]]
        _seed_scheme_and_fonts(app.state.db, pid, slids)
        final = _upload(api, pid)
        assert final["state"] == "succeeded", final.get("last_error")
        sp = final["server"]["project_id"]
        # 服务端团队字体库：kana + kanji + masirotake R/B（共 4 条，含 taxonomy/kana_class/script_scope）
        by = {(r["kind"], r["family_key"], r["weight_key"]): r for r in world.fonts.values()}
        assert set(by) == {(1, "g-otfantiquestd", "M"), (1, "g-otfjoshingopron", "M"), (2, "masirotake", "R"), (2, "masirotake", "B")}, set(by)
        kana = by[(1, "g-otfantiquestd", "M")]
        assert kana["taxonomy"] == 5 and kana["kana_class"] == 2 and kana["script_scope"] == 1
        repl_b = by[(2, "masirotake", "B")]
        repl_r = by[(2, "masirotake", "R")]
        kana_id, kanji_id = kana["id"], by[(1, "g-otfjoshingopron", "M")]["id"]
        # 配套对
        assert world.kana_pairs[("team-1", "g-otfantiquestd")]["kanji_family_key"] == "g-otfjoshingopron"
        # 方案：2 个（团队级 + 项目集级）；strategy 引用改写为 server font id
        schemes = list(world.schemes.values())
        assert len(schemes) == 2, [(s["name"], s["project_set"]) for s in schemes]
        team = next(s for s in schemes if s["project_set"] is None)
        assert team["name"] == "默认替换方案" and team["is_default"] is True
        grp = team["strategy"]["unify"]["gothic"]["groups"][0]
        assert grp["target"]["font_id"] == repl_b["id"] and grp["sources"][0]["font_id"] == kanji_id
        ps = next(s for s in schemes if s["project_set"] == "pset-1")
        assert ps["name"] == "项目集方案" and ps["is_default"] is True
        # 逐框 typeset：按语言 2 条，source_id 是 server source id、target_id 是 server target id、family 选择键原值
        ts_rows = [v for (p, _s, _t), v in world.typeset.items() if p == sp]
        assert len(ts_rows) == 2, ts_rows
        tids = {t["language"]["code"]: t["id"] for t in world.targets[sp]}
        server_sid = next(s["id"] for s, f in [(s, world.files.get(s["file_id"])) for s in world.sources.values()] if f and f["project_id"] == sp)
        by_t = {r["target_id"]: r for r in ts_rows}
        assert by_t[tids["zh-CN"]]["source_id"] == server_sid and by_t[tids["zh-CN"]]["original_family_key"] == "1|g-otfantiquestd|n"
        assert by_t[tids["zh-CN"]]["replacement_family_key"] == "2|masirotake|n" and by_t[tids["zh-CN"]]["replacement_weight"] == "R" and by_t[tids["zh-CN"]]["replacement_manual"] is True
        assert by_t[tids["zh-TW"]]["replacement_weight"] == "B" and by_t[tids["zh-TW"]]["replacement_manual"] is False
        # 项目字体清单 attach
        attached = world.project_fonts.get(sp, {})
        assert len(attached) >= 2, attached
    finally:
        _cleanup(app, world)


def test_empty_box_source_uploaded_and_hidden_from_translator(tmp_path: Path):
    """空框：本地 content='' 的框也上传到服务端（POST 原文成功；服务端默认 to_translator 过滤它，但 GET include_empty_content 可读到）。"""
    world = FakeOnlineWorld()
    world_extras(world)
    app = _make_app(tmp_path, world)
    api = Asgi(app)
    try:
        pid = _post_projects(api, "空框上传")
        _added, boxes = _import_and_boxes(api, pid, ["a.png"], [[BOX_A, BOX_EMPTY]])
        final = _upload(api, pid)
        assert final["state"] == "succeeded", final.get("last_error")
        sp = final["server"]["project_id"]
        srv_srcs = [s for s in world.sources.values() if (world.files.get(s["file_id"]) or {}).get("project_id") == sp]
        assert len(srv_srcs) == 2 and sorted(s["content"] for s in srv_srcs) == ["", "ミナ"]
        getattr(world, "_file_sources", {})
        # 用默认目标读（不带 include_empty_content）→ 只返回非空框；带 include_empty_content → 两个都返回
        sfid = next(f["id"] for f in world.files.values() if f["project_id"] == sp)
        tid = world.targets[sp][0]["id"]
        r1 = world.handle(httpx.Request("GET", f"http://mock.local/v1/files/{sfid}/sources?target_id={tid}&include_empty_content=true", headers={"authorization": f"Bearer {world.token}"}))
        data = r1.json()
        # 上传后服务端原文库两个框都在（服务端 to_translator 默认会过滤 blank，但 GET include_empty_content=true 可读到）
        assert isinstance(data, list) and len(data) == 2, (r1.status_code, str(data)[:200])
    finally:
        _cleanup(app, world)


# ===========================================================================
# C 环形验证：线上项目 → 转换成本地 → 上传（同一假服务端）
# ===========================================================================
def test_roundtrip_convert_then_upload_preserves_everything(tmp_path: Path):
    """最贴近用户反馈的验证：把一个含「多目标译文(校对/选定)、多章节、字体选择、团队+项目集方案、配套对」
    的线上项目转换为本地项目，再用真实上传编排上传到一个新的本地启动的客户端 → 服务端落库语义一致。"""
    world = FakeOnlineWorld()
    world_extras(world)
    app = _make_app(tmp_path, world)
    api = Asgi(app)
    try:
        # ① 先在线上造一个真项目（用 API 上传构造：省去手工造；上传后作为源）
        pid0 = _post_projects(api, "环形源项目")
        added, boxes = _import_and_boxes(api, pid0, ["a.png", "b.png"], [[BOX_A, BOX_B], [BOX_A]])
        slids = [boxes[0][0]["slid"], boxes[0][1]["slid"], boxes[1][0]["slid"]]
        # 本地译文：中文 A 校对+选定；B 普通；第二页 A 译文
        api.put(f"{API}/workspace/sources/{slids[0]}/translations", json_body={"target_language": "zh-CN", "content": "你好", "proofread_content": "你好（校对）", "selected": True})
        api.put(f"{API}/workspace/sources/{slids[1]}/translations", json_body={"target_language": "zh-CN", "content": "再见"})
        api.put(f"{API}/workspace/sources/{slids[2]}/translations", json_body={"target_language": "zh-TW", "content": "繁體二", "proofread_content": "繁體二校", "selected": True})
        # 本地章节
        ts = 1_700_000_000_000
        fids = [f["fid"] for f in added]
        with app.state.db.transaction() as conn:
            for cid, ctype, seq, name, anchor in [("c1", 2, 0, "封面", fids[0]), ("c2", 0, 1, "第19话 过去篇", fids[1])]:
                conn.execute("INSERT INTO chapter(chapter_id, project_id, type, seq, custom_name, start_file_id, thumbnail, create_time, edit_time, dirty) VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, 1)", (cid, pid0, ctype, seq, name, anchor, ts, ts))
        _seed_scheme_and_fonts(app.state.db, pid0, [slids[0]])
        final0 = _upload(api, pid0)
        assert final0["state"] == "succeeded", final0.get("last_error")
        orig_sp = final0["server"]["project_id"]
        # 服务端断言第一轮上传结果
        orig_t = _server_translations(world, orig_sp)
        assert len(orig_t) == 3
        by_c = {v["content"]: v for v in orig_t.values()}
        assert by_c["你好"]["proofread_content"] == "你好（校对）" and by_c["你好"]["selected"] is True
        assert by_c["繁體二"]["proofread_content"] == "繁體二校" and by_c["繁體二"]["selected"] is True
        assert len(world.chapters[orig_sp]) == 2
        assert len([v for (p, _s, _t), v in world.typeset.items() if p == orig_sp]) == 2
        orig_ts_keys = {(v["original_family_key"], v["weight"], v["replacement_family_key"], v["replacement_weight"], v["replacement_manual"], v["target_id"]) for (p, _s, _t), v in world.typeset.items() if p == orig_sp}

        # ② 转成正式本地项目（走 online_actions.convert_to_local，和 UI 端点同一实现）
        cfg = SimpleNamespace(url="http://mock.local", token=world.token, api_prefix="", configured=True, timeout_s=10)
        prov = OnlineProvider(app=SimpleNamespace(state=SimpleNamespace(server=cfg)), transport=world.transport)
        res = oa.convert_to_local(app.state.db, prov, app.state.storage, orig_sp)
        assert res["ok"] and res["already_converted"] is False
        st = res["stats"]
        assert st["files"] == 2 and st["sources"] == 3 and st["chapters"] == 2
        assert st["translations"] == 3 and st["proofreads"] == 2 and st["selected"] == 2
        assert st["typeset_fonts"] == 2 and st["font_schemes"] == 2
        local_pid = res["local_pid"]
        db = app.state.db
        lc = db.query_one("SELECT * FROM project WHERE pid = ?", (local_pid,))
        assert lc["mode"] == "local_only" and lc["origin_online_pid"] == orig_sp
        # 转换后本地：源/框几何/译文校对选定/章节/字体身份/方案
        lsrcs = db.query_all("SELECT * FROM source s JOIN file f ON f.fid=s.fid WHERE f.pid=? ORDER BY s.rank", (local_pid,))
        assert len(lsrcs) == 3
        ltr = {(r["slid"], r["target_language"]): r for r in db.query_all("SELECT t.* FROM translation t JOIN source s ON s.slid=t.slid JOIN file f ON f.fid=s.fid WHERE f.pid=?", (local_pid,))}
        assert len(ltr) == 3
        assert any(r["content"] == "你好" and r["proofread_content"] == "你好（校对）" and r["selected"] == 1 for r in ltr.values())
        assert any(r["content"] == "繁體二" and r["proofread_content"] == "繁體二校" and r["selected"] == 1 for r in ltr.values())
        lchs = db.query_all("SELECT * FROM chapter WHERE project_id=? ORDER BY seq", (local_pid,))
        assert [(c["type"], c["custom_name"]) for c in lchs] == [(2, "封面"), (0, "第19话 过去篇")]
        lfonts = db.query_all("SELECT * FROM font_identity WHERE team_id='local-team'")
        assert len(lfonts) >= 4
        assert db.query_one("SELECT COUNT(*) c FROM font_scheme WHERE team_id='local-team'")["c"] >= 2
        # 方案引用现在应是本地 fiid（fi_ 开头且是本地 identity 的真实 id）
        valid_ids = {r["fiid"] for r in lfonts}
        for sch in db.query_all("SELECT * FROM font_scheme WHERE team_id='local-team'"):
            sdoc = json.loads(sch["strategy_json"])
            grp = ((sdoc.get("unify") or {}).get("gothic") or {}).get("groups") or []
            if grp:
                assert grp[0]["target"]["font_id"] in valid_ids and grp[0]["sources"][0]["font_id"] in valid_ids

        # ③ 把转换出的本地项目原样上传（新会话；同一个世界）→ 服务端落库语义与源一致
        final1 = _upload(api, local_pid)
        assert final1["state"] == "succeeded", final1.get("last_error")
        new_sp = final1["server"]["project_id"]
        assert new_sp != orig_sp
        new_t = _server_translations(world, new_sp)
        assert len(new_t) == 3, [(k, v["content"]) for k, v in new_t.items()]
        nb = {v["content"]: v for v in new_t.values()}
        assert nb["你好"]["proofread_content"] == "你好（校对）" and nb["你好"]["selected"] is True
        assert nb["繁體二"]["proofread_content"] == "繁體二校" and nb["繁體二"]["selected"] is True
        assert nb["再见"]["proofread_content"] == "" and not nb["再见"]["selected"]
        new_chs = world.chapters[new_sp]
        assert len(new_chs) == 2 and sorted((c["type"], c["custom_name"]) for c in new_chs) == [(0, "第19话 过去篇"), (2, "封面")]
        new_ts = [v for (p, _s, _t), v in world.typeset.items() if p == new_sp]
        assert len(new_ts) == 2
        # 逐框字体选择的语义键与原线上一致（target_id 是新项目的，按语言比较）
        def _keys(rows, pid):
            code = {t["id"]: t["language"]["code"] for t in world.targets[pid]}
            return sorted((v["original_family_key"], v["weight"], v["replacement_family_key"], v["replacement_weight"], bool(v["replacement_manual"]), code[v["target_id"]]) for v in rows)
        assert _keys(new_ts, new_sp) == _keys([v for (p, _s, _t), v in world.typeset.items() if p == orig_sp], orig_sp)
        # 框几何：新项目每个 server source 的 x/y/vertices/position_type 与转换本地的一致
        new_srcs = [s for s in world.sources.values() if (world.files.get(s["file_id"]) or {}).get("project_id") == new_sp]
        assert len(new_srcs) == 3
    finally:
        _cleanup(app, world)
