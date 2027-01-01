"""Gemini 原生 Provider。

Google SDK 对象只在本模块内出现。中性 `generate()` / `embed()` 完整覆盖多轮
工具回合、思考档位、联网搜索、多模态图片与结构化 Schema 校验。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from google import genai
from google.genai import types

from core.llm_providers.protocol import (
    EmbeddingResponse,
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderCapabilities,
    ProviderCapability,
    ProviderError,
    ProviderMessage,
    ProviderPart,
    ToolCall,
    ToolDefinition,
    normalize_model_slot,
)
from core.llm_providers.schema import parse_and_validate_json, strip_json_fence

_BLOCKED_FINISH_REASONS: frozenset[str] = frozenset(
    {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION"}
)
_DEFAULT_CHAT_TIMEOUT_SECONDS: float = 60.0
_DEFAULT_BG_TIMEOUT_SECONDS: float = 90.0
_TRANSPORT_EXCEPTION_TYPES: tuple[tuple[str, str], ...] = (
    ("httpx", "TransportError"),
    ("httpx", "NetworkError"),
    ("httpx", "ProtocolError"),
    ("httpx", "ProxyError"),
    ("httpcore", "NetworkError"),
    ("httpcore", "ProtocolError"),
    ("httpcore", "ProxyError"),
    ("httpcore", "ConnectError"),
    ("httpcore", "ReadError"),
    ("httpcore", "WriteError"),
    ("aiohttp", "ClientConnectionError"),
    ("aiohttp", "ServerDisconnectedError"),
    ("aiohttp", "ClientPayloadError"),
    ("ssl", "SSLError"),
)
_NETWORK_ERROR_MARKERS: tuple[str, ...] = (
    "CONNECTERROR",
    "PROXYERROR",
    "REMOTEPROTOCOLERROR",
    "LOCALPROTOCOLERROR",
    "PROTOCOLERROR",
    "READERROR",
    "WRITEERROR",
    "CLOSEERROR",
    "NETWORKERROR",
    "NETWORK",
    "DNS",
    "SSL",
    "EOF OCCURRED",
    "CONNECTION RESET",
    "CONNECTION ABORTED",
    "CONNECTION REFUSED",
    "SERVER DISCONNECTED",
    "DISCONNECTED",
)


class GeminiProvider:
    """惰性创建 Gemini 客户端并执行供应商无关请求。"""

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
            supports_chat=True,
            supports_web_search=True,
            supports_vision=True,
            supports_structured_schema=True,
            supports_tools=True,
            supports_embeddings=True,
            supports_thinking=True,
            supports_prefix_cache=True,
        )

    @property
    def name(self) -> str:
        return "gemini"

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._capabilities

    def resolve_model(
        self,
        slot: ModelSlot | str = ModelSlot.CHAT,
        *,
        explicit_model: str = "",
    ) -> str:
        """按能力槽位解析 Gemini 自身模型 ID，显式 model 覆盖优先。"""
        cleaned = str(explicit_model or "").strip()
        if cleaned:
            return cleaned
        normalized_slot = normalize_model_slot(slot)
        if normalized_slot is ModelSlot.EMBEDDING:
            resolved = str(getattr(self.settings, "gemini_embedding_model", "") or "").strip()
        elif normalized_slot is ModelSlot.SUMMARY:
            resolved = str(
                getattr(self.settings, "summary_model", "")
                or getattr(self.settings, "gemini_summary_model", "")
                or getattr(self.settings, "gemini_model", "")
                or ""
            ).strip()
        elif normalized_slot is ModelSlot.REFLECTION:
            resolved = str(
                getattr(self.settings, "reflection_model", "")
                or getattr(self.settings, "gemini_reflection_model", "")
                or getattr(self.settings, "bg_model", "")
                or getattr(self.settings, "gemini_bg_model", "")
                or getattr(self.settings, "gemini_model", "")
                or ""
            ).strip()
        elif normalized_slot is ModelSlot.BACKGROUND:
            resolved = str(
                getattr(self.settings, "bg_model", "")
                or getattr(self.settings, "gemini_bg_model", "")
                or getattr(self.settings, "gemini_model", "")
                or ""
            ).strip()
        else:
            resolved = str(getattr(self.settings, "gemini_model", "") or "").strip()
        if not resolved:
            raise ProviderError(
                "invalid_request",
                f"Gemini 未配置槽位模型({normalized_slot.value})",
                capability=(
                    ProviderCapability.EMBEDDING
                    if normalized_slot is ModelSlot.EMBEDDING
                    else ProviderCapability.CHAT
                ),
                provider=self.name,
            )
        return resolved

    def get_default_client(self) -> Any:
        """惰性创建并返回默认 Gemini SDK 客户端（不经过外部 client_getter 钩子，防止递归）。"""
        key = str(getattr(self.settings, "gemini_api_key", "") or "")
        if not key:
            raise ProviderError(
                "auth_error",
                "未配置 GEMINI_API_KEY",
                provider=self.name,
            )
        if self._client is None or self._client_api_key != key:
            self._client = genai.Client(api_key=key)
            self._client_api_key = key
        return self._client

    def get_client(self) -> Any:
        if self._client_getter is not None:
            self._client = self._client_getter()
            return self._client
        return self.get_default_client()

    def _resolve_timeout_seconds(
        self,
        *,
        slot: ModelSlot | str,
        capability: ProviderCapability,
    ) -> float:
        """按槽位与能力解析请求级超时：对话默认 60.0s，后台/摘要/反思/识图/向量默认 90.0s。"""
        normalized_slot = normalize_model_slot(slot)
        is_chat = normalized_slot is ModelSlot.CHAT and capability not in {
            ProviderCapability.BACKGROUND_STRUCTURED,
            ProviderCapability.VISION,
            ProviderCapability.EMBEDDING,
        }
        attr_name = "llm_chat_timeout_seconds" if is_chat else "llm_bg_timeout_seconds"
        default_val = _DEFAULT_CHAT_TIMEOUT_SECONDS if is_chat else _DEFAULT_BG_TIMEOUT_SECONDS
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

    async def generate(self, request: LLMRequest) -> LLMResponse:
        capability = request.effective_capability()
        resolved_model = self.resolve_model(request.model_slot, explicit_model=request.model)
        system_instruction, contents = _messages_to_gemini_contents(
            request.messages,
            system_instruction=request.system_instruction,
        )
        config_kwargs: dict[str, Any] = {
            "temperature": request.temperature,
        }
        if request.max_output_tokens is not None:
            config_kwargs["max_output_tokens"] = request.max_output_tokens
        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction
        thinking_cfg = _build_gemini_thinking_config(request.thinking_level)
        if thinking_cfg is not None:
            config_kwargs["thinking_config"] = thinking_cfg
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
                        _tool_definition_to_gemini(tool) for tool in request.tools
                    ]
                )
            )
        if tools:
            config_kwargs["tools"] = tools

        timeout_seconds = self._resolve_timeout_seconds(
            slot=request.model_slot,
            capability=capability,
        )
        try:
            response = await asyncio.wait_for(
                self.get_client().aio.models.generate_content(
                    model=resolved_model,
                    contents=contents,
                    config=types.GenerateContentConfig(**config_kwargs),
                ),
                timeout=timeout_seconds,
            )
        except Exception as exc:
            raise _classify_gemini_error(
                exc,
                capability=capability,
                provider=self.name,
                model=resolved_model,
            ) from exc

        return _parse_gemini_response(
            response,
            schema=request.response_schema,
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
        capability = ProviderCapability.EMBEDDING
        resolved_model = self.resolve_model(model_slot, explicit_model=model)
        timeout_seconds = self._resolve_timeout_seconds(
            slot=model_slot,
            capability=capability,
        )
        try:
            response = await asyncio.wait_for(
                self.get_client().aio.models.embed_content(
                    model=resolved_model,
                    contents=list(texts),
                    config=types.EmbedContentConfig(
                        task_type=task_type,
                        output_dimensionality=output_dim,
                    ),
                ),
                timeout=timeout_seconds,
            )
        except Exception as exc:
            raise _classify_gemini_error(
                exc,
                capability=capability,
                provider=self.name,
                model=resolved_model,
            ) from exc

        raw_embeddings = getattr(response, "embeddings", None) or []
        vectors: list[tuple[float, ...]] = []
        for embedding in raw_embeddings:
            raw_values = getattr(embedding, "values", None)
            if not raw_values:
                raise ProviderError(
                    "invalid_embedding_response",
                    "Gemini 向量响应缺少 values",
                    capability=capability,
                    provider=self.name,
                    model=resolved_model,
                )
            vector = tuple(float(value) for value in raw_values)
            if output_dim and len(vector) != output_dim:
                raise ProviderError(
                    "embedding_dimension",
                    "Gemini 向量维度与预期不一致",
                    capability=capability,
                    provider=self.name,
                    model=resolved_model,
                )
            vectors.append(vector)
        if len(vectors) != len(texts):
            raise ProviderError(
                "embedding_count",
                "Gemini 向量条数与输入不一致",
                capability=capability,
                provider=self.name,
                model=resolved_model,
            )
        return EmbeddingResponse(
            vectors=tuple(vectors),
            usage=_usage_mapping(getattr(response, "usage_metadata", None)),
            provider=self.name,
            model=resolved_model,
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


def _tool_definition_to_gemini(tool: ToolDefinition) -> types.FunctionDeclaration:
    return types.FunctionDeclaration(
        name=tool.name,
        description=tool.description,
        parameters=_schema_to_gemini_schema(tool.parameters),
    )


def _build_gemini_thinking_config(thinking_level: str | None) -> types.ThinkingConfig | None:
    level = (thinking_level or "").strip().lower()
    if not level or not hasattr(types, "ThinkingConfig"):
        return None
    thinking_levels = getattr(types, "ThinkingLevel", None)
    thinking_enum = getattr(thinking_levels, level.upper(), None)
    if thinking_enum is None:
        return None
    try:
        return types.ThinkingConfig(thinking_level=thinking_enum)
    except Exception:
        return None


def _provider_part_to_gemini_part(part: ProviderPart) -> types.Part:
    if part.kind == "image":
        return types.Part.from_bytes(
            data=part.data,
            mime_type=part.mime_type or "image/jpeg",
        )
    if part.kind == "tool_call":
        return types.Part.from_function_call(
            name=part.name,
            args=dict(part.arguments),
        )
    if part.kind in {"tool_result", "tool"}:
        payload: dict[str, Any]
        if part.response:
            payload = dict(part.response)
        elif part.text:
            try:
                parsed = json.loads(part.text)
                payload = dict(parsed) if isinstance(parsed, Mapping) else {"result": parsed}
            except json.JSONDecodeError:
                payload = {"result": part.text}
        else:
            payload = {}
        return types.Part.from_function_response(
            name=part.name or "tool",
            response=payload,
        )
    return types.Part.from_text(text=part.text)


def _messages_to_gemini_contents(
    messages: Sequence[ProviderMessage],
    *,
    system_instruction: str = "",
) -> tuple[str, list[types.Content]]:
    system_chunks: list[str] = []
    if system_instruction.strip():
        system_chunks.append(system_instruction)
    contents: list[types.Content] = []
    for message in messages:
        role_raw = (message.role or "user").strip().lower()
        if role_raw == "system":
            text = "\n".join(part.text for part in message.parts if part.text)
            if text.strip():
                system_chunks.append(text)
            continue
        role = "model" if role_raw in {"assistant", "model"} else "user"
        parts = [_provider_part_to_gemini_part(part) for part in message.parts]
        contents.append(types.Content(role=role, parts=parts))
    combined_system = "\n".join(chunk for chunk in system_chunks if chunk)
    return combined_system, contents


def _parse_gemini_response(
    response: Any,
    *,
    schema: Mapping[str, Any] | None,
    capability: ProviderCapability,
    model: str,
    provider: str,
) -> LLMResponse:
    candidates = getattr(response, "candidates", None) or []
    first_candidate = candidates[0] if candidates else None
    raw_reason = (
        getattr(first_candidate, "finish_reason", None) if first_candidate is not None else None
    )
    if raw_reason is None and first_candidate is not None:
        raw_reason = getattr(first_candidate, "finishReason", None)
    finish_reason = str(getattr(raw_reason, "name", raw_reason) or "")
    reason_upper = finish_reason.upper()

    calls: list[ToolCall] = []
    for candidate in candidates:
        for part in getattr(getattr(candidate, "content", None), "parts", None) or []:
            function_call = getattr(part, "function_call", None)
            if function_call is not None and getattr(function_call, "name", None):
                raw_args = getattr(function_call, "args", None)
                if raw_args is None:
                    args_dict: dict[str, Any] = {}
                elif isinstance(raw_args, Mapping):
                    args_dict = dict(raw_args)
                else:
                    raise ProviderError(
                        "tool_arguments_invalid",
                        "Gemini 工具调用参数格式无效",
                        capability=capability,
                        provider=provider,
                        model=model,
                    )
                calls.append(ToolCall(name=str(function_call.name), arguments=args_dict))

    text = _extract_text(response)
    if not text and not calls and reason_upper in _BLOCKED_FINISH_REASONS:
        raise ProviderError(
            "content_blocked",
            "Gemini 响应被安全策略拦截",
            capability=capability,
            provider=provider,
            model=model,
        )

    raw_json: Mapping[str, Any] | list[Any] | None = None
    if schema is not None:
        if reason_upper.endswith("MAX_TOKENS") or reason_upper == "LENGTH":
            raise ProviderError(
                "truncated_output",
                "Gemini 结构化输出因 MAX_TOKENS 达到上限被截断",
                capability=capability,
                provider=provider,
                model=model,
            )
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
                "Gemini 结构化输出校验失败",
                capability=capability,
                provider=provider,
                model=model,
            ) from exc

    usage_raw = getattr(response, "usage_metadata", None)
    thoughts_raw = (
        getattr(usage_raw, "thoughts_token_count", None) if usage_raw is not None else None
    )
    thoughts_tokens = (
        int(thoughts_raw)
        if isinstance(thoughts_raw, int) and not isinstance(thoughts_raw, bool) and thoughts_raw > 0
        else None
    )
    return LLMResponse(
        text=text,
        tool_calls=tuple(calls),
        finish_reason=finish_reason,
        usage=_usage_mapping(usage_raw),
        provider=provider,
        model=model,
        raw_json=raw_json,
        thoughts_token_count=thoughts_tokens,
    )


def _classify_gemini_error(
    exc: BaseException,
    *,
    capability: ProviderCapability,
    provider: str,
    model: str = "",
) -> ProviderError:
    if isinstance(exc, ProviderError):
        if exc.capability and exc.provider and (exc.model or not model):
            return exc
        return ProviderError(
            exc.category,
            exc.safe_message,
            retryable=exc.retryable,
            capability=exc.capability or capability,
            provider=exc.provider or provider,
            model=exc.model or model,
            counts_toward_circuit=exc.counts_toward_circuit,
        )
    if isinstance(exc, TimeoutError):
        return ProviderError(
            "timeout", "Gemini 请求超时", capability=capability, provider=provider, model=model
        )
    if isinstance(exc, (ConnectionError, OSError)):
        return ProviderError(
            "network_error",
            "Gemini 网络连接失败",
            capability=capability,
            provider=provider,
            model=model,
        )

    status_code = _extract_status_code(exc)
    if status_code == 401:
        return ProviderError(
            "auth_error", "Gemini 鉴权失败", capability=capability, provider=provider, model=model
        )
    if status_code == 403:
        return ProviderError(
            "permission_denied",
            "Gemini 权限不足",
            capability=capability,
            provider=provider,
            model=model,
        )
    if status_code == 429:
        return ProviderError(
            "rate_limit",
            "Gemini 触发速率或配额限制",
            capability=capability,
            provider=provider,
            model=model,
        )
    if status_code is not None and status_code >= 500:
        return ProviderError(
            "server_error",
            "Gemini 上游服务暂时不可用",
            capability=capability,
            provider=provider,
            model=model,
        )
    if status_code is not None and status_code >= 400:
        return ProviderError(
            "invalid_request",
            "Gemini 请求参数被拒绝",
            capability=capability,
            provider=provider,
            model=model,
        )

    marker = f"{type(exc).__name__} {getattr(exc, 'status', '')} {exc}".upper()
    if any(token in marker for token in ("DEADLINE_EXCEEDED", "TIMED OUT", "TIMEOUT")):
        return ProviderError(
            "timeout", "Gemini 请求超时", capability=capability, provider=provider, model=model
        )
    if any(token in marker for token in ("RESOURCE_EXHAUSTED", "RATE_LIMIT", "QUOTA", "429")):
        return ProviderError(
            "rate_limit",
            "Gemini 触发速率或配额限制",
            capability=capability,
            provider=provider,
            model=model,
        )
    if any(token in marker for token in ("API_KEY_INVALID", "INVALID_API_KEY", "UNAUTHENTICATED")):
        return ProviderError(
            "auth_error", "Gemini 鉴权失败", capability=capability, provider=provider, model=model
        )
    if "PERMISSION_DENIED" in marker:
        return ProviderError(
            "permission_denied",
            "Gemini 权限不足",
            capability=capability,
            provider=provider,
            model=model,
        )
    if any(token in marker for token in ("SAFETY", "BLOCKED", "PROHIBITED")):
        return ProviderError(
            "content_blocked",
            "Gemini 内容被安全策略拦截",
            capability=capability,
            provider=provider,
            model=model,
        )
    if "INVALID_ARGUMENT" in marker:
        return ProviderError(
            "invalid_request",
            "Gemini 请求参数无效",
            capability=capability,
            provider=provider,
            model=model,
        )
    if any(token in marker for token in ("UNAVAILABLE", "INTERNAL", "503", "502", "504", "500")):
        return ProviderError(
            "server_error",
            "Gemini 上游服务暂时不可用",
            capability=capability,
            provider=provider,
            model=model,
        )
    if _is_transport_exception(exc) or any(token in marker for token in _NETWORK_ERROR_MARKERS):
        return ProviderError(
            "network_error",
            "Gemini 网络连接失败",
            capability=capability,
            provider=provider,
            model=model,
        )
    return ProviderError(
        "unknown_error",
        "Gemini 调用发生未分类异常",
        capability=capability,
        provider=provider,
        model=model,
    )


def _is_transport_exception(exc: BaseException) -> bool:
    """判定异常类是否属于明确的底层传输/网络异常类型。"""
    for cls in type(exc).__mro__:
        mod = (getattr(cls, "__module__", "") or "").split(".", 1)[0].lower()
        if (mod, cls.__name__) in _TRANSPORT_EXCEPTION_TYPES:
            return True
    return False


def _extract_status_code(exc: BaseException) -> int | None:
    for candidate in (
        getattr(exc, "code", None),
        getattr(exc, "status_code", None),
        getattr(getattr(exc, "response", None), "status_code", None),
    ):
        if (
            isinstance(candidate, int)
            and not isinstance(candidate, bool)
            and 100 <= candidate <= 599
        ):
            return candidate
    return None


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
    saw_parts = False
    for candidate in getattr(response, "candidates", None) or []:
        parts = getattr(getattr(candidate, "content", None), "parts", None) or []
        if parts:
            saw_parts = True
        for part in parts:
            if getattr(part, "thought", False):
                continue
            text = getattr(part, "text", None)
            if text:
                pieces.append(str(text))
    if pieces:
        return "".join(pieces).strip()
    if saw_parts:
        return ""
    return str(getattr(response, "text", None) or "").strip()


def _usage_mapping(usage: Any) -> dict[str, int]:
    def value(*names: str) -> int:
        for name in names:
            raw = usage.get(name) if isinstance(usage, Mapping) else getattr(usage, name, None)
            if raw is not None and not isinstance(raw, bool):
                try:
                    return max(0, int(raw))
                except (TypeError, ValueError):
                    pass
        return 0

    return {
        "prompt_token_count": value("prompt_token_count", "input_token_count"),
        "cached_content_token_count": value(
            "cached_content_token_count", "cachedContentTokenCount"
        ),
        "candidates_token_count": value("candidates_token_count", "output_token_count"),
    }
