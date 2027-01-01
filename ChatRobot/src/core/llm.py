"""供应商无关的多模态对话、图片/表情包理解、结构化档案提炼与聊天总结统一门面。

所有模型调用统一经由 `ProviderRouter` 执行中性协议请求；本模块不导入任何具体厂商
SDK，也不包含厂商类型分支。所有人设语气词、任务提示词与兜底台词均由 `prompts/` 热加载。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from core.config import Settings
from core.llm_context import CAPTION_MAX_OUTPUT_TOKENS as _CAPTION_MAX_OUTPUT_TOKENS
from core.llm_context import DEFAULT_EMBED_DIM as _DEFAULT_EMBED_DIM
from core.llm_context import (
    MAX_TOOL_ROUNDS,
    apply_thinking_token_floor,
    build_chat_prompt,
    build_thinking_config,
    extract_text,
    format_history,
    format_profiles,
    format_relations,
)
from core.llm_context import ONLINE_SEARCH_MAX_OUTPUT_TOKENS as _ONLINE_SEARCH_MAX_OUTPUT_TOKENS
from core.llm_context import (
    OWNER_MEM_EXTRACT_MAX_OUTPUT_TOKENS as _OWNER_MEM_EXTRACT_MAX_OUTPUT_TOKENS,
)
from core.llm_context import PROFILE_EXTRACT_MAX_OUTPUT_TOKENS as _PROFILE_EXTRACT_MAX_OUTPUT_TOKENS
from core.llm_context import SUMMARY_MAX_OUTPUT_TOKENS as _SUMMARY_MAX_OUTPUT_TOKENS
from core.llm_context import TEMP_ONLINE_LOOKUP as _TEMP_ONLINE_LOOKUP
from core.llm_context import TEMP_STRUCTURED as _TEMP_STRUCTURED
from core.llm_context import TEMP_SUMMARY as _TEMP_SUMMARY
from core.llm_context import extract_function_calls as _extract_function_call_data
from core.llm_error_reporter import LLMErrorEvent, LLMErrorReporter
from core.llm_providers import (
    EmbeddingResponse,
    LLMProvider,
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderAttempt,
    ProviderCapability,
    ProviderError,
    ProviderMessage,
    ProviderPart,
    ProviderRouter,
    RoutedProviderError,
    ToolCall,
    ToolDefinition,
    create_llm_router,
    normalize_model_slot,
)
from core.memory import (
    OwnerMemory,
    StoredMessage,
    TokenBudgetRepository,
    UserProfile,
    UserRelation,
)
from core.pacing import PreparedImage, format_current_time
from core.prompt_templates import DEFAULT_LLM_TEMPLATES, PromptTemplateManager
from core.token_budget import (
    BudgetDecision,
    BudgetPriority,
    BudgetUsage,
    TokenBudget,
    TokenBudgetExceeded,
)
from core.token_ledger import TokenLedger, TokenUsageRecord

logger = logging.getLogger(__name__)


PROFILE_RELATIONS_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "profiles": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "user_id": {"type": "STRING"},
                    "traits": {"type": "STRING"},
                },
                "required": ["user_id", "traits"],
            },
        },
        "relations": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "user_a": {"type": "STRING"},
                    "user_b": {"type": "STRING"},
                    "relation": {"type": "STRING"},
                },
                "required": ["user_a", "user_b", "relation"],
            },
        },
    },
    "required": ["profiles", "relations"],
}

OWNER_MEMORIES_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "memories": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "category": {"type": "STRING"},
                    "content": {"type": "STRING"},
                    "share_in_group": {"type": "BOOLEAN"},
                    "event_mmdd": {"type": "STRING", "nullable": True},
                    "ttl_days": {"type": "INTEGER", "nullable": True},
                },
                "required": [
                    "category",
                    "content",
                    "share_in_group",
                    "event_mmdd",
                    "ttl_days",
                ],
            },
        },
    },
    "required": ["memories"],
}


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


ToolExecutor = Callable[[ToolCallRequest], Awaitable[dict[str, Any] | None]]


def _coerce_contents_to_messages(contents: Any) -> tuple[ProviderMessage, ...]:
    """将文本或中性消息序列归一化为 `tuple[ProviderMessage, ...]`。"""
    if isinstance(contents, ProviderMessage):
        return (contents,)
    if isinstance(contents, str):
        return (ProviderMessage(role="user", parts=(ProviderPart(kind="text", text=contents),)),)
    if isinstance(contents, Sequence) and not isinstance(contents, (bytes, bytearray)):
        messages: list[ProviderMessage] = []
        loose_parts: list[ProviderPart] = []
        for item in contents:
            if isinstance(item, ProviderMessage):
                if loose_parts:
                    messages.append(ProviderMessage(role="user", parts=tuple(loose_parts)))
                    loose_parts.clear()
                messages.append(item)
            elif isinstance(item, ProviderPart):
                loose_parts.append(item)
            elif isinstance(item, str):
                loose_parts.append(ProviderPart(kind="text", text=item))
            elif isinstance(item, Mapping):
                role = str(item.get("role", "user") or "user")
                raw_parts = item.get("parts", ()) or ()
                parts: list[ProviderPart] = []
                for part in raw_parts:
                    if isinstance(part, ProviderPart):
                        parts.append(part)
                    elif isinstance(part, Mapping) and "text" in part:
                        parts.append(ProviderPart(kind="text", text=str(part.get("text", ""))))
                    elif isinstance(part, str):
                        parts.append(ProviderPart(kind="text", text=part))
                messages.append(ProviderMessage(role=role, parts=tuple(parts)))
            else:
                loose_parts.append(ProviderPart(kind="text", text=str(item)))
        if loose_parts:
            messages.append(ProviderMessage(role="user", parts=tuple(loose_parts)))
        if messages:
            return tuple(messages)
    return (
        ProviderMessage(
            role="user",
            parts=(ProviderPart(kind="text", text="" if contents is None else str(contents)),),
        ),
    )


class GeminiLLM:
    def __init__(
        self,
        settings: Settings,
        error_reporter: LLMErrorReporter | None = None,
        token_ledger: TokenLedger | None = None,
        *,
        token_budget: TokenBudget | None = None,
        budget_store: TokenBudgetRepository | None = None,
        router: ProviderRouter | None = None,
    ) -> None:
        self.settings = settings
        self.templates = PromptTemplateManager(
            settings.llm_prompts_path,
            defaults=DEFAULT_LLM_TEMPLATES,
        )
        self.error_reporter = error_reporter or LLMErrorReporter(
            logs_dir=settings.logs_dir,
            get_api_key=lambda: self.settings.gemini_api_key,
            get_extra_secrets=lambda: (self.settings.openai_compat_api_key,),
            is_notify_enabled=lambda: self.settings.llm_error_notify_owner,
            get_notify_cooldown=lambda: self.settings.llm_error_notify_cooldown_seconds,
        )
        self._token_ledger_managed = token_ledger is None
        self.token_ledger = token_ledger or TokenLedger(
            logs_dir=settings.logs_dir,
            enabled=bool(getattr(settings, "enable_token_ledger", False)),
        )
        if token_budget is not None:
            self.token_budget = token_budget
        elif budget_store is not None:
            self.token_budget = TokenBudget(budget_store, settings)
            self.token_budget.recover_stale_claims()
        else:
            self.token_budget = TokenBudget(None, settings)
        self.last_budget_decision: BudgetDecision | None = None
        self.router: ProviderRouter = router or create_llm_router(
            settings,
            client_getter=lambda: self._get_client(),
        )
        self._closed = False

    @property
    def provider(self) -> LLMProvider:
        """当前主 Provider（透传 `router.primary`，兼容测试替换与检查）。"""
        return self.router.primary

    @provider.setter
    def provider(self, value: LLMProvider) -> None:
        self.router.primary = value

    def _resolve_primary_model(self, slot: ModelSlot, *, explicit_model: str = "") -> str:
        cleaned = (explicit_model or "").strip()
        if cleaned:
            return cleaned
        resolver = getattr(self.router.primary, "resolve_model", None)
        if callable(resolver):
            try:
                resolved = str(resolver(slot, explicit_model="") or "").strip()
                if resolved:
                    return resolved
            except Exception:
                pass
        if slot is ModelSlot.EMBEDDING:
            return self.settings.gemini_embedding_model
        if slot is ModelSlot.SUMMARY:
            return self.settings.summary_model
        if slot is ModelSlot.REFLECTION:
            return self.settings.reflection_model
        if slot is ModelSlot.BACKGROUND:
            return self.settings.bg_model
        return self.settings.gemini_model

    def _resolve_reported_model(
        self,
        exc: BaseException,
        *,
        slot: ModelSlot,
        explicit_model: str = "",
    ) -> str:
        if isinstance(exc, RoutedProviderError):
            models = [a.model for a in exc.attempts if a.model]
            unique_models: list[str] = []
            for item in models:
                if item not in unique_models:
                    unique_models.append(item)
            if unique_models:
                return "+".join(unique_models)
        exc_model = str(getattr(exc, "model", "") or "").strip()
        if exc_model:
            return exc_model
        return self._resolve_primary_model(slot, explicit_model=explicit_model)

    def _report_error(
        self,
        *,
        operation: str,
        model: str,
        exc: BaseException,
        session_id: str = "",
        provider: str = "",
        capability: str = "",
    ) -> LLMErrorEvent:
        return self.error_reporter.report_error(
            operation=operation,
            model=model,
            exc=exc,
            session_id=session_id,
            provider=provider,
            capability=capability,
        )

    @staticmethod
    def _usage_value(usage: Any, *names: str) -> int:
        if usage is None:
            return 0
        for name in names:
            value = usage.get(name) if isinstance(usage, Mapping) else getattr(usage, name, None)
            if value is None or isinstance(value, bool):
                continue
            try:
                return max(0, int(value))
            except (TypeError, ValueError):
                continue
        return 0

    @staticmethod
    def _optional_non_negative_int(usage: Any, *names: str) -> int | None:
        if usage is None:
            return None
        for name in names:
            value = usage.get(name) if isinstance(usage, Mapping) else getattr(usage, name, None)
            if value is None or isinstance(value, bool):
                continue
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                continue
            if parsed < 0:
                continue
            return parsed
        return None

    @classmethod
    def _extract_budget_usage(cls, response: Any) -> BudgetUsage:
        """将中性响应归一化为供应商无关的 `BudgetUsage` DTO。"""
        if response is None:
            return BudgetUsage(usage_missing=True)
        if isinstance(response, (LLMResponse, EmbeddingResponse)):
            raw_usage: Any = response.usage
        else:
            raw_usage = getattr(response, "usage_metadata", None)
            if raw_usage is None:
                raw_usage = getattr(response, "usage", None)
        if raw_usage is None:
            return BudgetUsage(usage_missing=True)

        raw_in = cls._optional_non_negative_int(
            raw_usage,
            "prompt_token_count",
            "input_token_count",
            "prompt_tokens",
            "input_tokens",
        )
        raw_out = cls._optional_non_negative_int(
            raw_usage,
            "candidates_token_count",
            "output_token_count",
            "completion_tokens",
            "output_tokens",
        )
        raw_cached = cls._optional_non_negative_int(
            raw_usage,
            "cached_content_token_count",
            "cachedContentTokenCount",
            "cached_tokens",
        )
        cached_tokens = raw_cached or 0
        if raw_in is None and raw_out is None:
            return BudgetUsage(
                input_tokens=0,
                output_tokens=0,
                cached_tokens=cached_tokens,
                usage_missing=True,
            )
        input_tokens = raw_in or 0
        output_tokens = raw_out or 0
        if input_tokens == 0 and output_tokens == 0:
            return BudgetUsage(
                input_tokens=0,
                output_tokens=0,
                cached_tokens=cached_tokens,
                usage_missing=True,
            )
        return BudgetUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            usage_missing=False,
        )

    @staticmethod
    def _resolve_chat_priority(
        *,
        is_private: bool,
        current_sender_is_owner: bool,
        budget_priority: BudgetPriority | None = None,
    ) -> BudgetPriority:
        if budget_priority is not None:
            return BudgetPriority(budget_priority)
        if is_private and current_sender_is_owner:
            return BudgetPriority.OWNER_DM
        return BudgetPriority.GROUP

    @staticmethod
    def _task_type_for_operation(operation: str) -> str:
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

    @staticmethod
    def _model_slot_for_operation(operation: str) -> ModelSlot:
        text = str(operation or "")
        if "反思" in text or "漂移" in text:
            return ModelSlot.REFLECTION
        if "总结" in text and "视频" not in text:
            return ModelSlot.SUMMARY
        return ModelSlot.BACKGROUND

    @staticmethod
    def _model_slot_for_task_type(task_type: str) -> ModelSlot:
        normalized = str(task_type or "").strip().lower()
        if normalized == "chat":
            return ModelSlot.CHAT
        if normalized == "summary":
            return ModelSlot.SUMMARY
        if normalized == "reflection":
            return ModelSlot.REFLECTION
        if normalized in {"embed", "embedding"}:
            return ModelSlot.EMBEDDING
        return ModelSlot.BACKGROUND

    def _resolve_request_timeout(
        self,
        *,
        task_type: str,
        slot: ModelSlot | str = ModelSlot.CHAT,
        capability: ProviderCapability | None = None,
    ) -> float:
        """按任务与槽位解析请求级超时上限（主对话默认 60.0s，后台/摘要/反思/识图/向量默认 90.0s）。"""
        normalized_task = str(task_type or "").strip().lower()
        normalized_slot = normalize_model_slot(slot)
        is_chat = (
            normalized_task == "chat"
            and normalized_slot is ModelSlot.CHAT
            and capability
            not in {
                ProviderCapability.BACKGROUND_STRUCTURED,
                ProviderCapability.VISION,
                ProviderCapability.EMBEDDING,
            }
        )
        attr_name = "llm_chat_timeout_seconds" if is_chat else "llm_bg_timeout_seconds"
        default_val = 60.0 if is_chat else 90.0
        raw = getattr(self.settings, attr_name, None)
        if raw is None or isinstance(raw, bool):
            return default_val
        try:
            parsed = float(raw)
        except (TypeError, ValueError):
            return default_val
        if not math.isfinite(parsed) or parsed <= 0.0:
            return default_val
        return parsed

    def _resolve_outer_route_timeout(self, per_attempt_timeout: float) -> float:
        """为整次路由调用计算外层硬上限，不抢占单次 Provider 超时并为备用通道留出完整窗口。"""
        attempt_slots = 2 if self.router.fallback is not None else 1
        headroom = min(1.0, max(0.05, per_attempt_timeout * 0.1))
        return per_attempt_timeout * attempt_slots + headroom

    def _sync_token_ledger_enabled(self) -> None:
        if self._token_ledger_managed:
            self.token_ledger.enabled = bool(getattr(self.settings, "enable_token_ledger", False))

    def _record_attempts(
        self,
        *,
        attempts: Sequence[ProviderAttempt],
        task_type: str,
        fallback_model: str = "",
        fallback_error_category: str = "",
        fallback_latency_sec: float = 0.0,
    ) -> None:
        """将单次逻辑请求的全部真实 Provider 尝试逐条写入 TokenLedger。"""
        self._sync_token_ledger_enabled()
        now_ts = int(time.time())
        if not attempts:
            self.token_ledger.record(
                TokenUsageRecord(
                    ts=now_ts,
                    provider=self.router.primary_name,
                    task_type=task_type,
                    model=fallback_model,
                    input_tokens=0,
                    cached_tokens=0,
                    output_tokens=0,
                    latency_ms=max(0, int(round(fallback_latency_sec * 1000))),
                    ok=False,
                    error_category=fallback_error_category or "provider_error",
                )
            )
            return

        for attempt in attempts:
            usage = attempt.usage if attempt.succeeded else {}
            self.token_ledger.record(
                TokenUsageRecord(
                    ts=now_ts,
                    provider=attempt.provider or self.router.primary_name,
                    task_type=task_type,
                    model=attempt.model or fallback_model,
                    input_tokens=self._usage_value(
                        usage, "prompt_token_count", "input_token_count"
                    ),
                    cached_tokens=self._usage_value(
                        usage, "cached_content_token_count", "cachedContentTokenCount"
                    ),
                    output_tokens=self._usage_value(
                        usage, "candidates_token_count", "output_token_count"
                    ),
                    latency_ms=max(0, int(attempt.latency_ms)),
                    ok=attempt.succeeded,
                    error_category=""
                    if attempt.succeeded
                    else (attempt.error_category or fallback_error_category or "provider_error"),
                )
            )

    def _build_request_from_legacy_args(
        self,
        *,
        model: str,
        contents: Any,
        config: Any,
        task_type: str,
        max_output_tokens: int | None,
    ) -> LLMRequest:
        slot = self._model_slot_for_task_type(task_type)
        messages = _coerce_contents_to_messages(contents)
        temperature = (
            float(getattr(config, "temperature", 0.0) or 0.0) if config is not None else 0.0
        )
        cfg_max_tokens = getattr(config, "max_output_tokens", None) if config is not None else None
        effective_max_tokens = (
            max_output_tokens if max_output_tokens is not None else cfg_max_tokens
        )
        system_instruction = (
            str(getattr(config, "system_instruction", "") or "") if config is not None else ""
        )
        raw_schema = getattr(config, "response_schema", None) if config is not None else None
        response_schema = dict(raw_schema) if isinstance(raw_schema, Mapping) else None
        return LLMRequest(
            model=model,
            messages=messages,
            temperature=temperature,
            max_output_tokens=effective_max_tokens,
            response_schema=response_schema,
            system_instruction=system_instruction,
            model_slot=slot,
        )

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
    ) -> LLMResponse:
        """经 ProviderRouter 执行一次逻辑生成请求，严格保证单 claim 预占/单次结算/全败释放。"""
        effective_request = (
            request
            if request is not None
            else self._build_request_from_legacy_args(
                model=model,
                contents=contents,
                config=config,
                task_type=task_type,
                max_output_tokens=max_output_tokens,
            )
        )
        effective_max_output = (
            max_output_tokens
            if max_output_tokens is not None
            else effective_request.max_output_tokens
        )
        budget_request = self.token_budget.build_request(
            task_type=task_type,
            priority=priority,
            max_output_tokens=effective_max_output,
        )
        decision = self.token_budget.reserve(budget_request)
        self.last_budget_decision = decision
        if not decision.allowed:
            raise TokenBudgetExceeded(decision)

        resolved_timeout = self._resolve_request_timeout(
            task_type=task_type,
            slot=effective_request.model_slot,
            capability=effective_request.effective_capability(),
        )
        if (
            timeout_override is not None
            and not isinstance(timeout_override, bool)
            and math.isfinite(float(timeout_override))
            and float(timeout_override) > 0.0
        ):
            timeout_seconds = float(timeout_override)
            outer_timeout = timeout_seconds
        else:
            timeout_seconds = resolved_timeout
            outer_timeout = self._resolve_outer_route_timeout(timeout_seconds)
        started = time.monotonic()
        claim_settled = False
        try:
            try:
                routed = await asyncio.wait_for(
                    self.router.route_generate(effective_request),
                    timeout=outer_timeout,
                )
            except TimeoutError as exc:
                timeout_err = ProviderError(
                    "timeout",
                    f"LLM 请求超时（>{timeout_seconds:.1f}s）",
                    capability=effective_request.effective_capability(),
                    provider=self.router.primary_name,
                    model=effective_request.model
                    or self._resolve_primary_model(
                        normalize_model_slot(effective_request.model_slot)
                    ),
                )
                self._record_attempts(
                    attempts=(),
                    task_type=task_type,
                    fallback_model=timeout_err.model,
                    fallback_error_category=timeout_err.category,
                    fallback_latency_sec=max(0.0, time.monotonic() - started),
                )
                raise timeout_err from exc
            except RoutedProviderError as exc:
                self._record_attempts(
                    attempts=exc.attempts,
                    task_type=task_type,
                    fallback_model=effective_request.model,
                    fallback_error_category=exc.category,
                    fallback_latency_sec=max(0.0, time.monotonic() - started),
                )
                raise
            except Exception as exc:
                self._record_attempts(
                    attempts=(),
                    task_type=task_type,
                    fallback_model=effective_request.model,
                    fallback_error_category=str(getattr(exc, "category", "") or type(exc).__name__),
                    fallback_latency_sec=max(0.0, time.monotonic() - started),
                )
                raise

            self._record_attempts(
                attempts=routed.attempts,
                task_type=task_type,
                fallback_model=routed.response.model or effective_request.model,
            )
            budget_usage = self._extract_budget_usage(routed.response)
            self.token_budget.settle(
                decision.claim_id,
                budget_usage,
                reserved_tokens=decision.reserved_tokens,
            )
            claim_settled = True
        finally:
            if not claim_settled:
                self.token_budget.release(decision.claim_id)

        if routed.used_fallback:
            logger.info(
                "LLM 能力 %s 主通道失败后已由备用通道 %s(%s) 接管成功（已抑制主人私聊告警）",
                routed.capability,
                routed.response.provider,
                routed.response.model,
            )
        return routed.response

    async def _embed_content(
        self,
        texts: Sequence[str],
        *,
        model: str = "",
        output_dim: int = _DEFAULT_EMBED_DIM,
        task_type: str = "RETRIEVAL_DOCUMENT",
        model_slot: ModelSlot = ModelSlot.EMBEDDING,
        priority: BudgetPriority = BudgetPriority.BACKGROUND,
    ) -> EmbeddingResponse:
        """经 ProviderRouter 执行一次逻辑向量化请求，严格保证单 claim 预占/单次结算/全败释放。"""
        budget_request = self.token_budget.build_request(
            task_type="embed",
            priority=priority,
            max_output_tokens=0,
        )
        decision = self.token_budget.reserve(budget_request)
        self.last_budget_decision = decision
        if not decision.allowed:
            raise TokenBudgetExceeded(decision)

        timeout_seconds = self._resolve_request_timeout(
            task_type="embed",
            slot=model_slot,
            capability=ProviderCapability.EMBEDDING,
        )
        outer_timeout = self._resolve_outer_route_timeout(timeout_seconds)
        started = time.monotonic()
        claim_settled = False
        try:
            try:
                routed = await asyncio.wait_for(
                    self.router.route_embed(
                        texts,
                        model=model,
                        output_dim=output_dim,
                        task_type=task_type,
                        model_slot=model_slot,
                    ),
                    timeout=outer_timeout,
                )
            except TimeoutError as exc:
                timeout_err = ProviderError(
                    "timeout",
                    f"LLM 向量请求超时（>{timeout_seconds:.1f}s）",
                    capability=ProviderCapability.EMBEDDING,
                    provider=self.router.primary_name,
                    model=model or self._resolve_primary_model(model_slot),
                )
                self._record_attempts(
                    attempts=(),
                    task_type="interest",
                    fallback_model=timeout_err.model,
                    fallback_error_category=timeout_err.category,
                    fallback_latency_sec=max(0.0, time.monotonic() - started),
                )
                raise timeout_err from exc
            except RoutedProviderError as exc:
                self._record_attempts(
                    attempts=exc.attempts,
                    task_type="interest",
                    fallback_model=model,
                    fallback_error_category=exc.category,
                    fallback_latency_sec=max(0.0, time.monotonic() - started),
                )
                raise
            except Exception as exc:
                self._record_attempts(
                    attempts=(),
                    task_type="interest",
                    fallback_model=model,
                    fallback_error_category=str(getattr(exc, "category", "") or type(exc).__name__),
                    fallback_latency_sec=max(0.0, time.monotonic() - started),
                )
                raise

            self._record_attempts(
                attempts=routed.attempts,
                task_type="interest",
                fallback_model=routed.response.model or model,
            )
            budget_usage = self._extract_budget_usage(routed.response)
            self.token_budget.settle(
                decision.claim_id,
                budget_usage,
                reserved_tokens=decision.reserved_tokens,
            )
            claim_settled = True
        finally:
            if not claim_settled:
                self.token_budget.release(decision.claim_id)

        if routed.used_fallback:
            logger.info(
                "LLM 能力 embedding 主通道失败后已由备用通道 %s(%s) 接管成功（已抑制主人私聊告警）",
                routed.response.provider,
                routed.response.model,
            )
        return routed.response

    def _templates(self) -> PromptTemplateManager:
        if self.templates.file_path != self.settings.llm_prompts_path:
            self.templates = PromptTemplateManager(
                self.settings.llm_prompts_path,
                defaults=DEFAULT_LLM_TEMPLATES,
            )
        return self.templates

    def _get_client(self) -> Any:
        """非 SDK 委托钩子：默认转交 GeminiProvider 创建客户端，供既有单测安全 monkeypatch。"""
        for candidate in (self.router.primary, self.router.fallback):
            if candidate is None:
                continue
            default_getter = getattr(candidate, "get_default_client", None)
            if callable(default_getter):
                return default_getter()
        raise RuntimeError("当前未启用 GeminiProvider，无法获取默认 Gemini 客户端。")

    async def aclose(self) -> None:
        """幂等释放主备全部 Provider 的 HTTP 或 SDK 资源。"""
        if self._closed:
            return
        self._closed = True
        await self.router.aclose()

    @staticmethod
    def _build_thinking_config(thinking_level: str) -> Any:
        return build_thinking_config(thinking_level)

    @staticmethod
    def _apply_thinking_token_floor(max_tokens: int, thinking_level: str) -> int:
        return apply_thinking_token_floor(max_tokens, thinking_level)

    @staticmethod
    def _extract_text(response: Any) -> str:
        if isinstance(response, LLMResponse):
            return response.text
        return extract_text(response)

    @staticmethod
    def _ensure_structured_response_completed(response: Any) -> None:
        """Reject truncated structured output before attempting local JSON parsing."""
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

    @staticmethod
    def _extract_function_calls(response: Any) -> list[ToolCallRequest]:
        if isinstance(response, LLMResponse):
            return [
                ToolCallRequest(name=call.name, args=dict(call.arguments))
                for call in response.tool_calls
            ]
        return [
            ToolCallRequest(name=name, args=args)
            for name, args in _extract_function_call_data(response)
        ]

    @staticmethod
    def _format_history(messages: Sequence[StoredMessage]) -> str:
        return format_history(messages)

    @staticmethod
    def _format_profiles(profiles: Sequence[UserProfile]) -> str:
        return format_profiles(profiles)

    @staticmethod
    def _format_relations(relations: Sequence[UserRelation]) -> str:
        return format_relations(relations)

    @staticmethod
    def _validate_profile_items(raw_items: list[Any]) -> list[dict[str, Any]]:
        validated: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, dict) or "user_id" not in item or "traits" not in item:
                raise ValueError("profiles 项缺少 user_id 或 traits")
            if not isinstance(item["user_id"], str) or not isinstance(item["traits"], str):
                raise ValueError("profiles 项字段类型错误")
            validated.append(dict(item))
        return validated

    @staticmethod
    def _validate_relation_items(raw_items: list[Any]) -> list[dict[str, Any]]:
        validated: list[dict[str, Any]] = []
        for item in raw_items:
            required = ("user_a", "user_b", "relation")
            if not isinstance(item, dict) or any(key not in item for key in required):
                raise ValueError("relations 项缺少 user_a、user_b 或 relation")
            if any(not isinstance(item[key], str) for key in required):
                raise ValueError("relations 项字段类型错误")
            validated.append(dict(item))
        return validated

    @staticmethod
    def _validate_memory_items(raw_items: list[Any]) -> list[dict[str, Any]]:
        validated: list[dict[str, Any]] = []
        required = ("category", "content", "share_in_group", "event_mmdd", "ttl_days")
        for item in raw_items:
            if not isinstance(item, dict) or any(key not in item for key in required):
                raise ValueError("memories 项缺少必填字段")
            if not isinstance(item["category"], str) or not isinstance(item["content"], str):
                raise ValueError("memories 项 category 或 content 类型错误")
            if not isinstance(item["share_in_group"], bool):
                raise ValueError("memories 项 share_in_group 类型错误")
            if item["event_mmdd"] is not None and not isinstance(item["event_mmdd"], str):
                raise ValueError("memories 项 event_mmdd 类型错误")
            if item["ttl_days"] is not None and (
                isinstance(item["ttl_days"], bool) or not isinstance(item["ttl_days"], int)
            ):
                raise ValueError("memories 项 ttl_days 类型错误")
            validated.append(dict(item))
        return validated

    async def chat_reply_with_tools(
        self,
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
        """结合上下文、身份卡片、成员档案、技能注入上下文与多模态图片生成回复。"""
        tpl = self._templates()
        prompt_data = build_chat_prompt(
            settings=self.settings,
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
        chat_thinking_level = prompt_data.thinking_level
        call_priority = self._resolve_chat_priority(
            is_private=is_private,
            current_sender_is_owner=current_sender_is_owner,
            budget_priority=budget_priority,
        )
        base_request = prompt_data.to_llm_request(
            model="",
            model_slot=ModelSlot.CHAT,
            capability=ProviderCapability.CHAT,
        )
        messages: list[ProviderMessage] = list(base_request.messages)

        t0 = time.monotonic()
        try:
            response = await self._generate_content(
                base_request,
                task_type="chat",
                priority=call_priority,
            )
            latency_sec = max(0.0, time.monotonic() - t0)
            raw_calls: list[ToolCall] = list(response.tool_calls)
            tool_calls = self._extract_function_calls(response)
            reply = self._extract_text(response)

            # 只有显式传入只读 executor 时才进入工具回合。动作类工具仍由
            # BotBrain 的确定性路径处理，避免副作用动作被重复执行。
            rounds = 0
            max_rounds = max(0, min(MAX_TOOL_ROUNDS, int(max_tool_rounds)))
            deferred_action_seen = False
            while tool_executor is not None and tool_calls and rounds < max_rounds:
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
                        logger.warning(
                            "Function Calling 工具 %s 失败，静默回退: %s", call.name, exc
                        )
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
                if deferred_action:
                    deferred_action_seen = True
                    break
                if failed_result or not round_results:
                    tool_calls = []
                    reply = reply or tpl.render(
                        "reply_empty_fallback", bot_name=self.settings.bot_name
                    )
                    break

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
                next_request = replace(base_request, messages=tuple(messages))
                response = await self._generate_content(
                    next_request,
                    task_type="chat",
                    priority=call_priority,
                )
                rounds += 1
                raw_calls = list(response.tool_calls)
                tool_calls = self._extract_function_calls(response)
                reply = self._extract_text(response)

            if (
                tool_executor is not None
                and tool_calls
                and not deferred_action_seen
                and rounds >= max_rounds
            ):
                logger.warning(
                    "Function Calling 达到 max_tool_rounds=%d，截断后续工具调用", max_rounds
                )
                tool_calls = []
                reply = reply or tpl.render("reply_empty_fallback", bot_name=self.settings.bot_name)

            thinking_tokens = response.thoughts_token_count
            if not reply and not tool_calls:
                return ChatReplyResult(
                    text=tpl.render("reply_empty_fallback", bot_name=self.settings.bot_name),
                    thinking_level=chat_thinking_level,
                    latency_sec=latency_sec,
                    thinking_tokens=thinking_tokens,
                )
            return ChatReplyResult(
                text=reply,
                tool_calls=tool_calls,
                thinking_level=chat_thinking_level,
                latency_sec=latency_sec,
                thinking_tokens=thinking_tokens,
            )
        except TokenBudgetExceeded as exc:
            self.last_budget_decision = exc.decision
            logger.info(
                "对话回复触发 Token 预算门禁（reason=%s, priority=%s, local_date=%s, remaining=%d）",
                exc.reason,
                call_priority.value,
                exc.decision.local_date,
                exc.decision.remaining_tokens,
            )
            return ChatReplyResult(
                text="",
                budget_blocked_reason=exc.reason,
            )
        except Exception as exc:
            notify_allowed = True
            if should_notify_error is not None:
                try:
                    notify_allowed = bool(should_notify_error())
                except Exception:
                    notify_allowed = False
            if notify_allowed:
                ev = self._report_error(
                    operation="对话回复",
                    model=self._resolve_reported_model(exc, slot=ModelSlot.CHAT),
                    exc=exc,
                    session_id=session_id,
                    capability=ProviderCapability.CHAT.value,
                )
                logger.error(
                    "调用 LLM 对话接口失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary
                )
            else:
                logger.info("对话回复失败但调用代次已过期，抑制告警上报: %s", type(exc).__name__)
            return ChatReplyResult(
                text="",
                thinking_level=chat_thinking_level,
                latency_sec=max(0.0, time.monotonic() - t0),
                failed=True,
                error_fallback_text=tpl.render(
                    "reply_error_fallback", bot_name=self.settings.bot_name
                ),
            )

    async def describe_images(
        self,
        images: Sequence[PreparedImage],
        *,
        session_id: str = "",
    ) -> str:
        """为聊天中的图片/表情包生成极简客观描述，存入 Memory.db 供后续总结使用。"""
        if not images:
            return ""
        tpl = self._templates()
        parts: list[ProviderPart] = [
            ProviderPart(kind="text", text=tpl.get("image_caption_prompt"))
        ]
        for img in images:
            parts.append(ProviderPart(kind="image", data=img.data, mime_type=img.mime_type))

        # 25 字内后台静默识图固定使用 minimal 思考档，砍掉多余思考 Token 并提速
        caption_thinking_level = "minimal"
        request = LLMRequest(
            model="",
            messages=(ProviderMessage(role="user", parts=tuple(parts)),),
            temperature=_TEMP_STRUCTURED,
            thinking_level=caption_thinking_level,
            max_output_tokens=self._apply_thinking_token_floor(
                _CAPTION_MAX_OUTPUT_TOKENS,
                caption_thinking_level,
            ),
            capability=ProviderCapability.VISION,
            model_slot=ModelSlot.BACKGROUND,
        )
        try:
            response = await self._generate_content(
                request,
                task_type="image_caption",
                priority=BudgetPriority.BACKGROUND,
            )
            return self._extract_text(response)
        except TokenBudgetExceeded as exc:
            self.last_budget_decision = exc.decision
            logger.info(
                "后台图片描述触发 Token 预算门禁（reason=%s, local_date=%s, remaining=%d）",
                exc.reason,
                exc.decision.local_date,
                exc.decision.remaining_tokens,
            )
            return ""
        except Exception as exc:
            ev = self._report_error(
                operation="后台图片描述",
                model=self._resolve_reported_model(exc, slot=ModelSlot.BACKGROUND),
                exc=exc,
                session_id=session_id,
                capability=ProviderCapability.VISION.value,
            )
            logger.warning("后台图片描述生成失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
            return ""

    async def summarize_chat(
        self,
        *,
        messages: Sequence[StoredMessage],
        scope_label: str,
        is_private: bool = False,
        session_id: str = "",
        current_sender_is_owner: bool = False,
        budget_priority: BudgetPriority | None = None,
    ) -> str:
        """分析并总结指定区间的群聊或私聊记录。"""
        tpl = self._templates()
        if not messages:
            return tpl.render(
                "summary_empty_reply",
                scope_label=scope_label,
                bot_name=self.settings.bot_name,
            )

        transcript = self._format_history(messages)
        chat_type = "一对一私聊" if is_private else "群聊"
        prompt = (
            f"当前时间：{format_current_time()}\n"
            f"以下是【{scope_label}】的{chat_type}记录（共 {len(messages)} 条）：\n\n"
            f"{transcript}\n\n"
            "请按要求生成聊天分析与总结："
        )

        call_priority = self._resolve_chat_priority(
            is_private=is_private,
            current_sender_is_owner=current_sender_is_owner,
            budget_priority=budget_priority,
        )
        bg_thinking_level = getattr(self.settings, "gemini_bg_thinking_level", "medium") or "medium"
        request = LLMRequest(
            model="",
            messages=(
                ProviderMessage(role="user", parts=(ProviderPart(kind="text", text=prompt),)),
            ),
            system_instruction=self.settings.summary_prompt,
            temperature=_TEMP_SUMMARY,
            thinking_level=bg_thinking_level,
            max_output_tokens=self._apply_thinking_token_floor(
                _SUMMARY_MAX_OUTPUT_TOKENS,
                bg_thinking_level,
            ),
            capability=ProviderCapability.CHAT,
            model_slot=ModelSlot.SUMMARY,
        )
        try:
            response = await self._generate_content(
                request,
                task_type="summary",
                priority=call_priority,
            )
            result = self._extract_text(response)
            return result or tpl.render("summary_fallback", bot_name=self.settings.bot_name)
        except TokenBudgetExceeded as exc:
            self.last_budget_decision = exc.decision
            logger.info(
                "聊天记录总结触发 Token 预算门禁（reason=%s, priority=%s, local_date=%s, remaining=%d）",
                exc.reason,
                call_priority.value,
                exc.decision.local_date,
                exc.decision.remaining_tokens,
            )
            return tpl.render("summary_fallback", bot_name=self.settings.bot_name)
        except Exception as exc:
            ev = self._report_error(
                operation="聊天记录总结",
                model=self._resolve_reported_model(exc, slot=ModelSlot.SUMMARY),
                exc=exc,
                session_id=session_id,
                capability=ProviderCapability.CHAT.value,
            )
            logger.error(
                "调用 LLM 聊天总结接口失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary
            )
            return tpl.render("summary_error_fallback", bot_name=self.settings.bot_name)

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        output_dim: int = _DEFAULT_EMBED_DIM,
    ) -> list[list[float]] | None:
        """批量生成文本语义向量，供知识库技能 RAG 检索使用。"""
        if not texts:
            return []
        try:
            resp = await self._embed_content(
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
            self.last_budget_decision = exc.decision
            logger.info(
                "知识库向量化触发 Token 预算门禁（reason=%s, local_date=%s, remaining=%d）",
                exc.reason,
                exc.decision.local_date,
                exc.decision.remaining_tokens,
            )
            return None
        except Exception as exc:
            ev = self._report_error(
                operation="知识库向量化(Embedding)",
                model=self._resolve_reported_model(exc, slot=ModelSlot.EMBEDDING),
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

    async def extract_profiles_and_relations(
        self,
        *,
        messages: Sequence[StoredMessage],
        existing_profiles: Sequence[UserProfile],
        existing_relations: Sequence[UserRelation],
        session_id: str = "",
    ) -> dict[str, list[dict[str, Any]]] | None:
        """从近期群聊中低频提炼确定性高的成员性格/喜好与成员间关系（返回严格 JSON）。"""
        if not messages:
            return {"profiles": [], "relations": []}

        transcript = self._format_history(messages)
        old_profiles = self._format_profiles(existing_profiles) or "（暂无）"
        old_relations = self._format_relations(existing_relations) or "（暂无）"

        prompt = self._templates().render(
            "profile_extract_prompt",
            old_profiles=old_profiles,
            old_relations=old_relations,
            transcript=transcript,
        )

        data = await self.generate_structured_json(
            prompt=prompt,
            response_schema=PROFILE_RELATIONS_SCHEMA,
            operation="群友性格与关系提炼",
            temperature=_TEMP_STRUCTURED,
            max_output_tokens=_PROFILE_EXTRACT_MAX_OUTPUT_TOKENS,
            thinking_level=getattr(self.settings, "gemini_bg_thinking_level", "medium") or "medium",
            session_id=session_id,
        )
        if data is None:
            return None
        try:
            if not isinstance(data, dict):
                raise ValueError("群友提炼结果根对象不是 object")
            raw_profiles = data["profiles"]
            raw_relations = data["relations"]
            if not isinstance(raw_profiles, list) or not isinstance(raw_relations, list):
                raise ValueError("群友提炼结果缺少 profiles 或 relations 数组")
            profiles = self._validate_profile_items(raw_profiles)
            relations = self._validate_relation_items(raw_relations)
            return {"profiles": profiles, "relations": relations}
        except (KeyError, TypeError, ValueError) as exc:
            ev = self._report_error(
                operation="群友性格与关系提炼本地校验",
                model=self._resolve_primary_model(ModelSlot.BACKGROUND),
                exc=exc,
                session_id=session_id,
                provider=self.router.primary_name,
                capability=ProviderCapability.BACKGROUND_STRUCTURED.value,
            )
            logger.warning("群友提炼结果校验失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
            return None

    async def extract_owner_memories(
        self,
        *,
        messages: Sequence[StoredMessage],
        existing_memories: Sequence[OwnerMemory],
        current_time_str: str,
        session_id: str = "",
    ) -> list[dict[str, Any]] | None:
        """从主人私聊中提炼高价值深层记忆胶囊，自动分级私密性。"""
        if not messages:
            return []

        transcript = self._format_history(messages)
        if existing_memories:
            old_lines = [
                f"- [{m.category}]{'(' + m.event_mmdd + ')' if m.event_mmdd else ''} {m.content}"
                f"（{'可跨群' if m.share_in_group else '仅私聊'}）"
                for m in existing_memories
            ]
            old_block = "\n".join(old_lines)
        else:
            old_block = "（暂无）"

        prompt = self._templates().render(
            "owner_memory_extract_prompt",
            current_time_str=current_time_str,
            old_block=old_block,
            transcript=transcript,
        )

        data = await self.generate_structured_json(
            prompt=prompt,
            response_schema=OWNER_MEMORIES_SCHEMA,
            operation="主人深层记忆提炼",
            temperature=_TEMP_STRUCTURED,
            max_output_tokens=_OWNER_MEM_EXTRACT_MAX_OUTPUT_TOKENS,
            thinking_level=getattr(self.settings, "gemini_bg_thinking_level", "medium") or "medium",
            session_id=session_id,
        )
        if data is None:
            return None
        try:
            if not isinstance(data, dict) or not isinstance(data["memories"], list):
                raise ValueError("主人记忆提炼结果缺少 memories 数组")
            return self._validate_memory_items(data["memories"])
        except (KeyError, TypeError, ValueError) as exc:
            ev = self._report_error(
                operation="主人深层记忆提炼本地校验",
                model=self._resolve_primary_model(ModelSlot.BACKGROUND),
                exc=exc,
                session_id=session_id,
                provider=self.router.primary_name,
                capability=ProviderCapability.BACKGROUND_STRUCTURED.value,
            )
            logger.warning(
                "主人记忆提炼结果校验失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary
            )
            return None

    async def search_online(
        self,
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
        tpl = self._templates()
        call_priority = self._resolve_chat_priority(
            is_private=is_private,
            current_sender_is_owner=current_sender_is_owner,
            budget_priority=budget_priority,
        )
        if raw_context_mode:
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
            request = LLMRequest(
                model="",
                messages=(
                    ProviderMessage(
                        role="user",
                        parts=(ProviderPart(kind="text", text="\n\n".join(sections)),),
                    ),
                ),
                system_instruction="",
                temperature=_TEMP_STRUCTURED,
                thinking_level=search_thinking_level,
                max_output_tokens=self._apply_thinking_token_floor(
                    _ONLINE_SEARCH_MAX_OUTPUT_TOKENS,
                    search_thinking_level,
                ),
                use_web_search=True,
                capability=ProviderCapability.WEB_SEARCH,
                model_slot=ModelSlot.CHAT,
            )
            try:
                response = await self._generate_content(
                    request,
                    task_type="chat",
                    priority=call_priority,
                    timeout_override=timeout,
                )
                return self._extract_text(response).strip()
            except TokenBudgetExceeded as exc:
                self.last_budget_decision = exc.decision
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

        sections = [f"【当前时间】\n{format_current_time()}"]
        if speaker_card:
            sections.append(f"【当前提问对象】\n{speaker_card}")
        chat_scene = "私聊" if is_private else "群聊"
        sections.append(
            tpl.render(
                "online_lookup_prompt",
                chat_scene=chat_scene,
                query=query,
                bot_name=self.settings.bot_name,
            )
        )
        chat_thinking_level = getattr(self.settings, "gemini_thinking_level", "low") or "low"
        request = LLMRequest(
            model="",
            messages=(
                ProviderMessage(
                    role="user",
                    parts=(ProviderPart(kind="text", text="\n\n".join(sections)),),
                ),
            ),
            system_instruction=self.settings.system_prompt,
            temperature=_TEMP_ONLINE_LOOKUP,
            thinking_level=chat_thinking_level,
            max_output_tokens=self._apply_thinking_token_floor(
                _ONLINE_SEARCH_MAX_OUTPUT_TOKENS,
                chat_thinking_level,
            ),
            use_web_search=True,
            capability=ProviderCapability.WEB_SEARCH,
            model_slot=ModelSlot.CHAT,
        )
        try:
            response = await self._generate_content(
                request,
                task_type="chat",
                priority=call_priority,
                timeout_override=timeout,
            )
            text = self._extract_text(response)
            return text or tpl.render(
                "online_lookup_empty", query=query, bot_name=self.settings.bot_name
            )
        except TokenBudgetExceeded as exc:
            self.last_budget_decision = exc.decision
            logger.info(
                "联网搜索触发 Token 预算门禁（reason=%s, priority=%s, local_date=%s, remaining=%d）",
                exc.reason,
                call_priority.value,
                exc.decision.local_date,
                exc.decision.remaining_tokens,
            )
            return tpl.render("online_lookup_empty", query=query, bot_name=self.settings.bot_name)
        except Exception as exc:
            ev = self._report_error(
                operation=f"联网搜索({query[:24]})",
                model=self._resolve_reported_model(exc, slot=ModelSlot.CHAT),
                exc=exc,
                session_id=session_id,
                capability=ProviderCapability.WEB_SEARCH.value,
            )
            logger.error("联网搜索失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary)
            return tpl.render("online_lookup_error", query=query, bot_name=self.settings.bot_name)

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
    ) -> Any:
        """通用后台原生 Structured Outputs 调用（按槽位解析模型，支持多模态图片与故障切换）。"""
        slot = self._model_slot_for_operation(operation)
        raw_override = (model_override or "").strip()
        gemini_slot_defaults = {
            self.settings.gemini_model,
            self.settings.bg_model,
            self.settings.reflection_model,
            self.settings.summary_model,
        }
        if raw_override and (
            self.router.primary_name == "gemini" or raw_override not in gemini_slot_defaults
        ):
            explicit_model = raw_override
        else:
            explicit_model = ""
        temp = self.settings.gemini_bg_temperature if temperature is None else float(temperature)
        effective_level = (
            (thinking_level or "").strip().lower()
            or getattr(self.settings, "gemini_bg_thinking_level", "medium")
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
            max_output_tokens=self._apply_thinking_token_floor(max_output_tokens, effective_level),
            response_schema=response_schema,
            capability=ProviderCapability.BACKGROUND_STRUCTURED,
            model_slot=slot,
        )

        call_priority = BudgetPriority(budget_priority)
        try:
            response = await self._generate_content(
                request,
                task_type=self._task_type_for_operation(operation),
                priority=call_priority,
            )
            self._ensure_structured_response_completed(response)
            if response.raw_json is not None:
                return response.raw_json
            raw = self._extract_text(response)
            if not raw:
                raise ValueError("结构化输出为空")
            return json.loads(raw)
        except TokenBudgetExceeded as exc:
            self.last_budget_decision = exc.decision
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
            ev = self._report_error(
                operation=operation,
                model=self._resolve_reported_model(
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
