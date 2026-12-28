"""纯确定性公域风控与仿真内核包。

职责与边界：
- 聚合无 I/O、无副作用、不依赖具体外设与协议层的跨重启风控状态归约器（Reducer）；
- 严禁导入 `adapters/*` 或 `integrations/*`；
- 对外入口：`DEFAULT_BREAKER_DURATION_SECONDS`、`DEFAULT_COOLDOWN_SECONDS`、
  `DEFAULT_DAILY_QUOTA_LIMIT`、`DEFAULT_MAX_CONSECUTIVE_FAILURES`、`RiskConfig`、
  `RiskDecision`、`reduce_risk_state`。
"""

from core.simulation.reducer import (
    DEFAULT_BREAKER_DURATION_SECONDS,
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_DAILY_QUOTA_LIMIT,
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    RiskConfig,
    RiskDecision,
    reduce_risk_state,
)

__all__ = [
    "DEFAULT_BREAKER_DURATION_SECONDS",
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_DAILY_QUOTA_LIMIT",
    "DEFAULT_MAX_CONSECUTIVE_FAILURES",
    "RiskConfig",
    "RiskDecision",
    "reduce_risk_state",
]
