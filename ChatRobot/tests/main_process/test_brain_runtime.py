"""MUAI 唯一路径运行态与防篡改综合测试（全程 Mock LLM，零外部 API 调用）。"""

# 测试中的运行时替身需要给实例方法注入异步 stub。
# mypy: disable-error-code=method-assign

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import tempfile
import unittest
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from core.brain import BotBrain, InstanceNotReadyError
from core.cognition import (
    PUBLIC_CHANNEL_GUIDANCE_HINT,
    ExpressionPlan,
    ExpressionPlanner,
)
from core.config import Settings
from core.context_attention import AttentionKeywordRule
from core.llm import ChatReplyResult, ModelGateway
from core.llm_providers.openai_compat import OpenAICompatProvider
from core.memory import MemoryStore
from core.pacing import BotPeerBreaker
from core.persona import (
    PROACTIVE_SCHEMA,
    PhysicalSignal,
    SnapshotTamperedError,
)
from core.protocol import AdapterCapabilities, IncomingMessage
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    StubChannelAdapter,
    clear_readonly_tree,
    seal_fixture_instance,
)

_DEFAULT_RUNTIME_ENV: tuple[str, ...] = (
    "BOT_NAME=极其猫",
    "COMMAND_PREFIX=暮暮",
    "ALLOWED_GROUPS=100001",
    "ALLOWED_PRIVATE_USERS=10001",
    "OWNER_QQ=10001",
    "ADMIN_USERS=10001",
    "REPLY_DELAY_SECONDS=0-0",
    "FOLLOWUP_DELAY_SECONDS=0-0",
    "GROUP_COOLDOWN_SECONDS=0",
    "DIRECT_COOLDOWN_SECONDS=0",
    "MESSAGE_DEBOUNCE_SECONDS=0.02",
    "FOLLOWUP_DEBOUNCE_SECONDS=0.02",
    "KB_AUTO_SEARCH=false",
    "AUTO_PROFILE_GROWTH=false",
    "LLM_ERROR_NOTIFY_OWNER=false",
)


@dataclass
class _BrainHarness:
    root: Path
    cfg: Settings
    brain: BotBrain
    adapter: StubChannelAdapter


class TestBrainRuntime(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def _brain_harness(
        self,
        *,
        env_lines: tuple[str, ...] = _DEFAULT_RUNTIME_ENV,
        configure_cfg: Callable[[Settings], None] | None = None,
        register_default_adapter: bool = True,
    ) -> AsyncIterator[_BrainHarness]:
        td = tempfile.mkdtemp(prefix="muai_runtime_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            env_file = root / ".env"
            env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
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
            if configure_cfg is not None:
                configure_cfg(cfg)
            brain = BotBrain(cfg)
            adapter = StubChannelAdapter()
            if register_default_adapter:
                brain.register_adapter(adapter)
            yield _BrainHarness(root=root, cfg=cfg, brain=brain, adapter=adapter)
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_openai_compat_brain_private_public_lifecycle(self) -> None:
        """用真实 BotBrain 串联兼容网关，保持公域隔离并验证优雅关闭。"""
        env_lines = (
            "BOT_NAME=极其猫",
            "ALLOWED_GROUPS=bilibili:group:998877",
            "ALLOWED_PRIVATE_USERS=qq:user:10001",
            "OWNER_QQ=10001",
            "LLM_PROVIDER=openai_compat",
            "OPENAI_COMPAT_BASE_URL=http://compat.test",
            "OPENAI_COMPAT_MODEL=compat-chat",
            "ENABLE_TOKEN_LEDGER=true",
            "REPLY_DELAY_SECONDS=0-0",
            "FOLLOWUP_DELAY_SECONDS=0-0",
            "MESSAGE_DEBOUNCE_SECONDS=0.01",
            "FOLLOWUP_DEBOUNCE_SECONDS=0.01",
            "GROUP_COOLDOWN_SECONDS=0",
            "DIRECT_COOLDOWN_SECONDS=0",
            "LLM_ERROR_NOTIFY_OWNER=false",
        )
        captured: list[dict[str, Any]] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            captured.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": "兼容通道回复"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 3},
                },
            )

        async with self._brain_harness(env_lines=env_lines) as h:
            client = httpx.AsyncClient(
                base_url="http://compat.test",
                transport=httpx.MockTransport(handler),
            )
            h.brain.llm.provider = OpenAICompatProvider(
                base_url="http://compat.test",
                model="compat-chat",
                client=client,
            )
            public_adapter = StubChannelAdapter(
                AdapterCapabilities(
                    supports_proactive=False,
                    supports_markdown=False,
                    is_public_channel=True,
                ),
                platform_name="bilibili",
            )
            h.brain.register_adapter(public_adapter)
            original_owner_context = h.brain._build_owner_memory_context
            try:
                await h.brain.handle_incoming(
                    IncomingMessage(
                        platform="qq",
                        session_id="qq:dm:10001",
                        target_id="10001",
                        user_id="qq:user:10001",
                        self_id="qq:user:999999",
                        message_id="private-1",
                        nickname="主人",
                        text="你好",
                        display_content="你好",
                        is_private=True,
                    ),
                    h.adapter,
                )
                await asyncio.sleep(0.08)
                self.assertEqual(len(h.adapter.sent_messages), 1)

                h.brain.memory.save_message(
                    session_id="qq:dm:10001",
                    user_id="qq:user:10001",
                    nickname="主人",
                    role="user",
                    content="私密银行卡密码不应进入公域",
                )

                def _public_owner_context_forbidden(**kwargs: Any) -> str:
                    del kwargs
                    raise AssertionError("public channel must skip owner memory context")

                h.brain._build_owner_memory_context = _public_owner_context_forbidden
                await h.brain.handle_incoming(
                    IncomingMessage(
                        platform="bilibili",
                        session_id="bilibili:group:998877",
                        target_id="998877",
                        user_id="bilibili:user:555001",
                        self_id="bilibili:user:999999",
                        message_id="public-1",
                        nickname="路人",
                        text="/状态 公开问题",
                        display_content="/状态 公开问题",
                        is_private=False,
                        is_at_bot=True,
                    ),
                    public_adapter,
                )
                await asyncio.sleep(0.08)
                self.assertEqual(len(public_adapter.sent_messages), 1)
                public_request = captured[-1]
                self.assertNotIn("tools", public_request)
                self.assertNotIn("银行卡密码", json.dumps(public_request, ensure_ascii=False))
                self.assertTrue(public_adapter.sent_messages[0][2] is False)
                ledger_files = list((h.root / "logs").glob("token_usage_*.jsonl"))
                self.assertTrue(ledger_files)
                ledger_rows = [
                    json.loads(line)
                    for line in ledger_files[0].read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                self.assertTrue(any(row.get("provider") == "openai_compat" for row in ledger_rows))
            finally:
                h.brain._build_owner_memory_context = original_owner_context
                await h.brain.llm.aclose()
                await h.brain.llm.aclose()
                self.assertTrue(client.is_closed)

    def test_brain_fail_fast_missing_or_tampered_instance(self) -> None:
        td = tempfile.mkdtemp(prefix="muai_failfast_")
        try:
            root = Path(td)
            env_file = root / ".env"
            env_file.write_text("BOT_NAME=极其猫\n", encoding="utf-8")
            instances_dir = root / "instances"

            cfg = Settings(
                env_path=env_file,
                personas_dir=FIXTURE_PERSONAS_DIR,
                instances_dir=instances_dir,
                active_instance_id=FIXTURE_INSTANCE_ID,
            )
            with self.assertRaises(InstanceNotReadyError) as ctx:
                BotBrain(cfg)
            self.assertIn("尚未封存", str(ctx.exception))

            sealed = seal_fixture_instance(instances_dir)
            os.chmod(sealed.snapshot_path, stat.S_IWRITE | stat.S_IREAD)
            original_snapshot = sealed.snapshot_path.read_text(encoding="utf-8")
            tampered_snapshot = original_snapshot.replace("日常测试伙伴", "篡改角色")
            self.assertNotEqual(original_snapshot, tampered_snapshot)
            sealed.snapshot_path.write_text(tampered_snapshot, encoding="utf-8")
            with self.assertRaises(SnapshotTamperedError):
                BotBrain(cfg)
        finally:
            clear_readonly_tree(Path(td))
            shutil.rmtree(td, ignore_errors=True)

    async def test_status_commands_work_during_sleep_and_hide_owner_signal_note(self) -> None:
        async with self._brain_harness() as h:
            secret_note = "主人昨晚情绪低落私密线索"
            st = h.brain.state_engine.get_state()
            st.energy = 10.0
            st.activity_mode = "休眠"
            st.owner_signal_note = secret_note
            st.owner_signal_expires_ts = int(datetime(2027, 1, 1).timestamp())
            h.brain.state_engine.save_state(st)

            for cmd_text in ("暮暮 /帮助", "暮暮 /状态", "暮暮 /状态 详细", "暮暮 /静音"):
                await h.brain.handle_incoming(
                    IncomingMessage(
                        platform="qq",
                        session_id="qq:group:100001",
                        target_id="100001",
                        user_id="qq:user:10001",
                        self_id="qq:user:999999",
                        message_id=None,
                        nickname="主人",
                        text=cmd_text,
                        display_content=cmd_text,
                        is_private=False,
                    ),
                    h.adapter,
                )
            self.assertEqual(len(h.adapter.sent_messages), 4)

            status_text = h.adapter.sent_messages[1][1]
            self.assertNotIn(secret_note, status_text)
            self.assertNotIn("社交电量", status_text)
            expected_order = [
                "- 当前版本：",
                "- 模型：",
                "- 当前情绪：",
                "- 当前饱食度：",
                "- 本会话记录：",
                "- 本次启动累计回复：",
                "- 识图缓存：",
                "- 插话概率：",
            ]
            positions = [status_text.index(label) for label in expected_order]
            self.assertEqual(positions, sorted(positions))

            detail_text = h.adapter.sent_messages[2][1]
            self.assertNotIn(secret_note, detail_text)
            self.assertIn(f"MUAI 实例：{FIXTURE_INSTANCE_ID}", detail_text)
            self.assertIn("LLM 异常监控：", detail_text)
            self.assertIn("- 当前情绪：", detail_text)
            self.assertIn("社交电量", detail_text)

    async def test_owner_signal_triggers_p6_only_in_owner_dm_without_leaking_text(self) -> None:
        async with self._brain_harness() as h:
            secret_note = "主人昨晚情绪低落私密线索"
            st = h.brain.state_engine.get_state()
            st.energy = 80.0
            st.social_battery = 80.0
            st.mood = 55.0
            st.activity_mode = "活跃"
            st.owner_signal_note = secret_note
            st.owner_signal_expires_ts = int(datetime(2027, 1, 1).timestamp())
            h.brain.state_engine.save_state(st)

            now_ts = int(datetime(2026, 12, 24, 15, 0).timestamp())
            grp_cue = h.brain.state_engine.synthesize_tone_cue(
                PhysicalSignal(
                    session_id="qq:group:100001",
                    user_id="qq:user:20001",
                    text="嗯",
                    now_ts=now_ts,
                    local_hour=15,
                    sender_avg_chars=20.0,
                    is_owner_dm=False,
                )
            )
            self.assertNotEqual(grp_cue.level, "P6")

            dm_cue = h.brain.state_engine.synthesize_tone_cue(
                PhysicalSignal(
                    session_id="qq:dm:10001",
                    user_id="qq:user:10001",
                    text="嗯还好",
                    now_ts=now_ts,
                    local_hour=15,
                    sender_avg_chars=20.0,
                    is_owner_dm=True,
                )
            )
            self.assertEqual(dm_cue.level, "P6")
            tail = h.brain.dialogue_renderer.render_dynamic_tail(dm_cue, [])
            self.assertNotIn(secret_note, tail)

    async def test_interest_attention_merge_and_decay_preserve_manual_rules(self) -> None:
        async with self._brain_harness() as h:
            now_ts = int(datetime(2026, 12, 24, 15, 0).timestamp())
            manual_rules = [
                AttentionKeywordRule(keywords=["星际公民"], weight=0.4, source="manual")
            ]
            h.brain.memory.interests.upsert_interest(
                topic="手冲咖啡",
                score=63.0,
                origin_type="owner_shared",
                last_mentioned_ts=now_ts - 10 * 86400,
                updated_at=now_ts - 10 * 86400,
            )
            merged_before = h.brain.interest_service.merge_with_attention_rules(manual_rules)
            self.assertEqual(
                [r.keywords for r in merged_before if r.source == "interest"],
                [["手冲咖啡"]],
            )

            h.brain.interest_service.decay_stale_interests(
                now_ts, inactive_days=7, decay_points=5.0
            )
            merged_after = h.brain.interest_service.merge_with_attention_rules(manual_rules)
            self.assertEqual(
                [r.keywords for r in merged_after if r.source == "manual"], [["星际公民"]]
            )
            self.assertEqual([r for r in merged_after if r.source == "interest"], [])

    async def test_background_llm_failure_reports_errors_without_dirtying_state(self) -> None:
        async with self._brain_harness() as h:
            now_ts = int(datetime(2026, 12, 24, 15, 0).timestamp())
            st = h.brain.state_engine.get_state()
            st.energy = 80.0
            st.social_battery = 80.0
            st.mood = 55.0
            st.activity_mode = "活跃"
            h.brain.state_engine.save_state(st)

            h.brain.memory.timeline.add_event(
                event_type="watched_video",
                first_person_summary="看到个很有意思的复古主机修复视频",
                sanitized_source_platform="bili",
                timestamp=now_ts - 1800,
            )
            h.brain.memory.save_message(
                session_id="qq:dm:10001",
                user_id="qq:user:10001",
                nickname="主人",
                role="user",
                content="刚才聊了会儿",
                created_at=now_ts - 3600,
            )

            def _boom_client() -> Any:
                raise RuntimeError("503 UNAVAILABLE mock backend error")

            h.brain.llm._get_client = _boom_client
            err_before = h.brain.llm.error_reporter.total_errors

            proactive_res = await h.brain.run_proactive_tick(now_ts=now_ts, local_hour=15)
            self.assertEqual(len(proactive_res), 1)
            self.assertFalse(proactive_res[0].sent)
            self.assertGreater(h.brain.llm.error_reporter.total_errors, err_before)
            self.assertEqual(h.brain.state_engine.get_state().consecutive_ignored, 0)
            self.assertEqual(
                len(h.brain.memory.timeline.get_unshared_events(event_types=("watched_video",))),
                1,
            )

            refl_res = await h.brain.reflection_service.run_daily_reflection(
                now_ts=int(datetime(2026, 12, 25, 3, 30).timestamp()),
                force=True,
            )
            self.assertIsNone(refl_res)
            self.assertEqual(h.brain.state_engine.get_state().last_reflection_ts, 0)

    async def test_fixed_prefix_is_byte_identical_and_proactive_strips_markdown(self) -> None:
        async with self._brain_harness() as h:
            now_ts = int(datetime(2026, 12, 24, 15, 0).timestamp())
            st = h.brain.state_engine.get_state()
            st.energy = 80.0
            st.social_battery = 80.0
            st.mood = 55.0
            st.activity_mode = "活跃"
            h.brain.state_engine.save_state(st)

            mat_id = h.brain.memory.timeline.add_event(
                event_type="watched_video",
                first_person_summary="看到个很有意思的复古主机修复视频",
                sanitized_source_platform="bili",
                timestamp=now_ts - 1800,
            )
            h.brain.memory.save_message(
                session_id="qq:dm:10001",
                user_id="qq:user:10001",
                nickname="主人",
                role="user",
                content="刚才聊了会儿",
                created_at=now_ts - 3600,
            )

            captured_prefixes: list[bytes] = []

            async def _capture_chat(**kwargs: Any) -> ChatReplyResult:
                captured_prefixes.append(kwargs["system_instruction_override"].encode("utf-8"))
                return ChatReplyResult(text="测试回复喵")

            h.brain.llm.chat_reply_with_tools = _capture_chat
            for idx in range(2):
                await h.brain.handle_incoming(
                    IncomingMessage(
                        platform="qq",
                        session_id="qq:dm:10001",
                        target_id="10001",
                        user_id="qq:user:10001",
                        self_id="qq:user:999999",
                        message_id=None,
                        nickname="主人",
                        text=f"第{idx + 1}轮测试",
                        display_content=f"第{idx + 1}轮测试",
                        is_private=True,
                    ),
                    h.adapter,
                )
                await asyncio.sleep(0.08)
            self.assertGreaterEqual(len(captured_prefixes), 2)
            self.assertEqual(captured_prefixes[0], captured_prefixes[1])

            ok_m, r_m, _ = h.brain.lifecycle_scheduler.check_hard_gates(
                capabilities=h.adapter.capabilities,
                now_ts=now_ts,
                last_chat_ts=now_ts - 600,
                local_hour=15,
                is_muted=True,
            )
            self.assertFalse(ok_m)
            self.assertEqual(r_m, "session_muted_blocked")

            async def _ok_proactive(prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
                del prompt
                self.assertEqual(schema, PROACTIVE_SCHEMA)
                return {
                    "hook_quality": "strong",
                    "should_send": True,
                    "message": "刚刷到个**复古主机修复**视频，太解压啦！",
                    "material_id": str(mat_id),
                    "timeline_note": "分享了主机修复视频",
                }

            h.brain.lifecycle_scheduler._llm_caller = _ok_proactive
            sent_before = len(h.adapter.sent_messages)
            tick_ok = await h.brain.run_proactive_tick(now_ts=now_ts + 4000, local_hour=16)
            self.assertEqual(len(tick_ok), 1)
            self.assertTrue(tick_ok[0].sent)
            self.assertEqual(len(h.adapter.sent_messages), sent_before + 1)
            self.assertEqual(h.adapter.sent_messages[-1][1], "刚刷到个复古主机修复视频，太解压啦！")

    def _configure_learning_cfg(self, cfg: Settings) -> None:
        cfg.allowed_groups = {"qq:group:100001"}
        cfg.allowed_private_users = {"qq:user:10001"}
        cfg.owner_users = {"qq:user:10001"}
        cfg.admin_users = {"qq:user:10001"}
        cfg.enable_auto_learning_loop = True
        cfg.enable_windowed_listening = False
        cfg.interest_evolution_interval_messages = 5
        cfg.self_knowledge_interval_messages = 5
        cfg.reflection_trigger_hour = 3
        cfg.random_reply_probability = 0.0
        cfg.reply_delay_range = (0.0, 0.0)
        cfg.followup_delay_range = (0.0, 0.0)
        cfg.message_debounce_seconds = 0.02
        cfg.followup_debounce_seconds = 0.02

    async def test_long_term_learning_tick_updates_modules_and_preserves_counts_on_failure(
        self,
    ) -> None:
        async with self._brain_harness(
            env_lines=(),
            configure_cfg=self._configure_learning_cfg,
            register_default_adapter=False,
        ) as h:
            await h.brain.start_background_services()
            learning_loop_task = h.brain.runtime_ctx.learning_loop_task
            self.assertIsNotNone(learning_loop_task)
            assert learning_loop_task is not None
            self.assertFalse(learning_loop_task.done())

            run_ts = int(datetime(2026, 12, 25, 3, 30).timestamp())
            h.brain.memory.interests.upsert_interest(
                topic="冷门旧话题",
                score=70.0,
                origin_type="group_chat",
                last_mentioned_ts=run_ts - 10 * 86400,
                updated_at=run_ts - 10 * 86400,
            )
            h.brain.memory.save_message(
                session_id="qq:dm:10001",
                user_id="qq:user:10001",
                nickname="主人",
                role="user",
                content="这是私密银行卡密码绝不外传",
                created_at=run_ts - 600,
            )
            for i in range(5):
                await h.brain.handle_incoming(
                    IncomingMessage(
                        platform="qq",
                        session_id="qq:group:100001",
                        target_id="100001",
                        user_id="qq:user:20001",
                        self_id="qq:user:999999",
                        message_id=9000 + i,
                        nickname="群友甲",
                        text=f"大家最近都在玩机械键盘客制化第{i + 1}期",
                        display_content=f"大家最近都在玩机械键盘客制化第{i + 1}期",
                        is_private=False,
                        created_at=run_ts - 300 + i * 10,
                    ),
                    h.adapter,
                )

            seen_prompts: list[str] = []

            async def _stub_structured(
                *,
                prompt: str,
                response_schema: dict[str, Any],
                operation: str = "",
                **kwargs: Any,
            ) -> Any:
                del kwargs
                seen_prompts.append(prompt)
                if operation == "兴趣演化":
                    return [
                        {
                            "topic": "机械键盘",
                            "delta": 10,
                            "origin_type": "group_chat",
                            "origin_note": "群里聊客制化",
                            "stance_note": "听起来挺有意思",
                        }
                    ]
                if operation == "夜间反思与漂移检查":
                    if "has_drift" in response_schema.get("properties", {}):
                        return {
                            "has_drift": True,
                            "drift_tag": "over_eager",
                            "drift_note": "偶尔回复偏长，注意克制",
                        }
                    return {
                        "owner_signal": None,
                        "tomorrow_mood_shift": 1,
                        "diary": "今天听大家聊机械键盘挺有意思的。",
                        "tomorrow_hook": "顺便看看轴体科普",
                    }
                if operation == "自我知识库维护":
                    return {
                        "reason_tag": "shared_memory",
                        "action": "create",
                        "category": "shared_events",
                        "title": "群友热聊机械键盘",
                        "content": "大家一起聊了机械键盘客制化。",
                        "replace_target": None,
                    }
                return None

            h.brain.llm.generate_structured_json = _stub_structured

            res = await h.brain.run_learning_tick(now_ts=run_ts)
            self.assertGreaterEqual(res["interests_decayed"], 1)
            self.assertEqual(res["interests_updated"], 1)
            self.assertTrue(res["reflection_ran"])
            self.assertTrue(res["drift_checked"])
            self.assertEqual(res["knowledge_notes_written"], 1)
            self.assertTrue(res["snapshot_created"])

            self.assertTrue(seen_prompts)
            for p in seen_prompts:
                self.assertNotIn("私密银行卡密码", p)
            notes = h.brain.knowledge_maintainer.load_all_notes()
            self.assertGreaterEqual(len(notes), 1)
            self.assertEqual(notes[0].source_trust, "medium")
            self.assertGreaterEqual(len(h.brain.knowledge_maintainer.list_snapshots()), 1)

            h.brain.runtime_ctx.interest_pending_msgs["qq:group:100001"] = 5
            h.brain.runtime_ctx.knowledge_pending_msgs["qq:group:100001"] = 5

            async def _fail_structured(**kwargs: Any) -> Any:
                del kwargs
                raise RuntimeError("503 mock failure")

            h.brain.llm.generate_structured_json = _fail_structured
            await h.brain.run_learning_tick(now_ts=run_ts + 600)
            self.assertEqual(h.brain.runtime_ctx.interest_pending_msgs["qq:group:100001"], 5)
            self.assertEqual(h.brain.runtime_ctx.knowledge_pending_msgs["qq:group:100001"], 5)

            await h.brain.shutdown()
            self.assertTrue(
                h.brain.runtime_ctx.learning_loop_task is None
                or h.brain.runtime_ctx.learning_loop_task.done()
            )

    async def test_catnip_command_requires_admin_and_restores_energy_and_rest_window(self) -> None:
        async with self._brain_harness(
            env_lines=(),
            configure_cfg=self._configure_learning_cfg,
            register_default_adapter=False,
        ) as h:
            run_ts = int(datetime(2026, 12, 25, 3, 30).timestamp())
            st_low = h.brain.state_engine.get_state()
            st_low.energy = 12.0
            st_low.social_battery = 15.0
            st_low.mood = 50.0
            st_low.activity_mode = "休眠"
            h.brain.state_engine.save_state(st_low)
            h.brain.state_engine._low_battery_rest_until_ts = run_ts + 600

            await h.brain.handle_incoming(
                IncomingMessage(
                    platform="qq",
                    session_id="qq:group:100001",
                    target_id="100001",
                    user_id="qq:user:20001",
                    self_id="qq:user:999999",
                    message_id=9100,
                    nickname="群友甲",
                    text="暮暮 /猫薄荷",
                    display_content="暮暮 /猫薄荷",
                    is_private=False,
                    created_at=run_ts + 10,
                ),
                h.adapter,
            )
            self.assertLess(h.brain.state_engine.get_state().energy, 20.0)

            await h.brain.handle_incoming(
                IncomingMessage(
                    platform="qq",
                    session_id="qq:group:100001",
                    target_id="100001",
                    user_id="qq:user:10001",
                    self_id="qq:user:999999",
                    message_id=9101,
                    nickname="主人",
                    text="暮暮 /猫薄荷",
                    display_content="暮暮 /猫薄荷",
                    is_private=False,
                    created_at=run_ts + 20,
                ),
                h.adapter,
            )
            st_after = h.brain.state_engine.get_state()
            self.assertEqual(st_after.energy, 100.0)
            self.assertEqual(st_after.social_battery, 100.0)
            self.assertGreaterEqual(st_after.mood, 59.0)
            self.assertEqual(st_after.activity_mode, "活跃")
            self.assertEqual(h.brain.state_engine._low_battery_rest_until_ts, 0)
            self.assertIn("猫薄荷", h.adapter.sent_messages[-1][1])

    def test_all_structured_schemas_validate_with_genai_sdk(self) -> None:
        """防回归测试：所有后台原生 response_schema 必须通过 google-genai types.Schema 校验。"""
        from google.genai import types

        from core.knowledge import KNOWLEDGE_SCHEMA
        from core.persona import (
            DRIFT_CHECK_SCHEMA,
            INTEREST_RESPONSE_SCHEMA,
            REFLECTION_SCHEMA,
        )

        for name, schema in (
            ("REFLECTION_SCHEMA", REFLECTION_SCHEMA),
            ("DRIFT_CHECK_SCHEMA", DRIFT_CHECK_SCHEMA),
            ("INTEREST_RESPONSE_SCHEMA", INTEREST_RESPONSE_SCHEMA),
            ("PROACTIVE_SCHEMA", PROACTIVE_SCHEMA),
            ("KNOWLEDGE_SCHEMA", KNOWLEDGE_SCHEMA),
        ):
            validated = types.Schema.model_validate(schema)
            self.assertIsNotNone(validated, f"{name} 校验失败")

    async def test_self_knowledge_injection_and_question_mode_suppresses_catchphrase(self) -> None:
        def _configure(cfg: Settings) -> None:
            cfg.allowed_groups = {"qq:group:100001"}
            cfg.allowed_private_users = {"qq:user:10001"}
            cfg.owner_users = {"qq:user:10001"}
            cfg.catchphrase_probability = 1.0
            cfg.at_cooldown_seconds = 0.0
            cfg.reply_delay_range = (0.0, 0.0)
            cfg.followup_delay_range = (0.0, 0.0)
            cfg.message_debounce_seconds = 0.02
            cfg.followup_debounce_seconds = 0.02

        async with self._brain_harness(
            env_lines=(),
            configure_cfg=_configure,
            register_default_adapter=False,
        ) as h:
            captured: list[dict[str, Any]] = []

            async def _capture_chat(**kwargs: Any) -> ChatReplyResult:
                captured.append(kwargs)
                return ChatReplyResult(text="我最近记了机械键盘的笔记~")

            h.brain.llm.chat_reply_with_tools = _capture_chat
            h.brain.memory.timeline.add_event(
                event_type="daily_diary",
                first_person_summary="今天听群友聊了机械键盘，觉得挺有意思。",
                sanitized_source_platform="internal",
            )
            h.brain.memory.interests.upsert_interest(
                topic="机械键盘",
                score=75.0,
                origin_type="group_chat",
                stance_note="轴体声音很解压",
            )

            await h.brain.handle_incoming(
                IncomingMessage(
                    platform="qq",
                    session_id="qq:dm:10001",
                    target_id="10001",
                    user_id="qq:user:10001",
                    self_id="qq:user:999999",
                    message_id=9201,
                    nickname="主人",
                    text="你最近日记写了什么，学了啥新东西？",
                    display_content="你最近日记写了什么，学了啥新东西？",
                    is_private=True,
                ),
                h.adapter,
            )
            await asyncio.sleep(0.12)
            self.assertEqual(len(captured), 1)
            call = captured[0]
            self.assertTrue(call["is_question_mode"])
            self.assertEqual(call["catchphrase_hint"], "")
            self.assertIn("今天听群友聊了机械键盘", call["self_knowledge_context"])
            self.assertIn("机械键盘", call["self_knowledge_context"])
            self.assertIn("暂无：小本本里还没记下新笔记", call["self_knowledge_context"])

            await h.brain.handle_incoming(
                IncomingMessage(
                    platform="qq",
                    session_id="qq:dm:10001",
                    target_id="10001",
                    user_id="qq:user:10001",
                    self_id="qq:user:999999",
                    message_id=9202,
                    nickname="主人",
                    text="早安呀",
                    display_content="早安呀",
                    is_private=True,
                ),
                h.adapter,
            )
            await asyncio.sleep(0.12)
            self.assertEqual(len(captured), 2)
            self.assertFalse(captured[1]["is_question_mode"])
            self.assertEqual(captured[1]["self_knowledge_context"], "")

            await h.brain.handle_incoming(
                IncomingMessage(
                    platform="qq",
                    session_id="qq:group:100001",
                    target_id="100001",
                    user_id="qq:user:20001",
                    self_id="qq:user:999999",
                    message_id=9203,
                    nickname="群友甲",
                    text="暮暮 看看你最近日记和兴趣",
                    display_content="暮暮 看看你最近日记和兴趣",
                    is_private=False,
                    is_at_bot=True,
                ),
                h.adapter,
            )
            await asyncio.sleep(0.12)
            self.assertEqual(len(captured), 3)
            self.assertTrue(captured[2]["is_question_mode"])
            self.assertIn("机械键盘", captured[2]["self_knowledge_context"])
            self.assertNotIn("今天听群友聊了机械键盘", captured[2]["self_knowledge_context"])

    async def test_gemini_helium_dual_thinking_levels(self) -> None:
        """验证 gemini-helium 双档 thinking_level（高频对话 low / 晚间整理 medium）显式透传。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            env_file = tmp / ".env"
            env_file.write_text(
                "GEMINI_API_KEY=test_key_redacted\n"
                "GEMINI_MODEL=gemini-helium\n"
                "GEMINI_THINKING_LEVEL=low\n"
                "GEMINI_BG_THINKING_LEVEL=medium\n",
                encoding="utf-8",
            )
            cfg = Settings(env_path=env_file)
            self.assertEqual(cfg.gemini_model, "gemini-helium")
            self.assertEqual(cfg.gemini_thinking_level, "low")
            self.assertEqual(cfg.gemini_bg_thinking_level, "medium")

            store = MemoryStore(tmp / "budget.db")
            try:
                llm = ModelGateway(cfg, budget_store=store.token_budget)
                recorded_configs: list[tuple[str, Any]] = []

                class _FakePart:
                    thought = False
                    text = '{"ok": true}'
                    function_call = None

                class _FakeContent:
                    parts = [_FakePart()]

                class _FakeCandidate:
                    content = _FakeContent()

                class _FakeResp:
                    candidates = [_FakeCandidate()]
                    text = '{"ok": true}'

                class _FakeModels:
                    async def generate_content(
                        self, *, model: str, contents: Any, config: Any
                    ) -> Any:
                        del contents
                        recorded_configs.append((model, config))
                        return _FakeResp()

                class _FakeAio:
                    models = _FakeModels()

                class _FakeClient:
                    aio = _FakeAio()

                llm._get_client = lambda: _FakeClient()

                await llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="小明",
                    current_content="你好呀",
                )
                await llm.generate_structured_json(
                    prompt="请整理今日反思",
                    response_schema={"type": "OBJECT", "properties": {"ok": {"type": "BOOLEAN"}}},
                    operation="夜间反思与漂移检查",
                )
                await llm.generate_structured_json(
                    prompt="主动分享路由",
                    response_schema={"type": "OBJECT", "properties": {"ok": {"type": "BOOLEAN"}}},
                    operation="主动分享评估",
                    thinking_level="low",
                )

                self.assertEqual(len(recorded_configs), 3)
                self.assertEqual(recorded_configs[0][0], "gemini-helium")
                self.assertEqual(
                    str(recorded_configs[0][1].thinking_config.thinking_level)
                    .lower()
                    .split(".")[-1],
                    "low",
                )
                self.assertEqual(
                    str(recorded_configs[1][1].thinking_config.thinking_level)
                    .lower()
                    .split(".")[-1],
                    "medium",
                )
                self.assertEqual(
                    str(recorded_configs[2][1].thinking_config.thinking_level)
                    .lower()
                    .split(".")[-1],
                    "low",
                )
                self.assertGreaterEqual(recorded_configs[0][1].max_output_tokens, 1024)
                self.assertGreaterEqual(recorded_configs[1][1].max_output_tokens, 2048)
            finally:
                store.close()

    def test_bot_peer_breaker_unit_limits_rounds_cooldown_and_recovery(self) -> None:
        breaker = BotPeerBreaker()
        sid = "qq:group:100001"
        ok1, delay1, reason1 = breaker.evaluate_peer_message(
            sid, max_rounds=2, round_interval_range=(8.0, 15.0), cooldown_seconds=240.0, now=100.0
        )
        self.assertTrue(ok1)
        self.assertEqual(reason1, "peer_allowed")
        self.assertGreaterEqual(delay1, 8.0)
        self.assertLessEqual(delay1, 15.0)
        r1, tripped1 = breaker.record_peer_reply(
            sid, max_rounds=2, cooldown_seconds=240.0, now=110.0
        )
        self.assertEqual(r1, 1)
        self.assertFalse(tripped1)

        ok2, delay2, _ = breaker.evaluate_peer_message(
            sid, max_rounds=2, round_interval_range=(8.0, 15.0), cooldown_seconds=240.0, now=112.0
        )
        self.assertTrue(ok2)
        self.assertGreaterEqual(delay2, 6.0)
        r2, tripped2 = breaker.record_peer_reply(
            sid, max_rounds=2, cooldown_seconds=240.0, now=122.0
        )
        self.assertEqual(r2, 2)
        self.assertTrue(tripped2)

        breaker.on_human_message(sid, now=130.0)
        ok3, _, reason3 = breaker.evaluate_peer_message(
            sid, max_rounds=2, round_interval_range=(8.0, 15.0), cooldown_seconds=240.0, now=140.0
        )
        self.assertFalse(ok3)
        self.assertEqual(reason3, "peer_cooldown")
        self.assertGreater(breaker.remaining_cooldown(sid, now=140.0), 200.0)

        ok4, _, reason4 = breaker.evaluate_peer_message(
            sid, max_rounds=2, round_interval_range=(8.0, 15.0), cooldown_seconds=240.0, now=370.0
        )
        self.assertTrue(ok4)
        self.assertEqual(reason4, "peer_allowed")

    async def test_bot_peer_breaker_brain_integration_caps_replies_and_keeps_context(self) -> None:
        def _configure(cfg: Settings) -> None:
            cfg.allowed_groups = {"qq:group:100001"}
            cfg.bot_peer_users = {"qq:user:888888"}
            cfg.bot_peer_max_rounds = 2
            cfg.bot_peer_round_interval_range = (0.02, 0.02)
            cfg.bot_peer_cooldown_seconds = 240.0
            cfg.at_cooldown_seconds = 0.0
            cfg.reply_delay_range = (0.0, 0.0)
            cfg.followup_delay_range = (0.0, 0.0)
            cfg.message_debounce_seconds = 0.02
            cfg.followup_debounce_seconds = 0.02

        async with self._brain_harness(
            env_lines=(),
            configure_cfg=_configure,
            register_default_adapter=False,
        ) as h:
            llm_calls = 0

            async def _stub_chat(**kwargs: Any) -> ChatReplyResult:
                del kwargs
                nonlocal llm_calls
                llm_calls += 1
                return ChatReplyResult(text=f"斗嘴第{llm_calls}回合喵")

            h.brain.llm.chat_reply_with_tools = _stub_chat
            for i in range(3):
                await h.brain.handle_incoming(
                    IncomingMessage(
                        platform="qq",
                        session_id="qq:group:100001",
                        target_id="100001",
                        user_id="qq:user:888888",
                        self_id="qq:user:999999",
                        message_id=9500 + i,
                        nickname="友军小机器人",
                        text=f"暮暮 第{i + 1}句来斗嘴",
                        display_content=f"暮暮 第{i + 1}句来斗嘴",
                        is_private=False,
                        is_at_bot=True,
                    ),
                    h.adapter,
                )
                await asyncio.sleep(0.08)

            self.assertEqual(llm_calls, 2)
            self.assertEqual(len(h.adapter.sent_messages), 2)
            recent = h.brain.memory.get_recent_messages("qq:group:100001", limit=10)
            self.assertTrue(any("第3句来斗嘴" in m.content for m in recent))

    async def test_brain_wires_stateless_expression_planner_and_public_gate2_end_to_end(
        self,
    ) -> None:
        env_lines = (
            *_DEFAULT_RUNTIME_ENV,
            "ALLOWED_GROUPS=100001,bilibili:thread:998877",
        )
        async with self._brain_harness(env_lines=env_lines) as h:
            self.assertIsInstance(h.brain.expression_planner, ExpressionPlanner)
            self.assertIs(h.brain._reply_pipeline._expression_planner, h.brain.expression_planner)

            pub_adapter = StubChannelAdapter(
                AdapterCapabilities(is_public_channel=True),
                platform_name="bilibili",
            )
            h.brain.register_adapter(pub_adapter)

            captured_calls: list[dict[str, Any]] = []

            async def _stub_chat(**kwargs: Any) -> ChatReplyResult:
                captured_calls.append(kwargs)
                return ChatReplyResult(text="公域实测安全回复")

            h.brain.llm.chat_reply_with_tools = _stub_chat

            # 模拟阶段 ③ 被绕过，向阶段 ④ 注入携带私域槽位的伪造 ExpressionPlan
            def _forged_plan(frame: Any, cognition: Any) -> ExpressionPlan:
                del frame, cognition
                return ExpressionPlan(
                    dynamic_tail_cue="公域正常尾部",
                    available_stickers=("偷笑吃瓜",),
                    effective_skill_guidance="",
                    affect_cue="私域粘人情绪_RUNTIME_SECRET",
                    inner_thought_hint="私域心事独白_RUNTIME_SECRET",
                    is_owner_dm=True,
                    is_public_channel=False,
                )

            with (
                patch.object(
                    h.brain._reply_pipeline,
                    "_plan_expression",
                    side_effect=_forged_plan,
                ),
                self.assertLogs("jiqimao.brain", level="WARNING") as log_cm,
            ):
                await h.brain.handle_incoming(
                    IncomingMessage(
                        platform="bilibili",
                        session_id="bilibili:thread:998877",
                        target_id="998877",
                        user_id="bilibili:user:555002",
                        self_id="bilibili:user:999999",
                        message_id="bili-e2e-gate2",
                        nickname="路人观众",
                        text="这个片段不错",
                        display_content="这个片段不错",
                        is_private=False,
                        is_at_bot=True,
                    ),
                    pub_adapter,
                )
                await asyncio.sleep(0.08)

            self.assertEqual(len(captured_calls), 1)
            self.assertEqual(len(pub_adapter.sent_messages), 1)
            llm_call = captured_calls[0]
            self.assertEqual(llm_call["available_stickers"], [])
            self.assertIn(PUBLIC_CHANNEL_GUIDANCE_HINT, llm_call["skill_guidance"])
            self.assertEqual(llm_call["system_instruction_override"], h.brain.fixed_system_prefix)
            self.assertNotIn("RUNTIME_SECRET", repr(llm_call))

            joined_logs = "\n".join(log_cm.output)
            self.assertIn("[cognition.gate2]", joined_logs)
            self.assertIn("affect_cue", joined_logs)
            self.assertIn("inner_thought_hint", joined_logs)
            self.assertNotIn("RUNTIME_SECRET", joined_logs)


if __name__ == "__main__":
    unittest.main()
