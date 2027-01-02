"""LLM 领域任务共享协议与 DTO（无循环依赖，供 `core/llm_tasks/*` 与 `ModelGateway` 共用）。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Protocol

from core.config import Settings
from core.llm_context import DEFAULT_EMBED_DIM
from core.llm_error_reporter import LLMErrorEvent
from core.llm_providers import (
    EmbeddingResponse,
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderRouter,
)
from core.pacing import PreparedImage
from core.prompt_templates import PromptTemplateManager
from core.token_budget import BudgetDecision, BudgetPriority, BudgetUsage

ACTIVE_CHAT_ROUTE_STATS: ContextVar[dict[str, Any] | None] = ContextVar(
    "muai_active_chat_route_stats", default=None
)


@dataclass
class ToolCallRequest:
    name: str
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class ChatReplyResult:
    text: str
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    thinking_level: str = ""
    latency_sec: float = 0.0
    thinking_tokens: int | None = None
    budget_blocked_reason: str = ""
    failed: bool = False
    error_fallback_text: str = ""
    provider_slot: str = ""
    route_name: str = ""
    fallback_used: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    structured_failure: str = ""


ToolExecutor = Callable[[ToolCallRequest], Awaitable[dict[str, Any] | None]]


class LLMTaskGateway(Protocol):
    """领域任务模块依赖的最小 `ModelGateway` 结构协议。"""

    settings: Settings
    router: ProviderRouter
    last_budget_decision: BudgetDecision | None

    def _templates(self) -> PromptTemplateManager: ...

    def _resolve_primary_model(self, slot: ModelSlot, *, explicit_model: str = "") -> str: ...

    def _resolve_reported_model(
        self,
        exc: BaseException,
        *,
        slot: ModelSlot,
        explicit_model: str = "",
    ) -> str: ...

    def _report_error(
        self,
        *,
        operation: str,
        model: str,
        exc: BaseException,
        session_id: str = "",
        provider: str = "",
        capability: str = "",
    ) -> LLMErrorEvent: ...

    def _resolve_chat_priority(
        self,
        *,
        is_private: bool,
        current_sender_is_owner: bool,
        budget_priority: BudgetPriority | None = None,
    ) -> BudgetPriority: ...

    def _apply_thinking_token_floor(self, max_tokens: int, thinking_level: str) -> int: ...

    def _extract_text(self, response: Any) -> str: ...

    def _extract_function_calls(self, response: Any) -> list[ToolCallRequest]: ...

    def _extract_budget_usage(self, response: Any) -> BudgetUsage: ...

    async def _generate_content(
        self,
        request: LLMRequest | None = None,
        *,
        task_type: str,
        priority: BudgetPriority = BudgetPriority.BACKGROUND,
        max_output_tokens: int | None = None,
        model: str = "",
        contents: Any = None,
        config: Any = None,
        timeout_override: float | None = None,
    ) -> LLMResponse: ...

    async def _embed_content(
        self,
        texts: Sequence[str],
        *,
        model: str = "",
        output_dim: int = DEFAULT_EMBED_DIM,
        task_type: str = "RETRIEVAL_DOCUMENT",
        model_slot: ModelSlot = ModelSlot.EMBEDDING,
        priority: BudgetPriority = BudgetPriority.BACKGROUND,
    ) -> EmbeddingResponse: ...

    async def generate_structured_json(
        self,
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
    ) -> Any: ...
