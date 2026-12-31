"""中性 LLM Provider DTO 与能力协议。

本模块不导入任何具体厂商 SDK。Gemini 与 OpenAI-compatible 适配器只能在
各自实现模块内处理厂商对象，核心门面与 ProviderRouter 仅通过这些不可变 DTO 通信。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol


class ProviderCapability(StrEnum):
    """8 项稳定 Provider 能力名。"""

    CHAT = "chat"
    BACKGROUND_STRUCTURED = "background_structured"
    VISION = "vision"
    WEB_SEARCH = "web_search"
    EMBEDDING = "embedding"
    THINKING = "thinking"
    PREFIX_CACHE = "prefix_cache"
    TOOLS = "tools"


ALL_PROVIDER_CAPABILITIES: tuple[ProviderCapability, ...] = tuple(ProviderCapability)


class ModelSlot(StrEnum):
    """供应商无关的模型槽位，避免跨厂商透传厂商专属模型 ID。"""

    CHAT = "chat"
    BACKGROUND = "background"
    SUMMARY = "summary"
    REFLECTION = "reflection"
    EMBEDDING = "embedding"


RETRYABLE_CIRCUIT_ERROR_CATEGORIES: frozenset[str] = frozenset(
    {
        "timeout",
        "network_error",
        "rate_limit",
        "server_error",
        "invalid_json_response",
        "schema_validation",
        "truncated_output",
        "embedding_dimension",
        "invalid_chat_response",
        "invalid_embedding_response",
        "embedding_count",
    }
)

CAPABILITY_FAILOVER_ERROR_CATEGORIES: frozenset[str] = frozenset({"unsupported_capability"})

NON_RETRYABLE_ERROR_CATEGORIES: frozenset[str] = frozenset(
    {
        "auth_error",
        "permission_denied",
        "invalid_request",
        "content_blocked",
        "tool_arguments_invalid",
    }
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"Bearer\s+[A-Za-z0-9._\-+/=]+", re.IGNORECASE),
    re.compile(r"AIza[0-9A-Za-z_\-]{8,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)(api[_-]?key|token|cookie|authorization|secret)\s*[:=]\s*[^\s,;]+"),
)
_MAX_SAFE_MESSAGE_LEN = 160


def normalize_capability(capability: ProviderCapability | str) -> ProviderCapability:
    """将字符串或枚举归一化为稳定 ProviderCapability。"""
    if isinstance(capability, ProviderCapability):
        return capability
    normalized = str(capability or "").strip().lower()
    return ProviderCapability(normalized)


def normalize_model_slot(slot: ModelSlot | str) -> ModelSlot:
    """将字符串或枚举归一化为稳定 ModelSlot。"""
    if isinstance(slot, ModelSlot):
        return slot
    normalized = str(slot or "").strip().lower() or ModelSlot.CHAT.value
    return ModelSlot(normalized)


def sanitize_provider_error_message(message: str, category: str) -> str:
    """脱敏并裁剪错误消息，确保永不包含密钥、Cookie、提示词或上游响应正文。"""
    cleaned = " ".join(str(message or "").splitlines()).strip()
    if not cleaned:
        return str(category or "provider_error").strip() or "provider_error"
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub("[REDACTED]", cleaned)
    if len(cleaned) > _MAX_SAFE_MESSAGE_LEN:
        cleaned = cleaned[:_MAX_SAFE_MESSAGE_LEN].rstrip() + "..."
    return cleaned


@dataclass(frozen=True)
class ProviderCapabilities:
    """供应商 8 项能力矩阵（保留历史布尔字段向后兼容）。"""

    supports_web_search: bool = False
    supports_vision: bool = False
    supports_structured_schema: bool = False
    supports_tools: bool = False
    supports_embeddings: bool = False
    supports_chat: bool = True
    supports_thinking: bool = False
    supports_prefix_cache: bool = False

    def supports(self, capability: ProviderCapability | str) -> bool:
        """统一按稳定能力名判定支持情况，未知能力 fail-closed 返回 False。"""
        try:
            cap = normalize_capability(capability)
        except ValueError:
            return False
        mapping = {
            ProviderCapability.CHAT: self.supports_chat,
            ProviderCapability.BACKGROUND_STRUCTURED: self.supports_structured_schema,
            ProviderCapability.VISION: self.supports_vision,
            ProviderCapability.WEB_SEARCH: self.supports_web_search,
            ProviderCapability.EMBEDDING: self.supports_embeddings,
            ProviderCapability.THINKING: self.supports_thinking,
            ProviderCapability.PREFIX_CACHE: self.supports_prefix_cache,
            ProviderCapability.TOOLS: self.supports_tools,
        }
        return bool(mapping[cap])

    def supported_capabilities(self) -> frozenset[ProviderCapability]:
        """返回所有受支持的稳定能力集合。"""
        return frozenset(cap for cap in ALL_PROVIDER_CAPABILITIES if self.supports(cap))


@dataclass(frozen=True)
class ProviderPart:
    """一段供应商无关内容，可表示文本、图片、工具调用或工具结果。"""

    kind: str = "text"
    text: str = ""
    data: bytes = b""
    mime_type: str = ""
    name: str = ""
    arguments: Mapping[str, Any] = field(default_factory=dict)
    call_id: str = ""
    response: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderMessage:
    """一条供应商无关消息。"""

    role: str
    parts: tuple[ProviderPart, ...] = ()


@dataclass(frozen=True)
class ToolDefinition:
    """Function Calling 工具声明。"""

    name: str
    description: str = ""
    parameters: Mapping[str, Any] = field(default_factory=dict)

    def model_dump(self, *, exclude_none: bool = False) -> dict[str, Any]:
        """以纯字典形式序列化工具声明（供应商无关，兼容只读回放与工具导出）。"""
        payload: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "parameters": dict(self.parameters),
        }
        if exclude_none:
            return {key: value for key, value in payload.items() if value is not None}
        return payload


@dataclass(frozen=True)
class ToolCall:
    """模型返回的工具调用。"""

    name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    call_id: str = ""


@dataclass(frozen=True)
class LLMRequest:
    """供应商无关的模型请求。"""

    model: str = ""
    messages: tuple[ProviderMessage, ...] = ()
    temperature: float = 0.0
    thinking_level: str | None = None
    max_output_tokens: int | None = None
    response_schema: Mapping[str, Any] | None = None
    tools: tuple[ToolDefinition, ...] = ()
    use_web_search: bool = False
    system_instruction: str = ""
    capability: ProviderCapability | str | None = None
    model_slot: ModelSlot | str = ModelSlot.CHAT

    def effective_capability(self) -> ProviderCapability:
        """解析本次请求主能力：显式指定优先，否则按请求特征推断。"""
        if self.capability is not None and str(self.capability).strip():
            return normalize_capability(self.capability)
        if self.use_web_search:
            return ProviderCapability.WEB_SEARCH
        if self.response_schema is not None:
            return ProviderCapability.BACKGROUND_STRUCTURED
        if any(part.kind == "image" for msg in self.messages for part in msg.parts):
            return ProviderCapability.VISION
        return ProviderCapability.CHAT

    def required_capabilities(self) -> tuple[ProviderCapability, ...]:
        """返回必须由执行 Provider 满足的硬能力集合（thinking/prefix_cache 允许平滑降级）。"""
        required: list[ProviderCapability] = [self.effective_capability()]
        if self.use_web_search and ProviderCapability.WEB_SEARCH not in required:
            required.append(ProviderCapability.WEB_SEARCH)
        if self.response_schema is not None and (
            ProviderCapability.BACKGROUND_STRUCTURED not in required
        ):
            required.append(ProviderCapability.BACKGROUND_STRUCTURED)
        if self.tools and ProviderCapability.TOOLS not in required:
            required.append(ProviderCapability.TOOLS)
        if any(part.kind == "image" for msg in self.messages for part in msg.parts) and (
            ProviderCapability.VISION not in required
        ):
            required.append(ProviderCapability.VISION)
        return tuple(required)


@dataclass(frozen=True)
class LLMResponse:
    """供应商无关的模型响应。"""

    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str = ""
    usage: Mapping[str, int] = field(default_factory=dict)
    provider: str = ""
    model: str = ""
    raw_json: Mapping[str, Any] | list[Any] | None = None
    error_category: str = ""
    thoughts_token_count: int | None = None


@dataclass(frozen=True)
class EmbeddingResponse:
    """供应商无关的向量响应。"""

    vectors: tuple[tuple[float, ...], ...]
    usage: Mapping[str, int] = field(default_factory=dict)
    provider: str = ""
    model: str = ""


class ProviderError(RuntimeError):
    """不含密钥、Cookie、提示词或上游响应正文的可判定 Provider 错误。"""

    def __init__(
        self,
        category: str,
        message: str = "",
        *,
        retryable: bool | None = None,
        capability: ProviderCapability | str = "",
        provider: str = "",
        model: str = "",
        counts_toward_circuit: bool | None = None,
    ) -> None:
        normalized_category = str(category or "server_error").strip().lower() or "server_error"
        self.category = normalized_category
        self.capability = (
            capability.value
            if isinstance(capability, ProviderCapability)
            else str(capability or "").strip().lower()
        )
        self.provider = str(provider or "").strip().lower()
        self.model = str(model or "").strip()
        if retryable is None:
            self.retryable = normalized_category in (
                RETRYABLE_CIRCUIT_ERROR_CATEGORIES | CAPABILITY_FAILOVER_ERROR_CATEGORIES
            )
        else:
            self.retryable = bool(retryable)
        if counts_toward_circuit is None:
            self.counts_toward_circuit = normalized_category in RETRYABLE_CIRCUIT_ERROR_CATEGORIES
        else:
            self.counts_toward_circuit = bool(counts_toward_circuit)
        self.safe_message = sanitize_provider_error_message(message, normalized_category)
        super().__init__(self.safe_message)


class LLMProvider(Protocol):
    """双轨模型网关的供应商无关协议。"""

    @property
    def name(self) -> str: ...

    @property
    def capabilities(self) -> ProviderCapabilities: ...

    async def generate(self, request: LLMRequest) -> LLMResponse: ...

    async def embed(
        self,
        texts: Sequence[str],
        *,
        model: str = "",
        output_dim: int = 768,
        task_type: str = "RETRIEVAL_DOCUMENT",
        model_slot: ModelSlot | str = ModelSlot.EMBEDDING,
    ) -> EmbeddingResponse: ...

    async def aclose(self) -> None: ...
