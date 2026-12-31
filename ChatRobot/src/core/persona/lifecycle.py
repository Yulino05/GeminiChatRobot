"""MUAI Phase 4：主动日常分享、防打扰退避、格式适配与惰性补算调度。

核心硬门禁（主动分享路径对 `owner_dm` 一律不放宽）：
1. 适配器必须声明 `supports_proactive=True` 且 `is_public_channel=False`；
2. 若 `proactive_window_hours` 非空，距上次聊天超时即拦截；
3. 休眠时段、低 `energy`、低 `social_battery` 一律拦截（含 `owner_dm`）；
4. 候选未分享素材池为空时 0 Token 直接退出；
5. 代码层二次复核：仅 `hook_quality == "strong"` 且 `should_send is True` 且文案非空才发送。
"""

from __future__ import annotations

import logging
import random
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from core.identifiers import SessionId, extract_raw_id, normalize_external_message_id
from core.memory.models import TimelineEvent
from core.memory.runtime_state_store import (
    OutboundIntent,
    OutboundIntentStatus,
    RuntimeStateRepository,
)
from core.memory.scheduler_state_store import SchedulerStateRepository
from core.memory.timeline_store import TimelineRepository
from core.persona.instance_manager import PresetData
from core.persona.state import StateEngine
from core.persona.state_math import PhysicalSignal, is_in_sleep_hours
from core.protocol import AdapterCapabilities, ChannelAdapter
from core.runtime_context import PROACTIVE_SCHEDULER_STATE_KEY, coerce_non_negative_int
from platform_constants import QQ_PLATFORM_NAME

logger = logging.getLogger(__name__)

# 原生 Structured Outputs Schema（对应 MUAI_PLAN.md Phase 4）
PROACTIVE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "hook_quality": {"type": "STRING", "enum": ["strong", "weak", "none"]},
        "should_send": {"type": "BOOLEAN"},
        "message": {"type": "STRING", "nullable": True},
        "material_id": {"type": "STRING", "nullable": True},
        "timeline_note": {"type": "STRING", "nullable": True},
    },
    "required": ["hook_quality", "should_send"],
}

StructuredCaller = Callable[[str, dict[str, Any]], Awaitable[Any]]

_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*|__([^_]+)__")
_MD_ITALIC_RE = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")
_MD_CODE_RE = re.compile(r"`([^`]+)`")
_MD_HEADING_RE = re.compile(r"(?m)^\s*#{1,6}\s+")
_BVID_EXTRACT_RE = re.compile(r"(?<![0-9A-Za-z])(BV[0-9A-Za-z]{10})(?![0-9A-Za-z])")


def strip_markdown(text: str) -> str:
    """在 `supports_markdown=False` 的平台上发送前剥离常见 Markdown 标记。"""
    out = _MD_LINK_RE.sub(r"\1", text or "")
    out = _MD_BOLD_RE.sub(lambda m: m.group(1) or m.group(2) or "", out)
    out = _MD_ITALIC_RE.sub(r"\1", out)
    out = _MD_CODE_RE.sub(r"\1", out)
    out = _MD_HEADING_RE.sub("", out)
    return out.strip()


@dataclass(frozen=True)
class ProactiveDecision:
    sent: bool
    blocked_reason: str = ""
    hook_quality: str = "none"
    message: str | None = None
    material_id: str | None = None
    llm_called: bool = False


class LifecycleScheduler:
    """主动分享心跳调度器：防打扰退避、硬门禁、素材去重与离线惰性单次补算。"""

    SHAREABLE_EVENT_TYPES: tuple[str, ...] = (
        "chat_highlight",
        "watched_video",
        "daily_diary",
        "hunger_nudge",
    )
    HUNGER_PROACTIVE_THRESHOLD: float = 25.0
    PROACTIVE_INTENT_PREFIX: str = "proactive:mat:"

    def __init__(
        self,
        *,
        state_engine: StateEngine,
        timeline: TimelineRepository,
        preset: PresetData,
        prompt_path: Path | str,
        llm_caller: StructuredCaller | None = None,
        rng: random.Random | None = None,
        error_cooldown_seconds: int = 300,
        enable_satiety: bool = True,
        runtime_state_repo: RuntimeStateRepository | None = None,
        scheduler_state_repo: SchedulerStateRepository | None = None,
    ) -> None:
        self.state_engine = state_engine
        self.timeline = timeline
        self.preset = preset
        self.prompt_path = Path(prompt_path)
        self._llm_caller = llm_caller
        self._rng = rng or random.Random()
        self._error_cooldown_seconds = max(0, int(error_cooldown_seconds))
        self._last_error_ts: int = 0
        self._error_until_ts: int = 0
        self.enable_satiety: bool = bool(enable_satiety)
        self._runtime_state_repo = runtime_state_repo
        self._scheduler_state_repo = scheduler_state_repo
        if self._runtime_state_repo is not None:
            self.recover_pending_intents()
        if self._scheduler_state_repo is not None:
            self._restore_proactive_error_state()

    @property
    def error_until_ts(self) -> int:
        """当前主动分享错误退避截止时间（Unix 墙钟秒，0 表示无退避）。"""
        return self._error_until_ts

    def _restore_proactive_error_state(self) -> None:
        repo = self._scheduler_state_repo
        if repo is None:
            return
        try:
            payload = repo.get_payload(PROACTIVE_SCHEDULER_STATE_KEY)
            if not isinstance(payload, Mapping):
                return
            restored_until = coerce_non_negative_int(payload.get("proactive_error_until_ts", 0))
            self._error_until_ts = restored_until
            if restored_until > 0 and self._error_cooldown_seconds > 0:
                self._last_error_ts = max(0, restored_until - self._error_cooldown_seconds)
        except Exception as exc:
            logger.warning(
                "主动分享启动恢复错误退避失败（已静默降级）: %s",
                exc,
            )

    def _persist_proactive_error_state(self, *, now_ts: int) -> None:
        repo = self._scheduler_state_repo
        if repo is None:
            return
        ts = coerce_non_negative_int(now_ts)
        try:
            existing_last_run = 0
            existing = repo.get_payload(PROACTIVE_SCHEDULER_STATE_KEY)
            if isinstance(existing, Mapping):
                existing_last_run = coerce_non_negative_int(
                    existing.get("proactive_schedule_last_run_ts", 0)
                )
            repo.save_state(
                PROACTIVE_SCHEDULER_STATE_KEY,
                {
                    "proactive_schedule_last_run_ts": existing_last_run,
                    "proactive_error_until_ts": coerce_non_negative_int(self._error_until_ts),
                },
                now_ts=ts,
            )
        except Exception as exc:
            logger.warning(
                "主动分享持久化错误退避失败（已静默降级）: %s",
                exc,
            )

    @classmethod
    def _material_intent_prefix(cls, material_id: int) -> str:
        return f"{cls.PROACTIVE_INTENT_PREFIX}{material_id}:try:"

    @classmethod
    def _material_intent_key(cls, material_id: int, attempt: int) -> str:
        return f"{cls.PROACTIVE_INTENT_PREFIX}{material_id}:try:{attempt}"

    def recover_pending_intents(self, now_ts: int | None = None) -> list[OutboundIntent]:
        """重启恢复：仅将本调度器遗留的 `proactive:mat:*` pending 意图转为 aborted，不触碰其他平台记录。"""
        repo = self._runtime_state_repo
        if repo is None:
            return []
        pending = repo.list_outbound_intents(
            status=OutboundIntentStatus.PENDING,
            limit=500,
        )
        aborted: list[OutboundIntent] = []
        for item in pending:
            if not item.intent_key.startswith(self.PROACTIVE_INTENT_PREFIX):
                continue
            aborted.append(
                repo.mark_outbound_aborted(
                    item.intent_key,
                    error_category="crash_uncertain",
                    now_ts=now_ts,
                )
            )
        if aborted:
            logger.warning(
                "主动分享重启恢复：已将 %d 条未收尾的 pending 出站意图标记为 aborted 以防重发",
                len(aborted),
            )
        return aborted

    def _blocked_material_ids(self, target_session_id: SessionId | None) -> set[int]:
        repo = self._runtime_state_repo
        if repo is None or not target_session_id:
            return set()
        blocked_statuses = {
            OutboundIntentStatus.PENDING,
            OutboundIntentStatus.SENT,
            OutboundIntentStatus.ABORTED,
        }
        blocked: set[int] = set()
        for item in repo.list_outbound_intents(session_id=target_session_id, limit=500):
            if item.status not in blocked_statuses:
                continue
            if not item.intent_key.startswith(self.PROACTIVE_INTENT_PREFIX):
                continue
            rest = item.intent_key[len(self.PROACTIVE_INTENT_PREFIX) :]
            mat_part = rest.split(":", 1)[0]
            if mat_part.isdigit():
                blocked.add(int(mat_part))
        return blocked

    def on_user_reply(self, now_ts: int | None = None) -> None:
        """收到用户回复时清零连续被忽略计数。"""
        ts = int(now_ts if now_ts is not None else time.time())
        self.state_engine.reset_consecutive_ignored(ts)

    def check_hard_gates(
        self,
        *,
        capabilities: AdapterCapabilities,
        now_ts: int,
        last_chat_ts: int,
        local_hour: int | None = None,
        is_muted: bool = False,
        target_session_id: SessionId | None = None,
    ) -> tuple[bool, str, list[TimelineEvent]]:
        """执行主动分享前的全部 7 项本地 0 Token 硬门禁（对 owner_dm 一律不放宽）。"""
        if not capabilities.supports_proactive:
            return False, "adapter_no_proactive", []
        if capabilities.is_public_channel:
            return False, "public_channel_blocked", []

        hours_since_chat = max(0.0, (now_ts - last_chat_ts) / 3600.0) if last_chat_ts > 0 else 0.0
        if capabilities.proactive_window_hours is not None:
            if hours_since_chat > float(capabilities.proactive_window_hours):
                return False, "proactive_window_expired", []

        hour = (
            int(local_hour) % 24 if local_hour is not None else datetime.fromtimestamp(now_ts).hour
        )
        st = self.state_engine.get_state()

        if (
            is_muted
            or is_in_sleep_hours(hour, self.preset.knobs.sleep_hours)
            or st.activity_mode == "休眠"
        ):
            return False, "session_muted_blocked" if is_muted else "sleep_hours_blocked", []
        if st.energy <= 30.0:
            return False, "low_energy_blocked", []
        if st.social_battery <= 35.0:
            return False, "low_social_battery_blocked", []

        # 全部硬门禁放行后，低饱食度每日最多补充 1 条低频生理候选素材（不限饭点）
        self._maybe_seed_hunger_material(
            satiety=st.satiety,
            now_ts=now_ts,
            local_hour=local_hour,
        )

        blocked_ids = self._blocked_material_ids(target_session_id)

        # 当天存在未分享的 hunger_nudge 时，本轮评估仅将其单独交给 LLM（不与其他素材竞争）
        dt_day = datetime.fromtimestamp(now_ts)
        day_start = int(dt_day.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        day_end = int(dt_day.replace(hour=23, minute=59, second=59, microsecond=0).timestamp())
        today_unshared_hunger = [
            ev
            for ev in self.timeline.get_unshared_events(
                limit=5,
                event_types=("hunger_nudge",),
                since_ts=day_start,
            )
            if ev.timestamp <= day_end and ev.id not in blocked_ids
        ]
        if today_unshared_hunger:
            return True, "", [today_unshared_hunger[0]]

        # 抽取近期（72 小时内）未分享素材；池空直接 0 Token 退出
        materials = [
            ev
            for ev in self.timeline.get_unshared_events(
                limit=5,
                event_types=self.SHAREABLE_EVENT_TYPES,
                since_ts=now_ts - 72 * 3600,
            )
            if ev.id not in blocked_ids
        ]
        if not materials:
            return False, "empty_material_pool", []

        return True, "", materials

    def _maybe_seed_hunger_material(
        self,
        *,
        satiety: float,
        now_ts: int,
        local_hour: int | None = None,
    ) -> bool:
        """饱食度 < 25 且当日尚未生成饥饿冒泡时，向候选池补充一条低频生理素材。"""
        del local_hour
        if not (self.enable_satiety and self.state_engine.enable_satiety):
            return False
        if satiety >= self.HUNGER_PROACTIVE_THRESHOLD:
            return False

        dt_day = datetime.fromtimestamp(now_ts)
        day_start = int(dt_day.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        day_end = int(dt_day.replace(hour=23, minute=59, second=59, microsecond=0).timestamp())
        if (
            len(
                self.timeline.get_events_between(
                    day_start,
                    day_end,
                    event_types=("hunger_nudge",),
                    limit=1,
                )
            )
            > 0
        ):
            return False

        self.timeline.add_event(
            event_type="hunger_nudge",
            first_person_summary="肚子有点饿了，想找点吃的或者问问今天吃啥",
            sanitized_source_platform="internal",
            source_ref_id=f"hunger:{dt_day.strftime('%Y-%m-%d')}",
            mood_tag="hungry",
            timestamp=now_ts,
        )
        return True

    def _render_prompt(
        self,
        *,
        now_ts: int,
        hours_since_last_chat: float,
        tone_cue_text: str,
        materials: list[TimelineEvent],
    ) -> str:
        tpl = self.prompt_path.read_text(encoding="utf-8")
        knobs = self.preset.knobs
        style = (
            f"主动度：{knobs.proactive_level:.2f}｜精炼度：{knobs.reply_conciseness:.2f}｜"
            f"口吻：{knobs.diary_tone}"
        )
        mat_lines = "\n".join(
            f"- [material_id={ev.id} | type={ev.event_type}] {ev.first_person_summary}"
            for ev in materials
        )
        time_str = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M")
        return (
            tpl.replace("{{persona_name}}", self.preset.display_name)
            .replace("{{innate_traits_and_share_style}}", style)
            .replace("{{current_time}}", time_str)
            .replace("{{hours_since_last_chat}}", f"{hours_since_last_chat:.1f}")
            .replace("{{synthesized_tone_cue}}", tone_cue_text)
            .replace("{{available_materials}}", mat_lines)
            .strip()
        )

    async def evaluate_and_maybe_send(
        self,
        *,
        adapter: ChannelAdapter,
        target_session_id: SessionId,
        last_chat_ts: int,
        now_ts: int | None = None,
        local_hour: int | None = None,
        min_interval_seconds: int = 3600,
        is_muted: bool = False,
    ) -> ProactiveDecision:
        """执行单次主动分享评估（离线长恢复先推进衰减，且单次调用最多评估 1 次；异常不脏写业务状态）。"""
        ts = int(now_ts if now_ts is not None else time.time())
        hour = int(local_hour) % 24 if local_hour is not None else datetime.fromtimestamp(ts).hour

        if self._error_until_ts > 0 and ts < self._error_until_ts:
            return ProactiveDecision(sent=False, blocked_reason="error_backoff")
        if (
            self._last_error_ts > 0
            and 0 <= (ts - self._last_error_ts) < self._error_cooldown_seconds
        ):
            return ProactiveDecision(sent=False, blocked_reason="error_backoff")

        # 离线恢复先推进状态衰减
        st = self.state_engine.advance_time(ts, local_hour=hour)

        # 防密集补发：距上次评估不足最小间隔（含退避）直接跳过
        threshold = max(1, int(self.preset.knobs.ignored_backoff_threshold))
        eff_interval = max(60, int(min_interval_seconds))
        if st.consecutive_ignored >= threshold:
            eff_interval *= 2 ** min(4, st.consecutive_ignored - threshold + 1)
        if st.last_proactive_ts > 0 and (ts - st.last_proactive_ts) < eff_interval:
            return ProactiveDecision(sent=False, blocked_reason="cooldown_or_backoff")

        ok, reason, materials = self.check_hard_gates(
            capabilities=adapter.capabilities,
            now_ts=ts,
            last_chat_ts=last_chat_ts,
            local_hour=hour,
            is_muted=is_muted,
            target_session_id=target_session_id,
        )
        if not ok:
            return ProactiveDecision(sent=False, blocked_reason=reason)

        if self._llm_caller is None:
            return ProactiveDecision(sent=False, blocked_reason="no_llm_caller")

        cue = self.state_engine.synthesize_tone_cue(
            PhysicalSignal(
                session_id=target_session_id,
                user_id="",
                text="",
                now_ts=ts,
                local_hour=hour,
                is_owner_dm=True,
                is_public_channel=False,
            ),
            commit_last_cue=False,
        )
        hours_since = max(0.0, (ts - last_chat_ts) / 3600.0) if last_chat_ts > 0 else 0.0
        prompt = self._render_prompt(
            now_ts=ts,
            hours_since_last_chat=hours_since,
            tone_cue_text=cue.synthesized_tone_cue,
            materials=materials,
        )

        try:
            raw = await self._llm_caller(prompt, PROACTIVE_SCHEMA)
        except Exception as exc:
            self._last_error_ts = ts
            self._error_until_ts = ts + self._error_cooldown_seconds
            self._persist_proactive_error_state(now_ts=ts)
            logger.warning("主动分享评估 LLM 调用异常，已静默降级且不脏写状态: %s", exc)
            return ProactiveDecision(sent=False, blocked_reason="llm_error", llm_called=True)
        if not isinstance(raw, dict):
            self._last_error_ts = ts
            self._error_until_ts = ts + self._error_cooldown_seconds
            self._persist_proactive_error_state(now_ts=ts)
            return ProactiveDecision(
                sent=False, blocked_reason="malformed_llm_output", llm_called=True
            )

        if self._error_until_ts > 0 or self._last_error_ts > 0:
            self._error_until_ts = 0
            self._last_error_ts = 0
            self._persist_proactive_error_state(now_ts=ts)

        # 仅在 LLM 正常返回后记录本次评估时间戳（确保离线 12h 恢复单次评估，且异常不脏写）
        self.state_engine.mark_proactive_evaluated(ts)

        hook_quality = str(raw.get("hook_quality") or "none").strip().lower()
        should_send = bool(raw.get("should_send") is True)
        raw_msg = raw.get("message")
        message = str(raw_msg).strip() if isinstance(raw_msg, str) and raw_msg.strip() else None
        raw_mid = raw.get("material_id")
        material_id = str(raw_mid).strip() if raw_mid is not None and str(raw_mid).strip() else None
        raw_note = raw.get("timeline_note")
        timeline_note = (
            str(raw_note).strip()[:120] if isinstance(raw_note, str) and raw_note.strip() else None
        )

        # 代码层二次硬复核：仅 hook_quality == "strong" 且 should_send is True 且文案非空才允许发送
        if hook_quality != "strong" or not should_send or not message:
            return ProactiveDecision(
                sent=False,
                blocked_reason="hook_quality_not_strong"
                if should_send and hook_quality != "strong"
                else "model_declined",
                hook_quality=hook_quality,
                llm_called=True,
            )

        # 校验素材 ID 命中未分享素材，防止同一 material_id 重复发送
        mat_by_id = {str(ev.id): ev for ev in materials}
        chosen_event = mat_by_id.get(material_id or "") or materials[0]
        if chosen_event.shared_at > 0:
            return ProactiveDecision(
                sent=False,
                blocked_reason="material_already_shared",
                hook_quality=hook_quality,
                material_id=str(chosen_event.id),
                llm_called=True,
            )

        final_text = message if adapter.capabilities.supports_markdown else strip_markdown(message)
        if not final_text:
            return ProactiveDecision(
                sent=False, blocked_reason="empty_after_strip", llm_called=True
            )

        # 视频分享硬约束（Section 4.4）：watched_video 仅允许推送到 QQ 主人私聊，且格式限定为「简短推荐语 + 视频直链」
        if chosen_event.event_type == "watched_video":
            if adapter.platform_name != QQ_PLATFORM_NAME or not str(target_session_id).startswith(
                f"{QQ_PLATFORM_NAME}:dm:"
            ):
                return ProactiveDecision(
                    sent=False,
                    blocked_reason="watched_video_qq_owner_dm_only",
                    hook_quality=hook_quality,
                    material_id=str(chosen_event.id),
                    llm_called=True,
                )
            bvid_match = _BVID_EXTRACT_RE.search(
                chosen_event.source_ref_id or ""
            ) or _BVID_EXTRACT_RE.search(chosen_event.first_person_summary or "")
            short_rec = strip_markdown(final_text).strip()
            if bvid_match:
                bvid = bvid_match.group(1)
                video_url = f"https://www.bilibili.com/video/{bvid}"
                if video_url not in short_rec:
                    short_rec = short_rec[:100].rstrip()
                    final_text = f"{short_rec}\n{video_url}"
                else:
                    final_text = short_rec
            else:
                final_text = short_rec[:120]

        claimed_intent_key: str | None = None
        repo = self._runtime_state_repo
        if repo is not None:
            mat_prefix = self._material_intent_prefix(chosen_event.id)
            existing_intents = [
                it
                for it in repo.list_outbound_intents(
                    platform=adapter.platform_name,
                    session_id=target_session_id,
                    limit=500,
                )
                if it.intent_key.startswith(mat_prefix)
            ]
            if any(
                it.status
                in {
                    OutboundIntentStatus.PENDING,
                    OutboundIntentStatus.SENT,
                    OutboundIntentStatus.ABORTED,
                }
                for it in existing_intents
            ):
                return ProactiveDecision(
                    sent=False,
                    blocked_reason="outbound_intent_blocked",
                    hook_quality=hook_quality,
                    material_id=str(chosen_event.id),
                    llm_called=True,
                )
            attempt_num = len(existing_intents) + 1
            candidate_key = self._material_intent_key(chosen_event.id, attempt_num)
            claim = repo.claim_outbound_intent(
                intent_key=candidate_key,
                platform=adapter.platform_name,
                session_id=target_session_id,
                now_ts=ts,
            )
            if not claim.claimed:
                return ProactiveDecision(
                    sent=False,
                    blocked_reason="outbound_intent_conflict",
                    hook_quality=hook_quality,
                    material_id=str(chosen_event.id),
                    llm_called=True,
                )
            claimed_intent_key = candidate_key

        try:
            sent_message_id = await adapter.send_text(
                target_id=extract_raw_id(target_session_id),
                text=final_text,
                is_private=True,
            )
        except Exception as exc:
            if repo is not None and claimed_intent_key is not None:
                repo.mark_outbound_failed(
                    claimed_intent_key,
                    error_category="send_error",
                    now_ts=ts,
                )
            logger.warning(
                "主动分享发送异常，保持素材未分享且不推进状态 (session=%s, material_id=%s): %s",
                target_session_id,
                chosen_event.id,
                exc,
            )
            return ProactiveDecision(
                sent=False,
                blocked_reason="send_error",
                hook_quality=hook_quality,
                material_id=str(chosen_event.id),
                llm_called=True,
            )

        try:
            normalized_sent_id = normalize_external_message_id(sent_message_id)
        except TypeError:
            normalized_sent_id = None

        if not normalized_sent_id:
            if repo is not None and claimed_intent_key is not None:
                repo.mark_outbound_failed(
                    claimed_intent_key,
                    error_category="send_failed",
                    now_ts=ts,
                )
            logger.warning(
                "主动分享发送未返回有效消息 ID，保持素材未分享且不推进状态 (session=%s, material_id=%s, result=%r)",
                target_session_id,
                chosen_event.id,
                sent_message_id,
            )
            return ProactiveDecision(
                sent=False,
                blocked_reason="send_failed",
                hook_quality=hook_quality,
                material_id=str(chosen_event.id),
                llm_called=True,
            )

        if repo is not None and claimed_intent_key is not None:
            repo.mark_outbound_sent(
                claimed_intent_key,
                external_ref=normalized_sent_id,
                now_ts=ts,
            )

        # 持久化防重 + 写入 proactive_share 时间线 + 递增连续未回复计数
        self.timeline.mark_shared(chosen_event.id, shared_at=ts)
        self.timeline.add_event(
            event_type="proactive_share",
            first_person_summary=timeline_note or f"主动发了一句：{final_text[:60]}",
            sanitized_source_platform=adapter.platform_name,
            source_ref_id=f"mat:{chosen_event.id}",
            mood_tag="proactive",
            timestamp=ts,
        )
        self.state_engine.increment_consecutive_ignored(ts)

        return ProactiveDecision(
            sent=True,
            hook_quality=hook_quality,
            message=final_text,
            material_id=str(chosen_event.id),
            llm_called=True,
        )
