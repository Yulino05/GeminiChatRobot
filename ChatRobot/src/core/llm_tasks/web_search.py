"""联网搜索领域任务（自动上下文事实摘要模式与交互式 `/搜索` 模式）。"""

from __future__ import annotations

import logging

from core.llm_context import (
    ONLINE_SEARCH_MAX_OUTPUT_TOKENS,
    TEMP_ONLINE_LOOKUP,
    TEMP_STRUCTURED,
)
from core.llm_providers import (
    LLMRequest,
    ModelSlot,
    ProviderCapability,
    ProviderMessage,
    ProviderPart,
)
from core.llm_tasks.protocol import LLMTaskGateway
from core.pacing import format_current_time
from core.prompt_templates import PromptTemplateManager
from core.token_budget import BudgetPriority, TokenBudgetExceeded

logger = logging.getLogger(__name__)


def build_raw_context_search_request(
    gateway: LLMTaskGateway,
    *,
    query: str,
) -> LLMRequest:
    """构造静默事实摘要联网检索请求（供自动联网搜索注入动态上下文使用）。"""
    sections = [
        f"【当前时间】\n{format_current_time()}",
        (
            "【联网事实摘要任务】\n"
            "请联网检索以下问题并返回精简、客观的事实摘要（200~350 字内，纯文本要点，"
            "保留关键日期与数据，不要寒暄、不要角色扮演、不要反问，"
            "若无可靠结果直接返回空串）：\n"
            f"{query}"
        ),
    ]
    search_thinking_level = "low"
    return LLMRequest(
        model="",
        messages=(
            ProviderMessage(
                role="user",
                parts=(ProviderPart(kind="text", text="\n\n".join(sections)),),
            ),
        ),
        system_instruction="",
        temperature=TEMP_STRUCTURED,
        thinking_level=search_thinking_level,
        max_output_tokens=gateway._apply_thinking_token_floor(
            ONLINE_SEARCH_MAX_OUTPUT_TOKENS,
            search_thinking_level,
        ),
        use_web_search=True,
        capability=ProviderCapability.WEB_SEARCH,
        model_slot=ModelSlot.CHAT,
    )


def build_interactive_search_request(
    gateway: LLMTaskGateway,
    *,
    query: str,
    speaker_card: str,
    is_private: bool,
    tpl: PromptTemplateManager,
) -> LLMRequest:
    """构造显式 `/搜索` 交互回复联网检索请求。"""
    sections = [f"【当前时间】\n{format_current_time()}"]
    if speaker_card:
        sections.append(f"【当前提问对象】\n{speaker_card}")
    chat_scene = "私聊" if is_private else "群聊"
    sections.append(
        tpl.render(
            "online_lookup_prompt",
            chat_scene=chat_scene,
            query=query,
            bot_name=gateway.settings.bot_name,
        )
    )
    chat_thinking_level = getattr(gateway.settings, "gemini_thinking_level", "low") or "low"
    return LLMRequest(
        model="",
        messages=(
            ProviderMessage(
                role="user",
                parts=(ProviderPart(kind="text", text="\n\n".join(sections)),),
            ),
        ),
        system_instruction=gateway.settings.system_prompt,
        temperature=TEMP_ONLINE_LOOKUP,
        thinking_level=chat_thinking_level,
        max_output_tokens=gateway._apply_thinking_token_floor(
            ONLINE_SEARCH_MAX_OUTPUT_TOKENS,
            chat_thinking_level,
        ),
        use_web_search=True,
        capability=ProviderCapability.WEB_SEARCH,
        model_slot=ModelSlot.CHAT,
    )


async def search_online(
    gateway: LLMTaskGateway,
    *,
    query: str,
    speaker_card: str = "",
    is_private: bool = False,
    session_id: str = "",
    current_sender_is_owner: bool = False,
    budget_priority: BudgetPriority | None = None,
    raw_context_mode: bool = False,
    timeout: float | None = None,
) -> str:
    """通过具备 web_search 能力的 Provider 执行联网搜索通用信息、热点或热梗。"""
    tpl = gateway._templates()
    call_priority = gateway._resolve_chat_priority(
        is_private=is_private,
        current_sender_is_owner=current_sender_is_owner,
        budget_priority=budget_priority,
    )
    if raw_context_mode:
        request = build_raw_context_search_request(gateway, query=query)
        try:
            response = await gateway._generate_content(
                request,
                task_type="chat",
                priority=call_priority,
                timeout_override=timeout,
            )
            return gateway._extract_text(response).strip()
        except TokenBudgetExceeded as exc:
            gateway.last_budget_decision = exc.decision
            logger.debug(
                "自动联网搜索触发 Token 预算门禁，静默降级（reason=%s, remaining=%d）",
                exc.reason,
                exc.decision.remaining_tokens,
            )
            return ""
        except Exception as exc:
            logger.debug(
                "自动联网搜索失败，静默降级继续主回复（%s）",
                type(exc).__name__,
            )
            return ""

    request = build_interactive_search_request(
        gateway,
        query=query,
        speaker_card=speaker_card,
        is_private=is_private,
        tpl=tpl,
    )
    try:
        response = await gateway._generate_content(
            request,
            task_type="chat",
            priority=call_priority,
            timeout_override=timeout,
        )
        text = gateway._extract_text(response)
        return text or tpl.render(
            "online_lookup_empty", query=query, bot_name=gateway.settings.bot_name
        )
    except TokenBudgetExceeded as exc:
        gateway.last_budget_decision = exc.decision
        logger.info(
            "联网搜索触发 Token 预算门禁（reason=%s, priority=%s, local_date=%s, remaining=%d）",
            exc.reason,
            call_priority.value,
            exc.decision.local_date,
            exc.decision.remaining_tokens,
        )
        return tpl.render("online_lookup_empty", query=query, bot_name=gateway.settings.bot_name)
    except Exception as exc:
        ev = gateway._report_error(
            operation=f"联网搜索({query[:24]})",
            model=gateway._resolve_reported_model(exc, slot=ModelSlot.CHAT),
            exc=exc,
            session_id=session_id,
            capability=ProviderCapability.WEB_SEARCH.value,
        )
        logger.error("联网搜索失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
        return tpl.render("online_lookup_error", query=query, bot_name=gateway.settings.bot_name)
