"""触发判断、冷却控制、动态插话热度、多气泡拆分、[PASS] 与 +1 复读单元测试。"""

from __future__ import annotations

import random
import unittest

import tests  # noqa: F401
from actions import RepeatDetector
from adapters.qq.adapter import _group_event_to_incoming
from core.pacing import (
    DynamicInterjectionTracker,
    GroupCooldown,
    clean_human_bubble_text,
    compute_bubble_typing_delay,
    extract_command_text,
    is_pass_reply,
    resolve_reply_length_profile,
    should_trigger_reply,
    split_human_bubbles,
)
from core.protocol import PublishGate, SessionScope
from integrations.onebot_v11.parser import parse_group_message_event


class TestTriggersAndBubbles(unittest.TestCase):
    def _sample_at_event(self):
        return _group_event_to_incoming(
            parse_group_message_event(
                {
                    "group_id": 100001,
                    "user_id": 20001,
                    "self_id": 99999,
                    "message_id": 601,
                    "sender": {"card": "卡丘大王", "nickname": "卡丘"},
                    "message": [
                        {"type": "at", "data": {"qq": "99999"}},
                        {"type": "text", "data": {"text": " 锐评一下"}},
                    ],
                }
            )
        )

    def test_cooldown_and_direct_trigger(self) -> None:
        parsed = self._sample_at_event()
        cd = GroupCooldown(
            normal_seconds=10.0,
            at_seconds=1.0,
            per_group_seconds={100001: 0.0, 100002: 30.0},
        )
        trigger, is_direct = should_trigger_reply(parsed, ["及其喵", "糖糖"], 0.0, cd)
        self.assertTrue(trigger)
        self.assertTrue(is_direct)
        self.assertEqual(parsed.session_id, "qq:group:100001")

        cd.mark_replied(100001)
        trigger_again, _ = should_trigger_reply(parsed, ["及其喵", "糖糖"], 0.0, cd)
        self.assertFalse(trigger_again)
        self.assertGreater(cd.remaining_seconds(100001, is_direct=True), 0.0)
        self.assertEqual(cd.remaining_seconds(100001, is_direct=False), 0.0)

        cd.mark_replied(100002)
        self.assertTrue(cd.can_reply(100001, is_direct=False))
        self.assertFalse(cd.can_reply(100002, is_direct=False))

    def test_reply_to_bot_is_direct_trigger(self) -> None:
        plain_msg = _group_event_to_incoming(
            parse_group_message_event(
                {
                    "post_type": "message",
                    "message_type": "group",
                    "group_id": 100001,
                    "user_id": 20002,
                    "self_id": 99999,
                    "message_id": 701,
                    "sender": {"nickname": "群友甲"},
                    "message": [{"type": "text", "data": {"text": "那然后呢"}}],
                }
            )
        )
        trig, direct = should_trigger_reply(
            parsed=plain_msg,
            bot_aliases=["及其喵"],
            random_probability=0.0,
            cooldown=GroupCooldown(normal_seconds=30.0, at_seconds=0.0),
            is_reply_to_bot=True,
        )
        self.assertTrue(trig)
        self.assertTrue(direct)

    def test_reply_length_profiles_and_command_extraction(self) -> None:
        self.assertEqual(
            resolve_reply_length_profile(verbosity="auto", text="哈哈哈哈", is_direct=False).mode,
            "ambient",
        )
        self.assertEqual(
            resolve_reply_length_profile(verbosity="auto", text="晚上吃啥", is_direct=True).mode,
            "short",
        )
        self.assertEqual(
            resolve_reply_length_profile(
                verbosity="auto", text="为什么这个副本老是翻车，怎么打？", is_direct=True
            ).mode,
            "casual",
        )
        self.assertEqual(
            resolve_reply_length_profile(
                verbosity="short", text="为什么这个副本老是翻车，怎么打？", is_direct=True
            ).mode,
            "short",
        )

        self.assertEqual(extract_command_text("暮暮/帮助", "暮暮"), "/帮助")
        self.assertEqual(extract_command_text("暮暮 /总结 今天", "暮暮"), "/总结 今天")
        self.assertIsNone(extract_command_text("暮暮 晚上吃啥", "暮暮"))
        self.assertIsNone(extract_command_text("/帮助", "暮暮", allow_bare=False))
        self.assertEqual(extract_command_text("/帮助", "暮暮", allow_bare=True), "/帮助")

    def test_dynamic_interjection_tracker(self) -> None:
        tracker = DynamicInterjectionTracker()
        p_idle, _, mode_idle = tracker.compute_effective_probability(
            group_id=100001, base_probability=0.10, is_owner=False
        )
        self.assertAlmostEqual(p_idle, 0.05)
        self.assertEqual(mode_idle, "平时降频")

        p_owner, _, mode_owner = tracker.compute_effective_probability(
            group_id=100001, base_probability=0.10, is_owner=True
        )
        self.assertAlmostEqual(p_owner, 0.25)
        self.assertEqual(mode_owner, "主人提频")

        tracker.record_bot_reply(100001, is_direct=False, active_window=90.0)
        self.assertTrue(tracker.is_in_active_window(100001, active_window=90.0))
        self.assertFalse(tracker.is_in_active_window(999999, active_window=90.0))

        p_streak, _, mode_streak = tracker.compute_effective_probability(
            group_id=100001, base_probability=0.10, is_owner=False, max_ambient_streak=2
        )
        self.assertAlmostEqual(p_streak, 0.20)
        self.assertEqual(mode_streak, "连聊提频")

        tracker.record_bot_reply(100001, is_direct=False, active_window=90.0)
        p_cool, _, mode_cool = tracker.compute_effective_probability(
            group_id=100001, base_probability=0.10, is_owner=False, max_ambient_streak=2
        )
        self.assertAlmostEqual(p_cool, 0.05)
        self.assertEqual(mode_cool, "连聊降温")

    def test_human_bubbles_pass_and_repeat_detector(self) -> None:
        self.assertEqual(clean_human_bubble_text("真的假的啊。"), "真的假的啊")
        self.assertEqual(clean_human_bubble_text("好耶……"), "好耶……")
        self.assertEqual(clean_human_bubble_text("为什么呀？"), "为什么呀？")
        self.assertEqual(
            split_human_bubbles("草 真的假的。\n刚上船就炸了啊。\n这也太倒霉了吧~", max_bubbles=3),
            ["草 真的假的", "刚上船就炸了啊", "这也太倒霉了吧~"],
        )
        self.assertEqual(
            len(split_human_bubbles("第一句。\n第二句。\n第三句。\n第四句。", max_bubbles=2)),
            2,
        )
        structured_guide = "1. 先去奥里森买配装。\n2. 再飞去微科拉货。"
        self.assertEqual(split_human_bubbles(structured_guide, max_bubbles=3), [structured_guide])

        self.assertTrue(is_pass_reply("[PASS]"))
        self.assertTrue(is_pass_reply(" 【pass】 "))
        self.assertTrue(is_pass_reply("PASS。"))
        self.assertFalse(is_pass_reply("这把可以直接 pass 掉啦"))

        rep = RepeatDetector()
        self.assertIsNone(
            rep.observe_and_should_repeat(group_id=100001, user_id=1, text="草", probability=1.0)
        )
        self.assertIsNone(
            rep.observe_and_should_repeat(group_id=100001, user_id=1, text="草", probability=1.0)
        )
        self.assertEqual(
            rep.observe_and_should_repeat(group_id=100001, user_id=2, text="草", probability=1.0),
            "草",
        )
        self.assertIsNone(
            rep.observe_and_should_repeat(group_id=100001, user_id=3, text="草", probability=1.0)
        )
        self.assertIsNone(
            rep.observe_and_should_repeat(
                group_id=100001, user_id=5, text="[图片/表情包]", probability=1.0
            )
        )

    def test_publish_gate_affect_disables_split_and_typing_delay_scale_clamping(self) -> None:
        gate = PublishGate()
        dm_scope = SessionScope(
            platform="qq",
            session_id="qq:dm:20001",
            target_id="20001",
            is_private=True,
            is_public_channel=False,
        )
        normal = gate.evaluate(
            dm_scope,
            has_reply_text=True,
            split_enabled=True,
            affect_disables_split=False,
        )
        self.assertTrue(normal.ok)
        assert normal.value is not None
        self.assertTrue(normal.value.allowed)
        self.assertTrue(normal.value.split_bubbles)

        angry_single = gate.evaluate(
            dm_scope,
            has_reply_text=True,
            split_enabled=True,
            affect_disables_split=True,
        )
        self.assertTrue(angry_single.ok)
        assert angry_single.value is not None
        self.assertTrue(angry_single.value.allowed)
        self.assertFalse(angry_single.value.split_bubbles)

        # delay_scale=1.0 与默认调用结果完全一致；越界参数钳制到 [0.75, 1.35]
        sample = "这条测试气泡用来验证打字停顿缩放"
        random.seed(12345)
        d_default = compute_bubble_typing_delay(sample)
        random.seed(12345)
        d_one = compute_bubble_typing_delay(sample, delay_scale=1.0)
        self.assertEqual(d_default, d_one)

        random.seed(12345)
        d_fast = compute_bubble_typing_delay(sample, delay_scale=0.85)
        random.seed(12345)
        d_slow = compute_bubble_typing_delay(sample, delay_scale=1.15)
        self.assertLess(d_fast, d_one)
        self.assertGreater(d_slow, d_one)

        random.seed(12345)
        d_min_exact = compute_bubble_typing_delay(sample, delay_scale=0.75)
        random.seed(12345)
        d_min_clamped = compute_bubble_typing_delay(sample, delay_scale=0.10)
        self.assertEqual(d_min_exact, d_min_clamped)

        random.seed(12345)
        d_max_exact = compute_bubble_typing_delay(sample, delay_scale=1.35)
        random.seed(12345)
        d_max_clamped = compute_bubble_typing_delay(sample, delay_scale=5.0)
        self.assertEqual(d_max_exact, d_max_clamped)

        # 非有限/布尔参数安全回退 1.0
        random.seed(12345)
        d_nan = compute_bubble_typing_delay(sample, delay_scale=float("nan"))
        self.assertEqual(d_nan, d_one)


if __name__ == "__main__":
    unittest.main()
