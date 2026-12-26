"""模块化记忆层（core/memory/* 四大子仓库 + 命名空间 ID + 旧版整型 SQLite 无损迁移）单元测试。"""

from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import tests  # noqa: F401
from core.memory import (
    LATEST_SCHEMA_VERSION,
    AssetRepository,
    IdentityLinkConflictError,
    IdentityLinkError,
    MemoryStore,
    MessageRepository,
    OwnerMemoryRepository,
    ProfileRepository,
)
from core.memory.migrations import get_schema_version, migrate_v4_to_v5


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
        self.assertEqual(len(self.store.identity_links.list_links(identity_id, include_revoked=True)), 1)

    def test_v4_to_v5_failure_restores_external_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "v4.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE schema_version (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at INTEGER NOT NULL
                );
                INSERT INTO schema_version VALUES (4, 'v4_satiety_dimension', 1);
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    message_id INTEGER,
                    user_id TEXT NOT NULL,
                    nickname TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    image_urls TEXT NOT NULL DEFAULT '[]',
                    image_caption TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                );
                INSERT INTO messages (
                    session_id, message_id, user_id, nickname, role, content, created_at
                ) VALUES ('qq:group:1', 7, 'qq:user:2', 'n', 'user', 'before', 1);
                """
            )
            backup_path = Path(tmpdir) / "migration.bak"
            with patch(
                "core.memory.migrations._V5_MESSAGES_SQL",
                "CREATE TABLE messages_v5 (id INTEGER PRIMARY KEY);",
            ):
                result = migrate_v4_to_v5(conn, backup_path=backup_path)
            self.assertTrue(result.rolled_back)
            self.assertTrue(backup_path.is_file())
            self.assertEqual(get_schema_version(conn), 4)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'identity_links'"
                ).fetchone()
            )
            conn.close()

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
