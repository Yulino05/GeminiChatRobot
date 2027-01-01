"""桌面常态关机/休眠统一离线事实、短睡探针与 2 态就绪门控核心契约。

职责与边界：
- 纯 `core/` 领域模块：仅依赖标准库与可选 `SchedulerStateRepository` 类型声明，
  严禁导入 `adapters/*`、`integrations/*`、`tools/*` 或包含任何具体平台名；
- 冻结 `SleepEpisode`、`SleepEpisodeCause`、`SleepDetectionSource` 与纯检测函数
  `detect_os_sleep_wake()`、`detect_shutdown_gap()`、`format_wake_duration_hint()`；
- 冻结 `LifecycleRuntimeState`（2 态就绪门控、唤醒代次、未外发任务取消表、
  一次性苏醒体感读/核销分离与心跳读取/节流持久化）与可复用短睡探针 `WakeProbe`。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from core.memory.scheduler_state_store import SchedulerStateRepository

logger = logging.getLogger(__name__)

# 复用 schema v9 的 scheduler_runtime_state 窄 JSON 表（严禁包含敏感词或单调钟词根）
LIFECYCLE_HEARTBEAT_STATE_KEY: str = "scheduler:lifecycle_heartbeat"

DEFAULT_WAKE_PROBE_INTERVAL_SECONDS: float = 45.0
MIN_WAKE_PROBE_INTERVAL_SECONDS: float = 30.0
MAX_WAKE_PROBE_INTERVAL_SECONDS: float = 60.0
DEFAULT_SLEEP_MIN_GAP_SECONDS: float = 600.0
DEFAULT_PLATFORM_DEBOUNCE_SECONDS: float = 20.0
DEFAULT_WAKE_IO_SETTLE_SECONDS: float = 30.0
DEFAULT_WAKE_HINT_MIN_DURATION_SECONDS: int = 1800
DEFAULT_WAKE_HINT_TTL_SECONDS: float = 1500.0
DEFAULT_HEARTBEAT_PERSIST_INTERVAL_SECONDS: int = 300


class SleepEpisodeCause(StrEnum):
    """真实离线原因枚举（不混入生物钟夜间休眠）。"""

    OS_SLEEP = "os_sleep"
    SHUTDOWN = "shutdown"


class SleepDetectionSource(StrEnum):
    """离线事实检测来源枚举，用于日志审计与防误判归因。"""

    CLOCK_DRIFT = "clock_drift"
    PROBE_GAP = "probe_gap"
    STARTUP_HEARTBEAT = "startup_heartbeat"


@dataclass(frozen=True)
class SleepEpisode:
    """跨关机重启与进程内短/长休眠的统一不可变离线事实 DTO。"""

    start_ts: int
    end_ts: int
    cause: SleepEpisodeCause
    offline_gap_detected: bool
    detection_source: SleepDetectionSource

    def __post_init__(self) -> None:
        object.__setattr__(self, "start_ts", max(0, int(self.start_ts)))
        object.__setattr__(self, "end_ts", max(0, int(self.end_ts)))
        object.__setattr__(self, "cause", SleepEpisodeCause(self.cause))
        object.__setattr__(self, "offline_gap_detected", bool(self.offline_gap_detected))
        object.__setattr__(
            self,
            "detection_source",
            SleepDetectionSource(self.detection_source),
        )

    @property
    def duration_sec(self) -> int:
        return max(0, self.end_ts - self.start_ts)


def clamp_wake_probe_interval(interval_seconds: float) -> float:
    """将短睡探针周期钳制在 [30.0, 60.0] 秒，非法值回退 45.0 秒。"""
    try:
        parsed = float(interval_seconds)
    except (TypeError, ValueError):
        return DEFAULT_WAKE_PROBE_INTERVAL_SECONDS
    if not math.isfinite(parsed):
        return DEFAULT_WAKE_PROBE_INTERVAL_SECONDS
    return max(MIN_WAKE_PROBE_INTERVAL_SECONDS, min(MAX_WAKE_PROBE_INTERVAL_SECONDS, parsed))


def detect_os_sleep_wake(
    last_wall_ts: float,
    now_wall_ts: float,
    last_mono_ts: float,
    now_mono_ts: float,
    *,
    probe_interval_seconds: float = DEFAULT_WAKE_PROBE_INTERVAL_SECONDS,
    min_gap_seconds: float = DEFAULT_SLEEP_MIN_GAP_SECONDS,
) -> SleepEpisode | None:
    """双信号判定进程内系统休眠唤醒。

    1. 信号 A（`CLOCK_DRIFT`，优先归因）：`(wall_dt - mono_dt) >= min_gap_seconds`；
    2. 信号 B（`PROBE_GAP`，兜底系统单调钟随休眠推进）：
       `wall_dt >= max(probe_interval_seconds * 4.0, min_gap_seconds)`。
    """
    vals = (last_wall_ts, now_wall_ts, last_mono_ts, now_mono_ts)
    if any(not math.isfinite(float(v)) for v in vals):
        return None
    wall_dt = float(now_wall_ts) - float(last_wall_ts)
    mono_dt = float(now_mono_ts) - float(last_mono_ts)
    if wall_dt <= 0.0 or mono_dt < 0.0:
        return None

    threshold = max(1.0, float(min_gap_seconds))
    clock_drift = wall_dt - mono_dt
    if clock_drift >= threshold:
        return SleepEpisode(
            start_ts=int(last_wall_ts),
            end_ts=int(now_wall_ts),
            cause=SleepEpisodeCause.OS_SLEEP,
            offline_gap_detected=True,
            detection_source=SleepDetectionSource.CLOCK_DRIFT,
        )

    probe_gap_threshold = max(max(0.0, float(probe_interval_seconds)) * 4.0, threshold)
    if wall_dt >= probe_gap_threshold:
        return SleepEpisode(
            start_ts=int(last_wall_ts),
            end_ts=int(now_wall_ts),
            cause=SleepEpisodeCause.OS_SLEEP,
            offline_gap_detected=True,
            detection_source=SleepDetectionSource.PROBE_GAP,
        )
    return None


def detect_shutdown_gap(
    last_alive_heartbeat_ts: int | float,
    now_wall_ts: int | float,
    *,
    min_gap_seconds: float = DEFAULT_SLEEP_MIN_GAP_SECONDS,
) -> SleepEpisode | None:
    """根据启动前读取的旧存活心跳判定跨关机离线间隔。"""
    if not math.isfinite(float(last_alive_heartbeat_ts)) or not math.isfinite(float(now_wall_ts)):
        return None
    prev_ts = int(last_alive_heartbeat_ts)
    now_ts = int(now_wall_ts)
    if prev_ts <= 0 or now_ts <= prev_ts:
        return None
    threshold = max(1.0, float(min_gap_seconds))
    if float(now_ts - prev_ts) >= threshold:
        return SleepEpisode(
            start_ts=prev_ts,
            end_ts=now_ts,
            cause=SleepEpisodeCause.SHUTDOWN,
            offline_gap_detected=True,
            detection_source=SleepDetectionSource.STARTUP_HEARTBEAT,
        )
    return None


def format_wake_duration_hint(
    episode: SleepEpisode,
    *,
    min_duration_seconds: int = DEFAULT_WAKE_HINT_MIN_DURATION_SECONDS,
) -> str:
    """为离线时长 >= 30 分钟的 `SleepEpisode` 生成简短客观中文时长线索；更短返回空串。"""
    duration = episode.duration_sec
    if duration < max(0, int(min_duration_seconds)):
        return ""
    if duration < 2700:
        return "刚小眯了一会儿醒来"
    if duration < 5400:
        return "刚小眯了约 1 小时醒来"
    hours = max(2, round(duration / 3600))
    return f"刚睡了约 {hours} 小时醒来"


def read_persisted_heartbeat(repo: SchedulerStateRepository | None) -> dict[str, Any] | None:
    """只读读取持久化存活心跳（绝不在判定前覆写；仓储缺失或异常静默返回 None）。"""
    if repo is None:
        return None
    try:
        payload = repo.get_payload(LIFECYCLE_HEARTBEAT_STATE_KEY)
    except Exception as exc:
        logger.warning(
            "读取生命周期心跳 %s 失败（已静默降级）: %s", LIFECYCLE_HEARTBEAT_STATE_KEY, exc
        )
        return None
    if isinstance(payload, Mapping):
        return dict(payload)
    return None


def _current_task_or_none() -> asyncio.Task[Any] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


@dataclass
class LifecycleRuntimeState:
    """核心生命周期共享运行态：2 态就绪门控、唤醒代次、未外发取消表与一次性苏醒体感。"""

    local_ready: bool = False
    adapter_ready_since: dict[str, float] = field(default_factory=dict)
    wake_io_settle_until_mono: float = 0.0
    wake_generation: int = 0
    last_sleep_episode: SleepEpisode | None = None
    offline_gap_detected: bool = False

    _pre_dispatch_tasks: set[asyncio.Task[Any]] = field(default_factory=set, repr=False)
    _wake_hint_text: str = field(default="", repr=False)
    _wake_hint_expires_mono: float = field(default=0.0, repr=False)
    _wake_hint_generation: int = field(default=0, repr=False)
    _wake_hint_consumed: bool = field(default=False, repr=False)
    _last_persisted_heartbeat_ts: int = field(default=0, repr=False)

    @staticmethod
    def _normalize_platform(platform: str) -> str:
        return str(platform or "").strip().lower()

    def _clear_wake_hint(self) -> None:
        self._wake_hint_text = ""
        self._wake_hint_expires_mono = 0.0
        self._wake_hint_generation = 0
        self._wake_hint_consumed = False

    def mark_local_ready(self) -> None:
        """标记本地状态追赶与休眠巩固已完成。"""
        self.local_ready = True

    def on_platform_connection_change(
        self,
        platform: str,
        connected: bool,
        *,
        now_mono: float | None = None,
    ) -> None:
        """由组合根转入平台连接状态变更：上线记录稳态起点，断线立即移除就绪标记。"""
        key = self._normalize_platform(platform)
        if not key:
            return
        if connected:
            if key not in self.adapter_ready_since:
                self.adapter_ready_since[key] = (
                    time.monotonic() if now_mono is None else float(now_mono)
                )
        else:
            self.adapter_ready_since.pop(key, None)

    def is_platform_ready(
        self,
        platform: str,
        now_mono: float | None = None,
        *,
        debounce_seconds: float = DEFAULT_PLATFORM_DEBOUNCE_SECONDS,
    ) -> bool:
        """判定指定平台是否已握手并连续稳定满 `debounce_seconds`（默认 20.0s）。"""
        key = self._normalize_platform(platform)
        since = self.adapter_ready_since.get(key)
        if since is None:
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        return (now - since) >= max(0.0, float(debounce_seconds))

    def is_background_ready(
        self,
        *,
        required_platform: str | None = None,
        now_mono: float | None = None,
        platform_debounce_seconds: float = DEFAULT_PLATFORM_DEBOUNCE_SECONDS,
    ) -> bool:
        """按作用域判定后台任务是否满足 2 态就绪门禁。

        - 声明 `required_platform` 时：需同时满足 `local_ready` 与该平台稳定防抖；
        - 未声明 `required_platform` 时：仅依赖 `local_ready` 与唤醒短联网稳定窗口
          （默认 30s），绝不被任何单平台断线或缺失适配器阻塞。
        """
        if not self.local_ready:
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        platform_key = self._normalize_platform(required_platform or "")
        if platform_key:
            return self.is_platform_ready(
                platform_key,
                now,
                debounce_seconds=platform_debounce_seconds,
            )
        return now >= self.wake_io_settle_until_mono

    @contextmanager
    def track_pre_dispatch_task(
        self,
        task: asyncio.Task[Any] | None = None,
    ) -> Iterator[asyncio.Task[Any] | None]:
        """登记尚未进入外发阶段的在途任务；退出上下文后立即注销，确保外发阶段永不被强取消。"""
        target = task if task is not None else _current_task_or_none()
        if target is not None:
            self._pre_dispatch_tasks.add(target)
        try:
            yield target
        finally:
            if target is not None:
                self._pre_dispatch_tasks.discard(target)

    def cancel_pre_dispatch_tasks(self) -> int:
        """仅取消当前仍在未外发登记集中的在途任务，返回实际触发取消的任务数。"""
        tasks = list(self._pre_dispatch_tasks)
        self._pre_dispatch_tasks.clear()
        cancelled = 0
        for task in tasks:
            if not task.done():
                task.cancel()
                cancelled += 1
        return cancelled

    def advance_wake_generation(
        self,
        *,
        episode: SleepEpisode | None = None,
        now_mono: float | None = None,
        io_settle_seconds: float = DEFAULT_WAKE_IO_SETTLE_SECONDS,
        wake_hint_ttl_seconds: float = DEFAULT_WAKE_HINT_TTL_SECONDS,
        min_hint_duration_seconds: int = DEFAULT_WAKE_HINT_MIN_DURATION_SECONDS,
    ) -> int:
        """进入新唤醒代次：递增代次、取消未外发在途任务、重置本地就绪与短稳定窗口并刷新一次性苏醒体感。"""
        now = time.monotonic() if now_mono is None else float(now_mono)
        self.wake_generation += 1
        self.cancel_pre_dispatch_tasks()
        self.local_ready = False
        self.wake_io_settle_until_mono = now + max(0.0, float(io_settle_seconds))

        if episode is not None:
            self.last_sleep_episode = episode
            self.offline_gap_detected = bool(episode.offline_gap_detected)
            hint = format_wake_duration_hint(
                episode,
                min_duration_seconds=min_hint_duration_seconds,
            )
            if hint:
                self._wake_hint_text = hint
                self._wake_hint_expires_mono = now + max(0.0, float(wake_hint_ttl_seconds))
                self._wake_hint_generation = self.wake_generation
                self._wake_hint_consumed = False
            else:
                self._clear_wake_hint()
        else:
            self._clear_wake_hint()

        return self.wake_generation

    def peek_wake_hint(self, *, now_mono: float | None = None) -> str:
        """只读读取当前有效的一次性苏醒体感（不核销；到期自动清理）。"""
        if not self._wake_hint_text or self._wake_hint_consumed:
            return ""
        now = time.monotonic() if now_mono is None else float(now_mono)
        if now >= self._wake_hint_expires_mono:
            self._clear_wake_hint()
            return ""
        return self._wake_hint_text

    def consume_wake_hint(self, expected_generation: int | None = None) -> bool:
        """核销一次性苏醒体感（仅允许在确认发送成功后调用一次）。"""
        if not self._wake_hint_text or self._wake_hint_consumed:
            return False
        if expected_generation is not None and self._wake_hint_generation != expected_generation:
            return False
        self._wake_hint_consumed = True
        self._wake_hint_text = ""
        self._wake_hint_expires_mono = 0.0
        return True

    def build_heartbeat_payload(self, *, now_ts: int) -> dict[str, int | str]:
        """构造 `scheduler:lifecycle_heartbeat` 窄 JSON 负载（仅含墙钟整型与短枚举）。"""
        episode = self.last_sleep_episode
        return {
            "last_alive_heartbeat_ts": max(0, int(now_ts)),
            "last_wake_ts": max(0, int(episode.end_ts)) if episode is not None else 0,
            "last_sleep_cause": episode.cause.value if episode is not None else "",
            "last_sleep_duration_sec": max(0, int(episode.duration_sec))
            if episode is not None
            else 0,
        }

    def read_persisted_heartbeat(
        self,
        repo: SchedulerStateRepository | None,
    ) -> dict[str, Any] | None:
        """只读读取旧持久化心跳，便于启动路径严格遵循先读后判再写顺序。"""
        return read_persisted_heartbeat(repo)

    def persist_heartbeat(
        self,
        repo: SchedulerStateRepository | None,
        *,
        now_ts: int,
        force: bool = False,
        min_interval_seconds: int = DEFAULT_HEARTBEAT_PERSIST_INTERVAL_SECONDS,
    ) -> bool:
        """节流持久化当前存活心跳（默认每 300s 最多写库一次；异常静默降级）。"""
        if repo is None:
            return False
        ts = max(0, int(now_ts))
        min_interval = max(0, int(min_interval_seconds))
        if (
            not force
            and self._last_persisted_heartbeat_ts > 0
            and (ts - self._last_persisted_heartbeat_ts) < min_interval
        ):
            return False
        try:
            repo.save_state(
                LIFECYCLE_HEARTBEAT_STATE_KEY,
                self.build_heartbeat_payload(now_ts=ts),
                now_ts=ts,
            )
            self._last_persisted_heartbeat_ts = ts
            return True
        except Exception as exc:
            logger.warning(
                "持久化生命周期心跳 %s 失败（已静默降级）: %s",
                LIFECYCLE_HEARTBEAT_STATE_KEY,
                exc,
            )
            return False


class WakeProbe:
    """独立轻量短睡探针（默认 45s 周期，与学习调度长心跳彻底解耦）。"""

    def __init__(
        self,
        *,
        on_sleep_episode: Callable[[SleepEpisode], Awaitable[None]],
        on_heartbeat: Callable[[int], Awaitable[None] | None] | None = None,
        interval_seconds: float = DEFAULT_WAKE_PROBE_INTERVAL_SECONDS,
        min_gap_seconds: float = DEFAULT_SLEEP_MIN_GAP_SECONDS,
        wall_clock: Callable[[], float] | None = None,
        mono_clock: Callable[[], float] | None = None,
    ) -> None:
        self.interval_seconds: float = clamp_wake_probe_interval(interval_seconds)
        self.min_gap_seconds: float = max(1.0, float(min_gap_seconds))
        self._on_sleep_episode = on_sleep_episode
        self._on_heartbeat = on_heartbeat
        self._wall_clock: Callable[[], float] = wall_clock or time.time
        self._mono_clock: Callable[[], float] = mono_clock or time.monotonic
        self._last_wall_ts: float = float(self._wall_clock())
        self._last_mono_ts: float = float(self._mono_clock())

    def reset_baseline(self) -> None:
        """重置探针时钟基线为当前时刻。"""
        self._last_wall_ts = float(self._wall_clock())
        self._last_mono_ts = float(self._mono_clock())

    async def step(self) -> SleepEpisode | None:
        """执行单轮探针检查：先读旧基线判定离线事实并回调，最后刷新存活心跳。"""
        now_wall = float(self._wall_clock())
        now_mono = float(self._mono_clock())
        episode = detect_os_sleep_wake(
            self._last_wall_ts,
            now_wall,
            self._last_mono_ts,
            now_mono,
            probe_interval_seconds=self.interval_seconds,
            min_gap_seconds=self.min_gap_seconds,
        )
        self._last_wall_ts = now_wall
        self._last_mono_ts = now_mono

        if episode is not None:
            logger.info(
                "WakeProbe 检测到系统休眠唤醒: cause=%s detection_source=%s duration_sec=%d",
                episode.cause.value,
                episode.detection_source.value,
                episode.duration_sec,
            )
            await self._on_sleep_episode(episode)

        if self._on_heartbeat is not None:
            hb_result = self._on_heartbeat(int(now_wall))
            if inspect.isawaitable(hb_result):
                await hb_result
        return episode

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        """按探针周期常驻运行；收到 stop_event 或任务取消时立即退出。"""
        while True:
            if stop_event is not None:
                if stop_event.is_set():
                    return
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=self.interval_seconds)
                    return
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(self.interval_seconds)

            try:
                await self.step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("WakeProbe 单轮检查异常（已静默降级并继续运行）: %s", exc)
