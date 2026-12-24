"""MUAI 唯一路径运行态与防篡改综合测试（全程 Mock LLM，零外部 API 调用）。"""

from __future__ import annotations

import asyncio
from datetime import datetime
import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from typing import Any

from core.brain import BotBrain, InstanceNotReadyError
from core.config import PRESETS_DIR, Settings
from core.context_attention import AttentionKeywordRule
from core.instance_manager import InstanceManager, SnapshotTamperedError
from core.lifecycle import PROACTIVE_SCHEMA
from core.llm import ChatReplyResult
from core.protocol import AdapterCapabilities, IncomingMessage, PlatformAdapter
from core.state import PhysicalSignal


def _clear_readonly(root: Path) -> None:
    if not root.exists():
        return
    for p in [root, *root.rglob("*")]:
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass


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
        reply_message_id: int | None = None,
    ) -> int | None:
        self.sent_texts.append((target_id, text, is_private))
        return len(self.sent_texts)


class TestMuaiCutover(unittest.TestCase):
    def test_brain_fail_fast_missing_or_tampered_instance(self) -> None:
        td = tempfile.mkdtemp(prefix="muai_failfast_")
        try:
            root = Path(td)
            env_file = root / ".env"
            env_file.write_text("BOT_NAME=及其猫\n", encoding="utf-8")
            instances_dir = root / "instances"

            cfg = Settings(
                env_path=env_file,
                instances_dir=instances_dir,
                active_instance_id="jiqimao_main",
            )
            # 未封存/缺失实例时直接 fail-fast（绝不回退旧库）
            with self.assertRaises(InstanceNotReadyError) as ctx:
                BotBrain(cfg)
            self.assertIn("尚未封存", str(ctx.exception))

            # 篡改 id_snapshot.md 时抛 SnapshotTamperedError
            sealed = InstanceManager(PRESETS_DIR, instances_dir).seal("jiqimao_v1", "jiqimao_main")
            os.chmod(sealed.snapshot_path, stat.S_IWRITE | stat.S_IREAD)
            sealed.snapshot_path.write_text(
                sealed.snapshot_path.read_text(encoding="utf-8").replace("猫娘伙伴", "篡改角色"),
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
                        "BOT_NAME=及其猫",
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
            InstanceManager(PRESETS_DIR, instances_dir).seal("jiqimao_v1", "jiqimao_main")
            cfg = Settings(
                env_path=env_file,
                instances_dir=instances_dir,
                active_instance_id="jiqimao_main",
                knowledge_db_path=root / "Knowledge.db",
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
                    expected_order = [
                        "- 当前版本：",
                        "- 模型：",
                        "- 当前情绪：",
                        "- 本会话记录：",
                        "- 本次启动累计回复：",
                        "- 识图缓存：",
                        "- 插话概率：",
                    ]
                    positions = [status_text.index(label) for label in expected_order]
                    self.assertEqual(positions, sorted(positions))

                    detail_text = adapter.sent_texts[2][1]
                    self.assertNotIn(secret_note, detail_text)
                    self.assertIn("MUAI 实例：jiqimao_main", detail_text)
                    self.assertIn("LLM 异常监控：", detail_text)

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
                    manual_rules = [AttentionKeywordRule(keywords=["星际公民"], weight=0.4, source="manual")]
                    brain.memory.interests.upsert_interest(
                        topic="手冲咖啡",
                        score=63.0,
                        origin_type="owner_shared",
                        last_mentioned_ts=now_ts - 10 * 86400,
                        updated_at=now_ts - 10 * 86400,
                    )
                    merged_before = brain.interest_service.merge_with_attention_rules(manual_rules)
                    self.assertEqual([r.keywords for r in merged_before if r.source == "interest"], [["手冲咖啡"]])

                    brain.interest_service.decay_stale_interests(now_ts, inactive_days=7, decay_points=5.0)
                    merged_after = brain.interest_service.merge_with_attention_rules(manual_rules)
                    self.assertEqual([r.keywords for r in merged_after if r.source == "manual"], [["星际公民"]])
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

                    brain.llm._get_client = _boom_client  # type: ignore[method-assign]
                    err_before = brain.llm.error_reporter.total_errors

                    proactive_res = await brain.run_proactive_tick(now_ts=now_ts, local_hour=15)
                    self.assertEqual(len(proactive_res), 1)
                    self.assertFalse(proactive_res[0].sent)
                    self.assertGreater(brain.llm.error_reporter.total_errors, err_before)
                    self.assertEqual(brain.state_engine.get_state().consecutive_ignored, 0)
                    self.assertEqual(len(brain.memory.timeline.get_unshared_events(event_types=("watched_video",))), 1)

                    refl_res = await brain.reflection_service.run_daily_reflection(
                        now_ts=int(datetime(2026, 12, 25, 3, 30).timestamp()),
                        force=True,
                    )
                    self.assertIsNone(refl_res)
                    self.assertEqual(brain.state_engine.get_state().last_reflection_ts, 0)

                    # 5) 固定前缀跨轮字节级一致 + 静音门禁 + Markdown 剥离主动派发
                    captured_prefixes: list[bytes] = []

                    async def _capture_chat(**kwargs: Any) -> ChatReplyResult:
                        captured_prefixes.append(kwargs["system_instruction_override"].encode("utf-8"))
                        return ChatReplyResult(text="测试回复喵")

                    brain.llm.chat_reply_with_tools = _capture_chat  # type: ignore[method-assign]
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
                    self.assertEqual(adapter.sent_texts[-1][1], "刚刷到个复古主机修复视频，太解压啦！")
                finally:
                    await brain.shutdown()

            asyncio.run(_run())
        finally:
            _clear_readonly(Path(td))
            shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
