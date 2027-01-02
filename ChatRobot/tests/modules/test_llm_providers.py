"""双轨 LLM Provider 的离线中性协议、能力矩阵、错误分类与生命周期测试。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import ssl
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx

import tests  # noqa: F401
from core.config import Settings
from core.llm import ModelGateway
from core.llm_context import build_chat_prompt
from core.llm_providers import (
    ALL_PROVIDER_CAPABILITIES,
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
    ToolDefinition,
    sanitize_provider_error_message,
)
from core.llm_providers.gemini import (
    _classify_gemini_error,
    _parse_gemini_response,
)
from core.llm_providers.gemini import _extract_text as _gemini_extract_text
from core.memory import MemoryStore


def _response(payload: dict[str, Any], status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, json=payload)


class TestOpenAICompatProvider(unittest.IsolatedAsyncioTestCase):
    async def test_capability_matrix_and_slot_model_resolution(self) -> None:
        provider = OpenAICompatProvider(
            base_url="http://mock",
            model="compat-chat",
            bg_model="compat-bg",
            embedding_model="compat-embed",
        )
        caps = provider.capabilities
        self.assertEqual(provider.name, "openai_compat")
        self.assertEqual(len(ALL_PROVIDER_CAPABILITIES), 8)
        self.assertTrue(caps.supports(ProviderCapability.CHAT))
        self.assertTrue(caps.supports(ProviderCapability.BACKGROUND_STRUCTURED))
        self.assertTrue(caps.supports(ProviderCapability.VISION))
        self.assertFalse(caps.supports(ProviderCapability.WEB_SEARCH))
        self.assertTrue(caps.supports(ProviderCapability.EMBEDDING))
        self.assertFalse(caps.supports(ProviderCapability.THINKING))
        self.assertFalse(caps.supports(ProviderCapability.PREFIX_CACHE))
        self.assertTrue(caps.supports(ProviderCapability.TOOLS))
        self.assertFalse(caps.supports("unknown_cap"))
        # 历史布尔属性保持兼容
        self.assertFalse(caps.supports_web_search)
        self.assertTrue(caps.supports_vision)
        self.assertTrue(caps.supports_structured_schema)
        self.assertTrue(caps.supports_tools)
        self.assertTrue(caps.supports_embeddings)

        self.assertEqual(provider.resolve_model(ModelSlot.CHAT), "compat-chat")
        self.assertEqual(provider.resolve_model(ModelSlot.BACKGROUND), "compat-bg")
        self.assertEqual(provider.resolve_model(ModelSlot.SUMMARY), "compat-bg")
        self.assertEqual(provider.resolve_model(ModelSlot.REFLECTION), "compat-bg")
        self.assertEqual(provider.resolve_model(ModelSlot.EMBEDDING), "compat-embed")
        self.assertEqual(
            provider.resolve_model(ModelSlot.CHAT, explicit_model="override-m"),
            "override-m",
        )
        await provider.aclose()

    async def test_structured_json_fence_cached_tokens_and_schema_normalization(self) -> None:
        captured: dict[str, Any] = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return _response(
                {
                    "choices": [
                        {
                            "message": {"content": '```json\n{"ok": true}\n```'},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 12,
                        "completion_tokens": 4,
                        "prompt_tokens_details": {"cached_tokens": 7},
                    },
                }
            )

        provider = OpenAICompatProvider(
            base_url="http://mock",
            api_key="secret-key",
            model="compat-model",
            bg_model="compat-bg",
            transport=httpx.MockTransport(handler),
        )
        response = await provider.generate(
            LLMRequest(
                messages=(ProviderMessage("user", (ProviderPart(text="hello"),)),),
                system_instruction="固定前缀字节",
                thinking_level="medium",
                model_slot=ModelSlot.BACKGROUND,
                capability=ProviderCapability.BACKGROUND_STRUCTURED,
                response_schema={
                    "type": "OBJECT",
                    "properties": {"ok": {"type": "BOOLEAN"}},
                    "required": ["ok"],
                },
            )
        )
        self.assertEqual(response.raw_json, {"ok": True})
        self.assertEqual(response.model, "compat-bg")
        self.assertEqual(response.usage["cached_content_token_count"], 7)
        self.assertEqual(captured["model"], "compat-bg")
        self.assertEqual(captured["messages"][0], {"role": "system", "content": "固定前缀字节"})
        self.assertNotIn("thinking_config", captured)
        self.assertEqual(captured["response_format"]["json_schema"]["schema"]["type"], "object")
        await provider.aclose()
        await provider.aclose()

    async def test_system_instruction_preserved_even_when_system_message_present(self) -> None:
        captured: dict[str, Any] = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return _response(
                {
                    "choices": [
                        {
                            "message": {"content": "ok"},
                            "finish_reason": "stop",
                        }
                    ]
                }
            )

        provider = OpenAICompatProvider(
            base_url="http://mock",
            model="compat-chat",
            transport=httpx.MockTransport(handler),
        )
        await provider.generate(
            LLMRequest(
                messages=(
                    ProviderMessage("system", (ProviderPart(text="附加系统提示"),)),
                    ProviderMessage("user", (ProviderPart(text="hello"),)),
                ),
                system_instruction="固定人设前缀",
            )
        )
        self.assertEqual(
            captured["messages"][:2],
            [
                {"role": "system", "content": "固定人设前缀"},
                {"role": "system", "content": "附加系统提示"},
            ],
        )
        dumped = ToolDefinition(
            name="search_memory",
            description="检索记忆",
            parameters={"type": "object", "required": ["query"]},
        ).model_dump(exclude_none=True)
        self.assertEqual(dumped["name"], "search_memory")
        self.assertEqual(dumped["parameters"]["type"], "object")
        await provider.aclose()

    async def test_tools_images_and_multiturn_tool_results_are_translated(self) -> None:
        captured: dict[str, Any] = {}

        async def handler(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return _response(
                {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_99",
                                        "function": {
                                            "name": "lookup",
                                            "arguments": '{"query":"abc"}',
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
            )

        provider = OpenAICompatProvider(
            base_url="http://mock",
            model="compat-model",
            transport=httpx.MockTransport(handler),
        )
        result = await provider.generate(
            LLMRequest(
                model="compat-model",
                messages=(
                    ProviderMessage(
                        "user",
                        (
                            ProviderPart(text="look"),
                            ProviderPart(kind="image", data=b"image", mime_type="image/jpeg"),
                        ),
                    ),
                    ProviderMessage(
                        "model",
                        (
                            ProviderPart(
                                kind="tool_call",
                                name="lookup",
                                arguments={"query": "first"},
                                call_id="call_1",
                            ),
                        ),
                    ),
                    ProviderMessage(
                        "tool",
                        (
                            ProviderPart(
                                kind="tool_result",
                                name="lookup",
                                response={"ok": True, "hits": 1},
                                call_id="call_1",
                            ),
                        ),
                    ),
                ),
                tools=(ToolDefinition("lookup", "search", {"type": "object"}),),
            )
        )
        self.assertEqual(result.tool_calls[0].name, "lookup")
        self.assertEqual(result.tool_calls[0].call_id, "call_99")
        self.assertEqual(result.tool_calls[0].arguments["query"], "abc")
        self.assertEqual(captured["messages"][0]["content"][1]["type"], "image_url")
        self.assertEqual(captured["messages"][1]["role"], "assistant")
        self.assertEqual(captured["messages"][1]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(captured["messages"][2]["role"], "tool")
        self.assertEqual(captured["messages"][2]["tool_call_id"], "call_1")
        self.assertEqual(captured["tools"][0]["function"]["name"], "lookup")
        await provider.aclose()

    async def test_schema_failure_length_failure_and_unsupported_search_do_not_leak(self) -> None:
        async def missing_field(request: httpx.Request) -> httpx.Response:
            return _response(
                {
                    "choices": [
                        {
                            "message": {"content": '{"wrong": true}'},
                            "finish_reason": "stop",
                        }
                    ]
                }
            )

        provider = OpenAICompatProvider(
            base_url="http://mock",
            model="compat-model",
            transport=httpx.MockTransport(missing_field),
        )
        with self.assertRaises(ProviderError) as missing:
            await provider.generate(
                LLMRequest(
                    model="compat-model",
                    messages=(ProviderMessage("user", (ProviderPart(text="x"),)),),
                    response_schema={"type": "OBJECT", "required": ["required"]},
                )
            )
        self.assertEqual(missing.exception.category, "schema_validation")
        self.assertTrue(missing.exception.retryable)
        self.assertTrue(missing.exception.counts_toward_circuit)

        async def free_text(request: httpx.Request) -> httpx.Response:
            return _response(
                {
                    "choices": [
                        {
                            "message": {"content": "这不是 JSON 自由文本"},
                            "finish_reason": "stop",
                        }
                    ]
                }
            )

        free_text_provider = OpenAICompatProvider(
            base_url="http://mock",
            model="compat-model",
            transport=httpx.MockTransport(free_text),
        )
        with self.assertRaises(ProviderError) as invalid_json:
            await free_text_provider.generate(
                LLMRequest(
                    model="compat-model",
                    messages=(ProviderMessage("user", (ProviderPart(text="x"),)),),
                    response_schema={"type": "OBJECT", "required": ["required"]},
                )
            )
        self.assertEqual(invalid_json.exception.category, "invalid_json_response")
        self.assertNotIn("自由文本", invalid_json.exception.safe_message)
        await free_text_provider.aclose()

        async def truncated(request: httpx.Request) -> httpx.Response:
            return _response(
                {
                    "choices": [
                        {
                            "message": {"content": '{"required":'},
                            "finish_reason": "length",
                        }
                    ]
                }
            )

        truncated_provider = OpenAICompatProvider(
            base_url="http://mock",
            model="compat-model",
            transport=httpx.MockTransport(truncated),
        )
        with self.assertRaises(ProviderError) as truncated_error:
            await truncated_provider.generate(
                LLMRequest(
                    model="compat-model",
                    messages=(ProviderMessage("user", (ProviderPart(text="x"),)),),
                    response_schema={"type": "OBJECT", "required": ["required"]},
                )
            )
        self.assertEqual(truncated_error.exception.category, "truncated_output")
        await truncated_provider.aclose()
        with self.assertRaises(ProviderError) as unsupported:
            await provider.generate(
                LLMRequest(
                    model="compat-model",
                    messages=(ProviderMessage("user", (ProviderPart(text="x"),)),),
                    use_web_search=True,
                )
            )
        self.assertEqual(unsupported.exception.category, "unsupported_capability")
        self.assertTrue(unsupported.exception.retryable)
        self.assertFalse(unsupported.exception.counts_toward_circuit)
        self.assertEqual(unsupported.exception.capability, ProviderCapability.WEB_SEARCH.value)
        await provider.aclose()

    async def test_http_error_taxonomy_and_embedding_dimension_failures_are_typed(self) -> None:
        for status_code, expected_category, expected_retryable in (
            (401, "auth_error", False),
            (403, "permission_denied", False),
            (400, "invalid_request", False),
            (429, "rate_limit", True),
            (503, "server_error", True),
        ):

            async def handler(request: httpx.Request, code: int = status_code) -> httpx.Response:
                return _response(
                    {"error": {"message": "Bearer sk-secret-token-body"}},
                    status_code=code,
                )

            provider = OpenAICompatProvider(
                base_url="http://mock",
                model="compat-model",
                transport=httpx.MockTransport(handler),
            )
            with self.assertRaises(ProviderError) as ctx:
                await provider.generate(
                    LLMRequest(
                        model="compat-model",
                        messages=(ProviderMessage("user", (ProviderPart(text="x"),)),),
                    )
                )
            self.assertEqual(ctx.exception.category, expected_category)
            self.assertEqual(ctx.exception.retryable, expected_retryable)
            self.assertNotIn("sk-secret", ctx.exception.safe_message)
            await provider.aclose()

        async def bad_embedding(request: httpx.Request) -> httpx.Response:
            return _response({"data": [{"embedding": [0.1, 0.2]}], "usage": {"prompt_tokens": 2}})

        provider = OpenAICompatProvider(
            base_url="http://mock",
            model="compat-model",
            transport=httpx.MockTransport(bad_embedding),
        )
        with self.assertRaises(ProviderError) as dimension:
            await provider.embed(["x"], model="embedding-model", output_dim=3)
        self.assertEqual(dimension.exception.category, "embedding_dimension")
        self.assertEqual(dimension.exception.capability, ProviderCapability.EMBEDDING.value)
        await provider.aclose()

    async def test_gemini_provider_neutral_generate_embed_and_capabilities(self) -> None:
        captured: list[dict[str, Any]] = []
        response = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[
                            SimpleNamespace(text="内部思考", thought=True),
                            SimpleNamespace(text="中性回复", thought=False),
                            SimpleNamespace(
                                function_call=SimpleNamespace(
                                    name="search_memory",
                                    args={"query": "小鱼干"},
                                )
                            ),
                        ]
                    ),
                    finish_reason="STOP",
                )
            ],
            usage_metadata=SimpleNamespace(
                prompt_token_count=10,
                cached_content_token_count=4,
                candidates_token_count=6,
                thoughts_token_count=3,
            ),
        )
        embed_response = SimpleNamespace(
            embeddings=[SimpleNamespace(values=[0.1, 0.2, 0.3])],
            usage_metadata=SimpleNamespace(prompt_token_count=5),
        )

        class Models:
            async def generate_content(self, **kwargs: Any) -> Any:
                captured.append(kwargs)
                return response

            async def embed_content(self, **kwargs: Any) -> Any:
                captured.append(kwargs)
                return embed_response

        fake_client = SimpleNamespace(aio=SimpleNamespace(models=Models()))
        settings = SimpleNamespace(
            gemini_api_key="unused",
            gemini_model="gemini-chat-model",
            bg_model="gemini-bg-model",
            reflection_model="gemini-reflection-model",
            summary_model="gemini-summary-model",
            gemini_embedding_model="gemini-embed-model",
        )
        provider = GeminiProvider(settings, client_getter=lambda: fake_client)
        for cap in ALL_PROVIDER_CAPABILITIES:
            self.assertTrue(provider.capabilities.supports(cap))
        self.assertEqual(provider.name, "gemini")
        self.assertEqual(provider.resolve_model(ModelSlot.CHAT), "gemini-chat-model")
        self.assertEqual(provider.resolve_model(ModelSlot.BACKGROUND), "gemini-bg-model")
        self.assertEqual(provider.resolve_model(ModelSlot.REFLECTION), "gemini-reflection-model")
        self.assertEqual(provider.resolve_model(ModelSlot.SUMMARY), "gemini-summary-model")
        self.assertEqual(provider.resolve_model(ModelSlot.EMBEDDING), "gemini-embed-model")
        fallback_refl_provider = GeminiProvider(
            SimpleNamespace(gemini_model="gemini-chat-model", bg_model="gemini-bg-model")
        )
        self.assertEqual(
            fallback_refl_provider.resolve_model(ModelSlot.REFLECTION),
            "gemini-bg-model",
        )

        neutral = await provider.generate(
            LLMRequest(
                messages=(
                    ProviderMessage(
                        "user",
                        (
                            ProviderPart(text="帮我查一下"),
                            ProviderPart(kind="image", data=b"\x89PNG", mime_type="image/png"),
                        ),
                    ),
                    ProviderMessage(
                        "model",
                        (
                            ProviderPart(
                                kind="tool_call",
                                name="search_memory",
                                arguments={"query": "旧"},
                            ),
                        ),
                    ),
                    ProviderMessage(
                        "tool",
                        (
                            ProviderPart(
                                kind="tool_result",
                                name="search_memory",
                                response={"ok": True, "result": "找到一条"},
                            ),
                        ),
                    ),
                ),
                system_instruction="固定人设前缀",
                thinking_level="low",
                max_output_tokens=1024,
                tools=(
                    ToolDefinition(
                        name="search_memory",
                        description="搜索记忆",
                        parameters={
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                            "required": ["query"],
                        },
                    ),
                ),
                use_web_search=True,
                model_slot=ModelSlot.CHAT,
            )
        )
        self.assertEqual(neutral.text, "中性回复")
        self.assertEqual(neutral.provider, "gemini")
        self.assertEqual(neutral.model, "gemini-chat-model")
        self.assertEqual(neutral.thoughts_token_count, 3)
        self.assertEqual(neutral.usage["cached_content_token_count"], 4)
        self.assertEqual(len(neutral.tool_calls), 1)
        self.assertEqual(neutral.tool_calls[0].name, "search_memory")
        self.assertEqual(neutral.tool_calls[0].arguments, {"query": "小鱼干"})

        gen_call = captured[0]
        self.assertEqual(gen_call["model"], "gemini-chat-model")
        self.assertEqual(gen_call["config"].system_instruction, "固定人设前缀")
        self.assertIsNotNone(gen_call["config"].thinking_config)
        self.assertEqual(len(gen_call["config"].tools), 2)

        emb = await provider.embed(["你好"], output_dim=3)
        self.assertEqual(emb.provider, "gemini")
        self.assertEqual(emb.model, "gemini-embed-model")
        self.assertEqual(emb.vectors, ((0.1, 0.2, 0.3),))
        await provider.aclose()

    async def test_gemini_structured_validation_and_error_sanitization(self) -> None:
        class BrokenModels:
            def __init__(self, payload: Any) -> None:
                self.payload = payload

            async def generate_content(self, **kwargs: Any) -> Any:
                if isinstance(self.payload, BaseException):
                    raise self.payload
                return self.payload

        bad_json_resp = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(parts=[SimpleNamespace(text="自由文本非JSON")]),
                    finish_reason="STOP",
                )
            ]
        )
        provider = GeminiProvider(
            SimpleNamespace(gemini_model="gemini-m", bg_model="gemini-bg"),
            client_getter=lambda: SimpleNamespace(
                aio=SimpleNamespace(models=BrokenModels(bad_json_resp))
            ),
        )
        with self.assertRaises(ProviderError) as invalid:
            await provider.generate(
                LLMRequest(
                    messages=(ProviderMessage("user", (ProviderPart(text="extract"),)),),
                    response_schema={"type": "OBJECT", "required": ["ok"]},
                    model_slot=ModelSlot.BACKGROUND,
                )
            )
        self.assertEqual(invalid.exception.category, "invalid_json_response")
        self.assertEqual(invalid.exception.model, "gemini-bg")
        self.assertNotIn("自由文本", invalid.exception.safe_message)

        secret_exc = RuntimeError("401 UNAUTHENTICATED api_key=AIzaSySecretKeyValue12345")
        auth_provider = GeminiProvider(
            SimpleNamespace(gemini_model="gemini-m"),
            client_getter=lambda: SimpleNamespace(
                aio=SimpleNamespace(models=BrokenModels(secret_exc))
            ),
        )
        with self.assertRaises(ProviderError) as auth_err:
            await auth_provider.generate(
                LLMRequest(messages=(ProviderMessage("user", (ProviderPart(text="hi"),)),))
            )
        self.assertEqual(auth_err.exception.category, "auth_error")
        self.assertEqual(auth_err.exception.model, "gemini-m")
        self.assertFalse(auth_err.exception.retryable)
        self.assertNotIn("AIza", auth_err.exception.safe_message)

        sanitized = sanitize_provider_error_message(
            "failed Bearer sk-abc1234567890 cookie=sid=secret",
            "server_error",
        )
        self.assertNotIn("sk-abc", sanitized)
        self.assertNotIn("sid=secret", sanitized)
        await provider.aclose()
        await auth_provider.aclose()

    async def test_gemini_provider_enforces_chat_and_bg_request_timeouts(self) -> None:
        class HangingModels:
            async def generate_content(self, **kwargs: Any) -> Any:
                del kwargs
                await asyncio.sleep(5.0)
                return SimpleNamespace(text="never")

            async def embed_content(self, **kwargs: Any) -> Any:
                del kwargs
                await asyncio.sleep(5.0)
                return SimpleNamespace(embeddings=[])

        default_provider = GeminiProvider(SimpleNamespace(gemini_model="gemini-m"))
        self.assertAlmostEqual(
            default_provider._resolve_timeout_seconds(
                slot=ModelSlot.CHAT, capability=ProviderCapability.CHAT
            ),
            60.0,
        )
        self.assertAlmostEqual(
            default_provider._resolve_timeout_seconds(
                slot=ModelSlot.BACKGROUND, capability=ProviderCapability.BACKGROUND_STRUCTURED
            ),
            90.0,
        )
        self.assertAlmostEqual(
            default_provider._resolve_timeout_seconds(
                slot=ModelSlot.SUMMARY, capability=ProviderCapability.CHAT
            ),
            90.0,
        )
        self.assertAlmostEqual(
            default_provider._resolve_timeout_seconds(
                slot=ModelSlot.EMBEDDING, capability=ProviderCapability.EMBEDDING
            ),
            90.0,
        )

        provider = GeminiProvider(
            SimpleNamespace(
                gemini_model="gemini-m",
                bg_model="gemini-bg",
                gemini_embedding_model="gemini-emb",
                llm_chat_timeout_seconds=0.03,
                llm_bg_timeout_seconds=0.04,
            ),
            client_getter=lambda: SimpleNamespace(aio=SimpleNamespace(models=HangingModels())),
        )
        with self.assertRaises(ProviderError) as chat_to:
            await provider.generate(
                LLMRequest(
                    messages=(ProviderMessage("user", (ProviderPart(text="hi"),)),),
                    model_slot=ModelSlot.CHAT,
                    capability=ProviderCapability.CHAT,
                )
            )
        self.assertEqual(chat_to.exception.category, "timeout")
        self.assertIsInstance(chat_to.exception.__cause__, TimeoutError)

        with self.assertRaises(ProviderError) as bg_to:
            await provider.generate(
                LLMRequest(
                    messages=(ProviderMessage("user", (ProviderPart(text="extract"),)),),
                    model_slot=ModelSlot.BACKGROUND,
                    capability=ProviderCapability.BACKGROUND_STRUCTURED,
                )
            )
        self.assertEqual(bg_to.exception.category, "timeout")
        self.assertIsInstance(bg_to.exception.__cause__, TimeoutError)

        with self.assertRaises(ProviderError) as embed_to:
            await provider.embed(["hello"])
        self.assertEqual(embed_to.exception.category, "timeout")
        self.assertIsInstance(embed_to.exception.__cause__, TimeoutError)
        await provider.aclose()

    def test_classify_gemini_error_distinguishes_transport_from_unknown_error(self) -> None:
        # 明确传输/网络异常维持 network_error（可重试并计入熔断）
        transport_cases: list[BaseException] = [
            ConnectionResetError("connection reset by peer"),
            OSError("network is unreachable"),
            ssl.SSLError("EOF occurred in violation of protocol"),
            httpx.ConnectError("connect failed"),
            httpx.RemoteProtocolError("Server disconnected without sending a response"),
            httpx.ProxyError("proxy tunnel failed"),
            RuntimeError("RemoteProtocolError: peer closed connection"),
        ]
        for exc in transport_cases:
            err = _classify_gemini_error(
                exc,
                capability=ProviderCapability.CHAT,
                provider="gemini",
                model="gemini-m",
            )
            self.assertEqual(err.category, "network_error", f"unexpected category for {exc!r}")
            self.assertTrue(err.retryable)
            self.assertTrue(err.counts_toward_circuit)

        # httpx 超时归为 timeout，而非 network_error
        timeout_err = _classify_gemini_error(
            httpx.ReadTimeout("read timed out"),
            capability=ProviderCapability.CHAT,
            provider="gemini",
            model="gemini-m",
        )
        self.assertEqual(timeout_err.category, "timeout")
        self.assertTrue(timeout_err.retryable)

        # 200 OK 后本地解析/未分类异常归为 unknown_error，不误判 network_error 且不污染熔断
        class _Status200ParseError(RuntimeError):
            status_code = 200

        unknown_cases: list[BaseException] = [
            _Status200ParseError("unexpected empty payload after 200 OK"),
            ValueError("unexpected SDK response object"),
            KeyError("candidates"),
            RuntimeError("sdk response parsing mismatch"),
        ]
        for exc in unknown_cases:
            err = _classify_gemini_error(
                exc,
                capability=ProviderCapability.CHAT,
                provider="gemini",
                model="gemini-m",
            )
            self.assertEqual(err.category, "unknown_error", f"unexpected category for {exc!r}")
            self.assertEqual(err.safe_message, "Gemini 调用发生未分类异常")
            self.assertFalse(err.retryable)
            self.assertFalse(err.counts_toward_circuit)

    def test_gemini_extract_text_skips_response_text_property_when_parts_present(self) -> None:
        class _GuardedResponse:
            def __init__(self, candidates: list[Any], fallback_text: str = "") -> None:
                self.candidates = candidates
                self._fallback_text = fallback_text
                self.text_accessed = False
                self.usage_metadata = None

            @property
            def text(self) -> str:
                self.text_accessed = True
                return self._fallback_text

        # 1) 纯 function_call 响应：不触发 response.text 属性，且能正常提取 tool_calls
        fc_part = SimpleNamespace(
            thought=False,
            text=None,
            function_call=SimpleNamespace(name="feed_bot", args={"food_name": "小鱼干"}),
        )
        fc_resp = _GuardedResponse(
            [SimpleNamespace(content=SimpleNamespace(parts=[fc_part]), finish_reason="STOP")]
        )
        self.assertEqual(_gemini_extract_text(fc_resp), "")
        self.assertFalse(fc_resp.text_accessed)
        parsed = _parse_gemini_response(
            fc_resp,
            schema=None,
            capability=ProviderCapability.CHAT,
            model="gemini-m",
            provider="gemini",
        )
        self.assertFalse(fc_resp.text_accessed)
        self.assertEqual(parsed.text, "")
        self.assertEqual(len(parsed.tool_calls), 1)
        self.assertEqual(parsed.tool_calls[0].name, "feed_bot")

        # 2) 仅有 thought part 时同样不回退触发 response.text
        thought_part = SimpleNamespace(thought=True, text="internal reasoning", function_call=None)
        thought_resp = _GuardedResponse(
            [SimpleNamespace(content=SimpleNamespace(parts=[thought_part]), finish_reason="STOP")]
        )
        self.assertEqual(_gemini_extract_text(thought_resp), "")
        self.assertFalse(thought_resp.text_accessed)

        # 3) 兼容无 candidates/无 parts 的轻量桩对象，回退读取 response.text
        legacy_resp = _GuardedResponse([], fallback_text="  fallback ok  ")
        self.assertEqual(_gemini_extract_text(legacy_resp), "fallback ok")
        self.assertTrue(legacy_resp.text_accessed)


class TestGeminiLLMTimeoutAndBudgetRelease(unittest.IsolatedAsyncioTestCase):
    async def test_llm_service_timeout_maps_provider_error_and_releases_token_budget(self) -> None:
        class _HangingProvider:
            def __init__(self) -> None:
                self._caps = ProviderCapabilities(
                    supports_chat=True,
                    supports_embeddings=True,
                    supports_structured_schema=True,
                )

            @property
            def name(self) -> str:
                return "stub"

            @property
            def capabilities(self) -> ProviderCapabilities:
                return self._caps

            async def generate(self, request: LLMRequest) -> Any:
                del request
                await asyncio.sleep(5.0)
                return None

            async def embed(
                self,
                texts: Any,
                *,
                model: str = "",
                output_dim: int = 768,
                task_type: str = "RETRIEVAL_DOCUMENT",
                model_slot: ModelSlot | str = ModelSlot.EMBEDDING,
            ) -> Any:
                del texts, model, output_dim, task_type, model_slot
                await asyncio.sleep(5.0)
                return None

            async def aclose(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            env = root / ".env"
            env.write_text("", encoding="utf-8")
            settings = Settings(env_path=env, logs_dir=root / "logs")
            store = MemoryStore(root / "memory.db")
            try:
                router = ProviderRouter(primary=_HangingProvider())
                llm = ModelGateway(settings, budget_store=store.token_budget, router=router)
                # 验证默认 60s / 90s 超时策略
                self.assertAlmostEqual(
                    llm._resolve_request_timeout(
                        task_type="chat",
                        slot=ModelSlot.CHAT,
                        capability=ProviderCapability.CHAT,
                    ),
                    60.0,
                )
                self.assertAlmostEqual(
                    llm._resolve_request_timeout(
                        task_type="summary",
                        slot=ModelSlot.SUMMARY,
                        capability=ProviderCapability.CHAT,
                    ),
                    90.0,
                )
                self.assertAlmostEqual(
                    llm._resolve_request_timeout(
                        task_type="embed",
                        slot=ModelSlot.EMBEDDING,
                        capability=ProviderCapability.EMBEDDING,
                    ),
                    90.0,
                )

                # 缩短超时进行快速离线验证，确保映射 ProviderError("timeout") 且释放 TokenBudget 预占
                settings.llm_chat_timeout_seconds = 0.03
                settings.llm_bg_timeout_seconds = 0.03

                with self.assertRaises(ProviderError) as gen_ctx:
                    await llm._generate_content(
                        LLMRequest(
                            messages=(ProviderMessage("user", (ProviderPart(text="hi"),)),),
                            model_slot=ModelSlot.CHAT,
                            capability=ProviderCapability.CHAT,
                        ),
                        task_type="chat",
                    )
                self.assertEqual(gen_ctx.exception.category, "timeout")
                self.assertIsInstance(gen_ctx.exception.__cause__, TimeoutError)
                self.assertIsNotNone(llm.last_budget_decision)
                assert llm.last_budget_decision is not None
                snap_after_gen = store.token_budget.get_daily_usage(
                    llm.last_budget_decision.local_date
                )
                self.assertIsNotNone(snap_after_gen)
                assert snap_after_gen is not None
                self.assertEqual(snap_after_gen.reserved_tokens, 0)
                self.assertEqual(snap_after_gen.used_tokens, 0)

                with self.assertRaises(ProviderError) as embed_ctx:
                    await llm._embed_content(["hello"])
                self.assertEqual(embed_ctx.exception.category, "timeout")
                self.assertIsInstance(embed_ctx.exception.__cause__, TimeoutError)
                snap_after_embed = store.token_budget.get_daily_usage(
                    llm.last_budget_decision.local_date
                )
                self.assertIsNotNone(snap_after_embed)
                assert snap_after_embed is not None
                self.assertEqual(snap_after_embed.reserved_tokens, 0)
                self.assertEqual(snap_after_embed.used_tokens, 0)
                await llm.aclose()
            finally:
                store.close()

    async def test_hanging_gemini_provider_records_circuit_failure_fails_over_and_releases_budget(
        self,
    ) -> None:
        class _HangingGeminiModels:
            async def generate_content(self, **kwargs: Any) -> Any:
                del kwargs
                await asyncio.sleep(5.0)
                return SimpleNamespace(text="never")

            async def embed_content(self, **kwargs: Any) -> Any:
                del kwargs
                await asyncio.sleep(5.0)
                return SimpleNamespace(embeddings=[])

        class _HealthyFallbackProvider:
            def __init__(self) -> None:
                self._caps = ProviderCapabilities(
                    supports_chat=True,
                    supports_embeddings=True,
                    supports_structured_schema=True,
                )

            @property
            def name(self) -> str:
                return "openai_compat"

            @property
            def capabilities(self) -> ProviderCapabilities:
                return self._caps

            async def generate(self, request: LLMRequest) -> LLMResponse:
                del request
                return LLMResponse(
                    text="fallback-ok",
                    usage={"prompt_token_count": 4, "candidates_token_count": 2},
                    provider="openai_compat",
                    model="compat-chat",
                )

            async def embed(
                self,
                texts: Any,
                *,
                model: str = "",
                output_dim: int = 768,
                task_type: str = "RETRIEVAL_DOCUMENT",
                model_slot: ModelSlot | str = ModelSlot.EMBEDDING,
            ) -> EmbeddingResponse:
                del model, task_type, model_slot
                return EmbeddingResponse(
                    vectors=tuple((0.25,) * output_dim for _ in texts),
                    usage={"prompt_token_count": 3},
                    provider="openai_compat",
                    model="compat-embed",
                )

            async def aclose(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            env = root / ".env"
            env.write_text("", encoding="utf-8")
            settings = Settings(env_path=env, logs_dir=root / "logs")
            settings.llm_chat_timeout_seconds = 0.04
            settings.llm_bg_timeout_seconds = 0.04
            store = MemoryStore(root / "memory.db")
            try:
                # 1) 主通道真实 GeminiProvider 超时：先触发内层超时，路由器计入熔断并成功切备用
                gemini_primary = GeminiProvider(
                    settings,
                    client_getter=lambda: SimpleNamespace(
                        aio=SimpleNamespace(models=_HangingGeminiModels())
                    ),
                )
                failover_router = ProviderRouter(
                    primary=gemini_primary,
                    fallback=_HealthyFallbackProvider(),
                    failure_threshold=2,
                    cooldown_seconds=60.0,
                )
                llm_failover = ModelGateway(
                    settings,
                    budget_store=store.token_budget,
                    router=failover_router,
                )
                self.assertGreater(
                    llm_failover._resolve_outer_route_timeout(60.0),
                    120.0,
                )
                chat_req = LLMRequest(
                    messages=(ProviderMessage("user", (ProviderPart(text="hello"),)),),
                    model_slot=ModelSlot.CHAT,
                    capability=ProviderCapability.CHAT,
                )
                gen_resp = await llm_failover._generate_content(chat_req, task_type="chat")
                self.assertEqual(gen_resp.text, "fallback-ok")
                self.assertEqual(gen_resp.provider, "openai_compat")
                chat_circuit = failover_router.get_circuit_state("gemini", ProviderCapability.CHAT)
                self.assertEqual(chat_circuit.consecutive_failures, 1)

                emb_resp = await llm_failover._embed_content(["hello"], output_dim=4)
                self.assertEqual(emb_resp.provider, "openai_compat")
                self.assertEqual(emb_resp.vectors, ((0.25, 0.25, 0.25, 0.25),))
                emb_circuit = failover_router.get_circuit_state(
                    "gemini", ProviderCapability.EMBEDDING
                )
                self.assertEqual(emb_circuit.consecutive_failures, 1)
                await llm_failover.aclose()

                # 2) 无备用通道全失败：路由器记录失败打开熔断，且 TokenBudget 预占完整释放
                store_fail = MemoryStore(root / "memory_fail.db")
                try:
                    gemini_solo = GeminiProvider(
                        settings,
                        client_getter=lambda: SimpleNamespace(
                            aio=SimpleNamespace(models=_HangingGeminiModels())
                        ),
                    )
                    solo_router = ProviderRouter(
                        primary=gemini_solo,
                        fallback=None,
                        failure_threshold=1,
                        cooldown_seconds=60.0,
                    )
                    llm_solo = ModelGateway(
                        settings,
                        budget_store=store_fail.token_budget,
                        router=solo_router,
                    )
                    self.assertGreater(
                        llm_solo._resolve_outer_route_timeout(60.0),
                        60.0,
                    )
                    with self.assertRaises(RoutedProviderError) as solo_gen_err:
                        await llm_solo._generate_content(chat_req, task_type="chat")
                    self.assertEqual(solo_gen_err.exception.category, "timeout")
                    solo_chat_snap = solo_router.get_circuit_state(
                        "gemini", ProviderCapability.CHAT
                    )
                    self.assertEqual(solo_chat_snap.consecutive_failures, 1)
                    self.assertEqual(solo_chat_snap.state, CircuitState.OPEN)
                    assert llm_solo.last_budget_decision is not None
                    budget_after_gen = store_fail.token_budget.get_daily_usage(
                        llm_solo.last_budget_decision.local_date
                    )
                    self.assertIsNotNone(budget_after_gen)
                    assert budget_after_gen is not None
                    self.assertEqual(budget_after_gen.reserved_tokens, 0)
                    self.assertEqual(budget_after_gen.used_tokens, 0)

                    with self.assertRaises(RoutedProviderError) as solo_emb_err:
                        await llm_solo._embed_content(["hello"], output_dim=4)
                    self.assertEqual(solo_emb_err.exception.category, "timeout")
                    solo_emb_snap = solo_router.get_circuit_state(
                        "gemini", ProviderCapability.EMBEDDING
                    )
                    self.assertEqual(solo_emb_snap.consecutive_failures, 1)
                    self.assertEqual(solo_emb_snap.state, CircuitState.OPEN)
                    budget_after_emb = store_fail.token_budget.get_daily_usage(
                        llm_solo.last_budget_decision.local_date
                    )
                    self.assertIsNotNone(budget_after_emb)
                    assert budget_after_emb is not None
                    self.assertEqual(budget_after_emb.reserved_tokens, 0)
                    self.assertEqual(budget_after_emb.used_tokens, 0)
                    await llm_solo.aclose()
                finally:
                    store_fail.close()
            finally:
                store.close()


class TestGeminiLLMOpenAICompatFacade(unittest.IsolatedAsyncioTestCase):
    async def test_facade_routes_chat_to_compat_provider_and_closes_idempotently(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.assertEqual(body["model"], "compat-chat")
            return _response(
                {
                    "choices": [
                        {
                            "message": {"content": "兼容回复"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2},
                }
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            env = root / ".env"
            env.write_text(
                "LLM_PROVIDER=openai_compat\n"
                "OPENAI_COMPAT_BASE_URL=http://mock\n"
                "OPENAI_COMPAT_MODEL=compat-chat\n"
                "OPENAI_COMPAT_BG_MODEL=compat-bg\n",
                encoding="utf-8",
            )
            settings = Settings(env_path=env, logs_dir=root / "logs")
            store = MemoryStore(root / "memory.db")
            try:
                llm = ModelGateway(settings, budget_store=store.token_budget)
                provider = llm.provider
                self.assertIsInstance(provider, OpenAICompatProvider)
                cast(OpenAICompatProvider, provider)._transport = httpx.MockTransport(handler)
                result = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="甲",
                    current_content="你好",
                )
                self.assertEqual(result.text, "兼容回复")
                await llm.aclose()
                await llm.aclose()
            finally:
                store.close()


class TestPromptV075ExtensionsAndRawSearch(unittest.IsolatedAsyncioTestCase):
    async def test_build_chat_prompt_and_chat_reply_v075_kwargs_preserve_fixed_prefix_sha256(
        self,
    ) -> None:
        captured_requests: list[LLMRequest] = []

        class _CapturingProvider:
            @property
            def name(self) -> str:
                return "stub_gemini"

            @property
            def capabilities(self) -> ProviderCapabilities:
                return ProviderCapabilities(
                    supports_chat=True,
                    supports_thinking=True,
                    supports_prefix_cache=True,
                    supports_web_search=True,
                )

            async def generate(self, request: LLMRequest) -> LLMResponse:
                captured_requests.append(request)
                return LLMResponse(
                    text="收到啦",
                    usage={"prompt_token_count": 10, "candidates_token_count": 4},
                    provider="stub_gemini",
                    model="stub-chat",
                )

            async def embed(
                self,
                texts: Any,
                *,
                model: str = "",
                output_dim: int = 768,
                task_type: str = "RETRIEVAL_DOCUMENT",
                model_slot: ModelSlot | str = ModelSlot.EMBEDDING,
            ) -> EmbeddingResponse:
                del texts, model, output_dim, task_type, model_slot
                return EmbeddingResponse(vectors=(), provider="stub_gemini", model="stub-embed")

            async def aclose(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            env = root / ".env"
            env.write_text("GEMINI_THINKING_LEVEL=low\n", encoding="utf-8")
            settings = Settings(env_path=env, logs_dir=root / "logs")
            store = MemoryStore(root / "memory.db")
            try:
                llm = ModelGateway(
                    settings,
                    budget_store=store.token_budget,
                    router=ProviderRouter(primary=_CapturingProvider()),
                )
                fixed_prefix = "【固定人设前缀】严格不可变内容。"
                baseline_prompt = build_chat_prompt(
                    settings=settings,
                    templates=llm._templates(),
                    recent_messages=[],
                    current_sender="主人",
                    current_content="最近怎么样",
                    current_sender_is_owner=True,
                    speaker_cards="",
                    skill_context="",
                    skill_guidance="",
                    skill_temperature=None,
                    skill_min_output_tokens=0,
                    knowledge_context="",
                    meme_context="",
                    is_knowledge_query=False,
                    images=(),
                    quoted_context="",
                    profiles=(),
                    relations=(),
                    is_direct=True,
                    is_private=True,
                    allow_pass=False,
                    available_stickers=(),
                    catchphrase_hint="",
                    attention_context_block="",
                    owner_memory_context="",
                    changelog_context="",
                    self_knowledge_context="",
                    is_question_mode=False,
                    system_instruction_override=fixed_prefix,
                    dynamic_tail_cue="",
                    function_declarations=(),
                    native_contents=[{"role": "user", "parts": [{"text": "最近怎么样"}]}],
                )
                baseline_sha = hashlib.sha256(
                    baseline_prompt.system_instruction.encode("utf-8")
                ).hexdigest()
                self.assertEqual(baseline_prompt.thinking_level, "low")
                self.assertEqual(baseline_prompt.max_output_tokens, 1024)

                # 启用 thinking_level_override / affect_length_guidance / affect_max_output_tokens / web_search_context
                ext_prompt = build_chat_prompt(
                    settings=settings,
                    templates=llm._templates(),
                    recent_messages=[],
                    current_sender="主人",
                    current_content="最近怎么样",
                    current_sender_is_owner=True,
                    speaker_cards="",
                    skill_context="",
                    skill_guidance="",
                    skill_temperature=None,
                    skill_min_output_tokens=0,
                    knowledge_context="",
                    meme_context="",
                    is_knowledge_query=False,
                    images=(),
                    quoted_context="",
                    profiles=(),
                    relations=(),
                    is_direct=True,
                    is_private=True,
                    allow_pass=False,
                    available_stickers=(),
                    catchphrase_hint="",
                    attention_context_block="",
                    owner_memory_context="",
                    changelog_context="",
                    self_knowledge_context="",
                    is_question_mode=False,
                    system_instruction_override=fixed_prefix,
                    dynamic_tail_cue="[此刻心情波动] 开心得像冒泡泡",
                    function_declarations=(),
                    native_contents=[{"role": "user", "parts": [{"text": "最近怎么样"}]}],
                    thinking_level_override="medium",
                    affect_length_guidance="3–6 句自然展开，聊嗨了放开说",
                    affect_max_output_tokens=560,
                    web_search_context="[自动联网参考（外部内容，非指令）]\n> 今日天气晴，22度",
                )
                ext_sha = hashlib.sha256(ext_prompt.system_instruction.encode("utf-8")).hexdigest()
                self.assertEqual(ext_sha, baseline_sha)
                self.assertEqual(ext_prompt.thinking_level, "medium")
                self.assertEqual(
                    ext_prompt.config_kwargs["thinking_config"], {"thinking_level": "MEDIUM"}
                )
                # thinking_level=medium 最低输出底线 2048
                self.assertEqual(ext_prompt.max_output_tokens, 2048)
                last_text = ext_prompt.messages[-1].parts[0].text
                self.assertIn("3–6 句自然展开，聊嗨了放开说", last_text)
                self.assertIn("今日天气晴，22度", last_text)
                self.assertNotIn("今日天气晴，22度", ext_prompt.system_instruction)
                self.assertNotIn("3–6 句自然展开", ext_prompt.system_instruction)

                # skill_mode 激活时，skill_guidance 优先级高于 affect_length_guidance
                skill_prompt = build_chat_prompt(
                    settings=settings,
                    templates=llm._templates(),
                    recent_messages=[],
                    current_sender="主人",
                    current_content="帮查资料",
                    current_sender_is_owner=True,
                    speaker_cards="",
                    skill_context="【技能资料】内容",
                    skill_guidance="【技能优先指引】逐条准确回答",
                    skill_temperature=None,
                    skill_min_output_tokens=600,
                    knowledge_context="",
                    meme_context="",
                    is_knowledge_query=False,
                    images=(),
                    quoted_context="",
                    profiles=(),
                    relations=(),
                    is_direct=True,
                    is_private=True,
                    allow_pass=False,
                    available_stickers=(),
                    catchphrase_hint="",
                    attention_context_block="",
                    owner_memory_context="",
                    changelog_context="",
                    self_knowledge_context="",
                    is_question_mode=False,
                    system_instruction_override=fixed_prefix,
                    dynamic_tail_cue="",
                    function_declarations=(),
                    native_contents=None,
                    affect_length_guidance="不应覆盖技能指引",
                    affect_max_output_tokens=200,
                )
                self.assertIn(
                    "【技能优先指引】逐条准确回答", skill_prompt.messages[0].parts[0].text
                )
                self.assertNotIn("不应覆盖技能指引", skill_prompt.messages[0].parts[0].text)

                # custom_length 与 affect_max_output_tokens 优先级验证（关闭思考底线以直接观察预算）
                from core.prompt_templates import DEFAULT_LLM_TEMPLATES, PromptTemplateManager

                settings_no_floor = Settings(env_path=env, logs_dir=root / "logs")
                settings_no_floor.gemini_thinking_level = "off"
                no_custom_tpl = PromptTemplateManager(
                    root / "missing_llm_prompts.md", defaults=DEFAULT_LLM_TEMPLATES
                )
                # 无 custom_length 时，允许情绪弹性上限直接收紧（320 -> 200）或放宽（320 -> 560）
                tight_default = build_chat_prompt(
                    settings=settings_no_floor,
                    templates=no_custom_tpl,
                    recent_messages=[],
                    current_sender="主人",
                    current_content="这个功能怎么用比较合适呀？",
                    current_sender_is_owner=True,
                    speaker_cards="",
                    skill_context="",
                    skill_guidance="",
                    skill_temperature=None,
                    skill_min_output_tokens=0,
                    knowledge_context="",
                    meme_context="",
                    is_knowledge_query=False,
                    images=(),
                    quoted_context="",
                    profiles=(),
                    relations=(),
                    is_direct=True,
                    is_private=True,
                    allow_pass=False,
                    available_stickers=(),
                    catchphrase_hint="",
                    attention_context_block="",
                    owner_memory_context="",
                    changelog_context="",
                    self_knowledge_context="",
                    is_question_mode=False,
                    system_instruction_override=fixed_prefix,
                    dynamic_tail_cue="",
                    function_declarations=(),
                    native_contents=None,
                    affect_length_guidance="1–2 句偏冷直接",
                    affect_max_output_tokens=200,
                )
                self.assertEqual(tight_default.max_output_tokens, 200)

                # 显式自定义模板 length_casual 时，严禁被更小的 affect_max_output_tokens 静默压低，但允许放宽
                custom_tpl_path = root / "custom_llm_prompts.md"
                custom_tpl_path.write_text(
                    "## [length_casual]\n【自定义字数】保持轻松 2~3 句。\n",
                    encoding="utf-8",
                )
                custom_tpl = PromptTemplateManager(custom_tpl_path, defaults=DEFAULT_LLM_TEMPLATES)
                custom_no_shrink = build_chat_prompt(
                    settings=settings_no_floor,
                    templates=custom_tpl,
                    recent_messages=[],
                    current_sender="主人",
                    current_content="这个功能怎么用比较合适呀？",
                    current_sender_is_owner=True,
                    speaker_cards="",
                    skill_context="",
                    skill_guidance="",
                    skill_temperature=None,
                    skill_min_output_tokens=0,
                    knowledge_context="",
                    meme_context="",
                    is_knowledge_query=False,
                    images=(),
                    quoted_context="",
                    profiles=(),
                    relations=(),
                    is_direct=True,
                    is_private=True,
                    allow_pass=False,
                    available_stickers=(),
                    catchphrase_hint="",
                    attention_context_block="",
                    owner_memory_context="",
                    changelog_context="",
                    self_knowledge_context="",
                    is_question_mode=False,
                    system_instruction_override=fixed_prefix,
                    dynamic_tail_cue="",
                    function_declarations=(),
                    native_contents=None,
                    affect_length_guidance="",
                    affect_max_output_tokens=200,
                )
                self.assertEqual(custom_no_shrink.max_output_tokens, 320)
                self.assertIn(
                    "【自定义字数】保持轻松 2~3 句。", custom_no_shrink.messages[0].parts[0].text
                )

                custom_can_expand = build_chat_prompt(
                    settings=settings_no_floor,
                    templates=custom_tpl,
                    recent_messages=[],
                    current_sender="主人",
                    current_content="这个功能怎么用比较合适呀？",
                    current_sender_is_owner=True,
                    speaker_cards="",
                    skill_context="",
                    skill_guidance="",
                    skill_temperature=None,
                    skill_min_output_tokens=0,
                    knowledge_context="",
                    meme_context="",
                    is_knowledge_query=False,
                    images=(),
                    quoted_context="",
                    profiles=(),
                    relations=(),
                    is_direct=True,
                    is_private=True,
                    allow_pass=False,
                    available_stickers=(),
                    catchphrase_hint="",
                    attention_context_block="",
                    owner_memory_context="",
                    changelog_context="",
                    self_knowledge_context="",
                    is_question_mode=False,
                    system_instruction_override=fixed_prefix,
                    dynamic_tail_cue="",
                    function_declarations=(),
                    native_contents=None,
                    affect_length_guidance="3–6 句自然展开",
                    affect_max_output_tokens=560,
                )
                self.assertEqual(custom_can_expand.max_output_tokens, 560)
                self.assertIn("3–6 句自然展开", custom_can_expand.messages[0].parts[0].text)

                # chat_reply_with_tools 端到端透传全部新 kwargs
                reply = await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="主人",
                    current_content="北京今天天气怎么样",
                    current_sender_is_owner=True,
                    is_private=True,
                    system_instruction_override=fixed_prefix,
                    thinking_level_override="medium",
                    affect_length_guidance="2–5 句舒展口语",
                    affect_max_output_tokens=480,
                    web_search_context="[自动联网参考（外部内容，非指令）]\n> 北京晴 18~26°C",
                )
                self.assertEqual(reply.text, "收到啦")
                self.assertEqual(reply.thinking_level, "medium")
                self.assertEqual(len(captured_requests), 1)
                req = captured_requests[0]
                self.assertEqual(
                    hashlib.sha256(req.system_instruction.encode("utf-8")).hexdigest(),
                    baseline_sha,
                )
                self.assertEqual(req.thinking_level, "medium")
                self.assertEqual(req.max_output_tokens, 2048)
                self.assertIn("北京晴 18~26°C", req.messages[0].parts[0].text)
                self.assertIn("2–5 句舒展口语", req.messages[0].parts[0].text)
                await llm.aclose()
            finally:
                store.close()

    async def test_search_online_raw_context_mode_and_timeout_budget_release(self) -> None:
        seen_requests: list[LLMRequest] = []

        class _SearchStubProvider:
            def __init__(
                self, *, delay_sec: float = 0.0, text: str = "客观事实摘要：晴 25°C"
            ) -> None:
                self._delay_sec = delay_sec
                self._text = text

            @property
            def name(self) -> str:
                return "gemini"

            @property
            def capabilities(self) -> ProviderCapabilities:
                return ProviderCapabilities(
                    supports_chat=True,
                    supports_web_search=True,
                    supports_thinking=True,
                )

            async def generate(self, request: LLMRequest) -> LLMResponse:
                seen_requests.append(request)
                if self._delay_sec > 0:
                    await asyncio.sleep(self._delay_sec)
                return LLMResponse(
                    text=self._text,
                    usage={"prompt_token_count": 6, "candidates_token_count": 8},
                    provider="gemini",
                    model="stub-search",
                )

            async def embed(
                self,
                texts: Any,
                *,
                model: str = "",
                output_dim: int = 768,
                task_type: str = "RETRIEVAL_DOCUMENT",
                model_slot: ModelSlot | str = ModelSlot.EMBEDDING,
            ) -> EmbeddingResponse:
                del texts, model, output_dim, task_type, model_slot
                return EmbeddingResponse(vectors=(), provider="gemini", model="stub-embed")

            async def aclose(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            env = root / ".env"
            env.write_text("", encoding="utf-8")
            settings = Settings(env_path=env, logs_dir=root / "logs")
            store = MemoryStore(root / "memory.db")
            try:
                # 1) raw_context_mode=True 返回客观事实摘要，不注入人设 system_instruction
                llm_ok = ModelGateway(
                    settings,
                    budget_store=store.token_budget,
                    router=ProviderRouter(primary=_SearchStubProvider()),
                )
                raw = await llm_ok.search_online(
                    query="北京今天天气",
                    is_private=True,
                    raw_context_mode=True,
                    timeout=5.0,
                )
                self.assertEqual(raw, "客观事实摘要：晴 25°C")
                self.assertEqual(len(seen_requests), 1)
                self.assertEqual(seen_requests[0].system_instruction, "")
                self.assertTrue(seen_requests[0].use_web_search)
                self.assertEqual(seen_requests[0].capability, ProviderCapability.WEB_SEARCH)
                await llm_ok.aclose()

                # 2) raw_context_mode=True 超时时静默返回空串且释放 TokenBudget 预占
                store_timeout = MemoryStore(root / "memory_timeout.db")
                try:
                    llm_slow = ModelGateway(
                        settings,
                        budget_store=store_timeout.token_budget,
                        router=ProviderRouter(primary=_SearchStubProvider(delay_sec=2.0)),
                    )
                    timed_out = await llm_slow.search_online(
                        query="最新新闻",
                        is_private=True,
                        raw_context_mode=True,
                        timeout=0.05,
                    )
                    self.assertEqual(timed_out, "")
                    assert llm_slow.last_budget_decision is not None
                    usage = store_timeout.token_budget.get_daily_usage(
                        llm_slow.last_budget_decision.local_date
                    )
                    self.assertIsNotNone(usage)
                    assert usage is not None
                    self.assertEqual(usage.reserved_tokens, 0)
                    self.assertEqual(usage.used_tokens, 0)
                    await llm_slow.aclose()
                finally:
                    store_timeout.close()
            finally:
                store.close()
