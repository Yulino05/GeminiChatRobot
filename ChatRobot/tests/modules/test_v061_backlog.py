"""v0.6.1 Phase 1 专项单测：B 站启动宽限期与主动求投喂（非饭点触发、单独优先评估、失败零脏写）。"""

from __future__ import annotations

import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import tests  # noqa: F401
from core.config import PROACTIVE_PROMPT_PATH, Settings
from core.identifiers import ExternalMessageId, ExternalMessageIdInput
from core.learning_scheduler import LearningScheduler
from core.memory import MemoryStore
from core.persona import LifecycleScheduler, StateEngine
from core.protocol import AdapterCapabilities, PlatformAdapter
from skills.video_watcher import BrowseOutcome, BrowseStatus, VideoReport
from tests.support import preview_fixture_persona


class _ProactiveAdapter(PlatformAdapter):
    platform_name = "qq"

    def __init__(self, capabilities: AdapterCapabilities | None = None) -> None:
        self.capabilities = capabilities or AdapterCapabilities(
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


class TestV061Phase1Backlog(unittest.IsolatedAsyncioTestCase):
    def test_startup_grace_config_defaults_clamping_and_hot_reload(self) -> None:
        env_example = (Path(__file__).resolve().parents[2] / ".env.example").read_text(
            encoding="utf-8"
        )
        self.assertIn("BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS=1800", env_example)

        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("", encoding="utf-8")
            cfg = Settings(env_path=env_path)
            self.assertEqual(cfg.bili_auto_browse_startup_grace_seconds, 1800)

            time.sleep(0.02)
            env_path.write_text("BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS=0\n", encoding="utf-8")
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.bili_auto_browse_startup_grace_seconds, 0)

            time.sleep(0.02)
            env_path.write_text("BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS=999999\n", encoding="utf-8")
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.bili_auto_browse_startup_grace_seconds, 86400)

            time.sleep(0.02)
            env_path.write_text("BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS=-50\n", encoding="utf-8")
            self.assertTrue(cfg.reload_if_changed())
            self.assertEqual(cfg.bili_auto_browse_startup_grace_seconds, 0)

    async def test_bili_auto_browse_startup_grace_blocks_early_and_allows_force(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memory.db")
            try:
                preset = preview_fixture_persona(Path(td) / "instances")
                engine = StateEngine(store.db, knobs=preset.knobs)
                store.interests.upsert_interest(
                    topic="独立游戏",
                    score=75.0,
                    origin_type="group_chat",
                )

                env_path = Path(td) / ".env"
                env_path.write_text(
                    "ENABLE_BILI_AUTO_BROWSE=true\n"
                    "BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS=1800\n"
                    "BILI_AUTO_BROWSE_INTERVAL_HOURS=3.0\n",
                    encoding="utf-8",
                )
                cfg = Settings(env_path=env_path)
                browse_calls: list[str] = []

                class _Watcher:
                    async def browse_once(self, topic: str, *, limit: int = 5) -> BrowseOutcome:
                        del limit
                        browse_calls.append(topic)
                        return BrowseOutcome(
                            status=BrowseStatus.SUCCESS,
                            report=VideoReport(
                                source_id=f"BV1GRACE{len(browse_calls):04d}",
                                title="测试独立游戏评测",
                                author="UP主",
                                duration_sec=300,
                                tier_used="tier1_subtitle",
                                source_url="https://www.bilibili.com/video/BV1GRACE0001",
                                summary="客观摘要",
                            ),
                        )

                fake_brain = SimpleNamespace(
                    cfg=cfg,
                    memory=store,
                    state_engine=engine,
                    _adapters={},
                    _bili_browse_failure_until_ts=0,
                    _last_bili_browse_ts=0,
                    _next_bili_browse_interval_sec=0.0,
                )
                boot_ts = 1_750_000_000
                scheduler = LearningScheduler(
                    cast(Any, fake_brain),
                    video_watcher_getter=lambda: _Watcher(),
                    sleep_hours_getter=lambda: preset.knobs.sleep_hours,
                    started_at_ts=boot_ts,
                )

                # 1) 启动后 60s（宽限期内）：非强制调用返回 None 且不调用 browse_once
                early = await scheduler.run_bili_auto_browse_tick(
                    now_ts=boot_ts + 60,
                    local_hour=14,
                )
                self.assertIsNone(early)
                self.assertEqual(browse_calls, [])

                # 2) 宽限期内 force=True（/b站刷一下）：不受宽限期影响
                forced = await scheduler.run_bili_auto_browse_tick(
                    now_ts=boot_ts + 120,
                    local_hour=14,
                    force=True,
                )
                self.assertIsNotNone(forced)
                self.assertEqual(len(browse_calls), 1)
                # 重置上次浏览时间，单独验证宽限期边界放行本身
                fake_brain._last_bili_browse_ts = 0
                fake_brain._next_bili_browse_interval_sec = 0.0

                # 3) 宽限期刚结束前 1 秒（+1799s）仍拦截，满 1800s 后正常浏览
                self.assertIsNone(
                    await scheduler.run_bili_auto_browse_tick(
                        now_ts=boot_ts + 1799,
                        local_hour=14,
                    )
                )
                self.assertEqual(len(browse_calls), 1)

                after_grace = await scheduler.run_bili_auto_browse_tick(
                    now_ts=boot_ts + 1800,
                    local_hour=14,
                )
                self.assertIsNotNone(after_grace)
                self.assertEqual(len(browse_calls), 2)
            finally:
                store.close()

    async def test_hunger_nudge_non_meal_trigger_gates_solo_priority_and_llm_failure_safety(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            preset = preview_fixture_persona(Path(td) / "instances")
            store = MemoryStore(Path(td) / "memory.db")
            try:
                engine = StateEngine(store.db, knobs=preset.knobs, enable_satiety=True)
                captured_prompts: list[str] = []
                should_fail_llm = False

                async def _llm_caller(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                    del schema
                    captured_prompts.append(prompt)
                    if should_fail_llm:
                        raise RuntimeError("503 synthetic proactive llm failure")
                    return {
                        "hook_quality": "strong",
                        "should_send": True,
                        "message": "下午突然有点饿了，你手边有零食吗？",
                        "material_id": None,
                        "timeline_note": "饿了找主人讨零食",
                    }

                scheduler = LifecycleScheduler(
                    state_engine=engine,
                    timeline=store.timeline,
                    preset=preset,
                    prompt_path=PROACTIVE_PROMPT_PATH,
                    llm_caller=_llm_caller,
                    error_cooldown_seconds=60,
                    enable_satiety=True,
                )
                adapter = _ProactiveAdapter()
                # 非饭点时间：下午 15:30（不在 11-14 与 17-20 饭点窗口内）
                non_meal_ts = int(datetime(2026, 12, 26, 15, 30, 0).timestamp())

                # 1) 休眠、静音、低精力、consecutive_ignored 退避期间：均不生成 hunger_nudge 且不发送
                st = engine.get_state()
                st.satiety = 10.0
                st.satiety_updated_at = non_meal_ts
                st.energy = 85.0
                st.social_battery = 85.0
                st.activity_mode = "活跃"
                engine.save_state(st)

                # 1a. 休眠时段（03:00）
                d_sleep = await scheduler.evaluate_and_maybe_send(
                    adapter=adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=non_meal_ts - 1800,
                    now_ts=non_meal_ts,
                    local_hour=3,
                )
                self.assertFalse(d_sleep.sent)
                self.assertEqual(d_sleep.blocked_reason, "sleep_hours_blocked")
                self.assertEqual(store.timeline.count_events(event_types=("hunger_nudge",)), 0)

                # 1b. 会话静音
                d_muted = await scheduler.evaluate_and_maybe_send(
                    adapter=adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=non_meal_ts - 1800,
                    now_ts=non_meal_ts,
                    local_hour=15,
                    is_muted=True,
                )
                self.assertFalse(d_muted.sent)
                self.assertEqual(d_muted.blocked_reason, "session_muted_blocked")
                self.assertEqual(store.timeline.count_events(event_types=("hunger_nudge",)), 0)

                # 1c. 低精力（犯困区间 25.0 <= 30.0）
                st = engine.get_state()
                st.energy = 25.0
                st.activity_mode = "犯困"
                engine.save_state(st)
                d_low_e = await scheduler.evaluate_and_maybe_send(
                    adapter=adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=non_meal_ts - 1800,
                    now_ts=non_meal_ts,
                    local_hour=15,
                )
                self.assertFalse(d_low_e.sent)
                self.assertEqual(d_low_e.blocked_reason, "low_energy_blocked")
                self.assertEqual(store.timeline.count_events(event_types=("hunger_nudge",)), 0)

                # 1d. consecutive_ignored 退避期
                st = engine.get_state()
                st.energy = 85.0
                st.consecutive_ignored = 3
                st.last_proactive_ts = non_meal_ts - 1800
                engine.save_state(st)
                d_backoff = await scheduler.evaluate_and_maybe_send(
                    adapter=adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=non_meal_ts - 1800,
                    now_ts=non_meal_ts,
                    local_hour=15,
                )
                self.assertFalse(d_backoff.sent)
                self.assertEqual(d_backoff.blocked_reason, "cooldown_or_backoff")
                self.assertEqual(store.timeline.count_events(event_types=("hunger_nudge",)), 0)
                self.assertEqual(adapter.sent_texts, [])

                # 2) 同时存在其他未分享素材（watched_video / chat_highlight）+ satiety < 25（非饭点）：
                #    生成 1 条 hunger_nudge，传给 LLM 的素材只有这一条；首次模拟 LLM 异常，验证 shared_at 保持 0
                video_id = store.timeline.add_event(
                    event_type="watched_video",
                    first_person_summary="刚看完一期机械键盘轴体横评视频",
                    sanitized_source_platform="bili",
                    source_ref_id="video:bili:BV1COMPETE01",
                    timestamp=non_meal_ts - 600,
                )
                store.timeline.add_event(
                    event_type="chat_highlight",
                    first_person_summary="群里大家在讨论周末露营",
                    sanitized_source_platform="qq",
                    timestamp=non_meal_ts - 300,
                )
                st = engine.get_state()
                st.satiety = 18.0
                st.satiety_updated_at = non_meal_ts
                st.consecutive_ignored = 0
                st.last_proactive_ts = 0
                engine.save_state(st)

                should_fail_llm = True
                d_err = await scheduler.evaluate_and_maybe_send(
                    adapter=adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=non_meal_ts - 1800,
                    now_ts=non_meal_ts,
                    local_hour=15,
                )
                self.assertFalse(d_err.sent)
                self.assertEqual(d_err.blocked_reason, "llm_error")
                self.assertEqual(len(captured_prompts), 1)
                self.assertIn("type=hunger_nudge]", captured_prompts[0])
                self.assertNotIn("机械键盘轴体横评视频", captured_prompts[0])
                self.assertNotIn("周末露营", captured_prompts[0])

                hunger_events = store.timeline.get_recent_events(
                    limit=5, event_types=("hunger_nudge",)
                )
                self.assertEqual(len(hunger_events), 1)
                self.assertEqual(hunger_events[0].shared_at, 0)
                self.assertEqual(adapter.sent_texts, [])

                # 3) 错误冷却过后恢复 LLM：复用同一条未分享 hunger_nudge 单独送审并成功发送，当天绝不生成第 2 条
                should_fail_llm = False
                retry_ts = non_meal_ts + 120
                d_ok = await scheduler.evaluate_and_maybe_send(
                    adapter=adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=non_meal_ts - 1800,
                    now_ts=retry_ts,
                    local_hour=15,
                )
                self.assertTrue(d_ok.sent)
                self.assertEqual(d_ok.material_id, str(hunger_events[0].id))
                self.assertEqual(len(captured_prompts), 2)
                self.assertIn("type=hunger_nudge]", captured_prompts[1])
                self.assertNotIn("机械键盘轴体横评视频", captured_prompts[1])
                self.assertEqual(store.timeline.count_events(event_types=("hunger_nudge",)), 1)
                self.assertEqual(len(adapter.sent_texts), 1)

                # watched_video 未被误标已分享；随后同日再次评估（清空冷却）不会生成第 2 条 hunger_nudge，
                # 而是正常轮到剩余的普通未分享素材
                unshared_videos = store.timeline.get_unshared_events(event_types=("watched_video",))
                self.assertEqual([ev.id for ev in unshared_videos], [video_id])

                st = engine.get_state()
                st.satiety = 5.0
                st.satiety_updated_at = retry_ts + 300
                st.consecutive_ignored = 0
                st.last_proactive_ts = 0
                engine.save_state(st)
                await scheduler.evaluate_and_maybe_send(
                    adapter=adapter,
                    target_session_id="qq:dm:10001",
                    last_chat_ts=non_meal_ts - 1800,
                    now_ts=retry_ts + 300,
                    local_hour=16,
                )
                self.assertEqual(store.timeline.count_events(event_types=("hunger_nudge",)), 1)
                self.assertNotIn("type=hunger_nudge]", captured_prompts[2])
                self.assertIn("机械键盘轴体横评视频", captured_prompts[2])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
