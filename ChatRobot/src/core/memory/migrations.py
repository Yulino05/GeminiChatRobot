"""幂等 SQLite 架构版本管理与增量迁移（兼容 v0.3.1 旧库与 MUAI v0.4.0+ 增量表）。"""

from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

LATEST_SCHEMA_VERSION: int = 5

_V4_SATIETY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("satiety", "REAL NOT NULL DEFAULT 70.0"),
    ("last_fed_at", "INTEGER NOT NULL DEFAULT 0"),
    ("last_food", "TEXT NOT NULL DEFAULT ''"),
    ("satiety_updated_at", "INTEGER NOT NULL DEFAULT 0"),
)

_SCHEMA_VERSION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at INTEGER NOT NULL
);
"""

_V3_MUAI_PHASE0_SQL = """
CREATE TABLE IF NOT EXISTS global_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mood REAL NOT NULL DEFAULT 60.0,
    energy REAL NOT NULL DEFAULT 80.0,
    social_battery REAL NOT NULL DEFAULT 80.0,
    activity_mode TEXT NOT NULL DEFAULT '活跃',
    last_active_ts INTEGER NOT NULL DEFAULT 0,
    tomorrow_mood_bias REAL NOT NULL DEFAULT 0.0,
    last_cue_id TEXT NOT NULL DEFAULT '',
    owner_signal_note TEXT,
    owner_signal_expires_ts INTEGER NOT NULL DEFAULT 0,
    consecutive_ignored INTEGER NOT NULL DEFAULT 0,
    last_proactive_ts INTEGER NOT NULL DEFAULT 0,
    last_reflection_ts INTEGER NOT NULL DEFAULT 0,
    last_drift_check_ts INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS self_timeline (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp INTEGER NOT NULL,
    sanitized_source_platform TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,
    first_person_summary TEXT NOT NULL,
    source_ref_id TEXT NOT NULL DEFAULT '',
    mood_tag TEXT NOT NULL DEFAULT '',
    shared_at INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_self_timeline_time
    ON self_timeline (timestamp DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_self_timeline_type
    ON self_timeline (event_type, timestamp DESC);

CREATE TABLE IF NOT EXISTS interests (
    topic TEXT PRIMARY KEY,
    score REAL NOT NULL DEFAULT 50.0,
    origin_type TEXT NOT NULL DEFAULT 'group_chat',
    origin_note TEXT NOT NULL DEFAULT '',
    stance_note TEXT NOT NULL DEFAULT '',
    last_mentioned_ts INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_interests_score
    ON interests (score DESC, updated_at DESC);

CREATE TABLE IF NOT EXISTS media_cache (
    cache_key TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
"""

_V5_IDENTITY_LINK_DDL = (
    """
CREATE TABLE IF NOT EXISTS identity_links (
    link_id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    user_id TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0 CHECK (verified IN (0, 1)),
    source TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    revoked_at INTEGER
);""",

    """
CREATE UNIQUE INDEX IF NOT EXISTS identity_links_active_user_uq
    ON identity_links (platform, user_id)
    WHERE revoked_at IS NULL;""",

    """
CREATE INDEX IF NOT EXISTS identity_links_identity_idx
    ON identity_links (identity_id, updated_at DESC);
""",

    """
CREATE INDEX IF NOT EXISTS identity_links_lookup_idx
    ON identity_links (platform, user_id, revoked_at);
""",
)

_V5_MESSAGES_SQL = """
CREATE TABLE messages_v5 (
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
"""

_MESSAGE_INDEXES_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_messages_session_time ON messages (session_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_messages_session_id ON messages (session_id, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_messages_session_msgid ON messages (session_id, message_id)",
)


@dataclass(frozen=True)
class MigrationResult:
    """结果 of a v4 to v5 migration, including its external backup path."""

    from_version: int
    to_version: int
    backup_path: Path
    rows_copied: int
    rolled_back: bool


def get_schema_version(conn: sqlite3.Connection) -> int:
    """查询当前数据库的最新 schema_version（未初始化时返回 0）。"""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    if row is None:
        return 0
    ver_row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return int(ver_row[0]) if ver_row and ver_row[0] is not None else 0


def backup_database(conn: sqlite3.Connection, backup_path: Path) -> None:
    """Create a consistent SQLite backup through the online backup API."""
    path = Path(backup_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    backup_conn = sqlite3.connect(str(path))
    try:
        conn.backup(backup_conn)
    finally:
        backup_conn.close()


def restore_database_backup(conn: sqlite3.Connection, backup_path: Path) -> None:
    """Restore an external SQLite backup into an existing connection."""
    path = Path(backup_path)
    if not path.is_file():
        raise FileNotFoundError(path)
    if conn.in_transaction:
        conn.rollback()
    source = sqlite3.connect(str(path))
    try:
        source.backup(conn)
        conn.commit()
    finally:
        source.close()


def _database_backup_path(conn: sqlite3.Connection) -> Path:
    rows = conn.execute("PRAGMA database_list").fetchall()
    db_path = str(rows[0][2]) if rows else ""
    if db_path and db_path != ":memory:":
        path = Path(db_path)
        return path.with_name(f"{path.name}.v5-migration.bak")
    fd, name = tempfile.mkstemp(prefix="muai-v5-migration-", suffix=".bak")
    os.close(fd)
    Path(name).unlink(missing_ok=True)
    return Path(name)


def _messages_are_text_compatible(conn: sqlite3.Connection) -> bool:
    rows = conn.execute("PRAGMA table_info(messages)").fetchall()
    for row in rows:
        if str(row[1]) == "message_id":
            return str(row[2] or "").upper() == "TEXT"
    return False


def migrate_v4_to_v5(conn: sqlite3.Connection, *, backup_path: Path) -> MigrationResult:
    """Migrate v4 to v5 atomically, restoring the external backup on failure."""
    from_version = get_schema_version(conn)
    if from_version >= 5:
        return MigrationResult(from_version, from_version, Path(backup_path), 0, False)
    if from_version != 4:
        raise ValueError(f"v4 to v5 migration requires schema version 4, got {from_version}")

    # The caller may have just applied v4 DDL in an outer connection context.
    # Close that transaction before invoking SQLite's online backup API.
    if conn.in_transaction:
        conn.commit()
    backup_database(conn, backup_path)
    rows_copied = 0
    try:
        conn.execute("BEGIN")
        for statement in _V5_IDENTITY_LINK_DDL:
            conn.execute(statement)
        if not _messages_are_text_compatible(conn):
            conn.execute("DROP TABLE IF EXISTS messages_v5")
            conn.execute(_V5_MESSAGES_SQL)
            before = conn.execute("SELECT COUNT(*) FROM messages").fetchone()
            before_count = int(before[0]) if before else 0
            conn.execute(
                """
                INSERT INTO messages_v5 (
                    id, session_id, message_id, user_id, nickname, role,
                    content, image_urls, image_caption, created_at
                )
                SELECT
                    id, session_id,
                    CASE WHEN message_id IS NULL THEN NULL ELSE CAST(message_id AS TEXT) END,
                    user_id, nickname, role, content, image_urls, image_caption, created_at
                FROM messages
                ORDER BY id ASC
                """
            )
            after = conn.execute("SELECT COUNT(*) FROM messages_v5").fetchone()
            rows_copied = int(after[0]) if after else 0
            if rows_copied != before_count:
                raise RuntimeError(
                    f"message row count mismatch during v5 migration: {before_count} != {rows_copied}"
                )
            old_range = conn.execute("SELECT MIN(id), MAX(id) FROM messages").fetchone()
            new_range = conn.execute("SELECT MIN(id), MAX(id) FROM messages_v5").fetchone()
            if tuple(old_range or ()) != tuple(new_range or ()):
                raise RuntimeError("message primary key range mismatch during v5 migration")

            for index_sql in (
                "DROP INDEX IF EXISTS idx_messages_session_time",
                "DROP INDEX IF EXISTS idx_messages_session_id",
                "DROP INDEX IF EXISTS idx_messages_session_msgid",
            ):
                conn.execute(index_sql)
            conn.execute("ALTER TABLE messages RENAME TO _v4_messages_backup")
            conn.execute("ALTER TABLE messages_v5 RENAME TO messages")
            for index_sql in _MESSAGE_INDEXES_SQL:
                conn.execute(index_sql)
            conn.execute("DROP TABLE _v4_messages_backup")

        now = int(time.time())
        conn.execute(
            """
            INSERT OR IGNORE INTO schema_version (version, name, applied_at)
            VALUES (?, ?, ?)
            """,
            (5, "v5_identity_links_external_message_id", now),
        )
        conn.commit()
        return MigrationResult(from_version, 5, Path(backup_path), rows_copied, False)
    except Exception as exc:
        conn.rollback()
        restore_database_backup(conn, backup_path)
        logger.warning("v4 到 v5 迁移失败，已从备份恢复: %s", exc)
        return MigrationResult(from_version, get_schema_version(conn), Path(backup_path), rows_copied, True)


def apply_migrations(conn: sqlite3.Connection) -> int:
    """以幂等方式将数据库迁移至 `LATEST_SCHEMA_VERSION`，无损保留既有数据。"""
    now = int(time.time())
    conn.executescript(_SCHEMA_VERSION_TABLE_SQL)
    current = get_schema_version(conn)

    if current < 2:
        conn.execute(
            "INSERT OR IGNORE INTO schema_version (version, name, applied_at) VALUES (?, ?, ?)",
            (2, "v2_namespaced_core", now),
        )
        current = 2

    if current < 3:
        conn.executescript(_V3_MUAI_PHASE0_SQL)
        conn.execute(
            "INSERT OR IGNORE INTO schema_version (version, name, applied_at) VALUES (?, ?, ?)",
            (3, "v3_muai_phase0_core", now),
        )
        current = 3
        logger.info("SQLite 数据库已完成 MUAI Phase 0 幂等迁移（schema_version=3）。")

    if current < 4:
        existing_cols = {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(global_state)").fetchall()
        }
        for col_name, col_def in _V4_SATIETY_COLUMNS:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE global_state ADD COLUMN {col_name} {col_def}")
        conn.execute(
            "INSERT OR IGNORE INTO schema_version (version, name, applied_at) VALUES (?, ?, ?)",
            (4, "v4_satiety_dimension", now),
        )
        current = 4
        logger.info("SQLite 数据库已完成饱食度维度幂等迁移（schema_version=4）。")

    if current < 5:
        result = migrate_v4_to_v5(conn, backup_path=_database_backup_path(conn))
        if result.rolled_back:
            raise RuntimeError("schema v5 migration rolled back")
        current = result.to_version
        logger.info("SQLite 数据库已完成身份映射与外部消息 ID 幂等迁移（schema_version=5）。")

    return current
