"""启动入口：起 FastAPI(uvicorn) 绑 `127.0.0.1:<随机端口>` → 开 pywebview 窗口。

    python -m moeflow_client                      # 默认：能开窗就开窗，不能就纯 HTTP
    python -m moeflow_client --serve-only          # 只起 HTTP 服务（无窗口）
    python -m moeflow_client --window-seconds 5    # 开窗 5 秒自动关闭（冒烟/自检）
    python -m moeflow_client --data-dir D:\\MoeFlow  # 指定工作区目录
    python -m moeflow_client --debug               # WebView devtools

⚠ 没有 GUI 环境 / 缺 WebView2 运行时 / pywebview 装不上时，本程序**如实降级**为
"纯 HTTP 服务 + 打印 URL"，并打印具体原因 —— 绝不假装窗口打开了。
"""

from __future__ import annotations

import argparse
import importlib.util
import logging
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path

from . import APP_NAME, __version__
from .app import Settings, create_app, default_data_dir, resolve_settings
from .client_data_dir import apply_pending_migration

__all__ = ["main", "find_free_port", "run_http", "open_window", "diagnose"]

logger = logging.getLogger("moeflow_client")

LOOPBACK = "127.0.0.1"
DEFAULT_WINDOW_SIZE = (1440, 920)
MIN_WINDOW_SIZE = (1000, 640)
#: round21：WebView2 用户数据（localStorage/cookies）固定放在工作区 data/webview 下；
#: 配合固定端口（或保存在工作区的端口），客户端重启后本地设置不再丢失。
WEBVIEW_STORAGE_DIRNAME = "webview"
CLIENT_PORT_FILENAME = "client_port.txt"
PREFERRED_CLIENT_PORT = 54794
#: round16：Windows 任务栏身份（避免沿用 python.exe 的图标/分组）；与应用内窗口图标配套。
WIN_APP_USER_MODEL_ID = "MoeFlow.Desktop.Client"
APP_ICON_FILENAME = "app.ico"


def find_free_port(host: str = LOOPBACK) -> int:
    """向系统要一个当前空闲的端口（绑定 127.0.0.1:0 再读回）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _webview_storage_path(data_dir: str | os.PathLike[str] | None = None) -> Path:
    """WebView2 持久化用户数据目录（round21）。"""
    base = Path(data_dir) if data_dir is not None else Path(default_data_dir())
    return base / WEBVIEW_STORAGE_DIRNAME


def _port_is_free(host: str, port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((host, port))
        return True
    except OSError:
        return False


def _read_saved_client_port(data_dir: Path) -> int | None:
    try:
        raw = (data_dir / CLIENT_PORT_FILENAME).read_text(encoding="utf-8").strip()
        port = int(raw)
        return port if 1024 <= port <= 65535 else None
    except (OSError, ValueError):
        return None


def _remember_client_port(data_dir: Path, port: int) -> None:
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / CLIENT_PORT_FILENAME).write_text(f"{port}\n", encoding="utf-8")
    except OSError:
        pass


def _resolve_client_port(host: str, data_dir: str | os.PathLike[str]) -> int:
    """为窗口/浏览器模式选一个可跨重启保持的本地端口（round21）。

    - **已保存端口优先**（保证重启后 origin 不变，WebView2 的 localStorage 才能读到）；
    - 首次运行优先 `PREFERRED_CLIENT_PORT`；若被占用则回退并记住实际端口；
    - 已保存端口/首选端口都被占用时回退 `find_free_port`，但**不改写已保存端口**，
      下次仍优先尝试上次稳定的 origin；
    - 同一 origin 才能继续读取 WebView2 的 localStorage，因此端口必须稳定
      （旧版每次随机端口 + private_mode 会清空设置）。
    """
    base = Path(data_dir)
    saved = _read_saved_client_port(base)
    if saved is not None and _port_is_free(host, saved):
        return saved
    candidates: list[int] = []
    if PREFERRED_CLIENT_PORT != saved:
        candidates.append(PREFERRED_CLIENT_PORT)
    for port in candidates:
        if _port_is_free(host, port):
            if saved is None:
                _remember_client_port(base, port)
            return port
    port = find_free_port(host)
    if saved is None:
        _remember_client_port(base, port)
    return port


def _static_dir() -> Path:
    return Path(__file__).with_name("static")


def _web_index_path() -> Path:
    return _static_dir() / "web" / "index.html"


def _resolve_open_url(root_url: str) -> str:
    """启动窗口 / 浏览器降级时使用的默认地址。

    round16（用户：「删掉打开客户端后还要点完整版这一步」）：frontend-v2 已安装时直接进入
    `/ui/` 完整界面，不再先打开根路径的 P0 极简页再让用户点「完整界面 ›」；未安装时保持根路径。
    """
    return f"{root_url}ui/" if _web_index_path().is_file() else root_url


def _app_icon_path() -> Path | None:
    """窗口左上角 / 任务栏图标（由用户提供的网站 favicon 生成的多尺寸 app.ico）。"""
    icon = _static_dir() / APP_ICON_FILENAME
    return icon if icon.is_file() else None


def _set_windows_app_user_model_id() -> bool:
    """设置 Windows 显式 AppUserModelID，避免任务栏沿用 python.exe 的图标/分组。

    非 Windows 或调用失败时返回 False（不影响窗口打开；窗口图标仍由 pywebview 设置）。
    """
    if os.name != "nt":
        return False
    try:  # pragma: no cover - 仅 Windows
        import ctypes

        fn = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        fn.argtypes = [ctypes.c_wchar_p]
        fn.restype = ctypes.c_long
        return fn(ctypes.c_wchar_p(WIN_APP_USER_MODEL_ID)) == 0
    except Exception:
        return False


def webview_available() -> bool:
    try:
        return importlib.util.find_spec("webview") is not None
    except (ImportError, ValueError):  # pragma: no cover
        return False


def _webview_version() -> str | None:
    """报告 pywebview 版本；缺依赖时返回 None（不联网）。"""
    try:
        import importlib.metadata as metadata  # noqa: PLC0415

        return metadata.version("pywebview")
    except Exception:  # pragma: no cover - 缺依赖
        pass
    try:
        import webview  # noqa: PLC0415

        return getattr(webview, "__version__", None) or "unknown"
    except Exception:  # pragma: no cover
        return None


def _webview2_runtime() -> str | None:
    """只读探测 Edge WebView2 运行时版本（注册表优先，其次目录扫描），不联网。"""
    if os.name != "nt":
        return None
    try:  # pragma: no cover - 仅 Windows
        import winreg  # noqa: PLC0415

        guid = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for prefix in ("SOFTWARE\\WOW6432Node\\", "SOFTWARE\\"):
                try:
                    with winreg.OpenKey(root, prefix + guid) as key:
                        version = str(winreg.QueryValueEx(key, "pv")[0]).strip()
                except OSError:
                    continue
                if version and version != "0.0.0.0":
                    return version
    except Exception:  # pragma: no cover - 非 Windows / 无 winreg
        pass
    bases = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft" / "EdgeWebView" / "Application",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft" / "EdgeWebView" / "Application",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "EdgeWebView" / "Application",
    ]
    version_re = re.compile(r"^\d+\.\d+\.\d+\.\d+$")
    for base in bases:
        try:
            versions = sorted(p.name for p in base.iterdir() if p.is_dir() and version_re.match(p.name))
        except OSError:
            continue
        if versions:
            return versions[-1]
    return None


def _pythonnet_ok() -> bool:
    try:
        import clr  # noqa: F401, PLC0415 - pythonnet 是 pywebview 的 Windows 后端依赖

        return True
    except Exception:  # pragma: no cover
        return False


def diagnose() -> dict[str, object]:
    return {
        "python": sys.version.split()[0],
        "python_exe": sys.executable,
        "pywebview": _webview_version(),
        "pythonnet": _pythonnet_ok(),
        "webview2_runtime": _webview2_runtime(),
    }


def run_http(app, host: str, port: int) -> None:
    """在当前（主）线程跑 uvicorn —— 阻塞直到 Ctrl+C。"""
    import uvicorn  # noqa: PLC0415 - 启动时才需要

    config = uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False)
    uvicorn.Server(config).run()


def open_window(
    url: str,
    *,
    title: str = APP_NAME,
    debug: bool = False,
    window_seconds: float | None = None,
    data_dir: str | os.PathLike[str] | None = None,
) -> bool:
    """打开 pywebview 窗口（阻塞直到窗口关闭）。成功返回 True，打不开则抛异常。

    round16：窗口左上角与任务栏图标使用网站 favicon 生成的 app.ico；Windows 下先设
    AppUserModelID，避免任务栏显示 python.exe 图标。
    round21：使用持久化 WebView2 用户数据目录（data/webview）并关闭 private_mode，
    使 localStorage 设置（自动化流程/导出设置/大图小图/导出浏览开关等）跨重启保留。
    """
    import webview  # noqa: PLC0415 - 可选依赖

    if os.name == "nt":
        _set_windows_app_user_model_id()
    window = webview.create_window(
        title,
        url,
        width=DEFAULT_WINDOW_SIZE[0],
        height=DEFAULT_WINDOW_SIZE[1],
        min_size=MIN_WINDOW_SIZE,
        text_select=False,
    )
    if window_seconds:
        timer = threading.Timer(float(window_seconds), window.destroy)
        timer.daemon = True
        timer.start()
    # pywebview 6.x 的 webview.start(icon=...) 在 Windows WinForms 后端会赋给 Form.Icon；
    # 没有 app.ico 时退回默认（旧行为），不影响窗口打开。
    icon = _app_icon_path()
    storage_path = _webview_storage_path(data_dir)
    storage_path.mkdir(parents=True, exist_ok=True)
    start_kwargs: dict[str, object] = {
        "debug": debug,
        "private_mode": False,
        "storage_path": str(storage_path),
    }
    if icon is not None:
        start_kwargs["icon"] = str(icon)
    webview.start(**start_kwargs)
    return True


def _wait_started(server, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if getattr(server, "started", False):
            return True
        if getattr(server, "should_exit", False):
            return False
        time.sleep(0.05)
    return False


def _print_banner(settings: Settings, url: str, *, mode: str) -> None:
    info = diagnose()
    server = settings.server
    web_index = _web_index_path()
    print("=" * 72)
    print(f" 萌翻 MoeFlow · 桌面客户端 v{__version__}   [P0 离线工作区 + P1 双通道]")
    print("=" * 72)
    print(f" 模式      : {mode}")
    print(f" 本地地址  : {url}")
    print(f" 工作区    : {settings.data_dir}")
    print(f" 本地库    : {settings.db_path}")
    print(
        " 线上服务器: "
        + (f"{server.url}{server.api_prefix}（/api、/storage 反代已启用）" if server.configured else "未配置 → /api 返回 501 PROXY_OFFLINE")
    )
    print(
        " 完整界面  : "
        + (f"{url}（frontend-v2 已安装，启动时默认进入）" if web_index.is_file() else "未安装 frontend-v2（P0 极简页面在根路径）")
    )
    print(f" 运行环境  : Python {info['python']} | pywebview {info['pywebview'] or '未安装'}"
          f" | pythonnet {'OK' if info['pythonnet'] else '不可用'}"
          f" | WebView2 {info['webview2_runtime'] or '未检测到'}")
    print("-" * 72)
    print(" P0 自检：建项目 → 导入图片 → 鼠标拖框 → 保存 → 关掉重开，数据仍在。")
    print(" P1：配置 [server].url 后，前端走 /api 反代线上；上传编排支持断点续传/幂等/回滚。")
    print(" 无窗口时，用浏览器打开上面的本地地址即可（纯 HTTP，无需账号、不连服务器）。")
    print("=" * 72)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="moeflow-client",
        description="萌翻 MoeFlow 桌面客户端（P0 离线工作区 + P1 /api 反代与上传编排）",
    )
    parser.add_argument("--data-dir", default=None, help="工作区根目录（默认 %%LOCALAPPDATA%%\\MoeFlow）")
    parser.add_argument("--host", default=LOOPBACK, help="监听地址，默认 127.0.0.1（P0 只允许本机）")
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="监听端口；默认 0 = 自动选择并记住稳定端口（跨重启保持界面设置 origin 不变）",
    )
    parser.add_argument("--serve-only", action="store_true", help="只起 HTTP 服务，不开窗口")
    parser.add_argument("--window-seconds", type=float, default=None, help="开窗 N 秒后自动关闭（自检用）")
    parser.add_argument("--debug", action="store_true", help="WebView 调试模式（devtools）")
    parser.add_argument("--log-level", default="INFO", help="日志级别，默认 INFO")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stdout,  # 正常日志走 stdout，stderr 只留真正的问题
    )

    if args.host not in {LOOPBACK, "localhost", "::1"}:
        print(f"[拒绝] P0 只允许绑定本机回环地址，收到 --host {args.host}", file=sys.stderr)
        return 2

    # Round24：在 resolve_settings / create_app 打开数据库、WebView 之前应用待迁移
    # （数据目录指针在包根；显式 --data-dir 与已保存目标不同时不动迁移标记）。
    migration = apply_pending_migration(args.data_dir)
    effective_data_dir = migration.data_dir if migration.data_dir is not None else args.data_dir
    settings = resolve_settings(effective_data_dir)
    # 真实进程（CLI）才启动手动同步后台 worker；测试里 create_app 默认不建线程
    app = create_app(data_dir=settings.data_dir, auto_start_workers=True)
    # round21：默认使用稳定端口（跨重启），否则 localStorage origin 改变会丢设置。
    previous_port = _read_saved_client_port(settings.data_dir)
    port = args.port or _resolve_client_port(args.host, settings.data_dir)
    if not args.port and previous_port is not None and port != previous_port:
        print(
            f"[提示] 上次端口 {previous_port} 被占用，本次改用 {port}；"
            f"旧端口下保存的界面设置本次可能不显示，下次仍会优先尝试 {previous_port}。",
            file=sys.stderr,
        )
    root_url = f"http://{args.host}:{port}/"
    # round16：有 frontend-v2 时窗口/浏览器降级都直接进 /ui/ 完整界面（删掉再点「完整版」这一步）
    url = _resolve_open_url(root_url)

    if args.serve_only:
        _print_banner(settings, url, mode="纯 HTTP 服务（--serve-only）")
        try:
            run_http(app, args.host, port)
        except KeyboardInterrupt:  # pragma: no cover
            print("\n[退出] 收到 Ctrl+C")
        return 0

    if not webview_available():
        _print_banner(settings, url, mode="纯 HTTP 服务（降级：未安装 pywebview）")
        print("[降级] 未安装 pywebview，无法开窗口 —— 已降级为纯 HTTP 服务（不是假窗口）。")
        run_http(app, args.host, port)
        return 0

    import uvicorn  # noqa: PLC0415 - 窗口模式下在后台线程跑

    server = uvicorn.Server(
        uvicorn.Config(app, host=args.host, port=port, log_level="warning", access_log=False)
    )
    thread = threading.Thread(target=server.run, name="moeflow-uvicorn", daemon=True)
    thread.start()
    if not _wait_started(server):
        print(f"[失败] 本地 HTTP 服务未能在规定时间内启动（{url}）", file=sys.stderr)
        server.should_exit = True
        thread.join(timeout=5)
        return 2

    _print_banner(settings, url, mode="桌面窗口（pywebview / WebView2）")
    try:
        open_window(
            url,
            debug=args.debug,
            window_seconds=args.window_seconds,
            data_dir=settings.data_dir,
        )
        print("[窗口] 已关闭")
    except KeyboardInterrupt:  # pragma: no cover
        print("\n[退出] 收到 Ctrl+C")
    except Exception as exc:
        # 如实降级：窗口真没打开，继续用 HTTP 服务，并打印真实异常
        print(f"[降级] pywebview 无法开窗：{type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"[降级] 已降级为纯 HTTP 服务（窗口没有打开，这不是模拟）：{url}", file=sys.stderr)
        try:
            while thread.is_alive():
                thread.join(timeout=0.5)
        except KeyboardInterrupt:  # pragma: no cover
            pass
    finally:
        server.should_exit = True
        thread.join(timeout=5)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
