"""Offline unit and integration tests for read-only, zero-content Turn Trace (P5)."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from core.brain import BotBrain
from core.config import Settings
from core.llm import ChatReplyResult, ToolCallRequest
from core.persona.affect_flavors import (
    AffectStimulus,
    FlavorStateSnapshot,
    apply_affect_stimuli,
)
from core.pipeline.turn_trace import (
    NULL_TURN_TRACE_BUILDER,
    TURN_TRACE_ALLOWED_TOP_KEYS,
    TURN_TRACE_SOURCE_NAMES,
    TURN_TRACE_WS_SUMMARY_KEYS,
    TurnTraceRecorder,
    compute_fixed_prefix_sha12,
)
from core.protocol import (
    AdapterCapabilities,
    DesktopBridgePorts,
    DesktopStatePort,
    IncomingMessage,
    PlatformAdapter,
    SendOutcome,
    SendStatus,
)
from core.telemetry import TelemetryWriter
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    seal_fixture_instance,
)

_PRIVATE_SQL_TABLES: tuple[str, ...] = (
    "deep_memories",
    "memory_candidates",
    "prospective_notes",
    "owner_memories",
    "user_profiles",
    "relation_state",
)


class _StubAdapter(PlatformAdapter):
    def __init__(
        self,
        *,
        platform_name: str = "qq",
        is_public: bool = False,
        text_outcome: SendOutcome | None = None,
    ) -> None:
        self.platform_name = platform_name
        self.capabilities = AdapterCapabilities(is_public_channel=is_public)
        self.text_outcome = text_outcome
        self.sent_texts: list[tuple[str, str, bool]] = []
        self.sent_images: list[tuple[str, str, bool]] = []

    async def send_text(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: Any = None,
    ) -> str | None:
        _ = reply_message_id
        self.sent_texts.append((target_id, text, is_private))
        return f"msg-{len(self.sent_texts)}"

    async def send_text_with_outcome(
        self,
        *,
        target_id: str,
        text: str,
        is_private: bool,
        reply_message_id: Any = None,
    ) -> SendOutcome:
        _ = reply_message_id
        if self.text_outcome is not None:
            return self.text_outcome
        self.sent_texts.append((target_id, text, is_private))
        return SendOutcome(status=SendStatus.SENT, message_id=f"msg-{len(self.sent_texts)}")

    async def send_image(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Any = (),
    ) -> str | None:
        _ = at_user_ids
        self.sent_images.append((target_id, str(image_path), is_private))
        return f"img-{len(self.sent_images)}"

    async def send_image_with_outcome(
        self,
        *,
        target_id: str,
        image_path: Path,
        is_private: bool,
        at_user_ids: Any = (),
    ) -> SendOutcome:
        _ = at_user_ids
        self.sent_images.append((target_id, str(image_path), is_private))
        return SendOutcome(status=SendStatus.SENT, message_id=f"img-{len(self.sent_images)}")

    async def fetch_quoted_message(
        self,
        *,
        session_id: str,
        reply_message_id: Any,
        self_id: str,
    ) -> tuple[str, list[str]]:
        _ = (session_id, reply_message_id, self_id)
        return "", []


def _create_isolated_brain(root: Path, *, extra_env: str = "") -> BotBrain:
    instances_dir = root / "instances"
    seal_fixture_instance(instances_dir, FIXTURE_INSTANCE_ID)

    env_path = root / ".env"
    env_text = (
        "BOT_NAME=合成暮暮\n"
        f"ACTIVE_INSTANCE_ID={FIXTURE_INSTANCE_ID}\n"
        "OWNER_QQ=10001\n"
        "ALLOWED_GROUPS=100001\n"
        "ALLOWED_PRIVATE_USERS=10001,20002\n"
        "REPLY_DELAY_RANGE=0,0\n"
        "MESSAGE_DEBOUNCE_SECONDS=0\n"
        "ALLOW_AMBIENT_PASS=true\n"
        "ENABLE_AI_ACTION_TOOLS=true\n"
        "ENABLE_MEMORY_PULL_TOOLS=true\n"
        "ENABLE_AFFECT_FLAVORS=true\n"
        "ENABLE_INTERACTION_TELEMETRY=false\n"
        f"{extra_env}"
    )
    env_path.write_text(env_text, encoding="utf-8")
    cfg = Settings(
        env_path=env_path,
        runtime_dir=root / "runtime",
        logs_dir=root / "logs",
        personas_dir=FIXTURE_PERSONAS_DIR,
        instances_dir=instances_dir,
        knowledge_db_path=root / "runtime" / "knowledge.db",
    )
    return BotBrain(cfg)


class TestTurnTraceCore(unittest.IsolatedAsyncioTestCase):
    def test_disabled_by_default_zero_allocation_and_zero_disk_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            recorder = TurnTraceRecorder(enabled=False, max_items=50, salt="fixed_salt_1234567890")
            self.assertFalse(recorder.enabled)
            # Multiple begin_turn calls return the exact singleton (zero allocation)
            b1 = recorder.begin_turn()
            b2 = recorder.begin_turn()
            self.assertIs(b1, NULL_TURN_TRACE_BUILDER)
            self.assertIs(b2, NULL_TURN_TRACE_BUILDER)
            self.assertFalse(b1.is_active)
            b1.record_perception(
                session_id="qq:dm:10001",
                session_kind="owner_private",
                platform="qq",
                is_direct=True,
                is_followup=False,
                burst_count=1,
                has_images=False,
                trigger_kind="owner_dm",
                is_public_channel=False,
            )
            self.assertIsNone(b1.finish())
            self.assertEqual(recorder.get_recent_traces(limit=10), ())
            # Zero files created on disk
            self.assertEqual(list(root.iterdir()), [])

    def test_hot_reload_config_clamping_and_ring_buffer_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "ENABLE_TURN_TRACE=false\nTURN_TRACE_MAX_ITEMS=50\n", encoding="utf-8"
            )
            cfg = Settings(env_path=env_path, runtime_dir=root / "rt")
            self.assertFalse(cfg.enable_turn_trace)
            self.assertEqual(cfg.turn_trace_max_items, 50)

            time.sleep(0.05)
            env_path.write_text(
                "ENABLE_TURN_TRACE=true\nTURN_TRACE_MAX_ITEMS=999\n", encoding="utf-8"
            )
            cfg.reload_if_changed(force=True, quiet=True)
            self.assertTrue(cfg.enable_turn_trace)
            self.assertEqual(cfg.turn_trace_max_items, 200)

            time.sleep(0.05)
            env_path.write_text(
                "ENABLE_TURN_TRACE=true\nTURN_TRACE_MAX_ITEMS=3\n", encoding="utf-8"
            )
            cfg.reload_if_changed(force=True, quiet=True)
            self.assertEqual(cfg.turn_trace_max_items, 10)

            recorder = TurnTraceRecorder(enabled=True, max_items=20, salt="salt_abc1234567890")
            summaries: list[dict[str, Any]] = []
            recorder.add_summary_listener(lambda s: summaries.append(dict(s)))
            for idx in range(15):
                b = recorder.begin_turn()
                b.record_perception(
                    session_id=f"qq:group:{idx}",
                    session_kind="group",
                    platform="qq",
                    is_direct=True,
                    is_followup=False,
                    burst_count=1,
                    has_images=False,
                    trigger_kind="direct",
                    is_public_channel=False,
                )
                b.record_delivery(send_outcome="SENT", bubbles=1)
                b.finish()

            self.assertEqual(len(summaries), 15)
            self.assertEqual(set(summaries[-1].keys()), TURN_TRACE_WS_SUMMARY_KEYS)

            # Shrink capacity via hot reload: keeps only newest 10 items
            recorder.update_config(max_items=10)
            self.assertEqual(recorder.max_items, 10)
            recent_all = recorder.get_recent_traces(limit=999)
            self.assertEqual(len(recent_all), 10)
            self.assertEqual([t["seq"] for t in recent_all], list(range(15, 5, -1)))

            # Limit clamps to [1, max_items]
            self.assertEqual(len(recorder.get_recent_traces(limit=0)), 1)
            self.assertEqual(len(recorder.get_recent_traces(limit=3)), 3)

            # Disabling returns empty without raising
            recorder.update_config(enabled=False)
            self.assertEqual(recorder.get_recent_traces(limit=10), ())

    async def test_zero_content_sentinel_redaction_and_whitelist_contract(self) -> None:
        td = tempfile.mkdtemp(prefix="muai_turn_trace_sentinel_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = _create_isolated_brain(
                root, extra_env="ENABLE_TURN_TRACE=true\nTURN_TRACE_MAX_ITEMS=25\n"
            )
            self.assertIsInstance(brain, DesktopStatePort)
            self.assertIsInstance(brain, DesktopBridgePorts)
            adapter = _StubAdapter()
            brain.register_adapter(adapter)
            now_ts = int(time.time())

            sentinels = [
                "SENTINEL_USER_MSG_88123",
                "SENTINEL_REPLY_TEXT_99456",
                "SENTINEL_DEEP_MEM_77321",
                "SENTINEL_OWNER_MEM_66234",
                "SENTINEL_LORE_55123",
                "SENTINEL_SEARCH_33654",
                "10001",
                "qq:dm:10001",
                "sk-secret-api-key-99999",
                str(root),
            ]
            # Seed deep memory, owner memory, and affect flavors
            cand_id = brain.memory.living.upsert_memory_candidate(
                "qq:dm:10001",
                "SENTINEL_DEEP_MEM_77321：主人喜欢清淡乌龙茶",
                subject_user_id="qq:user:10001",
                category="preference",
                confidence=0.95,
                now_ts=now_ts - 3600,
            )
            assert cand_id is not None
            deep_id = brain.memory.living.promote_candidate_to_deep_memory(
                cand_id, now_ts=now_ts - 1800
            )
            brain.memory.upsert_owner_memory(
                owner_id="qq:user:10001",
                category="preference",
                content="SENTINEL_OWNER_MEM_66234：平时喜欢喝手冲",
                share_in_group=False,
            )
            brain.state_engine.save_affect_flavors(
                apply_affect_stimuli(
                    FlavorStateSnapshot(),
                    (
                        AffectStimulus(
                            flavor_id="joy_smug",
                            delta=0.6,
                            target_scope="owner",
                            confidence=1.0,
                            source="test",
                        ),
                    ),
                    now_ts=now_ts - 60,
                    is_owner_turn=True,
                )
            )
            brain.persona_lore._cached_sig = None  # force clean load
            with (
                patch.object(brain.persona_lore, "match", return_value=["SENTINEL_LORE_55123"]),
                patch.object(
                    brain.llm,
                    "chat_reply_with_tools",
                    return_value=ChatReplyResult(
                        text="SENTINEL_REPLY_TEXT_99456 收到啦~",
                        thinking_level="medium",
                        latency_sec=0.12,
                        provider_slot="primary",
                        route_name="gemini",
                        fallback_used=False,
                        tokens_in=321,
                        tokens_out=45,
                    ),
                ),
            ):
                msg = IncomingMessage(
                    platform="qq",
                    session_id="qq:dm:10001",
                    target_id="10001",
                    user_id="qq:user:10001",
                    self_id="qq:user:999999",
                    message_id="dm-sentinel-1",
                    nickname="主公",
                    text="SENTINEL_USER_MSG_88123 sk-secret-api-key-99999",
                    display_content="SENTINEL_USER_MSG_88123 sk-secret-api-key-99999",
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
                    created_at=now_ts,
                )
                item = brain._reply_pipeline.make_pending_item(
                    adapter, msg, msg.display_content, row_id, is_direct=True
                )
                await brain._reply_pipeline.flush_burst(msg.session_id, [item])

            traces = brain.get_desktop_turn_traces(limit=10)
            self.assertEqual(len(traces), 1)
            trace = dict(traces[0])
            serialized = json.dumps(trace, ensure_ascii=False)
            for sentinel in sentinels:
                self.assertNotIn(
                    sentinel, serialized, f"Sentinel leaked into TurnTrace: {sentinel}"
                )

            self.assertEqual(set(trace.keys()), TURN_TRACE_ALLOWED_TOP_KEYS)
            self.assertEqual(set(trace["sources"].keys()), set(TURN_TRACE_SOURCE_NAMES))
            self.assertEqual(trace["session_kind"], "owner_private")
            self.assertEqual(trace["platform"], "qq")
            self.assertEqual(len(trace["scope_ref"]), 16)
            self.assertEqual(
                trace["scope_ref"],
                TelemetryWriter.compute_scope_hash(
                    "qq:dm:10001", salt=brain.turn_trace_recorder._scope_salt
                ),
            )
            self.assertEqual(
                trace["fixed_prefix_sha12"],
                compute_fixed_prefix_sha12(brain.fixed_system_prefix),
            )
            self.assertEqual(trace["sources"]["deep_memories"]["ids"], [deep_id])
            self.assertTrue(trace["sources"]["deep_memories"]["injected"])
            self.assertTrue(trace["sources"]["lore"]["injected"])
            self.assertEqual(trace["send_outcome"], "SENT")
            self.assertEqual(trace["bubbles"], 1)
            self.assertEqual(trace["provider_slot"], "primary")
            self.assertEqual(trace["route_name"], "gemini")
            self.assertEqual(trace["tokens_in"], 321)
            self.assertEqual(trace["tokens_out"], 45)
            self.assertTrue(trace["privacy_check_ok"])
            self.assertEqual(trace["gate2_stripped"], 0)
            self.assertFalse(trace["is_public_channel"])
            # Zero telemetry disk directory created
            self.assertFalse((root / "runtime" / "telemetry").exists())
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_all_exit_paths_emit_exactly_one_trace_and_public_uses_zero_private_sql(
        self,
    ) -> None:
        td = tempfile.mkdtemp(prefix="muai_turn_trace_exits_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = _create_isolated_brain(
                root, extra_env="ENABLE_TURN_TRACE=true\nTURN_TRACE_MAX_ITEMS=50\n"
            )
            now_ts = int(time.time())
            expected_count = 0

            async def _run_turn(
                *,
                adapter: _StubAdapter,
                sid: str,
                target_id: str,
                uid: str,
                is_private: bool,
                is_direct: bool,
                text: str,
                reply_result: ChatReplyResult,
            ) -> dict[str, Any]:
                nonlocal expected_count
                msg = IncomingMessage(
                    platform=adapter.platform_name,
                    session_id=sid,
                    target_id=target_id,
                    user_id=uid,
                    self_id=f"{adapter.platform_name}:user:999999",
                    message_id=f"m-{expected_count + 1}",
                    nickname="测试用户",
                    text=text,
                    display_content=text,
                    is_private=is_private,
                    created_at=now_ts + expected_count,
                )
                row_id = brain.memory.save_message(
                    session_id=msg.session_id,
                    message_id=msg.message_id,
                    user_id=msg.user_id,
                    nickname=msg.nickname,
                    role="user",
                    content=msg.display_content,
                    created_at=now_ts + expected_count,
                )
                item = brain._reply_pipeline.make_pending_item(
                    adapter, msg, msg.display_content, row_id, is_direct=is_direct
                )
                with patch.object(brain.llm, "chat_reply_with_tools", return_value=reply_result):
                    await brain._reply_pipeline.flush_burst(msg.session_id, [item])
                expected_count += 1
                traces = brain.get_desktop_turn_traces(limit=50)
                self.assertEqual(len(traces), expected_count)
                return dict(traces[0])

            qq_ok = _StubAdapter()
            brain.register_adapter(qq_ok)

            # 1) Normal SENT
            t_sent = await _run_turn(
                adapter=qq_ok,
                sid="qq:group:100001",
                target_id="100001",
                uid="qq:user:20002",
                is_private=False,
                is_direct=True,
                text="你好呀",
                reply_result=ChatReplyResult(
                    text="嗨~",
                    provider_slot="primary",
                    route_name="gemini",
                    tokens_in=50,
                    tokens_out=10,
                ),
            )
            self.assertEqual(t_sent["send_outcome"], "SENT")
            self.assertEqual(t_sent["structured_failure"], "")

            # 2) Ambient [PASS]
            t_pass = await _run_turn(
                adapter=qq_ok,
                sid="qq:group:100001",
                target_id="100001",
                uid="qq:user:20002",
                is_private=False,
                is_direct=False,
                text="随便聊聊",
                reply_result=ChatReplyResult(text="[PASS]"),
            )
            self.assertEqual(t_pass["send_outcome"], "PASS")
            self.assertEqual(t_pass["bubbles"], 0)

            # 3) Budget blocked
            t_budget = await _run_turn(
                adapter=qq_ok,
                sid="qq:group:100001",
                target_id="100001",
                uid="qq:user:20002",
                is_private=False,
                is_direct=True,
                text="预算超限",
                reply_result=ChatReplyResult(
                    text="",
                    budget_blocked_reason="budget_blocked_group",
                    structured_failure="budget_blocked",
                ),
            )
            self.assertEqual(t_budget["send_outcome"], "SKIPPED")
            self.assertEqual(t_budget["structured_failure"], "budget_blocked")

            # 4) Structured LLM failure
            t_fail = await _run_turn(
                adapter=qq_ok,
                sid="qq:dm:10001",
                target_id="10001",
                uid="qq:user:10001",
                is_private=True,
                is_direct=True,
                text="测试超时",
                reply_result=ChatReplyResult(
                    text="",
                    failed=True,
                    error_fallback_text="网络卡了一下",
                    structured_failure="timeout",
                ),
            )
            self.assertEqual(t_fail["send_outcome"], "FAILED")
            self.assertEqual(t_fail["structured_failure"], "timeout")

            # 5) Outbound send FAILED
            qq_send_fail = _StubAdapter(
                text_outcome=SendOutcome(status=SendStatus.FAILED, reason="ws_closed")
            )
            t_send_fail = await _run_turn(
                adapter=qq_send_fail,
                sid="qq:group:100001",
                target_id="100001",
                uid="qq:user:20002",
                is_private=False,
                is_direct=True,
                text="发送失败测试",
                reply_result=ChatReplyResult(text="发不出去"),
            )
            self.assertEqual(t_send_fail["send_outcome"], "FAILED")
            self.assertEqual(t_send_fail["bubbles"], 0)

            # 6) Outbound send UNCONFIRMED
            qq_unconfirmed = _StubAdapter(
                text_outcome=SendOutcome(status=SendStatus.UNCONFIRMED, reason="ack_timeout")
            )
            t_unconf = await _run_turn(
                adapter=qq_unconfirmed,
                sid="qq:group:100001",
                target_id="100001",
                uid="qq:user:20002",
                is_private=False,
                is_direct=True,
                text="未确认测试",
                reply_result=ChatReplyResult(text="回包超时"),
            )
            self.assertEqual(t_unconf["send_outcome"], "UNCONFIRMED")

            # 7) Deferred tool call allowed + unknown tool denied (ExecutionGuard verdict enum only)
            t_tool = await _run_turn(
                adapter=qq_ok,
                sid="qq:dm:10001",
                target_id="10001",
                uid="qq:user:10001",
                is_private=True,
                is_direct=True,
                text="给你小鱼干",
                reply_result=ChatReplyResult(
                    text="谢谢~",
                    tool_calls=[
                        ToolCallRequest(name="feed_bot", args={"food_name": "小鱼干"}),
                        ToolCallRequest(name="evil_tool", args={"secret": "DO_NOT_LEAK"}),
                    ],
                ),
            )
            self.assertEqual(t_tool["send_outcome"], "SENT")
            self.assertEqual(
                t_tool["tool_calls"],
                [
                    {"tool": "feed_bot", "decision": "allowed"},
                    {"tool": "evil_tool", "decision": "denied"},
                ],
            )
            self.assertNotIn("DO_NOT_LEAK", json.dumps(t_tool, ensure_ascii=False))

            # 8) Public channel: structured trace emitted with ZERO private table SQL queries
            bili_pub = _StubAdapter(platform_name="bilibili", is_public=True)
            brain.register_adapter(bili_pub)
            traced_sql: list[str] = []
            brain.memory.db.conn.set_trace_callback(traced_sql.append)
            try:
                t_pub = await _run_turn(
                    adapter=bili_pub,
                    sid="bilibili:thread:bv_public_01",
                    target_id="bv_public_01",
                    uid="bilibili:user:55501",
                    is_private=False,
                    is_direct=True,
                    text="公开评论测试",
                    reply_result=ChatReplyResult(text="公开回复一句"),
                )
            finally:
                brain.memory.db.conn.set_trace_callback(None)

            self.assertTrue(t_pub["is_public_channel"])
            self.assertEqual(t_pub["session_kind"], "public_thread")
            self.assertTrue(t_pub["privacy_check_ok"])
            self.assertEqual(t_pub["top_affects"], [])
            self.assertEqual(t_pub["affect_cue_id"], "")
            self.assertFalse(t_pub["sources"]["deep_memories"]["injected"])
            self.assertFalse(t_pub["sources"]["owner_memory"]["injected"])
            for sql in traced_sql:
                lowered = sql.lower()
                for tbl in _PRIVATE_SQL_TABLES:
                    self.assertNotIn(
                        tbl, lowered, f"Public turn trace queried private table {tbl}: {sql}"
                    )

            # Verify strictly monotonic seq across all 8 exits
            all_traces = brain.get_desktop_turn_traces(limit=50)
            self.assertEqual([t["seq"] for t in all_traces], list(range(expected_count, 0, -1)))
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_fault_injection_in_tracer_never_affects_reply_delivery(self) -> None:
        td = tempfile.mkdtemp(prefix="muai_turn_trace_fault_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = _create_isolated_brain(
                root, extra_env="ENABLE_TURN_TRACE=true\nTURN_TRACE_MAX_ITEMS=20\n"
            )
            adapter = _StubAdapter()
            brain.register_adapter(adapter)
            now_ts = int(time.time())
            msg = IncomingMessage(
                platform="qq",
                session_id="qq:group:100001",
                target_id="100001",
                user_id="qq:user:20002",
                self_id="qq:user:999999",
                message_id="fault-1",
                nickname="测试群友",
                text="故障注入测试",
                display_content="故障注入测试",
                is_private=False,
                created_at=now_ts,
            )
            row_id = brain.memory.save_message(
                session_id=msg.session_id,
                message_id=msg.message_id,
                user_id=msg.user_id,
                nickname=msg.nickname,
                role="user",
                content=msg.display_content,
                created_at=now_ts,
            )
            item = brain._reply_pipeline.make_pending_item(
                adapter, msg, msg.display_content, row_id, is_direct=True
            )

            # Inject failure inside recorder.record AND recorder.compute_scope_ref
            with (
                patch.object(
                    brain.turn_trace_recorder,
                    "compute_scope_ref",
                    side_effect=RuntimeError("boom-scope"),
                ),
                patch.object(
                    brain.turn_trace_recorder,
                    "record",
                    side_effect=RuntimeError("boom-record"),
                ),
                patch.object(
                    brain.llm,
                    "chat_reply_with_tools",
                    return_value=ChatReplyResult(text="主流程不受影响"),
                ),
            ):
                await brain._reply_pipeline.flush_burst(msg.session_id, [item])

            self.assertEqual(len(adapter.sent_texts), 1)
            self.assertEqual(adapter.sent_texts[0][1], "主流程不受影响")
            # Reply still persisted in memory.db
            recent = brain.memory.get_recent_messages(msg.session_id, limit=5)
            self.assertTrue(
                any(m.role == "assistant" and "主流程不受影响" in m.content for m in recent)
            )

            # Also inject failure at begin_turn
            with (
                patch.object(
                    brain.turn_trace_recorder,
                    "begin_turn",
                    side_effect=RuntimeError("boom-begin"),
                ),
                patch.object(
                    brain.llm,
                    "chat_reply_with_tools",
                    return_value=ChatReplyResult(text="二次故障也不受影响"),
                ),
            ):
                await brain._reply_pipeline.flush_burst(msg.session_id, [item])

            self.assertEqual(len(adapter.sent_texts), 2)
            self.assertEqual(adapter.sent_texts[1][1], "二次故障也不受影响")
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_gate2_violation_and_stale_wake_generation_exits(self) -> None:
        from dataclasses import replace

        from core.cognition import ExpressionPlan

        td = tempfile.mkdtemp(prefix="muai_turn_trace_gate2_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = _create_isolated_brain(
                root, extra_env="ENABLE_TURN_TRACE=true\nTURN_TRACE_MAX_ITEMS=20\n"
            )
            bili_pub = _StubAdapter(platform_name="bilibili", is_public=True)
            brain.register_adapter(bili_pub)
            now_ts = int(time.time())
            msg = IncomingMessage(
                platform="bilibili",
                session_id="bilibili:thread:bv_gate2_01",
                target_id="bv_gate2_01",
                user_id="bilibili:user:55502",
                self_id="bilibili:user:999999",
                message_id="gate2-1",
                nickname="路人",
                text="门禁剥离测试",
                display_content="门禁剥离测试",
                is_private=False,
                created_at=now_ts,
            )
            row_id = brain.memory.save_message(
                session_id=msg.session_id,
                message_id=msg.message_id,
                user_id=msg.user_id,
                nickname=msg.nickname,
                role="user",
                content=msg.display_content,
                created_at=now_ts,
            )
            item = brain._reply_pipeline.make_pending_item(
                bili_pub, msg, msg.display_content, row_id, is_direct=True
            )

            # 1) Force a plan with public thinking bump so Gate 2 strips it
            orig_plan = brain._reply_pipeline._plan_expression

            def _tampered_plan(frame: Any, cognition: Any, *, turn: Any = None) -> ExpressionPlan:
                base = orig_plan(frame, cognition, turn=turn)
                return replace(base, thinking_level="high")

            with (
                patch.object(brain._reply_pipeline, "_plan_expression", side_effect=_tampered_plan),
                patch.object(
                    brain.llm,
                    "chat_reply_with_tools",
                    return_value=ChatReplyResult(text="净化后公开回复"),
                ),
            ):
                await brain._reply_pipeline.flush_burst(msg.session_id, [item])

            traces = brain.get_desktop_turn_traces(limit=10)
            self.assertEqual(len(traces), 1)
            self.assertGreaterEqual(traces[0]["gate2_stripped"], 1)
            self.assertFalse(traces[0]["privacy_check_ok"])
            self.assertEqual(traces[0]["send_outcome"], "SENT")

            # 2) Wake generation expires mid-turn -> SKIPPED + stale_wake_generation
            async def _bump_wake_during_llm(**kwargs: Any) -> ChatReplyResult:
                _ = kwargs
                brain.runtime_ctx.lifecycle.wake_generation += 1
                return ChatReplyResult(text="过期回复应被丢弃")

            with patch.object(
                brain.llm, "chat_reply_with_tools", side_effect=_bump_wake_during_llm
            ):
                await brain._reply_pipeline.flush_burst(msg.session_id, [item])

            traces2 = brain.get_desktop_turn_traces(limit=10)
            self.assertEqual(len(traces2), 2)
            self.assertEqual(traces2[0]["send_outcome"], "SKIPPED")
            self.assertEqual(traces2[0]["structured_failure"], "stale_wake_generation")

            # 3) In-flight task cancelled by wake generation switch -> SKIPPED + cancelled
            llm_entered = asyncio.Event()

            async def _blocking_llm(**kwargs: Any) -> ChatReplyResult:
                _ = kwargs
                llm_entered.set()
                await asyncio.sleep(30)
                return ChatReplyResult(text="不应到达")

            with patch.object(brain.llm, "chat_reply_with_tools", side_effect=_blocking_llm):
                task = asyncio.create_task(
                    brain._reply_pipeline.flush_burst(msg.session_id, [item])
                )
                await llm_entered.wait()
                brain.runtime_ctx.lifecycle.advance_wake_generation()
                await task

            traces3 = brain.get_desktop_turn_traces(limit=10)
            self.assertEqual(len(traces3), 3)
            self.assertEqual(traces3[0]["send_outcome"], "SKIPPED")
            self.assertEqual(traces3[0]["structured_failure"], "cancelled")
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)

    async def test_llm_chat_reply_populates_fallback_and_token_trace_metadata(self) -> None:
        from core.llm_providers.protocol import LLMResponse, ProviderCapability
        from core.llm_providers.router import ProviderAttempt, RoutedGenerateResult

        td = tempfile.mkdtemp(prefix="muai_turn_trace_llm_meta_")
        root = Path(td)
        brain: BotBrain | None = None
        try:
            brain = _create_isolated_brain(
                root, extra_env="ENABLE_TURN_TRACE=true\nTURN_TRACE_MAX_ITEMS=20\n"
            )
            routed = RoutedGenerateResult(
                response=LLMResponse(
                    text="备用通道回复",
                    provider="openai_compat",
                    model="compat-model",
                    usage={"prompt_token_count": 210, "candidates_token_count": 35},
                ),
                attempts=(
                    ProviderAttempt(
                        provider="gemini",
                        model="primary-model",
                        capability=ProviderCapability.CHAT.value,
                        succeeded=False,
                        error_category="timeout",
                    ),
                    ProviderAttempt(
                        provider="openai_compat",
                        model="compat-model",
                        capability=ProviderCapability.CHAT.value,
                        succeeded=True,
                        usage={"prompt_token_count": 210, "candidates_token_count": 35},
                        is_fallback=True,
                    ),
                ),
                used_fallback=True,
                capability=ProviderCapability.CHAT.value,
            )
            with patch.object(brain.llm.router, "route_generate", return_value=routed):
                res = await brain.llm.chat_reply_with_tools(
                    recent_messages=[],
                    current_sender="主公(ID:qq:user:10001)",
                    current_content="测试路由元数据",
                    current_sender_is_owner=True,
                    is_direct=True,
                    is_private=True,
                    session_id="qq:dm:10001",
                )
            self.assertFalse(res.failed)
            self.assertTrue(res.fallback_used)
            self.assertEqual(res.provider_slot, "fallback")
            self.assertEqual(res.route_name, "openai_compat")
            self.assertEqual(res.tokens_in, 210)
            self.assertEqual(res.tokens_out, 35)
            self.assertEqual(res.structured_failure, "")
        finally:
            if brain is not None:
                await brain.shutdown()
            clear_readonly_tree(root)
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
