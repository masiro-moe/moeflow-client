"""round9 / task-74：客户端默认翻译语言（原文 / 目标语言）后端测试。

覆盖：
* `GET /local/v1/client/translation-defaults`：未保存 → 内建默认（原文 ja、目标 zh-CN + zh-TW，
  **默认含繁中**），`customized=False`，`defaults` 同内建默认；
* `PUT`：校验（未知语言 422、目标为空 422、源语言与目标语言相同 422、缺字段 422）、
  去重保序、trim；成功后返回同 GET + message；GET 读到持久化值；workspace_meta 落盘；
* 跨重启持久化；
* 项目集设置（`.../project-sets/<psid>/settings`）：未自定义 → 回落客户端默认、`source="CLIENT"`、
  `client_languages` / `site_languages` 同值；自定义 → PROJECT_SET；清除 → 再次回落客户端默认；
* 本地电子书导入：`local_ebooks._default_target_languages` 跟随客户端默认；缺省源语言优先客户端默认；
* 旧行为兼容：项目集旧自定义值不丢、`site_languages` 字段仍返回。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from moeflow_client.api import local_ebooks
from moeflow_client.app import create_app

V1 = "/local/v1"
TEAM = "local-team"
PS = "local-project-set"
DEFAULTS_PATH = f"{V1}/client/translation-defaults"
SETTINGS_PATH = f"{V1}/teams/{TEAM}/project-sets/{PS}/settings"

DEFAULTS = {"source_language": "ja", "target_languages": ["zh-CN", "zh-TW"]}


class Api:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, **kwargs)

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", path, **kwargs)


@pytest.fixture
def app(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "ws")
    yield app
    app.state.db.close()


@pytest.fixture
def api(app) -> Api:
    return Api(app)


# ---------------------------------------------------------------------------
# GET 默认 / PUT 持久化
# ---------------------------------------------------------------------------


def test_get_translation_defaults_builtin_includes_zh_tw(api: Api):
    res = api.get(DEFAULTS_PATH)
    assert res.status_code == 200, res.text
    data = res.json()
    assert data == {
        "source_language": "ja",
        "target_languages": ["zh-CN", "zh-TW"],
        "customized": False,
        "defaults": DEFAULTS,
    }
    # 用户要求：站点语言设置（客户端界面）补充 繁中
    assert "zh-TW" in data["target_languages"]
    assert "zh-CN" in data["target_languages"]
    assert "zh-TW" in data["defaults"]["target_languages"]


def test_put_translation_defaults_persists_and_normalizes(app, api: Api):
    res = api.put(
        DEFAULTS_PATH,
        json={"source_language": " ko ", "target_languages": ["zh-TW", "zh-CN", "zh-TW"]},
    )
    assert res.status_code == 200, res.text
    saved = res.json()
    assert saved["source_language"] == "ko"
    assert saved["target_languages"] == ["zh-TW", "zh-CN"]  # 去重 + 保序
    assert saved["customized"] is True
    assert saved["defaults"] == DEFAULTS  # defaults 始终是内建默认
    assert saved["message"] == "保存成功"

    got = api.get(DEFAULTS_PATH).json()
    assert got == {k: saved[k] for k in ("source_language", "target_languages", "customized", "defaults")}

    # workspace_meta 落盘（不改表结构）
    raw = app.state.db.get_meta("client_translation_defaults")
    assert raw is not None
    assert "zh-TW" in raw and "ko" in raw

    # 保存原文 = 目标语言列表里的语言 → 被剔除出目标语言？不：校验应拒绝，见下方校验用例。
    # 重新保存为「原文中文 + 英文」以确认可覆盖
    res2 = api.put(DEFAULTS_PATH, json={"source_language": "zh-CN", "target_languages": ["en"]})
    assert res2.status_code == 200, res2.text
    assert res2.json()["source_language"] == "zh-CN"
    assert res2.json()["target_languages"] == ["en"]
    assert api.get(DEFAULTS_PATH).json()["target_languages"] == ["en"]


def test_translation_defaults_persist_across_reopen(tmp_path: Path):
    ws = tmp_path / "defaults-persist"
    app1 = create_app(data_dir=ws)
    api1 = Api(app1)
    try:
        res = api1.put(
            DEFAULTS_PATH,
            json={"source_language": "en", "target_languages": ["zh-CN", "zh-TW", "ja"]},
        )
        assert res.status_code == 200, res.text
    finally:
        app1.state.db.close()

    app2 = create_app(data_dir=ws)
    api2 = Api(app2)
    try:
        data = api2.get(DEFAULTS_PATH).json()
        assert data["source_language"] == "en"
        assert data["target_languages"] == ["zh-CN", "zh-TW", "ja"]
        assert data["customized"] is True
        # 项目集未自定义 → 新重启后仍继承持久化的客户端默认
        settings = api2.get(SETTINGS_PATH).json()
        assert settings["default_target_languages"] == ["zh-CN", "zh-TW", "ja"]
        assert settings["source"] == "CLIENT"
    finally:
        app2.state.db.close()


# ---------------------------------------------------------------------------
# PUT 校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "field", "needle"),
    [
        ({"source_language": "xx-YY", "target_languages": ["zh-CN"]}, "source_language", "不支持"),
        ({"source_language": "ja", "target_languages": ["zh-CN", "xx-YY"]}, "target_languages", "不支持"),
        ({"source_language": "ja", "target_languages": []}, "target_languages", "至少选择"),
        ({"source_language": "ja", "target_languages": ["  ", ""]}, "target_languages", "至少选择"),
        ({"source_language": "ja", "target_languages": ["zh-CN", "ja"]}, "target_languages", "不能同时"),
        ({"source_language": "", "target_languages": ["zh-CN"]}, "source_language", "原文语言"),
        ({"target_languages": ["zh-CN"]}, "source_language", "原文语言"),
        ({"source_language": "ja"}, "target_languages", "目标语言"),
    ],
)
def test_put_translation_defaults_validation(api: Api, payload, field, needle):
    res = api.put(DEFAULTS_PATH, json=payload)
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] in ("LANGUAGE_INVALID", "TRANSLATION_DEFAULTS_INVALID")
    assert body["field"] == field
    assert needle in body["message"]
    # 校验失败不得写入 / 不得改动已有值
    got = api.get(DEFAULTS_PATH).json()
    assert got["customized"] is False
    assert got["target_languages"] == ["zh-CN", "zh-TW"]


def test_put_translation_defaults_source_in_targets_message(api: Api):
    res = api.put(
        DEFAULTS_PATH,
        json={"source_language": "zh-TW", "target_languages": ["zh-CN", "zh-TW"]},
    )
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "TRANSLATION_DEFAULTS_INVALID"
    assert body["field"] == "target_languages"
    assert "zh-TW" in body["message"] and "不能同时" in body["message"]

    # 错误后仍是内建默认
    got = api.get(DEFAULTS_PATH).json()
    assert got["source_language"] == "ja"
    assert got["target_languages"] == ["zh-CN", "zh-TW"]
    assert got["customized"] is False


# ---------------------------------------------------------------------------
# 项目集设置：继承客户端默认（source=CLIENT）
# ---------------------------------------------------------------------------


def test_project_set_inherits_client_defaults(api: Api):
    # 1) 初始：项目集未自定义 → 客户端内建默认，source=CLIENT
    d = api.get(SETTINGS_PATH).json()
    assert d["default_target_languages"] == ["zh-CN", "zh-TW"]
    assert d["source"] == "CLIENT"
    assert d["customized"] is False
    assert d["project_set_languages"] == []
    assert d["team_languages"] == []
    assert d["client_languages"] == ["zh-CN", "zh-TW"]
    assert d["site_languages"] == ["zh-CN", "zh-TW"]  # 旧字段兼容

    # 2) 改客户端默认 → 未自定义的项目集实时跟随（真实回落，不只是标签）
    put = api.put(
        DEFAULTS_PATH,
        json={"source_language": "ja", "target_languages": ["en", "zh-TW"]},
    )
    assert put.status_code == 200, put.text
    d2 = api.get(SETTINGS_PATH).json()
    assert d2["default_target_languages"] == ["en", "zh-TW"]
    assert d2["source"] == "CLIENT"
    assert d2["customized"] is False
    assert d2["client_languages"] == ["en", "zh-TW"]
    assert d2["site_languages"] == ["en", "zh-TW"]  # 旧字段兼容：同客户端默认

    # 3) 项目集自己设置 → PROJECT_SET，优先于客户端默认
    saved = api.put(SETTINGS_PATH, json={"default_target_languages": ["zh-TW"]}).json()
    assert saved["default_target_languages"] == ["zh-TW"]
    assert saved["source"] == "PROJECT_SET"
    assert saved["customized"] is True
    # 客户端默认变化不影响已自定义项目集
    api.put(DEFAULTS_PATH, json={"source_language": "ja", "target_languages": ["ko"]})
    d3 = api.get(SETTINGS_PATH).json()
    assert d3["default_target_languages"] == ["zh-TW"]
    assert d3["source"] == "PROJECT_SET"
    assert d3["client_languages"] == ["ko"]

    # 4) 清除项目集本层设置 → 回落到（最新的）客户端默认
    cleared = api.put(SETTINGS_PATH, json={"default_target_languages": []}).json()
    assert cleared["default_target_languages"] == ["ko"]
    assert cleared["source"] == "CLIENT"
    assert cleared["customized"] is False
    assert cleared["project_set_languages"] == []


def test_project_set_multi_sets_inherit_client_defaults(api: Api):
    """多项目集：每个未自定义的项目集都回落到客户端默认（不是某个集的旧值）。"""
    created = api.request(
        "POST",
        f"{V1}/teams/{TEAM}/project-sets",
        json={"name": "第二项目集"},
    )
    assert created.status_code == 201, created.text
    sid = created.json()["id"]

    api.put(DEFAULTS_PATH, json={"source_language": "ja", "target_languages": ["zh-CN", "zh-TW", "en"]})
    for psid in (PS, sid):
        d = api.get(f"{V1}/teams/{TEAM}/project-sets/{psid}/settings").json()
        assert d["default_target_languages"] == ["zh-CN", "zh-TW", "en"]
        assert d["source"] == "CLIENT"
        assert d["customized"] is False

    # 只改其中一个
    api.put(
        f"{V1}/teams/{TEAM}/project-sets/{sid}/settings",
        json={"default_target_languages": ["ko"]},
    )
    assert api.get(f"{V1}/teams/{TEAM}/project-sets/{PS}/settings").json()["default_target_languages"] == ["zh-CN", "zh-TW", "en"]
    assert api.get(f"{V1}/teams/{TEAM}/project-sets/{sid}/settings").json()["default_target_languages"] == ["ko"]


# ---------------------------------------------------------------------------
# 本地电子书导入默认：跟随客户端默认
# ---------------------------------------------------------------------------


def test_local_ebooks_default_targets_follow_client_defaults(app, api: Api):
    db = app.state.db
    # 初始：内建默认（含繁中）
    assert local_ebooks._default_target_languages(db) == ["zh-CN", "zh-TW"]

    # 项目集自定义优先
    api.put(SETTINGS_PATH, json={"default_target_languages": ["en"]})
    assert local_ebooks._default_target_languages(db) == ["en"]

    # 清除项目集设置 → 回落客户端默认
    api.put(SETTINGS_PATH, json={"default_target_languages": []})
    api.put(DEFAULTS_PATH, json={"source_language": "ja", "target_languages": ["zh-HK", "en"]})
    assert local_ebooks._default_target_languages(db) == ["zh-HK", "en"]

    # inspect 默认目标语言（_inspect_payload 用的就是 _default_target_languages）
    known = local_ebooks._known_language_codes(db)
    resolved_targets = [
        code for code in local_ebooks._default_target_languages(db) if code in known
    ]
    assert resolved_targets == ["zh-HK", "en"]


def test_local_ebooks_default_source_follows_client_default(app, api: Api):
    db = app.state.db
    known = local_ebooks._known_language_codes(db)
    targets = ["zh-CN", "zh-TW"]

    # 未保存：历史默认 ja
    assert local_ebooks._resolve_source_language(db, None, "", targets, known) == "ja"

    # 保存客户端默认原文 = en；电子书无 metadata → 用客户端默认原文
    api.put(DEFAULTS_PATH, json={"source_language": "en", "target_languages": ["zh-CN", "zh-TW"]})
    assert local_ebooks._resolve_source_language(db, None, "", targets, known) == "en"

    # metadata 语言仍优先于客户端默认（inspect 建议优先）
    assert local_ebooks._resolve_source_language(db, None, "ko", targets, known) == "ko"

    # 客户端默认原文与目标语言冲突 → 回退其它合法语言（不得与目标相同）
    api.put(DEFAULTS_PATH, json={"source_language": "en", "target_languages": ["en", "zh-CN"]})
    # 上一步不应成功（en 同时为目标）→ 仍是 en 原文 + zh-CN/zh-TW 目标
    # 这里改用 metadata=en 与 targets 含 en 的冲突场景
    fallback = local_ebooks._resolve_source_language(db, None, "en", ["en", "zh-CN"], known)
    assert fallback not in ("en",) and fallback in known
