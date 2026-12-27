""".env 配置解析（兼容纯数字与命名空间 ID）、热重载与非法配置容错回退单元测试。"""

from __future__ import annotations

import tempfile
import time
import unittest
import warnings
from pathlib import Path

import tests  # noqa: F401
from core.config import Settings
from core.config_values import (
    LLMConfig,
    MemoryConfig,
    PathConfig,
    PlatformConfig,
    SafetyConfig,
    read_env_file,
)


class TestConfigHotReload(unittest.TestCase):
    def test_explicit_legacy_config_emits_one_migration_warning_each(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            env.write_text(
                "USE_NATIVE_MULTITURN=false\nOWNER_IDS=12345\nCONTEXT_MODE=legacy_split\n",
                encoding="utf-8",
            )
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", DeprecationWarning)
                cfg = Settings(env_path=env)
                cfg.reload_if_changed(force=True, quiet=True)
            deprecated = [item for item in caught if item.category is DeprecationWarning]
            self.assertEqual(len(deprecated), 3)
            messages = "\n".join(str(item.message) for item in deprecated)
            self.assertIn("ENABLE_NATIVE_MULTITURN", messages)
            self.assertIn("OWNER_QQ", messages)
            self.assertIn("CONTEXT_MODE=chronological", messages)
            self.assertIn("v0.7.0", messages)
            self.assertTrue(all(Path(item.filename).name != "config.py" for item in deprecated))

    def test_current_config_keys_and_values_emit_no_deprecation_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            env.write_text(
                "ENABLE_NATIVE_MULTITURN=true\nOWNER_QQ=12345\nCONTEXT_MODE=chronological\n",
                encoding="utf-8",
            )
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", DeprecationWarning)
                cfg = Settings(env_path=env)
            self.assertFalse(
                [item for item in caught if item.category is DeprecationWarning],
                msg="current configuration should not emit legacy warnings",
            )
            self.assertTrue(cfg.enable_native_multiturn)
            self.assertEqual(cfg.context_mode, "chronological")

    def test_config_values_read_env_file_and_settings_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_env = Path(tmpdir) / ".env"
            tmp_env.write_text(
                '# comment\nGEMINI_MODEL="snapshot-model"\nENABLE_BILI_AUTO_BROWSE=true\n'
                "ENABLE_CROSS_PLATFORM_IDENTITY_LINKS=true\nCONTEXT_LIMIT=18\n",
                encoding="utf-8",
            )
            self.assertEqual(read_env_file(tmp_env)["GEMINI_MODEL"], "snapshot-model")
            cfg = Settings(env_path=tmp_env)

            self.assertIsInstance(cfg.path_config, PathConfig)
            self.assertIsInstance(cfg.llm_config, LLMConfig)
            self.assertIsInstance(cfg.platform_config, PlatformConfig)
            self.assertIsInstance(cfg.memory_config, MemoryConfig)
            self.assertIsInstance(cfg.safety_config, SafetyConfig)
            self.assertEqual(cfg.path_config.env_path, tmp_env)
            self.assertEqual(cfg.llm_config.model, "snapshot-model")
            self.assertEqual(
                cfg.platform_config.enable_bili_auto_browse, cfg.enable_bili_auto_browse
            )
            self.assertEqual(
                cfg.memory_config.enable_cross_platform_identity_links,
                cfg.enable_cross_platform_identity_links,
            )
            self.assertEqual(cfg.safety_config.context_limit, cfg.context_limit)

    def test_env_example_documents_temperature_switches(self) -> None:
        example = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
        self.assertIn("GEMINI_CHAT_TEMPERATURE=", example)
        self.assertIn("GEMINI_BG_TEMPERATURE=", example)

    def test_env_hot_reload_and_namespaced_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_env = Path(tmpdir) / ".env"
            tmp_env.write_text(
                "BOT_NAME=及其喵\nALLOWED_GROUPS=111\nRANDOM_REPLY_PROBABILITY=0.05\nCONTEXT_LIMIT=20\n"
                "CONTEXT_MODE=chronological\nCONTEXT_WINDOW_SIZE=35\nINJECT_PROFILES_MODE=minimal\nPROMPT_PROFILE=slim\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=tmp_env)
            self.assertEqual(cfg.allowed_groups, {"qq:group:111"})
            self.assertEqual(cfg.context_limit, 20)
            self.assertEqual(cfg.context_mode, "chronological")
            self.assertEqual(cfg.context_window_size, 35)
            self.assertEqual(cfg.inject_profiles_mode, "minimal")
            self.assertEqual(cfg.prompt_profile, "slim")
            self.assertFalse(cfg.reload_if_changed())

            time.sleep(0.05)
            tmp_env.write_text(
                "BOT_NAME=新糖糖\nALLOWED_GROUPS=111,bilibili:group:90001\nALLOWED_PRIVATE_USERS=888，discord:user:alice\n"
                "RANDOM_REPLY_PROBABILITY=0.15\n"
                "GROUP_REPLY_PROBABILITIES=111：0.02，bilibili:group:90001:0\nGROUP_COOLDOWN_SECONDS=10\n"
                "DIRECT_COOLDOWN_SECONDS=3.5\nREPLY_DELAY_SECONDS=1.5~4.0\n"
                "GROUP_COOLDOWNS=qq:group:111：3，222:30\nCONTEXT_LIMIT=abc\nAUTO_CAPTION_IMAGES=true\n"
                "ENABLE_TOKEN_LEDGER=true\n",
                encoding="utf-8",
            )
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.bot_name, "新糖糖")
            self.assertEqual(cfg.allowed_groups, {"qq:group:111", "bilibili:group:90001"})
            self.assertEqual(cfg.allowed_private_users, {"qq:user:888", "discord:user:alice"})
            self.assertEqual(cfg.at_cooldown_seconds, 3.5)
            self.assertEqual(cfg.reply_delay_range, (1.5, 4.0))
            self.assertAlmostEqual(cfg.random_reply_probability, 0.15)
            self.assertAlmostEqual(cfg.get_reply_probability("qq:group:111"), 0.02)
            self.assertEqual(cfg.get_reply_probability("bilibili:group:90001"), 0.0)
            self.assertAlmostEqual(cfg.get_reply_probability("qq:group:333"), 0.15)
            self.assertEqual(cfg.get_group_cooldown("qq:group:111"), 3.0)
            self.assertEqual(cfg.get_group_cooldown("qq:group:222"), 30.0)
            self.assertEqual(cfg.get_group_cooldown("qq:group:333"), 10.0)
            self.assertEqual(cfg.context_limit, 20)
            self.assertTrue(cfg.auto_caption_images)
            self.assertTrue(cfg.enable_token_ledger)
            self.assertFalse(cfg.reload_if_changed())

    def test_v2_harness_switches_and_pull_mode_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            env.write_text(
                "ENABLE_NATIVE_MULTITURN=false\n"
                "ENABLE_MEMORY_PULL_TOOLS=true\n"
                "INJECT_PROFILES_MODE=full\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env)
            self.assertFalse(cfg.enable_native_multiturn)
            self.assertTrue(cfg.enable_memory_pull_tools)
            self.assertEqual(cfg.inject_profiles_mode, "off")

    def test_cross_platform_identity_links_are_opt_in_and_hot_reloadable(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            env.write_text("ENABLE_CROSS_PLATFORM_IDENTITY_LINKS=false\n", encoding="utf-8")
            cfg = Settings(env_path=env)
            self.assertFalse(cfg.enable_cross_platform_identity_links)
            time.sleep(0.05)
            env.write_text("ENABLE_CROSS_PLATFORM_IDENTITY_LINKS=true\n", encoding="utf-8")
            self.assertTrue(cfg.reload_if_changed())
            self.assertTrue(cfg.enable_cross_platform_identity_links)


if __name__ == "__main__":
    unittest.main()
