"""Single construction boundary for QQ adapters."""

from __future__ import annotations

from typing import Literal, Protocol

from core.brain import BotBrain
from core.config import Settings
from core.protocol import ChannelAdapter
from integrations.napcat.gateway import NapCatQQGateway, NapCatTransport

from .adapter import QQAdapter

QQAdapterImpl = Literal["modular"]


class QQAdapterFactory(Protocol):
    """Factory protocol reserved for future QQ backend implementations."""

    def build(
        self,
        cfg: Settings,
        brain: BotBrain,
        *,
        impl: QQAdapterImpl,
    ) -> ChannelAdapter: ...


class _DefaultQQAdapterFactory:
    def build(
        self,
        cfg: Settings,
        brain: BotBrain,
        *,
        impl: QQAdapterImpl,
    ) -> ChannelAdapter:
        del impl
        gateway = NapCatQQGateway(NapCatTransport(cfg.napcat_ws_url, cfg.napcat_access_token))
        return QQAdapter(cfg, brain, gateway)


def build_qq_adapter(
    cfg: Settings,
    brain: BotBrain,
    *,
    impl: QQAdapterImpl | None = None,
) -> ChannelAdapter:
    """Build the configured QQ implementation through the single factory boundary."""

    selected = impl or getattr(cfg, "qq_adapter_impl", "modular") or "modular"
    if selected != "modular":
        raise ValueError(f"unsupported QQ adapter implementation: {selected!r}")
    return _DefaultQQAdapterFactory().build(cfg, brain, impl="modular")
