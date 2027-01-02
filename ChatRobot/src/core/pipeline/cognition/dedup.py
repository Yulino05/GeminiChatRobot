"""阶段 ② 上下文收集器：自我知识库笔记区裁剪与四源上下文语义去重（单文件 ≤ 300 行）。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from core.cognition import PerceptionFrame
from core.context_dedup import compute_normalized_dedup_hash, deduplicate_context
from core.memory import DeepMemory
from core.pipeline.deps import PipelineDeps

_SELF_KNOWLEDGE_NOTES_SECTION_HEADER: str = "近期学到的笔记："


def _is_self_knowledge_structural_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    if stripped.startswith("【") and stripped.endswith("】"):
        return True
    if not stripped.startswith(("-", "*", "•", "·")) and stripped.endswith(("：", ":")):
        return True
    return stripped.startswith("- （暂无") or stripped.startswith("- (暂无")


def _select_dedupable_self_knowledge_indices(lines: Sequence[str]) -> set[int]:
    """仅筛选自我知识库笔记区（`近期学到的笔记：`）正文行参与去重；无分区标题时回退全部正文行。"""
    has_section_headers = any(
        line.strip()
        and not (line.strip().startswith("【") and line.strip().endswith("】"))
        and not line.strip().startswith(("-", "*", "•", "·"))
        and line.strip().endswith(("：", ":"))
        for line in lines
    )
    if not has_section_headers:
        return {
            idx for idx, line in enumerate(lines) if not _is_self_knowledge_structural_line(line)
        }

    in_notes_section = False
    dedupable: set[int] = set()
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or (stripped.startswith("【") and stripped.endswith("】")):
            continue
        if not stripped.startswith(("-", "*", "•", "·")) and stripped.endswith(("：", ":")):
            in_notes_section = stripped == _SELF_KNOWLEDGE_NOTES_SECTION_HEADER
            continue
        if in_notes_section and not _is_self_knowledge_structural_line(line):
            dedupable.add(idx)
    return dedupable


def _extract_self_knowledge_lines(raw_context: str) -> tuple[str, ...]:
    if not raw_context:
        return ()
    lines = raw_context.splitlines()
    dedupable_indices = _select_dedupable_self_knowledge_indices(lines)
    return tuple(lines[idx] for idx in sorted(dedupable_indices))


def _rebuild_self_knowledge_context(raw_context: str, kept_lines: Sequence[str]) -> str:
    if not raw_context:
        return ""
    lines = raw_context.splitlines()
    dedupable_indices = _select_dedupable_self_knowledge_indices(lines)
    if len(kept_lines) == len(dedupable_indices):
        return raw_context

    kept_idx = 0
    rebuilt: list[str] = []
    for idx, line in enumerate(lines):
        if idx not in dedupable_indices:
            rebuilt.append(line)
            continue
        if kept_idx < len(kept_lines) and line == kept_lines[kept_idx]:
            rebuilt.append(line)
            kept_idx += 1

    pruned: list[str] = []
    for idx, line in enumerate(rebuilt):
        stripped = line.strip()
        is_sub_header = (
            bool(stripped)
            and not (stripped.startswith("【") and stripped.endswith("】"))
            and not stripped.startswith(("-", "*", "•", "·"))
            and stripped.endswith(("：", ":"))
        )
        if is_sub_header:
            next_line = rebuilt[idx + 1].strip() if idx + 1 < len(rebuilt) else ""
            next_is_header = (
                not next_line
                or (next_line.startswith("【") and next_line.endswith("】"))
                or (
                    not next_line.startswith(("-", "*", "•", "·"))
                    and next_line.endswith(("：", ":"))
                )
            )
            if next_is_header:
                continue
        pruned.append(line)

    has_body = any(
        line.strip()
        and not (line.strip().startswith("【") and line.strip().endswith("】"))
        and not (
            not line.strip().startswith(("-", "*", "•", "·")) and line.strip().endswith(("：", ":"))
        )
        for line in pruned
    )
    return "\n".join(pruned) if has_body else ""


def _collect_recent_dedup_inputs(frame: PerceptionFrame) -> list[Any]:
    recent_inputs: list[Any] = list(frame.recent_messages)
    for extra_text in (frame.clean_text, frame.quoted_text):
        for raw_line in str(extra_text or "").splitlines():
            cleaned = raw_line.strip()
            if cleaned:
                recent_inputs.append(cleaned)
    return recent_inputs


def _collect_unique_dedup_texts(
    *,
    recent_inputs: Sequence[Any],
    deep_memories: Sequence[Any],
    timeline_events: Sequence[Any],
    self_knowledge_lines: Sequence[str],
) -> list[tuple[str, str]]:
    """收集四源（严禁 summaries）待向量化去重的唯一 `(normalized_digest, raw_text)` 列表。"""
    seen_digests: set[str] = set()
    pairs: list[tuple[str, str]] = []

    def _add(raw_text: str) -> None:
        text = str(raw_text or "").strip()
        if not text:
            return
        digest = compute_normalized_dedup_hash(text)
        if not digest or digest in seen_digests:
            return
        seen_digests.add(digest)
        pairs.append((digest, text))

    for item in recent_inputs:
        _add(item if isinstance(item, str) else str(getattr(item, "content", "") or ""))
    for mem in deep_memories:
        _add(str(getattr(mem, "content", "") or ""))
    for ev in timeline_events:
        _add(str(getattr(ev, "first_person_summary", "") or ""))
    for line in self_knowledge_lines:
        _add(line)
    return pairs


async def collect_deduped_context(
    deps: PipelineDeps,
    frame: PerceptionFrame,
    *,
    relevant_timeline: tuple[Any, ...],
    raw_self_knowledge: str,
    embedding_enabled: bool,
) -> tuple[tuple[DeepMemory, ...], tuple[Any, ...], str, int]:
    recent_dedup_inputs = _collect_recent_dedup_inputs(frame)
    self_knowledge_lines = _extract_self_knowledge_lines(raw_self_knowledge)
    semantic_vectors: dict[str, tuple[float, ...]] | None = None
    local_perception = deps.local_perception
    if (
        embedding_enabled
        and local_perception is not None
        and (frame.memory_snapshot.deep_memories or relevant_timeline or self_knowledge_lines)
    ):
        unique_dedup_pairs = _collect_unique_dedup_texts(
            recent_inputs=recent_dedup_inputs,
            deep_memories=frame.memory_snapshot.deep_memories,
            timeline_events=relevant_timeline,
            self_knowledge_lines=self_knowledge_lines,
        )
        if len(unique_dedup_pairs) >= 2:
            dedup_embs = await local_perception.embed_texts(
                [text for _, text in unique_dedup_pairs],
                is_query=False,
            )
            if dedup_embs is not None and len(dedup_embs) == len(unique_dedup_pairs):
                semantic_vectors = {
                    digest: tuple(vec)
                    for (digest, _), vec in zip(unique_dedup_pairs, dedup_embs, strict=True)
                }
    dedup_result = deduplicate_context(
        recent_messages=recent_dedup_inputs,
        deep_memories=frame.memory_snapshot.deep_memories,
        timeline_events=relevant_timeline,
        self_knowledge_lines=self_knowledge_lines,
        semantic_vectors=semantic_vectors,
        semantic_threshold=deps.cfg.local_embedding_dedup_threshold,
    )
    self_knowledge_context = _rebuild_self_knowledge_context(
        raw_self_knowledge,
        dedup_result.self_knowledge_lines,
    )
    return (
        dedup_result.deep_memories,
        dedup_result.timeline_events,
        self_knowledge_context,
        len(dedup_result.dropped_items),
    )
