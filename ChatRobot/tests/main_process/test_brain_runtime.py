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
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from core.brain import BotBrain, InstanceNotReadyError
from core.config import Settings
from core.context_attention import AttentionKeywordRule
from core.identifiers import ExternalMessageId, ExternalMessageIdInput
from core.llm import ChatReplyResult
from core.llm_providers.openai_compat import OpenAICompatProvider
from core.persona import (
    PROACTIVE_SCHEMA,
    PhysicalSignal,
    SnapshotTamperedError,
)
from core.protocol import AdapterCapabilities, IncomingMessage, PlatformAdapter
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    seal_fixture_instance,
)


def _clear_readonly(root: Path) -> None:
    clear_readonly_tree(root)


class _CaptureAdapter(PlatformAdapter):
    platform_name = "qq"

    def __init__(self, caps: AdapterCapabilities | None = None) -> None:
        self.capabilities = caps or AdapterCapabilities(
            supports_proactive=True,
            proactive_window_hours=24,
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
        return str(len(self.sent_texts))


class TestBrainRuntime(unittest.TestCase):
    def test_openai_compat_brain_private_public_lifecycle(self) -> None:
        """用真实 BotBrain 串联兼容网关，保持公域隔离并验证优雅关闭。"""

        td = tempfile.mkdtemp(prefix="muai_openai_compat_")
        try:
            root = Path(td)
            env_file = root / ".env"
            env_file.write_text(
                "\n".join(
                    [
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
                    ]
                ),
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

            client = httpx.AsyncClient(
                base_url="http://compat.test",
                transport=httpx.MockTransport(handler),
            )
            brain = BotBrain(cfg)
            brain.llm.provider = OpenAICompatProvider(
                base_url="http://compat.test",
                model="compat-chat",
                client=client,
            )
            private_adapter = _CaptureAdapter()
            public_adapter = _CaptureAdapter(
                AdapterCapabilities(
                    supports_proactive=False,
                    supports_markdown=False,
                    is_public_channel=True,
                )
            )
            public_adapter.platform_name = "bilibili"
            brain.register_adapter(private_adapter)
            brain.register_adapter(public_adapter)

            async def _run() -> None:
                try:
                    await brain.handle_incoming(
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
                        private_adapter,
                    )
                    await asyncio.sleep(0.08)
                    self.assertEqual(len(private_adapter.sent_texts), 1)

                    brain.memory.save_message(
                        session_id="qq:dm:10001",
                        user_id="qq:user:10001",
                        nickname="主人",
                        role="user",
                        content="私密银行卡密码不应进入公域",
                    )
                    original_owner_context = brain._build_owner_memory_context

                    def _public_owner_context_forbidden(**kwargs: Any) -> str:
                        del kwargs
                        raise AssertionError("public channel must skip owner memory context")

                    brain._build_owner_memory_context = _public_owner_context_forbidden
                    await brain.handle_incoming(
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
                    self.assertEqual(len(public_adapter.sent_texts), 1)
                    public_request = captured[-1]
                    self.assertNotIn("tools", public_request)
                    self.assertNotIn("银行卡密码", json.dumps(public_request, ensure_ascii=False))
                    self.assertTrue(public_adapter.sent_texts[0][2] is False)
                    ledger_files = list((root / "logs").glob("token_usage_*.jsonl"))
                    self.assertTrue(ledger_files)
                    ledger_rows = [
                        json.loads(line)
                        for line in ledger_files[0].read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    self.assertTrue(
                        any(row.get("provider") == "openai_compat" for row in ledger_rows)
                    )
                finally:
                    brain._build_owner_memory_context = original_owner_context
                    await brain.llm.aclose()
                    await brain.llm.aclose()
                    self.assertTrue(client.is_closed)
                    await brain.shutdown()

            asyncio.run(_run())
        finally:
            _clear_readonly(Path(td))
            shutil.rmtree(td, ignore_errors=True)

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
            # 未封存/缺失实例时直接 fail-fast（绝不回退旧库）
            with self.assertRaises(InstanceNotReadyError) as ctx:
                BotBrain(cfg)
            self.assertIn("尚未封存", str(ctx.exception))

            # 篡改 id_snapshot.md 时抛 SnapshotTamperedError
            sealed = seal_fixture_instance(instances_dir)
            os.chmod(sealed.snapshot_path, stat.S_IWRITE | stat.S_IREAD)
            original_snapshot = sealed.snapshot_path.read_text(encoding="utf-8")
            tampered_snapshot = original_snapshot.replace("日常测试伙伴", "篡改角色")
            self.assertNotEqual(original_snapshot, tampered_snapshot)
            sealed.snapshot_path.write_text(
                tampered_snapshot,
                encoding="utf-8",
            )
            with self.assertRaises(SnapshotTamperedError):
                BotBrain(cfg)
        finally:
            _clear_readonly(Path(td))
            shutil.rmtree(td, ignore_errors=True)

    def test_brain_muai_runtime_invariants(self) -> None:
        td = tempfile.mkdtemp(prefix="muai_runtime_")
        try:
            root = Path(td)
            env_file = root / ".env"
            env_file.write_text(
                "\n".join(
                    [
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
                    ]
                ),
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
            brain = BotBrain(cfg)
            adapter = _CaptureAdapter()
            brain.register_adapter(adapter)

            async def _run() -> None:
                try:
                    # 1) 休眠/低精力下 /帮助、/状态、/详细状态、/静音 正常响应，群聊隐藏 owner_signal_note
                    secret_note = "主人昨晚情绪低落私密线索"
                    st = brain.state_engine.get_state()
                    st.energy = 10.0
                    st.activity_mode = "休眠"
                    st.owner_signal_note = secret_note
                    st.owner_signal_expires_ts = int(datetime(2027, 1, 1).timestamp())
                    brain.state_engine.save_state(st)

                    for cmd_text in ("暮暮 /帮助", "暮暮 /状态", "暮暮 /详细状态", "暮暮 /静音"):
                        await brain.handle_incoming(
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
                            adapter,
                        )
                    self.assertEqual(len(adapter.sent_texts), 4)

                    status_text = adapter.sent_texts[1][1]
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

                    detail_text = adapter.sent_texts[2][1]
                    self.assertNotIn(secret_note, detail_text)
                    self.assertIn(f"MUAI 实例：{FIXTURE_INSTANCE_ID}", detail_text)
                    self.assertIn("LLM 异常监控：", detail_text)
                    self.assertIn("- 当前情绪：", detail_text)
                    self.assertIn("社交电量", detail_text)

                    brain._muted_sessions.discard("qq:group:100001")

                    # 2) owner_signal_note 仅在 owner_dm 触发 P6，且原文不进动态尾部
                    st = brain.state_engine.get_state()
                    st.energy = 80.0
                    st.social_battery = 80.0
                    st.mood = 55.0
                    st.activity_mode = "活跃"
                    brain.state_engine.save_state(st)

                    now_ts = int(datetime(2026, 12, 24, 15, 0).timestamp())
                    grp_cue = brain.state_engine.synthesize_tone_cue(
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

                    dm_cue = brain.state_engine.synthesize_tone_cue(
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
                    tail = brain.dialogue_renderer.render_dynamic_tail(dm_cue, [])
                    self.assertNotIn(secret_note, tail)

                    # 3) 兴趣词打上 source="interest"，衰减移除时不删手动固定唤醒词
                    manual_rules = [
                        AttentionKeywordRule(keywords=["星际公民"], weight=0.4, source="manual")
                    ]
                    brain.memory.interests.upsert_interest(
                        topic="手冲咖啡",
                        score=63.0,
                        origin_type="owner_shared",
                        last_mentioned_ts=now_ts - 10 * 86400,
                        updated_at=now_ts - 10 * 86400,
                    )
                    merged_before = brain.interest_service.merge_with_attention_rules(manual_rules)
                    self.assertEqual(
                        [r.keywords for r in merged_before if r.source == "interest"],
                        [["手冲咖啡"]],
                    )

                    brain.interest_service.decay_stale_interests(
                        now_ts, inactive_days=7, decay_points=5.0
                    )
                    merged_after = brain.interest_service.merge_with_attention_rules(manual_rules)
                    self.assertEqual(
                        [r.keywords for r in merged_after if r.source == "manual"], [["星际公民"]]
                    )
                    self.assertEqual([r for r in merged_after if r.source == "interest"], [])

                    # 4) 后台 LLM 异常触发 LLMErrorReporter 且绝不脏写业务状态
                    mat_id = brain.memory.timeline.add_event(
                        event_type="watched_video",
                        first_person_summary="看到个很有意思的复古主机修复视频",
                        sanitized_source_platform="bili",
                        timestamp=now_ts - 1800,
                    )
                    brain.memory.save_message(
                        session_id="qq:dm:10001",
                        user_id="qq:user:10001",
                        nickname="主人",
                        role="user",
                        content="刚才聊了会儿",
                        created_at=now_ts - 3600,
                    )

                    def _boom_client():
                        raise RuntimeError("503 UNAVAILABLE mock backend error")

                    brain.llm._get_client = _boom_client
                    err_before = brain.llm.error_reporter.total_errors

                    proactive_res = await brain.run_proactive_tick(now_ts=now_ts, local_hour=15)
                    self.assertEqual(len(proactive_res), 1)
                    self.assertFalse(proactive_res[0].sent)
                    self.assertGreater(brain.llm.error_reporter.total_errors, err_before)
                    self.assertEqual(brain.state_engine.get_state().consecutive_ignored, 0)
                    self.assertEqual(
                        len(
                            brain.memory.timeline.get_unshared_events(
                                event_types=("watched_video",)
                            )
                        ),
                        1,
                    )

                    refl_res = await brain.reflection_service.run_daily_reflection(
                        now_ts=int(datetime(2026, 12, 25, 3, 30).timestamp()),
                        force=True,
                    )
                    self.assertIsNone(refl_res)
                    self.assertEqual(brain.state_engine.get_state().last_reflection_ts, 0)

                    # 5) 固定前缀跨轮字节级一致 + 静音门禁 + Markdown 剥离主动派发
                    captured_prefixes: list[bytes] = []

                    async def _capture_chat(**kwargs: Any) -> ChatReplyResult:
                        captured_prefixes.append(
                            kwargs["system_instruction_override"].encode("utf-8")
                        )
                        return ChatReplyResult(text="测试回复喵")

                    brain.llm.chat_reply_with_tools = _capture_chat
                    for idx in range(2):
                        await brain.handle_incoming(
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
                            adapter,
                        )
                        await asyncio.sleep(0.08)
                    self.assertGreaterEqual(len(captured_prefixes), 2)
                    self.assertEqual(captured_prefixes[0], captured_prefixes[1])

                    ok_m, r_m, _ = brain.lifecycle_scheduler.check_hard_gates(
                        capabilities=adapter.capabilities,
                        now_ts=now_ts,
                        last_chat_ts=now_ts - 600,
                        local_hour=15,
                        is_muted=True,
                    )
                    self.assertFalse(ok_m)
                    self.assertEqual(r_m, "session_muted_blocked")

                    brain.lifecycle_scheduler._last_error_ts = 0

                    async def _ok_proactive(prompt: str, schema: dict) -> dict:
                        self.assertEqual(schema, PROACTIVE_SCHEMA)
                        return {
                            "hook_quality": "strong",
                            "should_send": True,
                            "message": "刚刷到个**复古主机修复**视频，太解压啦！",
                            "material_id": str(mat_id),
                            "timeline_note": "分享了主机修复视频",
                        }

                    brain.lifecycle_scheduler._llm_caller = _ok_proactive
                    sent_before = len(adapter.sent_texts)
                    tick_ok = await brain.run_proactive_tick(now_ts=now_ts + 4000, local_hour=16)
                    self.assertEqual(len(tick_ok), 1)
                    self.assertTrue(tick_ok[0].sent)
                    self.assertEqual(len(adapter.sent_texts), sent_before + 1)
                    self.assertEqual(
                        adapter.sent_texts[-1][1], "刚刷到个复古主机修复视频，太解压啦！"
                    )
                finally:
                    await brain.shutdown()

            asyncio.run(_run())
        finally:
            _clear_readonly(Path(td))
            shutil.rmtree(td, ignore_errors=True)

    def test_four_long_term_learning_modules_enabled(self) -> None:
        td = tempfile.mkdtemp()
        try:
            tmp = Path(td)
            instances_dir = tmp / "instances"
            seal_fixture_instance(instances_dir)

            cfg = Settings(
                env_path=tmp / ".env",
                personas_dir=FIXTURE_PERSONAS_DIR,
                instances_dir=instances_dir,
            )
            cfg.active_instance_id = FIXTURE_INSTANCE_ID
            cfg.allowed_groups = {"qq:group:100001"}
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

            async def _run() -> None:
                brain = BotBrain(cfg)
                adapter = _CaptureAdapter()
                try:
                    await brain.start_background_services()
                    learning_loop_task = brain._learning_loop_task
                    self.assertIsNotNone(learning_loop_task)
                    assert learning_loop_task is not None
                    self.assertFalse(learning_loop_task.done())

                    run_ts = int(datetime(2026, 12, 25, 3, 30).timestamp())
                    # 写入一条 10 天前未提及的旧兴趣用于验证 7 天衰减
                    brain.memory.interests.upsert_interest(
                        topic="冷门旧话题",
                        score=70.0,
                        origin_type="group_chat",
                        last_mentioned_ts=run_ts - 10 * 86400,
                        updated_at=run_ts - 10 * 86400,
                    )
                    # 写入一条私聊秘密消息，验证绝不会流入群聊长期学习素材
                    brain.memory.save_message(
                        session_id="qq:dm:10001",
                        user_id="qq:user:10001",
                        nickname="主人",
                        role="user",
                        content="这是私密银行卡密码绝不外传",
                        created_at=run_ts - 600,
                    )
                    # 写入 5 条有效群聊消息达到兴趣与自我知识库触发阈值
                    for i in range(5):
                        await brain.handle_incoming(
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
                            adapter,
                        )

                    seen_prompts: list[str] = []

                    async def _stub_structured(
                        *,
                        prompt: str,
                        response_schema: dict[str, Any],
                        operation: str = "",
                        **kwargs: Any,
                    ) -> Any:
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

                    brain.llm.generate_structured_json = _stub_structured

                    res = await brain.run_learning_tick(now_ts=run_ts)
                    self.assertGreaterEqual(res["interests_decayed"], 1)
                    self.assertEqual(res["interests_updated"], 1)
                    self.assertTrue(res["reflection_ran"])
                    self.assertTrue(res["drift_checked"])
                    self.assertEqual(res["knowledge_notes_written"], 1)
                    self.assertTrue(res["snapshot_created"])

                    # 隐私红线验证：私聊内容绝不能出现在任何后台学习 Prompt 中
                    self.assertTrue(seen_prompts)
                    for p in seen_prompts:
                        self.assertNotIn("私密银行卡密码", p)
                    # 快照与笔记确实落盘，且群聊自动归档可信度为 medium（不越权覆盖 high）
                    notes = brain.knowledge_maintainer.load_all_notes()
                    self.assertGreaterEqual(len(notes), 1)
                    self.assertEqual(notes[0].source_trust, "medium")
                    self.assertGreaterEqual(len(brain.knowledge_maintainer.list_snapshots()), 1)

                    # 验证 LLM 失败时学习计数不被提前清零
                    brain._interest_pending_msgs["qq:group:100001"] = 5
                    brain._knowledge_pending_msgs["qq:group:100001"] = 5

                    async def _fail_structured(**kwargs: Any) -> Any:
                        raise RuntimeError("503 mock failure")

                    brain.llm.generate_structured_json = _fail_structured
                    await brain.run_learning_tick(now_ts=run_ts + 600)
                    self.assertEqual(brain._interest_pending_msgs["qq:group:100001"], 5)
                    self.assertEqual(brain._knowledge_pending_msgs["qq:group:100001"], 5)

                    # 管理员 /猫薄荷 快速恢复精力并解除低电量休整期（普通群友被拦截）
                    st_low = brain.state_engine.get_state()
                    st_low.energy = 12.0
                    st_low.social_battery = 15.0
                    st_low.mood = 50.0
                    st_low.activity_mode = "休眠"
                    brain.state_engine.save_state(st_low)
                    brain.state_engine._low_battery_rest_until_ts = run_ts + 600

                    # 普通群友调用应被拒
                    await brain.handle_incoming(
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
                        adapter,
                    )
                    self.assertLess(brain.state_engine.get_state().energy, 20.0)

                    # 管理员调用应瞬间满血并清除休整期
                    await brain.handle_incoming(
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
                        adapter,
                    )
                    st_after = brain.state_engine.get_state()
                    self.assertEqual(st_after.energy, 100.0)
                    self.assertEqual(st_after.social_battery, 100.0)
                    self.assertGreaterEqual(st_after.mood, 59.0)
                    self.assertEqual(st_after.activity_mode, "活跃")
                    self.assertEqual(brain.state_engine._low_battery_rest_until_ts, 0)
                    self.assertIn("猫薄荷", adapter.sent_texts[-1][1])
                finally:
                    await brain.shutdown()
                    self.assertTrue(
                        brain._learning_loop_task is None or brain._learning_loop_task.done()
                    )

            asyncio.run(_run())
        finally:
            _clear_readonly(Path(td))
            shutil.rmtree(td, ignore_errors=True)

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

    def test_self_knowledge_injection_and_question_mode_suppresses_catchphrase(self) -> None:
        td = tempfile.mkdtemp()
        try:
            tmp = Path(td)
            instances_dir = tmp / "instances"
            seal_fixture_instance(instances_dir)

            cfg = Settings(
                env_path=tmp / ".env",
                personas_dir=FIXTURE_PERSONAS_DIR,
                instances_dir=instances_dir,
            )
            cfg.active_instance_id = FIXTURE_INSTANCE_ID
            cfg.allowed_groups = {"qq:group:100001"}
            cfg.allowed_private_users = {"qq:user:10001"}
            cfg.owner_users = {"qq:user:10001"}
            cfg.catchphrase_probability = 1.0  # 100% 触发口癖，验证提问模式能彻底屏蔽
            cfg.at_cooldown_seconds = 0.0
            cfg.reply_delay_range = (0.0, 0.0)
            cfg.followup_delay_range = (0.0, 0.0)
            cfg.message_debounce_seconds = 0.02
            cfg.followup_debounce_seconds = 0.02

            async def _run() -> None:
                brain = BotBrain(cfg)
                adapter = _CaptureAdapter()
                captured: list[dict[str, Any]] = []

                async def _capture_chat(**kwargs: Any) -> ChatReplyResult:
                    captured.append(kwargs)
                    return ChatReplyResult(text="我最近记了机械键盘的笔记~")

                brain.llm.chat_reply_with_tools = _capture_chat
                try:
                    # 写入真实日记与兴趣
                    brain.memory.timeline.add_event(
                        event_type="daily_diary",
                        first_person_summary="今天听群友聊了机械键盘，觉得挺有意思。",
                        sanitized_source_platform="internal",
                    )
                    brain.memory.interests.upsert_interest(
                        topic="机械键盘",
                        score=75.0,
                        origin_type="group_chat",
                        stance_note="轴体声音很解压",
                    )

                    await brain.handle_incoming(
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
                        adapter,
                    )
                    await asyncio.sleep(0.12)
                    self.assertEqual(len(captured), 1)
                    call = captured[0]
                    self.assertTrue(call["is_question_mode"])
                    self.assertEqual(call["catchphrase_hint"], "")
                    self.assertIn("今天听群友聊了机械键盘", call["self_knowledge_context"])
                    self.assertIn("机械键盘", call["self_knowledge_context"])
                    self.assertIn("暂无：小本本里还没记下新笔记", call["self_knowledge_context"])

                    # 普通闲聊（非提问）应正常允许口癖
                    await brain.handle_incoming(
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
                        adapter,
                    )
                    await asyncio.sleep(0.12)
                    self.assertEqual(len(captured), 2)
                    self.assertFalse(captured[1]["is_question_mode"])
                    self.assertEqual(captured[1]["self_knowledge_context"], "")

                    # 群聊问“看看日记”：只注入兴趣与学习笔记，绝不泄露 daily_diary 原文
                    await brain.handle_incoming(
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
                        adapter,
                    )
                    await asyncio.sleep(0.12)
                    self.assertEqual(len(captured), 3)
                    self.assertTrue(captured[2]["is_question_mode"])
                    self.assertIn("机械键盘", captured[2]["self_knowledge_context"])
                    self.assertNotIn(
                        "今天听群友聊了机械键盘", captured[2]["self_knowledge_context"]
                    )
                finally:
                    await brain.shutdown()

            asyncio.run(_run())
        finally:
            _clear_readonly(Path(td))
            shutil.rmtree(td, ignore_errors=True)

    def test_gemini_helium_dual_thinking_levels(self) -> None:
        """验证 gemini-helium 双档 thinking_level（高频对话 low / 晚间整理 medium）显式透传。"""
        from core.llm import GeminiLLM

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

            llm = GeminiLLM(cfg)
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
                async def generate_content(self, *, model: str, contents: Any, config: Any) -> Any:
                    recorded_configs.append((model, config))
                    return _FakeResp()

            class _FakeAio:
                models = _FakeModels()

            class _FakeClient:
                aio = _FakeAio()

            llm._get_client = lambda: _FakeClient()

            async def _run() -> None:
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

            asyncio.run(_run())
            self.assertEqual(len(recorded_configs), 3)
            self.assertEqual(recorded_configs[0][0], "gemini-helium")
            self.assertEqual(
                str(recorded_configs[0][1].thinking_config.thinking_level).lower().split(".")[-1],
                "low",
            )
            self.assertEqual(
                str(recorded_configs[1][1].thinking_config.thinking_level).lower().split(".")[-1],
                "medium",
            )
            self.assertEqual(
                str(recorded_configs[2][1].thinking_config.thinking_level).lower().split(".")[-1],
                "low",
            )
            self.assertGreaterEqual(recorded_configs[0][1].max_output_tokens, 1024)
            self.assertGreaterEqual(recorded_configs[1][1].max_output_tokens, 2048)

    def test_bot_peer_breaker_limits_rounds_and_cools_down(self) -> None:
        """验证方案 A：BOT_PEER_USERS 最多互聊 2 轮 + 强制间隔 + 超限进熔断冷却。"""
        from core.pacing import BotPeerBreaker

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

        # 触发熔断后第 3 轮拦截；冷却期内人类插话不可提前解除熔断
        breaker.on_human_message(sid, now=130.0)
        ok3, _, reason3 = breaker.evaluate_peer_message(
            sid, max_rounds=2, round_interval_range=(8.0, 15.0), cooldown_seconds=240.0, now=140.0
        )
        self.assertFalse(ok3)
        self.assertEqual(reason3, "peer_cooldown")
        self.assertGreater(breaker.remaining_cooldown(sid, now=140.0), 200.0)

        # 冷却结束后自动恢复
        ok4, _, reason4 = breaker.evaluate_peer_message(
            sid, max_rounds=2, round_interval_range=(8.0, 15.0), cooldown_seconds=240.0, now=370.0
        )
        self.assertTrue(ok4)
        self.assertEqual(reason4, "peer_allowed")

        # 集成验证：BotBrain 收到同伙机器人连续 3 次 @ 仅回复前 2 轮，第 3 轮熔断拦截且记录上下文
        td = tempfile.mkdtemp()
        try:
            tmp = Path(td)
            instances_dir = tmp / "instances"
            seal_fixture_instance(instances_dir)

            cfg = Settings(
                env_path=tmp / ".env",
                personas_dir=FIXTURE_PERSONAS_DIR,
                instances_dir=instances_dir,
            )
            cfg.active_instance_id = FIXTURE_INSTANCE_ID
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

            async def _run() -> None:
                brain = BotBrain(cfg)
                adapter = _CaptureAdapter()
                llm_calls = 0

                async def _stub_chat(**kwargs: Any) -> ChatReplyResult:
                    nonlocal llm_calls
                    llm_calls += 1
                    return ChatReplyResult(text=f"斗嘴第{llm_calls}回合喵")

                brain.llm.chat_reply_with_tools = _stub_chat
                try:
                    for i in range(3):
                        await brain.handle_incoming(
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
                            adapter,
                        )
                        await asyncio.sleep(0.08)

                    # 仅前 2 轮触发回复，第 3 轮已被熔断但消息已写入上下文
                    self.assertEqual(llm_calls, 2)
                    self.assertEqual(len(adapter.sent_texts), 2)
                    recent = brain.memory.get_recent_messages("qq:group:100001", limit=10)
                    self.assertTrue(any("第3句来斗嘴" in m.content for m in recent))
                finally:
                    await brain.shutdown()

            asyncio.run(_run())
        finally:
            _clear_readonly(Path(td))
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
