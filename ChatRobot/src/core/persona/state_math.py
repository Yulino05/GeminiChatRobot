"""人格状态机的纯计算与物理信号值对象。

本模块不读写 SQLite，也不保存全局状态。它只提供确定性的时间、饱食度、
快慢双尺度情绪、施密特迟滞活动模式和物理信号增量计算，``StateEngine`` 负责持久化与时间窗编排。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from core.identifiers import SessionId, UserId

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

# === v0.6.3 双尺度情绪与施密特迟滞常数 ===
MOOD_FAST_MIN: float = -20.0
MOOD_FAST_MAX: float = 20.0
TAU_FAST_SECONDS: float = 1500.0
TAU_SLOW_SECONDS: float = 21600.0
SLOW_COUPLING_ALPHA: float = 0.20
FAST_WINDOW_SECONDS: int = 300
MAX_FAST_WINDOW_MOOD_DELTA: float = 12.0
PUBLIC_CHANNEL_MOOD_DELTA_CAP: float = 1.5
HYSTERESIS_MIN_REST_SECONDS: int = 1800

# 极弱兜底正负词（仅作最弱权重兜底，不主导状态）
_WEAK_POSITIVE_WORDS: tuple[str, ...] = (
    "哈哈",
    "笑死",
    "好耶",
    "太棒",
    "厉害",
    "谢谢",
    "开心",
    "赞",
)
_WEAK_NEGATIVE_WORDS: tuple[str, ...] = (
    "难受",
    "崩溃",
    "破防",
    "好累",
    "烦死",
    "无语",
    "惨",
    "寄了",
)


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


def derive_effective_mood(mood_slow: float, mood_fast: float) -> float:
    """将慢心境水位与快情绪偏移合成为有效心境（钳制于 `[0.0, 100.0]`）。"""
    return _clamp(float(mood_slow) + float(mood_fast), 0.0, 100.0)


def advance_dual_scale_mood(
    mood_fast: float,
    mood_slow: float,
    *,
    target_mood: float,
    dt_sec: float,
) -> tuple[float, float, float]:
    """按连续时间推进快情绪指数衰减与慢心境 OU 回归，返回 `(mood_fast', mood_slow', mood_eff')`。"""
    e_fast = _clamp(mood_fast, MOOD_FAST_MIN, MOOD_FAST_MAX)
    m_slow = _clamp(mood_slow, 0.0, 100.0)
    m_target = _clamp(target_mood, 0.0, 100.0)
    dt = float(dt_sec)

    if dt <= 0.0:
        return e_fast, m_slow, derive_effective_mood(m_slow, e_fast)

    d_fast = math.exp(-dt / TAU_FAST_SECONDS)
    d_slow = math.exp(-dt / TAU_SLOW_SECONDS)
    if dt < 1e-6:
        e_fast_bar = e_fast
    else:
        e_fast_bar = e_fast * (TAU_FAST_SECONDS / dt) * (1.0 - d_fast)

    next_slow = _clamp(
        m_target + (m_slow - m_target) * d_slow + SLOW_COUPLING_ALPHA * e_fast_bar * (1.0 - d_slow),
        0.0,
        100.0,
    )
    next_fast = _clamp(e_fast * d_fast, MOOD_FAST_MIN, MOOD_FAST_MAX)
    return next_fast, next_slow, derive_effective_mood(next_slow, next_fast)


def derive_activity_mode_hysteresis(
    current_mode: str,
    *,
    energy: float,
    social_battery: float,
    local_hour: int,
    sleep_hours: tuple[int, int],
    mode_since_ts: int,
    now_ts: int,
    min_rest_seconds: int = HYSTERESIS_MIN_REST_SECONDS,
) -> tuple[str, bool]:
    """按施密特迟滞双阈值与最小休眠时长驱动中文四档 `activity_mode`，返回 `(next_mode, changed)`。"""
    e = _clamp(energy, 0.0, 100.0)
    s = _clamp(social_battery, 0.0, 100.0)
    since_ts = int(mode_since_ts)
    cur_ts = int(now_ts)
    min_rest = max(0, int(min_rest_seconds))

    if is_in_sleep_hours(local_hour, sleep_hours):
        return "休眠", current_mode != "休眠"

    if current_mode == "休眠":
        rest_satisfied = since_ts <= 0 or cur_ts < since_ts or (cur_ts - since_ts) >= min_rest
        if e >= 30.0 and rest_satisfied:
            if e < 35.0:
                next_mode = "犯困"
            elif e < 55.0 or s < 35.0:
                next_mode = "摸鱼"
            else:
                next_mode = "活跃"
        else:
            next_mode = "休眠"
    elif current_mode == "犯困":
        if e <= 15.0:
            next_mode = "休眠"
        elif e >= 45.0:
            next_mode = "活跃" if (e >= 60.0 and s >= 45.0) else "摸鱼"
        else:
            next_mode = "犯困"
    elif current_mode == "摸鱼":
        if e <= 15.0:
            next_mode = "休眠"
        elif e <= 30.0:
            next_mode = "犯困"
        elif e >= 60.0 and s >= 45.0:
            next_mode = "活跃"
        else:
            next_mode = "摸鱼"
    elif current_mode == "活跃":
        if e <= 15.0:
            next_mode = "休眠"
        elif e <= 30.0:
            next_mode = "犯困"
        elif e <= 50.0 or s <= 35.0:
            next_mode = "摸鱼"
        else:
            next_mode = "活跃"
    else:
        next_mode = _derive_activity_mode(e, s, local_hour, sleep_hours)

    return next_mode, next_mode != current_mode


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
class SignalDeltas:
    """一次物理信号在时间窗限幅前的本地水位增量。"""

    mood: float
    social_battery: float
    energy: float


def calculate_signal_deltas(
    signal: PhysicalSignal,
    *,
    mood_sensitivity: float,
    energy_drain_rate: float,
    sleep_hours: tuple[int, int],
    enable_satiety: bool,
    satiety: float,
    engaged: bool,
) -> SignalDeltas:
    """根据单条物理信号计算未经过时间窗限幅的本地状态增量。"""
    hour = signal.resolved_hour()
    rel_len = signal.relative_length_ratio()
    punct = signal.punctuation_density()
    text = (signal.text or "").strip()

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
    if any(word in text for word in _WEAK_POSITIVE_WORDS):
        raw_mood_delta += 0.4
    if any(word in text for word in _WEAK_NEGATIVE_WORDS):
        raw_mood_delta -= 0.7

    is_starving = enable_satiety and satiety < SATIETY_HUNGRY_THRESHOLD
    if is_starving:
        raw_mood_delta -= 0.4
    mood_delta = _clamp(raw_mood_delta * mood_sensitivity, -3.5, 3.5)

    if engaged:
        social_drain = 0.8 + 0.35 * min(4, max(0, signal.burst_count - 1))
        if signal.is_owner_dm:
            social_drain *= 0.45
        social_delta = -social_drain
    else:
        social_delta = 0.0

    if engaged:
        energy_drain = (0.45 + 0.15 * min(3, max(0, signal.burst_count - 1))) * energy_drain_rate
        if is_starving:
            energy_drain += 0.25
        if is_in_sleep_hours(hour, sleep_hours):
            energy_drain *= 1.4
        energy_delta = -energy_drain
    else:
        energy_delta = 0.0

    return SignalDeltas(mood=mood_delta, social_battery=social_delta, energy=energy_delta)
