"""B 站低频只读自主浏览执行器（含启动宽限期、预算预检、退避持久化与评论回调）。"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable
from typing import Any

from core.llm_context import apply_thinking_token_floor
from core.persona import is_in_sleep_hours
from core.runtime_context import RuntimeContext
from core.token_budget import BudgetPriority
from platform_constants import BILI_PLATFORM_NAME
from skills.video_watcher.protocols import BrowseOutcome, BrowseStatus

logger = logging.getLogger("muai.bili.scheduler")

BILI_BROWSE_FAILURE_BACKOFF_SECONDS: int = 15 * 60


def _passes_browse_gates(
    host: Any,
    ctx: RuntimeContext,
    *,
    ts: int,
    local_hour: int | None,
    force: bool,
    started_at_ts: int,
    sleep_hours_getter: Callable[[], tuple[int, int]] | None,
) -> bool:
    """检查退避窗口、开关、启动宽限期、休眠时段、精力水位、熔断器与间隔门禁。"""
    bili_state = ctx.bili_browse
    if bili_state.failure_until_ts > ts:
        return False
    if bili_state.empty_backoff_until_ts > ts:
        return False
    if force:
        return True
    if not host.cfg.enable_bili_auto_browse:
        return False
    grace_seconds = max(
        0,
        min(
            86400,
            int(getattr(host.cfg, "bili_auto_browse_startup_grace_seconds", 1800)),
        ),
    )
    if grace_seconds > 0 and (ts - started_at_ts) < grace_seconds:
        return False
    hour = int(local_hour) % 24 if local_hour is not None else time.localtime(ts).tm_hour
    sleep_hours = sleep_hours_getter() if sleep_hours_getter is not None else (0, 0)
    if is_in_sleep_hours(hour, sleep_hours):
        return False
    # 先按当前时间结算自然精力恢复与模式切换，避免清晨刚出休眠时段被昨夜快照误判跳过
    st = host.state_engine.advance_time(
        ts,
        local_hour=hour,
        update_last_active=False,
    )
    if st.energy <= 35.0 or st.activity_mode == "休眠":
        return False
    bili_adapter = ctx.adapters.get(BILI_PLATFORM_NAME)
    cb = getattr(bili_adapter, "circuit_breaker", None)
    if cb is not None and cb.is_open():
        return False
    base_sec = max(1800.0, float(host.cfg.bili_auto_browse_interval_hours) * 3600.0)
    needed = bili_state.next_interval_sec or base_sec
    if bili_state.last_browse_ts > 0 and (ts - bili_state.last_browse_ts) < needed:
        return False
    return True


def _can_afford_browse_budget(host: Any) -> bool:
    """按后台优先级执行 Token 预算只读前置预检。"""
    token_budget = getattr(getattr(host, "llm", None), "token_budget", None)
    can_afford = getattr(token_budget, "can_afford", None)
    if not callable(can_afford):
        return True
    bg_thinking_level = str(getattr(host.cfg, "gemini_bg_thinking_level", "medium") or "medium")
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
        return False
    return True


async def _handle_browse_outcome(
    host: Any,
    ctx: RuntimeContext,
    *,
    outcome: Any,
    ts: int,
    force: bool,
    chosen_interest: Any,
    prev_cursor: int,
    prev_interest_cooldown: int | None,
    interest_cooldowns: dict[str, int],
    bili_comment_callback: Callable[[Any], Any] | None,
) -> Any:
    """按成功/空结果/预算拦截/失败分支更新退避状态、持久化并触发评论回调。"""
    bili_state = ctx.bili_browse
    if not isinstance(outcome, BrowseOutcome):
        bili_state.failure_until_ts = ts + BILI_BROWSE_FAILURE_BACKOFF_SECONDS
        ctx.persist_bili_browse_state(now_ts=ts)
        logger.warning(
            "自主探索[B站只读] 本轮失败，进入 %d 秒独立退避",
            BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
        )
        return None
    if outcome.status == BrowseStatus.EMPTY:
        bili_state.empty_backoff_until_ts = ts + BILI_BROWSE_FAILURE_BACKOFF_SECONDS
        ctx.persist_bili_browse_state(now_ts=ts)
        logger.info(
            "自主探索[B站只读] 本轮无可用候选，进入 %d 秒空结果退避",
            BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
        )
        return None
    if outcome.status == BrowseStatus.BUDGET_BLOCKED:
        bili_state.interest_cursor = prev_cursor
        if not force:
            if prev_interest_cooldown is None:
                interest_cooldowns.pop(chosen_interest.topic, None)
            else:
                interest_cooldowns[chosen_interest.topic] = prev_interest_cooldown
        logger.info(
            "自主探索[B站只读] 本轮因 Token 预算门禁跳过（reason=%s），不进入失败退避",
            outcome.error_category or "budget_blocked_background",
        )
        return None
    if outcome.status != BrowseStatus.SUCCESS:
        bili_state.failure_until_ts = ts + BILI_BROWSE_FAILURE_BACKOFF_SECONDS
        ctx.persist_bili_browse_state(now_ts=ts)
        logger.warning(
            "自主探索[B站只读] 本轮失败，进入 %d 秒独立退避",
            BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
        )
        return outcome.report
    report = outcome.report
    if report is None or not getattr(report, "analysis_succeeded", True):
        bili_state.failure_until_ts = ts + BILI_BROWSE_FAILURE_BACKOFF_SECONDS
        ctx.persist_bili_browse_state(now_ts=ts)
        return report
    bili_state.failure_until_ts = 0
    bili_state.empty_backoff_until_ts = 0
    bili_state.last_browse_ts = ts
    base_sec = max(1800.0, float(host.cfg.bili_auto_browse_interval_hours) * 3600.0)
    bili_state.next_interval_sec = base_sec * random.uniform(0.85, 1.15)
    ctx.persist_bili_browse_state(now_ts=ts)
    if report is not None:
        if not force and bili_comment_callback is not None:
            try:
                callback_result = bili_comment_callback(report)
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


async def run_bili_auto_browse_tick(
    host: Any,
    ctx: RuntimeContext,
    *,
    now_ts: int | None = None,
    local_hour: int | None = None,
    force: bool = False,
    started_at_ts: int = 0,
    interest_cooldowns: dict[str, int],
    video_watcher_getter: Callable[[], Any] | None = None,
    sleep_hours_getter: Callable[[], tuple[int, int]] | None = None,
    bili_comment_callback: Callable[[Any], Any] | None = None,
) -> Any:
    """低频自主刷 B 站并汇总报告，成功后仅通知专用评论回调，并在成功/失败/空结果边界持久化调度态。"""
    bili_state = ctx.bili_browse
    ts = int(now_ts if now_ts is not None else time.time())
    if not _passes_browse_gates(
        host,
        ctx,
        ts=ts,
        local_hour=local_hour,
        force=force,
        started_at_ts=started_at_ts,
        sleep_hours_getter=sleep_hours_getter,
    ):
        return None

    interests = host.memory.interests.list_interests(limit=5, min_score=60.0)
    if not interests:
        return None

    eligible = (
        list(interests)
        if force
        else [interest for interest in interests if interest_cooldowns.get(interest.topic, 0) <= ts]
    )
    if not eligible or not _can_afford_browse_budget(host):
        return None

    index = bili_state.interest_cursor % len(eligible)
    chosen_interest = eligible[index]
    next_cursor = (index + 1) % len(eligible)
    cooldown = max(
        60,
        int(getattr(host.cfg, "bili_auto_browse_interest_cooldown_seconds", 21600)),
    )
    prev_interest_cooldown = interest_cooldowns.get(chosen_interest.topic)
    if not force:
        interest_cooldowns[chosen_interest.topic] = ts + cooldown
    video_watcher = video_watcher_getter() if video_watcher_getter is not None else None
    if video_watcher is None:
        return None

    prev_cursor = bili_state.interest_cursor
    bili_state.interest_cursor = next_cursor
    global_attention = getattr(host, "global_attention", None)
    if global_attention is not None:
        global_attention.record_activity(
            "bilibili:feed:auto_browse",
            weight=0.25,
            hold_seconds=45.0,
        )
    try:
        outcome = await video_watcher.browse_once(chosen_interest.topic, limit=5)
    except Exception as exc:
        bili_state.failure_until_ts = ts + BILI_BROWSE_FAILURE_BACKOFF_SECONDS
        ctx.persist_bili_browse_state(now_ts=ts)
        logger.warning(
            "自主探索[B站只读] 本轮异常，进入 %d 秒独立退避: %s",
            BILI_BROWSE_FAILURE_BACKOFF_SECONDS,
            type(exc).__name__,
        )
        return None

    return await _handle_browse_outcome(
        host,
        ctx,
        outcome=outcome,
        ts=ts,
        force=force,
        chosen_interest=chosen_interest,
        prev_cursor=prev_cursor,
        prev_interest_cooldown=prev_interest_cooldown,
        interest_cooldowns=interest_cooldowns,
        bili_comment_callback=bili_comment_callback,
    )
