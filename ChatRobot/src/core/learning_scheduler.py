"""MUAI 长期学习、B 站低频自主探索与主动陪伴后台调度编排器。

本模块聚焦节拍编排、2 态 Readiness Gate、休眠/重启离线追赶与既有对外门面签名；
周期反思/巩固、视频学习、B 站自主浏览与本地感知维护等具体执行器已按域拆入 `core/scheduler/`。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from core.identifiers import (
    SessionId,
    SessionKind,
    UserId,
    extract_platform,
    get_session_kind,
    make_dm_session_id_for_user,
    normalize_session_id,
)
from core.lifecycle_wake import (
    DEFAULT_WAKE_PROBE_INTERVAL_SECONDS,
    SleepEpisode,
    WakeProbe,
    detect_shutdown_gap,
    read_persisted_heartbeat,
)
from core.memory import StoredMessage
from core.persona import ProactiveDecision
from core.persona.affect_flavors import (
    HABITUATION_WINDOW_SECONDS_DEFAULT,
    advance_flavors,
)
from core.runtime_context import RuntimeContext
from core.scheduler import (
    BILI_BROWSE_FAILURE_BACKOFF_SECONDS as _BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
)
from core.scheduler import (
    LEARNING_DAILY_INTERVAL_SECONDS as _LEARNING_DAILY_INTERVAL_SECONDS,
)
from core.scheduler import (
    LEARNING_MEDIA_PLACEHOLDERS as _LEARNING_MEDIA_PLACEHOLDERS,
)
from core.scheduler import (
    LEARNING_SNIPPET_MAX_MESSAGES as _LEARNING_SNIPPET_MAX_MESSAGES,
)
from core.scheduler import (
    build_watched_video_learning_material as _build_watched_video_learning_material,
)
from core.scheduler import (
    format_desensitized_group_snippet as _format_desensitized_group_snippet,
)
from core.scheduler import (
    learn_from_watched_videos as _learn_from_watched_videos,
)
from core.scheduler import (
    resolve_primary_owner_dm_target as _resolve_primary_owner_dm_target,
)
from core.scheduler import (
    run_bili_auto_browse_tick as _run_bili_auto_browse_tick,
)
from core.scheduler import (
    run_learning_tick as _run_learning_tick,
)
from core.scheduler import (
    run_local_perception_maintenance_tick as _run_local_perception_maintenance_tick,
)
from core.scheduler import (
    run_sleep_consolidation_if_sleeping as _run_sleep_consolidation_if_sleeping,
)
from core.simulation import ConsolidationReport, run_sleep_consolidation_batch
from platform_constants import BILI_PLATFORM_NAME, DEFAULT_IM_PLATFORM

if TYPE_CHECKING:
    from core.brain import BotBrain

logger = logging.getLogger("muai.bili.scheduler")

_LEARNING_INITIAL_DELAY_SECONDS: float = 60.0
_READINESS_RETRY_SLEEP_SECONDS: float = 10.0
_PROACTIVE_FAILURE_REASONS: frozenset[str] = frozenset(
    {"llm_error", "malformed_llm_output", "send_error", "send_failed", "error_backoff"}
)
__all__ = [
    "LearningScheduler",
    "_BILI_BROWSE_FAILURE_BACKOFF_SECONDS",
    "_LEARNING_DAILY_INTERVAL_SECONDS",
    "_LEARNING_MEDIA_PLACEHOLDERS",
    "_LEARNING_SNIPPET_MAX_MESSAGES",
]


class LearningScheduler:
    """负责 MUAI 后台节拍编排、2 态 Readiness Gate、休眠/重启离线追赶与任务执行器调度。"""

    def __init__(
        self,
        brain: BotBrain,
        *,
        runtime_ctx: RuntimeContext | None = None,
        video_watcher_getter: Callable[[], Any] | None = None,
        sleep_hours_getter: Callable[[], tuple[int, int]] | None = None,
        bili_comment_callback: Callable[[Any], Any] | None = None,
        started_at_ts: int | None = None,
    ) -> None:
        self._brain = brain
        self._runtime_ctx = (
            runtime_ctx if runtime_ctx is not None else RuntimeContext.from_host(brain)
        )
        self._video_watcher_getter = video_watcher_getter
        self._sleep_hours_getter = sleep_hours_getter
        self._bili_comment_callback = bili_comment_callback
        self._started_at_ts = int(started_at_ts if started_at_ts is not None else time.time())
        self._bili_interest_cooldowns: dict[str, int] = {}

    @property
    def _bili_empty_backoff_until_ts(self) -> int:
        return self._runtime_ctx.bili_browse.empty_backoff_until_ts

    @_bili_empty_backoff_until_ts.setter
    def _bili_empty_backoff_until_ts(self, value: int) -> None:
        self._runtime_ctx.bili_browse.empty_backoff_until_ts = max(0, int(value))

    @property
    def _bili_interest_cursor(self) -> int:
        return self._runtime_ctx.bili_browse.interest_cursor

    @_bili_interest_cursor.setter
    def _bili_interest_cursor(self, value: int) -> None:
        self._runtime_ctx.bili_browse.interest_cursor = max(0, int(value))

    @staticmethod
    def format_desensitized_group_snippet(
        messages: Sequence[StoredMessage],
        *,
        max_lines: int = _LEARNING_SNIPPET_MAX_MESSAGES,
    ) -> str:
        """将群聊消息整理为脱敏文本片段（去群号/去用户 ID/滤空图占位，供后台学习安全使用）。"""
        return _format_desensitized_group_snippet(messages, max_lines=max_lines)

    def record_group_learning_activity(
        self,
        session_id: SessionId,
        display_content: str,
    ) -> None:
        """记录有效非公域群聊消息增量（仅限非公域 SessionKind.GROUP，绝不纳入私聊或公域评论）。"""
        raw_sid = str(session_id or "").strip()
        if not raw_sid:
            return
        try:
            norm_sid = normalize_session_id(raw_sid)
            if (
                not norm_sid
                or get_session_kind(norm_sid) is not SessionKind.GROUP
                or extract_platform(norm_sid) == BILI_PLATFORM_NAME
            ):
                return
        except (TypeError, ValueError):
            return
        if (display_content or "").strip() in _LEARNING_MEDIA_PLACEHOLDERS:
            return
        ctx = self._runtime_ctx
        ctx.interest_pending_msgs[norm_sid] = ctx.interest_pending_msgs.get(norm_sid, 0) + 1
        ctx.knowledge_pending_msgs[norm_sid] = ctx.knowledge_pending_msgs.get(norm_sid, 0) + 1

    def _record_proactive_tick_outcome(
        self,
        results: list[ProactiveDecision],
        *,
        now_ts: int,
    ) -> None:
        """在主动分享调度完成后按成功/空结果/失败边界更新单调时钟与持久化状态。"""
        if not results:
            return
        ctx = self._runtime_ctx
        lifecycle = getattr(self._brain, "lifecycle_scheduler", None)
        error_until_ts = int(getattr(lifecycle, "error_until_ts", 0))
        any_sent = any(d.sent for d in results)
        has_failure = any(d.blocked_reason in _PROACTIVE_FAILURE_REASONS for d in results)
        if has_failure and not any_sent:
            ctx.proactive.error_until_ts = max(0, error_until_ts)
            return

        now_mono = time.monotonic()
        ctx.runtime.proactive_schedule.mark_run(now_mono)
        ctx.last_proactive_loop_ts = now_mono
        ctx.persist_proactive_state(
            last_run_wall_ts=now_ts,
            error_until_ts=error_until_ts,
            now_ts=now_ts,
        )

    def _resolve_primary_owner_dm_target(self) -> tuple[SessionId, UserId] | None:
        """解析唯一可写的非公域主人私聊会话（公域或未配置主人时静默返回 None）。"""
        return _resolve_primary_owner_dm_target(self._brain)

    async def run_proactive_tick(
        self,
        *,
        now_ts: int | None = None,
        local_hour: int | None = None,
        min_interval_seconds: int = 3600,
    ) -> list[ProactiveDecision]:
        """Phase 4 主动分享调度入口：统一通过 `runtime_ctx.adapters` 派发并校验全部 7 项硬门禁。"""
        b = self._brain
        ctx = self._runtime_ctx
        ts = int(now_ts if now_ts is not None else time.time())
        results: list[ProactiveDecision] = []
        for owner_uid in sorted(b.cfg.owner_users):
            plat = extract_platform(owner_uid, default=DEFAULT_IM_PLATFORM)
            adapter = ctx.adapters.get(plat) or ctx.adapters.get(DEFAULT_IM_PLATFORM)
            if adapter is None:
                continue
            dm_session_id = make_dm_session_id_for_user(owner_uid, default_platform=plat)
            recent = b.memory.get_recent_messages(dm_session_id, limit=1)
            last_chat_ts = recent[-1].created_at if recent else 0
            decision = await b.lifecycle_scheduler.evaluate_and_maybe_send(
                adapter=adapter,
                target_session_id=dm_session_id,
                last_chat_ts=last_chat_ts,
                now_ts=ts,
                local_hour=local_hour,
                min_interval_seconds=min_interval_seconds,
                is_muted=(dm_session_id in ctx.muted_sessions),
            )
            results.append(decision)
        self._record_proactive_tick_outcome(results, now_ts=ts)
        return results

    def run_sleep_consolidation_if_sleeping(
        self,
        ts: int,
        *,
        batch_size: int = 20,
    ) -> ConsolidationReport | None:
        """在 P1 休眠期执行单批确定性记忆巩固（先结算自然恢复，异常静默降级）。"""
        return _run_sleep_consolidation_if_sleeping(
            self._brain,
            ts,
            sleep_hours_getter=self._sleep_hours_getter,
            batch_size=batch_size,
        )

    async def run_learning_tick(self, now_ts: int | None = None) -> dict[str, Any]:
        """执行一轮 MUAI 四大长期学习模块调度（静默写库与日志，异常隔离不中断主循环）。"""
        return await _run_learning_tick(
            self._brain,
            self._runtime_ctx,
            now_ts=now_ts,
            sleep_consolidation_fn=self.run_sleep_consolidation_if_sleeping,
            video_learning_fn=self.learn_from_watched_videos,
        )

    def build_watched_video_learning_material(self, bvid_ref: str, fallback_summary: str) -> str:
        """优先读取 media_cache 中的视频客观资料，缺失时退回时间线摘要。"""
        return _build_watched_video_learning_material(self._brain, bvid_ref, fallback_summary)

    async def learn_from_watched_videos(self, ts: int, summary: dict[str, Any]) -> None:
        """抽取近期未学习过的 watched_video 客观摘要（按 source_ref_id 去重），送入兴趣与知识维护。"""
        await _learn_from_watched_videos(
            self._brain,
            self._runtime_ctx,
            ts,
            summary,
            material_builder=self.build_watched_video_learning_material,
        )

    async def run_bili_auto_browse_tick(
        self,
        *,
        now_ts: int | None = None,
        local_hour: int | None = None,
        force: bool = False,
    ) -> Any:
        """低频自主刷 B 站并汇总报告，成功后仅通知专用评论回调，并在成功/失败/空结果边界持久化调度态。"""
        return await _run_bili_auto_browse_tick(
            self._brain,
            self._runtime_ctx,
            now_ts=now_ts,
            local_hour=local_hour,
            force=force,
            started_at_ts=self._started_at_ts,
            interest_cooldowns=self._bili_interest_cooldowns,
            video_watcher_getter=self._video_watcher_getter,
            sleep_hours_getter=self._sleep_hours_getter,
            bili_comment_callback=self._bili_comment_callback,
        )

    async def run_local_perception_maintenance_tick(
        self,
        *,
        now_mono: float | None = None,
        max_stickers: int = 10,
    ) -> dict[str, Any]:
        """后台低频本地感知维护：释放空闲 ONNX 会话并按低预算增量刷新表情包 OCR 侧车缓存。"""
        return await _run_local_perception_maintenance_tick(
            self._brain,
            now_mono=now_mono,
            max_stickers=max_stickers,
        )

    async def handle_sleep_episode(
        self,
        episode: SleepEpisode,
        *,
        now_ts: int | None = None,
        now_mono: float | None = None,
    ) -> ConsolidationReport | None:
        """统一离线追赶：递增代次取消未外发任务、分段生理恢复、本地休眠巩固并置 local_ready=True。"""
        b = self._brain
        ctx = self._runtime_ctx
        ts = int(now_ts if now_ts is not None else episode.end_ts or time.time())
        mono = time.monotonic() if now_mono is None else float(now_mono)

        new_gen = ctx.lifecycle.advance_wake_generation(episode=episode, now_mono=mono)
        logger.info(
            "离线追赶启动: cause=%s detection_source=%s duration_sec=%d wake_gen=%d",
            episode.cause.value,
            episode.detection_source.value,
            episode.duration_sec,
            new_gen,
        )

        state_engine = getattr(b, "state_engine", None)
        if state_engine is not None:
            try:
                state_engine.advance_time(
                    ts,
                    local_hour=None,
                    update_last_active=False,
                )
            except Exception as exc:
                logger.warning("离线追赶[生理分段推进] 异常（已静默降级）: %s", exc)

        cfg = getattr(b, "cfg", None)
        affect_enabled = bool(getattr(cfg, "enable_affect_flavors", True))
        if (
            state_engine is not None
            and affect_enabled
            and ctx.lifecycle.offline_gap_detected
            and callable(getattr(state_engine, "get_affect_flavors", None))
            and callable(getattr(state_engine, "save_affect_flavors", None))
        ):
            try:
                hab_window = int(
                    getattr(
                        cfg,
                        "affect_flavors_habituation_window_seconds",
                        HABITUATION_WINDOW_SECONDS_DEFAULT,
                    )
                )
                current_affect = state_engine.get_affect_flavors()
                decayed_affect = advance_flavors(
                    current_affect,
                    ts,
                    offline_gap_detected=True,
                    habituation_window_seconds=hab_window,
                )
                state_engine.save_affect_flavors(decayed_affect)
            except Exception as exc:
                logger.warning("离线追赶[情绪味道自然衰减] 异常（已静默降级）: %s", exc)

        report: ConsolidationReport | None = None
        living_repo = getattr(getattr(b, "memory", None), "living", None)
        if living_repo is not None:
            try:
                report = run_sleep_consolidation_batch(living_repo, now_ts=ts, batch_size=20)
            except Exception as exc:
                logger.warning("离线追赶[本地休眠巩固] 异常（已静默降级）: %s", exc)

        ctx.lifecycle.mark_local_ready()
        return report

    async def bootstrap_lifecycle_on_startup(
        self,
        *,
        now_ts: int | None = None,
        now_mono: float | None = None,
    ) -> SleepEpisode | None:
        """启动生命周期追赶：严守「先读旧心跳 → 判定 SleepEpisode → 追赶就绪 → 最后写回心跳」顺序。"""
        ctx = self._runtime_ctx
        ts = int(now_ts if now_ts is not None else time.time())
        mono = time.monotonic() if now_mono is None else float(now_mono)

        prev_payload = read_persisted_heartbeat(ctx.scheduler_state_repo)
        prev_ts = 0
        if isinstance(prev_payload, Mapping):
            raw_prev = prev_payload.get("last_alive_heartbeat_ts", 0)
            if isinstance(raw_prev, (int, float)) and not isinstance(raw_prev, bool):
                prev_ts = max(0, int(raw_prev))

        episode = detect_shutdown_gap(prev_ts, ts)
        if episode is not None:
            await self.handle_sleep_episode(episode, now_ts=ts, now_mono=mono)
        else:
            ctx.lifecycle.mark_local_ready()

        ctx.lifecycle.persist_heartbeat(ctx.scheduler_state_repo, now_ts=ts, force=True)
        return episode

    def create_wake_probe(
        self,
        *,
        interval_seconds: float = DEFAULT_WAKE_PROBE_INTERVAL_SECONDS,
        wall_clock: Callable[[], float] | None = None,
        mono_clock: Callable[[], float] | None = None,
    ) -> WakeProbe:
        """构造与 learning_tick_seconds 解耦的独立 45s 短睡探针。"""
        ctx = self._runtime_ctx

        async def _on_episode(episode: SleepEpisode) -> None:
            mono = mono_clock() if mono_clock is not None else time.monotonic()
            await self.handle_sleep_episode(episode, now_ts=episode.end_ts, now_mono=mono)

        def _on_heartbeat(now_wall_ts: int) -> None:
            ctx.lifecycle.persist_heartbeat(
                ctx.scheduler_state_repo,
                now_ts=now_wall_ts,
                force=False,
            )

        return WakeProbe(
            on_sleep_episode=_on_episode,
            on_heartbeat=_on_heartbeat,
            interval_seconds=interval_seconds,
            wall_clock=wall_clock,
            mono_clock=mono_clock,
        )

    async def wake_probe_loop(
        self,
        *,
        stop_event: asyncio.Event | None = None,
        interval_seconds: float = DEFAULT_WAKE_PROBE_INTERVAL_SECONDS,
    ) -> None:
        """45s 独立短睡探针后台协程（优雅响应 stop_event 与任务取消）。"""
        probe = self.create_wake_probe(interval_seconds=interval_seconds)
        try:
            await probe.run_forever(stop_event=stop_event)
        except asyncio.CancelledError:
            logger.debug("WakeProbe 短睡探针已安全停止。")
            raise

    def can_run_background_task(
        self,
        *,
        required_platform: str | None = None,
        now_mono: float | None = None,
    ) -> bool:
        """按依赖作用域查询 2 态就绪门禁。"""
        return self._runtime_ctx.lifecycle.is_background_ready(
            required_platform=required_platform,
            now_mono=now_mono,
        )

    def _resolve_proactive_target_platforms(self) -> tuple[str, ...]:
        """解析当前已挂载实时外设且对应主人配置的目标平台集合（无外设时返回空元组不死锁）。"""
        b = self._brain
        ctx = self._runtime_ctx
        platforms: list[str] = []
        for owner_uid in sorted(getattr(getattr(b, "cfg", None), "owner_users", ())):
            plat = extract_platform(owner_uid, default=DEFAULT_IM_PLATFORM)
            adapter = ctx.adapters.get(plat) or ctx.adapters.get(DEFAULT_IM_PLATFORM)
            if adapter is None:
                continue
            target_plat = str(getattr(adapter, "platform_name", "") or plat).strip().lower() or plat
            if target_plat not in platforms:
                platforms.append(target_plat)
        return tuple(platforms)

    async def _run_cancellable_pre_dispatch(
        self,
        coro: Coroutine[Any, Any, Any],
    ) -> tuple[bool, Any]:
        """将后台只读/学习步骤放入受控子任务登记为未外发任务，唤醒时仅取消子任务不终止主循环。"""
        lifecycle = self._runtime_ctx.lifecycle
        gen = lifecycle.wake_generation
        child: asyncio.Task[Any] = asyncio.create_task(coro)
        with lifecycle.track_pre_dispatch_task(child):
            try:
                return True, await child
            except asyncio.CancelledError:
                if not child.done():
                    child.cancel()
                if lifecycle.wake_generation != gen:
                    logger.info("后台只读/学习步骤因系统唤醒代次切换已取消并延后重试")
                    return False, None
                raise

    async def run_scheduled_cycle(
        self,
        *,
        now_ts: int | None = None,
        now_mono: float | None = None,
    ) -> bool:
        """执行单轮按作用域隔离的后台调度，返回是否因 2 态就绪门禁暂缓了到期任务。"""
        b = self._brain
        ctx = self._runtime_ctx
        if b.cfg.reload_if_changed():
            b._sync_reloaded_config()

        ts = int(now_ts if now_ts is not None else time.time())
        mono = time.monotonic() if now_mono is None else float(now_mono)
        deferred = False

        # 1. 无平台依赖后台任务（长期学习 / B 站只读自主浏览）：仅依赖 local_ready + 30s 短稳定防抖
        if self.can_run_background_task(required_platform=None, now_mono=mono):
            if b.cfg.enable_auto_learning_loop:
                completed, _ = await self._run_cancellable_pre_dispatch(
                    b.run_learning_tick(now_ts=ts)
                )
                if not completed:
                    deferred = True
            else:
                self.run_sleep_consolidation_if_sleeping(ts)

            if b.cfg.enable_bili_auto_browse:
                try:
                    completed, _ = await self._run_cancellable_pre_dispatch(
                        b.run_bili_auto_browse_tick(now_ts=ts)
                    )
                    if not completed:
                        deferred = True
                except Exception as exc:
                    logger.warning("后台自主刷 B 站异常（已静默降级）: %s", exc)
        else:
            deferred = True

        # 2. 需要平台外发的主动分享：按目标平台校验 local_ready + is_platform_ready(platform, now_mono)
        #    严禁纳入未外发取消集，确保 outbound_intents 与外发 API 永不被唤醒强取消
        proactive_schedule = ctx.runtime.proactive_schedule
        if proactive_schedule.due(mono):
            target_platforms = self._resolve_proactive_target_platforms()
            if not target_platforms:
                proactive_schedule.mark_run(mono)
                ctx.last_proactive_loop_ts = mono
            elif all(
                self.can_run_background_task(required_platform=plat, now_mono=mono)
                for plat in target_platforms
            ):
                try:
                    results = await b.run_proactive_tick(now_ts=ts)
                except Exception as exc:
                    logger.warning("后台主动分享调度异常（已静默降级）: %s", exc)
                else:
                    if not results:
                        proactive_schedule.mark_run(mono)
                        ctx.last_proactive_loop_ts = mono
            else:
                deferred = True

        # 3. 纯本地感知空闲卸载与 OCR 侧车维护
        try:
            await self.run_local_perception_maintenance_tick(now_mono=mono)
        except Exception as exc:
            logger.warning("后台本地感知维护异常（已静默降级）: %s", type(exc).__name__)

        return deferred

    async def learning_loop(self) -> None:
        """后台常驻长期学习、自主探索与主动分享调度循环（支持 2 态就绪门禁短暂退让重试）。"""
        b = self._brain
        try:
            await asyncio.sleep(_LEARNING_INITIAL_DELAY_SECONDS)
            while True:
                deferred = await self.run_scheduled_cycle()
                tick_sleep = max(60.0, float(b.cfg.learning_tick_seconds))
                sleep_sec = (
                    min(_READINESS_RETRY_SLEEP_SECONDS, tick_sleep) if deferred else tick_sleep
                )
                await asyncio.sleep(sleep_sec)
        except asyncio.CancelledError:
            logger.debug("MUAI 长期学习后台循环已安全停止。")
            raise
