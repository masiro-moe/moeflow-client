# -*- coding: utf-8 -*-
"""2026-12-27 23:36：上传 ServerClient 的 localhost 传输层改 127.0.0.1（Windows ::1 回退 ~2s/请求）。"""
from moeflow_client.config import ServerConfig
from moeflow_client.upload.server import ServerClient


def _host(sc: ServerClient) -> str:
    return str(sc._client.base_url.host)


def test_localhost_transport_rewritten_to_127_but_display_url_kept():
    cfg = ServerConfig(url="http://localhost:5000")
    sc = ServerClient(cfg)
    try:
        assert _host(sc) == "127.0.0.1"
        assert sc.server.url == "http://localhost:5000"
    finally:
        sc.close()


def test_loopback_ip_and_range_hosts_unchanged():
    sc = ServerClient(ServerConfig(url="http://127.0.0.1:5000"))
    try:
        assert _host(sc) == "127.0.0.1"
    finally:
        sc.close()
    sc2 = ServerClient(ServerConfig(url="http://192.168.254.50:8080"))
    try:
        assert _host(sc2) == "192.168.254.50"
    finally:
        sc2.close()
