"""阶段 ③（表达规划）：准备纯值输入并调用无状态纯函数 `ExpressionPlanner` 产出不可变 `ExpressionPlan`。"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, cast

from core.cognition import (
    CognitionSnapshot,
    ExpressionPlan,
    ExpressionPlanner,
    PerceptionFrame,
    derive_somatic_cue,
)
from core.cognition.expression import MAX_DYNAMIC_TAIL_CHARS
from core.identifiers import SessionId
from core.memory import (
    MAX_INJECTED_DEEP_MEMORIES,
    DeepMemory,
    render_living_memory_tail,
)
from core.persona.affect_flavors import (
    AffectExpressionBundle,
    render_affect_expression,
)
from core.pipeline.cognition.signals import extract_query_embedding
from core.pipeline.deps import PipelineDeps
from core.pipeline.scratch import TurnScratch
from core.pipeline.turn_trace import compute_fixed_prefix_sha12
from core.protocol import MemoryReadScope
from core.reply_context import build_anti_repetition_hint, filter_recent_stickers

_DEEP_MEMORY_SECTION_HEADER: str = "【本会话沉淀的深层记忆（仅作自然背景，切勿生硬背诵）】"
_PROSPECTIVE_NOTE_SECTION_HEADER_PREFIX: str = "\n【本会话待自然跟进的小纸条"


def resolve_actually_injected_deep_memories(
    candidates: Sequence[DeepMemory],
    dynamic_tail_cue: str,
) -> tuple[DeepMemory, ...]:
    if not candidates or not dynamic_tail_cue:
        return ()
    header_with_nl = f"{_DEEP_MEMORY_SECTION_HEADER}\n"
    prefixed_pos = dynamic_tail_cue.rfind(f"\n{header_with_nl}")
    if prefixed_pos >= 0:
        body_start = prefixed_pos + 1 + len(header_with_nl)
    elif dynamic_tail_cue.startswith(header_with_nl):
        body_start = len(header_with_nl)
    else:
        return ()

    notes_start = dynamic_tail_cue.find(_PROSPECTIVE_NOTE_SECTION_HEADER_PREFIX, body_start)
    deep_body = (
        dynamic_tail_cue[body_start:notes_start]
        if notes_start >= 0
        else dynamic_tail_cue[body_start:]
    )
    if not deep_body:
        return ()

    remaining = f"\n{deep_body}\n"
    injected: list[DeepMemory] = []
    seen_ids: set[int] = set()
    for mem in candidates:
        if mem.id in seen_ids:
            continue
        clean = str(mem.content or "").strip()
        if not clean:
            continue
        bullet_token = f"\n- {clean}\n"
        pos = remaining.find(bullet_token)
        if pos < 0:
            continue
        seen_ids.add(mem.id)
        injected.append(mem)
        remaining = remaining[pos + len(bullet_token) - 1 :]
    return tuple(injected)


def _select_candidate_stickers(
    deps: PipelineDeps,
    recent_stickers: Mapping[SessionId, deque[str]],
    frame: PerceptionFrame,
    cognition: CognitionSnapshot,
    *,
    is_public_scope: bool,
    bucket_embeddings: dict[str, tuple[float, ...]] | None,
    affect_bundle: AffectExpressionBundle | None,
) -> list[str]:
    if (
        is_public_scope
        or cognition.suppress_casual_extras
        or not frame.channel_profile.supports_stickers
    ):
        return []
    session_id = frame.scope.session_id
    candidate_stickers = deps.roll_available_stickers(session_id)
    if deps.cfg.sticker_reply_probability > 0:
        for rb in deps.stickers.match_rule_bucket_labels(frame.query_text):
            if rb not in candidate_stickers:
                candidate_stickers.append(rb)
    if candidate_stickers and deps.cfg.enable_reply_anti_repeat:
        candidate_stickers = filter_recent_stickers(
            candidate_stickers,
            cast(Any, frame.recent_messages),
            recent_categories=recent_stickers.get(session_id, ()),
            window=3,
        )
    if candidate_stickers and not is_public_scope and bucket_embeddings:
        candidate_stickers = deps.stickers.rank_candidates_semantically(
            candidate_stickers,
            query_embedding=extract_query_embedding(frame),
            bucket_embeddings=bucket_embeddings,
        )
    if (
        candidate_stickers
        and frame.is_owner_dm
        and not is_public_scope
        and affect_bundle is not None
        and affect_bundle.sticker_bucket_bias
    ):
        candidate_stickers = deps.stickers.apply_affect_bucket_bias(
            candidate_stickers,
            affect_bundle.sticker_bucket_bias,
        )
    return candidate_stickers


def _derive_length_budget(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    cognition: CognitionSnapshot,
    plan: ExpressionPlan,
    *,
    is_public_scope: bool,
) -> str:
    if is_public_scope:
        return "public_short"
    if plan.affect_max_output_tokens > 0:
        return "adaptive_extended" if plan.affect_max_output_tokens >= 320 else "adaptive_compact"
    if cognition.is_question_mode:
        return "question_focused"
    verbosity = str(getattr(deps.cfg, "reply_verbosity", "") or "").strip().lower()
    if verbosity in {"short", "medium", "long"}:
        return verbosity
    return "private_natural" if frame.is_private else "group_concise"


def _record_plan_trace(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    cognition: CognitionSnapshot,
    plan: ExpressionPlan,
    turn: TurnScratch,
    *,
    is_public_scope: bool,
    injected_deep: Sequence[DeepMemory],
) -> None:
    tb = turn.trace_builder
    if not tb.is_active:
        return
    if is_public_scope:
        tb.record_source("deep_memories", injected=False, count=0, chars=0, ids=())
        tb.record_source("stickers", injected=False, count=0, chars=0)
    else:
        tb.record_source(
            "deep_memories",
            injected=bool(injected_deep),
            count=len(injected_deep),
            chars=sum(len(str(m.content or "")) for m in injected_deep),
            ids=[int(m.id) for m in injected_deep],
        )
        tb.record_source(
            "stickers",
            injected=bool(plan.available_stickers),
            count=len(plan.available_stickers),
            chars=sum(len(s) for s in plan.available_stickers),
        )
    split_allowed = (
        not is_public_scope
        and bool(deps.cfg.split_reply_bubbles)
        and not bool(cognition.skill_disables_split)
        and not bool(plan.affect_disables_split)
    )
    max_bubbles = int(deps.cfg.max_reply_bubbles) if split_allowed else 1
    tail_chars = len(plan.dynamic_tail_cue)
    tb.record_plan(
        thinking_level=plan.thinking_level,
        max_bubbles=max_bubbles,
        length_budget=_derive_length_budget(
            deps, frame, cognition, plan, is_public_scope=is_public_scope
        ),
        allow_pass=plan.allow_pass,
        dynamic_tail_chars=tail_chars,
        within_cap=(tail_chars <= MAX_DYNAMIC_TAIL_CHARS),
        fixed_prefix_sha12=compute_fixed_prefix_sha12(deps.fixed_system_prefix),
        affect_cue_id="" if is_public_scope else turn.planned_affect_cue_id,
    )


def plan_expression(
    deps: PipelineDeps,
    expression_planner: ExpressionPlanner,
    recent_stickers: Mapping[SessionId, deque[str]],
    last_affect_cue_id: str,
    frame: PerceptionFrame,
    cognition: CognitionSnapshot,
    *,
    turn: TurnScratch,
) -> ExpressionPlan:
    """阶段 ③（表达规划）：准备纯值输入并调用无状态纯函数 `ExpressionPlanner` 产出 `ExpressionPlan`（Gate 1）。"""
    session_id = frame.scope.session_id
    is_public_scope = bool(
        frame.is_public_channel
        or frame.channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
        or frame.memory_snapshot.read_scope is MemoryReadScope.PUBLIC_READONLY
    )
    slim_prompt = str(getattr(deps.cfg, "prompt_profile", "full")).lower() == "slim"
    somatic_cue = derive_somatic_cue(cognition.state_snapshot, slim_prompt=slim_prompt)
    if cognition.tone_cue_result is not None:
        if slim_prompt:
            rendered_base_tail = deps.dialogue_renderer.render_dynamic_tail(
                cognition.tone_cue_result,
                cast(Any, cognition.relevant_timeline),
                is_public_channel=is_public_scope,
                slim=True,
                somatic_cue=somatic_cue,
            )
        else:
            rendered_base_tail = deps.dialogue_renderer.render_dynamic_tail(
                cognition.tone_cue_result,
                cast(Any, cognition.relevant_timeline),
                is_public_channel=is_public_scope,
                include_recent_memory=bool(cognition.relevant_timeline),
            )
    else:
        rendered_base_tail = cognition.tone_cue

    anti_repeat_enabled = bool(deps.cfg.enable_reply_anti_repeat) or not slim_prompt
    anti_repeat_hint = (
        build_anti_repetition_hint(
            cast(Any, frame.recent_messages),
            scan_limit=deps.cfg.reply_anti_repeat_window,
        )
        if anti_repeat_enabled
        else ""
    )
    if is_public_scope:
        candidate_deep_memories: tuple[DeepMemory, ...] = ()
        living_memory_tail = ""
    else:
        tracked_deep = turn.deduped_deep_memories
        effective_deep = (
            tracked_deep if tracked_deep is not None else frame.memory_snapshot.deep_memories
        )
        candidate_deep_memories = tuple(effective_deep[:MAX_INJECTED_DEEP_MEMORIES])
        deduped_memory_snapshot = replace(
            frame.memory_snapshot,
            deep_memories=candidate_deep_memories,
        )
        living_memory_tail = render_living_memory_tail(cast(Any, deduped_memory_snapshot))

    candidate_affect_snapshot = turn.candidate_affect_snapshot
    affect_bundle: AffectExpressionBundle | None = None
    if (
        frame.is_owner_dm
        and not is_public_scope
        and deps.cfg.enable_affect_flavors
        and candidate_affect_snapshot is not None
    ):
        tone_level = (
            cognition.tone_cue_result.level if cognition.tone_cue_result is not None else "P7"
        )
        affect_bundle = render_affect_expression(
            candidate_affect_snapshot,
            tone_cue_level=tone_level,
            owner_message_chars=len(frame.clean_text),
            last_cue_id=last_affect_cue_id,
            cue_overrides=getattr(deps.state_engine, "cue_overrides", None),
        )

    candidate_stickers = _select_candidate_stickers(
        deps,
        recent_stickers,
        frame,
        cognition,
        is_public_scope=is_public_scope,
        bucket_embeddings=turn.bucket_embeddings,
        affect_bundle=affect_bundle,
    )
    rolled_catchphrase = (
        None
        if (is_public_scope or cognition.suppress_casual_extras or cognition.is_question_mode)
        else deps.catchphrases.roll_catchphrase(session_id, deps.cfg.catchphrase_probability)
    )
    catchphrase_hint = rolled_catchphrase.format_hint() if rolled_catchphrase else ""

    plan = expression_planner.plan(
        frame,
        cognition,
        slim_prompt=slim_prompt,
        rendered_base_tail=rendered_base_tail,
        anti_repeat_hint=anti_repeat_hint,
        living_memory_tail=living_memory_tail,
        available_stickers=candidate_stickers,
        catchphrase_hint=catchphrase_hint,
        affect_bundle=affect_bundle,
        base_thinking_level=deps.cfg.gemini_thinking_level,
        enable_adaptive_thinking=deps.cfg.enable_adaptive_thinking,
        is_direct=frame.is_direct,
        is_question_mode=cognition.is_question_mode,
    )
    injected_deep: tuple[DeepMemory, ...] = ()
    if not is_public_scope:
        injected_deep = resolve_actually_injected_deep_memories(
            candidate_deep_memories,
            plan.dynamic_tail_cue,
        )
        turn.injected_deep_memories = injected_deep
        turn.planned_affect_cue_id = affect_bundle.cue_id if affect_bundle is not None else ""
    _record_plan_trace(
        deps,
        frame,
        cognition,
        plan,
        turn,
        is_public_scope=is_public_scope,
        injected_deep=injected_deep,
    )
    return plan
