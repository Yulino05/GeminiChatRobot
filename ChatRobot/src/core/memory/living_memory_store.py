"""活体记忆、前瞻小纸条、确定性数值关系与防复活墓碑子仓库（schema v8）。

职责与边界：
- 管理 `memory_candidates`、`deep_memories`、`prospective_notes`、`relation_state` 与 `memory_tombstones` 五张表；
- 强制公域写隔离：`relation_state`、`prospective_notes` 与 `memory_candidates` 仅允许非公域 `group`/`dm` 会话写入；
- 维护前瞻小纸条单域活跃上限（<=5 条）与 TTL 钳制（3~7 天），以及撤回与墓碑同事务原子落盘和查询过滤；
- 不调用任何 LLM，不跨会话召回小纸条或深层记忆；
- 对外入口：`MemoryCandidate`、`DeepMemory`、`ProspectiveNote`、`RelationState`、`MemoryTombstone`、
  `compute_content_hash`、`is_writable_private_session`、`LivingMemoryRepository`。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass

from core.identifiers import (
    SessionId,
    SessionKind,
    UserId,
    extract_platform,
    get_session_kind,
    normalize_session_id,
    normalize_user_id,
)
from core.memory.database import BaseRepository
from platform_constants import BILI_PLATFORM_NAME

logger = logging.getLogger(__name__)

MIN_PROSPECTIVE_NOTE_TTL_SECONDS: int = 3 * 86400
MAX_PROSPECTIVE_NOTE_TTL_SECONDS: int = 7 * 86400
DEFAULT_PROSPECTIVE_NOTE_TTL_SECONDS: int = 5 * 86400
MAX_ACTIVE_PROSPECTIVE_NOTES: int = 5
FRICTION_HALF_LIFE_DAYS: float = 3.0

_CANDIDATE_STATUSES: frozenset[str] = frozenset(
    {"pending", "needs_approval", "promoted", "rejected", "expired"}
)
_DEEP_MEMORY_STATUSES: frozenset[str] = frozenset({"active", "revoked", "expired"})
_NOTE_STATUSES: frozenset[str] = frozenset({"active", "done", "expired", "revoked"})
_PUBLIC_PLATFORMS: frozenset[str] = frozenset({BILI_PLATFORM_NAME, "public"})
_WHITESPACE_RE = re.compile(r"\s+")


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def compute_content_hash(text: str) -> str:
    """对归一化文本（去首尾空白、小写化、连续空白折叠为单空格）计算 SHA-256 十六进制摘要。"""
    normalized = _WHITESPACE_RE.sub(" ", str(text).strip().lower())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def is_writable_private_session(session_id: SessionId) -> bool:
    """校验会话是否为允许写入活体记忆/关系表的非公域 `group` 或 `dm` 会话。"""
    cleaned = str(session_id or "").strip()
    if not cleaned:
        return False
    try:
        norm_sid = normalize_session_id(cleaned)
        if not norm_sid:
            return False
        kind = get_session_kind(norm_sid)
    except (TypeError, ValueError):
        return False
    if kind not in (SessionKind.GROUP, SessionKind.DM):
        return False
    return extract_platform(norm_sid) not in _PUBLIC_PLATFORMS


def _parse_int_tuple(raw: str | None) -> tuple[int, ...]:
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return ()
    if not isinstance(parsed, list):
        return ()
    result: list[int] = []
    for item in parsed:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            result.append(item)
        elif isinstance(item, str) and item.strip().lstrip("-").isdigit():
            result.append(int(item.strip()))
    return tuple(result)


def _merge_int_ids(existing: Sequence[int], incoming: Sequence[int]) -> str:
    merged: list[int] = []
    seen: set[int] = set()
    for item in (*existing, *incoming):
        if isinstance(item, bool):
            continue
        val = int(item)
        if val not in seen:
            seen.add(val)
            merged.append(val)
    return json.dumps(merged, ensure_ascii=False)


@dataclass(frozen=True)
class MemoryCandidate:
    """候选深层记忆不可变快照。"""

    id: int
    session_id: SessionId
    subject_user_id: UserId
    category: str
    content: str
    source_message_ids: tuple[int, ...]
    source_memory_ids: tuple[int, ...]
    evidence_count: int
    first_seen_at: int
    last_seen_at: int
    confidence: float
    affect_intensity: float
    status: str
    expires_at: int | None
    created_at: int
    updated_at: int


@dataclass(frozen=True)
class DeepMemory:
    """已晋升深层记忆不可变快照。"""

    id: int
    session_id: SessionId
    subject_user_id: UserId
    category: str
    content: str
    source_candidate_id: int | None
    source_memory_ids: tuple[int, ...]
    affect_intensity: float
    recall_count: int
    retention_weight: float
    last_confirmed_at: int
    status: str
    expires_at: int | None
    created_at: int
    updated_at: int


@dataclass(frozen=True)
class ProspectiveNote:
    """按会话隔离的前瞻小纸条不可变快照。"""

    id: int
    session_id: SessionId
    target_user_id: UserId
    topic_hint: str
    content: str
    source_message_id: int | None
    status: str
    expires_at: int
    created_at: int
    updated_at: int


@dataclass(frozen=True)
class RelationState:
    """机器人与特定用户在单会话内的确定性数值关系快照。"""

    session_id: SessionId
    user_id: UserId
    familiarity: float
    affinity: float
    recent_friction: float
    interaction_count: int
    last_interacted_at: int
    updated_at: int


@dataclass(frozen=True)
class MemoryTombstone:
    """撤回/删除防复活墓碑记录。"""

    id: int
    target_table: str
    target_id: str
    content_hash: str
    reason: str
    deleted_by: str
    created_at: int


class LivingMemoryRepository(BaseRepository):
    """负责候选记忆、深层记忆、前瞻小纸条、确定性数值关系与防复活墓碑持久化。"""

    @staticmethod
    def _resolve_ts(now_ts: int | None) -> int:
        if now_ts is None:
            return int(time.time())
        if isinstance(now_ts, bool) or not isinstance(now_ts, int):
            raise TypeError("now_ts 必须为整数")
        return now_ts

    @staticmethod
    def _resolve_private_sid(session_id: SessionId, *, action: str) -> SessionId | None:
        if not is_writable_private_session(session_id):
            logger.warning("拒绝公域或非私域会话执行 %s: session_id=%r", action, session_id)
            return None
        return normalize_session_id(session_id)

    @staticmethod
    def _row_to_candidate(row: sqlite3.Row) -> MemoryCandidate:
        return MemoryCandidate(
            id=int(row["id"]),
            session_id=str(row["session_id"]),
            subject_user_id=str(row["subject_user_id"] or ""),
            category=str(row["category"] or "fact"),
            content=str(row["content"]),
            source_message_ids=_parse_int_tuple(row["source_message_ids"]),
            source_memory_ids=_parse_int_tuple(row["source_memory_ids"]),
            evidence_count=int(row["evidence_count"]),
            first_seen_at=int(row["first_seen_at"]),
            last_seen_at=int(row["last_seen_at"]),
            confidence=float(row["confidence"]),
            affect_intensity=float(row["affect_intensity"]),
            status=str(row["status"]),
            expires_at=int(row["expires_at"]) if row["expires_at"] is not None else None,
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )

    @staticmethod
    def _row_to_deep_memory(row: sqlite3.Row) -> DeepMemory:
        return DeepMemory(
            id=int(row["id"]),
            session_id=str(row["session_id"]),
            subject_user_id=str(row["subject_user_id"] or ""),
            category=str(row["category"] or "fact"),
            content=str(row["content"]),
            source_candidate_id=(
                int(row["source_candidate_id"]) if row["source_candidate_id"] is not None else None
            ),
            source_memory_ids=_parse_int_tuple(row["source_memory_ids"]),
            affect_intensity=float(row["affect_intensity"]),
            recall_count=int(row["recall_count"]),
            retention_weight=float(row["retention_weight"]),
            last_confirmed_at=int(row["last_confirmed_at"]),
            status=str(row["status"]),
            expires_at=int(row["expires_at"]) if row["expires_at"] is not None else None,
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )

    @staticmethod
    def _row_to_note(row: sqlite3.Row) -> ProspectiveNote:
        return ProspectiveNote(
            id=int(row["id"]),
            session_id=str(row["session_id"]),
            target_user_id=str(row["target_user_id"] or ""),
            topic_hint=str(row["topic_hint"] or ""),
            content=str(row["content"]),
            source_message_id=(
                int(row["source_message_id"]) if row["source_message_id"] is not None else None
            ),
            status=str(row["status"]),
            expires_at=int(row["expires_at"]),
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )

    @staticmethod
    def _row_to_relation(row: sqlite3.Row) -> RelationState:
        return RelationState(
            session_id=str(row["session_id"]),
            user_id=str(row["user_id"]),
            familiarity=float(row["familiarity"]),
            affinity=float(row["affinity"]),
            recent_friction=float(row["recent_friction"]),
            interaction_count=int(row["interaction_count"]),
            last_interacted_at=int(row["last_interacted_at"]),
            updated_at=int(row["updated_at"]),
        )

    def _begin_tx(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("COMMIT")
        self._conn.execute("BEGIN IMMEDIATE")

    def _is_tombstoned_unlocked(
        self,
        *,
        target_table: str | None = None,
        target_id: str | None = None,
        content_hash: str | None = None,
    ) -> bool:
        clauses: list[str] = []
        params: list[object] = []
        if target_table is not None or target_id is not None:
            clean_table = str(target_table or "").strip()
            clean_id = str(target_id or "").strip()
            if not clean_table or not clean_id:
                raise ValueError("按目标查询墓碑必须同时提供非空 target_table 与 target_id")
            clauses.append("(target_table = ? AND target_id = ?)")
            params.extend((clean_table, clean_id))
        clean_hash = str(content_hash or "").strip().lower()
        if clean_hash:
            clauses.append("content_hash = ?")
            params.append(clean_hash)
        if not clauses:
            return False
        row = self._conn.execute(
            f"SELECT 1 FROM memory_tombstones WHERE {' OR '.join(clauses)} LIMIT 1",
            params,
        ).fetchone()
        return row is not None

    # === 1. 墓碑管理 ===
    def add_tombstone(
        self,
        target_table: str,
        target_id: str,
        *,
        content_hash: str = "",
        reason: str = "",
        deleted_by: str = "",
        now_ts: int | None = None,
    ) -> int:
        clean_table = str(target_table or "").strip()
        clean_id = str(target_id or "").strip()
        if not clean_table or not clean_id:
            raise ValueError("add_tombstone 必须提供非空 target_table 与 target_id")
        clean_hash = str(content_hash or "").strip().lower()
        ts = self._resolve_ts(now_ts)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO memory_tombstones (
                    target_table, target_id, content_hash, reason, deleted_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (clean_table, clean_id, clean_hash, reason.strip(), deleted_by.strip(), ts),
            )
            return int(cursor.lastrowid or 0)

    def is_tombstoned(
        self,
        *,
        target_table: str | None = None,
        target_id: str | None = None,
        content_hash: str | None = None,
    ) -> bool:
        with self._lock:
            return self._is_tombstoned_unlocked(
                target_table=target_table,
                target_id=target_id,
                content_hash=content_hash,
            )

    # === 2. 候选深层记忆 ===
    def upsert_memory_candidate(
        self,
        session_id: SessionId,
        content: str,
        *,
        subject_user_id: UserId = "",
        category: str = "fact",
        source_message_ids: Sequence[int] = (),
        source_memory_ids: Sequence[int] = (),
        confidence: float = 0.5,
        affect_intensity: float = 0.0,
        expires_at: int | None = None,
        now_ts: int | None = None,
    ) -> int | None:
        sid = self._resolve_private_sid(session_id, action="upsert_memory_candidate")
        if sid is None:
            return None
        clean_content = str(content or "").strip()
        if not clean_content:
            return None
        norm_subject = (
            normalize_user_id(subject_user_id) if str(subject_user_id or "").strip() else ""
        )
        clean_cat = str(category or "fact").strip() or "fact"
        conf = _clamp(float(confidence), 0.0, 1.0)
        affect = _clamp(float(affect_intensity), 0.0, 1.0)
        ts = self._resolve_ts(now_ts)
        c_hash = compute_content_hash(clean_content)

        with self._lock:
            self._begin_tx()
            try:
                if self._is_tombstoned_unlocked(content_hash=c_hash):
                    self._conn.execute("COMMIT")
                    return None
                existing = self._conn.execute(
                    """
                    SELECT * FROM memory_candidates
                    WHERE session_id = ?
                      AND subject_user_id = ?
                      AND category = ?
                      AND content = ?
                      AND status = 'pending'
                      AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (sid, norm_subject, clean_cat, clean_content, ts),
                ).fetchone()
                if existing is not None:
                    cand_id = int(existing["id"])
                    if self._is_tombstoned_unlocked(
                        target_table="memory_candidates",
                        target_id=str(cand_id),
                    ):
                        self._conn.execute("COMMIT")
                        return None
                    merged_msgs = _merge_int_ids(
                        _parse_int_tuple(existing["source_message_ids"]),
                        source_message_ids,
                    )
                    merged_mems = _merge_int_ids(
                        _parse_int_tuple(existing["source_memory_ids"]),
                        source_memory_ids,
                    )
                    new_first = min(int(existing["first_seen_at"]), ts)
                    new_last = max(int(existing["last_seen_at"]), ts)
                    new_conf = max(float(existing["confidence"]), conf)
                    new_affect = max(float(existing["affect_intensity"]), affect)
                    new_exp = expires_at if expires_at is not None else existing["expires_at"]
                    self._conn.execute(
                        """
                        UPDATE memory_candidates
                        SET source_message_ids = ?,
                            source_memory_ids = ?,
                            evidence_count = evidence_count + 1,
                            first_seen_at = ?,
                            last_seen_at = ?,
                            confidence = ?,
                            affect_intensity = ?,
                            expires_at = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            merged_msgs,
                            merged_mems,
                            new_first,
                            new_last,
                            new_conf,
                            new_affect,
                            new_exp,
                            ts,
                            cand_id,
                        ),
                    )
                    self._conn.execute("COMMIT")
                    return cand_id

                cursor = self._conn.execute(
                    """
                    INSERT INTO memory_candidates (
                        session_id, subject_user_id, category, content,
                        source_message_ids, source_memory_ids, evidence_count,
                        first_seen_at, last_seen_at, confidence, affect_intensity,
                        status, expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, 'pending', ?, ?, ?)
                    """,
                    (
                        sid,
                        norm_subject,
                        clean_cat,
                        clean_content,
                        _merge_int_ids((), source_message_ids),
                        _merge_int_ids((), source_memory_ids),
                        ts,
                        ts,
                        conf,
                        affect,
                        expires_at,
                        ts,
                        ts,
                    ),
                )
                new_id = int(cursor.lastrowid or 0)
                self._conn.execute("COMMIT")
                return new_id
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def list_pending_candidates(
        self,
        limit: int = 20,
        *,
        now_ts: int | None = None,
    ) -> list[MemoryCandidate]:
        eff_limit = max(1, int(limit))
        with self._lock:
            if now_ts is None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM memory_candidates
                    WHERE status = 'pending'
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (eff_limit,),
                ).fetchall()
            else:
                ts = self._resolve_ts(now_ts)
                rows = self._conn.execute(
                    """
                    SELECT * FROM memory_candidates
                    WHERE status = 'pending'
                      AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (ts, eff_limit),
                ).fetchall()
        return [self._row_to_candidate(r) for r in rows]

    def update_candidate_status(
        self,
        candidate_id: int,
        status: str,
        *,
        now_ts: int | None = None,
    ) -> bool:
        clean_status = str(status or "").strip()
        if clean_status not in _CANDIDATE_STATUSES:
            raise ValueError(f"非法的 memory_candidates.status: {status!r}")
        ts = self._resolve_ts(now_ts)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE memory_candidates SET status = ?, updated_at = ? WHERE id = ?",
                (clean_status, ts, int(candidate_id)),
            )
            return int(cursor.rowcount) > 0

    # === 3. 深层记忆 ===
    def promote_candidate_to_deep_memory(
        self,
        candidate_id: int,
        *,
        now_ts: int | None = None,
    ) -> int | None:
        ts = self._resolve_ts(now_ts)
        cid = int(candidate_id)
        with self._lock:
            self._begin_tx()
            try:
                row = self._conn.execute(
                    "SELECT * FROM memory_candidates WHERE id = ?",
                    (cid,),
                ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return None
                if str(row["status"]) not in ("pending", "needs_approval"):
                    self._conn.execute("COMMIT")
                    return None
                if not is_writable_private_session(str(row["session_id"])):
                    self._conn.execute(
                        "UPDATE memory_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                        (ts, cid),
                    )
                    self._conn.execute("COMMIT")
                    return None
                if row["expires_at"] is not None and int(row["expires_at"]) <= ts:
                    self._conn.execute(
                        "UPDATE memory_candidates SET status = 'expired', updated_at = ? WHERE id = ?",
                        (ts, cid),
                    )
                    self._conn.execute("COMMIT")
                    return None
                c_hash = compute_content_hash(str(row["content"]))
                if self._is_tombstoned_unlocked(
                    target_table="memory_candidates",
                    target_id=str(cid),
                    content_hash=c_hash,
                ):
                    self._conn.execute(
                        "UPDATE memory_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                        (ts, cid),
                    )
                    self._conn.execute("COMMIT")
                    return None

                cursor = self._conn.execute(
                    """
                    INSERT INTO deep_memories (
                        session_id, subject_user_id, category, content,
                        source_candidate_id, source_memory_ids, affect_intensity,
                        recall_count, retention_weight, last_confirmed_at,
                        status, expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 1.0, ?, 'active', ?, ?, ?)
                    """,
                    (
                        str(row["session_id"]),
                        str(row["subject_user_id"] or ""),
                        str(row["category"] or "fact"),
                        str(row["content"]),
                        cid,
                        str(row["source_memory_ids"] or "[]"),
                        float(row["affect_intensity"]),
                        ts,
                        row["expires_at"],
                        ts,
                        ts,
                    ),
                )
                deep_id = int(cursor.lastrowid or 0)
                self._conn.execute(
                    "UPDATE memory_candidates SET status = 'promoted', updated_at = ? WHERE id = ?",
                    (ts, cid),
                )
                self._conn.execute("COMMIT")
                return deep_id
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def get_active_deep_memories(
        self,
        session_id: SessionId,
        *,
        limit: int = 10,
        now_ts: int | None = None,
    ) -> list[DeepMemory]:
        if not is_writable_private_session(session_id):
            return []
        sid = normalize_session_id(session_id)
        ts = self._resolve_ts(now_ts)
        eff_limit = max(1, int(limit))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM deep_memories
                WHERE session_id = ?
                  AND status = 'active'
                  AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY retention_weight DESC, updated_at DESC, id DESC
                """,
                (sid, ts),
            ).fetchall()
            results: list[DeepMemory] = []
            for row in rows:
                c_hash = compute_content_hash(str(row["content"]))
                if self._is_tombstoned_unlocked(
                    target_table="deep_memories",
                    target_id=str(row["id"]),
                    content_hash=c_hash,
                ):
                    continue
                results.append(self._row_to_deep_memory(row))
                if len(results) >= eff_limit:
                    break
        return results

    def list_active_deep_memories_batch(
        self,
        *,
        after_id: int = 0,
        limit: int = 20,
    ) -> list[DeepMemory]:
        eff_limit = max(1, int(limit))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM deep_memories
                WHERE status = 'active' AND id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (int(after_id), eff_limit),
            ).fetchall()
        return [self._row_to_deep_memory(r) for r in rows]

    def update_deep_memory_state(
        self,
        memory_id: int,
        *,
        retention_weight: float | None = None,
        status: str | None = None,
        now_ts: int | None = None,
    ) -> bool:
        ts = self._resolve_ts(now_ts)
        updates: list[str] = ["updated_at = ?"]
        params: list[object] = [ts]
        if retention_weight is not None:
            updates.append("retention_weight = ?")
            params.append(_clamp(float(retention_weight), 0.0, 1.0))
        if status is not None:
            clean_status = str(status).strip()
            if clean_status not in _DEEP_MEMORY_STATUSES:
                raise ValueError(f"非法的 deep_memories.status: {status!r}")
            updates.append("status = ?")
            params.append(clean_status)
        params.append(int(memory_id))
        with self._lock, self._conn:
            cursor = self._conn.execute(
                f"UPDATE deep_memories SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            return int(cursor.rowcount) > 0

    def record_deep_memory_recall(
        self,
        memory_id: int,
        *,
        now_ts: int | None = None,
    ) -> bool:
        ts = self._resolve_ts(now_ts)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                UPDATE deep_memories
                SET recall_count = recall_count + 1,
                    updated_at = ?
                WHERE id = ? AND status = 'active'
                """,
                (ts, int(memory_id)),
            )
            return int(cursor.rowcount) > 0

    def revoke_deep_memory(
        self,
        memory_id: int,
        *,
        reason: str = "",
        deleted_by: str = "",
        now_ts: int | None = None,
    ) -> bool:
        ts = self._resolve_ts(now_ts)
        mid = int(memory_id)
        with self._lock:
            self._begin_tx()
            try:
                row = self._conn.execute(
                    "SELECT id, content FROM deep_memories WHERE id = ?",
                    (mid,),
                ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return False
                c_hash = compute_content_hash(str(row["content"]))
                self._conn.execute(
                    "UPDATE deep_memories SET status = 'revoked', updated_at = ? WHERE id = ?",
                    (ts, mid),
                )
                self._conn.execute(
                    """
                    INSERT INTO memory_tombstones (
                        target_table, target_id, content_hash, reason, deleted_by, created_at
                    ) VALUES ('deep_memories', ?, ?, ?, ?, ?)
                    """,
                    (str(mid), c_hash, reason.strip(), deleted_by.strip(), ts),
                )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    # === 4. 前瞻小纸条 ===
    def add_prospective_note(
        self,
        session_id: SessionId,
        content: str,
        *,
        target_user_id: UserId = "",
        topic_hint: str = "",
        source_message_id: int | None = None,
        ttl_seconds: int = DEFAULT_PROSPECTIVE_NOTE_TTL_SECONDS,
        now_ts: int | None = None,
    ) -> int | None:
        sid = self._resolve_private_sid(session_id, action="add_prospective_note")
        if sid is None:
            return None
        clean_content = str(content or "").strip()
        if not clean_content:
            return None
        norm_target = normalize_user_id(target_user_id) if str(target_user_id or "").strip() else ""
        clean_topic = str(topic_hint or "").strip()
        clamped_ttl = max(
            MIN_PROSPECTIVE_NOTE_TTL_SECONDS,
            min(MAX_PROSPECTIVE_NOTE_TTL_SECONDS, int(ttl_seconds)),
        )
        ts = self._resolve_ts(now_ts)
        expires_at = ts + clamped_ttl
        c_hash = compute_content_hash(clean_content)

        with self._lock:
            self._begin_tx()
            try:
                if self._is_tombstoned_unlocked(content_hash=c_hash):
                    self._conn.execute("COMMIT")
                    return None
                self._conn.execute(
                    """
                    UPDATE prospective_notes
                    SET status = 'expired', updated_at = ?
                    WHERE session_id = ? AND status = 'active' AND expires_at <= ?
                    """,
                    (ts, sid, ts),
                )
                active_rows = list(
                    self._conn.execute(
                        """
                        SELECT id FROM prospective_notes
                        WHERE session_id = ? AND status = 'active' AND expires_at > ?
                        ORDER BY created_at ASC, id ASC
                        """,
                        (sid, ts),
                    ).fetchall()
                )
                while len(active_rows) >= MAX_ACTIVE_PROSPECTIVE_NOTES:
                    oldest = active_rows.pop(0)
                    self._conn.execute(
                        "UPDATE prospective_notes SET status = 'expired', updated_at = ? WHERE id = ?",
                        (ts, int(oldest["id"])),
                    )
                cursor = self._conn.execute(
                    """
                    INSERT INTO prospective_notes (
                        session_id, target_user_id, topic_hint, content,
                        source_message_id, status, expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?)
                    """,
                    (
                        sid,
                        norm_target,
                        clean_topic,
                        clean_content,
                        int(source_message_id) if source_message_id is not None else None,
                        expires_at,
                        ts,
                        ts,
                    ),
                )
                note_id = int(cursor.lastrowid or 0)
                self._conn.execute("COMMIT")
                return note_id
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def get_active_prospective_notes(
        self,
        session_id: SessionId,
        *,
        limit: int = MAX_ACTIVE_PROSPECTIVE_NOTES,
        now_ts: int | None = None,
    ) -> list[ProspectiveNote]:
        if not is_writable_private_session(session_id):
            return []
        sid = normalize_session_id(session_id)
        ts = self._resolve_ts(now_ts)
        eff_limit = max(1, int(limit))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM prospective_notes
                WHERE session_id = ?
                  AND status = 'active'
                  AND expires_at > ?
                ORDER BY expires_at ASC, id ASC
                """,
                (sid, ts),
            ).fetchall()
            results: list[ProspectiveNote] = []
            for row in rows:
                c_hash = compute_content_hash(str(row["content"]))
                if self._is_tombstoned_unlocked(
                    target_table="prospective_notes",
                    target_id=str(row["id"]),
                    content_hash=c_hash,
                ):
                    continue
                results.append(self._row_to_note(row))
                if len(results) >= eff_limit:
                    break
        return results

    def list_active_prospective_notes_batch(
        self,
        *,
        after_id: int = 0,
        limit: int = 20,
    ) -> list[ProspectiveNote]:
        eff_limit = max(1, int(limit))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM prospective_notes
                WHERE status = 'active' AND id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (int(after_id), eff_limit),
            ).fetchall()
        return [self._row_to_note(r) for r in rows]

    def update_prospective_note_status(
        self,
        note_id: int,
        status: str,
        *,
        now_ts: int | None = None,
    ) -> bool:
        clean_status = str(status or "").strip()
        if clean_status not in _NOTE_STATUSES:
            raise ValueError(f"非法的 prospective_notes.status: {status!r}")
        ts = self._resolve_ts(now_ts)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE prospective_notes SET status = ?, updated_at = ? WHERE id = ?",
                (clean_status, ts, int(note_id)),
            )
            return int(cursor.rowcount) > 0

    def mark_prospective_note_done(
        self,
        note_id: int,
        *,
        now_ts: int | None = None,
    ) -> bool:
        ts = self._resolve_ts(now_ts)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                UPDATE prospective_notes
                SET status = 'done', updated_at = ?
                WHERE id = ? AND status = 'active'
                """,
                (ts, int(note_id)),
            )
            return int(cursor.rowcount) > 0

    # === 5. 确定性数值关系（0 LLM，公域禁写） ===
    def record_relation_interaction(
        self,
        session_id: SessionId,
        user_id: UserId,
        *,
        affinity_delta: float = 0.0,
        friction_delta: float = 0.0,
        now_ts: int | None = None,
    ) -> RelationState | None:
        sid = self._resolve_private_sid(session_id, action="record_relation_interaction")
        if sid is None:
            return None
        uid = normalize_user_id(user_id)
        if not uid:
            raise ValueError("user_id 不能为空")
        ts = self._resolve_ts(now_ts)
        clamped_aff_delta = _clamp(float(affinity_delta), -0.15, 0.15)
        clamped_fric_delta = _clamp(float(friction_delta), 0.0, 0.35)

        with self._lock:
            self._begin_tx()
            try:
                row = self._conn.execute(
                    "SELECT * FROM relation_state WHERE session_id = ? AND user_id = ?",
                    (sid, uid),
                ).fetchone()
                if row is None:
                    prev_fam = 0.0
                    prev_aff = 0.0
                    prev_fric = 0.0
                    prev_cnt = 0
                    prev_last_ts = 0
                else:
                    prev_fam = float(row["familiarity"])
                    prev_aff = float(row["affinity"])
                    prev_fric = float(row["recent_friction"])
                    prev_cnt = int(row["interaction_count"])
                    prev_last_ts = int(row["last_interacted_at"])

                if prev_last_ts > 0 and ts > prev_last_ts:
                    elapsed_days = (ts - prev_last_ts) / 86400.0
                    decay = 0.5 ** (elapsed_days / FRICTION_HALF_LIFE_DAYS)
                else:
                    decay = 1.0

                new_cnt = prev_cnt + 1
                new_fam = _clamp(prev_fam + 0.03 * (1.0 - prev_fam), 0.0, 1.0)
                new_aff = _clamp(prev_aff + clamped_aff_delta, -1.0, 1.0)
                new_fric = _clamp(prev_fric * decay + clamped_fric_delta, 0.0, 1.0)
                new_last_ts = max(prev_last_ts, ts) if prev_last_ts > 0 else ts

                self._conn.execute(
                    """
                    INSERT INTO relation_state (
                        session_id, user_id, familiarity, affinity,
                        recent_friction, interaction_count, last_interacted_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id, user_id) DO UPDATE SET
                        familiarity = excluded.familiarity,
                        affinity = excluded.affinity,
                        recent_friction = excluded.recent_friction,
                        interaction_count = excluded.interaction_count,
                        last_interacted_at = excluded.last_interacted_at,
                        updated_at = excluded.updated_at
                    """,
                    (sid, uid, new_fam, new_aff, new_fric, new_cnt, new_last_ts, ts),
                )
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        return RelationState(
            session_id=sid,
            user_id=uid,
            familiarity=new_fam,
            affinity=new_aff,
            recent_friction=new_fric,
            interaction_count=new_cnt,
            last_interacted_at=new_last_ts,
            updated_at=ts,
        )

    def get_relation_state(
        self,
        session_id: SessionId,
        user_id: UserId,
    ) -> RelationState | None:
        if not is_writable_private_session(session_id):
            return None
        sid = normalize_session_id(session_id)
        uid = normalize_user_id(user_id)
        if not uid:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM relation_state WHERE session_id = ? AND user_id = ?",
                (sid, uid),
            ).fetchone()
        return self._row_to_relation(row) if row is not None else None

    def get_relation_states_for_users(
        self,
        session_id: SessionId,
        user_ids: Sequence[UserId],
    ) -> list[RelationState]:
        if not is_writable_private_session(session_id):
            return []
        sid = normalize_session_id(session_id)
        norm_uids = list(
            dict.fromkeys(normalize_user_id(u) for u in user_ids if str(u or "").strip())
        )
        if not norm_uids:
            return []
        placeholders = ", ".join("?" for _ in norm_uids)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT * FROM relation_state
                WHERE session_id = ? AND user_id IN ({placeholders})
                ORDER BY updated_at DESC, user_id ASC
                """,
                [sid, *norm_uids],
            ).fetchall()
        return [self._row_to_relation(r) for r in rows]
