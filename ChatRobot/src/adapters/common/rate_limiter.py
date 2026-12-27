"""跨平台通用多维滑动窗口限流器与风控熔断器（100% 平台无关）。"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

_HOUR_SECONDS: float = 3600.0
_DAY_SECONDS: float = 86400.0


@dataclass(frozen=True)
class RateLimitConfig:
    """多维限流阈值配置（全局最小间隔/小时/日封顶 + 单用户/单目标/单楼层限幅）。"""

    min_global_interval_seconds: float = 45.0
    max_per_hour: int = 5
    max_per_day: int = 15
    per_user_cooldown_seconds: float = 600.0
    per_user_max_per_day: int = 3
    per_target_max_per_day: int = 3
    per_thread_max_total: int = 1


@dataclass(frozen=True)
class RateLimitDecision:
    """单次限流检查结论。"""

    allowed: bool
    reason: str = ""
    retry_after_seconds: float = 0.0


class SlidingWindowRateLimiter:
    """纯本地滑动窗口多维限流器（适用于任意外设写通道）。"""

    def __init__(self, config: RateLimitConfig | None = None) -> None:
        self.config = config or RateLimitConfig()
        self._global_ts: deque[float] = deque()
        self._user_ts: dict[str, deque[float]] = {}
        self._target_ts: dict[str, deque[float]] = {}
        self._thread_counts: dict[str, int] = {}

    @staticmethod
    def _prune(bucket: deque[float], cutoff: float) -> None:
        while bucket and bucket[0] < cutoff:
            bucket.popleft()

    def _prune_all(self, now: float) -> None:
        day_cutoff = now - _DAY_SECONDS
        self._prune(self._global_ts, day_cutoff)
        for key in list(self._user_ts.keys()):
            self._prune(self._user_ts[key], day_cutoff)
            if not self._user_ts[key]:
                del self._user_ts[key]
        for key in list(self._target_ts.keys()):
            self._prune(self._target_ts[key], day_cutoff)
            if not self._target_ts[key]:
                del self._target_ts[key]

    def check(
        self,
        *,
        user_id: str = "",
        target_id: str = "",
        thread_id: str = "",
        now_ts: float | None = None,
    ) -> RateLimitDecision:
        now = float(now_ts if now_ts is not None else time.time())
        self._prune_all(now)
        cfg = self.config

        # 1. 全局最小间隔
        if cfg.min_global_interval_seconds > 0 and self._global_ts:
            elapsed = now - self._global_ts[-1]
            if elapsed < cfg.min_global_interval_seconds:
                return RateLimitDecision(
                    allowed=False,
                    reason="global_min_interval",
                    retry_after_seconds=cfg.min_global_interval_seconds - elapsed,
                )

        # 2. 全局小时封顶
        if cfg.max_per_hour > 0:
            hour_cutoff = now - _HOUR_SECONDS
            hour_events = [t for t in self._global_ts if t >= hour_cutoff]
            if len(hour_events) >= cfg.max_per_hour:
                retry = max(0.0, (hour_events[0] + _HOUR_SECONDS) - now)
                return RateLimitDecision(
                    allowed=False,
                    reason="global_hour_cap",
                    retry_after_seconds=retry,
                )

        # 3. 全局日封顶
        if cfg.max_per_day > 0 and len(self._global_ts) >= cfg.max_per_day:
            retry = max(0.0, (self._global_ts[0] + _DAY_SECONDS) - now)
            return RateLimitDecision(
                allowed=False,
                reason="global_day_cap",
                retry_after_seconds=retry,
            )

        # 4. 单用户冷却与日封顶
        uid = (user_id or "").strip()
        if uid:
            u_bucket = self._user_ts.get(uid)
            if u_bucket:
                if cfg.per_user_cooldown_seconds > 0:
                    u_elapsed = now - u_bucket[-1]
                    if u_elapsed < cfg.per_user_cooldown_seconds:
                        return RateLimitDecision(
                            allowed=False,
                            reason="per_user_cooldown",
                            retry_after_seconds=cfg.per_user_cooldown_seconds - u_elapsed,
                        )
                if cfg.per_user_max_per_day > 0 and len(u_bucket) >= cfg.per_user_max_per_day:
                    retry = max(0.0, (u_bucket[0] + _DAY_SECONDS) - now)
                    return RateLimitDecision(
                        allowed=False,
                        reason="per_user_day_cap",
                        retry_after_seconds=retry,
                    )

        # 5. 单目标（视频/帖子/房间）日封顶
        tid = (target_id or "").strip()
        if tid and cfg.per_target_max_per_day > 0:
            t_bucket = self._target_ts.get(tid)
            if t_bucket and len(t_bucket) >= cfg.per_target_max_per_day:
                retry = max(0.0, (t_bucket[0] + _DAY_SECONDS) - now)
                return RateLimitDecision(
                    allowed=False,
                    reason="per_target_day_cap",
                    retry_after_seconds=retry,
                )

        # 6. 单楼层/单串回复上限（防循环互回）
        thid = (thread_id or "").strip()
        if thid and cfg.per_thread_max_total > 0:
            if self._thread_counts.get(thid, 0) >= cfg.per_thread_max_total:
                return RateLimitDecision(
                    allowed=False,
                    reason="per_thread_cap",
                    retry_after_seconds=0.0,
                )

        return RateLimitDecision(allowed=True)

    def record(
        self,
        *,
        user_id: str = "",
        target_id: str = "",
        thread_id: str = "",
        now_ts: float | None = None,
    ) -> None:
        now = float(now_ts if now_ts is not None else time.time())
        self._prune_all(now)
        self._global_ts.append(now)

        uid = (user_id or "").strip()
        if uid:
            self._user_ts.setdefault(uid, deque()).append(now)

        tid = (target_id or "").strip()
        if tid:
            self._target_ts.setdefault(tid, deque()).append(now)

        thid = (thread_id or "").strip()
        if thid:
            self._thread_counts[thid] = self._thread_counts.get(thid, 0) + 1

    def check_and_record(
        self,
        *,
        user_id: str = "",
        target_id: str = "",
        thread_id: str = "",
        now_ts: float | None = None,
    ) -> RateLimitDecision:
        dec = self.check(
            user_id=user_id,
            target_id=target_id,
            thread_id=thread_id,
            now_ts=now_ts,
        )
        if dec.allowed:
            self.record(
                user_id=user_id,
                target_id=target_id,
                thread_id=thread_id,
                now_ts=now_ts,
            )
        return dec

    def quota_summary(self, now_ts: float | None = None) -> dict[str, int]:
        """返回全局小时/日已用与剩余配额摘要（供状态面板展示）。"""
        now = float(now_ts if now_ts is not None else time.time())
        self._prune_all(now)
        hour_cutoff = now - _HOUR_SECONDS
        used_hour = sum(1 for t in self._global_ts if t >= hour_cutoff)
        used_day = len(self._global_ts)
        max_h = max(0, int(self.config.max_per_hour))
        max_d = max(0, int(self.config.max_per_day))
        return {
            "used_hour": used_hour,
            "max_hour": max_h,
            "remaining_hour": max(0, max_h - used_hour) if max_h > 0 else 0,
            "used_day": used_day,
            "max_day": max_d,
            "remaining_day": max(0, max_d - used_day) if max_d > 0 else 0,
        }


class CircuitBreaker:
    """通用写通道风控熔断器：命中危险错误码或连续失败达阈值即切为只读冷却。"""

    def __init__(
        self,
        *,
        cooldown_seconds: float = 21600.0,
        max_consecutive_failures: int = 2,
        trip_error_codes: Iterable[int | str] = (),
    ) -> None:
        self.cooldown_seconds = max(1.0, float(cooldown_seconds))
        self.max_consecutive_failures = max(1, int(max_consecutive_failures))
        self.trip_error_codes: frozenset[str] = frozenset(str(c) for c in trip_error_codes)
        self._consecutive_failures: int = 0
        self._open_until_ts: float = 0.0
        self._last_trip_reason: str = ""

    def is_open(self, now_ts: float | None = None) -> bool:
        now = float(now_ts if now_ts is not None else time.time())
        if self._open_until_ts <= 0.0:
            return False
        if now >= self._open_until_ts:
            self._open_until_ts = 0.0
            self._consecutive_failures = 0
            return False
        return True

    def remaining_seconds(self, now_ts: float | None = None) -> float:
        now = float(now_ts if now_ts is not None else time.time())
        if not self.is_open(now):
            return 0.0
        return max(0.0, self._open_until_ts - now)

    def trip(self, reason: str = "manual", now_ts: float | None = None) -> None:
        now = float(now_ts if now_ts is not None else time.time())
        self._open_until_ts = now + self.cooldown_seconds
        self._last_trip_reason = (reason or "tripped").strip()

    def record_success(self) -> None:
        self._consecutive_failures = 0

    def record_failure(
        self,
        *,
        error_code: int | str | None = None,
        reason: str = "",
        now_ts: float | None = None,
    ) -> bool:
        """记录一次失败；若触发熔断返回 True。"""
        now = float(now_ts if now_ts is not None else time.time())
        self._consecutive_failures += 1

        if error_code is not None and str(error_code) in self.trip_error_codes:
            self.trip(reason=reason or f"error_code:{error_code}", now_ts=now)
            return True

        if self._consecutive_failures >= self.max_consecutive_failures:
            self.trip(
                reason=reason or f"consecutive_failures:{self._consecutive_failures}",
                now_ts=now,
            )
            return True

        return False

    def reset(self) -> None:
        self._consecutive_failures = 0
        self._open_until_ts = 0.0
        self._last_trip_reason = ""

    def state_summary(self, now_ts: float | None = None) -> dict[str, Any]:
        now = float(now_ts if now_ts is not None else time.time())
        opened = self.is_open(now)
        return {
            "open": opened,
            "remaining_seconds": self.remaining_seconds(now),
            "consecutive_failures": self._consecutive_failures,
            "last_trip_reason": self._last_trip_reason,
        }
