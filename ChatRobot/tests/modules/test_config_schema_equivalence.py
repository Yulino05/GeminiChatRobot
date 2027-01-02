"""Declarative config_schema equivalence and .env.example bidirectional guard tests."""

from __future__ import annotations

import dataclasses
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from core import config as config_mod
from core.config import BASE_DIR, RUNTIME_DIR, Settings
from core.config_schema import (
    ALL_ENV_KEYS,
    apply_hot_env_fields,
    apply_restart_env_fields,
)
from core.config_values import read_env_file

CHATROBOT_ROOT = Path(__file__).resolve().parents[2]


def _extract_env_example_keys() -> set[str]:
    env_example = (CHATROBOT_ROOT / ".env.example").read_text(encoding="utf-8")
    keys: set[str] = set()
    for raw_line in env_example.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        keys.add(line.split("=", 1)[0].strip())
    return keys


def _snapshot_public_fields(settings: Settings) -> dict[str, object]:
    raw = dataclasses.asdict(settings)
    return {k: v for k, v in raw.items() if not k.startswith("_")}


class ConfigSchemaEquivalenceTests(unittest.TestCase):
    def test_env_example_and_config_schema_keys_match_bidirectionally(self) -> None:
        example_keys = _extract_env_example_keys()
        missing_from_schema = sorted(example_keys - ALL_ENV_KEYS)
        missing_from_example = sorted(ALL_ENV_KEYS - example_keys)
        self.assertEqual(
            missing_from_schema, [], f"Keys only in .env.example: {missing_from_schema}"
        )
        self.assertEqual(
            missing_from_example, [], f"Keys only in config_schema.py: {missing_from_example}"
        )

    def _assert_schema_matches_settings(
        self,
        env_step1: str,
        env_step2: str | None = None,
        *,
        freeze_restart_keys: bool = False,
    ) -> tuple[Settings, Settings]:
        old_freeze = os.environ.get("MUAI_FREEZE_RESTART_KEYS")
        if freeze_restart_keys:
            os.environ["MUAI_FREEZE_RESTART_KEYS"] = "1"
        else:
            os.environ.pop("MUAI_FREEZE_RESTART_KEYS", None)
        try:
            with patch.object(config_mod, "_INITIAL_OS_ENV", {}):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    env_path = root / ".env"
                    env_path.write_text(env_step1, encoding="utf-8")
                    rt_dir = root / "rt"

                    actual = Settings(env_path=env_path, runtime_dir=rt_dir)

                    # Construct a clean Settings without running reload_if_changed, then apply schema directly
                    schema_driven = object.__new__(Settings)
                    for f in dataclasses.fields(Settings):
                        if f.default is not dataclasses.MISSING:
                            setattr(schema_driven, f.name, f.default)
                        elif f.default_factory is not dataclasses.MISSING:
                            setattr(schema_driven, f.name, f.default_factory())
                    schema_driven.env_path = env_path
                    schema_driven.runtime_dir = rt_dir
                    env1 = read_env_file(env_path)
                    apply_restart_env_fields(
                        schema_driven, env1, base_dir=BASE_DIR, default_runtime_dir=RUNTIME_DIR
                    )
                    apply_hot_env_fields(schema_driven, env1, base_dir=BASE_DIR)

                    self.assertEqual(
                        _snapshot_public_fields(actual),
                        _snapshot_public_fields(schema_driven),
                    )
                    self.assertEqual(
                        actual._configured_owner_users,
                        schema_driven._configured_owner_users,
                    )

                    if env_step2 is not None:
                        time.sleep(0.05)
                        env_path.write_text(env_step2, encoding="utf-8")
                        actual.reload_if_changed(force=freeze_restart_keys, quiet=True)
                        env2 = read_env_file(env_path)
                        apply_hot_env_fields(schema_driven, env2, base_dir=BASE_DIR)
                        self.assertEqual(
                            _snapshot_public_fields(actual),
                            _snapshot_public_fields(schema_driven),
                        )
                        self.assertEqual(
                            actual._configured_owner_users,
                            schema_driven._configured_owner_users,
                        )
                    return actual, schema_driven
        finally:
            if old_freeze is None:
                os.environ.pop("MUAI_FREEZE_RESTART_KEYS", None)
            else:
                os.environ["MUAI_FREEZE_RESTART_KEYS"] = old_freeze

    def test_defaults_equivalence(self) -> None:
        s, _ = self._assert_schema_matches_settings("")
        self.assertEqual(s.bot_name, "暮暮")
        self.assertEqual(s.active_instance_id, "mumu_main")
        self.assertEqual(s.inject_profiles_mode, "minimal")
        self.assertTrue(s.token_budget_config_valid)

    def test_rich_custom_values_and_hot_reload_boundaries_equivalence(self) -> None:
        step1 = "\n".join(
            [
                "NAPCAT_WS_URL=ws://127.0.0.1:4001",
                "NAPCAT_RECONNECT_MAX_BACKOFF_SECONDS=25.5",
                "LLM_PROVIDER=gemini",
                "GEMINI_API_KEY=test-key-123",
                "LLM_FALLBACK_PROVIDER=openai_compat",
                "OPENAI_COMPAT_BASE_URL=https://api.example/v1",
                "OPENAI_COMPAT_API_KEY=oc-key",
                "OPENAI_COMPAT_MODEL=custom-model",
                "OPENAI_COMPAT_BG_MODEL=custom-bg",
                "LLM_FAILOVER_COOLDOWN_SECONDS=90",
                "LLM_FAILOVER_FAILURE_THRESHOLD=3",
                "OWNER_QQ=10001,20002",
                "ADMIN_USERS=30003",
                "ALLOWED_GROUPS=100001,bilibili:group:9001",
                "ALLOWED_PRIVATE_USERS=40004",
                "GROUP_COOLDOWNS=100001:12.5",
                "GROUP_REPLY_PROBABILITIES=100001:0.25",
                "COMMAND_PREFIX=",
                "ENABLE_DESKTOP_BRIDGE=true",
                "DESKTOP_BRIDGE_HOST=localhost",
                "DESKTOP_BRIDGE_PORT=18999",
                "DESKTOP_TOUCH_COOLDOWN_SECONDS=35",
                "DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS=2.5",
                "ENABLE_MEMORY_PULL_TOOLS=true",
                "INJECT_PROFILES_MODE=full",
                "BILI_AUTO_BROWSE_MIN_DURATION_SECONDS=600",
                "BILI_AUTO_BROWSE_MAX_DURATION_SECONDS=120",
                "TOKEN_BUDGET_DAILY_LIMIT=50000",
                "TOKEN_BUDGET_OWNER_RESERVE=60000",
                "TOKEN_BUDGET_MAX_CALL_RESERVATION=1024",
                "ENABLE_LOCAL_PERCEPTION=true",
                "LOCAL_ONNX_THREADS=9",
                "LOCAL_MODELS_DIR=custom_models",
                "BILI_CREDENTIALS_PATH=custom_bili.json",
                "ENABLE_AFFECT_FLAVORS=true",
                "ENABLE_AUTO_WEB_SEARCH=true",
            ]
        )
        step2 = "\n".join(
            [
                "BOT_NAME=新名",
                "MAX_REPLY_BUBBLES=99",
                "REPLY_ANTI_REPEAT_WINDOW=1",
                "REFLECTION_TRIGGER_HOUR=99",
                "CONTEXT_LIMIT=not_an_int",
                "RANDOM_REPLY_PROBABILITY=nan",
                "GEMINI_THINKING_LEVEL=invalid_level",
                "REPLY_VERBOSITY=short",
                "ENABLE_MEMORY_PULL_TOOLS=false",
                "INJECT_PROFILES_MODE=full",
                "TOKEN_BUDGET_DAILY_LIMIT=80000",
                "TOKEN_BUDGET_OWNER_RESERVE=10000",
                "TOKEN_BUDGET_MAX_CALL_RESERVATION=4096",
                "TOKEN_BUDGET_INPUT_RESERVE=2048",
                "DESKTOP_TOUCH_COOLDOWN_SECONDS=bad",
                "DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS=inf",
            ]
        )
        s, _ = self._assert_schema_matches_settings(step1, step2)
        self.assertEqual(s.bot_name, "新名")
        self.assertEqual(s.max_reply_bubbles, 5)
        self.assertEqual(s.reply_anti_repeat_window, 2)
        self.assertEqual(s.reflection_trigger_hour, 23)
        self.assertEqual(s.inject_profiles_mode, "full")
        self.assertTrue(s.token_budget_config_valid)
        self.assertIn("desktop:user:owner", s.owner_users)

    def test_freeze_restart_keys_equivalence(self) -> None:
        step1 = "ENABLE_DESKTOP_BRIDGE=false\nNAPCAT_WS_URL=ws://127.0.0.1:3001\nBOT_NAME=甲\n"
        step2 = "ENABLE_DESKTOP_BRIDGE=true\nNAPCAT_WS_URL=ws://127.0.0.1:9999\nBOT_NAME=乙\n"
        s, _ = self._assert_schema_matches_settings(step1, step2, freeze_restart_keys=True)
        self.assertFalse(s.enable_desktop_bridge)
        self.assertEqual(s.napcat_ws_url, "ws://127.0.0.1:3001")
        self.assertEqual(s.bot_name, "乙")

    def test_desktop_non_loopback_and_failover_fail_fast(self) -> None:
        with patch.object(config_mod, "_INITIAL_OS_ENV", {}):
            with tempfile.TemporaryDirectory() as td:
                env_path = Path(td) / ".env"
                env_path.write_text("DESKTOP_BRIDGE_HOST=0.0.0.0\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    Settings(env_path=env_path)

                env_path.write_text("DESKTOP_BRIDGE_PORT=80\n", encoding="utf-8")
                with self.assertRaises(ValueError):
                    Settings(env_path=env_path)

                env_path.write_text(
                    "LLM_PROVIDER=gemini\nLLM_FALLBACK_PROVIDER=gemini\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    Settings(env_path=env_path)

                env_path.write_text(
                    "LLM_PROVIDER=gemini\nLLM_FALLBACK_PROVIDER=openai_compat\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    Settings(env_path=env_path)


if __name__ == "__main__":
    unittest.main()
