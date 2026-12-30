"""OneBot v11 消息解析（Array + CQ 码，保留 D-12）与跨平台命名空间 ID 映射单元测试。"""

from __future__ import annotations

import ast
import inspect
import unittest
from pathlib import Path

import tests  # noqa: F401
from adapters.qq.adapter import _group_event_to_incoming, _private_event_to_incoming
from integrations.onebot_v11.parser import (
    parse_group_message_event,
    parse_private_message_event,
    parse_segments,
)


class TestNapCatParser(unittest.TestCase):
    def test_parse_group_array_segments(self) -> None:
        array_event = {
            "group_id": 100001,
            "user_id": 20001,
            "self_id": 99999,
            "message_id": 601,
            "sender": {"card": "卡丘大王", "nickname": "卡丘"},
            "message": [
                {"type": "reply", "data": {"id": "501"}},
                {"type": "at", "data": {"qq": "99999"}},
                {"type": "text", "data": {"text": " 锐评一下这张图"}},
                {
                    "type": "image",
                    "data": {"url": "https://example.com/a.png", "summary": "[动画表情]"},
                },
                {
                    "type": "mface",
                    "data": {"url": "https://example.com/b.gif", "summary": "[猫猫震惊]"},
                },
            ],
        }
        parsed = parse_group_message_event(array_event)
        self.assertTrue(parsed.is_at_bot)
        self.assertEqual(parsed.reply_message_id, "501")
        self.assertEqual(parsed.nickname, "卡丘大王")
        self.assertEqual(parsed.text, "锐评一下这张图")
        self.assertEqual(len(parsed.image_urls), 2)

        incoming = _group_event_to_incoming(parsed)
        self.assertEqual(incoming.session_id, "qq:group:100001")
        self.assertEqual(incoming.user_id, "qq:user:20001")
        self.assertEqual(incoming.self_id, "qq:user:99999")

    def test_parse_group_cq_code(self) -> None:
        cq_event = {
            "group_id": 100001,
            "user_id": 20002,
            "self_id": 99999,
            "message_id": 602,
            "sender": {"nickname": "小sc"},
            "message": "[CQ:at,qq=99999] 糖糖在吗 [CQ:image,url=https://example.com/c.jpg]",
        }
        parsed_cq = parse_group_message_event(cq_event)
        self.assertTrue(parsed_cq.is_at_bot)
        self.assertEqual(parsed_cq.image_urls, ("https://example.com/c.jpg",))

    def test_parse_private_message(self) -> None:
        private_event = {
            "user_id": 10000001,
            "self_id": 99999,
            "message_id": 701,
            "sender": {"remark": "主人", "nickname": "测试号"},
            "message": [{"type": "text", "data": {"text": "私聊测试一下"}}],
        }
        parsed_priv = parse_private_message_event(private_event)
        self.assertEqual(parsed_priv.nickname, "主人")
        self.assertEqual(parsed_priv.text, "私聊测试一下")
        incoming = _private_event_to_incoming(parsed_priv)
        self.assertEqual(incoming.session_id, "qq:dm:10000001")
        self.assertEqual(incoming.user_id, "qq:user:10000001")

    def test_array_and_cq_parser_returns_platform_only_string_ids(self) -> None:
        parsed = parse_group_message_event(
            {
                "group_id": 1,
                "user_id": 2,
                "self_id": 3,
                "message_id": 4,
                "sender": {"card": "群名片", "nickname": "昵称"},
                "message": [
                    {"type": "reply", "data": {"id": 5}},
                    {"type": "at", "data": {"qq": "3"}},
                    {"type": "text", "data": {"text": " hello "}},
                ],
            }
        )
        self.assertEqual((parsed.message_id, parsed.reply_message_id), ("4", "5"))
        self.assertTrue(parsed.is_at_bot)
        self.assertEqual(parsed.nickname, "群名片")
        cq = parse_segments(
            "[CQ:reply,id=8][CQ:image,url=https://example.test/a.png] hi", self_id=3
        )
        self.assertEqual(cq[5], "8")
        self.assertEqual(cq[2], ["https://example.test/a.png"])

    def test_private_sender_remark_is_preserved(self) -> None:
        parsed = parse_private_message_event(
            {
                "user_id": 2,
                "self_id": 3,
                "message_id": 4,
                "sender": {"remark": "备注", "nickname": "昵称"},
                "message": [{"type": "text", "data": {"text": "hi"}}],
            }
        )
        self.assertEqual(parsed.nickname, "备注")

    def test_parser_module_has_no_core_import(self) -> None:
        module_path = Path(inspect.getfile(parse_segments))
        tree = ast.parse(module_path.read_text(encoding="utf-8"))
        imported = {
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        imported.update(
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
            for alias in node.names
        )
        self.assertNotIn("core", imported)


if __name__ == "__main__":
    unittest.main()
