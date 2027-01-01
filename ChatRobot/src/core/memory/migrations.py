"""有序、逐步骤原子提交、升级前自动备份的 SQLite 增量架构迁移执行器。

职责与边界：
- 负责 `schema_version` 版本追踪、步骤严格递增校验、升级前在线备份与轮转（保留最近 3 份）、
  每步独立事务原子提交与失败单步回滚，以及过旧/过高版本数据库的启动保护；
- 是 `core/memory` 全量表结构与索引 DDL 的唯一承载位置（`database.py` 不再持有任何 DDL）；
- 不负责业务数据读写、跨进程连接池管理或实例文件权限管理；
- 对外入口：`LATEST_SCHEMA_VERSION`、`MigrationStep`、`MIGRATION_STEPS`、
  `validate_migration_steps`、`apply_migrations`、`get_schema_version`、
  `backup_database`、`restore_database_backup`。
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from core.path_policy import (
    DEFAULT_DB_STEM,
    build_migration_backup_path,
    format_backup_timestamp,
    normalize_path,
    resolve_backup_dir,
)

logger = logging.getLogger(__name__)

MINIMUM_SUPPORTED_SCHEMA_VERSION: int = 5
MAX_MIGRATION_BACKUPS: int = 3

_SCHEMA_VERSION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at INTEGER NOT NULL
)
"""

# v5 基线全量 DDL（合并原 database.py _CORE_SCHEMA_SQL 与 migrations.py _V5_FULL_SCHEMA_SQL；
# 逐条 execute 执行，严禁使用会隐式提交事务的 executescript）。
_V5_BASELINE_DDL_STATEMENTS: tuple[str, ...] = (
    """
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
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_messages_session_time
        ON messages (session_id, created_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_messages_session_id
        ON messages (session_id, id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_messages_session_msgid
        ON messages (session_id, message_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS session_meta (
        session_id TEXT PRIMARY KEY,
        last_growth_msg_id INTEGER NOT NULL DEFAULT 0,
        last_owner_mem_msg_id INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_profiles (
        session_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        nickname TEXT NOT NULL,
        memo TEXT NOT NULL DEFAULT '',
        traits TEXT NOT NULL DEFAULT '',
        updated_at INTEGER NOT NULL,
        PRIMARY KEY (session_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_relations (
        session_id TEXT NOT NULL,
        user_a TEXT NOT NULL,
        user_b TEXT NOT NULL,
        relation TEXT NOT NULL,
        updated_at INTEGER NOT NULL,
        PRIMARY KEY (session_id, user_a, user_b)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_relations_session
        ON user_relations (session_id, updated_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS summaries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        start_time INTEGER NOT NULL,
        end_time INTEGER NOT NULL,
        summary_text TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_summaries_session_time
        ON summaries (session_id, created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS image_cache (
        sha256 TEXT PRIMARY KEY,
        caption TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS session_memes (
        session_id TEXT NOT NULL,
        keyword TEXT NOT NULL,
        meaning TEXT NOT NULL,
        auto_trigger INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER NOT NULL,
        PRIMARY KEY (session_id, keyword)
    )
    """,
    """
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
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_owner_memories_lookup
        ON owner_memories (owner_id, share_in_group, updated_at DESC)
    """,
    """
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
    )
    """,
    """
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
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_self_timeline_time
        ON self_timeline (timestamp DESC, id DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_self_timeline_type
        ON self_timeline (event_type, timestamp DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS interests (
        topic TEXT PRIMARY KEY,
        score REAL NOT NULL DEFAULT 50.0,
        origin_type TEXT NOT NULL DEFAULT 'group_chat',
        origin_note TEXT NOT NULL DEFAULT '',
        stance_note TEXT NOT NULL DEFAULT '',
        last_mentioned_ts INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_interests_score
        ON interests (score DESC, updated_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS media_cache (
        cache_key TEXT PRIMARY KEY,
        payload_json TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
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
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS identity_links_active_user_uq
        ON identity_links (platform, user_id)
        WHERE revoked_at IS NULL
    """,
    """
    CREATE INDEX IF NOT EXISTS identity_links_identity_idx
        ON identity_links (identity_id, updated_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS identity_links_lookup_idx
        ON identity_links (platform, user_id, revoked_at)
    """,
)

# v6 公域风控内核增量 DDL（跨重启运行态槽位与实弹出站幂等日志；
# 逐条 execute 执行，严禁使用 executescript）。
_V6_PUBLIC_RISK_KERNEL_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS scope_runtime_state (
        session_id TEXT PRIMARY KEY,
        cooldown_until_ts INTEGER NOT NULL DEFAULT 0,
        breaker_open_until_ts INTEGER NOT NULL DEFAULT 0,
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        last_trip_reason TEXT NOT NULL DEFAULT '',
        daily_quota_date TEXT NOT NULL DEFAULT '',
        daily_quota_used INTEGER NOT NULL DEFAULT 0,
        thread_turns_used INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS outbound_intents (
        intent_key TEXT PRIMARY KEY,
        platform TEXT NOT NULL,
        session_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed', 'aborted')),
        external_ref TEXT NOT NULL DEFAULT '',
        error_category TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outbound_intents_status_time
        ON outbound_intents (platform, status, created_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_outbound_intents_session
        ON outbound_intents (session_id, created_at DESC)
    """,
)


@dataclass(frozen=True)
class MigrationStep:
    """单个有序增量迁移步骤（在独立事务内执行，不得调用 `executescript` 或手动 `commit`）。"""

    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]


def _apply_v5_baseline(conn: sqlite3.Connection) -> None:
    """执行 v5 基线全部核心表与索引建表语句。"""
    for statement in _V5_BASELINE_DDL_STATEMENTS:
        conn.execute(statement)


def _apply_v6_public_risk_kernel(conn: sqlite3.Connection) -> None:
    """执行 v6 公域风控运行态与出站幂等意图日志增量建表语句。"""
    for statement in _V6_PUBLIC_RISK_KERNEL_DDL_STATEMENTS:
        conn.execute(statement)


_V7_GLOBAL_STATE_COLUMN_SPECS: tuple[tuple[str, str], ...] = (
    ("mood_fast", "REAL NOT NULL DEFAULT 0.0"),
    ("mood_slow", "REAL NOT NULL DEFAULT 60.0"),
    ("activity_mode_since", "INTEGER NOT NULL DEFAULT 0"),
)


def _apply_v7_dual_scale_state(conn: sqlite3.Connection) -> None:
    """执行 v7 双尺度状态内核增量列扩展与 v6 -> v7 无损回填。"""
    existing_cols = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(global_state)").fetchall()
    }
    for col_name, col_ddl in _V7_GLOBAL_STATE_COLUMN_SPECS:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE global_state ADD COLUMN {col_name} {col_ddl}")
    conn.execute(
        """
        UPDATE global_state
        SET mood_slow = mood,
            mood_fast = 0.0,
            activity_mode_since = CASE
                WHEN activity_mode_since > 0 THEN activity_mode_since
                WHEN updated_at > 0 THEN updated_at
                ELSE 0
            END
        WHERE id = 1
        """
    )


_V8_LIVING_MEMORY_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS memory_candidates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        subject_user_id TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT 'fact',
        content TEXT NOT NULL,
        source_message_ids TEXT NOT NULL DEFAULT '[]',
        source_memory_ids TEXT NOT NULL DEFAULT '[]',
        evidence_count INTEGER NOT NULL DEFAULT 1,
        first_seen_at INTEGER NOT NULL,
        last_seen_at INTEGER NOT NULL,
        confidence REAL NOT NULL DEFAULT 0.5,
        affect_intensity REAL NOT NULL DEFAULT 0.0,
        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'needs_approval', 'promoted', 'rejected', 'expired')),
        expires_at INTEGER,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_memory_candidates_scope_status
        ON memory_candidates (session_id, status, updated_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS deep_memories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        subject_user_id TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT 'fact',
        content TEXT NOT NULL,
        source_candidate_id INTEGER,
        source_memory_ids TEXT NOT NULL DEFAULT '[]',
        affect_intensity REAL NOT NULL DEFAULT 0.0,
        recall_count INTEGER NOT NULL DEFAULT 0,
        retention_weight REAL NOT NULL DEFAULT 1.0,
        last_confirmed_at INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked', 'expired')),
        expires_at INTEGER,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_deep_memories_scope_active
        ON deep_memories (session_id, status, retention_weight DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_deep_memories_subject
        ON deep_memories (subject_user_id, status)
    """,
    """
    CREATE TABLE IF NOT EXISTS prospective_notes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        target_user_id TEXT NOT NULL DEFAULT '',
        topic_hint TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL,
        source_message_id INTEGER,
        status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'done', 'expired', 'revoked')),
        expires_at INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_prospective_notes_scope_status
        ON prospective_notes (session_id, status, expires_at ASC)
    """,
    """
    CREATE TABLE IF NOT EXISTS relation_state (
        session_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        familiarity REAL NOT NULL DEFAULT 0.0,
        affinity REAL NOT NULL DEFAULT 0.0,
        recent_friction REAL NOT NULL DEFAULT 0.0,
        interaction_count INTEGER NOT NULL DEFAULT 0,
        last_interacted_at INTEGER NOT NULL DEFAULT 0,
        updated_at INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (session_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_tombstones (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_table TEXT NOT NULL,
        target_id TEXT NOT NULL,
        content_hash TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        deleted_by TEXT NOT NULL DEFAULT '',
        created_at INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_memory_tombstones_target
        ON memory_tombstones (target_table, target_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_memory_tombstones_hash
        ON memory_tombstones (content_hash)
    """,
)

_V8_SUMMARIES_COLUMN_SPECS: tuple[tuple[str, str], ...] = (
    ("covered_start_id", "INTEGER"),
    ("covered_end_id", "INTEGER"),
)


def _apply_v8_living_memory(conn: sqlite3.Connection) -> None:
    """执行 v8 隐私膜与活体记忆增量建表，并幂等扩展 summaries 覆盖消息 ID 区间列。"""
    for statement in _V8_LIVING_MEMORY_DDL_STATEMENTS:
        conn.execute(statement)
    existing_cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(summaries)").fetchall()}
    for col_name, col_ddl in _V8_SUMMARIES_COLUMN_SPECS:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE summaries ADD COLUMN {col_name} {col_ddl}")


_V9_LONG_RUN_BUDGET_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS token_budget_daily (
        local_date TEXT PRIMARY KEY,
        used_tokens INTEGER NOT NULL DEFAULT 0 CHECK (used_tokens >= 0),
        reserved_tokens INTEGER NOT NULL DEFAULT 0 CHECK (reserved_tokens >= 0),
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS token_budget_claims (
        claim_id TEXT PRIMARY KEY,
        local_date TEXT NOT NULL,
        priority TEXT NOT NULL CHECK (priority IN ('background', 'group', 'owner_dm')),
        task_type TEXT NOT NULL,
        reserved_tokens INTEGER NOT NULL CHECK (reserved_tokens >= 0),
        actual_tokens INTEGER NOT NULL DEFAULT 0 CHECK (actual_tokens >= 0),
        status TEXT NOT NULL CHECK (status IN ('reserved', 'settled', 'released', 'aborted')),
        created_at INTEGER NOT NULL,
        settled_at INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_token_budget_claims_date_status
        ON token_budget_claims (local_date, status)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_token_budget_claims_status_created
        ON token_budget_claims (status, created_at ASC)
    """,
    """
    CREATE TABLE IF NOT EXISTS scheduler_runtime_state (
        state_key TEXT PRIMARY KEY,
        payload_json TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
)


def _apply_v9_long_run_budget(conn: sqlite3.Connection) -> None:
    """执行 v9 独立 Token 预算与通用窄 JSON 调度运行态增量建表语句。"""
    for statement in _V9_LONG_RUN_BUDGET_DDL_STATEMENTS:
        conn.execute(statement)


_V10_GLOBAL_STATE_COLUMN_SPECS: tuple[tuple[str, str], ...] = (
    ("affect_flavors_json", "TEXT NOT NULL DEFAULT '{}'"),
)


def _apply_v10_affect_flavors_column(conn: sqlite3.Connection) -> None:
    """执行 v10 8 维情绪味道窄字段增量迁移（幂等增列 `global_state.affect_flavors_json`）。"""
    existing_cols = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(global_state)").fetchall()
    }
    for col_name, col_ddl in _V10_GLOBAL_STATE_COLUMN_SPECS:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE global_state ADD COLUMN {col_name} {col_ddl}")


def validate_migration_steps(steps: Sequence[MigrationStep]) -> tuple[MigrationStep, ...]:
    """校验迁移步骤列表非空、名称有效且版本号严格单调递增（禁止重复或乱序）。"""
    normalized = tuple(steps)
    if not normalized:
        raise ValueError("迁移步骤列表不能为空")

    prev_version = 0
    for step in normalized:
        if isinstance(step.version, bool) or not isinstance(step.version, int) or step.version <= 0:
            raise ValueError(f"迁移步骤版本号必须为正整数: {step.version!r}")
        if not str(step.name or "").strip():
            raise ValueError(f"迁移步骤 v{step.version} 缺少有效名称")
        if not callable(step.apply):
            raise ValueError(f"迁移步骤 v{step.version} ({step.name}) 的 apply 必须可调用")
        if step.version <= prev_version:
            raise ValueError(
                f"迁移步骤版本号必须严格递增且不得重复: 发现 v{step.version} 跟在 v{prev_version} 之后"
            )
        prev_version = step.version
    return normalized


_PRODUCTION_MIGRATION_STEPS: tuple[MigrationStep, ...] = (
    MigrationStep(
        version=5,
        name="v5_identity_links_external_message_id",
        apply=_apply_v5_baseline,
    ),
    MigrationStep(
        version=6,
        name="v6_public_risk_kernel_runtime_state",
        apply=_apply_v6_public_risk_kernel,
    ),
    MigrationStep(
        version=7,
        name="v7_dual_scale_state_kernel",
        apply=_apply_v7_dual_scale_state,
    ),
    MigrationStep(
        version=8,
        name="v8_privacy_membrane_living_memory",
        apply=_apply_v8_living_memory,
    ),
    MigrationStep(
        version=9,
        name="v9_token_budget_and_scheduler_state",
        apply=_apply_v9_long_run_budget,
    ),
    MigrationStep(
        version=10,
        name="v10_affect_flavors_column",
        apply=_apply_v10_affect_flavors_column,
    ),
)

# 模块加载时立即校验生产迁移链并推导最新版本号
MIGRATION_STEPS: tuple[MigrationStep, ...] = validate_migration_steps(_PRODUCTION_MIGRATION_STEPS)
LATEST_SCHEMA_VERSION: int = MIGRATION_STEPS[-1].version


def get_schema_version(conn: sqlite3.Connection) -> int:
    """查询当前数据库的最新 `schema_version`（未初始化时返回 0）。"""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    if row is None:
        return 0
    ver_row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return int(ver_row[0]) if ver_row and ver_row[0] is not None else 0


def backup_database(conn: sqlite3.Connection, backup_path: Path) -> None:
    """通过 `sqlite3.Connection.backup()` 创建一致性在线备份（兼容 WAL 模式）。"""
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
    """从外部 SQLite 备份文件无损恢复至当前连接。"""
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


def _resolve_backup_location(
    conn: sqlite3.Connection,
    backup_dir: Path | str | None,
) -> tuple[Path, str] | None:
    """解析升级前备份目录与数据库文件名前缀；纯内存库且未指定 `backup_dir` 时返回 `None`。"""
    db_file_str = ""
    for row in conn.execute("PRAGMA database_list").fetchall():
        if str(row[1]) == "main":
            db_file_str = str(row[2] or "").strip()
            break

    if db_file_str:
        return resolve_backup_dir(db_file_str, backup_dir=backup_dir)

    if backup_dir is not None and str(backup_dir).strip():
        return normalize_path(backup_dir), DEFAULT_DB_STEM

    return None


def _create_pre_upgrade_backup(
    conn: sqlite3.Connection,
    *,
    current_version: int,
    target_version: int,
    backup_dir: Path | str | None,
    max_backups: int = MAX_MIGRATION_BACKUPS,
) -> Path | None:
    """对已有数据的数据库执行升级前在线备份，并按时间顺序仅保留最近 `max_backups` 份。"""
    location = _resolve_backup_location(conn, backup_dir)
    if location is None:
        return None
    target_dir, db_stem = location
    target_dir.mkdir(parents=True, exist_ok=True)

    ts_label = format_backup_timestamp()
    candidate = build_migration_backup_path(
        target_dir,
        db_stem,
        current_version,
        target_version,
        timestamp=ts_label,
    )
    seq = 1
    while candidate.exists():
        candidate = build_migration_backup_path(
            target_dir,
            db_stem,
            current_version,
            target_version,
            timestamp=ts_label,
            seq=seq,
        )
        seq += 1

    if conn.in_transaction:
        conn.execute("COMMIT")
    backup_database(conn, candidate)
    logger.info(
        "SQLite 升级前已自动备份 (v%d -> v%d): %s",
        current_version,
        target_version,
        candidate,
    )

    keep = max(1, int(max_backups))
    existing_backups = sorted(target_dir.glob(f"{db_stem}_*_from_v*_to_v*.db"))
    while len(existing_backups) > keep:
        oldest = existing_backups.pop(0)
        try:
            oldest.unlink()
        except OSError as exc:
            logger.warning("清理旧迁移备份失败 (%s): %s", oldest, exc)

    return candidate


def apply_migrations(
    conn: sqlite3.Connection,
    *,
    steps: Sequence[MigrationStep] | None = None,
    backup_dir: Path | str | None = None,
) -> int:
    """有序、幂等地将数据库迁移至最新架构版本。

    - 全新库（`current == 0`）：不创建备份，按序在独立事务中执行全部步骤；
    - 已淘汰旧库（`0 < current < 5`）：拒绝并抛出 `RuntimeError`；
    - 数据库版本高于代码版本（`current > latest`）：拒绝启动并抛出 `RuntimeError`；
    - 已有库升级（`current >= 5` 且存在待执行步骤）：先自动备份到 `backups/`（最多保留 3 份），
      再逐步骤独立事务提交；某步失败仅回滚该步，之前已提交步骤保持有效。
    """
    validated_steps = MIGRATION_STEPS if steps is None else validate_migration_steps(steps)
    latest_version = validated_steps[-1].version

    if conn.in_transaction:
        conn.execute("COMMIT")
    conn.execute(_SCHEMA_VERSION_TABLE_SQL)
    if conn.in_transaction:
        conn.execute("COMMIT")

    current = get_schema_version(conn)

    if 0 < current < MINIMUM_SUPPORTED_SCHEMA_VERSION:
        raise RuntimeError(
            f"不支持已淘汰的 SQLite schema_version={current}"
            f"（当前最低要求 v{MINIMUM_SUPPORTED_SCHEMA_VERSION}）。"
        )

    if current > latest_version:
        raise RuntimeError(
            f"数据库版本高于代码版本，请升级代码或从备份恢复"
            f"（当前数据库 v{current}，代码最高支持 v{latest_version}）。"
        )

    pending_steps = [step for step in validated_steps if step.version > current]
    if not pending_steps:
        return current

    if current >= MINIMUM_SUPPORTED_SCHEMA_VERSION:
        _create_pre_upgrade_backup(
            conn,
            current_version=current,
            target_version=pending_steps[-1].version,
            backup_dir=backup_dir,
        )

    for step in pending_steps:
        if conn.in_transaction:
            conn.execute("COMMIT")
        conn.execute("BEGIN IMMEDIATE")
        try:
            step.apply(conn)
            if not conn.in_transaction:
                raise RuntimeError(
                    f"迁移步骤 v{step.version} ({step.name}) 破坏了事务原子性"
                    "（步骤内部不得调用 executescript 或手动 commit）。"
                )
            applied_at = int(time.time())
            conn.execute(
                """
                INSERT INTO schema_version (version, name, applied_at)
                VALUES (?, ?, ?)
                """,
                (step.version, step.name, applied_at),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    return pending_steps[-1].version
