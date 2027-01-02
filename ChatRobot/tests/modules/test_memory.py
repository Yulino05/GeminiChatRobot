"""模块化记忆层（core/memory/* 四大子仓库 + 命名空间 ID + schema v5 在线备份）单元测试。"""

from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import tests  # noqa: F401
from actions import ActionRegistry
from core.changelog_tool import ChangelogManager
from core.commands.handler import CommandContext, CommandHandler
from core.config import Settings
from core.content_assets import CatchphraseManager, MemeManager, StickerManager
from core.learning_scheduler import LearningScheduler
from core.llm import ModelGateway
from core.memory import (
    LATEST_SCHEMA_VERSION,
    AssetRepository,
    IdentityLinkConflictError,
    IdentityLinkError,
    MemoryStore,
    MessageRepository,
    OwnerMemoryRepository,
    ProfileRepository,
    apply_migrations,
    backup_database,
    compute_content_hash,
    get_schema_version,
    restore_database_backup,
)
from core.owner_memory import OwnerMemoryService
from core.pacing import DynamicInterjectionTracker, MessageDebouncer
from core.profile_growth import ProfileGrowthService
from skills import SkillRegistry


class TestMemoryStore(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_file = Path(self._tmpdir.name) / "test_memory.db"
        self.store = MemoryStore(self.db_file)

    def tearDown(self) -> None:
        self.store.close()
        self._tmpdir.cleanup()

    def test_sub_repositories_structure(self) -> None:
        self.assertIsInstance(self.store.messages, MessageRepository)
        self.assertIsInstance(self.store.profiles, ProfileRepository)
        self.assertIsInstance(self.store.assets, AssetRepository)
        self.assertIsInstance(self.store.owners, OwnerMemoryRepository)
        self.assertEqual(self.store.db.schema_version, LATEST_SCHEMA_VERSION)

    def test_external_message_ids_are_text_and_preserve_composite_values(self) -> None:
        first = self.store.save_message(
            session_id="discord:group:room",
            message_id=" event:2026/01/01:42 ",
            user_id="discord:user:alice",
            nickname="Alice",
            role="user",
            content="composite",
        )
        second = self.store.save_message(
            session_id="discord:group:room",
            message_id=99,
            user_id="discord:user:alice",
            nickname="Alice",
            role="user",
            content="numeric",
        )
        messages = self.store.get_recent_messages("discord:group:room")
        self.assertEqual([message.id for message in messages], [first, second])
        self.assertEqual(messages[0].message_id, "event:2026/01/01:42")
        self.assertEqual(messages[1].message_id, "99")
        by_platform_id = self.store.get_message_by_platform_id(
            "discord:group:room", "event:2026/01/01:42"
        )
        self.assertIsNotNone(by_platform_id)
        assert by_platform_id is not None
        self.assertEqual(by_platform_id.id, first)

    def test_identity_links_require_explicit_normalized_input_and_retain_revocation(self) -> None:
        identity_id = "person:550e8400-e29b-41d4-a716-446655440000"
        link = self.store.identity_links.create_link(
            identity_id=identity_id,
            platform="QQ",
            user_id="qq:user:alice",
            source="manual_owner_confirmation",
            now_ts=100,
        )
        self.assertFalse(link.verified)
        with self.assertRaises(IdentityLinkConflictError):
            self.store.identity_links.create_link(
                identity_id=identity_id,
                platform="qq",
                user_id="qq:user:alice",
                source="duplicate",
            )
        with self.assertRaises(IdentityLinkError):
            self.store.identity_links.create_link(
                identity_id=identity_id,
                platform="qq",
                user_id="alice",
                source="not_normalized",
            )
        verified = self.store.identity_links.verify_link(
            link.link_id, source="manual_verified", now_ts=101
        )
        self.assertTrue(verified.verified)
        revoked = self.store.identity_links.revoke_link(
            link.link_id, source="manual_revocation", now_ts=102
        )
        self.assertEqual(revoked.revoked_at, 102)
        self.assertIsNone(
            self.store.identity_links.get_active_link(platform="qq", user_id="qq:user:alice")
        )
        self.assertEqual(
            len(self.store.identity_links.list_links(identity_id, include_revoked=True)), 1
        )

    def test_online_backup_restore_and_rejects_obsolete_schema_versions(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backup_path = Path(tmpdir) / "snapshot.bak"
            self.store.save_message(
                session_id="qq:group:1",
                message_id="7",
                user_id="qq:user:2",
                nickname="n",
                role="user",
                content="before",
            )
            backup_database(self.store.db.conn, backup_path)
            self.assertTrue(backup_path.is_file())

            self.store.save_message(
                session_id="qq:group:1",
                message_id="8",
                user_id="qq:user:2",
                nickname="n",
                role="user",
                content="after",
            )
            self.assertEqual(len(self.store.get_recent_messages("qq:group:1")), 2)

            restore_database_backup(self.store.db.conn, backup_path)
            restored = self.store.get_recent_messages("qq:group:1")
            self.assertEqual([m.content for m in restored], ["before"])

            old_db_path = Path(tmpdir) / "obsolete_v4.db"
            conn = sqlite3.connect(old_db_path)
            conn.executescript(
                """
                CREATE TABLE schema_version (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at INTEGER NOT NULL
                );
                INSERT INTO schema_version VALUES (4, 'v4_satiety_dimension', 1);
                """
            )
            with self.assertRaises(RuntimeError):
                apply_migrations(conn)
            self.assertEqual(get_schema_version(conn), 4)
            conn.close()

            newer_db_path = Path(tmpdir) / "future_v99.db"
            newer_conn = sqlite3.connect(newer_db_path)
            newer_conn.executescript(
                """
                CREATE TABLE schema_version (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at INTEGER NOT NULL
                );
                INSERT INTO schema_version VALUES (99, 'v99_future', 1);
                """
            )
            with self.assertRaisesRegex(
                RuntimeError,
                "数据库版本高于代码版本，请升级代码或从备份恢复",
            ):
                apply_migrations(newer_conn)
            self.assertEqual(get_schema_version(newer_conn), 99)
            newer_conn.close()

    def test_messages_and_caption_update_with_namespaced_ids(self) -> None:
        sid = "qq:group:100001"
        row1 = self.store.save_message(
            session_id=sid,
            message_id=501,
            user_id="qq:user:20001",
            nickname="卡丘",
            role="user",
            content="今天晚上打游戏吗 [图片/表情包]",
            image_urls=["https://example.com/meme.gif"],
        )
        self.store.update_image_caption(row1, "一只猫猫举牌写着求带飞")
        self.store.save_message(
            session_id=sid,
            message_id=502,
            user_id="qq:user:99999",
            nickname="及其喵",
            role="assistant",
            content="带我一个喵！",
        )

        recent = self.store.get_recent_messages(sid, limit=10)
        self.assertEqual(len(recent), 2)
        self.assertEqual(recent[0].session_id, "qq:group:100001")
        self.assertEqual(recent[0].user_id, "qq:user:20001")
        self.assertEqual(recent[0].image_caption, "一只猫猫举牌写着求带飞")

        by_id = self.store.get_message_by_platform_id(sid, 501)
        self.assertIsNotNone(by_id)
        assert by_id is not None
        self.assertEqual(by_id.nickname, "卡丘")

    def test_profiles_and_relations_cross_platform_isolation(self) -> None:
        qq_grp = "qq:group:100001"
        bili_grp = "bilibili:group:100001"
        u1 = "qq:user:20001"
        u2 = "qq:user:20002"

        self.store.upsert_user_profile(qq_grp, u1, "卡丘", "经常熬夜打游戏")
        self.store.upsert_user_profile(qq_grp, u2, "小明", None)
        self.store.update_user_traits(qq_grp, u1, "嘴硬心软、打捞党", nickname="卡丘")

        profiles = self.store.get_session_profiles(qq_grp)
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0].memo, "经常熬夜打游戏")
        self.assertIn("打捞党", profiles[0].traits)

        # 不同平台即使原始房间号相同也绝对隔离
        self.assertIsNone(self.store.get_user_profile(bili_grp, u1))
        self.assertEqual(
            self.store.get_known_nicknames(qq_grp, [u1, "qq:user:99999"]), {u1: "卡丘"}
        )
        self.assertEqual(self.store.get_known_nicknames(bili_grp, [u1]), {})
        self.assertEqual(self.store.find_user_id_by_nickname(qq_grp, "卡丘"), u1)
        self.assertIsNone(self.store.find_user_id_by_nickname(bili_grp, "卡丘"))

        self.store.upsert_relation(qq_grp, u2, u1, "一起打捞翻车的搭档")
        rels = self.store.get_relations_for_users(qq_grp, [u1])
        self.assertEqual(len(rels), 1)
        self.assertEqual((rels[0].nick_a, rels[0].nick_b), ("卡丘", "小明"))
        self.assertEqual(self.store.get_relations_for_users(bili_grp, [u1]), [])
        self.assertTrue(self.store.delete_relation(qq_grp, u1, u2))
        self.assertEqual(self.store.get_session_relations(qq_grp), [])

        self.assertTrue(self.store.delete_user_profile_memo(qq_grp, u1))
        self.assertEqual(self.store.get_session_profiles(qq_grp), [])

        prof_b = self.store.get_user_profile(qq_grp, u2)
        assert prof_b is not None
        before_ts = prof_b.updated_at
        time.sleep(0.02)
        self.store.upsert_user_profile(qq_grp, u2, "小明", memo=None)
        prof_b_after = self.store.get_user_profile(qq_grp, u2)
        assert prof_b_after is not None
        self.assertEqual(prof_b_after.updated_at, before_ts)

    def test_image_cache_expiry_and_watermarks(self) -> None:
        sid = "qq:group:100001"
        self.assertIsNone(self.store.get_image_caption_cache("abc123"))
        self.store.save_image_caption_cache("abc123", "猫猫举牌求带飞")
        self.assertEqual(self.store.get_image_caption_cache("abc123"), "猫猫举牌求带飞")
        self.assertEqual(self.store.count_image_cache(), 1)

        row1 = self.store.save_message(
            session_id=sid,
            message_id=501,
            user_id="qq:user:20001",
            nickname="卡丘",
            role="user",
            content="新消息1",
        )
        self.store.save_message(
            session_id=sid,
            message_id=502,
            user_id="qq:user:99999",
            nickname="极其猫",
            role="assistant",
            content="回复1",
        )
        old_ts = int(time.time()) - 72 * 3600
        self.store.save_message(
            session_id=sid,
            message_id=500,
            user_id="qq:user:20001",
            nickname="卡丘",
            role="user",
            content="三天前的旧消息",
            created_at=old_ts,
        )

        self.assertEqual(
            len(self.store.get_recent_messages(sid, limit=10, max_age_seconds=24 * 3600)),
            2,
        )
        all_msgs = self.store.get_recent_messages(sid, limit=10)
        self.assertEqual(len(all_msgs), 3)
        self.store.save_summary(sid, all_msgs[0].created_at, all_msgs[-1].created_at, "测试总结")

        self.assertEqual(self.store.get_last_growth_msg_id(sid), 0)
        self.assertEqual(self.store.count_user_messages_after(sid, 0), 2)
        self.store.set_last_growth_msg_id(sid, row1)
        self.assertEqual(self.store.get_last_growth_msg_id(sid), row1)
        after_rows = self.store.get_messages_after_id(sid, row1)
        self.assertEqual(len(after_rows), 2)

        self.assertEqual(self.store.count_session_messages(sid), 3)
        self.assertEqual(self.store.clear_session_messages(sid), 3)
        self.assertEqual(self.store.count_session_messages(sid), 0)
        self.assertEqual(self.store.get_last_growth_msg_id(sid), 0)

    async def test_save_summary_with_and_without_covered_bounds_and_command_handler(
        self,
    ) -> None:
        sid = "qq:group:100001"
        base_ts = int(time.time()) - 120
        m1_id = self.store.save_message(
            session_id=sid,
            message_id="sum-m1",
            user_id="qq:user:20001",
            nickname="甲",
            role="user",
            content="第一条讨论",
            created_at=base_ts + 10,
        )
        self.store.save_message(
            session_id=sid,
            message_id="sum-m2",
            user_id="qq:user:20002",
            nickname="乙",
            role="user",
            content="第二条讨论",
            created_at=base_ts + 20,
        )
        m3_id = self.store.save_message(
            session_id=sid,
            message_id="sum-m3",
            user_id="qq:user:20001",
            nickname="甲",
            role="user",
            content="第三条讨论",
            created_at=base_ts + 30,
        )

        # 1) 省略 covered_start_id / covered_end_id（向后兼容旧调用方），两列落盘为 NULL
        legacy_sum_id = self.store.save_summary(
            sid,
            base_ts + 10,
            base_ts + 30,
            "旧签名群聊总结",
        )
        repo_legacy_id = self.store.messages.save_summary(
            sid,
            base_ts + 10,
            base_ts + 30,
            "子仓库旧签名总结",
        )

        # 2) 显式传入 covered_start_id / covered_end_id，两列准确写入
        explicit_sum_id = self.store.save_summary(
            sid,
            base_ts + 10,
            base_ts + 30,
            "带区间群聊总结",
            covered_start_id=m1_id,
            covered_end_id=m3_id,
        )

        rows = {
            int(r["id"]): (
                str(r["summary_text"]),
                r["covered_start_id"],
                r["covered_end_id"],
            )
            for r in self.store.db.conn.execute(
                "SELECT id, summary_text, covered_start_id, covered_end_id FROM summaries"
            ).fetchall()
        }
        self.assertEqual(rows[legacy_sum_id], ("旧签名群聊总结", None, None))
        self.assertEqual(rows[repo_legacy_id], ("子仓库旧签名总结", None, None))
        self.assertEqual(rows[explicit_sum_id], ("带区间群聊总结", m1_id, m3_id))

        # 3) CommandHandler._handle_summary 自动写入 covered_start_id=messages[0].id, covered_end_id=messages[-1].id
        self.store.save_message(
            session_id=sid,
            message_id="cmd-msg-99",
            user_id="qq:user:20001",
            nickname="甲",
            role="user",
            content="暮暮 /总结",
            created_at=base_ts + 40,
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text("COMMAND_PREFIX=暮暮\nBOT_NAME=极其猫\n", encoding="utf-8")
            cfg = Settings(
                env_path=env_path,
                runtime_dir=root / "runtime",
                logs_dir=root / "logs",
            )

            class _StubSummaryLLM:
                async def summarize_chat(self, **kwargs: Any) -> str:
                    del kwargs
                    return "指令生成的群聊纪要"

            llm_stub = cast(ModelGateway, _StubSummaryLLM())
            sent_replies: list[str] = []

            async def _fake_send_text(**kwargs: Any) -> str:
                sent_replies.append(str(kwargs.get("text", "")))
                return "bot-reply-1"

            async def _noop_flush(sid_arg: Any, items: list[Any]) -> None:
                del sid_arg, items

            handler = CommandHandler(
                cfg=cfg,
                memory=self.store,
                llm=llm_stub,
                skills=SkillRegistry(),
                stickers=StickerManager(root / "stickers"),
                catchphrases=CatchphraseManager(root / "catchphrases.txt"),
                memes=MemeManager(root / "memes.json"),
                interjection=DynamicInterjectionTracker(),
                debouncer=MessageDebouncer(on_flush=_noop_flush, get_delay=lambda _: 0.0),
                actions=ActionRegistry(),
                growth=ProfileGrowthService(
                    cfg=cfg,
                    memory=self.store,
                    llm=llm_stub,
                    spawn_task=lambda c: getattr(c, "close", lambda: None)(),
                ),
                owner_memory=OwnerMemoryService(
                    cfg=cfg,
                    memory=self.store,
                    llm=llm_stub,
                    spawn_task=lambda c: getattr(c, "close", lambda: None)(),
                ),
                changelog=ChangelogManager(root / "UPDATELOG.md"),
                muted_sessions=set(),
                send_text=_fake_send_text,
                get_runtime_stats=lambda: (0, 0),
                on_reply_increment=lambda: None,
            )
            handled = await handler.handle(
                CommandContext(
                    session_id=sid,
                    target_id="100001",
                    user_id="qq:user:20001",
                    self_id="qq:user:99999",
                    message_id="cmd-msg-99",
                    nickname="甲",
                    text="暮暮 /总结",
                    at_user_ids=[],
                    is_private=False,
                )
            )
            self.assertTrue(handled)
            self.assertEqual(sent_replies, ["指令生成的群聊纪要"])

        cmd_row = self.store.db.conn.execute(
            """
            SELECT summary_text, covered_start_id, covered_end_id
            FROM summaries
            WHERE summary_text = '指令生成的群聊纪要'
            """
        ).fetchone()
        self.assertIsNotNone(cmd_row)
        assert cmd_row is not None
        self.assertEqual(int(cmd_row["covered_start_id"]), m1_id)
        self.assertEqual(int(cmd_row["covered_end_id"]), m3_id)

        # 4) get_recent_group_summaries_since 行为保持不变（兼容 NULL 与非 NULL 区间行）
        recent_sums = self.store.get_recent_group_summaries_since(since_ts=base_ts - 60, limit=10)
        self.assertEqual(
            set(recent_sums),
            {"旧签名群聊总结", "子仓库旧签名总结", "带区间群聊总结", "指令生成的群聊纪要"},
        )

    async def test_public_and_non_group_sessions_excluded_from_reflection_learning_and_growth(
        self,
    ) -> None:
        base_ts = 1_750_000_000
        qq_group_sid = "qq:group:100001"
        qq_dm_sid = "qq:dm:10001"
        bili_feed_sid = "bilibili:feed:auto_browse"
        bili_thread_sid = "bilibili:thread:bili-msg-abc"
        legacy_bili_group_sid = "bilibili:group:987654"

        # 先写入两条非公域 QQ 群消息与总结，随后写入更新时间戳的 dm/feed/thread 及历史 bilibili:group:* 数据
        self.store.save_message(
            session_id=qq_group_sid,
            message_id="qg-1",
            user_id="qq:user:20001",
            nickname="群友甲",
            role="user",
            content="非公域群聊有效讨论 1",
            created_at=base_ts + 10,
        )
        self.store.save_message(
            session_id=qq_group_sid,
            message_id="qg-2",
            user_id="qq:user:20002",
            nickname="群友乙",
            role="user",
            content="非公域群聊有效讨论 2",
            created_at=base_ts + 20,
        )
        self.store.save_summary(qq_group_sid, base_ts, base_ts + 20, "QQ群聊纪要A")

        excluded_sessions = (
            (qq_dm_sid, "qq:user:10001", "私聊机密消息", "私聊总结不应泄漏"),
            (bili_feed_sid, "bilibili:user:1", "浏览素材流消息", "Feed总结不应进入群反思"),
            (bili_thread_sid, "bilibili:user:2", "B站新线程评论", "公域线程总结不应进入群反思"),
            (
                legacy_bili_group_sid,
                "bilibili:user:3",
                "历史B站group格式公域评论",
                "历史B站group总结不应进入群反思",
            ),
        )
        for offset, (sid, uid, msg_text, sum_text) in enumerate(excluded_sessions, start=1):
            for rep in range(4):
                self.store.save_message(
                    session_id=sid,
                    message_id=f"ex-{offset}-{rep}",
                    user_id=uid,
                    nickname="测试用户",
                    role="user",
                    content=f"{msg_text} #{rep}",
                    created_at=base_ts + 100 + offset * 10 + rep,
                )
            self.store.save_summary(
                sid,
                base_ts + 100,
                base_ts + 200,
                sum_text,
            )

        # 1) get_recent_group_messages_since / get_recent_group_summaries_since 仅返回非公域 group，且不被新写入的公域行挤掉 limit
        recent_group_msgs = self.store.get_recent_group_messages_since(
            since_ts=base_ts,
            limit=2,
        )
        self.assertEqual([m.session_id for m in recent_group_msgs], [qq_group_sid, qq_group_sid])
        self.assertEqual(
            [m.content for m in recent_group_msgs],
            ["非公域群聊有效讨论 1", "非公域群聊有效讨论 2"],
        )

        recent_group_sums = self.store.get_recent_group_summaries_since(
            since_ts=base_ts,
            limit=1,
        )
        self.assertEqual(recent_group_sums, ["QQ群聊纪要A"])

        # 2) 历史 bilibili:group:<oid> 行保持只读可按 session_id 直接查询，数据零丢失零篡改
        self.assertEqual(self.store.count_session_messages(legacy_bili_group_sid), 4)
        legacy_rows = self.store.get_recent_messages(legacy_bili_group_sid, limit=10)
        self.assertEqual(len(legacy_rows), 4)
        self.assertEqual(legacy_rows[0].session_id, legacy_bili_group_sid)
        self.assertIn("历史B站group格式公域评论", legacy_rows[0].content)

        # 3) LearningScheduler.record_group_learning_activity 彻底排除 dm / feed / thread / 历史 bilibili:group:*
        fake_brain: Any = SimpleNamespace(
            _interest_pending_msgs={},
            _knowledge_pending_msgs={},
        )
        scheduler = LearningScheduler(fake_brain)
        for sid, _, _, _ in excluded_sessions:
            scheduler.record_group_learning_activity(sid, "公域或私聊文本不应计入长期学习")
        self.assertEqual(fake_brain._interest_pending_msgs, {})
        self.assertEqual(fake_brain._knowledge_pending_msgs, {})

        scheduler.record_group_learning_activity(qq_group_sid, "真正的QQ群聊发言")
        self.assertEqual(fake_brain._interest_pending_msgs, {qq_group_sid: 1})
        self.assertEqual(fake_brain._knowledge_pending_msgs, {qq_group_sid: 1})

        # 4) ProfileGrowthService.maybe_schedule 与 grow_session 同样仅允许非公域 SessionKind.GROUP
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text(
                "AUTO_PROFILE_GROWTH=true\nPROFILE_GROWTH_INTERVAL=15\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_path)
            cfg.profile_growth_interval = 2
            scheduled_coros: list[Any] = []
            llm_extract_calls: list[str] = []

            class _StubGrowthLLM:
                async def extract_profiles_and_relations(self, **kwargs: Any) -> dict[str, Any]:
                    llm_extract_calls.append(str(kwargs.get("session_id", "")))
                    return {"profiles": [], "relations": []}

            def _capture_task(coro: Any) -> None:
                scheduled_coros.append(coro)

            growth = ProfileGrowthService(
                cfg=cfg,
                memory=self.store,
                llm=cast(ModelGateway, _StubGrowthLLM()),
                spawn_task=_capture_task,
            )

            for sid, _, _, _ in excluded_sessions:
                growth.maybe_schedule(sid)
                res = await growth.grow_session(sid, manual=True)
                self.assertEqual(res, (0, 0, 0))

            self.assertEqual(scheduled_coros, [])
            self.assertEqual(llm_extract_calls, [])

            # 非公域 QQ 群聊（补足 3 条消息以过 manual 阈值）可正常触发调度与提炼
            self.store.save_message(
                session_id=qq_group_sid,
                message_id="qg-3",
                user_id="qq:user:20001",
                nickname="群友甲",
                role="user",
                content="非公域群聊有效讨论 3",
                created_at=base_ts + 30,
            )
            growth.maybe_schedule(qq_group_sid)
            self.assertEqual(len(scheduled_coros), 1)
            for coro in scheduled_coros:
                coro.close()
            manual_res = await growth.grow_session(qq_group_sid, manual=True)
            self.assertEqual(manual_res, (0, 0, 3))
            self.assertEqual(llm_extract_calls, [qq_group_sid])

    def test_clear_session_messages_clears_stale_summaries_without_tombstones_and_allows_resummarize(
        self,
    ) -> None:
        sid_a = "qq:group:100001"
        sid_b = "qq:group:200002"
        now_ts = int(time.time())

        self.store.save_message(
            session_id=sid_a,
            message_id="clr-1",
            user_id="qq:user:20001",
            nickname="甲",
            role="user",
            content="旧消息一",
            created_at=now_ts - 30,
        )
        self.store.save_message(
            session_id=sid_a,
            message_id="clr-2",
            user_id="qq:user:20002",
            nickname="乙",
            role="user",
            content="旧消息二",
            created_at=now_ts - 20,
        )
        self.store.save_summary(sid_a, now_ts - 30, now_ts - 20, "甲群相同文本总结")
        self.store.save_summary(sid_b, now_ts - 30, now_ts - 20, "乙群保留总结")

        self.assertEqual(
            set(self.store.get_recent_group_summaries_since(since_ts=now_ts - 120, limit=10)),
            {"甲群相同文本总结", "乙群保留总结"},
        )

        # 清空甲群上下文：返回被删消息条数，同事务清空甲群旧 summaries，保留乙群 summaries，零墓碑写入
        deleted_msgs = self.store.clear_session_messages(sid_a)
        self.assertEqual(deleted_msgs, 2)
        self.assertEqual(self.store.count_session_messages(sid_a), 0)
        self.assertEqual(
            self.store.get_recent_group_summaries_since(since_ts=now_ts - 120, limit=10),
            ["乙群保留总结"],
        )
        tomb_cnt = int(
            self.store.db.conn.execute("SELECT COUNT(*) FROM memory_tombstones").fetchone()[0]
        )
        self.assertEqual(tomb_cnt, 0)

        # 重新 /总结 产出完全相同的文本立即可用，无任何墓碑阻断
        new_sum_id = self.store.save_summary(sid_a, now_ts - 5, now_ts, "甲群相同文本总结")
        self.assertGreater(new_sum_id, 0)
        self.assertEqual(
            set(self.store.get_recent_group_summaries_since(since_ts=now_ts - 120, limit=10)),
            {"甲群相同文本总结", "乙群保留总结"},
        )

    def test_timeline_and_owner_memory_reads_filter_tombstones_across_all_entrypoints(
        self,
    ) -> None:
        t0 = 1_771_000_000
        e_keep = self.store.timeline.add_event(
            event_type="watched_video",
            first_person_summary="保留的公开视频记录",
            sanitized_source_platform="public",
            timestamp=t0 + 10,
        )
        e_revoke_id = self.store.timeline.add_event(
            event_type="watched_video",
            first_person_summary="即将按事件撤回的记录",
            sanitized_source_platform="public",
            timestamp=t0 + 20,
        )
        e_revoke_hash = self.store.timeline.add_event(
            event_type="daily_diary",
            first_person_summary="跨表内容哈希命中的日记",
            sanitized_source_platform="internal",
            timestamp=t0 + 30,
        )
        self.assertEqual(self.store.timeline.count_events(), 3)

        # 空 content_hash 墓碑绝不误伤无关事件
        self.store.living.add_tombstone(
            "prospective_notes",
            "999",
            content_hash="",
            reason="empty_hash_guard",
            now_ts=t0 + 35,
        )
        self.assertEqual(self.store.timeline.count_events(), 3)

        # 撤回 e_revoke_id（幂等）+ 通过非空 content_hash 拦截 e_revoke_hash
        self.assertTrue(
            self.store.revoke_timeline_event(
                e_revoke_id,
                deleted_by="owner_test",
                reason="manual_revoke",
                now_ts=t0 + 40,
            )
        )
        self.assertFalse(
            self.store.revoke_timeline_event(
                e_revoke_id,
                deleted_by="owner_test",
                reason="manual_revoke",
                now_ts=t0 + 41,
            )
        )
        self.assertFalse(self.store.revoke_timeline_event(999999, now_ts=t0 + 42))
        self.store.living.add_tombstone(
            "deep_memories",
            "888",
            content_hash="",
            now_ts=t0 + 42,
        )
        self.store.living.add_tombstone(
            "deep_memories",
            "889",
            content_hash=compute_content_hash("  跨表内容哈希命中的日记  "),
            now_ts=t0 + 43,
        )

        self.assertEqual([e.id for e in self.store.timeline.get_recent_events(limit=1)], [e_keep])
        self.assertEqual(
            [e.id for e in self.store.timeline.get_events_between(t0, t0 + 100, limit=1)],
            [e_keep],
        )
        self.assertEqual(
            [e.id for e in self.store.timeline.get_unshared_events(limit=1)],
            [e_keep],
        )
        self.assertEqual(self.store.timeline.count_events(), 1)
        self.assertNotIn(
            e_revoke_hash, [e.id for e in self.store.timeline.get_recent_events(limit=10)]
        )

        # OwnerMemoryRepository 全部读入口过墓碑（且在应用 limit 前过滤，不被墓碑行挤占名额）
        owner_uid = "qq:user:10001"
        om_keep = self.store.upsert_owner_memory(
            owner_id=owner_uid,
            category="偏好",
            content="主人保留的正常记忆",
            share_in_group=True,
        )
        om_by_id = self.store.upsert_owner_memory(
            owner_id=owner_uid,
            category="偏好",
            content="主人按ID墓碑拦截记忆",
            share_in_group=True,
        )
        om_by_hash = self.store.upsert_owner_memory(
            owner_id=owner_uid,
            category="偏好",
            content="主人按哈希墓碑拦截记忆",
            share_in_group=True,
        )
        self.store.living.add_tombstone(
            "owner_memories",
            str(om_by_id),
            content_hash="",
            now_ts=t0 + 50,
        )
        self.store.living.add_tombstone(
            "deep_memories",
            "990",
            content_hash=compute_content_hash("主人按哈希墓碑拦截记忆"),
            now_ts=t0 + 51,
        )

        visible_owners = self.store.get_owner_memories([owner_uid], for_group=True, limit=1)
        self.assertEqual([m.id for m in visible_owners], [om_keep])
        self.assertEqual(self.store.count_owner_memories([owner_uid]), 1)
        self.assertNotIn(
            om_by_hash, [m.id for m in self.store.get_owner_memories([owner_uid], limit=10)]
        )


if __name__ == "__main__":
    unittest.main()
