"""斜杠指令权限收紧、动态白名单与 B 站 QQ 侧指令离线集成测试。"""

from __future__ import annotations

import tempfile
import unittest
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

import tests  # noqa: F401
from adapters.bilibili import BilibiliAdapter
from core.brain import BotBrain
from core.commands import CommandContext
from core.config import Settings
from core.memory.runtime_state_store import ScopeRuntimeState, make_risk_global_session_id
from core.persona.affect_flavors import (
    ActiveFlavor,
    FlavorKind,
    FlavorPolarity,
    FlavorStateSnapshot,
)
from integrations.bilibili import BiliAuthManager, BilibiliClient, BiliCredentials
from skills.video_watcher import VideoWatcherReader, VideoWatcherSkill
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    seal_fixture_instance,
)


def _bili_search_handler(request: httpx.Request) -> httpx.Response:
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


@dataclass
class _CommandsHarness:
    cfg: Settings
    brain: BotBrain
    bili_adapter: BilibiliAdapter
    replies: list[str]
    owner_dms: list[str]

    def ctx(
        self,
        text: str,
        *,
        uid: str = "qq:user:20001",
        is_private: bool = False,
        is_public: bool = False,
        at_uids: list[str] | None = None,
    ) -> CommandContext:
        async def _send_text(**kwargs: Any) -> int:
            self.replies.append(str(kwargs.get("text", "")))
            return len(self.replies)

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


class TestCommands(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def _commands_harness(self) -> AsyncIterator[_CommandsHarness]:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain: BotBrain | None = None
            replies: list[str] = []
            owner_dms: list[str] = []

            async def _fake_notify_owners(text: str) -> bool:
                owner_dms.append(text)
                return True

            try:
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
                    "BILI_ALLOWED_USER_MIDS=\n",
                    encoding="utf-8",
                )
                cl_path = root / "UPDATELOG.md"
                cl_path.write_text("## v0.4.3 | 2026-12-25 | 测试\n- ok\n", encoding="utf-8")
                inst_dir = root / "instances"
                seal_fixture_instance(inst_dir)

                cfg = Settings(
                    env_path=env_path,
                    runtime_dir=root / "runtime",
                    knowledge_db_path=root / "knowledge.db",
                    changelog_path=cl_path,
                    personas_dir=FIXTURE_PERSONAS_DIR,
                    instances_dir=inst_dir,
                    active_instance_id=FIXTURE_INSTANCE_ID,
                )
                brain = BotBrain(cfg)
                brain.commands._notify_owners_text = _fake_notify_owners

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(_bili_search_handler)
                ) as http_client:
                    auth = BiliAuthManager(cfg.bili_credentials_path)
                    auth.save_credentials(
                        BiliCredentials(
                            sessdata="SECRET_SESS",
                            bili_jct="SECRET_CSRF",
                            dede_user_id="888999",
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
                    yield _CommandsHarness(
                        cfg=cfg,
                        brain=brain,
                        bili_adapter=bili_adapter,
                        replies=replies,
                        owner_dms=owner_dms,
                    )
            finally:
                if brain is not None:
                    await brain.shutdown()
                clear_readonly_tree(root)

    async def test_restricted_commands_require_admin_and_succeed_for_owner(self) -> None:
        async with self._commands_harness() as harness:
            for restricted in (
                "暮暮 /帮助 管理",
                "暮暮 /梗 学 新梗 含义",
                "暮暮 /梗 忘 新梗",
                "暮暮 /记住 备注内容",
                "暮暮 /档案",
                "暮暮 /档案 记 备注内容",
                "暮暮 /档案 关系 @A @B 搭档",
                "暮暮 /白名单",
                "暮暮 /b站",
            ):
                self.assertTrue(
                    await harness.brain.commands.handle(
                        harness.ctx(restricted, uid="qq:user:20001", at_uids=["qq:user:20002"])
                    )
                )
                self.assertIn("管理员", harness.replies[-1])

            # 普通用户可直接 /梗 查看词典，以及使用精简 /帮助（不含管理员指令全量列表）
            self.assertTrue(
                await harness.brain.commands.handle(harness.ctx("暮暮 /帮助", uid="qq:user:20001"))
            )
            self.assertIn("/梗", harness.replies[-1])
            self.assertNotIn("/白名单", harness.replies[-1])
            self.assertNotIn("/帮助 管理", harness.replies[-1])

            # 管理员 /帮助 仅附一行入口提示，/帮助 管理 才展开分级运维菜单
            self.assertTrue(
                await harness.brain.commands.handle(harness.ctx("暮暮 /帮助", uid="qq:user:10001"))
            )
            self.assertIn("/帮助 管理", harness.replies[-1])
            self.assertNotIn("/白名单", harness.replies[-1])
            self.assertTrue(
                await harness.brain.commands.handle(
                    harness.ctx("暮暮 /帮助 管理", uid="qq:user:10001")
                )
            )
            for expected_entry in (
                "/静音",
                "/状态",
                "/档案",
                "/记住",
                "/白名单",
                "/b站",
                "/主人记忆",
                "/记忆 待审|通过|拒绝",
            ):
                self.assertIn(expected_entry, harness.replies[-1])
            for shortcut_alias in ("/记忆待审", "/记忆通过", "/记忆拒绝"):
                self.assertNotIn(shortcut_alias, harness.replies[-1])

            # 管理员操作 /梗 学 & /梗 忘 & /记住 & /档案
            self.assertTrue(
                await harness.brain.commands.handle(
                    harness.ctx("暮暮 /梗 学 梗A 意思A", uid="qq:user:10001")
                )
            )
            self.assertIn("学会新梗", harness.replies[-1])
            self.assertTrue(
                await harness.brain.commands.handle(harness.ctx("暮暮 /梗", uid="qq:user:20001"))
            )
            self.assertIn("梗A", harness.replies[-1])
            self.assertTrue(
                await harness.brain.commands.handle(
                    harness.ctx("暮暮 /梗 忘 梗A", uid="qq:user:10001")
                )
            )
            self.assertIn("已忘记本会话的热梗", harness.replies[-1])

            self.assertTrue(
                await harness.brain.commands.handle(
                    harness.ctx("暮暮 /记住 好人", uid="qq:user:10001")
                )
            )
            self.assertIn("记在小本本", harness.replies[-1])
            self.assertTrue(
                await harness.brain.commands.handle(harness.ctx("暮暮 /档案", uid="qq:user:10001"))
            )
            self.assertIn("好人", harness.replies[-1])
            self.assertTrue(
                await harness.brain.commands.handle(
                    harness.ctx("暮暮 /档案 忘", uid="qq:user:10001")
                )
            )
            self.assertIn("已忘记", harness.replies[-1])

            # 已砍掉的旧命令与冗余别名不再被路由命中
            for removed_cmd in (
                "暮暮 /记更新 主题 | 要点",
                "暮暮 /查梗 关键词",
                "暮暮 /喂食 小鱼干",
                "暮暮 /详细状态",
                "暮暮 /看档案",
                "暮暮 /看梗",
                "暮暮 /看白名单",
                "暮暮 /B站状态",
                "暮暮 /加演练模式B站视频 BV1TEST00001",
                "暮暮 /加B站用户 100000001",
                "暮暮 /记主人 测试",
                "暮暮 /看主人记忆",
            ):
                self.assertFalse(
                    await harness.brain.commands.handle(
                        harness.ctx(removed_cmd, uid="qq:user:10001")
                    ),
                    f"已移除旧指令不应再命中: {removed_cmd}",
                )

    async def test_dynamic_whitelist_and_peer_commands_preserve_env_comments_and_secrets(
        self,
    ) -> None:
        async with self._commands_harness() as harness:
            commands = harness.brain.commands
            cfg = harness.cfg

            self.assertTrue(
                await commands.handle(harness.ctx("暮暮 /白名单 加群 200002", uid="qq:user:10001"))
            )
            self.assertIn("qq:group:200002", cfg.allowed_groups)
            self.assertTrue(
                await commands.handle(harness.ctx("暮暮 /白名单 删群 200002", uid="qq:user:10001"))
            )
            self.assertNotIn("qq:group:200002", cfg.allowed_groups)

            self.assertTrue(
                await commands.handle(
                    harness.ctx("暮暮 /白名单 加私聊 300003", uid="qq:user:10001")
                )
            )
            self.assertIn("qq:user:300003", cfg.allowed_private_users)
            self.assertTrue(
                await commands.handle(
                    harness.ctx("暮暮 /白名单 删私聊 300003", uid="qq:user:10001")
                )
            )
            self.assertNotIn("qq:user:300003", cfg.allowed_private_users)

            self.assertTrue(
                await commands.handle(
                    harness.ctx(
                        "暮暮 /白名单 加友军", uid="qq:user:10001", at_uids=["qq:user:888888"]
                    )
                )
            )
            self.assertIn("qq:user:888888", cfg.bot_peer_users)
            self.assertTrue(await commands.handle(harness.ctx("暮暮 /白名单", uid="qq:user:10001")))
            self.assertIn("888888", harness.replies[-1])
            self.assertNotIn("SECRET_KEY_MUST_NOT_LEAK", harness.replies[-1])
            self.assertTrue(
                await commands.handle(
                    harness.ctx("暮暮 /白名单 删友军 888888", uid="qq:user:10001")
                )
            )
            self.assertNotIn("qq:user:888888", cfg.bot_peer_users)

            env_after = cfg.env_path.read_text(encoding="utf-8")
            self.assertIn("# 顶部注释保留测试", env_after)
            self.assertIn("GEMINI_API_KEY=SECRET_KEY_MUST_NOT_LEAK", env_after)

    async def test_bili_user_commands_work_in_qq_and_public_channel_blocks_slash_commands(
        self,
    ) -> None:
        async with self._commands_harness() as harness:
            commands = harness.brain.commands
            self.assertTrue(
                await commands.handle(harness.ctx("暮暮 /搜B站 星际", uid="qq:user:20001"))
            )
            self.assertIn("搜索测试视频", harness.replies[-1])
            self.assertTrue(
                await commands.handle(harness.ctx("暮暮 /看视频 BV1SRCH00001", uid="qq:user:20001"))
            )
            self.assertIn("测试视频简介", harness.replies[-1])

            for pub_cmd in (
                "暮暮 /帮助",
                "暮暮 /搜B站 星际",
                "暮暮 /投喂 小鱼干",
                "暮暮 /更新日志",
                "暮暮 /b站 状态",
                "暮暮 /白名单",
            ):
                self.assertFalse(
                    await commands.handle(harness.ctx(pub_cmd, uid="qq:user:20001", is_public=True))
                )

    async def test_bili_admin_commands_manage_status_readonly_and_manual_browse(
        self,
    ) -> None:
        async with self._commands_harness() as harness:
            commands = harness.brain.commands
            cfg = harness.cfg

            # /B站 与 /b站 均不区分大小写，无参默认看状态
            self.assertTrue(await commands.handle(harness.ctx("暮暮 /B站", uid="qq:user:10001")))
            self.assertIn("UID=888999", harness.replies[-1])
            self.assertIn("风控内核：核心", harness.replies[-1])
            self.assertIn("今日核心配额 已用 0/15", harness.replies[-1])
            self.assertNotIn("SECRET_SESS", harness.replies[-1])

            self.assertTrue(
                await commands.handle(harness.ctx("暮暮 /b站 演练 关", uid="qq:user:10001"))
            )
            self.assertFalse(cfg.bili_dry_run)
            self.assertTrue(
                await commands.handle(harness.ctx("暮暮 /B站 演练 开", uid="qq:user:10001"))
            )
            self.assertTrue(cfg.bili_dry_run)

            self.assertTrue(
                await commands.handle(harness.ctx("暮暮 /b站 只读", uid="qq:user:10001"))
            )
            self.assertTrue(harness.bili_adapter.circuit_breaker.is_open())
            persisted_trip = harness.brain.memory.runtime_state.get_state(
                "bilibili:feed:risk_global"
            )
            self.assertIsNotNone(persisted_trip)
            assert persisted_trip is not None
            self.assertGreater(persisted_trip.breaker_open_until_ts, 0)
            self.assertEqual(persisted_trip.last_trip_reason, "admin_manual_readonly")

            self.assertTrue(
                await commands.handle(harness.ctx("暮暮 /b站 状态", uid="qq:user:10001"))
            )
            self.assertIn("风控内核：核心", harness.replies[-1])
            self.assertIn("熔断只读中（剩余", harness.replies[-1])

            self.assertTrue(
                await commands.handle(harness.ctx("暮暮 /b站 恢复", uid="qq:user:10001"))
            )
            self.assertFalse(harness.bili_adapter.circuit_breaker.is_open())
            persisted_reset = harness.brain.memory.runtime_state.get_state(
                "bilibili:feed:risk_global"
            )
            assert persisted_reset is not None
            self.assertEqual(persisted_reset.breaker_open_until_ts, 0)

            harness.brain.memory.interests.upsert_interest(
                topic="测试", score=80.0, origin_type="group_chat"
            )
            self.assertTrue(await commands.handle(harness.ctx("暮暮 /b站 刷", uid="qq:user:10001")))
            self.assertEqual(len(harness.owner_dms), 1)
            self.assertIn("https://www.bilibili.com/video/BV1SRCH00001", harness.owner_dms[0])

    async def test_owner_dm_dashboard_five_sections_and_strict_zero_sql_rejection(self) -> None:
        async with self._commands_harness() as harness:
            brain = harness.brain
            commands = brain.commands
            now_ts = int(brain.state_engine.get_state().updated_at or 1_750_000_000)

            # Seed owner DM affect flavor, prospective note, needs_approval & pending candidates, and public risk state
            brain.state_engine.save_affect_flavors(
                FlavorStateSnapshot(
                    active=(
                        ActiveFlavor(
                            flavor_id="warm_cozy",
                            kind=FlavorKind.TIDAL,
                            polarity=FlavorPolarity.POSITIVE,
                            stage="active",
                            target_scope="owner",
                            started_at=now_ts,
                            updated_at=now_ts,
                            expires_at=now_ts + 3600,
                            tau_seconds=1900.0,
                            intensity=0.58,
                        ),
                    ),
                    last_turn_closed_cleanly=True,
                    last_closed_at=now_ts,
                    silence_anchor_ts=now_ts,
                )
            )
            brain.memory.living.add_prospective_note(
                "qq:dm:10001",
                "记得提醒主人明天下午去拿快递",
                target_user_id="qq:user:10001",
                topic_hint="快递",
                ttl_seconds=86400,
                now_ts=now_ts,
            )
            cand1 = brain.memory.living.upsert_memory_candidate(
                "qq:dm:10001",
                "主人最近改喝低因拿铁",
                subject_user_id="qq:user:10001",
                category="preference",
                now_ts=now_ts,
            )
            assert cand1 is not None
            brain.memory.living.mark_candidate_needs_approval(cand1, now_ts=now_ts)
            brain.memory.living.upsert_memory_candidate(
                "qq:dm:10001",
                "主人周末打算整理书架",
                subject_user_id="qq:user:10001",
                category="fact",
                now_ts=now_ts,
            )
            brain.memory.runtime_state.save_state(
                ScopeRuntimeState(
                    session_id=make_risk_global_session_id("bilibili"),
                    consecutive_failures=1,
                    daily_quota_used=3,
                ),
                now_ts=now_ts,
            )

            # 1) Non-owner DM, group chat (INCLUDING owner in group!), and public channel MUST be rejected with 0 SQL queries
            traced_sql: list[str] = []
            brain.memory.db.conn.set_trace_callback(traced_sql.append)
            try:
                for cmd_text in ("/看板", "暮暮 /看板", "暮暮 /状态 看板", "/看板 extra"):
                    # Group chat as owner -> rejected with 0 SQL
                    traced_sql.clear()
                    handled = await commands.handle(
                        harness.ctx(cmd_text, uid="qq:user:10001", is_private=False)
                    )
                    self.assertTrue(handled)
                    self.assertIn("仅限主人在私聊", harness.replies[-1])
                    self.assertEqual(traced_sql, [], f"Owner in group ran SQL for {cmd_text}")

                    # Non-owner DM -> rejected with 0 SQL
                    traced_sql.clear()
                    handled = await commands.handle(
                        harness.ctx(cmd_text, uid="qq:user:20001", is_private=True)
                    )
                    self.assertTrue(handled)
                    self.assertIn("仅限主人在私聊", harness.replies[-1])
                    self.assertEqual(traced_sql, [], f"Non-owner DM ran SQL for {cmd_text}")

                    # Public channel -> ignored with 0 SQL
                    traced_sql.clear()
                    handled = await commands.handle(
                        harness.ctx(cmd_text, uid="qq:user:10001", is_private=False, is_public=True)
                    )
                    self.assertFalse(handled)
                    self.assertEqual(traced_sql, [], f"Public channel ran SQL for {cmd_text}")

                # Group chat /状态 as owner MUST NOT query dashboard private tables or render dashboard sections
                traced_sql.clear()
                self.assertTrue(
                    await commands.handle(
                        harness.ctx("暮暮 /状态", uid="qq:user:10001", is_private=False)
                    )
                )
                group_status_reply = harness.replies[-1]
                self.assertNotIn("【活跃情绪味道（8 维）】", group_status_reply)
                self.assertNotIn("【待跟进小纸条】", group_status_reply)
                self.assertNotIn("【记忆待审队列】", group_status_reply)
                joined_sql = "\n".join(traced_sql).lower()
                self.assertNotIn("prospective_notes", joined_sql)
                self.assertNotIn("memory_candidates", joined_sql)
                self.assertNotIn("affect_flavors_json", joined_sql)
            finally:
                brain.memory.db.conn.set_trace_callback(None)

            # 2) Owner DM /看板 MUST be strictly read-only (0 INSERT/UPDATE/DELETE/REPLACE SQL writes)
            owner_dashboard_sql: list[str] = []
            brain.memory.db.conn.set_trace_callback(owner_dashboard_sql.append)
            try:
                self.assertTrue(
                    await commands.handle(
                        harness.ctx("/看板", uid="qq:user:10001", is_private=True)
                    )
                )
            finally:
                brain.memory.db.conn.set_trace_callback(None)
            write_sql = [
                stmt
                for stmt in owner_dashboard_sql
                if stmt.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
            ]
            self.assertEqual(write_sql, [], f"/看板 must be strictly read-only, got: {write_sql}")

            # 3) Owner DM /看板, /状态 看板, /状态, /状态 详细 -> all 5 sections rendered without secret leaks
            for owner_cmd in ("/看板", "/状态 看板", "/状态", "/状态 详细"):
                self.assertTrue(
                    await commands.handle(
                        harness.ctx(owner_cmd, uid="qq:user:10001", is_private=True)
                    )
                )
                reply = harness.replies[-1]
                for header in (
                    "【情绪基调】",
                    "【活跃情绪味道（8 维）】",
                    "【待跟进小纸条】",
                    "【记忆待审队列】",
                    "【风控与运行治理】",
                ):
                    self.assertIn(header, reply, f"Missing {header} in {owner_cmd}")
                self.assertIn("安心 / 亲近依赖", reply)
                self.assertIn("已自然道别", reply)
                self.assertIn("记得提醒主人明天下午去拿快递", reply)
                self.assertIn("待主人审批：1 条", reply)
                self.assertIn("/记忆 待审", reply)
                self.assertIn("后台待巩固候选：1 条", reply)
                self.assertIn("今日公域配额已用 3", reply)
                self.assertIn("自适应思考", reply)
                self.assertIn("自动联网搜索", reply)
                for secret in ("SECRET_KEY_MUST_NOT_LEAK", "SECRET_SESS", "SECRET_CSRF"):
                    self.assertNotIn(secret, reply)

            # 4) Queue counts MUST NOT truncate at 100 or 200 and MUST filter invisible needs_approval rows with 0 SQL writes
            with brain.memory.db.lock, brain.memory.db.conn:
                brain.memory.db.conn.executemany(
                    """
                    INSERT INTO memory_candidates (
                        session_id, subject_user_id, category, content,
                        source_message_ids, source_memory_ids, evidence_count,
                        first_seen_at, last_seen_at, confidence, affect_intensity,
                        status, expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, '[]', '[]', 1, ?, ?, 0.5, 0.0, 'pending', NULL, ?, ?)
                    """,
                    [
                        (
                            "qq:dm:10001",
                            "qq:user:10001",
                            "fact",
                            f"待巩固测试候选项_{idx}",
                            now_ts,
                            now_ts,
                            now_ts,
                            now_ts,
                        )
                        for idx in range(205)
                    ],
                )
                # Seed 105 valid needs_approval rows (total 106 visible with initial cand1)
                brain.memory.db.conn.executemany(
                    """
                    INSERT INTO memory_candidates (
                        session_id, subject_user_id, category, content,
                        source_message_ids, source_memory_ids, evidence_count,
                        first_seen_at, last_seen_at, confidence, affect_intensity,
                        status, expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, '[]', '[]', 1, ?, ?, 0.8, 0.0, 'needs_approval', NULL, ?, ?)
                    """,
                    [
                        (
                            "qq:dm:10001",
                            "qq:user:10001",
                            "preference",
                            f"待审批有效候选项_{idx}",
                            now_ts,
                            now_ts,
                            now_ts,
                            now_ts,
                        )
                        for idx in range(105)
                    ],
                )
                # Seed 4 invisible needs_approval rows: expired, tombstoned, source-tombstoned, non-private
                brain.memory.db.conn.execute(
                    """
                    INSERT INTO memory_candidates (
                        session_id, subject_user_id, category, content,
                        source_message_ids, source_memory_ids, evidence_count,
                        first_seen_at, last_seen_at, confidence, affect_intensity,
                        status, expires_at, created_at, updated_at
                    ) VALUES ('qq:dm:10001', 'qq:user:10001', 'fact', '已过期审批项', '[]', '[]', 1, ?, ?, 0.8, 0.0, 'needs_approval', ?, ?, ?)
                    """,
                    (now_ts - 7200, now_ts - 7200, now_ts - 60, now_ts - 7200, now_ts - 7200),
                )
                tomb_cur = brain.memory.db.conn.execute(
                    """
                    INSERT INTO memory_candidates (
                        session_id, subject_user_id, category, content,
                        source_message_ids, source_memory_ids, evidence_count,
                        first_seen_at, last_seen_at, confidence, affect_intensity,
                        status, expires_at, created_at, updated_at
                    ) VALUES ('qq:dm:10001', 'qq:user:10001', 'fact', '已墓碑审批项', '[]', '[]', 1, ?, ?, 0.8, 0.0, 'needs_approval', NULL, ?, ?)
                    """,
                    (now_ts, now_ts, now_ts, now_ts),
                )
                tomb_cand_id = int(tomb_cur.lastrowid or 0)
                brain.memory.db.conn.execute(
                    """
                    INSERT INTO memory_candidates (
                        session_id, subject_user_id, category, content,
                        source_message_ids, source_memory_ids, evidence_count,
                        first_seen_at, last_seen_at, confidence, affect_intensity,
                        status, expires_at, created_at, updated_at
                    ) VALUES ('qq:dm:10001', 'qq:user:10001', 'fact', '来源已墓碑审批项', '[]', '[987654]', 1, ?, ?, 0.8, 0.0, 'needs_approval', NULL, ?, ?)
                    """,
                    (now_ts, now_ts, now_ts, now_ts),
                )
                brain.memory.db.conn.execute(
                    """
                    INSERT INTO memory_candidates (
                        session_id, subject_user_id, category, content,
                        source_message_ids, source_memory_ids, evidence_count,
                        first_seen_at, last_seen_at, confidence, affect_intensity,
                        status, expires_at, created_at, updated_at
                    ) VALUES ('bilibili:thread:999', 'bilibili:user:999', 'fact', '公域非私密审批项', '[]', '[]', 1, ?, ?, 0.8, 0.0, 'needs_approval', NULL, ?, ?)
                    """,
                    (now_ts, now_ts, now_ts, now_ts),
                )
            brain.memory.living.add_tombstone(
                "memory_candidates", str(tomb_cand_id), reason="test_tomb", now_ts=now_ts
            )
            brain.memory.living.add_tombstone(
                "deep_memories", "987654", reason="test_source_tomb", now_ts=now_ts
            )

            count_sql: list[str] = []
            brain.memory.db.conn.set_trace_callback(count_sql.append)
            try:
                self.assertTrue(
                    await commands.handle(
                        harness.ctx("/看板", uid="qq:user:10001", is_private=True)
                    )
                )
            finally:
                brain.memory.db.conn.set_trace_callback(None)
            count_write_sql = [
                stmt
                for stmt in count_sql
                if stmt.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
            ]
            self.assertEqual(count_write_sql, [])
            self.assertIn("待主人审批：106 条", harness.replies[-1])
            self.assertIn("后台待巩固候选：206 条", harness.replies[-1])


if __name__ == "__main__":
    unittest.main()
