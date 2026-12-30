"""R32 回滚准入纯函数单测：新鲜窗口 / 完成锚点 / 本地改动信号 / 服务端错误字段保留。"""

from __future__ import annotations

from moeflow_client.upload.rollback_gate import (
    DEFAULT_ROLLBACK_FRESH_WINDOW_MS,
    ENV_ROLLBACK_FRESH_WINDOW_MINUTES,
    ROLLBACK_FRESH_WINDOW_MINUTES,
    local_rollback_reasons,
    resolve_completion_anchor,
    resolve_fresh_window_ms,
    server_error_info,
)
from moeflow_client.upload.server import ServerError

API = "/local/v1"


def _journal(**patch):
    base = {
        "upid": "up_1",
        "pid": "p_1",
        "state": "succeeded",
        "server": {"session_id": "sess-1", "project_id": "srv-1"},
        "completed_at": 100_000,
        "updated_at": 100_000,
    }
    base.update(patch)
    return base


def _project(**patch):
    base = {"pid": "p_1", "mode": "mirrored", "sid": "srv-1", "dirty": 0, "updated_at": 100_000}
    base.update(patch)
    return base


def _signals(**patch):
    base = {
        "dirty_files": 0,
        "dirty_sources": 0,
        "dirty_translations": 0,
        "outbox_pending": 0,
        "outbox_after_upload": 0,
    }
    base.update(patch)
    return base


_UNSET = object()


def _reasons(
    journal=_UNSET, project=_UNSET, *, anchor=100_000, now=160_000, window=600_000, signals=None
):
    reasons, _details = local_rollback_reasons(
        _journal() if journal is _UNSET else journal,
        _project() if project is _UNSET else project,
        anchor_ms=anchor,
        now_ms=now,
        window_ms=window,
        signals=signals if signals is not None else _signals(),
    )
    return reasons


def test_fresh_window_default_is_ten_minutes_and_configurable(monkeypatch):
    monkeypatch.delenv(ENV_ROLLBACK_FRESH_WINDOW_MINUTES, raising=False)
    assert ROLLBACK_FRESH_WINDOW_MINUTES == 10
    assert DEFAULT_ROLLBACK_FRESH_WINDOW_MS == 600_000
    assert resolve_fresh_window_ms() == 600_000
    # 构造参数（秒/毫秒的测试注入）优先于环境变量
    assert resolve_fresh_window_ms(1_234) == 1_234
    assert resolve_fresh_window_ms(0) == 600_000
    # 环境变量：分钟，可为小数
    monkeypatch.setenv(ENV_ROLLBACK_FRESH_WINDOW_MINUTES, "0.5")
    assert resolve_fresh_window_ms() == 30_000
    monkeypatch.setenv(ENV_ROLLBACK_FRESH_WINDOW_MINUTES, "abc")
    assert resolve_fresh_window_ms() == 600_000
    monkeypatch.setenv(ENV_ROLLBACK_FRESH_WINDOW_MINUTES, "0")
    assert resolve_fresh_window_ms() == 600_000


def test_completion_anchor_prefers_persisted_and_legacy_falls_back_to_min():
    # 新日志：显式落盘的 completed_at 优先（dry-run 刷新 journal.updated_at 后也不漂移）
    assert resolve_completion_anchor(_journal(completed_at=123, updated_at=999))[0] == 123
    # 旧日志：无 completed_at → min(journal.updated_at, project.updated_at)
    legacy = _journal(completed_at=None, updated_at=500)
    assert resolve_completion_anchor(legacy, project_updated_at=400)[0] == 400
    assert resolve_completion_anchor(legacy, project_updated_at=900)[0] == 500
    # 失败/草稿不做锚点兜底
    assert resolve_completion_anchor(_journal(state="failed", completed_at=None, updated_at=500))[0] is None
    # 没有任何时间戳 → 未知
    assert resolve_completion_anchor(_journal(completed_at=None, updated_at=None))[0] is None


def test_reasons_clean_fresh_upload_is_allowed():
    assert _reasons() == []


def test_reasons_only_succeeded_state_can_rollback():
    assert "ROLLBACK_NOT_SUCCEEDED" in _reasons(journal=_journal(state="failed"))
    assert "ROLLBACK_NOT_SUCCEEDED" in _reasons(journal=_journal(state="running"))
    assert "ROLLBACK_NOT_SUCCEEDED" in _reasons(journal=_journal(state="draft"))
    assert "ROLLBACK_NOT_SUCCEEDED" in _reasons(journal=_journal(state="rolled_back"))
    # 未成功时不额外报「锚点未知」（状态原因已足够）
    assert "ROLLBACK_ANCHOR_UNKNOWN" not in _reasons(journal=_journal(state="failed", completed_at=None))


def test_reasons_window_expiry_at_ten_minutes():
    assert "ROLLBACK_WINDOW_EXPIRED" not in _reasons(now=100_000 + 600_000 - 1)
    assert "ROLLBACK_WINDOW_EXPIRED" in _reasons(now=100_000 + 600_000)
    assert "ROLLBACK_WINDOW_EXPIRED" in _reasons(now=100_000 + 600_001)


def test_reasons_local_edits_and_pending_sync():
    assert "LOCAL_MODIFIED" in _reasons(project=_project(dirty=1))
    assert "LOCAL_MODIFIED" in _reasons(signals=_signals(dirty_files=1))
    assert "LOCAL_MODIFIED" in _reasons(signals=_signals(dirty_sources=2))
    assert "LOCAL_MODIFIED" in _reasons(signals=_signals(dirty_translations=1))
    assert "LOCAL_SYNC_PENDING" in _reasons(signals=_signals(outbox_pending=1))
    assert "LOCAL_CHANGED_AFTER_UPLOAD" in _reasons(signals=_signals(outbox_after_upload=1))


def test_reasons_binding_state_and_anchor():
    assert "UPLOAD_NOT_BOUND" in _reasons(journal=_journal(server={"project_id": None}))
    assert "PROJECT_NOT_MIRRORED" in _reasons(project=_project(mode="local_only"))
    assert "PROJECT_NOT_MIRRORED" in _reasons(project=_project(sid="srv-other"))
    assert "PROJECT_MISSING" in _reasons(project=None)
    assert "ROLLBACK_ANCHOR_UNKNOWN" in _reasons(anchor=None, now=100_000)


def test_server_error_info_preserves_status_code_message_blockers_hint():
    exc = ServerError(
        409,
        10305,
        "该项目不能撤销导入",
        body={
            "error": "ImportRollbackBlockedError",
            "code": 10305,
            "message": "该项目不能撤销导入",
            "blockers": [{"code": "EXPORT_IN_FLIGHT", "detail": "有导出任务"}],
            "hint": "如需移除，请先完结项目",
        },
    )
    info = server_error_info(exc)
    assert info["status"] == 409
    assert info["code"] == 10305
    assert info["message"] == "该项目不能撤销导入"
    assert info["blockers"] == [{"code": "EXPORT_IN_FLIGHT", "detail": "有导出任务"}]
    assert info["hint"] == "如需移除，请先完结项目"
    assert info["error"] == "ImportRollbackBlockedError"
