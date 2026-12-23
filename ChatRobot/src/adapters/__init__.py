"""多平台外设适配器包（当前内置 QQ NapCat OneBot v11，后续可平级新增 B站/微信/Discord/Telegram）。"""

from adapters.base import IncomingMessage, PlatformAdapter
from adapters.napcat import NapCatAdapter
from adapters.napcat_parser import (
    ParsedGroupMessage,
    ParsedPrivateMessage,
    parse_group_message_event,
    parse_private_message_event,
    parse_segments,
)

__all__ = [
    "IncomingMessage",
    "NapCatAdapter",
    "ParsedGroupMessage",
    "ParsedPrivateMessage",
    "PlatformAdapter",
    "parse_group_message_event",
    "parse_private_message_event",
    "parse_segments",
]
