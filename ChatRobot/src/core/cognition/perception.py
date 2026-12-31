"""四段认知管线阶段 ①（感知）不可变交接对象与深层只读快照视图。

职责与边界：
- 定义 `PerceptionFrame` 及所有嵌套可变领域模型的冻结快照（`FrozenUserProfile`、
  `FrozenUserRelation`、`FrozenTimelineEvent`、`FrozenStoredMessage`、
  `FrozenGlobalStateSnapshot`、`MemorySnapshot`）；
- `sensor_signals` 在构造期深拷贝并递归冻结为 `MappingProxyType`，防止上游或下游就地篡改；
- 公域渠道（`scope.is_public_channel` 或 `MemoryReadScope.PUBLIC_READONLY`）下物理强制清空
  全部私域记忆字段；
- 纯数据与纯校验模块：严禁导入 `BotBrain`、数据库、`GeminiLLM`、`adapters` 或 `integrations`。
"""

from __future__ import annotations

import math
from array import array as py_array
from collections.abc import Mapping, MutableSequence, MutableSet
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from core.identifiers import ExternalMessageId, SessionId, UserId
from core.media import PreparedImage
from core.memory.living_memory_store import DeepMemory, ProspectiveNote, RelationState
from core.memory.models import StoredMessage, TimelineEvent, UserProfile, UserRelation
from core.memory.privacy_membrane import ScopedMemoryContext
from core.persona.state_math import DEFAULT_SATIETY
from core.protocol import ChannelProfile, MemoryReadScope, SessionScope

if TYPE_CHECKING:
    from core.persona.state import GlobalStateSnapshot

_EMPTY_MAPPING: Mapping[str, Any] = MappingProxyType({})

_np: Any
try:
    import numpy as _np_mod

    _np = _np_mod
except ImportError:  # pragma: no cover
    _np = None


class EvidenceSource(StrEnum):
    """感知帧来源监控轻契约标签。"""

    USER_EXPLICIT = "user_explicit"
    QUOTED = "quoted"
    EXTERNAL_MEDIA = "external_media"
    INFERRED = "inferred"


def freeze_value(value: Any) -> Any:
    """递归将可变容器与数值数组转换为只读不可变副本。

    - ``Mapping`` -> ``MappingProxyType``
    - ``numpy.ndarray`` -> 递归冻结的不可变 ``tuple``（0 维标量数组转为标量）
    - ``numpy.generic`` -> 原生 Python 不可变标量
    - ``list`` / ``tuple`` / ``array.array`` / 其它 ``MutableSequence``（排除 ``bytearray``）-> ``tuple``
    - ``set`` / ``frozenset`` / 其它 ``MutableSet`` -> ``frozenset``
    - ``bytearray`` / ``memoryview`` -> ``bytes``
    """
    if isinstance(value, Mapping):
        return MappingProxyType({k: freeze_value(v) for k, v in value.items()})
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, memoryview):
        return value.tobytes()
    if _np is not None:
        if isinstance(value, _np.ndarray):
            return freeze_value(value.tolist())
        if isinstance(value, _np.generic):
            return value.item()
    if isinstance(value, (list, tuple, py_array, MutableSequence)):
        return tuple(freeze_value(item) for item in value)
    if isinstance(value, (set, frozenset, MutableSet)):
        return frozenset(freeze_value(item) for item in value)
    return value


def freeze_mapping(mapping: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """将输入映射深拷贝并递归冻结为 `MappingProxyType`。"""
    if mapping is None:
        return _EMPTY_MAPPING
    if not isinstance(mapping, Mapping):
        raise TypeError("sensor_signals 必须为映射类型")
    if not mapping:
        return _EMPTY_MAPPING
    copied: dict[str, Any] = {}
    for key, val in mapping.items():
        if not isinstance(key, str):
            raise TypeError(f"sensor_signals 键必须为字符串，实际为 {type(key).__name__}")
        copied[key] = freeze_value(val)
    return MappingProxyType(copied)


def _clamp_unit_float(value: float, *, field_name: str) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{field_name} 不能为布尔值")
    numeric = float(value)
    if math.isnan(numeric):
        return 0.0
    return max(0.0, min(1.0, numeric))


def _clamp_non_negative_float(value: float, *, field_name: str) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{field_name} 不能为布尔值")
    numeric = float(value)
    if math.isnan(numeric) or numeric < 0.0:
        return 0.0
    return numeric


@dataclass(frozen=True)
class FrozenUserProfile:
    """`UserProfile` 的深层不可变只读视图。"""

    session_id: SessionId
    user_id: UserId
    nickname: str
    memo: str
    updated_at: int
    traits: str = ""

    @classmethod
    def from_profile(cls, profile: UserProfile | FrozenUserProfile) -> FrozenUserProfile:
        if isinstance(profile, cls):
            return profile
        return cls(
            session_id=str(profile.session_id),
            user_id=str(profile.user_id),
            nickname=str(profile.nickname),
            memo=str(profile.memo),
            updated_at=int(profile.updated_at),
            traits=str(profile.traits),
        )


@dataclass(frozen=True)
class FrozenUserRelation:
    """`UserRelation` 的深层不可变只读视图。"""

    session_id: SessionId
    user_a: UserId
    user_b: UserId
    nick_a: str
    nick_b: str
    relation: str
    updated_at: int

    @classmethod
    def from_relation(cls, relation: UserRelation | FrozenUserRelation) -> FrozenUserRelation:
        if isinstance(relation, cls):
            return relation
        return cls(
            session_id=str(relation.session_id),
            user_a=str(relation.user_a),
            user_b=str(relation.user_b),
            nick_a=str(relation.nick_a),
            nick_b=str(relation.nick_b),
            relation=str(relation.relation),
            updated_at=int(relation.updated_at),
        )


@dataclass(frozen=True)
class FrozenTimelineEvent:
    """`TimelineEvent` 的深层不可变只读视图。"""

    id: int
    timestamp: int
    sanitized_source_platform: str
    event_type: str
    first_person_summary: str
    source_ref_id: str
    mood_tag: str
    shared_at: int = 0
    created_at: int = 0

    @classmethod
    def from_event(cls, event: TimelineEvent | FrozenTimelineEvent) -> FrozenTimelineEvent:
        if isinstance(event, cls):
            return event
        return cls(
            id=int(event.id),
            timestamp=int(event.timestamp),
            sanitized_source_platform=str(event.sanitized_source_platform),
            event_type=str(event.event_type),
            first_person_summary=str(event.first_person_summary),
            source_ref_id=str(event.source_ref_id),
            mood_tag=str(event.mood_tag),
            shared_at=int(event.shared_at),
            created_at=int(event.created_at),
        )


@dataclass(frozen=True)
class FrozenStoredMessage:
    """`StoredMessage` 的深层不可变只读视图（将可变 `image_urls` 冻结为 `tuple[str, ...]`）。"""

    id: int
    session_id: SessionId
    message_id: ExternalMessageId | None
    user_id: UserId
    nickname: str
    role: str
    content: str
    image_urls: tuple[str, ...] = ()
    image_caption: str = ""
    created_at: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "image_urls", tuple(str(url) for url in self.image_urls))

    @classmethod
    def from_message(cls, message: StoredMessage | FrozenStoredMessage) -> FrozenStoredMessage:
        if isinstance(message, cls):
            return message
        return cls(
            id=int(message.id),
            session_id=str(message.session_id),
            message_id=message.message_id,
            user_id=str(message.user_id),
            nickname=str(message.nickname),
            role=str(message.role),
            content=str(message.content),
            image_urls=tuple(str(url) for url in message.image_urls),
            image_caption=str(message.image_caption),
            created_at=int(message.created_at),
        )


@dataclass(frozen=True)
class FrozenGlobalStateSnapshot:
    """`GlobalStateSnapshot` 的深层不可变只读视图（覆盖全部 21 个状态字段）。"""

    mood: float = 60.0
    energy: float = 80.0
    social_battery: float = 80.0
    activity_mode: str = "活跃"
    last_active_ts: int = 0
    tomorrow_mood_bias: float = 0.0
    last_cue_id: str = ""
    owner_signal_note: str | None = None
    owner_signal_expires_ts: int = 0
    consecutive_ignored: int = 0
    last_proactive_ts: int = 0
    last_reflection_ts: int = 0
    last_drift_check_ts: int = 0
    updated_at: int = 0
    satiety: float = DEFAULT_SATIETY
    last_fed_at: int = 0
    last_food: str = ""
    satiety_updated_at: int = 0
    mood_fast: float = 0.0
    mood_slow: float = 60.0
    activity_mode_since: int = 0

    @classmethod
    def from_state(
        cls, state: GlobalStateSnapshot | FrozenGlobalStateSnapshot
    ) -> FrozenGlobalStateSnapshot:
        if isinstance(state, cls):
            return state
        return cls(
            mood=float(state.mood),
            energy=float(state.energy),
            social_battery=float(state.social_battery),
            activity_mode=str(state.activity_mode),
            last_active_ts=int(state.last_active_ts),
            tomorrow_mood_bias=float(state.tomorrow_mood_bias),
            last_cue_id=str(state.last_cue_id),
            owner_signal_note=(
                str(state.owner_signal_note) if state.owner_signal_note is not None else None
            ),
            owner_signal_expires_ts=int(state.owner_signal_expires_ts),
            consecutive_ignored=int(state.consecutive_ignored),
            last_proactive_ts=int(state.last_proactive_ts),
            last_reflection_ts=int(state.last_reflection_ts),
            last_drift_check_ts=int(state.last_drift_check_ts),
            updated_at=int(state.updated_at),
            satiety=float(state.satiety),
            last_fed_at=int(state.last_fed_at),
            last_food=str(state.last_food),
            satiety_updated_at=int(state.satiety_updated_at),
            mood_fast=float(state.mood_fast),
            mood_slow=float(state.mood_slow),
            activity_mode_since=int(state.activity_mode_since),
        )


@dataclass(frozen=True)
class MemorySnapshot:
    """`ScopedMemoryContext` 的深层不可变快照视图（公域 `PUBLIC_READONLY` 物理强制空）。"""

    read_scope: MemoryReadScope
    profiles: tuple[FrozenUserProfile, ...] = ()
    relations: tuple[FrozenUserRelation, ...] = ()
    owner_memory_context: str = ""
    deep_memories: tuple[DeepMemory, ...] = ()
    prospective_notes: tuple[ProspectiveNote, ...] = ()
    relation_states: tuple[RelationState, ...] = ()
    timeline_events: tuple[FrozenTimelineEvent, ...] = ()
    allow_lore: bool = False
    allow_session_memes: bool = False

    def __post_init__(self) -> None:
        resolved_scope = MemoryReadScope(self.read_scope)
        object.__setattr__(self, "read_scope", resolved_scope)
        if resolved_scope is MemoryReadScope.PUBLIC_READONLY:
            public_timeline = tuple(
                FrozenTimelineEvent.from_event(ev)
                for ev in self.timeline_events
                if str(ev.sanitized_source_platform) == "public"
            )
            object.__setattr__(self, "profiles", ())
            object.__setattr__(self, "relations", ())
            object.__setattr__(self, "owner_memory_context", "")
            object.__setattr__(self, "deep_memories", ())
            object.__setattr__(self, "prospective_notes", ())
            object.__setattr__(self, "relation_states", ())
            object.__setattr__(self, "timeline_events", public_timeline)
            object.__setattr__(self, "allow_lore", False)
            object.__setattr__(self, "allow_session_memes", False)
            return

        object.__setattr__(
            self,
            "profiles",
            tuple(FrozenUserProfile.from_profile(p) for p in self.profiles),
        )
        object.__setattr__(
            self,
            "relations",
            tuple(FrozenUserRelation.from_relation(r) for r in self.relations),
        )
        object.__setattr__(self, "owner_memory_context", str(self.owner_memory_context or ""))
        object.__setattr__(self, "deep_memories", tuple(self.deep_memories))
        object.__setattr__(self, "prospective_notes", tuple(self.prospective_notes))
        object.__setattr__(self, "relation_states", tuple(self.relation_states))
        object.__setattr__(
            self,
            "timeline_events",
            tuple(FrozenTimelineEvent.from_event(ev) for ev in self.timeline_events),
        )
        object.__setattr__(self, "allow_lore", bool(self.allow_lore))
        object.__setattr__(self, "allow_session_memes", bool(self.allow_session_memes))

    @classmethod
    def empty_public(cls) -> MemorySnapshot:
        """返回公域只读物理空记忆快照。"""
        return cls(read_scope=MemoryReadScope.PUBLIC_READONLY)

    @classmethod
    def from_scoped_context(
        cls,
        ctx: ScopedMemoryContext,
        *,
        is_public_channel: bool = False,
    ) -> MemorySnapshot:
        """将浅冻结 `ScopedMemoryContext` 转为深层不可变 `MemorySnapshot`。"""
        if is_public_channel or ctx.read_scope is MemoryReadScope.PUBLIC_READONLY:
            return cls(
                read_scope=MemoryReadScope.PUBLIC_READONLY,
                timeline_events=tuple(
                    FrozenTimelineEvent.from_event(ev) for ev in ctx.timeline_events
                ),
            )
        return cls(
            read_scope=ctx.read_scope,
            profiles=tuple(FrozenUserProfile.from_profile(p) for p in ctx.profiles),
            relations=tuple(FrozenUserRelation.from_relation(r) for r in ctx.relations),
            owner_memory_context=ctx.owner_memory_context,
            deep_memories=tuple(ctx.deep_memories),
            prospective_notes=tuple(ctx.prospective_notes),
            relation_states=tuple(ctx.relation_states),
            timeline_events=tuple(FrozenTimelineEvent.from_event(ev) for ev in ctx.timeline_events),
            allow_lore=ctx.allow_lore,
            allow_session_memes=ctx.allow_session_memes,
        )


_UNSET_MEMORY_SNAPSHOT: MemorySnapshot = MemorySnapshot(read_scope=MemoryReadScope.PUBLIC_READONLY)


def _coerce_memory_snapshot(
    value: MemorySnapshot | ScopedMemoryContext,
    *,
    force_public: bool,
    default_read_scope: MemoryReadScope,
) -> MemorySnapshot:
    if force_public:
        if value is _UNSET_MEMORY_SNAPSHOT:
            return MemorySnapshot.empty_public()
        if isinstance(value, (MemorySnapshot, ScopedMemoryContext)):
            return MemorySnapshot(
                read_scope=MemoryReadScope.PUBLIC_READONLY,
                timeline_events=tuple(
                    FrozenTimelineEvent.from_event(ev) for ev in value.timeline_events
                ),
            )
        raise TypeError(
            f"memory_snapshot 必须为 MemorySnapshot 或 ScopedMemoryContext，实际为 {type(value).__name__}"
        )
    if value is _UNSET_MEMORY_SNAPSHOT:
        return MemorySnapshot(read_scope=default_read_scope)
    if isinstance(value, MemorySnapshot):
        return value
    if isinstance(value, ScopedMemoryContext):
        return MemorySnapshot.from_scoped_context(value, is_public_channel=False)
    raise TypeError(
        f"memory_snapshot 必须为 MemorySnapshot 或 ScopedMemoryContext，实际为 {type(value).__name__}"
    )


@dataclass(frozen=True)
class PerceptionFrame:
    """四段认知管线阶段 ① 产出的深层不可变感知帧。"""

    scope: SessionScope
    channel_profile: ChannelProfile
    burst_sender: str
    clean_text: str
    query_text: str
    quoted_text: str = ""
    unique_senders: tuple[tuple[UserId, str], ...] = ()
    reply_target_msg_id: ExternalMessageId | None = None
    prepared_images: tuple[PreparedImage, ...] = ()
    recent_messages: tuple[FrozenStoredMessage, ...] = ()
    attention_context_block: str = ""
    speaker_cards: str = ""
    memory_snapshot: MemorySnapshot = _UNSET_MEMORY_SNAPSHOT
    is_direct: bool = False
    is_private: bool = False
    is_owner_dm: bool = False
    current_sender_is_owner: bool = False
    is_followup: bool = False
    primary_user_id: UserId = ""
    primary_nickname: str = ""
    self_id: UserId = ""
    burst_count: int = 1
    at_user_ids: tuple[UserId, ...] = ()
    started_at: float = 0.0
    attention_load: float = 0.0
    confidence: float = 1.0
    evidence_source: str = EvidenceSource.USER_EXPLICIT.value
    sensor_signals: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)

    def __post_init__(self) -> None:
        if isinstance(self.burst_count, bool):
            raise TypeError("burst_count 不能为布尔值")
        if isinstance(self.started_at, bool):
            raise TypeError("started_at 不能为布尔值")

        is_public = bool(
            self.scope.is_public_channel
            or self.channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
        )
        effective_private = bool(self.is_private and self.scope.is_private and not is_public)
        effective_owner_dm = bool(self.is_owner_dm and effective_private and not is_public)

        object.__setattr__(self, "is_direct", bool(self.is_direct))
        object.__setattr__(self, "is_private", effective_private)
        object.__setattr__(self, "is_owner_dm", effective_owner_dm)
        object.__setattr__(self, "current_sender_is_owner", bool(self.current_sender_is_owner))
        object.__setattr__(self, "is_followup", bool(self.is_followup))
        object.__setattr__(
            self,
            "unique_senders",
            tuple((str(uid), str(nick)) for uid, nick in self.unique_senders),
        )
        images_tuple = tuple(self.prepared_images)
        for img in images_tuple:
            if not isinstance(img, PreparedImage):
                raise TypeError(
                    f"prepared_images 元素必须为 PreparedImage，实际为 {type(img).__name__}"
                )
        object.__setattr__(self, "prepared_images", images_tuple)
        object.__setattr__(
            self,
            "recent_messages",
            tuple(FrozenStoredMessage.from_message(msg) for msg in self.recent_messages),
        )
        object.__setattr__(self, "at_user_ids", tuple(str(uid) for uid in self.at_user_ids))
        object.__setattr__(self, "burst_count", max(0, int(self.burst_count)))
        object.__setattr__(self, "started_at", float(self.started_at))
        object.__setattr__(
            self,
            "attention_load",
            _clamp_non_negative_float(self.attention_load, field_name="attention_load"),
        )
        object.__setattr__(
            self,
            "confidence",
            _clamp_unit_float(self.confidence, field_name="confidence"),
        )
        cleaned_source = str(self.evidence_source or "").strip()
        object.__setattr__(
            self,
            "evidence_source",
            cleaned_source or EvidenceSource.USER_EXPLICIT.value,
        )
        raw_mem: MemorySnapshot | ScopedMemoryContext = self.memory_snapshot
        object.__setattr__(
            self,
            "memory_snapshot",
            _coerce_memory_snapshot(
                raw_mem,
                force_public=is_public,
                default_read_scope=self.channel_profile.memory_read_scope,
            ),
        )
        object.__setattr__(self, "sensor_signals", freeze_mapping(self.sensor_signals))

    @property
    def is_public_channel(self) -> bool:
        """当前感知帧是否处于公开只读渠道边界。"""
        return bool(
            self.scope.is_public_channel
            or self.channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
            or self.memory_snapshot.read_scope is MemoryReadScope.PUBLIC_READONLY
        )
