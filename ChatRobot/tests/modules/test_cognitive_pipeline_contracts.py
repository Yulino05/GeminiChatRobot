"""四段认知管线不可变 DTO、深层只读视图、纯函数 ExpressionPlanner 与双道公域门禁单测。"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import unittest
from array import array as py_array
from collections import deque
from dataclasses import FrozenInstanceError, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

import numpy as np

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
from core.cognition.expression import (
    AFFECT_CUE_PREFIX,
    MAX_DYNAMIC_TAIL_CHARS,
    resolve_adaptive_thinking_level,
)
from core.cognition.perception import freeze_value
from core.media import PreparedImage
from core.memory.living_memory_store import DeepMemory, ProspectiveNote, RelationState
from core.memory.models import StoredMessage, TimelineEvent, UserProfile, UserRelation
from core.memory.privacy_membrane import ScopedMemoryContext
from core.persona.affect_flavors import AffectExpressionBundle
from core.persona.cue_renderer import StateSlots, ToneCueResult
from core.persona.state import GlobalStateSnapshot
from core.persona.state_math import PhysicalSignal
from core.protocol import (
    AdapterCapabilities,
    ChannelProfile,
    InteractionMode,
    MemoryReadScope,
    MemoryWriteScope,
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
        self.assertFalse(img.is_animated)
        self.assertIsInstance(hash(img), int)
        anim_img = PreparedImage(
            data=b"\xff\xd8\xff",
            mime_type="image/jpeg",
            source_url="https://example.test/anim.gif",
            sha256="def456",
            is_animated=True,
        )
        self.assertTrue(anim_img.is_animated)
        self.assertIsInstance(hash(anim_img), int)
        with self.assertRaises(FrozenInstanceError):
            cast(Any, img).source_url = "https://example.test/tampered.jpg"
        with self.assertRaises(FrozenInstanceError):
            cast(Any, img).data = b"tampered"
        with self.assertRaises(FrozenInstanceError):
            cast(Any, img).is_animated = True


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

    def test_sensor_signals_deeply_freezes_ndarray_numeric_sequences_and_ocr_dicts(self) -> None:
        scope, profile = _make_scope_and_profile(is_private=True)
        vec_1d = np.array([0.6, 0.8], dtype=np.float32)
        mat_2d = np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float64)
        scalar_0d = np.array(0.95, dtype=np.float32)
        raw_array = py_array("f", [0.25, 0.75])
        raw_deque = deque(["line1", "line2"])
        ocr_entry: dict[str, Any] = {
            "image_sha256": "deadbeef",
            "char_count": np.int64(42),
            "avg_confidence": np.float32(0.91),
            "text_area_ratio": 0.22,
            "intercepted": np.bool_(True),
            "text_preview": "ValueError: something failed",
            "boxes": np.array([[0.0, 0.1], [0.5, 0.6]], dtype=np.float32),
        }
        raw_signals: dict[str, Any] = {
            "embedding_meta": {
                "available": True,
                "model_version": "bge-small-zh-v1.5-int8",
                "dim": np.int32(512),
            },
            "query_embedding": vec_1d,
            "matrix": mat_2d,
            "scalar": scalar_0d,
            "arr": raw_array,
            "dq": raw_deque,
            "ocr": [ocr_entry],
        }
        anim_img = PreparedImage(
            data=b"gifbytes",
            source_url="https://example.test/anim.gif",
            sha256="deadbeef",
            is_animated=True,
        )

        frame = PerceptionFrame(
            scope=scope,
            channel_profile=profile,
            burst_sender="测试用户",
            clean_text="看图",
            query_text="看图",
            prepared_images=(anim_img,),
            sensor_signals=raw_signals,
            is_private=True,
        )

        # 上游就地篡改 numpy 数组、deque、array 与 dict，PerceptionFrame 必须完全免疫
        vec_1d[0] = 999.0
        mat_2d[0, 0] = -999.0
        raw_array[0] = 99.0
        raw_deque.append("injected")
        ocr_entry["text_preview"] = "TAMPERED"
        ocr_entry["boxes"][0, 0] = 888.0
        raw_signals["ocr"].append({"image_sha256": "injected"})

        self.assertTrue(frame.prepared_images[0].is_animated)
        self.assertIsInstance(frame.sensor_signals["query_embedding"], tuple)
        self.assertNotIsInstance(frame.sensor_signals["query_embedding"], np.ndarray)
        self.assertAlmostEqual(frame.sensor_signals["query_embedding"][0], 0.6, places=5)
        self.assertAlmostEqual(frame.sensor_signals["query_embedding"][1], 0.8, places=5)
        self.assertEqual(frame.sensor_signals["matrix"], ((1.0, 2.0), (3.0, 4.0)))
        self.assertIsInstance(frame.sensor_signals["scalar"], float)
        self.assertAlmostEqual(frame.sensor_signals["scalar"], 0.95, places=5)
        self.assertEqual(frame.sensor_signals["arr"], (0.25, 0.75))
        self.assertEqual(frame.sensor_signals["dq"], ("line1", "line2"))

        meta = frame.sensor_signals["embedding_meta"]
        self.assertIsInstance(meta, MappingProxyType)
        self.assertIs(type(meta["dim"]), int)
        self.assertEqual(meta["dim"], 512)

        ocr_tuple = frame.sensor_signals["ocr"]
        self.assertIsInstance(ocr_tuple, tuple)
        self.assertEqual(len(ocr_tuple), 1)
        self.assertIsInstance(ocr_tuple[0], MappingProxyType)
        self.assertEqual(ocr_tuple[0]["text_preview"], "ValueError: something failed")
        self.assertIs(type(ocr_tuple[0]["char_count"]), int)
        self.assertIs(type(ocr_tuple[0]["avg_confidence"]), float)
        self.assertIs(type(ocr_tuple[0]["intercepted"]), bool)
        self.assertIsInstance(ocr_tuple[0]["boxes"], tuple)
        self.assertAlmostEqual(ocr_tuple[0]["boxes"][0][0], 0.0, places=5)
        with self.assertRaises(TypeError):
            cast(Any, ocr_tuple[0])["intercepted"] = False

        # object dtype ndarray 内嵌可变容器也递归冻结
        nested_obj_arr: Any = np.empty(1, dtype=object)
        nested_obj_arr[0] = {"k": [1, 2]}
        frozen_nested = freeze_value(nested_obj_arr)
        self.assertIsInstance(frozen_nested, tuple)
        self.assertIsInstance(frozen_nested[0], MappingProxyType)
        self.assertEqual(frozen_nested[0]["k"], (1, 2))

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
            "[此刻体感] 有点饿\n[此刻心情波动] 偏粘人一点\n[避免复读]\n【小设定】喜欢喝热红茶\n[深层记忆]",
        )
        # 主人私聊显式注入 [此刻心情波动] <affect_cue>，但 inner_thought_hint 绝不拼入 dynamic_tail_cue
        self.assertIn("[此刻心情波动] 偏粘人一点", plan_a.dynamic_tail_cue)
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


class TestDynamicTailCapContracts(unittest.TestCase):
    def test_constant_and_under_cap_byte_identical(self) -> None:
        self.assertEqual(MAX_DYNAMIC_TAIL_CHARS, 2048)

        base = "[此刻体感] 有点饿\n[顺嘴可提的近期记忆] 刚聊了飞船涂装。"
        anti = "[避免复读] 换个起手词"
        lore = "【可自然呼应的个人小设定】\n- 喜欢喝热红茶"
        living = "【本会话沉淀的深层记忆】\n- 偏好夜间听轻音乐"
        expected = "\n".join((base, anti, lore, living))

        under_cap = compose_dynamic_tail_cue(
            rendered_base_tail=base,
            anti_repeat_hint=anti,
            lore_context=lore,
            living_memory_tail=living,
        )
        self.assertEqual(under_cap, expected)
        self.assertEqual(under_cap.encode("utf-8"), expected.encode("utf-8"))

        # 恰好等于 2048 字符时亦保持字节级完全一致
        exact_base = "甲" * 1000
        exact_living = "乙" * (MAX_DYNAMIC_TAIL_CHARS - len(exact_base) - 1)
        exact_expected = f"{exact_base}\n{exact_living}"
        self.assertEqual(len(exact_expected), MAX_DYNAMIC_TAIL_CHARS)
        exact_out = compose_dynamic_tail_cue(
            rendered_base_tail=exact_base,
            living_memory_tail=exact_living,
        )
        self.assertEqual(exact_out, exact_expected)
        self.assertEqual(exact_out.encode("utf-8"), exact_expected.encode("utf-8"))

        with self.assertRaises(ValueError):
            compose_dynamic_tail_cue(rendered_base_tail="x", max_chars=0)
        with self.assertRaises(ValueError):
            compose_dynamic_tail_cue(rendered_base_tail="x", max_chars=cast(Any, True))

    def test_over_cap_trims_lore_first_then_living_tail_then_older_base_lines(self) -> None:
        # 1. 仅 lore 超限：优先裁剪/丢弃 lore，完整保留 base、anti 与 living
        base = "[此刻体感] 正常状态\n[顺嘴可提的近期记忆] 刚聊了星际公民飞船涂装。"
        anti = "[避免复读] 别重复上一句开场"
        living = (
            "【本会话沉淀的深层记忆】\n"
            "- 喜欢晚上喝热红茶\n"
            "【本会话待自然跟进的小纸条】\n"
            "- [周末计划] 问问爬山顺不顺利"
        )
        huge_lore = "【可自然呼应的个人小设定】\n" + "\n".join(
            f"- 设定条目{i:02d}：" + ("测试设定描述文本。" * 10) for i in range(40)
        )
        trimmed_lore = compose_dynamic_tail_cue(
            rendered_base_tail=base,
            anti_repeat_hint=anti,
            lore_context=huge_lore,
            living_memory_tail=living,
        )
        self.assertLessEqual(len(trimmed_lore), MAX_DYNAMIC_TAIL_CHARS)
        self.assertIn(base, trimmed_lore)
        self.assertIn(anti, trimmed_lore)
        self.assertIn(living, trimmed_lore)
        self.assertIn("设定条目00", trimmed_lore)
        self.assertNotIn("设定条目39", trimmed_lore)

        # 2. living 超限：先完全丢弃 lore，再从尾部裁剪 living（不留孤立【标题】）
        huge_living = (
            "【本会话沉淀的深层记忆】\n"
            + "\n".join(f"- 深层记忆{i:02d}：" + ("详细记忆条目正文。" * 10) for i in range(30))
            + "\n【本会话待自然跟进的小纸条】\n"
            + "- [尾段纸条] 这条位于最末尾应先被裁掉"
        )
        trimmed_living = compose_dynamic_tail_cue(
            rendered_base_tail=base,
            anti_repeat_hint=anti,
            lore_context="【可自然呼应的个人小设定】\n- 应最先被整段丢弃的设定",
            living_memory_tail=huge_living,
        )
        self.assertLessEqual(len(trimmed_living), MAX_DYNAMIC_TAIL_CHARS)
        self.assertIn(base, trimmed_living)
        self.assertIn(anti, trimmed_living)
        self.assertNotIn("应最先被整段丢弃的设定", trimmed_living)
        self.assertIn("深层记忆00", trimmed_living)
        self.assertNotIn("尾段纸条", trimmed_living)
        self.assertFalse(trimmed_living.rstrip().endswith("】"))

        # 3. rendered_base_tail 自身超限：丢弃较早行，保留更新的尾部事件与 anti_repeat_hint
        huge_base = "\n".join(
            f"事件{i:02d}：" + ("这是一段按时间顺序排列的历史事件记录。" * 4) for i in range(40)
        )
        trimmed_base = compose_dynamic_tail_cue(
            rendered_base_tail=huge_base,
            anti_repeat_hint=anti,
            lore_context="【设定】应被丢弃",
            living_memory_tail="【记忆】应被丢弃",
        )
        self.assertLessEqual(len(trimmed_base), MAX_DYNAMIC_TAIL_CHARS)
        self.assertIn(anti, trimmed_base)
        self.assertNotIn("事件00", trimmed_base)
        self.assertIn("事件39", trimmed_base)
        self.assertNotIn("【设定】", trimmed_base)
        self.assertNotIn("【记忆】", trimmed_base)

    def test_sentence_boundary_and_expression_planner_enforce_2048_cap(self) -> None:
        # 单行长句按句边界裁剪（优先丢较早句、保留较新句）
        single_line_base = "".join(f"旧句{i:02d}记录了测试上下文细节。" for i in range(200))
        out = compose_dynamic_tail_cue(rendered_base_tail=single_line_base)
        self.assertLessEqual(len(out), MAX_DYNAMIC_TAIL_CHARS)
        self.assertTrue(out.endswith("。"))
        self.assertNotIn("旧句00", out)
        self.assertIn("旧句199", out)

        # 无标点极端长行仍强制满足硬上限
        no_punct = "无标点连续字符" * 500
        self.assertLessEqual(len(compose_dynamic_tail_cue(rendered_base_tail=no_punct)), 2048)

        # 回归测试 P1-3：预算极紧（<= 标题长度+1）时绝不泄露孤立或截断的【标题】
        tight_exact = compose_dynamic_tail_cue(
            rendered_base_tail="A" * 2035,
            living_memory_tail="【本会话沉淀的深层记忆】\n- 喜欢热红茶",
        )
        self.assertEqual(tight_exact, "A" * 2035)
        self.assertNotIn("【", tight_exact)

        tight_smaller = compose_dynamic_tail_cue(
            rendered_base_tail="A" * 2040,
            living_memory_tail="【本会话沉淀的深层记忆】\n- 喜欢热红茶",
        )
        self.assertEqual(tight_smaller, "A" * 2040)
        self.assertNotIn("【", tight_smaller)

        # 连续两个【标题】行且第二行也是标题时亦不留孤立标题
        nested_headers = compose_dynamic_tail_cue(
            rendered_base_tail="A" * 2020,
            living_memory_tail="【外层标题】\n【内层标题】\n- 很长的内容" + ("丙" * 80),
        )
        self.assertEqual(nested_headers, "A" * 2020)

        # 回归测试 P1-4：超长 rendered_base_tail 带尾部换行时不返回空串，保留最新 <= 2048 字符
        trailing_nl = ("甲" * 3000) + "\n"
        trimmed_nl = compose_dynamic_tail_cue(rendered_base_tail=trailing_nl)
        self.assertEqual(len(trimmed_nl), MAX_DYNAMIC_TAIL_CHARS)
        self.assertEqual(trimmed_nl, "甲" * MAX_DYNAMIC_TAIL_CHARS)

        trailing_multi_nl = "旧行\n" + ("乙" * 2500) + "\n\n"
        trimmed_multi_nl = compose_dynamic_tail_cue(rendered_base_tail=trailing_multi_nl)
        self.assertEqual(len(trimmed_multi_nl), MAX_DYNAMIC_TAIL_CHARS)
        self.assertEqual(trimmed_multi_nl, "乙" * MAX_DYNAMIC_TAIL_CHARS)

        # 通过 ExpressionPlanner.plan() 端到端验证硬上限与公域剥离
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
            lore_context="【小设定】\n" + "\n".join(f"- 设定{i}" + ("甲" * 60) for i in range(50)),
        )
        plan = ExpressionPlanner().plan(
            frame,
            cognition,
            rendered_base_tail="[此刻体感] 正常状态",
            living_memory_tail="【深层记忆】\n- 喜欢热红茶",
        )
        self.assertLessEqual(len(plan.dynamic_tail_cue), MAX_DYNAMIC_TAIL_CHARS)
        self.assertIn("[此刻体感] 正常状态", plan.dynamic_tail_cue)
        self.assertIn("喜欢热红茶", plan.dynamic_tail_cue)

    def test_wake_hint_only_injects_into_private_non_public_dynamic_tail(self) -> None:
        raw_hint = "  刚睡了约 7 小时醒来\n"

        # 1) 非公域私聊：通过 CognitionSnapshot.wake_hint -> ExpressionPlanner 唯一出口注入动态尾部
        priv_scope, priv_profile = _make_scope_and_profile(is_private=True)
        priv_frame = PerceptionFrame(
            scope=priv_scope,
            channel_profile=priv_profile,
            burst_sender="主人(ID:qq:user:20001)",
            clean_text="早安",
            query_text="早安",
            is_direct=True,
            is_private=True,
            is_owner_dm=True,
            current_sender_is_owner=True,
        )
        priv_cog = CognitionSnapshot(
            burst_signal=PhysicalSignal(
                session_id=priv_scope.session_id,
                user_id="qq:user:20001",
                text="早安",
                now_ts=1700000100,
                is_owner_dm=True,
                is_direct_call=True,
            ),
            state_snapshot=FrozenGlobalStateSnapshot(),
            wake_hint=raw_hint,
        )
        self.assertEqual(priv_cog.wake_hint, "刚睡了约 7 小时醒来")
        priv_plan = ExpressionPlanner().plan(
            priv_frame,
            priv_cog,
            rendered_base_tail="[此刻体感] 正常状态",
        )
        self.assertIn("[苏醒体感] 刚睡了约 7 小时醒来", priv_plan.dynamic_tail_cue)

        # 2) 群聊（非私聊）：严禁注入苏醒体感
        grp_scope, grp_profile = _make_scope_and_profile(is_private=False)
        grp_frame = PerceptionFrame(
            scope=grp_scope,
            channel_profile=grp_profile,
            burst_sender="群友甲",
            clean_text="早安",
            query_text="早安",
            is_direct=True,
            is_private=False,
        )
        grp_plan = ExpressionPlanner().plan(
            grp_frame,
            priv_cog,
            rendered_base_tail="[此刻体感] 正常状态",
        )
        self.assertNotIn("刚睡了约 7 小时醒来", grp_plan.dynamic_tail_cue)
        self.assertNotIn("[苏醒体感]", grp_plan.dynamic_tail_cue)

        # 3) 公域渠道：严禁注入苏醒体感
        pub_scope, pub_profile = _make_scope_and_profile(is_public_channel=True)
        pub_frame = PerceptionFrame(
            scope=pub_scope,
            channel_profile=pub_profile,
            burst_sender="观众",
            clean_text="早安",
            query_text="早安",
            is_direct=True,
            is_private=True,
        )
        pub_plan = ExpressionPlanner().plan(
            pub_frame,
            priv_cog,
            rendered_base_tail="[此刻体感] 正常状态",
        )
        self.assertTrue(pub_frame.is_public_channel)
        self.assertNotIn("刚睡了约 7 小时醒来", pub_plan.dynamic_tail_cue)
        self.assertNotIn("[苏醒体感]", pub_plan.dynamic_tail_cue)

        # 4) 固定前缀零污染：compose_dynamic_tail_cue 公域硬剥离
        pub_tail = compose_dynamic_tail_cue(
            rendered_base_tail="[此刻体感] 正常状态",
            wake_hint="刚睡了约 7 小时醒来",
            is_private=True,
            is_public_channel=True,
        )
        self.assertEqual(pub_tail, "[此刻体感] 正常状态")

    def test_compose_dynamic_tail_affect_cue_and_wake_hint_seam_compatibility(self) -> None:
        base = "[此刻体感] 正常状态"
        anti = "[避免复读] 换个起手词"
        lore = "【小设定】喜欢热红茶"
        living = "【深层记忆】喜欢深夜听音乐"
        wake = "刚睡了约 7 小时醒来"

        # 1) affect_cue="" 时，输出与 v0.7.4.1（含 wake_hint）字节级完全一致
        expected_v0741 = "\n".join((base, f"[苏醒体感] {wake}", anti, lore, living))
        out_no_affect = compose_dynamic_tail_cue(
            rendered_base_tail=base,
            anti_repeat_hint=anti,
            lore_context=lore,
            living_memory_tail=living,
            wake_hint=wake,
            affect_cue="",
            is_private=True,
            is_owner_dm=True,
            is_public_channel=False,
        )
        self.assertEqual(out_no_affect.encode("utf-8"), expected_v0741.encode("utf-8"))

        # 2) 主人私聊且 affect_cue 非空时，与 wake_hint 共存且均受 2048 字符上限保护
        out_with_affect = compose_dynamic_tail_cue(
            rendered_base_tail=base,
            anti_repeat_hint=anti,
            lore_context=lore,
            living_memory_tail=living,
            wake_hint=wake,
            affect_cue="心里闷闷的有点委屈",
            is_private=True,
            is_owner_dm=True,
            is_public_channel=False,
        )
        self.assertIn(f"[苏醒体感] {wake}", out_with_affect)
        self.assertIn(f"{AFFECT_CUE_PREFIX} 心里闷闷的有点委屈", out_with_affect)
        self.assertLessEqual(len(out_with_affect), MAX_DYNAMIC_TAIL_CHARS)

        # 超长内容与极紧预算下，wake_hint 与 affect_cue 共同受 max_chars 严格保护
        huge_lore = "【小设定】\n" + "\n".join(f"- 设定{i}" + ("甲" * 60) for i in range(60))
        capped = compose_dynamic_tail_cue(
            rendered_base_tail=base,
            anti_repeat_hint=anti,
            lore_context=huge_lore,
            living_memory_tail=living,
            wake_hint=wake,
            affect_cue="心里闷闷的有点委屈",
            is_private=True,
            is_owner_dm=True,
            is_public_channel=False,
        )
        self.assertLessEqual(len(capped), MAX_DYNAMIC_TAIL_CHARS)
        self.assertIn(f"[苏醒体感] {wake}", capped)
        self.assertIn(f"{AFFECT_CUE_PREFIX} 心里闷闷的有点委屈", capped)

        tight = compose_dynamic_tail_cue(
            rendered_base_tail="超长基底" * 30,
            anti_repeat_hint="[避免复读] 不要复读",
            wake_hint="刚睡了约 7 小时醒来",
            affect_cue="心里闷闷的有点委屈",
            is_private=True,
            is_owner_dm=True,
            is_public_channel=False,
            max_chars=40,
        )
        self.assertLessEqual(len(tight), 40)

        # 3) 非主人私聊：保留 wake_hint 但严禁拼入 affect_cue
        non_owner_dm = compose_dynamic_tail_cue(
            rendered_base_tail=base,
            wake_hint=wake,
            affect_cue="绝密情绪味道",
            is_private=True,
            is_owner_dm=False,
            is_public_channel=False,
        )
        self.assertIn(f"[苏醒体感] {wake}", non_owner_dm)
        self.assertNotIn("绝密情绪味道", non_owner_dm)
        self.assertNotIn(AFFECT_CUE_PREFIX, non_owner_dm)

        # 4) 公域频道：wake_hint 与 affect_cue 均严禁拼入
        public_out = compose_dynamic_tail_cue(
            rendered_base_tail=base,
            wake_hint=wake,
            affect_cue="绝密情绪味道",
            is_private=True,
            is_owner_dm=True,
            is_public_channel=True,
        )
        self.assertEqual(public_out, base)
        self.assertNotIn("绝密情绪味道", public_out)
        self.assertNotIn("[苏醒体感]", public_out)


class TestAdaptiveThinkingAndExtendedGates(unittest.TestCase):
    def test_resolve_adaptive_thinking_level_full_decision_matrix(self) -> None:
        cases: list[tuple[dict[str, Any], str]] = [
            # 1. 关闭总开关：严格保留 base_level
            (
                {
                    "base_level": "low",
                    "enable_adaptive_thinking": False,
                    "is_public_channel": False,
                    "is_owner_dm": True,
                    "is_direct": True,
                    "is_question_mode": True,
                    "affect_cue": "开心",
                },
                "low",
            ),
            # 2. 公域永不自动抬升（即使误传 is_owner_dm / is_direct+question / affect_cue）
            (
                {
                    "base_level": "low",
                    "enable_adaptive_thinking": True,
                    "is_public_channel": True,
                    "is_owner_dm": True,
                    "is_direct": True,
                    "is_question_mode": True,
                    "affect_cue": "开心",
                },
                "low",
            ),
            # 3. 绝不降配用户显式高档配置（medium / high / xhigh）
            (
                {
                    "base_level": "medium",
                    "enable_adaptive_thinking": True,
                    "is_public_channel": False,
                    "is_owner_dm": False,
                    "is_direct": False,
                    "is_question_mode": False,
                    "affect_cue": "",
                },
                "medium",
            ),
            (
                {
                    "base_level": "high",
                    "enable_adaptive_thinking": True,
                    "is_public_channel": False,
                    "is_owner_dm": False,
                    "is_direct": False,
                    "is_question_mode": False,
                    "affect_cue": "",
                },
                "high",
            ),
            (
                {
                    "base_level": "xhigh",
                    "enable_adaptive_thinking": True,
                    "is_public_channel": True,
                    "is_owner_dm": False,
                    "is_direct": False,
                    "is_question_mode": False,
                    "affect_cue": "",
                },
                "xhigh",
            ),
            # 4. 尊重显式 minimal 极速省费档
            (
                {
                    "base_level": "minimal",
                    "enable_adaptive_thinking": True,
                    "is_public_channel": False,
                    "is_owner_dm": True,
                    "is_direct": True,
                    "is_question_mode": True,
                    "affect_cue": "委屈",
                },
                "minimal",
            ),
            # 5. base=low 单向抬升条件：主人私聊
            (
                {
                    "base_level": "low",
                    "enable_adaptive_thinking": True,
                    "is_public_channel": False,
                    "is_owner_dm": True,
                    "is_direct": False,
                    "is_question_mode": False,
                    "affect_cue": "",
                },
                "medium",
            ),
            # 6. base=low 单向抬升条件：直呼 + 提问模式
            (
                {
                    "base_level": "low",
                    "enable_adaptive_thinking": True,
                    "is_public_channel": False,
                    "is_owner_dm": False,
                    "is_direct": True,
                    "is_question_mode": True,
                    "affect_cue": "",
                },
                "medium",
            ),
            # 7. base=low 单向抬升条件：活跃 affect_cue
            (
                {
                    "base_level": "low",
                    "enable_adaptive_thinking": True,
                    "is_public_channel": False,
                    "is_owner_dm": False,
                    "is_direct": False,
                    "is_question_mode": False,
                    "affect_cue": "有点气鼓鼓",
                },
                "medium",
            ),
            # 8. base=low 保持 low：群聊普通闲聊 / 非提问直呼 / 非直呼提问
            (
                {
                    "base_level": "low",
                    "enable_adaptive_thinking": True,
                    "is_public_channel": False,
                    "is_owner_dm": False,
                    "is_direct": True,
                    "is_question_mode": False,
                    "affect_cue": "",
                },
                "low",
            ),
            (
                {
                    "base_level": "low",
                    "enable_adaptive_thinking": True,
                    "is_public_channel": False,
                    "is_owner_dm": False,
                    "is_direct": False,
                    "is_question_mode": True,
                    "affect_cue": "",
                },
                "low",
            ),
            (
                {
                    "base_level": "low",
                    "enable_adaptive_thinking": True,
                    "is_public_channel": False,
                    "is_owner_dm": False,
                    "is_direct": False,
                    "is_question_mode": False,
                    "affect_cue": "   ",
                },
                "low",
            ),
        ]
        for kwargs, expected in cases:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(resolve_adaptive_thinking_level(**kwargs), expected)

    def test_planner_bundle_integration_and_gate1_stripping_for_all_v075_fields(self) -> None:
        planner = ExpressionPlanner()
        bundle = AffectExpressionBundle(
            affect_cue="是真的不太高兴了，态度冷下来直接表明底线",
            cue_id="aff_angry_owner_moderate_v1",
            length_guidance="1–2 句偏冷直接，明确表达不爽与边界",
            max_output_tokens=260,
            bubble_delay_scale=0.85,
            affect_disables_split=True,
            sticker_bucket_bias=(("炸毛", 1.3), ("开心", 0.25)),
        )

        # 1. 主人私聊：完整保留全部情绪表达字段并抬升 thinking_level
        dm_scope, dm_profile = _make_scope_and_profile(is_private=True)
        owner_frame = PerceptionFrame(
            scope=dm_scope,
            channel_profile=dm_profile,
            burst_sender="主人",
            clean_text="随便吧",
            query_text="随便吧",
            is_direct=True,
            is_private=True,
            is_owner_dm=True,
            current_sender_is_owner=True,
        )
        owner_plan = planner.plan(
            owner_frame,
            _make_sample_cognition(is_owner_dm=True),
            rendered_base_tail="[此刻体感] 正常状态",
            affect_bundle=bundle,
            base_thinking_level="low",
            enable_adaptive_thinking=True,
        )
        self.assertEqual(owner_plan.thinking_level, "medium")
        self.assertEqual(owner_plan.affect_cue, bundle.affect_cue)
        self.assertIn(f"{AFFECT_CUE_PREFIX} {bundle.affect_cue}", owner_plan.dynamic_tail_cue)
        self.assertEqual(owner_plan.affect_length_guidance, bundle.length_guidance)
        self.assertEqual(owner_plan.affect_max_output_tokens, 260)
        self.assertAlmostEqual(owner_plan.bubble_delay_scale, 0.85)
        self.assertTrue(owner_plan.affect_disables_split)
        self.assertEqual(owner_plan.sticker_bucket_bias, (("炸毛", 1.3), ("开心", 0.25)))

        # 2. 群聊：Gate 1 全部归零，且不得借偷渡 affect_cue 抬升 thinking_level
        grp_scope, grp_profile = _make_scope_and_profile(is_private=False)
        grp_frame = PerceptionFrame(
            scope=grp_scope,
            channel_profile=grp_profile,
            burst_sender="群友",
            clean_text="哈哈哈",
            query_text="哈哈哈",
            is_direct=True,
            is_private=False,
            is_owner_dm=False,
        )
        grp_plan = planner.plan(
            grp_frame,
            _make_sample_cognition(),
            affect_bundle=bundle,
            base_thinking_level="low",
            enable_adaptive_thinking=True,
        )
        self.assertEqual(grp_plan.thinking_level, "low")
        self.assertEqual(grp_plan.affect_cue, "")
        self.assertEqual(grp_plan.affect_length_guidance, "")
        self.assertEqual(grp_plan.affect_max_output_tokens, 0)
        self.assertEqual(grp_plan.bubble_delay_scale, 1.0)
        self.assertFalse(grp_plan.affect_disables_split)
        self.assertEqual(grp_plan.sticker_bucket_bias, ())
        self.assertNotIn(AFFECT_CUE_PREFIX, grp_plan.dynamic_tail_cue)

        # 3. 公域频道：Gate 1 全部归零，即便直呼提问也不抬升 thinking_level
        pub_scope, pub_profile = _make_scope_and_profile(is_public_channel=True)
        pub_frame = PerceptionFrame(
            scope=pub_scope,
            channel_profile=pub_profile,
            burst_sender="观众",
            clean_text="这个怎么设置？",
            query_text="这个怎么设置？",
            is_direct=True,
        )
        pub_plan = planner.plan(
            pub_frame,
            _make_sample_cognition(is_public_channel=True, is_question_mode=True),
            affect_bundle=bundle,
            base_thinking_level="low",
            enable_adaptive_thinking=True,
        )
        self.assertEqual(pub_plan.thinking_level, "low")
        self.assertEqual(pub_plan.affect_cue, "")
        self.assertEqual(pub_plan.affect_length_guidance, "")
        self.assertEqual(pub_plan.affect_max_output_tokens, 0)
        self.assertEqual(pub_plan.bubble_delay_scale, 1.0)
        self.assertFalse(pub_plan.affect_disables_split)
        self.assertEqual(pub_plan.sticker_bucket_bias, ())

        # 4. ExpressionPlan 构造期 bubble_delay_scale 钳制 [0.75, 1.35]
        clamped_low = ExpressionPlan(
            dynamic_tail_cue="base",
            bubble_delay_scale=0.1,
            is_owner_dm=True,
        )
        clamped_high = ExpressionPlan(
            dynamic_tail_cue="base",
            bubble_delay_scale=9.9,
            is_owner_dm=True,
        )
        self.assertAlmostEqual(clamped_low.bubble_delay_scale, 0.75)
        self.assertAlmostEqual(clamped_high.bubble_delay_scale, 1.35)

    def test_gate2_strips_bypassed_v075_fields_and_public_thinking_bump(self) -> None:
        # 绕过 ExpressionPlanner 构造携带全部新增私域/情绪/思考字段的脏计划
        dirty_plan = ExpressionPlan(
            dynamic_tail_cue=f"[此刻体感] 正常\n{AFFECT_CUE_PREFIX} 绝密委屈正文",
            available_stickers=("开心",),
            affect_cue="绝密委屈正文",
            inner_thought_hint="绝密心事正文",
            thinking_level="medium",
            affect_length_guidance="3–6 句放开聊",
            affect_max_output_tokens=560,
            bubble_delay_scale=0.85,
            affect_disables_split=True,
            sticker_bucket_bias=(("委屈", 1.35),),
            is_owner_dm=True,
            is_public_channel=False,
        )

        # 1. 公域（含 PUBLIC_READONLY + is_public_channel=False 矛盾输入）全量剥离并回退 thinking_level
        contradictory_scope = SessionScope(
            platform="bilibili",
            session_id="bilibili:thread:90002",
            target_id="90002",
            is_private=False,
            is_public_channel=False,
        )
        readonly_profile = ChannelProfile(
            interaction_mode=InteractionMode.PUBLIC_COMMENT,
            supports_stickers=False,
            allow_proactive=False,
            memory_read_scope=MemoryReadScope.PUBLIC_READONLY,
            memory_write_scope=MemoryWriteScope.EXPERIENCE_ONLY,
        )
        pub_guard = guard_expression_plan_for_execution(
            dirty_plan,
            scope=contradictory_scope,
            channel_profile=readonly_profile,
            is_owner_dm=True,
            base_thinking_level="low",
        )
        self.assertTrue(pub_guard.violated)
        self.assertTrue(pub_guard.is_public_channel)
        for expected_field in (
            "affect_cue",
            "inner_thought_hint",
            "affect_length_guidance",
            "affect_max_output_tokens",
            "bubble_delay_scale",
            "affect_disables_split",
            "sticker_bucket_bias",
            "dynamic_tail_cue",
            "available_stickers",
            "thinking_level",
        ):
            self.assertIn(expected_field, pub_guard.stripped_fields)
        self.assertEqual(pub_guard.plan.thinking_level, "low")
        self.assertEqual(pub_guard.plan.affect_cue, "")
        self.assertIsNone(pub_guard.plan.inner_thought_hint)
        self.assertEqual(pub_guard.plan.affect_length_guidance, "")
        self.assertEqual(pub_guard.plan.affect_max_output_tokens, 0)
        self.assertEqual(pub_guard.plan.bubble_delay_scale, 1.0)
        self.assertFalse(pub_guard.plan.affect_disables_split)
        self.assertEqual(pub_guard.plan.sticker_bucket_bias, ())
        self.assertEqual(pub_guard.plan.dynamic_tail_cue, "[此刻体感] 正常")
        self.assertEqual(pub_guard.plan.available_stickers, ())

        # 脱敏告警绝不泄露任何私域原文
        warning = pub_guard.format_sanitized_warning(session_id=contradictory_scope.session_id)
        self.assertIn("thinking_level", warning)
        self.assertNotIn("绝密委屈正文", warning)
        self.assertNotIn("绝密心事正文", warning)
        self.assertNotIn("3–6 句放开聊", warning)

        # 2. 纯公域恶意抬升 thinking_level（无其他私域字段）单独命中 public_channel_thinking_bump
        pub_scope, pub_profile = _make_scope_and_profile(is_public_channel=True)
        thinking_only_bypass = ExpressionPlan(
            dynamic_tail_cue="中性尾部",
            thinking_level="high",
            is_public_channel=True,
        )
        bump_res = guard_expression_plan_for_execution(
            thinking_only_bypass,
            scope=pub_scope,
            channel_profile=pub_profile,
            base_thinking_level="low",
        )
        self.assertTrue(bump_res.violated)
        self.assertEqual(bump_res.reason, "public_channel_thinking_bump")
        self.assertEqual(bump_res.stripped_fields, ("thinking_level",))
        self.assertEqual(bump_res.plan.thinking_level, "low")

        # 3. 公域合法继承全局高档（base=high, plan=high）不误报违规
        legit_high = ExpressionPlan(
            dynamic_tail_cue="中性尾部",
            thinking_level="high",
            effective_skill_guidance=PUBLIC_CHANNEL_GUIDANCE_HINT,
            is_public_channel=True,
        )
        legit_res = guard_expression_plan_for_execution(
            legit_high,
            scope=pub_scope,
            channel_profile=pub_profile,
            base_thinking_level="high",
        )
        self.assertFalse(legit_res.violated)
        self.assertEqual(legit_res.plan.thinking_level, "high")

        # 4. 固定系统前缀 SHA-256 零漂移校验（与情绪味道完全隔离）
        fixed_prefix = "固定人设系统前缀：绝不混入时间、水位或情绪波动。"
        prefix_sha_before = hashlib.sha256(fixed_prefix.encode("utf-8")).hexdigest()
        _ = compose_dynamic_tail_cue(
            rendered_base_tail="[此刻体感] 正常",
            affect_cue="心里闷闷的有点委屈",
            wake_hint="刚睡了 7 小时",
            is_private=True,
            is_owner_dm=True,
            is_public_channel=False,
        )
        prefix_sha_after = hashlib.sha256(fixed_prefix.encode("utf-8")).hexdigest()
        self.assertEqual(prefix_sha_before, prefix_sha_after)


if __name__ == "__main__":
    unittest.main()
