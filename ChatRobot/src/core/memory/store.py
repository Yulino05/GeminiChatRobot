"""统一记忆层门面 MemoryStore：聚合消息、档案、资产、主人记忆、时间线、兴趣、身份映射与运行态子仓库。"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from core.identifiers import ExternalMessageIdInput, SessionId, UserId
from core.memory.asset_store import AssetRepository
from core.memory.database import SQLiteDatabase
from core.memory.identity_store import IdentityLinkRepository
from core.memory.interest_store import InterestRepository
from core.memory.living_memory_store import LivingMemoryRepository
from core.memory.message_store import MessageRepository
from core.memory.models import (
    OwnerMemory,
    StoredMeme,
    StoredMessage,
    UserProfile,
    UserRelation,
)
from core.memory.owner_store import OwnerMemoryRepository
from core.memory.profile_store import ProfileRepository
from core.memory.runtime_state_store import RuntimeStateRepository
from core.memory.scheduler_state_store import SchedulerStateRepository
from core.memory.timeline_store import TimelineRepository
from core.memory.token_budget_store import TokenBudgetRepository


class MemoryStore:
    """记忆存储总控门面。

    既可通过领域子仓库（`.messages` / `.profiles` / `.assets` / `.owners`）按职责调用，
    也完整保留原有顶层方法签名，实现无痛解耦与平滑调用。
    """

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db = SQLiteDatabase(self.db_path)
        self.messages = MessageRepository(self.db)
        self.profiles = ProfileRepository(self.db)
        self.assets = AssetRepository(self.db)
        self.timeline = TimelineRepository(self.db)
        self.interests = InterestRepository(self.db)
        self.identity_links = IdentityLinkRepository(self.db)
        self.runtime_state = RuntimeStateRepository(self.db)
        self.scheduler_state = SchedulerStateRepository(self.db)
        self.living = LivingMemoryRepository(self.db, scheduler_state=self.scheduler_state)
        self.owners = OwnerMemoryRepository(self.db, living=self.living)
        self.token_budget = TokenBudgetRepository(self.db)

    def close(self) -> None:
        self.db.close()

    # === 1. 消息流水、总结与成长水位线（委托 MessageRepository） ===
    def save_message(
        self,
        *,
        session_id: SessionId | int | None = None,
        group_id: SessionId | int | None = None,
        user_id: UserId | int,
        nickname: str,
        role: str,
        content: str,
        message_id: ExternalMessageIdInput = None,
        image_urls: list[str] | None = None,
        image_caption: str = "",
        created_at: int | None = None,
    ) -> int:
        return self.messages.save_message(
            session_id=session_id,
            group_id=group_id,
            user_id=user_id,
            nickname=nickname,
            role=role,
            content=content,
            message_id=message_id,
            image_urls=image_urls,
            image_caption=image_caption,
            created_at=created_at,
        )

    def update_image_caption(self, row_id: int, caption: str) -> None:
        self.messages.update_image_caption(row_id, caption)

    def get_recent_messages(
        self,
        session_id: SessionId | int,
        limit: int = 25,
        max_age_seconds: int | None = None,
    ) -> list[StoredMessage]:
        return self.messages.get_recent_messages(
            session_id, limit=limit, max_age_seconds=max_age_seconds
        )

    def get_messages_after_id(
        self,
        session_id: SessionId | int,
        after_id: int,
        limit: int = 120,
    ) -> list[StoredMessage]:
        return self.messages.get_messages_after_id(session_id, after_id=after_id, limit=limit)

    def count_user_messages_after(
        self,
        session_id: SessionId | int,
        after_id: int,
        *,
        exclude_empty_media: bool = False,
    ) -> int:
        return self.messages.count_user_messages_after(
            session_id,
            after_id,
            exclude_empty_media=exclude_empty_media,
        )

    def get_last_growth_msg_id(self, session_id: SessionId | int) -> int:
        return self.messages.get_last_growth_msg_id(session_id)

    def set_last_growth_msg_id(self, session_id: SessionId | int, msg_row_id: int) -> None:
        self.messages.set_last_growth_msg_id(session_id, msg_row_id)

    def get_messages_since(
        self,
        session_id: SessionId | int,
        since_ts: int,
        limit: int = 300,
    ) -> list[StoredMessage]:
        return self.messages.get_messages_since(session_id, since_ts=since_ts, limit=limit)

    def get_message_by_platform_id(
        self,
        session_id: SessionId | int,
        message_id: ExternalMessageIdInput,
    ) -> StoredMessage | None:
        return self.messages.get_message_by_platform_id(session_id, message_id)

    def save_summary(
        self,
        session_id: SessionId | int | None = None,
        start_time: int = 0,
        end_time: int = 0,
        summary_text: str = "",
        *,
        group_id: SessionId | int | None = None,
        covered_start_id: int | None = None,
        covered_end_id: int | None = None,
    ) -> int:
        return self.messages.save_summary(
            session_id,
            start_time,
            end_time,
            summary_text,
            group_id=group_id,
            covered_start_id=covered_start_id,
            covered_end_id=covered_end_id,
        )

    def clear_session_messages(self, session_id: SessionId | int) -> int:
        return self.messages.clear_session_messages(session_id)

    def count_session_messages(self, session_id: SessionId | int) -> int:
        return self.messages.count_session_messages(session_id)

    def get_recent_group_messages_since(
        self,
        since_ts: int,
        limit: int = 80,
    ) -> list[StoredMessage]:
        return self.messages.get_recent_group_messages_since(since_ts=since_ts, limit=limit)

    def get_recent_group_summaries_since(
        self,
        since_ts: int,
        limit: int = 10,
    ) -> list[str]:
        return self.messages.get_recent_group_summaries_since(since_ts=since_ts, limit=limit)

    # === 2. 成员档案、关系与昵称查找（委托 ProfileRepository） ===
    def upsert_user_profile(
        self,
        session_id: SessionId | int | None = None,
        user_id: UserId | int = "",
        nickname: str = "",
        memo: str | None = None,
        traits: str | None = None,
        *,
        group_id: SessionId | int | None = None,
    ) -> None:
        self.profiles.upsert_user_profile(
            session_id=session_id,
            group_id=group_id,
            user_id=user_id,
            nickname=nickname,
            memo=memo,
            traits=traits,
        )

    def update_user_traits(
        self,
        session_id: SessionId | int | None = None,
        user_id: UserId | int = "",
        traits: str = "",
        nickname: str | None = None,
        *,
        group_id: SessionId | int | None = None,
    ) -> None:
        self.profiles.update_user_traits(
            session_id=session_id,
            group_id=group_id,
            user_id=user_id,
            traits=traits,
            nickname=nickname,
        )

    def get_session_profiles(
        self, session_id: SessionId | int, limit: int = 20
    ) -> list[UserProfile]:
        return self.profiles.get_session_profiles(session_id, limit=limit)

    def get_profiles_for_users(
        self,
        session_id: SessionId | int,
        user_ids: Sequence[UserId | int],
    ) -> list[UserProfile]:
        return self.profiles.get_profiles_for_users(session_id, user_ids)

    def get_user_profile(
        self,
        session_id: SessionId | int,
        user_id: UserId | int,
    ) -> UserProfile | None:
        return self.profiles.get_user_profile(session_id, user_id)

    def delete_user_profile_memo(
        self,
        session_id: SessionId | int,
        user_id: UserId | int,
    ) -> bool:
        return self.profiles.delete_user_profile_memo(session_id, user_id)

    def upsert_relation(
        self,
        session_id: SessionId | int,
        user_1: UserId | int,
        user_2: UserId | int,
        relation: str,
    ) -> None:
        self.profiles.upsert_relation(session_id, user_1, user_2, relation)

    def delete_relation(
        self,
        session_id: SessionId | int,
        user_1: UserId | int,
        user_2: UserId | int,
    ) -> bool:
        return self.profiles.delete_relation(session_id, user_1, user_2)

    def get_session_relations(
        self, session_id: SessionId | int, limit: int = 20
    ) -> list[UserRelation]:
        return self.profiles.get_session_relations(session_id, limit=limit)

    def get_relations_for_users(
        self,
        session_id: SessionId | int,
        user_ids: Sequence[UserId | int],
        limit: int = 12,
    ) -> list[UserRelation]:
        return self.profiles.get_relations_for_users(session_id, user_ids, limit=limit)

    def get_known_nicknames(
        self,
        session_id: SessionId | int,
        user_ids: Sequence[UserId | int],
    ) -> dict[UserId, str]:
        return self.profiles.get_known_nicknames(session_id, user_ids)

    def find_user_id_by_nickname(
        self,
        session_id: SessionId | int,
        name_query: str,
    ) -> UserId | None:
        return self.profiles.find_user_id_by_nickname(session_id, name_query)

    # === 3. 识图哈希缓存与会话专属热梗（委托 AssetRepository） ===
    def get_image_caption_cache(self, sha256: str) -> str | None:
        return self.assets.get_image_caption_cache(sha256)

    def save_image_caption_cache(self, sha256: str, caption: str) -> None:
        self.assets.save_image_caption_cache(sha256, caption)

    def count_image_cache(self) -> int:
        return self.assets.count_image_cache()

    def upsert_meme(
        self,
        session_id: SessionId | int,
        keyword: str,
        meaning: str,
        auto_trigger: bool = False,
    ) -> None:
        self.assets.upsert_meme(session_id, keyword, meaning, auto_trigger=auto_trigger)

    def delete_meme(self, session_id: SessionId | int, keyword: str) -> bool:
        return self.assets.delete_meme(session_id, keyword)

    def get_session_memes(self, session_id: SessionId | int, limit: int = 100) -> list[StoredMeme]:
        return self.assets.get_session_memes(session_id, limit=limit)

    # === 4. 主人全局深层记忆（委托 OwnerMemoryRepository） ===
    def get_last_owner_mem_msg_id(self, session_id: SessionId | int) -> int:
        return self.owners.get_last_owner_mem_msg_id(session_id)

    def set_last_owner_mem_msg_id(self, session_id: SessionId | int, msg_row_id: int) -> None:
        self.owners.set_last_owner_mem_msg_id(session_id, msg_row_id)

    def upsert_owner_memory(
        self,
        *,
        owner_id: UserId | int,
        category: str,
        content: str,
        share_in_group: bool = True,
        event_mmdd: str = "",
        expires_at: int | None = None,
    ) -> int:
        return self.owners.upsert_owner_memory(
            owner_id=owner_id,
            category=category,
            content=content,
            share_in_group=share_in_group,
            event_mmdd=event_mmdd,
            expires_at=expires_at,
        )

    def get_owner_memories(
        self,
        owner_ids: Sequence[UserId | int],
        *,
        for_group: bool = False,
        limit: int = 15,
        now_ts: int | None = None,
    ) -> list[OwnerMemory]:
        return self.owners.get_owner_memories(
            owner_ids, for_group=for_group, limit=limit, now_ts=now_ts
        )

    def delete_owner_memory(
        self,
        owner_ids: Sequence[UserId | int],
        id_or_keyword: str,
        *,
        deleted_by: str = "owner_delete",
        reason: str = "owner_deleted",
        now_ts: int | None = None,
    ) -> int:
        return self.owners.delete_owner_memory(
            owner_ids,
            id_or_keyword,
            deleted_by=deleted_by,
            reason=reason,
            now_ts=now_ts,
        )

    def revoke_timeline_event(
        self,
        event_id: int,
        *,
        deleted_by: str = "manual_revoke",
        reason: str = "revoked",
        now_ts: int | None = None,
    ) -> bool:
        return self.timeline.revoke_timeline_event(
            event_id,
            deleted_by=deleted_by,
            reason=reason,
            now_ts=now_ts,
        )

    def count_owner_memories(
        self,
        owner_ids: Sequence[UserId | int],
        now_ts: int | None = None,
    ) -> int:
        return self.owners.count_owner_memories(owner_ids, now_ts=now_ts)
