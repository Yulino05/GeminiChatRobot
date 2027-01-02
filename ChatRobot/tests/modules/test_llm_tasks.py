"""ModelGateway 与 core/llm_tasks 领域任务拆分等价性及路由统计隔离单测。"""

from __future__ import annotations

import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import tests  # noqa: F401
from core.config import Settings
from core.llm import (
    _ACTIVE_CHAT_ROUTE_STATS,
    MAX_TOOL_ROUNDS,
    OWNER_MEMORIES_SCHEMA,
    PROFILE_RELATIONS_SCHEMA,
    ChatReplyResult,
    GeminiLLM,
    ModelGateway,
    ToolCallRequest,
    ToolExecutor,
    __all_schemas__,
    _coerce_contents_to_messages,
)
from core.llm_context import (
    coerce_contents_to_messages,
    format_history,
    format_profiles,
    format_relations,
)
from core.llm_error_reporter import LLMErrorReporter
from core.llm_providers import (
    EmbeddingResponse,
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderCapabilities,
    ProviderCapability,
    ProviderError,
    ProviderRouter,
    ToolCall,
)
from core.llm_tasks import (
    ACTIVE_CHAT_ROUTE_STATS,
    assemble_chat_request,
    build_chat_summary_prompt,
    ensure_structured_response_completed,
    format_existing_owner_memories,
    handle_chat_reply_error,
    model_slot_for_operation,
    resolve_chat_reply_result,
    run_chat_tool_rounds,
    task_type_for_operation,
    validate_memory_items,
    validate_profile_items,
    validate_relation_items,
)
from core.memory import MemoryStore, OwnerMemory, StoredMessage, UserProfile, UserRelation
from core.pacing import PreparedImage
from core.token_budget import BudgetDecision, BudgetPriority, TokenBudgetExceeded


class _StubProvider:
    def __init__(
        self,
        name: str,
        model: str,
        *,
        generate_outcomes: Sequence[Any] = (),
        embed_outcomes: Sequence[Any] = (),
        supports_web_search: bool = True,
    ) -> None:
        self._name = name
        self._model = model
        self._generate_outcomes = list(generate_outcomes)
        self._embed_outcomes = list(embed_outcomes)
        self.generate_requests: list[LLMRequest] = []
        self.embed_calls: list[list[str]] = []
        self._caps = ProviderCapabilities(
            supports_chat=True,
            supports_structured_schema=True,
            supports_vision=True,
            supports_web_search=supports_web_search,
            supports_tools=True,
            supports_embeddings=True,
        )

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._caps

    def resolve_model(
        self, slot: ModelSlot | str = ModelSlot.CHAT, *, explicit_model: str = ""
    ) -> str:
        del slot
        return explicit_model or self._model

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.generate_requests.append(request)
        if not self._generate_outcomes:
            return LLMResponse(
                text="ok",
                provider=self._name,
                model=self._model,
                usage={"prompt_token_count": 10, "candidates_token_count": 5},
            )
        outcome = self._generate_outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def embed(
        self,
        texts: Sequence[str],
        *,
        model: str = "",
        output_dim: int = 768,
        task_type: str = "RETRIEVAL_DOCUMENT",
        model_slot: ModelSlot | str = ModelSlot.EMBEDDING,
    ) -> EmbeddingResponse:
        del model, output_dim, task_type, model_slot
        self.embed_calls.append(list(texts))
        if not self._embed_outcomes:
            return EmbeddingResponse(
                vectors=tuple((0.1, 0.2) for _ in texts),
                provider=self._name,
                model=self._model,
                usage={"prompt_token_count": 8},
            )
        outcome = self._embed_outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def aclose(self) -> None:
        return None


def _stored_msg(content: str = "测试消息", message_id: int = 1) -> StoredMessage:
    return StoredMessage(
        id=message_id,
        session_id="qq:group:100001",
        message_id=str(message_id),
        user_id="qq:user:20001",
        nickname="群友甲",
        role="user",
        content=content,
        image_urls=[],
        image_caption="",
        created_at=1700000000,
    )


class TestModelGatewayAndLLMTasks(unittest.IsolatedAsyncioTestCase):
    def _make_gateway(
        self,
        tmp: Path,
        *,
        primary: _StubProvider,
        fallback: _StubProvider | None = None,
    ) -> tuple[ModelGateway, MemoryStore, LLMErrorReporter]:
        env_path = tmp / ".env"
        env_path.write_text("GEMINI_API_KEY=test-key\n", encoding="utf-8")
        settings = Settings(env_path=env_path, logs_dir=tmp / "logs")
        store = MemoryStore(tmp / "budget.db")
        reporter = LLMErrorReporter(logs_dir=tmp / "logs", get_api_key=lambda: "test-key")
        router = ProviderRouter(primary=primary, fallback=fallback, failure_threshold=5)
        gateway = ModelGateway(
            settings,
            error_reporter=reporter,
            budget_store=store.token_budget,
            router=router,
        )
        return gateway, store, reporter

    def test_reexports_alias_and_static_helpers_remain_compatible(self) -> None:
        self.assertIs(GeminiLLM, ModelGateway)
        self.assertIs(_ACTIVE_CHAT_ROUTE_STATS, ACTIVE_CHAT_ROUTE_STATS)
        self.assertIs(_coerce_contents_to_messages, coerce_contents_to_messages)
        self.assertEqual(MAX_TOOL_ROUNDS, 2)
        self.assertEqual(__all_schemas__, (PROFILE_RELATIONS_SCHEMA, OWNER_MEMORIES_SCHEMA))
        self.assertIsNotNone(ToolExecutor)
        self.assertEqual(ModelGateway._format_history([]), format_history([]))
        self.assertEqual(ModelGateway._format_profiles([]), format_profiles([]))
        self.assertEqual(ModelGateway._format_relations([]), format_relations([]))
        self.assertEqual(
            ModelGateway._task_type_for_operation("夜间反思"), task_type_for_operation("夜间反思")
        )
        self.assertEqual(
            ModelGateway._model_slot_for_operation("聊天总结"), model_slot_for_operation("聊天总结")
        )
        self.assertEqual(
            ModelGateway._validate_profile_items([{"user_id": "u1", "traits": "话痨"}]),
            validate_profile_items([{"user_id": "u1", "traits": "话痨"}]),
        )
        self.assertEqual(
            ModelGateway._validate_relation_items(
                [{"user_a": "u1", "user_b": "u2", "relation": "同好"}]
            ),
            validate_relation_items([{"user_a": "u1", "user_b": "u2", "relation": "同好"}]),
        )
        mem = {
            "category": "偏好",
            "content": "喜欢喝美式",
            "share_in_group": False,
            "event_mmdd": None,
            "ttl_days": 30,
        }
        self.assertEqual(
            ModelGateway._validate_memory_items([mem]),
            validate_memory_items([mem]),
        )
        with self.assertRaises(ValueError):
            validate_memory_items([{**mem, "ttl_days": True}])
        with self.assertRaises(ValueError):
            ensure_structured_response_completed(LLMResponse(text="{", finish_reason="MAX_TOKENS"))
        with self.assertRaises(ValueError):
            ModelGateway._ensure_structured_response_completed(
                LLMResponse(text="{", finish_reason="LENGTH")
            )

    async def test_route_stats_only_accumulates_chat_task_type_not_nested_non_chat_calls(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            primary = _StubProvider(
                "gemini",
                "primary-chat",
                generate_outcomes=[
                    # Round 1 chat -> tool call (primary succeeds: 100 in / 20 out)
                    LLMResponse(
                        text="",
                        tool_calls=(
                            ToolCall(
                                name="search_memory",
                                arguments={"query": "近况"},
                                call_id="c1",
                            ),
                        ),
                        provider="gemini",
                        model="primary-chat",
                        usage={"prompt_token_count": 100, "candidates_token_count": 20},
                    ),
                    # Nested summary call triggered inside tool_executor -> primary fails so fallback runs!
                    ProviderError(
                        "timeout",
                        "primary summary timeout",
                        provider="gemini",
                        model="primary-chat",
                        capability=ProviderCapability.CHAT,
                    ),
                    # Round 2 chat -> final reply (primary succeeds: 60 in / 15 out)
                    LLMResponse(
                        text="最终回复",
                        provider="gemini",
                        model="primary-chat",
                        usage={"prompt_token_count": 60, "candidates_token_count": 15},
                    ),
                ],
            )
            fallback = _StubProvider(
                "openai_compat",
                "fallback-summary",
                generate_outcomes=[
                    # Fallback serves ONLY the nested non-chat summary call (900 in / 300 out)
                    LLMResponse(
                        text="嵌套总结结果",
                        provider="openai_compat",
                        model="fallback-summary",
                        usage={"prompt_token_count": 900, "candidates_token_count": 300},
                    ),
                ],
            )
            gateway, store, _ = self._make_gateway(Path(td), primary=primary, fallback=fallback)
            try:
                nested_summary_seen: list[str] = []

                async def _tool_exec(call: ToolCallRequest) -> dict[str, Any]:
                    del call
                    # Non-chat call running inside active chat turn must NOT pollute route_stats
                    summary_text = await gateway.summarize_chat(
                        messages=[_stored_msg("背景消息")],
                        scope_label="测试群",
                    )
                    nested_summary_seen.append(summary_text)
                    return {"ok": True, "summary": summary_text}

                result = await gateway.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="甲",
                    current_content="帮我查一下",
                    tool_executor=_tool_exec,
                )

                self.assertEqual(nested_summary_seen, ["嵌套总结结果"])
                self.assertIsInstance(result, ChatReplyResult)
                self.assertFalse(result.failed)
                self.assertEqual(result.text, "最终回复")
                # Must reflect ONLY the two task_type="chat" calls on primary (100+60, 20+15)
                self.assertFalse(result.fallback_used)
                self.assertEqual(result.provider_slot, "primary")
                self.assertEqual(result.route_name, "gemini")
                self.assertEqual(result.tokens_in, 160)
                self.assertEqual(result.tokens_out, 35)
            finally:
                store.close()

    async def test_chat_three_stage_helpers_defer_timeout_and_error_suppression(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            primary = _StubProvider(
                "gemini",
                "primary-chat",
                generate_outcomes=[
                    LLMResponse(
                        text="",
                        tool_calls=(ToolCall(name="feed_bot", arguments={"food": "猫条"}),),
                        provider="gemini",
                        model="primary-chat",
                        usage={"prompt_token_count": 30, "candidates_token_count": 10},
                    ),
                ],
            )
            gateway, store, reporter = self._make_gateway(Path(td), primary=primary)
            try:
                tpl = gateway._templates()
                prepared = assemble_chat_request(
                    gateway,
                    tpl=tpl,
                    recent_messages=[],
                    current_sender="主人",
                    current_content="吃猫条",
                    current_sender_is_owner=True,
                    is_private=True,
                )
                self.assertEqual(prepared.priority, BudgetPriority.OWNER_DM)

                async def _defer_exec(_call: ToolCallRequest) -> dict[str, Any]:
                    return {"_defer": True}

                loop_out = await run_chat_tool_rounds(
                    gateway,
                    prepared,
                    tool_executor=_defer_exec,
                    max_tool_rounds=2,
                    tpl=tpl,
                    started_at=0.0,
                )
                self.assertEqual(len(loop_out.tool_calls), 1)
                self.assertEqual(loop_out.tool_calls[0].name, "feed_bot")

                # resolve_chat_reply_result backfills route_stats when not recorded
                stats: dict[str, Any] = {
                    "used_fallback": False,
                    "route_name": "",
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "recorded": False,
                }
                resolved = resolve_chat_reply_result(
                    gateway,
                    response=loop_out.response,
                    reply="",
                    tool_calls=[],
                    thinking_level=prepared.thinking_level,
                    latency_sec=0.1,
                    route_stats=stats,
                    tpl=tpl,
                )
                self.assertEqual(resolved.structured_failure, "empty_reply")
                self.assertEqual(resolved.tokens_in, 30)
                self.assertEqual(resolved.tokens_out, 10)
                self.assertEqual(resolved.route_name, "gemini")

                # handle_chat_reply_error respects suppressed predicate (0 error logs written)
                err_res = handle_chat_reply_error(
                    gateway,
                    RuntimeError("stale call"),
                    chat_thinking_level="low",
                    latency_sec=0.2,
                    session_id="qq:dm:10001",
                    should_notify_error=lambda: False,
                    route_stats=stats,
                    tpl=tpl,
                )
                self.assertTrue(err_res.failed)
                self.assertTrue(err_res.error_fallback_text)
                self.assertEqual(reporter.total_errors, 0)
            finally:
                store.close()

    async def test_domain_tasks_vision_summary_extraction_web_search_and_embedding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            primary = _StubProvider(
                "gemini",
                "primary-model",
                generate_outcomes=[
                    LLMResponse(text="一只橘猫趴在键盘上", provider="gemini", model="m-vis"),
                    LLMResponse(text="群里聊了晚饭和游戏", provider="gemini", model="m-sum"),
                    LLMResponse(text="客观事实摘要", provider="gemini", model="m-raw-search"),
                    LLMResponse(text="帮你查到啦~", provider="gemini", model="m-search"),
                    ProviderError(
                        "network_error",
                        "search down",
                        provider="gemini",
                        model="m-search",
                        capability=ProviderCapability.WEB_SEARCH,
                    ),
                ],
                embed_outcomes=[
                    EmbeddingResponse(
                        vectors=((0.1, 0.2), (0.3, 0.4)),
                        provider="gemini",
                        model="m-emb",
                    ),
                    EmbeddingResponse(
                        vectors=((0.1, 0.2),),  # length mismatch -> None
                        provider="gemini",
                        model="m-emb",
                    ),
                ],
            )
            gateway, store, reporter = self._make_gateway(Path(td), primary=primary)
            try:
                # 1) describe_images
                self.assertEqual(await gateway.describe_images([]), "")
                img = PreparedImage(data=b"fake-jpg", mime_type="image/jpeg")
                caption = await gateway.describe_images([img], session_id="qq:group:100001")
                self.assertEqual(caption, "一只橘猫趴在键盘上")
                self.assertEqual(primary.generate_requests[0].thinking_level, "minimal")

                # 2) summarize_chat
                empty_summary = await gateway.summarize_chat(messages=[], scope_label="测试群")
                self.assertIn("测试群", empty_summary)
                prompt_text = build_chat_summary_prompt(
                    [_stored_msg("今晚吃火锅")], scope_label="测试群", is_private=False
                )
                self.assertIn("【测试群】的群聊记录（共 1 条）", prompt_text)
                summary = await gateway.summarize_chat(
                    messages=[_stored_msg("今晚吃火锅")], scope_label="测试群"
                )
                self.assertEqual(summary, "群里聊了晚饭和游戏")

                # 3) search_online: raw_context_mode success, interactive success, raw_context_mode error (silent)
                raw_res = await gateway.search_online(query="最新动态", raw_context_mode=True)
                self.assertEqual(raw_res, "客观事实摘要")
                interactive_res = await gateway.search_online(
                    query="最新动态", speaker_card="群友甲", is_private=False
                )
                self.assertEqual(interactive_res, "帮你查到啦~")
                silent_err = await gateway.search_online(query="失败查询", raw_context_mode=True)
                self.assertEqual(silent_err, "")
                self.assertEqual(reporter.total_errors, 0)

                # 4) embed_texts
                self.assertEqual(await gateway.embed_texts([]), [])
                vecs = await gateway.embed_texts(["a", "b"])
                self.assertEqual(vecs, [[0.1, 0.2], [0.3, 0.4]])
                self.assertIsNone(await gateway.embed_texts(["a", "b"]))

                # 5) extraction helpers & empty short-circuits
                self.assertEqual(
                    await gateway.extract_profiles_and_relations(
                        messages=[], existing_profiles=[], existing_relations=[]
                    ),
                    {"profiles": [], "relations": []},
                )
                self.assertEqual(
                    await gateway.extract_owner_memories(
                        messages=[], existing_memories=[], current_time_str="2027-01-02 10:00"
                    ),
                    [],
                )
                self.assertEqual(format_existing_owner_memories([]), "（暂无）")
                formatted_mem = format_existing_owner_memories(
                    [
                        OwnerMemory(
                            id=1,
                            owner_id="qq:user:10001",
                            category="纪念日",
                            content="生日",
                            share_in_group=False,
                            event_mmdd="05-01",
                            expires_at=None,
                            created_at=1,
                            updated_at=1,
                        )
                    ]
                )
                self.assertIn("[纪念日](05-01) 生日（仅私聊）", formatted_mem)

                # 6) Budget exceeded in vision/search updates last_budget_decision cleanly
                blocked = BudgetDecision(
                    allowed=False,
                    reason="daily_limit_exceeded",
                    claim_id="test.claim.blocked",
                    local_date="2027-01-02",
                    remaining_tokens=0,
                )

                async def _raise_budget(*args: Any, **kwargs: Any) -> Any:
                    del args, kwargs
                    raise TokenBudgetExceeded(blocked)

                gateway._generate_content = _raise_budget  # type: ignore[method-assign]
                self.assertEqual(await gateway.describe_images([img]), "")
                self.assertIs(gateway.last_budget_decision, blocked)
                self.assertEqual(await gateway.search_online(query="q", raw_context_mode=True), "")
                res_chat = await gateway.chat_reply_with_tools(
                    recent_messages=[], current_sender="甲", current_content="你好"
                )
                self.assertEqual(res_chat.budget_blocked_reason, "daily_limit_exceeded")
                self.assertEqual(res_chat.structured_failure, "budget_blocked")
            finally:
                store.close()

    async def test_extraction_local_validation_errors_report_without_dirty_data(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            primary = _StubProvider(
                "gemini",
                "bg-model",
                generate_outcomes=[
                    LLMResponse(
                        text='{"profiles": [{"user_id": 123, "traits": "bad"}], "relations": []}',
                        raw_json={"profiles": [{"user_id": 123, "traits": "bad"}], "relations": []},
                        provider="gemini",
                        model="bg-model",
                    ),
                ],
            )
            gateway, store, reporter = self._make_gateway(Path(td), primary=primary)
            try:
                out = await gateway.extract_profiles_and_relations(
                    messages=[_stored_msg()],
                    existing_profiles=[
                        UserProfile(
                            session_id="qq:group:100001",
                            user_id="qq:user:20001",
                            nickname="群友甲",
                            traits="爱笑",
                            memo="",
                            updated_at=1,
                        )
                    ],
                    existing_relations=[
                        UserRelation(
                            session_id="qq:group:100001",
                            user_a="qq:user:20001",
                            user_b="qq:user:20002",
                            nick_a="群友甲",
                            nick_b="群友乙",
                            relation="搭档",
                            updated_at=1,
                        )
                    ],
                )
                self.assertIsNone(out)
                self.assertEqual(reporter.total_errors, 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
