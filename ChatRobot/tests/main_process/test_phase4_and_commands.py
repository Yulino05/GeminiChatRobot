"""v0.5.0 Track B Phase 4（低频自主只读刷 B 站）与 Phase 5（指令权限收紧、动态白名单与 B 站 QQ 侧指令）离线 Mock 单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

import httpx

import tests  # noqa: F401
from adapters.bilibili import BilibiliAdapter
from core.brain import BotBrain
from core.commands import CommandContext
from core.config import Settings
from integrations.bilibili import BiliAuthManager, BilibiliClient, BiliCredentials
from skills.video_watcher import VideoWatcherReader, VideoWatcherSkill
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    seal_fixture_instance,
)


class TestPhase4AutoBrowseAndPhase5Commands(unittest.IsolatedAsyncioTestCase):
    def _build_env_and_brain(
        self,
        root: Path,
        *,
        extra_env: str = "",
    ) -> tuple[Settings, BotBrain, Any]:
        env_path = root / ".env"
        env_path.write_text(
            "# 顶部注释保留测试\n"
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

    async def test_phase4_auto_browse_gates_dedup_and_zero_writes(self) -> None:
        search_calls = 0
        post_calls = 0

        def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal search_calls, post_calls
            url_str = str(request.url)
            if "/x/v2/reply/add" in url_str:
                post_calls += 1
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
                search_calls += 1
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

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain: BotBrain | None = None
            try:
                cfg, brain, _sealed = self._build_env_and_brain(
                    root,
                    extra_env="ENABLE_BILI_AUTO_BROWSE=false\nBILI_AUTO_BROWSE_INTERVAL_HOURS=3.0\n",
                )
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(_handler)
                ) as http_client:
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
                    # 写入一条高分兴趣与一条已看缓存
                    brain.memory.interests.upsert_interest(
                        topic="星际公民",
                        score=80.0,
                        origin_type="group_chat",
                    )
                    brain.memory.assets.save_media_cache(
                        "video:bili:BV1SEEN000001",
                        {"bvid": "BV1SEEN000001", "title": "已经看过的视频"},
                    )

                    # 设定模拟启动时间，先验证启动宽限期内非强制浏览不触发，再在宽限期满时刻（1_700_000_000）执行原有门禁验证
                    brain._learning_scheduler._started_at_ts = (
                        1_700_000_000 - cfg.bili_auto_browse_startup_grace_seconds
                    )
                    cfg.enable_bili_auto_browse = True
                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(
                            now_ts=brain._learning_scheduler._started_at_ts + 60,
                            local_hour=10,
                        )
                    )
                    self.assertEqual(search_calls, 0)
                    cfg.enable_bili_auto_browse = False

                    # 1. 开关关闭 -> 0 搜索调用
                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(now_ts=1_700_000_000, local_hour=14)
                    )
                    self.assertEqual(search_calls, 0)

                    # 2. 开启开关但处于休眠时段（03:00）-> 跳过
                    cfg.enable_bili_auto_browse = True
                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(now_ts=1_700_000_000, local_hour=3)
                    )
                    self.assertEqual(search_calls, 0)

                    # 3. 低精力（刚更新，energy=25）-> 跳过
                    st = brain.state_engine.get_state()
                    st.energy = 25.0
                    st.last_active_ts = 1_700_000_000
                    st.updated_at = 1_700_000_000
                    brain.state_engine.save_state(st)
                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(now_ts=1_700_000_000, local_hour=14)
                    )
                    self.assertEqual(search_calls, 0)

                    # 3b. 清晨出休眠时段：昨夜快照仍为休眠/低精力，先 advance_time 结算自然恢复后正常放行
                    st = brain.state_engine.get_state()
                    st.energy = 30.0
                    st.activity_mode = "休眠"
                    st.last_active_ts = 1_700_000_000 - 8 * 3600
                    st.updated_at = 1_700_000_000 - 8 * 3600
                    brain.state_engine.save_state(st)

                    # 4. 正常恢复 + 清醒时段 -> 跳过已看 BV1SEEN000001，读取 BV1NEW000002 并入库 watched_video
                    report = await brain.run_bili_auto_browse_tick(
                        now_ts=1_700_000_000, local_hour=10
                    )
                    self.assertIsNotNone(report)
                    assert report is not None
                    self.assertEqual(report.source_id, "BV1NEW000002")
                    self.assertEqual(search_calls, 1)
                    self.assertEqual(post_calls, 0)
                    self.assertIsNotNone(
                        brain.memory.assets.get_media_cache("video:bili:BV1NEW000002")
                    )
                    self.assertEqual(
                        brain.memory.timeline.count_events(event_types=("watched_video",)),
                        1,
                    )

                    # 5. 间隔未到不重复刷
                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(now_ts=1_700_000_600, local_hour=14)
                    )
                    self.assertEqual(search_calls, 1)

                    # 5b. 失败不推进正常周期，并进入独立 15 分钟退避
                    browse_calls = 0

                    async def _failed_browse(topic: str, *, limit: int = 5) -> None:
                        nonlocal browse_calls
                        browse_calls += 1
                        return None

                    brain._video_watcher_skill.browse_by_topic = _failed_browse
                    failed_ts = 1_700_001_000
                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(now_ts=failed_ts, force=True)
                    )
                    self.assertEqual(browse_calls, 1)
                    self.assertEqual(brain._last_bili_browse_ts, 1_700_000_000)
                    self.assertEqual(brain._bili_browse_failure_until_ts, failed_ts + 900)
                    self.assertIsNone(
                        await brain.run_bili_auto_browse_tick(now_ts=failed_ts + 600, force=True)
                    )
                    self.assertEqual(browse_calls, 1)

                    # 6. 即使关闭 ENABLE_AUTO_LEARNING_LOOP，start_background_services 仍会挂载后台调度循环
                    cfg.enable_auto_learning_loop = False
                    await brain.start_background_services()
                    learning_loop_task = brain._learning_loop_task
                    self.assertIsNotNone(learning_loop_task)
                    assert learning_loop_task is not None
                    self.assertFalse(learning_loop_task.done())
            finally:
                if brain is not None:
                    await brain.shutdown()
                clear_readonly_tree(root)

    async def test_phase5_permissions_dynamic_env_whitelists_and_bili_commands(self) -> None:
        def _handler(request: httpx.Request) -> httpx.Response:
            url_str = str(request.url)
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
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "result": [
                                {
                                    "bvid": "BV1SRCH00001",
                                    "title": "搜索测试视频",
                                    "author": "测试UP",
                                    "duration": "5:00",
                                    "description": "demo",
                                }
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
                            "bvid": "BV1SRCH00001",
                            "aid": 666777,
                            "cid": 888999,
                            "title": "搜索测试视频",
                            "owner": {"name": "测试UP"},
                            "desc": "测试视频简介。",
                            "duration": 300,
                        },
                    },
                )
            return httpx.Response(200, json={"code": 0, "data": {}})

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain: BotBrain | None = None
            replies: list[str] = []
            owner_dms: list[str] = []

            async def _send_text(**kwargs: Any) -> int:
                replies.append(str(kwargs.get("text", "")))
                return len(replies)

            async def _fake_notify_owners(text: str) -> bool:
                owner_dms.append(text)
                return True

            try:
                cfg, brain, _sealed = self._build_env_and_brain(root)
                brain.commands._notify_owners_text = _fake_notify_owners
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(_handler)
                ) as http_client:
                    auth = BiliAuthManager(cfg.bili_credentials_path)
                    auth.save_credentials(
                        BiliCredentials(
                            sessdata="SECRET_SESS", bili_jct="SECRET_CSRF", dede_user_id="888999"
                        )
                    )
                    bili_client = BilibiliClient(auth=auth, http_client=http_client)
                    reader = VideoWatcherReader(
                        client=bili_client,
                        assets=brain.memory.assets,
                        timeline=brain.memory.timeline,
                    )
                    vw_skill = VideoWatcherSkill(
                        cfg=cfg,
                        memory=brain.memory,
                        http_client=http_client,
                        reader=reader,
                    )
                    brain._video_watcher_skill = vw_skill
                    brain.skills._skills = [
                        s for s in brain.skills._skills if s.name != "video_watcher"
                    ]
                    brain.skills.register(vw_skill)

                    bili_adapter = BilibiliAdapter(
                        cfg,
                        brain,
                        client=bili_client,
                        auth=auth,
                        video_reader=reader,
                        send_delay_range=(0.0, 0.0),
                    )
                    brain.register_adapter(bili_adapter)

                    def _ctx(
                        text: str,
                        *,
                        uid: str = "qq:user:20001",
                        is_private: bool = False,
                        is_public: bool = False,
                        at_uids: list[str] | None = None,
                    ) -> CommandContext:
                        return CommandContext(
                            session_id=("qq:dm:10001" if is_private else "qq:group:100001"),
                            target_id=("10001" if is_private else "100001"),
                            user_id=uid,
                            self_id="qq:user:99999",
                            message_id=200,
                            nickname="测试员",
                            text=text,
                            at_user_ids=at_uids or [],
                            is_private=is_private,
                            is_at_bot=True,
                            is_public_channel=is_public,
                            send_text=_send_text,
                        )

                    # 1. 权限收紧：普通群友调用 /学梗 /记住 /关系 /看档案 均被拦截
                    for restricted in (
                        "暮暮 /学梗 新梗 含义",
                        "暮暮 /记住 备注内容",
                        "暮暮 /关系 @A @B 搭档",
                        "暮暮 /看档案",
                    ):
                        self.assertTrue(
                            await brain.commands.handle(
                                _ctx(restricted, uid="qq:user:20001", at_uids=["qq:user:20002"])
                            )
                        )
                        self.assertIn("管理员", replies[-1])

                    # 管理员可正常使用上述 4 项
                    self.assertTrue(
                        await brain.commands.handle(
                            _ctx("暮暮 /学梗 梗A 意思A", uid="qq:user:10001")
                        )
                    )
                    self.assertIn("学会新梗", replies[-1])
                    self.assertTrue(
                        await brain.commands.handle(_ctx("暮暮 /记住 好人", uid="qq:user:10001"))
                    )
                    self.assertIn("记在小本本", replies[-1])
                    self.assertTrue(
                        await brain.commands.handle(_ctx("暮暮 /看档案", uid="qq:user:10001"))
                    )
                    self.assertIn("好人", replies[-1])

                    # 2. 动态白名单与友军指令（原子更新 .env、保留注释与 API Key、即时热重载）
                    self.assertTrue(
                        await brain.commands.handle(_ctx("暮暮 /加群 200002", uid="qq:user:10001"))
                    )
                    self.assertIn("qq:group:200002", cfg.allowed_groups)
                    self.assertTrue(
                        await brain.commands.handle(_ctx("暮暮 /删群 200002", uid="qq:user:10001"))
                    )
                    self.assertNotIn("qq:group:200002", cfg.allowed_groups)

                    self.assertTrue(
                        await brain.commands.handle(
                            _ctx("暮暮 /加私聊 300003", uid="qq:user:10001")
                        )
                    )
                    self.assertIn("qq:user:300003", cfg.allowed_private_users)
                    self.assertTrue(
                        await brain.commands.handle(
                            _ctx("暮暮 /删私聊 300003", uid="qq:user:10001")
                        )
                    )
                    self.assertNotIn("qq:user:300003", cfg.allowed_private_users)

                    self.assertTrue(
                        await brain.commands.handle(
                            _ctx("暮暮 /加友军", uid="qq:user:10001", at_uids=["qq:user:888888"])
                        )
                    )
                    self.assertIn("qq:user:888888", cfg.bot_peer_users)
                    self.assertTrue(
                        await brain.commands.handle(_ctx("暮暮 /看白名单", uid="qq:user:10001"))
                    )
                    self.assertIn("888888", replies[-1])
                    self.assertNotIn("SECRET_KEY_MUST_NOT_LEAK", replies[-1])
                    self.assertTrue(
                        await brain.commands.handle(
                            _ctx("暮暮 /删友军 888888", uid="qq:user:10001")
                        )
                    )
                    self.assertNotIn("qq:user:888888", cfg.bot_peer_users)

                    env_after = cfg.env_path.read_text(encoding="utf-8")
                    self.assertIn("# 顶部注释保留测试", env_after)
                    self.assertIn("GEMINI_API_KEY=SECRET_KEY_MUST_NOT_LEAK", env_after)

                    # 3. QQ 侧 B 站普通指令：/搜B站、/看视频（普通用户可用；公开渠道不可用）
                    self.assertTrue(
                        await brain.commands.handle(_ctx("暮暮 /搜B站 星际", uid="qq:user:20001"))
                    )
                    self.assertIn("搜索测试视频", replies[-1])
                    self.assertTrue(
                        await brain.commands.handle(
                            _ctx("暮暮 /看视频 BV1SRCH00001", uid="qq:user:20001")
                        )
                    )
                    self.assertIn("测试视频简介", replies[-1])

                    # 公开渠道（B站评论区）绝不暴露任何斜杠指令（含普通指令 /帮助、/搜B站、/投喂 等）
                    for pub_cmd in (
                        "暮暮 /帮助",
                        "暮暮 /搜B站 星际",
                        "暮暮 /投喂 小鱼干",
                        "暮暮 /更新日志",
                    ):
                        self.assertFalse(
                            await brain.commands.handle(
                                _ctx(pub_cmd, uid="qq:user:20001", is_public=True)
                            )
                        )

                    # 4. QQ 侧 B 站管理员指令：状态/演练模式/只读/恢复/白名单/刷一下
                    self.assertTrue(
                        await brain.commands.handle(_ctx("暮暮 /B站状态", uid="qq:user:10001"))
                    )
                    self.assertIn("UID=888999", replies[-1])
                    self.assertIn("风控内核：shadow", replies[-1])
                    self.assertIn("今日核心配额 已用 0/15", replies[-1])
                    self.assertNotIn("SECRET_SESS", replies[-1])

                    self.assertTrue(
                        await brain.commands.handle(
                            _ctx("暮暮 /B站演练模式 关", uid="qq:user:10001")
                        )
                    )
                    self.assertFalse(cfg.bili_dry_run)
                    self.assertTrue(
                        await brain.commands.handle(
                            _ctx("暮暮 /B站演练模式 开", uid="qq:user:10001")
                        )
                    )
                    self.assertTrue(cfg.bili_dry_run)

                    # 热切 RISK_KERNEL_MODE=active 后，/B站只读 与 /B站恢复 同步读写持久化运行态并镜像 circuit_breaker
                    cfg.update_env_key("RISK_KERNEL_MODE", "active")
                    self.assertEqual(cfg.risk_kernel_mode, "active")
                    self.assertTrue(
                        await brain.commands.handle(_ctx("暮暮 /B站只读", uid="qq:user:10001"))
                    )
                    self.assertTrue(bili_adapter.circuit_breaker.is_open())
                    persisted_trip = brain.memory.runtime_state.get_state(
                        "bilibili:feed:risk_global"
                    )
                    self.assertIsNotNone(persisted_trip)
                    assert persisted_trip is not None
                    self.assertGreater(persisted_trip.breaker_open_until_ts, 0)
                    self.assertEqual(persisted_trip.last_trip_reason, "admin_manual_readonly")

                    self.assertTrue(
                        await brain.commands.handle(_ctx("暮暮 /B站状态", uid="qq:user:10001"))
                    )
                    self.assertIn("风控内核：active", replies[-1])
                    self.assertIn("熔断只读中（剩余", replies[-1])

                    self.assertTrue(
                        await brain.commands.handle(_ctx("暮暮 /B站恢复", uid="qq:user:10001"))
                    )
                    self.assertFalse(bili_adapter.circuit_breaker.is_open())
                    persisted_reset = brain.memory.runtime_state.get_state(
                        "bilibili:feed:risk_global"
                    )
                    assert persisted_reset is not None
                    self.assertEqual(persisted_reset.breaker_open_until_ts, 0)

                    self.assertTrue(
                        await brain.commands.handle(
                            _ctx("暮暮 /加演练模式B站视频 BV1TEST00001", uid="qq:user:10001")
                        )
                    )
                    self.assertIn("BV1TEST00001", cfg.bili_allowed_video_oids)
                    self.assertTrue(
                        await brain.commands.handle(
                            _ctx("暮暮 /删演练模式B站视频 BV1TEST00001", uid="qq:user:10001")
                        )
                    )
                    self.assertNotIn("BV1TEST00001", cfg.bili_allowed_video_oids)

                    self.assertTrue(
                        await brain.commands.handle(
                            _ctx("暮暮 /加B站用户 100000001", uid="qq:user:10001")
                        )
                    )
                    self.assertIn("100000001", cfg.bili_allowed_user_mids)
                    self.assertTrue(
                        await brain.commands.handle(
                            _ctx("暮暮 /删B站用户 100000001", uid="qq:user:10001")
                        )
                    )
                    self.assertNotIn("100000001", cfg.bili_allowed_user_mids)

                    # /B站刷一下：群内触发时将视频直链私聊发给主公，不直接贴到群里
                    brain.memory.interests.upsert_interest(
                        topic="测试", score=80.0, origin_type="group_chat"
                    )
                    # 清掉前面 /看视频 写入的缓存以触发新视频浏览
                    with brain.memory.db.lock, brain.memory.db.conn:
                        brain.memory.db.conn.execute("DELETE FROM media_cache")
                    self.assertTrue(
                        await brain.commands.handle(_ctx("暮暮 /B站刷一下", uid="qq:user:10001"))
                    )
                    self.assertEqual(len(owner_dms), 1)
                    self.assertIn("https://www.bilibili.com/video/BV1SRCH00001", owner_dms[0])
            finally:
                if brain is not None:
                    await brain.shutdown()
                clear_readonly_tree(root)


if __name__ == "__main__":
    unittest.main()
