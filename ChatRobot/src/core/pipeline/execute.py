"""阶段 ④（模型与执行）：Gate 2 复核、请求拼装、工具回合与交付调用。"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, cast

from core.cognition import (
    CognitionSnapshot,
    ExecutionGuardResult,
    ExpressionPlan,
    PerceptionFrame,
    guard_expression_plan_for_execution,
)
from core.content_assets import extract_sticker_tag
from core.llm import MAX_TOOL_ROUNDS, ChatReplyResult
from core.memory import MAX_INJECTED_DEEP_MEMORIES
from core.pipeline.cognition.signals import extract_query_embedding
from core.pipeline.delivery import (
    record_flush_telemetry,
    record_injected_deep_memory_recalls,
    send_transient_failure_fallback,
)
from core.pipeline.deps import BurstSummary, PendingMessageItem, PipelineDeps
from core.pipeline.plan import resolve_actually_injected_deep_memories
from core.pipeline.scratch import TurnScratch, get_active_turn_scratch
from core.pipeline.turn_trace import NULL_TURN_TRACE_BUILDER
from core.protocol import ChannelAdapter, MemoryReadScope, SessionScope, derive_channel_profile
from core.reply_context import build_native_multiturn_contents
from core.runtime_context import RuntimeContext

logger = logging.getLogger("jiqimao.brain")


async def execute_deferred_tool_calls(
    deps: PipelineDeps,
    *,
    adapter: ChannelAdapter,
    reply_result: ChatReplyResult,
    items: list[PendingMessageItem],
    current_content: str,
    is_direct: bool,
    is_private: bool,
    is_followup: bool,
    has_images: bool,
    started_at: float,
    turn_id: str = "",
) -> bool:
    if not reply_result.tool_calls:
        return False
    await deps.wait_reply_delay(started_at, is_followup=is_followup)
    last_item = items[-1]
    burst_at_uids = [uid for it in items for uid in it.at_user_ids]
    filtered_target_uids = tuple(
        dict.fromkeys(uid for uid in burst_at_uids if uid and uid != last_item.self_id)
    )
    scope = SessionScope(
        platform=last_item.platform,
        session_id=last_item.session_id,
        target_id=last_item.target_id,
        is_private=is_private,
        is_public_channel=bool(adapter.capabilities.is_public_channel),
    )
    channel_profile = derive_channel_profile(adapter.capabilities, scope)
    effective_turn_id = str(turn_id or "").strip() or uuid.uuid4().hex
    fallback_comment, _ = extract_sticker_tag(reply_result.text, [], sticker_manager=deps.stickers)
    tool_ctx = deps.build_action_context(
        adapter,
        platform=last_item.platform,
        session_id=last_item.session_id,
        target_id=last_item.target_id,
        user_id=last_item.user_id,
        self_id=last_item.self_id,
        text=current_content,
        is_private=is_private,
        at_user_ids=burst_at_uids,
        is_at_bot=is_direct,
        has_images=has_images,
        is_direct_signal=is_direct,
    )
    handled = False
    active_turn = get_active_turn_scratch()
    tb = active_turn.trace_builder if active_turn is not None else NULL_TURN_TRACE_BUILDER
    for idx, call in enumerate(reply_result.tool_calls[:MAX_TOOL_ROUNDS]):
        request = deps.execution_guard.build_request(
            tool_name=call.name,
            args=call.args,
            scope=scope,
            channel_profile=channel_profile,
            actor_user_id=last_item.user_id,
            target_session_id=last_item.session_id,
            target_user_ids=filtered_target_uids,
        )
        try:
            exec_result = await asyncio.wait_for(
                deps.execution_guard.execute(
                    request,
                    executor=deps.actions,
                    ctx=tool_ctx,
                    fallback_text=(fallback_comment if idx == 0 else ""),
                    turn_id=effective_turn_id,
                    self_id=last_item.self_id,
                ),
                timeout=8.0,
            )
        except TimeoutError:
            tb.record_tool_call(call.name, "timeout")
            logger.warning(
                "[%s] Function Calling 工具 %s 超时，静默降级", last_item.session_id, call.name
            )
            continue
        if not exec_result.ok or not isinstance(exec_result.value, dict):
            tb.record_tool_call(call.name, "denied")
            logger.warning(
                "[%s] Function Calling 工具 %s 未通过门禁或执行失败 (reason=%s)，静默降级",
                last_item.session_id,
                call.name,
                exec_result.error or "denied",
            )
            continue
        if exec_result.value.get("ok"):
            tb.record_tool_call(call.name, "allowed")
            handled = True
        else:
            tb.record_tool_call(call.name, "error")
    return handled


def _build_native_contents(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    *,
    outbound_current_content: str,
    slim_prompt: bool,
) -> list[dict[str, Any]] | None:
    if not deps.cfg.enable_native_multiturn:
        return None
    media_parts = [
        {
            "inlineData": {
                "mimeType": img.mime_type,
                "data": base64.b64encode(img.data).decode("ascii"),
            }
        }
        for img in frame.prepared_images
    ]
    owner_qq = next(iter(deps.cfg.owner_users), "") if deps.cfg.owner_users else ""
    return build_native_multiturn_contents(
        frame.recent_messages,
        {
            "created_at": int(time.time()),
            "user_id": frame.primary_user_id,
            "nickname": frame.primary_nickname,
            "content": outbound_current_content,
        },
        current_time_str=datetime.now().strftime("%Y-%m-%d %H:%M"),
        owner_qq=str(owner_qq),
        media_parts=media_parts,
        slim=slim_prompt,
    )


def _build_pull_tool_executor(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    *,
    adapter: ChannelAdapter,
    turn_id: str,
    ai_tool_decls: list[Any],
) -> Callable[[Any], Awaitable[dict[str, Any] | None]] | None:
    if not (deps.cfg.enable_memory_pull_tools and ai_tool_decls):
        return None
    from actions import MEMORY_RECALL_TOOL_NAMES

    session_id = frame.scope.session_id
    tool_ctx = deps.build_action_context(
        adapter,
        platform=frame.scope.platform,
        session_id=session_id,
        target_id=frame.scope.target_id,
        user_id=frame.primary_user_id,
        self_id=frame.self_id,
        text=frame.clean_text,
        is_private=frame.is_private,
        at_user_ids=list(frame.at_user_ids),
        is_at_bot=frame.is_direct,
        has_images=bool(frame.prepared_images),
        is_direct_signal=frame.is_direct,
    )
    filtered_target_uids = tuple(
        dict.fromkeys(uid for uid in frame.at_user_ids if uid and uid != frame.self_id)
    )

    async def _execute_pull_tool(call: Any) -> dict[str, Any] | None:
        if call.name not in MEMORY_RECALL_TOOL_NAMES:
            return {"_defer": True}
        active_turn = get_active_turn_scratch()
        tb = active_turn.trace_builder if active_turn is not None else NULL_TURN_TRACE_BUILDER
        guard = deps.execution_guard
        if guard is None:
            tb.record_tool_call(call.name, "denied")
            return {"ok": False, "error": "execution_guard_unavailable"}
        req = guard.build_request(
            tool_name=call.name,
            args=call.args,
            scope=frame.scope,
            channel_profile=frame.channel_profile,
            actor_user_id=frame.primary_user_id,
            target_session_id=session_id,
            target_user_ids=filtered_target_uids,
        )
        exec_res = await guard.execute(
            req,
            executor=deps.actions,
            ctx=tool_ctx,
            turn_id=turn_id,
            self_id=frame.self_id,
        )
        if exec_res.ok and isinstance(exec_res.value, dict):
            tb.record_tool_call(call.name, "allowed" if exec_res.value.get("ok") else "error")
            return exec_res.value
        tb.record_tool_call(call.name, "denied")
        return {"ok": False, "error": exec_res.error or "execution_guard_denied"}

    return _execute_pull_tool


def _fallback_items_from_frame(
    frame: PerceptionFrame,
    adapter: ChannelAdapter,
) -> list[PendingMessageItem]:
    return [
        PendingMessageItem(
            adapter=adapter,
            platform=frame.scope.platform,
            session_id=frame.scope.session_id,
            target_id=frame.scope.target_id,
            is_private=frame.is_private,
            user_id=frame.primary_user_id,
            self_id=frame.self_id,
            message_id=frame.reply_target_msg_id,
            nickname=frame.primary_nickname,
            display_content=frame.clean_text,
            image_urls=[],
            reply_message_id=None,
            row_id=0,
            is_direct=frame.is_direct,
            received_at=frame.started_at,
            is_followup=frame.is_followup,
            at_user_ids=list(frame.at_user_ids),
        )
    ]


async def _invoke_model_chat(
    deps: PipelineDeps,
    runtime_ctx: RuntimeContext,
    frame: PerceptionFrame,
    cognition: CognitionSnapshot,
    effective_plan: ExpressionPlan,
    *,
    outbound_current_content: str,
    available_stickers_list: list[str],
    ai_tool_decls: list[Any],
    native_contents: list[dict[str, Any]] | None,
    tool_executor: Callable[[Any], Awaitable[dict[str, Any] | None]] | None,
    effective_entry_gen: int,
    web_search_context: str,
    turn: TurnScratch,
) -> ChatReplyResult:
    lifecycle = runtime_ctx.lifecycle
    t0 = time.monotonic() if turn.trace_builder.is_active else 0.0
    with lifecycle.track_pre_dispatch_task():
        result = cast(
            ChatReplyResult,
            await deps.llm.chat_reply_with_tools(
                recent_messages=cast(Any, list(frame.recent_messages)),
                current_sender=frame.burst_sender,
                current_content=outbound_current_content,
                current_sender_is_owner=frame.current_sender_is_owner,
                speaker_cards=frame.speaker_cards,
                skill_context=cognition.skill_context,
                skill_guidance=effective_plan.effective_skill_guidance,
                skill_temperature=cognition.skill_temperature,
                skill_min_output_tokens=cognition.skill_min_output_tokens,
                meme_context=cognition.meme_context,
                images=list(frame.prepared_images),
                quoted_context=frame.quoted_text,
                profiles=cast(Any, list(frame.memory_snapshot.profiles)),
                relations=cast(Any, list(frame.memory_snapshot.relations)),
                is_direct=frame.is_direct,
                is_private=frame.is_private,
                allow_pass=effective_plan.allow_pass,
                available_stickers=available_stickers_list,
                catchphrase_hint=effective_plan.catchphrase_hint,
                attention_context_block=frame.attention_context_block,
                owner_memory_context=frame.memory_snapshot.owner_memory_context,
                changelog_context=cognition.changelog_context,
                self_knowledge_context=cognition.self_knowledge_context,
                is_question_mode=effective_plan.is_question_mode,
                system_instruction_override=deps.fixed_system_prefix,
                dynamic_tail_cue=effective_plan.dynamic_tail_cue,
                function_declarations=cast(Any, ai_tool_decls),
                native_contents=native_contents,
                tool_executor=tool_executor,
                max_tool_rounds=2,
                session_id=frame.scope.session_id,
                should_notify_error=lambda: lifecycle.wake_generation == effective_entry_gen,
                thinking_level_override=effective_plan.thinking_level,
                affect_length_guidance=effective_plan.affect_length_guidance,
                affect_max_output_tokens=effective_plan.affect_max_output_tokens,
                web_search_context=web_search_context,
            ),
        )
    if turn.trace_builder.is_active:
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        turn.trace_builder.record_model(
            provider_slot=str(getattr(result, "provider_slot", "") or ""),
            route_name=str(getattr(result, "route_name", "") or ""),
            fallback_used=bool(getattr(result, "fallback_used", False)),
            tokens_in=int(getattr(result, "tokens_in", 0) or 0),
            tokens_out=int(getattr(result, "tokens_out", 0) or 0),
            structured_failure=str(getattr(result, "structured_failure", "") or ""),
            model_ms=elapsed_ms,
        )
    return result


def _format_llm_tail(reply_result: ChatReplyResult) -> str:
    if not (reply_result.thinking_level and reply_result.latency_sec > 0):
        return ""
    if reply_result.thinking_tokens:
        return f"({reply_result.thinking_level} {reply_result.latency_sec:.1f}s · Token: {reply_result.thinking_tokens})"
    return f"({reply_result.thinking_level} {reply_result.latency_sec:.1f}s)"


async def _handle_model_reply_abort(
    deps: PipelineDeps,
    *,
    adapter: ChannelAdapter,
    frame: PerceptionFrame,
    reply_result: ChatReplyResult,
    turn: TurnScratch,
) -> bool:
    """处理预算门禁与模型失败兜底；若本轮应终止后续交付返回 True。"""
    session_id = frame.scope.session_id
    if reply_result.budget_blocked_reason:
        turn.trace_builder.mark_failure("budget_blocked", send_outcome="SKIPPED")
        logger.info(
            "[%s] 本轮回复触发 Token 预算门禁（reason=%s），跳过发送与记忆/冷却更新",
            session_id,
            reply_result.budget_blocked_reason,
        )
        return True
    if not reply_result.failed:
        return False
    fail_code = str(getattr(reply_result, "structured_failure", "") or "") or "llm_error"
    turn.trace_builder.mark_failure(fail_code, send_outcome="FAILED")
    if (frame.is_direct or frame.is_private) and reply_result.error_fallback_text.strip():
        t_deliv = time.monotonic() if turn.trace_builder.is_active else 0.0
        await send_transient_failure_fallback(
            deps,
            adapter=adapter,
            session_id=session_id,
            target_id=frame.scope.target_id,
            text=reply_result.error_fallback_text.strip(),
            is_private=frame.is_private,
            reply_message_id=(
                frame.reply_target_msg_id if (not frame.is_private and frame.is_direct) else None
            ),
        )
        if turn.trace_builder.is_active:
            turn.trace_builder.record_stage_ms("delivery", (time.monotonic() - t_deliv) * 1000.0)
    return True


def _record_confirmed_deep_memory_recalls(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    effective_plan: ExpressionPlan,
    turn: TurnScratch,
    *,
    is_public_scope: bool,
    guard_is_public: bool,
) -> None:
    if is_public_scope or guard_is_public:
        return
    recall_candidates = (
        turn.injected_deep_memories
        if turn.injected_deep_memories is not None
        else frame.memory_snapshot.deep_memories[:MAX_INJECTED_DEEP_MEMORIES]
    )
    confirmed = resolve_actually_injected_deep_memories(
        recall_candidates, effective_plan.dynamic_tail_cue
    )
    record_injected_deep_memory_recalls(deps, confirmed)


async def _deliver_reply_with_telemetry(
    deps: PipelineDeps,
    deliver_callback: Callable[..., Awaitable[bool]],
    frame: PerceptionFrame,
    cognition: CognitionSnapshot,
    effective_plan: ExpressionPlan,
    guard_result: ExecutionGuardResult,
    reply_result: ChatReplyResult,
    *,
    adapter: ChannelAdapter,
    resolved_items: list[PendingMessageItem],
    summary: BurstSummary,
    available_stickers_list: list[str],
    effective_entry_gen: int,
    is_public_scope: bool,
    candidate_affect_snapshot: Any,
    planned_affect_cue_id: str,
    turn: TurnScratch,
) -> None:
    session_id = frame.scope.session_id
    wake_hint_used = bool(
        cognition.wake_hint
        and frame.is_private
        and not is_public_scope
        and cognition.wake_hint in effective_plan.dynamic_tail_cue
    )
    t_deliv = time.monotonic() if turn.trace_builder.is_active else 0.0
    replied = await deliver_callback(
        adapter=adapter,
        session_id=session_id,
        items=resolved_items,
        summary=summary,
        raw_reply=reply_result.text,
        available_stickers=available_stickers_list,
        skill_injection=None,
        skill_disables_split=cognition.skill_disables_split,
        allow_pass=effective_plan.allow_pass,
        is_direct=frame.is_direct,
        is_private=frame.is_private,
        is_followup=frame.is_followup,
        started_at=frame.started_at,
        llm_tail=_format_llm_tail(reply_result),
        query_embedding=(None if is_public_scope else extract_query_embedding(frame)),
        sticker_embeddings=(None if is_public_scope else turn.sticker_embeddings),
        wake_hint_used=wake_hint_used,
        entry_generation=effective_entry_gen,
        affect_disables_split=effective_plan.affect_disables_split,
        bubble_delay_scale=effective_plan.bubble_delay_scale,
        affect_snapshot_to_persist=(
            candidate_affect_snapshot
            if (frame.is_owner_dm and not is_public_scope and not guard_result.is_public_channel)
            else None
        ),
        affect_cue_id=planned_affect_cue_id,
    )
    if turn.trace_builder.is_active:
        turn.trace_builder.record_stage_ms("delivery", (time.monotonic() - t_deliv) * 1000.0)
    record_flush_telemetry(
        deps,
        session_id=session_id,
        channel_profile=frame.channel_profile,
        state_snapshot=cognition.state_snapshot,
        current_content=frame.clean_text,
        replied=replied,
    )


def _prepare_model_call_inputs(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    cognition: CognitionSnapshot,
    effective_plan: ExpressionPlan,
    *,
    adapter: ChannelAdapter,
    is_public_scope: bool,
    slim_prompt: bool,
) -> tuple[
    str,
    list[Any],
    list[dict[str, Any]] | None,
    str,
    Callable[[Any], Awaitable[dict[str, Any] | None]] | None,
    list[str],
]:
    ai_tool_decls = (
        deps.actions.get_ai_tool_declarations()
        if (cognition.allow_tools and not is_public_scope)
        else []
    )
    ocr_outbound_appendix = str(frame.sensor_signals.get("ocr_outbound_appendix") or "").strip()
    outbound_current_content = (
        f"{frame.clean_text}\n\n{ocr_outbound_appendix}"
        if (ocr_outbound_appendix and frame.clean_text)
        else (ocr_outbound_appendix or frame.clean_text)
    )
    native_contents = _build_native_contents(
        deps, frame, outbound_current_content=outbound_current_content, slim_prompt=slim_prompt
    )
    turn_id = uuid.uuid4().hex
    tool_executor = _build_pull_tool_executor(
        deps, frame, adapter=adapter, turn_id=turn_id, ai_tool_decls=ai_tool_decls
    )
    return (
        outbound_current_content,
        ai_tool_decls,
        native_contents,
        turn_id,
        tool_executor,
        list(effective_plan.available_stickers),
    )


async def _try_deferred_tools_with_telemetry(
    deps: PipelineDeps,
    *,
    adapter: ChannelAdapter,
    frame: PerceptionFrame,
    cognition: CognitionSnapshot,
    reply_result: ChatReplyResult,
    resolved_items: list[PendingMessageItem],
    turn_id: str,
    turn: TurnScratch,
) -> bool:
    t_tools = time.monotonic() if turn.trace_builder.is_active else 0.0
    if not await deps.try_execute_tool_calls(
        adapter=adapter,
        reply_result=reply_result,
        items=resolved_items,
        current_content=frame.clean_text,
        is_direct=frame.is_direct,
        is_private=frame.is_private,
        is_followup=frame.is_followup,
        has_images=bool(frame.prepared_images),
        started_at=frame.started_at,
        turn_id=turn_id,
    ):
        return False
    turn.trace_builder.record_delivery(
        send_outcome="SENT",
        bubbles=0,
        sticker_sent=False,
        delivery_ms=(
            (time.monotonic() - t_tools) * 1000.0 if turn.trace_builder.is_active else None
        ),
    )
    record_flush_telemetry(
        deps,
        session_id=frame.scope.session_id,
        channel_profile=frame.channel_profile,
        state_snapshot=cognition.state_snapshot,
        current_content=frame.clean_text,
        replied=True,
    )
    return True


async def execute_expression_plan(
    deps: PipelineDeps,
    runtime_ctx: RuntimeContext,
    deliver_callback: Callable[..., Awaitable[bool]],
    frame: PerceptionFrame,
    cognition: CognitionSnapshot,
    plan: ExpressionPlan,
    *,
    adapter: ChannelAdapter,
    items: list[PendingMessageItem] | None = None,
    entry_generation: int | None = None,
    turn: TurnScratch,
) -> ExecutionGuardResult:
    """阶段 ④（模型与执行）：Gate 2 二次公域门禁复核、模型调用、工具回合、交付与遥测。"""
    session_id = frame.scope.session_id
    is_public_scope = bool(
        frame.is_public_channel
        or adapter.capabilities.is_public_channel
        or frame.channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
        or frame.memory_snapshot.read_scope is MemoryReadScope.PUBLIC_READONLY
    )
    candidate_affect_snapshot = None if is_public_scope else turn.candidate_affect_snapshot
    web_search_context = "" if is_public_scope else turn.web_search_context
    planned_affect_cue_id = "" if is_public_scope else turn.planned_affect_cue_id
    slim_prompt = str(getattr(deps.cfg, "prompt_profile", "full")).lower() == "slim"

    guard_result = guard_expression_plan_for_execution(
        plan,
        scope=frame.scope,
        channel_profile=frame.channel_profile,
        is_owner_dm=frame.is_owner_dm,
        base_thinking_level=deps.cfg.gemini_thinking_level,
    )
    if guard_result.violated:
        logger.warning("%s", guard_result.format_sanitized_warning(session_id=session_id))
    turn.trace_builder.record_gate2(
        stripped_count=len(guard_result.stripped_fields),
        violated=guard_result.violated,
    )
    if guard_result.is_public_channel:
        candidate_affect_snapshot, web_search_context, planned_affect_cue_id = None, "", ""
    effective_plan = guard_result.plan

    resolved_items = items if items is not None else _fallback_items_from_frame(frame, adapter)
    summary = BurstSummary(
        unique_senders=list(frame.unique_senders),
        current_sender=frame.burst_sender,
        current_content=frame.clean_text,
        reply_target_msg_id=frame.reply_target_msg_id,
    )
    (
        outbound_current_content,
        ai_tool_decls,
        native_contents,
        turn_id,
        tool_executor,
        available_stickers_list,
    ) = _prepare_model_call_inputs(
        deps,
        frame,
        cognition,
        effective_plan,
        adapter=adapter,
        is_public_scope=is_public_scope,
        slim_prompt=slim_prompt,
    )
    lifecycle = runtime_ctx.lifecycle
    effective_entry_gen = (
        lifecycle.wake_generation if entry_generation is None else entry_generation
    )
    if lifecycle.wake_generation != effective_entry_gen:
        turn.trace_builder.mark_failure("stale_wake_generation", send_outcome="SKIPPED")
        logger.info("[%s] 执行模型前唤醒代次已切换，丢弃过时批次", session_id)
        return guard_result

    reply_result = await _invoke_model_chat(
        deps,
        runtime_ctx,
        frame,
        cognition,
        effective_plan,
        outbound_current_content=outbound_current_content,
        available_stickers_list=available_stickers_list,
        ai_tool_decls=ai_tool_decls,
        native_contents=native_contents,
        tool_executor=tool_executor,
        effective_entry_gen=effective_entry_gen,
        web_search_context=web_search_context,
        turn=turn,
    )
    if lifecycle.wake_generation != effective_entry_gen:
        turn.trace_builder.mark_failure("stale_wake_generation", send_outcome="SKIPPED")
        logger.info("[%s] LLM 回复完成但唤醒代次已过期，静默丢弃", session_id)
        return guard_result
    if await _handle_model_reply_abort(
        deps, adapter=adapter, frame=frame, reply_result=reply_result, turn=turn
    ):
        return guard_result

    _record_confirmed_deep_memory_recalls(
        deps,
        frame,
        effective_plan,
        turn,
        is_public_scope=is_public_scope,
        guard_is_public=guard_result.is_public_channel,
    )
    if await _try_deferred_tools_with_telemetry(
        deps,
        adapter=adapter,
        frame=frame,
        cognition=cognition,
        reply_result=reply_result,
        resolved_items=resolved_items,
        turn_id=turn_id,
        turn=turn,
    ):
        return guard_result

    await _deliver_reply_with_telemetry(
        deps,
        deliver_callback,
        frame,
        cognition,
        effective_plan,
        guard_result,
        reply_result,
        adapter=adapter,
        resolved_items=resolved_items,
        summary=summary,
        available_stickers_list=available_stickers_list,
        effective_entry_gen=effective_entry_gen,
        is_public_scope=is_public_scope,
        candidate_affect_snapshot=candidate_affect_snapshot,
        planned_affect_cue_id=planned_affect_cue_id,
        turn=turn,
    )
    return guard_result
