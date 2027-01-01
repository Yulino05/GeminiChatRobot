"""BotBrain 的标准消息分发辅助。

本模块承接私聊入站的业务编排，不直接依赖具体平台适配器或 ``BotBrain``
实现类。宿主对象通过既有协作器、记忆库和发送回调提供所需能力，公开入口
仍由 ``BotBrain.handle_incoming`` 保持统一管理。
"""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from core.commands import CommandContext
from core.identifiers import (
    ExternalMessageId,
    ExternalMessageIdInput,
    is_owner_dm,
    normalize_external_message_id,
)
from core.memory.living_memory_store import (
    CandidateConflictStatus,
    CandidateMeta,
    is_writable_private_session,
    make_candidate_meta,
)
from core.memory.memory_production import (
    match_completed_prospective_notes,
    produce_from_private_message,
)
from core.persona.affect_flavors import (
    advance_flavors,
    detect_farewell_closure,
)
from core.protocol import (
    ChannelAdapter,
    IncomingMessage,
    MemoryWriteScope,
    derive_channel_profile,
)
from core.runtime_context import RuntimeContext
from platform_constants import QQ_PLATFORM_NAME

if TYPE_CHECKING:
    from core.brain import BotBrain

logger = logging.getLogger("jiqimao.brain")

_ACTIVE_DEEP_MEMORY_CONFLICT_SCAN_LIMIT: int = 50


def _merge_candidate_meta(
    existing: CandidateMeta | None,
    incoming: CandidateMeta,
) -> CandidateMeta:
    """合并重复证据候选的来源与冲突元数据（不因低置信来源重复覆盖高置信来源）。"""
    if existing is None:
        return incoming
    if existing.confidence_cap > incoming.confidence_cap:
        chosen_source = existing.source_kind
        chosen_cap = existing.confidence_cap
    else:
        chosen_source = incoming.source_kind
        chosen_cap = incoming.confidence_cap

    if (
        existing.conflict_status is CandidateConflictStatus.SUPERSEDED
        or incoming.conflict_status is CandidateConflictStatus.SUPERSEDED
    ):
        merged_conflict = CandidateConflictStatus.SUPERSEDED
    elif (
        existing.conflict_status is CandidateConflictStatus.POTENTIAL_CONFLICT
        or incoming.conflict_status is CandidateConflictStatus.POTENTIAL_CONFLICT
    ):
        merged_conflict = CandidateConflictStatus.POTENTIAL_CONFLICT
    else:
        merged_conflict = CandidateConflictStatus.NONE

    merged_targets = tuple(
        dict.fromkeys((*existing.conflict_target_ids, *incoming.conflict_target_ids))
    )
    return make_candidate_meta(
        chosen_source,
        confidence_cap=chosen_cap,
        conflict_status=merged_conflict,
        conflict_target_ids=merged_targets,
    )


def process_private_ingress_living_memory(
    *,
    living_repo: Any,
    msg: IncomingMessage,
    adapter: ChannelAdapter,
    source_message_id: int | None,
    is_owner_dm_session: bool,
    is_ally_bot: bool = False,
    now_ts: int | None = None,
) -> None:
    """私域入站活体记忆确定性生产与前瞻小纸条核销薄编排胶水（双重门禁前置、异常静默降级）。"""
    if living_repo is None or is_ally_bot or msg.user_id == msg.self_id:
        return

    is_public = bool(adapter.capabilities.is_public_channel)
    if is_public:
        return

    channel_profile = derive_channel_profile(adapter.capabilities, msg.scope_for(adapter))
    if channel_profile.memory_write_scope not in (
        MemoryWriteScope.FULL_PRIVATE,
        MemoryWriteScope.SCOPE_ONLY,
    ):
        return
    if not is_writable_private_session(msg.session_id):
        return

    raw_ts = now_ts if now_ts is not None else msg.created_at
    ts = (
        int(raw_ts)
        if isinstance(raw_ts, int) and not isinstance(raw_ts, bool) and raw_ts > 0
        else int(time.time())
    )
    valid_msg_id = (
        source_message_id
        if isinstance(source_message_id, int)
        and not isinstance(source_message_id, bool)
        and source_message_id > 0
        else None
    )
    raw_text = msg.text if (msg.text or "").strip() else msg.display_content

    try:
        active_deep_memories = living_repo.get_active_deep_memories(
            msg.session_id,
            limit=_ACTIVE_DEEP_MEMORY_CONFLICT_SCAN_LIMIT,
            now_ts=ts,
        )
        active_notes = living_repo.get_active_prospective_notes(
            msg.session_id,
            now_ts=ts,
        )

        if active_notes:
            matches = match_completed_prospective_notes(
                raw_text,
                active_notes,
                is_public_channel=False,
                is_bot_message=False,
                is_ally_bot=False,
            )
            for match in matches:
                living_repo.mark_prospective_note_done(match.note_id, now_ts=ts)

        production = produce_from_private_message(
            raw_text,
            now_ts=ts,
            is_public_channel=False,
            is_bot_message=False,
            is_ally_bot=False,
            is_owner_dm=is_owner_dm_session,
            source_message_id=valid_msg_id,
            active_deep_memories=active_deep_memories,
            has_external_media=bool(msg.image_urls),
        )

        for proposal in production.candidates:
            cand_id = living_repo.upsert_memory_candidate(
                msg.session_id,
                proposal.content,
                subject_user_id=msg.user_id,
                category=proposal.category,
                source_message_ids=proposal.source_message_ids,
                confidence=proposal.confidence,
                affect_intensity=proposal.affect_intensity,
                expires_at=proposal.expires_at,
                now_ts=ts,
            )
            if cand_id is not None:
                incoming_meta = make_candidate_meta(
                    proposal.source_kind.value,
                    conflict_status=proposal.conflict_status.value,
                    conflict_target_ids=proposal.conflict_target_ids,
                )
                existing_meta = living_repo.get_candidate_meta_map([cand_id]).get(cand_id)
                living_repo.save_candidate_meta(
                    cand_id,
                    _merge_candidate_meta(existing_meta, incoming_meta),
                    now_ts=ts,
                )

        for note_prop in production.prospective_notes:
            living_repo.add_prospective_note(
                msg.session_id,
                note_prop.content,
                target_user_id=msg.user_id,
                topic_hint=note_prop.topic_hint,
                source_message_id=note_prop.source_message_id,
                ttl_seconds=note_prop.ttl_seconds,
                now_ts=ts,
            )
    except Exception as exc:
        logger.debug("私域入站活体记忆生产/核销失败（已静默降级）: %s", exc)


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
    is_public = bool(adapter.capabilities.is_public_channel)
    if not is_public:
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
    is_peer_bot = msg.user_id in getattr(brain.cfg, "bot_peer_users", ())
    if not is_public and not is_peer_bot:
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
            process_private_ingress_living_memory(
                living_repo=living_repo,
                msg=msg,
                adapter=adapter,
                source_message_id=row_id,
                is_owner_dm_session=is_owner_dm(session_id, brain.cfg.owner_users),
                is_ally_bot=is_peer_bot,
                now_ts=msg.created_at,
            )
    if is_owner_dm(session_id, brain.cfg.owner_users):
        brain.lifecycle_scheduler.on_user_reply(msg.created_at)
        if not is_public and not is_peer_bot and getattr(brain.cfg, "enable_affect_flavors", True):
            raw_text = msg.text if (msg.text or "").strip() else msg.display_content
            if detect_farewell_closure(raw_text):
                try:
                    raw_ts = msg.created_at
                    farewell_ts = (
                        int(raw_ts)
                        if isinstance(raw_ts, int) and not isinstance(raw_ts, bool) and raw_ts > 0
                        else int(time.time())
                    )
                    current_affect = brain.state_engine.get_affect_flavors()
                    advanced_affect = advance_flavors(
                        current_affect,
                        farewell_ts,
                        offline_gap_detected=ctx.lifecycle.offline_gap_detected,
                        habituation_window_seconds=brain.cfg.affect_flavors_habituation_window_seconds,
                    )
                    closed_affect = replace(
                        advanced_affect,
                        last_turn_closed_cleanly=True,
                        last_closed_at=farewell_ts,
                        silence_anchor_ts=farewell_ts,
                    )
                    brain.state_engine.save_affect_flavors(closed_affect)
                except Exception as exc:
                    logger.debug("主人私聊记录告别闭合态失败（已静默降级）: %s", exc)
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
