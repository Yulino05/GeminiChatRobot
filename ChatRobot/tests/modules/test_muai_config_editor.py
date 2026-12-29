from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.muai_config_editor import MASK, ConfigEditor, ConfigValidationError

from core.config import Settings


class TestMuaiConfigEditor(unittest.TestCase):
    def test_schema_has_confirmed_fifteen_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            editor = ConfigEditor(Path(tmpdir) / ".env")
            self.assertEqual(len(editor.schema()), 15)
            self.assertEqual(editor.schema()[0]["key"], "NAPCAT_WS_URL")

    def test_sensitive_get_and_mask_does_not_write_placeholder(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            env.write_text(
                "# keep\nGEMINI_API_KEY=secret-value\nBOT_NAME=still-here\n", encoding="utf-8"
            )
            editor = ConfigEditor(env)
            values = editor.get()
            self.assertTrue(values["GEMINI_API_KEY"]["is_sensitive"])
            self.assertTrue(values["GEMINI_API_KEY"]["has_value"])
            self.assertEqual(values["GEMINI_API_KEY"]["masked"], MASK)
            result = editor.update({"GEMINI_API_KEY": MASK, "GROUP_COOLDOWN_SECONDS": "9"})
            self.assertFalse(result["restart_required"])
            content = env.read_text(encoding="utf-8")
            self.assertIn("GEMINI_API_KEY=secret-value", content)
            self.assertIn("GROUP_COOLDOWN_SECONDS=9", content)
            self.assertIn("# keep", content)
            self.assertIn("BOT_NAME=still-here", content)

    def test_url_and_unknown_key_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            editor = ConfigEditor(Path(tmpdir) / ".env")
            with self.assertRaises(ConfigValidationError):
                editor.validate({"NAPCAT_WS_URL": "http://127.0.0.1:3001"})
            with self.assertRaises(ConfigValidationError):
                editor.validate({"NAPCAT_WS_URL": "ws://"})
            with self.assertRaises(ConfigValidationError):
                editor.validate({"NOT_A_CONFIG_KEY": "true"})

    def test_backup_atomic_update_and_restart_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            env.write_text(
                "# first\nNAPCAT_WS_URL=ws://127.0.0.1:3001\nUNTOUCHED=x\n", encoding="utf-8"
            )
            editor = ConfigEditor(env)
            result = editor.update(
                {
                    "NAPCAT_WS_URL": "wss://localhost:3443",
                    "GEMINI_MODEL": "new-model",
                }
            )
            self.assertTrue(result["restart_required"])
            self.assertTrue(env.with_name(".env.bak").is_file())
            self.assertIn("# first", env.read_text(encoding="utf-8"))
            self.assertIn("UNTOUCHED=x", env.read_text(encoding="utf-8"))
            self.assertIn("wss://localhost:3443", env.read_text(encoding="utf-8"))

    def test_restart_required_keys_do_not_half_hot_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            env.write_text(
                "GEMINI_API_KEY=old-key\nGEMINI_MODEL=old-model\n"
                "ENABLE_BILIBILI_ADAPTER=false\nBILI_DRY_RUN=true\n",
                encoding="utf-8",
            )
            settings = Settings(env_path=env)
            time.sleep(0.05)
            env.write_text(
                "GEMINI_API_KEY=new-key\nGEMINI_MODEL=new-model\n"
                "ENABLE_BILIBILI_ADAPTER=true\nBILI_DRY_RUN=false\n",
                encoding="utf-8",
            )
            self.assertTrue(settings.reload_if_changed())
            self.assertEqual(settings.gemini_api_key, "old-key")
            self.assertEqual(settings.gemini_model, "old-model")
            self.assertFalse(settings.enable_bilibili_adapter)
            self.assertTrue(settings.bili_dry_run)

    def test_atomic_replace_failure_keeps_original_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            original = "# keep\nGROUP_COOLDOWN_SECONDS=5\n"
            env.write_text(original, encoding="utf-8")
            editor = ConfigEditor(env)
            with patch("tools.muai_config_editor.os.replace", side_effect=OSError("synthetic")):
                with self.assertRaises(OSError):
                    editor.update({"GROUP_COOLDOWN_SECONDS": "9"})
            self.assertEqual(env.read_text(encoding="utf-8"), original)
            self.assertEqual(env.with_name(".env.bak").read_text(encoding="utf-8"), original)
            self.assertEqual(list(Path(tmpdir).glob("*.tmp")), [])

    def test_temp_write_failure_keeps_original_file_and_cleans_temp(self) -> None:
        class _FailingHandle:
            def __init__(self, fd: int) -> None:
                self._fd = fd

            def __enter__(self) -> _FailingHandle:
                return self

            def __exit__(self, *args: object) -> None:
                import os

                os.close(self._fd)

            def write(self, _data: str) -> int:
                raise OSError("disk full")

        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            original = "# keep\nGROUP_COOLDOWN_SECONDS=5\n"
            env.write_text(original, encoding="utf-8")
            editor = ConfigEditor(env)
            with patch(
                "tools.muai_config_editor.os.fdopen",
                side_effect=lambda fd, *_a, **_kw: _FailingHandle(fd),
            ):
                with self.assertRaises(OSError):
                    editor.update({"GROUP_COOLDOWN_SECONDS": "9"})
            self.assertEqual(env.read_text(encoding="utf-8"), original)
            self.assertEqual(env.with_name(".env.bak").read_text(encoding="utf-8"), original)
            self.assertEqual(list(Path(tmpdir).glob("*.tmp")), [])
