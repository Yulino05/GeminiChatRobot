"""纯确定性公域风控与仿真内核包。

职责与边界：
- 聚合无 I/O、无副作用的跨重启风控状态归约器（Reducer）、纯本地 0-Token 确定性公域引战下限滤镜（ProvocationFilter）、
  纯内存跨会话全局注意力跟踪器（GlobalAttentionTracker）以及 P1 休眠期分批记忆巩固纯确定性执行器（sleep_consolidation）；
- 严禁导入 `adapters/*` 或 `integrations/*`；
- 对外入口：`AFFECT_GAMMA`、`AttentionModulation`、`AttentionState`、`ConsolidationReport`、
  `DEFAULT_ATTENTION_HALF_LIFE_SECONDS`、`DEFAULT_BREAKER_DURATION_SECONDS`、
  `DEFAULT_CONSOLIDATION_BATCH_SIZE`、`DEFAULT_COOLDOWN_SECONDS`、`DEFAULT_DAILY_QUOTA_LIMIT`、
  `DEFAULT_MAX_CONSECUTIVE_FAILURES`、`DEFAULT_PROVOCATION_THRESHOLD`、`EXPIRE_WEIGHT_THRESHOLD`、
  `GlobalAttentionTracker`、`H0_DAYS`、`ProvocationFilter`、`ProvocationResult`、
  `ProvocationSource`、`RECALL_BETA`、`RiskConfig`、`RiskDecision`、`compute_retention_weight`、
  `evaluate_provocation`、`reduce_attention_state`、`reduce_risk_state`、
  `run_sleep_consolidation_batch`。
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
from core.simulation.sleep_consolidation import (
    AFFECT_GAMMA,
    DEFAULT_CONSOLIDATION_BATCH_SIZE,
    EXPIRE_WEIGHT_THRESHOLD,
    H0_DAYS,
    RECALL_BETA,
    ConsolidationReport,
    compute_retention_weight,
    run_sleep_consolidation_batch,
)

__all__ = [
    "AFFECT_GAMMA",
    "AttentionModulation",
    "AttentionState",
    "ConsolidationReport",
    "DEFAULT_ATTENTION_HALF_LIFE_SECONDS",
    "DEFAULT_BREAKER_DURATION_SECONDS",
    "DEFAULT_CONSOLIDATION_BATCH_SIZE",
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_DAILY_QUOTA_LIMIT",
    "DEFAULT_MAX_CONSECUTIVE_FAILURES",
    "DEFAULT_PROVOCATION_THRESHOLD",
    "EXPIRE_WEIGHT_THRESHOLD",
    "GlobalAttentionTracker",
    "H0_DAYS",
    "ProvocationFilter",
    "ProvocationResult",
    "ProvocationSource",
    "RECALL_BETA",
    "RiskConfig",
    "RiskDecision",
    "compute_retention_weight",
    "evaluate_provocation",
    "reduce_attention_state",
    "reduce_risk_state",
    "run_sleep_consolidation_batch",
]
