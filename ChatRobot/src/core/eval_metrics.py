"""4 项确定性离线/本地回归评估纯计算指标（零 I/O、零网络、零 `tools/` 导入）。

职责与边界：
- 仅依赖 Python 标准库与 `core.context_dedup` 同口径词面 2-gram 重叠函数；
- 固化 4 项确定性指标供 `tools/eval_replay.py`（`--dry-run` 与 `--live` 本地报告）及单测复用：
  1. `context_redundancy_rate` (`[0.0, 1.0]`, `lower_is_better`)：注入段落间重复率；
  2. `customer_service_cliche_rate` (`[0.0, 1.0]`, `lower_is_better`)：客服/AI 套话命中率；
  3. `trailing_question_rate` (`[0.0, 1.0]`, `lower_is_better`)：非追问场景反问收尾率；
  4. `affect_length_fit_score` (`[0.0, 1.0]`, `higher_is_better`)：情绪味道/档位篇幅贴合度。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from core.context_dedup import (
    DEDUP_OVERLAP_THRESHOLD,
    compute_token_overlap_ratio,
    extract_effective_dedup_tokens,
    normalize_dedup_text,
)

OFFLINE_EVAL_METRIC_DIRECTIONS: Mapping[str, str] = MappingProxyType(
    {
        "context_redundancy_rate": "lower_is_better",
        "customer_service_cliche_rate": "lower_is_better",
        "trailing_question_rate": "lower_is_better",
        "affect_length_fit_score": "higher_is_better",
    }
)

# 情绪味道 / 档位目标句数区间表：(min_sentences, max_sentences)
AFFECT_LENGTH_BANDS: Mapping[str, tuple[int, int]] = MappingProxyType(
    {
        "1-2": (1, 2),
        "1-3": (1, 3),
        "2-5": (2, 5),
        "3-6": (3, 6),
        "P1": (1, 1),
    }
)

_BAND_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "1-2": "1-2",
        "1–2": "1-2",
        "moderate_angry": "1-2",
        "angry_moderate": "1-2",
        "1-3": "1-3",
        "1–3": "1-3",
        "neutral": "1-3",
        "low_mood": "1-3",
        "hurt": "1-3",
        "cooling": "1-3",
        "down_guilty": "1-3",
        "2-5": "2-5",
        "2–5": "2-5",
        "warm": "2-5",
        "warm_cozy": "2-5",
        "afterglow": "2-5",
        "worried": "2-5",
        "softened": "2-5",
        "longing": "2-5",
        "3-6": "3-6",
        "3–6": "3-6",
        "high_arousal": "3-6",
        "joy_smug": "3-6",
        "excited": "3-6",
        "long_owner": "3-6",
        "p1": "P1",
        "sleep": "P1",
        "sleep_boundary": "P1",
    }
)

CUSTOMER_SERVICE_CLICHE_PATTERNS: tuple[str, ...] = (
    "作为一名ai",
    "作为一个ai",
    "作为ai",
    "人工智能助手",
    "大型语言模型",
    "语言模型",
    "很高兴为您服务",
    "很荣幸为您服务",
    "如果您还有其他问题",
    "如果您有任何问题",
    "如果还有其他需要",
    "请随时告诉我",
    "祝您生活愉快",
    "感谢您的理解与支持",
    "为您解答",
    "希望对您有所帮助",
    "希望这能帮到您",
    "如需进一步帮助",
    "抱歉给您带来不便",
    "请问还有什么可以帮您",
    "有什么我可以帮您的",
    "感谢您的反馈",
    "期待您的回复",
)

_STICKER_TAG_RE = re.compile(r"\[(?:表情|sticker)\s*[:：][^\]]+\]", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?\r\n]+")
_TRAILING_DECORATION_RE = re.compile(r"""[\s~～"'”’）)】\]」』✨💕❤️🐾🐱]+$""")
_TRAILING_QUESTION_PHRASE_RE = re.compile(
    r"(?:吗|好不好|是不是|对不对|要不要|行不行|怎么样|怎么看|觉得呢|什么意思|为啥|为什么|干嘛呢|在干嘛)$"
)
_P1_MAX_CONCISE_CHARS: int = 35
_BAND_STEP_PENALTY: float = 0.35


@dataclass(frozen=True)
class AffectLengthSample:
    """单条情绪-篇幅贴合度评测样本。"""

    reply: str
    target_band: str = "1-3"
    owner_message_chars: int = 0


def _strip_sticker_tags(text: str) -> str:
    return _STICKER_TAG_RE.sub("", str(text or "")).strip()


def count_reply_sentences(text: str) -> int:
    """统计回复有效句数（剔除表情包标签与空白，按中英文句末标点与换行切分）。"""
    cleaned = _strip_sticker_tags(text)
    if not cleaned:
        return 0
    parts = [part.strip() for part in _SENTENCE_SPLIT_RE.split(cleaned) if part.strip()]
    return len(parts) if parts else 1


def compute_context_redundancy_rate(
    segments: Sequence[str],
    *,
    overlap_threshold: float = DEDUP_OVERLAP_THRESHOLD,
) -> float:
    """基于 `core.context_dedup` 同口径词面 2-gram 重叠计算注入段落间重复率（`[0.0, 1.0]`）。"""
    cleaned_segments = [str(seg or "").strip() for seg in segments if str(seg or "").strip()]
    if len(cleaned_segments) < 2:
        return 0.0

    indexed: list[tuple[str, frozenset[str]]] = [
        (normalize_dedup_text(seg), extract_effective_dedup_tokens(seg)) for seg in cleaned_segments
    ]
    redundant_count = 0
    for idx in range(1, len(indexed)):
        norm_cur, tokens_cur = indexed[idx]
        is_redundant = False
        for prev_idx in range(idx):
            norm_prev, tokens_prev = indexed[prev_idx]
            if norm_cur and norm_cur == norm_prev:
                is_redundant = True
                break
            if compute_token_overlap_ratio(tokens_cur, tokens_prev) >= overlap_threshold:
                is_redundant = True
                break
        if is_redundant:
            redundant_count += 1

    return max(0.0, min(1.0, redundant_count / (len(cleaned_segments) - 1)))


def compute_customer_service_cliche_rate(replies: Sequence[str]) -> float:
    """统计回复集合中命中确定性 AI/客服套话词表的比例（`[0.0, 1.0]`）。"""
    nonempty = [_strip_sticker_tags(r) for r in replies if _strip_sticker_tags(r)]
    if not nonempty:
        return 0.0

    hits = 0
    for reply in nonempty:
        lowered = re.sub(r"\s+", "", reply).lower()
        if any(pattern in lowered for pattern in CUSTOMER_SERVICE_CLICHE_PATTERNS):
            hits += 1
    return max(0.0, min(1.0, hits / len(nonempty)))


def _ends_with_trailing_question(reply: str) -> bool:
    cleaned = _strip_sticker_tags(reply)
    if not cleaned:
        return False
    stripped = _TRAILING_DECORATION_RE.sub("", cleaned).strip()
    if not stripped:
        return False
    if stripped.endswith(("?", "？")):
        return True
    return bool(_TRAILING_QUESTION_PHRASE_RE.search(stripped))


def compute_trailing_question_rate(
    replies: Sequence[str],
    *,
    question_modes: Sequence[bool] | None = None,
) -> float:
    """统计非提问/非主动追问场景下回复以疑问/反问收尾的比例（`[0.0, 1.0]`）。"""
    eligible: list[str] = []
    for idx, raw_reply in enumerate(replies):
        if question_modes is not None and idx < len(question_modes) and bool(question_modes[idx]):
            continue
        cleaned = _strip_sticker_tags(raw_reply)
        if cleaned:
            eligible.append(cleaned)
    if not eligible:
        return 0.0

    hits = sum(1 for reply in eligible if _ends_with_trailing_question(reply))
    return max(0.0, min(1.0, hits / len(eligible)))


def _resolve_length_band(raw_band: str, *, owner_message_chars: int = 0) -> tuple[str, int, int]:
    key = str(raw_band or "").strip()
    canonical = _BAND_ALIASES.get(key) or _BAND_ALIASES.get(key.lower()) or "1-3"
    if canonical != "P1" and int(owner_message_chars or 0) >= 80:
        canonical = "3-6"
    min_s, max_s = AFFECT_LENGTH_BANDS[canonical]
    return canonical, min_s, max_s


def _score_single_affect_length(
    reply: str,
    *,
    target_band: str,
    owner_message_chars: int = 0,
) -> float:
    cleaned = _strip_sticker_tags(reply)
    if not cleaned:
        return 0.0
    canonical, min_s, max_s = _resolve_length_band(
        target_band,
        owner_message_chars=owner_message_chars,
    )
    sentences = count_reply_sentences(cleaned)
    if sentences <= 0:
        return 0.0
    if canonical == "P1":
        if sentences == 1 and len(cleaned) <= _P1_MAX_CONCISE_CHARS:
            return 1.0
        extra_sentences = max(0, sentences - 1)
        overflow_penalty = (
            min(0.4, (len(cleaned) - _P1_MAX_CONCISE_CHARS) / 100.0)
            if len(cleaned) > _P1_MAX_CONCISE_CHARS
            else 0.0
        )
        return max(0.0, min(1.0, 1.0 - (_BAND_STEP_PENALTY * extra_sentences) - overflow_penalty))

    if min_s <= sentences <= max_s:
        return 1.0
    distance = (min_s - sentences) if sentences < min_s else (sentences - max_s)
    return max(0.0, min(1.0, 1.0 - (_BAND_STEP_PENALTY * distance)))


def compute_affect_length_fit_score(
    samples: Sequence[Mapping[str, Any] | AffectLengthSample],
) -> float:
    """按目标情绪句数区间（`1-2`/`1-3`/`2-5`/`3-6`/`P1`）计算篇幅贴合得分（`[0.0, 1.0]`）。"""
    scores: list[float] = []
    for sample in samples:
        if isinstance(sample, AffectLengthSample):
            reply = sample.reply
            band = sample.target_band
            owner_chars = sample.owner_message_chars
        elif isinstance(sample, Mapping):
            reply = str(sample.get("reply") or "")
            band = str(
                sample.get("target_band")
                or sample.get("band")
                or sample.get("affect_band")
                or sample.get("flavor_band")
                or "1-3"
            )
            owner_chars = int(sample.get("owner_message_chars") or 0)
        else:
            continue
        if not _strip_sticker_tags(reply):
            continue
        scores.append(
            _score_single_affect_length(
                reply,
                target_band=band,
                owner_message_chars=owner_chars,
            )
        )
    if not scores:
        return 1.0
    return max(0.0, min(1.0, sum(scores) / len(scores)))


def compute_offline_eval_metrics(
    *,
    context_segments_list: Sequence[Sequence[str]] = (),
    replies: Sequence[str] = (),
    question_modes: Sequence[bool] | None = None,
    affect_length_samples: Sequence[Mapping[str, Any] | AffectLengthSample] = (),
    overlap_threshold: float = DEDUP_OVERLAP_THRESHOLD,
) -> dict[str, float]:
    """汇总 4 项离线/本地确定性回归指标（返回 JSON 可序列化字典）。"""
    redundancy_scores = [
        compute_context_redundancy_rate(segs, overlap_threshold=overlap_threshold)
        for segs in context_segments_list
        if segs
    ]
    avg_redundancy = sum(redundancy_scores) / len(redundancy_scores) if redundancy_scores else 0.0
    cliche_rate = compute_customer_service_cliche_rate(replies)
    trailing_q_rate = compute_trailing_question_rate(replies, question_modes=question_modes)
    length_fit = compute_affect_length_fit_score(affect_length_samples)
    return {
        "context_redundancy_rate": round(avg_redundancy, 6),
        "customer_service_cliche_rate": round(cliche_rate, 6),
        "trailing_question_rate": round(trailing_q_rate, 6),
        "affect_length_fit_score": round(length_fit, 6),
    }


__all__ = [
    "AFFECT_LENGTH_BANDS",
    "CUSTOMER_SERVICE_CLICHE_PATTERNS",
    "OFFLINE_EVAL_METRIC_DIRECTIONS",
    "AffectLengthSample",
    "compute_affect_length_fit_score",
    "compute_context_redundancy_rate",
    "compute_customer_service_cliche_rate",
    "compute_offline_eval_metrics",
    "compute_trailing_question_rate",
    "count_reply_sentences",
]
