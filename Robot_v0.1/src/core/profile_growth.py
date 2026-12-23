"""群友性格与关系自动成长后台服务（按持久化水位线增量提炼，严格按群隔离）。"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from core.config import Settings
from core.llm import GeminiLLM
from core.memory import MemoryStore

logger = logging.getLogger(__name__)

# === 群友性格与关系增量提炼阈值常数 ===
# 手动执行 `/提炼档案` 所需的最少新增用户消息条数
_MIN_MANUAL_GROWTH_MESSAGES: int = 3
# 后台自动成长触发模型提炼所需的最少新增用户消息条数
_MIN_AUTO_GROWTH_MESSAGES: int = 8
# 单次成长任务从 SQLite 读取水位线之后新消息的最小拉取上限
_MIN_GROWTH_FETCH_LIMIT: int = 120


class ProfileGrowthService:
    def __init__(
        self,
        *,
        cfg: Settings,
        memory: MemoryStore,
        llm: GeminiLLM,
        spawn_task: Callable[[Awaitable[Any]], Any],
    ) -> None:
        self.cfg = cfg
        self.memory = memory
        self.llm = llm
        self._spawn_task = spawn_task
        self._running_sessions: set[int] = set()

    def maybe_schedule(self, session_id: int) -> None:
        """检查新用户消息数是否达到成长阈值；达标则异步调度后台提炼。"""
        if not self.cfg.auto_profile_growth or session_id in self._running_sessions:
            return
        last_id = self.memory.get_last_growth_msg_id(session_id)
        pending_user_msgs = self.memory.count_user_messages_after(session_id, last_id)
        if pending_user_msgs >= self.cfg.profile_growth_interval:
            self._spawn_task(
                self.grow_session(
                    session_id,
                    sample_limit=self.cfg.profile_growth_interval,
                )
            )

    async def grow_session(
        self,
        session_id: int,
        *,
        sample_limit: int = 50,
        manual: bool = False,
    ) -> tuple[int, int, int]:
        """按持久化水位线提炼尚未处理过的新消息。

        Returns:
            (updated_profiles, updated_relations, processed_user_msg_count)
        """
        if session_id in self._running_sessions:
            return 0, 0, 0
        self._running_sessions.add(session_id)
        try:
            last_id = self.memory.get_last_growth_msg_id(session_id)
            fetch_limit = max(sample_limit * 2, _MIN_GROWTH_FETCH_LIMIT)
            messages = self.memory.get_messages_after_id(
                session_id,
                after_id=last_id,
                limit=fetch_limit,
            )
            user_msgs = [m for m in messages if m.role == "user"]
            min_needed = _MIN_MANUAL_GROWTH_MESSAGES if manual else _MIN_AUTO_GROWTH_MESSAGES
            if len(user_msgs) < min_needed:
                return 0, 0, len(user_msgs)

            participant_nicks: dict[int, str] = {}
            for m in user_msgs:
                participant_nicks[m.user_id] = m.nickname
            allowed_uids = set(participant_nicks.keys())

            existing_profiles = self.memory.get_profiles_for_users(session_id, list(allowed_uids))
            existing_relations = self.memory.get_relations_for_users(session_id, list(allowed_uids))

            extracted = await self.llm.extract_profiles_and_relations(
                messages=messages,
                existing_profiles=existing_profiles,
                existing_relations=existing_relations,
            )

            updated_profiles = 0
            for item in extracted.get("profiles", []):
                if not isinstance(item, dict):
                    continue
                raw_uid = item.get("user_id")
                traits = str(item.get("traits") or "").strip()
                if raw_uid is None or not str(raw_uid).isdigit() or not traits:
                    continue
                uid = int(raw_uid)
                if uid not in allowed_uids:
                    continue
                self.memory.update_user_traits(
                    group_id=session_id,
                    user_id=uid,
                    traits=traits,
                    nickname=participant_nicks.get(uid),
                )
                updated_profiles += 1

            updated_relations = 0
            if session_id > 0:  # 关系仅针对群聊
                for item in extracted.get("relations", []):
                    if not isinstance(item, dict):
                        continue
                    raw_a, raw_b = item.get("user_a"), item.get("user_b")
                    rel = str(item.get("relation") or "").strip()
                    if (
                        raw_a is None
                        or raw_b is None
                        or not str(raw_a).isdigit()
                        or not str(raw_b).isdigit()
                        or not rel
                    ):
                        continue
                    ua, ub = int(raw_a), int(raw_b)
                    if ua == ub or ua not in allowed_uids or ub not in allowed_uids:
                        continue
                    self.memory.upsert_relation(session_id, ua, ub, rel)
                    updated_relations += 1

            self.memory.set_last_growth_msg_id(session_id, messages[-1].id)

            if updated_profiles or updated_relations:
                logger.info(
                    "[会话 %d] 自动成长完成（覆盖 %d 条新用户消息）：更新性格 %d 人，更新关系 %d 条",
                    session_id,
                    len(user_msgs),
                    updated_profiles,
                    updated_relations,
                )
            return updated_profiles, updated_relations, len(user_msgs)
        finally:
            self._running_sessions.discard(session_id)
