"""群友性格与关系自动成长后台服务（按持久化水位线增量提炼，严格按会话隔离）。"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from core.config import Settings
from core.identifiers import (
    SessionId,
    SessionKind,
    UserId,
    extract_platform,
    get_session_kind,
    is_private_session_id,
    normalize_session_id,
    normalize_user_id,
)
from core.llm import ModelGateway
from core.memory import MemoryStore
from platform_constants import BILI_PLATFORM_NAME

logger = logging.getLogger(__name__)

# === 群友性格与关系增量提炼阈值常数 ===
_MIN_MANUAL_GROWTH_MESSAGES: int = 3
_MIN_AUTO_GROWTH_MESSAGES: int = 8
_MIN_GROWTH_FETCH_LIMIT: int = 120
_MEDIA_ONLY_PLACEHOLDERS: frozenset[str] = frozenset(
    {"", "[图片/表情包]", "[大表情]", "[QQ小黄脸]", "（发了一张表情包）", "[非文本消息]"}
)


def _is_meaningful_message(msg: Any) -> bool:
    """过滤无识图描述的纯图片/表情包占位消息，避免稀释群友有效发言。"""
    if (getattr(msg, "image_caption", "") or "").strip():
        return True
    content = (getattr(msg, "content", "") or "").strip()
    return content not in _MEDIA_ONLY_PLACEHOLDERS


def _is_eligible_growth_session(session_id: SessionId) -> bool:
    """仅允许非公域 `SessionKind.GROUP` 进入群友档案与关系提炼（排除 dm/feed/thread 及历史公域 `bilibili:group:*`）。"""
    if not session_id:
        return False
    try:
        return (
            get_session_kind(session_id) is SessionKind.GROUP
            and extract_platform(session_id) != BILI_PLATFORM_NAME
        )
    except (TypeError, ValueError):
        return False


class ProfileGrowthService:
    def __init__(
        self,
        *,
        cfg: Settings,
        memory: MemoryStore,
        llm: ModelGateway,
        spawn_task: Callable[[Awaitable[Any]], Any],
    ) -> None:
        self.cfg = cfg
        self.memory = memory
        self.llm = llm
        self._spawn_task = spawn_task
        self._running_sessions: set[SessionId] = set()

    def maybe_schedule(self, session_id: SessionId | int) -> None:
        """检查非公域群聊新用户消息数是否达到成长阈值；达标则异步调度后台提炼。"""
        sid = normalize_session_id(session_id)
        if not _is_eligible_growth_session(sid):
            return
        if not self.cfg.auto_profile_growth or sid in self._running_sessions:
            return
        last_id = self.memory.get_last_growth_msg_id(sid)
        pending_user_msgs = self.memory.count_user_messages_after(
            sid,
            last_id,
            exclude_empty_media=True,
        )
        if pending_user_msgs >= self.cfg.profile_growth_interval:
            self._spawn_task(
                self.grow_session(
                    sid,
                    sample_limit=self.cfg.profile_growth_interval,
                )
            )

    async def grow_session(
        self,
        session_id: SessionId | int,
        *,
        sample_limit: int = 50,
        manual: bool = False,
    ) -> tuple[int, int, int]:
        """按持久化水位线提炼尚未处理过的新消息。

        Returns:
            (updated_profiles, updated_relations, processed_user_msg_count)
        """
        sid = normalize_session_id(session_id)
        if not _is_eligible_growth_session(sid) or sid in self._running_sessions:
            return 0, 0, 0
        self._running_sessions.add(sid)
        try:
            last_id = self.memory.get_last_growth_msg_id(sid)
            fetch_limit = max(sample_limit * 2, _MIN_GROWTH_FETCH_LIMIT)
            messages = self.memory.get_messages_after_id(
                sid,
                after_id=last_id,
                limit=fetch_limit,
            )
            meaningful_messages = [m for m in messages if _is_meaningful_message(m)]
            user_msgs = [m for m in meaningful_messages if m.role == "user"]
            min_needed = _MIN_MANUAL_GROWTH_MESSAGES if manual else _MIN_AUTO_GROWTH_MESSAGES
            if len(user_msgs) < min_needed:
                return 0, 0, len(user_msgs)

            platform = extract_platform(sid)
            participant_nicks: dict[UserId, str] = {}
            for m in user_msgs:
                participant_nicks[m.user_id] = m.nickname
            allowed_uids = set(participant_nicks.keys())

            existing_profiles = self.memory.get_profiles_for_users(sid, list(allowed_uids))
            existing_relations = self.memory.get_relations_for_users(sid, list(allowed_uids))

            extracted = await self.llm.extract_profiles_and_relations(
                messages=meaningful_messages,
                existing_profiles=existing_profiles,
                existing_relations=existing_relations,
                session_id=sid,
            )
            if extracted is None:
                logger.warning("群友性格与关系提炼失败，保留待处理消息水位线 (session=%s)", sid)
                return 0, 0, 0

            updated_profiles = 0
            for item in extracted.get("profiles", []):
                if not isinstance(item, dict):
                    continue
                raw_uid = item.get("user_id")
                traits = str(item.get("traits") or "").strip()
                if raw_uid is None or not str(raw_uid).strip() or not traits:
                    continue
                uid = normalize_user_id(str(raw_uid), default_platform=platform)
                if uid not in allowed_uids:
                    continue
                self.memory.update_user_traits(
                    session_id=sid,
                    user_id=uid,
                    traits=traits,
                    nickname=participant_nicks.get(uid),
                )
                updated_profiles += 1

            updated_relations = 0
            if not is_private_session_id(sid):
                for item in extracted.get("relations", []):
                    if not isinstance(item, dict):
                        continue
                    raw_a, raw_b = item.get("user_a"), item.get("user_b")
                    rel = str(item.get("relation") or "").strip()
                    if (
                        raw_a is None
                        or raw_b is None
                        or not str(raw_a).strip()
                        or not str(raw_b).strip()
                        or not rel
                    ):
                        continue
                    ua = normalize_user_id(str(raw_a), default_platform=platform)
                    ub = normalize_user_id(str(raw_b), default_platform=platform)
                    if ua == ub or ua not in allowed_uids or ub not in allowed_uids:
                        continue
                    self.memory.upsert_relation(sid, ua, ub, rel)
                    updated_relations += 1

            self.memory.set_last_growth_msg_id(sid, messages[-1].id)

            if updated_profiles or updated_relations:
                logger.info(
                    "[会话 %s] 自动成长完成（覆盖 %d 条新用户消息）：更新性格 %d 人，更新关系 %d 条",
                    sid,
                    len(user_msgs),
                    updated_profiles,
                    updated_relations,
                )
            return updated_profiles, updated_relations, len(user_msgs)
        finally:
            self._running_sessions.discard(sid)
