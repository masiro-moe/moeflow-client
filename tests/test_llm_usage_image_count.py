"""task-70：消耗记录 —— `llm_usage_event.image_count` 写入、旧库迁移、`GET /llm/usage` 返回。

覆盖：
1. profile 非流式：多模态（2 张图）→ image_count=2；纯文本 → 0；失败 → 也写本次图片数；
2. profile 流式（SSE）→ image_count 写本次传入图片数；流式 400 回退非流式 → 只记最终成功一条；
3. 老单配置（legacy）：非流式带图 → image_count=1；失败也补记一条（ok=0）并带图片数；
4. `/llm/usage` 返回 item.image_count / summary.image_count / image_count_rule；旧事件为 null；
5. 旧库（无 image_count 列）打开后自动 ALTER 补列，旧行保持 NULL，新写入正常，重开幂等。

全程 mock 上游（httpx.MockTransport），零外网。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from moeflow_client.app import create_app
from moeflow_client.db import Database

SERVER = "http://127.0.0.1:5000"
GW = "http://gw.mock/v1"
IMG_A = "data:image/png;base64,AAAA"
IMG_B = "data:image/png;base64,BBBB"

SSE_BODY = (
    b'data: {"model":"gw-model-a","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":null}]}\n\n'
    b'data: {"model":"gw-model-a","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
    b'data: {"model":"gw-model-a","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":8,'
    b'"total_tokens":18,"prompt_tokens_details":{"cached_tokens":3}}}\n\n'
    b"data: [DONE]\n\n"
)

CHAT_JSON = {
    "model": "gw-model-a",
    "choices": [
        {"message": {"role": "assistant", "content": "兼容端点回复"}, "finish_reason": "stop"}
    ],
    "usage": {
        "prompt_tokens": 10,
        "completion_tokens": 8,
        "total_tokens": 18,
        "prompt_tokens_details": {"cached_tokens": 3},
        "completion_tokens_details": {"reasoning_tokens": 2},
    },
}


class Upstream:
    """可编排假上游：失败 / 流式 400 / 正常 JSON / SSE。"""

    def __init__(self) -> None:
        self.fail = False
        self.stream_400 = False
        self.requests: list[httpx.Request] = []
        self.bodies: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.read() or b"{}")
        self.bodies.append(body)
        if self.fail:
            return httpx.Response(500, json={"error": {"message": "boom"}})
        if body.get("stream"):
            if self.stream_400:
                return httpx.Response(400, json={"error": {"message": "stream unsupported"}})
            return httpx.Response(
                200,
                content=SSE_BODY,
                headers={"content-type": "text/event-stream; charset=utf-8"},
            )
        return httpx.Response(200, json=CHAT_JSON)


class Asgi:
    def __init__(self, app):
        self.app = app

    async def _arequest(self, method: str, path: str, **kwargs) -> httpx.Response:
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://local") as client:
            return await client.request(method, path, **kwargs)

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        return asyncio.run(self._arequest(method, path, **kwargs))

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs) -> httpx.Response:
        return self.request("PUT", path, **kwargs)


@pytest.fixture
def make_app(tmp_path: Path):
    apps: list = []

    def _make():
        upstream = Upstream()
        app = create_app(
            data_dir=tmp_path / "ws",
            server_url=SERVER,
            proxy_transport=httpx.MockTransport(lambda request: httpx.Response(500)),
            llm_transport=httpx.MockTransport(upstream),
        )
        apps.append(app)
        return app, upstream

    yield _make
    for app in apps:
        app.state.detect_tasks.shutdown(wait=False)
        asyncio.run(app.state.proxy_client.aclose())
        app.state.db.close()


def create_profile(api: Asgi) -> str:
    res = api.post(
        "/local/v1/llm/profiles",
        json={
            "alias": "消耗记录",
            "provider": "openai-compatible",
            "base_url": GW,
            "api_key": "sk-usage-0000",
            "models": [
                {
                    "id": "gw-model-a",
                    "checked": True,
                    "input": ["text", "image"],
                    "input_source": "manual",
                }
            ],
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _chat(api: Asgi, payload: dict) -> httpx.Response:
    return api.post("/local/v1/llm/chat", json=payload)


def _rows(app) -> list[dict]:
    return [
        dict(row)
        for row in app.state.db.query_all(
            "SELECT id, profile_id, provider, model, kind, ok, error_code, image_count, "
            "tok_uncached_in, tok_out, reasoning_effort FROM llm_usage_event ORDER BY id"
        )
    ]


# ---------------------------------------------------------------------------
# 1. image_count 写入 + /usage 返回
# ---------------------------------------------------------------------------
def test_usage_image_count_for_multimodal_text_stream_failure_and_legacy(make_app):
    app, upstream = make_app()
    api = Asgi(app)
    pid = create_profile(api)

    # profile 非流式带 2 张图
    res = _chat(api, {"profile_id": pid, "prompt": "看图", "images": [IMG_A, IMG_B], "usage_kind": "recognize"})
    assert res.status_code == 200, res.text
    payload = upstream.bodies[-1]
    assert payload["messages"][-1]["content"][1]["type"] == "image_url"
    assert len(payload["messages"][-1]["content"]) == 3  # 1 text + 2 image_url

    # profile 非流式纯文本 → 0
    res = _chat(api, {"profile_id": pid, "prompt": "纯文本"})
    assert res.status_code == 200, res.text

    # profile 流式（SSE）带 2 张图
    res = _chat(api, {"profile_id": pid, "prompt": "流式看图", "images": [IMG_A, IMG_B], "stream": True})
    assert res.status_code == 200, res.text
    assert res.json()["streamed"] is True

    # profile 流式被 400 拒绝 → 回退非流式（只记最终成功一条，仍带 2 张图）
    upstream.stream_400 = True
    res = _chat(api, {"profile_id": pid, "prompt": "回退", "images": [IMG_A, IMG_B], "stream": True})
    assert res.status_code == 200, res.text
    assert res.json()["stream_fallback"] == "stream_http_400"
    upstream.stream_400 = False

    # profile 失败（500，非流式）带 1 张图 → 也记一条 ok=0，image_count=1
    upstream.fail = True
    res = _chat(api, {"profile_id": pid, "prompt": "会失败", "images": [IMG_A], "usage_kind": "translate"})
    assert res.status_code >= 400
    upstream.fail = False

    # 测试配置（test）→ image_count=0
    res = api.post(f"/local/v1/llm/profiles/{pid}/test", json={})
    assert res.status_code == 200 and res.json()["ok"] is True

    # 老单配置（legacy）非流式带 1 张图
    cfg = api.put(
        "/local/v1/llm/config",
        json={
            "provider": "openai",
            "base_url": GW,
            "model": "gw-model-a",
            "api_key": "sk-legacy-0000",
        },
    )
    assert cfg.status_code == 200, cfg.text
    res = _chat(api, {"prompt": "legacy 看图", "images": [IMG_A]})
    assert res.status_code == 200, res.text

    # 老单配置失败（500）带 1 张图 → 补记一条 ok=0 + image_count=1
    upstream.fail = True
    res = _chat(api, {"prompt": "legacy 失败", "images": [IMG_A]})
    assert res.status_code >= 400
    upstream.fail = False

    rows = _rows(app)
    assert [r["image_count"] for r in rows] == [2, 0, 2, 2, 1, 0, 1, 1]
    assert [r["ok"] for r in rows] == [1, 1, 1, 1, 0, 1, 1, 0]
    assert [r["profile_id"] for r in rows[:6]] == [pid] * 6
    assert rows[4]["error_code"] and rows[4]["kind"] == "translate"
    assert rows[5]["kind"] == "test"
    assert rows[6]["profile_id"] == "legacy" and rows[7]["profile_id"] == "legacy"
    assert rows[0]["tok_uncached_in"] == 7  # OpenAI: prompt 10 − cached 3
    assert rows[0]["tok_out"] == 8

    # /llm/usage：items 带 image_count（顺序为 id DESC）；summary.image_count 为已记录图片数之和
    body = api.get("/local/v1/llm/usage", params={"limit": 500}).json()
    assert body["total"] == 8
    items = body["items"]  # 新→旧
    assert [item["image_count"] for item in items] == [1, 1, 0, 1, 2, 2, 0, 2]
    assert body["summary"]["events"] == 8
    assert body["summary"]["ok_events"] == 6 and body["summary"]["failed_events"] == 2
    assert body["summary"]["image_count"] == 9
    assert "image_count" in body["image_count_rule"]
    assert "旧记录未采集" in body["image_count_rule"]
    # 过滤 profile 仍生效，且 image_count 字段在
    only = api.get("/local/v1/llm/usage", params={"profile_id": pid}).json()
    assert only["total"] == 6
    assert all("image_count" in item for item in only["items"])
    assert only["summary"]["image_count"] == 7


def test_usage_old_rows_without_image_count_read_as_null(make_app):
    """旧事件（image_count IS NULL）在 /usage 里返回 null，不冒充 0；summary 不计入。"""
    app, _upstream = make_app()
    api = Asgi(app)
    with app.state.db.transaction() as conn:
        conn.execute(
            "INSERT INTO llm_usage_event(ts, day, profile_id, provider, model, kind, ok, "
            "tok_uncached_in, tok_out, tok_total, precision, latency_ms, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (1700000000000, "2026-12-28", "legacy", "openai", "old-model", "other", 1, 5, 3, 8, "exact", 120, 1700000000000),
        )
    body = api.get("/local/v1/llm/usage").json()
    assert body["items"][0]["image_count"] is None
    assert body["summary"]["image_count"] == 0
    assert body["items"][0]["model"] == "old-model"


# ---------------------------------------------------------------------------
# 2. 旧库迁移（add-only）
# ---------------------------------------------------------------------------
OLD_ROW_TS = 1700000000000


def test_old_db_without_image_count_is_migrated_additively(tmp_path: Path):
    path = tmp_path / "old-image-count.db"
    db = Database(path)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO llm_usage_event(ts, day, profile_id, provider, model, kind, ok, "
            "tok_uncached_in, tok_out, tok_total, precision, latency_ms, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (OLD_ROW_TS, "2026-12-28", "legacy", "openai", "old-model", "other", 1, 5, 3, 8, "exact", 120, OLD_ROW_TS),
        )
    db.close()

    # 模拟 task-70 之前的旧库：没有 image_count 列（其余表 / 行保持原样）
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE llm_usage_event DROP COLUMN image_count")
    raw.commit()
    cols = {row[1] for row in raw.execute("PRAGMA table_info(llm_usage_event)")}
    assert "image_count" not in cols
    raw.close()

    # 用当前程序打开旧库：自动 ALTER 补列，user_version 不变，旧行保持 NULL
    db = Database(path)
    cols = {row["name"] for row in db.query_all("PRAGMA table_info(llm_usage_event)")}
    assert "image_count" in cols
    assert db.schema_version == 3
    old = db.query_one("SELECT model, image_count FROM llm_usage_event WHERE ts = ?", (OLD_ROW_TS,))
    assert old is not None and old["image_count"] is None and old["model"] == "old-model"
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO llm_usage_event(ts, day, profile_id, provider, model, kind, ok, image_count, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (OLD_ROW_TS + 1, "2026-12-28", "legacy", "openai", "new-model", "recognize", 1, 2, OLD_ROW_TS + 1),
        )
    rows = [dict(r) for r in db.query_all("SELECT model, image_count FROM llm_usage_event ORDER BY ts")]
    assert rows == [
        {"model": "old-model", "image_count": None},
        {"model": "new-model", "image_count": 2},
    ]
    db.close()

    # 再次打开：幂等（不会重复加列 / 报错），新行仍在
    db = Database(path)
    cols = [row["name"] for row in db.query_all("PRAGMA table_info(llm_usage_event)")]
    assert cols.count("image_count") == 1
    rows = [dict(r) for r in db.query_all("SELECT model, image_count FROM llm_usage_event ORDER BY ts")]
    assert rows[1] == {"model": "new-model", "image_count": 2}
    db.close()


def test_usage_limit_contract_still_capped_at_500(make_app):
    app, _upstream = make_app()
    api = Asgi(app)
    assert api.get("/local/v1/llm/usage", params={"limit": 501}).status_code == 422
    assert api.get("/local/v1/llm/usage", params={"limit": 0}).status_code == 422
    assert api.get("/local/v1/llm/usage", params={"limit": 500}).status_code == 200
