"""Pure OneBot v11 Array/CQ message parsing.

The parser returns platform DTOs only.  It does not create ``IncomingMessage``
instances, read application settings, or import ``core``.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .protocols import normalize_onebot_message_id

_CQ_IMAGE_URL_RE = re.compile(r"\[CQ:image,[^\]]*url=([^,\]]+)")
_CQ_AT_RE = re.compile(r"\[CQ:at,qq=(\d+)")
_CQ_REPLY_RE = re.compile(r"\[CQ:reply,id=(-?\d+)")
_CQ_TAG_RE = re.compile(r"\[CQ:[^\]]+\]")


@dataclass(frozen=True, slots=True)
class ParsedGroupEvent:
    """Normalized group message fields before adapter-specific conversion."""

    group_id: int
    user_id: int
    self_id: int
    message_id: str | None
    nickname: str
    text: str
    display_content: str
    image_urls: tuple[str, ...] = ()
    at_user_ids: tuple[int, ...] = ()
    is_at_bot: bool = False
    reply_message_id: str | None = None
    created_at: int = field(default_factory=lambda: int(time.time()))


@dataclass(frozen=True, slots=True)
class ParsedPrivateEvent:
    """Normalized private message fields before adapter-specific conversion."""

    user_id: int
    self_id: int
    message_id: str | None
    nickname: str
    text: str
    display_content: str
    image_urls: tuple[str, ...] = ()
    reply_message_id: str | None = None
    created_at: int = field(default_factory=lambda: int(time.time()))


def _parse_external_id(value: object) -> str | None:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    return normalize_onebot_message_id(value)


def parse_segments(
    segments: Any,
    *,
    self_id: int,
    raw_message: str = "",
) -> tuple[str, str, list[str], list[int], bool, str | None]:
    """Parse OneBot Array segments or a legacy CQ-code string."""

    text_parts: list[str] = []
    display_parts: list[str] = []
    image_urls: list[str] = []
    at_user_ids: list[int] = []
    is_at_bot = False
    reply_message_id: str | None = None

    if isinstance(segments, list):
        for segment in segments:
            if not isinstance(segment, Mapping):
                continue
            segment_type = str(segment.get("type") or "")
            raw_data = segment.get("data")
            data = raw_data if isinstance(raw_data, Mapping) else {}

            if segment_type == "text":
                text = str(data.get("text") or "")
                if text:
                    text_parts.append(text)
                    display_parts.append(text)
            elif segment_type == "at":
                qq_value = str(data.get("qq") or "")
                if qq_value == str(self_id):
                    is_at_bot = True
                elif qq_value.isdigit():
                    user_id = int(qq_value)
                    at_user_ids.append(user_id)
                    display_parts.append(f"@{data.get('name') or qq_value}")
                elif qq_value == "all":
                    display_parts.append("@全体成员")
            elif segment_type == "reply":
                reply_message_id = _parse_external_id(data.get("id"))
            elif segment_type in {"image", "mface"}:
                url = str(data.get("url") or "")
                if not url:
                    file_value = str(data.get("file") or "")
                    if file_value.startswith(("http://", "https://")):
                        url = file_value
                if url:
                    image_urls.append(url)
                default_summary = "[大表情]" if segment_type == "mface" else "[图片/表情包]"
                summary = str(data.get("summary") or "").strip()
                display_parts.append(summary if summary else default_summary)
            elif segment_type == "face":
                display_parts.append("[QQ小黄脸]")
            elif segment_type == "record":
                display_parts.append("[语音消息]")
            elif segment_type == "video":
                display_parts.append("[视频]")
            elif segment_type == "forward":
                display_parts.append("[合并转发聊天记录]")
            elif segment_type == "json":
                display_parts.append("[分享卡片]")
    else:
        raw = str(segments or raw_message or "")
        for match in _CQ_AT_RE.finditer(raw):
            user_id = int(match.group(1))
            if user_id == self_id:
                is_at_bot = True
            else:
                at_user_ids.append(user_id)
        reply_match = _CQ_REPLY_RE.search(raw)
        if reply_match:
            reply_message_id = _parse_external_id(reply_match.group(1))
        for match in _CQ_IMAGE_URL_RE.finditer(raw):
            image_urls.append(match.group(1).replace("&amp;", "&"))
        cleaned = _CQ_TAG_RE.sub("", raw).strip()
        if cleaned:
            text_parts.append(cleaned)
            display_parts.append(cleaned)
        if image_urls:
            display_parts.append("[图片/表情包]")

    plain_text = "".join(text_parts).strip()
    display_content = " ".join(part.strip() for part in display_parts if part.strip()).strip()
    return plain_text, display_content, image_urls, at_user_ids, is_at_bot, reply_message_id


def parse_group_message_event(event: Mapping[str, Any]) -> ParsedGroupEvent:
    """Normalize a OneBot group message event."""

    group_id = int(event["group_id"])
    user_id = int(event["user_id"])
    self_id = int(event.get("self_id", 0))
    sender = event.get("sender")
    sender_map = sender if isinstance(sender, Mapping) else {}
    nickname = str(sender_map.get("card") or sender_map.get("nickname") or user_id).strip()
    text, display, images, at_users, is_at_bot, reply_id = parse_segments(
        event.get("message"),
        self_id=self_id,
        raw_message=str(event.get("raw_message") or ""),
    )
    return ParsedGroupEvent(
        group_id=group_id,
        user_id=user_id,
        self_id=self_id,
        message_id=_parse_external_id(event.get("message_id")),
        nickname=nickname,
        text=text,
        display_content=display,
        image_urls=tuple(images),
        at_user_ids=tuple(at_users),
        is_at_bot=is_at_bot,
        reply_message_id=reply_id,
        created_at=int(event.get("time") or time.time()),
    )


def parse_private_message_event(event: Mapping[str, Any]) -> ParsedPrivateEvent:
    """Normalize a OneBot private message event."""

    user_id = int(event["user_id"])
    self_id = int(event.get("self_id", 0))
    sender = event.get("sender")
    sender_map = sender if isinstance(sender, Mapping) else {}
    nickname = str(sender_map.get("remark") or sender_map.get("nickname") or user_id).strip()
    text, display, images, _, _, reply_id = parse_segments(
        event.get("message"),
        self_id=self_id,
        raw_message=str(event.get("raw_message") or ""),
    )
    return ParsedPrivateEvent(
        user_id=user_id,
        self_id=self_id,
        message_id=_parse_external_id(event.get("message_id")),
        nickname=nickname,
        text=text,
        display_content=display,
        image_urls=tuple(images),
        reply_message_id=reply_id,
        created_at=int(event.get("time") or time.time()),
    )
