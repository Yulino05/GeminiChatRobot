"""通用后台原生 Structured Outputs 任务执行与截断校验。"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

from core.llm_providers import (
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderCapability,
    ProviderMessage,
    ProviderPart,
)
from core.llm_tasks.protocol import LLMTaskGateway
from core.pacing import PreparedImage
from core.token_budget import BudgetPriority, TokenBudgetExceeded

logger = logging.getLogger(__name__)


def task_type_for_operation(operation: str) -> str:
    """将中文后台任务描述映射为预算与账本使用的 `task_type` 枚举名。"""
    text = str(operation or "")
    if "视频" in text:
        return "video_summary"
    if "主人" in text or "记忆" in text:
        return "owner_memory"
    if "群友" in text or "档案" in text:
        return "profile_growth"
    if "兴趣" in text:
        return "interest"
    if "反思" in text or "漂移" in text:
        return "reflection"
    if "总结" in text:
        return "summary"
    return "summary"


def model_slot_for_operation(operation: str) -> ModelSlot:
    """将中文后台任务描述映射为模型槽位 `ModelSlot`。"""
    text = str(operation or "")
    if "反思" in text or "漂移" in text:
        return ModelSlot.REFLECTION
    if "总结" in text and "视频" not in text:
        return ModelSlot.SUMMARY
    return ModelSlot.BACKGROUND


def ensure_structured_response_completed(response: Any) -> None:
    """在本地 JSON 解析前拒绝因 MAX_TOKENS / LENGTH 截断的结构化响应。"""
    if isinstance(response, LLMResponse):
        reason_name = response.finish_reason.upper()
        if reason_name.endswith("MAX_TOKENS") or reason_name == "LENGTH":
            raise ValueError("结构化输出因 MAX_TOKENS 截断")
        return
    for candidate in getattr(response, "candidates", None) or []:
        reason = getattr(candidate, "finish_reason", None)
        if reason is None:
            reason = getattr(candidate, "finishReason", None)
        reason_name = str(getattr(reason, "name", reason) or "").upper()
        if reason_name.endswith("MAX_TOKENS"):
            raise ValueError("结构化输出因 MAX_TOKENS 截断")


async def generate_structured_json(
    gateway: LLMTaskGateway,
    *,
    prompt: str,
    response_schema: dict[str, Any],
    operation: str = "后台结构化任务",
    temperature: float | None = None,
    max_output_tokens: int = 800,
    thinking_level: str | None = None,
    model_override: str | None = None,
    images: Sequence[PreparedImage] = (),
    session_id: str = "",
    budget_priority: BudgetPriority = BudgetPriority.BACKGROUND,
    raise_on_budget_exceeded: bool = False,
) -> Any:
    """通用后台原生 Structured Outputs 调用（按槽位解析模型，支持多模态图片与故障切换）。"""
    slot = model_slot_for_operation(operation)
    raw_override = (model_override or "").strip()
    gemini_slot_defaults = {
        gateway.settings.gemini_model,
        gateway.settings.bg_model,
        gateway.settings.reflection_model,
        gateway.settings.summary_model,
    }
    if raw_override and (
        gateway.router.primary_name == "gemini" or raw_override not in gemini_slot_defaults
    ):
        explicit_model = raw_override
    else:
        explicit_model = ""
    temp = gateway.settings.gemini_bg_temperature if temperature is None else float(temperature)
    effective_level = (
        (thinking_level or "").strip().lower()
        or getattr(gateway.settings, "gemini_bg_thinking_level", "medium")
        or "medium"
    )
    parts: list[ProviderPart] = [ProviderPart(kind="text", text=prompt)]
    for img in images:
        parts.append(ProviderPart(kind="image", data=img.data, mime_type=img.mime_type))

    request = LLMRequest(
        model=explicit_model,
        messages=(ProviderMessage(role="user", parts=tuple(parts)),),
        temperature=temp,
        thinking_level=effective_level,
        max_output_tokens=gateway._apply_thinking_token_floor(max_output_tokens, effective_level),
        response_schema=response_schema,
        capability=ProviderCapability.BACKGROUND_STRUCTURED,
        model_slot=slot,
    )

    call_priority = BudgetPriority(budget_priority)
    try:
        response = await gateway._generate_content(
            request,
            task_type=task_type_for_operation(operation),
            priority=call_priority,
        )
        ensure_structured_response_completed(response)
        if response.raw_json is not None:
            return response.raw_json
        raw = gateway._extract_text(response)
        if not raw:
            raise ValueError("结构化输出为空")
        return json.loads(raw)
    except TokenBudgetExceeded as exc:
        gateway.last_budget_decision = exc.decision
        logger.info(
            "后台结构化任务触发 Token 预算门禁（reason=%s, priority=%s, local_date=%s, remaining=%d）",
            exc.reason,
            call_priority.value,
            exc.decision.local_date,
            exc.decision.remaining_tokens,
        )
        if raise_on_budget_exceeded:
            raise
        return None
    except Exception as exc:
        ev = gateway._report_error(
            operation=operation,
            model=gateway._resolve_reported_model(
                exc,
                slot=slot,
                explicit_model=explicit_model,
            ),
            exc=exc,
            session_id=session_id,
            capability=ProviderCapability.BACKGROUND_STRUCTURED.value,
        )
        logger.warning("%s失败 [%s] %s: %s", operation, ev.error_id, ev.category, ev.summary)
        return None
