"""模块化 SQLite 记忆层包：统一导出 MemoryStore 门面、各领域子仓库及数据模型。"""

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
from core.memory.migrations import (
    LATEST_SCHEMA_VERSION,
    MIGRATION_STEPS,
    MigrationStep,
    apply_migrations,
    backup_database,
    get_schema_version,
    restore_database_backup,
    validate_migration_steps,
)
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
from core.memory.runtime_state_store import (
    MAX_TRIP_REASON_CHARS,
    RISK_GLOBAL_FEED_NAME,
    OutboundClaimResult,
    OutboundIntent,
    OutboundIntentStatus,
    RuntimeStateRepository,
    ScopeRuntimeState,
    make_risk_global_session_id,
)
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
    "MAX_TRIP_REASON_CHARS",
    "MIGRATION_STEPS",
    "MemoryStore",
    "MessageRepository",
    "MigrationStep",
    "OutboundClaimResult",
    "OutboundIntent",
    "OutboundIntentStatus",
    "OwnerMemory",
    "OwnerMemoryRepository",
    "ProfileRepository",
    "RISK_GLOBAL_FEED_NAME",
    "RuntimeStateRepository",
    "SQLiteDatabase",
    "ScopeRuntimeState",
    "StoredMeme",
    "StoredMessage",
    "TimelineEvent",
    "TimelineRepository",
    "UserProfile",
    "UserRelation",
    "apply_migrations",
    "backup_database",
    "get_schema_version",
    "make_risk_global_session_id",
    "restore_database_backup",
    "validate_migration_steps",
]
