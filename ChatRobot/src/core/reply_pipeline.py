"""连发聚合、上下文拼装、模型回复与多气泡派发管线（从 BotBrain 抽离的协作器）。"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import re
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from core.content_assets import extract_sticker_tag
from core.identifiers import (
    ExternalMessageId,
    SessionId,
    UserId,
    normalize_external_message_id,
)
from core.media import PreparedImage, download_and_prepare_images
from core.memory import StoredMessage
from core.pacing import (
    compute_bubble_typing_delay,
    is_pass_reply,
    split_human_bubbles,
)
from core.persona.state import SATIETY_FULL_THRESHOLD, SATIETY_HUNGRY_THRESHOLD
from core.protocol import IncomingMessage, PlatformAdapter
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
_BRACKET_TAG_RE = re.compile(r"\[(?:sticker|表情|已发图):[^\]]+\]", re.IGNORECASE)
_SENT_STICKER_TAG_RE = re.compile(r"\[已发图:([^\]]+)\]")
_OPENER_DELIM_RE = re.compile(r"[,，!！?？。.~～、…：:；;\s]")
_LEADING_STRIP_CHARS: str = " \t\r\n“”\"'‘’「」『』()（）【】[]…—-·~～!！?？,，.。:：;；"
_TRAILING_PUNCT_STRIP_CHARS: str = " \t\r\n!！?？。.,，…—-”\"'’」』)）"
_TAIL_TONE_CHARS: frozenset[str] = frozenset({"喵", "捏", "~", "～"})
_SILENT_REPLY_MARKERS: tuple[str, ...] = ("[PASS]", "[SKIP]", "静默跳过")
_MEDIA_PLACEHOLDERS: frozenset[str] = frozenset(
    {"[图片/表情包]", "[动画表情]", "[大表情]", "[QQ小黄脸]", "（发了一张表情包）", "[非文本消息]"}
)
_MEMORY_RELATION_STOPWORDS: frozenset[str] = frozenset(
    {"今天", "现在", "这个", "那个", "一下", "出来", "一个", "什么", "怎么", "我们", "你们", "主公", "暮暮"}
)


def _message_value(message: Mapping[str, Any] | object, key: str, default: Any = "") -> Any:
    if isinstance(message, Mapping):
        return message.get(key, default)
    return getattr(message, key, default)


def _raw_identifier(value: Any) -> str:
    text = str(value or "").strip()
    return text.rsplit(":", 1)[-1] if text else ""


def _is_model_history_message(message: Mapping[str, Any] | object) -> bool:
    role = str(_message_value(message, "role", "")).strip().lower()
    return role in {"assistant", "model", "bot"}


def _history_timestamp(message: Mapping[str, Any] | object, fallback: int) -> tuple[int, int]:
    raw_ts = _message_value(message, "created_at", _message_value(message, "timestamp", fallback))
    try:
        return int(raw_ts), fallback
    except (TypeError, ValueError):
        return fallback, fallback


def _history_day_marker(timestamp: int) -> str:
    try:
        return datetime.fromtimestamp(timestamp).strftime("%m-%d")
    except (OverflowError, OSError, ValueError):
        return ""


def _format_native_history_user_line(
    message: Mapping[str, Any] | object,
    *,
    owner_qq: str,
) -> str:
    created_at, _ = _history_timestamp(message, 0)
    try:
        clock = datetime.fromtimestamp(created_at).strftime("%H:%M")
    except (OverflowError, OSError, ValueError):
        clock = "00:00"
    nickname = str(_message_value(message, "nickname", "群友") or "群友").strip()
    uid = _raw_identifier(_message_value(message, "user_id", ""))
    owner_raw = _raw_identifier(owner_qq)
    if owner_raw and uid and uid == owner_raw:
        nickname = f"{nickname}(主公)"
    content = str(_message_value(message, "content", "") or "").strip()
    if not content:
        content = "[图片/表情包]"
    caption = str(_message_value(message, "image_caption", "") or "").strip()
    if caption:
        if content in _MEDIA_PLACEHOLDERS:
            content = f"[图片: {caption}]"
        else:
            content = f"{content} [图片: {caption}]"
    return f"[{clock}] {nickname}: {content}"


def _memory_event_is_related(query_text: str, summary: str) -> bool:
    """用轻量词面交集筛掉与当前消息无关的时间线提示。"""
    query = (query_text or "").strip().lower()
    event = (summary or "").strip().lower()
    if not query or not event:
        return False
    latin_terms = set(re.findall(r"[a-z0-9]{2,}", query))
    cjk_terms = {
        query[i : i + 2]
        for i in range(max(0, len(query) - 1))
        if re.fullmatch(r"[\u4e00-\u9fff]{2}", query[i : i + 2])
    }
    terms = (latin_terms | cjk_terms) - _MEMORY_RELATION_STOPWORDS
    return any(term in event for term in terms if len(term) >= 2)


def _strip_orphan_backticks(text: str) -> str:
    """移除模型偶发输出的孤立反引号，保留成对 Markdown 代码标记。"""
    cleaned = str(text or "")
    cleaned = re.sub(r"(?m)^\s*`{1,3}\s*$", "", cleaned)
    cleaned = re.sub(r"\s+`{1,3}\s*$", "", cleaned)
    return cleaned.strip()


def build_native_multiturn_contents(
    history_messages: list[dict] | Sequence[object],
    trigger_message: dict,
    *,
    current_time_str: str,
    owner_qq: str,
    meme_hints: list[str] | None = None,
    somatic_cue: str | None = None,
    media_parts: list[dict] | None = None,
    slim: bool = False,
) -> list[dict]:
    """将时间正序流水折叠为 Gemini 原生 user/model 交替 contents。

    历史动态内容只出现在最后一条 ``user`` 的尾部。连续 user 消息会合并，
    连续机器人消息（例如拆分气泡）会合并为换行文本。含 ``[PASS]`` 的机器人
    历史整条丢弃，避免把静默标记作为 Few-shot 样本送入模型。
    """

    ordered = sorted(
        list(history_messages or []),
        key=lambda item: _history_timestamp(item, 0),
    )
    grouped: list[dict[str, Any]] = []
    previous_day = ""
    for item in ordered:
        item_timestamp, _ = _history_timestamp(item, 0)
        item_day = _history_day_marker(item_timestamp)
        raw_content = str(_message_value(item, "content", "") or "").strip()
        if _is_model_history_message(item):
            if not raw_content or any(marker in raw_content for marker in _SILENT_REPLY_MARKERS):
                continue
            role = "model"
            text = raw_content
        else:
            role = "user"
            text = _format_native_history_user_line(item, owner_qq=owner_qq)
        if item_day and previous_day and item_day != previous_day and grouped:
            grouped[-1]["parts"][0]["text"] += f"\n--- {item_day} ---"
        if grouped and grouped[-1]["role"] == role:
            grouped[-1]["parts"][0]["text"] += "\n" + text
        else:
            grouped.append({"role": role, "parts": [{"text": text}]})
        if item_day:
            previous_day = item_day

    # Gemini contents 必须从 user 开始。窗口截断后孤立的 model 直接丢弃。
    while grouped and grouped[0]["role"] == "model":
        grouped.pop(0)

    trigger_line = _format_native_history_user_line(trigger_message or {}, owner_qq=owner_qq)
    trigger_timestamp, _ = _history_timestamp(trigger_message or {}, 0)
    trigger_day = _history_day_marker(trigger_timestamp)
    date_separator = (
        f"--- {trigger_day} ---"
        if trigger_day and previous_day and trigger_day != previous_day
        else ""
    )
    tail_lines: list[str] = [f"【当前时间】\n{str(current_time_str or '').strip()}"]
    if not slim:
        tail_lines.append(f"【当前触发消息】\n{trigger_line}")
    hints = [str(h).strip() for h in (meme_hints or []) if str(h).strip()]
    if hints:
        tail_lines.append("【命中的词典提示】\n" + "\n".join(hints))
    cue = str(somatic_cue or "").strip()
    if cue:
        tail_lines.append(cue)
    tail_text = "\n\n".join(tail_lines)

    trigger_prefix = f"\n{date_separator}" if date_separator else ""
    if grouped and grouped[-1]["role"] == "user":
        grouped[-1]["parts"][0]["text"] += trigger_prefix + "\n" + trigger_line + "\n\n" + tail_text
    else:
        grouped.append(
            {
                "role": "user",
                "parts": [{"text": (date_separator + "\n" if date_separator else "") + trigger_line + "\n\n" + tail_text}],
            }
        )

    final_parts = grouped[-1]["parts"]
    for media in media_parts or []:
        if isinstance(media, Mapping):
            # Callers pass the Gemini JSON shape {"inlineData": {...}}. Keep the
            # part untouched so tests and the SDK see the same inlineData payload.
            final_parts.append(dict(media))
    return grouped


def extract_reply_opener(text: str) -> str:
    """剥离表情标签与前导标点，提取首句短起手词（如好家伙/啊这/哟）或前 2~3 字特征。"""
    cleaned = _BRACKET_TAG_RE.sub("", text or "").strip()
    if not cleaned:
        return ""
    first_line = next((ln.strip() for ln in cleaned.splitlines() if ln.strip()), "")
    first_line = first_line.lstrip(_LEADING_STRIP_CHARS)
    if not first_line:
        return ""
    m = _OPENER_DELIM_RE.search(first_line)
    if m and 1 <= m.start() <= 5:
        return first_line[: m.start()]
    return first_line[:3] if len(first_line) >= 3 else first_line


def _ends_with_tail_tone(text: str) -> bool:
    cleaned = _BRACKET_TAG_RE.sub("", text or "").strip()
    if not cleaned:
        return False
    if cleaned[-1] in _TAIL_TONE_CHARS:
        return True
    stripped = cleaned.rstrip(_TRAILING_PUNCT_STRIP_CHARS)
    return bool(stripped) and stripped[-1] in _TAIL_TONE_CHARS


def build_anti_repetition_hint(
    recent_messages: Sequence[StoredMessage],
    *,
    scan_limit: int = 5,
) -> str:
    """0 Token 扫描近期机器人回复，生成起手词与句尾语气词避重提示（仅注入动态尾部）。"""
    limit = max(1, int(scan_limit))
    bot_msgs = [m for m in recent_messages if m.role == "assistant" and (m.content or "").strip()][-limit:]
    if not bot_msgs:
        return ""

    openers: list[str] = []
    seen: set[str] = set()
    for m in reversed(bot_msgs):
        op = extract_reply_opener(m.content)
        if op and op not in seen:
            seen.add(op)
            openers.append(op)
        if len(openers) >= 4:
            break

    parts: list[str] = []
    if openers:
        parts.append(
            f"近期已用过开头「{'、'.join(openers)}」，本轮换个完全不同的自然起手方式，直接说事别套感叹词"
        )
    if len(bot_msgs) >= 3 and all(_ends_with_tail_tone(m.content) for m in bot_msgs[-3:]):
        parts.append("最近连续几句都以「喵/捏/~」收尾，本轮自然说完即可，别再加句尾语气词或波浪号")

    if not parts:
        return ""
    return "[避重] " + "；".join(parts) + "。"


def filter_recent_stickers(
    candidates: Sequence[str],
    recent_messages: Sequence[StoredMessage],
    *,
    recent_categories: Sequence[str] = (),
    window: int = 3,
) -> list[str]:
    """物理过滤当前会话最近 2~3 轮已发过的表情包标签；若过滤后为空则安全回退原池。"""
    cand_list = list(candidates)
    if not cand_list:
        return []
    win = max(1, int(window))
    blocked: set[str] = {str(c).strip() for c in recent_categories if str(c).strip()}
    bot_msgs = [m for m in recent_messages if m.role == "assistant"][-win:]
    for m in bot_msgs:
        for tag in _SENT_STICKER_TAG_RE.findall(m.content or ""):
            if tag.strip():
                blocked.add(tag.strip())
    if not blocked:
        return cand_list
    filtered = [c for c in cand_list if c not in blocked]
    return filtered if filtered else cand_list


@dataclass
class _PendingMessageItem:
    """连发合并缓冲队列中的单条待回复消息快照。"""

    adapter: PlatformAdapter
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

    def __init__(self, brain: BotBrain) -> None:
        self._brain = brain
        self._recent_stickers: dict[SessionId, deque[str]] = {}

    def build_speaker_cards(self, session_id: SessionId, items: list[_PendingMessageItem]) -> str:
        b = self._brain
        lines: list[str] = []
        seen_uids: set[UserId] = set()
        for it in items:
            if it.user_id in seen_uids:
                continue
            seen_uids.add(it.user_id)
            profile = b.memory.get_user_profile(session_id, it.user_id)
            traits = profile.traits if (profile and profile.traits) else "暂无"
            memo = profile.memo if (profile and profile.memo) else "暂无"
            if b._is_owner(it.user_id):
                role_label = "主人"
            elif b._is_admin(it.user_id):
                role_label = "管理员"
            elif it.user_id in b.cfg.bot_peer_users:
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
        adapter: PlatformAdapter,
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
        adapter: PlatformAdapter,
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
            int(b.cfg.context_max_age_hours * 3600)
            if b.cfg.context_max_age_hours > 0
            else None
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

    async def deliver_reply_and_record(
        self,
        *,
        adapter: PlatformAdapter,
        session_id: SessionId,
        items: list[_PendingMessageItem],
        summary: _BurstSummary,
        raw_reply: str,
        available_stickers: list[str],
        skill_injection: SkillPromptInjection | None,
        allow_pass: bool,
        is_direct: bool,
        is_private: bool,
        is_followup: bool,
        started_at: float,
        llm_tail: str = "",
    ) -> None:
        b = self._brain
        last_item = items[-1]
        target_id = last_item.target_id

        raw_reply = _strip_orphan_backticks(raw_reply)
        if allow_pass and is_pass_reply(raw_reply):
            logger.info("[%s] 随机插话命中但 AI 判断无需插嘴 ([PASS])，默默潜水", session_id)
            return

        reply_text, sticker_category = extract_sticker_tag(
            raw_reply, available_stickers, sticker_manager=b.stickers
        )
        sticker_path = b.stickers.pick_sticker(sticker_category) if sticker_category else None

        if not reply_text and (sticker_path is None or not sticker_category):
            if not is_direct and not is_private:
                logger.info("[%s] 随机插话解析结果为空，跳过本次回复", session_id)
                return
            reply_text = "呜喵？"

        disable_split = bool(adapter.capabilities.is_public_channel) or bool(
            skill_injection and skill_injection.disable_bubble_split
        )
        bubbles: list[str] = (
            split_human_bubbles(
                reply_text, max_bubbles=b.cfg.max_reply_bubbles, strip_trailing_period=True
            )
            if (reply_text and b.cfg.split_reply_bubbles and not disable_split)
            else ([reply_text] if reply_text else [])
        )

        await b._wait_reply_delay(started_at, is_followup=is_followup)
        sent_msg_id: ExternalMessageId | None = None
        for idx, bubble in enumerate(bubbles):
            if idx > 0:
                await asyncio.sleep(compute_bubble_typing_delay(bubble))
            msg_id = await b._send_via_adapter_text(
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
            sent_msg_id = sent_msg_id or msg_id

        if sticker_path is not None and sticker_category:
            if bubbles:
                await asyncio.sleep(random.uniform(*_STICKER_SEND_DELAY_RANGE))
            img_msg_id = await b._send_via_adapter_image(
                adapter, target_id=target_id, image_path=sticker_path, is_private=is_private
            )
            if img_msg_id is not None:
                b.stickers.mark_used(session_id, sticker_category)
                buf = self._recent_stickers.setdefault(session_id, deque(maxlen=3))
                buf.append(sticker_category)
            sent_msg_id = sent_msg_id or img_msg_id

        b.cooldown.mark_replied(session_id)
        b.interjection.record_bot_reply(
            session_id,
            is_direct=is_direct,
            active_window=b.cfg.active_chat_window_seconds,
            replied_user_ids=[uid for uid, _ in summary.unique_senders],
        )
        b.actions.notify_bot_replied(session_id)
        if not is_private and not adapter.capabilities.is_public_channel and b.cfg.enable_windowed_listening:
            b.listening_window.renew_direct_if_active(session_id, now_ts=time.time())
        b._reply_count += 1
        if not is_private and b.cfg.bot_peer_users and any(it.user_id in b.cfg.bot_peer_users for it in items):
            rounds, tripped = b.peer_breaker.record_peer_reply(
                session_id, max_rounds=b.cfg.bot_peer_max_rounds, cooldown_seconds=b.cfg.bot_peer_cooldown_seconds
            )
            if tripped:
                logger.info(
                    "[%s] 与友军机器人互聊已达 %d 轮上限，自动进入 %.0fs 互聊冷却",
                    session_id, rounds, b.cfg.bot_peer_cooldown_seconds,
                )

        joined_reply = "\n".join(bubbles)
        log_reply = " / ".join(bubbles) if len(bubbles) > 1 else joined_reply
        if sticker_category and sticker_path is not None:
            log_reply = f"{log_reply} [已发图:{sticker_category}]".strip()
        b.memory.save_message(
            session_id=session_id, message_id=sent_msg_id, user_id=last_item.self_id,
            nickname=b.cfg.bot_name, role="assistant", content=joined_reply or "（发了一张表情包）",
        )
        merged_tag = f"合并{len(items)}条/" if len(items) > 1 else ""
        preview = log_reply.replace("\n", " ")[:_LOG_REPLY_PREVIEW_CHARS]
        mode = "私聊" if is_private else ("直呼" if is_direct else "插话")
        tail_suffix = f" {llm_tail}" if llm_tail else ""
        logger.info("[%s] 回复 %s (%s%s): %s%s", session_id, summary.current_sender, merged_tag, mode, preview, tail_suffix)

    async def flush_burst(
        self,
        session_id: SessionId,
        items: list[_PendingMessageItem],
    ) -> None:
        b = self._brain
        if not items or session_id in b._muted_sessions:
            return

        last_item = items[-1]
        adapter = last_item.adapter
        is_private = last_item.is_private
        is_direct = True if is_private else any(it.is_direct for it in items)
        is_followup = any(it.is_followup for it in items)
        started_at = last_item.received_at

        summary = self.summarize_burst_senders(items)
        speaker_cards = self.build_speaker_cards(session_id, items)

        async with b._get_session_lock(session_id):
            quoted_text, prepared_images, seen_reply_ids = await self.collect_quoted_and_images(
                adapter, session_id, items
            )
            query_text = f"{summary.current_content}\n{quoted_text}".strip()
            recent_without_current, attention_context_block = self.select_context_history(
                session_id=session_id,
                items=items,
                seen_reply_ids=seen_reply_ids,
                query_text=query_text,
                is_direct=is_direct,
                is_private=is_private,
                has_images=bool(prepared_images),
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
                profile_uids = ({it.user_id for it in items} | recent_uids)
            profiles = b.memory.get_profiles_for_users(session_id, list(profile_uids))
            if not is_private:
                # 当前对话对象已在 speaker_cards 展开，群成员档案区只保留其余成员，避免完整重复。
                current_speaker_uids = {it.user_id for it in items}
                profiles = [p for p in profiles if p.user_id not in current_speaker_uids]
            relation_uids = profile_uids
            relations = (
                []
                if is_private or effective_profiles_mode != "full"
                else b.memory.get_relations_for_users(
                    session_id, list(relation_uids), limit=_GROUP_RELATIONS_LIMIT
                )
            )
            owner_memory_context = (
                ""
                if adapter.capabilities.is_public_channel
                else b._build_owner_memory_context(
                    session_id=session_id,
                    dm_peer_user_id=last_item.user_id,
                    is_private=is_private,
                    active_uids=active_uids,
                    query_text=query_text,
                )
            )

            skill_injection = await b.skills.enrich_chat(
                summary.current_content,
                is_direct=is_direct,
                is_private=is_private,
            )
            suppress_casual_extras = bool(
                skill_injection and skill_injection.disable_stickers_and_tools
            )

            recent_human_texts = [
                m.content
                for m in recent_without_current
                if m.role == "user" and (m.content or "").strip()
            ][-_MEME_SCAN_RECENT_MESSAGES:]
            lore_context = ""
            if b.cfg.enable_persona_lore and not suppress_casual_extras and not adapter.capabilities.is_public_channel:
                recent_user_texts = [
                    m.content for m in recent_without_current[-b.cfg.persona_lore_scan_messages:]
                    if m.role == "user"
                ]
                matched_lore = b.persona_lore.match(
                    query_text,
                    recent_user_texts,
                    now_hour=datetime.now().hour,
                    max_items=b.cfg.persona_lore_max_items,
                )
                if matched_lore:
                    lore_context = "【可自然呼应的个人小设定（仅贴合语境时使用）】\n" + "\n".join(
                        f"- {item}" for item in matched_lore
                    )
            session_memes = b.memory.get_session_memes(session_id)
            meme_hits: list[Any] = []
            seen_meme_meanings: set[str] = set()
            for scan_text in [summary.current_content, *recent_human_texts]:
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
            # 合并 Phase 5 自我知识库中的 memes（尊重 deprecated 标记并按标题去重）
            auto_memes = (
                b.knowledge_maintainer.search(
                    query_text,
                    limit=3,
                    include_deprecated=False,
                    category="memes",
                )
                if meme_hits
                else []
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

            burst_signal = b._build_physical_signal(
                session_id=session_id,
                user_id=last_item.user_id,
                text=summary.current_content,
                now_ts=int(time.time()),
                adapter=adapter,
                burst_count=len(items),
                has_images=bool(prepared_images),
                is_reply_or_followup=is_followup,
                is_direct_call=is_direct,
            )
            # 非直呼群聊真正触发插话回复时，结算一次实际互动精力消耗并刷新 last_active_ts
            if not is_direct and not is_private:
                b.state_engine.observe_signal(burst_signal, engaged=True)
            tone_cue = b.state_engine.synthesize_tone_cue(burst_signal)
            recent_timeline = b.memory.timeline.get_recent_events(limit=4)
            recent_event_is_allowed = (not b.cfg.enable_memory_pull_tools) and (
                not recent_without_current
                or any(_memory_event_is_related(summary.current_content, ev.first_person_summary) for ev in recent_timeline)
            )
            relevant_timeline = recent_timeline if recent_event_is_allowed else []
            slim_prompt = str(getattr(b.cfg, "prompt_profile", "full")).lower() == "slim"
            state_snapshot = b.state_engine.get_state()
            somatic_cue = ""
            if slim_prompt:
                if state_snapshot.satiety < SATIETY_HUNGRY_THRESHOLD:
                    somatic_cue = "有点饿"
                elif state_snapshot.satiety >= SATIETY_FULL_THRESHOLD:
                    somatic_cue = "吃撑了"
                elif state_snapshot.activity_mode in {"休眠", "犯困"} or state_snapshot.energy <= 35.0:
                    somatic_cue = "困意明显"
                dynamic_tail_cue = b.dialogue_renderer.render_dynamic_tail(
                    tone_cue,
                    relevant_timeline,
                    is_public_channel=bool(adapter.capabilities.is_public_channel),
                    slim=True,
                    somatic_cue=somatic_cue,
                )
            else:
                dynamic_tail_cue = b.dialogue_renderer.render_dynamic_tail(
                    tone_cue,
                    relevant_timeline,
                    is_public_channel=bool(adapter.capabilities.is_public_channel),
                    include_recent_memory=bool(relevant_timeline),
                )
            anti_repeat_enabled = bool(b.cfg.enable_reply_anti_repeat) or not slim_prompt
            if anti_repeat_enabled:
                anti_repeat_hint = build_anti_repetition_hint(
                    recent_without_current,
                    scan_limit=b.cfg.reply_anti_repeat_window,
                )
                if anti_repeat_hint:
                    dynamic_tail_cue = (
                        f"{dynamic_tail_cue}\n{anti_repeat_hint}"
                        if dynamic_tail_cue
                        else anti_repeat_hint
                    )
            if lore_context:
                dynamic_tail_cue = f"{dynamic_tail_cue}\n{lore_context}" if dynamic_tail_cue else lore_context
            changelog_context = (
                b.changelog.format_for_prompt(limit=_CHANGELOG_PROMPT_LIMIT)
                if (is_direct and b.changelog.is_update_query(query_text))
                else ""
            )
            is_owner_dm_flag = is_private and b._is_owner(last_item.user_id)
            self_knowledge_context = (
                b._build_self_knowledge_context(include_diary=is_owner_dm_flag)
                if (
                    is_direct
                    and not adapter.capabilities.is_public_channel
                    and b._is_self_reflection_query(query_text)
                )
                else ""
            )
            is_question_mode = bool(
                is_direct
                and (
                    b._is_question_mode(summary.current_content)
                    or bool(self_knowledge_context)
                    or bool(changelog_context)
                )
            )

            if suppress_casual_extras or adapter.capabilities.is_public_channel:
                available_stickers: list[str] = []
            else:
                available_stickers = b._roll_available_stickers(session_id)
                # 规则触发桶（晚安/冷热/红包等）独立于普通随机概率，只要未禁发图即按语境直接激活
                if b.cfg.sticker_reply_probability > 0:
                    for rb in b.stickers.match_rule_bucket_labels(query_text):
                        if rb not in available_stickers:
                            available_stickers.append(rb)
            if available_stickers and b.cfg.enable_reply_anti_repeat:
                available_stickers = filter_recent_stickers(
                    available_stickers,
                    recent_without_current,
                    recent_categories=self._recent_stickers.get(session_id, ()),
                    window=3,
                )
            rolled_catchphrase = (
                None
                if (suppress_casual_extras or is_question_mode)
                else b.catchphrases.roll_catchphrase(session_id, b.cfg.catchphrase_probability)
            )
            allow_pass = (
                (not is_private)
                and (not is_direct)
                and (not suppress_casual_extras)
                and b.cfg.allow_ambient_pass
            )
            ai_tool_decls = (
                b.actions.get_ai_tool_declarations()
                if (
                    is_direct
                    and not suppress_casual_extras
                    and not adapter.capabilities.is_public_channel
                    and (b.cfg.enable_ai_action_tools or b.cfg.enable_memory_pull_tools)
                )
                else []
            )
            native_contents: list[dict[str, Any]] | None = None
            if b.cfg.enable_native_multiturn:
                media_parts = [
                    {
                        "inlineData": {
                            "mimeType": img.mime_type,
                            "data": base64.b64encode(img.data).decode("ascii"),
                        }
                    }
                    for img in prepared_images
                ]
                owner_qq = next(iter(b.cfg.owner_users), "") if b.cfg.owner_users else ""
                native_contents = build_native_multiturn_contents(
                    recent_without_current,
                    {
                        "created_at": int(time.time()),
                        "user_id": last_item.user_id,
                        "nickname": last_item.nickname,
                        "content": summary.current_content,
                    },
                    current_time_str=datetime.now().strftime("%Y-%m-%d %H:%M"),
                    owner_qq=str(owner_qq),
                    media_parts=media_parts,
                    slim=slim_prompt,
                )

            tool_executor = None
            if b.cfg.enable_memory_pull_tools and ai_tool_decls:
                from actions import MEMORY_RECALL_TOOL_NAMES

                tool_ctx = b._build_action_context(
                    adapter,
                    platform=last_item.platform,
                    session_id=last_item.session_id,
                    target_id=last_item.target_id,
                    user_id=last_item.user_id,
                    self_id=last_item.self_id,
                    text=summary.current_content,
                    is_private=is_private,
                    at_user_ids=[uid for it in items for uid in it.at_user_ids],
                    is_at_bot=is_direct,
                    has_images=bool(prepared_images),
                    is_direct_signal=is_direct,
                )

                async def _execute_pull_tool(call: Any) -> dict[str, Any] | None:
                    if call.name not in MEMORY_RECALL_TOOL_NAMES:
                        return {"_defer": True}
                    return await b.actions.execute_ai_tool(call.name, call.args, tool_ctx)

                tool_executor = _execute_pull_tool
            effective_skill_guidance = skill_injection.length_guidance if skill_injection else ""
            if adapter.capabilities.is_public_channel:
                public_hint = "当前为公开评论区，请用简短自然的纯文本回复，避免提及求赞、三连、关注、私信、外链或引流词。"
                effective_skill_guidance = (
                    f"{effective_skill_guidance}\n{public_hint}"
                    if effective_skill_guidance
                    else public_hint
                )

            reply_result = await b.llm.chat_reply_with_tools(
                recent_messages=recent_without_current,
                current_sender=summary.current_sender,
                current_content=summary.current_content,
                current_sender_is_owner=b._is_owner(last_item.user_id),
                speaker_cards=speaker_cards,
                skill_context=(skill_injection.context_block if skill_injection else ""),
                skill_guidance=effective_skill_guidance,
                skill_temperature=(skill_injection.temperature if skill_injection else None),
                skill_min_output_tokens=(
                    skill_injection.min_max_output_tokens if skill_injection else 0
                ),
                meme_context=meme_context,
                images=prepared_images,
                quoted_context=quoted_text,
                profiles=profiles,
                relations=relations,
                is_direct=is_direct,
                is_private=is_private,
                allow_pass=allow_pass,
                available_stickers=available_stickers,
                catchphrase_hint=rolled_catchphrase.format_hint() if rolled_catchphrase else "",
                attention_context_block=attention_context_block,
                owner_memory_context=owner_memory_context,
                changelog_context=changelog_context,
                self_knowledge_context=self_knowledge_context,
                is_question_mode=is_question_mode,
                system_instruction_override=b.fixed_system_prefix,
                dynamic_tail_cue=dynamic_tail_cue,
                function_declarations=ai_tool_decls,
                native_contents=native_contents,
                tool_executor=tool_executor,
                max_tool_rounds=2,
                session_id=session_id,
            )

            if await b._try_execute_tool_calls(
                adapter=adapter,
                reply_result=reply_result,
                items=items,
                current_content=summary.current_content,
                is_direct=is_direct,
                is_private=is_private,
                is_followup=is_followup,
                has_images=bool(prepared_images),
                started_at=started_at,
            ):
                return

            llm_tail = ""
            if reply_result.thinking_level and reply_result.latency_sec > 0:
                if reply_result.thinking_tokens:
                    llm_tail = f"({reply_result.thinking_level} {reply_result.latency_sec:.1f}s · Token: {reply_result.thinking_tokens})"
                else:
                    llm_tail = f"({reply_result.thinking_level} {reply_result.latency_sec:.1f}s)"

            await self.deliver_reply_and_record(
                adapter=adapter,
                session_id=session_id,
                items=items,
                summary=summary,
                raw_reply=reply_result.text,
                available_stickers=available_stickers,
                skill_injection=skill_injection,
                allow_pass=allow_pass,
                is_direct=is_direct,
                is_private=is_private,
                is_followup=is_followup,
                started_at=started_at,
                llm_tail=llm_tail,
            )
