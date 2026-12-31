"""ProviderRouter 8 能力矩阵、按能力熔断冷却、单探针回切与脱敏遥测测试（零 sleep）。"""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import Awaitable, Callable, Sequence
from types import SimpleNamespace
from typing import Any

import httpx

import tests  # noqa: F401
from core.llm_providers import (
    ALL_PROVIDER_CAPABILITIES,
    NON_RETRYABLE_ERROR_CATEGORIES,
    CircuitState,
    EmbeddingResponse,
    GeminiProvider,
    LLMRequest,
    LLMResponse,
    ModelSlot,
    OpenAICompatProvider,
    ProviderCapabilities,
    ProviderCapability,
    ProviderError,
    ProviderMessage,
    ProviderPart,
    ProviderRouter,
    RoutedProviderError,
    create_llm_router,
)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _StubProvider:
    """只实现中性 LLMProvider 协议的离线测试替身。"""

    def __init__(
        self,
        name: str,
        *,
        capabilities: ProviderCapabilities | None = None,
        generate_handler: Callable[[LLMRequest], Awaitable[LLMResponse]] | None = None,
        embed_handler: Callable[[Sequence[str], str, int], Awaitable[EmbeddingResponse]]
        | None = None,
    ) -> None:
        self._name = name
        self._capabilities = capabilities or ProviderCapabilities(
            supports_chat=True,
            supports_web_search=True,
            supports_vision=True,
            supports_structured_schema=True,
            supports_tools=True,
            supports_embeddings=True,
            supports_thinking=True,
            supports_prefix_cache=True,
        )
        self._generate_handler = generate_handler
        self._embed_handler = embed_handler
        self.generate_calls: list[LLMRequest] = []
        self.embed_calls: list[tuple[tuple[str, ...], str, int]] = []
        self.close_count = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._capabilities

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.generate_calls.append(request)
        if self._generate_handler is not None:
            return await self._generate_handler(request)
        return LLMResponse(
            text=f"ok:{self._name}",
            usage={"prompt_token_count": 5, "candidates_token_count": 3},
            provider=self._name,
            model=f"{self._name}:{request.model_slot}",
        )

    async def embed(
        self,
        texts: Sequence[str],
        *,
        model: str = "",
        output_dim: int = 768,
        task_type: str = "RETRIEVAL_DOCUMENT",
        model_slot: ModelSlot | str = ModelSlot.EMBEDDING,
    ) -> EmbeddingResponse:
        del task_type, model_slot
        self.embed_calls.append((tuple(texts), model, output_dim))
        if self._embed_handler is not None:
            return await self._embed_handler(texts, model, output_dim)
        return EmbeddingResponse(
            vectors=tuple((0.5,) * output_dim for _ in texts),
            usage={"prompt_token_count": 4},
            provider=self._name,
            model=f"{self._name}:embed",
        )

    async def aclose(self) -> None:
        self.close_count += 1


def _chat_request(
    *,
    model: str = "",
    capability: ProviderCapability | None = None,
    model_slot: ModelSlot = ModelSlot.CHAT,
    use_web_search: bool = False,
    response_schema: dict[str, object] | None = None,
) -> LLMRequest:
    return LLMRequest(
        model=model,
        messages=(ProviderMessage("user", (ProviderPart(text="hello"),)),),
        capability=capability,
        model_slot=model_slot,
        use_web_search=use_web_search,
        response_schema=response_schema,
    )


class TestProviderRouterFailover(unittest.IsolatedAsyncioTestCase):
    async def test_per_capability_isolation_cooldown_and_switchback_without_sleep(self) -> None:
        clock = _FakeClock()
        primary_should_fail = True

        async def primary_gen(req: LLMRequest) -> LLMResponse:
            if req.effective_capability() is ProviderCapability.CHAT and primary_should_fail:
                raise ProviderError("server_error", "upstream 503", capability="chat")
            return LLMResponse(
                text="primary-ok",
                usage={"prompt_token_count": 10, "candidates_token_count": 5},
                provider="gemini",
                model="gemini-chat",
            )

        primary = _StubProvider("gemini", generate_handler=primary_gen)
        fallback = _StubProvider("openai_compat")
        router = ProviderRouter(
            primary=primary,
            fallback=fallback,
            failure_threshold=2,
            cooldown_seconds=60.0,
            clock=clock,
        )

        # 第一次失败：切备用成功，记录两条尝试，主失败计数=1（未熔断）
        res1 = await router.route_generate(_chat_request(model="gemini-2.5-flash"))
        self.assertTrue(res1.used_fallback)
        self.assertEqual(res1.response.provider, "openai_compat")
        self.assertEqual(len(res1.attempts), 2)
        self.assertFalse(res1.attempts[0].succeeded)
        self.assertEqual(res1.attempts[0].provider, "gemini")
        self.assertEqual(res1.attempts[0].error_category, "server_error")
        self.assertTrue(res1.attempts[1].succeeded)
        self.assertEqual(res1.attempts[1].provider, "openai_compat")
        # 绝不向备用透传主 Provider 的显式 Gemini 模型名
        self.assertEqual(fallback.generate_calls[0].model, "")
        snap1 = router.get_circuit_state("gemini", ProviderCapability.CHAT)
        self.assertEqual(snap1.state, CircuitState.CLOSED)
        self.assertEqual(snap1.consecutive_failures, 1)

        # 第二次失败：达到阈值 2，打开 ("gemini", "chat") 熔断；备用成功不清空主计数
        res2 = await router.route_generate(_chat_request())
        self.assertTrue(res2.used_fallback)
        snap2 = router.get_circuit_state("gemini", ProviderCapability.CHAT)
        self.assertEqual(snap2.state, CircuitState.OPEN)
        self.assertEqual(snap2.consecutive_failures, 2)

        # 冷却期内 chat 直接跳过主 Provider，不触发主调用
        primary_calls_before = len(primary.generate_calls)
        clock.advance(30.0)
        res3 = await router.route_generate(_chat_request())
        self.assertTrue(res3.used_fallback)
        self.assertEqual(len(primary.generate_calls), primary_calls_before)
        self.assertEqual(len(res3.attempts), 1)
        self.assertTrue(res3.attempts[0].is_fallback)

        # 能力隔离：("gemini", "vision") 仍保持 CLOSED，直接命中主 Provider
        vision_req = LLMRequest(
            messages=(
                ProviderMessage(
                    "user",
                    (ProviderPart(kind="image", data=b"img", mime_type="image/jpeg"),),
                ),
            ),
            capability=ProviderCapability.VISION,
        )
        vision_res = await router.route_generate(vision_req)
        self.assertFalse(vision_res.used_fallback)
        self.assertEqual(vision_res.response.provider, "gemini")
        self.assertEqual(
            router.get_circuit_state("gemini", ProviderCapability.VISION).state,
            CircuitState.CLOSED,
        )

        # 冷却期满 60s：主恢复后单探针成功，自动回切并关闭熔断
        clock.advance(30.0)
        primary_should_fail = False
        res4 = await router.route_generate(_chat_request())
        self.assertFalse(res4.used_fallback)
        self.assertEqual(res4.response.text, "primary-ok")
        self.assertTrue(res4.attempts[0].is_probe)
        snap4 = router.get_circuit_state("gemini", ProviderCapability.CHAT)
        self.assertEqual(snap4.state, CircuitState.CLOSED)
        self.assertEqual(snap4.consecutive_failures, 0)

    async def test_half_open_allows_only_one_concurrent_probe_and_reopens_on_fail(self) -> None:
        clock = _FakeClock()
        probe_entered = asyncio.Event()
        release_probe = asyncio.Event()
        primary_mode = "fail_fast"

        async def primary_gen(req: LLMRequest) -> LLMResponse:
            if primary_mode == "fail_fast":
                raise ProviderError("timeout", "timed out")
            probe_entered.set()
            await release_probe.wait()
            raise ProviderError("timeout", "probe still failing")

        primary = _StubProvider("gemini", generate_handler=primary_gen)
        fallback = _StubProvider("openai_compat")
        router = ProviderRouter(
            primary=primary,
            fallback=fallback,
            failure_threshold=1,
            cooldown_seconds=60.0,
            clock=clock,
        )

        # 1 次失败即打开熔断
        await router.route_generate(_chat_request())
        self.assertEqual(
            router.get_circuit_state("gemini", ProviderCapability.CHAT).state,
            CircuitState.OPEN,
        )

        # 冷却结束进入 half_open，同时发出 3 个并发请求：仅 1 个探测主，另外 2 个直走备用
        clock.advance(60.0)
        primary_mode = "slow_probe_fail"
        primary_calls_before = len(primary.generate_calls)

        task1 = asyncio.create_task(router.route_generate(_chat_request()))
        await probe_entered.wait()
        self.assertEqual(
            router.get_circuit_state("gemini", ProviderCapability.CHAT).state,
            CircuitState.HALF_OPEN,
        )
        self.assertTrue(router.get_circuit_state("gemini", ProviderCapability.CHAT).probe_in_flight)

        res2, res3 = await asyncio.gather(
            router.route_generate(_chat_request()),
            router.route_generate(_chat_request()),
        )
        self.assertTrue(res2.used_fallback)
        self.assertTrue(res3.used_fallback)
        self.assertEqual(len(primary.generate_calls), primary_calls_before + 1)

        # 释放探针并失败：应立即重新打开熔断并重置冷却计时
        release_probe.set()
        res1 = await task1
        self.assertTrue(res1.used_fallback)
        self.assertEqual(len(res1.attempts), 2)
        self.assertTrue(res1.attempts[0].is_probe)
        reopened = router.get_circuit_state("gemini", ProviderCapability.CHAT)
        self.assertEqual(reopened.state, CircuitState.OPEN)
        self.assertFalse(reopened.probe_in_flight)
        self.assertEqual(reopened.opened_at, clock.now)

    async def test_unsupported_capability_fails_over_without_opening_primary_circuit(self) -> None:
        clock = _FakeClock()
        compat_caps = ProviderCapabilities(
            supports_chat=True,
            supports_web_search=False,
            supports_vision=True,
            supports_structured_schema=True,
            supports_tools=True,
            supports_embeddings=True,
            supports_thinking=False,
            supports_prefix_cache=False,
        )
        primary = _StubProvider("openai_compat", capabilities=compat_caps)
        fallback = _StubProvider("gemini")
        router = ProviderRouter(
            primary=primary,
            fallback=fallback,
            failure_threshold=1,
            cooldown_seconds=60.0,
            clock=clock,
        )

        for _ in range(3):
            res = await router.route_generate(_chat_request(use_web_search=True))
            self.assertTrue(res.used_fallback)
            self.assertEqual(res.response.provider, "gemini")
            self.assertEqual(res.attempts[0].error_category, "unsupported_capability")
            self.assertEqual(len(primary.generate_calls), 0)

        # unsupported_capability 绝不打开主 Provider 熔断
        for cap in (ProviderCapability.WEB_SEARCH, ProviderCapability.CHAT):
            snap = router.get_circuit_state("openai_compat", cap)
            self.assertEqual(snap.state, CircuitState.CLOSED)
            self.assertEqual(snap.consecutive_failures, 0)

    async def test_non_retryable_errors_never_failover_or_open_circuit(self) -> None:
        for category in sorted(NON_RETRYABLE_ERROR_CATEGORIES):

            async def fail_non_retryable(req: LLMRequest, cat: str = category) -> LLMResponse:
                raise ProviderError(cat, f"non-retryable {cat}")

            primary = _StubProvider("gemini", generate_handler=fail_non_retryable)
            fallback = _StubProvider("openai_compat")
            router = ProviderRouter(primary=primary, fallback=fallback, failure_threshold=1)

            with self.assertRaises(RoutedProviderError) as ctx:
                await router.route_generate(_chat_request())
            self.assertEqual(ctx.exception.category, category)
            self.assertFalse(ctx.exception.retryable)
            self.assertEqual(len(fallback.generate_calls), 0)
            self.assertEqual(len(ctx.exception.attempts), 1)
            snap = router.get_circuit_state("gemini", ProviderCapability.CHAT)
            self.assertEqual(snap.state, CircuitState.CLOSED)
            self.assertEqual(snap.consecutive_failures, 0)

    async def test_structured_validation_failure_fails_closed_without_free_text_fallback(
        self,
    ) -> None:
        async def bad_structured(req: LLMRequest) -> LLMResponse:
            raise ProviderError("schema_validation", "missing required field")

        primary = _StubProvider("gemini", generate_handler=bad_structured)
        fallback = _StubProvider("openai_compat", generate_handler=bad_structured)
        router = ProviderRouter(primary=primary, fallback=fallback, failure_threshold=2)

        with self.assertRaises(RoutedProviderError) as ctx:
            await router.route_generate(
                _chat_request(
                    capability=ProviderCapability.BACKGROUND_STRUCTURED,
                    model_slot=ModelSlot.BACKGROUND,
                    response_schema={"type": "OBJECT", "required": ["ok"]},
                )
            )
        self.assertEqual(ctx.exception.category, "schema_validation")
        self.assertEqual(len(ctx.exception.attempts), 2)
        self.assertEqual(
            [attempt.provider for attempt in ctx.exception.attempts],
            ["gemini", "openai_compat"],
        )

    async def test_failed_attempts_record_resolved_models_on_primary_and_fallback(self) -> None:
        class FailingModels:
            async def generate_content(self, **kwargs: Any) -> Any:
                raise TimeoutError("primary timed out")

            async def embed_content(self, **kwargs: Any) -> Any:
                raise TimeoutError("primary embed timed out")

        async def fail_http(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": {"message": "upstream down"}})

        primary = GeminiProvider(
            SimpleNamespace(
                gemini_model="gemini-chat-slot",
                bg_model="gemini-bg-slot",
                gemini_embedding_model="gemini-embed-slot",
            ),
            client_getter=lambda: SimpleNamespace(aio=SimpleNamespace(models=FailingModels())),
        )
        fallback = OpenAICompatProvider(
            base_url="http://mock",
            model="compat-chat-slot",
            bg_model="compat-bg-slot",
            embedding_model="compat-embed-slot",
            transport=httpx.MockTransport(fail_http),
        )
        router = ProviderRouter(primary=primary, fallback=fallback, failure_threshold=2)

        with self.assertRaises(RoutedProviderError) as gen_ctx:
            await router.route_generate(
                _chat_request(
                    capability=ProviderCapability.BACKGROUND_STRUCTURED,
                    model_slot=ModelSlot.BACKGROUND,
                )
            )
        self.assertEqual(len(gen_ctx.exception.attempts), 2)
        self.assertEqual(gen_ctx.exception.attempts[0].provider, "gemini")
        self.assertEqual(gen_ctx.exception.attempts[0].model, "gemini-bg-slot")
        self.assertEqual(gen_ctx.exception.attempts[1].provider, "openai_compat")
        self.assertEqual(gen_ctx.exception.attempts[1].model, "compat-bg-slot")
        self.assertEqual(gen_ctx.exception.model, "compat-bg-slot")

        with self.assertRaises(RoutedProviderError) as emb_ctx:
            await router.route_embed(["hello"], output_dim=4)
        self.assertEqual(len(emb_ctx.exception.attempts), 2)
        self.assertEqual(emb_ctx.exception.attempts[0].provider, "gemini")
        self.assertEqual(emb_ctx.exception.attempts[0].model, "gemini-embed-slot")
        self.assertEqual(emb_ctx.exception.attempts[1].provider, "openai_compat")
        self.assertEqual(emb_ctx.exception.attempts[1].model, "compat-embed-slot")
        self.assertEqual(emb_ctx.exception.model, "compat-embed-slot")

        await router.aclose()

    async def test_embed_failover_tracks_both_attempts_and_does_not_leak_model(self) -> None:
        async def fail_embed(
            texts: Sequence[str], model: str, output_dim: int
        ) -> EmbeddingResponse:
            raise ProviderError("embedding_dimension", "wrong dim", capability="embedding")

        primary = _StubProvider("gemini", embed_handler=fail_embed)
        fallback = _StubProvider("openai_compat")
        router = ProviderRouter(primary=primary, fallback=fallback, failure_threshold=2)

        result = await router.route_embed(
            ["hello"],
            model="gemini-embedding-001",
            output_dim=4,
        )
        self.assertTrue(result.used_fallback)
        self.assertEqual(result.response.provider, "openai_compat")
        self.assertEqual(result.response.vectors, ((0.5, 0.5, 0.5, 0.5),))
        self.assertEqual(len(result.attempts), 2)
        self.assertEqual(result.attempts[0].error_category, "embedding_dimension")
        self.assertTrue(result.attempts[1].succeeded)
        self.assertEqual(fallback.embed_calls[0][1], "")

    async def test_idempotent_aclose_and_factory_validation(self) -> None:
        primary = _StubProvider("gemini")
        fallback = _StubProvider("openai_compat")
        router = ProviderRouter(primary=primary, fallback=fallback)
        await router.aclose()
        await router.aclose()
        self.assertEqual(primary.close_count, 1)
        self.assertEqual(fallback.close_count, 1)
        for cap in ALL_PROVIDER_CAPABILITIES:
            self.assertTrue(router.capabilities.supports(cap))

        # 默认无 LLM_FALLBACK_PROVIDER 时绝不隐式创建备用
        no_fallback_cfg = SimpleNamespace(llm_provider="gemini", gemini_api_key="k")
        r_single = create_llm_router(no_fallback_cfg)
        self.assertEqual(r_single.primary_name, "gemini")
        self.assertIsNone(r_single.fallback)
        await r_single.aclose()

        # 显式备用与主相同时 fail-fast
        same_cfg = SimpleNamespace(llm_provider="gemini", llm_fallback_provider="gemini")
        with self.assertRaises(ValueError):
            create_llm_router(same_cfg)

        # 显式备用缺少必填配置时 fail-fast
        missing_compat_cfg = SimpleNamespace(
            llm_provider="gemini",
            llm_fallback_provider="openai_compat",
            openai_compat_base_url="",
            openai_compat_model="",
        )
        with self.assertRaises(ValueError):
            create_llm_router(missing_compat_cfg)

        missing_gemini_cfg = SimpleNamespace(
            llm_provider="openai_compat",
            openai_compat_base_url="http://mock",
            openai_compat_model="compat-m",
            llm_fallback_provider="gemini",
            gemini_api_key="",
        )
        with self.assertRaises(ValueError):
            create_llm_router(missing_gemini_cfg)

        # 完整显式主备配置正常构建
        full_cfg = SimpleNamespace(
            llm_provider="gemini",
            gemini_api_key="k",
            llm_fallback_provider="openai_compat",
            openai_compat_base_url="http://mock",
            openai_compat_model="compat-m",
            llm_failover_failure_threshold=3,
            llm_failover_cooldown_seconds=45,
        )
        r_dual = create_llm_router(full_cfg)
        self.assertEqual(r_dual.primary_name, "gemini")
        self.assertEqual(r_dual.fallback_name, "openai_compat")
        self.assertEqual(r_dual.failure_threshold, 3)
        self.assertEqual(r_dual.cooldown_seconds, 45.0)
        await r_dual.aclose()
        await r_dual.aclose()


if __name__ == "__main__":
    unittest.main()
