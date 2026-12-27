"""Offline unit tests for NapCatTransport and OneBotClient contracts."""

from __future__ import annotations

import asyncio
import json
import unittest

import tests  # noqa: F401
from integrations.napcat.gateway import NapCatQQGateway, NapCatTransport
from integrations.onebot_v11.client import OneBotClient


class _FakeTransport:
    def __init__(self) -> None:
        self._connected = True
        self.sent: list[str] = []
        self._incoming: asyncio.Queue[str] = asyncio.Queue()

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._connected = True

    async def recv(self) -> str:
        return await self._incoming.get()

    async def send(self, payload: str) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self._connected = False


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


if __name__ == "__main__":
    unittest.main()
