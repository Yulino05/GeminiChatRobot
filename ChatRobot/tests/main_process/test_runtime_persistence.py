"""v0.7.1 Phase 3：RuntimeContext 解耦收口与调度运行态跨重启恢复集成测试（100% 离线）。"""

from __future__ import annotations

import ast
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import tests  # noqa: F401
from core.brain import BotBrain
from core.brain_runtime import restore_task_schedule_from_wall_clock
from core.config import PROACTIVE_PROMPT_PATH, Settings
from core.persona import LifecycleScheduler
from core.protocol import TaskSchedule
from core.runtime_context import (
    BILI_BROWSE_SCHEDULER_STATE_KEY,
    PROACTIVE_SCHEDULER_STATE_KEY,
    RuntimeContext,
)
from skills.video_watcher import BrowseOutcome, BrowseStatus, VideoReport
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    StubChannelAdapter,
    clear_readonly_tree,
    close_brain_databases,
    make_test_env,
    seal_fixture_instance,
)

_CHATROBOT_ROOT = Path(__file__).resolve().parents[2]
_SRC_CORE_ROOT = _CHATROBOT_ROOT / "src" / "core"

_MIGRATED_BRAIN_PRIVATE_ATTRS: frozenset[str] = frozenset(
    {
        "_interest_pending_msgs",
        "_knowledge_pending_msgs",
        "_learned_video_refs",
        "_last_interest_decay_ts",
        "_last_snapshot_ts",
        "_last_proactive_loop_ts",
        "_learning_tick_lock",
        "_learning_loop_task",
        "_muted_sessions",
        "_seen_unallowed_groups",
        "_seen_unallowed_users",
        "_reply_count",
        "_cache_hit_count",
        "_adapters",
        "_runtime",
        "_bot_sent_msg_ids",
        "_last_bili_browse_ts",
        "_next_bili_browse_interval_sec",
        "_bili_browse_failure_until_ts",
    }
)


def _make_brain(
    root: Path,
    *,
    extra_env: str = "",
    seal_if_missing: bool = True,
) -> tuple[Settings, BotBrain]:
    env_path = root / ".env"
    env_path.write_text(
        "GEMINI_API_KEY=TEST_OFFLINE_KEY\n"
        "BOT_NAME=极其猫\n"
        "COMMAND_PREFIX=暮暮\n"
        "OWNER_QQ=10001\n"
        "ALLOWED_GROUPS=100001\n"
        "ALLOWED_PRIVATE_USERS=10001\n"
        "ENABLE_BILI_AUTO_BROWSE=true\n"
        "BILI_AUTO_BROWSE_INTERVAL_HOURS=3.0\n"
        "BILI_AUTO_BROWSE_STARTUP_GRACE_SECONDS=0\n"
        "ENABLE_SATIETY=false\n"
        f"{extra_env}",
        encoding="utf-8",
    )
    cl_path = root / "UPDATELOG.md"
    if not cl_path.exists():
        cl_path.write_text("## v0.7.1 | 2026-12-31 | 测试\n- ok\n", encoding="utf-8")
    inst_dir = root / "instances"
    if seal_if_missing and not (inst_dir / FIXTURE_INSTANCE_ID / "id_snapshot.md").is_file():
        seal_fixture_instance(inst_dir)

    cfg = Settings(
        env_path=env_path,
        runtime_dir=root / "runtime",
        logs_dir=root / "logs",
        knowledge_db_path=root / "knowledge.db",
        changelog_path=cl_path,
        personas_dir=FIXTURE_PERSONAS_DIR,
        instances_dir=inst_dir,
        active_instance_id=FIXTURE_INSTANCE_ID,
    )
    return cfg, BotBrain(cfg)


class _StubWatcher:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.topics: list[str] = []

    async def browse_once(self, topic: str, *, limit: int = 5) -> Any:
        del limit
        self.topics.append(topic)
        if not self._outcomes:
            return BrowseOutcome(BrowseStatus.EMPTY)
        item = self._outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _make_video_report(bvid: str, title: str = "测试视频") -> VideoReport:
    return VideoReport(
        source_id=bvid,
        title=title,
        author="测试UP",
        duration_sec=240,
        tier_used="tier1_subtitle",
        source_url=f"https://www.bilibili.com/video/{bvid}",
        summary="客观测试摘要",
        analysis_succeeded=True,
    )


class TestRuntimePersistence(unittest.IsolatedAsyncioTestCase):
    async def test_proactive_share_does_not_repeat_across_restart_and_restores_schedule(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain1: BotBrain | None = None
            brain2: BotBrain | None = None
            try:
                t0 = int(datetime(2026, 12, 30, 15, 0, 0).timestamp())
                _, brain1 = _make_brain(root)
                adapter1 = StubChannelAdapter(platform_name="qq")
                brain1.register_adapter(adapter1)

                st = brain1.state_engine.get_state()
                st.energy = 85.0
                st.social_battery = 85.0
                st.activity_mode = "活跃"
                st.last_active_ts = t0
                st.updated_at = t0
                brain1.state_engine.save_state(st)

                brain1.memory.save_message(
                    session_id="qq:dm:10001",
                    message_id="dm-1",
                    user_id="qq:user:10001",
                    nickname="主公",
                    role="user",
                    content="刚才聊得挺开心",
                    created_at=t0 - 600,
                )
                mat_id = brain1.memory.timeline.add_event(
                    event_type="chat_highlight",
                    first_person_summary="聊到了星际航行的新飞船评测",
                    sanitized_source_platform="qq",
                    timestamp=t0 - 300,
                )

                async def _strong_llm(**kwargs: Any) -> dict[str, Any]:
                    del kwargs
                    return {
                        "hook_quality": "strong",
                        "should_send": True,
                        "message": "刚才想起那个飞船评测太有意思啦",
                        "material_id": str(mat_id),
                        "timeline_note": "主动分享了飞船评测",
                    }

                setattr(brain1.llm, "generate_structured_json", _strong_llm)  # noqa: B010

                decisions1 = await brain1.run_proactive_tick(now_ts=t0, local_hour=15)
                self.assertEqual(len(decisions1), 1)
                self.assertTrue(decisions1[0].sent)
                self.assertEqual(len(adapter1.sent_messages), 1)

                saved = brain1.memory.scheduler_state.get_payload(PROACTIVE_SCHEDULER_STATE_KEY)
                self.assertIsNotNone(saved)
                assert saved is not None
                self.assertEqual(saved["proactive_schedule_last_run_ts"], t0)
                self.assertEqual(saved["proactive_error_until_ts"], 0)

                await brain1.shutdown()
                brain1 = None

                # 重启（仅过去 180 秒，小于 1200 秒 schedule 间隔与 3600 秒主动冷却）
                restart_wall = float(t0 + 180)
                restart_mono = 500.0
                with (
                    patch("core.brain_runtime.time.time", return_value=restart_wall),
                    patch("core.brain_runtime.time.monotonic", return_value=restart_mono),
                ):
                    _, brain2 = _make_brain(root, seal_if_missing=False)

                # 单调调度已按墙钟经过时间恢复，重启瞬间不会立刻触发
                self.assertFalse(brain2.runtime_ctx.runtime.proactive_schedule.due(restart_mono))
                self.assertFalse(
                    brain2.runtime_ctx.runtime.proactive_schedule.due(restart_mono + 1019.0)
                )
                self.assertTrue(
                    brain2.runtime_ctx.runtime.proactive_schedule.due(restart_mono + 1020.0)
                )

                adapter2 = StubChannelAdapter(platform_name="qq")
                brain2.register_adapter(adapter2)

                async def _should_not_call_llm(**kwargs: Any) -> dict[str, Any]:
                    del kwargs
                    raise AssertionError("重启后冷却期内不应再次调用 LLM")

                setattr(brain2.llm, "generate_structured_json", _should_not_call_llm)  # noqa: B010

                decisions2 = await brain2.run_proactive_tick(now_ts=t0 + 180, local_hour=15)
                self.assertEqual(len(decisions2), 1)
                self.assertFalse(decisions2[0].sent)
                self.assertEqual(decisions2[0].blocked_reason, "cooldown_or_backoff")
                self.assertFalse(decisions2[0].llm_called)
                self.assertEqual(adapter2.sent_messages, [])

                await brain2.shutdown()
                brain2 = None
            finally:
                close_brain_databases(brain1)
                close_brain_databases(brain2)
                clear_readonly_tree(root)

    async def test_proactive_error_backoff_survives_restart_and_failures_do_not_advance_success(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain1: BotBrain | None = None
            brain2: BotBrain | None = None
            try:
                t0 = int(datetime(2026, 12, 30, 14, 0, 0).timestamp())
                _, brain1 = _make_brain(root)
                adapter1 = StubChannelAdapter(
                    platform_name="qq",
                    send_outcomes=[RuntimeError("qq_send_down"), "qq-ok-1"],
                )
                brain1.register_adapter(adapter1)

                st = brain1.state_engine.get_state()
                st.energy = 85.0
                st.social_battery = 85.0
                st.activity_mode = "活跃"
                st.last_active_ts = t0
                st.updated_at = t0
                brain1.state_engine.save_state(st)

                brain1.memory.save_message(
                    session_id="qq:dm:10001",
                    message_id="dm-err-1",
                    user_id="qq:user:10001",
                    nickname="主公",
                    role="user",
                    content="聊聊近况",
                    created_at=t0 - 300,
                )
                mat_id = brain1.memory.timeline.add_event(
                    event_type="chat_highlight",
                    first_person_summary="群里聊到了机械键盘轴体对比",
                    sanitized_source_platform="qq",
                    timestamp=t0 - 200,
                )

                # 1) LLM 调用失败：不推进 proactive_schedule_last_run_ts，持久化 proactive_error_until_ts
                async def _failing_llm(**kwargs: Any) -> Any:
                    del kwargs
                    raise RuntimeError("mock_llm_503")

                setattr(brain1.llm, "generate_structured_json", _failing_llm)  # noqa: B010
                res_err = await brain1.run_proactive_tick(now_ts=t0, local_hour=14)
                self.assertEqual(res_err[0].blocked_reason, "llm_error")
                saved_err = brain1.memory.scheduler_state.get_payload(PROACTIVE_SCHEDULER_STATE_KEY)
                assert saved_err is not None
                self.assertEqual(saved_err["proactive_schedule_last_run_ts"], 0)
                self.assertEqual(saved_err["proactive_error_until_ts"], t0 + 300)
                self.assertEqual(brain1.state_engine.get_state().last_proactive_ts, 0)

                await brain1.shutdown()
                brain1 = None

                # 2) 重启后仍在错误退避期内 -> 0 Token 直接返回 error_backoff
                _, brain2 = _make_brain(root, seal_if_missing=False)
                adapter2 = StubChannelAdapter(
                    platform_name="qq",
                    send_outcomes=[RuntimeError("qq_send_down"), "qq-ok-2"],
                )
                brain2.register_adapter(adapter2)
                self.assertEqual(brain2.lifecycle_scheduler.error_until_ts, t0 + 300)

                llm_calls = 0

                async def _strong_llm(**kwargs: Any) -> dict[str, Any]:
                    del kwargs
                    nonlocal llm_calls
                    llm_calls += 1
                    return {
                        "hook_quality": "strong",
                        "should_send": True,
                        "message": "刚才看到一个很棒的键盘轴体测评",
                        "material_id": str(mat_id),
                        "timeline_note": "主动分享了键盘测评",
                    }

                setattr(brain2.llm, "generate_structured_json", _strong_llm)  # noqa: B010

                blocked = await brain2.run_proactive_tick(now_ts=t0 + 120, local_hour=14)
                self.assertEqual(blocked[0].blocked_reason, "error_backoff")
                self.assertEqual(llm_calls, 0)

                # 3) 退避结束后，若发送失败：绝不推进 proactive_schedule_last_run_ts、素材未分享、不增忽略数
                send_fail_ts = t0 + 350
                res_send_fail = await brain2.run_proactive_tick(now_ts=send_fail_ts, local_hour=14)
                self.assertFalse(res_send_fail[0].sent)
                self.assertEqual(res_send_fail[0].blocked_reason, "send_error")
                saved_after_send_fail = brain2.memory.scheduler_state.get_payload(
                    PROACTIVE_SCHEDULER_STATE_KEY
                )
                assert saved_after_send_fail is not None
                self.assertEqual(saved_after_send_fail["proactive_schedule_last_run_ts"], 0)
                self.assertEqual(saved_after_send_fail["proactive_error_until_ts"], 0)
                self.assertEqual(brain2.state_engine.get_state().consecutive_ignored, 0)
                self.assertEqual(
                    [
                        ev.id
                        for ev in brain2.memory.timeline.get_unshared_events(
                            event_types=("chat_highlight",)
                        )
                    ],
                    [mat_id],
                )

                # 4) 后续重试发送成功：推进 proactive_schedule_last_run_ts 并标记已分享
                retry_ts = send_fail_ts + 3700
                st2 = brain2.state_engine.get_state()
                st2.energy = 85.0
                st2.social_battery = 85.0
                st2.activity_mode = "活跃"
                st2.last_active_ts = retry_ts
                st2.updated_at = retry_ts
                brain2.state_engine.save_state(st2)

                res_ok = await brain2.run_proactive_tick(now_ts=retry_ts, local_hour=15)
                self.assertTrue(res_ok[0].sent)
                saved_ok = brain2.memory.scheduler_state.get_payload(PROACTIVE_SCHEDULER_STATE_KEY)
                assert saved_ok is not None
                self.assertEqual(saved_ok["proactive_schedule_last_run_ts"], retry_ts)
                self.assertEqual(saved_ok["proactive_error_until_ts"], 0)

                await brain2.shutdown()
                brain2 = None
            finally:
                close_brain_databases(brain1)
                close_brain_databases(brain2)
                clear_readonly_tree(root)

    async def test_bili_browse_interval_cursor_and_backoffs_survive_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain1: BotBrain | None = None
            brain2: BotBrain | None = None
            brain3: BotBrain | None = None
            try:
                t0 = int(datetime(2026, 12, 30, 10, 0, 0).timestamp())
                _, brain1 = _make_brain(root)
                for topic, score in [("星际公民", 90.0), ("机械键盘", 85.0), ("独立游戏", 80.0)]:
                    brain1.memory.interests.upsert_interest(
                        topic=topic,
                        score=score,
                        origin_type="group_chat",
                    )

                st = brain1.state_engine.get_state()
                st.energy = 85.0
                st.activity_mode = "活跃"
                st.last_active_ts = t0
                st.updated_at = t0
                brain1.state_engine.save_state(st)

                watcher1 = _StubWatcher(
                    [BrowseOutcome(BrowseStatus.SUCCESS, _make_video_report("BV1PERSIST001"))]
                )
                brain1._learning_scheduler._video_watcher_getter = lambda: watcher1

                with patch("core.scheduler.bili_browse.random.uniform", return_value=1.05):
                    rep1 = await brain1.run_bili_auto_browse_tick(now_ts=t0, local_hour=10)
                self.assertIsNotNone(rep1)
                self.assertEqual(watcher1.topics, ["星际公民"])
                expected_interval = 3.0 * 3600.0 * 1.05
                self.assertAlmostEqual(
                    brain1.runtime_ctx.bili_browse.next_interval_sec, expected_interval, places=3
                )
                self.assertEqual(brain1.runtime_ctx.bili_browse.interest_cursor, 1)
                # 短期冷却仍在内存，重启后将清空
                self.assertIn("星际公民", brain1._learning_scheduler._bili_interest_cooldowns)

                await brain1.shutdown()
                brain1 = None

                # 重启 1：随机间隔与兴趣游标恢复，间隔未到绝不重复浏览；到点后按 cursor=1 选下一兴趣
                _, brain2 = _make_brain(root, seal_if_missing=False)
                self.assertEqual(brain2.runtime_ctx.bili_browse.last_browse_ts, t0)
                self.assertAlmostEqual(
                    brain2.runtime_ctx.bili_browse.next_interval_sec, expected_interval, places=3
                )
                self.assertEqual(brain2.runtime_ctx.bili_browse.interest_cursor, 1)
                # 短期冷却不落盘，重启清空
                self.assertEqual(brain2._learning_scheduler._bili_interest_cooldowns, {})

                watcher2 = _StubWatcher(
                    [
                        BrowseOutcome(BrowseStatus.EMPTY),
                        BrowseOutcome(BrowseStatus.FAILED),
                    ]
                )
                brain2._learning_scheduler._video_watcher_getter = lambda: watcher2

                # 间隔差 10 秒：直接跳过
                early = await brain2.run_bili_auto_browse_tick(
                    now_ts=t0 + int(expected_interval) - 10,
                    local_hour=13,
                )
                self.assertIsNone(early)
                self.assertEqual(watcher2.topics, [])

                # 间隔到期：按游标选「机械键盘」，返回 EMPTY -> 持久化空结果退避，不推进 last_browse_ts
                t_empty = t0 + int(expected_interval) + 10
                st2 = brain2.state_engine.get_state()
                st2.energy = 85.0
                st2.activity_mode = "活跃"
                st2.last_active_ts = t_empty
                st2.updated_at = t_empty
                brain2.state_engine.save_state(st2)

                empty_res = await brain2.run_bili_auto_browse_tick(now_ts=t_empty, local_hour=13)
                self.assertIsNone(empty_res)
                self.assertEqual(watcher2.topics, ["机械键盘"])
                self.assertEqual(brain2.runtime_ctx.bili_browse.last_browse_ts, t0)
                self.assertEqual(
                    brain2.runtime_ctx.bili_browse.empty_backoff_until_ts, t_empty + 900
                )
                self.assertEqual(brain2.runtime_ctx.bili_browse.interest_cursor, 2)

                await brain2.shutdown()
                brain2 = None

                # 重启 2：空结果退避生效；退避过期后触发失败，持久化失败退避且不推进 last_browse_ts
                _, brain3 = _make_brain(root, seal_if_missing=False)
                self.assertEqual(
                    brain3.runtime_ctx.bili_browse.empty_backoff_until_ts, t_empty + 900
                )
                self.assertEqual(brain3.runtime_ctx.bili_browse.interest_cursor, 2)

                watcher3 = _StubWatcher([BrowseOutcome(BrowseStatus.FAILED)])
                brain3._learning_scheduler._video_watcher_getter = lambda: watcher3

                # 仍在空结果退避期：即使 force=True 也被拦截
                self.assertIsNone(
                    await brain3.run_bili_auto_browse_tick(
                        now_ts=t_empty + 300, local_hour=13, force=True
                    )
                )
                self.assertEqual(watcher3.topics, [])

                # 退避过期后运行 -> 按 cursor=2 选「独立游戏」，返回 FAILED -> 持久化 failure_until_ts
                t_fail = t_empty + 905
                self.assertIsNone(
                    await brain3.run_bili_auto_browse_tick(now_ts=t_fail, local_hour=14, force=True)
                )
                self.assertEqual(watcher3.topics, ["独立游戏"])
                self.assertEqual(brain3.runtime_ctx.bili_browse.failure_until_ts, t_fail + 900)
                self.assertEqual(brain3.runtime_ctx.bili_browse.last_browse_ts, t0)

                saved_bili = brain3.memory.scheduler_state.get_payload(
                    BILI_BROWSE_SCHEDULER_STATE_KEY
                )
                assert saved_bili is not None
                self.assertEqual(saved_bili["bili_last_browse_ts"], t0)
                self.assertEqual(saved_bili["bili_browse_failure_until_ts"], t_fail + 900)
                self.assertEqual(saved_bili["bili_interest_cursor"], 0)

                await brain3.shutdown()
                brain3 = None
            finally:
                close_brain_databases(brain1)
                close_brain_databases(brain2)
                close_brain_databases(brain3)
                clear_readonly_tree(root)

    def test_wall_clock_rollback_and_local_midnight_crossing(self) -> None:
        with make_test_env() as env:
            # 1) 墙钟倒退：elapsed 钳制为 0.0，绝不写负值且不会提前触发
            schedule = TaskSchedule(interval_seconds=1200.0)
            elapsed_back = restore_task_schedule_from_wall_clock(
                schedule,
                last_run_wall_ts=2_000_000_000,
                now_wall_ts=1_999_995_000.0,
                now_monotonic=100.0,
            )
            self.assertEqual(elapsed_back, 0.0)
            self.assertEqual(schedule.last_run_monotonic, 100.0)
            self.assertFalse(schedule.due(100.0))
            self.assertFalse(schedule.due(1299.0))
            self.assertTrue(schedule.due(1300.0))

            # 2) 跨本地零点：23:55 运行，次日 00:05 重启 -> 经过 600s，仍需等待剩余 600s
            before_midnight = int(datetime(2026, 12, 30, 23, 55, 0).timestamp())
            after_midnight = int(datetime(2026, 12, 31, 0, 5, 0).timestamp())
            env.store.scheduler_state.save_state(
                PROACTIVE_SCHEDULER_STATE_KEY,
                {
                    "proactive_schedule_last_run_ts": before_midnight,
                    "proactive_error_until_ts": 0,
                },
                now_ts=before_midnight,
            )

            ctx = RuntimeContext(scheduler_state_repo=env.store.scheduler_state)
            ctx.restore_from_store(now_wall_ts=float(after_midnight), now_monotonic=200.0)
            self.assertFalse(ctx.runtime.proactive_schedule.due(200.0))
            self.assertFalse(ctx.runtime.proactive_schedule.due(799.0))
            self.assertTrue(ctx.runtime.proactive_schedule.due(800.0))

    async def test_db_errors_degrade_gracefully_without_crashing_or_dirtying_memory(self) -> None:
        class _BrokenRepo:
            def get_payload(self, state_key: str) -> dict[str, Any] | None:
                del state_key
                raise sqlite3.OperationalError("database is locked")

            def save_state(self, state_key: str, payload: Any, *, now_ts: int | None = None) -> Any:
                del state_key, payload, now_ts
                raise sqlite3.OperationalError("disk I/O error")

        broken_repo: Any = _BrokenRepo()
        ctx = RuntimeContext(scheduler_state_repo=broken_repo)
        # 启动恢复异常静默降级
        ctx.restore_from_store(now_wall_ts=1_767_000_000.0, now_monotonic=10.0)
        self.assertEqual(ctx.bili_browse.last_browse_ts, 0)
        self.assertTrue(ctx.runtime.proactive_schedule.due(10.0))

        # 持久化异常静默返回 False，不抛异常、不破坏内存值
        ctx.bili_browse.last_browse_ts = 1_767_000_123
        self.assertFalse(ctx.persist_bili_browse_state(now_ts=1_767_000_123))
        self.assertEqual(ctx.bili_browse.last_browse_ts, 1_767_000_123)
        self.assertFalse(
            ctx.persist_proactive_state(
                last_run_wall_ts=1_767_000_123,
                error_until_ts=0,
                now_ts=1_767_000_123,
            )
        )

        # LifecycleScheduler 在仓储异常时同样静默降级
        with make_test_env() as env:
            ts = int(datetime(2026, 12, 30, 15, 0, 0).timestamp())
            env.set_active_state(ts)
            env.store.timeline.add_event(
                event_type="chat_highlight",
                first_person_summary="聊到了开源项目测试",
                sanitized_source_platform="qq",
                timestamp=ts - 300,
            )

            async def _boom(_prompt: str, _schema: dict[str, Any]) -> Any:
                raise RuntimeError("llm_down")

            scheduler = LifecycleScheduler(
                state_engine=env.engine,
                timeline=env.store.timeline,
                preset=env.preset,
                prompt_path=PROACTIVE_PROMPT_PATH,
                llm_caller=_boom,
                scheduler_state_repo=broken_repo,
            )
            dec = await scheduler.evaluate_and_maybe_send(
                adapter=env.adapter,
                target_session_id="qq:dm:10001",
                last_chat_ts=ts - 600,
                now_ts=ts,
                local_hour=15,
            )
            self.assertEqual(dec.blocked_reason, "llm_error")
            self.assertEqual(scheduler.error_until_ts, ts + 300)

    def test_concurrent_state_key_updates_do_not_clobber_each_other(self) -> None:
        with make_test_env() as env:
            barrier = threading.Barrier(2)
            base_ts = 1_767_100_000

            def _update_proactive() -> None:
                ctx = RuntimeContext(scheduler_state_repo=env.store.scheduler_state)
                barrier.wait()
                for i in range(1, 21):
                    ok = ctx.persist_proactive_state(
                        last_run_wall_ts=base_ts + i,
                        error_until_ts=0,
                        now_ts=base_ts + i,
                    )
                    self.assertTrue(ok)

            def _update_bili() -> None:
                ctx = RuntimeContext(scheduler_state_repo=env.store.scheduler_state)
                barrier.wait()
                for i in range(1, 21):
                    ctx.bili_browse.last_browse_ts = base_ts + 100 + i
                    ctx.bili_browse.next_interval_sec = 7200.0 + i
                    ctx.bili_browse.interest_cursor = i % 5
                    self.assertTrue(ctx.persist_bili_browse_state(now_ts=base_ts + 100 + i))

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_update_proactive)
                f2 = pool.submit(_update_bili)
                f1.result()
                f2.result()

            proactive = env.store.scheduler_state.get_payload(PROACTIVE_SCHEDULER_STATE_KEY)
            bili = env.store.scheduler_state.get_payload(BILI_BROWSE_SCHEDULER_STATE_KEY)
            assert proactive is not None and bili is not None
            self.assertEqual(proactive["proactive_schedule_last_run_ts"], base_ts + 20)
            self.assertEqual(bili["bili_last_browse_ts"], base_ts + 120)
            self.assertEqual(bili["bili_next_browse_interval_sec"], 7220.0)
            self.assertEqual(bili["bili_interest_cursor"], 0)
            # 确认纯内存字段从未落入 scheduler_runtime_state
            self.assertEqual(
                env.store.scheduler_state.list_keys(),
                [BILI_BROWSE_SCHEDULER_STATE_KEY, PROACTIVE_SCHEDULER_STATE_KEY],
            )

    def test_four_collaborators_decoupled_from_migrated_brain_private_state_fields(self) -> None:
        collaborator_files = (
            _SRC_CORE_ROOT / "learning_scheduler.py",
            *sorted((_SRC_CORE_ROOT / "scheduler").glob("*.py")),
            _SRC_CORE_ROOT / "reply_pipeline.py",
            _SRC_CORE_ROOT / "trigger_policy.py",
            _SRC_CORE_ROOT / "brain_dispatch.py",
        )
        violations: list[tuple[str, int, str]] = []
        for path in collaborator_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Attribute):
                    continue
                if node.attr not in _MIGRATED_BRAIN_PRIVATE_ATTRS:
                    continue
                val = node.value
                is_brain_target = (isinstance(val, ast.Name) and val.id in {"b", "brain"}) or (
                    isinstance(val, ast.Attribute)
                    and val.attr == "_brain"
                    and isinstance(val.value, ast.Name)
                    and val.value.id == "self"
                )
                if is_brain_target:
                    violations.append((path.name, node.lineno, node.attr))
        self.assertEqual(violations, [])

        # 同时断言 runtime_context.py 严禁导入 integrations / adapters / tools
        rc_path = _SRC_CORE_ROOT / "runtime_context.py"
        rc_tree = ast.parse(rc_path.read_text(encoding="utf-8"), filename=str(rc_path))
        forbidden_imports: list[str] = []
        for node in ast.walk(rc_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_pkg = alias.name.split(".", 1)[0]
                    if root_pkg in {"integrations", "adapters", "tools"}:
                        forbidden_imports.append(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                root_pkg = node.module.split(".", 1)[0]
                if root_pkg in {"integrations", "adapters", "tools"}:
                    forbidden_imports.append(node.module)
        self.assertEqual(forbidden_imports, [])


if __name__ == "__main__":
    unittest.main()
