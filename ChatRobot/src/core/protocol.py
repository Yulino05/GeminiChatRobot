"""核心大脑与外设适配器的抽象契约（依赖倒置：core 只依赖此契约，不依赖具体平台）。"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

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


@dataclass(frozen=True)
class SessionScope:
    """跨平台会话与频道边界的不可变快照。"""

    platform: str
    session_id: SessionId
    target_id: str
    is_private: bool = False
    is_public_channel: bool = False

    @property
    def is_group(self) -> bool:
        return not self.is_private

    @classmethod
    def from_message(
        cls,
        message: IncomingMessage,
        *,
        is_public_channel: bool = False,
    ) -> SessionScope:
        return cls(
            platform=message.platform,
            session_id=message.session_id,
            target_id=message.target_id,
            is_private=message.is_private,
            is_public_channel=is_public_channel,
        )


@dataclass(frozen=True)
class ExecutionResult[T]:
    """确定性执行结果，区分完成状态与业务返回值。"""

    ok: bool
    value: T | None = None
    error: str | None = None

    @classmethod
    def completed(cls, value: T | None = None) -> ExecutionResult[T]:
        return cls(ok=True, value=value)

    @classmethod
    def failed(cls, error: str) -> ExecutionResult[T]:
        return cls(ok=False, error=error)

    @property
    def success(self) -> bool:
        return self.ok


@dataclass(frozen=True)
class PublishDecision:
    """回复发布门禁的确定性决策。"""

    allowed: bool
    split_bubbles: bool
    reason: str = ""


@dataclass(frozen=True)
class PublishGate:
    """根据会话边界和回复内容决定是否发布及是否允许拆泡。"""

    def evaluate(
        self,
        scope: SessionScope,
        *,
        has_reply_text: bool,
        has_sticker: bool = False,
        allow_pass: bool = False,
        is_pass_reply: bool = False,
        split_enabled: bool = False,
        skill_disables_split: bool = False,
    ) -> ExecutionResult[PublishDecision]:
        if allow_pass and is_pass_reply:
            return ExecutionResult.completed(
                PublishDecision(allowed=False, split_bubbles=False, reason="pass")
            )
        if not has_reply_text and not has_sticker:
            return ExecutionResult.completed(
                PublishDecision(allowed=False, split_bubbles=False, reason="empty")
            )
        split_bubbles = bool(
            split_enabled and not scope.is_public_channel and not skill_disables_split
        )
        return ExecutionResult.completed(
            PublishDecision(allowed=True, split_bubbles=split_bubbles)
        )


@dataclass
class TaskSchedule:
    """基于单调时钟的轻量任务间隔状态。"""

    interval_seconds: float
    last_run_monotonic: float | None = None

    def __post_init__(self) -> None:
        self.interval_seconds = max(0.0, float(self.interval_seconds))

    def due(self, now_monotonic: float) -> bool:
        if self.last_run_monotonic is None:
            return True
        return (float(now_monotonic) - self.last_run_monotonic) >= self.interval_seconds

    def mark_run(self, now_monotonic: float) -> None:
        self.last_run_monotonic = float(now_monotonic)

    def reset(self) -> None:
        self.last_run_monotonic = None


@runtime_checkable
class ChannelAdapter(Protocol):
    """核心层依赖的频道适配器结构协议。"""

    platform_name: str
    capabilities: AdapterCapabilities

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        ...

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
    ) -> ExternalMessageId | None:
        ...

    async def fetch_quoted_message(
        self,
        *,
        session_id: SessionId,
        reply_message_id: ExternalMessageIdInput,
        self_id: UserId,
    ) -> tuple[str, list[str]]:
        ...

    async def run_forever(self) -> None:
        ...

    async def close(self) -> None:
        ...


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

    def scope_for(self, adapter: ChannelAdapter | None = None) -> SessionScope:
        return SessionScope.from_message(
            self,
            is_public_channel=bool(adapter and adapter.capabilities.is_public_channel),
        )


@dataclass(frozen=True)
class AdapterCapabilities:
    """外设平台能力声明：供状态机、隐私隔离与主动调度层做硬边界判定。"""

    supports_proactive: bool = False
    proactive_window_hours: int | None = None
    supports_markdown: bool = False
    is_public_channel: bool = False


class PlatformAdapter(ChannelAdapter):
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
