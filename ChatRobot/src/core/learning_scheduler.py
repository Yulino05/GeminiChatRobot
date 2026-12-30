"""MUAI 长期学习、B 站低频自主探索与主动陪伴后台调度器（从 BotBrain 抽离的协作器）。"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from core.identifiers import (
    SessionId,
    SessionKind,
    extract_platform,
    get_session_kind,
    make_dm_session_id_for_user,
    normalize_session_id,
)
from core.memory import StoredMessage
from core.persona import ProactiveDecision, is_in_sleep_hours
from core.simulation import ConsolidationReport, run_sleep_consolidation_batch
from platform_constants import BILI_PLATFORM_NAME, DEFAULT_IM_PLATFORM
from skills.video_watcher.protocols import BrowseOutcome, BrowseStatus

if TYPE_CHECKING:
    from core.brain import BotBrain

logger = logging.getLogger("muai.bili.scheduler")

_LEARNING_INITIAL_DELAY_SECONDS: float = 60.0
_LEARNING_DAILY_INTERVAL_SECONDS: int = 86400
_BILI_BROWSE_FAILURE_BACKOFF_SECONDS: int = 15 * 60
_LEARNING_SNIPPET_MAX_MESSAGES: int = 25
_LEARNING_MEDIA_PLACEHOLDERS: frozenset[str] = frozenset(
    {"", "[图片/表情包]", "[大表情]", "[QQ小黄脸]", "（发了一张表情包）", "[非文本消息]"}
)


class LearningScheduler:
    """负责 MUAI 四大长期学习模块、watched_video 学习闭环、自主只读刷 B 站与主动分享调度。"""

    def __init__(
        self,
        brain: BotBrain,
        *,
        video_watcher_getter: Callable[[], Any] | None = None,
        sleep_hours_getter: Callable[[], tuple[int, int]] | None = None,
        bili_comment_callback: Callable[[Any], Any] | None = None,
        started_at_ts: int | None = None,
    ) -> None:
        self._brain = brain
        self._video_watcher_getter = video_watcher_getter
        self._sleep_hours_getter = sleep_hours_getter
        self._bili_comment_callback = bili_comment_callback
        self._started_at_ts = int(started_at_ts if started_at_ts is not None else time.time())
        self._bili_empty_backoff_until_ts = 0
        self._bili_interest_cursor = 0
        self._bili_interest_cooldowns: dict[str, int] = {}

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
        b = self._brain
        b._interest_pending_msgs[norm_sid] = b._interest_pending_msgs.get(norm_sid, 0) + 1
        b._knowledge_pending_msgs[norm_sid] = b._knowledge_pending_msgs.get(norm_sid, 0) + 1

    async def run_proactive_tick(
        self,
        *,
        now_ts: int | None = None,
        local_hour: int | None = None,
        min_interval_seconds: int = 3600,
    ) -> list[ProactiveDecision]:
        """Phase 4 主动分享调度入口：统一通过 `brain._adapters` 派发并校验全部 7 项硬门禁。"""
        b = self._brain
        results: list[ProactiveDecision] = []
        for owner_uid in sorted(b.cfg.owner_users):
            plat = extract_platform(owner_uid, default=DEFAULT_IM_PLATFORM)
            adapter = b._adapters.get(plat) or b._adapters.get(DEFAULT_IM_PLATFORM)
            if adapter is None:
                continue
            dm_session_id = make_dm_session_id_for_user(owner_uid, default_platform=plat)
            recent = b.memory.get_recent_messages(dm_session_id, limit=1)
            last_chat_ts = recent[-1].created_at if recent else 0
            decision = await b.lifecycle_scheduler.evaluate_and_maybe_send(
                adapter=adapter,
                target_session_id=dm_session_id,
                last_chat_ts=last_chat_ts,
                now_ts=now_ts,
                local_hour=local_hour,
                min_interval_seconds=min_interval_seconds,
                is_muted=(dm_session_id in b._muted_sessions),
            )
            results.append(decision)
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
        if b._learning_tick_lock is None:
            b._learning_tick_lock = asyncio.Lock()
        async with b._learning_tick_lock:
            summary["sleep_consolidation"] = self.run_sleep_consolidation_if_sleeping(ts)

            # 1. 可培养兴趣演化 + 7 天静默遗忘衰减
            if b.cfg.enable_interest_evolution:
                if (ts - b._last_interest_decay_ts) >= _LEARNING_DAILY_INTERVAL_SECONDS:
                    try:
                        decayed = b.interest_service.decay_stale_interests(ts)
                        b._last_interest_decay_ts = ts
                        summary["interests_decayed"] = decayed
                        if decayed > 0:
                            logger.info("长期学习[兴趣衰减] 已衰减 %d 条 7 天未提及兴趣", decayed)
                    except Exception as exc:
                        logger.warning("长期学习[兴趣衰减] 异常: %s", exc)

                threshold = b.cfg.interest_evolution_interval_messages
                ready_sids = [
                    sid for sid, cnt in list(b._interest_pending_msgs.items()) if cnt >= threshold
                ]
                for sid in ready_sids:
                    recent = b.memory.get_recent_messages(sid, limit=_LEARNING_SNIPPET_MAX_MESSAGES)
                    snippet = self.format_desensitized_group_snippet(recent)
                    if not snippet:
                        b._interest_pending_msgs[sid] = 0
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
                            b._interest_pending_msgs[sid] = 0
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
                    refl = await b.reflection_service.run_daily_reflection(
                        now_ts=ts,
                        today_summaries=today_summaries,
                        trigger_hour=b.cfg.reflection_trigger_hour,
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
                    for sid, cnt in list(b._knowledge_pending_msgs.items())
                    if cnt >= kb_threshold
                ]
                kb_caller = b._make_bg_structured_caller("自我知识库维护")
                for sid in ready_kb_sids:
                    recent = b.memory.get_recent_messages(sid, limit=_LEARNING_SNIPPET_MAX_MESSAGES)
                    snippet = self.format_desensitized_group_snippet(recent)
                    if not snippet:
                        b._knowledge_pending_msgs[sid] = 0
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
                            b._knowledge_pending_msgs[sid] = 0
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
                    (ts - b._last_snapshot_ts) >= _LEARNING_DAILY_INTERVAL_SECONDS
                ):
                    try:
                        snap = b.knowledge_maintainer.create_snapshot(now_ts=ts)
                        b._last_snapshot_ts = ts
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
            if ref_key in b._learned_video_refs:
                continue
            cache_marker_key = f"learned_video:{ref_key}"
            if b.memory.assets.get_media_cache(cache_marker_key) is not None:
                b._learned_video_refs.add(ref_key)
                continue

            material = self.build_watched_video_learning_material(
                ev.source_ref_id,
                ev.first_person_summary,
            )
            if not material:
                b._learned_video_refs.add(ref_key)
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
                b._learned_video_refs.add(ref_key)
                b.memory.assets.save_media_cache(cache_marker_key, {"learned_at": ts})

    async def run_bili_auto_browse_tick(
        self,
        *,
        now_ts: int | None = None,
        local_hour: int | None = None,
        force: bool = False,
    ) -> Any:
        """低频自主刷 B 站并汇总报告，成功后仅通知专用评论回调。"""
        b = self._brain
        ts = int(now_ts if now_ts is not None else time.time())
        if b._bili_browse_failure_until_ts > ts:
            return None
        if self._bili_empty_backoff_until_ts > ts:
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
            bili_adapter = b._adapters.get(BILI_PLATFORM_NAME)
            cb = getattr(bili_adapter, "circuit_breaker", None)
            if cb is not None and cb.is_open():
                return None
            base_sec = max(1800.0, float(b.cfg.bili_auto_browse_interval_hours) * 3600.0)
            needed = b._next_bili_browse_interval_sec or base_sec
            if b._last_bili_browse_ts > 0 and (ts - b._last_bili_browse_ts) < needed:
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
        index = self._bili_interest_cursor % len(eligible)
        chosen_interest = eligible[index]
        self._bili_interest_cursor = (index + 1) % len(eligible)
        cooldown = max(
            60,
            int(getattr(b.cfg, "bili_auto_browse_interest_cooldown_seconds", 21600)),
        )
        if not force:
            self._bili_interest_cooldowns[chosen_interest.topic] = ts + cooldown
        video_watcher = (
            self._video_watcher_getter() if self._video_watcher_getter is not None else None
        )
        if video_watcher is None:
            return None
        global_attention = getattr(b, "global_attention", None)
        if global_attention is not None:
            global_attention.record_activity(
                "bilibili:feed:auto_browse",
                weight=0.25,
                hold_seconds=45.0,
            )
        outcome = await video_watcher.browse_once(chosen_interest.topic, limit=5)
        if not isinstance(outcome, BrowseOutcome):
            b._bili_browse_failure_until_ts = ts + _BILI_BROWSE_FAILURE_BACKOFF_SECONDS
            logger.warning(
                "自主探索[B站只读] 本轮失败，进入 %d 秒独立退避",
                _BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
            )
            return None
        if outcome.status == BrowseStatus.EMPTY:
            self._bili_empty_backoff_until_ts = ts + _BILI_BROWSE_FAILURE_BACKOFF_SECONDS
            logger.info(
                "自主探索[B站只读] 本轮无可用候选，进入 %d 秒空结果退避",
                _BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
            )
            return None
        if outcome.status != BrowseStatus.SUCCESS:
            b._bili_browse_failure_until_ts = ts + _BILI_BROWSE_FAILURE_BACKOFF_SECONDS
            logger.warning(
                "自主探索[B站只读] 本轮失败，进入 %d 秒独立退避",
                _BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
            )
            return outcome.report
        report = outcome.report
        if report is None or not getattr(report, "analysis_succeeded", True):
            b._bili_browse_failure_until_ts = ts + _BILI_BROWSE_FAILURE_BACKOFF_SECONDS
            return report
        b._bili_browse_failure_until_ts = 0
        self._bili_empty_backoff_until_ts = 0
        b._last_bili_browse_ts = ts
        base_sec = max(1800.0, float(b.cfg.bili_auto_browse_interval_hours) * 3600.0)
        b._next_bili_browse_interval_sec = base_sec * random.uniform(0.85, 1.15)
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

    async def learning_loop(self) -> None:
        """后台常驻长期学习、自主探索与主动分享调度循环（支持 .env 热开关与优雅取消退出）。"""
        b = self._brain
        try:
            await asyncio.sleep(_LEARNING_INITIAL_DELAY_SECONDS)
            while True:
                if b.cfg.reload_if_changed():
                    b._sync_reloaded_config()
                if b.cfg.enable_auto_learning_loop:
                    await b.run_learning_tick()
                else:
                    self.run_sleep_consolidation_if_sleeping(int(time.time()))
                if b.cfg.enable_bili_auto_browse:
                    try:
                        await b.run_bili_auto_browse_tick()
                    except Exception as exc:
                        logger.warning("后台自主刷 B 站异常（已静默降级）: %s", exc)
                now_mono = time.monotonic()
                proactive_schedule = b._runtime.proactive_schedule
                if proactive_schedule.due(now_mono):
                    proactive_schedule.mark_run(now_mono)
                    b._last_proactive_loop_ts = now_mono
                    try:
                        await b.run_proactive_tick()
                    except Exception as exc:
                        logger.warning("后台主动分享调度异常（已静默降级）: %s", exc)
                await asyncio.sleep(max(60.0, float(b.cfg.learning_tick_seconds)))
        except asyncio.CancelledError:
            logger.debug("MUAI 长期学习后台循环已安全停止。")
            raise
