"""四段认知管线阶段 ②（认知快照）与阶段 ③（纯函数表达规划）。

职责与边界：
- 定义不可变 `CognitionSnapshot`（包装 `GlobalStateSnapshot` 与 `TimelineEvent` 为深层冻结视图）
  和不可变 `ExpressionPlan`（含多模态同源预留纯数据槽，不写任何假逻辑）；
- 实现严格纯函数风格的 `ExpressionPlanner` / `plan_expression`：不持有 `BotBrain`、数据库、
  仓储、`ModelGateway` 或任何可变服务，同输入必得同输出；
- 按 `ReplyPipeline.flush_burst()` 原字节序拼装 `dynamic_tail_cue`（绝不触碰 `fixed_system_prefix`）；
- 落实第一道公域硬门禁（规划与构造期）：除非 `is_owner_dm and not is_public_channel`，
  强制清空 `affect_cue` 与 `inner_thought_hint` 且绝不拼入 `dynamic_tail_cue`。
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

from core.cognition.perception import (
    FrozenGlobalStateSnapshot,
    FrozenTimelineEvent,
    PerceptionFrame,
)
from core.memory.models import TimelineEvent
from core.persona.cue_renderer import ToneCueResult
from core.persona.state_math import (
    SATIETY_FULL_THRESHOLD,
    SATIETY_HUNGRY_THRESHOLD,
    PhysicalSignal,
)

if TYPE_CHECKING:
    from core.persona.affect_flavors import AffectExpressionBundle
    from core.persona.state import GlobalStateSnapshot

PUBLIC_CHANNEL_GUIDANCE_HINT: str = (
    "当前为公开评论区，请用简短自然的纯文本回复，避免提及求赞、三连、关注、私信、外链或引流词。"
)
MAX_DYNAMIC_TAIL_CHARS: int = 2048
AFFECT_CUE_PREFIX: str = "[此刻心情波动]"
BUBBLE_DELAY_SCALE_MIN: float = 0.75
BUBBLE_DELAY_SCALE_MAX: float = 1.35
_STICKER_BIAS_MIN: float = 0.20
_STICKER_BIAS_MAX: float = 1.50
THINKING_LEVEL_RANKS: Mapping[str, int] = MappingProxyType(
    {
        "minimal": 0,
        "low": 1,
        "medium": 2,
        "high": 3,
        "xhigh": 4,
    }
)

_SENTENCE_BOUNDARY_RE = re.compile(r"(?<=[。！？!?；;])")


def _normalize_thinking_level(level: str) -> str:
    cleaned = str(level or "").strip().lower()
    return cleaned if cleaned in THINKING_LEVEL_RANKS else ""


def _clamp_bubble_delay_scale(value: float) -> float:
    if isinstance(value, bool):
        return 1.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(parsed):
        return 1.0
    return max(BUBBLE_DELAY_SCALE_MIN, min(BUBBLE_DELAY_SCALE_MAX, parsed))


def _sanitize_sticker_bucket_bias(
    raw: Sequence[tuple[str, float]],
) -> tuple[tuple[str, float], ...]:
    cleaned: list[tuple[str, float]] = []
    for item in raw:
        if len(item) != 2:
            continue
        raw_label, raw_weight = item
        label = str(raw_label or "").strip()
        if not label or isinstance(raw_weight, bool):
            continue
        try:
            parsed = float(raw_weight)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(parsed):
            continue
        weight = max(_STICKER_BIAS_MIN, min(_STICKER_BIAS_MAX, parsed))
        cleaned.append((label, weight))
    return tuple(cleaned)


def resolve_adaptive_thinking_level(
    *,
    base_level: str,
    enable_adaptive_thinking: bool,
    is_public_channel: bool,
    is_owner_dm: bool,
    is_direct: bool,
    is_question_mode: bool,
    affect_cue: str = "",
) -> str:
    """按场景自适应解析思考档位（纯函数，严守公域不抬升、高档不降配、尊重 minimal）。"""
    normalized_base = str(base_level or "").strip().lower()
    if normalized_base not in THINKING_LEVEL_RANKS:
        return normalized_base
    if not enable_adaptive_thinking:
        return normalized_base
    if is_public_channel:
        return normalized_base
    if normalized_base in {"medium", "high", "xhigh"}:
        return normalized_base
    if normalized_base == "minimal":
        return "minimal"
    if normalized_base == "low":
        if is_owner_dm or (is_direct and is_question_mode) or bool(str(affect_cue or "").strip()):
            return "medium"
        return "low"
    return normalized_base


def _coerce_state_snapshot(
    state: FrozenGlobalStateSnapshot | GlobalStateSnapshot,
) -> FrozenGlobalStateSnapshot:
    return FrozenGlobalStateSnapshot.from_state(state)


@dataclass(frozen=True)
class CognitionSnapshot:
    """四段认知管线阶段 ②（认知演化）产出的不可变结果快照。"""

    burst_signal: PhysicalSignal
    state_snapshot: FrozenGlobalStateSnapshot
    tone_cue: str = ""
    tone_cue_result: ToneCueResult | None = None
    relevant_timeline: tuple[FrozenTimelineEvent, ...] = ()
    skill_context: str = ""
    skill_guidance: str = ""
    skill_temperature: float | None = None
    skill_min_output_tokens: int = 0
    suppress_casual_extras: bool = False
    skill_disables_split: bool = False
    lore_context: str = ""
    meme_context: str = ""
    changelog_context: str = ""
    self_knowledge_context: str = ""
    is_question_mode: bool = False
    allow_pass: bool = False
    allow_tools: bool = False
    wake_hint: str = ""

    def __post_init__(self) -> None:
        if isinstance(self.skill_min_output_tokens, bool):
            raise TypeError("skill_min_output_tokens 不能为布尔值")
        if isinstance(self.skill_temperature, bool):
            raise TypeError("skill_temperature 不能为布尔值")

        raw_state: FrozenGlobalStateSnapshot | GlobalStateSnapshot = self.state_snapshot
        object.__setattr__(self, "state_snapshot", _coerce_state_snapshot(raw_state))

        resolved_tone_cue = str(self.tone_cue or "")
        if not resolved_tone_cue and self.tone_cue_result is not None:
            resolved_tone_cue = str(self.tone_cue_result.synthesized_tone_cue)
        object.__setattr__(self, "tone_cue", resolved_tone_cue)

        raw_timeline: Sequence[TimelineEvent | FrozenTimelineEvent] = self.relevant_timeline
        object.__setattr__(
            self,
            "relevant_timeline",
            tuple(FrozenTimelineEvent.from_event(ev) for ev in raw_timeline),
        )
        object.__setattr__(
            self,
            "skill_temperature",
            float(self.skill_temperature) if self.skill_temperature is not None else None,
        )
        object.__setattr__(
            self,
            "skill_min_output_tokens",
            max(0, int(self.skill_min_output_tokens)),
        )
        object.__setattr__(self, "suppress_casual_extras", bool(self.suppress_casual_extras))
        object.__setattr__(self, "skill_disables_split", bool(self.skill_disables_split))
        object.__setattr__(self, "is_question_mode", bool(self.is_question_mode))
        object.__setattr__(self, "allow_pass", bool(self.allow_pass))
        object.__setattr__(self, "allow_tools", bool(self.allow_tools))
        object.__setattr__(
            self,
            "wake_hint",
            " ".join(str(self.wake_hint or "").split()).strip(),
        )


@dataclass(frozen=True)
class ExpressionPlan:
    """四段认知管线阶段 ③（表达规划）产出的不可变交接对象。

    内置第一道公域硬门禁：除非 `is_owner_dm=True` 且 `is_public_channel=False`，
    构造期自动强制清空 `affect_cue` 与 `inner_thought_hint`。
    """

    dynamic_tail_cue: str
    somatic_cue: str = ""
    reply_length_profile: str = ""
    is_question_mode: bool = False
    allow_pass: bool = False
    available_stickers: tuple[str, ...] = ()
    catchphrase_hint: str = ""
    effective_skill_guidance: str = ""
    # 前瞻多模态同源预留纯数据槽（v0.7.2 不写假逻辑）
    affect_cue: str = ""
    inner_thought_hint: str | None = None
    emotion_label: str = ""
    voice_style: str = ""
    avatar_motion: str = ""
    timing_hint: str = ""
    # 第一道公域硬门禁上下文标记（默认 fail-closed）
    is_owner_dm: bool = False
    is_public_channel: bool = False
    # v0.7.5 自适应思考、弹性篇幅、拆泡节奏与表情包偏置（向后兼容默认值）
    thinking_level: str = ""
    affect_length_guidance: str = ""
    affect_max_output_tokens: int = 0
    bubble_delay_scale: float = 1.0
    affect_disables_split: bool = False
    sticker_bucket_bias: tuple[tuple[str, float], ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.affect_max_output_tokens, bool):
            raise TypeError("affect_max_output_tokens 不能为布尔值")

        is_public = bool(self.is_public_channel)
        is_owner_dm = bool(self.is_owner_dm and not is_public)
        object.__setattr__(self, "is_public_channel", is_public)
        object.__setattr__(self, "is_owner_dm", is_owner_dm)
        object.__setattr__(self, "is_question_mode", bool(self.is_question_mode))
        object.__setattr__(self, "allow_pass", bool(self.allow_pass))
        object.__setattr__(self, "thinking_level", _normalize_thinking_level(self.thinking_level))

        stickers = () if is_public else tuple(str(s) for s in self.available_stickers if str(s))
        object.__setattr__(self, "available_stickers", stickers)

        allow_private_affect = is_owner_dm and not is_public
        if not allow_private_affect:
            object.__setattr__(self, "affect_cue", "")
            object.__setattr__(self, "inner_thought_hint", None)
            object.__setattr__(self, "affect_length_guidance", "")
            object.__setattr__(self, "affect_max_output_tokens", 0)
            object.__setattr__(self, "bubble_delay_scale", 1.0)
            object.__setattr__(self, "affect_disables_split", False)
            object.__setattr__(self, "sticker_bucket_bias", ())
        else:
            object.__setattr__(self, "affect_cue", str(self.affect_cue or "").strip())
            if self.inner_thought_hint is None:
                object.__setattr__(self, "inner_thought_hint", None)
            else:
                cleaned_hint = str(self.inner_thought_hint).strip()
                object.__setattr__(self, "inner_thought_hint", cleaned_hint or None)
            object.__setattr__(
                self,
                "affect_length_guidance",
                str(self.affect_length_guidance or "").strip(),
            )
            object.__setattr__(
                self,
                "affect_max_output_tokens",
                max(0, int(self.affect_max_output_tokens)),
            )
            object.__setattr__(
                self,
                "bubble_delay_scale",
                _clamp_bubble_delay_scale(self.bubble_delay_scale),
            )
            object.__setattr__(self, "affect_disables_split", bool(self.affect_disables_split))
            object.__setattr__(
                self,
                "sticker_bucket_bias",
                _sanitize_sticker_bucket_bias(self.sticker_bucket_bias),
            )


def derive_somatic_cue(
    state_snapshot: FrozenGlobalStateSnapshot | GlobalStateSnapshot,
    *,
    slim_prompt: bool,
) -> str:
    """按既有 `flush_burst()` 规则纯函数推导精简模式体感短句。"""
    if not slim_prompt:
        return ""
    if state_snapshot.satiety < SATIETY_HUNGRY_THRESHOLD:
        return "有点饿"
    if state_snapshot.satiety >= SATIETY_FULL_THRESHOLD:
        return "吃撑了"
    if state_snapshot.activity_mode in {"休眠", "犯困"} or state_snapshot.energy <= 35.0:
        return "困意明显"
    return ""


def derive_reply_length_profile(
    frame: PerceptionFrame,
    cognition: CognitionSnapshot,
) -> str:
    """纯函数推导回复长度与语气倾向标签。"""
    if frame.is_public_channel:
        return "public_short"
    if (
        cognition.tone_cue_result is not None
        and cognition.tone_cue_result.length_and_energy_tendency
    ):
        return cognition.tone_cue_result.length_and_energy_tendency
    if cognition.is_question_mode:
        return "question_focused"
    if frame.is_private:
        return "private_natural"
    return "group_concise"


def _join_nonempty(*segments: str) -> str:
    return "\n".join(seg for seg in segments if seg)


def _is_section_header_line(line: str) -> bool:
    stripped = line.strip()
    return len(stripped) >= 2 and stripped.startswith("【") and stripped.endswith("】")


def _trim_single_line_tail(line: str, budget: int) -> str:
    if budget <= 0 or not line:
        return ""
    if len(line) <= budget:
        return line
    sentences = [part for part in _SENTENCE_BOUNDARY_RE.split(line) if part]
    if len(sentences) > 1:
        kept: list[str] = []
        total = 0
        for sentence in sentences:
            if total + len(sentence) <= budget:
                kept.append(sentence)
                total += len(sentence)
            else:
                break
        if kept:
            return "".join(kept).rstrip()
    return line[:budget].rstrip()


def _trim_from_tail_on_boundary(text: str, budget: int) -> str:
    """按行边界与句边界从尾部裁剪段落，避免留下孤立分组标题。"""
    if budget <= 0 or not text:
        return ""
    if len(text) <= budget:
        return text

    lines = text.split("\n")
    if len(lines) > 1:
        kept: list[str] = []
        total = 0
        for line in lines:
            sep = 1 if kept else 0
            if total + sep + len(line) <= budget:
                kept.append(line)
                total += sep + len(line)
            else:
                break

        was_truncated = len(kept) < len(lines)
        if was_truncated:
            while kept and _is_section_header_line(kept[-1]):
                kept.pop()

        if kept:
            return "\n".join(kept)

        if _is_section_header_line(lines[0]):
            if (
                len(lines) >= 2
                and len(lines[0]) + 1 < budget
                and not _is_section_header_line(lines[1])
            ):
                rem_budget = budget - len(lines[0]) - 1
                trimmed_first_item = _trim_single_line_tail(lines[1], rem_budget)
                if trimmed_first_item:
                    return f"{lines[0]}\n{trimmed_first_item}"
            return ""
        return _trim_single_line_tail(lines[0], budget)

    if _is_section_header_line(lines[0]):
        return ""
    return _trim_single_line_tail(lines[0], budget)


def _trim_single_line_older(line: str, budget: int) -> str:
    if budget <= 0 or not line:
        return ""
    if len(line) <= budget:
        return line
    sentences = [part for part in _SENTENCE_BOUNDARY_RE.split(line) if part]
    if len(sentences) > 1:
        kept_rev: list[str] = []
        total = 0
        for sentence in reversed(sentences):
            if total + len(sentence) <= budget:
                kept_rev.append(sentence)
                total += len(sentence)
            else:
                break
        if kept_rev:
            return "".join(reversed(kept_rev)).lstrip()
    return line[-budget:].lstrip()


def _trim_older_lines_on_boundary(text: str, budget: int) -> str:
    """按行边界与句边界优先丢弃较早事件/较早行，保留更新的尾部内容。"""
    if budget <= 0 or not text:
        return ""
    if len(text) <= budget:
        return text

    lines = text.split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""

    if len(lines) > 1:
        kept_rev: list[str] = []
        total = 0
        for line in reversed(lines):
            sep = 1 if kept_rev else 0
            if total + sep + len(line) <= budget:
                kept_rev.append(line)
                total += sep + len(line)
            else:
                break
        if any(line.strip() for line in kept_rev):
            return "\n".join(reversed(kept_rev))
        return _trim_single_line_older(lines[-1], budget)

    return _trim_single_line_older(lines[0], budget)


def _fit_priority_segments(segments: Sequence[str], max_chars: int) -> str:
    """在极紧预算下按优先级从高到低分配剩余字符上限，保证结果严格 <= max_chars。"""
    nonempty = [seg for seg in segments if seg]
    if not nonempty or max_chars <= 0:
        return ""
    kept: list[str] = []
    used = 0
    for seg in nonempty:
        sep = 1 if kept else 0
        rem = max_chars - used - sep
        if rem <= 0:
            break
        if len(seg) <= rem:
            kept.append(seg)
            used += sep + len(seg)
        else:
            trimmed = _trim_from_tail_on_boundary(seg, rem)
            if trimmed:
                kept.append(trimmed)
                used += sep + len(trimmed)
            break
    return "\n".join(kept)


def compose_dynamic_tail_cue(
    *,
    rendered_base_tail: str = "",
    anti_repeat_hint: str = "",
    lore_context: str = "",
    living_memory_tail: str = "",
    wake_hint: str = "",
    affect_cue: str = "",
    is_private: bool = False,
    is_owner_dm: bool = False,
    is_public_channel: bool = False,
    max_chars: int = MAX_DYNAMIC_TAIL_CHARS,
) -> str:
    """按 `flush_burst()` 精确字节序拼接唯一动态尾部（绝不修改 `fixed_system_prefix`）。

    拼接顺序严格锁定为：
    1. `rendered_base_tail`
    2. 一次性苏醒体感 `wake_hint`（仅非公域私聊 `is_private and not is_public_channel` 生效）
    3. 8 维情绪味道 `affect_cue`（仅主人私聊且非公域 `is_owner_dm and not is_public_channel` 生效，拼为 `[此刻心情波动] <affect_cue>`）
    4. `anti_repeat_hint`
    5. `lore_context`（公域置空）
    6. `living_memory_tail`（公域置空）
    跳过空串后以单个 `"\\n"` 连接，绝不追加 `inner_thought_hint`。

    当 `affect_cue == ""` 时，输出与 v0.7.4.1 保持字节级完全一致（完整保留 `wake_hint` 既有输出）；
    当总长度超过 `max_chars`（默认 `MAX_DYNAMIC_TAIL_CHARS = 2048`）时按低优先级顺序
    （`lore_context` -> `living_memory_tail` 尾部 -> `rendered_base_tail` 较早行/句 -> 极紧兜底裁剪）
    裁剪至 `<= max_chars` Unicode 字符。
    """
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
        raise ValueError("max_chars 必须为正整数")

    cleaned_wake = " ".join(str(wake_hint or "").split()).strip()
    eff_wake = (
        (cleaned_wake if cleaned_wake.startswith("[") else f"[苏醒体感] {cleaned_wake}")
        if (cleaned_wake and is_private and not is_public_channel)
        else ""
    )
    cleaned_affect = " ".join(str(affect_cue or "").split()).strip()
    eff_affect = (
        (
            cleaned_affect
            if cleaned_affect.startswith(AFFECT_CUE_PREFIX)
            else f"{AFFECT_CUE_PREFIX} {cleaned_affect}"
        )
        if (cleaned_affect and is_owner_dm and not is_public_channel)
        else ""
    )
    eff_base = rendered_base_tail
    eff_anti = anti_repeat_hint
    eff_lore = "" if is_public_channel else lore_context
    eff_living = "" if is_public_channel else living_memory_tail

    raw = _join_nonempty(eff_base, eff_wake, eff_affect, eff_anti, eff_lore, eff_living)
    if len(raw) <= max_chars:
        return raw

    # 1. 优先裁剪/丢弃最低优先级 lore_context
    if eff_lore:
        other_without_lore = _join_nonempty(eff_base, eff_wake, eff_affect, eff_anti, eff_living)
        lore_budget = max_chars - len(other_without_lore) - (1 if other_without_lore else 0)
        eff_lore = _trim_from_tail_on_boundary(eff_lore, lore_budget)
        candidate = _join_nonempty(eff_base, eff_wake, eff_affect, eff_anti, eff_lore, eff_living)
        if len(candidate) <= max_chars:
            return candidate

    # 2. 其次从尾部裁剪/丢弃 living_memory_tail
    if eff_living:
        other_without_living = _join_nonempty(eff_base, eff_wake, eff_affect, eff_anti)
        living_budget = max_chars - len(other_without_living) - (1 if other_without_living else 0)
        eff_living = _trim_from_tail_on_boundary(eff_living, living_budget)
        candidate = _join_nonempty(eff_base, eff_wake, eff_affect, eff_anti, eff_lore, eff_living)
        if len(candidate) <= max_chars:
            return candidate

    # 3. 最后裁剪 rendered_base_tail 中的较早行/较早句
    tail_reserved = _join_nonempty(eff_wake, eff_affect, eff_anti)
    base_budget = max_chars - len(tail_reserved) - (1 if tail_reserved else 0)
    if base_budget <= 0:
        eff_base = ""
        if eff_affect:
            # 极紧预算下共同保护 wake_hint、affect_cue 与 anti_repeat_hint 不越界
            return _fit_priority_segments((eff_wake, eff_affect, eff_anti), max_chars)
        if eff_wake and eff_anti:
            wake_budget = max_chars - len(eff_anti) - 1
            if wake_budget <= 0:
                eff_wake = ""
                eff_anti = _trim_from_tail_on_boundary(eff_anti, max_chars)
            else:
                eff_wake = _trim_from_tail_on_boundary(eff_wake, wake_budget)
        elif eff_wake:
            eff_wake = _trim_from_tail_on_boundary(eff_wake, max_chars)
        else:
            eff_anti = _trim_from_tail_on_boundary(eff_anti, max_chars)
    else:
        eff_base = _trim_older_lines_on_boundary(eff_base, base_budget)

    return _join_nonempty(eff_base, eff_wake, eff_affect, eff_anti, eff_lore, eff_living)


def _compose_effective_skill_guidance(
    skill_guidance: str,
    *,
    is_public_channel: bool,
) -> str:
    base = str(skill_guidance or "")
    if not is_public_channel:
        return base
    if PUBLIC_CHANNEL_GUIDANCE_HINT in base:
        return base
    return f"{base}\n{PUBLIC_CHANNEL_GUIDANCE_HINT}" if base else PUBLIC_CHANNEL_GUIDANCE_HINT


def plan_expression(
    frame: PerceptionFrame,
    cognition: CognitionSnapshot,
    *,
    slim_prompt: bool = False,
    rendered_base_tail: str = "",
    anti_repeat_hint: str = "",
    living_memory_tail: str = "",
    available_stickers: Sequence[str] = (),
    catchphrase_hint: str = "",
    reply_length_profile: str = "",
    affect_cue: str = "",
    inner_thought_hint: str | None = None,
    emotion_label: str = "",
    voice_style: str = "",
    avatar_motion: str = "",
    timing_hint: str = "",
    affect_bundle: AffectExpressionBundle | None = None,
    affect_length_guidance: str = "",
    affect_max_output_tokens: int | None = None,
    bubble_delay_scale: float | None = None,
    affect_disables_split: bool | None = None,
    sticker_bucket_bias: Sequence[tuple[str, float]] | None = None,
    base_thinking_level: str = "",
    enable_adaptive_thinking: bool = False,
    is_direct: bool | None = None,
    is_question_mode: bool | None = None,
) -> ExpressionPlan:
    """纯函数表达规划器：消费不可变 `PerceptionFrame` 与 `CognitionSnapshot`，输出 `ExpressionPlan`。"""
    is_public = frame.is_public_channel
    is_owner_dm = bool(frame.is_owner_dm and frame.is_private and not is_public)
    effective_is_direct = frame.is_direct if is_direct is None else bool(is_direct)
    effective_is_question_mode = (
        cognition.is_question_mode if is_question_mode is None else bool(is_question_mode)
    )

    # 合并显式参数与 AffectExpressionBundle（显式参数优先）
    raw_affect_cue = (
        affect_cue
        if str(affect_cue or "").strip()
        else (affect_bundle.affect_cue if affect_bundle is not None else "")
    )
    raw_length_guidance = (
        affect_length_guidance
        if str(affect_length_guidance or "").strip()
        else (affect_bundle.length_guidance if affect_bundle is not None else "")
    )
    raw_max_output_tokens = (
        affect_max_output_tokens
        if affect_max_output_tokens is not None
        else (affect_bundle.max_output_tokens if affect_bundle is not None else 0)
    )
    raw_delay_scale = (
        bubble_delay_scale
        if bubble_delay_scale is not None
        else (affect_bundle.bubble_delay_scale if affect_bundle is not None else 1.0)
    )
    raw_disables_split = (
        affect_disables_split
        if affect_disables_split is not None
        else (affect_bundle.affect_disables_split if affect_bundle is not None else False)
    )
    raw_sticker_bias: Sequence[tuple[str, float]] = (
        sticker_bucket_bias
        if sticker_bucket_bias is not None
        else (affect_bundle.sticker_bucket_bias if affect_bundle is not None else ())
    )

    # 第一道公域硬门禁：仅主人私聊且非公域允许保留情绪味道、弹性篇幅、拆泡与表情包偏置
    allow_private_affect = is_owner_dm and not is_public
    gated_affect_cue = str(raw_affect_cue or "").strip() if allow_private_affect else ""
    gated_inner_thought: str | None
    if allow_private_affect and inner_thought_hint is not None:
        cleaned_hint = str(inner_thought_hint).strip()
        gated_inner_thought = cleaned_hint or None
    else:
        gated_inner_thought = None

    if allow_private_affect:
        if isinstance(raw_max_output_tokens, bool):
            raise TypeError("affect_max_output_tokens 不能为布尔值")
        gated_length_guidance = str(raw_length_guidance or "").strip()
        gated_max_output_tokens = max(0, int(raw_max_output_tokens))
        gated_delay_scale = _clamp_bubble_delay_scale(raw_delay_scale)
        gated_disables_split = bool(raw_disables_split)
        gated_sticker_bias = _sanitize_sticker_bucket_bias(raw_sticker_bias)
    else:
        gated_length_guidance = ""
        gated_max_output_tokens = 0
        gated_delay_scale = 1.0
        gated_disables_split = False
        gated_sticker_bias = ()

    somatic_cue = derive_somatic_cue(cognition.state_snapshot, slim_prompt=slim_prompt)
    dynamic_tail_cue = compose_dynamic_tail_cue(
        rendered_base_tail=rendered_base_tail,
        anti_repeat_hint=anti_repeat_hint,
        lore_context=cognition.lore_context,
        living_memory_tail=living_memory_tail,
        wake_hint=cognition.wake_hint,
        affect_cue=gated_affect_cue,
        is_private=frame.is_private,
        is_owner_dm=is_owner_dm,
        is_public_channel=is_public,
    )

    if is_public or cognition.suppress_casual_extras or not frame.channel_profile.supports_stickers:
        effective_stickers: tuple[str, ...] = ()
    else:
        effective_stickers = tuple(str(s) for s in available_stickers if str(s))

    if is_public or cognition.suppress_casual_extras or effective_is_question_mode:
        effective_catchphrase = ""
    else:
        effective_catchphrase = str(catchphrase_hint or "")

    effective_skill_guidance = _compose_effective_skill_guidance(
        cognition.skill_guidance,
        is_public_channel=is_public,
    )
    resolved_length_profile = reply_length_profile or derive_reply_length_profile(frame, cognition)
    effective_allow_pass = bool(
        cognition.allow_pass
        and not frame.is_private
        and not effective_is_direct
        and not cognition.suppress_casual_extras
    )

    resolved_thinking_level = resolve_adaptive_thinking_level(
        base_level=base_thinking_level,
        enable_adaptive_thinking=enable_adaptive_thinking,
        is_public_channel=is_public,
        is_owner_dm=is_owner_dm,
        is_direct=effective_is_direct,
        is_question_mode=effective_is_question_mode,
        affect_cue=gated_affect_cue,
    )

    return ExpressionPlan(
        dynamic_tail_cue=dynamic_tail_cue,
        somatic_cue=somatic_cue,
        reply_length_profile=resolved_length_profile,
        is_question_mode=effective_is_question_mode,
        allow_pass=effective_allow_pass,
        available_stickers=effective_stickers,
        catchphrase_hint=effective_catchphrase,
        effective_skill_guidance=effective_skill_guidance,
        affect_cue=gated_affect_cue,
        inner_thought_hint=gated_inner_thought,
        emotion_label=str(emotion_label or ""),
        voice_style=str(voice_style or ""),
        avatar_motion=str(avatar_motion or ""),
        timing_hint=str(timing_hint or ""),
        is_owner_dm=is_owner_dm,
        is_public_channel=is_public,
        thinking_level=resolved_thinking_level,
        affect_length_guidance=gated_length_guidance,
        affect_max_output_tokens=gated_max_output_tokens,
        bubble_delay_scale=gated_delay_scale,
        affect_disables_split=gated_disables_split,
        sticker_bucket_bias=gated_sticker_bias,
    )


@dataclass(frozen=True)
class ExpressionPlanner:
    """无状态纯函数表达规划器（不持有任何可变服务、数据库、仓储或 LLM 引用）。"""

    def plan(
        self,
        frame: PerceptionFrame,
        cognition: CognitionSnapshot,
        *,
        slim_prompt: bool = False,
        rendered_base_tail: str = "",
        anti_repeat_hint: str = "",
        living_memory_tail: str = "",
        available_stickers: Sequence[str] = (),
        catchphrase_hint: str = "",
        reply_length_profile: str = "",
        affect_cue: str = "",
        inner_thought_hint: str | None = None,
        emotion_label: str = "",
        voice_style: str = "",
        avatar_motion: str = "",
        timing_hint: str = "",
        affect_bundle: AffectExpressionBundle | None = None,
        affect_length_guidance: str = "",
        affect_max_output_tokens: int | None = None,
        bubble_delay_scale: float | None = None,
        affect_disables_split: bool | None = None,
        sticker_bucket_bias: Sequence[tuple[str, float]] | None = None,
        base_thinking_level: str = "",
        enable_adaptive_thinking: bool = False,
        is_direct: bool | None = None,
        is_question_mode: bool | None = None,
    ) -> ExpressionPlan:
        return plan_expression(
            frame,
            cognition,
            slim_prompt=slim_prompt,
            rendered_base_tail=rendered_base_tail,
            anti_repeat_hint=anti_repeat_hint,
            living_memory_tail=living_memory_tail,
            available_stickers=available_stickers,
            catchphrase_hint=catchphrase_hint,
            reply_length_profile=reply_length_profile,
            affect_cue=affect_cue,
            inner_thought_hint=inner_thought_hint,
            emotion_label=emotion_label,
            voice_style=voice_style,
            avatar_motion=avatar_motion,
            timing_hint=timing_hint,
            affect_bundle=affect_bundle,
            affect_length_guidance=affect_length_guidance,
            affect_max_output_tokens=affect_max_output_tokens,
            bubble_delay_scale=bubble_delay_scale,
            affect_disables_split=affect_disables_split,
            sticker_bucket_bias=sticker_bucket_bias,
            base_thinking_level=base_thinking_level,
            enable_adaptive_thinking=enable_adaptive_thinking,
            is_direct=is_direct,
            is_question_mode=is_question_mode,
        )
