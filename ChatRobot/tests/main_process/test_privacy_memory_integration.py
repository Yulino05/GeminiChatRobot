"""v0.6.4 Phase 4 隐私膜、活体记忆、关系更新与 P1 休眠巩固跨模块真实 SQLite (v8) 串联集成测试。"""

from __future__ import annotations

import asyncio
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from core.brain import BotBrain
from core.brain_dispatch import process_private_ingress_living_memory
from core.config import Settings
from core.identifiers import ExternalMessageId, ExternalMessageIdInput
from core.llm import ChatReplyResult
from core.memory import LATEST_SCHEMA_VERSION, get_schema_version
from core.memory.living_memory_store import CandidateConflictStatus, CandidateSourceKind
from core.protocol import AdapterCapabilities, IncomingMessage, PlatformAdapter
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
                    "core.reply_pipeline.download_and_prepare_images",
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


if __name__ == "__main__":
    unittest.main()
