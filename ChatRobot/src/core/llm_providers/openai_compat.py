"""OpenAI-compatible HTTP Provider。

只使用 `httpx.AsyncClient`，适配 OpenAI、DeepSeek、代理服务与本地 Ollama
兼容端点。错误对象只携带脱敏类别，不保留响应正文、提示词或 Authorization。
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from core.llm_providers.protocol import (
    EmbeddingResponse,
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderCapabilities,
    ProviderCapability,
    ProviderError,
    ProviderMessage,
    ToolCall,
    ToolDefinition,
    normalize_model_slot,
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
            supports_chat=True,
            supports_web_search=False,
            supports_vision=True,
            supports_structured_schema=True,
            supports_tools=True,
            supports_embeddings=True,
            supports_thinking=False,
            supports_prefix_cache=False,
        )

    @property
    def name(self) -> str:
        return "openai_compat"

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._capabilities

    def resolve_model(
        self,
        slot: ModelSlot | str = ModelSlot.CHAT,
        *,
        explicit_model: str = "",
    ) -> str:
        """按槽位解析 OpenAI-compatible 自身模型 ID，避免透传 Gemini 模型名。"""
        cleaned = str(explicit_model or "").strip()
        if cleaned:
            return cleaned
        normalized_slot = normalize_model_slot(slot)
        if normalized_slot is ModelSlot.EMBEDDING:
            return self.embedding_model
        if normalized_slot in {ModelSlot.BACKGROUND, ModelSlot.SUMMARY, ModelSlot.REFLECTION}:
            return self.bg_model
        return self.model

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
        capability = request.effective_capability()
        if request.use_web_search or capability is ProviderCapability.WEB_SEARCH:
            raise ProviderError(
                "unsupported_capability",
                "OpenAI-compatible 通道不支持 web_search",
                capability=ProviderCapability.WEB_SEARCH,
                provider=self.name,
            )
        if capability is ProviderCapability.THINKING:
            raise ProviderError(
                "unsupported_capability",
                "OpenAI-compatible 通道不支持显式 thinking 能力",
                capability=ProviderCapability.THINKING,
                provider=self.name,
            )
        resolved_model = self.resolve_model(request.model_slot, explicit_model=request.model)
        messages_payload = _messages_to_json(
            request.messages,
            system_instruction=request.system_instruction,
        )
        payload: dict[str, Any] = {
            "model": resolved_model,
            "messages": messages_payload,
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
        result = await self._post_json(
            "/chat/completions",
            payload,
            capability=capability,
            model=resolved_model,
        )
        return _parse_chat_response(
            result,
            request.response_schema,
            capability=capability,
            model=resolved_model,
            provider=self.name,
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
        del task_type
        capability = ProviderCapability.EMBEDDING
        resolved_model = self.resolve_model(model_slot, explicit_model=model)
        payload = {"model": resolved_model, "input": list(texts)}
        result = await self._post_json(
            "/embeddings",
            payload,
            capability=capability,
            model=resolved_model,
        )
        rows = result.get("data") if isinstance(result, Mapping) else None
        if not isinstance(rows, list):
            raise ProviderError(
                "invalid_embedding_response",
                "OpenAI-compatible 向量响应缺少 data 数组",
                capability=capability,
                provider=self.name,
                model=resolved_model,
            )
        vectors: list[tuple[float, ...]] = []
        for row in rows:
            values = row.get("embedding") if isinstance(row, Mapping) else None
            if not isinstance(values, list):
                raise ProviderError(
                    "invalid_embedding_response",
                    "OpenAI-compatible 向量条目缺少 embedding",
                    capability=capability,
                    provider=self.name,
                    model=resolved_model,
                )
            vector = tuple(float(value) for value in values)
            if output_dim and len(vector) != output_dim:
                raise ProviderError(
                    "embedding_dimension",
                    "OpenAI-compatible 向量维度与预期不一致",
                    capability=capability,
                    provider=self.name,
                    model=resolved_model,
                )
            vectors.append(vector)
        if len(vectors) != len(texts):
            raise ProviderError(
                "embedding_count",
                "OpenAI-compatible 向量条数与输入不一致",
                capability=capability,
                provider=self.name,
                model=resolved_model,
            )
        usage = result.get("usage", {}) if isinstance(result, Mapping) else {}
        prompt_tokens = _int_value(usage, "prompt_tokens")
        return EmbeddingResponse(
            vectors=tuple(vectors),
            usage={"prompt_token_count": prompt_tokens},
            provider=self.name,
            model=resolved_model,
        )

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._client is not None:
            await self._client.aclose()

    async def _post_json(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        capability: ProviderCapability,
        model: str = "",
    ) -> Mapping[str, Any]:
        try:
            response = await self._get_client().post(
                path, json=dict(payload), headers=self._headers()
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(
                "timeout",
                "OpenAI-compatible 请求超时",
                capability=capability,
                provider=self.name,
                model=model,
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                "network_error",
                "OpenAI-compatible 网络请求失败",
                capability=capability,
                provider=self.name,
                model=model,
            ) from exc
        if response.status_code == 401:
            raise ProviderError(
                "auth_error",
                "OpenAI-compatible 鉴权失败",
                capability=capability,
                provider=self.name,
                model=model,
            )
        if response.status_code == 403:
            raise ProviderError(
                "permission_denied",
                "OpenAI-compatible 权限不足",
                capability=capability,
                provider=self.name,
                model=model,
            )
        if response.status_code == 429:
            raise ProviderError(
                "rate_limit",
                "OpenAI-compatible 触发速率限制",
                capability=capability,
                provider=self.name,
                model=model,
            )
        if response.status_code >= 500:
            raise ProviderError(
                "server_error",
                f"OpenAI-compatible 上游服务错误(http_{response.status_code})",
                capability=capability,
                provider=self.name,
                model=model,
            )
        if response.status_code >= 400:
            raise ProviderError(
                "invalid_request",
                f"OpenAI-compatible 请求无效(http_{response.status_code})",
                capability=capability,
                provider=self.name,
                model=model,
            )
        try:
            payload_value = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise ProviderError(
                "invalid_json_response",
                "OpenAI-compatible 响应非合法 JSON",
                capability=capability,
                provider=self.name,
                model=model,
            ) from exc
        if not isinstance(payload_value, Mapping):
            raise ProviderError(
                "invalid_json_response",
                "OpenAI-compatible 响应根对象无效",
                capability=capability,
                provider=self.name,
                model=model,
            )
        return payload_value


def _parse_chat_response(
    payload: Mapping[str, Any],
    schema: Mapping[str, Any] | None,
    *,
    capability: ProviderCapability,
    model: str,
    provider: str,
) -> LLMResponse:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        raise ProviderError(
            "invalid_chat_response",
            "OpenAI-compatible 响应缺少 choices",
            capability=capability,
            provider=provider,
            model=model,
        )
    choice = choices[0]
    finish_reason = str(choice.get("finish_reason", "") or "")
    if schema is not None and finish_reason.lower() in {"length", "max_tokens"}:
        raise ProviderError(
            "truncated_output",
            "OpenAI-compatible 结构化输出因 MAX_TOKENS 被截断",
            capability=capability,
            provider=provider,
            model=model,
        )
    message = choice.get("message", {})
    if not isinstance(message, Mapping):
        raise ProviderError(
            "invalid_chat_response",
            "OpenAI-compatible 响应缺少 message 对象",
            capability=capability,
            provider=provider,
            model=model,
        )
    text = _content_to_text(message.get("content"))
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
                raise ProviderError(
                    "tool_arguments_invalid",
                    "OpenAI-compatible 工具调用参数非合法 JSON",
                    capability=capability,
                    provider=provider,
                    model=model,
                ) from exc
        if not isinstance(arguments, Mapping):
            raise ProviderError(
                "tool_arguments_invalid",
                "OpenAI-compatible 工具调用参数不是对象",
                capability=capability,
                provider=provider,
                model=model,
            )
        tool_calls.append(
            ToolCall(
                name=str(function.get("name", "")),
                arguments=dict(arguments),
                call_id=str(item.get("id", "") or ""),
            )
        )
    if not text and not tool_calls and finish_reason.lower() == "content_filter":
        raise ProviderError(
            "content_blocked",
            "OpenAI-compatible 响应被内容策略拦截",
            capability=capability,
            provider=provider,
            model=model,
        )
    raw_json: Mapping[str, Any] | list[Any] | None = None
    if schema is not None:
        try:
            raw_json = parse_and_validate_json(text, schema)
            text = strip_json_fence(text)
        except ValueError as exc:
            err_code = str(exc.args[0]) if exc.args else ""
            category = (
                "invalid_json_response"
                if err_code == "structured_json_invalid"
                else "schema_validation"
            )
            raise ProviderError(
                category,
                "OpenAI-compatible 结构化输出校验失败",
                capability=capability,
                provider=provider,
                model=model,
            ) from exc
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
        provider=provider,
        model=model,
        raw_json=raw_json,
    )


def _messages_to_json(
    messages: Sequence[ProviderMessage],
    *,
    system_instruction: str = "",
) -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    if system_instruction.strip():
        output.append({"role": "system", "content": system_instruction})

    pending_call_ids: list[tuple[str, str]] = []
    call_seq = 0
    for message in messages:
        tool_result_parts = [part for part in message.parts if part.kind in {"tool_result", "tool"}]
        other_parts = [part for part in message.parts if part.kind not in {"tool_result", "tool"}]
        if tool_result_parts and not other_parts:
            for part in tool_result_parts:
                matched_id = part.call_id
                if not matched_id and pending_call_ids:
                    for idx, (cid, cname) in enumerate(pending_call_ids):
                        if not part.name or cname == part.name:
                            matched_id = cid
                            pending_call_ids.pop(idx)
                            break
                    if not matched_id and pending_call_ids:
                        matched_id = pending_call_ids.pop(0)[0]
                content_str = (
                    json.dumps(dict(part.response), ensure_ascii=False)
                    if part.response
                    else part.text
                )
                tool_msg: dict[str, Any] = {
                    "role": "tool",
                    "content": content_str,
                }
                if matched_id:
                    tool_msg["tool_call_id"] = matched_id
                if part.name:
                    tool_msg["name"] = part.name
                output.append(tool_msg)
            continue

        text_parts: list[str] = []
        content_parts: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        for part in message.parts:
            if part.kind == "image":
                content_parts.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": (
                                f"data:{part.mime_type or 'image/jpeg'};base64,"
                                f"{base64.b64encode(part.data).decode('ascii')}"
                            )
                        },
                    }
                )
            elif part.kind == "tool_call":
                call_id = part.call_id or f"call_{call_seq}"
                call_seq += 1
                pending_call_ids.append((call_id, part.name))
                tool_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": part.name,
                            "arguments": json.dumps(dict(part.arguments), ensure_ascii=False),
                        },
                    }
                )
            elif part.kind in {"tool_result", "tool"}:
                serialized = (
                    json.dumps(dict(part.response), ensure_ascii=False)
                    if part.response
                    else part.text
                )
                text_parts.append(serialized)
            else:
                text_parts.append(part.text)
        if text_parts:
            content_parts.insert(0, {"type": "text", "text": "\n".join(text_parts)})
        has_non_text_part = any(part.kind == "image" for part in message.parts)
        content: Any = content_parts if has_non_text_part else "\n".join(text_parts)
        role_raw = (message.role or "user").strip().lower()
        role = (
            "assistant"
            if role_raw in {"model", "assistant"}
            else ("tool" if role_raw == "function" else role_raw)
        )
        payload: dict[str, Any] = {"role": role, "content": content}
        if tool_calls:
            payload["tool_calls"] = tool_calls
            payload["content"] = "\n".join(text_parts) if text_parts else None
        output.append(payload)
    return output


def _tool_to_json(tool: ToolDefinition) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": normalize_json_schema(tool.parameters),
        },
    }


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
