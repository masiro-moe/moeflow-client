"""task-262 · 字体目录：多条替换字体路径（语言预设）+ 每 scope/每路径 include_subfolders。

覆盖：
- 旧配置兼容（无 replacement_paths / include_subfolders → 默认 true 递归；旧 replacement_path 仍工作）；
- replacement_paths：语言校验、空路径、非数组、上限、同语言多条、空列表清除、PUT 回显；
- 每条路径带语言 → 扫描条目带 language / target_language / language_label；`?language=` 过滤；
  同名文件在不同语言路径下不互相覆盖（按 root 分别保留）；
- `include_subfolders`：all 默认 true；all=false 时跟随 all 的原文/替换只扫第一层；
  每条替换路径独立 include（false 排除 nested，true 包含）；字体文件接口也尊重开关（子目录文件 404）；
  扫描缓存按 (root, include) 分开（切换开关后数量变化正确）。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_local_font_files import build_font  # noqa: E402
from test_v1compat import Api, api, app  # noqa: E402
from moeflow_client.api import local_fonts  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_font_meta_cache():
    local_fonts._FONT_META_CACHE.clear()
    yield
    local_fonts._FONT_META_CACHE.clear()


def _isolate_default_dirs(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(local_fonts, "_system_font_dir", lambda: os.path.abspath(str(tmp_path / "sys-missing")))
    monkeypatch.setattr(local_fonts, "_user_font_dir", lambda: os.path.abspath(str(tmp_path / "user-missing")))


def _scan(api: Api, **params) -> dict:
    r = api.get("/client/font-directory/fonts", params=params)
    assert r.status_code == 200, r.text[:500]
    return r.json()


def _files(body: dict) -> list[tuple[str, str]]:
    return sorted((f["file"], str(f.get("language") or "")) for f in body["fonts"])


def _make_dirs(tmp_path: Path):
    all_dir = tmp_path / "all-fonts"
    en_dir = tmp_path / "repl-en"
    zh_dir = tmp_path / "repl-zh"
    build_font(all_dir / "AllTop.ttf", family="All Top", ps="AllTop")
    build_font(all_dir / "nested" / "AllNested.ttf", family="All Nested", ps="AllNested")
    build_font(en_dir / "EnTop.ttf", family="En Top", ps="EnTop")
    build_font(en_dir / "nested" / "EnNested.ttf", family="En Nested", ps="EnNested")
    build_font(en_dir / "Common.ttf", family="Common EN", ps="CommonEN")
    build_font(zh_dir / "ZhTop.ttf", family="Zh Top", ps="ZhTop")
    build_font(zh_dir / "Common.ttf", family="Common ZH", ps="CommonZH")
    return all_dir, en_dir, zh_dir


def test_font_directory_defaults_include_subfolders_and_legacy(api: Api, app, tmp_path: Path, monkeypatch):
    _isolate_default_dirs(tmp_path, monkeypatch)
    d = api.get("/client/font-directory").json()
    assert d["include_subfolders"] == {"all": True, "original": True, "replacement": True}
    assert d["replacement_paths"] == []
    assert d["all"]["include_subfolders"] is True
    assert d["original"]["include_subfolders"] is True and d["original"]["following_all"] is True
    assert d["replacement"]["include_subfolders"] is True and d["replacement"]["following_all"] is True
    assert d["replacement_path_languages"] == [
        {"value": "en", "label": "英文"},
        {"value": "ko", "label": "韩语"},
        {"value": "ja", "label": "日语"},
        {"value": "zh-CN", "label": "简体"},
        {"value": "zh-TW", "label": "繁体"},
        {"value": "zh", "label": "简繁"},
    ]

    # 旧前端：只传 replacement_path（单路径）仍可保存/回显；replacement_paths 保持空
    legacy_dir = tmp_path / "legacy-repl"
    legacy_dir.mkdir()
    r = api.put("/client/font-directory", json={"replacement_path": str(legacy_dir)})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["replacement_paths"] == []
    assert os.path.normcase(b["replacement"]["configured_path"]) == os.path.normcase(str(legacy_dir))
    assert b["replacement"]["following_all"] is False
    assert b["replacement"]["include_subfolders"] is True

    # 旧配置（meta 里没有 replacement_paths / include_subfolders）→ 默认 true / 空列表
    db = app.state.db
    db.set_meta("font_directory_v2", json.dumps({"all": str(legacy_dir)}))
    d2 = api.get("/client/font-directory").json()
    assert d2["include_subfolders"] == {"all": True, "original": True, "replacement": True}
    assert d2["replacement_paths"] == []
    assert d2["all"]["include_subfolders"] is True
    # 旧配置无 include_subfolders 时仍按递归扫描（默认 true）
    body = _scan(api, kind=2)
    assert body["count"] == 0  # legacy_dir 里没有字体（空目录）也不报错


def test_font_directory_multi_replacement_paths_languages_and_include(api: Api, tmp_path: Path, monkeypatch):
    _isolate_default_dirs(tmp_path, monkeypatch)
    all_dir, en_dir, zh_dir = _make_dirs(tmp_path)

    payload = {
        "all_path": str(all_dir),
        "include_subfolders": {"all": True, "original": True, "replacement": True},
        "replacement_paths": [
            {"language": "en", "path": str(en_dir), "include_subfolders": False},
            {"language": "zh-CN", "path": str(zh_dir), "include_subfolders": True},
        ],
    }
    r = api.put("/client/font-directory", json=payload)
    assert r.status_code == 200, r.text
    d = r.json()
    assert [p["language"] for p in d["replacement_paths"]] == ["en", "zh-CN"]
    assert [p["include_subfolders"] for p in d["replacement_paths"]] == [False, True]
    assert all(p["exists"] and p["writable"] for p in d["replacement_paths"])
    assert d["replacement_paths"][0]["language_label"] == "英文"
    assert d["replacement_paths"][1]["language_label"] == "简体"
    assert os.path.normcase(d["replacement"]["path"]) == os.path.normcase(str(en_dir))
    assert [os.path.normcase(x) for x in d["replacement"]["paths"]] == [
        os.path.normcase(str(en_dir)), os.path.normcase(str(zh_dir))
    ]
    assert d["replacement"]["following_all"] is False and d["replacement"]["source"] == "custom"
    # GET 回显持久化
    d_get = api.get("/client/font-directory").json()
    assert [p["language"] for p in d_get["replacement_paths"]] == ["en", "zh-CN"]
    assert [p["include_subfolders"] for p in d_get["replacement_paths"]] == [False, True]

    # kind=2：en 路径不递归（无 EnNested）、zh 递归；同名 Common.ttf 两个语言各自保留（不互相覆盖）
    body = _scan(api, kind=2)
    assert body["count"] == 4, body["fonts"]
    assert _files(body) == [
        ("Common.ttf", "en"), ("Common.ttf", "zh-CN"), ("EnTop.ttf", "en"), ("ZhTop.ttf", "zh-CN")
    ]
    assert all(f["target_language"] == f["language"] for f in body["fonts"])
    assert {f["language_label"] for f in body["fonts"]} == {"英文", "简体"}
    roots = [x for x in body["roots"] if x["kind"] == 2]
    assert [x["language"] for x in roots] == ["en", "zh-CN"]
    assert [x["include_subfolders"] for x in roots] == [False, True]
    assert all(f.get("root") for f in body["fonts"])  # 多 root → 带 root

    # language 过滤
    en_only = _scan(api, kind=2, language="en")
    assert _files(en_only) == [("Common.ttf", "en"), ("EnTop.ttf", "en")]
    zh_only = _scan(api, kind=2, language="zh-CN")
    assert _files(zh_only) == [("Common.ttf", "zh-CN"), ("ZhTop.ttf", "zh-CN")]
    bad_lang = api.get("/client/font-directory/fonts", params={"kind": 2, "language": "fr"})
    assert bad_lang.status_code == 422
    assert _scan(api, language="en")["count"] == 2  # kind 缺省合并：原文无语言 → 只留 en 替换条目

    # 文件接口尊重 include：en 的 nested 文件不可取（404），顶层可取
    nested_file = "nested/EnNested.ttf"
    r404 = api.get("/client/font-directory/fonts/file", params={"file": nested_file, "kind": 2})
    assert r404.status_code == 404, r404.text[:200]
    rtop = api.get("/client/font-directory/fonts/file", params={"file": "EnTop.ttf", "kind": 2})
    assert rtop.status_code == 200 and len(rtop.content) > 0

    # 把 en 路径 include 打开 → nested 文件出现（缓存按 (root, include) 分开，不会串）
    payload2 = {**payload, "replacement_paths": [
        {"language": "en", "path": str(en_dir), "include_subfolders": True},
        {"language": "zh-CN", "path": str(zh_dir), "include_subfolders": True},
    ]}
    assert api.put("/client/font-directory", json=payload2).status_code == 200
    body2 = _scan(api, kind=2)
    assert body2["count"] == 5
    assert ("nested/EnNested.ttf", "en") in _files(body2)
    assert api.get("/client/font-directory/fonts/file", params={"file": nested_file, "kind": 2}).status_code == 200

    # 关掉「全部」的 include → 跟随 all 的原文只扫第一层（AllTop 有、AllNested 无）
    assert _scan(api, kind=1)["count"] == 2
    assert api.put("/client/font-directory", json={"include_subfolders": {"all": False}}).status_code == 200
    k1 = _scan(api, kind=1)
    assert _files(k1) == [("AllTop.ttf", "")]
    assert api.get("/client/font-directory/fonts/file", params={"file": "nested/AllNested.ttf", "kind": 1}).status_code == 404
    assert api.get("/client/font-directory/fonts/file", params={"file": "AllTop.ttf", "kind": 1}).status_code == 200
    # 恢复 all=true → 递归回来
    assert api.put("/client/font-directory", json={"include_subfolders": {"all": True}}).status_code == 200
    assert _scan(api, kind=1)["count"] == 2

    # 自定义原文字体文件夹 + 独立 include=false（不受 all=true 影响）
    orig_dir = tmp_path / "orig-fonts"
    build_font(orig_dir / "OrigTop.ttf", family="Orig Top", ps="OrigTop")
    build_font(orig_dir / "nested" / "OrigNested.ttf", family="Orig Nested", ps="OrigNested")
    assert api.put("/client/font-directory", json={
        "original_path": str(orig_dir), "include_subfolders": {"original": False}
    }).status_code == 200
    k1b = _scan(api, kind=1)
    assert _files(k1b) == [("OrigTop.ttf", "")]  # 自定义 original=false → 只第一层
    assert api.get("/client/font-directory/fonts/file", params={"file": "nested/OrigNested.ttf", "kind": 1}).status_code == 404
    assert api.put("/client/font-directory", json={"include_subfolders": {"original": True}}).status_code == 200
    assert _files(_scan(api, kind=1)) == [("OrigTop.ttf", ""), ("nested/OrigNested.ttf", "")]
    assert api.put("/client/font-directory", json={"original_path": "", "include_subfolders": {"original": True}}).status_code == 200
    assert _scan(api, kind=1)["count"] == 2

    # 空 replacement_paths = 清除多条 → 替换回到跟随 all（此时 all 递归 → AllTop + AllNested）
    cleared = api.put("/client/font-directory", json={"replacement_paths": []})
    assert cleared.status_code == 200
    dc = cleared.json()
    assert dc["replacement_paths"] == []
    assert dc["replacement"]["following_all"] is True and dc["replacement"]["source"] == "follow_all"
    k2c = _scan(api, kind=2)
    assert _files(k2c) == [("AllTop.ttf", ""), ("nested/AllNested.ttf", "")]

    # 旧 replacement_path 写入 → 清空 replacement_paths
    old_single = api.put("/client/font-directory", json={"replacement_path": str(en_dir)}).json()
    assert old_single["replacement_paths"] == []
    assert os.path.normcase(old_single["replacement"]["configured_path"]) == os.path.normcase(str(en_dir))


def test_font_directory_replacement_paths_validation(api: Api, tmp_path: Path, monkeypatch):
    _isolate_default_dirs(tmp_path, monkeypatch)
    d = tmp_path / "valid-dir"; d.mkdir()
    base = "/client/font-directory"

    def bad(payload):
        r = api.put(base, json=payload)
        assert r.status_code == 422, r.text
        assert r.json()["code"] == "FONT_DIRECTORY_INVALID"
        return r.json()

    bad({"replacement_paths": "not-a-list"})
    bad({"replacement_paths": [{"language": "fr", "path": str(d)}]})
    bad({"replacement_paths": [{"language": "en", "path": ""}]})
    bad({"replacement_paths": [{"language": "en"}]})
    bad({"replacement_paths": ["oops"]})
    bad({"replacement_paths": [{"language": "en", "path": str(d)} for _ in range(31)]})
    # 失败不写坏旧配置
    assert api.get(base).json()["replacement_paths"] == []

    # 同语言多条允许；大小写别名归一到规范值
    r = api.put(base, json={"replacement_paths": [
        {"language": "EN-us", "path": str(d)},
        {"language": "英文", "path": str(d)},
    ]})
    assert r.status_code == 200, r.text
    assert [p["language"] for p in r.json()["replacement_paths"]] == ["en", "en"]

    # 单条缺 include_subfolders → 默认 True；明确 false 保留
    r2 = api.put(base, json={"replacement_paths": [
        {"language": "ja", "path": str(d)},
        {"language": "ko", "path": str(d), "include_subfolders": False},
    ]})
    assert r2.status_code == 200
    assert [p["include_subfolders"] for p in r2.json()["replacement_paths"]] == [True, False]


def test_target_language_supports_en_ko_ja_for_replacements(api: Api):
    # task-262：替换字体 target_language 取值域扩展到 en / ko / ja（本地）
    for code, label in (("en", "英文"), ("ko", "韩语"), ("ja", "日语")):
        f = api.post("/teams/local-team/fonts", json={
            "family": f"Repl-{code}", "kind": 2, "target_language": code, "weights": ["R"],
        })
        assert f.status_code == 200, f.text
        font = f.json()["font"]
        assert font["target_language"] == code and font["target_language_label"] == label
    rows = api.get("/teams/local-team/fonts", params={"kind": 2, "target_language": "ko"}).json()
    assert [x["family"] for x in rows] == ["Repl-ko"]
