"""SQLite 底层连接管理与领域子仓库公共基类。

职责与边界：
- 管理线程安全的 `sqlite3.Connection`、可重入锁与 WAL / synchronous 连接级 PRAGMA；
- 委托 `core.memory.migrations.apply_migrations` 完成全量建表与增量迁移，本文件不再承载任何 DDL；
- 对外入口：`SQLiteDatabase`、`BaseRepository`。
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from core.memory.migrations import apply_migrations, get_schema_version


class SQLiteDatabase:
    """线程安全的 SQLite 连接管理器（WAL 模式 + 有序增量迁移初始化）。"""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=15.0,
        )
        self.conn.row_factory = sqlite3.Row
        try:
            self.init_db()
        except Exception:
            self.conn.close()
            raise

    def init_db(self) -> None:
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
            apply_migrations(self.conn)

    @property
    def schema_version(self) -> int:
        with self.lock:
            return get_schema_version(self.conn)

    def close(self) -> None:
        with self.lock:
            self.conn.close()


class BaseRepository:
    """记忆层各领域子仓库公共基类（共享底层连接与可重入线程锁）。"""

    def __init__(self, db: SQLiteDatabase) -> None:
        self._db = db

    @property
    def _conn(self) -> sqlite3.Connection:
        return self._db.conn

    @property
    def _lock(self) -> threading.RLock:
        return self._db.lock
