"""Compatibility entry point for the legacy NapCat adapter.

The modular QQ adapter lives in :mod:`adapters.qq`.  This module keeps the
historical import path and exposes the legacy implementation for the current
observation period.  Keep this alias for at least one release cycle and do
not remove it without the planned manual rollback review.
"""

from __future__ import annotations

import asyncio as _asyncio

import websockets as _websockets

from adapters.napcat_legacy import NapCatAdapter

# Keep the historical patch targets used by the legacy hardening tests.  Both
# names point to the same module objects used by ``napcat_legacy``.
asyncio = _asyncio
websockets = _websockets

__all__ = ["NapCatAdapter"]
