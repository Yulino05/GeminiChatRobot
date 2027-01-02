"""LearningScheduler 调度门禁、启动宽限期与失败退避离线单元测试。"""

from __future__ import annotations

import asyncio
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
from core.lifecycle_wake import (
    LIFECYCLE_HEARTBEAT_STATE_KEY,
    SleepDetectionSource,
    SleepEpisode,
    SleepEpisodeCause,
    read_persisted_heartbeat,
)
from core.memory.living_memory_store import CandidateSourceKind
from core.perception import OcrLine, OcrResult
from core.persona import REFLECTION_SCHEMA, ReflectionService
from core.persona.affect_flavors import (
    ActiveFlavor,
    FlavorKind,
    FlavorPolarity,
    FlavorStateSnapshot,
)
from core.runtime_context import RuntimeContext
from skills.video_watcher import BrowseOutcome, BrowseStatus, VideoReport
from tests.support import StubChannelAdapter, make_test_env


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

    async def test_bootstrap_lifecycle_reads_old_heartbeat_before_persisting_and_recovers_energy(
        self,
    ) -> None:
        with make_test_env(seed=35) as env:
            # 预置昨夜 23:00 的存活心跳与低精力快照
            sleep_ts = int(datetime(2026, 6, 1, 23, 0, 0).timestamp())
            wake_ts = int(datetime(2026, 6, 2, 8, 30, 0).timestamp())
            st = env.engine.get_state()
            st.energy = 20.0
            st.satiety = 85.0
            st.satiety_updated_at = sleep_ts
            st.last_active_ts = sleep_ts
            st.updated_at = sleep_ts
            env.engine.save_state(st)

            env.store.scheduler_state.save_state(
                LIFECYCLE_HEARTBEAT_STATE_KEY,
                {
                    "last_alive_heartbeat_ts": sleep_ts,
                    "last_wake_ts": 0,
                    "last_sleep_cause": "",
                    "last_sleep_duration_sec": 0,
                },
                now_ts=sleep_ts,
            )

            ctx = RuntimeContext(scheduler_state_repo=env.store.scheduler_state)
            fake_brain = SimpleNamespace(
                cfg=Settings(env_path=env.root / ".env.missing"),
                memory=env.store,
                state_engine=env.engine,
                runtime_ctx=ctx,
            )
            scheduler = LearningScheduler(cast(Any, fake_brain), runtime_ctx=ctx)
            episode = await scheduler.bootstrap_lifecycle_on_startup(now_ts=wake_ts, now_mono=100.0)

            self.assertIsNotNone(episode)
            assert episode is not None
            self.assertEqual(episode.cause, SleepEpisodeCause.SHUTDOWN)
            self.assertEqual(episode.detection_source, SleepDetectionSource.STARTUP_HEARTBEAT)
            self.assertEqual(episode.duration_sec, wake_ts - sleep_ts)
            self.assertTrue(ctx.lifecycle.local_ready)
            self.assertAlmostEqual(env.engine.get_state().energy, 100.0)
            self.assertIn("约 10 小时", ctx.lifecycle.peek_wake_hint(now_mono=105.0))

            persisted = read_persisted_heartbeat(env.store.scheduler_state)
            self.assertIsNotNone(persisted)
            assert persisted is not None
            self.assertEqual(persisted["last_alive_heartbeat_ts"], wake_ts)
            self.assertEqual(persisted["last_wake_ts"], wake_ts)
            self.assertEqual(persisted["last_sleep_cause"], "shutdown")
            self.assertEqual(persisted["last_sleep_duration_sec"], wake_ts - sleep_ts)

    async def test_run_scheduled_cycle_enforces_scope_isolated_readiness_and_no_deadlock(
        self,
    ) -> None:
        with make_test_env(seed=36) as env:
            env_path = env.root / ".env"
            env_path.write_text(
                "ENABLE_AUTO_LEARNING_LOOP=true\nENABLE_BILI_AUTO_BROWSE=true\nOWNER_QQ=10001\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path)
            ctx = RuntimeContext(scheduler_state_repo=env.store.scheduler_state)
            calls: list[str] = []

            async def _learning_tick(now_ts: int | None = None) -> dict[str, Any]:
                del now_ts
                calls.append("learning")
                return {}

            async def _browse_tick(now_ts: int | None = None) -> Any:
                del now_ts
                calls.append("bili_browse")
                return None

            async def _proactive_tick(now_ts: int | None = None) -> list[Any]:
                del now_ts
                calls.append("proactive")
                return []

            fake_brain = SimpleNamespace(
                cfg=cfg,
                memory=env.store,
                state_engine=env.engine,
                runtime_ctx=ctx,
                _sync_reloaded_config=lambda: None,
                run_learning_tick=_learning_tick,
                run_bili_auto_browse_tick=_browse_tick,
                run_proactive_tick=_proactive_tick,
            )
            adapter = StubChannelAdapter(platform_name="qq")
            ctx.adapters["qq"] = adapter
            scheduler = LearningScheduler(cast(Any, fake_brain), runtime_ctx=ctx)

            # 1) 唤醒后 30s 短稳定防抖期内：所有联网后台任务延后重试
            ep = SleepEpisode(
                start_ts=1_750_000_000,
                end_ts=1_750_003_600,
                cause=SleepEpisodeCause.OS_SLEEP,
                offline_gap_detected=True,
                detection_source=SleepDetectionSource.PROBE_GAP,
            )
            await scheduler.handle_sleep_episode(ep, now_ts=ep.end_ts, now_mono=100.0)
            deferred_settle = await scheduler.run_scheduled_cycle(
                now_ts=ep.end_ts + 10, now_mono=110.0
            )
            self.assertTrue(deferred_settle)
            self.assertEqual(calls, [])

            # 2) 30s 稳定窗过后但 QQ 仍断线：无平台依赖任务放行，QQ 主动分享继续延后
            deferred_qq_down = await scheduler.run_scheduled_cycle(
                now_ts=ep.end_ts + 35, now_mono=135.0
            )
            self.assertTrue(deferred_qq_down)
            self.assertEqual(calls, ["learning", "bili_browse"])

            # 3) QQ 上线但未满 20s 防抖：主动分享仍延后
            calls.clear()
            ctx.lifecycle.on_platform_connection_change("qq", True, now_mono=140.0)
            deferred_debounce = await scheduler.run_scheduled_cycle(
                now_ts=ep.end_ts + 50, now_mono=150.0
            )
            self.assertTrue(deferred_debounce)
            self.assertEqual(calls, ["learning", "bili_browse"])

            # 4) QQ 稳定满 20s 防抖后：主动分享放行，无延后
            calls.clear()
            deferred_ready = await scheduler.run_scheduled_cycle(
                now_ts=ep.end_ts + 65, now_mono=165.0
            )
            self.assertFalse(deferred_ready)
            self.assertEqual(calls, ["learning", "bili_browse", "proactive"])

            # 5) 无任何实时适配器挂载时：不死锁、不阻塞无平台任务
            calls.clear()
            ctx.adapters.clear()
            ctx.runtime.proactive_schedule.reset()
            deferred_no_adapter = await scheduler.run_scheduled_cycle(
                now_ts=ep.end_ts + 70, now_mono=170.0
            )
            self.assertFalse(deferred_no_adapter)
            self.assertEqual(calls, ["learning", "bili_browse"])

    async def test_wake_cancels_pre_dispatch_background_child_without_killing_scheduler(
        self,
    ) -> None:
        with make_test_env(seed=37) as env:
            env_path = env.root / ".env"
            env_path.write_text(
                "ENABLE_AUTO_LEARNING_LOOP=true\nENABLE_BILI_AUTO_BROWSE=false\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path)
            ctx = RuntimeContext(scheduler_state_repo=env.store.scheduler_state)
            ctx.lifecycle.mark_local_ready()
            started = asyncio.Event()
            child_cancelled = False

            async def _slow_learning(now_ts: int | None = None) -> dict[str, Any]:
                nonlocal child_cancelled
                del now_ts
                started.set()
                try:
                    await asyncio.sleep(10.0)
                except asyncio.CancelledError:
                    child_cancelled = True
                    raise
                return {}

            fake_brain = SimpleNamespace(
                cfg=cfg,
                memory=env.store,
                state_engine=env.engine,
                runtime_ctx=ctx,
                _sync_reloaded_config=lambda: None,
                run_learning_tick=_slow_learning,
                run_bili_auto_browse_tick=lambda **_: asyncio.sleep(0),
                run_proactive_tick=lambda **_: asyncio.sleep(0, result=[]),
            )
            scheduler = LearningScheduler(cast(Any, fake_brain), runtime_ctx=ctx)
            cycle_task = asyncio.create_task(
                scheduler.run_scheduled_cycle(now_ts=1_750_000_000, now_mono=100.0)
            )
            await asyncio.wait_for(started.wait(), timeout=2.0)

            # 模拟系统唤醒递增代次并取消未外发任务
            ep = SleepEpisode(
                start_ts=1_750_000_000,
                end_ts=1_750_003_600,
                cause=SleepEpisodeCause.OS_SLEEP,
                offline_gap_detected=True,
                detection_source=SleepDetectionSource.CLOCK_DRIFT,
            )
            ctx.lifecycle.advance_wake_generation(episode=ep, now_mono=101.0)
            deferred = await asyncio.wait_for(cycle_task, timeout=2.0)
            self.assertTrue(child_cancelled)
            self.assertTrue(deferred)

    async def test_sleep_episode_decays_affect_resets_silence_anchor_and_never_triggers_hurt(
        self,
    ) -> None:
        with make_test_env(seed=39) as env:
            env_path = env.root / ".env"
            env_path.write_text("ENABLE_AFFECT_FLAVORS=true\n", encoding="utf-8")
            cfg = Settings(env_path=env_path)
            ctx = RuntimeContext(scheduler_state_repo=env.store.scheduler_state)

            t0 = 1_750_000_000
            initial_snap = FlavorStateSnapshot(
                active=(
                    ActiveFlavor(
                        flavor_id="joy_smug",
                        kind=FlavorKind.TIDAL,
                        polarity=FlavorPolarity.POSITIVE,
                        stage="active",
                        target_scope="owner",
                        started_at=t0,
                        updated_at=t0,
                        expires_at=t0 + 1800,
                        tau_seconds=950.0,
                        intensity=0.60,
                    ),
                ),
                last_turn_closed_cleanly=False,
                silence_anchor_ts=t0,
            )
            self.assertTrue(env.engine.save_affect_flavors(initial_snap))

            fake_brain = SimpleNamespace(
                cfg=cfg,
                memory=env.store,
                state_engine=env.engine,
                runtime_ctx=ctx,
            )
            scheduler = LearningScheduler(cast(Any, fake_brain), runtime_ctx=ctx)

            # 8h offline gap without farewell closure -> decay old tidal flavor, reset silence_anchor_ts,
            # NEVER trigger hurt_chain / down_guilty(loss), NEVER write offline_gap_detected into JSON
            wake_ts = t0 + 8 * 3600
            ep = SleepEpisode(
                start_ts=t0,
                end_ts=wake_ts,
                cause=SleepEpisodeCause.OS_SLEEP,
                offline_gap_detected=True,
                detection_source=SleepDetectionSource.CLOCK_DRIFT,
            )
            await scheduler.handle_sleep_episode(ep, now_ts=wake_ts, now_mono=200.0)

            self.assertTrue(ctx.lifecycle.offline_gap_detected)
            after_snap = env.engine.get_affect_flavors()
            self.assertEqual(after_snap.active, ())
            self.assertEqual(after_snap.silence_anchor_ts, wake_ts)
            self.assertFalse(
                any(f.flavor_id in {"hurt_chain", "down_guilty"} for f in after_snap.active)
            )

            row = env.store.db.conn.execute(
                "SELECT affect_flavors_json FROM global_state WHERE id = 1"
            ).fetchone()
            assert row is not None
            raw_json = str(row["affect_flavors_json"])
            self.assertNotIn("offline_gap_detected", raw_json)
            self.assertIn(f'"silence_anchor_ts":{wake_ts}', raw_json)

    def test_scheduler_executors_split_preserves_facade_delegation_and_seams(self) -> None:
        import core.scheduler as scheduler_pkg

        for name in (
            "build_watched_video_learning_material",
            "format_desensitized_group_snippet",
            "learn_from_watched_videos",
            "resolve_primary_owner_dm_target",
            "run_bili_auto_browse_tick",
            "run_learning_tick",
            "run_local_perception_maintenance_tick",
            "run_sleep_consolidation_if_sleeping",
        ):
            self.assertTrue(hasattr(scheduler_pkg, name), f"core.scheduler missing {name}")

        self.assertEqual(
            LearningScheduler.format_desensitized_group_snippet([]),
            scheduler_pkg.format_desensitized_group_snippet([]),
        )


if __name__ == "__main__":
    unittest.main()
