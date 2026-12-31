"""Zero-ONNX, zero-DB, domain-agnostic vector math and lexical fallback matcher.

Boundaries:
- Depends ONLY on Python stdlib and `numpy`.
- Zero imports of ONNX, database, `config`, `BotBrain`, or business DTOs.
- Provides deterministic pure functions for vector similarity, few-shot prototype
  matching, cross-source pair matching, automatic lexical overlap fallback when
  embeddings are unavailable, and a thin async `LocalTextMatcher` facade.
"""

from __future__ import annotations

import math
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np

MatchMode = Literal["vector", "lexical"]
LexicalMode = Literal["jaccard", "containment"]
VectorLike = Sequence[float] | np.ndarray[Any, Any]
EmbedFn = Callable[[Sequence[str], bool], Awaitable[Sequence[Sequence[float]] | None]]

_PUNCT_AND_SYMBOL_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9\s]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ALNUM_TOKEN_RE = re.compile(r"[a-z0-9]+")

_CN_SINGLE_STOPWORDS: frozenset[str] = frozenset(
    "的了是在我你他她它们这那和与也都就很把被吗呢啊吧哦嗯呀啦哈嘛着过有不没要会能去来个只对给从到以为之而但并或因所其"
)

_CN_BIGRAM_STOPWORDS: frozenset[str] = frozenset(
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

_EN_STOPWORDS: frozenset[str] = frozenset(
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
        "been",
        "being",
        "will",
        "would",
        "could",
        "should",
        "about",
        "into",
        "over",
        "after",
        "before",
        "just",
        "very",
        "more",
        "most",
        "some",
        "such",
        "than",
        "then",
        "there",
        "their",
        "they",
        "them",
        "your",
        "you",
        "our",
        "not",
        "but",
        "can",
        "all",
        "any",
        "too",
    }
)


@dataclass(frozen=True)
class SimilarityHit[T]:
    """Single top-K vector similarity match result."""

    item: T
    score: float
    index: int


@dataclass(frozen=True)
class TextMatchHit[T]:
    """Single text candidate match result with explicit `match_mode`."""

    item: T
    text: str
    score: float
    index: int
    match_mode: MatchMode


@dataclass(frozen=True)
class PrototypeMatch:
    """Best prototype score for a label with explicit `match_mode`."""

    label: str
    score: float
    matched_index: int
    match_mode: MatchMode


@dataclass(frozen=True)
class CrossSourceMatch[TL, TR]:
    """Cross-source paired match result with explicit `match_mode`."""

    left: TL
    right: TR
    left_index: int
    right_index: int
    score: float
    match_mode: MatchMode


def _to_unit_array(vector: VectorLike) -> np.ndarray[Any, Any] | None:
    """Convert a 1-D finite non-zero vector to a float64 unit numpy array, or `None`."""
    try:
        arr: np.ndarray[Any, Any] = np.asarray(vector, dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if arr.ndim != 1 or arr.size == 0:
        return None
    if not bool(np.all(np.isfinite(arr))):
        return None
    norm = float(np.linalg.norm(arr))
    if not math.isfinite(norm) or norm <= 0.0:
        return None
    unit = arr / norm
    if not bool(np.all(np.isfinite(unit))):
        return None
    return unit


def l2_normalize(vector: VectorLike) -> tuple[float, ...] | None:
    """L2-normalize a 1-D vector into an immutable float tuple.

    Returns `None` for empty, non-1D, NaN/Inf, or zero-norm inputs.
    """
    unit = _to_unit_array(vector)
    if unit is None:
        return None
    return tuple(float(v) for v in unit)


def cosine_similarity(vec_a: VectorLike, vec_b: VectorLike) -> float:
    """Compute cosine similarity in `[-1.0, 1.0]`.

    Safely returns `0.0` for mismatched dimensions, empty, zero-norm, or non-finite inputs.
    """
    unit_a = _to_unit_array(vec_a)
    unit_b = _to_unit_array(vec_b)
    if unit_a is None or unit_b is None or unit_a.size != unit_b.size:
        return 0.0
    raw = float(np.dot(unit_a, unit_b))
    if not math.isfinite(raw):
        return 0.0
    return max(-1.0, min(1.0, raw))


def top_k_similar[T](
    query_vec: VectorLike,
    candidates: Sequence[tuple[T, VectorLike]],
    *,
    top_k: int = 5,
    min_score: float = 0.0,
) -> tuple[SimilarityHit[T], ...]:
    """Return top-K candidates by cosine similarity (deterministic tie-break by input order)."""
    if top_k <= 0 or not candidates:
        return ()
    q_unit = _to_unit_array(query_vec)
    if q_unit is None:
        return ()

    hits: list[SimilarityHit[T]] = []
    q_dim = q_unit.size
    for idx, (item, cand_vec) in enumerate(candidates):
        c_unit = _to_unit_array(cand_vec)
        if c_unit is None or c_unit.size != q_dim:
            continue
        score = max(-1.0, min(1.0, float(np.dot(q_unit, c_unit))))
        if score >= min_score:
            hits.append(SimilarityHit(item=item, score=score, index=idx))

    hits.sort(key=lambda h: (-h.score, h.index))
    return tuple(hits[:top_k])


def match_prototypes(
    query_vec: VectorLike,
    prototypes: Mapping[str, Sequence[VectorLike]],
    *,
    min_score: float = 0.0,
) -> tuple[PrototypeMatch, ...]:
    """Score each label by max cosine similarity across its few-shot prototype vectors."""
    if not prototypes:
        return ()
    q_unit = _to_unit_array(query_vec)
    if q_unit is None:
        return ()

    q_dim = q_unit.size
    scored: list[tuple[int, PrototypeMatch]] = []
    for label_order, (label, proto_vecs) in enumerate(prototypes.items()):
        best_score: float | None = None
        best_index = -1
        for proto_idx, proto_vec in enumerate(proto_vecs):
            p_unit = _to_unit_array(proto_vec)
            if p_unit is None or p_unit.size != q_dim:
                continue
            score = max(-1.0, min(1.0, float(np.dot(q_unit, p_unit))))
            if best_score is None or score > best_score:
                best_score = score
                best_index = proto_idx
        if best_score is not None and best_score >= min_score:
            scored.append(
                (
                    label_order,
                    PrototypeMatch(
                        label=label,
                        score=best_score,
                        matched_index=best_index,
                        match_mode="vector",
                    ),
                )
            )

    scored.sort(key=lambda pair: (-pair[1].score, pair[0]))
    return tuple(match for _, match in scored)


def extract_lexical_tokens(text: str) -> frozenset[str]:
    """Extract stopword-filtered CJK 2-grams and alphanumeric tokens (pure & deterministic)."""
    if not text:
        return frozenset()
    cleaned = _PUNCT_AND_SYMBOL_RE.sub(" ", text.strip().lower())
    if not cleaned.strip():
        return frozenset()

    tokens: set[str] = set()
    for run in _CJK_RUN_RE.findall(cleaned):
        if len(run) == 1:
            if run not in _CN_SINGLE_STOPWORDS:
                tokens.add(run)
            continue
        for i in range(len(run) - 1):
            bigram = run[i : i + 2]
            if bigram in _CN_BIGRAM_STOPWORDS:
                continue
            if bigram[0] in _CN_SINGLE_STOPWORDS and bigram[1] in _CN_SINGLE_STOPWORDS:
                continue
            tokens.add(bigram)

    for word in _ALNUM_TOKEN_RE.findall(cleaned):
        if len(word) < 2:
            continue
        if word in _EN_STOPWORDS:
            continue
        tokens.add(word)

    return frozenset(tokens)


def _token_overlap_score(
    tokens_a: frozenset[str],
    tokens_b: frozenset[str],
    mode: LexicalMode,
) -> float:
    if not tokens_a or not tokens_b:
        return 0.0
    inter = len(tokens_a & tokens_b)
    if inter == 0:
        return 0.0
    if mode == "jaccard":
        return inter / len(tokens_a | tokens_b)
    if mode == "containment":
        return inter / min(len(tokens_a), len(tokens_b))
    raise ValueError(f"Unsupported lexical similarity mode: {mode!r}")


def lexical_overlap_similarity(
    text_a: str,
    text_b: str,
    *,
    mode: LexicalMode = "jaccard",
) -> float:
    """Compute deterministic lexical overlap score in `[0.0, 1.0]`."""
    if mode not in ("jaccard", "containment"):
        raise ValueError(f"Unsupported lexical similarity mode: {mode!r}")
    return _token_overlap_score(
        extract_lexical_tokens(text_a),
        extract_lexical_tokens(text_b),
        mode,
    )


def _normalize_vector_batch(
    vectors: Sequence[VectorLike | None] | None,
    *,
    expected_len: int,
    expected_dim: int | None = None,
) -> list[np.ndarray[Any, Any]] | None:
    """Normalize a full vector sequence; returns `None` unless every vector is valid & same-dim."""
    if vectors is None or len(vectors) != expected_len:
        return None
    normalized: list[np.ndarray[Any, Any]] = []
    dim = expected_dim
    for vec in vectors:
        if vec is None:
            return None
        unit = _to_unit_array(vec)
        if unit is None:
            return None
        if dim is None:
            dim = unit.size
        elif unit.size != dim:
            return None
        normalized.append(unit)
    return normalized


def match_text_candidates[T](
    query_text: str,
    candidates: Sequence[tuple[T, str]],
    *,
    query_vec: VectorLike | None = None,
    candidate_vecs: Sequence[VectorLike | None] | None = None,
    top_k: int = 5,
    min_vector_score: float = 0.65,
    min_lexical_score: float = 0.25,
    lexical_mode: LexicalMode = "jaccard",
) -> tuple[TextMatchHit[T], ...]:
    """Match text candidates via cosine similarity when vectors are complete, else lexical overlap."""
    if lexical_mode not in ("jaccard", "containment"):
        raise ValueError(f"Unsupported lexical similarity mode: {lexical_mode!r}")
    if top_k <= 0 or not candidates:
        return ()

    q_unit = _to_unit_array(query_vec) if query_vec is not None else None
    c_units = (
        _normalize_vector_batch(
            candidate_vecs,
            expected_len=len(candidates),
            expected_dim=q_unit.size,
        )
        if q_unit is not None
        else None
    )

    if q_unit is not None and c_units is not None:
        vec_hits: list[TextMatchHit[T]] = []
        for idx, ((item, text), c_unit) in enumerate(zip(candidates, c_units, strict=True)):
            score = max(-1.0, min(1.0, float(np.dot(q_unit, c_unit))))
            if score >= min_vector_score:
                vec_hits.append(
                    TextMatchHit(
                        item=item,
                        text=text,
                        score=score,
                        index=idx,
                        match_mode="vector",
                    )
                )
        vec_hits.sort(key=lambda h: (-h.score, h.index))
        return tuple(vec_hits[:top_k])

    q_tokens = extract_lexical_tokens(query_text)
    if not q_tokens:
        return ()
    lex_hits: list[TextMatchHit[T]] = []
    for idx, (item, text) in enumerate(candidates):
        score = _token_overlap_score(q_tokens, extract_lexical_tokens(text), lexical_mode)
        if score >= min_lexical_score:
            lex_hits.append(
                TextMatchHit(
                    item=item,
                    text=text,
                    score=score,
                    index=idx,
                    match_mode="lexical",
                )
            )
    lex_hits.sort(key=lambda h: (-h.score, h.index))
    return tuple(lex_hits[:top_k])


def match_text_prototypes(
    query_text: str,
    prototypes: Mapping[str, Sequence[str]],
    *,
    query_vec: VectorLike | None = None,
    prototype_vecs: Mapping[str, Sequence[VectorLike | None]] | None = None,
    min_vector_score: float = 0.60,
    min_lexical_score: float = 0.20,
    lexical_mode: LexicalMode = "jaccard",
) -> tuple[PrototypeMatch, ...]:
    """Match text against few-shot label prototypes via vectors when complete, else lexical overlap."""
    if lexical_mode not in ("jaccard", "containment"):
        raise ValueError(f"Unsupported lexical similarity mode: {lexical_mode!r}")
    if not prototypes:
        return ()

    q_unit = _to_unit_array(query_vec) if query_vec is not None else None
    if q_unit is not None and prototype_vecs is not None:
        normalized_map: dict[str, list[np.ndarray[Any, Any]]] = {}
        valid_vectors = True
        has_any_proto = False
        for label, texts in prototypes.items():
            if not texts:
                normalized_map[label] = []
                continue
            has_any_proto = True
            raw_vecs = prototype_vecs.get(label)
            batch = _normalize_vector_batch(
                raw_vecs,
                expected_len=len(texts),
                expected_dim=q_unit.size,
            )
            if batch is None:
                valid_vectors = False
                break
            normalized_map[label] = batch
        if valid_vectors and has_any_proto:
            return match_prototypes(q_unit, normalized_map, min_score=min_vector_score)

    q_tokens = extract_lexical_tokens(query_text)
    if not q_tokens:
        return ()
    scored: list[tuple[int, PrototypeMatch]] = []
    for label_order, (label, proto_texts) in enumerate(prototypes.items()):
        best_score: float | None = None
        best_index = -1
        for proto_idx, proto_text in enumerate(proto_texts):
            score = _token_overlap_score(
                q_tokens,
                extract_lexical_tokens(proto_text),
                lexical_mode,
            )
            if best_score is None or score > best_score:
                best_score = score
                best_index = proto_idx
        if best_score is not None and best_score >= min_lexical_score:
            scored.append(
                (
                    label_order,
                    PrototypeMatch(
                        label=label,
                        score=best_score,
                        matched_index=best_index,
                        match_mode="lexical",
                    ),
                )
            )
    scored.sort(key=lambda pair: (-pair[1].score, pair[0]))
    return tuple(match for _, match in scored)


def find_cross_source_pairs[TL, TR](
    left_items: Sequence[tuple[TL, str]],
    right_items: Sequence[tuple[TR, str]],
    *,
    left_vecs: Sequence[VectorLike | None] | None = None,
    right_vecs: Sequence[VectorLike | None] | None = None,
    max_pairs: int = 5,
    min_vector_score: float = 0.62,
    min_lexical_score: float = 0.22,
    lexical_mode: LexicalMode = "jaccard",
) -> tuple[CrossSourceMatch[TL, TR], ...]:
    """Find top cross-source correlated pairs via cosine matrix or automatic lexical fallback."""
    if lexical_mode not in ("jaccard", "containment"):
        raise ValueError(f"Unsupported lexical similarity mode: {lexical_mode!r}")
    if max_pairs <= 0 or not left_items or not right_items:
        return ()

    left_units = _normalize_vector_batch(left_vecs, expected_len=len(left_items))
    right_units = (
        _normalize_vector_batch(
            right_vecs,
            expected_len=len(right_items),
            expected_dim=left_units[0].size,
        )
        if left_units is not None
        else None
    )

    if left_units is not None and right_units is not None:
        left_mat = np.stack(left_units, axis=0)
        right_mat = np.stack(right_units, axis=0)
        sim_matrix = np.clip(left_mat @ right_mat.T, -1.0, 1.0)
        vec_pairs: list[CrossSourceMatch[TL, TR]] = []
        for l_idx, (l_item, _) in enumerate(left_items):
            for r_idx, (r_item, _) in enumerate(right_items):
                score = float(sim_matrix[l_idx, r_idx])
                if score >= min_vector_score:
                    vec_pairs.append(
                        CrossSourceMatch(
                            left=l_item,
                            right=r_item,
                            left_index=l_idx,
                            right_index=r_idx,
                            score=score,
                            match_mode="vector",
                        )
                    )
        vec_pairs.sort(key=lambda m: (-m.score, m.left_index, m.right_index))
        return tuple(vec_pairs[:max_pairs])

    left_tokens = [extract_lexical_tokens(text) for _, text in left_items]
    right_tokens = [extract_lexical_tokens(text) for _, text in right_items]
    lex_pairs: list[CrossSourceMatch[TL, TR]] = []
    for l_idx, ((l_item, _), l_tok) in enumerate(zip(left_items, left_tokens, strict=True)):
        if not l_tok:
            continue
        for r_idx, ((r_item, _), r_tok) in enumerate(zip(right_items, right_tokens, strict=True)):
            if not r_tok:
                continue
            score = _token_overlap_score(l_tok, r_tok, lexical_mode)
            if score >= min_lexical_score:
                lex_pairs.append(
                    CrossSourceMatch(
                        left=l_item,
                        right=r_item,
                        left_index=l_idx,
                        right_index=r_idx,
                        score=score,
                        match_mode="lexical",
                    )
                )
    lex_pairs.sort(key=lambda m: (-m.score, m.left_index, m.right_index))
    return tuple(lex_pairs[:max_pairs])


class LocalTextMatcher:
    """Thin async text encoder + matcher facade with zero ONNX/DB/business coupling.

    Accepts an optional injectable `embed_fn(texts, is_query)`. Any embedding failure,
    timeout, or `None` result is swallowed silently and automatically falls back to
    deterministic lexical overlap matching.
    """

    def __init__(self, embed_fn: EmbedFn | None = None) -> None:
        self._embed_fn = embed_fn

    @property
    def has_embedder(self) -> bool:
        """Whether an async embedding callback is configured."""
        return self._embed_fn is not None

    async def encode_texts(
        self,
        texts: Sequence[str],
        *,
        is_query: bool = False,
    ) -> list[tuple[float, ...]] | None:
        """Encode `texts` into L2-normalized float tuples, or return `None` on any failure."""
        if self._embed_fn is None:
            return None
        if not texts:
            return []
        try:
            raw = await self._embed_fn(list(texts), is_query)
            if raw is None or len(raw) != len(texts):
                return None

            result: list[tuple[float, ...]] = []
            expected_dim: int | None = None
            for vec in raw:
                normalized = l2_normalize(vec)
                if normalized is None:
                    return None
                if expected_dim is None:
                    expected_dim = len(normalized)
                elif len(normalized) != expected_dim:
                    return None
                result.append(normalized)
            return result
        except Exception:
            return None

    async def match_candidates[T](
        self,
        query_text: str,
        candidates: Sequence[tuple[T, str]],
        *,
        top_k: int = 5,
        min_vector_score: float = 0.65,
        min_lexical_score: float = 0.25,
        lexical_mode: LexicalMode = "jaccard",
    ) -> tuple[TextMatchHit[T], ...]:
        """Encode query and candidates when possible, then match with automatic lexical fallback."""
        if top_k <= 0 or not candidates:
            return ()
        query_vec: tuple[float, ...] | None = None
        candidate_vecs: list[tuple[float, ...]] | None = None
        if self._embed_fn is not None:
            q_vecs = await self.encode_texts([query_text], is_query=True)
            if q_vecs is not None and len(q_vecs) == 1:
                c_vecs = await self.encode_texts([text for _, text in candidates], is_query=False)
                if c_vecs is not None and len(c_vecs) == len(candidates):
                    query_vec = q_vecs[0]
                    candidate_vecs = c_vecs
        return match_text_candidates(
            query_text,
            candidates,
            query_vec=query_vec,
            candidate_vecs=candidate_vecs,
            top_k=top_k,
            min_vector_score=min_vector_score,
            min_lexical_score=min_lexical_score,
            lexical_mode=lexical_mode,
        )

    async def match_prototypes(
        self,
        query_text: str,
        prototypes: Mapping[str, Sequence[str]],
        *,
        min_vector_score: float = 0.60,
        min_lexical_score: float = 0.20,
        lexical_mode: LexicalMode = "jaccard",
    ) -> tuple[PrototypeMatch, ...]:
        """Match query text against few-shot label prototypes with automatic lexical fallback."""
        if not prototypes:
            return ()
        query_vec: tuple[float, ...] | None = None
        proto_vec_map: dict[str, list[tuple[float, ...]]] | None = None
        if self._embed_fn is not None:
            flat_texts: list[str] = []
            spans: list[tuple[str, int, int]] = []
            for label, texts in prototypes.items():
                start = len(flat_texts)
                flat_texts.extend(texts)
                spans.append((label, start, len(flat_texts)))
            if flat_texts:
                q_vecs = await self.encode_texts([query_text], is_query=True)
                if q_vecs is not None and len(q_vecs) == 1:
                    p_vecs = await self.encode_texts(flat_texts, is_query=False)
                    if p_vecs is not None and len(p_vecs) == len(flat_texts):
                        query_vec = q_vecs[0]
                        proto_vec_map = {label: p_vecs[start:end] for label, start, end in spans}
        return match_text_prototypes(
            query_text,
            prototypes,
            query_vec=query_vec,
            prototype_vecs=proto_vec_map,
            min_vector_score=min_vector_score,
            min_lexical_score=min_lexical_score,
            lexical_mode=lexical_mode,
        )

    async def match_cross_source[TL, TR](
        self,
        left_items: Sequence[tuple[TL, str]],
        right_items: Sequence[tuple[TR, str]],
        *,
        max_pairs: int = 5,
        min_vector_score: float = 0.62,
        min_lexical_score: float = 0.22,
        lexical_mode: LexicalMode = "jaccard",
    ) -> tuple[CrossSourceMatch[TL, TR], ...]:
        """Find correlated pairs across two sources with automatic lexical fallback."""
        if max_pairs <= 0 or not left_items or not right_items:
            return ()
        left_vecs: list[tuple[float, ...]] | None = None
        right_vecs: list[tuple[float, ...]] | None = None
        if self._embed_fn is not None:
            combined_texts = [text for _, text in left_items] + [text for _, text in right_items]
            encoded = await self.encode_texts(combined_texts, is_query=False)
            if encoded is not None and len(encoded) == len(combined_texts):
                split_at = len(left_items)
                left_vecs = encoded[:split_at]
                right_vecs = encoded[split_at:]
        return find_cross_source_pairs(
            left_items,
            right_items,
            left_vecs=left_vecs,
            right_vecs=right_vecs,
            max_pairs=max_pairs,
            min_vector_score=min_vector_score,
            min_lexical_score=min_lexical_score,
            lexical_mode=lexical_mode,
        )
