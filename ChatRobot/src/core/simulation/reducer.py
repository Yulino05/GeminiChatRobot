"""双状态无副作用纯函数风控 Reducer（冷却、本地日配额、连续失败/高危码熔断与单楼止损）。

职责与边界：
- 以纯函数 `reduce_risk_state` 计算平台全局风控槽位（`{platform}:feed:risk_global`）
  与可选单线程槽位（`{platform}:thread:{opaque_key}`）在接收到 `RuntimeEvent` 后的下一不可变状态与放行结论；
- 严格遵守双时钟边界：所有持久化截止时间（冷却、熔断）均基于显式传入的 UTC 墙钟秒 `now_wall_ts`，
  日配额基于本地日历日 `local_date`（`YYYY-MM-DD`）跨本地零点自动归零，绝不使用或落盘单调时钟；
- 无 I/O、无随机数、无全局可变状态、不原地修改输入对象，不导入 `adapters/*` 或 `integrations/*`，
  不含任何平台专属原生字段；
- 对外入口：`RiskConfig`、`RiskDecision`、`reduce_risk_state`。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date

from core.memory.runtime_state_store import ScopeRuntimeState
from core.protocol import ChannelProfile, InteractionMode, RuntimeEvent, RuntimeEventKind

DEFAULT_COOLDOWN_SECONDS: int = 45
DEFAULT_DAILY_QUOTA_LIMIT: int = 15
DEFAULT_MAX_CONSECUTIVE_FAILURES: int = 2
DEFAULT_BREAKER_DURATION_SECONDS: int = 21600

_LOCAL_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _validate_non_negative_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} 必须为整数")
    if value < 0:
        raise ValueError(f"{name} 不能为负数: {value}")
    return value


def _validate_positive_int(name: str, value: int) -> int:
    checked = _validate_non_negative_int(name, value)
    if checked <= 0:
        raise ValueError(f"{name} 必须为正整数: {value}")
    return checked


def _validate_required_local_date(local_date: str) -> str:
    if not isinstance(local_date, str):
        raise TypeError("local_date 必须为字符串")
    cleaned = local_date.strip()
    if not _LOCAL_DATE_RE.fullmatch(cleaned):
        raise ValueError(f"local_date 必须为非空本地日历日 YYYY-MM-DD 格式: {local_date!r}")
    try:
        date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"非法的本地日历日期: {local_date!r}") from exc
    return cleaned


@dataclass(frozen=True)
class RiskConfig:
    """核心风控硬边界参数（默认值对齐 B 站跨重启策略：45s 冷却、日封顶 15 次、连续 2 次失败熔断 6h）。"""

    cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS
    daily_quota_limit: int = DEFAULT_DAILY_QUOTA_LIMIT
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES
    breaker_duration_seconds: int = DEFAULT_BREAKER_DURATION_SECONDS
    risk_error_codes: frozenset[str] = frozenset({"412"})

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "cooldown_seconds",
            _validate_non_negative_int("cooldown_seconds", self.cooldown_seconds),
        )
        object.__setattr__(
            self,
            "daily_quota_limit",
            _validate_non_negative_int("daily_quota_limit", self.daily_quota_limit),
        )
        object.__setattr__(
            self,
            "max_consecutive_failures",
            _validate_positive_int("max_consecutive_failures", self.max_consecutive_failures),
        )
        object.__setattr__(
            self,
            "breaker_duration_seconds",
            _validate_positive_int("breaker_duration_seconds", self.breaker_duration_seconds),
        )
        if isinstance(self.risk_error_codes, (str, bytes)) or not isinstance(
            self.risk_error_codes, Iterable
        ):
            raise TypeError("risk_error_codes 必须为错误码集合或可迭代序列")
        normalized_codes: set[str] = set()
        for code in self.risk_error_codes:
            if isinstance(code, bool) or not isinstance(code, (str, int)):
                raise TypeError(f"risk_error_codes 元素必须为 str 或 int: {code!r}")
            cleaned = str(code).strip()
            if cleaned:
                normalized_codes.add(cleaned)
        object.__setattr__(self, "risk_error_codes", frozenset(normalized_codes))


@dataclass(frozen=True)
class RiskDecision:
    """风控 Reducer 单次评估或状态跃迁后的确定性结论快照。"""

    allowed: bool
    reason: str = ""
    retry_after_seconds: int = 0
    breaker_open: bool = False
    breaker_remaining_seconds: int = 0
    daily_quota_used: int = 0
    daily_quota_remaining: int = 0
    thread_turns_used: int = 0


def _normalize_temporal_window(
    state: ScopeRuntimeState,
    *,
    now_wall_ts: int,
    local_date: str,
) -> ScopeRuntimeState:
    """结算跨本地零点配额归零与已到期冷却/熔断窗口（不改动 updated_at，不原地修改输入）。"""
    next_cooldown = state.cooldown_until_ts if state.cooldown_until_ts > now_wall_ts else 0
    breaker_expired = 0 < state.breaker_open_until_ts <= now_wall_ts
    next_breaker = 0 if breaker_expired else state.breaker_open_until_ts
    next_failures = 0 if breaker_expired else state.consecutive_failures

    if state.daily_quota_date == local_date:
        next_date = state.daily_quota_date
        next_used = state.daily_quota_used
    elif state.daily_quota_date == "" and state.daily_quota_used == 0:
        next_date = local_date
        next_used = 0
    else:
        next_date = local_date
        next_used = 0

    if (
        next_cooldown == state.cooldown_until_ts
        and next_breaker == state.breaker_open_until_ts
        and next_failures == state.consecutive_failures
        and next_date == state.daily_quota_date
        and next_used == state.daily_quota_used
    ):
        return state

    return replace(
        state,
        cooldown_until_ts=next_cooldown,
        breaker_open_until_ts=next_breaker,
        consecutive_failures=next_failures,
        daily_quota_date=next_date,
        daily_quota_used=next_used,
    )


def _quota_remaining(config: RiskConfig, used: int) -> int:
    if config.daily_quota_limit <= 0:
        return 0
    return max(0, config.daily_quota_limit - used)


def _evaluate_gate(
    global_state: ScopeRuntimeState,
    thread_state: ScopeRuntimeState | None,
    *,
    profile: ChannelProfile,
    config: RiskConfig,
    now_wall_ts: int,
    count_thread_turn: bool,
) -> RiskDecision:
    """在已结算时间窗口的状态快照上按「熔断 -> 全局冷却 -> 本地日配额 -> 单楼轮次」顺序判定门禁。"""
    turns_used = thread_state.thread_turns_used if thread_state is not None else 0
    quota_used = global_state.daily_quota_used
    quota_rem = _quota_remaining(config, quota_used)

    if global_state.breaker_open_until_ts > now_wall_ts:
        breaker_rem = global_state.breaker_open_until_ts - now_wall_ts
        return RiskDecision(
            allowed=False,
            reason="breaker_open",
            retry_after_seconds=breaker_rem,
            breaker_open=True,
            breaker_remaining_seconds=breaker_rem,
            daily_quota_used=quota_used,
            daily_quota_remaining=quota_rem,
            thread_turns_used=turns_used,
        )

    if global_state.cooldown_until_ts > now_wall_ts:
        cooldown_rem = global_state.cooldown_until_ts - now_wall_ts
        return RiskDecision(
            allowed=False,
            reason="global_cooldown",
            retry_after_seconds=cooldown_rem,
            breaker_open=False,
            breaker_remaining_seconds=0,
            daily_quota_used=quota_used,
            daily_quota_remaining=quota_rem,
            thread_turns_used=turns_used,
        )

    if config.daily_quota_limit > 0 and quota_used >= config.daily_quota_limit:
        return RiskDecision(
            allowed=False,
            reason="daily_quota_cap",
            retry_after_seconds=0,
            breaker_open=False,
            breaker_remaining_seconds=0,
            daily_quota_used=quota_used,
            daily_quota_remaining=0,
            thread_turns_used=turns_used,
        )

    if (
        count_thread_turn
        and profile.interaction_mode is InteractionMode.PUBLIC_COMMENT
        and profile.max_thread_turns is not None
        and thread_state is not None
        and thread_state.thread_turns_used >= profile.max_thread_turns
    ):
        return RiskDecision(
            allowed=False,
            reason="thread_turn_cap",
            retry_after_seconds=0,
            breaker_open=False,
            breaker_remaining_seconds=0,
            daily_quota_used=quota_used,
            daily_quota_remaining=quota_rem,
            thread_turns_used=turns_used,
        )

    return RiskDecision(
        allowed=True,
        reason="",
        retry_after_seconds=0,
        breaker_open=False,
        breaker_remaining_seconds=0,
        daily_quota_used=quota_used,
        daily_quota_remaining=quota_rem,
        thread_turns_used=turns_used,
    )


def reduce_risk_state(
    global_state: ScopeRuntimeState,
    *,
    thread_state: ScopeRuntimeState | None = None,
    profile: ChannelProfile,
    event: RuntimeEvent,
    config: RiskConfig,
    now_wall_ts: int,
    local_date: str,
) -> tuple[ScopeRuntimeState, ScopeRuntimeState | None, RiskDecision]:
    """双状态纯函数风控归约器：输入当前全局态与可选线程态，返回新状态对与决策结论。"""
    if not isinstance(global_state, ScopeRuntimeState):
        raise TypeError("global_state 必须为 ScopeRuntimeState 实例")
    if thread_state is not None and not isinstance(thread_state, ScopeRuntimeState):
        raise TypeError("thread_state 必须为 ScopeRuntimeState 实例或 None")
    if not isinstance(profile, ChannelProfile):
        raise TypeError("profile 必须为 ChannelProfile 实例")
    if not isinstance(event, RuntimeEvent):
        raise TypeError("event 必须为 RuntimeEvent 实例")
    if not isinstance(config, RiskConfig):
        raise TypeError("config 必须为 RiskConfig 实例")

    ts = _validate_non_negative_int("now_wall_ts", now_wall_ts)
    norm_date = _validate_required_local_date(local_date)

    if thread_state is not None and thread_state.session_id == global_state.session_id:
        raise ValueError(
            f"global_state 与 thread_state 的 session_id 不得相同: {global_state.session_id!r}"
        )

    settled_global = _normalize_temporal_window(
        global_state,
        now_wall_ts=ts,
        local_date=norm_date,
    )

    if event.kind is RuntimeEventKind.PUBLISH_CHECK:
        decision = _evaluate_gate(
            settled_global,
            thread_state,
            profile=profile,
            config=config,
            now_wall_ts=ts,
            count_thread_turn=event.count_thread_turn,
        )
        return settled_global, thread_state, decision

    if event.kind is RuntimeEventKind.PUBLISH_SUCCEEDED:
        next_cooldown = (
            max(settled_global.cooldown_until_ts, ts + config.cooldown_seconds)
            if config.cooldown_seconds > 0
            else 0
        )
        next_used = settled_global.daily_quota_used + 1
        next_global = replace(
            settled_global,
            cooldown_until_ts=next_cooldown,
            consecutive_failures=0,
            daily_quota_date=norm_date,
            daily_quota_used=next_used,
            updated_at=ts,
        )
        next_thread = thread_state
        if (
            thread_state is not None
            and event.count_thread_turn
            and profile.interaction_mode is InteractionMode.PUBLIC_COMMENT
        ):
            next_thread = replace(
                thread_state,
                thread_turns_used=thread_state.thread_turns_used + 1,
                updated_at=ts,
            )

        breaker_open = next_global.breaker_open_until_ts > ts
        breaker_rem = max(0, next_global.breaker_open_until_ts - ts)
        cooldown_rem = max(0, next_global.cooldown_until_ts - ts)
        turns_used = next_thread.thread_turns_used if next_thread is not None else 0
        return (
            next_global,
            next_thread,
            RiskDecision(
                allowed=not breaker_open,
                reason="breaker_open" if breaker_open else "",
                retry_after_seconds=breaker_rem if breaker_open else cooldown_rem,
                breaker_open=breaker_open,
                breaker_remaining_seconds=breaker_rem,
                daily_quota_used=next_used,
                daily_quota_remaining=_quota_remaining(config, next_used),
                thread_turns_used=turns_used,
            ),
        )

    if event.kind is RuntimeEventKind.PUBLISH_FAILED:
        next_failures = settled_global.consecutive_failures + 1
        hit_risk_code = bool(event.error_code and event.error_code in config.risk_error_codes)
        hit_threshold = next_failures >= config.max_consecutive_failures

        if hit_risk_code or hit_threshold:
            trip_until = max(
                settled_global.breaker_open_until_ts,
                ts + config.breaker_duration_seconds,
            )
            fallback_reason = (
                f"error_code:{event.error_code}"
                if hit_risk_code
                else f"consecutive_failures:{next_failures}"
            )
            next_global = replace(
                settled_global,
                breaker_open_until_ts=trip_until,
                consecutive_failures=next_failures,
                last_trip_reason=event.reason or fallback_reason,
                updated_at=ts,
            )
        else:
            next_global = replace(
                settled_global,
                consecutive_failures=next_failures,
                updated_at=ts,
            )

        breaker_open = next_global.breaker_open_until_ts > ts
        breaker_rem = max(0, next_global.breaker_open_until_ts - ts)
        turns_used = thread_state.thread_turns_used if thread_state is not None else 0
        return (
            next_global,
            thread_state,
            RiskDecision(
                allowed=not breaker_open,
                reason="breaker_open" if breaker_open else "",
                retry_after_seconds=breaker_rem,
                breaker_open=breaker_open,
                breaker_remaining_seconds=breaker_rem,
                daily_quota_used=next_global.daily_quota_used,
                daily_quota_remaining=_quota_remaining(config, next_global.daily_quota_used),
                thread_turns_used=turns_used,
            ),
        )

    if event.kind is RuntimeEventKind.RISK_BLOCKED:
        next_failures = settled_global.consecutive_failures + 1
        trip_until = max(
            settled_global.breaker_open_until_ts,
            ts + config.breaker_duration_seconds,
        )
        fallback_reason = f"error_code:{event.error_code}" if event.error_code else "risk_blocked"
        next_global = replace(
            settled_global,
            breaker_open_until_ts=trip_until,
            consecutive_failures=next_failures,
            last_trip_reason=event.reason or fallback_reason,
            updated_at=ts,
        )
        breaker_rem = trip_until - ts
        turns_used = thread_state.thread_turns_used if thread_state is not None else 0
        return (
            next_global,
            thread_state,
            RiskDecision(
                allowed=False,
                reason="breaker_open",
                retry_after_seconds=breaker_rem,
                breaker_open=True,
                breaker_remaining_seconds=breaker_rem,
                daily_quota_used=next_global.daily_quota_used,
                daily_quota_remaining=_quota_remaining(config, next_global.daily_quota_used),
                thread_turns_used=turns_used,
            ),
        )

    if event.kind is RuntimeEventKind.MANUAL_TRIP:
        trip_until = ts + config.breaker_duration_seconds
        next_global = replace(
            settled_global,
            breaker_open_until_ts=trip_until,
            last_trip_reason=event.reason or "manual",
            updated_at=ts,
        )
        breaker_rem = trip_until - ts
        turns_used = thread_state.thread_turns_used if thread_state is not None else 0
        return (
            next_global,
            thread_state,
            RiskDecision(
                allowed=False,
                reason="breaker_open",
                retry_after_seconds=breaker_rem,
                breaker_open=True,
                breaker_remaining_seconds=breaker_rem,
                daily_quota_used=next_global.daily_quota_used,
                daily_quota_remaining=_quota_remaining(config, next_global.daily_quota_used),
                thread_turns_used=turns_used,
            ),
        )

    if event.kind is RuntimeEventKind.MANUAL_RESET:
        next_global = replace(
            settled_global,
            breaker_open_until_ts=0,
            consecutive_failures=0,
            last_trip_reason="",
            updated_at=ts,
        )
        decision = _evaluate_gate(
            next_global,
            thread_state,
            profile=profile,
            config=config,
            now_wall_ts=ts,
            count_thread_turn=event.count_thread_turn,
        )
        return next_global, thread_state, decision

    raise ValueError(f"不支持的 RuntimeEventKind: {event.kind!r}")
