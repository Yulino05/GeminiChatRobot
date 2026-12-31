"""双轨 LLM Provider 的离线中性协议、能力矩阵、错误分类与生命周期测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx

import tests  # noqa: F401
from core.config import Settings
from core.llm import GeminiLLM
from core.llm_providers import (
    ALL_PROVIDER_CAPABILITIES,
    GeminiProvider,
    LLMRequest,
    ModelSlot,
    OpenAICompatProvider,
    ProviderCapability,
    ProviderError,
    ProviderMessage,
    ProviderPart,
    ToolDefinition,
    sanitize_provider_error_message,
)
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
                llm = GeminiLLM(settings, budget_store=store.token_budget)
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
