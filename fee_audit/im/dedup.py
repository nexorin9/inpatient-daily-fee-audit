"""IM 回调事件幂等去重：同一 ``event_id`` 只处理一次，重复投递回放首次结果。

去重结果持久化在状态库的独立表 ``im_event_dedup``（按 ``(namespace, event_id)`` 主键），
不修改 ``fee_audit.state.store`` 的六类业务表与迁移版本 —— 飞书（任务 40）、企微自建应用
（任务 41）与群回复指令（任务 42）各用各的命名空间，互不串号。

并发语义（单机常驻进程 + 可能出现回调重投）：

* ``claim`` 用 ``INSERT OR IGNORE`` 抢占事件；抢到者执行处理并 ``remember`` 首次结果；
* 未抢到且状态为 ``done`` → 直接回放首次结果（``replayed=True``），不再推进状态、不再写回；
* 未抢到且状态为 ``in_flight`` → 返回「处理中」结果（不重复执行）；
* 处理抛异常 → ``release`` 释放占位，允许投递方重试（写回幂等键仍兜底不产生第二张单）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any, Callable, Mapping

from ..state.store import utc_now

EVENT_DEDUP_TABLE = "im_event_dedup"

STATUS_IN_FLIGHT = "in_flight"
STATUS_DONE = "done"

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {EVENT_DEDUP_TABLE} (
    namespace TEXT NOT NULL,
    event_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'in_flight',
    result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (namespace, event_id)
)
"""


class EventDeduper:
    """回调事件幂等器；``conn=None`` 时退化为进程内字典（单测/临时场景）。"""

    def __init__(self, conn: sqlite3.Connection | None = None, *, namespace: str = "feishu") -> None:
        if not isinstance(namespace, str) or not namespace.strip():
            raise ValueError("去重命名空间不能为空")
        self.conn = conn
        self.namespace = namespace.strip()
        self._mem: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        if conn is not None:
            self._ensure_table()

    # -- 存储层 -------------------------------------------------------------

    def _ensure_table(self) -> None:
        assert self.conn is not None
        with self.conn:
            self.conn.execute(_SCHEMA)

    def _mem_get(self, event_id: str) -> dict[str, Any] | None:
        item = self._mem.get(event_id)
        return dict(item) if item is not None else None

    def claim(self, event_id: str) -> bool:
        """抢占事件处理权；已存在（处理中或已完成）返回 False。"""
        event_id = str(event_id)
        if self.conn is None:
            with self._lock:
                if event_id in self._mem:
                    return False
                now = utc_now()
                self._mem[event_id] = {
                    "status": STATUS_IN_FLIGHT,
                    "result": None,
                    "created_at": now,
                    "updated_at": now,
                }
                return True
        now = utc_now()
        with self.conn:
            cur = self.conn.execute(
                f"INSERT OR IGNORE INTO {EVENT_DEDUP_TABLE}"
                "(namespace, event_id, status, result_json, created_at, updated_at) "
                "VALUES (?, ?, ?, NULL, ?, ?)",
                (self.namespace, event_id, STATUS_IN_FLIGHT, now, now),
            )
        return cur.rowcount == 1

    def get(self, event_id: str) -> dict[str, Any] | None:
        """读取记录：``{"status", "result", "created_at", "updated_at"}``。"""
        event_id = str(event_id)
        if self.conn is None:
            with self._lock:
                return self._mem_get(event_id)
        row = self.conn.execute(
            f"SELECT status, result_json, created_at, updated_at FROM {EVENT_DEDUP_TABLE} "
            "WHERE namespace = ? AND event_id = ?",
            (self.namespace, event_id),
        ).fetchone()
        if row is None:
            return None
        raw = row["result_json"] if isinstance(row, sqlite3.Row) else row[1]
        status = row["status"] if isinstance(row, sqlite3.Row) else row[0]
        try:
            result = json.loads(raw) if raw else None
        except ValueError:
            result = None
        return {
            "status": status,
            "result": result,
            "created_at": row["created_at"] if isinstance(row, sqlite3.Row) else row[2],
            "updated_at": row["updated_at"] if isinstance(row, sqlite3.Row) else row[3],
        }

    def remember(self, event_id: str, result: Mapping[str, Any]) -> None:
        """记录首次处理结果（JSON 序列化后落库）。"""
        event_id = str(event_id)
        payload = json.dumps(dict(result), ensure_ascii=False, sort_keys=True, default=str)
        now = utc_now()
        if self.conn is None:
            with self._lock:
                self._mem[event_id] = {
                    "status": STATUS_DONE,
                    "result": json.loads(payload),
                    "created_at": (self._mem.get(event_id) or {}).get("created_at", now),
                    "updated_at": now,
                }
            return
        with self.conn:
            self.conn.execute(
                f"UPDATE {EVENT_DEDUP_TABLE} SET status = ?, result_json = ?, updated_at = ? "
                "WHERE namespace = ? AND event_id = ?",
                (STATUS_DONE, payload, now, self.namespace, event_id),
            )

    def release(self, event_id: str) -> None:
        """释放未完成的占位（仅释放 ``in_flight``，不动已完成结果）。"""
        event_id = str(event_id)
        if self.conn is None:
            with self._lock:
                item = self._mem.get(event_id)
                if item is not None and item.get("status") == STATUS_IN_FLIGHT:
                    self._mem.pop(event_id, None)
            return
        with self.conn:
            self.conn.execute(
                f"DELETE FROM {EVENT_DEDUP_TABLE} "
                "WHERE namespace = ? AND event_id = ? AND status = ?",
                (self.namespace, event_id, STATUS_IN_FLIGHT),
            )

    def delete(self, event_id: str) -> None:
        """删除事件记录（运维/测试清理用，不用于重放）。"""
        event_id = str(event_id)
        if self.conn is None:
            with self._lock:
                self._mem.pop(event_id, None)
            return
        with self.conn:
            self.conn.execute(
                f"DELETE FROM {EVENT_DEDUP_TABLE} WHERE namespace = ? AND event_id = ?",
                (self.namespace, event_id),
            )

    # -- 执行入口 -----------------------------------------------------------

    def run_once(self, event_id: str, handler: Callable[[], Mapping[str, Any]]) -> tuple[dict[str, Any], bool]:
        """执行或回放：返回 ``(结果, 是否重复投递)``。"""
        event_id = str(event_id)
        if not self.claim(event_id):
            existing = self.get(event_id) or {}
            if existing.get("status") == STATUS_DONE and isinstance(existing.get("result"), dict):
                return dict(existing["result"]), True
            return (
                {
                    "ok": False,
                    "outcome": "in_progress",
                    "replayed": True,
                    "event_replayed": True,
                    "error_code": "EVENT_IN_FLIGHT",
                    "message": "同一事件正在处理中（并发重复投递），本次不重复执行",
                },
                True,
            )
        try:
            result = handler()
        except BaseException:
            self.release(event_id)
            raise
        self.remember(event_id, result)
        return dict(result), False


__all__ = [
    "EVENT_DEDUP_TABLE",
    "STATUS_DONE",
    "STATUS_IN_FLIGHT",
    "EventDeduper",
]
