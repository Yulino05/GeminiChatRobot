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

__all__ = [
    "BurstSummary",
    "PendingMessageItem",
    "PipelineDeps",
    "ReplyPipeline",
    "TurnScratch",
    "_BurstSummary",
    "_PendingMessageItem",
    "get_active_turn_scratch",
    "turn_scratch_scope",
]
