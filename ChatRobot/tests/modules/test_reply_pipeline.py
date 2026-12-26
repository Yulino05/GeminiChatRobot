"""V2 Harness 原生多轮轨迹折叠单元测试。"""

from __future__ import annotations

import unittest
from datetime import datetime

import tests  # noqa: F401
from core.memory import StoredMessage
from core.reply_context import build_native_multiturn_contents as extracted_native_builder
from core.reply_pipeline import (
    _strip_orphan_backticks,
    build_native_multiturn_contents,
)


def _message(
    row_id: int,
    role: str,
    content: str,
    created_at: int,
    user_id: str = "qq:user:2",
    image_caption: str = "",
) -> StoredMessage:
    return StoredMessage(
        id=row_id,
        session_id="qq:group:100001",
        message_id=str(row_id),
        user_id=user_id,
        nickname="暮暮" if role == "assistant" else f"群友{row_id}",
        role=role,
        content=content,
        image_urls=[],
        image_caption=image_caption,
        created_at=created_at,
    )


class TestNativeMultiturnContents(unittest.TestCase):
    def test_context_builder_is_reexported_from_pipeline(self) -> None:
        self.assertIs(build_native_multiturn_contents, extracted_native_builder)
        self.assertEqual(build_native_multiturn_contents.__module__, "core.reply_context")

    def test_folds_historical_image_captions_compactly(self) -> None:
        history = [
            _message(1, "user", "[图片/表情包]", 100, image_caption="猫猫举爪"),
            _message(2, "user", "[动画表情]", 101, image_caption="连续挥手帧"),
            _message(3, "user", "看图", 102, image_caption="屏幕上写着测试通过"),
        ]
        contents = build_native_multiturn_contents(
            history,
            {"created_at": 103, "user_id": "qq:user:2", "nickname": "群友", "content": "收到"},
            current_time_str="2026-12-26 18:00",
            owner_qq="",
        )
        folded = contents[0]["parts"][0]["text"]
        self.assertIn("[图片: 猫猫举爪]", folded)
        self.assertIn("[图片: 连续挥手帧]", folded)
        self.assertIn("看图 [图片: 屏幕上写着测试通过]", folded)
        self.assertNotIn("图片/表情包内容", folded)

    def test_orphan_backticks_are_removed_after_model_reply(self) -> None:
        self.assertEqual(_strip_orphan_backticks("主公好呀 ``"), "主公好呀")
        self.assertEqual(_strip_orphan_backticks("主公好呀\n``"), "主公好呀")
        self.assertEqual(_strip_orphan_backticks("使用 `代码`"), "使用 `代码`")

    def test_folds_users_merges_model_bubbles_and_filters_pass(self) -> None:
        history = [
            _message(1, "assistant", "孤立开头", 100),
            _message(2, "user", "第一句", 101, "qq:user:42"),
            _message(3, "user", "第二句", 102),
            _message(4, "assistant", "[PASS]", 103),
            _message(5, "assistant", "第一气泡", 104),
            _message(6, "assistant", "第二气泡", 105),
        ]
        contents = build_native_multiturn_contents(
            history,
            {"created_at": 106, "user_id": "qq:user:42", "nickname": "主公", "content": "当前问题"},
            current_time_str="2026-12-26 18:00",
            owner_qq="42",
        )

        self.assertEqual([item["role"] for item in contents], ["user", "model", "user"])
        self.assertNotIn("孤立开头", str(contents))
        self.assertNotIn("[PASS]", str(contents))
        self.assertIn("第一句", contents[0]["parts"][0]["text"])
        self.assertIn("第二句", contents[0]["parts"][0]["text"])
        self.assertIn("第一气泡\n第二气泡", contents[1]["parts"][0]["text"])
        self.assertIn("主公(主公)", contents[-1]["parts"][0]["text"])

    def test_dynamic_tail_and_inline_data_only_live_in_last_user(self) -> None:
        contents = build_native_multiturn_contents(
            [_message(1, "user", "旧消息", 100), _message(2, "assistant", "旧回复", 101)],
            {"created_at": 101, "user_id": "qq:user:2", "nickname": "甲", "content": "新消息"},
            current_time_str="2026-12-26 18:01",
            owner_qq="",
            meme_hints=["热梗提示"],
            somatic_cue="(此刻体感：有点困)",
            media_parts=[{"inlineData": {"mimeType": "image/png", "data": "abc"}}],
        )
        self.assertEqual(contents[0]["role"], "user")
        self.assertEqual(contents[-1]["role"], "user")
        self.assertNotIn("当前时间", contents[0]["parts"][0]["text"])
        tail = contents[-1]["parts"]
        self.assertIn("当前时间", tail[0]["text"])
        self.assertIn("热梗提示", tail[0]["text"])
        self.assertIn("有点困", tail[0]["text"])
        self.assertEqual(tail[-1]["inlineData"]["data"], "abc")

    def test_native_history_inserts_cross_day_separator(self) -> None:
        day_one = int(datetime(2026, 12, 26, 23, 58).timestamp())
        day_two = int(datetime(2026, 12, 27, 0, 2).timestamp())
        contents = build_native_multiturn_contents(
            [_message(1, "user", "昨晚消息", day_one)],
            {
                "created_at": day_two,
                "user_id": "qq:user:2",
                "nickname": "群友",
                "content": "今早消息",
            },
            current_time_str="2026-12-27 00:02",
            owner_qq="",
            slim=True,
        )
        folded = str(contents[-1]["parts"][0]["text"])
        self.assertIn("--- 12-27 ---", folded)
        self.assertIn("昨晚消息", folded)
        self.assertIn("今早消息", folded)
        self.assertNotIn("【当前触发消息】", folded)


if __name__ == "__main__":
    unittest.main()
