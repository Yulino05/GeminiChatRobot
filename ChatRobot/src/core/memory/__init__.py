"""模块化 SQLite 记忆层包：统一导出 MemoryStore 门面、4 个领域子仓库及数据模型。"""

from core.memory.asset_store import AssetRepository
from core.memory.database import BaseRepository, SQLiteDatabase
from core.memory.identity_store import (
    IdentityLinkConflictError,
    IdentityLinkError,
    IdentityLinkNotFoundError,
    IdentityLinkRepository,
)
from core.memory.interest_store import InterestRepository
from core.memory.message_store import MessageRepository
from core.memory.migrations import LATEST_SCHEMA_VERSION, apply_migrations, get_schema_version
from core.memory.models import (
    IdentityLink,
    InterestItem,
    OwnerMemory,
    StoredMeme,
    StoredMessage,
    TimelineEvent,
    UserProfile,
    UserRelation,
)
from core.memory.owner_store import OwnerMemoryRepository
from core.memory.profile_store import ProfileRepository
from core.memory.store import MemoryStore
from core.memory.timeline_store import TimelineRepository

__all__ = [
    "AssetRepository",
    "BaseRepository",
    "InterestItem",
    "InterestRepository",
    "IdentityLink",
    "IdentityLinkConflictError",
    "IdentityLinkError",
    "IdentityLinkNotFoundError",
    "IdentityLinkRepository",
    "LATEST_SCHEMA_VERSION",
    "MemoryStore",
    "MessageRepository",
    "OwnerMemory",
    "OwnerMemoryRepository",
    "ProfileRepository",
    "SQLiteDatabase",
    "StoredMeme",
    "StoredMessage",
    "TimelineEvent",
    "TimelineRepository",
    "UserProfile",
    "UserRelation",
    "apply_migrations",
    "get_schema_version",
]
