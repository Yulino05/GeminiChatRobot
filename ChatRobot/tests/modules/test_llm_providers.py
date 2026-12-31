"""双轨 LLM Provider 的离线协议、错误和生命周期测试。"""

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
    GeminiProvider,
    LLMRequest,
    OpenAICompatProvider,
    ProviderError,
    ProviderMessage,
    ProviderPart,
    ToolDefinition,
)
from core.memory import MemoryStore


def _response(payload: dict[str, Any], status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, json=payload)


class TestOpenAICompatProvider(unittest.IsolatedAsyncioTestCase):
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
            transport=httpx.MockTransport(handler),
        )
        response = await provider.generate(
            LLMRequest(
                model="compat-model",
                messages=(ProviderMessage("user", (ProviderPart(text="hello"),)),),
                response_schema={
                    "type": "OBJECT",
                    "properties": {"ok": {"type": "BOOLEAN"}},
                    "required": ["ok"],
                },
            )
        )
        self.assertEqual(response.raw_json, {"ok": True})
        self.assertEqual(response.usage["cached_content_token_count"], 7)
        self.assertEqual(captured["response_format"]["json_schema"]["schema"]["type"], "object")
        await provider.aclose()
        await provider.aclose()

    async def test_tools_images_and_tool_calls_are_translated(self) -> None:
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
                                        "function": {
                                            "name": "lookup",
                                            "arguments": '{"query":"abc"}',
                                        }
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
                ),
                tools=(ToolDefinition("lookup", "search", {"type": "object"}),),
            )
        )
        self.assertEqual(result.tool_calls[0].name, "lookup")
        self.assertEqual(result.tool_calls[0].arguments["query"], "abc")
        self.assertEqual(captured["messages"][0]["content"][1]["type"], "image_url")
        self.assertEqual(captured["tools"][0]["function"]["name"], "lookup")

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
        await provider.aclose()

    async def test_http_429_and_embedding_dimension_failures_are_typed(self) -> None:
        async def rate_limited(request: httpx.Request) -> httpx.Response:
            return _response({"error": {"message": "secret response body"}}, status_code=429)

        provider = OpenAICompatProvider(
            base_url="http://mock",
            model="compat-model",
            transport=httpx.MockTransport(rate_limited),
        )
        with self.assertRaises(ProviderError) as rate:
            await provider.generate(
                LLMRequest(
                    model="compat-model",
                    messages=(ProviderMessage("user", (ProviderPart(text="x"),)),),
                )
            )
        self.assertEqual(rate.exception.category, "rate_limit")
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
        await provider.aclose()

    async def test_gemini_provider_keeps_native_client_behavior(self) -> None:
        response = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(parts=[SimpleNamespace(text="native")]),
                    finish_reason="STOP",
                )
            ],
            usage_metadata=SimpleNamespace(
                prompt_token_count=1,
                cached_content_token_count=0,
                candidates_token_count=2,
            ),
        )

        class Models:
            async def generate_content(self, **kwargs: Any) -> Any:
                return response

        fake_client = SimpleNamespace(aio=SimpleNamespace(models=Models()))
        provider = GeminiProvider(
            SimpleNamespace(gemini_api_key="unused"), client_getter=lambda: fake_client
        )
        native = await provider.generate_native(model="gemini-model", contents="x", config=None)
        self.assertEqual(native.candidates[0].content.parts[0].text, "native")
        self.assertTrue(provider.capabilities.supports_web_search)
        await provider.aclose()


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
