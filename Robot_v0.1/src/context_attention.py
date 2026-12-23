"""应用层上下文注意力机制（0 Token 本地多维打分 + 动态预算裁剪 + 分层 Prompt 构建）。"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import re
import time
from typing import Sequence

from memory import StoredMessage
from onebot_parser import format_timestamp

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}", re.IGNORECASE)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_NOISE_EXACT = {
    "草",
    "哈哈",
    "哈哈哈",
    "哈哈哈哈",
    "hh",
    "hhh",
    "6",
    "66",
    "666",
    "1",
    "+1",
    "？",
    "?",
    "？？",
    "??",
    "哦",
    "嗯",
    "啊",
    "ok",
    "好",
    "行",
    "[图片/表情包]",
    "[大表情]",
    "[QQ小黄脸]",
    "（发了一张表情包）",
}
_SALIENCE_CUES = ("叫我", "记住", "以后", "不要", "别", "喜欢", "讨厌", "怎么", "为什么", "在哪", "多少", "？", "?")
_CJK_STOP_CHARS = set("的了呢啊吗吧哦嗯哈呀哇嘛就都还也在是我你他她它这那和跟把被给让")


@dataclass
class ScoredContextMessage:
    message: StoredMessage
    score: float
    tier: str  # "focus" | "background" | "dropped"
    reasons: list[str] = field(default_factory=list)


@dataclass
class AttentionContextResult:
    focus_messages: list[StoredMessage]
    background_messages: list[StoredMessage]
    dropped_count: int
    total_candidates: int
    budget_total: int
    scored_all: list[ScoredContextMessage] = field(default_factory=list)

    @property
    def selected_messages(self) -> list[StoredMessage]:
        """返回最终保留的所有消息（按时间正序）。"""
        combined = list(self.focus_messages) + list(self.background_messages)
        combined.sort(key=lambda m: (m.created_at, m.id))
        return combined


def _extract_topic_tokens(text: str) -> set[str]:
    """零依赖轻量提取中英文话题特征（英文/数字词 + 中文双字词片）。"""
    cleaned = (text or "").strip().lower()
    if not cleaned:
        return set()
    tokens: set[str] = set(_ASCII_TOKEN_RE.findall(cleaned))
    for run in _CJK_RUN_RE.findall(cleaned):
        if len(run) == 2:
            if not all(ch in _CJK_STOP_CHARS for ch in run):
                tokens.add(run)
        else:
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if not all(ch in _CJK_STOP_CHARS for ch in bg):
                    tokens.add(bg)
    return tokens


def _is_noise_message(msg: StoredMessage) -> bool:
    if msg.image_caption:
        return False
    cleaned = (msg.content or "").strip().lower()
    if not cleaned or cleaned in _NOISE_EXACT:
        return True
    if len(cleaned) <= 2 and not any(cue in cleaned for cue in _SALIENCE_CUES):
        return True
    if re.fullmatch(r"[哈呵嘿笑草6?？!！.。~～]+", cleaned):
        return True
    return False


def compute_context_budget(
    *,
    max_context_limit: int,
    is_direct: bool,
    is_private: bool,
    current_text: str,
    has_quote: bool = False,
    has_images: bool = False,
) -> tuple[int, int]:
    """按对话场景动态计算 (核心焦点上限, 背景参考上限)，避免上下文冗余。"""
    cap = max(4, int(max_context_limit))
    text_len = len((current_text or "").strip())

    if is_private:
        focus = min(14, max(4, int(cap * 0.65)))
        bg = min(6, max(0, cap - focus))
        return focus, bg

    if not is_direct:
        # 随机插话：短平快，聚焦最关键的几句，大幅压低输入 Token
        focus = min(5, max(3, cap // 4))
        bg = min(4, max(1, cap // 6))
        total = focus + bg
        if total > cap:
            bg = max(0, cap - focus)
        return focus, bg

    # 群聊直呼/追问：简单短句给中轻预算，复杂提问或引用追问给充足预算
    if text_len <= 8 and not has_quote and not has_images:
        focus = min(6, max(4, cap // 3))
        bg = min(4, max(1, cap // 5))
    else:
        focus = min(10, max(5, int(cap * 0.5)))
        bg = min(6, max(2, cap - focus))

    if focus + bg > cap:
        bg = max(0, cap - focus)
    return focus, bg


class ContextAttentionEngine:
    """五维上下文注意力打分与分层选择器（时间衰减 / 线程亲和 / 话题重叠 / 信息密度 / 主人权重）。"""

    def select(
        self,
        *,
        candidates: Sequence[StoredMessage],
        current_user_ids: set[int],
        mentioned_user_ids: set[int] = frozenset(),  # type: ignore[assignment]
        quoted_message_ids: set[int] = frozenset(),  # type: ignore[assignment]
        owner_user_ids: set[int] = frozenset(),  # type: ignore[assignment]
        current_text: str = "",
        is_direct: bool = True,
        is_private: bool = False,
        has_images: bool = False,
        max_context_limit: int = 25,
        now_ts: int | None = None,
    ) -> AttentionContextResult:
        focus_budget, bg_budget = compute_context_budget(
            max_context_limit=max_context_limit,
            is_direct=is_direct,
            is_private=is_private,
            current_text=current_text,
            has_quote=bool(quoted_message_ids),
            has_images=has_images,
        )
        if not candidates:
            return AttentionContextResult(
                focus_messages=[],
                background_messages=[],
                dropped_count=0,
                total_candidates=0,
                budget_total=focus_budget + bg_budget,
            )

        now = int(now_ts if now_ts is not None else time.time())
        query_tokens = _extract_topic_tokens(current_text)
        total = len(candidates)

        scored: list[ScoredContextMessage] = []
        for idx, msg in enumerate(candidates):
            recency_rank = total - 1 - idx  # 0 = 最新一条历史
            age_sec = max(0, now - int(msg.created_at))
            reasons: list[str] = []

            # 1. 时间衰减 + 轮次临近度（最高 0.34）
            time_decay = math.exp(-age_sec / 600.0)
            rank_decay = math.exp(-recency_rank / 10.0)
            recency_score = 0.34 * (0.65 * time_decay + 0.35 * rank_decay)
            score = recency_score

            # 2. 对话线程与人物亲和度（最高 0.45）
            if msg.message_id is not None and msg.message_id in quoted_message_ids:
                score += 0.48
                reasons.append("被引用")
            if msg.user_id in current_user_ids:
                score += 0.26
                reasons.append("同说话人")
            elif msg.user_id in mentioned_user_ids:
                score += 0.24
                reasons.append("被@对象")
            elif msg.role == "assistant":
                bot_boost = 0.23 if (recency_rank <= 8 or age_sec <= 300) else 0.10
                score += bot_boost
                reasons.append("机器人上下文")

            # 3. 话题与实体关键词重叠（最高 0.32，可把较早的相关设定拉回高注意力）
            if query_tokens:
                msg_text = f"{msg.content} {msg.image_caption}".strip()
                msg_tokens = _extract_topic_tokens(msg_text)
                overlap = query_tokens & msg_tokens
                if overlap:
                    overlap_ratio = len(overlap) / max(1, min(len(query_tokens), 4))
                    topic_boost = min(0.32, 0.16 + 0.16 * overlap_ratio)
                    score += topic_boost
                    reasons.append(f"话题重叠({len(overlap)})")

            # 4. 信息密度与水词降权（-0.16 ~ +0.14）
            if _is_noise_message(msg):
                if recency_rank > 0:
                    score -= 0.16
                    reasons.append("水词降权")
            else:
                text_body = msg.content or ""
                if any(cue in text_body for cue in _SALIENCE_CUES):
                    score += 0.10
                    reasons.append("高信息句")
                if msg.image_caption:
                    score += 0.06
                    reasons.append("含图意")
                if len(text_body.strip()) >= 10:
                    score += 0.04

            # 5. 主人近期发言温和提权（+0.08）
            if msg.user_id in owner_user_ids and age_sec <= 1800:
                score += 0.08
                reasons.append("主人发言")

            clamped = max(0.0, min(1.0, score))
            scored.append(ScoredContextMessage(message=msg, score=clamped, tier="dropped", reasons=reasons))

        # 按分数降序挑选核心焦点（同分优先更近的消息）
        ranked = sorted(
            enumerate(scored),
            key=lambda pair: (pair[1].score, pair[0]),
            reverse=True,
        )

        focus_indices: set[int] = set()
        for orig_idx, item in ranked:
            if len(focus_indices) >= focus_budget:
                break
            if item.score >= 0.42 or (not focus_indices and item.score >= 0.25):
                focus_indices.add(orig_idx)
                item.tier = "focus"

        # 其余消息中挑选中注意力群聊背景（优先保底最近发生的氛围，不拉太老的废话）
        bg_indices: set[int] = set()
        for orig_idx, item in ranked:
            if orig_idx in focus_indices:
                continue
            if len(bg_indices) >= bg_budget:
                break
            age_sec = max(0, now - int(item.message.created_at))
            if item.score >= 0.20 and age_sec <= 3600:
                bg_indices.add(orig_idx)
                item.tier = "background"

        focus_msgs = [scored[i].message for i in sorted(focus_indices)]
        bg_msgs = [scored[i].message for i in sorted(bg_indices)]
        dropped_count = total - len(focus_msgs) - len(bg_msgs)

        return AttentionContextResult(
            focus_messages=focus_msgs,
            background_messages=bg_msgs,
            dropped_count=dropped_count,
            total_candidates=total,
            budget_total=focus_budget + bg_budget,
            scored_all=scored,
        )

    @staticmethod
    def _format_line(msg: StoredMessage, *, compact: bool = False) -> str:
        ts = format_timestamp(msg.created_at)
        text = (msg.content or "[非文本消息]").strip()
        if compact and len(text) > 60:
            text = text[:57] + "..."
        if msg.image_caption:
            cap = msg.image_caption[:40] + "..." if (compact and len(msg.image_caption) > 40) else msg.image_caption
            text = f"{text}（图：{cap}）" if compact else f"{text}（图片/表情包内容：{cap}）"
        speaker = f"{msg.nickname}(QQ:{msg.user_id})" if msg.role == "user" else msg.nickname
        return f"[{ts}] {speaker}: {text}"

    @classmethod
    def format_for_prompt(
        cls,
        result: AttentionContextResult,
        *,
        is_private: bool = False,
    ) -> str:
        """将分层筛选后的上下文格式化为高/中注意力区块，引导大模型区分主次。"""
        sections: list[str] = []
        if result.focus_messages:
            focus_title = (
                "【核心焦点对话（高注意力 · 请紧扣这里回应）】"
                if is_private
                else "【核心焦点上下文（高注意力 · 当前主对话线，请优先针对这里回应）】"
            )
            focus_lines = [cls._format_line(m, compact=False) for m in result.focus_messages]
            sections.append(f"{focus_title}\n" + "\n".join(focus_lines))

        if result.background_messages:
            bg_title = (
                "【较早聊天背景（中注意力 · 仅作补充参考）】"
                if is_private
                else "【近期群聊氛围背景（中注意力 · 仅了解气氛，不要强行跨话题接话）】"
            )
            bg_lines = [cls._format_line(m, compact=True) for m in result.background_messages]
            sections.append(f"{bg_title}\n" + "\n".join(bg_lines))

        return "\n\n".join(sections)
