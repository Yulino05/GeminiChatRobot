"""模块化记忆层（core/memory/* 四大子仓库 + 命名空间 ID + schema v5 在线备份）单元测试。"""

from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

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
    apply_migrations,
    backup_database,
    get_schema_version,
    restore_database_backup,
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


if __name__ == "__main__":
    unittest.main()
