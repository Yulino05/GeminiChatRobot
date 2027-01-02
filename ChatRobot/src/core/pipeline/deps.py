"""四段认知回复管线的窄依赖容器与批次数据模型（零 `core.brain` 导入）。

职责与边界：
- 定义 `PendingMessageItem`（别名 `_PendingMessageItem`）与 `BurstSummary`（别名 `_BurstSummary`）；
- 定义 `PipelineDeps`，封装四段管线所需的最小服务与能力端口，替代直接访问宿主私有属性；
- 严禁导入 `core.brain`、`adapters/`、`integrations/` 或 `tools/`。
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field
from typing import Any, cast

from actions import ActionContext
from core.identifiers import ExternalMessageId, SessionId, UserId, normalize_user_id
from core.protocol import (
    ChannelAdapter,
    PlatformAdapter,
    SendOutcome,
    SendStatus,
)
from core.trigger_policy import TriggerPolicy


@dataclass
class PendingMessageItem:
    """连发合并缓冲队列中的单条待回复消息快照。"""

    adapter: ChannelAdapter
    platform: str
    session_id: SessionId
    target_id: str
    is_private: bool
    user_id: UserId
    self_id: UserId
    message_id: ExternalMessageId | None
    nickname: str
    display_content: str
    image_urls: list[str]
    reply_message_id: ExternalMessageId | None
    row_id: int
    is_direct: bool
    received_at: float
    is_followup: bool = False
    at_user_ids: list[UserId] = field(default_factory=list)


@dataclass
class BurstSummary:
    """一次连发合并批次的说话人聚合结果。"""

    unique_senders: list[tuple[UserId, str]]
    current_sender: str
    current_content: str
    reply_target_msg_id: ExternalMessageId | None


_PendingMessageItem = PendingMessageItem
_BurstSummary = BurstSummary


class PipelineDeps:
    """四段认知管线的窄依赖门面（动态解析注入宿主组件，兼容真实大脑与单测桩对象）。"""

    def __init__(self, host: Any) -> None:
        self._host = host

    @property
    def cfg(self) -> Any:
        return self._host.cfg

    @property
    def memory(self) -> Any:
        return self._host.memory

    @property
    def llm(self) -> Any:
        return self._host.llm

    @property
    def skills(self) -> Any:
        return self._host.skills

    @property
    def actions(self) -> Any:
        return self._host.actions

    @property
    def attention(self) -> Any:
        return self._host.attention

    @property
    def cooldown(self) -> Any:
        return self._host.cooldown

    @property
    def interjection(self) -> Any:
        return self._host.interjection

    @property
    def listening_window(self) -> Any:
        return self._host.listening_window

    @property
    def peer_breaker(self) -> Any:
        return self._host.peer_breaker

    @property
    def stickers(self) -> Any:
        return self._host.stickers

    @property
    def sticker_ocr_cache(self) -> Any:
        return getattr(self._host, "sticker_ocr_cache", None)

    @property
    def local_perception(self) -> Any:
        return getattr(self._host, "local_perception", None)

    @property
    def persona_lore(self) -> Any:
        return self._host.persona_lore

    @property
    def memes(self) -> Any:
        return self._host.memes

    @property
    def catchphrases(self) -> Any:
        return self._host.catchphrases

    @property
    def changelog(self) -> Any:
        return self._host.changelog

    @property
    def state_engine(self) -> Any:
        return self._host.state_engine

    @property
    def dialogue_renderer(self) -> Any:
        return self._host.dialogue_renderer

    @property
    def knowledge_maintainer(self) -> Any:
        return self._host.knowledge_maintainer

    @property
    def privacy_membrane(self) -> Any:
        return getattr(self._host, "privacy_membrane", None)

    @property
    def global_attention(self) -> Any:
        return getattr(self._host, "global_attention", None)

    @property
    def telemetry_writer(self) -> Any:
        return getattr(self._host, "telemetry_writer", None)

    @property
    def turn_trace_recorder(self) -> Any:
        return getattr(self._host, "turn_trace_recorder", None)

    @property
    def execution_guard(self) -> Any:
        return getattr(self._host, "execution_guard", None)

    @property
    def auto_web_search(self) -> Any:
        return getattr(self._host, "auto_web_search", None)

    @property
    def http_client(self) -> Any:
        return self._host.http_client

    @property
    def fixed_system_prefix(self) -> str:
        return str(self._host.fixed_system_prefix)

    @property
    def trigger_policy(self) -> Any:
        tp = getattr(self._host, "trigger_policy", None)
        return tp if tp is not None else self._host._trigger_policy

    def get_session_lock(self, session_id: SessionId) -> asyncio.Lock:
        fn = getattr(self._host, "get_session_lock", None) or getattr(
            self._host, "_get_session_lock", None
        )
        if callable(fn):
            return cast(asyncio.Lock, fn(session_id))
        return cast(asyncio.Lock, self._host.runtime_ctx.runtime.get_session_lock(session_id))

    def is_owner(self, user_id: UserId) -> bool:
        fn = getattr(self._host, "is_owner", None) or getattr(self._host, "_is_owner", None)
        if callable(fn):
            return bool(fn(user_id))
        return normalize_user_id(user_id) in self.cfg.owner_users

    def is_admin(self, user_id: UserId) -> bool:
        fn = getattr(self._host, "is_admin", None) or getattr(self._host, "_is_admin", None)
        if callable(fn):
            return bool(fn(user_id))
        uid = normalize_user_id(user_id)
        return uid in self.cfg.admin_users or uid in self.cfg.owner_users

    def is_question_mode(self, text: str) -> bool:
        fn = getattr(self._host, "is_question_mode", None) or getattr(
            self._host, "_is_question_mode", None
        )
        if callable(fn):
            return bool(fn(text))
        return TriggerPolicy.is_question_mode(text)

    def is_self_reflection_query(self, text: str) -> bool:
        fn = getattr(self._host, "is_self_reflection_query", None) or getattr(
            self._host, "_is_self_reflection_query", None
        )
        if callable(fn):
            return bool(fn(text))
        return TriggerPolicy.is_self_reflection_query(text)

    def build_owner_memory_context(self, **kwargs: Any) -> str:
        fn = (
            getattr(self._host, "build_owner_memory_context", None)
            or self._host._build_owner_memory_context
        )
        return str(fn(**kwargs))

    def build_self_knowledge_context(self, *, include_diary: bool = False) -> str:
        fn = getattr(self._host, "build_self_knowledge_context", None) or getattr(
            self._host, "_build_self_knowledge_context", None
        )
        if callable(fn):
            return str(fn(include_diary=include_diary))
        return str(self.trigger_policy.build_self_knowledge_context(include_diary=include_diary))

    async def resolve_quoted_message(
        self,
        adapter: ChannelAdapter,
        session_id: SessionId,
        reply_message_id: ExternalMessageId,
        self_id: UserId,
    ) -> tuple[str, list[str]]:
        fn = (
            getattr(self._host, "resolve_quoted_message", None)
            or self._host._resolve_quoted_message
        )
        return cast(
            tuple[str, list[str]],
            await fn(adapter, session_id, reply_message_id, self_id),
        )

    def roll_available_stickers(self, session_id: SessionId) -> list[str]:
        fn = getattr(self._host, "roll_available_stickers", None) or getattr(
            self._host, "_roll_available_stickers", None
        )
        if callable(fn):
            return list(fn(session_id))
        prob = self.cfg.sticker_reply_probability
        if prob <= 0 or random.random() >= prob:
            return []
        return list(self.stickers.get_shuffled_candidates(session_id))

    def build_action_context(self, adapter: ChannelAdapter, **kwargs: Any) -> ActionContext:
        fn = getattr(self._host, "build_action_context", None) or self._host._build_action_context
        return cast(ActionContext, fn(adapter, **kwargs))

    async def try_execute_tool_calls(self, **kwargs: Any) -> bool:
        fn = (
            getattr(self._host, "try_execute_tool_calls", None)
            or self._host._try_execute_tool_calls
        )
        return bool(await fn(**kwargs))

    async def send_text_with_outcome(
        self,
        adapter: ChannelAdapter,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageId | None = None,
    ) -> SendOutcome:
        """统一执行三态文本发送，兼容真实宿主、三态外设与旧式测试桩。"""
        host_sender = getattr(self._host, "send_via_adapter_text_with_outcome", None) or getattr(
            self._host, "_send_via_adapter_text_with_outcome", None
        )
        if callable(host_sender):
            return cast(
                SendOutcome,
                await host_sender(
                    adapter,
                    target_id=target_id,
                    text=text,
                    is_private=is_private,
                    reply_message_id=reply_message_id,
                ),
            )
        adapter_cls = type(adapter)
        custom_adapter_sender = getattr(adapter, "send_text_with_outcome", None)
        has_custom_override = callable(custom_adapter_sender) and (
            getattr(adapter_cls, "send_text_with_outcome", None)
            is not PlatformAdapter.send_text_with_outcome
        )
        if has_custom_override and custom_adapter_sender is not None:
            outcome = await custom_adapter_sender(
                target_id=target_id,
                text=text,
                is_private=is_private,
                reply_message_id=reply_message_id,
            )
            if isinstance(outcome, SendOutcome):
                remember = getattr(self._host, "_remember_bot_sent_id", None)
                if outcome.status is SendStatus.SENT and outcome.message_id is not None:
                    if callable(remember):
                        remember(outcome.message_id)
                return outcome
        legacy_sender = self._host._send_via_adapter_text
        msg_id = await legacy_sender(
            adapter,
            target_id=target_id,
            text=text,
            is_private=is_private,
            reply_message_id=reply_message_id,
        )
        if msg_id is not None:
            return SendOutcome(status=SendStatus.SENT, message_id=msg_id)
        return SendOutcome(status=SendStatus.FAILED, reason="send_text_returned_none")

    async def send_image_with_outcome(
        self,
        adapter: ChannelAdapter,
        *,
        target_id: str,
        image_path: Any,
        is_private: bool,
    ) -> SendOutcome:
        """统一执行三态图片发送，兼容真实宿主、三态外设与旧式测试桩。"""
        host_sender = getattr(self._host, "send_via_adapter_image_with_outcome", None) or getattr(
            self._host, "_send_via_adapter_image_with_outcome", None
        )
        if callable(host_sender):
            return cast(
                SendOutcome,
                await host_sender(
                    adapter,
                    target_id=target_id,
                    image_path=image_path,
                    is_private=is_private,
                ),
            )
        adapter_cls = type(adapter)
        custom_adapter_sender = getattr(adapter, "send_image_with_outcome", None)
        has_custom_override = callable(custom_adapter_sender) and (
            getattr(adapter_cls, "send_image_with_outcome", None)
            is not PlatformAdapter.send_image_with_outcome
        )
        if has_custom_override and custom_adapter_sender is not None:
            outcome = await custom_adapter_sender(
                target_id=target_id,
                image_path=image_path,
                is_private=is_private,
            )
            if isinstance(outcome, SendOutcome):
                remember = getattr(self._host, "_remember_bot_sent_id", None)
                if outcome.status is SendStatus.SENT and outcome.message_id is not None:
                    if callable(remember):
                        remember(outcome.message_id)
                return outcome
        legacy_sender = self._host._send_via_adapter_image
        msg_id = await legacy_sender(
            adapter,
            target_id=target_id,
            image_path=image_path,
            is_private=is_private,
        )
        if msg_id is not None:
            return SendOutcome(status=SendStatus.SENT, message_id=msg_id)
        return SendOutcome(status=SendStatus.FAILED, reason="send_image_returned_none")

    def build_physical_signal(self, **kwargs: Any) -> Any:
        return self.trigger_policy.build_physical_signal(**kwargs)

    async def wait_reply_delay(self, started_at: float, *, is_followup: bool) -> None:
        await self.trigger_policy.wait_reply_delay(started_at, is_followup=is_followup)


__all__ = [
    "BurstSummary",
    "PendingMessageItem",
    "PipelineDeps",
    "_BurstSummary",
    "_PendingMessageItem",
]
