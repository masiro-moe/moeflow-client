"""上传会话日志（`projects/<pid>/upload_journal.json`）—— 断点续传的唯一真相。

为什么**不是**一张新的 SQLite 表：P0 验收把 `PRAGMA user_version == 1` 写成了断言，
而"上传进度"是**派生物**（`离线工作区与上传同步.md` §1.1 的第三类），丢了最多重传，
不该进版本化 schema。所以放 JSON：人能直接看懂、原子替换即落盘、坏文件可直接删。

结构（version 1）::

    {
      "version": 1,
      "upid": "up_01H…",              # 客户端生成的一次性幂等键（ULID）
      "pid": "p_01H…",                # 本地项目
      "state": "draft|running|failed|succeeded|rolled_back",
      "stage": "session|files|chapters|sources|translations|fonts|seal|finish",
      "dest": {...},                   # 目标团队/项目集/名字/语言
      "server": {"session_id":…, "project_id":…, "sealed": false},
      "files": {"f_…": {"name":"001.png","state":"done","server_fid":"…"}},
      "file_order": ["f_…", ...],      # 页序（本地权威）
      "chapters": {"default": {...}},
      "sources": {"f_…": {"state":"done","count":3}},
      "translations": {"f_…": {"zh-CN": {...}}},
      "fonts": {"state":"pending|done|failed", "error": null,
                "fonts": {"fi_…": {"state":"done","server_id":"…"}},
                "pairs": {"g-otfantiquestd": {"state":"done","server_id":"…"}},
                "schemes": {"fs_…": {"state":"done","server_id":"…"}},
                "typeset": {"zh-CN": {"state":"done","count":2}},
                "attach": {"state":"done","count":2}},
      "progress": {...}, "precheck": {...}, "last_error": null,
      "rollback": null, "attempts": 0, "created_at":…, "updated_at":…,
      "completed_at": null,           # R32：上传成功时刻（回滚新鲜窗口的锚点）
    }

三种 item 状态对应 §3.4 的恢复动作：

* `done`    → 跳过（**这就是"不重复上传"的依据**）
* `pending` / `failed` → 重做（服务端按自然键幂等：同名图片覆盖、译文 upsert）
* `running` → 上次进程死在半路，**先 probe 再决定**（服务器到底成没成不知道）
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

__all__ = [
    "JOURNAL_VERSION",
    "STATE_DRAFT",
    "STATE_FAILED",
    "STATE_ROLLED_BACK",
    "STATE_RUNNING",
    "STATE_SUCCEEDED",
    "STATE_PAUSED",
    "JournalStore",
    "new_journal",
    "PROJECTS_DIR_NAME",
]

JOURNAL_VERSION = 1
PROJECTS_DIR_NAME = "projects"
JOURNAL_FILE_NAME = "upload_journal.json"

STATE_DRAFT = "draft"
STATE_RUNNING = "running"
STATE_PAUSED = "paused"
STATE_FAILED = "failed"
STATE_SUCCEEDED = "succeeded"
STATE_ROLLED_BACK = "rolled_back"

ACTIVE_STATES = frozenset({STATE_DRAFT, STATE_PAUSED, STATE_FAILED})


def new_journal(*, upid: str, pid: str, dest: dict[str, Any], now_ms: int) -> dict[str, Any]:
    return {
        "version": JOURNAL_VERSION,
        "upid": upid,
        "pid": pid,
        "state": STATE_DRAFT,
        "stage": "draft",
        "dest": dict(dest),
        "server": {"session_id": None, "project_id": None, "sealed": False},
        "files": {},
        "file_order": [],
        "chapters": {},
        "sources": {},
        "translations": {},
        # task-286：字体同步（旧日志没有这个键 → 编排器按空块补齐，向后兼容）
        "fonts": {"state": "pending", "error": None},
        "progress": {},
        "precheck": {},
        "rollback": None,
        "last_error": None,
        "attempts": 0,
        # R32：上传成功时刻（毫秒）；成功后第一次回滚准入检查惰性回填并持久化。
        # 旧日志没有该字段 → 回滚准入按 min(journal.updated_at, project.updated_at) 兜底。
        "completed_at": None,
        "created_at": now_ms,
        "updated_at": now_ms,
    }


class JournalStore:
    """一个项目一份日志；原子写（tmp + `os.replace`），扫描按 upid 查找。

    ⚠ Windows 上 `os.replace` 在**目标文件正被别的线程读**时会报 WinError 5
    （Python 的 `open()` 不带 FILE_SHARE_DELETE）。API 轮询进度 = 读，后台线程 =
    写，两者必然并发 —— 所以这里所有文件操作都串进同一把锁，并对 `replace` 做
    有限重试（防杀软/索引器短暂占用）。
    """

    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self._lock = threading.RLock()

    @property
    def projects_dir(self) -> Path:
        return self.data_dir / PROJECTS_DIR_NAME

    def path(self, pid: str) -> Path:
        return self.projects_dir / pid / JOURNAL_FILE_NAME

    def load(self, pid: str) -> dict[str, Any] | None:
        with self._lock:
            return self._load_path(self.path(pid))

    @staticmethod
    def _load_path(path: Path) -> dict[str, Any] | None:
        try:
            raw = path.read_text(encoding="utf-8")
        except (FileNotFoundError, PermissionError):
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            # 日志坏 = 当作没有（最多重传：服务端按自然键幂等，见模块 docstring）
            return None
        if not isinstance(data, dict) or data.get("version") != JOURNAL_VERSION:
            return None
        return data

    def save(self, journal: dict[str, Any], *, now_ms: int) -> None:
        journal["updated_at"] = now_ms
        path = self.path(str(journal["pid"]))
        payload = json.dumps(journal, ensure_ascii=False, indent=2)
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(payload, encoding="utf-8")
            last_error: OSError | None = None
            for attempt in range(20):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError as exc:  # pragma: no cover - Windows 文件占用
                    last_error = exc
                    time.sleep(0.005 * (attempt + 1))
            assert last_error is not None
            raise last_error

    def delete(self, pid: str) -> None:
        with self._lock:
            self.path(pid).unlink(missing_ok=True)

    def find_by_upid(self, upid: str) -> dict[str, Any] | None:
        with self._lock:
            if not self.projects_dir.is_dir():
                return None
            for path in sorted(self.projects_dir.glob(f"*/{JOURNAL_FILE_NAME}")):
                data = self._load_path(path)
                if data is not None and data.get("upid") == upid:
                    return data
            return None

    def list_all(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self.projects_dir.is_dir():
                return []
            found: list[dict[str, Any]] = []
            for path in sorted(self.projects_dir.glob(f"*/{JOURNAL_FILE_NAME}")):
                data = self._load_path(path)
                if data is not None:
                    found.append(data)
            return found


def save_hook(store: JournalStore, now_fn: Callable[[], int]) -> Callable[[dict[str, Any]], None]:
    """给编排器用的保存回调（每次 save 都打时间戳）。"""

    def _save(journal: dict[str, Any]) -> None:
        store.save(journal, now_ms=now_fn())

    return _save
