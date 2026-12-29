"""本地导出 + 导出原文测试（task-85；`api/exports.py` + `exporting.py`）。

覆盖：
* `ONLY_SOURCE`(2)：1 份原文 Labelplus（文件行 / 标签行 / 换行 / 空原文 / 框外 group）
* `ONLY_TEXT`(1)：每目标语言一份；优先校对稿；空译文留空行；`target` 对象
* `ALL`(0)：ZIP = `images/`（1 份）+ `translations/<code>.txt`（每语言）+ `project.json`（+ 缺图时 errors.txt）
* 文件名（`<项目>.zip` / `<项目> - <语言名>.txt` / `<项目> - 原文.txt`）+ 非法字符替换
* 返回形状与线上同构（id `o_`、scope、chapter_id、file_name、size_kb、link、status_details…）
* 无目标语言：ALL/ONLY_TEXT → 422；ONLY_SOURCE 仍可导
* `scope=CHAPTER` → 422 `OUTPUT_SCOPE_UNSUPPORTED`；非法 type/scope → 422
* **客户端导出不限流 + 重复导出 = 覆盖原文件**（2026-12-22 用户要求）：同键再 POST 直接
  复用 oid/link 原子替换文件，同键恒 1 份（不返回 `[]`、无 5 分钟节流）；
  改译文后再导出 → 下载到新内容（译文/合并包）
* 并发保护：同键生成进行中 → 409 `OUTPUT_IN_PROGRESS`（不双跑）
* 缺图 → ZIP 带 `errors.txt`（不中断）；文本导出不受影响
* 下载：attachment + 中文 filename*、字节正确；路径/文件名/ID 守卫
* 重启（关库重开）后导出列表与文件仍在（重启后再导出也走覆盖）；删项目级联删记录
"""

from __future__ import annotations

import asyncio
import io
import json
import socket
import sqlite3
import time
import zipfile
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client.api import exports as exports_api
from moeflow_client.app import create_app
from moeflow_client.ids import new_id

V1 = "/local/v1"
OBJECTID = "65f0123456789abcdef01234"


def _strip_font_meta(labels):
    """task-313：字体标签新增 slid/rank/position_type（缓存 key/manifest 用）——旧断言按纯字体字段比较。"""
    return [
        {k: v for k, v in label.items() if k not in ("slid", "rank", "position_type")}
        for label in labels
    ]


_EXPECTED_HEADER = (
    "1,0\r\n"
    "-\r\n"
    "框内\r\n"
    "框外\r\n"
    "-\r\n"
    "可使用 LabelPlus Photoshop 脚本导入 psd 中\r\n"
)


# ---------------------------------------------------------------------------
# 零网络守卫（与 test_v1compat 同款；本文件独立）
# ---------------------------------------------------------------------------
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", ""}


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    attempts: list[tuple[str, object]] = []
    real_connect = socket.socket.connect
    real_create_connection = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def _is_local(host: str) -> bool:
        return host in _LOCAL_HOSTS or host.startswith("127.")

    def guarded_connect(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else str(address)
        if _is_local(str(host)):
            return real_connect(self, address, *args, **kwargs)
        attempts.append(("connect", address))
        raise AssertionError(f"测试禁止外部网络: connect({address!r})")

    def guarded_create_connection(address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else str(address)
        if _is_local(str(host)):
            return real_create_connection(address, *args, **kwargs)
        attempts.append(("create_connection", address))
        raise AssertionError(f"测试禁止外部网络: create_connection({address!r})")

    def guarded_getaddrinfo(host, *args, **kwargs):
        if host in (None, "") or _is_local(str(host)):
            return real_getaddrinfo(host, *args, **kwargs)
        attempts.append(("getaddrinfo", host))
        raise AssertionError(f"测试禁止外部 DNS: getaddrinfo({host!r})")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
    yield attempts
    assert attempts == [], f"测试期间发生了外部网络访问: {attempts}"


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
        return self.request("GET", V1 + path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", V1 + path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", V1 + path, **kwargs)

    def delete(self, path: str, **kwargs) -> httpx.Response:
        return self.request("DELETE", V1 + path, **kwargs)


@pytest.fixture
def app(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "ws")
    yield app
    app.state.db.close()


@pytest.fixture
def api(app) -> Api:
    return Api(app)


def make_png(width: int = 48, height: int = 36, color=(180, 40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def new_project(
    api: Api,
    name: str = "演示 · 第01话 试炼",
    targets=None,
    source: str = "ja",
    intro: str = "离线演示项目",
) -> dict:
    res = api.post(
        "/user/projects",
        json={
            "name": name,
            "intro": intro,
            "source_language": source,
            "target_languages": ["zh-CN"] if targets is None else targets,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


def upload_file(api: Api, pid: str, name: str, data: bytes) -> dict:
    res = api.post(f"/projects/{pid}/files", files={"file": (name, data, "image/png")})
    assert res.status_code == 200, res.text
    return res.json()


def create_source(api: Api, fid: str, *, x: float, y: float, content: str = "", position_type: int = 1) -> dict:
    res = api.post(
        f"/files/{fid}/sources",
        json={"x": x, "y": y, "content": content, "position_type": position_type},
    )
    assert res.status_code == 201, res.text
    return res.json()


def make_project(api: Api, *, targets=None, name: str = "演示 · 第01话 试炼") -> dict:
    """造一个 2 页 / 3 框的项目（带 1 个 target 的译文 + 校对）。

    P01.png：s1（原文含换行、框内）+ 译文（有校对稿）/ 另有一 target 时的译文；s2（框外、空原文）
    P02.png：s3（原文、无译文）
    """
    project = new_project(api, name=name, targets=targets if targets is not None else ["zh-CN"])
    pid = project["id"]
    f1 = upload_file(api, pid, "P01.png", make_png(color=(200, 60, 60)))
    f2 = upload_file(api, pid, "P02.png", make_png(color=(60, 120, 200)))
    s1 = create_source(api, f1["id"], x=0.2, y=0.1, content="ようこそ、\n冒険者さん", position_type=1)
    s2 = create_source(api, f1["id"], x=0.65, y=0.5, content="", position_type=2)
    s3 = create_source(api, f2["id"], x=0.31, y=0.42, content="「さあ、行こう」", position_type=1)
    return {
        "project": project,
        "pid": pid,
        "files": [f1, f2],
        "fids": [f1["id"], f2["id"]],
        "sources": [s1, s2, s3],
        "sids": [s1["id"], s2["id"], s3["id"]],
    }


def post_outputs(api: Api, pid: str, body: dict | None = None) -> httpx.Response:
    return api.post(f"/projects/{pid}/outputs", json=body or {})


def download(api: Api, link: str) -> httpx.Response:
    assert link.startswith(V1 + "/exports/"), link
    return api.request("GET", link)


def zip_entries(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def strip_fonts_block(fonts_text: str) -> str:
    """删掉 `#MOEFLOW-FONTS 1` 块 → 应得到原标准 Labelplus 文本（原有行一字不改）。"""
    marker = "-\r\n#MOEFLOW-FONTS 1\r\n"
    index = fonts_text.index(marker)
    pos = index + len(marker)
    while pos < len(fonts_text):
        end = fonts_text.index("\r\n", pos)
        if not fonts_text[pos:end].startswith("{"):
            break
        pos = end + 2
    return fonts_text[:index] + fonts_text[pos:]


def fonts_json_lines(fonts_text: str) -> list[dict]:
    """取字体块里的 JSON 行（meta + 每个 file）。"""
    marker = "-\r\n#MOEFLOW-FONTS 1\r\n"
    index = fonts_text.index(marker)
    out: list[dict] = []
    for line in fonts_text[index + len(marker):].split("\r\n"):
        if not line.startswith("{"):
            break
        out.append(json.loads(line))
    return out


# ---------------------------------------------------------------------------
# 1. 原文导出（ONLY_SOURCE = 2）
# ---------------------------------------------------------------------------
def test_only_source_export_labelplus(api: Api):
    fx = make_project(api)
    pid = fx["pid"]
    res = post_outputs(api, pid, {"type": 2})
    assert res.status_code == 200, res.text
    created = res.json()
    assert len(created) == 1
    out = created[0]

    # ---- 返回形状（与线上 Output.to_api + 列表字段同构）----
    assert out["id"].startswith("o_") and len(out["id"]) == 28
    assert "-" not in out["id"]
    assert out["project"]["id"] == pid
    assert out["target"] is None, "原文导出与目标语言无关 → target=None（同线上）"
    assert out["user"]["id"] == "local-user"
    assert out["type"] == 2
    assert out["status"] == 4  # 同步生成 → 直接 SUCCEEDED
    details = out["status_details"]
    assert [d["id"] for d in details] == [0, 1, 2, 3, 4, 5]
    assert details[4]["name"] == "已完成"
    assert out["file_ids_include"] == [] and out["file_ids_exclude"] == []
    assert out["scope"] == "FULL"
    assert out["chapter_id"] is None and out["chapter_name"] is None
    assert out["file_name"] == "演示 · 第01话 试炼 - 原文.txt"
    assert out["size_kb"] > 0
    assert out["is_temporary"] is False
    assert out["create_time"].endswith("+00:00")
    link = out["link"]
    assert link == f"{V1}/exports/{out['id']}/{out['id']}.txt"

    # ---- 下载：Content-Disposition: attachment + 中文 filename* ----
    dl = download(api, link)
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("text/plain")
    cdisp = dl.headers["content-disposition"]
    assert cdisp.startswith("attachment;")
    assert "filename*=utf-8''" in cdisp
    assert "%E6%BC%94%E7%A4%BA" in cdisp  # 「演示」的 UTF-8 URL 编码

    # ---- Labelplus 内容（照抄 to_labelplus_source：头 → 文件行 → 标签行 → 原文）----
    body = dl.content.decode("utf-8")
    assert body.startswith(_EXPECTED_HEADER)
    lines = body.split("\r\n")
    # 头 6 行 + P01：文件行 + (标签+内容)×2 + P02：文件行 + (标签+内容)×1
    assert lines[6] == ">>>>>>>>[P01.png]<<<<<<<<"
    assert lines[7] == "----------------[1]----------------[0.2,0.1,1]"
    assert lines[8] == "ようこそ、"
    assert lines[9] == "冒険者さん"  # 原文里的 \n 已转成 \r\n（不产生 \r\r\n）
    assert lines[10] == "----------------[2]----------------[0.65,0.5,2]"
    assert lines[11] == ""  # 空原文 → 空行
    assert lines[12] == ">>>>>>>>[P02.png]<<<<<<<<"
    assert lines[13] == "----------------[1]----------------[0.31,0.42,1]"
    assert lines[14] == "「さあ、行こう」"
    assert "\r\r\n" not in body
    # 原文导出里没有译文（中文译文不出现在原文 txt 里）
    assert "台词" not in body and "你好" not in body

    # 列表也能看到（GET 同路由）
    listed = api.get(f"/projects/{pid}/outputs").json()
    assert [item["id"] for item in listed] == [out["id"]]
    assert listed[0]["link"] == link


# ---------------------------------------------------------------------------
# 2. 译文导出（ONLY_TEXT = 1，每语言一份；优先校对稿）
# ---------------------------------------------------------------------------
def test_only_text_export_per_language_prefers_proofread(api: Api):
    fx = make_project(api, targets=["zh-CN", "zh-TW"])
    pid = fx["pid"]
    s1, s2, s3 = fx["sids"]
    # 中文简体：s1 有校对稿；s2 空；s3 有译文
    t1 = api.post(f"/sources/{s1}/translations", json={"content": "欢迎你，\n冒险者", "target_id": "zh-CN"}).json()
    api.put(f"/translations/{t1['id']}", json={"proofread_content": "欢迎你，冒险者！"})
    t3 = api.post(f"/sources/{s3}/translations", json={"content": "「走吧」", "target_id": "zh-CN"}).json()
    # 中文繁体：s1 只有译文（无校对）；s3 有译文
    api.post(f"/sources/{s1}/translations", json={"content": "歡迎你，冒險者", "target_id": "zh-TW"})
    api.post(f"/sources/{s3}/translations", json={"content": "「走吧」", "target_id": "zh-TW"})

    res = post_outputs(api, pid, {"type": 1})
    assert res.status_code == 200, res.text
    created = res.json()
    assert len(created) == 2, "每目标语言一份（同线上 ONLY_TEXT）"
    by_code = {o["target"]["language"]["code"]: o for o in created}
    assert set(by_code) == {"zh-CN", "zh-TW"}
    # target 对象是线上 Target.to_api 同构（本地 id = t_…）
    assert all(o["target"]["id"].startswith("t_") and "-" not in o["target"]["id"] for o in created)
    # 文件名带语言中文名
    assert by_code["zh-CN"]["file_name"] == "演示 · 第01话 试炼 - 中文（简体）.txt"
    assert by_code["zh-TW"]["file_name"] == "演示 · 第01话 试炼 - 中文（繁体）.txt"

    cn = download(api, by_code["zh-CN"]["link"]).content.decode("utf-8")
    tw = download(api, by_code["zh-TW"]["link"]).content.decode("utf-8")
    assert cn.startswith(_EXPECTED_HEADER) and tw.startswith(_EXPECTED_HEADER)

    # 简体：s1 取校对稿；s2 空译文 → 空行；s3 取译文
    assert "欢迎你，冒险者！" in cn
    # 有校对稿时**不用**未校对译文（未校对稿带换行 → 转成 \r\n 的形态不应出现）
    assert "欢迎你，\r\n冒险者" not in cn
    assert "「走吧」" in cn
    # 繁体：s1 无校对 → 取译文；s3 译文
    assert "歡迎你，冒險者" in tw
    assert "「走吧」" in tw

    # 标签行与原文导出同构（同一页 / 框结构）
    cn_lines = cn.split("\r\n")
    assert cn_lines[6] == ">>>>>>>>[P01.png]<<<<<<<<"
    assert cn_lines[7] == "----------------[1]----------------[0.2,0.1,1]"
    assert cn_lines[8] == "欢迎你，冒险者！"
    assert cn_lines[9] == "----------------[2]----------------[0.65,0.5,2]"
    assert cn_lines[10] == ""  # s2 无译文 → 空行
    assert cn_lines[11] == ">>>>>>>>[P02.png]<<<<<<<<"
    assert cn_lines[12] == "----------------[1]----------------[0.31,0.42,1]"
    assert cn_lines[13] == "「走吧」"


# ---------------------------------------------------------------------------
# 3. 图片 + 多语言译文合并包（ALL = 0，ZIP）
# ---------------------------------------------------------------------------
def test_all_export_zip_structure(api: Api):
    fx = make_project(api, targets=["zh-CN", "zh-TW"])
    pid = fx["pid"]
    s1, _, s3 = fx["sids"]
    t = api.post(f"/sources/{s1}/translations", json={"content": "欢迎你", "target_id": "zh-CN"}).json()
    api.put(f"/translations/{t['id']}", json={"proofread_content": "欢迎你！"})
    api.post(f"/sources/{s3}/translations", json={"content": "「走吧」", "target_id": "zh-CN"})
    api.post(f"/sources/{s1}/translations", json={"content": "歡迎你", "target_id": "zh-TW"})
    api.post(f"/sources/{s3}/translations", json={"content": "「走吧」", "target_id": "zh-TW"})

    res = post_outputs(api, pid, {"type": 0})
    assert res.status_code == 200, res.text
    created = res.json()
    assert len(created) == 1, "带图导出 = 1 个多语言合并包（target=None）"
    out = created[0]
    assert out["type"] == 0 and out["target"] is None
    assert out["file_name"] == "演示 · 第01话 试炼.zip"
    assert out["link"] == f"{V1}/exports/{out['id']}/{out['id']}.zip"
    assert out["size_kb"] > 0

    dl = download(api, out["link"])
    assert dl.status_code == 200
    assert dl.headers["content-type"].startswith("application/zip")
    entries = zip_entries(dl.content)

    # images/：原图 1 份/页（不按语言重复）
    assert sorted(n for n in entries if n.startswith("images/")) == ["images/P01.png", "images/P02.png"]
    # 原图字节 = 上传的字节
    assert entries["images/P01.png"] == make_png(color=(200, 60, 60))
    assert entries["images/P02.png"] == make_png(color=(60, 120, 200))

    # translations/<code>.txt：每语言一份（Labelplus），有校对用校对
    assert sorted(n for n in entries if n.startswith("translations/")) == [
        "translations/zh-CN.fonts.txt",
        "translations/zh-CN.txt",
        "translations/zh-TW.fonts.txt",
        "translations/zh-TW.txt",
    ]
    cn = entries["translations/zh-CN.txt"].decode("utf-8")
    tw = entries["translations/zh-TW.txt"].decode("utf-8")
    assert cn.startswith(_EXPECTED_HEADER) and "欢迎你！" in cn and "「走吧」" in cn
    assert tw.startswith(_EXPECTED_HEADER) and "歡迎你" in tw
    # 带字体版 = 标准文本原样 + 字体块（2026-12-24：一次出 2 份）
    cn_fonts = entries["translations/zh-CN.fonts.txt"].decode("utf-8")
    tw_fonts = entries["translations/zh-TW.fonts.txt"].decode("utf-8")
    assert strip_fonts_block(cn_fonts) == cn and strip_fonts_block(tw_fonts) == tw
    assert fonts_json_lines(cn_fonts)[0] == {"kind": "meta", "v": 1, "lang": "zh-CN"}
    assert fonts_json_lines(tw_fonts)[0] == {"kind": "meta", "v": 1, "lang": "zh-TW"}
    assert "errors.txt" not in entries

    # project.json（to_output_json + 线上合并包补的 output_* 字段）
    project_json = json.loads(entries["project.json"].decode("utf-8"))
    assert project_json["name"] == "演示 · 第01话 试炼"
    assert project_json["intro"] == "离线演示项目"
    assert project_json["source_language"] == "ja"
    assert project_json["target_languages"] == ["zh-CN", "zh-TW"]
    assert project_json["default_role"] == "creator"
    assert project_json["allow_apply_type"] == 0
    assert project_json["is_need_check_application"] is False
    assert project_json["output_id"] == out["id"]
    assert project_json["output_language"] is None, "合并包旧字段为 null（读 output_languages）"
    langs = project_json["output_languages"]
    assert [item["code"] for item in langs] == ["zh-CN", "zh-TW"]
    assert [item["name"] for item in langs] == ["中文（简体）", "中文（繁体）"]
    assert all(item["id"].startswith("t_") and "-" not in item["id"] for item in langs)
    assert all(item["language_id"] == item["code"] for item in langs)
    # 时间字段是 ISO
    assert project_json["create_time"].endswith("+00:00")
    assert project_json["edit_time"].endswith("+00:00")


def test_all_export_missing_blob_goes_to_errors_txt(api: Api, app):
    fx = make_project(api)
    pid = fx["pid"]
    # 删掉第一张图的 blob（模拟"原图文件丢了"）
    db = app.state.db
    row = db.query_one("SELECT sha256, file_size_kb FROM file WHERE fid = ?", (fx["fids"][0],))
    blob = db.query_one("SELECT ext FROM image_object WHERE sha256 = ?", (row["sha256"],))
    (app.state.storage.storage_dir / row["sha256"][:2] / f"{row['sha256']}.{blob['ext']}").unlink()

    res = post_outputs(api, pid, {"type": 0})
    assert res.status_code == 200, res.text
    out = res.json()[0]
    entries = zip_entries(download(api, out["link"]).content)
    assert "images/P01.png" not in entries
    assert "images/P02.png" in entries
    assert "errors.txt" in entries
    errors = entries["errors.txt"].decode("utf-8")
    assert "Project Name: 演示 · 第01话 试炼" in errors
    assert "P01.png<" + fx["fids"][0] + ">" in errors
    assert "not found" in errors
    assert "translations/zh-CN.txt" in entries  # 文本不受缺图影响
    # 原文 / 译文 txt 导出永远不需要图片
    assert post_outputs(api, pid, {"type": 2}).status_code == 200


# ---------------------------------------------------------------------------
# 4. 范围 / 类型 / 无目标语言
# ---------------------------------------------------------------------------
def test_scope_chapter_rejected(api: Api):
    fx = make_project(api)
    res = post_outputs(api, fx["pid"], {"type": 2, "scope": "CHAPTER", "chapter_id": "c_01HQ8Z3K4M5N6P7Q8R9S0T"})
    assert res.status_code == 422
    body = res.json()
    assert body["code"] == "OUTPUT_SCOPE_UNSUPPORTED"
    assert "按章节" in body["message"] and "整个项目" in body["message"]
    # 没有建任何导出
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []


def test_invalid_type_and_scope(api: Api):
    fx = make_project(api)
    bad_type = post_outputs(api, fx["pid"], {"type": 9})
    assert bad_type.status_code == 422 and bad_type.json()["code"] == "OUTPUT_TYPE_INVALID"
    bad_scope = post_outputs(api, fx["pid"], {"type": 2, "scope": "WHATEVER"})
    assert bad_scope.status_code == 422 and bad_scope.json()["code"] == "OUTPUT_SCOPE_INVALID"


def test_no_targets_allows_only_source(api: Api):
    # 无目标语言的项目走 P0 原生建项目（`POST /user/projects` 是"新建本地项目"入口，空目标默认 zh-CN）
    created = api.request(
        "POST",
        f"{V1}/workspace/projects",
        json={"name": "无目标语言项目", "source_language": "ja", "target_languages": []},
    )
    assert created.status_code in (200, 201), created.text
    pid = created.json()["pid"]
    assert api.get(f"/projects/{pid}/targets").json() == []
    f = upload_file(api, pid, "P01.png", make_png())
    create_source(api, f["id"], x=0.2, y=0.3, content="原文だけ")

    for otype in (0, 1):
        res = post_outputs(api, pid, {"type": otype})
        assert res.status_code == 422, res.text
        body = res.json()
        assert body["code"] == "OUTPUT_NO_TARGETS"
        assert "目标语言" in body["message"]

    ok = post_outputs(api, pid, {"type": 2})
    assert ok.status_code == 200, ok.text
    out = ok.json()[0]
    assert out["target"] is None
    txt = download(api, out["link"]).content.decode("utf-8")
    assert "原文だけ" in txt

    # 列表仍只有 1 条（失败的没有落库）
    assert len(api.get(f"/projects/{pid}/outputs").json()) == 1


# ---------------------------------------------------------------------------
# 5. 重复导出 = 覆盖原文件（2026-12-22 用户：「导出应该覆盖原文件」）/ 并发保护 / 列表顺序
# ---------------------------------------------------------------------------
def test_reexport_overwrites_same_output(api: Api):
    """同键再次 POST → 覆盖：不返回 []，复用同一 oid / link，同键仍 1 份，磁盘文件被替换。"""
    fx = make_project(api)
    pid = fx["pid"]
    first = post_outputs(api, pid, {"type": 2}).json()
    assert len(first) == 1
    out1 = first[0]
    link1 = out1["link"]
    body1 = download(api, link1).content
    assert "「さあ、行こう」" in body1.decode("utf-8")

    time.sleep(0.02)
    second = post_outputs(api, pid, {"type": 2}).json()
    assert len(second) == 1, "重复导出不再返回 []（覆盖原文件）"
    out2 = second[0]
    assert out2["id"] == out1["id"], "复用同一导出 id（覆盖原文件）"
    assert out2["link"] == link1, "下载链接不变，内容被替换"
    assert out2["create_time"] > out1["create_time"], "时间刷新（最新导出排最前）"
    assert download(api, link1).status_code == 200

    listed = api.get(f"/projects/{pid}/outputs").json()
    assert [o["id"] for o in listed] == [out1["id"]], "同键保持 1 条"
    assert len(list(api.app.state.storage.root.joinpath("exports").iterdir())) == 1


def test_edit_translation_then_reexport_downloads_new_content(api: Api):
    """改译文 → 再导出 → 下载到新内容（覆盖旧文件；译文/合并包都验证）。"""
    fx = make_project(api, targets=["zh-CN", "zh-TW"])
    pid = fx["pid"]
    s1, _, s3 = fx["sids"]
    t1 = api.post(f"/sources/{s1}/translations", json={"content": "旧译文", "target_id": "zh-CN"}).json()
    api.post(f"/sources/{s3}/translations", json={"content": "另一句旧译", "target_id": "zh-CN"})
    api.post(f"/sources/{s1}/translations", json={"content": "舊譯文", "target_id": "zh-TW"})
    api.post(f"/sources/{s3}/translations", json={"content": "另一句舊譯", "target_id": "zh-TW"})

    text1 = post_outputs(api, pid, {"type": 1}).json()
    cn1 = next(o for o in text1 if o["target"]["language"]["code"] == "zh-CN")
    tw1 = next(o for o in text1 if o["target"]["language"]["code"] == "zh-TW")
    zip1 = post_outputs(api, pid, {"type": 0}).json()[0]
    assert "旧译文" in download(api, cn1["link"]).content.decode("utf-8")
    assert "旧译文" in zip_entries(download(api, zip1["link"]).content)["translations/zh-CN.txt"].decode("utf-8")

    # 改译文（翻译 + 校对）→ 再次导出
    api.put(f"/translations/{t1['id']}", json={"content": "新译文", "proofread_content": "新译文（校对）"})
    time.sleep(0.02)
    text2 = post_outputs(api, pid, {"type": 1}).json()
    cn2 = next(o for o in text2 if o["target"]["language"]["code"] == "zh-CN")
    tw2 = next(o for o in text2 if o["target"]["language"]["code"] == "zh-TW")
    zip2 = post_outputs(api, pid, {"type": 0}).json()[0]

    # 同键复用 id / link；未改动的繁体也照常覆盖（内容不变）
    assert (cn2["id"], cn2["link"]) == (cn1["id"], cn1["link"])
    assert (tw2["id"], tw2["link"]) == (tw1["id"], tw1["link"])
    assert (zip2["id"], zip2["link"]) == (zip1["id"], zip1["link"])

    new_txt = download(api, cn2["link"]).content.decode("utf-8")
    assert "新译文（校对）" in new_txt and "旧译文" not in new_txt, "改过的译文以新内容覆盖（旧译文不再出现）"
    assert "另一句旧译" in new_txt, "没改的框照常导出"
    assert "舊譯文" in download(api, tw2["link"]).content.decode("utf-8")
    new_zip = zip_entries(download(api, zip2["link"]).content)
    assert "新译文（校对）" in new_zip["translations/zh-CN.txt"].decode("utf-8")
    assert "舊譯文" in new_zip["translations/zh-TW.txt"].decode("utf-8")

    listed = api.get(f"/projects/{pid}/outputs").json()
    assert len(listed) == 3, "2 个语言的译文 txt + 1 个合并包；没有重复记录"
    assert {o["id"] for o in listed} == {cn1["id"], tw1["id"], zip1["id"]}


def test_reexport_other_keys_unaffected(api: Api):
    fx = make_project(api)
    pid = fx["pid"]
    src1 = post_outputs(api, pid, {"type": 2}).json()[0]
    txt = post_outputs(api, pid, {"type": 1}).json()[0]
    z = post_outputs(api, pid, {"type": 0}).json()[0]
    time.sleep(0.02)
    src2 = post_outputs(api, pid, {"type": 2}).json()[0]
    assert src2["id"] == src1["id"]
    for out in (txt, z):
        assert download(api, out["link"]).status_code == 200
    listed = {o["id"] for o in api.get(f"/projects/{pid}/outputs").json()}
    assert listed == {src1["id"], txt["id"], z["id"]}


def test_only_text_reexport_reuses_per_language_ids(api: Api):
    """ONLY_TEXT 的键含 target_language：每种语言各自覆盖，互不影响。"""
    fx = make_project(api, targets=["zh-CN", "zh-TW"])
    pid = fx["pid"]
    first = post_outputs(api, pid, {"type": 1}).json()
    assert len(first) == 2
    time.sleep(0.02)
    second = post_outputs(api, pid, {"type": 1}).json()
    assert len(second) == 2
    for a, b in zip(first, second):
        assert a["target"]["language"]["code"] == b["target"]["language"]["code"]
        assert a["id"] == b["id"] and a["link"] == b["link"]
    listed = api.get(f"/projects/{pid}/outputs").json()
    assert len(listed) == 2, "每个语言目标各 1 份"
    assert len(list(api.app.state.storage.root.joinpath("exports").iterdir())) == 2


def test_list_is_newest_first_with_overwrite(api: Api):
    fx = make_project(api)
    pid = fx["pid"]
    ids: dict[int, str] = {}
    for otype in (2, 1, 0):
        ids[otype] = post_outputs(api, pid, {"type": otype}).json()[0]["id"]
        time.sleep(0.02)
    listed = [o["id"] for o in api.get(f"/projects/{pid}/outputs").json()]
    assert listed == [ids[0], ids[1], ids[2]], "新 → 旧"
    time.sleep(0.02)
    post_outputs(api, pid, {"type": 2})  # 覆盖原文 → created_at 变新 → 排到最前
    listed2 = [o["id"] for o in api.get(f"/projects/{pid}/outputs").json()]
    assert listed2 == [ids[2], ids[0], ids[1]]


def test_concurrent_same_key_returns_409(api: Api, monkeypatch):
    """同键生成进行中 → 第二个请求 409 `OUTPUT_IN_PROGRESS`（防双跑）；完成后可正常覆盖。"""
    from concurrent.futures import ThreadPoolExecutor

    fx = make_project(api)
    pid = fx["pid"]
    real_build = exports_api.exporting.build_export

    def slow_build(**kwargs):
        time.sleep(0.9)
        return real_build(**kwargs)

    monkeypatch.setattr(exports_api.exporting, "build_export", slow_build)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(post_outputs, api, pid, {"type": 2})
        time.sleep(0.2)
        f2 = pool.submit(post_outputs, api, pid, {"type": 2})
        r1, r2 = f1.result(), f2.result()
    statuses = sorted([r1.status_code, r2.status_code])
    assert statuses == [200, 409], (r1.status_code, r1.text[:160], r2.status_code, r2.text[:160])
    busy = r1 if r1.status_code == 409 else r2
    assert busy.json()["code"] == "OUTPUT_IN_PROGRESS"
    assert "正在生成中" in busy.json()["message"]
    ok = r1 if r1.status_code == 200 else r2
    out = ok.json()[0]
    assert out["status"] == 4 and out["link"]

    # 进行中结束后：同键重新导出正常覆盖（同 id）
    monkeypatch.setattr(exports_api.exporting, "build_export", real_build)
    again = post_outputs(api, pid, {"type": 2})
    assert again.status_code == 200, again.text
    assert again.json()[0]["id"] == out["id"]
    assert len(api.get(f"/projects/{pid}/outputs").json()) == 1


# ---------------------------------------------------------------------------
# 6. 文件名 / 边界
# ---------------------------------------------------------------------------
def test_filenames_sanitized(api: Api):
    project = new_project(api, name='第1话: 试炼/前篇?*"<>|', targets=["zh-CN"])
    pid = project["id"]
    created = post_outputs(api, pid, {"type": 2}).json()
    out = created[0]
    # `:` `/` `?` `*` `"` `<` `>` `|` 共 8 个非法字符 → 各替换成 □
    assert out["file_name"] == "第1话□ 试炼□前篇□□□□□□ - 原文.txt"
    cdisp = download(api, out["link"]).headers["content-disposition"]
    assert cdisp.startswith("attachment;")
    # 文件名里不允许出现路径分隔符（下载不会变成目录穿越）
    assert "/" not in out["file_name"] and "\\" not in out["file_name"]


def test_empty_project_exports(api: Api):
    project = new_project(api, name="空项目", targets=["zh-CN"])
    pid = project["id"]

    src = post_outputs(api, pid, {"type": 2}).json()[0]
    body = download(api, src["link"]).content.decode("utf-8")
    assert body == _EXPECTED_HEADER, "没有页时只有 Labelplus 头"

    all_out = post_outputs(api, pid, {"type": 0}).json()[0]
    entries = zip_entries(download(api, all_out["link"]).content)
    assert "images/" not in "".join(entries)
    assert set(entries) == {
        "translations/zh-CN.txt",
        "translations/zh-CN.fonts.txt",
        "project.json",
    }
    assert entries["translations/zh-CN.txt"].decode("utf-8") == _EXPECTED_HEADER
    assert strip_fonts_block(
        entries["translations/zh-CN.fonts.txt"].decode("utf-8")
    ) == _EXPECTED_HEADER


# ---------------------------------------------------------------------------
# 7. 下载守卫 / 持久化 / 级联
# ---------------------------------------------------------------------------
def test_download_guards(api: Api):
    fx = make_project(api)
    pid = fx["pid"]
    out = post_outputs(api, pid, {"type": 2}).json()[0]
    oid = out["id"]

    # 未知 oid（合法本地格式：o_ + 26 位）→ 404
    unknown_oid = "o_" + "0" * 26
    r = api.request("GET", f"{V1}/exports/{unknown_oid}/{oid}.txt")
    assert r.status_code == 404 and r.json()["code"] == "OUTPUT_NOT_FOUND"
    # ObjectId 形态 → 400（本地 ID 类型安全）
    r = api.request("GET", f"{V1}/exports/{OBJECTID}/{OBJECTID}.txt")
    assert r.status_code == 400 and r.json()["code"] == "LOCAL_ID_INVALID"
    # 名字不匹配（不是登记的 stored_name）→ 404
    r = api.request("GET", f"{V1}/exports/{oid}/app.db")
    assert r.status_code == 404 and r.json()["code"] == "EXPORT_FILE_NOT_FOUND"
    r = api.request("GET", f"{V1}/exports/{oid}/{oid}.zip")
    assert r.status_code == 404
    # 磁盘文件被删 → 404（记录还在，提示重新导出）
    (api.app.state.storage.root / "exports" / oid / f"{oid}.txt").unlink()
    r = api.request("GET", f"{V1}/exports/{oid}/{oid}.txt")
    assert r.status_code == 404 and r.json()["code"] == "EXPORT_FILE_NOT_FOUND"
    assert "重新导出" in r.json()["message"]


def test_outputs_persist_across_reopen(tmp_path: Path):
    data_dir = tmp_path / "ws"
    app1 = create_app(data_dir=data_dir)
    api1 = Api(app1)
    try:
        fx = make_project(api1)
        out = post_outputs(api1, fx["pid"], {"type": 0}).json()[0]
        pid, oid, link = fx["pid"], out["id"], out["link"]
        expected_zip = download(api1, link).content
    finally:
        app1.state.db.close()

    app2 = create_app(data_dir=data_dir)
    api2 = Api(app2)
    try:
        listed = api2.get(f"/projects/{pid}/outputs").json()
        assert [o["id"] for o in listed] == [oid]
        assert listed[0]["file_name"] == "演示 · 第01话 试炼.zip"
        again = download(api2, link)
        assert again.status_code == 200 and again.content == expected_zip
        # 重启后重复导出 = 覆盖（同 id / link；内容一致；记录仍 1 条）
        reexport = post_outputs(api2, pid, {"type": 0})
        assert reexport.status_code == 200 and len(reexport.json()) == 1
        assert reexport.json()[0]["id"] == oid and reexport.json()[0]["link"] == link
        assert zip_entries(download(api2, link).content) == zip_entries(expected_zip)
        assert [o["id"] for o in api2.get(f"/projects/{pid}/outputs").json()] == [oid]
    finally:
        app2.state.db.close()


def test_delete_project_cascades_output_rows(api: Api):
    fx = make_project(api)
    pid = fx["pid"]
    out = post_outputs(api, pid, {"type": 2}).json()[0]
    # 删除本地项目（P0 原生接口；file/source/translation/output 均级联）
    r = api.request("DELETE", f"{V1}/workspace/projects/{pid}")
    assert r.status_code == 200, r.text
    assert api.app.state.db.count("output") == 0
    after = api.get(f"/projects/{pid}/outputs")
    assert after.status_code == 404
    # 记录已删 → 下载 404（磁盘目录留待后续清理，不影响正确性）
    assert download(api, out["link"]).status_code == 404


# ===========================================================================
# 8. 带字体版（2026-12-24 task-210）：一次导出 2 份
#    标准 txt + 带字体版 `<name>.fonts.txt`（MOEFLOW-FONTS 1；契约 PLAN.md §1）
# ===========================================================================
def add_font_identity(
    app,
    *,
    kind: int,
    family: str,
    family_key: str,
    weight_key: str = "R",
    italic: int = 0,
    ps_names=None,
    family_zh: str = "",
) -> str:
    """本地字库插一条 font_identity（直接走 DB 造数据；字段 = 真实表）。"""
    fiid = new_id("fi")
    ts = int(time.time() * 1000)
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO font_identity(fiid, team_id, kind, family, family_zh, family_key, "
            "ps_names_json, weight_key, italic, status, created_at, updated_at) "
            "VALUES (?, 'local-team', ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (
                fiid,
                kind,
                family,
                family_zh,
                family_key,
                json.dumps(ps_names or [], ensure_ascii=False),
                weight_key,
                italic,
                ts,
                ts,
            ),
        )
    return fiid


def put_typeset(api: Api, pid: str, target_code: str, items: list[dict]) -> dict:
    res = api.put(
        f"/projects/{pid}/typeset-fonts",
        json={"target_id": target_code, "items": items},
    )
    assert res.status_code == 200, res.text
    return res.json()


def _add_translations(api: Api, fx: dict, texts: dict[str, tuple[str, str]]):
    """给 fx 的 3 个 source 各建 zh-CN / zh-TW 译文（texts: slid → (cn, tw)）。"""
    for sid, (cn, tw) in texts.items():
        for code, text in (("zh-CN", cn), ("zh-TW", tw)):
            r = api.post(
                f"/sources/{sid}/translations",
                json={"content": text, "target_id": code},
            )
            assert r.status_code == 200, r.text


def test_only_text_outputs_two_files_with_font_fields(api: Api, app):
    """ONLY_TEXT：每语言 1 条 Output → 标准 txt + 带字体版 txt（都能下载 / 字段齐全）。"""
    fx = make_project(api, targets=["zh-CN", "zh-TW"])
    pid = fx["pid"]
    s1, s2, s3 = fx["sids"]
    _add_translations(
        api,
        fx,
        {
            s1: ("欢迎你", "歡迎你"),
            s2: ("第二框", "第二框"),
            s3: ("「走吧」", "「走吧」"),
        },
    )
    add_font_identity(
        app,
        kind=1,
        family="圆体原文",
        family_key="圆体原文",
        weight_key="M",
        ps_names=["Round-Source-PS"],
    )
    add_font_identity(
        app,
        kind=1,
        family="黑体W12",
        family_key="heiti-w12",
        weight_key="H",
        ps_names=["Heiti-W12-PS", "HeitiW12Alt"],
    )
    add_font_identity(app, kind=2, family="黑体", family_key="heiti", weight_key="R", ps_names=["SimHei"])
    add_font_identity(app, kind=2, family="黑体", family_key="heiti", weight_key="H", ps_names=["SimHei"])
    put_typeset(
        api,
        pid,
        "zh-CN",
        [
            {
                "source_id": s1,
                "original_text": "圆体原文",
                "original_family_key": "圆体原文",
                "weight": "M",
                "replacement_family_key": "heiti",
                "replacement_weight": "R",
                "replacement_manual": True,
            },
            {
                "source_id": s2,
                "original_text": "",
                "original_family_key": "1|heiti-w12|n",  # 真实前端复合选择键
                "weight": "H",
                "replacement_family_key": "2|heiti|n",
                "replacement_weight": "H",
                "replacement_manual": False,
            },
        ],
    )

    res = post_outputs(api, pid, {"type": 1})
    assert res.status_code == 200, res.text
    created = res.json()
    assert len(created) == 2
    by_code = {}
    for out in created:
        assert out["font_file_name"] == out["file_name"][:-4] + ".fonts.txt"
        assert out["font_link"] == f"{V1}/exports/{out['id']}/{out['id']}.fonts.txt"
        assert out["font_size_kb"] > 0
        assert out["font_size_kb"] > 0 and out["size_kb"] > 0
        by_code["zh-CN" if "简体" in out["file_name"] else "zh-TW"] = out
    assert set(by_code) == {"zh-CN", "zh-TW"}

    cn = by_code["zh-CN"]
    std = download(api, cn["link"]).content.decode("utf-8")
    fdl = download(api, cn["font_link"])
    assert fdl.status_code == 200
    assert fdl.headers["content-type"].startswith("text/plain")
    assert ".fonts.txt" in fdl.headers["content-disposition"]
    fonts = fdl.content.decode("utf-8")
    assert strip_fonts_block(fonts) == std
    objs = fonts_json_lines(fonts)
    assert objs[0] == {"kind": "meta", "v": 1, "lang": "zh-CN"}
    assert [o["name"] for o in objs[1:]] == ["P01.png", "P02.png"]
    assert _strip_font_meta(objs[1]["labels"]) == [
        {
            "i": 1,
            "of": "圆体原文",
            "ow": "M",
            "ofk": "圆体原文",
            "ops": ["Round-Source-PS"],
            "rf": "黑体",
            "rw": "R",
            "rfk": "heiti",
            "rm": True,
            "rps": ["SimHei"],
        },
        {
            "i": 2,
            "of": "黑体W12",
            "ow": "H",
            "ofk": "1|heiti-w12|n",
            "ops": ["Heiti-W12-PS", "HeitiW12Alt"],
            "rf": "黑体",
            "rw": "H",
            "rfk": "2|heiti|n",
            "rm": False,
            "rps": ["SimHei"],
        },
    ]
    assert _strip_font_meta(objs[2]["labels"]) == [{"i": 1}]

    # zh-TW：没有 typeset_font 行 → 也有带字体版，labels 全 {"i": n}
    tw = by_code["zh-TW"]
    tw_std = download(api, tw["link"]).content.decode("utf-8")
    tw_fonts = download(api, tw["font_link"]).content.decode("utf-8")
    assert strip_fonts_block(tw_fonts) == tw_std
    assert fonts_json_lines(tw_fonts)[0] == {"kind": "meta", "v": 1, "lang": "zh-TW"}
    assert _strip_font_meta(fonts_json_lines(tw_fonts)[1]["labels"]) == [{"i": 1}, {"i": 2}]

    # GET 列表同样拿到两份（ExportModal 最近导出 / 轮询走它）
    listed = api.get(f"/projects/{pid}/outputs").json()
    assert len(listed) == 2
    for item in listed:
        assert item["font_file_name"].endswith(".fonts.txt")
        assert item["font_link"].startswith(V1 + "/exports/")
        assert item["font_size_kb"] > 0


def test_only_source_outputs_fonts_variant_with_original_only(api: Api, app):
    """ONLY_SOURCE：1 个 Output → 2 份；带字体版只含 i/of/ow/ofk/ops、lang=source。"""
    fx = make_project(api, targets=["zh-CN", "zh-TW"])
    pid = fx["pid"]
    s1, s2, s3 = fx["sids"]
    add_font_identity(
        app,
        kind=1,
        family="黑体W12",
        family_key="heiti-w12",
        weight_key="H",
        ps_names=["Heiti-W12-PS"],
    )
    add_font_identity(app, kind=2, family="黑体", family_key="heiti", weight_key="R", ps_names=["SimHei"])
    put_typeset(
        api,
        pid,
        "zh-CN",
        [
            {
                "source_id": s1,
                "original_text": "圆体原文",
                "original_family_key": "圆体原文",
                "weight": "M",
                "replacement_family_key": "heiti",
                "replacement_weight": "R",
                "replacement_manual": True,
            },
            {
                "source_id": s2,
                "original_text": "",
                "original_family_key": "1|heiti-w12|n",
                "weight": "H",
            },
        ],
    )
    # s3：两个 target 各一行（原文多语言共享；取 tlfid 最小 = 先建的 zh-CN 行）
    put_typeset(api, pid, "zh-CN", [{"source_id": s3, "original_text": "简中原文体", "weight": "R"}])
    put_typeset(api, pid, "zh-TW", [{"source_id": s3, "original_text": "繁體原文體", "weight": "R"}])

    res = post_outputs(api, pid, {"type": 2})
    assert res.status_code == 200, res.text
    out = res.json()[0]
    assert out["font_file_name"] == out["file_name"][:-4] + ".fonts.txt"
    assert out["font_link"] == f"{V1}/exports/{out['id']}/{out['id']}.fonts.txt"
    assert out["font_size_kb"] > 0
    std = download(api, out["link"]).content.decode("utf-8")
    fonts = download(api, out["font_link"]).content.decode("utf-8")
    assert strip_fonts_block(fonts) == std
    objs = fonts_json_lines(fonts)
    assert objs[0] == {"kind": "meta", "v": 1, "lang": "source"}
    assert _strip_font_meta(objs[1]["labels"]) == [
        {"i": 1, "of": "圆体原文", "ow": "M", "ofk": "圆体原文"},
        {
            "i": 2,
            "of": "黑体W12",
            "ow": "H",
            "ofk": "1|heiti-w12|n",
            "ops": ["Heiti-W12-PS"],
        },
    ]
    assert _strip_font_meta(objs[2]["labels"]) == [{"i": 1, "of": "简中原文体", "ow": "R"}]
    # 原文导出：绝不带替换字体字段（rf/rw/rfk/rm/rps）
    for file_obj in objs[1:]:
        for label in file_obj["labels"]:
            assert not ({"rf", "rw", "rfk", "rm", "rps"} & set(label))
    assert "欢迎你" not in std and "欢迎你" not in fonts


def test_font_edit_reexport_replaces_both_files(api: Api, app):
    """改 typeset_font 后重导（客户端不限流、同键覆盖）：两份文件都换；ALL 互不影响。"""
    fx = make_project(api)  # zh-CN
    pid = fx["pid"]
    s1, s2, s3 = fx["sids"]
    for sid, text in ((s1, "第一框译文"), (s2, "第二框译文"), (s3, "第三框译文")):
        assert api.post(
            f"/sources/{sid}/translations",
            json={"content": text, "target_id": "zh-CN"},
        ).status_code == 200
    add_font_identity(
        app, kind=1, family="黑体W12", family_key="heiti-w12", weight_key="H", ps_names=["Heiti-W12-PS"]
    )
    add_font_identity(app, kind=2, family="黑体", family_key="heiti", weight_key="R", ps_names=["SimHei"])
    item = {
        "source_id": s1,
        "original_text": "",
        "original_family_key": "1|heiti-w12|n",
        "weight": "H",
        "replacement_family_key": "2|heiti|n",
        "replacement_weight": "R",
        "replacement_manual": False,
    }
    put_typeset(api, pid, "zh-CN", [item])

    first = post_outputs(api, pid, {"type": 1}).json()
    assert len(first) == 1
    out1 = first[0]
    std1 = download(api, out1["link"]).content.decode("utf-8")
    fonts1 = download(api, out1["font_link"]).content.decode("utf-8")
    assert '"rw":"R"' in fonts1 and '"rf":"黑体"' in fonts1
    exports_dir = api.app.state.storage.root / "exports" / out1["id"]
    assert sorted(p.name for p in exports_dir.iterdir()) == [
        f"{out1['id']}.fonts.txt",
        f"{out1['id']}.txt",
    ]

    # 改替换字重 → 重新导出：同 oid / 同 link 覆盖，两个文件都更新
    put_typeset(api, pid, "zh-CN", [{**item, "replacement_weight": "B"}])
    second = post_outputs(api, pid, {"type": 1}).json()
    assert [o["id"] for o in second] == [out1["id"]]
    out2 = second[0]
    assert out2["link"] == out1["link"] and out2["font_link"] == out1["font_link"]
    std2 = download(api, out2["link"]).content.decode("utf-8")
    fonts2 = download(api, out2["font_link"]).content.decode("utf-8")
    assert std2 == std1  # 标准文本未变
    assert '"rw":"B"' in fonts2 and '"rw":"R"' not in fonts2
    assert strip_fonts_block(fonts2) == std2
    assert sorted(p.name for p in exports_dir.iterdir()) == [
        f"{out1['id']}.fonts.txt",
        f"{out1['id']}.txt",
    ]
    assert len(api.get(f"/projects/{pid}/outputs").json()) == 1

    # ALL（不同类型）与 ONLY_TEXT 互不覆盖：ZIP 内含两种文本
    all_out = post_outputs(api, pid, {"type": 0}).json()[0]
    assert all_out["id"] != out1["id"]
    assert all_out["font_file_name"] == "" and all_out["font_link"] is None
    entries = zip_entries(download(api, all_out["link"]).content)
    assert "translations/zh-CN.txt" in entries
    assert "translations/zh-CN.fonts.txt" in entries
    assert strip_fonts_block(
        entries["translations/zh-CN.fonts.txt"].decode("utf-8")
    ) == entries["translations/zh-CN.txt"].decode("utf-8")
    # 文本导出仍可下载（ALL 没把它清掉）
    assert download(api, out2["font_link"]).status_code == 200
    assert download(api, out2["link"]).content.decode("utf-8") == std1


def test_output_table_has_font_columns_and_old_db_gets_them(tmp_path: Path):
    """旧库 output 表（无带字体版 3 列）→ 打开时 migrate 自动 ALTER 补齐（add-only）。"""
    data_dir = tmp_path / "ws"
    app = create_app(data_dir=data_dir)
    db_path = str(app.state.db.path)
    cols = {str(r[1]) for r in app.state.db.conn.execute("PRAGMA table_info(output)")}
    assert {"font_file_name", "font_stored_name", "font_size_kb"} <= cols
    app.state.db.close()

    # 模拟旧库：DROP 掉 3 列（SQLite >= 3.35）
    conn = sqlite3.connect(db_path)
    for col in ("font_file_name", "font_stored_name", "font_size_kb"):
        conn.execute(f"ALTER TABLE output DROP COLUMN {col}")
    conn.commit()
    conn.close()

    app2 = create_app(data_dir=data_dir)
    try:
        cols2 = {str(r[1]) for r in app2.state.db.conn.execute("PRAGMA table_info(output)")}
        assert {"font_file_name", "font_stored_name", "font_size_kb"} <= cols2
    finally:
        app2.state.db.close()


# ---------------------------------------------------------------------------
# task-305：带字体版 #MOEFLOW-FONTS 标签追加可选 dir（手动横竖排）与 box（框 bbox）
# ---------------------------------------------------------------------------
def test_font_label_payload_includes_dir_and_box_from_source():
    """font_label_payload(source=...) 带 dir（text_direction 别名/归一）与 box（vertices_json→归一化外接矩形）。"""
    from moeflow_client import exporting

    base = {"i": 1}
    # 无 source → 旧输出（只有 i；不动旧行为）
    assert exporting.font_label_payload(1, None) == base
    # 有 source 但无方向 / 无框 → 仍只有 i
    # task-313：source.slid 作为稳定框标识写入（缓存 key/manifest 用）；无方向/框时只有 i/slid
    assert exporting.font_label_payload(1, None, source={"slid": "s1", "content": "x"}) == {"i": 1, "slid": "s1"}
    # 手动 horizontal + 8 浮点 vertices → dir/box
    src = {
        "slid": "s1",
        "text_direction": "horizontal",
        "vertices": "[0.1,0.2,0.5,0.2,0.5,0.6,0.1,0.6]",
    }
    out = exporting.font_label_payload(1, None, source=src)
    assert out == {
        "i": 1,
        "slid": "s1",
        "dir": "horizontal",
        "box": [0.1, 0.2, 0.5, 0.6],
        "poly": [0.1, 0.2, 0.5, 0.2, 0.5, 0.6, 0.1, 0.6],
    }
    # 别名：manualOrientation / textDirection；4 点（l,t,r,b）也接受
    assert exporting.font_label_payload(2, None, source={"manual_orientation": "vertical", "vertices": [0.2, 0.3, 0.4, 0.9]}) == {
        "i": 2,
        "dir": "vertical",
        "box": [0.2, 0.3, 0.4, 0.9],
        "poly": [0.2, 0.3, 0.4, 0.3, 0.4, 0.9, 0.2, 0.9],
    }
    assert exporting.font_label_payload(3, None, source={"textDirection": "horizontal"}) == {"i": 3, "dir": "horizontal"}
    # 非法 / 缺失 / 空框 / 无面积 → 忽略
    bad = exporting.font_label_payload(4, None, source={"text_direction": "diagonal", "vertices": "[]"})
    assert bad == {"i": 4}
    assert exporting.font_label_payload(5, None, source={"vertices": "[0.1,0.1,0.1,0.5,0.1,0.5,0.1,0.5]"}) == {"i": 5}
    # NULL / auto → 不写 dir
    assert exporting.font_label_payload(6, None, source={"text_direction": None}) == {"i": 6}


def test_export_all_fonts_txt_contains_dir_box_labels_and_standard_txt_unchanged():
    """`build_export(ALL)`：translations/<code>.fonts.txt 的 labels 带 dir/box；标准 txt 不变。"""
    import io
    import json
    import zipfile

    from moeflow_client import exporting

    project = {"pid": "p1", "name": "DirProbe", "intro": "", "source_language": "ja", "create_time": 0, "edit_time": 0}
    targets = [{"id": "t1", "code": "zh-CN", "name": "中文（简体）", "sort": 1}]
    png = b"\x89PNG\r\n\x1a\n"  # 只用于 build_export 的 image_reader（不解析）
    pages = [
        {
            "fid": "f1",
            "name": "0001.png",
            "sources": [
                {
                    "slid": "s1",
                    "content": "A",
                    "x": 0.2,
                    "y": 0.1,
                    "position_type": 1,
                    "text_direction": "horizontal",
                    "vertices": "[0.1,0.1,0.5,0.1,0.5,0.2,0.1,0.2]",
                    "translations": {"zh-CN": {"content": "横排手动", "proofread_content": ""}},
                },
                {
                    "slid": "s2",
                    "content": "B",
                    "x": 0.3,
                    "y": 0.3,
                    "position_type": 1,
                    "text_direction": None,
                    "vertices": "[0.2,0.3,0.4,0.3,0.4,0.6,0.2,0.6]",
                    "translations": {"zh-CN": {"content": "竖排自动", "proofread_content": ""}},
                },
            ],
        }
    ]
    res = exporting.build_export(
        output_type=exporting.OUTPUT_TYPE_ALL,
        output_id="o1",
        project=project,
        targets=targets,
        pages=pages,
        image_reader=lambda fid: png,
    )
    z = zipfile.ZipFile(io.BytesIO(res.data))
    fonts_text = z.read("translations/zh-CN.fonts.txt").decode("utf-8")
    std_text = z.read("translations/zh-CN.txt").decode("utf-8")
    # 标准 LabelPlus 文本不变（dir/box 只在 #MOEFLOW-FONTS 块里）
    assert "#MOEFLOW-FONTS" not in std_text
    assert '"dir"' not in std_text and '"box"' not in std_text
    file_line = next(line for line in fonts_text.splitlines() if '"kind":"file"' in line)
    block = json.loads(file_line)
    labels = block["labels"]
    assert labels[0] == {
        "i": 1,
        "slid": "s1",
        "position_type": 1,
        "dir": "horizontal",
        "box": [0.1, 0.1, 0.5, 0.2],
        "poly": [0.1, 0.1, 0.5, 0.1, 0.5, 0.2, 0.1, 0.2],
    }
    assert labels[1] == {
        "i": 2,
        "slid": "s2",
        "position_type": 1,
        "box": [0.2, 0.3, 0.4, 0.6],
        "poly": [0.2, 0.3, 0.4, 0.3, 0.4, 0.6, 0.2, 0.6],
    }
    # 文本正文随字体块之后照常存在
    assert "横排手动" in std_text and "竖排自动" in std_text


def test_task306_label_polygon_normalized_and_pixel_units():
    """task-306：poly = source.vertices_json 归一化 8 浮点；旧像素单位按页面尺寸换算；非法忽略。"""
    from moeflow_client import exporting

    src = {"vertices": "[0.1,0.2,0.5,0.2,0.5,0.6,0.1,0.6]"}
    payload = exporting.font_label_payload(1, None, source=src)
    assert payload["poly"] == [0.1, 0.2, 0.5, 0.2, 0.5, 0.6, 0.1, 0.6]
    assert payload["box"] == [0.1, 0.2, 0.5, 0.6]
    # 4 标量 bbox → 8 浮点矩形
    assert exporting._label_polygon({"vertices": [0.2, 0.3, 0.4, 0.9]}) == [
        0.2, 0.3, 0.4, 0.3, 0.4, 0.9, 0.2, 0.9
    ]
    # 旧像素单位（>1.5）按页面宽高换算；无尺寸 → None
    px_src = {"vertices": "[90,120,450,120,450,360,90,360]"}  # 900×600 页 → 0.1..0.5 / 0.2..0.6
    assert exporting._label_polygon(px_src, 900, 600) == [0.1, 0.2, 0.5, 0.2, 0.5, 0.6, 0.1, 0.6]
    assert exporting._label_polygon(px_src) is None
    assert exporting.font_label_payload(1, None, source=px_src, page_width=900, page_height=600)["poly"] == [
        0.1, 0.2, 0.5, 0.2, 0.5, 0.6, 0.1, 0.6
    ]
    # 无面积/非法 → 不写 poly（仍可写 box）
    bad = exporting.font_label_payload(2, None, source={"vertices": "[0.1,0.1,0.1,0.5,0.1,0.5,0.1,0.5]"})
    assert "poly" not in bad
    assert "box" not in bad
    # 4 对点形式也可
    assert exporting._label_polygon({"vertices": [[0.1, 0.2], [0.5, 0.2], [0.5, 0.6], [0.1, 0.6]]}) == [
        0.1, 0.2, 0.5, 0.2, 0.5, 0.6, 0.1, 0.6
    ]
