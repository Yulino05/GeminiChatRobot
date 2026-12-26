"""回复上下文的纯计算构建器。

本模块只处理历史内容折叠、动态尾部文本和反重复候选筛选，不访问
``BotBrain``、网络、数据库或平台适配器。运行期编排仍由
``core.reply_pipeline.ReplyPipeline`` 负责。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from core.memory import StoredMessage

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


def memory_event_is_related(query_text: str, summary: str) -> bool:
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


def strip_orphan_backticks(text: str) -> str:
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
    连续机器人消息会合并为换行文本。含静默标记的机器人历史整条丢弃。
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
            final_parts.append(dict(media))
    return grouped


def extract_reply_opener(text: str) -> str:
    """剥离表情标签与前导标点，提取首句短起手词。"""
    cleaned = _BRACKET_TAG_RE.sub("", text or "").strip()
    if not cleaned:
        return ""
    first_line = next((line.strip() for line in cleaned.splitlines() if line.strip()), "")
    first_line = first_line.lstrip(_LEADING_STRIP_CHARS)
    if not first_line:
        return ""
    match = _OPENER_DELIM_RE.search(first_line)
    if match and 1 <= match.start() <= 5:
        return first_line[: match.start()]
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
    """扫描近期机器人回复，生成起手词与句尾语气词避重提示。"""
    limit = max(1, int(scan_limit))
    bot_msgs = [message for message in recent_messages if message.role == "assistant" and (message.content or "").strip()][-limit:]
    if not bot_msgs:
        return ""

    openers: list[str] = []
    seen: set[str] = set()
    for message in reversed(bot_msgs):
        opener = extract_reply_opener(message.content)
        if opener and opener not in seen:
            seen.add(opener)
            openers.append(opener)
        if len(openers) >= 4:
            break

    parts: list[str] = []
    if openers:
        parts.append(
            f"近期已用过开头「{'、'.join(openers)}」，本轮换个完全不同的自然起手方式，直接说事别套感叹词"
        )
    if len(bot_msgs) >= 3 and all(_ends_with_tail_tone(message.content) for message in bot_msgs[-3:]):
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
    """过滤当前会话最近几轮已发过的表情包标签，空结果安全回退原池。"""
    candidate_list = list(candidates)
    if not candidate_list:
        return []
    recent_window = max(1, int(window))
    blocked: set[str] = {str(category).strip() for category in recent_categories if str(category).strip()}
    bot_messages = [message for message in recent_messages if message.role == "assistant"][-recent_window:]
    for message in bot_messages:
        for tag in _SENT_STICKER_TAG_RE.findall(message.content or ""):
            if tag.strip():
                blocked.add(tag.strip())
    if not blocked:
        return candidate_list
    filtered = [candidate for candidate in candidate_list if candidate not in blocked]
    return filtered if filtered else candidate_list
