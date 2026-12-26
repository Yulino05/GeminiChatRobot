"""纯本地 0 Token 群聊随机窗口监听与直呼 5 分钟常驻监听状态机（v0.5.1）。

设计约束：
- 仅作用于多人群组（如 QQ 群聊），私聊与 B 站等公开渠道跳过；
- 按群会话（session_id）独立隔离状态，绝不跨群串扰；
- `DORMANT` 静默态仅在内存中维护定长纯文本环形微缓存，不落盘、不识图、0 Token；
- 开窗概率基于活跃满血目标占比上限 `max_duty_cycle` 与实时精力/社交电量平滑反算，
  结合单群掷骰冷却 `roll_cooldown_seconds`，彻底杜绝刷屏导致 100% 开窗。
"""

from __future__ import annotations

import random
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

from core.identifiers import ExternalMessageIdInput, SessionId, UserId


class ListenMode(str, Enum):  # noqa: UP042 - preserve existing enum string behavior
    """群聊监听窗口三态。"""

    DORMANT = "dormant"
    RANDOM_WINDOW = "random_window"
    ACTIVE_DIRECT = "active_direct"


@dataclass(frozen=True)
class BufferedTextItem:
    """静默态下内存环形微缓存中的极简纯文本快照（不存图、不写库）。"""

    session_id: SessionId
    user_id: UserId
    nickname: str
    content: str
    message_id: ExternalMessageIdInput = None
    created_at: int | None = None


@dataclass
class GroupWindowState:
    """单个群会话的监听窗口运行态。"""

    mode: ListenMode = ListenMode.DORMANT
    expires_at: float = 0.0
    last_roll_at: float = 0.0
    ring_buffer: deque[BufferedTextItem] = field(default_factory=lambda: deque(maxlen=15))


_MODE_FALLBACK_LEVEL: dict[str, float] = {
    "活跃": 100.0,
    "摸鱼": 50.0,
    "犯困": 30.0,
    "休眠": 0.0,
}


class GroupListeningWindowManager:
    """按群独立隔离的监听窗口状态机（100% 纯本地计算，0 Token）。"""

    def __init__(
        self,
        *,
        direct_window_seconds: float = 300.0,
        random_window_range: tuple[float, float] = (90.0, 180.0),
        roll_cooldown_seconds: float = 90.0,
        max_duty_cycle: float = 0.15,
        ring_buffer_size: int = 15,
        rand_fn: Callable[[], float] | None = None,
        uniform_fn: Callable[[float, float], float] | None = None,
    ) -> None:
        self.direct_window_seconds: float = max(1.0, float(direct_window_seconds))
        low, high = float(random_window_range[0]), float(random_window_range[1])
        self.random_window_range: tuple[float, float] = (max(1.0, min(low, high)), max(1.0, max(low, high)))
        self.roll_cooldown_seconds: float = max(0.0, float(roll_cooldown_seconds))
        self.max_duty_cycle: float = max(0.0, min(0.95, float(max_duty_cycle)))
        self.ring_buffer_size: int = max(0, int(ring_buffer_size))
        self._rand = rand_fn or random.random
        self._uniform = uniform_fn or random.uniform
        self._states: dict[SessionId, GroupWindowState] = {}

    def update_config(
        self,
        *,
        direct_window_seconds: float,
        random_window_range: tuple[float, float],
        roll_cooldown_seconds: float,
        max_duty_cycle: float,
        ring_buffer_size: int,
    ) -> None:
        """热重载时同步更新窗口参数并平滑调整既有群环形缓存容量。"""
        self.direct_window_seconds = max(1.0, float(direct_window_seconds))
        low, high = float(random_window_range[0]), float(random_window_range[1])
        self.random_window_range = (max(1.0, min(low, high)), max(1.0, max(low, high)))
        self.roll_cooldown_seconds = max(0.0, float(roll_cooldown_seconds))
        self.max_duty_cycle = max(0.0, min(0.95, float(max_duty_cycle)))
        new_size = max(0, int(ring_buffer_size))
        if new_size != self.ring_buffer_size:
            self.ring_buffer_size = new_size
            for st in self._states.values():
                st.ring_buffer = deque(st.ring_buffer, maxlen=new_size)

    def _get_state(self, session_id: SessionId) -> GroupWindowState:
        st = self._states.get(session_id)
        if st is None:
            st = GroupWindowState(ring_buffer=deque(maxlen=self.ring_buffer_size))
            self._states[session_id] = st
        return st

    def _refresh_expiry(self, st: GroupWindowState, now_ts: float) -> None:
        if st.mode != ListenMode.DORMANT and now_ts >= st.expires_at:
            st.mode = ListenMode.DORMANT
            st.expires_at = 0.0

    @staticmethod
    def compute_vitality(
        activity_mode: str,
        *,
        energy: float | None = None,
        social_battery: float | None = None,
        in_rest: bool = False,
    ) -> float:
        """计算实时活力因子 v ∈ [0.0, 1.0]。休眠或休整期恒为 0。"""
        if in_rest or (activity_mode or "").strip() == "休眠":
            return 0.0
        if energy is None or social_battery is None:
            level = _MODE_FALLBACK_LEVEL.get((activity_mode or "").strip(), 50.0)
        else:
            level = min(float(energy), float(social_battery))
        return max(0.0, min(1.0, (level - 20.0) / 80.0))

    def compute_open_probability(self, vitality: float) -> float:
        """由动态目标监听时间占比 D = D_max * v 反推单次掷骰概率 p。"""
        v = max(0.0, min(1.0, float(vitality)))
        duty = max(0.0, min(0.95, self.max_duty_cycle * v))
        if duty <= 0.0:
            return 0.0
        avg_window = max(1.0, (self.random_window_range[0] + self.random_window_range[1]) / 2.0)
        cooldown = max(0.0, self.roll_cooldown_seconds)
        if cooldown <= 0.0:
            return duty
        prob = (duty * cooldown) / ((1.0 - duty) * avg_window)
        return max(0.0, min(1.0, prob))

    def activate_direct(
        self,
        session_id: SessionId,
        now_ts: float | None = None,
    ) -> list[BufferedTextItem]:
        """命中直呼或斜杠指令：进入/续期 5 分钟 ACTIVE_DIRECT，并取出待回填纯文本微缓存。"""
        ts = float(now_ts if now_ts is not None else time.time())
        st = self._get_state(session_id)
        st.mode = ListenMode.ACTIVE_DIRECT
        st.expires_at = max(st.expires_at, ts + self.direct_window_seconds)
        buffered = list(st.ring_buffer)
        st.ring_buffer.clear()
        return buffered

    def renew_direct_if_active(
        self,
        session_id: SessionId,
        now_ts: float | None = None,
    ) -> bool:
        """群聊回复成功时，若当前正处于未过期的 ACTIVE_DIRECT，则向后滑动续期。"""
        ts = float(now_ts if now_ts is not None else time.time())
        st = self._states.get(session_id)
        if st is None:
            return False
        self._refresh_expiry(st, ts)
        if st.mode != ListenMode.ACTIVE_DIRECT:
            return False
        st.expires_at = max(st.expires_at, ts + self.direct_window_seconds)
        return True

    def evaluate_ambient(
        self,
        session_id: SessionId,
        activity_mode: str,
        now_ts: float | None = None,
        *,
        energy: float | None = None,
        social_battery: float | None = None,
        in_rest: bool = False,
    ) -> tuple[bool, ListenMode]:
        """评估非直呼群消息是否放行；未命中时保持 DORMANT。"""
        ts = float(now_ts if now_ts is not None else time.time())
        st = self._get_state(session_id)
        self._refresh_expiry(st, ts)

        if st.mode in {ListenMode.ACTIVE_DIRECT, ListenMode.RANDOM_WINDOW}:
            return True, st.mode

        if in_rest or (activity_mode or "").strip() == "休眠":
            return False, ListenMode.DORMANT

        if st.last_roll_at > 0.0 and (ts - st.last_roll_at) < self.roll_cooldown_seconds:
            return False, ListenMode.DORMANT

        st.last_roll_at = ts
        vitality = self.compute_vitality(
            activity_mode,
            energy=energy,
            social_battery=social_battery,
            in_rest=in_rest,
        )
        prob = self.compute_open_probability(vitality)
        if prob > 0.0 and self._rand() < prob:
            low, high = self.random_window_range
            duration = self._uniform(low, high) if high > low else low
            st.mode = ListenMode.RANDOM_WINDOW
            st.expires_at = ts + max(1.0, float(duration))
            return True, ListenMode.RANDOM_WINDOW

        return False, ListenMode.DORMANT

    def buffer_dormant_message(self, session_id: SessionId, item: BufferedTextItem) -> None:
        """在 DORMANT 态压入极简纯文本微缓存（不写库、不下载图）。"""
        if self.ring_buffer_size <= 0:
            return
        if not (item.content or "").strip():
            return
        st = self._get_state(session_id)
        st.ring_buffer.append(item)

    def get_mode(self, session_id: SessionId, now_ts: float | None = None) -> ListenMode:
        ts = float(now_ts if now_ts is not None else time.time())
        st = self._states.get(session_id)
        if st is None:
            return ListenMode.DORMANT
        self._refresh_expiry(st, ts)
        return st.mode

    def get_status_text(self, session_id: SessionId, now_ts: float | None = None) -> str:
        """返回面向 `/详细状态` 面板的可读中文监听状态。"""
        ts = float(now_ts if now_ts is not None else time.time())
        st = self._states.get(session_id)
        if st is None:
            return "静默休眠"
        self._refresh_expiry(st, ts)
        if st.mode == ListenMode.DORMANT:
            return "静默休眠"
        rem = max(0, int(round(st.expires_at - ts)))
        if st.mode == ListenMode.ACTIVE_DIRECT:
            return f"直呼常驻（余 {rem}s）"
        return f"随机窥屏（余 {rem}s）"

    def reset_session(self, session_id: SessionId) -> None:
        """清空指定群会话的窗口状态与微缓存（用于 /清空上下文 或静音重置）。"""
        self._states.pop(session_id, None)
