"""深层记忆子仓库（DeepMemoryRepo）。"""

from __future__ import annotations

import sqlite3

from core.identifiers import SessionId, normalize_session_id
from core.memory.living_memory.candidate_repo import CandidateRepo
from core.memory.living_memory.models import (
    _DEEP_MEMORY_STATUSES,
    NEEDS_APPROVAL_TTL_SECONDS,
    DeepMemory,
    _clamp,
    _parse_int_tuple,
    compute_content_hash,
    is_writable_private_session,
)
from core.memory.living_memory.tombstone_repo import TombstoneRepo
from core.memory.living_memory.tx import LivingMemoryTxContext


class DeepMemoryRepo:
    """管理 `deep_memories` 的晋升、防复活查询、召回计数、衰减状态更新与级联撤回步。"""

    def __init__(
        self,
        tx: LivingMemoryTxContext,
        *,
        tombstones: TombstoneRepo,
        candidates: CandidateRepo,
    ) -> None:
        self._tx = tx
        self._tombstones = tombstones
        self._candidates = candidates

    @staticmethod
    def row_to_deep_memory(row: sqlite3.Row) -> DeepMemory:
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

    def promote_candidate_to_deep_memory(
        self,
        candidate_id: int,
        *,
        now_ts: int | None = None,
    ) -> int | None:
        ts = self._tx.resolve_ts(now_ts)
        cid = int(candidate_id)
        should_prune = False
        deep_id: int | None = None
        with self._tx.immediate_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM memory_candidates WHERE id = ?",
                (cid,),
            ).fetchone()
            if row is None:
                return None
            prev_status = str(row["status"])
            if prev_status not in ("pending", "needs_approval"):
                return None
            if not is_writable_private_session(str(row["session_id"])):
                conn.execute(
                    "UPDATE memory_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                    (ts, cid),
                )
                should_prune = True
            elif row["expires_at"] is not None and int(row["expires_at"]) <= ts:
                conn.execute(
                    "UPDATE memory_candidates SET status = 'expired', updated_at = ? WHERE id = ?",
                    (ts, cid),
                )
                should_prune = True
            elif self._tombstones.is_tombstoned_unlocked(
                target_table="memory_candidates",
                target_id=str(cid),
                content_hash=compute_content_hash(str(row["content"])),
            ) or self._tombstones.has_tombstoned_source_ids_unlocked(
                _parse_int_tuple(row["source_memory_ids"])
            ):
                conn.execute(
                    "UPDATE memory_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                    (ts, cid),
                )
                should_prune = True
            else:
                if prev_status == "needs_approval" and row["expires_at"] is not None:
                    row_exp = int(row["expires_at"])
                    queue_deadline = int(row["updated_at"]) + NEEDS_APPROVAL_TTL_SECONDS
                    deep_expires_at: int | None = row_exp if row_exp < queue_deadline else None
                else:
                    deep_expires_at = (
                        int(row["expires_at"]) if row["expires_at"] is not None else None
                    )
                cursor = conn.execute(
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
                        deep_expires_at,
                        ts,
                        ts,
                    ),
                )
                deep_id = int(cursor.lastrowid or 0)
                conn.execute(
                    "UPDATE memory_candidates SET status = 'promoted', updated_at = ? WHERE id = ?",
                    (ts, cid),
                )
                should_prune = True

        if should_prune:
            self._candidates.prune_candidate_meta([cid], now_ts=ts)
        return deep_id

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
        ts = self._tx.resolve_ts(now_ts)
        eff_limit = max(1, int(limit))
        with self._tx.lock:
            rows = self._tx.conn.execute(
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
                clean_content = str(row["content"] or "").strip()
                c_hash = compute_content_hash(clean_content) if clean_content else ""
                if self._tombstones.is_tombstoned_unlocked(
                    target_table="deep_memories",
                    target_id=str(row["id"]),
                    content_hash=c_hash,
                ) or self._tombstones.has_tombstoned_source_ids_unlocked(
                    _parse_int_tuple(row["source_memory_ids"])
                ):
                    continue
                results.append(self.row_to_deep_memory(row))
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
        with self._tx.lock:
            rows = self._tx.conn.execute(
                """
                SELECT * FROM deep_memories
                WHERE status = 'active' AND id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (int(after_id), eff_limit),
            ).fetchall()
        return [self.row_to_deep_memory(r) for r in rows]

    def update_deep_memory_state(
        self,
        memory_id: int,
        *,
        retention_weight: float | None = None,
        status: str | None = None,
        now_ts: int | None = None,
    ) -> bool:
        ts = self._tx.resolve_ts(now_ts)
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
        with self._tx.lock, self._tx.conn:
            cursor = self._tx.conn.execute(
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
        ts = self._tx.resolve_ts(now_ts)
        with self._tx.lock, self._tx.conn:
            cursor = self._tx.conn.execute(
                """
                UPDATE deep_memories
                SET recall_count = recall_count + 1,
                    updated_at = ?
                WHERE id = ? AND status = 'active'
                """,
                (ts, int(memory_id)),
            )
            return int(cursor.rowcount) > 0

    def revoke_dependent_deep_memories_unlocked(
        self,
        affected_ids: set[int],
        affected_hashes: set[str],
        *,
        reason: str,
        deleted_by: str,
        ts: int,
    ) -> None:
        """级联撤销第 2 步：不动点传播撤回依赖深层记忆并幂等落墓碑（原地扩充受影响集合）。"""
        active_deep_rows = self._tx.conn.execute(
            "SELECT id, content, source_memory_ids FROM deep_memories WHERE status = 'active'"
        ).fetchall()
        revoked_deep_ids: set[int] = set()
        changed = True
        while changed:
            changed = False
            for drow in active_deep_rows:
                did = int(drow["id"])
                if did in revoked_deep_ids:
                    continue
                d_content = str(drow["content"] or "").strip()
                d_hash = compute_content_hash(d_content) if d_content else ""
                d_sources = _parse_int_tuple(drow["source_memory_ids"])
                hits_source = any(src_id in affected_ids for src_id in d_sources)
                hits_hash = bool(d_hash and d_hash in affected_hashes)
                if hits_source or hits_hash:
                    self._tx.conn.execute(
                        "UPDATE deep_memories SET status = 'revoked', updated_at = ? WHERE id = ?",
                        (ts, did),
                    )
                    self._tombstones.insert_tombstone_if_absent_unlocked(
                        target_table="deep_memories",
                        target_id=str(did),
                        content_hash=d_hash,
                        reason=reason,
                        deleted_by=deleted_by,
                        ts=ts,
                    )
                    revoked_deep_ids.add(did)
                    affected_ids.add(did)
                    if d_hash:
                        affected_hashes.add(d_hash)
                    changed = True
