"""记忆层数据模型、字段长度常数与会话/用户 ID 兼容规整辅助函数。"""

from __future__ import annotations

from dataclasses import dataclass

from core.identifiers import (
    ExternalMessageId,
    SessionId,
    UserId,
    normalize_session_id,
    normalize_user_id,
)

# === 数据库字段长度上限常数 ===
# 用户备注的最大存储字符数
MAX_PROFILE_MEMO_CHARS: int = 120
# 用户性格/喜好标签的最大存储字符数
MAX_PROFILE_TRAITS_CHARS: int = 80
# 单条群友关系描述的最大存储字符数
MAX_RELATION_CHARS: int = 40
# 本会话热梗关键词的最大存储字符数
MAX_MEME_KEYWORD_CHARS: int = 40
# 本会话热梗含义说明的最大存储字符数
MAX_MEME_MEANING_CHARS: int = 160
# 主人深层记忆分类标签的最大存储字符数
MAX_OWNER_MEM_CATEGORY_CHARS: int = 12
# 主人深层记忆正文的最大存储字符数
MAX_OWNER_MEM_CONTENT_CHARS: int = 160
# 主人纪念日月日字段（MM-DD）的固定最大长度
MAX_OWNER_MEM_MMDD_CHARS: int = 5
# 自我时间线第一人称摘要的最大存储字符数
MAX_TIMELINE_SUMMARY_CHARS: int = 240
# 自我时间线情绪标签与来源字段的最大存储字符数
MAX_TIMELINE_TAG_CHARS: int = 32
# 兴趣主题名的最大存储字符数
MAX_INTEREST_TOPIC_CHARS: int = 40
# 兴趣来源缘由的最大存储字符数（不含隐私原话）
MAX_INTEREST_ORIGIN_NOTE_CHARS: int = 120
# 兴趣第一人称看法最大存储字符数
MAX_INTEREST_STANCE_NOTE_CHARS: int = 30


def resolve_session_key(
    session_id: SessionId | int | None = None,
    group_id: SessionId | int | None = None,
) -> SessionId:
    """统一规整会话键（同时兼容新参数名 `session_id` 与旧参数名 `group_id`）。"""
    raw = session_id if session_id is not None else group_id
    if raw is None:
        raise ValueError("必须提供 session_id（或兼容参数 group_id）")
    return normalize_session_id(raw)


def resolve_user_key(user_id: UserId | int) -> UserId:
    """统一规整带平台命名空间的用户键（如 `qq:user:20001`）。"""
    return normalize_user_id(user_id)


@dataclass
class StoredMessage:
    id: int
    session_id: SessionId
    message_id: ExternalMessageId | None
    user_id: UserId
    nickname: str
    role: str
    content: str
    image_urls: list[str]
    image_caption: str
    created_at: int

    @property
    def group_id(self) -> SessionId:
        """向下兼容旧字段别名。"""
        return self.session_id


@dataclass
class UserProfile:
    session_id: SessionId
    user_id: UserId
    nickname: str
    memo: str
    updated_at: int
    traits: str = ""

    @property
    def group_id(self) -> SessionId:
        return self.session_id


@dataclass
class UserRelation:
    session_id: SessionId
    user_a: UserId
    user_b: UserId
    nick_a: str
    nick_b: str
    relation: str
    updated_at: int

    @property
    def group_id(self) -> SessionId:
        return self.session_id


@dataclass
class StoredMeme:
    session_id: SessionId
    keyword: str
    meaning: str
    auto_trigger: bool
    updated_at: int

    @property
    def group_id(self) -> SessionId:
        return self.session_id


@dataclass
class OwnerMemory:
    id: int
    owner_id: UserId
    category: str
    content: str
    share_in_group: bool
    event_mmdd: str
    expires_at: int | None
    created_at: int
    updated_at: int


@dataclass
class TimelineEvent:
    id: int
    timestamp: int
    sanitized_source_platform: str
    event_type: str
    first_person_summary: str
    source_ref_id: str
    mood_tag: str
    shared_at: int = 0
    created_at: int = 0


@dataclass
class InterestItem:
    topic: str
    score: float
    origin_type: str
    origin_note: str
    stance_note: str
    last_mentioned_ts: int
    updated_at: int


@dataclass(frozen=True)
class IdentityLink:
    """跨平台身份映射记录。撤销记录保留在表内以支持审计。"""

    link_id: int
    identity_id: str
    platform: str
    user_id: UserId
    verified: bool
    source: str
    created_at: int
    updated_at: int
    revoked_at: int | None
