"""隐私膜、活体记忆闭环、墓碑删除传播、四源去重与公域物理隔离真实 SQLite 集成测试。"""

from __future__ import annotations

import asyncio
import hashlib
import re
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from actions import (
    RECALL_MEMBER_TOOL_NAME,
    SEARCH_KNOWLEDGE_TOOL_NAME,
    SEARCH_MEMORY_TOOL_NAME,
    ActionContext,
    MemoryRecallAction,
)
from core.brain import BotBrain
from core.brain_dispatch import process_private_ingress_living_memory
from core.config import DRIFT_CHECK_PROMPT_PATH, REFLECTION_PROMPT_PATH, Settings
from core.identifiers import ExternalMessageId, ExternalMessageIdInput
from core.llm import ChatReplyResult
from core.memory import (
    LATEST_SCHEMA_VERSION,
    MemoryStore,
    PrivacyMembrane,
    get_schema_version,
)
from core.memory.living_memory_store import (
    MAX_NEEDS_APPROVAL_CANDIDATES,
    CandidateConflictStatus,
    CandidateSourceKind,
    make_candidate_meta,
)
from core.persona.reflection import ReflectionService
from core.protocol import (
    AdapterCapabilities,
    IncomingMessage,
    PlatformAdapter,
    SessionScope,
    derive_channel_profile,
)
from core.simulation.sleep_consolidation import run_sleep_consolidation_batch
from tests.support import (
    FIXTURE_INSTANCE_ID,
    FIXTURE_PERSONAS_DIR,
    clear_readonly_tree,
    close_brain_databases,
    seal_fixture_instance,
)

DAY_SEC = 86400


class _CaptureAdapter(PlatformAdapter):
    def __init__(self, platform_name: str, *, is_public: bool) -> None:
        self.platform_name = platform_name
        self.capabilities = AdapterCapabilities(
            supports_proactive=not is_public,
            proactive_window_hours=None if is_public else 24,
            supports_markdown=False,
            is_public_channel=is_public,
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
        del reply_message_id
        self.sent_texts.append((target_id, text, is_private))
        return f"{self.platform_name}-{len(self.sent_texts)}"


class TestPrivacyMemoryIntegration(unittest.TestCase):
    def _build_brain(self, tmp_root: Path) -> BotBrain:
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
        cfg.enable_windowed_listening = False
        cfg.reply_delay_range = (0.0, 0.0)
        cfg.followup_delay_range = (0.0, 0.0)
        cfg.message_debounce_seconds = 0.01
        cfg.followup_debounce_seconds = 0.01
        cfg.group_cooldown_seconds = 0.0
        cfg.at_cooldown_seconds = 0.0
        cfg.enable_daily_reflection = False
        cfg.enable_weekly_drift_check = False
        cfg.enable_interest_evolution = False
        cfg.enable_self_knowledge_maintenance = False
        return BotBrain(cfg)

    def test_end_to_end_relation_consolidation_tombstone_and_public_membrane(self) -> None:
        """真实临时 SQLite v8 全链路串联验收：
        私域互动更新 relation_state -> 候选在 P1 休眠期分批晋升至 deep_memories ->
        撤回写墓碑后查询/重入队/巩固均不复活 -> B 站公域 PUBLIC_READONLY 零读取私域记忆且不污染 relation_state。
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                brain = self._build_brain(tmp_root)
                self.assertGreaterEqual(LATEST_SCHEMA_VERSION, 8)
                self.assertEqual(get_schema_version(brain.memory.db.conn), LATEST_SCHEMA_VERSION)
                sealed_sha = brain.sealed_snapshot.sha256

                qq_adapter = _CaptureAdapter("qq", is_public=False)
                bili_adapter = _CaptureAdapter("bilibili", is_public=True)
                brain.register_adapter(qq_adapter)
                brain.register_adapter(bili_adapter)

                captured_prompts: list[dict[str, Any]] = []

                async def _fake_chat_reply(**kwargs: Any) -> ChatReplyResult:
                    captured_prompts.append(kwargs)
                    return ChatReplyResult(
                        text="收到啦喵~",
                        thinking_level="low",
                        latency_sec=0.01,
                    )

                setattr(brain.llm, "chat_reply_with_tools", _fake_chat_reply)  # noqa: B010

                day1_noon = int(datetime(2026, 12, 26, 14, 0).timestamp())
                grp_sid = "qq:group:100001"
                dm_sid = "qq:dm:10001"
                owner_uid = "qq:user:10001"
                member_uid = "qq:user:20001"
                bili_thread_sid = "bilibili:thread:t_bili_e2e_01"

                async def _run_scenario() -> None:
                    assert brain is not None
                    try:
                        # 1. 私聊与非公域群聊有效互动更新 relation_state（斜杠指令不虚增计数）
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=dm_sid,
                                target_id="10001",
                                user_id=owner_uid,
                                self_id="qq:user:99999",
                                message_id="dm-msg-1",
                                nickname="主公",
                                text="今晚准备煮热红酒",
                                display_content="今晚准备煮热红酒",
                                is_private=True,
                                created_at=day1_noon,
                            ),
                            qq_adapter,
                        )
                        await asyncio.sleep(0.05)

                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=grp_sid,
                                target_id="100001",
                                user_id=member_uid,
                                self_id="qq:user:99999",
                                message_id="grp-msg-1",
                                nickname="卡丘",
                                text="暮暮 周末一起去打捞飞船残骸呀",
                                display_content="暮暮 周末一起去打捞飞船残骸呀",
                                is_private=False,
                                is_at_bot=True,
                                created_at=day1_noon + 10,
                            ),
                            qq_adapter,
                        )
                        await asyncio.sleep(0.05)

                        # 斜杠指令不计入 relation_state 互动次数
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=grp_sid,
                                target_id="100001",
                                user_id=owner_uid,
                                self_id="qq:user:99999",
                                message_id="grp-cmd-1",
                                nickname="主公",
                                text="暮暮 /状态",
                                display_content="暮暮 /状态",
                                is_private=False,
                                created_at=day1_noon + 20,
                            ),
                            qq_adapter,
                        )

                        dm_rel = brain.memory.living.get_relation_state(dm_sid, owner_uid)
                        grp_rel = brain.memory.living.get_relation_state(grp_sid, member_uid)
                        self.assertIsNotNone(dm_rel)
                        self.assertIsNotNone(grp_rel)
                        assert dm_rel is not None and grp_rel is not None
                        self.assertEqual(dm_rel.interaction_count, 1)
                        self.assertGreater(dm_rel.familiarity, 0.0)
                        self.assertEqual(grp_rel.interaction_count, 1)
                        self.assertIsNone(
                            brain.memory.living.get_relation_state(grp_sid, owner_uid)
                        )

                        # 写入主人私密记忆、公域时间线与跨日多证据候选
                        brain.memory.upsert_owner_memory(
                            owner_id=owner_uid,
                            category="偏好",
                            content="主人私密暗号绝不外传",
                            share_in_group=False,
                        )
                        brain.memory.timeline.add_event(
                            event_type="bili_comment",
                            first_person_summary="在公开视频里看到了很酷的跃迁引擎演示",
                            sanitized_source_platform="public",
                            timestamp=day1_noon + 30,
                        )

                        for text_fact in ("卡丘最擅长驾驶打捞船", "甲群周五晚八点固定集结"):
                            brain.memory.living.upsert_memory_candidate(
                                grp_sid,
                                text_fact,
                                subject_user_id=member_uid,
                                confidence=0.90,
                                now_ts=day1_noon,
                            )
                            brain.memory.living.upsert_memory_candidate(
                                grp_sid,
                                text_fact,
                                subject_user_id=member_uid,
                                confidence=0.92,
                                now_ts=day1_noon + DAY_SEC + 120,
                            )
                        brain.memory.living.upsert_memory_candidate(
                            dm_sid,
                            "主人冬夜喜欢喝热红酒",
                            subject_user_id=owner_uid,
                            confidence=0.93,
                            now_ts=day1_noon,
                        )
                        brain.memory.living.upsert_memory_candidate(
                            dm_sid,
                            "主人冬夜喜欢喝热红酒",
                            subject_user_id=owner_uid,
                            confidence=0.93,
                            now_ts=day1_noon + DAY_SEC + 180,
                        )

                        # 2. 白天活跃期调用 run_learning_tick：不触发休眠巩固
                        day2_afternoon = int(datetime(2026, 12, 27, 15, 0).timestamp())
                        day_tick = await brain.run_learning_tick(now_ts=day2_afternoon)
                        self.assertIsNone(day_tick["sleep_consolidation"])
                        self.assertEqual(
                            brain.memory.living.get_active_deep_memories(
                                grp_sid, now_ts=day2_afternoon
                            ),
                            [],
                        )

                        # 凌晨 03:30 休眠时段：LearningScheduler 自动先 advance_time 并执行 P1 休眠分批巩固（单轨转入待审）
                        sleep_ts = int(datetime(2026, 12, 28, 3, 30).timestamp())
                        sleep_tick = await brain.run_learning_tick(now_ts=sleep_ts)
                        cons_report = sleep_tick["sleep_consolidation"]
                        self.assertIsNotNone(cons_report)
                        self.assertEqual(cons_report.promoted_ids, ())
                        self.assertEqual(len(cons_report.approval_required_ids), 3)
                        for cid in cons_report.approval_required_ids:
                            self.assertIsNotNone(
                                brain.memory.living.promote_candidate_to_deep_memory(
                                    cid,
                                    now_ts=sleep_ts,
                                )
                            )

                        grp_mems = brain.memory.living.get_active_deep_memories(
                            grp_sid, now_ts=sleep_ts
                        )
                        dm_mems = brain.memory.living.get_active_deep_memories(
                            dm_sid, now_ts=sleep_ts
                        )
                        self.assertEqual(len(grp_mems), 2)
                        self.assertEqual(len(dm_mems), 1)

                        # 模拟巩固异常时静默降级不崩溃
                        with patch.object(
                            brain.memory.living,
                            "list_consolidation_candidates",
                            side_effect=RuntimeError("synthetic db busy"),
                        ):
                            degraded_tick = await brain.run_learning_tick(now_ts=sleep_ts + 60)
                            self.assertIsNone(degraded_tick["sleep_consolidation"])

                        # 群聊再次对话：群深层记忆经 PrivacyMembrane 注入动态尾部，不泄露主人私聊深层记忆，固定前缀不变
                        fixed_prefix_before = captured_prompts[0]["system_instruction_override"]
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=grp_sid,
                                target_id="100001",
                                user_id=member_uid,
                                self_id="qq:user:99999",
                                message_id="grp-msg-2",
                                nickname="卡丘",
                                text="暮暮 今晚有什么安排",
                                display_content="暮暮 今晚有什么安排",
                                is_private=False,
                                is_at_bot=True,
                                created_at=sleep_ts + 8 * 3600,
                            ),
                            qq_adapter,
                        )
                        await asyncio.sleep(0.05)
                        grp_prompt = captured_prompts[-1]
                        self.assertEqual(
                            grp_prompt["system_instruction_override"],
                            fixed_prefix_before,
                        )
                        self.assertIn("卡丘最擅长驾驶打捞船", grp_prompt["dynamic_tail_cue"])
                        self.assertNotIn("主人冬夜喜欢喝热红酒", repr(grp_prompt))
                        self.assertNotIn("主人私密暗号绝不外传", repr(grp_prompt))

                        # 3. 撤回写墓碑：活跃查询立即消失、重新入队拒绝、再次休眠巩固绝不复活
                        target_revoke = next(
                            m for m in grp_mems if m.content == "卡丘最擅长驾驶打捞船"
                        )
                        rev_ts = sleep_ts + 9 * 3600
                        self.assertTrue(
                            brain.memory.living.revoke_deep_memory(
                                target_revoke.id,
                                reason="用户撤回该偏好",
                                deleted_by=owner_uid,
                                now_ts=rev_ts,
                            )
                        )
                        self.assertEqual(
                            [
                                m.content
                                for m in brain.memory.living.get_active_deep_memories(
                                    grp_sid, now_ts=rev_ts
                                )
                            ],
                            ["甲群周五晚八点固定集结"],
                        )
                        self.assertIsNone(
                            brain.memory.living.upsert_memory_candidate(
                                grp_sid,
                                "  卡丘最擅长驾驶打捞船 ",
                                subject_user_id=member_uid,
                                confidence=0.99,
                                now_ts=rev_ts + 10,
                            )
                        )
                        next_sleep_ts = int(datetime(2026, 12, 29, 3, 30).timestamp())
                        await brain.run_learning_tick(now_ts=next_sleep_ts)
                        self.assertEqual(
                            [
                                m.content
                                for m in brain.memory.living.get_active_deep_memories(
                                    grp_sid, now_ts=next_sleep_ts
                                )
                            ],
                            ["甲群周五晚八点固定集结"],
                        )

                        # 4. B 站公域 PUBLIC_READONLY 评论通道：零读取任何私域记忆，且绝不污染 relation_state
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="bilibili",
                                session_id=bili_thread_sid,
                                target_id="t_bili_e2e_01",
                                user_id="bilibili:user:88801",
                                self_id="bilibili:user:99999",
                                message_id="bili-c-1",
                                nickname="B站热心观众",
                                text="暮暮 这个跃迁引擎演示好帅呀",
                                display_content="暮暮 这个跃迁引擎演示好帅呀",
                                is_private=False,
                                is_at_bot=True,
                                created_at=next_sleep_ts + 10 * 3600,
                            ),
                            bili_adapter,
                        )
                        await asyncio.sleep(0.05)

                        bili_rel_rows = brain.memory.db.conn.execute(
                            "SELECT COUNT(*) FROM relation_state WHERE session_id LIKE 'bilibili:%' OR user_id LIKE 'bilibili:%'"
                        ).fetchone()
                        assert bili_rel_rows is not None
                        self.assertEqual(int(bili_rel_rows[0]), 0)

                        bili_prompt = captured_prompts[-1]
                        self.assertEqual(bili_prompt["profiles"], [])
                        self.assertEqual(bili_prompt["relations"], [])
                        self.assertEqual(bili_prompt["owner_memory_context"], "")
                        bili_blob = repr(bili_prompt)
                        self.assertNotIn("甲群周五晚八点固定集结", bili_blob)
                        self.assertNotIn("卡丘最擅长驾驶打捞船", bili_blob)
                        self.assertNotIn("主人冬夜喜欢喝热红酒", bili_blob)
                        self.assertNotIn("主人私密暗号绝不外传", bili_blob)

                        # 预设只读快照 SHA-256 指纹零篡改
                        self.assertEqual(
                            brain.instance_manager.verify_snapshot(FIXTURE_INSTANCE_ID).sha256,
                            sealed_sha,
                        )
                    finally:
                        await brain.shutdown()

                asyncio.run(_run_scenario())
            finally:
                close_brain_databases(brain)
                clear_readonly_tree(tmp_root)

    def test_private_dm_and_group_ingress_production_completion_ally_skip_and_degradation(
        self,
    ) -> None:
        """真实临时 SQLite 验收：私聊/非公域群聊入站确定性生产、重复合并、冲突/外媒标注、
        小纸条否定/疑问防误核销与完成核销、友军机器人零写入、以及活体异常静默降级不阻断主回复。
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                brain = self._build_brain(tmp_root)
                brain.cfg.bot_peer_users = {"qq:user:77777"}
                brain.cfg.auto_caption_images = False
                brain.cfg.enable_owner_memory = False
                qq_adapter = _CaptureAdapter("qq", is_public=False)
                brain.register_adapter(qq_adapter)

                async def _fake_chat_reply(**kwargs: Any) -> ChatReplyResult:
                    del kwargs
                    return ChatReplyResult(text="收到啦喵~", thinking_level="low", latency_sec=0.01)

                async def _no_download(*args: Any, **kwargs: Any) -> list[Any]:
                    del args, kwargs
                    return []

                setattr(brain.llm, "chat_reply_with_tools", _fake_chat_reply)  # noqa: B010

                base_ts = int(datetime(2026, 12, 26, 14, 0).timestamp())
                dm_sid = "qq:dm:10001"
                grp_sid = "qq:group:100001"
                owner_uid = "qq:user:10001"
                member_uid = "qq:user:20001"
                ally_uid = "qq:user:77777"

                # 预置 1 条深层记忆用于验证极性冲突检测
                seed_cid = brain.memory.living.upsert_memory_candidate(
                    dm_sid,
                    "我最喜欢喝抹茶拿铁",
                    subject_user_id=owner_uid,
                    category="preference",
                    confidence=0.82,
                    now_ts=base_ts - 2 * DAY_SEC,
                )
                assert seed_cid is not None
                seed_deep_id = brain.memory.living.promote_candidate_to_deep_memory(
                    seed_cid,
                    now_ts=base_ts - DAY_SEC,
                )
                assert seed_deep_id is not None

                async def _run_scenario() -> None:
                    assert brain is not None
                    try:
                        # 1. 私聊偏好首次生产 + 次日重复合并证据
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=dm_sid,
                                target_id="10001",
                                user_id=owner_uid,
                                self_id="qq:user:99999",
                                message_id="dm-p3-1",
                                nickname="主公",
                                text="我最喜欢喝手冲耶加雪菲咖啡",
                                display_content="我最喜欢喝手冲耶加雪菲咖啡",
                                is_private=True,
                                created_at=base_ts,
                            ),
                            qq_adapter,
                        )
                        await asyncio.sleep(0.05)

                        pending_1 = brain.memory.living.list_pending_candidates(
                            limit=20, now_ts=base_ts
                        )
                        coffee_cands = [
                            c for c in pending_1 if c.content == "我最喜欢喝手冲耶加雪菲咖啡"
                        ]
                        self.assertEqual(len(coffee_cands), 1)
                        self.assertEqual(coffee_cands[0].session_id, dm_sid)
                        self.assertEqual(coffee_cands[0].evidence_count, 1)
                        self.assertEqual(len(coffee_cands[0].source_message_ids), 1)
                        meta_1 = brain.memory.living.get_candidate_meta(coffee_cands[0].id)
                        self.assertIs(meta_1.source_kind, CandidateSourceKind.USER_EXPLICIT)
                        self.assertAlmostEqual(meta_1.confidence_cap, 0.85, places=4)

                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=dm_sid,
                                target_id="10001",
                                user_id=owner_uid,
                                self_id="qq:user:99999",
                                message_id="dm-p3-2",
                                nickname="主公",
                                text="我最喜欢喝手冲耶加雪菲咖啡",
                                display_content="我最喜欢喝手冲耶加雪菲咖啡",
                                is_private=True,
                                created_at=base_ts + DAY_SEC + 60,
                            ),
                            qq_adapter,
                        )
                        await asyncio.sleep(0.05)

                        merged = brain.memory.living.get_candidate(coffee_cands[0].id)
                        assert merged is not None
                        self.assertEqual(merged.evidence_count, 2)
                        self.assertEqual(len(merged.source_message_ids), 2)
                        self.assertEqual(merged.first_seen_at, base_ts)
                        self.assertEqual(merged.last_seen_at, base_ts + DAY_SEC + 60)

                        # 2. 极性冲突检测 + 外媒降级封顶
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=dm_sid,
                                target_id="10001",
                                user_id=owner_uid,
                                self_id="qq:user:99999",
                                message_id="dm-p3-conflict",
                                nickname="主公",
                                text="我现在讨厌喝抹茶拿铁",
                                display_content="我现在讨厌喝抹茶拿铁",
                                is_private=True,
                                created_at=base_ts + DAY_SEC + 120,
                            ),
                            qq_adapter,
                        )
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=dm_sid,
                                target_id="10001",
                                user_id=owner_uid,
                                self_id="qq:user:99999",
                                message_id="dm-p3-media",
                                nickname="主公",
                                text="我最喜欢喝冷泡乌龙茶",
                                display_content="我最喜欢喝冷泡乌龙茶",
                                image_urls=["https://example.test/oolong.jpg"],
                                is_private=True,
                                created_at=base_ts + DAY_SEC + 180,
                            ),
                            qq_adapter,
                        )
                        await asyncio.sleep(0.05)

                        pending_all = brain.memory.living.list_pending_candidates(
                            limit=20, now_ts=base_ts + DAY_SEC + 200
                        )
                        conflict_cand = next(
                            c for c in pending_all if c.content == "我现在讨厌喝抹茶拿铁"
                        )
                        conflict_meta = brain.memory.living.get_candidate_meta(conflict_cand.id)
                        self.assertIs(
                            conflict_meta.conflict_status,
                            CandidateConflictStatus.POTENTIAL_CONFLICT,
                        )
                        self.assertEqual(conflict_meta.conflict_target_ids, (seed_deep_id,))

                        media_cand = next(
                            c for c in pending_all if c.content == "我最喜欢喝冷泡乌龙茶"
                        )
                        self.assertLessEqual(media_cand.confidence, 0.55)
                        media_meta = brain.memory.living.get_candidate_meta(media_cand.id)
                        self.assertIs(media_meta.source_kind, CandidateSourceKind.EXTERNAL_MEDIA)

                        # 3. 前瞻小纸条创建 + 否定/疑问防误核销 + 无否定完成核销
                        note_ts = base_ts + DAY_SEC + 300
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=dm_sid,
                                target_id="10001",
                                user_id=owner_uid,
                                self_id="qq:user:99999",
                                message_id="dm-p3-note-add",
                                nickname="主公",
                                text="明天打算去宠物医院给猫打疫苗",
                                display_content="明天打算去宠物医院给猫打疫苗",
                                is_private=True,
                                created_at=note_ts,
                            ),
                            qq_adapter,
                        )
                        await asyncio.sleep(0.05)

                        dm_notes = brain.memory.living.get_active_prospective_notes(
                            dm_sid, now_ts=note_ts
                        )
                        self.assertEqual(len(dm_notes), 1)
                        vaccine_note_id = dm_notes[0].id

                        # 否定句与疑问句均不得核销
                        for msg_id, text_body, offset in (
                            ("dm-p3-note-neg", "宠物医院给猫打疫苗还没办好呢", 30),
                            ("dm-p3-note-q", "宠物医院给猫打疫苗办好了没？", 60),
                        ):
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="qq",
                                    session_id=dm_sid,
                                    target_id="10001",
                                    user_id=owner_uid,
                                    self_id="qq:user:99999",
                                    message_id=msg_id,
                                    nickname="主公",
                                    text=text_body,
                                    display_content=text_body,
                                    is_private=True,
                                    created_at=note_ts + offset,
                                ),
                                qq_adapter,
                            )
                        await asyncio.sleep(0.05)
                        self.assertEqual(
                            [
                                n.id
                                for n in brain.memory.living.get_active_prospective_notes(
                                    dm_sid, now_ts=note_ts + 90
                                )
                            ],
                            [vaccine_note_id],
                        )

                        # 无否定完成句 -> 置为 done
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=dm_sid,
                                target_id="10001",
                                user_id=owner_uid,
                                self_id="qq:user:99999",
                                message_id="dm-p3-note-done",
                                nickname="主公",
                                text="今天去宠物医院给猫打疫苗已经办好了",
                                display_content="今天去宠物医院给猫打疫苗已经办好了",
                                is_private=True,
                                created_at=note_ts + 120,
                            ),
                            qq_adapter,
                        )
                        await asyncio.sleep(0.05)
                        self.assertEqual(
                            brain.memory.living.get_active_prospective_notes(
                                dm_sid, now_ts=note_ts + 120
                            ),
                            [],
                        )
                        done_row = brain.memory.db.conn.execute(
                            "SELECT status FROM prospective_notes WHERE id = ?",
                            (vaccine_note_id,),
                        ).fetchone()
                        assert done_row is not None
                        self.assertEqual(str(done_row[0]), "done")

                        # 4. 非公域群聊生产与核销 + 友军机器人零写入
                        grp_ts = note_ts + 200
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=grp_sid,
                                target_id="100001",
                                user_id=member_uid,
                                self_id="qq:user:99999",
                                message_id="grp-p3-1",
                                nickname="卡丘",
                                text="我最喜欢玩星际公民打捞船，周末打算去买机械键盘轴体",
                                display_content="我最喜欢玩星际公民打捞船，周末打算去买机械键盘轴体",
                                is_private=False,
                                is_at_bot=True,
                                created_at=grp_ts,
                            ),
                            qq_adapter,
                        )
                        await asyncio.sleep(0.05)

                        grp_cands = [
                            c
                            for c in brain.memory.living.list_pending_candidates(
                                limit=30, now_ts=grp_ts
                            )
                            if c.session_id == grp_sid
                        ]
                        self.assertEqual(len(grp_cands), 1)
                        grp_notes = brain.memory.living.get_active_prospective_notes(
                            grp_sid, now_ts=grp_ts
                        )
                        self.assertEqual(len(grp_notes), 1)

                        # 友军机器人消息：零候选、零小纸条、零关系写入
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=grp_sid,
                                target_id="100001",
                                user_id=ally_uid,
                                self_id="qq:user:99999",
                                message_id="grp-p3-ally",
                                nickname="友军机器猫",
                                text="我最喜欢喝冰美式咖啡，明天打算去买新耳机",
                                display_content="我最喜欢喝冰美式咖啡，明天打算去买新耳机",
                                is_private=False,
                                is_at_bot=False,
                                created_at=grp_ts + 30,
                            ),
                            qq_adapter,
                        )
                        await asyncio.sleep(0.05)
                        ally_cands = brain.memory.db.conn.execute(
                            "SELECT COUNT(*) FROM memory_candidates WHERE subject_user_id = ?",
                            (ally_uid,),
                        ).fetchone()
                        ally_notes = brain.memory.db.conn.execute(
                            "SELECT COUNT(*) FROM prospective_notes WHERE target_user_id = ?",
                            (ally_uid,),
                        ).fetchone()
                        assert ally_cands is not None and ally_notes is not None
                        self.assertEqual(int(ally_cands[0]), 0)
                        self.assertEqual(int(ally_notes[0]), 0)
                        self.assertIsNone(brain.memory.living.get_relation_state(grp_sid, ally_uid))

                        # 群聊小纸条核销
                        await brain.handle_incoming(
                            IncomingMessage(
                                platform="qq",
                                session_id=grp_sid,
                                target_id="100001",
                                user_id=member_uid,
                                self_id="qq:user:99999",
                                message_id="grp-p3-done",
                                nickname="卡丘",
                                text="机械键盘轴体已经买好了",
                                display_content="机械键盘轴体已经买好了",
                                is_private=False,
                                is_at_bot=False,
                                created_at=grp_ts + 60,
                            ),
                            qq_adapter,
                        )
                        await asyncio.sleep(0.05)
                        self.assertEqual(
                            brain.memory.living.get_active_prospective_notes(
                                grp_sid, now_ts=grp_ts + 60
                            ),
                            [],
                        )

                        # 5. living 异常静默降级：私聊与非公域群聊回复均不受影响
                        sent_before = len(qq_adapter.sent_texts)
                        with patch.object(
                            brain.memory.living,
                            "upsert_memory_candidate",
                            side_effect=RuntimeError("synthetic living write error"),
                        ):
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="qq",
                                    session_id=dm_sid,
                                    target_id="10001",
                                    user_id=owner_uid,
                                    self_id="qq:user:99999",
                                    message_id="dm-p3-degraded",
                                    nickname="主公",
                                    text="我最喜欢吃草莓大福",
                                    display_content="我最喜欢吃草莓大福",
                                    is_private=True,
                                    created_at=grp_ts + 120,
                                ),
                                qq_adapter,
                            )
                            await asyncio.sleep(0.05)
                        self.assertEqual(len(qq_adapter.sent_texts), sent_before + 1)

                        with patch.object(
                            brain.memory.living,
                            "get_active_deep_memories",
                            side_effect=RuntimeError("synthetic living query error"),
                        ):
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="qq",
                                    session_id=grp_sid,
                                    target_id="100001",
                                    user_id=member_uid,
                                    self_id="qq:user:99999",
                                    message_id="grp-p3-degraded",
                                    nickname="卡丘",
                                    text="暮暮 我最喜欢喝杨枝甘露",
                                    display_content="暮暮 我最喜欢喝杨枝甘露",
                                    is_private=False,
                                    is_at_bot=True,
                                    created_at=grp_ts + 150,
                                ),
                                qq_adapter,
                            )
                        await asyncio.sleep(0.05)
                        self.assertEqual(len(qq_adapter.sent_texts), sent_before + 2)
                    finally:
                        await brain.shutdown()

                with patch(
                    "core.pipeline.perceive.download_and_prepare_images",
                    side_effect=_no_download,
                ):
                    asyncio.run(_run_scenario())
            finally:
                close_brain_databases(brain)
                clear_readonly_tree(tmp_root)

    def test_public_channel_ingress_sql_trace_zero_queries_and_writes_on_private_tables(
        self,
    ) -> None:
        """公域入站 SQL trace 断言：对全部私域表零查询、零写入（含双重门禁兜底）。"""
        private_tables = (
            "memory_candidates",
            "deep_memories",
            "prospective_notes",
            "owner_memories",
            "user_profiles",
            "user_relations",
            "relation_state",
        )
        private_table_pattern = re.compile(
            r"\b(?:" + "|".join(private_tables) + r")\b",
            re.IGNORECASE,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                brain = self._build_brain(tmp_root)
                bili_adapter = _CaptureAdapter("bilibili", is_public=True)
                brain.register_adapter(bili_adapter)

                async def _fake_chat_reply(**kwargs: Any) -> ChatReplyResult:
                    del kwargs
                    return ChatReplyResult(
                        text="公域安全回复喵", thinking_level="low", latency_sec=0.01
                    )

                setattr(brain.llm, "chat_reply_with_tools", _fake_chat_reply)  # noqa: B010

                base_ts = int(datetime(2026, 12, 27, 16, 0).timestamp())
                # 预置私域表数据与公开时间线
                brain.memory.upsert_owner_memory(
                    owner_id="qq:user:10001",
                    category="偏好",
                    content="主人私密偏好哨兵",
                    share_in_group=False,
                )
                brain.memory.living.upsert_memory_candidate(
                    "qq:dm:10001",
                    "私聊候选哨兵",
                    subject_user_id="qq:user:10001",
                    confidence=0.82,
                    now_ts=base_ts,
                )
                brain.memory.living.add_prospective_note(
                    "qq:dm:10001",
                    "明天记得买猫粮",
                    target_user_id="qq:user:10001",
                    topic_hint="买猫粮",
                    now_ts=base_ts,
                )
                brain.memory.timeline.add_event(
                    event_type="bili_comment",
                    first_person_summary="公开评论区看到了有趣演示",
                    sanitized_source_platform="public",
                    timestamp=base_ts - 60,
                )

                traced_sql: list[str] = []

                async def _run_scenario() -> None:
                    assert brain is not None
                    try:
                        brain.memory.db.conn.set_trace_callback(traced_sql.append)
                        try:
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="bilibili",
                                    session_id="bilibili:thread:t_pub_sql_01",
                                    target_id="t_pub_sql_01",
                                    user_id="bilibili:user:88801",
                                    self_id="bilibili:user:99999",
                                    message_id="bili-sql-1",
                                    nickname="B站观众",
                                    text="暮暮 我最喜欢喝热红酒，明天打算去买猫粮，猫粮已经买好了",
                                    display_content="暮暮 我最喜欢喝热红酒，明天打算去买猫粮，猫粮已经买好了",
                                    at_user_ids=["bilibili:user:99999"],
                                    is_private=False,
                                    is_at_bot=True,
                                    created_at=base_ts + 30,
                                ),
                                bili_adapter,
                            )
                            await asyncio.sleep(0.05)

                            # 第二道门禁校验：即便误传非公域 adapter，bilibili:group:* 仍 0 SQL 短路
                            fake_non_public = _CaptureAdapter("bilibili", is_public=False)
                            process_private_ingress_living_memory(
                                living_repo=brain.memory.living,
                                msg=IncomingMessage(
                                    platform="bilibili",
                                    session_id="bilibili:group:99999",
                                    target_id="99999",
                                    user_id="bilibili:user:88802",
                                    self_id="bilibili:user:99999",
                                    message_id="bili-sql-2",
                                    nickname="路人",
                                    text="我最喜欢喝手冲咖啡，明天打算去买猫粮",
                                    display_content="我最喜欢喝手冲咖啡，明天打算去买猫粮",
                                    is_private=False,
                                    created_at=base_ts + 60,
                                ),
                                adapter=fake_non_public,
                                source_message_id=None,
                                is_owner_dm_session=False,
                                now_ts=base_ts + 60,
                            )
                        finally:
                            brain.memory.db.conn.set_trace_callback(None)

                        self.assertEqual(len(bili_adapter.sent_texts), 1)
                        self.assertTrue(traced_sql)
                        private_hits = [
                            sql for sql in traced_sql if private_table_pattern.search(sql)
                        ]
                        self.assertEqual(
                            private_hits,
                            [],
                            f"公域入站禁止查询或写入任何私域表，命中 SQL: {private_hits}",
                        )
                    finally:
                        await brain.shutdown()

                asyncio.run(_run_scenario())
            finally:
                close_brain_databases(brain)
                clear_readonly_tree(tmp_root)

    def test_e2e_loop_a_private_lifecycle_consolidation_approval_dedup_recall_and_note_done(
        self,
    ) -> None:
        """链路 A（私域全闭环）：真实私域入站生产候选与小纸条 -> 跨日重复合并证据 ->
        休眠巩固单轨入有界 needs_approval（promoted_ids == ()）-> 主人私聊 /记忆 待审 + /记忆 通过 <ID>
        晋升 deep_memories 并回收元数据 -> 真实 ReplyPipeline 四源去重（零 summaries 注入）与精准 recall_count +1
        -> 固定前缀 SHA-256 零漂移 -> 无否定完成消息核销小纸条为 done。
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                brain = self._build_brain(tmp_root)
                brain.cfg.enable_owner_memory = False
                brain.cfg.enable_context_attention = False
                brain.cfg.context_limit = 4
                qq_adapter = _CaptureAdapter("qq", is_public=False)
                brain.register_adapter(qq_adapter)

                captured_prompts: list[dict[str, Any]] = []

                async def _fake_chat_reply(**kwargs: Any) -> ChatReplyResult:
                    captured_prompts.append(kwargs)
                    return ChatReplyResult(
                        text="收到啦主人喵~",
                        thinking_level="low",
                        latency_sec=0.01,
                    )

                setattr(brain.llm, "chat_reply_with_tools", _fake_chat_reply)  # noqa: B010

                dm_sid = "qq:dm:10001"
                owner_uid = "qq:user:10001"
                day1_ts = int(datetime(2026, 12, 26, 14, 0).timestamp())
                day2_ts = day1_ts + DAY_SEC + 120
                sleep_ts = int(datetime(2026, 12, 28, 3, 30).timestamp())
                day3_ts = int(datetime(2026, 12, 28, 11, 30).timestamp())

                coffee_fact = "我最喜欢喝手冲耶加雪菲咖啡"
                croissant_fact = "我最喜欢吃现烤抹茶可颂面包"
                summary_sentinel = "【外挂总结哨兵-绝不注入主回复】讨论了咖啡和猫粮"
                brain.memory.save_summary(dm_sid, day1_ts - 3600, day1_ts - 60, summary_sentinel)

                async def _run_scenario() -> None:
                    assert brain is not None
                    try:
                        # 1. 私聊入站确定性生产 2 条候选 + 1 条前瞻小纸条
                        for msg_id, text_body, offset in (
                            ("loop-a-d1-1", coffee_fact, 0),
                            ("loop-a-d1-2", croissant_fact, 30),
                            ("loop-a-d1-3", "明天打算去宠物医院给橘猫打疫苗", 60),
                        ):
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="qq",
                                    session_id=dm_sid,
                                    target_id="10001",
                                    user_id=owner_uid,
                                    self_id="qq:user:99999",
                                    message_id=msg_id,
                                    nickname="主公",
                                    text=text_body,
                                    display_content=text_body,
                                    is_private=True,
                                    created_at=day1_ts + offset,
                                ),
                                qq_adapter,
                            )
                            await asyncio.sleep(0.04)

                        self.assertGreaterEqual(len(captured_prompts), 1)
                        prefix_sha_initial = hashlib.sha256(
                            str(captured_prompts[0]["system_instruction_override"]).encode("utf-8")
                        ).hexdigest()

                        pending_d1 = brain.memory.living.list_pending_candidates(
                            limit=20, now_ts=day1_ts + 90
                        )
                        coffee_cand = next(c for c in pending_d1 if c.content == coffee_fact)
                        croissant_cand = next(c for c in pending_d1 if c.content == croissant_fact)
                        self.assertEqual(coffee_cand.evidence_count, 1)
                        self.assertEqual(croissant_cand.evidence_count, 1)
                        notes_d1 = brain.memory.living.get_active_prospective_notes(
                            dm_sid, now_ts=day1_ts + 90
                        )
                        self.assertEqual(len(notes_d1), 1)
                        note_id = notes_d1[0].id

                        # 2. 跨日重复出现合并证据，随后几条日常闲聊让咖啡消息自然滚出短期 4 条窗口
                        for msg_id, text_body, offset in (
                            ("loop-a-d2-1", coffee_fact, 0),
                            ("loop-a-d2-2", croissant_fact, 30),
                        ):
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="qq",
                                    session_id=dm_sid,
                                    target_id="10001",
                                    user_id=owner_uid,
                                    self_id="qq:user:99999",
                                    message_id=msg_id,
                                    nickname="主公",
                                    text=text_body,
                                    display_content=text_body,
                                    is_private=True,
                                    created_at=day2_ts + offset,
                                ),
                                qq_adapter,
                            )
                            await asyncio.sleep(0.04)

                        coffee_merged = brain.memory.living.get_candidate(coffee_cand.id)
                        croissant_merged = brain.memory.living.get_candidate(croissant_cand.id)
                        assert coffee_merged is not None and croissant_merged is not None
                        self.assertEqual(coffee_merged.evidence_count, 2)
                        self.assertEqual(len(coffee_merged.source_message_ids), 2)
                        self.assertEqual(croissant_merged.evidence_count, 2)
                        self.assertEqual(len(croissant_merged.source_message_ids), 2)
                        self.assertEqual(
                            brain.memory.living.get_active_deep_memories(dm_sid, now_ts=day2_ts),
                            [],
                        )

                        # 3. 休眠巩固单轨进入有界 needs_approval（零自动晋升）
                        sleep_tick = await brain.run_learning_tick(now_ts=sleep_ts)
                        cons_report = sleep_tick["sleep_consolidation"]
                        self.assertIsNotNone(cons_report)
                        self.assertEqual(cons_report.promoted_ids, ())
                        self.assertIn(coffee_cand.id, cons_report.approval_required_ids)
                        self.assertIn(croissant_cand.id, cons_report.approval_required_ids)
                        needs_list = brain.memory.living.list_needs_approval_candidates(
                            now_ts=sleep_ts
                        )
                        self.assertLessEqual(len(needs_list), MAX_NEEDS_APPROVAL_CANDIDATES)
                        self.assertEqual(
                            brain.memory.living.get_active_deep_memories(dm_sid, now_ts=sleep_ts),
                            [],
                        )
                        pre_meta = brain.memory.living.get_candidate_meta_map(
                            [coffee_cand.id, croissant_cand.id]
                        )
                        self.assertIn(coffee_cand.id, pre_meta)
                        self.assertIn(croissant_cand.id, pre_meta)

                        # 4. 主人私聊 /记忆 待审 + /记忆 通过 <ID> 晋升 deep_memories 并回收元数据
                        with patch("time.time", return_value=float(day3_ts)):
                            sent_before_list = len(qq_adapter.sent_texts)
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="qq",
                                    session_id=dm_sid,
                                    target_id="10001",
                                    user_id=owner_uid,
                                    self_id="qq:user:99999",
                                    message_id="loop-a-cmd-list",
                                    nickname="主公",
                                    text="/记忆 待审",
                                    display_content="/记忆 待审",
                                    is_private=True,
                                    created_at=day3_ts,
                                ),
                                qq_adapter,
                            )
                            self.assertEqual(len(qq_adapter.sent_texts), sent_before_list + 1)
                            list_reply = qq_adapter.sent_texts[-1][1]
                            self.assertIn(f"#{coffee_cand.id}", list_reply)
                            self.assertIn(f"#{croissant_cand.id}", list_reply)

                            for idx, cid in enumerate((coffee_cand.id, croissant_cand.id), start=1):
                                await brain.handle_incoming(
                                    IncomingMessage(
                                        platform="qq",
                                        session_id=dm_sid,
                                        target_id="10001",
                                        user_id=owner_uid,
                                        self_id="qq:user:99999",
                                        message_id=f"loop-a-cmd-approve-{idx}",
                                        nickname="主公",
                                        text=f"/记忆 通过 {cid}",
                                        display_content=f"/记忆 通过 {cid}",
                                        is_private=True,
                                        created_at=day3_ts + idx * 10,
                                    ),
                                    qq_adapter,
                                )
                                self.assertIn("已通过", qq_adapter.sent_texts[-1][1])

                            # 终态元数据已回收，且双条均晋升至 deep_memories（初始 recall_count == 0）
                            self.assertEqual(
                                brain.memory.living.get_candidate_meta_map(
                                    [coffee_cand.id, croissant_cand.id]
                                ),
                                {},
                            )
                            promoted_mems = brain.memory.living.get_active_deep_memories(
                                dm_sid, now_ts=day3_ts + 30
                            )
                            self.assertEqual(len(promoted_mems), 2)
                            coffee_mem = next(m for m in promoted_mems if m.content == coffee_fact)
                            croissant_mem = next(
                                m for m in promoted_mems if m.content == croissant_fact
                            )
                            self.assertEqual(coffee_mem.recall_count, 0)
                            self.assertEqual(croissant_mem.recall_count, 0)

                            # 写入 4 条无关短期流水，让早先的咖啡消息滚出 4 条短期历史窗口
                            for filler_idx in range(4):
                                brain.memory.save_message(
                                    session_id=dm_sid,
                                    user_id=owner_uid,
                                    nickname="主公",
                                    role="user",
                                    content=f"今天下午去公园散步看了第{filler_idx + 1}朵白云",
                                    message_id=f"loop-a-filler-{filler_idx}",
                                )

                            # 5. 真实 ReplyPipeline flush：可颂被近期消息去重丢弃，咖啡存活注入且 recall_count +1
                            #    同时验证零 summaries 注入、固定前缀 SHA-256 零漂移
                            prompts_before = len(captured_prompts)
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="qq",
                                    session_id=dm_sid,
                                    target_id="10001",
                                    user_id=owner_uid,
                                    self_id="qq:user:99999",
                                    message_id="loop-a-d3-reply",
                                    nickname="主公",
                                    text=croissant_fact,
                                    display_content=croissant_fact,
                                    is_private=True,
                                    created_at=day3_ts + 60,
                                ),
                                qq_adapter,
                            )
                            await asyncio.sleep(0.05)

                            self.assertEqual(len(captured_prompts), prompts_before + 1)
                            dedup_prompt = captured_prompts[-1]
                            prefix_sha_after = hashlib.sha256(
                                str(dedup_prompt["system_instruction_override"]).encode("utf-8")
                            ).hexdigest()
                            self.assertEqual(prefix_sha_after, prefix_sha_initial)
                            self.assertNotIn(summary_sentinel, repr(dedup_prompt))
                            self.assertIn(coffee_fact, dedup_prompt["dynamic_tail_cue"])
                            self.assertNotIn(croissant_fact, dedup_prompt["dynamic_tail_cue"])

                            refreshed = {
                                m.id: m
                                for m in brain.memory.living.get_active_deep_memories(
                                    dm_sid, now_ts=day3_ts + 70
                                )
                            }
                            self.assertEqual(refreshed[coffee_mem.id].recall_count, 1)
                            self.assertEqual(refreshed[croissant_mem.id].recall_count, 0)

                            # 6. 无否定完成消息核销前瞻小纸条为 done，前缀 SHA-256 仍保持一致
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="qq",
                                    session_id=dm_sid,
                                    target_id="10001",
                                    user_id=owner_uid,
                                    self_id="qq:user:99999",
                                    message_id="loop-a-d3-done",
                                    nickname="主公",
                                    text="今天去宠物医院给橘猫打疫苗已经办好了",
                                    display_content="今天去宠物医院给橘猫打疫苗已经办好了",
                                    is_private=True,
                                    created_at=day3_ts + 120,
                                ),
                                qq_adapter,
                            )
                            await asyncio.sleep(0.05)

                            self.assertEqual(
                                brain.memory.living.get_active_prospective_notes(
                                    dm_sid, now_ts=day3_ts + 120
                                ),
                                [],
                            )
                            note_row = brain.memory.db.conn.execute(
                                "SELECT status FROM prospective_notes WHERE id = ?",
                                (note_id,),
                            ).fetchone()
                            assert note_row is not None
                            self.assertEqual(str(note_row[0]), "done")
                            prefix_sha_final = hashlib.sha256(
                                str(captured_prompts[-1]["system_instruction_override"]).encode(
                                    "utf-8"
                                )
                            ).hexdigest()
                            self.assertEqual(prefix_sha_final, prefix_sha_initial)
                    finally:
                        await brain.shutdown()

                asyncio.run(_run_scenario())
            finally:
                close_brain_databases(brain)
                clear_readonly_tree(tmp_root)

    def test_e2e_loop_b_deletion_propagation_summaries_decoupling_and_backup_restore(
        self,
    ) -> None:
        """链路 B（删除传播 + summaries 解耦 + backup() 恢复零复活）：
        覆盖 6 类记忆资产（deep_memories / memory_candidates / owner_memories / prospective_notes /
        self_timeline / knowledge/auto_learned）的 4 步级联撤回与墓碑过滤；验证 /总结（summaries）彻底不受影响，
        /清空上下文 同步清理旧 summaries 后可自由重跑 /总结；经 sqlite3.Connection.backup() 备份至新库并重启
        MemoryStore 后全部被删/被撤回记忆保持零召回且无法经 upsert/add 复活。
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                brain = self._build_brain(tmp_root)
                qq_adapter = _CaptureAdapter("qq", is_public=False)
                brain.register_adapter(qq_adapter)

                dm_sid = "qq:dm:10001"
                grp_sid = "qq:group:100001"
                other_grp_sid = "qq:group:200002"
                owner_uid = "qq:user:10001"
                t0 = int(datetime(2026, 12, 28, 12, 0).timestamp())

                deep_primary_text = "主公偏爱深夜听合成器浪潮音乐"
                deep_dependent_text = "主公深夜听合成器浪潮时会配无糖气泡水"
                owner_mem_text = "主人最喜欢喝热桂花乌龙茶"
                rejected_cand_text = "我最喜欢收藏古董机械怀表"
                timeline_text = "公开打捞飞船评测视频记录"
                auto_note_text = "星际打捞秘密笔记专属内容"
                summary_identical_text = deep_primary_text
                other_summary_text = "乙群保留摘要不受甲群清空影响"

                # 1. 预置 6 类记忆资产 + 两个会话的 /总结（summaries）
                # 1a. deep_memories 主记忆 + 依赖深层记忆 + 关联候选（含 meta）+ 关联小纸条
                c_primary = brain.memory.living.upsert_memory_candidate(
                    dm_sid,
                    deep_primary_text,
                    subject_user_id=owner_uid,
                    confidence=0.85,
                    now_ts=t0,
                )
                assert c_primary is not None
                deep_primary_id = brain.memory.living.promote_candidate_to_deep_memory(
                    c_primary, now_ts=t0 + 1
                )
                assert deep_primary_id is not None

                c_dep = brain.memory.living.upsert_memory_candidate(
                    dm_sid,
                    deep_dependent_text,
                    subject_user_id=owner_uid,
                    confidence=0.85,
                    source_memory_ids=[deep_primary_id],
                    now_ts=t0 + 2,
                )
                assert c_dep is not None
                deep_dep_id = brain.memory.living.promote_candidate_to_deep_memory(
                    c_dep, now_ts=t0 + 3
                )
                assert deep_dep_id is not None

                c_linked_pending = brain.memory.living.upsert_memory_candidate(
                    dm_sid,
                    "衍生候选依赖主深层记忆",
                    subject_user_id=owner_uid,
                    confidence=0.72,
                    source_memory_ids=[deep_primary_id],
                    now_ts=t0 + 4,
                )
                assert c_linked_pending is not None
                brain.memory.living.save_candidate_meta(
                    c_linked_pending,
                    make_candidate_meta(CandidateSourceKind.INFERRED),
                    now_ts=t0 + 4,
                )
                note_linked_deep = brain.memory.living.add_prospective_note(
                    dm_sid,
                    deep_primary_text,
                    target_user_id=owner_uid,
                    topic_hint="合成器音乐",
                    now_ts=t0 + 5,
                )
                assert note_linked_deep is not None

                # 1b. owner_memories + 同内容 deep_memory / 候选 / 小纸条
                brain.memory.upsert_owner_memory(
                    owner_id=owner_uid,
                    category="偏好",
                    content=owner_mem_text,
                    share_in_group=True,
                )
                c_owner_deep = brain.memory.living.upsert_memory_candidate(
                    dm_sid,
                    owner_mem_text,
                    subject_user_id=owner_uid,
                    confidence=0.85,
                    now_ts=t0 + 6,
                )
                assert c_owner_deep is not None
                owner_linked_deep_id = brain.memory.living.promote_candidate_to_deep_memory(
                    c_owner_deep, now_ts=t0 + 7
                )
                assert owner_linked_deep_id is not None
                c_owner_pending = brain.memory.living.upsert_memory_candidate(
                    grp_sid,
                    owner_mem_text,
                    subject_user_id=owner_uid,
                    confidence=0.80,
                    now_ts=t0 + 8,
                )
                assert c_owner_pending is not None
                brain.memory.living.save_candidate_meta(
                    c_owner_pending,
                    make_candidate_meta(CandidateSourceKind.USER_EXPLICIT),
                    now_ts=t0 + 8,
                )
                note_linked_owner = brain.memory.living.add_prospective_note(
                    dm_sid,
                    owner_mem_text,
                    target_user_id=owner_uid,
                    topic_hint="桂花乌龙茶",
                    now_ts=t0 + 9,
                )
                assert note_linked_owner is not None

                # 1c. 待审候选（将经主人私聊 /记忆 拒绝 落墓碑）
                c_to_reject = brain.memory.living.upsert_memory_candidate(
                    dm_sid,
                    rejected_cand_text,
                    subject_user_id=owner_uid,
                    confidence=0.84,
                    now_ts=t0 + 10,
                )
                assert c_to_reject is not None
                brain.memory.living.save_candidate_meta(
                    c_to_reject,
                    make_candidate_meta(CandidateSourceKind.USER_EXPLICIT),
                    now_ts=t0 + 10,
                )
                self.assertEqual(
                    brain.memory.living.mark_candidate_needs_approval(c_to_reject, now_ts=t0 + 11),
                    "moved",
                )

                # 1d. self_timeline 事件
                tl_event_id = brain.memory.timeline.add_event(
                    event_type="watched_video",
                    first_person_summary=timeline_text,
                    sanitized_source_platform="qq",
                    timestamp=t0 + 12,
                )

                # 1e. knowledge/auto_learned 笔记（保留磁盘文件，仅 SQLite 墓碑屏蔽）
                km = brain.knowledge_maintainer
                note_keep = km.commit(
                    km.validate(
                        {
                            "reason_tag": "useful_reference",
                            "action": "create",
                            "category": "references",
                            "title": "星际打捞保留笔记",
                            "content": "星际打捞常规保留参考",
                            "replace_target": None,
                        },
                        source_trust="high",
                        source_ref=grp_sid,
                    ),
                    now_ts=t0 + 13,
                )
                note_block = km.commit(
                    km.validate(
                        {
                            "reason_tag": "useful_reference",
                            "action": "create",
                            "category": "references",
                            "title": "星际打捞秘密笔记",
                            "content": auto_note_text,
                            "replace_target": None,
                        },
                        source_trust="high",
                        source_ref=grp_sid,
                    ),
                    now_ts=t0 + 14,
                )
                assert note_keep is not None and note_block is not None

                # 1f. 外挂 /总结（summaries）+ 会话消息
                brain.memory.save_message(
                    session_id=grp_sid,
                    user_id=owner_uid,
                    nickname="主公",
                    role="user",
                    content="测试群消息待清空",
                    message_id="loop-b-grp-1",
                )
                with patch("time.time", return_value=float(t0 + 15)):
                    brain.memory.save_summary(grp_sid, t0, t0 + 15, summary_identical_text)
                    brain.memory.save_summary(other_grp_sid, t0, t0 + 15, other_summary_text)

                async def _run_scenario() -> None:
                    assert brain is not None
                    try:
                        # 2. 执行 6 类资产撤回 / 删除 / 拒绝 / 墓碑屏蔽
                        self.assertTrue(
                            brain.memory.living.revoke_deep_memory(
                                deep_primary_id,
                                reason="owner_revoke",
                                deleted_by=owner_uid,
                                now_ts=t0 + 20,
                            )
                        )
                        self.assertEqual(
                            brain.memory.delete_owner_memory(
                                [owner_uid], "桂花乌龙茶", now_ts=t0 + 21
                            ),
                            1,
                        )
                        self.assertTrue(
                            brain.memory.revoke_timeline_event(tl_event_id, now_ts=t0 + 22)
                        )
                        brain.memory.living.revoke_knowledge_note(
                            note_block.id,
                            note_block.content,
                            now_ts=t0 + 23,
                        )
                        self.assertTrue(note_block.file_path.is_file())

                        with patch("time.time", return_value=float(t0 + 24)):
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="qq",
                                    session_id=dm_sid,
                                    target_id="10001",
                                    user_id=owner_uid,
                                    self_id="qq:user:99999",
                                    message_id="loop-b-cmd-reject",
                                    nickname="主公",
                                    text=f"/记忆 拒绝 {c_to_reject}",
                                    display_content=f"/记忆 拒绝 {c_to_reject}",
                                    is_private=True,
                                    created_at=t0 + 24,
                                ),
                                qq_adapter,
                            )
                        self.assertIn("已拒绝", qq_adapter.sent_texts[-1][1])

                        # 验证 4 步级联结果与元数据清理
                        self.assertEqual(
                            brain.memory.living.get_active_deep_memories(dm_sid, now_ts=t0 + 30),
                            [],
                        )
                        self.assertEqual(
                            brain.memory.living.get_active_prospective_notes(
                                dm_sid, now_ts=t0 + 30
                            ),
                            [],
                        )
                        self.assertEqual(
                            brain.memory.living.get_candidate_meta_map(
                                [c_linked_pending, c_owner_pending, c_to_reject]
                            ),
                            {},
                        )
                        for cid in (c_linked_pending, c_owner_pending, c_to_reject):
                            cand = brain.memory.living.get_candidate(cid)
                            assert cand is not None
                            self.assertEqual(cand.status, "rejected")

                        # 3. 验证全入口零召回，同时 /总结（summaries）彻底不受影响且无 summaries 墓碑
                        tomb_summaries = brain.memory.db.conn.execute(
                            "SELECT COUNT(*) FROM memory_tombstones WHERE target_table = 'summaries'"
                        ).fetchone()
                        assert tomb_summaries is not None
                        self.assertEqual(int(tomb_summaries[0]), 0)

                        summaries_before_clear = brain.memory.get_recent_group_summaries_since(
                            t0 - 10, limit=10
                        )
                        self.assertIn(summary_identical_text, summaries_before_clear)
                        self.assertIn(other_summary_text, summaries_before_clear)

                        self_ctx = brain._trigger_policy.build_self_knowledge_context(
                            include_diary=True
                        )
                        self.assertNotIn(timeline_text, self_ctx)
                        self.assertNotIn(auto_note_text, self_ctx)
                        self.assertIn("星际打捞保留笔记", self_ctx)

                        # 4. 管理员执行 /清空上下文：同步清旧 summaries，且可立即重跑 /总结 写同文本
                        with patch("time.time", return_value=float(t0 + 40)):
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="qq",
                                    session_id=grp_sid,
                                    target_id="100001",
                                    user_id=owner_uid,
                                    self_id="qq:user:99999",
                                    message_id="loop-b-cmd-clear",
                                    nickname="主公",
                                    text="暮暮 /清空上下文",
                                    display_content="暮暮 /清空上下文",
                                    is_private=False,
                                    created_at=t0 + 40,
                                ),
                                qq_adapter,
                            )
                        summaries_after_clear = brain.memory.get_recent_group_summaries_since(
                            t0 - 10, limit=10
                        )
                        self.assertNotIn(summary_identical_text, summaries_after_clear)
                        self.assertIn(other_summary_text, summaries_after_clear)

                        with patch("time.time", return_value=float(t0 + 50)):
                            resum_id = brain.memory.save_summary(
                                grp_sid, t0 + 41, t0 + 50, summary_identical_text
                            )
                        self.assertGreater(resum_id, 0)
                        summaries_after_rerun = brain.memory.get_recent_group_summaries_since(
                            t0 - 10, limit=10
                        )
                        self.assertIn(summary_identical_text, summaries_after_rerun)

                        # 5. sqlite3.Connection.backup() 备份至新库并重启新 MemoryStore：
                        #    6 类记忆资产全部 0 召回且无法经 upsert/add 复活
                        backup_db = tmp_root / "restored_loop_b.db"
                        dst_conn = sqlite3.connect(str(backup_db))
                        try:
                            brain.memory.db.conn.backup(dst_conn)
                        finally:
                            dst_conn.close()

                        restored = MemoryStore(backup_db)
                        try:
                            self.assertEqual(
                                restored.living.get_active_deep_memories(dm_sid, now_ts=t0 + 60),
                                [],
                            )
                            self.assertEqual(
                                restored.living.get_active_prospective_notes(
                                    dm_sid, now_ts=t0 + 60
                                ),
                                [],
                            )
                            self.assertEqual(
                                restored.get_owner_memories([owner_uid], for_group=False),
                                [],
                            )
                            self.assertNotIn(
                                timeline_text,
                                [
                                    ev.first_person_summary
                                    for ev in restored.timeline.get_recent_events(limit=20)
                                ],
                            )

                            # PrivacyMembrane 在恢复库上同样 0 回流
                            membrane = PrivacyMembrane(restored)
                            dm_scope = SessionScope(
                                platform="qq",
                                session_id=dm_sid,
                                target_id="10001",
                                is_private=True,
                                is_public_channel=False,
                            )
                            dm_caps = AdapterCapabilities(is_public_channel=False)
                            dm_profile = derive_channel_profile(dm_caps, dm_scope)
                            ctx_mem = membrane.assemble(
                                scope=dm_scope,
                                capabilities=dm_caps,
                                channel_profile=dm_profile,
                                profile_user_ids=[owner_uid],
                                owner_user_ids=[owner_uid],
                                dm_peer_user_id=owner_uid,
                                timeline_limit=20,
                                now_ts=t0 + 60,
                            )
                            self.assertEqual(ctx_mem.deep_memories, ())
                            self.assertEqual(ctx_mem.prospective_notes, ())
                            self.assertEqual(ctx_mem.owner_memory_context, "")
                            self.assertNotIn(
                                timeline_text,
                                [ev.first_person_summary for ev in ctx_mem.timeline_events],
                            )

                            # MemoryRecallAction 在恢复库上对 owner / self / knowledge 均 0 召回
                            recall_action = MemoryRecallAction(
                                memory=restored,
                                knowledge_maintainer=km,
                                owner_user_ids=[owner_uid],
                            )
                            grp_act_ctx = ActionContext(
                                session_id=grp_sid,
                                target_id="100001",
                                user_id=owner_uid,
                                self_id="qq:user:99999",
                                text="",
                                is_private=False,
                                platform="qq",
                            )
                            owner_res = await recall_action.execute_ai_tool(
                                SEARCH_MEMORY_TOOL_NAME,
                                {"query": "桂花乌龙茶", "scope": "owner"},
                                grp_act_ctx,
                            )
                            self.assertNotIn(owner_mem_text, owner_res.get("result", ""))
                            self_res = await recall_action.execute_ai_tool(
                                SEARCH_MEMORY_TOOL_NAME,
                                {"query": "打捞", "scope": "self"},
                                grp_act_ctx,
                            )
                            self.assertNotIn(timeline_text, self_res.get("result", ""))
                            self.assertNotIn(auto_note_text, self_res.get("result", ""))
                            self.assertIn("星际打捞保留笔记", self_res.get("result", ""))
                            kn_res = await recall_action.execute_ai_tool(
                                SEARCH_KNOWLEDGE_TOOL_NAME,
                                {"query": "打捞"},
                                grp_act_ctx,
                            )
                            self.assertNotIn(auto_note_text, kn_res.get("result", ""))
                            self.assertIn("星际打捞保留笔记", kn_res.get("result", ""))

                            # 恢复库上重新写入已删/已拒绝内容均被墓碑阻断（永不复活）
                            for blocked_text in (
                                deep_primary_text,
                                deep_dependent_text,
                                owner_mem_text,
                                rejected_cand_text,
                                timeline_text,
                                auto_note_text,
                            ):
                                self.assertIsNone(
                                    restored.living.upsert_memory_candidate(
                                        dm_sid,
                                        blocked_text,
                                        subject_user_id=owner_uid,
                                        confidence=0.95,
                                        now_ts=t0 + 70,
                                    ),
                                    f"恢复库候选不应复活: {blocked_text}",
                                )
                                self.assertIsNone(
                                    restored.living.add_prospective_note(
                                        dm_sid,
                                        blocked_text,
                                        target_user_id=owner_uid,
                                        now_ts=t0 + 70,
                                    ),
                                    f"恢复库小纸条不应复活: {blocked_text}",
                                )
                        finally:
                            restored.close()
                    finally:
                        await brain.shutdown()

                asyncio.run(_run_scenario())
            finally:
                close_brain_databases(brain)
                clear_readonly_tree(tmp_root)

    def test_e2e_loop_c_public_physical_isolation_and_reflection_failure_zero_dirty_write(
        self,
    ) -> None:
        """链路 C（公域物理隔离 + 反思失败零脏写）：
        在 conn.set_trace_callback 下串联公域入站、斜杠审批指令（/记忆 待审）、工具召回、ReplyPipeline flush，
        断言对 summaries/deep_memories/owner_memories/prospective_notes/user_profiles/user_relations/relation_state
        全部 0 查询/0 写入且 deep_memories.recall_count 0 变化；校验休眠巩固绝不把公域候选晋升或污染私域计数；
        并验证夜间反思 LLM 抛错与非法 JSON 时零候选/零小纸条/零日记脏写。
        """
        forbidden_public_tables = (
            "summaries",
            "deep_memories",
            "owner_memories",
            "prospective_notes",
            "user_profiles",
            "user_relations",
            "relation_state",
        )
        forbidden_pattern = re.compile(
            r"\b(?:" + "|".join(forbidden_public_tables) + r")\b",
            re.IGNORECASE,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            brain: BotBrain | None = None
            try:
                brain = self._build_brain(tmp_root)
                bili_adapter = _CaptureAdapter("bilibili", is_public=True)
                brain.register_adapter(bili_adapter)

                captured_prompts: list[dict[str, Any]] = []

                async def _fake_chat_reply(**kwargs: Any) -> ChatReplyResult:
                    captured_prompts.append(kwargs)
                    return ChatReplyResult(
                        text="公开视频确实不错喵",
                        thinking_level="low",
                        latency_sec=0.01,
                    )

                setattr(brain.llm, "chat_reply_with_tools", _fake_chat_reply)  # noqa: B010

                t0 = int(datetime(2026, 12, 28, 15, 0).timestamp())
                dm_sid = "qq:dm:10001"
                grp_sid = "qq:group:100001"
                owner_uid = "qq:user:10001"
                bili_thread_sid = "bilibili:thread:t_loop_c_pub_01"

                # 预置全部 7 张私域/总结表数据 + 公开时间线 + auto_learned 笔记
                brain.memory.save_summary(grp_sid, t0 - 3600, t0 - 60, "私域总结哨兵_LOOP_C")
                seed_cid = brain.memory.living.upsert_memory_candidate(
                    dm_sid,
                    "私域深层记忆哨兵_LOOP_C",
                    subject_user_id=owner_uid,
                    confidence=0.85,
                    now_ts=t0 - DAY_SEC,
                )
                assert seed_cid is not None
                seed_deep_id = brain.memory.living.promote_candidate_to_deep_memory(
                    seed_cid, now_ts=t0 - 120
                )
                assert seed_deep_id is not None
                brain.memory.upsert_owner_memory(
                    owner_id=owner_uid,
                    category="秘密",
                    content="主人私密哨兵_LOOP_C",
                    share_in_group=False,
                )
                brain.memory.living.add_prospective_note(
                    dm_sid,
                    "明天记得给主公买咖啡豆_LOOP_C",
                    target_user_id=owner_uid,
                    topic_hint="咖啡豆",
                    now_ts=t0 - 60,
                )
                brain.memory.upsert_user_profile(
                    grp_sid, "qq:user:20001", "卡丘", memo="群友档案哨兵_LOOP_C"
                )
                brain.memory.upsert_relation(
                    grp_sid, "qq:user:20001", owner_uid, "群友关系哨兵_LOOP_C"
                )
                brain.memory.living.record_relation_interaction(dm_sid, owner_uid, now_ts=t0 - 60)
                brain.memory.timeline.add_event(
                    event_type="bili_comment",
                    first_person_summary="公开视频看到的手工木作教程真棒",
                    sanitized_source_platform="public",
                    timestamp=t0 - 50,
                )
                brain.memory.timeline.add_event(
                    event_type="chat_highlight",
                    first_person_summary="私域群聊八卦哨兵_LOOP_C",
                    sanitized_source_platform="qq",
                    timestamp=t0 - 40,
                )
                brain.knowledge_maintainer.commit(
                    brain.knowledge_maintainer.validate(
                        {
                            "reason_tag": "useful_reference",
                            "action": "create",
                            "category": "general",
                            "title": "私域笔记哨兵",
                            "content": "私域自我笔记哨兵_LOOP_C",
                            "replace_target": None,
                        },
                        source_trust="high",
                        source_ref=grp_sid,
                    ),
                    now_ts=t0 - 30,
                )

                recall_action = MemoryRecallAction(
                    memory=brain.memory,
                    knowledge_maintainer=brain.knowledge_maintainer,
                    owner_user_ids=[owner_uid],
                )
                pub_act_ctx = ActionContext(
                    session_id=bili_thread_sid,
                    target_id="t_loop_c_pub_01",
                    user_id="bilibili:user:88801",
                    self_id="bilibili:user:99999",
                    text="",
                    is_private=False,
                    is_public_channel=True,
                    platform="bilibili",
                )

                traced_sql: list[str] = []

                async def _run_scenario() -> None:
                    assert brain is not None
                    try:
                        # 1. 公域全链路（入站 + 斜杠 /记忆 待审 + 全部召回工具 + ReplyPipeline flush）SQL trace
                        brain.memory.db.conn.set_trace_callback(traced_sql.append)
                        try:
                            # 1a. 公域斜杠审批指令必须被短路忽略（0 回复、0 私域 SQL）
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="bilibili",
                                    session_id=bili_thread_sid,
                                    target_id="t_loop_c_pub_01",
                                    user_id=owner_uid,
                                    self_id="bilibili:user:99999",
                                    message_id="loop-c-pub-cmd",
                                    nickname="主公",
                                    text="/记忆 待审",
                                    display_content="/记忆 待审",
                                    is_private=False,
                                    is_at_bot=True,
                                    created_at=t0 + 10,
                                ),
                                bili_adapter,
                            )
                            await asyncio.sleep(0.05)

                            # 1b. 公域工具召回全部 fail-closed 零查询
                            for tool_name, tool_args in (
                                (RECALL_MEMBER_TOOL_NAME, {"nickname": "卡丘"}),
                                (SEARCH_MEMORY_TOOL_NAME, {"query": "哨兵", "scope": "group"}),
                                (SEARCH_MEMORY_TOOL_NAME, {"query": "哨兵", "scope": "owner"}),
                                (SEARCH_MEMORY_TOOL_NAME, {"query": "哨兵", "scope": "self"}),
                                (SEARCH_KNOWLEDGE_TOOL_NAME, {"query": "哨兵"}),
                            ):
                                tool_res = await recall_action.execute_ai_tool(
                                    tool_name, tool_args, pub_act_ctx
                                )
                                self.assertFalse(tool_res["ok"])

                            # 1c. 公域入站 + 真实 ReplyPipeline flush
                            await brain.handle_incoming(
                                IncomingMessage(
                                    platform="bilibili",
                                    session_id=bili_thread_sid,
                                    target_id="t_loop_c_pub_01",
                                    user_id="bilibili:user:88801",
                                    self_id="bilibili:user:99999",
                                    message_id="loop-c-pub-msg",
                                    nickname="B站观众",
                                    text="暮暮 你最近学了什么？我最喜欢手工木作，明天打算买刨子",
                                    display_content="暮暮 你最近学了什么？我最喜欢手工木作，明天打算买刨子",
                                    is_private=False,
                                    is_at_bot=True,
                                    created_at=t0 + 20,
                                ),
                                bili_adapter,
                            )
                            await asyncio.sleep(0.05)
                        finally:
                            brain.memory.db.conn.set_trace_callback(None)

                        self.assertTrue(traced_sql)
                        forbidden_hits = [
                            sql for sql in traced_sql if forbidden_pattern.search(sql)
                        ]
                        self.assertEqual(
                            forbidden_hits,
                            [],
                            f"公域全链路严禁查询/写入任何私域表或 summaries，命中 SQL: {forbidden_hits}",
                        )
                        self.assertGreaterEqual(len(captured_prompts), 1)
                        pub_blob = repr(captured_prompts[-1])
                        self.assertIn("手工木作教程真棒", pub_blob)
                        for sentinel in (
                            "私域总结哨兵_LOOP_C",
                            "私域深层记忆哨兵_LOOP_C",
                            "主人私密哨兵_LOOP_C",
                            "咖啡豆_LOOP_C",
                            "群友档案哨兵_LOOP_C",
                            "群友关系哨兵_LOOP_C",
                            "私域群聊八卦哨兵_LOOP_C",
                            "私域自我笔记哨兵_LOOP_C",
                        ):
                            self.assertNotIn(sentinel, pub_blob)

                        # 2. 休眠巩固校验：公域零候选/零深层记忆，私域 deep_memory recall_count 仍为 0
                        cons_report = run_sleep_consolidation_batch(
                            brain.memory.living,
                            now_ts=int(datetime(2026, 12, 29, 3, 30).timestamp()),
                            batch_size=20,
                        )
                        self.assertEqual(cons_report.promoted_ids, ())
                        deep_row = brain.memory.db.conn.execute(
                            "SELECT recall_count FROM deep_memories WHERE id = ?",
                            (seed_deep_id,),
                        ).fetchone()
                        assert deep_row is not None
                        self.assertEqual(int(deep_row[0]), 0)
                        pub_living_cnt = brain.memory.db.conn.execute(
                            "SELECT COUNT(*) FROM memory_candidates WHERE session_id LIKE 'bilibili:%'"
                        ).fetchone()
                        assert pub_living_cnt is not None
                        self.assertEqual(int(pub_living_cnt[0]), 0)

                        # 3. 夜间反思 LLM 抛错与非法 JSON：零候选/零小纸条/零日记脏写
                        def _living_counts() -> tuple[int, int, int]:
                            c_cnt = brain.memory.db.conn.execute(
                                "SELECT COUNT(*) FROM memory_candidates"
                            ).fetchone()
                            n_cnt = brain.memory.db.conn.execute(
                                "SELECT COUNT(*) FROM prospective_notes"
                            ).fetchone()
                            d_cnt = brain.memory.db.conn.execute(
                                "SELECT COUNT(*) FROM self_timeline WHERE event_type = 'daily_diary'"
                            ).fetchone()
                            assert c_cnt and n_cnt and d_cnt
                            return (int(c_cnt[0]), int(n_cnt[0]), int(d_cnt[0]))

                        before_counts = _living_counts()
                        reflect_ts = int(datetime(2026, 12, 29, 3, 35).timestamp())

                        async def _failing_llm(prompt: str, schema: dict[str, Any]) -> Any:
                            del prompt, schema
                            raise RuntimeError("synthetic reflection llm failure")

                        svc_fail = ReflectionService(
                            state_engine=brain.state_engine,
                            timeline=brain.memory.timeline,
                            interests=brain.memory.interests,
                            preset=brain.sealed_snapshot.preset,
                            reflection_prompt_path=REFLECTION_PROMPT_PATH,
                            drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                            llm_caller=_failing_llm,
                            error_cooldown_seconds=0,
                            living_repo=brain.memory.living,
                            owner_dm_session_id=dm_sid,
                            owner_user_id=owner_uid,
                        )
                        res_fail = await svc_fail.run_daily_reflection(
                            now_ts=reflect_ts,
                            today_summaries=["白天讨论了木作教程"],
                            force=True,
                        )
                        self.assertIsNone(res_fail)
                        self.assertEqual(_living_counts(), before_counts)

                        for bad_payload in (
                            "not-a-json-object",
                            {"tomorrow_mood_shift": "invalid", "diary": "bad"},
                            {"tomorrow_mood_shift": 0, "diary": "", "tomorrow_hook": "明天买猫粮"},
                            {"tomorrow_mood_shift": 99, "diary": "out of range"},
                        ):

                            async def _malformed_llm(
                                prompt: str,
                                schema: dict[str, Any],
                                *,
                                payload: Any = bad_payload,
                            ) -> Any:
                                del prompt, schema
                                return payload

                            svc_bad = ReflectionService(
                                state_engine=brain.state_engine,
                                timeline=brain.memory.timeline,
                                interests=brain.memory.interests,
                                preset=brain.sealed_snapshot.preset,
                                reflection_prompt_path=REFLECTION_PROMPT_PATH,
                                drift_prompt_path=DRIFT_CHECK_PROMPT_PATH,
                                llm_caller=_malformed_llm,
                                error_cooldown_seconds=0,
                                living_repo=brain.memory.living,
                                owner_dm_session_id=dm_sid,
                                owner_user_id=owner_uid,
                            )
                            res_bad = await svc_bad.run_daily_reflection(
                                now_ts=reflect_ts + 10,
                                today_summaries=["白天讨论了木作教程"],
                                force=True,
                            )
                            self.assertIsNone(res_bad)
                            self.assertEqual(_living_counts(), before_counts)
                    finally:
                        await brain.shutdown()

                asyncio.run(_run_scenario())
            finally:
                close_brain_databases(brain)
                clear_readonly_tree(tmp_root)


if __name__ == "__main__":
    unittest.main()
