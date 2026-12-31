"""BotBrain 的标准消息分发辅助。

本模块承接私聊入站的业务编排，不直接依赖具体平台适配器或 ``BotBrain``
实现类。宿主对象通过既有协作器、记忆库和发送回调提供所需能力，公开入口
仍由 ``BotBrain.handle_incoming`` 保持统一管理。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from core.commands import CommandContext
from core.identifiers import (
    ExternalMessageId,
    ExternalMessageIdInput,
    is_owner_dm,
    normalize_external_message_id,
)
from core.protocol import ChannelAdapter, IncomingMessage
from core.runtime_context import RuntimeContext
from platform_constants import QQ_PLATFORM_NAME

if TYPE_CHECKING:
    from core.brain import BotBrain

logger = logging.getLogger("jiqimao.brain")


async def dispatch_private_message(
    brain: BotBrain,
    msg: IncomingMessage,
    adapter: ChannelAdapter,
    *,
    runtime_ctx: RuntimeContext | None = None,
) -> None:
    """处理私聊入站消息，保持 BotBrain 原有的命令、动作和回复顺序。"""
    ctx = runtime_ctx if runtime_ctx is not None else RuntimeContext.from_host(brain)
    if msg.user_id not in brain.cfg.allowed_private_users:
        if msg.user_id not in ctx.seen_unallowed_users:
            ctx.seen_unallowed_users.add(msg.user_id)
            hint_id = msg.target_id if msg.platform == QQ_PLATFORM_NAME else msg.user_id
            logger.info(
                "收到未在私聊白名单中的消息 user_id=%s (%s)，已默认拒绝；如需允许私聊请将 %s 加入 .env 的 ALLOWED_PRIVATE_USERS",
                msg.user_id,
                msg.nickname,
                hint_id,
            )
        return

    session_id = msg.session_id
    brain.memory.upsert_user_profile(
        session_id=session_id,
        user_id=msg.user_id,
        nickname=msg.nickname,
        memo=None,
    )

    async def _cmd_send_text(**kwargs: Any) -> ExternalMessageId | None:
        return normalize_external_message_id(await brain._send_via_adapter_text(adapter, **kwargs))

    async def _cmd_resolve_quoted(rid: ExternalMessageIdInput) -> str:
        text, _ = await brain._resolve_quoted_message(adapter, session_id, rid, msg.self_id)
        return text

    if await brain.commands.handle(
        CommandContext(
            session_id=session_id,
            target_id=msg.target_id,
            user_id=msg.user_id,
            self_id=msg.self_id,
            message_id=msg.message_id,
            nickname=msg.nickname,
            text=msg.text,
            at_user_ids=[],
            is_private=True,
            is_public_channel=bool(adapter.capabilities.is_public_channel),
            reply_message_id=msg.reply_message_id,
            send_text=_cmd_send_text,
            resolve_quoted_text=_cmd_resolve_quoted,
        )
    ):
        return

    row_id = brain.memory.save_message(
        session_id=session_id,
        message_id=msg.message_id,
        user_id=msg.user_id,
        nickname=msg.nickname,
        role="user",
        content=msg.display_content or "[图片/表情包]",
        image_urls=msg.image_urls,
        created_at=msg.created_at,
    )
    if brain.cfg.auto_caption_images and msg.image_urls:
        brain._spawn_task(
            brain._caption_message_background(row_id, msg.image_urls, session_id=msg.session_id)
        )
    brain.growth.maybe_schedule(session_id)
    brain.owner_memory.maybe_schedule_from_private(session_id, msg.user_id, msg.text)
    brain.state_engine.observe_signal(
        brain._trigger_policy.build_physical_signal(
            session_id=session_id,
            user_id=msg.user_id,
            text=msg.text,
            now_ts=msg.created_at,
            adapter=adapter,
            has_images=bool(msg.image_urls),
            is_direct_call=True,
        )
    )
    if not adapter.capabilities.is_public_channel:
        living_repo = getattr(brain.memory, "living", None)
        if living_repo is not None:
            try:
                living_repo.record_relation_interaction(
                    session_id,
                    msg.user_id,
                    now_ts=msg.created_at,
                )
            except Exception as exc:
                logger.debug("更新私聊关系状态失败（已忽略）: %s", exc)
    if is_owner_dm(session_id, brain.cfg.owner_users):
        brain.lifecycle_scheduler.on_user_reply(msg.created_at)
    global_attention = getattr(brain, "global_attention", None)
    if global_attention is not None:
        global_attention.record_activity(session_id, weight=0.35, hold_seconds=60.0)

    if session_id in ctx.muted_sessions:
        return

    private_action_ctx = brain._build_action_context(
        adapter,
        platform=msg.platform,
        session_id=session_id,
        target_id=msg.target_id,
        user_id=msg.user_id,
        self_id=msg.self_id,
        text=msg.text,
        is_private=True,
        has_images=bool(msg.image_urls),
        has_pending_burst=brain.debouncer.has_pending(session_id),
        is_direct_signal=True,
    )
    if brain.actions.dispatch(private_action_ctx):
        return

    is_followup = brain.interjection.is_in_active_window(
        session_id, brain.cfg.active_chat_window_seconds
    )
    priv_delay = max(
        brain._trigger_policy.effective_debounce_delay(is_followup),
        brain.cooldown.remaining_seconds(session_id, is_direct=True),
    )
    brain.debouncer.push(
        session_id,
        brain._reply_pipeline.make_pending_item(
            adapter,
            msg,
            msg.display_content,
            row_id,
            is_direct=True,
            is_followup=is_followup,
        ),
        delay_override=priv_delay,
    )
