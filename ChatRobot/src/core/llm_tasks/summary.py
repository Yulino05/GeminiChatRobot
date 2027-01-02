"""聊天记录分析与总结领域任务。"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from core.llm_context import SUMMARY_MAX_OUTPUT_TOKENS, TEMP_SUMMARY, format_history
from core.llm_providers import (
    LLMRequest,
    ModelSlot,
    ProviderCapability,
    ProviderMessage,
    ProviderPart,
)
from core.llm_tasks.protocol import LLMTaskGateway
from core.memory import StoredMessage
from core.pacing import format_current_time
from core.token_budget import BudgetPriority, TokenBudgetExceeded

logger = logging.getLogger(__name__)


def build_chat_summary_prompt(
    messages: Sequence[StoredMessage],
    *,
    scope_label: str,
    is_private: bool,
) -> str:
    """按既有字节序组装群聊/私聊总结提示词。"""
    transcript = format_history(messages)
    chat_type = "一对一私聊" if is_private else "群聊"
    return (
        f"当前时间：{format_current_time()}\n"
        f"以下是【{scope_label}】的{chat_type}记录（共 {len(messages)} 条）：\n\n"
        f"{transcript}\n\n"
        "请按要求生成聊天分析与总结："
    )


async def summarize_chat(
    gateway: LLMTaskGateway,
    *,
    messages: Sequence[StoredMessage],
    scope_label: str,
    is_private: bool = False,
    session_id: str = "",
    current_sender_is_owner: bool = False,
    budget_priority: BudgetPriority | None = None,
) -> str:
    """分析并总结指定区间的群聊或私聊记录。"""
    tpl = gateway._templates()
    if not messages:
        return tpl.render(
            "summary_empty_reply",
            scope_label=scope_label,
            bot_name=gateway.settings.bot_name,
        )

    prompt = build_chat_summary_prompt(messages, scope_label=scope_label, is_private=is_private)
    call_priority = gateway._resolve_chat_priority(
        is_private=is_private,
        current_sender_is_owner=current_sender_is_owner,
        budget_priority=budget_priority,
    )
    bg_thinking_level = getattr(gateway.settings, "gemini_bg_thinking_level", "medium") or "medium"
    request = LLMRequest(
        model="",
        messages=(ProviderMessage(role="user", parts=(ProviderPart(kind="text", text=prompt),)),),
        system_instruction=gateway.settings.summary_prompt,
        temperature=TEMP_SUMMARY,
        thinking_level=bg_thinking_level,
        max_output_tokens=gateway._apply_thinking_token_floor(
            SUMMARY_MAX_OUTPUT_TOKENS,
            bg_thinking_level,
        ),
        capability=ProviderCapability.CHAT,
        model_slot=ModelSlot.SUMMARY,
    )
    try:
        response = await gateway._generate_content(
            request,
            task_type="summary",
            priority=call_priority,
        )
        result = gateway._extract_text(response)
        return result or tpl.render("summary_fallback", bot_name=gateway.settings.bot_name)
    except TokenBudgetExceeded as exc:
        gateway.last_budget_decision = exc.decision
        logger.info(
            "聊天记录总结触发 Token 预算门禁（reason=%s, priority=%s, local_date=%s, remaining=%d）",
            exc.reason,
            call_priority.value,
            exc.decision.local_date,
            exc.decision.remaining_tokens,
        )
        return tpl.render("summary_fallback", bot_name=gateway.settings.bot_name)
    except Exception as exc:
        ev = gateway._report_error(
            operation="聊天记录总结",
            model=gateway._resolve_reported_model(exc, slot=ModelSlot.SUMMARY),
            exc=exc,
            session_id=session_id,
            capability=ProviderCapability.CHAT.value,
        )
        logger.error("调用 LLM 聊天总结接口失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
        return tpl.render("summary_error_fallback", bot_name=gateway.settings.bot_name)
