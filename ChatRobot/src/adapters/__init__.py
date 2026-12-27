"""多平台外设适配器包（当前内置 QQ 模块化适配器与 B 站适配器，后续可平级扩展其他平台）。"""

from adapters.base import ChannelAdapter, IncomingMessage, PlatformAdapter

__all__ = [
    "BilibiliAdapter",
    "ChannelAdapter",
    "IncomingMessage",
    "PlatformAdapter",
    "QQAdapter",
]


def __getattr__(name: str):
    """懒加载具体平台适配器，避免导入 adapters.common 时拉起 core.brain / integrations。"""
    if name == "QQAdapter":
        from adapters.qq import QQAdapter

        return QQAdapter
    if name == "BilibiliAdapter":
        from adapters.bilibili import BilibiliAdapter

        return BilibiliAdapter
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
