"""Round16：启动即进完整界面（删掉「完整界面」一步）+ 窗口/任务栏使用网站图标。

- `_resolve_open_url`：frontend-v2 已安装 → 直接 `/ui/`；未安装 → 根路径（P0 兼容）。
- `_app_icon_path`：客户端 static/app.ico（由用户提供的网站 favicon 生成，多尺寸 ICO）。
- `open_window`：把 icon 传给 pywebview.start(icon=...)，Windows 下设置显式 AppUserModelID。
- `main`：实际把 `/ui/` 传给 open_window（而不是根路径）。
- Round21：open_window 关闭 private_mode 并使用 `<data_dir>/webview` 持久化 WebView2 存储；
  main 默认使用稳定端口（并保存到 data/client_port.txt），避免随机端口导致 localStorage 丢失。
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

from moeflow_client import __main__ as main_mod


def test_resolve_open_url_prefers_ui_when_frontend_installed(monkeypatch, tmp_path):
    index = tmp_path / "web" / "index.html"
    index.parent.mkdir(parents=True)
    index.write_text("ok", encoding="utf-8")
    monkeypatch.setattr(main_mod, "_web_index_path", lambda: index)
    assert (
        main_mod._resolve_open_url("http://127.0.0.1:51234/")
        == "http://127.0.0.1:51234/ui/"
    )

    monkeypatch.setattr(main_mod, "_web_index_path", lambda: tmp_path / "missing.html")
    assert (
        main_mod._resolve_open_url("http://127.0.0.1:51234/")
        == "http://127.0.0.1:51234/"
    )


def test_app_icon_exists_and_is_valid_multisize_ico():
    icon = main_mod._app_icon_path()
    assert icon is not None and icon.is_file(), "客户端 static/app.ico 必须存在"
    data = icon.read_bytes()
    assert data[:4] == b"\x00\x00\x01\x00"  # ICO header

    from PIL import Image

    ico = Image.open(icon)
    sizes = set(ico.ico.sizes())
    assert ico.format == "ICO"
    assert (32, 32) in sizes and (16, 16) in sizes and (48, 48) in sizes
    # 与网站 favicon 同源（32x32 帧像素一致）
    favicon = Path(__file__).resolve().parents[1] / "src" / "moeflow_client" / "static" / "web" / "static" / "favicon.png"
    if favicon.is_file():
        src = Image.open(favicon).convert("RGBA")
        frame = ico.ico.getimage((32, 32)).convert("RGBA")
        assert frame.tobytes() == src.tobytes()


def test_open_window_passes_icon_and_sets_windows_app_id(monkeypatch, tmp_path):
    calls: dict[str, object] = {}
    created: dict[str, object] = {}

    class FakeWindow:
        destroyed = False

        def destroy(self) -> None:
            self.destroyed = True

    fake_webview = types.SimpleNamespace()

    def fake_create_window(*args, **kwargs):
        created["args"] = args
        created["kwargs"] = kwargs
        return FakeWindow()

    def fake_start(**kwargs):
        calls["start_kwargs"] = kwargs

    fake_webview.create_window = fake_create_window
    fake_webview.start = fake_start
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    # 强制走 Windows 分支（测试机/CI 在非 Windows 上也验证 AUMID 调用）
    monkeypatch.setattr(main_mod, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        main_mod,
        "_set_windows_app_user_model_id",
        lambda: calls.setdefault("aumid", True),
    )

    result = main_mod.open_window(
        "http://127.0.0.1:51234/ui/",
        title="萌翻 MoeFlow",
        debug=True,
        data_dir=tmp_path,
    )
    assert result is True
    assert created["args"][0] == "萌翻 MoeFlow"
    assert created["args"][1] == "http://127.0.0.1:51234/ui/"
    assert calls["aumid"] is True
    start_kwargs = calls["start_kwargs"]
    assert start_kwargs["debug"] is True
    assert Path(str(start_kwargs["icon"])) == main_mod._app_icon_path()
    # round21：持久化 WebView 存储（不再 private_mode 清空 localStorage）
    assert start_kwargs["private_mode"] is False
    assert Path(str(start_kwargs["storage_path"])) == tmp_path / "webview"
    assert (tmp_path / "webview").is_dir()


def test_open_window_without_icon_still_starts(monkeypatch, tmp_path):
    calls: dict[str, object] = {}

    class FakeWindow:
        def destroy(self) -> None:
            pass

    fake_webview = types.SimpleNamespace(
        create_window=lambda *a, **k: FakeWindow(),
        start=lambda **k: calls.setdefault("start_kwargs", k),
    )
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr(main_mod, "_app_icon_path", lambda: None)
    monkeypatch.setattr(main_mod, "os", types.SimpleNamespace(name="posix"))
    assert main_mod.open_window("http://127.0.0.1:1/ui/", data_dir=tmp_path) is True
    assert calls["start_kwargs"] == {
        "debug": False,
        "private_mode": False,
        "storage_path": str(tmp_path / "webview"),
    }


def test_webview_storage_path_and_stable_client_port(monkeypatch, tmp_path):
    assert main_mod._webview_storage_path(tmp_path) == tmp_path / "webview"

    free = {main_mod.PREFERRED_CLIENT_PORT}
    monkeypatch.setattr(main_mod, "_port_is_free", lambda host, port: port in free)
    monkeypatch.setattr(main_mod, "find_free_port", lambda host="127.0.0.1": 55123)

    first = main_mod._resolve_client_port("127.0.0.1", tmp_path)
    assert first == main_mod.PREFERRED_CLIENT_PORT
    assert (tmp_path / main_mod.CLIENT_PORT_FILENAME).read_text(encoding="utf-8").strip() == str(first)
    # 重启后同工作区仍选同一端口（localStorage origin 不变）
    assert main_mod._resolve_client_port("127.0.0.1", tmp_path) == first

    # 已保存端口被占用 → 回退空闲端口，但不覆盖已保存端口；下次仍优先尝试原端口
    free.clear()
    free.add(55123)
    second = main_mod._resolve_client_port("127.0.0.1", tmp_path)
    assert second == 55123
    assert main_mod._resolve_client_port("127.0.0.1", tmp_path) == 55123
    assert (tmp_path / main_mod.CLIENT_PORT_FILENAME).read_text(encoding="utf-8").strip() == str(first)
    # 原端口恢复空闲后，仍回到已保存端口（旧 origin 的设置继续可用）
    free.add(main_mod.PREFERRED_CLIENT_PORT)
    assert main_mod._resolve_client_port("127.0.0.1", tmp_path) == first

    # 首次运行首选端口就被占用 → 选择空闲端口并记住；之后即使首选端口空出也不漂移
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    free.clear()
    free.add(55124)
    monkeypatch.setattr(main_mod, "find_free_port", lambda host="127.0.0.1": 55124)
    fallback = main_mod._resolve_client_port("127.0.0.1", fresh)
    assert fallback == 55124
    assert (fresh / main_mod.CLIENT_PORT_FILENAME).read_text(encoding="utf-8").strip() == "55124"
    free.add(main_mod.PREFERRED_CLIENT_PORT)
    assert main_mod._resolve_client_port("127.0.0.1", fresh) == 55124


def test_main_passes_full_ui_url_to_window(monkeypatch, tmp_path):
    index = tmp_path / "static" / "web" / "index.html"
    index.parent.mkdir(parents=True)
    index.write_text("ok", encoding="utf-8")
    settings = types.SimpleNamespace(
        data_dir=tmp_path,
        db_path=tmp_path / "app.db",
        server=types.SimpleNamespace(
            configured=False, url=None, api_prefix="", timeout_s=60.0
        ),
    )
    captured: dict[str, object] = {}

    class FakeServer:
        def __init__(self, config):
            self.config = config
            self.started = False
            self.should_exit = False

        def run(self):
            self.started = True

    fake_uvicorn = types.SimpleNamespace(
        Config=lambda *a, **k: types.SimpleNamespace(),
        Server=FakeServer,
    )
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setattr(main_mod, "resolve_settings", lambda data_dir=None: settings)
    monkeypatch.setattr(main_mod, "create_app", lambda **kwargs: object())
    monkeypatch.setattr(main_mod, "_web_index_path", lambda: index)
    monkeypatch.setattr(main_mod, "webview_available", lambda: True)
    monkeypatch.setattr(main_mod, "_wait_started", lambda server, timeout=20.0: True)
    monkeypatch.setattr(main_mod, "_print_banner", lambda *a, **k: None)

    def fake_open_window(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return True

    monkeypatch.setattr(main_mod, "open_window", fake_open_window)
    rc = main_mod.main(
        ["--port", "51234", "--data-dir", str(tmp_path), "--window-seconds", "1"]
    )
    assert rc == 0
    assert captured["url"] == "http://127.0.0.1:51234/ui/"
    assert captured["kwargs"]["window_seconds"] == 1.0
    assert captured["kwargs"]["data_dir"] == tmp_path
