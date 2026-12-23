"""核心大脑与外设适配器的抽象契约（依赖倒置：core 只依赖此契约，不依赖具体平台）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import time
from typing import Sequence


@dataclass
class IncomingMessage:
    """跨平台统一入站消息模型（所有外设把各自平台事件转换成此结构交给大脑）。"""

    platform: str
    session_id: int
    target_id: int
    user_id: int
    self_id: int
    message_id: int | None
    nickname: str
    text: str
    display_content: str
    is_private: bool = False
    image_urls: list[str] = field(default_factory=list)
    at_user_ids: list[int] = field(default_factory=list)
    is_at_bot: bool = False
    reply_message_id: int | None = None
    created_at: int = field(default_factory=lambda: int(time.time()))

    @property
    def group_id(self) -> int:
        """群聊场景别名（与既有触发判断接口兼容）。"""
        return self.target_id


class PlatformAdapter:
    """外设适配器抽象基类：接入新平台（如 B站 / 微信 / Discord / Telegram）只需继承并实现下列方法。"""

    platform_name: str = "generic"

    async def send_text(
        self,
        *,
        target_id: int,
        text: str,
        is_private: bool,
        reply_message_id: int | None = None,
    ) -> int | None:
        raise NotImplementedError

    async def send_image(
        self,
        *,
        target_id: int,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[int] = (),
    ) -> int | None:
        raise NotImplementedError

    async def fetch_quoted_message(
        self,
        *,
        session_id: int,
        reply_message_id: int,
        self_id: int,
    ) -> tuple[str, list[str]]:
        """可选：从平台拉取本地库未命中的被引用消息，返回 (展示文本, 图片URL列表)。"""
        return "", []

    async def run_forever(self) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        """可选：释放外设自身连接资源。"""
