"""QQ adapter boundary for OneBot DTOs and the core ``IncomingMessage`` model.

This module owns QQ-specific conversion and message assembly.  Connection,
echo correlation, reconnect, and raw message-segment parsing remain in the
integration layer.  The adapter never reads private gateway state.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.base import AdapterCapabilities, PlatformAdapter
from core.config import Settings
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
from core.media import encode_file_to_base64
from core.protocol import AdapterHostPort, IncomingMessage, SendOutcome, SendStatus
from integrations.onebot_v11.parser import (
    ParsedGroupEvent,
    ParsedPrivateEvent,
    parse_group_message_event,
    parse_private_message_event,
    parse_segments,
)
from integrations.onebot_v11.protocols import (
    OneBotEvent,
    OneBotSendOutcome,
    OneBotSendStatus,
    QQGateway,
)

logger = logging.getLogger("jiqimao.adapter.qq")


class QQAdapter(PlatformAdapter):
    """Modular QQ adapter backed only by the public ``QQGateway`` protocol."""

    platform_name = "qq"
    capabilities = AdapterCapabilities(
        supports_proactive=True,
        proactive_window_hours=None,
        supports_markdown=False,
        is_public_channel=False,
    )

    def __init__(
        self,
        cfg: Settings,
        brain: AdapterHostPort,
        gateway: QQGateway,
        *,
        version_label_getter: Callable[[], str] | None = None,
        on_connection_change: Callable[[str, bool], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.brain = brain
        self.gateway = gateway
        self._version_label_getter = version_label_getter
        self._on_connection_change = on_connection_change
        self._last_reported_connected: bool | None = None
        self._stop_event = asyncio.Event()
        self._dispatch_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False
        if on_connection_change is not None:
            setter = getattr(gateway, "set_connection_change_callback", None)
            if callable(setter):
                setter(self._handle_gateway_connection_change)
        self.brain.register_adapter(self)

    def _notify_connection_change(self, connected: bool) -> None:
        state = bool(connected)
        if self._last_reported_connected is state:
            return
        self._last_reported_connected = state
        callback = self._on_connection_change
        if callback is None:
            return
        try:
            callback(self.platform_name, state)
        except Exception as exc:
            logger.warning(
                "QQ 连接状态回调异常 (connected=%s): %s",
                state,
                type(exc).__name__,
            )

    def _handle_gateway_connection_change(self, connected: bool) -> None:
        self._notify_connection_change(connected)

    @property
    def is_stopped(self) -> bool:
        """Return whether this adapter has stopped accepting new events."""

        return self._stop_event.is_set() or self.gateway.is_stopped

    async def wait_until_connected(self, timeout: float = 15.0) -> bool:
        """Wait through the public gateway until the QQ connection is ready."""

        if self.is_stopped:
            return False
        return await self.gateway.wait_until_connected(timeout)

    async def stop_accepting(self) -> None:
        """Stop dispatching new events and make the operation idempotent."""

        if self._stop_event.is_set():
            return
        self._stop_event.set()
        self._notify_connection_change(False)
        await self.gateway.stop_accepting()

    async def _send_segments_with_outcome(
        self,
        *,
        target_id: str,
        segments: Sequence[Mapping[str, Any]],
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> SendOutcome:
        raw_target = extract_raw_id(target_id)
        normalized_reply_id = normalize_external_message_id(reply_message_id)
        outcome_sender = getattr(self.gateway, "send_message_with_outcome", None)
        if callable(outcome_sender):
            onebot_outcome = await outcome_sender(
                target_id=raw_target,
                message=segments,
                is_private=is_private,
                reply_message_id=normalized_reply_id,
            )
            if isinstance(onebot_outcome, OneBotSendOutcome):
                return _map_onebot_outcome(onebot_outcome)
        result = await self.gateway.send_message(
            target_id=raw_target,
            message=segments,
            is_private=is_private,
            reply_message_id=normalized_reply_id,
        )
        normalized_id = normalize_external_message_id(result)
        if normalized_id is not None:
            return SendOutcome(status=SendStatus.SENT, message_id=normalized_id)
        return SendOutcome(status=SendStatus.FAILED, reason="gateway_send_returned_none")

    async def send_text_with_outcome(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> SendOutcome:
        """Send a text segment and preserve three-state outcome semantics."""

        segments: list[dict[str, Any]] = [{"type": "text", "data": {"text": text}}]
        return await self._send_segments_with_outcome(
            target_id=target_id,
            segments=segments,
            is_private=is_private,
            reply_message_id=reply_message_id,
        )

    async def send_image_with_outcome(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
    ) -> SendOutcome:
        """Encode a local image and send it with three-state outcome semantics."""

        try:
            encoded = await asyncio.to_thread(encode_file_to_base64, image_path)
        except OSError as exc:
            logger.warning("读取 QQ 图片失败 (%s): %s", image_path, type(exc).__name__)
            return SendOutcome(status=SendStatus.FAILED, reason=type(exc).__name__)

        segments: list[dict[str, Any]] = []
        if not is_private:
            for user_id in at_user_ids:
                segments.append({"type": "at", "data": {"qq": extract_raw_id(user_id)}})
            if at_user_ids:
                segments.append({"type": "text", "data": {"text": " "}})
        segments.append({"type": "image", "data": {"file": f"base64://{encoded}"}})
        return await self._send_segments_with_outcome(
            target_id=target_id,
            segments=segments,
            is_private=is_private,
        )

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        """Send a text segment through the public gateway."""

        outcome = await self.send_text_with_outcome(
            target_id=target_id,
            text=text,
            is_private=is_private,
            reply_message_id=reply_message_id,
        )
        return outcome.message_id if outcome.sent else None

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Sequence[UserId] = (),
    ) -> ExternalMessageId | None:
        """Encode a local image and send it with optional group @ segments."""

        outcome = await self.send_image_with_outcome(
            target_id=target_id,
            image_path=image_path,
            is_private=is_private,
            at_user_ids=at_user_ids,
        )
        return outcome.message_id if outcome.sent else None

    async def fetch_quoted_message(
        self,
        *,
        session_id: SessionId,
        reply_message_id: ExternalMessageIdInput,
        self_id: UserId,
    ) -> tuple[str, list[str]]:
        """Fetch a quoted message and retain its sender nickname in display text."""

        del session_id
        normalized_reply_id = normalize_external_message_id(reply_message_id)
        if normalized_reply_id is None:
            return "", []
        message = await self.gateway.fetch_message(normalized_reply_id)
        if message is None:
            return "", []
        self_qq = _raw_numeric_id(self_id)
        _, display, images, _, _, _ = parse_segments(
            list(message.message_segments),
            self_id=self_qq,
            raw_message=message.raw_message,
        )
        nickname = (message.sender_card or message.sender_nickname or "对方").strip() or "对方"
        return (f"{nickname}: {display}" if display else ""), images

    async def run_forever(self) -> None:
        """Run the gateway event loop until stopped or cancelled."""

        await self.gateway.run_forever(self._handle_event, stop_event=self._stop_event)

    async def close(self) -> None:
        """Stop dispatch, await its tasks, then close the public gateway."""

        if self._closed:
            return
        self._closed = True
        await self.stop_accepting()
        tasks = tuple(self._dispatch_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.gateway.close()

    async def _handle_event(self, event: OneBotEvent) -> None:
        if self._stop_event.is_set():
            return
        if event.post_type == "meta_event":
            self._handle_meta_event(event.payload)
            return
        if event.post_type != "message":
            return
        message_type = str(event.payload.get("message_type") or "")
        if message_type == "group":
            incoming = _group_event_to_incoming(parse_group_message_event(event.payload))
        elif message_type == "private":
            incoming = _private_event_to_incoming(parse_private_message_event(event.payload))
        else:
            return
        self._spawn(self.brain.handle_incoming(incoming, self))

    def _get_version_label(self) -> str:
        if self._version_label_getter is not None:
            return self._version_label_getter()
        # 临时过渡兼容路径：仅兼容未显式传入 version_label_getter 的既有 BotBrain 调用方；
        # 严禁将 BotBrain 恢复为适配器类型契约或在此新增新的 brain.* 属性读取。
        changelog = getattr(self.brain, "changelog", None)
        getter = getattr(changelog, "get_current_version_label", None)
        if callable(getter):
            return str(getter())
        return "unknown"

    def _handle_meta_event(self, payload: Mapping[str, Any]) -> None:
        if payload.get("meta_event_type") != "lifecycle" or payload.get("sub_type") != "connect":
            return
        self._notify_connection_change(True)
        logger.info("NapCat OneBot v11 握手成功，机器人 QQ=%s", payload.get("self_id"))
        logger.info(
            "%s 上岗啦喵~ 当前版本：%s",
            self.cfg.bot_name,
            self._get_version_label(),
        )

    def _spawn(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._dispatch_tasks.add(task)
        task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._dispatch_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error("QQ 事件处理异常：%s", type(error).__name__)


def _map_onebot_outcome(outcome: OneBotSendOutcome) -> SendOutcome:
    if outcome.status is OneBotSendStatus.SENT:
        return SendOutcome(
            status=SendStatus.SENT,
            message_id=normalize_external_message_id(outcome.message_id),
            reason=outcome.reason,
        )
    if outcome.status is OneBotSendStatus.UNCONFIRMED:
        return SendOutcome(
            status=SendStatus.UNCONFIRMED,
            message_id=None,
            reason=outcome.reason or "timeout",
        )
    return SendOutcome(
        status=SendStatus.FAILED,
        message_id=None,
        reason=outcome.reason or "failed",
    )


def _raw_numeric_id(value: str | int) -> int:
    raw = extract_raw_id(value)
    return int(raw) if raw.isdigit() else 0


def _group_event_to_incoming(event: ParsedGroupEvent) -> IncomingMessage:
    return IncomingMessage(
        platform="qq",
        session_id=make_session_id("qq", event.group_id, is_private=False),
        target_id=str(event.group_id),
        user_id=make_user_id("qq", event.user_id),
        self_id=make_user_id("qq", event.self_id),
        message_id=event.message_id,
        nickname=event.nickname,
        text=event.text,
        display_content=event.display_content,
        is_private=False,
        image_urls=list(event.image_urls),
        at_user_ids=[make_user_id("qq", user_id) for user_id in event.at_user_ids],
        is_at_bot=event.is_at_bot,
        reply_message_id=event.reply_message_id,
        created_at=event.created_at,
    )


def _private_event_to_incoming(event: ParsedPrivateEvent) -> IncomingMessage:
    return IncomingMessage(
        platform="qq",
        session_id=make_session_id("qq", event.user_id, is_private=True),
        target_id=str(event.user_id),
        user_id=make_user_id("qq", event.user_id),
        self_id=make_user_id("qq", event.self_id),
        message_id=event.message_id,
        nickname=event.nickname,
        text=event.text,
        display_content=event.display_content,
        is_private=True,
        image_urls=list(event.image_urls),
        at_user_ids=[],
        is_at_bot=True,
        reply_message_id=event.reply_message_id,
        created_at=event.created_at,
    )
