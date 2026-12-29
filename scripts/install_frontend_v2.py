"""把 `frontend-v2/build` 装进客户端的 static 目录（`/ui` 路径由本地 FastAPI 托管）。

做的事：
1. 复制 build（默认**跳过 `*.map`**，省 13 MB；要调试可 `--with-maps`）；
2. 重写 `index.html` 的绝对路径：`/assets/…` → `/ui/assets/…`、`/static/…` → `/ui/static/…`
   （build 产物是按"挂在站点根"打包的；我们用 `/ui` 前缀托管，所以必须改这一处）；
3. **校验**：index.html 里每个被引用资源在目标目录都存在，缺一个就失败退出；
4. 写 `moeflow-build.json` 记录来源 / 构建时间 / 文件数 / index 的 sha256（可追溯）。

只改本仓库 `src/moeflow_client/static/web/` 内的文件。不修改 `frontend-v2`（只读复制）。

用法：
    .venv\\Scripts\\python.exe scripts\\install_frontend_v2.py
    .venv\\Scripts\\python.exe scripts\\install_frontend_v2.py --source ..\\moeflow\\frontend-v2\\build
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

CLIENT_ROOT = Path(__file__).resolve().parents[1]
DEST_DIR = CLIENT_ROOT / "src" / "moeflow_client" / "static" / "web"
DEFAULT_SOURCES = (
    CLIENT_ROOT.parent / "frontend-v2" / "build",
    CLIENT_ROOT.parent / "moeflow" / "frontend-v2" / "build",
)
WEB_PREFIX = "/ui"
REF_RE = re.compile(r'(?:src|href)="(/(?:assets|static)/[^"]+)"')


def resolve_source(explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit)
        if not path.is_dir():
            raise SystemExit(f"[失败] --source 不是目录: {path}")
        return path
    for candidate in DEFAULT_SOURCES:
        if (candidate / "index.html").is_file():
            return candidate
    raise SystemExit(f"[失败] 找不到 frontend-v2/build；试过: {[str(p) for p in DEFAULT_SOURCES]}")


def rewrite_index(html: str) -> tuple[str, list[str]]:
    """把 `/assets/…`、`/static/…` 加 `/ui` 前缀；返回 (新 html, 被重写的引用)。"""
    refs: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        original = match.group(1)
        refs.append(original)
        return match.group(0).replace(f'"{original}"', f'"{WEB_PREFIX}{original}"')

    rewritten = REF_RE.sub(_replace, html)
    # 双保险：不能残留任何 URL 根绝对路径（否则 WebView 会去站点根找静态文件）
    leftovers = [
        value
        for value in re.findall(r'(?:src|href)="(/[^"]+)"', rewritten)
        if value.startswith(("/assets/", "/static/"))
    ]
    if leftovers:
        raise SystemExit(f"[失败] index.html 重写后仍残留根绝对路径: {leftovers}")
    return rewritten, refs


def copy_build(source: Path, dest: Path, *, with_maps: bool) -> int:
    if dest.exists():
        resolved = dest.resolve()
        expected = (CLIENT_ROOT / "src" / "moeflow_client" / "static" / "web").resolve()
        if resolved != expected:  # 防止把别的地方删了
            raise SystemExit(f"[失败] 目标目录不是预期的 static/web: {resolved}")
        shutil.rmtree(dest)
    shutil.copytree(
        source,
        dest,
        ignore=shutil.ignore_patterns("*.map") if not with_maps else None,
    )
    return sum(1 for p in dest.rglob("*") if p.is_file())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="安装 frontend-v2 build 到客户端 static/web")
    parser.add_argument("--source", default=None, help="frontend-v2/build 目录")
    parser.add_argument("--with-maps", action="store_true", help="连 *.map 一起复制（体积 +13MB）")
    args = parser.parse_args(argv)

    source = resolve_source(args.source)
    index_src = source / "index.html"
    html = index_src.read_text(encoding="utf-8")
    rewritten, refs = rewrite_index(html)

    print(f"[安装] 源: {source}")
    files = copy_build(source, DEST_DIR, with_maps=args.with_maps)
    index_dest = DEST_DIR / "index.html"
    index_dest.write_text(rewritten, encoding="utf-8")

    # 校验引用（缺文件就是装坏了，宁可这里失败也不要 WebView 白屏）
    missing = [
        ref
        for ref in refs
        # 支持带缓存版本号的引用（如 /static/favicon.png?v=20261228）：校验时去掉 query/hash
        if not (
            DEST_DIR / ref.split("?", 1)[0].split("#", 1)[0].lstrip("/")
        ).is_file()
    ]
    if missing:
        raise SystemExit(f"[失败] 以下引用资源不存在: {missing}")

    build_time = datetime.fromtimestamp(index_src.stat().st_mtime, tz=timezone.utc).isoformat()
    meta = {
        "source": str(source),
        "source_build_mtime_utc": build_time,
        "installed_at_utc": datetime.now(tz=timezone.utc).isoformat(),
        "web_prefix": WEB_PREFIX,
        "files": files,
        "with_maps": bool(args.with_maps),
        "rewritten_refs": refs,
        # 与磁盘上的 index 实际字节一致（Windows 写文件时会把 \n 转成 \r\n；直接 hash 字符串会不一致）
        "index_sha256": hashlib.sha256(index_dest.read_bytes()).hexdigest(),
    }
    (DEST_DIR / "moeflow-build.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"[安装] 目标: {DEST_DIR}")
    print(f"[安装] 文件数: {files}（跳过 source map: {not args.with_maps}）")
    print(f"[安装] 重写引用: {len(refs)} 个 -> {WEB_PREFIX}/…")
    print(f"[安装] 访问路径: {WEB_PREFIX}/")
    print(f"[安装] 校验: {len(refs)} 个引用资源全部存在 OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
