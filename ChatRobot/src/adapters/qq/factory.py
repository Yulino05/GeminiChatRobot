"""The single Phase 2 construction and rollback boundary for QQ adapters."""

from __future__ import annotations

import logging
from typing import Literal, Protocol

from adapters.base import PlatformAdapter
from adapters.napcat_legacy import NapCatAdapter
from core.brain import BotBrain
from core.config import Settings
from integrations.napcat.gateway import NapCatQQGateway, NapCatTransport

from .adapter import QQAdapter

logger = logging.getLogger("jiqimao.adapter.qq.factory")
QQAdapterImpl = Literal["legacy", "modular"]


def _ensure_legacy_lifecycle_property() -> None:
    """Expose the public stop state required by the Phase 3 main-process path."""

    if hasattr(NapCatAdapter, "is_stopped"):
        return

    def _is_stopped(adapter: NapCatAdapter) -> bool:
        stop_event = getattr(adapter, "_stop_event", None)
        return bool(stop_event is not None and stop_event.is_set())

    NapCatAdapter.is_stopped = property(_is_stopped)


_ensure_legacy_lifecycle_property()


class QQAdapterFactory(Protocol):
    """Factory protocol used by runtime switching and rollback tests."""

    def build(
        self,
        cfg: Settings,
        brain: BotBrain,
        *,
        impl: QQAdapterImpl,
    ) -> PlatformAdapter: ...


class _DefaultQQAdapterFactory:
    def build(
        self,
        cfg: Settings,
        brain: BotBrain,
        *,
        impl: QQAdapterImpl,
    ) -> PlatformAdapter:
        if impl == "legacy":
            _ensure_legacy_lifecycle_property()
            return NapCatAdapter(cfg, brain)
        gateway = NapCatQQGateway(NapCatTransport(cfg.napcat_ws_url, cfg.napcat_access_token))
        return QQAdapter(cfg, brain, gateway)


def build_qq_adapter(
    cfg: Settings,
    brain: BotBrain,
    *,
    impl: QQAdapterImpl | None = None,
) -> PlatformAdapter:
    """Build the configured QQ implementation through the single factory boundary."""

    selected = impl or getattr(cfg, "qq_adapter_impl", "legacy") or "legacy"
    if selected not in {"legacy", "modular"}:
        raise ValueError(f"unsupported QQ adapter implementation: {selected!r}")
    return _DefaultQQAdapterFactory().build(cfg, brain, impl=selected)


async def rollback_qq_adapter(
    current: PlatformAdapter,
    factory: QQAdapterFactory,
    cfg: Settings,
    brain: BotBrain,
) -> PlatformAdapter:
    """Close the current adapter before rebuilding the retained legacy path.

    This is the supported rollback seam for the compatibility observation
    cycle.  It must remain available until manual approval permits removal of
    the legacy implementation.
    """

    stop_accepting = getattr(current, "stop_accepting", None)
    if callable(stop_accepting):
        await stop_accepting()
    await current.close()
    try:
        return factory.build(cfg, brain, impl="legacy")
    except Exception as legacy_error:
        logger.error("QQ legacy rollback failed: %s", type(legacy_error).__name__)
        try:
            return factory.build(cfg, brain, impl="modular")
        except Exception as modular_error:
            logger.error("QQ modular rebuild failed: %s", type(modular_error).__name__)
            raise
