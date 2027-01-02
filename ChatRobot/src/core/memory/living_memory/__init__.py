"""活体记忆、前瞻小纸条、确定性数值关系与防复活墓碑子仓库包。"""

from __future__ import annotations

from core.memory.living_memory.candidate_repo import CandidateRepo
from core.memory.living_memory.deep_memory_repo import DeepMemoryRepo
from core.memory.living_memory.models import (
    CANDIDATE_META_STATE_KEY,
    CANDIDATE_SOURCE_CONFIDENCE_CAPS,
    DEFAULT_PROSPECTIVE_NOTE_TTL_SECONDS,
    FRICTION_HALF_LIFE_DAYS,
    MAX_ACTIVE_PROSPECTIVE_NOTES,
    MAX_NEEDS_APPROVAL_CANDIDATES,
    MAX_PROSPECTIVE_NOTE_TTL_SECONDS,
    MIN_PROSPECTIVE_NOTE_TTL_SECONDS,
    NEEDS_APPROVAL_TTL_SECONDS,
    CandidateConflictStatus,
    CandidateMeta,
    CandidateSourceKind,
    DeepMemory,
    MemoryCandidate,
    MemoryTombstone,
    ProspectiveNote,
    RelationState,
    compute_content_hash,
    is_writable_private_session,
    make_candidate_meta,
)
from core.memory.living_memory.prospective_note_repo import ProspectiveNoteRepo
from core.memory.living_memory.relation_repo import RelationRepo
from core.memory.living_memory.repository import LivingMemoryRepository
from core.memory.living_memory.tombstone_repo import TombstoneRepo
from core.memory.living_memory.tx import LivingMemoryTxContext

__all__ = [
    "CANDIDATE_META_STATE_KEY",
    "CANDIDATE_SOURCE_CONFIDENCE_CAPS",
    "DEFAULT_PROSPECTIVE_NOTE_TTL_SECONDS",
    "FRICTION_HALF_LIFE_DAYS",
    "MAX_ACTIVE_PROSPECTIVE_NOTES",
    "MAX_NEEDS_APPROVAL_CANDIDATES",
    "MAX_PROSPECTIVE_NOTE_TTL_SECONDS",
    "MIN_PROSPECTIVE_NOTE_TTL_SECONDS",
    "NEEDS_APPROVAL_TTL_SECONDS",
    "CandidateConflictStatus",
    "CandidateMeta",
    "CandidateRepo",
    "CandidateSourceKind",
    "DeepMemory",
    "DeepMemoryRepo",
    "LivingMemoryRepository",
    "LivingMemoryTxContext",
    "MemoryCandidate",
    "MemoryTombstone",
    "ProspectiveNote",
    "ProspectiveNoteRepo",
    "RelationRepo",
    "RelationState",
    "TombstoneRepo",
    "compute_content_hash",
    "is_writable_private_session",
    "make_candidate_meta",
]
