"""Phase 1 offline coverage for OneBot client, gateway, and parser split."""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import tests  # noqa: F401
from integrations.napcat.gateway import NapCatQQGateway, NapCatTransport
from integrations.onebot_v11.client import OneBotClient
from integrations.onebot_v11.parser import (
    parse_group_message_event,
    parse_private_message_event,
    parse_segments,
)
from integrations.onebot_v11.protocols import OneBotEvent


class _FakeTransport:
    def __init__(self) -> None:
        self.connected = True
        self.incoming: asyncio.Queue[str | bytes | BaseException] = asyncio.Queue()
        self.sent: list[str] = []
        self.close_count = 0

    async def connect(self) -> None:
        self.connected = True

    async def recv(self) -> str | bytes:
        item = await self.incoming.get()
        if isinstance(item, BaseException):
            self.connected = False
            raise item
        return item

    async def send(self, payload: str) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self.close_count += 1
        self.connected = False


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


class TestOneBotClientPhase1(unittest.IsolatedAsyncioTestCase):
    async def test_echo_matching_and_late_echo_discard(self) -> None:
        transport = _FakeTransport()
        client = OneBotClient(transport)
        call_task = asyncio.create_task(client.call_api("get_status", {}, timeout=0.2))
        while not transport.sent:
            await asyncio.sleep(0)
        request = json.loads(transport.sent[0])
        await transport.incoming.put(json.dumps({"status": "ok", "echo": request["echo"]}))
        response = await call_task
        self.assertEqual(response, {"status": "ok", "echo": request["echo"]})

        late = json.dumps({"status": "ok", "echo": request["echo"]})
        await transport.incoming.put(late)
        await asyncio.sleep(0.01)
        self.assertEqual(client.pending_count, 0)
        await client.close()

    async def test_disconnect_converges_pending_future_to_connection_error(self) -> None:
        transport = _FakeTransport()
        client = OneBotClient(transport)
        call_task = asyncio.create_task(client.call_api("get_status", {}, timeout=1.0))
        while not transport.sent:
            await asyncio.sleep(0)
        await transport.incoming.put(ConnectionError("offline"))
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
        await transport.incoming.put(
            json.dumps({"post_type": "message", "message_type": "private", "user_id": 7})
        )
        event = await event_task
        self.assertEqual((event.post_type, event.event_type), ("message", "private"))
        await client.close()


class TestNapCatTransportAndGatewayPhase1(unittest.IsolatedAsyncioTestCase):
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

        new_kwargs = NapCatTransport("ws://example", "secret", connect_factory=connect_new)._build_connect_kwargs()
        old_kwargs = NapCatTransport("ws://example", "secret", connect_factory=connect_old)._build_connect_kwargs()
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
        gateway = NapCatQQGateway(transport, client=client)  # type: ignore[arg-type]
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
        gateway = NapCatQQGateway(transport, client=client)  # type: ignore[arg-type]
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


class TestOneBotParserPhase1(unittest.TestCase):
    def test_array_and_cq_parser_returns_platform_only_string_ids(self) -> None:
        parsed = parse_group_message_event(
            {
                "group_id": 1,
                "user_id": 2,
                "self_id": 3,
                "message_id": 4,
                "sender": {"card": "群名片", "nickname": "昵称"},
                "message": [
                    {"type": "reply", "data": {"id": 5}},
                    {"type": "at", "data": {"qq": "3"}},
                    {"type": "text", "data": {"text": " hello "}},
                ],
            }
        )
        self.assertEqual((parsed.message_id, parsed.reply_message_id), ("4", "5"))
        self.assertTrue(parsed.is_at_bot)
        self.assertEqual(parsed.nickname, "群名片")
        cq = parse_segments("[CQ:reply,id=8][CQ:image,url=https://example.test/a.png] hi", self_id=3)
        self.assertEqual(cq[5], "8")
        self.assertEqual(cq[2], ["https://example.test/a.png"])

    def test_private_sender_remark_is_preserved(self) -> None:
        parsed = parse_private_message_event(
            {
                "user_id": 2,
                "self_id": 3,
                "message_id": 4,
                "sender": {"remark": "备注", "nickname": "昵称"},
                "message": [{"type": "text", "data": {"text": "hi"}}],
            }
        )
        self.assertEqual(parsed.nickname, "备注")

    def test_parser_module_has_no_core_import(self) -> None:
        module_path = Path(inspect.getfile(parse_segments))
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
        imported = {
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        imported.update(
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
            for alias in node.names
        )
        self.assertNotIn("core", imported)


if __name__ == "__main__":
    unittest.main()
