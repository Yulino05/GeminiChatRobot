"""v0.6.1 Phase 4 渠道画像协议（ChannelProfile）与 4 条推导不变式单元测试。"""

from __future__ import annotations

import ast
import tempfile
import unittest
from dataclasses import FrozenInstanceError, fields
from enum import Enum
from pathlib import Path

import tests  # noqa: F401
from core.config import Settings
from core.protocol import (
    AdapterCapabilities,
    ChannelAdapter,
    ChannelProfile,
    IncomingMessage,
    InteractionMode,
    MemoryReadScope,
    MemoryWriteScope,
    PlatformAdapter,
    SessionScope,
    derive_channel_profile,
)


class TestChannelProfile(unittest.TestCase):
    def test_enums_and_frozen_channel_profile_field_contract(self) -> None:
        self.assertTrue(issubclass(InteractionMode, Enum))
        self.assertTrue(issubclass(MemoryReadScope, Enum))
        self.assertTrue(issubclass(MemoryWriteScope, Enum))

        # 严禁提前定义无对应平台的 semi_open_* 模式
        self.assertEqual(
            {m.name for m in InteractionMode},
            {"REALTIME_GROUP", "PRIVATE_IM", "PASSIVE_CONSUME", "PUBLIC_COMMENT"},
        )
        self.assertEqual(
            {m.name for m in MemoryReadScope},
            {"FULL_PRIVATE", "SCOPE_ONLY", "PUBLIC_READONLY"},
        )
        self.assertEqual(
            {m.name for m in MemoryWriteScope},
            {"FULL_PRIVATE", "SCOPE_ONLY", "EXPERIENCE_ONLY"},
        )

        self.assertEqual(
            [f.name for f in fields(ChannelProfile)],
            [
                "interaction_mode",
                "supports_stickers",
                "allow_proactive",
                "memory_read_scope",
                "memory_write_scope",
                "max_thread_turns",
            ],
        )

        sample = ChannelProfile(
            interaction_mode=InteractionMode.PRIVATE_IM,
            supports_stickers=True,
            allow_proactive=True,
            memory_read_scope=MemoryReadScope.FULL_PRIVATE,
            memory_write_scope=MemoryWriteScope.FULL_PRIVATE,
        )
        self.assertIsNone(sample.max_thread_turns)
        with self.assertRaises(FrozenInstanceError):
            sample.supports_stickers = False  # type: ignore[misc]

    def test_invariant_1_public_channel_strictly_isolated(self) -> None:
        # 即使误传 supports_proactive=True 或 is_private=True，is_public_channel=True 时仍强制公域只读隔离
        contradictory_caps = AdapterCapabilities(
            supports_proactive=True,
            proactive_window_hours=24,
            supports_markdown=False,
            is_public_channel=True,
        )
        comment_scope = SessionScope(
            platform="bilibili",
            session_id="bilibili:group:90001",
            target_id="90001",
            is_private=True,
            is_public_channel=True,
        )
        comment_profile = derive_channel_profile(
            contradictory_caps,
            comment_scope,
            is_passive_consume=False,
            max_thread_turns=3,
        )
        self.assertIs(comment_profile.interaction_mode, InteractionMode.PUBLIC_COMMENT)
        self.assertIs(comment_profile.memory_read_scope, MemoryReadScope.PUBLIC_READONLY)
        self.assertIs(comment_profile.memory_write_scope, MemoryWriteScope.EXPERIENCE_ONLY)
        self.assertFalse(comment_profile.supports_stickers)
        self.assertFalse(comment_profile.allow_proactive)
        self.assertEqual(comment_profile.max_thread_turns, 3)

        consume_profile = derive_channel_profile(
            contradictory_caps,
            comment_scope,
            is_passive_consume=True,
            max_thread_turns=3,
        )
        self.assertIs(consume_profile.interaction_mode, InteractionMode.PASSIVE_CONSUME)
        self.assertIs(consume_profile.memory_read_scope, MemoryReadScope.PUBLIC_READONLY)
        self.assertIs(consume_profile.memory_write_scope, MemoryWriteScope.EXPERIENCE_ONLY)
        self.assertFalse(consume_profile.supports_stickers)
        self.assertFalse(consume_profile.allow_proactive)
        self.assertIsNone(consume_profile.max_thread_turns)

        # feed / thread 命名空间同样自动进入公域隔离
        feed_scope = SessionScope(
            platform="bilibili",
            session_id="bilibili:feed:auto_browse",
            target_id="auto_browse",
        )
        thread_scope = SessionScope(
            platform="bilibili",
            session_id="bilibili:thread:t_9fK2xQ",
            target_id="t_9fK2xQ",
        )
        neutral_caps = AdapterCapabilities()
        self.assertIs(
            derive_channel_profile(neutral_caps, feed_scope).interaction_mode,
            InteractionMode.PASSIVE_CONSUME,
        )
        self.assertIs(
            derive_channel_profile(neutral_caps, thread_scope).interaction_mode,
            InteractionMode.PUBLIC_COMMENT,
        )

    def test_invariant_2_max_thread_turns_comes_exclusively_from_caller_settings(self) -> None:
        pub_caps = AdapterCapabilities(is_public_channel=True)
        pub_scope = SessionScope(
            platform="bilibili",
            session_id="bilibili:thread:t_abc",
            target_id="t_abc",
            is_public_channel=True,
        )

        # 未传入时不写死默认数值（保持 None）
        self.assertIsNone(derive_channel_profile(pub_caps, pub_scope).max_thread_turns)

        # 传入 Settings(BILI_THREAD_MAX_REPLIES) 时精确透传该配置值
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("BILI_THREAD_MAX_REPLIES=7\n", encoding="utf-8")
            cfg = Settings(env_path=env_path)
            derived = derive_channel_profile(
                pub_caps,
                pub_scope,
                max_thread_turns=cfg.bili_thread_max_replies,
            )
            self.assertEqual(derived.max_thread_turns, 7)

        # 非法类型与负数拒绝
        with self.assertRaises(TypeError):
            derive_channel_profile(pub_caps, pub_scope, max_thread_turns=True)
        with self.assertRaises(ValueError):
            derive_channel_profile(pub_caps, pub_scope, max_thread_turns=-1)

        # AST 校验 derive_channel_profile 内部不含任何写死的轮次上限常量（仅允许 0 下界校验）
        protocol_path = Path(__file__).resolve().parents[2] / "src" / "core" / "protocol.py"
        tree = ast.parse(protocol_path.read_text(encoding="utf-8"), filename=str(protocol_path))
        fn_node = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "derive_channel_profile"
        )
        int_literals = [
            node.value
            for node in ast.walk(fn_node)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, int)
            and not isinstance(node.value, bool)
        ]
        self.assertEqual(int_literals, [0])

    def test_invariant_3_private_dm_and_non_public_group_derivation(self) -> None:
        qq_caps = AdapterCapabilities(
            supports_proactive=True,
            proactive_window_hours=None,
            supports_markdown=False,
            is_public_channel=False,
        )
        dm_scope = SessionScope(
            platform="qq",
            session_id="qq:dm:10001",
            target_id="10001",
            is_private=True,
            is_public_channel=False,
        )
        group_scope = SessionScope(
            platform="qq",
            session_id="qq:group:100001",
            target_id="100001",
            is_private=False,
            is_public_channel=False,
        )

        dm_profile = derive_channel_profile(qq_caps, dm_scope)
        self.assertIs(dm_profile.interaction_mode, InteractionMode.PRIVATE_IM)
        self.assertTrue(dm_profile.supports_stickers)
        self.assertTrue(dm_profile.allow_proactive)
        self.assertIs(dm_profile.memory_read_scope, MemoryReadScope.FULL_PRIVATE)
        self.assertIs(dm_profile.memory_write_scope, MemoryWriteScope.FULL_PRIVATE)
        self.assertIsNone(dm_profile.max_thread_turns)

        group_profile = derive_channel_profile(qq_caps, group_scope)
        self.assertIs(group_profile.interaction_mode, InteractionMode.REALTIME_GROUP)
        self.assertTrue(group_profile.supports_stickers)
        self.assertTrue(group_profile.allow_proactive)
        self.assertIs(group_profile.memory_read_scope, MemoryReadScope.SCOPE_ONLY)
        self.assertIs(group_profile.memory_write_scope, MemoryWriteScope.SCOPE_ONLY)
        self.assertIsNone(group_profile.max_thread_turns)

        # 不支持主动推送的非公开适配器：allow_proactive 跟随 capabilities.supports_proactive 为 False
        passive_im_caps = AdapterCapabilities(supports_proactive=False, is_public_channel=False)
        self.assertFalse(derive_channel_profile(passive_im_caps, dm_scope).allow_proactive)
        self.assertFalse(derive_channel_profile(passive_im_caps, group_scope).allow_proactive)

    def test_invariant_4_existing_protocol_types_and_import_boundaries_unchanged(self) -> None:
        self.assertEqual(
            [f.name for f in fields(AdapterCapabilities)],
            [
                "supports_proactive",
                "proactive_window_hours",
                "supports_markdown",
                "is_public_channel",
            ],
        )
        self.assertEqual(
            [f.name for f in fields(SessionScope)],
            [
                "platform",
                "session_id",
                "target_id",
                "is_private",
                "is_public_channel",
            ],
        )

        class _CompatAdapter(PlatformAdapter):
            platform_name = "qq"

        adapter = _CompatAdapter()
        self.assertIsInstance(adapter, ChannelAdapter)
        self.assertEqual(adapter.capabilities, AdapterCapabilities())

        msg = IncomingMessage(
            platform="qq",
            session_id="qq:group:100001",
            target_id="100001",
            user_id="20001",
            self_id="99999",
            message_id=1,
            nickname="群友",
            text="hi",
            display_content="hi",
            is_private=False,
        )
        scope = msg.scope_for(adapter)
        self.assertTrue(scope.is_group)
        self.assertFalse(scope.is_private)
        self.assertFalse(scope.is_public_channel)


if __name__ == "__main__":
    unittest.main()
