"""核心大脑与外设适配器的抽象契约（依赖倒置：core 只依赖此契约，不依赖具体平台）。"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from core.identifiers import (
    ExternalMessageId,
    ExternalMessageIdInput,
    SessionId,
    UserId,
    extract_raw_id,
    make_session_id,
    make_user_id,
    normalize_external_message_id,
)


@dataclass
class IncomingMessage:
    """跨平台统一入站消息模型（session_id 与 user_id 统一采用平台命名空间字符串）。"""

    platform: str
    session_id: SessionId
    target_id: str
    user_id: UserId
    self_id: UserId
    message_id: ExternalMessageIdInput
    nickname: str
    text: str
    display_content: str
    is_private: bool = False
    image_urls: list[str] = field(default_factory=list)
    at_user_ids: list[UserId] = field(default_factory=list)
    is_at_bot: bool = False
    reply_message_id: ExternalMessageIdInput = None
    created_at: int = field(default_factory=lambda: int(time.time()))

    def __post_init__(self) -> None:
        plat = (self.platform or "qq").strip().lower() or "qq"
        self.platform = plat
        self.session_id = make_session_id(plat, self.session_id, is_private=self.is_private)
        self.target_id = extract_raw_id(self.target_id) if self.target_id != "" else extract_raw_id(self.session_id)
        self.user_id = make_user_id(plat, self.user_id)
        self.self_id = make_user_id(plat, self.self_id)
        self.at_user_ids = [make_user_id(plat, uid) for uid in self.at_user_ids]
        self.message_id = normalize_external_message_id(self.message_id)
        self.reply_message_id = normalize_external_message_id(self.reply_message_id)

    @property
    def group_id(self) -> SessionId:
        """群聊/会话键别名（与触发判断、冷却追踪接口统一使用命名空间 SessionId）。"""
        return self.session_id


@dataclass(frozen=True)
class AdapterCapabilities:
    """外设平台能力声明：供状态机、隐私隔离与主动调度层做硬边界判定。"""

    supports_proactive: bool = False
    proactive_window_hours: int | None = None
    supports_markdown: bool = False
    is_public_channel: bool = False


class PlatformAdapter:
    """外设适配器抽象基类：接入新平台（如 B站 / 微信 / Discord / Telegram）只需继承并实现下列方法。"""

    platform_name: str = "generic"
    capabilities: AdapterCapabilities = AdapterCapabilities()

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        raise NotImplementedError

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
    ) -> ExternalMessageId | None:
        raise NotImplementedError

    async def fetch_quoted_message(
        self,
        *,
        session_id: SessionId,
        reply_message_id: ExternalMessageIdInput,
        self_id: UserId,
    ) -> tuple[str, list[str]]:
        """可选：从平台拉取本地库未命中的被引用消息，返回 (展示文本, 图片URL列表)。"""
        return "", []

    async def run_forever(self) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        """可选：释放外设自身连接资源。"""
