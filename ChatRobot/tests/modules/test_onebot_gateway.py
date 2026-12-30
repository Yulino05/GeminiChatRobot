"""Offline unit tests for NapCatTransport and OneBotClient contracts."""

from __future__ import annotations

import asyncio
import json
import unittest
from collections.abc import AsyncIterator
from typing import Any

import tests  # noqa: F401
from integrations.napcat.gateway import NapCatQQGateway, NapCatTransport
from integrations.onebot_v11.client import OneBotClient
from integrations.onebot_v11.protocols import OneBotEvent


class _FakeTransport:
    def __init__(self) -> None:
        self._connected = True
        self.sent: list[str] = []
        self._incoming: asyncio.Queue[str | bytes | BaseException] = asyncio.Queue()
        self.close_count = 0

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._connected = True

    async def recv(self) -> str | bytes:
        item = await self._incoming.get()
        if isinstance(item, BaseException):
            self._connected = False
            raise item
        return item

    async def send(self, payload: str) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self.close_count += 1
        self._connected = False


class _RecordingTransport(_FakeTransport):
    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self.events = events

    async def close(self) -> None:
        self.events.append("transport.close")
        await super().close()


class _FakeClient:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.responses: list[dict[str, Any]] = []
        self.close_count = 0

    async def call_api(self, action: str, params: dict[str, Any]) -> dict[str, Any] | None:
        self.events.append(f"call:{action}:{params}")
        return self.responses.pop(0) if self.responses else None

    async def iter_events(self, stop_event: asyncio.Event) -> AsyncIterator[OneBotEvent]:
        del stop_event
        if False:
            yield OneBotEvent("", "", {})

    async def close(self) -> None:
        self.close_count += 1
        self.events.append("client.close")


class TestOneBotGatewayContracts(unittest.TestCase):
    def test_gateway_and_transport_are_concrete_implementations(self) -> None:
        self.assertFalse(getattr(NapCatTransport, "_is_protocol", False))
        self.assertFalse(getattr(NapCatQQGateway, "_is_protocol", False))
        self.assertTrue(callable(NapCatTransport))
        self.assertTrue(callable(NapCatQQGateway))

    def test_transport_connect_kwargs_preserve_heartbeat_size_and_auth(self) -> None:
        transport = NapCatTransport("ws://127.0.0.1:1", "test-token")
        kwargs = transport._build_connect_kwargs()
        self.assertEqual(kwargs["ping_interval"], 20)
        self.assertEqual(kwargs["ping_timeout"], 20)
        self.assertEqual(kwargs["max_size"], 16 * 1024 * 1024)
        header_key = "additional_headers" if "additional_headers" in kwargs else "extra_headers"
        self.assertEqual(kwargs[header_key], {"Authorization": "Bearer test-token"})

    async def _call_api_round_trip(self) -> None:
        transport = _FakeTransport()
        client = OneBotClient(transport)
        try:
            call_task = asyncio.create_task(client.call_api("get_status", {}, timeout=0.5))
            while not transport.sent:
                await asyncio.sleep(0)
            request = json.loads(transport.sent[0])
            await transport._incoming.put(
                json.dumps({"status": "ok", "retcode": 0, "data": {}, "echo": request["echo"]})
            )
            response = await call_task
            self.assertEqual(
                response, {"status": "ok", "retcode": 0, "data": {}, "echo": request["echo"]}
            )
            self.assertEqual(client.pending_count, 0)
        finally:
            await client.close()

    def test_call_api_correlates_echo(self) -> None:
        asyncio.run(self._call_api_round_trip())

    async def _call_api_timeout(self) -> None:
        transport = _FakeTransport()
        client = OneBotClient(transport)
        try:
            response = await client.call_api("get_status", {}, timeout=0.01)
            self.assertIsNone(response)
            self.assertEqual(client.pending_count, 0)
        finally:
            await client.close()

    def test_call_api_timeout_cleans_pending_echo(self) -> None:
        asyncio.run(self._call_api_timeout())


class TestOneBotClient(unittest.IsolatedAsyncioTestCase):
    async def test_echo_matching_and_late_echo_discard(self) -> None:
        transport = _FakeTransport()
        client = OneBotClient(transport)
        call_task = asyncio.create_task(client.call_api("get_status", {}, timeout=0.2))
        while not transport.sent:
            await asyncio.sleep(0)
        request = json.loads(transport.sent[0])
        await transport._incoming.put(json.dumps({"status": "ok", "echo": request["echo"]}))
        response = await call_task
        self.assertEqual(response, {"status": "ok", "echo": request["echo"]})

        late = json.dumps({"status": "ok", "echo": request["echo"]})
        await transport._incoming.put(late)
        await asyncio.sleep(0.01)
        self.assertEqual(client.pending_count, 0)
        await client.close()

    async def test_disconnect_converges_pending_future_to_connection_error(self) -> None:
        transport = _FakeTransport()
        client = OneBotClient(transport)
        call_task = asyncio.create_task(client.call_api("get_status", {}, timeout=1.0))
        while not transport.sent:
            await asyncio.sleep(0)
        await transport._incoming.put(ConnectionError("offline"))
        with self.assertRaises(ConnectionError):
            await call_task
        self.assertEqual(client.pending_count, 0)
        await client.close()

    async def test_close_cancels_pending_and_does_not_close_transport(self) -> None:
        transport = _FakeTransport()
        client = OneBotClient(transport)
        call_task = asyncio.create_task(client.call_api("get_status", {}, timeout=1.0))
        while not transport.sent:
            await asyncio.sleep(0)
        await client.close()
        with self.assertRaises(asyncio.CancelledError):
            await call_task
        self.assertEqual(transport.close_count, 0)
        await client.close()

    async def test_iter_events_dispatches_one_event_from_single_reader(self) -> None:
        transport = _FakeTransport()
        client = OneBotClient(transport)
        stop_event = asyncio.Event()

        async def read_one() -> OneBotEvent:
            async for event in client.iter_events(stop_event):
                stop_event.set()
                return event
            raise AssertionError("event stream ended")

        event_task = asyncio.create_task(read_one())
        await transport._incoming.put(
            json.dumps({"post_type": "message", "message_type": "private", "user_id": 7})
        )
        event = await event_task
        self.assertEqual((event.post_type, event.event_type), ("message", "private"))
        await client.close()


class TestNapCatTransportAndGateway(unittest.IsolatedAsyncioTestCase):
    def test_transport_kwargs_support_both_websocket_header_names(self) -> None:
        def connect_new(
            url: str,
            *,
            additional_headers: dict[str, str],
            ping_interval: int,
            ping_timeout: int,
            max_size: int,
        ) -> None:
            del url, additional_headers, ping_interval, ping_timeout, max_size

        def connect_old(
            url: str,
            *,
            extra_headers: dict[str, str],
            ping_interval: int,
            ping_timeout: int,
            max_size: int,
        ) -> None:
            del url, extra_headers, ping_interval, ping_timeout, max_size

        new_kwargs = NapCatTransport(
            "ws://example", "secret", connect_factory=connect_new
        )._build_connect_kwargs()
        old_kwargs = NapCatTransport(
            "ws://example", "secret", connect_factory=connect_old
        )._build_connect_kwargs()
        self.assertEqual(new_kwargs["additional_headers"], {"Authorization": "Bearer secret"})
        self.assertEqual(old_kwargs["extra_headers"], {"Authorization": "Bearer secret"})
        for kwargs in (new_kwargs, old_kwargs):
            self.assertEqual(kwargs["ping_interval"], 20)
            self.assertEqual(kwargs["ping_timeout"], 20)
            self.assertEqual(kwargs["max_size"], 16 * 1024 * 1024)

    async def test_gateway_close_orders_client_before_transport_and_is_idempotent(self) -> None:
        events: list[str] = []
        transport = _RecordingTransport(events)
        client = _FakeClient(events)
        gateway = NapCatQQGateway(transport, client=client)
        await gateway.close()
        await gateway.close()
        self.assertEqual(events, ["client.close", "transport.close"])
        self.assertTrue(gateway.is_stopped)

    async def test_gateway_send_and_fetch_use_public_client_contract(self) -> None:
        events: list[str] = []
        transport = _FakeTransport()
        client = _FakeClient(events)
        client.responses = [
            {"status": "ok", "data": {"message_id": 55}},
            {
                "status": "ok",
                "data": {
                    "message_id": 56,
                    "raw_message": "hi",
                    "sender": {"nickname": "昵称", "card": "群名片"},
                    "message": [{"type": "text", "data": {"text": "hi"}}],
                },
            },
        ]
        gateway = NapCatQQGateway(transport, client=client)
        message_id = await gateway.send_message(
            target_id="123",
            message=[{"type": "text", "data": {"text": "hello"}}],
            is_private=True,
            reply_message_id="9",
        )
        fetched = await gateway.fetch_message("56")
        self.assertEqual(message_id, "55")
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual((fetched.sender_nickname, fetched.sender_card), ("昵称", "群名片"))
        self.assertIn("call:send_private_msg", events[0])
        await gateway.close()


if __name__ == "__main__":
    unittest.main()
