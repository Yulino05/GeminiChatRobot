"""OpenAI-compatible HTTP Provider。

只使用 `httpx.AsyncClient`，适配 OpenAI、DeepSeek、代理服务与本地 Ollama
兼容端点。错误对象只携带类别，不保留响应正文或 Authorization。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from core.llm_providers.protocol import (
    EmbeddingResponse,
    LLMRequest,
    LLMResponse,
    ProviderCapabilities,
    ProviderError,
    ProviderMessage,
    ProviderPart,
    ToolCall,
    ToolDefinition,
)
from core.llm_providers.schema import (
    normalize_json_schema,
    parse_and_validate_json,
    strip_json_fence,
)


class OpenAICompatProvider:
    """通过 `/chat/completions` 与 `/embeddings` 提供离线可 Mock 的兼容通道。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        model: str,
        bg_model: str = "",
        embedding_model: str = "",
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cleaned_url = base_url.strip().rstrip("/")
        if not cleaned_url:
            raise ValueError("OPENAI_COMPAT_BASE_URL 不能为空")
        if not model.strip():
            raise ValueError("OPENAI_COMPAT_MODEL 不能为空")
        self.base_url = cleaned_url
        self.api_key = api_key.strip()
        self.model = model.strip()
        self.bg_model = bg_model.strip() or self.model
        self.embedding_model = embedding_model.strip() or self.model
        self.timeout = max(1.0, float(timeout))
        self._client = client
        self._transport = transport
        self._owns_client = client is None
        self._closed = False
        self._capabilities = ProviderCapabilities(
            supports_web_search=False,
            supports_vision=True,
            supports_structured_schema=True,
            supports_tools=True,
            supports_embeddings=True,
        )

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._capabilities

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers=self._headers(),
                timeout=self.timeout,
                transport=self._transport,
            )
        return self._client

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def generate(self, request: LLMRequest) -> LLMResponse:
        if request.use_web_search:
            raise ProviderError("unsupported_capability", "OpenAI-compatible 通道不支持 web search")
        payload: dict[str, Any] = {
            "model": request.model or self.model,
            "messages": [_message_to_json(message) for message in request.messages],
            "temperature": request.temperature,
        }
        if request.max_output_tokens is not None:
            payload["max_tokens"] = request.max_output_tokens
        if request.tools:
            payload["tools"] = [_tool_to_json(tool) for tool in request.tools]
        if request.response_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "structured_response",
                    "strict": True,
                    "schema": normalize_json_schema(request.response_schema),
                },
            }
        result = await self._post_json("/chat/completions", payload)
        return _parse_chat_response(result, request.response_schema)

    async def embed(
        self,
        texts: Sequence[str],
        *,
        model: str,
        output_dim: int,
    ) -> EmbeddingResponse:
        payload = {"model": model or self.embedding_model, "input": list(texts)}
        result = await self._post_json("/embeddings", payload)
        rows = result.get("data") if isinstance(result, Mapping) else None
        if not isinstance(rows, list):
            raise ProviderError("invalid_embedding_response")
        vectors: list[tuple[float, ...]] = []
        for row in rows:
            values = row.get("embedding") if isinstance(row, Mapping) else None
            if not isinstance(values, list):
                raise ProviderError("invalid_embedding_response")
            vector = tuple(float(value) for value in values)
            if output_dim and len(vector) != output_dim:
                raise ProviderError("embedding_dimension")
            vectors.append(vector)
        if len(vectors) != len(texts):
            raise ProviderError("embedding_count")
        usage = result.get("usage", {}) if isinstance(result, Mapping) else {}
        prompt_tokens = _int_value(usage, "prompt_tokens")
        return EmbeddingResponse(
            vectors=tuple(vectors),
            usage={"prompt_token_count": prompt_tokens},
            provider="openai_compat",
        )

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._client is not None:
            await self._client.aclose()

    async def generate_legacy(self, *, model: str, contents: Any, config: Any) -> LLMResponse:
        """把既有 GeminiLLM 的内容和配置对象转换为中性请求。"""

        messages = _legacy_contents_to_messages(contents)
        system_instruction = getattr(config, "system_instruction", "") or ""
        if system_instruction:
            messages.insert(
                0, ProviderMessage("system", (ProviderPart(text=str(system_instruction)),))
            )
        tools = _legacy_tools_to_definitions(getattr(config, "tools", None))
        schema = _schema_to_mapping(getattr(config, "response_schema", None))
        request = LLMRequest(
            model=model,
            messages=tuple(messages),
            temperature=float(getattr(config, "temperature", 0.0) or 0.0),
            max_output_tokens=getattr(config, "max_output_tokens", None),
            response_schema=schema or None,
            tools=tuple(tools),
            use_web_search=_legacy_has_google_search(getattr(config, "tools", None)),
        )
        return await self.generate(request)

    async def embed_legacy(self, *, model: str, contents: Any, config: Any) -> EmbeddingResponse:
        texts = [str(item) for item in contents] if isinstance(contents, list) else [str(contents)]
        output_dim = int(getattr(config, "output_dimensionality", 0) or 0)
        return await self.embed(texts, model=model, output_dim=output_dim)

    async def _post_json(self, path: str, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        try:
            response = await self._get_client().post(
                path, json=dict(payload), headers=self._headers()
            )
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout") from exc
        except httpx.HTTPError as exc:
            raise ProviderError("network_error") from exc
        if response.status_code == 429:
            raise ProviderError("rate_limit")
        if response.status_code >= 500:
            raise ProviderError("server_error")
        if response.status_code >= 400:
            raise ProviderError(f"http_{response.status_code}")
        try:
            payload_value = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise ProviderError("invalid_json_response") from exc
        if not isinstance(payload_value, Mapping):
            raise ProviderError("invalid_json_response")
        return payload_value


def _parse_chat_response(
    payload: Mapping[str, Any], schema: Mapping[str, Any] | None
) -> LLMResponse:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        raise ProviderError("invalid_chat_response")
    choice = choices[0]
    finish_reason = str(choice.get("finish_reason", "") or "")
    if schema is not None and finish_reason.lower() in {"length", "max_tokens"}:
        raise ProviderError("truncated_output")
    message = choice.get("message", {})
    if not isinstance(message, Mapping):
        raise ProviderError("invalid_chat_response")
    text = _content_to_text(message.get("content"))
    raw_json: Mapping[str, Any] | list[Any] | None = None
    if schema is not None:
        try:
            raw_json = parse_and_validate_json(text, schema)
            text = strip_json_fence(text)
        except ValueError as exc:
            raise ProviderError("schema_validation") from exc
    tool_calls: list[ToolCall] = []
    for item in message.get("tool_calls", []) or []:
        if not isinstance(item, Mapping):
            continue
        function = item.get("function", {})
        if not isinstance(function, Mapping):
            continue
        arguments = function.get("arguments", {})
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError as exc:
                raise ProviderError("tool_arguments_invalid") from exc
        if not isinstance(arguments, Mapping):
            raise ProviderError("tool_arguments_invalid")
        tool_calls.append(ToolCall(str(function.get("name", "")), dict(arguments)))
    usage_raw = payload.get("usage", {})
    usage = {
        "prompt_token_count": _int_value(usage_raw, "prompt_tokens"),
        "cached_content_token_count": _int_value(
            usage_raw.get("prompt_tokens_details", {}) if isinstance(usage_raw, Mapping) else {},
            "cached_tokens",
        ),
        "candidates_token_count": _int_value(usage_raw, "completion_tokens"),
    }
    return LLMResponse(
        text=text,
        tool_calls=tuple(tool_calls),
        finish_reason=finish_reason,
        usage=usage,
        provider="openai_compat",
        raw_json=raw_json,
    )


def _message_to_json(message: ProviderMessage) -> dict[str, Any]:
    text_parts: list[str] = []
    content_parts: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    for index, part in enumerate(message.parts):
        if part.kind == "image":
            import base64

            content_parts.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{part.mime_type};base64,{base64.b64encode(part.data).decode()}"
                    },
                }
            )
        elif part.kind == "tool_call":
            tool_calls.append(
                {
                    "id": f"call_{index}",
                    "type": "function",
                    "function": {
                        "name": part.name,
                        "arguments": json.dumps(dict(part.arguments), ensure_ascii=False),
                    },
                }
            )
        else:
            text_parts.append(part.text)
    if text_parts:
        content_parts.insert(0, {"type": "text", "text": "\n".join(text_parts)})
    has_non_text_part = any(part.kind == "image" for part in message.parts)
    content: Any = content_parts if has_non_text_part else "\n".join(text_parts)
    role = (
        "assistant"
        if message.role == "model"
        else ("tool" if message.role == "function" else message.role)
    )
    payload: dict[str, Any] = {"role": role, "content": content}
    if tool_calls:
        payload["tool_calls"] = tool_calls
        payload["content"] = None
    return payload


def _tool_to_json(tool: ToolDefinition) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": normalize_json_schema(tool.parameters),
        },
    }


def _legacy_contents_to_messages(contents: Any) -> list[ProviderMessage]:
    if isinstance(contents, str):
        return [ProviderMessage("user", (ProviderPart(text=contents),))]
    if not isinstance(contents, list):
        return [ProviderMessage("user", (ProviderPart(text=str(contents)),))]
    messages: list[ProviderMessage] = []
    loose_parts: list[ProviderPart] = []
    for item in contents:
        if isinstance(item, Mapping):
            role = str(item.get("role", "user"))
            parts = tuple(_legacy_part_to_provider(part) for part in item.get("parts", []))
            messages.append(ProviderMessage(role, parts))
            continue
        role = str(getattr(item, "role", "user"))
        sdk_parts = getattr(item, "parts", None)
        if sdk_parts is not None:
            messages.append(
                ProviderMessage(role, tuple(_legacy_part_to_provider(part) for part in sdk_parts))
            )
        else:
            loose_parts.append(_legacy_part_to_provider(item))
    if loose_parts:
        messages.append(ProviderMessage("user", tuple(loose_parts)))
    return messages or [ProviderMessage("user", (ProviderPart(text=""),))]


def _legacy_part_to_provider(part: Any) -> ProviderPart:
    if isinstance(part, Mapping):
        if "text" in part:
            return ProviderPart(text=str(part.get("text", "")))
        if "function_response" in part:
            return ProviderPart(
                kind="tool", text=json.dumps(part["function_response"], ensure_ascii=False)
            )
        if "function_call" in part:
            call = part["function_call"]
            if isinstance(call, Mapping):
                return ProviderPart(
                    kind="tool_call",
                    name=str(call.get("name", "")),
                    arguments=call.get("args", {})
                    if isinstance(call.get("args", {}), Mapping)
                    else {},
                )
        return ProviderPart(text=json.dumps(dict(part), ensure_ascii=False))
    text = getattr(part, "text", None)
    if text:
        return ProviderPart(text=str(text))
    inline = getattr(part, "inline_data", None)
    if inline is not None:
        return ProviderPart(
            kind="image",
            data=getattr(inline, "data", b"") or b"",
            mime_type=str(getattr(inline, "mime_type", "application/octet-stream")),
        )
    function_call = getattr(part, "function_call", None)
    if function_call is not None:
        return ProviderPart(
            kind="tool_call",
            name=str(getattr(function_call, "name", "")),
            arguments=getattr(function_call, "args", {}) or {},
        )
    function_response = getattr(part, "function_response", None)
    if function_response is not None:
        return ProviderPart(kind="tool", text=json.dumps(function_response, ensure_ascii=False))
    return ProviderPart(text=str(part))


def _legacy_tools_to_definitions(tools: Any) -> list[ToolDefinition]:
    definitions: list[ToolDefinition] = []
    for tool in tools or []:
        declarations = getattr(tool, "function_declarations", None) or []
        for declaration in declarations:
            definitions.append(
                ToolDefinition(
                    name=str(getattr(declaration, "name", "")),
                    description=str(getattr(declaration, "description", "") or ""),
                    parameters=_schema_to_mapping(getattr(declaration, "parameters", {})),
                )
            )
    return definitions


def _legacy_has_google_search(tools: Any) -> bool:
    return any(getattr(tool, "google_search", None) is not None for tool in tools or [])


def _schema_to_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    converter = getattr(value, "to_json_dict", None)
    if callable(converter):
        converted = converter()
        if isinstance(converted, Mapping):
            return dict(converted)
    return {}


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(item.get("text", ""))
            for item in content
            if isinstance(item, Mapping) and item.get("type") == "text"
        )
    return "" if content is None else str(content)


def _int_value(value: Any, key: str) -> int:
    raw = value.get(key, 0) if isinstance(value, Mapping) else 0
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0
