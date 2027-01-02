"""BotBrain 低频自主只读刷 B 站门禁、去重、失败退避与后台循环离线集成测试。"""

from __future__ import annotations

import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

import tests  # noqa: F401
from core.brain import BotBrain
from core.config import Settings
from integrations.bilibili import BiliAuthManager, BilibiliClient
from skills.video_watcher import VideoWatcherReader, VideoWatcherSkill
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    seal_fixture_instance,
)


def _make_auto_browse_handler() -> tuple[Callable[[httpx.Request], httpx.Response], dict[str, int]]:
    counters = {"search_calls": 0, "post_calls": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "/x/v2/reply/add" in url_str:
            counters["post_calls"] += 1
            return httpx.Response(500)
        if "/x/web-interface/nav" in url_str:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                        }
                    },
                },
            )
        if "/x/web-interface/wbi/search/type" in url_str:
            counters["search_calls"] += 1
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "result": [
                            {
                                "bvid": "BV1SEEN000001",
                                "title": "已经看过的视频",
                                "author": "UP1",
                                "duration": "3:00",
                                "description": "old",
                            },
                            {
                                "bvid": "BV1NEW000002",
                                "title": "全新星际公民实测",
                                "author": "UP2",
                                "duration": "6:30",
                                "description": "new video",
                            },
                        ]
                    },
                },
            )
        if "/x/web-interface/view" in url_str:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "bvid": "BV1NEW000002",
                        "aid": 222333,
                        "cid": 444555,
                        "title": "全新星际公民实测",
                        "owner": {"name": "UP2"},
                        "desc": "实测最新飞船体验。",
                        "duration": 390,
                    },
                },
            )
        return httpx.Response(200, json={"code": 0, "data": {}})

    return _handler, counters


class TestBiliAutoBrowse(unittest.IsolatedAsyncioTestCase):
    def _build_env_and_brain(
        self,
        root: Path,
        *,
        extra_env: str = "",
    ) -> tuple[Settings, BotBrain, Any]:
        env_path = root / ".env"
        env_path.write_text(
            "GEMINI_API_KEY=SECRET_KEY_MUST_NOT_LEAK\n"
            "BOT_NAME=极其猫\n"
            "COMMAND_PREFIX=暮暮\n"
            "OWNER_QQ=10001\n"
            "ALLOWED_GROUPS=100001\n"
            "ALLOWED_PRIVATE_USERS=10001\n"
            "BOT_PEER_USERS=\n"
            "ENABLE_BILIBILI_ADAPTER=true\n"
            "BILI_COMMENT_MODE=at_only\n"
            "BILI_DRY_RUN=true\n"
            "BILI_ALLOWED_VIDEO_OIDS=\n"
            "BILI_ALLOWED_USER_MIDS=\n"
            "ENABLE_BILI_AUTO_BROWSE=false\n"
            "BILI_AUTO_BROWSE_INTERVAL_HOURS=3.0\n"
            f"{extra_env}",
            encoding="utf-8",
        )
        cl_path = root / "UPDATELOG.md"
        cl_path.write_text("## v0.4.3 | 2026-12-25 | 测试\n- ok\n", encoding="utf-8")
        inst_dir = root / "instances"
        sealed = seal_fixture_instance(inst_dir)

        cfg = Settings(
            env_path=env_path,
            runtime_dir=root / "runtime",
            knowledge_db_path=root / "knowledge.db",
            changelog_path=cl_path,
            personas_dir=FIXTURE_PERSONAS_DIR,
            instances_dir=inst_dir,
            active_instance_id=FIXTURE_INSTANCE_ID,
        )
        try:
            brain = BotBrain(cfg)
        except Exception:
            clear_readonly_tree(root)
            raise
        return cfg, brain, sealed

    def _attach_watcher(
        self,
        cfg: Settings,
        brain: BotBrain,
        http_client: httpx.AsyncClient,
    ) -> None:
        auth = BiliAuthManager(cfg.bili_credentials_path)
        bili_client = BilibiliClient(auth=auth, http_client=http_client)
        reader = VideoWatcherReader(
            client=bili_client,
            assets=brain.memory.assets,
            timeline=brain.memory.timeline,
        )
        brain._video_watcher_skill = VideoWatcherSkill(
            cfg=cfg,
            memory=brain.memory,
            http_client=http_client,
            reader=reader,
        )
        brain.memory.interests.upsert_interest(
            topic="星际公民",
            score=80.0,
            origin_type="group_chat",
        )
        brain.memory.assets.save_media_cache(
            "video:bili:BV1SEEN000001",
            {"bvid": "BV1SEEN000001", "title": "已经看过的视频"},
        )
        brain._learning_scheduler._started_at_ts = (
            1_700_000_000 - cfg.bili_auto_browse_startup_grace_seconds
        )

    async def test_auto_browse_gates_block_grace_disabled_sleep_and_low_energy(self) -> None:
        handler, counters = _make_auto_browse_handler()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain: BotBrain | None = None
            try:
                cfg, brain, _sealed = self._build_env_and_brain(root)
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                    self._attach_watcher(cfg, brain, http_client)

                    cfg.enable_bili_auto_browse = True
                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(
                            now_ts=brain._learning_scheduler._started_at_ts + 60,
                            local_hour=10,
                        )
                    )
                    self.assertEqual(counters["search_calls"], 0)
                    cfg.enable_bili_auto_browse = False

                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(now_ts=1_700_000_000, local_hour=14)
                    )
                    self.assertEqual(counters["search_calls"], 0)

                    cfg.enable_bili_auto_browse = True
                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(now_ts=1_700_000_000, local_hour=3)
                    )
                    self.assertEqual(counters["search_calls"], 0)

                    st = brain.state_engine.get_state()
                    st.energy = 25.0
                    st.last_active_ts = 1_700_000_000
                    st.updated_at = 1_700_000_000
                    brain.state_engine.save_state(st)
                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(now_ts=1_700_000_000, local_hour=14)
                    )
                    self.assertEqual(counters["search_calls"], 0)
            finally:
                if brain is not None:
                    await brain.shutdown()
                clear_readonly_tree(root)

    async def test_auto_browse_wakes_skips_seen_reads_new_and_respects_interval(self) -> None:
        handler, counters = _make_auto_browse_handler()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain: BotBrain | None = None
            try:
                cfg, brain, _sealed = self._build_env_and_brain(root)
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                    self._attach_watcher(cfg, brain, http_client)
                    cfg.enable_bili_auto_browse = True

                    st = brain.state_engine.get_state()
                    st.energy = 30.0
                    st.activity_mode = "休眠"
                    st.last_active_ts = 1_700_000_000 - 8 * 3600
                    st.updated_at = 1_700_000_000 - 8 * 3600
                    brain.state_engine.save_state(st)

                    report = await brain.run_bili_auto_browse_tick(
                        now_ts=1_700_000_000, local_hour=10
                    )
                    self.assertIsNotNone(report)
                    assert report is not None
                    self.assertEqual(report.source_id, "BV1NEW000002")
                    self.assertEqual(counters["search_calls"], 1)
                    self.assertEqual(counters["post_calls"], 0)
                    self.assertIsNotNone(
                        brain.memory.assets.get_media_cache("video:bili:BV1NEW000002")
                    )
                    self.assertEqual(
                        brain.memory.timeline.count_events(event_types=("watched_video",)),
                        1,
                    )

                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(now_ts=1_700_000_600, local_hour=14)
                    )
                    self.assertEqual(counters["search_calls"], 1)
            finally:
                if brain is not None:
                    await brain.shutdown()
                clear_readonly_tree(root)

    async def test_auto_browse_failure_enters_backoff_and_background_loop_still_mounts(
        self,
    ) -> None:
        handler, _counters = _make_auto_browse_handler()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain: BotBrain | None = None
            try:
                cfg, brain, _sealed = self._build_env_and_brain(root)
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                    self._attach_watcher(cfg, brain, http_client)
                    cfg.enable_bili_auto_browse = True
                    brain.runtime_ctx.bili_browse.last_browse_ts = 1_700_000_000

                    browse_calls = 0

                    async def _failed_browse(topic: str, *, limit: int = 5) -> None:
                        del topic, limit
                        nonlocal browse_calls
                        browse_calls += 1
                        return None

                    assert brain._video_watcher_skill is not None
                    brain._video_watcher_skill.browse_by_topic = _failed_browse
                    failed_ts = 1_700_001_000
                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(now_ts=failed_ts, force=True)
                    )
                    self.assertEqual(browse_calls, 1)
                    self.assertEqual(brain.runtime_ctx.bili_browse.last_browse_ts, 1_700_000_000)
                    self.assertEqual(
                        brain.runtime_ctx.bili_browse.failure_until_ts, failed_ts + 900
                    )
                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(now_ts=failed_ts + 600, force=True)
                    )
                    self.assertEqual(browse_calls, 1)

                    cfg.enable_auto_learning_loop = False
                    await brain.start_background_services()
                    learning_loop_task = brain.runtime_ctx.learning_loop_task
                    self.assertIsNotNone(learning_loop_task)
                    assert learning_loop_task is not None
                    self.assertFalse(learning_loop_task.done())
            finally:
                if brain is not None:
                    await brain.shutdown()
                clear_readonly_tree(root)

    async def test_auto_browse_budget_precheck_and_midflight_budget_blocked(self) -> None:
        from core.token_budget import BudgetPriority, BudgetRequest, BudgetUsage
        from skills.video_watcher.protocols import BrowseOutcome, BrowseStatus

        handler, counters = _make_auto_browse_handler()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain: BotBrain | None = None
            try:
                cfg, brain, _sealed = self._build_env_and_brain(
                    root,
                    extra_env=(
                        "TOKEN_BUDGET_DAILY_LIMIT=5000\n"
                        "TOKEN_BUDGET_OWNER_RESERVE=1000\n"
                        "TOKEN_BUDGET_INPUT_RESERVE=2000\n"
                        "TOKEN_BUDGET_MAX_CALL_RESERVATION=4000\n"
                    ),
                )
                async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
                    self._attach_watcher(cfg, brain, http_client)
                    cfg.enable_bili_auto_browse = True

                    # 1) 预算在前置预检阶段已不足：零 B 站请求、不推进 cursor、不冷却兴趣、不进 900s 失败退避
                    dec = brain.llm.token_budget.reserve(
                        BudgetRequest(
                            claim_id="bili.exhaust.bg",
                            task_type="chat",
                            priority=BudgetPriority.GROUP,
                            is_owner_dm=False,
                            reserved_tokens=3000,
                        )
                    )
                    self.assertTrue(dec.allowed)
                    brain.llm.token_budget.settle(
                        dec.claim_id,
                        BudgetUsage(input_tokens=2500, output_tokens=500),
                    )
                    cursor_before = (
                        brain._learning_scheduler._runtime_ctx.bili_browse.interest_cursor
                    )
                    with self.assertLogs("muai.bili.scheduler", level="INFO") as pre_logs:
                        res = await brain.run_bili_auto_browse_tick(
                            now_ts=1_700_000_000, local_hour=14
                        )
                    self.assertIsNone(res)
                    self.assertEqual(counters["search_calls"], 0)
                    self.assertEqual(
                        brain._learning_scheduler._runtime_ctx.bili_browse.interest_cursor,
                        cursor_before,
                    )
                    self.assertEqual(brain._learning_scheduler._bili_interest_cooldowns, {})
                    self.assertEqual(brain.runtime_ctx.bili_browse.failure_until_ts, 0)
                    self.assertIn("前置预检", "\n".join(pre_logs.output))

                    # 2) 拉取期间并发耗尽导致后置返回 BUDGET_BLOCKED：回滚 cursor 与冷却、不打 WARN、不进失败退避
                    cfg.token_budget_daily_limit = 50000

                    async def _midflight_budget_blocked(
                        topic: str, *, limit: int = 5
                    ) -> BrowseOutcome:
                        del topic, limit
                        return BrowseOutcome(
                            BrowseStatus.BUDGET_BLOCKED,
                            error_category="budget_blocked_background",
                        )

                    assert brain._video_watcher_skill is not None
                    brain._video_watcher_skill.browse_once = _midflight_budget_blocked
                    with self.assertLogs("muai.bili.scheduler", level="INFO") as post_logs:
                        res2 = await brain.run_bili_auto_browse_tick(
                            now_ts=1_700_000_100, local_hour=14
                        )
                    self.assertIsNone(res2)
                    self.assertEqual(
                        brain._learning_scheduler._runtime_ctx.bili_browse.interest_cursor,
                        cursor_before,
                    )
                    self.assertEqual(brain._learning_scheduler._bili_interest_cooldowns, {})
                    self.assertEqual(brain.runtime_ctx.bili_browse.failure_until_ts, 0)
                    self.assertFalse(any("WARNING" in line for line in post_logs.output))
                    self.assertIn("不进入失败退避", "\n".join(post_logs.output))
            finally:
                if brain is not None:
                    await brain.shutdown()
                clear_readonly_tree(root)


if __name__ == "__main__":
    unittest.main()
