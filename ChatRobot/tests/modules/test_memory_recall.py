"""按需召回工具的只读、会话隔离和主人隐私边界测试。"""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path

import tests  # noqa: F401
from actions import (
    RECALL_MEMBER_TOOL_NAME,
    SEARCH_KNOWLEDGE_TOOL_NAME,
    SEARCH_MEMORY_TOOL_NAME,
    ActionContext,
    MemoryRecallAction,
)
from core.config import KNOWLEDGE_PROMPT_PATH
from core.knowledge import KnowledgeMaintainer
from core.memory import MemoryStore, compute_content_hash


class TestMemoryRecallAction(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.memory = MemoryStore(Path(self._tmpdir.name) / "memory.db")
        self.group = "qq:group:100001"
        self.other_group = "qq:group:200002"
        self.owner = "qq:user:10001"
        self.memory.upsert_user_profile(
            self.group,
            "qq:user:20001",
            "卡丘",
            memo="喜欢打捞",
            traits="嘴硬心软",
        )
        self.memory.upsert_user_profile(
            self.other_group, "qq:user:20001", "卡丘", memo="另一群备注"
        )
        self.memory.upsert_relation(self.group, "qq:user:20001", "qq:user:20002", "经常组队")
        self.memory.save_message(
            session_id=self.group,
            user_id="qq:user:20001",
            nickname="卡丘",
            role="user",
            content="上周一起打捞了残骸",
        )
        self.memory.save_message(
            session_id=self.group,
            user_id="qq:user:20002",
            nickname="图片君",
            role="user",
            content="",
            image_caption="打捞飞船截图",
        )
        self.memory.save_message(
            session_id=self.other_group,
            user_id="qq:user:20001",
            nickname="卡丘",
            role="user",
            content="另一群的私密话题",
        )
        self.memory.upsert_owner_memory(
            owner_id=self.owner,
            category="秘密",
            content="仅私聊密码提示",
            share_in_group=False,
        )
        self.memory.upsert_owner_memory(
            owner_id=self.owner,
            category="公开偏好",
            content="主人喜欢热奶茶",
            share_in_group=True,
        )
        self.action = MemoryRecallAction(memory=self.memory, owner_user_ids=[self.owner])
        self.memory.timeline.add_event(
            event_type="daily_diary", first_person_summary="私密日记打捞记录"
        )
        self.memory.timeline.add_event(
            event_type="night_reflection", first_person_summary="夜间反思打捞记录"
        )
        self.memory.timeline.add_event(
            event_type="self_note", first_person_summary="内部自我笔记打捞记录"
        )
        self.memory.timeline.add_event(
            event_type="watched_video", first_person_summary="公开打捞视频"
        )

    def tearDown(self) -> None:
        self.memory.close()
        self._tmpdir.cleanup()

    def _ctx(self, *, user_id: str = "qq:user:20001", is_private: bool = False) -> ActionContext:
        return ActionContext(
            session_id=self.group,
            target_id="100001",
            user_id=user_id,
            self_id="qq:user:99999",
            text="",
            is_private=is_private,
            platform="qq",
        )

    def test_three_readonly_tools_are_declared_and_return_results(self) -> None:
        names = {decl.name for decl in self.action.get_ai_tool_declarations()}
        self.assertEqual(
            names,
            {RECALL_MEMBER_TOOL_NAME, SEARCH_MEMORY_TOOL_NAME, "search_knowledge"},
        )
        member = asyncio.run(
            self.action.execute_ai_tool(
                RECALL_MEMBER_TOOL_NAME,
                {"nickname": "卡丘"},
                self._ctx(),
            )
        )
        self.assertTrue(member["ok"])
        self.assertIn("嘴硬心软", member["result"])
        self.assertIn("经常组队", member["result"])

        memory = asyncio.run(
            self.action.execute_ai_tool(
                SEARCH_MEMORY_TOOL_NAME,
                {"query": "打捞", "scope": "group"},
                self._ctx(),
            )
        )
        self.assertTrue(memory["ok"])
        self.assertIn("上周一起打捞", memory["result"])
        self.assertNotIn("另一群的私密话题", memory["result"])

        image_memory = asyncio.run(
            self.action.execute_ai_tool(
                SEARCH_MEMORY_TOOL_NAME,
                {"query": "截图", "scope": "group"},
                self._ctx(),
            )
        )
        self.assertIn("打捞飞船截图", image_memory["result"])
        self.assertIn("[图片: 打捞飞船截图]", image_memory["result"])
        self.assertNotIn("图片/表情包内容", image_memory["result"])

        multi_word = asyncio.run(
            self.action.execute_ai_tool(
                SEARCH_MEMORY_TOOL_NAME,
                {"query": "上周 打捞", "scope": "group"},
                self._ctx(),
            )
        )
        self.assertIn("上周一起打捞", multi_word["result"])

    def test_self_scope_filters_private_timeline_and_public_owner_memory_is_blocked(self) -> None:
        result = asyncio.run(
            self.action.execute_ai_tool(
                SEARCH_MEMORY_TOOL_NAME,
                {"query": "打捞", "scope": "self"},
                self._ctx(),
            )
        )
        self.assertIn("公开打捞视频", result["result"])
        self.assertNotIn("私密日记", result["result"])
        self.assertNotIn("夜间反思", result["result"])
        self.assertNotIn("内部自我笔记", result["result"])

        non_owner_dm = self._ctx(user_id="qq:user:20001", is_private=True)
        private_result = asyncio.run(
            self.action.execute_ai_tool(
                SEARCH_MEMORY_TOOL_NAME,
                {"query": "打捞", "scope": "self"},
                non_owner_dm,
            )
        )
        self.assertNotIn("私密日记", private_result["result"])

        public_ctx = self._ctx()
        public_ctx.session_id = "bilibili:group:100001"
        public_ctx.platform = "bilibili"
        blocked = asyncio.run(
            self.action.execute_ai_tool(
                SEARCH_MEMORY_TOOL_NAME,
                {"query": "热奶茶", "scope": "owner"},
                public_ctx,
            )
        )
        self.assertNotIn("热奶茶", blocked["result"])

    def test_group_owner_search_filters_private_memories(self) -> None:
        result = asyncio.run(
            self.action.execute_ai_tool(
                SEARCH_MEMORY_TOOL_NAME,
                {"query": "提示", "scope": "owner"},
                self._ctx(),
            )
        )
        self.assertTrue(result["ok"])
        self.assertNotIn("密码提示", result["result"])

        owner_dm = asyncio.run(
            self.action.execute_ai_tool(
                SEARCH_MEMORY_TOOL_NAME,
                {"query": "密码", "scope": "owner"},
                self._ctx(user_id=self.owner, is_private=True),
            )
        )
        self.assertIn("密码提示", owner_dm["result"])

    def test_owner_search_filters_after_fetching_more_than_display_limit(self) -> None:
        for idx in range(12):
            self.memory.upsert_owner_memory(
                owner_id=self.owner,
                category="杂项",
                content=f"无关主人记忆 {idx}",
                share_in_group=True,
            )
        self.memory.upsert_owner_memory(
            owner_id=self.owner,
            category="偏好",
            content="主人偏好星际公民跑商路线",
            share_in_group=True,
        )
        result = asyncio.run(
            self.action.execute_ai_tool(
                SEARCH_MEMORY_TOOL_NAME,
                {"query": "星际公民 跑商", "scope": "owner"},
                self._ctx(),
            )
        )
        self.assertIn("星际公民跑商路线", result["result"])

    def test_recall_result_has_single_result_field_and_description_guards(self) -> None:
        declarations = {
            decl.name: decl.description for decl in self.action.get_ai_tool_declarations()
        }
        self.assertIn("日常闲聊与接梗无需调用", declarations[SEARCH_MEMORY_TOOL_NAME])
        self.assertNotIn("版本更新日志", declarations["search_knowledge"])
        result = asyncio.run(
            self.action.execute_ai_tool(
                SEARCH_MEMORY_TOOL_NAME,
                {"query": "打捞", "scope": "group"},
                self._ctx(),
            )
        )
        self.assertIn("result", result)
        self.assertNotIn("text", result)

    def test_knowledge_tool_exception_is_caught_at_dispatch_boundary(self) -> None:
        async def _raise(_args: dict[str, object]) -> object:
            raise RuntimeError("vector store offline")

        self.action._search_knowledge = _raise
        result = asyncio.run(
            self.action.execute_ai_tool("search_knowledge", {"query": "攻略"}, self._ctx())
        )
        self.assertFalse(result["ok"])
        self.assertIn("失败", result["error"])

    def test_disabled_action_is_silent_and_readonly(self) -> None:
        disabled = MemoryRecallAction(
            memory=self.memory,
            owner_user_ids=[self.owner],
            is_enabled=lambda: False,
        )
        result = asyncio.run(
            disabled.execute_ai_tool(RECALL_MEMBER_TOOL_NAME, {"nickname": "卡丘"}, self._ctx())
        )
        self.assertFalse(result["ok"])
        self.assertEqual(self.memory.count_session_messages(self.group), 2)

    def test_knowledge_failure_degrades_without_raising(self) -> None:
        class _BrokenKnowledge:
            async def search(self, *_args: object, **_kwargs: object) -> list[object]:
                raise RuntimeError("offline")

            @staticmethod
            def format_chunks_for_prompt(_chunks: list[object]) -> str:
                return ""

        action = MemoryRecallAction(memory=self.memory, knowledge=_BrokenKnowledge())
        result = asyncio.run(
            action.execute_ai_tool("search_knowledge", {"query": "攻略"}, self._ctx())
        )
        self.assertFalse(result["ok"])
        self.assertIn("失败", result["error"])

    def test_public_channel_context_is_fail_closed_with_zero_queries(self) -> None:
        query_calls: list[str] = []

        class _SpyTimeline:
            def get_recent_events(self, *_args: object, **_kwargs: object) -> list[object]:
                query_calls.append("timeline.get_recent_events")
                return []

        class _SpyMemory:
            timeline = _SpyTimeline()

            def find_user_id_by_nickname(self, *_args: object, **_kwargs: object) -> str | None:
                query_calls.append("find_user_id_by_nickname")
                return None

            def get_user_profile(self, *_args: object, **_kwargs: object) -> object | None:
                query_calls.append("get_user_profile")
                return None

            def get_session_profiles(self, *_args: object, **_kwargs: object) -> list[object]:
                query_calls.append("get_session_profiles")
                return []

            def get_relations_for_users(self, *_args: object, **_kwargs: object) -> list[object]:
                query_calls.append("get_relations_for_users")
                return []

            def get_recent_messages(self, *_args: object, **_kwargs: object) -> list[object]:
                query_calls.append("get_recent_messages")
                return []

            def get_owner_memories(self, *_args: object, **_kwargs: object) -> list[object]:
                query_calls.append("get_owner_memories")
                return []

        class _SpyKnowledge:
            async def search(self, *_args: object, **_kwargs: object) -> list[object]:
                query_calls.append("knowledge.search")
                return []

            @staticmethod
            def format_chunks_for_prompt(_chunks: list[object]) -> str:
                return ""

        class _SpyKnowledgeMaintainer:
            def search(self, *_args: object, **_kwargs: object) -> list[object]:
                query_calls.append("knowledge_maintainer.search")
                return []

        action = MemoryRecallAction(
            memory=_SpyMemory(),
            knowledge=_SpyKnowledge(),
            knowledge_maintainer=_SpyKnowledgeMaintainer(),
            owner_user_ids=[self.owner],
        )

        public_contexts = [
            ActionContext(
                session_id="bilibili:thread:bili-msg-tok123",
                target_id="bili-msg-tok123",
                user_id="bilibili:user:50001",
                self_id="bilibili:user:888999",
                text="",
                is_private=False,
                platform="bilibili",
                is_public_channel=True,
            ),
            ActionContext(
                session_id="qq:feed:daily_news",
                target_id="daily_news",
                user_id="qq:user:20001",
                self_id="qq:user:99999",
                text="",
                is_private=False,
                platform="qq",
                is_public_channel=False,
            ),
            ActionContext(
                session_id="custom:group:300003",
                target_id="300003",
                user_id="custom:user:30001",
                self_id="custom:user:99999",
                text="",
                is_private=False,
                platform="custom",
                is_public_channel=True,
            ),
        ]

        tool_invocations = [
            (RECALL_MEMBER_TOOL_NAME, {"nickname": "卡丘"}),
            (SEARCH_MEMORY_TOOL_NAME, {"query": "打捞", "scope": "group"}),
            (SEARCH_MEMORY_TOOL_NAME, {"query": "热奶茶", "scope": "owner"}),
            (SEARCH_MEMORY_TOOL_NAME, {"query": "打捞", "scope": "self"}),
            (SEARCH_KNOWLEDGE_TOOL_NAME, {"query": "攻略"}),
        ]

        for ctx in public_contexts:
            for tool_name, args in tool_invocations:
                res = asyncio.run(action.execute_ai_tool(tool_name, args, ctx))
                self.assertFalse(res["ok"], f"{ctx.session_id} / {tool_name} 应被公域门禁拒绝")
                self.assertIn("公开渠道", res.get("error", ""))

        self.assertEqual(query_calls, [])

    def test_recall_filters_tombstoned_timeline_owner_and_knowledge_notes_and_survives_backup_restore(
        self,
    ) -> None:
        t0 = 1_771_400_000
        km = KnowledgeMaintainer(
            Path(self._tmpdir.name) / "inst_recall",
            KNOWLEDGE_PROMPT_PATH,
            persona_name="测试猫",
        )
        note_keep = km.commit(
            km.validate(
                {
                    "reason_tag": "useful_reference",
                    "action": "create",
                    "category": "references",
                    "title": "打捞保留指南",
                    "content": "打捞残骸优先拆解主引擎模块",
                    "replace_target": None,
                },
                source_trust="high",
                source_ref="qq:group:100001",
            ),
            now_ts=t0,
        )
        note_tomb_id = km.commit(
            km.validate(
                {
                    "reason_tag": "useful_reference",
                    "action": "create",
                    "category": "references",
                    "title": "打捞屏蔽ID笔记",
                    "content": "打捞旧路线已被按ID墓碑屏蔽",
                    "replace_target": None,
                },
                source_trust="high",
                source_ref="qq:group:100001",
            ),
            now_ts=t0 + 1,
        )
        note_tomb_hash = km.commit(
            km.validate(
                {
                    "reason_tag": "useful_reference",
                    "action": "create",
                    "category": "references",
                    "title": "打捞屏蔽哈希笔记",
                    "content": "打捞旧情报已被按内容哈希跨表屏蔽",
                    "replace_target": None,
                },
                source_trust="high",
                source_ref="qq:group:100001",
            ),
            now_ts=t0 + 2,
        )
        assert note_keep and note_tomb_id and note_tomb_hash

        # 撤回时间线事件“公开打捞视频”、删除主人记忆“热奶茶”、屏蔽两条知识笔记
        pub_events = [
            ev
            for ev in self.memory.timeline.get_recent_events(limit=20)
            if "公开打捞视频" in ev.first_person_summary
        ]
        self.assertEqual(len(pub_events), 1)
        self.assertTrue(self.memory.revoke_timeline_event(pub_events[0].id, now_ts=t0 + 10))
        self.assertEqual(
            self.memory.delete_owner_memory([self.owner], "热奶茶", now_ts=t0 + 11),
            1,
        )
        self.memory.living.revoke_knowledge_note(note_tomb_id.id, "", now_ts=t0 + 12)
        self.memory.living.add_tombstone(
            "deep_memories",
            "dm-cross-1",
            content_hash=compute_content_hash(note_tomb_hash.content),
            reason="cross_asset_revoke",
            now_ts=t0 + 13,
        )

        # 磁盘 markdown 文件保持完好（绝不物理删除）
        self.assertTrue(note_tomb_id.file_path.is_file())
        self.assertTrue(note_tomb_hash.file_path.is_file())

        def _assert_zero_recall(mem_store: MemoryStore) -> None:
            action = MemoryRecallAction(
                memory=mem_store,
                knowledge_maintainer=km,
                owner_user_ids=[self.owner],
            )
            self_res = asyncio.run(
                action.execute_ai_tool(
                    SEARCH_MEMORY_TOOL_NAME,
                    {"query": "打捞", "scope": "self"},
                    self._ctx(),
                )
            )
            self.assertTrue(self_res["ok"])
            self.assertIn("打捞保留指南", self_res["result"])
            self.assertNotIn("公开打捞视频", self_res["result"])
            self.assertNotIn("打捞屏蔽ID笔记", self_res["result"])
            self.assertNotIn("打捞屏蔽哈希笔记", self_res["result"])

            kn_res = asyncio.run(
                action.execute_ai_tool(
                    SEARCH_KNOWLEDGE_TOOL_NAME,
                    {"query": "打捞"},
                    self._ctx(),
                )
            )
            self.assertTrue(kn_res["ok"])
            self.assertIn("打捞保留指南", kn_res["result"])
            self.assertNotIn("打捞屏蔽ID笔记", kn_res["result"])
            self.assertNotIn("打捞屏蔽哈希笔记", kn_res["result"])

            owner_res = asyncio.run(
                action.execute_ai_tool(
                    SEARCH_MEMORY_TOOL_NAME,
                    {"query": "热奶茶", "scope": "owner"},
                    self._ctx(),
                )
            )
            self.assertTrue(owner_res["ok"])
            self.assertNotIn("热奶茶", owner_res["result"])

        _assert_zero_recall(self.memory)

        # 经 sqlite3.Connection.backup() 备份至新库并重启新 MemoryStore，全部墓碑项依然零召回
        restored_db = Path(self._tmpdir.name) / "recall_backup.db"
        dst_conn = sqlite3.connect(str(restored_db))
        try:
            self.memory.db.conn.backup(dst_conn)
        finally:
            dst_conn.close()

        restored_store = MemoryStore(restored_db)
        try:
            _assert_zero_recall(restored_store)
        finally:
            restored_store.close()


if __name__ == "__main__":
    unittest.main()
