"""V2 Harness 原生多轮轨迹折叠单元测试。"""

from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
import time
import unittest
from dataclasses import FrozenInstanceError, fields
from datetime import datetime
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import tests  # noqa: F401
from core.brain import BotBrain
from core.cognition import (
    PUBLIC_CHANNEL_GUIDANCE_HINT,
    CognitionSnapshot,
    ExpressionPlan,
    ExpressionPlanner,
    PerceptionFrame,
    guard_expression_plan_for_execution,
)
from core.config import Settings
from core.llm import ChatReplyResult
from core.memory import StoredMessage
from core.protocol import (
    AdapterCapabilities,
    IncomingMessage,
    SessionScope,
    derive_channel_profile,
)
from core.reply_context import build_native_multiturn_contents as extracted_native_builder
from core.reply_pipeline import (
    _strip_orphan_backticks,
    build_native_multiturn_contents,
)
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    StubChannelAdapter,
    clear_readonly_tree,
    seal_fixture_instance,
)


def _message(
    row_id: int,
    role: str,
    content: str,
    created_at: int,
    user_id: str = "qq:user:2",
    image_caption: str = "",
) -> StoredMessage:
    return StoredMessage(
        id=row_id,
        session_id="qq:group:100001",
        message_id=str(row_id),
        user_id=user_id,
        nickname="暮暮" if role == "assistant" else f"群友{row_id}",
        role=role,
        content=content,
        image_urls=[],
        image_caption=image_caption,
        created_at=created_at,
    )


class TestNativeMultiturnContents(unittest.TestCase):
    def test_context_builder_is_reexported_from_pipeline(self) -> None:
        self.assertIs(build_native_multiturn_contents, extracted_native_builder)
        self.assertEqual(build_native_multiturn_contents.__module__, "core.reply_context")

    def test_folds_historical_image_captions_compactly(self) -> None:
        history = [
            _message(1, "user", "[图片/表情包]", 100, image_caption="猫猫举爪"),
            _message(2, "user", "[动画表情]", 101, image_caption="连续挥手帧"),
            _message(3, "user", "看图", 102, image_caption="屏幕上写着测试通过"),
        ]
        contents = build_native_multiturn_contents(
            history,
            {"created_at": 103, "user_id": "qq:user:2", "nickname": "群友", "content": "收到"},
            current_time_str="2026-12-26 18:00",
            owner_qq="",
        )
        folded = contents[0]["parts"][0]["text"]
        self.assertIn("[图片: 猫猫举爪]", folded)
        self.assertIn("[图片: 连续挥手帧]", folded)
        self.assertIn("看图 [图片: 屏幕上写着测试通过]", folded)
        self.assertNotIn("图片/表情包内容", folded)

    def test_orphan_backticks_are_removed_after_model_reply(self) -> None:
        self.assertEqual(_strip_orphan_backticks("主公好呀 ``"), "主公好呀")
        self.assertEqual(_strip_orphan_backticks("主公好呀\n``"), "主公好呀")
        self.assertEqual(_strip_orphan_backticks("使用 `代码`"), "使用 `代码`")

    def test_folds_users_merges_model_bubbles_and_filters_pass(self) -> None:
        history = [
            _message(1, "assistant", "孤立开头", 100),
            _message(2, "user", "第一句", 101, "qq:user:42"),
            _message(3, "user", "第二句", 102),
            _message(4, "assistant", "[PASS]", 103),
            _message(5, "assistant", "第一气泡", 104),
            _message(6, "assistant", "第二气泡", 105),
        ]
        contents = build_native_multiturn_contents(
            history,
            {"created_at": 106, "user_id": "qq:user:42", "nickname": "主公", "content": "当前问题"},
            current_time_str="2026-12-26 18:00",
            owner_qq="42",
        )

        self.assertEqual([item["role"] for item in contents], ["user", "model", "user"])
        self.assertNotIn("孤立开头", str(contents))
        self.assertNotIn("[PASS]", str(contents))
        self.assertIn("第一句", contents[0]["parts"][0]["text"])
        self.assertIn("第二句", contents[0]["parts"][0]["text"])
        self.assertIn("第一气泡\n第二气泡", contents[1]["parts"][0]["text"])
        self.assertIn("主公(主公)", contents[-1]["parts"][0]["text"])

    def test_dynamic_tail_and_inline_data_only_live_in_last_user(self) -> None:
        contents = build_native_multiturn_contents(
            [_message(1, "user", "旧消息", 100), _message(2, "assistant", "旧回复", 101)],
            {"created_at": 101, "user_id": "qq:user:2", "nickname": "甲", "content": "新消息"},
            current_time_str="2026-12-26 18:01",
            owner_qq="",
            meme_hints=["热梗提示"],
            somatic_cue="(此刻体感：有点困)",
            media_parts=[{"inlineData": {"mimeType": "image/png", "data": "abc"}}],
        )
        self.assertEqual(contents[0]["role"], "user")
        self.assertEqual(contents[-1]["role"], "user")
        self.assertNotIn("当前时间", contents[0]["parts"][0]["text"])
        tail = contents[-1]["parts"]
        self.assertIn("当前时间", tail[0]["text"])
        self.assertIn("热梗提示", tail[0]["text"])
        self.assertIn("有点困", tail[0]["text"])
        self.assertEqual(tail[-1]["inlineData"]["data"], "abc")

    def test_native_history_inserts_cross_day_separator(self) -> None:
        day_one = int(datetime(2026, 12, 26, 23, 58).timestamp())
        day_two = int(datetime(2026, 12, 27, 0, 2).timestamp())
        contents = build_native_multiturn_contents(
            [_message(1, "user", "昨晚消息", day_one)],
            {
                "created_at": day_two,
                "user_id": "qq:user:2",
                "nickname": "群友",
                "content": "今早消息",
            },
            current_time_str="2026-12-27 00:02",
            owner_qq="",
            slim=True,
        )
        folded = str(contents[-1]["parts"][0]["text"])
        self.assertIn("--- 12-27 ---", folded)
        self.assertIn("昨晚消息", folded)
        self.assertIn("今早消息", folded)
        self.assertNotIn("【当前触发消息】", folded)


class TestReplyPipelineFourStageCognition(unittest.IsolatedAsyncioTestCase):
    """验证 ReplyPipeline 四段单向认知管线、不可变交接与 Gate 2 执行期公域硬门禁。"""

    def _create_brain(self, root: Path) -> BotBrain:
        env_file = root / ".env"
        env_file.write_text(
            "\n".join(
                (
                    "BOT_NAME=极其猫",
                    "COMMAND_PREFIX=暮暮",
                    "ALLOWED_GROUPS=100001,bilibili:thread:90001",
                    "ALLOWED_PRIVATE_USERS=10001",
                    "OWNER_QQ=10001",
                    "ADMIN_USERS=10001",
                    "REPLY_DELAY_SECONDS=0-0",
                    "FOLLOWUP_DELAY_SECONDS=0-0",
                    "GROUP_COOLDOWN_SECONDS=0",
                    "DIRECT_COOLDOWN_SECONDS=0",
                    "MESSAGE_DEBOUNCE_SECONDS=0.01",
                    "FOLLOWUP_DEBOUNCE_SECONDS=0.01",
                    "KB_AUTO_SEARCH=false",
                    "AUTO_PROFILE_GROWTH=false",
                    "LLM_ERROR_NOTIFY_OWNER=false",
                )
            )
            + "\n",
            encoding="utf-8",
        )
        instances_dir = root / "instances"
        seal_fixture_instance(instances_dir)
        cfg = Settings(
            env_path=env_file,
            personas_dir=FIXTURE_PERSONAS_DIR,
            instances_dir=instances_dir,
            active_instance_id=FIXTURE_INSTANCE_ID,
            knowledge_db_path=root / "knowledge.db",
            logs_dir=root / "logs",
        )
        return BotBrain(cfg)

    async def test_four_stage_data_flow_immutability_and_byte_identical_fixed_prefix(self) -> None:
        td = tempfile.mkdtemp(prefix="muai_stage4_flow_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = self._create_brain(root)
            pipeline = brain._reply_pipeline
            self.assertIsInstance(brain.expression_planner, ExpressionPlanner)
            self.assertEqual(fields(brain.expression_planner), ())
            self.assertIs(pipeline._expression_planner, brain.expression_planner)

            adapter = StubChannelAdapter()
            brain.register_adapter(adapter)
            now_ts = int(time.time())
            brain.memory.save_message(
                session_id="qq:dm:10001",
                message_id="hist-1",
                user_id="qq:user:10001",
                nickname="主人",
                role="user",
                content="上一轮消息",
                created_at=now_ts - 60,
            )

            captured_calls: list[dict[str, Any]] = []

            async def _stub_chat(**kwargs: Any) -> ChatReplyResult:
                captured_calls.append(kwargs)
                return ChatReplyResult(text="四段管线回复", thinking_level="low", latency_sec=0.01)

            setattr(brain.llm, "chat_reply_with_tools", _stub_chat)  # noqa: B010

            msg = IncomingMessage(
                platform="qq",
                session_id="qq:dm:10001",
                target_id="10001",
                user_id="qq:user:10001",
                self_id="qq:user:999999",
                message_id="dm-stage-1",
                nickname="主人",
                text="今晚喝点什么",
                display_content="今晚喝点什么",
                is_private=True,
                created_at=now_ts,
            )
            row_id = brain.memory.save_message(
                session_id=msg.session_id,
                message_id=msg.message_id,
                user_id=msg.user_id,
                nickname=msg.nickname,
                role="user",
                content=msg.display_content,
                created_at=msg.created_at,
            )
            pending = pipeline.make_pending_item(
                adapter, msg, msg.display_content, row_id, is_direct=True
            )

            # 逐段验证 ① 感知 -> ② 认知演化 -> ③ 表达规划 -> ④ 执行
            frame = await pipeline._perceive_burst(msg.session_id, [pending])
            self.assertIsInstance(frame, PerceptionFrame)
            self.assertTrue(frame.is_owner_dm)
            self.assertFalse(frame.is_public_channel)
            self.assertIsInstance(frame.sensor_signals, MappingProxyType)
            self.assertGreaterEqual(len(frame.recent_messages), 1)
            with self.assertRaises(FrozenInstanceError):
                cast(Any, frame).clean_text = "篡改"
            with self.assertRaises(FrozenInstanceError):
                cast(Any, frame.recent_messages[0]).content = "篡改"
            with self.assertRaises(TypeError):
                cast(Any, frame.sensor_signals)["bad"] = 1

            cognition = await pipeline._evolve_cognition(frame, adapter=adapter)
            self.assertIsInstance(cognition, CognitionSnapshot)
            with self.assertRaises(FrozenInstanceError):
                cast(Any, cognition).tone_cue = "篡改"
            with self.assertRaises(FrozenInstanceError):
                cast(Any, cognition.state_snapshot).energy = 0.0

            plan = pipeline._plan_expression(frame, cognition)
            self.assertIsInstance(plan, ExpressionPlan)
            self.assertTrue(plan.is_owner_dm)
            self.assertFalse(plan.is_public_channel)
            with self.assertRaises(FrozenInstanceError):
                cast(Any, plan).dynamic_tail_cue = "篡改"

            guard_result = await pipeline._execute_expression_plan(
                frame,
                cognition,
                plan,
                adapter=adapter,
                items=[pending],
            )
            self.assertFalse(guard_result.violated)

            # 再走一次完整 flush_burst，校验四段顺序与 fixed_system_prefix 字节级一致
            stage_order: list[str] = []
            orig_perceive = pipeline._perceive_burst
            orig_evolve = pipeline._evolve_cognition
            orig_plan = pipeline._plan_expression
            orig_execute = pipeline._execute_expression_plan

            async def _spy_perceive(*args: Any, **kwargs: Any) -> PerceptionFrame:
                stage_order.append("perceive")
                return await orig_perceive(*args, **kwargs)

            async def _spy_evolve(*args: Any, **kwargs: Any) -> CognitionSnapshot:
                stage_order.append("cognition")
                return await orig_evolve(*args, **kwargs)

            def _spy_plan(*args: Any, **kwargs: Any) -> ExpressionPlan:
                stage_order.append("expression")
                return orig_plan(*args, **kwargs)

            async def _spy_execute(*args: Any, **kwargs: Any) -> Any:
                stage_order.append("execute")
                return await orig_execute(*args, **kwargs)

            setattr(pipeline, "_perceive_burst", _spy_perceive)  # noqa: B010
            setattr(pipeline, "_evolve_cognition", _spy_evolve)  # noqa: B010
            setattr(pipeline, "_plan_expression", _spy_plan)  # noqa: B010
            setattr(pipeline, "_execute_expression_plan", _spy_execute)  # noqa: B010
            await pipeline.flush_burst(msg.session_id, [pending])

            self.assertEqual(stage_order, ["perceive", "cognition", "expression", "execute"])
            self.assertEqual(len(captured_calls), 2)
            expected_prefix = brain.fixed_system_prefix.encode("utf-8")
            self.assertEqual(
                captured_calls[0]["system_instruction_override"].encode("utf-8"),
                expected_prefix,
            )
            self.assertEqual(
                captured_calls[1]["system_instruction_override"].encode("utf-8"),
                expected_prefix,
            )
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_gate2_strips_bypassed_public_expression_plan_and_logs_sanitized_warning(
        self,
    ) -> None:
        td = tempfile.mkdtemp(prefix="muai_stage4_gate2_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = self._create_brain(root)
            pipeline = brain._reply_pipeline
            pub_adapter = StubChannelAdapter(
                AdapterCapabilities(is_public_channel=True),
                platform_name="bilibili",
            )
            brain.register_adapter(pub_adapter)

            captured_calls: list[dict[str, Any]] = []

            async def _stub_chat(**kwargs: Any) -> ChatReplyResult:
                captured_calls.append(kwargs)
                return ChatReplyResult(text="公开区简短回复")

            setattr(brain.llm, "chat_reply_with_tools", _stub_chat)  # noqa: B010

            msg = IncomingMessage(
                platform="bilibili",
                session_id="bilibili:thread:90001",
                target_id="90001",
                user_id="bilibili:user:555001",
                self_id="bilibili:user:999999",
                message_id="bili-gate2-1",
                nickname="观众",
                text="这镜头构图不错",
                display_content="这镜头构图不错",
                is_private=False,
                is_at_bot=True,
                created_at=int(time.time()),
            )
            row_id = brain.memory.save_message(
                session_id=msg.session_id,
                message_id=msg.message_id,
                user_id=msg.user_id,
                nickname=msg.nickname,
                role="user",
                content=msg.display_content,
                created_at=msg.created_at,
            )
            pending = pipeline.make_pending_item(
                pub_adapter, msg, msg.display_content, row_id, is_direct=True
            )
            frame = await pipeline._perceive_burst(msg.session_id, [pending])
            cognition = await pipeline._evolve_cognition(frame, adapter=pub_adapter)

            # 绕过 ExpressionPlanner，直接伪造含私域 affect_cue 与 inner_thought_hint 的 ExpressionPlan
            forged_plan = ExpressionPlan(
                dynamic_tail_cue="公域尾部基线",
                available_stickers=("开心",),
                effective_skill_guidance="",
                affect_cue="绝密私聊情绪_SECRET_AFFECT",
                inner_thought_hint="绝密私聊念头_SECRET_THOUGHT",
                is_owner_dm=True,
                is_public_channel=False,
            )
            self.assertEqual(forged_plan.affect_cue, "绝密私聊情绪_SECRET_AFFECT")
            self.assertEqual(forged_plan.inner_thought_hint, "绝密私聊念头_SECRET_THOUGHT")

            with self.assertLogs("jiqimao.brain", level="WARNING") as log_cm:
                guard_result = await pipeline._execute_expression_plan(
                    frame,
                    cognition,
                    forged_plan,
                    adapter=pub_adapter,
                    items=[pending],
                )

            self.assertTrue(guard_result.violated)
            self.assertTrue(guard_result.is_public_channel)
            self.assertEqual(guard_result.reason, "public_channel_private_cue")
            self.assertEqual(
                guard_result.stripped_fields,
                ("affect_cue", "inner_thought_hint", "available_stickers"),
            )
            self.assertEqual(guard_result.plan.affect_cue, "")
            self.assertIsNone(guard_result.plan.inner_thought_hint)
            self.assertEqual(guard_result.plan.available_stickers, ())
            self.assertIn(PUBLIC_CHANNEL_GUIDANCE_HINT, guard_result.plan.effective_skill_guidance)

            joined_logs = "\n".join(log_cm.output)
            self.assertIn("[cognition.gate2]", joined_logs)
            self.assertIn("affect_cue", joined_logs)
            self.assertIn("inner_thought_hint", joined_logs)
            self.assertIn("public_channel_private_cue", joined_logs)
            self.assertNotIn("SECRET_AFFECT", joined_logs)
            self.assertNotIn("SECRET_THOUGHT", joined_logs)

            self.assertEqual(len(captured_calls), 1)
            llm_call = captured_calls[0]
            self.assertEqual(llm_call["available_stickers"], [])
            self.assertIn(PUBLIC_CHANNEL_GUIDANCE_HINT, llm_call["skill_guidance"])
            self.assertEqual(llm_call["system_instruction_override"], brain.fixed_system_prefix)
            self.assertNotIn("SECRET_AFFECT", repr(llm_call))
            self.assertNotIn("SECRET_THOUGHT", repr(llm_call))
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    def test_p2_hardening_scope_private_consistency_and_gate2_public_guidance_fast_path(
        self,
    ) -> None:
        # 1. PerceptionFrame.is_private 与 scope.is_private 保持自洽
        group_scope = SessionScope(
            platform="qq",
            session_id="qq:group:100001",
            target_id="100001",
            is_private=False,
            is_public_channel=False,
        )
        group_profile = derive_channel_profile(
            AdapterCapabilities(supports_proactive=True, is_public_channel=False),
            group_scope,
        )
        frame = PerceptionFrame(
            scope=group_scope,
            channel_profile=group_profile,
            burst_sender="群友",
            clean_text="你好",
            query_text="你好",
            is_private=True,
            is_owner_dm=True,
        )
        self.assertFalse(frame.is_private)
        self.assertFalse(frame.is_owner_dm)

        # 2. Gate 2 快速返回路径（公域计划无违规私域字段但缺少公域引导）仍强制补全公域引导
        pub_scope = SessionScope(
            platform="bilibili",
            session_id="bilibili:thread:90002",
            target_id="90002",
            is_private=False,
            is_public_channel=True,
        )
        pub_profile = derive_channel_profile(
            AdapterCapabilities(is_public_channel=True),
            pub_scope,
        )
        bypassed_empty_guidance_plan = ExpressionPlan(
            dynamic_tail_cue="公域尾部",
            effective_skill_guidance="",
            is_owner_dm=False,
            is_public_channel=True,
        )
        guard_res = guard_expression_plan_for_execution(
            bypassed_empty_guidance_plan,
            scope=pub_scope,
            channel_profile=pub_profile,
            is_owner_dm=False,
        )
        self.assertFalse(guard_res.violated)
        self.assertIn(PUBLIC_CHANNEL_GUIDANCE_HINT, guard_res.plan.effective_skill_guidance)

    async def test_public_channel_flush_burst_short_circuits_with_zero_private_sql_zero_dedup_zero_recall(
        self,
    ) -> None:
        td = tempfile.mkdtemp(prefix="muai_phase5_public_shortcircuit_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = self._create_brain(root)
            pipeline = brain._reply_pipeline
            pub_adapter = StubChannelAdapter(
                AdapterCapabilities(is_public_channel=True),
                platform_name="bilibili",
            )
            brain.register_adapter(pub_adapter)

            now_ts = int(time.time())
            # 灌入所有私域表与 summaries、以及公私时间线与 auto_learned 笔记
            brain.memory.save_summary(
                session_id="qq:group:100001",
                start_time=now_ts - 600,
                end_time=now_ts - 100,
                summary_text="SECRET_SUMMARY_PUBLIC_MUST_NOT_QUERY",
            )
            cand_id = brain.memory.living.upsert_memory_candidate(
                "qq:dm:10001",
                "SECRET_DEEP_MEMORY_PUBLIC_MUST_NOT_SEE",
                subject_user_id="qq:user:10001",
                category="preference",
                confidence=0.85,
                now_ts=now_ts - 3600,
            )
            self.assertIsNotNone(cand_id)
            deep_id = brain.memory.living.promote_candidate_to_deep_memory(
                int(cand_id or 0),
                now_ts=now_ts - 3500,
            )
            self.assertIsNotNone(deep_id)
            brain.memory.upsert_owner_memory(
                owner_id="qq:user:10001",
                category="preference",
                content="SECRET_OWNER_MEMORY_PUBLIC_MUST_NOT_SEE",
                share_in_group=True,
            )
            brain.memory.living.add_prospective_note(
                "qq:dm:10001",
                "SECRET_PROSPECTIVE_NOTE_PUBLIC_MUST_NOT_SEE",
                topic_hint="私密待办",
                now_ts=now_ts - 100,
            )
            brain.memory.upsert_user_profile(
                "bilibili:thread:90001",
                "bilibili:user:555001",
                "观众",
                "SECRET_USER_PROFILE_MEMO",
            )
            brain.memory.upsert_relation(
                "qq:group:100001",
                "qq:user:10001",
                "qq:user:10002",
                "SECRET_USER_RELATION",
            )
            brain.memory.living.record_relation_interaction(
                "qq:dm:10001",
                "qq:user:10001",
                affinity_delta=0.1,
                now_ts=now_ts - 100,
            )
            brain.memory.timeline.add_event(
                sanitized_source_platform="qq",
                event_type="chat_highlight",
                first_person_summary="SECRET_PRIVATE_TIMELINE_EVENT",
                timestamp=now_ts - 200,
            )
            brain.memory.timeline.add_event(
                sanitized_source_platform="public",
                event_type="public_observation",
                first_person_summary="今天在公开区看到一条有趣的手工木作教程",
                timestamp=now_ts - 100,
            )
            auto_note_path = brain.knowledge_maintainer.notes_dir / "general" / "secret_note.md"
            auto_note_path.parent.mkdir(parents=True, exist_ok=True)
            auto_note_path.write_text(
                "---\nid: secret-note-1\ntitle: 私密笔记\ncategory: general\n"
                "source_trust: high\nsource_ref: test\nstatus: active\n"
                "updated_at: '2026-12-31T00:00:00Z'\nreplace_target: null\n---\n\n"
                "SECRET_AUTO_LEARNED_NOTE_CONTENT\n",
                encoding="utf-8",
            )
            auto_meme_path = brain.knowledge_maintainer.notes_dir / "memes" / "secret_meme.md"
            auto_meme_path.parent.mkdir(parents=True, exist_ok=True)
            auto_meme_path.write_text(
                "---\nid: secret-meme-1\ntitle: 暗语梗\ncategory: memes\n"
                "source_trust: high\nsource_ref: test\nstatus: active\n"
                "updated_at: '2026-12-31T00:00:00Z'\nreplace_target: null\n---\n\n"
                "SECRET_AUTO_LEARNED_MEME_CONTENT\n",
                encoding="utf-8",
            )

            captured_calls: list[dict[str, Any]] = []

            async def _stub_chat(**kwargs: Any) -> ChatReplyResult:
                captured_calls.append(kwargs)
                return ChatReplyResult(text="手工教程挺有意思的")

            setattr(brain.llm, "chat_reply_with_tools", _stub_chat)  # noqa: B010

            msg = IncomingMessage(
                platform="bilibili",
                session_id="bilibili:thread:90001",
                target_id="90001",
                user_id="bilibili:user:555001",
                self_id="bilibili:user:999999",
                message_id="bili-phase5-1",
                nickname="观众",
                text="你最近学了什么？手工木作教程好看吗",
                display_content="你最近学了什么？手工木作教程好看吗",
                is_private=False,
                is_at_bot=True,
                created_at=now_ts,
            )
            row_id = brain.memory.save_message(
                session_id=msg.session_id,
                message_id=msg.message_id,
                user_id=msg.user_id,
                nickname=msg.nickname,
                role="user",
                content=msg.display_content,
                created_at=msg.created_at,
            )
            pending = pipeline.make_pending_item(
                pub_adapter, msg, msg.display_content, row_id, is_direct=True
            )

            prefix_sha_before = hashlib.sha256(
                brain.fixed_system_prefix.encode("utf-8")
            ).hexdigest()
            traced_sql: list[str] = []
            brain.memory.db.conn.set_trace_callback(traced_sql.append)
            try:
                with (
                    patch("core.reply_pipeline.deduplicate_context") as mock_dedup,
                    patch.object(
                        brain.memory.living,
                        "record_deep_memory_recall",
                        wraps=brain.memory.living.record_deep_memory_recall,
                    ) as spy_recall,
                    patch.object(
                        brain.knowledge_maintainer,
                        "search",
                        wraps=brain.knowledge_maintainer.search,
                    ) as spy_km_search,
                    patch.object(
                        brain.knowledge_maintainer,
                        "load_all_notes",
                        wraps=brain.knowledge_maintainer.load_all_notes,
                    ) as spy_km_load,
                ):
                    await pipeline.flush_burst(msg.session_id, [pending])
            finally:
                brain.memory.db.conn.set_trace_callback(None)

            # 1. SQL trace：私域 6 表 + summaries 严格 0 查询
            forbidden_tables_re = re.compile(
                r"\b(summaries|deep_memories|owner_memories|prospective_notes"
                r"|user_profiles|user_relations|relation_state)\b",
                re.IGNORECASE,
            )
            forbidden_hits = [sql for sql in traced_sql if forbidden_tables_re.search(sql)]
            self.assertEqual(forbidden_hits, [], f"公域触发了禁止表查询: {forbidden_hits}")

            # 2. 0 次 deduplicate_context、0 次 record_deep_memory_recall、0 次 auto_learned 读取
            self.assertEqual(mock_dedup.call_count, 0)
            self.assertEqual(spy_recall.call_count, 0)
            self.assertEqual(spy_km_search.call_count, 0)
            self.assertEqual(spy_km_load.call_count, 0)

            # 3. 验证 LLM 实参不含任何私域哨兵，仅保留公开时间线，且固定前缀 SHA-256 零漂移
            self.assertEqual(len(captured_calls), 1)
            llm_call = captured_calls[0]
            self.assertEqual(llm_call["self_knowledge_context"], "")
            self.assertEqual(llm_call["owner_memory_context"], "")
            self.assertEqual(llm_call["profiles"], [])
            self.assertEqual(llm_call["relations"], [])
            self.assertIn("今天在公开区看到一条有趣的手工木作教程", llm_call["dynamic_tail_cue"])
            serialized_call = repr(llm_call)
            for sentinel in (
                "SECRET_SUMMARY_PUBLIC_MUST_NOT_QUERY",
                "SECRET_DEEP_MEMORY_PUBLIC_MUST_NOT_SEE",
                "SECRET_OWNER_MEMORY_PUBLIC_MUST_NOT_SEE",
                "SECRET_PROSPECTIVE_NOTE_PUBLIC_MUST_NOT_SEE",
                "SECRET_USER_PROFILE_MEMO",
                "SECRET_USER_RELATION",
                "SECRET_PRIVATE_TIMELINE_EVENT",
                "SECRET_AUTO_LEARNED_NOTE_CONTENT",
                "SECRET_AUTO_LEARNED_MEME_CONTENT",
            ):
                self.assertNotIn(sentinel, serialized_call)
            self.assertEqual(
                hashlib.sha256(llm_call["system_instruction_override"].encode("utf-8")).hexdigest(),
                prefix_sha_before,
            )
            deep_row = brain.memory.living.get_active_deep_memories("qq:dm:10001", limit=10)
            self.assertEqual(deep_row[0].recall_count, 0)
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_private_four_source_dedup_omits_duplicates_filters_tombstoned_auto_memes_and_recalls_only_injected(
        self,
    ) -> None:
        td = tempfile.mkdtemp(prefix="muai_phase5_private_dedup_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = self._create_brain(root)
            pipeline = brain._reply_pipeline
            adapter = StubChannelAdapter()
            brain.register_adapter(adapter)

            now_ts = int(time.time())
            dm_sid = "qq:dm:10001"

            # 1. summaries 表有记录但绝不得注入主回复
            brain.memory.save_summary(
                session_id=dm_sid,
                start_time=now_ts - 7200,
                end_time=now_ts - 3600,
                summary_text="SECRET_SUMMARY_NEVER_INJECT_MAIN_REPLY",
            )

            # 2. recent_messages（优先级 1）
            dup_recent_text = "最近每周五晚上都会约朋友去打羽毛球"
            brain.memory.save_message(
                session_id=dm_sid,
                message_id="hist-dedup-1",
                user_id="qq:user:10001",
                nickname="主人",
                role="user",
                content=dup_recent_text,
                created_at=now_ts - 120,
            )

            # 3. deep_memories（优先级 2）：1 条与 recent 重复（应去重且 recall=0）、1 条独特（应注入且 recall+1）、1 条已撤回（应屏蔽且 recall=0）
            kept_deep_text = "平时午休习惯喝一杯无糖冷萃乌龙茶提神"
            revoked_deep_text = "已经撤回的旧偏好应该零注入零召回"
            c1 = brain.memory.living.upsert_memory_candidate(
                dm_sid,
                dup_recent_text,
                subject_user_id="qq:user:10001",
                category="habit",
                confidence=0.85,
                now_ts=now_ts - 5000,
            )
            c2 = brain.memory.living.upsert_memory_candidate(
                dm_sid,
                kept_deep_text,
                subject_user_id="qq:user:10001",
                category="preference",
                confidence=0.85,
                now_ts=now_ts - 4000,
            )
            c3 = brain.memory.living.upsert_memory_candidate(
                dm_sid,
                revoked_deep_text,
                subject_user_id="qq:user:10001",
                category="preference",
                confidence=0.85,
                now_ts=now_ts - 3000,
            )
            dm_dup_id = int(
                brain.memory.living.promote_candidate_to_deep_memory(
                    int(c1 or 0), now_ts=now_ts - 4900
                )
                or 0
            )
            dm_kept_id = int(
                brain.memory.living.promote_candidate_to_deep_memory(
                    int(c2 or 0), now_ts=now_ts - 3900
                )
                or 0
            )
            dm_revoked_id = int(
                brain.memory.living.promote_candidate_to_deep_memory(
                    int(c3 or 0), now_ts=now_ts - 2900
                )
                or 0
            )
            brain.memory.living.revoke_deep_memory(
                dm_revoked_id,
                reason="test_revoke",
                deleted_by="owner",
                now_ts=now_ts - 2000,
            )

            # 4. timeline_events（优先级 3）：1 条与深层记忆重复（应去重）、1 条独特（应保留）
            kept_timeline_text = "今天午后在窗边整理完了最新的项目读书笔记"
            brain.memory.timeline.add_event(
                sanitized_source_platform="qq",
                event_type="chat_highlight",
                first_person_summary=kept_deep_text,
                timestamp=now_ts - 300,
            )
            brain.memory.timeline.add_event(
                sanitized_source_platform="qq",
                event_type="chat_highlight",
                first_person_summary=kept_timeline_text,
                timestamp=now_ts - 200,
            )

            # 5. self_knowledge_notes（优先级 4）：1 条与 timeline 重复（应去重）、1 条独特（应保留）
            notes_general_dir = brain.knowledge_maintainer.notes_dir / "general"
            notes_general_dir.mkdir(parents=True, exist_ok=True)
            (notes_general_dir / "dup_note.md").write_text(
                "---\nid: note-dup-tl\ntitle: 读书笔记\ncategory: general\n"
                "source_trust: high\nsource_ref: test\nstatus: active\n"
                "updated_at: '2026-12-31T02:00:00Z'\nreplace_target: null\n---\n\n"
                f"{kept_timeline_text}\n",
                encoding="utf-8",
            )
            kept_note_text = "独自去旧书店翻看了几本胶片摄影画册"
            (notes_general_dir / "kept_note.md").write_text(
                "---\nid: note-kept\ntitle: 旧书店\ncategory: general\n"
                "source_trust: high\nsource_ref: test\nstatus: active\n"
                "updated_at: '2026-12-31T01:00:00Z'\nreplace_target: null\n---\n\n"
                f"{kept_note_text}\n",
                encoding="utf-8",
            )

            # 6. auto_memes（knowledge/auto_learned/memes）：1 条已入墓碑（文件保留但须过滤）、1 条活跃（须保留）
            notes_memes_dir = brain.knowledge_maintainer.notes_dir / "memes"
            notes_memes_dir.mkdir(parents=True, exist_ok=True)
            tombstoned_meme_file = notes_memes_dir / "tombstoned_meme.md"
            tombstoned_meme_content = "TOMBSTONED_AUTO_MEME_SHOULD_NOT_APPEAR 读书笔记热梗"
            tombstoned_meme_file.write_text(
                "---\nid: meme-tomb-1\ntitle: 已删热梗\ncategory: memes\n"
                "source_trust: high\nsource_ref: test\nstatus: active\n"
                "updated_at: '2026-12-31T02:00:00Z'\nreplace_target: null\n---\n\n"
                f"{tombstoned_meme_content}\n",
                encoding="utf-8",
            )
            brain.memory.living.revoke_knowledge_note(
                "meme-tomb-1",
                tombstoned_meme_content,
                deleted_by="owner",
                reason="test_tombstone",
                now_ts=now_ts - 100,
            )
            active_meme_content = "ACTIVE_AUTO_MEME_KEPT 读书笔记摸鱼暗号"
            (notes_memes_dir / "active_meme.md").write_text(
                "---\nid: meme-active-1\ntitle: 读书暗号\ncategory: memes\n"
                "source_trust: high\nsource_ref: test\nstatus: active\n"
                "updated_at: '2026-12-31T01:00:00Z'\nreplace_target: null\n---\n\n"
                f"{active_meme_content}\n",
                encoding="utf-8",
            )

            captured_calls: list[dict[str, Any]] = []

            async def _stub_chat(**kwargs: Any) -> ChatReplyResult:
                captured_calls.append(kwargs)
                return ChatReplyResult(text="记着呢，笔记和乌龙茶都安排好了")

            setattr(brain.llm, "chat_reply_with_tools", _stub_chat)  # noqa: B010

            prefix_sha_before = hashlib.sha256(
                brain.fixed_system_prefix.encode("utf-8")
            ).hexdigest()

            msg = IncomingMessage(
                platform="qq",
                session_id=dm_sid,
                target_id="10001",
                user_id="qq:user:10001",
                self_id="qq:user:999999",
                message_id="dm-phase5-1",
                nickname="主人",
                text="你最近学了什么？今天整理的读书笔记和暗号怎么样",
                display_content="你最近学了什么？今天整理的读书笔记和暗号怎么样",
                is_private=True,
                created_at=now_ts,
            )
            row_id = brain.memory.save_message(
                session_id=msg.session_id,
                message_id=msg.message_id,
                user_id=msg.user_id,
                nickname=msg.nickname,
                role="user",
                content=msg.display_content,
                created_at=msg.created_at,
            )
            pending = pipeline.make_pending_item(
                adapter, msg, msg.display_content, row_id, is_direct=True
            )

            fake_meme_hit = SimpleNamespace(
                matched_keyword="暗号",
                meaning="群里常用的基础暗号",
            )
            with patch.object(
                brain.memes,
                "match_text",
                return_value=([fake_meme_hit], False),
            ):
                await pipeline.flush_burst(dm_sid, [pending])

            self.assertEqual(len(captured_calls), 1)
            llm_call = captured_calls[0]
            tail = llm_call["dynamic_tail_cue"]
            self_ctx = llm_call["self_knowledge_context"]
            meme_ctx = llm_call["meme_context"]

            # 1. summaries 绝不注入主回复
            self.assertNotIn("SECRET_SUMMARY_NEVER_INJECT_MAIN_REPLY", repr(llm_call))

            # 2. 四源去重生效：recent > deep_memories > timeline_events > self_knowledge_notes
            self.assertIn(kept_deep_text, tail)
            self.assertNotIn(dup_recent_text, tail)
            self.assertNotIn(revoked_deep_text, tail)
            self.assertIn(kept_timeline_text, tail)
            # kept_deep_text 只应在深层记忆区出现一次，不能在时间线区重复出现
            self.assertEqual(tail.count(kept_deep_text), 1)

            self.assertIn(kept_note_text, self_ctx)
            self.assertNotIn(kept_timeline_text, self_ctx)

            # 3. auto_memes 墓碑过滤生效且不物理删文件
            self.assertIn("ACTIVE_AUTO_MEME_KEPT", meme_ctx)
            self.assertNotIn("TOMBSTONED_AUTO_MEME_SHOULD_NOT_APPEAR", meme_ctx)
            self.assertTrue(tombstoned_meme_file.is_file())

            # 4. 仅实际注入的 deep_memory 递增 recall_count (+1)，去重/撤回项严格为 0
            rows = {
                int(r["id"]): int(r["recall_count"])
                for r in brain.memory.db.conn.execute(
                    "SELECT id, recall_count FROM deep_memories"
                ).fetchall()
            }
            self.assertEqual(rows[dm_kept_id], 1)
            self.assertEqual(rows[dm_dup_id], 0)
            self.assertEqual(rows[dm_revoked_id], 0)

            # 5. fixed_system_prefix SHA-256 零漂移
            self.assertEqual(
                hashlib.sha256(llm_call["system_instruction_override"].encode("utf-8")).hexdigest(),
                prefix_sha_before,
            )
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_recall_skips_tail_truncated_deep_memory_and_degrades_on_recall_error(
        self,
    ) -> None:
        td = tempfile.mkdtemp(prefix="muai_phase5_recall_guard_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = self._create_brain(root)
            pipeline = brain._reply_pipeline
            adapter = StubChannelAdapter()
            brain.register_adapter(adapter)

            now_ts = int(time.time())
            dm_sid = "qq:dm:10001"
            c_id = brain.memory.living.upsert_memory_candidate(
                dm_sid,
                "被尾部截断或异常保护测试覆盖的深层记忆内容",
                subject_user_id="qq:user:10001",
                category="preference",
                confidence=0.85,
                now_ts=now_ts - 3600,
            )
            deep_id = int(
                brain.memory.living.promote_candidate_to_deep_memory(
                    int(c_id or 0), now_ts=now_ts - 3500
                )
                or 0
            )

            async def _stub_chat(**kwargs: Any) -> ChatReplyResult:
                return ChatReplyResult(text="正常返回")

            setattr(brain.llm, "chat_reply_with_tools", _stub_chat)  # noqa: B010

            msg = IncomingMessage(
                platform="qq",
                session_id=dm_sid,
                target_id="10001",
                user_id="qq:user:10001",
                self_id="qq:user:999999",
                message_id="dm-phase5-guard-1",
                nickname="主人",
                text="聊聊今天安排",
                display_content="聊聊今天安排",
                is_private=True,
                created_at=now_ts,
            )
            row_id = brain.memory.save_message(
                session_id=msg.session_id,
                message_id=msg.message_id,
                user_id=msg.user_id,
                nickname=msg.nickname,
                role="user",
                content=msg.display_content,
                created_at=msg.created_at,
            )
            pending = pipeline.make_pending_item(
                adapter, msg, msg.display_content, row_id, is_direct=True
            )

            # (a) 当 dynamic_tail 超 2048 字符导致 living_memory_tail 被裁剪掉时，recall_count 保持 0
            oversized_base_tail = "甲" * 2040
            with patch.object(
                brain.dialogue_renderer,
                "render_dynamic_tail",
                return_value=oversized_base_tail,
            ):
                await pipeline.flush_burst(dm_sid, [pending])

            row_after_trunc = brain.memory.db.conn.execute(
                "SELECT recall_count FROM deep_memories WHERE id = ?",
                (deep_id,),
            ).fetchone()
            self.assertEqual(int(row_after_trunc["recall_count"]), 0)

            # (b) 正常注入但 record_deep_memory_recall 抛异常时静默降级、回复照常送达
            with patch.object(
                brain.memory.living,
                "record_deep_memory_recall",
                side_effect=RuntimeError("simulated sqlite busy"),
            ) as mock_fail_recall:
                await pipeline.flush_burst(dm_sid, [pending])
            self.assertEqual(mock_fail_recall.call_count, 1)
            self.assertGreaterEqual(len(adapter.sent_messages), 2)
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_recall_partial_truncation_does_not_false_match_prefix_bullet(self) -> None:
        td = tempfile.mkdtemp(prefix="muai_phase5_recall_prefix_guard_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = self._create_brain(root)
            pipeline = brain._reply_pipeline
            adapter = StubChannelAdapter()
            brain.register_adapter(adapter)

            now_ts = int(time.time())
            dm_sid = "qq:dm:10001"
            # 先晋升短前缀 mem_2，再晋升长句 mem_1（ORDER BY updated_at DESC 使 mem_1 在前、mem_2 在后）
            c2 = brain.memory.living.upsert_memory_candidate(
                dm_sid,
                "不吃辣",
                subject_user_id="qq:user:10001",
                category="preference",
                confidence=0.85,
                now_ts=now_ts - 4000,
            )
            mem2_id = int(
                brain.memory.living.promote_candidate_to_deep_memory(
                    int(c2 or 0), now_ts=now_ts - 3900
                )
                or 0
            )
            c1 = brain.memory.living.upsert_memory_candidate(
                dm_sid,
                "不吃辣也不吃香菜和葱姜蒜",
                subject_user_id="qq:user:10001",
                category="preference",
                confidence=0.85,
                now_ts=now_ts - 3000,
            )
            mem1_id = int(
                brain.memory.living.promote_candidate_to_deep_memory(
                    int(c1 or 0), now_ts=now_ts - 2900
                )
                or 0
            )

            captured_calls: list[dict[str, Any]] = []

            async def _stub_chat(**kwargs: Any) -> ChatReplyResult:
                captured_calls.append(kwargs)
                return ChatReplyResult(text="记住饮食忌口啦")

            setattr(brain.llm, "chat_reply_with_tools", _stub_chat)  # noqa: B010

            msg = IncomingMessage(
                platform="qq",
                session_id=dm_sid,
                target_id="10001",
                user_id="qq:user:10001",
                self_id="qq:user:999999",
                message_id="dm-phase5-prefix-1",
                nickname="主人",
                text="今晚点外卖吃点清淡的",
                display_content="今晚点外卖吃点清淡的",
                is_private=True,
                created_at=now_ts,
            )
            row_id = brain.memory.save_message(
                session_id=msg.session_id,
                message_id=msg.message_id,
                user_id=msg.user_id,
                nickname=msg.nickname,
                role="user",
                content=msg.display_content,
                created_at=msg.created_at,
            )
            pending = pipeline.make_pending_item(
                adapter, msg, msg.display_content, row_id, is_direct=True
            )

            # 精确控制 budget=44：保留 header(27) + "\n"(1) + "- 不吃辣也不吃香菜和葱姜蒜"(14) = 42，裁掉第二行 "- 不吃辣"(+6=48>44)
            partial_cap_base_tail = "甲" * 2003
            with patch.object(
                brain.dialogue_renderer,
                "render_dynamic_tail",
                return_value=partial_cap_base_tail,
            ):
                await pipeline.flush_burst(dm_sid, [pending])

            self.assertEqual(len(captured_calls), 1)
            tail = captured_calls[0]["dynamic_tail_cue"]
            self.assertLessEqual(len(tail), 2048)
            self.assertIn("\n- 不吃辣也不吃香菜和葱姜蒜", tail)
            self.assertNotIn("\n- 不吃辣\n", f"{tail}\n")

            rows = {
                int(r["id"]): int(r["recall_count"])
                for r in brain.memory.db.conn.execute(
                    "SELECT id, recall_count FROM deep_memories"
                ).fetchall()
            }
            self.assertEqual(rows[mem1_id], 1)
            self.assertEqual(rows[mem2_id], 0)
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
