"""幂等 SQLite 架构版本管理与在线备份工具（当前基线为 schema v5）。"""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

logger = logging.getLogger(__name__)

LATEST_SCHEMA_VERSION: int = 5

_SCHEMA_VERSION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at INTEGER NOT NULL
);
"""

_V5_FULL_SCHEMA_SQL = """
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
    updated_at INTEGER NOT NULL DEFAULT 0,
    satiety REAL NOT NULL DEFAULT 70.0,
    last_fed_at INTEGER NOT NULL DEFAULT 0,
    last_food TEXT NOT NULL DEFAULT '',
    satiety_updated_at INTEGER NOT NULL DEFAULT 0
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
);

CREATE UNIQUE INDEX IF NOT EXISTS identity_links_active_user_uq
    ON identity_links (platform, user_id)
    WHERE revoked_at IS NULL;

CREATE INDEX IF NOT EXISTS identity_links_identity_idx
    ON identity_links (identity_id, updated_at DESC);

CREATE INDEX IF NOT EXISTS identity_links_lookup_idx
    ON identity_links (platform, user_id, revoked_at);
"""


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


def apply_migrations(conn: sqlite3.Connection) -> int:
    """以幂等方式确保数据库处于 `LATEST_SCHEMA_VERSION`（v5）；拒绝已淘汰的历史旧版本库。"""
    conn.executescript(_SCHEMA_VERSION_TABLE_SQL)
    current = get_schema_version(conn)

    if 0 < current < LATEST_SCHEMA_VERSION:
        raise RuntimeError(
            f"不支持已淘汰的 SQLite schema_version={current}（当前最低要求 v{LATEST_SCHEMA_VERSION}）。"
        )

    if current == 0:
        now = int(time.time())
        conn.executescript(_V5_FULL_SCHEMA_SQL)
        conn.execute(
            """
            INSERT OR IGNORE INTO schema_version (version, name, applied_at)
            VALUES (?, ?, ?)
            """,
            (LATEST_SCHEMA_VERSION, "v5_identity_links_external_message_id", now),
        )
        return LATEST_SCHEMA_VERSION

    return current
