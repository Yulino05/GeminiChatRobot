"""独立桌面陪伴适配器的唯一工厂装配入口（零 `core.brain` 导入）。"""

from __future__ import annotations

from pathlib import Path

from adapters.desktop.adapter import DesktopAdapter
from core.config_values import (
    DESKTOP_BRIDGE_PORT_DEFAULT,
    DesktopBridgeConfig,
    parse_desktop_bridge_port,
    validate_desktop_bridge_host,
)
from core.pipeline.turn_trace import TurnTraceRecorder
from core.protocol import DesktopBridgePorts


def build_desktop_adapter(
    host: DesktopBridgePorts,
    *,
    config: DesktopBridgeConfig,
    runtime_dir: Path,
    discovery_path: Path | None = None,
    doctor_cache_ttl_seconds: float = 30.0,
    bot_name: str = "暮暮",
    owner_nickname: str = "主人",
    boot_id: str | None = None,
    token: str | None = None,
    turn_trace_recorder: TurnTraceRecorder | None = None,
) -> DesktopAdapter:
    """校验本机回环配置并通过单一工厂边界构造 `DesktopAdapter`。"""
    validate_desktop_bridge_host(config.host)
    parse_desktop_bridge_port(config.port, default=DESKTOP_BRIDGE_PORT_DEFAULT)
    return DesktopAdapter(
        host,
        config=config,
        runtime_dir=Path(runtime_dir),
        discovery_path=discovery_path,
        doctor_cache_ttl_seconds=doctor_cache_ttl_seconds,
        bot_name=bot_name,
        owner_nickname=owner_nickname,
        boot_id=boot_id,
        token=token,
        turn_trace_recorder=turn_trace_recorder,
    )
