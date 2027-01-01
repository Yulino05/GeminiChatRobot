"""BotBrain 四大协作者共享的独立运行态容器与跨重启调度恢复辅助。

职责与边界：
- 仅依赖标准库与核心协议（`core.brain_runtime`、`core.identifiers`、`core.protocol`），
  严禁导入 `integrations/*`、`adapters/*` 或 `tools/*`；
- 集中承载原本挂在 `BotBrain` 上供 `LearningScheduler`、`ReplyPipeline`、`TriggerPolicy`
  与 `brain_dispatch` 读写的可变运行态字段，并组合无平台 `BrainRuntime`；
- 通过可选 `SchedulerStateRepository` 仅持久化窄 JSON 调度运行态（`scheduler:proactive` 与
  `scheduler:bili_browse`），所有短期内存字段（事件去重缓存、会话锁、学习待处理计数、
  静音会话集、未授权已见集合、已学视频引用集、统计计数、适配器表等）明确不落盘；
- 数据库读写异常静默降级并记录告警，绝不中断主循环或脏写内存状态。
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from core.brain_runtime import BrainRuntime
from core.identifiers import SessionId, UserId
from core.lifecycle_wake import LifecycleRuntimeState
from core.protocol import ChannelAdapter

if TYPE_CHECKING:
    from core.memory.scheduler_state_store import SchedulerStateRepository

logger = logging.getLogger("jiqimao.brain")

PROACTIVE_SCHEDULER_STATE_KEY: str = "scheduler:proactive"
BILI_BROWSE_SCHEDULER_STATE_KEY: str = "scheduler:bili_browse"


def coerce_non_negative_int(value: Any, *, default: int = 0) -> int:
    """将任意标量安全转换为非负整数，非法值或负数返回默认值。"""
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return default
        return max(0, int(value))
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return max(0, int(parsed))


def coerce_non_negative_float(value: Any, *, default: float = 0.0) -> float:
    """将任意标量安全转换为有限非负浮点数，非法值或负数返回默认值。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return max(0.0, parsed)


@dataclass
class BiliBrowseRuntimeState:
    """B 站低频自主浏览的跨重启可恢复调度运行态（对应 `scheduler:bili_browse`）。"""

    last_browse_ts: int = 0
    next_interval_sec: float = 0.0
    failure_until_ts: int = 0
    empty_backoff_until_ts: int = 0
    interest_cursor: int = 0

    def to_payload(self) -> dict[str, int | float]:
        return {
            "bili_last_browse_ts": coerce_non_negative_int(self.last_browse_ts),
            "bili_next_browse_interval_sec": coerce_non_negative_float(self.next_interval_sec),
            "bili_browse_failure_until_ts": coerce_non_negative_int(self.failure_until_ts),
            "bili_empty_backoff_until_ts": coerce_non_negative_int(self.empty_backoff_until_ts),
            "bili_interest_cursor": coerce_non_negative_int(self.interest_cursor),
        }

    def load_payload(self, payload: Mapping[str, Any]) -> None:
        self.last_browse_ts = coerce_non_negative_int(payload.get("bili_last_browse_ts", 0))
        self.next_interval_sec = coerce_non_negative_float(
            payload.get("bili_next_browse_interval_sec", 0.0)
        )
        self.failure_until_ts = coerce_non_negative_int(
            payload.get("bili_browse_failure_until_ts", 0)
        )
        self.empty_backoff_until_ts = coerce_non_negative_int(
            payload.get("bili_empty_backoff_until_ts", 0)
        )
        self.interest_cursor = coerce_non_negative_int(payload.get("bili_interest_cursor", 0))


class _LegacyHostBiliBrowseState(BiliBrowseRuntimeState):
    """仅为未装配 `RuntimeContext` 的旧测试桩对象同步 B 站浏览标量字段。"""

    def __init__(self, host: Any) -> None:
        self._host = host
        self._last_browse_ts = coerce_non_negative_int(getattr(host, "_last_bili_browse_ts", 0))
        self._next_interval_sec = coerce_non_negative_float(
            getattr(host, "_next_bili_browse_interval_sec", 0.0)
        )
        self._failure_until_ts = coerce_non_negative_int(
            getattr(host, "_bili_browse_failure_until_ts", 0)
        )
        self.empty_backoff_until_ts = 0
        self.interest_cursor = 0

    @property
    def last_browse_ts(self) -> int:
        if hasattr(self._host, "_last_bili_browse_ts"):
            return coerce_non_negative_int(getattr(self._host, "_last_bili_browse_ts", 0))
        return self._last_browse_ts

    @last_browse_ts.setter
    def last_browse_ts(self, value: int) -> None:
        norm = coerce_non_negative_int(value)
        self._last_browse_ts = norm
        if hasattr(self._host, "_last_bili_browse_ts"):
            self._host._last_bili_browse_ts = norm

    @property
    def next_interval_sec(self) -> float:
        if hasattr(self._host, "_next_bili_browse_interval_sec"):
            return coerce_non_negative_float(
                getattr(self._host, "_next_bili_browse_interval_sec", 0.0)
            )
        return self._next_interval_sec

    @next_interval_sec.setter
    def next_interval_sec(self, value: float) -> None:
        norm = coerce_non_negative_float(value)
        self._next_interval_sec = norm
        if hasattr(self._host, "_next_bili_browse_interval_sec"):
            self._host._next_bili_browse_interval_sec = norm

    @property
    def failure_until_ts(self) -> int:
        if hasattr(self._host, "_bili_browse_failure_until_ts"):
            return coerce_non_negative_int(getattr(self._host, "_bili_browse_failure_until_ts", 0))
        return self._failure_until_ts

    @failure_until_ts.setter
    def failure_until_ts(self, value: int) -> None:
        norm = coerce_non_negative_int(value)
        self._failure_until_ts = norm
        if hasattr(self._host, "_bili_browse_failure_until_ts"):
            self._host._bili_browse_failure_until_ts = norm


@dataclass
class ProactiveScheduleRuntimeState:
    """主动分享调度的跨重启墙钟运行态（对应 `scheduler:proactive`）。"""

    last_run_wall_ts: int = 0
    error_until_ts: int = 0

    def to_payload(self) -> dict[str, int]:
        return {
            "proactive_schedule_last_run_ts": coerce_non_negative_int(self.last_run_wall_ts),
            "proactive_error_until_ts": coerce_non_negative_int(self.error_until_ts),
        }

    def load_payload(self, payload: Mapping[str, Any]) -> None:
        self.last_run_wall_ts = coerce_non_negative_int(
            payload.get("proactive_schedule_last_run_ts", 0)
        )
        self.error_until_ts = coerce_non_negative_int(payload.get("proactive_error_until_ts", 0))


@dataclass
class RuntimeContext:
    """跨协作者共享的运行态容器（持久化调度态与纯内存态边界显式分离）。"""

    # 组合无平台底层运行时（事件去重缓存、会话锁、后台任务、发送消息 ID、proactive_schedule）
    runtime: BrainRuntime = field(default_factory=BrainRuntime)
    # 组合平台无关生命周期运行态（2 态就绪门控、唤醒代次、未外发取消表与一次性苏醒体感）
    lifecycle: LifecycleRuntimeState = field(default_factory=LifecycleRuntimeState)

    # 持久化调度运行态子对象（仅此两部分经 scheduler_state_repo 落盘）
    bili_browse: BiliBrowseRuntimeState = field(default_factory=BiliBrowseRuntimeState)
    proactive: ProactiveScheduleRuntimeState = field(default_factory=ProactiveScheduleRuntimeState)
    scheduler_state_repo: SchedulerStateRepository | None = None

    # 纯进程内可变运行态（明确不落盘）
    adapters: dict[str, ChannelAdapter] = field(default_factory=dict)
    muted_sessions: set[SessionId] = field(default_factory=set)
    seen_unallowed_groups: set[SessionId] = field(default_factory=set)
    seen_unallowed_users: set[UserId] = field(default_factory=set)
    interest_pending_msgs: dict[SessionId, int] = field(default_factory=dict)
    knowledge_pending_msgs: dict[SessionId, int] = field(default_factory=dict)
    learned_video_refs: set[str] = field(default_factory=set)
    last_interest_decay_ts: int = 0
    last_snapshot_ts: int = 0
    last_proactive_loop_ts: float = 0.0
    learning_tick_lock: asyncio.Lock | None = None
    learning_loop_task: asyncio.Task[Any] | None = None
    reply_count: int = 0
    cache_hit_count: int = 0

    _legacy_host: Any = field(default=None, repr=False, compare=False)

    def get_learning_tick_lock(self) -> asyncio.Lock:
        if self.learning_tick_lock is None:
            self.learning_tick_lock = asyncio.Lock()
        return self.learning_tick_lock

    def increment_reply_count(self) -> int:
        self.reply_count += 1
        if self._legacy_host is not None and hasattr(self._legacy_host, "_reply_count"):
            self._legacy_host._reply_count = self.reply_count
        return self.reply_count

    def increment_cache_hit_count(self) -> int:
        self.cache_hit_count += 1
        if self._legacy_host is not None and hasattr(self._legacy_host, "_cache_hit_count"):
            self._legacy_host._cache_hit_count = self.cache_hit_count
        return self.cache_hit_count

    def restore_from_store(
        self,
        *,
        now_wall_ts: float | None = None,
        now_monotonic: float | None = None,
    ) -> None:
        """启动时从 `scheduler_state_repo` 按 `state_key` 恢复调度运行态，异常静默降级。"""
        repo = self.scheduler_state_repo
        if repo is None:
            return

        try:
            proactive_payload = repo.get_payload(PROACTIVE_SCHEDULER_STATE_KEY)
            if isinstance(proactive_payload, Mapping):
                self.proactive.load_payload(proactive_payload)
                self.runtime.restore_proactive_schedule(
                    self.proactive.last_run_wall_ts,
                    now_wall_ts=now_wall_ts,
                    now_monotonic=now_monotonic,
                )
                if (
                    self.proactive.last_run_wall_ts > 0
                    and self.runtime.proactive_schedule.last_run_monotonic is not None
                ):
                    self.last_proactive_loop_ts = self.runtime.proactive_schedule.last_run_monotonic
        except Exception as exc:
            logger.warning(
                "恢复调度运行态 %s 失败（已静默降级为默认值）: %s",
                PROACTIVE_SCHEDULER_STATE_KEY,
                exc,
            )

        try:
            bili_payload = repo.get_payload(BILI_BROWSE_SCHEDULER_STATE_KEY)
            if isinstance(bili_payload, Mapping):
                self.bili_browse.load_payload(bili_payload)
        except Exception as exc:
            logger.warning(
                "恢复调度运行态 %s 失败（已静默降级为默认值）: %s",
                BILI_BROWSE_SCHEDULER_STATE_KEY,
                exc,
            )

    def persist_bili_browse_state(self, *, now_ts: int | None = None) -> bool:
        """原子持久化 `scheduler:bili_browse` 窄 JSON；仓储缺失或异常时静默降级。"""
        repo = self.scheduler_state_repo
        if repo is None:
            return False
        ts = coerce_non_negative_int(now_ts if now_ts is not None else int(time.time()))
        try:
            repo.save_state(
                BILI_BROWSE_SCHEDULER_STATE_KEY,
                self.bili_browse.to_payload(),
                now_ts=ts,
            )
            return True
        except Exception as exc:
            logger.warning(
                "持久化调度运行态 %s 失败（已静默降级）: %s",
                BILI_BROWSE_SCHEDULER_STATE_KEY,
                exc,
            )
            return False

    def persist_proactive_state(
        self,
        *,
        last_run_wall_ts: int | None = None,
        error_until_ts: int | None = None,
        now_ts: int | None = None,
    ) -> bool:
        """原子持久化 `scheduler:proactive` 窄 JSON，未显式传入的字段保留库内现有值。"""
        if last_run_wall_ts is not None:
            self.proactive.last_run_wall_ts = coerce_non_negative_int(last_run_wall_ts)
        if error_until_ts is not None:
            self.proactive.error_until_ts = coerce_non_negative_int(error_until_ts)

        repo = self.scheduler_state_repo
        if repo is None:
            return False

        ts = coerce_non_negative_int(now_ts if now_ts is not None else int(time.time()))
        try:
            merged_last_run = self.proactive.last_run_wall_ts
            merged_error_until = self.proactive.error_until_ts
            if last_run_wall_ts is None or error_until_ts is None:
                existing = repo.get_payload(PROACTIVE_SCHEDULER_STATE_KEY)
                if isinstance(existing, Mapping):
                    if last_run_wall_ts is None:
                        merged_last_run = coerce_non_negative_int(
                            existing.get("proactive_schedule_last_run_ts", merged_last_run)
                        )
                    if error_until_ts is None:
                        merged_error_until = coerce_non_negative_int(
                            existing.get("proactive_error_until_ts", merged_error_until)
                        )
            self.proactive.last_run_wall_ts = merged_last_run
            self.proactive.error_until_ts = merged_error_until
            repo.save_state(
                PROACTIVE_SCHEDULER_STATE_KEY,
                self.proactive.to_payload(),
                now_ts=ts,
            )
            return True
        except Exception as exc:
            logger.warning(
                "持久化调度运行态 %s 失败（已静默降级）: %s",
                PROACTIVE_SCHEDULER_STATE_KEY,
                exc,
            )
            return False

    @classmethod
    def from_host(cls, host: Any) -> RuntimeContext:
        """从宿主对象获取 `RuntimeContext`；若宿主为旧单测桩对象则构造兼容视图。"""
        existing = getattr(host, "runtime_ctx", None)
        if isinstance(existing, cls):
            return existing

        runtime = getattr(host, "_runtime", None)
        if not isinstance(runtime, BrainRuntime):
            runtime = BrainRuntime()
            legacy_bot_sent = getattr(host, "_bot_sent_msg_ids", None)
            if legacy_bot_sent is not None:
                runtime.bot_sent_msg_ids = legacy_bot_sent

        adapters = getattr(host, "_adapters", None)
        muted_sessions = getattr(host, "_muted_sessions", None)
        seen_groups = getattr(host, "_seen_unallowed_groups", None)
        seen_users = getattr(host, "_seen_unallowed_users", None)
        interest_pending = getattr(host, "_interest_pending_msgs", None)
        knowledge_pending = getattr(host, "_knowledge_pending_msgs", None)
        learned_videos = getattr(host, "_learned_video_refs", None)
        memory = getattr(host, "memory", None)
        scheduler_repo = getattr(memory, "scheduler_state", None)
        existing_lifecycle = getattr(host, "lifecycle", None)

        return cls(
            runtime=runtime,
            lifecycle=(
                existing_lifecycle
                if isinstance(existing_lifecycle, LifecycleRuntimeState)
                else LifecycleRuntimeState()
            ),
            bili_browse=_LegacyHostBiliBrowseState(host),
            scheduler_state_repo=scheduler_repo,
            adapters=adapters if isinstance(adapters, dict) else {},
            muted_sessions=muted_sessions if isinstance(muted_sessions, set) else set(),
            seen_unallowed_groups=seen_groups if isinstance(seen_groups, set) else set(),
            seen_unallowed_users=seen_users if isinstance(seen_users, set) else set(),
            interest_pending_msgs=interest_pending if isinstance(interest_pending, dict) else {},
            knowledge_pending_msgs=knowledge_pending if isinstance(knowledge_pending, dict) else {},
            learned_video_refs=learned_videos if isinstance(learned_videos, set) else set(),
            last_interest_decay_ts=coerce_non_negative_int(
                getattr(host, "_last_interest_decay_ts", 0)
            ),
            last_snapshot_ts=coerce_non_negative_int(getattr(host, "_last_snapshot_ts", 0)),
            last_proactive_loop_ts=coerce_non_negative_float(
                getattr(host, "_last_proactive_loop_ts", 0.0)
            ),
            learning_tick_lock=getattr(host, "_learning_tick_lock", None),
            learning_loop_task=getattr(host, "_learning_loop_task", None),
            reply_count=coerce_non_negative_int(getattr(host, "_reply_count", 0)),
            cache_hit_count=coerce_non_negative_int(getattr(host, "_cache_hit_count", 0)),
            _legacy_host=host,
        )
