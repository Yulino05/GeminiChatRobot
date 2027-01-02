"""核心大脑与外设适配器的抽象契约（依赖倒置：core 只依赖此契约，不依赖具体平台）。

职责与边界：
- 定义 `SessionScope`、`ExecutionResult`、`PublishDecision`、`PublishGate`、`TaskSchedule`、
  `ChannelAdapter`、`AdapterRegistryPort`、`MessageIngressPort`、`AdapterHostPort`、
  `DesktopStatePort`、`DesktopActionPort`、`DesktopMemoryApprovalPort`、`DesktopBridgePorts`、
  `IncomingMessage`、`AdapterCapabilities`、`PlatformAdapter`、
  `ChannelProfile`（含 `InteractionMode`、`MemoryReadScope`、`MemoryWriteScope` 与纯推导函数）
  以及核心风控事件协议 `RuntimeEventKind`、`RuntimeEvent`；
- 不依赖 `adapters/*`、`integrations/*` 或 `tools/*`，也不读取全局可变配置。
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from core.identifiers import (
    DEFAULT_PLATFORM,
    ExternalMessageId,
    ExternalMessageIdInput,
    SessionId,
    SessionKind,
    UserId,
    extract_raw_id,
    get_session_kind,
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


class SendStatus(StrEnum):
    """底层消息发送三态结果（仅 SENT 允许写 assistant 记忆；UNCONFIRMED 严禁重发）。"""

    SENT = "sent"
    FAILED = "failed"
    UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True)
class SendOutcome:
    """跨平台不可变发送三态结果快照。"""

    status: SendStatus
    message_id: ExternalMessageId | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", SendStatus(self.status))
        object.__setattr__(self, "message_id", normalize_external_message_id(self.message_id))
        object.__setattr__(self, "reason", str(self.reason or "").strip())

    @property
    def sent(self) -> bool:
        return self.status is SendStatus.SENT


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
        affect_disables_split: bool = False,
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
            split_enabled
            and not scope.is_public_channel
            and not skill_disables_split
            and not affect_disables_split
        )
        return ExecutionResult.completed(PublishDecision(allowed=True, split_bubbles=split_bubbles))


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
    ) -> ExternalMessageId | None: ...

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
    ) -> ExternalMessageId | None: ...

    async def fetch_quoted_message(
        self,
        *,
        session_id: SessionId,
        reply_message_id: ExternalMessageIdInput,
        self_id: UserId,
    ) -> tuple[str, list[str]]: ...

    async def run_forever(self) -> None: ...

    async def close(self) -> None: ...


@runtime_checkable
class AdapterRegistryPort(Protocol):
    """核心宿主最小注册端口：供外设在构造收尾立即注册自身。"""

    def register_adapter(self, adapter: ChannelAdapter) -> None: ...


@runtime_checkable
class MessageIngressPort(Protocol):
    """核心宿主最小入站端口：供外设向核心投递跨平台标准化入站消息。"""

    async def handle_incoming(self, msg: IncomingMessage, adapter: ChannelAdapter) -> None: ...


@runtime_checkable
class AdapterHostPort(AdapterRegistryPort, MessageIngressPort, Protocol):
    """外设依赖的核心宿主最小组合端口（仅含注册与入站，不含平台专属配置或仓储属性）。"""


@runtime_checkable
class DesktopStatePort(Protocol):
    """桌面桥接只读状态投影端口（零仓储/SQLite 连接暴露，严禁反向写回业务状态）。"""

    def get_desktop_state_payload(self) -> Mapping[str, Any]:
        """返回组装只读桌面状态快照所需的核心脱敏状态字段（活动模式、水位、情绪摘要、苏醒体感、待审计数等）。"""
        ...

    def get_desktop_dashboard_payload(self) -> Mapping[str, Any]:
        """返回结构化 5 段主人只读看板摘要（零原始凭证/绝对路径/内部浮点）。"""
        ...

    def get_desktop_token_budget_payload(self) -> Mapping[str, Any]:
        """返回当日独立本地 Token 预算只读进度摘要。"""
        ...

    def get_desktop_provider_health_payload(self) -> Mapping[str, Any]:
        """返回模型网关及各能力通道的脱敏健康/熔断只读状态。"""
        ...

    def get_desktop_micro_state_inputs(self) -> Mapping[str, Any]:
        """返回供桌面微状态只读投影纯函数消费的核心输入字段（零前缀污染）。"""
        ...

    def get_desktop_doctor_summary(self) -> Mapping[str, Any]:
        """返回只读脱敏 `doctor` 诊断摘要（零写盘，由桥接层施以短 TTL 缓存保护）。"""
        ...

    def get_desktop_turn_traces(self, limit: int = 50) -> Sequence[Mapping[str, Any]]:
        """按时间倒序返回只读、零内容的单轮决策追踪列表（`limit` 钳制于配置容量内）。"""
        ...


@runtime_checkable
class DesktopActionPort(Protocol):
    """桌面桥接受控动作端口（规范主主人解析、快捷投喂与低频确定性物理抚摸事件）。"""

    @property
    def canonical_owner_user_id(self) -> UserId:
        """解析共享 `owner_memories`/`affect_flavors`/`needs_approval` 的规范主主人 UserId。"""
        ...

    def feed_pet(
        self,
        food_name: str | None = None,
        *,
        feeder_user_id: UserId | None = None,
    ) -> Mapping[str, Any]:
        """执行快捷投喂（复用 `StateEngine` 饱食度规则与吃撑拦截），返回结构化投喂结果字典。"""
        ...

    def record_desktop_touch(
        self,
        *,
        zone: str,
        gesture: str,
        now_ts: int | None = None,
    ) -> Mapping[str, Any]:
        """上报低频物理抚摸事件（带服务端冷却与习惯化门控，零 LLM 调用，仅提交确定性安抚/顺毛刺激）。"""
        ...


@runtime_checkable
class DesktopMemoryApprovalPort(Protocol):
    """桌面桥接活体记忆审批端口（单轨复走核心 `LivingMemoryRepository` 晋升与墓碑防复活）。"""

    def list_pending_memory_candidates(self, *, limit: int = 20) -> Sequence[Mapping[str, Any]]:
        """只读查询有界 `needs_approval` 候选记忆摘要列表。"""
        ...

    def approve_memory_candidate(
        self,
        candidate_id: int,
        *,
        operator_user_id: UserId | None = None,
    ) -> Mapping[str, Any]:
        """审批通过指定候选记忆（单轨晋升深层记忆 + 幂等审计）。"""
        ...

    def reject_memory_candidate(
        self,
        candidate_id: int,
        *,
        operator_user_id: UserId | None = None,
    ) -> Mapping[str, Any]:
        """拒绝指定候选记忆（同事务原子落墓碑防复活 + 脱敏审计）。"""
        ...


@runtime_checkable
class DesktopBridgePorts(
    AdapterHostPort,
    DesktopStatePort,
    DesktopActionPort,
    DesktopMemoryApprovalPort,
    Protocol,
):
    """`DesktopAdapter` 依赖的核心宿主组合窄端口（严格零 `core.brain` 耦合）。"""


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
        plat = (self.platform or DEFAULT_PLATFORM).strip().lower() or DEFAULT_PLATFORM
        self.platform = plat
        self.session_id = make_session_id(plat, self.session_id, is_private=self.is_private)
        self.target_id = (
            extract_raw_id(self.target_id)
            if self.target_id != ""
            else extract_raw_id(self.session_id)
        )
        self.user_id = make_user_id(plat, self.user_id)
        self.self_id = make_user_id(plat, self.self_id)
        self.at_user_ids = [make_user_id(plat, uid) for uid in self.at_user_ids]
        self.message_id = normalize_external_message_id(self.message_id)
        self.reply_message_id = normalize_external_message_id(self.reply_message_id)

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


class InteractionMode(StrEnum):
    """跨平台交互模式枚举（仅覆盖当前落地场景）。"""

    REALTIME_GROUP = "realtime_group"
    PRIVATE_IM = "private_im"
    PASSIVE_CONSUME = "passive_consume"
    PUBLIC_COMMENT = "public_comment"


class MemoryReadScope(StrEnum):
    """渠道记忆读取权限边界。"""

    FULL_PRIVATE = "full_private"
    SCOPE_ONLY = "scope_only"
    PUBLIC_READONLY = "public_readonly"


class MemoryWriteScope(StrEnum):
    """渠道记忆写入权限边界。"""

    FULL_PRIVATE = "full_private"
    SCOPE_ONLY = "scope_only"
    EXPERIENCE_ONLY = "experience_only"


@dataclass(frozen=True)
class ChannelProfile:
    """不可变渠道能力与记忆隔离画像（供后续 Reducer 与 PublishGate 统一消费）。"""

    interaction_mode: InteractionMode
    supports_stickers: bool
    allow_proactive: bool
    memory_read_scope: MemoryReadScope
    memory_write_scope: MemoryWriteScope
    max_thread_turns: int | None = None


def derive_channel_profile(
    capabilities: AdapterCapabilities,
    scope: SessionScope,
    *,
    is_passive_consume: bool = False,
    max_thread_turns: int | None = None,
) -> ChannelProfile:
    """由外设能力声明、会话边界及外部配置值纯函数推导 `ChannelProfile`（内部不写死轮次数值）。"""
    if isinstance(max_thread_turns, bool):
        raise TypeError("boolean values are not valid max_thread_turns")
    resolved_max_turns: int | None = None
    if max_thread_turns is not None:
        turns_int = int(max_thread_turns)
        if turns_int < 0:
            raise ValueError("max_thread_turns 不能为负数")
        resolved_max_turns = turns_int

    session_kind: SessionKind | None = None
    if str(scope.session_id).strip():
        session_kind = get_session_kind(scope.session_id)

    is_consume_path = bool(is_passive_consume or session_kind is SessionKind.FEED)
    is_public = bool(
        capabilities.is_public_channel
        or scope.is_public_channel
        or is_consume_path
        or session_kind is SessionKind.THREAD
    )

    if is_public:
        mode = (
            InteractionMode.PASSIVE_CONSUME if is_consume_path else InteractionMode.PUBLIC_COMMENT
        )
        return ChannelProfile(
            interaction_mode=mode,
            supports_stickers=False,
            allow_proactive=False,
            memory_read_scope=MemoryReadScope.PUBLIC_READONLY,
            memory_write_scope=MemoryWriteScope.EXPERIENCE_ONLY,
            max_thread_turns=(
                None if mode is InteractionMode.PASSIVE_CONSUME else resolved_max_turns
            ),
        )

    if scope.is_private or session_kind is SessionKind.DM:
        return ChannelProfile(
            interaction_mode=InteractionMode.PRIVATE_IM,
            supports_stickers=True,
            allow_proactive=bool(capabilities.supports_proactive),
            memory_read_scope=MemoryReadScope.FULL_PRIVATE,
            memory_write_scope=MemoryWriteScope.FULL_PRIVATE,
            max_thread_turns=None,
        )

    return ChannelProfile(
        interaction_mode=InteractionMode.REALTIME_GROUP,
        supports_stickers=True,
        allow_proactive=bool(capabilities.supports_proactive),
        memory_read_scope=MemoryReadScope.SCOPE_ONLY,
        memory_write_scope=MemoryWriteScope.SCOPE_ONLY,
        max_thread_turns=None,
    )


class RuntimeEventKind(StrEnum):
    """核心风控运行态事件类型枚举（仅定义确定有消费方的最小集合）。"""

    PUBLISH_CHECK = "publish_check"
    PUBLISH_SUCCEEDED = "publish_succeeded"
    PUBLISH_FAILED = "publish_failed"
    RISK_BLOCKED = "risk_blocked"
    MANUAL_TRIP = "manual_trip"
    MANUAL_RESET = "manual_reset"


@dataclass(frozen=True)
class RuntimeEvent:
    """输入核心风控 Reducer 的不可变事件快照（平台无关，不含原生线程字段或敏感凭证）。"""

    kind: RuntimeEventKind
    reason: str = ""
    error_code: str = ""
    count_thread_turn: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.count_thread_turn, bool):
            raise TypeError("count_thread_turn 必须为布尔值")
        if isinstance(self.error_code, bool):
            raise TypeError("error_code 不能为布尔值")
        if not isinstance(self.reason, str):
            raise TypeError("reason 必须为字符串")
        if not isinstance(self.error_code, str):
            raise TypeError("error_code 必须为字符串")
        object.__setattr__(self, "kind", RuntimeEventKind(self.kind))
        object.__setattr__(self, "reason", self.reason.strip())
        object.__setattr__(self, "error_code", self.error_code.strip())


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

    async def send_text_with_outcome(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> SendOutcome:
        """兼容默认三态文本发送包装：委托 `send_text()` 并将非空 message_id 映射为 SENT。"""
        message_id = await self.send_text(
            target_id=target_id,
            text=text,
            is_private=is_private,
            reply_message_id=reply_message_id,
        )
        if message_id is not None:
            return SendOutcome(status=SendStatus.SENT, message_id=message_id)
        return SendOutcome(status=SendStatus.FAILED, reason="send_text_returned_none")

    async def send_image_with_outcome(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
    ) -> SendOutcome:
        """兼容默认三态图片发送包装：委托 `send_image()` 并将非空 message_id 映射为 SENT。"""
        message_id = await self.send_image(
            target_id=target_id,
            image_path=image_path,
            is_private=is_private,
            at_user_ids=at_user_ids,
        )
        if message_id is not None:
            return SendOutcome(status=SendStatus.SENT, message_id=message_id)
        return SendOutcome(status=SendStatus.FAILED, reason="send_image_returned_none")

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
