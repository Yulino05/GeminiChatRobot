"""v0.5.2 核心瘦身重构兼容性与跨模块串联冒烟测试（100% 离线，仅 Mock LLM 与 HTTP）。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

import tests  # noqa: F401
from core.brain import (
    BotBrain,
    InstanceNotReadyError,
)
from core.brain_dispatch import dispatch_private_message
from core.brain_runtime import BrainRuntime
from core.commands import (
    _ADMIN_CMDS,
    _OWNER_MEMORY_CMDS,
    CommandContext,
    CommandHandler,
    extract_command_text,
)
from core.config import Settings
from core.identifiers import ExternalMessageId, ExternalMessageIdInput
from core.learning_scheduler import LearningScheduler
from core.llm import ChatReplyResult, GeminiLLM, ModelGateway
from core.llm_context import format_history, format_profiles, format_relations
from core.persona import DEFAULT_CUE_POOL as PERSONA_DEFAULT_CUE_POOL
from core.persona import DialogueCueRenderer as PersonaDialogueCueRenderer
from core.persona import PhysicalSignal as PersonaPhysicalSignal
from core.persona import StateEngine as PersonaStateEngine
from core.persona.cue_renderer import (
    DEFAULT_CUE_POOL,
    MAX_TONE_CUE_CHARS,
    PUBLIC_ALLOWED_CUE_LEVELS,
    SATIETY_HUNGRY_CUES,
    SATIETY_STUFFED_CUES,
    DialogueCueRenderer,
    StateSlots,
    ToneCueResult,
)
from core.persona.cue_renderer import DEFAULT_CUE_POOL as CUE_DEFAULT_CUE_POOL
from core.persona.cue_renderer import MAX_TONE_CUE_CHARS as CUE_MAX_TONE_CUE_CHARS
from core.persona.cue_renderer import PUBLIC_ALLOWED_CUE_LEVELS as CUE_PUBLIC_ALLOWED_CUE_LEVELS
from core.persona.cue_renderer import DialogueCueRenderer as CueDialogueCueRenderer
from core.persona.cue_renderer import StateSlots as CueStateSlots
from core.persona.cue_renderer import ToneCueResult as CueToneCueResult
from core.persona.state import StateEngine
from core.persona.state_math import PhysicalSignal as StateMathPhysicalSignal
from core.protocol import (
    AdapterCapabilities,
    ChannelAdapter,
    ExecutionResult,
    IncomingMessage,
    PlatformAdapter,
    PublishGate,
    SessionScope,
    TaskSchedule,
)
from core.reply_pipeline import ReplyPipeline, _BurstSummary, _PendingMessageItem
from core.trigger_policy import TriggerPolicy, _TriggerDecision
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    close_brain_databases,
    seal_fixture_instance,
)


class _SmokeAdapter(PlatformAdapter):
    platform_name = "qq"

    def __init__(self) -> None:
        self.capabilities = AdapterCapabilities(
            supports_proactive=True,
            proactive_window_hours=None,
            supports_markdown=False,
            is_public_channel=False,
        )
        self.sent_texts: list[tuple[str, str, bool]] = []

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: ExternalMessageIdInput = None,
    ) -> ExternalMessageId | None:
        self.sent_texts.append((target_id, text, is_private))
        return str(8000 + len(self.sent_texts))

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Any = (),
    ) -> ExternalMessageId | None:
        return None


def _cleanup_readonly_snapshots(tmp_root: Path) -> None:
    clear_readonly_tree(tmp_root)


class TestRefactorCompatibilityAndPipeline(unittest.TestCase):
    """验证 v0.5.2 三阶段拆分后的全量导出兼容与真实 SQLite 跨协作器串联链路。"""

    def test_public_exports_and_zero_circular_imports(self) -> None:
        # 1. core.commands 包导出兼容
        self.assertIsNotNone(CommandHandler)
        self.assertIsNotNone(CommandContext)
        self.assertTrue(callable(extract_command_text))
        self.assertIn("/状态", _ADMIN_CMDS)
        self.assertIn("/主人记忆", _OWNER_MEMORY_CMDS)

        # 2. core.brain 与三大平级协作器导出兼容
        self.assertIsNotNone(BotBrain)
        self.assertIsNotNone(InstanceNotReadyError)
        self.assertIsNotNone(_PendingMessageItem)
        self.assertIsNotNone(_BurstSummary)
        self.assertIsNotNone(_TriggerDecision)
        self.assertIsNotNone(LearningScheduler)
        self.assertIsNotNone(TriggerPolicy)
        self.assertIsNotNone(ReplyPipeline)

        # 3. core.persona 与 cue_renderer 使用同一组规范实现
        self.assertIs(DialogueCueRenderer, CueDialogueCueRenderer)
        self.assertIs(DialogueCueRenderer, PersonaDialogueCueRenderer)
        self.assertIs(StateEngine, PersonaStateEngine)
        self.assertIs(DEFAULT_CUE_POOL, CUE_DEFAULT_CUE_POOL)
        self.assertIs(DEFAULT_CUE_POOL, PERSONA_DEFAULT_CUE_POOL)
        self.assertEqual(MAX_TONE_CUE_CHARS, CUE_MAX_TONE_CUE_CHARS)
        self.assertEqual(PUBLIC_ALLOWED_CUE_LEVELS, CUE_PUBLIC_ALLOWED_CUE_LEVELS)
        self.assertIs(StateSlots, CueStateSlots)
        self.assertIs(ToneCueResult, CueToneCueResult)
        self.assertTrue(SATIETY_HUNGRY_CUES)
        self.assertTrue(SATIETY_STUFFED_CUES)

    def test_phase3_pure_helper_exports_remain_compatible(self) -> None:
        self.assertIs(GeminiLLM, ModelGateway)
        self.assertIs(PersonaPhysicalSignal, StateMathPhysicalSignal)
        self.assertEqual(GeminiLLM._format_history([]), format_history([]))
        self.assertEqual(GeminiLLM._format_profiles([]), format_profiles([]))
        self.assertEqual(GeminiLLM._format_relations([]), format_relations([]))

    def test_phase3_brain_runtime_helpers_keep_contract(self) -> None:
        runtime = BrainRuntime(bot_sent_cache_size=2, seen_event_cache_size=2)
        self.assertFalse(runtime.is_duplicate_event_message("qq:group:100001", 42))
        self.assertTrue(runtime.is_duplicate_event_message("qq:group:100001", "42"))
        self.assertFalse(runtime.is_duplicate_event_message("qq:group:100002", "42"))
        self.assertEqual(runtime.remember_bot_sent_id(99), "99")
        self.assertIs(
            runtime.get_session_lock("qq:group:100001"), runtime.get_session_lock("qq:group:100001")
        )
        self.assertTrue(callable(dispatch_private_message))

    def test_phase3_runtime_contracts_keep_protocol_boundaries(self) -> None:
        adapter = _SmokeAdapter()
        self.assertIsInstance(adapter, ChannelAdapter)
        message = IncomingMessage(
            platform="qq",
            session_id="qq:dm:10001",
            target_id="10001",
            user_id="10001",
            self_id="999999",
            message_id="m-1",
            nickname="主公",
            text="你好",
            display_content="你好",
            is_private=True,
        )
        scope = message.scope_for(adapter)
        self.assertIsInstance(scope, SessionScope)
        self.assertTrue(scope.is_private)
        self.assertFalse(scope.is_group)

        completed: ExecutionResult[str] = ExecutionResult.completed("ok")
        failed: ExecutionResult[None] = ExecutionResult.failed("offline")
        self.assertTrue(completed.ok)
        self.assertEqual(completed.value, "ok")
        self.assertFalse(failed.success)
        self.assertEqual(failed.error, "offline")

        public_scope = SessionScope(
            platform="bilibili",
            session_id="bilibili:group:1",
            target_id="1",
            is_public_channel=True,
        )
        publish = PublishGate().evaluate(
            public_scope,
            has_reply_text=True,
            split_enabled=True,
        )
        self.assertTrue(publish.ok)
        self.assertIsNotNone(publish.value)
        self.assertFalse(publish.value.split_bubbles if publish.value else True)

        schedule = TaskSchedule(interval_seconds=10)
        self.assertTrue(schedule.due(0))
        schedule.mark_run(0)
        self.assertFalse(schedule.due(9))
        self.assertTrue(schedule.due(10))
        schedule.reset()
        self.assertTrue(schedule.due(0))

    def test_end_to_end_collaborators_pipeline_with_real_sqlite(self) -> None:
        """串联验证：BotBrain 装配三大协作器 -> 群聊直呼触发 TriggerPolicy -> ReplyPipeline 生成记录 -> LearningScheduler 调度学习。"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                instances_dir = tmp_root / "instances"
                env_path = tmp_root / ".env"
                env_path.write_text("", encoding="utf-8")
                seal_fixture_instance(instances_dir)

                cfg = Settings(
                    env_path=env_path,
                    runtime_dir=tmp_root / "runtime",
                    logs_dir=tmp_root / "logs",
                    instances_dir=instances_dir,
                    personas_dir=FIXTURE_PERSONAS_DIR,
                )
                cfg.active_instance_id = FIXTURE_INSTANCE_ID
                cfg.allowed_groups = {"qq:group:100001"}
                cfg.allowed_private_users = {"qq:user:10001"}
                cfg.owner_users = {"qq:user:10001"}
                cfg.admin_users = {"qq:user:10001"}
                cfg.bot_name = "极其猫"
                cfg.bot_aliases = ["极其猫", "暮暮"]
                cfg.command_prefix = "暮暮"
                cfg.random_reply_probability = 0.0
                cfg.reply_delay_range = (0.0, 0.0)
                cfg.followup_delay_range = (0.0, 0.0)
                cfg.message_debounce_seconds = 0.01
                cfg.followup_debounce_seconds = 0.01
                cfg.interest_evolution_interval_messages = 1
                cfg.self_knowledge_interval_messages = 999
                cfg.enable_daily_reflection = False
                cfg.enable_weekly_drift_check = False

                brain = BotBrain(cfg)
                self.assertIsInstance(brain._learning_scheduler, LearningScheduler)
                self.assertIsInstance(brain._trigger_policy, TriggerPolicy)
                self.assertIsInstance(brain._reply_pipeline, ReplyPipeline)

                adapter = _SmokeAdapter()

                async def _fake_chat_reply(**kwargs: Any) -> ChatReplyResult:
                    return ChatReplyResult(
                        text="主公叫咱来啦喵~",
                        thinking_level="low",
                        latency_sec=0.05,
                    )

                async def _fake_structured_json(
                    *,
                    prompt: str,
                    response_schema: dict[str, Any],
                    operation: str = "",
                    **kwargs: Any,
                ) -> Any:
                    if operation == "兴趣演化":
                        return [
                            {
                                "topic": "星际航行",
                                "delta": 10,
                                "origin_type": "group_chat",
                                "origin_note": "群聊直呼",
                                "stance_note": "很有意思",
                            }
                        ]
                    return []

                setattr(brain.llm, "chat_reply_with_tools", _fake_chat_reply)  # noqa: B010
                setattr(brain.llm, "generate_structured_json", _fake_structured_json)  # noqa: B010

                async def _run() -> None:
                    try:
                        now_ts = int(datetime(2026, 12, 25, 14, 0).timestamp())
                        # 1) 群聊直呼 -> TriggerPolicy 穿透窗口门控 -> ReplyPipeline 生成并落库
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id="qq:group:100001",
                                target_id="100001",
                                user_id="qq:user:10001",
                                self_id="qq:user:999999",
                                message_id=9101,
                                nickname="主公",
                                text="暮暮 今天聊星际航行吗",
                                display_content="暮暮 今天聊星际航行吗",
                                is_private=False,
                                is_at_bot=True,
                                created_at=now_ts,
                            ),
                            adapter,
                        )
                        await asyncio.sleep(0.08)

                        self.assertEqual(len(adapter.sent_texts), 1)
                        self.assertIn("主公叫咱来啦喵~", adapter.sent_texts[0][1])
                        msgs = brain.memory.get_recent_messages("qq:group:100001", limit=10)
                        self.assertEqual(len(msgs), 2)
                        self.assertEqual(msgs[0].role, "user")
                        self.assertEqual(msgs[1].role, "assistant")

                        # 2) LearningScheduler 调度学习并写入真实 SQLite interests 表
                        summary = await brain.run_learning_tick(now_ts=now_ts + 10)
                        self.assertEqual(summary["interests_updated"], 1)
                        it = brain.memory.interests.find_by_normalized_topic("星际航行")
                        self.assertIsNotNone(it)
                        assert it is not None
                        self.assertAlmostEqual(it.score, 55.0, places=2)
                    finally:
                        await brain.shutdown()

                asyncio.run(_run())
            finally:
                close_brain_databases(brain)
                _cleanup_readonly_snapshots(tmp_root)


if __name__ == "__main__":
    unittest.main()
