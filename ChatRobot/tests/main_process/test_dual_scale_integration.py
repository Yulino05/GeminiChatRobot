"""v0.6.3 双尺度状态内核与全局注意力跨模块真实 SQLite (v7) 串联集成测试（100% 离线）。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

from core.brain import BotBrain
from core.config import Settings
from core.identifiers import ExternalMessageId, ExternalMessageIdInput
from core.llm import ChatReplyResult
from core.memory.migrations import LATEST_SCHEMA_VERSION, get_schema_version
from core.persona import PROACTIVE_SCHEMA, REFLECTION_SCHEMA
from core.protocol import AdapterCapabilities, IncomingMessage, PlatformAdapter
from core.simulation import GlobalAttentionTracker
from skills.video_watcher.models import VideoReport
from skills.video_watcher.protocols import BrowseOutcome, BrowseStatus
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    close_brain_databases,
    seal_fixture_instance,
)


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = float(initial)

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> float:
        self.now += float(delta)
        return self.now


class _CaptureAdapter(PlatformAdapter):
    platform_name = "qq"

    def __init__(self) -> None:
        self.capabilities = AdapterCapabilities(
            supports_proactive=True,
            proactive_window_hours=24,
            supports_markdown=False,
            is_public_channel=False,
        )
        self.sent_texts: list[tuple[str, str, bool]] = []

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        del reply_message_id
        self.sent_texts.append((target_id, text, is_private))
        return str(len(self.sent_texts))


class TestDualScaleIntegration(unittest.TestCase):
    def _build_brain(self, tmp_root: Path) -> tuple[BotBrain, Settings]:
        instances_dir = tmp_root / "instances"
        env_path = tmp_root / ".env"
        env_path.write_text("", encoding="utf-8")
        seal_fixture_instance(instances_dir)

        cfg = Settings(
            env_path=env_path,
            runtime_dir=tmp_root / "runtime",
            logs_dir=tmp_root / "logs",
            instances_dir=instances_dir,
            personas_dir=FIXTURE_PERSONAS_DIR,
        )
        cfg.active_instance_id = FIXTURE_INSTANCE_ID
        cfg.state_kernel_mode = "dual_scale"
        cfg.allowed_groups = {"qq:group:100001", "qq:group:200002"}
        cfg.allowed_private_users = {"qq:user:10001"}
        cfg.owner_users = {"qq:user:10001"}
        cfg.admin_users = {"qq:user:10001"}
        cfg.bot_name = "极其猫"
        cfg.bot_aliases = ["极其猫", "暮暮"]
        cfg.command_prefix = "暮暮"
        cfg.random_reply_probability = 0.50
        cfg.enable_windowed_listening = False
        cfg.reply_delay_range = (0.0, 0.0)
        cfg.followup_delay_range = (0.0, 0.0)
        cfg.message_debounce_seconds = 0.01
        cfg.followup_debounce_seconds = 0.01
        cfg.group_cooldown_seconds = 0.0
        cfg.at_cooldown_seconds = 0.0
        cfg.enable_daily_reflection = True
        cfg.enable_weekly_drift_check = False
        cfg.enable_interest_evolution = False
        cfg.enable_self_knowledge_maintenance = False

        brain = BotBrain(cfg)
        return brain, cfg

    def test_cross_session_attention_modulation_legacy_switch_and_privacy(self) -> None:
        """串联验证：A 群热聊提高全局注意力 -> B 群非直呼降频增延且零泄露 -> 直呼/命令/主人私聊不阻断 -> legacy 跳过调制。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                brain, cfg = self._build_brain(tmp_root)
                self.assertGreaterEqual(LATEST_SCHEMA_VERSION, 7)
                self.assertEqual(get_schema_version(brain.memory.db.conn), LATEST_SCHEMA_VERSION)

                clock = _FakeClock(initial=500.0)
                brain.global_attention = GlobalAttentionTracker(clock=clock)
                adapter = _CaptureAdapter()
                brain.register_adapter(adapter)

                captured_prompts: list[dict[str, Any]] = []

                async def _fake_chat_reply(**kwargs: Any) -> ChatReplyResult:
                    captured_prompts.append(kwargs)
                    return ChatReplyResult(
                        text="收到啦喵~",
                        thinking_level="low",
                        latency_sec=0.02,
                    )

                setattr(brain.llm, "chat_reply_with_tools", _fake_chat_reply)  # noqa: B010

                now_ts = int(datetime(2026, 12, 26, 14, 0).timestamp())
                group_b_ambient = IncomingMessage(
                    platform="qq",
                    session_id="qq:group:200002",
                    target_id="200002",
                    user_id="qq:user:30003",
                    self_id="qq:user:999999",
                    message_id="b-amb-1",
                    nickname="路人乙",
                    text="今天天气真不错呀",
                    display_content="今天天气真不错呀",
                    is_private=False,
                    is_at_bot=False,
                    created_at=now_ts,
                )

                # 1. 空闲基线：无跨群抑制
                base_decision = brain._trigger_policy.decide_group_trigger(
                    msg=group_b_ambient,
                    adapter=adapter,
                    meme_hits=[],
                    meme_auto_trigger=False,
                    is_direct_signal=False,
                    is_reply_to_bot=False,
                    debounce_delay=1.0,
                )
                self.assertGreater(base_decision.eff_prob, 0.0)
                self.assertAlmostEqual(base_decision.debounce_delay, 1.0, places=6)

                async def _run_pipeline() -> None:
                    try:
                        # 2. A 群直呼触发真实 ReplyPipeline 派发回复 -> 上报 weight=0.30, hold=60s
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id="qq:group:100001",
                                target_id="100001",
                                user_id="qq:user:20001",
                                self_id="qq:user:999999",
                                message_id="a-1",
                                nickname="甲群友",
                                text="暮暮 帮我看下这个秘密计划甲群专属",
                                display_content="暮暮 帮我看下这个秘密计划甲群专属",
                                is_private=False,
                                is_at_bot=True,
                                created_at=now_ts,
                            ),
                            adapter,
                        )
                        await asyncio.sleep(0.06)
                        self.assertEqual(len(adapter.sent_texts), 1)

                        snap_after_group_a = brain.global_attention.get_snapshot()
                        self.assertEqual(snap_after_group_a.focused_scope_id, "qq:group:100001")
                        self.assertAlmostEqual(snap_after_group_a.attention_load, 0.30, places=6)

                        # 3. B 群非直呼评估：概率按 (1 - 0.55*load) 压低，防抖延迟按 (1 + 0.80*load) 拉长
                        expected_mod = brain.global_attention.compute_modulation("qq:group:200002")
                        self.assertTrue(expected_mod.is_focused_elsewhere)
                        mod_decision = brain._trigger_policy.decide_group_trigger(
                            msg=group_b_ambient,
                            adapter=adapter,
                            meme_hits=[],
                            meme_auto_trigger=False,
                            is_direct_signal=False,
                            is_reply_to_bot=False,
                            debounce_delay=1.0,
                        )
                        self.assertAlmostEqual(
                            mod_decision.eff_prob,
                            base_decision.eff_prob * expected_mod.prob_multiplier,
                            places=6,
                        )
                        self.assertAlmostEqual(
                            mod_decision.debounce_delay,
                            1.0 * expected_mod.delay_multiplier,
                            places=6,
                        )
                        self.assertLess(mod_decision.eff_prob, base_decision.eff_prob)
                        self.assertGreater(mod_decision.debounce_delay, 1.0)

                        # 4. STATE_KERNEL_MODE=legacy 时跳过全局注意力调制
                        cfg.state_kernel_mode = "legacy"
                        brain._sync_reloaded_config()
                        legacy_decision = brain._trigger_policy.decide_group_trigger(
                            msg=group_b_ambient,
                            adapter=adapter,
                            meme_hits=[],
                            meme_auto_trigger=False,
                            is_direct_signal=False,
                            is_reply_to_bot=False,
                            debounce_delay=1.0,
                        )
                        self.assertAlmostEqual(
                            legacy_decision.eff_prob, base_decision.eff_prob, places=6
                        )
                        self.assertAlmostEqual(legacy_decision.debounce_delay, 1.0, places=6)

                        # 切回 dual_scale
                        cfg.state_kernel_mode = "dual_scale"
                        brain._sync_reloaded_config()

                        # 5. B 群直呼绝不被阻断或拉长延迟，且 Prompt 零跨群泄露、固定前缀字节一致
                        direct_decision = brain._trigger_policy.decide_group_trigger(
                            msg=IncomingMessage(
                                platform="qq",
                                session_id="qq:group:200002",
                                target_id="200002",
                                user_id="qq:user:30003",
                                self_id="qq:user:999999",
                                message_id="b-dir-check",
                                nickname="路人乙",
                                text="暮暮 在不在",
                                display_content="暮暮 在不在",
                                is_private=False,
                                is_at_bot=True,
                                created_at=now_ts + 2,
                            ),
                            adapter=adapter,
                            meme_hits=[],
                            meme_auto_trigger=False,
                            is_direct_signal=True,
                            is_reply_to_bot=False,
                            debounce_delay=1.0,
                        )
                        self.assertTrue(direct_decision.should_queue)
                        self.assertTrue(direct_decision.is_direct)
                        self.assertAlmostEqual(direct_decision.debounce_delay, 1.0, places=6)

                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id="qq:group:200002",
                                target_id="200002",
                                user_id="qq:user:30003",
                                self_id="qq:user:999999",
                                message_id="b-dir-1",
                                nickname="路人乙",
                                text="暮暮 你好呀",
                                display_content="暮暮 你好呀",
                                is_private=False,
                                is_at_bot=True,
                                created_at=now_ts + 3,
                            ),
                            adapter,
                        )
                        await asyncio.sleep(0.06)
                        self.assertEqual(len(adapter.sent_texts), 2)
                        self.assertEqual(adapter.sent_texts[-1][0], "200002")

                        # 固定前缀字节级一致，且 B 群提示词不含 A 群 ID 或 A 群文本
                        self.assertEqual(
                            captured_prompts[0]["system_instruction_override"],
                            captured_prompts[1]["system_instruction_override"],
                        )
                        b_prompt_blob = repr(captured_prompts[1])
                        self.assertNotIn("100001", b_prompt_blob)
                        self.assertNotIn("秘密计划甲群专属", b_prompt_blob)

                        # 6. B 群斜杠指令与主人私聊均不被阻断，主人私聊上报 weight=0.35 + 回复派发 0.30
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id="qq:group:200002",
                                target_id="200002",
                                user_id="qq:user:10001",
                                self_id="qq:user:999999",
                                message_id="b-cmd-1",
                                nickname="主公",
                                text="暮暮 /状态",
                                display_content="暮暮 /状态",
                                is_private=False,
                                is_at_bot=False,
                                created_at=now_ts + 4,
                            ),
                            adapter,
                        )
                        self.assertEqual(len(adapter.sent_texts), 3)

                        brain.global_attention.reset()
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id="qq:dm:10001",
                                target_id="10001",
                                user_id="qq:user:10001",
                                self_id="qq:user:999999",
                                message_id="dm-1",
                                nickname="主公",
                                text="今晚一起看星星",
                                display_content="今晚一起看星星",
                                is_private=True,
                                is_at_bot=False,
                                created_at=now_ts + 5,
                            ),
                            adapter,
                        )
                        # 入站立即上报 0.35
                        dm_inbound_snap = brain.global_attention.get_snapshot()
                        self.assertEqual(dm_inbound_snap.focused_scope_id, "qq:dm:10001")
                        self.assertAlmostEqual(dm_inbound_snap.attention_load, 0.35, places=6)

                        await asyncio.sleep(0.06)
                        self.assertEqual(len(adapter.sent_texts), 4)
                        self.assertTrue(adapter.sent_texts[-1][2])
                        # 私聊回复派发再叠加 0.30 -> 0.65
                        dm_replied_snap = brain.global_attention.get_snapshot()
                        self.assertEqual(dm_replied_snap.focused_scope_id, "qq:dm:10001")
                        self.assertAlmostEqual(dm_replied_snap.attention_load, 0.65, places=6)

                        # 7. 自主刷 B 站上报 bilibili:feed:auto_browse (weight=0.25, hold=45s)
                        brain.global_attention.reset()
                        brain.memory.interests.upsert_interest(
                            topic="星际航行",
                            score=80.0,
                            origin_type="seed",
                            updated_at=now_ts + 6,
                        )

                        async def _fake_browse_once(topic: str, limit: int = 5) -> BrowseOutcome:
                            del limit
                            return BrowseOutcome(
                                status=BrowseStatus.SUCCESS,
                                report=VideoReport(
                                    source_id="BV1xx411c7mD",
                                    title=f"{topic}巡礼",
                                    author="测试UP",
                                    duration_sec=180,
                                    tier_used="subtitle",
                                    source_url="https://www.bilibili.com/video/BV1xx411c7mD",
                                    summary="一段离线测试视频摘要",
                                    hooks=("跃迁特效很酷",),
                                ),
                            )

                        setattr(brain.video_watcher, "browse_once", _fake_browse_once)  # noqa: B010
                        report = await brain.run_bili_auto_browse_tick(
                            now_ts=now_ts + 10,
                            local_hour=15,
                            force=True,
                        )
                        self.assertIsNotNone(report)
                        bili_snap = brain.global_attention.get_snapshot()
                        self.assertEqual(bili_snap.focused_scope_id, "bilibili:feed:auto_browse")
                        self.assertAlmostEqual(bili_snap.attention_load, 0.25, places=6)
                        self.assertAlmostEqual(
                            bili_snap.focus_until_mono, clock.now + 45.0, places=6
                        )
                    finally:
                        await brain.shutdown()

                asyncio.run(_run_pipeline())
            finally:
                close_brain_databases(brain)
                clear_readonly_tree(tmp_root)

    def test_nightly_reflection_shifts_slow_baseline_without_overwriting_fast_mood(self) -> None:
        """串联验证：夜间反思校准更新次日慢心境 M0，绝不覆盖前台实时快情绪与 updated_at。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                brain, _cfg = self._build_brain(tmp_root)
                adapter = _CaptureAdapter()
                sealed_sha = brain.sealed_snapshot.sha256

                interleaved_fg_ts = int(datetime(2026, 12, 28, 21, 5).timestamp())
                fg_snapshot_during_proactive: list[tuple[float, int]] = []

                async def _fake_structured_json(
                    *,
                    prompt: str,
                    response_schema: dict[str, Any],
                    operation: str = "",
                    **kwargs: Any,
                ) -> Any:
                    del prompt, operation, kwargs
                    if response_schema == REFLECTION_SCHEMA:
                        return {
                            "owner_signal": "",
                            "tomorrow_mood_shift": 2,
                            "diary": "今天群里聊得很开心，明天也元气满满。",
                            "tomorrow_hook": "继续看飞船涂装",
                        }
                    if response_schema == PROACTIVE_SCHEMA:
                        # 模拟后台主动分享等待 LLM 期间，前台并发到达一条夸奖消息改写实时快情绪
                        assert brain is not None
                        st_live = brain.state_engine.observe_signal(
                            brain._trigger_policy.build_physical_signal(
                                session_id="qq:dm:10001",
                                user_id="qq:user:10001",
                                text="暮暮太棒了！",
                                now_ts=interleaved_fg_ts,
                                adapter=adapter,
                                is_direct_call=True,
                            ),
                            engaged=True,
                        )
                        fg_snapshot_during_proactive.append((st_live.mood_fast, st_live.updated_at))
                        return {
                            "should_send": False,
                            "message": "",
                            "reason": "继续安静陪伴",
                        }
                    return {}

                setattr(brain.llm, "generate_structured_json", _fake_structured_json)  # noqa: B010

                async def _run() -> None:
                    try:
                        # 写入一条当日时间线事件以触发夜间反思
                        day1_ts = int(datetime(2026, 12, 27, 22, 0).timestamp())
                        brain.memory.timeline.add_event(
                            event_type="chat_highlight",
                            first_person_summary="群里大家一起分享了有趣的飞船截图",
                            sanitized_source_platform="qq",
                            timestamp=day1_ts,
                        )

                        # 前台在 03:05 收到主人夸奖互动，产生实时正快情绪与最新 updated_at
                        fg_ts = int(datetime(2026, 12, 28, 3, 5).timestamp())
                        brain.state_engine.observe_signal(
                            brain._trigger_policy.build_physical_signal(
                                session_id="qq:dm:10001",
                                user_id="qq:user:10001",
                                text="暮暮真棒！太厉害啦谢谢你！",
                                now_ts=fg_ts,
                                adapter=adapter,
                                is_direct_call=True,
                            ),
                            engaged=True,
                        )
                        before_refl = brain.state_engine.get_state()
                        self.assertGreater(before_refl.mood_fast, 0.0)
                        self.assertEqual(before_refl.updated_at, fg_ts)

                        # 03:10 后台运行夜间反思（tomorrow_mood_shift=+2 -> tomorrow_mood_bias=+10.0）
                        refl_ts = fg_ts + 300
                        refl = await brain.reflection_service.run_daily_reflection(
                            now_ts=refl_ts,
                            today_summaries=["群友一起讨论飞船涂装"],
                            trigger_hour=3,
                        )
                        self.assertIsNotNone(refl)

                        # 验证后台窄更新零覆盖：mood_fast / mood_slow / energy / updated_at 毫发无损
                        after_refl = brain.state_engine.get_state()
                        self.assertAlmostEqual(after_refl.tomorrow_mood_bias, 10.0, places=6)
                        self.assertAlmostEqual(
                            after_refl.mood_fast, before_refl.mood_fast, places=6
                        )
                        self.assertAlmostEqual(
                            after_refl.mood_slow, before_refl.mood_slow, places=6
                        )
                        self.assertAlmostEqual(after_refl.energy, before_refl.energy, places=6)
                        self.assertEqual(after_refl.updated_at, fg_ts)
                        self.assertEqual(after_refl.last_reflection_ts, refl_ts)

                        # 推进 18 小时自然演化：慢心境向新基线 M0 = clamp(baseline + 10.0, 0, 100) 收敛，快情绪衰减归零
                        target_m0 = max(
                            0.0,
                            min(100.0, brain.state_engine.knobs.mood_baseline + 10.0),
                        )
                        evolved = brain.state_engine.advance_time(
                            fg_ts + 18 * 3600,
                            local_hour=21,
                            update_last_active=False,
                        )
                        self.assertGreater(evolved.mood_slow, before_refl.mood_slow + 8.0)
                        self.assertAlmostEqual(evolved.mood_slow, target_m0, delta=1.0)
                        self.assertAlmostEqual(evolved.mood_fast, 0.0, delta=0.05)

                        # 后台 LifecycleScheduler 在 await LLM 期间与前台 observe_signal 交错：窄更新绝不回滚前台快情绪
                        await brain.lifecycle_scheduler.evaluate_and_maybe_send(
                            adapter=adapter,
                            target_session_id="qq:dm:10001",
                            last_chat_ts=fg_ts,
                            now_ts=fg_ts + 18 * 3600 + 60,
                            local_hour=21,
                        )
                        self.assertEqual(len(fg_snapshot_during_proactive), 1)
                        expected_fast, expected_updated = fg_snapshot_during_proactive[0]
                        post_proactive = brain.state_engine.get_state()
                        self.assertAlmostEqual(post_proactive.mood_fast, expected_fast, places=6)
                        self.assertEqual(post_proactive.updated_at, expected_updated)

                        # 只读预设快照指纹完好无损
                        self.assertEqual(
                            brain.instance_manager.verify_snapshot(FIXTURE_INSTANCE_ID).sha256,
                            sealed_sha,
                        )
                    finally:
                        await brain.shutdown()

                asyncio.run(_run())
            finally:
                close_brain_databases(brain)
                clear_readonly_tree(tmp_root)


if __name__ == "__main__":
    unittest.main()
