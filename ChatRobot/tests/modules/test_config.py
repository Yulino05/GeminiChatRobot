""".env 配置解析（兼容纯数字与命名空间 ID）、热重载与非法配置容错回退单元测试。"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from dataclasses import FrozenInstanceError, fields
from pathlib import Path
from typing import Any, cast

import tests  # noqa: F401
from core.config import BASE_DIR, Settings
from core.config_values import (
    AffectGovernanceConfig,
    LLMConfig,
    LocalPerceptionConfig,
    MemoryConfig,
    PathConfig,
    PlatformConfig,
    SafetyConfig,
    TelemetryConfig,
    TokenBudgetConfig,
    read_env_file,
)
from core.path_policy import normalize_path


class TestConfigHotReload(unittest.TestCase):
    def test_removed_legacy_config_keys_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            env.write_text(
                "USE_NATIVE_MULTITURN=false\nOWNER_IDS=12345\nCONTEXT_MODE=legacy_split\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env)
            self.assertTrue(cfg.enable_native_multiturn)
            self.assertEqual(cfg.owner_users, set())
            self.assertEqual(cfg.context_mode, "chronological")

    def test_current_config_keys_and_values_load_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            env.write_text(
                "ENABLE_NATIVE_MULTITURN=true\nOWNER_QQ=12345\nCONTEXT_MODE=chronological\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env)
            self.assertTrue(cfg.enable_native_multiturn)
            self.assertEqual(cfg.owner_users, {"qq:user:12345"})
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

    def test_retired_state_kernel_mode_absent_from_example_and_ignored_in_env(self) -> None:
        import asyncio

        from core.brain import BotBrain
        from core.config import FOODS_PATH
        from tests.support import (
            FIXTURE_INSTANCE_ID,
            FIXTURE_PERSONAS_DIR,
            clear_readonly_tree,
            seal_fixture_instance,
        )

        example = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
        self.assertNotIn("STATE_KERNEL_MODE", example)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            env = root / ".env"
            env.write_text("BOT_NAME=状态核测试\nSTATE_KERNEL_MODE=legacy\n", encoding="utf-8")
            cfg = Settings(env_path=env)
            self.assertFalse(hasattr(cfg, "state_kernel_mode"))

            time.sleep(0.05)
            env.write_text("STATE_KERNEL_MODE=invalid_kernel\n", encoding="utf-8")
            self.assertTrue(cfg.reload_if_changed())
            self.assertFalse(hasattr(cfg, "state_kernel_mode"))

            # 残留退役键不影响 BotBrain 初始化与热重载同步
            cl_path = root / "CHANGELOG.md"
            cl_path.write_text("## v0.7.0 | 2026-12-30 | 测试\n- ok\n", encoding="utf-8")
            inst_dir = root / "instances"
            brain: BotBrain | None = None
            try:
                seal_fixture_instance(inst_dir)
                brain_cfg = Settings(
                    env_path=env,
                    knowledge_db_path=root / "knowledge.db",
                    changelog_path=cl_path,
                    stickers_dir=root / "stickers",
                    foods_path=FOODS_PATH,
                    personas_dir=FIXTURE_PERSONAS_DIR,
                    instances_dir=inst_dir,
                    active_instance_id=FIXTURE_INSTANCE_ID,
                )
                brain = BotBrain(brain_cfg)
                self.assertFalse(hasattr(brain.state_engine, "state_kernel_mode"))

                time.sleep(0.05)
                env.write_text("STATE_KERNEL_MODE=legacy\n", encoding="utf-8")
                self.assertTrue(brain_cfg.reload_if_changed())
                brain._sync_reloaded_config()
                self.assertFalse(hasattr(brain.state_engine, "state_kernel_mode"))
            finally:
                if brain is not None:
                    asyncio.run(brain.shutdown())
                clear_readonly_tree(root)

    def test_telemetry_config_defaults_clamping_and_hot_reload(self) -> None:
        import asyncio

        from core.brain import BotBrain
        from core.config import FOODS_PATH
        from tests.support import (
            FIXTURE_INSTANCE_ID,
            FIXTURE_PERSONAS_DIR,
            clear_readonly_tree,
            seal_fixture_instance,
        )

        example = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
        self.assertIn("ENABLE_INTERACTION_TELEMETRY=false", example)
        self.assertIn("TELEMETRY_TTL_DAYS=14", example)

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            env = root / ".env"
            env.write_text("", encoding="utf-8")
            cfg = Settings(env_path=env, runtime_dir=root / "runtime")

            # 1) 默认最保守关闭，TTL 默认 14；TelemetryConfig 仅保留遥测字段
            self.assertFalse(cfg.enable_interaction_telemetry)
            self.assertEqual(cfg.telemetry_ttl_days, 14)
            self.assertIsInstance(cfg.telemetry_config, TelemetryConfig)
            self.assertEqual(
                {f.name for f in fields(TelemetryConfig)},
                {"enable_interaction_telemetry", "telemetry_ttl_days"},
            )
            self.assertFalse(any("hot_comment" in f.name for f in fields(PlatformConfig)))
            self.assertEqual(
                cfg.telemetry_config,
                TelemetryConfig(
                    enable_interaction_telemetry=False,
                    telemetry_ttl_days=14,
                ),
            )

            # 2) 上下界越界钳制：TELEMETRY_TTL_DAYS in [1, 90]
            time.sleep(0.05)
            env.write_text(
                "ENABLE_INTERACTION_TELEMETRY=true\nTELEMETRY_TTL_DAYS=999\n",
                encoding="utf-8",
            )
            self.assertTrue(cfg.reload_if_changed())
            self.assertTrue(cfg.enable_interaction_telemetry)
            self.assertEqual(cfg.telemetry_ttl_days, 90)

            time.sleep(0.05)
            env.write_text("TELEMETRY_TTL_DAYS=0\n", encoding="utf-8")
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.telemetry_ttl_days, 1)

            # 非法非数字值回退保留当前有效值
            time.sleep(0.05)
            env.write_text("TELEMETRY_TTL_DAYS=not_an_int\n", encoding="utf-8")
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.telemetry_ttl_days, 1)

            # 3) BotBrain 挂载与 _sync_reloaded_config 热同步，且默认关闭零创建 runtime 子目录
            env.write_text("", encoding="utf-8")
            cl_path = root / "CHANGELOG.md"
            cl_path.write_text("## v0.6.4 | 2026-12-29 | 测试\n- ok\n", encoding="utf-8")
            inst_dir = root / "instances"
            brain_runtime = root / "brain_runtime"
            brain: BotBrain | None = None
            try:
                seal_fixture_instance(inst_dir)
                brain_cfg = Settings(
                    env_path=env,
                    runtime_dir=brain_runtime,
                    knowledge_db_path=root / "knowledge.db",
                    changelog_path=cl_path,
                    stickers_dir=root / "stickers",
                    foods_path=FOODS_PATH,
                    personas_dir=FIXTURE_PERSONAS_DIR,
                    instances_dir=inst_dir,
                    active_instance_id=FIXTURE_INSTANCE_ID,
                )
                brain = BotBrain(brain_cfg)
                self.assertFalse(brain.telemetry_writer.enabled)
                self.assertFalse((brain_runtime / "telemetry").exists())
                self.assertFalse((brain_runtime / "datasets").exists())

                time.sleep(0.05)
                env.write_text(
                    "ENABLE_INTERACTION_TELEMETRY=true\nTELEMETRY_TTL_DAYS=21\n",
                    encoding="utf-8",
                )
                self.assertTrue(brain_cfg.reload_if_changed())
                brain._sync_reloaded_config()
                self.assertTrue(brain.telemetry_writer.enabled)
                self.assertEqual(brain.telemetry_writer.ttl_days, 21)
            finally:
                if brain is not None:
                    asyncio.run(brain.shutdown())
                clear_readonly_tree(root)

    def test_llm_failover_config_defaults_validation_bounds_and_startup_only(self) -> None:
        example = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
        self.assertIn("LLM_FALLBACK_PROVIDER=", example)
        self.assertIn("LLM_FAILOVER_COOLDOWN_SECONDS=60", example)
        self.assertIn("LLM_FAILOVER_FAILURE_THRESHOLD=2", example)

        with tempfile.TemporaryDirectory() as td:
            env = Path(td) / ".env"

            # 1) 默认值：显式备用留空关闭，冷却 60s，阈值 2
            env.write_text("", encoding="utf-8")
            default_cfg = Settings(env_path=env)
            self.assertEqual(default_cfg.llm_fallback_provider, "")
            self.assertEqual(default_cfg.llm_failover_cooldown_seconds, 60)
            self.assertEqual(default_cfg.llm_failover_failure_threshold, 2)
            self.assertEqual(default_cfg.llm_config.fallback_provider, "")
            self.assertEqual(default_cfg.llm_config.failover_cooldown_seconds, 60)
            self.assertEqual(default_cfg.llm_config.failover_failure_threshold, 2)

            # 2) 合法主备配置（gemini -> openai_compat）与边界值（5/3600、1/5）
            env.write_text(
                "LLM_PROVIDER=gemini\n"
                "GEMINI_API_KEY=valid-gemini-key\n"
                "LLM_FALLBACK_PROVIDER=openai_compat\n"
                "OPENAI_COMPAT_BASE_URL=http://127.0.0.1:8000/v1\n"
                "OPENAI_COMPAT_MODEL=compat-chat\n"
                "LLM_FAILOVER_COOLDOWN_SECONDS=5\n"
                "LLM_FAILOVER_FAILURE_THRESHOLD=1\n",
                encoding="utf-8",
            )
            cfg_min = Settings(env_path=env)
            self.assertEqual(cfg_min.llm_fallback_provider, "openai_compat")
            self.assertEqual(cfg_min.llm_failover_cooldown_seconds, 5)
            self.assertEqual(cfg_min.llm_failover_failure_threshold, 1)
            self.assertEqual(cfg_min.llm_config.fallback_provider, "openai_compat")

            # 非热重载验证：运行期修改 .env 不应改变启动期故障切换配置
            time.sleep(0.03)
            env.write_text(
                "LLM_FALLBACK_PROVIDER=\n"
                "LLM_FAILOVER_COOLDOWN_SECONDS=300\n"
                "LLM_FAILOVER_FAILURE_THRESHOLD=5\n",
                encoding="utf-8",
            )
            self.assertTrue(cfg_min.reload_if_changed())
            self.assertEqual(cfg_min.llm_fallback_provider, "openai_compat")
            self.assertEqual(cfg_min.llm_failover_cooldown_seconds, 5)
            self.assertEqual(cfg_min.llm_failover_failure_threshold, 1)

            # 反向合法主备配置（openai_compat -> gemini）+ 上界值 3600 / 5
            env.write_text(
                "LLM_PROVIDER=openai_compat\n"
                "OPENAI_COMPAT_BASE_URL=http://127.0.0.1:8000/v1\n"
                "OPENAI_COMPAT_MODEL=compat-chat\n"
                "LLM_FALLBACK_PROVIDER=gemini\n"
                "GEMINI_API_KEY=valid-gemini-key\n"
                "LLM_FAILOVER_COOLDOWN_SECONDS=3600\n"
                "LLM_FAILOVER_FAILURE_THRESHOLD=5\n",
                encoding="utf-8",
            )
            cfg_max = Settings(env_path=env)
            self.assertEqual(cfg_max.llm_fallback_provider, "gemini")
            self.assertEqual(cfg_max.llm_failover_cooldown_seconds, 3600)
            self.assertEqual(cfg_max.llm_failover_failure_threshold, 5)

            # 3) fail-fast 拒绝：无效 Provider 名
            env.write_text("LLM_FALLBACK_PROVIDER=unknown_vendor\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                Settings(env_path=env)

            # 4) fail-fast 拒绝：备用与主 Provider 相同
            env.write_text(
                "LLM_PROVIDER=gemini\nGEMINI_API_KEY=k\nLLM_FALLBACK_PROVIDER=gemini\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                Settings(env_path=env)

            env.write_text(
                "LLM_PROVIDER=openai_compat\n"
                "OPENAI_COMPAT_BASE_URL=http://127.0.0.1:8000/v1\n"
                "OPENAI_COMPAT_MODEL=m\n"
                "LLM_FALLBACK_PROVIDER=openai_compat\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                Settings(env_path=env)

            # 5) fail-fast 拒绝：备用 Provider 必填配置缺失
            for bad_env in (
                "LLM_PROVIDER=gemini\nLLM_FALLBACK_PROVIDER=openai_compat\nOPENAI_COMPAT_MODEL=m\n",
                "LLM_PROVIDER=gemini\nLLM_FALLBACK_PROVIDER=openai_compat\nOPENAI_COMPAT_BASE_URL=http://x\n",
                "LLM_PROVIDER=openai_compat\nOPENAI_COMPAT_BASE_URL=http://x\nOPENAI_COMPAT_MODEL=m\nLLM_FALLBACK_PROVIDER=gemini\n",
                "LLM_PROVIDER=openai_compat\nOPENAI_COMPAT_BASE_URL=http://x\nOPENAI_COMPAT_MODEL=m\nLLM_FALLBACK_PROVIDER=gemini\nGEMINI_API_KEY=your_gemini_api_key_here\n",
            ):
                env.write_text(bad_env, encoding="utf-8")
                with self.assertRaises(ValueError):
                    Settings(env_path=env)

            # 6) fail-fast 拒绝：冷却秒数与失败阈值越界或非整数
            for bad_bound in (
                "LLM_FAILOVER_COOLDOWN_SECONDS=4\n",
                "LLM_FAILOVER_COOLDOWN_SECONDS=3601\n",
                "LLM_FAILOVER_COOLDOWN_SECONDS=not_int\n",
                "LLM_FAILOVER_FAILURE_THRESHOLD=0\n",
                "LLM_FAILOVER_FAILURE_THRESHOLD=6\n",
                "LLM_FAILOVER_FAILURE_THRESHOLD=abc\n",
            ):
                env.write_text(bad_bound, encoding="utf-8")
                with self.assertRaises(ValueError):
                    Settings(env_path=env)

    def test_startup_grace_config_defaults_clamping_and_hot_reload(self) -> None:
        env_example = (Path(__file__).resolve().parents[2] / ".env.example").read_text(
            encoding="utf-8"
        )
        self.assertIn("BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS=1800", env_example)

        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("", encoding="utf-8")
            cfg = Settings(env_path=env_path)
            self.assertEqual(cfg.bili_auto_browse_startup_grace_seconds, 1800)

            time.sleep(0.02)
            env_path.write_text("BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS=0\n", encoding="utf-8")
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.bili_auto_browse_startup_grace_seconds, 0)

            time.sleep(0.02)
            env_path.write_text("BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS=999999\n", encoding="utf-8")
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.bili_auto_browse_startup_grace_seconds, 86400)

            time.sleep(0.02)
            env_path.write_text("BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS=-50\n", encoding="utf-8")
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.bili_auto_browse_startup_grace_seconds, 0)

    def test_bili_owner_config_is_present_in_settings_and_platform_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "BILI_OWNER_UID=123456\nBILI_CREDENTIAL_NOTIFY_OWNER=false\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path, runtime_dir=root / "runtime")
            self.assertEqual(cfg.bili_owner_uid, "123456")
            self.assertFalse(cfg.bili_credential_notify_owner)
            self.assertEqual(cfg.platform_config.bili_owner_uid, "123456")
            self.assertFalse(cfg.platform_config.bili_credential_notify_owner)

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

    def test_token_budget_config_defaults_hot_reload_fallback_and_fail_closed_flag(self) -> None:
        example = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
        self.assertIn("TOKEN_BUDGET_DAILY_LIMIT=100000", example)
        self.assertIn("TOKEN_BUDGET_OWNER_RESERVE=20000", example)
        self.assertIn("TOKEN_BUDGET_INPUT_RESERVE=2048", example)
        self.assertIn("TOKEN_BUDGET_MAX_CALL_RESERVATION=8192", example)

        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("", encoding="utf-8")
            cfg = Settings(env_path=env_path)
            self.assertEqual(cfg.token_budget_daily_limit, 100_000)
            self.assertEqual(cfg.token_budget_owner_reserve, 20_000)
            self.assertEqual(cfg.token_budget_input_reserve, 2_048)
            self.assertEqual(cfg.token_budget_max_call_reservation, 8_192)
            self.assertTrue(cfg.token_budget_config_valid)
            self.assertEqual(
                cfg.token_budget_config,
                TokenBudgetConfig(
                    daily_limit=100_000,
                    owner_reserve=20_000,
                    input_reserve=2_048,
                    max_call_reservation=8_192,
                    config_valid=True,
                ),
            )

            # 合法热重载
            time.sleep(0.03)
            env_path.write_text(
                "TOKEN_BUDGET_DAILY_LIMIT=50000\n"
                "TOKEN_BUDGET_OWNER_RESERVE=10000\n"
                "TOKEN_BUDGET_MAX_CALL_RESERVATION=4096\n"
                "TOKEN_BUDGET_INPUT_RESERVE=1024\n",
                encoding="utf-8",
            )
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.token_budget_daily_limit, 50_000)
            self.assertEqual(cfg.token_budget_owner_reserve, 10_000)
            self.assertEqual(cfg.token_budget_max_call_reservation, 4_096)
            self.assertEqual(cfg.token_budget_input_reserve, 1_024)
            self.assertTrue(cfg.token_budget_config_valid)

            # 非法或越界值回退至上一次有效配置，且 WARNING 日志脱敏不回显原始值
            time.sleep(0.03)
            env_path.write_text(
                "TOKEN_BUDGET_DAILY_LIMIT=sk-secret-bad-token\n"
                "TOKEN_BUDGET_OWNER_RESERVE=-5\n"
                "TOKEN_BUDGET_MAX_CALL_RESERVATION=2000000\n"
                "TOKEN_BUDGET_INPUT_RESERVE=9999\n",
                encoding="utf-8",
            )
            with self.assertLogs("core.config_values", level="WARNING") as captured:
                self.assertTrue(cfg.reload_if_changed())
            joined_logs = "\n".join(captured.output)
            self.assertNotIn("sk-secret-bad-token", joined_logs)
            self.assertEqual(cfg.token_budget_daily_limit, 50_000)
            self.assertEqual(cfg.token_budget_owner_reserve, 10_000)
            self.assertEqual(cfg.token_budget_max_call_reservation, 4_096)
            self.assertEqual(cfg.token_budget_input_reserve, 1_024)
            self.assertTrue(cfg.token_budget_config_valid)

            # 日上限 < 主人保留额：标记预算配置无效（供 TokenBudget fail-closed）
            time.sleep(0.03)
            env_path.write_text(
                "TOKEN_BUDGET_DAILY_LIMIT=5000\n"
                "TOKEN_BUDGET_OWNER_RESERVE=10000\n"
                "TOKEN_BUDGET_MAX_CALL_RESERVATION=4096\n"
                "TOKEN_BUDGET_INPUT_RESERVE=1024\n",
                encoding="utf-8",
            )
            with self.assertLogs("core.config", level="WARNING") as captured_invalid:
                self.assertTrue(cfg.reload_if_changed())
            self.assertFalse(cfg.token_budget_config_valid)
            self.assertFalse(cfg.token_budget_config.config_valid)
            self.assertTrue(any("fail-closed" in line for line in captured_invalid.output))
            self.assertTrue(any("TOKEN_BUDGET_DAILY_LIMIT" in w for w in cfg.validate()))

            # 修复后热重载恢复有效
            time.sleep(0.03)
            env_path.write_text(
                "TOKEN_BUDGET_DAILY_LIMIT=20000\n"
                "TOKEN_BUDGET_OWNER_RESERVE=5000\n"
                "TOKEN_BUDGET_MAX_CALL_RESERVATION=4096\n"
                "TOKEN_BUDGET_INPUT_RESERVE=1024\n",
                encoding="utf-8",
            )
            self.assertTrue(cfg.reload_if_changed())
            self.assertTrue(cfg.token_budget_config_valid)
            self.assertEqual(cfg.token_budget_daily_limit, 20_000)
            self.assertEqual(cfg.token_budget_owner_reserve, 5_000)

    def test_local_perception_config_defaults_clamping_fallback_and_hot_reload(self) -> None:
        example = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
        expected_example_lines = (
            "ENABLE_LOCAL_PERCEPTION=false",
            "LOCAL_MODELS_DIR=runtime/models",
            "LOCAL_ONNX_THREADS=2",
            "LOCAL_ONNX_MAX_IN_FLIGHT=4",
            "LOCAL_ONNX_TIMEOUT_SECONDS=3.0",
            "LOCAL_ONNX_IDLE_UNLOAD_SECONDS=600",
            "LOCAL_ONNX_FAILURE_THRESHOLD=3",
            "LOCAL_ONNX_COOLDOWN_SECONDS=300",
            "ENABLE_LOCAL_EMBEDDING=true",
            "LOCAL_EMBEDDING_DEDUP_THRESHOLD=0.86",
            "LOCAL_EMBEDDING_LORE_MIN_SCORE=0.72",
            "ENABLE_LOCAL_OCR=true",
            "LOCAL_OCR_MIN_CONFIDENCE=0.78",
            "LOCAL_OCR_MIN_CHARS=12",
            "LOCAL_OCR_SKIP_CLOUD_VISION=true",
        )
        for line in expected_example_lines:
            self.assertIn(line, example)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text("", encoding="utf-8")
            custom_runtime = root / "runtime"
            cfg = Settings(env_path=env_path, runtime_dir=custom_runtime)

            # 1) 默认值与只读快照（总开关默认 false）
            self.assertFalse(cfg.enable_local_perception)
            self.assertEqual(cfg.local_models_dir, normalize_path(custom_runtime / "models"))
            self.assertEqual(cfg.local_onnx_threads, 2)
            self.assertEqual(cfg.local_onnx_max_in_flight, 4)
            self.assertAlmostEqual(cfg.local_onnx_timeout_seconds, 3.0)
            self.assertEqual(cfg.local_onnx_idle_unload_seconds, 600)
            self.assertEqual(cfg.local_onnx_failure_threshold, 3)
            self.assertEqual(cfg.local_onnx_cooldown_seconds, 300)
            self.assertTrue(cfg.enable_local_embedding)
            self.assertAlmostEqual(cfg.local_embedding_dedup_threshold, 0.86)
            self.assertAlmostEqual(cfg.local_embedding_lore_min_score, 0.72)
            self.assertTrue(cfg.enable_local_ocr)
            self.assertAlmostEqual(cfg.local_ocr_min_confidence, 0.78)
            self.assertEqual(cfg.local_ocr_min_chars, 12)
            self.assertTrue(cfg.local_ocr_skip_cloud_vision)

            snap = cfg.local_perception_config
            self.assertIsInstance(snap, LocalPerceptionConfig)
            self.assertEqual(len(fields(LocalPerceptionConfig)), 15)
            self.assertEqual(snap.enable_local_perception, False)
            self.assertEqual(snap.local_models_dir, cfg.local_models_dir)
            with self.assertRaises(FrozenInstanceError):
                cast(Any, snap).enable_local_perception = True

            # 2) LOCAL_MODELS_DIR 仅启动期解析并经 normalize_path 归一化，热重载不生效
            env_rel = root / ".env_rel"
            env_rel.write_text("LOCAL_MODELS_DIR=custom/onnx_models\n", encoding="utf-8")
            cfg_rel = Settings(env_path=env_rel)
            expected_rel_dir = normalize_path("custom/onnx_models", base_dir=BASE_DIR)
            self.assertEqual(cfg_rel.local_models_dir, expected_rel_dir)

            env_rel.write_text("LOCAL_MODELS_DIR=other/models_dir\n", encoding="utf-8")
            mtime_ns = max(env_rel.stat().st_mtime_ns, cfg_rel._env_mtime_ns) + 2_000_000
            os.utime(env_rel, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg_rel.reload_if_changed())
            self.assertEqual(cfg_rel.local_models_dir, expected_rel_dir)

            # 3) 上界越界钳制与合法热重载
            env_path.write_text(
                "ENABLE_LOCAL_PERCEPTION=true\n"
                "LOCAL_MODELS_DIR=should_not_hot_reload\n"
                "LOCAL_ONNX_THREADS=8\n"
                "LOCAL_ONNX_MAX_IN_FLIGHT=99\n"
                "LOCAL_ONNX_TIMEOUT_SECONDS=99.5\n"
                "LOCAL_ONNX_IDLE_UNLOAD_SECONDS=99999\n"
                "LOCAL_ONNX_FAILURE_THRESHOLD=50\n"
                "LOCAL_ONNX_COOLDOWN_SECONDS=99999\n"
                "ENABLE_LOCAL_EMBEDDING=false\n"
                "LOCAL_EMBEDDING_DEDUP_THRESHOLD=1.5\n"
                "LOCAL_EMBEDDING_LORE_MIN_SCORE=1.2\n"
                "ENABLE_LOCAL_OCR=false\n"
                "LOCAL_OCR_MIN_CONFIDENCE=1.5\n"
                "LOCAL_OCR_MIN_CHARS=999\n"
                "LOCAL_OCR_SKIP_CLOUD_VISION=false\n",
                encoding="utf-8",
            )
            mtime_ns = max(env_path.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env_path, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertTrue(cfg.enable_local_perception)
            self.assertEqual(cfg.local_models_dir, normalize_path(custom_runtime / "models"))
            self.assertEqual(cfg.local_onnx_threads, 2)
            self.assertEqual(cfg.local_onnx_max_in_flight, 16)
            self.assertAlmostEqual(cfg.local_onnx_timeout_seconds, 15.0)
            self.assertEqual(cfg.local_onnx_idle_unload_seconds, 7200)
            self.assertEqual(cfg.local_onnx_failure_threshold, 10)
            self.assertEqual(cfg.local_onnx_cooldown_seconds, 3600)
            self.assertFalse(cfg.enable_local_embedding)
            self.assertAlmostEqual(cfg.local_embedding_dedup_threshold, 0.99)
            self.assertAlmostEqual(cfg.local_embedding_lore_min_score, 0.99)
            self.assertFalse(cfg.enable_local_ocr)
            self.assertAlmostEqual(cfg.local_ocr_min_confidence, 0.99)
            self.assertEqual(cfg.local_ocr_min_chars, 200)
            self.assertFalse(cfg.local_ocr_skip_cloud_vision)

            # 4) 下界越界钳制
            env_path.write_text(
                "LOCAL_ONNX_THREADS=0\n"
                "LOCAL_ONNX_MAX_IN_FLIGHT=0\n"
                "LOCAL_ONNX_TIMEOUT_SECONDS=0.01\n"
                "LOCAL_ONNX_IDLE_UNLOAD_SECONDS=5\n"
                "LOCAL_ONNX_FAILURE_THRESHOLD=0\n"
                "LOCAL_ONNX_COOLDOWN_SECONDS=1\n"
                "LOCAL_EMBEDDING_DEDUP_THRESHOLD=0.10\n"
                "LOCAL_EMBEDDING_LORE_MIN_SCORE=0.05\n"
                "LOCAL_OCR_MIN_CONFIDENCE=0.01\n"
                "LOCAL_OCR_MIN_CHARS=1\n",
                encoding="utf-8",
            )
            mtime_ns = max(env_path.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env_path, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.local_onnx_threads, 1)
            self.assertEqual(cfg.local_onnx_max_in_flight, 1)
            self.assertAlmostEqual(cfg.local_onnx_timeout_seconds, 0.5)
            self.assertEqual(cfg.local_onnx_idle_unload_seconds, 60)
            self.assertEqual(cfg.local_onnx_failure_threshold, 1)
            self.assertEqual(cfg.local_onnx_cooldown_seconds, 30)
            self.assertAlmostEqual(cfg.local_embedding_dedup_threshold, 0.50)
            self.assertAlmostEqual(cfg.local_embedding_lore_min_score, 0.40)
            self.assertAlmostEqual(cfg.local_ocr_min_confidence, 0.30)
            self.assertEqual(cfg.local_ocr_min_chars, 4)

            # 5) 非法字符串 / NaN / Inf 回退保留上一次有效值
            env_path.write_text(
                "LOCAL_ONNX_THREADS=bad\n"
                "LOCAL_ONNX_MAX_IN_FLIGHT=bad\n"
                "LOCAL_ONNX_TIMEOUT_SECONDS=nan\n"
                "LOCAL_ONNX_IDLE_UNLOAD_SECONDS=abc\n"
                "LOCAL_ONNX_FAILURE_THRESHOLD=xyz\n"
                "LOCAL_ONNX_COOLDOWN_SECONDS=oops\n"
                "LOCAL_EMBEDDING_DEDUP_THRESHOLD=inf\n"
                "LOCAL_EMBEDDING_LORE_MIN_SCORE=-inf\n"
                "LOCAL_OCR_MIN_CONFIDENCE=not_a_float\n"
                "LOCAL_OCR_MIN_CHARS=not_an_int\n",
                encoding="utf-8",
            )
            mtime_ns = max(env_path.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env_path, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.local_onnx_threads, 1)
            self.assertEqual(cfg.local_onnx_max_in_flight, 1)
            self.assertAlmostEqual(cfg.local_onnx_timeout_seconds, 0.5)
            self.assertEqual(cfg.local_onnx_idle_unload_seconds, 60)
            self.assertEqual(cfg.local_onnx_failure_threshold, 1)
            self.assertEqual(cfg.local_onnx_cooldown_seconds, 30)
            self.assertAlmostEqual(cfg.local_embedding_dedup_threshold, 0.50)
            self.assertAlmostEqual(cfg.local_embedding_lore_min_score, 0.40)
            self.assertAlmostEqual(cfg.local_ocr_min_confidence, 0.30)
            self.assertEqual(cfg.local_ocr_min_chars, 4)
            # 缺省 bool 键回退安全默认（总开关回落 false）
            self.assertFalse(cfg.enable_local_perception)
            self.assertTrue(cfg.enable_local_embedding)
            self.assertTrue(cfg.enable_local_ocr)
            self.assertTrue(cfg.local_ocr_skip_cloud_vision)

            # 6) 直接构造 Settings 传入越界 local_onnx_threads 也强制钳制在 1..2
            cfg_clamped = Settings(env_path=env_rel, local_onnx_threads=16)
            self.assertEqual(cfg_clamped.local_onnx_threads, 2)

    def test_timeout_and_napcat_backoff_config_defaults_clamping_and_hot_reload(self) -> None:
        example = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
        self.assertIn("LLM_CHAT_TIMEOUT_SECONDS=60.0", example)
        self.assertIn("LLM_BG_TIMEOUT_SECONDS=90.0", example)
        self.assertIn("NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS=15.0", example)

        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("", encoding="utf-8")
            cfg = Settings(env_path=env_path)

            # 1) 默认值与领域快照
            self.assertAlmostEqual(cfg.llm_chat_timeout_seconds, 60.0)
            self.assertAlmostEqual(cfg.llm_bg_timeout_seconds, 90.0)
            self.assertAlmostEqual(cfg.napcat_reconnect_max_backoff_seconds, 15.0)
            self.assertAlmostEqual(cfg.llm_config.chat_timeout_seconds, 60.0)
            self.assertAlmostEqual(cfg.llm_config.bg_timeout_seconds, 90.0)
            self.assertAlmostEqual(cfg.platform_config.napcat_reconnect_max_backoff_seconds, 15.0)

            # 2) 热重载与上界越界钳制；NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS 仅重启生效
            env_path.write_text(
                "LLM_CHAT_TIMEOUT_SECONDS=999.0\n"
                "LLM_BG_TIMEOUT_SECONDS=999.0\n"
                "NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS=45.0\n",
                encoding="utf-8",
            )
            mtime_ns = max(env_path.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env_path, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertAlmostEqual(cfg.llm_chat_timeout_seconds, 300.0)
            self.assertAlmostEqual(cfg.llm_bg_timeout_seconds, 600.0)
            self.assertAlmostEqual(cfg.napcat_reconnect_max_backoff_seconds, 15.0)

            # 3) 热重载下界越界钳制
            env_path.write_text(
                "LLM_CHAT_TIMEOUT_SECONDS=1.0\nLLM_BG_TIMEOUT_SECONDS=2.0\n",
                encoding="utf-8",
            )
            mtime_ns = max(env_path.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env_path, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertAlmostEqual(cfg.llm_chat_timeout_seconds, 10.0)
            self.assertAlmostEqual(cfg.llm_bg_timeout_seconds, 15.0)

            # 4) 合法热重载值 + 非法值/NaN/Inf 回退上一次有效值
            env_path.write_text(
                "LLM_CHAT_TIMEOUT_SECONDS=45.5\nLLM_BG_TIMEOUT_SECONDS=120.5\n",
                encoding="utf-8",
            )
            mtime_ns = max(env_path.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env_path, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertAlmostEqual(cfg.llm_chat_timeout_seconds, 45.5)
            self.assertAlmostEqual(cfg.llm_bg_timeout_seconds, 120.5)

            env_path.write_text(
                "LLM_CHAT_TIMEOUT_SECONDS=nan\nLLM_BG_TIMEOUT_SECONDS=not_a_float\n",
                encoding="utf-8",
            )
            mtime_ns = max(env_path.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env_path, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertAlmostEqual(cfg.llm_chat_timeout_seconds, 45.5)
            self.assertAlmostEqual(cfg.llm_bg_timeout_seconds, 120.5)

            # 5) 启动期加载 NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS 及其上下界钳制
            env_low = Path(td) / ".env_low"
            env_low.write_text("NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS=0.5\n", encoding="utf-8")
            self.assertAlmostEqual(
                Settings(env_path=env_low).napcat_reconnect_max_backoff_seconds, 2.0
            )

            env_high = Path(td) / ".env_high"
            env_high.write_text("NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS=180.0\n", encoding="utf-8")
            self.assertAlmostEqual(
                Settings(env_path=env_high).napcat_reconnect_max_backoff_seconds, 60.0
            )

            env_valid = Path(td) / ".env_valid"
            env_valid.write_text("NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS=25.0\n", encoding="utf-8")
            cfg_valid = Settings(env_path=env_valid)
            self.assertAlmostEqual(cfg_valid.napcat_reconnect_max_backoff_seconds, 25.0)
            self.assertAlmostEqual(
                cfg_valid.platform_config.napcat_reconnect_max_backoff_seconds, 25.0
            )

    def test_v075_affect_and_governance_config_defaults_clamping_and_hot_reload(self) -> None:
        example = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
        expected_example_lines = (
            "ENABLE_AFFECT_FLAVORS=true",
            "AFFECT_FLAVORS_HABITUATION_WINDOW_SECONDS=1200",
            "AFFECT_FLAVORS_LOW_CONFIDENCE_THRESHOLD=0.60",
            "ENABLE_ADAPTIVE_THINKING=true",
            "ENABLE_AUTO_WEB_SEARCH=false",
            "AUTO_WEB_SEARCH_COOLDOWN_SECONDS=180",
            "AUTO_WEB_SEARCH_DAILY_LIMIT_PER_SESSION=8",
            "AUTO_WEB_SEARCH_TIMEOUT_SECONDS=8.0",
            "MEDIA_FETCH_MAX_REDIRECTS=3",
            "TOOL_EXECUTION_MAX_CALLS_PER_TURN=2",
            "TOOL_EXECUTION_COOLDOWN_SECONDS=3.0",
        )
        for line in expected_example_lines:
            self.assertIn(line, example)

        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("", encoding="utf-8")
            cfg = Settings(env_path=env_path)

            # 1) 默认值与只读快照
            self.assertTrue(cfg.enable_affect_flavors)
            self.assertEqual(cfg.affect_flavors_habituation_window_seconds, 1200)
            self.assertAlmostEqual(cfg.affect_flavors_low_confidence_threshold, 0.60)
            self.assertTrue(cfg.enable_adaptive_thinking)
            self.assertFalse(cfg.enable_auto_web_search)
            self.assertEqual(cfg.auto_web_search_cooldown_seconds, 180)
            self.assertEqual(cfg.auto_web_search_daily_limit_per_session, 8)
            self.assertAlmostEqual(cfg.auto_web_search_timeout_seconds, 8.0)
            self.assertEqual(cfg.media_fetch_max_redirects, 3)
            self.assertEqual(cfg.tool_execution_max_calls_per_turn, 2)
            self.assertAlmostEqual(cfg.tool_execution_cooldown_seconds, 3.0)

            snap = cfg.affect_governance_config
            self.assertIsInstance(snap, AffectGovernanceConfig)
            self.assertEqual(len(fields(AffectGovernanceConfig)), 11)
            self.assertEqual(snap.enable_auto_web_search, False)
            self.assertEqual(snap.media_fetch_max_redirects, 3)
            with self.assertRaises(FrozenInstanceError):
                cast(Any, snap).enable_affect_flavors = False

            # 2) 上界越界钳制与热重载
            env_path.write_text(
                "ENABLE_AFFECT_FLAVORS=false\n"
                "AFFECT_FLAVORS_HABITUATION_WINDOW_SECONDS=99999\n"
                "AFFECT_FLAVORS_LOW_CONFIDENCE_THRESHOLD=1.8\n"
                "ENABLE_ADAPTIVE_THINKING=false\n"
                "ENABLE_AUTO_WEB_SEARCH=true\n"
                "AUTO_WEB_SEARCH_COOLDOWN_SECONDS=99999\n"
                "AUTO_WEB_SEARCH_DAILY_LIMIT_PER_SESSION=999\n"
                "AUTO_WEB_SEARCH_TIMEOUT_SECONDS=120.0\n"
                "MEDIA_FETCH_MAX_REDIRECTS=20\n"
                "TOOL_EXECUTION_MAX_CALLS_PER_TURN=99\n"
                "TOOL_EXECUTION_COOLDOWN_SECONDS=120.0\n",
                encoding="utf-8",
            )
            mtime_ns = max(env_path.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env_path, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertFalse(cfg.enable_affect_flavors)
            self.assertEqual(cfg.affect_flavors_habituation_window_seconds, 7200)
            self.assertAlmostEqual(cfg.affect_flavors_low_confidence_threshold, 0.95)
            self.assertFalse(cfg.enable_adaptive_thinking)
            self.assertTrue(cfg.enable_auto_web_search)
            self.assertEqual(cfg.auto_web_search_cooldown_seconds, 3600)
            self.assertEqual(cfg.auto_web_search_daily_limit_per_session, 50)
            self.assertAlmostEqual(cfg.auto_web_search_timeout_seconds, 30.0)
            self.assertEqual(cfg.media_fetch_max_redirects, 5)
            self.assertEqual(cfg.tool_execution_max_calls_per_turn, 5)
            self.assertAlmostEqual(cfg.tool_execution_cooldown_seconds, 60.0)

            # 3) 下界越界钳制
            env_path.write_text(
                "AFFECT_FLAVORS_HABITUATION_WINDOW_SECONDS=1\n"
                "AFFECT_FLAVORS_LOW_CONFIDENCE_THRESHOLD=0.01\n"
                "AUTO_WEB_SEARCH_COOLDOWN_SECONDS=1\n"
                "AUTO_WEB_SEARCH_DAILY_LIMIT_PER_SESSION=0\n"
                "AUTO_WEB_SEARCH_TIMEOUT_SECONDS=0.5\n"
                "MEDIA_FETCH_MAX_REDIRECTS=-3\n"
                "TOOL_EXECUTION_MAX_CALLS_PER_TURN=0\n"
                "TOOL_EXECUTION_COOLDOWN_SECONDS=-5.0\n",
                encoding="utf-8",
            )
            mtime_ns = max(env_path.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env_path, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.affect_flavors_habituation_window_seconds, 60)
            self.assertAlmostEqual(cfg.affect_flavors_low_confidence_threshold, 0.10)
            self.assertEqual(cfg.auto_web_search_cooldown_seconds, 30)
            self.assertEqual(cfg.auto_web_search_daily_limit_per_session, 1)
            self.assertAlmostEqual(cfg.auto_web_search_timeout_seconds, 2.0)
            self.assertEqual(cfg.media_fetch_max_redirects, 0)
            self.assertEqual(cfg.tool_execution_max_calls_per_turn, 1)
            self.assertAlmostEqual(cfg.tool_execution_cooldown_seconds, 0.0)

            # 4) 非法值 / NaN / Inf 回退保留上一次有效值；缺省 bool 回退安全默认
            env_path.write_text(
                "AFFECT_FLAVORS_HABITUATION_WINDOW_SECONDS=bad\n"
                "AFFECT_FLAVORS_LOW_CONFIDENCE_THRESHOLD=nan\n"
                "AUTO_WEB_SEARCH_COOLDOWN_SECONDS=oops\n"
                "AUTO_WEB_SEARCH_DAILY_LIMIT_PER_SESSION=abc\n"
                "AUTO_WEB_SEARCH_TIMEOUT_SECONDS=inf\n"
                "MEDIA_FETCH_MAX_REDIRECTS=nope\n"
                "TOOL_EXECUTION_MAX_CALLS_PER_TURN=xyz\n"
                "TOOL_EXECUTION_COOLDOWN_SECONDS=-inf\n",
                encoding="utf-8",
            )
            mtime_ns = max(env_path.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env_path, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.affect_flavors_habituation_window_seconds, 60)
            self.assertAlmostEqual(cfg.affect_flavors_low_confidence_threshold, 0.10)
            self.assertEqual(cfg.auto_web_search_cooldown_seconds, 30)
            self.assertEqual(cfg.auto_web_search_daily_limit_per_session, 1)
            self.assertAlmostEqual(cfg.auto_web_search_timeout_seconds, 2.0)
            self.assertEqual(cfg.media_fetch_max_redirects, 0)
            self.assertEqual(cfg.tool_execution_max_calls_per_turn, 1)
            self.assertAlmostEqual(cfg.tool_execution_cooldown_seconds, 0.0)
            self.assertTrue(cfg.enable_affect_flavors)
            self.assertTrue(cfg.enable_adaptive_thinking)
            self.assertFalse(cfg.enable_auto_web_search)

            # 5) 构造器直接传越界值同样强制钳制
            env_empty = Path(td) / ".env_empty"
            env_empty.write_text("", encoding="utf-8")
            cfg_clamped = Settings(
                env_path=env_empty,
                media_fetch_max_redirects=99,
                tool_execution_max_calls_per_turn=99,
                tool_execution_cooldown_seconds=999.0,
            )
            self.assertEqual(cfg_clamped.media_fetch_max_redirects, 5)
            self.assertEqual(cfg_clamped.tool_execution_max_calls_per_turn, 5)
            self.assertAlmostEqual(cfg_clamped.tool_execution_cooldown_seconds, 60.0)


if __name__ == "__main__":
    unittest.main()
