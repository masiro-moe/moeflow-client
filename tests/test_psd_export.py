"""项目 → PSD 分层文件（task-231）：客户端本地导出 type=3 测试。

覆盖：
* `POST /local/v1/projects/{pid}/outputs {"type": 3}` → 每目标语言 1 个 Output（target/language
  齐全、file_name = `<项目> - <语言名> - PSD.zip`、link/status/size_kb）；
* 下载 ZIP 结构：`PSD/P01.psd …`（每页一个、`8BPS` 头、大小 > 0、页数 = 文件数）+
  `manifest.json`（语言/页/文字层/耗时）+ `说明.txt`；
* 多目标语言 → 每种语言一个独立 ZIP / 独立 oid，各自 `--lang` 与 manifest.language 正确；
* 同键重导 → 复用 oid/link 覆盖，同键 1 条；改译文后重导内容变化；
* 失败降级：缺 Node / 缺 psd-studio / 缺 cli.mjs / 缺 node_modules → 422
  `PSD_TOOL_UNAVAILABLE`（中文可操作文案，不 500、不落库）；CLI 失败 / 无输出 / 8BPS 头无效 /
  页数不一致 → 422 `PSD_GENERATION_FAILED`；超时 → 422 `PSD_TIMEOUT`（子进程被终止）；
* 无目标语言 → 422 `OUTPUT_NO_TARGETS`；无图片页 → 422 `PSD_NO_PAGES`；`scope=CHAPTER` → 422；
* 不影响 0/1/2：先导 ALL（0）再导 PSD（3），两条互不覆盖、均可下载；
* 真引擎集成（本机有 Node + psd-studio 才跑）：2 页 fixture → 真 PSD（8BPS、真大小）；
* 路径解析优先级：env > config.toml [psd] > 自动探测；超时 env 解析。

测试用 **fake psd-studio**（`cli.mjs` 实为 Python 脚本，`MOEFLOW_PSD_NODE=sys.executable`）：
不依赖 Node、确定性、毫秒级；真引擎另有单独 integration 用例。
"""

from __future__ import annotations

import asyncio
import io
import json
import socket
import sqlite3
import sys
import time
import urllib.parse
import zipfile
from pathlib import Path

import httpx
import pytest
from PIL import Image

from moeflow_client import db as db_module
from moeflow_client import exporting, psd_export
from moeflow_client.app import create_app

V1 = "/local/v1"
PROJECT_NAME = "演示 · 第01话 试炼"

# ---------------------------------------------------------------------------
# 零网络守卫（与 test_exports 同款；本文件独立）
# ---------------------------------------------------------------------------
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", ""}


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    attempts: list[tuple[str, object]] = []
    real_connect = socket.socket.connect
    real_create_connection = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def _is_local(host: str) -> bool:
        return host in _LOCAL_HOSTS or str(host).startswith("127.")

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


def new_project(api: Api, *, name: str = PROJECT_NAME, targets=("zh-CN",)) -> dict:
    res = api.post(
        "/user/projects",
        json={
            "name": name,
            "intro": "PSD 导出测试",
            "source_language": "ja",
            "target_languages": list(targets),
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


def upload_file(api: Api, pid: str, name: str, data: bytes) -> dict:
    res = api.post(f"/projects/{pid}/files", files={"file": (name, data, "image/png")})
    assert res.status_code == 200, res.text
    return res.json()


def create_source(api: Api, fid: str, *, x: float, y: float, content: str = "", pt: int = 1) -> dict:
    res = api.post(
        f"/files/{fid}/sources",
        json={"x": x, "y": y, "content": content, "position_type": pt},
    )
    assert res.status_code == 201, res.text
    return res.json()


def add_translation(api: Api, sid: str, lang: str, content: str) -> None:
    res = api.post(f"/sources/{sid}/translations", json={"content": content, "target_id": lang})
    assert res.status_code == 200, res.text


def make_project(api: Api, *, targets=("zh-CN",), name: str = PROJECT_NAME) -> dict:
    """2 页 / 3 框的小 fixture（P01: 2 框；P02: 1 框）。"""
    project = new_project(api, name=name, targets=targets)
    pid = project["id"]
    f1 = upload_file(api, pid, "P01.png", make_png(color=(200, 60, 60)))
    f2 = upload_file(api, pid, "P02.png", make_png(color=(60, 120, 200)))
    s1 = create_source(api, f1["id"], x=0.2, y=0.1, content="ようこそ、\n冒険者さん", pt=1)
    s2 = create_source(api, f1["id"], x=0.65, y=0.5, content="", pt=2)
    s3 = create_source(api, f2["id"], x=0.31, y=0.42, content="「さあ、行こう」", pt=1)
    return {
        "project": project,
        "pid": pid,
        "files": [f1, f2],
        "fids": [f1["id"], f2["id"]],
        "sources": [s1, s2, s3],
        "sids": [s1["id"], s2["id"], s3["id"]],
    }


def add_translations(api: Api, fx: dict, lang: str, texts: list[str]) -> None:
    for sid, text in zip(fx["sids"], texts):
        add_translation(api, sid, lang, text)


def post_outputs(api: Api, pid: str, body: dict | None = None) -> httpx.Response:
    return api.post(f"/projects/{pid}/outputs", json=body or {})


def download(api: Api, link: str) -> httpx.Response:
    assert link.startswith(V1 + "/exports/"), link
    return api.request("GET", link)


def zip_entries(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


# ---------------------------------------------------------------------------
# fake psd-studio（cli.mjs 是 Python 脚本；MOEFLOW_PSD_NODE=sys.executable）
# ---------------------------------------------------------------------------
FAKE_CLI_SOURCE = r'''
import json
import os
import sys
import time
import zipfile
from pathlib import Path

MODE = os.environ.get("FAKE_PSD_MODE", "ok")
args = sys.argv[1:]
args_file = os.environ.get("FAKE_PSD_ARGS_FILE")
if args_file:
    try:
        Path(args_file).write_text(json.dumps(sys.argv[1:], ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
input_path = None
out_dir = None
lang = None
languages = []
i = 0
while i < len(args):
    a = args[i]
    if a == "--out":
        out_dir = args[i + 1]; i += 2
    elif a == "--lang":
        lang = args[i + 1]; i += 2
    elif a == "--languages":
        languages = [x for x in args[i + 1].split(",") if x]; i += 2
    elif a == "--tracking":
        i += 2
    elif a in ("--auto-whiten", "--no-layer-group", "--index", "--whiten-experimental", "--no-whiten-solid-bg", "--whiten-solid-bg",
               "--whiten-texture-auto", "--no-whiten-texture-auto", "--whiten-auto-outside", "--no-whiten-auto-outside"):
        i += 1
    elif a == "--json":
        i += 1
    elif a.startswith("--"):
        i += 2
    else:
        input_path = a; i += 1

def fail(message, code=1):
    print(json.dumps({"ok": False, "error": message}))
    sys.exit(code)

if MODE == "timeout":
    time.sleep(30)
if MODE == "garbage":
    print("this is not json from fake psd-studio")
    sys.exit(1)
if MODE == "fail":
    fail("模拟 psd-studio 失败（fake）")
if not input_path or not out_dir or not (lang or languages):
    fail("fake cli: missing --out / --lang / input")
if not lang:
    lang = languages[0]
multi = len(languages) >= 2

with zipfile.ZipFile(input_path) as z:
    names = z.namelist()
    if "project.json" not in names:
        fail("fake cli: input zip 缺 project.json（应先复用 ALL 导出）")
    fonts_name = f"translations/{lang}.fonts.txt"
    if fonts_name not in names:
        fail(f"fake cli: 输入 zip 缺 {fonts_name}")
    fonts_text = z.read(fonts_name).decode("utf-8")
    images = sorted(n for n in names if n.startswith("images/"))
    if not images:
        fail("fake cli: 输入 zip 没有 images/")

labels_by_file = {}
total_labels = 0
for line in fonts_text.splitlines():
    line = line.strip()
    if not line.startswith("{"):
        continue
    try:
        obj = json.loads(line)
    except ValueError:
        continue
    if obj.get("kind") == "file":
        count = len(obj.get("labels") or [])
        labels_by_file[obj.get("name")] = count
        total_labels += count

out = Path(out_dir)
out.mkdir(parents=True, exist_ok=True)
outputs = []
for n in images:
    image_name = n.split("/", 1)[1]
    stem = Path(image_name).stem
    psd_name = stem + ".psd"
    text_layers = labels_by_file.get(image_name, 0)
    lang_blob = ",".join(languages) if multi else lang
    data = b"8BPS" + b"\x00" + f"{lang_blob}|{image_name}|{text_layers}|".encode("utf-8") + fonts_text.encode("utf-8")
    if MODE == "bad-header":
        data = b"NOTPSD" + data[6:]
    if MODE == "empty":
        data = b""
    if MODE != "no-outputs":
        (out / psd_name).write_bytes(data)
    outputs.append({
        "file": psd_name,
        "name": image_name,
        "width": 48,
        "height": 36,
        "textLayers": text_layers,
        "indexLayers": 0,
        "skippedLabels": 0,
        "missingImage": False,
        "fontsUsed": {"SimSun": text_layers},
        "warnings": [],
    })

stats_pages = len(images)
if MODE == "mismatch":
    stats_pages = len(images) + 7
if MODE == "no-outputs":
    outputs = []
    stats_pages = 0

payload = {
    "ok": True,
    "outputs": outputs,
    "pages": outputs,
    "stats": {
        "pages": stats_pages,
        "textLayers": total_labels,
        "indexLayers": 0,
        "skippedLabels": 0,
        "missingImages": 0,
        "skippedFiles": 0,
        "textOnlyPages": 0,
    },
    "warnings": [],
    "skipped": [],
    "missingImages": [],
    "language": lang,
    "languages": (languages if multi else []),
    "outDir": str(out),
}
if MODE == "wrong-lang":
    if multi:
        # 旧 psd-studio 不认 --languages：能跑但只导了一个语言 → 回 languages=[]
        payload["languages"] = []
    else:
        payload["ok"] = False
        payload["error"] = "找不到语言「zh-CN」。可用语言：zz-ZZ"
        payload["code"] = "LANG_NOT_FOUND"
        payload["language"] = "zz-ZZ"
print(json.dumps(payload))
'''


@pytest.fixture
def fake_psd(monkeypatch, tmp_path):
    """最小 fake psd-studio 目录 + env（node=当前 Python）→ 确定性、毫秒级。"""
    studio = tmp_path / "fake-psd-studio"
    studio.mkdir()
    (studio / "cli.mjs").write_text(FAKE_CLI_SOURCE, encoding="utf-8")
    dep = studio / "node_modules" / "ag-psd"
    dep.mkdir(parents=True)
    (dep / "package.json").write_text('{"name": "ag-psd"}', encoding="utf-8")
    monkeypatch.setenv("MOEFLOW_PSD_NODE", sys.executable)
    monkeypatch.setenv("MOEFLOW_PSD_STUDIO_DIR", str(studio))
    monkeypatch.delenv("MOEFLOW_PSD_TIMEOUT_S", raising=False)
    monkeypatch.setenv("FAKE_PSD_MODE", "ok")
    return studio


# ===========================================================================
# 1. 正常链路（fake 引擎）
# ===========================================================================
def test_psd_export_single_language_zip(api: Api, fake_psd, app):
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你，冒险者", "第二框", "「走吧」"])

    res = post_outputs(api, fx["pid"], {"type": 3})
    assert res.status_code == 200, res.text
    created = res.json()
    assert len(created) == 1
    out = created[0]

    assert out["type"] == 3
    assert out["status"] == 4
    assert out["scope"] == "FULL"
    # task-287：PSD 一份（多语言合并）→ target 为 None（一条 Output，语言记在 manifest.languages）
    assert out["target"] is None
    # 单语言保持旧命名 `<项目> - <语言名> - PSD.zip`（向后兼容）
    assert out["file_name"] == f"{PROJECT_NAME} - 中文（简体） - PSD.zip"
    assert out["link"] == f"{V1}/exports/{out['id']}/{out['id']}.zip"
    assert out["size_kb"] > 0
    assert out["font_file_name"] == "" and out["font_link"] is None
    assert out["font_size_kb"] == 0
    assert out["chapter_id"] is None and out["chapter_name"] is None

    dl = download(api, out["link"])
    assert dl.status_code == 200, dl.text
    assert dl.headers["content-type"].startswith("application/zip")
    disposition = urllib.parse.unquote(dl.headers["content-disposition"])
    assert "PSD.zip" in disposition and "中文（简体）" in disposition

    entries = zip_entries(dl.content)
    assert set(entries) == {"PSD/P01.psd", "PSD/P02.psd", "manifest.json", "说明.txt"}
    # 每页一个 PSD、非空、8BPS 头；fake 引擎把语言写进 PSD 字节（验证 --lang 选中了译文）
    for name in ("PSD/P01.psd", "PSD/P02.psd"):
        data = entries[name]
        assert len(data) > 0
        assert data[:4] == b"8BPS"
        assert b"zh-CN|" in data

    manifest = json.loads(entries["manifest.json"].decode("utf-8"))
    assert manifest["language"] == "zh-CN"
    assert manifest["languages"] == ["zh-CN"]
    assert manifest["languageName"] == "中文（简体）"
    assert manifest["project"] == {"id": fx["pid"], "name": PROJECT_NAME}
    assert manifest["outputId"] == out["id"]
    assert manifest["source"] == f"{PROJECT_NAME}.zip"
    assert manifest["durationMs"] >= 0
    assert manifest["stats"]["pages"] == 2
    assert [p["file"] for p in manifest["pages"]] == ["PSD/P01.psd", "PSD/P02.psd"]
    assert [p["source"] for p in manifest["pages"]] == ["P01.png", "P02.png"]
    assert manifest["pages"][0]["textLayers"] == 2
    assert manifest["pages"][1]["textLayers"] == 1
    assert manifest["pages"][0]["psdSize"] == len(entries["PSD/P01.psd"])
    assert manifest["warnings"] == []
    assert "PSD" in entries["说明.txt"].decode("utf-8")

    # GET 列表：新 → 旧；type=3 的 target / link / size 同构
    listed = api.get(f"/projects/{fx['pid']}/outputs").json()
    assert len(listed) == 1
    assert listed[0]["id"] == out["id"]
    assert listed[0]["type"] == 3 and listed[0]["link"] == out["link"]

    # 不发 POST 也不会多出别的导出
    assert len(api.get(f"/projects/{fx['pid']}/outputs").json()) == 1


def test_psd_export_multilang_one_zip_per_language(api: Api, fake_psd):
    """task-287：目标语言多选（缺省全部）→ 一份 PSD ZIP，一条 Output（target=None），
    CLI 收到 `--languages zh-CN,zh-TW`（一份多语言，每语言一个顶层大组由 psd-studio 生成）。"""
    fx = make_project(api, targets=["zh-CN", "zh-TW"])
    add_translations(api, fx, "zh-CN", ["欢迎你，冒险者", "第二框", "「走吧」"])
    add_translations(api, fx, "zh-TW", ["歡迎你，冒險者", "第二框", "「走吧」"])

    res = post_outputs(api, fx["pid"], {"type": 3})
    assert res.status_code == 200, res.text
    created = res.json()
    assert len(created) == 1
    out = created[0]
    assert out["type"] == 3 and out["status"] == 4
    assert out["target"] is None
    assert out["file_name"] == f"{PROJECT_NAME} - PSD.zip"
    entries = zip_entries(download(api, out["link"]).content)
    manifest = json.loads(entries["manifest.json"])
    assert manifest["language"] == "zh-CN" and manifest["languages"] == ["zh-CN", "zh-TW"]
    assert manifest["languageGroups"] == [
        {"code": "zh-CN", "name": "中文（简体）"},
        {"code": "zh-TW", "name": "中文（繁体）"},
    ]
    assert manifest["options"]["languages"] == ["zh-CN", "zh-TW"]
    # fake 引擎把语言列表写进 PSD 字节（验证 --languages 传给了 CLI）
    assert b"zh-CN,zh-TW|" in entries["PSD/P01.psd"]
    assert len(entries) == 4
    assert len(api.get(f"/projects/{fx['pid']}/outputs").json()) == 1


def test_psd_export_languages_subset_selection_and_validation(api: Api, fake_psd):
    """task-287：`languages` 子集（只选 zh-TW）→ 单语言旧结构/旧命名；非法/空 → 422。"""
    fx = make_project(api, targets=["zh-CN", "zh-TW"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    add_translations(api, fx, "zh-TW", ["歡迎你", "第二框", "「走吧」"])

    res = post_outputs(api, fx["pid"], {"type": 3, "languages": ["zh-TW"]})
    assert res.status_code == 200, res.text
    out = res.json()[0]
    assert out["file_name"] == f"{PROJECT_NAME} - 中文（繁体） - PSD.zip"
    entries = zip_entries(download(api, out["link"]).content)
    manifest = json.loads(entries["manifest.json"])
    assert manifest["languages"] == ["zh-TW"] and manifest["language"] == "zh-TW"
    assert manifest["languageGroups"] == []
    assert b"zh-TW|" in entries["PSD/P01.psd"]

    bad = post_outputs(api, fx["pid"], {"type": 3, "languages": ["xx-XX"]})
    assert bad.status_code == 422 and bad.json()["code"] == "PSD_LANGUAGE_INVALID"
    empty = post_outputs(api, fx["pid"], {"type": 3, "languages": []})
    assert empty.status_code == 422 and empty.json()["code"] == "PSD_LANGUAGE_REQUIRED"
    # 语言顺序按项目目标语言顺序归一（与请求顺序无关）
    res2 = post_outputs(api, fx["pid"], {"type": 3, "languages": ["zh-TW", "zh-CN"]})
    assert res2.status_code == 200, res2.text
    manifest2 = json.loads(zip_entries(download(api, res2.json()[0]["link"]).content)["manifest.json"])
    assert manifest2["languages"] == ["zh-CN", "zh-TW"]


def test_psd_export_does_not_break_all_export(api: Api, fake_psd):
    """先导 ALL(0) 再导 PSD(3)：各自独立键、互不覆盖、均可下载；ALL 内容不变。"""
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你，冒险者", "第二框", "「走吧」"])

    all_res = post_outputs(api, fx["pid"], {"type": 0})
    assert all_res.status_code == 200, all_res.text
    all_out = all_res.json()[0]
    all_before = download(api, all_out["link"]).content

    psd_res = post_outputs(api, fx["pid"], {"type": 3})
    assert psd_res.status_code == 200, psd_res.text
    psd_out = psd_res.json()[0]
    assert psd_out["id"] != all_out["id"]
    assert psd_out["type"] == 3 and all_out["type"] == 0
    # ALL 记录未被覆盖/清理
    listed = api.get(f"/projects/{fx['pid']}/outputs").json()
    assert {item["id"] for item in listed} == {all_out["id"], psd_out["id"]}
    all_after = download(api, all_out["link"]).content
    assert all_after == all_before
    assert "images/P01.png" in zip_entries(all_after)
    assert "PSD/P01.psd" not in zip_entries(all_after)
    assert "PSD/P01.psd" in zip_entries(download(api, psd_out["link"]).content)


def test_psd_export_reexport_overwrites_same_output(api: Api, fake_psd):
    """同键再次 POST → 复用 oid/link 覆盖（同键仍 1 条）；改译文后 ZIP 内容变化。"""
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["短", "第二框", "「走吧」"])
    first = post_outputs(api, fx["pid"], {"type": 3})
    assert first.status_code == 200, first.text
    out1 = first.json()[0]
    zip1 = download(api, out1["link"]).content

    # 改一条译文（更长）→ 重新导出应覆盖同一 oid
    sid = fx["sids"][0]
    add_translation(
        api, sid, "zh-CN", "这是一段改长很多的译文，用来确认覆盖后内容真的变了"
    )

    second = post_outputs(api, fx["pid"], {"type": 3})
    assert second.status_code == 200, second.text
    out2 = second.json()[0]
    assert out2["id"] == out1["id"]
    assert out2["link"] == out1["link"]
    assert len(api.get(f"/projects/{fx['pid']}/outputs").json()) == 1
    zip2 = download(api, out2["link"]).content
    assert zip2 != zip1, "重导后 ZIP 内容应更新（覆盖）"
    # fake CLI 把带字体 txt 嵌进 PSD 字节 → 新译文能在 PSD 里看到
    assert "改长很多".encode("utf-8") in zip_entries(zip2)["PSD/P01.psd"]
    # 磁盘上同键只有 1 个文件（无旧副本）
    oid_dir = app_exports_dir(api, out1["id"])
    assert sorted(p.name for p in oid_dir.iterdir()) == [f"{out1['id']}.zip"]


def app_exports_dir(api: Api, oid: str) -> Path:
    root = Path(api.app.state.storage.root) / "exports" / oid
    assert root.is_dir()
    return root


# ===========================================================================
# 2. 失败降级：缺 Node / psd-studio / CLI 失败 / 超时 → 422 可读文案
# ===========================================================================
def test_psd_export_missing_node_gives_friendly_422(api: Api, fake_psd, monkeypatch, tmp_path):
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    missing = tmp_path / "no-such-node" / "node.exe"
    monkeypatch.setenv("MOEFLOW_PSD_NODE", str(missing))

    res = post_outputs(api, fx["pid"], {"type": 3})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "PSD_TOOL_UNAVAILABLE"
    assert "Node" in body["message"]
    assert "MOEFLOW_PSD_NODE" in body["message"]
    assert str(missing) in body["message"]
    # 不落库、不留空目录
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []
    assert not (Path(api.app.state.storage.root) / "exports").exists()


def test_psd_export_missing_studio_gives_friendly_422(api: Api, fake_psd, monkeypatch, tmp_path):
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    missing = tmp_path / "no-such-studio"
    monkeypatch.setenv("MOEFLOW_PSD_STUDIO_DIR", str(missing))

    res = post_outputs(api, fx["pid"], {"type": 3})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "PSD_TOOL_UNAVAILABLE"
    assert "psd-studio" in body["message"]
    assert "不存在" in body["message"]
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []


def test_psd_export_studio_without_cli_or_modules(api: Api, monkeypatch, tmp_path):
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])

    # 目录在但缺 cli.mjs
    studio = tmp_path / "empty-studio"
    studio.mkdir()
    monkeypatch.setenv("MOEFLOW_PSD_STUDIO_DIR", str(studio))
    monkeypatch.setenv("MOEFLOW_PSD_NODE", sys.executable)
    res = post_outputs(api, fx["pid"], {"type": 3})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "PSD_TOOL_UNAVAILABLE"
    assert "cli.mjs" in body["message"]

    # cli.mjs 在但没装 node_modules
    (studio / "cli.mjs").write_text("// noop", encoding="utf-8")
    res2 = post_outputs(api, fx["pid"], {"type": 3})
    assert res2.status_code == 422, res2.text
    body2 = res2.json()
    assert body2["code"] == "PSD_TOOL_UNAVAILABLE"
    assert "node_modules" in body2["message"] and "npm install" in body2["message"]
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []


def test_psd_export_auto_discovery_failure_message(monkeypatch, tmp_path):
    """自动探测找不到 psd-studio → 引导文案（不要求本机真的没装：候选列表被替换）。"""
    monkeypatch.delenv("MOEFLOW_PSD_STUDIO_DIR", raising=False)
    monkeypatch.delenv("MOEFLOW_PSD_NODE", raising=False)
    monkeypatch.setattr(
        psd_export, "_studio_candidates", lambda data_dir: [tmp_path / "nope-1", tmp_path / "nope-2"]
    )
    with pytest.raises(psd_export.PsdToolUnavailable) as ei:
        psd_export.resolve_psd_env(tmp_path)
    message = str(ei.value)
    assert "psd-studio" in message and "MOEFLOW_PSD_STUDIO_DIR" in message
    assert ei.value.code == "PSD_TOOL_UNAVAILABLE"


def test_psd_export_cli_failure_is_422_not_500(api: Api, fake_psd, monkeypatch):
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    monkeypatch.setenv("FAKE_PSD_MODE", "fail")

    res = post_outputs(api, fx["pid"], {"type": 3})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "PSD_GENERATION_FAILED"
    assert "模拟 psd-studio 失败" in body["message"]
    assert "zh-CN" in body["message"]
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []
    assert not (Path(api.app.state.storage.root) / "exports").exists()


def test_psd_export_cli_garbage_output_is_422(api: Api, fake_psd, monkeypatch):
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    monkeypatch.setenv("FAKE_PSD_MODE", "garbage")

    res = post_outputs(api, fx["pid"], {"type": 3})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "PSD_GENERATION_FAILED"
    assert "执行失败" in body["message"]
    assert "this is not json from fake psd-studio" in body["message"]
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []


@pytest.mark.parametrize("mode", ["bad-header", "empty"])
def test_psd_export_invalid_psd_rejected(api: Api, fake_psd, monkeypatch, mode):
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    monkeypatch.setenv("FAKE_PSD_MODE", mode)

    res = post_outputs(api, fx["pid"], {"type": 3})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "PSD_GENERATION_FAILED"
    assert ("8BPS" in body["message"]) or ("空文件" in body["message"])
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []


def test_psd_export_page_count_mismatch_rejected(api: Api, fake_psd, monkeypatch):
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    monkeypatch.setenv("FAKE_PSD_MODE", "mismatch")

    res = post_outputs(api, fx["pid"], {"type": 3})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "PSD_GENERATION_FAILED"
    assert "页数不一致" in body["message"]
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []


def test_psd_export_no_outputs_rejected(api: Api, fake_psd, monkeypatch):
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    monkeypatch.setenv("FAKE_PSD_MODE", "no-outputs")

    res = post_outputs(api, fx["pid"], {"type": 3})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "PSD_GENERATION_FAILED"
    assert "没有生成任何 PSD" in body["message"]


def test_psd_export_timeout_kills_and_returns_422(api: Api, fake_psd, monkeypatch):
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    monkeypatch.setenv("FAKE_PSD_MODE", "timeout")
    monkeypatch.setenv("MOEFLOW_PSD_TIMEOUT_S", "0.6")

    started = time.time()
    res = post_outputs(api, fx["pid"], {"type": 3})
    elapsed = time.time() - started
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "PSD_TIMEOUT"
    assert "超时" in body["message"] and "MOEFLOW_PSD_TIMEOUT_S" in body["message"]
    assert elapsed < 10, f"超时后应立即返回（实际 {elapsed:.1f}s；子进程应已被杀）"
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []


def test_psd_export_rejects_wrong_language_picked(api: Api, fake_psd, monkeypatch):
    """CLI 选错语言（LANG_NOT_FOUND / 旧版忽略 --lang）→ 422 可读中文（防静默把简中写进繁中 PSD）。"""
    fx = make_project(api, targets=["zh-CN", "zh-TW"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    add_translations(api, fx, "zh-TW", ["歡迎你", "第二框", "「走吧」"])
    monkeypatch.setenv("FAKE_PSD_MODE", "wrong-lang")

    # task-287：缺省 = 全部目标语言（多语言）→ 旧版 CLI 忽略 --languages 时回 languages=[] → 422
    res = post_outputs(api, fx["pid"], {"type": 3})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "PSD_GENERATION_FAILED"
    assert "多语言导出未按请求合并语言" in body["message"]
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []

    # 单语言（只选 zh-CN）：CLI 回 LANG_NOT_FOUND（选了 project.json 的语言）→ 「错误的语言」提示
    res2 = post_outputs(api, fx["pid"], {"type": 3, "languages": ["zh-CN"]})
    assert res2.status_code == 422, res2.text
    body2 = res2.json()
    assert body2["code"] == "PSD_GENERATION_FAILED"
    assert "错误的语言" in body2["message"]
    assert "zh-CN" in body2["message"]
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []


# ===========================================================================
# 3. 参数 / 边界（type=3 专属）
# ===========================================================================
def test_psd_export_no_targets_rejected(api: Api):
    created = api.request(
        "POST",
        f"{V1}/workspace/projects",
        json={"name": "无目标语言项目", "source_language": "ja", "target_languages": []},
    )
    assert created.status_code in (200, 201), created.text
    pid = created.json()["pid"]
    f = upload_file(api, pid, "P01.png", make_png())
    create_source(api, f["id"], x=0.2, y=0.3, content="原文だけ")

    res = post_outputs(api, pid, {"type": 3})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "OUTPUT_NO_TARGETS"
    assert "目标语言" in body["message"]
    assert api.get(f"/projects/{pid}/outputs").json() == []


def test_psd_export_no_pages_rejected(api: Api, fake_psd):
    project = new_project(api, targets=["zh-CN"])
    pid = project["id"]
    res = post_outputs(api, pid, {"type": 3})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "PSD_NO_PAGES"
    assert "图片页" in body["message"]
    assert api.get(f"/projects/{pid}/outputs").json() == []


def test_psd_export_chapter_scope_missing_chapter_is_422(api: Api, fake_psd):
    """task-287：PSD 支持按章节，但 chapter_id 不存在（或项目无章节表）→ 422 CHAPTER_NOT_FOUND。"""
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    res = post_outputs(api, fx["pid"], {"type": 3, "scope": "CHAPTER", "chapter_id": "c_x"})
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "CHAPTER_NOT_FOUND"
    # 缺 chapter_id → 422 CHAPTER_ID_REQUIRED（不再 500/静默全本）
    res2 = post_outputs(api, fx["pid"], {"type": 3, "scope": "CHAPTER"})
    assert res2.status_code == 422, res2.text
    assert res2.json()["code"] == "CHAPTER_ID_REQUIRED"
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []


def test_psd_output_type_constant_is_appended_only():
    assert exporting.OUTPUT_TYPE_ALL == 0
    assert exporting.OUTPUT_TYPE_ONLY_TEXT == 1
    assert exporting.OUTPUT_TYPE_ONLY_SOURCE == 2
    assert exporting.OUTPUT_TYPE_PSD == 3
    assert exporting.OUTPUT_TYPES == (0, 1, 2, 3)
    assert exporting.output_download_name("项目", 3, language_name="中文（简体）") == (
        "项目 - 中文（简体） - PSD.zip"
    )
    # 0/1/2 命名不变
    assert exporting.output_download_name("项目", 0) == "项目.zip"
    assert exporting.output_download_name("项目", 1, language_name="中文（简体）") == (
        "项目 - 中文（简体）.txt"
    )
    assert exporting.output_download_name("项目", 2) == "项目 - 原文.txt"


def test_old_output_table_check_is_widened_for_psd(api: Api, app, fake_psd, tmp_path):
    """旧库（output.type CHECK 只有 0/1/2）打开时自动重建为含 3；旧导出行原样保留。"""
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    res = post_outputs(api, fx["pid"], {"type": 0})
    assert res.status_code == 200, res.text
    all_out = res.json()[0]
    ws = Path(app.state.storage.root)
    app.state.db.close()

    # 模拟旧客户端建出来的库：把 output 表换成只有 (0,1,2) CHECK 的旧 DDL，保留已有行。
    db_path = ws / "app.db"
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    old_cols = [row[1] for row in con.execute("PRAGMA table_info(output)")]
    rows = [dict(row) for row in con.execute("SELECT * FROM output")]
    old_schema = db_module._SCHEMA_V3.replace("(0, 1, 2, 3)", "(0, 1, 2)")
    assert "type IN (0, 1, 2)" in old_schema
    con.executescript("DROP TABLE output;")
    con.executescript(old_schema)
    placeholders = ", ".join("?" for _ in old_cols)
    for row in rows:
        con.execute(
            f"INSERT INTO output({', '.join(old_cols)}) VALUES ({placeholders})",  # noqa: S608
            [row[c] for c in old_cols],
        )
    con.commit()
    # 旧表确实会拒绝 type=3
    with pytest.raises(sqlite3.IntegrityError):
        con.execute(
            "INSERT INTO output(oid, pid, type, created_at) VALUES ('o_x', ?, 3, 1)",
            (fx["pid"],),
        )
    con.close()

    # 重新打开 → 迁移自动放宽 CHECK；旧行仍在
    app2 = create_app(data_dir=ws)
    try:
        con2 = sqlite3.connect(db_path)
        sql = con2.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'output'"
        ).fetchone()[0]
        assert "type IN (0, 1, 2, 3)" in sql
        assert con2.execute("SELECT COUNT(*) FROM output").fetchone()[0] == 1
        old_row = con2.execute("SELECT * FROM output WHERE oid = ?", (all_out["id"],)).fetchone()
        assert old_row is not None
        con2.close()

        api2 = Api(app2)
        psd_res = post_outputs(api2, fx["pid"], {"type": 3})
        assert psd_res.status_code == 200, psd_res.text
        psd_out = psd_res.json()[0]
        listed = api2.get(f"/projects/{fx['pid']}/outputs").json()
        assert {item["id"] for item in listed} == {all_out["id"], psd_out["id"]}
        assert download(api2, psd_out["link"]).status_code == 200
    finally:
        app2.state.db.close()

    # 再开一次：幂等（不重复重建 / 不丢行）
    app3 = create_app(data_dir=ws)
    try:
        assert len(app3.state.db.query_all("SELECT * FROM output")) == 2
    finally:
        app3.state.db.close()


# ===========================================================================
# 4. 路径解析优先级（env > config.toml [psd] > auto）/ 超时解析
# ===========================================================================
def _make_toolchain(root: Path, name: str = "tool") -> tuple[Path, Path]:
    """造一个最小的「可校验」psd-studio 目录 + 一个假 node 文件。"""
    studio = root / f"{name}-studio"
    (studio / "node_modules" / "ag-psd").mkdir(parents=True)
    (studio / "cli.mjs").write_text("// cli", encoding="utf-8")
    node = root / f"{name}-node.exe"
    node.write_bytes(b"MZ")
    return studio, node


def test_resolve_psd_env_env_overrides_config(monkeypatch, tmp_path):
    for name in ("MOEFLOW_PSD_NODE", "MOEFLOW_PSD_STUDIO_DIR", "MOEFLOW_PSD_TIMEOUT_S"):
        monkeypatch.delenv(name, raising=False)
    data_dir = tmp_path / "ws"
    data_dir.mkdir()
    cfg_studio, cfg_node = _make_toolchain(tmp_path, "cfg")
    env_studio, env_node = _make_toolchain(tmp_path, "env")
    (data_dir / "config.toml").write_text(
        f'[psd]\nstudio_dir = "{cfg_studio.as_posix()}"\nnode = "{cfg_node.as_posix()}"\ntimeout_s = 42\n',
        encoding="utf-8",
    )

    from_config = psd_export.resolve_psd_env(data_dir)
    assert from_config.studio_dir == cfg_studio
    assert from_config.node == cfg_node
    assert from_config.cli == cfg_studio / "cli.mjs"
    assert from_config.timeout_s == 42.0

    monkeypatch.setenv("MOEFLOW_PSD_STUDIO_DIR", str(env_studio))
    monkeypatch.setenv("MOEFLOW_PSD_NODE", str(env_node))
    monkeypatch.setenv("MOEFLOW_PSD_TIMEOUT_S", "7.5")
    from_env = psd_export.resolve_psd_env(data_dir)
    assert from_env.studio_dir == env_studio
    assert from_env.node == env_node
    assert from_env.timeout_s == 7.5


def test_resolve_psd_env_config_relative_path_and_bad_timeout(monkeypatch, tmp_path):
    for name in ("MOEFLOW_PSD_NODE", "MOEFLOW_PSD_STUDIO_DIR", "MOEFLOW_PSD_TIMEOUT_S"):
        monkeypatch.delenv(name, raising=False)
    data_dir = tmp_path / "ws"
    data_dir.mkdir()
    # 相对路径按客户端安装目录解析（这里直接写绝对路径 + 非法 timeout → 回落默认 600）
    studio, node = _make_toolchain(tmp_path, "cfg")
    (data_dir / "config.toml").write_text(
        f'[psd]\nstudio_dir = "{studio.as_posix()}"\nnode = "{node.as_posix()}"\ntimeout_s = "abc"\n',
        encoding="utf-8",
    )
    env = psd_export.resolve_psd_env(data_dir)
    assert env.timeout_s == psd_export.DEFAULT_TIMEOUT_S
    monkeypatch.setenv("MOEFLOW_PSD_TIMEOUT_S", "-3")
    assert psd_export.resolve_psd_env(data_dir).timeout_s == psd_export.DEFAULT_TIMEOUT_S
    monkeypatch.setenv("MOEFLOW_PSD_TIMEOUT_S", "999999")
    assert psd_export.resolve_psd_env(data_dir).timeout_s == psd_export.MAX_TIMEOUT_S


# ===========================================================================
# 5. 真引擎集成（本机有 Node + psd-studio 才跑；否则 skip）
# ===========================================================================
def _real_env_or_skip(data_dir):
    try:
        env = psd_export.resolve_psd_env(data_dir)
    except psd_export.PsdToolUnavailable as exc:
        pytest.skip(f"本机没有 Node / psd-studio：{exc}")
    return env


def test_psd_export_real_psd_studio(tmp_path: Path):
    """真 psd-studio CLI：2 页 fixture → 真 PSD（8BPS、大小 > 0、页数 = 文件数）。"""
    app = create_app(data_dir=tmp_path / "ws")
    api = Api(app)
    try:
        _real_env_or_skip(app.state.storage.root)
        fx = make_project(api, targets=["zh-CN"])
        add_translations(api, fx, "zh-CN", ["欢迎你，冒险者", "第二框", "「走吧」"])

        res = post_outputs(api, fx["pid"], {"type": 3})
        assert res.status_code == 200, res.text
        out = res.json()[0]
        assert out["type"] == 3 and out["status"] == 4
        entries = zip_entries(download(api, out["link"]).content)
        psd_names = sorted(n for n in entries if n.startswith("PSD/") and n.endswith(".psd"))
        assert psd_names == ["PSD/P01.psd", "PSD/P02.psd"]
        for name in psd_names:
            data = entries[name]
            assert data[:4] == b"8BPS"
            assert len(data) > 1000, f"{name} 太小（{len(data)} bytes），不像真 PSD"
        manifest = json.loads(entries["manifest.json"])
        assert manifest["language"] == "zh-CN"
        assert manifest["stats"]["pages"] == 2
        assert len(manifest["pages"]) == 2
        assert sum(p["textLayers"] for p in manifest["pages"]) == 3
        assert "说明.txt" in entries
    finally:
        app.state.db.close()


# ===========================================================================
# 6. task-274「导出设置」export_options → psd-studio CLI 参数 / manifest 生效值
# ===========================================================================
EXPORT_OPTIONS_SNAKE = {
    # 前端（ExportModal → toUnderScoreCase）实际发来的形态：snake_case 内层键
    "font": "SimHei",
    "font_size": 18,
    "text_leading": 150,
    "text_direction": "vertical",
    "text_color": "#ff0000",
    "anti_alias": 3,
    "ppi": 300,
    "text_replace": "A->B|C->D",
    "font_mode": "original",
    "auto_whiten": True,
    "auto_whiten_groups": "框外",
    "whiten_algorithm": "text",
    "whiten_fill": "white",
    "whiten_layer_mode": "perBox",
    "whiten_contract": 3,
    "whiten_seed_pad": 6,
    "whiten_solid_bg": False,
    "whiten_texture_auto": False,
    "whiten_auto_outside": False,
    "dialog_overlay_tolerance": 24,
    "no_layer_group": True,
    "output_label_index": True,
    "raster_text": True,
}

EXPECTED_CLI_EXTRA = [
    "--font", "SimHei",
    "--font-size", "18",
    "--leading", "150",
    "--direction", "vertical",
    "--color", "#ff0000",
    "--antialias", "3",
    "--ppi", "300",
    "--replace", "A->B|C->D",
    "--font-mode", "original",
    "--auto-whiten",
    "--whiten-range", "框外",
    "--whiten-algo", "text",
    "--whiten-fill", "white",
    "--whiten-mode", "perBox",
    "--whiten-contract", "3",
    "--whiten-seed-pad", "6",
    "--no-whiten-solid-bg",
    "--no-whiten-texture-auto",
    "--no-whiten-auto-outside",
    "--overlay-tolerance", "24",
    "--no-layer-group",
    "--index",
]


def test_psd_cli_args_maps_every_setting_in_order():
    """export_options（camelCase 或 snake_case）→ psd-studio CLI 参数（名称/值/顺序）。"""
    assert psd_export.build_psd_cli_args(EXPORT_OPTIONS_SNAKE) == EXPECTED_CLI_EXTRA
    camel_options = {
        "font": "SimHei",
        "fontSize": 18,
        "textLeading": 150,
        "textDirection": "vertical",
        "textColor": "#ff0000",
        "antiAlias": 3,
        "ppi": 300,
        "textReplace": "A->B|C->D",
        "fontMode": "original",
        "autoWhiten": True,
        "autoWhitenGroups": "框外",
        "whitenAlgorithm": "text",
        "whitenFill": "white",
        "whitenLayerMode": "perBox",
        "whitenContract": 3,
        "whitenSeedPad": 6,
        "whitenSolidBg": False,
        "whitenTextureAuto": False,
        "whitenAutoOutside": False,
        "dialogOverlayTolerance": 24,
        "noLayerGroup": True,
        "outputLabelIndex": True,
        "rasterText": True,
    }
    assert psd_export.build_psd_cli_args(camel_options) == EXPECTED_CLI_EXTRA


def test_psd_cli_args_defaults_are_empty_and_omit_default_values():
    """不传 / 默认值 → 不额外传任何 CLI 参数（旧 task-231 行为逐项不变）。"""
    assert psd_export.build_psd_cli_args(None) == []
    assert psd_export.build_psd_cli_args({}) == []
    assert psd_export.build_psd_cli_args(
        {"font": "", "fontSize": 0, "textLeading": 120, "textDirection": "keep",
         "textColor": "#000000", "antiAlias": 5, "ppi": 0, "textReplace": "",
         "fontMode": "replace", "dialogOverlayLabelGroups": "",
         "dialogOverlayTolerance": 16, "autoWhiten": False, "autoWhitenGroups": "",
         "whitenAlgorithm": "bubble", "whitenFill": "bubble",
         "whitenLayerMode": "singleGroup", "whitenContract": 2,
         "whitenSeedPad": 4, "noLayerGroup": False,
         "outputLabelIndex": False, "rasterText": True}
    ) == []


def test_psd_cli_args_partial_settings_only_emit_given_flags():
    assert psd_export.build_psd_cli_args({"font": "KaiTi"}) == ["--font", "KaiTi"]
    assert psd_export.build_psd_cli_args({"font_size": 0, "ppi": 0}) == []
    assert psd_export.build_psd_cli_args({"text_leading": 0}) == ["--leading", "0"]
    assert psd_export.build_psd_cli_args({"anti_alias": 0}) == ["--antialias", "0"]
    assert psd_export.build_psd_cli_args({"text_color": "00FF00"}) == ["--color", "#00ff00"]


def test_normalize_psd_export_options_defaults_and_unknown_ignored():
    opts = psd_export.normalize_psd_export_options(None)
    assert opts == psd_export._EXPORT_OPTION_DEFAULTS
    assert opts["textLeading"] == 120 and opts["antiAlias"] == 5 and opts["rasterText"] is True
    # 未知字段忽略（向前兼容）；camel/snake 都能识别
    out = psd_export.normalize_psd_export_options(
        {"foo": 1, "fontSize": 20, "text_color": "#ABCDEF",
         "textureAutoTypo": 1, "whiten_texture_auto_typo": True}
    )
    assert out["fontSize"] == 20 and out["textColor"] == "#abcdef"
    assert "foo" not in out
    assert "textureAutoTypo" not in out and "whiten_texture_auto_typo" not in out
    # R25：未知字段不影响新字段默认值（缺省按 true）
    assert out["whitenTextureAuto"] is True


def test_task306_whiten_migration_aliases_and_cli_mapping():
    """task-306：旧 dialogOverlayLabelGroups 迁移为新安全涂白；显式 autoWhiten 优先；别名/默认值。"""
    # 旧请求：分组非空 → 开启，保留旧分组；CLI 走新安全算法（不再 --overlay-groups）
    o = psd_export.normalize_psd_export_options({"dialogOverlayLabelGroups": "框外"})
    assert o["autoWhiten"] is True and o["autoWhitenGroups"] == "框外"
    assert o["dialogOverlayLabelGroups"] == "框外"  # 旧字段镜像（兼容）
    assert psd_export.build_psd_cli_args({"dialogOverlayLabelGroups": "框外"}) == [
        "--auto-whiten", "--whiten-range", "框外"
    ]
    # 旧请求：分组为空 → 关闭；无任何涂白参数
    o2 = psd_export.normalize_psd_export_options({"dialogOverlayLabelGroups": ""})
    assert o2["autoWhiten"] is False and o2["autoWhitenGroups"] == ""
    assert psd_export.build_psd_cli_args({"dialogOverlayLabelGroups": ""}) == []
    # 旧分组默认框内 + 旧容差 → 新安全涂白 + --overlay-tolerance
    assert psd_export.build_psd_cli_args(
        {"dialogOverlayLabelGroups": "框内", "dialogOverlayTolerance": 24}
    ) == ["--auto-whiten", "--overlay-tolerance", "24"]
    # 新字段默认：显式 autoWhiten=true 且范围默认框内 → 只传 --auto-whiten
    assert psd_export.build_psd_cli_args({"autoWhiten": True}) == ["--auto-whiten"]
    assert psd_export.normalize_psd_export_options({"autoWhiten": True})["autoWhitenGroups"] == "框内"
    # 显式 autoWhiten=false 优先于旧分组（旧字段不启用）
    o3 = psd_export.normalize_psd_export_options(
        {"autoWhiten": False, "dialogOverlayLabelGroups": "框外"}
    )
    assert o3["autoWhiten"] is False
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": False, "dialogOverlayLabelGroups": "框外"}
    ) == []
    # 别名：whitenRange / whitenMode / whitenAlgo / whitenFill / whitenTolerance
    o4 = psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "whitenRange": "框内,框外", "whitenMode": "per-box",
         "whitenAlgo": "text", "whitenFill": "white", "whitenTolerance": 20}
    )
    assert o4["autoWhitenGroups"] == "框内,框外"
    assert o4["whitenLayerMode"] == "perBox" and o4["whitenAlgorithm"] == "text"
    assert o4["whitenFill"] == "white" and o4["dialogOverlayTolerance"] == 20
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenRange": "框内,框外", "whitenMode": "per-box",
         "whitenAlgo": "text", "whitenFill": "white", "whitenTolerance": 20}
    ) == [
        "--auto-whiten", "--whiten-range", "框内,框外",
        "--whiten-algo", "text", "--whiten-fill", "white", "--whiten-mode", "perBox",
        "--overlay-tolerance", "20",
    ]
    # snake_case 旧字段也可迁移
    o5 = psd_export.normalize_psd_export_options({"dialog_overlay_label_groups": "框内"})
    assert o5["autoWhiten"] is True and o5["autoWhitenGroups"] == "框内"


def test_round23_hybrid_whiten_algorithm_is_accepted_and_mapped_to_cli():
    """Round23：hybrid 成为导出的合法涂白算法（PSD 导出为 2 层涂白）。"""
    o = psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "whitenAlgorithm": "hybrid"}
    )
    assert o["whitenAlgorithm"] == "hybrid"
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenAlgorithm": "hybrid"}
    ) == ["--auto-whiten", "--whiten-algo", "hybrid"]
    # snake_case / 别名 whitenAlgo 也可
    o2 = psd_export.normalize_psd_export_options(
        {"auto_whiten": True, "whiten_algorithm": "HYBRID"}
    )
    assert o2["whitenAlgorithm"] == "hybrid"
    o3 = psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "whitenAlgo": "hybrid"}
    )
    assert o3["whitenAlgorithm"] == "hybrid"
    with pytest.raises(psd_export.PsdExportError):
        psd_export.normalize_psd_export_options(
            {"autoWhiten": True, "whitenAlgorithm": "bogus"}
        )


def test_task51_whiten_experimental_option_aliases_and_cli():
    """task-51：实验性非白框修复开关 → 选项归一/别名/CLI；仅 autoWhiten 时生效；默认关。"""
    assert psd_export.normalize_psd_export_options(None)["whitenExperimental"] is False
    # 默认/关闭：不产生额外 CLI 参数（旧行为逐项不变）
    assert psd_export.build_psd_cli_args({"autoWhiten": True}) == ["--auto-whiten"]
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenExperimental": False}
    ) == ["--auto-whiten"]
    # 开启：--whiten-experimental 位于涂白设置段末尾
    o = psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "whitenExperimental": True}
    )
    assert o["whitenExperimental"] is True
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenExperimental": True}
    ) == ["--auto-whiten", "--whiten-experimental"]
    # snake_case / 别名 experimentalWhiten 均识别
    assert psd_export.normalize_psd_export_options(
        {"auto_whiten": True, "whiten_experimental": True}
    )["whitenExperimental"] is True
    assert psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "experimentalWhiten": "on"}
    )["whitenExperimental"] is True
    # 与其它涂白选项组合时的顺序（--whiten-experimental 在 --whiten-seed-pad 之后）
    args = psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenExperimental": True, "whitenSeedPad": 6,
         "whitenMode": "per-box", "whitenFill": "white"}
    )
    assert args == [
        "--auto-whiten", "--whiten-fill", "white", "--whiten-mode", "perBox",
        "--whiten-seed-pad", "6", "--whiten-experimental",
    ]
    # autoWhiten=false 时实验开关不生效（不传 --whiten-experimental）
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": False, "whitenExperimental": True}
    ) == []


def test_r19_whiten_solid_bg_option_aliases_and_cli():
    """R19：纯色底涂白（D1）默认 true；显式关闭 → --no-whiten-solid-bg；别名/snake_case/非法值。"""
    assert psd_export.normalize_psd_export_options(None)["whitenSolidBg"] is True
    # 旧 payload / 默认 → 不产生额外 CLI 参数（psd-studio 默认同样 true）
    assert psd_export.build_psd_cli_args({"autoWhiten": True}) == ["--auto-whiten"]
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenSolidBg": True}
    ) == ["--auto-whiten"]
    # 显式关闭 → --no-whiten-solid-bg（位于 seed-pad 之后、--whiten-experimental 之前）
    o = psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "whitenSolidBg": False}
    )
    assert o["whitenSolidBg"] is False
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenSolidBg": False}
    ) == ["--auto-whiten", "--no-whiten-solid-bg"]
    # snake_case / 别名 solidBg / 字符串布尔
    assert psd_export.normalize_psd_export_options(
        {"auto_whiten": True, "whiten_solid_bg": False}
    )["whitenSolidBg"] is False
    assert psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "solidBg": "off"}
    )["whitenSolidBg"] is False
    assert psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "whiten_solid_bg": "true"}
    )["whitenSolidBg"] is True
    # 与其它涂白选项组合时的顺序
    args = psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenSolidBg": False, "whitenExperimental": True,
         "whitenSeedPad": 6, "whitenMode": "per-box", "whitenFill": "white"}
    )
    assert args == [
        "--auto-whiten", "--whiten-fill", "white", "--whiten-mode", "perBox",
        "--whiten-seed-pad", "6", "--no-whiten-solid-bg", "--whiten-experimental",
    ]
    # autoWhiten=false 时纯色底开关不产生参数
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": False, "whitenSolidBg": False}
    ) == []


def test_r25_whiten_texture_auto_option_aliases_and_cli():
    """R25：网点/半透明框自动修复 whitenTextureAuto（默认 true；显式关闭 → --no-whiten-texture-auto）。

    与 whitenExperimental（pattern-bubble 整泡白填，默认 false）独立；旧 payload 缺字段按 true。
    """
    assert psd_export.normalize_psd_export_options(None)["whitenTextureAuto"] is True
    assert psd_export.normalize_psd_export_options({})["whitenTextureAuto"] is True
    # 默认 true = psd-studio 默认 → 不产生额外 CLI 参数（旧请求行为不变）
    assert psd_export.build_psd_cli_args({"autoWhiten": True}) == ["--auto-whiten"]
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenTextureAuto": True}
    ) == ["--auto-whiten"]
    # 显式关闭 → --no-whiten-texture-auto（位于 --no-whiten-solid-bg 之后、--whiten-experimental 之前）
    o = psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "whitenTextureAuto": False}
    )
    assert o["whitenTextureAuto"] is False
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenTextureAuto": False}
    ) == ["--auto-whiten", "--no-whiten-texture-auto"]
    # snake_case / 别名 textureAuto / 字符串布尔
    assert psd_export.normalize_psd_export_options(
        {"auto_whiten": True, "whiten_texture_auto": False}
    )["whitenTextureAuto"] is False
    assert psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "textureAuto": "off"}
    )["whitenTextureAuto"] is False
    assert psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "texture_auto": "0"}
    )["whitenTextureAuto"] is False
    assert psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "whitenTextureAuto": "true"}
    )["whitenTextureAuto"] is True
    # 两个开关独立：旧 whitenExperimental=true 不改变 textureAuto（仍默认 true）；反之亦然
    o_exp = psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "whitenExperimental": True}
    )
    assert o_exp["whitenExperimental"] is True
    assert o_exp["whitenTextureAuto"] is True
    o_tex = psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "whitenTextureAuto": False}
    )
    assert o_tex["whitenExperimental"] is False
    assert o_tex["whitenSolidBg"] is True
    # 与其它涂白选项组合时的顺序
    args = psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenSolidBg": False, "whitenTextureAuto": False,
         "whitenExperimental": True, "whitenSeedPad": 6, "whitenMode": "per-box",
         "whitenFill": "white"}
    )
    assert args == [
        "--auto-whiten", "--whiten-fill", "white", "--whiten-mode", "perBox",
        "--whiten-seed-pad", "6", "--no-whiten-solid-bg", "--no-whiten-texture-auto",
        "--whiten-experimental",
    ]
    # autoWhiten=false 时新开关不产生参数
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": False, "whitenTextureAuto": False}
    ) == []


def test_r25_auto_outside_option_aliases_and_cli():
    """R25 追加：框外自动注记 whitenAutoOutside（默认 None=auto；显式 true/false 才传 CLI 开关）。"""
    assert psd_export.normalize_psd_export_options(None)["whitenAutoOutside"] is None
    assert psd_export.normalize_psd_export_options({})["whitenAutoOutside"] is None
    # 默认 auto / 显式 auto → 不产生额外 CLI 参数
    assert psd_export.build_psd_cli_args({"autoWhiten": True}) == ["--auto-whiten"]
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenAutoOutside": None}
    ) == ["--auto-whiten"]
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenAutoOutside": "auto"}
    ) == ["--auto-whiten"]
    # 显式开启 / 关闭
    assert psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "whitenAutoOutside": True}
    )["whitenAutoOutside"] is True
    assert psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "whitenAutoOutside": False}
    )["whitenAutoOutside"] is False
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenAutoOutside": True}
    ) == ["--auto-whiten", "--whiten-auto-outside"]
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenAutoOutside": False}
    ) == ["--auto-whiten", "--no-whiten-auto-outside"]
    # snake_case / 别名 autoOutside / 字符串布尔
    assert psd_export.normalize_psd_export_options(
        {"auto_whiten": True, "whiten_auto_outside": "off"}
    )["whitenAutoOutside"] is False
    assert psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "autoOutside": "on"}
    )["whitenAutoOutside"] is True
    assert psd_export.normalize_psd_export_options(
        {"autoWhiten": True, "autoOutside": "auto"}
    )["whitenAutoOutside"] is None
    # 与其它涂白选项组合时的顺序（位于 --whiten-experimental 之后）
    args = psd_export.build_psd_cli_args(
        {"autoWhiten": True, "whitenSolidBg": False, "whitenTextureAuto": False,
         "whitenExperimental": True, "whitenAutoOutside": False,
         "whitenSeedPad": 6, "whitenMode": "per-box", "whitenFill": "white"}
    )
    assert args == [
        "--auto-whiten", "--whiten-fill", "white", "--whiten-mode", "perBox",
        "--whiten-seed-pad", "6", "--no-whiten-solid-bg", "--no-whiten-texture-auto",
        "--whiten-experimental", "--no-whiten-auto-outside",
    ]
    # autoWhiten=false 时新开关不产生参数
    assert psd_export.build_psd_cli_args(
        {"autoWhiten": False, "whitenAutoOutside": False}
    ) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"fontSize": "abc"},
        {"fontSize": -1},
        {"textLeading": -3},
        {"antiAlias": 6},
        {"antiAlias": 1.5},
        {"ppi": -1},
        {"textDirection": "diagonal"},
        {"fontMode": "bogus"},
        {"textColor": "red"},
        {"dialogOverlayTolerance": 999},
        {"autoWhiten": "maybe"},
        {"whitenSolidBg": "maybe"},
        {"whitenExperimental": "maybe"},
        {"whitenTextureAuto": "maybe"},
        {"textureAuto": "maybe"},
        {"whitenAutoOutside": "maybe"},
        {"autoOutside": "maybe"},
        {"whitenAlgorithm": "box"},
        {"whitenFill": "black"},
        {"whitenLayerMode": "weird"},
        {"whitenContract": -1},
        {"whitenContract": 99},
        {"whitenSeedPad": 1.5},
        {"whitenSeedPad": 65},
        {"noLayerGroup": "maybe"},
        "not-a-dict",
    ],
)
def test_invalid_export_options_raise_readable_422_code(bad):
    with pytest.raises(psd_export.PsdExportError) as exc:
        psd_export.normalize_psd_export_options(bad)
    assert exc.value.code == "PSD_OPTIONS_INVALID"
    assert exc.value.message


def test_psd_export_export_options_reach_cli_and_manifest(api: Api, fake_psd, monkeypatch, tmp_path):
    """API 链路：POST export_options → fake CLI argv 含全部参数；manifest 回写生效值。"""
    args_file = tmp_path / "cli-args.json"
    monkeypatch.setenv("FAKE_PSD_ARGS_FILE", str(args_file))
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你，冒险者", "第二框", "「走吧」"])

    res = post_outputs(api, fx["pid"], {"type": 3, "export_options": EXPORT_OPTIONS_SNAKE})
    assert res.status_code == 200, res.text
    out = res.json()[0]
    argv = json.loads(args_file.read_text(encoding="utf-8"))
    # CLI 参数里含全部设置（顺序与 EXPECTED_CLI_EXTRA 一致，且在 --lang 后 / --json 前）
    assert "--out" in argv and "--lang" in argv
    for flag, value in [
        ("--font", "SimHei"), ("--font-size", "18"), ("--leading", "150"),
        ("--direction", "vertical"), ("--color", "#ff0000"), ("--antialias", "3"),
        ("--ppi", "300"), ("--replace", "A->B|C->D"), ("--font-mode", "original"),
        ("--auto-whiten", None), ("--whiten-range", "框外"),
        ("--whiten-algo", "text"), ("--whiten-fill", "white"),
        ("--whiten-mode", "perBox"), ("--whiten-contract", "3"),
        ("--whiten-seed-pad", "6"), ("--overlay-tolerance", "24"),
        ("--no-whiten-texture-auto", None),
        ("--no-whiten-auto-outside", None),
    ]:
        assert flag in argv
        if value is not None:
            assert argv[argv.index(flag) + 1] == value, f"{flag} 未传给 CLI: {argv}"
    assert "--no-layer-group" in argv and "--index" in argv
    assert argv[-1] == "--json" and "--lang" in argv
    # 传给 CLI 的额外参数（--lang 之后、--json 之前的设置段）与 EXPECTED_CLI_EXTRA 相同
    start = argv.index("--lang") + 2
    end = argv.index("--json")
    seg = argv[start:end]
    # task-313：autoWhiten 开启时还会追加 --whiten-cache-dir <data_dir/cache/export_browser/whiten>
    cache_dir = None
    if "--whiten-cache-dir" in seg:
        ci = seg.index("--whiten-cache-dir")
        cache_dir = seg[ci + 1]
        seg = seg[:ci] + seg[ci + 2:]
    assert seg == EXPECTED_CLI_EXTRA
    assert cache_dir and "export_browser" in cache_dir and cache_dir.endswith("whiten")

    entries = zip_entries(download(api, out["link"]).content)
    manifest = json.loads(entries["manifest.json"])
    mopts = manifest["options"]
    assert mopts["lang"] == "zh-CN"
    assert mopts["optionsFromRequest"] is True
    assert mopts["font"] == "SimHei" and mopts["fontSize"] == 18
    assert mopts["textLeading"] == 150 and mopts["textDirection"] == "vertical"
    assert mopts["textColor"] == "#ff0000" and mopts["antiAlias"] == 3
    assert mopts["ppi"] == 300 and mopts["textReplace"] == "A->B|C->D"
    assert mopts["fontMode"] == "original"
    assert mopts["autoWhiten"] is True and mopts["autoWhitenGroups"] == "框外"
    assert mopts["dialogOverlayLabelGroups"] == "框外" and mopts["dialogOverlayTolerance"] == 24
    assert mopts["whitenAlgorithm"] == "text" and mopts["whitenFill"] == "white"
    assert mopts["whitenLayerMode"] == "perBox" and mopts["whitenContract"] == 3
    assert mopts["whitenSeedPad"] == 6
    # R19：纯色底涂白（请求显式 false 已传 --no-whiten-solid-bg；manifest 记录生效值）
    assert mopts["whitenSolidBg"] is False
    # R25：网点/半透明框自动修复（请求显式 false 已传 --no-whiten-texture-auto；manifest 记录生效值）
    assert mopts["whitenTextureAuto"] is False
    # R25 追加：框外自动注记（请求显式 false 已传 --no-whiten-auto-outside；manifest 记录生效值）
    assert mopts["whitenAutoOutside"] is False
    assert mopts["whitenExperimental"] is False
    assert mopts["noLayerGroup"] is True and mopts["outputLabelIndex"] is True
    # 客户端 psd-studio 始终写预渲染 bitmap → manifest 如实写生效值 true
    assert mopts["rasterText"] is True
    assert "export_options" in mopts["note"]


def test_psd_export_without_export_options_is_backward_compatible(api: Api, fake_psd, monkeypatch, tmp_path):
    """旧请求（无 export_options）→ CLI 不多传设置参数；manifest 默认值 + optionsFromRequest=false。"""
    args_file = tmp_path / "cli-args-default.json"
    monkeypatch.setenv("FAKE_PSD_ARGS_FILE", str(args_file))
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你，冒险者", "第二框", "「走吧」"])

    res = post_outputs(api, fx["pid"], {"type": 3})
    assert res.status_code == 200, res.text
    out = res.json()[0]
    argv = json.loads(args_file.read_text(encoding="utf-8"))
    start = argv.index("--lang") + 2
    end = argv.index("--json")
    assert argv[start:end] == []
    assert "--font" not in argv and "--color" not in argv and "--ppi" not in argv

    entries = zip_entries(download(api, out["link"]).content)
    mopts = json.loads(entries["manifest.json"])["options"]
    assert mopts["optionsFromRequest"] is False
    assert mopts["font"] == "" and mopts["fontSize"] == 0 and mopts["textLeading"] == 120
    assert mopts["textDirection"] == "keep" and mopts["textColor"] == "#000000"
    assert mopts["antiAlias"] == 5 and mopts["ppi"] == 0
    assert mopts["textReplace"] == "" and mopts["fontMode"] == "replace"
    assert mopts["dialogOverlayLabelGroups"] == "" and mopts["outputLabelIndex"] is False
    assert mopts["autoWhiten"] is False and mopts["autoWhitenGroups"] == ""
    assert mopts["whitenAlgorithm"] == "bubble" and mopts["whitenFill"] == "bubble"
    assert mopts["whitenLayerMode"] == "singleGroup" and mopts["whitenContract"] == 2
    assert mopts["whitenSeedPad"] == 4
    # R25：旧请求缺 whitenTextureAuto → 新默认 true；pattern-bubble 实验仍默认关
    assert mopts["whitenTextureAuto"] is True
    assert mopts["whitenAutoOutside"] is None, "旧请求缺 whitenAutoOutside → default auto(null)"
    assert mopts["whitenExperimental"] is False
    assert mopts["noLayerGroup"] is False and mopts["rasterText"] is True


def test_psd_export_invalid_export_options_is_422_and_cli_not_started(
    api: Api, fake_psd, monkeypatch, tmp_path
):
    args_file = tmp_path / "cli-args-bad.json"
    monkeypatch.setenv("FAKE_PSD_ARGS_FILE", str(args_file))
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你，冒险者", "第二框", "「走吧」"])

    res = post_outputs(
        api,
        fx["pid"],
        {"type": 3, "export_options": {"fontSize": "oops"}},
    )
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "PSD_OPTIONS_INVALID"
    assert "fontSize" in body["message"]
    assert not args_file.exists(), "非法设置应在起 CLI 之前就拒绝"
    # 旧导出没有落库（仍为空）
    listed = api.get(f"/projects/{fx['pid']}/outputs").json()
    assert listed == []


def test_resolve_node_shim_unwraps_real_node_exe(tmp_path):
    """Windows `.cmd`/`.ps1` Node shim → 解出真正 node.exe（避免 cmd 吞 `--replace` 的 `>`/`|`）。"""
    real = tmp_path / "node.exe"
    real.write_bytes(b"")
    cmd = tmp_path / "node.cmd"
    cmd.write_text('@echo off\r\n"%s" %%*\r\n' % real, encoding="utf-8")
    assert psd_export._resolve_node_shim(cmd) == real
    ps1 = tmp_path / "node.ps1"
    ps1.write_text("& '%s' @args\n" % real, encoding="utf-8")
    assert psd_export._resolve_node_shim(ps1) == real
    # 普通可执行文件 / 不存在的 shim → 原样返回；无 node.exe 线索的 shim → 原样返回
    assert psd_export._resolve_node_shim(real) == real
    assert psd_export._resolve_node_shim(tmp_path / "nope.cmd") == tmp_path / "nope.cmd"
    bare = tmp_path / "bare.cmd"
    bare.write_text("@echo off\r\necho no node here\r\n", encoding="utf-8")
    assert psd_export._resolve_node_shim(bare) == bare


def test_discover_node_unwraps_path_shim(tmp_path, monkeypatch):
    studio = tmp_path / "studio"
    studio.mkdir()
    real = tmp_path / "node.exe"
    real.write_bytes(b"")
    shim = tmp_path / "node.cmd"
    shim.write_text('@echo off\r\n"%s" %%*\r\n' % real, encoding="utf-8")
    monkeypatch.setattr(psd_export.shutil, "which", lambda name: str(shim))
    monkeypatch.setattr(psd_export, "_node_candidates", lambda studio_dir, data_dir: [])
    assert psd_export._discover_node(studio, None) == real


def test_psd_export_reexport_with_new_settings_overwrites_and_manifest_updates(api: Api, fake_psd):
    """同键重导（改设置）→ 复用 oid/link 覆盖；manifest.options 跟着变。"""
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你，冒险者", "第二框", "「走吧」"])
    first = post_outputs(api, fx["pid"], {"type": 3, "export_options": {"font": "SimHei", "fontSize": 18}}).json()[0]
    second = post_outputs(
        api, fx["pid"], {"type": 3, "export_options": {"font": "KaiTi", "fontSize": 0, "textColor": "#00ff00"}}
    ).json()[0]
    assert first["id"] == second["id"] and first["link"] == second["link"]
    entries = zip_entries(download(api, second["link"]).content)
    mopts = json.loads(entries["manifest.json"])["options"]
    assert mopts["font"] == "KaiTi" and mopts["fontSize"] == 0 and mopts["textColor"] == "#00ff00"
    assert len(api.get(f"/projects/{fx['pid']}/outputs").json()) == 1


# ===========================================================================
# task-287：字距 tracking（0 / +25 / -25）
# ===========================================================================
def test_tracking_maps_to_cli_flag_and_manifest():
    assert psd_export.build_psd_cli_args({"letterSpacing": 25}) == ["--tracking", "25"]
    assert psd_export.build_psd_cli_args({"letterSpacing": -25}) == ["--tracking", "-25"]
    assert psd_export.build_psd_cli_args({"letterSpacing": 0}) == []
    # camel / snake 都能识别
    assert psd_export.build_psd_cli_args({"letter_spacing": 25}) == ["--tracking", "25"]
    assert psd_export.normalize_psd_export_options({"letterSpacing": "+25"})["letterSpacing"] == 25
    assert psd_export.normalize_psd_export_options({"letterSpacing": "-25"})["letterSpacing"] == -25
    assert psd_export.normalize_psd_export_options(None)["letterSpacing"] == 0


@pytest.mark.parametrize("bad", [50, -50, 1, 12.5, "abc", True, None, ""])
def test_tracking_invalid_values_are_422(bad):
    with pytest.raises(psd_export.PsdExportError) as exc:
        psd_export.normalize_psd_export_options({"letterSpacing": bad})
    assert exc.value.code == "PSD_OPTIONS_INVALID"
    assert "letterSpacing" in exc.value.message


def test_tracking_reaches_cli_and_manifest(api: Api, fake_psd, monkeypatch, tmp_path):
    args_file = tmp_path / "cli-args-tracking.json"
    monkeypatch.setenv("FAKE_PSD_ARGS_FILE", str(args_file))
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    res = post_outputs(api, fx["pid"], {"type": 3, "export_options": {"letterSpacing": 25}})
    assert res.status_code == 200, res.text
    out = res.json()[0]
    argv = json.loads(args_file.read_text(encoding="utf-8"))
    assert "--tracking" in argv and argv[argv.index("--tracking") + 1] == "25"
    manifest = json.loads(zip_entries(download(api, out["link"]).content)["manifest.json"])
    assert manifest["options"]["letterSpacing"] == 25
    assert manifest["options"]["textDirection"] == "keep"  # 跟随项目（默认值不传 --direction）


# ===========================================================================
# task-287：按章节导出（PSD scope=CHAPTER + chapter_id）
# ===========================================================================
def make_chapters(api: Api, app, fx: dict) -> tuple[str, str]:
    """在本地 DB 建两章：第1章 = 第 1 页（P01），第2章 = 第 2 页（P02）。返回 (c1, c2)。"""
    db = app.state.db
    ts = 1700000000000
    c1, c2 = "c_chapter_1", "c_chapter_2"
    f1, f2 = fx["fids"]
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO chapter(chapter_id, project_id, type, seq, custom_name, start_file_id, thumbnail, create_time, edit_time, dirty) "
            "VALUES (?, ?, 0, 1, '第一章', ?, '', ?, ?, 0)",
            (c1, fx["pid"], f1, ts, ts),
        )
        conn.execute(
            "INSERT INTO chapter(chapter_id, project_id, type, seq, custom_name, start_file_id, thumbnail, create_time, edit_time, dirty) "
            "VALUES (?, ?, 0, 2, '第二章', ?, '', ?, ?, 0)",
            (c2, fx["pid"], f2, ts + 1, ts + 1),
        )
    return c1, c2


def test_psd_export_chapter_scope_filters_pages(api: Api, fake_psd, app):
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    c1, c2 = make_chapters(api, app, fx)

    r1 = post_outputs(api, fx["pid"], {"type": 3, "scope": "CHAPTER", "chapter_id": c1})
    assert r1.status_code == 200, r1.text
    o1 = r1.json()[0]
    assert o1["scope"] == "CHAPTER" and o1["chapter_id"] == c1 and o1["chapter_name"] == "第一章"
    assert o1["file_name"] == f"{PROJECT_NAME} - 第一章 - PSD.zip"
    e1 = zip_entries(download(api, o1["link"]).content)
    assert "PSD/P01.psd" in e1 and "PSD/P02.psd" not in e1  # 只含本章页
    m1 = json.loads(e1["manifest.json"])
    assert m1["chapter"]["name"] == "第一章"
    assert [p["source"] for p in m1["pages"]] == ["P01.png"]

    r2 = post_outputs(api, fx["pid"], {"type": 3, "scope": "CHAPTER", "chapter_id": c2})
    assert r2.status_code == 200, r2.text
    o2 = r2.json()[0]
    assert o2["id"] != o1["id"]  # 不同章节不同 Output
    assert o2["file_name"] == f"{PROJECT_NAME} - 第二章 - PSD.zip"
    e2 = zip_entries(download(api, o2["link"]).content)
    assert "PSD/P02.psd" in e2 and "PSD/P01.psd" not in e2

    # 同章重导覆盖同一条
    r1b = post_outputs(api, fx["pid"], {"type": 3, "scope": "CHAPTER", "chapter_id": c1})
    assert r1b.status_code == 200 and r1b.json()[0]["id"] == o1["id"]
    listed = api.get(f"/projects/{fx['pid']}/outputs").json()
    assert len(listed) == 2


def test_psd_export_chapter_scope_accepts_export_options(api: Api, fake_psd, monkeypatch, tmp_path, app):
    args_file = tmp_path / "cli-args-ch.json"
    monkeypatch.setenv("FAKE_PSD_ARGS_FILE", str(args_file))
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    c1, _c2 = make_chapters(api, app, fx)
    res = post_outputs(
        api,
        fx["pid"],
        {"type": 3, "scope": "CHAPTER", "chapter_id": c1, "export_options": {"letterSpacing": -25, "textDirection": "vertical"}},
    )
    assert res.status_code == 200, res.text
    argv = json.loads(args_file.read_text(encoding="utf-8"))
    assert "--tracking" in argv and argv[argv.index("--tracking") + 1] == "-25"
    assert "--direction" in argv and argv[argv.index("--direction") + 1] == "vertical"
    manifest = json.loads(zip_entries(download(api, res.json()[0]["link"]).content)["manifest.json"])
    assert manifest["options"]["letterSpacing"] == -25 and manifest["options"]["textDirection"] == "vertical"


def test_psd_export_chapter_scope_multilang_group(api: Api, fake_psd, app):
    """task-287：按章节 + 目标语言多选 → 每章一份 PSD，含全部选中语言的语言组。"""
    fx = make_project(api, targets=["zh-CN", "zh-TW"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    add_translations(api, fx, "zh-TW", ["歡迎你", "第二框", "「走吧」"])
    c1, c2 = make_chapters(api, app, fx)
    res = post_outputs(api, fx["pid"], {"type": 3, "scope": "CHAPTER", "chapter_id": c2, "languages": ["zh-CN", "zh-TW"]})
    assert res.status_code == 200, res.text
    out = res.json()[0]
    assert out["chapter_id"] == c2 and out["file_name"] == f"{PROJECT_NAME} - 第二章 - PSD.zip"
    entries = zip_entries(download(api, out["link"]).content)
    assert set(entries) == {"PSD/P02.psd", "manifest.json", "说明.txt"}
    manifest = json.loads(entries["manifest.json"])
    assert manifest["languages"] == ["zh-CN", "zh-TW"]
    assert manifest["chapter"]["name"] == "第二章"
    assert manifest["options"]["languages"] == ["zh-CN", "zh-TW"]
    assert b"zh-CN,zh-TW|" in entries["PSD/P02.psd"]


def test_psd_chapter_and_full_have_distinct_keys(api: Api, fake_psd, app):
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    c1, _c2 = make_chapters(api, app, fx)
    full = post_outputs(api, fx["pid"], {"type": 3})
    assert full.status_code == 200, full.text
    ch = post_outputs(api, fx["pid"], {"type": 3, "scope": "CHAPTER", "chapter_id": c1})
    assert ch.status_code == 200, ch.text
    assert full.json()[0]["id"] != ch.json()[0]["id"]
    assert len(api.get(f"/projects/{fx['pid']}/outputs").json()) == 2
    # 非 PSD 的按章节仍不支持（本地 0/1/2 按章节 422）
    for t in (0, 1, 2):
        r = post_outputs(api, fx["pid"], {"type": t, "scope": "CHAPTER", "chapter_id": c1})
        assert r.status_code == 422 and r.json()["code"] == "OUTPUT_SCOPE_UNSUPPORTED"


# ===========================================================================
# 2026-12-31：自动化范围「本页 / 章节 / 已选」→ PSD 导出按所选 file_ids 裁剪
# ===========================================================================
def test_psd_export_selected_file_ids_filters_pages(api: Api, fake_psd, app):
    """file_ids + selection_name → 只生成所选页；使用独立选择键（sel_<hash>）不覆盖整本/章节导出。
    同一组 file_ids 重导复用 oid；不同选择/整本导出互不覆盖；页面顺序保持项目顺序。"""
    fx = make_project(api, targets=["zh-CN"])
    add_translations(api, fx, "zh-CN", ["欢迎你", "第二框", "「走吧」"])
    f1, f2 = fx["fids"]

    full = post_outputs(api, fx["pid"], {"type": 3})
    assert full.status_code == 200, full.text
    full_out = full.json()[0]

    r = post_outputs(api, fx["pid"], {"type": 3, "file_ids": [f2], "selection_name": "已选 1 页"})
    assert r.status_code == 200, r.text
    out = r.json()[0]
    assert out["id"] != full_out["id"]
    assert out["scope"] == "CHAPTER" and str(out["chapter_id"]).startswith("sel_")
    assert out["chapter_name"] == "已选 1 页"
    assert out["file_name"] == f"{PROJECT_NAME} - 已选 1 页 - PSD.zip"
    entries = zip_entries(download(api, out["link"]).content)
    assert set(entries) == {"PSD/P02.psd", "manifest.json", "说明.txt"}
    manifest = json.loads(entries["manifest.json"])
    assert manifest["chapter"]["name"] == "已选 1 页"
    assert [p["source"] for p in manifest["pages"]] == ["P02.png"]

    # 同一组选择重导 → 复用 oid（覆盖语义）
    r_same = post_outputs(api, fx["pid"], {"type": 3, "file_ids": [f2], "selection_name": "已选 1 页"})
    assert r_same.status_code == 200 and r_same.json()[0]["id"] == out["id"]

    # 不同选择 → 不同 oid；整本 FULL 导出仍独立存在
    r_other = post_outputs(api, fx["pid"], {"type": 3, "file_ids": [f1]})
    assert r_other.status_code == 200, r_other.text
    other = r_other.json()[0]
    assert other["id"] not in (full_out["id"], out["id"])
    assert other["chapter_id"] != out["chapter_id"]
    assert other["chapter_name"] == "已选 1 页"  # 无 selection_name 时默认按页数
    assert [p["source"] for p in json.loads(zip_entries(download(api, other["link"]).content)["manifest.json"])["pages"]] == ["P01.png"]
    listed = api.get(f"/projects/{fx['pid']}/outputs").json()
    assert len(listed) == 3

    # 选择顺序 [f2, f1] 仍按项目页面顺序输出（P01 → P02）
    both = post_outputs(api, fx["pid"], {"type": 3, "file_ids": [f2, f1], "selection_name": "已选 2 页"})
    assert both.status_code == 200, both.text
    both_entries = zip_entries(download(api, both.json()[0]["link"]).content)
    assert "PSD/P01.psd" in both_entries and "PSD/P02.psd" in both_entries
    both_manifest = json.loads(both_entries["manifest.json"])
    assert [p["source"] for p in both_manifest["pages"]] == ["P01.png", "P02.png"]


def test_psd_export_selected_file_ids_validation(api: Api, fake_psd):
    fx = make_project(api, targets=["zh-CN"])
    f1, _f2 = fx["fids"]
    cases = [
        ({"type": 0, "file_ids": [f1]}, "OUTPUT_SELECTION_UNSUPPORTED"),
        ({"type": 2, "file_ids": [f1]}, "OUTPUT_SELECTION_UNSUPPORTED"),
        ({"type": 3, "file_ids": []}, "OUTPUT_FILE_IDS_EMPTY"),
        ({"type": 3, "file_ids": ["f_not_in_project"]}, "OUTPUT_FILE_IDS_INVALID"),
        ({"type": 3, "scope": "CHAPTER", "chapter_id": "c_x", "file_ids": [f1]}, "OUTPUT_SELECTION_CONFLICT"),
    ]
    for body, code in cases:
        r = post_outputs(api, fx["pid"], body)
        assert r.status_code == 422, (body, r.status_code, r.text)
        assert r.json()["code"] == code, (body, r.json())
    assert api.get(f"/projects/{fx['pid']}/outputs").json() == []

    # 非 PSD 的按章节（无 file_ids）仍保持旧 422
    r = post_outputs(api, fx["pid"], {"type": 1, "scope": "CHAPTER", "chapter_id": "c_x"})
    assert r.status_code == 422 and r.json()["code"] == "OUTPUT_SCOPE_UNSUPPORTED"
