# -*- coding: utf-8 -*-
"""自动化产物上行限速器（task-292）—— 只在「非手动」的批量产物回写线上时使用。

## 为什么（用户 02:17）

自动化流程（批量翻译 / OCR / 字体识别 / 框选 apply / ebook 导入 / 合并·繁简…）一次会产出成百上千条
译文/原文/框；如果逐条无上限地打到线上（或一次风暴式批量 POST），会话容易被打爆 / 触发线上限流。
手动单条编辑另有 task-291 的即时同步链路（`upload/manual_sync.py`）——**不经过本模块，保持即时**。
本模块只给「自动化产物」用：

* **串行（并发 ≤ 1）**：全进程唯一的后台 worker 线程一次只发一个任务；
* **令牌桶 + 最小间隔**：2026-12-27 23:0x 用户「限速不要这么保守。放开一些」→ 默认每分钟 600 条（≈ 10 条/秒）且相邻两条至少间隔 100ms（原 120/300）；
  可用配置项/环境变量覆盖（见 `ThrottleConfig`）；
* **失败退避**：任务抛出 `retryable` 错误（如 429/5xx/超时）按指数退避重排（重试），
  终态失败进入 `failed` 列表可 `retry()` 重推；默认每条最多 3 次尝试；
* **状态可查**：`status()` 给出 queued / inflight / done / failed / 最近错误 / 当前限速参数 / 下一步可发时间，
  前端「在线项目」页与本地 API `GET /local/v1/online/throttle` 直接显示；
* **可注入时钟**：`clock`（秒）/ `sleep` 可替换，单测用 fake clock 验证计时而不真睡。

## 配置（优先级：显式参数 > 环境变量 > config.toml `[upload_throttle]` > 默认值）

* ``AUTOMATION_UPLOAD_RATE_PER_MINUTE``：每分钟最多多少个请求（默认 120；0 = 只按最小间隔，不另限）
* ``AUTOMATION_UPLOAD_MIN_INTERVAL_MS``：相邻两个请求的最小间隔毫秒（默认 300）
* ``AUTOMATION_UPLOAD_BATCH_SIZE``：同批最多多少个任务共用一次放行（默认 1 = 逐条；>1 时每 N 条只等一次间隔）
* ``AUTOMATION_UPLOAD_MAX_ATTEMPTS``：失败最多重试次数（默认 3；含首次）
* ``AUTOMATION_UPLOAD_BACKOFF_MS``：首次重试退避毫秒（默认 2000；指数 ×2）

config.toml 段名 ``[upload_throttle]``（同样键名：``rate_per_minute`` / ``min_interval_ms`` /
``batch_size`` / ``max_attempts`` / ``backoff_ms``），放在 ``<data_dir>/config.toml`` 即可。
"""

from __future__ import annotations

import logging
import os
import threading
import time
import tomllib
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

__all__ = [
    "ThrottleConfig",
    "ThrottleTask",
    "AutomationThrottle",
    "get_automation_throttle",
    "configure_automation_throttle",
    "reset_throttle_for_tests",
    "load_throttle_config",
    "throttle_env_overrides",
]

logger = logging.getLogger("moeflow_client.upload.throttle")

ENV_RATE_PER_MINUTE = "AUTOMATION_UPLOAD_RATE_PER_MINUTE"
ENV_MIN_INTERVAL_MS = "AUTOMATION_UPLOAD_MIN_INTERVAL_MS"
ENV_BATCH_SIZE = "AUTOMATION_UPLOAD_BATCH_SIZE"
ENV_MAX_ATTEMPTS = "AUTOMATION_UPLOAD_MAX_ATTEMPTS"
ENV_BACKOFF_MS = "AUTOMATION_UPLOAD_BACKOFF_MS"
THROTTLE_SECTION = "upload_throttle"

#: 默认保守值：每秒 2 条 + 相邻至少 300ms → 约 200 条/分钟封顶、稳定不打爆线上
DEFAULT_RATE_PER_MINUTE = 600.0
DEFAULT_MIN_INTERVAL_MS = 100.0
DEFAULT_BATCH_SIZE = 1
DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_BACKOFF_MS = 2000.0
#: 已完成历史保留条数
KEEP_DONE = 500


def _env_number(name: str) -> float | None:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return float(str(raw).strip())
    except ValueError:
        logger.warning("忽略非法环境变量 %s=%r（应为数字）", name, raw)
        return None


@dataclass(frozen=True)
class ThrottleConfig:
    """限速参数（纯数据；数值越大越宽松，越小越保守）。"""

    rate_per_minute: float = DEFAULT_RATE_PER_MINUTE
    min_interval_ms: float = DEFAULT_MIN_INTERVAL_MS
    batch_size: int = DEFAULT_BATCH_SIZE
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    backoff_ms: float = DEFAULT_BACKOFF_MS

    def normalized(self) -> "ThrottleConfig":
        return ThrottleConfig(
            rate_per_minute=max(0.0, float(self.rate_per_minute)),
            min_interval_ms=max(0.0, float(self.min_interval_ms)),
            batch_size=max(1, int(self.batch_size)),
            max_attempts=max(1, int(self.max_attempts)),
            backoff_ms=max(0.0, float(self.backoff_ms)),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "rate_per_minute": float(self.rate_per_minute),
            "min_interval_ms": float(self.min_interval_ms),
            "batch_size": int(self.batch_size),
            "max_attempts": int(self.max_attempts),
            "backoff_ms": float(self.backoff_ms),
        }

    @property
    def capacity(self) -> float:
        """令牌桶容量（= 1 分钟可发数；0 表示不按速率限、只看最小间隔）。"""
        return max(0.0, float(self.rate_per_minute))


def throttle_env_overrides() -> dict[str, Any]:
    """从环境变量读取的覆盖项（键与 ThrottleConfig 字段同名）。"""
    out: dict[str, Any] = {}
    rate = _env_number(ENV_RATE_PER_MINUTE)
    if rate is not None:
        out["rate_per_minute"] = rate
    interval = _env_number(ENV_MIN_INTERVAL_MS)
    if interval is not None:
        out["min_interval_ms"] = interval
    batch = _env_number(ENV_BATCH_SIZE)
    if batch is not None:
        out["batch_size"] = int(batch)
    attempts = _env_number(ENV_MAX_ATTEMPTS)
    if attempts is not None:
        out["max_attempts"] = int(attempts)
    backoff = _env_number(ENV_BACKOFF_MS)
    if backoff is not None:
        out["backoff_ms"] = backoff
    return out


def load_throttle_config(data_dir: str | Path | None = None) -> ThrottleConfig:
    """默认值 ← config.toml [upload_throttle] ← 环境变量；返回规范化配置。"""
    values: dict[str, Any] = {}
    if data_dir is not None:
        path = Path(data_dir) / "config.toml"
        try:
            if path.is_file():
                with path.open("rb") as fh:
                    document = tomllib.load(fh)
                section = document.get(THROTTLE_SECTION) or {}
                if isinstance(section, dict):
                    for key in ("rate_per_minute", "min_interval_ms", "batch_size", "max_attempts", "backoff_ms"):
                        if key in section and section[key] is not None:
                            values[key] = section[key]
        except (OSError, tomllib.TOMLDecodeError, ValueError, TypeError) as exc:  # noqa: BLE001 - 坏配置不阻断启动
            logger.warning("读取 %s 的 [%s] 失败，使用默认限速: %s", path, THROTTLE_SECTION, exc)
    values.update(throttle_env_overrides())
    try:
        return ThrottleConfig(**values).normalized()
    except (TypeError, ValueError):
        return ThrottleConfig().normalized()


class ThrottleTask:
    """一个排队中的自动化写任务；``fn()`` 返回值透传给 ``await`` 方（同步阻塞等待者可 ``future`` 等待）。"""

    __slots__ = (
        "id", "kind", "label", "fn", "state", "attempts", "max_attempts",
        "enqueued_at", "started_at", "finished_at", "next_attempt_at", "last_error",
        "result", "retryable", "__weakref__",
    )

    def __init__(self, task_id: int, kind: str, label: str, fn: Callable[[], Any], max_attempts: int,
                 enqueued_at: float):
        self.id = task_id
        self.kind = kind
        self.label = label
        self.fn = fn
        self.state = "queued"  # queued | inflight | done | failed
        self.attempts = 0
        self.max_attempts = max(1, int(max_attempts))
        self.enqueued_at = enqueued_at
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.next_attempt_at: float | None = None
        self.last_error: str | None = None
        self.result: Any = None
        self.retryable = True

    def as_dict(self, now: float | None = None) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "state": self.state,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "enqueued_at": self.enqueued_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "next_attempt_at": self.next_attempt_at,
            "last_error": self.last_error,
        }


class AutomationThrottle:
    """自动化产物限速队列（进程内单例；所有调用方共享同一个令牌桶与串行 worker）。"""

    def __init__(
        self,
        config: ThrottleConfig | None = None,
        *,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        auto_start: bool = True,
    ):
        self._config = (config or ThrottleConfig()).normalized()
        self._clock = clock or time.time
        self._sleep = sleep or time.sleep
        self._cond = threading.Condition(threading.RLock())
        self._queue: deque[ThrottleTask] = deque()  # 排队中（按入队顺序；重试任务重新插入）
        self._delayed: list[ThrottleTask] = []  # 等待退避到期
        self._inflight: ThrottleTask | None = None
        self._done: deque[ThrottleTask] = deque(maxlen=KEEP_DONE)
        self._failed: list[ThrottleTask] = []
        self._next_id = 0
        self._tokens: float = self._config.capacity
        self._last_refill: float = float(self._clock())
        self._last_sent: float | None = None
        self._sent_count = 0
        self._thread: threading.Thread | None = None
        self._stop = False
        self._auto_start = bool(auto_start)
        self._stopping_mode = False
        self._pump_started = False

    # ------------------------------------------------------------------
    # 配置 / 状态
    # ------------------------------------------------------------------
    @property
    def config(self) -> ThrottleConfig:
        return self._config

    def configure(self, config: ThrottleConfig) -> None:
        with self._cond:
            self._config = config.normalized()
            self._tokens = min(self._tokens, self._config.capacity) if self._config.capacity > 0 else 0.0
            self._cond.notify_all()

    def now(self) -> float:
        return float(self._clock())

    def _refill(self, now: float) -> None:
        cap = self._config.capacity
        if cap <= 0:
            return
        elapsed = max(0.0, now - self._last_refill)
        self._tokens = min(cap, self._tokens + elapsed * (cap / 60.0))
        self._last_refill = now

    def _wait_seconds(self, now: float) -> float:
        """到下一个任务最早可放行还要等多久（秒；0 = 现在就能发）。"""
        cfg = self._config
        wait = 0.0
        if self._last_sent is not None:
            min_interval = cfg.min_interval_ms / 1000.0
            since = now - self._last_sent
            if since < min_interval:
                wait = max(wait, min_interval - since)
        if cfg.capacity > 0:
            self._refill(now)
            if self._tokens < 1.0:
                wait = max(wait, (1.0 - self._tokens) * 60.0 / cfg.capacity)
        return wait

    def _consume(self, now: float) -> None:
        """放行一个任务：扣令牌 + 记最小间隔位点。"""
        cfg = self._config
        if cfg.capacity > 0:
            self._refill(now)
            self._tokens -= 1.0
        # batch_size>1 时：每 N 条才更新一次最小间隔位点（同一批连发不等待）
        self._sent_count += 1
        if cfg.batch_size <= 1 or self._sent_count % cfg.batch_size == 0:
            self._last_sent = now

    def _next_allowed_at(self, now: float) -> float:
        """下次可放行的绝对时刻（基于上次放行时刻 + 令牌足够时刻，**不依赖轮询当前时刻**）。"""
        cfg = self._config
        allowed = now
        if self._last_sent is not None:
            interval_at = self._last_sent + cfg.min_interval_ms / 1000.0
            if interval_at > allowed:
                allowed = interval_at
        cap = cfg.capacity
        if cap > 0:
            # 令牌：上次放行后需补满 1 个令牌（(1 - tokens)/rate），按上次放行时刻推进；
            # 用实时令牌加 elapsed 补齐，避免中途多次 refill 造成误差。
            if self._last_sent is not None:
                rate = cap / 60.0
                deficit = max(0.0, 1.0 - min(cap, self._tokens + max(0.0, now - self._last_refill) * rate))
                token_at = now + deficit / rate
            else:
                token_at = allowed
            if token_at > allowed:
                allowed = token_at
        return allowed

    # ------------------------------------------------------------------
    # 入队
    # ------------------------------------------------------------------
    def submit(self, fn: Callable[[], Any], *, kind: str = "automation", label: str = "") -> ThrottleTask:
        """把一个自动化写任务排进限速队列（非阻塞，立即返回任务句柄）。"""
        with self._cond:
            self._next_id += 1
            task = ThrottleTask(self._next_id, kind, label or f"{kind}-{self._next_id}", fn,
                                self._config.max_attempts, float(self._clock()))
            self._queue.append(task)
            # auto_start=False（测试/手动 clock）默认不拉线程；外部可先调 _ensure_worker_pump() 再 submit。
            if self._auto_start or self._pump_started:
                self._ensure_worker()
            self._cond.notify_all()
            return task

    def _ensure_worker(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        if not self._auto_start and not self._pump_started:
            # 手动 pump 模式（单测 fake clock）：不起后台线程
            return
        self._pump_started = True
        self._stop = False
        self._stopping_mode = False
        self._thread = threading.Thread(target=self._loop, name="moeflow-automation-throttle", daemon=True)
        self._thread.start()

    def _ensure_worker_pump(self) -> None:
        """手动 pump 模式（auto_start=False）下，测试用 ``_ensure_worker()`` 等价地跑线程 pump。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._pump_started = True
        self._stop = False
        self._stopping_mode = False
        self._thread = threading.Thread(target=self._loop, name="moeflow-automation-throttle-pump", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        if not self._auto_start and not self._pump_started:
            return
        while True:
            task: ThrottleTask | None = None
            with self._cond:
                while not self._stop:
                    now = float(self._clock())
                    # 1) 退避到期的重试任务 → 回到队尾重新排队
                    if self._delayed:
                        due = [t for t in self._delayed if (t.next_attempt_at or 0.0) <= now]
                        if due:
                            for t in due:
                                self._delayed.remove(t)
                                t.next_attempt_at = None
                                self._queue.append(t)
                    if self._queue:
                        allowed_at = self._next_allowed_at(now)
                        if allowed_at <= now + 1e-9:
                            task = self._queue.popleft()
                            self._inflight = task
                            task.state = "inflight"
                            task.attempts += 1
                            task.started_at = now
                            self._consume(now)
                            break
                        # 绝对时刻等待（不依赖轮询）：到点必唤醒；delayed 更早到期也缩短
                        deadline = max(allowed_at, now + 0.002)  # 真实时钟下给 2ms 提前量，防边界抖动
                        if self._delayed:
                            next_due = min((t.next_attempt_at or 0.0) for t in self._delayed)
                            deadline = min(deadline, next_due)
                        timeout = max(0.005, min(1.0, deadline - now))
                        self._cond.wait(timeout=timeout)
                    elif self._delayed:
                        next_due = min((t.next_attempt_at or 0.0) for t in self._delayed)
                        timeout = max(0.005, min(1.0, next_due - now))
                        self._cond.wait(timeout=timeout)
                    else:
                        if self._stopping_mode:
                            return
                        self._cond.wait(timeout=0.5)
                if task is None:
                    return
            # 在锁外执行任务（不阻塞 submit / status）
            ok = False
            error: BaseException | None = None
            try:
                task.result = task.fn()
                ok = True
            except BaseException as exc:  # noqa: BLE001 - 任务错误记录到任务上，不让 worker 退出
                error = exc
            self._finish(task, ok=ok, error=error)

    def _is_retryable(self, exc: BaseException) -> bool:
        # 可重试：网络/超时/429/5xx；4xx 业务拒绝（权限/校验）不重试
        status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
        if isinstance(status, int):
            return status == 429 or status >= 500 or status == 0
        return bool(getattr(exc, "retryable", True))

    def _finish(self, task: ThrottleTask, *, ok: bool, error: BaseException | None) -> None:
        with self._cond:
            now = float(self._clock())
            self._inflight = None
            if ok:
                task.state = "done"
                task.finished_at = now
                task.last_error = None
                self._done.append(task)
                self._cond.notify_all()
                return
            task.last_error = f"{type(error).__name__}: {error}"[:500] if error is not None else "failed"
            retryable = self._is_retryable(error) if error is not None else False
            if retryable and task.attempts < task.max_attempts:
                # 指数退避：base * 2^(attempts-1)（第 1 次失败后 base，第 2 次后 2×base…）
                delay = (self._config.backoff_ms / 1000.0) * (2 ** max(0, task.attempts - 1))
                task.state = "queued"
                task.next_attempt_at = now + delay
                self._delayed.append(task)
            else:
                task.state = "failed"
                task.finished_at = now
                self._failed.append(task)
                if len(self._failed) > KEEP_DONE:
                    self._failed = self._failed[-KEEP_DONE:]
            self._cond.notify_all()

    # ------------------------------------------------------------------
    # 重试 / 等待 / 关停
    # ------------------------------------------------------------------
    def retry(self, task_id: int | None = None) -> int:
        """把 failed 任务重新放回队列（task_id=None → 全部）；返回重新入队数量。"""
        count = 0
        with self._cond:
            for task in list(self._failed):
                if task_id is None or task.id == task_id:
                    self._failed.remove(task)
                    task.state = "queued"
                    task.next_attempt_at = None
                    task.last_error = None
                    self._queue.append(task)
                    count += 1
            if count and self._thread is not None and not self._thread.is_alive():
                # 手动 pump 模式不自动起线程；自动模式重启
                self._ensure_worker()
            self._cond.notify_all()
        return count

    def clear_failed(self) -> None:
        with self._cond:
            self._failed.clear()

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """等待队列、重试、执行中都清空（测试/同步调用方用；默认不阻塞 UI）。"""
        deadline = self._clock() + timeout if timeout is not None else None
        with self._cond:
            while self._queue or self._delayed or self._inflight is not None:
                if deadline is not None and self._clock() >= deadline:
                    return False
                self._cond.wait(timeout=0.01)
            return True

    def drain_once(self) -> bool:
        """同步放行一个到期任务（单测 fake clock 用；不会 sleep）。返回是否执行了任务。"""
        task: ThrottleTask | None = None
        with self._cond:
            now = float(self._clock())
            if self._delayed:
                for t in [t for t in self._delayed if (t.next_attempt_at or 0.0) <= now]:
                    self._delayed.remove(t)
                    t.next_attempt_at = None
                    self._queue.append(t)
            if not self._queue or self._wait_seconds(now) > 1e-9:
                return False
            task = self._queue.popleft()
            self._inflight = task
            task.state = "inflight"
            task.attempts += 1
            task.started_at = now
            self._consume(now)
        ok = False
        error: BaseException | None = None
        try:
            task.result = task.fn()
            ok = True
        except BaseException as exc:  # noqa: BLE001
            error = exc
        self._finish(task, ok=ok, error=error)
        return True

    def stop(self, timeout: float = 2.0) -> None:
        self._stop = True
        self._stopping_mode = True
        with self._cond:
            self._cond.notify_all()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    # ------------------------------------------------------------------
    # 状态（GET /local/v1/online/throttle 直接返回）
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._cond:
            now = float(self._clock())
            if self._config.capacity > 0:
                self._refill(now)
            queued = sorted(list(self._queue) + list(self._delayed), key=lambda t: t.id)
            wait = self._wait_seconds(now) if queued else 0.0
            return {
                "config": self._config.as_dict(),
                "state": "inflight" if self._inflight is not None else ("queued" if queued else "idle"),
                "queued": len(queued),
                "inflight": len([self._inflight] if self._inflight is not None else []),
                "done": len(self._done),
                "failed": len(self._failed),
                "tokens": round(self._tokens, 3),
                "next_send_in_ms": int(round(max(0.0, wait) * 1000)),
                "queue": [t.as_dict(now) for t in queued[:50]],
                "inflight_task": self._inflight.as_dict(now) if self._inflight is not None else None,
                "failed_tasks": [t.as_dict(now) for t in self._failed[-50:]],
                "recent_done": [t.as_dict(now) for t in list(self._done)[-20:]],
            }


# ---------------------------------------------------------------------------
# 进程级单例
# ---------------------------------------------------------------------------
_singleton_lock = threading.Lock()
_singleton: AutomationThrottle | None = None


def get_automation_throttle() -> AutomationThrottle:
    """全进程共享的自动化限速器（懒创建；配置在创建时从环境变量读取）。"""
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = AutomationThrottle(load_throttle_config())
        return _singleton


def configure_automation_throttle(config: ThrottleConfig | None = None, *, data_dir: str | Path | None = None) -> AutomationThrottle:
    """在 app 启动时按 data_dir 的 config.toml + 环境变量重新配置单例（不丢已有队列）。"""
    global _singleton
    with _singleton_lock:
        resolved = config or load_throttle_config(data_dir)
        if _singleton is None:
            _singleton = AutomationThrottle(resolved)
        else:
            _singleton.configure(resolved)
        return _singleton


def reset_throttle_for_tests() -> None:
    """测试用：停掉并清空单例（下次 get 会按当前环境变量重建）。"""
    global _singleton
    with _singleton_lock:
        old = _singleton
        _singleton = None
    if old is not None:
        try:
            old.stop(timeout=1.0)
        except Exception:  # noqa: BLE001 - 清理失败不影响测试
            pass
