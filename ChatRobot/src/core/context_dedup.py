"""主回复四源上下文确定性减法与脱敏审计引擎（0 DB、0 ONNX、0 LLM）。

职责与边界：
- 严格仅面向主回复真实注入的四类来源执行跨来源去重（**严禁纳入 `summaries`**）：
  1. `recent_messages`（最高优先级：永不因低优先级来源被裁剪）
  2. `deep_memories`
  3. `timeline_events`
  4. `self_knowledge_notes`
- 提供规范化文本 SHA-256 精确去重 + 停用词过滤后的中文 2-gram / 字母数字词元重叠去重
  （默认阈值 `DEDUP_OVERLAP_THRESHOLD = 0.72`，最低有效词元数 `>= 3` 防短句/停用词误删）；
- 输出不可变 `ContextDedupResult` 与严格脱敏的 `DroppedContextItem`（零原文、零昵称、零用户 ID）。
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

# === 去重阈值与四源固定优先级常量 ===
DEDUP_OVERLAP_THRESHOLD: float = 0.72
MIN_DEDUP_EFFECTIVE_TOKENS: int = 3

SOURCE_RECENT_MESSAGES: str = "recent_messages"
SOURCE_DEEP_MEMORIES: str = "deep_memories"
SOURCE_TIMELINE_EVENTS: str = "timeline_events"
SOURCE_SELF_KNOWLEDGE_NOTES: str = "self_knowledge_notes"

DEDUP_SOURCE_PRIORITY: tuple[str, ...] = (
    SOURCE_RECENT_MESSAGES,
    SOURCE_DEEP_MEMORIES,
    SOURCE_TIMELINE_EVENTS,
    SOURCE_SELF_KNOWLEDGE_NOTES,
)

REASON_EXACT_HASH: str = "exact_hash"
REASON_TOKEN_OVERLAP: str = "token_overlap"

# === 正则与停用词表 ===
_LEADING_BULLET_AND_TAG_RE = re.compile(r"^(?:[-*•·]\s*)?(?:\[[^\]]{1,20}\]\s*)?")
_PUNCT_AND_SYMBOL_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9\s]+")
_WHITESPACE_RE = re.compile(r"\s+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ALNUM_TOKEN_RE = re.compile(r"[a-z0-9]+")

_CHINESE_SINGLE_STOPWORDS: frozenset[str] = frozenset(
    "的了是在我你他她它们这那和与也都就很把被吗呢啊吧哦嗯呀啦哈嘛着过有不没要会能去来个只对给从到以为之而但并或因所其"
)

_CHINESE_BIGRAM_STOPWORDS: frozenset[str] = frozenset(
    {
        "我们",
        "你们",
        "他们",
        "她们",
        "这个",
        "那个",
        "什么",
        "怎么",
        "因为",
        "所以",
        "但是",
        "如果",
        "可以",
        "已经",
        "正在",
        "一个",
        "一下",
        "今天",
        "昨天",
        "明天",
        "最近",
        "刚才",
        "刚刚",
        "现在",
        "然后",
        "其实",
        "觉得",
        "知道",
        "没有",
        "不是",
        "就是",
        "还是",
        "或者",
        "时候",
        "地方",
        "东西",
        "事情",
        "平时",
        "一般",
        "比较",
        "非常",
        "特别",
        "真的",
        "自己",
        "大家",
        "这样",
        "那样",
    }
)

_ENGLISH_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "that",
        "this",
        "with",
        "from",
        "have",
        "has",
        "had",
        "are",
        "was",
        "were",
        "you",
        "your",
        "not",
        "but",
        "can",
        "will",
        "just",
        "about",
        "into",
        "all",
        "its",
        "they",
        "them",
        "our",
        "out",
        "too",
        "very",
    }
)


@dataclass(frozen=True)
class DroppedContextItem:
    """被上下文减法剔除条目的严格脱敏审计记录（严禁包含原文、昵称或用户 ID）。"""

    source: str
    item_key: str
    reason: str
    kept_by_source: str


@dataclass(frozen=True)
class ContextDedupResult[TMessage = Any, TDeepMemory = Any, TTimelineEvent = Any]:
    """主回复四源上下文减法不可变结果。"""

    recent_messages: tuple[TMessage, ...]
    deep_memories: tuple[TDeepMemory, ...]
    timeline_events: tuple[TTimelineEvent, ...]
    self_knowledge_lines: tuple[str, ...]
    dropped_items: tuple[DroppedContextItem, ...]

    def to_redacted_summary(self) -> dict[str, Any]:
        """导出供 `inspect-prompt` 与脱敏日志使用的纯计数字典（零敏感正文）。"""
        reason_counts = Counter(item.reason for item in self.dropped_items)
        return {
            "kept_counts": {
                SOURCE_RECENT_MESSAGES: len(self.recent_messages),
                SOURCE_DEEP_MEMORIES: len(self.deep_memories),
                SOURCE_TIMELINE_EVENTS: len(self.timeline_events),
                SOURCE_SELF_KNOWLEDGE_NOTES: len(self.self_knowledge_lines),
            },
            "dropped_count": len(self.dropped_items),
            "dropped_reasons": dict(sorted(reason_counts.items())),
        }


@dataclass(frozen=True)
class _IndexedEntry:
    source: str
    normalized_hash: str
    tokens: frozenset[str]


def normalize_dedup_text(text: str) -> str:
    """规范化去重比对文本（去列表前缀、去标点、小写化并折叠空白）。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    stripped = _LEADING_BULLET_AND_TAG_RE.sub("", raw).strip()
    candidate = stripped if stripped else raw
    no_punct = _PUNCT_AND_SYMBOL_RE.sub(" ", candidate.lower())
    return _WHITESPACE_RE.sub(" ", no_punct).strip()


def compute_normalized_dedup_hash(text: str) -> str:
    """计算规范化文本的 SHA-256 十六进制摘要（空文本返回空串）。"""
    normalized = normalize_dedup_text(text)
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def extract_effective_dedup_tokens(text: str) -> frozenset[str]:
    """提取去停用词后的中文 2-gram 与字母数字有效词元集合。"""
    normalized = normalize_dedup_text(text)
    if not normalized:
        return frozenset()

    tokens: set[str] = set()
    for alnum in _ALNUM_TOKEN_RE.findall(normalized):
        if len(alnum) >= 2 and alnum not in _ENGLISH_STOPWORDS:
            tokens.add(alnum)

    for cjk_run in _CJK_RUN_RE.findall(normalized):
        buf: list[str] = []
        for ch in cjk_run:
            if ch in _CHINESE_SINGLE_STOPWORDS:
                if len(buf) >= 2:
                    _collect_cjk_bigrams("".join(buf), tokens)
                buf.clear()
            else:
                buf.append(ch)
        if len(buf) >= 2:
            _collect_cjk_bigrams("".join(buf), tokens)

    return frozenset(tokens)


def _collect_cjk_bigrams(segment: str, out: set[str]) -> None:
    for idx in range(len(segment) - 1):
        gram = segment[idx : idx + 2]
        if gram not in _CHINESE_BIGRAM_STOPWORDS:
            out.add(gram)


def compute_token_overlap_ratio(
    candidate_tokens: frozenset[str],
    reference_tokens: frozenset[str],
) -> float:
    """计算候选条目词元被高优先级参考条目覆盖的重叠率（低于最小词元门槛恒返 0.0）。"""
    if (
        len(candidate_tokens) < MIN_DEDUP_EFFECTIVE_TOKENS
        or len(reference_tokens) < MIN_DEDUP_EFFECTIVE_TOKENS
    ):
        return 0.0
    shared = len(candidate_tokens & reference_tokens)
    return shared / len(candidate_tokens)


def _extract_item_text(item: Any, *, source: str) -> str:
    if isinstance(item, str):
        return item
    if source == SOURCE_TIMELINE_EVENTS:
        summary = getattr(item, "first_person_summary", None)
        if isinstance(summary, str):
            return summary
    content = getattr(item, "content", None)
    if isinstance(content, str):
        return content
    return str(item or "")


def _build_redacted_item_key(item: Any, *, index: int, digest: str) -> str:
    raw_id = getattr(item, "id", None)
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return f"id:{raw_id}"
    short_hash = digest[:12] if digest else "empty"
    return f"idx:{index}:sha:{short_hash}"


def _find_duplicate_match(
    *,
    digest: str,
    tokens: frozenset[str],
    kept_by_priority: dict[str, list[_IndexedEntry]],
    kept_hashes_by_priority: dict[str, set[str]],
    overlap_threshold: float,
) -> tuple[str, str] | None:
    """按四源固定优先级查找重复来源，命中返回 `(reason, kept_by_source)`。"""
    if digest:
        for prio_source in DEDUP_SOURCE_PRIORITY:
            if digest in kept_hashes_by_priority[prio_source]:
                return REASON_EXACT_HASH, prio_source

    if len(tokens) >= MIN_DEDUP_EFFECTIVE_TOKENS:
        for prio_source in DEDUP_SOURCE_PRIORITY:
            for ref in kept_by_priority[prio_source]:
                ratio = compute_token_overlap_ratio(tokens, ref.tokens)
                if ratio >= overlap_threshold:
                    return REASON_TOKEN_OVERLAP, prio_source
    return None


def _validate_overlap_threshold(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError("overlap_threshold 必须为 (0.0, 1.0] 内的数值")
    threshold = float(value)
    if math.isnan(threshold) or math.isinf(threshold) or not (0.0 < threshold <= 1.0):
        raise ValueError("overlap_threshold 必须在 (0.0, 1.0] 范围内")
    return threshold


def deduplicate_context[TMessage = Any, TDeepMemory = Any, TTimelineEvent = Any](
    *,
    recent_messages: Sequence[TMessage] = (),
    deep_memories: Sequence[TDeepMemory] = (),
    timeline_events: Sequence[TTimelineEvent] = (),
    self_knowledge_lines: Sequence[str] = (),
    overlap_threshold: float = DEDUP_OVERLAP_THRESHOLD,
) -> ContextDedupResult[TMessage, TDeepMemory, TTimelineEvent]:
    """执行主回复四源确定性去重（严格排除 `summaries`，保护 `recent_messages` 永不裁剪）。"""
    threshold = _validate_overlap_threshold(overlap_threshold)

    kept_by_priority: dict[str, list[_IndexedEntry]] = {src: [] for src in DEDUP_SOURCE_PRIORITY}
    kept_hashes_by_priority: dict[str, set[str]] = {src: set() for src in DEDUP_SOURCE_PRIORITY}
    dropped: list[DroppedContextItem] = []

    # 优先级 1：recent_messages 全部保留并入索引，永不因低优先级来源被裁剪
    kept_recent: list[TMessage] = list(recent_messages)
    for msg in kept_recent:
        text = _extract_item_text(msg, source=SOURCE_RECENT_MESSAGES)
        digest = compute_normalized_dedup_hash(text)
        tokens = extract_effective_dedup_tokens(text)
        if digest:
            kept_hashes_by_priority[SOURCE_RECENT_MESSAGES].add(digest)
        if digest or tokens:
            kept_by_priority[SOURCE_RECENT_MESSAGES].append(
                _IndexedEntry(
                    source=SOURCE_RECENT_MESSAGES,
                    normalized_hash=digest,
                    tokens=tokens,
                )
            )

    def _filter_source(
        items: Sequence[Any],
        *,
        source: str,
    ) -> list[Any]:
        kept_items: list[Any] = []
        for idx, item in enumerate(items):
            text = _extract_item_text(item, source=source)
            digest = compute_normalized_dedup_hash(text)
            tokens = extract_effective_dedup_tokens(text)
            hit = _find_duplicate_match(
                digest=digest,
                tokens=tokens,
                kept_by_priority=kept_by_priority,
                kept_hashes_by_priority=kept_hashes_by_priority,
                overlap_threshold=threshold,
            )
            if hit is not None:
                reason, kept_by_source = hit
                dropped.append(
                    DroppedContextItem(
                        source=source,
                        item_key=_build_redacted_item_key(item, index=idx, digest=digest),
                        reason=reason,
                        kept_by_source=kept_by_source,
                    )
                )
                continue
            kept_items.append(item)
            if digest:
                kept_hashes_by_priority[source].add(digest)
            if digest or tokens:
                kept_by_priority[source].append(
                    _IndexedEntry(
                        source=source,
                        normalized_hash=digest,
                        tokens=tokens,
                    )
                )
        return kept_items

    # 优先级 2：deep_memories
    kept_deep: list[TDeepMemory] = _filter_source(
        deep_memories,
        source=SOURCE_DEEP_MEMORIES,
    )
    # 优先级 3：timeline_events
    kept_timeline: list[TTimelineEvent] = _filter_source(
        timeline_events,
        source=SOURCE_TIMELINE_EVENTS,
    )
    # 优先级 4：self_knowledge_notes
    kept_self_lines: list[str] = _filter_source(
        self_knowledge_lines,
        source=SOURCE_SELF_KNOWLEDGE_NOTES,
    )

    return ContextDedupResult(
        recent_messages=tuple(kept_recent),
        deep_memories=tuple(kept_deep),
        timeline_events=tuple(kept_timeline),
        self_knowledge_lines=tuple(kept_self_lines),
        dropped_items=tuple(dropped),
    )
