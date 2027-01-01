"""NapCat WebSocket transport and OneBot-backed QQ gateway.

The transport owns connection details and the gateway owns reconnect and
shutdown ordering.  Neither class parses QQ message segments or imports core
application types.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
from collections.abc import Mapping, Sequence
from typing import Any, cast

import websockets

from integrations.onebot_v11.client import OneBotClient
from integrations.onebot_v11.events import message_from_payload
from integrations.onebot_v11.protocols import (
    ConnectionStateCallback,
    EventHandler,
    OneBotApiCallStatus,
    OneBotMessage,
    OneBotMessageId,
    OneBotMessageIdInput,
    OneBotSendOutcome,
    OneBotSendStatus,
    normalize_onebot_message_id,
)

logger = logging.getLogger(__name__)

_PING_INTERVAL_SECONDS = 20
_PING_TIMEOUT_SECONDS = 20
_MAX_SIZE_BYTES = 16 * 1024 * 1024
_RECONNECT_INITIAL_BACKOFF_SECONDS = 2.0
_RECONNECT_MAX_BACKOFF_SECONDS = 15.0


class NapCatTransport:
    """WebSocket transport with auth-header and heartbeat compatibility."""

    def __init__(
        self,
        ws_url: str,
        access_token: str = "",
        *,
        connect_factory: Any = None,
    ) -> None:
        self.ws_url = ws_url
        self._access_token = access_token
        self._connect_factory = connect_factory or websockets.connect
        self._ws: Any = None
        self._connection_context: Any = None

    @property
    def connected(self) -> bool:
        return self._ws is not None

    def _build_connect_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "ping_interval": _PING_INTERVAL_SECONDS,
            "ping_timeout": _PING_TIMEOUT_SECONDS,
            "max_size": _MAX_SIZE_BYTES,
        }
        if self._access_token:
            headers = {"Authorization": f"Bearer {self._access_token}"}
            parameters: Mapping[str, inspect.Parameter]
            try:
                parameters = inspect.signature(self._connect_factory).parameters
            except (TypeError, ValueError):
                parameters = {}
            if "additional_headers" in parameters:
                kwargs["additional_headers"] = headers
            elif "extra_headers" in parameters:
                kwargs["extra_headers"] = headers
        return kwargs

    async def connect(self) -> None:
        if self.connected:
            return
        connector = self._connect_factory(self.ws_url, **self._build_connect_kwargs())
        if inspect.isawaitable(connector):
            self._ws = await connector
        elif hasattr(connector, "__aenter__"):
            self._connection_context = connector
            self._ws = await connector.__aenter__()
        else:
            self._ws = connector

    async def recv(self) -> str | bytes:
        if self._ws is None:
            raise ConnectionError("NapCat transport is not connected")
        return cast(str | bytes, await self._ws.recv())

    async def send(self, payload: str) -> None:
        if self._ws is None:
            raise ConnectionError("NapCat transport is not connected")
        await self._ws.send(payload)

    async def close(self) -> None:
        ws = self._ws
        context = self._connection_context
        self._ws = None
        self._connection_context = None
        if ws is not None:
            try:
                result = ws.close()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                logger.debug("NapCat transport close failed: %s", type(exc).__name__)
        if context is not None:
            try:
                result = context.__aexit__(None, None, None)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                logger.debug("NapCat transport context close failed: %s", type(exc).__name__)


class NapCatQQGateway:
    """Facade combining transport and OneBot client lifecycle ownership."""

    def __init__(
        self,
        transport: NapCatTransport,
        *,
        client: OneBotClient | None = None,
        reconnect_max_backoff_seconds: float = _RECONNECT_MAX_BACKOFF_SECONDS,
        on_connection_change: ConnectionStateCallback | None = None,
    ) -> None:
        self._transport = transport
        self._client = client or OneBotClient(transport)
        raw_max_backoff = float(reconnect_max_backoff_seconds)
        if not math.isfinite(raw_max_backoff):
            raw_max_backoff = _RECONNECT_MAX_BACKOFF_SECONDS
        self._reconnect_max_backoff_seconds = max(
            _RECONNECT_INITIAL_BACKOFF_SECONDS,
            raw_max_backoff,
        )
        self._on_connection_change = on_connection_change
        self._last_reported_connected: bool | None = None
        self._stopped = False
        self._closed = False
        self._connected_event = asyncio.Event()
        self._internal_stop_event = asyncio.Event()

    def set_connection_change_callback(
        self,
        callback: ConnectionStateCallback | None,
    ) -> None:
        self._on_connection_change = callback

    def _set_connected_state(self, connected: bool) -> None:
        if connected:
            self._connected_event.set()
        else:
            self._connected_event.clear()
        if self._last_reported_connected is connected:
            return
        self._last_reported_connected = connected
        callback = self._on_connection_change
        if callback is None:
            return
        try:
            callback(connected)
        except Exception as exc:
            logger.warning(
                "NapCat connection change callback failed: connected=%s error=%s",
                connected,
                type(exc).__name__,
            )

    @property
    def is_stopped(self) -> bool:
        return self._stopped

    @property
    def reconnect_max_backoff_seconds(self) -> float:
        return self._reconnect_max_backoff_seconds

    async def wait_until_connected(self, timeout: float = 15.0) -> bool:
        if self._connected_event.is_set():
            return True
        if self._stopped:
            return False
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=max(0.0, timeout))
        except TimeoutError:
            return False
        return self._connected_event.is_set() and not self._stopped

    async def stop_accepting(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._internal_stop_event.set()
        self._set_connected_state(False)

    async def run_forever(
        self,
        on_event: EventHandler,
        *,
        stop_event: asyncio.Event,
    ) -> None:
        backoff = _RECONNECT_INITIAL_BACKOFF_SECONDS
        try:
            while not stop_event.is_set() and not self._internal_stop_event.is_set():
                end_reason: str | None = None
                try:
                    await self._transport.connect()
                    if stop_event.is_set() or self._internal_stop_event.is_set():
                        break
                    self._set_connected_state(True)
                    backoff = _RECONNECT_INITIAL_BACKOFF_SECONDS
                    async for event in self._client.iter_events(stop_event):
                        if stop_event.is_set() or self._internal_stop_event.is_set():
                            break
                        await on_event(event)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    end_reason = type(exc).__name__
                finally:
                    self._set_connected_state(False)
                    await self._transport.close()
                if stop_event.is_set() or self._internal_stop_event.is_set():
                    break
                retry_delay = backoff
                if end_reason is not None:
                    logger.warning(
                        "NapCat connection ended: %s, retrying in %g seconds",
                        end_reason,
                        retry_delay,
                    )
                else:
                    logger.info(
                        "NapCat event stream ended, retrying in %g seconds",
                        retry_delay,
                    )
                if await self._wait_for_stop(stop_event, retry_delay):
                    break
                backoff = min(backoff * 2, self._reconnect_max_backoff_seconds)
        finally:
            self._set_connected_state(False)

    async def send_message_with_outcome(
        self,
        *,
        target_id: str,
        message: Sequence[Mapping[str, Any]],
        is_private: bool,
        reply_message_id: OneBotMessageIdInput = None,
    ) -> OneBotSendOutcome:
        raw_target = str(target_id).strip()
        target: str | int = int(raw_target) if raw_target.isdigit() else raw_target
        segments = [dict(segment) for segment in message]
        if reply_message_id is not None:
            segments.insert(0, {"type": "reply", "data": {"id": str(reply_message_id)}})
        action = "send_private_msg" if is_private else "send_group_msg"
        target_key = "user_id" if is_private else "group_id"
        result = await self._client.call_api_detailed(
            action,
            {target_key: target, "message": segments},
        )
        if result.status is OneBotApiCallStatus.TIMEOUT:
            return OneBotSendOutcome(
                status=OneBotSendStatus.UNCONFIRMED,
                message_id=None,
                reason="timeout",
            )
        if result.status is not OneBotApiCallStatus.OK:
            return OneBotSendOutcome(
                status=OneBotSendStatus.FAILED,
                message_id=None,
                reason=result.reason or result.status.value,
            )
        payload = result.payload or {}
        if payload.get("status") != "ok":
            return OneBotSendOutcome(
                status=OneBotSendStatus.FAILED,
                message_id=None,
                reason=f"status={payload.get('status')!r},retcode={payload.get('retcode')!r}",
            )
        data = payload.get("data")
        message_id = (
            normalize_onebot_message_id(data.get("message_id"))
            if isinstance(data, Mapping)
            else None
        )
        return OneBotSendOutcome(
            status=OneBotSendStatus.SENT,
            message_id=message_id,
            reason="",
        )

    async def send_message(
        self,
        *,
        target_id: str,
        message: Sequence[Mapping[str, Any]],
        is_private: bool,
        reply_message_id: OneBotMessageIdInput = None,
    ) -> OneBotMessageId | None:
        raw_target = str(target_id).strip()
        target: str | int = int(raw_target) if raw_target.isdigit() else raw_target
        segments = [dict(segment) for segment in message]
        if reply_message_id is not None:
            segments.insert(0, {"type": "reply", "data": {"id": str(reply_message_id)}})
        action = "send_private_msg" if is_private else "send_group_msg"
        target_key = "user_id" if is_private else "group_id"
        try:
            response = await self._client.call_api(
                action,
                {target_key: target, "message": segments},
            )
        except ConnectionError:
            return None
        if not response or response.get("status") != "ok":
            return None
        data = response.get("data")
        if not isinstance(data, Mapping):
            return None
        return normalize_onebot_message_id(data.get("message_id"))

    async def fetch_message(self, message_id: OneBotMessageIdInput) -> OneBotMessage | None:
        normalized = normalize_onebot_message_id(message_id)
        if normalized is None:
            return None
        try:
            response = await self._client.call_api("get_msg", {"message_id": normalized})
        except ConnectionError:
            return None
        if not response or response.get("status") != "ok":
            return None
        data = response.get("data")
        return message_from_payload(data) if isinstance(data, Mapping) else None

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.stop_accepting()
        await self._client.close()
        await self._transport.close()

    async def _wait_for_stop(self, stop_event: asyncio.Event, delay: float) -> bool:
        stop_task = asyncio.create_task(stop_event.wait())
        internal_task = asyncio.create_task(self._internal_stop_event.wait())
        try:
            done, pending = await asyncio.wait(
                {stop_task, internal_task},
                timeout=max(0.0, delay),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            return bool(done)
        finally:
            for task in (stop_task, internal_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stop_task, internal_task, return_exceptions=True)
