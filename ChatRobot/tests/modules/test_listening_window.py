"""v0.5.1 分活跃度随机窗口监听、直呼 5 分钟常驻、夜间反思升格主模型与学习权重离线 Mock 单元测试。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import tests  # noqa: F401
from core.brain import BotBrain
from core.config import Settings
from core.identifiers import ExternalMessageId, ExternalMessageIdInput
from core.listening_window import (
    GroupListeningWindowManager,
    ListenMode,
)
from core.llm import ChatReplyResult
from core.protocol import AdapterCapabilities, IncomingMessage, PlatformAdapter
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    close_brain_databases,
    seal_fixture_instance,
)


class _FakeAdapter(PlatformAdapter):
    def __init__(
        self,
        *,
        platform_name: str = "qq",
        capabilities: AdapterCapabilities | None = None,
    ) -> None:
        self.platform_name = platform_name
        self.capabilities = capabilities or AdapterCapabilities(
            supports_proactive=True,
            proactive_window_hours=None,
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
        self.sent_texts.append((target_id, text, is_private))
        return str(3000 + len(self.sent_texts))

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Any = (),
    ) -> ExternalMessageId | None:
        return None


def _make_test_brain(tmp_root: Path, **cfg_overrides: Any) -> tuple[BotBrain, Settings]:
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
    cfg.allowed_groups = {"qq:group:100001"}
    cfg.allowed_private_users = {"qq:user:10001"}
    cfg.owner_users = {"qq:user:10001"}
    cfg.admin_users = {"qq:user:10001"}
    cfg.bot_name = "极其猫"
    cfg.bot_aliases = ["极其猫", "暮暮"]
    cfg.command_prefix = "暮暮"
    cfg.random_reply_probability = 0.0
    cfg.reply_delay_range = (0.0, 0.0)
    cfg.followup_delay_range = (0.0, 0.0)
    cfg.message_debounce_seconds = 0.01
    cfg.followup_debounce_seconds = 0.01
    cfg.auto_caption_images = True
    cfg.enable_windowed_listening = True
    for k, v in cfg_overrides.items():
        setattr(cfg, k, v)

    brain = BotBrain(cfg)
    return brain, cfg


def _cleanup_readonly_snapshots(tmp_root: Path) -> None:
    clear_readonly_tree(tmp_root)


class TestListeningWindowStateMachine(unittest.TestCase):
    """纯本地 GroupListeningWindowManager 概率、冷却、状态转换与热更新单测。"""

    def test_vitality_and_open_probability_formula(self) -> None:
        mgr = GroupListeningWindowManager(
            direct_window_seconds=300.0,
            random_window_range=(90.0, 180.0),
            roll_cooldown_seconds=90.0,
            max_duty_cycle=0.15,
            ring_buffer_size=15,
        )
        # 满血活跃 (100): v=1.0, D=0.15, C=90, W_avg=135 -> p ≈ 0.11765
        v_full = mgr.compute_vitality("活跃", energy=100.0, social_battery=100.0)
        p_full = mgr.compute_open_probability(v_full)
        self.assertAlmostEqual(v_full, 1.0, places=4)
        self.assertAlmostEqual(p_full, (0.15 * 90.0) / (0.85 * 135.0), places=4)

        # 摸鱼 (~50): v=0.375 -> p ≈ 0.0397
        v_slack = mgr.compute_vitality("摸鱼", energy=50.0, social_battery=80.0)
        p_slack = mgr.compute_open_probability(v_slack)
        self.assertAlmostEqual(v_slack, 30.0 / 80.0, places=4)
        self.assertLess(p_slack, p_full)
        self.assertGreater(p_slack, 0.03)

        # 犯困 (~30): v=0.125 -> p ≈ 0.0127
        v_sleepy = mgr.compute_vitality("犯困", energy=30.0, social_battery=70.0)
        p_sleepy = mgr.compute_open_probability(v_sleepy)
        self.assertLess(p_sleepy, p_slack)
        self.assertGreater(p_sleepy, 0.01)

        # 休眠 / 低水位 / 休整期: 恒为 0
        self.assertEqual(mgr.compute_vitality("休眠", energy=90.0, social_battery=90.0), 0.0)
        self.assertEqual(mgr.compute_vitality("活跃", energy=20.0, social_battery=90.0), 0.0)
        self.assertEqual(
            mgr.compute_vitality("活跃", energy=90.0, social_battery=90.0, in_rest=True), 0.0
        )
        self.assertEqual(mgr.compute_open_probability(0.0), 0.0)

    def test_roll_cooldown_blocks_spam_and_opens_random_window(self) -> None:
        rolls: list[float] = []

        def _fake_rand() -> float:
            rolls.append(1.0)
            # 第 1 次未命中，第 2 次命中
            return 0.99 if len(rolls) == 1 else 0.01

        mgr = GroupListeningWindowManager(
            direct_window_seconds=300.0,
            random_window_range=(90.0, 180.0),
            roll_cooldown_seconds=90.0,
            max_duty_cycle=0.15,
            rand_fn=_fake_rand,
            uniform_fn=lambda lo, hi: 120.0,
        )
        sid = "qq:group:100001"
        t0 = 1_700_000_000.0

        # 首次掷骰未命中
        ok, mode = mgr.evaluate_ambient(sid, "活跃", t0, energy=100.0, social_battery=100.0)
        self.assertFalse(ok)
        self.assertEqual(mode, ListenMode.DORMANT)
        self.assertEqual(len(rolls), 1)

        # 90 秒冷却期内连发 20 条刷屏消息，绝不再掷骰
        for i in range(1, 21):
            ok, mode = mgr.evaluate_ambient(
                sid, "活跃", t0 + i * 3.0, energy=100.0, social_battery=100.0
            )
            self.assertFalse(ok)
            self.assertEqual(mode, ListenMode.DORMANT)
        self.assertEqual(len(rolls), 1)

        # 超过 90 秒后再次掷骰命中 -> 进入 120s RANDOM_WINDOW
        ok, mode = mgr.evaluate_ambient(sid, "活跃", t0 + 91.0, energy=100.0, social_battery=100.0)
        self.assertTrue(ok)
        self.assertEqual(mode, ListenMode.RANDOM_WINDOW)
        self.assertEqual(len(rolls), 2)
        self.assertIn("随机窥屏", mgr.get_status_text(sid, t0 + 100.0))

        # 120s 到期后自动回落 DORMANT
        self.assertEqual(mgr.get_mode(sid, t0 + 212.0), ListenMode.DORMANT)
        self.assertEqual(mgr.get_status_text(sid, t0 + 212.0), "静默休眠")

    def test_active_direct_expiry_and_renewal(self) -> None:
        mgr = GroupListeningWindowManager(direct_window_seconds=300.0)
        sid = "qq:group:100001"
        t0 = 1_700_000_000.0

        mgr.activate_direct(sid, t0)
        self.assertEqual(mgr.get_mode(sid, t0 + 100.0), ListenMode.ACTIVE_DIRECT)
        self.assertIn("直呼常驻", mgr.get_status_text(sid, t0 + 100.0))

        # 第 250s 滑动续期 -> 新过期时间 t0 + 550
        self.assertTrue(mgr.renew_direct_if_active(sid, t0 + 250.0))
        self.assertEqual(mgr.get_mode(sid, t0 + 400.0), ListenMode.ACTIVE_DIRECT)

        # 满期自动回落 DORMANT
        self.assertEqual(mgr.get_mode(sid, t0 + 551.0), ListenMode.DORMANT)
        self.assertFalse(mgr.renew_direct_if_active(sid, t0 + 552.0))


class TestBrainWindowedListeningIntegration(unittest.TestCase):
    """BotBrain 上游门控、微缓存纯文本回填、开关回退、隔离与学习权重集成单测。"""

    def test_dormant_skips_storage_caption_actions_and_direct_backfills_text_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                brain, _cfg = _make_test_brain(tmp_root, listen_max_duty_cycle=0.0)
                adapter = _FakeAdapter()
                caption_calls: list[int] = []
                action_dispatch_calls: list[str] = []

                async def _spy_caption(
                    row_id: int, image_urls: list[str], session_id: str = ""
                ) -> None:
                    caption_calls.append(row_id)

                orig_dispatch = brain.actions.dispatch

                def _spy_dispatch(ctx: Any) -> bool:
                    action_dispatch_calls.append(ctx.text)
                    return orig_dispatch(ctx)

                async def _fake_chat_reply(**kwargs: Any) -> ChatReplyResult:
                    return ChatReplyResult(text="来啦喵~", thinking_level="low", latency_sec=0.1)

                setattr(brain, "_caption_message_background", _spy_caption)  # noqa: B010
                setattr(brain.actions, "dispatch", _spy_dispatch)  # noqa: B010
                setattr(brain.llm, "chat_reply_with_tools", _fake_chat_reply)  # noqa: B010

                async def _run() -> None:
                    try:
                        base_ts = int(datetime(2026, 12, 25, 14, 0).timestamp())
                        # DORMANT 态下发 3 条带图路过群消息：严禁写库、识图、动作派发与学习计数
                        for i in range(3):
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="qq",
                                    session_id="qq:group:100001",
                                    target_id="100001",
                                    user_id="qq:user:20001",
                                    self_id="qq:user:999999",
                                    message_id=5000 + i,
                                    nickname="群友甲",
                                    text=f"水群消息{i + 1}",
                                    display_content=f"水群消息{i + 1}",
                                    image_urls=[f"https://example.com/pic{i}.png"],
                                    is_private=False,
                                    created_at=base_ts + i * 5,
                                ),
                                adapter,
                            )

                        self.assertEqual(brain.memory.count_session_messages("qq:group:100001"), 0)
                        self.assertEqual(len(caption_calls), 0)
                        self.assertEqual(len(action_dispatch_calls), 0)
                        self.assertEqual(
                            brain.runtime_ctx.interest_pending_msgs.get("qq:group:100001", 0), 0
                        )
                        self.assertEqual(
                            brain.runtime_ctx.knowledge_pending_msgs.get("qq:group:100001", 0), 0
                        )

                        # 直呼穿透唤醒 -> 仅回填 3 条纯文本微缓存（保留原 created_at 顺序，不触发识图/学习计数）
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id="qq:group:100001",
                                target_id="100001",
                                user_id="qq:user:20001",
                                self_id="qq:user:999999",
                                message_id=5010,
                                nickname="群友甲",
                                text="暮暮 刚才我们在聊啥",
                                display_content="暮暮 刚才我们在聊啥",
                                is_private=False,
                                is_at_bot=True,
                                created_at=base_ts + 30,
                            ),
                            adapter,
                        )
                        await asyncio.sleep(0.08)

                        msgs = brain.memory.get_recent_messages("qq:group:100001", limit=10)
                        user_msgs = [m for m in msgs if m.role == "user"]
                        self.assertEqual(
                            [m.content for m in user_msgs],
                            ["水群消息1", "水群消息2", "水群消息3", "暮暮 刚才我们在聊啥"],
                        )
                        self.assertEqual(
                            [m.created_at for m in user_msgs[:3]],
                            [base_ts, base_ts + 5, base_ts + 10],
                        )
                        # 回填消息严禁附带图片或触发识图、学习计数（仅直呼那 1 条计入学习增量）
                        for backfilled in user_msgs[:3]:
                            self.assertEqual(backfilled.image_urls, [])
                        self.assertEqual(len(caption_calls), 0)
                        self.assertEqual(
                            brain.runtime_ctx.interest_pending_msgs.get("qq:group:100001", 0), 1
                        )
                        self.assertEqual(
                            brain.runtime_ctx.knowledge_pending_msgs.get("qq:group:100001", 0), 1
                        )
                        self.assertEqual(
                            brain.listening_window.get_mode("qq:group:100001"),
                            ListenMode.ACTIVE_DIRECT,
                        )
                    finally:
                        await brain.shutdown()

                asyncio.run(_run())
            finally:
                close_brain_databases(brain)
                _cleanup_readonly_snapshots(tmp_root)

    def test_slash_command_penetrates_dormant_and_detailed_status_shows_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                brain, _cfg = _make_test_brain(tmp_root, listen_max_duty_cycle=0.0)
                adapter = _FakeAdapter()

                async def _run() -> None:
                    try:
                        base_ts = int(datetime(2026, 12, 25, 14, 0).timestamp())
                        # DORMANT 态直接发斜杠指令 /状态 详细 -> 100% 穿透并激活 ACTIVE_DIRECT
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id="qq:group:100001",
                                target_id="100001",
                                user_id="qq:user:10001",
                                self_id="qq:user:999999",
                                message_id=6001,
                                nickname="主人",
                                text="暮暮 /状态 详细",
                                display_content="暮暮 /状态 详细",
                                is_private=False,
                                created_at=base_ts,
                            ),
                            adapter,
                        )
                        self.assertEqual(len(adapter.sent_texts), 1)
                        self.assertIn("本群监听状态：", adapter.sent_texts[0][1])
                        self.assertEqual(
                            brain.listening_window.get_mode("qq:group:100001"),
                            ListenMode.ACTIVE_DIRECT,
                        )
                    finally:
                        await brain.shutdown()

                asyncio.run(_run())
            finally:
                close_brain_databases(brain)
                _cleanup_readonly_snapshots(tmp_root)

    def test_disable_windowed_listening_falls_back_and_private_and_public_unaffected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                # 1) 关闭窗口开关时无损退回原常驻监听
                brain, cfg = _make_test_brain(
                    tmp_root,
                    enable_windowed_listening=False,
                    listen_max_duty_cycle=0.0,
                )
                qq_adapter = _FakeAdapter(platform_name="qq")
                bili_adapter = _FakeAdapter(
                    platform_name="bilibili",
                    capabilities=AdapterCapabilities(
                        supports_proactive=False,
                        proactive_window_hours=None,
                        supports_markdown=False,
                        is_public_channel=True,
                    ),
                )

                async def _fake_chat_reply(**kwargs: Any) -> ChatReplyResult:
                    return ChatReplyResult(text="收到喵", thinking_level="low", latency_sec=0.05)

                async def _run() -> None:
                    try:
                        base_ts = int(datetime(2026, 12, 25, 14, 0).timestamp())
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id="qq:group:100001",
                                target_id="100001",
                                user_id="qq:user:20001",
                                self_id="qq:user:999999",
                                message_id=7001,
                                nickname="群友甲",
                                text="普通路过消息",
                                display_content="普通路过消息",
                                is_private=False,
                                created_at=base_ts,
                            ),
                            qq_adapter,
                        )
                        self.assertEqual(brain.memory.count_session_messages("qq:group:100001"), 1)

                        # 2) 重新开启窗口门控并热同步参数，验证私聊与 B 站公开渠道不受群聊窗口影响
                        cfg.enable_windowed_listening = True
                        cfg.direct_listen_window_seconds = 420.0
                        cfg.listen_max_duty_cycle = 0.0
                        brain._sync_reloaded_config()
                        self.assertEqual(brain.listening_window.direct_window_seconds, 420.0)

                        # 私聊正常落库并回复
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id="qq:dm:10001",
                                target_id="10001",
                                user_id="qq:user:10001",
                                self_id="qq:user:999999",
                                message_id=7002,
                                nickname="主人",
                                text="私聊测试",
                                display_content="私聊测试",
                                is_private=True,
                                created_at=base_ts + 10,
                            ),
                            qq_adapter,
                        )
                        # B 站公开渠道 @ 正常落库并回复
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="bilibili",
                                session_id="bilibili:group:998877",
                                target_id="998877",
                                user_id="bilibili:user:555001",
                                self_id="bilibili:user:999000",
                                message_id=7003,
                                nickname="B站路人",
                                text="这个视频真不错",
                                display_content="这个视频真不错",
                                is_private=False,
                                is_at_bot=True,
                                created_at=base_ts + 20,
                            ),
                            bili_adapter,
                        )
                        await asyncio.sleep(0.08)

                        self.assertGreaterEqual(
                            brain.memory.count_session_messages("qq:dm:10001"), 1
                        )
                        self.assertGreaterEqual(
                            brain.memory.count_session_messages("bilibili:group:998877"), 1
                        )
                        self.assertTrue(any(t[0] == "10001" for t in qq_adapter.sent_texts))
                        self.assertTrue(any(t[0] == "998877" for t in bili_adapter.sent_texts))
                    finally:
                        await brain.shutdown()

                with patch.object(brain.llm, "chat_reply_with_tools", new=_fake_chat_reply):
                    asyncio.run(_run())
            finally:
                close_brain_databases(brain)
                _cleanup_readonly_snapshots(tmp_root)

    def test_reflection_model_diary_limit_qq_weight_and_watched_video_learning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                brain, cfg = _make_test_brain(
                    tmp_root,
                    gemini_model="gemini-helium",
                    gemini_bg_model="gemini-flash-lite",
                    gemini_reflection_model="",
                    qq_interest_weight=0.5,
                    enable_windowed_listening=False,
                    interest_evolution_interval_messages=2,
                    self_knowledge_interval_messages=999,
                )
                # reflection_model 留空时应回退主模型 GEMINI_MODEL，而非 GEMINI_BG_MODEL
                self.assertEqual(cfg.bg_model, "gemini-flash-lite")
                self.assertEqual(cfg.reflection_model, "gemini-helium")

                recorded_calls: list[tuple[str, str | None]] = []

                async def _fake_structured_json(
                    *,
                    prompt: str,
                    response_schema: dict[str, Any],
                    operation: str = "",
                    model_override: str | None = None,
                    **kwargs: Any,
                ) -> Any:
                    recorded_calls.append((operation, model_override))
                    if operation == "夜间反思与漂移检查":
                        if "drift_tag" in json.dumps(response_schema):
                            return {"has_drift": False, "drift_tag": "none", "drift_note": None}
                        # 返回 220 字日记与 50 字 tomorrow_hook，验证不再被旧 140/40 上限截断
                        long_diary = "今天和主公还有群友聊了好多有趣的事喵，" * 12  # 204 字
                        long_hook = (
                            "明天顺便去看看星际公民新补丁的实机演示和评测视频"  # 24+ 字，构造 48 字
                        )
                        long_hook = long_hook + "然后再决定要不要推荐给主公一起看呢"  # 40 字以上
                        return {
                            "owner_signal": None,
                            "tomorrow_mood_shift": 1,
                            "diary": long_diary,
                            "tomorrow_hook": long_hook,
                        }
                    if operation == "兴趣演化":
                        if "观看视频" in prompt:
                            return [
                                {
                                    "topic": "太空模拟飞行",
                                    "delta": 10,
                                    "origin_type": "independent_explore",
                                    "origin_note": "刷到的B站视频",
                                    "stance_note": "画面细节很戳人",
                                }
                            ]
                        return [
                            {
                                "topic": "水群话题",
                                "delta": 10,
                                "origin_type": "group_chat",
                                "origin_note": "QQ群聊",
                                "stance_note": "随便听听",
                            }
                        ]
                    if operation == "视频知识归档":
                        return {"action": "skip", "reason": "trivial_chat"}
                    return []

                async def _run() -> None:
                    try:
                        run_ts = int(datetime(2026, 12, 25, 4, 0).timestamp())
                        # 写入 2 条 QQ 群消息触发 QQ 兴趣演化（权重 0.5 -> +10 变为 +5 -> 初始分 55）
                        for i in range(2):
                            brain.memory.save_message(
                                session_id="qq:group:100001",
                                user_id="qq:user:20001",
                                nickname="群友甲",
                                role="user",
                                content=f"今天聊聊水群话题第{i + 1}条",
                                created_at=run_ts - 120 + i * 10,
                            )
                            brain._learning_scheduler.record_group_learning_activity(
                                "qq:group:100001", f"今天聊聊水群话题第{i + 1}条"
                            )

                        # 写入 1 条 watched_video 时间线 + media_cache（权重 1.0 -> +10 -> 初始分 60）
                        brain.memory.assets.save_media_cache(
                            "video:bili:BV1TESTVIDEO1",
                            {
                                "title": "Pyro 星系深空实机演示",
                                "author": "深空频道",
                                "summary": "详细展示了太空模拟飞行的轨道切入与空间站停靠细节。",
                                "hooks": ["轨道切入物理细节", "空间站夜景"],
                            },
                        )
                        brain.memory.timeline.add_event(
                            event_type="watched_video",
                            first_person_summary="刚看了一个《Pyro 星系深空实机演示》",
                            sanitized_source_platform="bilibili",
                            source_ref_id="video:bili:BV1TESTVIDEO1",
                            timestamp=run_ts - 60,
                        )

                        # 验证 watched_video 完整缓存键命中（含客观摘要与 hooks，不退回简短 fallback）
                        mat = brain._learning_scheduler.build_watched_video_learning_material(
                            "video:bili:BV1TESTVIDEO1",
                            "fallback",
                        )
                        self.assertIn("轨道切入物理细节", mat)
                        self.assertIn("空间站夜景", mat)

                        res1 = await brain.run_learning_tick(now_ts=run_ts)
                        self.assertTrue(res1["reflection_ran"])

                        # 验证夜间反思调用传入了主模型 gemini-helium
                        refl_models = [m for op, m in recorded_calls if op == "夜间反思与漂移检查"]
                        self.assertTrue(refl_models)
                        self.assertTrue(all(m == "gemini-helium" for m in refl_models))

                        # 验证日记长度超过旧 140 字上限且未截断
                        diaries = brain.memory.timeline.get_recent_events(
                            limit=5, event_types=("daily_diary",)
                        )
                        self.assertEqual(len(diaries), 1)
                        self.assertGreater(len(diaries[0].first_person_summary), 180)

                        # 验证 QQ 群聊兴趣降权 0.5（50 + 10*0.5 = 55），视频兴趣标准权重 1.0（50 + 10*1.0 = 60）
                        qq_it = brain.memory.interests.find_by_normalized_topic("水群话题")
                        vid_it = brain.memory.interests.find_by_normalized_topic("太空模拟飞行")
                        self.assertIsNotNone(qq_it)
                        self.assertIsNotNone(vid_it)
                        assert qq_it is not None and vid_it is not None
                        self.assertAlmostEqual(qq_it.score, 55.0, places=2)
                        self.assertAlmostEqual(vid_it.score, 60.0, places=2)

                        # 再次运行 run_learning_tick：同一视频按 source_ref_id 去重，绝不重复加分
                        res2 = await brain.run_learning_tick(now_ts=run_ts + 60)
                        self.assertEqual(res2["interests_updated"], 0)
                        vid_it_after = brain.memory.interests.find_by_normalized_topic(
                            "太空模拟飞行"
                        )
                        assert vid_it_after is not None
                        self.assertAlmostEqual(vid_it_after.score, 60.0, places=2)
                    finally:
                        await brain.shutdown()

                with patch.object(brain.llm, "generate_structured_json", new=_fake_structured_json):
                    asyncio.run(_run())
            finally:
                close_brain_databases(brain)
                _cleanup_readonly_snapshots(tmp_root)


if __name__ == "__main__":
    unittest.main()
