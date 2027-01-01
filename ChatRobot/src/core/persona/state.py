"""MUAI Phase 1：全局单一状态机、纯本地 0 Token 物理启发、P1–P7 张力短句与动静分离模板渲染。

工程职责（对应架构分层）：
- 本地确定性代码负责物理信号采集、单群时间窗限幅、微步长快回弹、响应门槛仲裁与 P1–P7 短句合成；
- 只向云端模型传递结算后的单一 40 字内态势短句（无心理学术语、无数字分值、无跨会话诱因泄漏）；
- 固定前缀与动态尾部严格分离，保障固定前缀跨轮字节级一致以命中前缀缓存。
"""

from __future__ import annotations

import json
import logging
import math
import random
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

import core.persona.affect_flavors as _affect_flavors
import core.persona.cue_renderer as _cue_renderer
import core.persona.state_math as _state_math
from core.identifiers import SessionId, is_private_session_id
from core.memory.database import SQLiteDatabase
from core.persona.instance_manager import PresetKnobs

logger = logging.getLogger(__name__)


@dataclass
class GlobalStateSnapshot:
    """全局单一状态槽快照（与 `global_state` 表 id=1 一一对应）。"""

    mood: float = 60.0
    energy: float = 80.0
    social_battery: float = 80.0
    activity_mode: str = "活跃"
    last_active_ts: int = 0
    tomorrow_mood_bias: float = 0.0
    last_cue_id: str = ""
    owner_signal_note: str | None = None
    owner_signal_expires_ts: int = 0
    consecutive_ignored: int = 0
    last_proactive_ts: int = 0
    last_reflection_ts: int = 0
    last_drift_check_ts: int = 0
    updated_at: int = 0
    satiety: float = _state_math.DEFAULT_SATIETY
    last_fed_at: int = 0
    last_food: str = ""
    satiety_updated_at: int = 0
    mood_fast: float = 0.0
    mood_slow: float = 60.0
    activity_mode_since: int = 0


@dataclass(frozen=True)
class FeedResult:
    """单次投喂结算结果。"""

    accepted: bool
    rejected_reason: str = ""
    food_name: str = ""
    satiety_before: float = _state_math.DEFAULT_SATIETY
    satiety_after: float = _state_math.DEFAULT_SATIETY
    mood_before: float = 60.0
    mood_after: float = 60.0
    applied_mood_delta: float = 0.0
    satiety_label: str = "刚好"


@dataclass(frozen=True)
class ResponseGateDecision:
    """状态机响应门禁决策（上游调制器，与现有冷却/注意力系统协作）。"""

    should_respond: bool
    threshold_multiplier: float
    reason: str
    bypassed_for_command: bool = False
    cooldown_multiplier: float = 1.0  # 钳制于 [0.5, 3.0]，供 GroupCooldown / DynamicInterjectionTracker 使用


class StateEngine:
    """全局状态机：物理信号采集、单群时间窗限幅、快回弹、响应门槛与 P1–P7 合成。"""

    def __init__(
        self,
        db: SQLiteDatabase,
        *,
        knobs: PresetKnobs | None = None,
        cue_overrides: dict[str, tuple[str, ...]] | None = None,
        rng: random.Random | None = None,
        clock: Callable[[], float] | None = None,
        enable_satiety: bool = True,
        satiety_decay_per_hour: float = _state_math.DEFAULT_SATIETY_DECAY_PER_HOUR,
    ) -> None:
        self._db = db
        self.knobs = knobs or PresetKnobs()
        self.cue_overrides = dict(cue_overrides or {})
        self._rng = rng or random.Random()
        self._clock = clock or time.time
        self.enable_satiety: bool = bool(enable_satiety)
        self.satiety_decay_per_hour: float = max(0.0, float(satiety_decay_per_hour))
        # 全局跨会话 5 分钟快情绪突发窗：deque[(ts, mood_delta)]
        self._fast_mood_window: deque[tuple[int, float]] = deque()
        # 单群时间窗累计器：session_id -> deque[(ts, mood_delta, social_delta, energy_delta)]
        self._group_windows: dict[SessionId, deque[tuple[int, float, float, float]]] = {}
        # 全局时间窗累计器（防多群叠加抽干精力）
        self._global_window: deque[tuple[int, float, float, float]] = deque()
        # 低电量概率静默休整期截止时间戳（0 表示未处于休整期）
        self._low_battery_rest_until_ts: int = 0
        self._ensure_row()

    def _now(self) -> float:
        """返回生产实时时钟，仿真器可通过构造参数注入虚拟时钟。"""

        return float(self._clock())

    def _ensure_row(self) -> None:
        now = int(self._now())
        with self._db.lock, self._db.conn:
            row = self._db.conn.execute("SELECT id FROM global_state WHERE id = 1").fetchone()
            if row is None:
                self._db.conn.execute(
                    """
                    INSERT INTO global_state (
                        id, mood, energy, social_battery, activity_mode,
                        last_active_ts, tomorrow_mood_bias, last_cue_id,
                        owner_signal_note, owner_signal_expires_ts,
                        consecutive_ignored, last_proactive_ts,
                        last_reflection_ts, last_drift_check_ts, updated_at,
                        satiety, last_fed_at, last_food, satiety_updated_at,
                        mood_fast, mood_slow, activity_mode_since
                    ) VALUES (1, ?, 80.0, 80.0, '活跃', 0, 0.0, '', NULL, 0, 0, 0, 0, 0, ?, ?, 0, '', 0, 0.0, ?, ?)
                    """,
                    (
                        self.knobs.mood_baseline,
                        now,
                        _state_math.DEFAULT_SATIETY,
                        self.knobs.mood_baseline,
                        now,
                    ),
                )

    def get_state(self) -> GlobalStateSnapshot:
        with self._db.lock:
            row = self._db.conn.execute("SELECT * FROM global_state WHERE id = 1").fetchone()
        if row is None:
            self._ensure_row()
            return self.get_state()
        keys = set(row.keys())
        return GlobalStateSnapshot(
            mood=float(row["mood"]),
            energy=float(row["energy"]),
            social_battery=float(row["social_battery"]),
            activity_mode=str(row["activity_mode"] or "活跃"),
            last_active_ts=int(row["last_active_ts"] or 0),
            tomorrow_mood_bias=float(row["tomorrow_mood_bias"] or 0.0),
            last_cue_id=str(row["last_cue_id"] or ""),
            owner_signal_note=str(row["owner_signal_note"]) if row["owner_signal_note"] is not None else None,
            owner_signal_expires_ts=int(row["owner_signal_expires_ts"] or 0),
            consecutive_ignored=int(row["consecutive_ignored"] or 0),
            last_proactive_ts=int(row["last_proactive_ts"] or 0),
            last_reflection_ts=int(row["last_reflection_ts"] or 0),
            last_drift_check_ts=int(row["last_drift_check_ts"] or 0),
            updated_at=int(row["updated_at"] or 0),
            satiety=float(row["satiety"]) if "satiety" in keys and row["satiety"] is not None else _state_math.DEFAULT_SATIETY,
            last_fed_at=int(row["last_fed_at"] or 0) if "last_fed_at" in keys else 0,
            last_food=str(row["last_food"] or "") if "last_food" in keys else "",
            satiety_updated_at=int(row["satiety_updated_at"] or 0) if "satiety_updated_at" in keys else 0,
            mood_fast=float(row["mood_fast"]) if "mood_fast" in keys and row["mood_fast"] is not None else 0.0,
            mood_slow=float(row["mood_slow"]) if "mood_slow" in keys and row["mood_slow"] is not None else float(row["mood"]),
            activity_mode_since=int(row["activity_mode_since"] or 0) if "activity_mode_since" in keys else 0,
        )

    @staticmethod
    def get_satiety_label(satiety: float) -> str:
        """映射为中文可读饱食度档位。"""
        return _state_math.get_satiety_label(satiety)

    def is_in_rest_period(self, now_ts: int | None = None) -> bool:
        """判断当前是否处于低电量概率静默休整期内。"""
        ts = int(now_ts if now_ts is not None else self._now())
        return self._low_battery_rest_until_ts > ts

    def _satiety_decay_multiplier(
        self,
        ts: int,
        *,
        local_hour: int | None = None,
        local_minute: int | None = None,
    ) -> float:
        hour = int(local_hour) % 24 if local_hour is not None else datetime.fromtimestamp(ts).hour
        if _state_math.is_in_sleep_hours(hour, self.knobs.sleep_hours):
            return _state_math.SATIETY_SLEEP_DECAY_MULTIPLIER
        if _state_math.is_in_meal_time(ts, local_hour=local_hour, local_minute=local_minute):
            return _state_math.SATIETY_MEAL_DECAY_MULTIPLIER
        return 1.0

    def apply_satiety_decay(
        self,
        st: GlobalStateSnapshot,
        now_ts: int,
        *,
        local_hour: int | None = None,
        local_minute: int | None = None,
    ) -> GlobalStateSnapshot:
        """按休眠(0.35x)/饭点(1.25x)/常规(1.0x)分段系数懒结算饱食度衰减，首次老库升级不倒扣。"""
        ts = int(now_ts)
        if not self.enable_satiety:
            if st.satiety_updated_at <= 0:
                st.satiety_updated_at = ts
            return st

        if st.satiety_updated_at <= 0:
            st.satiety_updated_at = ts
            return st

        if ts <= st.satiety_updated_at:
            return st

        base_rate = max(0.0, float(self.satiety_decay_per_hour))
        if base_rate <= 0.0:
            st.satiety_updated_at = ts
            return st

        total_sec = ts - st.satiety_updated_at
        if local_hour is not None:
            mult = self._satiety_decay_multiplier(
                ts,
                local_hour=local_hour,
                local_minute=local_minute,
            )
            decay = (total_sec / 3600.0) * base_rate * mult
        else:
            # 按 15 分钟分段积分，兼顾跨休眠/跨饭点精度与离线长跨度性能
            capped_sec = min(total_sec, 72 * 3600)
            slice_sec = 900
            cur = st.satiety_updated_at
            end = st.satiety_updated_at + capped_sec
            decay = 0.0
            while cur < end and decay < st.satiety:
                step = min(slice_sec, end - cur)
                mid = cur + step // 2
                mult = self._satiety_decay_multiplier(mid)
                decay += (step / 3600.0) * base_rate * mult
                cur += step

        st.satiety = _state_math._clamp(st.satiety - decay, 0.0, 100.0)
        st.satiety_updated_at = ts
        return st

    def feed(
        self,
        food_name: str,
        satiety_delta: float,
        mood_delta: float,
        session_id: SessionId | str = "",
        now_ts: int | None = None,
        *,
        local_hour: int | None = None,
        local_minute: int | None = None,
    ) -> FeedResult:
        """执行一次本地 0 Token 投喂结算：先衰减、吃撑(>=95)拒绝、情绪增量复用单群时间窗限幅。"""
        ts = int(now_ts if now_ts is not None else self._now())
        clean_food = (food_name or "").strip()[:_state_math.MAX_LAST_FOOD_CHARS] or "神秘小零食"
        hour = int(local_hour) % 24 if local_hour is not None else datetime.fromtimestamp(ts).hour
        state = self.advance_time(
            ts,
            local_hour=hour,
            local_minute=local_minute,
            persist=False,
            update_last_active=False,
        )

        satiety_before = state.satiety
        mood_before = state.mood

        if not self.enable_satiety:
            return FeedResult(
                accepted=False,
                rejected_reason="disabled",
                food_name=clean_food,
                satiety_before=satiety_before,
                satiety_after=state.satiety,
                mood_before=mood_before,
                mood_after=state.mood,
                applied_mood_delta=0.0,
                satiety_label=_state_math.get_satiety_label(state.satiety),
            )

        if state.satiety >= _state_math.SATIETY_FULL_THRESHOLD:
            state.updated_at = ts
            self.save_state(state)
            return FeedResult(
                accepted=False,
                rejected_reason="stuffed",
                food_name=clean_food,
                satiety_before=satiety_before,
                satiety_after=state.satiety,
                mood_before=mood_before,
                mood_after=state.mood,
                applied_mood_delta=0.0,
                satiety_label=_state_math.get_satiety_label(state.satiety),
            )

        raw_mood = float(mood_delta)
        sid = str(session_id or "").strip()
        state.satiety = _state_math._clamp(state.satiety + max(0.0, float(satiety_delta)), 0.0, 100.0)
        rem_fast = self._remaining_fast_window_mood_budget(ts)
        eff_mood = _state_math._clamp(raw_mood, -rem_fast, rem_fast)
        if sid:
            eff_mood, _, _ = self._clamp_group_window_deltas(sid, ts, eff_mood, 0.0, 0.0)
            if not is_private_session_id(sid):
                eff_mood, _, _ = self._clamp_global_window_deltas(ts, eff_mood, 0.0, 0.0)
        else:
            eff_mood = _state_math._clamp(
                eff_mood,
                -_state_math.MAX_GROUP_WINDOW_MOOD_DELTA,
                _state_math.MAX_GROUP_WINDOW_MOOD_DELTA,
            )
        self._record_fast_window_mood_delta(ts, eff_mood)
        prev_fast = state.mood_fast
        state.mood_fast = _state_math._clamp(
            state.mood_fast + eff_mood,
            _state_math.MOOD_FAST_MIN,
            _state_math.MOOD_FAST_MAX,
        )
        state.mood = _state_math.derive_effective_mood(state.mood_slow, state.mood_fast)
        applied_delta = state.mood_fast - prev_fast
        state.last_fed_at = ts
        state.last_food = clean_food
        state.satiety_updated_at = ts
        state.updated_at = ts
        self.save_state(state)

        return FeedResult(
            accepted=True,
            rejected_reason="",
            food_name=clean_food,
            satiety_before=satiety_before,
            satiety_after=state.satiety,
            mood_before=mood_before,
            mood_after=state.mood,
            applied_mood_delta=applied_delta,
            satiety_label=_state_math.get_satiety_label(state.satiety),
        )

    def boost_with_catnip(self, now_ts: int | None = None) -> GlobalStateSnapshot:
        """管理员投喂猫薄荷：瞬间回满精力与社交电量、微幅提振心情并解除低电量休整期。"""
        ts = int(now_ts if now_ts is not None else self._now())
        hour = datetime.fromtimestamp(ts).hour
        state = self.advance_time(ts, local_hour=hour, persist=False, update_last_active=False)
        state.energy = 100.0
        state.social_battery = 100.0
        state.mood_fast = _state_math._clamp(
            state.mood_fast + 10.0,
            _state_math.MOOD_FAST_MIN,
            _state_math.MOOD_FAST_MAX,
        )
        state.mood = _state_math.derive_effective_mood(state.mood_slow, state.mood_fast)
        state.activity_mode = "活跃"
        state.activity_mode_since = ts
        state.last_active_ts = ts
        state.updated_at = ts
        self._low_battery_rest_until_ts = 0
        self.save_state(state)
        return state

    def save_state(self, state: GlobalStateSnapshot) -> None:
        clamped_fast = _state_math._clamp(
            state.mood_fast,
            _state_math.MOOD_FAST_MIN,
            _state_math.MOOD_FAST_MAX,
        )
        clamped_slow = _state_math._clamp(state.mood_slow, 0.0, 100.0)
        clamped_mood = _state_math.derive_effective_mood(clamped_slow, clamped_fast)
        state.mood = clamped_mood
        state.mood_slow = clamped_slow
        state.mood_fast = clamped_fast
        with self._db.lock, self._db.conn:
            self._db.conn.execute(
                """
                UPDATE global_state SET
                    mood = ?,
                    energy = ?,
                    social_battery = ?,
                    activity_mode = ?,
                    last_active_ts = ?,
                    tomorrow_mood_bias = ?,
                    last_cue_id = ?,
                    owner_signal_note = ?,
                    owner_signal_expires_ts = ?,
                    consecutive_ignored = ?,
                    last_proactive_ts = ?,
                    last_reflection_ts = ?,
                    last_drift_check_ts = ?,
                    updated_at = ?,
                    satiety = ?,
                    last_fed_at = ?,
                    last_food = ?,
                    satiety_updated_at = ?,
                    mood_fast = ?,
                    mood_slow = ?,
                    activity_mode_since = ?
                WHERE id = 1
                """,
                (
                    clamped_mood,
                    _state_math._clamp(state.energy, 0.0, 100.0),
                    _state_math._clamp(state.social_battery, 0.0, 100.0),
                    state.activity_mode,
                    int(state.last_active_ts),
                    _state_math._clamp(state.tomorrow_mood_bias, -10.0, 10.0),
                    state.last_cue_id,
                    state.owner_signal_note,
                    int(state.owner_signal_expires_ts),
                    max(0, int(state.consecutive_ignored)),
                    int(state.last_proactive_ts),
                    int(state.last_reflection_ts),
                    int(state.last_drift_check_ts),
                    int(state.updated_at or self._now()),
                    _state_math._clamp(state.satiety, 0.0, 100.0),
                    max(0, int(state.last_fed_at)),
                    (state.last_food or "").strip()[:_state_math.MAX_LAST_FOOD_CHARS],
                    max(0, int(state.satiety_updated_at)),
                    clamped_fast,
                    clamped_slow,
                    max(0, int(state.activity_mode_since)),
                ),
            )

    def reset_consecutive_ignored(self, now_ts: int | None = None) -> None:
        """原子清零连续未回复计数（窄字段更新，绝不覆盖实时数值水位与 updated_at）。"""
        del now_ts
        with self._db.lock, self._db.conn:
            self._db.conn.execute(
                "UPDATE global_state SET consecutive_ignored = 0 WHERE id = 1 AND consecutive_ignored != 0"
            )

    def mark_proactive_evaluated(self, now_ts: int) -> None:
        """原子记录主动分享评估时间戳（窄字段更新，绝不覆盖实时数值水位与 updated_at）。"""
        ts = int(now_ts)
        with self._db.lock, self._db.conn:
            self._db.conn.execute(
                "UPDATE global_state SET last_proactive_ts = ? WHERE id = 1",
                (ts,),
            )

    def increment_consecutive_ignored(self, now_ts: int | None = None) -> None:
        """原子递增连续未回复计数（窄字段更新，绝不覆盖实时数值水位与 updated_at）。"""
        del now_ts
        with self._db.lock, self._db.conn:
            self._db.conn.execute(
                "UPDATE global_state SET consecutive_ignored = MAX(0, consecutive_ignored) + 1 WHERE id = 1"
            )

    def mark_reflection_completed(self, now_ts: int) -> None:
        """原子记录每日反思完成时间戳（窄字段更新，绝不覆盖实时数值水位与 updated_at）。"""
        ts = int(now_ts)
        with self._db.lock, self._db.conn:
            self._db.conn.execute(
                "UPDATE global_state SET last_reflection_ts = ? WHERE id = 1",
                (ts,),
            )

    def mark_drift_check_completed(self, now_ts: int) -> None:
        """原子记录周度漂移检查完成时间戳（窄字段更新，绝不覆盖实时数值水位与 updated_at）。"""
        ts = int(now_ts)
        with self._db.lock, self._db.conn:
            self._db.conn.execute(
                "UPDATE global_state SET last_drift_check_ts = ? WHERE id = 1",
                (ts,),
            )

    def get_affect_flavors(self) -> _affect_flavors.FlavorStateSnapshot:
        """只读加载 `global_state.affect_flavors_json`；损坏 JSON 静默降级为空快照并记脱敏告警。"""
        with self._db.lock:
            row = self._db.conn.execute(
                "SELECT affect_flavors_json FROM global_state WHERE id = 1"
            ).fetchone()
        if row is None:
            self._ensure_row()
            return _affect_flavors.FlavorStateSnapshot()
        raw = row["affect_flavors_json"]
        snapshot, is_corrupt = _affect_flavors.parse_flavor_snapshot_strict(
            raw if isinstance(raw, str) or raw is None else str(raw)
        )
        if is_corrupt:
            logger.warning(
                "global_state.affect_flavors_json 损坏或格式非法，已静默降级为空情绪快照"
            )
            return _affect_flavors.FlavorStateSnapshot()
        return snapshot

    def save_affect_flavors_json(self, payload_json: str) -> bool:
        """窄字段原子更新 `global_state.affect_flavors_json`（严禁覆写其他水位列或 `updated_at`）。"""
        if not isinstance(payload_json, str):
            logger.warning("affect_flavors_json 非字符串，已拒绝落盘")
            return False
        byte_len = len(payload_json.encode("utf-8"))
        if byte_len > _affect_flavors.MAX_AFFECT_JSON_BYTES:
            logger.warning(
                "affect_flavors_json 超过 %d 字节上限（实际 %d 字节），已拒绝落盘",
                _affect_flavors.MAX_AFFECT_JSON_BYTES,
                byte_len,
            )
            return False
        try:
            parsed = json.loads(payload_json)
        except ValueError:
            logger.warning("affect_flavors_json 非合法 JSON，已拒绝落盘")
            return False
        if not isinstance(parsed, dict):
            logger.warning("affect_flavors_json 根节点必须为 JSON 对象，已拒绝落盘")
            return False

        self._ensure_row()
        with self._db.lock, self._db.conn:
            self._db.conn.execute(
                "UPDATE global_state SET affect_flavors_json = ? WHERE id = 1",
                (payload_json,),
            )
        return True

    def save_affect_flavors(self, snapshot: _affect_flavors.FlavorStateSnapshot) -> bool:
        """将 `FlavorStateSnapshot` 序列化并窄字段原子写入 `global_state.affect_flavors_json`。"""
        payload = _affect_flavors.serialize_flavor_snapshot(snapshot)
        return self.save_affect_flavors_json(payload)

    def get_affect_readonly_summary(
        self,
        *,
        now_ts: int | None = None,
        enabled: bool = True,
        offline_gap_detected: bool = False,
    ) -> _affect_flavors.AffectReadonlySummary:
        """返回脱敏只读 `AffectReadonlySummary`（透传本轮 `offline_gap_detected`，绝不写盘）。"""
        ts = int(now_ts if now_ts is not None else self._now())
        snapshot = self.get_affect_flavors()
        return _affect_flavors.build_affect_readonly_summary(
            snapshot,
            now_ts=ts,
            enabled=enabled,
            offline_gap_detected=offline_gap_detected,
        )

    def _apply_activity_mode_update(
        self,
        state: GlobalStateSnapshot,
        *,
        local_hour: int,
        now_ts: int,
    ) -> None:
        ts = int(now_ts)
        next_mode, changed = _state_math.derive_activity_mode_hysteresis(
            state.activity_mode,
            energy=state.energy,
            social_battery=state.social_battery,
            local_hour=local_hour,
            sleep_hours=self.knobs.sleep_hours,
            mode_since_ts=state.activity_mode_since,
            now_ts=ts,
        )
        state.activity_mode = next_mode
        if changed or state.activity_mode_since <= 0:
            state.activity_mode_since = ts

    def advance_time(
        self,
        now_ts: int,
        *,
        local_hour: int | None = None,
        local_minute: int | None = None,
        persist: bool = True,
        update_last_active: bool = True,
    ) -> GlobalStateSnapshot:
        """按经过时间推进指数回弹、静默恢复、休眠恢复与饱食度懒衰减（以 updated_at 为增量结算时钟，杜绝重复计息）。"""
        state = self.get_state()
        hour = int(local_hour) % 24 if local_hour is not None else datetime.fromtimestamp(now_ts).hour

        # 独立时钟结算饱食度衰减（避免与情绪 updated_at 互相干扰）
        self.apply_satiety_decay(
            state,
            now_ts,
            local_hour=local_hour,
            local_minute=local_minute,
        )

        anchor_ts = (
            state.updated_at
            if (state.updated_at > 0 and state.updated_at <= now_ts and state.updated_at >= state.last_active_ts)
            else state.last_active_ts
        )
        if anchor_ts > 0 and state.activity_mode_since > anchor_ts:
            state.activity_mode_since = int(anchor_ts)
        if anchor_ts > 0 and now_ts > anchor_ts:
            step_sec = float(now_ts - anchor_ts)
            step_hours = step_sec / 3600.0
            idle_sec = float(now_ts - state.last_active_ts) if state.last_active_ts > 0 else step_sec

            target_mood = _state_math._clamp(self.knobs.mood_baseline + state.tomorrow_mood_bias, 0.0, 100.0)
            state.mood_fast, state.mood_slow, state.mood = _state_math.advance_dual_scale_mood(
                state.mood_fast,
                state.mood_slow,
                target_mood=target_mood,
                dt_sec=step_sec,
            )

            # 社交电量指数回弹（目标 85，半衰期 ~2h）
            social_decay = math.pow(0.5, step_sec / _state_math.SOCIAL_REBOUND_HALF_LIFE_SECONDS)
            target_social = 85.0
            state.social_battery = _state_math._clamp(
                target_social + (state.social_battery - target_social) * social_decay,
                0.0,
                100.0,
            )

            # 精力恢复：跨度 > 15 分钟且未显式指定 local_hour 时按 15 分钟分段积分（上限 72h），
            # 覆盖跨夜休眠与白天静默混合时段；显式传 local_hour 保持单点兼容路径不变。
            if step_sec > 900.0 and local_hour is None:
                capped_sec = min(int(now_ts - anchor_ts), 72 * 3600)
                slice_sec = 900
                cur = int(anchor_ts)
                end = cur + capped_sec
                daytime_cap = (
                    75.0
                    if (self.enable_satiety and state.satiety < _state_math.SATIETY_HUNGRY_THRESHOLD)
                    else 90.0
                )
                while cur < end and state.energy < 100.0:
                    step = min(slice_sec, end - cur)
                    mid = cur + step // 2
                    slice_hour = datetime.fromtimestamp(mid).hour
                    slice_hours = step / 3600.0
                    if _state_math.is_in_sleep_hours(slice_hour, self.knobs.sleep_hours):
                        state.energy = _state_math._clamp(
                            state.energy + slice_hours * 18.0 * self.knobs.energy_recover_rate,
                            0.0,
                            100.0,
                        )
                    else:
                        slice_idle_sec = (
                            float((cur + step) - state.last_active_ts)
                            if state.last_active_ts > 0
                            else float(step)
                        )
                        if slice_idle_sec >= 300.0 and state.energy < daytime_cap:
                            state.energy = _state_math._clamp(
                                min(
                                    daytime_cap,
                                    state.energy + slice_hours * 5.0 * self.knobs.energy_recover_rate,
                                ),
                                0.0,
                                100.0,
                            )
                    cur += step
            elif _state_math.is_in_sleep_hours(hour, self.knobs.sleep_hours):
                state.energy = _state_math._clamp(
                    state.energy + step_hours * 18.0 * self.knobs.energy_recover_rate,
                    0.0,
                    100.0,
                )
            elif idle_sec >= 300.0:
                energy_cap = 75.0 if (self.enable_satiety and state.satiety < _state_math.SATIETY_HUNGRY_THRESHOLD) else 90.0
                if state.energy < energy_cap:
                    state.energy = _state_math._clamp(
                        min(energy_cap, state.energy + step_hours * 5.0 * self.knobs.energy_recover_rate),
                        0.0,
                        100.0,
                    )
        else:
            state.mood_fast = _state_math._clamp(
                state.mood_fast,
                _state_math.MOOD_FAST_MIN,
                _state_math.MOOD_FAST_MAX,
            )
            state.mood_slow = _state_math._clamp(state.mood_slow, 0.0, 100.0)
            state.mood = _state_math.derive_effective_mood(state.mood_slow, state.mood_fast)

        # 过期低落线索自动清理
        if state.owner_signal_note and state.owner_signal_expires_ts > 0 and now_ts >= state.owner_signal_expires_ts:
            state.owner_signal_note = None
            state.owner_signal_expires_ts = 0

        self._apply_activity_mode_update(state, local_hour=hour, now_ts=now_ts)
        if update_last_active:
            state.last_active_ts = max(state.last_active_ts, int(now_ts))
        state.updated_at = int(now_ts)
        if persist:
            self.save_state(state)
        return state

    def _remaining_fast_window_mood_budget(self, now_ts: int) -> float:
        """全局跨会话 5 分钟快情绪突发窗剩余额度（同时约束多群并发与私聊连发）。"""
        cutoff = int(now_ts) - _state_math.FAST_WINDOW_SECONDS
        while self._fast_mood_window and self._fast_mood_window[0][0] < cutoff:
            self._fast_mood_window.popleft()
        used_mood = sum(abs(item[1]) for item in self._fast_mood_window)
        return max(0.0, _state_math.MAX_FAST_WINDOW_MOOD_DELTA - used_mood)

    def _record_fast_window_mood_delta(self, now_ts: int, eff_mood_delta: float) -> None:
        if eff_mood_delta != 0.0:
            self._fast_mood_window.append((int(now_ts), float(eff_mood_delta)))

    def _clamp_group_window_deltas(
        self,
        session_id: SessionId,
        now_ts: int,
        mood_delta: float,
        social_delta: float,
        energy_delta: float,
    ) -> tuple[float, float, float]:
        """护栏 1：单群 20 分钟滚动时间窗累计拉扯封顶，防刷屏打穿全局水位。"""
        bucket = self._group_windows.setdefault(session_id, deque())
        cutoff = now_ts - _state_math.GROUP_WINDOW_SECONDS
        while bucket and bucket[0][0] < cutoff:
            bucket.popleft()

        used_mood = sum(abs(item[1]) for item in bucket)
        used_social = sum(abs(item[2]) for item in bucket)
        used_energy = sum(abs(item[3]) for item in bucket)

        rem_mood = max(0.0, _state_math.MAX_GROUP_WINDOW_MOOD_DELTA - used_mood)
        rem_social = max(0.0, _state_math.MAX_GROUP_WINDOW_SOCIAL_DELTA - used_social)
        rem_energy = max(0.0, _state_math.MAX_GROUP_WINDOW_ENERGY_DELTA - used_energy)

        eff_mood = _state_math._clamp(mood_delta, -rem_mood, rem_mood)
        eff_social = _state_math._clamp(social_delta, -rem_social, rem_social)
        eff_energy = _state_math._clamp(energy_delta, -rem_energy, rem_energy)

        if eff_mood != 0.0 or eff_social != 0.0 or eff_energy != 0.0:
            bucket.append((now_ts, eff_mood, eff_social, eff_energy))
        return eff_mood, eff_social, eff_energy

    def _clamp_global_window_deltas(
        self,
        now_ts: int,
        mood_delta: float,
        social_delta: float,
        energy_delta: float,
    ) -> tuple[float, float, float]:
        """护栏 1b：全局 20 分钟滚动时间窗累计封顶，防止多活跃群叠加瞬间抽干精力。"""
        cutoff = now_ts - _state_math.GROUP_WINDOW_SECONDS
        while self._global_window and self._global_window[0][0] < cutoff:
            self._global_window.popleft()

        used_mood = sum(abs(item[1]) for item in self._global_window)
        used_social = sum(abs(item[2]) for item in self._global_window)
        used_energy = sum(abs(item[3]) for item in self._global_window)

        rem_mood = max(0.0, _state_math.MAX_GLOBAL_WINDOW_MOOD_DELTA - used_mood)
        rem_social = max(0.0, _state_math.MAX_GLOBAL_WINDOW_SOCIAL_DELTA - used_social)
        rem_energy = max(0.0, _state_math.MAX_GLOBAL_WINDOW_ENERGY_DELTA - used_energy)

        eff_mood = _state_math._clamp(mood_delta, -rem_mood, rem_mood)
        eff_social = _state_math._clamp(social_delta, -rem_social, rem_social)
        eff_energy = _state_math._clamp(energy_delta, -rem_energy, rem_energy)

        if eff_mood != 0.0 or eff_social != 0.0 or eff_energy != 0.0:
            self._global_window.append((now_ts, eff_mood, eff_social, eff_energy))
        return eff_mood, eff_social, eff_energy

    def observe_signal(
        self,
        signal: _state_math.PhysicalSignal,
        *,
        engaged: bool = True,
    ) -> GlobalStateSnapshot:
        """纯本地 0 Token 物理启发采集与状态结算（仅更新水位，不记录跨会话诱因文本）。

        Args:
            signal: 当前会话的物理启发信号。
            engaged: 是否为实际互动（被直呼、私聊或真正准备回复）。
                     为 False（群聊路过围观）时不扣精力、不刷新 `last_active_ts`，
                     避免打断白天的静默恢复。
        """
        hour = signal.resolved_hour()
        state = self.advance_time(
            signal.now_ts,
            local_hour=hour,
            persist=False,
            update_last_active=engaged,
        )

        deltas = _state_math.calculate_signal_deltas(
            signal,
            mood_sensitivity=self.knobs.mood_sensitivity,
            energy_drain_rate=self.knobs.energy_drain_rate,
            sleep_hours=self.knobs.sleep_hours,
            enable_satiety=self.enable_satiety,
            satiety=state.satiety,
            engaged=engaged,
        )
        mood_delta = deltas.mood
        social_delta = deltas.social_battery
        energy_delta = deltas.energy

        # 3. 护栏 1：双尺度先过全局 5m 快窗，群聊再过 20m 单群/全局窗，公域额外叠加阻尼
        is_group = (not signal.is_owner_dm) and (not is_private_session_id(signal.session_id))
        if signal.is_public_channel:
            mood_delta = _state_math._clamp(
                mood_delta,
                -_state_math.PUBLIC_CHANNEL_MOOD_DELTA_CAP,
                _state_math.PUBLIC_CHANNEL_MOOD_DELTA_CAP,
            )
        rem_fast = self._remaining_fast_window_mood_budget(signal.now_ts)
        mood_delta = _state_math._clamp(mood_delta, -rem_fast, rem_fast)
        if is_group:
            mood_delta, social_delta, energy_delta = self._clamp_group_window_deltas(
                signal.session_id,
                signal.now_ts,
                mood_delta,
                social_delta,
                energy_delta,
            )
            mood_delta, social_delta, energy_delta = self._clamp_global_window_deltas(
                signal.now_ts,
                mood_delta,
                social_delta,
                energy_delta,
            )
        if signal.is_public_channel:
            mood_delta = _state_math._clamp(
                mood_delta,
                -_state_math.PUBLIC_CHANNEL_MOOD_DELTA_CAP,
                _state_math.PUBLIC_CHANNEL_MOOD_DELTA_CAP,
            )
        self._record_fast_window_mood_delta(signal.now_ts, mood_delta)
        state.mood_fast = _state_math._clamp(
            state.mood_fast + mood_delta,
            _state_math.MOOD_FAST_MIN,
            _state_math.MOOD_FAST_MAX,
        )
        state.mood = _state_math.derive_effective_mood(state.mood_slow, state.mood_fast)

        state.social_battery = _state_math._clamp(state.social_battery + social_delta, 0.0, 100.0)
        state.energy = _state_math._clamp(state.energy + energy_delta, 0.0, 100.0)
        self._apply_activity_mode_update(state, local_hour=hour, now_ts=signal.now_ts)
        if engaged:
            state.last_active_ts = int(signal.now_ts)
        state.updated_at = int(signal.now_ts)
        self.save_state(state)
        return state

    def evaluate_response_gate(self, signal: _state_math.PhysicalSignal) -> ResponseGateDecision:
        """评估当前状态下的响应门禁与门槛倍率（命令始终放行；低精力/休眠对主人私聊不放宽）。"""
        if signal.is_command:
            return ResponseGateDecision(
                should_respond=True,
                threshold_multiplier=1.0,
                reason="command_bypass",
                bypassed_for_command=True,
            )

        state = self.get_state()
        hour = signal.resolved_hour()
        in_sleep = _state_math.is_in_sleep_hours(hour, self.knobs.sleep_hours) or state.activity_mode == "休眠"
        low_energy = state.energy <= 25.0 or in_sleep
        low_social = state.social_battery <= 35.0

        # 公开渠道在低精力/休眠期直接静默拦截
        if signal.is_public_channel and low_energy:
            return ResponseGateDecision(
                should_respond=False,
                threshold_multiplier=0.0,
                reason="public_sleep_block",
                cooldown_multiplier=3.0,
            )

        # 低电量概率静默休整期（普通群聊生效，主人私聊与指令不受拦截；到期自动解除）
        if not signal.is_owner_dm and not signal.is_public_channel:
            if self._low_battery_rest_until_ts > 0:
                if signal.now_ts < self._low_battery_rest_until_ts:
                    return ResponseGateDecision(
                        should_respond=False,
                        threshold_multiplier=0.0,
                        reason="low_battery_rest_period",
                        cooldown_multiplier=3.0,
                    )
                self._low_battery_rest_until_ts = 0

            min_battery = min(state.social_battery, state.energy)
            if min_battery <= 35.0:
                rest_prob = _state_math._clamp(0.25 + 0.45 * (1.0 - min_battery / 35.0), 0.25, 0.70)
                if self._rng.random() < rest_prob:
                    rest_sec = self._rng.randint(
                        _state_math.LOW_BATTERY_REST_MIN_SECONDS,
                        _state_math.LOW_BATTERY_REST_MAX_SECONDS,
                    )
                    self._low_battery_rest_until_ts = int(signal.now_ts) + rest_sec
                    return ResponseGateDecision(
                        should_respond=False,
                        threshold_multiplier=0.0,
                        reason="low_battery_rest_period",
                        cooldown_multiplier=3.0,
                    )

        # 低精力或休眠期：owner_dm_leniency 不生效
        if low_energy:
            if signal.is_direct_call or signal.is_owner_dm:
                return ResponseGateDecision(
                    should_respond=True,
                    threshold_multiplier=0.2,
                    reason="low_energy_brief_reply",
                    cooldown_multiplier=2.5,
                )
            return ResponseGateDecision(
                should_respond=False,
                threshold_multiplier=0.05,
                reason="low_energy_suppressed",
                cooldown_multiplier=3.0,
            )

        # 低社交电量：普通群聊大幅抑制；主人私聊被动回复按 owner_dm_leniency 放宽
        if low_social:
            if signal.is_owner_dm:
                leniency = _state_math._clamp(self.knobs.owner_dm_leniency, 0.0, 1.0)
                mult = _state_math._clamp(0.45 + 0.55 * leniency, 0.45, 1.0)
                cd_mult = _state_math._clamp(1.6 - 0.6 * leniency, 0.5, 3.0)
                return ResponseGateDecision(
                    should_respond=True,
                    threshold_multiplier=mult,
                    reason="owner_dm_social_leniency",
                    cooldown_multiplier=cd_mult,
                )
            if signal.is_direct_call:
                return ResponseGateDecision(
                    should_respond=True,
                    threshold_multiplier=0.45,
                    reason="low_social_direct_call",
                    cooldown_multiplier=1.8,
                )
            # 群聊非直呼：平滑曲线 + 轻度抖动抑制
            ratio = _state_math._clamp(state.social_battery / 35.0, 0.0, 1.0)
            base_prob = 0.05 + 0.25 * (ratio ** 1.5)
            jitter = self._rng.uniform(-0.04, 0.04)
            eff_prob = _state_math._clamp(base_prob + jitter, 0.02, 0.35)
            cd_mult = _state_math._clamp(2.8 - 1.2 * ratio, 0.5, 3.0)
            return ResponseGateDecision(
                should_respond=self._rng.random() < eff_prob,
                threshold_multiplier=eff_prob,
                reason="low_social_group_suppressed",
                cooldown_multiplier=cd_mult,
            )

        # 常规状态：按能量与社交电量输出平滑倍率，冷却倍率严格钳制在 [0.5, 3.0]
        energy_factor = _state_math._clamp(state.energy / 70.0, 0.5, 1.1)
        social_factor = _state_math._clamp(state.social_battery / 70.0, 0.5, 1.1)
        mult = _state_math._clamp(energy_factor * social_factor, 0.45, 1.2)
        cd_mult = _state_math._clamp(1.0 / max(0.35, mult), 0.5, 3.0)
        return ResponseGateDecision(
            should_respond=True,
            threshold_multiplier=mult,
            reason="normal",
            cooldown_multiplier=cd_mult,
        )

    def merge_slots(self, signal: _state_math.PhysicalSignal, state: GlobalStateSnapshot | None = None) -> _cue_renderer.StateSlots:
        """本地 0 Token 四槽位归并（仅读全局数值水位 + 当前会话物理信号）。"""
        st = state or self.get_state()
        hour = signal.resolved_hour()
        rel_len = signal.relative_length_ratio()
        char_count = signal.resolved_char_count()
        punct = signal.punctuation_density()

        # 1. drain
        in_sleep = _state_math.is_in_sleep_hours(hour, self.knobs.sleep_hours) or st.activity_mode in {"休眠", "犯困"}
        if st.energy <= 25.0 or in_sleep:
            drain = "energy_low"
        elif st.social_battery <= 35.0:
            drain = "social_low"
        elif st.mood <= 38.0:
            drain = "mood_low"
        else:
            drain = "none"

        # 2. relation
        if signal.is_public_channel:
            relation = "public_readonly"
        elif signal.is_owner_dm:
            relation = "owner_dm"
        else:
            relation = "group_normal"

        # 3. reciprocity（owner_signal_note 仅在 relation == "owner_dm" 时生效，过期后窄字段惰性清除）
        if st.owner_signal_note and st.owner_signal_expires_ts > 0 and signal.now_ts >= st.owner_signal_expires_ts:
            st.owner_signal_note = None
            st.owner_signal_expires_ts = 0
            with self._db.lock, self._db.conn:
                self._db.conn.execute(
                    """
                    UPDATE global_state
                    SET owner_signal_note = NULL,
                        owner_signal_expires_ts = 0
                    WHERE id = 1
                      AND owner_signal_expires_ts > 0
                      AND owner_signal_expires_ts <= ?
                    """,
                    (int(signal.now_ts),),
                )

        has_active_signal = bool(st.owner_signal_note) and (
            st.owner_signal_expires_ts == 0 or signal.now_ts < st.owner_signal_expires_ts
        )
        if has_active_signal and relation == "owner_dm" and rel_len <= 0.75:
            reciprocity = "quiet_heavy"
        elif signal.is_reply_or_followup or signal.burst_count >= 2 or rel_len >= 1.4 or punct >= 0.1:
            reciprocity = "warm"
        elif (rel_len <= 0.45 and char_count <= 8) or signal.silence_duration_sec >= 14400.0:
            reciprocity = "cool_short"
        else:
            reciprocity = "normal"

        # 4. impulse
        if signal.interest_hit_score >= 60.0 or st.mood >= 72.0 or (reciprocity == "warm" and st.mood >= 58.0):
            impulse = "high"
        elif st.mood <= 42.0 or st.energy <= 35.0:
            impulse = "low"
        else:
            impulse = "mid"

        return _cue_renderer.StateSlots(
            impulse=impulse,
            drain=drain,
            relation=relation,
            reciprocity=reciprocity,
        )

    def _select_cue_level(self, slots: _cue_renderer.StateSlots, signal: _state_math.PhysicalSignal) -> str:
        return _cue_renderer.select_cue_level(
            slots,
            local_hour=signal.resolved_hour(),
            interest_hit_score=signal.interest_hit_score,
            mild_dissent_level=self.knobs.mild_dissent_level,
        )

    def _resolve_candidates(self, level: str, slots: _cue_renderer.StateSlots) -> list[tuple[str, str]]:
        return _cue_renderer.resolve_cue_candidates(level, slots, cue_overrides=self.cue_overrides)

    def synthesize_tone_cue(
        self,
        signal: _state_math.PhysicalSignal,
        *,
        commit_last_cue: bool = True,
    ) -> _cue_renderer.ToneCueResult:
        """按 P1→P7 优先级合成单条 40 字内态势短句，并执行 last_cue_id 去重。"""
        state = self.get_state()
        self.apply_satiety_decay(state, signal.now_ts, local_hour=signal.local_hour)
        slots = self.merge_slots(signal, state)
        level = self._select_cue_level(slots, signal)
        candidates = self._resolve_candidates(level, slots)

        # 极端饱食度体感融合：仅限非 P1、非公开渠道，且仅在 <20（饿扁了）或 >=95 且刚投喂 30 分钟内生效
        if self.enable_satiety and level != "P1" and slots.relation != "public_readonly":
            if state.satiety < _state_math.SATIETY_HUNGRY_THRESHOLD:
                candidates = [
                    (f"{level}_hungry_v{i + 1}", text[:_cue_renderer.MAX_TONE_CUE_CHARS])
                    for i, text in enumerate(_cue_renderer.SATIETY_HUNGRY_CUES)
                ]
            elif (
                state.satiety >= _state_math.SATIETY_FULL_THRESHOLD
                and state.last_fed_at > 0
                and 0 <= (int(signal.now_ts) - state.last_fed_at) <= _state_math.SATIETY_RECENT_STUFFED_WINDOW_SECONDS
            ):
                candidates = [
                    (f"{level}_stuffed_v{i + 1}", text[:_cue_renderer.MAX_TONE_CUE_CHARS])
                    for i, text in enumerate(_cue_renderer.SATIETY_STUFFED_CUES)
                ]

        result = _cue_renderer.pick_tone_cue(
            level=level,
            slots=slots,
            candidates=candidates,
            last_cue_id=state.last_cue_id,
            rng=self._rng,
        )
        # 仅在真实晚间才允许态势短句提到“偏晚”。人设覆盖池可能沿用旧措辞，
        # 白天渲染时去掉该词，避免 19:03 等正常时段被误导成深夜。
        local_hour = signal.resolved_hour()
        if 5 <= local_hour < 23 and "偏晚" in result.synthesized_tone_cue:
            neutral_cue = result.synthesized_tone_cue.replace("时段偏晚", "").replace("或偏晚", "")
            neutral_cue = neutral_cue.replace("偏晚", "").replace("，，", "，").strip("， ")
            result = replace(result, synthesized_tone_cue=neutral_cue[:_cue_renderer.MAX_TONE_CUE_CHARS])
        if commit_last_cue:
            with self._db.lock, self._db.conn:
                self._db.conn.execute(
                    "UPDATE global_state SET last_cue_id = ? WHERE id = 1",
                    (result.cue_id,),
                )
        return result

    def apply_reflection_calibration(
        self,
        *,
        tomorrow_mood_shift: int,
        owner_signal_note: str | None = None,
        now_ts: int | None = None,
        signal_ttl_hours: int = 30,
    ) -> GlobalStateSnapshot:
        """供 Phase 3 夜间反思调用的慢语义校准接口（窄字段原子更新，离散偏移限幅至 -10..+10）。"""
        ts = int(now_ts if now_ts is not None else self._now())
        shift_clamped = max(-2, min(2, int(tomorrow_mood_shift)))
        bias = _state_math._clamp(shift_clamped * 5.0, -10.0, 10.0)
        if owner_signal_note and owner_signal_note.strip():
            note: str | None = owner_signal_note.strip()[:120]
            expires_ts = ts + max(1, int(signal_ttl_hours)) * 3600
        else:
            note = None
            expires_ts = 0
        with self._db.lock, self._db.conn:
            self._db.conn.execute(
                """
                UPDATE global_state SET
                    tomorrow_mood_bias = ?,
                    owner_signal_note = ?,
                    owner_signal_expires_ts = ?,
                    last_reflection_ts = ?
                WHERE id = 1
                """,
                (bias, note, expires_ts, ts),
            )
        return self.get_state()
