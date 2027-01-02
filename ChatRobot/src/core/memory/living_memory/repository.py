"""活体记忆统一门面（LivingMemoryRepository）：组合 5 个子仓库并协调跨表级联撤销。"""

from __future__ import annotations

from collections.abc import Sequence

from core.identifiers import SessionId, UserId
from core.memory.database import BaseRepository, SQLiteDatabase
from core.memory.living_memory.candidate_repo import CandidateRepo
from core.memory.living_memory.deep_memory_repo import DeepMemoryRepo
from core.memory.living_memory.models import (
    DEFAULT_PROSPECTIVE_NOTE_TTL_SECONDS,
    MAX_ACTIVE_PROSPECTIVE_NOTES,
    MAX_NEEDS_APPROVAL_CANDIDATES,
    NEEDS_APPROVAL_TTL_SECONDS,
    CandidateMeta,
    DeepMemory,
    MemoryCandidate,
    ProspectiveNote,
    RelationState,
    compute_content_hash,
)
from core.memory.living_memory.prospective_note_repo import ProspectiveNoteRepo
from core.memory.living_memory.relation_repo import RelationRepo
from core.memory.living_memory.tombstone_repo import TombstoneRepo
from core.memory.living_memory.tx import LivingMemoryTxContext
from core.memory.scheduler_state_store import SchedulerStateRepository


class LivingMemoryRepository(BaseRepository):
    """活体记忆门面：持有共享事务上下文与 5 个子仓库，并协调跨表级联撤销。"""

    def __init__(
        self,
        db: SQLiteDatabase,
        *,
        scheduler_state: SchedulerStateRepository | None = None,
    ) -> None:
        super().__init__(db)
        self._scheduler_state: SchedulerStateRepository = (
            scheduler_state if scheduler_state is not None else SchedulerStateRepository(db)
        )
        self._tx = LivingMemoryTxContext(db)
        self.tombstones = TombstoneRepo(self._tx)
        self.candidates = CandidateRepo(
            self._tx,
            tombstones=self.tombstones,
            scheduler_state=self._scheduler_state,
        )
        self.deep_memories = DeepMemoryRepo(
            self._tx,
            tombstones=self.tombstones,
            candidates=self.candidates,
        )
        self.prospective_notes = ProspectiveNoteRepo(
            self._tx,
            tombstones=self.tombstones,
        )
        self.relations = RelationRepo(self._tx)

    # === 0. 共享跨表级联撤销协调（供 revoke_deep_memory 与 OwnerMemoryRepository 复用） ===
    def _insert_tombstone_if_absent_unlocked(
        self,
        *,
        target_table: str,
        target_id: str,
        content_hash: str,
        reason: str,
        deleted_by: str,
        ts: int,
    ) -> bool:
        return self.tombstones.insert_tombstone_if_absent_unlocked(
            target_table=target_table,
            target_id=target_id,
            content_hash=content_hash,
            reason=reason,
            deleted_by=deleted_by,
            ts=ts,
        )

    def _cascade_revoke_unlocked(
        self,
        *,
        primary_ids: set[int],
        primary_hashes: set[str],
        reason: str,
        deleted_by: str,
        ts: int,
    ) -> list[int]:
        """在调用方已持有的 `BEGIN IMMEDIATE` 事务内执行 4 步级联传播的第 2~4 步（零触碰 `summaries`）。"""
        clean_reason = str(reason or "").strip()
        clean_deleted_by = str(deleted_by or "").strip()
        affected_ids: set[int] = {int(pid) for pid in primary_ids}
        affected_hashes: set[str] = {
            str(h).strip().lower() for h in primary_hashes if str(h or "").strip()
        }

        # 步骤 2：级联撤销依赖深层记忆（不动点传播）
        self.deep_memories.revoke_dependent_deep_memories_unlocked(
            affected_ids,
            affected_hashes,
            reason=clean_reason,
            deleted_by=clean_deleted_by,
            ts=ts,
        )
        # 步骤 3：级联拒绝关联 pending / needs_approval 候选（元数据由调用方在 COMMIT 后回收）
        rejected_candidate_ids = self.candidates.reject_matching_candidates_unlocked(
            affected_ids,
            affected_hashes,
            ts=ts,
        )
        # 步骤 4：级联撤销关联活跃前瞻小纸条
        self.prospective_notes.revoke_matching_notes_unlocked(affected_hashes, ts=ts)
        return rejected_candidate_ids

    def revoke_deep_memory(
        self,
        memory_id: int,
        *,
        reason: str = "",
        deleted_by: str = "",
        now_ts: int | None = None,
    ) -> bool:
        """单事务 4 步级联撤回深层记忆（写入墓碑并级联撤回/拒绝活体关联记录，零触碰 `summaries`）。"""
        ts = self._tx.resolve_ts(now_ts)
        mid = int(memory_id)
        clean_reason = str(reason or "").strip()
        clean_deleted_by = str(deleted_by or "").strip()
        rejected_candidate_ids: list[int] = []
        with self._tx.immediate_transaction() as conn:
            row = conn.execute(
                "SELECT id, content FROM deep_memories WHERE id = ?",
                (mid,),
            ).fetchone()
            if row is None:
                return False
            clean_content = str(row["content"] or "").strip()
            c_hash = compute_content_hash(clean_content) if clean_content else ""
            # 步骤 1：主记录置 revoked + 写入主墓碑（含非空 content_hash）
            conn.execute(
                "UPDATE deep_memories SET status = 'revoked', updated_at = ? WHERE id = ?",
                (ts, mid),
            )
            self._insert_tombstone_if_absent_unlocked(
                target_table="deep_memories",
                target_id=str(mid),
                content_hash=c_hash,
                reason=clean_reason,
                deleted_by=clean_deleted_by,
                ts=ts,
            )
            # 步骤 2~4：同事务级联撤回依赖深层记忆、拒绝关联候选、撤回关联小纸条
            rejected_candidate_ids = self._cascade_revoke_unlocked(
                primary_ids={mid},
                primary_hashes={c_hash} if c_hash else set(),
                reason=clean_reason,
                deleted_by=clean_deleted_by,
                ts=ts,
            )

        if rejected_candidate_ids:
            self.candidates.prune_candidate_meta(rejected_candidate_ids, now_ts=ts)
        return True

    # === 1. 墓碑管理（委托 TombstoneRepo） ===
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
        return self.tombstones.add_tombstone(
            target_table,
            target_id,
            content_hash=content_hash,
            reason=reason,
            deleted_by=deleted_by,
            now_ts=now_ts,
        )

    def is_tombstoned(
        self,
        *,
        target_table: str | None = None,
        target_id: str | None = None,
        content_hash: str | None = None,
    ) -> bool:
        return self.tombstones.is_tombstoned(
            target_table=target_table,
            target_id=target_id,
            content_hash=content_hash,
        )

    def is_knowledge_note_tombstoned(
        self,
        note_id: str,
        content: str = "",
        *,
        title: str = "",
    ) -> bool:
        return self.tombstones.is_knowledge_note_tombstoned(note_id, content, title=title)

    def revoke_knowledge_note(
        self,
        note_id: str,
        content: str = "",
        *,
        deleted_by: str = "manual_revoke",
        reason: str = "revoked",
        now_ts: int | None = None,
    ) -> int:
        return self.tombstones.revoke_knowledge_note(
            note_id,
            content,
            deleted_by=deleted_by,
            reason=reason,
            now_ts=now_ts,
        )

    # === 2. 候选深层记忆与脱敏元数据（委托 CandidateRepo） ===
    def save_candidate_meta(
        self,
        candidate_id: int,
        meta: CandidateMeta,
        *,
        now_ts: int | None = None,
    ) -> bool:
        return self.candidates.save_candidate_meta(candidate_id, meta, now_ts=now_ts)

    def get_candidate_meta(self, candidate_id: int) -> CandidateMeta:
        return self.candidates.get_candidate_meta(candidate_id)

    def get_candidate_meta_map(
        self,
        candidate_ids: Sequence[int] | None = None,
    ) -> dict[int, CandidateMeta]:
        return self.candidates.get_candidate_meta_map(candidate_ids)

    def prune_candidate_meta(
        self,
        candidate_ids: Sequence[int] | None = None,
        *,
        now_ts: int | None = None,
    ) -> int:
        return self.candidates.prune_candidate_meta(candidate_ids, now_ts=now_ts)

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
        return self.candidates.upsert_memory_candidate(
            session_id,
            content,
            subject_user_id=subject_user_id,
            category=category,
            source_message_ids=source_message_ids,
            source_memory_ids=source_memory_ids,
            confidence=confidence,
            affect_intensity=affect_intensity,
            expires_at=expires_at,
            now_ts=now_ts,
        )

    def get_candidate(self, candidate_id: int) -> MemoryCandidate | None:
        return self.candidates.get_candidate(candidate_id)

    def list_pending_candidates(
        self,
        limit: int = 20,
        *,
        now_ts: int | None = None,
    ) -> list[MemoryCandidate]:
        return self.candidates.list_pending_candidates(limit=limit, now_ts=now_ts)

    def count_pending_candidates(self, *, now_ts: int | None = None) -> int:
        return self.candidates.count_pending_candidates(now_ts=now_ts)

    def count_needs_approval_candidates(self, *, now_ts: int | None = None) -> int:
        return self.candidates.count_needs_approval_candidates(now_ts=now_ts)

    def list_needs_approval_candidates(
        self,
        limit: int = MAX_NEEDS_APPROVAL_CANDIDATES,
        *,
        now_ts: int | None = None,
        lazy_expire: bool = True,
    ) -> list[MemoryCandidate]:
        return self.candidates.list_needs_approval_candidates(
            limit=limit,
            now_ts=now_ts,
            lazy_expire=lazy_expire,
        )

    def list_consolidation_candidates(self, limit: int = 20) -> list[MemoryCandidate]:
        return self.candidates.list_consolidation_candidates(limit=limit)

    def mark_candidate_needs_approval(
        self,
        candidate_id: int,
        *,
        max_pending_approvals: int = MAX_NEEDS_APPROVAL_CANDIDATES,
        approval_ttl_seconds: int = NEEDS_APPROVAL_TTL_SECONDS,
        now_ts: int | None = None,
    ) -> str:
        return self.candidates.mark_candidate_needs_approval(
            candidate_id,
            max_pending_approvals=max_pending_approvals,
            approval_ttl_seconds=approval_ttl_seconds,
            now_ts=now_ts,
        )

    def reject_candidate(
        self,
        candidate_id: int,
        *,
        write_tombstone: bool = True,
        deleted_by: str = "owner_command",
        reason: str = "rejected",
        now_ts: int | None = None,
    ) -> str:
        return self.candidates.reject_candidate(
            candidate_id,
            write_tombstone=write_tombstone,
            deleted_by=deleted_by,
            reason=reason,
            now_ts=now_ts,
        )

    def update_candidate_status(
        self,
        candidate_id: int,
        status: str,
        *,
        now_ts: int | None = None,
    ) -> bool:
        return self.candidates.update_candidate_status(candidate_id, status, now_ts=now_ts)

    # === 3. 深层记忆（委托 DeepMemoryRepo） ===
    def promote_candidate_to_deep_memory(
        self,
        candidate_id: int,
        *,
        now_ts: int | None = None,
    ) -> int | None:
        return self.deep_memories.promote_candidate_to_deep_memory(candidate_id, now_ts=now_ts)

    def get_active_deep_memories(
        self,
        session_id: SessionId,
        *,
        limit: int = 10,
        now_ts: int | None = None,
    ) -> list[DeepMemory]:
        return self.deep_memories.get_active_deep_memories(session_id, limit=limit, now_ts=now_ts)

    def list_active_deep_memories_batch(
        self,
        *,
        after_id: int = 0,
        limit: int = 20,
    ) -> list[DeepMemory]:
        return self.deep_memories.list_active_deep_memories_batch(after_id=after_id, limit=limit)

    def update_deep_memory_state(
        self,
        memory_id: int,
        *,
        retention_weight: float | None = None,
        status: str | None = None,
        now_ts: int | None = None,
    ) -> bool:
        return self.deep_memories.update_deep_memory_state(
            memory_id,
            retention_weight=retention_weight,
            status=status,
            now_ts=now_ts,
        )

    def record_deep_memory_recall(
        self,
        memory_id: int,
        *,
        now_ts: int | None = None,
    ) -> bool:
        return self.deep_memories.record_deep_memory_recall(memory_id, now_ts=now_ts)

    # === 4. 前瞻小纸条（委托 ProspectiveNoteRepo） ===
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
        return self.prospective_notes.add_prospective_note(
            session_id,
            content,
            target_user_id=target_user_id,
            topic_hint=topic_hint,
            source_message_id=source_message_id,
            ttl_seconds=ttl_seconds,
            now_ts=now_ts,
        )

    def get_active_prospective_notes(
        self,
        session_id: SessionId,
        *,
        limit: int = MAX_ACTIVE_PROSPECTIVE_NOTES,
        now_ts: int | None = None,
    ) -> list[ProspectiveNote]:
        return self.prospective_notes.get_active_prospective_notes(
            session_id,
            limit=limit,
            now_ts=now_ts,
        )

    def list_active_prospective_notes_batch(
        self,
        *,
        after_id: int = 0,
        limit: int = 20,
    ) -> list[ProspectiveNote]:
        return self.prospective_notes.list_active_prospective_notes_batch(
            after_id=after_id,
            limit=limit,
        )

    def update_prospective_note_status(
        self,
        note_id: int,
        status: str,
        *,
        now_ts: int | None = None,
    ) -> bool:
        return self.prospective_notes.update_prospective_note_status(note_id, status, now_ts=now_ts)

    def mark_prospective_note_done(
        self,
        note_id: int,
        *,
        now_ts: int | None = None,
    ) -> bool:
        return self.prospective_notes.mark_prospective_note_done(note_id, now_ts=now_ts)

    # === 5. 确定性数值关系（委托 RelationRepo，0 LLM，公域禁写） ===
    def record_relation_interaction(
        self,
        session_id: SessionId,
        user_id: UserId,
        *,
        affinity_delta: float = 0.0,
        friction_delta: float = 0.0,
        now_ts: int | None = None,
    ) -> RelationState | None:
        return self.relations.record_relation_interaction(
            session_id,
            user_id,
            affinity_delta=affinity_delta,
            friction_delta=friction_delta,
            now_ts=now_ts,
        )

    def get_relation_state(
        self,
        session_id: SessionId,
        user_id: UserId,
    ) -> RelationState | None:
        return self.relations.get_relation_state(session_id, user_id)

    def get_relation_states_for_users(
        self,
        session_id: SessionId,
        user_ids: Sequence[UserId],
    ) -> list[RelationState]:
        return self.relations.get_relation_states_for_users(session_id, user_ids)
