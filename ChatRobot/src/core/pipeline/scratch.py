"""单轮管线私有可变暂存对象 `TurnScratch`（严禁跨轮、跨会话或持久化）。

职责与边界：
- 仅在 `ReplyPipeline.flush_burst` 单轮生命周期内创建并随本轮结束丢弃；
- 彻底替代原先 4 组基于 `id()` 的阶段旁路字典与 10 个 `_track_*`/`_consume_*` 方法；
- 预留 `trace_builder` 槽位供 P5 单轮决策追踪挂载，追踪关闭时保持 `None` 零分配；
- 借助 `contextvars.ContextVar` 在并发异步会话间严格隔离，同时兼容外部测试对 4 个阶段方法的旧签名调用。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.pipeline.turn_trace import NULL_TURN_TRACE_BUILDER

if TYPE_CHECKING:
    from core.memory import DeepMemory
    from core.persona.affect_flavors import FlavorStateSnapshot

_ACTIVE_TURN_SCRATCH: ContextVar[TurnScratch | None] = ContextVar(
    "muai_active_turn_scratch",
    default=None,
)


@dataclass
class TurnScratch:
    """单轮回复管线的私有段间暂存容器。"""

    deduped_deep_memories: tuple[DeepMemory, ...] | None = None
    injected_deep_memories: tuple[DeepMemory, ...] | None = None
    bucket_embeddings: dict[str, tuple[float, ...]] | None = None
    sticker_embeddings: dict[str, tuple[float, ...]] | None = None
    candidate_affect_snapshot: FlavorStateSnapshot | None = None
    web_search_context: str = ""
    planned_affect_cue_id: str = ""
    trace_builder: Any = NULL_TURN_TRACE_BUILDER


def get_active_turn_scratch() -> TurnScratch | None:
    """返回当前协程正在执行的单轮 `TurnScratch`（未在 `flush_burst` 上下文内时返回 `None`）。"""
    return _ACTIVE_TURN_SCRATCH.get()


@contextmanager
def turn_scratch_scope(turn: TurnScratch) -> Iterator[TurnScratch]:
    """将单轮 `TurnScratch` 绑定到当前异步协程上下文，退出时自动复原并丢弃。"""
    token = _ACTIVE_TURN_SCRATCH.set(turn)
    try:
        yield turn
    finally:
        _ACTIVE_TURN_SCRATCH.reset(token)


__all__ = [
    "TurnScratch",
    "get_active_turn_scratch",
    "turn_scratch_scope",
]
