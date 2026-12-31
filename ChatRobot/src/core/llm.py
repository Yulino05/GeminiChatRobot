"""Gemini 多模态对话、图片/表情包理解、结构化档案提炼与聊天总结通用封装。

所有人设语气词、任务提示词与兜底台词均由 `prompts/` 热加载，本模块不包含特定人设或特定游戏领域硬编码。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from google import genai
from google.genai import types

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
    GeminiProvider,
    LLMResponse,
    OpenAICompatProvider,
    create_llm_provider,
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


ToolExecutor = Callable[[ToolCallRequest], Awaitable[dict[str, Any] | None]]


class GeminiLLM:
    def __init__(
        self,
        settings: Settings,
        error_reporter: LLMErrorReporter | None = None,
        token_ledger: TokenLedger | None = None,
        *,
        token_budget: TokenBudget | None = None,
        budget_store: TokenBudgetRepository | None = None,
    ) -> None:
        self.settings = settings
        self.templates = PromptTemplateManager(
            settings.llm_prompts_path,
            defaults=DEFAULT_LLM_TEMPLATES,
        )
        self.error_reporter = error_reporter or LLMErrorReporter(
            logs_dir=settings.logs_dir,
            get_api_key=lambda: self.settings.gemini_api_key,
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
        self.provider = create_llm_provider(settings, client_getter=lambda: self._get_client())
        self._closed = False
        self._client: genai.Client | None = None
        self._client_api_key: str = ""

    def _report_error(
        self,
        *,
        operation: str,
        model: str,
        exc: BaseException,
        session_id: str = "",
    ) -> LLMErrorEvent:
        return self.error_reporter.report_error(
            operation=operation,
            model=model,
            exc=exc,
            session_id=session_id,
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
        """将具体 Provider 响应归一化为供应商无关的 `BudgetUsage` DTO。"""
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

    def _record_usage(
        self,
        *,
        task_type: str,
        model: str,
        latency_sec: float,
        response: Any = None,
        ok: bool,
        error_category: str = "",
    ) -> None:
        if self._token_ledger_managed:
            self.token_ledger.enabled = bool(getattr(self.settings, "enable_token_ledger", False))
        usage = getattr(response, "usage_metadata", None) if response is not None else None
        if usage is None and response is not None:
            usage = getattr(response, "usage", None)
        provider_name = str(
            getattr(
                response,
                "provider",
                "openai_compat" if isinstance(self.provider, OpenAICompatProvider) else "gemini",
            )
            or ("openai_compat" if isinstance(self.provider, OpenAICompatProvider) else "gemini")
        )
        self.token_ledger.record(
            TokenUsageRecord(
                ts=int(time.time()),
                provider=provider_name,
                task_type=task_type,
                model=model,
                input_tokens=self._usage_value(usage, "prompt_token_count", "input_token_count"),
                cached_tokens=self._usage_value(
                    usage,
                    "cached_content_token_count",
                    "cachedContentTokenCount",
                ),
                output_tokens=self._usage_value(
                    usage,
                    "candidates_token_count",
                    "output_token_count",
                ),
                latency_ms=max(0, int(round(latency_sec * 1000))),
                ok=ok,
                error_category=error_category or (type(response).__name__ if not ok else ""),
            )
        )

    async def _generate_content(
        self,
        *,
        model: str,
        contents: Any,
        config: Any,
        task_type: str,
        priority: BudgetPriority = BudgetPriority.BACKGROUND,
        max_output_tokens: int | None = None,
    ) -> Any:
        effective_max_output = (
            max_output_tokens
            if max_output_tokens is not None
            else (getattr(config, "max_output_tokens", None) if config is not None else None)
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

        started = time.monotonic()
        effective_model = model
        if isinstance(self.provider, OpenAICompatProvider):
            if task_type == "chat":
                effective_model = self.settings.openai_compat_model
            else:
                effective_model = (
                    self.settings.openai_compat_bg_model or self.settings.openai_compat_model
                )
        try:
            if isinstance(self.provider, OpenAICompatProvider):
                response = await self.provider.generate_legacy(
                    model=effective_model,
                    contents=contents,
                    config=config,
                )
            else:
                response = await cast(GeminiProvider, self.provider).generate_native(
                    model=effective_model,
                    contents=cast(Any, contents),
                    config=config,
                )
        except Exception as exc:
            self.token_budget.release(decision.claim_id)
            self._record_usage(
                task_type=task_type,
                model=effective_model,
                latency_sec=max(0.0, time.monotonic() - started),
                ok=False,
                error_category=str(getattr(exc, "category", "") or type(exc).__name__),
            )
            raise
        budget_usage = self._extract_budget_usage(response)
        self.token_budget.settle(
            decision.claim_id,
            budget_usage,
            reserved_tokens=decision.reserved_tokens,
        )
        self._record_usage(
            task_type=task_type,
            model=effective_model,
            latency_sec=max(0.0, time.monotonic() - started),
            response=response,
            ok=True,
        )
        return response

    async def _embed_content(
        self,
        *,
        model: str,
        contents: Any,
        config: Any,
        priority: BudgetPriority = BudgetPriority.BACKGROUND,
    ) -> Any:
        budget_request = self.token_budget.build_request(
            task_type="embed",
            priority=priority,
            max_output_tokens=0,
        )
        decision = self.token_budget.reserve(budget_request)
        self.last_budget_decision = decision
        if not decision.allowed:
            raise TokenBudgetExceeded(decision)

        started = time.monotonic()
        effective_model = model
        if isinstance(self.provider, OpenAICompatProvider):
            effective_model = (
                self.settings.openai_compat_embedding_model or self.settings.openai_compat_model
            )
        try:
            if isinstance(self.provider, OpenAICompatProvider):
                response = await self.provider.embed_legacy(
                    model=effective_model,
                    contents=contents,
                    config=config,
                )
            else:
                response = await cast(GeminiProvider, self.provider).embed_native(
                    model=effective_model,
                    contents=cast(Any, contents),
                    config=config,
                )
        except Exception as exc:
            self.token_budget.release(decision.claim_id)
            self._record_usage(
                task_type="interest",
                model=effective_model,
                latency_sec=max(0.0, time.monotonic() - started),
                ok=False,
                error_category=str(getattr(exc, "category", "") or type(exc).__name__),
            )
            raise
        budget_usage = self._extract_budget_usage(response)
        self.token_budget.settle(
            decision.claim_id,
            budget_usage,
            reserved_tokens=decision.reserved_tokens,
        )
        self._record_usage(
            task_type="interest",
            model=effective_model,
            latency_sec=max(0.0, time.monotonic() - started),
            response=response,
            ok=True,
        )
        return response

    def _templates(self) -> PromptTemplateManager:
        if self.templates.file_path != self.settings.llm_prompts_path:
            self.templates = PromptTemplateManager(
                self.settings.llm_prompts_path,
                defaults=DEFAULT_LLM_TEMPLATES,
            )
        return self.templates

    def _get_client(self) -> genai.Client:
        key = self.settings.gemini_api_key
        if not key:
            raise RuntimeError("未配置 GEMINI_API_KEY，请先在根目录 .env 中填写。")
        if self._client is None or self._client_api_key != key:
            self._client = genai.Client(api_key=key)
            self._client_api_key = key
        return self._client

    async def aclose(self) -> None:
        """幂等释放当前 Provider 的 HTTP 或 SDK 资源。"""

        if self._closed:
            return
        self._closed = True
        await self.provider.aclose()

    @staticmethod
    def _build_thinking_config(thinking_level: str) -> types.ThinkingConfig | None:
        return build_thinking_config(thinking_level)

    @staticmethod
    def _apply_thinking_token_floor(max_tokens: int, thinking_level: str) -> int:
        return apply_thinking_token_floor(max_tokens, thinking_level)

    @staticmethod
    def _extract_text(response: types.GenerateContentResponse) -> str:
        if isinstance(response, LLMResponse):
            return response.text
        return extract_text(response)

    @staticmethod
    def _ensure_structured_response_completed(response: types.GenerateContentResponse) -> None:
        """Reject truncated structured output before attempting local JSON parsing."""
        if isinstance(response, LLMResponse):
            reason_name = response.finish_reason.upper()
            if reason_name in {"LENGTH", "MAX_TOKENS"}:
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
    def _extract_function_calls(response: types.GenerateContentResponse) -> list[ToolCallRequest]:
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
        function_declarations: Sequence[types.FunctionDeclaration] = (),
        native_contents: Sequence[dict[str, Any]] | None = None,
        tool_executor: ToolExecutor | None = None,
        max_tool_rounds: int = 2,
        session_id: str = "",
        budget_priority: BudgetPriority | None = None,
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
        )
        contents = prompt_data.contents
        config_kwargs = prompt_data.config_kwargs
        chat_thinking_level = prompt_data.thinking_level
        call_priority = self._resolve_chat_priority(
            is_private=is_private,
            current_sender_is_owner=current_sender_is_owner,
            budget_priority=budget_priority,
        )

        t0 = time.monotonic()
        try:
            response = await self._generate_content(
                model=self.settings.gemini_model,
                contents=cast(Any, contents),
                config=types.GenerateContentConfig(**config_kwargs),
                task_type="chat",
                priority=call_priority,
            )
            latency_sec = max(0.0, time.monotonic() - t0)
            tool_calls = self._extract_function_calls(response)
            reply = self._extract_text(response)

            # 只有显式传入只读 executor 时才进入工具回合。动作类工具仍由
            # BotBrain 的确定性路径处理，避免副作用动作被重复执行。
            rounds = 0
            max_rounds = max(0, min(MAX_TOOL_ROUNDS, int(max_tool_rounds)))
            deferred_action_seen = False
            while tool_executor is not None and tool_calls and rounds < max_rounds:
                round_results: list[tuple[ToolCallRequest, dict[str, Any]]] = []
                deferred_action = False
                failed_result = False
                for call in tool_calls:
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
                    round_results.append((call, result))
                if deferred_action:
                    deferred_action_seen = True
                    break
                if failed_result or not round_results:
                    tool_calls = []
                    reply = reply or tpl.render(
                        "reply_empty_fallback", bot_name=self.settings.bot_name
                    )
                    break

                model_content = getattr(getattr(response, "candidates", [None])[0], "content", None)
                if model_content is not None and isinstance(contents, list):
                    contents.append(model_content)
                    contents.append(
                        types.Content(
                            role="user",
                            parts=[
                                types.Part.from_function_response(
                                    name=call.name,
                                    response=result,
                                )
                                for call, result in round_results
                            ],
                        )
                    )
                response = await self._generate_content(
                    model=self.settings.gemini_model,
                    contents=contents,
                    config=types.GenerateContentConfig(**config_kwargs),
                    task_type="chat",
                    priority=call_priority,
                )
                rounds += 1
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

            usage = getattr(response, "usage_metadata", None)
            raw_thoughts = (
                getattr(usage, "thoughts_token_count", None) if usage is not None else None
            )
            thinking_tokens = (
                int(raw_thoughts) if isinstance(raw_thoughts, int) and raw_thoughts > 0 else None
            )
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
            ev = self._report_error(
                operation="对话回复",
                model=self.settings.gemini_model,
                exc=exc,
                session_id=session_id,
            )
            logger.error(
                "调用 Gemini 对话接口失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary
            )
            return ChatReplyResult(
                text=tpl.render("reply_error_fallback", bot_name=self.settings.bot_name)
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
        contents: list[types.Part | str] = [tpl.get("image_caption_prompt")]
        for img in images:
            contents.append(types.Part.from_bytes(data=img.data, mime_type=img.mime_type))

        bg_model = self.settings.bg_model
        try:
            # 25 字内后台静默识图固定使用 minimal 思考档，砍掉多余思考 Token 并提速
            caption_thinking_level = "minimal"
            cfg_kwargs: dict[str, Any] = {
                "temperature": _TEMP_STRUCTURED,
                "max_output_tokens": self._apply_thinking_token_floor(
                    _CAPTION_MAX_OUTPUT_TOKENS,
                    caption_thinking_level,
                ),
            }
            thinking_cfg = self._build_thinking_config(caption_thinking_level)
            if thinking_cfg is not None:
                cfg_kwargs["thinking_config"] = thinking_cfg
            response = await self._generate_content(
                model=bg_model,
                contents=cast(Any, contents),
                config=types.GenerateContentConfig(**cfg_kwargs),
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
                model=bg_model,
                exc=exc,
                session_id=session_id,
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
        try:
            bg_thinking_level = (
                getattr(self.settings, "gemini_bg_thinking_level", "medium") or "medium"
            )
            cfg_kwargs: dict[str, Any] = {
                "system_instruction": self.settings.summary_prompt,
                "temperature": _TEMP_SUMMARY,
                "max_output_tokens": self._apply_thinking_token_floor(
                    _SUMMARY_MAX_OUTPUT_TOKENS,
                    bg_thinking_level,
                ),
            }
            thinking_cfg = self._build_thinking_config(bg_thinking_level)
            if thinking_cfg is not None:
                cfg_kwargs["thinking_config"] = thinking_cfg
            response = await self._generate_content(
                model=self.settings.summary_model,
                contents=prompt,
                config=types.GenerateContentConfig(**cfg_kwargs),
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
                model=self.settings.summary_model,
                exc=exc,
                session_id=session_id,
            )
            logger.error(
                "调用 Gemini 聊天总结接口失败 [%s] %s: %s", ev.error_id, ev.category, ev.summary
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
                model=self.settings.gemini_embedding_model,
                contents=cast(Any, list(texts)),
                config=types.EmbedContentConfig(
                    task_type=task_type,
                    output_dimensionality=output_dim,
                ),
                priority=BudgetPriority.BACKGROUND,
            )
            if isinstance(resp, EmbeddingResponse):
                vectors = [list(vector) for vector in resp.vectors]
            else:
                embeddings = getattr(resp, "embeddings", None) or []
                vectors = [list(emb.values) for emb in embeddings if getattr(emb, "values", None)]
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
                model=self.settings.gemini_embedding_model,
                exc=exc,
            )
            logger.warning(
                "调用 Gemini Embedding 失败，回退关键词检索 [%s] %s: %s",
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
            model_override=self.settings.bg_model,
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
                model=self.settings.bg_model,
                exc=exc,
                session_id=session_id,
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
            model_override=self.settings.bg_model,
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
                model=self.settings.bg_model,
                exc=exc,
                session_id=session_id,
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
    ) -> str:
        """使用 Gemini 原生 Google Search 联网搜索通用信息、热点或热梗。"""
        tpl = self._templates()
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
        call_priority = self._resolve_chat_priority(
            is_private=is_private,
            current_sender_is_owner=current_sender_is_owner,
            budget_priority=budget_priority,
        )
        try:
            chat_thinking_level = getattr(self.settings, "gemini_thinking_level", "low") or "low"
            cfg_kwargs: dict[str, Any] = {
                "system_instruction": self.settings.system_prompt,
                "temperature": _TEMP_ONLINE_LOOKUP,
                "max_output_tokens": self._apply_thinking_token_floor(
                    _ONLINE_SEARCH_MAX_OUTPUT_TOKENS,
                    chat_thinking_level,
                ),
                "tools": [types.Tool(google_search=types.GoogleSearch())],
            }
            thinking_cfg = self._build_thinking_config(chat_thinking_level)
            if thinking_cfg is not None:
                cfg_kwargs["thinking_config"] = thinking_cfg
            response = await self._generate_content(
                model=self.settings.gemini_model,
                contents="\n\n".join(sections),
                config=types.GenerateContentConfig(**cfg_kwargs),
                task_type="chat",
                priority=call_priority,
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
                model=self.settings.gemini_model,
                exc=exc,
                session_id=session_id,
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
    ) -> Any:
        """通用后台原生 Structured Outputs 调用（默认使用 bg_model，支持 model_override 与多模态图片）。"""
        model_id = (model_override or "").strip() or self.settings.bg_model
        temp = self.settings.gemini_bg_temperature if temperature is None else float(temperature)
        effective_level = (
            (thinking_level or "").strip().lower()
            or getattr(self.settings, "gemini_bg_thinking_level", "medium")
            or "medium"
        )
        config_kwargs: dict[str, Any] = {
            "temperature": temp,
            "max_output_tokens": self._apply_thinking_token_floor(
                max_output_tokens, effective_level
            ),
            "response_mime_type": "application/json",
            "response_schema": response_schema,
        }
        thinking_cfg = self._build_thinking_config(effective_level)
        if thinking_cfg is not None:
            config_kwargs["thinking_config"] = thinking_cfg

        contents: Any = prompt
        if images:
            contents = [
                prompt,
                *(types.Part.from_bytes(data=img.data, mime_type=img.mime_type) for img in images),
            ]

        call_priority = BudgetPriority(budget_priority)
        try:
            response = await self._generate_content(
                model=model_id,
                contents=contents,
                config=types.GenerateContentConfig(**config_kwargs),
                task_type=self._task_type_for_operation(operation),
                priority=call_priority,
            )
            self._ensure_structured_response_completed(response)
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
            return None
        except Exception as exc:
            ev = self._report_error(
                operation=operation,
                model=model_id,
                exc=exc,
                session_id=session_id,
            )
            logger.warning("%s失败 [%s] %s: %s", operation, ev.error_id, ev.category, ev.summary)
            return None
