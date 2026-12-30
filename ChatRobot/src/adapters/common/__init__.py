"""适配器层通用护栏基础设施（100% 平台无关：事件防重、休眠轮询、限流熔断与回复清洗）。"""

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
    "PollingRunner",
    "ProcessedEventStore",
    "RateLimitConfig",
    "RateLimitDecision",
    "SlidingWindowRateLimiter",
    "sanitize_reply_text",
]
