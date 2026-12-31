"""单向上下文记忆隐私膜（PrivacyMembrane，schema v8）。

职责与边界：
- 作为对话上下文装配读取记忆的唯一门禁，统一消费 `ChannelProfile.memory_read_scope`；
- `PUBLIC_READONLY` 渠道物理禁止查询任何私域表（`user_profiles`、`user_relations`、`owner_memories`、
  `deep_memories`、`prospective_notes`、`relation_state`），仅保留 `sanitized_source_platform == "public"` 的时间线经历；
- `SCOPE_ONLY` 与 `FULL_PRIVATE` 渠道严格按当前 `session_id` 读取活体记忆与关系状态，允许公域时间线经历单向回流私域；
- 提供保守的动态尾部渲染辅助：新表为空时输出空串（与现网提示词字节级一致），非空时绝不拼入 `relation_states` 标量分值或改写固定前缀；
- 对外入口：`MAX_INJECTED_DEEP_MEMORIES`、`MAX_INJECTED_PROSPECTIVE_NOTES`、
  `ScopedMemoryContext`、`PrivacyMembrane`、`render_living_memory_tail`。
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from core.identifiers import (
    SessionId,
    UserId,
    extract_platform,
    extract_raw_id,
    is_owner_dm,
    make_user_id,
    normalize_session_id,
    normalize_user_id,
)
from core.memory.living_memory_store import (
    DeepMemory,
    ProspectiveNote,
    RelationState,
    compute_content_hash,
)
from core.memory.models import TimelineEvent, UserProfile, UserRelation
from core.memory.timeline_store import TimelineRepository
from core.protocol import (
    AdapterCapabilities,
    ChannelProfile,
    MemoryReadScope,
    SessionScope,
    derive_channel_profile,
)
from platform_constants import BILI_PLATFORM_NAME

if TYPE_CHECKING:
    from core.memory.store import MemoryStore

MAX_INJECTED_DEEP_MEMORIES: int = 3
MAX_INJECTED_PROSPECTIVE_NOTES: int = 2
_PUBLIC_PLATFORMS: frozenset[str] = frozenset({BILI_PLATFORM_NAME, "public"})


@dataclass(frozen=True)
class ScopedMemoryContext:
    """经单向隐私膜裁剪后的不可变会话记忆上下文快照。"""

    read_scope: MemoryReadScope
    profiles: tuple[UserProfile, ...]
    relations: tuple[UserRelation, ...]
    owner_memory_context: str
    deep_memories: tuple[DeepMemory, ...]
    prospective_notes: tuple[ProspectiveNote, ...]
    relation_states: tuple[RelationState, ...]
    timeline_events: tuple[TimelineEvent, ...]
    allow_lore: bool
    allow_session_memes: bool


def render_living_memory_tail(
    ctx: ScopedMemoryContext,
    *,
    max_deep_memories: int = MAX_INJECTED_DEEP_MEMORIES,
    max_prospective_notes: int = MAX_INJECTED_PROSPECTIVE_NOTES,
) -> str:
    """按保守策略渲染活体记忆动态尾部区块。

    - 公域（`PUBLIC_READONLY`）或两类条目均为空时严格返回空字符串，确保与现网提示词字节级一致；
    - 仅渲染自然语言事实与小纸条文本，绝不输出任何权重、召回次数、时间戳或 `relation_states` 数值。
    """
    if ctx.read_scope is MemoryReadScope.PUBLIC_READONLY:
        return ""
    mems = ctx.deep_memories[: max(0, int(max_deep_memories))]
    notes = ctx.prospective_notes[: max(0, int(max_prospective_notes))]
    if not mems and not notes:
        return ""

    sections: list[str] = []
    if mems:
        mem_lines = [f"- {m.content.strip()}" for m in mems if m.content.strip()]
        if mem_lines:
            sections.append(
                "【本会话沉淀的深层记忆（仅作自然背景，切勿生硬背诵）】\n" + "\n".join(mem_lines)
            )
    if notes:
        note_lines: list[str] = []
        for note in notes:
            body = note.content.strip()
            if not body:
                continue
            topic = f"[{note.topic_hint.strip()}] " if note.topic_hint.strip() else ""
            note_lines.append(f"- {topic}{body}")
        if note_lines:
            sections.append(
                "【本会话待自然跟进的小纸条（契合语境时随口一提即可）】\n" + "\n".join(note_lines)
            )
    return "\n".join(sections)


def _invoke_owner_builder(
    builder: Callable[[], str] | Callable[[bool], str],
    *,
    for_group: bool,
) -> str:
    params = inspect.signature(builder).parameters
    if not params:
        return str(builder() or "")  # type: ignore[call-arg]
    return str(builder(for_group) or "")  # type: ignore[call-arg]


class PrivacyMembrane:
    """统一消费 `ChannelProfile` 的上下文记忆读取隐私膜。"""

    def __init__(self, memory: MemoryStore) -> None:
        self._memory = memory

    def _filter_timeline_events(
        self,
        events: Sequence[TimelineEvent],
    ) -> list[TimelineEvent]:
        """对非 `TimelineRepository` 替身兜底过滤 `self_timeline` 墓碑（真实仓库已在读入口完成过滤）。"""
        if isinstance(self._memory.timeline, TimelineRepository):
            return list(events)
        living_repo = getattr(self._memory, "living", None)
        is_tombstoned = getattr(living_repo, "is_tombstoned", None)
        if not callable(is_tombstoned):
            return list(events)
        filtered: list[TimelineEvent] = []
        for ev in events:
            summary = str(ev.first_person_summary or "").strip()
            c_hash = compute_content_hash(summary) if summary else None
            if is_tombstoned(
                target_table="self_timeline",
                target_id=str(ev.id),
                content_hash=c_hash,
            ):
                continue
            filtered.append(ev)
        return filtered

    def _build_fallback_owner_context(
        self,
        *,
        session_id: SessionId,
        for_group: bool,
        owner_user_ids: Sequence[UserId],
        dm_peer_user_id: UserId,
        now_ts: int | None,
    ) -> str:
        norm_owners = [normalize_user_id(u) for u in owner_user_ids if str(u or "").strip()]
        if not norm_owners:
            return ""
        if not for_group:
            norm_peer = normalize_user_id(dm_peer_user_id) if str(dm_peer_user_id).strip() else ""
            if norm_peer:
                if norm_peer not in set(norm_owners):
                    return ""
                target_owners = [norm_peer]
            elif is_owner_dm(session_id, norm_owners):
                plat = extract_platform(session_id)
                raw = extract_raw_id(session_id)
                target_owners = [make_user_id(plat, raw)]
            else:
                return ""
        else:
            target_owners = norm_owners

        items = self._memory.get_owner_memories(
            target_owners,
            for_group=for_group,
            limit=12,
            now_ts=now_ts,
        )
        if not items:
            return ""
        lines = [f"- [{m.category}] {m.content}" for m in items if m.content.strip()]
        if not lines:
            return ""
        title = "【你牢记的主人跨群深层记忆】" if for_group else "【你牢记的主人深层记忆】"
        return f"{title}\n" + "\n".join(lines)

    def assemble(
        self,
        *,
        scope: SessionScope,
        capabilities: AdapterCapabilities | None = None,
        channel_profile: ChannelProfile | None = None,
        profile_user_ids: Sequence[UserId] | None = None,
        exclude_speaker_user_ids: Sequence[UserId] = (),
        relation_user_ids: Sequence[UserId] | None = None,
        state_user_ids: Sequence[UserId] | None = None,
        include_relations: bool = True,
        relations_limit: int = 10,
        owner_memory_builder: Callable[[], str] | Callable[[bool], str] | None = None,
        owner_user_ids: Sequence[UserId] = (),
        dm_peer_user_id: UserId = "",
        deep_memory_limit: int = MAX_INJECTED_DEEP_MEMORIES,
        deep_memory_candidate_limit: int | None = None,
        prospective_note_limit: int = MAX_INJECTED_PROSPECTIVE_NOTES,
        timeline_limit: int = 4,
        include_timeline: bool = True,
        now_ts: int | None = None,
    ) -> ScopedMemoryContext:
        """按渠道 `MemoryReadScope` 组装裁剪后的会话记忆上下文。"""
        resolved_caps = capabilities or AdapterCapabilities(
            is_public_channel=scope.is_public_channel
        )
        resolved_profile = channel_profile or derive_channel_profile(resolved_caps, scope)
        sid = normalize_session_id(scope.session_id, is_private=scope.is_private)
        read_scope = resolved_profile.memory_read_scope
        if extract_platform(sid) in _PUBLIC_PLATFORMS:
            read_scope = MemoryReadScope.PUBLIC_READONLY

        # 1. 公域只读路径：物理零私域查询，仅允许 sanitized_source_platform == "public" 的非墓碑时间线事件
        if read_scope is MemoryReadScope.PUBLIC_READONLY:
            public_timeline: tuple[TimelineEvent, ...] = ()
            if include_timeline and timeline_limit > 0:
                eff_tl_limit = int(timeline_limit)
                raw_events = self._filter_timeline_events(
                    self._memory.timeline.get_recent_events(limit=max(eff_tl_limit * 4, 16))
                )
                public_timeline = tuple(
                    ev for ev in raw_events if ev.sanitized_source_platform == "public"
                )[:eff_tl_limit]
            return ScopedMemoryContext(
                read_scope=MemoryReadScope.PUBLIC_READONLY,
                profiles=(),
                relations=(),
                owner_memory_context="",
                deep_memories=(),
                prospective_notes=(),
                relation_states=(),
                timeline_events=public_timeline,
                allow_lore=False,
                allow_session_memes=False,
            )

        is_group_scope = read_scope is MemoryReadScope.SCOPE_ONLY

        # 2. 成员档案与群友关系（严格限定当前 session_id）
        if profile_user_ids is None:
            fetched_profiles = self._memory.get_session_profiles(sid)
        elif len(profile_user_ids) > 0:
            fetched_profiles = self._memory.get_profiles_for_users(sid, list(profile_user_ids))
        else:
            fetched_profiles = []

        if is_group_scope and exclude_speaker_user_ids and fetched_profiles:
            excluded = {
                normalize_user_id(u) for u in exclude_speaker_user_ids if str(u or "").strip()
            }
            fetched_profiles = [p for p in fetched_profiles if p.user_id not in excluded]

        fetched_relations: list[UserRelation] = []
        if is_group_scope and include_relations:
            if relation_user_ids is not None:
                if len(relation_user_ids) > 0:
                    fetched_relations = self._memory.get_relations_for_users(
                        sid,
                        list(relation_user_ids),
                        limit=max(1, int(relations_limit)),
                    )
            elif profile_user_ids is None:
                fetched_relations = self._memory.get_session_relations(
                    sid,
                    limit=max(1, int(relations_limit)),
                )
            elif len(profile_user_ids) > 0:
                fetched_relations = self._memory.get_relations_for_users(
                    sid,
                    list(profile_user_ids),
                    limit=max(1, int(relations_limit)),
                )

        # 3. 主人深层记忆（群聊 for_group=True 仅共享公开项，主人私聊 for_group=False）
        if owner_memory_builder is not None:
            owner_ctx = _invoke_owner_builder(owner_memory_builder, for_group=is_group_scope)
        else:
            owner_ctx = self._build_fallback_owner_context(
                session_id=sid,
                for_group=is_group_scope,
                owner_user_ids=owner_user_ids,
                dm_peer_user_id=dm_peer_user_id,
                now_ts=now_ts,
            )

        # 4. 活体记忆与确定性关系状态（严格单 session_id，自动过滤过期与墓碑）
        living_repo = getattr(self._memory, "living", None)
        deep_memories: tuple[DeepMemory, ...] = ()
        prospective_notes: tuple[ProspectiveNote, ...] = ()
        relation_states: tuple[RelationState, ...] = ()
        if living_repo is not None:
            effective_deep_limit = (
                max(0, int(deep_memory_candidate_limit))
                if deep_memory_candidate_limit is not None
                else int(deep_memory_limit)
            )
            if effective_deep_limit > 0:
                deep_memories = tuple(
                    living_repo.get_active_deep_memories(
                        sid,
                        limit=effective_deep_limit,
                        now_ts=now_ts,
                    )
                )
            if prospective_note_limit > 0:
                prospective_notes = tuple(
                    living_repo.get_active_prospective_notes(
                        sid,
                        limit=int(prospective_note_limit),
                        now_ts=now_ts,
                    )
                )
            if state_user_ids is not None:
                target_state_uids = list(state_user_ids)
            elif profile_user_ids is not None:
                target_state_uids = list(profile_user_ids)
            elif not is_group_scope and str(dm_peer_user_id).strip():
                target_state_uids = [dm_peer_user_id]
            elif not is_group_scope:
                target_state_uids = [make_user_id(extract_platform(sid), extract_raw_id(sid))]
            else:
                target_state_uids = [p.user_id for p in fetched_profiles]
            if target_state_uids:
                relation_states = tuple(
                    living_repo.get_relation_states_for_users(sid, target_state_uids)
                )

        # 5. 自我时间线（私域允许包含 sanitized_source_platform == "public" 的公域经历单向回流，已过墓碑）
        timeline_events: tuple[TimelineEvent, ...] = ()
        if include_timeline and timeline_limit > 0:
            timeline_events = tuple(
                self._filter_timeline_events(
                    self._memory.timeline.get_recent_events(limit=max(1, int(timeline_limit)))
                )
            )

        return ScopedMemoryContext(
            read_scope=read_scope,
            profiles=tuple(fetched_profiles),
            relations=tuple(fetched_relations),
            owner_memory_context=owner_ctx,
            deep_memories=deep_memories,
            prospective_notes=prospective_notes,
            relation_states=relation_states,
            timeline_events=timeline_events,
            allow_lore=True,
            allow_session_memes=True,
        )
