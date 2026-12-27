"""LLM Provider 路由工厂。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from core.llm_providers.gemini import GeminiProvider
from core.llm_providers.openai_compat import OpenAICompatProvider
from core.llm_providers.protocol import LLMProvider


def create_llm_provider(
    settings: Any,
    *,
    client_getter: Callable[[], Any] | None = None,
    http_client: Any = None,
    transport: Any = None,
) -> LLMProvider:
    provider_name = str(getattr(settings, "llm_provider", "gemini") or "gemini").strip().lower()
    if provider_name == "gemini":
        return GeminiProvider(settings, client_getter=client_getter)
    if provider_name != "openai_compat":
        raise ValueError(f"不支持的 LLM_PROVIDER: {provider_name}")
    base_url = str(getattr(settings, "openai_compat_base_url", "") or "").strip()
    model = str(getattr(settings, "openai_compat_model", "") or "").strip()
    if not base_url or not model:
        raise ValueError(
            "LLM_PROVIDER=openai_compat 时必须填写 OPENAI_COMPAT_BASE_URL 和 OPENAI_COMPAT_MODEL"
        )
    return OpenAICompatProvider(
        base_url=base_url,
        api_key=str(getattr(settings, "openai_compat_api_key", "") or ""),
        model=model,
        bg_model=str(getattr(settings, "openai_compat_bg_model", "") or ""),
        embedding_model=str(getattr(settings, "openai_compat_embedding_model", "") or ""),
        timeout=float(getattr(settings, "openai_compat_timeout_seconds", 30.0) or 30.0),
        client=http_client,
        transport=transport,
    )
