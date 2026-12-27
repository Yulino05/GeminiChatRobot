"""多平台外设适配器包（当前内置 QQ NapCat OneBot v11，后续可平级新增 B站/微信/Discord/Telegram）。"""

from adapters.base import IncomingMessage, PlatformAdapter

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
    """Lazy-load platform adapters and parser compatibility symbols."""
    if name == "NapCatAdapter":
        # Compatibility export only.  New runtime assembly uses adapters.qq.factory.
        from adapters.napcat import NapCatAdapter

        return NapCatAdapter
    if name in {
        "ParsedGroupMessage",
        "ParsedPrivateMessage",
        "parse_group_message_event",
        "parse_private_message_event",
        "parse_segments",
    }:
        from adapters import napcat_parser

        return getattr(napcat_parser, name)
    if name == "BilibiliAdapter":
        from adapters.bilibili import BilibiliAdapter

        return BilibiliAdapter
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
