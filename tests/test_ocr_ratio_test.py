"""task-244：OCR 混合比例一键测试（ratio_test + recognize_blocks_pages mode/ratio 覆盖）单测。

不加载真模型 / 不碰 DML：
  * analyze_ratios：best / best_range（≤ best×(1+pct) 的连续候选）/ recommended / message；
  * _pick_combo / collect_ratio_test_pages：从本地项目选 3 页有框页（24–30 框优先）+ 各类 4xx 错误；
  * run_ratio_test：用假引擎验证调用序列（cpu → dml → 7 个 ratio）、不改引擎已保存的 ratio、热态跳过 warm；
  * recognize_blocks_pages：mode="cpu" / mode="dml" 测量路径、ratio 覆盖不修改 self._hybrid_ratio、非法 mode。
"""

from __future__ import annotations

import io

import pytest
from PIL import Image

from moeflow_client.ocr import ratio_test as rt
from moeflow_client.ocr.engine import LocalOcrEngine, OcrError


def _png_bytes(w: int = 80, h: int = 80) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _blocks(count: int = 2):
    return [{"bbox_px": [4 + i * 8, 4, 10 + i * 8, 14], "padding": 0} for i in range(count)]


def _row(ratio: float, total: float) -> dict:
    return {"ratio": ratio, "total_s": total, "gpu_share": round(ratio / (1 + ratio), 4)}


# ---------------------------------------------------------------------------
# analyze_ratios
# ---------------------------------------------------------------------------
def test_analyze_ratios_best_and_contiguous_range():
    rows = [
        _row(1.0, 1.20),
        _row(1.5, 1.10),
        _row(2.0, 1.05),
        _row(3.0, 1.12),
        _row(5.0, 1.40),
        _row(10.0, 1.60),
        _row(20.0, 1.80),
    ]
    a = rt.analyze_ratios(rows)
    assert a["best"]["ratio"] == 2.0
    assert a["recommended"] == 2.0
    # best×(1+10%) = 1.155 → 1.5 / 2 / 3 连续，1.0(1.20) 与 5.0(1.40) 不在区间
    assert a["best_range"]["min"] == 1.5 and a["best_range"]["max"] == 3.0
    assert a["best_range"]["label"] == "1.5–3 : 1"
    assert a["best_range"]["threshold_pct"] == 10.0
    assert "1.5–3" in a["message"] and "2:1" in a["message"]
    assert "最佳区间" in a["message"]


def test_analyze_ratios_single_point_range_and_empty():
    rows = [_row(1.0, 1.00), _row(1.5, 1.10), _row(2.0, 1.20), _row(3.0, 1.30)]
    a = rt.analyze_ratios(rows, best_pct=5.0)
    assert a["best"]["ratio"] == 1.0
    assert a["best_range"]["min"] == 1.0 and a["best_range"]["max"] == 1.0
    assert a["best_range"]["label"] == "1 : 1"
    assert "1 : 1" in a["message"]
    with pytest.raises(rt.RatioTestError):
        rt.analyze_ratios([])


def test_share_and_format():
    assert rt._share(3.5) == pytest.approx(0.7778)
    assert rt._share(1.0) == 0.5
    assert rt._share(20.0) == pytest.approx(0.9524)
    assert rt._fmt_ratio(3.5) == "3.5"
    assert rt._fmt_ratio(2.0) == "2"
    assert rt.RATIO_TEST_CANDIDATES == (1.0, 1.5, 2.0, 3.0, 5.0, 10.0, 20.0)


# ---------------------------------------------------------------------------
# 选页
# ---------------------------------------------------------------------------
def test_pick_combo_finds_24_block_combo():
    candidates = [{"blocks": n} for n in (5, 31, 9, 10, 12, 4)]
    assert rt._pick_combo(candidates, 3) == [0, 2, 3]  # 5+9+10=24
    assert rt._pick_combo([], 3) is None
    # 只有 2 页可用 → 取 2 页
    assert rt._pick_combo([{"blocks": 3}, {"blocks": 4}], 3) == [0, 1]


def test_parse_vertices_ok_and_bad():
    good = "[0.1,0.2,0.3,0.2,0.3,0.4,0.1,0.4]"
    assert rt._parse_vertices(good) == [0.1, 0.2, 0.3, 0.2, 0.3, 0.4, 0.1, 0.4]
    assert rt._parse_vertices([0, 0, 1, 0, 1, 1, 0, 1]) == [0.0, 0.0, 1.0, 0.0, 1.0, 1.0, 0.0, 1.0]
    for bad in ("not json", "[1,2,3]", None, "[0,0,1,0,1,1,0]", "[0,0,1,0,1,1,0,'x']", "[0,0,1,0,1,1,0,NaN]"):
        assert rt._parse_vertices(bad) is None


class _FakeDB:
    """最小 db 替身：按 SQL 文本模式返回 dict 行（支持 row['key']）。"""

    def __init__(self, projects, files, ext_by_sha, vertices_by_fid):
        self.projects = projects
        self.files = files
        self.ext_by_sha = ext_by_sha
        self.vertices_by_fid = vertices_by_fid

    def query_one(self, sql, params=()):
        if "FROM project WHERE pid" in sql:
            for p in self.projects:
                if p["pid"] == params[0]:
                    return p
            return None
        if "FROM image_object" in sql:
            ext = self.ext_by_sha.get(params[0])
            return {"ext": ext} if ext is not None else None
        return None

    def query_all(self, sql, params=()):
        if "FROM project" in sql:
            return list(self.projects)
        if "FROM file WHERE pid" in sql:
            return list(self.files.get(params[0], []))
        if "FROM source WHERE fid" in sql:
            return [{"vertices_json": v} for v in self.vertices_by_fid.get(params[0], [])]
        return []


class _FakeStorage:
    def __init__(self, shas):
        self.shas = set(shas)

    def has_image(self, sha, ext):
        return sha in self.shas

    def read_image(self, sha, ext):
        return b"img-" + sha.encode()


_VERTS = "[0.1,0.2,0.3,0.2,0.3,0.4,0.1,0.4]"


def _selection_fixture():
    projects = [
        {"pid": "p1", "name": "proj1", "source_language": "ja", "updated_at": 100},
    ]
    files = {
        "p1": [
            {"fid": "f1", "name": "a.jpg", "sha256": "s1"},
            {"fid": "f2", "name": "b.jpg", "sha256": "s2"},
            {"fid": "f3", "name": "c.jpg", "sha256": "s3"},
            {"fid": "f4", "name": "d.jpg", "sha256": "s4"},
        ]
    }
    ext = {"s1": "jpg", "s2": "jpg", "s3": "jpg", "s4": "jpg"}
    verts = {
        "f1": [_VERTS] * 5,
        "f2": [_VERTS] * 31,
        "f3": [_VERTS] * 9,
        "f4": [_VERTS] * 10,
    }
    return _FakeDB(projects, files, ext, verts), _FakeStorage(ext.keys())


def test_collect_ratio_test_pages_picks_3_pages_24_blocks():
    db, storage = _selection_fixture()
    sel = rt.collect_ratio_test_pages(db, storage, pages=3)
    assert sel["project"] == {"pid": "p1", "name": "proj1", "source_language": "ja"}
    assert [p["fid"] for p in sel["pages"]] == ["f1", "f3", "f4"]  # 5+9+10=24
    assert sel["block_count"] == 24
    assert [p["blocks"] for p in sel["pages"]] == [5, 9, 10]
    assert all(p["data"] for p in sel["pages"])
    assert sel["notes"] == []


def test_collect_ratio_test_pages_errors():
    db, storage = _selection_fixture()
    with pytest.raises(rt.RatioTestError) as e:
        rt.collect_ratio_test_pages(db, storage, project_id="nope")
    assert e.value.code == "OCR_RATIO_TEST_PROJECT_NOT_FOUND" and e.value.status == 404

    with pytest.raises(rt.RatioTestError) as e:
        rt.collect_ratio_test_pages(db, storage, pages=0)
    assert e.value.code == "OCR_RATIO_TEST_INVALID" and e.value.status == 422

    empty_db = _FakeDB([], {}, {}, {})
    with pytest.raises(rt.RatioTestError) as e:
        rt.collect_ratio_test_pages(empty_db, storage)
    assert e.value.code == "OCR_RATIO_TEST_NO_PROJECT" and e.value.status == 404

    nobox = _FakeDB(
        [{"pid": "p1", "name": "proj1", "source_language": "ja", "updated_at": 1}],
        {"p1": [{"fid": "f1", "name": "a.jpg", "sha256": "s1"}]},
        {"s1": "jpg"},
        {},
    )
    with pytest.raises(rt.RatioTestError) as e:
        rt.collect_ratio_test_pages(nobox, storage, project_id="p1")
    assert e.value.code == "OCR_RATIO_TEST_NO_BOXES" and e.value.status == 422


def test_collect_ratio_test_pages_when_only_one_page_available():
    db = _FakeDB(
        [{"pid": "p1", "name": "proj1", "source_language": "ja", "updated_at": 1}],
        {"p1": [{"fid": "f1", "name": "a.jpg", "sha256": "s1"}]},
        {"s1": "jpg"},
        {"f1": [_VERTS] * 6},
    )
    sel = rt.collect_ratio_test_pages(db, _FakeStorage(["s1"]), pages=3)
    assert len(sel["pages"]) == 1 and sel["block_count"] == 6
    assert any("只有 1 页" in n or "不在建议" in n for n in sel["notes"])


# ---------------------------------------------------------------------------
# run_ratio_test（假引擎）
# ---------------------------------------------------------------------------
class _FakeEngine:
    def __init__(self, *, loaded: bool = True, workers: int = 8):
        self.loaded = loaded
        self.workers = workers
        self.calls: list[tuple] = []
        self.hybrid_ratio = 3.5

    def describe(self):
        return {
            "workers": self.workers,
            "loaded": self.loaded,
            "worker_pool_loaded": self.workers if self.loaded else 0,
            "hybrid_ratio": self.hybrid_ratio,
        }

    def recognize_blocks_pages(self, pages, *, mode=None, ratio=None, **kwargs):
        self.calls.append((mode, ratio))
        return [
            [{"block_index": i, "text": f"t{i}"} for i in range(len(blocks))]
            for _data, blocks in pages
        ]


def _fake_selection():
    return {
        "project": {"pid": "p1", "name": "proj1", "source_language": "ja"},
        "pages": [
            {"fid": "f1", "name": "a.jpg", "blocks": 2, "vertices": [[0, 0, 1, 0, 1, 1, 0, 1]] * 2, "data": b"a"},
            {"fid": "f2", "name": "b.jpg", "blocks": 1, "vertices": [[0, 0, 1, 0, 1, 1, 0, 1]], "data": b"b"},
        ],
        "block_count": 3,
        "notes": [],
    }


def test_run_ratio_test_calls_cpu_dml_and_all_ratios():
    engine = _FakeEngine(loaded=True)
    out = rt.run_ratio_test(engine, _fake_selection())
    assert [c[0] for c in engine.calls] == ["cpu", "dml"] + [None] * 7
    assert [c[1] for c in engine.calls[2:]] == list(rt.RATIO_TEST_CANDIDATES)
    assert engine.calls[0][1] is None and engine.calls[1][1] is None
    assert engine.hybrid_ratio == 3.5  # 不改引擎已保存比例

    assert out["ok"] is True
    for key in (
        "duration_s", "tested_at", "project", "pages", "page_count", "block_count",
        "cpu", "gpu", "ratios", "best", "best_range", "recommended", "message", "warm_s", "notes",
    ):
        assert key in out, key
    assert out["project"] == {"pid": "p1", "name": "proj1"}
    assert out["page_count"] == 2 and out["block_count"] == 3
    assert [p["blocks"] for p in out["pages"]] == [2, 1]
    assert out["warm_s"] == 0.0  # 热态（loaded + worker_pool_loaded=8）→ 跳过 warm
    assert len(out["ratios"]) == 7 and out["ratios"][0]["ratio"] == 1.0
    assert out["ratios"][0]["gpu_share"] == 0.5
    assert out["recommended"] == out["best"]["ratio"]
    assert out["best_range"]["min"] <= out["best_range"]["max"]
    assert "最佳区间" in out["message"]
    assert any("热态" in n for n in out["notes"])
    assert out["duration_s"] >= 0
    for key in ("total_s", "pages_per_s", "ms_per_page", "ms_per_block"):
        assert key in out["cpu"] and key in out["gpu"] and key in out["ratios"][0]


def test_run_ratio_test_warms_when_cold():
    engine = _FakeEngine(loaded=False)
    out = rt.run_ratio_test(engine, _fake_selection())
    # cpu warm（1）+ dml warm（1）+ 9 次测量
    assert len(engine.calls) == 11
    assert engine.calls[0] == ("cpu", None) and engine.calls[1] == ("dml", None)
    assert out["warm_s"] >= 0  # 假引擎瞬时 → round(…,3) 可为 0
    assert not any("跳过 warm" in n for n in out["notes"])


# ---------------------------------------------------------------------------
# recognize_blocks_pages：mode / ratio 覆盖
# ---------------------------------------------------------------------------
def _dml_snapshot(monkeypatch, engine, effective: str = "dml"):
    monkeypatch.setattr(
        engine,
        "_ensure_sessions_for",
        lambda variant="default": (object(), object(), [" ", "a"], "x", "x", effective),
    )


def test_crosspage_ratio_override_does_not_mutate_engine(monkeypatch):
    engine = LocalOcrEngine(device="hybrid", hybrid_ratio=3.5)
    _dml_snapshot(monkeypatch, engine, "dml")
    seen: dict = {}

    def fake_hybrid(items, results, *, ratio, workers, threads_per_worker, pin_cpus=None):
        seen["ratio"] = ratio
        for idx, *_ in items:
            results[idx] = {"block_index": idx, "text": f"g{idx}"}

    monkeypatch.setattr(engine, "_recognize_items_hybrid", fake_hybrid)
    pages = [(_png_bytes(), _blocks(2)), (_png_bytes(), _blocks(3))]
    out = engine.recognize_blocks_pages(pages, ratio=5)
    assert seen["ratio"] == 5.0
    assert engine._hybrid_ratio == 3.5 and engine.describe()["hybrid_ratio"] == 3.5
    assert [r["block_index"] for r in out[0]] == [0, 1]
    assert [r["block_index"] for r in out[1]] == [0, 1, 2]

    engine.recognize_blocks_pages(pages, ratio=99)  # clamp 20
    assert seen["ratio"] == 20.0
    engine.recognize_blocks_pages(pages, ratio=None)  # 用已保存的 3.5
    assert seen["ratio"] == 3.5


def test_crosspage_mode_cpu_uses_worker_pool_only(monkeypatch):
    engine = LocalOcrEngine(device="hybrid")
    _dml_snapshot(monkeypatch, engine, "dml")
    dispatched: list = []

    class _W:
        def __init__(self, slot: int):
            self.slot = slot

    monkeypatch.setattr(
        engine,
        "_ensure_worker_pool_locked",
        lambda count, threads_per_worker, variant="default": [_W(i) for i in range(count)],
    )

    def fake_dispatch_pools(pools, items, results, language=None):
        dispatched.append(len(items))
        for idx, *_ in items:
            results[idx] = {"block_index": idx, "text": f"cpu-{idx}"}

    monkeypatch.setattr(engine, "_dispatch_cpu_pools", fake_dispatch_pools)

    def no_hybrid(*a, **k):
        raise AssertionError("mode=cpu must not use hybrid/DML")

    monkeypatch.setattr(engine, "_recognize_items_hybrid", no_hybrid)
    out = engine.recognize_blocks_pages(
        [(_png_bytes(), _blocks(2)), (_png_bytes(), _blocks(2))], mode="cpu"
    )
    assert dispatched == [4]
    assert [[r["text"] for r in p] for p in out] == [["cpu-0", "cpu-1"], ["cpu-2", "cpu-3"]]
    assert engine._hybrid_ratio == 3.5


def test_crosspage_mode_dml_uses_batched_dml(monkeypatch):
    engine = LocalOcrEngine(device="hybrid")
    _dml_snapshot(monkeypatch, engine, "dml")
    seen: dict = {}

    def fake_batch(items, results, language=None):
        seen["n"] = len(items)
        for idx, *_ in items:
            results[idx] = {"block_index": idx, "text": f"dml-{idx}"}

    monkeypatch.setattr(engine, "_recognize_items_batched_dml", fake_batch)
    out = engine.recognize_blocks_pages(
        [(_png_bytes(), _blocks(2)), (_png_bytes(), _blocks(1))], mode="dml"
    )
    assert seen["n"] == 3
    assert [[r["text"] for r in p] for p in out] == [["dml-0", "dml-1"], ["dml-2"]]

    # DML 不可用 → OcrError
    engine2 = LocalOcrEngine(device="hybrid")
    _dml_snapshot(monkeypatch, engine2, "cpu")
    with pytest.raises(OcrError):
        engine2.recognize_blocks_pages([(_png_bytes(), _blocks(1))], mode="dml")

    with pytest.raises(ValueError):
        engine.recognize_blocks_pages([(_png_bytes(), _blocks(1))], mode="bogus")
