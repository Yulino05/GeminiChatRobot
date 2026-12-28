"""纯内存全局注意力状态归约与线程安全跟踪器（跨会话轻量节奏调制）。

职责与边界：
- 基于 `time.monotonic()` 单调时钟维护纯内存全局注意力负载 `AttentionState`（默认 90s 半衰期指数衰减）；
- 通过纯函数 `reduce_attention_state` 完成负载衰减、焦点超时清理与新活动脉冲累加；
- `GlobalAttentionTracker` 使用单一 `threading.Lock` 保护 O(1) 纯内存临界区，严禁任何 I/O、SQLite 落盘或 `await`；
- `compute_modulation` 仅向异群非直呼评估返回纯标量调制系数 `AttentionModulation`，绝不暴露其他会话 ID 或文本内容；
- 严禁导入 `adapters/*`、`integrations/*` 或 `core/brain.py`；
- 对外入口：`AttentionModulation`、`AttentionState`、`DEFAULT_ATTENTION_HALF_LIFE_SECONDS`、
  `GlobalAttentionTracker`、`reduce_attention_state`。
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from core.identifiers import SessionId

DEFAULT_ATTENTION_HALF_LIFE_SECONDS: float = 90.0
MIN_PROB_MULTIPLIER: float = 0.35
MAX_PROB_MULTIPLIER: float = 1.0
PROB_LOAD_SLOPE: float = 0.55
MIN_DELAY_MULTIPLIER: float = 1.0
MAX_DELAY_MULTIPLIER: float = 1.8
DELAY_LOAD_SLOPE: float = 0.80


def _clamp(value: float, low: float, high: float) -> float:
    if math.isnan(value):
        return low
    if value < low:
        return low
    if value > high:
        return high
    return value


@dataclass(frozen=True)
class AttentionState:
    """纯内存全局注意力快照（基于单调时钟，不落盘）。"""

    focused_scope_id: SessionId | None = None
    attention_load: float = 0.0
    focus_until_mono: float = 0.0
    updated_at_mono: float = 0.0


@dataclass(frozen=True)
class AttentionModulation:
    """跨会话非直呼群聊标量调制结果（不含其他会话 ID 或文本）。"""

    prob_multiplier: float
    delay_multiplier: float
    attention_load: float
    is_focused_elsewhere: bool


def reduce_attention_state(
    state: AttentionState,
    *,
    scope_id: SessionId | None,
    weight: float,
    hold_seconds: float,
    now_mono: float,
    half_life_seconds: float = DEFAULT_ATTENTION_HALF_LIFE_SECONDS,
) -> AttentionState:
    """纯确定性注意力状态归约：先按半衰期指数衰减并清空过期焦点，再按需叠加新活动。"""
    half_life = float(half_life_seconds)
    if half_life <= 0.0 or math.isnan(half_life):
        raise ValueError(f"half_life_seconds 必须为正数: {half_life_seconds!r}")

    now = float(now_mono)
    prev_updated = float(state.updated_at_mono)
    dt = max(0.0, now - prev_updated)

    base_load = _clamp(float(state.attention_load), 0.0, 1.0)
    decayed = base_load * math.pow(0.5, dt / half_life) if dt > 0.0 else base_load
    decayed = _clamp(decayed, 0.0, 1.0)

    focus_until = float(state.focus_until_mono)
    focused_scope: SessionId | None = None if now >= focus_until else state.focused_scope_id

    eff_weight = float(weight)
    eff_hold = max(0.0, float(hold_seconds))
    cleaned_scope = str(scope_id).strip() if scope_id is not None else ""

    if eff_weight > 0.0:
        new_load = _clamp(decayed + eff_weight, 0.0, 1.0)
        new_focus_until = max(focus_until, now + eff_hold)
        new_focused_scope: SessionId | None = cleaned_scope or None
    else:
        new_load = decayed
        new_focus_until = focus_until
        new_focused_scope = focused_scope

    return AttentionState(
        focused_scope_id=new_focused_scope,
        attention_load=new_load,
        focus_until_mono=new_focus_until,
        updated_at_mono=max(prev_updated, now),
    )


class GlobalAttentionTracker:
    """线程安全纯内存全局注意力跟踪器（单锁保护，临界区内 0 I/O、0 await）。"""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        half_life_seconds: float = DEFAULT_ATTENTION_HALF_LIFE_SECONDS,
    ) -> None:
        half_life = float(half_life_seconds)
        if half_life <= 0.0 or math.isnan(half_life):
            raise ValueError(f"half_life_seconds 必须为正数: {half_life_seconds!r}")
        self._clock = clock
        self._half_life_seconds = half_life
        self._lock = threading.Lock()
        self._state = AttentionState()

    def record_activity(
        self,
        scope_id: SessionId,
        weight: float = 0.30,
        hold_seconds: float = 60.0,
        *,
        now_mono: float | None = None,
    ) -> AttentionState:
        """记录指定会话的活跃脉冲并返回最新不可变快照。"""
        with self._lock:
            now = float(self._clock() if now_mono is None else now_mono)
            self._state = reduce_attention_state(
                self._state,
                scope_id=scope_id,
                weight=weight,
                hold_seconds=hold_seconds,
                now_mono=now,
                half_life_seconds=self._half_life_seconds,
            )
            return self._state

    def get_snapshot(self, *, now_mono: float | None = None) -> AttentionState:
        """结算单调时钟衰减与焦点过期后返回当前不可变快照。"""
        with self._lock:
            now = float(self._clock() if now_mono is None else now_mono)
            self._state = reduce_attention_state(
                self._state,
                scope_id=None,
                weight=0.0,
                hold_seconds=0.0,
                now_mono=now,
                half_life_seconds=self._half_life_seconds,
            )
            return self._state

    def compute_modulation(
        self,
        scope_id: SessionId,
        *,
        now_mono: float | None = None,
    ) -> AttentionModulation:
        """计算目标会话在当前全局注意力负载下的概率与防抖延迟调制系数。"""
        cleaned_scope = str(scope_id).strip()
        with self._lock:
            now = float(self._clock() if now_mono is None else now_mono)
            self._state = reduce_attention_state(
                self._state,
                scope_id=None,
                weight=0.0,
                hold_seconds=0.0,
                now_mono=now,
                half_life_seconds=self._half_life_seconds,
            )
            state = self._state

        load = state.attention_load
        if (
            state.focused_scope_id is not None
            and state.focused_scope_id != cleaned_scope
            and load > 0.0
        ):
            return AttentionModulation(
                prob_multiplier=_clamp(
                    1.0 - PROB_LOAD_SLOPE * load,
                    MIN_PROB_MULTIPLIER,
                    MAX_PROB_MULTIPLIER,
                ),
                delay_multiplier=_clamp(
                    1.0 + DELAY_LOAD_SLOPE * load,
                    MIN_DELAY_MULTIPLIER,
                    MAX_DELAY_MULTIPLIER,
                ),
                attention_load=load,
                is_focused_elsewhere=True,
            )
        return AttentionModulation(
            prob_multiplier=1.0,
            delay_multiplier=1.0,
            attention_load=load,
            is_focused_elsewhere=False,
        )

    def reset(self) -> None:
        """重置内存全局注意力状态。"""
        with self._lock:
            self._state = AttentionState()
