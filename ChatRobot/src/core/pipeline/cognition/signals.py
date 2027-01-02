"""阶段 ② 信号收集器：表情包向量预计算、主人 8 维情绪推演与自动联网搜索（单文件 ≤ 300 行）。"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, cast

from core.cognition import PerceptionFrame
from core.persona import is_in_sleep_hours
from core.persona.affect_flavors import (
    AFFECT_PROTOTYPE_ANCHORS,
    FlavorStateSnapshot,
    apply_affect_stimuli,
    extract_affect_stimuli,
)
from core.pipeline.deps import PipelineDeps
from core.reply_context import memory_event_is_related as _memory_event_is_related
from core.runtime_context import RuntimeContext

logger = logging.getLogger("jiqimao.brain")


def extract_query_embedding(frame: PerceptionFrame) -> tuple[float, ...] | None:
    raw = frame.sensor_signals.get("query_embedding")
    if isinstance(raw, tuple) and raw:
        return cast(tuple[float, ...], raw)
    return None


async def precompute_sticker_embeddings(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    *,
    embedding_enabled: bool,
    query_embedding: tuple[float, ...] | None,
    suppress_casual_extras: bool,
) -> tuple[dict[str, tuple[float, ...]] | None, dict[str, tuple[float, ...]] | None]:
    local_perception = deps.local_perception
    if (
        not embedding_enabled
        or local_perception is None
        or query_embedding is None
        or suppress_casual_extras
        or not frame.channel_profile.supports_stickers
        or deps.cfg.sticker_reply_probability <= 0
    ):
        return None, None

    bucket_embeddings: dict[str, tuple[float, ...]] | None = None
    sticker_embeddings: dict[str, tuple[float, ...]] | None = None
    bucket_labels = deps.stickers.list_available_categories(include_rule_buckets=True)
    if bucket_labels:
        bucket_texts = [
            deps.stickers.format_candidates_for_prompt([lbl]).lstrip("- ").strip() or lbl
            for lbl in bucket_labels
        ]
        bucket_embs = await local_perception.embed_texts(bucket_texts, is_query=False)
        if bucket_embs is not None and len(bucket_embs) == len(bucket_labels):
            bucket_embeddings = {
                lbl: tuple(vec) for lbl, vec in zip(bucket_labels, bucket_embs, strict=True)
            }
    sticker_ocr_cache = deps.sticker_ocr_cache
    if sticker_ocr_cache is not None:
        ocr_texts_map = sticker_ocr_cache.get_all_texts()
        if ocr_texts_map:
            rel_paths = list(ocr_texts_map.keys())
            st_texts = [ocr_texts_map[path] for path in rel_paths]
            st_embs = await local_perception.embed_texts(st_texts, is_query=False)
            if st_embs is not None and len(st_embs) == len(rel_paths):
                sticker_embeddings = {
                    rel_path: tuple(vec) for rel_path, vec in zip(rel_paths, st_embs, strict=True)
                }
    return bucket_embeddings, sticker_embeddings


async def evolve_owner_affect(
    deps: PipelineDeps,
    runtime_ctx: RuntimeContext,
    frame: PerceptionFrame,
    *,
    burst_signal: Any,
    is_public_scope: bool,
) -> FlavorStateSnapshot | None:
    if not frame.is_owner_dm or is_public_scope or not deps.cfg.enable_affect_flavors:
        return None
    try:
        affect_now_ts = int(burst_signal.now_ts)
        current_affect = deps.state_engine.get_affect_flavors()
        prototype_matches: Sequence[Any] = ()
        local_perception = deps.local_perception
        if local_perception is not None:
            text_matcher = getattr(local_perception, "text_matcher", None)
            if text_matcher is not None:
                try:
                    prototype_matches = await text_matcher.match_prototypes(
                        frame.clean_text,
                        AFFECT_PROTOTYPE_ANCHORS,
                    )
                except Exception as exc:
                    logger.debug("情绪原型匹配异常，回退词面规则: %s", type(exc).__name__)
                    prototype_matches = ()
        sleep_hours = getattr(getattr(deps.state_engine, "knobs", None), "sleep_hours", (0, 0))
        in_sleep = is_in_sleep_hours(burst_signal.resolved_hour(), sleep_hours)
        stimuli = extract_affect_stimuli(
            frame.clean_text,
            prototype_matches=prototype_matches,
            is_owner_dm=True,
            in_sleep_hours=in_sleep,
            frame_confidence=frame.confidence,
        )
        return apply_affect_stimuli(
            current_affect,
            stimuli,
            now_ts=affect_now_ts,
            in_sleep_hours=in_sleep,
            offline_gap_detected=runtime_ctx.lifecycle.offline_gap_detected,
            habituation_window_seconds=deps.cfg.affect_flavors_habituation_window_seconds,
            low_confidence_threshold=deps.cfg.affect_flavors_low_confidence_threshold,
            owner_message_text=frame.clean_text,
            is_owner_turn=True,
        )
    except Exception as exc:
        logger.debug("8维情绪味道内存推演异常（已静默降级）: %s", type(exc).__name__)
        return None


async def run_auto_web_search(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    *,
    is_public_scope: bool,
    skill_injection: Any,
    is_self_or_changelog_query: bool,
) -> tuple[str, str]:
    if is_public_scope:
        return "", "public_disabled"
    auto_web_search = deps.auto_web_search
    if not deps.cfg.enable_auto_web_search or auto_web_search is None:
        return "", "disabled"
    try:
        search_res = await auto_web_search.maybe_search(
            frame.clean_text,
            scope=frame.scope,
            channel_profile=frame.channel_profile,
            is_direct=frame.is_direct,
            has_skill_mode=bool(
                skill_injection
                and (skill_injection.context_block or skill_injection.disable_stickers_and_tools)
            ),
            is_self_or_changelog_query=is_self_or_changelog_query,
            current_sender_is_owner=frame.current_sender_is_owner,
        )
        if search_res.triggered and search_res.context_block:
            return search_res.context_block, "triggered"
        reason = str(
            getattr(search_res, "skipped_reason", "") or getattr(search_res, "reason", "") or ""
        )
        return "", reason or "unknown"
    except Exception as exc:
        logger.debug("自动联网搜索异常（已静默降级）: %s", type(exc).__name__)
        return "", "error"


def resolve_relevant_timeline(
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


def extract_skill_kwargs(skill_injection: Any) -> tuple[dict[str, Any], bool]:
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


def _count_bullet_lines(text: str) -> int:
    if not text or not text.strip():
        return 0
    bullets = sum(1 for ln in text.splitlines() if ln.strip().startswith("-"))
    return bullets if bullets > 0 else 1


def record_cognition_trace(
    turn: Any,
    snapshot: Any,
    *,
    is_public_scope: bool,
    meme_count: int,
    skill_injection: Any,
    web_search_context: str = "",
    web_search_reason: str = "",
    dedup_removed: int = 0,
    candidate_affect_snapshot: FlavorStateSnapshot | None = None,
) -> None:
    tb = getattr(turn, "trace_builder", None)
    if tb is None or not tb.is_active:
        return
    eff_lore = "" if is_public_scope else str(snapshot.lore_context or "")
    eff_self = "" if is_public_scope else str(snapshot.self_knowledge_context or "")
    eff_search = "" if is_public_scope else web_search_context
    meme_ctx = str(snapshot.meme_context or "")
    changelog_ctx = str(snapshot.changelog_context or "")
    skill_ctx = str(skill_injection.context_block or "") if skill_injection is not None else ""
    skill_name = str(getattr(skill_injection, "skill_name", "") or "") if skill_injection else ""
    tb.record_source(
        "lore", injected=bool(eff_lore), count=_count_bullet_lines(eff_lore), chars=len(eff_lore)
    )
    tb.record_source(
        "memes", injected=bool(meme_ctx), count=meme_count if meme_ctx else 0, chars=len(meme_ctx)
    )
    timeline = snapshot.relevant_timeline
    timeline_chars = sum(len(str(getattr(ev, "first_person_summary", "") or "")) for ev in timeline)
    tb.record_source("timeline", injected=bool(timeline), count=len(timeline), chars=timeline_chars)
    tb.record_source(
        "changelog",
        injected=bool(changelog_ctx),
        count=_count_bullet_lines(changelog_ctx),
        chars=len(changelog_ctx),
    )
    tb.record_source(
        "self_knowledge",
        injected=bool(eff_self),
        count=_count_bullet_lines(eff_self),
        chars=len(eff_self),
    )
    tb.record_source(
        "skill", injected=bool(skill_ctx), count=1 if skill_ctx else 0, chars=len(skill_ctx)
    )
    tb.record_source(
        "web_search", injected=bool(eff_search), count=1 if eff_search else 0, chars=len(eff_search)
    )
    active_affects: list[tuple[str, float]] = []
    if not is_public_scope and candidate_affect_snapshot is not None:
        active_affects = [(f.flavor_id, f.intensity) for f in candidate_affect_snapshot.active]
    st = snapshot.state_snapshot
    tb.record_cognition(
        dedup_removed=dedup_removed,
        skill_name=skill_name,
        web_search_reason="public_disabled" if is_public_scope else web_search_reason,
        active_affects=active_affects,
        activity_mode=str(getattr(st, "activity_mode", "unknown")),
        mood_fast=float(getattr(st, "mood_fast", 0.0)),
        mood_slow=float(getattr(st, "mood_slow", 60.0)),
        energy=float(getattr(st, "energy", 100.0)),
    )
