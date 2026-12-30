from __future__ import annotations

import asyncio
import unittest
from typing import Any

import tests  # noqa: F401
from integrations.napcat.gateway import NapCatQQGateway, NapCatTransport
from main import _CompactConsoleFormatter, _run_bili_startup_credential_check


class _FakeStartupAdapter:
    def __init__(self, *, stopped: bool = False) -> None:
        self._connected = asyncio.Event()
        self._stopped = stopped

    @property
    def is_stopped(self) -> bool:
        return self._stopped

    async def wait_until_connected(self, timeout: float = 15.0) -> bool:
        if self._stopped:
            return False
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=timeout)
        except TimeoutError:
            return False
        return self._connected.is_set() and not self._stopped


class _EmptyWebSocket:
    def __init__(self) -> None:
        self.closed = False

    async def recv(self) -> str:
        raise ConnectionError("closed")

    async def send(self, payload: str) -> None:
        del payload

    async def close(self) -> None:
        self.closed = True


class _ConnectionContext:
    def __init__(self, ws: _EmptyWebSocket) -> None:
        self.ws = ws

    async def __aenter__(self) -> _EmptyWebSocket:
        return self.ws

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


class TestRuntimeHardening(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_clean_close_uses_backoff_before_reconnect(self) -> None:
        ws = _EmptyWebSocket()
        transport = NapCatTransport(
            "ws://127.0.0.1:1",
            connect_factory=lambda _url, **_kwargs: _ConnectionContext(ws),
        )
        gateway = NapCatQQGateway(transport)
        delays: list[float] = []
        stop_event = asyncio.Event()

        async def _fake_wait_for_stop(_event: asyncio.Event, delay: float) -> bool:
            delays.append(delay)
            stop_event.set()
            return True

        gateway._wait_for_stop = _fake_wait_for_stop

        async def _on_event(event: Any) -> None:
            del event

        await gateway.run_forever(_on_event, stop_event=stop_event)

        self.assertEqual(delays, [2.0])
        self.assertTrue(ws.closed)

    async def test_gateway_close_sets_stop_signal_and_closes_transport(self) -> None:
        ws = _EmptyWebSocket()
        transport = NapCatTransport(
            "ws://127.0.0.1:1",
            connect_factory=lambda _url, **_kwargs: _ConnectionContext(ws),
        )
        await transport.connect()
        gateway = NapCatQQGateway(transport)
        await gateway.close()
        self.assertTrue(gateway.is_stopped)
        self.assertTrue(ws.closed)
        self.assertFalse(transport.connected)

    async def test_bili_startup_credential_check_waits_for_qq_connection(self) -> None:
        adapter = _FakeStartupAdapter()
        events: list[str] = []

        class _FakeBiliAdapter:
            async def refresh_credentials_if_needed(self) -> None:
                events.append("bili_refresh")

        async def _connect_soon() -> None:
            await asyncio.sleep(0.01)
            events.append("qq_connected")
            adapter._connected.set()

        await asyncio.gather(
            _connect_soon(),
            _run_bili_startup_credential_check(
                adapter,
                _FakeBiliAdapter(),
                timeout=1.0,
            ),
        )
        self.assertEqual(events, ["qq_connected", "bili_refresh"])

    async def test_bili_startup_credential_check_skips_when_stopped(self) -> None:
        adapter = _FakeStartupAdapter(stopped=True)
        called = False

        class _FakeBiliAdapter:
            async def refresh_credentials_if_needed(self) -> None:
                nonlocal called
                called = True

        await _run_bili_startup_credential_check(
            adapter,
            _FakeBiliAdapter(),
            timeout=0.5,
        )
        self.assertFalse(called)

    def test_bili_logger_short_name_is_compact(self) -> None:
        self.assertEqual(_CompactConsoleFormatter._short_name("muai.bili.client"), "bili.client")
        self.assertEqual(_CompactConsoleFormatter._short_name("muai.bili.reader"), "bili.reader")


if __name__ == "__main__":
    unittest.main()
