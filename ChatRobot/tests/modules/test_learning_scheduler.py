"""LearningScheduler 调度门禁、启动宽限期与失败退避离线单元测试。"""

from __future__ import annotations

import io
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from PIL import Image

import tests  # noqa: F401
from core.config import DRIFT_CHECK_PROMPT_PATH, REFLECTION_PROMPT_PATH, Settings
from core.content_assets import StickerManager, StickerOcrCache
from core.learning_scheduler import LearningScheduler
from core.memory.living_memory_store import CandidateSourceKind
from core.perception import OcrLine, OcrResult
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

    async def test_local_perception_maintenance_tick_idle_unload_and_incremental_sticker_ocr(
        self,
    ) -> None:
        with make_test_env(seed=33) as env:
            stickers_dir = env.root / "stickers"
            bucket_dir = stickers_dir / "开心"
            bucket_dir.mkdir(parents=True, exist_ok=True)
            cache_path = env.root / "runtime" / "cache" / "sticker_ocr_index.json"
            ocr_cache = StickerOcrCache(cache_path)

            # Create 12 tiny valid PNG stickers (distinct content so distinct sha256)
            sticker_paths: list[Path] = []
            original_meta: dict[str, tuple[bytes, int]] = {}
            for idx in range(12):
                img = Image.new("RGB", (16, 16), color=(idx * 15 % 255, 80, 160))
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                raw_bytes = buf.getvalue()
                path = bucket_dir / f"{idx:02d}_表情.png"
                path.write_bytes(raw_bytes)
                sticker_paths.append(path)
                original_meta[path.name] = (raw_bytes, path.stat().st_mtime_ns)

            unload_calls: list[float | None] = []
            recognize_calls: int = 0

            class _FakeLocalPerception:
                ocr_enabled = True
                ocr = SimpleNamespace(model_version="rapidocr-ppocrv4-test")

                def unload_if_idle(self, now_mono: float | None = None) -> tuple[str, ...]:
                    unload_calls.append(now_mono)
                    return ("embedding",) if now_mono and now_mono >= 1000.0 else ()

                async def recognize_image(self, image_bytes: bytes) -> OcrResult:
                    nonlocal recognize_calls
                    recognize_calls += 1
                    text = f"表情配文{recognize_calls}"
                    return OcrResult(
                        lines=(OcrLine(text=text, confidence=0.92),),
                        full_text=text,
                        avg_confidence=0.92,
                        text_area_ratio=0.18,
                        char_count=len(text),
                    )

            fake_brain = SimpleNamespace(
                cfg=SimpleNamespace(stickers_dir=stickers_dir),
                stickers=StickerManager(stickers_dir),
                sticker_ocr_cache=ocr_cache,
                local_perception=_FakeLocalPerception(),
            )
            scheduler = LearningScheduler(cast(Any, fake_brain))

            # Tick 1: budget capped at 10 stickers + idle unload triggered
            res1 = await scheduler.run_local_perception_maintenance_tick(
                now_mono=1200.0,
                max_stickers=10,
            )
            self.assertEqual(unload_calls, [1200.0])
            self.assertEqual(res1["unloaded_plugins"], ("embedding",))
            self.assertEqual(res1["stickers_scanned"], 10)
            self.assertEqual(res1["stickers_updated"], 10)
            self.assertEqual(res1["stickers_pruned"], 0)
            self.assertEqual(len(ocr_cache.get_all_texts()), 10)

            # Tick 2: picks up remaining 2 stickers
            res2 = await scheduler.run_local_perception_maintenance_tick(
                now_mono=500.0,
                max_stickers=10,
            )
            self.assertEqual(res2["unloaded_plugins"], ())
            self.assertEqual(res2["stickers_scanned"], 2)
            self.assertEqual(res2["stickers_updated"], 2)
            self.assertEqual(len(ocr_cache.get_all_texts()), 12)

            # Tick 3: all up-to-date -> 0 scanned
            res3 = await scheduler.run_local_perception_maintenance_tick(max_stickers=10)
            self.assertEqual(res3["stickers_scanned"], 0)
            self.assertEqual(res3["stickers_updated"], 0)
            self.assertEqual(recognize_calls, 12)

            # Verify original sticker images were never modified (bytes & mtime preserved)
            for path in sticker_paths:
                orig_bytes, orig_mtime = original_meta[path.name]
                self.assertEqual(path.read_bytes(), orig_bytes)
                self.assertEqual(path.stat().st_mtime_ns, orig_mtime)

            # Delete 1 sticker -> pruned on next tick
            sticker_paths[-1].unlink()
            res4 = await scheduler.run_local_perception_maintenance_tick(max_stickers=10)
            self.assertEqual(res4["stickers_pruned"], 1)
            self.assertEqual(len(ocr_cache.get_all_texts()), 11)

    async def test_local_perception_maintenance_tick_isolates_unload_error_and_respects_disabled_ocr(
        self,
    ) -> None:
        with make_test_env(seed=34) as env:
            stickers_dir = env.root / "stickers"
            stickers_dir.mkdir(parents=True, exist_ok=True)
            ocr_cache = StickerOcrCache(env.root / "runtime" / "cache" / "sticker_ocr_index.json")

            called_unload = False
            called_ocr = False

            class _FlakyLocalPerception:
                ocr_enabled = False
                ocr = SimpleNamespace(model_version="v1")

                def unload_if_idle(self, now_mono: float | None = None) -> tuple[str, ...]:
                    nonlocal called_unload
                    del now_mono
                    called_unload = True
                    raise RuntimeError("simulated unload error")

                async def recognize_image(self, image_bytes: bytes) -> OcrResult | None:
                    nonlocal called_ocr
                    del image_bytes
                    called_ocr = True
                    return None

            fake_brain = SimpleNamespace(
                cfg=SimpleNamespace(stickers_dir=stickers_dir),
                stickers=StickerManager(stickers_dir),
                sticker_ocr_cache=ocr_cache,
                local_perception=_FlakyLocalPerception(),
            )
            scheduler = LearningScheduler(cast(Any, fake_brain))
            res = await scheduler.run_local_perception_maintenance_tick(now_mono=999.0)
            self.assertTrue(called_unload)
            self.assertFalse(called_ocr)
            self.assertEqual(res["unloaded_plugins"], ())
            self.assertEqual(res["stickers_scanned"], 0)

    def test_sleep_consolidation_catches_up_after_overnight_sleep_or_shutdown_and_runs_once(
        self,
    ) -> None:
        with make_test_env(seed=73) as env:
            # 模拟前一日白天已运行并写入跨日双证据候选，随后夜间关机/休眠错过 01:00-08:00 窗口
            day1_noon = int(datetime(2026, 12, 26, 12, 0).timestamp())
            day2_evening = int(datetime(2026, 12, 27, 23, 30).timestamp())
            day3_morning = int(datetime(2026, 12, 28, 8, 30).timestamp())
            day3_afternoon = int(datetime(2026, 12, 28, 15, 0).timestamp())
            day4_morning = int(datetime(2026, 12, 29, 9, 0).timestamp())

            env.store.living.upsert_memory_candidate(
                "qq:dm:10001",
                "主人喜欢清晨喝热美式",
                subject_user_id="qq:user:10001",
                confidence=0.90,
                now_ts=day1_noon,
            )
            env.store.living.upsert_memory_candidate(
                "qq:dm:10001",
                "主人喜欢清晨喝热美式",
                subject_user_id="qq:user:10001",
                confidence=0.90,
                now_ts=day2_evening,
            )

            # 夜间休眠/停机前最后一次活跃在 day2_evening（23:30），记录到 state.updated_at
            env.engine.advance_time(day2_evening, local_hour=23, update_last_active=False)

            fake_brain = SimpleNamespace(
                cfg=SimpleNamespace(),
                memory=env.store,
                state_engine=env.engine,
            )
            scheduler = LearningScheduler(
                cast(Any, fake_brain),
                sleep_hours_getter=lambda: (1, 8),
            )

            # 次日 08:30 开机/唤醒（不在 01:00-08:00 内）：自动补跑一次跨夜巩固
            catchup = scheduler.run_sleep_consolidation_if_sleeping(day3_morning)
            self.assertIsNotNone(catchup)
            assert catchup is not None
            self.assertEqual(catchup.promoted_ids, ())
            self.assertEqual(len(catchup.approval_required_ids), 1)

            # 确认已持久化 scheduler:sleep_consolidation
            saved = env.store.scheduler_state.get_payload("scheduler:sleep_consolidation")
            self.assertIsNotNone(saved)
            assert saved is not None
            self.assertEqual(saved["last_run_ts"], day3_morning)

            # 同日白天反复重启新建 scheduler 实例：绝不重复补跑
            restarted = LearningScheduler(
                cast(Any, fake_brain),
                sleep_hours_getter=lambda: (1, 8),
            )
            self.assertIsNone(restarted.run_sleep_consolidation_if_sleeping(day3_afternoon))

            # 再过一夜（day4_morning 09:00）：跨过新一轮 01:00-08:00 休眠窗，再次允许补跑 1 次
            next_morning = restarted.run_sleep_consolidation_if_sleeping(day4_morning)
            self.assertIsNotNone(next_morning)

    def test_sleep_consolidation_skips_catchup_when_already_ran_during_sleep_window(self) -> None:
        with make_test_env(seed=74) as env:
            night_ts = int(datetime(2026, 12, 28, 3, 30).timestamp())
            morning_ts = int(datetime(2026, 12, 28, 8, 30).timestamp())
            env.engine.advance_time(night_ts, local_hour=3, update_last_active=False)

            fake_brain = SimpleNamespace(
                cfg=SimpleNamespace(),
                memory=env.store,
                state_engine=env.engine,
            )
            scheduler = LearningScheduler(
                cast(Any, fake_brain),
                sleep_hours_getter=lambda: (1, 8),
            )
            self.assertIsNotNone(scheduler.run_sleep_consolidation_if_sleeping(night_ts))
            self.assertIsNone(scheduler.run_sleep_consolidation_if_sleeping(morning_ts))

    def test_detect_system_wake_threshold(self) -> None:
        self.assertFalse(LearningScheduler._detect_system_wake(1000.0, 1600.0, 600.0))
        self.assertFalse(LearningScheduler._detect_system_wake(1000.0, 2799.0, 600.0))
        self.assertTrue(LearningScheduler._detect_system_wake(1000.0, 2800.0, 600.0))
        self.assertTrue(LearningScheduler._detect_system_wake(1000.0, 4000.0, 900.0))


if __name__ == "__main__":
    unittest.main()
