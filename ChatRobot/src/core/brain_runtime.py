"""BotBrain 的无平台运行时记账与任务生命周期辅助。

本模块不装配业务协作者、不解析平台协议，也不读写业务数据库。它只维护
事件去重、会话锁、后台任务和发送消息 ID 这些跨入站路径共用的运行时状态，
由 ``BotBrain`` 负责把它们接入具体业务流程。
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from core.identifiers import (
    ExternalMessageId,
    ExternalMessageIdInput,
    SessionId,
    normalize_external_message_id,
)
from core.protocol import TaskSchedule

logger = logging.getLogger("jiqimao.brain")

_BOT_SENT_MSG_CACHE_SIZE = 500
_SEEN_EVENT_MSG_CACHE_SIZE = 1000


def restore_task_schedule_from_wall_clock(
    schedule: TaskSchedule,
    last_run_wall_ts: float | int | None,
    *,
    now_wall_ts: float | None = None,
    now_monotonic: float | None = None,
) -> float:
    """将持久化的墙钟时间戳换算为当前进程单调时钟，保持 ``TaskSchedule.due()`` 单调语义不变。

    - ``last_run_wall_ts`` 为 ``None``、非有限数或 ``<= 0`` 时重置调度并返回 ``0.0``；
    - 墙钟倒退（``now_wall_ts < last_run_wall_ts``）时按 ``0.0`` 经过时间处理，不产生负经过时间。
    """
    if last_run_wall_ts is None or isinstance(last_run_wall_ts, bool):
        schedule.reset()
        return 0.0
    try:
        parsed_last = float(last_run_wall_ts)
    except (TypeError, ValueError):
        schedule.reset()
        return 0.0
    if not math.isfinite(parsed_last) or parsed_last <= 0.0:
        schedule.reset()
        return 0.0

    wall_now = float(now_wall_ts if now_wall_ts is not None else time.time())
    mono_now = float(now_monotonic if now_monotonic is not None else time.monotonic())
    if not math.isfinite(wall_now) or not math.isfinite(mono_now):
        schedule.reset()
        return 0.0
    elapsed = max(0.0, wall_now - parsed_last)
    schedule.last_run_monotonic = mono_now - elapsed
    return elapsed


@dataclass
class BrainRuntime:
    """集中管理 BotBrain 的无平台运行时状态。"""

    bot_sent_cache_size: int = _BOT_SENT_MSG_CACHE_SIZE
    seen_event_cache_size: int = _SEEN_EVENT_MSG_CACHE_SIZE
    bg_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    session_locks: dict[SessionId, asyncio.Lock] = field(default_factory=dict)
    bot_sent_msg_ids: deque[ExternalMessageId] = field(init=False)
    seen_event_msg_queue: deque[tuple[SessionId, ExternalMessageId]] = field(init=False)
    seen_event_msg_set: set[tuple[SessionId, ExternalMessageId]] = field(default_factory=set)
    proactive_schedule: TaskSchedule = field(
        default_factory=lambda: TaskSchedule(interval_seconds=1200.0)
    )

    def __post_init__(self) -> None:
        self.bot_sent_msg_ids = deque(maxlen=max(1, int(self.bot_sent_cache_size)))
        self.seen_event_msg_queue = deque(maxlen=max(1, int(self.seen_event_cache_size)))

    def is_duplicate_event_message(
        self,
        session_id: SessionId,
        message_id: ExternalMessageIdInput,
    ) -> bool:
        """按会话与外部消息 ID 去重，并记住首次出现的事件。"""
        if message_id is None:
            return False
        normalized_message_id = normalize_external_message_id(message_id)
        if normalized_message_id is None:
            return False
        key = (session_id, normalized_message_id)
        if key in self.seen_event_msg_set:
            logger.debug(
                "跳过重复推送的消息 event (session=%s, msg_id=%s)",
                session_id,
                normalized_message_id,
            )
            return True
        if len(self.seen_event_msg_queue) == self.seen_event_msg_queue.maxlen:
            oldest = self.seen_event_msg_queue.popleft()
            self.seen_event_msg_set.discard(oldest)
        self.seen_event_msg_queue.append(key)
        self.seen_event_msg_set.add(key)
        return False

    def get_session_lock(self, session_id: SessionId) -> asyncio.Lock:
        lock = self.session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self.session_locks[session_id] = lock
        return lock

    def spawn_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self.bg_tasks.add(task)
        task.add_done_callback(self.on_task_done)
        return task

    def on_task_done(self, task: asyncio.Task[Any]) -> None:
        self.bg_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.exception("后台任务异常: %s", exc)

    def remember_bot_sent_id(self, msg_id: ExternalMessageIdInput) -> ExternalMessageId | None:
        normalized_message_id = normalize_external_message_id(msg_id)
        if normalized_message_id is not None:
            self.bot_sent_msg_ids.append(normalized_message_id)
        return normalized_message_id

    def restore_proactive_schedule(
        self,
        last_run_wall_ts: float | int | None,
        *,
        now_wall_ts: float | None = None,
        now_monotonic: float | None = None,
    ) -> float:
        """按持久化墙钟时间戳恢复主动分享 ``TaskSchedule`` 的进程内单调时钟基准。"""
        return restore_task_schedule_from_wall_clock(
            self.proactive_schedule,
            last_run_wall_ts,
            now_wall_ts=now_wall_ts,
            now_monotonic=now_monotonic,
        )

    async def cancel_background_tasks(self) -> None:
        """取消并等待当前登记的后台任务。"""
        for task in list(self.bg_tasks):
            task.cancel()
        if self.bg_tasks:
            await asyncio.gather(*self.bg_tasks, return_exceptions=True)
