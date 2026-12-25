"""多平台外设适配器包（当前内置 QQ NapCat OneBot v11，后续可平级新增 B站/微信/Discord/Telegram）。"""

from adapters.base import IncomingMessage, PlatformAdapter
from adapters.napcat_parser import (
    ParsedGroupMessage,
    ParsedPrivateMessage,
    parse_group_message_event,
    parse_private_message_event,
    parse_segments,
)

__all__ = [
    "BilibiliAdapter",
    "IncomingMessage",
    "NapCatAdapter",
    "ParsedGroupMessage",
    "ParsedPrivateMessage",
    "PlatformAdapter",
    "parse_group_message_event",
    "parse_private_message_event",
    "parse_segments",
]


def __getattr__(name: str):
    """懒加载具体平台适配器，避免导入 adapters.common 时拉起 core.brain / integrations 引发循环导入。"""
    if name == "NapCatAdapter":
        from adapters.napcat import NapCatAdapter

        return NapCatAdapter
    if name == "BilibiliAdapter":
        from adapters.bilibili import BilibiliAdapter

        return BilibiliAdapter
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
