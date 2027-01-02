"""文本语义向量化领域任务（供知识库 RAG 检索使用）。"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from core.llm_context import DEFAULT_EMBED_DIM
from core.llm_providers import ModelSlot, ProviderCapability
from core.llm_tasks.protocol import LLMTaskGateway
from core.token_budget import BudgetPriority, TokenBudgetExceeded

logger = logging.getLogger(__name__)


async def embed_texts(
    gateway: LLMTaskGateway,
    texts: Sequence[str],
    *,
    task_type: str = "RETRIEVAL_DOCUMENT",
    output_dim: int = DEFAULT_EMBED_DIM,
) -> list[list[float]] | None:
    """批量生成文本语义向量，供知识库技能 RAG 检索使用。"""
    if not texts:
        return []
    try:
        resp = await gateway._embed_content(
            list(texts),
            model="",
            output_dim=output_dim,
            task_type=task_type,
            model_slot=ModelSlot.EMBEDDING,
            priority=BudgetPriority.BACKGROUND,
        )
        vectors = [list(vector) for vector in resp.vectors]
        return vectors if len(vectors) == len(texts) else None
    except TokenBudgetExceeded as exc:
        gateway.last_budget_decision = exc.decision
        logger.info(
            "知识库向量化触发 Token 预算门禁（reason=%s, local_date=%s, remaining=%d）",
            exc.reason,
            exc.decision.local_date,
            exc.decision.remaining_tokens,
        )
        return None
    except Exception as exc:
        ev = gateway._report_error(
            operation="知识库向量化(Embedding)",
            model=gateway._resolve_reported_model(exc, slot=ModelSlot.EMBEDDING),
            exc=exc,
            capability=ProviderCapability.EMBEDDING.value,
        )
        logger.warning(
            "调用 LLM Embedding 失败，回退关键词检索 [%s] %s: %s",
            ev.error_id,
            ev.category,
            ev.summary,
        )
        return None
