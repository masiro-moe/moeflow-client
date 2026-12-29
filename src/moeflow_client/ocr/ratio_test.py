"""task-244：OCR 混合比例一键测试 —— 从本地项目取 3 页有框页，测 CPU/DML 平均速度 + 7 个比例。

流程（`POST /local/v1/ocr/ratio-test`）：
  1. 选页：本地项目（db + storage）中取有框且图片可读的页；默认 3 页、总框数尽量落在 24–30（目标 24）；
     不够 3 页就取可用页；可 body.project_id 指定项目。
  2. 预热全部 worker（冷态才预热；热态跳过）：先 `mode="cpu"`（P 池 + E 池若开，全部 worker 各 ≥1 块），
     再 `mode="dml"`（DML session/kernels 冷启动）；warm 耗时记 `warm_s`/`warm_ms`/`warm_workers`。
  3. 预热后依次测（单 rep，首轮 warm 不计入）：
       cpu  → `recognize_blocks_pages(..., mode="cpu")`（引擎现有 P/E CPU 池）
       gpu  → `recognize_blocks_pages(..., mode="dml")`（同一引擎现有 DML session，全 GPU batch）
       ratios → `recognize_blocks_pages(..., ratio=r)` for r in [1, 1.5, 2, 3, 5, 10, 20]
     每档返回 `warm_*` 平均速度（`warm_ms_per_page`/`warm_pages_per_s`/`warm_ms_per_block`）与
     `pool_plan`（GPU/CPU 目标块数）；顶层 `pool_plan` 给出本次设置的池计划。
     全部复用同一个引擎/会话/池，**不新建第二个 DML session**；不改用户设置的 hybrid_ratio（ratio 是调用参数覆盖）。
  4. 分析：best=预热后平均速度最快（`warm_ms_per_block`）的一档；best_range=与 best 相差 ≤10% 的**连续**
     候选比例；recommended=最佳区间内平均速度最快的一档（并列 → 离 3.5 最近）；足够框数（≥24）才作准；
     中文 message；`warm_s`/`best_range`/`recommended`/`pool_plan` 对齐前端 `normalizeOcrRatioTestResponse`。
"""

from __future__ import annotations

import itertools
import json
import math
import time
from datetime import datetime
from typing import Any

#: 测试的候选比例（task-244）
RATIO_TEST_CANDIDATES: tuple[float, ...] = (1.0, 1.5, 2.0, 3.0, 5.0, 10.0, 20.0)
#: 取页目标：总框数 ~24–30（目标 24；3 页 24 框已足够区分比例且更快；避免 31 框大页）
RATIO_TEST_TARGET_BLOCKS = 24
RATIO_TEST_MIN_BLOCKS = 24
RATIO_TEST_MAX_BLOCKS = 30
RATIO_TEST_DEFAULT_PAGES = 3
RATIO_TEST_MAX_PAGES = 6
#: best_range：总耗时 ≤ best × (1 + 10%)（单 rep 测量有噪声 → 10% 更稳；任务允许 5% 或 10%）
RATIO_TEST_BEST_RANGE_PCT = 10.0


class RatioTestError(Exception):
    """比例测试的业务错误（endpoint 转 ApiError；4xx）。"""

    def __init__(self, code: str, message: str, status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = int(status)


# ---------------------------------------------------------------------------
# 选页（db + storage）
# ---------------------------------------------------------------------------
def _parse_vertices(raw: Any) -> list[float] | None:
    """source.vertices_json（8 个归一化浮点：4 点 x,y）→ list[float]；非法 → None。"""
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except Exception:  # noqa: BLE001
            return None
    else:
        value = raw
    if not isinstance(value, (list, tuple)) or len(value) != 8:
        return None
    try:
        out = [float(v) for v in value]
    except (TypeError, ValueError):
        return None
    if any(math.isnan(v) for v in out):  # NaN
        return None
    return out


def _combo_key(counts: list[int], total: int, k: int, pages: int) -> tuple:
    """组合打分：3 页且在 24–30 框内 → 越接近 24 越好；并列取更均衡（max 小）；再按页序稳定。"""
    in_range = k == pages and RATIO_TEST_MIN_BLOCKS <= total <= RATIO_TEST_MAX_BLOCKS
    return (
        0 if in_range else 1,
        abs(total - RATIO_TEST_TARGET_BLOCKS),
        max(counts) if counts else 0,
        tuple(sorted(counts, reverse=True)),
    )


def _pick_combo(candidates: list[dict[str, Any]], pages: int) -> list[int] | None:
    """从候选页里选 min(pages, n) 页；返回页下标（按候选原顺序）。"""
    if not candidates:
        return None
    k = min(int(pages), len(candidates))
    best: tuple | None = None
    best_idx: list[int] | None = None
    for combo in itertools.combinations(range(len(candidates)), k):
        counts = [int(candidates[i]["blocks"]) for i in combo]
        total = sum(counts)
        key = _combo_key(counts, total, k, pages) + (combo,)
        if best is None or key < best:
            best = key
            best_idx = list(combo)
    return best_idx


def _project_candidates(db: Any, storage: Any, pid: str) -> list[dict[str, Any]]:
    """某项目的候选有框页（图片可读 + ≥1 个合法 8 浮点框；按页序）。"""
    try:
        files = db.query_all(
            "SELECT fid, name, sha256 FROM file WHERE pid = ? ORDER BY page_rank, name",
            (pid,),
        )
    except Exception:  # noqa: BLE001
        return []
    out: list[dict[str, Any]] = []
    for f in files:
        fid = str(f["fid"])
        sha = str(f["sha256"] or "")
        if not sha:
            continue
        try:
            img = db.query_one("SELECT ext FROM image_object WHERE sha256 = ?", (sha,))
        except Exception:  # noqa: BLE001
            img = None
        if img is None:
            continue
        ext = str(img["ext"] or "")
        try:
            if not storage.has_image(sha, ext):
                continue
        except Exception:  # noqa: BLE001,S112 - 单页异常跳过
            continue
        try:
            rows = db.query_all(
                "SELECT vertices_json FROM source WHERE fid = ? ORDER BY rank", (fid,)
            )
        except Exception:  # noqa: BLE001,S112 - 单页异常跳过
            continue
        vertices = [v for v in (_parse_vertices(r["vertices_json"]) for r in rows) if v is not None]
        if not vertices:
            continue
        out.append(
            {
                "fid": fid,
                "name": str(f["name"] or fid),
                "blocks": len(vertices),
                "vertices": vertices,
                "sha256": sha,
                "ext": ext,
            }
        )
    return out


def collect_ratio_test_pages(
    db: Any,
    storage: Any,
    *,
    project_id: str | None = None,
    pages: int = RATIO_TEST_DEFAULT_PAGES,
) -> dict[str, Any]:
    """选项目 + 页 + 读图片 bytes。返回 {project, pages:[{fid,name,blocks,vertices,data}], block_count, notes}。

    错误 → RatioTestError（404 无项目/无页；422 无框/图片读取失败）。
    """
    if isinstance(pages, bool) or not isinstance(pages, int) or not (1 <= pages <= RATIO_TEST_MAX_PAGES):
        raise RatioTestError(
            "OCR_RATIO_TEST_INVALID",
            f"pages 必须是 1~{RATIO_TEST_MAX_PAGES} 的整数，收到 {pages!r}",
            422,
        )
    notes: list[str] = []
    if project_id is not None:
        try:
            proj = db.query_one(
                "SELECT pid, name, source_language FROM project WHERE pid = ?",
                (str(project_id),),
            )
        except Exception:  # noqa: BLE001
            proj = None
        if proj is None:
            raise RatioTestError(
                "OCR_RATIO_TEST_PROJECT_NOT_FOUND",
                f"本地项目不存在：{project_id}",
                404,
            )
        projects = [proj]
    else:
        try:
            projects = db.query_all(
                "SELECT pid, name, source_language, updated_at FROM project "
                "ORDER BY updated_at DESC, created_at DESC"
            )
        except Exception:  # noqa: BLE001
            projects = []
        if not projects:
            raise RatioTestError(
                "OCR_RATIO_TEST_NO_PROJECT",
                "本地还没有项目；请先创建本地项目并完成打框后再测。",
                404,
            )

    best_pick: dict[str, Any] | None = None
    best_score: tuple | None = None
    for proj in projects:
        pid = str(proj["pid"])
        candidates = _project_candidates(db, storage, pid)
        if not candidates:
            continue
        idxs = _pick_combo(candidates, int(pages))
        if not idxs:
            continue
        picked = [candidates[i] for i in idxs]
        counts = [int(c["blocks"]) for c in picked]
        total = sum(counts)
        in_range = len(picked) == int(pages) and RATIO_TEST_MIN_BLOCKS <= total <= RATIO_TEST_MAX_BLOCKS
        try:
            updated = int(proj["updated_at"] or 0)
        except (KeyError, IndexError, TypeError):
            updated = 0
        score = (
            0 if in_range else 1,
            abs(total - RATIO_TEST_TARGET_BLOCKS),
            -updated,
        )
        if best_score is None or score < best_score:
            best_score = score
            best_pick = {"project": proj, "picked": picked}
    if best_pick is None:
        if project_id is not None:
            raise RatioTestError(
                "OCR_RATIO_TEST_NO_BOXES",
                "该项目没有可测试的有框页面（需已打框且图片可读）；请先完成打框后再测。",
                422,
            )
        raise RatioTestError(
            "OCR_RATIO_TEST_NO_PAGES",
            "本地项目里没有可测试的有框页面（需已打框且图片可读）；请先在本地项目中完成打框。",
            404,
        )

    proj = best_pick["project"]
    picked = best_pick["picked"]
    page_out: list[dict[str, Any]] = []
    total = 0
    for c in picked:
        try:
            data = storage.read_image(str(c["sha256"]), str(c["ext"]))
        except Exception as exc:
            raise RatioTestError(
                "OCR_RATIO_TEST_IMAGE_READ_FAILED",
                f"读取页面图片失败（{c['name']}）：{type(exc).__name__}: {exc}",
                422,
            ) from exc
        page_out.append(
            {
                "fid": c["fid"],
                "name": c["name"],
                "blocks": int(c["blocks"]),
                "vertices": c["vertices"],
                "data": data,
            }
        )
        total += int(c["blocks"])
    if len(page_out) < int(pages):
        notes.append(f"可用有框页只有 {len(page_out)} 页（请求 {pages} 页）→ 按可用页测试")
    if not (RATIO_TEST_MIN_BLOCKS <= total <= RATIO_TEST_MAX_BLOCKS):
        notes.append(
            f"所选页总框数 {total} 不在建议的 {RATIO_TEST_MIN_BLOCKS}–{RATIO_TEST_MAX_BLOCKS} 范围（可用页不足）"
        )
    return {
        "project": {
            "pid": str(proj["pid"]),
            "name": str(proj["name"] or proj["pid"]),
            "source_language": str(proj["source_language"] or "ja"),
        },
        "pages": page_out,
        "block_count": total,
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# 测量 + 分析
# ---------------------------------------------------------------------------
def _fmt_ratio(value: float) -> str:
    return f"{float(value):g}"


def _share(ratio: float) -> float:
    r = float(ratio)
    return round(r / (1.0 + r), 4)


def _metrics(total_s: float, page_count: int, block_count: int) -> dict[str, float]:
    pages = max(1, int(page_count))
    blocks = max(1, int(block_count))
    return {
        "total_s": round(float(total_s), 3),
        "pages_per_s": round(pages / total_s, 3) if total_s > 0 else 0.0,
        "ms_per_page": round(total_s / pages * 1000, 1),
        "ms_per_block": round(total_s / blocks * 1000, 1),
    }


def _count_errors(pages_out: Any) -> int:
    n = 0
    try:
        for page in pages_out:
            for r in page:
                if isinstance(r, dict) and r.get("error"):
                    n += 1
    except Exception:  # noqa: BLE001
        return 0
    return n


def analyze_ratios(
    ratio_rows: list[dict[str, Any]],
    *,
    best_pct: float = RATIO_TEST_BEST_RANGE_PCT,
    min_blocks: int = RATIO_TEST_MIN_BLOCKS,
) -> dict[str, Any]:
    """task-280：按**预热后平均速度**（`warm_ms_per_block` / `warm_s`，缺失回落 `total_s`）选 best；
    best_range = 与 best 相差 ≤best_pct% 的**连续**候选；recommended = 最佳范围里「足够框数下
    平均速度最快」的那一档（速度并列 → 离 3.5 最近）；message 中文。

    * 速度指标取 `warm_ms_per_block`（越小越快；缺失 → `warm_total_s` → `ms_per_block` → `total_s`）。
    * 「足够框数」：`block_count >= min_blocks`（默认 24，与选页目标一致）；框数不足 → 只按速度给
      best/best_range，recommended 仍给最优但 message 标注「框数不足（N 框 < 24）」。
    """
    if not ratio_rows:
        raise RatioTestError("OCR_RATIO_TEST_FAILED", "没有可分析的比例结果", 409)

    def _speed(row: dict[str, Any]) -> float:
        for key in ("warm_ms_per_block", "warm_ms_per_page", "ms_per_block"):
            value = row.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                return float(value)
        for key in ("warm_total_s", "total_s"):
            value = row.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                return float(value)
        return float("inf")

    best = min(ratio_rows, key=lambda x: (_speed(x), abs(float(x["ratio"]) - 3.5)))
    best_speed = _speed(best)
    threshold = best_speed * (1.0 + float(best_pct) / 100.0)
    idx_best = ratio_rows.index(best)
    lo = hi = idx_best
    while lo - 1 >= 0 and _speed(ratio_rows[lo - 1]) <= threshold:
        lo -= 1
    while hi + 1 < len(ratio_rows) and _speed(ratio_rows[hi + 1]) <= threshold:
        hi += 1
    run = ratio_rows[lo : hi + 1]
    lo_r = float(run[0]["ratio"])
    hi_r = float(run[-1]["ratio"])
    label = (
        f"{_fmt_ratio(lo_r)}–{_fmt_ratio(hi_r)} : 1"
        if lo_r != hi_r
        else f"{_fmt_ratio(lo_r)} : 1"
    )
    # recommended：最佳范围内速度最快的（并列 → 离 3.5 最近）
    in_run = min(run, key=lambda x: (_speed(x), abs(float(x["ratio"]) - 3.5)))
    recommended = float(in_run["ratio"])
    block_count = best.get("block_count")
    enough = block_count is None or int(block_count) >= int(min_blocks)
    enough_text = "" if enough else f"（框数不足：{block_count} 框 < {int(min_blocks)}；仅供参考）"
    message = (
        f"本机最佳区间：GPU:CPU ≈ {label}（推荐 {_fmt_ratio(recommended)}:1）{enough_text}"
    )
    return {
        "best": best,
        "best_range": {"min": lo_r, "max": hi_r, "label": label, "threshold_pct": float(best_pct)},
        "recommended": recommended,
        "message": message,
        "enough_blocks": bool(enough),
        "speed_metric": "warm_ms_per_block",
    }


def _pool_plan_summary(desc: dict[str, Any], ratio: float) -> dict[str, Any]:
    """task-280：ratio-test 的 `pool_plan`（来自 engine.describe()；不加载/不新建任何会话）。"""
    pools = []
    for p in desc.get("pools") or []:
        if not isinstance(p, dict):
            continue
        item = {
            "id": p.get("id"),
            "workers": int(p.get("workers") or 0),
            "threads_per_worker": int(p.get("threads_per_worker") or 1),
            "pin_cpus": list(p.get("pin_cpus") or []),
            "enabled": bool(p.get("enabled")),
            "weight": p.get("weight"),
        }
        if p.get("max_batch"):
            item["max_batch"] = p.get("max_batch")
        pools.append(item)
    return {
        "ratio": float(ratio),
        "reserved_p_cores": int(desc.get("cpu_reserved_p_cores") or 0),
        "allow_e_cores": bool(desc.get("allow_e_cores")),
        "pools": pools,
        "npu_available": bool(desc.get("npu_available")),
        # task-73：NPU 开关（用户设置）与本次实际是否启用（可用 + hybrid + 开关）
        "npu_switch": bool(desc.get("npu_enabled", True)),
        "npu_enabled": bool(desc.get("npu_active", desc.get("npu_available", False))),
    }


def _public_pool_plan(plan: Any, blocks: int) -> dict[str, Any]:
    """把 `engine.build_pool_plan(...)` 结果裁剪为可 JSON 序列化、给前端/报告的 `pool_plan`。

    字段：`mode` / `ratio` / `gpu_share` / `cpu_share` / `gpu_target` / `cpu_target` /
    `reserved_p_cores` / `allow_e_cores` / `pools`（每池 id/workers/threads_per_worker/pin_cpus/
    enabled/weight/target/reason）/ `npu_available` / `npu_reason`。
    """
    if not isinstance(plan, dict):
        return {}
    pools = []
    for p in plan.get("pools") or []:
        if not isinstance(p, dict):
            continue
        item: dict[str, Any] = {
            "id": p.get("id"),
            "workers": int(p.get("workers") or 0),
            "threads_per_worker": int(p.get("threads_per_worker") or 1),
            "pin_cpus": list(p.get("pin_cpus") or []),
            "enabled": bool(p.get("enabled")),
            "weight": p.get("weight"),
            "reason": p.get("reason") or "",
        }
        if p.get("target") is not None:
            item["target"] = p.get("target")
        if p.get("max_batch"):
            item["max_batch"] = p.get("max_batch")
        pools.append(item)
    out: dict[str, Any] = {
        "mode": plan.get("mode"),
        "ratio": plan.get("ratio"),
        "gpu_share": plan.get("gpu_share"),
        "cpu_share": plan.get("cpu_share"),
        "gpu_target": plan.get("gpu_target"),
        "cpu_target": plan.get("cpu_target"),
        "reserved_p_cores": int(plan.get("reserved_p_cores") or 0),
        "allow_e_cores": bool(plan.get("allow_e_cores")),
        "n_blocks": plan.get("n_blocks", blocks),
        "pools": pools,
        "npu_available": bool(plan.get("npu_available")),
        # task-73：npu_enabled = 本次实际启用（池 enabled）；npu_switch = 用户开关
        "npu_enabled": bool(
            plan.get(
                "npu_enabled",
                any(p.get("id") == "npu" and p.get("enabled") for p in pools),
            )
        ),
        "npu_switch": bool(plan.get("npu_switch", plan.get("npu_enabled", True))),
        "npu_target": plan.get("npu_target"),
        "npu_reason": plan.get("npu_reason") or "",
    }
    return out


def _add_warm_metrics(metrics: dict[str, Any], page_count: int, block_count: int) -> dict[str, Any]:
    """task-280：每档/每设备 `warm_*` 平均速度（预热后的计时；首轮 warm 不计入）。

    * `warm_total_s` = 该档测量总耗时（预热后）；
    * `warm_ms_per_page` / `warm_pages_per_s` / `warm_ms_per_block` 由它折算。
    """
    total = float(metrics.get("total_s") or 0.0)
    pages = max(1, int(page_count))
    blocks = max(1, int(block_count))
    return {
        **metrics,
        "warm_total_s": metrics.get("total_s"),
        "warm_ms_per_page": round(total / pages * 1000, 1),
        "warm_pages_per_s": round(pages / total, 3) if total > 0 else 0.0,
        "warm_ms_per_block": round(total / blocks * 1000, 1),
    }


def run_ratio_test(
    engine: Any,
    selection: dict[str, Any],
    *,
    candidates: tuple[float, ...] = RATIO_TEST_CANDIDATES,
    best_pct: float = RATIO_TEST_BEST_RANGE_PCT,
    warm: bool = True,
) -> dict[str, Any]:
    """同一引擎测量 cpu / dml / 7 个 ratio；返回 UI 契约 JSON（不改引擎/保存的设置）。

    task-280：先预热**全部 worker**（CPU P 池 + E 池若开 + DML session，冷加载/冷 kernel 不计入），
    再测 CPU/DML 与各档 `hybrid_ratio`；每档返回 `warm_*` 平均速度；`best_range`/`recommended`
    按预热后速度 + 足够框数（≥24）计算；`pool_plan` 给出本次池计划。
    """
    t0 = time.perf_counter()
    pages = selection["pages"]
    proj = selection["project"]
    notes: list[str] = list(selection.get("notes") or [])
    payload = [(p["data"], p["vertices"]) for p in pages]
    page_count = len(pages)
    block_count = sum(int(p["blocks"]) for p in pages)
    desc = engine.describe()
    workers = max(1, int(desc.get("workers") or 1))
    # 池计划（若引擎提供 build_pool_plan；旧/假引擎没有 → 从 describe 的 pools 生成）
    pool_plan = None
    try:
        if hasattr(engine, "build_pool_plan"):
            pool_plan = _public_pool_plan(
                engine.build_pool_plan(mode="hybrid", n_blocks=block_count), block_count
            )
    except Exception:  # noqa: BLE001 - 计划只是观测信息，失败不影响测速
        pool_plan = None
    if not pool_plan:
        pool_plan = _pool_plan_summary(desc, float(desc.get("hybrid_ratio") or 3.5))
    notes.append("ratio = GPU:CPU 按块数（hybrid_ratio 权重）；GPU 份额 = ratio/(1+ratio)；测量为单 rep、预热后计时")
    notes.append(
        f"best_range 判定：预热后平均速度与 best 相差 ≤{best_pct:g}% 的连续候选比例；"
        f"recommended = 最佳区间内平均速度最快的候选（需足够框数 ≥{RATIO_TEST_MIN_BLOCKS}）"
    )

    warm_s = 0.0
    warm_ms = 0.0
    warmup_rounds = 0
    warm_workers: list[dict[str, Any]] = []
    if warm:
        pools_desc = desc.get("pools") or []
        cpu_enabled = [p for p in pools_desc if p.get("id") in {"p_cores", "e_cores"} and p.get("enabled") and int(p.get("workers") or 0) > 0]
        want_workers = sum(int(p["workers"]) for p in cpu_enabled) or workers
        loaded_hot = bool(desc.get("loaded")) and int(desc.get("worker_pool_loaded") or 0) >= want_workers
        if loaded_hot:
            notes.append("引擎会话与 CPU worker 池已加载（热态）→ 跳过 warm")
        else:
            # CPU warm：让全部 worker 各至少 1 块（按块数选出够的页；必要时累加最小页）
            need = max(2, want_workers)
            enough = [p for p in pages if int(p["blocks"]) >= need]
            if enough:
                cpu_warm_pages = [min(enough, key=lambda p: int(p["blocks"]))]
            else:
                cpu_warm_pages = []
                wblocks = 0
                for p in sorted(pages, key=lambda p: int(p["blocks"])):
                    cpu_warm_pages.append(p)
                    wblocks += int(p["blocks"])
                    if wblocks >= need:
                        break
            # DML warm：用最少块的一页（加载 DML session + 热 kernel；省时）
            dml_warm_page = min(pages, key=lambda p: int(p["blocks"]))
            tw = time.perf_counter()

            def _warm_stats(mode: str) -> dict[str, Any]:
                last = getattr(engine, "_last_schedule", None) or {}
                counts = last.get("counts") if isinstance(last, dict) else None
                return {
                    "mode": mode,
                    "seconds": round(time.perf_counter() - tw, 3),
                    "ok": True,
                    "counts": counts if isinstance(counts, dict) else None,
                }

            try:
                if hasattr(engine, "recognize_blocks_pages"):
                    engine.recognize_blocks_pages(
                        [(p["data"], p["vertices"]) for p in cpu_warm_pages], mode="cpu"
                    )  # 预热 CPU P/E worker 池（含冷加载）
                    warm_workers.append(_warm_stats("cpu"))
                    engine.recognize_blocks_pages(
                        [(dml_warm_page["data"], dml_warm_page["vertices"])], mode="dml"
                    )  # 预热 DML session/kernels（含冷加载）
                    warm_workers.append(_warm_stats("dml"))
                else:
                    # 旧/最小引擎接口：只用 recognize_blocks（无 mode）预热
                    engine.recognize_blocks_pages(payload)
                    warm_workers.append(_warm_stats("all"))
            except Exception as exc:
                # DML warm 失败不阻止 ratio 测量（ratio 行会各自报错/回退），但 CPU warm 失败要报
                if not warm_workers:
                    raise RatioTestError(
                        "OCR_RATIO_TEST_WARM_FAILED",
                        f"OCR 预热失败：{type(exc).__name__}: {exc}",
                        409,
                    ) from exc
                notes.append(f"DML 预热失败（继续测量）：{type(exc).__name__}: {exc}")
            warm_s = round(time.perf_counter() - tw, 3)
            warm_ms = round(warm_s * 1000, 1)
            warmup_rounds = 1
    errors = 0

    def measure(mode: str | None = None, ratio: float | None = None) -> dict[str, Any]:
        nonlocal errors
        ts = time.perf_counter()
        out = engine.recognize_blocks_pages(payload, mode=mode, ratio=ratio)
        dt = time.perf_counter() - ts
        errors += _count_errors(out)
        m = _metrics(dt, page_count, block_count)
        m["block_count"] = int(block_count)
        m["page_count"] = int(page_count)
        return _add_warm_metrics(m, page_count, block_count)

    cpu = measure("cpu")
    gpu = measure("dml")
    ratio_rows: list[dict[str, Any]] = []
    for r in candidates:
        m = measure(None, float(r))
        # 每档的池计划（实际生效的目标块数）：用引擎 build_pool_plan 计算（纯观测）
        try:
            rp = _public_pool_plan(
                engine.build_pool_plan(ratio=float(r), mode="hybrid", n_blocks=block_count), block_count
            ) if hasattr(engine, "build_pool_plan") else None
        except Exception:  # noqa: BLE001
            rp = None
        if isinstance(rp, dict):
            m["pool_plan"] = {
                "gpu_target": rp.get("gpu_target"),
                "cpu_target": rp.get("cpu_target"),
                "pools": [
                    {"id": p.get("id"), "workers": p.get("workers"), "target": p.get("target"), "weight": p.get("weight")}
                    for p in (rp.get("pools") or [])
                ],
            }
        ratio_rows.append({"ratio": float(r), "gpu_share": _share(r), **m})
    analysis = analyze_ratios(ratio_rows, best_pct=best_pct, min_blocks=RATIO_TEST_MIN_BLOCKS)
    enough = bool(analysis.get("enough_blocks", True))
    if not enough:
        notes.append(
            f"所选页总框数 {block_count} < {RATIO_TEST_MIN_BLOCKS}：比例建议仅供参考（框数不足以稳定区分各档）"
        )
    if errors:
        notes.append(f"注意：有 {errors} 个框返回 error（见引擎 last_error）；耗时仍计入")
    duration_s = round(time.perf_counter() - t0, 2)
    out = {
        "ok": True,
        "duration_s": duration_s,
        "tested_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "project": {"pid": proj["pid"], "name": proj["name"]},
        "pages": [{"fid": p["fid"], "name": p["name"], "blocks": int(p["blocks"])} for p in pages],
        "page_count": page_count,
        "block_count": block_count,
        "cpu": cpu,
        "gpu": gpu,
        "ratios": ratio_rows,
        "best": analysis["best"],
        "best_range": analysis["best_range"],
        "recommended": analysis["recommended"],
        "message": analysis["message"],
        "warm_s": warm_s,
        "warm_ms": warm_ms,
        "warmup_rounds": warmup_rounds,
        "warm_workers": warm_workers,
        "warmup_note": "首轮/冷启动编译不计入平均；已预热全部 CPU worker（含 E 核池若开启）与 DML session",
        "measure_mode": "warm_avg",
        "pool_plan": pool_plan,
        "npu_available": bool(pool_plan.get("npu_available")) if isinstance(pool_plan, dict) else False,
        # task-73：NPU 是否真正启用（关闭时不参与权重/目标；可用性仍如实给 npu_available）
        "npu_enabled": bool(pool_plan.get("npu_enabled", False)) if isinstance(pool_plan, dict) else False,
        "cpu_topology": desc.get("cpu_topology"),
        "cpu_model": desc.get("cpu_model"),
        "cpu_is_core_ultra": bool(desc.get("cpu_is_core_ultra", False)),
        "e_core_hint": desc.get("e_core_hint"),
        "enough_blocks": enough,
        # task-280（21:1x 用户决定）：推荐结果给出各池权重表 pool_weights；权重来源 = 'tested'（测试结果）
        "ratio_source": "tested",
        "pool_weights": _pool_weights_for(ratio_rows, analysis["recommended"], desc),
        "pool_weights_note": (
            "ratio_source='tested'：权重取自预热后最佳区间推荐档（GPU:CPU = r:1；E 池按 worker 数分 CPU 份额；"
            "NPU 可用且开启时 NPU 权重 = npu_weight（默认 2.0 等效 ≈2 个大核，来自 275HX 实测）；"
            "优先级：用户设置/测试结果 > 默认参考；npu_enabled=false 时 NPU 权重为 0"
        ),
        "notes": notes,
    }
    return out


def _pool_weights_for(ratio_rows: list[dict[str, Any]], recommended: float, desc: dict[str, Any]) -> dict[str, Any]:
    """task-280（21:1x）：由推荐档折算各池权重（GPU / p_cores / e_cores / npu），供设置页展示与保存。"""
    row = next((r for r in ratio_rows if float(r.get("ratio", 0)) == float(recommended)), None)
    if row is None:
        row = {"ratio": float(recommended)}
    r = float(row.get("ratio", recommended))
    pp = row.get("pool_plan") if isinstance(row.get("pool_plan"), dict) else {}
    pools = pp.get("pools") or (desc.get("pools") or [])
    weights: dict[str, Any] = {"gpu": round(r / (1.0 + r), 4), "p_cores": None, "e_cores": None, "npu": 0.0}
    cpu_target = pp.get("cpu_target")
    cpu_share = 1.0 / (1.0 + r)
    npu_weight = float(desc.get("npu_weight", 2.0) or 2.0)
    npu_avail = bool(desc.get("npu_available", False))
    npu_pool = next((p for p in pools if isinstance(p, dict) and p.get("id") == "npu"), None)
    npu_active = bool(npu_avail and npu_pool and npu_pool.get("enabled"))
    if npu_active:
        den = r + 1.0 + npu_weight
        weights["gpu"] = round(r / den, 4)
        weights["npu"] = round(npu_weight / den, 4)
        cpu_share = 1.0 / den
    # 每档的 pool_plan.pools 只有 {id, workers, target, weight}（无 enabled）→ 以 workers>0 判启用
    cpu_pools = [
        p for p in pools
        if isinstance(p, dict) and p.get("id") in {"p_cores", "e_cores"}
        and int(p.get("workers") or 0) > 0 and p.get("enabled", True)
    ]
    wsum = sum(int(p.get("workers") or 0) for p in cpu_pools) or 0
    if wsum > 0:
        for p in cpu_pools:
            weights[p["id"]] = round(cpu_share * int(p.get("workers") or 0) / wsum, 4)
        if not any(p.get("id") == "e_cores" for p in cpu_pools):
            weights["e_cores"] = 0.0
    return {
        "ratio": r,
        "gpu": weights["gpu"],
        "cpu": round(sum(v for k, v in weights.items() if k in {"p_cores", "e_cores"} and v), 4),
        "npu": weights["npu"],
        "npu_weight_equiv": npu_weight if npu_active else None,
        "pools": weights,
        "source": "tested",
        "gpu_target": pp.get("gpu_target"),
        "cpu_target": cpu_target,
        "npu_target": pp.get("npu_target") or 0,
    }
