"""活体记忆、前瞻小纸条、确定性数值关系与墓碑领域模型、常量与纯校验函数。"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from core.identifiers import (
    SessionId,
    SessionKind,
    UserId,
    extract_platform,
    get_session_kind,
    normalize_session_id,
)
from platform_constants import BILI_PLATFORM_NAME

MIN_PROSPECTIVE_NOTE_TTL_SECONDS: int = 3 * 86400
MAX_PROSPECTIVE_NOTE_TTL_SECONDS: int = 7 * 86400
DEFAULT_PROSPECTIVE_NOTE_TTL_SECONDS: int = 5 * 86400
MAX_ACTIVE_PROSPECTIVE_NOTES: int = 5
FRICTION_HALF_LIFE_DAYS: float = 3.0

MAX_NEEDS_APPROVAL_CANDIDATES: int = 20
NEEDS_APPROVAL_TTL_SECONDS: int = 7 * 86400
CANDIDATE_META_STATE_KEY: str = "cognitive:memory_candidate_meta"
_CANDIDATE_META_SCHEMA_VERSION: int = 1
_MAX_CONFLICT_TARGET_IDS: int = 8

_CANDIDATE_STATUSES: frozenset[str] = frozenset(
    {"pending", "needs_approval", "promoted", "rejected", "expired"}
)
_TERMINAL_CANDIDATE_STATUSES: frozenset[str] = frozenset({"promoted", "rejected", "expired"})
_DEEP_MEMORY_STATUSES: frozenset[str] = frozenset({"active", "revoked", "expired"})
_NOTE_STATUSES: frozenset[str] = frozenset({"active", "done", "expired", "revoked"})
_PUBLIC_PLATFORMS: frozenset[str] = frozenset({BILI_PLATFORM_NAME, "public"})
_SOURCE_MEMORY_TOMBSTONE_TABLES: tuple[str, ...] = ("deep_memories", "owner_memories", "messages")
_WHITESPACE_RE = re.compile(r"\s+")


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class CandidateSourceKind(StrEnum):
    """候选记忆来源分类枚举（决定置信度封顶与晋升资格）。"""

    USER_EXPLICIT = "user_explicit"
    INFERRED = "inferred"
    SUMMARY = "summary"
    EXTERNAL_MEDIA = "external_media"


CANDIDATE_SOURCE_CONFIDENCE_CAPS: Mapping[CandidateSourceKind, float] = MappingProxyType(
    {
        CandidateSourceKind.USER_EXPLICIT: 0.85,
        CandidateSourceKind.INFERRED: 0.72,
        CandidateSourceKind.SUMMARY: 0.70,
        CandidateSourceKind.EXTERNAL_MEDIA: 0.55,
    }
)


class CandidateConflictStatus(StrEnum):
    """候选记忆与既有深层记忆的轻量冲突标记。"""

    NONE = "none"
    POTENTIAL_CONFLICT = "potential_conflict"
    SUPERSEDED = "superseded"


@dataclass(frozen=True)
class CandidateMeta:
    """候选记忆脱敏来源与冲突元数据（仅含枚举、封顶值与整数目标 ID）。"""

    source_kind: CandidateSourceKind = CandidateSourceKind.INFERRED
    confidence_cap: float = 0.72
    conflict_status: CandidateConflictStatus = CandidateConflictStatus.NONE
    conflict_target_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        src = (
            self.source_kind
            if isinstance(self.source_kind, CandidateSourceKind)
            else CandidateSourceKind(str(self.source_kind).strip())
        )
        conflict = (
            self.conflict_status
            if isinstance(self.conflict_status, CandidateConflictStatus)
            else CandidateConflictStatus(str(self.conflict_status).strip())
        )
        max_cap = CANDIDATE_SOURCE_CONFIDENCE_CAPS[src]
        raw_cap = float(self.confidence_cap)
        if not math.isfinite(raw_cap):
            raise ValueError("confidence_cap 必须为有限浮点数")
        cap = _clamp(raw_cap, 0.0, max_cap)
        targets = tuple(
            dict.fromkeys(
                int(item)
                for item in self.conflict_target_ids
                if not isinstance(item, bool) and int(item) > 0
            )
        )[:_MAX_CONFLICT_TARGET_IDS]
        object.__setattr__(self, "source_kind", src)
        object.__setattr__(self, "confidence_cap", cap)
        object.__setattr__(self, "conflict_status", conflict)
        object.__setattr__(self, "conflict_target_ids", targets)


def make_candidate_meta(
    source_kind: CandidateSourceKind | str = CandidateSourceKind.INFERRED,
    *,
    confidence_cap: float | None = None,
    conflict_status: CandidateConflictStatus | str = CandidateConflictStatus.NONE,
    conflict_target_ids: Sequence[int] = (),
) -> CandidateMeta:
    """构造按来源自动对齐置信度上限的 `CandidateMeta`。"""
    src = (
        source_kind
        if isinstance(source_kind, CandidateSourceKind)
        else CandidateSourceKind(str(source_kind).strip())
    )
    eff_cap = CANDIDATE_SOURCE_CONFIDENCE_CAPS[src] if confidence_cap is None else confidence_cap
    conflict = (
        conflict_status
        if isinstance(conflict_status, CandidateConflictStatus)
        else CandidateConflictStatus(str(conflict_status).strip())
    )
    return CandidateMeta(
        source_kind=src,
        confidence_cap=eff_cap,
        conflict_status=conflict,
        conflict_target_ids=tuple(conflict_target_ids),
    )


_DEFAULT_CANDIDATE_META = make_candidate_meta(CandidateSourceKind.INFERRED)


def _serialize_candidate_meta(meta: CandidateMeta) -> dict[str, Any]:
    return {
        "src": meta.source_kind.value,
        "cap": round(float(meta.confidence_cap), 4),
        "conflict": meta.conflict_status.value,
        "targets": list(meta.conflict_target_ids),
    }


def _deserialize_candidate_meta(raw: Any) -> CandidateMeta | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        src = CandidateSourceKind(str(raw.get("src", "")).strip())
        conflict = CandidateConflictStatus(
            str(raw.get("conflict", CandidateConflictStatus.NONE.value)).strip()
        )
        raw_cap = raw.get("cap", CANDIDATE_SOURCE_CONFIDENCE_CAPS[src])
        if isinstance(raw_cap, bool) or not isinstance(raw_cap, (int, float)):
            return None
        raw_targets = raw.get("targets", ())
        if not isinstance(raw_targets, (list, tuple)):
            return None
        targets = tuple(
            int(item)
            for item in raw_targets
            if isinstance(item, int) and not isinstance(item, bool)
        )
        return CandidateMeta(
            source_kind=src,
            confidence_cap=float(raw_cap),
            conflict_status=conflict,
            conflict_target_ids=targets,
        )
    except (TypeError, ValueError):
        return None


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
