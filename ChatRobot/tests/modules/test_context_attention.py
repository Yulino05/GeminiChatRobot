"""应用层五维上下文注意力机制与关键词/话题软唤醒单元测试。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

import tests  # noqa: F401
from core.context_attention import (
    AttentionKeywordManager,
    ContextAttentionEngine,
    compute_context_budget,
)
from core.memory import StoredMessage


class TestContextAttention(unittest.TestCase):
    def test_chronological_mode_preserves_order_and_marks_self(self) -> None:
        now = int(time.time())
        sid = "qq:group:1"
        messages = [
            StoredMessage(1, sid, "1", "qq:user:1", "甲", "user", "前因", [], "", now - 20),
            StoredMessage(2, sid, "2", "qq:user:0", "暮暮", "assistant", "接住", [], "", now - 10),
            StoredMessage(3, sid, "3", "qq:user:2", "乙", "user", "后果", [], "", now),
        ]
        engine = ContextAttentionEngine()
        result = engine.select(candidates=messages, current_user_ids={"qq:user:2"}, context_mode="chronological")
        rendered = engine.format_for_prompt(result, chronological=True)
        self.assertLess(rendered.index("前因"), rendered.index("接住"))
        self.assertIn("暮暮(你自己)", rendered)

    def test_chronological_mode_filters_stale_media(self) -> None:
        now = int(time.time())
        sid = "qq:group:1"
        messages = [
            StoredMessage(1, sid, "1", "qq:user:1", "甲", "user", "[图片/表情包]", [], "", now - 6 * 3600),
            StoredMessage(2, sid, "2", "qq:user:1", "甲", "user", "新消息", [], "", now),
        ]
        result = ContextAttentionEngine().select(
            candidates=messages, current_user_ids={"qq:user:1"}, context_mode="chronological", stale_media_hours=4
        )
        self.assertEqual([m.id for m in result.selected_messages], [2])

    def test_context_budget_and_layered_selection(self) -> None:
        now_ts = int(time.time())
        sid = "qq:group:100001"
        mock_history = [
            StoredMessage(1, sid, "101", "qq:user:30001", "路人甲", "user", "今天中午吃了盖浇饭", [], "", now_ts - 10800),
            StoredMessage(2, sid, "102", "qq:user:30002", "啧喵", "user", "暮暮以后请叫我狐桃哦", [], "", now_ts - 1500),
            StoredMessage(3, sid, "103", "qq:user:30003", "路人乙", "user", "哈哈", [], "", now_ts - 600),
            StoredMessage(4, sid, "104", "qq:user:30004", "路人丙", "user", "草", [], "", now_ts - 580),
            StoredMessage(5, sid, "105", "qq:user:30003", "路人乙", "user", "666", [], "", now_ts - 560),
            StoredMessage(6, sid, "106", "qq:user:30004", "路人丙", "user", "今晚谁打副本记得喊我一声", [], "", now_ts - 120),
            StoredMessage(7, sid, "107", "qq:user:99999", "极其猫", "assistant", "好哒狐桃，等下一起去派罗拉货喵", [], "", now_ts - 60),
            StoredMessage(8, sid, "108", "qq:user:30002", "啧喵", "user", "那我先开秃鹫号去接你", [], "", now_ts - 30),
        ]

        amb_f, amb_b = compute_context_budget(
            max_context_limit=25, is_direct=False, is_private=False, current_text="哈哈"
        )
        dir_f, dir_b = compute_context_budget(
            max_context_limit=25,
            is_direct=True,
            is_private=False,
            current_text="暮暮还记得刚刚说的派罗拉货计划吗？",
            has_quote=True,
        )
        self.assertLess(amb_f + amb_b, dir_f + dir_b)

        attn = ContextAttentionEngine()
        res = attn.select(
            candidates=mock_history,
            current_user_ids={"qq:user:30002"},
            quoted_message_ids={107},
            owner_user_ids={"qq:user:10000001"},
            current_text="狐桃准备起飞啦，秃鹫号在哪停着？",
            is_direct=True,
            is_private=False,
            max_context_limit=8,
            now_ts=now_ts,
        )
        focus_ids = {m.id for m in res.focus_messages}
        selected_ids = {m.id for m in res.selected_messages}
        self.assertIn(7, focus_ids)
        self.assertIn(8, focus_ids)
        self.assertIn(2, focus_ids)
        self.assertNotIn(1, selected_ids)
        self.assertGreaterEqual(res.dropped_count, 1)
        formatted = attn.format_for_prompt(res, is_private=False)
        self.assertIn("【核心焦点上下文", formatted)
        self.assertIn("ID:qq:user:30002", formatted)

    def test_attention_keyword_activation_modes(self) -> None:
        attn = ContextAttentionEngine()
        with tempfile.TemporaryDirectory() as kw_tmp:
            ak_file = Path(kw_tmp) / "attention_keywords.txt"
            ak_file.write_text("星际公民,SC,30k,派罗,秃鹫 | 0.42\nAI,烤鱼 | 0.30\n", encoding="utf-8")
            ak_mgr = AttentionKeywordManager(ak_file)
            rules = ak_mgr.load_rules()
            self.assertEqual(ak_mgr.count_keywords(), 7)

            r_noise = attn.evaluate_activation(
                text="哈哈",
                has_images=False,
                base_probability=0.10,
                dynamic_probability=0.05,
                dynamic_cooldown_scale=1.0,
                dynamic_mode="平时降频",
                is_owner=False,
                in_active_window=False,
                ambient_streak=0,
                max_ambient_streak=4,
                keyword_rules=rules,
            )
            self.assertLessEqual(r_noise.effective_probability, 0.01)
            self.assertFalse(r_noise.direct_wake)

            r_mail = attn.evaluate_activation(
                text="check my mail script",
                has_images=False,
                base_probability=0.10,
                dynamic_probability=0.05,
                dynamic_cooldown_scale=1.0,
                dynamic_mode="平时降频",
                is_owner=False,
                in_active_window=False,
                ambient_streak=0,
                max_ambient_streak=4,
                keyword_rules=rules,
            )
            self.assertEqual(r_mail.matched_keywords, [])

            r_sc = attn.evaluate_activation(
                text="星际公民 30k 以后秃鹫号怎么找回？",
                has_images=False,
                base_probability=0.10,
                dynamic_probability=0.05,
                dynamic_cooldown_scale=1.0,
                dynamic_mode="平时降频",
                is_owner=False,
                in_active_window=False,
                ambient_streak=0,
                max_ambient_streak=4,
                keyword_rules=rules,
            )
            self.assertTrue(r_sc.direct_wake)
            self.assertGreaterEqual(r_sc.effective_probability, 0.65)

            r_cont = attn.evaluate_activation(
                text="派罗那边海盗多不多？",
                has_images=False,
                base_probability=0.10,
                dynamic_probability=0.20,
                dynamic_cooldown_scale=0.4,
                dynamic_mode="连聊提频",
                is_owner=False,
                in_active_window=True,
                ambient_streak=1,
                max_ambient_streak=4,
                keyword_rules=rules,
                recent_bot_texts=["那我们去派罗拉货喵"],
            )
            self.assertTrue(r_cont.direct_wake)
            self.assertIn("延续话头", r_cont.reasons)

            r_same_user = attn.evaluate_activation(
                text="那加上半个奢华罐头",
                has_images=False,
                base_probability=0.10,
                dynamic_probability=0.20,
                dynamic_cooldown_scale=0.4,
                dynamic_mode="连聊提频",
                is_owner=False,
                in_active_window=True,
                ambient_streak=0,
                max_ambient_streak=4,
                keyword_rules=rules,
                recent_bot_texts=["才1.1条就想拐走本喵呀？\n哼，至少得加个豪华罐头才考虑喵~"],
                is_replied_user=True,
                seconds_since_bot_reply=18.0,
            )
            self.assertTrue(r_same_user.direct_wake)
            self.assertGreaterEqual(r_same_user.effective_probability, 0.90)
            self.assertIn("同人追问", r_same_user.reasons)

            r_cool = attn.evaluate_activation(
                text="星际公民 30k 以后秃鹫号怎么找回？",
                has_images=False,
                base_probability=0.10,
                dynamic_probability=0.05,
                dynamic_cooldown_scale=1.0,
                dynamic_mode="连聊降温",
                is_owner=False,
                in_active_window=True,
                ambient_streak=4,
                max_ambient_streak=4,
                keyword_rules=rules,
            )
            self.assertFalse(r_cool.direct_wake)
            self.assertLess(r_cool.effective_probability, 0.25)

            r_off = attn.evaluate_activation(
                text="星际公民 30k",
                has_images=False,
                base_probability=0.0,
                dynamic_probability=0.0,
                dynamic_cooldown_scale=1.0,
                dynamic_mode="关闭",
                is_owner=True,
                in_active_window=True,
                ambient_streak=0,
                max_ambient_streak=4,
                keyword_rules=rules,
            )
            self.assertEqual(r_off.effective_probability, 0.0)


if __name__ == "__main__":
    unittest.main()
