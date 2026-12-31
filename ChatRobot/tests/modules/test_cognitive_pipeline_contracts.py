"""四段认知管线不可变 DTO、深层只读视图、纯函数 ExpressionPlanner 与双道公域门禁单测。"""

from __future__ import annotations

import ast
import asyncio
import unittest
from dataclasses import FrozenInstanceError, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

import tests  # noqa: F401
from core.cognition import (
    PUBLIC_CHANNEL_GUIDANCE_HINT,
    CognitionSnapshot,
    CognitionStage,
    EvidenceSource,
    ExecutionStage,
    ExpressionPlan,
    ExpressionPlanner,
    ExpressionStage,
    FrozenGlobalStateSnapshot,
    FrozenStoredMessage,
    FrozenTimelineEvent,
    FrozenUserProfile,
    FrozenUserRelation,
    MemorySnapshot,
    PerceptionFrame,
    PerceptionStage,
    PublicChannelExpressionViolationError,
    compose_dynamic_tail_cue,
    derive_somatic_cue,
    guard_expression_plan_for_execution,
)
from core.media import PreparedImage
from core.memory.living_memory_store import DeepMemory, ProspectiveNote, RelationState
from core.memory.models import StoredMessage, TimelineEvent, UserProfile, UserRelation
from core.memory.privacy_membrane import ScopedMemoryContext
from core.persona.cue_renderer import StateSlots, ToneCueResult
from core.persona.state import GlobalStateSnapshot
from core.persona.state_math import PhysicalSignal
from core.protocol import (
    AdapterCapabilities,
    ChannelProfile,
    MemoryReadScope,
    SessionScope,
    derive_channel_profile,
)

COGNITION_DIR = Path(__file__).resolve().parents[2] / "src" / "core" / "cognition"


def _make_scope_and_profile(
    *,
    is_private: bool = False,
    is_public_channel: bool = False,
) -> tuple[SessionScope, ChannelProfile]:
    if is_public_channel:
        scope = SessionScope(
            platform="bilibili",
            session_id="bilibili:thread:90001",
            target_id="90001",
            is_private=False,
            is_public_channel=True,
        )
        caps = AdapterCapabilities(is_public_channel=True)
    elif is_private:
        scope = SessionScope(
            platform="qq",
            session_id="qq:dm:20001",
            target_id="20001",
            is_private=True,
            is_public_channel=False,
        )
        caps = AdapterCapabilities(supports_proactive=True, is_public_channel=False)
    else:
        scope = SessionScope(
            platform="qq",
            session_id="qq:group:10001",
            target_id="10001",
            is_private=False,
            is_public_channel=False,
        )
        caps = AdapterCapabilities(supports_proactive=True, is_public_channel=False)
    return scope, derive_channel_profile(caps, scope)


def _make_sample_scoped_memory(
    *,
    read_scope: MemoryReadScope = MemoryReadScope.FULL_PRIVATE,
) -> tuple[ScopedMemoryContext, UserProfile, UserRelation, TimelineEvent]:
    profile = UserProfile(
        session_id="qq:dm:20001",
        user_id="qq:user:20001",
        nickname="测试用户",
        memo="喜欢星际公民",
        updated_at=1700000000,
        traits="细心",
    )
    relation = UserRelation(
        session_id="qq:group:10001",
        user_a="qq:user:20001",
        user_b="qq:user:20002",
        nick_a="甲",
        nick_b="乙",
        relation="常一起联机",
        updated_at=1700000001,
    )
    timeline_event = TimelineEvent(
        id=1,
        timestamp=1700000010,
        sanitized_source_platform="qq",
        event_type="chat",
        first_person_summary="刚聊了飞船涂装",
        source_ref_id="ref-1",
        mood_tag="轻快",
        shared_at=0,
        created_at=1700000010,
    )
    deep_mem = DeepMemory(
        id=10,
        session_id="qq:dm:20001",
        subject_user_id="qq:user:20001",
        category="preference",
        content="偏好夜间听轻音乐",
        source_candidate_id=1,
        source_memory_ids=(101, 102),
        affect_intensity=0.6,
        recall_count=2,
        retention_weight=1.0,
        last_confirmed_at=1700000000,
        status="active",
        expires_at=None,
        created_at=1700000000,
        updated_at=1700000000,
    )
    note = ProspectiveNote(
        id=20,
        session_id="qq:dm:20001",
        target_user_id="qq:user:20001",
        topic_hint="周末计划",
        content="问问测试是否顺利",
        source_message_id=501,
        status="active",
        expires_at=1700500000,
        created_at=1700000000,
        updated_at=1700000000,
    )
    rel_state = RelationState(
        session_id="qq:dm:20001",
        user_id="qq:user:20001",
        familiarity=0.8,
        affinity=0.75,
        recent_friction=0.0,
        interaction_count=12,
        last_interacted_at=1700000000,
        updated_at=1700000000,
    )
    ctx = ScopedMemoryContext(
        read_scope=read_scope,
        profiles=(profile,),
        relations=(relation,),
        owner_memory_context="【你牢记的主人深层记忆】\n- [喜好] 喜欢热红茶",
        deep_memories=(deep_mem,),
        prospective_notes=(note,),
        relation_states=(rel_state,),
        timeline_events=(timeline_event,),
        allow_lore=True,
        allow_session_memes=True,
    )
    return ctx, profile, relation, timeline_event


def _make_sample_cognition(
    *,
    is_owner_dm: bool = False,
    is_public_channel: bool = False,
    state: GlobalStateSnapshot | FrozenGlobalStateSnapshot | None = None,
    lore_context: str = "",
    skill_guidance: str = "",
    suppress_casual_extras: bool = False,
    is_question_mode: bool = False,
    allow_pass: bool = False,
) -> CognitionSnapshot:
    signal = PhysicalSignal(
        session_id="bilibili:thread:90001" if is_public_channel else "qq:dm:20001",
        user_id="bilibili:user:80001" if is_public_channel else "qq:user:20001",
        text="测试消息",
        now_ts=1700000100,
        is_owner_dm=is_owner_dm,
        is_public_channel=is_public_channel,
        is_direct_call=True,
    )
    tone_result = ToneCueResult(
        level="P7",
        cue_id="P7_v1",
        synthesized_tone_cue="正常状态，顺着语境随口接",
        length_and_energy_tendency="1–2 句自然口语",
        slots=StateSlots(
            impulse="mid",
            drain="none",
            relation="public_readonly"
            if is_public_channel
            else ("owner_dm" if is_owner_dm else "group_normal"),
            reciprocity="normal",
        ),
    )
    raw_state = state if state is not None else GlobalStateSnapshot()
    return CognitionSnapshot(
        burst_signal=signal,
        state_snapshot=FrozenGlobalStateSnapshot.from_state(raw_state),
        tone_cue=tone_result.synthesized_tone_cue,
        tone_cue_result=tone_result,
        lore_context=lore_context,
        skill_guidance=skill_guidance,
        suppress_casual_extras=suppress_casual_extras,
        is_question_mode=is_question_mode,
        allow_pass=allow_pass,
    )


class TestPreparedImageImmutability(unittest.TestCase):
    def test_prepared_image_is_frozen_and_hashable(self) -> None:
        img = PreparedImage(
            data=b"\xff\xd8\xff",
            mime_type="image/jpeg",
            source_url="https://example.test/img.jpg",
            sha256="abc123",
        )
        self.assertIsInstance(hash(img), int)
        with self.assertRaises(FrozenInstanceError):
            cast(Any, img).source_url = "https://example.test/tampered.jpg"
        with self.assertRaises(FrozenInstanceError):
            cast(Any, img).data = b"tampered"


class TestPerceptionFrameContracts(unittest.TestCase):
    def test_perception_frame_deep_immutability_and_flush_burst_fields(self) -> None:
        scope, profile = _make_scope_and_profile(is_private=True)
        scoped_ctx, orig_profile, orig_relation, orig_timeline = _make_sample_scoped_memory()
        orig_urls = ["https://example.test/a.jpg"]
        orig_msg = StoredMessage(
            id=101,
            session_id=scope.session_id,
            message_id="msg-101",
            user_id="qq:user:20001",
            nickname="测试用户",
            role="user",
            content="原始消息",
            image_urls=orig_urls,
            image_caption="一张测试图",
            created_at=1700000050,
        )
        raw_signals: dict[str, Any] = {
            "ocr": {"lines": ["第一行", "第二行"], "tags": {"a", "b"}},
            "raw_buf": bytearray(b"xyz"),
        }
        img = PreparedImage(data=b"img", source_url="https://example.test/a.jpg", sha256="h1")

        frame = PerceptionFrame(
            scope=scope,
            channel_profile=profile,
            burst_sender="测试用户(ID:qq:user:20001)",
            clean_text="你好呀",
            query_text="你好呀\n引用内容",
            quoted_text="引用内容",
            unique_senders=(("qq:user:20001", "测试用户"),),
            reply_target_msg_id="msg-102",
            prepared_images=(img,),
            recent_messages=(FrozenStoredMessage.from_message(orig_msg),),
            attention_context_block="[注意力块]",
            speaker_cards="- 昵称：测试用户",
            memory_snapshot=MemorySnapshot.from_scoped_context(scoped_ctx),
            is_direct=True,
            is_private=True,
            is_owner_dm=True,
            current_sender_is_owner=True,
            is_followup=False,
            primary_user_id="qq:user:20001",
            primary_nickname="测试用户",
            self_id="qq:user:99999",
            burst_count=2,
            at_user_ids=("qq:user:99999",),
            started_at=1234.5,
            attention_load=0.45,
            confidence=0.9,
            evidence_source=EvidenceSource.USER_EXPLICIT.value,
            sensor_signals=raw_signals,
        )

        # 修改上游原始可变对象，验证 PerceptionFrame 完全免疫
        orig_profile.memo = "已被外部篡改"
        orig_relation.relation = "已被外部篡改"
        orig_timeline.first_person_summary = "已被外部篡改"
        orig_msg.content = "已被外部篡改"
        orig_urls.append("https://example.test/injected.jpg")
        raw_signals["ocr"]["lines"].append("注入行")
        raw_signals["ocr"]["tags"].add("c")
        raw_signals["injected"] = True

        self.assertEqual(frame.memory_snapshot.profiles[0].memo, "喜欢星际公民")
        self.assertEqual(frame.memory_snapshot.relations[0].relation, "常一起联机")
        self.assertEqual(
            frame.memory_snapshot.timeline_events[0].first_person_summary,
            "刚聊了飞船涂装",
        )
        self.assertEqual(frame.recent_messages[0].content, "原始消息")
        self.assertEqual(frame.recent_messages[0].image_urls, ("https://example.test/a.jpg",))
        self.assertEqual(frame.sensor_signals["ocr"]["lines"], ("第一行", "第二行"))
        self.assertEqual(frame.sensor_signals["ocr"]["tags"], frozenset({"a", "b"}))
        self.assertEqual(frame.sensor_signals["raw_buf"], b"xyz")
        self.assertNotIn("injected", frame.sensor_signals)

        # 验证内部每层对象均拒绝就地写入
        self.assertIsInstance(frame.sensor_signals, MappingProxyType)
        self.assertIsInstance(frame.sensor_signals["ocr"], MappingProxyType)
        self.assertIsInstance(frame.memory_snapshot.profiles[0], FrozenUserProfile)
        self.assertIsInstance(frame.memory_snapshot.relations[0], FrozenUserRelation)
        self.assertIsInstance(frame.memory_snapshot.timeline_events[0], FrozenTimelineEvent)

        with self.assertRaises(FrozenInstanceError):
            cast(Any, frame).clean_text = "篡改"
        with self.assertRaises(TypeError):
            cast(Any, frame.sensor_signals)["new"] = 1
        with self.assertRaises(TypeError):
            cast(Any, frame.sensor_signals["ocr"])["new"] = 1
        with self.assertRaises(FrozenInstanceError):
            cast(Any, frame.memory_snapshot.profiles[0]).memo = "篡改"
        with self.assertRaises(FrozenInstanceError):
            cast(Any, frame.memory_snapshot.relations[0]).relation = "篡改"
        with self.assertRaises(FrozenInstanceError):
            cast(Any, frame.memory_snapshot.timeline_events[0]).first_person_summary = "篡改"
        with self.assertRaises(FrozenInstanceError):
            cast(Any, frame.memory_snapshot.deep_memories[0]).content = "篡改"
        with self.assertRaises(FrozenInstanceError):
            cast(Any, frame.memory_snapshot.prospective_notes[0]).content = "篡改"
        with self.assertRaises(FrozenInstanceError):
            cast(Any, frame.memory_snapshot.relation_states[0]).affinity = 0.0
        with self.assertRaises(FrozenInstanceError):
            cast(Any, frame.recent_messages[0]).content = "篡改"

    def test_perception_frame_coerces_raw_scoped_memory_and_stored_messages(self) -> None:
        scope, profile = _make_scope_and_profile(is_private=True)
        scoped_ctx, orig_profile, orig_relation, orig_timeline = _make_sample_scoped_memory()
        orig_urls = ["https://example.test/raw.jpg"]
        orig_msg = StoredMessage(
            id=202,
            session_id=scope.session_id,
            message_id="msg-202",
            user_id="qq:user:20001",
            nickname="测试用户",
            role="user",
            content="直接传入可变对象",
            image_urls=orig_urls,
            image_caption="",
            created_at=1700000060,
        )
        frame = PerceptionFrame(
            scope=scope,
            channel_profile=profile,
            burst_sender="测试用户",
            clean_text="hello",
            query_text="hello",
            recent_messages=cast(Any, [orig_msg]),
            memory_snapshot=cast(Any, scoped_ctx),
            is_private=True,
            is_owner_dm=True,
        )
        orig_profile.memo = "改"
        orig_relation.relation = "改"
        orig_timeline.first_person_summary = "改"
        orig_msg.content = "改"
        orig_urls.append("https://example.test/bad.jpg")

        self.assertIsInstance(frame.memory_snapshot, MemorySnapshot)
        self.assertIsInstance(frame.recent_messages[0], FrozenStoredMessage)
        self.assertEqual(frame.memory_snapshot.profiles[0].memo, "喜欢星际公民")
        self.assertEqual(frame.memory_snapshot.relations[0].relation, "常一起联机")
        self.assertEqual(
            frame.memory_snapshot.timeline_events[0].first_person_summary,
            "刚聊了飞船涂装",
        )
        self.assertEqual(frame.recent_messages[0].content, "直接传入可变对象")
        self.assertEqual(frame.recent_messages[0].image_urls, ("https://example.test/raw.jpg",))

    def test_sensor_signals_default_empty_mapping_proxy(self) -> None:
        scope, profile = _make_scope_and_profile()
        frame = PerceptionFrame(
            scope=scope,
            channel_profile=profile,
            burst_sender="s",
            clean_text="hi",
            query_text="hi",
        )
        self.assertIsInstance(frame.sensor_signals, MappingProxyType)
        self.assertEqual(len(frame.sensor_signals), 0)
        with self.assertRaises(TypeError):
            cast(Any, frame.sensor_signals)["x"] = 1

    def test_public_channel_physically_zeroes_memory_snapshot_and_owner_dm(self) -> None:
        pub_scope, pub_profile = _make_scope_and_profile(is_public_channel=True)
        scoped_ctx, _, _, _ = _make_sample_scoped_memory(read_scope=MemoryReadScope.FULL_PRIVATE)

        # 即使直接构造 PUBLIC_READONLY MemorySnapshot 并硬塞私域数据，也必须物理归零
        direct_pub_mem = MemorySnapshot(
            read_scope=MemoryReadScope.PUBLIC_READONLY,
            profiles=tuple(FrozenUserProfile.from_profile(p) for p in scoped_ctx.profiles),
            relations=tuple(FrozenUserRelation.from_relation(r) for r in scoped_ctx.relations),
            owner_memory_context=scoped_ctx.owner_memory_context,
            deep_memories=scoped_ctx.deep_memories,
            prospective_notes=scoped_ctx.prospective_notes,
            relation_states=scoped_ctx.relation_states,
            timeline_events=tuple(
                FrozenTimelineEvent.from_event(ev) for ev in scoped_ctx.timeline_events
            ),
            allow_lore=True,
            allow_session_memes=True,
        )
        self.assertEqual(direct_pub_mem.profiles, ())
        self.assertEqual(direct_pub_mem.relations, ())
        self.assertEqual(direct_pub_mem.owner_memory_context, "")
        self.assertEqual(direct_pub_mem.deep_memories, ())
        self.assertEqual(direct_pub_mem.prospective_notes, ())
        self.assertEqual(direct_pub_mem.relation_states, ())
        self.assertEqual(direct_pub_mem.timeline_events, ())
        self.assertFalse(direct_pub_mem.allow_lore)
        self.assertFalse(direct_pub_mem.allow_session_memes)

        # 即使将 FULL_PRIVATE MemorySnapshot + is_owner_dm=True 传入公域 PerceptionFrame，也强制归零
        private_mem = MemorySnapshot.from_scoped_context(scoped_ctx)
        self.assertEqual(len(private_mem.profiles), 1)
        pub_frame = PerceptionFrame(
            scope=pub_scope,
            channel_profile=pub_profile,
            burst_sender="观众(ID:bilibili:user:80001)",
            clean_text="你好",
            query_text="你好",
            memory_snapshot=private_mem,
            is_private=True,
            is_owner_dm=True,
        )
        self.assertTrue(pub_frame.is_public_channel)
        self.assertFalse(pub_frame.is_private)
        self.assertFalse(pub_frame.is_owner_dm)
        self.assertIs(pub_frame.memory_snapshot.read_scope, MemoryReadScope.PUBLIC_READONLY)
        self.assertEqual(pub_frame.memory_snapshot.profiles, ())
        self.assertEqual(pub_frame.memory_snapshot.relations, ())
        self.assertEqual(pub_frame.memory_snapshot.owner_memory_context, "")
        self.assertEqual(pub_frame.memory_snapshot.deep_memories, ())
        self.assertEqual(pub_frame.memory_snapshot.prospective_notes, ())
        self.assertEqual(pub_frame.memory_snapshot.relation_states, ())
        self.assertEqual(pub_frame.memory_snapshot.timeline_events, ())
        self.assertFalse(pub_frame.memory_snapshot.allow_lore)
        self.assertFalse(pub_frame.memory_snapshot.allow_session_memes)

    def test_confidence_and_attention_load_clamping(self) -> None:
        scope, profile = _make_scope_and_profile()
        for raw, expected in [
            (-1.2, 0.0),
            (0.0, 0.0),
            (0.42, 0.42),
            (1.0, 1.0),
            (3.5, 1.0),
            (float("nan"), 0.0),
            (float("inf"), 1.0),
            (float("-inf"), 0.0),
        ]:
            frame = PerceptionFrame(
                scope=scope,
                channel_profile=profile,
                burst_sender="s",
                clean_text="t",
                query_text="t",
                confidence=raw,
                attention_load=-5.0,
            )
            self.assertEqual(frame.confidence, expected)
            self.assertEqual(frame.attention_load, 0.0)

        with self.assertRaises(TypeError):
            PerceptionFrame(
                scope=scope,
                channel_profile=profile,
                burst_sender="s",
                clean_text="t",
                query_text="t",
                confidence=cast(Any, True),
            )


class TestCognitionSnapshotImmutability(unittest.TestCase):
    def test_cognition_snapshot_freezes_global_state_and_timeline(self) -> None:
        mutable_state = GlobalStateSnapshot(energy=72.0, satiety=40.0, activity_mode="活跃")
        mutable_event = TimelineEvent(
            id=5,
            timestamp=1700000200,
            sanitized_source_platform="public",
            event_type="video",
            first_person_summary="刚看了个引擎演示",
            source_ref_id="bv-1",
            mood_tag="好奇",
        )
        signal = PhysicalSignal(
            session_id="qq:group:10001",
            user_id="qq:user:20001",
            text="hi",
            now_ts=1700000201,
        )
        cognition = CognitionSnapshot(
            burst_signal=signal,
            state_snapshot=cast(Any, mutable_state),
            tone_cue="轻松回一句",
            relevant_timeline=cast(Any, (mutable_event,)),
        )

        # 上游可变对象修改不得影响快照
        mutable_state.energy = 1.0
        mutable_event.first_person_summary = "已被篡改"
        self.assertEqual(cognition.state_snapshot.energy, 72.0)
        self.assertEqual(cognition.relevant_timeline[0].first_person_summary, "刚看了个引擎演示")

        # 快照内各层拒绝写入
        self.assertIsInstance(cognition.state_snapshot, FrozenGlobalStateSnapshot)
        self.assertIsInstance(cognition.relevant_timeline[0], FrozenTimelineEvent)
        with self.assertRaises(FrozenInstanceError):
            cast(Any, cognition.state_snapshot).energy = 0.0
        with self.assertRaises(FrozenInstanceError):
            cast(Any, cognition.relevant_timeline[0]).first_person_summary = "篡改"
        with self.assertRaises(FrozenInstanceError):
            cast(Any, cognition).tone_cue = "篡改"


class TestExpressionPlannerAndDualPublicGate(unittest.TestCase):
    def test_expression_planner_is_stateless_and_pure_ast(self) -> None:
        self.assertEqual(fields(ExpressionPlanner), ())

        forbidden_prefixes = (
            "core.brain",
            "core.llm",
            "core.memory.store",
            "core.memory.database",
            "adapters",
            "integrations",
            "tools",
            "sqlite3",
        )
        for py_file in sorted(COGNITION_DIR.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        for bad in forbidden_prefixes:
                            self.assertFalse(
                                alias.name == bad or alias.name.startswith(f"{bad}."),
                                f"{py_file.name} 不允许导入 {alias.name}",
                            )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    for bad in forbidden_prefixes:
                        self.assertFalse(
                            node.module == bad or node.module.startswith(f"{bad}."),
                            f"{py_file.name} 不允许从 {node.module} 导入",
                        )

    def test_expression_planner_determinism_and_dynamic_tail_byte_order(self) -> None:
        scope, profile = _make_scope_and_profile(is_private=True)
        frame = PerceptionFrame(
            scope=scope,
            channel_profile=profile,
            burst_sender="主人(ID:qq:user:20001)",
            clean_text="晚上好",
            query_text="晚上好",
            is_direct=True,
            is_private=True,
            is_owner_dm=True,
            current_sender_is_owner=True,
        )
        cognition = _make_sample_cognition(
            is_owner_dm=True,
            state=GlobalStateSnapshot(satiety=15.0, energy=80.0),
            lore_context="【小设定】喜欢喝热红茶",
            skill_guidance="保持简短",
        )
        planner = ExpressionPlanner()

        plan_a = planner.plan(
            frame,
            cognition,
            slim_prompt=True,
            rendered_base_tail="[此刻体感] 有点饿",
            anti_repeat_hint="[避免复读]",
            living_memory_tail="[深层记忆]",
            available_stickers=["开心", "害羞"],
            catchphrase_hint="可以顺口带一句喵",
            affect_cue="偏粘人一点",
            inner_thought_hint="顺嘴问下今天累不累",
            emotion_label="warm",
            voice_style="soft",
            avatar_motion="nod",
            timing_hint="gentle",
        )
        plan_b = planner.plan(
            frame,
            cognition,
            slim_prompt=True,
            rendered_base_tail="[此刻体感] 有点饿",
            anti_repeat_hint="[避免复读]",
            living_memory_tail="[深层记忆]",
            available_stickers=["开心", "害羞"],
            catchphrase_hint="可以顺口带一句喵",
            affect_cue="偏粘人一点",
            inner_thought_hint="顺嘴问下今天累不累",
            emotion_label="warm",
            voice_style="soft",
            avatar_motion="nod",
            timing_hint="gentle",
        )

        self.assertEqual(plan_a, plan_b)
        self.assertEqual(plan_a.somatic_cue, "有点饿")
        self.assertEqual(
            plan_a.dynamic_tail_cue,
            "[此刻体感] 有点饿\n[避免复读]\n【小设定】喜欢喝热红茶\n[深层记忆]",
        )
        # affect_cue / inner_thought_hint 绝不擅自拼入 dynamic_tail_cue
        self.assertNotIn("偏粘人一点", plan_a.dynamic_tail_cue)
        self.assertNotIn("顺嘴问下今天累不累", plan_a.dynamic_tail_cue)
        # 主人私聊保留纯数据槽
        self.assertEqual(plan_a.affect_cue, "偏粘人一点")
        self.assertEqual(plan_a.inner_thought_hint, "顺嘴问下今天累不累")
        self.assertEqual(plan_a.available_stickers, ("开心", "害羞"))
        self.assertEqual(plan_a.catchphrase_hint, "可以顺口带一句喵")
        self.assertEqual(plan_a.emotion_label, "warm")
        self.assertEqual(plan_a.voice_style, "soft")
        self.assertEqual(plan_a.avatar_motion, "nod")
        self.assertEqual(plan_a.timing_hint, "gentle")

        # 验证空段跳过
        self.assertEqual(
            compose_dynamic_tail_cue(
                rendered_base_tail="A",
                anti_repeat_hint="",
                lore_context="B",
                living_memory_tail="",
            ),
            "A\nB",
        )
        # 验证体感推导边界
        self.assertEqual(
            derive_somatic_cue(GlobalStateSnapshot(satiety=95.0), slim_prompt=True), "吃撑了"
        )
        self.assertEqual(
            derive_somatic_cue(GlobalStateSnapshot(satiety=60.0, energy=30.0), slim_prompt=True),
            "困意明显",
        )
        self.assertEqual(
            derive_somatic_cue(GlobalStateSnapshot(satiety=15.0), slim_prompt=False), ""
        )

    def test_gate1_strips_private_cues_outside_owner_dm(self) -> None:
        planner = ExpressionPlanner()

        # 1. 群聊（非主人私聊）
        grp_scope, grp_profile = _make_scope_and_profile(is_private=False, is_public_channel=False)
        grp_frame = PerceptionFrame(
            scope=grp_scope,
            channel_profile=grp_profile,
            burst_sender="群友",
            clean_text="嗨",
            query_text="嗨",
            is_direct=True,
            is_private=False,
            is_owner_dm=False,
        )
        grp_plan = planner.plan(
            grp_frame,
            _make_sample_cognition(),
            affect_cue="私密情绪味道",
            inner_thought_hint="私密念头",
        )
        self.assertEqual(grp_plan.affect_cue, "")
        self.assertIsNone(grp_plan.inner_thought_hint)
        self.assertNotIn("私密情绪味道", grp_plan.dynamic_tail_cue)
        self.assertNotIn("私密念头", grp_plan.dynamic_tail_cue)

        # 2. 非主人私聊
        dm_scope, dm_profile = _make_scope_and_profile(is_private=True, is_public_channel=False)
        non_owner_dm_frame = PerceptionFrame(
            scope=dm_scope,
            channel_profile=dm_profile,
            burst_sender="好友",
            clean_text="嗨",
            query_text="嗨",
            is_direct=True,
            is_private=True,
            is_owner_dm=False,
        )
        non_owner_plan = planner.plan(
            non_owner_dm_frame,
            _make_sample_cognition(),
            affect_cue="私密情绪味道",
            inner_thought_hint="私密念头",
        )
        self.assertEqual(non_owner_plan.affect_cue, "")
        self.assertIsNone(non_owner_plan.inner_thought_hint)

        # 3. 公域频道：清空私域槽、lore、living_memory_tail、stickers、catchphrase 并附加公域纯文本指引
        pub_scope, pub_profile = _make_scope_and_profile(is_public_channel=True)
        pub_frame = PerceptionFrame(
            scope=pub_scope,
            channel_profile=pub_profile,
            burst_sender="观众",
            clean_text="这个镜头真帅",
            query_text="这个镜头真帅",
            is_direct=True,
        )
        pub_plan = planner.plan(
            pub_frame,
            _make_sample_cognition(
                is_public_channel=True,
                lore_context="【私域小设定】不应出现",
                skill_guidance="简短回应",
            ),
            rendered_base_tail="公域中性尾部",
            living_memory_tail="【活体记忆】不应出现",
            available_stickers=["开心"],
            catchphrase_hint="口癖不应出现",
            affect_cue="私密情绪味道",
            inner_thought_hint="私密念头",
        )
        self.assertEqual(pub_plan.affect_cue, "")
        self.assertIsNone(pub_plan.inner_thought_hint)
        self.assertEqual(pub_plan.dynamic_tail_cue, "公域中性尾部")
        self.assertEqual(pub_plan.available_stickers, ())
        self.assertEqual(pub_plan.catchphrase_hint, "")
        self.assertEqual(
            pub_plan.effective_skill_guidance,
            f"简短回应\n{PUBLIC_CHANNEL_GUIDANCE_HINT}",
        )

        # 4. 直接构造 ExpressionPlan（默认 fail-closed）也触发 Gate 1
        direct_default = ExpressionPlan(
            dynamic_tail_cue="base",
            affect_cue="偷渡情绪",
            inner_thought_hint="偷渡念头",
        )
        self.assertEqual(direct_default.affect_cue, "")
        self.assertIsNone(direct_default.inner_thought_hint)

    def test_gate2_catches_bypassed_plan_on_public_channel_and_non_owner_dm(self) -> None:
        # 模拟绕过 ExpressionPlanner 直接构造声称 is_owner_dm=True 的 ExpressionPlan
        bypassed_plan = ExpressionPlan(
            dynamic_tail_cue="base",
            available_stickers=("开心",),
            affect_cue="绝密撒娇味道",
            inner_thought_hint="绝密私聊心事",
            is_owner_dm=True,
            is_public_channel=False,
        )
        self.assertEqual(bypassed_plan.affect_cue, "绝密撒娇味道")
        self.assertEqual(bypassed_plan.inner_thought_hint, "绝密私聊心事")

        # 1. 送入公域 Execution：必须剥离并返回结构化脱敏告警
        pub_scope, pub_profile = _make_scope_and_profile(is_public_channel=True)
        pub_result = guard_expression_plan_for_execution(
            bypassed_plan,
            scope=pub_scope,
            channel_profile=pub_profile,
            is_owner_dm=True,  # 即便错误传入 True，公域权威边界也强制否决
        )
        self.assertTrue(pub_result.violated)
        self.assertTrue(pub_result.is_public_channel)
        self.assertEqual(pub_result.reason, "public_channel_private_cue")
        self.assertEqual(
            pub_result.stripped_fields,
            ("affect_cue", "inner_thought_hint", "available_stickers"),
        )
        self.assertEqual(pub_result.plan.affect_cue, "")
        self.assertIsNone(pub_result.plan.inner_thought_hint)
        self.assertEqual(pub_result.plan.available_stickers, ())
        self.assertTrue(pub_result.plan.is_public_channel)
        self.assertFalse(pub_result.plan.is_owner_dm)
        self.assertIn(PUBLIC_CHANNEL_GUIDANCE_HINT, pub_result.plan.effective_skill_guidance)

        warning = pub_result.format_sanitized_warning(session_id=pub_scope.session_id)
        self.assertIn("affect_cue", warning)
        self.assertIn("inner_thought_hint", warning)
        self.assertNotIn("绝密撒娇味道", warning)
        self.assertNotIn("绝密私聊心事", warning)

        # 2. strict_reject=True 抛出脱敏异常且不泄露原文
        with self.assertRaises(PublicChannelExpressionViolationError) as cm:
            guard_expression_plan_for_execution(
                bypassed_plan,
                scope=pub_scope,
                channel_profile=pub_profile,
                strict_reject=True,
            )
        self.assertEqual(cm.exception.reason, "public_channel_private_cue")
        self.assertNotIn("绝密撒娇味道", str(cm.exception))
        self.assertNotIn("绝密私聊心事", str(cm.exception))

        # 3. 送入非主人私聊 / 群聊：同样剥离并记 non_owner_dm_private_cue
        grp_scope, grp_profile = _make_scope_and_profile(is_private=False, is_public_channel=False)
        grp_result = guard_expression_plan_for_execution(
            bypassed_plan,
            scope=grp_scope,
            channel_profile=grp_profile,
            is_owner_dm=False,
        )
        self.assertTrue(grp_result.violated)
        self.assertFalse(grp_result.is_public_channel)
        self.assertEqual(grp_result.reason, "non_owner_dm_private_cue")
        self.assertEqual(grp_result.stripped_fields, ("affect_cue", "inner_thought_hint"))
        self.assertEqual(grp_result.plan.affect_cue, "")
        self.assertIsNone(grp_result.plan.inner_thought_hint)

        # 4. 合法主人私聊：无违规且保留数据槽
        dm_scope, dm_profile = _make_scope_and_profile(is_private=True, is_public_channel=False)
        ok_result = guard_expression_plan_for_execution(
            bypassed_plan,
            scope=dm_scope,
            channel_profile=dm_profile,
            is_owner_dm=True,
        )
        self.assertFalse(ok_result.violated)
        self.assertEqual(ok_result.stripped_fields, ())
        self.assertEqual(ok_result.format_sanitized_warning(), "")
        self.assertEqual(ok_result.plan.affect_cue, "绝密撒娇味道")
        self.assertEqual(ok_result.plan.inner_thought_hint, "绝密私聊心事")


class TestUnidirectionalFourStageProtocols(unittest.TestCase):
    def test_four_stage_protocols_and_unidirectional_flow(self) -> None:
        class _StubPerception:
            async def perceive(self, raw_input: str) -> PerceptionFrame:
                scope, profile = _make_scope_and_profile(is_public_channel=True)
                return PerceptionFrame(
                    scope=scope,
                    channel_profile=profile,
                    burst_sender="观众",
                    clean_text=raw_input,
                    query_text=raw_input,
                    is_direct=True,
                )

        class _StubCognition:
            async def evolve(self, frame: PerceptionFrame) -> CognitionSnapshot:
                return _make_sample_cognition(is_public_channel=frame.is_public_channel)

        class _StubExecution:
            async def execute(
                self,
                frame: PerceptionFrame,
                cognition: CognitionSnapshot,
                plan: ExpressionPlan,
            ) -> str:
                guard = guard_expression_plan_for_execution(
                    plan,
                    scope=frame.scope,
                    channel_profile=frame.channel_profile,
                    is_owner_dm=frame.is_owner_dm,
                )
                return f"{cognition.tone_cue}|{guard.plan.dynamic_tail_cue}"

        p_stage = _StubPerception()
        c_stage = _StubCognition()
        e_stage = ExpressionPlanner()
        x_stage = _StubExecution()

        self.assertIsInstance(p_stage, PerceptionStage)
        self.assertIsInstance(c_stage, CognitionStage)
        self.assertIsInstance(e_stage, ExpressionStage)
        self.assertIsInstance(x_stage, ExecutionStage)

        async def _run() -> str:
            frame = await p_stage.perceive("测试公域输入")
            cognition = await c_stage.evolve(frame)
            plan = e_stage.plan(frame, cognition, rendered_base_tail="中性尾部")
            return await x_stage.execute(frame, cognition, plan)

        output = asyncio.run(_run())
        self.assertEqual(output, "正常状态，顺着语境随口接|中性尾部")


if __name__ == "__main__":
    unittest.main()
