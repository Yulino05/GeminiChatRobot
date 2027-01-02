"""桌面桥接核心服务（实现只读投影、受控动作与活体记忆审批端口）。

职责与边界：
- 仅依赖显式注入的窄核心协作者，严禁持有 `BotBrain` 或导入 `core.brain`、`adapters/`、`integrations/`、`tools/`；
- 所有读端点严格零 SQLite 写盘、零敏感凭证泄漏、零 `fixed_system_prefix` 污染；
- 活体记忆审批统一委托 `MemoryApprovalService`，与主人私聊 `/记忆` 指令共用唯一写入路径。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from core.auto_web_search import AutoWebSearchCoordinator
from core.config import Settings
from core.config_values import validate_desktop_bridge_host
from core.content_assets import FoodLexiconManager
from core.doctor import DoctorCheckResult, DoctorMode, DoctorReport, DoctorStatus
from core.identifiers import (
    DESKTOP_OWNER_SESSION_ID,
    DESKTOP_OWNER_USER_ID,
    SessionId,
    UserId,
    make_dm_session_id_for_user,
)
from core.llm import ModelGateway
from core.llm_providers.protocol import ProviderCapability
from core.llm_providers.router import CircuitState
from core.memory import MemoryStore
from core.memory.approval_service import MemoryApprovalService
from core.memory.migrations import LATEST_SCHEMA_VERSION, MINIMUM_SUPPORTED_SCHEMA_VERSION
from core.memory.runtime_state_store import make_risk_global_session_id
from core.path_policy import inspect_path_readonly
from core.persona import StateEngine
from core.persona.affect_flavors import (
    AffectStimulus,
    advance_flavors,
    apply_affect_stimuli,
)
from core.pipeline.turn_trace import TurnTraceRecorder
from core.runtime_context import RuntimeContext
from platform_constants import BILI_PLATFORM_NAME

logger = logging.getLogger("jiqimao.brain")

_DESKTOP_TOUCH_ZONES: frozenset[str] = frozenset({"head", "cheek", "body"})
_DESKTOP_TOUCH_GESTURES: frozenset[str] = frozenset({"tap", "double_tap", "stroke"})


class DesktopBridgeService:
    """面向 `DesktopBridgePorts`（只读状态/动作/记忆审批）的窄依赖核心服务。"""

    def __init__(
        self,
        *,
        cfg: Settings,
        memory: MemoryStore,
        state_engine: StateEngine,
        runtime_ctx: RuntimeContext,
        llm: ModelGateway,
        foods: FoodLexiconManager,
        auto_web_search: AutoWebSearchCoordinator,
        instance_dir: Path,
        feed_bot_callback: Callable[[str, SessionId], dict[str, Any]],
        approval_service: MemoryApprovalService,
        turn_trace_recorder: TurnTraceRecorder | None = None,
    ) -> None:
        self._cfg = cfg
        self._memory = memory
        self._state_engine = state_engine
        self._runtime_ctx = runtime_ctx
        self._llm = llm
        self._foods = foods
        self._auto_web_search = auto_web_search
        self._instance_dir = instance_dir
        self._feed_bot_callback = feed_bot_callback
        self._approval_service = approval_service
        self._turn_trace_recorder = turn_trace_recorder
        self._last_desktop_touch_ts: int = 0

    @property
    def canonical_owner_user_id(self) -> UserId:
        return self._cfg.canonical_owner_user_id

    def get_desktop_state_payload(self) -> Mapping[str, Any]:
        now_ts = int(time.time())
        st = self._state_engine.advance_time(now_ts, persist=False, update_last_active=False)
        lifecycle = self._runtime_ctx.lifecycle
        affect_summary = self._state_engine.get_affect_readonly_summary(
            now_ts=now_ts,
            enabled=bool(self._cfg.enable_affect_flavors),
            offline_gap_detected=bool(lifecycle.offline_gap_detected),
        )
        wake_hint = lifecycle.peek_wake_hint()
        episode = lifecycle.last_sleep_episode
        wake_state = {
            "local_ready": bool(lifecycle.local_ready),
            "wake_generation": int(lifecycle.wake_generation),
            "offline_gap_detected": bool(lifecycle.offline_gap_detected),
            "is_awake_recently": bool(wake_hint),
            "wake_hint": wake_hint,
            "last_sleep_cause": episode.cause.value if episode is not None else "",
            "last_sleep_duration_sec": int(episode.duration_sec) if episode is not None else 0,
        }
        intensity_by_id: dict[str, float] = {}
        if affect_summary.enabled and affect_summary.active_items:
            advanced_affect = advance_flavors(
                self._state_engine.get_affect_flavors(),
                now_ts,
                offline_gap_detected=bool(lifecycle.offline_gap_detected),
            )
            for af in advanced_affect.active:
                intensity_by_id[str(af.flavor_id)] = round(
                    max(0.0, min(1.0, float(af.intensity))), 3
                )
        active_items_out = [
            {
                **dict(item),
                "intensity": intensity_by_id.get(str(item.get("flavor_id", "")), 0.0),
            }
            for item in affect_summary.active_items
        ]
        pending_count = self._approval_service.count_needs_approval_readonly(now_ts=now_ts)
        return {
            "activity_mode": st.activity_mode,
            "levels": {
                "energy": round(float(st.energy), 2),
                "satiety": round(float(st.satiety), 2),
                "mood": round(float(st.mood), 2),
                "mood_fast": round(float(st.mood_fast), 2),
                "mood_slow": round(float(st.mood_slow), 2),
                "social_battery": round(float(st.social_battery), 2),
            },
            "affect": {
                "enabled": affect_summary.enabled,
                "has_active": affect_summary.has_active,
                "dominant_polarity": affect_summary.dominant_polarity,
                "is_moderate_negative": affect_summary.is_moderate_negative,
                "active_items": active_items_out,
                "last_turn_closed_cleanly": affect_summary.last_turn_closed_cleanly,
                "offline_gap_detected": affect_summary.offline_gap_detected,
            },
            "wake_state": wake_state,
            "pending_approval_count": pending_count,
            "updated_at": now_ts,
        }

    def _collect_owner_prospective_notes(self, *, now_ts: int) -> list[dict[str, Any]]:
        notes_out: list[dict[str, Any]] = []
        living = getattr(self._memory, "living", None)
        if living is None:
            return notes_out
        session_ids: list[SessionId] = [DESKTOP_OWNER_SESSION_ID]
        canonical = self.canonical_owner_user_id
        if canonical and canonical != DESKTOP_OWNER_USER_ID:
            canonical_dm = make_dm_session_id_for_user(canonical)
            if canonical_dm not in session_ids:
                session_ids.append(canonical_dm)
        seen_note_ids: set[int] = set()
        for sid in session_ids:
            for note in living.get_active_prospective_notes(sid, now_ts=now_ts):
                if note.id in seen_note_ids:
                    continue
                seen_note_ids.add(note.id)
                notes_out.append(
                    {
                        "id": int(note.id),
                        "content": str(note.content or "")[:80],
                        "topic_hint": str(note.topic_hint or "")[:48],
                        "expires_at": note.expires_at,
                    }
                )
                if len(notes_out) >= 5:
                    return notes_out
        return notes_out

    def _build_public_risk_payload(self, *, now_ts: int) -> dict[str, Any]:
        public_risk = self._memory.runtime_state.get_state(
            make_risk_global_session_id(BILI_PLATFORM_NAME)
        )
        if public_risk is None:
            return {
                "status": "normal",
                "breaker_remaining_sec": 0,
                "cooldown_remaining_sec": 0,
                "consecutive_failures": 0,
                "daily_quota_used": 0,
                "last_trip_reason": "",
            }
        breaker_until = int(getattr(public_risk, "breaker_open_until_ts", 0) or 0)
        cooldown_until = int(getattr(public_risk, "cooldown_until_ts", 0) or 0)
        return {
            "status": (
                "breaker_open"
                if breaker_until > now_ts
                else ("cooldown" if cooldown_until > now_ts else "normal")
            ),
            "breaker_remaining_sec": max(0, breaker_until - now_ts),
            "cooldown_remaining_sec": max(0, cooldown_until - now_ts),
            "consecutive_failures": int(getattr(public_risk, "consecutive_failures", 0) or 0),
            "daily_quota_used": int(getattr(public_risk, "daily_quota_used", 0) or 0),
            "last_trip_reason": str(getattr(public_risk, "last_trip_reason", "") or ""),
        }

    def get_desktop_dashboard_payload(self) -> Mapping[str, Any]:
        now_ts = int(time.time())
        st = self._state_engine.advance_time(now_ts, persist=False, update_last_active=False)
        lifecycle = self._runtime_ctx.lifecycle
        affect_summary = self._state_engine.get_affect_readonly_summary(
            now_ts=now_ts,
            enabled=bool(self._cfg.enable_affect_flavors),
            offline_gap_detected=bool(lifecycle.offline_gap_detected),
        )
        aws_summary = self._auto_web_search.get_status_summary()
        return {
            "mood_baseline": {
                "activity_mode": st.activity_mode,
                "mood": round(float(st.mood), 2),
                "mood_slow": round(float(st.mood_slow), 2),
                "mood_fast": round(float(st.mood_fast), 2),
                "energy": round(float(st.energy), 2),
                "social_battery": round(float(st.social_battery), 2),
                "satiety": round(float(st.satiety), 2),
                "satiety_label": self._state_engine.get_satiety_label(st.satiety),
                "last_food": st.last_food,
                "last_fed_at": int(st.last_fed_at),
                "owner_signal_note": st.owner_signal_note or "",
            },
            "affect_flavors": {
                "enabled": affect_summary.enabled,
                "has_active": affect_summary.has_active,
                "dominant_polarity": affect_summary.dominant_polarity,
                "is_moderate_negative": affect_summary.is_moderate_negative,
                "last_turn_closed_cleanly": affect_summary.last_turn_closed_cleanly,
                "offline_gap_detected": affect_summary.offline_gap_detected,
                "active_items": [dict(item) for item in affect_summary.active_items],
            },
            "prospective_notes": self._collect_owner_prospective_notes(now_ts=now_ts),
            "memory_approval": {
                "needs_approval_count": self._approval_service.count_needs_approval_readonly(
                    now_ts=now_ts
                ),
                "pending_candidates_count": (
                    self._approval_service.count_pending_candidates_readonly(now_ts=now_ts)
                ),
            },
            "governance": {
                "public_risk": self._build_public_risk_payload(now_ts=now_ts),
                "token_budget": dict(self.get_desktop_token_budget_payload()),
                "adaptive_thinking_enabled": bool(self._cfg.enable_adaptive_thinking),
                "base_thinking_level": str(self._cfg.gemini_thinking_level or "low"),
                "auto_web_search": {
                    "enabled": bool(aws_summary.get("enabled", False)),
                    "supported": bool(aws_summary.get("supported", False)),
                },
            },
            "updated_at": now_ts,
        }

    def get_desktop_token_budget_payload(self) -> Mapping[str, Any]:
        daily_usage = self._llm.token_budget.get_daily_usage()
        used = int(daily_usage.used_tokens) if daily_usage is not None else 0
        reserved = int(daily_usage.reserved_tokens) if daily_usage is not None else 0
        daily_limit = int(self._cfg.token_budget_daily_limit or 0)
        owner_reserve = int(self._cfg.token_budget_owner_reserve or 0)
        remaining = max(0, daily_limit - used - reserved) if daily_limit > 0 else 0
        utilization = round((used + reserved) / daily_limit, 4) if daily_limit > 0 else 0.0
        return {
            "enabled": bool(self._cfg.token_budget_config_valid and daily_limit > 0),
            "used_tokens": used,
            "reserved_tokens": reserved,
            "daily_limit": daily_limit,
            "owner_reserve": owner_reserve,
            "remaining_tokens": remaining,
            "utilization_ratio": utilization,
        }

    def get_desktop_provider_health_payload(self) -> Mapping[str, Any]:
        router = self._llm.router
        primary_name = router.primary_name
        fallback_name = router.fallback_name or ""
        providers = [primary_name] + ([fallback_name] if fallback_name else [])
        circuits: list[dict[str, Any]] = []
        any_open = False
        for pname in providers:
            for cap in ProviderCapability:
                snap = router.get_circuit_state(pname, cap)
                if snap.state is CircuitState.OPEN:
                    any_open = True
                circuits.append(
                    {
                        "provider": snap.provider,
                        "capability": snap.capability,
                        "state": snap.state.value,
                        "consecutive_failures": int(snap.consecutive_failures),
                        "probe_in_flight": bool(snap.probe_in_flight),
                    }
                )
        last_event = self._llm.error_reporter.last_event
        return {
            "primary_provider": primary_name,
            "fallback_provider": fallback_name,
            "active_provider": primary_name,
            "healthy": not any_open,
            "any_circuit_open": any_open,
            "circuits": circuits,
            "total_llm_errors": int(self._llm.error_reporter.total_errors),
            "last_error_category": (last_event.category if last_event is not None else ""),
        }

    def get_desktop_micro_state_inputs(self) -> Mapping[str, Any]:
        now_ts = int(time.time())
        st = self._state_engine.advance_time(now_ts, persist=False, update_last_active=False)
        lifecycle = self._runtime_ctx.lifecycle
        affect_summary = self._state_engine.get_affect_readonly_summary(
            now_ts=now_ts,
            enabled=bool(self._cfg.enable_affect_flavors),
            offline_gap_detected=bool(lifecycle.offline_gap_detected),
        )
        first_item = affect_summary.active_items[0] if affect_summary.active_items else None
        return {
            "activity_mode": st.activity_mode,
            "energy": round(float(st.energy), 2),
            "satiety": round(float(st.satiety), 2),
            "affect_flavor_id": (str(first_item.get("flavor_id", "")) if first_item else ""),
            "affect_stage": (str(first_item.get("stage", "")) if first_item else ""),
            "is_awake_recently": bool(lifecycle.peek_wake_hint()),
            "pending_approval_count": self._approval_service.count_needs_approval_readonly(
                now_ts=now_ts
            ),
            "background_activity": "none",
            "expression_avatar_motion": "",
        }

    def _doctor_check_config(self) -> DoctorCheckResult:
        if not self._cfg.token_budget_config_valid:
            return DoctorCheckResult(
                name="config",
                status=DoctorStatus.FAIL,
                error_category="token_budget_invalid",
                advice="ensure TOKEN_BUDGET_DAILY_LIMIT >= TOKEN_BUDGET_OWNER_RESERVE",
            )
        if self._cfg.llm_provider == "openai_compat" and (
            not self._cfg.openai_compat_base_url or not self._cfg.openai_compat_api_key
        ):
            return DoctorCheckResult(
                name="config",
                status=DoctorStatus.WARN,
                error_category="openai_compat_incomplete",
                advice="configure OPENAI_COMPAT_BASE_URL and OPENAI_COMPAT_API_KEY",
            )
        if self._cfg.llm_provider != "openai_compat" and (
            not self._cfg.gemini_api_key or self._cfg.gemini_api_key == "your_gemini_api_key_here"
        ):
            return DoctorCheckResult(
                name="config",
                status=DoctorStatus.WARN,
                error_category="llm_api_key_missing",
                advice="configure active LLM provider API key",
            )
        return DoctorCheckResult(name="config", status=DoctorStatus.PASS)

    def _doctor_check_paths(self) -> DoctorCheckResult:
        dir_snaps = (
            inspect_path_readonly(self._cfg.runtime_dir),
            inspect_path_readonly(self._cfg.logs_dir),
            inspect_path_readonly(self._instance_dir),
        )
        if any(s.exists and not s.is_dir for s in dir_snaps):
            return DoctorCheckResult(
                name="paths",
                status=DoctorStatus.FAIL,
                error_category="path_not_directory",
                advice="ensure runtime, logs, and instance paths are directories",
            )
        if any(s.exists and (not s.readable or not s.writable) for s in dir_snaps):
            return DoctorCheckResult(
                name="paths",
                status=DoctorStatus.FAIL,
                error_category="path_not_writable",
                advice="verify read and write permissions on runtime and instance directories",
            )
        return DoctorCheckResult(name="paths", status=DoctorStatus.PASS)

    def _doctor_check_sqlite_schema(self) -> DoctorCheckResult:
        try:
            with self._memory.db.lock:
                ver_row = self._memory.db.conn.execute(
                    "SELECT MAX(version) FROM schema_version"
                ).fetchone()
                cols = {
                    str(r[1])
                    for r in self._memory.db.conn.execute(
                        "PRAGMA table_info(global_state)"
                    ).fetchall()
                }
            current_ver = int(ver_row[0]) if ver_row and ver_row[0] is not None else 0
            if (
                current_ver < MINIMUM_SUPPORTED_SCHEMA_VERSION
                or current_ver > LATEST_SCHEMA_VERSION
            ):
                return DoctorCheckResult(
                    name="sqlite_schema",
                    status=DoctorStatus.FAIL,
                    error_category="schema_version_unsupported",
                    advice="verify database schema version compatibility",
                )
            if "affect_flavors_json" not in cols:
                return DoctorCheckResult(
                    name="sqlite_schema",
                    status=DoctorStatus.FAIL,
                    error_category="schema_columns_incomplete",
                    advice="missing affect_flavors_json column in global_state",
                )
            return DoctorCheckResult(name="sqlite_schema", status=DoctorStatus.PASS)
        except Exception:
            return DoctorCheckResult(
                name="sqlite_schema",
                status=DoctorStatus.FAIL,
                error_category="sqlite_inspect_failed",
                advice="inspect local SQLite database integrity",
            )

    def _doctor_check_token_budget(self) -> DoctorCheckResult:
        budget = self.get_desktop_token_budget_payload()
        if not self._cfg.token_budget_config_valid:
            return DoctorCheckResult(
                name="token_budget",
                status=DoctorStatus.FAIL,
                error_category="token_budget_invalid",
                advice="fix TOKEN_BUDGET_DAILY_LIMIT and TOKEN_BUDGET_OWNER_RESERVE",
            )
        if budget.get("daily_limit", 0) > 0 and budget.get("remaining_tokens", 0) <= 0:
            return DoctorCheckResult(
                name="token_budget",
                status=DoctorStatus.WARN,
                error_category="token_budget_exhausted",
                advice="daily local token budget reached limit",
            )
        return DoctorCheckResult(name="token_budget", status=DoctorStatus.PASS)

    def _doctor_check_provider_health(self) -> DoctorCheckResult:
        prov = self.get_desktop_provider_health_payload()
        if prov.get("any_circuit_open"):
            return DoctorCheckResult(
                name="provider_health",
                status=DoctorStatus.WARN,
                error_category="provider_circuit_open",
                advice="one or more provider capability circuits are open",
            )
        return DoctorCheckResult(name="provider_health", status=DoctorStatus.PASS)

    def _doctor_check_risk_state(self, *, now_ts: int) -> DoctorCheckResult:
        public_risk = self._memory.runtime_state.get_state(
            make_risk_global_session_id(BILI_PLATFORM_NAME)
        )
        breaker_until = (
            int(getattr(public_risk, "breaker_open_until_ts", 0) or 0)
            if public_risk is not None
            else 0
        )
        if breaker_until > now_ts:
            return DoctorCheckResult(
                name="risk_state",
                status=DoctorStatus.WARN,
                error_category="public_risk_breaker_open",
                advice="public channel risk circuit breaker is active",
            )
        return DoctorCheckResult(name="risk_state", status=DoctorStatus.PASS)

    def _doctor_check_desktop_bridge(self) -> DoctorCheckResult:
        try:
            validate_desktop_bridge_host(self._cfg.desktop_bridge_host)
            return DoctorCheckResult(name="desktop_bridge", status=DoctorStatus.PASS)
        except ValueError:
            return DoctorCheckResult(
                name="desktop_bridge",
                status=DoctorStatus.FAIL,
                error_category="desktop_bridge_non_loopback",
                advice="bind desktop bridge exclusively to 127.0.0.1 or localhost",
            )

    def get_desktop_doctor_summary(self) -> Mapping[str, Any]:
        """仅依赖 `core/` 执行 100% 只读零写盘诊断摘要（严禁导入 `tools/`）。"""
        now_ts = int(time.time())
        local_perception_check = (
            DoctorCheckResult(name="local_perception", status=DoctorStatus.SKIPPED)
            if not self._cfg.enable_local_perception
            else DoctorCheckResult(name="local_perception", status=DoctorStatus.PASS)
        )
        checks = (
            self._doctor_check_config(),
            self._doctor_check_paths(),
            self._doctor_check_sqlite_schema(),
            self._doctor_check_token_budget(),
            self._doctor_check_provider_health(),
            local_perception_check,
            self._doctor_check_risk_state(now_ts=now_ts),
            self._doctor_check_desktop_bridge(),
        )
        report = DoctorReport(mode=DoctorMode.OFFLINE, checks=checks)
        payload = report.to_dict()
        payload["checked_at"] = now_ts
        return payload

    def feed_pet(
        self,
        food_name: str | None = None,
        *,
        feeder_user_id: UserId | None = None,
    ) -> Mapping[str, Any]:
        del feeder_user_id
        chosen = (food_name or "").strip()
        if not chosen:
            entries = self._foods.load_entries()
            chosen = entries[0].name if entries else "小鱼干"
        return self._feed_bot_callback(chosen, DESKTOP_OWNER_SESSION_ID)

    def record_desktop_touch(
        self,
        *,
        zone: str,
        gesture: str,
        now_ts: int | None = None,
    ) -> Mapping[str, Any]:
        norm_zone = str(zone or "").strip().lower()
        norm_gesture = str(gesture or "").strip().lower()
        if norm_zone not in _DESKTOP_TOUCH_ZONES:
            raise ValueError(f"非法的 touch zone: {zone!r}")
        if norm_gesture not in _DESKTOP_TOUCH_GESTURES:
            raise ValueError(f"非法的 touch gesture: {gesture!r}")

        ts = int(now_ts) if now_ts is not None else int(time.time())
        cooldown = max(1, int(self._cfg.desktop_touch_cooldown_seconds))
        st = self._state_engine.advance_time(ts, persist=False, update_last_active=False)
        if st.activity_mode == "休眠":
            return {
                "accepted": False,
                "reason": "sleeping",
                "zone": norm_zone,
                "gesture": norm_gesture,
                "cooldown_seconds": cooldown,
                "cooldown_remaining_seconds": 0,
                "affect_updated": False,
                "pose_hint": "act_nap",
            }
        if self._last_desktop_touch_ts > 0 and (ts - self._last_desktop_touch_ts) < cooldown:
            remaining = cooldown - (ts - self._last_desktop_touch_ts)
            return {
                "accepted": False,
                "reason": "cooldown",
                "zone": norm_zone,
                "gesture": norm_gesture,
                "cooldown_seconds": cooldown,
                "cooldown_remaining_seconds": remaining,
                "affect_updated": False,
                "pose_hint": "idle",
            }

        self._last_desktop_touch_ts = ts
        affect_updated = False
        if norm_zone == "head" and norm_gesture == "stroke":
            flavor_id, delta, pose_hint = "warm_cozy", 0.22, "play_pet_cat"
        elif norm_zone == "cheek":
            flavor_id, delta, pose_hint = "flustered", 0.18, "click_shy"
        elif norm_gesture == "double_tap":
            flavor_id, delta, pose_hint = "joy_smug", 0.18, "click_tickle"
        elif norm_zone == "body":
            flavor_id, delta, pose_hint = "warm_cozy", 0.16, "click_tickle"
        else:
            flavor_id, delta, pose_hint = "warm_cozy", 0.16, "click_wave"

        if self._cfg.enable_affect_flavors:
            try:
                current_affect = self._state_engine.get_affect_flavors()
                next_affect = apply_affect_stimuli(
                    current_affect,
                    (
                        AffectStimulus(
                            flavor_id=flavor_id,
                            delta=delta,
                            target_scope="owner",
                            confidence=1.0,
                            source="desktop_touch",
                            is_soothing=True,
                        ),
                    ),
                    now_ts=ts,
                    offline_gap_detected=self._runtime_ctx.lifecycle.offline_gap_detected,
                    habituation_window_seconds=self._cfg.affect_flavors_habituation_window_seconds,
                    low_confidence_threshold=self._cfg.affect_flavors_low_confidence_threshold,
                    is_owner_turn=True,
                )
                affect_updated = self._state_engine.save_affect_flavors(next_affect)
            except Exception as exc:
                logger.debug("桌宠物理抚摸更新情绪味道失败（已静默降级）: %s", exc)

        return {
            "accepted": True,
            "reason": "",
            "zone": norm_zone,
            "gesture": norm_gesture,
            "cooldown_seconds": cooldown,
            "cooldown_remaining_seconds": 0,
            "affect_updated": affect_updated,
            "pose_hint": pose_hint,
        }

    def list_pending_memory_candidates(self, *, limit: int = 20) -> Sequence[Mapping[str, Any]]:
        return self._approval_service.list_pending_desktop_views(limit=limit)

    def get_desktop_turn_traces(self, limit: int = 50) -> Sequence[Mapping[str, Any]]:
        recorder = self._turn_trace_recorder
        if recorder is None or not recorder.enabled:
            return ()
        return recorder.get_recent_traces(limit=limit)

    def approve_memory_candidate(
        self,
        candidate_id: int,
        *,
        operator_user_id: UserId | None = None,
    ) -> Mapping[str, Any]:
        del operator_user_id
        outcome = self._approval_service.approve(candidate_id)
        if outcome.ok and outcome.deep_memory_id is not None:
            logger.info(
                "desktop_memory_approval action=approve candidate_id=%d result=approved deep_id=%d",
                outcome.candidate_id,
                outcome.deep_memory_id,
            )
        elif outcome.result == "not_found":
            logger.info(
                "desktop_memory_approval action=approve candidate_id=%d result=not_found",
                outcome.candidate_id,
            )
        elif outcome.result != "invalid_id":
            logger.info(
                "desktop_memory_approval action=approve candidate_id=%d prev=%s result=%s",
                outcome.candidate_id,
                outcome.prev_status,
                outcome.result,
            )
        return outcome.to_desktop_dict()

    def reject_memory_candidate(
        self,
        candidate_id: int,
        *,
        operator_user_id: UserId | None = None,
    ) -> Mapping[str, Any]:
        del operator_user_id
        outcome = self._approval_service.reject(candidate_id, deleted_by="desktop_owner")
        if outcome.result == "not_found":
            logger.info(
                "desktop_memory_approval action=reject candidate_id=%d result=not_found",
                outcome.candidate_id,
            )
        elif outcome.result != "invalid_id":
            logger.info(
                "desktop_memory_approval action=reject candidate_id=%d prev=%s result=%s",
                outcome.candidate_id,
                outcome.prev_status,
                outcome.result,
            )
        return outcome.to_desktop_dict()


__all__ = [
    "DesktopBridgeService",
]
