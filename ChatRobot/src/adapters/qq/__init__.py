"""Modular QQ adapter and its construction entry point."""

from .adapter import QQAdapter
from .factory import QQAdapterFactory, build_qq_adapter

__all__ = [
    "QQAdapter",
    "QQAdapterFactory",
    "build_qq_adapter",
]
