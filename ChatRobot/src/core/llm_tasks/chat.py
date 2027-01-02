"""主对话回复领域任务：拆分为请求组装、工具回合循环与结果解析三段。"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from core.llm_context import MAX_TOOL_ROUNDS, build_chat_prompt
from core.llm_providers import (
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderCapability,
    ProviderMessage,
    ProviderPart,
    ToolCall,
    ToolDefinition,
)
from core.llm_tasks.protocol import (
    ACTIVE_CHAT_ROUTE_STATS,
    ChatReplyResult,
    LLMTaskGateway,
    ToolCallRequest,
    ToolExecutor,
)
from core.memory import StoredMessage, UserProfile, UserRelation
from core.pacing import PreparedImage
from core.prompt_templates import PromptTemplateManager
from core.token_budget import BudgetPriority, TokenBudgetExceeded

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedChatRequest:
    """阶段 ①（请求组装）产物：中性基础请求、思考档位与预算优先级。"""

    base_request: LLMRequest
    thinking_level: str
    priority: BudgetPriority


@dataclass(frozen=True)
class ChatToolLoopOutput:
    """阶段 ②（工具回合循环）产物：最终响应、文本、未决工具与首轮耗时。"""

    response: LLMResponse
    reply: str
    tool_calls: list[ToolCallRequest]
    latency_sec: float


def assemble_chat_request(
    gateway: LLMTaskGateway,
    *,
    tpl: PromptTemplateManager,
    recent_messages: Sequence[StoredMessage],
    current_sender: str,
    current_content: str,
    current_sender_is_owner: bool = False,
    speaker_cards: str = "",
    skill_context: str = "",
    skill_guidance: str = "",
    skill_temperature: float | None = None,
    skill_min_output_tokens: int = 0,
    knowledge_context: str = "",
    meme_context: str = "",
    is_knowledge_query: bool = False,
    images: Sequence[PreparedImage] = (),
    quoted_context: str = "",
    profiles: Sequence[UserProfile] = (),
    relations: Sequence[UserRelation] = (),
    is_direct: bool = True,
    is_private: bool = False,
    allow_pass: bool = False,
    available_stickers: Sequence[str] = (),
    catchphrase_hint: str = "",
    attention_context_block: str = "",
    owner_memory_context: str = "",
    changelog_context: str = "",
    self_knowledge_context: str = "",
    is_question_mode: bool = False,
    system_instruction_override: str | Mapping[str, Any] = "",
    dynamic_tail_cue: str = "",
    function_declarations: Sequence[ToolDefinition | Any] = (),
    native_contents: Sequence[dict[str, Any]] | None = None,
    budget_priority: BudgetPriority | None = None,
    thinking_level_override: str = "",
    affect_length_guidance: str = "",
    affect_max_output_tokens: int = 0,
    web_search_context: str = "",
) -> PreparedChatRequest:
    """阶段 ①：将对话上下文、模板与偏好参数组装为中性 `LLMRequest`。"""
    prompt_data = build_chat_prompt(
        settings=gateway.settings,
        templates=tpl,
        recent_messages=recent_messages,
        current_sender=current_sender,
        current_content=current_content,
        current_sender_is_owner=current_sender_is_owner,
        speaker_cards=speaker_cards,
        skill_context=skill_context,
        skill_guidance=skill_guidance,
        skill_temperature=skill_temperature,
        skill_min_output_tokens=skill_min_output_tokens,
        knowledge_context=knowledge_context,
        meme_context=meme_context,
        is_knowledge_query=is_knowledge_query,
        images=images,
        quoted_context=quoted_context,
        profiles=profiles,
        relations=relations,
        is_direct=is_direct,
        is_private=is_private,
        allow_pass=allow_pass,
        available_stickers=available_stickers,
        catchphrase_hint=catchphrase_hint,
        attention_context_block=attention_context_block,
        owner_memory_context=owner_memory_context,
        changelog_context=changelog_context,
        self_knowledge_context=self_knowledge_context,
        is_question_mode=is_question_mode,
        system_instruction_override=system_instruction_override,
        dynamic_tail_cue=dynamic_tail_cue,
        function_declarations=function_declarations,
        native_contents=native_contents,
        thinking_level_override=thinking_level_override,
        affect_length_guidance=affect_length_guidance,
        affect_max_output_tokens=affect_max_output_tokens,
        web_search_context=web_search_context,
    )
    call_priority = gateway._resolve_chat_priority(
        is_private=is_private,
        current_sender_is_owner=current_sender_is_owner,
        budget_priority=budget_priority,
    )
    base_request = prompt_data.to_llm_request(
        model="",
        model_slot=ModelSlot.CHAT,
        capability=ProviderCapability.CHAT,
    )
    return PreparedChatRequest(
        base_request=base_request,
        thinking_level=prompt_data.thinking_level,
        priority=call_priority,
    )


async def _execute_single_tool_round(
    tool_calls: Sequence[ToolCallRequest],
    raw_calls: Sequence[ToolCall],
    tool_executor: ToolExecutor,
) -> tuple[list[tuple[ToolCall, dict[str, Any]]], bool, bool]:
    """执行单轮只读工具调用并区分成功结果、延迟动作与失败降级。"""
    round_results: list[tuple[ToolCall, dict[str, Any]]] = []
    deferred_action = False
    failed_result = False
    for idx, call in enumerate(tool_calls):
        orig_call = (
            raw_calls[idx]
            if idx < len(raw_calls)
            else ToolCall(name=call.name, arguments=dict(call.args))
        )
        try:
            result = await asyncio.wait_for(tool_executor(call), timeout=8.0)
        except TimeoutError:
            logger.warning("Function Calling 工具 %s 超时，静默回退", call.name)
            result = None
        except Exception as exc:
            logger.warning("Function Calling 工具 %s 失败，静默回退: %s", call.name, exc)
            result = None
        if result is None:
            failed_result = True
            break
        if not isinstance(result, dict) or not result:
            logger.warning("Function Calling 工具 %s 返回空结果，静默回退", call.name)
            failed_result = True
            break
        if result.get("_defer"):
            deferred_action = True
            break
        round_results.append((orig_call, result))
    return round_results, deferred_action, failed_result


def _append_tool_round_messages(
    messages: list[ProviderMessage],
    *,
    reply: str,
    round_results: Sequence[tuple[ToolCall, dict[str, Any]]],
) -> None:
    model_parts: list[ProviderPart] = []
    if reply:
        model_parts.append(ProviderPart(kind="text", text=reply))
    for orig_call, _ in round_results:
        model_parts.append(
            ProviderPart(
                kind="tool_call",
                name=orig_call.name,
                arguments=dict(orig_call.arguments),
                call_id=orig_call.call_id,
            )
        )
    messages.append(ProviderMessage(role="model", parts=tuple(model_parts)))
    messages.append(
        ProviderMessage(
            role="tool",
            parts=tuple(
                ProviderPart(
                    kind="tool_result",
                    name=orig_call.name,
                    call_id=orig_call.call_id,
                    response=result,
                )
                for orig_call, result in round_results
            ),
        )
    )


async def run_chat_tool_rounds(
    gateway: LLMTaskGateway,
    prepared: PreparedChatRequest,
    *,
    tool_executor: ToolExecutor | None,
    max_tool_rounds: int,
    tpl: PromptTemplateManager,
    started_at: float,
) -> ChatToolLoopOutput:
    """阶段 ②：执行首轮生成与受限次数的只读工具调用回合循环。"""
    base_request = prepared.base_request
    messages: list[ProviderMessage] = list(base_request.messages)
    response = await gateway._generate_content(
        base_request,
        task_type="chat",
        priority=prepared.priority,
    )
    latency_sec = max(0.0, time.monotonic() - started_at)
    raw_calls: list[ToolCall] = list(response.tool_calls)
    tool_calls = gateway._extract_function_calls(response)
    reply = gateway._extract_text(response)

    # 只有显式传入只读 executor 时才进入工具回合。动作类工具仍由
    # BotBrain 的确定性路径处理，避免副作用动作被重复执行。
    rounds = 0
    max_rounds = max(0, min(MAX_TOOL_ROUNDS, int(max_tool_rounds)))
    deferred_action_seen = False
    while tool_executor is not None and tool_calls and rounds < max_rounds:
        round_results, deferred_action, failed_result = await _execute_single_tool_round(
            tool_calls, raw_calls, tool_executor
        )
        if deferred_action:
            deferred_action_seen = True
            break
        if failed_result or not round_results:
            tool_calls = []
            reply = reply or tpl.render("reply_empty_fallback", bot_name=gateway.settings.bot_name)
            break

        _append_tool_round_messages(messages, reply=reply, round_results=round_results)
        next_request = replace(base_request, messages=tuple(messages))
        response = await gateway._generate_content(
            next_request,
            task_type="chat",
            priority=prepared.priority,
        )
        rounds += 1
        raw_calls = list(response.tool_calls)
        tool_calls = gateway._extract_function_calls(response)
        reply = gateway._extract_text(response)

    if (
        tool_executor is not None
        and tool_calls
        and not deferred_action_seen
        and rounds >= max_rounds
    ):
        logger.warning("Function Calling 达到 max_tool_rounds=%d，截断后续工具调用", max_rounds)
        tool_calls = []
        reply = reply or tpl.render("reply_empty_fallback", bot_name=gateway.settings.bot_name)

    return ChatToolLoopOutput(
        response=response,
        reply=reply,
        tool_calls=tool_calls,
        latency_sec=latency_sec,
    )


def resolve_chat_reply_result(
    gateway: LLMTaskGateway,
    *,
    response: LLMResponse,
    reply: str,
    tool_calls: list[ToolCallRequest],
    thinking_level: str,
    latency_sec: float,
    route_stats: dict[str, Any],
    tpl: PromptTemplateManager,
) -> ChatReplyResult:
    """阶段 ③（正常出口）：汇总路由元数据、用量与空回复兜底并产出 `ChatReplyResult`。"""
    if not route_stats["recorded"]:
        usage_obj = gateway._extract_budget_usage(response)
        route_stats["route_name"] = response.provider or getattr(gateway.router, "primary_name", "")
        route_stats["tokens_in"] = usage_obj.input_tokens
        route_stats["tokens_out"] = usage_obj.output_tokens
    used_fb = bool(route_stats["used_fallback"])
    is_empty = not reply and not tool_calls
    return ChatReplyResult(
        text=tpl.render("reply_empty_fallback", bot_name=gateway.settings.bot_name)
        if is_empty
        else reply,
        tool_calls=[] if is_empty else tool_calls,
        thinking_level=thinking_level,
        latency_sec=latency_sec,
        thinking_tokens=response.thoughts_token_count,
        provider_slot="fallback" if used_fb else "primary",
        route_name=str(route_stats["route_name"] or ""),
        fallback_used=used_fb,
        tokens_in=int(route_stats["tokens_in"]),
        tokens_out=int(route_stats["tokens_out"]),
        structured_failure="empty_reply" if is_empty else "",
    )


def handle_chat_reply_error(
    gateway: LLMTaskGateway,
    exc: Exception,
    *,
    chat_thinking_level: str,
    latency_sec: float,
    session_id: str,
    should_notify_error: Callable[[], bool] | None,
    route_stats: dict[str, Any],
    tpl: PromptTemplateManager,
) -> ChatReplyResult:
    """阶段 ③（失败出口）：按代次谓词上报脱敏告警并构造结构化失败 `ChatReplyResult`。"""
    notify_allowed = True
    if should_notify_error is not None:
        try:
            notify_allowed = bool(should_notify_error())
        except Exception:
            notify_allowed = False
    fail_cat = str(getattr(exc, "category", "") or type(exc).__name__)
    if notify_allowed:
        ev = gateway._report_error(
            operation="对话回复",
            model=gateway._resolve_reported_model(exc, slot=ModelSlot.CHAT),
            exc=exc,
            session_id=session_id,
            capability=ProviderCapability.CHAT.value,
        )
        fail_cat = ev.category
        logger.error("调用 LLM 对话接口失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
    else:
        logger.info("对话回复失败但调用代次已过期，抑制告警上报: %s", type(exc).__name__)
    return ChatReplyResult(
        text="",
        thinking_level=chat_thinking_level,
        latency_sec=latency_sec,
        failed=True,
        error_fallback_text=tpl.render("reply_error_fallback", bot_name=gateway.settings.bot_name),
        provider_slot="fallback" if route_stats["used_fallback"] else "primary",
        route_name=str(route_stats["route_name"] or getattr(gateway.router, "primary_name", "")),
        fallback_used=bool(route_stats["used_fallback"]),
        structured_failure=fail_cat,
    )


async def run_chat_reply_with_tools(
    gateway: LLMTaskGateway,
    *,
    recent_messages: Sequence[StoredMessage],
    current_sender: str,
    current_content: str,
    current_sender_is_owner: bool = False,
    speaker_cards: str = "",
    skill_context: str = "",
    skill_guidance: str = "",
    skill_temperature: float | None = None,
    skill_min_output_tokens: int = 0,
    knowledge_context: str = "",
    meme_context: str = "",
    is_knowledge_query: bool = False,
    images: Sequence[PreparedImage] = (),
    quoted_context: str = "",
    profiles: Sequence[UserProfile] = (),
    relations: Sequence[UserRelation] = (),
    is_direct: bool = True,
    is_private: bool = False,
    allow_pass: bool = False,
    available_stickers: Sequence[str] = (),
    catchphrase_hint: str = "",
    attention_context_block: str = "",
    owner_memory_context: str = "",
    changelog_context: str = "",
    self_knowledge_context: str = "",
    is_question_mode: bool = False,
    system_instruction_override: str | Mapping[str, Any] = "",
    dynamic_tail_cue: str = "",
    function_declarations: Sequence[ToolDefinition | Any] = (),
    native_contents: Sequence[dict[str, Any]] | None = None,
    tool_executor: ToolExecutor | None = None,
    max_tool_rounds: int = 2,
    session_id: str = "",
    budget_priority: BudgetPriority | None = None,
    should_notify_error: Callable[[], bool] | None = None,
    thinking_level_override: str = "",
    affect_length_guidance: str = "",
    affect_max_output_tokens: int = 0,
    web_search_context: str = "",
) -> ChatReplyResult:
    """串行编排三段对话回复任务：请求组装 → 工具回合循环 → 结果解析。"""
    tpl = gateway._templates()
    prepared = assemble_chat_request(
        gateway,
        tpl=tpl,
        recent_messages=recent_messages,
        current_sender=current_sender,
        current_content=current_content,
        current_sender_is_owner=current_sender_is_owner,
        speaker_cards=speaker_cards,
        skill_context=skill_context,
        skill_guidance=skill_guidance,
        skill_temperature=skill_temperature,
        skill_min_output_tokens=skill_min_output_tokens,
        knowledge_context=knowledge_context,
        meme_context=meme_context,
        is_knowledge_query=is_knowledge_query,
        images=images,
        quoted_context=quoted_context,
        profiles=profiles,
        relations=relations,
        is_direct=is_direct,
        is_private=is_private,
        allow_pass=allow_pass,
        available_stickers=available_stickers,
        catchphrase_hint=catchphrase_hint,
        attention_context_block=attention_context_block,
        owner_memory_context=owner_memory_context,
        changelog_context=changelog_context,
        self_knowledge_context=self_knowledge_context,
        is_question_mode=is_question_mode,
        system_instruction_override=system_instruction_override,
        dynamic_tail_cue=dynamic_tail_cue,
        function_declarations=function_declarations,
        native_contents=native_contents,
        budget_priority=budget_priority,
        thinking_level_override=thinking_level_override,
        affect_length_guidance=affect_length_guidance,
        affect_max_output_tokens=affect_max_output_tokens,
        web_search_context=web_search_context,
    )
    t0 = time.monotonic()
    route_stats: dict[str, Any] = {
        "used_fallback": False,
        "route_name": "",
        "tokens_in": 0,
        "tokens_out": 0,
        "recorded": False,
    }
    stats_token = ACTIVE_CHAT_ROUTE_STATS.set(route_stats)
    try:
        loop_out = await run_chat_tool_rounds(
            gateway,
            prepared,
            tool_executor=tool_executor,
            max_tool_rounds=max_tool_rounds,
            tpl=tpl,
            started_at=t0,
        )
        return resolve_chat_reply_result(
            gateway,
            response=loop_out.response,
            reply=loop_out.reply,
            tool_calls=loop_out.tool_calls,
            thinking_level=prepared.thinking_level,
            latency_sec=loop_out.latency_sec,
            route_stats=route_stats,
            tpl=tpl,
        )
    except TokenBudgetExceeded as exc:
        gateway.last_budget_decision = exc.decision
        logger.info(
            "对话回复触发 Token 预算门禁（reason=%s, priority=%s, local_date=%s, remaining=%d）",
            exc.reason,
            prepared.priority.value,
            exc.decision.local_date,
            exc.decision.remaining_tokens,
        )
        return ChatReplyResult(
            text="", budget_blocked_reason=exc.reason, structured_failure="budget_blocked"
        )
    except Exception as exc:
        return handle_chat_reply_error(
            gateway,
            exc,
            chat_thinking_level=prepared.thinking_level,
            latency_sec=max(0.0, time.monotonic() - t0),
            session_id=session_id,
            should_notify_error=should_notify_error,
            route_stats=route_stats,
            tpl=tpl,
        )
    finally:
        ACTIVE_CHAT_ROUTE_STATS.reset(stats_token)
