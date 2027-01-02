"""阶段 ② 上下文收集器：设定库（Lore）、热梗词库与自动热梗墓碑过滤（单文件 ≤ 300 行）。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from core.cognition import PerceptionFrame
from core.knowledge.maintainer import KnowledgeMaintainer, KnowledgeNote
from core.pipeline.deps import PipelineDeps

_MEME_SCAN_RECENT_MESSAGES: int = 3


async def collect_lore_context(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    *,
    is_public_scope: bool,
    suppress_casual_extras: bool,
    embedding_enabled: bool,
    query_embedding: tuple[float, ...] | None,
) -> str:
    if (
        is_public_scope
        or not deps.cfg.enable_persona_lore
        or suppress_casual_extras
        or not frame.memory_snapshot.allow_lore
    ):
        return ""
    recent_user_texts = [
        m.content
        for m in frame.recent_messages[-deps.cfg.persona_lore_scan_messages :]
        if m.role == "user"
    ]
    local_perception = deps.local_perception
    if query_embedding is not None and embedding_enabled and local_perception is not None:
        lore_entries = deps.persona_lore.load_entries()
        unique_lore_contents: list[str] = []
        seen_lore_contents: set[str] = set()
        for entry in lore_entries:
            if entry.content and entry.content not in seen_lore_contents:
                seen_lore_contents.add(entry.content)
                unique_lore_contents.append(entry.content)
        entry_embeddings: dict[str, tuple[float, ...]] | None = None
        if unique_lore_contents:
            lore_embs = await local_perception.embed_texts(unique_lore_contents, is_query=False)
            if lore_embs is not None and len(lore_embs) == len(unique_lore_contents):
                entry_embeddings = {
                    content: tuple(vec)
                    for content, vec in zip(unique_lore_contents, lore_embs, strict=True)
                }
        matched_lore = deps.persona_lore.match_with_embeddings(
            frame.query_text,
            recent_user_texts,
            now_hour=datetime.now().hour,
            max_items=deps.cfg.persona_lore_max_items,
            query_embedding=query_embedding,
            entry_embeddings=entry_embeddings,
            min_score=deps.cfg.local_embedding_lore_min_score,
        )
    else:
        matched_lore = deps.persona_lore.match(
            frame.query_text,
            recent_user_texts,
            now_hour=datetime.now().hour,
            max_items=deps.cfg.persona_lore_max_items,
        )
    if not matched_lore:
        return ""
    return "【可自然呼应的个人小设定（仅贴合语境时使用）】\n" + "\n".join(
        f"- {item}" for item in matched_lore
    )


def collect_meme_context(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    *,
    is_public_scope: bool,
) -> tuple[str, list[Any]]:
    recent_human_texts = [
        m.content for m in frame.recent_messages if m.role == "user" and (m.content or "").strip()
    ][-_MEME_SCAN_RECENT_MESSAGES:]
    session_memes = (
        deps.memory.get_session_memes(frame.scope.session_id)
        if (not is_public_scope and frame.memory_snapshot.allow_session_memes)
        else []
    )
    meme_hits: list[Any] = []
    seen_meme_meanings: set[str] = set()
    for scan_text in [frame.clean_text, *recent_human_texts]:
        if not (scan_text or "").strip():
            continue
        remaining = max(0, 6 - len(meme_hits))
        if remaining <= 0:
            break
        current_hits, _ = deps.memes.match_text(
            scan_text,
            session_memes=session_memes,
            max_hits=remaining,
        )
        for hit in current_hits:
            meaning = str(getattr(hit, "meaning", ""))
            if meaning in seen_meme_meanings:
                continue
            seen_meme_meanings.add(meaning)
            meme_hits.append(hit)
            if len(meme_hits) >= 6:
                break
    return deps.memes.format_matches_for_prompt(meme_hits), meme_hits


def merge_private_auto_memes(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    *,
    meme_context: str,
    meme_hits: Sequence[Any],
) -> str:
    if not meme_hits or not frame.memory_snapshot.allow_session_memes:
        return meme_context
    living_repo = getattr(deps.memory, "living", None)
    is_note_tombstoned = getattr(living_repo, "is_knowledge_note_tombstoned", None)
    note_is_blocked = (
        (lambda note: bool(is_note_tombstoned(note.id, note.content, title=note.title)))
        if callable(is_note_tombstoned)
        else None
    )
    auto_memes: list[KnowledgeNote]
    if isinstance(deps.knowledge_maintainer, KnowledgeMaintainer):
        auto_memes = deps.knowledge_maintainer.search(
            frame.query_text,
            limit=3,
            include_deprecated=False,
            category="memes",
            is_blocked=note_is_blocked,
        )
    else:
        raw_auto_memes = deps.knowledge_maintainer.search(
            frame.query_text,
            limit=3,
            include_deprecated=False,
            category="memes",
        )
        auto_memes = KnowledgeMaintainer.filter_notes(raw_auto_memes, is_blocked=note_is_blocked)
    if not auto_memes:
        return meme_context
    existing_kw_lower = {
        (getattr(m, "matched_keyword", "") or "").strip().lower() for m in meme_hits
    }
    extra_lines = [
        f"- {note.title}：{note.content[:120]}"
        for note in auto_memes
        if note.title.strip().lower() not in existing_kw_lower
    ]
    if not extra_lines:
        return meme_context
    return f"{meme_context}\n" + "\n".join(extra_lines) if meme_context else "\n".join(extra_lines)
