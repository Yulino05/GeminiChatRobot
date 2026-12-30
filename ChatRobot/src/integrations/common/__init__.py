"""协议层通用基础设施（100% 平台无关：JSON 凭证持久化与只读请求限流/熔断执行器）。"""

from integrations.common.credentials import JsonCredentialStore
from integrations.common.readonly import (
    ReadOnlyAccessError,
    ReadOnlyCircuitBreaker,
    ReadOnlyRateLimitConfig,
    ReadOnlyRateLimitDecision,
    ReadOnlyRateLimiter,
    ReadOnlyRequestExecutor,
)

__all__ = [
    "JsonCredentialStore",
    "ReadOnlyAccessError",
    "ReadOnlyCircuitBreaker",
    "ReadOnlyRateLimitConfig",
    "ReadOnlyRateLimitDecision",
    "ReadOnlyRateLimiter",
    "ReadOnlyRequestExecutor",
]
