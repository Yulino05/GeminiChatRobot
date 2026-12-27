"""Modular QQ adapter and its explicit construction and rollback entry points."""

from .adapter import QQAdapter
from .factory import QQAdapterFactory, build_qq_adapter, rollback_qq_adapter

__all__ = [
    "QQAdapter",
    "QQAdapterFactory",
    "build_qq_adapter",
    "rollback_qq_adapter",
]
