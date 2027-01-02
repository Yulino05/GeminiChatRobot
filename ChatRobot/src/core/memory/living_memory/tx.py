"""活体记忆子仓库共享事务上下文与私域会话校验工具。"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

from core.identifiers import SessionId, normalize_session_id
from core.memory.database import SQLiteDatabase
from core.memory.living_memory.models import is_writable_private_session

logger = logging.getLogger("core.memory.living_memory_store")


class LivingMemoryTxContext:
    """供五个子仓库共享的 SQLite 连接、可重入锁与 `BEGIN IMMEDIATE` 事务上下文。"""

    def __init__(self, db: SQLiteDatabase) -> None:
        self._db = db

    @property
    def db(self) -> SQLiteDatabase:
        return self._db

    @property
    def conn(self) -> sqlite3.Connection:
        return self._db.conn

    @property
    def lock(self) -> threading.RLock:
        return self._db.lock

    @staticmethod
    def resolve_ts(now_ts: int | None) -> int:
        if now_ts is None:
            return int(time.time())
        if isinstance(now_ts, bool) or not isinstance(now_ts, int):
            raise TypeError("now_ts 必须为整数")
        return now_ts

    @staticmethod
    def resolve_private_sid(session_id: SessionId, *, action: str) -> SessionId | None:
        if not is_writable_private_session(session_id):
            logger.warning("拒绝公域或非私域会话执行 %s: session_id=%r", action, session_id)
            return None
        return normalize_session_id(session_id)

    def begin_tx(self) -> None:
        if self._db.conn.in_transaction:
            self._db.conn.execute("COMMIT")
        self._db.conn.execute("BEGIN IMMEDIATE")

    @contextmanager
    def immediate_transaction(self) -> Iterator[sqlite3.Connection]:
        """在共享锁内开启 `BEGIN IMMEDIATE` 事务，正常退出自动提交，异常自动回滚。"""
        with self._db.lock:
            self.begin_tx()
            try:
                yield self._db.conn
                if self._db.conn.in_transaction:
                    self._db.conn.execute("COMMIT")
            except Exception:
                if self._db.conn.in_transaction:
                    self._db.conn.execute("ROLLBACK")
                raise
