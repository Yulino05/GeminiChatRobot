"""四段认知回复管线模块化子包（阶段插槽、窄依赖协议、单轮暂存与决策追踪）。"""

from core.pipeline.scratch import TurnScratch, get_active_turn_scratch, turn_scratch_scope

__all__ = [
    "TurnScratch",
    "get_active_turn_scratch",
    "turn_scratch_scope",
]
