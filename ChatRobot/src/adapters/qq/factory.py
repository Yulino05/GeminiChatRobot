"""Single construction boundary for QQ adapters."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal, Protocol

from core.config import Settings
from core.protocol import AdapterHostPort, ChannelAdapter
from integrations.napcat.gateway import NapCatQQGateway, NapCatTransport

from .adapter import QQAdapter

QQAdapterImpl = Literal["modular"]


class QQAdapterFactory(Protocol):
    """Factory protocol reserved for future QQ backend implementations."""

    def build(
        self,
        cfg: Settings,
        brain: AdapterHostPort,
        *,
        impl: QQAdapterImpl,
        version_label_getter: Callable[[], str] | None = None,
        on_connection_change: Callable[[str, bool], None] | None = None,
    ) -> ChannelAdapter: ...


class _DefaultQQAdapterFactory:
    def build(
        self,
        cfg: Settings,
        brain: AdapterHostPort,
        *,
        impl: QQAdapterImpl,
        version_label_getter: Callable[[], str] | None = None,
        on_connection_change: Callable[[str, bool], None] | None = None,
    ) -> ChannelAdapter:
        del impl
        gateway = NapCatQQGateway(
            NapCatTransport(cfg.napcat_ws_url, cfg.napcat_access_token),
            reconnect_max_backoff_seconds=cfg.napcat_reconnect_max_backoff_seconds,
        )
        return QQAdapter(
            cfg,
            brain,
            gateway,
            version_label_getter=version_label_getter,
            on_connection_change=on_connection_change,
        )


def build_qq_adapter(
    cfg: Settings,
    brain: AdapterHostPort,
    *,
    impl: QQAdapterImpl | None = None,
    version_label_getter: Callable[[], str] | None = None,
    on_connection_change: Callable[[str, bool], None] | None = None,
) -> ChannelAdapter:
    """Build the configured QQ implementation through the single factory boundary."""

    selected = impl or getattr(cfg, "qq_adapter_impl", "modular") or "modular"
    if selected != "modular":
        raise ValueError(f"unsupported QQ adapter implementation: {selected!r}")
    return _DefaultQQAdapterFactory().build(
        cfg,
        brain,
        impl="modular",
        version_label_getter=version_label_getter,
        on_connection_change=on_connection_change,
    )
