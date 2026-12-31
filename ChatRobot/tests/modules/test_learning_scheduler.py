"""LearningScheduler 调度门禁、启动宽限期与失败退避离线单元测试。"""

from __future__ import annotations

import unittest
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast

import tests  # noqa: F401
from core.config import DRIFT_CHECK_PROMPT_PATH, REFLECTION_PROMPT_PATH, Settings
from core.learning_scheduler import LearningScheduler
from core.memory.living_memory_store import CandidateSourceKind
from core.persona import REFLECTION_SCHEMA, ReflectionService
from skills.video_watcher import BrowseOutcome, BrowseStatus, VideoReport
from tests.support import make_test_env


class TestLearningScheduler(unittest.IsolatedAsyncioTestCase):
    async def test_bili_auto_browse_startup_grace_blocks_early_and_allows_force(self) -> None:
        with make_test_env() as env:
            env.store.interests.upsert_interest(
                topic="独立游戏",
                score=75.0,
                origin_type="group_chat",
            )

            env_path = env.root / ".env"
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
                memory=env.store,
                state_engine=env.engine,
                _adapters={},
                _bili_browse_failure_until_ts=0,
                _last_bili_browse_ts=0,
                _next_bili_browse_interval_sec=0.0,
            )
            boot_ts = 1_750_000_000
            scheduler = LearningScheduler(
                cast(Any, fake_brain),
                video_watcher_getter=lambda: _Watcher(),
                sleep_hours_getter=lambda: env.preset.knobs.sleep_hours,
                started_at_ts=boot_ts,
            )

            early = await scheduler.run_bili_auto_browse_tick(
                now_ts=boot_ts + 60,
                local_hour=14,
            )
            self.assertIsNone(early)
            self.assertEqual(browse_calls, [])

            forced = await scheduler.run_bili_auto_browse_tick(
                now_ts=boot_ts + 120,
                local_hour=14,
                force=True,
            )
            self.assertIsNotNone(forced)
            self.assertEqual(len(browse_calls), 1)
            fake_brain._last_bili_browse_ts = 0
            fake_brain._next_bili_browse_interval_sec = 0.0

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

    async def test_empty_browse_result_has_its_own_backoff(self) -> None:
        class _Interests:
            def list_interests(self, **_: object) -> list[object]:
                return [SimpleNamespace(topic="测试主题")]

        class _Memory:
            interests = _Interests()

        class _Cfg:
            enable_bili_auto_browse = True
            bili_auto_browse_interval_hours = 3.0

        class _Brain:
            _bili_browse_failure_until_ts = 0
            _last_bili_browse_ts = 0
            _next_bili_browse_interval_sec = 0.0
            cfg = _Cfg()
            memory = _Memory()

        class _Watcher:
            def __init__(self) -> None:
                self.calls = 0

            async def browse_once(self, topic: str, *, limit: int = 5) -> BrowseOutcome:
                del topic, limit
                self.calls += 1
                return BrowseOutcome(BrowseStatus.EMPTY)

        brain = _Brain()
        watcher = _Watcher()
        scheduler = LearningScheduler(cast(Any, brain), video_watcher_getter=lambda: watcher)
        self.assertIsNone(await scheduler.run_bili_auto_browse_tick(now_ts=100, force=True))
        self.assertIsNone(await scheduler.run_bili_auto_browse_tick(now_ts=101, force=True))
        self.assertEqual(watcher.calls, 1)
        self.assertIsNone(await scheduler.run_bili_auto_browse_tick(now_ts=1000, force=True))
        self.assertEqual(watcher.calls, 2)

    async def test_learning_tick_reflection_hook_writes_owner_dm_and_never_reads_dm(self) -> None:
        with make_test_env(seed=31) as env:
            env_path = env.root / ".env"
            env_path.write_text(
                "ENABLE_DAILY_REFLECTION=true\n"
                "ENABLE_WEEKLY_DRIFT_CHECK=false\n"
                "ENABLE_INTEREST_EVOLUTION=false\n"
                "ENABLE_SELF_KNOWLEDGE_MAINTENANCE=false\n"
                "REFLECTION_TRIGGER_HOUR=3\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path)
            cfg.owner_users = {"bilibili:user:88888", "qq:user:10001"}

            day1_ts = int(datetime(2026, 12, 26, 4, 0).timestamp())
            env.store.save_message(
                session_id="qq:dm:10001",
                message_id="dm-secret-1",
                user_id="qq:user:10001",
                nickname="主公",
                role="user",
                content="私聊绝密原话_NEVER_READ_BY_REFLECTION",
                created_at=day1_ts - 1800,
            )
            env.store.timeline.add_event(
                event_type="chat_highlight",
                first_person_summary="群里聊到了体检和机械键盘",
                sanitized_source_platform="qq",
                timestamp=day1_ts - 1200,
            )

            seen_prompts: list[str] = []
            queued_hooks = [
                "明天顺便提醒主人记得体检",
                "主人最近换了静音机械键盘",
            ]

            async def _mock_reflection_llm(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                self.assertEqual(schema, REFLECTION_SCHEMA)
                seen_prompts.append(prompt)
                return {
                    "owner_signal": None,
                    "tomorrow_mood_shift": 1,
                    "diary": "今天大家聊天氛围很轻松。",
                    "tomorrow_hook": queued_hooks.pop(0),
                }

            reflection_service = ReflectionService(
                state_engine=env.engine,
                timeline=env.store.timeline,
                interests=env.store.interests,
                preset=env.preset,
                reflection_prompt_path=REFLECTION_PROMPT_PATH,
                drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                llm_caller=_mock_reflection_llm,
            )
            fake_brain = SimpleNamespace(
                cfg=cfg,
                memory=env.store,
                state_engine=env.engine,
                reflection_service=reflection_service,
            )
            scheduler = LearningScheduler(
                cast(Any, fake_brain),
                sleep_hours_getter=lambda: env.preset.knobs.sleep_hours,
            )

            # Day 1: followup tomorrow_hook -> writes 1 owner-DM prospective note (TTL 3d)
            tick1 = await scheduler.run_learning_tick(now_ts=day1_ts)
            self.assertTrue(tick1["reflection_ran"])
            self.assertEqual(len(seen_prompts), 1)
            self.assertNotIn("私聊绝密原话_NEVER_READ_BY_REFLECTION", seen_prompts[0])

            notes = env.store.living.get_active_prospective_notes("qq:dm:10001", now_ts=day1_ts)
            self.assertEqual(len(notes), 1)
            self.assertEqual(notes[0].content, "明天顺便提醒主人记得体检")
            self.assertEqual(notes[0].expires_at, day1_ts + 3 * 86400)
            self.assertEqual(env.store.living.list_pending_candidates(limit=10), [])
            self.assertEqual(
                env.store.living.get_active_deep_memories("qq:dm:10001", now_ts=day1_ts),
                [],
            )
            bili_rows = env.store.db.conn.execute(
                "SELECT COUNT(*) FROM prospective_notes WHERE session_id LIKE 'bilibili:%'"
            ).fetchone()
            assert bili_rows is not None
            self.assertEqual(int(bili_rows[0]), 0)

            # Day 2: factual tomorrow_hook -> writes 1 summary candidate (<= 0.70, never auto-promoted)
            day2_ts = day1_ts + 86400
            env.store.timeline.add_event(
                event_type="chat_highlight",
                first_person_summary="今天又讨论了外设手感",
                sanitized_source_platform="qq",
                timestamp=day2_ts - 1200,
            )
            tick2 = await scheduler.run_learning_tick(now_ts=day2_ts)
            self.assertTrue(tick2["reflection_ran"])
            pending = env.store.living.list_pending_candidates(limit=10, now_ts=day2_ts)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0].session_id, "qq:dm:10001")
            self.assertEqual(pending[0].content, "主人最近换了静音机械键盘")
            self.assertLessEqual(pending[0].confidence, 0.70)
            meta = env.store.living.get_candidate_meta(pending[0].id)
            self.assertIs(meta.source_kind, CandidateSourceKind.SUMMARY)
            self.assertAlmostEqual(meta.confidence_cap, 0.70, places=4)
            self.assertEqual(
                env.store.living.get_active_deep_memories("qq:dm:10001", now_ts=day2_ts),
                [],
            )

    async def test_learning_tick_reflection_skips_living_writes_without_writable_owner_dm(
        self,
    ) -> None:
        for owners in (set(), {"bilibili:user:88888"}):
            with make_test_env(seed=32) as env:
                env_path = env.root / ".env"
                env_path.write_text(
                    "ENABLE_DAILY_REFLECTION=true\n"
                    "ENABLE_WEEKLY_DRIFT_CHECK=false\n"
                    "ENABLE_INTEREST_EVOLUTION=false\n"
                    "ENABLE_SELF_KNOWLEDGE_MAINTENANCE=false\n"
                    "REFLECTION_TRIGGER_HOUR=3\n",
                    encoding="utf-8",
                )
                cfg = Settings(env_path=env_path)
                cfg.owner_users = set(owners)

                ts = int(datetime(2026, 12, 27, 4, 0).timestamp())
                env.store.timeline.add_event(
                    event_type="chat_highlight",
                    first_person_summary="聊到了开源项目",
                    sanitized_source_platform="qq",
                    timestamp=ts - 600,
                )

                async def _ok_llm(_prompt: str, _schema: dict[str, Any]) -> dict[str, Any]:
                    return {
                        "owner_signal": None,
                        "tomorrow_mood_shift": 0,
                        "diary": "今天挺平稳的。",
                        "tomorrow_hook": "明天顺便问问开源项目进展",
                    }

                svc = ReflectionService(
                    state_engine=env.engine,
                    timeline=env.store.timeline,
                    interests=env.store.interests,
                    preset=env.preset,
                    reflection_prompt_path=REFLECTION_PROMPT_PATH,
                    drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                    llm_caller=_ok_llm,
                )
                fake_brain = SimpleNamespace(
                    cfg=cfg,
                    memory=env.store,
                    state_engine=env.engine,
                    reflection_service=svc,
                )
                scheduler = LearningScheduler(
                    cast(Any, fake_brain),
                    sleep_hours_getter=lambda: env.preset.knobs.sleep_hours,
                )
                res = await scheduler.run_learning_tick(now_ts=ts)
                self.assertTrue(res["reflection_ran"])
                note_cnt = env.store.db.conn.execute(
                    "SELECT COUNT(*) FROM prospective_notes"
                ).fetchone()
                cand_cnt = env.store.db.conn.execute(
                    "SELECT COUNT(*) FROM memory_candidates"
                ).fetchone()
                assert note_cnt is not None and cand_cnt is not None
                self.assertEqual(int(note_cnt[0]), 0)
                self.assertEqual(int(cand_cnt[0]), 0)


if __name__ == "__main__":
    unittest.main()
