"""生成一个演示工作区（纯离线）：2 页示例图 + 每页 2 个框。

不连服务器、不需要账号，走的就是 P0 真实接口（httpx.ASGITransport 直连 app）。
用途：给人看/给 UI 冒烟——开窗或浏览器打开后，左边就有项目、页、框。

用法：
    .venv\\Scripts\\python.exe scripts\\seed_demo.py --data-dir .\\.demo
"""

from __future__ import annotations

import argparse
import asyncio
import io
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import httpx  # noqa: E402 - 需先调整 sys.path
from PIL import Image, ImageDraw  # noqa: E402

from moeflow_client.app import create_app  # noqa: E402

API = "/local/v1"


def make_page(index: int, *, width: int = 900, height: int = 1280) -> bytes:
    """画一张"漫画页"示意图：3 个分格 + 几句话，供拖框/显示用。"""
    rng = random.Random(index)
    img = Image.new("RGB", (width, height), (246, 244, 238))
    draw = ImageDraw.Draw(img)
    panels = [(40, 40, 860, 400), (40, 430, 418, 880), (438, 430, 860, 880), (40, 910, 860, 1240)]
    for i, (x0, y0, x1, y1) in enumerate(panels):
        shade = 232 - i * 8
        draw.rectangle((x0, y0, x1, y1), fill=(shade, shade - 4, shade - 10), outline=(30, 30, 30), width=3)
        # 假装的对白气泡
        for line in range(2):
            ty = y0 + 40 + line * 46
            draw.rectangle((x0 + 40, ty, x0 + 40 + rng.randint(220, 520), ty + 30), fill=(255, 255, 255), outline=(80, 80, 80), width=1)
    draw.text((width - 120, height - 40), f"P{index:02d}", fill=(60, 60, 60))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


BOXES = [
    [
        {"vertices": [0.07, 0.06, 0.62, 0.06, 0.62, 0.16, 0.07, 0.16], "content": "「ようこそ、冒険者さん」"},
        {"vertices": [0.07, 0.36, 0.60, 0.36, 0.60, 0.46, 0.07, 0.46], "content": "「この街には、まだ知らない物語がある」"},
    ],
    [
        {"vertices": [0.06, 0.06, 0.55, 0.06, 0.55, 0.16, 0.06, 0.16], "content": "「さあ、行こう」"},
        {"vertices": [0.55, 0.72, 0.92, 0.72, 0.92, 0.82, 0.55, 0.82], "content": "「……うん」"},
    ],
]


async def seed(data_dir: Path) -> None:
    app = create_app(data_dir=data_dir)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        health = (await client.get(f"{API}/health")).json()
        print(f"[工作区] {health['data_dir']}  (schema v{health['schema_version']}, 已有项目 {health['counts']['projects']})")

        project = (await client.post(
            f"{API}/workspace/projects",
            json={"name": "演示 · 第01话", "source_language": "ja", "target_languages": ["zh-Hans"]},
        )).json()
        print(f"[项目] {project['name']} -> {project['pid']}")

        files = [("P01.png", make_page(1)), ("P02.png", make_page(2))]
        result = (await client.post(
            f"{API}/workspace/projects/{project['pid']}/files",
            files=[("files", (name, data, "image/png")) for name, data in files],
        )).json()
        print(f"[导入] 新增 {len(result['added'])} 页 · 跳过 {len(result['skipped'])} · 拒绝 {len(result['rejected'])}")

        for fid, boxes in zip([f["fid"] for f in result["added"]], BOXES):
            saved = (await client.put(f"{API}/workspace/files/{fid}/boxes", json={"boxes": boxes})).json()
            print(f"[框] {fid} -> 保存 {saved['total']} 个（新增 {saved['created']}）")

        detail = (await client.get(f"{API}/workspace/projects/{project['pid']}")).json()
        print(f"[统计] 页 {detail['stats']['files']} / 框 {detail['stats']['boxes']} / {detail['stats']['bytes']} 字节")
        print("[OK] 演示数据已就绪。启动客户端：python -m moeflow_client --data-dir", data_dir)
    app.state.db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 P0 离线演示工作区（不联网）")
    parser.add_argument("--data-dir", default=str(Path.cwd() / ".demo"), help="工作区目录，默认 ./.demo")
    args = parser.parse_args(argv)
    asyncio.run(seed(Path(args.data_dir).resolve()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())