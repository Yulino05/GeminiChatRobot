"""LearningScheduler 调度门禁、启动宽限期与失败退避离线单元测试。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any, cast

import tests  # noqa: F401
from core.config import Settings
from core.learning_scheduler import LearningScheduler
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


if __name__ == "__main__":
    unittest.main()
