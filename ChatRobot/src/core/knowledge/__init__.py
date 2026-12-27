"""知识层子包：共享领域 RAG 向量库（store.py）与实例自我笔记维护（maintainer.py）。"""

from core.knowledge.maintainer import (
    KNOWLEDGE_SCHEMA,
    KnowledgeDecision,
    KnowledgeMaintainer,
    KnowledgeNote,
    SnapshotInfo,
)
from core.knowledge.store import (
    KnowledgeBase,
    KnowledgeChunk,
    SyncStats,
    _extract_pdf_text,
    chunk_document,
)

__all__ = [
    "KNOWLEDGE_SCHEMA",
    "KnowledgeBase",
    "KnowledgeChunk",
    "KnowledgeDecision",
    "KnowledgeMaintainer",
    "KnowledgeNote",
    "SnapshotInfo",
    "SyncStats",
    "_extract_pdf_text",
    "chunk_document",
]
