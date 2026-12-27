"""Offline compatibility baseline for the legacy NapCat adapter."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401
from adapters.napcat import NapCatAdapter
from core.config import Settings
from integrations.napcat.gateway import NapCatQQGateway, NapCatTransport


class _Brain:
    def register_adapter(self, adapter: object) -> None:
        del adapter


class _WebSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed = False

    async def send(self, payload: str) -> None:
        self.sent.append(payload)

    async def close(self) -> None:
        self.closed = True


class TestOneBotGatewayContracts(unittest.TestCase):
    def test_gateway_and_transport_are_concrete_phase_1_implementations(self) -> None:
        self.assertFalse(getattr(NapCatTransport, "_is_protocol", False))
        self.assertFalse(getattr(NapCatQQGateway, "_is_protocol", False))
        self.assertTrue(callable(NapCatTransport))
        self.assertTrue(callable(NapCatQQGateway))

    def test_legacy_connect_kwargs_preserve_heartbeat_size_and_auth(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text(
                "NAPCAT_WS_URL=ws://127.0.0.1:1\nNAPCAT_ACCESS_TOKEN=test-token\n",
                encoding="utf-8",
            )
            adapter = NapCatAdapter(Settings(env_path=env_path), _Brain())
            kwargs = adapter._build_ws_connect_kwargs()
            self.assertEqual(kwargs["ping_interval"], 20)
            self.assertEqual(kwargs["ping_timeout"], 20)
            self.assertEqual(kwargs["max_size"], 16 * 1024 * 1024)
            header_key = "additional_headers" if "additional_headers" in kwargs else "extra_headers"
            self.assertEqual(kwargs[header_key], {"Authorization": "Bearer test-token"})

    async def _call_api_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("NAPCAT_WS_URL=ws://127.0.0.1:1\n", encoding="utf-8")
            adapter = NapCatAdapter(Settings(env_path=env_path), _Brain())
            ws = _WebSocket()
            adapter._ws = ws
            call_task = asyncio.create_task(adapter.call_api("get_status", {}, timeout=0.2))
            while not ws.sent:
                await asyncio.sleep(0)
            request = json.loads(ws.sent[0])
            await adapter._handle_ws_payload(
                json.dumps({"status": "ok", "retcode": 0, "data": {}, "echo": request["echo"]})
            )
            response = await call_task
            self.assertEqual(response, {"status": "ok", "retcode": 0, "data": {}, "echo": request["echo"]})
            self.assertFalse(adapter._pending_echoes)

    def test_legacy_call_api_correlates_echo(self) -> None:
        asyncio.run(self._call_api_round_trip())

    async def _call_api_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("NAPCAT_WS_URL=ws://127.0.0.1:1\n", encoding="utf-8")
            adapter = NapCatAdapter(Settings(env_path=env_path), _Brain())
            adapter._ws = _WebSocket()
            response = await adapter.call_api("get_status", {}, timeout=0.01)
            self.assertIsNone(response)
            self.assertFalse(adapter._pending_echoes)

    def test_legacy_call_api_timeout_cleans_pending_echo(self) -> None:
        asyncio.run(self._call_api_timeout())


if __name__ == "__main__":
    unittest.main()
