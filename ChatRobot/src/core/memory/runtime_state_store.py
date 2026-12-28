"""跨重启风控运行态与实弹出站幂等意图子仓库（schema v6）。

职责与边界：
- 管理 `scope_runtime_state` 表（冷却截止时间、熔断截止时间、连续失败计数、本地日配额与单线程轮次），
  并提供单 SQLite 事务原子双行写回 `save_risk_states(global_state, thread_state)`；
- 管理 `outbound_intents` 表（宁缺毋重的 `INSERT OR IGNORE` 幂等预占、终态回填与重启遗留 `pending -> aborted` 恢复）；
- 仅持久化平台无关的标准三段式 `session_id`、UTC 墙钟秒时间戳、本地日历日 `YYYY-MM-DD` 与脱敏原因/错误类别，
  不负责风控决策计算（由 `core/simulation` 纯函数 Reducer 负责），不保存任何平台原生线程字段或敏感凭证；
- 对外入口：`RISK_GLOBAL_FEED_NAME`、`MAX_TRIP_REASON_CHARS`、`make_risk_global_session_id`、
  `ScopeRuntimeState`、`OutboundIntentStatus`、`OutboundIntent`、`OutboundClaimResult`、
  `RuntimeStateRepository`。
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum

from core.identifiers import (
    ExternalMessageIdInput,
    SessionId,
    extract_platform,
    make_feed_session_id,
    normalize_external_message_id,
    normalize_session_id,
)
from core.memory.database import BaseRepository

RISK_GLOBAL_FEED_NAME: str = "risk_global"
MAX_TRIP_REASON_CHARS: int = 120
MAX_ERROR_CATEGORY_CHARS: int = 64
MAX_EXTERNAL_REF_CHARS: int = 128
MAX_INTENT_KEY_CHARS: int = 160

_PLATFORM_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_LOCAL_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CONTROL_WS_RE = re.compile(r"[\r\n\t\x00-\x1f\x7f]+")
_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b(cookie|set-cookie|authorization|bearer|api[_-]?key|secret|password|"
    r"access[_-]?token|refresh[_-]?token|sessdata)\s*([:=])\s*[^\s;,\"']+"
)


def make_risk_global_session_id(platform: str) -> SessionId:
    """构造平台级全局风控运行态槽位的标准会话 ID（`{platform}:feed:risk_global`）。"""
    return make_feed_session_id(platform, RISK_GLOBAL_FEED_NAME)


def _normalize_platform(platform: str) -> str:
    if not isinstance(platform, str):
        raise TypeError("platform 必须为字符串")
    cleaned = platform.strip().lower()
    if not cleaned or not _PLATFORM_NAME_RE.fullmatch(cleaned):
        raise ValueError(f"非法的平台名称: {platform!r}")
    return cleaned


def _normalize_strict_session_id(session_id: SessionId) -> SessionId:
    if isinstance(session_id, bool) or not isinstance(session_id, str):
        raise TypeError("session_id 必须为带平台命名空间的字符串")
    raw = session_id.strip()
    if not raw or raw.count(":") != 2:
        raise ValueError(f"session_id 必须为三段式标准命名空间 ID: {session_id!r}")
    return normalize_session_id(raw)


def _normalize_non_negative_int(field_name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} 必须为整数")
    if value < 0:
        raise ValueError(f"{field_name} 不能为负数: {value}")
    return value


def _normalize_local_date(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("daily_quota_date 必须为字符串")
    cleaned = value.strip()
    if not cleaned:
        return ""
    if not _LOCAL_DATE_RE.fullmatch(cleaned):
        raise ValueError(f"daily_quota_date 必须为本地日历日 YYYY-MM-DD 格式: {value!r}")
    try:
        date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"非法的本地日历日期: {value!r}") from exc
    return cleaned


def _sanitize_text_field(raw: str, *, max_chars: int) -> str:
    if not isinstance(raw, str):
        raise TypeError("文本字段必须为字符串")
    collapsed = _CONTROL_WS_RE.sub(" ", raw).strip()
    if not collapsed:
        return ""
    redacted = _SENSITIVE_KV_RE.sub(r"\1\2[REDACTED]", collapsed)
    return redacted[:max_chars]


def _normalize_intent_key(intent_key: str) -> str:
    if not isinstance(intent_key, str):
        raise TypeError("intent_key 必须为字符串")
    cleaned = intent_key.strip()
    if (
        not cleaned
        or len(cleaned) > MAX_INTENT_KEY_CHARS
        or any(ch.isspace() or ord(ch) < 32 for ch in cleaned)
    ):
        raise ValueError(
            f"intent_key 必须为非空且不含空白/控制字符的幂等键（<={MAX_INTENT_KEY_CHARS} 字）"
        )
    if _SENSITIVE_KV_RE.search(cleaned):
        raise ValueError("intent_key 严禁包含敏感凭证")
    return cleaned


class OutboundIntentStatus(StrEnum):
    """实弹出站意图生命周期状态枚举。"""

    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    ABORTED = "aborted"


@dataclass(frozen=True)
class ScopeRuntimeState:
    """单个标准会话槽位的跨重启持久化风控运行态不可变快照。"""

    session_id: SessionId
    cooldown_until_ts: int = 0
    breaker_open_until_ts: int = 0
    consecutive_failures: int = 0
    last_trip_reason: str = ""
    daily_quota_date: str = ""
    daily_quota_used: int = 0
    thread_turns_used: int = 0
    updated_at: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "session_id", _normalize_strict_session_id(self.session_id))
        object.__setattr__(
            self,
            "cooldown_until_ts",
            _normalize_non_negative_int("cooldown_until_ts", self.cooldown_until_ts),
        )
        object.__setattr__(
            self,
            "breaker_open_until_ts",
            _normalize_non_negative_int("breaker_open_until_ts", self.breaker_open_until_ts),
        )
        object.__setattr__(
            self,
            "consecutive_failures",
            _normalize_non_negative_int("consecutive_failures", self.consecutive_failures),
        )
        object.__setattr__(
            self,
            "last_trip_reason",
            _sanitize_text_field(self.last_trip_reason, max_chars=MAX_TRIP_REASON_CHARS),
        )
        object.__setattr__(
            self,
            "daily_quota_date",
            _normalize_local_date(self.daily_quota_date),
        )
        object.__setattr__(
            self,
            "daily_quota_used",
            _normalize_non_negative_int("daily_quota_used", self.daily_quota_used),
        )
        object.__setattr__(
            self,
            "thread_turns_used",
            _normalize_non_negative_int("thread_turns_used", self.thread_turns_used),
        )
        object.__setattr__(
            self,
            "updated_at",
            _normalize_non_negative_int("updated_at", self.updated_at),
        )


@dataclass(frozen=True)
class OutboundIntent:
    """实弹出站幂等与崩溃防重发意图记录。"""

    intent_key: str
    platform: str
    session_id: SessionId
    status: OutboundIntentStatus
    external_ref: str = ""
    error_category: str = ""
    created_at: int = 0
    updated_at: int = 0

    def __post_init__(self) -> None:
        norm_key = _normalize_intent_key(self.intent_key)
        norm_platform = _normalize_platform(self.platform)
        norm_sid = _normalize_strict_session_id(self.session_id)
        if extract_platform(norm_sid) != norm_platform:
            raise ValueError(
                f"outbound_intent 的 session_id ({norm_sid}) 平台前缀必须与 platform ({norm_platform}) 一致"
            )
        norm_status = OutboundIntentStatus(self.status)
        object.__setattr__(self, "intent_key", norm_key)
        object.__setattr__(self, "platform", norm_platform)
        object.__setattr__(self, "session_id", norm_sid)
        object.__setattr__(self, "status", norm_status)
        object.__setattr__(
            self,
            "external_ref",
            _sanitize_text_field(self.external_ref, max_chars=MAX_EXTERNAL_REF_CHARS),
        )
        object.__setattr__(
            self,
            "error_category",
            _sanitize_text_field(self.error_category, max_chars=MAX_ERROR_CATEGORY_CHARS),
        )
        object.__setattr__(
            self,
            "created_at",
            _normalize_non_negative_int("created_at", self.created_at),
        )
        object.__setattr__(
            self,
            "updated_at",
            _normalize_non_negative_int("updated_at", self.updated_at),
        )


@dataclass(frozen=True)
class OutboundClaimResult:
    """`outbound_intents` 幂等预占结果：`claimed=False` 表示该幂等键已存在并被拒绝重复预占。"""

    claimed: bool
    intent: OutboundIntent


class RuntimeStateRepository(BaseRepository):
    """负责 `scope_runtime_state` 与 `outbound_intents` 的持久化读写与原子事务保证。"""

    @staticmethod
    def _resolve_wall_ts(now_ts: int | None) -> int:
        if now_ts is None:
            return int(time.time())
        return _normalize_non_negative_int("now_ts", now_ts)

    @staticmethod
    def _row_to_runtime_state(row: sqlite3.Row) -> ScopeRuntimeState:
        return ScopeRuntimeState(
            session_id=str(row["session_id"]),
            cooldown_until_ts=int(row["cooldown_until_ts"]),
            breaker_open_until_ts=int(row["breaker_open_until_ts"]),
            consecutive_failures=int(row["consecutive_failures"]),
            last_trip_reason=str(row["last_trip_reason"] or ""),
            daily_quota_date=str(row["daily_quota_date"] or ""),
            daily_quota_used=int(row["daily_quota_used"]),
            thread_turns_used=int(row["thread_turns_used"]),
            updated_at=int(row["updated_at"]),
        )

    @staticmethod
    def _row_to_outbound_intent(row: sqlite3.Row) -> OutboundIntent:
        return OutboundIntent(
            intent_key=str(row["intent_key"]),
            platform=str(row["platform"]),
            session_id=str(row["session_id"]),
            status=OutboundIntentStatus(str(row["status"])),
            external_ref=str(row["external_ref"] or ""),
            error_category=str(row["error_category"] or ""),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )

    # === 1. scope_runtime_state 读写与单事务双行原子写回 ===
    def get_state(self, session_id: SessionId) -> ScopeRuntimeState | None:
        """读取指定 `session_id` 的运行态记录；未落盘时返回 `None`。"""
        norm_sid = _normalize_strict_session_id(session_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM scope_runtime_state WHERE session_id = ?",
                (norm_sid,),
            ).fetchone()
        return self._row_to_runtime_state(row) if row is not None else None

    def get_or_default(self, session_id: SessionId) -> ScopeRuntimeState:
        """读取指定 `session_id` 的运行态记录；不存在时返回零值默认快照（不提前写入空行）。"""
        norm_sid = _normalize_strict_session_id(session_id)
        existing = self.get_state(norm_sid)
        return existing if existing is not None else ScopeRuntimeState(session_id=norm_sid)

    def get_risk_states(
        self,
        global_session_id: SessionId,
        thread_session_id: SessionId | None = None,
    ) -> tuple[ScopeRuntimeState, ScopeRuntimeState | None]:
        """在同一读锁下获取平台全局风控运行态与可选单线程运行态（缺失时补零值默认快照）。"""
        norm_global = _normalize_strict_session_id(global_session_id)
        norm_thread = (
            _normalize_strict_session_id(thread_session_id)
            if thread_session_id is not None
            else None
        )
        with self._lock:
            global_row = self._conn.execute(
                "SELECT * FROM scope_runtime_state WHERE session_id = ?",
                (norm_global,),
            ).fetchone()
            global_state = (
                self._row_to_runtime_state(global_row)
                if global_row is not None
                else ScopeRuntimeState(session_id=norm_global)
            )
            if norm_thread is None:
                return global_state, None
            thread_row = self._conn.execute(
                "SELECT * FROM scope_runtime_state WHERE session_id = ?",
                (norm_thread,),
            ).fetchone()
            thread_state = (
                self._row_to_runtime_state(thread_row)
                if thread_row is not None
                else ScopeRuntimeState(session_id=norm_thread)
            )
            return global_state, thread_state

    def _prepare_state_for_write(
        self,
        state: ScopeRuntimeState,
        *,
        now_ts: int | None,
        fallback_now: int,
    ) -> ScopeRuntimeState:
        if not isinstance(state, ScopeRuntimeState):
            raise TypeError("state 必须为 ScopeRuntimeState 实例")
        if now_ts is not None:
            return replace(state, updated_at=now_ts)
        if state.updated_at > 0:
            return state
        return replace(state, updated_at=fallback_now)

    def _upsert_state_in_tx(self, state: ScopeRuntimeState) -> None:
        self._conn.execute(
            """
            INSERT INTO scope_runtime_state (
                session_id,
                cooldown_until_ts,
                breaker_open_until_ts,
                consecutive_failures,
                last_trip_reason,
                daily_quota_date,
                daily_quota_used,
                thread_turns_used,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                cooldown_until_ts = excluded.cooldown_until_ts,
                breaker_open_until_ts = excluded.breaker_open_until_ts,
                consecutive_failures = excluded.consecutive_failures,
                last_trip_reason = excluded.last_trip_reason,
                daily_quota_date = excluded.daily_quota_date,
                daily_quota_used = excluded.daily_quota_used,
                thread_turns_used = excluded.thread_turns_used,
                updated_at = excluded.updated_at
            """,
            (
                state.session_id,
                state.cooldown_until_ts,
                state.breaker_open_until_ts,
                state.consecutive_failures,
                state.last_trip_reason,
                state.daily_quota_date,
                state.daily_quota_used,
                state.thread_turns_used,
                state.updated_at,
            ),
        )

    def save_state(
        self,
        state: ScopeRuntimeState,
        *,
        now_ts: int | None = None,
    ) -> ScopeRuntimeState:
        """写入或更新单条 `ScopeRuntimeState` 记录。"""
        saved_global, _ = self.save_risk_states(state, None, now_ts=now_ts)
        return saved_global

    def save_risk_states(
        self,
        global_state: ScopeRuntimeState,
        thread_state: ScopeRuntimeState | None = None,
        *,
        now_ts: int | None = None,
    ) -> tuple[ScopeRuntimeState, ScopeRuntimeState | None]:
        """在单个 SQLite 事务中原子写入平台全局运行态与可选单线程运行态（任一失败整事务回滚）。"""
        explicit_now = self._resolve_wall_ts(now_ts) if now_ts is not None else None
        fallback_now = explicit_now if explicit_now is not None else int(time.time())

        prepared_global = self._prepare_state_for_write(
            global_state,
            now_ts=explicit_now,
            fallback_now=fallback_now,
        )
        prepared_thread = (
            self._prepare_state_for_write(
                thread_state,
                now_ts=explicit_now,
                fallback_now=fallback_now,
            )
            if thread_state is not None
            else None
        )
        if prepared_thread is not None and prepared_thread.session_id == prepared_global.session_id:
            raise ValueError(
                f"global_state 与 thread_state 的 session_id 不得相同: {prepared_global.session_id!r}"
            )

        with self._lock:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._upsert_state_in_tx(prepared_global)
                if prepared_thread is not None:
                    self._upsert_state_in_tx(prepared_thread)
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        return prepared_global, prepared_thread

    # === 2. outbound_intents 幂等预占、终态标记与崩溃恢复 ===
    def get_outbound_intent(self, intent_key: str) -> OutboundIntent | None:
        """按幂等键查询出站意图记录；不存在时返回 `None`。"""
        norm_key = _normalize_intent_key(intent_key)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM outbound_intents WHERE intent_key = ?",
                (norm_key,),
            ).fetchone()
        return self._row_to_outbound_intent(row) if row is not None else None

    def list_outbound_intents(
        self,
        *,
        platform: str | None = None,
        session_id: SessionId | None = None,
        status: OutboundIntentStatus | str | None = None,
        limit: int = 50,
    ) -> list[OutboundIntent]:
        """按平台、会话或状态筛选出站意图记录（按创建时间倒序）。"""
        clauses: list[str] = []
        params: list[object] = []
        if platform is not None:
            clauses.append("platform = ?")
            params.append(_normalize_platform(platform))
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(_normalize_strict_session_id(session_id))
        if status is not None:
            clauses.append("status = ?")
            params.append(OutboundIntentStatus(status).value)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))

        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM outbound_intents
                {where_sql}
                ORDER BY created_at DESC, intent_key ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._row_to_outbound_intent(r) for r in rows]

    def claim_outbound_intent(
        self,
        *,
        intent_key: str,
        platform: str,
        session_id: SessionId,
        now_ts: int | None = None,
    ) -> OutboundClaimResult:
        """在独立事务中以 `INSERT OR IGNORE` 预占实弹出站意图（宁缺毋重）。

        - 首次预占成功写入 `status='pending'` 并返回 `claimed=True`；
        - 若 `intent_key` 已存在（无论现存状态为 `pending`、`sent`、`aborted` 还是 `failed`），
          均不改写原记录，直接返回 `claimed=False` 与现存快照。
        """
        ts = self._resolve_wall_ts(now_ts)
        candidate = OutboundIntent(
            intent_key=intent_key,
            platform=platform,
            session_id=session_id,
            status=OutboundIntentStatus.PENDING,
            external_ref="",
            error_category="",
            created_at=ts,
            updated_at=ts,
        )

        with self._lock:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO outbound_intents (
                        intent_key,
                        platform,
                        session_id,
                        status,
                        external_ref,
                        error_category,
                        created_at,
                        updated_at
                    ) VALUES (?, ?, ?, ?, '', '', ?, ?)
                    """,
                    (
                        candidate.intent_key,
                        candidate.platform,
                        candidate.session_id,
                        OutboundIntentStatus.PENDING.value,
                        candidate.created_at,
                        candidate.updated_at,
                    ),
                )
                claimed = cursor.rowcount == 1
                row = self._conn.execute(
                    "SELECT * FROM outbound_intents WHERE intent_key = ?",
                    (candidate.intent_key,),
                ).fetchone()
                if row is None:
                    raise RuntimeError(
                        f"预占 outbound_intent 后未能读取记录: {candidate.intent_key}"
                    )
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        return OutboundClaimResult(claimed=claimed, intent=self._row_to_outbound_intent(row))

    def _transition_pending_intent(
        self,
        intent_key: str,
        *,
        target_status: OutboundIntentStatus,
        external_ref: str,
        error_category: str,
        now_ts: int | None,
    ) -> OutboundIntent:
        norm_key = _normalize_intent_key(intent_key)
        clean_ref = _sanitize_text_field(external_ref, max_chars=MAX_EXTERNAL_REF_CHARS)
        clean_err = _sanitize_text_field(error_category, max_chars=MAX_ERROR_CATEGORY_CHARS)
        ts = self._resolve_wall_ts(now_ts)

        with self._lock:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM outbound_intents WHERE intent_key = ?",
                    (norm_key,),
                ).fetchone()
                if row is None:
                    raise LookupError(f"outbound_intent 不存在: {norm_key!r}")
                current = self._row_to_outbound_intent(row)
                if current.status is not OutboundIntentStatus.PENDING:
                    raise ValueError(
                        f"outbound_intent {norm_key!r} 已处于终态 {current.status.value!r}，禁止二次流转"
                    )
                self._conn.execute(
                    """
                    UPDATE outbound_intents
                    SET status = ?,
                        external_ref = ?,
                        error_category = ?,
                        updated_at = ?
                    WHERE intent_key = ? AND status = ?
                    """,
                    (
                        target_status.value,
                        clean_ref,
                        clean_err,
                        ts,
                        norm_key,
                        OutboundIntentStatus.PENDING.value,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        return replace(
            current,
            status=target_status,
            external_ref=clean_ref,
            error_category=clean_err,
            updated_at=ts,
        )

    def mark_outbound_sent(
        self,
        intent_key: str,
        *,
        external_ref: ExternalMessageIdInput = None,
        now_ts: int | None = None,
    ) -> OutboundIntent:
        """将已预占的 `pending` 意图标记为 `sent`，并回填规范化后的外部消息引用。"""
        norm_ref = normalize_external_message_id(external_ref) or ""
        return self._transition_pending_intent(
            intent_key,
            target_status=OutboundIntentStatus.SENT,
            external_ref=norm_ref,
            error_category="",
            now_ts=now_ts,
        )

    def mark_outbound_failed(
        self,
        intent_key: str,
        *,
        error_category: str,
        now_ts: int | None = None,
    ) -> OutboundIntent:
        """将已预占的 `pending` 意图标记为 `failed`，记录脱敏错误类别。"""
        clean_err = _sanitize_text_field(error_category, max_chars=MAX_ERROR_CATEGORY_CHARS)
        if not clean_err:
            raise ValueError("mark_outbound_failed 必须提供非空脱敏 error_category")
        return self._transition_pending_intent(
            intent_key,
            target_status=OutboundIntentStatus.FAILED,
            external_ref="",
            error_category=clean_err,
            now_ts=now_ts,
        )

    def mark_outbound_aborted(
        self,
        intent_key: str,
        *,
        error_category: str = "crash_uncertain",
        now_ts: int | None = None,
    ) -> OutboundIntent:
        """将单条 `pending` 意图标记为 `aborted`。"""
        clean_err = _sanitize_text_field(error_category, max_chars=MAX_ERROR_CATEGORY_CHARS)
        if not clean_err:
            raise ValueError("mark_outbound_aborted 必须提供非空脱敏 error_category")
        return self._transition_pending_intent(
            intent_key,
            target_status=OutboundIntentStatus.ABORTED,
            external_ref="",
            error_category=clean_err,
            now_ts=now_ts,
        )

    def abort_pending_intents(
        self,
        *,
        platform: str | None = None,
        error_category: str = "crash_uncertain",
        now_ts: int | None = None,
    ) -> list[OutboundIntent]:
        """重启恢复：将遗留 `pending` 出站意图在单事务内批量标记为 `aborted` 并返回被中止的记录列表。"""
        norm_platform = _normalize_platform(platform) if platform is not None else None
        clean_err = _sanitize_text_field(error_category, max_chars=MAX_ERROR_CATEGORY_CHARS)
        if not clean_err:
            raise ValueError("abort_pending_intents 必须提供非空脱敏 error_category")
        ts = self._resolve_wall_ts(now_ts)

        where_clauses = ["status = ?"]
        where_params: list[object] = [OutboundIntentStatus.PENDING.value]
        if norm_platform is not None:
            where_clauses.append("platform = ?")
            where_params.append(norm_platform)
        where_sql = " AND ".join(where_clauses)

        with self._lock:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    f"""
                    SELECT * FROM outbound_intents
                    WHERE {where_sql}
                    ORDER BY created_at ASC, intent_key ASC
                    """,
                    where_params,
                ).fetchall()
                if not rows:
                    self._conn.execute("COMMIT")
                    return []
                pending_items = [self._row_to_outbound_intent(r) for r in rows]
                self._conn.execute(
                    f"""
                    UPDATE outbound_intents
                    SET status = ?,
                        error_category = ?,
                        updated_at = ?
                    WHERE {where_sql}
                    """,
                    [
                        OutboundIntentStatus.ABORTED.value,
                        clean_err,
                        ts,
                        *where_params,
                    ],
                )
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        return [
            replace(
                item,
                status=OutboundIntentStatus.ABORTED,
                error_category=clean_err,
                updated_at=ts,
            )
            for item in pending_items
        ]
