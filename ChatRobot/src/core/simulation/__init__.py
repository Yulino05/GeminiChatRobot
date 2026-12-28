"""纯确定性公域风控与仿真内核包。

职责与边界：
- 聚合无 I/O、无副作用的跨重启风控状态归约器（Reducer）、纯本地 0-Token 确定性公域引战下限滤镜（ProvocationFilter）
  与纯内存跨会话全局注意力跟踪器（GlobalAttentionTracker）；
- 严禁导入 `adapters/*` 或 `integrations/*`；
- 对外入口：`AttentionModulation`、`AttentionState`、`DEFAULT_ATTENTION_HALF_LIFE_SECONDS`、
  `DEFAULT_BREAKER_DURATION_SECONDS`、`DEFAULT_COOLDOWN_SECONDS`、`DEFAULT_DAILY_QUOTA_LIMIT`、
  `DEFAULT_MAX_CONSECUTIVE_FAILURES`、`DEFAULT_PROVOCATION_THRESHOLD`、`GlobalAttentionTracker`、
  `ProvocationFilter`、`ProvocationResult`、`ProvocationSource`、`RiskConfig`、`RiskDecision`、
  `evaluate_provocation`、`reduce_attention_state`、`reduce_risk_state`。
"""

from core.simulation.attention import (
    DEFAULT_ATTENTION_HALF_LIFE_SECONDS,
    AttentionModulation,
    AttentionState,
    GlobalAttentionTracker,
    reduce_attention_state,
)
from core.simulation.provocation import (
    DEFAULT_PROVOCATION_THRESHOLD,
    ProvocationFilter,
    ProvocationResult,
    ProvocationSource,
    evaluate_provocation,
)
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
    "AttentionModulation",
    "AttentionState",
    "DEFAULT_ATTENTION_HALF_LIFE_SECONDS",
    "DEFAULT_BREAKER_DURATION_SECONDS",
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_DAILY_QUOTA_LIMIT",
    "DEFAULT_MAX_CONSECUTIVE_FAILURES",
    "DEFAULT_PROVOCATION_THRESHOLD",
    "GlobalAttentionTracker",
    "ProvocationFilter",
    "ProvocationResult",
    "ProvocationSource",
    "RiskConfig",
    "RiskDecision",
    "evaluate_provocation",
    "reduce_attention_state",
    "reduce_risk_state",
]
