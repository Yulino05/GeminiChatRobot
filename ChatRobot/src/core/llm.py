"""供应商无关的模型网关 `ModelGateway`：统一承载预算门禁、路由超时、账本记账与领域任务委托。

所有模型调用统一经由 `ProviderRouter` 执行中性协议请求；本模块不导入任何具体厂商
SDK，也不包含厂商类型分支。具体对话、识图、总结、画像/主人记忆抽取、联网搜索与后台
结构化任务均拆入 `core/llm_tasks/`，由 `ModelGateway` 保持 100% 兼容门面。
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, TypeVar

from core.config import Settings
from core.llm_context import DEFAULT_EMBED_DIM as _DEFAULT_EMBED_DIM
from core.llm_context import (
    MAX_TOOL_ROUNDS,
    OWNER_MEMORIES_SCHEMA,
    PROFILE_RELATIONS_SCHEMA,
    apply_thinking_token_floor,
    build_thinking_config,
    extract_text,
    format_history,
    format_profiles,
    format_relations,
)
from core.llm_context import coerce_contents_to_messages as _coerce_contents_to_messages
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
    ProviderRouter,
    RoutedEmbedResult,
    RoutedGenerateResult,
    RoutedProviderError,
    ToolDefinition,
    create_llm_router,
    normalize_model_slot,
)
from core.llm_tasks import (
    ACTIVE_CHAT_ROUTE_STATS as _ACTIVE_CHAT_ROUTE_STATS,
)
from core.llm_tasks import (
    ChatReplyResult,
    ToolCallRequest,
    ToolExecutor,
    ensure_structured_response_completed,
    model_slot_for_operation,
    run_chat_reply_with_tools,
    task_type_for_operation,
    validate_memory_items,
    validate_profile_items,
    validate_relation_items,
)
from core.llm_tasks import describe_images as _run_describe_images
from core.llm_tasks import embed_texts as _run_embed_texts
from core.llm_tasks import extract_owner_memories as _run_extract_owner_memories
from core.llm_tasks import extract_profiles_and_relations as _run_extract_profiles_and_relations
from core.llm_tasks import generate_structured_json as _run_generate_structured_json
from core.llm_tasks import search_online as _run_search_online
from core.llm_tasks import summarize_chat as _run_summarize_chat
from core.memory import (
    OwnerMemory,
    StoredMessage,
    TokenBudgetRepository,
    UserProfile,
    UserRelation,
)
from core.pacing import PreparedImage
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

_RoutedT = TypeVar("_RoutedT", RoutedGenerateResult, RoutedEmbedResult)
__all_schemas__ = (PROFILE_RELATIONS_SCHEMA, OWNER_MEMORIES_SCHEMA)


class ModelGateway:
    """供应商无关模型网关（原 `GeminiLLM`）：统一治理路由、预算、账本与领域任务入口。"""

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
        return task_type_for_operation(operation)

    @staticmethod
    def _model_slot_for_operation(operation: str) -> ModelSlot:
        return model_slot_for_operation(operation)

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

    async def _execute_routed_call(
        self,
        *,
        budget_task_type: str,
        ledger_task_type: str,
        priority: BudgetPriority,
        max_output_tokens: int | None,
        outer_timeout: float,
        capability: ProviderCapability,
        timeout_model: str,
        fallback_model: str,
        timeout_message: str,
        route_coro_factory: Callable[[], Awaitable[_RoutedT]],
    ) -> tuple[_RoutedT, BudgetUsage]:
        """执行单 claim 预算预占、路由超时控制、尝试记账与单次结算/全败释放。"""
        budget_request = self.token_budget.build_request(
            task_type=budget_task_type,
            priority=priority,
            max_output_tokens=max_output_tokens,
        )
        decision = self.token_budget.reserve(budget_request)
        self.last_budget_decision = decision
        if not decision.allowed:
            raise TokenBudgetExceeded(decision)

        started = time.monotonic()
        claim_settled = False
        try:
            try:
                routed = await asyncio.wait_for(route_coro_factory(), timeout=outer_timeout)
            except TimeoutError as exc:
                timeout_err = ProviderError(
                    "timeout",
                    timeout_message,
                    capability=capability,
                    provider=self.router.primary_name,
                    model=timeout_model,
                )
                self._record_attempts(
                    attempts=(),
                    task_type=ledger_task_type,
                    fallback_model=timeout_err.model,
                    fallback_error_category=timeout_err.category,
                    fallback_latency_sec=max(0.0, time.monotonic() - started),
                )
                raise timeout_err from exc
            except RoutedProviderError as exc:
                self._record_attempts(
                    attempts=exc.attempts,
                    task_type=ledger_task_type,
                    fallback_model=fallback_model,
                    fallback_error_category=exc.category,
                    fallback_latency_sec=max(0.0, time.monotonic() - started),
                )
                raise
            except Exception as exc:
                self._record_attempts(
                    attempts=(),
                    task_type=ledger_task_type,
                    fallback_model=fallback_model,
                    fallback_error_category=str(getattr(exc, "category", "") or type(exc).__name__),
                    fallback_latency_sec=max(0.0, time.monotonic() - started),
                )
                raise

            self._record_attempts(
                attempts=routed.attempts,
                task_type=ledger_task_type,
                fallback_model=routed.response.model or fallback_model,
            )
            budget_usage = self._extract_budget_usage(routed.response)
            self.token_budget.settle(
                decision.claim_id,
                budget_usage,
                reserved_tokens=decision.reserved_tokens,
            )
            claim_settled = True
            return routed, budget_usage
        finally:
            if not claim_settled:
                self.token_budget.release(decision.claim_id)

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
        capability = effective_request.effective_capability()
        resolved_timeout = self._resolve_request_timeout(
            task_type=task_type,
            slot=effective_request.model_slot,
            capability=capability,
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

        timeout_model = effective_request.model or self._resolve_primary_model(
            normalize_model_slot(effective_request.model_slot)
        )
        routed, budget_usage = await self._execute_routed_call(
            budget_task_type=task_type,
            ledger_task_type=task_type,
            priority=priority,
            max_output_tokens=effective_max_output,
            outer_timeout=outer_timeout,
            capability=capability,
            timeout_model=timeout_model,
            fallback_model=effective_request.model,
            timeout_message=f"LLM 请求超时（>{timeout_seconds:.1f}s）",
            route_coro_factory=lambda: self.router.route_generate(effective_request),
        )
        route_stats = _ACTIVE_CHAT_ROUTE_STATS.get()
        if route_stats is not None and task_type == "chat":
            route_stats["used_fallback"] = bool(
                route_stats["used_fallback"] or routed.used_fallback
            )
            route_stats["route_name"] = routed.response.provider or route_stats["route_name"]
            route_stats["tokens_in"] += budget_usage.input_tokens
            route_stats["tokens_out"] += budget_usage.output_tokens
            route_stats["recorded"] = True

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
        timeout_seconds = self._resolve_request_timeout(
            task_type="embed",
            slot=model_slot,
            capability=ProviderCapability.EMBEDDING,
        )
        outer_timeout = self._resolve_outer_route_timeout(timeout_seconds)
        routed, _ = await self._execute_routed_call(
            budget_task_type="embed",
            ledger_task_type="interest",
            priority=priority,
            max_output_tokens=0,
            outer_timeout=outer_timeout,
            capability=ProviderCapability.EMBEDDING,
            timeout_model=model or self._resolve_primary_model(model_slot),
            fallback_model=model,
            timeout_message=f"LLM 向量请求超时（>{timeout_seconds:.1f}s）",
            route_coro_factory=lambda: self.router.route_embed(
                texts,
                model=model,
                output_dim=output_dim,
                task_type=task_type,
                model_slot=model_slot,
            ),
        )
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
        ensure_structured_response_completed(response)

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
        return validate_profile_items(raw_items)

    @staticmethod
    def _validate_relation_items(raw_items: list[Any]) -> list[dict[str, Any]]:
        return validate_relation_items(raw_items)

    @staticmethod
    def _validate_memory_items(raw_items: list[Any]) -> list[dict[str, Any]]:
        return validate_memory_items(raw_items)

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
        return await run_chat_reply_with_tools(
            self,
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
            tool_executor=tool_executor,
            max_tool_rounds=max_tool_rounds,
            session_id=session_id,
            budget_priority=budget_priority,
            should_notify_error=should_notify_error,
            thinking_level_override=thinking_level_override,
            affect_length_guidance=affect_length_guidance,
            affect_max_output_tokens=affect_max_output_tokens,
            web_search_context=web_search_context,
        )

    async def describe_images(
        self,
        images: Sequence[PreparedImage],
        *,
        session_id: str = "",
    ) -> str:
        """为聊天中的图片/表情包生成极简客观描述，存入 Memory.db 供后续总结使用。"""
        return await _run_describe_images(self, images, session_id=session_id)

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
        return await _run_summarize_chat(
            self,
            messages=messages,
            scope_label=scope_label,
            is_private=is_private,
            session_id=session_id,
            current_sender_is_owner=current_sender_is_owner,
            budget_priority=budget_priority,
        )

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        task_type: str = "RETRIEVAL_DOCUMENT",
        output_dim: int = _DEFAULT_EMBED_DIM,
    ) -> list[list[float]] | None:
        """批量生成文本语义向量，供知识库技能 RAG 检索使用。"""
        return await _run_embed_texts(
            self,
            texts,
            task_type=task_type,
            output_dim=output_dim,
        )

    async def extract_profiles_and_relations(
        self,
        *,
        messages: Sequence[StoredMessage],
        existing_profiles: Sequence[UserProfile],
        existing_relations: Sequence[UserRelation],
        session_id: str = "",
    ) -> dict[str, list[dict[str, Any]]] | None:
        """从近期群聊中低频提炼确定性高的成员性格/喜好与成员间关系（返回严格 JSON）。"""
        return await _run_extract_profiles_and_relations(
            self,
            messages=messages,
            existing_profiles=existing_profiles,
            existing_relations=existing_relations,
            session_id=session_id,
        )

    async def extract_owner_memories(
        self,
        *,
        messages: Sequence[StoredMessage],
        existing_memories: Sequence[OwnerMemory],
        current_time_str: str,
        session_id: str = "",
    ) -> list[dict[str, Any]] | None:
        """从主人私聊中提炼高价值深层记忆胶囊，自动分级私密性。"""
        return await _run_extract_owner_memories(
            self,
            messages=messages,
            existing_memories=existing_memories,
            current_time_str=current_time_str,
            session_id=session_id,
        )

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
        return await _run_search_online(
            self,
            query=query,
            speaker_card=speaker_card,
            is_private=is_private,
            session_id=session_id,
            current_sender_is_owner=current_sender_is_owner,
            budget_priority=budget_priority,
            raw_context_mode=raw_context_mode,
            timeout=timeout,
        )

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
        return await _run_generate_structured_json(
            self,
            prompt=prompt,
            response_schema=response_schema,
            operation=operation,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            thinking_level=thinking_level,
            model_override=model_override,
            images=images,
            session_id=session_id,
            budget_priority=budget_priority,
            raise_on_budget_exceeded=raise_on_budget_exceeded,
        )


# 兼容别名：供外部调用方与过渡期测试平滑迁移，计划于 v0.9.0 契约冻结时删除。
GeminiLLM = ModelGateway

__all__ = [
    "ChatReplyResult",
    "GeminiLLM",
    "MAX_TOOL_ROUNDS",
    "ModelGateway",
    "OWNER_MEMORIES_SCHEMA",
    "PROFILE_RELATIONS_SCHEMA",
    "ToolCallRequest",
    "ToolExecutor",
    "_ACTIVE_CHAT_ROUTE_STATS",
    "_coerce_contents_to_messages",
    "__all_schemas__",
]
