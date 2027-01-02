"""模块化 SQLite 记忆层包：统一导出 MemoryStore 门面、各领域子仓库及数据模型。"""

from core.memory.approval_service import ApprovalOutcome, MemoryApprovalService
from core.memory.asset_store import AssetRepository
from core.memory.database import BaseRepository, SQLiteDatabase
from core.memory.identity_store import (
    IdentityLinkConflictError,
    IdentityLinkError,
    IdentityLinkNotFoundError,
    IdentityLinkRepository,
)
from core.memory.interest_store import InterestRepository
from core.memory.living_memory_store import (
    DeepMemory,
    LivingMemoryRepository,
    MemoryCandidate,
    MemoryTombstone,
    ProspectiveNote,
    RelationState,
    compute_content_hash,
)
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
from core.memory.privacy_membrane import (
    MAX_INJECTED_DEEP_MEMORIES,
    MAX_INJECTED_PROSPECTIVE_NOTES,
    PrivacyMembrane,
    ScopedMemoryContext,
    render_living_memory_tail,
)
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
from core.memory.scheduler_state_store import (
    ALLOWED_STATE_KEY_PREFIXES,
    MAX_PAYLOAD_JSON_BYTES,
    MAX_STATE_KEY_CHARS,
    SchedulerStateRecord,
    SchedulerStateRepository,
)
from core.memory.store import MemoryStore
from core.memory.timeline_store import TimelineRepository
from core.memory.token_budget_store import (
    MAX_CLAIM_ID_CHARS,
    MAX_TASK_TYPE_CHARS,
    DailyTokenUsage,
    TokenBudgetClaim,
    TokenBudgetClaimStatus,
    TokenBudgetPriority,
    TokenBudgetRepository,
    TokenBudgetReserveResult,
)

__all__ = [
    "ALLOWED_STATE_KEY_PREFIXES",
    "ApprovalOutcome",
    "AssetRepository",
    "BaseRepository",
    "DailyTokenUsage",
    "DeepMemory",
    "InterestItem",
    "InterestRepository",
    "IdentityLink",
    "IdentityLinkConflictError",
    "IdentityLinkError",
    "IdentityLinkNotFoundError",
    "IdentityLinkRepository",
    "LATEST_SCHEMA_VERSION",
    "LivingMemoryRepository",
    "MAX_CLAIM_ID_CHARS",
    "MAX_INJECTED_DEEP_MEMORIES",
    "MAX_INJECTED_PROSPECTIVE_NOTES",
    "MAX_PAYLOAD_JSON_BYTES",
    "MAX_STATE_KEY_CHARS",
    "MAX_TASK_TYPE_CHARS",
    "MAX_TRIP_REASON_CHARS",
    "MIGRATION_STEPS",
    "MemoryApprovalService",
    "MemoryCandidate",
    "MemoryStore",
    "MemoryTombstone",
    "MessageRepository",
    "MigrationStep",
    "OutboundClaimResult",
    "OutboundIntent",
    "OutboundIntentStatus",
    "OwnerMemory",
    "OwnerMemoryRepository",
    "PrivacyMembrane",
    "ProfileRepository",
    "ProspectiveNote",
    "RISK_GLOBAL_FEED_NAME",
    "RelationState",
    "RuntimeStateRepository",
    "SQLiteDatabase",
    "SchedulerStateRecord",
    "SchedulerStateRepository",
    "ScopeRuntimeState",
    "ScopedMemoryContext",
    "StoredMeme",
    "StoredMessage",
    "TimelineEvent",
    "TimelineRepository",
    "TokenBudgetClaim",
    "TokenBudgetClaimStatus",
    "TokenBudgetPriority",
    "TokenBudgetRepository",
    "TokenBudgetReserveResult",
    "UserProfile",
    "UserRelation",
    "apply_migrations",
    "backup_database",
    "compute_content_hash",
    "get_schema_version",
    "make_risk_global_session_id",
    "render_living_memory_tail",
    "restore_database_backup",
    "validate_migration_steps",
]
