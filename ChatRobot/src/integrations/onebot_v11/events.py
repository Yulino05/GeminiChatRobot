"""Small helpers that turn raw OneBot envelopes into protocol DTOs.

This module intentionally stops at the platform envelope.  QQ message
segments are parsed by the adapter compatibility layer during Phase 1.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .protocols import OneBotEvent, OneBotMessage, normalize_onebot_message_id


def _event_type(payload: Mapping[str, Any]) -> str:
    for key in (
        "meta_event_type",
        "message_type",
        "notice_type",
        "request_type",
        "sub_type",
    ):
        value = payload.get(key)
        if value:
            return str(value)
    return ""


def event_from_payload(payload: Mapping[str, Any]) -> OneBotEvent:
    """Create an event DTO while retaining the raw platform payload."""

    post_type = str(payload.get("post_type") or "")
    return OneBotEvent(post_type=post_type, event_type=_event_type(payload), payload=dict(payload))


def message_from_payload(payload: Mapping[str, Any]) -> OneBotMessage:
    """Extract message id, segments, and sender display names from an event."""

    raw_id = normalize_onebot_message_id(payload.get("message_id"))
    sender = payload.get("sender")
    sender_map = sender if isinstance(sender, Mapping) else {}
    nickname = str(sender_map.get("nickname") or "")
    card = str(sender_map.get("card") or "")
    raw_segments = payload.get("message")
    segments: Sequence[Mapping[str, Any]]
    if isinstance(raw_segments, list):
        segments = tuple(
            dict(segment) for segment in raw_segments if isinstance(segment, Mapping)
        )
    else:
        segments = ()
    return OneBotMessage(
        message_id=raw_id or "",
        message_segments=segments,
        raw_message=str(payload.get("raw_message") or ""),
        sender_nickname=nickname,
        sender_card=card,
    )
