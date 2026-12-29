"""造一个「能直接在工作页里玩」的本地演示项目（纯离线，走 `/local/v1` 同构接口）。

给 CLIENT_MODE 验收用：客户端 `/ui/` → 本地项目 → 总览 → 工作页 4 个模式 + 撤回。
项目里带：3 页示例图 + 每页 2 个框（有原文） + 中文译文（部分带校对、部分已选定），
这样翻译 / 校对 / 嵌字 / 全能 4 个模式都有内容可看、可改。

幂等：同名项目已存在就复用；同名页已存在就跳过；已有框/译文的页不重复造。
    --reset  先删掉同名演示项目（purge 原图）再重建

用法：
    .venv\\Scripts\\python.exe scripts\\seed_client_workspace.py                 # 默认 .demo
    .venv\\Scripts\\python.exe scripts\\seed_client_workspace.py --data-dir .\\.demo --reset
"""

from __future__ import annotations

import argparse
import asyncio
import io
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

from moeflow_client.app import create_app  # noqa: E402

API = "/local/v1"
PROJECT_NAME = "演示 · 第01话 试炼"
TARGET = "zh-CN"

# 每页：文件名 + 2 个框（原文 + 8 浮点框；x = 上边中点、y = 上边）
PAGES: list[dict] = [
    {
        "name": "P01.png",
        "boxes": [
            {
                "content": "「ようこそ、冒険者さん」",
                "vertices": [0.07, 0.06, 0.62, 0.06, 0.62, 0.16, 0.07, 0.16],
                "translation": "「欢迎你，冒险者」",
                "proofread": "「欢迎你，冒险者。」",
                "selected": True,
            },
            {
                "content": "「この街には、まだ知らない物語がある」",
                "vertices": [0.07, 0.36, 0.60, 0.36, 0.60, 0.46, 0.07, 0.46],
                "translation": "「这座城里，还有未知的故事」",
                "proofread": "",
                "selected": False,
            },
        ],
    },
    {
        "name": "P02.png",
        "boxes": [
            {
                "content": "「さあ、行こう」",
                "vertices": [0.06, 0.06, 0.55, 0.06, 0.55, 0.16, 0.06, 0.16],
                "translation": "「走吧」",
                "proofread": "「走吧。」",
                "selected": True,
            },
            {
                "content": "「……うん」",
                "vertices": [0.55, 0.72, 0.92, 0.72, 0.92, 0.82, 0.55, 0.82],
                "translation": "「……嗯」",
                "proofread": "",
                "selected": False,
            },
        ],
    },
    {
        "name": "P03.png",
        "boxes": [
            {
                "content": "「次は、もっと遠くへ」",
                "vertices": [0.09, 0.10, 0.66, 0.10, 0.66, 0.20, 0.09, 0.20],
                "translation": "「接下来，去更远的地方」",
                "proofread": "",
                "selected": False,
            },
        ],
    },
]


# 给"已有图片但没有框/译文"的旧项目补演示内容（`.demo` 里 8 张图的项目）：
# 框位置按常见对白区摆（漫画页右上 / 左中 / 右下），文本是通用示例，仅用于演示 4 个模式。
_FILL_BOX_POSITIONS = [
    [0.56, 0.06, 0.94, 0.06, 0.94, 0.15, 0.56, 0.15],
    [0.06, 0.44, 0.46, 0.44, 0.46, 0.53, 0.06, 0.53],
]
_FILL_TEXTS = [
    ("「おはよう、今日もいい天気だね」", "「早上好，今天天气也不错呢」"),
    ("「待って！まだ話は終わってない」", "「等等！话还没说完」"),
    ("「ここで少し休んでいこう」", "「在这里稍微休息一下吧」"),
    ("「次はきっとうまくいく」", "「下次一定会顺利的」"),
]


def _box_anchor(vertices: list[float]) -> tuple[float, float]:
    """框上边中点（与服务端 `x = l + (r-l)/2`、`y = t` 同口径）。"""
    return (round(vertices[0] + (vertices[2] - vertices[0]) / 2, 6), round(vertices[1], 6))


async def fill_existing_projects(client: httpx.AsyncClient, *, skip_name: str) -> dict[str, int]:
    """给「有页但没有框/译文」的本地项目补演示框 + 译文（只在缺的时候补，幂等）。"""
    filled = {"boxes": 0, "translations": 0, "proofread": 0}
    projects = (await client.get(f"{API}/user/projects", params={"limit": 500})).json()
    for project in projects:
        if project["name"] == skip_name:
            continue
        pid = project["id"]
        targets = [t["id"] for t in (await client.get(f"{API}/projects/{pid}/targets")).json()]
        if not targets:
            continue
        target = targets[0]
        files = (await client.get(f"{API}/projects/{pid}/files", params={"limit": 500})).json()
        if not files:
            continue
        for page_index, file_row in enumerate(files):
            fid = file_row["id"]
            sources = (await client.get(
                f"{API}/files/{fid}/sources", params={"target_id": target, "paging": "false"}
            )).json()
            if not sources:
                for slot, vertices in enumerate(_FILL_BOX_POSITIONS):
                    jp, zh = _FILL_TEXTS[(page_index + slot) % len(_FILL_TEXTS)]
                    x, y = _box_anchor(vertices)
                    created = (await client.post(
                        f"{API}/files/{fid}/sources",
                        json={"x": x, "y": y, "content": jp, "position_type": 1},
                    )).json()
                    await client.put(f"{API}/sources/{created['id']}", json={"x": x, "y": y, "vertices": vertices})
                    filled["boxes"] += 1
                sources = (await client.get(
                    f"{API}/files/{fid}/sources", params={"target_id": target, "paging": "false"}
                )).json()
            for src in sources:
                if src.get("my_translation") is not None:
                    continue
                zh = next((z for (jp, z) in _FILL_TEXTS if jp == src.get("content")), "「示例译文」")
                tr = await client.post(
                    f"{API}/sources/{src['id']}/translations",
                    json={"content": zh, "target_id": target},
                )
                if tr.status_code == 200:
                    filled["translations"] += 1
                    if page_index == 0:
                        # 第一页第一条补校对 + 选定，方便看「校对 / 全能」两种状态
                        await client.put(
                            f"{API}/translations/{tr.json()['id']}",
                            json={"proofread_content": zh, "selected": True},
                        )
                        filled["proofread"] += 1
    return filled


def make_page(index: int, *, width: int = 900, height: int = 1280) -> bytes:
    """画一张"漫画页"示意图：4 个分格 + 几句对白框。"""
    rng = random.Random(index)
    img = Image.new("RGB", (width, height), (246, 244, 238))
    draw = ImageDraw.Draw(img)
    panels = [(40, 40, 860, 400), (40, 430, 418, 880), (438, 430, 860, 880), (40, 910, 860, 1240)]
    for i, (x0, y0, x1, y1) in enumerate(panels):
        shade = 232 - i * 8
        draw.rectangle((x0, y0, x1, y1), fill=(shade, shade - 4, shade - 10), outline=(30, 30, 30), width=3)
        for line in range(2):
            ty = y0 + 40 + line * 46
            draw.rectangle(
                (x0 + 40, ty, x0 + 40 + rng.randint(220, 520), ty + 30),
                fill=(255, 255, 255),
                outline=(80, 80, 80),
                width=1,
            )
    draw.text((width - 120, height - 40), f"P{index:02d}", fill=(60, 60, 60))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def seed(data_dir: Path, *, reset: bool = False, fill_existing: bool = True) -> int:
    app = create_app(data_dir=data_dir)
    transport = httpx.ASGITransport(app=app)
    out: dict[str, object] = {"created_pages": 0, "created_boxes": 0, "created_translations": 0, "updated_proofread": 0}
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        health = (await client.get(f"{API}/health")).json()
        print(f"[工作区] {health['data_dir']}（schema v{health['schema_version']}，已有项目 {health['counts']['projects']}）")

        # 1) 找/建演示项目
        projects = (await client.get(f"{API}/user/projects", params={"limit": 500})).json()
        existing = next((p for p in projects if p["name"] == PROJECT_NAME), None)
        if existing is not None and reset:
            await client.delete(f"{API}/workspace/projects/{existing['id']}", params={"purge": "true"})
            print(f"[重置] 已删除旧演示项目 {existing['id']}")
            existing = None
        if existing is None:
            project = (await client.post(
                f"{API}/user/projects",
                json={"name": PROJECT_NAME, "source_language": "ja", "target_languages": [TARGET], "intro": "离线演示项目：3 页 + 框 + 译文/校对（可上传前先本地跑通）"},
            )).json()
            print(f"[项目] 新建 {project['name']} -> {project['id']}")
        else:
            project = existing
            print(f"[项目] 复用 {project['name']} -> {project['id']}")
        pid = project["id"]

        # 2) 页：上传 + 建框 + 译文
        files = (await client.get(f"{API}/projects/{pid}/files", params={"limit": 500})).json()
        by_name = {f["name"]: f for f in files}

        for index, page in enumerate(PAGES, start=1):
            name = page["name"]
            file_row = by_name.get(name)
            if file_row is None:
                res = await client.post(
                    f"{API}/projects/{pid}/files",
                    files={"file": (name, make_page(index), "image/png")},
                )
                if res.status_code != 200:
                    print(f"[跳过] 上传 {name} 失败: {res.status_code} {res.text[:120]}")
                    continue
                file_row = res.json()
                out["created_pages"] = int(out["created_pages"]) + 1
                print(f"[页] 新增 {name} -> {file_row['id']}")
            fid = file_row["id"]

            sources = (await client.get(
                f"{API}/files/{fid}/sources", params={"target_id": TARGET, "paging": "false"}
            )).json()
            if not sources:
                for box in page["boxes"]:
                    x = round(box["vertices"][0] + (box["vertices"][2] - box["vertices"][0]) / 2, 6)
                    y = round(box["vertices"][1], 6)
                    created = (await client.post(
                        f"{API}/files/{fid}/sources",
                        json={"x": x, "y": y, "content": box["content"], "position_type": 1},
                    )).json()
                    await client.put(
                        f"{API}/sources/{created['id']}",
                        json={"x": x, "y": y, "vertices": box["vertices"]},
                    )
                    out["created_boxes"] = int(out["created_boxes"]) + 1
                sources = (await client.get(
                    f"{API}/files/{fid}/sources", params={"target_id": TARGET, "paging": "false"}
                )).json()
                print(f"[框] {name}: 新建 {len(sources)} 个")
            else:
                print(f"[框] {name}: 已有 {len(sources)} 个，跳过建框")

            # 译文（按框内容匹配；缺的补上，有校对/选定的也补）
            for box in page["boxes"]:
                src = next((s for s in sources if s.get("content") == box["content"]), None)
                if src is None:
                    continue
                current = src.get("my_translation")
                if current is None:
                    tr = await client.post(
                        f"{API}/sources/{src['id']}/translations",
                        json={"content": box["translation"], "target_id": TARGET},
                    )
                    if tr.status_code != 200:
                        print(f"[跳过] 译文 {name} 失败: {tr.status_code} {tr.text[:120]}")
                        continue
                    current = tr.json()
                    out["created_translations"] = int(out["created_translations"]) + 1
                patch: dict[str, object] = {}
                if box["proofread"] and current.get("proofread_content") != box["proofread"]:
                    patch["proofread_content"] = box["proofread"]
                if box["selected"] and not current.get("selected"):
                    patch["selected"] = True
                if patch:
                    await client.put(f"{API}/translations/{current['id']}", json=patch)
                    if "proofread_content" in patch:
                        out["updated_proofread"] = int(out["updated_proofread"]) + 1

        # 3) 给工作区里其它「有页没框/没译文」的项目补演示内容（.demo 里的 8 图项目）
        fill_mode = "fill" if fill_existing else "off"
        filled = {"boxes": 0, "translations": 0, "proofread": 0}
        if fill_existing:
            filled = await fill_existing_projects(client, skip_name=PROJECT_NAME)

        detail = (await client.get(f"{API}/projects/{pid}")).json()
        targets = (await client.get(f"{API}/projects/{pid}/targets")).json()
        page_count = len((await client.get(f"{API}/projects/{pid}/files", params={"limit": 500})).json())
        print("-" * 72)
        print(f"[完成] 演示项目 {detail['name']}（{pid}）")
        print(f"       页 {page_count} / 原文 {detail['source_count']} / 已翻译 {detail['translated_source_count']} / 已校对 {detail['checked_source_count']}")
        for t in targets:
            print(f"       目标 {t['id']}：翻译 {t['translated_source_count']} / 校对 {t['checked_source_count']}")
        print(f"       本次：新增页 {out['created_pages']} · 新增框 {out['created_boxes']} · 新增译文 {out['created_translations']} · 补校对 {out['updated_proofread']}")
        print(f"[补齐] 其它项目（{fill_mode}）：新增框 {filled['boxes']} · 新增译文 {filled['translations']} · 补校对 {filled['proofread']}")
        print(f"[打开] 启动客户端后访问 http://127.0.0.1:<port>/ui/dashboard/projects")
    app.state.db.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="造 CLIENT_MODE 演示项目（离线，走 /local/v1 同构接口）")
    parser.add_argument("--data-dir", default=str(Path.cwd() / ".demo"), help="工作区目录，默认 ./.demo")
    parser.add_argument("--reset", action="store_true", help="先删掉同名演示项目再重建")
    parser.add_argument(
        "--no-fill",
        action="store_true",
        help="不给工作区里其它项目补演示框/译文（默认会补）",
    )
    args = parser.parse_args(argv)
    return asyncio.run(
        seed(Path(args.data_dir).resolve(), reset=args.reset, fill_existing=not args.no_fill)
    )


if __name__ == "__main__":
    raise SystemExit(main())