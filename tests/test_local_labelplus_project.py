"""客户端本地「Labelplus 译文-first」占位项目创建测试（task-203）。

用户要求：「先上传译文创建项目（Labelplus），再导入 EPUB/PDF 合并译文+图片」。
本地两条新建项目入口都要接受 `labelplus_txt` 并**在同一事务**里建：
project → 占位 file（type=2 / sha256 NULL / file_size_kb=0 / width,height,content_type NULL /
page_rank 按 TXT 文件顺序）→ source（content="" / x / y / position_type）→ translation
（content=译文 / target_language=项目唯一目标语言）。

覆盖：
* 解析：与 backend-v1 `load_from_labelplus` 同规则（web 测试样例逐字）；导出格式往返；
* 创建：`POST /local/v1/user/projects` 与 `/local/v1/workspace/projects` 两条入口；
* 占位定义对齐 ebook-client（201）：无 image_object / blob / chapter；
* v1compat 读取链路：GET files（顺序 / file_target_cache）/ sources（my_translation）/
  targets / upload-policy（projectImageCount 含占位、size=0）；
* 空 / 缺省 labelplus_txt 行为完全不变；非法 TXT / 多目标语言 → 422 中文 + 无残留；
* 事务回滚：写入中途 DB 报错 → project / file / source / translation 全部不留；
* `labelplus_txt`（snake_case，前端 toUnderScoreCase）与 `labelplusTXT`（camel）都接受。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import create_app
from moeflow_client.exporting import project_labelplus, translation_content_of
from moeflow_client.labelplus import (
    LabelplusParseError,
    parse_labelplus,
    prepare_labelplus_for_create,
)
from moeflow_client.models import build_sort_name

V1 = "/local/v1"

#: backend-v1 `tests/api/test_project_api.py::test_create_project_with_labelplus_txt2` 原文样例
LABELPLUS_SAMPLE = """1,0
-
框内
框外
-
由MoeTra.com导出
>>>>>>>>[1.jpg]<<<<<<<<
----------------[1]----------------[0.509,0.270,1]
第一行

第三行
----------------[2]----------------[0.725,0.271,2]
第一行


>>>>>>>>[2.jpeg]<<<<<<<<"""


class Api:
    """整条 ASGI 直连（不监听端口、不走网络）：路径加 `/local/v1` 前缀。"""

    def __init__(self, app, *, raise_app_exceptions: bool = True):
        self.app = app
        self.raise_app_exceptions = raise_app_exceptions

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(
            app=self.app, raise_app_exceptions=self.raise_app_exceptions
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, **kwargs)

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", V1 + path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", V1 + path, **kwargs)


@pytest.fixture
def app(tmp_path: Path):
    application = create_app(data_dir=tmp_path / "ws")
    yield application
    application.state.db.close()


@pytest.fixture
def api(app) -> Api:
    return Api(app)


def counts(api: Api) -> dict[str, int]:
    db = api.app.state.db
    return {
        table: int(db.query_one(f"SELECT COUNT(*) AS n FROM {table}")["n"])
        for table in ("project", "file", "source", "translation", "image_object", "chapter")
    }


def page_files(api: Api, pid: str) -> list:
    """与 `/files`、ebook 合并（201）同口径的页顺序。"""
    return api.app.state.db.query_all(
        "SELECT * FROM file WHERE pid = ? AND type = 2 "
        "ORDER BY COALESCE(page_rank, 2147483647), sort_name, name",
        (pid,),
    )


def create_with_labelplus(api: Api, *, route: str = "user", field: str = "labelplus_txt") -> dict:
    payload = {
        "name": "译文-first 占位项目",
        "intro": "Labelplus 先传译文",
        "source_language": "ja",
        "target_languages": ["zh-CN"],
        field: LABELPLUS_SAMPLE,
    }
    path = "/user/projects" if route == "user" else "/workspace/projects"
    res = api.post(path, json=payload)
    assert res.status_code == 201, res.text
    body = res.json()
    body["_pid"] = body.get("id") or body.get("pid")
    return body


# ---------------------------------------------------------------------------
# 1. 解析器（照 backend-v1 规则）
# ---------------------------------------------------------------------------
def test_parse_labelplus_matches_web_sample():
    files = parse_labelplus(LABELPLUS_SAMPLE)
    assert [f.file_name for f in files] == ["1.jpg", "2.jpeg"]

    labels = files[0].labels
    assert len(labels) == 2
    first, second = labels
    assert first.x == pytest.approx(0.509)
    assert first.y == pytest.approx(0.270)
    assert first.position_type == 1
    assert first.translation == "第一行\n\n第三行"
    assert second.x == pytest.approx(0.725)
    assert second.y == pytest.approx(0.271)
    assert second.position_type == 2
    assert second.translation == "第一行\n\n"  # 末尾只去一个 \n（web 测试同断言）
    assert files[1].labels == []


def test_parse_labelplus_roundtrips_local_export_format():
    """本地 Labelplus 导出（CRLF、每框末尾空行、空译文）→ 解析回来内容不变。"""
    pages = [
        {
            "name": "001.jpg",
            "sources": [
                {
                    "x": 0.5,
                    "y": 0.25,
                    "position_type": 1,
                    "content": "",
                    "translations": {
                        "zh-CN": {"content": "第一行\n\n第三行", "proofread_content": ""}
                    },
                },
                {
                    "x": 0.75,
                    "y": 0.5,
                    "position_type": 2,
                    "content": "",
                    "translations": {"zh-CN": {"content": "", "proofread_content": ""}},
                },
            ],
        },
        {"name": "002.jpg", "sources": []},
    ]
    text = project_labelplus(pages, translation_content_of("zh-CN"))
    files = parse_labelplus(text)
    assert [f.file_name for f in files] == ["001.jpg", "002.jpg"]
    assert [(l.x, l.y, l.position_type) for l in files[0].labels] == [
        (0.5, 0.25, 1),
        (0.75, 0.5, 2),
    ]
    assert [l.translation for l in files[0].labels] == ["第一行\n\n第三行", ""]
    assert files[1].labels == []


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("这不是 Labelplus TXT", "未找到 Labelplus 文件行"),
        ("----------------[1]----------------[0.5,0.5,1]\n译文", "前面没有任何文件行"),
        (
            ">>>>>>>>[1.jpg]<<<<<<<<\n----------------[1]----------------[abc,0.5,1]\n译文",
            "x 坐标不是数字",
        ),
        (
            ">>>>>>>>[1.jpg]<<<<<<<<\n----------------[1]----------------[0.5,1.5,1]\n译文",
            "超出 0~1",
        ),
        (
            ">>>>>>>>[1.jpg]<<<<<<<<\n----------------[1]----------------[0.5,0.5,3]\n译文",
            "只能是 1",
        ),
        (">>>>>>>>[1.jpg]<<<<<<<<\n>>>>>>>>[1.jpg]<<<<<<<<", "文件名重复"),
    ],
)
def test_parse_labelplus_rejects_malformed_text(text: str, needle: str):
    with pytest.raises(LabelplusParseError) as excinfo:
        parse_labelplus(text)
    assert needle in str(excinfo.value)


def test_prepare_labelplus_empty_is_none_and_multi_target_is_422():
    assert prepare_labelplus_for_create(None, ["zh-CN"]) is None
    assert prepare_labelplus_for_create("", ["zh-CN"]) is None
    assert prepare_labelplus_for_create("  \n\t ", ["zh-CN"]) is None
    with pytest.raises(Exception) as excinfo:
        prepare_labelplus_for_create(LABELPLUS_SAMPLE, ["zh-CN", "en"])
    assert getattr(excinfo.value, "code", "") == "LABELPLUS_MULTI_TARGET"
    assert excinfo.value.status_code == 422


# ---------------------------------------------------------------------------
# 2. `POST /local/v1/user/projects`：占位 file + source + translation
# ---------------------------------------------------------------------------
def test_create_user_project_with_labelplus_creates_placeholders(api: Api):
    project = create_with_labelplus(api, route="user")
    pid = project["_pid"]
    assert pid.startswith("p_")
    assert project["name"] == "译文-first 占位项目"
    assert project["target_languages"] == ["zh-CN"]
    assert project["target_count"] == 1
    assert project["source_count"] == 2
    assert project["translated_source_count"] == 2
    assert project["checked_source_count"] == 0

    db = api.app.state.db
    files = page_files(api, pid)
    assert [f["name"] for f in files] == ["1.jpg", "2.jpeg"]
    for index, row in enumerate(files):
        # 占位定义（与 ebook-client task-201 对齐）
        assert row["fid"].startswith("f_")
        assert row["sid"] is None
        assert row["pid"] == pid
        assert row["parent_fid"] == ""
        assert row["type"] == 2  # FILE_TYPE_IMAGE
        assert row["sort_name"] == build_sort_name(row["name"])
        assert row["dir_sort_name"] == ""
        assert row["page_rank"] == index  # TXT 文件顺序
        assert row["sha256"] is None
        assert row["file_size_kb"] == 0
        assert row["width"] is None
        assert row["height"] is None
        assert row["content_type"] is None
        assert row["dirty"] == 1
        assert row["created_at"] == row["updated_at"]

    # 不落原图 / 不建 image_object / 不建 chapter（ebook 合并时再填图、切章）
    assert db.query_one("SELECT COUNT(*) AS n FROM image_object")["n"] == 0
    assert db.query_one("SELECT COUNT(*) AS n FROM chapter WHERE project_id = ?", (pid,))["n"] == 0
    assert not [p for p in (api.app.state.storage.root / "storage").rglob("*") if p.is_file()]
    real_images = db.query_one(
        "SELECT COUNT(*) AS n FROM file WHERE pid = ? AND type = 2 "
        "AND (sha256 IS NOT NULL OR file_size_kb > 0)",
        (pid,),
    )["n"]
    assert real_images == 0, "占位不得被识别为真实图片（ebook gate 前提）"

    fid0, fid1 = files[0]["fid"], files[1]["fid"]
    sources0 = db.query_all("SELECT * FROM source WHERE fid = ? ORDER BY rank", (fid0,))
    assert [s["rank"] for s in sources0] == [0, 1]
    assert db.query_one("SELECT COUNT(*) AS n FROM source WHERE fid = ?", (fid1,))["n"] == 0
    for source, (x, y, pos) in zip(sources0, [(0.509, 0.270, 1), (0.725, 0.271, 2)]):
        assert source["slid"].startswith("s_")
        assert source["sid"] is None
        assert source["content"] == ""
        assert source["x"] == pytest.approx(x)
        assert source["y"] == pytest.approx(y)
        assert source["position_type"] == pos
        assert source["vertices_json"] == "[]"
        assert source["machine"] == 0
        assert source["blank"] == 0
        assert source["box_source"] == "manual"
        assert source["confidence"] == 0
        assert source["dirty"] == 1

    translations = db.query_all(
        "SELECT t.* FROM translation t JOIN source s ON s.slid = t.slid "
        "WHERE s.fid = ? ORDER BY s.rank",
        (fid0,),
    )
    assert [t["content"] for t in translations] == ["第一行\n\n第三行", "第一行\n\n"]
    for row in translations:
        assert row["tlid"].startswith("t_")
        assert row["sid"] is None
        assert row["target_language"] == "zh-CN"
        assert row["proofread_content"] == ""
        assert row["selected"] == 0
        assert row["dirty"] == 1

    # ---- v1compat 读取链路 ----
    res = api.get(f"/projects/{pid}/files", params={"target": "zh-CN"})
    assert res.status_code == 200, res.text
    listed = res.json()
    assert [f["name"] for f in listed] == ["1.jpg", "2.jpeg"]
    assert listed[0]["source_count"] == 2
    assert listed[0]["translated_source_count"] == 2
    assert listed[0]["file_target_cache"]["translated_source_count"] == 2
    assert listed[1]["source_count"] == 0
    assert listed[1]["translated_source_count"] == 0

    res = api.get(f"/files/{fid0}/sources", params={"target_id": "zh-CN"})
    assert res.status_code == 200, res.text
    got_sources = res.json()
    assert len(got_sources) == 2
    assert [s["content"] for s in got_sources] == ["", ""]
    assert [s["position_type"] for s in got_sources] == [1, 2]
    assert got_sources[0]["x"] == pytest.approx(0.509)
    assert got_sources[0]["y"] == pytest.approx(0.270)
    assert got_sources[0]["my_translation"]["content"] == "第一行\n\n第三行"
    assert got_sources[0]["my_translation"]["target"]["id"].startswith("t_")
    assert got_sources[1]["my_translation"]["content"] == "第一行\n\n"

    targets = api.get(f"/projects/{pid}/targets").json()
    assert len(targets) == 1
    assert targets[0]["language"]["code"] == "zh-CN"
    assert targets[0]["translated_source_count"] == 2

    detail = api.get(f"/projects/{pid}").json()
    assert detail["source_count"] == 2
    assert detail["translated_source_count"] == 2

    chapters = api.get(f"/projects/{pid}/chapters").json()
    assert chapters.get("items", chapters if isinstance(chapters, list) else []) == []

    # upload-policy：projectImageCount 含占位，size 为 0（ebook-ui gate 快判用 size>0）
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["project_image_count"] == 2
    assert policy["project_image_size_kb"] == 0
    assert policy["project_image_bytes"] == 0


# ---------------------------------------------------------------------------
# 3. `POST /local/v1/workspace/projects`（客户端「我的项目 → 新建」实际走的 P0 入口）
# ---------------------------------------------------------------------------
def test_create_workspace_project_with_labelplus_creates_placeholders(api: Api):
    project = create_with_labelplus(api, route="workspace")
    pid = project["_pid"]
    assert pid.startswith("p_")
    assert project["target_languages"] == ["zh-CN"]
    assert project["mode"] == "local_only"

    db = api.app.state.db
    files = page_files(api, pid)
    assert [f["name"] for f in files] == ["1.jpg", "2.jpeg"]
    assert all(
        f["type"] == 2 and f["sha256"] is None and f["file_size_kb"] == 0 for f in files
    )
    assert [f["page_rank"] for f in files] == [0, 1]
    assert db.query_one("SELECT COUNT(*) AS n FROM source")["n"] == 2
    assert db.query_one("SELECT COUNT(*) AS n FROM translation")["n"] == 2
    assert db.query_one("SELECT COUNT(*) AS n FROM image_object")["n"] == 0

    # 两条入口读写同一个 SQLite：v1compat 视图能直接列出
    listed = api.get(f"/projects/{pid}/files", params={"target": "zh-CN"}).json()
    assert [f["name"] for f in listed] == ["1.jpg", "2.jpeg"]
    assert listed[0]["translated_source_count"] == 2
    policy = api.get(f"/projects/{pid}/upload-policy").json()
    assert policy["project_image_count"] == 2
    assert policy["project_image_size_kb"] == 0


def test_workspace_labelplus_without_targets_defaults_to_zh_cn(api: Api):
    """workspace 入口原先 target_languages 默认 []；带 labelplus 时必须给译文一个落点。"""
    res = api.post(
        "/workspace/projects",
        json={"name": "无目标语言", "source_language": "ja", "labelplus_txt": LABELPLUS_SAMPLE},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["target_languages"] == ["zh-CN"]
    assert int(api.app.state.db.query_one("SELECT COUNT(*) AS n FROM translation")["n"]) == 2

    # 不带 labelplus 时保持原行为：target_languages 仍可为 []
    res = api.post("/workspace/projects", json={"name": "空项目", "source_language": "ja"})
    assert res.status_code == 201
    assert res.json()["target_languages"] == []


@pytest.mark.parametrize("field", ["labelplus_txt", "labelplusTXT"])
def test_labelplus_field_accepts_snake_and_camel(api: Api, field: str):
    project = create_with_labelplus(api, route="user", field=field)
    assert [f["name"] for f in page_files(api, project["_pid"])] == ["1.jpg", "2.jpeg"]


def test_workspace_labelplus_accepts_camel_field(api: Api):
    project = create_with_labelplus(api, route="workspace", field="labelplusTXT")
    assert [f["name"] for f in page_files(api, project["_pid"])] == ["1.jpg", "2.jpeg"]


# ---------------------------------------------------------------------------
# 3b. `POST /local/v1/teams/<tid>/projects`（网页版 ProjectCreateForm 共用的同构入口）
# ---------------------------------------------------------------------------
def test_team_project_route_with_labelplus_returns_web_envelope(api: Api):
    res = api.post(
        "/teams/local-team/projects",
        json={
            "name": "共用表单项目",
            "intro": "",
            "allow_apply_type": 2,
            "application_check_type": 1,
            "default_role": "local-role-owner",
            "project_set": "local-project-set",
            "source_language": "ja",
            "target_languages": ["zh-CN"],
            "labelplus_txt": LABELPLUS_SAMPLE,
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["message"] == "创建成功"
    project = body["project"]
    pid = project["id"]
    assert pid.startswith("p_")
    assert project["source_count"] == 2
    assert project["translated_source_count"] == 2
    assert [f["name"] for f in page_files(api, pid)] == ["1.jpg", "2.jpeg"]
    assert api.get(f"/projects/{pid}/files").json()[0]["source_count"] == 2

    # 未知团队 → 404，不建项目
    before = counts(api)
    res = api.post(
        "/teams/not-local-team/projects",
        json={"name": "不该建出来", "labelplus_txt": LABELPLUS_SAMPLE},
    )
    assert res.status_code == 404, res.text
    assert res.json()["code"] == "TEAM_NOT_FOUND"
    assert counts(api) == before


def test_team_project_route_without_labelplus_creates_empty_project(api: Api):
    res = api.post(
        "/teams/local-team/projects",
        json={"name": "共用表单空项目", "source_language": "ja", "target_languages": ["zh-CN"]},
    )
    assert res.status_code == 200, res.text
    project = res.json()["project"]
    assert project["source_count"] == 0
    assert counts(api)["file"] == 0


# ---------------------------------------------------------------------------
# 4. 空 / 缺省 labelplus_txt：行为完全不变
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("labelplus_txt", [None, "", "   \n\t  "])
def test_empty_labelplus_keeps_existing_behavior(api: Api, labelplus_txt):
    payload: dict = {"name": "普通空项目", "source_language": "ja"}
    if labelplus_txt is not None:
        payload["labelplus_txt"] = labelplus_txt
    res = api.post("/user/projects", json=payload)
    assert res.status_code == 201, res.text
    body = res.json()
    pid = body["id"]
    assert body["target_languages"] == ["zh-CN"]  # 原默认值
    assert body["source_count"] == 0
    assert body["translated_source_count"] == 0
    db = api.app.state.db
    assert db.query_one("SELECT COUNT(*) AS n FROM file WHERE pid = ?", (pid,))["n"] == 0
    assert db.query_one("SELECT COUNT(*) AS n FROM source")["n"] == 0
    assert db.query_one("SELECT COUNT(*) AS n FROM translation")["n"] == 0
    assert db.query_one("SELECT COUNT(*) AS n FROM project")["n"] == 1


def test_empty_labelplus_workspace_behaviour_unchanged(api: Api):
    res = api.post(
        "/workspace/projects",
        json={"name": "空项目", "source_language": "ja", "labelplus_txt": ""},
    )
    assert res.status_code == 201, res.text
    assert res.json()["target_languages"] == []
    assert api.app.state.db.query_one("SELECT COUNT(*) AS n FROM file")["n"] == 0


# ---------------------------------------------------------------------------
# 5. 非法 TXT → 422 中文 + 无残留（两条入口）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("这不是 Labelplus TXT", "未找到 Labelplus 文件行"),
        ("----------------[1]----------------[0.5,0.5,1]\n译文", "前面没有任何文件行"),
        (
            ">>>>>>>>[1.jpg]<<<<<<<<\n----------------[1]----------------[oops,0.5,1]\n译文",
            "x 坐标不是数字",
        ),
        (
            ">>>>>>>>[1.jpg]<<<<<<<<\n----------------[1]----------------[0.5,0.5,3]\n译文",
            "只能是 1",
        ),
        (">>>>>>>>[1.jpg]<<<<<<<<\n>>>>>>>>[1.jpg]<<<<<<<<", "文件名重复"),
    ],
)
def test_bad_labelplus_returns_422_and_leaves_no_residue(api: Api, text: str, needle: str):
    before = counts(api)
    res = api.post(
        "/user/projects",
        json={
            "name": "坏 TXT 项目",
            "source_language": "ja",
            "target_languages": ["zh-CN"],
            "labelplus_txt": text,
        },
    )
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "LABELPLUS_TXT_INVALID"
    assert body["field"] == "labelplus_txt"
    assert "Labelplus TXT 解析失败" in body["message"]
    assert needle in body["message"]
    assert counts(api) == before, "解析失败不得留下 project / file / source / translation"


def test_bad_labelplus_on_workspace_route_also_422(api: Api):
    before = counts(api)
    res = api.post(
        "/workspace/projects",
        json={"name": "坏 TXT", "source_language": "ja", "labelplus_txt": "随便写点字"},
    )
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "LABELPLUS_TXT_INVALID"
    assert "未找到 Labelplus 文件行" in res.json()["message"]
    assert counts(api) == before


def test_labelplus_with_multiple_targets_is_rejected(api: Api):
    before = counts(api)
    res = api.post(
        "/user/projects",
        json={
            "name": "多目标",
            "source_language": "ja",
            "target_languages": ["zh-CN", "en"],
            "labelplus_txt": LABELPLUS_SAMPLE,
        },
    )
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "LABELPLUS_MULTI_TARGET"
    assert "只能选择一个目标语言" in body["message"]
    assert "zh-CN" in body["message"] and "en" in body["message"]
    assert counts(api) == before

    # 不带 labelplus 时多目标仍可建（现有行为不受影响）
    res = api.post(
        "/user/projects",
        json={"name": "多目标空项目", "source_language": "ja", "target_languages": ["zh-CN", "en"]},
    )
    assert res.status_code == 201, res.text
    assert res.json()["target_count"] == 2
    assert res.json()["source_count"] == 0


def test_labelplus_with_multiple_targets_on_workspace_route_is_rejected(api: Api):
    before = counts(api)
    res = api.post(
        "/workspace/projects",
        json={
            "name": "多目标",
            "source_language": "ja",
            "target_languages": ["zh-CN", "en"],
            "labelplus_txt": LABELPLUS_SAMPLE,
        },
    )
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "LABELPLUS_MULTI_TARGET"
    assert counts(api) == before


# ---------------------------------------------------------------------------
# 6. 事务回滚：写到一半失败 → 连 project 一起不留、重试成功
# ---------------------------------------------------------------------------
def test_labelplus_midway_failure_rolls_back_whole_project(app):
    api = Api(app, raise_app_exceptions=False)
    db = app.state.db
    with db.transaction() as conn:
        conn.execute(
            "CREATE TRIGGER fail_on_boom BEFORE INSERT ON translation "
            "WHEN NEW.content = 'BOOM' BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )

    bad_txt = (
        ">>>>>>>>[1.jpg]<<<<<<<<\n"
        "----------------[1]----------------[0.5,0.5,1]\n"
        "第一行\n"
        "----------------[2]----------------[0.5,0.6,1]\n"
        "BOOM"
    )
    res = api.post(
        "/user/projects",
        json={"name": "回滚测试", "source_language": "ja", "labelplus_txt": bad_txt},
    )
    assert res.status_code == 500, res.text
    assert counts(api) == {
        "project": 0,
        "file": 0,
        "source": 0,
        "translation": 0,
        "image_object": 0,
        "chapter": 0,
    }, "事务失败必须整体回滚（project / 占位 file / source / translation 都不留）"

    with db.transaction() as conn:
        conn.execute("DROP TRIGGER fail_on_boom")
    good_txt = bad_txt.replace("BOOM", "第二行")
    res = api.post(
        "/user/projects",
        json={"name": "回滚后重试", "source_language": "ja", "labelplus_txt": good_txt},
    )
    assert res.status_code == 201, res.text
    assert counts(api)["project"] == 1
    assert counts(api)["file"] == 1
    assert counts(api)["source"] == 2
    assert counts(api)["translation"] == 2
