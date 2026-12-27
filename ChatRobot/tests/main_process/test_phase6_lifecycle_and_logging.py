"""Phase 6 日志命名空间与 B 站关闭顺序离线测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from adapters.bilibili import BilibiliAdapter
from integrations.bilibili import BiliAuthManager
from main import _CompactConsoleFormatter


class _Client:
    def __init__(self) -> None:
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1


class TestPhase6LifecycleAndLogging(unittest.IsolatedAsyncioTestCase):
    def test_bili_logger_short_name_is_compact(self) -> None:
        self.assertEqual(_CompactConsoleFormatter._short_name("muai.bili.client"), "bili.client")
        self.assertEqual(_CompactConsoleFormatter._short_name("muai.bili.reader"), "bili.reader")

    async def test_bili_adapter_close_is_idempotent_and_stops_polling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = SimpleNamespace(
                runtime_dir=root / "runtime",
                bili_credentials_path=root / "credentials.json",
                bili_dry_run=True,
                bili_comment_mode="at_only",
                enable_bilibili_adapter=True,
                bili_allowed_video_oids=set(),
                bili_allowed_user_mids=set(),
            )
            client = _Client()
            adapter = BilibiliAdapter(
                cfg,
                object(),
                client=client,
                auth=BiliAuthManager(cfg.bili_credentials_path),
                send_delay_range=(0.0, 0.0),
            )
            await adapter.close()
            await adapter.close()
            self.assertTrue(adapter._stop_event.is_set())
            self.assertEqual(client.close_calls, 1)


if __name__ == "__main__":
    unittest.main()

