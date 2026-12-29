from __future__ import annotations

import asyncio
import io
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import main as main_module
from main import _parse_args, _start_control_stdio


class TestMuaiMainControl(unittest.IsolatedAsyncioTestCase):
    def test_parse_args_defaults_and_control_stdio_flag(self) -> None:
        self.assertFalse(_parse_args([]).control_stdio)
        self.assertTrue(_parse_args(["--control-stdio"]).control_stdio)

    async def test_control_stdio_sets_stop_event_without_stdout_reply(self) -> None:
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()
        fake_stdin = io.StringIO(json.dumps({"op": "shutdown"}) + "\n")
        fake_stdout = io.StringIO()
        with patch.object(sys, "stdin", fake_stdin), patch.object(sys, "stdout", fake_stdout):
            _start_control_stdio(loop, stop_event)
            await asyncio.wait_for(stop_event.wait(), timeout=1.0)
        self.assertTrue(stop_event.is_set())
        self.assertEqual(fake_stdout.getvalue(), "")

    async def test_main_without_control_stdio_keeps_manual_behavior(self) -> None:
        fake_lock = MagicMock()
        fake_lock.acquire.return_value = True
        fake_brain = MagicMock()
        fake_brain.start_background_services = AsyncMock()
        fake_brain.shutdown = AsyncMock()
        fake_adapter = MagicMock()
        fake_adapter.run_forever = AsyncMock()
        fake_adapter.close = AsyncMock()
        fake_settings = SimpleNamespace(
            runtime_dir=main_module.Path("."),
            bot_name="test-bot",
            enable_bilibili_adapter=False,
            enable_video_watcher=False,
            bili_credentials_path=main_module.Path("."),
        )

        with (
            patch.object(main_module, "settings", fake_settings),
            patch.object(main_module, "SingleInstanceLock", return_value=fake_lock),
            patch.object(main_module, "BotBrain", return_value=fake_brain),
            patch.object(main_module, "build_qq_adapter", return_value=fake_adapter),
            patch.object(main_module, "_start_control_stdio") as start_stdio_mock,
        ):
            await main_module.main(control_stdio=False)

        start_stdio_mock.assert_not_called()
        fake_adapter.run_forever.assert_awaited_once()
        fake_adapter.close.assert_awaited_once()
        fake_brain.shutdown.assert_awaited_once()
        fake_lock.release.assert_called_once()

    async def test_main_with_control_stdio_cancels_adapters_and_releases_lock(self) -> None:
        fake_lock = MagicMock()
        fake_lock.acquire.return_value = True
        fake_brain = MagicMock()
        fake_brain.start_background_services = AsyncMock()
        fake_brain.shutdown = AsyncMock()
        cancelled = False

        async def _blocking_run_forever() -> None:
            nonlocal cancelled
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled = True
                raise

        fake_adapter = MagicMock()
        fake_adapter.run_forever = AsyncMock(side_effect=_blocking_run_forever)
        fake_adapter.close = AsyncMock()
        fake_settings = SimpleNamespace(
            runtime_dir=main_module.Path("."),
            bot_name="test-bot",
            enable_bilibili_adapter=False,
            enable_video_watcher=False,
            bili_credentials_path=main_module.Path("."),
        )
        fake_stdin = io.StringIO(json.dumps({"op": "shutdown"}) + "\n")

        with (
            patch.object(main_module, "settings", fake_settings),
            patch.object(main_module, "SingleInstanceLock", return_value=fake_lock),
            patch.object(main_module, "BotBrain", return_value=fake_brain),
            patch.object(main_module, "build_qq_adapter", return_value=fake_adapter),
            patch.object(sys, "stdin", fake_stdin),
        ):
            await asyncio.wait_for(main_module.main(control_stdio=True), timeout=2.0)

        self.assertTrue(cancelled)
        fake_adapter.close.assert_awaited_once()
        fake_brain.shutdown.assert_awaited_once()
        fake_lock.release.assert_called_once()
