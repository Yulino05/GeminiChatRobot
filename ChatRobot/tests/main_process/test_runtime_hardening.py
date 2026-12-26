from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests  # noqa: F401
from adapters.napcat import NapCatAdapter
from core.brain import BotBrain
from core.config import Settings


class _Brain(BotBrain):
    def __init__(self) -> None:
        pass

    def register_adapter(self, adapter: object) -> None:
        return None


class _EmptyWebSocket:
    def __init__(self) -> None:
        self.closed = False

    def __aiter__(self) -> _EmptyWebSocket:
        return self

    async def __anext__(self) -> str:
        raise StopAsyncIteration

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
    async def test_napcat_clean_close_uses_backoff_before_reconnect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("NAPCAT_WS_URL=ws://127.0.0.1:1\n", encoding="utf-8")
            adapter = NapCatAdapter(Settings(env_path=env_path), _Brain())
            ws = _EmptyWebSocket()
            delays: list[float] = []

            async def _sleep(delay: float) -> None:
                delays.append(delay)
                adapter._stop_event.set()

            with (
                patch("adapters.napcat.websockets.connect", return_value=_ConnectionContext(ws)),
                patch("adapters.napcat.asyncio.sleep", side_effect=_sleep),
            ):
                await adapter.run_forever()

            self.assertEqual(delays, [2.0])
            self.assertFalse(adapter._pending_echoes)

    async def test_napcat_close_sets_stop_signal_and_closes_websocket(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("NAPCAT_WS_URL=ws://127.0.0.1:1\n", encoding="utf-8")
            adapter = NapCatAdapter(Settings(env_path=env_path), _Brain())
            ws = _EmptyWebSocket()
            adapter._ws = ws
            await adapter.close()
            self.assertTrue(adapter._stop_event.is_set())
            self.assertTrue(ws.closed)
            self.assertIsNone(adapter._ws)


if __name__ == "__main__":
    unittest.main()
