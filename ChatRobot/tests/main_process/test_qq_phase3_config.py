from __future__ import annotations

import inspect
import os
import tempfile
import unittest
from pathlib import Path

import main
from core.config import Settings


class TestQQPhase3Config(unittest.TestCase):
    def test_main_uses_factory_and_public_lifecycle_only(self) -> None:
        source = inspect.getsource(main)
        self.assertIn("build_qq_adapter", source)
        self.assertNotIn("NapCatAdapter", source)
        self.assertNotIn("._stop_event", source)

    def test_qq_adapter_impl_is_startup_only_and_in_platform_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("QQ_ADAPTER_IMPL=modular\n", encoding="utf-8")
            settings = Settings(env_path=env_path)
            self.assertEqual(settings.qq_adapter_impl, "modular")
            self.assertEqual(settings.platform_config.qq_adapter_impl, "modular")

            env_path.write_text("QQ_ADAPTER_IMPL=experimental\n", encoding="utf-8")
            mtime_ns = env_path.stat().st_mtime_ns + 1_000_000
            os.utime(env_path, ns=(mtime_ns, mtime_ns))
            self.assertTrue(settings.reload_if_changed())
            self.assertEqual(settings.qq_adapter_impl, "modular")

    def test_invalid_or_removed_qq_adapter_impl_falls_back_to_modular(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("QQ_ADAPTER_IMPL=legacy\n", encoding="utf-8")
            settings = Settings(env_path=env_path)
            self.assertEqual(settings.qq_adapter_impl, "modular")
