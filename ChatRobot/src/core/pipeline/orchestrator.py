"""四段认知回复管线总编排器 `ReplyPipeline`（零 `core.brain` 依赖）。"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Mapping, Sequence
from typing import Any

from core.cognition import (
    CognitionSnapshot,
    ExecutionGuardResult,
    ExpressionPlan,
    ExpressionPlanner,
    PerceptionFrame,
)
from core.identifiers import ExternalMessageId, SessionId
from core.media import PreparedImage
from core.memory import DeepMemory, StoredMessage
from core.persona.affect_flavors import FlavorStateSnapshot
from core.pipeline.cognition import evolve_cognition
from core.pipeline.delivery import (
    deliver_reply_and_record as _deliver_reply_and_record_impl,
)
from core.pipeline.delivery import (
    record_flush_telemetry as _record_flush_telemetry_impl,
)
from core.pipeline.delivery import (
    record_injected_deep_memory_recalls as _record_injected_recalls_impl,
)
from core.pipeline.delivery import (
    send_transient_failure_fallback as _send_transient_fallback_impl,
)
from core.pipeline.deps import BurstSummary, PendingMessageItem, PipelineDeps
from core.pipeline.execute import execute_expression_plan as _execute_plan_impl
from core.pipeline.perceive import (
    build_speaker_cards as _build_speaker_cards_impl,
)
from core.pipeline.perceive import (
    collect_quoted_and_images as _collect_quoted_and_images_impl,
)
from core.pipeline.perceive import (
    make_pending_item as _make_pending_item_impl,
)
from core.pipeline.perceive import (
    perceive_burst as _perceive_burst_impl,
)
from core.pipeline.perceive import (
    select_context_history as _select_context_history_impl,
)
from core.pipeline.perceive import (
    summarize_burst_senders as _summarize_burst_senders_impl,
)
from core.pipeline.plan import (
    plan_expression as _plan_expression_impl,
)
from core.pipeline.plan import (
    resolve_actually_injected_deep_memories as _resolve_injected_deep_impl,
)
from core.pipeline.scratch import TurnScratch, get_active_turn_scratch, turn_scratch_scope
from core.pipeline.turn_trace import NULL_TURN_TRACE_BUILDER
from core.protocol import ChannelAdapter, ChannelProfile, IncomingMessage, SendOutcome
from core.runtime_context import RuntimeContext
from skills import SkillPromptInjection

logger = logging.getLogger("jiqimao.brain")


class ReplyPipeline:
    """四段认知回复管线编排器：将 `flush_burst` 串联为感知 → 认知 → 表达 → 执行。"""

    def __init__(
        self,
        host_or_deps: Any,
        *,
        runtime_ctx: RuntimeContext | None = None,
        expression_planner: ExpressionPlanner | None = None,
    ) -> None:
        self._deps: PipelineDeps = (
            host_or_deps if isinstance(host_or_deps, PipelineDeps) else PipelineDeps(host_or_deps)
        )
        self._runtime_ctx: RuntimeContext = (
            runtime_ctx if runtime_ctx is not None else RuntimeContext.from_host(host_or_deps)
        )
        self._expression_planner: ExpressionPlanner = (
            expression_planner
            if expression_planner is not None
            else getattr(host_or_deps, "expression_planner", None) or ExpressionPlanner()
        )
        self._recent_stickers: dict[SessionId, deque[str]] = {}
        self._last_affect_cue_id: str = ""
        self._standalone_turn: TurnScratch | None = None

    def _set_last_affect_cue_id(self, cue_id: str) -> None:
        self._last_affect_cue_id = cue_id

    def _resolve_turn(
        self,
        turn: TurnScratch | None,
        *,
        create_standalone: bool = False,
        consume_standalone: bool = False,
    ) -> TurnScratch:
        if turn is not None:
            return turn
        active = get_active_turn_scratch()
        if active is not None:
            return active
        if create_standalone:
            fresh = TurnScratch()
            self._standalone_turn = fresh
            return fresh
        if consume_standalone:
            existing = self._standalone_turn
            self._standalone_turn = None
            return existing if existing is not None else TurnScratch()
        if self._standalone_turn is None:
            self._standalone_turn = TurnScratch()
        return self._standalone_turn

    @staticmethod
    def _resolve_actually_injected_deep_memories(
        candidates: Sequence[DeepMemory],
        dynamic_tail_cue: str,
    ) -> tuple[DeepMemory, ...]:
        return _resolve_injected_deep_impl(candidates, dynamic_tail_cue)

    def _record_injected_deep_memory_recalls(
        self,
        injected_memories: Sequence[DeepMemory],
    ) -> None:
        _record_injected_recalls_impl(self._deps, injected_memories)

    def build_speaker_cards(
        self,
        session_id: SessionId,
        items: list[PendingMessageItem],
        *,
        allow_profile_lookup: bool = True,
    ) -> str:
        return _build_speaker_cards_impl(
            self._deps, session_id, items, allow_profile_lookup=allow_profile_lookup
        )

    @staticmethod
    def make_pending_item(
        adapter: ChannelAdapter,
        msg: IncomingMessage,
        display_content: str,
        row_id: int,
        is_direct: bool,
        is_followup: bool = False,
    ) -> PendingMessageItem:
        return _make_pending_item_impl(
            adapter, msg, display_content, row_id, is_direct, is_followup=is_followup
        )

    @staticmethod
    def summarize_burst_senders(items: list[PendingMessageItem]) -> BurstSummary:
        return _summarize_burst_senders_impl(items)

    async def collect_quoted_and_images(
        self,
        adapter: ChannelAdapter,
        session_id: SessionId,
        items: list[PendingMessageItem],
    ) -> tuple[str, list[PreparedImage], set[ExternalMessageId]]:
        return await _collect_quoted_and_images_impl(self._deps, adapter, session_id, items)

    def select_context_history(
        self,
        *,
        session_id: SessionId,
        items: list[PendingMessageItem],
        seen_reply_ids: set[ExternalMessageId],
        query_text: str,
        is_direct: bool,
        is_private: bool,
        has_images: bool,
    ) -> tuple[list[StoredMessage], str]:
        return _select_context_history_impl(
            self._deps,
            session_id=session_id,
            items=items,
            seen_reply_ids=seen_reply_ids,
            query_text=query_text,
            is_direct=is_direct,
            is_private=is_private,
            has_images=has_images,
        )

    async def _send_text_with_outcome(
        self,
        adapter: ChannelAdapter,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageId | None = None,
    ) -> SendOutcome:
        return await self._deps.send_text_with_outcome(
            adapter,
            target_id=target_id,
            text=text,
            is_private=is_private,
            reply_message_id=reply_message_id,
        )

    async def _send_image_with_outcome(
        self,
        adapter: ChannelAdapter,
        *,
        target_id: str,
        image_path: Any,
        is_private: bool,
    ) -> SendOutcome:
        return await self._deps.send_image_with_outcome(
            adapter, target_id=target_id, image_path=image_path, is_private=is_private
        )

    async def _send_transient_failure_fallback(
        self,
        *,
        adapter: ChannelAdapter,
        session_id: SessionId,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageId | None = None,
    ) -> SendOutcome:
        return await _send_transient_fallback_impl(
            self._deps,
            adapter=adapter,
            session_id=session_id,
            target_id=target_id,
            text=text,
            is_private=is_private,
            reply_message_id=reply_message_id,
        )

    async def deliver_reply_and_record(
        self,
        *,
        adapter: ChannelAdapter,
        session_id: SessionId,
        items: list[PendingMessageItem],
        summary: BurstSummary,
        raw_reply: str,
        available_stickers: list[str],
        skill_injection: SkillPromptInjection | None = None,
        skill_disables_split: bool | None = None,
        allow_pass: bool,
        is_direct: bool,
        is_private: bool,
        is_followup: bool,
        started_at: float,
        llm_tail: str = "",
        query_embedding: Sequence[float] | None = None,
        sticker_embeddings: Mapping[str, Sequence[float]] | None = None,
        wake_hint_used: bool = False,
        entry_generation: int | None = None,
        affect_disables_split: bool = False,
        bubble_delay_scale: float = 1.0,
        affect_snapshot_to_persist: FlavorStateSnapshot | None = None,
        affect_cue_id: str = "",
    ) -> bool:
        return await _deliver_reply_and_record_impl(
            self._deps,
            self._runtime_ctx,
            self._recent_stickers,
            self._set_last_affect_cue_id,
            adapter=adapter,
            session_id=session_id,
            items=items,
            summary=summary,
            raw_reply=raw_reply,
            available_stickers=available_stickers,
            skill_injection=skill_injection,
            skill_disables_split=skill_disables_split,
            allow_pass=allow_pass,
            is_direct=is_direct,
            is_private=is_private,
            is_followup=is_followup,
            started_at=started_at,
            llm_tail=llm_tail,
            query_embedding=query_embedding,
            sticker_embeddings=sticker_embeddings,
            wake_hint_used=wake_hint_used,
            entry_generation=entry_generation,
            affect_disables_split=affect_disables_split,
            bubble_delay_scale=bubble_delay_scale,
            affect_snapshot_to_persist=affect_snapshot_to_persist,
            affect_cue_id=affect_cue_id,
        )

    def _record_flush_telemetry(
        self,
        *,
        session_id: SessionId,
        channel_profile: ChannelProfile,
        state_snapshot: Any,
        current_content: str,
        replied: bool,
    ) -> None:
        _record_flush_telemetry_impl(
            self._deps,
            session_id=session_id,
            channel_profile=channel_profile,
            state_snapshot=state_snapshot,
            current_content=current_content,
            replied=replied,
        )

    async def _perceive_burst(
        self,
        session_id: SessionId,
        items: list[PendingMessageItem],
        *,
        turn: TurnScratch | None = None,
    ) -> PerceptionFrame:
        active_turn = self._resolve_turn(turn, create_standalone=True)
        return await _perceive_burst_impl(
            self._deps,
            session_id,
            items,
            select_history_fn=self.select_context_history,
            turn=active_turn,
        )

    async def _evolve_cognition(
        self,
        frame: PerceptionFrame,
        *,
        adapter: ChannelAdapter,
        turn: TurnScratch | None = None,
    ) -> CognitionSnapshot:
        active_turn = self._resolve_turn(turn)
        return await evolve_cognition(
            self._deps, self._runtime_ctx, frame, adapter=adapter, turn=active_turn
        )

    def _plan_expression(
        self,
        frame: PerceptionFrame,
        cognition: CognitionSnapshot,
        *,
        turn: TurnScratch | None = None,
    ) -> ExpressionPlan:
        active_turn = self._resolve_turn(turn)
        return _plan_expression_impl(
            self._deps,
            self._expression_planner,
            self._recent_stickers,
            self._last_affect_cue_id,
            frame,
            cognition,
            turn=active_turn,
        )

    async def _execute_expression_plan(
        self,
        frame: PerceptionFrame,
        cognition: CognitionSnapshot,
        plan: ExpressionPlan,
        *,
        adapter: ChannelAdapter,
        items: list[PendingMessageItem] | None = None,
        entry_generation: int | None = None,
        turn: TurnScratch | None = None,
    ) -> ExecutionGuardResult:
        active_turn = self._resolve_turn(turn, consume_standalone=True)
        return await _execute_plan_impl(
            self._deps,
            self._runtime_ctx,
            self.deliver_reply_and_record,
            frame,
            cognition,
            plan,
            adapter=adapter,
            items=items,
            entry_generation=entry_generation,
            turn=active_turn,
        )

    def _begin_turn_trace(self) -> Any:
        recorder = self._deps.turn_trace_recorder
        if recorder is None or not getattr(recorder, "enabled", False):
            return NULL_TURN_TRACE_BUILDER
        try:
            return recorder.begin_turn()
        except Exception as exc:
            logger.debug("TurnTrace begin_turn 异常已静默降级: %s", type(exc).__name__)
            return NULL_TURN_TRACE_BUILDER

    async def flush_burst(
        self,
        session_id: SessionId,
        items: list[PendingMessageItem],
    ) -> None:
        if not items or session_id in self._runtime_ctx.muted_sessions:
            return
        adapter = items[-1].adapter
        lifecycle = self._runtime_ctx.lifecycle
        entry_gen = lifecycle.wake_generation
        trace_builder = self._begin_turn_trace()
        try:
            async with self._deps.get_session_lock(session_id):
                if lifecycle.wake_generation != entry_gen:
                    trace_builder.mark_failure("stale_wake_generation", send_outcome="SKIPPED")
                    logger.info("[%s] 等锁期间唤醒代次已切换，丢弃过时批次", session_id)
                    return
                active = bool(getattr(trace_builder, "is_active", False))
                with turn_scratch_scope(TurnScratch(trace_builder=trace_builder)):
                    t0 = time.monotonic() if active else 0.0
                    frame = await self._perceive_burst(session_id, items)
                    if active:
                        trace_builder.record_stage_ms("perceive", (time.monotonic() - t0) * 1000.0)
                    t1 = time.monotonic() if active else 0.0
                    cognition = await self._evolve_cognition(frame, adapter=adapter)
                    if active:
                        trace_builder.record_stage_ms("cognition", (time.monotonic() - t1) * 1000.0)
                    t2 = time.monotonic() if active else 0.0
                    plan = self._plan_expression(frame, cognition)
                    if active:
                        trace_builder.record_stage_ms("plan", (time.monotonic() - t2) * 1000.0)
                    await self._execute_expression_plan(
                        frame,
                        cognition,
                        plan,
                        adapter=adapter,
                        items=items,
                        entry_generation=entry_gen,
                    )
        except asyncio.CancelledError:
            trace_builder.mark_failure("cancelled", send_outcome="SKIPPED")
            if lifecycle.wake_generation != entry_gen:
                logger.info("[%s] 在途生成因系统唤醒代次切换已取消并静默丢弃", session_id)
                return
            raise
        except Exception:
            trace_builder.mark_failure("unknown_error", send_outcome="FAILED")
            raise
        finally:
            try:
                trace_builder.finish()
            except Exception as exc:
                logger.debug("TurnTrace finish 异常已静默降级: %s", type(exc).__name__)


__all__ = [
    "ReplyPipeline",
]
