"""群聊 +1 复读队形工具（0 Token，2 位以上不同群友连发相同短句时小概率跟风）。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import random
import time

from actions.base import ActionContext, ActionTool
from core.identifiers import SessionId, UserId, normalize_session_id, normalize_user_id

logger = logging.getLogger(__name__)

# 不参与 +1 复读队形检测的消息前缀（指令、媒体占位符、CQ 码与 @ 开头）
_REPEAT_IGNORED_PREFIXES: tuple[str, ...] = (
    "/",
    "[图片",
    "[表情",
    "[语音",
    "[视频",
    "[文件",
    "[CQ:",
    "@",
)


@dataclass
class _RepeatGroupState:
    last_text: str = ""
    streak_users: set[UserId] = field(default_factory=set)
    last_ts: float = 0.0
    last_repeated_text: str = ""
    last_repeated_ts: float = 0.0


class RepeatDetector:
    """按会话追踪连续相同短句并执行冷却防重复。"""

    def __init__(
        self,
        *,
        window_seconds: float = 120.0,
        same_text_cooldown_seconds: float = 300.0,
        max_text_length: int = 25,
    ) -> None:
        self.window_seconds = window_seconds
        self.same_text_cooldown_seconds = same_text_cooldown_seconds
        self.max_text_length = max_text_length
        self._states: dict[SessionId, _RepeatGroupState] = {}

    def break_streak(self, group_id: SessionId | int) -> None:
        state = self._states.get(normalize_session_id(group_id))
        if state is not None:
            state.last_text = ""
            state.streak_users.clear()

    def reset_group(self, group_id: SessionId | int) -> None:
        self._states.pop(normalize_session_id(group_id), None)

    def _is_repeatable(self, text: str) -> bool:
        if not text or len(text) > self.max_text_length or "\n" in text or "\r" in text:
            return False
        if any(text.startswith(pfx) for pfx in _REPEAT_IGNORED_PREFIXES):
            return False
        if "[CQ:" in text:
            return False
        return True

    def observe_and_should_repeat(
        self,
        *,
        group_id: SessionId | int | None = None,
        session_id: SessionId | int | None = None,
        user_id: UserId | int,
        text: str,
        probability: float,
    ) -> str | None:
        sid = normalize_session_id(session_id if session_id is not None else (group_id or ""))
        uid = normalize_user_id(user_id)
        cleaned = (text or "").strip()
        if not self._is_repeatable(cleaned):
            self.break_streak(sid)
            return None

        now = time.monotonic()
        state = self._states.get(sid)
        if state is None:
            state = _RepeatGroupState()
            self._states[sid] = state

        if state.last_text == cleaned and (now - state.last_ts) <= self.window_seconds:
            state.streak_users.add(uid)
            state.last_ts = now
        else:
            state.last_text = cleaned
            state.streak_users = {uid}
            state.last_ts = now
            return None

        if probability <= 0 or len(state.streak_users) < 2:
            return None

        if (
            state.last_repeated_text == cleaned
            and (now - state.last_repeated_ts) < self.same_text_cooldown_seconds
        ):
            return None

        if random.random() < probability:
            state.last_repeated_text = cleaned
            state.last_repeated_ts = now
            state.last_text = ""
            state.streak_users.clear()
            return cleaned
        return None


class RepeatPlusOneAction(ActionTool):
    """将 RepeatDetector 接入 ActionRegistry。"""

    name = "repeat_plus_one"

    def __init__(self) -> None:
        self.detector = RepeatDetector()

    def try_handle(self, ctx: ActionContext) -> bool:
        if ctx.is_private:
            return False

        if ctx.has_images or ctx.is_direct_signal:
            self.detector.break_streak(ctx.session_id)
            return False

        can_repeat_now = (
            (not ctx.has_pending_burst)
            and ctx.base_reply_probability > 0
            and ctx.repeat_plus_one_probability > 0
            and (ctx.can_reply is None or ctx.can_reply(ctx.session_id, False))
        )
        repeat_text = self.detector.observe_and_should_repeat(
            group_id=ctx.session_id,
            user_id=ctx.user_id,
            text=ctx.text,
            probability=(ctx.repeat_plus_one_probability if can_repeat_now else 0.0),
        )
        if not repeat_text:
            return False

        if ctx.mark_cooldown is not None:
            ctx.mark_cooldown(ctx.session_id)

        coro = self._send_repeat(ctx, repeat_text)
        if ctx.spawn_task is not None:
            ctx.spawn_task(coro)
        else:
            asyncio.create_task(coro)
        return True

    def on_bot_replied(self, session_id: SessionId | int) -> None:
        self.detector.break_streak(session_id)

    def reset_session(self, session_id: SessionId | int) -> None:
        self.detector.reset_group(session_id)

    async def _send_repeat(self, ctx: ActionContext, text: str) -> None:
        await asyncio.sleep(random.uniform(0.9, 2.2))
        if ctx.is_muted is not None and ctx.is_muted(ctx.session_id):
            return

        async def _send_body() -> None:
            if ctx.is_muted is not None and ctx.is_muted(ctx.session_id):
                return
            if ctx.send_text is None:
                return
            sent_msg_id = await ctx.send_text(
                target_id=ctx.target_id,
                text=text,
                is_private=False,
                reply_message_id=None,
            )
            if sent_msg_id is None:
                return
            if ctx.record_reply_sent is not None:
                ctx.record_reply_sent(ctx.session_id, False)
            if ctx.save_assistant_message is not None:
                ctx.save_assistant_message(ctx.session_id, sent_msg_id, ctx.self_id, text)
            logger.info("[%s] +1 跟风复读 (0 Token): %s", ctx.session_id, text)

        if ctx.get_session_lock is not None:
            async with ctx.get_session_lock(ctx.session_id):
                await _send_body()
        else:
            await _send_body()
