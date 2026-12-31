"""按需只读召回工具。

本模块只负责把现有 SQLite/RAG 查询包装成 Function Calling 工具，不写入任何业务状态。
所有查询都从 ``ActionContext.session_id`` 取得会话边界，主人记忆额外经过隐私门控。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from actions.base import ActionContext, ActionTool
from core.identifiers import UserId, extract_platform, normalize_user_id
from core.knowledge import KnowledgeBase, KnowledgeMaintainer
from core.llm_providers.protocol import ToolDefinition
from core.memory import (
    MemoryStore,
    StoredMessage,
    TimelineRepository,
    UserProfile,
    UserRelation,
    compute_content_hash,
)
from core.protocol import (
    AdapterCapabilities,
    ChannelProfile,
    MemoryReadScope,
    SessionScope,
    derive_channel_profile,
)
from platform_constants import BILI_PLATFORM_NAME

logger = logging.getLogger(__name__)

_PUBLIC_PLATFORMS: frozenset[str] = frozenset({BILI_PLATFORM_NAME, "public"})

RECALL_MEMBER_TOOL_NAME = "recall_member"
SEARCH_MEMORY_TOOL_NAME = "search_memory"
SEARCH_KNOWLEDGE_TOOL_NAME = "search_knowledge"
MEMORY_RECALL_TOOL_NAMES = frozenset(
    {RECALL_MEMBER_TOOL_NAME, SEARCH_MEMORY_TOOL_NAME, SEARCH_KNOWLEDGE_TOOL_NAME}
)
# 群内允许按需召回的自我时间线类型。日记、反思、饥饿提醒等内部事件不在此列。
_PUBLIC_SELF_EVENT_TYPES = frozenset(
    {
        "watched_video",
        "interest",
        "interest_note",
        "knowledge_note",
        "chat_highlight",
        "proactive_share",
    }
)


def _schema_string(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


@dataclass(frozen=True)
class _RecallResult:
    """工具返回给 LLM 的小型稳定结构。"""

    ok: bool
    result: str = ""
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": self.ok}
        if self.result:
            payload["result"] = self.result
        if self.error:
            payload["error"] = self.error
        return payload


class MemoryRecallAction(ActionTool):
    """成员档案、会话记忆和本地知识库的零副作用按需检索。"""

    name = "memory_recall"

    def __init__(
        self,
        *,
        memory: MemoryStore,
        knowledge: KnowledgeBase | None = None,
        knowledge_maintainer: KnowledgeMaintainer | None = None,
        owner_user_ids: Iterable[UserId | int] = (),
        is_enabled: Callable[[], bool] | None = None,
        max_results: int = 8,
    ) -> None:
        self.memory = memory
        self.knowledge = knowledge
        self.knowledge_maintainer = knowledge_maintainer
        self.owner_user_ids = {normalize_user_id(uid) for uid in owner_user_ids if str(uid).strip()}
        self._is_enabled = is_enabled
        self.max_results = max(1, min(20, int(max_results)))

    def _enabled(self) -> bool:
        return True if self._is_enabled is None else bool(self._is_enabled())

    def get_ai_tool_declarations(self) -> list[ToolDefinition]:
        if not self._enabled():
            return []
        return [
            ToolDefinition(
                name=RECALL_MEMBER_TOOL_NAME,
                description=(
                    "查询本群某位成员的性格特征、长期备注及与其他群友的关系。"
                    "仅当需要确认对方背景或人际关系时调用，日常闲聊无需调用。"
                ),
                parameters={
                    "type": "object",
                    "properties": {"nickname": _schema_string("群友昵称或关键词")},
                    "required": ["nickname"],
                },
            ),
            ToolDefinition(
                name=SEARCH_MEMORY_TOOL_NAME,
                description=(
                    "按关键词检索本群历史记忆、近期视频/笔记或主人相关记忆。"
                    "自动遵守群聊隐私隔离，绝不返回不该公开的私密条目。日常闲聊与接梗无需调用。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": _schema_string("检索关键词"),
                        "scope": {
                            "type": "string",
                            "enum": ["group", "owner", "self"],
                            "description": "检索范围：group=本群记忆，owner=主人公开记忆，self=暮暮自己的笔记/视频记录",
                        },
                    },
                    "required": ["query"],
                },
            ),
            ToolDefinition(
                name=SEARCH_KNOWLEDGE_TOOL_NAME,
                description=(
                    "检索本地攻略知识库或暮暮自身的知识笔记。"
                    "仅当群友询问具体攻略、机制或更新内容时调用。"
                ),
                parameters={
                    "type": "object",
                    "properties": {"query": _schema_string("问题或攻略关键词")},
                    "required": ["query"],
                },
            ),
        ]

    def supports_ai_tool(self, func_name: str) -> bool:
        return func_name in MEMORY_RECALL_TOOL_NAMES

    @staticmethod
    def _is_public_context(ctx: ActionContext) -> bool:
        """复用 ChannelProfile 与 PrivacyMembrane 口径执行公域 fail-closed 判定。"""
        explicit_public = bool(getattr(ctx, "is_public_channel", False))
        if getattr(ctx, "memory_read_scope", None) is MemoryReadScope.PUBLIC_READONLY:
            return True
        profile_attr = getattr(ctx, "channel_profile", None)
        if isinstance(profile_attr, ChannelProfile) and (
            profile_attr.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
        ):
            return True

        platform = (ctx.platform or extract_platform(ctx.session_id, default="")).strip().lower()
        if (
            platform in _PUBLIC_PLATFORMS
            or extract_platform(ctx.session_id, default="") in _PUBLIC_PLATFORMS
        ):
            return True

        scope = SessionScope(
            platform=platform or "qq",
            session_id=ctx.session_id,
            target_id=ctx.target_id,
            is_private=ctx.is_private,
            is_public_channel=explicit_public,
        )
        try:
            profile = derive_channel_profile(
                AdapterCapabilities(is_public_channel=explicit_public),
                scope,
            )
        except ValueError:
            return True
        return profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY

    @staticmethod
    def _contains_query(message: StoredMessage, query: str) -> bool:
        text = " ".join((message.nickname, message.content, message.image_caption))
        return MemoryRecallAction._match_score(query, text) > (0, 0)

    @staticmethod
    def _match_score(query: str, text: str) -> tuple[int, int]:
        punctuation = "，,、。！？!?；;：:（）()[]【】{}<>《》\"'`"
        terms = [part.casefold().strip(punctuation) for part in query.split() if part.strip()]
        terms = [term for term in terms if term]
        haystack = (text or "").casefold()
        if not terms:
            return (0, 0)
        hits = sum(1 for term in terms if term in haystack)
        return (2, hits) if hits == len(terms) else (1, hits)

    @staticmethod
    def _rank_matches(
        matches: list[tuple[tuple[int, int], Any]],
    ) -> list[tuple[tuple[int, int], Any]]:
        """优先返回全词命中，完全没有全词命中时才用部分命中兜底。"""
        if not matches:
            return []
        full_matches = [item for item in matches if item[0][0] == 2]
        ranked = full_matches or matches
        return sorted(ranked, key=lambda item: item[0], reverse=True)

    @staticmethod
    def _profile_text(profile: UserProfile) -> str:
        fields: list[str] = []
        if profile.traits:
            fields.append(f"性格/喜好：{profile.traits}")
        if profile.memo:
            fields.append(f"备注：{profile.memo}")
        return f"{profile.nickname}（{profile.user_id}）：" + ("；".join(fields) or "暂无备注")

    @staticmethod
    def _relation_text(relations: Iterable[UserRelation]) -> list[str]:
        return [f"{rel.nick_a} ↔ {rel.nick_b}：{rel.relation}" for rel in relations if rel.relation]

    def _recall_member(self, ctx: ActionContext, args: dict[str, Any]) -> _RecallResult:
        nickname = str(args.get("nickname") or "").strip()
        if not nickname:
            return _RecallResult(False, error="缺少 nickname")
        uid = self.memory.find_user_id_by_nickname(ctx.session_id, nickname)
        profile: UserProfile | None = (
            self.memory.get_user_profile(ctx.session_id, uid) if uid else None
        )
        if profile is None:
            for candidate in self.memory.get_session_profiles(ctx.session_id, limit=200):
                haystack = f"{candidate.nickname} {candidate.memo} {candidate.traits}".casefold()
                if nickname.casefold() in haystack:
                    profile = candidate
                    uid = candidate.user_id
                    break
        if profile is None or not uid:
            return _RecallResult(True, result="本群没有找到匹配的成员档案。")
        relations = self.memory.get_relations_for_users(
            ctx.session_id, [uid], limit=self.max_results
        )
        lines = [self._profile_text(profile)]
        lines.extend(self._relation_text(relations))
        return _RecallResult(True, result="\n".join(lines))

    def _owner_allowed(self, ctx: ActionContext) -> bool:
        return ctx.is_private and normalize_user_id(ctx.user_id) in self.owner_user_ids

    def _search_group_messages(self, ctx: ActionContext, query: str) -> list[str]:
        matches = [
            (
                self._match_score(query, " ".join((msg.nickname, msg.content, msg.image_caption))),
                msg,
            )
            for msg in self.memory.get_recent_messages(ctx.session_id, limit=240)
            if self._contains_query(msg, query)
        ]
        matches = self._rank_matches(matches)
        return [
            f"[{msg.created_at}] {msg.nickname}: {self._format_message_content(msg)}"
            for _, msg in matches[: self.max_results]
        ]

    @staticmethod
    def _format_message_content(message: StoredMessage) -> str:
        content = (message.content or "").strip()
        caption = (message.image_caption or "").strip()
        if caption:
            if not content or content == "[非文本消息]":
                return f"[图片: {caption}]"
            return f"{content} [图片: {caption}]"
        return content or "[非文本消息]"

    def _search_owner_memory(self, ctx: ActionContext, query: str) -> list[str]:
        # 群聊只能看到 share_in_group=1，主人私聊才允许读取所有主人深层记忆。
        if (
            (ctx.platform or "").casefold() != "qq"
            or not ctx.session_id.startswith("qq:")
            or ctx.session_id.startswith("bilibili:")
        ):
            return []
        if ctx.is_private and not self._owner_allowed(ctx):
            return []
        memories = self.memory.get_owner_memories(
            list(self.owner_user_ids),
            for_group=not ctx.is_private,
            limit=max(200, self.max_results),
        )
        matches = [
            (self._match_score(query, f"{mem.category} {mem.content} {mem.event_mmdd}"), mem)
            for mem in memories
            if ctx.is_private or "[仅私聊]" not in mem.content
            if self._match_score(query, f"{mem.category} {mem.content} {mem.event_mmdd}") > (0, 0)
        ]
        matches = self._rank_matches(matches)
        return [f"[{mem.category}] {mem.content}" for _, mem in matches[: self.max_results]]

    def _is_timeline_event_tombstoned(self, event: Any) -> bool:
        if isinstance(getattr(self.memory, "timeline", None), TimelineRepository):
            return False
        living = getattr(self.memory, "living", None)
        is_tombstoned = getattr(living, "is_tombstoned", None)
        if not callable(is_tombstoned):
            return False
        summary = str(getattr(event, "first_person_summary", "") or "").strip()
        c_hash = compute_content_hash(summary) if summary else None
        return bool(
            is_tombstoned(
                target_table="self_timeline",
                target_id=str(getattr(event, "id", "")),
                content_hash=c_hash,
            )
        )

    def _is_knowledge_note_tombstoned(self, note: Any) -> bool:
        living = getattr(self.memory, "living", None)
        checker = getattr(living, "is_knowledge_note_tombstoned", None)
        if not callable(checker):
            return False
        note_id = str(getattr(note, "id", "") or "").strip()
        note_content = str(getattr(note, "content", "") or "")
        note_title = str(getattr(note, "title", "") or "")
        return bool(checker(note_id, note_content, title=note_title))

    def _search_maintainer_notes(self, query: str, *, limit: int) -> list[Any]:
        if self.knowledge_maintainer is None:
            return []
        if isinstance(self.knowledge_maintainer, KnowledgeMaintainer):
            return self.knowledge_maintainer.search(
                query,
                limit=limit,
                include_deprecated=False,
                is_blocked=self._is_knowledge_note_tombstoned,
            )
        raw_notes = self.knowledge_maintainer.search(
            query,
            limit=limit,
            include_deprecated=False,
        )
        return [note for note in raw_notes if not self._is_knowledge_note_tombstoned(note)]

    def _search_self(self, ctx: ActionContext, query: str) -> list[str]:
        lines: list[tuple[tuple[int, int], str]] = []
        for event in self.memory.timeline.get_recent_events(limit=120):
            if self._is_timeline_event_tombstoned(event):
                continue
            if not self._owner_allowed(ctx) and event.event_type not in _PUBLIC_SELF_EVENT_TYPES:
                continue
            text = f"{event.event_type} {event.first_person_summary} {event.source_ref_id}"
            score = self._match_score(query, text)
            if score > (0, 0):
                lines.append((score, f"[{event.event_type}] {event.first_person_summary}"))
        for note in self._search_maintainer_notes(query, limit=self.max_results):
            score = self._match_score(query, f"{note.title} {note.content}")
            if score > (0, 0):
                lines.append((score, f"[{note.title}] {note.content}"))
        ranked = self._rank_matches(lines)
        return [line for _, line in ranked[: self.max_results]]

    def _search_memory(self, ctx: ActionContext, args: dict[str, Any]) -> _RecallResult:
        query = str(args.get("query") or "").strip()
        scope = str(args.get("scope") or "group").strip().lower() or "group"
        if not query:
            return _RecallResult(False, error="缺少 query")
        if scope not in {"group", "owner", "self"}:
            scope = "group"
        if scope == "group":
            lines = self._search_group_messages(ctx, query)
        elif scope == "owner":
            lines = self._search_owner_memory(ctx, query)
        else:
            lines = self._search_self(ctx, query)
        if not lines:
            return _RecallResult(True, result="没有找到符合隐私范围的相关记忆。")
        return _RecallResult(True, result="\n".join(lines))

    async def _search_knowledge(self, args: dict[str, Any]) -> _RecallResult:
        query = str(args.get("query") or "").strip()
        if not query:
            return _RecallResult(False, error="缺少 query")
        lines: list[str] = []
        try:
            if self.knowledge is not None:
                chunks = await self.knowledge.search(query, top_k=4, min_score=0.45)
                formatted = self.knowledge.format_chunks_for_prompt(chunks)
                if formatted:
                    lines.append(formatted)
            for note in self._search_maintainer_notes(query, limit=3):
                lines.append(f"[{note.title}] {note.content}")
        except Exception as exc:
            logger.warning("按需知识检索失败，静默降级: %s", exc)
            return _RecallResult(False, error="知识库检索失败")
        if not lines:
            return _RecallResult(True, result="本地知识库没有找到相关内容。")
        return _RecallResult(True, result="\n\n".join(lines))

    async def execute_ai_tool(
        self,
        func_name: str,
        args: dict[str, Any],
        ctx: ActionContext,
        *,
        fallback_text: str = "",
    ) -> dict[str, Any]:
        if not self._enabled():
            return _RecallResult(False, error="按需记忆工具未启用").as_dict()
        if self._is_public_context(ctx):
            logger.debug(
                "公域上下文拒绝调用按需记忆/知识工具 (tool=%s, session=%s)",
                func_name,
                ctx.session_id,
            )
            blocked_msg = "公开渠道禁止调用私域记忆与知识检索工具。"
            return _RecallResult(False, result=blocked_msg, error=blocked_msg).as_dict()
        if func_name == RECALL_MEMBER_TOOL_NAME:
            return self._recall_member(ctx, args).as_dict()
        if func_name == SEARCH_MEMORY_TOOL_NAME:
            return self._search_memory(ctx, args).as_dict()
        if func_name == SEARCH_KNOWLEDGE_TOOL_NAME:
            try:
                return (await asyncio.wait_for(self._search_knowledge(args), timeout=8.0)).as_dict()
            except TimeoutError:
                return _RecallResult(False, error="知识库检索超时").as_dict()
            except Exception as exc:
                logger.warning("按需知识检索工具异常，静默降级: %s", exc)
                return _RecallResult(False, error="知识库检索失败").as_dict()
        return _RecallResult(False, error=f"不支持的函数：{func_name}").as_dict()


__all__ = [
    "MEMORY_RECALL_TOOL_NAMES",
    "RECALL_MEMBER_TOOL_NAME",
    "SEARCH_KNOWLEDGE_TOOL_NAME",
    "SEARCH_MEMORY_TOOL_NAME",
    "MemoryRecallAction",
]
