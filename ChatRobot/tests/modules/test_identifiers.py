"""跨平台命名空间标识符（SessionId 与 UserId）规范化、新类型（feed/thread）与回归单元测试。"""

from __future__ import annotations

import unittest

import tests  # noqa: F401
from core.identifiers import (
    ExternalMessageIdInput,
    SessionKind,
    extract_platform,
    extract_raw_id,
    get_session_kind,
    is_owner_dm,
    is_private_session_id,
    make_dm_session_id_for_user,
    make_feed_session_id,
    make_session_id,
    make_thread_session_id,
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

    def test_incoming_message_normalizes_external_and_reply_ids_and_preserves_thread(self) -> None:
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

        thread_incoming = IncomingMessage(
            platform="bilibili",
            session_id="bilibili:thread:t_9fK2xQ",
            target_id="t_9fK2xQ",
            user_id="bilibili:user:555001",
            self_id="bilibili:user:999999",
            message_id=888,
            nickname="评论用户",
            text="好视频",
            display_content="好视频",
        )
        self.assertEqual(thread_incoming.session_id, "bilibili:thread:t_9fK2xQ")

    def test_session_id_v060_regression_group_dm_aliases_two_part_and_integers(self) -> None:
        # 整型与正负号回归
        self.assertEqual(make_session_id("qq", 100001), "qq:group:100001")
        self.assertEqual(make_session_id("qq", 12345, is_private=True), "qq:dm:12345")
        self.assertEqual(make_session_id("qq", -12345), "qq:dm:12345")
        self.assertEqual(make_session_id("qq", "-12345"), "qq:dm:12345")
        self.assertEqual(normalize_session_id(100001), "qq:group:100001")
        self.assertEqual(normalize_session_id(100001, is_private=True), "qq:dm:100001")
        self.assertEqual(normalize_session_id(-10000001), "qq:dm:10000001")
        self.assertEqual(normalize_session_id("-12345"), "qq:dm:12345")
        self.assertEqual(normalize_session_id(""), "")
        self.assertEqual(normalize_session_id("   "), "")

        # 单段、二段式输入回归
        self.assertEqual(make_session_id("bilibili", "room_9001"), "bilibili:group:room_9001")
        self.assertEqual(make_session_id("qq", "bilibili:9001"), "bilibili:group:9001")
        self.assertEqual(
            make_session_id("qq", "discord:alice", is_private=True),
            "discord:dm:alice",
        )
        self.assertEqual(normalize_session_id("group:100001"), "qq:group:100001")
        self.assertEqual(normalize_session_id("dm:12345"), "qq:dm:12345")
        self.assertEqual(
            normalize_session_id("group:9001", default_platform="bilibili"),
            "bilibili:group:9001",
        )
        self.assertEqual(normalize_session_id("bilibili:9001"), "bilibili:group:9001")
        self.assertEqual(
            normalize_session_id("discord:alice", is_private=True),
            "discord:dm:alice",
        )

        # 三段式 group / dm / room / channel 别名回归
        self.assertEqual(make_session_id("qq", "qq:group:100001"), "qq:group:100001")
        self.assertEqual(make_session_id("qq", "qq:dm:12345"), "qq:dm:12345")
        self.assertEqual(make_session_id("qq", "discord:room:lobby"), "discord:group:lobby")
        self.assertEqual(make_session_id("qq", "discord:channel:general"), "discord:group:general")
        self.assertEqual(normalize_session_id("discord:dm:alice"), "discord:dm:alice")
        self.assertEqual(normalize_session_id("QQ:ROOM:100001"), "qq:group:100001")
        self.assertEqual(normalize_session_id("QQ:CHANNEL:100001"), "qq:group:100001")

        self.assertTrue(is_private_session_id("qq:dm:12345"))
        self.assertTrue(is_private_session_id(-12345))
        self.assertFalse(is_private_session_id("qq:group:100001"))
        self.assertFalse(is_private_session_id(""))

    def test_feed_and_thread_session_id_idempotency_and_helpers(self) -> None:
        feed_sid = make_feed_session_id("Bilibili", "auto_browse")
        thread_sid = make_thread_session_id("Bilibili", "t_9fK2xQ-01")
        self.assertEqual(feed_sid, "bilibili:feed:auto_browse")
        self.assertEqual(thread_sid, "bilibili:thread:t_9fK2xQ-01")

        # normalize_session_id 与 make_session_id 原样保留且多次调用严格幂等
        for sample in ("bilibili:feed:auto_browse", "bilibili:thread:t_abc"):
            norm_once = normalize_session_id(sample)
            norm_twice = normalize_session_id(norm_once)
            made_once = make_session_id("bilibili", sample)
            made_twice = make_session_id("bilibili", made_once, is_private=True)
            self.assertEqual(norm_once, sample)
            self.assertEqual(norm_twice, sample)
            self.assertEqual(made_once, sample)
            self.assertEqual(made_twice, sample)

        # 大小写平台与类型前缀规范化为小写，但保留 opaque_key 原始大小写
        self.assertEqual(
            normalize_session_id("BILIBILI:THREAD:t_AbC-99"),
            "bilibili:thread:t_AbC-99",
        )
        self.assertEqual(
            make_session_id("bilibili", "BILIBILI:FEED:Daily_Browse-1"),
            "bilibili:feed:Daily_Browse-1",
        )

        # 边界长度 1 与 64 均合法
        key_1 = "x"
        key_64 = "t_" + ("A9_-" * 15) + "Zz"
        self.assertEqual(len(key_64), 64)
        self.assertEqual(make_thread_session_id("bilibili", key_1), "bilibili:thread:x")
        self.assertEqual(make_thread_session_id("bilibili", key_64), f"bilibili:thread:{key_64}")

    def test_session_kind_query_and_extractors_for_all_types(self) -> None:
        self.assertIs(get_session_kind("qq:group:100001"), SessionKind.GROUP)
        self.assertIs(get_session_kind("qq:room:100001"), SessionKind.GROUP)
        self.assertIs(get_session_kind("qq:channel:100001"), SessionKind.GROUP)
        self.assertIs(get_session_kind(100001), SessionKind.GROUP)
        self.assertIs(get_session_kind("qq:dm:12345"), SessionKind.DM)
        self.assertIs(get_session_kind(-12345), SessionKind.DM)
        self.assertIs(get_session_kind("bilibili:feed:auto_browse"), SessionKind.FEED)
        self.assertIs(get_session_kind("bilibili:thread:t_9fK2xQ"), SessionKind.THREAD)

        # feed / thread 绝不被判为私聊或主人私聊
        for non_dm in ("bilibili:feed:auto_browse", "bilibili:thread:t_9fK2xQ"):
            self.assertFalse(is_private_session_id(non_dm))
            self.assertFalse(
                is_owner_dm(
                    non_dm,
                    {"bilibili:user:auto_browse", "bilibili:user:t_9fK2xQ"},
                    default_platform="bilibili",
                )
            )

        self.assertEqual(extract_platform("bilibili:feed:auto_browse"), "bilibili")
        self.assertEqual(extract_platform("bilibili:thread:t_9fK2xQ"), "bilibili")
        self.assertEqual(extract_raw_id("bilibili:feed:auto_browse"), "auto_browse")
        self.assertEqual(extract_raw_id("bilibili:thread:t_9fK2xQ"), "t_9fK2xQ")

        with self.assertRaises(ValueError):
            get_session_kind("")

    def test_invalid_feed_thread_keys_and_unknown_three_part_kinds_are_rejected(self) -> None:
        invalid_keys = (
            "",
            "has:colon",
            "has space",
            " leading_space",
            "trailing_space ",
            "dot.not.allowed",
            "slash/not/allowed",
            "中文标识",
            "a" * 65,
        )
        for bad_key in invalid_keys:
            with self.subTest(bad_key=bad_key):
                with self.assertRaises(ValueError):
                    make_thread_session_id("bilibili", bad_key)
                with self.assertRaises(ValueError):
                    make_feed_session_id("bilibili", bad_key)

        invalid_three_part_inputs = (
            "bilibili:thread:t_abc:extra",
            "bilibili:feed:auto:browse",
            "bilibili:thread:",
            "bilibili:feed:",
            "bilibili:thread:bad space",
            "bilibili:thread:bad.dot",
            "bilibili:thread:中文",
            f"bilibili:thread:{'x' * 65}",
            ":thread:t_abc",
            "bili bili:thread:t_abc",
            "bilibili:unknown_kind:12345",
        )
        for bad_sid in invalid_three_part_inputs:
            with self.subTest(bad_sid=bad_sid):
                with self.assertRaises(ValueError):
                    normalize_session_id(bad_sid)
                with self.assertRaises(ValueError):
                    make_session_id("bilibili", bad_sid)
                with self.assertRaises(ValueError):
                    get_session_kind(bad_sid)

        for fn in (normalize_session_id, is_private_session_id, get_session_kind):
            with self.assertRaises(TypeError):
                fn(True)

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
