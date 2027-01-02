"""四段认知回复管线模块化子包（阶段插槽、窄依赖协议、单轮暂存与编排器）。"""

from core.pipeline.deps import (
    BurstSummary,
    PendingMessageItem,
    PipelineDeps,
    _BurstSummary,
    _PendingMessageItem,
)
from core.pipeline.orchestrator import ReplyPipeline
from core.pipeline.scratch import TurnScratch, get_active_turn_scratch, turn_scratch_scope
from core.pipeline.turn_trace import (
    NULL_TURN_TRACE_BUILDER,
    TURN_TRACE_ALLOWED_TOP_KEYS,
    TURN_TRACE_SOURCE_NAMES,
    TURN_TRACE_WS_SUMMARY_KEYS,
    NullTurnTraceBuilder,
    TurnTrace,
    TurnTraceBuilder,
    TurnTraceRecorder,
)

__all__ = [
    "BurstSummary",
    "NULL_TURN_TRACE_BUILDER",
    "NullTurnTraceBuilder",
    "PendingMessageItem",
    "PipelineDeps",
    "ReplyPipeline",
    "TURN_TRACE_ALLOWED_TOP_KEYS",
    "TURN_TRACE_SOURCE_NAMES",
    "TURN_TRACE_WS_SUMMARY_KEYS",
    "TurnScratch",
    "TurnTrace",
    "TurnTraceBuilder",
    "TurnTraceRecorder",
    "_BurstSummary",
    "_PendingMessageItem",
    "get_active_turn_scratch",
    "turn_scratch_scope",
]
