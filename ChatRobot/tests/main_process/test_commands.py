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


if __name__ == "__main__":
    unittest.main()
