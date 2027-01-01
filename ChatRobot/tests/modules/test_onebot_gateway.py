"""Offline unit tests for NapCatTransport and OneBotClient contracts."""

from __future__ import annotations

import asyncio
import json
import logging
import unittest
from collections.abc import AsyncIterator
from typing import Any, cast

from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
from websockets.frames import Close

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

    async def test_connection_closed_ok_logs_info_not_warning(self) -> None:
        transport = _FakeTransport()
        client = OneBotClient(transport)
        call_task = asyncio.create_task(client.call_api("get_status", {}, timeout=1.0))
        while not transport.sent:
            await asyncio.sleep(0)
        with self.assertLogs("integrations.onebot_v11.client", level=logging.INFO) as captured:
            await transport._incoming.put(ConnectionClosedOK(Close(1000, "normal"), None))
            with self.assertRaises(ConnectionError):
                await call_task
        self.assertTrue(
            any(
                record.levelno == logging.INFO
                and "OneBot transport closed normally: ConnectionClosedOK" in record.getMessage()
                for record in captured.records
            )
        )
        self.assertFalse(any(record.levelno >= logging.WARNING for record in captured.records))
        self.assertEqual(client.pending_count, 0)
        await client.close()

    async def test_stubbed_connection_closed_ok_and_active_shutdown_log_info(self) -> None:
        class ConnectionClosedOK(Exception):  # noqa: N818
            pass

        transport = _FakeTransport()
        client = OneBotClient(transport)
        call_task = asyncio.create_task(client.call_api("get_status", {}, timeout=1.0))
        while not transport.sent:
            await asyncio.sleep(0)
        with self.assertLogs("integrations.onebot_v11.client", level=logging.INFO) as captured:
            await transport._incoming.put(ConnectionClosedOK("peer shutdown"))
            with self.assertRaises(ConnectionError):
                await call_task
        self.assertTrue(
            any(
                record.levelno == logging.INFO
                and "OneBot transport closed normally: ConnectionClosedOK" in record.getMessage()
                for record in captured.records
            )
        )
        self.assertFalse(any(record.levelno >= logging.WARNING for record in captured.records))
        await client.close()

        recv_entered = asyncio.Event()

        class _SignalRecvTransport(_FakeTransport):
            async def recv(self) -> str | bytes:
                recv_entered.set()
                return await super().recv()

        shutdown_transport = _SignalRecvTransport()
        shutdown_client = OneBotClient(shutdown_transport)
        shutdown_call = asyncio.create_task(shutdown_client.call_api("get_status", {}, timeout=1.0))
        await recv_entered.wait()
        shutdown_client._reader_stop.set()
        with self.assertLogs("integrations.onebot_v11.client", level=logging.INFO) as captured:
            await shutdown_transport._incoming.put(ConnectionError("closing socket"))
            with self.assertRaises(ConnectionError):
                await shutdown_call
        self.assertTrue(
            any(
                record.levelno == logging.INFO
                and "OneBot transport closed normally: ConnectionError" in record.getMessage()
                for record in captured.records
            )
        )
        self.assertFalse(any(record.levelno >= logging.WARNING for record in captured.records))
        await shutdown_client.close()

    async def test_abnormal_disconnect_logs_warning(self) -> None:
        transport = _FakeTransport()
        client = OneBotClient(transport)
        call_task = asyncio.create_task(client.call_api("get_status", {}, timeout=1.0))
        while not transport.sent:
            await asyncio.sleep(0)
        with self.assertLogs("integrations.onebot_v11.client", level=logging.INFO) as captured:
            await transport._incoming.put(ConnectionClosedError(Close(1006, "abnormal"), None))
            with self.assertRaises(ConnectionError):
                await call_task
        self.assertTrue(
            any(
                record.levelno == logging.WARNING
                and "OneBot transport disconnected: ConnectionClosedError" in record.getMessage()
                for record in captured.records
            )
        )
        await client.close()

    async def test_late_echo_discard_logs_sanitized_status_and_retcode_only(self) -> None:
        transport = _FakeTransport()
        client = OneBotClient(transport)
        await client._ensure_reader()
        late_payload = {
            "status": "failed",
            "retcode": 1400,
            "echo": "secret-echo-token",
            "wording": "secret_wording_details",
            "data": {
                "message_id": 987654,
                "user_id": 111222333,
                "group_id": 444555666,
                "message": "private_message_body",
            },
        }
        with self.assertLogs("integrations.onebot_v11.client", level=logging.WARNING) as captured:
            await transport._incoming.put(json.dumps(late_payload))
            await asyncio.sleep(0.02)
        joined = "\n".join(record.getMessage() for record in captured.records)
        self.assertIn("Late OneBot echo discarded: status=failed retcode=1400", joined)
        for forbidden in (
            "secret-echo-token",
            "secret_wording_details",
            "private_message_body",
            "111222333",
            "444555666",
            "987654",
        ):
            self.assertNotIn(forbidden, joined)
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
        gateway = NapCatQQGateway(
            cast(NapCatTransport, transport),
            client=cast(OneBotClient, client),
        )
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
        gateway = NapCatQQGateway(
            cast(NapCatTransport, transport),
            client=cast(OneBotClient, client),
        )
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

    def test_gateway_reconnect_max_backoff_default_override_and_clamping(self) -> None:
        transport = cast(NapCatTransport, _FakeTransport())
        self.assertEqual(NapCatQQGateway(transport).reconnect_max_backoff_seconds, 15.0)
        self.assertEqual(
            NapCatQQGateway(
                transport, reconnect_max_backoff_seconds=25.0
            ).reconnect_max_backoff_seconds,
            25.0,
        )
        for low_value in (1.5, 0.0, -5.0):
            self.assertEqual(
                NapCatQQGateway(
                    transport, reconnect_max_backoff_seconds=low_value
                ).reconnect_max_backoff_seconds,
                2.0,
            )
        for non_finite in (float("nan"), float("inf"), float("-inf")):
            self.assertEqual(
                NapCatQQGateway(
                    transport, reconnect_max_backoff_seconds=non_finite
                ).reconnect_max_backoff_seconds,
                15.0,
            )

    async def test_gateway_run_forever_exponential_backoff_anti_storm_and_aligned_logs(
        self,
    ) -> None:
        class _FailingConnectTransport(_FakeTransport):
            async def connect(self) -> None:
                raise OSError("connection refused")

        transport = _FailingConnectTransport()
        client = _FakeClient([])
        gateway = NapCatQQGateway(
            cast(NapCatTransport, transport),
            client=cast(OneBotClient, client),
        )
        observed_delays: list[float] = []

        async def _fake_wait_for_stop(stop_event: asyncio.Event, delay: float) -> bool:
            del stop_event
            observed_delays.append(delay)
            return len(observed_delays) >= 5

        gateway._wait_for_stop = _fake_wait_for_stop  # type: ignore[method-assign]
        stop_event = asyncio.Event()

        async def _on_event(event: OneBotEvent) -> None:
            del event

        with self.assertLogs("integrations.napcat.gateway", level=logging.INFO) as captured:
            await gateway.run_forever(_on_event, stop_event=stop_event)

        self.assertEqual(observed_delays, [2.0, 4.0, 8.0, 15.0, 15.0])
        warning_messages = [
            record.getMessage() for record in captured.records if record.levelno == logging.WARNING
        ]
        self.assertEqual(
            warning_messages,
            [
                "NapCat connection ended: OSError, retrying in 2 seconds",
                "NapCat connection ended: OSError, retrying in 4 seconds",
                "NapCat connection ended: OSError, retrying in 8 seconds",
                "NapCat connection ended: OSError, retrying in 15 seconds",
                "NapCat connection ended: OSError, retrying in 15 seconds",
            ],
        )
        await gateway.close()

    async def test_gateway_first_round_clean_disconnect_aligns_log_and_custom_cap(self) -> None:
        class _ConnectOnceThenFailTransport(_FakeTransport):
            def __init__(self) -> None:
                super().__init__()
                self.attempts = 0

            async def connect(self) -> None:
                self.attempts += 1
                if self.attempts == 1:
                    self._connected = True
                    return
                raise ConnectionRefusedError("still down")

        transport = _ConnectOnceThenFailTransport()
        client = _FakeClient([])
        gateway = NapCatQQGateway(
            cast(NapCatTransport, transport),
            client=cast(OneBotClient, client),
            reconnect_max_backoff_seconds=10.0,
        )
        observed_delays: list[float] = []

        async def _fake_wait_for_stop(stop_event: asyncio.Event, delay: float) -> bool:
            del stop_event
            observed_delays.append(delay)
            return len(observed_delays) >= 4

        gateway._wait_for_stop = _fake_wait_for_stop  # type: ignore[method-assign]
        stop_event = asyncio.Event()

        async def _on_event(event: OneBotEvent) -> None:
            del event

        with self.assertLogs("integrations.napcat.gateway", level=logging.INFO) as captured:
            await gateway.run_forever(_on_event, stop_event=stop_event)

        self.assertEqual(observed_delays, [2.0, 4.0, 8.0, 10.0])
        self.assertEqual(
            [(record.levelno, record.getMessage()) for record in captured.records],
            [
                (logging.INFO, "NapCat event stream ended, retrying in 2 seconds"),
                (
                    logging.WARNING,
                    "NapCat connection ended: ConnectionRefusedError, retrying in 4 seconds",
                ),
                (
                    logging.WARNING,
                    "NapCat connection ended: ConnectionRefusedError, retrying in 8 seconds",
                ),
                (
                    logging.WARNING,
                    "NapCat connection ended: ConnectionRefusedError, retrying in 10 seconds",
                ),
            ],
        )
        await gateway.close()

    async def test_gateway_stop_event_during_disconnect_skips_retry_log_and_wait(self) -> None:
        stop_event = asyncio.Event()

        class _StopOnConnectTransport(_FakeTransport):
            async def connect(self) -> None:
                stop_event.set()
                raise OSError("shutting down")

        transport = _StopOnConnectTransport()
        client = _FakeClient([])
        gateway = NapCatQQGateway(
            cast(NapCatTransport, transport),
            client=cast(OneBotClient, client),
        )
        observed_delays: list[float] = []

        async def _fake_wait_for_stop(stop_event: asyncio.Event, delay: float) -> bool:
            del stop_event
            observed_delays.append(delay)
            return True

        gateway._wait_for_stop = _fake_wait_for_stop  # type: ignore[method-assign]

        async def _on_event(event: OneBotEvent) -> None:
            del event

        with self.assertNoLogs("integrations.napcat.gateway", level=logging.INFO):
            await gateway.run_forever(_on_event, stop_event=stop_event)

        self.assertEqual(observed_delays, [])
        await gateway.close()


if __name__ == "__main__":
    unittest.main()
