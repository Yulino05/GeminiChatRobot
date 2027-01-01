"""MUAI 长期学习、B 站低频自主探索与主动陪伴后台调度器（从 BotBrain 抽离的协作器）。"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable, Coroutine, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.content_assets import StickerManager, StickerOcrEntry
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
from core.llm_context import apply_thinking_token_floor
from core.memory import StoredMessage
from core.memory.living_memory_store import is_writable_private_session
from core.persona import ProactiveDecision, is_in_sleep_hours
from core.persona.affect_flavors import (
    HABITUATION_WINDOW_SECONDS_DEFAULT,
    advance_flavors,
)
from core.runtime_context import RuntimeContext
from core.simulation import ConsolidationReport, run_sleep_consolidation_batch
from core.token_budget import BudgetPriority
from platform_constants import BILI_PLATFORM_NAME, DEFAULT_IM_PLATFORM
from skills.video_watcher.protocols import BrowseOutcome, BrowseStatus

if TYPE_CHECKING:
    from core.brain import BotBrain

logger = logging.getLogger("muai.bili.scheduler")

_LEARNING_INITIAL_DELAY_SECONDS: float = 60.0
_READINESS_RETRY_SLEEP_SECONDS: float = 10.0
_LEARNING_DAILY_INTERVAL_SECONDS: int = 86400
_BILI_BROWSE_FAILURE_BACKOFF_SECONDS: int = 15 * 60
_LEARNING_SNIPPET_MAX_MESSAGES: int = 25
_LEARNING_MEDIA_PLACEHOLDERS: frozenset[str] = frozenset(
    {"", "[图片/表情包]", "[大表情]", "[QQ小黄脸]", "（发了一张表情包）", "[非文本消息]"}
)
_PROACTIVE_FAILURE_REASONS: frozenset[str] = frozenset(
    {"llm_error", "malformed_llm_output", "send_error", "send_failed", "error_backoff"}
)


class LearningScheduler:
    """负责 MUAI 四大长期学习模块、watched_video 学习闭环、自主只读刷 B 站与主动分享调度。"""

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
        lines: list[str] = []
        for m in messages:
            text = (m.content or "").strip()
            if m.image_caption:
                text = f"{text}（图：{m.image_caption}）" if text else f"（图：{m.image_caption}）"
            if text in _LEARNING_MEDIA_PLACEHOLDERS:
                continue
            speaker = "我" if m.role == "assistant" else "群友"
            lines.append(f"{speaker}: {text[:160]}")
        return "\n".join(lines[-max(1, int(max_lines)) :])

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
        owner_users = getattr(getattr(self._brain, "cfg", None), "owner_users", ())
        for owner_uid in sorted(owner_users):
            clean_uid = str(owner_uid or "").strip()
            if not clean_uid:
                continue
            plat = extract_platform(clean_uid, default=DEFAULT_IM_PLATFORM)
            dm_session_id = make_dm_session_id_for_user(clean_uid, default_platform=plat)
            if not is_writable_private_session(dm_session_id):
                continue
            return dm_session_id, clean_uid
        return None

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
        b = self._brain
        memory = getattr(b, "memory", None)
        living_repo = getattr(memory, "living", None)
        state_engine = getattr(b, "state_engine", None)
        if living_repo is None or state_engine is None:
            return None
        try:
            hour = time.localtime(ts).tm_hour
            st = state_engine.advance_time(
                ts,
                local_hour=hour,
                update_last_active=False,
            )
            sleep_hours = (
                self._sleep_hours_getter()
                if self._sleep_hours_getter is not None
                else getattr(getattr(state_engine, "knobs", None), "sleep_hours", (0, 0))
            )
            if st.activity_mode != "休眠" and not is_in_sleep_hours(hour, sleep_hours):
                return None
            report = run_sleep_consolidation_batch(
                living_repo,
                now_ts=ts,
                batch_size=batch_size,
            )
            if (
                report.promoted_ids
                or report.approval_required_ids
                or report.memories_expired
                or report.memories_revoked_by_tombstone
                or report.notes_expired
            ):
                logger.info(
                    "长期学习[休眠巩固] 晋升=%d 待审批=%d 记忆过期=%d 墓碑撤销=%d 纸条过期=%d",
                    len(report.promoted_ids),
                    len(report.approval_required_ids),
                    report.memories_expired,
                    report.memories_revoked_by_tombstone,
                    report.notes_expired,
                )
            return report
        except Exception as exc:
            logger.warning("长期学习[休眠巩固] 异常（已静默降级）: %s", exc)
            return None

    async def run_learning_tick(self, now_ts: int | None = None) -> dict[str, Any]:
        """执行一轮 MUAI 四大长期学习模块调度（静默写库与日志，异常隔离不中断主循环）。"""
        b = self._brain
        ctx = self._runtime_ctx
        ts = int(now_ts if now_ts is not None else time.time())
        summary: dict[str, Any] = {
            "interests_decayed": 0,
            "interests_updated": 0,
            "reflection_ran": False,
            "drift_checked": False,
            "knowledge_notes_written": 0,
            "snapshot_created": False,
            "sleep_consolidation": None,
        }
        async with ctx.get_learning_tick_lock():
            summary["sleep_consolidation"] = self.run_sleep_consolidation_if_sleeping(ts)

            # 1. 可培养兴趣演化 + 7 天静默遗忘衰减
            if b.cfg.enable_interest_evolution:
                if (ts - ctx.last_interest_decay_ts) >= _LEARNING_DAILY_INTERVAL_SECONDS:
                    try:
                        decayed = b.interest_service.decay_stale_interests(ts)
                        ctx.last_interest_decay_ts = ts
                        summary["interests_decayed"] = decayed
                        if decayed > 0:
                            logger.info("长期学习[兴趣衰减] 已衰减 %d 条 7 天未提及兴趣", decayed)
                    except Exception as exc:
                        logger.warning("长期学习[兴趣衰减] 异常: %s", exc)

                threshold = b.cfg.interest_evolution_interval_messages
                ready_sids = [
                    sid for sid, cnt in list(ctx.interest_pending_msgs.items()) if cnt >= threshold
                ]
                for sid in ready_sids:
                    recent = b.memory.get_recent_messages(sid, limit=_LEARNING_SNIPPET_MAX_MESSAGES)
                    snippet = self.format_desensitized_group_snippet(recent)
                    if not snippet:
                        ctx.interest_pending_msgs[sid] = 0
                        continue
                    prev_err_ts = b.interest_service._last_error_ts
                    if (
                        prev_err_ts > 0
                        and (ts - prev_err_ts) < b.interest_service._error_cooldown_seconds
                    ):
                        continue
                    try:
                        updated = await b.interest_service.evaluate_and_update(
                            snippet,
                            now_ts=ts,
                            weight=b.cfg.qq_interest_weight,
                        )
                        if b.interest_service._last_error_ts == prev_err_ts:
                            ctx.interest_pending_msgs[sid] = 0
                        summary["interests_updated"] += len(updated)
                        if updated:
                            logger.info(
                                "长期学习[兴趣演化] 会话 %s 更新 %d 条兴趣: %s",
                                sid,
                                len(updated),
                                "、".join(f"{it.topic}({it.score:.0f})" for it in updated),
                            )
                    except Exception as exc:
                        logger.warning("长期学习[兴趣演化] 会话 %s 异常: %s", sid, exc)

            # 2. 夜间反思与慢语义校准（零事件当日 0 Token 跳过；严禁读取私聊原话）
            if b.cfg.enable_daily_reflection:
                try:
                    since_ts = ts - _LEARNING_DAILY_INTERVAL_SECONDS
                    today_summaries = b.memory.get_recent_group_summaries_since(
                        since_ts=since_ts,
                        limit=6,
                    )
                    if not today_summaries:
                        day_group_msgs = b.memory.get_recent_group_messages_since(
                            since_ts=since_ts,
                            limit=30,
                        )
                        fallback_snippet = self.format_desensitized_group_snippet(
                            day_group_msgs,
                            max_lines=12,
                        )
                        if fallback_snippet:
                            today_summaries = [fallback_snippet]
                    owner_target = self._resolve_primary_owner_dm_target()
                    owner_dm_sid = owner_target[0] if owner_target is not None else None
                    owner_uid = owner_target[1] if owner_target is not None else ""
                    refl = await b.reflection_service.run_daily_reflection(
                        now_ts=ts,
                        today_summaries=today_summaries,
                        trigger_hour=b.cfg.reflection_trigger_hour,
                        living_repo=getattr(b.memory, "living", None),
                        owner_dm_session_id=owner_dm_sid,
                        owner_user_id=owner_uid,
                    )
                    if refl is not None:
                        summary["reflection_ran"] = True
                        logger.info(
                            "长期学习[夜间反思] 已生成日记 (event_id=%d, mood_shift=%+d)",
                            refl.timeline_event_id,
                            refl.tomorrow_mood_shift,
                        )
                except Exception as exc:
                    logger.warning("长期学习[夜间反思] 异常: %s", exc)

            # 3. 独立周度风格漂移检查（每 7 天对照 id_snapshot.md，严禁修改快照）
            if b.cfg.enable_weekly_drift_check:
                try:
                    drift = await b.reflection_service.run_weekly_drift_check(now_ts=ts)
                    if drift is not None:
                        summary["drift_checked"] = True
                        logger.info(
                            "长期学习[周度漂移检查] 完成 (has_drift=%s, tag=%s)",
                            drift.has_drift,
                            drift.drift_tag,
                        )
                except Exception as exc:
                    logger.warning("长期学习[周度漂移检查] 异常: %s", exc)

            # 4. 实例自我知识库自动归档（prepare->validate->commit）与定期 zip 快照
            if b.cfg.enable_self_knowledge_maintenance:
                kb_threshold = b.cfg.self_knowledge_interval_messages
                ready_kb_sids = [
                    sid
                    for sid, cnt in list(ctx.knowledge_pending_msgs.items())
                    if cnt >= kb_threshold
                ]
                kb_caller = b._make_bg_structured_caller("自我知识库维护")
                for sid in ready_kb_sids:
                    recent = b.memory.get_recent_messages(sid, limit=_LEARNING_SNIPPET_MAX_MESSAGES)
                    snippet = self.format_desensitized_group_snippet(recent)
                    if not snippet:
                        ctx.knowledge_pending_msgs[sid] = 0
                        continue
                    try:
                        decision, note = await b.knowledge_maintainer.process_candidate(
                            raw_content=snippet,
                            source_trust="medium",
                            source_ref=f"group_batch:{ts}",
                            llm_caller=kb_caller,
                            now_ts=ts,
                        )
                        if decision.rejected_reason != "empty_or_malformed_proposal":
                            ctx.knowledge_pending_msgs[sid] = 0
                        if note is not None:
                            summary["knowledge_notes_written"] += 1
                            logger.info(
                                "长期学习[自我知识库] %s 笔记 %s (%s)",
                                decision.action,
                                note.id,
                                note.title,
                            )
                    except Exception as exc:
                        logger.warning("长期学习[自我知识库] 会话 %s 异常: %s", sid, exc)

            # 4.5 纳入近期未学习过的 B 站视频（watched_video）客观摘要，以标准权重 1.0 参与兴趣与知识演化
            await self.learn_from_watched_videos(ts, summary)

            if b.cfg.enable_self_knowledge_maintenance:
                if (summary["reflection_ran"] or summary["knowledge_notes_written"] > 0) and (
                    (ts - ctx.last_snapshot_ts) >= _LEARNING_DAILY_INTERVAL_SECONDS
                ):
                    try:
                        snap = b.knowledge_maintainer.create_snapshot(now_ts=ts)
                        ctx.last_snapshot_ts = ts
                        summary["snapshot_created"] = True
                        logger.info(
                            "长期学习[实例快照] 已创建备份 %s (%d bytes)",
                            snap.snapshot_id,
                            snap.size_bytes,
                        )
                    except Exception as exc:
                        logger.warning("长期学习[实例快照] 备份失败: %s", exc)

        return summary

    def build_watched_video_learning_material(self, bvid_ref: str, fallback_summary: str) -> str:
        """优先读取 media_cache 中的视频客观资料，缺失时退回时间线摘要。"""
        clean_ref = (bvid_ref or "").strip()
        if clean_ref:
            cache_key = clean_ref if clean_ref.startswith("video:") else f"video:bili:{clean_ref}"
            data = self._brain.memory.assets.get_media_cache(cache_key)
            if isinstance(data, dict):
                title = str(data.get("title") or "").strip()
                author = str(data.get("author") or "").strip()
                obj_summary = str(data.get("summary") or "").strip()
                hooks = data.get("hooks") if isinstance(data.get("hooks"), list) else []
                parts = [
                    f"观看视频：《{title}》（UP主：{author}）" if title else "",
                    f"客观摘要：{obj_summary}" if obj_summary else "",
                    f"看点：{'；'.join(str(h) for h in hooks[:4])}" if hooks else "",
                ]
                text = "\n".join(p for p in parts if p).strip()
                if text:
                    return text
        return (fallback_summary or "").strip()

    async def learn_from_watched_videos(self, ts: int, summary: dict[str, Any]) -> None:
        """抽取近期未学习过的 watched_video 客观摘要（按 source_ref_id 去重），送入兴趣与知识维护。"""
        b = self._brain
        ctx = self._runtime_ctx
        if not b.cfg.enable_interest_evolution and not b.cfg.enable_self_knowledge_maintenance:
            return
        since_ts = ts - 7 * _LEARNING_DAILY_INTERVAL_SECONDS
        video_events = b.memory.timeline.get_recent_events(
            limit=20,
            event_types=("watched_video",),
            since_ts=since_ts,
        )
        if not video_events:
            return

        kb_caller = (
            b._make_bg_structured_caller("视频知识归档")
            if b.cfg.enable_self_knowledge_maintenance
            else None
        )
        for ev in reversed(video_events):
            ref_key = (ev.source_ref_id or "").strip() or f"tl:{ev.id}"
            if ref_key in ctx.learned_video_refs:
                continue
            cache_marker_key = f"learned_video:{ref_key}"
            if b.memory.assets.get_media_cache(cache_marker_key) is not None:
                ctx.learned_video_refs.add(ref_key)
                continue

            material = self.build_watched_video_learning_material(
                ev.source_ref_id,
                ev.first_person_summary,
            )
            if not material:
                ctx.learned_video_refs.add(ref_key)
                b.memory.assets.save_media_cache(cache_marker_key, {"learned_at": ts})
                continue

            had_error = False
            if b.cfg.enable_interest_evolution:
                prev_err_ts = b.interest_service._last_error_ts
                if (
                    prev_err_ts > 0
                    and (ts - prev_err_ts) < b.interest_service._error_cooldown_seconds
                ):
                    had_error = True
                else:
                    try:
                        updated = await b.interest_service.evaluate_and_update(
                            material,
                            now_ts=ts,
                            weight=1.0,
                        )
                        if b.interest_service._last_error_ts != prev_err_ts:
                            had_error = True
                        summary["interests_updated"] += len(updated)
                        if updated:
                            logger.info(
                                "长期学习[视频兴趣] %s 更新 %d 条兴趣: %s",
                                ref_key,
                                len(updated),
                                "、".join(f"{it.topic}({it.score:.0f})" for it in updated),
                            )
                    except Exception as exc:
                        had_error = True
                        logger.warning("长期学习[视频兴趣] %s 异常: %s", ref_key, exc)

            if b.cfg.enable_self_knowledge_maintenance and kb_caller is not None:
                try:
                    decision, note = await b.knowledge_maintainer.process_candidate(
                        raw_content=material,
                        source_trust="medium",
                        source_ref=f"watched_video:{ref_key}",
                        llm_caller=kb_caller,
                        now_ts=ts,
                    )
                    if decision.rejected_reason == "empty_or_malformed_proposal":
                        had_error = True
                    if note is not None:
                        summary["knowledge_notes_written"] += 1
                        logger.info(
                            "长期学习[视频知识] %s %s 笔记 %s (%s)",
                            ref_key,
                            decision.action,
                            note.id,
                            note.title,
                        )
                except Exception as exc:
                    had_error = True
                    logger.warning("长期学习[视频知识] %s 异常: %s", ref_key, exc)

            if not had_error:
                ctx.learned_video_refs.add(ref_key)
                b.memory.assets.save_media_cache(cache_marker_key, {"learned_at": ts})

    async def run_bili_auto_browse_tick(
        self,
        *,
        now_ts: int | None = None,
        local_hour: int | None = None,
        force: bool = False,
    ) -> Any:
        """低频自主刷 B 站并汇总报告，成功后仅通知专用评论回调，并在成功/失败/空结果边界持久化调度态。"""
        b = self._brain
        ctx = self._runtime_ctx
        bili_state = ctx.bili_browse
        ts = int(now_ts if now_ts is not None else time.time())
        if bili_state.failure_until_ts > ts:
            return None
        if bili_state.empty_backoff_until_ts > ts:
            return None
        if not force:
            if not b.cfg.enable_bili_auto_browse:
                return None
            grace_seconds = max(
                0,
                min(
                    86400,
                    int(getattr(b.cfg, "bili_auto_browse_startup_grace_seconds", 1800)),
                ),
            )
            if grace_seconds > 0 and (ts - self._started_at_ts) < grace_seconds:
                return None
            hour = int(local_hour) % 24 if local_hour is not None else time.localtime(ts).tm_hour
            sleep_hours = (
                self._sleep_hours_getter() if self._sleep_hours_getter is not None else (0, 0)
            )
            if is_in_sleep_hours(hour, sleep_hours):
                return None
            # 先按当前时间结算自然精力恢复与模式切换，避免清晨刚出休眠时段被昨夜快照误判跳过
            st = b.state_engine.advance_time(
                ts,
                local_hour=hour,
                update_last_active=False,
            )
            if st.energy <= 35.0 or st.activity_mode == "休眠":
                return None
            bili_adapter = ctx.adapters.get(BILI_PLATFORM_NAME)
            cb = getattr(bili_adapter, "circuit_breaker", None)
            if cb is not None and cb.is_open():
                return None
            base_sec = max(1800.0, float(b.cfg.bili_auto_browse_interval_hours) * 3600.0)
            needed = bili_state.next_interval_sec or base_sec
            if bili_state.last_browse_ts > 0 and (ts - bili_state.last_browse_ts) < needed:
                return None

        interests = b.memory.interests.list_interests(limit=5, min_score=60.0)
        if not interests:
            return None

        eligible = (
            list(interests)
            if force
            else [
                interest
                for interest in interests
                if self._bili_interest_cooldowns.get(interest.topic, 0) <= ts
            ]
        )
        if not eligible:
            return None

        token_budget = getattr(getattr(b, "llm", None), "token_budget", None)
        can_afford = getattr(token_budget, "can_afford", None)
        if callable(can_afford):
            bg_thinking_level = str(
                getattr(b.cfg, "gemini_bg_thinking_level", "medium") or "medium"
            )
            min_output_tokens = apply_thinking_token_floor(800, bg_thinking_level)
            precheck = can_afford(
                priority=BudgetPriority.BACKGROUND,
                max_output_tokens=min_output_tokens,
            )
            if not precheck.allowed:
                logger.info(
                    "自主探索[B站只读] 触发 Token 预算前置预检（reason=%s, remaining=%d），跳过本轮拉取",
                    precheck.reason,
                    precheck.remaining_tokens,
                )
                return None

        index = bili_state.interest_cursor % len(eligible)
        chosen_interest = eligible[index]
        next_cursor = (index + 1) % len(eligible)
        cooldown = max(
            60,
            int(getattr(b.cfg, "bili_auto_browse_interest_cooldown_seconds", 21600)),
        )
        prev_interest_cooldown = self._bili_interest_cooldowns.get(chosen_interest.topic)
        if not force:
            self._bili_interest_cooldowns[chosen_interest.topic] = ts + cooldown
        video_watcher = (
            self._video_watcher_getter() if self._video_watcher_getter is not None else None
        )
        if video_watcher is None:
            return None
        prev_cursor = bili_state.interest_cursor
        bili_state.interest_cursor = next_cursor
        global_attention = getattr(b, "global_attention", None)
        if global_attention is not None:
            global_attention.record_activity(
                "bilibili:feed:auto_browse",
                weight=0.25,
                hold_seconds=45.0,
            )
        try:
            outcome = await video_watcher.browse_once(chosen_interest.topic, limit=5)
        except Exception as exc:
            bili_state.failure_until_ts = ts + _BILI_BROWSE_FAILURE_BACKOFF_SECONDS
            ctx.persist_bili_browse_state(now_ts=ts)
            logger.warning(
                "自主探索[B站只读] 本轮异常，进入 %d 秒独立退避: %s",
                _BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
                type(exc).__name__,
            )
            return None
        if not isinstance(outcome, BrowseOutcome):
            bili_state.failure_until_ts = ts + _BILI_BROWSE_FAILURE_BACKOFF_SECONDS
            ctx.persist_bili_browse_state(now_ts=ts)
            logger.warning(
                "自主探索[B站只读] 本轮失败，进入 %d 秒独立退避",
                _BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
            )
            return None
        if outcome.status == BrowseStatus.EMPTY:
            bili_state.empty_backoff_until_ts = ts + _BILI_BROWSE_FAILURE_BACKOFF_SECONDS
            ctx.persist_bili_browse_state(now_ts=ts)
            logger.info(
                "自主探索[B站只读] 本轮无可用候选，进入 %d 秒空结果退避",
                _BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
            )
            return None
        if outcome.status == BrowseStatus.BUDGET_BLOCKED:
            bili_state.interest_cursor = prev_cursor
            if not force:
                if prev_interest_cooldown is None:
                    self._bili_interest_cooldowns.pop(chosen_interest.topic, None)
                else:
                    self._bili_interest_cooldowns[chosen_interest.topic] = prev_interest_cooldown
            logger.info(
                "自主探索[B站只读] 本轮因 Token 预算门禁跳过（reason=%s），不进入失败退避",
                outcome.error_category or "budget_blocked_background",
            )
            return None
        if outcome.status != BrowseStatus.SUCCESS:
            bili_state.failure_until_ts = ts + _BILI_BROWSE_FAILURE_BACKOFF_SECONDS
            ctx.persist_bili_browse_state(now_ts=ts)
            logger.warning(
                "自主探索[B站只读] 本轮失败，进入 %d 秒独立退避",
                _BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
            )
            return outcome.report
        report = outcome.report
        if report is None or not getattr(report, "analysis_succeeded", True):
            bili_state.failure_until_ts = ts + _BILI_BROWSE_FAILURE_BACKOFF_SECONDS
            ctx.persist_bili_browse_state(now_ts=ts)
            return report
        bili_state.failure_until_ts = 0
        bili_state.empty_backoff_until_ts = 0
        bili_state.last_browse_ts = ts
        base_sec = max(1800.0, float(b.cfg.bili_auto_browse_interval_hours) * 3600.0)
        bili_state.next_interval_sec = base_sec * random.uniform(0.85, 1.15)
        ctx.persist_bili_browse_state(now_ts=ts)
        if report is not None:
            if not force and self._bili_comment_callback is not None:
                try:
                    callback_result = self._bili_comment_callback(report)
                    if asyncio.iscoroutine(callback_result):
                        await callback_result
                except Exception as exc:
                    logger.warning("自主评论回调失败，已静默降级: %s", type(exc).__name__)
            logger.info(
                "自主探索[B站只读] 按兴趣「%s」浏览了《%s》(%s)，已入库待择机分享给主公",
                chosen_interest.topic,
                report.title,
                report.source_id,
            )
        return report

    async def run_local_perception_maintenance_tick(
        self,
        *,
        now_mono: float | None = None,
        max_stickers: int = 10,
    ) -> dict[str, Any]:
        """后台低频本地感知维护：释放空闲 ONNX 会话并按低预算增量刷新表情包 OCR 侧车缓存。"""
        b = self._brain
        summary: dict[str, Any] = {
            "unloaded_plugins": (),
            "stickers_scanned": 0,
            "stickers_updated": 0,
            "stickers_pruned": 0,
        }
        local_perception = getattr(b, "local_perception", None)
        if local_perception is None:
            return summary

        try:
            unloaded = local_perception.unload_if_idle(now_mono=now_mono)
            summary["unloaded_plugins"] = tuple(unloaded) if unloaded else ()
        except Exception as exc:
            logger.warning("本地感知空闲卸载异常（已静默降级）: %s", type(exc).__name__)

        sticker_ocr_cache = getattr(b, "sticker_ocr_cache", None)
        if not getattr(local_perception, "ocr_enabled", False) or sticker_ocr_cache is None:
            return summary

        raw_stickers_dir = getattr(getattr(b, "cfg", None), "stickers_dir", None)
        if raw_stickers_dir is None:
            return summary
        stickers_dir = Path(raw_stickers_dir)

        try:
            ocr_plugin = getattr(local_perception, "ocr", None)
            ocr_model_ver = str(getattr(ocr_plugin, "model_version", "") or "")
            budget = max(0, int(max_stickers))
            targets = sticker_ocr_cache.list_stale_or_missing(
                stickers_dir,
                max_items=budget,
                ocr_model_version=(ocr_model_ver or None),
            )
            summary["stickers_scanned"] = len(targets)

            new_entries: list[StickerOcrEntry] = []
            now_ts = int(time.time())
            for target in targets:
                try:
                    raw_bytes = target.file_path.read_bytes()
                except OSError:
                    continue
                ocr_res = await local_perception.recognize_image(raw_bytes)
                if ocr_res is None:
                    continue
                new_entries.append(
                    StickerOcrEntry(
                        rel_path=target.rel_path,
                        sha256=target.sha256,
                        text=ocr_res.full_text,
                        confidence=ocr_res.avg_confidence,
                        updated_at=now_ts,
                    )
                )

            refreshed_model_ver = str(getattr(ocr_plugin, "model_version", "") or ocr_model_ver)
            if new_entries:
                summary["stickers_updated"] = sticker_ocr_cache.upsert_entries(
                    new_entries,
                    ocr_model_version=(refreshed_model_ver or None),
                )

            if stickers_dir.is_dir():
                sticker_mgr = getattr(b, "stickers", None)
                if (
                    not isinstance(sticker_mgr, StickerManager)
                    or sticker_mgr.stickers_dir != stickers_dir
                ):
                    sticker_mgr = StickerManager(stickers_dir)
                categories, _ = sticker_mgr.scan_catalog()
                existing_rel_paths: list[str] = []
                for files in categories.values():
                    for file_path in files:
                        try:
                            existing_rel_paths.append(
                                file_path.relative_to(stickers_dir).as_posix()
                            )
                        except ValueError:
                            continue
                summary["stickers_pruned"] = sticker_ocr_cache.prune_missing(existing_rel_paths)
        except Exception as exc:
            logger.warning("表情包 OCR 侧车缓存增量维护异常（已静默降级）: %s", type(exc).__name__)

        return summary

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
