"""后台图片/表情包客观识图领域任务。"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from core.llm_context import CAPTION_MAX_OUTPUT_TOKENS, TEMP_STRUCTURED
from core.llm_providers import (
    LLMRequest,
    ModelSlot,
    ProviderCapability,
    ProviderMessage,
    ProviderPart,
)
from core.llm_tasks.protocol import LLMTaskGateway
from core.pacing import PreparedImage
from core.token_budget import BudgetPriority, TokenBudgetExceeded

logger = logging.getLogger(__name__)


async def describe_images(
    gateway: LLMTaskGateway,
    images: Sequence[PreparedImage],
    *,
    session_id: str = "",
) -> str:
    """为聊天中的图片/表情包生成极简客观描述，存入 Memory.db 供后续总结使用。"""
    if not images:
        return ""
    tpl = gateway._templates()
    parts: list[ProviderPart] = [ProviderPart(kind="text", text=tpl.get("image_caption_prompt"))]
    for img in images:
        parts.append(ProviderPart(kind="image", data=img.data, mime_type=img.mime_type))

    # 25 字内后台静默识图固定使用 minimal 思考档，砍掉多余思考 Token 并提速
    caption_thinking_level = "minimal"
    request = LLMRequest(
        model="",
        messages=(ProviderMessage(role="user", parts=tuple(parts)),),
        temperature=TEMP_STRUCTURED,
        thinking_level=caption_thinking_level,
        max_output_tokens=gateway._apply_thinking_token_floor(
            CAPTION_MAX_OUTPUT_TOKENS,
            caption_thinking_level,
        ),
        capability=ProviderCapability.VISION,
        model_slot=ModelSlot.BACKGROUND,
    )
    try:
        response = await gateway._generate_content(
            request,
            task_type="image_caption",
            priority=BudgetPriority.BACKGROUND,
        )
        return gateway._extract_text(response)
    except TokenBudgetExceeded as exc:
        gateway.last_budget_decision = exc.decision
        logger.info(
            "后台图片描述触发 Token 预算门禁（reason=%s, local_date=%s, remaining=%d）",
            exc.reason,
            exc.decision.local_date,
            exc.decision.remaining_tokens,
        )
        return ""
    except Exception as exc:
        ev = gateway._report_error(
            operation="后台图片描述",
            model=gateway._resolve_reported_model(exc, slot=ModelSlot.BACKGROUND),
            exc=exc,
            session_id=session_id,
            capability=ProviderCapability.VISION.value,
        )
        logger.warning("后台图片描述生成失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
        return ""
