"""阶段 ①（感知）：构建深层只读 `PerceptionFrame` 的纯阶段函数集合。"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from core.cognition import (
    EvidenceSource,
    FrozenStoredMessage,
    MemorySnapshot,
    PerceptionFrame,
)
from core.identifiers import (
    DESKTOP_PLATFORM,
    ExternalMessageId,
    SessionId,
    SessionKind,
    UserId,
    get_session_kind,
    normalize_external_message_id,
)
from core.media import PreparedImage, download_and_prepare_images
from core.memory import (
    MAX_INJECTED_DEEP_MEMORIES,
    PrivacyMembrane,
    StoredMessage,
)
from core.perception import format_ocr_quote_block, rerank_deep_memories
from core.pipeline.deps import BurstSummary, PendingMessageItem, PipelineDeps
from core.pipeline.scratch import TurnScratch
from core.protocol import (
    ChannelAdapter,
    IncomingMessage,
    MemoryReadScope,
    SessionScope,
    derive_channel_profile,
)

_MIN_ATTENTION_FETCH_LIMIT: int = 40
_GROUP_RELATIONS_LIMIT: int = 10
_DEEP_MEMORY_SEMANTIC_CANDIDATE_LIMIT: int = 24


def build_speaker_cards(
    deps: PipelineDeps,
    session_id: SessionId,
    items: list[PendingMessageItem],
    *,
    allow_profile_lookup: bool = True,
) -> str:
    lines: list[str] = []
    seen_uids: set[UserId] = set()
    for it in items:
        if it.user_id in seen_uids:
            continue
        seen_uids.add(it.user_id)
        profile = (
            deps.memory.get_user_profile(session_id, it.user_id) if allow_profile_lookup else None
        )
        traits = profile.traits if (profile and profile.traits) else "暂无"
        memo = profile.memo if (profile and profile.memo) else "暂无"
        if allow_profile_lookup and deps.is_owner(it.user_id):
            role_label = "主人"
        elif allow_profile_lookup and deps.is_admin(it.user_id):
            role_label = "管理员"
        elif allow_profile_lookup and it.user_id in deps.cfg.bot_peer_users:
            role_label = "友军机器人"
        else:
            role_label = "好友" if it.is_private else "群友"
        lines.append(
            f"- 昵称：{it.nickname} | ID：{it.user_id} | 身份：{role_label}"
            f" | 性格：{traits} | 备注：{memo}"
        )
    return "\n".join(lines)


def make_pending_item(
    adapter: ChannelAdapter,
    msg: IncomingMessage,
    display_content: str,
    row_id: int,
    is_direct: bool,
    is_followup: bool = False,
) -> PendingMessageItem:
    return PendingMessageItem(
        adapter=adapter,
        platform=msg.platform,
        session_id=msg.session_id,
        target_id=msg.target_id,
        is_private=msg.is_private,
        user_id=msg.user_id,
        self_id=msg.self_id,
        message_id=normalize_external_message_id(msg.message_id),
        nickname=msg.nickname,
        display_content=display_content,
        image_urls=list(msg.image_urls),
        reply_message_id=normalize_external_message_id(msg.reply_message_id),
        row_id=row_id,
        is_direct=is_direct,
        received_at=time.monotonic(),
        is_followup=is_followup,
        at_user_ids=list(msg.at_user_ids),
    )


def summarize_burst_senders(items: list[PendingMessageItem]) -> BurstSummary:
    unique_senders: list[tuple[UserId, str]] = []
    seen_uids: set[UserId] = set()
    for it in items:
        if it.user_id not in seen_uids:
            seen_uids.add(it.user_id)
            unique_senders.append((it.user_id, it.nickname))

    if len(unique_senders) == 1:
        uid, nick = unique_senders[0]
        current_sender = f"{nick}(ID:{uid})"
        current_content = "\n".join((it.display_content or "[发了一张图片/表情包]") for it in items)
    else:
        current_sender = "、".join(f"{nick}(ID:{uid})" for uid, nick in unique_senders)
        current_content = "\n".join(
            f"{it.nickname}(ID:{it.user_id}): {it.display_content or '[发了一张图片/表情包]'}"
            for it in items
        )

    direct_items = [it for it in items if it.is_direct]
    reply_target = direct_items[-1].message_id if direct_items else items[-1].message_id
    return BurstSummary(
        unique_senders=unique_senders,
        current_sender=current_sender,
        current_content=current_content,
        reply_target_msg_id=reply_target,
    )


async def collect_quoted_and_images(
    deps: PipelineDeps,
    adapter: ChannelAdapter,
    session_id: SessionId,
    items: list[PendingMessageItem],
) -> tuple[str, list[PreparedImage], set[ExternalMessageId]]:
    quoted_texts: list[str] = []
    all_image_urls: list[str] = []
    seen_reply_ids: set[ExternalMessageId] = set()

    for it in items:
        all_image_urls.extend(it.image_urls)
        rid = it.reply_message_id
        if rid is not None and rid not in seen_reply_ids:
            seen_reply_ids.add(rid)
            q_text, q_imgs = await deps.resolve_quoted_message(adapter, session_id, rid, it.self_id)
            if q_text:
                quoted_texts.append(q_text)
            all_image_urls.extend(q_imgs)

    prepared_images = await download_and_prepare_images(
        all_image_urls,
        deps.http_client,
        max_count=deps.cfg.max_images_per_request,
    )
    return "\n".join(quoted_texts), prepared_images, seen_reply_ids


def select_context_history(
    deps: PipelineDeps,
    *,
    session_id: SessionId,
    items: list[PendingMessageItem],
    seen_reply_ids: set[ExternalMessageId],
    query_text: str,
    is_direct: bool,
    is_private: bool,
    has_images: bool,
) -> tuple[list[StoredMessage], str]:
    burst_row_ids = {it.row_id for it in items}
    max_age_sec = (
        int(deps.cfg.context_max_age_hours * 3600) if deps.cfg.context_max_age_hours > 0 else None
    )
    fetch_limit = (
        max(deps.cfg.context_limit * 2, _MIN_ATTENTION_FETCH_LIMIT)
        if deps.cfg.enable_context_attention
        else deps.cfg.context_limit
    )
    recent = deps.memory.get_recent_messages(
        session_id,
        limit=fetch_limit + len(burst_row_ids),
        max_age_seconds=max_age_sec,
    )
    candidate_history = [m for m in recent if m.id not in burst_row_ids]

    if deps.cfg.enable_context_attention and candidate_history:
        burst_at_uids = {uid for it in items for uid in it.at_user_ids}
        attn_result = deps.attention.select(
            candidates=candidate_history,
            current_user_ids={it.user_id for it in items},
            mentioned_user_ids=burst_at_uids,
            quoted_message_ids=seen_reply_ids,
            owner_user_ids=deps.cfg.owner_users,
            current_text=query_text,
            is_direct=is_direct,
            is_private=is_private,
            has_images=has_images,
            max_context_limit=deps.cfg.context_limit,
            context_mode=deps.cfg.context_mode,
            context_window_size=deps.cfg.context_window_size,
            stale_media_hours=deps.cfg.context_stale_media_hours,
        )
        return (
            attn_result.selected_messages,
            deps.attention.format_for_prompt(
                attn_result,
                is_private=is_private,
                chronological=deps.cfg.context_mode == "chronological",
            ),
        )
    return candidate_history[-deps.cfg.context_limit :], ""


async def run_local_ocr_stage(
    local_perception: Any,
    prepared_images: Sequence[PreparedImage],
    *,
    skip_cloud: bool,
) -> tuple[list[PreparedImage], list[dict[str, Any]], list[str]]:
    ocr_records: list[dict[str, Any]] = []
    ocr_quote_blocks: list[str] = []
    outbound_images: list[PreparedImage] = []
    for img in prepared_images:
        ocr_res = await local_perception.recognize_image(img.data)
        intercepted = (
            bool(
                local_perception.should_intercept_cloud_vision(ocr_res, is_animated=img.is_animated)
            )
            if ocr_res is not None
            else False
        )
        if ocr_res is not None:
            ocr_records.append(
                ocr_res.to_sensor_dict(image_sha256=img.sha256, intercepted=intercepted)
            )
        if skip_cloud and intercepted and ocr_res is not None:
            quote_block = format_ocr_quote_block(ocr_res)
            if quote_block:
                ocr_quote_blocks.append(quote_block)
                continue
        outbound_images.append(img)
    return outbound_images, ocr_records, ocr_quote_blocks


async def _assemble_scoped_memory_snapshot(
    deps: PipelineDeps,
    *,
    scope: SessionScope,
    adapter: ChannelAdapter,
    channel_profile: Any,
    is_public_scope: bool,
    is_private: bool,
    items: list[PendingMessageItem],
    recent_without_current: list[StoredMessage],
    query_text: str,
    query_embedding: tuple[float, ...] | None,
) -> MemorySnapshot:
    active_uids = (
        {it.user_id for it in items}
        | {uid for it in items for uid in it.at_user_ids}
        | {m.user_id for m in recent_without_current if m.role == "user"}
    )
    profile_uids = set(active_uids)
    effective_profiles_mode = (
        "off" if deps.cfg.enable_memory_pull_tools else deps.cfg.inject_profiles_mode
    )
    if effective_profiles_mode == "off":
        profile_uids = set()
    elif effective_profiles_mode == "minimal":
        recent_uids = {m.user_id for m in recent_without_current[-10:] if m.role == "user"}
        profile_uids = {it.user_id for it in items} | recent_uids

    last_item = items[-1]
    membrane = deps.privacy_membrane or PrivacyMembrane(deps.memory)
    assemble_kwargs: dict[str, Any] = {
        "scope": scope,
        "capabilities": adapter.capabilities,
        "channel_profile": channel_profile,
        "profile_user_ids": list(profile_uids),
        "exclude_speaker_user_ids": ([it.user_id for it in items] if not is_private else ()),
        "relation_user_ids": list(profile_uids),
        "state_user_ids": list(active_uids),
        "include_relations": (not is_private and effective_profiles_mode == "full"),
        "relations_limit": _GROUP_RELATIONS_LIMIT,
        "owner_memory_builder": lambda: deps.build_owner_memory_context(
            session_id=scope.session_id,
            dm_peer_user_id=last_item.user_id,
            is_private=is_private,
            active_uids=active_uids,
            query_text=query_text,
        ),
        "timeline_limit": 4,
    }
    if not is_public_scope and query_embedding is not None:
        assemble_kwargs["deep_memory_candidate_limit"] = _DEEP_MEMORY_SEMANTIC_CANDIDATE_LIMIT
    mem_ctx = membrane.assemble(**assemble_kwargs)
    memory_snapshot = MemorySnapshot.from_scoped_context(
        mem_ctx,
        is_public_channel=is_public_scope,
    )
    local_perception = deps.local_perception
    if not is_public_scope and memory_snapshot.deep_memories:
        if query_embedding is not None and local_perception is not None:
            cand_embs = await local_perception.embed_texts(
                [m.content for m in memory_snapshot.deep_memories],
                is_query=False,
            )
            reranked_deep = rerank_deep_memories(
                memory_snapshot.deep_memories,
                query_embedding=query_embedding,
                candidate_embeddings=cand_embs,
                limit=MAX_INJECTED_DEEP_MEMORIES,
            )
            memory_snapshot = replace(memory_snapshot, deep_memories=reranked_deep)
        elif len(memory_snapshot.deep_memories) > MAX_INJECTED_DEEP_MEMORIES:
            memory_snapshot = replace(
                memory_snapshot,
                deep_memories=memory_snapshot.deep_memories[:MAX_INJECTED_DEEP_MEMORIES],
            )
    return memory_snapshot


async def _extract_query_embedding_signal(
    local_perception: Any,
    query_text: str,
    *,
    is_public_scope: bool,
    sensor_signals: dict[str, Any],
) -> tuple[float, ...] | None:
    if (
        is_public_scope
        or local_perception is None
        or not bool(getattr(local_perception, "embedding_enabled", False))
        or not query_text.strip()
    ):
        return None
    emb_list = await local_perception.embed_texts([query_text], is_query=True)
    if not (emb_list and len(emb_list) == 1 and emb_list[0]):
        return None
    query_embedding = tuple(emb_list[0])
    sensor_signals["query_embedding"] = query_embedding
    emb_plugin = getattr(local_perception, "embedding", None)
    sensor_signals["embedding_meta"] = {
        "available": True,
        "model_version": str(getattr(emb_plugin, "model_version", "") or ""),
        "dim": len(query_embedding),
    }
    return query_embedding


def _resolve_evidence_source(
    items: Sequence[PendingMessageItem],
    *,
    quoted_text: str,
    has_outbound_images: bool,
    sensor_signals: dict[str, Any],
) -> str:
    has_external_media_payload = has_outbound_images or bool(
        sensor_signals.get("ocr_outbound_appendix")
    )
    if has_external_media_payload and all(not (it.display_content or "").strip() for it in items):
        return EvidenceSource.EXTERNAL_MEDIA.value
    if quoted_text:
        return EvidenceSource.QUOTED.value
    return EvidenceSource.USER_EXPLICIT.value


def _record_perception_trace(
    turn: TurnScratch | None,
    frame: PerceptionFrame,
    *,
    is_public_scope: bool,
) -> None:
    if turn is None or not turn.trace_builder.is_active:
        return
    if frame.scope.platform == DESKTOP_PLATFORM:
        session_kind = "desktop"
        trigger_kind = "desktop_dm"
    elif is_public_scope:
        session_kind = (
            "public_feed"
            if get_session_kind(frame.scope.session_id) is SessionKind.FEED
            else "public_thread"
        )
        trigger_kind = "public_mention" if frame.is_direct else "public_comment"
    elif frame.is_owner_dm:
        session_kind = "owner_private"
        trigger_kind = "owner_dm"
    elif frame.is_private:
        session_kind = "private"
        trigger_kind = "private_dm"
    else:
        session_kind = "group"
        trigger_kind = (
            "followup" if frame.is_followup else ("direct" if frame.is_direct else "ambient")
        )
    tb = turn.trace_builder
    tb.record_perception(
        session_id=frame.scope.session_id,
        session_kind=session_kind,
        platform=frame.scope.platform,
        is_direct=frame.is_direct,
        is_followup=frame.is_followup,
        burst_count=frame.burst_count,
        has_images=bool(frame.prepared_images or frame.sensor_signals.get("ocr")),
        trigger_kind=trigger_kind,
        is_public_channel=is_public_scope,
    )
    owner_ctx = "" if is_public_scope else str(frame.memory_snapshot.owner_memory_context or "")
    tb.record_source(
        "owner_memory",
        injected=bool(owner_ctx.strip()),
        count=len([ln for ln in owner_ctx.splitlines() if ln.strip().startswith("-")])
        if owner_ctx.strip()
        else 0,
        chars=len(owner_ctx),
    )


async def perceive_burst(
    deps: PipelineDeps,
    session_id: SessionId,
    items: list[PendingMessageItem],
    *,
    select_history_fn: Any = None,
    turn: TurnScratch | None = None,
) -> PerceptionFrame:
    """阶段 ①（感知）：收集连发摘要、引用/图片、历史上下文与单向隐私膜快照，产出深层只读 `PerceptionFrame`。"""
    last_item = items[-1]
    adapter = last_item.adapter
    is_private = bool(last_item.is_private)
    is_direct = True if is_private else any(it.is_direct for it in items)
    is_followup = any(it.is_followup for it in items)
    summary = summarize_burst_senders(items)
    scope = SessionScope(
        platform=last_item.platform,
        session_id=session_id,
        target_id=last_item.target_id,
        is_private=is_private,
        is_public_channel=bool(adapter.capabilities.is_public_channel),
    )
    channel_profile = derive_channel_profile(adapter.capabilities, scope)
    is_public_scope = bool(
        scope.is_public_channel
        or channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
    )
    speaker_cards = build_speaker_cards(
        deps, session_id, items, allow_profile_lookup=(not is_public_scope)
    )
    quoted_text, prepared_images, seen_reply_ids = await collect_quoted_and_images(
        deps, adapter, session_id, items
    )
    query_text = f"{summary.current_content}\n{quoted_text}".strip()
    local_perception = deps.local_perception
    sensor_signals: dict[str, Any] = {}
    outbound_images: list[PreparedImage] = list(prepared_images)
    if (
        prepared_images
        and local_perception is not None
        and bool(getattr(local_perception, "ocr_enabled", False))
    ):
        outbound_images, ocr_records, ocr_quote_blocks = await run_local_ocr_stage(
            local_perception,
            prepared_images,
            skip_cloud=bool(getattr(deps.cfg, "local_ocr_skip_cloud_vision", True)),
        )
        if ocr_records:
            sensor_signals["ocr"] = tuple(ocr_records)
        if ocr_quote_blocks:
            sensor_signals["ocr_outbound_appendix"] = "\n".join(ocr_quote_blocks)

    has_outbound_images = bool(outbound_images)
    history_selector = (
        select_history_fn
        if callable(select_history_fn)
        else lambda **kw: select_context_history(deps, **kw)
    )
    recent_without_current, attention_context_block = history_selector(
        session_id=session_id,
        items=items,
        seen_reply_ids=seen_reply_ids,
        query_text=query_text,
        is_direct=is_direct,
        is_private=is_private,
        has_images=has_outbound_images,
    )
    query_embedding = await _extract_query_embedding_signal(
        local_perception,
        query_text,
        is_public_scope=is_public_scope,
        sensor_signals=sensor_signals,
    )
    memory_snapshot = await _assemble_scoped_memory_snapshot(
        deps,
        scope=scope,
        adapter=adapter,
        channel_profile=channel_profile,
        is_public_scope=is_public_scope,
        is_private=is_private,
        items=items,
        recent_without_current=recent_without_current,
        query_text=query_text,
        query_embedding=query_embedding,
    )
    global_attn = deps.global_attention
    attention_load = (
        float(global_attn.get_snapshot().attention_load) if global_attn is not None else 0.0
    )
    evidence_source = _resolve_evidence_source(
        items,
        quoted_text=quoted_text,
        has_outbound_images=has_outbound_images,
        sensor_signals=sensor_signals,
    )
    current_sender_is_owner = deps.is_owner(last_item.user_id)
    is_owner_dm = bool(is_private and not is_public_scope and current_sender_is_owner)

    frame = PerceptionFrame(
        scope=scope,
        channel_profile=channel_profile,
        burst_sender=summary.current_sender,
        clean_text=summary.current_content,
        query_text=query_text,
        quoted_text=quoted_text,
        unique_senders=tuple(summary.unique_senders),
        reply_target_msg_id=summary.reply_target_msg_id,
        prepared_images=tuple(outbound_images),
        recent_messages=tuple(FrozenStoredMessage.from_message(m) for m in recent_without_current),
        attention_context_block=attention_context_block,
        speaker_cards=speaker_cards,
        memory_snapshot=memory_snapshot,
        is_direct=is_direct,
        is_private=is_private,
        is_owner_dm=is_owner_dm,
        current_sender_is_owner=current_sender_is_owner,
        is_followup=is_followup,
        primary_user_id=last_item.user_id,
        primary_nickname=last_item.nickname,
        self_id=last_item.self_id,
        burst_count=len(items),
        at_user_ids=tuple(uid for it in items for uid in it.at_user_ids),
        started_at=last_item.received_at,
        attention_load=attention_load,
        confidence=1.0,
        evidence_source=evidence_source,
        sensor_signals=sensor_signals,
    )
    _record_perception_trace(turn, frame, is_public_scope=is_public_scope)
    return frame
