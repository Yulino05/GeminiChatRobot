"""MUAI Phase 1：全局单一状态机、纯本地 0 Token 物理启发、P1–P7 张力短句与动静分离模板渲染。

工程职责（对应架构分层）：
- 本地确定性代码负责物理信号采集、单群时间窗限幅、微步长快回弹、响应门槛仲裁与 P1–P7 短句合成；
- 只向云端模型传递结算后的单一 40 字内态势短句（无心理学术语、无数字分值、无跨会话诱因泄漏）；
- 固定前缀与动态尾部严格分离，保障固定前缀跨轮字节级一致以命中前缀缓存。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
import math
from pathlib import Path
import random
import time
from typing import Sequence

from core.identifiers import SessionId, UserId, is_private_session_id
from core.memory.database import SQLiteDatabase
from core.memory.models import TimelineEvent
from core.persona.instance_manager import PresetData, PresetKnobs

# === 状态机与护栏常数 ===
# 情绪与社交电量向基线回弹的半衰期（秒，约 2 小时，落于 1–3 小时区间）
MOOD_REBOUND_HALF_LIFE_SECONDS: float = 7200.0
SOCIAL_REBOUND_HALF_LIFE_SECONDS: float = 7200.0
# 单群时间窗限幅窗口长度（秒，20 分钟，落于 15–30 分钟区间）
GROUP_WINDOW_SECONDS: int = 1200
# 单群在单个时间窗内对全局水位的累计最大拉扯幅度
MAX_GROUP_WINDOW_MOOD_DELTA: float = 10.0
MAX_GROUP_WINDOW_SOCIAL_DELTA: float = 15.0
MAX_GROUP_WINDOW_ENERGY_DELTA: float = 10.0
# 全局（跨所有群叠加）在单个 20 分钟时间窗内的累计最大拉扯封顶（防止多活跃群瞬间抽干精力）
MAX_GLOBAL_WINDOW_MOOD_DELTA: float = 15.0
MAX_GLOBAL_WINDOW_SOCIAL_DELTA: float = 22.0
MAX_GLOBAL_WINDOW_ENERGY_DELTA: float = 14.0
# 单条态势短句最大字符数红线
MAX_TONE_CUE_CHARS: int = 40
# 饱食度生理维度常数
DEFAULT_SATIETY: float = 70.0
DEFAULT_SATIETY_DECAY_PER_HOUR: float = 8.0
SATIETY_HUNGRY_THRESHOLD: float = 20.0
SATIETY_SLIGHTLY_HUNGRY_THRESHOLD: float = 35.0
SATIETY_COMFORT_MAX: float = 85.0
SATIETY_FULL_THRESHOLD: float = 95.0
SATIETY_RECENT_STUFFED_WINDOW_SECONDS: int = 1800
MAX_LAST_FOOD_CHARS: int = 24
SATIETY_SLEEP_DECAY_MULTIPLIER: float = 0.35
SATIETY_MEAL_DECAY_MULTIPLIER: float = 1.25
# 饭点时间窗（左闭右开，单位：当天分钟数）：07:00-09:00, 11:30-13:30, 17:30-20:00
_MEAL_TIME_WINDOWS_MINUTES: tuple[tuple[int, int], ...] = (
    (7 * 60, 9 * 60),
    (11 * 60 + 30, 13 * 60 + 30),
    (17 * 60 + 30, 20 * 60),
)
# 低电量概率静默休整期时长范围（秒，5–15 分钟，恰好配合 5 分钟白天静默回血）
LOW_BATTERY_REST_MIN_SECONDS: int = 300
LOW_BATTERY_REST_MAX_SECONDS: int = 900
# 公开只读渠道允许输出的张力档位白名单
PUBLIC_ALLOWED_CUE_LEVELS: frozenset[str] = frozenset({"P3", "P5", "P7"})

# 极弱兜底正负词（仅作最弱权重兜底，不主导状态）
_WEAK_POSITIVE_WORDS: tuple[str, ...] = ("哈哈", "笑死", "好耶", "太棒", "厉害", "谢谢", "开心", "赞")
_WEAK_NEGATIVE_WORDS: tuple[str, ...] = ("难受", "崩溃", "破防", "好累", "烦死", "无语", "惨", "寄了")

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
        "对这事其实挺来劲，但眼下对面兴致一般或时段偏晚，收住半句别硬聊",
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


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


def is_in_sleep_hours(local_hour: int, sleep_hours: tuple[int, int]) -> bool:
    """判断本地小时是否落在左闭右开休眠时段 `[start, end)` 内（支持跨午夜）。"""
    h = int(local_hour) % 24
    start, end = int(sleep_hours[0]) % 24, int(sleep_hours[1]) % 24
    if start == end:
        return False
    if start < end:
        return start <= h < end
    return h >= start or h < end


def is_in_meal_time(
    now_ts: int,
    *,
    local_hour: int | None = None,
    local_minute: int | None = None,
) -> bool:
    """判断当前本地时间是否落在三餐饭点窗口（07:00-09:00 / 11:30-13:30 / 17:30-20:00）。"""
    if local_hour is not None:
        h = int(local_hour) % 24
        m = int(local_minute or 0) % 60
    else:
        dt = datetime.fromtimestamp(now_ts)
        h, m = dt.hour, dt.minute
    minutes = h * 60 + m
    return any(start <= minutes < end for start, end in _MEAL_TIME_WINDOWS_MINUTES)


def get_satiety_label(satiety: float) -> str:
    """将饱食度数值映射为中文可读档位。"""
    val = _clamp(satiety, 0.0, 100.0)
    if val < SATIETY_HUNGRY_THRESHOLD:
        return "饿扁了"
    if val < SATIETY_SLIGHTLY_HUNGRY_THRESHOLD:
        return "有点饿"
    if val <= SATIETY_COMFORT_MAX:
        return "刚好"
    if val < SATIETY_FULL_THRESHOLD:
        return "吃饱了"
    return "吃撑了"


def _derive_activity_mode(
    energy: float,
    social_battery: float,
    local_hour: int,
    sleep_hours: tuple[int, int],
) -> str:
    if is_in_sleep_hours(local_hour, sleep_hours) or energy <= 20.0:
        return "休眠"
    if energy <= 35.0:
        return "犯困"
    if social_battery <= 35.0 or energy <= 55.0:
        return "摸鱼"
    return "活跃"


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
    satiety: float = DEFAULT_SATIETY
    last_fed_at: int = 0
    last_food: str = ""
    satiety_updated_at: int = 0


@dataclass(frozen=True)
class FeedResult:
    """单次投喂结算结果。"""

    accepted: bool
    rejected_reason: str = ""
    food_name: str = ""
    satiety_before: float = DEFAULT_SATIETY
    satiety_after: float = DEFAULT_SATIETY
    mood_before: float = 60.0
    mood_after: float = 60.0
    applied_mood_delta: float = 0.0
    satiety_label: str = "刚好"


@dataclass(frozen=True)
class PhysicalSignal:
    """纯本地 0 Token 物理启发输入信号（仅限当前会话，不透传跨会话诱因）。"""

    session_id: SessionId
    user_id: UserId
    text: str
    now_ts: int
    local_hour: int | None = None
    reply_interval_sec: float | None = None
    burst_count: int = 1
    silence_duration_sec: float = 0.0
    char_count: int | None = None
    sender_avg_chars: float = 20.0
    image_or_sticker_ratio: float = 0.0
    is_reply_or_followup: bool = False
    interest_hit_score: float = 0.0
    is_owner_dm: bool = False
    is_public_channel: bool = False
    is_direct_call: bool = False
    is_command: bool = False

    def resolved_hour(self) -> int:
        if self.local_hour is not None:
            return int(self.local_hour) % 24
        return datetime.fromtimestamp(self.now_ts).hour

    def resolved_char_count(self) -> int:
        if self.char_count is not None:
            return max(0, int(self.char_count))
        return len((self.text or "").strip())

    def relative_length_ratio(self) -> float:
        avg = max(1.0, float(self.sender_avg_chars or 20.0))
        return self.resolved_char_count() / avg

    def punctuation_density(self) -> float:
        text = (self.text or "").strip()
        if not text:
            return 0.0
        marks = sum(text.count(ch) for ch in ("!", "！", "?", "？"))
        return marks / max(1, len(text))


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
        enable_satiety: bool = True,
        satiety_decay_per_hour: float = DEFAULT_SATIETY_DECAY_PER_HOUR,
    ) -> None:
        self._db = db
        self.knobs = knobs or PresetKnobs()
        self.cue_overrides = dict(cue_overrides or {})
        self._rng = rng or random.Random()
        self.enable_satiety: bool = bool(enable_satiety)
        self.satiety_decay_per_hour: float = max(0.0, float(satiety_decay_per_hour))
        # 单群时间窗累计器：session_id -> deque[(ts, mood_delta, social_delta, energy_delta)]
        self._group_windows: dict[SessionId, deque[tuple[int, float, float, float]]] = {}
        # 全局时间窗累计器（防多群叠加抽干精力）
        self._global_window: deque[tuple[int, float, float, float]] = deque()
        # 低电量概率静默休整期截止时间戳（0 表示未处于休整期）
        self._low_battery_rest_until_ts: int = 0
        self._ensure_row()

    def _ensure_row(self) -> None:
        now = int(time.time())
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
                        satiety, last_fed_at, last_food, satiety_updated_at
                    ) VALUES (1, ?, 80.0, 80.0, '活跃', 0, 0.0, '', NULL, 0, 0, 0, 0, 0, ?, ?, 0, '', 0)
                    """,
                    (self.knobs.mood_baseline, now, DEFAULT_SATIETY),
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
            satiety=float(row["satiety"]) if "satiety" in keys and row["satiety"] is not None else DEFAULT_SATIETY,
            last_fed_at=int(row["last_fed_at"] or 0) if "last_fed_at" in keys else 0,
            last_food=str(row["last_food"] or "") if "last_food" in keys else "",
            satiety_updated_at=int(row["satiety_updated_at"] or 0) if "satiety_updated_at" in keys else 0,
        )

    @staticmethod
    def get_satiety_label(satiety: float) -> str:
        """映射为中文可读饱食度档位。"""
        return get_satiety_label(satiety)

    def is_in_rest_period(self, now_ts: int | None = None) -> bool:
        """判断当前是否处于低电量概率静默休整期内。"""
        ts = int(now_ts if now_ts is not None else time.time())
        return self._low_battery_rest_until_ts > ts

    def _satiety_decay_multiplier(
        self,
        ts: int,
        *,
        local_hour: int | None = None,
        local_minute: int | None = None,
    ) -> float:
        hour = int(local_hour) % 24 if local_hour is not None else datetime.fromtimestamp(ts).hour
        if is_in_sleep_hours(hour, self.knobs.sleep_hours):
            return SATIETY_SLEEP_DECAY_MULTIPLIER
        if is_in_meal_time(ts, local_hour=local_hour, local_minute=local_minute):
            return SATIETY_MEAL_DECAY_MULTIPLIER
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

        st.satiety = _clamp(st.satiety - decay, 0.0, 100.0)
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
        ts = int(now_ts if now_ts is not None else time.time())
        clean_food = (food_name or "").strip()[:MAX_LAST_FOOD_CHARS] or "神秘小零食"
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
                satiety_label=get_satiety_label(state.satiety),
            )

        if state.satiety >= SATIETY_FULL_THRESHOLD:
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
                satiety_label=get_satiety_label(state.satiety),
            )

        raw_mood = float(mood_delta)
        sid = str(session_id or "").strip()
        if sid:
            eff_mood, _, _ = self._clamp_group_window_deltas(sid, ts, raw_mood, 0.0, 0.0)
            if not is_private_session_id(sid):
                eff_mood, _, _ = self._clamp_global_window_deltas(ts, eff_mood, 0.0, 0.0)
        else:
            eff_mood = _clamp(raw_mood, -MAX_GROUP_WINDOW_MOOD_DELTA, MAX_GROUP_WINDOW_MOOD_DELTA)

        state.satiety = _clamp(state.satiety + max(0.0, float(satiety_delta)), 0.0, 100.0)
        state.mood = _clamp(state.mood + eff_mood, 0.0, 100.0)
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
            applied_mood_delta=eff_mood,
            satiety_label=get_satiety_label(state.satiety),
        )

    def boost_with_catnip(self, now_ts: int | None = None) -> GlobalStateSnapshot:
        """管理员投喂猫薄荷：瞬间回满精力与社交电量、微幅提振心情并解除低电量休整期。"""
        ts = int(now_ts if now_ts is not None else time.time())
        hour = datetime.fromtimestamp(ts).hour
        state = self.advance_time(ts, local_hour=hour, persist=False, update_last_active=False)
        state.energy = 100.0
        state.social_battery = 100.0
        state.mood = _clamp(state.mood + 10.0, 0.0, 100.0)
        state.activity_mode = "活跃"
        state.last_active_ts = ts
        state.updated_at = ts
        self._low_battery_rest_until_ts = 0
        self.save_state(state)
        return state

    def save_state(self, state: GlobalStateSnapshot) -> None:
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
                    satiety_updated_at = ?
                WHERE id = 1
                """,
                (
                    _clamp(state.mood, 0.0, 100.0),
                    _clamp(state.energy, 0.0, 100.0),
                    _clamp(state.social_battery, 0.0, 100.0),
                    state.activity_mode,
                    int(state.last_active_ts),
                    _clamp(state.tomorrow_mood_bias, -10.0, 10.0),
                    state.last_cue_id,
                    state.owner_signal_note,
                    int(state.owner_signal_expires_ts),
                    max(0, int(state.consecutive_ignored)),
                    int(state.last_proactive_ts),
                    int(state.last_reflection_ts),
                    int(state.last_drift_check_ts),
                    int(state.updated_at or time.time()),
                    _clamp(state.satiety, 0.0, 100.0),
                    max(0, int(state.last_fed_at)),
                    (state.last_food or "").strip()[:MAX_LAST_FOOD_CHARS],
                    max(0, int(state.satiety_updated_at)),
                ),
            )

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
        if anchor_ts > 0 and now_ts > anchor_ts:
            step_sec = float(now_ts - anchor_ts)
            step_hours = step_sec / 3600.0
            idle_sec = float(now_ts - state.last_active_ts) if state.last_active_ts > 0 else step_sec

            # 情绪向 (mood_baseline + tomorrow_mood_bias) 指数回弹，半衰期 ~2h
            target_mood = _clamp(self.knobs.mood_baseline + state.tomorrow_mood_bias, 0.0, 100.0)
            mood_decay = math.pow(0.5, step_sec / MOOD_REBOUND_HALF_LIFE_SECONDS)
            state.mood = _clamp(target_mood + (state.mood - target_mood) * mood_decay, 0.0, 100.0)

            # 社交电量指数回弹（目标 85，半衰期 ~2h）
            social_decay = math.pow(0.5, step_sec / SOCIAL_REBOUND_HALF_LIFE_SECONDS)
            target_social = 85.0
            state.social_battery = _clamp(
                target_social + (state.social_battery - target_social) * social_decay,
                0.0,
                100.0,
            )

            # 精力恢复：休眠时段快速恢复（+18/h），白天距上次实际互动静默 >= 5 分钟缓慢恢复（+5/h，上限 90；饿扁了轻微压低至 75）
            if is_in_sleep_hours(hour, self.knobs.sleep_hours):
                state.energy = _clamp(
                    state.energy + step_hours * 18.0 * self.knobs.energy_recover_rate,
                    0.0,
                    100.0,
                )
            elif idle_sec >= 300.0:
                energy_cap = 75.0 if (self.enable_satiety and state.satiety < SATIETY_HUNGRY_THRESHOLD) else 90.0
                if state.energy < energy_cap:
                    state.energy = _clamp(
                        min(energy_cap, state.energy + step_hours * 5.0 * self.knobs.energy_recover_rate),
                        0.0,
                        100.0,
                    )

        # 过期低落线索自动清理
        if state.owner_signal_note and state.owner_signal_expires_ts > 0 and now_ts >= state.owner_signal_expires_ts:
            state.owner_signal_note = None
            state.owner_signal_expires_ts = 0

        state.activity_mode = _derive_activity_mode(
            state.energy,
            state.social_battery,
            hour,
            self.knobs.sleep_hours,
        )
        if update_last_active:
            state.last_active_ts = max(state.last_active_ts, int(now_ts))
        state.updated_at = int(now_ts)
        if persist:
            self.save_state(state)
        return state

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
        cutoff = now_ts - GROUP_WINDOW_SECONDS
        while bucket and bucket[0][0] < cutoff:
            bucket.popleft()

        used_mood = sum(abs(item[1]) for item in bucket)
        used_social = sum(abs(item[2]) for item in bucket)
        used_energy = sum(abs(item[3]) for item in bucket)

        rem_mood = max(0.0, MAX_GROUP_WINDOW_MOOD_DELTA - used_mood)
        rem_social = max(0.0, MAX_GROUP_WINDOW_SOCIAL_DELTA - used_social)
        rem_energy = max(0.0, MAX_GROUP_WINDOW_ENERGY_DELTA - used_energy)

        eff_mood = _clamp(mood_delta, -rem_mood, rem_mood)
        eff_social = _clamp(social_delta, -rem_social, rem_social)
        eff_energy = _clamp(energy_delta, -rem_energy, rem_energy)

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
        cutoff = now_ts - GROUP_WINDOW_SECONDS
        while self._global_window and self._global_window[0][0] < cutoff:
            self._global_window.popleft()

        used_mood = sum(abs(item[1]) for item in self._global_window)
        used_social = sum(abs(item[2]) for item in self._global_window)
        used_energy = sum(abs(item[3]) for item in self._global_window)

        rem_mood = max(0.0, MAX_GLOBAL_WINDOW_MOOD_DELTA - used_mood)
        rem_social = max(0.0, MAX_GLOBAL_WINDOW_SOCIAL_DELTA - used_social)
        rem_energy = max(0.0, MAX_GLOBAL_WINDOW_ENERGY_DELTA - used_energy)

        eff_mood = _clamp(mood_delta, -rem_mood, rem_mood)
        eff_social = _clamp(social_delta, -rem_social, rem_social)
        eff_energy = _clamp(energy_delta, -rem_energy, rem_energy)

        if eff_mood != 0.0 or eff_social != 0.0 or eff_energy != 0.0:
            self._global_window.append((now_ts, eff_mood, eff_social, eff_energy))
        return eff_mood, eff_social, eff_energy

    def observe_signal(
        self,
        signal: PhysicalSignal,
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

        rel_len = signal.relative_length_ratio()
        punct = signal.punctuation_density()
        text = (signal.text or "").strip()

        # 1. 微步长情绪扰动
        raw_mood_delta = 0.0
        if signal.interest_hit_score >= 60.0:
            raw_mood_delta += 2.2
        if signal.is_reply_or_followup or rel_len >= 1.4:
            raw_mood_delta += 0.8
        if punct >= 0.12:
            raw_mood_delta += 0.5
        if signal.image_or_sticker_ratio >= 0.5:
            raw_mood_delta += 0.4
        if signal.burst_count >= 4 and not signal.is_owner_dm:
            raw_mood_delta -= 0.6

        # 关键词表仅作最弱权重兜底
        if any(w in text for w in _WEAK_POSITIVE_WORDS):
            raw_mood_delta += 0.4
        if any(w in text for w in _WEAK_NEGATIVE_WORDS):
            raw_mood_delta -= 0.7

        # 极度饥饿（satiety < 20）时微幅拉低心情与精力感（受既有限幅护栏保护）
        is_starving = self.enable_satiety and state.satiety < SATIETY_HUNGRY_THRESHOLD
        if is_starving:
            raw_mood_delta -= 0.4

        mood_delta = _clamp(raw_mood_delta * self.knobs.mood_sensitivity, -3.5, 3.5)

        # 2. 社交电量与精力微步长消耗（路过围观不扣精力与社交电量）
        if engaged:
            social_drain = 0.8 + 0.35 * min(4, max(0, signal.burst_count - 1))
            if signal.is_owner_dm:
                social_drain *= 0.45
            social_delta = -social_drain

            energy_drain = (0.45 + 0.15 * min(3, max(0, signal.burst_count - 1))) * self.knobs.energy_drain_rate
            if is_starving:
                energy_drain += 0.25
            if is_in_sleep_hours(hour, self.knobs.sleep_hours):
                energy_drain *= 1.4
            energy_delta = -energy_drain
        else:
            social_delta = 0.0
            energy_delta = 0.0

        # 3. 护栏 1：群聊施加单群时间窗累计限幅 + 全局时间窗累计封顶
        is_group = (not signal.is_owner_dm) and (not is_private_session_id(signal.session_id))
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

        state.mood = _clamp(state.mood + mood_delta, 0.0, 100.0)
        state.social_battery = _clamp(state.social_battery + social_delta, 0.0, 100.0)
        state.energy = _clamp(state.energy + energy_delta, 0.0, 100.0)
        state.activity_mode = _derive_activity_mode(
            state.energy,
            state.social_battery,
            hour,
            self.knobs.sleep_hours,
        )
        if engaged:
            state.last_active_ts = int(signal.now_ts)
        state.updated_at = int(signal.now_ts)
        self.save_state(state)
        return state

    def evaluate_response_gate(self, signal: PhysicalSignal) -> ResponseGateDecision:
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
        in_sleep = is_in_sleep_hours(hour, self.knobs.sleep_hours) or state.activity_mode == "休眠"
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
                rest_prob = _clamp(0.25 + 0.45 * (1.0 - min_battery / 35.0), 0.25, 0.70)
                if self._rng.random() < rest_prob:
                    rest_sec = self._rng.randint(
                        LOW_BATTERY_REST_MIN_SECONDS,
                        LOW_BATTERY_REST_MAX_SECONDS,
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
                leniency = _clamp(self.knobs.owner_dm_leniency, 0.0, 1.0)
                mult = _clamp(0.45 + 0.55 * leniency, 0.45, 1.0)
                cd_mult = _clamp(1.6 - 0.6 * leniency, 0.5, 3.0)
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
            ratio = _clamp(state.social_battery / 35.0, 0.0, 1.0)
            base_prob = 0.05 + 0.25 * (ratio ** 1.5)
            jitter = self._rng.uniform(-0.04, 0.04)
            eff_prob = _clamp(base_prob + jitter, 0.02, 0.35)
            cd_mult = _clamp(2.8 - 1.2 * ratio, 0.5, 3.0)
            return ResponseGateDecision(
                should_respond=self._rng.random() < eff_prob,
                threshold_multiplier=eff_prob,
                reason="low_social_group_suppressed",
                cooldown_multiplier=cd_mult,
            )

        # 常规状态：按能量与社交电量输出平滑倍率，冷却倍率严格钳制在 [0.5, 3.0]
        energy_factor = _clamp(state.energy / 70.0, 0.5, 1.1)
        social_factor = _clamp(state.social_battery / 70.0, 0.5, 1.1)
        mult = _clamp(energy_factor * social_factor, 0.45, 1.2)
        cd_mult = _clamp(1.0 / max(0.35, mult), 0.5, 3.0)
        return ResponseGateDecision(
            should_respond=True,
            threshold_multiplier=mult,
            reason="normal",
            cooldown_multiplier=cd_mult,
        )

    def merge_slots(self, signal: PhysicalSignal, state: GlobalStateSnapshot | None = None) -> StateSlots:
        """本地 0 Token 四槽位归并（仅读全局数值水位 + 当前会话物理信号）。"""
        st = state or self.get_state()
        hour = signal.resolved_hour()
        rel_len = signal.relative_length_ratio()
        char_count = signal.resolved_char_count()
        punct = signal.punctuation_density()

        # 1. drain
        in_sleep = is_in_sleep_hours(hour, self.knobs.sleep_hours) or st.activity_mode in {"休眠", "犯困"}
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

        # 3. reciprocity（owner_signal_note 仅在 relation == "owner_dm" 时生效，过期后惰性清除）
        if st.owner_signal_note and st.owner_signal_expires_ts > 0 and signal.now_ts >= st.owner_signal_expires_ts:
            st.owner_signal_note = None
            st.owner_signal_expires_ts = 0
            st.updated_at = int(signal.now_ts)
            self.save_state(st)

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

        return StateSlots(
            impulse=impulse,
            drain=drain,
            relation=relation,
            reciprocity=reciprocity,
        )

    def _select_cue_level(self, slots: StateSlots, signal: PhysicalSignal) -> str:
        hour = signal.resolved_hour()
        is_late_night = hour >= 23 or hour < 5

        if slots.relation == "public_readonly":
            # 公开只读渠道仅允许 P3 / P5 / P7
            if slots.impulse == "high" and (
                slots.drain == "social_low" or slots.reciprocity == "cool_short" or is_late_night
            ):
                return "P3"
            if signal.interest_hit_score >= 60.0 and self.knobs.mild_dissent_level >= 0.35:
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
        if signal.interest_hit_score >= 60.0 and self.knobs.mild_dissent_level >= 0.35:
            return "P5"
        if slots.reciprocity == "quiet_heavy":
            return "P6"
        return "P7"

    def _resolve_candidates(self, level: str, slots: StateSlots) -> list[tuple[str, str]]:
        # 公开渠道始终使用中性默认池，避免带入私交/熟人变体
        if slots.relation == "public_readonly":
            raw_pool = DEFAULT_CUE_POOL.get(level, DEFAULT_CUE_POOL["P7"])
            return [(f"{level}_pub_v{i + 1}", text[:MAX_TONE_CUE_CHARS]) for i, text in enumerate(raw_pool)]

        override = self.cue_overrides.get(level)
        raw_pool = override if override else DEFAULT_CUE_POOL.get(level, DEFAULT_CUE_POOL["P7"])
        candidates = [(f"{level}_v{i + 1}", text[:MAX_TONE_CUE_CHARS]) for i, text in enumerate(raw_pool)]

        # 低电量群聊偶发漏过 P7 时追加简短变体
        if level == "P7" and slots.relation == "group_normal" and slots.drain == "social_low":
            candidates.append(("P7_low_social_v1", DEFAULT_P7_LOW_SOCIAL_GROUP_CUE))
        return candidates

    def synthesize_tone_cue(
        self,
        signal: PhysicalSignal,
        *,
        commit_last_cue: bool = True,
    ) -> ToneCueResult:
        """按 P1→P7 优先级合成单条 40 字内态势短句，并执行 last_cue_id 去重。"""
        state = self.get_state()
        self.apply_satiety_decay(state, signal.now_ts, local_hour=signal.local_hour)
        slots = self.merge_slots(signal, state)
        level = self._select_cue_level(slots, signal)
        candidates = self._resolve_candidates(level, slots)

        # 极端饱食度体感融合：仅限非 P1、非公开渠道，且仅在 <20（饿扁了）或 >=95 且刚投喂 30 分钟内生效
        if self.enable_satiety and level != "P1" and slots.relation != "public_readonly":
            if state.satiety < SATIETY_HUNGRY_THRESHOLD:
                candidates = [
                    (f"{level}_hungry_v{i + 1}", text[:MAX_TONE_CUE_CHARS])
                    for i, text in enumerate(SATIETY_HUNGRY_CUES)
                ]
            elif (
                state.satiety >= SATIETY_FULL_THRESHOLD
                and state.last_fed_at > 0
                and 0 <= (int(signal.now_ts) - state.last_fed_at) <= SATIETY_RECENT_STUFFED_WINDOW_SECONDS
            ):
                candidates = [
                    (f"{level}_stuffed_v{i + 1}", text[:MAX_TONE_CUE_CHARS])
                    for i, text in enumerate(SATIETY_STUFFED_CUES)
                ]

        # 防复读：若上一轮命中同一模板 ID 且同档位有其他变体，排除上一轮 ID
        pool = [item for item in candidates if item[0] != state.last_cue_id] or candidates
        cue_id, cue_text = self._rng.choice(pool)
        cue_text = cue_text[:MAX_TONE_CUE_CHARS]
        tendency = DEFAULT_TENDENCY_MAP.get(level, DEFAULT_TENDENCY_MAP["P7"])

        if commit_last_cue:
            state.last_cue_id = cue_id
            state.updated_at = int(signal.now_ts)
            self.save_state(state)

        return ToneCueResult(
            level=level,
            cue_id=cue_id,
            synthesized_tone_cue=cue_text,
            length_and_energy_tendency=tendency,
            slots=slots,
        )

    def apply_reflection_calibration(
        self,
        *,
        tomorrow_mood_shift: int,
        owner_signal_note: str | None = None,
        now_ts: int | None = None,
        signal_ttl_hours: int = 30,
    ) -> GlobalStateSnapshot:
        """供 Phase 3 夜间反思调用的慢语义校准接口（离散偏移限幅至 -10..+10）。"""
        ts = int(now_ts if now_ts is not None else time.time())
        state = self.get_state()
        shift_clamped = max(-2, min(2, int(tomorrow_mood_shift)))
        state.tomorrow_mood_bias = _clamp(shift_clamped * 5.0, -10.0, 10.0)
        if owner_signal_note and owner_signal_note.strip():
            state.owner_signal_note = owner_signal_note.strip()[:120]
            state.owner_signal_expires_ts = ts + max(1, int(signal_ttl_hours)) * 3600
        else:
            state.owner_signal_note = None
            state.owner_signal_expires_ts = 0
        state.last_reflection_ts = ts
        state.updated_at = ts
        self.save_state(state)
        return state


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
    ) -> str:
        """渲染紧贴最新一条消息前的动态尾部（公开渠道物理剔除私密/非公开事件）。"""
        _, dynamic_tpl = self._load_sections()
        safe_events: list[str] = []
        for ev in recent_events:
            if is_public_channel and ev.sanitized_source_platform != "public":
                continue
            summary = (ev.first_person_summary or "").strip()
            if summary:
                safe_events.append(summary[:40])
            if len(safe_events) >= 2:
                break

        events_text = "；".join(safe_events) if safe_events else "无"
        return (
            dynamic_tpl.replace("{{synthesized_tone_cue}}", cue.synthesized_tone_cue)
            .replace("{{length_and_energy_tendency}}", cue.length_and_energy_tendency)
            .replace("{{optional_1_or_2_short_events_or_none}}", events_text)
            .strip()
        )
