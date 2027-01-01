"""OneBot v11 API client with a single reader and echo lifecycle ownership.

The client owns pending API futures and event demultiplexing.  It does not
close the injected transport.  NapCat gateway code owns transport connection,
reconnect, and final shutdown ordering.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Mapping
from typing import Any

from .events import event_from_payload
from .protocols import (
    OneBotApiCallResult,
    OneBotApiCallStatus,
    OneBotEvent,
    OneBotTransport,
)

logger = logging.getLogger(__name__)
_DEFAULT_API_TIMEOUT_SECONDS = 15.0

_NORMAL_CLOSE_EXCEPTION_TYPES: tuple[type[BaseException], ...]
try:
    from websockets.exceptions import ConnectionClosedOK as _WebSocketsConnectionClosedOK

    _NORMAL_CLOSE_EXCEPTION_TYPES = (_WebSocketsConnectionClosedOK,)
except ImportError:  # pragma: no cover - optional websocket transport dependency
    _NORMAL_CLOSE_EXCEPTION_TYPES = ()


class OneBotClient:
    """Correlate API echoes and yield non-echo envelopes from one read loop."""

    def __init__(self, transport: OneBotTransport) -> None:
        self._transport = transport
        self._pending: dict[str, asyncio.Future[Mapping[str, Any]]] = {}
        self._event_queue: asyncio.Queue[OneBotEvent | None] = asyncio.Queue()
        self._reader_task: asyncio.Task[None] | None = None
        self._reader_stop = asyncio.Event()
        self._reader_start_lock = asyncio.Lock()
        self._closed = False

    @property
    def pending_count(self) -> int:
        """Diagnostic count without exposing pending future objects."""

        return len(self._pending)

    async def call_api_detailed(
        self,
        action: str,
        params: Mapping[str, Any],
        *,
        timeout: float = _DEFAULT_API_TIMEOUT_SECONDS,
    ) -> OneBotApiCallResult:
        """Send one API request and return a structured call outcome."""

        if self._closed:
            return OneBotApiCallResult(
                status=OneBotApiCallStatus.DISCONNECTED,
                payload=None,
                reason="client_closed",
            )
        if not self._transport.connected:
            return OneBotApiCallResult(
                status=OneBotApiCallStatus.DISCONNECTED,
                payload=None,
                reason="transport_not_connected",
            )
        await self._ensure_reader()
        if self._closed or not self._transport.connected:
            return OneBotApiCallResult(
                status=OneBotApiCallStatus.DISCONNECTED,
                payload=None,
                reason="client_closed" if self._closed else "transport_not_connected",
            )
        echo = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Mapping[str, Any]] = loop.create_future()
        self._pending[echo] = future
        request = {"action": action, "params": dict(params), "echo": echo}
        try:
            await self._transport.send(json.dumps(request, ensure_ascii=False))
            response = await asyncio.wait_for(future, timeout=max(0.0, float(timeout)))
            return OneBotApiCallResult(
                status=OneBotApiCallStatus.OK,
                payload=dict(response),
                reason="",
            )
        except TimeoutError:
            logger.warning("OneBot API call timed out: action=%s", action)
            return OneBotApiCallResult(
                status=OneBotApiCallStatus.TIMEOUT,
                payload=None,
                reason="timeout",
            )
        except ConnectionError as exc:
            return OneBotApiCallResult(
                status=OneBotApiCallStatus.DISCONNECTED,
                payload=None,
                reason=type(exc).__name__,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("OneBot API call failed: action=%s error=%s", action, type(exc).__name__)
            return OneBotApiCallResult(
                status=OneBotApiCallStatus.FAILED,
                payload=None,
                reason=type(exc).__name__,
            )
        finally:
            if self._pending.get(echo) is future:
                self._pending.pop(echo, None)

    async def call_api(
        self,
        action: str,
        params: Mapping[str, Any],
        *,
        timeout: float = _DEFAULT_API_TIMEOUT_SECONDS,
    ) -> Mapping[str, Any] | None:
        """Send one API request and wait for its matching echo.

        A normal timeout returns ``None``.  A transport disconnect propagates
        ``ConnectionError`` to the waiting caller.
        """

        if self._closed or not self._transport.connected:
            return None
        result = await self.call_api_detailed(action, params, timeout=timeout)
        if result.status is OneBotApiCallStatus.OK:
            return result.payload
        if result.status is OneBotApiCallStatus.DISCONNECTED:
            raise ConnectionError("OneBot transport disconnected")
        return None

    async def iter_events(self, stop_event: asyncio.Event) -> AsyncIterator[OneBotEvent]:
        """Yield parsed event envelopes until stopped or disconnected."""

        if self._closed or not self._transport.connected:
            return
        await self._ensure_reader()
        while not stop_event.is_set() and not self._closed:
            event_task = asyncio.create_task(self._event_queue.get())
            stop_task = asyncio.create_task(stop_event.wait())
            done, pending = await asyncio.wait(
                {event_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if stop_task in done or stop_event.is_set():
                event_task.cancel()
                await asyncio.gather(event_task, return_exceptions=True)
                return
            item = event_task.result()
            if item is None:
                return
            yield item

    async def close(self) -> None:
        """Cancel pending requests and the reader, leaving transport closure upstream."""

        if self._closed:
            return
        self._closed = True
        self._reader_stop.set()
        reader = self._reader_task
        if reader is not None and not reader.done():
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        self._reader_task = None
        self._cancel_pending()

    async def _ensure_reader(self) -> None:
        async with self._reader_start_lock:
            if self._closed:
                return
            if self._reader_task is not None and not self._reader_task.done():
                return
            self._reader_stop.clear()
            self._event_queue = asyncio.Queue()
            self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        disconnect_error: ConnectionError | None = None
        try:
            while not self._reader_stop.is_set() and not self._closed:
                raw = await self._transport.recv()
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                try:
                    payload = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    logger.warning("Invalid OneBot JSON envelope ignored")
                    continue
                if not isinstance(payload, dict):
                    logger.warning("Non-object OneBot envelope ignored")
                    continue
                echo = payload.get("echo")
                if echo is not None:
                    self._resolve_echo(str(echo), payload)
                    continue
                if payload.get("post_type"):
                    await self._event_queue.put(event_from_payload(payload))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            disconnect_error = ConnectionError("OneBot transport disconnected")
            if self._is_normal_disconnect(exc):
                logger.info("OneBot transport closed normally: %s", type(exc).__name__)
            else:
                logger.warning("OneBot transport disconnected: %s", type(exc).__name__)
        finally:
            if disconnect_error is not None:
                self._fail_pending(disconnect_error)
            await self._event_queue.put(None)

    def _is_normal_disconnect(self, exc: Exception) -> bool:
        if self._closed or self._reader_stop.is_set():
            return True
        if _NORMAL_CLOSE_EXCEPTION_TYPES and isinstance(exc, _NORMAL_CLOSE_EXCEPTION_TYPES):
            return True
        return type(exc).__name__ == "ConnectionClosedOK"

    def _resolve_echo(self, echo: str, payload: Mapping[str, Any]) -> None:
        future = self._pending.pop(echo, None)
        if future is None:
            logger.warning(
                "Late OneBot echo discarded: status=%s retcode=%s",
                payload.get("status"),
                payload.get("retcode"),
            )
            return
        if not future.done():
            future.set_result(dict(payload))

    def _cancel_pending(self) -> None:
        for future in tuple(self._pending.values()):
            if not future.done():
                future.cancel()
        self._pending.clear()

    def _fail_pending(self, error: ConnectionError) -> None:
        for future in tuple(self._pending.values()):
            if not future.done():
                future.set_exception(error)
        self._pending.clear()
