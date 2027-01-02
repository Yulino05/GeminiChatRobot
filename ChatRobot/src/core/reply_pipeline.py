"""向后兼容重导出壳：`ReplyPipeline` 与批次模型已迁入 `core.pipeline`。

新代码严禁从 `core.reply_pipeline` 导入，请直接从 `core.pipeline` 导入。
"""

from __future__ import annotations

from core.context_dedup import deduplicate_context
from core.media import download_and_prepare_images
from core.pipeline.deps import (
    BurstSummary,
    PendingMessageItem,
    PipelineDeps,
    _BurstSummary,
    _PendingMessageItem,
)
from core.pipeline.orchestrator import ReplyPipeline
from core.pipeline.scratch import TurnScratch
from core.reply_context import (
    build_anti_repetition_hint,
    build_native_multiturn_contents,
    filter_recent_stickers,
)
from core.reply_context import memory_event_is_related as _memory_event_is_related
from core.reply_context import strip_orphan_backticks as _strip_orphan_backticks

__all__ = [
    "BurstSummary",
    "PendingMessageItem",
    "PipelineDeps",
    "ReplyPipeline",
    "TurnScratch",
    "_BurstSummary",
    "_PendingMessageItem",
    "_memory_event_is_related",
    "_strip_orphan_backticks",
    "build_anti_repetition_hint",
    "build_native_multiturn_contents",
    "deduplicate_context",
    "download_and_prepare_images",
    "filter_recent_stickers",
]
