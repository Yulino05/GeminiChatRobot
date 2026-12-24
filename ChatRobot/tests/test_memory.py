"""模块化记忆层（core/memory/* 四大子仓库 + 命名空间 ID + 旧版整型 SQLite 无损迁移）单元测试。"""

from __future__ import annotations

from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

import tests  # noqa: F401
from core.memory import (
    AssetRepository,
    MemoryStore,
    MessageRepository,
    OwnerMemoryRepository,
    ProfileRepository,
)


class TestMemoryStore(unittest.TestCase):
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
        self.assertEqual(self.store.get_known_nicknames(qq_grp, [u1, "qq:user:99999"]), {u1: "卡丘"})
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
            nickname="及其猫",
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

    def test_legacy_v1_integer_database_auto_migration(self) -> None:
        with tempfile.TemporaryDirectory() as mig_tmp:
            v1_db = Path(mig_tmp) / "LegacyMemory.db"
            conn = sqlite3.connect(str(v1_db))
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        group_id INTEGER NOT NULL,
                        message_id INTEGER,
                        user_id INTEGER NOT NULL,
                        nickname TEXT NOT NULL,
                        role TEXT NOT NULL,
                        content TEXT NOT NULL,
                        image_urls TEXT NOT NULL DEFAULT '[]',
                        image_caption TEXT NOT NULL DEFAULT '',
                        created_at INTEGER NOT NULL
                    );
                    CREATE TABLE session_meta (
                        group_id INTEGER PRIMARY KEY,
                        last_growth_msg_id INTEGER NOT NULL DEFAULT 0,
                        last_owner_mem_msg_id INTEGER NOT NULL DEFAULT 0,
                        updated_at INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE user_profiles (
                        group_id INTEGER NOT NULL,
                        user_id INTEGER NOT NULL,
                        nickname TEXT NOT NULL,
                        memo TEXT NOT NULL DEFAULT '',
                        traits TEXT NOT NULL DEFAULT '',
                        updated_at INTEGER NOT NULL,
                        PRIMARY KEY (group_id, user_id)
                    );
                    CREATE TABLE user_relations (
                        group_id INTEGER NOT NULL,
                        user_a INTEGER NOT NULL,
                        user_b INTEGER NOT NULL,
                        relation TEXT NOT NULL,
                        updated_at INTEGER NOT NULL,
                        PRIMARY KEY (group_id, user_a, user_b)
                    );
                    CREATE TABLE owner_memories (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        owner_id INTEGER NOT NULL,
                        category TEXT NOT NULL DEFAULT '偏好',
                        content TEXT NOT NULL,
                        share_in_group INTEGER NOT NULL DEFAULT 1,
                        event_mmdd TEXT NOT NULL DEFAULT '',
                        expires_at INTEGER,
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL
                    );
                    """
                )
                conn.execute(
                    "INSERT INTO messages (id, group_id, message_id, user_id, nickname, role, content, created_at) "
                    "VALUES (10, 100001, 88, 20001, '老群友', 'user', '旧群聊记录', 1700000000)"
                )
                conn.execute(
                    "INSERT INTO messages (id, group_id, message_id, user_id, nickname, role, content, created_at) "
                    "VALUES (11, -10000001, 89, 10000001, '主人', 'user', '旧私聊记录', 1700000010)"
                )
                conn.execute(
                    "INSERT INTO session_meta (group_id, last_growth_msg_id, last_owner_mem_msg_id, updated_at) "
                    "VALUES (-10000001, 0, 11, 1700000010)"
                )
                conn.execute(
                    "INSERT INTO user_profiles (group_id, user_id, nickname, memo, traits, updated_at) "
                    "VALUES (100001, 20001, '老群友', '老备注', '老性格', 1700000000)"
                )
                conn.execute(
                    "INSERT INTO owner_memories (id, owner_id, category, content, share_in_group, event_mmdd, created_at, updated_at) "
                    "VALUES (1, 10000001, '纪念日', '12月23日生日', 1, '12-23', 1700000010, 1700000010)"
                )
            conn.close()

            migrated = MemoryStore(v1_db)
            try:
                self.assertTrue((Path(mig_tmp) / "LegacyMemory.db.v1.bak").is_file())
                grp_msgs = migrated.get_recent_messages("qq:group:100001")
                self.assertEqual(len(grp_msgs), 1)
                self.assertEqual(grp_msgs[0].user_id, "qq:user:20001")
                self.assertEqual(grp_msgs[0].content, "旧群聊记录")

                dm_msgs = migrated.get_recent_messages("qq:dm:10000001")
                self.assertEqual(len(dm_msgs), 1)
                self.assertEqual(dm_msgs[0].user_id, "qq:user:10000001")
                self.assertEqual(migrated.get_last_owner_mem_msg_id("qq:dm:10000001"), 11)

                prof = migrated.get_user_profile("qq:group:100001", "qq:user:20001")
                self.assertIsNotNone(prof)
                assert prof is not None
                self.assertEqual(prof.memo, "老备注")

                om = migrated.get_owner_memories(["qq:user:10000001"])
                self.assertEqual(len(om), 1)
                self.assertEqual(om[0].owner_id, "qq:user:10000001")
            finally:
                migrated.close()


if __name__ == "__main__":
    unittest.main()
