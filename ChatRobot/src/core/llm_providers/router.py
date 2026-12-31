"""供应商无关的 ProviderRouter 与按 (provider, capability) 隔离的内存熔断器。

本模块仅依赖中性 `LLMProvider` 协议（`name` / `capabilities` / `generate` /
`embed` / `aclose`），绝不导入具体厂商 SDK，也不触碰 `*_legacy` 或 `*_native` 方法。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum

from core.llm_providers.protocol import (
    EmbeddingResponse,
    LLMProvider,
    LLMRequest,
    LLMResponse,
    ModelSlot,
    ProviderCapabilities,
    ProviderCapability,
    ProviderError,
    normalize_capability,
)


class CircuitState(StrEnum):
    """按 (provider_name, capability) 维护的熔断状态。"""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True)
class CircuitSnapshot:
    """只读熔断状态快照。"""

    provider: str
    capability: str
    state: CircuitState
    consecutive_failures: int
    opened_at: float | None
    probe_in_flight: bool


@dataclass
class _CircuitEntry:
    state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    opened_at: float | None = None
    probe_in_flight: bool = False


@dataclass(frozen=True)
class ProviderAttempt:
    """单次 Provider 尝试的脱敏明细，供上层写入 TokenLedger 与错误聚合。"""

    provider: str
    model: str
    capability: str
    succeeded: bool
    usage: Mapping[str, int] = field(default_factory=dict)
    error_category: str = ""
    safe_message: str = ""
    latency_ms: int = 0
    is_fallback: bool = False
    is_probe: bool = False


@dataclass(frozen=True)
class RoutedGenerateResult:
    """一次逻辑生成请求的路由结果（含全部尝试明细）。"""

    response: LLMResponse
    attempts: tuple[ProviderAttempt, ...]
    used_fallback: bool
    capability: str


@dataclass(frozen=True)
class RoutedEmbedResult:
    """一次逻辑向量化请求的路由结果（含全部尝试明细）。"""

    response: EmbeddingResponse
    attempts: tuple[ProviderAttempt, ...]
    used_fallback: bool
    capability: str = ProviderCapability.EMBEDDING.value


class RoutedProviderError(ProviderError):
    """路由失败后抛出的脱敏错误，保留主备每次尝试明细供上层记账与释放预算。"""

    def __init__(
        self,
        error: ProviderError,
        *,
        attempts: tuple[ProviderAttempt, ...],
    ) -> None:
        self.attempts = attempts
        self.cause_error = error
        super().__init__(
            error.category,
            error.safe_message,
            retryable=error.retryable,
            capability=error.capability,
            provider=error.provider,
            model=error.model,
            counts_toward_circuit=error.counts_toward_circuit,
        )


def _provider_name(provider: LLMProvider) -> str:
    raw = str(getattr(provider, "name", "") or "").strip().lower()
    return raw or type(provider).__name__.lower()


def _missing_capability(
    provider: LLMProvider,
    required_capabilities: Sequence[ProviderCapability],
) -> ProviderCapability | None:
    caps = provider.capabilities
    for cap in required_capabilities:
        if not caps.supports(cap):
            return cap
    return None


def _try_resolve_provider_model(
    provider: LLMProvider,
    slot: ModelSlot | str,
    *,
    explicit_model: str = "",
) -> str:
    cleaned = str(explicit_model or "").strip()
    if cleaned:
        return cleaned
    resolver = getattr(provider, "resolve_model", None)
    if callable(resolver):
        try:
            return str(resolver(slot, explicit_model="") or "").strip()
        except Exception:
            return ""
    return ""


def _coerce_provider_error(
    exc: BaseException,
    *,
    capability: ProviderCapability,
    provider_name: str,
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
            provider=exc.provider or provider_name,
            model=exc.model or model,
            counts_toward_circuit=exc.counts_toward_circuit,
        )
    if isinstance(exc, TimeoutError):
        return ProviderError(
            "timeout",
            "Provider 请求超时",
            capability=capability,
            provider=provider_name,
            model=model,
        )
    if isinstance(exc, (ConnectionError, OSError)):
        return ProviderError(
            "network_error",
            "Provider 网络传输失败",
            capability=capability,
            provider=provider_name,
            model=model,
        )
    return ProviderError(
        "server_error",
        "Provider 执行发生未分类异常",
        capability=capability,
        provider=provider_name,
        model=model,
    )


def _merge_capabilities(
    primary: ProviderCapabilities,
    fallback: ProviderCapabilities | None,
) -> ProviderCapabilities:
    if fallback is None:
        return primary
    return ProviderCapabilities(
        supports_chat=primary.supports_chat or fallback.supports_chat,
        supports_web_search=primary.supports_web_search or fallback.supports_web_search,
        supports_vision=primary.supports_vision or fallback.supports_vision,
        supports_structured_schema=(
            primary.supports_structured_schema or fallback.supports_structured_schema
        ),
        supports_tools=primary.supports_tools or fallback.supports_tools,
        supports_embeddings=primary.supports_embeddings or fallback.supports_embeddings,
        supports_thinking=primary.supports_thinking or fallback.supports_thinking,
        supports_prefix_cache=primary.supports_prefix_cache or fallback.supports_prefix_cache,
    )


class ProviderRouter:
    """主备显式切换与按 `(provider_name, capability)` 隔离的熔断路由器。

    规则：
    1. 单次逻辑请求最多执行 1 次主 Provider + 1 次备用 Provider；
    2. 仅在连续可切换失败达到 `failure_threshold` 后打开该 `(provider, capability)` 熔断；
    3. 冷却满 `cooldown_seconds` 后进入 `half_open` 且仅放行单个并发探针；
    4. 备用成功不清空主 Provider 失败计数与熔断状态，仅主探针成功后回切；
    5. `unsupported_capability` 仅按能力切换，不打开 Provider 熔断；
    6. 不可切换错误（鉴权/权限/非法参数/安全拦截/工具参数非法）不切备用且不计入熔断。
    """

    def __init__(
        self,
        *,
        primary: LLMProvider,
        fallback: LLMProvider | None = None,
        failure_threshold: int = 2,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._circuits: dict[tuple[str, str], _CircuitEntry] = {}
        self._closed = False

    @property
    def name(self) -> str:
        return _provider_name(self.primary)

    @property
    def primary_name(self) -> str:
        return _provider_name(self.primary)

    @property
    def fallback_name(self) -> str | None:
        return _provider_name(self.fallback) if self.fallback is not None else None

    @property
    def capabilities(self) -> ProviderCapabilities:
        return _merge_capabilities(
            self.primary.capabilities,
            self.fallback.capabilities if self.fallback is not None else None,
        )

    def get_circuit_state(
        self,
        provider_name: str,
        capability: ProviderCapability | str,
    ) -> CircuitSnapshot:
        """返回指定 `(provider_name, capability)` 的只读熔断快照。"""
        cap = normalize_capability(capability).value
        key = (provider_name.strip().lower(), cap)
        entry = self._circuits.get(key)
        if entry is None:
            return CircuitSnapshot(
                provider=key[0],
                capability=cap,
                state=CircuitState.CLOSED,
                consecutive_failures=0,
                opened_at=None,
                probe_in_flight=False,
            )
        return CircuitSnapshot(
            provider=key[0],
            capability=cap,
            state=entry.state,
            consecutive_failures=entry.consecutive_failures,
            opened_at=entry.opened_at,
            probe_in_flight=entry.probe_in_flight,
        )

    def _entry(self, provider_name: str, capability: ProviderCapability) -> _CircuitEntry:
        key = (provider_name.strip().lower(), capability.value)
        entry = self._circuits.get(key)
        if entry is None:
            entry = _CircuitEntry()
            self._circuits[key] = entry
        return entry

    def _try_acquire_slot(
        self,
        provider_name: str,
        capability: ProviderCapability,
    ) -> tuple[bool, bool]:
        """判定是否允许本次调用执行，返回 `(allowed, is_probe)`。"""
        entry = self._entry(provider_name, capability)
        if entry.state is CircuitState.CLOSED:
            return True, False
        if entry.state is CircuitState.OPEN:
            opened_at = entry.opened_at if entry.opened_at is not None else 0.0
            elapsed = self._clock() - opened_at
            if elapsed < self.cooldown_seconds:
                return False, False
            entry.state = CircuitState.HALF_OPEN
            entry.probe_in_flight = True
            return True, True
        # HALF_OPEN：仅允许单个并发探针在飞
        if entry.probe_in_flight:
            return False, False
        entry.probe_in_flight = True
        return True, True

    def _record_success(
        self,
        provider_name: str,
        capability: ProviderCapability,
    ) -> None:
        entry = self._entry(provider_name, capability)
        entry.state = CircuitState.CLOSED
        entry.consecutive_failures = 0
        entry.opened_at = None
        entry.probe_in_flight = False

    def _record_failure(
        self,
        provider_name: str,
        capability: ProviderCapability,
        error: ProviderError,
        *,
        is_probe: bool,
    ) -> None:
        entry = self._entry(provider_name, capability)
        if is_probe:
            entry.probe_in_flight = False
        if not error.counts_toward_circuit:
            return
        entry.consecutive_failures += 1
        if is_probe or entry.consecutive_failures >= self.failure_threshold:
            entry.state = CircuitState.OPEN
            entry.opened_at = self._clock()

    def _release_aborted_probe(
        self,
        provider_name: str,
        capability: ProviderCapability,
        *,
        is_probe: bool,
    ) -> None:
        if not is_probe:
            return
        entry = self._entry(provider_name, capability)
        entry.probe_in_flight = False

    async def route_generate(self, request: LLMRequest) -> RoutedGenerateResult:
        """按主备与熔断策略执行一次中性生成请求并返回完整尝试记录。"""
        capability = request.effective_capability()
        required_caps = request.required_capabilities()
        attempts: list[ProviderAttempt] = []
        last_error: ProviderError | None = None

        candidates: list[tuple[LLMProvider, bool]] = [(self.primary, False)]
        if self.fallback is not None:
            candidates.append((self.fallback, True))

        for provider, is_fallback in candidates:
            p_name = _provider_name(provider)
            missing = _missing_capability(provider, required_caps)
            if missing is not None:
                unsupported = ProviderError(
                    "unsupported_capability",
                    f"Provider({p_name}) 不支持能力 {missing.value}",
                    capability=missing,
                    provider=p_name,
                )
                attempts.append(
                    ProviderAttempt(
                        provider=p_name,
                        model="",
                        capability=capability.value,
                        succeeded=False,
                        error_category=unsupported.category,
                        safe_message=unsupported.safe_message,
                        latency_ms=0,
                        is_fallback=is_fallback,
                        is_probe=False,
                    )
                )
                last_error = unsupported
                continue

            allowed, is_probe = self._try_acquire_slot(p_name, capability)
            if not allowed:
                if last_error is None:
                    last_error = ProviderError(
                        "circuit_open",
                        f"Provider({p_name}) 能力 {capability.value} 熔断冷却中",
                        retryable=False,
                        capability=capability,
                        provider=p_name,
                        counts_toward_circuit=False,
                    )
                continue

            effective_request = (
                replace(request, model="") if (is_fallback and request.model) else request
            )
            started = self._clock()
            settled = False
            try:
                response = await provider.generate(effective_request)
                settled = True
            except Exception as exc:
                settled = True
                elapsed_ms = max(0, int(round((self._clock() - started) * 1000)))
                fallback_model = _try_resolve_provider_model(
                    provider,
                    effective_request.model_slot,
                    explicit_model=effective_request.model,
                )
                err = _coerce_provider_error(
                    exc,
                    capability=capability,
                    provider_name=p_name,
                    model=fallback_model,
                )
                self._record_failure(p_name, capability, err, is_probe=is_probe)
                attempts.append(
                    ProviderAttempt(
                        provider=p_name,
                        model=err.model or effective_request.model,
                        capability=capability.value,
                        succeeded=False,
                        error_category=err.category,
                        safe_message=err.safe_message,
                        latency_ms=elapsed_ms,
                        is_fallback=is_fallback,
                        is_probe=is_probe,
                    )
                )
                last_error = err
                if not err.retryable:
                    raise RoutedProviderError(err, attempts=tuple(attempts)) from exc
                continue
            finally:
                if not settled:
                    self._release_aborted_probe(p_name, capability, is_probe=is_probe)

            elapsed_ms = max(0, int(round((self._clock() - started) * 1000)))
            self._record_success(p_name, capability)
            attempts.append(
                ProviderAttempt(
                    provider=response.provider or p_name,
                    model=response.model or effective_request.model,
                    capability=capability.value,
                    succeeded=True,
                    usage=dict(response.usage),
                    latency_ms=elapsed_ms,
                    is_fallback=is_fallback,
                    is_probe=is_probe,
                )
            )
            return RoutedGenerateResult(
                response=response,
                attempts=tuple(attempts),
                used_fallback=is_fallback,
                capability=capability.value,
            )

        final_error = last_error or ProviderError(
            "circuit_open",
            f"能力 {capability.value} 无可用 Provider",
            retryable=False,
            capability=capability,
            provider=self.primary_name,
            counts_toward_circuit=False,
        )
        raise RoutedProviderError(final_error, attempts=tuple(attempts))

    async def route_embed(
        self,
        texts: Sequence[str],
        *,
        model: str = "",
        output_dim: int = 768,
        task_type: str = "RETRIEVAL_DOCUMENT",
        model_slot: ModelSlot | str = ModelSlot.EMBEDDING,
    ) -> RoutedEmbedResult:
        """按主备与熔断策略执行一次中性向量化请求并返回完整尝试记录。"""
        capability = ProviderCapability.EMBEDDING
        attempts: list[ProviderAttempt] = []
        last_error: ProviderError | None = None

        candidates: list[tuple[LLMProvider, bool]] = [(self.primary, False)]
        if self.fallback is not None:
            candidates.append((self.fallback, True))

        for provider, is_fallback in candidates:
            p_name = _provider_name(provider)
            missing = _missing_capability(provider, (capability,))
            if missing is not None:
                unsupported = ProviderError(
                    "unsupported_capability",
                    f"Provider({p_name}) 不支持能力 {missing.value}",
                    capability=missing,
                    provider=p_name,
                )
                attempts.append(
                    ProviderAttempt(
                        provider=p_name,
                        model="",
                        capability=capability.value,
                        succeeded=False,
                        error_category=unsupported.category,
                        safe_message=unsupported.safe_message,
                        latency_ms=0,
                        is_fallback=is_fallback,
                        is_probe=False,
                    )
                )
                last_error = unsupported
                continue

            allowed, is_probe = self._try_acquire_slot(p_name, capability)
            if not allowed:
                if last_error is None:
                    last_error = ProviderError(
                        "circuit_open",
                        f"Provider({p_name}) 能力 {capability.value} 熔断冷却中",
                        retryable=False,
                        capability=capability,
                        provider=p_name,
                        counts_toward_circuit=False,
                    )
                continue

            effective_model = "" if is_fallback else model
            started = self._clock()
            settled = False
            try:
                response = await provider.embed(
                    texts,
                    model=effective_model,
                    output_dim=output_dim,
                    task_type=task_type,
                    model_slot=model_slot,
                )
                settled = True
            except Exception as exc:
                settled = True
                elapsed_ms = max(0, int(round((self._clock() - started) * 1000)))
                fallback_model = _try_resolve_provider_model(
                    provider,
                    model_slot,
                    explicit_model=effective_model,
                )
                err = _coerce_provider_error(
                    exc,
                    capability=capability,
                    provider_name=p_name,
                    model=fallback_model,
                )
                self._record_failure(p_name, capability, err, is_probe=is_probe)
                attempts.append(
                    ProviderAttempt(
                        provider=p_name,
                        model=err.model or effective_model,
                        capability=capability.value,
                        succeeded=False,
                        error_category=err.category,
                        safe_message=err.safe_message,
                        latency_ms=elapsed_ms,
                        is_fallback=is_fallback,
                        is_probe=is_probe,
                    )
                )
                last_error = err
                if not err.retryable:
                    raise RoutedProviderError(err, attempts=tuple(attempts)) from exc
                continue
            finally:
                if not settled:
                    self._release_aborted_probe(p_name, capability, is_probe=is_probe)

            elapsed_ms = max(0, int(round((self._clock() - started) * 1000)))
            self._record_success(p_name, capability)
            attempts.append(
                ProviderAttempt(
                    provider=response.provider or p_name,
                    model=response.model or effective_model,
                    capability=capability.value,
                    succeeded=True,
                    usage=dict(response.usage),
                    latency_ms=elapsed_ms,
                    is_fallback=is_fallback,
                    is_probe=is_probe,
                )
            )
            return RoutedEmbedResult(
                response=response,
                attempts=tuple(attempts),
                used_fallback=is_fallback,
                capability=capability.value,
            )

        final_error = last_error or ProviderError(
            "circuit_open",
            f"能力 {capability.value} 无可用 Provider",
            retryable=False,
            capability=capability,
            provider=self.primary_name,
            counts_toward_circuit=False,
        )
        raise RoutedProviderError(final_error, attempts=tuple(attempts))

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """满足 `LLMProvider` 协议的便捷入口。"""
        return (await self.route_generate(request)).response

    async def embed(
        self,
        texts: Sequence[str],
        *,
        model: str = "",
        output_dim: int = 768,
        task_type: str = "RETRIEVAL_DOCUMENT",
        model_slot: ModelSlot | str = ModelSlot.EMBEDDING,
    ) -> EmbeddingResponse:
        """满足 `LLMProvider` 协议的便捷向量化入口。"""
        return (
            await self.route_embed(
                texts,
                model=model,
                output_dim=output_dim,
                task_type=task_type,
                model_slot=model_slot,
            )
        ).response

    async def aclose(self) -> None:
        """幂等释放主备全部 Provider 资源。"""
        if self._closed:
            return
        self._closed = True
        first_error: BaseException | None = None
        for provider in (self.primary, self.fallback):
            if provider is None:
                continue
            try:
                await provider.aclose()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
