"""v0.6.1 Phase 2 增量迁移框架单元测试（100% 使用临时目录，不触碰生产 instances/）。"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401
from core.memory import (
    LATEST_SCHEMA_VERSION,
    MIGRATION_STEPS,
    MemoryStore,
    MigrationStep,
    SQLiteDatabase,
    apply_migrations,
    backup_database,
    get_schema_version,
    restore_database_backup,
    validate_migration_steps,
)

# 精确复刻 v0.6.0 的建表脚本，用于构造真实的 v0.6.0 v5 历史样本库
_V060_LEGACY_SAMPLE_SQL = """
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
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at INTEGER NOT NULL
);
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
INSERT INTO schema_version (version, name, applied_at)
VALUES (5, 'v5_identity_links_external_message_id', 1700000000);
"""


def _create_v060_sample_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(_V060_LEGACY_SAMPLE_SQL)
        conn.execute(
            """
            INSERT INTO summaries (session_id, start_time, end_time, summary_text, created_at)
            VALUES ('qq:group:100001', 1700000100, 1700000500, '历史群聊总结摘要', 1700000600)
            """
        )
        conn.execute(
            """
            INSERT INTO messages (session_id, message_id, user_id, nickname, role, content, created_at)
            VALUES ('qq:group:100001', 'm-1', 'qq:user:10001', '测试员', 'user', 'v5 样本消息', 1700000200)
            """
        )
        conn.commit()
    finally:
        conn.close()


def _create_v062_v6_sample_db(
    db_path: Path,
    *,
    mood: float = 43.5,
    updated_at: int = 1_760_000_123,
) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        v6_steps = tuple(step for step in MIGRATION_STEPS if step.version <= 6)
        apply_migrations(conn, steps=v6_steps)
        conn.execute(
            """
            INSERT INTO global_state (
                id, mood, energy, social_battery, activity_mode,
                last_active_ts, tomorrow_mood_bias, last_cue_id,
                owner_signal_note, owner_signal_expires_ts,
                consecutive_ignored, last_proactive_ts,
                last_reflection_ts, last_drift_check_ts, updated_at,
                satiety, last_fed_at, last_food, satiety_updated_at
            ) VALUES (1, ?, 72.0, 64.0, '摸鱼', 1760000100, -5.0, 'P4_v1', NULL, 0, 1, 0, 0, 0, ?, 68.0, 0, '', 1760000100)
            """,
            (mood, updated_at),
        )
        conn.execute(
            """
            INSERT INTO scope_runtime_state (session_id, daily_quota_date, daily_quota_used, updated_at)
            VALUES ('bilibili:feed:risk_global', '2026-12-28', 2, 1760000120)
            """
        )
        conn.commit()
    finally:
        conn.close()


def _create_v063_v7_sample_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        v7_steps = tuple(step for step in MIGRATION_STEPS if step.version <= 7)
        apply_migrations(conn, steps=v7_steps)
        conn.execute(
            """
            INSERT INTO global_state (
                id, mood, mood_fast, mood_slow, energy, social_battery,
                activity_mode, activity_mode_since, last_active_ts,
                tomorrow_mood_bias, last_cue_id, owner_signal_note,
                owner_signal_expires_ts, consecutive_ignored, last_proactive_ts,
                last_reflection_ts, last_drift_check_ts, updated_at,
                satiety, last_fed_at, last_food, satiety_updated_at
            ) VALUES (
                1, 61.5, 1.5, 60.0, 76.0, 70.0,
                '活跃', 1765000100, 1765000200,
                0.0, '', NULL,
                0, 0, 0,
                0, 0, 1765000200,
                72.0, 0, '', 1765000100
            )
            """
        )
        conn.execute(
            """
            INSERT INTO summaries (session_id, start_time, end_time, summary_text, created_at)
            VALUES ('qq:group:100001', 1765000000, 1765000300, 'v7 历史群聊总结', 1765000310)
            """
        )
        conn.execute(
            """
            INSERT INTO messages (session_id, message_id, user_id, nickname, role, content, created_at)
            VALUES ('qq:group:100001', 'v7-m1', 'qq:user:10001', '测试员', 'user', 'v7 样本消息', 1765000150)
            """
        )
        conn.commit()
    finally:
        conn.close()


def _create_v070_v8_sample_db(db_path: Path, *, enable_wal: bool = False) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        if enable_wal:
            conn.execute("PRAGMA journal_mode=WAL;")
        v8_steps = tuple(step for step in MIGRATION_STEPS if step.version <= 8)
        apply_migrations(conn, steps=v8_steps)
        conn.execute(
            """
            INSERT INTO messages (session_id, message_id, user_id, nickname, role, content, created_at)
            VALUES ('qq:group:100001', 'v8-m1', 'qq:user:10001', '测试员', 'user', 'v8 样本消息', 1766000100)
            """
        )
        conn.execute(
            """
            INSERT INTO deep_memories (
                session_id, subject_user_id, category, content,
                last_confirmed_at, status, created_at, updated_at
            ) VALUES (
                'qq:dm:10001', 'qq:user:10001', 'fact', 'v8 历史深层记忆',
                1766000200, 'active', 1766000200, 1766000200
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def _create_v074_v9_sample_db(db_path: Path, *, enable_wal: bool = False) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        if enable_wal:
            conn.execute("PRAGMA journal_mode=WAL;")
        v9_steps = tuple(step for step in MIGRATION_STEPS if step.version <= 9)
        apply_migrations(conn, steps=v9_steps)
        conn.execute(
            """
            INSERT INTO global_state (
                id, mood, mood_fast, mood_slow, energy, social_battery,
                activity_mode, activity_mode_since, last_active_ts,
                tomorrow_mood_bias, last_cue_id, owner_signal_note,
                owner_signal_expires_ts, consecutive_ignored, last_proactive_ts,
                last_reflection_ts, last_drift_check_ts, updated_at,
                satiety, last_fed_at, last_food, satiety_updated_at
            ) VALUES (
                1, 66.5, 4.5, 62.0, 84.0, 77.0,
                '活跃', 1768000100, 1768000200,
                0.0, 'P7_v1', NULL,
                0, 0, 0,
                0, 0, 1768000250,
                75.0, 1768000150, '小鱼干', 1768000150
            )
            """
        )
        conn.execute(
            """
            INSERT INTO scheduler_runtime_state (state_key, payload_json, updated_at)
            VALUES ('scheduler:lifecycle_heartbeat', '{"ts":1768000250}', 1768000250)
            """
        )
        conn.commit()
    finally:
        conn.close()


def _schema_catalog(
    conn: sqlite3.Connection,
) -> tuple[
    set[tuple[str, str]],
    dict[str, list[tuple[object, ...]]],
    dict[str, list[tuple[object, ...]]],
]:
    """提取用户表与索引集合（排除 sqlite_ 内部表与自动主键索引）、每张表的列结构及索引列定义。"""
    rows = conn.execute(
        """
        SELECT type, name
        FROM sqlite_master
        WHERE type IN ('table', 'index')
          AND name NOT LIKE 'sqlite_%'
        """
    ).fetchall()
    objects = {(str(r[0]), str(r[1])) for r in rows}
    columns: dict[str, list[tuple[object, ...]]] = {}
    indexes: dict[str, list[tuple[object, ...]]] = {}
    for obj_type, name in sorted(objects):
        if obj_type == "table":
            col_rows = conn.execute(f"PRAGMA table_info({name})").fetchall()
            columns[name] = [tuple(r[1:6]) for r in col_rows]
        elif obj_type == "index":
            idx_rows = conn.execute(f"PRAGMA index_info({name})").fetchall()
            indexes[name] = [tuple(r[0:3]) for r in idx_rows]
    return objects, columns, indexes


class TestIncrementalMigrations(unittest.TestCase):
    def test_fresh_db_reaches_v10_without_creating_backups_and_preserves_summaries_rw(self) -> None:
        self.assertEqual(LATEST_SCHEMA_VERSION, 10)
        self.assertEqual(tuple(step.version for step in MIGRATION_STEPS), (5, 6, 7, 8, 9, 10))
        self.assertEqual(MIGRATION_STEPS[-1].version, 10)
        self.assertEqual(MIGRATION_STEPS[-1].name, "v10_affect_flavors_column")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "fresh_memory.db"
            store = MemoryStore(db_path)
            try:
                self.assertEqual(store.db.schema_version, LATEST_SCHEMA_VERSION)
                self.assertEqual(get_schema_version(store.db.conn), LATEST_SCHEMA_VERSION)
                self.assertFalse((root / "backups").exists())
                journal_mode = str(
                    store.db.conn.execute("PRAGMA journal_mode;").fetchone()[0]
                ).lower()
                self.assertEqual(journal_mode, "wal")

                objs, cols, idxs = _schema_catalog(store.db.conn)
                for table_name in (
                    "scope_runtime_state",
                    "outbound_intents",
                    "memory_candidates",
                    "deep_memories",
                    "prospective_notes",
                    "relation_state",
                    "memory_tombstones",
                    "token_budget_daily",
                    "token_budget_claims",
                    "scheduler_runtime_state",
                ):
                    self.assertIn(("table", table_name), objs)
                for idx_name in (
                    "idx_outbound_intents_status_time",
                    "idx_outbound_intents_session",
                    "idx_memory_candidates_scope_status",
                    "idx_deep_memories_scope_active",
                    "idx_deep_memories_subject",
                    "idx_prospective_notes_scope_status",
                    "idx_memory_tombstones_target",
                    "idx_memory_tombstones_hash",
                    "idx_token_budget_claims_date_status",
                    "idx_token_budget_claims_status_created",
                ):
                    self.assertIn(idx_name, idxs)

                self.assertEqual(
                    {str(c[0]) for c in cols["token_budget_daily"]},
                    {"local_date", "used_tokens", "reserved_tokens", "updated_at"},
                )
                self.assertEqual(
                    {str(c[0]) for c in cols["token_budget_claims"]},
                    {
                        "claim_id",
                        "local_date",
                        "priority",
                        "task_type",
                        "reserved_tokens",
                        "actual_tokens",
                        "status",
                        "created_at",
                        "settled_at",
                    },
                )
                self.assertEqual(
                    {str(c[0]) for c in cols["scheduler_runtime_state"]},
                    {"state_key", "payload_json", "updated_at"},
                )

                for scoped_table in (
                    "scope_runtime_state",
                    "outbound_intents",
                    "memory_candidates",
                    "deep_memories",
                    "prospective_notes",
                    "relation_state",
                ):
                    col_names = {str(c[0]) for c in cols[scoped_table]}
                    self.assertIn("session_id", col_names)
                    self.assertNotIn("scope_id", col_names)

                self.assertIn("subject_user_id", {str(c[0]) for c in cols["deep_memories"]})
                global_state_col_names = {str(c[0]) for c in cols["global_state"]}
                self.assertIn("mood_fast", global_state_col_names)
                self.assertIn("mood_slow", global_state_col_names)
                self.assertIn("activity_mode_since", global_state_col_names)
                self.assertIn("affect_flavors_json", global_state_col_names)

                summary_col_names = {str(c[0]) for c in cols["summaries"]}
                self.assertIn("covered_start_id", summary_col_names)
                self.assertIn("covered_end_id", summary_col_names)

                # summaries 表纳入迁移链后读写行为保持无损
                store.save_summary("qq:group:100001", 1_700_000_000, 1_700_000_600, "今日群聊纪要")
                summaries = store.get_recent_group_summaries_since(
                    since_ts=1_699_999_000,
                    limit=5,
                )
                self.assertTrue(any("今日群聊纪要" in item for item in summaries))
            finally:
                store.close()

    def test_v060_v5_sample_db_upgrades_to_v9_with_backup_matches_fresh_v9_and_restores_to_v5(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sample_dir = root / "sample"
            fresh_dir = root / "fresh"
            sample_dir.mkdir()
            fresh_dir.mkdir()
            sample_path = sample_dir / "v060_sample.db"
            fresh_path = fresh_dir / "fresh_v9.db"
            _create_v060_sample_db(sample_path)

            pre_conn = sqlite3.connect(str(sample_path))
            try:
                self.assertEqual(get_schema_version(pre_conn), 5)
                v5_objs_before, v5_cols_before, v5_idxs_before = _schema_catalog(pre_conn)
            finally:
                pre_conn.close()

            store_sample = MemoryStore(sample_path)
            store_fresh = MemoryStore(fresh_path)
            try:
                self.assertEqual(store_sample.db.schema_version, LATEST_SCHEMA_VERSION)
                self.assertEqual(store_fresh.db.schema_version, LATEST_SCHEMA_VERSION)

                # v5 真实样本库升级前自动在 backups/ 生成 1 份备份，全新库不生成备份
                backups_dir = sample_dir / "backups"
                backup_files = sorted(backups_dir.glob("*.db"))
                self.assertEqual(len(backup_files), 1)
                self.assertIn(f"_from_v5_to_v{LATEST_SCHEMA_VERSION}.db", backup_files[0].name)
                self.assertFalse((fresh_dir / "backups").exists())

                # 升级后再次幂等重跑迁移，不再新增重复备份
                self.assertEqual(apply_migrations(store_sample.db.conn), LATEST_SCHEMA_VERSION)
                self.assertEqual(len(list(backups_dir.glob("*.db"))), 1)

                # 升级后的 v9 与全新创建的 v9 在 sqlite_master 表/索引/列定义上完全一致
                sample_objs, sample_cols, sample_idxs = _schema_catalog(store_sample.db.conn)
                fresh_objs, fresh_cols, fresh_idxs = _schema_catalog(store_fresh.db.conn)
                self.assertEqual(sample_objs, fresh_objs)
                self.assertEqual(sample_cols, fresh_cols)
                self.assertEqual(sample_idxs, fresh_idxs)

                # 历史 summaries 与 messages 数据完整保留，且历史 summaries 新列保持 NULL
                msgs = store_sample.get_recent_messages("qq:group:100001", limit=5)
                self.assertEqual(len(msgs), 1)
                self.assertEqual(msgs[0].content, "v5 样本消息")
                sums = store_sample.get_recent_group_summaries_since(since_ts=1_700_000_000)
                self.assertTrue(any("历史群聊总结摘要" in s for s in sums))
                hist_sum_row = store_sample.db.conn.execute(
                    "SELECT covered_start_id, covered_end_id FROM summaries WHERE summary_text = '历史群聊总结摘要'"
                ).fetchone()
                self.assertIsNotNone(hist_sum_row)
                assert hist_sum_row is not None
                self.assertIsNone(hist_sum_row[0])
                self.assertIsNone(hist_sum_row[1])

                # 从自动备份恢复后无损回到 v5 结构与历史数据
                restore_database_backup(store_sample.db.conn, backup_files[0])
                self.assertEqual(get_schema_version(store_sample.db.conn), 5)
                restored_objs, restored_cols, restored_idxs = _schema_catalog(store_sample.db.conn)
                self.assertEqual(restored_objs, v5_objs_before)
                self.assertEqual(restored_cols, v5_cols_before)
                self.assertEqual(restored_idxs, v5_idxs_before)
                self.assertNotIn(("table", "scope_runtime_state"), restored_objs)
                self.assertNotIn(("table", "outbound_intents"), restored_objs)
                self.assertNotIn(("table", "memory_candidates"), restored_objs)
                self.assertNotIn(("table", "token_budget_daily"), restored_objs)
                self.assertNotIn(("table", "token_budget_claims"), restored_objs)
                self.assertNotIn(("table", "scheduler_runtime_state"), restored_objs)
            finally:
                store_sample.close()
                store_fresh.close()

    def test_v062_v6_sample_db_upgrades_to_v9_backfills_mood_idempotently_and_restores_to_v6(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            v6_dir = root / "v6_sample"
            v6_zero_dir = root / "v6_zero_ts"
            fresh_dir = root / "fresh_v9"
            v6_dir.mkdir()
            v6_zero_dir.mkdir()
            fresh_dir.mkdir()

            v6_path = v6_dir / "memory.db"
            v6_zero_path = v6_zero_dir / "memory.db"
            fresh_path = fresh_dir / "memory.db"
            _create_v062_v6_sample_db(v6_path, mood=43.5, updated_at=1_760_000_123)
            _create_v062_v6_sample_db(v6_zero_path, mood=78.25, updated_at=0)

            pre_conn = sqlite3.connect(str(v6_path))
            try:
                self.assertEqual(get_schema_version(pre_conn), 6)
                v6_objs_before, v6_cols_before, v6_idxs_before = _schema_catalog(pre_conn)
                self.assertNotIn("mood_fast", {str(c[0]) for c in v6_cols_before["global_state"]})
            finally:
                pre_conn.close()

            store_upg = MemoryStore(v6_path)
            store_zero = MemoryStore(v6_zero_path)
            store_fresh = MemoryStore(fresh_path)
            try:
                self.assertEqual(store_upg.db.schema_version, LATEST_SCHEMA_VERSION)
                self.assertEqual(store_zero.db.schema_version, LATEST_SCHEMA_VERSION)
                self.assertEqual(store_fresh.db.schema_version, LATEST_SCHEMA_VERSION)

                # 1) 自动生成 backups/*_from_v6_to_v10.db 备份
                backups_dir = v6_dir / "backups"
                backup_files = sorted(backups_dir.glob("*.db"))
                self.assertEqual(len(backup_files), 1)
                self.assertIn(f"_from_v6_to_v{LATEST_SCHEMA_VERSION}.db", backup_files[0].name)

                # 2) 验证 v6 -> v7 无损回填：mood_slow == 原 mood，mood_fast == 0.0，activity_mode_since 取 updated_at
                row = store_upg.db.conn.execute(
                    """
                    SELECT mood, mood_fast, mood_slow, activity_mode, activity_mode_since,
                           energy, social_battery, tomorrow_mood_bias, updated_at
                    FROM global_state WHERE id = 1
                    """
                ).fetchone()
                self.assertIsNotNone(row)
                assert row is not None
                self.assertAlmostEqual(float(row["mood"]), 43.5)
                self.assertAlmostEqual(float(row["mood_slow"]), 43.5)
                self.assertAlmostEqual(float(row["mood_fast"]), 0.0)
                self.assertEqual(str(row["activity_mode"]), "摸鱼")
                self.assertEqual(int(row["activity_mode_since"]), 1_760_000_123)
                self.assertAlmostEqual(float(row["energy"]), 72.0)
                self.assertAlmostEqual(float(row["social_battery"]), 64.0)
                self.assertAlmostEqual(float(row["tomorrow_mood_bias"]), -5.0)

                # updated_at == 0 的历史行回填 activity_mode_since == 0
                zero_row = store_zero.db.conn.execute(
                    "SELECT mood, mood_fast, mood_slow, activity_mode_since FROM global_state WHERE id = 1"
                ).fetchone()
                self.assertIsNotNone(zero_row)
                assert zero_row is not None
                self.assertAlmostEqual(float(zero_row["mood_slow"]), 78.25)
                self.assertAlmostEqual(float(zero_row["mood_fast"]), 0.0)
                self.assertEqual(int(zero_row["activity_mode_since"]), 0)

                # 3) 重复执行 apply_migrations 与 v7 apply 步骤均保持幂等，不产生重复列或额外备份
                self.assertEqual(apply_migrations(store_upg.db.conn), LATEST_SCHEMA_VERSION)
                self.assertEqual(len(list(backups_dir.glob("*.db"))), 1)
                v7_step = next(s for s in MIGRATION_STEPS if s.version == 7)
                with store_upg.db.conn:
                    store_upg.db.conn.execute(
                        "UPDATE global_state SET activity_mode_since = 1760000999 WHERE id = 1"
                    )
                    v7_step.apply(store_upg.db.conn)
                idem_row = store_upg.db.conn.execute(
                    "SELECT mood_fast, mood_slow, activity_mode_since FROM global_state WHERE id = 1"
                ).fetchone()
                assert idem_row is not None
                self.assertEqual(int(idem_row["activity_mode_since"]), 1_760_000_999)

                # 4) v6 升级得到的 v9 与全新库 v9 的表结构目录完全一致
                upg_objs, upg_cols, upg_idxs = _schema_catalog(store_upg.db.conn)
                fresh_objs, fresh_cols, fresh_idxs = _schema_catalog(store_fresh.db.conn)
                self.assertEqual(upg_objs, fresh_objs)
                self.assertEqual(upg_cols, fresh_cols)
                self.assertEqual(upg_idxs, fresh_idxs)

                # 5) 从自动备份无损恢复回 v6
                restore_database_backup(store_upg.db.conn, backup_files[0])
                self.assertEqual(get_schema_version(store_upg.db.conn), 6)
                restored_objs, restored_cols, restored_idxs = _schema_catalog(store_upg.db.conn)
                self.assertEqual(restored_objs, v6_objs_before)
                self.assertEqual(restored_cols, v6_cols_before)
                self.assertEqual(restored_idxs, v6_idxs_before)
                restored_mood = store_upg.db.conn.execute(
                    "SELECT mood FROM global_state WHERE id = 1"
                ).fetchone()
                assert restored_mood is not None
                self.assertAlmostEqual(float(restored_mood[0]), 43.5)
            finally:
                store_upg.close()
                store_zero.close()
                store_fresh.close()

    def test_v063_v7_sample_db_upgrades_to_v9_with_backup_checks_constraints_and_restores_to_v7(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            v7_dir = root / "v7_sample"
            fresh_dir = root / "fresh_v9"
            v7_dir.mkdir()
            fresh_dir.mkdir()

            v7_path = v7_dir / "memory.db"
            fresh_path = fresh_dir / "memory.db"
            _create_v063_v7_sample_db(v7_path)

            pre_conn = sqlite3.connect(str(v7_path))
            try:
                self.assertEqual(get_schema_version(pre_conn), 7)
                v7_objs_before, v7_cols_before, v7_idxs_before = _schema_catalog(pre_conn)
                v7_summary_cols = {str(c[0]) for c in v7_cols_before["summaries"]}
                self.assertNotIn("covered_start_id", v7_summary_cols)
                self.assertNotIn("covered_end_id", v7_summary_cols)
            finally:
                pre_conn.close()

            store_upg = MemoryStore(v7_path)
            store_fresh = MemoryStore(fresh_path)
            try:
                self.assertEqual(store_upg.db.schema_version, LATEST_SCHEMA_VERSION)
                self.assertEqual(store_fresh.db.schema_version, LATEST_SCHEMA_VERSION)

                # 1) 自动生成 backups/*_from_v7_to_v10.db 备份
                backups_dir = v7_dir / "backups"
                backup_files = sorted(backups_dir.glob("*.db"))
                self.assertEqual(len(backup_files), 1)
                self.assertIn(f"_from_v7_to_v{LATEST_SCHEMA_VERSION}.db", backup_files[0].name)

                # 2) 验证升级后的 v9 与全新 v9 库结构完全一致
                upg_objs, upg_cols, upg_idxs = _schema_catalog(store_upg.db.conn)
                fresh_objs, fresh_cols, fresh_idxs = _schema_catalog(store_fresh.db.conn)
                self.assertEqual(upg_objs, fresh_objs)
                self.assertEqual(upg_cols, fresh_cols)
                self.assertEqual(upg_idxs, fresh_idxs)

                rel_pk_cols = [
                    str(c[0])
                    for c in sorted(upg_cols["relation_state"], key=lambda c: int(str(c[4])))
                    if int(str(c[4])) > 0
                ]
                self.assertEqual(rel_pk_cols, ["session_id", "user_id"])

                # 3) 验证历史 summaries 行的 covered_start_id / covered_end_id 保持 NULL 不回填
                hist_row = store_upg.db.conn.execute(
                    "SELECT summary_text, covered_start_id, covered_end_id FROM summaries WHERE summary_text = 'v7 历史群聊总结'"
                ).fetchone()
                self.assertIsNotNone(hist_row)
                assert hist_row is not None
                self.assertIsNone(hist_row["covered_start_id"])
                self.assertIsNone(hist_row["covered_end_id"])

                # 4) 验证 CHECK 约束拒绝非法 status，合法 status 正常落盘
                conn = store_upg.db.conn
                with self.assertRaises(sqlite3.IntegrityError):
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO memory_candidates (
                                session_id, content, first_seen_at, last_seen_at,
                                status, created_at, updated_at
                            ) VALUES ('qq:group:100001', 'bad', 1, 1, 'invalid_status', 1, 1)
                            """
                        )
                with self.assertRaises(sqlite3.IntegrityError):
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO deep_memories (
                                session_id, content, last_confirmed_at,
                                status, created_at, updated_at
                            ) VALUES ('qq:group:100001', 'bad', 1, 'pending', 1, 1)
                            """
                        )
                with self.assertRaises(sqlite3.IntegrityError):
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO prospective_notes (
                                session_id, content, status,
                                expires_at, created_at, updated_at
                            ) VALUES ('qq:group:100001', 'bad', 'promoted', 10, 1, 1)
                            """
                        )

                # 5) 验证重复执行 apply_migrations 与 v8 apply 步骤均幂等，不重复加列或生成新备份
                self.assertEqual(apply_migrations(conn), LATEST_SCHEMA_VERSION)
                self.assertEqual(len(list(backups_dir.glob("*.db"))), 1)
                v8_step = next(s for s in MIGRATION_STEPS if s.version == 8)
                with conn:
                    v8_step.apply(conn)
                self.assertEqual(_schema_catalog(conn), (fresh_objs, fresh_cols, fresh_idxs))

                # 6) 从自动备份无损恢复回 v7
                restore_database_backup(conn, backup_files[0])
                self.assertEqual(get_schema_version(conn), 7)
                restored_objs, restored_cols, restored_idxs = _schema_catalog(conn)
                self.assertEqual(restored_objs, v7_objs_before)
                self.assertEqual(restored_cols, v7_cols_before)
                self.assertEqual(restored_idxs, v7_idxs_before)
                for newer_table in (
                    "memory_candidates",
                    "deep_memories",
                    "prospective_notes",
                    "relation_state",
                    "memory_tombstones",
                    "token_budget_daily",
                    "token_budget_claims",
                    "scheduler_runtime_state",
                ):
                    self.assertNotIn(("table", newer_table), restored_objs)
            finally:
                store_upg.close()
                store_fresh.close()

    def test_v070_v8_wal_sample_db_upgrades_to_v9_with_backup_checks_constraints_and_restores_to_v8(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            v8_dir = root / "v8_wal_sample"
            fresh_dir = root / "fresh_v9"
            v8_dir.mkdir()
            fresh_dir.mkdir()

            v8_path = v8_dir / "memory.db"
            fresh_path = fresh_dir / "memory.db"
            _create_v070_v8_sample_db(v8_path, enable_wal=True)

            pre_conn = sqlite3.connect(str(v8_path))
            try:
                self.assertEqual(get_schema_version(pre_conn), 8)
                v8_objs_before, v8_cols_before, v8_idxs_before = _schema_catalog(pre_conn)
                self.assertNotIn(("table", "token_budget_daily"), v8_objs_before)
                self.assertNotIn(("table", "token_budget_claims"), v8_objs_before)
                self.assertNotIn(("table", "scheduler_runtime_state"), v8_objs_before)
            finally:
                pre_conn.close()

            store_upg = MemoryStore(v8_path)
            store_fresh = MemoryStore(fresh_path)
            try:
                self.assertEqual(store_upg.db.schema_version, LATEST_SCHEMA_VERSION)
                self.assertEqual(store_fresh.db.schema_version, LATEST_SCHEMA_VERSION)
                wal_mode = str(
                    store_upg.db.conn.execute("PRAGMA journal_mode;").fetchone()[0]
                ).lower()
                self.assertEqual(wal_mode, "wal")

                # 1) 升级前经 Connection.backup() 生成 backups/*_from_v8_to_v10.db
                backups_dir = v8_dir / "backups"
                backup_files = sorted(backups_dir.glob("*.db"))
                self.assertEqual(len(backup_files), 1)
                self.assertIn(f"_from_v8_to_v{LATEST_SCHEMA_VERSION}.db", backup_files[0].name)

                # 2) v8->v9 与全新 v9 的表/列/索引目录完全一致
                upg_objs, upg_cols, upg_idxs = _schema_catalog(store_upg.db.conn)
                fresh_objs, fresh_cols, fresh_idxs = _schema_catalog(store_fresh.db.conn)
                self.assertEqual(upg_objs, fresh_objs)
                self.assertEqual(upg_cols, fresh_cols)
                self.assertEqual(upg_idxs, fresh_idxs)

                # 3) 历史 v8 消息与深层记忆完整保留
                msgs = store_upg.get_recent_messages("qq:group:100001", limit=5)
                self.assertEqual(len(msgs), 1)
                self.assertEqual(msgs[0].content, "v8 样本消息")
                deep_row = store_upg.db.conn.execute(
                    "SELECT content FROM deep_memories WHERE session_id = 'qq:dm:10001'"
                ).fetchone()
                self.assertIsNotNone(deep_row)
                assert deep_row is not None
                self.assertEqual(str(deep_row["content"]), "v8 历史深层记忆")

                # 4) 验证 v9 表 CHECK 约束（非负计数、合法 priority 与合法 status）
                conn = store_upg.db.conn
                with self.assertRaises(sqlite3.IntegrityError):
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO token_budget_daily (
                                local_date, used_tokens, reserved_tokens, updated_at
                            ) VALUES ('2026-12-31', -1, 0, 1767000000)
                            """
                        )
                with self.assertRaises(sqlite3.IntegrityError):
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO token_budget_claims (
                                claim_id, local_date, priority, task_type,
                                reserved_tokens, actual_tokens, status, created_at, settled_at
                            ) VALUES ('c-bad-prio', '2026-12-31', 'vip', 'chat', 10, 0, 'reserved', 1, 0)
                            """
                        )
                with self.assertRaises(sqlite3.IntegrityError):
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO token_budget_claims (
                                claim_id, local_date, priority, task_type,
                                reserved_tokens, actual_tokens, status, created_at, settled_at
                            ) VALUES ('c-bad-status', '2026-12-31', 'group', 'chat', 10, 0, 'unknown', 1, 0)
                            """
                        )
                with self.assertRaises(sqlite3.IntegrityError):
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO token_budget_claims (
                                claim_id, local_date, priority, task_type,
                                reserved_tokens, actual_tokens, status, created_at, settled_at
                            ) VALUES ('c-bad-neg', '2026-12-31', 'owner_dm', 'chat', -5, 0, 'reserved', 1, 0)
                            """
                        )

                # 5) 重复迁移与直接重跑 v9 step 均幂等，且不生成多余备份
                self.assertEqual(apply_migrations(conn), LATEST_SCHEMA_VERSION)
                self.assertEqual(len(list(backups_dir.glob("*.db"))), 1)
                v9_step = next(s for s in MIGRATION_STEPS if s.version == 9)
                with conn:
                    v9_step.apply(conn)
                self.assertEqual(_schema_catalog(conn), (fresh_objs, fresh_cols, fresh_idxs))

                # 6) 从 Connection.backup() 备份无损恢复回 v8
                restore_database_backup(conn, backup_files[0])
                self.assertEqual(get_schema_version(conn), 8)
                restored_objs, restored_cols, restored_idxs = _schema_catalog(conn)
                self.assertEqual(restored_objs, v8_objs_before)
                self.assertEqual(restored_cols, v8_cols_before)
                self.assertEqual(restored_idxs, v8_idxs_before)
                for v9_table in (
                    "token_budget_daily",
                    "token_budget_claims",
                    "scheduler_runtime_state",
                ):
                    self.assertNotIn(("table", v9_table), restored_objs)
            finally:
                store_upg.close()
                store_fresh.close()

    def test_v074_v9_sample_db_upgrades_to_v10_with_backup_is_idempotent_and_restores_to_v9(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            v9_dir = root / "v9_sample"
            fresh_dir = root / "fresh_v10"
            v9_dir.mkdir()
            fresh_dir.mkdir()

            v9_path = v9_dir / "memory.db"
            fresh_path = fresh_dir / "memory.db"
            _create_v074_v9_sample_db(v9_path, enable_wal=True)

            pre_conn = sqlite3.connect(str(v9_path))
            try:
                self.assertEqual(get_schema_version(pre_conn), 9)
                v9_objs_before, v9_cols_before, v9_idxs_before = _schema_catalog(pre_conn)
                self.assertNotIn(
                    "affect_flavors_json",
                    {str(c[0]) for c in v9_cols_before["global_state"]},
                )
            finally:
                pre_conn.close()

            store_upg = MemoryStore(v9_path)
            store_fresh = MemoryStore(fresh_path)
            try:
                self.assertEqual(store_upg.db.schema_version, LATEST_SCHEMA_VERSION)
                self.assertEqual(store_fresh.db.schema_version, LATEST_SCHEMA_VERSION)

                # 1) 升级前自动经 Connection.backup() 生成 backups/*_from_v9_to_v10.db
                backups_dir = v9_dir / "backups"
                backup_files = sorted(backups_dir.glob("*.db"))
                self.assertEqual(len(backup_files), 1)
                self.assertIn("_from_v9_to_v10.db", backup_files[0].name)

                # 2) 升级后的 v10 与全新 v10 表/列/索引目录完全一致
                upg_objs, upg_cols, upg_idxs = _schema_catalog(store_upg.db.conn)
                fresh_objs, fresh_cols, fresh_idxs = _schema_catalog(store_fresh.db.conn)
                self.assertEqual(upg_objs, fresh_objs)
                self.assertEqual(upg_cols, fresh_cols)
                self.assertEqual(upg_idxs, fresh_idxs)

                # 3) 历史 global_state 水位与 scheduler_runtime_state 完整保留，新列默认 '{}'
                row = store_upg.db.conn.execute(
                    """
                    SELECT mood, mood_fast, mood_slow, energy, social_battery,
                           satiety, updated_at, affect_flavors_json
                    FROM global_state WHERE id = 1
                    """
                ).fetchone()
                self.assertIsNotNone(row)
                assert row is not None
                self.assertAlmostEqual(float(row["mood"]), 66.5)
                self.assertAlmostEqual(float(row["mood_fast"]), 4.5)
                self.assertAlmostEqual(float(row["mood_slow"]), 62.0)
                self.assertAlmostEqual(float(row["energy"]), 84.0)
                self.assertAlmostEqual(float(row["social_battery"]), 77.0)
                self.assertAlmostEqual(float(row["satiety"]), 75.0)
                self.assertEqual(int(row["updated_at"]), 1_768_000_250)
                self.assertEqual(str(row["affect_flavors_json"]), "{}")

                # 4) 幂等重跑 apply_migrations 与 v10 step 均无副作用、不重复备份
                conn = store_upg.db.conn
                self.assertEqual(apply_migrations(conn), LATEST_SCHEMA_VERSION)
                self.assertEqual(len(list(backups_dir.glob("*.db"))), 1)
                v10_step = next(s for s in MIGRATION_STEPS if s.version == 10)
                with conn:
                    v10_step.apply(conn)
                self.assertEqual(_schema_catalog(conn), (fresh_objs, fresh_cols, fresh_idxs))

                # 5) 从自动备份无损恢复回 v9
                restore_database_backup(conn, backup_files[0])
                self.assertEqual(get_schema_version(conn), 9)
                restored_objs, restored_cols, restored_idxs = _schema_catalog(conn)
                self.assertEqual(restored_objs, v9_objs_before)
                self.assertEqual(restored_cols, v9_cols_before)
                self.assertEqual(restored_idxs, v9_idxs_before)
                self.assertNotIn(
                    "affect_flavors_json",
                    {str(c[0]) for c in restored_cols["global_state"]},
                )
            finally:
                store_upg.close()
                store_fresh.close()

    def test_step_validation_rejects_empty_duplicate_and_unordered_versions(self) -> None:
        noop = lambda conn: None  # noqa: E731

        with self.assertRaises(ValueError):
            validate_migration_steps(())

        with self.assertRaises(ValueError):
            validate_migration_steps(
                (
                    MigrationStep(version=5, name="v5_base", apply=noop),
                    MigrationStep(version=6, name="v6_first", apply=noop),
                    MigrationStep(version=6, name="v6_dup", apply=noop),
                )
            )

        with self.assertRaises(ValueError):
            validate_migration_steps(
                (
                    MigrationStep(version=5, name="v5_base", apply=noop),
                    MigrationStep(version=7, name="v7_early", apply=noop),
                    MigrationStep(version=6, name="v6_late", apply=noop),
                )
            )

        with self.assertRaises(ValueError):
            validate_migration_steps((MigrationStep(version=0, name="v0_bad", apply=noop),))

        with self.assertRaises(ValueError):
            validate_migration_steps((MigrationStep(version=5, name="   ", apply=noop),))

    def test_partial_upgrade_failure_rolls_back_only_failing_step_and_restores_from_backup(
        self,
    ) -> None:
        next_v1 = LATEST_SCHEMA_VERSION + 1
        next_v2 = LATEST_SCHEMA_VERSION + 2

        def _step_ok(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                CREATE TABLE test_next_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    note TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX idx_test_next_note ON test_next_audit (note)")
            conn.execute("INSERT INTO test_next_audit (note) VALUES ('committed_in_next')")

        def _step_fail(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                CREATE TABLE test_fail_partial (
                    id INTEGER PRIMARY KEY,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.execute("INSERT INTO test_fail_partial (id, payload) VALUES (1, 'must_rollback')")
            raise RuntimeError("synthetic future migration failure")

        steps_fail = (
            *MIGRATION_STEPS,
            MigrationStep(next_v1, "v_next_audit", _step_ok),
            MigrationStep(next_v2, "v_next_broken", _step_fail),
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "upgrade_test.db"
            backups_dir = root / "custom_backups"
            _create_v060_sample_db(db_path)

            conn = sqlite3.connect(str(db_path))
            try:
                v5_objs_before, v5_cols_before, v5_idxs_before = _schema_catalog(conn)

                with self.assertRaisesRegex(RuntimeError, "synthetic future migration failure"):
                    apply_migrations(conn, steps=steps_fail, backup_dir=backups_dir)

                # 1) 升级前恰好生成 1 份备份，文件名含目标版本与时间戳
                backup_files = sorted(backups_dir.glob("*.db"))
                self.assertEqual(len(backup_files), 1)
                self.assertIn(f"_to_v{next_v2}.db", backup_files[0].name)

                # 2) 数据库停留在已提交的 next_v1，失败步骤的表已完整回滚不存在
                self.assertEqual(get_schema_version(conn), next_v1)
                tables_at_ok = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                self.assertIn("scope_runtime_state", tables_at_ok)
                self.assertIn("outbound_intents", tables_at_ok)
                self.assertIn("memory_candidates", tables_at_ok)
                self.assertIn("token_budget_daily", tables_at_ok)
                self.assertIn("token_budget_claims", tables_at_ok)
                self.assertIn("scheduler_runtime_state", tables_at_ok)
                self.assertIn("test_next_audit", tables_at_ok)
                self.assertNotIn("test_fail_partial", tables_at_ok)
                ok_row = conn.execute("SELECT note FROM test_next_audit").fetchone()
                self.assertIsNotNone(ok_row)
                assert ok_row is not None
                self.assertEqual(ok_row[0], "committed_in_next")

                # 3) 从自动备份恢复后无损回到 v5 结构与原数据
                restore_database_backup(conn, backup_files[0])
                self.assertEqual(get_schema_version(conn), 5)
                v5_objs_restored, v5_cols_restored, v5_idxs_restored = _schema_catalog(conn)
                self.assertEqual(v5_objs_restored, v5_objs_before)
                self.assertEqual(v5_cols_restored, v5_cols_before)
                self.assertEqual(v5_idxs_restored, v5_idxs_before)
                summary_row = conn.execute("SELECT summary_text FROM summaries").fetchone()
                self.assertIsNotNone(summary_row)
                assert summary_row is not None
                self.assertEqual(summary_row[0], "历史群聊总结摘要")
            finally:
                conn.close()

    def test_fresh_latest_and_upgraded_latest_have_identical_sqlite_master_and_backup_caps_at_three(
        self,
    ) -> None:
        next_v1 = LATEST_SCHEMA_VERSION + 1
        next_v2 = LATEST_SCHEMA_VERSION + 2
        next_v3 = LATEST_SCHEMA_VERSION + 3

        def _step_1(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE test_next1_tags (tag TEXT PRIMARY KEY)")

        def _step_2(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE test_next2_extra (id INTEGER PRIMARY KEY)")

        def _step_3(conn: sqlite3.Connection) -> None:
            conn.execute("CREATE TABLE test_next3_extra (id INTEGER PRIMARY KEY)")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fresh_latest_path = root / "fresh" / "memory.db"
            upgraded_path = root / "upgraded" / "memory.db"
            upgraded_path.parent.mkdir(parents=True, exist_ok=True)
            _create_v060_sample_db(upgraded_path)

            fresh_latest_path.parent.mkdir(parents=True, exist_ok=True)
            conn_fresh = sqlite3.connect(str(fresh_latest_path))
            conn_upg = sqlite3.connect(str(upgraded_path))
            try:
                self.assertEqual(apply_migrations(conn_fresh), LATEST_SCHEMA_VERSION)
                # 全新库升级不产生备份
                self.assertFalse((fresh_latest_path.parent / "backups").exists())

                self.assertEqual(apply_migrations(conn_upg), LATEST_SCHEMA_VERSION)
                # v5 样本库升级到生产最新版本生成 1 份默认目录 backups/ 下的备份
                default_backups_dir = upgraded_path.parent / "backups"
                self.assertEqual(len(list(default_backups_dir.glob("*.db"))), 1)

                # 比对全新库与升级库的表、索引及列结构完全一致
                fresh_objs, fresh_cols, fresh_idxs = _schema_catalog(conn_fresh)
                upg_objs, upg_cols, upg_idxs = _schema_catalog(conn_upg)
                self.assertEqual(fresh_objs, upg_objs)
                self.assertEqual(fresh_cols, upg_cols)
                self.assertEqual(fresh_idxs, upg_idxs)

                # 连续再执行 3 次升级，验证备份最多保留最近 3 份
                steps_1 = (*MIGRATION_STEPS, MigrationStep(next_v1, "v_next1_tags", _step_1))
                steps_2 = (*steps_1, MigrationStep(next_v2, "v_next2_extra", _step_2))
                steps_3 = (*steps_2, MigrationStep(next_v3, "v_next3_extra", _step_3))
                self.assertEqual(apply_migrations(conn_upg, steps=steps_1), next_v1)
                self.assertEqual(apply_migrations(conn_upg, steps=steps_2), next_v2)
                self.assertEqual(apply_migrations(conn_upg, steps=steps_3), next_v3)

                retained = sorted(default_backups_dir.glob("*.db"))
                self.assertEqual(len(retained), 3)
                self.assertTrue(retained[0].name.endswith(f"_to_v{next_v1}.db"))
                self.assertTrue(retained[1].name.endswith(f"_to_v{next_v2}.db"))
                self.assertTrue(retained[2].name.endswith(f"_to_v{next_v3}.db"))
            finally:
                conn_fresh.close()
                conn_upg.close()

    def test_higher_schema_version_than_code_is_rejected_on_startup(self) -> None:
        future_ver = LATEST_SCHEMA_VERSION + 1
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            future_db = root / f"future_v{future_ver}.db"
            conn = sqlite3.connect(str(future_db))
            try:
                apply_migrations(conn)
                conn.execute(
                    "INSERT INTO schema_version (version, name, applied_at) VALUES (?, ?, 1750000000)",
                    (future_ver, f"v{future_ver}_future"),
                )
                conn.commit()
            finally:
                conn.close()

            with self.assertRaisesRegex(
                RuntimeError,
                "数据库版本高于代码版本，请升级代码或从备份恢复",
            ):
                SQLiteDatabase(future_db)

            # 拒绝启动时不得篡改版本号，也不得产生备份文件
            self.assertFalse((root / "backups").exists())
            check_conn = sqlite3.connect(str(future_db))
            try:
                self.assertEqual(get_schema_version(check_conn), future_ver)
                backup_copy = root / "manual_check.bak"
                backup_database(check_conn, backup_copy)
                self.assertTrue(backup_copy.is_file())
            finally:
                check_conn.close()

    def test_step_breaking_transaction_via_executescript_is_rejected(self) -> None:
        def _bad_executescript_step(conn: sqlite3.Connection) -> None:
            conn.executescript("CREATE TABLE bad_step_tbl (id INTEGER PRIMARY KEY);")

        bad_steps = (
            *MIGRATION_STEPS,
            MigrationStep(
                LATEST_SCHEMA_VERSION + 1,
                "v_bad_executescript",
                _bad_executescript_step,
            ),
        )
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "guard.db"
            _create_v060_sample_db(db_path)
            conn = sqlite3.connect(str(db_path))
            try:
                self.assertEqual(apply_migrations(conn), LATEST_SCHEMA_VERSION)
                with self.assertRaisesRegex(RuntimeError, "破坏了事务原子性"):
                    apply_migrations(conn, steps=bad_steps)
                self.assertEqual(get_schema_version(conn), LATEST_SCHEMA_VERSION)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
