"""幂等 SQLite 架构版本管理与增量迁移（兼容 v0.3.1 旧库与 MUAI v0.4.0+ 增量表）。"""

from __future__ import annotations

import logging
import sqlite3
import time

logger = logging.getLogger(__name__)

LATEST_SCHEMA_VERSION: int = 3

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


def get_schema_version(conn: sqlite3.Connection) -> int:
    """查询当前数据库的最新 schema_version（未初始化时返回 0）。"""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    if row is None:
        return 0
    ver_row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return int(ver_row[0]) if ver_row and ver_row[0] is not None else 0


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

    return current
