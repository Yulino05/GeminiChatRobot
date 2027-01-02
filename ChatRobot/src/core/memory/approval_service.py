"""活体记忆候选审批唯一写入服务（Desktop 控制中心与 `/记忆` 指令共用）。

职责与边界：
- 仅依赖 `core.memory.store.MemoryStore` 与 `core.memory.living_memory_store`，
  严禁持有 `BotBrain` 或导入 `adapters/`、`integrations/`、`tools/`；
- 作为 `needs_approval` 候选晋升 `deep_memories` 与拒绝写入 `memory_tombstones` 的
  唯一业务协调路径，确保桌面端与私聊指令状态码、过期语义、锁内原子性与墓碑防复活完全一致。
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.memory.living_memory_store import (
    MAX_NEEDS_APPROVAL_CANDIDATES,
    CandidateConflictStatus,
    CandidateMeta,
    CandidateSourceKind,
    MemoryCandidate,
)
from core.memory.store import MemoryStore

_MAX_SQLITE_INT64: int = (1 << 63) - 1

_APPROVE_NON_ELIGIBLE_MAP: dict[str, str] = {
    "promoted": "already_promoted",
    "rejected": "already_rejected",
    "expired": "already_expired",
    "pending": "not_ready_pending",
}

_REJECT_NON_ELIGIBLE_MAP: dict[str, str] = {
    "rejected": "already_rejected",
    "promoted": "already_promoted",
    "expired": "already_expired",
    "pending": "not_ready_pending",
}


@dataclass(frozen=True)
class ApprovalOutcome:
    """活体记忆审批或拒绝的标准化结构结果。"""

    ok: bool
    action: str
    candidate_id: int
    result: str
    prev_status: str
    deep_memory_id: int | None = None
    tombstone_written: bool = False

    def to_desktop_dict(self) -> dict[str, Any]:
        if self.action == "approve":
            return {
                "ok": self.ok,
                "action": "approve",
                "candidate_id": self.candidate_id,
                "result": self.result,
                "deep_memory_id": self.deep_memory_id,
            }
        return {
            "ok": self.ok,
            "action": "reject",
            "candidate_id": self.candidate_id,
            "result": self.result,
            "tombstone_written": self.tombstone_written,
        }


def _is_valid_candidate_id(candidate_id: Any) -> bool:
    return (
        not isinstance(candidate_id, bool)
        and isinstance(candidate_id, int)
        and 0 < candidate_id <= _MAX_SQLITE_INT64
    )


class MemoryApprovalService:
    """统一的活体记忆待审查询、通过晋升与拒绝落墓碑服务。"""

    def __init__(self, memory: MemoryStore) -> None:
        self._memory = memory

    def count_needs_approval_readonly(self, *, now_ts: int | None = None) -> int:
        living = getattr(self._memory, "living", None)
        if living is None:
            return 0
        count_fn = getattr(living, "count_needs_approval_candidates", None)
        if not callable(count_fn):
            return 0
        ts = int(now_ts) if now_ts is not None else int(time.time())
        return max(0, int(count_fn(now_ts=ts)))

    def count_pending_candidates_readonly(self, *, now_ts: int | None = None) -> int:
        living = getattr(self._memory, "living", None)
        if living is None:
            return 0
        count_fn = getattr(living, "count_pending_candidates", None)
        if not callable(count_fn):
            return 0
        ts = int(now_ts) if now_ts is not None else int(time.time())
        return max(0, int(count_fn(now_ts=ts)))

    def list_pending_with_meta(
        self,
        *,
        limit: int = MAX_NEEDS_APPROVAL_CANDIDATES,
        now_ts: int | None = None,
        lazy_expire: bool = False,
    ) -> tuple[list[MemoryCandidate], dict[int, CandidateMeta]]:
        clamped_limit = max(1, min(int(limit), MAX_NEEDS_APPROVAL_CANDIDATES))
        ts = int(now_ts) if now_ts is not None else int(time.time())
        living = self._memory.living
        candidates = living.list_needs_approval_candidates(
            limit=clamped_limit,
            now_ts=ts,
            lazy_expire=lazy_expire,
        )
        if not candidates:
            return [], {}
        meta_map = living.get_candidate_meta_map([c.id for c in candidates])
        return candidates, meta_map

    def list_pending_desktop_views(
        self,
        *,
        limit: int = MAX_NEEDS_APPROVAL_CANDIDATES,
        now_ts: int | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        candidates, meta_map = self.list_pending_with_meta(
            limit=limit,
            now_ts=now_ts,
            lazy_expire=False,
        )
        if not candidates:
            return ()
        items: list[dict[str, Any]] = []
        for cand in candidates:
            meta = meta_map.get(cand.id)
            source_kind = (
                meta.source_kind.value if meta is not None else CandidateSourceKind.INFERRED.value
            )
            conflict_status = (
                meta.conflict_status.value
                if meta is not None
                else CandidateConflictStatus.NONE.value
            )
            conflict_targets = list(meta.conflict_target_ids) if meta is not None else []
            items.append(
                {
                    "candidate_id": int(cand.id),
                    "category": str(cand.category or "general"),
                    "summary": str(cand.content or ""),
                    "source_kind": source_kind,
                    "confidence": float(cand.confidence),
                    "conflict_status": conflict_status,
                    "conflict_target_ids": conflict_targets,
                    "evidence_count": int(cand.evidence_count),
                    "created_at": int(cand.created_at),
                    "expires_at": cand.expires_at,
                }
            )
        return tuple(items)

    def approve(
        self,
        candidate_id: int,
        *,
        now_ts: int | None = None,
    ) -> ApprovalOutcome:
        if not _is_valid_candidate_id(candidate_id):
            return ApprovalOutcome(
                ok=False,
                action="approve",
                candidate_id=0,
                result="invalid_id",
                prev_status="none",
            )

        ts = int(now_ts) if now_ts is not None else int(time.time())
        living = self._memory.living
        candidate = living.get_candidate(candidate_id)
        if candidate is None:
            return ApprovalOutcome(
                ok=False,
                action="approve",
                candidate_id=candidate_id,
                result="not_found",
                prev_status="none",
            )

        prev_status = candidate.status
        if prev_status != "needs_approval":
            return ApprovalOutcome(
                ok=False,
                action="approve",
                candidate_id=candidate_id,
                result=_APPROVE_NON_ELIGIBLE_MAP.get(prev_status, "not_eligible"),
                prev_status=prev_status,
            )

        deep_id = living.promote_candidate_to_deep_memory(candidate_id, now_ts=ts)
        if deep_id is not None:
            return ApprovalOutcome(
                ok=True,
                action="approve",
                candidate_id=candidate_id,
                result="approved",
                prev_status=prev_status,
                deep_memory_id=int(deep_id),
            )

        refreshed = living.get_candidate(candidate_id)
        refreshed_status = refreshed.status if refreshed is not None else "none"
        if refreshed_status == "expired":
            result_code = "expired"
        elif refreshed_status == "rejected":
            result_code = "rejected_ineligible"
        elif refreshed_status == "promoted":
            result_code = "already_promoted"
        else:
            result_code = "not_eligible"
        return ApprovalOutcome(
            ok=False,
            action="approve",
            candidate_id=candidate_id,
            result=result_code,
            prev_status=prev_status,
        )

    def reject(
        self,
        candidate_id: int,
        *,
        deleted_by: str = "desktop_owner",
        now_ts: int | None = None,
    ) -> ApprovalOutcome:
        if not _is_valid_candidate_id(candidate_id):
            return ApprovalOutcome(
                ok=False,
                action="reject",
                candidate_id=0,
                result="invalid_id",
                prev_status="none",
            )

        living = self._memory.living
        # 在共享 SQLite 可重入锁内原子校验状态、过期与拒绝落墓碑，消除过期候选被误落墓碑的 TOCTOU 窗口
        with self._memory.db.lock:
            ts = int(now_ts) if now_ts is not None else int(time.time())
            candidate = living.get_candidate(candidate_id)
            if candidate is None:
                return ApprovalOutcome(
                    ok=False,
                    action="reject",
                    candidate_id=candidate_id,
                    result="not_found",
                    prev_status="none",
                )

            prev_status = candidate.status
            if prev_status != "needs_approval":
                return ApprovalOutcome(
                    ok=False,
                    action="reject",
                    candidate_id=candidate_id,
                    result=_REJECT_NON_ELIGIBLE_MAP.get(prev_status, "not_eligible"),
                    prev_status=prev_status,
                )

            if candidate.expires_at is not None and candidate.expires_at <= ts:
                living.update_candidate_status(candidate_id, "expired", now_ts=ts)
                return ApprovalOutcome(
                    ok=False,
                    action="reject",
                    candidate_id=candidate_id,
                    result="expired",
                    prev_status=prev_status,
                )

            outcome = living.reject_candidate(
                candidate_id,
                write_tombstone=True,
                deleted_by=deleted_by,
                reason="owner_rejected",
                now_ts=ts,
            )

        ok = outcome == "rejected"
        return ApprovalOutcome(
            ok=ok,
            action="reject",
            candidate_id=candidate_id,
            result=outcome,
            prev_status=prev_status,
            tombstone_written=ok,
        )


__all__ = [
    "ApprovalOutcome",
    "MemoryApprovalService",
]
