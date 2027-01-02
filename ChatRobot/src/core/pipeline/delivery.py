"""回复派发、三态发送、召回记账、状态回写与脱敏遥测模块。"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from core.content_assets import extract_sticker_tag
from core.identifiers import ExternalMessageId, SessionId
from core.memory import DeepMemory
from core.pacing import (
    compute_bubble_typing_delay,
    is_pass_reply,
    split_human_bubbles,
)
from core.persona.affect_flavors import FlavorStateSnapshot
from core.pipeline.deps import BurstSummary, PendingMessageItem, PipelineDeps
from core.pipeline.scratch import get_active_turn_scratch
from core.pipeline.turn_trace import NULL_TURN_TRACE_BUILDER
from core.protocol import (
    ChannelAdapter,
    ChannelProfile,
    MemoryReadScope,
    PublishGate,
    SendOutcome,
    SendStatus,
    SessionScope,
)
from core.reply_context import strip_orphan_backticks as _strip_orphan_backticks
from core.runtime_context import RuntimeContext
from core.simulation import evaluate_provocation
from skills import SkillPromptInjection

logger = logging.getLogger("jiqimao.brain")

_STICKER_SEND_DELAY_RANGE: tuple[float, float] = (0.4, 0.9)
_LOG_REPLY_PREVIEW_CHARS: int = 80


def record_injected_deep_memory_recalls(
    deps: PipelineDeps,
    injected_memories: Sequence[DeepMemory],
) -> None:
    if not injected_memories:
        return
    living = getattr(deps.memory, "living", None)
    record_recall = getattr(living, "record_deep_memory_recall", None)
    if not callable(record_recall):
        return
    ts = int(time.time())
    seen_ids: set[int] = set()
    for mem in injected_memories:
        if mem.id in seen_ids:
            continue
        seen_ids.add(mem.id)
        try:
            record_recall(mem.id, now_ts=ts)
        except Exception as exc:
            logger.debug("深层记忆召回计数更新失败(id=%s): %s", mem.id, type(exc).__name__)


def record_flush_telemetry(
    deps: PipelineDeps,
    *,
    session_id: SessionId,
    channel_profile: ChannelProfile,
    state_snapshot: Any,
    current_content: str,
    replied: bool,
) -> None:
    telemetry_writer = deps.telemetry_writer
    if telemetry_writer is None or not getattr(telemetry_writer, "enabled", False):
        return
    try:
        global_attn = deps.global_attention
        attn_load = (
            float(global_attn.get_snapshot().attention_load) if global_attn is not None else 0.0
        )
        prov_score = (
            evaluate_provocation(
                current_content,
                profile=channel_profile,
                threshold=float(getattr(deps.cfg, "bili_provocation_threshold", 0.6)),
                rules_path=getattr(deps.cfg, "provocation_rules_path", None),
            ).score
            if channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
            else 0.0
        )
        telemetry_writer.record(
            session_id=session_id,
            interaction_mode=channel_profile.interaction_mode.value,
            activity_mode=str(getattr(state_snapshot, "activity_mode", "unknown")),
            mood_fast=float(getattr(state_snapshot, "mood_fast", 0.0)),
            mood_slow=float(getattr(state_snapshot, "mood_slow", 60.0)),
            attention_load=attn_load,
            provocation_score=prov_score,
            replied=replied,
        )
    except Exception as exc:
        logger.debug("运行遥测打点忽略异常: %s", type(exc).__name__)


async def send_transient_failure_fallback(
    deps: PipelineDeps,
    *,
    adapter: ChannelAdapter,
    session_id: SessionId,
    target_id: str,
    text: str,
    is_private: bool,
    reply_message_id: ExternalMessageId | None = None,
) -> SendOutcome:
    """纯瞬态系统兜底发送：物理绕过记忆写入、情绪、拆泡、表情包、计数与冷却更新。"""
    outcome = await deps.send_text_with_outcome(
        adapter,
        target_id=target_id,
        text=text,
        is_private=is_private,
        reply_message_id=reply_message_id,
    )
    if outcome.status is not SendStatus.SENT:
        logger.warning(
            "[%s] 系统失败兜底提示发送未确认或失败 (status=%s, reason=%s)",
            session_id,
            outcome.status.value,
            outcome.reason or outcome.status.value,
        )
    return outcome


async def _send_bubbles_and_sticker(
    deps: PipelineDeps,
    recent_stickers: dict[SessionId, deque[str]],
    *,
    adapter: ChannelAdapter,
    session_id: SessionId,
    target_id: str,
    bubbles: list[str],
    sticker_category: str,
    sticker_path: Any,
    reply_target_msg_id: ExternalMessageId | None,
    is_private: bool,
    is_direct: bool,
    bubble_delay_scale: float,
) -> tuple[list[str], bool, ExternalMessageId | None, SendStatus]:
    sent_msg_id: ExternalMessageId | None = None
    sent_bubbles: list[str] = []
    send_aborted = False
    last_status = SendStatus.FAILED
    for idx, bubble in enumerate(bubbles):
        if idx > 0:
            await asyncio.sleep(compute_bubble_typing_delay(bubble, delay_scale=bubble_delay_scale))
        outcome = await deps.send_text_with_outcome(
            adapter,
            target_id=target_id,
            text=bubble,
            is_private=is_private,
            reply_message_id=(
                reply_target_msg_id if (idx == 0 and not is_private and is_direct) else None
            ),
        )
        last_status = outcome.status
        if outcome.status is SendStatus.SENT:
            sent_bubbles.append(bubble)
            if sent_msg_id is None and outcome.message_id is not None:
                sent_msg_id = outcome.message_id
        elif outcome.status is SendStatus.UNCONFIRMED:
            logger.warning(
                "[%s] 发送回复回包超时未确认 (status=%s, reason=%s)，严禁自动重发且不写入 assistant 历史",
                session_id,
                outcome.status.value,
                outcome.reason or "timeout",
            )
            send_aborted = True
            break
        else:
            logger.warning(
                "[%s] 发送回复失败 (status=%s, reason=%s)，不写入 assistant 历史",
                session_id,
                outcome.status.value,
                outcome.reason or "failed",
            )
            send_aborted = True
            break

    sticker_sent = False
    if not send_aborted and sticker_path is not None and sticker_category:
        if sent_bubbles:
            await asyncio.sleep(random.uniform(*_STICKER_SEND_DELAY_RANGE))
        img_outcome = await deps.send_image_with_outcome(
            adapter,
            target_id=target_id,
            image_path=sticker_path,
            is_private=is_private,
        )
        if img_outcome.status is SendStatus.SENT:
            sticker_sent = True
            last_status = SendStatus.SENT
            deps.stickers.mark_used(session_id, sticker_category)
            buf = recent_stickers.setdefault(session_id, deque(maxlen=3))
            buf.append(sticker_category)
            if sent_msg_id is None and img_outcome.message_id is not None:
                sent_msg_id = img_outcome.message_id
        else:
            if not sent_bubbles:
                last_status = img_outcome.status
            logger.warning(
                "[%s] 发送表情包未确认或失败 (status=%s, reason=%s)",
                session_id,
                img_outcome.status.value,
                img_outcome.reason or img_outcome.status.value,
            )
    return sent_bubbles, sticker_sent, sent_msg_id, last_status


def _record_sent_reply_state(
    deps: PipelineDeps,
    runtime_ctx: RuntimeContext,
    set_last_affect_cue_id: Callable[[str], None],
    *,
    adapter: ChannelAdapter,
    session_id: SessionId,
    items: list[PendingMessageItem],
    summary: BurstSummary,
    sent_bubbles: list[str],
    sticker_sent: bool,
    sticker_category: str,
    sticker_path: Any,
    sent_msg_id: ExternalMessageId | None,
    is_direct: bool,
    is_private: bool,
    llm_tail: str,
    wake_hint_used: bool,
    entry_generation: int | None,
    affect_snapshot_to_persist: FlavorStateSnapshot | None,
    affect_cue_id: str,
) -> None:
    if wake_hint_used:
        runtime_ctx.lifecycle.consume_wake_hint(expected_generation=entry_generation)

    if affect_snapshot_to_persist is not None and not adapter.capabilities.is_public_channel:
        try:
            deps.state_engine.save_affect_flavors(affect_snapshot_to_persist)
            if affect_cue_id:
                set_last_affect_cue_id(affect_cue_id)
        except Exception as exc:
            logger.debug("保存8维情绪味道失败（已静默降级）: %s", type(exc).__name__)

    global_attention = deps.global_attention
    if global_attention is not None:
        global_attention.record_activity(session_id, weight=0.30, hold_seconds=60.0)
    deps.cooldown.mark_replied(session_id)
    deps.interjection.record_bot_reply(
        session_id,
        is_direct=is_direct,
        active_window=deps.cfg.active_chat_window_seconds,
        replied_user_ids=[uid for uid, _ in summary.unique_senders],
    )
    deps.actions.notify_bot_replied(session_id)
    if (
        not is_private
        and not adapter.capabilities.is_public_channel
        and deps.cfg.enable_windowed_listening
    ):
        deps.listening_window.renew_direct_if_active(session_id, now_ts=time.time())
    runtime_ctx.increment_reply_count()
    if (
        not is_private
        and deps.cfg.bot_peer_users
        and any(it.user_id in deps.cfg.bot_peer_users for it in items)
    ):
        rounds, tripped = deps.peer_breaker.record_peer_reply(
            session_id,
            max_rounds=deps.cfg.bot_peer_max_rounds,
            cooldown_seconds=deps.cfg.bot_peer_cooldown_seconds,
        )
        if tripped:
            logger.info(
                "[%s] 与友军机器人互聊已达 %d 轮上限，自动进入 %.0fs 互聊冷却",
                session_id,
                rounds,
                deps.cfg.bot_peer_cooldown_seconds,
            )

    last_item = items[-1]
    joined_reply = "\n".join(sent_bubbles)
    log_reply = " / ".join(sent_bubbles) if len(sent_bubbles) > 1 else joined_reply
    if sticker_sent and sticker_category and sticker_path is not None:
        log_reply = f"{log_reply} [已发图:{sticker_category}]".strip()
    deps.memory.save_message(
        session_id=session_id,
        message_id=sent_msg_id,
        user_id=last_item.self_id,
        nickname=deps.cfg.bot_name,
        role="assistant",
        content=joined_reply or "（发了一张表情包）",
    )
    merged_tag = f"合并{len(items)}条/" if len(items) > 1 else ""
    preview = log_reply.replace("\n", " ")[:_LOG_REPLY_PREVIEW_CHARS]
    mode = "私聊" if is_private else ("直呼" if is_direct else "插话")
    tail_suffix = f" {llm_tail}" if llm_tail else ""
    logger.info(
        "[%s] 回复 %s (%s%s): %s%s",
        session_id,
        summary.current_sender,
        merged_tag,
        mode,
        preview,
        tail_suffix,
    )


async def deliver_reply_and_record(
    deps: PipelineDeps,
    runtime_ctx: RuntimeContext,
    recent_stickers: dict[SessionId, deque[str]],
    set_last_affect_cue_id: Callable[[str], None],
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
    active_turn = get_active_turn_scratch()
    tb = active_turn.trace_builder if active_turn is not None else NULL_TURN_TRACE_BUILDER
    last_item = items[-1]
    target_id = last_item.target_id
    raw_reply = _strip_orphan_backticks(raw_reply)
    if allow_pass and is_pass_reply(raw_reply):
        tb.record_delivery(send_outcome="PASS", bubbles=0, sticker_sent=False)
        logger.info("[%s] 随机插话命中但 AI 判断无需插嘴 ([PASS])，默默潜水", session_id)
        return False

    reply_text, sticker_category = extract_sticker_tag(
        raw_reply, available_stickers, sticker_manager=deps.stickers
    )
    sticker_path = (
        deps.stickers.pick_sticker(
            sticker_category,
            query_embedding=query_embedding,
            sticker_embeddings=sticker_embeddings,
        )
        if sticker_category
        else None
    )
    if not reply_text and (sticker_path is None or not sticker_category):
        if not is_direct and not is_private:
            tb.record_delivery(send_outcome="PASS", bubbles=0, sticker_sent=False)
            logger.info("[%s] 随机插话解析结果为空，跳过本次回复", session_id)
            return False
        reply_text = "呜喵？"

    scope = SessionScope(
        platform=last_item.platform,
        session_id=session_id,
        target_id=target_id,
        is_private=is_private,
        is_public_channel=bool(adapter.capabilities.is_public_channel),
    )
    resolved_skill_disables_split = (
        bool(skill_disables_split)
        if skill_disables_split is not None
        else bool(skill_injection and skill_injection.disable_bubble_split)
    )
    publish_result = PublishGate().evaluate(
        scope,
        has_reply_text=bool(reply_text),
        has_sticker=bool(sticker_path and sticker_category),
        split_enabled=deps.cfg.split_reply_bubbles,
        skill_disables_split=resolved_skill_disables_split,
        affect_disables_split=bool(affect_disables_split),
    )
    publish_decision = publish_result.value
    disable_split = not bool(publish_decision and publish_decision.split_bubbles)
    bubbles: list[str] = (
        split_human_bubbles(
            reply_text, max_bubbles=deps.cfg.max_reply_bubbles, strip_trailing_period=True
        )
        if (reply_text and deps.cfg.split_reply_bubbles and not disable_split)
        else ([reply_text] if reply_text else [])
    )

    await deps.wait_reply_delay(started_at, is_followup=is_followup)
    sent_bubbles, sticker_sent, sent_msg_id, last_status = await _send_bubbles_and_sticker(
        deps,
        recent_stickers,
        adapter=adapter,
        session_id=session_id,
        target_id=target_id,
        bubbles=bubbles,
        sticker_category=sticker_category or "",
        sticker_path=sticker_path,
        reply_target_msg_id=summary.reply_target_msg_id,
        is_private=is_private,
        is_direct=is_direct,
        bubble_delay_scale=bubble_delay_scale,
    )
    if not (sent_bubbles or sticker_sent):
        outcome_str = "UNCONFIRMED" if last_status is SendStatus.UNCONFIRMED else "FAILED"
        tb.record_delivery(send_outcome=outcome_str, bubbles=0, sticker_sent=False)
        return False

    tb.record_delivery(send_outcome="SENT", bubbles=len(sent_bubbles), sticker_sent=sticker_sent)

    _record_sent_reply_state(
        deps,
        runtime_ctx,
        set_last_affect_cue_id,
        adapter=adapter,
        session_id=session_id,
        items=items,
        summary=summary,
        sent_bubbles=sent_bubbles,
        sticker_sent=sticker_sent,
        sticker_category=sticker_category or "",
        sticker_path=sticker_path,
        sent_msg_id=sent_msg_id,
        is_direct=is_direct,
        is_private=is_private,
        llm_tail=llm_tail,
        wake_hint_used=wake_hint_used,
        entry_generation=entry_generation,
        affect_snapshot_to_persist=affect_snapshot_to_persist,
        affect_cue_id=affect_cue_id,
    )
    return True
