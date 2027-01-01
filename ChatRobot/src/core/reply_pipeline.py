"""连发聚合、上下文拼装、模型回复与多气泡派发管线（从 BotBrain 抽离的协作器）。"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import time
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from core.cognition import (
    CognitionSnapshot,
    EvidenceSource,
    ExecutionGuardResult,
    ExpressionPlan,
    ExpressionPlanner,
    FrozenGlobalStateSnapshot,
    FrozenStoredMessage,
    MemorySnapshot,
    PerceptionFrame,
    derive_somatic_cue,
    guard_expression_plan_for_execution,
)
from core.content_assets import extract_sticker_tag
from core.context_dedup import compute_normalized_dedup_hash, deduplicate_context
from core.identifiers import (
    ExternalMessageId,
    SessionId,
    UserId,
    normalize_external_message_id,
)
from core.knowledge.maintainer import KnowledgeMaintainer, KnowledgeNote
from core.media import PreparedImage, download_and_prepare_images
from core.memory import (
    MAX_INJECTED_DEEP_MEMORIES,
    DeepMemory,
    PrivacyMembrane,
    StoredMessage,
    render_living_memory_tail,
)
from core.pacing import (
    compute_bubble_typing_delay,
    is_pass_reply,
    split_human_bubbles,
)
from core.perception import format_ocr_quote_block, rerank_deep_memories
from core.persona import is_in_sleep_hours
from core.persona.affect_flavors import (
    AFFECT_PROTOTYPE_ANCHORS,
    AffectExpressionBundle,
    FlavorStateSnapshot,
    apply_affect_stimuli,
    extract_affect_stimuli,
    render_affect_expression,
)
from core.protocol import (
    ChannelAdapter,
    ChannelProfile,
    IncomingMessage,
    MemoryReadScope,
    PlatformAdapter,
    PublishGate,
    SendOutcome,
    SendStatus,
    SessionScope,
    derive_channel_profile,
)
from core.reply_context import (
    build_anti_repetition_hint,
    build_native_multiturn_contents,
    filter_recent_stickers,
)
from core.reply_context import memory_event_is_related as _memory_event_is_related
from core.reply_context import strip_orphan_backticks as _strip_orphan_backticks
from core.runtime_context import RuntimeContext
from core.simulation import evaluate_provocation
from skills import SkillPromptInjection

if TYPE_CHECKING:
    from core.brain import BotBrain

logger = logging.getLogger("jiqimao.brain")

_MIN_ATTENTION_FETCH_LIMIT: int = 40
_MEME_SCAN_RECENT_MESSAGES: int = 3
_CHANGELOG_PROMPT_LIMIT: int = 4
_GROUP_RELATIONS_LIMIT: int = 10
_STICKER_SEND_DELAY_RANGE: tuple[float, float] = (0.4, 0.9)
_LOG_REPLY_PREVIEW_CHARS: int = 80
_MAX_PENDING_STAGE_TRACKING: int = 32
_DEEP_MEMORY_SEMANTIC_CANDIDATE_LIMIT: int = 24
_DEEP_MEMORY_SECTION_HEADER: str = "【本会话沉淀的深层记忆（仅作自然背景，切勿生硬背诵）】"
_PROSPECTIVE_NOTE_SECTION_HEADER_PREFIX: str = "\n【本会话待自然跟进的小纸条"
_SELF_KNOWLEDGE_NOTES_SECTION_HEADER: str = "近期学到的笔记："


def _is_self_knowledge_structural_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    if stripped.startswith("【") and stripped.endswith("】"):
        return True
    if not stripped.startswith(("-", "*", "•", "·")) and stripped.endswith(("：", ":")):
        return True
    return stripped.startswith("- （暂无") or stripped.startswith("- (暂无")


def _select_dedupable_self_knowledge_indices(lines: Sequence[str]) -> set[int]:
    """仅筛选自我知识库笔记区（`近期学到的笔记：`）正文行参与去重；无分区标题时回退全部正文行。"""
    has_section_headers = any(
        line.strip()
        and not (line.strip().startswith("【") and line.strip().endswith("】"))
        and not line.strip().startswith(("-", "*", "•", "·"))
        and line.strip().endswith(("：", ":"))
        for line in lines
    )
    if not has_section_headers:
        return {
            idx for idx, line in enumerate(lines) if not _is_self_knowledge_structural_line(line)
        }

    in_notes_section = False
    dedupable: set[int] = set()
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or (stripped.startswith("【") and stripped.endswith("】")):
            continue
        if not stripped.startswith(("-", "*", "•", "·")) and stripped.endswith(("：", ":")):
            in_notes_section = stripped == _SELF_KNOWLEDGE_NOTES_SECTION_HEADER
            continue
        if in_notes_section and not _is_self_knowledge_structural_line(line):
            dedupable.add(idx)
    return dedupable


def _extract_self_knowledge_lines(raw_context: str) -> tuple[str, ...]:
    if not raw_context:
        return ()
    lines = raw_context.splitlines()
    dedupable_indices = _select_dedupable_self_knowledge_indices(lines)
    return tuple(lines[idx] for idx in sorted(dedupable_indices))


def _rebuild_self_knowledge_context(
    raw_context: str,
    kept_lines: Sequence[str],
) -> str:
    if not raw_context:
        return ""
    lines = raw_context.splitlines()
    dedupable_indices = _select_dedupable_self_knowledge_indices(lines)
    if len(kept_lines) == len(dedupable_indices):
        return raw_context

    kept_idx = 0
    rebuilt: list[str] = []
    for idx, line in enumerate(lines):
        if idx not in dedupable_indices:
            rebuilt.append(line)
            continue
        if kept_idx < len(kept_lines) and line == kept_lines[kept_idx]:
            rebuilt.append(line)
            kept_idx += 1

    # 清理去重后变空的子标题（例如 `近期学到的笔记：` 下已无条目）
    pruned: list[str] = []
    for idx, line in enumerate(rebuilt):
        stripped = line.strip()
        is_sub_header = (
            bool(stripped)
            and not (stripped.startswith("【") and stripped.endswith("】"))
            and not stripped.startswith(("-", "*", "•", "·"))
            and stripped.endswith(("：", ":"))
        )
        if is_sub_header:
            next_line = rebuilt[idx + 1].strip() if idx + 1 < len(rebuilt) else ""
            next_is_header = (
                not next_line
                or (next_line.startswith("【") and next_line.endswith("】"))
                or (
                    not next_line.startswith(("-", "*", "•", "·"))
                    and next_line.endswith(("：", ":"))
                )
            )
            if next_is_header:
                continue
        pruned.append(line)

    has_body = any(
        line.strip()
        and not (line.strip().startswith("【") and line.strip().endswith("】"))
        and not (
            not line.strip().startswith(("-", "*", "•", "·")) and line.strip().endswith(("：", ":"))
        )
        for line in pruned
    )
    if not has_body:
        return ""
    return "\n".join(pruned)


def _collect_recent_dedup_inputs(frame: PerceptionFrame) -> list[Any]:
    recent_inputs: list[Any] = list(frame.recent_messages)
    for extra_text in (frame.clean_text, frame.quoted_text):
        for raw_line in str(extra_text or "").splitlines():
            cleaned = raw_line.strip()
            if cleaned:
                recent_inputs.append(cleaned)
    return recent_inputs


def _extract_query_embedding(frame: PerceptionFrame) -> tuple[float, ...] | None:
    raw = frame.sensor_signals.get("query_embedding")
    if isinstance(raw, tuple) and raw:
        return cast(tuple[float, ...], raw)
    return None


def _collect_unique_dedup_texts(
    *,
    recent_inputs: Sequence[Any],
    deep_memories: Sequence[Any],
    timeline_events: Sequence[Any],
    self_knowledge_lines: Sequence[str],
) -> list[tuple[str, str]]:
    """收集四源（严禁 summaries）待向量化去重的唯一 `(normalized_digest, raw_text)` 列表。"""
    seen_digests: set[str] = set()
    pairs: list[tuple[str, str]] = []

    def _add(raw_text: str) -> None:
        text = str(raw_text or "").strip()
        if not text:
            return
        digest = compute_normalized_dedup_hash(text)
        if not digest or digest in seen_digests:
            return
        seen_digests.add(digest)
        pairs.append((digest, text))

    for item in recent_inputs:
        _add(item if isinstance(item, str) else str(getattr(item, "content", "") or ""))
    for mem in deep_memories:
        _add(str(getattr(mem, "content", "") or ""))
    for ev in timeline_events:
        _add(str(getattr(ev, "first_person_summary", "") or ""))
    for line in self_knowledge_lines:
        _add(line)
    return pairs


@dataclass
class _PendingMessageItem:
    """连发合并缓冲队列中的单条待回复消息快照。"""

    adapter: ChannelAdapter
    platform: str
    session_id: SessionId
    target_id: str
    is_private: bool
    user_id: UserId
    self_id: UserId
    message_id: ExternalMessageId | None
    nickname: str
    display_content: str
    image_urls: list[str]
    reply_message_id: ExternalMessageId | None
    row_id: int
    is_direct: bool
    received_at: float
    is_followup: bool = False
    at_user_ids: list[UserId] = field(default_factory=list)


@dataclass
class _BurstSummary:
    """一次连发合并批次的说话人聚合结果。"""

    unique_senders: list[tuple[UserId, str]]
    current_sender: str
    current_content: str
    reply_target_msg_id: ExternalMessageId | None


class ReplyPipeline:
    """负责连发聚合、人物卡/上下文拼装、LLM 生成、多气泡派发与落库记账。"""

    def __init__(
        self,
        brain: BotBrain,
        *,
        runtime_ctx: RuntimeContext | None = None,
        expression_planner: ExpressionPlanner | None = None,
    ) -> None:
        self._brain = brain
        self._runtime_ctx = (
            runtime_ctx if runtime_ctx is not None else RuntimeContext.from_host(brain)
        )
        self._expression_planner: ExpressionPlanner = (
            expression_planner
            if expression_planner is not None
            else getattr(brain, "expression_planner", None) or ExpressionPlanner()
        )
        self._recent_stickers: dict[SessionId, deque[str]] = {}
        self._deduped_deep_memories_by_cognition: dict[
            int, tuple[object, tuple[DeepMemory, ...]]
        ] = {}
        self._injected_deep_memories_by_plan: dict[int, tuple[object, tuple[DeepMemory, ...]]] = {}
        self._sticker_vectors_by_cognition: dict[
            int,
            tuple[
                object,
                dict[str, tuple[float, ...]] | None,
                dict[str, tuple[float, ...]] | None,
            ],
        ] = {}
        self._sticker_vectors_by_plan: dict[
            int,
            tuple[object, dict[str, tuple[float, ...]] | None],
        ] = {}
        self._last_affect_cue_id: str = ""
        self._affect_and_search_by_cognition: dict[
            int,
            tuple[object, FlavorStateSnapshot | None, str],
        ] = {}
        self._affect_and_search_by_plan: dict[
            int,
            tuple[object, FlavorStateSnapshot | None, str, str],
        ] = {}

    @staticmethod
    def _track_affect_and_search_for_cognition(
        store: dict[int, tuple[object, FlavorStateSnapshot | None, str]],
        owner_obj: object,
        affect_snapshot: FlavorStateSnapshot | None,
        web_search_context: str,
    ) -> None:
        key = id(owner_obj)
        store.pop(key, None)
        store[key] = (owner_obj, affect_snapshot, web_search_context)
        while len(store) > _MAX_PENDING_STAGE_TRACKING:
            oldest_key = next(iter(store))
            store.pop(oldest_key, None)

    @staticmethod
    def _consume_affect_and_search_for_cognition(
        store: dict[int, tuple[object, FlavorStateSnapshot | None, str]],
        owner_obj: object,
    ) -> tuple[FlavorStateSnapshot | None, str]:
        entry = store.pop(id(owner_obj), None)
        if entry is None:
            return None, ""
        tracked_obj, affect_snapshot, web_search_context = entry
        if tracked_obj is not owner_obj:
            return None, ""
        return affect_snapshot, web_search_context

    @staticmethod
    def _track_affect_and_search_for_plan(
        store: dict[int, tuple[object, FlavorStateSnapshot | None, str, str]],
        owner_obj: object,
        affect_snapshot: FlavorStateSnapshot | None,
        web_search_context: str,
        affect_cue_id: str,
    ) -> None:
        key = id(owner_obj)
        store.pop(key, None)
        store[key] = (owner_obj, affect_snapshot, web_search_context, affect_cue_id)
        while len(store) > _MAX_PENDING_STAGE_TRACKING:
            oldest_key = next(iter(store))
            store.pop(oldest_key, None)

    @staticmethod
    def _consume_affect_and_search_for_plan(
        store: dict[int, tuple[object, FlavorStateSnapshot | None, str, str]],
        owner_obj: object,
    ) -> tuple[FlavorStateSnapshot | None, str, str]:
        entry = store.pop(id(owner_obj), None)
        if entry is None:
            return None, "", ""
        tracked_obj, affect_snapshot, web_search_context, affect_cue_id = entry
        if tracked_obj is not owner_obj:
            return None, "", ""
        return affect_snapshot, web_search_context, affect_cue_id

    @staticmethod
    def _track_sticker_vectors_for_cognition(
        store: dict[
            int,
            tuple[
                object,
                dict[str, tuple[float, ...]] | None,
                dict[str, tuple[float, ...]] | None,
            ],
        ],
        owner_obj: object,
        bucket_embeddings: dict[str, tuple[float, ...]] | None,
        sticker_embeddings: dict[str, tuple[float, ...]] | None,
    ) -> None:
        key = id(owner_obj)
        store.pop(key, None)
        store[key] = (owner_obj, bucket_embeddings, sticker_embeddings)
        while len(store) > _MAX_PENDING_STAGE_TRACKING:
            oldest_key = next(iter(store))
            store.pop(oldest_key, None)

    @staticmethod
    def _consume_sticker_vectors_for_cognition(
        store: dict[
            int,
            tuple[
                object,
                dict[str, tuple[float, ...]] | None,
                dict[str, tuple[float, ...]] | None,
            ],
        ],
        owner_obj: object,
    ) -> tuple[dict[str, tuple[float, ...]] | None, dict[str, tuple[float, ...]] | None]:
        entry = store.pop(id(owner_obj), None)
        if entry is None:
            return None, None
        tracked_obj, bucket_embs, sticker_embs = entry
        if tracked_obj is not owner_obj:
            return None, None
        return bucket_embs, sticker_embs

    @staticmethod
    def _track_sticker_vectors_for_plan(
        store: dict[int, tuple[object, dict[str, tuple[float, ...]] | None]],
        owner_obj: object,
        sticker_embeddings: dict[str, tuple[float, ...]] | None,
    ) -> None:
        key = id(owner_obj)
        store.pop(key, None)
        store[key] = (owner_obj, sticker_embeddings)
        while len(store) > _MAX_PENDING_STAGE_TRACKING:
            oldest_key = next(iter(store))
            store.pop(oldest_key, None)

    @staticmethod
    def _consume_sticker_vectors_for_plan(
        store: dict[int, tuple[object, dict[str, tuple[float, ...]] | None]],
        owner_obj: object,
    ) -> dict[str, tuple[float, ...]] | None:
        entry = store.pop(id(owner_obj), None)
        if entry is None:
            return None
        tracked_obj, sticker_embs = entry
        return sticker_embs if tracked_obj is owner_obj else None

    @staticmethod
    def _track_stage_deep_memories(
        store: dict[int, tuple[object, tuple[DeepMemory, ...]]],
        owner_obj: object,
        memories: tuple[DeepMemory, ...],
    ) -> None:
        key = id(owner_obj)
        store.pop(key, None)
        store[key] = (owner_obj, memories)
        while len(store) > _MAX_PENDING_STAGE_TRACKING:
            oldest_key = next(iter(store))
            store.pop(oldest_key, None)

    @staticmethod
    def _consume_stage_deep_memories(
        store: dict[int, tuple[object, tuple[DeepMemory, ...]]],
        owner_obj: object,
    ) -> tuple[DeepMemory, ...] | None:
        entry = store.pop(id(owner_obj), None)
        if entry is None:
            return None
        tracked_obj, memories = entry
        return memories if tracked_obj is owner_obj else None

    @staticmethod
    def _resolve_actually_injected_deep_memories(
        candidates: Sequence[DeepMemory],
        dynamic_tail_cue: str,
    ) -> tuple[DeepMemory, ...]:
        if not candidates or not dynamic_tail_cue:
            return ()
        header_with_nl = f"{_DEEP_MEMORY_SECTION_HEADER}\n"
        prefixed_pos = dynamic_tail_cue.rfind(f"\n{header_with_nl}")
        if prefixed_pos >= 0:
            body_start = prefixed_pos + 1 + len(header_with_nl)
        elif dynamic_tail_cue.startswith(header_with_nl):
            body_start = len(header_with_nl)
        else:
            return ()

        notes_start = dynamic_tail_cue.find(_PROSPECTIVE_NOTE_SECTION_HEADER_PREFIX, body_start)
        deep_body = (
            dynamic_tail_cue[body_start:notes_start]
            if notes_start >= 0
            else dynamic_tail_cue[body_start:]
        )
        if not deep_body:
            return ()

        remaining = f"\n{deep_body}\n"
        injected: list[DeepMemory] = []
        seen_ids: set[int] = set()
        for mem in candidates:
            if mem.id in seen_ids:
                continue
            clean = str(mem.content or "").strip()
            if not clean:
                continue
            bullet_token = f"\n- {clean}\n"
            pos = remaining.find(bullet_token)
            if pos < 0:
                continue
            seen_ids.add(mem.id)
            injected.append(mem)
            remaining = remaining[pos + len(bullet_token) - 1 :]
        return tuple(injected)

    def _record_injected_deep_memory_recalls(
        self,
        injected_memories: Sequence[DeepMemory],
    ) -> None:
        if not injected_memories:
            return
        living = getattr(self._brain.memory, "living", None)
        record_recall = getattr(living, "record_deep_memory_recall", None)
        if not callable(record_recall):
            return
        ts = int(time.time())
        seen_ids: set[int] = set()
        for mem in injected_memories:
            if mem.id in seen_ids:
                continue
            seen_ids.add(mem.id)
            try:
                record_recall(mem.id, now_ts=ts)
            except Exception as exc:
                logger.debug("深层记忆召回计数更新失败(id=%s): %s", mem.id, type(exc).__name__)

    def build_speaker_cards(
        self,
        session_id: SessionId,
        items: list[_PendingMessageItem],
        *,
        allow_profile_lookup: bool = True,
    ) -> str:
        b = self._brain
        lines: list[str] = []
        seen_uids: set[UserId] = set()
        for it in items:
            if it.user_id in seen_uids:
                continue
            seen_uids.add(it.user_id)
            profile = (
                b.memory.get_user_profile(session_id, it.user_id) if allow_profile_lookup else None
            )
            traits = profile.traits if (profile and profile.traits) else "暂无"
            memo = profile.memo if (profile and profile.memo) else "暂无"
            if allow_profile_lookup and b._is_owner(it.user_id):
                role_label = "主人"
            elif allow_profile_lookup and b._is_admin(it.user_id):
                role_label = "管理员"
            elif allow_profile_lookup and it.user_id in b.cfg.bot_peer_users:
                role_label = "友军机器人"
            else:
                role_label = "好友" if it.is_private else "群友"
            lines.append(
                f"- 昵称：{it.nickname} | ID：{it.user_id} | 身份：{role_label}"
                f" | 性格：{traits} | 备注：{memo}"
            )
        return "\n".join(lines)

    @staticmethod
    def make_pending_item(
        adapter: ChannelAdapter,
        msg: IncomingMessage,
        display_content: str,
        row_id: int,
        is_direct: bool,
        is_followup: bool = False,
    ) -> _PendingMessageItem:
        return _PendingMessageItem(
            adapter=adapter,
            platform=msg.platform,
            session_id=msg.session_id,
            target_id=msg.target_id,
            is_private=msg.is_private,
            user_id=msg.user_id,
            self_id=msg.self_id,
            message_id=normalize_external_message_id(msg.message_id),
            nickname=msg.nickname,
            display_content=display_content,
            image_urls=list(msg.image_urls),
            reply_message_id=normalize_external_message_id(msg.reply_message_id),
            row_id=row_id,
            is_direct=is_direct,
            received_at=time.monotonic(),
            is_followup=is_followup,
            at_user_ids=list(msg.at_user_ids),
        )

    @staticmethod
    def summarize_burst_senders(items: list[_PendingMessageItem]) -> _BurstSummary:
        unique_senders: list[tuple[UserId, str]] = []
        seen_uids: set[UserId] = set()
        for it in items:
            if it.user_id not in seen_uids:
                seen_uids.add(it.user_id)
                unique_senders.append((it.user_id, it.nickname))

        if len(unique_senders) == 1:
            uid, nick = unique_senders[0]
            current_sender = f"{nick}(ID:{uid})"
            current_content = "\n".join(
                (it.display_content or "[发了一张图片/表情包]") for it in items
            )
        else:
            current_sender = "、".join(f"{nick}(ID:{uid})" for uid, nick in unique_senders)
            current_content = "\n".join(
                f"{it.nickname}(ID:{it.user_id}): {it.display_content or '[发了一张图片/表情包]'}"
                for it in items
            )

        direct_items = [it for it in items if it.is_direct]
        reply_target = direct_items[-1].message_id if direct_items else items[-1].message_id
        return _BurstSummary(
            unique_senders=unique_senders,
            current_sender=current_sender,
            current_content=current_content,
            reply_target_msg_id=reply_target,
        )

    async def collect_quoted_and_images(
        self,
        adapter: ChannelAdapter,
        session_id: SessionId,
        items: list[_PendingMessageItem],
    ) -> tuple[str, list[PreparedImage], set[ExternalMessageId]]:
        b = self._brain
        quoted_texts: list[str] = []
        all_image_urls: list[str] = []
        seen_reply_ids: set[ExternalMessageId] = set()

        for it in items:
            all_image_urls.extend(it.image_urls)
            rid = it.reply_message_id
            if rid is not None and rid not in seen_reply_ids:
                seen_reply_ids.add(rid)
                q_text, q_imgs = await b._resolve_quoted_message(
                    adapter, session_id, rid, it.self_id
                )
                if q_text:
                    quoted_texts.append(q_text)
                all_image_urls.extend(q_imgs)

        prepared_images = await download_and_prepare_images(
            all_image_urls,
            b.http_client,
            max_count=b.cfg.max_images_per_request,
        )
        return "\n".join(quoted_texts), prepared_images, seen_reply_ids

    def select_context_history(
        self,
        *,
        session_id: SessionId,
        items: list[_PendingMessageItem],
        seen_reply_ids: set[ExternalMessageId],
        query_text: str,
        is_direct: bool,
        is_private: bool,
        has_images: bool,
    ) -> tuple[list[StoredMessage], str]:
        b = self._brain
        burst_row_ids = {it.row_id for it in items}
        max_age_sec = (
            int(b.cfg.context_max_age_hours * 3600) if b.cfg.context_max_age_hours > 0 else None
        )
        fetch_limit = (
            max(b.cfg.context_limit * 2, _MIN_ATTENTION_FETCH_LIMIT)
            if b.cfg.enable_context_attention
            else b.cfg.context_limit
        )
        recent = b.memory.get_recent_messages(
            session_id,
            limit=fetch_limit + len(burst_row_ids),
            max_age_seconds=max_age_sec,
        )
        candidate_history = [m for m in recent if m.id not in burst_row_ids]

        if b.cfg.enable_context_attention and candidate_history:
            burst_at_uids = {uid for it in items for uid in it.at_user_ids}
            attn_result = b.attention.select(
                candidates=candidate_history,
                current_user_ids={it.user_id for it in items},
                mentioned_user_ids=burst_at_uids,
                quoted_message_ids=seen_reply_ids,
                owner_user_ids=b.cfg.owner_users,
                current_text=query_text,
                is_direct=is_direct,
                is_private=is_private,
                has_images=has_images,
                max_context_limit=b.cfg.context_limit,
                context_mode=b.cfg.context_mode,
                context_window_size=b.cfg.context_window_size,
                stale_media_hours=b.cfg.context_stale_media_hours,
            )
            return (
                attn_result.selected_messages,
                b.attention.format_for_prompt(
                    attn_result,
                    is_private=is_private,
                    chronological=b.cfg.context_mode == "chronological",
                ),
            )
        return candidate_history[-b.cfg.context_limit :], ""

    async def _send_text_with_outcome(
        self,
        adapter: ChannelAdapter,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageId | None = None,
    ) -> SendOutcome:
        """统一执行三态文本发送，兼容真实 BotBrain、三态外设与旧式测试桩。"""
        b = self._brain
        brain_sender = getattr(b, "_send_via_adapter_text_with_outcome", None)
        if callable(brain_sender):
            return cast(
                SendOutcome,
                await brain_sender(
                    adapter,
                    target_id=target_id,
                    text=text,
                    is_private=is_private,
                    reply_message_id=reply_message_id,
                ),
            )
        adapter_cls = type(adapter)
        custom_adapter_sender = getattr(adapter, "send_text_with_outcome", None)
        has_custom_override = callable(custom_adapter_sender) and (
            getattr(adapter_cls, "send_text_with_outcome", None)
            is not PlatformAdapter.send_text_with_outcome
        )
        if has_custom_override and custom_adapter_sender is not None:
            outcome = await custom_adapter_sender(
                target_id=target_id,
                text=text,
                is_private=is_private,
                reply_message_id=reply_message_id,
            )
            if isinstance(outcome, SendOutcome):
                remember = getattr(b, "_remember_bot_sent_id", None)
                if outcome.status is SendStatus.SENT and outcome.message_id is not None:
                    if callable(remember):
                        remember(outcome.message_id)
                return outcome
        msg_id = await b._send_via_adapter_text(
            adapter,
            target_id=target_id,
            text=text,
            is_private=is_private,
            reply_message_id=reply_message_id,
        )
        if msg_id is not None:
            return SendOutcome(status=SendStatus.SENT, message_id=msg_id)
        return SendOutcome(status=SendStatus.FAILED, reason="send_text_returned_none")

    async def _send_image_with_outcome(
        self,
        adapter: ChannelAdapter,
        *,
        target_id: str,
        image_path: Any,
        is_private: bool,
    ) -> SendOutcome:
        """统一执行三态图片发送，兼容真实 BotBrain、三态外设与旧式测试桩。"""
        b = self._brain
        brain_sender = getattr(b, "_send_via_adapter_image_with_outcome", None)
        if callable(brain_sender):
            return cast(
                SendOutcome,
                await brain_sender(
                    adapter,
                    target_id=target_id,
                    image_path=image_path,
                    is_private=is_private,
                ),
            )
        adapter_cls = type(adapter)
        custom_adapter_sender = getattr(adapter, "send_image_with_outcome", None)
        has_custom_override = callable(custom_adapter_sender) and (
            getattr(adapter_cls, "send_image_with_outcome", None)
            is not PlatformAdapter.send_image_with_outcome
        )
        if has_custom_override and custom_adapter_sender is not None:
            outcome = await custom_adapter_sender(
                target_id=target_id,
                image_path=image_path,
                is_private=is_private,
            )
            if isinstance(outcome, SendOutcome):
                remember = getattr(b, "_remember_bot_sent_id", None)
                if outcome.status is SendStatus.SENT and outcome.message_id is not None:
                    if callable(remember):
                        remember(outcome.message_id)
                return outcome
        msg_id = await b._send_via_adapter_image(
            adapter,
            target_id=target_id,
            image_path=image_path,
            is_private=is_private,
        )
        if msg_id is not None:
            return SendOutcome(status=SendStatus.SENT, message_id=msg_id)
        return SendOutcome(status=SendStatus.FAILED, reason="send_image_returned_none")

    async def _send_transient_failure_fallback(
        self,
        *,
        adapter: ChannelAdapter,
        session_id: SessionId,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageId | None = None,
    ) -> SendOutcome:
        """纯瞬态系统兜底发送：物理绕过记忆写入、情绪、拆泡、表情包、计数与冷却更新。"""
        outcome = await self._send_text_with_outcome(
            adapter,
            target_id=target_id,
            text=text,
            is_private=is_private,
            reply_message_id=reply_message_id,
        )
        if outcome.status is not SendStatus.SENT:
            logger.warning(
                "[%s] 系统失败兜底提示发送未确认或失败 (status=%s, reason=%s)",
                session_id,
                outcome.status.value,
                outcome.reason or outcome.status.value,
            )
        return outcome

    async def deliver_reply_and_record(
        self,
        *,
        adapter: ChannelAdapter,
        session_id: SessionId,
        items: list[_PendingMessageItem],
        summary: _BurstSummary,
        raw_reply: str,
        available_stickers: list[str],
        skill_injection: SkillPromptInjection | None = None,
        skill_disables_split: bool | None = None,
        allow_pass: bool,
        is_direct: bool,
        is_private: bool,
        is_followup: bool,
        started_at: float,
        llm_tail: str = "",
        query_embedding: Sequence[float] | None = None,
        sticker_embeddings: Mapping[str, Sequence[float]] | None = None,
        wake_hint_used: bool = False,
        entry_generation: int | None = None,
        affect_disables_split: bool = False,
        bubble_delay_scale: float = 1.0,
        affect_snapshot_to_persist: FlavorStateSnapshot | None = None,
        affect_cue_id: str = "",
    ) -> bool:
        b = self._brain
        last_item = items[-1]
        target_id = last_item.target_id

        raw_reply = _strip_orphan_backticks(raw_reply)
        if allow_pass and is_pass_reply(raw_reply):
            logger.info("[%s] 随机插话命中但 AI 判断无需插嘴 ([PASS])，默默潜水", session_id)
            return False

        reply_text, sticker_category = extract_sticker_tag(
            raw_reply, available_stickers, sticker_manager=b.stickers
        )
        sticker_path = (
            b.stickers.pick_sticker(
                sticker_category,
                query_embedding=query_embedding,
                sticker_embeddings=sticker_embeddings,
            )
            if sticker_category
            else None
        )

        if not reply_text and (sticker_path is None or not sticker_category):
            if not is_direct and not is_private:
                logger.info("[%s] 随机插话解析结果为空，跳过本次回复", session_id)
                return False
            reply_text = "呜喵？"

        scope = SessionScope(
            platform=last_item.platform,
            session_id=session_id,
            target_id=target_id,
            is_private=is_private,
            is_public_channel=bool(adapter.capabilities.is_public_channel),
        )
        resolved_skill_disables_split = (
            bool(skill_disables_split)
            if skill_disables_split is not None
            else bool(skill_injection and skill_injection.disable_bubble_split)
        )
        publish_result = PublishGate().evaluate(
            scope,
            has_reply_text=bool(reply_text),
            has_sticker=bool(sticker_path and sticker_category),
            split_enabled=b.cfg.split_reply_bubbles,
            skill_disables_split=resolved_skill_disables_split,
            affect_disables_split=bool(affect_disables_split),
        )
        publish_decision = publish_result.value
        disable_split = not bool(publish_decision and publish_decision.split_bubbles)
        bubbles: list[str] = (
            split_human_bubbles(
                reply_text, max_bubbles=b.cfg.max_reply_bubbles, strip_trailing_period=True
            )
            if (reply_text and b.cfg.split_reply_bubbles and not disable_split)
            else ([reply_text] if reply_text else [])
        )

        await b._trigger_policy.wait_reply_delay(started_at, is_followup=is_followup)
        sent_msg_id: ExternalMessageId | None = None
        sent_bubbles: list[str] = []
        any_bubble_sent = False
        send_aborted = False
        for idx, bubble in enumerate(bubbles):
            if idx > 0:
                await asyncio.sleep(
                    compute_bubble_typing_delay(bubble, delay_scale=bubble_delay_scale)
                )
            outcome = await self._send_text_with_outcome(
                adapter,
                target_id=target_id,
                text=bubble,
                is_private=is_private,
                reply_message_id=(
                    summary.reply_target_msg_id
                    if (idx == 0 and not is_private and is_direct)
                    else None
                ),
            )
            if outcome.status is SendStatus.SENT:
                any_bubble_sent = True
                sent_bubbles.append(bubble)
                if sent_msg_id is None and outcome.message_id is not None:
                    sent_msg_id = outcome.message_id
            elif outcome.status is SendStatus.UNCONFIRMED:
                logger.warning(
                    "[%s] 发送回复回包超时未确认 (status=%s, reason=%s)，严禁自动重发且不写入 assistant 历史",
                    session_id,
                    outcome.status.value,
                    outcome.reason or "timeout",
                )
                send_aborted = True
                break
            else:
                logger.warning(
                    "[%s] 发送回复失败 (status=%s, reason=%s)，不写入 assistant 历史",
                    session_id,
                    outcome.status.value,
                    outcome.reason or "failed",
                )
                send_aborted = True
                break

        sticker_sent = False
        if not send_aborted and sticker_path is not None and sticker_category:
            if sent_bubbles:
                await asyncio.sleep(random.uniform(*_STICKER_SEND_DELAY_RANGE))
            img_outcome = await self._send_image_with_outcome(
                adapter,
                target_id=target_id,
                image_path=sticker_path,
                is_private=is_private,
            )
            if img_outcome.status is SendStatus.SENT:
                sticker_sent = True
                b.stickers.mark_used(session_id, sticker_category)
                buf = self._recent_stickers.setdefault(session_id, deque(maxlen=3))
                buf.append(sticker_category)
                if sent_msg_id is None and img_outcome.message_id is not None:
                    sent_msg_id = img_outcome.message_id
            else:
                logger.warning(
                    "[%s] 发送表情包未确认或失败 (status=%s, reason=%s)",
                    session_id,
                    img_outcome.status.value,
                    img_outcome.reason or img_outcome.status.value,
                )

        any_sent = any_bubble_sent or sticker_sent
        if not any_sent:
            return False

        if wake_hint_used:
            self._runtime_ctx.lifecycle.consume_wake_hint(expected_generation=entry_generation)

        if affect_snapshot_to_persist is not None and not adapter.capabilities.is_public_channel:
            try:
                b.state_engine.save_affect_flavors(affect_snapshot_to_persist)
                if affect_cue_id:
                    self._last_affect_cue_id = affect_cue_id
            except Exception as exc:
                logger.debug("保存8维情绪味道失败（已静默降级）: %s", type(exc).__name__)

        global_attention = getattr(b, "global_attention", None)
        if global_attention is not None:
            global_attention.record_activity(session_id, weight=0.30, hold_seconds=60.0)
        b.cooldown.mark_replied(session_id)
        b.interjection.record_bot_reply(
            session_id,
            is_direct=is_direct,
            active_window=b.cfg.active_chat_window_seconds,
            replied_user_ids=[uid for uid, _ in summary.unique_senders],
        )
        b.actions.notify_bot_replied(session_id)
        if (
            not is_private
            and not adapter.capabilities.is_public_channel
            and b.cfg.enable_windowed_listening
        ):
            b.listening_window.renew_direct_if_active(session_id, now_ts=time.time())
        self._runtime_ctx.increment_reply_count()
        if (
            not is_private
            and b.cfg.bot_peer_users
            and any(it.user_id in b.cfg.bot_peer_users for it in items)
        ):
            rounds, tripped = b.peer_breaker.record_peer_reply(
                session_id,
                max_rounds=b.cfg.bot_peer_max_rounds,
                cooldown_seconds=b.cfg.bot_peer_cooldown_seconds,
            )
            if tripped:
                logger.info(
                    "[%s] 与友军机器人互聊已达 %d 轮上限，自动进入 %.0fs 互聊冷却",
                    session_id,
                    rounds,
                    b.cfg.bot_peer_cooldown_seconds,
                )

        joined_reply = "\n".join(sent_bubbles)
        log_reply = " / ".join(sent_bubbles) if len(sent_bubbles) > 1 else joined_reply
        if sticker_sent and sticker_category and sticker_path is not None:
            log_reply = f"{log_reply} [已发图:{sticker_category}]".strip()
        b.memory.save_message(
            session_id=session_id,
            message_id=sent_msg_id,
            user_id=last_item.self_id,
            nickname=b.cfg.bot_name,
            role="assistant",
            content=joined_reply or "（发了一张表情包）",
        )
        merged_tag = f"合并{len(items)}条/" if len(items) > 1 else ""
        preview = log_reply.replace("\n", " ")[:_LOG_REPLY_PREVIEW_CHARS]
        mode = "私聊" if is_private else ("直呼" if is_direct else "插话")
        tail_suffix = f" {llm_tail}" if llm_tail else ""
        logger.info(
            "[%s] 回复 %s (%s%s): %s%s",
            session_id,
            summary.current_sender,
            merged_tag,
            mode,
            preview,
            tail_suffix,
        )
        return True

    def _record_flush_telemetry(
        self,
        *,
        session_id: SessionId,
        channel_profile: ChannelProfile,
        state_snapshot: Any,
        current_content: str,
        replied: bool,
    ) -> None:
        b = self._brain
        telemetry_writer = getattr(b, "telemetry_writer", None)
        if telemetry_writer is None or not getattr(telemetry_writer, "enabled", False):
            return
        try:
            global_attn = getattr(b, "global_attention", None)
            attn_load = (
                float(global_attn.get_snapshot().attention_load) if global_attn is not None else 0.0
            )
            prov_score = (
                evaluate_provocation(
                    current_content,
                    profile=channel_profile,
                    threshold=float(getattr(b.cfg, "bili_provocation_threshold", 0.6)),
                    rules_path=getattr(b.cfg, "provocation_rules_path", None),
                ).score
                if channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
                else 0.0
            )
            telemetry_writer.record(
                session_id=session_id,
                interaction_mode=channel_profile.interaction_mode.value,
                activity_mode=str(getattr(state_snapshot, "activity_mode", "unknown")),
                mood_fast=float(getattr(state_snapshot, "mood_fast", 0.0)),
                mood_slow=float(getattr(state_snapshot, "mood_slow", 60.0)),
                attention_load=attn_load,
                provocation_score=prov_score,
                replied=replied,
            )
        except Exception as exc:
            logger.debug("运行遥测打点忽略异常: %s", type(exc).__name__)

    async def _perceive_burst(
        self,
        session_id: SessionId,
        items: list[_PendingMessageItem],
    ) -> PerceptionFrame:
        """阶段 ①（感知）：收集连发摘要、引用/图片、历史上下文与单向隐私膜快照，构建深层只读 `PerceptionFrame`。"""
        b = self._brain
        last_item = items[-1]
        adapter = last_item.adapter
        is_private = bool(last_item.is_private)
        is_direct = True if is_private else any(it.is_direct for it in items)
        is_followup = any(it.is_followup for it in items)
        started_at = last_item.received_at

        summary = self.summarize_burst_senders(items)
        scope = SessionScope(
            platform=last_item.platform,
            session_id=session_id,
            target_id=last_item.target_id,
            is_private=is_private,
            is_public_channel=bool(adapter.capabilities.is_public_channel),
        )
        channel_profile = derive_channel_profile(adapter.capabilities, scope)
        is_public_scope = bool(
            scope.is_public_channel
            or channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
        )
        speaker_cards = self.build_speaker_cards(
            session_id,
            items,
            allow_profile_lookup=(not is_public_scope),
        )

        quoted_text, prepared_images, seen_reply_ids = await self.collect_quoted_and_images(
            adapter, session_id, items
        )
        query_text = f"{summary.current_content}\n{quoted_text}".strip()
        local_perception = getattr(b, "local_perception", None)
        sensor_signals: dict[str, Any] = {}
        outbound_images: list[PreparedImage] = list(prepared_images)
        if (
            prepared_images
            and local_perception is not None
            and bool(getattr(local_perception, "ocr_enabled", False))
        ):
            ocr_records: list[dict[str, Any]] = []
            ocr_quote_blocks: list[str] = []
            skip_cloud = bool(getattr(b.cfg, "local_ocr_skip_cloud_vision", True))
            outbound_images = []
            for img in prepared_images:
                ocr_res = await local_perception.recognize_image(img.data)
                intercepted = (
                    bool(
                        local_perception.should_intercept_cloud_vision(
                            ocr_res,
                            is_animated=img.is_animated,
                        )
                    )
                    if ocr_res is not None
                    else False
                )
                if ocr_res is not None:
                    ocr_records.append(
                        ocr_res.to_sensor_dict(
                            image_sha256=img.sha256,
                            intercepted=intercepted,
                        )
                    )
                if skip_cloud and intercepted and ocr_res is not None:
                    quote_block = format_ocr_quote_block(ocr_res)
                    if quote_block:
                        ocr_quote_blocks.append(quote_block)
                        continue
                outbound_images.append(img)
            if ocr_records:
                sensor_signals["ocr"] = tuple(ocr_records)
            if ocr_quote_blocks:
                sensor_signals["ocr_outbound_appendix"] = "\n".join(ocr_quote_blocks)

        has_outbound_images = bool(outbound_images)
        recent_without_current, attention_context_block = self.select_context_history(
            session_id=session_id,
            items=items,
            seen_reply_ids=seen_reply_ids,
            query_text=query_text,
            is_direct=is_direct,
            is_private=is_private,
            has_images=has_outbound_images,
        )

        active_uids = (
            {it.user_id for it in items}
            | {uid for it in items for uid in it.at_user_ids}
            | {m.user_id for m in recent_without_current if m.role == "user"}
        )
        profile_uids = set(active_uids)
        effective_profiles_mode = (
            "off" if b.cfg.enable_memory_pull_tools else b.cfg.inject_profiles_mode
        )
        if effective_profiles_mode == "off":
            profile_uids = set()
        elif effective_profiles_mode == "minimal":
            recent_uids = {m.user_id for m in recent_without_current[-10:] if m.role == "user"}
            profile_uids = {it.user_id for it in items} | recent_uids

        query_embedding: tuple[float, ...] | None = None
        if (
            not is_public_scope
            and local_perception is not None
            and bool(getattr(local_perception, "embedding_enabled", False))
            and query_text.strip()
        ):
            emb_list = await local_perception.embed_texts([query_text], is_query=True)
            if emb_list and len(emb_list) == 1 and emb_list[0]:
                query_embedding = tuple(emb_list[0])
                sensor_signals["query_embedding"] = query_embedding
                emb_plugin = getattr(local_perception, "embedding", None)
                sensor_signals["embedding_meta"] = {
                    "available": True,
                    "model_version": str(getattr(emb_plugin, "model_version", "") or ""),
                    "dim": len(query_embedding),
                }

        membrane = getattr(b, "privacy_membrane", None) or PrivacyMembrane(b.memory)
        assemble_kwargs: dict[str, Any] = {
            "scope": scope,
            "capabilities": adapter.capabilities,
            "channel_profile": channel_profile,
            "profile_user_ids": list(profile_uids),
            "exclude_speaker_user_ids": ([it.user_id for it in items] if not is_private else ()),
            "relation_user_ids": list(profile_uids),
            "state_user_ids": list(active_uids),
            "include_relations": (not is_private and effective_profiles_mode == "full"),
            "relations_limit": _GROUP_RELATIONS_LIMIT,
            "owner_memory_builder": lambda: b._build_owner_memory_context(
                session_id=session_id,
                dm_peer_user_id=last_item.user_id,
                is_private=is_private,
                active_uids=active_uids,
                query_text=query_text,
            ),
            "timeline_limit": 4,
        }
        if not is_public_scope and query_embedding is not None:
            assemble_kwargs["deep_memory_candidate_limit"] = _DEEP_MEMORY_SEMANTIC_CANDIDATE_LIMIT
        mem_ctx = membrane.assemble(**assemble_kwargs)
        memory_snapshot = MemorySnapshot.from_scoped_context(
            mem_ctx,
            is_public_channel=is_public_scope,
        )
        if not is_public_scope and memory_snapshot.deep_memories:
            if query_embedding is not None and local_perception is not None:
                cand_embs = await local_perception.embed_texts(
                    [m.content for m in memory_snapshot.deep_memories],
                    is_query=False,
                )
                reranked_deep = rerank_deep_memories(
                    memory_snapshot.deep_memories,
                    query_embedding=query_embedding,
                    candidate_embeddings=cand_embs,
                    limit=MAX_INJECTED_DEEP_MEMORIES,
                )
                memory_snapshot = replace(memory_snapshot, deep_memories=reranked_deep)
            elif len(memory_snapshot.deep_memories) > MAX_INJECTED_DEEP_MEMORIES:
                memory_snapshot = replace(
                    memory_snapshot,
                    deep_memories=memory_snapshot.deep_memories[:MAX_INJECTED_DEEP_MEMORIES],
                )

        global_attn = getattr(b, "global_attention", None)
        attention_load = (
            float(global_attn.get_snapshot().attention_load) if global_attn is not None else 0.0
        )
        has_external_media_payload = has_outbound_images or bool(
            sensor_signals.get("ocr_outbound_appendix")
        )
        if has_external_media_payload and all(
            not (it.display_content or "").strip() for it in items
        ):
            evidence_source = EvidenceSource.EXTERNAL_MEDIA.value
        elif quoted_text:
            evidence_source = EvidenceSource.QUOTED.value
        else:
            evidence_source = EvidenceSource.USER_EXPLICIT.value

        current_sender_is_owner = bool(b._is_owner(last_item.user_id))
        is_owner_dm = bool(is_private and not is_public_scope and current_sender_is_owner)

        return PerceptionFrame(
            scope=scope,
            channel_profile=channel_profile,
            burst_sender=summary.current_sender,
            clean_text=summary.current_content,
            query_text=query_text,
            quoted_text=quoted_text,
            unique_senders=tuple(summary.unique_senders),
            reply_target_msg_id=summary.reply_target_msg_id,
            prepared_images=tuple(outbound_images),
            recent_messages=tuple(
                FrozenStoredMessage.from_message(m) for m in recent_without_current
            ),
            attention_context_block=attention_context_block,
            speaker_cards=speaker_cards,
            memory_snapshot=memory_snapshot,
            is_direct=is_direct,
            is_private=is_private,
            is_owner_dm=is_owner_dm,
            current_sender_is_owner=current_sender_is_owner,
            is_followup=is_followup,
            primary_user_id=last_item.user_id,
            primary_nickname=last_item.nickname,
            self_id=last_item.self_id,
            burst_count=len(items),
            at_user_ids=tuple(uid for it in items for uid in it.at_user_ids),
            started_at=started_at,
            attention_load=attention_load,
            confidence=1.0,
            evidence_source=evidence_source,
            sensor_signals=sensor_signals,
        )

    async def _evolve_cognition(
        self,
        frame: PerceptionFrame,
        *,
        adapter: ChannelAdapter,
    ) -> CognitionSnapshot:
        """阶段 ②（认知演化）：仅消费深层只读 `PerceptionFrame`，产出不可变 `CognitionSnapshot`。"""
        b = self._brain
        session_id = frame.scope.session_id
        is_public_scope = bool(
            frame.is_public_channel
            or adapter.capabilities.is_public_channel
            or frame.channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
            or frame.memory_snapshot.read_scope is MemoryReadScope.PUBLIC_READONLY
        )

        skill_injection = await b.skills.enrich_chat(
            frame.clean_text,
            is_direct=frame.is_direct,
            is_private=frame.is_private,
        )
        suppress_casual_extras = bool(
            skill_injection and skill_injection.disable_stickers_and_tools
        )
        skill_disables_split = bool(skill_injection and skill_injection.disable_bubble_split)

        local_perception = getattr(b, "local_perception", None)
        embedding_enabled = (
            not is_public_scope
            and local_perception is not None
            and bool(getattr(local_perception, "embedding_enabled", False))
        )
        query_embedding = None if is_public_scope else _extract_query_embedding(frame)

        recent_human_texts = [
            m.content
            for m in frame.recent_messages
            if m.role == "user" and (m.content or "").strip()
        ][-_MEME_SCAN_RECENT_MESSAGES:]
        lore_context = ""
        if (
            not is_public_scope
            and b.cfg.enable_persona_lore
            and not suppress_casual_extras
            and frame.memory_snapshot.allow_lore
        ):
            recent_user_texts = [
                m.content
                for m in frame.recent_messages[-b.cfg.persona_lore_scan_messages :]
                if m.role == "user"
            ]
            if query_embedding is not None and embedding_enabled and local_perception is not None:
                lore_entries = b.persona_lore.load_entries()
                unique_lore_contents: list[str] = []
                seen_lore_contents: set[str] = set()
                for entry in lore_entries:
                    if entry.content and entry.content not in seen_lore_contents:
                        seen_lore_contents.add(entry.content)
                        unique_lore_contents.append(entry.content)
                entry_embeddings: dict[str, tuple[float, ...]] | None = None
                if unique_lore_contents:
                    lore_embs = await local_perception.embed_texts(
                        unique_lore_contents,
                        is_query=False,
                    )
                    if lore_embs is not None and len(lore_embs) == len(unique_lore_contents):
                        entry_embeddings = {
                            content: tuple(vec)
                            for content, vec in zip(unique_lore_contents, lore_embs, strict=True)
                        }
                matched_lore = b.persona_lore.match_with_embeddings(
                    frame.query_text,
                    recent_user_texts,
                    now_hour=datetime.now().hour,
                    max_items=b.cfg.persona_lore_max_items,
                    query_embedding=query_embedding,
                    entry_embeddings=entry_embeddings,
                    min_score=b.cfg.local_embedding_lore_min_score,
                )
            else:
                matched_lore = b.persona_lore.match(
                    frame.query_text,
                    recent_user_texts,
                    now_hour=datetime.now().hour,
                    max_items=b.cfg.persona_lore_max_items,
                )
            if matched_lore:
                lore_context = "【可自然呼应的个人小设定（仅贴合语境时使用）】\n" + "\n".join(
                    f"- {item}" for item in matched_lore
                )

        session_memes = (
            b.memory.get_session_memes(session_id)
            if (not is_public_scope and frame.memory_snapshot.allow_session_memes)
            else []
        )
        meme_hits: list[Any] = []
        seen_meme_meanings: set[str] = set()
        for scan_text in [frame.clean_text, *recent_human_texts]:
            if not (scan_text or "").strip():
                continue
            remaining = max(0, 6 - len(meme_hits))
            if remaining <= 0:
                break
            current_hits, _ = b.memes.match_text(
                scan_text,
                session_memes=session_memes,
                max_hits=remaining,
            )
            for hit in current_hits:
                meaning = str(getattr(hit, "meaning", ""))
                if meaning in seen_meme_meanings:
                    continue
                seen_meme_meanings.add(meaning)
                meme_hits.append(hit)
                if len(meme_hits) >= 6:
                    break
        meme_context = b.memes.format_matches_for_prompt(meme_hits)

        burst_signal = b._trigger_policy.build_physical_signal(
            session_id=session_id,
            user_id=frame.primary_user_id,
            text=frame.clean_text,
            now_ts=int(time.time()),
            adapter=adapter,
            burst_count=frame.burst_count,
            has_images=bool(frame.prepared_images),
            is_reply_or_followup=frame.is_followup,
            is_direct_call=frame.is_direct,
        )
        # 非直呼群聊真正触发插话回复时，结算一次实际互动精力消耗并刷新 last_active_ts
        if not frame.is_direct and not frame.is_private:
            b.state_engine.observe_signal(burst_signal, engaged=True)
        tone_cue_result = b.state_engine.synthesize_tone_cue(burst_signal)
        state_snapshot = FrozenGlobalStateSnapshot.from_state(b.state_engine.get_state())

        recent_timeline = frame.memory_snapshot.timeline_events
        if is_public_scope:
            recent_timeline = tuple(
                ev for ev in recent_timeline if ev.sanitized_source_platform == "public"
            )
        recent_event_is_allowed = (not b.cfg.enable_memory_pull_tools) and (
            not frame.recent_messages
            or any(
                _memory_event_is_related(frame.clean_text, ev.first_person_summary)
                for ev in recent_timeline
            )
        )
        relevant_timeline = recent_timeline if recent_event_is_allowed else ()

        changelog_context = (
            b.changelog.format_for_prompt(limit=_CHANGELOG_PROMPT_LIMIT)
            if (frame.is_direct and b.changelog.is_update_query(frame.query_text))
            else ""
        )
        allow_pass = bool(
            (not frame.is_private)
            and (not frame.is_direct)
            and (not suppress_casual_extras)
            and b.cfg.allow_ambient_pass
        )

        # 公域强制短路：严禁读取自我知识库 / knowledge/auto_learned、严禁调用 context_dedup 与召回强化
        if is_public_scope:
            is_question_mode = bool(
                frame.is_direct
                and (b._is_question_mode(frame.clean_text) or bool(changelog_context))
            )
            return CognitionSnapshot(
                burst_signal=burst_signal,
                state_snapshot=state_snapshot,
                tone_cue=tone_cue_result.synthesized_tone_cue,
                tone_cue_result=tone_cue_result,
                relevant_timeline=relevant_timeline,
                skill_context=(skill_injection.context_block if skill_injection else ""),
                skill_guidance=(skill_injection.length_guidance if skill_injection else ""),
                skill_temperature=(skill_injection.temperature if skill_injection else None),
                skill_min_output_tokens=(
                    skill_injection.min_max_output_tokens if skill_injection else 0
                ),
                suppress_casual_extras=suppress_casual_extras,
                skill_disables_split=skill_disables_split,
                lore_context="",
                meme_context=meme_context,
                changelog_context=changelog_context,
                self_knowledge_context="",
                is_question_mode=is_question_mode,
                allow_pass=allow_pass,
                allow_tools=False,
            )

        # 非公域分支：合并自我知识库中的 memes（过滤 deprecated 与 memory_tombstones，不删磁盘文件）
        auto_memes: list[KnowledgeNote] = []
        if meme_hits and frame.memory_snapshot.allow_session_memes:
            living_repo = getattr(b.memory, "living", None)
            is_note_tombstoned = getattr(living_repo, "is_knowledge_note_tombstoned", None)
            note_is_blocked = (
                (lambda note: bool(is_note_tombstoned(note.id, note.content, title=note.title)))
                if callable(is_note_tombstoned)
                else None
            )
            if isinstance(b.knowledge_maintainer, KnowledgeMaintainer):
                auto_memes = b.knowledge_maintainer.search(
                    frame.query_text,
                    limit=3,
                    include_deprecated=False,
                    category="memes",
                    is_blocked=note_is_blocked,
                )
            else:
                raw_auto_memes = b.knowledge_maintainer.search(
                    frame.query_text,
                    limit=3,
                    include_deprecated=False,
                    category="memes",
                )
                auto_memes = KnowledgeMaintainer.filter_notes(
                    raw_auto_memes,
                    is_blocked=note_is_blocked,
                )
        if auto_memes:
            existing_kw_lower = {
                (getattr(m, "matched_keyword", "") or "").strip().lower() for m in meme_hits
            }
            extra_lines = [
                f"- {note.title}：{note.content[:120]}"
                for note in auto_memes
                if note.title.strip().lower() not in existing_kw_lower
            ]
            if extra_lines:
                meme_context = (
                    f"{meme_context}\n" + "\n".join(extra_lines)
                    if meme_context
                    else "\n".join(extra_lines)
                )

        raw_self_knowledge = (
            b._build_self_knowledge_context(include_diary=frame.is_owner_dm)
            if (frame.is_direct and b._is_self_reflection_query(frame.query_text))
            else ""
        )
        recent_dedup_inputs = _collect_recent_dedup_inputs(frame)
        self_knowledge_lines = _extract_self_knowledge_lines(raw_self_knowledge)
        semantic_vectors: dict[str, tuple[float, ...]] | None = None
        if (
            embedding_enabled
            and local_perception is not None
            and (frame.memory_snapshot.deep_memories or relevant_timeline or self_knowledge_lines)
        ):
            unique_dedup_pairs = _collect_unique_dedup_texts(
                recent_inputs=recent_dedup_inputs,
                deep_memories=frame.memory_snapshot.deep_memories,
                timeline_events=relevant_timeline,
                self_knowledge_lines=self_knowledge_lines,
            )
            if len(unique_dedup_pairs) >= 2:
                dedup_embs = await local_perception.embed_texts(
                    [text for _, text in unique_dedup_pairs],
                    is_query=False,
                )
                if dedup_embs is not None and len(dedup_embs) == len(unique_dedup_pairs):
                    semantic_vectors = {
                        digest: tuple(vec)
                        for (digest, _), vec in zip(unique_dedup_pairs, dedup_embs, strict=True)
                    }
        dedup_result = deduplicate_context(
            recent_messages=recent_dedup_inputs,
            deep_memories=frame.memory_snapshot.deep_memories,
            timeline_events=relevant_timeline,
            self_knowledge_lines=self_knowledge_lines,
            semantic_vectors=semantic_vectors,
            semantic_threshold=b.cfg.local_embedding_dedup_threshold,
        )
        deduped_deep_memories = dedup_result.deep_memories
        relevant_timeline = dedup_result.timeline_events
        self_knowledge_context = _rebuild_self_knowledge_context(
            raw_self_knowledge,
            dedup_result.self_knowledge_lines,
        )

        # 私域异步预计算表情包桶与 OCR 配文向量，供阶段 ③/④ 纯同步内存余弦消费
        bucket_embeddings: dict[str, tuple[float, ...]] | None = None
        sticker_embeddings: dict[str, tuple[float, ...]] | None = None
        if (
            embedding_enabled
            and local_perception is not None
            and query_embedding is not None
            and not suppress_casual_extras
            and frame.channel_profile.supports_stickers
            and b.cfg.sticker_reply_probability > 0
        ):
            bucket_labels = b.stickers.list_available_categories(include_rule_buckets=True)
            if bucket_labels:
                bucket_texts = [
                    b.stickers.format_candidates_for_prompt([lbl]).lstrip("- ").strip() or lbl
                    for lbl in bucket_labels
                ]
                bucket_embs = await local_perception.embed_texts(bucket_texts, is_query=False)
                if bucket_embs is not None and len(bucket_embs) == len(bucket_labels):
                    bucket_embeddings = {
                        lbl: tuple(vec) for lbl, vec in zip(bucket_labels, bucket_embs, strict=True)
                    }
            sticker_ocr_cache = getattr(b, "sticker_ocr_cache", None)
            if sticker_ocr_cache is not None:
                ocr_texts_map = sticker_ocr_cache.get_all_texts()
                if ocr_texts_map:
                    rel_paths = list(ocr_texts_map.keys())
                    st_texts = [ocr_texts_map[path] for path in rel_paths]
                    st_embs = await local_perception.embed_texts(st_texts, is_query=False)
                    if st_embs is not None and len(st_embs) == len(rel_paths):
                        sticker_embeddings = {
                            rel_path: tuple(vec)
                            for rel_path, vec in zip(rel_paths, st_embs, strict=True)
                        }

        is_question_mode = bool(
            frame.is_direct
            and (
                b._is_question_mode(frame.clean_text)
                or bool(raw_self_knowledge)
                or bool(changelog_context)
            )
        )
        allow_tools = bool(
            frame.is_direct
            and not suppress_casual_extras
            and (b.cfg.enable_ai_action_tools or b.cfg.enable_memory_pull_tools)
        )

        wake_hint = (
            self._runtime_ctx.lifecycle.peek_wake_hint()
            if (frame.is_private and not is_public_scope)
            else ""
        )

        # 仅主人私聊且非公域开启时在内存推进候选 8 维情绪味道（绝不在此处写盘，仅在 SendStatus.SENT 后落盘）
        candidate_affect_snapshot: FlavorStateSnapshot | None = None
        if frame.is_owner_dm and not is_public_scope and b.cfg.enable_affect_flavors:
            try:
                affect_now_ts = int(burst_signal.now_ts)
                current_affect = b.state_engine.get_affect_flavors()
                prototype_matches: Sequence[Any] = ()
                if local_perception is not None:
                    text_matcher = getattr(local_perception, "text_matcher", None)
                    if text_matcher is not None:
                        try:
                            prototype_matches = await text_matcher.match_prototypes(
                                frame.clean_text,
                                AFFECT_PROTOTYPE_ANCHORS,
                            )
                        except Exception as exc:
                            logger.debug(
                                "情绪原型匹配异常，回退词面规则: %s",
                                type(exc).__name__,
                            )
                            prototype_matches = ()
                sleep_hours = getattr(
                    getattr(b.state_engine, "knobs", None),
                    "sleep_hours",
                    (0, 0),
                )
                in_sleep = is_in_sleep_hours(burst_signal.resolved_hour(), sleep_hours)
                stimuli = extract_affect_stimuli(
                    frame.clean_text,
                    prototype_matches=prototype_matches,
                    is_owner_dm=True,
                    in_sleep_hours=in_sleep,
                    frame_confidence=frame.confidence,
                )
                candidate_affect_snapshot = apply_affect_stimuli(
                    current_affect,
                    stimuli,
                    now_ts=affect_now_ts,
                    in_sleep_hours=in_sleep,
                    offline_gap_detected=self._runtime_ctx.lifecycle.offline_gap_detected,
                    habituation_window_seconds=b.cfg.affect_flavors_habituation_window_seconds,
                    low_confidence_threshold=b.cfg.affect_flavors_low_confidence_threshold,
                    owner_message_text=frame.clean_text,
                    is_owner_turn=True,
                )
            except Exception as exc:
                logger.debug("8维情绪味道内存推演异常（已静默降级）: %s", type(exc).__name__)
                candidate_affect_snapshot = None

        # 仅非公域且开启时执行 0-Token 规则触发自动联网搜索（失败/不支持通道静默降级）
        web_search_context = ""
        auto_web_search = getattr(b, "auto_web_search", None)
        if not is_public_scope and b.cfg.enable_auto_web_search and auto_web_search is not None:
            try:
                search_res = await auto_web_search.maybe_search(
                    frame.clean_text,
                    scope=frame.scope,
                    channel_profile=frame.channel_profile,
                    is_direct=frame.is_direct,
                    has_skill_mode=bool(
                        skill_injection
                        and (
                            skill_injection.context_block
                            or skill_injection.disable_stickers_and_tools
                        )
                    ),
                    is_self_or_changelog_query=bool(raw_self_knowledge or changelog_context),
                    current_sender_is_owner=frame.current_sender_is_owner,
                )
                if search_res.triggered and search_res.context_block:
                    web_search_context = search_res.context_block
            except Exception as exc:
                logger.debug("自动联网搜索异常（已静默降级）: %s", type(exc).__name__)
                web_search_context = ""

        cognition = CognitionSnapshot(
            burst_signal=burst_signal,
            state_snapshot=state_snapshot,
            tone_cue=tone_cue_result.synthesized_tone_cue,
            tone_cue_result=tone_cue_result,
            relevant_timeline=relevant_timeline,
            skill_context=(skill_injection.context_block if skill_injection else ""),
            skill_guidance=(skill_injection.length_guidance if skill_injection else ""),
            skill_temperature=(skill_injection.temperature if skill_injection else None),
            skill_min_output_tokens=(
                skill_injection.min_max_output_tokens if skill_injection else 0
            ),
            suppress_casual_extras=suppress_casual_extras,
            skill_disables_split=skill_disables_split,
            lore_context=lore_context,
            meme_context=meme_context,
            changelog_context=changelog_context,
            self_knowledge_context=self_knowledge_context,
            is_question_mode=is_question_mode,
            allow_pass=allow_pass,
            allow_tools=allow_tools,
            wake_hint=wake_hint,
        )
        self._track_stage_deep_memories(
            self._deduped_deep_memories_by_cognition,
            cognition,
            deduped_deep_memories,
        )
        if bucket_embeddings is not None or sticker_embeddings is not None:
            self._track_sticker_vectors_for_cognition(
                self._sticker_vectors_by_cognition,
                cognition,
                bucket_embeddings,
                sticker_embeddings,
            )
        if candidate_affect_snapshot is not None or web_search_context:
            self._track_affect_and_search_for_cognition(
                self._affect_and_search_by_cognition,
                cognition,
                candidate_affect_snapshot,
                web_search_context,
            )
        return cognition

    def _plan_expression(
        self,
        frame: PerceptionFrame,
        cognition: CognitionSnapshot,
    ) -> ExpressionPlan:
        """阶段 ③（表达规划）：准备纯值输入并交由无状态纯函数 `ExpressionPlanner` 产出不可变 `ExpressionPlan`（Gate 1）。"""
        b = self._brain
        session_id = frame.scope.session_id
        is_public_scope = bool(
            frame.is_public_channel
            or frame.channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
            or frame.memory_snapshot.read_scope is MemoryReadScope.PUBLIC_READONLY
        )
        slim_prompt = str(getattr(b.cfg, "prompt_profile", "full")).lower() == "slim"

        somatic_cue = derive_somatic_cue(cognition.state_snapshot, slim_prompt=slim_prompt)
        if cognition.tone_cue_result is not None:
            if slim_prompt:
                rendered_base_tail = b.dialogue_renderer.render_dynamic_tail(
                    cognition.tone_cue_result,
                    cast(Any, cognition.relevant_timeline),
                    is_public_channel=is_public_scope,
                    slim=True,
                    somatic_cue=somatic_cue,
                )
            else:
                rendered_base_tail = b.dialogue_renderer.render_dynamic_tail(
                    cognition.tone_cue_result,
                    cast(Any, cognition.relevant_timeline),
                    is_public_channel=is_public_scope,
                    include_recent_memory=bool(cognition.relevant_timeline),
                )
        else:
            rendered_base_tail = cognition.tone_cue

        anti_repeat_enabled = bool(b.cfg.enable_reply_anti_repeat) or not slim_prompt
        anti_repeat_hint = (
            build_anti_repetition_hint(
                cast(Any, frame.recent_messages),
                scan_limit=b.cfg.reply_anti_repeat_window,
            )
            if anti_repeat_enabled
            else ""
        )
        if is_public_scope:
            candidate_deep_memories: tuple[DeepMemory, ...] = ()
            living_memory_tail = ""
        else:
            tracked_deep = self._consume_stage_deep_memories(
                self._deduped_deep_memories_by_cognition,
                cognition,
            )
            effective_deep = (
                tracked_deep if tracked_deep is not None else frame.memory_snapshot.deep_memories
            )
            candidate_deep_memories = tuple(effective_deep[:MAX_INJECTED_DEEP_MEMORIES])
            deduped_memory_snapshot = replace(
                frame.memory_snapshot,
                deep_memories=candidate_deep_memories,
            )
            living_memory_tail = render_living_memory_tail(cast(Any, deduped_memory_snapshot))

        bucket_embeddings, sticker_embeddings = self._consume_sticker_vectors_for_cognition(
            self._sticker_vectors_by_cognition,
            cognition,
        )
        candidate_affect_snapshot, web_search_context = (
            self._consume_affect_and_search_for_cognition(
                self._affect_and_search_by_cognition,
                cognition,
            )
        )
        affect_bundle: AffectExpressionBundle | None = None
        if (
            frame.is_owner_dm
            and not is_public_scope
            and b.cfg.enable_affect_flavors
            and candidate_affect_snapshot is not None
        ):
            tone_level = (
                cognition.tone_cue_result.level if cognition.tone_cue_result is not None else "P7"
            )
            affect_bundle = render_affect_expression(
                candidate_affect_snapshot,
                tone_cue_level=tone_level,
                owner_message_chars=len(frame.clean_text),
                last_cue_id=self._last_affect_cue_id,
                cue_overrides=getattr(b.state_engine, "cue_overrides", None),
            )

        if (
            is_public_scope
            or cognition.suppress_casual_extras
            or not frame.channel_profile.supports_stickers
        ):
            candidate_stickers: list[str] = []
        else:
            candidate_stickers = b._roll_available_stickers(session_id)
            # 规则触发桶（晚安/冷热/红包等）独立于普通随机概率，只要未禁发图即按语境直接激活
            if b.cfg.sticker_reply_probability > 0:
                for rb in b.stickers.match_rule_bucket_labels(frame.query_text):
                    if rb not in candidate_stickers:
                        candidate_stickers.append(rb)
        if candidate_stickers and b.cfg.enable_reply_anti_repeat:
            candidate_stickers = filter_recent_stickers(
                candidate_stickers,
                cast(Any, frame.recent_messages),
                recent_categories=self._recent_stickers.get(session_id, ()),
                window=3,
            )
        if candidate_stickers and not is_public_scope and bucket_embeddings:
            candidate_stickers = b.stickers.rank_candidates_semantically(
                candidate_stickers,
                query_embedding=_extract_query_embedding(frame),
                bucket_embeddings=bucket_embeddings,
            )
        if (
            candidate_stickers
            and frame.is_owner_dm
            and not is_public_scope
            and affect_bundle is not None
            and affect_bundle.sticker_bucket_bias
        ):
            candidate_stickers = b.stickers.apply_affect_bucket_bias(
                candidate_stickers,
                affect_bundle.sticker_bucket_bias,
            )

        rolled_catchphrase = (
            None
            if (is_public_scope or cognition.suppress_casual_extras or cognition.is_question_mode)
            else b.catchphrases.roll_catchphrase(session_id, b.cfg.catchphrase_probability)
        )
        catchphrase_hint = rolled_catchphrase.format_hint() if rolled_catchphrase else ""

        plan = self._expression_planner.plan(
            frame,
            cognition,
            slim_prompt=slim_prompt,
            rendered_base_tail=rendered_base_tail,
            anti_repeat_hint=anti_repeat_hint,
            living_memory_tail=living_memory_tail,
            available_stickers=candidate_stickers,
            catchphrase_hint=catchphrase_hint,
            affect_bundle=affect_bundle,
            base_thinking_level=b.cfg.gemini_thinking_level,
            enable_adaptive_thinking=b.cfg.enable_adaptive_thinking,
            is_direct=frame.is_direct,
            is_question_mode=cognition.is_question_mode,
        )
        if not is_public_scope:
            actually_injected = self._resolve_actually_injected_deep_memories(
                candidate_deep_memories,
                plan.dynamic_tail_cue,
            )
            self._track_stage_deep_memories(
                self._injected_deep_memories_by_plan,
                plan,
                actually_injected,
            )
            if sticker_embeddings is not None:
                self._track_sticker_vectors_for_plan(
                    self._sticker_vectors_by_plan,
                    plan,
                    sticker_embeddings,
                )
            if candidate_affect_snapshot is not None or web_search_context:
                self._track_affect_and_search_for_plan(
                    self._affect_and_search_by_plan,
                    plan,
                    candidate_affect_snapshot,
                    web_search_context,
                    (affect_bundle.cue_id if affect_bundle is not None else ""),
                )
        return plan

    async def _execute_expression_plan(
        self,
        frame: PerceptionFrame,
        cognition: CognitionSnapshot,
        plan: ExpressionPlan,
        *,
        adapter: ChannelAdapter,
        items: list[_PendingMessageItem] | None = None,
        entry_generation: int | None = None,
    ) -> ExecutionGuardResult:
        """阶段 ④（模型与执行）：执行 Gate 2 二次公域门禁校验，再组装模型请求、处理工具回合、PublishGate、派发与遥测。"""
        b = self._brain
        session_id = frame.scope.session_id
        planned_injected_deep = self._consume_stage_deep_memories(
            self._injected_deep_memories_by_plan,
            plan,
        )
        sticker_embeddings = self._consume_sticker_vectors_for_plan(
            self._sticker_vectors_by_plan,
            plan,
        )
        candidate_affect_snapshot, web_search_context, planned_affect_cue_id = (
            self._consume_affect_and_search_for_plan(
                self._affect_and_search_by_plan,
                plan,
            )
        )
        is_public_scope = bool(
            frame.is_public_channel
            or adapter.capabilities.is_public_channel
            or frame.channel_profile.memory_read_scope is MemoryReadScope.PUBLIC_READONLY
            or frame.memory_snapshot.read_scope is MemoryReadScope.PUBLIC_READONLY
        )
        if is_public_scope:
            candidate_affect_snapshot = None
            web_search_context = ""
            planned_affect_cue_id = ""
        slim_prompt = str(getattr(b.cfg, "prompt_profile", "full")).lower() == "slim"

        # 第二道公域硬门禁（Gate 2）：组装模型请求前对照权威 SessionScope 复核并剥离绕过规划器的私域/思考提示
        guard_result = guard_expression_plan_for_execution(
            plan,
            scope=frame.scope,
            channel_profile=frame.channel_profile,
            is_owner_dm=frame.is_owner_dm,
            base_thinking_level=b.cfg.gemini_thinking_level,
        )
        if guard_result.violated:
            logger.warning(
                "%s",
                guard_result.format_sanitized_warning(session_id=session_id),
            )
        if guard_result.is_public_channel:
            candidate_affect_snapshot = None
            web_search_context = ""
            planned_affect_cue_id = ""
        effective_plan = guard_result.plan

        resolved_items = (
            items
            if items is not None
            else [
                _PendingMessageItem(
                    adapter=adapter,
                    platform=frame.scope.platform,
                    session_id=session_id,
                    target_id=frame.scope.target_id,
                    is_private=frame.is_private,
                    user_id=frame.primary_user_id,
                    self_id=frame.self_id,
                    message_id=frame.reply_target_msg_id,
                    nickname=frame.primary_nickname,
                    display_content=frame.clean_text,
                    image_urls=[],
                    reply_message_id=None,
                    row_id=0,
                    is_direct=frame.is_direct,
                    received_at=frame.started_at,
                    is_followup=frame.is_followup,
                    at_user_ids=list(frame.at_user_ids),
                )
            ]
        )
        summary = _BurstSummary(
            unique_senders=list(frame.unique_senders),
            current_sender=frame.burst_sender,
            current_content=frame.clean_text,
            reply_target_msg_id=frame.reply_target_msg_id,
        )

        ai_tool_decls = (
            b.actions.get_ai_tool_declarations()
            if (cognition.allow_tools and not is_public_scope)
            else []
        )
        ocr_outbound_appendix = str(frame.sensor_signals.get("ocr_outbound_appendix") or "").strip()
        if ocr_outbound_appendix and frame.clean_text:
            outbound_current_content = f"{frame.clean_text}\n\n{ocr_outbound_appendix}"
        else:
            outbound_current_content = ocr_outbound_appendix or frame.clean_text

        native_contents: list[dict[str, Any]] | None = None
        if b.cfg.enable_native_multiturn:
            media_parts = [
                {
                    "inlineData": {
                        "mimeType": img.mime_type,
                        "data": base64.b64encode(img.data).decode("ascii"),
                    }
                }
                for img in frame.prepared_images
            ]
            owner_qq = next(iter(b.cfg.owner_users), "") if b.cfg.owner_users else ""
            native_contents = build_native_multiturn_contents(
                frame.recent_messages,
                {
                    "created_at": int(time.time()),
                    "user_id": frame.primary_user_id,
                    "nickname": frame.primary_nickname,
                    "content": outbound_current_content,
                },
                current_time_str=datetime.now().strftime("%Y-%m-%d %H:%M"),
                owner_qq=str(owner_qq),
                media_parts=media_parts,
                slim=slim_prompt,
            )

        turn_id = uuid.uuid4().hex
        tool_executor = None
        if b.cfg.enable_memory_pull_tools and ai_tool_decls:
            from actions import MEMORY_RECALL_TOOL_NAMES

            tool_ctx = b._build_action_context(
                adapter,
                platform=frame.scope.platform,
                session_id=session_id,
                target_id=frame.scope.target_id,
                user_id=frame.primary_user_id,
                self_id=frame.self_id,
                text=frame.clean_text,
                is_private=frame.is_private,
                at_user_ids=list(frame.at_user_ids),
                is_at_bot=frame.is_direct,
                has_images=bool(frame.prepared_images),
                is_direct_signal=frame.is_direct,
            )
            filtered_target_uids = tuple(
                dict.fromkeys(uid for uid in frame.at_user_ids if uid and uid != frame.self_id)
            )

            async def _execute_pull_tool(call: Any) -> dict[str, Any] | None:
                if call.name not in MEMORY_RECALL_TOOL_NAMES:
                    return {"_defer": True}
                guard = getattr(b, "execution_guard", None)
                if guard is None:
                    return {"ok": False, "error": "execution_guard_unavailable"}
                req = guard.build_request(
                    tool_name=call.name,
                    args=call.args,
                    scope=frame.scope,
                    channel_profile=frame.channel_profile,
                    actor_user_id=frame.primary_user_id,
                    target_session_id=session_id,
                    target_user_ids=filtered_target_uids,
                )
                exec_res = await guard.execute(
                    req,
                    executor=b.actions,
                    ctx=tool_ctx,
                    turn_id=turn_id,
                    self_id=frame.self_id,
                )
                if exec_res.ok and isinstance(exec_res.value, dict):
                    return exec_res.value
                return {"ok": False, "error": exec_res.error or "execution_guard_denied"}

            tool_executor = _execute_pull_tool

        available_stickers_list = list(effective_plan.available_stickers)
        lifecycle = self._runtime_ctx.lifecycle
        effective_entry_gen = (
            lifecycle.wake_generation if entry_generation is None else entry_generation
        )
        if lifecycle.wake_generation != effective_entry_gen:
            logger.info("[%s] 执行模型前唤醒代次已切换，丢弃过时批次", session_id)
            return guard_result

        with lifecycle.track_pre_dispatch_task():
            reply_result = await b.llm.chat_reply_with_tools(
                recent_messages=cast(Any, list(frame.recent_messages)),
                current_sender=frame.burst_sender,
                current_content=outbound_current_content,
                current_sender_is_owner=frame.current_sender_is_owner,
                speaker_cards=frame.speaker_cards,
                skill_context=cognition.skill_context,
                skill_guidance=effective_plan.effective_skill_guidance,
                skill_temperature=cognition.skill_temperature,
                skill_min_output_tokens=cognition.skill_min_output_tokens,
                meme_context=cognition.meme_context,
                images=list(frame.prepared_images),
                quoted_context=frame.quoted_text,
                profiles=cast(Any, list(frame.memory_snapshot.profiles)),
                relations=cast(Any, list(frame.memory_snapshot.relations)),
                is_direct=frame.is_direct,
                is_private=frame.is_private,
                allow_pass=effective_plan.allow_pass,
                available_stickers=available_stickers_list,
                catchphrase_hint=effective_plan.catchphrase_hint,
                attention_context_block=frame.attention_context_block,
                owner_memory_context=frame.memory_snapshot.owner_memory_context,
                changelog_context=cognition.changelog_context,
                self_knowledge_context=cognition.self_knowledge_context,
                is_question_mode=effective_plan.is_question_mode,
                system_instruction_override=b.fixed_system_prefix,
                dynamic_tail_cue=effective_plan.dynamic_tail_cue,
                function_declarations=cast(Any, ai_tool_decls),
                native_contents=native_contents,
                tool_executor=tool_executor,
                max_tool_rounds=2,
                session_id=session_id,
                should_notify_error=lambda: lifecycle.wake_generation == effective_entry_gen,
                thinking_level_override=effective_plan.thinking_level,
                affect_length_guidance=effective_plan.affect_length_guidance,
                affect_max_output_tokens=effective_plan.affect_max_output_tokens,
                web_search_context=web_search_context,
            )

        if lifecycle.wake_generation != effective_entry_gen:
            logger.info("[%s] LLM 回复完成但唤醒代次已过期，静默丢弃", session_id)
            return guard_result

        if reply_result.budget_blocked_reason:
            logger.info(
                "[%s] 本轮回复触发 Token 预算门禁（reason=%s），跳过发送与记忆/冷却更新",
                session_id,
                reply_result.budget_blocked_reason,
            )
            return guard_result

        if reply_result.failed:
            # 结构化失败出口：仅非随机插话（直呼/私聊）走纯瞬态发送，物理绕过记忆/情绪/拆泡/表情包/计数/冷却
            if (frame.is_direct or frame.is_private) and reply_result.error_fallback_text.strip():
                await self._send_transient_failure_fallback(
                    adapter=adapter,
                    session_id=session_id,
                    target_id=frame.scope.target_id,
                    text=reply_result.error_fallback_text.strip(),
                    is_private=frame.is_private,
                    reply_message_id=(
                        frame.reply_target_msg_id
                        if (not frame.is_private and frame.is_direct)
                        else None
                    ),
                )
            return guard_result

        # 仅在非公域渠道且确认实际注入最终 dynamic_tail_cue 后递增深层记忆召回计数
        if not is_public_scope and not guard_result.is_public_channel:
            recall_candidates = (
                planned_injected_deep
                if planned_injected_deep is not None
                else frame.memory_snapshot.deep_memories[:MAX_INJECTED_DEEP_MEMORIES]
            )
            confirmed_injected = self._resolve_actually_injected_deep_memories(
                recall_candidates,
                effective_plan.dynamic_tail_cue,
            )
            self._record_injected_deep_memory_recalls(confirmed_injected)

        if await b._try_execute_tool_calls(
            adapter=adapter,
            reply_result=reply_result,
            items=resolved_items,
            current_content=frame.clean_text,
            is_direct=frame.is_direct,
            is_private=frame.is_private,
            is_followup=frame.is_followup,
            has_images=bool(frame.prepared_images),
            started_at=frame.started_at,
            turn_id=turn_id,
        ):
            self._record_flush_telemetry(
                session_id=session_id,
                channel_profile=frame.channel_profile,
                state_snapshot=cognition.state_snapshot,
                current_content=frame.clean_text,
                replied=True,
            )
            return guard_result

        llm_tail = ""
        if reply_result.thinking_level and reply_result.latency_sec > 0:
            if reply_result.thinking_tokens:
                llm_tail = f"({reply_result.thinking_level} {reply_result.latency_sec:.1f}s · Token: {reply_result.thinking_tokens})"
            else:
                llm_tail = f"({reply_result.thinking_level} {reply_result.latency_sec:.1f}s)"

        wake_hint_used = bool(
            cognition.wake_hint
            and frame.is_private
            and not is_public_scope
            and cognition.wake_hint in effective_plan.dynamic_tail_cue
        )
        replied = await self.deliver_reply_and_record(
            adapter=adapter,
            session_id=session_id,
            items=resolved_items,
            summary=summary,
            raw_reply=reply_result.text,
            available_stickers=available_stickers_list,
            skill_injection=None,
            skill_disables_split=cognition.skill_disables_split,
            allow_pass=effective_plan.allow_pass,
            is_direct=frame.is_direct,
            is_private=frame.is_private,
            is_followup=frame.is_followup,
            started_at=frame.started_at,
            llm_tail=llm_tail,
            query_embedding=(None if is_public_scope else _extract_query_embedding(frame)),
            sticker_embeddings=(None if is_public_scope else sticker_embeddings),
            wake_hint_used=wake_hint_used,
            entry_generation=effective_entry_gen,
            affect_disables_split=effective_plan.affect_disables_split,
            bubble_delay_scale=effective_plan.bubble_delay_scale,
            affect_snapshot_to_persist=(
                candidate_affect_snapshot
                if (
                    frame.is_owner_dm and not is_public_scope and not guard_result.is_public_channel
                )
                else None
            ),
            affect_cue_id=planned_affect_cue_id,
        )
        self._record_flush_telemetry(
            session_id=session_id,
            channel_profile=frame.channel_profile,
            state_snapshot=cognition.state_snapshot,
            current_content=frame.clean_text,
            replied=replied,
        )
        return guard_result

    async def flush_burst(
        self,
        session_id: SessionId,
        items: list[_PendingMessageItem],
    ) -> None:
        b = self._brain
        if not items or session_id in self._runtime_ctx.muted_sessions:
            return

        adapter = items[-1].adapter
        lifecycle = self._runtime_ctx.lifecycle
        entry_gen = lifecycle.wake_generation
        try:
            async with b._get_session_lock(session_id):
                if lifecycle.wake_generation != entry_gen:
                    logger.info("[%s] 等锁期间唤醒代次已切换，丢弃过时批次", session_id)
                    return
                frame = await self._perceive_burst(session_id, items)
                cognition = await self._evolve_cognition(frame, adapter=adapter)
                plan = self._plan_expression(frame, cognition)
                await self._execute_expression_plan(
                    frame,
                    cognition,
                    plan,
                    adapter=adapter,
                    items=items,
                    entry_generation=entry_gen,
                )
        except asyncio.CancelledError:
            if lifecycle.wake_generation != entry_gen:
                logger.info("[%s] 在途生成因系统唤醒代次切换已取消并静默丢弃", session_id)
                return
            raise
