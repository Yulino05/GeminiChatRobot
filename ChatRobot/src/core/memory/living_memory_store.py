"""活体记忆、前瞻小纸条、确定性数值关系与防复活墓碑子仓库（schema v8/v9）。

职责与边界：
- 管理 `memory_candidates`、`deep_memories`、`prospective_notes`、`relation_state` 与 `memory_tombstones` 五张表；
- 强制公域写隔离：`relation_state`、`prospective_notes` 与 `memory_candidates` 仅允许非公域 `group`/`dm` 会话写入；
- 维护前瞻小纸条单域活跃上限（<=5 条）与 TTL 钳制（3~7 天）、有界 `needs_approval` 队列（全局上限 20、
  TTL<=7 天且不延长已有更早过期时间）、脱敏候选来源/冲突窄 JSON 元数据（`cognitive:memory_candidate_meta`）
  以及撤回与墓碑同事务原子落盘和查询过滤；
- 不调用任何 LLM，不跨会话召回小纸条或深层记忆；
- 对外入口：`MAX_NEEDS_APPROVAL_CANDIDATES`、`NEEDS_APPROVAL_TTL_SECONDS`、`CANDIDATE_META_STATE_KEY`、
  `CandidateSourceKind`、`CANDIDATE_SOURCE_CONFIDENCE_CAPS`、`CandidateConflictStatus`、`CandidateMeta`、
  `make_candidate_meta`、`MemoryCandidate`、`DeepMemory`、`ProspectiveNote`、`RelationState`、
  `MemoryTombstone`、`compute_content_hash`、`is_writable_private_session`、`LivingMemoryRepository`。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import time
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
    normalize_user_id,
)
from core.memory.database import BaseRepository, SQLiteDatabase
from core.memory.scheduler_state_store import (
    MAX_PAYLOAD_JSON_BYTES,
    SchedulerStateRepository,
)
from platform_constants import BILI_PLATFORM_NAME

logger = logging.getLogger(__name__)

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


class LivingMemoryRepository(BaseRepository):
    """负责候选记忆、深层记忆、前瞻小纸条、确定性数值关系与防复活墓碑持久化。"""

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
            clauses.append("(content_hash != '' AND content_hash = ?)")
            params.append(clean_hash)
        if not clauses:
            return False
        row = self._conn.execute(
            f"SELECT 1 FROM memory_tombstones WHERE {' OR '.join(clauses)} LIMIT 1",
            params,
        ).fetchone()
        return row is not None

    def _has_tombstoned_source_ids_unlocked(self, source_memory_ids: Sequence[int]) -> bool:
        for src_id in source_memory_ids:
            src_key = str(src_id)
            for tbl in _SOURCE_MEMORY_TOMBSTONE_TABLES:
                if self._is_tombstoned_unlocked(target_table=tbl, target_id=src_key):
                    return True
        return False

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

        # 优先淘汰已终态或已不存在的候选条目
        active_rows = self._conn.execute(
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

        # 仍超限时，先按最旧 ID 驱逐非 needs_approval（pending）条目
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

        # 极端兜底：再按最旧 ID 驱逐剩余非保护条目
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
        ts = self._resolve_ts(now_ts)
        key = str(candidate_id)
        try:
            with self._lock:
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
        with self._lock:
            items = self._load_candidate_meta_items_unlocked()
        parsed = _deserialize_candidate_meta(items.get(str(candidate_id)))
        return parsed if parsed is not None else _DEFAULT_CANDIDATE_META

    def get_candidate_meta_map(
        self,
        candidate_ids: Sequence[int] | None = None,
    ) -> dict[int, CandidateMeta]:
        """批量读取已持久化的候选记忆脱敏元数据映射（缺键或异常时返回空/子集）。"""
        with self._lock:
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
        ts = self._resolve_ts(now_ts)
        try:
            with self._lock:
                items = self._load_candidate_meta_items_unlocked()
                if not items:
                    return 0
                if candidate_ids is not None:
                    remove_keys = {
                        str(int(cid)) for cid in candidate_ids if not isinstance(cid, bool)
                    }
                else:
                    active_rows = self._conn.execute(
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

    def is_knowledge_note_tombstoned(
        self,
        note_id: str,
        content: str = "",
        *,
        title: str = "",
    ) -> bool:
        """判定自我知识库笔记（`knowledge/auto_learned`）是否命中 `memory_tombstones`。"""
        clean_id = str(note_id or "").strip()
        clean_content = str(content or "").strip()
        clean_title = str(title or "").strip()
        with self._lock:
            if clean_id and self._is_tombstoned_unlocked(
                target_table="knowledge_notes",
                target_id=clean_id,
            ):
                return True
            if clean_content and self._is_tombstoned_unlocked(
                content_hash=compute_content_hash(clean_content),
            ):
                return True
            if clean_title and clean_content:
                combined_hash = compute_content_hash(f"{clean_title}\n{clean_content}")
                if self._is_tombstoned_unlocked(content_hash=combined_hash):
                    return True
        return False

    def revoke_knowledge_note(
        self,
        note_id: str,
        content: str = "",
        *,
        deleted_by: str = "manual_revoke",
        reason: str = "revoked",
        now_ts: int | None = None,
    ) -> int:
        """为自我知识库笔记写入 `knowledge_notes` 墓碑（不物理删除磁盘文件）。"""
        clean_id = str(note_id or "").strip()
        if not clean_id:
            raise ValueError("revoke_knowledge_note 必须提供非空 note_id")
        clean_content = str(content or "").strip()
        c_hash = compute_content_hash(clean_content) if clean_content else ""
        return self.add_tombstone(
            "knowledge_notes",
            clean_id,
            content_hash=c_hash,
            reason=reason,
            deleted_by=deleted_by,
            now_ts=now_ts,
        )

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
        existing = self._conn.execute(
            """
            SELECT 1 FROM memory_tombstones
            WHERE target_table = ? AND target_id = ? AND content_hash = ?
            LIMIT 1
            """,
            (target_table, target_id, content_hash),
        ).fetchone()
        if existing is not None:
            return False
        self._conn.execute(
            """
            INSERT INTO memory_tombstones (
                target_table, target_id, content_hash, reason, deleted_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (target_table, target_id, content_hash, reason, deleted_by, ts),
        )
        return True

    def _cascade_revoke_unlocked(
        self,
        *,
        primary_ids: set[int],
        primary_hashes: set[str],
        reason: str,
        deleted_by: str,
        ts: int,
    ) -> list[int]:
        """在调用方已持有的 `BEGIN IMMEDIATE` 事务内执行 4 步级联传播的第 2~4 步（零触碰 `summaries`）。

        返回被级联拒绝的候选 ID 列表，供调用方在 `COMMIT` 之后回收 `cognitive:memory_candidate_meta`。
        """
        clean_reason = str(reason or "").strip()
        clean_deleted_by = str(deleted_by or "").strip()
        affected_ids: set[int] = {int(pid) for pid in primary_ids}
        affected_hashes: set[str] = {
            str(h).strip().lower() for h in primary_hashes if str(h or "").strip()
        }

        # 步骤 2：级联撤销依赖深层记忆（source_memory_ids 命中或非空 content_hash 匹配，不动点传播）
        active_deep_rows = self._conn.execute(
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
                    self._conn.execute(
                        "UPDATE deep_memories SET status = 'revoked', updated_at = ? WHERE id = ?",
                        (ts, did),
                    )
                    self._insert_tombstone_if_absent_unlocked(
                        target_table="deep_memories",
                        target_id=str(did),
                        content_hash=d_hash,
                        reason=clean_reason,
                        deleted_by=clean_deleted_by,
                        ts=ts,
                    )
                    revoked_deep_ids.add(did)
                    affected_ids.add(did)
                    if d_hash:
                        affected_hashes.add(d_hash)
                    changed = True

        # 步骤 3：级联拒绝关联 pending / needs_approval 候选（元数据由调用方在 COMMIT 后回收）
        candidate_rows = self._conn.execute(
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
                self._conn.execute(
                    "UPDATE memory_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                    (ts, cid),
                )
                rejected_candidate_ids.append(cid)

        # 步骤 4：级联撤销关联活跃前瞻小纸条（按非空 content_hash 匹配）
        if affected_hashes:
            note_rows = self._conn.execute(
                "SELECT id, content FROM prospective_notes WHERE status = 'active'"
            ).fetchall()
            for nrow in note_rows:
                nid = int(nrow["id"])
                n_content = str(nrow["content"] or "").strip()
                n_hash = compute_content_hash(n_content) if n_content else ""
                if n_hash and n_hash in affected_hashes:
                    self._conn.execute(
                        "UPDATE prospective_notes SET status = 'revoked', updated_at = ? WHERE id = ?",
                        (ts, nid),
                    )

        return rejected_candidate_ids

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

    def get_candidate(self, candidate_id: int) -> MemoryCandidate | None:
        """按主键读取单条候选记忆快照；不存在返回 `None`。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM memory_candidates WHERE id = ?",
                (int(candidate_id),),
            ).fetchone()
        return self._row_to_candidate(row) if row is not None else None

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

    def count_pending_candidates(
        self,
        *,
        now_ts: int | None = None,
    ) -> int:
        """只读统计活跃 `pending` 候选总数（无上限截断、零 SQL 写入）。"""
        with self._lock:
            if now_ts is None:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM memory_candidates WHERE status = 'pending'"
                ).fetchone()
            else:
                ts = self._resolve_ts(now_ts)
                row = self._conn.execute(
                    """
                    SELECT COUNT(*) FROM memory_candidates
                    WHERE status = 'pending'
                      AND (expires_at IS NULL OR expires_at > ?)
                    """,
                    (ts,),
                ).fetchone()
        return int(row[0]) if row is not None else 0

    def _is_visible_needs_approval_row_unlocked(self, row: sqlite3.Row) -> bool:
        if not is_writable_private_session(str(row["session_id"])):
            return False
        cand_id = int(row["id"])
        c_hash = compute_content_hash(str(row["content"]))
        if self._is_tombstoned_unlocked(
            target_table="memory_candidates",
            target_id=str(cand_id),
            content_hash=c_hash,
        ):
            return False
        return not self._has_tombstoned_source_ids_unlocked(
            _parse_int_tuple(row["source_memory_ids"])
        )

    def count_needs_approval_candidates(
        self,
        *,
        now_ts: int | None = None,
    ) -> int:
        """只读统计可见的活跃 `needs_approval` 候选总数（无上限截断、零 SQL 写入，与列表可见性口径一致）。"""
        ts = self._resolve_ts(now_ts)
        count = 0
        with self._lock:
            cursor = self._conn.execute(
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

    def list_needs_approval_candidates(
        self,
        limit: int = MAX_NEEDS_APPROVAL_CANDIDATES,
        *,
        now_ts: int | None = None,
        lazy_expire: bool = True,
    ) -> list[MemoryCandidate]:
        """列出当前活跃的 `needs_approval` 候选（默认先惰性清理过期项并过滤非私域与墓碑）。"""
        eff_limit = max(1, int(limit))
        ts = self._resolve_ts(now_ts)
        expired_ids: list[int] = []
        results: list[MemoryCandidate] = []
        with self._lock:
            if lazy_expire:
                self._begin_tx()
                try:
                    expired_rows = self._conn.execute(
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
                        self._conn.execute(
                            """
                            UPDATE memory_candidates
                            SET status = 'expired', updated_at = ?
                            WHERE status = 'needs_approval'
                              AND expires_at IS NOT NULL
                              AND expires_at <= ?
                            """,
                            (ts, ts),
                        )
                    rows = self._conn.execute(
                        """
                        SELECT * FROM memory_candidates
                        WHERE status = 'needs_approval'
                          AND (expires_at IS NULL OR expires_at > ?)
                        ORDER BY id ASC
                        """,
                        (ts,),
                    ).fetchall()
                    for row in rows:
                        if not self._is_visible_needs_approval_row_unlocked(row):
                            continue
                        results.append(self._row_to_candidate(row))
                        if len(results) >= eff_limit:
                            break
                    self._conn.execute("COMMIT")
                except Exception:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                    raise
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM memory_candidates
                    WHERE status = 'needs_approval'
                      AND (expires_at IS NULL OR expires_at > ?)
                    ORDER BY id ASC
                    """,
                    (ts,),
                ).fetchall()
                for row in rows:
                    if not self._is_visible_needs_approval_row_unlocked(row):
                        continue
                    results.append(self._row_to_candidate(row))
                    if len(results) >= eff_limit:
                        break
        if expired_ids:
            self.prune_candidate_meta(expired_ids, now_ts=ts)
        return results

    def list_consolidation_candidates(
        self,
        limit: int = 20,
    ) -> list[MemoryCandidate]:
        """按确定性顺序返回供休眠巩固扫描的 `needs_approval` 与 `pending` 候选（先审后待）。"""
        eff_limit = max(1, int(limit))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM memory_candidates
                WHERE status IN ('pending', 'needs_approval')
                ORDER BY CASE status WHEN 'needs_approval' THEN 0 ELSE 1 END, id ASC
                LIMIT ?
                """,
                (eff_limit,),
            ).fetchall()
        return [self._row_to_candidate(r) for r in rows]

    def mark_candidate_needs_approval(
        self,
        candidate_id: int,
        *,
        max_pending_approvals: int = MAX_NEEDS_APPROVAL_CANDIDATES,
        approval_ttl_seconds: int = NEEDS_APPROVAL_TTL_SECONDS,
        now_ts: int | None = None,
    ) -> str:
        """在单个 `BEGIN IMMEDIATE` 事务内原子流转 `pending` 候选至有界 `needs_approval` 队列。

        返回值：`"moved"` / `"cap_reached"` / `"expired"` / `"rejected"` / `"not_eligible"`。
        """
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
        ts = self._resolve_ts(now_ts)
        cid = int(candidate_id)
        prune_ids: list[int] = []
        outcome = "not_eligible"

        with self._lock:
            self._begin_tx()
            try:
                expired_rows = self._conn.execute(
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
                    self._conn.execute(
                        """
                        UPDATE memory_candidates
                        SET status = 'expired', updated_at = ?
                        WHERE status = 'needs_approval'
                          AND expires_at IS NOT NULL
                          AND expires_at <= ?
                        """,
                        (ts, ts),
                    )
                    prune_ids.extend(expired_ids)

                row = self._conn.execute(
                    "SELECT * FROM memory_candidates WHERE id = ?",
                    (cid,),
                ).fetchone()
                if row is None or str(row["status"]) != "pending":
                    self._conn.execute("COMMIT")
                    outcome = "not_eligible"
                elif row["expires_at"] is not None and int(row["expires_at"]) <= ts:
                    self._conn.execute(
                        "UPDATE memory_candidates SET status = 'expired', updated_at = ? WHERE id = ?",
                        (ts, cid),
                    )
                    self._conn.execute("COMMIT")
                    prune_ids.append(cid)
                    outcome = "expired"
                elif (
                    not is_writable_private_session(str(row["session_id"]))
                    or self._is_tombstoned_unlocked(
                        target_table="memory_candidates",
                        target_id=str(cid),
                        content_hash=compute_content_hash(str(row["content"])),
                    )
                    or self._has_tombstoned_source_ids_unlocked(
                        _parse_int_tuple(row["source_memory_ids"])
                    )
                ):
                    self._conn.execute(
                        "UPDATE memory_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                        (ts, cid),
                    )
                    self._conn.execute("COMMIT")
                    prune_ids.append(cid)
                    outcome = "rejected"
                else:
                    count_row = self._conn.execute(
                        """
                        SELECT COUNT(*) AS cnt FROM memory_candidates
                        WHERE status = 'needs_approval'
                          AND (expires_at IS NULL OR expires_at > ?)
                        """,
                        (ts,),
                    ).fetchone()
                    active_approvals = int(count_row["cnt"]) if count_row is not None else 0
                    if active_approvals >= max_pending_approvals:
                        self._conn.execute("COMMIT")
                        outcome = "cap_reached"
                    else:
                        approval_deadline = ts + approval_ttl_seconds
                        existing_exp = (
                            int(row["expires_at"]) if row["expires_at"] is not None else None
                        )
                        new_expires_at = (
                            min(existing_exp, approval_deadline)
                            if existing_exp is not None
                            else approval_deadline
                        )
                        cursor = self._conn.execute(
                            """
                            UPDATE memory_candidates
                            SET status = 'needs_approval',
                                expires_at = ?,
                                updated_at = ?
                            WHERE id = ? AND status = 'pending'
                            """,
                            (new_expires_at, ts, cid),
                        )
                        self._conn.execute("COMMIT")
                        outcome = "moved" if int(cursor.rowcount) > 0 else "not_eligible"
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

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
        """原子拒绝候选记忆并可选同事务落墓碑防复活，同时回收其脱敏元数据。

        返回值：`"rejected"` / `"already_rejected"` / `"already_promoted"` / `"already_expired"` / `"not_found"`。
        """
        ts = self._resolve_ts(now_ts)
        cid = int(candidate_id)
        should_prune = False
        outcome = "not_found"

        with self._lock:
            self._begin_tx()
            try:
                row = self._conn.execute(
                    "SELECT id, status, content FROM memory_candidates WHERE id = ?",
                    (cid,),
                ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    outcome = "not_found"
                else:
                    current_status = str(row["status"])
                    if current_status == "rejected":
                        self._conn.execute("COMMIT")
                        should_prune = True
                        outcome = "already_rejected"
                    elif current_status == "promoted":
                        self._conn.execute("COMMIT")
                        outcome = "already_promoted"
                    elif current_status == "expired":
                        self._conn.execute("COMMIT")
                        should_prune = True
                        outcome = "already_expired"
                    else:
                        self._conn.execute(
                            "UPDATE memory_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                            (ts, cid),
                        )
                        if write_tombstone:
                            c_hash = compute_content_hash(str(row["content"]))
                            self._conn.execute(
                                """
                                INSERT INTO memory_tombstones (
                                    target_table, target_id, content_hash, reason, deleted_by, created_at
                                ) VALUES ('memory_candidates', ?, ?, ?, ?, ?)
                                """,
                                (str(cid), c_hash, reason.strip(), deleted_by.strip(), ts),
                            )
                        self._conn.execute("COMMIT")
                        should_prune = True
                        outcome = "rejected"
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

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
        ts = self._resolve_ts(now_ts)
        cid = int(candidate_id)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE memory_candidates SET status = ?, updated_at = ? WHERE id = ?",
                (clean_status, ts, cid),
            )
            updated = int(cursor.rowcount) > 0
        if updated and clean_status in _TERMINAL_CANDIDATE_STATUSES:
            self.prune_candidate_meta([cid], now_ts=ts)
        return updated

    # === 3. 深层记忆 ===
    def promote_candidate_to_deep_memory(
        self,
        candidate_id: int,
        *,
        now_ts: int | None = None,
    ) -> int | None:
        ts = self._resolve_ts(now_ts)
        cid = int(candidate_id)
        should_prune = False
        deep_id: int | None = None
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
                prev_status = str(row["status"])
                if prev_status not in ("pending", "needs_approval"):
                    self._conn.execute("COMMIT")
                    return None
                if not is_writable_private_session(str(row["session_id"])):
                    self._conn.execute(
                        "UPDATE memory_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                        (ts, cid),
                    )
                    self._conn.execute("COMMIT")
                    should_prune = True
                elif row["expires_at"] is not None and int(row["expires_at"]) <= ts:
                    self._conn.execute(
                        "UPDATE memory_candidates SET status = 'expired', updated_at = ? WHERE id = ?",
                        (ts, cid),
                    )
                    self._conn.execute("COMMIT")
                    should_prune = True
                elif self._is_tombstoned_unlocked(
                    target_table="memory_candidates",
                    target_id=str(cid),
                    content_hash=compute_content_hash(str(row["content"])),
                ) or self._has_tombstoned_source_ids_unlocked(
                    _parse_int_tuple(row["source_memory_ids"])
                ):
                    self._conn.execute(
                        "UPDATE memory_candidates SET status = 'rejected', updated_at = ? WHERE id = ?",
                        (ts, cid),
                    )
                    self._conn.execute("COMMIT")
                    should_prune = True
                else:
                    # 仅清除由 needs_approval 队列写入的 7 天审批 TTL；若候选本身带有更早过期时间则保留
                    if prev_status == "needs_approval" and row["expires_at"] is not None:
                        row_exp = int(row["expires_at"])
                        queue_deadline = int(row["updated_at"]) + NEEDS_APPROVAL_TTL_SECONDS
                        deep_expires_at: int | None = row_exp if row_exp < queue_deadline else None
                    else:
                        deep_expires_at = (
                            int(row["expires_at"]) if row["expires_at"] is not None else None
                        )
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
                            deep_expires_at,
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
                    should_prune = True
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        if should_prune:
            self.prune_candidate_meta([cid], now_ts=ts)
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
                clean_content = str(row["content"] or "").strip()
                c_hash = compute_content_hash(clean_content) if clean_content else ""
                if self._is_tombstoned_unlocked(
                    target_table="deep_memories",
                    target_id=str(row["id"]),
                    content_hash=c_hash,
                ) or self._has_tombstoned_source_ids_unlocked(
                    _parse_int_tuple(row["source_memory_ids"])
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
        """单事务 4 步级联撤回深层记忆（写入墓碑并级联撤回/拒绝活体关联记录，零触碰 `summaries`）。"""
        ts = self._resolve_ts(now_ts)
        mid = int(memory_id)
        clean_reason = str(reason or "").strip()
        clean_deleted_by = str(deleted_by or "").strip()
        rejected_candidate_ids: list[int] = []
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
                clean_content = str(row["content"] or "").strip()
                c_hash = compute_content_hash(clean_content) if clean_content else ""
                # 步骤 1：主记录置 revoked + 写入主墓碑（含非空 content_hash）
                self._conn.execute(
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
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        if rejected_candidate_ids:
            self.prune_candidate_meta(rejected_candidate_ids, now_ts=ts)
        return True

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
