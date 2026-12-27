"""中性 LLM Provider DTO。

本模块不导入任何具体厂商 SDK。Gemini 与 OpenAI-compatible 适配器只能在
各自实现模块内处理厂商对象，核心门面通过这些不可变 DTO 通信。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class ProviderCapabilities:
    """供应商能力矩阵。"""

    supports_web_search: bool = False
    supports_vision: bool = False
    supports_structured_schema: bool = False
    supports_tools: bool = False
    supports_embeddings: bool = False


@dataclass(frozen=True)
class ProviderPart:
    """一段供应商无关内容，可表示文本、图片或工具结果。"""

    kind: str = "text"
    text: str = ""
    data: bytes = b""
    mime_type: str = ""
    name: str = ""
    arguments: Mapping[str, Any] = field(default_factory=dict)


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


@dataclass(frozen=True)
class ToolCall:
    """模型返回的工具调用。"""

    name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LLMRequest:
    """供应商无关的模型请求。"""

    model: str
    messages: tuple[ProviderMessage, ...]
    temperature: float = 0.0
    thinking_level: str | None = None
    max_output_tokens: int | None = None
    response_schema: Mapping[str, Any] | None = None
    tools: tuple[ToolDefinition, ...] = ()
    use_web_search: bool = False


@dataclass(frozen=True)
class LLMResponse:
    """供应商无关的模型响应。"""

    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str = ""
    usage: Mapping[str, int] = field(default_factory=dict)
    provider: str = ""
    raw_json: Mapping[str, Any] | list[Any] | None = None
    error_category: str = ""


@dataclass(frozen=True)
class EmbeddingResponse:
    """供应商无关的向量响应。"""

    vectors: tuple[tuple[float, ...], ...]
    usage: Mapping[str, int] = field(default_factory=dict)
    provider: str = ""


class ProviderError(RuntimeError):
    """不含密钥、请求正文或上游响应正文的可判定 Provider 错误。"""

    def __init__(self, category: str, message: str = "") -> None:
        self.category = category
        self.safe_message = message or category
        super().__init__(self.safe_message)


class LLMProvider(Protocol):
    """双轨模型网关的公共协议。"""

    @property
    def capabilities(self) -> ProviderCapabilities: ...

    async def generate(self, request: LLMRequest) -> LLMResponse: ...

    async def embed(
        self,
        texts: Sequence[str],
        *,
        model: str,
        output_dim: int,
    ) -> EmbeddingResponse: ...

    async def aclose(self) -> None: ...
