"""LLM Provider 与 ProviderRouter 工厂。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from core.llm_providers.gemini import GeminiProvider
from core.llm_providers.openai_compat import OpenAICompatProvider
from core.llm_providers.protocol import LLMProvider
from core.llm_providers.router import ProviderRouter

_SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"gemini", "openai_compat"})


def _build_provider_by_name(
    provider_name: str,
    settings: Any,
    *,
    client_getter: Callable[[], Any] | None = None,
    http_client: Any = None,
    transport: Any = None,
    require_gemini_key: bool = False,
) -> LLMProvider:
    normalized = str(provider_name or "").strip().lower()
    if normalized == "gemini":
        if require_gemini_key and client_getter is None:
            api_key = str(getattr(settings, "gemini_api_key", "") or "").strip()
            if not api_key:
                raise ValueError("LLM_FALLBACK_PROVIDER=gemini 时必须填写 GEMINI_API_KEY")
        return GeminiProvider(settings, client_getter=client_getter)
    if normalized != "openai_compat":
        raise ValueError(f"不支持的 LLM Provider: {normalized}")
    base_url = str(getattr(settings, "openai_compat_base_url", "") or "").strip()
    model = str(getattr(settings, "openai_compat_model", "") or "").strip()
    if not base_url or not model:
        raise ValueError(
            "使用 openai_compat 时必须填写 OPENAI_COMPAT_BASE_URL 和 OPENAI_COMPAT_MODEL"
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


def create_llm_provider(
    settings: Any,
    *,
    client_getter: Callable[[], Any] | None = None,
    http_client: Any = None,
    transport: Any = None,
    provider_name: str | None = None,
) -> LLMProvider:
    """按配置创建单个主 Provider（兼容 Phase 5 切换前的既有调用方）。"""
    resolved_name = (
        str(provider_name).strip().lower()
        if provider_name is not None
        else str(getattr(settings, "llm_provider", "gemini") or "gemini").strip().lower()
    )
    if resolved_name not in _SUPPORTED_PROVIDERS:
        raise ValueError(f"不支持的 LLM_PROVIDER: {resolved_name}")
    return _build_provider_by_name(
        resolved_name,
        settings,
        client_getter=client_getter,
        http_client=http_client,
        transport=transport,
    )


def create_llm_router(
    settings: Any,
    *,
    client_getter: Callable[[], Any] | None = None,
    fallback_client_getter: Callable[[], Any] | None = None,
    http_client: Any = None,
    transport: Any = None,
    fallback_http_client: Any = None,
    fallback_transport: Any = None,
    clock: Callable[[], float] | None = None,
) -> ProviderRouter:
    """创建主 Provider 与可选显式备用 Provider 组成的 ProviderRouter。"""
    primary_name = str(getattr(settings, "llm_provider", "gemini") or "gemini").strip().lower()
    if primary_name not in _SUPPORTED_PROVIDERS:
        raise ValueError(f"不支持的 LLM_PROVIDER: {primary_name}")

    fallback_name = str(getattr(settings, "llm_fallback_provider", "") or "").strip().lower()
    if fallback_name:
        if fallback_name not in _SUPPORTED_PROVIDERS:
            raise ValueError(f"不支持的 LLM_FALLBACK_PROVIDER: {fallback_name}")
        if fallback_name == primary_name:
            raise ValueError("LLM_FALLBACK_PROVIDER 不能与 LLM_PROVIDER 相同")

    primary = _build_provider_by_name(
        primary_name,
        settings,
        client_getter=client_getter,
        http_client=http_client,
        transport=transport,
    )
    fallback: LLMProvider | None = None
    if fallback_name:
        fallback = _build_provider_by_name(
            fallback_name,
            settings,
            client_getter=fallback_client_getter,
            http_client=fallback_http_client,
            transport=fallback_transport,
            require_gemini_key=(fallback_name == "gemini"),
        )

    raw_threshold = getattr(settings, "llm_failover_failure_threshold", 2)
    raw_cooldown = getattr(settings, "llm_failover_cooldown_seconds", 60.0)
    failure_threshold = max(1, int(2 if raw_threshold is None else raw_threshold))
    cooldown_seconds = max(0.0, float(60.0 if raw_cooldown is None else raw_cooldown))
    return ProviderRouter(
        primary=primary,
        fallback=fallback,
        failure_threshold=failure_threshold,
        cooldown_seconds=cooldown_seconds,
        clock=clock,
    )
