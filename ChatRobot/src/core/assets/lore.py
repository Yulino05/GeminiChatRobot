"""按需人设设定库（Lorebook）热加载与时间窗/语义增强匹配。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from core.perception.similarity import top_k_similar


@dataclass(frozen=True)
class PersonaLoreEntry:
    keywords: tuple[str, ...]
    time_window: tuple[int, int] | None
    content: str


def in_time_window(hour: int, window: tuple[int, int]) -> bool:
    start, end = window
    if start <= end:
        return start <= hour < end
    return hour >= start or hour < end


class PersonaLoreManager:
    """按 mtime 热加载人设彩蛋词典，未命中时保持 0 字符注入。"""

    def __init__(self, file_path: Path | str) -> None:
        self.file_path = Path(file_path)
        self._cached_sig: tuple[int, int] | None = None
        self._cached_entries: list[PersonaLoreEntry] = []

    def _signature(self) -> tuple[int, int] | None:
        try:
            stat = self.file_path.stat()
            return stat.st_mtime_ns, stat.st_size
        except OSError:
            return None

    def load_entries(self) -> list[PersonaLoreEntry]:
        sig = self._signature()
        if sig is None:
            self._cached_sig, self._cached_entries = None, []
            return []
        if sig == self._cached_sig:
            return list(self._cached_entries)
        try:
            lines = self.file_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        entries: list[PersonaLoreEntry] = []
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#") or "|" not in line:
                continue
            left, content = (part.strip() for part in line.split("|", 1))
            if not content:
                continue
            keywords: list[str] = []
            time_window: tuple[int, int] | None = None
            for token in re.split(r"[,，、]", left):
                token = token.strip()
                match = re.fullmatch(r"\[TIME:(\d{1,2})-(\d{1,2})\]", token, re.IGNORECASE)
                if match:
                    start, end = int(match.group(1)), int(match.group(2))
                    if start < 24 and end < 24:
                        time_window = (start, end)
                    continue
                if token:
                    keywords.append(token.lower())
            entries.append(PersonaLoreEntry(tuple(keywords), time_window, content))
        self._cached_sig, self._cached_entries = sig, entries
        return list(entries)

    def match(
        self,
        trigger_text: str,
        recent_user_texts: Sequence[str],
        *,
        now_hour: int,
        max_items: int = 2,
    ) -> list[str]:
        current = (trigger_text or "").lower()
        history = [(text or "").lower() for text in recent_user_texts]
        current_hits: list[str] = []
        history_hits: list[str] = []
        for entry in self.load_entries():
            if entry.time_window is not None and not in_time_window(now_hour, entry.time_window):
                continue
            if not entry.keywords:
                continue
            current_match = any(keyword in current for keyword in entry.keywords)
            history_match = any(
                any(keyword in text for keyword in entry.keywords) for text in history
            )
            if current_match:
                current_hits.append(entry.content)
            elif history_match:
                history_hits.append(entry.content)
        return (current_hits + history_hits)[: max(0, int(max_items))]

    def match_with_embeddings(
        self,
        trigger_text: str,
        recent_user_texts: Sequence[str],
        *,
        now_hour: int,
        max_items: int = 2,
        query_embedding: Sequence[float] | None = None,
        entry_embeddings: (
            Sequence[Sequence[float] | None] | Mapping[str, Sequence[float] | None] | None
        ) = None,
        min_score: float = 0.72,
    ) -> list[str]:
        """纯计算增强匹配：精确关键词命中最高优先，名额未满时对时间窗内条目做语义补足。"""
        limit = max(0, int(max_items))
        if limit == 0:
            return []

        entries = self.load_entries()
        current = (trigger_text or "").lower()
        history = [(text or "").lower() for text in recent_user_texts]
        current_hits: list[str] = []
        history_hits: list[str] = []
        for entry in entries:
            if entry.time_window is not None and not in_time_window(now_hour, entry.time_window):
                continue
            if not entry.keywords:
                continue
            current_match = any(keyword in current for keyword in entry.keywords)
            history_match = any(
                any(keyword in text for keyword in entry.keywords) for text in history
            )
            if current_match:
                current_hits.append(entry.content)
            elif history_match:
                history_hits.append(entry.content)

        results: list[str] = (current_hits + history_hits)[:limit]
        if len(results) >= limit or query_embedding is None or entry_embeddings is None:
            return results

        seen_contents: set[str] = set(results)
        semantic_candidates: list[tuple[str, Sequence[float]]] = []
        for idx, entry in enumerate(entries):
            if entry.time_window is not None and not in_time_window(now_hour, entry.time_window):
                continue
            if entry.content in seen_contents:
                continue
            if isinstance(entry_embeddings, Mapping):
                cand_vec = entry_embeddings.get(entry.content)
            else:
                cand_vec = entry_embeddings[idx] if idx < len(entry_embeddings) else None
            if cand_vec is None:
                continue
            semantic_candidates.append((entry.content, cand_vec))

        if not semantic_candidates:
            return results

        semantic_hits = top_k_similar(
            query_embedding,
            semantic_candidates,
            top_k=len(semantic_candidates),
            min_score=float(min_score),
        )
        for hit in semantic_hits:
            if hit.item in seen_contents:
                continue
            results.append(hit.item)
            seen_contents.add(hit.item)
            if len(results) >= limit:
                break
        return results


def match_persona_lore(
    trigger_text: str,
    recent_user_texts: list[str],
    entries: list[PersonaLoreEntry],
    now_hour: int,
    max_items: int = 2,
) -> list[str]:
    """纯函数版本，供离线测试和调用方使用。"""
    current = (trigger_text or "").lower()
    history = [(text or "").lower() for text in recent_user_texts]
    current_hits: list[str] = []
    history_hits: list[str] = []
    for entry in entries:
        if entry.time_window is not None and not in_time_window(now_hour, entry.time_window):
            continue
        if not entry.keywords:
            continue
        if any(k in current for k in entry.keywords):
            current_hits.append(entry.content)
        elif any(any(k in text for k in entry.keywords) for text in history):
            history_hits.append(entry.content)
    return (current_hits + history_hits)[: max(0, int(max_items))]
