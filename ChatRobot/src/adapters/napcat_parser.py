"""Legacy NapCat parser compatibility wrapper.

Pure Array/CQ parsing is delegated to ``integrations.onebot_v11.parser``.
This adapter-boundary module retains the historical DTO names, numeric ID
presentation, session helpers, and ``to_incoming()`` methods.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from core.identifiers import (
    ExternalMessageIdInput,
    SessionId,
    make_session_id,
    make_user_id,
    normalize_external_message_id,
)
from core.protocol import IncomingMessage
from integrations.onebot_v11 import parser as _onebot_parser


def _parse_external_id(value: object) -> ExternalMessageIdInput:
    """Keep the legacy numeric DTO presentation at the adapter boundary."""

    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    normalized = normalize_external_message_id(value)
    if normalized is None:
        return None
    return int(normalized) if normalized.lstrip("-").isdigit() else normalized


@dataclass
class ParsedGroupMessage:
    """Legacy group DTO kept for old imports; parsing delegates to OneBot parser."""

    group_id: int
    user_id: int
    self_id: int
    message_id: ExternalMessageIdInput
    nickname: str
    text: str
    display_content: str
    image_urls: list[str] = field(default_factory=list)
    at_user_ids: list[int] = field(default_factory=list)
    is_at_bot: bool = False
    reply_message_id: ExternalMessageIdInput = None
    created_at: int = field(default_factory=lambda: int(time.time()))

    @property
    def session_id(self) -> SessionId:
        return make_session_id("qq", self.group_id, is_private=False)

    def to_incoming(self) -> IncomingMessage:
        return IncomingMessage(
            platform="qq",
            session_id=self.session_id,
            target_id=str(self.group_id),
            user_id=make_user_id("qq", self.user_id),
            self_id=make_user_id("qq", self.self_id),
            message_id=self.message_id,
            nickname=self.nickname,
            text=self.text,
            display_content=self.display_content,
            is_private=False,
            image_urls=list(self.image_urls),
            at_user_ids=[make_user_id("qq", uid) for uid in self.at_user_ids],
            is_at_bot=self.is_at_bot,
            reply_message_id=self.reply_message_id,
            created_at=self.created_at,
        )


@dataclass
class ParsedPrivateMessage:
    """Legacy private DTO kept for old imports; parsing delegates to OneBot parser."""

    user_id: int
    self_id: int
    message_id: ExternalMessageIdInput
    nickname: str
    text: str
    display_content: str
    image_urls: list[str] = field(default_factory=list)
    reply_message_id: ExternalMessageIdInput = None
    created_at: int = field(default_factory=lambda: int(time.time()))

    @property
    def session_id(self) -> SessionId:
        """私聊统一使用带平台命名空间的会话键 `qq:dm:<user_id>`。"""

        return make_session_id("qq", self.user_id, is_private=True)

    def to_incoming(self) -> IncomingMessage:
        return IncomingMessage(
            platform="qq",
            session_id=self.session_id,
            target_id=str(self.user_id),
            user_id=make_user_id("qq", self.user_id),
            self_id=make_user_id("qq", self.self_id),
            message_id=self.message_id,
            nickname=self.nickname,
            text=self.text,
            display_content=self.display_content,
            is_private=True,
            image_urls=list(self.image_urls),
            at_user_ids=[],
            is_at_bot=True,
            reply_message_id=self.reply_message_id,
            created_at=self.created_at,
        )


def parse_segments(
    segments: Any,
    self_id: int,
    raw_message: str = "",
) -> tuple[str, str, list[str], list[int], bool, ExternalMessageIdInput]:
    """Delegate pure parsing and restore legacy external-ID presentation."""

    parsed = _onebot_parser.parse_segments(
        segments,
        self_id=self_id,
        raw_message=raw_message,
    )
    return (*parsed[:5], _parse_external_id(parsed[5]))


def parse_group_message_event(event: Mapping[str, Any]) -> ParsedGroupMessage:
    """Delegate group parsing while retaining the legacy DTO."""

    parsed = _onebot_parser.parse_group_message_event(event)
    return ParsedGroupMessage(
        group_id=parsed.group_id,
        user_id=parsed.user_id,
        self_id=parsed.self_id,
        message_id=_parse_external_id(parsed.message_id),
        nickname=parsed.nickname,
        text=parsed.text,
        display_content=parsed.display_content,
        image_urls=list(parsed.image_urls),
        at_user_ids=list(parsed.at_user_ids),
        is_at_bot=parsed.is_at_bot,
        reply_message_id=_parse_external_id(parsed.reply_message_id),
        created_at=parsed.created_at,
    )


def parse_private_message_event(event: Mapping[str, Any]) -> ParsedPrivateMessage:
    """Delegate private parsing while retaining the legacy DTO."""

    parsed = _onebot_parser.parse_private_message_event(event)
    return ParsedPrivateMessage(
        user_id=parsed.user_id,
        self_id=parsed.self_id,
        message_id=_parse_external_id(parsed.message_id),
        nickname=parsed.nickname,
        text=parsed.text,
        display_content=parsed.display_content,
        image_urls=list(parsed.image_urls),
        reply_message_id=_parse_external_id(parsed.reply_message_id),
        created_at=parsed.created_at,
    )
