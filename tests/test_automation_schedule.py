"""task-240：`options.schedule` 去掉 pipeline。

auto → **paged**（默认；hybrid 在 OCR 内部 GPU 批量 + CPU 并发）；`phased` 显式保留；
旧 `pipeline`（前后脚）已移除 → PUT 校验 422；直接构造收到也回退 paged（不再并发 DML）。
"""

from __future__ import annotations

from types import SimpleNamespace

from moeflow_client.api import automation as A


def _ctx(describe: dict, schedule: str = "auto"):
    ctx = object.__new__(A._RunContext)
    ctx.plan = SimpleNamespace(schedule=schedule)
    ctx.detector = SimpleNamespace(describe=lambda: describe)
    return ctx


def _step(tags=("mark", "ocr"), tool: str = "local") -> A.RunStep:
    return A.RunStep(
        index=0, tags=tuple(tags), tool=tool, model=None, prompt="", target_language=None
    )


def test_resolve_local_schedule_auto_is_paged():
    # task-240：auto 永远 paged（无论 detector / OCR 设备、线程数）
    for effective in ("dml", "cpu", "npu", "hybrid"):
        for threads in (4, 8, 16, 24):
            assert (
                _ctx(
                    {"effective_device": effective, "device": effective, "threads": threads}
                )._resolve_local_schedule()
                == "paged"
            )
    assert _ctx({"available": True})._resolve_local_schedule() == "paged"
    assert _ctx({})._resolve_local_schedule() == "paged"
    # 显式 phased 保留；paged 原样
    assert (
        _ctx({"effective_device": "dml", "threads": 24}, schedule="phased")._resolve_local_schedule()
        == "phased"
    )
    assert (
        _ctx({"effective_device": "cpu", "threads": 2}, schedule="paged")._resolve_local_schedule()
        == "paged"
    )


def test_resolve_local_schedule_legacy_pipeline_falls_back_to_paged():
    # 老计划/直接构造仍带 pipeline → 不再并发（回退 paged），即便 OCR 是 CPU
    for ocr_eff in ("cpu", "dml", "hybrid"):
        ctx = _ctx({"effective_device": "dml", "threads": 24}, schedule="pipeline")
        ctx.ocr = SimpleNamespace(describe=lambda ocr_eff=ocr_eff: {"effective_device": ocr_eff})
        assert ctx._resolve_local_schedule() == "paged"
    ctx = _ctx({"effective_device": "cpu", "threads": 24}, schedule="pipeline")
    ctx.ocr = SimpleNamespace(describe=lambda: {"effective_device": "cpu"})
    assert ctx._resolve_local_schedule() == "paged"



def test_resolve_local_schedule_auto_hybrid_ocr_is_phased():
    """task-242：auto + OCR 生效设备 hybrid → phased（阶段 2 跨页混合）；其余仍 paged。"""
    ctx = _ctx({"effective_device": "dml", "threads": 24})
    ctx.ocr = SimpleNamespace(describe=lambda: {"effective_device": "hybrid"})
    assert ctx._resolve_local_schedule() == "phased"
    ctx.plan = SimpleNamespace(schedule="auto")
    assert ctx._resolve_local_schedule() == "phased"
    # 显式 paged 仍尊重
    ctx.plan = SimpleNamespace(schedule="paged")
    assert ctx._resolve_local_schedule() == "paged"
    # 显式 phased 仍可
    ctx.plan = SimpleNamespace(schedule="phased")
    assert ctx._resolve_local_schedule() == "phased"
    # 旧 pipeline 直接构造 → paged（即使 OCR=hybrid）
    ctx.plan = SimpleNamespace(schedule="pipeline")
    assert ctx._resolve_local_schedule() == "paged"
    # OCR 非 hybrid（cpu/dml）→ auto 仍 paged
    for eff in ("cpu", "dml"):
        ctx2 = _ctx({"effective_device": "dml", "threads": 24})
        ctx2.ocr = SimpleNamespace(describe=lambda eff=eff: {"effective_device": eff})
        ctx2.plan = SimpleNamespace(schedule="auto")
        assert ctx2._resolve_local_schedule() == "paged"
    # 无 ocr 属性（describe 未知）→ paged
    ctx3 = _ctx({"effective_device": "cpu", "threads": 24})
    ctx3.plan = SimpleNamespace(schedule="auto")
    assert ctx3._resolve_local_schedule() == "paged"


def test_local_schedule_eligibility():
    ctx = object.__new__(A._RunContext)
    ctx.plan = SimpleNamespace(steps=[_step()])
    assert ctx._local_schedule_step() is not None
    # 只有 ocr：没有 detect 可重叠 → 不启用排程
    ctx.plan = SimpleNamespace(steps=[_step(("ocr",))])
    assert ctx._local_schedule_step() is None
    # 非 local tool → 不启用
    ctx.plan = SimpleNamespace(steps=[_step(("mark", "ocr"), tool="llm")])
    assert ctx._local_schedule_step() is None
    # 多步骤 → 不启用（走原逐页循环）
    ctx.plan = SimpleNamespace(steps=[_step(), _step()])
    assert ctx._local_schedule_step() is None


def test_schedule_ids_include_auto_and_defaults():
    assert A.SCHEDULE_IDS == ("auto", "paged", "phased")
    assert "pipeline" not in A.SCHEDULE_IDS
    opts = A.RunOptionsIn()
    assert opts.schedule == "auto" and opts.overwrite == "fill" and opts.concurrency == 1


def test_run_plan_request_echo_schedule_only_when_explicit():
    base = {
        "project_id": "p",
        "files": [{"fid": "f1", "name": "p01.png"}],
        "steps": [_step()],
        "top_model": None,
        "target_language": None,
        "overwrite": "fill",
        "concurrency": 1,
    }
    default_echo = A.RunPlan(**base).request_echo()
    assert default_echo["options"] == {"overwrite": "fill", "concurrency": 1}
    assert "schedule" not in default_echo["options"]
    explicit = A.RunPlan(**base, schedule="phased").request_echo()
    assert explicit["options"] == {
        "overwrite": "fill",
        "concurrency": 1,
        "schedule": "phased",
    }
