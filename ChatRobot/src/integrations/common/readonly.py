"""Platform-neutral read-only request limiting, retry, and circuit control."""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar

import httpx

T = TypeVar("T")

RETRY_AFTER_MIN_SECONDS: int = 1
RETRY_AFTER_MAX_SECONDS: int = 3600


def parse_retry_after_seconds(
    value: str | int | float | None,
    *,
    now_wall_ts: float | None = None,
    min_seconds: int = RETRY_AFTER_MIN_SECONDS,
    max_seconds: int = RETRY_AFTER_MAX_SECONDS,
) -> int | None:
    """Parse HTTP Retry-After (delta-seconds or HTTP-date) and clamp to [min_seconds, max_seconds]."""
    if value is None or isinstance(value, bool):
        return None
    low = max(1, int(min_seconds))
    high = max(low, int(max_seconds))

    if isinstance(value, (int, float)):
        numeric_val = float(value)
        if not math.isfinite(numeric_val):
            return None
        seconds = math.ceil(numeric_val) if numeric_val > 0 else low
        return max(low, min(high, int(seconds)))

    text = str(value).strip()
    if not text:
        return None

    numeric: float | None
    try:
        numeric = float(text)
    except ValueError:
        numeric = None

    if numeric is not None:
        if not math.isfinite(numeric):
            return None
        seconds = math.ceil(numeric) if numeric > 0 else low
        return max(low, min(high, int(seconds)))

    try:
        parsed_dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed_dt is None:
        return None
    if parsed_dt.tzinfo is None:
        parsed_dt = parsed_dt.replace(tzinfo=UTC)
    now_ts = float(now_wall_ts if now_wall_ts is not None else time.time())
    delta = parsed_dt.timestamp() - now_ts
    seconds = math.ceil(delta) if delta > 0 else low
    return max(low, min(high, int(seconds)))


def extract_retry_after_seconds(
    headers: Any,
    *,
    now_wall_ts: float | None = None,
    min_seconds: int = RETRY_AFTER_MIN_SECONDS,
    max_seconds: int = RETRY_AFTER_MAX_SECONDS,
) -> int | None:
    """Extract and clamp Retry-After from an HTTP response header mapping."""
    if headers is None:
        return None
    raw_value: Any = None
    getter = getattr(headers, "get", None)
    if callable(getter):
        raw_value = getter("retry-after")
        if raw_value is None:
            raw_value = getter("Retry-After")
    if raw_value is None and hasattr(headers, "items"):
        for key, val in headers.items():
            if str(key).strip().lower() == "retry-after":
                raw_value = val
                break
    if raw_value is None:
        return None
    return parse_retry_after_seconds(
        raw_value,
        now_wall_ts=now_wall_ts,
        min_seconds=min_seconds,
        max_seconds=max_seconds,
    )


@dataclass(frozen=True)
class ReadOnlyRateLimitConfig:
    """Shared read-only request policy."""

    window_seconds: float = 60.0
    min_interval_seconds: float = 0.2
    max_requests: int = 60
    max_retries: int = 2
    initial_backoff_seconds: float = 0.25
    max_backoff_seconds: float = 5.0
    circuit_cooldown_seconds: float = 300.0
    risk_failure_threshold: int = 3


@dataclass(frozen=True)
class ReadOnlyRateLimitDecision:
    allowed: bool
    reason: str = ""
    retry_after_seconds: float = 0.0


class ReadOnlyRateLimiter:
    """Sliding-window limiter for metadata, subtitle, comment, and search reads."""

    def __init__(self, config: ReadOnlyRateLimitConfig | None = None) -> None:
        self.config = config or ReadOnlyRateLimitConfig()
        self._timestamps: deque[float] = deque()

    def _prune(self, now_ts: float) -> None:
        cutoff = now_ts - max(0.1, float(self.config.window_seconds))
        while self._timestamps and self._timestamps[0] < cutoff:
            self._timestamps.popleft()

    def check(self, *, now_ts: float | None = None) -> ReadOnlyRateLimitDecision:
        now = float(now_ts if now_ts is not None else time.monotonic())
        self._prune(now)
        cfg = self.config
        if cfg.min_interval_seconds > 0 and self._timestamps:
            elapsed = now - self._timestamps[-1]
            if elapsed < cfg.min_interval_seconds:
                return ReadOnlyRateLimitDecision(
                    allowed=False,
                    reason="min_interval",
                    retry_after_seconds=cfg.min_interval_seconds - elapsed,
                )
        if cfg.max_requests > 0 and len(self._timestamps) >= cfg.max_requests:
            retry_after = max(0.0, self._timestamps[0] + cfg.window_seconds - now)
            return ReadOnlyRateLimitDecision(
                allowed=False,
                reason="window_cap",
                retry_after_seconds=retry_after,
            )
        return ReadOnlyRateLimitDecision(allowed=True)

    def record(self, *, now_ts: float | None = None) -> None:
        now = float(now_ts if now_ts is not None else time.monotonic())
        self._prune(now)
        self._timestamps.append(now)

    def snapshot(self, *, now_ts: float | None = None) -> dict[str, float | int]:
        now = float(now_ts if now_ts is not None else time.monotonic())
        self._prune(now)
        return {
            "used": len(self._timestamps),
            "max_requests": max(0, int(self.config.max_requests)),
            "window_seconds": max(0.0, float(self.config.window_seconds)),
        }


class ReadOnlyCircuitBreaker:
    """Circuit breaker that counts risk responses separately from transport failures."""

    def __init__(
        self,
        *,
        cooldown_seconds: float = 300.0,
        risk_failure_threshold: int = 3,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.cooldown_seconds = max(1.0, float(cooldown_seconds))
        self.risk_failure_threshold = max(1, int(risk_failure_threshold))
        self._clock = clock or time.monotonic
        self._risk_failures = 0
        self._open_until = 0.0
        self._last_reason = ""

    def is_open(self, now_ts: float | None = None) -> bool:
        now = float(now_ts if now_ts is not None else self._clock())
        if self._open_until <= 0.0:
            return False
        if now >= self._open_until:
            self._open_until = 0.0
            self._risk_failures = 0
            self._last_reason = ""
            return False
        return True

    def remaining_seconds(self, now_ts: float | None = None) -> float:
        now = float(now_ts if now_ts is not None else self._clock())
        if not self.is_open(now):
            return 0.0
        return max(0.0, self._open_until - now)

    def record_risk_failure(self, *, reason: str, now_ts: float | None = None) -> bool:
        now = float(now_ts if now_ts is not None else self._clock())
        self._risk_failures += 1
        self._last_reason = (reason or "risk_failure").strip()[:120]
        if self._risk_failures >= self.risk_failure_threshold:
            self._open_until = now + self.cooldown_seconds
            return True
        return False

    def record_success(self) -> None:
        self._risk_failures = 0

    def reset(self) -> None:
        self._risk_failures = 0
        self._open_until = 0.0
        self._last_reason = ""

    def state_summary(self, now_ts: float | None = None) -> dict[str, float | int | str | bool]:
        now = float(now_ts if now_ts is not None else self._clock())
        return {
            "open": self.is_open(now),
            "remaining_seconds": self.remaining_seconds(now),
            "risk_failures": self._risk_failures,
            "last_reason": self._last_reason,
        }


class ReadOnlyAccessError(RuntimeError):
    """Sanitized read-only failure that can cross the integration boundary."""

    def __init__(
        self,
        category: str,
        message: str = "",
        *,
        retry_after_seconds: float = 0.0,
        status_code: int | None = None,
        retryable: bool = False,
        risk: bool = False,
        attempts: int = 0,
        operation: str = "",
    ) -> None:
        self.category = (category or "read_only_failure").strip()[:80]
        self.status_code = status_code
        self.retry_after_seconds = max(0.0, float(retry_after_seconds))
        self.retryable = bool(retryable)
        self.risk = bool(risk)
        self.attempts = max(0, int(attempts))
        self.operation = (operation or "").strip()[:80]
        safe_message = (message or self.category).strip()[:240]
        super().__init__(safe_message)


Validator = Callable[[T], None]


class ReadOnlyRequestExecutor:
    """Serialize shared read requests and apply bounded retry/backoff policy."""

    def __init__(
        self,
        *,
        config: ReadOnlyRateLimitConfig | None = None,
        limiter: ReadOnlyRateLimiter | None = None,
        breaker: ReadOnlyCircuitBreaker | None = None,
        clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[Any]] | None = None,
    ) -> None:
        self.config = config or ReadOnlyRateLimitConfig()
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock or time.time
        self.limiter = limiter or ReadOnlyRateLimiter(self.config)
        self.breaker = breaker or ReadOnlyCircuitBreaker(
            cooldown_seconds=self.config.circuit_cooldown_seconds,
            risk_failure_threshold=self.config.risk_failure_threshold,
            clock=self._clock,
        )
        self._sleep = sleep or asyncio.sleep
        self._lock = asyncio.Lock()

    async def execute(
        self,
        request: Callable[[], Awaitable[T]],
        *,
        operation: str = "read_only_request",
        validator: Validator[T] | None = None,
    ) -> T:
        async with self._lock:
            attempt = 0
            while True:
                if self.breaker.is_open(self._clock()):
                    raise ReadOnlyAccessError(
                        "circuit_open",
                        f"{operation}: read-only circuit is open",
                        retry_after_seconds=self.breaker.remaining_seconds(self._clock()),
                    )

                decision = self.limiter.check(now_ts=self._clock())
                if not decision.allowed:
                    if (
                        decision.reason == "min_interval"
                        and decision.retry_after_seconds <= self.config.max_backoff_seconds
                    ):
                        await self._sleep(decision.retry_after_seconds)
                        continue
                    raise ReadOnlyAccessError(
                        "rate_limited",
                        f"{operation}: read-only rate limit",
                        retry_after_seconds=decision.retry_after_seconds,
                    )

                self.limiter.record(now_ts=self._clock())
                attempt += 1
                failure: ReadOnlyAccessError | None = None
                try:
                    result = await request()
                    self._validate_http_status(result, operation=operation)
                    if validator is not None:
                        validator(result)
                except ReadOnlyAccessError as exc:
                    failure = exc
                except asyncio.CancelledError:
                    raise
                except (httpx.TimeoutException, TimeoutError) as exc:
                    failure = ReadOnlyAccessError(
                        "timeout",
                        f"{operation}: timeout",
                        retryable=True,
                    )
                    _ = exc
                except (httpx.NetworkError, ConnectionError, OSError) as exc:
                    failure = ReadOnlyAccessError(
                        "network_error",
                        f"{operation}: network failure",
                        retryable=True,
                    )
                    _ = exc

                if failure is None:
                    self.breaker.record_success()
                    return result

                if failure.risk:
                    self.breaker.record_risk_failure(
                        reason=failure.category,
                        now_ts=self._clock(),
                    )
                if not failure.operation:
                    failure.operation = operation
                failure.attempts = attempt
                endpoint_backoff = min(
                    self.config.max_backoff_seconds,
                    self.config.initial_backoff_seconds * (2 ** max(0, attempt - 1)),
                )
                if not failure.retryable or attempt > self.config.max_retries:
                    if failure.retryable and failure.retry_after_seconds <= 0.0:
                        failure.retry_after_seconds = endpoint_backoff
                    raise failure
                if (
                    failure.retry_after_seconds > 0.0
                    and failure.retry_after_seconds > self.config.max_backoff_seconds
                ):
                    raise failure
                delay = (
                    failure.retry_after_seconds
                    if failure.retry_after_seconds > 0.0
                    else endpoint_backoff
                )
                failure.retry_after_seconds = delay
                await self._sleep(delay)

    def _validate_http_status(self, response: T, *, operation: str) -> None:
        status = int(getattr(response, "status_code", 0) or 0)
        if status == 412:
            raise ReadOnlyAccessError(
                "http_412",
                f"{operation}: HTTP 412",
                status_code=412,
                retryable=True,
                risk=True,
                operation=operation,
            )
        if status == 429:
            retry_after = extract_retry_after_seconds(
                getattr(response, "headers", None),
                now_wall_ts=self._wall_clock(),
            )
            raise ReadOnlyAccessError(
                "http_429_rate_limit",
                f"{operation}: HTTP 429",
                retry_after_seconds=float(retry_after) if retry_after is not None else 0.0,
                status_code=429,
                retryable=True,
                risk=False,
                operation=operation,
            )
        if 500 <= status <= 599:
            raise ReadOnlyAccessError(
                "upstream_error",
                f"{operation}: upstream HTTP {status}",
                status_code=status,
                retryable=True,
                operation=operation,
            )
        if status >= 400:
            raise ReadOnlyAccessError(
                "http_error",
                f"{operation}: HTTP {status}",
                status_code=status,
                operation=operation,
            )
