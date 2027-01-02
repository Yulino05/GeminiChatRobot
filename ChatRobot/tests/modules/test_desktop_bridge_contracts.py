"""Phase 1A 离线契约单测：桌面桥接窄端口、配置回环 fail-closed、主人身份闭合与脱敏只读 DTO。"""

from __future__ import annotations

import ast
import json
import os
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from dataclasses import FrozenInstanceError, fields
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import tests  # noqa: F401
from adapters.desktop import (
    DESKTOP_PROTOCOL_VERSION,
    DesktopAffectItemView,
    DesktopAffectView,
    DesktopDoctorCheckView,
    DesktopDoctorSummary,
    DesktopFeedResult,
    DesktopMemoryCandidateView,
    DesktopMicroState,
    DesktopStateSnapshot,
    DesktopTouchEvent,
    derive_desktop_micro_state,
    resolve_food_action_hint,
    sanitize_desktop_payload,
    sanitize_desktop_text,
)
from core.config import Settings
from core.config_values import (
    DESKTOP_BRIDGE_HOT_RELOAD_KEYS,
    DESKTOP_BRIDGE_RESTART_KEYS,
    DesktopBridgeConfig,
    parse_desktop_bridge_port,
    validate_desktop_bridge_host,
)
from core.identifiers import (
    DESKTOP_OWNER_SESSION_ID,
    DESKTOP_OWNER_USER_ID,
    DESKTOP_PLATFORM,
    DESKTOP_SELF_USER_ID,
    SessionKind,
    extract_platform,
    extract_raw_id,
    get_session_kind,
    is_owner_dm,
    is_private_session_id,
    make_dm_session_id_for_user,
    make_session_id,
    make_user_id,
    normalize_session_id,
    normalize_user_id,
)
from core.protocol import (
    AdapterHostPort,
    ChannelAdapter,
    DesktopActionPort,
    DesktopBridgePorts,
    DesktopMemoryApprovalPort,
    DesktopStatePort,
    IncomingMessage,
)

CHATROBOT_ROOT = Path(__file__).resolve().parents[2]


class _FakeDesktopHost:
    """仅实现窄结构端口的最小测试替身（不继承任何核心具体类）。"""

    def __init__(self, canonical_owner: str = "qq:user:10001") -> None:
        self._canonical_owner = canonical_owner
        self.registered: list[ChannelAdapter] = []

    def register_adapter(self, adapter: ChannelAdapter) -> None:
        self.registered.append(adapter)

    async def handle_incoming(self, msg: IncomingMessage, adapter: ChannelAdapter) -> None:
        _ = (msg, adapter)

    def get_desktop_state_payload(self) -> Mapping[str, Any]:
        return {"activity_mode": "活跃", "levels": {"energy": 82.0, "satiety": 70.0}}

    def get_desktop_dashboard_payload(self) -> Mapping[str, Any]:
        return {"sections": {}}

    def get_desktop_token_budget_payload(self) -> Mapping[str, Any]:
        return {"used_tokens": 120, "daily_limit": 100000}

    def get_desktop_provider_health_payload(self) -> Mapping[str, Any]:
        return {"active_provider": "gemini", "healthy": True}

    def get_desktop_micro_state_inputs(self) -> Mapping[str, Any]:
        return {"activity_mode": "活跃", "energy": 82.0}

    def get_desktop_doctor_summary(self) -> Mapping[str, Any]:
        return {"schema_version": 1, "mode": "offline", "checks": []}

    def get_desktop_turn_traces(self, limit: int = 50) -> Sequence[Mapping[str, Any]]:
        _ = limit
        return ()

    @property
    def canonical_owner_user_id(self) -> str:
        return self._canonical_owner

    def feed_pet(
        self,
        food_name: str | None = None,
        *,
        feeder_user_id: str | None = None,
    ) -> Mapping[str, Any]:
        _ = feeder_user_id
        return {"accepted": True, "food_name": food_name or "小鱼干"}

    def record_desktop_touch(
        self,
        *,
        zone: str,
        gesture: str,
        now_ts: int | None = None,
    ) -> Mapping[str, Any]:
        _ = (zone, gesture, now_ts)
        return {"accepted": True, "cooldown_remaining_seconds": 0}

    def list_pending_memory_candidates(self, *, limit: int = 20) -> Sequence[Mapping[str, Any]]:
        _ = limit
        return ()

    def approve_memory_candidate(
        self,
        candidate_id: int,
        *,
        operator_user_id: str | None = None,
    ) -> Mapping[str, Any]:
        _ = (candidate_id, operator_user_id)
        return {"ok": True}

    def reject_memory_candidate(
        self,
        candidate_id: int,
        *,
        operator_user_id: str | None = None,
    ) -> Mapping[str, Any]:
        _ = (candidate_id, operator_user_id)
        return {"ok": True}


class _IncompleteDesktopHost:
    def register_adapter(self, adapter: ChannelAdapter) -> None:
        _ = adapter

    async def handle_incoming(self, msg: IncomingMessage, adapter: ChannelAdapter) -> None:
        _ = (msg, adapter)


class TestDesktopIdentifiersAndPorts(unittest.TestCase):
    def test_desktop_canonical_identifiers_and_owner_dm_semantics(self) -> None:
        self.assertEqual(DESKTOP_PLATFORM, "desktop")
        self.assertEqual(DESKTOP_OWNER_SESSION_ID, "desktop:dm:owner")
        self.assertEqual(DESKTOP_OWNER_USER_ID, "desktop:user:owner")
        self.assertEqual(DESKTOP_SELF_USER_ID, "desktop:user:self")

        self.assertEqual(
            make_session_id("desktop", "owner", is_private=True), DESKTOP_OWNER_SESSION_ID
        )
        self.assertEqual(normalize_session_id("DESKTOP:DM:owner"), DESKTOP_OWNER_SESSION_ID)
        self.assertEqual(make_user_id("desktop", "owner"), DESKTOP_OWNER_USER_ID)
        self.assertEqual(normalize_user_id("DESKTOP:USER:owner"), DESKTOP_OWNER_USER_ID)
        self.assertEqual(
            make_dm_session_id_for_user(DESKTOP_OWNER_USER_ID), DESKTOP_OWNER_SESSION_ID
        )
        self.assertEqual(get_session_kind(DESKTOP_OWNER_SESSION_ID), SessionKind.DM)
        self.assertTrue(is_private_session_id(DESKTOP_OWNER_SESSION_ID))
        self.assertEqual(extract_platform(DESKTOP_OWNER_SESSION_ID), "desktop")
        self.assertEqual(extract_raw_id(DESKTOP_OWNER_SESSION_ID), "owner")

        self.assertTrue(is_owner_dm(DESKTOP_OWNER_SESSION_ID, [DESKTOP_OWNER_USER_ID]))
        self.assertTrue(
            is_owner_dm(DESKTOP_OWNER_SESSION_ID, ["qq:user:10001", DESKTOP_OWNER_USER_ID])
        )
        self.assertFalse(is_owner_dm(DESKTOP_OWNER_SESSION_ID, ["qq:user:10001"]))
        self.assertFalse(is_owner_dm(DESKTOP_OWNER_SESSION_ID, []))
        # 群聊与公域渠道绝不因 desktop:user:owner 被误判为主人私聊
        self.assertFalse(is_owner_dm("desktop:group:owner", [DESKTOP_OWNER_USER_ID]))
        self.assertFalse(is_owner_dm("bilibili:thread:owner", [DESKTOP_OWNER_USER_ID]))
        self.assertFalse(is_owner_dm("bilibili:feed:home", [DESKTOP_OWNER_USER_ID]))
        self.assertFalse(is_owner_dm("qq:dm:10001", [DESKTOP_OWNER_USER_ID]))

    def test_narrow_protocol_conformance_and_zero_core_brain_imports(self) -> None:
        host = _FakeDesktopHost()
        self.assertIsInstance(host, AdapterHostPort)
        self.assertIsInstance(host, DesktopStatePort)
        self.assertIsInstance(host, DesktopActionPort)
        self.assertIsInstance(host, DesktopMemoryApprovalPort)
        self.assertIsInstance(host, DesktopBridgePorts)
        self.assertEqual(host.canonical_owner_user_id, "qq:user:10001")

        incomplete = _IncompleteDesktopHost()
        self.assertIsInstance(incomplete, AdapterHostPort)
        self.assertNotIsInstance(incomplete, DesktopStatePort)
        self.assertNotIsInstance(incomplete, DesktopActionPort)
        self.assertNotIsInstance(incomplete, DesktopMemoryApprovalPort)
        self.assertNotIsInstance(incomplete, DesktopBridgePorts)

        # 验证 adapters/desktop/ 零导入 core.brain，且 core/protocol.py 零导入 adapters/integrations/tools
        desktop_dir = CHATROBOT_ROOT / "src" / "adapters" / "desktop"
        for py_file in sorted(desktop_dir.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name == "core.brain" or alias.name.startswith("core.brain.")
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertFalse(mod == "core.brain" or mod.startswith("core.brain."))

        protocol_path = CHATROBOT_ROOT / "src" / "core" / "protocol.py"
        proto_tree = ast.parse(
            protocol_path.read_text(encoding="utf-8"), filename=str(protocol_path)
        )
        for node in ast.walk(proto_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith(("adapters", "integrations", "tools")))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                self.assertFalse(mod.startswith(("adapters", "integrations", "tools")))


class TestDesktopBridgeConfigAndOwnerClosure(unittest.TestCase):
    def test_env_example_documents_all_five_desktop_keys(self) -> None:
        example = (CHATROBOT_ROOT / ".env.example").read_text(encoding="utf-8")
        for expected in (
            "ENABLE_DESKTOP_BRIDGE=false",
            "DESKTOP_BRIDGE_HOST=127.0.0.1",
            "DESKTOP_BRIDGE_PORT=0",
            "DESKTOP_TOUCH_COOLDOWN_SECONDS=20",
            "DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS=1.0",
        ):
            self.assertIn(expected, example)

    def test_loopback_host_fail_closed_validation(self) -> None:
        self.assertEqual(validate_desktop_bridge_host(""), "127.0.0.1")
        self.assertEqual(validate_desktop_bridge_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(validate_desktop_bridge_host("localhost"), "localhost")
        self.assertEqual(validate_desktop_bridge_host("  LocalHost  "), "localhost")

        bad_hosts = (
            "0.0.0.0",
            "::",
            "::1",
            "192.168.1.10",
            "10.0.0.2",
            "172.16.0.1",
            "127.0.0.2",
            "example.com",
            "http://127.0.0.1",
        )
        for bad_host in bad_hosts:
            with self.subTest(bad_host=bad_host):
                with self.assertRaises(ValueError):
                    validate_desktop_bridge_host(bad_host)
                with self.assertRaises(ValueError):
                    DesktopBridgeConfig(host=bad_host)

        # 即使 ENABLE_DESKTOP_BRIDGE=false，在 .env 中填写非回环主机也必须 fail-closed 抛 ValueError
        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            env.write_text(
                "ENABLE_DESKTOP_BRIDGE=false\nDESKTOP_BRIDGE_HOST=0.0.0.0\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                Settings(env_path=env)

            env_lan = Path(tmpdir) / ".env_lan"
            env_lan.write_text(
                "ENABLE_DESKTOP_BRIDGE=true\nDESKTOP_BRIDGE_HOST=192.168.1.25\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                Settings(env_path=env_lan)

            env_empty = Path(tmpdir) / ".env_empty"
            env_empty.write_text("", encoding="utf-8")
            with self.assertRaises(ValueError):
                Settings(env_path=env_empty, desktop_bridge_host="my-lan-host.local")

    def test_port_bounds_and_value_object_immutability(self) -> None:
        self.assertEqual(parse_desktop_bridge_port(""), 0)
        self.assertEqual(parse_desktop_bridge_port(0), 0)
        self.assertEqual(parse_desktop_bridge_port("0"), 0)
        self.assertEqual(parse_desktop_bridge_port(1024), 1024)
        self.assertEqual(parse_desktop_bridge_port("65535"), 65535)

        for bad_port in (-1, 1, 80, 1023, 65536, 99999, "abc", True):
            with self.subTest(bad_port=bad_port):
                with self.assertRaises(ValueError):
                    parse_desktop_bridge_port(bad_port)

        with tempfile.TemporaryDirectory() as tmpdir:
            env_bad_port = Path(tmpdir) / ".env"
            env_bad_port.write_text("DESKTOP_BRIDGE_PORT=80\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                Settings(env_path=env_bad_port)

        cfg_obj = DesktopBridgeConfig(
            enable_desktop_bridge=True,
            host="LOCALHOST",
            port=18765,
            touch_cooldown_seconds=30,
            state_push_min_interval_seconds=2.5,
        )
        self.assertEqual(cfg_obj.host, "localhost")
        self.assertEqual(cfg_obj.port, 18765)
        self.assertEqual(len(fields(DesktopBridgeConfig)), 5)
        with self.assertRaises(FrozenInstanceError):
            cast(Any, cfg_obj).port = 9999

        with self.assertRaises(ValueError):
            DesktopBridgeConfig(touch_cooldown_seconds=4)
        with self.assertRaises(ValueError):
            DesktopBridgeConfig(touch_cooldown_seconds=601)
        with self.assertRaises(ValueError):
            DesktopBridgeConfig(state_push_min_interval_seconds=0.1)
        with self.assertRaises(ValueError):
            DesktopBridgeConfig(state_push_min_interval_seconds=10.5)
        with self.assertRaises(ValueError):
            DesktopBridgeConfig(state_push_min_interval_seconds=float("nan"))

    def test_restart_freeze_and_hot_reload_boundaries(self) -> None:
        self.assertEqual(
            DESKTOP_BRIDGE_RESTART_KEYS,
            frozenset({"ENABLE_DESKTOP_BRIDGE", "DESKTOP_BRIDGE_HOST", "DESKTOP_BRIDGE_PORT"}),
        )
        self.assertEqual(
            DESKTOP_BRIDGE_HOT_RELOAD_KEYS,
            frozenset(
                {"DESKTOP_TOUCH_COOLDOWN_SECONDS", "DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS"}
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            env = Path(tmpdir) / ".env"
            env.write_text(
                "ENABLE_DESKTOP_BRIDGE=false\n"
                "DESKTOP_BRIDGE_HOST=127.0.0.1\n"
                "DESKTOP_BRIDGE_PORT=0\n"
                "DESKTOP_TOUCH_COOLDOWN_SECONDS=20\n"
                "DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS=1.0\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env)
            self.assertEqual(
                cfg.desktop_bridge_config,
                DesktopBridgeConfig(
                    enable_desktop_bridge=False,
                    host="127.0.0.1",
                    port=0,
                    touch_cooldown_seconds=20,
                    state_push_min_interval_seconds=1.0,
                ),
            )

            # 热重载：前 3 项冻结不生效，后 2 项热重载并按上下界钳制
            env.write_text(
                "ENABLE_DESKTOP_BRIDGE=true\n"
                "DESKTOP_BRIDGE_HOST=localhost\n"
                "DESKTOP_BRIDGE_PORT=19000\n"
                "DESKTOP_TOUCH_COOLDOWN_SECONDS=999\n"
                "DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS=0.05\n",
                encoding="utf-8",
            )
            mtime_ns = max(env.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertFalse(cfg.enable_desktop_bridge)
            self.assertEqual(cfg.desktop_bridge_host, "127.0.0.1")
            self.assertEqual(cfg.desktop_bridge_port, 0)
            self.assertEqual(cfg.desktop_touch_cooldown_seconds, 600)
            self.assertAlmostEqual(cfg.desktop_state_push_min_interval_seconds, 0.2)

            # 下界与上界反方向钳制 + 非法值回退
            env.write_text(
                "DESKTOP_TOUCH_COOLDOWN_SECONDS=1\nDESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS=99.0\n",
                encoding="utf-8",
            )
            mtime_ns = max(env.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.desktop_touch_cooldown_seconds, 5)
            self.assertAlmostEqual(cfg.desktop_state_push_min_interval_seconds, 10.0)

            env.write_text(
                "DESKTOP_TOUCH_COOLDOWN_SECONDS=bad\nDESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS=nan\n",
                encoding="utf-8",
            )
            mtime_ns = max(env.stat().st_mtime_ns, cfg._env_mtime_ns) + 2_000_000
            os.utime(env, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.desktop_touch_cooldown_seconds, 5)
            self.assertAlmostEqual(cfg.desktop_state_push_min_interval_seconds, 10.0)

            # MUAI_FREEZE_RESTART_KEYS=1 下即便 force=True 也不解冻重启键
            env.write_text(
                "ENABLE_DESKTOP_BRIDGE=true\n"
                "DESKTOP_BRIDGE_HOST=localhost\n"
                "DESKTOP_BRIDGE_PORT=19001\n"
                "DESKTOP_TOUCH_COOLDOWN_SECONDS=45\n"
                "DESKTOP_STATE_PUSH_MIN_INTERVAL_SECONDS=2.0\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"MUAI_FREEZE_RESTART_KEYS": "1"}, clear=False):
                self.assertTrue(cfg.reload_if_changed(force=True))
            self.assertFalse(cfg.enable_desktop_bridge)
            self.assertEqual(cfg.desktop_bridge_host, "127.0.0.1")
            self.assertEqual(cfg.desktop_bridge_port, 0)
            self.assertEqual(cfg.desktop_touch_cooldown_seconds, 45)
            self.assertAlmostEqual(cfg.desktop_state_push_min_interval_seconds, 2.0)

    def test_owner_identity_closure_enabled_vs_disabled_and_canonical_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            # 1) 关闭桥接：不注入 desktop:user:owner，不开启 identity_links
            env_off = Path(tmpdir) / ".env_off"
            env_off.write_text(
                "ENABLE_DESKTOP_BRIDGE=false\n"
                "OWNER_QQ=20002,10001\n"
                "ADMIN_USERS=30003\n"
                "ALLOWED_PRIVATE_USERS=10001\n",
                encoding="utf-8",
            )
            cfg_off = Settings(env_path=env_off)
            self.assertFalse(cfg_off.enable_desktop_bridge)
            self.assertFalse(cfg_off.enable_cross_platform_identity_links)
            self.assertNotIn(DESKTOP_OWNER_USER_ID, cfg_off.owner_users)
            self.assertNotIn(DESKTOP_OWNER_USER_ID, cfg_off.admin_users)
            self.assertNotIn(DESKTOP_OWNER_USER_ID, cfg_off.allowed_private_users)
            self.assertFalse(is_owner_dm(DESKTOP_OWNER_SESSION_ID, cfg_off.owner_users))
            self.assertEqual(cfg_off.canonical_owner_user_id, "qq:user:20002")

            # 2) 开启桥接：显式纳入 desktop:user:owner，但零开启 identity_links 且主主人保持原 QQ 主人
            env_on = Path(tmpdir) / ".env_on"
            env_on.write_text(
                "ENABLE_DESKTOP_BRIDGE=true\n"
                "OWNER_QQ=20002,10001\n"
                "ADMIN_USERS=30003\n"
                "ALLOWED_PRIVATE_USERS=10001\n",
                encoding="utf-8",
            )
            cfg_on = Settings(env_path=env_on)
            self.assertTrue(cfg_on.enable_desktop_bridge)
            self.assertFalse(cfg_on.enable_cross_platform_identity_links)
            self.assertIn(DESKTOP_OWNER_USER_ID, cfg_on.owner_users)
            self.assertIn(DESKTOP_OWNER_USER_ID, cfg_on.admin_users)
            self.assertIn(DESKTOP_OWNER_USER_ID, cfg_on.allowed_private_users)
            self.assertTrue(is_owner_dm(DESKTOP_OWNER_SESSION_ID, cfg_on.owner_users))
            self.assertTrue(is_owner_dm("qq:dm:20002", cfg_on.owner_users))
            self.assertFalse(is_owner_dm("desktop:group:owner", cfg_on.owner_users))
            self.assertEqual(cfg_on.canonical_owner_user_id, "qq:user:20002")

            # 热重载后仍维持桌面主人集合（不被覆盖丢失）
            env_on.write_text(
                "ENABLE_DESKTOP_BRIDGE=false\nOWNER_QQ=20002,10001\nBOT_NAME=热重载校验\n",
                encoding="utf-8",
            )
            mtime_ns = max(env_on.stat().st_mtime_ns, cfg_on._env_mtime_ns) + 2_000_000
            os.utime(env_on, ns=(mtime_ns, mtime_ns))
            self.assertTrue(cfg_on.reload_if_changed())
            self.assertTrue(cfg_on.enable_desktop_bridge)
            self.assertIn(DESKTOP_OWNER_USER_ID, cfg_on.owner_users)
            self.assertIn(DESKTOP_OWNER_USER_ID, cfg_on.admin_users)
            self.assertIn(DESKTOP_OWNER_USER_ID, cfg_on.allowed_private_users)

            # 3) 未配置非桌面主人时：开启桥接回退 desktop:user:owner，关闭桥接返回空串
            env_desktop_only = Path(tmpdir) / ".env_desktop_only"
            env_desktop_only.write_text("ENABLE_DESKTOP_BRIDGE=true\n", encoding="utf-8")
            cfg_desktop_only = Settings(env_path=env_desktop_only)
            self.assertEqual(cfg_desktop_only.canonical_owner_user_id, DESKTOP_OWNER_USER_ID)
            self.assertTrue(is_owner_dm(DESKTOP_OWNER_SESSION_ID, cfg_desktop_only.owner_users))

            env_none = Path(tmpdir) / ".env_none"
            env_none.write_text("ENABLE_DESKTOP_BRIDGE=false\n", encoding="utf-8")
            cfg_none = Settings(env_path=env_none)
            self.assertEqual(cfg_none.canonical_owner_user_id, "")

            # 4) P1 回归：关闭桥接时即使 .env 手动写入 desktop:user:owner，也必须从所有主体集合剔除且 canonical_owner 永不返回它
            env_manual_desktop = Path(tmpdir) / ".env_manual_desktop"
            env_manual_desktop.write_text(
                "ENABLE_DESKTOP_BRIDGE=false\n"
                "OWNER_QQ=desktop:user:owner,10001\n"
                "ADMIN_USERS=desktop:user:owner,30003\n"
                "ALLOWED_PRIVATE_USERS=desktop:user:owner,10001\n",
                encoding="utf-8",
            )
            cfg_manual = Settings(env_path=env_manual_desktop)
            self.assertNotIn(DESKTOP_OWNER_USER_ID, cfg_manual.owner_users)
            self.assertNotIn(DESKTOP_OWNER_USER_ID, cfg_manual.admin_users)
            self.assertNotIn(DESKTOP_OWNER_USER_ID, cfg_manual.allowed_private_users)
            self.assertFalse(is_owner_dm(DESKTOP_OWNER_SESSION_ID, cfg_manual.owner_users))
            self.assertEqual(cfg_manual.canonical_owner_user_id, "qq:user:10001")

            env_manual_only = Path(tmpdir) / ".env_manual_only"
            env_manual_only.write_text(
                "ENABLE_DESKTOP_BRIDGE=false\n"
                "OWNER_QQ=desktop:user:owner\n"
                "ADMIN_USERS=desktop:user:owner\n"
                "ALLOWED_PRIVATE_USERS=desktop:user:owner\n",
                encoding="utf-8",
            )
            cfg_manual_only = Settings(env_path=env_manual_only)
            self.assertEqual(cfg_manual_only.owner_users, set())
            self.assertEqual(cfg_manual_only.admin_users, set())
            self.assertEqual(cfg_manual_only.allowed_private_users, set())
            self.assertEqual(cfg_manual_only.canonical_owner_user_id, "")
            # 即使运行期被外部直接塞入 owner_users，桥接关闭态 canonical_owner_user_id 仍绝不回退 desktop:user:owner
            cfg_manual_only.owner_users.add(DESKTOP_OWNER_USER_ID)
            self.assertEqual(cfg_manual_only.canonical_owner_user_id, "")


class TestDesktopDTOsSanitizationAndMicroState(unittest.TestCase):
    def test_sanitization_redacts_tokens_keys_cookies_and_host_paths(self) -> None:
        fake_google_key = "AIza" + "Z" * 24
        fake_sk_key = "sk-" + "9" * 24
        raw = (
            f"Authorization: Bearer tok_super_secret_123456 "
            f"GEMINI_API_KEY={fake_google_key} {fake_sk_key} "
            f"SESSDATA=raw_cookie_val_999 Cookie: bili_jct=abc123 "
            r"win=C:\Users\alice\Desktop\.env unc=\\filesrv\share\secret.db "
            "posix=/home/alice/ChatRobot/runtime/desktop_bridge.json\nline2"
        )
        cleaned = sanitize_desktop_text(raw, max_chars=512)
        for forbidden in (
            "tok_super_secret_123456",
            fake_google_key,
            fake_sk_key,
            "raw_cookie_val_999",
            "abc123",
            r"C:\Users\alice",
            r"\\filesrv\share",
            "/home/alice/ChatRobot",
            "\n",
        ):
            self.assertNotIn(forbidden, cleaned)
        self.assertIn("[REDACTED]", cleaned)
        self.assertIn("[PATH_REDACTED]", cleaned)

        payload = sanitize_desktop_payload(
            {
                "ok": True,
                "token": "secret-bearer-token-xyz",
                "api_key": fake_google_key,
                "fixed_system_prefix": "INTERNAL PROMPT DO NOT LEAK",
                "system_prompt": "SECRET PERSONA",
                "env_path": r"D:\Desktop\code\GeminiChatRobot\ChatRobot\.env",
                "db_path": "/var/lib/muai/memory.db",
                "nested": {
                    "note": r"读取失败: D:\secret\file.txt Bearer xyz987654",
                    "score": float("nan"),
                    "inf_val": float("inf"),
                },
            }
        )
        self.assertEqual(payload["token"], "[REDACTED]")
        self.assertEqual(payload["api_key"], "[REDACTED]")
        self.assertNotIn("fixed_system_prefix", payload)
        self.assertNotIn("system_prompt", payload)
        self.assertNotIn("env_path", payload)
        self.assertNotIn("db_path", payload)
        self.assertEqual(payload["nested"]["score"], 0.0)
        self.assertEqual(payload["nested"]["inf_val"], 0.0)
        serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        self.assertNotIn("secret-bearer-token-xyz", serialized)
        self.assertNotIn("INTERNAL PROMPT", serialized)
        self.assertNotIn(r"D:\secret", serialized)
        self.assertNotIn("xyz987654", serialized)

    def test_state_snapshot_serialization_immutability_and_zero_leak(self) -> None:
        affect = DesktopAffectView(
            enabled=True,
            has_active=True,
            dominant_polarity="positive",
            is_moderate_negative=False,
            active_items=(
                DesktopAffectItemView(
                    flavor_id="joy_smug",
                    label_zh="开心 / 小得意",
                    polarity="positive",
                    target_scope="owner",
                    stage="peak",
                    remaining_seconds=1500,
                    intensity=0.684,
                ),
            ),
            last_turn_closed_cleanly=True,
            offline_gap_detected=False,
        )
        micro = derive_desktop_micro_state(
            activity_mode="活跃",
            energy=88.0,
            satiety=75.0,
            affect_flavor_id="joy_smug",
            affect_stage="peak",
            pending_approval_count=2,
        )
        snap = DesktopStateSnapshot(
            protocol_version=DESKTOP_PROTOCOL_VERSION,
            boot_id="boot-uuid-001",
            event_seq=7,
            activity_mode="活跃",
            levels={
                "energy": 88.0,
                "satiety": 75.0,
                "mood": 72.5,
                "mood_fast": 3.2,
                "mood_slow": 69.3,
                "social_battery": 84.0,
            },
            affect=affect,
            wake_state={"ready": True, "is_awake_recently": False},
            dashboard={
                "summary": r"正常，禁止透出 C:\Users\alice\.env",
                "fixed_system_prefix": "MUST_BE_STRIPPED",
            },
            token_budget={"used_tokens": 500, "daily_limit": 100000, "token": "secret123456"},
            provider_health={"active_provider": "gemini", "healthy": True},
            pending_approval_count=2,
            micro_state=micro,
            background_glint=micro.background_glint,
            updated_at=1767225600,
        )

        with self.assertRaises(FrozenInstanceError):
            cast(Any, snap).event_seq = 99
        with self.assertRaises(TypeError):
            cast(Any, snap.levels)["energy"] = 0.0
        with self.assertRaises(TypeError):
            cast(Any, snap.dashboard)["summary"] = "mutated"

        data = snap.to_dict()
        self.assertEqual(
            set(data.keys()),
            {
                "protocol_version",
                "boot_id",
                "event_seq",
                "activity_mode",
                "levels",
                "affect",
                "wake_state",
                "dashboard",
                "token_budget",
                "provider_health",
                "pending_approval_count",
                "micro_state",
                "background_glint",
                "updated_at",
            },
        )
        self.assertEqual(data["protocol_version"], 1)
        self.assertEqual(data["micro_state"]["pose_hint"], "click_happy")
        self.assertEqual(data["background_glint"], "approval")
        self.assertAlmostEqual(data["affect"]["active_items"][0]["intensity"], 0.684)
        encoded = json.dumps(data, ensure_ascii=False, allow_nan=False)
        self.assertNotIn("MUST_BE_STRIPPED", encoded)
        self.assertNotIn("secret123456", encoded)
        self.assertNotIn(r"C:\Users\alice", encoded)

    def test_affect_item_view_clamps_and_serializes_intensity(self) -> None:
        item_high = DesktopAffectItemView.from_mapping(
            {
                "flavor_id": "excited",
                "label_zh": "兴奋",
                "polarity": "positive",
                "target_scope": "owner",
                "stage": "peak",
                "remaining_seconds": 300,
                "intensity": 1.85,
            }
        )
        self.assertEqual(item_high.intensity, 1.0)
        self.assertEqual(item_high.to_dict()["intensity"], 1.0)

        item_low = DesktopAffectItemView.from_mapping(
            {
                "flavor_id": "worried",
                "intensity": -0.4,
            }
        )
        self.assertEqual(item_low.intensity, 0.0)

        item_nan = DesktopAffectItemView.from_mapping(
            {
                "flavor_id": "angry",
                "intensity": float("nan"),
            }
        )
        self.assertEqual(item_nan.intensity, 0.0)

        item_bool = DesktopAffectItemView.from_mapping(
            {
                "flavor_id": "warm_cozy",
                "intensity": True,
            }
        )
        self.assertEqual(item_bool.intensity, 0.0)

        item_valid = DesktopAffectItemView.from_mapping(
            {
                "flavor_id": "flustered",
                "intensity": 0.4567,
            }
        )
        self.assertAlmostEqual(item_valid.intensity, 0.457)

    def test_touch_event_strict_validation(self) -> None:
        for zone in ("head", "cheek", "body"):
            for gesture in ("tap", "double_tap", "stroke"):
                ev = DesktopTouchEvent(zone=zone.upper(), gesture=gesture.upper(), client_ts=100)
                self.assertEqual(ev.zone, zone)
                self.assertEqual(ev.gesture, gesture)
                self.assertEqual(ev.to_dict(), {"zone": zone, "gesture": gesture, "client_ts": 100})

        ev_from_map = DesktopTouchEvent.from_mapping({"zone": "head", "gesture": "stroke"})
        self.assertEqual(ev_from_map.to_dict(), {"zone": "head", "gesture": "stroke"})

        for bad_zone in ("", "tail", "ear", "../head", 123):
            with self.assertRaises(ValueError):
                DesktopTouchEvent(zone=cast(Any, bad_zone), gesture="tap")
        for bad_gesture in ("", "punch", "shake", None):
            with self.assertRaises(ValueError):
                DesktopTouchEvent(zone="head", gesture=cast(Any, bad_gesture))
        with self.assertRaises(ValueError):
            DesktopTouchEvent(zone="head", gesture="tap", client_ts=True)
        with self.assertRaises(ValueError):
            DesktopTouchEvent(zone="head", gesture="tap", client_ts=-1)

    def test_memory_candidate_feed_result_and_doctor_summary_dtos(self) -> None:
        cand = DesktopMemoryCandidateView.from_mapping(
            {
                "id": 42,
                "category": "preference",
                "content": r"主人喜欢抹茶蛋糕 Bearer secret_abc123 /home/user/.env",
                "source_kind": "user_explicit",
                "confidence": 1.4,
                "conflict_status": "potential_conflict",
                "conflict_target_ids": [7, 7, 9],
                "evidence_count": 3,
                "created_at": 1767225000,
                "expires_at": 1767829800,
            }
        )
        cand_dict = cand.to_dict()
        self.assertEqual(cand_dict["candidate_id"], 42)
        self.assertEqual(cand_dict["confidence"], 1.0)
        self.assertEqual(cand_dict["conflict_target_ids"], [7, 9])
        self.assertNotIn("secret_abc123", cand_dict["summary"])
        self.assertNotIn("/home/user/.env", cand_dict["summary"])

        with self.assertRaises(ValueError):
            DesktopMemoryCandidateView(candidate_id=0, category="fact", summary="bad")
        with self.assertRaises(ValueError):
            DesktopMemoryCandidateView(candidate_id=True, category="fact", summary="bad")

        self.assertEqual(resolve_food_action_hint("麻辣火锅"), "eat_hotpot")
        self.assertEqual(resolve_food_action_hint("草莓冰淇淋"), "eat_icecream")
        self.assertEqual(resolve_food_action_hint("小鱼干"), "eat_token")
        self.assertEqual(resolve_food_action_hint("未知点心"), "eat_snack")

        feed = DesktopFeedResult.from_mapping(
            {
                "accepted": True,
                "food_name": "豚骨拉面",
                "satiety_before": 40.0,
                "satiety_after": 68.5,
                "mood_before": 60.0,
                "mood_after": 64.0,
                "applied_mood_delta": 4.0,
                "satiety_label": "刚好",
            }
        )
        self.assertEqual(feed.action_hint, "eat_noodles")
        self.assertEqual(feed.to_dict()["action_hint"], "eat_noodles")

        doc = DesktopDoctorSummary.from_mapping(
            {
                "schema_version": 1,
                "mode": "offline",
                "checks": [
                    {"name": "config_env", "status": "PASS", "advice": "ok"},
                    {
                        "name": "db_access",
                        "status": "WARN",
                        "error_category": "missing_file",
                        "advice": r"检查 C:\Users\alice\memory.db",
                    },
                ],
            },
            checked_at=1767225600,
        )
        doc_dict = doc.to_dict()
        self.assertEqual(doc_dict["summary"], {"pass": 1, "warn": 1, "fail": 0, "skipped": 0})
        self.assertEqual(doc_dict["exit_code"], 0)
        self.assertNotIn(r"C:\Users\alice", doc_dict["checks"][1]["advice"])
        self.assertIsInstance(doc.checks[0], DesktopDoctorCheckView)

    def test_derive_desktop_micro_state_purity_and_state_mapping(self) -> None:
        # 1) 休眠（P1）优先让位所有情绪与后台微光
        sleeping = derive_desktop_micro_state(
            activity_mode="休眠",
            energy=15.0,
            affect_flavor_id="angry",
            affect_stage="moderate",
            is_awake_recently=True,
            pending_approval_count=3,
            background_activity="thinking",
        )
        self.assertEqual(sleeping.pose_hint, "act_nap")
        self.assertEqual(sleeping.energy_band, "sleeping")
        self.assertTrue(sleeping.is_sleeping)
        self.assertFalse(sleeping.is_awake_recently)
        self.assertEqual(sleeping.background_glint, "none")

        # 2) angry(owner) 退烧阶段映射 click_shy，中度阶段映射 play_gamer_rage
        angry_mod = derive_desktop_micro_state(
            activity_mode="活跃",
            energy=75.0,
            affect_flavor_id="angry",
            affect_stage="moderate",
        )
        self.assertEqual(angry_mod.pose_hint, "play_gamer_rage")
        angry_cool = derive_desktop_micro_state(
            activity_mode="活跃",
            energy=75.0,
            affect_flavor_id="angry",
            affect_stage="cooling",
        )
        self.assertEqual(angry_cool.pose_hint, "click_shy")

        # 3) 后台活动微光与苏醒/摸鱼/犯困映射
        bg_think = derive_desktop_micro_state(
            activity_mode="活跃",
            energy=80.0,
            background_activity="thinking",
        )
        self.assertEqual(bg_think.pose_hint, "work_think")
        self.assertEqual(bg_think.background_glint, "thinking")

        awake = derive_desktop_micro_state(
            activity_mode="活跃",
            energy=60.0,
            is_awake_recently=True,
        )
        self.assertEqual(awake.pose_hint, "act_stretch")
        self.assertEqual(awake.energy_band, "normal")

        slacking = derive_desktop_micro_state(activity_mode="摸鱼", energy=55.0)
        self.assertEqual(slacking.pose_hint, "whisper_daydream")

        sleepy = derive_desktop_micro_state(activity_mode="犯困", energy=25.0)
        self.assertEqual(sleepy.pose_hint, "act_yawn")
        self.assertEqual(sleepy.energy_band, "low")

        # 4) 纯函数确定性：相同输入重复调用产出相等不可变对象，零状态写回
        kwargs: dict[str, Any] = {
            "activity_mode": "活跃",
            "energy": 85.0,
            "satiety": 70.0,
            "affect_flavor_id": "warm_cozy",
            "pending_approval_count": 1,
        }
        snapshot_before = dict(kwargs)
        first = derive_desktop_micro_state(**kwargs)
        second = derive_desktop_micro_state(**kwargs)
        self.assertEqual(first, second)
        self.assertEqual(kwargs, snapshot_before)
        self.assertIsInstance(first, DesktopMicroState)
        with self.assertRaises(FrozenInstanceError):
            cast(Any, first).pose_hint = "mutated"

    def test_p1_sanitization_hyphenated_keys_and_single_segment_posix_paths(self) -> None:
        # 1) 连字符/点号/斜杠/Unicode 破折号变体敏感键与禁用提示词键均被脱敏或剥离
        sanitized = sanitize_desktop_payload(
            {
                "api-key": "secret-k1",
                "api.key": "secret-k2",
                "api\u2013key": "secret-k3",
                "access-token": "secret-t1",
                "access/token": "secret-t2",
                "refresh-token": "secret-r1",
                "set-cookie": "SESSDATA=abc",
                "bearer-token": "secret-b1",
                "system-prompt": "SECRET_SYSTEM_PROMPT",
                "system.prompt": "SECRET_DOT_PROMPT",
                "raw-prompt": "SECRET_RAW_PROMPT",
                "fixed-system-prefix": "SECRET_PREFIX",
                "label": "开心 / 小得意",
            }
        )
        self.assertEqual(sanitized["api-key"], "[REDACTED]")
        self.assertEqual(sanitized["api.key"], "[REDACTED]")
        self.assertEqual(sanitized["api\u2013key"], "[REDACTED]")
        self.assertEqual(sanitized["access-token"], "[REDACTED]")
        self.assertEqual(sanitized["access/token"], "[REDACTED]")
        self.assertEqual(sanitized["refresh-token"], "[REDACTED]")
        self.assertEqual(sanitized["set-cookie"], "[REDACTED]")
        self.assertEqual(sanitized["bearer-token"], "[REDACTED]")
        self.assertNotIn("system-prompt", sanitized)
        self.assertNotIn("system.prompt", sanitized)
        self.assertNotIn("raw-prompt", sanitized)
        self.assertNotIn("fixed-system-prefix", sanitized)
        self.assertEqual(sanitized["label"], "开心 / 小得意")

        # 2) 单段 POSIX 绝对路径（含 /tmp /home /etc /var /Users /root /workspace /secret /data）被脱敏，
        #    中文斜杠指令（/看板 /记忆）、带空格斜杠文案与数字分数（1/2）不受误伤
        for path_token in (
            "/tmp",
            "/home",
            "/etc",
            "/var",
            "/Users",
            "/root",
            "/workspace",
            "/secret",
            "/data",
        ):
            with self.subTest(path_token=path_token):
                cleaned = sanitize_desktop_text(f"目录 {path_token} 检查失败")
                self.assertNotIn(path_token, cleaned)
                self.assertIn("[PATH_REDACTED]", cleaned)
        self.assertEqual(sanitize_desktop_text("发送 /看板 查看状态"), "发送 /看板 查看状态")
        self.assertEqual(sanitize_desktop_text("发送 /记忆 待审"), "发送 /记忆 待审")
        self.assertEqual(sanitize_desktop_text("开心 / 小得意"), "开心 / 小得意")
        self.assertEqual(sanitize_desktop_text("安心 / 亲近依赖"), "安心 / 亲近依赖")
        self.assertEqual(sanitize_desktop_text("进度 1/2 完成"), "进度 1/2 完成")

    def test_p1_strict_int_and_safe_bool_validation_regressions(self) -> None:
        # 1) DesktopTouchEvent 拒绝浮点与非整型 client_ts
        for bad_ts in (12.5, True, False, -1, "12.5", "bad", object()):
            with self.subTest(bad_ts=bad_ts):
                with self.assertRaises(ValueError):
                    DesktopTouchEvent(zone="head", gesture="tap", client_ts=cast(Any, bad_ts))

        # 2) DesktopStateSnapshot.protocol_version 严格整数校验（统一抛 ValueError，不泄 TypeError）
        for bad_ver in ("bad", None, 1.5, True, 2, object()):
            with self.subTest(bad_ver=bad_ver):
                with self.assertRaises(ValueError):
                    DesktopStateSnapshot(protocol_version=cast(Any, bad_ver))

        # 3) DesktopMemoryCandidateView 严格 candidate_id 与安全 conflict_target_ids 过滤
        for bad_cid in (True, False, 0, -3, 1.5, "1.5", "bad", None, object()):
            with self.subTest(bad_cid=bad_cid):
                with self.assertRaises(ValueError):
                    DesktopMemoryCandidateView(
                        candidate_id=cast(Any, bad_cid), category="fact", summary="x"
                    )
                with self.assertRaises(ValueError):
                    DesktopMemoryCandidateView.from_mapping(
                        {"candidate_id": bad_cid, "category": "fact", "summary": "x"}
                    )

        cand_str_targets = DesktopMemoryCandidateView(
            candidate_id=5,
            category="fact",
            summary="safe",
            conflict_target_ids=cast(Any, "123"),
        )
        self.assertEqual(cand_str_targets.conflict_target_ids, ())

        cand_mixed_targets = DesktopMemoryCandidateView.from_mapping(
            {
                "candidate_id": 6,
                "category": "fact",
                "summary": "safe",
                "conflict_target_ids": [7, True, 3.5, "bad", None, -1, 7, 9, object()],
            }
        )
        self.assertEqual(cand_mixed_targets.conflict_target_ids, (7, 9))

        # 4) DesktopDoctorSummary.from_mapping 严格 schema_version 与 checked_at 校验
        for bad_schema in (None, "bad", 1.5, True, 2, object()):
            with self.subTest(bad_schema=bad_schema):
                with self.assertRaises(ValueError):
                    DesktopDoctorSummary.from_mapping({"schema_version": bad_schema})
        with self.assertRaises(ValueError):
            DesktopDoctorSummary.from_mapping({"schema_version": 1}, checked_at=True)
        with self.assertRaises(ValueError):
            DesktopDoctorSummary.from_mapping({"schema_version": 1}, checked_at=-5)
        with self.assertRaises(ValueError):
            DesktopDoctorSummary(checked_at=True)
        with self.assertRaises(ValueError):
            DesktopDoctorSummary(checked_at=-5)

        doc_explicit_zero = DesktopDoctorSummary.from_mapping(
            {"schema_version": 1, "checked_at": 1767225600},
            checked_at=0,
        )
        self.assertEqual(doc_explicit_zero.checked_at, 0)
        doc_bad_payload_ts = DesktopDoctorSummary.from_mapping(
            {"schema_version": 1, "checked_at": True}
        )
        self.assertEqual(doc_bad_payload_ts.checked_at, 0)
        doc_neg_payload_ts = DesktopDoctorSummary.from_mapping(
            {"schema_version": 1, "checked_at": -5}
        )
        self.assertEqual(doc_neg_payload_ts.checked_at, 0)

        # 5) derive_desktop_micro_state 非法 pending_approval_count 安全回退 0
        for bad_pending in ("bad", None, True, 3.7, -2):
            with self.subTest(bad_pending=bad_pending):
                ms = derive_desktop_micro_state(
                    activity_mode="活跃",
                    pending_approval_count=cast(Any, bad_pending),
                )
                self.assertEqual(ms.pending_approval_count, 0)
                self.assertEqual(ms.background_glint, "none")

        # 6) 字符串 "false" / "0" 绝不被 bool("false") 误判为 True
        micro_false = DesktopMicroState(
            is_sleeping=cast(Any, "false"),
            is_awake_recently=cast(Any, "0"),
        )
        self.assertFalse(micro_false.is_sleeping)
        self.assertFalse(micro_false.is_awake_recently)
        self.assertEqual(micro_false.energy_band, "normal")

        affect_false = DesktopAffectView.from_mapping(
            {
                "enabled": "false",
                "has_active": "false",
                "is_moderate_negative": "0",
                "last_turn_closed_cleanly": "false",
                "offline_gap_detected": "no",
            }
        )
        self.assertFalse(affect_false.enabled)
        self.assertFalse(affect_false.has_active)
        self.assertFalse(affect_false.is_moderate_negative)
        self.assertFalse(affect_false.last_turn_closed_cleanly)
        self.assertFalse(affect_false.offline_gap_detected)

        feed_false = DesktopFeedResult.from_mapping({"accepted": "false", "food_name": "小鱼干"})
        self.assertFalse(feed_false.accepted)


if __name__ == "__main__":
    unittest.main()
