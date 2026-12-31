"""MUAI 四段认知管线纯领域模型包（感知 → 认知演化 → 表达规划 → 模型与执行）。

对外统一导出不可变交接 DTO、深层只读视图、纯函数 `ExpressionPlanner`、
四段单向协议以及执行期二次公域门禁校验函数。
"""

from __future__ import annotations

from core.cognition.expression import (
    PUBLIC_CHANNEL_GUIDANCE_HINT,
    CognitionSnapshot,
    ExpressionPlan,
    ExpressionPlanner,
    compose_dynamic_tail_cue,
    derive_reply_length_profile,
    derive_somatic_cue,
    plan_expression,
)
from core.cognition.perception import (
    EvidenceSource,
    FrozenGlobalStateSnapshot,
    FrozenStoredMessage,
    FrozenTimelineEvent,
    FrozenUserProfile,
    FrozenUserRelation,
    MemorySnapshot,
    PerceptionFrame,
    freeze_mapping,
    freeze_value,
)
from core.cognition.stages import (
    CognitionStage,
    ExecutionGuardResult,
    ExecutionStage,
    ExpressionStage,
    PerceptionStage,
    PublicChannelExpressionViolationError,
    guard_expression_plan_for_execution,
)

__all__ = [
    "PUBLIC_CHANNEL_GUIDANCE_HINT",
    "CognitionSnapshot",
    "CognitionStage",
    "EvidenceSource",
    "ExecutionGuardResult",
    "ExecutionStage",
    "ExpressionPlan",
    "ExpressionPlanner",
    "ExpressionStage",
    "FrozenGlobalStateSnapshot",
    "FrozenStoredMessage",
    "FrozenTimelineEvent",
    "FrozenUserProfile",
    "FrozenUserRelation",
    "MemorySnapshot",
    "PerceptionFrame",
    "PerceptionStage",
    "PublicChannelExpressionViolationError",
    "compose_dynamic_tail_cue",
    "derive_reply_length_profile",
    "derive_somatic_cue",
    "freeze_mapping",
    "freeze_value",
    "guard_expression_plan_for_execution",
    "plan_expression",
]
