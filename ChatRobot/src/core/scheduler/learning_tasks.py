"""周期长期学习执行器：休眠巩固、兴趣演化/衰减、夜间反思、周度漂移检查与自我知识库维护。"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from core.identifiers import (
    SessionId,
    UserId,
    extract_platform,
    make_dm_session_id_for_user,
)
from core.memory import StoredMessage
from core.memory.living_memory import is_writable_private_session
from core.persona import is_in_sleep_hours
from core.runtime_context import RuntimeContext
from core.simulation import ConsolidationReport, run_sleep_consolidation_batch
from platform_constants import DEFAULT_IM_PLATFORM

logger = logging.getLogger("muai.bili.scheduler")

LEARNING_DAILY_INTERVAL_SECONDS: int = 86400
LEARNING_SNIPPET_MAX_MESSAGES: int = 25
LEARNING_MEDIA_PLACEHOLDERS: frozenset[str] = frozenset(
    {"", "[图片/表情包]", "[大表情]", "[QQ小黄脸]", "（发了一张表情包）", "[非文本消息]"}
)


def format_desensitized_group_snippet(
    messages: Sequence[StoredMessage],
    *,
    max_lines: int = LEARNING_SNIPPET_MAX_MESSAGES,
) -> str:
    """将群聊消息整理为脱敏文本片段（去群号/去用户 ID/滤空图占位，供后台学习安全使用）。"""
    lines: list[str] = []
    for m in messages:
        text = (m.content or "").strip()
        if m.image_caption:
            text = f"{text}（图：{m.image_caption}）" if text else f"（图：{m.image_caption}）"
        if text in LEARNING_MEDIA_PLACEHOLDERS:
            continue
        speaker = "我" if m.role == "assistant" else "群友"
        lines.append(f"{speaker}: {text[:160]}")
    return "\n".join(lines[-max(1, int(max_lines)) :])


def resolve_primary_owner_dm_target(host: Any) -> tuple[SessionId, UserId] | None:
    """解析唯一可写的非公域主人私聊会话（公域或未配置主人时静默返回 None）。"""
    owner_users = getattr(getattr(host, "cfg", None), "owner_users", ())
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


def run_sleep_consolidation_if_sleeping(
    host: Any,
    ts: int,
    *,
    sleep_hours_getter: Callable[[], tuple[int, int]] | None = None,
    batch_size: int = 20,
) -> ConsolidationReport | None:
    """在 P1 休眠期执行单批确定性记忆巩固（先结算自然恢复，异常静默降级）。"""
    memory = getattr(host, "memory", None)
    living_repo = getattr(memory, "living", None)
    state_engine = getattr(host, "state_engine", None)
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
            sleep_hours_getter()
            if sleep_hours_getter is not None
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


async def _run_interest_evolution_step(
    host: Any,
    ctx: RuntimeContext,
    ts: int,
    summary: dict[str, Any],
) -> None:
    if not host.cfg.enable_interest_evolution:
        return
    if (ts - ctx.last_interest_decay_ts) >= LEARNING_DAILY_INTERVAL_SECONDS:
        try:
            decayed = host.interest_service.decay_stale_interests(ts)
            ctx.last_interest_decay_ts = ts
            summary["interests_decayed"] = decayed
            if decayed > 0:
                logger.info("长期学习[兴趣衰减] 已衰减 %d 条 7 天未提及兴趣", decayed)
        except Exception as exc:
            logger.warning("长期学习[兴趣衰减] 异常: %s", exc)

    threshold = host.cfg.interest_evolution_interval_messages
    ready_sids = [sid for sid, cnt in list(ctx.interest_pending_msgs.items()) if cnt >= threshold]
    for sid in ready_sids:
        recent = host.memory.get_recent_messages(sid, limit=LEARNING_SNIPPET_MAX_MESSAGES)
        snippet = format_desensitized_group_snippet(recent)
        if not snippet:
            ctx.interest_pending_msgs[sid] = 0
            continue
        prev_err_ts = host.interest_service._last_error_ts
        if prev_err_ts > 0 and (ts - prev_err_ts) < host.interest_service._error_cooldown_seconds:
            continue
        try:
            updated = await host.interest_service.evaluate_and_update(
                snippet,
                now_ts=ts,
                weight=host.cfg.qq_interest_weight,
            )
            if host.interest_service._last_error_ts == prev_err_ts:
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


async def _run_daily_reflection_step(
    host: Any,
    ts: int,
    summary: dict[str, Any],
) -> None:
    if not host.cfg.enable_daily_reflection:
        return
    try:
        since_ts = ts - LEARNING_DAILY_INTERVAL_SECONDS
        today_summaries = host.memory.get_recent_group_summaries_since(
            since_ts=since_ts,
            limit=6,
        )
        if not today_summaries:
            day_group_msgs = host.memory.get_recent_group_messages_since(
                since_ts=since_ts,
                limit=30,
            )
            fallback_snippet = format_desensitized_group_snippet(
                day_group_msgs,
                max_lines=12,
            )
            if fallback_snippet:
                today_summaries = [fallback_snippet]
        owner_target = resolve_primary_owner_dm_target(host)
        owner_dm_sid = owner_target[0] if owner_target is not None else None
        owner_uid = owner_target[1] if owner_target is not None else ""
        refl = await host.reflection_service.run_daily_reflection(
            now_ts=ts,
            today_summaries=today_summaries,
            trigger_hour=host.cfg.reflection_trigger_hour,
            living_repo=getattr(host.memory, "living", None),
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


async def _run_weekly_drift_step(
    host: Any,
    ts: int,
    summary: dict[str, Any],
) -> None:
    if not host.cfg.enable_weekly_drift_check:
        return
    try:
        drift = await host.reflection_service.run_weekly_drift_check(now_ts=ts)
        if drift is not None:
            summary["drift_checked"] = True
            logger.info(
                "长期学习[周度漂移检查] 完成 (has_drift=%s, tag=%s)",
                drift.has_drift,
                drift.drift_tag,
            )
    except Exception as exc:
        logger.warning("长期学习[周度漂移检查] 异常: %s", exc)


async def _run_self_knowledge_step(
    host: Any,
    ctx: RuntimeContext,
    ts: int,
    summary: dict[str, Any],
) -> None:
    if not host.cfg.enable_self_knowledge_maintenance:
        return
    kb_threshold = host.cfg.self_knowledge_interval_messages
    ready_kb_sids = [
        sid for sid, cnt in list(ctx.knowledge_pending_msgs.items()) if cnt >= kb_threshold
    ]
    kb_caller = host._make_bg_structured_caller("自我知识库维护")
    for sid in ready_kb_sids:
        recent = host.memory.get_recent_messages(sid, limit=LEARNING_SNIPPET_MAX_MESSAGES)
        snippet = format_desensitized_group_snippet(recent)
        if not snippet:
            ctx.knowledge_pending_msgs[sid] = 0
            continue
        try:
            decision, note = await host.knowledge_maintainer.process_candidate(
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


def _maybe_create_knowledge_snapshot(
    host: Any,
    ctx: RuntimeContext,
    ts: int,
    summary: dict[str, Any],
) -> None:
    if not host.cfg.enable_self_knowledge_maintenance:
        return
    if (summary["reflection_ran"] or summary["knowledge_notes_written"] > 0) and (
        (ts - ctx.last_snapshot_ts) >= LEARNING_DAILY_INTERVAL_SECONDS
    ):
        try:
            snap = host.knowledge_maintainer.create_snapshot(now_ts=ts)
            ctx.last_snapshot_ts = ts
            summary["snapshot_created"] = True
            logger.info(
                "长期学习[实例快照] 已创建备份 %s (%d bytes)",
                snap.snapshot_id,
                snap.size_bytes,
            )
        except Exception as exc:
            logger.warning("长期学习[实例快照] 备份失败: %s", exc)


async def run_learning_tick(
    host: Any,
    ctx: RuntimeContext,
    *,
    now_ts: int | None = None,
    sleep_consolidation_fn: Callable[[int], ConsolidationReport | None],
    video_learning_fn: Callable[[int, dict[str, Any]], Awaitable[None]],
) -> dict[str, Any]:
    """执行一轮 MUAI 四大长期学习模块调度（静默写库与日志，异常隔离不中断主循环）。"""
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
        summary["sleep_consolidation"] = sleep_consolidation_fn(ts)
        await _run_interest_evolution_step(host, ctx, ts, summary)
        await _run_daily_reflection_step(host, ts, summary)
        await _run_weekly_drift_step(host, ts, summary)
        await _run_self_knowledge_step(host, ctx, ts, summary)
        await video_learning_fn(ts, summary)
        _maybe_create_knowledge_snapshot(host, ctx, ts, summary)
    return summary
