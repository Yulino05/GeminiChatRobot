"""候选深层记忆与脱敏元数据子仓库（CandidateRepo）。"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any

from core.identifiers import SessionId, UserId, normalize_user_id
from core.memory.living_memory.models import (
    _CANDIDATE_META_SCHEMA_VERSION,
    _CANDIDATE_STATUSES,
    _DEFAULT_CANDIDATE_META,
    _TERMINAL_CANDIDATE_STATUSES,
    CANDIDATE_META_STATE_KEY,
    MAX_NEEDS_APPROVAL_CANDIDATES,
    NEEDS_APPROVAL_TTL_SECONDS,
    CandidateMeta,
    MemoryCandidate,
    _clamp,
    _deserialize_candidate_meta,
    _merge_int_ids,
    _parse_int_tuple,
    _serialize_candidate_meta,
    compute_content_hash,
    is_writable_private_session,
)
from core.memory.living_memory.tombstone_repo import TombstoneRepo
from core.memory.living_memory.tx import LivingMemoryTxContext
from core.memory.scheduler_state_store import (
    MAX_PAYLOAD_JSON_BYTES,
    SchedulerStateRepository,
)

logger = logging.getLogger("core.memory.living_memory_store")


class CandidateRepo:
    """管理 `memory_candidates` 表、有界 `needs_approval` 队列与脱敏来源/冲突元数据。"""

    def __init__(
        self,
        tx: LivingMemoryTxContext,
        *,
        tombstones: TombstoneRepo,
        scheduler_state: SchedulerStateRepository,
    ) -> None:
        self._tx = tx
        self._tombstones = tombstones
        self._scheduler_state = scheduler_state

    @staticmethod
    def row_to_candidate(row: sqlite3.Row) -> MemoryCandidate:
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

    def _load_candidate_meta_items_unlocked(self) -> dict[str, dict[str, Any]]:
        try:
            payload = self._scheduler_state.get_payload(CANDIDATE_META_STATE_KEY)
        except Exception as exc:
            logger.debug("读取候选记忆元数据失败（降级为空）: %s", exc)
            return {}
        if not isinstance(payload, dict):
            return {}
        raw_items = payload.get("items")
        if not isinstance(raw_items, dict):
            return {}
        cleaned: dict[str, dict[str, Any]] = {}
        for raw_key, raw_val in raw_items.items():
            if not isinstance(raw_key, str) or not (raw_key.isascii() and raw_key.isdigit()):
                continue
            parsed = _deserialize_candidate_meta(raw_val)
            if parsed is None:
                continue
            cleaned[str(int(raw_key))] = _serialize_candidate_meta(parsed)
        return cleaned

    def _fit_candidate_meta_budget_unlocked(
        self,
        items: dict[str, dict[str, Any]],
        *,
        protected_id: int | None = None,
    ) -> dict[str, dict[str, Any]]:
        def _encoded_size(current_items: Mapping[str, dict[str, Any]]) -> int:
            payload = {"v": _CANDIDATE_META_SCHEMA_VERSION, "items": current_items}
            raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            return len(raw.encode("utf-8"))

        if _encoded_size(items) <= MAX_PAYLOAD_JSON_BYTES:
            return items

        active_rows = self._tx.conn.execute(
            "SELECT id, status FROM memory_candidates WHERE status IN ('pending', 'needs_approval')"
        ).fetchall()
        active_status_by_id = {str(int(r["id"])): str(r["status"]) for r in active_rows}
        protected_key = str(protected_id) if protected_id is not None else None

        trimmed = {
            k: v
            for k, v in items.items()
            if k in active_status_by_id or (protected_key is not None and k == protected_key)
        }
        if _encoded_size(trimmed) <= MAX_PAYLOAD_JSON_BYTES:
            return trimmed

        non_approval_keys = sorted(
            (
                k
                for k in trimmed
                if active_status_by_id.get(k) != "needs_approval" and k != protected_key
            ),
            key=int,
        )
        for key in non_approval_keys:
            trimmed.pop(key, None)
            if _encoded_size(trimmed) <= MAX_PAYLOAD_JSON_BYTES:
                return trimmed

        fallback_keys = sorted((k for k in trimmed if k != protected_key), key=int)
        for key in fallback_keys:
            trimmed.pop(key, None)
            if _encoded_size(trimmed) <= MAX_PAYLOAD_JSON_BYTES:
                return trimmed
        return trimmed

    def save_candidate_meta(
        self,
        candidate_id: int,
        meta: CandidateMeta,
        *,
        now_ts: int | None = None,
    ) -> bool:
        """持久化单个候选记忆的脱敏来源与冲突元数据（失败静默降级不阻断主流程）。"""
        if isinstance(candidate_id, bool) or not isinstance(candidate_id, int) or candidate_id <= 0:
            return False
        ts = self._tx.resolve_ts(now_ts)
        key = str(candidate_id)
        try:
            with self._tx.lock:
                items = self._load_candidate_meta_items_unlocked()
                items[key] = _serialize_candidate_meta(meta)
                fitted = self._fit_candidate_meta_budget_unlocked(items, protected_id=candidate_id)
                self._scheduler_state.save_state(
                    CANDIDATE_META_STATE_KEY,
                    {"v": _CANDIDATE_META_SCHEMA_VERSION, "items": fitted},
                    now_ts=ts,
                )
            return True
        except Exception as exc:
            logger.debug("写入候选记忆元数据失败（已降级跳过）cid=%d: %s", candidate_id, exc)
            return False

    def get_candidate_meta(self, candidate_id: int) -> CandidateMeta:
        """读取单个候选记忆的脱敏元数据；缺失或读取异常时安全回退默认枚举。"""
        if isinstance(candidate_id, bool) or not isinstance(candidate_id, int) or candidate_id <= 0:
            return _DEFAULT_CANDIDATE_META
        with self._tx.lock:
            items = self._load_candidate_meta_items_unlocked()
        parsed = _deserialize_candidate_meta(items.get(str(candidate_id)))
        return parsed if parsed is not None else _DEFAULT_CANDIDATE_META

    def get_candidate_meta_map(
        self,
        candidate_ids: Sequence[int] | None = None,
    ) -> dict[int, CandidateMeta]:
        """批量读取已持久化的候选记忆脱敏元数据映射（缺键或异常时返回空/子集）。"""
        with self._tx.lock:
            items = self._load_candidate_meta_items_unlocked()
        allowed = (
            {int(cid) for cid in candidate_ids if not isinstance(cid, bool)}
            if candidate_ids is not None
            else None
        )
        result: dict[int, CandidateMeta] = {}
        for raw_key, raw_val in items.items():
            cid = int(raw_key)
            if allowed is not None and cid not in allowed:
                continue
            parsed = _deserialize_candidate_meta(raw_val)
            if parsed is not None:
                result[cid] = parsed
        return result

    def prune_candidate_meta(
        self,
        candidate_ids: Sequence[int] | None = None,
        *,
        now_ts: int | None = None,
    ) -> int:
        """回收指定候选或全部终态/已不存在候选的元数据条目（失败静默返回 0）。"""
        ts = self._tx.resolve_ts(now_ts)
        try:
            with self._tx.lock:
                items = self._load_candidate_meta_items_unlocked()
                if not items:
                    return 0
                if candidate_ids is not None:
                    remove_keys = {
                        str(int(cid)) for cid in candidate_ids if not isinstance(cid, bool)
                    }
                else:
                    active_rows = self._tx.conn.execute(
                        "SELECT id FROM memory_candidates WHERE status IN ('pending', 'needs_approval')"
                    ).fetchall()
                    active_keys = {str(int(r["id"])) for r in active_rows}
                    remove_keys = {k for k in items if k not in active_keys}
                removed = 0
                for key in remove_keys:
                    if key in items:
                        del items[key]
                        removed += 1
                if removed == 0:
                    return 0
                self._scheduler_state.save_state(
                    CANDIDATE_META_STATE_KEY,
                    {"v": _CANDIDATE_META_SCHEMA_VERSION, "items": items},
                    now_ts=ts,
                )
                return removed
        except Exception as exc:
            logger.debug("回收候选记忆元数据失败（已降级跳过）: %s", exc)
            return 0

    def _expire_stale_needs_approval_unlocked(self, ts: int) -> list[int]:
        expired_rows = self._tx.conn.execute(
            """
            SELECT id FROM memory_candidates
            WHERE status = 'needs_approval'
              AND expires_at IS NOT NULL
              AND expires_at <= ?
            """,
            (ts,),
        ).fetchall()
        expired_ids = [int(r["id"]) for r in expired_rows]
        if expired_ids:
            self._tx.conn.execute(
                """
                UPDATE memory_candidates
                SET status = 'expired', updated_at = ?
                WHERE status = 'needs_approval'
                  AND expires_at IS NOT NULL
                  AND expires_at <= ?
                """,
                (ts, ts),
            )
        return expired_ids

    def _is_visible_needs_approval_row_unlocked(self, row: sqlite3.Row) -> bool:
        if not is_writable_private_session(str(row["session_id"])):
            return False
        cand_id = int(row["id"])
        c_hash = compute_content_hash(str(row["content"]))
        if self._tombstones.is_tombstoned_unlocked(
            target_table="memory_candidates",
            target_id=str(cand_id),
            content_hash=c_hash,
        ):
            return False
        return not self._tombstones.has_tombstoned_source_ids_unlocked(
            _parse_int_tuple(row["source_memory_ids"])
        )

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
        sid = self._tx.resolve_private_sid(session_id, action="upsert_memory_candidate")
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
        ts = self._tx.resolve_ts(now_ts)
        c_hash = compute_content_hash(clean_content)

        with self._tx.immediate_transaction() as conn:
            if self._tombstones.is_tombstoned_unlocked(content_hash=c_hash):
                return None
            existing = conn.execute(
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
                if self._tombstones.is_tombstoned_unlocked(
                    target_table="memory_candidates",
                    target_id=str(cand_id),
                ):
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
                conn.execute(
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
                return cand_id

            cursor = conn.execute(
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
            return int(cursor.lastrowid or 0)

    def get_candidate(self, candidate_id: int) -> MemoryCandidate | None:
        """按主键读取单条候选记忆快照；不存在返回 `None`。"""
        with self._tx.lock:
            row = self._tx.conn.execute(
                "SELECT * FROM memory_candidates WHERE id = ?",
                (int(candidate_id),),
            ).fetchone()
        return self.row_to_candidate(row) if row is not None else None

    def list_pending_candidates(
        self,
        limit: int = 20,
        *,
        now_ts: int | None = None,
    ) -> list[MemoryCandidate]:
        eff_limit = max(1, int(limit))
        with self._tx.lock:
            if now_ts is None:
                rows = self._tx.conn.execute(
                    """
                    SELECT * FROM memory_candidates
                    WHERE status = 'pending'
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (eff_limit,),
                ).fetchall()
            else:
                ts = self._tx.resolve_ts(now_ts)
                rows = self._tx.conn.execute(
                    """
                    SELECT * FROM memory_candidates
                    WHERE status = 'pending'
                      AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (ts, eff_limit),
                ).fetchall()
        return [self.row_to_candidate(r) for r in rows]

    def count_pending_candidates(
        self,
        *,
        now_ts: int | None = None,
    ) -> int:
        """只读统计活跃 `pending` 候选总数（无上限截断、零 SQL 写入）。"""
        with self._tx.lock:
            if now_ts is None:
                row = self._tx.conn.execute(
                    "SELECT COUNT(*) FROM memory_candidates WHERE status = 'pending'"
                ).fetchone()
            else:
                ts = self._tx.resolve_ts(now_ts)
                row = self._tx.conn.execute(
                    """
                    SELECT COUNT(*) FROM memory_candidates
                    WHERE status = 'pending'
                      AND (expires_at IS NULL OR expires_at > ?)
                    """,
                    (ts,),
                ).fetchone()
        return int(row[0]) if row is not None else 0

    def count_needs_approval_candidates(
        self,
        *,
        now_ts: int | None = None,
    ) -> int:
        """只读统计可见的活跃 `needs_approval` 候选总数（无上限截断、零 SQL 写入，与列表可见性口径一致）。"""
        ts = self._tx.resolve_ts(now_ts)
        count = 0
        with self._tx.lock:
            cursor = self._tx.conn.execute(
                """
                SELECT id, session_id, content, source_memory_ids
                FROM memory_candidates
                WHERE status = 'needs_approval'
                  AND (expires_at IS NULL OR expires_at > ?)
                """,
                (ts,),
            )
            for row in cursor:
                if self._is_visible_needs_approval_row_unlocked(row):
                    count += 1
        return count

    def _collect_visible_needs_approval_unlocked(
        self,
        *,
        ts: int,
        eff_limit: int,
    ) -> list[MemoryCandidate]:
        rows = self._tx.conn.execute(
            """
            SELECT * FROM memory_candidates
            WHERE status = 'needs_approval'
              AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY id ASC
            """,
            (ts,),
        ).fetchall()
        results: list[MemoryCandidate] = []
        for row in rows:
            if not self._is_visible_needs_approval_row_unlocked(row):
                continue
            results.append(self.row_to_candidate(row))
            if len(results) >= eff_limit:
                break
        return results

    def list_needs_approval_candidates(
        self,
        limit: int = MAX_NEEDS_APPROVAL_CANDIDATES,
        *,
        now_ts: int | None = None,
        lazy_expire: bool = True,
    ) -> list[MemoryCandidate]:
        """列出当前活跃的 `needs_approval` 候选（默认先惰性清理过期项并过滤非私域与墓碑）。"""
        eff_limit = max(1, int(limit))
        ts = self._tx.resolve_ts(now_ts)
        expired_ids: list[int] = []
        if lazy_expire:
            with self._tx.immediate_transaction():
                expired_ids = self._expire_stale_needs_approval_unlocked(ts)
                results = self._collect_visible_needs_approval_unlocked(ts=ts, eff_limit=eff_limit)
        else:
            with self._tx.lock:
                results = self._collect_visible_needs_approval_unlocked(ts=ts, eff_limit=eff_limit)
        if expired_ids:
            self.prune_candidate_meta(expired_ids, now_ts=ts)
        return results

    def list_consolidation_candidates(
        self,
        limit: int = 20,
    ) -> list[MemoryCandidate]:
        """按确定性顺序返回供休眠巩固扫描的 `needs_approval` 与 `pending` 候选（先审后待）。"""
        eff_limit = max(1, int(limit))
        with self._tx.lock:
            rows = self._tx.conn.execute(
                """
                SELECT * FROM memory_candidates
                WHERE status IN ('pending', 'needs_approval')
                ORDER BY CASE status WHEN 'needs_approval' THEN 0 ELSE 1 END, id ASC
                LIMIT ?
                """,
                (eff_limit,),
            ).fetchall()
        return [self.row_to_candidate(r) for r in rows]

    def mark_candidate_needs_approval(
        self,
        candidate_id: int,
        *,
        max_pending_approvals: int = MAX_NEEDS_APPROVAL_CANDIDATES,
        approval_ttl_seconds: int = NEEDS_APPROVAL_TTL_SECONDS,
        now_ts: int | None = None,
    ) -> str:
        """在单个 `BEGIN IMMEDIATE` 事务内原子流转 `pending` 候选至有界 `needs_approval` 队列。"""
        if (
            isinstance(max_pending_approvals, bool)
            or not isinstance(max_pending_approvals, int)
            or max_pending_approvals <= 0
        ):
            raise ValueError("max_pending_approvals 必须为正整数")
        if (
            isinstance(approval_ttl_seconds, bool)
            or not isinstance(approval_ttl_seconds, int)
            or approval_ttl_seconds <= 0
        ):
            raise ValueError("approval_ttl_seconds 必须为正整数")
        ts = self._tx.resolve_ts(now_ts)
        cid = int(candidate_id)
        prune_ids: list[int] = []
        outcome = "not_eligible"

        with self._tx.immediate_transaction() as conn:
            prune_ids.extend(self._expire_stale_needs_approval_unlocked(ts))
            row = conn.execute(
                "SELECT * FROM memory_candidates WHERE id = ?",
                (cid,),
            ).fetchone()
            if row is None or str(row["status"]) != "pending":
                outcome = "not_eligible"
            elif row["expires_at"] is not None and int(row["expires_at"]) <= ts:
                conn.execute(
                    "UPDATE memory_candidates SET status = 'expired', updated_at = ? WHERE id = ?",
                    (ts, cid),
                )
                prune_ids.append(cid)
                outcome = "expired"
            elif (
                not is_writable_private_session(str(row["session_id"]))
                or self._tombstones.is_tombstoned_unlocked(
                    target_table="memory_candidates",
                    target_id=str(cid),
                    content_hash=compute_content_hash(str(row["content"])),
                )
                or self._tombstones.has_tombstoned_source_ids_unlocked(
                    _parse_int_tuple(row["source_memory_ids"])
                )
            ):
                conn.execute(
                    "UPDATE memory_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                    (ts, cid),
                )
                prune_ids.append(cid)
                outcome = "rejected"
            else:
                count_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM memory_candidates
                    WHERE status = 'needs_approval'
                      AND (expires_at IS NULL OR expires_at > ?)
                    """,
                    (ts,),
                ).fetchone()
                active_approvals = int(count_row["cnt"]) if count_row is not None else 0
                if active_approvals >= max_pending_approvals:
                    outcome = "cap_reached"
                else:
                    approval_deadline = ts + approval_ttl_seconds
                    existing_exp = int(row["expires_at"]) if row["expires_at"] is not None else None
                    new_expires_at = (
                        min(existing_exp, approval_deadline)
                        if existing_exp is not None
                        else approval_deadline
                    )
                    cursor = conn.execute(
                        """
                        UPDATE memory_candidates
                        SET status = 'needs_approval',
                            expires_at = ?,
                            updated_at = ?
                        WHERE id = ? AND status = 'pending'
                        """,
                        (new_expires_at, ts, cid),
                    )
                    outcome = "moved" if int(cursor.rowcount) > 0 else "not_eligible"

        if prune_ids:
            self.prune_candidate_meta(prune_ids, now_ts=ts)
        return outcome

    def reject_candidate(
        self,
        candidate_id: int,
        *,
        write_tombstone: bool = True,
        deleted_by: str = "owner_command",
        reason: str = "rejected",
        now_ts: int | None = None,
    ) -> str:
        """原子拒绝候选记忆并可选同事务落墓碑防复活，同时回收其脱敏元数据。"""
        ts = self._tx.resolve_ts(now_ts)
        cid = int(candidate_id)
        should_prune = False
        outcome = "not_found"

        with self._tx.immediate_transaction() as conn:
            row = conn.execute(
                "SELECT id, status, content FROM memory_candidates WHERE id = ?",
                (cid,),
            ).fetchone()
            if row is None:
                outcome = "not_found"
            else:
                current_status = str(row["status"])
                if current_status == "rejected":
                    should_prune = True
                    outcome = "already_rejected"
                elif current_status == "promoted":
                    outcome = "already_promoted"
                elif current_status == "expired":
                    should_prune = True
                    outcome = "already_expired"
                else:
                    conn.execute(
                        "UPDATE memory_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                        (ts, cid),
                    )
                    if write_tombstone:
                        c_hash = compute_content_hash(str(row["content"]))
                        conn.execute(
                            """
                            INSERT INTO memory_tombstones (
                                target_table, target_id, content_hash, reason, deleted_by, created_at
                            ) VALUES ('memory_candidates', ?, ?, ?, ?, ?)
                            """,
                            (str(cid), c_hash, reason.strip(), deleted_by.strip(), ts),
                        )
                    should_prune = True
                    outcome = "rejected"

        if should_prune:
            self.prune_candidate_meta([cid], now_ts=ts)
        return outcome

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
        ts = self._tx.resolve_ts(now_ts)
        cid = int(candidate_id)
        with self._tx.lock, self._tx.conn:
            cursor = self._tx.conn.execute(
                "UPDATE memory_candidates SET status = ?, updated_at = ? WHERE id = ?",
                (clean_status, ts, cid),
            )
            updated = int(cursor.rowcount) > 0
        if updated and clean_status in _TERMINAL_CANDIDATE_STATUSES:
            self.prune_candidate_meta([cid], now_ts=ts)
        return updated

    def reject_matching_candidates_unlocked(
        self,
        affected_ids: set[int],
        affected_hashes: set[str],
        *,
        ts: int,
    ) -> list[int]:
        """级联撤销第 3 步：在调用方事务内拒绝关联 pending / needs_approval 候选。"""
        candidate_rows = self._tx.conn.execute(
            """
            SELECT id, content, source_memory_ids
            FROM memory_candidates
            WHERE status IN ('pending', 'needs_approval')
            """
        ).fetchall()
        rejected_candidate_ids: list[int] = []
        for crow in candidate_rows:
            cid = int(crow["id"])
            c_content = str(crow["content"] or "").strip()
            c_hash = compute_content_hash(c_content) if c_content else ""
            c_sources = _parse_int_tuple(crow["source_memory_ids"])
            hits_source = any(src_id in affected_ids for src_id in c_sources)
            hits_hash = bool(c_hash and c_hash in affected_hashes)
            if hits_source or hits_hash:
                self._tx.conn.execute(
                    "UPDATE memory_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                    (ts, cid),
                )
                rejected_candidate_ids.append(cid)
        return rejected_candidate_ids
