"""应用层注意力机制：上下文五维打分分层 + 0 Token 关键词/话题注意力唤醒。"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from core.identifiers import (
    ExternalMessageId,
    ExternalMessageIdInput,
    UserId,
    normalize_external_message_id,
    normalize_user_id,
)
from core.media import format_timestamp
from core.memory import StoredMessage

# === 文本分词、噪音过滤与注意力打分常数 ===
# 匹配长度 >= 2 的英文/数字/下划线词元，用于跨消息话题重叠计算
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}", re.IGNORECASE)
# 匹配长度 >= 2 的连续中文字符片段，用于提取 2-gram 话题特征
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
# 常见纯水群/无实质语义短词与纯占位标签集合（上下文降权，唤醒阶段 0 Token 抑制）
_NOISE_EXACT: set[str] = {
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
# 指示消息具备高信息密度或长期设定价值的提示词（如设定称呼、提问、偏好表达）
_SALIENCE_CUES: tuple[str, ...] = (
    "叫我", "记住", "以后", "不要", "别", "喜欢", "讨厌", "怎么", "为什么", "在哪", "多少", "？", "?"
)
# 指示消息具备开放提问/求助互动信号的触发词（用于提高注意力唤醒分）
_ENGAGE_CUES: tuple[str, ...] = (
    "谁知道", "怎么", "为什么", "为啥", "啥", "吗", "呢", "推荐", "求助", "有没有", "怎么弄", "？", "?"
)
# 提取中文 2-gram 话题词时需排除的高频虚词单字集合
_CJK_STOP_CHARS: set[str] = set("的了呢啊吗吧哦嗯哈呀哇嘛就都还也在是我你他她它这那和跟把被给让")
# 上下文注意力时间衰减特征尺度（秒），10 分钟衰减至 1/e
_TIME_DECAY_SCALE_SECONDS: float = 600.0
# 群聊中注意力背景层允许纳入的历史消息最大年龄（秒，1 小时）
_BACKGROUND_MAX_AGE_SECONDS: int = 3600
# 主人近期发言获得上下文温和提权的时间窗口（秒，30 分钟）
_OWNER_RECENCY_WINDOW_SECONDS: int = 1800
# 同人追问被视为「紧接上一轮快节奏续聊」的最大间隔秒数
_SAME_USER_FAST_TURN_SECONDS: float = 45.0
# 同人追问命中唤醒阈值时触发超高回复概率与极短冷却缩放的时间上限（秒）
_SAME_USER_BOOST_WINDOW_SECONDS: float = 60.0


@dataclass
class AttentionKeywordRule:
    keywords: list[str]
    weight: float = 0.30
    source: str = "manual"


@dataclass
class AttentionActivationResult:
    score: float
    effective_probability: float
    cooldown_scale: float
    direct_wake: bool
    mode_label: str
    matched_keywords: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)


class AttentionKeywordManager:
    """热读取 prompts/attention_keywords.txt，维护 0 Token 注意力唤醒兴趣词表。"""

    def __init__(self, file_path: Path | str) -> None:
        self.file_path = Path(file_path)

    def load_rules(self) -> list[AttentionKeywordRule]:
        if not self.file_path.is_file():
            return []
        try:
            lines = self.file_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []

        rules: list[AttentionKeywordRule] = []
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.replace("｜", "|").split("|")]
            kw_raw = parts[0].replace("，", ",").replace("、", ",")
            keywords = [k.strip() for k in kw_raw.split(",") if k.strip()]
            if not keywords:
                continue
            weight = 0.30
            if len(parts) >= 2 and parts[1]:
                try:
                    weight = max(0.05, min(0.60, float(parts[1])))
                except ValueError:
                    weight = 0.30
            rules.append(AttentionKeywordRule(keywords=keywords, weight=weight))
        return rules

    def count_keywords(self) -> int:
        return sum(len(r.keywords) for r in self.load_rules())


def _keyword_in_text(keyword: str, lowered_text: str) -> bool:
    kw = keyword.strip().lower()
    if not kw:
        return False
    # 短纯英文/数字词（如 SC、AI、C2）要求两侧非字母数字边界，防止误匹配 script/mail
    if len(kw) <= 3 and re.fullmatch(r"[a-z0-9]+", kw):
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", lowered_text))
    return kw in lowered_text


def _is_noise_text(text: str, *, has_images: bool = False) -> bool:
    if has_images:
        return False
    cleaned = (text or "").strip().lower()
    if not cleaned or cleaned in _NOISE_EXACT:
        return True
    if len(cleaned) <= 2 and not any(cue in cleaned for cue in _SALIENCE_CUES):
        return True
    if re.fullmatch(r"[哈呵嘿笑草6?？!！.。~～]+", cleaned):
        return True
    return False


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
        current_user_ids: Iterable[UserId | int],
        mentioned_user_ids: Iterable[UserId | int] = (),
        quoted_message_ids: Iterable[ExternalMessageIdInput] = (),
        owner_user_ids: Iterable[UserId | int] = (),
        current_text: str = "",
        is_direct: bool = True,
        is_private: bool = False,
        has_images: bool = False,
        max_context_limit: int = 25,
        now_ts: int | None = None,
        context_mode: str = "legacy_split",
        context_window_size: int = 35,
        stale_media_hours: float = 4.0,
    ) -> AttentionContextResult:
        norm_current_uids = {normalize_user_id(u) for u in current_user_ids}
        norm_mentioned_uids = {normalize_user_id(u) for u in mentioned_user_ids}
        norm_owner_uids = {normalize_user_id(u) for u in owner_user_ids}
        normalized_quotes: set[ExternalMessageId] = {
            normalized
            for message_id in quoted_message_ids
            if (normalized := normalize_external_message_id(message_id)) is not None
        }
        focus_budget, bg_budget = compute_context_budget(
            max_context_limit=max_context_limit,
            is_direct=is_direct,
            is_private=is_private,
            current_text=current_text,
            has_quote=bool(normalized_quotes),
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
        if context_mode == "chronological":
            ordered = sorted(candidates, key=lambda m: (m.created_at, m.id))
            window = ordered[-max(1, int(context_window_size)):]
            if stale_media_hours > 0:
                cutoff = now - int(stale_media_hours * 3600)
                window = [
                    m for m in window
                    if not (
                        int(m.created_at) < cutoff
                        and (m.image_caption or "图片" in (m.content or "") or "表情包" in (m.content or ""))
                    )
                ]
            return AttentionContextResult(
                focus_messages=window,
                background_messages=[],
                dropped_count=len(candidates) - len(window),
                total_candidates=len(candidates),
                budget_total=len(window),
                scored_all=[ScoredContextMessage(message=m, score=1.0, tier="focus") for m in window],
            )
        query_tokens = _extract_topic_tokens(current_text)
        total = len(candidates)

        scored: list[ScoredContextMessage] = []
        for idx, msg in enumerate(candidates):
            recency_rank = total - 1 - idx  # 0 = 最新一条历史
            age_sec = max(0, now - int(msg.created_at))
            reasons: list[str] = []

            # 1. 时间衰减 + 轮次临近度（最高 0.34）
            time_decay = math.exp(-age_sec / _TIME_DECAY_SCALE_SECONDS)
            rank_decay = math.exp(-recency_rank / 10.0)
            recency_score = 0.34 * (0.65 * time_decay + 0.35 * rank_decay)
            score = recency_score

            # 2. 对话线程与人物亲和度（最高 0.45）
            msg_uid = normalize_user_id(msg.user_id)
            if msg.message_id is not None and msg.message_id in normalized_quotes:
                score += 0.48
                reasons.append("被引用")
            if msg_uid in norm_current_uids:
                score += 0.26
                reasons.append("同说话人")
            elif msg_uid in norm_mentioned_uids:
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
            if msg_uid in norm_owner_uids and age_sec <= _OWNER_RECENCY_WINDOW_SECONDS:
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
            if item.score >= 0.20 and age_sec <= _BACKGROUND_MAX_AGE_SECONDS:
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
        speaker = f"{msg.nickname}(ID:{msg.user_id})" if msg.role == "user" else f"{msg.nickname}(你自己)"
        return f"[{ts}] {speaker}: {text}"

    @classmethod
    def format_for_prompt(
        cls,
        result: AttentionContextResult,
        *,
        is_private: bool = False,
        chronological: bool = False,
    ) -> str:
        """将分层筛选后的上下文格式化为高/中注意力区块，引导大模型区分主次。"""
        if chronological:
            lines = [cls._format_line(m, compact=False) for m in result.selected_messages]
            return "【按时间顺序的最近对话】\n" + "\n".join(lines) if lines else ""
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

    def evaluate_activation(
        self,
        *,
        text: str,
        has_images: bool,
        base_probability: float,
        dynamic_probability: float,
        dynamic_cooldown_scale: float,
        dynamic_mode: str,
        is_owner: bool,
        in_active_window: bool,
        ambient_streak: int,
        max_ambient_streak: int,
        keyword_rules: Sequence[AttentionKeywordRule],
        recent_bot_texts: Sequence[str] = (),
        meme_hits_count: int = 0,
        wake_threshold: float = 0.72,
        is_replied_user: bool = False,
        seconds_since_bot_reply: float | None = None,
    ) -> AttentionActivationResult:
        """0 Token 计算群消息的注意力唤醒分，并动态调节插话概率与冷却缩放。"""
        if base_probability <= 0:
            return AttentionActivationResult(
                score=0.0,
                effective_probability=0.0,
                cooldown_scale=1.0,
                direct_wake=False,
                mode_label="关闭",
            )

        cleaned = (text or "").strip()
        lowered = cleaned.lower()
        reasons: list[str] = []
        matched_keywords: list[str] = []

        # 1. 兴趣关键词表匹配（最高 +0.55）
        kw_weights: list[float] = []
        for rule in keyword_rules:
            for kw in rule.keywords:
                if _keyword_in_text(kw, lowered):
                    matched_keywords.append(kw)
                    kw_weights.append(rule.weight)
                    break

        is_noise = (not matched_keywords) and (meme_hits_count == 0) and _is_noise_text(
            cleaned, has_images=has_images
        )
        if is_noise:
            return AttentionActivationResult(
                score=0.05,
                effective_probability=min(dynamic_probability, 0.01),
                cooldown_scale=max(1.0, dynamic_cooldown_scale),
                direct_wake=False,
                mode_label="注意力水词抑制",
                reasons=["纯水词"],
            )

        score = 0.14  # 有效普通消息基础注意力
        if kw_weights:
            kw_weights.sort(reverse=True)
            kw_boost = min(0.55, kw_weights[0] + 0.08 * (len(kw_weights) - 1))
            score += kw_boost
            reasons.append("关键词:" + "/".join(matched_keywords[:2]))

        if meme_hits_count > 0:
            meme_boost = min(0.28, 0.20 + 0.08 * (meme_hits_count - 1))
            score += meme_boost
            reasons.append("热梗命中")

        # 2. 与机器人近期发言的话头延续度 + 同人追问亲和度
        has_topic_overlap = False
        if in_active_window and recent_bot_texts:
            msg_tokens = _extract_topic_tokens(cleaned)
            bot_tokens: set[str] = set()
            for bt in recent_bot_texts:
                bot_tokens |= _extract_topic_tokens(bt)
            overlap = msg_tokens & bot_tokens
            if overlap:
                has_topic_overlap = True
                score += min(0.34, 0.24 + 0.05 * len(overlap))
                reasons.append("延续话头")
            elif ambient_streak < max_ambient_streak:
                score += 0.14
                reasons.append("热聊窗口")

        # 刚回复过的同一位群友紧接着追问/搭话（没再 @ 机器人也应自然接住）
        if in_active_window and is_replied_user and ambient_streak < max_ambient_streak:
            within_fast_turn = (
                seconds_since_bot_reply is None
                or seconds_since_bot_reply <= _SAME_USER_FAST_TURN_SECONDS
            )
            if within_fast_turn and ambient_streak == 0:
                score += 0.44
                reasons.append("同人追问")
            elif within_fast_turn:
                score += 0.32
                reasons.append("同人续聊")
            else:
                score += 0.22
                reasons.append("同人续聊")

        # 3. 互动信号：开放提问、信息量、图片、主人加权
        if any(cue in cleaned for cue in _ENGAGE_CUES):
            score += 0.16
            reasons.append("提问互动")
        if len(cleaned) >= 12:
            score += 0.08
        if has_images:
            score += 0.12
            reasons.append("含图")
        if is_owner:
            score += 0.15
            reasons.append("主人")

        # 4. 连聊防刷屏阻尼：达到上限后自动大幅降温
        cooled_down = in_active_window and ambient_streak >= max_ambient_streak
        if cooled_down:
            score *= 0.35
            reasons.append("连聊降温")
        elif ambient_streak >= 2:
            score *= 0.85

        score = max(0.0, min(1.0, score))

        # 5. 将注意力分映射为最终插话概率与冷却缩放
        direct_wake = False
        cd_scale = dynamic_cooldown_scale
        if (not cooled_down) and score >= wake_threshold:
            eff_prob = max(dynamic_probability, min(0.95, 0.72 + (score - wake_threshold) * 1.2))
            cd_scale = min(dynamic_cooldown_scale, 0.5)
            if is_replied_user and (
                seconds_since_bot_reply is None
                or seconds_since_bot_reply <= _SAME_USER_BOOST_WINDOW_SECONDS
            ):
                eff_prob = max(eff_prob, 0.95 if has_topic_overlap else 0.90)
                cd_scale = min(cd_scale, 0.25)
            direct_wake = True
            mode_label = f"注意力唤醒[{'/'.join(reasons[:2]) or dynamic_mode}]"
        elif score >= 0.40:
            attn_mult = 1.0 + (score - 0.35) * 3.0
            eff_prob = min(0.85, max(dynamic_probability * attn_mult, score * 0.65))
            cd_scale = min(dynamic_cooldown_scale, 0.7)
            mode_label = f"注意力提权[{'/'.join(reasons[:2]) or dynamic_mode}]"
        else:
            eff_prob = min(0.85, dynamic_probability * (0.45 + score))
            mode_label = f"注意力低频({dynamic_mode})"

        return AttentionActivationResult(
            score=score,
            effective_probability=max(0.0, min(0.95, eff_prob)),
            cooldown_scale=cd_scale,
            direct_wake=direct_wake,
            mode_label=mode_label,
            matched_keywords=matched_keywords,
            reasons=reasons,
        )
