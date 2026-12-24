"""SQLite 底层连接管理、建表与旧版整型 ID -> 平台命名空间字符串自动无损迁移。"""

from __future__ import annotations

import logging
from pathlib import Path
import sqlite3
import threading

from core.identifiers import normalize_session_id, normalize_user_id
from core.memory.migrations import apply_migrations, get_schema_version

logger = logging.getLogger(__name__)

_V2_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    message_id INTEGER,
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
    """线程安全的 SQLite 连接管理器（WAL 模式 + 旧版整型表结构自动升级）。"""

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
        self.init_db()

    def _table_columns(self, table: str) -> dict[str, str]:
        rows = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r["name"]): str(r["type"] or "").upper() for r in rows}

    def _needs_v1_migration(self) -> bool:
        msg_cols = self._table_columns("messages")
        if not msg_cols:
            return False
        return "group_id" in msg_cols or msg_cols.get("session_id") == "INTEGER"

    def _backup_before_migration(self) -> None:
        bak_path = self.db_path.with_suffix(self.db_path.suffix + ".v1.bak")
        if bak_path.exists():
            return
        try:
            bak_conn = sqlite3.connect(str(bak_path))
            try:
                self.conn.backup(bak_conn)
            finally:
                bak_conn.close()
            logger.info("迁移前已自动备份旧版数据库至: %s", bak_path.name)
        except Exception as exc:
            logger.warning("创建旧版数据库备份失败（将继续尝试原子事务迁移）: %s", exc)

    def _migrate_v1_to_v2(self) -> None:
        """将旧版纯整型 group_id/user_id 表结构原子迁移为平台命名空间字符串主键。"""
        self._backup_before_migration()
        logger.info("检测到旧版整型 Memory.db 表结构，正在无损迁移至命名空间字符串键...")

        legacy_tables = (
            "messages",
            "session_meta",
            "user_profiles",
            "user_relations",
            "summaries",
            "session_memes",
            "owner_memories",
        )
        existing_legacy: list[str] = []
        for tbl in legacy_tables:
            if self._table_columns(tbl):
                self.conn.execute(f"ALTER TABLE {tbl} RENAME TO _v1_{tbl}")
                existing_legacy.append(tbl)

        # 删除旧索引以免名称冲突，随后创建新版表与索引
        old_indexes = [
            str(r["name"])
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'"
            ).fetchall()
        ]
        for idx_name in old_indexes:
            self.conn.execute(f"DROP INDEX IF EXISTS {idx_name}")

        self.conn.executescript(_V2_SCHEMA_SQL)

        if "messages" in existing_legacy:
            rows = self.conn.execute("SELECT * FROM _v1_messages ORDER BY id ASC").fetchall()
            self.conn.executemany(
                """
                INSERT INTO messages (
                    id, session_id, message_id, user_id, nickname, role,
                    content, image_urls, image_caption, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        int(r["id"]),
                        normalize_session_id(r["group_id"]),
                        r["message_id"],
                        normalize_user_id(r["user_id"]),
                        str(r["nickname"]),
                        str(r["role"]),
                        str(r["content"]),
                        str(r["image_urls"] or "[]"),
                        str(r["image_caption"] or ""),
                        int(r["created_at"]),
                    )
                    for r in rows
                ],
            )

        if "session_meta" in existing_legacy:
            cols = self._table_columns("_v1_session_meta")
            has_owner_wm = "last_owner_mem_msg_id" in cols
            rows = self.conn.execute("SELECT * FROM _v1_session_meta").fetchall()
            for r in rows:
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO session_meta (
                        session_id, last_growth_msg_id, last_owner_mem_msg_id, updated_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        normalize_session_id(r["group_id"]),
                        int(r["last_growth_msg_id"] or 0),
                        int(r["last_owner_mem_msg_id"] or 0) if has_owner_wm else 0,
                        int(r["updated_at"] or 0),
                    ),
                )

        if "user_profiles" in existing_legacy:
            cols = self._table_columns("_v1_user_profiles")
            has_traits = "traits" in cols
            rows = self.conn.execute("SELECT * FROM _v1_user_profiles").fetchall()
            for r in rows:
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO user_profiles (
                        session_id, user_id, nickname, memo, traits, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        normalize_session_id(r["group_id"]),
                        normalize_user_id(r["user_id"]),
                        str(r["nickname"]),
                        str(r["memo"] or ""),
                        str(r["traits"] or "") if has_traits else "",
                        int(r["updated_at"]),
                    ),
                )

        if "user_relations" in existing_legacy:
            rows = self.conn.execute("SELECT * FROM _v1_user_relations").fetchall()
            for r in rows:
                u1 = normalize_user_id(r["user_a"])
                u2 = normalize_user_id(r["user_b"])
                if u1 == u2:
                    continue
                ua, ub = (u1, u2) if u1 < u2 else (u2, u1)
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO user_relations (
                        session_id, user_a, user_b, relation, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        normalize_session_id(r["group_id"]),
                        ua,
                        ub,
                        str(r["relation"]),
                        int(r["updated_at"]),
                    ),
                )

        if "summaries" in existing_legacy:
            rows = self.conn.execute("SELECT * FROM _v1_summaries ORDER BY id ASC").fetchall()
            for r in rows:
                self.conn.execute(
                    """
                    INSERT INTO summaries (id, session_id, start_time, end_time, summary_text, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(r["id"]),
                        normalize_session_id(r["group_id"]),
                        int(r["start_time"]),
                        int(r["end_time"]),
                        str(r["summary_text"]),
                        int(r["created_at"]),
                    ),
                )

        if "session_memes" in existing_legacy:
            rows = self.conn.execute("SELECT * FROM _v1_session_memes").fetchall()
            for r in rows:
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO session_memes (
                        session_id, keyword, meaning, auto_trigger, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        normalize_session_id(r["group_id"]),
                        str(r["keyword"]),
                        str(r["meaning"]),
                        int(r["auto_trigger"]),
                        int(r["updated_at"]),
                    ),
                )

        if "owner_memories" in existing_legacy:
            rows = self.conn.execute("SELECT * FROM _v1_owner_memories ORDER BY id ASC").fetchall()
            for r in rows:
                self.conn.execute(
                    """
                    INSERT INTO owner_memories (
                        id, owner_id, category, content, share_in_group,
                        event_mmdd, expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(r["id"]),
                        normalize_user_id(r["owner_id"]),
                        str(r["category"]),
                        str(r["content"]),
                        int(r["share_in_group"]),
                        str(r["event_mmdd"] or ""),
                        r["expires_at"],
                        int(r["created_at"]),
                        int(r["updated_at"]),
                    ),
                )

        for tbl in existing_legacy:
            self.conn.execute(f"DROP TABLE _v1_{tbl}")

        logger.info("Memory.db 已成功升级至命名空间字符串架构。")

    def init_db(self) -> None:
        with self.lock, self.conn:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
            if self._needs_v1_migration():
                self._migrate_v1_to_v2()
            else:
                self.conn.executescript(_V2_SCHEMA_SQL)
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
