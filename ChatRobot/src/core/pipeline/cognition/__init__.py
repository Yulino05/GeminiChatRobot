"""阶段 ②（认知演化）上下文收集器与信号演化子包。"""

from core.pipeline.cognition.dedup import collect_deduped_context
from core.pipeline.cognition.evolve import evolve_cognition
from core.pipeline.cognition.lore_meme import (
    collect_lore_context,
    collect_meme_context,
    merge_private_auto_memes,
)
from core.pipeline.cognition.signals import extract_query_embedding

__all__ = [
    "collect_deduped_context",
    "collect_lore_context",
    "collect_meme_context",
    "evolve_cognition",
    "extract_query_embedding",
    "merge_private_auto_memes",
]
