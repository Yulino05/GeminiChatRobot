"""MUAI P1–P7 张力短句模板池、合成策略与动静分离对话模板渲染器。

设计约束：
- 单条态势短句严格控制在 `MAX_TONE_CUE_CHARS`（45 字）内，不含数字分值或跨会话诱因；
- 公开只读渠道仅允许输出 `PUBLIC_ALLOWED_CUE_LEVELS`（`P3 / P5 / P7`）中性池，
  并物理剔除所有非公开来源时间线事件；
- 固定前缀与动态尾部严格分离，保障固定前缀跨轮字节级一致以命中前缀缓存。
"""

from __future__ import annotations

import random
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from core.memory.models import TimelineEvent
from core.persona.instance_manager import PresetData

# 单条态势短句最大字符数红线
MAX_TONE_CUE_CHARS: int = 45
# 公开只读渠道允许输出的张力档位白名单
PUBLIC_ALLOWED_CUE_LEVELS: frozenset[str] = frozenset({"P3", "P5", "P7"})

# 默认中性 P1–P7 模板池（未配置 preset.cue_overrides 或公开渠道时使用）
DEFAULT_CUE_POOL: dict[str, tuple[str, ...]] = {
    "P1": (
        "眼皮快合上了，实在提不起精神，勉强应一声准备去歇着",
        "犯困犯得厉害，话到嘴边懒得展开，简短回完收尾",
    ),
    "P2": (
        "有点倦了本来懒得搭理人，但对着熟人还是愿意接两句",
        "社交电量不大够，外面懒得凑热闹，这边就松弛搭个腔",
    ),
    "P3": (
        "对这事其实挺来劲，但眼下对面兴致一般，收住半句别硬聊",
        "心里攒了点吐槽欲，怕说多了显得吵，挑最实在的一句抛出来",
    ),
    "P4": (
        "原本兴致不太高，被这话稍微带松了一点，但还没到全嗨起来",
        "心里有点沉，不想扫兴就顺着接一点，语气别刻意装开心",
    ),
    "P5": (
        "对这个点挺好奇，但没完全被说服，随口提个不同角度别较真",
        "觉得挺有意思，又有点想小声唱反调，轻点吐槽就行",
    ),
    "P6": (
        "对面话少得有点静，像压着点事，先轻声接住、别连环追问",
        "感觉气氛偏低，不硬讲大道理也不强行哄，稳稳陪一句就好",
    ),
    "P7": (
        "正常状态，顺着语境随口接",
        "挺闲适的，想到哪聊到哪",
    ),
}

DEFAULT_P7_LOW_SOCIAL_GROUP_CUE: str = "没太大说话欲，简短应个声或丢个短词"

# 极端饱食度体感短句池（严格 <= 40 字，无具体数值、无跨群诱因泄漏）
SATIETY_HUNGRY_CUES: tuple[str, ...] = (
    "肚子饿得咕咕叫，说话有点没力气，顺嘴带点想吃东西的念头",
    "饿扁了有点蔫，正常接话但字里行间透出点嘴馋和想觅食",
)
SATIETY_STUFFED_CUES: tuple[str, ...] = (
    "刚吃得太饱有点撑，懒洋洋窝着回话，语气松软带点满足感",
    "吃撑了动弹不得，慢吞吞随口接一句，不想再提吃的了",
)

DEFAULT_TENDENCY_MAP: dict[str, str] = {
    "P1": "半句到 1 句，带一点倦意",
    "P2": "1 句偏短，语气软些但不装满血",
    "P3": "1 句，克制、留半截话头",
    "P4": "1 句，平实微暖",
    "P5": "1–2 句，带一点个人偏向",
    "P6": "1 句，稳、不反问",
    "P7": "1–2 句自然口语",
}


@dataclass(frozen=True)
class StateSlots:
    """本地 0 Token 四槽位归并结果。"""

    impulse: str      # high | mid | low
    drain: str        # energy_low | social_low | mood_low | none
    relation: str     # owner_dm | group_normal | public_readonly
    reciprocity: str  # warm | cool_short | quiet_heavy | normal


@dataclass(frozen=True)
class ToneCueResult:
    """P1–P7 张力短句合成结果。"""

    level: str
    cue_id: str
    synthesized_tone_cue: str
    length_and_energy_tendency: str
    slots: StateSlots


def select_cue_level(
    slots: StateSlots,
    *,
    local_hour: int,
    interest_hit_score: float,
    mild_dissent_level: float,
) -> str:
    """按 P1→P7 优先级选择当前张力档位（公开只读渠道仅限 P3 / P5 / P7）。"""
    is_late_night = local_hour >= 23 or local_hour < 5

    if slots.relation == "public_readonly":
        if slots.impulse == "high" and (
            slots.drain == "social_low" or slots.reciprocity == "cool_short" or is_late_night
        ):
            return "P3"
        if interest_hit_score >= 60.0 and mild_dissent_level >= 0.35:
            return "P5"
        return "P7"

    if slots.drain == "energy_low":
        return "P1"
    if slots.drain == "social_low" and slots.relation == "owner_dm":
        return "P2"
    if slots.impulse == "high" and (
        slots.drain == "social_low" or slots.reciprocity == "cool_short" or is_late_night
    ):
        return "P3"
    if slots.drain == "mood_low" and slots.reciprocity == "warm":
        return "P4"
    if interest_hit_score >= 60.0 and mild_dissent_level >= 0.35:
        return "P5"
    if slots.reciprocity == "quiet_heavy":
        return "P6"
    return "P7"


def resolve_cue_candidates(
    level: str,
    slots: StateSlots,
    *,
    cue_overrides: dict[str, tuple[str, ...]] | None = None,
) -> list[tuple[str, str]]:
    """按档位与关系槽位解析候选短句列表（公开渠道强制使用中性默认池）。"""
    if slots.relation == "public_readonly":
        raw_pool = DEFAULT_CUE_POOL.get(level, DEFAULT_CUE_POOL["P7"])
        return [(f"{level}_pub_v{i + 1}", text[:MAX_TONE_CUE_CHARS]) for i, text in enumerate(raw_pool)]

    override = (cue_overrides or {}).get(level)
    raw_pool = override if override else DEFAULT_CUE_POOL.get(level, DEFAULT_CUE_POOL["P7"])
    candidates = [(f"{level}_v{i + 1}", text[:MAX_TONE_CUE_CHARS]) for i, text in enumerate(raw_pool)]

    # 低电量群聊偶发漏过 P7 时追加简短变体
    if level == "P7" and slots.relation == "group_normal" and slots.drain == "social_low":
        candidates.append(("P7_low_social_v1", DEFAULT_P7_LOW_SOCIAL_GROUP_CUE))
    return candidates


def pick_tone_cue(
    *,
    level: str,
    slots: StateSlots,
    candidates: list[tuple[str, str]],
    last_cue_id: str,
    rng: random.Random,
) -> ToneCueResult:
    """执行 last_cue_id 去重并抽取单条 40 字内态势短句。"""
    pool = [item for item in candidates if item[0] != last_cue_id] or candidates
    cue_id, cue_text = rng.choice(pool)
    cue_text = cue_text[:MAX_TONE_CUE_CHARS]
    tendency = DEFAULT_TENDENCY_MAP.get(level, DEFAULT_TENDENCY_MAP["P7"])
    return ToneCueResult(
        level=level,
        cue_id=cue_id,
        synthesized_tone_cue=cue_text,
        length_and_energy_tendency=tendency,
        slots=slots,
    )


class DialogueCueRenderer:
    """加载 `prompts/dialogue_cue_template.md` 并渲染动静分离的固定前缀与动态尾部。"""

    FIXED_MARKER: str = "<!-- FIXED_PREFIX_SYSTEM_INSTRUCTION -->"
    DYNAMIC_MARKER: str = "<!-- DYNAMIC_TAIL_NEAR_LATEST_USER_MSG -->"

    def __init__(self, template_path: Path | str) -> None:
        self.template_path = Path(template_path)

    def _load_sections(self) -> tuple[str, str]:
        raw = self.template_path.read_text(encoding="utf-8").replace("\r\n", "\n")
        if self.FIXED_MARKER not in raw or self.DYNAMIC_MARKER not in raw:
            raise ValueError(f"对话模板缺少固定前缀或动态尾部标记: {self.template_path}")
        _, rest = raw.split(self.FIXED_MARKER, 1)
        fixed_tpl, dynamic_tpl = rest.split(self.DYNAMIC_MARKER, 1)
        return fixed_tpl.strip(), dynamic_tpl.strip()

    def render_fixed_prefix(self, preset: PresetData) -> str:
        """渲染固定前缀（`system_instruction`）：跨轮字节级一致，不含时间/水位/时间线。"""
        fixed_tpl, _ = self._load_sections()
        habits = preset.habits_section.strip() or "- 自然简短地像熟人打字聊天。"
        contrast = preset.contrast_pairs_section.strip() or "- 保持自然口语，不端着。"
        return (
            fixed_tpl.replace("{{persona_name}}", preset.display_name)
            .replace("{{innate_traits_concrete_habits}}", habits)
            .replace("{{few_shot_contrast_pairs}}", contrast)
            .strip()
        )

    def render_dynamic_tail(
        self,
        cue: ToneCueResult,
        recent_events: Sequence[TimelineEvent] = (),
        *,
        is_public_channel: bool = False,
        slim: bool = False,
        somatic_cue: str = "",
        include_recent_memory: bool = True,
    ) -> str:
        """渲染紧贴最新一条消息前的动态尾部（公开渠道物理剔除私密/非公开事件）。"""
        _, dynamic_tpl = self._load_sections()
        safe_events: list[str] = []
        for ev in recent_events:
            if is_public_channel and ev.sanitized_source_platform != "public":
                continue
            summary = (ev.first_person_summary or "").strip()
            if summary:
                safe_events.append(_complete_sentence(summary))
            if len(safe_events) >= 2:
                break

        if slim:
            lines: list[str] = []
            if (somatic_cue or "").strip():
                lines.append(f"[此刻体感] {somatic_cue.strip()}")
            if safe_events:
                lines.append("[顺嘴可提的近期记忆] " + "；".join(safe_events))
            return "\n".join(lines).strip()

        events_text = "；".join(safe_events) if safe_events else "无"
        if not include_recent_memory:
            dynamic_tpl = re.sub(r"(?m)^\[顺嘴可提的近期记忆\].*\n?", "", dynamic_tpl)
        return (
            dynamic_tpl.replace("{{synthesized_tone_cue}}", cue.synthesized_tone_cue)
            .replace("{{length_and_energy_tendency}}", cue.length_and_energy_tendency)
            .replace("{{optional_1_or_2_short_events_or_none}}", events_text)
            .strip()
        )


def _complete_sentence(summary: str, *, max_chars: int = 120) -> str:
    """优先按完整句边界取摘要，避免尾部出现半截残句。"""
    clean = (summary or "").strip()
    if len(clean) <= max_chars:
        return clean
    sentence_endings = "。！？!?；;"
    before = [idx + 1 for idx, char in enumerate(clean[:max_chars]) if char in sentence_endings]
    if before:
        return clean[: before[-1]].strip()
    after_limit = min(len(clean), max_chars * 2)
    after = [idx + 1 for idx, char in enumerate(clean[max_chars:after_limit], start=max_chars) if char in sentence_endings]
    if after:
        return clean[: after[0]].strip()
    # 时间线字段本身有长度上限。没有句号时保留完整摘要，不制造新的残句。
    return clean
