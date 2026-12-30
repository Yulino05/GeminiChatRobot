"""Gemini 原生 Provider。

Google SDK 对象只在本模块内出现。`GeminiLLM` 的兼容外壳通过
`generate_native` 和 `embed_native` 保留现有测试与公开方法行为。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from google import genai
from google.genai import types

from core.llm_providers.protocol import (
    EmbeddingResponse,
    LLMRequest,
    LLMResponse,
    ProviderCapabilities,
    ProviderMessage,
    ToolCall,
)


class GeminiProvider:
    """惰性创建 Gemini 客户端并执行原生模型请求。"""

    def __init__(
        self,
        settings: Any,
        *,
        client_getter: Callable[[], Any] | None = None,
    ) -> None:
        self.settings = settings
        self._client_getter = client_getter
        self._client: Any = None
        self._client_api_key = ""
        self._closed = False
        self._capabilities = ProviderCapabilities(
            supports_web_search=True,
            supports_vision=True,
            supports_structured_schema=True,
            supports_tools=True,
            supports_embeddings=True,
        )

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._capabilities

    def get_client(self) -> Any:
        if self._client_getter is not None:
            self._client = self._client_getter()
            return self._client
        key = str(getattr(self.settings, "gemini_api_key", "") or "")
        if not key:
            raise RuntimeError("未配置 GEMINI_API_KEY")
        if self._client is None or self._client_api_key != key:
            self._client = genai.Client(api_key=key)
            self._client_api_key = key
        return self._client

    async def generate_native(self, *, model: str, contents: Any, config: Any) -> Any:
        """执行原生 Gemini 请求，供兼容外壳保留 SDK 响应。"""

        return await self.get_client().aio.models.generate_content(
            model=model,
            contents=contents,
            config=config,
        )

    async def embed_native(self, *, model: str, contents: Any, config: Any) -> Any:
        return await self.get_client().aio.models.embed_content(
            model=model,
            contents=contents,
            config=config,
        )

    async def generate(self, request: LLMRequest) -> LLMResponse:
        contents = _messages_to_contents(request.messages)
        config_kwargs: dict[str, Any] = {
            "temperature": request.temperature,
            "max_output_tokens": request.max_output_tokens,
        }
        if request.response_schema is not None:
            config_kwargs.update(
                response_mime_type="application/json",
                response_schema=dict(request.response_schema),
            )
        tools: list[Any] = []
        if request.use_web_search:
            tools.append(types.Tool(google_search=types.GoogleSearch()))
        if request.tools:
            tools.append(
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(
                            name=tool.name,
                            description=tool.description,
                            parameters=_schema_to_gemini_schema(tool.parameters),
                        )
                        for tool in request.tools
                    ]
                )
            )
        if tools:
            config_kwargs["tools"] = tools
        response = await self.generate_native(
            model=request.model,
            contents=contents,
            config=types.GenerateContentConfig(**config_kwargs),
        )
        usage = getattr(response, "usage_metadata", None)
        calls: list[ToolCall] = []
        for candidate in getattr(response, "candidates", None) or []:
            for part in getattr(getattr(candidate, "content", None), "parts", None) or []:
                function_call = getattr(part, "function_call", None)
                if function_call is not None:
                    calls.append(
                        ToolCall(
                            name=str(getattr(function_call, "name", "")),
                            arguments=getattr(function_call, "args", {}) or {},
                        )
                    )
        return LLMResponse(
            text=_extract_text(response),
            tool_calls=tuple(calls),
            finish_reason=str(
                getattr(getattr(response, "candidates", [None])[0], "finish_reason", "") or ""
            ),
            usage=_usage_mapping(usage),
            provider="gemini",
        )

    async def embed(
        self,
        texts: Sequence[str],
        *,
        model: str,
        output_dim: int,
    ) -> EmbeddingResponse:
        response = await self.embed_native(
            model=model,
            contents=list(texts),
            config=types.EmbedContentConfig(
                task_type="RETRIEVAL_DOCUMENT",
                output_dimensionality=output_dim,
            ),
        )
        vectors = tuple(
            tuple(float(value) for value in embedding.values)
            for embedding in (getattr(response, "embeddings", None) or [])
            if getattr(embedding, "values", None)
        )
        return EmbeddingResponse(
            vectors=vectors,
            usage=_usage_mapping(getattr(response, "usage_metadata", None)),
            provider="gemini",
        )

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        client = self._client
        aio = getattr(client, "aio", None)
        close = getattr(aio, "aclose", None) or getattr(client, "aclose", None)
        if close is not None:
            result = close()
            if inspect.isawaitable(result):
                await result


def _messages_to_contents(messages: Sequence[ProviderMessage]) -> list[dict[str, Any]]:
    return [
        {
            "role": "model" if message.role in {"assistant", "model"} else message.role,
            "parts": [
                {"text": part.text}
                if part.kind == "text"
                else {"inline_data": {"data": part.data, "mime_type": part.mime_type}}
                for part in message.parts
            ],
        }
        for message in messages
    ]


def _schema_to_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    converter = getattr(value, "to_json_dict", None)
    if callable(converter):
        converted = converter()
        if isinstance(converted, Mapping):
            return dict(converted)
    return {}


def _schema_to_gemini_schema(value: Any) -> types.Schema:
    if isinstance(value, types.Schema):
        return value
    return types.Schema.model_validate(_schema_to_mapping(value))


def _extract_text(response: Any) -> str:
    pieces: list[str] = []
    for candidate in getattr(response, "candidates", None) or []:
        for part in getattr(getattr(candidate, "content", None), "parts", None) or []:
            text = getattr(part, "text", None)
            if text:
                pieces.append(str(text))
    return "".join(pieces).strip()


def _usage_mapping(usage: Any) -> dict[str, int]:
    def value(*names: str) -> int:
        for name in names:
            raw = usage.get(name) if isinstance(usage, Mapping) else getattr(usage, name, None)
            if raw is not None:
                try:
                    return max(0, int(raw))
                except (TypeError, ValueError):
                    pass
        return 0

    return {
        "prompt_token_count": value("prompt_token_count", "input_token_count"),
        "cached_content_token_count": value("cached_content_token_count"),
        "candidates_token_count": value("candidates_token_count", "output_token_count"),
    }
