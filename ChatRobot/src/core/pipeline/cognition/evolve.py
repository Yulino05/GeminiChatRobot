"""阶段 ②（认知演化）主编排器：串联收集器并产出不可变 `CognitionSnapshot`（单文件 ≤ 300 行）。"""

from __future__ import annotations

import time
from typing import Any

from core.cognition import (
    CognitionSnapshot,
    FrozenGlobalStateSnapshot,
    PerceptionFrame,
)
from core.pipeline.cognition.dedup import collect_deduped_context
from core.pipeline.cognition.lore_meme import (
    collect_lore_context,
    collect_meme_context,
    merge_private_auto_memes,
)
from core.pipeline.cognition.signals import (
    evolve_owner_affect,
    extract_query_embedding,
    precompute_sticker_embeddings,
    run_auto_web_search,
)
from core.pipeline.deps import PipelineDeps
from core.pipeline.scratch import TurnScratch
from core.protocol import ChannelAdapter, MemoryReadScope
from core.reply_context import memory_event_is_related as _memory_event_is_related
from core.runtime_context import RuntimeContext

_CHANGELOG_PROMPT_LIMIT: int = 4


def _resolve_relevant_timeline(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    *,
    is_public_scope: bool,
) -> tuple[Any, ...]:
    recent_timeline = frame.memory_snapshot.timeline_events
    if is_public_scope:
        recent_timeline = tuple(
            ev for ev in recent_timeline if ev.sanitized_source_platform == "public"
        )
    recent_event_is_allowed = (not deps.cfg.enable_memory_pull_tools) and (
        not frame.recent_messages
        or any(
            _memory_event_is_related(frame.clean_text, ev.first_person_summary)
            for ev in recent_timeline
        )
    )
    return recent_timeline if recent_event_is_allowed else ()


def _extract_skill_kwargs(skill_injection: Any) -> tuple[dict[str, Any], bool]:
    suppress_casual_extras = bool(skill_injection and skill_injection.disable_stickers_and_tools)
    skill_kwargs: dict[str, Any] = {
        "skill_context": (skill_injection.context_block if skill_injection else ""),
        "skill_guidance": (skill_injection.length_guidance if skill_injection else ""),
        "skill_temperature": (skill_injection.temperature if skill_injection else None),
        "skill_min_output_tokens": (
            skill_injection.min_max_output_tokens if skill_injection else 0
        ),
        "suppress_casual_extras": suppress_casual_extras,
        "skill_disables_split": bool(skill_injection and skill_injection.disable_bubble_split),
    }
    return skill_kwargs, suppress_casual_extras


def _build_public_cognition_snapshot(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    *,
    burst_signal: Any,
    state_snapshot: FrozenGlobalStateSnapshot,
    tone_cue_result: Any,
    relevant_timeline: tuple[Any, ...],
    meme_context: str,
    changelog_context: str,
    allow_pass: bool,
    skill_kwargs: dict[str, Any],
) -> CognitionSnapshot:
    return CognitionSnapshot(
        burst_signal=burst_signal,
        state_snapshot=state_snapshot,
        tone_cue=tone_cue_result.synthesized_tone_cue,
        tone_cue_result=tone_cue_result,
        relevant_timeline=relevant_timeline,
        lore_context="",
        meme_context=meme_context,
        changelog_context=changelog_context,
        self_knowledge_context="",
        is_question_mode=bool(
            frame.is_direct and (deps.is_question_mode(frame.clean_text) or bool(changelog_context))
        ),
        allow_pass=allow_pass,
        allow_tools=False,
        **skill_kwargs,
    )


def _build_private_cognition_snapshot(
    deps: PipelineDeps,
    runtime_ctx: RuntimeContext,
    frame: PerceptionFrame,
    *,
    burst_signal: Any,
    state_snapshot: FrozenGlobalStateSnapshot,
    tone_cue_result: Any,
    relevant_timeline: tuple[Any, ...],
    lore_context: str,
    meme_context: str,
    changelog_context: str,
    raw_self_knowledge: str,
    self_knowledge_context: str,
    allow_pass: bool,
    suppress_casual_extras: bool,
    skill_kwargs: dict[str, Any],
) -> CognitionSnapshot:
    return CognitionSnapshot(
        burst_signal=burst_signal,
        state_snapshot=state_snapshot,
        tone_cue=tone_cue_result.synthesized_tone_cue,
        tone_cue_result=tone_cue_result,
        relevant_timeline=relevant_timeline,
        lore_context=lore_context,
        meme_context=meme_context,
        changelog_context=changelog_context,
        self_knowledge_context=self_knowledge_context,
        is_question_mode=bool(
            frame.is_direct
            and (
                deps.is_question_mode(frame.clean_text)
                or bool(raw_self_knowledge)
                or bool(changelog_context)
            )
        ),
        allow_pass=allow_pass,
        allow_tools=bool(
            frame.is_direct
            and not suppress_casual_extras
            and (deps.cfg.enable_ai_action_tools or deps.cfg.enable_memory_pull_tools)
        ),
        wake_hint=(runtime_ctx.lifecycle.peek_wake_hint() if frame.is_private else ""),
        **skill_kwargs,
    )


async def evolve_cognition(
    deps: PipelineDeps,
    runtime_ctx: RuntimeContext,
    frame: PerceptionFrame,
    *,
    adapter: ChannelAdapter,
    turn: TurnScratch,
) -> CognitionSnapshot:
    """阶段 ②（认知演化）：仅消费深层只读 `PerceptionFrame`，产出不可变 `CognitionSnapshot`。"""
    session_id = frame.scope.session_id
    is_public_scope = bool(
        frame.is_public_channel
        or adapter.capabilities.is_public_channel
        or frame.channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
        or frame.memory_snapshot.read_scope is MemoryReadScope.PUBLIC_READONLY
    )
    skill_injection = await deps.skills.enrich_chat(
        frame.clean_text, is_direct=frame.is_direct, is_private=frame.is_private
    )
    skill_kwargs, suppress_casual_extras = _extract_skill_kwargs(skill_injection)
    local_perception = deps.local_perception
    embedding_enabled = (
        not is_public_scope
        and local_perception is not None
        and bool(getattr(local_perception, "embedding_enabled", False))
    )
    query_embedding = None if is_public_scope else extract_query_embedding(frame)
    lore_context = await collect_lore_context(
        deps,
        frame,
        is_public_scope=is_public_scope,
        suppress_casual_extras=suppress_casual_extras,
        embedding_enabled=embedding_enabled,
        query_embedding=query_embedding,
    )
    meme_context, meme_hits = collect_meme_context(deps, frame, is_public_scope=is_public_scope)

    burst_signal = deps.build_physical_signal(
        session_id=session_id,
        user_id=frame.primary_user_id,
        text=frame.clean_text,
        now_ts=int(time.time()),
        adapter=adapter,
        burst_count=frame.burst_count,
        has_images=bool(frame.prepared_images),
        is_reply_or_followup=frame.is_followup,
        is_direct_call=frame.is_direct,
    )
    if not frame.is_direct and not frame.is_private:
        deps.state_engine.observe_signal(burst_signal, engaged=True)
    tone_cue_result = deps.state_engine.synthesize_tone_cue(burst_signal)
    state_snapshot = FrozenGlobalStateSnapshot.from_state(deps.state_engine.get_state())
    relevant_timeline = _resolve_relevant_timeline(deps, frame, is_public_scope=is_public_scope)
    changelog_context = (
        deps.changelog.format_for_prompt(limit=_CHANGELOG_PROMPT_LIMIT)
        if (frame.is_direct and deps.changelog.is_update_query(frame.query_text))
        else ""
    )
    allow_pass = bool(
        (not frame.is_private)
        and (not frame.is_direct)
        and (not suppress_casual_extras)
        and deps.cfg.allow_ambient_pass
    )
    if is_public_scope:
        return _build_public_cognition_snapshot(
            deps,
            frame,
            burst_signal=burst_signal,
            state_snapshot=state_snapshot,
            tone_cue_result=tone_cue_result,
            relevant_timeline=relevant_timeline,
            meme_context=meme_context,
            changelog_context=changelog_context,
            allow_pass=allow_pass,
            skill_kwargs=skill_kwargs,
        )

    meme_context = merge_private_auto_memes(
        deps, frame, meme_context=meme_context, meme_hits=meme_hits
    )
    raw_self_knowledge = (
        deps.build_self_knowledge_context(include_diary=frame.is_owner_dm)
        if (frame.is_direct and deps.is_self_reflection_query(frame.query_text))
        else ""
    )
    (
        deduped_deep_memories,
        relevant_timeline,
        self_knowledge_context,
        _,
    ) = await collect_deduped_context(
        deps,
        frame,
        relevant_timeline=relevant_timeline,
        raw_self_knowledge=raw_self_knowledge,
        embedding_enabled=embedding_enabled,
    )
    bucket_embeddings, sticker_embeddings = await precompute_sticker_embeddings(
        deps,
        frame,
        embedding_enabled=embedding_enabled,
        query_embedding=query_embedding,
        suppress_casual_extras=suppress_casual_extras,
    )
    candidate_affect_snapshot = await evolve_owner_affect(
        deps, runtime_ctx, frame, burst_signal=burst_signal, is_public_scope=is_public_scope
    )
    web_search_context, _ = await run_auto_web_search(
        deps,
        frame,
        is_public_scope=is_public_scope,
        skill_injection=skill_injection,
        is_self_or_changelog_query=bool(raw_self_knowledge or changelog_context),
    )

    turn.deduped_deep_memories = deduped_deep_memories
    turn.bucket_embeddings = bucket_embeddings
    turn.sticker_embeddings = sticker_embeddings
    turn.candidate_affect_snapshot = candidate_affect_snapshot
    turn.web_search_context = web_search_context
    return _build_private_cognition_snapshot(
        deps,
        runtime_ctx,
        frame,
        burst_signal=burst_signal,
        state_snapshot=state_snapshot,
        tone_cue_result=tone_cue_result,
        relevant_timeline=relevant_timeline,
        lore_context=lore_context,
        meme_context=meme_context,
        changelog_context=changelog_context,
        raw_self_knowledge=raw_self_knowledge,
        self_knowledge_context=self_knowledge_context,
        allow_pass=allow_pass,
        suppress_casual_extras=suppress_casual_extras,
        skill_kwargs=skill_kwargs,
    )
