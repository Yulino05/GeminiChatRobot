"""SQLite 底层连接管理与 v5 命名空间表结构初始化。"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from core.memory.migrations import apply_migrations, get_schema_version

_CORE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    message_id TEXT,
    user_id TEXT NOT NULL,
    nickname TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    image_urls TEXT NOT NULL DEFAULT '[]',
    image_caption TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_session_time
    ON messages (session_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_messages_session_id
    ON messages (session_id, id DESC);

CREATE INDEX IF NOT EXISTS idx_messages_session_msgid
    ON messages (session_id, message_id);

CREATE TABLE IF NOT EXISTS session_meta (
    session_id TEXT PRIMARY KEY,
    last_growth_msg_id INTEGER NOT NULL DEFAULT 0,
    last_owner_mem_msg_id INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS user_profiles (
    session_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    nickname TEXT NOT NULL,
    memo TEXT NOT NULL DEFAULT '',
    traits TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (session_id, user_id)
);

CREATE TABLE IF NOT EXISTS user_relations (
    session_id TEXT NOT NULL,
    user_a TEXT NOT NULL,
    user_b TEXT NOT NULL,
    relation TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (session_id, user_a, user_b)
);

CREATE INDEX IF NOT EXISTS idx_relations_session
    ON user_relations (session_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS summaries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    start_time INTEGER NOT NULL,
    end_time INTEGER NOT NULL,
    summary_text TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_summaries_session_time
    ON summaries (session_id, created_at DESC);

CREATE TABLE IF NOT EXISTS image_cache (
    sha256 TEXT PRIMARY KEY,
    caption TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS session_memes (
    session_id TEXT NOT NULL,
    keyword TEXT NOT NULL,
    meaning TEXT NOT NULL,
    auto_trigger INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (session_id, keyword)
);

CREATE TABLE IF NOT EXISTS owner_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '偏好',
    content TEXT NOT NULL,
    share_in_group INTEGER NOT NULL DEFAULT 1,
    event_mmdd TEXT NOT NULL DEFAULT '',
    expires_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_owner_memories_lookup
    ON owner_memories (owner_id, share_in_group, updated_at DESC);
"""


class SQLiteDatabase:
    """线程安全的 SQLite 连接管理器（WAL 模式 + schema v5 幂等初始化）。"""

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
        with self.lock, self.conn:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
            self.conn.executescript(_CORE_SCHEMA_SQL)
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
