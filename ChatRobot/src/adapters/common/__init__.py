"""Layer 0 跨平台通用外设基础设施（100% 平台无关，供 B 站 / 微信 / 其他平台复用）。"""

from adapters.common.credentials import JsonCredentialStore
from adapters.common.dedup import ProcessedEventStore
from adapters.common.polling import PollingRunner
from adapters.common.rate_limiter import (
    CircuitBreaker,
    RateLimitConfig,
    RateLimitDecision,
    SlidingWindowRateLimiter,
)
from adapters.common.text_sanitize import sanitize_reply_text

__all__ = [
    "CircuitBreaker",
    "JsonCredentialStore",
    "PollingRunner",
    "ProcessedEventStore",
    "RateLimitConfig",
    "RateLimitDecision",
    "SlidingWindowRateLimiter",
    "sanitize_reply_text",
]
