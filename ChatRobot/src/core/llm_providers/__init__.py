"""供应商无关的 LLM Provider 协议与实现。"""

from core.llm_providers.factory import create_llm_provider
from core.llm_providers.gemini import GeminiProvider
from core.llm_providers.openai_compat import OpenAICompatProvider
from core.llm_providers.protocol import (
    EmbeddingResponse,
    LLMProvider,
    LLMRequest,
    LLMResponse,
    ProviderCapabilities,
    ProviderError,
    ProviderMessage,
    ProviderPart,
    ToolCall,
    ToolDefinition,
)

__all__ = [
    "EmbeddingResponse",
    "GeminiProvider",
    "LLMProvider",
    "LLMRequest",
    "LLMResponse",
    "OpenAICompatProvider",
    "ProviderCapabilities",
    "ProviderError",
    "ProviderMessage",
    "ProviderPart",
    "ToolCall",
    "ToolDefinition",
    "create_llm_provider",
]
