"""跨平台命名空间标识符（SessionId 与 UserId）规范化与解析单元测试。"""

from __future__ import annotations

import unittest

import tests  # noqa: F401
from core.identifiers import (
    ExternalMessageIdInput,
    extract_platform,
    extract_raw_id,
    is_private_session_id,
    make_dm_session_id_for_user,
    make_session_id,
    make_user_id,
    normalize_external_message_id,
    normalize_session_id,
    normalize_user_id,
)
from core.protocol import IncomingMessage


class TestIdentifiers(unittest.TestCase):
    def test_external_message_id_normalization(self) -> None:
        self.assertIsNone(normalize_external_message_id(None))
        self.assertEqual(normalize_external_message_id(123), "123")
        self.assertEqual(normalize_external_message_id("  shard/42  "), "shard/42")
        self.assertIsNone(normalize_external_message_id("  "))
        with self.assertRaises(TypeError):
            normalize_external_message_id(True)

        value: ExternalMessageIdInput = "discord:evt:abc"
        self.assertEqual(normalize_external_message_id(value), "discord:evt:abc")

    def test_incoming_message_normalizes_external_and_reply_ids(self) -> None:
        incoming = IncomingMessage(
            platform="discord",
            session_id="discord:group:room",
            target_id="room",
            user_id="discord:user:alice",
            self_id="discord:user:bot",
            message_id=" evt:42 ",
            reply_message_id=7,
            nickname="Alice",
            text="hello",
            display_content="hello",
        )
        self.assertEqual(incoming.message_id, "evt:42")
        self.assertEqual(incoming.reply_message_id, "7")

    def test_session_id_formatting_and_legacy_normalization(self) -> None:
        self.assertEqual(make_session_id("qq", 100001), "qq:group:100001")
        self.assertEqual(make_session_id("qq", 12345, is_private=True), "qq:dm:12345")
        self.assertEqual(make_session_id("bilibili", "room_9001"), "bilibili:group:room_9001")
        self.assertEqual(normalize_session_id(100001), "qq:group:100001")
        self.assertEqual(normalize_session_id(-10000001), "qq:dm:10000001")
        self.assertEqual(normalize_session_id("-12345"), "qq:dm:12345")
        self.assertEqual(normalize_session_id("discord:dm:alice"), "discord:dm:alice")

        self.assertTrue(is_private_session_id("qq:dm:12345"))
        self.assertTrue(is_private_session_id(-12345))
        self.assertFalse(is_private_session_id("qq:group:100001"))

    def test_user_id_and_dm_derivation(self) -> None:
        self.assertEqual(make_user_id("qq", 20001), "qq:user:20001")
        self.assertEqual(normalize_user_id("20001"), "qq:user:20001")
        self.assertEqual(normalize_user_id("qq:20001"), "qq:user:20001")
        self.assertEqual(normalize_user_id("bilibili:user:uid_88"), "bilibili:user:uid_88")
        self.assertEqual(make_dm_session_id_for_user("qq:user:12345"), "qq:dm:12345")
        self.assertEqual(make_dm_session_id_for_user("discord:user:bob"), "discord:dm:bob")
        self.assertEqual(extract_platform("bilibili:group:90001"), "bilibili")
        self.assertEqual(extract_raw_id("qq:group:100001"), "100001")
        self.assertEqual(extract_raw_id("qq:user:20001"), "20001")


if __name__ == "__main__":
    unittest.main()
