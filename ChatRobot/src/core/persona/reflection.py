"""MUAI Phase 3：夜间反思、慢语义校准与独立周度漂移检查。

设计约束：
- 仅读取脱敏后的当日时间线与摘要，不触碰 `OwnerMemoryService` 私密原话；
- 当日零事件零摘要时 0 Token 直接跳过；
- 支持休眠窗口触发与重启/长离线惰性补跑（防同日重复）；
- 严禁修改已封存的 `id_snapshot.md`。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from core.memory.interest_store import InterestRepository
from core.memory.timeline_store import TimelineRepository
from core.persona.instance_manager import PresetData
from core.persona.state import StateEngine

logger = logging.getLogger(__name__)

VALID_MOOD_SHIFTS: frozenset[int] = frozenset({-2, -1, 0, 1, 2})
VALID_DRIFT_TAGS: frozenset[str] = frozenset(
    {"none", "over_flattering", "caricature", "too_formal", "other"}
)

# 原生 Structured Outputs Schema（对应 MUAI_PLAN.md Phase 3）
REFLECTION_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "owner_signal": {"type": "STRING", "nullable": True},
        "tomorrow_mood_shift": {"type": "INTEGER", "minimum": -2, "maximum": 2},
        "diary": {"type": "STRING"},
        "tomorrow_hook": {"type": "STRING", "nullable": True},
    },
    "required": ["tomorrow_mood_shift", "diary"],
}

DRIFT_CHECK_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "has_drift": {"type": "BOOLEAN"},
        "drift_tag": {
            "type": "STRING",
            "enum": ["none", "over_flattering", "caricature", "too_formal", "other"],
        },
        "drift_note": {"type": "STRING", "nullable": True},
    },
    "required": ["has_drift", "drift_tag"],
}

StructuredCaller = Callable[[str, dict[str, Any]], Awaitable[Any]]


@dataclass(frozen=True)
class ReflectionResult:
    owner_signal: str | None
    tomorrow_mood_shift: int
    diary: str
    tomorrow_hook: str | None
    timeline_event_id: int


@dataclass(frozen=True)
class DriftCheckResult:
    has_drift: bool
    drift_tag: str
    drift_note: str | None
    timeline_event_id: int | None = None


def should_run_reflection(
    last_run_ts: int,
    now_ts: int,
    *,
    trigger_hour: int = 3,
) -> bool:
    """判断是否应执行夜间反思或惰性补跑（同自然日防重复）。"""
    now_dt = datetime.fromtimestamp(now_ts)
    if last_run_ts <= 0:
        return now_dt.hour >= trigger_hour

    if now_ts <= last_run_ts:
        return False

    last_dt = datetime.fromtimestamp(last_run_ts)
    # 同一本地自然日已运行过，绝不重复写入同日日记
    if last_dt.date() == now_dt.date():
        return False

    # 跨天且已过今日触发点，或距上次运行超过 24 小时（长离线惰性补跑）
    if (now_ts - last_run_ts) >= 86400:
        return True
    return now_dt.hour >= trigger_hour


def should_run_drift_check(
    last_run_ts: int,
    now_ts: int,
    *,
    interval_days: int = 7,
) -> bool:
    """判断是否应执行独立的低频周度漂移检查。"""
    if last_run_ts <= 0:
        return True
    return (now_ts - last_run_ts) >= max(1, int(interval_days)) * 86400


class ReflectionService:
    """负责夜间反思、慢语义校准与独立周度风格漂移检查。"""

    def __init__(
        self,
        *,
        state_engine: StateEngine,
        timeline: TimelineRepository,
        interests: InterestRepository,
        preset: PresetData,
        reflection_prompt_path: Path | str,
        drift_prompt_path: Path | str,
        llm_caller: StructuredCaller | None = None,
        error_cooldown_seconds: int = 300,
    ) -> None:
        self.state_engine = state_engine
        self.timeline = timeline
        self.interests = interests
        self.preset = preset
        self.reflection_prompt_path = Path(reflection_prompt_path)
        self.drift_prompt_path = Path(drift_prompt_path)
        self._llm_caller = llm_caller
        self._error_cooldown_seconds = max(0, int(error_cooldown_seconds))
        self._last_error_ts: int = 0

    def _innate_traits_summary(self) -> str:
        knobs = self.preset.knobs
        habits_preview = (self.preset.habits_section or "").strip()[:300]
        return (
            f"日记口吻：{knobs.diary_tone}｜精炼度：{knobs.reply_conciseness:.2f}｜"
            f"情绪基线：{knobs.mood_baseline:.0f}\n{habits_preview}"
        )

    def _interests_and_state_summary(self) -> str:
        st = self.state_engine.get_state()
        top_interests = self.interests.list_interests(limit=8, min_score=40.0)
        int_text = (
            "、".join(f"{i.topic}({i.score:.0f})" for i in top_interests)
            if top_interests
            else "暂无明显高分兴趣"
        )
        return (
            f"情绪水位：{st.mood:.0f}，精力：{st.energy:.0f}，社交电量：{st.social_battery:.0f}，"
            f"模式：{st.activity_mode}｜近期关注：{int_text}"
        )

    def render_reflection_prompt(self, today_records: str) -> str:
        tpl = self.reflection_prompt_path.read_text(encoding="utf-8")
        return (
            tpl.replace("{{persona_name}}", self.preset.display_name)
            .replace("{{innate_traits_summary}}", self._innate_traits_summary())
            .replace("{{today_timeline_and_summaries}}", today_records)
            .replace("{{interests_and_state}}", self._interests_and_state_summary())
            .strip()
        )

    def render_drift_prompt(self, diaries_text: str) -> str:
        tpl = self.drift_prompt_path.read_text(encoding="utf-8")
        return (
            tpl.replace("{{persona_name}}", self.preset.display_name)
            .replace("{{innate_traits_summary}}", self._innate_traits_summary())
            .replace("{{last_7_days_diaries}}", diaries_text)
            .strip()
        )

    async def run_daily_reflection(
        self,
        *,
        now_ts: int | None = None,
        today_summaries: Sequence[str] = (),
        trigger_hour: int = 3,
        force: bool = False,
    ) -> ReflectionResult | None:
        """执行每日夜间反思（零事件当日 0 次 LLM 调用；离线 30 小时仅补跑一次）。"""
        ts = int(now_ts if now_ts is not None else time.time())
        st = self.state_engine.get_state()

        if not force and not should_run_reflection(
            st.last_reflection_ts, ts, trigger_hour=trigger_hour
        ):
            return None

        window_start = (
            max(st.last_reflection_ts, ts - 86400) if st.last_reflection_ts > 0 else ts - 86400
        )
        day_events = [
            ev
            for ev in self.timeline.get_events_between(window_start, ts, limit=50)
            if ev.event_type not in {"daily_diary", "drift_note"}
        ]
        clean_summaries = [s.strip() for s in today_summaries if (s or "").strip()]

        # 当日无新事件且无新对话摘要：0 Token 跳过
        if not day_events and not clean_summaries:
            self.state_engine.mark_reflection_completed(ts)
            return None

        if self._llm_caller is None:
            return None
        if self._last_error_ts > 0 and (ts - self._last_error_ts) < self._error_cooldown_seconds:
            return None

        record_lines: list[str] = []
        source_refs: list[str] = []
        for ev in day_events:
            record_lines.append(f"- [{ev.event_type}] {ev.first_person_summary}")
            source_refs.append(f"tl:{ev.id}")
        for idx, summary in enumerate(clean_summaries, start=1):
            record_lines.append(f"- [summary_{idx}] {summary[:160]}")

        prompt = self.render_reflection_prompt("\n".join(record_lines))
        try:
            raw = await self._llm_caller(prompt, REFLECTION_SCHEMA)
        except Exception as exc:
            self._last_error_ts = ts
            logger.warning("夜间反思调用异常，已静默降级且不标记当日完成: %s", exc)
            return None
        if not isinstance(raw, dict):
            self._last_error_ts = ts
            return None

        raw_shift = raw.get("tomorrow_mood_shift", 0)
        if (
            isinstance(raw_shift, bool)
            or not isinstance(raw_shift, int)
            or raw_shift not in VALID_MOOD_SHIFTS
        ):
            shift = 0
        else:
            shift = raw_shift

        raw_signal = raw.get("owner_signal")
        owner_signal = (
            str(raw_signal).strip()[:120]
            if isinstance(raw_signal, str) and raw_signal.strip()
            else None
        )

        diary = str(raw.get("diary") or "").strip()[:280]
        if not diary:
            return None

        raw_hook = raw.get("tomorrow_hook")
        tomorrow_hook = (
            str(raw_hook).strip()[:60] if isinstance(raw_hook, str) and raw_hook.strip() else None
        )

        # 慢语义校准写回 state.py（含限幅 tomorrow_mood_bias 与次日 P6 低落线索）
        self.state_engine.apply_reflection_calibration(
            tomorrow_mood_shift=shift,
            owner_signal_note=owner_signal,
            now_ts=ts,
        )

        # 溯源落库至 self_timeline（event_type="daily_diary"）
        diary_text = f"{diary}（明天顺便留意：{tomorrow_hook}）" if tomorrow_hook else diary
        ev_id = self.timeline.add_event(
            event_type="daily_diary",
            first_person_summary=diary_text,
            sanitized_source_platform="internal",
            source_ref_id=",".join(source_refs[:12]),
            mood_tag=f"shift:{shift:+d}",
            timestamp=ts,
        )
        return ReflectionResult(
            owner_signal=owner_signal,
            tomorrow_mood_shift=shift,
            diary=diary,
            tomorrow_hook=tomorrow_hook,
            timeline_event_id=ev_id,
        )

    async def run_weekly_drift_check(
        self,
        *,
        now_ts: int | None = None,
        interval_days: int = 7,
        force: bool = False,
    ) -> DriftCheckResult | None:
        """执行独立的低频周度漂移检查（仅供记录查看，严禁修改 `id_snapshot.md`）。"""
        ts = int(now_ts if now_ts is not None else time.time())
        st = self.state_engine.get_state()

        if not force and not should_run_drift_check(
            st.last_drift_check_ts, ts, interval_days=interval_days
        ):
            return None

        diaries = self.timeline.get_events_between(
            ts - 7 * 86400,
            ts,
            event_types=("daily_diary",),
            limit=14,
        )
        if not diaries or self._llm_caller is None:
            self.state_engine.mark_drift_check_completed(ts)
            return None
        if self._last_error_ts > 0 and (ts - self._last_error_ts) < self._error_cooldown_seconds:
            return None

        diaries_text = "\n".join(f"- {d.first_person_summary}" for d in diaries)
        prompt = self.render_drift_prompt(diaries_text)
        try:
            raw = await self._llm_caller(prompt, DRIFT_CHECK_SCHEMA)
        except Exception as exc:
            self._last_error_ts = ts
            logger.warning("周度漂移检查调用异常，已静默降级且不标记完成: %s", exc)
            return None
        if (
            not isinstance(raw, dict)
            or "has_drift" not in raw
            or "drift_tag" not in raw
            or not isinstance(raw["has_drift"], bool)
            or not isinstance(raw["drift_tag"], str)
            or (
                "drift_note" in raw
                and raw["drift_note"] is not None
                and not isinstance(raw["drift_note"], str)
            )
        ):
            self._last_error_ts = ts
            logger.warning("周度漂移检查返回缺字段或字段类型错误，已静默降级且不标记完成")
            return None

        has_drift = raw["has_drift"]
        drift_tag = raw["drift_tag"].strip()
        if drift_tag not in VALID_DRIFT_TAGS:
            drift_tag = "none"
        raw_note = raw.get("drift_note")
        drift_note = (
            str(raw_note).strip()[:120] if isinstance(raw_note, str) and raw_note.strip() else None
        )

        ev_id: int | None = None
        if has_drift and drift_tag != "none" and drift_note:
            ev_id = self.timeline.add_event(
                event_type="drift_note",
                first_person_summary=f"[{drift_tag}] {drift_note}",
                sanitized_source_platform="internal",
                source_ref_id=",".join(f"tl:{d.id}" for d in diaries[-7:]),
                mood_tag=drift_tag,
                timestamp=ts,
            )

        self.state_engine.mark_drift_check_completed(ts)

        return DriftCheckResult(
            has_drift=has_drift and drift_tag != "none",
            drift_tag=drift_tag if has_drift else "none",
            drift_note=drift_note if has_drift else None,
            timeline_event_id=ev_id,
        )
