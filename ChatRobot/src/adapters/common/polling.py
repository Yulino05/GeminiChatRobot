"""跨平台通用轮询调度器：随机抖动、休眠静默（复用 is_in_sleep_hours）与异常指数退避（100% 平台无关）。"""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from core.persona.state_math import is_in_sleep_hours

logger = logging.getLogger(__name__)


class PollingRunner:
    """适用于任意轮询型外设的通用调度器。"""

    def __init__(
        self,
        *,
        poll_fn: Callable[[], Awaitable[Any]],
        min_interval_seconds: float = 60.0,
        max_interval_seconds: float = 90.0,
        sleep_hours: tuple[int, int] = (1, 8),
        max_backoff_seconds: float = 600.0,
        on_error: Callable[[Exception, int], Awaitable[None] | None] | None = None,
        rng: random.Random | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.poll_fn = poll_fn
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))
        self.max_interval_seconds = max(self.min_interval_seconds, float(max_interval_seconds))
        self.sleep_hours = sleep_hours
        self.max_backoff_seconds = max(self.max_interval_seconds, float(max_backoff_seconds))
        self._on_error = on_error
        self._rng = rng or random.Random()
        self._clock = clock or time.time
        self.consecutive_errors: int = 0
        self.total_polls: int = 0
        self.skipped_sleep_polls: int = 0

    def compute_next_delay(self) -> float:
        base = (
            self._rng.uniform(self.min_interval_seconds, self.max_interval_seconds)
            if self.max_interval_seconds > self.min_interval_seconds
            else self.min_interval_seconds
        )
        if self.consecutive_errors <= 0:
            return base
        factor = 2 ** min(4, self.consecutive_errors)
        return min(self.max_backoff_seconds, base * factor)

    async def run_once(self, *, local_hour: int | None = None) -> bool:
        """执行单次轮询；若处于休眠时段则静默跳过返回 False，成功返回 True。"""
        hour = (
            int(local_hour) % 24
            if local_hour is not None
            else datetime.fromtimestamp(self._clock()).hour
        )
        if is_in_sleep_hours(hour, self.sleep_hours):
            self.skipped_sleep_polls += 1
            return False

        try:
            await self.poll_fn()
            self.consecutive_errors = 0
            self.total_polls += 1
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.consecutive_errors += 1
            logger.warning("轮询任务执行异常 (连续第 %d 次): %s", self.consecutive_errors, exc)
            if self._on_error is not None:
                res = self._on_error(exc, self.consecutive_errors)
                if inspect.isawaitable(res):
                    await res
            return False

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """持续运行轮询循环，直到任务取消或 `stop_event` 被置位。"""
        while True:
            if stop_event is not None and stop_event.is_set():
                return
            await self.run_once()
            delay = self.compute_next_delay()
            if stop_event is None:
                await asyncio.sleep(delay)
            else:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    return
                except TimeoutError:
                    continue
