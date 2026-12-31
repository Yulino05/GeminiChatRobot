"""P1 休眠期分批记忆巩固与动态遗忘纯确定性执行器（0 LLM，显式时钟注入）。

职责与边界：
- 提供动态遗忘强化纯计算公式 `compute_retention_weight`；
- 提供分批幂等小事务执行器 `run_sleep_consolidation_batch`，每轮以独立小事务结算候选待审转入/过期/墓碑拒绝
  （覆盖 `pending` 与 `needs_approval`）、深层记忆权重衰减与墓碑联级失效、以及过期前瞻小纸条清理；
- 严格遵循单轨审批：休眠巩固绝不自动晋升 `deep_memories`，达标候选仅通过有界 `mark_candidate_needs_approval`
  转入 `needs_approval` 队列（满额留 `pending` 且计数 `approval_deferred_by_cap`），并在事务提交后返回
  不可变 `ConsolidationReport`；
- 严禁导入隐式时钟、随机数或任何外设平台模块；
- 对外入口：`H0_DAYS`、`RECALL_BETA`、`AFFECT_GAMMA`、`EXPIRE_WEIGHT_THRESHOLD`、
  `DEFAULT_CONSOLIDATION_BATCH_SIZE`、`ConsolidationReport`、`compute_retention_weight`、
  `run_sleep_consolidation_batch`。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from core.memory.living_memory_store import (
    CandidateSourceKind,
    compute_content_hash,
    is_writable_private_session,
)

if TYPE_CHECKING:
    from core.memory.living_memory_store import (
        DeepMemory,
        LivingMemoryRepository,
        MemoryCandidate,
    )

H0_DAYS: float = 14.0
RECALL_BETA: float = 0.5
AFFECT_GAMMA: float = 0.6
EXPIRE_WEIGHT_THRESHOLD: float = 0.05

MIN_PROMOTION_EVIDENCE_COUNT: int = 2
MIN_PROMOTION_SPAN_SECONDS: int = 86400
MIN_PROMOTION_CONFIDENCE: float = 0.75
SENSITIVE_CANDIDATE_CATEGORY: str = "owner_sensitive"
DEFAULT_CONSOLIDATION_BATCH_SIZE: int = 20

_SOURCE_MEMORY_TABLES: tuple[str, ...] = ("deep_memories", "owner_memories", "messages")


@dataclass(frozen=True)
class ConsolidationReport:
    """单批休眠巩固的不可变执行摘要（`approval_required_ids` 在事务提交后返回外部处理）。"""

    candidates_scanned: int = 0
    promoted_ids: tuple[int, ...] = ()
    approval_required_ids: tuple[int, ...] = ()
    candidates_rejected: int = 0
    candidates_expired: int = 0
    memories_decayed: int = 0
    memories_expired: int = 0
    memories_revoked_by_tombstone: int = 0
    notes_expired: int = 0
    approval_deferred_by_cap: int = 0


def compute_retention_weight(
    delta_days: float,
    recall_count: int,
    affect_intensity: float,
    *,
    h0_days: float = H0_DAYS,
    beta: float = RECALL_BETA,
    gamma: float = AFFECT_GAMMA,
) -> float:
    """按记忆年龄、累计被召回次数与情感强度纯函数计算保留权重（钳制于 `[0.0, 1.0]`）。"""
    eff_delta = max(0.0, float(delta_days))
    eff_recall = max(0, int(recall_count))
    eff_affect = max(0.0, min(1.0, float(affect_intensity)))
    eff_h0 = max(1e-6, float(h0_days))
    eff_beta = max(0.0, float(beta))
    eff_gamma = max(0.0, float(gamma))

    effective_half_life = (
        eff_h0 * (1.0 + eff_beta * math.log(1.0 + eff_recall)) * (1.0 + eff_gamma * eff_affect)
    )
    weight = math.exp(-eff_delta / effective_half_life)
    return max(0.0, min(1.0, weight))


def _has_tombstoned_source_ids(
    living_repo: LivingMemoryRepository,
    source_memory_ids: tuple[int, ...],
) -> bool:
    for src_id in source_memory_ids:
        src_key = str(src_id)
        for tbl in _SOURCE_MEMORY_TABLES:
            if living_repo.is_tombstoned(target_table=tbl, target_id=src_key):
                return True
    return False


def _is_candidate_tombstoned(
    living_repo: LivingMemoryRepository,
    candidate: MemoryCandidate,
) -> bool:
    if living_repo.is_tombstoned(
        target_table="memory_candidates",
        target_id=str(candidate.id),
        content_hash=compute_content_hash(candidate.content),
    ):
        return True
    return _has_tombstoned_source_ids(living_repo, candidate.source_memory_ids)


def _is_deep_memory_tombstoned(
    living_repo: LivingMemoryRepository,
    memory: DeepMemory,
) -> bool:
    if living_repo.is_tombstoned(
        target_table="deep_memories",
        target_id=str(memory.id),
        content_hash=compute_content_hash(memory.content),
    ):
        return True
    if memory.source_candidate_id is not None and living_repo.is_tombstoned(
        target_table="memory_candidates",
        target_id=str(memory.source_candidate_id),
    ):
        return True
    return _has_tombstoned_source_ids(living_repo, memory.source_memory_ids)


def run_sleep_consolidation_batch(
    living_repo: LivingMemoryRepository,
    *,
    now_ts: int,
    batch_size: int = DEFAULT_CONSOLIDATION_BATCH_SIZE,
) -> ConsolidationReport:
    """执行单轮分批幂等休眠记忆巩固（每条状态变更均为独立小事务，支持跨重启断点续跑）。"""
    if isinstance(now_ts, bool) or not isinstance(now_ts, int):
        raise TypeError("now_ts 必须为显式整数时间戳")
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
        raise ValueError("batch_size 必须为正整数")

    ts = now_ts
    eff_batch = batch_size

    candidates_scanned = 0
    approval_required_ids: list[int] = []
    candidates_rejected = 0
    candidates_expired = 0
    approval_deferred_by_cap = 0

    # 1. 候选记忆分批结算（同步扫描 needs_approval + pending；严禁自动晋升深层记忆）
    candidate_meta_map = living_repo.get_candidate_meta_map()
    seen_candidate_ids: set[int] = set()
    candidate_actions = 0
    fetch_window = eff_batch
    while candidate_actions < eff_batch:
        fetched = living_repo.list_consolidation_candidates(limit=fetch_window)
        new_items = [item for item in fetched if item.id not in seen_candidate_ids]
        if not new_items:
            break
        for candidate in new_items:
            if candidate_actions >= eff_batch:
                break
            seen_candidate_ids.add(candidate.id)
            candidates_scanned += 1

            if candidate.expires_at is not None and candidate.expires_at <= ts:
                if living_repo.update_candidate_status(candidate.id, "expired", now_ts=ts):
                    candidates_expired += 1
                    candidate_actions += 1
                continue

            if _is_candidate_tombstoned(living_repo, candidate):
                if living_repo.update_candidate_status(candidate.id, "rejected", now_ts=ts):
                    candidates_rejected += 1
                    candidate_actions += 1
                continue

            if not is_writable_private_session(candidate.session_id):
                if living_repo.update_candidate_status(candidate.id, "rejected", now_ts=ts):
                    candidates_rejected += 1
                    candidate_actions += 1
                continue

            # 已在 needs_approval 队列中的有效候选仅做 TTL/墓碑/非私域巡检，绝不自动晋升
            if candidate.status == "needs_approval":
                continue

            meta = candidate_meta_map.get(candidate.id)
            if meta is not None and meta.source_kind == CandidateSourceKind.EXTERNAL_MEDIA:
                continue

            span_seconds = candidate.last_seen_at - candidate.first_seen_at
            if (
                candidate.evidence_count >= MIN_PROMOTION_EVIDENCE_COUNT
                and span_seconds >= MIN_PROMOTION_SPAN_SECONDS
                and candidate.confidence >= MIN_PROMOTION_CONFIDENCE
            ):
                outcome = living_repo.mark_candidate_needs_approval(
                    candidate.id,
                    now_ts=ts,
                )
                if outcome == "moved":
                    approval_required_ids.append(candidate.id)
                    candidate_actions += 1
                elif outcome == "cap_reached":
                    approval_deferred_by_cap += 1
                    candidate_actions += 1
                elif outcome == "expired":
                    candidates_expired += 1
                    candidate_actions += 1
                elif outcome == "rejected":
                    candidates_rejected += 1
                    candidate_actions += 1

        if len(fetched) < fetch_window or candidate_actions >= eff_batch:
            break
        fetch_window += eff_batch

    # 2. 深层记忆分批代谢与墓碑联级失效（同一 now_ts 已结算行 0 写入跳过，保障续跑与幂等）
    memories_decayed = 0
    memories_expired = 0
    memories_revoked_by_tombstone = 0
    memory_actions = 0
    mem_cursor = 0
    while memory_actions < eff_batch:
        mem_page = living_repo.list_active_deep_memories_batch(
            after_id=mem_cursor,
            limit=eff_batch,
        )
        if not mem_page:
            break
        for mem in mem_page:
            mem_cursor = mem.id
            if memory_actions >= eff_batch:
                break

            if _is_deep_memory_tombstoned(living_repo, mem):
                if living_repo.update_deep_memory_state(mem.id, status="revoked", now_ts=ts):
                    memories_revoked_by_tombstone += 1
                    memory_actions += 1
                continue

            if mem.expires_at is not None and mem.expires_at <= ts:
                if living_repo.update_deep_memory_state(
                    mem.id,
                    retention_weight=0.0,
                    status="expired",
                    now_ts=ts,
                ):
                    memories_expired += 1
                    memory_actions += 1
                continue

            delta_days = max(0.0, (ts - mem.last_confirmed_at) / 86400.0)
            new_weight = compute_retention_weight(
                delta_days,
                mem.recall_count,
                mem.affect_intensity,
            )
            if new_weight < EXPIRE_WEIGHT_THRESHOLD:
                if living_repo.update_deep_memory_state(
                    mem.id,
                    retention_weight=new_weight,
                    status="expired",
                    now_ts=ts,
                ):
                    memories_expired += 1
                    memory_actions += 1
                continue

            if mem.updated_at >= ts and abs(new_weight - mem.retention_weight) <= 1e-12:
                continue

            if living_repo.update_deep_memory_state(
                mem.id,
                retention_weight=new_weight,
                status="active",
                now_ts=ts,
            ):
                memories_decayed += 1
                memory_actions += 1

        if len(mem_page) < eff_batch:
            break

    # 3. 前瞻小纸条分批过期归档与墓碑失效
    notes_expired = 0
    note_actions = 0
    note_cursor = 0
    while note_actions < eff_batch:
        note_page = living_repo.list_active_prospective_notes_batch(
            after_id=note_cursor,
            limit=eff_batch,
        )
        if not note_page:
            break
        for note in note_page:
            note_cursor = note.id
            if note_actions >= eff_batch:
                break
            if living_repo.is_tombstoned(
                target_table="prospective_notes",
                target_id=str(note.id),
                content_hash=compute_content_hash(note.content),
            ):
                if living_repo.update_prospective_note_status(note.id, "revoked", now_ts=ts):
                    note_actions += 1
                continue
            if note.expires_at <= ts:
                if living_repo.update_prospective_note_status(note.id, "expired", now_ts=ts):
                    notes_expired += 1
                    note_actions += 1

        if len(note_page) < eff_batch:
            break

    return ConsolidationReport(
        candidates_scanned=candidates_scanned,
        promoted_ids=(),
        approval_required_ids=tuple(approval_required_ids),
        candidates_rejected=candidates_rejected,
        candidates_expired=candidates_expired,
        memories_decayed=memories_decayed,
        memories_expired=memories_expired,
        memories_revoked_by_tombstone=memories_revoked_by_tombstone,
        notes_expired=notes_expired,
        approval_deferred_by_cap=approval_deferred_by_cap,
    )
